"""Contract tests for MTW -> OTW synced core capabilities."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

# Import `contracts` first so tests/contracts.py injects scripts/ onto sys.path during standalone runs.
from contracts import (  # isort: skip
    CATALOG_FORMAT_V1,
    CATALOG_INDEX_PATH,
    LABEL_NEED_HUMAN,
    LABEL_REGRESSION,
    SOURCE_CI,
    STAGE_CI,
    STAGE_IN_PROGRESS,
    STAGE_REVIEW,
    STAGE_TODO,
    STAGE_VERIFY_1,
    TEST_MANIFEST_FORMAT,
    TEST_MANIFEST_PATH,
    TYPE_BUG,
    TYPE_CI_REPAIR,
    TYPE_PR_MERGE,
    TYPE_QA_SESSION,
    format_utc,
    parse_pr_request,
    redact_untrusted_text,
)
import github_api
from baseline_regression import compare_baseline_report, ensure_baseline_tracking_issue, extract_required_test_cases
from checks import (
    has_dev_full_pass,
    is_dependency_cache_valid,
    load_checks_spec,
    record_dependency_cache,
    select_commands_for_paths,
    stable_digest,
)
from dev_checks import run_dev_checks
from dispatcher import run_pass, wake_dispatch
from feature_catalog import recommend_priority_targets, validate_catalog
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git, seed_installation
from github_api import GitHubClient
from installation_lock import request_recheck
from issue_workspace import ensure_issue_worktree
from playwright_agents import is_testbot_allowed_path, publication_paths, validate_testbot_paths
from publisher_plan import main as publisher_plan_main, plan_for_config
from qa_paths import marker, read_marker, retry_exhausted, retry_record, validate_paths
from state_store import load_ledger, load_runtime_state, save_config, save_ledger, save_runtime_state, load_config
from testbot_gate import record as record_testbot_gate, require_green as require_testbot_green
from verification_receipt import record_verification_receipt, verify_stored_receipt
from verify_gate import evaluate_ci_checks, verify_ci, verify_stage1
from work_window import configure_work_window
from worker_submit import preflight_worker, read_submitted_result, submit_worker_result


class SyncedCoreTests(unittest.TestCase):
    def test_redaction_truncation_boundary_and_pr_request_parsing(self):
        # Secret crossing the truncation boundary must be redacted BEFORE slicing.
        prefix = "a" * 32
        secret = "token=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        redacted = redact_untrusted_text(prefix + " " + secret, limit=48)
        self.assertNotIn("ghp_", redacted)
        self.assertLessEqual(len(redacted), 64)

        sha40 = "a" * 40
        req = parse_pr_request(f"Please merge\nOTW_PR_REQUEST #73 head={sha40} base=main\n")
        self.assertEqual(req, {"number": 73, "head": sha40, "base": "main"})
        compat = parse_pr_request("MTW_PR_REQUEST #19")
        self.assertEqual(compat, {"number": 19})
        self.assertIsNone(parse_pr_request("no request here"))

    def test_github_transient_write_retry_and_body_hydration(self):
        calls = {"create": 0}
        created_store: list[dict] = []

        def fake_run_gh(*args, **kwargs):
            if args[:2] == ("issue", "create"):
                calls["create"] += 1
                title_val = args[args.index("--title") + 1]
                body_file = args[args.index("--body-file") + 1]
                body_val = Path(body_file).read_text(encoding="utf-8")
                created_store.append({
                    "number": 88,
                    "title": title_val,
                    "body": body_val,
                    "state": "OPEN",
                    "url": "https://github.com/acme/demo/issues/88",
                    "labels": [],
                })
                raise github_api.GitHubApiError("TLS handshake timed out after write")
            if args[:2] == ("issue", "list"):
                return list(created_store)
            if args[:2] == ("issue", "view"):
                num = int(args[2])
                return {"number": num, "title": f"t-{num}", "body": f"hydrated-{num}", "state": "OPEN", "labels": []}
            raise AssertionError(args)

        gh = GitHubClient("acme/demo")
        with patch.object(github_api, "run_gh", side_effect=fake_run_gh), patch.object(github_api.time, "sleep"):
            res = gh.create_issue(title="otw:[bug] transient write", body="b", labels=[TYPE_BUG])
            self.assertEqual(res["number"], 88)
            self.assertEqual(calls["create"], 1)  # Readback confirmed creation without duplicating!

            lightweight = [{"number": 101, "title": "t-101"}, {"number": 102, "title": "t-102", "body": None}]
            gh.hydrate_issue_bodies(lightweight)
            self.assertEqual(lightweight[0]["body"], "hydrated-101")
            self.assertEqual(lightweight[1]["body"], "hydrated-102")

    def test_checks_spec_rework_scoped_receipts_and_baseline_regression(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient()

            (state / "checks.json").write_text(
                json.dumps({
                    "commands": ['python -c "print(\'base\')"'],
                    "scoped_commands": [
                        {"paths": ["src/ui/"], "commands": ['python -c "print(\'ui-extra\')"']},
                        {"paths": ["src/api/"], "commands": ['python -c "print(\'api-extra\')"']},
                    ],
                }),
                encoding="utf-8",
            )

            spec = load_checks_spec(state)
            self.assertEqual(spec["executor"], "host")
            sel_ui = select_commands_for_paths(spec, ["src/ui/button.tsx"])
            self.assertEqual(sel_ui, ['python -c "print(\'base\')"', 'python -c "print(\'ui-extra\')"'])
            sel_all = select_commands_for_paths(spec, ["src/ui/button.tsx", "src/api/routes.py"])
            self.assertEqual(len(sel_all), 3)

            # Dependency fingerprint cache (`uv sync` tracks pyproject.toml + uv.lock + .venv)
            (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            (repo / ".venv").mkdir()
            (repo / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            cache_dir = state / "dev-check-cache"
            self.assertFalse(is_dependency_cache_valid(cache_dir, repo, "uv sync"))
            record_dependency_cache(cache_dir, repo, "uv sync")
            self.assertTrue(is_dependency_cache_valid(cache_dir, repo, "uv sync"))

            # Dev checks rework_scoped after initial multi-area full pass
            ws = ensure_issue_worktree(repo, cfg, 1, "otw:[bug] ui tweak")
            wt = Path(ws["path"])
            (wt / "src" / "ui").mkdir(parents=True, exist_ok=True)
            (wt / "src" / "api").mkdir(parents=True, exist_ok=True)
            (wt / "src" / "ui" / "btn.py").write_text("X = 1\n", encoding="utf-8")
            (wt / "src" / "api" / "ep.py").write_text("Y = 1\n", encoding="utf-8")
            run_git(wt, "add", "src/ui/btn.py", "src/api/ep.py")

            r_first = run_dev_checks(
                wt, repository="acme/demo", branch="main", issue_number=1, ticket="t1", base_sha=ws["base_sha"], state_dir=state, auto_check=True
            )
            self.assertTrue(r_first["ok"], r_first)
            self.assertEqual(len(r_first["commands"]), 3)
            self.assertTrue(has_dev_full_pass(cache_dir, r_first["candidate"]["tree_sha"], stable_digest(spec)))

            # Rework modifying ONLY safe `src/ui/btn.py` narrows checks from 3 -> 2 (`rework_scoped=True`)!
            (wt / "src" / "ui" / "btn.py").write_text("X = 2\n", encoding="utf-8")
            run_git(wt, "add", "src/ui/btn.py")
            r_rework = run_dev_checks(
                wt,
                repository="acme/demo",
                branch="main",
                issue_number=1,
                ticket="t2",
                base_sha=ws["base_sha"],
                state_dir=state,
                auto_check=True,
                previous_tree_sha=r_first["candidate"]["tree_sha"],
            )
            self.assertTrue(r_rework["ok"], r_rework)
            self.assertTrue(r_rework.get("rework_scoped"))
            self.assertEqual(len(r_rework["commands"]), 2)

            # Tamper-evident verification receipt
            record_verification_receipt(
                state,
                issue_number=1,
                stage="stage1",
                tree_sha=r_rework["candidate"]["tree_sha"],
                base_sha=ws["base_sha"],
                commands=[c["command"] for c in r_rework["commands"]],
                results=r_rework["commands"],
                ticket="t2",
            )
            ok_rec, _, _ = verify_stored_receipt(
                state, issue_number=1, stage="stage1", expected_tree_sha=r_rework["candidate"]["tree_sha"]
            )
            self.assertTrue(ok_rec)
            bad_rec, _, bad_reason = verify_stored_receipt(
                state, issue_number=1, stage="stage1", expected_tree_sha="f" * 40
            )
            self.assertFalse(bad_rec)
            self.assertEqual(bad_reason, "receipt_tree_mismatch")

            # Baseline regression required cases & deduplicated tracking issue
            req_cases = extract_required_test_cases({"body": "Fix bug\nOTW_TEST: tests/test_auth.py::test_login\n"})
            self.assertEqual(req_cases, {"tests/test_auth.py::test_login"})

            ok_b1, _, reason_b1 = compare_baseline_report(
                {
                    "base": ws["base_sha"],
                    "base_failures": {"tests/test_auth.py::test_login": "AssertionError"},
                    "targets": {"pytest": {"tests/test_auth.py::test_login": "AssertionError"}},
                },
                allowed_bases={ws["base_sha"]},
                target_keys=["pytest"],
                required_cases=req_cases,
            )
            self.assertFalse(ok_b1)
            self.assertEqual(reason_b1, "required_case_excused_as_baseline")

            ok_b2, excused, _ = compare_baseline_report(
                {
                    "base": ws["base_sha"],
                    "base_failures": {"tests/test_legacy.py::test_old": "AssertionError"},
                    "targets": {"pytest": {"tests/test_legacy.py::test_old": "AssertionError"}},
                },
                allowed_bases={ws["base_sha"]},
                target_keys=["pytest"],
                required_cases=req_cases,
            )
            self.assertTrue(ok_b2)
            t_iss1 = ensure_baseline_tracking_issue(
                state, origin_issue=1, base_sha=ws["base_sha"], checked_sha=r_rework["candidate"]["tree_sha"], failures=excused, gh=gh
            )
            t_iss2 = ensure_baseline_tracking_issue(
                state, origin_issue=2, base_sha=ws["base_sha"], checked_sha=r_rework["candidate"]["tree_sha"], failures=excused, gh=gh
            )
            self.assertEqual(t_iss1["issue_number"], t_iss2["issue_number"])
            self.assertTrue(t_iss2["reused"])

    def test_verify_gate_base_drift_human_and_mergeable_unknown_polling(self):
        pr_unknown = {"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN", "statusCheckRollup": []}
        ev = evaluate_ci_checks(pr_unknown, {"ci_mode": "verify-only", "ci_checks": []})
        self.assertEqual(ev["decision"], "wait_mergeability")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, ci_mode="verify-only", merge_policy="auto", verify_merge="allow")
            gh = FakeGitHubClient(bare_remote=bare)

            # 1. mergeable=UNKNOWN polls and returns awaiting_ci (never false human!)
            run_git(repo, "push", "origin", "HEAD:refs/heads/feat/ext")
            ext_head = run_git(repo, "rev-parse", "HEAD")
            issue_pr = gh.create_issue(title="otw:[pr] merge #1", body="OTW_PR_REQUEST #1", labels=[TYPE_PR_MERGE, STAGE_CI])
            pr = gh.create_pr(head="feat/ext", base="main", title="ext", body="ext")
            gh.prs[pr["number"]]["mergeable"] = "UNKNOWN"
            gh.prs[pr["number"]]["mergeStateStatus"] = "UNKNOWN"
            rt = load_runtime_state(state)
            rt["issues"][str(issue_pr["number"])] = {
                "issue_number": issue_pr["number"],
                "stage": STAGE_CI,
                "published": {"pr_number": pr["number"], "head_sha": ext_head, "delegated_pr": True},
            }
            save_runtime_state(state, rt)
            with patch("verify_gate.MERGEABILITY_POLL_DELAYS", (0.0,)):
                ci_wait = verify_ci(state, issue_pr["number"], gh=gh)
            self.assertEqual(ci_wait["outcome"], "awaiting_ci")
            self.assertEqual(ci_wait["reason"], "mergeability_unknown")

            # 2. Target branch history rewrite -> base_drift_human!
            issue_b = gh.create_issue(title="otw:[bug] drift", body="b", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, cfg, issue_b["number"], issue_b["title"])
            wt = Path(ws["path"])
            (wt / "f.txt").write_text("1\n", encoding="utf-8")
            run_git(wt, "add", "f.txt")
            dc = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue_b["number"], ticket="tb", base_sha=ws["base_sha"])

            # Rewrite origin/main to an unrelated orphan commit so ws["base_sha"] is no longer an ancestor!
            run_git(repo, "checkout", "--orphan", "rewritten")
            (repo / "orphan.txt").write_text("rewritten\n", encoding="utf-8")
            run_git(repo, "add", "-A")
            run_git(repo, "commit", "-m", "force rewrite")
            run_git(repo, "push", "--force", "origin", "rewritten:main")

            rt = load_runtime_state(state)
            rt["issues"][str(issue_b["number"])] = {
                "issue_number": issue_b["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dc["candidate"],
            }
            save_runtime_state(state, rt)
            s1 = verify_stage1(state, issue_b["number"], commands=['python -c "print(1)"'], gh=gh)
            self.assertEqual(s1["outcome"], "human")
            self.assertEqual(s1["reason"], "base_drift_human")

    def test_qa_paths_testbot_gate_playwright_allowlist_and_publisher_plan(self):
        feat = {
            "id": "auth-flow",
            "name": "Auth Flow",
            "paths": [
                {"id": "guest-view", "profile": "guest", "requires": [], "focus": "anon page", "expected": "renders"},
                {"id": "login-redirect", "profile": "gameplay", "requires": ["login_flow"], "focus": "login", "expected": "redirects"},
            ],
        }
        validate_paths(feat)
        mk = marker(feat["paths"][0])
        self.assertEqual(read_marker({"body": f"Header\n{mk}\nFooter"}), {"id": "guest-view", "profile": "guest", "requires": []})

        # wait_guard extra backoff on unchanged release vs reset when release changes
        r1 = retry_record(None, "wait_guard", "t1", 1000, release="relA")
        self.assertEqual(r1["retry_at"], 1000 + 3600)
        r2_same = retry_record(r1, "wait_guard", "t2", 5000, release="relA")
        self.assertEqual(r2_same["retry_at"], 5000 + 3600 * 4)  # Extra step backoff on same release!
        r2_new = retry_record(r1, "wait_guard", "t2", 5000, release="relB")
        self.assertEqual(r2_new["retry_at"], 5000 + 3600 * 2)
        self.assertFalse(retry_exhausted(r2_new, 6000))
        self.assertTrue(retry_exhausted(r2_new, 1000 + 21600))

        # Testbot path allowlist
        self.assertTrue(is_testbot_allowed_path(TEST_MANIFEST_PATH))
        self.assertTrue(is_testbot_allowed_path("tests/e2e/login.spec.ts"))
        self.assertTrue(is_testbot_allowed_path("frontend/src/auth.test.tsx", playwright_root="frontend"))
        self.assertFalse(is_testbot_allowed_path("src/auth.ts"))
        self.assertFalse(is_testbot_allowed_path(".otw/features/index.json"))
        with self.assertRaises(ValueError):
            validate_testbot_paths(["tests/test_ok.py", "src/prod.py"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            head = run_git(repo, "rev-parse", "HEAD")

            # Write multi-path catalog & test manifest
            cat_file = repo / CATALOG_INDEX_PATH
            cat_file.parent.mkdir(parents=True, exist_ok=True)
            cat_doc = {
                "format": CATALOG_FORMAT_V1,
                "scope": cfg["scope"],
                "repository": "acme/demo",
                "branch": "main",
                "head": head,
                "categories": {
                    "core": [
                        {
                            "id": "auth-flow",
                            "name": "Auth Flow",
                            "priority": "P0",
                            "commit": head,
                            "change": "init",
                            "focus": "auth",
                            "paths": feat["paths"],
                        }
                    ]
                },
            }
            cat_file.write_text(json.dumps(cat_doc), encoding="utf-8")
            self.assertTrue(validate_catalog(repo, repository="acme/demo", branch="main", scope=cfg["scope"], mode="allow")["ok"])

            # One path covered by open QA session -> only the second path is recommended!
            rec = recommend_priority_targets(
                repo,
                qa_sessions=[{"title": "otw:[qa] auth-flow", "body": mk, "state": "OPEN"}],
                scope=cfg["scope"],
            )
            self.assertEqual([t["path_id"] for t in rec["qa_recommended_targets"]], ["login-redirect"])

            run_git(repo, "add", CATALOG_INDEX_PATH)
            run_git(repo, "commit", "-m", "add catalog")
            run_git(repo, "push", "origin", "main")
            # Catalog-only commit on top of catalog.head is already current -> scan plan is 'idle'!
            self.assertEqual(plan_for_config(cfg, "scan")["action"], "idle")
            # Real business code change after catalog.head -> scan plan becomes 'run'!
            (repo / "new_feature.py").write_text("FEATURE = True\n", encoding="utf-8")
            run_git(repo, "add", "new_feature.py")
            run_git(repo, "commit", "-m", "feat: add new_feature")
            run_git(repo, "push", "origin", "main")
            self.assertEqual(plan_for_config(cfg, "scan")["action"], "run")
            exact_tip = run_git(repo, "rev-parse", "HEAD")

            # Testbot gate: failing baseline records test_baseline_blocked; passing clears it; final + publication_paths succeeds!
            with self.assertRaises( Exception ):
                record_testbot_gate(
                    repo, exact_tip, "baseline", ".", ["python", "-c", "import sys; sys.exit(1)"], state_dir=state, run_id="run-fail-1"
                )
            self.assertIn("test_baseline_blocked", load_runtime_state(state))

            b_ok = record_testbot_gate(
                repo, exact_tip, "baseline", ".", ["python", "-c", "print('ok')"], state_dir=state, run_id="run-pass-1"
            )
            self.assertTrue(b_ok["baseline"])
            self.assertNotIn("test_baseline_blocked", load_runtime_state(state))

            (repo / "tests").mkdir(exist_ok=True)
            (repo / "tests" / "test_added.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
            run_git(repo, "add", "tests/test_added.py")
            f_ok = record_testbot_gate(
                repo, exact_tip, "final", ".", ["python", "-c", "print('final')"], state_dir=state, run_id="run-pass-1"
            )
            self.assertEqual(f_ok["checks"], 2)
            self.assertEqual(publication_paths(repo, exact_tip, committed=False), ["tests/test_added.py"])
            self.assertEqual(require_testbot_green(repo, exact_tip, False, state_dir=state, run_id="run-pass-1"), 2)

            # Publisher plan --precheck respects work_window drain (exits 1 when draining!)
            run_git(repo, "reset", "--hard", exact_tip)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            configure_work_window(
                state, drain=True, apply=True, now=datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc), gh=gh, orca=orca
            )
            self.assertEqual(publisher_plan_main(["--state-dir", str(state), "--role", "scan", "--precheck"]), 1)

    def test_dispatcher_prepared_worker_recheck_worker_submit_overlap_ci_origin_regression_and_pr_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(
                state,
                repo,
                ci_mode="verify-only",
                merge_policy="auto",
                verify_commit="allow",
                verify_push="allow",
                verify_merge="allow",
            )
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
            ledger = load_ledger(state)
            ledger["automations"] = {"dispatch": a_disp["id"]}
            save_ledger(state, ledger)
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Pre-launch prepared_worker: adopted if live in Orca, cleared in 0s & dispatched in same pass if unlaunched!
            i1 = gh.create_issue(title="otw:[bug] adopted", body="b1", labels=[TYPE_BUG, STAGE_TODO, "otw:attempt:0"])
            i2 = gh.create_issue(title="otw:[bug] unlaunched", body="b2", labels=[TYPE_BUG, STAGE_TODO, "otw:attempt:0"])
            live_disp = orca.worker_start(spec="s", agent="codex", worktree=f"path:{repo}", task_title="otw-dev-#1-t-adopt")
            rt = load_runtime_state(state)
            rt["issues"] = {
                "1": {
                    "issue_number": 1,
                    "stage": STAGE_TODO,
                    "prepared_worker": {
                        "role": "dev",
                        "stage": STAGE_TODO,
                        "ticket": "t-adopt",
                        "task_title": "otw-dev-#1-t-adopt",
                        "agent": "codex",
                        "prepared_at": format_utc(t),
                    },
                },
                "2": {
                    "issue_number": 2,
                    "stage": STAGE_TODO,
                    "prepared_worker": {
                        "role": "dev",
                        "stage": STAGE_TODO,
                        "ticket": "t-dead",
                        "task_title": "otw-dev-#2-t-dead",
                        "agent": "codex",
                        "prepared_at": format_utc(t),
                    },
                },
            }
            save_runtime_state(state, rt)

            p1 = run_pass(state, gh=gh, orca=orca, now=t)
            r_actions = {(e["issue"], e["action"]) for e in p1["reconciled"]}
            self.assertIn((1, "adopted_prepared_worker"), r_actions)
            self.assertIn((2, "cleared_unlaunched_prepared_worker"), r_actions)
            # Issue #2 was dispatched immediately in the SAME pass (0s recovery)!
            self.assertEqual([d["issue"] for d in p1["dispatched"]], [2])
            self.assertEqual(load_runtime_state(state)["issues"]["1"]["active_worker"]["dispatch_id"], live_disp["dispatchId"])

            # 2. worker_submit.py file-backed handoff (works even with empty/truncated worker transcript!) + out-of-tree comment
            rt2 = load_runtime_state(state)
            aw2 = rt2["issues"]["2"]["active_worker"]
            ws2 = rt2["issues"]["2"]["workspace"]
            wt2 = Path(ws2["path"])
            (wt2 / "shared.py").write_text("V = 2\n", encoding="utf-8")
            run_git(wt2, "add", "shared.py")

            # Comment file inside worktree must be rejected!
            inside_comment = wt2 / "bad_comment.md"
            inside_comment.write_text("bad", encoding="utf-8")
            run_git(wt2, "reset", "HEAD")  # unstage nothing, remove bad_comment after test
            with self.assertRaises(ValueError):
                submit_worker_result(
                    state, issue_number=2, ticket=aw2["ticket"], role="dev", outcome="fail", comment_file=inside_comment, gh=gh, wake=False
                )
            inside_comment.unlink()
            run_git(wt2, "add", "shared.py")

            # Superseded ticket must fail preflight
            with self.assertRaises(ValueError):
                preflight_worker(state, issue_number=2, ticket="wrong-ticket", role="dev")

            ext_comment = root / "dev-note.md"
            ext_comment.write_text("Fixed shared.py cleanly", encoding="utf-8")
            sub = submit_worker_result(
                state,
                issue_number=2,
                ticket=aw2["ticket"],
                role="dev",
                outcome="review",
                summary="ready for review",
                comment_file=ext_comment,
                gh=gh,
                wake=False,
            )
            self.assertTrue(sub["comment_posted"])
            self.assertIsNotNone(read_submitted_result(state, aw2["ticket"]))

            # Leave worker transcript completely EMPTY to prove dispatcher reconciles from worker-results/<ticket>.json!
            orca.workers[aw2["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw2["dispatch_id"]] = ""

            # Also test overlap avoidance: give issue #1 active worker staged_files=["shared.py"] so #2 in STAGE_REVIEW waits!
            rt_ov = load_runtime_state(state)
            rt_ov["issues"]["1"]["candidate"] = {"staged_files": ["shared.py"], "tree_sha": "a" * 40, "base_sha": ws2["base_sha"]}
            save_runtime_state(state, rt_ov)

            # Request .recheck via wake_dispatch when dispatch automation is already running
            orca.automation_run_history = {a_disp["id"]: [{"id": "r-busy", "status": "running"}]}
            w_busy = wake_dispatch(state, orca=orca, background=False)
            self.assertFalse(w_busy["woken"])
            self.assertTrue(w_busy["recheck_requested"])

            p2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=15))
            self.assertTrue(p2.get("rechecked"))
            self.assertIn(STAGE_REVIEW, gh.get_issue(2)["label_names"])
            self.assertTrue(any(e.get("action") == "wait_overlap" and e.get("issue") == 2 for e in p2["reconciled"]))
            self.assertIsNone(read_submitted_result(state, aw2["ticket"]))

            # 3. ci_origin_blocker: when branch CI turns green, ci-repair escalates `ci_origin_now_green`; removing need-human resumes!
            i_ci = gh.create_issue(
                title="otw:[ci] main CI failure",
                body=f"Commit: `{ws2['base_sha']}`\nWorkflow: `CI`",
                labels=[TYPE_CI_REPAIR, SOURCE_CI, STAGE_TODO, "otw:attempt:0"],
            )
            gh.workflow_runs.append({
                "databaseId": 5002,
                "name": "CI",
                "headBranch": "main",
                "headSha": ws2["base_sha"],
                "event": "push",
                "status": "completed",
                "conclusion": "success",
            })
            p_ci = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=30))
            self.assertTrue(any(e.get("action") == "ci_origin_blocked" and e.get("reason") == "ci_origin_now_green" for e in p_ci["reconciled"]))
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(i_ci["number"])["label_names"])
            # Human removes need-human -> next pass sets ci_origin_human_resumed and dispatches!
            gh.edit_issue_labels(i_ci["number"], remove=[LABEL_NEED_HUMAN])
            p_ci_resumed = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=45))
            self.assertTrue(any(d["issue"] == i_ci["number"] for d in p_ci_resumed["dispatched"]))

            # 4. Settle #1 so a dev slot frees up (and #2's wait_overlap clears!), then test Stage-2 regression rotation (-after-<PR>)
            orca.workers[live_disp["dispatchId"]]["state"] = "succeeded"
            orca.worker_outputs[live_disp["dispatchId"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": "t-adopt", "outcome": "human", "reason": "human_action:decision", "summary": "parked"}
            )
            i_reg = gh.create_issue(
                title="otw:[bug] regressed",
                body="r",
                labels=[TYPE_BUG, STAGE_TODO, LABEL_REGRESSION, "otw:attempt:1"],
            )
            ws_orig = ensure_issue_worktree(repo, cfg, i_reg["number"], i_reg["title"])
            rt_reg = load_runtime_state(state)
            rt_reg["issues"][str(i_reg["number"])] = {
                "issue_number": i_reg["number"],
                "stage": STAGE_TODO,
                "last_outcome": "regression",
                "workspace": ws_orig,
                "merged": {"pr_number": 55, "merge_sha": ws_orig["base_sha"]},
                "published": {"pr_number": 55, "head_sha": ws_orig["base_sha"]},
            }
            save_runtime_state(state, rt_reg)
            p_reg = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=1))
            self.assertTrue(any(d["issue"] == i_reg["number"] for d in p_reg["dispatched"]))
            rotated_ws = load_runtime_state(state)["issues"][str(i_reg["number"])]["workspace"]
            self.assertTrue(rotated_ws["branch"].endswith("-after-55"))
            self.assertEqual(rotated_ws["rotated_after_pr"], 55)

            # 5. Delegated PR merge request (`otw:type:pr`) routes to STAGE_CI and merges with zero workers!
            wt_pr = root / "ext_clone"
            run_git(root, "clone", str(bare), str(wt_pr))
            run_git(wt_pr, "checkout", "-b", "feat/delegated")
            (wt_pr / "delegated.txt").write_text("shipped\n", encoding="utf-8")
            run_git(wt_pr, "add", "delegated.txt")
            run_git(wt_pr, "-c", "user.name=Dev", "-c", "user.email=dev@example.com", "commit", "-m", "feat: delegated")
            ext_sha = run_git(wt_pr, "rev-parse", "HEAD")
            run_git(wt_pr, "push", "origin", "feat/delegated")
            ext_pr = gh.create_pr(head="feat/delegated", base="main", title="feat: delegated", body="ready")
            gh.prs[ext_pr["number"]]["headRefOid"] = ext_sha

            i_del = gh.create_issue(
                title=f"otw:[pr] merge PR #{ext_pr['number']}",
                body=f"OTW_PR_REQUEST #{ext_pr['number']} head={ext_sha} base=main",
                labels=[TYPE_PR_MERGE],
            )
            workers_before = len(orca.workers)
            p_del = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=2))
            self.assertEqual(len(orca.workers), workers_before)
            self.assertEqual(gh.get_issue(i_del["number"])["state"], "CLOSED")
            self.assertEqual(gh.get_pr(ext_pr["number"])["state"], "MERGED")
            self.assertTrue(any(e.get("action") == "routed_pr_merge_to_ci" for e in p_del["reconciled"]))

            # 6. QA recoverable wait (`wait_guard`) + release upgrade immediate lift!
            i_qa = gh.create_issue(title="otw:[qa] [P0] guard test", body="qa", labels=[TYPE_QA_SESSION, STAGE_TODO])
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=3))
            aw_qa = load_runtime_state(state)["issues"][str(i_qa["number"])]["active_worker"]
            orca.workers[aw_qa["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw_qa["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw_qa["ticket"], "outcome": "wait_guard", "summary": "blocked by guard"}
            )
            cfg_now = load_config(state)
            cfg_now["release_version"] = "rel-v1"
            save_config(state, cfg_now)
            p_qa_wait = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=4))
            self.assertTrue(any(e.get("action") == "wait:wait_guard" for e in p_qa_wait["reconciled"]))
            # Still cooling down 1 minute later under rel-v1:
            p_qa_cool = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=5))
            self.assertFalse(any(d["issue"] == i_qa["number"] for d in p_qa_cool["dispatched"]))
            # Upgrade release_version ->rel-v2 -> wait_guard lifts immediately without waiting 1 hour!
            cfg_now["release_version"] = "rel-v2"
            save_config(state, cfg_now)
            p_qa_lifted = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=5, seconds=10))
            self.assertTrue(any(d["issue"] == i_qa["number"] for d in p_qa_lifted["dispatched"]))

    def test_unified_two_step_intake_and_catalog_testcase_routing(self):
        from contracts import (
            CATALOG_FORMAT_V1,
            CATALOG_INDEX_PATH,
            SOURCE_ISSUEBOT,
            STAGE_INTAKE,
            STAGE_VERIFY_1,
            TEST_MANIFEST_FORMAT,
            TEST_MANIFEST_PATH,
            TYPE_CATALOG,
            TYPE_TESTCASE,
        )
        from intake_handoff import handoff_to_issuebot, probe_catalog_and_testcase_intake, stage_finding
        from verify_gate import verify_stage1

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(
                state,
                repo,
                scan_publish="split",
                test_publish="allow",
                merge_policy="auto",
                verify_commit="allow",
                verify_push="allow",
                verify_merge="allow",
                ci_mode="verify-only",
            )
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Zero-token catalog probe creates STAGE_INTAKE session -> run_pass fast-tracks to otw:type:catalog & dispatches `scan` worker!
            probe_cat = probe_catalog_and_testcase_intake(state, gh=gh, now=t)
            self.assertEqual(probe_cat["status"], "probed")
            self.assertEqual(probe_cat["probe"], "catalog")
            cat_probe_num = probe_cat["session_issue"]
            self.assertIn(STAGE_INTAKE, gh.get_issue(cat_probe_num)["label_names"])

            p1 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=5))
            self.assertEqual(gh.get_issue(cat_probe_num)["state"], "CLOSED")
            self.assertEqual(len(p1["dispatched"]), 1)
            self.assertEqual(p1["dispatched"][0]["role"], "scan")
            cat_issue_num = p1["dispatched"][0]["issue"]
            cat_issue = gh.get_issue(cat_issue_num)
            self.assertIn(TYPE_CATALOG, cat_issue["label_names"])
            self.assertIn(SOURCE_ISSUEBOT, cat_issue["label_names"])

            # 2. Scan worker stages illegal business source path -> handoff rejected by work-type path gate!
            rt1 = load_runtime_state(state)
            ws_cat = rt1["issues"][str(cat_issue_num)]["workspace"]
            aw_cat = rt1["issues"][str(cat_issue_num)]["active_worker"]
            wt_cat = Path(ws_cat["path"])
            (wt_cat / "illegal.py").write_text("x = 1\n", encoding="utf-8")
            run_git(wt_cat, "add", "illegal.py")
            with self.assertRaises(ValueError):
                submit_worker_result(
                    state,
                    issue_number=cat_issue_num,
                    ticket=aw_cat["ticket"],
                    role="scan",
                    outcome="verify",
                    gh=gh,
                    wake=False,
                )
            run_git(wt_cat, "reset", "HEAD", "--", "illegal.py")
            (wt_cat / "illegal.py").unlink()

            # Write valid .otw/features/index.json -> scan:verify skips Review and goes straight to STAGE_VERIFY_1!
            cat_file = wt_cat / CATALOG_INDEX_PATH
            cat_file.parent.mkdir(parents=True, exist_ok=True)
            cat_file.write_text(
                json.dumps({
                    "format": CATALOG_FORMAT_V1,
                    "scope": cfg["scope"],
                    "repository": cfg["repository"],
                    "branch": cfg["branch"],
                    "head": ws_cat["base_sha"],
                    "categories": {
                        "auth": [{
                            "id": "auth-login",
                            "name": "账号登录",
                            "priority": "P0",
                            "commit": ws_cat["base_sha"],
                            "change": "initial",
                            "focus": "login flow",
                        }]
                    },
                }),
                encoding="utf-8",
            )
            run_git(wt_cat, "add", CATALOG_INDEX_PATH)
            submit_worker_result(
                state,
                issue_number=cat_issue_num,
                ticket=aw_cat["ticket"],
                role="scan",
                outcome="verify",
                summary="catalog updated",
                gh=gh,
                wake=False,
            )
            orca.workers[aw_cat["dispatch_id"]]["state"] = "succeeded"

            p2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=15))
            self.assertIn(STAGE_VERIFY_1, gh.get_issue(cat_issue_num)["label_names"])
            self.assertTrue(load_runtime_state(state)["issues"][str(cat_issue_num)]["review"]["skipped"])

            # Verify stage-1 deterministically validates feature_catalog without needing external --check commands, then merges!
            aw_cat_v1 = load_runtime_state(state)["issues"][str(cat_issue_num)]["active_worker"]
            s1_cat = verify_stage1(state, cat_issue_num, gh=gh, require_checks=True)
            self.assertTrue(s1_cat["ok"], s1_cat)
            submit_worker_result(
                state,
                issue_number=cat_issue_num,
                ticket=aw_cat_v1["ticket"],
                role="verify",
                outcome="tested",
                gh=gh,
                wake=False,
            )
            orca.workers[aw_cat_v1["dispatch_id"]]["state"] = "succeeded"
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=25))
            self.assertEqual(gh.get_issue(cat_issue_num)["state"], "CLOSED")

            # 2b. Zero-token probe now reads newly merged catalog on origin/main (without touching repo checkout!) and probes `testcase`!
            probe_tc = probe_catalog_and_testcase_intake(state, gh=gh, now=t + timedelta(seconds=30))
            self.assertEqual(probe_tc["status"], "probed")
            self.assertEqual(probe_tc["probe"], "testcase")
            self.assertIn("auth-login", probe_tc["draft_title"])
            p_probe_tc = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=32))
            self.assertEqual(gh.get_issue(probe_tc["session_issue"])["state"], "CLOSED")
            tc_dispatched = [d for d in p_probe_tc["dispatched"] if d["role"] == "test"]
            self.assertEqual(len(tc_dispatched), 1)
            tc_num = tc_dispatched[0]["issue"]
            self.assertIn(TYPE_TESTCASE, gh.get_issue(tc_num)["label_names"])
            self.assertIn(SOURCE_ISSUEBOT, gh.get_issue(tc_num)["label_names"])

            # 3. QA exploration stages duplicate `testcase` + fresh `bug` drafts via intake_handoff -> Issuebot deduplicates testcase & creates bug!
            qa_sess = gh.create_issue(title="otw:[qa] [P0] explore auth", body="explore", labels=[TYPE_QA_SESSION, STAGE_TODO])
            p_qa = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=35))
            aw_qa = load_runtime_state(state)["issues"][str(qa_sess["number"])]["active_worker"]

            st_dup = stage_finding(
                state,
                issue_number=qa_sess["number"],
                ticket=aw_qa["ticket"],
                kind="testcase",
                title="[P0] auth-login 补充自动化测试用例",
                description="补充登录流程自动化测试",
                priority="P0",
                feature_id="auth-login",
                test_layers=["unit", "e2e"],
                gh=gh,
                now=t + timedelta(seconds=36),
            )
            self.assertEqual(st_dup["status"], "staged")
            st_bug = stage_finding(
                state,
                issue_number=qa_sess["number"],
                ticket=aw_qa["ticket"],
                kind="bug",
                title="登录失败错误码未本地化",
                description="401 返回英文原文",
                priority="P1",
                feature_id="auth-login",
                gh=gh,
                now=t + timedelta(seconds=37),
            )
            self.assertEqual(st_bug["status"], "staged")
            ho = handoff_to_issuebot(state, issue_number=qa_sess["number"], ticket=aw_qa["ticket"], wake=False)
            self.assertEqual(ho["outcome"], "intake")
            orca.workers[aw_qa["dispatch_id"]]["state"] = "succeeded"

            # Next pass transitions QA session -> STAGE_INTAKE -> deduplicates testcase (#tc_num) and creates bug -> dispatches `dev`!
            p_intake = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=45))
            self.assertEqual(gh.get_issue(qa_sess["number"])["state"], "CLOSED")
            receipt = load_runtime_state(state)["issues"][str(qa_sess["number"])]["intake_receipt"]
            by_draft = {r["draft_id"]: r for r in receipt["results"]}
            self.assertEqual(by_draft[st_dup["draft_id"]]["status"], "duplicate")
            self.assertEqual(by_draft[st_dup["draft_id"]]["issue_number"], tc_num)
            self.assertEqual(by_draft[st_bug["draft_id"]]["status"], "created")
            self.assertTrue(any(d["role"] == "dev" and d["issue"] == by_draft[st_bug["draft_id"]]["issue_number"] for d in p_intake["dispatched"]))

            # 4. Test worker cannot touch business source files; allowlisted test + manifest routes through Review -> Verify-1!
            rt_tc = load_runtime_state(state)
            ws_tc = rt_tc["issues"][str(tc_num)]["workspace"]
            aw_tc = rt_tc["issues"][str(tc_num)]["active_worker"]
            wt_tc = Path(ws_tc["path"])
            (wt_tc / "app.py").write_text("bad = True\n", encoding="utf-8")
            run_git(wt_tc, "add", "app.py")
            with self.assertRaises(ValueError):
                submit_worker_result(
                    state, issue_number=tc_num, ticket=aw_tc["ticket"], role="test", outcome="review", gh=gh, wake=False
                )
            run_git(wt_tc, "reset", "HEAD", "--", "app.py")
            (wt_tc / "app.py").unlink()

            test_file = wt_tc / "tests" / "test_auth_login.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_login():\n    assert True\n", encoding="utf-8")
            manifest_file = wt_tc / TEST_MANIFEST_PATH
            manifest_file.parent.mkdir(parents=True, exist_ok=True)
            manifest_file.write_text(
                json.dumps({
                    "format": TEST_MANIFEST_FORMAT,
                    "scope": cfg["scope"],
                    "last_verified_sha": ws_tc["base_sha"],
                    "items": {
                        "auth-login": {
                            "status": "covered",
                            "feature_commit": ws_tc["base_sha"],
                            "unit": ["tests/test_auth_login.py"],
                            "last_passed_sha": ws_tc["base_sha"],
                        }
                    },
                }),
                encoding="utf-8",
            )
            run_git(wt_tc, "add", "tests/test_auth_login.py", TEST_MANIFEST_PATH)

            # 4b. A testcase worker stages a real product defect and hands off with `--after review` (Issuebot dedup + create + Review).
            st_tc_bad = stage_finding(
                state, issue_number=tc_num, ticket=aw_tc["ticket"], kind="bug",
                title="登录页提交后无反馈", description="点击登录无任何提示", gh=gh, now=t + timedelta(seconds=50),
            )
            self.assertEqual(st_tc_bad["status"], "staged")
            bug_count_before = len(gh.issues)
            with self.assertRaises(ValueError):  # mismatched --base is rejected BEFORE creating any live bug issue
                handoff_to_issuebot(
                    state, issue_number=tc_num, ticket=aw_tc["ticket"],
                    after="review", base_sha="0" * 40, wake=False, gh=gh,
                )
            self.assertEqual(len(gh.issues), bug_count_before)
            with self.assertRaises(ValueError):  # testcase workers cannot use `--after done`
                handoff_to_issuebot(state, issue_number=tc_num, ticket=aw_tc["ticket"], after="done", wake=False, gh=gh)
            # Omitting base_sha automatically resolves the registered workspace base_sha!
            ho_tc = handoff_to_issuebot(
                state,
                issue_number=tc_num,
                ticket=aw_tc["ticket"],
                after="review",
                summary="added auth-login unit test",
                wake=False,
                gh=gh,
                now=t + timedelta(seconds=51),
            )
            self.assertEqual(ho_tc["after"], "review")
            self.assertEqual(ho_tc["receipt"]["results"][0]["status"], "created")
            self.assertIn("登录页提交后无反馈", gh.get_issue(ho_tc["receipt"]["results"][0]["issue_number"])["title"])
            orca.workers[aw_tc["dispatch_id"]]["state"] = "succeeded"

            p_rev = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=55))
            self.assertIn(STAGE_REVIEW, gh.get_issue(tc_num)["label_names"])
            aw_rev = load_runtime_state(state)["issues"][str(tc_num)]["active_worker"]
            submit_worker_result(
                state, issue_number=tc_num, ticket=aw_rev["ticket"], role="review", outcome="approved", gh=gh, wake=False
            )
            orca.workers[aw_rev["dispatch_id"]]["state"] = "succeeded"

            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=65))
            self.assertIn(STAGE_VERIFY_1, gh.get_issue(tc_num)["label_names"])
            s1_tc = verify_stage1(state, tc_num, commands=['python -c "print(1)"'], gh=gh, require_checks=True)
            self.assertTrue(s1_tc["ok"], s1_tc)

    def test_doki_qa_node_suite(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not found in PATH")
        test_file = Path(__file__).resolve().parent / "doki_qa.test.mjs"
        proc = subprocess.run(
            [node_bin, "--test", str(test_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --test doki_qa.test.mjs failed:\n{proc.stdout}\n{proc.stderr}")

    def test_dev_checks_trusted_config_worker_submit_receipts_intake_safety_publisher_plan_and_testbot_is_dev(self):
        from contracts import STAGE_VERIFY_2, TYPE_TESTCASE
        from intake_handoff import (
            parse_intake_receipt,
            parse_intake_requests,
            probe_catalog_and_testcase_intake,
            process_pending_intake,
            stage_finding,
        )
        from playwright_agents import main as pw_agents_main
        import testbot_deploy

        # 1. Malformed JSON strings in intake parsers return None cleanly
        self.assertIsNone(parse_intake_requests("{not-valid-json"))
        self.assertIsNone(parse_intake_receipt("{not-valid-json"))

        # 2. GitHubClient create_issue & create_pr never duplicate creates when post-create readback fails
        gh_calls = {"issue_create": 0, "pr_create": 0, "issue_view": 0, "pr_view": 0}

        def fake_gh_no_dup(*args, **_kw):
            if args[:2] == ("issue", "create"):
                gh_calls["issue_create"] += 1
                return "https://github.com/acme/demo/issues/321"
            if args[:2] == ("issue", "view"):
                gh_calls["issue_view"] += 1
                raise github_api.GitHubApiError("502 Bad Gateway during issue view readback")
            if args[:2] == ("pr", "create"):
                gh_calls["pr_create"] += 1
                return "https://github.com/acme/demo/pull/654"
            if args[:2] == ("pr", "view"):
                gh_calls["pr_view"] += 1
                raise github_api.GitHubApiError("502 Bad Gateway during pr view readback")
            raise AssertionError(args)

        gh_real = GitHubClient("acme/demo")
        with patch.object(github_api, "run_gh", side_effect=fake_gh_no_dup), patch.object(github_api.time, "sleep"):
            with self.assertRaises(github_api.GitHubApiError):
                gh_real.create_issue(title="otw:[bug] once", body="b")
            with self.assertRaises(github_api.GitHubApiError):
                gh_real.create_pr(head="feat/a", base="main", title="pr once", body="b")
        self.assertEqual(gh_calls["issue_create"], 1)
        self.assertEqual(gh_calls["pr_create"], 1)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, test_publish="allow")
            cfg["playwright_root"] = "frontend"
            cfg["playwright_test_dir"] = "e2e-custom"
            cfg["verify_commands"] = ['python -c "print(\'trusted-cfg-cmd\')"']
            save_config(state, cfg)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))

            # 3. dev_checks ignores untrusted <worktree>/.otw/checks.json under state_dir, uses config verify_commands & custom playwright paths
            ws = ensure_issue_worktree(repo, cfg, 1, "otw:[testcase] custom e2e")
            wt = Path(ws["path"])
            record_testbot_gate(wt, ws["base_sha"], "baseline", ".", ["python", "-c", "print(1)"], state_dir=state, run_id="r-pw")
            (wt / "frontend" / "e2e-custom").mkdir(parents=True, exist_ok=True)
            (wt / "frontend" / "e2e-custom" / "flow.spec.ts").write_text("test('ok', () => {});\n", encoding="utf-8")
            run_git(wt, "add", "frontend/e2e-custom/flow.spec.ts")

            dc_pw = run_dev_checks(
                wt,
                repository="acme/demo",
                branch="main",
                issue_number=1,
                ticket="tk-pw",
                base_sha=ws["base_sha"],
                state_dir=state,
                work_type=TYPE_TESTCASE,
            )
            self.assertTrue(dc_pw["ok"], dc_pw)
            self.assertEqual([c["command"] for c in dc_pw["commands"]], ['python -c "print(\'trusted-cfg-cmd\')"'])

            # Also verify playwright_agents.py CLI loads playwright_root & playwright_test_dir from --state-dir config.json
            record_testbot_gate(wt, ws["base_sha"], "final", ".", ["python", "-c", "print(1)"], state_dir=state, run_id="r-pw")
            with patch("sys.stdout"):
                self.assertEqual(
                    pw_agents_main(["--state-dir", str(state), "--repo", str(wt), "--base", ws["base_sha"], "--run-id", "r-pw"]),
                    0,
                )

            # Stage an untrusted .otw/checks.json on a bug worktree -> must NOT be executed when state_dir is managed!
            ws_bug = ensure_issue_worktree(repo, cfg, 2, "otw:[bug] untrusted checks")
            wt_bug = Path(ws_bug["path"])
            (wt_bug / ".otw").mkdir(parents=True, exist_ok=True)
            (wt_bug / ".otw" / "checks.json").write_text(
                json.dumps({"commands": ['python -c "import sys; sys.exit(99)"']}),
                encoding="utf-8",
            )
            run_git(wt_bug, "add", ".otw/checks.json")
            dc_safe = run_dev_checks(
                wt_bug, repository="acme/demo", branch="main", issue_number=2, ticket="tk-safe", base_sha=ws_bug["base_sha"], state_dir=state
            )
            self.assertTrue(dc_safe["ok"], dc_safe)

            # 4. preflight_worker rejects None active_worker, and worker_submit verify requires stored receipts
            rt = load_runtime_state(state)
            rt["issues"]["2"] = {"issue_number": 2, "stage": STAGE_VERIFY_1, "active_worker": None, "workspace": ws_bug, "candidate": dc_safe["candidate"]}
            save_runtime_state(state, rt)
            with self.assertRaisesRegex(ValueError, "No active worker"):
                preflight_worker(state, issue_number=2, ticket="tk-dead", role="verify")

            rt["issues"]["2"]["active_worker"] = {"ticket": "tk-v", "role": "verify"}
            save_runtime_state(state, rt)
            with self.assertRaisesRegex(ValueError, "stage-1"):
                submit_worker_result(state, issue_number=2, ticket="tk-v", role="verify", outcome="tested", wake=False)

            rt["issues"]["2"]["stage"] = STAGE_VERIFY_2
            save_runtime_state(state, rt)
            with self.assertRaisesRegex(ValueError, "stage-2 verification receipt"):
                submit_worker_result(state, issue_number=2, ticket="tk-v", role="verify", outcome="passed", wake=False)

            # 5. stage_finding rejects inactive worker before commenting, never holds state.lock during comment_issue,
            #    and process_pending_intake bypasses drain & leaves zero det-intake-* files!
            qa_issue = gh.create_issue(title="otw:[qa] [P0] intake lock check", body="q", labels=[TYPE_QA_SESSION, STAGE_TODO])
            rt = load_runtime_state(state)
            rt["issues"][str(qa_issue["number"])] = {"issue_number": qa_issue["number"], "stage": STAGE_TODO, "active_worker": None}
            save_runtime_state(state, rt)
            t_in_window = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
            with self.assertRaisesRegex(ValueError, "inactive"):
                stage_finding(
                    state,
                    issue_number=qa_issue["number"],
                    ticket="tk-none",
                    kind="bug",
                    title="x",
                    description="d",
                    gh=gh,
                    now=t_in_window,
                )
            self.assertEqual(gh.get_issue(qa_issue["number"])["comments"], [])

            rt["issues"][str(qa_issue["number"])]["active_worker"] = {"ticket": "tk-live-qa", "role": "qa"}
            save_runtime_state(state, rt)
            lock_held_during_comment: list[bool] = []
            orig_comment = gh.comment_issue

            def spy_comment(num, body, **kw):
                lock_held_during_comment.append((state / "state.lock").exists())
                return orig_comment(num, body, **kw)

            with patch.object(gh, "comment_issue", side_effect=spy_comment):
                st_res = stage_finding(
                    state,
                    issue_number=qa_issue["number"],
                    ticket="tk-live-qa",
                    kind="bug",
                    title="drain-safe staged bug",
                    description="found before drain",
                    gh=gh,
                    now=t_in_window,
                )
            self.assertEqual(st_res["status"], "staged")
            self.assertEqual(lock_held_during_comment, [False])

            # Arm --drain AFTER finding was staged -> process_pending_intake MUST still create the issue and leave 0 det-intake files!
            configure_work_window(
                state, drain=True, apply=True, now=datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc), gh=gh, orca=orca
            )
            in_done = process_pending_intake(state, issue_number=qa_issue["number"], gh=gh)
            self.assertEqual(in_done["receipt"]["results"][0]["status"], "created")
            det_files = list((state / "worker-results").glob("det-intake-*.json")) if (state / "worker-results").exists() else []
            self.assertEqual(det_files, [])
            configure_work_window(state, clear=True, apply=True, gh=gh, orca=orca)

            # 6. publisher_plan resolves remote origin/main tip when local repo_dir checkout lags, and word-bounded probe regex!
            other_clone = root / "other_clone"
            run_git(root, "clone", str(bare), str(other_clone))
            base_head = run_git(other_clone, "rev-parse", "HEAD")
            cat_p = other_clone / CATALOG_INDEX_PATH
            cat_p.parent.mkdir(parents=True, exist_ok=True)
            cat_p.write_text(
                json.dumps({
                    "format": CATALOG_FORMAT_V1,
                    "scope": cfg["scope"],
                    "repository": "acme/demo",
                    "branch": "main",
                    "head": base_head,
                    "categories": {
                        "auth": [
                            {"id": "auth-login", "name": "Login", "priority": "P0", "commit": base_head, "change": "c", "focus": "f"},
                        ]
                    },
                }),
                encoding="utf-8",
            )
            run_git(other_clone, "add", CATALOG_INDEX_PATH)
            run_git(other_clone, "-c", "user.name=Dev", "-c", "user.email=d@e.com", "commit", "-m", "remote catalog")
            run_git(other_clone, "push", "origin", "main")
            remote_tip = run_git(other_clone, "rev-parse", "HEAD")
            # Local `repo` HEAD still lags at base_head!
            self.assertNotEqual(run_git(repo, "rev-parse", "HEAD"), remote_tip)
            plan_res = plan_for_config(cfg, "scan")
            self.assertEqual(plan_res["action"], "idle")
            self.assertEqual(plan_res["tip"], remote_tip)

            # Open testcase for `auth-login-oauth` must NOT suppress `auth-login` under word-bounded regex!
            for num in list(gh.issues):
                gh.close_issue(num)
            gh.create_issue(
                title="otw:[testcase] [P0] auth-login-oauth 补充自动化测试用例",
                body="covers auth-login-oauth only",
                labels=[TYPE_TESTCASE, STAGE_TODO],
            )
            prb = probe_catalog_and_testcase_intake(state, gh=gh, now=datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc))
            self.assertEqual(prb["status"], "probed")
            self.assertEqual(prb["probe"], "testcase")
            self.assertIn("auth-login ", prb["draft_title"])

            # 7. testbot_deploy.is_dev detects releases/<digest>/scripts parent config.json and otw/* branch origin/dev!
            fake_rel_script = state / "releases" / "abc123def456" / "scripts" / "testbot_deploy.py"
            fake_rel_script.parent.mkdir(parents=True, exist_ok=True)
            cfg_dev = dict(cfg, branch="dev")
            save_config(state, cfg_dev)
            with patch.object(testbot_deploy, "__file__", str(fake_rel_script)), patch.dict(os.environ, {"OTW_STATE_DIR": ""}):
                self.assertTrue(testbot_deploy.is_dev(wt))
            # Fallback to git inside otw/* worktree when no state_dir/releases config exists
            unmanaged_script = root / "standalone" / "scripts" / "testbot_deploy.py"
            run_git(wt, "update-ref", "refs/remotes/origin/dev", ws["base_sha"])
            with patch.object(testbot_deploy, "__file__", str(unmanaged_script)), patch.dict(os.environ, {"OTW_STATE_DIR": ""}):
                self.assertTrue(testbot_deploy.is_dev(wt))

    def test_worker_submit_comment_after_intake_draft_drain_testcase_bug_staging_and_clean_scan_test_transitions(self):
        import io
        from contracts import TRANSITIONS, TYPE_CATALOG, TYPE_TESTCASE
        from intake_handoff import handoff_to_issuebot, stage_finding
        import testbot_gate

        for expected_key in (
            "scan:done",
            "feature:done",
            "test:done",
            "testcase:done",
            "test:awaiting_deploy",
            "testcase:awaiting_deploy",
        ):
            self.assertIn(expected_key, TRANSITIONS)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, scan_publish="split", test_publish="allow")
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. worker_submit.py --comment-file MUST post after intake_handoff.py stage (which shares ticket with event="intake_draft")
            qa_iss = gh.create_issue(title="otw:[qa] [P0] comment check", body="q", labels=[TYPE_QA_SESSION, STAGE_TODO])
            run_pass(state, gh=gh, orca=orca, now=t)
            aw_qa = load_runtime_state(state)["issues"][str(qa_iss["number"])]["active_worker"]
            st_q = stage_finding(
                state,
                issue_number=qa_iss["number"],
                ticket=aw_qa["ticket"],
                kind="bug",
                title="草稿后仍应发送总结评论",
                description="draft body",
                gh=gh,
                now=t,
            )
            self.assertEqual(st_q["status"], "staged")
            report_md = root / "qa-summary.md"
            report_md.write_text("QA 完整巡检报告正文", encoding="utf-8")
            sub_first = submit_worker_result(
                state,
                issue_number=qa_iss["number"],
                ticket=aw_qa["ticket"],
                role="qa",
                outcome="done",
                summary="done",
                comment_file=report_md,
                gh=gh,
                wake=False,
            )
            self.assertTrue(sub_first["comment_posted"])
            # Retrying exact same (ticket, role, outcome) IS deduplicated
            sub_retry = submit_worker_result(
                state,
                issue_number=qa_iss["number"],
                ticket=aw_qa["ticket"],
                role="qa",
                outcome="done",
                summary="done",
                comment_file=report_md,
                gh=gh,
                wake=False,
            )
            self.assertFalse(sub_retry["comment_posted"])
            orca.workers[aw_qa["dispatch_id"]]["state"] = "succeeded"
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=5))

            # 2. Zero-diff scan:done & test:awaiting_deploy -> test:done transitions close cleanly without unrecognized_result!
            cat_iss = gh.create_issue(title="otw:[catalog] already synced", body="c", labels=[TYPE_CATALOG, STAGE_TODO])
            tc_iss = gh.create_issue(title="otw:[testcase] [P0] auth-login 补测", body="tc", labels=[TYPE_TESTCASE, STAGE_TODO])
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=10))
            rt_mid = load_runtime_state(state)
            aw_cat = rt_mid["issues"][str(cat_iss["number"])]["active_worker"]
            ws_cat_path = Path(rt_mid["issues"][str(cat_iss["number"])]["workspace"]["path"])
            self.assertTrue(ws_cat_path.exists())
            submit_worker_result(
                state, issue_number=cat_iss["number"], ticket=aw_cat["ticket"], role="scan", outcome="done",
                summary="清单已对齐基线", gh=gh, wake=False,
            )
            orca.workers[aw_cat["dispatch_id"]]["state"] = "succeeded"

            aw_tc1 = rt_mid["issues"][str(tc_iss["number"])]["active_worker"]
            submit_worker_result(
                state, issue_number=tc_iss["number"], ticket=aw_tc1["ticket"], role="test", outcome="awaiting_deploy",
                summary="等待部署对齐", gh=gh, wake=False,
            )
            orca.workers[aw_tc1["dispatch_id"]]["state"] = "succeeded"

            p_clean = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=15))
            self.assertEqual(gh.get_issue(cat_iss["number"])["state"], "CLOSED")
            self.assertFalse(ws_cat_path.exists())  # Clean unused worktree auto-cleaned on scan:done!
            self.assertIn(STAGE_TODO, gh.get_issue(tc_iss["number"])["label_names"])
            self.assertTrue(any(e.get("action") == "wait:deploy" and e.get("issue") == tc_iss["number"] for e in p_clean["reconciled"]))

            # 3. During --drain:
            #    - publisher_plan.py WITHOUT --precheck returns action="run" (not window_stopped!)
            #    - publisher_plan.py WITH --precheck --role test and test_publish="deny" returns publish_denied (exit 1)
            #    - active testcase worker CAN stage kind="bug", whereas QA session returns draining!
            qa_drain = gh.create_issue(title="otw:[qa] [P0] in drain batch", body="qd", labels=[TYPE_QA_SESSION, STAGE_TODO])
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=10))  # dispatches both tc_iss & qa_drain
            configure_work_window(state, drain=True, apply=True, now=t + timedelta(minutes=10, seconds=5), gh=gh, orca=orca)

            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc_worker = publisher_plan_main(["--state-dir", str(state), "--repo", str(repo), "--role", "test"])
            self.assertEqual(rc_worker, 0)
            self.assertEqual(json.loads(buf.getvalue())["action"], "run")

            aw_qa_drain = load_runtime_state(state)["issues"][str(qa_drain["number"])]["active_worker"]
            qa_blocked = stage_finding(
                state, issue_number=qa_drain["number"], ticket=aw_qa_drain["ticket"], kind="bug",
                title="QA 收尾期禁止新增缺陷", description="blocked", gh=gh, now=t + timedelta(minutes=10, seconds=10),
            )
            self.assertEqual(qa_blocked["status"], "draining")

            rt_tc_drain = load_runtime_state(state)["issues"][str(tc_iss["number"])]
            aw_tc_drain = rt_tc_drain["active_worker"]
            ws_tc_drain = rt_tc_drain["workspace"]
            wt_tc_drain = Path(ws_tc_drain["path"])
            (wt_tc_drain / "tests").mkdir(exist_ok=True)
            (wt_tc_drain / "tests" / "test_drain.py").write_text("def test_d():\n    assert True\n", encoding="utf-8")
            run_git(wt_tc_drain, "add", "tests/test_drain.py")

            tc_allowed = stage_finding(
                state, issue_number=tc_iss["number"], ticket=aw_tc_drain["ticket"], kind="bug",
                title="收尾批次内补测发现的真实产品缺陷", description="repro", gh=gh, now=t + timedelta(minutes=10, seconds=12),
            )
            self.assertEqual(tc_allowed["status"], "staged")
            ho_drain = handoff_to_issuebot(
                state, issue_number=tc_iss["number"], ticket=aw_tc_drain["ticket"],
                after="review", base_sha=ws_tc_drain["base_sha"], gh=gh, wake=False, now=t + timedelta(minutes=10, seconds=15),
            )
            self.assertEqual(ho_drain["receipt"]["results"][0]["status"], "created")

            configure_work_window(state, clear=True, apply=True, gh=gh, orca=orca)
            configure_work_window(state, schedule="off", apply=True, gh=gh, orca=orca)
            cfg_deny = load_config(state)
            cfg_deny["test_publish"] = "deny"
            save_config(state, cfg_deny)
            buf_deny = io.StringIO()
            with patch("sys.stdout", buf_deny):
                rc_deny = publisher_plan_main(["--state-dir", str(state), "--role", "test", "--precheck"])
            self.assertEqual(rc_deny, 1)
            self.assertEqual(json.loads(buf_deny.getvalue())["action"], "publish_denied")

            # 4. testbot_gate.py main() catches RuntimeError cleanly with exit code 1
            with (
                patch.object(testbot_gate, "record", side_effect=RuntimeError("local server failed to boot")),
                patch("sys.stderr", io.StringIO()) as err_buf,
            ):
                with self.assertRaises(SystemExit) as cm:
                    testbot_gate.main(["--repo", str(repo), "--base", run_git(repo, "rev-parse", "HEAD"), "--phase", "baseline", "--", "pytest"])
                self.assertEqual(cm.exception.code, 1)
                self.assertIn("Testbot gate blocked: local server failed to boot", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
