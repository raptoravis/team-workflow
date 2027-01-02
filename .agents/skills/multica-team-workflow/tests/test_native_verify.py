import contextlib
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import checks as checks_mod
import dispatch_runtime
import instructions
import native_verify as nv
from native_contract import (
    CI_MARKER,
    CONTROL_LABEL,
    DELIVERY_MARKER,
    MERGE_SLOT_KEY,
    MERGE_SLOT_MARKER,
    PR_MERGE_LABEL,
    PR_MERGE_STAGE,
    QA_BUG_SOURCE_LABEL,
    control_description,
    is_metadata_only_paths,
    post_merge_plan,
    scope_digest,
)
from setup_workflow import WORKFLOW_VERSION, scope_marker

SHA_BASE = "1" * 40
SHA_TIP = "2" * 40
SHA_TREE = "3" * 40
SHA_COMMIT = "4" * 40
SHA_MERGED = "5" * 40
SHA_MERGED_TREE = "6" * 40
SHA_TIP2 = "7" * 40

WS = "ws-1"
PROJ = "proj-1"
REPO = "github.com/acme/demo"
BRANCH = "dev"
TECH_LEAD = "member-lead"
CTRL_ID = "ctrl-1"
DISP_ID = "agent-dispatch"
QA_ID = "agent-qa"
DEV_ID = "agent-dev"
REV_ID = "agent-review"
VER_ID = "agent-verify"
AP_DEV_ID = "ap-dev"
ISSUE_ID = "01a28726-90c7-734f-854c-dfcc9c7c3d60"


def make_scope_cfg():
    return dict(
        workspace=WS,
        project=PROJ,
        repository=REPO,
        branch=BRANCH,
        workflow_version=WORKFLOW_VERSION,
    )


class FakeVerifyIO:
    def __init__(self, worktree_path):
        self.worktree = str(worktree_path)
        self.scope_cfg = make_scope_cfg()
        self.scope = scope_digest(self.scope_cfg)
        self.now_dt = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
        self.issues = {}
        self.agents = {}
        self.runs = {}
        self.autopilots = {
            AP_DEV_ID: {
                "id": AP_DEV_ID,
                "status": "active",
                "execution_mode": "run_only",
                "assignee_id": DISP_ID,
            }
        }
        self.git_state = {
            "branch": f"mtw/issue-{ISSUE_ID}",
            "head": SHA_BASE,
            "head_tree": SHA_BASE,
            "tree": SHA_TREE,
            "merge": "-",
            "unstaged_clean": True,
            "unmerged": "",
            "untracked": "",
            "fetch_head": SHA_BASE,
            "fetched_refs": [],
            "ancestors": {(SHA_BASE, SHA_BASE), (SHA_BASE, SHA_TIP), (SHA_BASE, SHA_COMMIT), (SHA_MERGED, SHA_MERGED), (SHA_MERGED, SHA_TIP)},
            "merge_tree_rc": 0,
            "remote_sha": "",
            "commits": {
                SHA_COMMIT: {"tree": SHA_TREE, "parents": [SHA_BASE]},
                SHA_MERGED: {"tree": SHA_MERGED_TREE, "parents": [SHA_BASE, SHA_COMMIT]},
            },
            "diff_names": {},
            "pushed": [],
            "committed": [],
        }
        self.gh_state = {
            "prs": [],
            "pr_view": {},
            "pr_checks": [],
            "ref_sha": SHA_BASE,
            "compare": {},
            "merged_calls": [],
            "created_prs": [],
        }
        self.cmd_results = {}
        self._init_default_agents_and_control()

    def _init_default_agents_and_control(self):
        self.agents[QA_ID] = {
            "id": QA_ID,
            "name": "mtw:QA-u",
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1",
                scope_marker(self.scope_cfg, "mtw:QA-u", "qa"),
            ]),
        }
        self.agents[VER_ID] = {
            "id": VER_ID,
            "name": "mtw:Verify-u",
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1",
                "MTW_NATIVE_PY_VERIFY 1",
                DELIVERY_MARKER,
                CI_MARKER,
                MERGE_SLOT_MARKER,
                "MTW_VERIFY_DELIVERY allow",
                "MTW_VERIFY_MERGE allow",
                'MTW_VERIFY_OPTIMIZATION {"commit":"allow","push":"allow","merge":"allow"}',
                "MTW_VERIFY_BRANCH_CI auto",
                scope_marker(self.scope_cfg, "mtw:Verify-u", "verify"),
            ]),
        }
        self.issues[CTRL_ID] = {
            "id": CTRL_ID,
            "project_id": PROJ,
            "status": "cancelled",
            "assignee_id": None,
            "description": control_description(self.scope),
            "labels": [{"name": CONTROL_LABEL}],
            "metadata": {
                "mtw_native_scope": self.scope,
                "mtw_dispatcher_id": DISP_ID,
                "mtw_native_merge_policy": json.dumps({
                    "merge_policy": "auto",
                    "merge_role": "verify",
                    "ci_mode": "configured",
                    "ci_checks": ["Skill validation"],
                    "merge_slot": MERGE_SLOT_KEY,
                    "max_concurrent_merges": 1,
                }),
            },
        }

    def now(self):
        return self.now_dt

    def cli(self, *args, stdin=None, json_output=True):
        cmd = args[:2]
        if args[:3] == ("issue", "comment", "list"):
            return []
        if cmd == ("issue", "get"):
            return copy.deepcopy(self.issues[args[2]])
        if cmd == ("agent", "get"):
            return copy.deepcopy(self.agents[args[2]])
        if cmd == ("autopilot", "get"):
            return {"autopilot": copy.deepcopy(self.autopilots[args[2]])}
        if cmd == ("issue", "runs"):
            rows = list(self.runs.get(args[2], []))
            if "--active" in args:
                rows = [r for r in rows if r["status"] not in nv.RUN_TERMINAL]
            return copy.deepcopy(rows)
        if cmd == ("issue", "metadata") and args[2] == "set":
            iid = args[3]
            key = args[args.index("--key") + 1]
            val = args[args.index("--value") + 1]
            self.issues[iid]["metadata"][key] = val
            return copy.deepcopy(self.issues[iid]["metadata"])
        raise AssertionError(f"Unexpected cli call: {args}")

    def git(self, cwd, *args, check=True, timeout=120):
        st = self.git_state
        if args[:4] == ("config", "--global", "--includes", "--get"):
            value = st.get(args[4], {"user.name": "Personal User", "user.email": "me@example.org"}[args[4]])
            return (0 if value else 1), value, ""
        if args[0] == "var":
            return 0, st.get(args[1], "Personal User <me@example.org> 1234567890 +0800"), ""
        if args == ("rev-parse", "HEAD"):
            return 0, st["head"], ""
        if args == ("rev-parse", "HEAD^{tree}"):
            return 0, st["head_tree"], ""
        if args == ("rev-parse", "FETCH_HEAD"):
            return 0, st["fetch_head"], ""
        if len(args) == 2 and args[0] == "rev-parse" and args[1].endswith("^{tree}"):
            sha = args[1].removesuffix("^{tree}")
            return 0, st["commits"][sha]["tree"], ""
        if len(args) == 2 and args[0] == "rev-parse" and args[1].endswith("^1"):
            sha = args[1].removesuffix("^1")
            parents = st["commits"].get(sha, {}).get("parents") or []
            return (0, parents[0], "") if parents else (1, "", "")
        if args == ("write-tree",):
            return 0, st["tree"], ""
        if args == ("branch", "--show-current"):
            return 0, st["branch"], ""
        if args == ("rev-parse", "-q", "--verify", "MERGE_HEAD"):
            return (0, st["merge"], "") if st["merge"] != "-" else (1, "", "")
        if args[:2] == ("diff", "--exit-code"):
            return (0, "", "") if st["unstaged_clean"] else (1, "M file", "")
        if args == ("ls-files", "-u"):
            return 0, st["unmerged"], ""
        if args == ("ls-files", "--others", "--exclude-standard"):
            return 0, st["untracked"], ""
        if args[0] == "fetch":
            st["fetched_refs"].append(args[-1])
            return 0, "", ""
        if args[:2] == ("merge-base", "--is-ancestor"):
            ok = (args[2], args[3]) in st["ancestors"] or args[2] == args[3]
            return (0, "", "") if ok else (1, "", "")
        if args[:2] == ("merge-tree", "--write-tree"):
            return st["merge_tree_rc"], SHA_TREE if st["merge_tree_rc"] == 0 else "", ""
        if args[:2] == ("commit", "-m"):
            st["committed"].append(args[2])
            parents = [st["head"]] + ([st["merge"]] if st["merge"] != "-" else [])
            st["head"] = SHA_COMMIT
            st["head_tree"] = st["tree"]
            st["commits"][SHA_COMMIT] = {"tree": st["tree"], "parents": parents}
            return 0, "[branch commit]", ""
        if args[:3] == ("show", "-s", "--format=%P"):
            return 0, " ".join(st["commits"][args[3]]["parents"]), ""
        if args[:2] == ("ls-remote", "--heads"):
            out = f"{st['remote_sha']}\t{args[3]}" if st["remote_sha"] else ""
            return 0, out, ""
        if args[0] == "push":
            st["pushed"].append(args)
            commit, ref = args[-1].split(":")
            if args[1] != f"--force-with-lease={ref}:{st['remote_sha']}":
                raise AssertionError("Push did not pin the observed remote")
            st["remote_sha"] = commit
            for pr in self.gh_state["prs"]:
                if pr["state"] == "OPEN" and ref.endswith("/" + pr["headRefName"]):
                    pr["headRefOid"] = st["remote_sha"]
            return 0, "", ""
        if args[:2] == ("diff", "--cached") and "--raw" in args:
            raw_spec = (st.get("diff_raw") or {}).get("staged")
            if isinstance(raw_spec, str):
                return 0, raw_spec, ""
            if isinstance(raw_spec, list):
                out = "".join(
                    f":{old_m} {new_m} {'0' * 40} {'1' * 40} {status}\0{path}\0"
                    for old_m, new_m, status, path in raw_spec
                )
                return 0, out, ""
            out = "".join(
                f":000000 100644 {'0' * 40} {'1' * 40} A\0{path}\0"
                for path in st["diff_names"].get("staged", [])
            )
            return 0, out, ""
        if args[:2] == ("diff", "--cached") and "--name-only" in args:
            sep = "\0" if "-z" in args else "\n"
            return 0, sep.join(st["diff_names"].get("staged", [])), ""
        if args[:2] == ("diff", "--name-only"):
            return 0, ("\0" if "-z" in args else "\n").join(st["diff_names"].get(args[2], [])), ""
        raise AssertionError(f"Unexpected git call: {args}")

    def gh(self, *args, parse_json=True):
        gh = self.gh_state
        if args[:2] == ("pr", "list"):
            return copy.deepcopy(gh["prs"])
        if args[:2] == ("pr", "create"):
            gh["created_prs"].append(args)
            pr_num = 910
            pr = {
                "number": pr_num,
                "state": "OPEN",
                "isDraft": False,
                "isCrossRepository": False,
                "baseRefName": BRANCH,
                "headRefName": args[args.index("--head") + 1],
                "headRefOid": SHA_COMMIT,
                "url": f"https://github.com/acme/demo/pull/{pr_num}",
                "mergeCommit": None,
            }
            gh["prs"] = [*gh["prs"], pr]
            gh["pr_view"][str(pr_num)] = pr
            return f"https://github.com/acme/demo/pull/{pr_num}"
        if args[:2] == ("pr", "edit"):
            return ""
        if args[:2] == ("pr", "view"):
            view = copy.deepcopy(gh["pr_view"][args[2]])
            if view.get("state") == "MERGED" and args[-1] == nv.stage2.PR_FIELDS:
                view.setdefault("number", int(args[2]))
                view.setdefault("isCrossRepository", False)
                view.setdefault("headRefName", f"fix/issue-{ISSUE_ID}")
            return view
        if args[:2] == ("pr", "checks"):
            return copy.deepcopy(gh["pr_checks"])
        if args[:2] == ("pr", "merge"):
            gh["merged_calls"].append(args)
            pr_num = args[2]
            gh["pr_view"][pr_num]["state"] = "MERGED"
            gh["pr_view"][pr_num]["mergeCommit"] = {"oid": SHA_MERGED}
            gh["ref_sha"] = SHA_MERGED
            gh["compare"][f"{SHA_MERGED}...{SHA_MERGED}"] = {"status": "identical"}
            return ""
        if args[0] == "api" and "/branches/" in args[1] and args[1].endswith("/protection"):
            if "protection" in gh:
                if gh["protection"] is None:
                    raise RuntimeError("404 Branch not protected")
                return copy.deepcopy(gh["protection"])
            raise RuntimeError("404 Branch not protected")
        if args[0] == "api" and "/git/ref/heads/" in args[1]:
            return {"object": {"sha": gh["ref_sha"]}}
        if args[0] == "api" and "/compare/" in args[1]:
            pair = args[1].split("/compare/", 1)[1]
            return copy.deepcopy(gh["compare"].get(pair, {"status": "ahead"}))
        raise AssertionError(f"Unexpected gh call: {args}")

    def run_cmd(self, cwd, command, log_file, timeout=3600):
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        Path(log_file).write_text("ok\n", encoding="utf-8")
        key = tuple(command)
        rc = self.cmd_results.get(key, 0)
        return rc, 0.2, "ok" if rc == 0 else "failed"


class NativeVerifyTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.enterContext(patch("verification_receipt.Path.home", return_value=Path(root.name).resolve()))

    def test_unknown_reserved_labels_block_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            verifier = self._make_verifier(FakeVerifyIO(tmp))
            for extra in ("mtw:type:qa-session", "mtw:type:unknown", "mtw:source:unknown"):
                with self.subTest(extra=extra):
                    labels = {"mtw:type:bug", "mtw:source:qabot", extra}
                    kind, error = verifier._validate_source({}, labels)
                    self.assertIsNone(kind)
                    self.assertIn(error, {"invalid_work_type_labels", "unknown_source_label"})

    def _make_verifier(self, io):
        return nv.NativeVerifier(
            workspace=WS,
            project=PROJ,
            repository=REPO,
            branch=BRANCH,
            agent_id=VER_ID,
            tech_lead=TECH_LEAD,
            issue_id=ISSUE_ID,
            io=io,
        )

    def _seed_issue(self, io, *, stage, ticket, extra_meta=None, labels=None, creator_id=QA_ID, creator_type="agent", description=""):
        cand = f"100.n1.dev.{DEV_ID}:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}"
        rev = f"200.n2.review.{REV_ID}:{cand}"
        tested = f"300.n3.verify.{VER_ID}:{rev}"
        pub = f"400.n4.verify.{VER_ID}:910:{SHA_COMMIT}:{tested}"
        stage_input = {
            "mtw:verify:stage-1": rev,
            "mtw:verify:deliver": tested,
            "mtw:verify:ci": pub,
            "mtw:verify:stage-2": pub,
            PR_MERGE_STAGE: f"MTW_PR_REQUEST acme/demo#910 {BRANCH} {SHA_COMMIT} nonce1",
        }[stage]
        claim = {
            "ticket": ticket,
            "agent": VER_ID,
            "role": "verify",
            "stage": stage,
            "input": stage_input,
            "ci_mode": "configured",
            "ci_checks": ["Skill validation"],
            "prior_run_ids": ["run-prev"],
            "control_issue": CTRL_ID,
            "dispatcher_agent": DISP_ID,
            "autopilot_id": AP_DEV_ID,
            "merge_policy": "auto",
            "merge_role": "verify",
            "merge_agent": VER_ID,
            "merge_slot": MERGE_SLOT_KEY,
        }
        if stage == "mtw:verify:deliver":
            io.worktree = str(Path(io.worktree) / ISSUE_ID)
            Path(io.worktree).mkdir(exist_ok=True)
        meta = {
            "mtw_native_scope": io.scope,
            "mtw_ticket": ticket,
            "mtw_native_claim": json.dumps(claim),
            "mtw_issue_workspace": json.dumps({"issue": ISSUE_ID, "path": io.worktree, "branch": f"mtw/issue-{ISSUE_ID}"}),
            "mtw_candidate": cand,
            "mtw_review_input": rev,
            "mtw_reviewed": rev,
            "mtw_tested": tested,
            "mtw_pr": "910",
            "mtw_remote": f"fix/issue-{ISSUE_ID}",
            "mtw_published": pub,
        }
        if stage == "mtw:verify:stage-2":
            meta["mtw_merged"] = f"910:{SHA_MERGED}"
        if extra_meta:
            meta.update(extra_meta)
        io.issues[ISSUE_ID] = {
            "id": ISSUE_ID,
            "identifier": "BMTX-99",
            "title": "Fix CORS header on SWR hit",
            "description": description,
            "project_id": PROJ,
            "status": "in_review",
            "assignee_id": VER_ID,
            "creator_type": creator_type,
            "creator_id": creator_id,
            "blocked_count": 0,
            "labels": [{"name": label} for label in (labels or ("mtw:type:bug", QA_BUG_SOURCE_LABEL, stage))],
            "metadata": meta,
        }
        io.runs[ISSUE_ID] = [{"id": "run-prev", "agent_id": REV_ID, "status": "completed"}]
        return claim, meta

    def test_post_merge_plan_skips_stage2_when_merge_commit_preserves_exact_tree(self):
        plan = post_merge_plan(
            pr_state="MERGED",
            base=SHA_BASE,
            commit=SHA_COMMIT,
            head=SHA_COMMIT,
            merged=SHA_MERGED,
            base_is_ancestor=True,
            in_target=True,
            published_verified=True,
            ci_passed=True,
            commit_tree=SHA_TREE,
            merged_tree=SHA_TREE,
        )
        self.assertEqual(plan["action"], "fast_forward")
        self.assertEqual(plan["status"], "done")
        self.assertIsNone(plan["stage"])
        self.assertTrue(plan["same_tree"])

        diff_plan = post_merge_plan(
            pr_state="MERGED",
            base=SHA_BASE,
            commit=SHA_COMMIT,
            head=SHA_COMMIT,
            merged=SHA_MERGED,
            base_is_ancestor=True,
            in_target=True,
            published_verified=True,
            ci_passed=True,
            commit_tree=SHA_TREE,
            merged_tree=SHA_MERGED_TREE,
            file_overlap=True,
        )
        self.assertEqual(diff_plan["action"], "new_commit")
        self.assertEqual(diff_plan["stage"], "mtw:verify:stage-2")

        bad_tree = post_merge_plan(
            pr_state="MERGED",
            base=SHA_BASE,
            commit=SHA_COMMIT,
            head=SHA_COMMIT,
            merged=SHA_MERGED,
            base_is_ancestor=True,
            in_target=True,
            published_verified=True,
            ci_passed=True,
            commit_tree=SHA_TREE,
            merged_tree="not-a-sha",
        )
        self.assertEqual(bad_tree["action"], "human")

    def test_is_metadata_only_paths_strictly_matches_mtw_dir(self):
        self.assertTrue(is_metadata_only_paths([".mtw/features/index.json", ".mtw/features/part-auth.json"]))
        self.assertTrue(is_metadata_only_paths([".mtw/catalog.json", ".mtw/tests/manifest.json"]))
        self.assertFalse(is_metadata_only_paths([".mtw/catalog.json", ".mtw/checks.json"]))
        self.assertTrue(is_metadata_only_paths([r".\.mtw\features\index.json"]))
        for bad in (
            [],
            [".mtw"],
            [".mtw/features/index.json", "backend/app/main.py"],
            [".mtw/../backend/app/main.py"],
            ["/.mtw/features/index.json"],
            ["C:/repo/.mtw/features/index.json"],
        ):
            self.assertFalse(is_metadata_only_paths(bad), msg=f"expected False for {bad}")

    def test_checks_scoped_selection_and_whitespace_prepend(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "checks.json"
            p.write_text(json.dumps({
                "executor": "host",
                "diff_whitespace_check": True,
                "commands": [["python", "-m", "unittest"]],
                "scoped_commands": [
                    {"paths": ["frontend/"], "commands": [["npm", "--prefix", "frontend", "run", "build"]]},
                    {"paths": ["backend/"], "commands": [["pytest", "-q"]]},
                ],
            }), encoding="utf-8")
            spec = checks_mod.load_checks_spec(p)
            self.assertEqual(
                checks_mod.select_commands_for_paths(spec, ["backend/app/main.py"]),
                [["python", "-m", "unittest"], ["pytest", "-q"]],
            )
            self.assertEqual(
                checks_mod.select_commands_for_paths(spec, ["frontend/src/App.tsx"]),
                [["python", "-m", "unittest"], ["npm", "--prefix", "frontend", "run", "build"]],
            )
            # Unknown paths runs all scoped commands defensively
            self.assertEqual(len(checks_mod.select_commands_for_paths(spec, None)), 3)

            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"500.n5.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            io.git_state["diff_names"]["staged"] = ["backend/app/main.py"]
            res = self._make_verifier(io).run_checks(
                checks_file=str(p),
                evidence_dir=str(Path(tmp) / "ev"),
                scope_by_diff=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(
                [r["command"] for r in res["results"]],
                [["git", "diff", "--cached", "--check"], ["python", "-m", "unittest"], ["pytest", "-q"]],
            )

    def test_check_scope_and_trusted_config_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            spec = Path(tmp) / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["python", "-V"]],
                scoped_commands=[dict(paths=["src/"], commands=[["pytest"]])])), encoding="utf8")
            for stage, flags, error in (
                ("stage-2", dict(scope_by_diff=True), "invalid_check_scope"),
                ("deliver", {}, "invalid_check_scope"),
                ("stage-1", dict(scope_by_diff=True, base_sha=SHA_TIP), "invalid_check_base"),
                ("stage-1", {}, "untrusted_checks_file"),
            ):
                with self.subTest(stage=stage, error=error):
                    io = FakeVerifyIO(work)
                    self._seed_issue(io, stage="mtw:verify:" + stage, ticket=f"500.n5.verify.{VER_ID}")
                    verifier = self._make_verifier(io)
                    verifier.runtime_home = Path(tmp)
                    path = Path(tmp) / "pr.json" if error == "untrusted_checks_file" else spec
                    result = verifier.run_checks(checks_file=path, evidence_dir=Path(tmp) / "ev", **flags)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["reasons"], [error])
                    self.assertFalse((Path(tmp) / "ev").exists())

    def test_preflight_allows_clean_behind_and_fails_fast_on_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"500.n5.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            io.git_state["fetch_head"] = SHA_TIP
            io.git_state["merge_tree_rc"] = 0
            res = self._make_verifier(io).preflight(auto_report=True)
            self.assertEqual(res["outcome"], "ready")
            self.assertIn("mtw_native_preflight", io.issues[ISSUE_ID]["metadata"])
            self.assertNotIn("mtw_result", io.issues[ISSUE_ID]["metadata"])

            io.git_state["merge_tree_rc"] = 1
            res2 = self._make_verifier(io).preflight(auto_report=True)
            self.assertEqual(res2["outcome"], "outdated")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:outdated")

    def test_preflight_rechecks_ready_and_outdated_assignments_before_writing(self):
        for action in ("ok", "outdated"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as tmp:
                io = FakeVerifyIO(tmp)
                self._seed_issue(io, stage="mtw:verify:stage-1", ticket=f"500.n5.verify.{VER_ID}")
                worker = self._make_verifier(io)
                meta = io.issues[ISSUE_ID]["metadata"]

                def rotate(*args, **kwargs):
                    meta.update(mtw_ticket=f"501.n6.verify.{VER_ID}", mtw_native_preflight="new receipt")
                    return dict(action=action)

                with patch.object(worker, "_check_target_drift_local", side_effect=rotate):
                    result = worker.preflight(auto_report=True)
                self.assertEqual(result["reasons"], ["ownership_changed"])
                self.assertEqual(meta["mtw_native_preflight"], "new receipt")
                self.assertNotIn("mtw_result", meta)

    def test_report_failure_after_checks_and_independent_acceptance(self):
        for stage, outcome in (("stage-1", "reject"), ("stage-2", "regression"), ("stage-1", "human")):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp) / "work"
                work.mkdir()
                io = FakeVerifyIO(work)
                ticket = f"500.n5.verify.{VER_ID}"
                self._seed_issue(io, stage="mtw:verify:" + stage, ticket=ticket)
                io.runs[ISSUE_ID].append(dict(id="run", status="running", agent_id=VER_ID))
                meta = io.issues[ISSUE_ID]["metadata"]
                meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id="run"))
                worker = self._make_verifier(io)
                if stage == "stage-1":
                    plan = worker.preflight(auto_report=True)
                else:
                    io.gh_state["pr_view"]["910"] = dict(state="MERGED", headRefOid=SHA_COMMIT,
                                                         mergeCommit=dict(oid=SHA_MERGED), baseRefName=BRANCH)
                    io.git_state["fetch_head"] = SHA_MERGED
                    plan = worker.stage2_plan()
                self.assertEqual(plan["ticket"], ticket)
                if outcome == "reject":
                    spec = Path(tmp) / "checks.json"
                    spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
                    io.cmd_results[("pytest",)] = 1
                    self.assertFalse(worker.run_checks(checks_file=spec, evidence_dir=Path(tmp) / "ev")["ok"])
                self.assertNotIn("mtw_result", meta)
                args = ["--action", "report-failure", "--ticket", ticket, "--outcome", outcome,
                        "--workspace", WS, "--project", PROJ, "--repository", REPO, "--branch", BRANCH,
                        "--agent", VER_ID, "--tech-lead", TECH_LEAD, "--issue", ISSUE_ID]
                if outcome in ("reject", "regression"):
                    from test_work_handoff import finding
                    checklist = Path(tmp) / "findings.json"
                    checklist.write_text(json.dumps(finding()), encoding="utf-8")
                    args += ["--checklist-file", str(checklist)]
                if outcome == "human":
                    args += ["--human-action", "decision"]
                with patch.object(nv, "VerifyIO", return_value=io), patch("builtins.print") as output:
                    self.assertEqual(nv.main(args), 0)
                    self.assertTrue(json.loads(output.call_args.args[0])["ok"])
                self.assertEqual(meta["mtw_result"], f"{ticket}:{outcome}")
                if outcome == "human":
                    self.assertEqual(meta["mtw_human_action"], f"{ticket}:decision")
                self.assertFalse(worker.report_failure(ticket, "human")["ok"])
                self.assertIn("ticket_already_reported", worker.finalize()["reasons"])
                self.assertEqual(meta["mtw_result"], f"{ticket}:{outcome}")
                self.assertNotIn("mtw_consumed", meta)

    def test_verify_human_action_cannot_convert_retry_or_override_an_existing_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"500.n5.verify.{VER_ID}"
            claim, meta = self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            io.runs[ISSUE_ID].append(dict(id="run", status="running", agent_id=VER_ID))
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
            worker = self._make_verifier(io)
            self.assertEqual(worker.preflight()["outcome"], "ready")
            for outcome, action in (("retry", "decision"), ("human", "arbitrary")):
                self.assertFalse(worker.report_failure(ticket, outcome, human_action=action)["ok"])
                self.assertNotIn("mtw_result", meta)
                self.assertNotIn("mtw_human_action", meta)
            meta["mtw_human_action"] = ticket + ":access"
            self.assertFalse(worker.report_failure(ticket, "human", human_action="environment")["ok"])
            self.assertEqual(meta["mtw_human_action"], ticket + ":access")
            self.assertNotIn("mtw_result", meta)

    def test_cli_reports_scheduled_wake_without_changing_the_published_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"500.n5.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            meta = io.issues[ISSUE_ID]["metadata"]
            claim = dict(json.loads(meta["mtw_native_claim"]), run_id="live")
            meta["mtw_native_claim"] = json.dumps(claim)
            io.runs[ISSUE_ID].append(dict(id="live", status="running", agent_id=VER_ID))
            worker = self._make_verifier(io)
            self.assertEqual(worker.preflight()["outcome"], "ready")
            worker.runtime_home = Path(tmp)
            wake = dict(status="awaiting_schedule", reason="invoke_not_granted", handoff="recorded",
                        recheck_requested=True, scheduled=True, trigger="not_sent")
            args = ["--action", "report-failure", "--ticket", ticket, "--outcome", "human",
                    "--workspace", WS, "--project", PROJ, "--repository", REPO, "--branch", BRANCH,
                    "--agent", VER_ID, "--tech-lead", TECH_LEAD, "--issue", ISSUE_ID]
            with (patch.object(nv, "NativeVerifier", return_value=worker),
                  patch("dispatch_runtime.wake_dispatch", return_value=wake), patch("builtins.print") as output):
                self.assertEqual(nv.main(args), 0)
            receipt = json.loads(output.call_args.args[0])
            self.assertEqual(receipt["wake"], wake)
            self.assertEqual(meta["mtw_result"], f"{ticket}:human")
            self.assertEqual(json.loads(meta["mtw_native_claim"]), claim)
            self.assertNotIn("mtw_consumed", meta)

    def test_failure_requires_original_ticket_stage_preflight_and_live_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"500.n5.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            meta = io.issues[ISSUE_ID]["metadata"]
            worker = self._make_verifier(io)
            io.runs[ISSUE_ID].append(dict(id="run", status="running", agent_id=VER_ID))
            meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id="run"))
            self.assertFalse(worker.report_failure(ticket, "reject")["ok"])
            worker.preflight()
            for wrong in ("regression", "passed", "tested"):
                self.assertFalse(worker.report_failure(ticket, wrong)["ok"])
            self.assertFalse(worker.report_failure("old", "reject")["ok"])
            io.runs[ISSUE_ID][-1]["status"] = "completed"
            self.assertFalse(worker.report_failure(ticket, "reject")["ok"])
            self.assertNotIn("mtw_result", meta)

    def test_malformed_metadata_acknowledgement_requires_exact_live_readback(self):
        for committed in (False, True):
            with self.subTest(committed=committed), tempfile.TemporaryDirectory() as tmp:
                io = FakeVerifyIO(tmp)
                ticket = f"500.n5.verify.{VER_ID}"
                self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
                worker = self._make_verifier(io)
                original = io.cli
                def lost(*args, committed=committed, original=original, **kwargs):
                    if args[:3] == ("issue", "metadata", "set"):
                        if committed:
                            original(*args, **kwargs)
                        raise json.JSONDecodeError("incomplete", "{", 1)
                    return original(*args, **kwargs)
                with patch.object(io, "cli", side_effect=lost) as calls:
                    if committed:
                        result = worker._set_meta(ISSUE_ID, "mtw_result", ticket + ":retry", ticket=ticket)
                        self.assertEqual(result["metadata"]["mtw_result"], ticket + ":retry")
                    else:
                        with self.assertRaises(json.JSONDecodeError):
                            worker._set_meta(ISSUE_ID, "mtw_result", ticket + ":retry", ticket=ticket)
                self.assertEqual(calls.call_count, 2)

    def test_failure_comment_cannot_overwrite_a_late_hold_or_replacement_run(self):
        for change in ("blocked", "new_run", "decision", "stage"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp) / "work"
                work.mkdir()
                io = FakeVerifyIO(work)
                ticket = f"500.n5.verify.{VER_ID}"
                self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
                item = io.issues[ISSUE_ID]
                meta = item["metadata"]
                io.runs[ISSUE_ID].append(dict(id="run", status="running", agent_id=VER_ID))
                meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id="run"))
                worker = self._make_verifier(io)
                worker.preflight()
                comment = Path(tmp) / "report.txt"
                comment.write_text("evidence", encoding="utf8")
                def posted(*args, change=change, io=io, item=item, meta=meta, ticket=ticket, **kwargs):
                    if change == "new_run":
                        io.runs[ISSUE_ID][-1]["id"] = "replacement"
                    elif change == "decision":
                        meta["mtw_human_action"] = ticket + ":decision"
                    elif change == "stage":
                        item["labels"].append(dict(name="mtw:verify:ci"))
                    else:
                        item["blocked_count"] = 1
                    return True
                with patch.object(worker, "_post_comment", side_effect=posted) as post:
                    res = worker.report_failure(ticket, "retry", comment_file=comment)
                self.assertFalse(res["ok"])
                self.assertTrue(res["stop_immediately"])
                post.assert_called_once()
                self.assertNotIn("mtw_result", meta)
                with self.assertRaises(RuntimeError):
                    worker._report_result(ticket, "retry")
                self.assertNotIn("mtw_result", meta)

    def test_publishers_share_personal_git_identity_rule(self):
        source = instructions.template("multica-verifybot-gatekeeper")
        values = {key: "example" for key in instructions.TOKEN.findall(source) if key != "GIT_IDENTITY"}
        values.update(NODE="worker", WORKSPACE=WS, PROJECT=PROJ)
        rendered = instructions.render(source, values)
        self.assertEqual(rendered.count("全局 Git 个人身份"), 1)
        self.assertIn("GIT_AUTHOR_IDENT", rendered)
        self.assertIn("GIT_COMMITTER_IDENT", rendered)
        self.assertIn("--pr-attribution", rendered)
        for name in ("multica-scanbot-catalog", "multica-testbot-suite"):
            with self.subTest(name=name):
                body = instructions.template(name)
                self.assertIn("禁直推目标", body)
                self.assertIn("dev_checks.py", body)

    def test_identity_conflict_stops_before_prepared_and_does_not_leak_identity(self):
        for field in ("user.name", "user.email", "GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                io = FakeVerifyIO(tmp)
                ticket = f"600.n6.verify.{VER_ID}"
                self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket)
                missing = field.startswith("user.")
                io.git_state[field] = "" if missing else "Other <other@example.org> 1234567890 +0800"
                result = self._make_verifier(io).deliver()
                expected = "global_git_identity_unavailable" if missing else "global_git_identity_mismatch"
                self.assertEqual(result["reasons"], [expected])
                meta = io.issues[ISSUE_ID]["metadata"]
                self.assertEqual(meta["mtw_result"], f"{ticket}:human")
                self.assertEqual(meta["mtw_human_action"], f"{ticket}:git_identity")
                self.assertNotIn("mtw_delivery", meta)
                self.assertNotIn("@", meta["mtw_native_preflight"])
                self.assertFalse(io.git_state["committed"] or io.git_state["pushed"])

    def test_delivery_uses_registered_name_and_rejects_foreign_branch_before_commit(self):
        for name in ("bmtx-99-登录", "bmtx-990-登录"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                io = FakeVerifyIO(tmp)
                _, meta = self._seed_issue(io, stage="mtw:verify:deliver", ticket=f"600.n6.verify.{VER_ID}")
                path = Path(tmp) / name
                path.mkdir()
                io.git_state["branch"] = "mtw/" + name
                meta["mtw_issue_workspace"] = json.dumps(dict(issue=ISSUE_ID, path=str(path), branch="mtw/" + name))
                meta.pop("mtw_remote")
                result = self._make_verifier(io).deliver()
                if name == "bmtx-99-登录":
                    self.assertEqual(result["outcome"], "published")
                    self.assertEqual(meta["mtw_remote"], "fix/" + name)
                    self.assertIn("fix/" + name, io.gh_state["created_prs"][0])
                else:
                    self.assertEqual(result["reasons"], ["invalid_issue_branch"])
                    self.assertFalse(io.git_state["committed"] or io.git_state["pushed"])

    def test_deliver_commits_pushes_creates_pr_and_sanitizes_autoclose(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"600.n6.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket)
            body_file = Path(tmp) / "body.md"
            body_file.write_text("Summary. Closes #42 and fixes #99.", encoding="utf-8")
            attribution = "Agent: Verify · Requested by: Example · Issue: ABC-123"
            res = self._make_verifier(io).deliver(pr_body_file=str(body_file), pr_attribution=attribution)
            self.assertEqual(res["outcome"], "published")
            self.assertEqual(res["pr"], 910)
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:published")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_pr"], "910")
            self.assertTrue(io.git_state["pushed"])
            create_args = io.gh_state["created_prs"][0]
            body_val = create_args[create_args.index("--body") + 1]
            self.assertEqual(body_val.splitlines().count(attribution), 1)
            self.assertNotIn("Closes #42", body_val)
            self.assertNotIn("fixes #99", body_val)

    def test_first_delivery_cannot_update_a_branch_created_after_the_remote_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            _, meta = self._seed_issue(io, stage="mtw:verify:deliver", ticket=f"600.n6.verify.{VER_ID}")
            for field in ("mtw_pr", "mtw_remote", "mtw_published"):
                meta.pop(field)
            original = io.git
            attempts = []

            def race(cwd, *args, **kwargs):
                if args[0] == "push":
                    attempts.append(args)
                    io.git_state["remote_sha"] = SHA_BASE
                    raise RuntimeError("[rejected] (stale info)")
                return original(cwd, *args, **kwargs)

            io.git = race
            result = self._make_verifier(io).deliver()
            ref = f"refs/heads/fix/issue-{ISSUE_ID}"
            self.assertEqual(attempts, [("push", f"--force-with-lease={ref}:", "origin", f"{SHA_COMMIT}:{ref}")])
            self.assertEqual(result["outcome"], "outdated")
            self.assertEqual(result["reasons"], ["remote_branch_changed"])
            self.assertFalse(io.gh_state["created_prs"])
            self.assertNotIn("mtw_published", meta)

    def test_rework_submission_pins_open_pr_head_until_delivery(self):
        for drift, outcome, reason in (
            ("unchanged", "published", None),
            ("deleted", "outdated", "remote_branch_changed"),
            ("advance", "outdated", "remote_branch_changed"),
            ("rewrite", "human", "remote_branch_rewritten"),
            ("unowned", "human", "unowned_remote_branch"),
            ("closed", "human", "rework_pr_mismatch"),
            ("foreign", "human", "rework_pr_mismatch"),
            ("changed_head", "human", "rework_pr_mismatch"),
        ):
            with self.subTest(drift=drift), tempfile.TemporaryDirectory() as tmp:
                io = FakeVerifyIO(tmp)
                claim, meta = self._seed_issue(io, stage="mtw:verify:deliver", ticket=f"600.n6.verify.{VER_ID}")
                st = io.git_state
                st.update(head=SHA_TIP, remote_sha=SHA_TIP)
                st["commits"][SHA_TIP] = {"tree": SHA_BASE, "parents": [SHA_BASE]}
                st["ancestors"].add((SHA_TIP, SHA_COMMIT))
                meta["mtw_published"] = meta["mtw_published"].replace(SHA_COMMIT, SHA_TIP)
                pr = dict(number=910, state="OPEN", headRefName=meta["mtw_remote"], headRefOid=SHA_TIP,
                          baseRefName=BRANCH, isDraft=False, isCrossRepository=False,
                          url="https://github.com/acme/demo/pull/910")
                io.gh_state["prs"] = [pr]
                io.gh_state["pr_view"]["910"] = pr

                def git_output(*args):
                    rc, out, _ = io.git(tmp, *args)
                    if rc:
                        raise subprocess.CalledProcessError(rc, args)
                    return out

                item = io.issues[ISSUE_ID]
                ws = json.loads(meta["mtw_issue_workspace"])
                staged = dict(base=SHA_BASE, head=SHA_TIP, merge="-", tree=SHA_TREE)
                with patch.object(dispatch_runtime, "verify_worker_claim", return_value=(item, meta, {}, set(), "run")), \
                        patch.object(dispatch_runtime, "verify_registered_worktree", return_value=(ws, Path(io.worktree))), \
                        patch.object(dispatch_runtime, "_git_output", side_effect=git_output), \
                        patch.object(dispatch_runtime, "snapshot_staged_tree", return_value=staged), \
                        patch.object(dispatch_runtime, "_wake_reported", return_value=dict(files=1, wake="requested")):
                    dispatch_runtime.worker_submit(io.cli, ISSUE_ID, f"500.n5.dev.{DEV_ID}", "dev", DEV_ID,
                                                   "review", base=SHA_BASE)
                cand = meta["mtw_candidate"]
                rev = f"510.n5.review.{REV_ID}:{cand}"
                claim["input"] = f"520.n5.verify.{VER_ID}:{rev}"
                meta.update(mtw_review_input=rev, mtw_reviewed=rev, mtw_tested=claim["input"],
                            mtw_native_claim=json.dumps(claim))
                if drift == "deleted":
                    st["remote_sha"] = ""
                elif drift in ("advance", "rewrite"):
                    st["remote_sha"] = pr["headRefOid"] = SHA_TIP2
                    if drift == "advance":
                        st["ancestors"].add((SHA_TIP, SHA_TIP2))
                elif drift == "unowned":
                    meta.pop("mtw_published")
                elif drift == "closed":
                    pr["state"] = "CLOSED"
                elif drift == "foreign":
                    pr["isCrossRepository"] = True
                elif drift == "changed_head":
                    pr["headRefOid"] = SHA_TIP2
                res = self._make_verifier(io).deliver()
                self.assertEqual(res["outcome"], outcome, res.get("reasons"))
                self.assertEqual(meta["mtw_result"], f"{claim['ticket']}:{outcome}")
                remote_ref = f"refs/heads/{meta['mtw_remote']}"
                if drift == "deleted":
                    self.assertNotIn(remote_ref, st["fetched_refs"])
                elif drift in ("advance", "rewrite"):
                    self.assertIn(remote_ref, st["fetched_refs"])
                if reason:
                    self.assertEqual(res["reasons"], [reason])
                    self.assertFalse(st["pushed"])
                else:
                    self.assertEqual(res["pr"], 910)
                    self.assertEqual(st["pushed"], [("push", f"--force-with-lease={remote_ref}:{SHA_TIP}",
                                                     "origin", f"{SHA_COMMIT}:{remote_ref}")])
                    self.assertEqual(st["commits"][SHA_COMMIT]["parents"], [SHA_TIP])
                self.assertFalse(io.gh_state["created_prs"])
                self.assertEqual(nv.parse_candidate(cand)["remote"], SHA_TIP)

    def test_ci_auto_merge_enforces_slot_and_merges_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"700.n7.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
            io.gh_state["pr_view"]["910"] = {
                "number": 910,
                "state": "OPEN",
                "isDraft": False,
                "isCrossRepository": False,
                "baseRefName": BRANCH,
                "headRefName": f"fix/issue-{ISSUE_ID}",
                "headRefOid": SHA_COMMIT,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "mergeCommit": None,
                "url": "https://github.com/acme/demo/pull/910",
            }
            io.gh_state["pr_checks"] = [{"name": "Skill validation", "state": "SUCCESS"}]
            io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY] = json.dumps({
                "scope": io.scope,
                "issue": ISSUE_ID,
                "pr": 910,
                "commit": SHA_COMMIT,
                "base": SHA_BASE,
                "ticket": ticket,
                "verify": VER_ID,
            })

            meta = io.issues[ISSUE_ID]["metadata"]
            meta["mtw_merge_request"] = f"{ticket}|910|{SHA_COMMIT}|{SHA_BASE}"
            self.assertEqual(self._make_verifier(io).ci()["outcome"], "human")
            self.assertFalse(io.gh_state["merged_calls"])
            for key in ("mtw_merge_request", "mtw_result", "mtw_human_action"):
                meta.pop(key, None)
            res = self._make_verifier(io).ci()
            self.assertEqual(res["outcome"], "awaiting_merge")
            self.assertEqual(res["merged"], SHA_MERGED)
            self.assertEqual(io.gh_state["merged_calls"], [
                ("pr", "merge", "910", "--repo", "acme/demo", "--merge", "--match-head-commit", SHA_COMMIT)
            ])
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_native_wait"], "merge")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:awaiting_merge")

    def test_ci_rejects_merge_when_slot_mismatches(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"701.n7.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
            io.gh_state["pr_view"]["910"] = {
                "number": 910,
                "state": "OPEN",
                "isDraft": False,
                "isCrossRepository": False,
                "baseRefName": BRANCH,
                "headRefName": f"fix/issue-{ISSUE_ID}",
                "headRefOid": SHA_COMMIT,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "mergeCommit": None,
            }
            io.gh_state["pr_checks"] = [{"name": "Skill validation", "state": "SUCCESS"}]
            # Missing merge_slot on CONTROL -> must refuse merge and report human
            res = self._make_verifier(io).ci()
            self.assertEqual(res["outcome"], "human")
            self.assertEqual(io.gh_state["merged_calls"], [])
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:human")

    def check_merged(self, io, meta, tmp):
        spec = Path(tmp) / "checks.json"
        spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
        io.git_state.update(branch="", head=SHA_MERGED, tree=SHA_MERGED_TREE, head_tree=SHA_MERGED_TREE)
        io.runs[ISSUE_ID].append(dict(id="run", status="running", agent_id=VER_ID))
        meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id="run"))
        self.assertTrue(self._make_verifier(io).run_checks(checks_file=spec, evidence_dir=Path(tmp) / "ev")["ok"])

    def test_stage2_accepts_legacy_published_chain_only_after_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"800.n8.verify.{VER_ID}"
            claim, meta = self._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket)
            for key in ("mtw_candidate", "mtw_review_input", "mtw_reviewed", "mtw_tested", "mtw_published"):
                meta[key] = meta[key].rsplit(":", 1)[0]
            claim["input"] = meta["mtw_published"]
            meta["mtw_native_claim"] = json.dumps(claim)
            self.assertIsNone(nv.parse_published(meta["mtw_published"]))
            self.assertIsNone(nv.parse_published(meta["mtw_published"] + ":invalid", allow_legacy=True))
            io.gh_state["pr_view"]["910"] = {
                "number": 910, "state": "MERGED", "headRefOid": SHA_COMMIT,
                "mergeCommit": {"oid": SHA_MERGED}, "baseRefName": BRANCH, "isCrossRepository": False,
            }
            io.git_state["fetch_head"] = SHA_MERGED
            plan = self._make_verifier(io).stage2_plan()
            self.assertEqual(plan["outcome"], "ready")
            self.assertEqual(plan["targets"], [SHA_MERGED])
            self.check_merged(io, io.issues[ISSUE_ID]["metadata"], tmp)
            self.assertEqual(self._make_verifier(io).finalize(tested_shas=SHA_MERGED)["outcome"], "passed")

    def test_stage2_plan_and_finalize_skip_tip_when_only_mtw_metadata_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"800.n8.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket)
            io.gh_state["pr_view"]["910"] = {
                "number": 910,
                "state": "MERGED",
                "headRefOid": SHA_COMMIT,
                "mergeCommit": {"oid": SHA_MERGED},
                "baseRefName": BRANCH,
                "isCrossRepository": False,
            }
            io.git_state["fetch_head"] = SHA_TIP
            io.git_state["diff_names"][f"{SHA_MERGED}..{SHA_TIP}"] = [".mtw/features/index.json", ".mtw/features/part-i18n.json"]

            plan = self._make_verifier(io).stage2_plan()
            self.assertEqual(plan["outcome"], "ready")
            self.assertTrue(plan["metadata_only_drift"])
            self.assertEqual(plan["targets"], [SHA_MERGED])
            self.check_merged(io, io.issues[ISSUE_ID]["metadata"], tmp)

            fin = self._make_verifier(io).finalize(tested_shas=SHA_MERGED)
            self.assertEqual(fin["outcome"], "passed")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:passed")

            # Real code drift on TIP must trigger reverify
            io.git_state["fetch_head"] = SHA_TIP2
            io.git_state["diff_names"][f"{SHA_MERGED}..{SHA_TIP2}"] = ["backend/app/main.py"]
            io.git_state["ancestors"].add((SHA_MERGED, SHA_TIP2))
            io.issues[ISSUE_ID]["metadata"].pop("mtw_result", None)
            fin2 = self._make_verifier(io).finalize(tested_shas=SHA_MERGED)
            self.assertEqual(fin2["outcome"], "reverify")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:reverify")

    def test_verify_io_cli_sets_and_resets_multica_api_contextvars(self):
        import multica_api
        seen = {}

        def fake_cli(*args, stdin=None, json_output=True):
            seen["ws"] = multica_api.workspace_id.get()
            seen["profile"] = multica_api.profile.get()
            seen["args"] = args
            return {"ok": True}

        io = nv.VerifyIO(workspace_id="ws-real", profile="work")
        with patch.object(multica_api, "cli", side_effect=fake_cli):
            res = io.cli("issue", "get", ISSUE_ID)
        self.assertEqual(res, {"ok": True})
        self.assertEqual(seen, {"ws": "ws-real", "profile": "work", "args": ("issue", "get", ISSUE_ID)})
        self.assertIsNone(multica_api.workspace_id.get())
        self.assertIsNone(multica_api.profile.get())

    def test_load_checks_spec_rejects_symlinked_checks_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "checks.json"
            p.write_text(json.dumps({"executor": "host", "commands": [["python", "-m", "unittest"]]}), encoding="utf-8")
            with patch.object(Path, "is_symlink", return_value=True):
                with self.assertRaisesRegex(ValueError, "Missing or redirected trusted checks"):
                    checks_mod.load_checks_spec(p)

    def test_deliver_reuses_existing_head_commit_and_ignores_prior_closed_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            # Existing HEAD commit already has tree == SHA_TREE (pure reuse, no new commit)
            io.git_state["user.email"] = ""  # No local attribution is needed to reuse a commit.
            io.git_state["head"] = SHA_COMMIT
            io.git_state["head_tree"] = SHA_TREE
            io.git_state["commits"][SHA_COMMIT] = {"tree": SHA_TREE, "parents": [SHA_BASE]}
            # Prior CLOSED PR exists on the same remote branch
            io.gh_state["prs"] = [{"number": 800, "state": "CLOSED"}]
            ticket = f"610.n6.verify.{VER_ID}"
            cand = f"100.n1.dev.{DEV_ID}:{SHA_BASE}:{SHA_COMMIT}:-:-:{SHA_TREE}"
            rev = f"200.n2.review.{REV_ID}:{cand}"
            tested = f"300.n3.verify.{VER_ID}:{rev}"
            self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket, extra_meta={
                "mtw_candidate": cand,
                "mtw_review_input": rev,
                "mtw_reviewed": rev,
                "mtw_tested": tested,
            })
            claim = json.loads(io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"])
            claim["input"] = tested
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim)

            res = self._make_verifier(io).deliver()
            self.assertEqual(res["outcome"], "published")
            self.assertEqual(res["commit"], SHA_COMMIT)
            self.assertEqual(res["pr"], 910)
            self.assertEqual(io.git_state["committed"], [])

            # Recovery pass with mtw_delivery already pointing to reused HEAD commit
            ticket2 = f"611.n6.verify.{VER_ID}"
            claim["ticket"] = ticket2
            io.issues[ISSUE_ID]["metadata"]["mtw_ticket"] = ticket2
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim)
            io.issues[ISSUE_ID]["metadata"].pop("mtw_result", None)
            res2 = self._make_verifier(io).deliver()
            self.assertEqual(res2["outcome"], "published")
            self.assertEqual(res2["commit"], SHA_COMMIT)
            self.assertEqual(len(io.git_state["pushed"]), 1)

    def test_ci_strict_requires_real_branch_protection_and_pr_ticket_checks_mergeability(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"710.n7.verify.{VER_ID}"
            claim, _ = self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
            claim["ci_mode"] = "strict"
            claim["ci_checks"] = []
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim)
            io.gh_state["pr_view"]["910"] = {
                "number": 910, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "baseRefName": BRANCH, "headRefName": f"fix/issue-{ISSUE_ID}", "headRefOid": SHA_COMMIT,
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
            }
            io.gh_state["pr_checks"] = [{"name": "ci", "state": "SUCCESS"}]
            io.gh_state["protection"] = None  # Unprotected branch!
            res = self._make_verifier(io).ci()
            self.assertEqual(res["outcome"], "human")
            self.assertEqual(io.gh_state["merged_calls"], [])

            # mtw:merge:pending must not ignore CONFLICTING / BEHIND
            ticket2 = f"711.n7.verify.{VER_ID}"
            self._seed_issue(
                io,
                stage=PR_MERGE_STAGE,
                ticket=ticket2,
                labels=(PR_MERGE_LABEL, PR_MERGE_STAGE),
                creator_id=TECH_LEAD,
                creator_type="member",
                description=f"MTW_PR_REQUEST acme/demo#910 {BRANCH} {SHA_COMMIT} nonce1",
            )
            io.gh_state["pr_view"]["910"]["mergeable"] = "CONFLICTING"
            io.gh_state["pr_view"]["910"]["mergeStateStatus"] = "DIRTY"
            res2 = self._make_verifier(io).ci()
            self.assertEqual(res2["outcome"], "outdated")
            self.assertEqual(io.gh_state["merged_calls"], [])

    def test_preflight_does_not_mutate_when_other_run_active_and_stage2_finalize_checks_ancestors(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"810.n8.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            io.runs[ISSUE_ID].append({"id": "run-other", "agent_id": DEV_ID, "status": "running"})
            res = self._make_verifier(io).preflight(auto_report=True)
            self.assertEqual(res["status"], "blocked")
            self.assertIn("other_agent_run_active", res["reasons"])
            self.assertNotIn("mtw_native_preflight", io.issues[ISSUE_ID]["metadata"])
            self.assertNotIn("mtw_result", io.issues[ISSUE_ID]["metadata"])

            # stage-2 finalize rejects tested_shas that omit merged_oid or non-ancestor history rewrite
            ticket2 = f"811.n8.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket2)
            io.gh_state["pr_view"]["910"] = {
                "number": 910, "state": "MERGED", "headRefOid": SHA_COMMIT,
                "mergeCommit": {"oid": SHA_MERGED}, "baseRefName": BRANCH, "isCrossRepository": False,
            }
            io.git_state["fetch_head"] = SHA_TIP2  # Not in ancestors for SHA_MERGED!
            bad_missing = self._make_verifier(io).finalize(tested_shas=SHA_TIP2)
            self.assertEqual(bad_missing["outcome"], "human")
            self.assertIn("invalid_tested_shas", bad_missing["reasons"])

            bad_rewrite = self._make_verifier(io).finalize(tested_shas=SHA_MERGED)
            self.assertEqual(bad_rewrite["outcome"], "human")
            self.assertIn("target_history_rewritten", bad_rewrite["reasons"])

    def test_regression_rework_reuses_same_after_pr_branch_after_pr_created(self):
        from issue_workspace import regression_pr, workspace_names
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            _, meta = self._seed_issue(io, stage="mtw:verify:deliver", ticket=f"901.aa.verify.{VER_ID}")
            issue = io.issues[ISSUE_ID]
            issue["labels"].append({"name": "mtw:regression"})
            path = Path(tmp) / "bmtx-99-登录"
            path.mkdir()
            branch = "mtw/bmtx-99-登录-after-120"
            ws = dict(issue=ISSUE_ID, path=str(path), branch=branch)
            io.worktree = str(path)
            io.git_state["branch"] = branch
            meta.update(mtw_issue_workspace=json.dumps(ws), mtw_pr="120", mtw_merged=f"120:{SHA_MERGED}")
            meta.pop("mtw_remote", None)

            first = self._make_verifier(io).deliver()
            self.assertEqual(first["outcome"], "published")
            self.assertEqual(meta["mtw_pr"], "910")
            self.assertEqual(meta["mtw_remote"], "fix/bmtx-99-登录-after-120")
            self.assertEqual(regression_pr({"mtw:regression"}, meta, ws), "120")
            self.assertEqual(workspace_names(issue, ws, after_pr=regression_pr({"mtw:regression"}, meta, ws))["branch"], branch)

            # Simulate pre-merge CI rework on the open regression PR #910 (mtw_merged is still PR #120).
            ticket2 = f"902.bb.verify.{VER_ID}"
            cand2 = f"101.cc.dev.{DEV_ID}:{SHA_BASE}:{SHA_COMMIT}:-:{SHA_COMMIT}:{SHA_TREE}"
            rev2 = f"201.dd.review.{REV_ID}:{cand2}"
            v_ticket2 = f"901.ee.verify.{VER_ID}"
            tested2 = f"{v_ticket2}:{rev2}"
            claim2 = dict(json.loads(meta["mtw_native_claim"]), ticket=ticket2, input=tested2)
            meta.update(mtw_ticket=ticket2, mtw_candidate=cand2, mtw_review_input=rev2, mtw_reviewed=rev2,
                        mtw_tested=tested2, mtw_native_claim=json.dumps(claim2))
            for key in ("mtw_result", "mtw_delivery", "mtw_published", "mtw_native_preflight"):
                meta.pop(key, None)
            second = self._make_verifier(io).deliver()
            self.assertEqual(second["outcome"], "published")
            self.assertEqual(second["pr"], 910)
            self.assertEqual(second["remote"], "fix/bmtx-99-登录-after-120")

    def test_verify_only_does_not_query_checks_but_still_validates_head(self):
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as tmp:
                io, _ = self._seed_ci_merge(tmp)
                meta = io.issues[ISSUE_ID]["metadata"]
                claim = json.loads(meta["mtw_native_claim"])
                meta["mtw_native_claim"] = json.dumps(dict(claim, ci_mode="verify-only", ci_checks=[]))
                ctrl = io.issues[CTRL_ID]["metadata"]
                policy = json.loads(ctrl["mtw_native_merge_policy"])
                ctrl["mtw_native_merge_policy"] = json.dumps(dict(policy, ci_mode="verify-only", ci_checks=[]))
                if changed:
                    io.gh_state["pr_view"]["910"]["headRefOid"] = SHA_BASE
                original = io.gh

                def no_checks(*args, **kwargs):
                    self.assertNotEqual(args[:2], ("pr", "checks"))
                    return original(*args, **kwargs)

                io.gh = no_checks
                result = self._make_verifier(io).ci()
                self.assertEqual(result["outcome"], "outdated" if changed else "awaiting_merge")
                self.assertEqual(len(io.gh_state["merged_calls"]), int(not changed))

    def test_ci_no_checks_reported_retries_instead_of_escalating_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"910.n9.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
            io.gh_state["pr_view"]["910"] = {
                "number": 910, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "baseRefName": BRANCH, "headRefName": f"fix/issue-{ISSUE_ID}", "headRefOid": SHA_COMMIT,
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
            }
            orig_gh = io.gh

            def gh_no_checks(*args, **kw):
                if args[:2] == ("pr", "checks"):
                    raise RuntimeError("no checks reported on the 'fix/issue' branch")
                return orig_gh(*args, **kw)

            io.gh = gh_no_checks
            res = self._make_verifier(io).ci()
            self.assertEqual(res["outcome"], "retry")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"].get("mtw_result"), f"{ticket}:retry")

    def test_validate_source_permission_fallback_requires_verified_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"911.n9.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            labels_set = nv.issue_labels(io.issues[ISSUE_ID])
            orig_cli = io.cli

            # Non-permission failure (e.g., 500) must fail closed even with valid claim + control.
            def cli_500(*args, **kw):
                if args[:2] == ("agent", "get"):
                    raise RuntimeError("HTTP 500 internal server error")
                return orig_cli(*args, **kw)

            io.cli = cli_500
            verifier = self._make_verifier(io)
            wtype, err = verifier._validate_source(io.issues[ISSUE_ID], labels_set)
            self.assertIsNone(wtype)
            self.assertEqual(err, "creator_lookup_unavailable")

            # Permission error (403) passes ONLY when CONTROL matches scope + dispatcher_agent.
            def cli_403(*args, **kw):
                if args[:2] == ("agent", "get"):
                    raise RuntimeError("HTTP 403 Forbidden")
                return orig_cli(*args, **kw)

            io.cli = cli_403
            wtype_ok, err_ok = verifier._validate_source(io.issues[ISSUE_ID], labels_set)
            self.assertEqual(wtype_ok, "mtw:type:bug")
            self.assertIsNone(err_ok)

            # Tampered dispatcher_agent on claim must fail closed even on 403.
            claim = json.loads(io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"])
            claim["dispatcher_agent"] = "evil-agent"
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim)
            wtype_bad, err_bad = verifier._validate_source(io.issues[ISSUE_ID], labels_set)
            self.assertIsNone(wtype_bad)
            self.assertEqual(err_bad, "creator_lookup_unavailable")

    def test_finalize_recovers_from_transient_network_errors(self):
        # Case A: transient write failure where write did NOT land -> retries safely after ownership readback.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"920.n1.verify.{VER_ID}"
            claim, meta = self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            io.runs[ISSUE_ID].append({"id": "run-fin-a", "status": "running", "agent_id": VER_ID})
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-fin-a", state="assigned"))
            verifier = self._make_verifier(io)
            spec = Path(tmp) / "checks.json"
            spec.write_text(json.dumps({"commands": [["pytest", "-q"]]}), encoding="utf-8")
            self.assertEqual(verifier.preflight()["outcome"], "ready")
            self.assertTrue(verifier.run_checks(checks_file=str(spec), evidence_dir=str(Path(tmp) / "ev"))["ok"])

            orig_cli = io.cli
            result_attempts = {"n": 0}

            def flaky_cli(*args, **kw):
                if args[:3] == ("issue", "metadata", "set") and "--key" in args:
                    key = args[args.index("--key") + 1]
                    if key == "mtw_result":
                        result_attempts["n"] += 1
                        if result_attempts["n"] == 1:
                            raise RuntimeError("('issue', 'metadata'): Could not reach the Multica server. Check your network connection.")
                return orig_cli(*args, **kw)

            io.cli = flaky_cli
            with patch("native_verify.time.sleep"):
                res = verifier.finalize()
            self.assertEqual(res["outcome"], "tested")
            self.assertEqual(result_attempts["n"], 2)
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:tested")

        # Case B: lost response (write DID land before network error) -> confirms via readback, no replay.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"921.n1.verify.{VER_ID}"
            claim, meta = self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            io.runs[ISSUE_ID].append({"id": "run-fin-b", "status": "running", "agent_id": VER_ID})
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-fin-b", state="assigned"))
            verifier = self._make_verifier(io)
            spec = Path(tmp) / "checks.json"
            spec.write_text(json.dumps({"commands": [["pytest", "-q"]]}), encoding="utf-8")
            self.assertEqual(verifier.preflight()["outcome"], "ready")
            self.assertTrue(verifier.run_checks(checks_file=str(spec), evidence_dir=str(Path(tmp) / "ev"))["ok"])

            orig_cli = io.cli
            result_attempts = {"n": 0}

            def lost_ack_cli(*args, **kw):
                if args[:3] == ("issue", "metadata", "set") and "--key" in args:
                    key = args[args.index("--key") + 1]
                    if key == "mtw_result":
                        result_attempts["n"] += 1
                        orig_cli(*args, **kw)
                        raise RuntimeError("('issue', 'metadata'): Could not reach the Multica server.")
                return orig_cli(*args, **kw)

            io.cli = lost_ack_cli
            with patch("native_verify.time.sleep"):
                res = verifier.finalize()
            self.assertEqual(res["outcome"], "tested")
            self.assertEqual(result_attempts["n"], 1)

        # Case C: ownership changed during transient outage -> aborts without replaying write.
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"922.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            verifier = self._make_verifier(io)
            orig_cli = io.cli
            attempts = {"n": 0}

            def hijacked_cli(*args, **kw):
                if args[:3] == ("issue", "metadata", "set") and "--key" in args and args[args.index("--key") + 1] == "mtw_result":
                    attempts["n"] += 1
                    io.issues[ISSUE_ID]["assignee_id"] = "other-agent"
                    raise RuntimeError("('issue', 'metadata'): Could not reach the Multica server.")
                return orig_cli(*args, **kw)

            io.cli = hijacked_cli
            with patch("native_verify.time.sleep"), self.assertRaisesRegex(RuntimeError, "Ticket ownership changed"):
                verifier._report_result(ticket, "tested")
            self.assertEqual(attempts["n"], 1)

    def test_verify_accepts_platform_auto_retry_run_and_rejects_stray_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"923.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            claim = json.loads(io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"])
            claim.update(run_id="run-1", state="assigned")
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim)
            io.runs[ISSUE_ID] = [
                {"id": "run-1", "agent_id": VER_ID, "status": "failed", "attempt": 1},
                {
                    "id": "run-2",
                    "agent_id": VER_ID,
                    "status": "running",
                    "attempt": 2,
                    "parent_task_id": "run-1",
                    "attribution": {"retry_of_task_id": "run-1"},
                },
            ]
            verifier = self._make_verifier(io)
            ctx = verifier._load_context()
            self.assertEqual(ctx["reasons"], [])
            self.assertIsNotNone(verifier._current_assignment(ctx, require_active=True))

            # Unrelated run without retry_of_task_id is rejected as contended.
            io.runs[ISSUE_ID][1] = {"id": "run-stray", "agent_id": VER_ID, "status": "running", "attempt": 1}
            self.assertIn("other_agent_run_active", verifier._load_context()["reasons"])

    def test_readonly_gh_and_git_retry_on_transient_network_errors_only(self):
        io = nv.VerifyIO(workspace_id=WS)
        self.assertTrue(nv._is_readonly_gh(("pr", "view", "1")))
        self.assertTrue(nv._is_readonly_gh(("api", "repos/a/b/git/ref/heads/dev")))
        self.assertFalse(nv._is_readonly_gh(("pr", "merge", "1")))
        self.assertFalse(nv._is_readonly_gh(("api", "-X", "POST", "repos/a/b/issues")))
        self.assertFalse(nv._is_readonly_gh(("api", "repos/a/b/issues", "-f", "title=x")))
        self.assertTrue(nv._is_readonly_network_git(("fetch", "--no-tags", "origin")))
        self.assertFalse(nv._is_readonly_network_git(("push", "origin", "HEAD:refs/heads/x")))

        git_calls = []
        def fake_run(cmd, **kw):
            git_calls.append(cmd)
            if cmd[0] == "git" and cmd[1] == "fetch" and len(git_calls) < 3:
                return nv.subprocess.CompletedProcess(cmd, 128, "", "schannel: failed to receive handshake, SSL/TLS connection failed")
            if cmd[0] == "git" and cmd[1] == "push":
                return nv.subprocess.CompletedProcess(cmd, 128, "", "schannel: failed to receive handshake")
            if cmd[0] == "gh" and cmd[1:3] == ["pr", "view"] and len(git_calls) == 1:
                return nv.subprocess.CompletedProcess(cmd, 1, "", 'Post "https://api.github.com/graphql": EOF')
            return nv.subprocess.CompletedProcess(cmd, 0, '{"state":"OPEN"}' if cmd[0] == "gh" else "ok", "")

        with patch("native_verify.subprocess.run", side_effect=fake_run), patch("native_verify.time.sleep"):
            rc, out, _ = io.git(".", "fetch", "--no-tags", "origin")
            self.assertEqual((rc, out, len(git_calls)), (0, "ok", 3))
            git_calls.clear()
            with self.assertRaises(RuntimeError):
                io.git(".", "push", "origin", "HEAD:refs/heads/x")
            self.assertEqual(len(git_calls), 1)
            git_calls.clear()
            self.assertEqual(io.gh("pr", "view", "1"), {"state": "OPEN"})
            self.assertEqual(len(git_calls), 2)

    def test_preflight_and_deliver_transient_network_error_reports_retry_not_human(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"930.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            claim = json.loads(io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"])
            claim.update(run_id="run-1", state="assigned")
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim)
            io.runs[ISSUE_ID] = [{"id": "run-1", "agent_id": VER_ID, "status": "running"}]

            orig_git = io.git
            def flaky_git(cwd, *args, check=True, timeout=120):
                if args and args[0] == "fetch":
                    raise RuntimeError("git fetch (exit 128): schannel: failed to receive handshake, SSL/TLS connection failed")
                return orig_git(cwd, *args, check=check, timeout=timeout)

            io.git = flaky_git
            verifier = self._make_verifier(io)
            res = verifier.preflight(auto_report=True)
            self.assertEqual(res["outcome"], "retry")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:retry")

            # report_failure --outcome retry also succeeds even without ready preflight
            io.issues[ISSUE_ID]["metadata"].pop("mtw_result", None)
            rf = verifier.report_failure(ticket, "retry")
            self.assertTrue(rf["ok"])
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:retry")

            # deliver stage pre-commit fetch TLS error reports retry cleanly
            ticket2 = f"931.n2.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket2)
            claim2 = json.loads(io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"])
            claim2.update(run_id="run-2", state="assigned")
            io.issues[ISSUE_ID]["metadata"]["mtw_native_claim"] = json.dumps(claim2)
            io.runs[ISSUE_ID] = [{"id": "run-2", "agent_id": VER_ID, "status": "running"}]
            dres = self._make_verifier(io).deliver()
            self.assertEqual(dres["outcome"], "retry")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket2}:retry")

    def _seed_ci_merge(self, tmp):
        io = FakeVerifyIO(tmp)
        ticket = f"932.n1.verify.{VER_ID}"
        self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
        io.gh_state["pr_view"]["910"] = {
            "number": 910, "state": "OPEN", "isDraft": False, "baseRefName": BRANCH,
            "headRefName": f"fix/issue-{ISSUE_ID}", "headRefOid": SHA_COMMIT, "isCrossRepository": False,
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
            "url": "https://github.com/acme/demo/pull/910",
        }
        io.gh_state["pr_checks"] = [{"name": "Skill validation", "state": "SUCCESS"}]
        io.gh_state["ref_sha"] = SHA_BASE
        io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY] = json.dumps({
            "scope": io.scope, "issue": ISSUE_ID, "pr": 910,
            "commit": SHA_COMMIT, "base": SHA_BASE, "ticket": ticket, "verify": VER_ID,
        })
        return io, ticket

    def test_ci_paused_dispatch_waits_without_merge_and_resumes_on_new_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, ticket = self._seed_ci_merge(tmp)
            io.autopilots[AP_DEV_ID]["status"] = "paused"
            slot = io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY]

            res = self._make_verifier(io).ci()

            self.assertEqual(res["outcome"], "awaiting_ci")
            self.assertEqual(res["reasons"], ["dev_autopilot_paused"])
            meta = io.issues[ISSUE_ID]["metadata"]
            self.assertEqual(meta["mtw_result"], f"{ticket}:awaiting_ci")
            self.assertEqual(meta["mtw_native_wait"], "ci")
            self.assertNotIn("mtw_merge_request", meta)
            self.assertNotIn("mtw_human_action", meta)
            self.assertFalse(io.gh_state["merged_calls"])
            self.assertEqual(io.autopilots[AP_DEV_ID]["status"], "paused")
            self.assertEqual(io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY], slot)

            # The update restores the rule; Dispatch supplies a fresh CI ticket and slot.
            io.autopilots[AP_DEV_ID]["status"] = "active"
            next_ticket = f"933.n2.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:ci", ticket=next_ticket)
            next_slot = dict(json.loads(slot), ticket=next_ticket)
            io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY] = json.dumps(next_slot)
            res = self._make_verifier(io).ci()

            self.assertEqual(res["outcome"], "awaiting_merge")
            self.assertEqual(len(io.gh_state["merged_calls"]), 1)
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{next_ticket}:awaiting_merge")

    def test_ci_paused_dispatch_does_not_hide_identity_or_control_errors(self):
        cases = [
            ("id", "another-rule", "dev_autopilot_inactive_or_mismatch"),
            ("execution_mode", "create_issue", "dev_autopilot_inactive_or_mismatch"),
            ("assignee_id", "another-dispatcher", "dev_autopilot_inactive_or_mismatch"),
            ("status", "unknown", "dev_autopilot_inactive_or_mismatch"),
            ("mtw_native_operator_hold", "1", "control_paused_or_maintenance"),
            ("mtw_native_maintenance", "handoff-only", "control_paused_or_maintenance"),
            ("mtw_admin_transfer", "1", "control_paused_or_maintenance"),
            (MERGE_SLOT_KEY, "{}", "control_merge_slot_mismatch"),
        ]
        for key, value, reason in cases:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                io, ticket = self._seed_ci_merge(tmp)
                io.autopilots[AP_DEV_ID]["status"] = "paused"
                target = io.autopilots[AP_DEV_ID] if not key.startswith("mtw_") else io.issues[CTRL_ID]["metadata"]
                target[key] = value

                res = self._make_verifier(io).ci()

                self.assertEqual(res["outcome"], "human")
                self.assertEqual(res["reasons"], [reason])
                self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:human")
                self.assertNotIn("mtw_merge_request", io.issues[ISSUE_ID]["metadata"])
                self.assertFalse(io.gh_state["merged_calls"])

    def test_ci_merge_transient_eof_requires_positive_readback_before_retry(self):
        for mergeable, status in (
            ("UNKNOWN", "UNKNOWN"), ("UNKNOWN", "CLEAN"), ("MERGEABLE", "UNKNOWN"),
            (None, "CLEAN"), ("MERGEABLE", None), ("MERGEABLE", "BLOCKED"),
        ):
            with self.subTest(mergeable=mergeable, status=status), tempfile.TemporaryDirectory() as tmp:
                io, ticket = self._seed_ci_merge(tmp)
                slot = io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY]
                pr = io.gh_state["pr_view"]["910"]
                orig_gh = io.gh
                events = []

                def uncertain_merge(*args, parse_json=True):
                    if args[:2] == ("pr", "merge"):
                        events.append("merge")
                        pr.update(mergeable=mergeable, mergeStateStatus=status)
                        raise RuntimeError("gh pr merge: EOF")
                    if events and args[:2] == ("pr", "view"):
                        events.append("readback")
                    return orig_gh(*args, parse_json=parse_json)

                io.gh = uncertain_merge
                with patch("native_verify.time.sleep"):
                    res = self._make_verifier(io).ci()
                self.assertEqual(events, ["merge", "readback"])
                self.assertEqual(res["outcome"], "human")
                self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_merge_request"],
                                 f"{ticket}|910|{SHA_COMMIT}|{SHA_BASE}")
                self.assertEqual(io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY], slot)

                pr.update(state="MERGED", mergeCommit={"oid": SHA_MERGED})
                io.gh_state["ref_sha"] = SHA_MERGED
                self._make_verifier(io).ci()
                self.assertEqual(events.count("merge"), 1)

    def _ci_merge_eof(self, io, first_readback):
        orig_gh = io.gh
        events = []

        def uncertain_merge(*args, parse_json=True):
            if args[:2] == ("pr", "merge"):
                events.append("merge")
                raise RuntimeError("gh pr merge: EOF")
            if events and args[:2] == ("pr", "view"):
                events.append("readback")
                if len(events) == 2:
                    if isinstance(first_readback, Exception):
                        raise first_readback
                    return first_readback
            return orig_gh(*args, parse_json=parse_json)

        io.gh = uncertain_merge
        with patch("native_verify.time.sleep"):
            return self._make_verifier(io).ci(), events

    def test_ci_merge_transient_eof_incomplete_readback_requires_human(self):
        for readback in (
            RuntimeError("gh pr view: EOF"), json.JSONDecodeError("invalid JSON", "{", 0),
            subprocess.TimeoutExpired("gh", 90), None, [],
            {"number": 910, "state": "OPEN"},
            {"number": 910, "state": "OPEN", "headRefOid": "invalid"},
            {"number": 910, "headRefOid": SHA_COMMIT},
            {"state": "OPEN", "headRefOid": SHA_COMMIT, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
            {"number": 911, "state": "OPEN", "headRefOid": SHA_COMMIT,
             "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"},
            {"number": 910, "state": "MERGED", "headRefOid": SHA_COMMIT, "mergeCommit": "invalid"},
        ):
            with self.subTest(readback=readback), tempfile.TemporaryDirectory() as tmp:
                io, ticket = self._seed_ci_merge(tmp)
                slot = io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY]
                res, events = self._ci_merge_eof(io, readback)
                self.assertEqual(events, ["merge", "readback"])
                self.assertEqual(res["outcome"], "human")
                self.assertEqual(res["reasons"], ["post_merge_readback_invalid"])
                meta = io.issues[ISSUE_ID]["metadata"]
                self.assertEqual(meta["mtw_result"], f"{ticket}:human")
                self.assertEqual(meta["mtw_merge_request"], f"{ticket}|910|{SHA_COMMIT}|{SHA_BASE}")
                self.assertEqual(io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY], slot)

                next_ticket = f"933.n2.verify.{VER_ID}"
                self._seed_issue(io, stage="mtw:verify:ci", ticket=next_ticket,
                                 extra_meta={"mtw_merge_request": meta["mtw_merge_request"]})
                io.gh_state["pr_view"]["910"].update(state="MERGED", mergeCommit={"oid": SHA_MERGED})
                io.gh_state["ref_sha"] = SHA_MERGED
                self.assertEqual(self._make_verifier(io).ci()["outcome"], "awaiting_merge")
                self.assertEqual(events.count("merge"), 1)

    def test_ci_merge_transient_eof_stops_after_one_clean_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, ticket = self._seed_ci_merge(tmp)
            res, events = self._ci_merge_eof(io, io.gh_state["pr_view"]["910"])
            self.assertEqual(res["outcome"], "human")
            self.assertEqual(events, ["merge", "readback", "merge", "readback"])
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:human")

    def test_ci_merge_transient_eof_confirmed_head_change_is_outdated(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, ticket = self._seed_ci_merge(tmp)
            readback = dict(io.gh_state["pr_view"]["910"], headRefOid=SHA_BASE)
            res, events = self._ci_merge_eof(io, readback)
            self.assertEqual(events, ["merge", "readback"])
            self.assertEqual(res["outcome"], "outdated")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:outdated")

    def test_ci_merge_transient_eof_after_merge_only_verifies_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, _ = self._seed_ci_merge(tmp)
            orig_gh = io.gh

            def lost_response(*args, parse_json=True):
                result = orig_gh(*args, parse_json=parse_json)
                if args[:2] == ("pr", "merge"):
                    raise RuntimeError("gh pr merge: EOF")
                return result

            io.gh = lost_response
            res = self._make_verifier(io).ci()
            self.assertEqual(len(io.gh_state["merged_calls"]), 1)
            self.assertEqual(res["outcome"], "awaiting_merge")
            self.assertEqual(res["merged"], SHA_MERGED)

    def test_ci_merge_transient_eof_retries_once_when_pr_still_cleanly_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, _ = self._seed_ci_merge(tmp)
            merge_calls = {"n": 0}
            orig_gh = io.gh

            def flaky_merge_gh(*args, parse_json=True):
                if args[:2] == ("pr", "merge"):
                    merge_calls["n"] += 1
                    if merge_calls["n"] == 1:
                        raise RuntimeError('gh pr merge: Post "https://api.github.com/graphql": EOF')
                    io.gh_state["pr_view"]["910"]["state"] = "MERGED"
                    io.gh_state["pr_view"]["910"]["mergeCommit"] = {"oid": SHA_MERGED}
                    io.gh_state["ref_sha"] = SHA_MERGED
                    return ""
                return orig_gh(*args, parse_json=parse_json)

            io.gh = flaky_merge_gh
            with patch("native_verify.time.sleep"):
                res = self._make_verifier(io).ci()
            self.assertEqual(merge_calls["n"], 2)
            self.assertEqual(res["outcome"], "awaiting_merge")
            self.assertEqual(res["pr_state"], "MERGED")

            # Non-transient merge failure (e.g. branch policy) must NEVER retry and escalates to human
            ticket2 = f"933.n2.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket2)
            io.issues[ISSUE_ID]["metadata"].pop("mtw_merge_request", None)
            io.issues[CTRL_ID]["metadata"][MERGE_SLOT_KEY] = json.dumps({
                "scope": io.scope, "issue": ISSUE_ID, "pr": 910,
                "commit": SHA_COMMIT, "base": SHA_BASE, "ticket": ticket2, "verify": VER_ID,
            })
            io.gh_state["pr_view"]["910"]["state"] = "OPEN"
            io.gh_state["pr_view"]["910"]["mergeCommit"] = None
            io.gh_state["ref_sha"] = SHA_BASE
            merge_calls["n"] = 0

            def policy_fail_gh(*args, parse_json=True):
                if args[:2] == ("pr", "merge"):
                    merge_calls["n"] += 1
                    raise RuntimeError("gh pr merge: Base branch policy prohibits the merge")
                return orig_gh(*args, parse_json=parse_json)

            io.gh = policy_fail_gh
            with patch("native_verify.time.sleep"):
                res2 = self._make_verifier(io).ci()
            self.assertEqual(merge_calls["n"], 1)
            self.assertEqual(res2["outcome"], "human")

    def test_verify_fetch_keeps_shared_tracking_ref_unchanged(self):
        import repo_fixture
        from setup_workflow import git
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo_fixture.clone_fixture(repo)
            branch = git(repo, "branch", "--show-current")
            tip = git(repo, "rev-parse", "HEAD")
            older = git(repo, "rev-parse", "HEAD~1")
            work = root / "verify"
            git(repo, "worktree", "add", "--detach", str(work), older)
            tracking = "refs/remotes/origin/" + branch
            git(repo, "update-ref", tracking, older)
            verifier = self._make_verifier(nv.VerifyIO(workspace_id=WS))
            verifier._fetch_branch(work, branch)
            self.assertEqual(git(work, "rev-parse", "FETCH_HEAD"), tip)
            self.assertEqual(git(repo, "rev-parse", tracking), older)
            self.assertEqual(git(work, "rev-parse", "HEAD"), older)

    def test_stage2_finalize_fetch_timeout_reports_retry_without_accepting_stale_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"999.n1.verify.{VER_ID}"
            _, meta = self._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket)
            io.gh_state["pr_view"]["910"] = dict(state="MERGED", headRefOid=SHA_COMMIT,
                mergeCommit=dict(oid=SHA_MERGED), baseRefName=BRANCH, isCrossRepository=False)
            io.git_state["fetch_head"] = SHA_MERGED
            verifier = self._make_verifier(io)
            original = io.git
            fetches = []

            def fetch(cwd, *args, **kwargs):
                if args[0] == "fetch":
                    fetches.append(args)
                    if len(fetches) == 2:
                        raise RuntimeError("git fetch: connection timed out")
                return original(cwd, *args, **kwargs)

            io.git = fetch
            self.assertEqual(verifier.stage2_plan()["targets"], [SHA_MERGED])
            self.check_merged(io, meta, tmp)
            self.assertEqual(verifier.finalize(tested_shas=SHA_MERGED)["outcome"], "retry")
            self.assertEqual(meta["mtw_result"], ticket + ":retry")
            self.assertNotIn("mtw_verified", meta)
            self.assertEqual(fetches, [("fetch", "--no-tags", "--refmap=", "origin", f"refs/heads/{BRANCH}")] * 2)

    def test_stage2_rechecks_latest_tip_for_execution_policy_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            for change in ("checks.json", "qa/cases.json", "qa/setup.json", "tests/gates.json", "verify/recipes.json",
                           "verify/scripts/verify_stack.py", "project.json", "roles/rsi.md", "deploy.json"):
                with self.subTest(change=change):
                    io = FakeVerifyIO(work)
                    self._seed_issue(io, stage="mtw:verify:stage-2", ticket=f"934.n1.verify.{VER_ID}")
                    io.gh_state["pr_view"]["910"] = {
                        "number": 910, "state": "MERGED", "headRefOid": SHA_COMMIT,
                        "mergeCommit": {"oid": SHA_MERGED}, "baseRefName": BRANCH, "isCrossRepository": False,
                    }
                    io.git_state["fetch_head"] = SHA_TIP
                    io.git_state["diff_names"][f"{SHA_BASE}..{SHA_COMMIT}"] = ["other.py"]
                    io.git_state["diff_names"][f"{SHA_MERGED}..{SHA_TIP}"] = [".mtw/" + change]
                    plan = self._make_verifier(io).stage2_plan()
                    self.assertEqual(plan["targets"], [SHA_MERGED, SHA_TIP])
                    self.assertFalse(plan["metadata_only_drift"] or plan["disjoint_drift"])

    def test_stage2_skips_tip_and_reverify_when_drift_is_disjoint_from_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            io = FakeVerifyIO(work)
            ticket = f"934.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket)
            io.gh_state["pr_view"]["910"] = {
                "number": 910, "state": "MERGED", "headRefOid": SHA_COMMIT,
                "mergeCommit": {"oid": SHA_MERGED}, "baseRefName": BRANCH, "isCrossRepository": False,
            }
            io.git_state["fetch_head"] = SHA_TIP
            io.git_state["diff_names"][f"{SHA_BASE}..{SHA_COMMIT}"] = ["backend/scripts/export_pipeline_catalog.py"]
            io.git_state["diff_names"][f"{SHA_MERGED}..{SHA_TIP}"] = ["backend/app/dsh/skills.py"]

            plan = self._make_verifier(io).stage2_plan()
            self.assertEqual(plan["outcome"], "ready")
            self.assertTrue(plan["disjoint_drift"])
            self.assertEqual(plan["targets"], [SHA_MERGED])
            self.check_merged(io, io.issues[ISSUE_ID]["metadata"], tmp)

            # Even if origin/dev advances again to SHA_TIP2 with disjoint files, finalize passes instead of livelocking
            io.git_state["fetch_head"] = SHA_TIP2
            io.git_state["ancestors"].add((SHA_MERGED, SHA_TIP2))
            io.git_state["diff_names"][f"{SHA_MERGED}..{SHA_TIP2}"] = ["frontend/src/unrelated.ts"]
            fin = self._make_verifier(io).finalize(tested_shas=SHA_MERGED)
            self.assertEqual(fin["outcome"], "passed")

            # Overlapping file or shared lockfile STILL triggers reverify
            for risky in (["backend/scripts/export_pipeline_catalog.py"], ["frontend/package-lock.json"]):
                io.issues[ISSUE_ID]["metadata"].pop("mtw_result", None)
                io.git_state["diff_names"][f"{SHA_MERGED}..{SHA_TIP2}"] = risky
                fin_risky = self._make_verifier(io).finalize(tested_shas=SHA_MERGED)
                self.assertEqual(fin_risky["outcome"], "reverify", risky)

    def test_ci_repair_local_drift_allows_clean_advance_and_checks_origin_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            worker = self._make_verifier(io)
            origin_sha = "0" * 40
            io.git_state["fetch_head"] = SHA_TIP
            io.git_state["ancestors"].add((origin_sha, SHA_BASE))
            io.git_state["ancestors"].add((SHA_BASE, SHA_TIP))
            io.git_state["merge_tree_rc"] = 0

            clean = worker._check_target_drift_local(
                io.worktree,
                ci_mode="configured",
                base=SHA_BASE,
                tree_or_commit=SHA_TREE,
                is_ci_repair=True,
                origin_sha=origin_sha,
            )
            self.assertEqual(clean["action"], "ok")
            self.assertTrue(clean["clean_merge"])

            # Merge conflict on advanced target returns outdated so Dev can merge latest target
            io.git_state["merge_tree_rc"] = 1
            conflict = worker._check_target_drift_local(
                io.worktree,
                ci_mode="configured",
                base=SHA_BASE,
                tree_or_commit=SHA_TREE,
                is_ci_repair=True,
                origin_sha=origin_sha,
            )
            self.assertEqual(conflict["action"], "outdated")

            # Missing origin_sha -> base ancestry (e.g., rewritten history) still returns human
            io.git_state["ancestors"].discard((origin_sha, SHA_BASE))
            io.git_state["merge_tree_rc"] = 0
            rewritten = worker._check_target_drift_local(
                io.worktree,
                ci_mode="configured",
                base=SHA_BASE,
                tree_or_commit=SHA_TREE,
                is_ci_repair=True,
                origin_sha=origin_sha,
            )
            self.assertEqual(rewritten["action"], "human")

    def test_published_delivery_registers_local_cleanup_before_dispatch(self):
        import worktree_recovery
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"940.n1.verify.{VER_ID}"
            _, meta = self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket)
            ws = dict(json.loads(meta["mtw_issue_workspace"]), scope=io.scope, state="ready")
            meta["mtw_issue_workspace"] = json.dumps(ws)
            verifier = self._make_verifier(io)
            verifier.runtime_home = Path(tmp).resolve()
            result = verifier.deliver()
            self.assertEqual(result["outcome"], "published")
            self.assertEqual(result["local_cleanup"], "pending")
            queue = list(verifier.runtime_home.glob(worktree_recovery.PREFIX + "*.json"))
            self.assertEqual(len(queue), 1)
            self.assertEqual(json.loads(queue[0].read_bytes()), worktree_recovery._receipt(io.issues[ISSUE_ID]))
            self.assertTrue(Path(io.worktree).is_dir())

    def test_deliver_retries_transient_push_and_pr_create_with_readback_and_skips_duplicate_fetch(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"940.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket)
            counts = {"fetch": 0, "push": 0, "pr_create": 0}
            orig_git = io.git
            orig_gh = io.gh

            def flaky_git(cwd, *args, check=True, timeout=120):
                if args and args[0] == "fetch":
                    counts["fetch"] += 1
                if args and args[0] == "push":
                    counts["push"] += 1
                    if counts["push"] == 1:
                        raise RuntimeError("git push (exit 128): TLS connect error: unexpected eof while reading")
                return orig_git(cwd, *args, check=check, timeout=timeout)

            def flaky_gh(*args, parse_json=True):
                if args[:2] == ("pr", "create"):
                    counts["pr_create"] += 1
                    if counts["pr_create"] == 1:
                        raise RuntimeError('gh pr create: Post "https://api.github.com/graphql": EOF')
                return orig_gh(*args, parse_json=parse_json)

            io.git = flaky_git
            io.gh = flaky_gh
            with patch("native_verify.time.sleep"):
                res = self._make_verifier(io).deliver()
            self.assertEqual(res["outcome"], "published")
            self.assertEqual(counts["fetch"], 1)
            self.assertEqual(counts["push"], 2)
            self.assertEqual(counts["pr_create"], 2)

            # If push lost its response AFTER landing on remote, ls-remote readback skips a second push.
            io2 = FakeVerifyIO(tmp)
            ticket2 = f"941.n2.verify.{VER_ID}"
            self._seed_issue(io2, stage="mtw:verify:deliver", ticket=ticket2)
            push2 = {"n": 0}
            orig_git2 = io2.git

            def landed_git(cwd, *args, check=True, timeout=120):
                if args and args[0] == "push":
                    push2["n"] += 1
                    orig_git2(cwd, *args, check=check, timeout=timeout)
                    io2.git_state["ls_remote"] = f"{SHA_COMMIT}\trefs/heads/fix/issue-{ISSUE_ID}"
                    raise RuntimeError("git push (exit 128): TLS connect error: unexpected eof while reading")
                return orig_git2(cwd, *args, check=check, timeout=timeout)

            io2.git = landed_git
            with patch("native_verify.time.sleep"):
                res2 = self._make_verifier(io2).deliver()
            self.assertEqual(res2["outcome"], "published")
            self.assertEqual(push2["n"], 1)

            # Exhausted transient error on pr view reports clean retry instead of crashing.
            io3 = FakeVerifyIO(tmp)
            ticket3 = f"942.n3.verify.{VER_ID}"
            self._seed_issue(io3, stage="mtw:verify:deliver", ticket=ticket3)
            orig_gh3 = io3.gh

            def eof_view(*args, parse_json=True):
                if args[:2] == ("pr", "view"):
                    raise RuntimeError('gh pr view: TLS connect error: unexpected eof while reading')
                return orig_gh3(*args, parse_json=parse_json)

            io3.gh = eof_view
            with patch("native_verify.time.sleep"):
                res3 = self._make_verifier(io3).deliver()
            self.assertEqual(res3["outcome"], "retry")
            self.assertEqual(io3.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket3}:retry")

            # If pr create landed remotely before EOF, probe_list is reused without a second pr list or pr create.
            io4 = FakeVerifyIO(tmp)
            ticket4 = f"943.n4.verify.{VER_ID}"
            self._seed_issue(io4, stage="mtw:verify:deliver", ticket=ticket4)
            counts4 = {"pr_create": 0, "pr_list": 0}
            orig_gh4 = io4.gh

            def landed_pr_create(*args, parse_json=True):
                if args[:2] == ("pr", "list"):
                    counts4["pr_list"] += 1
                if args[:2] == ("pr", "create"):
                    counts4["pr_create"] += 1
                    orig_gh4(*args, parse_json=parse_json)
                    raise RuntimeError('gh pr create: Post "https://api.github.com/graphql": EOF')
                return orig_gh4(*args, parse_json=parse_json)

            io4.gh = landed_pr_create
            with patch("native_verify.time.sleep"):
                res4 = self._make_verifier(io4).deliver()
            self.assertEqual(res4["outcome"], "published")
            self.assertEqual(counts4["pr_create"], 1)
            self.assertEqual(counts4["pr_list"], 2)  # initial check + single recovery probe (no redundant third list)

    def test_ci_and_stage2_plan_transient_network_errors_report_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"945.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
            orig_gh = io.gh

            def eof_gh(*args, parse_json=True):
                if args[:2] == ("pr", "view"):
                    raise RuntimeError('gh pr view: Post "https://api.github.com/graphql": EOF')
                return orig_gh(*args, parse_json=parse_json)

            io.gh = eof_gh
            res_ci = self._make_verifier(io).ci()
            self.assertEqual(res_ci["outcome"], "retry")
            self.assertEqual(io.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:retry")

            io2 = FakeVerifyIO(tmp)
            ticket2 = f"946.n2.verify.{VER_ID}"
            self._seed_issue(io2, stage="mtw:verify:stage-2", ticket=ticket2)
            io2.gh = eof_gh
            res_s2 = self._make_verifier(io2).stage2_plan()
            self.assertEqual(res_s2["outcome"], "retry")
            self.assertEqual(io2.issues[ISSUE_ID]["metadata"]["mtw_result"], f"{ticket2}:retry")

    def test_stale_manual_rerun_reports_stop_immediately_and_stale_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            io = FakeVerifyIO(tmp)
            ticket = f"950.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:deliver", ticket=ticket)
            meta = io.issues[ISSUE_ID]["metadata"]
            claim = json.loads(meta["mtw_native_claim"])
            claim.update(run_id="run-failed-prep", state="assigned")
            meta["mtw_native_claim"] = json.dumps(claim)
            meta["mtw_consumed"] = ticket
            io.issues[ISSUE_ID]["assignee_id"] = None
            io.runs[ISSUE_ID] = [
                {"id": "run-failed-prep", "agent_id": VER_ID, "status": "failed", "attempt": 1},
                {
                    "id": "run-manual-rerun",
                    "agent_id": VER_ID,
                    "status": "running",
                    "attempt": 1,
                    "attribution": {"rerun_of_task_id": "run-failed-prep", "source": "direct_human"},
                },
            ]
            res = self._make_verifier(io).deliver()
            self.assertEqual(res["outcome"], "human")
            self.assertTrue(res["stale_ownership"])
            self.assertTrue(res["stop_immediately"])
            self.assertIn("hint", res)
            self.assertIn("stale_manual_rerun", res["reasons"])
            self.assertNotIn("other_agent_run_active", res["reasons"])
            self.assertNotIn("mtw_result", meta)

    def _make_dir_link(self, link, target):
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
            self.addCleanup(lambda p=link: p.unlink(missing_ok=True))
            return
        except OSError:
            if sys.platform != "win32":
                raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
        self.addCleanup(lambda p=link: os.rmdir(p) if p.exists() else None)

    def test_parent_baseline_cleans_only_its_own_git_worktree(self):
        import repo_fixture
        from setup_workflow import git

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, evidence, foreign = root / "repo", root / "evidence", root / "other"
            repo_fixture.clone_fixture(repo)
            evidence.mkdir()
            git(repo, "worktree", "add", "--detach", str(foreign), "HEAD")
            sentinel = foreign / "local.txt"
            sentinel.write_text("keep", encoding="utf-8")
            self._make_dir_link(evidence / "_parent_baseline", foreign)
            before = git(repo, "worktree", "list", "--porcelain")
            parent = git(repo, "rev-parse", "HEAD^")
            verifier = self._make_verifier(nv.VerifyIO(workspace_id=WS))
            rows = [dict(index=1, command=[sys.executable, "-c", "raise SystemExit(1)"])]
            matched, logs = verifier._verify_parent_failures(repo, evidence, parent, rows)
            self.assertTrue(matched)
            self.assertTrue(Path(logs[0]).is_file())
            self.assertEqual(git(repo, "worktree", "list", "--porcelain"), before)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertEqual(list(evidence.glob("_parent_baseline-*")), [])

    def test_parent_baseline_never_removes_foreign_or_replaced_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work, other, evidence = root / "work", root / "other", root / "evidence"
            for directory in (work, other, evidence):
                directory.mkdir()
            self._make_dir_link(evidence / "_parent_baseline", other)
            io = FakeVerifyIO(work)
            verifier = self._make_verifier(io)
            rows = [dict(index=1, command=["pytest"])]
            for scenario in ("success", "add_failed", "redirected", "replaced"):
                with self.subTest(scenario=scenario):
                    calls = []

                    def git(cwd, *args, check=True):
                        calls.append(args)
                        return (int(scenario == "add_failed"), "", "")

                    def run(cwd, command, log_file, timeout):
                        path = Path(cwd)
                        if scenario in ("redirected", "replaced"):
                            path.rename(path.with_suffix(".original"))
                            if scenario == "redirected":
                                self._make_dir_link(path, other)
                            else:
                                path.mkdir()
                        return 1, 0, "failed"

                    io.git, io.run_cmd = git, run
                    matched, _ = verifier._verify_parent_failures(work, evidence, SHA_BASE, rows)
                    self.assertEqual(matched, scenario == "success")
                    self.assertEqual(calls[0][:3], ("worktree", "add", "--detach"))
                    target = Path(calls[0][3])
                    self.assertEqual(target.parent, evidence)
                    self.assertNotEqual(target, evidence / "_parent_baseline")
                    self.assertEqual(calls[1:], [("worktree", "remove", "--force", str(target))]
                                     if scenario == "success" else [])

    def test_run_checks_rejects_in_tree_evidence_dir_before_mkdir_or_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "work"
            outside = root / "outside"
            work.mkdir()
            outside.mkdir()
            (work / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            (work / "__pycache__").mkdir()
            # Simulate a git worktree where `.git` is a regular file pointer.
            (work / ".git").write_text("gitdir: ../repo/.git/worktrees/work\n", encoding="utf-8")
            link_to_work = root / "link_to_work"
            self._make_dir_link(link_to_work, work)
            link_to_outside = work / "link_to_outside"
            self._make_dir_link(link_to_outside, outside)

            spec = root / "checks.json"
            spec.write_text(json.dumps({"executor": "host", "commands": [["pytest", "-q"]]}), encoding="utf-8")

            io = FakeVerifyIO(work)
            ticket = f"960.n1.verify.{VER_ID}"
            self._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
            executed = []

            def spy_run_cmd(cwd, command, log_file, timeout=3600):
                executed.append((command, log_file))
                Path(log_file).parent.mkdir(parents=True, exist_ok=True)
                Path(log_file).write_text("ok\n", encoding="utf-8")
                return 0, 0.1, "ok"

            io.run_cmd = spy_run_cmd
            verifier = self._make_verifier(io)
            ctx = verifier._load_context()

            bad_paths = [
                ("worktree_root", work, None),
                ("plain_subdir", work / "in_tree_verify_ev", work / "in_tree_verify_ev"),
                ("gitignored_subdir", work / "__pycache__" / "in_tree_verify_ev", work / "__pycache__" / "in_tree_verify_ev"),
                ("dot_git_file_subpath", work / ".git" / "in_tree_verify_ev", None),
                ("dot_git_file", work / ".git", None),
                ("symlink_into_worktree", link_to_work / "in_tree_verify_ev", work / "in_tree_verify_ev"),
                ("symlink_inside_worktree", link_to_outside / "ev", outside / "ev"),
            ]
            for label, ev_path, must_not_exist in bad_paths:
                with self.subTest(case=label):
                    res = verifier.run_checks(checks_file=spec, evidence_dir=ev_path)
                    self.assertFalse(res["ok"])
                    self.assertEqual(res["reasons"], ["evidence_inside_worktree"])
                    self.assertEqual(executed, [])
                    self.assertEqual(nv.Receipt(verifier, ctx).read(), [])
                    if must_not_exist is not None:
                        self.assertFalse(must_not_exist.exists())

            # Relative in-tree path when cwd == work is rejected; `../outside_ev` is allowed.
            with contextlib.chdir(work):
                rel_bad = verifier.run_checks(checks_file=spec, evidence_dir="in_tree_rel")
                self.assertFalse(rel_bad["ok"])
                self.assertEqual(rel_bad["reasons"], ["evidence_inside_worktree"])
                self.assertFalse((work / "in_tree_rel").exists())
                self.assertEqual(executed, [])

                rel_ok = verifier.run_checks(checks_file=spec, evidence_dir="../outside_rel_ev")
                self.assertTrue(rel_ok["ok"])
                self.assertEqual(len(executed), 1)
                self.assertEqual(len(nv.Receipt(verifier, ctx).read()), 1)

            # A subsequent rejected call must not wipe the previously minted valid receipt.
            again_bad = verifier.run_checks(checks_file=spec, evidence_dir=work / "after_valid_ev")
            self.assertFalse(again_bad["ok"])
            self.assertEqual(again_bad["reasons"], ["evidence_inside_worktree"])
            self.assertFalse((work / "after_valid_ev").exists())
            self.assertEqual(len(nv.Receipt(verifier, ctx).read()), 1)

            # Main checkout where `.git` is a directory must also reject `.git/...`.
            work_dir_git = root / "work_dir_git"
            (work_dir_git / ".git").mkdir(parents=True)
            io_git_dir = FakeVerifyIO(work_dir_git)
            self._seed_issue(io_git_dir, stage="mtw:verify:stage-1", ticket=f"961.n1.verify.{VER_ID}")
            git_dir_res = self._make_verifier(io_git_dir).run_checks(
                checks_file=spec, evidence_dir=work_dir_git / ".git" / "in_tree_ev"
            )
            self.assertFalse(git_dir_res["ok"])
            self.assertEqual(git_dir_res["reasons"], ["evidence_inside_worktree"])
            self.assertFalse((work_dir_git / ".git" / "in_tree_ev").exists())

            # Stage-2: outside base dir whose `<head>` child redirects into worktree must be rejected.
            io_s2 = FakeVerifyIO(work)
            s2_ticket = f"962.n1.verify.{VER_ID}"
            claim, meta = self._seed_issue(io_s2, stage="mtw:verify:stage-2", ticket=s2_ticket)
            io_s2.runs[ISSUE_ID].append({"id": "run-s2", "status": "running", "agent_id": VER_ID})
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-s2"))
            io_s2.gh_state["pr_view"]["910"] = {
                "number": 910, "state": "MERGED", "headRefOid": SHA_COMMIT,
                "mergeCommit": {"oid": SHA_MERGED}, "baseRefName": BRANCH, "isCrossRepository": False,
            }
            io_s2.git_state.update(fetch_head=SHA_MERGED, branch="", head=SHA_MERGED, tree=SHA_MERGED_TREE, head_tree=SHA_MERGED_TREE)
            s2_executed = []
            io_s2.run_cmd = lambda cwd, cmd, log, timeout=3600: (s2_executed.append(cmd) or (0, 0.1, "ok"))
            v2 = self._make_verifier(io_s2)
            self.assertEqual(v2.stage2_plan()["outcome"], "ready")
            s2_ev_base = root / "stage2_ev"
            s2_ev_base.mkdir()
            self._make_dir_link(s2_ev_base / SHA_MERGED, work)
            s2_res = v2.run_checks(checks_file=spec, evidence_dir=s2_ev_base)
            self.assertFalse(s2_res["ok"])
            self.assertEqual(s2_res["reasons"], ["evidence_inside_worktree"])
            self.assertEqual(s2_executed, [])
            self.assertEqual(nv.Receipt(v2, v2._load_context()).read(), [])

    def test_stage1_run_checks_blocks_regular_testcase_disallowed_paths_modes_and_tree_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args],
                    cwd=repo,
                ).decode("utf-8").strip()

            git("init", "-q", "-b", "main")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_existing.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            git("add", "tests/test_existing.py")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("checkout", "-qb", f"mtw/issue-{ISSUE_ID}")
            blob = git("rev-parse", ":tests/test_existing.py")

            checks_file = root / "checks.json"
            checks_file.write_text(
                json.dumps({"executor": "host", "commands": [[sys.executable, "-c", "print('ok')"]]}),
                encoding="utf-8",
            )

            def make_case(tree_sha, *, ticket_suffix):
                io = FakeVerifyIO(repo)
                io.git = nv.VerifyIO(workspace_id=WS).git
                seen = []

                def fake_run_cmd(cwd, command, log_file, timeout=3600):
                    seen.append(list(command))
                    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
                    Path(log_file).write_text("ok\n", encoding="utf-8")
                    return 0, 0.01, "ok"

                io.run_cmd = fake_run_cmd
                ticket = f"965.{ticket_suffix}.verify.{VER_ID}"
                self._seed_issue(
                    io,
                    stage="mtw:verify:stage-1",
                    ticket=ticket,
                    labels=["mtw:type:testcase", "mtw:source:issuebot", "mtw:verify:stage-1"],
                    creator_id="agent-issue",
                )
                marker = scope_marker(make_scope_cfg(), "mtw:Issue-a", "issue")
                io.agents["agent-issue"] = {
                    "id": "agent-issue",
                    "name": "mtw:Issue-a",
                    "instructions": f"MTW_NATIVE_ISSUEBOT 1\n{marker}\n",
                }
                cand = f"100.n1.dev.{DEV_ID}:{base}:{base}:-:-:{tree_sha}"
                rev = f"200.n2.review.{REV_ID}:{cand}"
                meta = io.issues[ISSUE_ID]["metadata"]
                meta.update(mtw_candidate=cand, mtw_reviewed=rev, mtw_review_input=rev)
                claim = json.loads(meta["mtw_native_claim"])
                claim["input"] = rev
                meta["mtw_native_claim"] = json.dumps(claim)
                return self._make_verifier(io), seen

            # 1) Disallowed production source path on regular testcase
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            git("add", "src/app.py")
            ver, seen = make_case(git("write-tree"), ticket_suffix="n1")
            ev1 = root / "ev1"
            res = ver.run_checks(checks_file=str(checks_file), evidence_dir=str(ev1))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reasons"], ["testcase_disallowed_paths"])
            self.assertEqual(seen, [])
            self.assertFalse(ev1.exists())

            # 2) Deleting existing test file (status D)
            git("reset", "--hard", "-q", base)
            git("rm", "-q", "tests/test_existing.py")
            ver, seen = make_case(git("write-tree"), ticket_suffix="n2")
            self.assertEqual(ver.preflight()["reasons"], ["testcase_disallowed_paths"])
            ev2 = root / "ev2"
            res = ver.run_checks(checks_file=str(checks_file), evidence_dir=str(ev2))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reasons"], ["testcase_disallowed_paths"])
            self.assertEqual(seen, [])
            self.assertFalse(ev2.exists())

            # 3) Staging 120000 symlink in index (with clean working tree)
            git("reset", "--hard", "-q", base)
            git("config", "core.symlinks", "false")
            git("update-index", "--add", "--cacheinfo", f"120000,{blob},tests/test_symlink.py")
            git("checkout", "--", "tests/test_symlink.py")
            ver, seen = make_case(git("write-tree"), ticket_suffix="n3")
            self.assertEqual(ver.preflight()["reasons"], ["testcase_disallowed_paths"])
            ev3 = root / "ev3"
            res = ver.run_checks(checks_file=str(checks_file), evidence_dir=str(ev3))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reasons"], ["testcase_disallowed_paths"])
            self.assertEqual(seen, [])
            self.assertFalse(ev3.exists())

            # 4) Staging 160000 gitlink in index (with clean working tree)
            git("reset", "--hard", "-q", base)
            git("update-index", "--add", "--cacheinfo", f"160000,{base},tests/submod")
            (repo / "tests" / "submod").mkdir(parents=True, exist_ok=True)
            ver, seen = make_case(git("write-tree"), ticket_suffix="n4")
            self.assertEqual(ver.preflight()["reasons"], ["testcase_disallowed_paths"])
            ev4 = root / "ev4"
            res = ver.run_checks(checks_file=str(checks_file), evidence_dir=str(ev4))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reasons"], ["testcase_disallowed_paths"])
            self.assertEqual(seen, [])
            self.assertFalse(ev4.exists())

            # 5) Valid new test file passes; mutating staged tree after candidate registration fails closed
            git("reset", "--hard", "-q", base)
            if (repo / "tests" / "submod").exists():
                (repo / "tests" / "submod").rmdir()
            (repo / "tests" / "test_added.py").write_text("def test_new(): assert True\n", encoding="utf-8")
            git("add", "tests/test_added.py")
            valid_tree = git("write-tree")
            ver, seen = make_case(valid_tree, ticket_suffix="n5")
            res_ok = ver.run_checks(checks_file=str(checks_file), evidence_dir=str(root / "ev5"))
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertTrue(seen)

            (repo / "tests" / "test_added.py").write_text("def test_new(): assert 1 == 1\n", encoding="utf-8")
            git("add", "tests/test_added.py")
            ver_drift, seen_drift = make_case(valid_tree, ticket_suffix="n6")
            ev6 = root / "ev6"
            res_drift = ver_drift.run_checks(checks_file=str(checks_file), evidence_dir=str(ev6))
            self.assertFalse(res_drift["ok"])
            self.assertEqual(res_drift["reasons"], ["worktree_snapshot_mismatch"])
            self.assertEqual(seen_drift, [])
            self.assertFalse(ev6.exists())

    def test_work_type_paths_blocks_symlinks_and_gitlinks_for_verify_skill_and_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args],
                    cwd=repo,
                ).decode("utf-8").strip()

            git("init", "-q", "-b", "main")
            (repo / ".mtw" / "verify").mkdir(parents=True)
            (repo / ".mtw" / "verify" / "SKILL.md").write_text("base\n", encoding="utf-8")
            (repo / ".mtw" / "features").mkdir(parents=True)
            (repo / ".mtw" / "features" / "index.json").write_text("{}\n", encoding="utf-8")
            (repo / ".mtw" / "features" / "part-old.json").write_text("{}\n", encoding="utf-8")
            git("add", ".mtw")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            blob = git("rev-parse", ":.mtw/verify/SKILL.md")

            ver = nv.NativeVerifier(
                workspace=WS, project=PROJ, repository=REPO, branch=BRANCH,
                agent_id=VER_ID, tech_lead=TECH_LEAD, issue_id=ISSUE_ID,
                io=nv.VerifyIO(workspace_id=WS),
            )
            vs_issue = {"description": "MTW_VERIFY_SKILL_MAINTAIN\n\n维护 .mtw/verify/", "metadata": {}}

            # Verify-skill maintain: 120000 symlink & 160000 gitlink rejected
            for mode, obj, path in (("120000", blob, ".mtw/verify/link.md"), ("160000", base, ".mtw/verify/sub")):
                git("reset", "--hard", "-q", base)
                git("update-index", "--add", "--cacheinfo", f"{mode},{obj},{path}")
                self.assertEqual(
                    ver._validate_work_type_paths(str(repo), "mtw:type:testcase", base, issue=vs_issue),
                    ["verify_skill_disallowed_paths"],
                )

            # Catalog: 120000 symlink & 160000 gitlink rejected; deleting obsolete part JSON stays allowed
            for mode, obj, path in (("120000", blob, ".mtw/features/link.json"), ("160000", base, ".mtw/features/sub.json")):
                git("reset", "--hard", "-q", base)
                git("update-index", "--add", "--cacheinfo", f"{mode},{obj},{path}")
                self.assertEqual(
                    ver._validate_work_type_paths(str(repo), "mtw:type:catalog", base),
                    ["catalog_disallowed_paths"],
                )
            git("reset", "--hard", "-q", base)
            git("rm", "-q", ".mtw/features/part-old.json")
            self.assertEqual(ver._validate_work_type_paths(str(repo), "mtw:type:catalog", base), [])


if __name__ == "__main__":
    unittest.main()
