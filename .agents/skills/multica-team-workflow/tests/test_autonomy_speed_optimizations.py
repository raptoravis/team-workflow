"""Regression tests for speed, token consumption, bug fixes, and autonomous issue progression."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import differential  # noqa: E402
import dispatch_runtime  # noqa: E402
import dispatcher  # noqa: E402
import execution_environment  # noqa: E402
import external_intake  # noqa: E402
import general_followup  # noqa: E402
import intake_handoff  # noqa: E402
import multica_api  # noqa: E402
import native_contract as contract  # noqa: E402
import native_dispatch as nd  # noqa: E402
import native_verify as nv  # noqa: E402
import project_rsi  # noqa: E402
import project_rsi_cases as rsi_cases  # noqa: E402
import project_rsi_regression as rsi_regression  # noqa: E402
import project_rsi_reverify as rsi_reverify  # noqa: E402
import project_rsi_worker as rsi_worker  # noqa: E402
import rsi_queue  # noqa: E402
import work_handoff  # noqa: E402
import test_native_dispatch as tnd  # noqa: E402
import test_project_rsi as tpr  # noqa: E402


class AutonomyAndSpeedOptimizationsTests(unittest.TestCase):
    def test_contradictory_stages_require_nonempty_handoff_evidence(self):
        for valid in (True, False):
            with self.subTest(valid=valid):
                cfg, io, issue = tnd.NativeDispatchTests()._finished_dev()
                meta = issue["metadata"]
                issue.update(status="in_review", assignee_id=None)
                issue["labels"].extend(row for row in io.labels if row["name"] in {
                    "mtw:review:pending", "mtw:verify:stage-1",
                })
                if not valid:
                    del meta["mtw_candidate"]
                meta.update(mtw_consumed=meta["mtw_ticket"],
                            mtw_next=f"{meta['mtw_ticket']}|mtw:review:pending|{meta.get('mtw_candidate', '')}")
                nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                if valid:
                    self.assertEqual(issue["assignee_id"], "agent-review")
                    self.assertNotIn("mtw:verify:stage-1", contract.issue_labels(issue))
                else:
                    self.assertIn(nd.NEED_HUMAN_LABEL, contract.issue_labels(issue))

    def test_batched_diff_uses_only_file_headers_for_span_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", "-c", "core.autocrlf=false", *args], cwd=root, text=True).strip()

            git("init", "--quiet")
            first, second = root / "a 中文.txt", root / "b.txt"
            first.write_bytes(b"-- a/b.txt\nunchanged\n")
            second.write_bytes(b"unchanged\nold\n")
            git("add", ".")
            base = git("write-tree")
            first.write_bytes(b"new\nunchanged\n")
            second.write_bytes(b"unchanged\nnew\n")
            git("add", ".")
            tree = git("write-tree")
            self.assertEqual(
                dispatch_runtime._text_merge_spans(base, tree, [first.name, second.name], cwd=root),
                {first.name: [[1, 1]], second.name: [[2, 1]]},
            )

    def test_parent_setup_recognizes_installers_only(self):
        for command in (["uv", "sync"], ["npm.cmd", "--prefix", "frontend", "ci"], ["pnpm", "install"]):
            self.assertTrue(nv._is_dependency_setup(command), command)
        for command in (["other", "install"], ["npm", "run", "install"], ["yarn", "run", "ci"]):
            self.assertFalse(nv._is_dependency_setup(command), command)

    def test_is_real_cli_recognizes_marked_wrappers_and_passthrough_io_without_matching_mocks(self):
        self.assertTrue(multica_api.is_real_cli(multica_api._REAL_CLI))
        self.assertFalse(multica_api.is_real_cli(MagicMock()))

        def wrapper(*args, **kwargs):
            return None

        self.assertFalse(multica_api.is_real_cli(wrapper))
        wrapper._is_real_cli = True
        self.assertTrue(multica_api.is_real_cli(wrapper))

        real_verify_io = nv.VerifyIO(workspace_id="ws-1", cli_fn=None)
        mock_verify_io = nv.VerifyIO(workspace_id="ws-1", cli_fn=MagicMock())
        self.assertTrue(multica_api.is_real_cli(real_verify_io.cli))
        self.assertFalse(multica_api.is_real_cli(mock_verify_io.cli))

    def test_local_capabilities_caches_probes_and_returns_isolated_copies(self):
        calls = []

        def fake_which(cmd):
            calls.append(cmd)
            return f"/usr/bin/{cmd}" if cmd in ("git", "node") else None

        with patch.object(execution_environment.shutil, "which", fake_which):
            execution_environment._LOCAL_CAPS_CACHE = None
            first = execution_environment.local_capabilities()
            count_after_first = len(calls)
            self.assertGreater(count_after_first, 0)
            first["tools"].append("mutated")
            second = execution_environment.local_capabilities()
            self.assertEqual(len(calls), count_after_first)
            self.assertNotIn("mutated", second["tools"])
            self.assertEqual(second["tools"], ["git", "node"])

    def test_contract_base_drift_waits_on_pending_mergeability_and_ci_ignores_optional_skipped(self):
        # Pending mergeability (None) on an existing PR with merge_state="BLOCKED" must wait, not escalate human.
        self.assertEqual(
            contract.base_drift_action(
                "configured",
                same_base=False,
                base_is_ancestor=True,
                mergeable=None,
                merge_state="BLOCKED",
            ),
            "wait",
        )
        # Pre-PR without mergeable, merge_state, or clean_merge still returns human.
        self.assertEqual(
            contract.base_drift_action(
                "configured",
                same_base=False,
                base_is_ancestor=True,
                clean_merge=None,
                mergeable=None,
                merge_state=None,
            ),
            "human",
        )

        # Case-insensitive filesystem path collision must not be treated as disjoint.
        self.assertFalse(contract.is_disjoint_drift_paths(["src/Foo.ts"], ["src/foo.ts"]))
        self.assertFalse(contract.is_disjoint_drift_paths(["src/a.ts"], [".GitHub/workflows/ci.yml"]))
        self.assertTrue(contract.is_disjoint_drift_paths(["src/Foo.ts"], ["src/Bar.ts"]))

    def test_prior_ticket_human_action_does_not_poison_rsi_eligibility_or_triage(self):
        current_ticket = "200.n2.dev.agent-dev"
        prior_decision = "100.n1.dev.agent-dev:decision"
        self.assertFalse(
            project_rsi.human_decision({"mtw_ticket": current_ticket, "mtw_human_action": prior_decision})
        )
        self.assertTrue(
            project_rsi.human_decision({"mtw_ticket": current_ticket, "mtw_human_action": f"{current_ticket}:decision"})
        )
        self.assertTrue(
            project_rsi.human_decision({"mtw_ticket": current_ticket, "mtw_human_action": "unscoped-decision"})
        )

        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg)
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d._inspect_pools()
        claim = {"ticket": current_ticket, "role": "dev", "agent": "agent-dev", "run_id": "run-2"}
        item = io.add_issue(
            "bug-1",
            status="in_progress",
            assignee="agent-dev",
            labels=("mtw:type:bug", "mtw:source:issuebot", "mtw:attempt:0"),
            metadata={
                "mtw_native_scope": io.scope,
                "mtw_ticket": current_ticket,
                "mtw_native_claim": json.dumps(claim),
                "mtw_human_action": prior_decision,
            },
        )
        notice = {"ticket": current_ticket, "reason": "worker_reported_human:dev", "consume": True}
        self.assertTrue(rsi_queue.eligible(d, item, notice))
        item["metadata"]["mtw_human_action"] = f"{current_ticket}:decision"
        self.assertFalse(rsi_queue.eligible(d, item, notice))

    def test_rsi_queue_promotes_terminal_non_recovering_outcomes_to_prevent_deadlock(self):
        source = {"id": "issue-1", "metadata": {}}
        entry = {"ticket": "100.n.dev.a", "reason": "worker_reported_human:dev"}
        for case in (
            {"analysis_run": "r1", "status": "diagnosed", "application": "verification_failed"},
            {"analysis_run": "r1", "status": "diagnosed", "application": "revision_budget_exhausted"},
            {"analysis_run": "r1", "status": "failed", "report_rejected": True},
            {"analysis_run": "r1", "status": "applied", "push": {"status": "ci_failed"}},
        ):
            self.assertTrue(rsi_queue._promotable_case(source, entry, case, {}), case)

        # Exhausted MAX_AUTO_ROUNDS on diagnosis_recorded also promotes out of mtw_rsi_pending.
        now_ts = 1_800_000_000
        exhausted_cases = {
            f"{i:032x}": {"issue": "issue-1", "at": now_ts - i * 60, "budget": "automatic", "packet": {}}
            for i in range(rsi_cases.MAX_AUTO_ROUNDS)
        }
        diag_case = {
            "analysis_run": "r3",
            "at": now_ts,
            "status": "diagnosed",
            "application": "diagnosis_recorded",
            "report": {"action": "diagnosed"},
        }
        self.assertTrue(rsi_queue._promotable_case(source, entry, diag_case, exhausted_cases))

    def test_review_transient_recovery_and_rsi_reverify_testcase_catalog_support(self):
        fx = tpr.ProjectRSI()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.state["review"] = ["review"]
        fx.state["embedded"]["pools"]["review"] = [{"id": "review", "name": "mtw:review-codex", "role": "review", "runtime_id": "rt"}]
        rev_ticket = "300.n1.review.review"
        cand = f"100.d.dev.dev:{tnd.SHA_BASE}:{tnd.SHA_BASE}:-:-:{tnd.SHA_TREE}"
        rev_claim = {
            "ticket": rev_ticket,
            "role": "review",
            "stage": "mtw:review:pending",
            "agent": "review",
            "state": "assigned",
            "run_id": "run",
            "input": cand,
        }
        fx.issue.update(
            status="blocked",
            assignee_id=fx.state["tech_lead"],
            labels=[{"name": "mtw:type:bug"}, {"name": "mtw:review:pending"}, {"name": "mtw:need-human", "id": "human"}],
        )
        fx.issue["metadata"].update(
            mtw_ticket=rev_ticket,
            mtw_human_action="100.old.dev.dev:decision",
            mtw_consumed=rev_ticket,
            mtw_candidate=cand,
            mtw_native_retry_run="run",
            mtw_native_claim=json.dumps(rev_claim),
            mtw_pending_human_notice=json.dumps({
                "ticket": rev_ticket,
                "owner": "review",
                "consume": True,
                "reason": "infrastructure_retry_exhausted:run",
            }),
        )
        fx.run.update(
            id="run",
            agent_id="review",
            status="failed",
            started_at=None,
            failure_reason="agent_error.provider_network",
            completed_at=fx.at(-5),
        )
        fx.agent.update(id="review", name="mtw:review-codex")
        workers = {"review": {"id": "review", "name": "mtw:review-codex", "role": "review", "runtime_id": "rt"}}
        with patch("general_control.matches_scope", return_value=True), \
                patch("general_control.unblock_plan", return_value={"target": "i", "stage": "mtw:review:pending", "resume_status": "in_review"}):
            rec = project_rsi.recovery(
                fx.state, fx.issue, fx.api, workers, [(fx.now, "ok")], {}, fx.now,
            )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["stage"], "mtw:review:pending")

        # Stage-1 reverify supports testcase & catalog (skip-review) and infrastructure_retry_exhausted.
        v_ticket = "400.n1.verify.agent-verify"
        scan_ticket = "100.c.scan.agent-scan"
        scan_cand = f"{scan_ticket}:{tnd.SHA_BASE}:{tnd.SHA_BASE}:-:-:{tnd.SHA_TREE}"
        skip_rev = f"skip-review:{scan_cand}"
        v_claim = {
            "ticket": v_ticket,
            "role": "verify",
            "stage": "mtw:verify:stage-1",
            "agent": "agent-verify",
            "state": "assigned",
            "run_id": "rv1",
            "input": skip_rev,
        }
        state = {
            "project": "proj-1",
            "workspace": "ws-1",
            "repository": "github.com/a/b",
            "branch": "dev",
            "control_issue": "ctrl-1",
        }
        scope = contract.scope_digest(state)
        ws_raw = json.dumps({"version": 1, "state": "ready", "scope": scope, "issue": "issue-cat", "path": "/wt/cat", "branch": "mtw/cat"})
        pending_raw = json.dumps({
            "id": "a" * 32,
            "issue": "issue-cat",
            "scope": scope,
            "ticket": v_ticket,
            "run": "rv1",
            "owner": "agent-verify",
            "status": "in_review",
            "consume": True,
            "reason": "infrastructure_retry_exhausted:rv1",
        })
        cat_issue = {
            "id": "issue-cat",
            "workspace_id": "ws-1",
            "project_id": "proj-1",
            "revision": 3,
            "description": "Catalog scan",
            "creator_type": "agent",
            "creator_id": "agent-issue",
            "status": "in_review",
            "assignee_id": None,
            "labels": [{"name": "mtw:type:catalog"}, {"name": "mtw:source:issuebot"}, {"name": "mtw:verify:stage-1"}],
            "metadata": {
                "mtw_native_scope": scope,
                "mtw_ticket": v_ticket,
                "mtw_consumed": v_ticket,
                "mtw_candidate": scan_cand,
                "mtw_reviewed": skip_rev,
                "mtw_review_input": skip_rev,
                "mtw_next": f"{scan_ticket}|mtw:verify:stage-1|{skip_rev}",
                "mtw_issue_workspace": ws_raw,
                "mtw_native_claim": json.dumps(v_claim),
                "mtw_rsi_pending": pending_raw,
            },
        }
        case = {
            "issue": "issue-cat",
            "status": "applied",
            "application": "deployed",
            "applied_at": "2027-01-02T00:00:00Z",
            "analysis_run": "rsi-run-1",
            "report": {"action": "patch"},
            "push": {"status": "ci_passed"},
            "fingerprint": rsi_cases.fingerprint(cat_issue),
            "packet": {
                "revision": 3,
                "description": "Catalog scan",
                "facts": dict(cat_issue["metadata"], mtw_native_claim=v_claim),
            },
        }
        self.assertTrue(rsi_reverify.matches(cat_issue, case, state))
        with patch.dict(cat_issue["metadata"], mtw_review_input="different"):
            self.assertFalse(rsi_reverify.matches(cat_issue, case, state))
        with patch.dict(cat_issue["metadata"], mtw_native_preflight="broken"):
            self.assertFalse(rsi_reverify.matches(cat_issue, case, state))

    def test_rsi_worker_compact_context_and_regression_filesystem_paths(self):
        rel = "a" * 24
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            guest_file = home / "releases" / rel / "scripts" / "doki_qa.mjs"
            guest_file.parent.mkdir(parents=True, exist_ok=True)
            guest_file.write_bytes(b"// guest helper\n")
            state = {"workspace": "ws-1", "embedded": {"pools": {"qa": [{"id": "q1"}]}}}
            binding = {"release": rel}
            agent_fs = {"id": "q1", "workspace_id": "ws-1", "instructions": f'node "{guest_file}"'}
            agent_uri = {"id": "q1", "workspace_id": "ws-1", "instructions": f"helper {guest_file.as_uri()}"}
            self.assertEqual(rsi_regression.qa_versions(home, state, binding, lambda *a: agent_fs), [rel])
            self.assertEqual(rsi_regression.qa_versions(home, state, binding, lambda *a: agent_uri), [rel])
            other = home / "other" / guest_file.relative_to(home)
            for instructions in (f'node "{other}"', f'{guest_file.as_uri()} node "{str(guest_file).replace(rel, "b" * 24)}"'):
                with self.subTest(instructions=instructions), self.assertRaises(ValueError):
                    rsi_regression.qa_versions(home, state, binding, lambda *a: dict(agent_fs, instructions=instructions))

            case_key = "b" * 32
            case = {
                "issue": "iid-1",
                "identifier": "DEMO-1",
                "fingerprint": "fp-1",
                "packet": {"facts": {}, "comments": ["huge" * 500]},
            }
            auth_tuple = ({"autopilot_id": "ap-1"}, {}, {"id": "run-1"}, {"cases": {case_key: case}}, (case_key, case))
            buf = []
            with patch.object(rsi_worker, "installed_home", return_value=home), \
                    patch.object(rsi_worker, "authorize", return_value=auth_tuple), \
                    patch.object(rsi_worker.api, "cli", return_value={"autopilot": {"status": "active"}}), \
                    patch("builtins.print", side_effect=lambda s: buf.append(s)):
                rc = rsi_worker.main(["context", "--compact"])
            self.assertEqual(rc, 0)
            out = json.loads(buf[0])
            self.assertEqual(out["case"], case_key)
            self.assertEqual(out["identifier"], "DEMO-1")
            self.assertNotIn("comments", out)

    def test_dispatch_deterministic_overlap_error_routes_to_stage2_and_caches_gh_reads(self):
        cfg, io = tnd.NativeDispatchTests()._merge_ready()
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        # Verify _gh_cache deduplicates _gh_pr_view within one pass and returns isolated copies.
        gh_calls = []
        orig_read = d._read_github

        def counting_gh(*args, **kwargs):
            gh_calls.append(args)
            if args[:2] == ("pr", "view"):
                return {"number": 42, "state": "OPEN", "headRefOid": tnd.SHA_COMMIT}
            return orig_read(*args, **kwargs)

        with patch.object(d, "_read_github", side_effect=counting_gh):
            p1 = d._gh_pr_view(42)
            p2 = d._gh_pr_view(42)
            self.assertEqual(p1, p2)
            p1["mutated"] = True
            self.assertNotIn("mutated", d._gh_pr_view(42))
            self.assertEqual(len([c for c in gh_calls if c[:2] == ("pr", "view")]), 1)

        # Deterministic ValueError in _gh_merge_file_overlap waits initially, then routes to stage-2 once observation grace expires.
        merged_sha = "d" * 40
        other_tree = "f" * 40
        item = io.issues["bug-ci"]
        d._verify_control()
        d._ensure_labels()
        pr_state = {
            "number": 909,
            "state": "MERGED",
            "isDraft": False,
            "headRefName": "fix/issue-bug-ci",
            "headRefOid": tnd.SHA_COMMIT,
            "baseRefName": "dev",
            "isCrossRepository": False,
            "mergeCommit": {"oid": merged_sha},
        }
        with patch.object(d, "_gh_pr_view", return_value=pr_state), \
                patch.object(d, "_gh_strict_branch_protected", return_value=False), \
                patch.object(d, "_gh_branch_tip", return_value=merged_sha), \
                patch.object(d, "_gh_is_ancestor", return_value=True), \
                patch.object(d, "_gh_pr_checks", return_value=[{"name": "ci", "state": "SUCCESS"}]), \
                patch.object(d, "_gh_commit_tree", return_value=tnd.SHA_TREE), \
                patch.object(d, "_gh_commit", return_value={"sha": merged_sha, "tree": {"sha": other_tree}, "parents": [{"sha": tnd.SHA_BASE}]}), \
                patch.object(d, "_gh_merge_file_overlap", side_effect=ValueError("compare_files_truncated:300")), \
                patch.object(d, "_cleanup_after_merge"):
            d.ci_policy = {"ci_mode": "configured", "ci_checks": ["ci"]}
            d._poll_ci_or_merge_wait(item)
            self.assertIn("mtw:verify:ci", contract.issue_labels(io.issues["bug-ci"]))
            io.now_dt = io.now_dt + timedelta(seconds=nd.MERGE_OBSERVATION_SECONDS + 5)
            d._poll_ci_or_merge_wait(io.issues["bug-ci"])
        self.assertIn("mtw:verify:stage-2", contract.issue_labels(io.issues["bug-ci"]))
        self.assertNotIn(nd.NEED_HUMAN_LABEL, contract.issue_labels(io.issues["bug-ci"]))

    def test_idle_explorer_wake_suppressed_when_qa_already_idle_on_same_tip(self):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg)
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.require_live_trigger = True
        d.explore_agent_id = "agent-explore"
        d.pools["issue"] = [{"id": "agent-issue"}]
        d._autopilots = {"qa": {"id": "ap-qa", "status": "active", "project_id": cfg["project"], "assignee_id": "agent-explore"}}
        d._control_meta = {
            "mtw_native_qa_health": json.dumps({
                "utc": io.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "dispatched": 0,
                "idle_tip": tnd.SHA_TIP,
            })
        }
        with patch.object(d, "_gh_branch_tip", return_value=tnd.SHA_TIP) as tip_mock:
            d._wake_idle_explorer([])
        tip_mock.assert_called_once()
        self.assertFalse(any(c[:2] == ("autopilot", "trigger") for c in io.calls))

    def test_worker_submit_auto_converts_execution_environment_human_to_retry(self):
        iid = "issue-env"
        agent = "agent-dev"
        ticket = "100.n1.dev.agent-dev"
        run_id = "run-env-1"
        issue = {
            "id": iid,
            "workspace_id": "ws-1",
            "project_id": "proj-1",
            "status": "in_progress",
            "assignee_id": agent,
            "description": 'Needs macOS\nMTW_EXECUTION_REQUIREMENTS {"version":1,"os":["macos"]}\n',
            "labels": [{"name": "mtw:type:bug"}, {"name": "mtw:source:issuebot"}],
            "metadata": {
                "mtw_native_scope": "scope-1",
                "mtw_ticket": ticket,
                "mtw_native_claim": json.dumps({"agent": agent, "role": "dev", "ticket": ticket, "run_id": run_id, "state": "assigned"}),
            },
        }

        def fake_cli(*args, stdin=None):
            if args[:2] == ("issue", "get"):
                return json.loads(json.dumps(issue))
            if args[:2] == ("issue", "runs"):
                return [{"id": run_id, "agent_id": agent, "status": "running"}]
            if args[:3] == ("issue", "metadata", "set"):
                k = args[args.index("--key") + 1]
                v = args[args.index("--value") + 1]
                issue["metadata"][k] = v
                return json.loads(json.dumps(issue))
            raise AssertionError(f"Unexpected CLI call: {args}")

        with patch.object(execution_environment, "local_capabilities", return_value={"version": 1, "os": "windows", "python": "3.13.0", "tools": ["git"]}):
            out = dispatch_runtime.worker_submit(
                fake_cli, iid, ticket, "dev", agent, "human", human_action="environment",
                now=datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(out["outcome"], "retry")
        self.assertEqual(issue["metadata"]["mtw_result"], f"{ticket}:retry")
        self.assertNotIn("mtw_human_action", issue["metadata"])
        pf = json.loads(issue["metadata"]["mtw_native_preflight"])
        self.assertEqual(pf["status"], "blocked")
        self.assertTrue(any(r.startswith("execution_environment:os:") for r in pf["reasons"]))

    def test_verify_parent_failures_setup_and_multi_reason_retry_and_handoff_optimizations(self):
        io = nv.VerifyIO(workspace_id="ws-1")
        verifier = nv.NativeVerifier(
            workspace="ws-1", project="p", repository="a/b", branch="dev",
            agent_id="v", tech_lead="lead", issue_id="i", io=io,
        )
        # Multi-reason transient failure list is retryable, mixed non-transient is not.
        self.assertTrue(verifier._is_retryable_reasons(["ci_origin_unverified", "creator_lookup_unavailable"]))
        self.assertFalse(verifier._is_retryable_reasons(["ci_origin_unverified", "tree_mismatch"]))

        # Setup rows run before failed test command in _verify_parent_failures.
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt"
            wt.mkdir()
            subprocess.run(["git", "init", "--quiet"], cwd=wt, check=True)
            subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false",
                 "commit", "--quiet", "--allow-empty", "-m", "parent"],
                cwd=wt, check=True,
            )
            parent_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=wt, text=True).strip()
            ev_dir = (Path(tmp) / "ev").resolve()
            ev_dir.mkdir()
            verifier._load_context = lambda: {"reasons": [], "stage": "mtw:verify:stage-2"}
            verifier._current_assignment = lambda ctx, require_active=True: {"id": "i"}
            setup_rows = [{"index": 0, "command": [sys.executable, "-c", "from pathlib import Path; Path('built.flag').write_text('ok')"]}]
            failed_rows = [{
                "index": 1,
                "command": [sys.executable, "-c", "import sys; from pathlib import Path; sys.exit(int(Path('built.flag').exists()))"],
                "exit_code": 1,
            }]
            ok, parent_results = verifier._verify_parent_failures(str(wt), ev_dir, parent_sha, failed_rows, setup_rows=setup_rows)
            self.assertTrue(ok)
            self.assertEqual(len(parent_results), 1)

        # work_handoff emits handoff_ref even for small (<512 B) payloads.
        small_item = {
            "id": "i1",
            "metadata": {
                "mtw_native_scope": "s1",
                work_handoff.ACCEPTANCE: json.dumps({
                    "version": 1,
                    "scope": "s1",
                    "issue": "i1",
                    "ticket": "t1",
                    "run": "r1",
                    "plan": {"version": 1, "scope": "short", "criteria": [{"check": "c", "positive": "p", "negative": "n"}], "resources": [], "post_merge": []},
                }),
            },
        }
        ev = work_handoff.worker_evidence("dev", small_item)
        self.assertIn("handoff_ref", ev)
        self.assertEqual(work_handoff.worker_evidence("dev", small_item, known=ev["handoff_ref"]), {"handoff_unchanged": True})

        # differential.hint omits FORMAT when differential_required is False.
        cand = {"base": "a" * 40, "tree": "b" * 40, "raw": "raw"}
        hint_unset = differential.hint({"work_type": contract.QA_OPTIMIZATION_LABEL, "meta": {}}, cand)
        self.assertFalse(hint_unset["differential_required"])
        self.assertNotIn("--baseline-report", hint_unset["differential_instructions"])

        # external_intake.signed_by re-raises transient transport errors instead of returning None.
        signed_item = {
            "id": "ext-9",
            "project_id": "proj-1",
            "creator_type": "member",
            "creator_id": "u1",
            "title": "Req",
            "description": "Body",
            "labels": [{"name": external_intake.SOURCE}, {"name": "mtw:type:feature"}],
            "metadata": {
                "mtw_native_scope": "s1",
                external_intake.KEY: json.dumps({"kind": "feature", "agent": "issuebot-1", "comment": "c1", "run": "r1"}),
            },
        }
        with self.assertRaises(RuntimeError):
            external_intake.signed_by(
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("503 service unavailable")),
                signed_item,
                "s1",
                "proj-1",
                {"issuebot-1"},
            )

        # intake_handoff.stage_finding rejects oversized command/payload before posting comment.
        fat_meta = {
            "mtw_native_scope": "s1",
            "mtw_ticket": "100.n.qa.q1",
            "mtw_native_claim": json.dumps({
                "ticket": "100.n.qa.q1",
                "role": "qa",
                "agent": "q1",
                "run_id": "r1",
                "state": "assigned",
                "control_issue": "ctrl-1",
            }),
        }
        comments_posted = []

        def stage_cli(*args, stdin=None):
            if args[:2] == ("issue", "get") and args[2] == "ctrl-1":
                return {
                    "id": "ctrl-1",
                    "title": "mtw:[control] Dispatch Control",
                    "description": contract.control_description("s1"),
                    "project_id": "proj-1",
                    "status": "cancelled",
                    "labels": [{"name": "mtw:type:dispatch-control"}],
                    "metadata": {"mtw_native_scope": "s1", "mtw_dispatcher_id": "disp-1"},
                }
            if args[:2] == ("issue", "get"):
                return {
                    "id": "i-fat",
                    "project_id": "proj-1",
                    "status": "in_progress",
                    "assignee_id": "q1",
                    "labels": [{"name": "mtw:type:explore"}],
                    "metadata": dict(fat_meta),
                }
            if args[:2] == ("issue", "runs"):
                return [{"id": "r1", "agent_id": "q1", "status": "running"}]
            if args[:3] == ("issue", "comment", "add"):
                comments_posted.append(args)
                return {"id": "c1"}
            raise AssertionError(args)

        staged = intake_handoff.stage_finding(
            stage_cli,
            project="proj-1",
            scope="s1",
            issue_id="i-fat",
            ticket="100.n.qa.q1",
            agent="q1",
            kind="bug",
            title="t" * 70000,
            description="body",
            priority="high",
        )
        self.assertEqual(staged["status"], "error")
        self.assertEqual(comments_posted, [])

        # dispatcher.outcome chooses newest entry even when history list is oldest-first.
        disp_ticket = "1804118400.n1.dev.agent-dev"
        history = [
            {"id": "old", "agent_id": "agent-dev", "status": "failed", "created_at": "2027-03-03T00:00:10Z"},
            {"id": "new", "agent_id": "agent-dev", "status": "running", "created_at": "2027-03-03T00:05:00Z"},
        ]
        disp_item = {
            "id": "i1",
            "assignee_id": "agent-dev",
            "updated_at": "2027-03-03T00:00:00Z",
            "metadata": {"mtw_ticket": disp_ticket},
        }
        self.assertIsNone(dispatcher.outcome(disp_item, "dev", history, 1804119000))

    def test_general_followup_treats_rsi_pending_as_automatic_wait(self):
        now = datetime(2027, 1, 2, 4, 0, tzinfo=timezone.utc)
        state = {
            "workspace": "ws-1",
            "project": "proj-1",
            "repository": "github.com/a/b",
            "branch": "dev",
            "dev": ["agent-dev"],
            "review": ["agent-review"],
            "qa": ["agent-qa"],
            "verify": ["agent-verify"],
            "autopilot_id": "ap-dev",
        }
        scope = contract.scope_digest(state)
        ticket = "100.n1.dev.agent-dev"
        claim = {"ticket": ticket, "role": "dev", "agent": "agent-dev", "run_id": "r1", "state": "assigned"}
        entry = {
            "id": "c" * 32,
            "issue": "i-rsi",
            "scope": scope,
            "ticket": ticket,
            "run": "r1",
            "owner": "agent-dev",
            "status": "in_progress",
            "consume": True,
            "reason": "worker_reported_human:dev",
        }
        row = {
            "id": "i-rsi",
            "identifier": "DEMO-9",
            "status": "in_progress",
            "assignee_id": None,
            "updated_at": (now - timedelta(hours=1)).isoformat(),
            "labels": [{"name": "mtw:type:bug"}, {"name": "mtw:source:issuebot"}],
            "metadata": {
                "mtw_native_scope": scope,
                "mtw_ticket": ticket,
                "mtw_consumed": ticket,
                "mtw_result": f"{ticket}:human",
                "mtw_human_action": f"{ticket}:environment",
                "mtw_native_claim": json.dumps(claim),
                "mtw_rsi_pending": json.dumps(entry),
            },
        }
        data = {
            "control": {"id": "ctrl", "metadata": {"mtw_native_heartbeat": now.isoformat()}},
            "rules": {"autopilots": [{"id": "ap-dev", "status": "active"}]},
            "issues": [row],
            "runs": {"i-rsi": [{"id": "r1", "issue_id": "i-rsi", "workspace_id": "ws-1", "agent_id": "agent-dev", "status": "completed", "created_at": (now - timedelta(hours=1)).isoformat()}]},
            "agents": [],
            "runtimes": [],
        }
        diag = general_followup.diagnose(state, data, {"interventions": {}}, now)
        self.assertEqual(diag["alerts"], [])
        self.assertEqual(diag["automatic_waits"].get("rsi_pending"), 1)


if __name__ == "__main__":
    unittest.main()
