"""Offline integration tests. No real Multica CLI, deployment or application credentials."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_runtime as checks
import cleanup
import dispatch_runtime as dispatch
import multica_api
import native_dispatch as nd
import runtime_bundle as bundle
import test_native_dispatch as df
import test_native_verify as vf
from installation_lock import installation_lock
from setup_workflow import WORKFLOW_VERSION, scope_marker


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_release_scan_rejects_redirected_parent_and_reparse_leaf(self):
        source = self.root / "source"
        folder = source / "scripts"
        folder.mkdir(parents=True)
        script = folder / "main.py"
        script.write_bytes(b"pass\n")
        self.assertEqual(bundle._files(source), {"scripts/main.py": b"pass\n"})
        resolve, lstat = Path.resolve, Path.lstat
        with patch.object(Path, "resolve", lambda path: self.root if path == folder else resolve(path)):
            with self.assertRaisesRegex(ValueError, "Redirected runtime"):
                bundle._files(source)

        def redirected(path):
            info = lstat(path)
            if path == script:
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        with patch.object(Path, "lstat", redirected):
            with self.assertRaisesRegex(ValueError, "Redirected runtime"):
                bundle._release_files(source)
        script.write_bytes(b"edit\n")
        self.assertEqual(bundle._release_files(source), {"scripts/main.py": b"edit\n"})

    def test_preview_is_read_only_and_release_is_pinned(self):
        expected = bundle.runtime_scripts(self.root, apply=False)
        self.assertEqual(list(self.root.iterdir()), [])
        scripts = bundle.runtime_scripts(self.root, apply=True)
        self.assertEqual(expected, scripts)
        self.assertEqual(bundle.installed_home(scripts / "native_verify.py"), self.root)
        self.assertIsNone(bundle.installed_home(nd.__file__))
        self.assertEqual(bundle.runtime_scripts(self.root, apply=True), scripts)
        (scripts / "native_dispatch.py").write_text("broken", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            bundle.runtime_scripts(self.root, apply=True)
        self.assertEqual((scripts / "native_dispatch.py").read_text(), "broken")

    def test_publishing_never_marks_a_release_verified(self):
        src = self.root / "src-ok"
        (src / "scripts").mkdir(parents=True)
        for name in ("native_dispatch.py", "dev_checks.py"):
            (src / "scripts" / name).write_text("X = 1\n", encoding="utf8")
        before = set(bundle._VERIFIED_SOURCES)
        with patch.object(bundle.subprocess, "run") as run:
            bundle.runtime_scripts(self.root, apply=True, source=src)
        run.assert_called_once()
        self.assertEqual(bundle._VERIFIED_SOURCES, before)

    def test_failed_import_cannot_publish_a_partial_release(self):
        src = self.root / "src"
        (src / "scripts").mkdir(parents=True)
        (src / "scripts/native_dispatch.py").write_text("if ", encoding="utf8")
        with self.assertRaises(SyntaxError):
            bundle.runtime_scripts(self.root, apply=True, source=src)
        self.assertFalse(any(p.is_dir() for p in (self.root / "releases").iterdir()))

    def test_undefined_name_in_function_blocks_release_and_all_skill_scripts_are_clean(self):
        src = self.root / "src-undef"
        (src / "scripts").mkdir(parents=True)
        (src / "scripts/dev_checks.py").write_text("def authorize():\n    return sys.modules\n", encoding="utf8")
        with self.assertRaisesRegex(NameError, "authorize:sys"):
            bundle.runtime_scripts(self.root, apply=True, source=src)
        self.assertFalse(any(p.is_dir() for p in (self.root / "releases").iterdir()))
        skills_root = Path(__file__).resolve().parents[2]
        for script in sorted(skills_root.glob("*/scripts/*.py")):
            with self.subTest(script=script.relative_to(skills_root).as_posix()):
                self.assertEqual(bundle.check_undefined_names(script.read_text(encoding="utf8"), str(script)), [])

    def test_cleanup_preserves_unmanaged_release_entries_but_accepts_bytecode(self):
        home = self.root / ".multica"
        scripts = bundle.runtime_scripts(home, apply=True)
        cache = scripts / "__pycache__"
        cache.mkdir()
        (cache / "native_verify.cpython-312.pyc").write_bytes(b"cache")
        self.assertEqual(cleanup.safe_home(home, self.root), home)
        for extra in (scripts.parent / "notes.txt", scripts / "helpers", scripts.parent / "templates/custom.txt",
                      cache / "notes.txt", cache / "foreign.cpython-312.pyc"):
            with self.subTest(extra=extra):
                if extra.suffix:
                    extra.write_text("preserve")
                else:
                    extra.mkdir()
                with self.assertRaisesRegex(ValueError, "Unknown runtime entry"):
                    cleanup.safe_home(home, self.root)
                with self.assertRaisesRegex(ValueError, "Unknown runtime entry"):
                    bundle.runtime_scripts(home, apply=True)
                self.assertTrue(extra.exists())
                if extra.is_dir():
                    extra.rmdir()
                else:
                    extra.unlink()

    def test_workspace_context_follows_parallel_reads(self):
        token = multica_api.workspace_id.set("only-this-team")
        try:
            barrier = threading.Barrier(2, timeout=5)
            def read():
                barrier.wait()
                return multica_api.workspace_id.get()
            self.assertEqual(dispatch.parallel_reads({"a": read, "b": read}),
                             {"a": "only-this-team", "b": "only-this-team"})
        finally:
            multica_api.workspace_id.reset(token)

    def runner(self, cfg, io):
        agent = nd.NativeDispatcher(cfg, mode="dev", io=io)
        agent.runtime_home = self.root
        return agent

    def test_installed_pass_uses_fewer_reads_without_changing_outcome(self):
        counts = []
        for release in (False, True):
            cfg, io, issue = df.NativeDispatchTests()._finished_dev()
            disp = self.runner(cfg, io) if release else nd.NativeDispatcher(cfg, mode="dev", io=io)
            report = disp.run()
            self.assertEqual((report["handoffs"], report["dispatched"]), (1, 1))
            claim = json.loads(issue["metadata"]["mtw_native_claim"])
            self.assertEqual(claim["role"], "review")
            self.assertEqual("dispatch_wake" in claim, release)
            counts.append(len(io.calls))
        self.assertLess(counts[1], counts[0])

    def test_concurrent_hint_cannot_launch_second_dispatch(self):
        cfg, io, issue = df.NativeDispatchTests()._finished_dev()
        with installation_lock(self.root / "dev-pass"):
            result = dispatch.run_exclusive(self.runner(cfg, io))
        self.assertEqual(result["exit_reason"], "pass_already_running")
        self.assertFalse(io.calls)
        self.assertEqual(dispatch.run_exclusive(self.runner(cfg, io))["dispatched"], 1)

    def test_worker_records_candidate_files_and_rejects_old_ticket(self):
        cfg, io, issue = df.NativeDispatchTests()._finished_dev()
        issue["identifier"] = "BMTX-79"
        work = self.root / "bmtx-79-login"
        work.mkdir()
        meta = issue["metadata"]
        meta["mtw_issue_workspace"] = json.dumps(dict(issue="feature", state="ready",
                                                      path=str(work), branch="mtw/bmtx-79-login", scope=cfg["native_scope"]))
        io.runs["feature"][0]["status"] = "running"
        with patch.object(Path, "cwd", return_value=work), patch.object(
                dispatch, "_text_merge_spans", return_value={}), patch(
                "dispatch_runtime.subprocess.check_output", return_value=b"shared\0other\0") as git:
            result = dispatch.worker_done(io.cli, "feature", meta["mtw_ticket"])
            self.assertEqual(result["files"], 2)
            self.assertEqual(json.loads(meta["mtw_candidate_files"])["files"], ["other", "shared"])
            calls_before_rejected_ticket = git.call_count
            meta["mtw_consumed"] = meta["mtw_ticket"]
            with self.assertRaises(ValueError):
                dispatch.worker_done(io.cli, "feature", meta["mtw_ticket"])
            self.assertEqual(git.call_count, calls_before_rejected_ticket)

    def test_dispatch_binds_late_run_once_and_refuses_ambiguous_history(self):
        for mismatch in ("", "prior", "multiple", "agent", "ticket"):
            with self.subTest(mismatch=mismatch):
                cfg, io, item = df.NativeDispatchTests()._finished_dev()
                meta = item["metadata"]
                claim = dict(json.loads(meta["mtw_native_claim"]), state="prepared", run_id=None,
                             prior_run_ids=["dev-run"] if mismatch == "prior" else [])
                meta["mtw_native_claim"] = json.dumps(claim)
                runs = io.runs["feature"]
                runs[0]["status"] = "running"
                if mismatch == "multiple":
                    runs.append(dict(runs[0], id="another", status="completed"))
                if mismatch == "agent":
                    runs[0]["agent_id"] = "other"
                if mismatch == "ticket":
                    meta["mtw_ticket"] = "other"
                for _ in range(2):
                    self.assertEqual(self.runner(cfg, io).run()["dispatched"], 0)
                saved = json.loads(meta["mtw_native_claim"])
                if mismatch:
                    self.assertEqual(saved, claim)
                else:
                    self.assertEqual(saved, dict(claim, state="assigned", run_id="dev-run"))
                    self.assertEqual(sum(c[:6] == ("issue", "metadata", "set", "feature", "--key",
                                                  "mtw_native_claim") for c in io.calls), 1)

    def test_worker_done_accepts_only_the_new_active_run_before_binding(self):
        _, io, item = df.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        claim = dict(json.loads(meta["mtw_native_claim"]), state="prepared", run_id=None, prior_run_ids=[])
        meta.update(mtw_native_claim=json.dumps(claim), mtw_result=claim["ticket"] + ":fail")
        io.runs["feature"][0]["status"] = "running"
        self.assertEqual(dispatch.worker_done(io.cli, "feature", claim["ticket"])["files"], 0)
        io.runs["feature"].append(dict(id="second", agent_id=claim["agent"], status="running"))
        with self.assertRaisesRegex(ValueError, "Worker run changed"):
            dispatch.worker_done(io.cli, "feature", claim["ticket"])

    def test_verified_overlap_only_delays_later_issue(self):
        cfg, io, issue = df.NativeDispatchTests()._finished_dev()
        for name, paths in (("a", ["shared"]), ("b", ["shared", "unique"]), ("c", ["other"])):
            candidate = issue["metadata"]["mtw_candidate"]
            row = io.add_issue(name, status="in_review", creator_id="agent-issue",
                               labels=("mtw:type:feature", "mtw:source:issuebot", "mtw:review:pending"),
                               metadata=dict(mtw_native_scope=cfg["native_scope"], mtw_candidate=candidate,
                                             mtw_candidate_files=json.dumps(dict(files=paths, candidate=candidate))))
            row["updated_at"] = io.now().isoformat()
        del io.issues["feature"]
        report = self.runner(cfg, io).run()
        self.assertEqual(report["dispatched"], 2)
        self.assertIsNone(io.issues["b"]["assignee_id"])
        self.assertTrue(any(a["kind"] == "wait_overlap" for a in report["actions"]))
        self.assertFalse(dispatch.overlap_map(io.issues.values(), io.now() + timedelta(minutes=31)))
        io.issues["a"]["metadata"]["mtw_candidate"] = "replaced"
        self.assertFalse(dispatch.overlap_map(io.issues.values(), io.now()))
        io.issues["a"]["status"] = "done"
        self.assertEqual(self.runner(cfg, io).run()["dispatched"], 1)

    def test_candidate_file_hints_use_real_git_text_edits(self):
        repo = self.root / "text-edits"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, stderr=subprocess.DEVNULL).decode().strip()

        git("init", "-q")
        original = [f"line {n:03d}\n" for n in range(1, 101)]
        source = repo / "shared.txt"
        source.write_text("".join(original), encoding="utf-8")
        (repo / "asset.bin").write_bytes(b"before\0data")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
        base = git("rev-parse", "HEAD")

        trees = []
        for line in (10, 80):
            changed = list(original)
            changed[line - 1] = f"changed {line}\n"
            source.write_text("".join(changed), encoding="utf-8")
            (repo / "asset.bin").write_bytes(f"changed {line}\0data".encode())
            git("add", ".")
            trees.append(git("write-tree"))

        first = dispatch._text_merge_spans(base, trees[0], ["shared.txt", "asset.bin"], cwd=repo)
        second = dispatch._text_merge_spans(base, trees[1], ["shared.txt", "asset.bin"], cwd=repo)
        self.assertEqual(first, {"shared.txt": [[10, 1]]})
        self.assertEqual(second, {"shared.txt": [[80, 1]]})

        ticket = "100.n.dev.agent-dev"
        candidates = [f"{ticket}:{base}:{base}:-:-:{tree}" for tree in trees]
        saved = {}

        def cli(*args):
            saved[args[5]] = args[9]

        cwd = Path.cwd()
        try:
            os.chdir(repo)
            with patch.object(dispatch, "verify_registered_worktree"):
                count = dispatch.record_candidate_files(cli, {"id": "sample"},
                                                        {"mtw_candidate": candidates[0]}, {}, ticket)
                first_payload = json.loads(saved["mtw_candidate_files"])
                count = dispatch.record_candidate_files(cli, {"id": "sample"},
                                                        {"mtw_candidate": candidates[1]}, {}, ticket)
        finally:
            os.chdir(cwd)
        self.assertEqual(count, 2)
        payload = json.loads(saved["mtw_candidate_files"])
        self.assertEqual(dict(zip(payload["files"], payload["text_merge"]["spans"])),
                         {"asset.bin": [], "shared.txt": second["shared.txt"]})
        def review(i, candidate, evidence):
            return dict(id=i, identifier=i, labels=[{"name": "mtw:review:pending"}],
                        metadata=dict(mtw_candidate=candidate, mtw_candidate_files=json.dumps(evidence)))

        owner = review("first", candidates[0], first_payload)
        later = review("second", candidates[1], payload)
        self.assertIsNone(dispatch.candidate_overlap(later, {"shared.txt"}, {"shared.txt": [owner]}))
        self.assertEqual(dispatch.candidate_overlap(later, {"asset.bin"}, {"asset.bin": [owner]}),
                         (["first"], 1))

    def test_quota_moves_to_fresh_ticket_only_on_eligible_spare(self):
        cfg, io, issue = df.NativeDispatchTests()._finished_dev()
        # Reach Verify stage 1 by the normal Dev and Review path.
        self.runner(cfg, io).run()
        meta = issue["metadata"]
        io.runs["feature"][-1]["status"] = "completed"
        ticket = meta["mtw_ticket"]
        proof = ticket + ":" + meta["mtw_candidate"]
        meta.update(mtw_result=ticket + ":approved", mtw_review_input=proof, mtw_reviewed=proof)
        self.runner(cfg, io).run()
        old = meta["mtw_ticket"]
        io.runs["feature"][-1].update(status="failed", error="RESOURCE_EXHAUSTED (code 429)")
        original = next(a for a in io.agents if a["id"] == "agent-verify")
        spare = dict(original, id="spare", name="mtw:Verify-spare")
        spare["instructions"] = "\n".join(
            scope_marker(dict(cfg, workflow_version=WORKFLOW_VERSION), spare["name"], "verify")
            if line.startswith("MTW_SCOPE ") else line for line in original["instructions"].splitlines())
        io.agents.append(spare)
        cfg["pools"]["verify"].append(dict(cfg["pools"]["verify"][0], id="spare", name=spare["name"]))
        self.assertEqual(self.runner(cfg, io).run()["dispatched"], 1)
        current = json.loads(meta["mtw_native_claim"])
        self.assertEqual(current["agent"], "spare")
        self.assertEqual(current["input"], proof)
        self.assertNotEqual(current["ticket"], old)
        self.assertEqual(current["resume_from"], old)
        self.assertEqual(meta["mtw_consumed"], old)
        self.assertEqual(self.runner(cfg, io).run()["dispatched"], 0)

    def test_wake_validates_rule_and_skips_active_and_imminent_runs(self):
        cfg, io, item = df.NativeDispatchTests()._finished_dev()
        item["workspace_id"] = cfg["workspace"]
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        claim["dispatch_wake"] = dict(control=cfg["control_issue"], rule="ap-dev", agent=cfg["dispatcher_agent"])
        item["metadata"]["mtw_native_claim"] = json.dumps(claim)
        calls = []
        def cli(*args):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                            owner_id="owner", permission_mode="private")
            if args[:2] == ("autopilot", "trigger"):
                calls.append(args)
                return {}
            return io.cli(*args)
        row = io.ap_runs["ap-dev"][0]
        row["triggered_at"] = row["created_at"]
        def wake(instant):
            return dispatch.wake_dispatch(cli, item, claim, instant)
        self.assertEqual(wake(io.now() + timedelta(minutes=4, seconds=40)), "schedule_due")
        row["status"] = "running"
        self.assertEqual(wake(io.now()), "coalesced")
        row["status"] = "completed"
        self.assertEqual(wake(io.now()), "requested")
        io.autopilots["ap-dev"]["status"] = "paused"
        self.assertEqual(wake(io.now()), "rule_changed")
        item["metadata"]["mtw_consumed"] = claim["ticket"]
        self.assertEqual(wake(io.now()), "not_eligible")
        self.assertEqual(len(calls), 1)

    def _permission_wake_fixture(self, caller="owner"):
        cfg, io, item = df.NativeDispatchTests()._finished_dev()
        item["workspace_id"] = cfg["workspace"]
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        claim["dispatch_wake"] = dict(control=cfg["control_issue"], rule="ap-dev", agent=cfg["dispatcher_agent"])
        item["metadata"].update(mtw_native_claim=json.dumps(claim), mtw_result=claim["ticket"] + ":fail")
        io.ap_runs["ap-dev"][0]["triggered_at"] = io.ap_runs["ap-dev"][0]["created_at"]
        target = dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                      owner_id="owner", permission_mode="private", invocation_targets=[])
        triggers = [dict(kind="schedule", enabled=True, cron_expression="*/5 * * * *",
                         next_run_at=(io.now() + timedelta(minutes=4)).isoformat())]
        calls = []

        def cli(*args):
            calls.append(args)
            if args == ("user", "profile", "get"):
                return {"id": caller}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(target)
            if args == ("autopilot", "get", "ap-dev"):
                return dict(autopilot=dict(io.autopilots["ap-dev"]), triggers=triggers)
            if args[:2] == ("autopilot", "trigger"):
                return {"run_id": "accepted"}
            return io.cli(*args)

        return io, item, claim, target, triggers, calls, cli

    def test_wake_authorizes_actual_profile_owner_and_explicit_grantee(self):
        for caller in ("owner", "member"):
            with self.subTest(caller=caller):
                io, item, claim, target, _, calls, cli = self._permission_wake_fixture(caller)
                if caller == "member":
                    target.update(permission_mode="public_to", invocation_targets=[
                        dict(target_type="member", target_id=caller)])
                self.assertEqual(dispatch.wake_dispatch(cli, item, claim, io.now(), home=self.root), "requested")
                self.assertEqual([c for c in calls if c[:2] == ("autopilot", "trigger")],
                                 [("autopilot", "trigger", "ap-dev")])

    def test_cross_owner_worker_keeps_handoff_and_recheck_without_manual_skip(self):
        io, item, claim, _, _, calls, cli = self._permission_wake_fixture("member")
        run = io.runs[item["id"]][0]
        run["status"] = "running"
        # Attribution describes who assigned the work, not this CLI's principal.
        io.agent_tasks[claim["agent"]] = [dict(
            id=run["id"], agent_id=claim["agent"], issue_id=item["id"],
            workspace_id=item["workspace_id"], status="running",
            attribution=dict(precise=True, source="delegation", initiator={"id": "owner"}),
        )]
        original = json.dumps(item, sort_keys=True)
        history = json.dumps(io.ap_runs, sort_keys=True)
        with patch.dict(os.environ, MULTICA_TASK_ID=run["id"], MULTICA_AGENT_ID=claim["agent"],
                        MULTICA_WORKSPACE_ID=item["workspace_id"]):
            receipt = dispatch.worker_done(cli, item["id"], claim["ticket"], now=io.now(), home=self.root)
        self.assertEqual(receipt["files"], 0)
        self.assertEqual(receipt["wake"], dict(status="awaiting_schedule", reason="invoke_not_granted",
                                             handoff="recorded", recheck_requested=True,
                                             scheduled=True, trigger="not_sent"))
        self.assertEqual(json.dumps(item, sort_keys=True), original)
        self.assertEqual(json.dumps(io.ap_runs, sort_keys=True), history)
        self.assertFalse(any(c[:2] == ("autopilot", "trigger") for c in calls))
        marker = json.loads(dispatch._recheck_path(self.root, "dev").read_text(encoding="utf8"))
        self.assertEqual((marker["issue"], marker["ticket"]), (item["id"], claim["ticket"]))
        self.assertTrue(dispatch._consume_recheck(self.root, "dev", io.now().timestamp(), 0))

    def test_wake_unknown_or_drifted_identity_never_triggers(self):
        for change in ("unknown", "wrong_task", "wrong_agent", "wrong_workspace", "target", "permission"):
            with self.subTest(change=change):
                io, item, claim, target, _, calls, cli = self._permission_wake_fixture(None if change == "unknown" else "owner")
                env = {}
                if change.startswith("wrong_"):
                    run = io.runs[item["id"]][0]
                    run["status"] = "running"
                    io.agent_tasks[claim["agent"]] = [dict(
                        id=run["id"], agent_id=claim["agent"], issue_id=item["id"],
                        workspace_id=item["workspace_id"], status="running")]
                    env = dict(MULTICA_TASK_ID=run["id"], MULTICA_AGENT_ID=claim["agent"],
                               MULTICA_WORKSPACE_ID=item["workspace_id"])
                    env[{"wrong_task": "MULTICA_TASK_ID", "wrong_agent": "MULTICA_AGENT_ID",
                         "wrong_workspace": "MULTICA_WORKSPACE_ID"}[change]] = "foreign"
                elif change == "target":
                    target["workspace_id"] = "foreign"
                elif change == "permission":
                    target["permission_mode"] = "unrecognized"
                with patch.dict(os.environ, env):
                    out = dispatch.wake_dispatch(cli, item, claim, io.now(), home=self.root)
                self.assertIsInstance(out, dict)
                self.assertNotEqual(out["reason"], "invoke_not_granted")
                self.assertEqual(out["trigger"], "not_sent")
                self.assertFalse(any(c[:2] == ("autopilot", "trigger") for c in calls))

    def test_wake_rechecks_scope_and_claim_after_authorization(self):
        for change in ("scope", "claim", "ticket", "consumed"):
            with self.subTest(change=change):
                io, item, claim, _, _, calls, base_cli = self._permission_wake_fixture()
                snapshot = json.loads(json.dumps(item))

                def cli(*args):
                    out = base_cli(*args)
                    if args[:2] == ("agent", "get"):
                        meta = item["metadata"]
                        key = {"scope": "mtw_native_scope", "claim": "mtw_native_claim",
                               "ticket": "mtw_ticket", "consumed": "mtw_consumed"}[change]
                        meta[key] = claim["ticket"] if change == "consumed" else "changed"
                    return out

                self.assertEqual(dispatch.wake_dispatch(cli, snapshot, claim, io.now(), home=self.root), "not_eligible")
                self.assertFalse(any(c[:2] == ("autopilot", "trigger") for c in calls))

    def test_wake_unavailable_or_rejected_is_structured_and_not_success(self):
        for failure in ("profile", "trigger", "rejected", "no_schedule"):
            with self.subTest(failure=failure):
                io, item, claim, _, triggers, calls, base_cli = self._permission_wake_fixture(
                    "member" if failure == "no_schedule" else "owner")
                if failure == "no_schedule":
                    triggers.clear()

                def cli(*args):
                    if failure == "profile" and args == ("user", "profile", "get"):
                        raise RuntimeError("unavailable token=must-not-leak")
                    if args[:2] == ("autopilot", "trigger"):
                        if failure == "trigger":
                            raise RuntimeError("permission changed token=must-not-leak")
                        if failure == "rejected":
                            return {"run": {"id": "skipped-run", "status": "skipped", "error": "must-not-leak"}}
                    return base_cli(*args)

                out = dispatch.wake_dispatch(cli, item, claim, io.now(), home=self.root)
                self.assertIsInstance(out, dict)
                self.assertNotIn("must-not-leak", json.dumps(out))
                if failure == "no_schedule":
                    self.assertEqual((out["status"], out["scheduled"]), ("unavailable", False))
                elif failure == "profile":
                    self.assertEqual((out["reason"], out["operation"]), ("wake_check_failed", "authorization"))
                elif failure == "trigger":
                    self.assertEqual((out["reason"], out["trigger"]), ("trigger_failed", "failed"))
                else:
                    self.assertEqual((out["reason"], out["run_id"], out["run_status"]),
                                     ("trigger_rejected", "skipped-run", "skipped"))

    def test_release_safety_utf8_reaches_dev_and_verify_workers_only(self):
        import dev_checks
        from native_verify import VerifyIO

        io = VerifyIO(workspace_id="offline")
        with patch.dict(os.environ, PYTHONUTF8="0", CHECK_SENTINEL="keep"), patch("subprocess.run") as run:
            run.return_value.returncode = 0
            for name, runner in (("dev", dev_checks.run_step), ("verify", io.run_cmd)):
                runner(self.root, checks.BATCH[2].copy(), self.root / (name + "-gate.log"))
                env = run.call_args.kwargs["env"]
                self.assertEqual(env["PYTHONUTF8"], "1")
                self.assertEqual(env["CHECK_SENTINEL"], "keep")
                self.assertEqual(os.environ["PYTHONUTF8"], "0")
                runner(self.root, checks.BATCH[0], self.root / (name + "-sync.log"))
                self.assertIsNone(run.call_args.kwargs.get("env"))

    def test_lane_barrier_and_failure_order(self):
        barrier = threading.Barrier(2, timeout=5)
        finished = []
        def execute(i, cmd):
            if i in (1, 2):
                barrier.wait()
            if i == 6:
                self.assertCountEqual(finished, [1, 2, 3, 4, 5])
            finished.append(i)
            return {"index": i, "passed": i != 3}
        commands = checks.BATCH + [["cli"]]
        result = checks.execute(commands, execute)
        self.assertLess(finished.index(1), finished.index(3))
        self.assertLess(finished.index(4), finished.index(5))
        self.assertEqual([r["index"] for r in result], list(range(1, 7)))
        self.assertFalse(result[2]["passed"])
        self.assertFalse(checks.supported("another/repo", commands))
        self.assertFalse(checks.supported("raptoravis/dokiworlds", list(reversed(commands))))

    @patch("check_runtime._environment", return_value="same")
    def test_different_tree_reuses_install_but_never_acceptance(self, env):
        calls, run, rotate, io = self.verify_fixture()
        run()
        rotate()
        meta = io.issues[vf.ISSUE_ID]["metadata"]
        for key in ("mtw_native_claim", "mtw_candidate", "mtw_reviewed", "mtw_review_input"):
            meta[key] = meta[key].replace(vf.SHA_TREE, "6" * 40)
        io.git_state["tree"] = "6" * 40
        result = run()
        self.assertTrue(result["ok"])
        self.assertFalse(result["resumed"])
        self.assertEqual(len(calls), 11)
        self.assertEqual(result["results"][1]["reused"], "npm")

    @patch("check_runtime._environment", return_value="same")
    def test_expired_cache_reruns_all_commands(self, env):
        calls, run, rotate, io = self.verify_fixture()
        run()
        rotate()
        with patch("check_runtime.time.time", return_value=4102444800):
            self.assertFalse(run()["resumed"])
        self.assertEqual(len(calls), 12)

    def verify_fixture(self):
        work = self.root / "work"
        work.mkdir()
        home = self.root / "trusted"
        home.mkdir()
        commands = checks.BATCH + [["python", "task.py"]]
        spec = home / "checks.json"
        spec.write_text(json.dumps(dict(executor="host", commands=commands)), encoding="utf8")
        io = vf.FakeVerifyIO(work)
        fx = vf.NativeVerifyTests()
        ticket = "500.n5.verify." + vf.VER_ID
        fx._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
        verifier = fx._make_verifier(io)
        verifier.repo = "raptoravis/dokiworlds"
        verifier.runtime_home = home
        meta = io.issues[vf.ISSUE_ID]["metadata"]
        for folder in ("frontend/node_modules", "backend/.venv"):
            (work / folder).mkdir(parents=True)
            (work / folder / "file").write_text("first")
        calls = []
        def run_cmd(cwd, cmd, log, **kwargs):
            calls.append(cmd)
            Path(log).write_text("OK")
            return 0, 1, "passed"
        io.run_cmd = run_cmd
        def run():
            meta["mtw_native_preflight"] = json.dumps(dict(
                ticket=meta["mtw_ticket"], status="ready", agent=vf.VER_ID))
            return verifier.run_checks(checks_file=spec, evidence_dir=self.root / "evidence")
        def rotate():
            old = meta["mtw_ticket"]
            new = "501.n6.verify." + vf.VER_ID
            claim = json.loads(meta["mtw_native_claim"])
            claim.update(ticket=new, resume_from=old)
            meta.update(mtw_ticket=new, mtw_native_claim=json.dumps(claim),
                        mtw_consumed=old, mtw_quota_ticket=old)
        return calls, run, rotate, io

    @patch("check_runtime._environment", return_value="same")
    def test_reuse_requires_verified_quota_and_unchanged_dependencies(self, env):
        calls, run, rotate, io = self.verify_fixture()
        self.assertTrue(run()["ok"])
        self.assertEqual(len(calls), 6)
        self.assertFalse(run()["resumed"])
        self.assertEqual(len(calls), 11)
        rotate()
        self.assertTrue(run()["resumed"])
        self.assertEqual(len(calls), 11)
        (Path(io.worktree) / "frontend/node_modules/file").write_text("other")
        self.assertFalse(run()["resumed"])
        self.assertEqual(len(calls), 17)

    @patch("check_runtime._environment", return_value="same")
    def test_damaged_logs_and_changed_environment_force_fresh_checks(self, env):
        calls, run, rotate, io = self.verify_fixture()
        run()
        rotate()
        (self.root / "evidence/03-check.log").write_text("damaged")
        self.assertFalse(run()["resumed"])
        self.assertEqual(len(calls), 11)
        env.return_value = "different"
        self.assertFalse(run()["resumed"])
        self.assertEqual(len(calls), 17)

    @patch("check_runtime._environment", return_value="same")
    def test_failed_check_cannot_populate_cache(self, env):
        calls, run, rotate, io = self.verify_fixture()
        original = io.run_cmd
        def fail(cwd, cmd, log, **kwargs):
            rc, elapsed, _ = original(cwd, cmd, log, **kwargs)
            return int(cmd == checks.BATCH[2]), elapsed, "failed"
        io.run_cmd = fail
        self.assertFalse(run()["ok"])
        rotate()
        io.run_cmd = original
        result = run()
        self.assertTrue(result["ok"])
        self.assertFalse(result["resumed"])

    def test_scoped_command_order_runs_lanes_in_parallel_and_preserves_indices(self):
        barrier = threading.Barrier(2, timeout=5)
        finished = []
        cli = ["npm.cmd", "--prefix", "packages/doki-cli", "test"]
        sdk = ["npm.cmd", "--prefix", "packages/dokiworlds-app-sdk", "test"]
        # Mirrors dokiworlds checks.json: frontend commands first, serial tools middle, scoped backend last.
        commands = [
            checks.BATCH[1],  # 1: npm ci
            checks.BATCH[3],  # 2: typecheck
            checks.BATCH[4],  # 3: build
            cli,              # 4: serial barrier
            sdk,              # 5: serial barrier
            checks.BATCH[0],  # 6: uv sync (scoped)
            checks.BATCH[2],  # 7: check_release_safety (scoped)
        ]
        self.assertTrue(checks.supported("raptoravis/dokiworlds", commands))
        self.assertFalse(checks.supported("raptoravis/dokiworlds", commands + [checks.BATCH[0]]))
        def execute(i, cmd):
            if i in (1, 6):
                barrier.wait()
            if i in (4, 5):
                self.assertCountEqual(finished[:5], [1, 2, 3, 6, 7])
            finished.append(i)
            return {"index": i, "command": cmd, "passed": True}
        result = checks.execute(commands, execute)
        self.assertEqual([r["index"] for r in result], [1, 2, 3, 4, 5, 6, 7])
        self.assertLess(finished.index(1), finished.index(2))
        self.assertLess(finished.index(2), finished.index(3))
        self.assertLess(finished.index(6), finished.index(7))

    @patch("check_runtime._environment", return_value="same")
    def test_stage2_reuses_verified_merged_target_across_reverify_and_npm_across_targets(self, env):
        work = self.root / "work"
        work.mkdir()
        home = self.root / "trusted"
        home.mkdir()
        cli = ["npm.cmd", "--prefix", "packages/doki-cli", "test"]
        spec_data = dict(
            executor="host",
            commands=[checks.BATCH[1], checks.BATCH[3], checks.BATCH[4], cli],
            scoped_commands=[dict(paths=["backend/"], commands=[checks.BATCH[0], checks.BATCH[2]])],
        )
        spec = home / "checks.json"
        spec.write_text(json.dumps(spec_data), encoding="utf8")
        io = vf.FakeVerifyIO(work)
        fx = vf.NativeVerifyTests()
        merged, tip1, tip2 = vf.SHA_MERGED, vf.SHA_TIP, vf.SHA_TIP2
        tip2_tree = "9" * 40
        ticket1 = "810.n1.verify." + vf.VER_ID
        claim, meta = fx._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket1)
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-1"))
        io.runs[vf.ISSUE_ID].append(dict(id="run-1", status="running", agent_id=vf.VER_ID))
        verifier = fx._make_verifier(io)
        verifier.repo = "raptoravis/dokiworlds"
        verifier.runtime_home = home
        for folder in ("frontend/node_modules", "backend/.venv"):
            (work / folder).mkdir(parents=True)
            (work / folder / "file").write_text("v1")
        calls = []
        def run_cmd(cwd, cmd, log, **kwargs):
            calls.append(cmd)
            Path(log).write_text("OK")
            return 0, 1, "passed"
        io.run_cmd = run_cmd
        io.gh_state["pr_view"]["910"] = dict(
            state="MERGED", baseRefName=vf.BRANCH, headRefOid=vf.SHA_COMMIT,
            mergeCommit=dict(oid=merged), isCrossRepository=False,
        )
        io.git_state.update(fetch_head=tip1, branch="")
        io.git_state["diff_names"][merged + ".." + tip1] = ["src/a.py"]

        # Round 1: Target 1 runs all 6 commands in parallel; Target 2 reuses npm ci (5 commands)
        self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip1])
        io.git_state.update(head=merged, tree=vf.SHA_MERGED_TREE, head_tree=vf.SHA_MERGED_TREE)
        r1_t1 = verifier.run_checks(checks_file=spec, evidence_dir=self.root / "ev1")
        self.assertTrue(r1_t1["ok"])
        self.assertTrue(r1_t1["parallel"])
        self.assertFalse(r1_t1["resumed"])
        self.assertEqual(len(calls), 6)

        io.git_state.update(head=tip1, tree=vf.SHA_TREE, head_tree=vf.SHA_TREE)
        r1_t2 = verifier.run_checks(checks_file=spec, evidence_dir=self.root / "ev1")
        self.assertTrue(r1_t2["ok"])
        self.assertTrue(r1_t2["parallel"])
        self.assertFalse(r1_t2["resumed"])
        self.assertEqual(r1_t2["results"][0]["reused"], "npm")
        self.assertEqual(len(calls), 11)

        # Drift during round 1 finalize triggers reverify
        io.git_state["fetch_head"] = tip2
        io.git_state["ancestors"].update({(merged, tip2), (tip1, tip2)})
        io.git_state["diff_names"][tip1 + ".." + tip2] = ["src/b.py"]
        io.git_state["diff_names"][merged + ".." + tip2] = ["src/a.py", "src/b.py"]
        self.assertEqual(verifier.finalize(tested_shas=merged + "," + tip1)["outcome"], "reverify")

        # Round 2 (new ticket after reverify): Target 1 is reused in 0 commands; Target 2 runs fresh with npm reuse
        ticket2 = "811.n2.verify." + vf.VER_ID
        claim2 = dict(claim, ticket=ticket2, run_id="run-2")
        meta.update(mtw_ticket=ticket2, mtw_native_claim=json.dumps(claim2))
        meta.pop("mtw_result", None)
        io.runs[vf.ISSUE_ID] = [dict(id="run-2", status="running", agent_id=vf.VER_ID)]
        self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip2])

        io.git_state.update(head=merged, tree=vf.SHA_MERGED_TREE, head_tree=vf.SHA_MERGED_TREE)
        r2_t1 = verifier.run_checks(checks_file=spec, evidence_dir=self.root / "ev2")
        self.assertTrue(r2_t1["ok"])
        self.assertTrue(r2_t1["resumed"])
        self.assertEqual(len(calls), 11)
        self.assertTrue(all(row["reused"] == "stage2_merged_reuse" for row in r2_t1["results"]))

        # An explicit second run of Target 1 inside the same ticket must run freshly (never reuse same ticket)
        r2_t1_again = verifier.run_checks(checks_file=spec, evidence_dir=self.root / "ev2-again")
        self.assertTrue(r2_t1_again["ok"])
        self.assertFalse(r2_t1_again["resumed"])
        self.assertEqual(len(calls), 16)  # 5 commands (npm ci reused)

        # Target 2 runs freshly (never full-reused) and finalize succeeds
        io.git_state.update(head=tip2, tree=tip2_tree, head_tree=tip2_tree)
        r2_t2 = verifier.run_checks(checks_file=spec, evidence_dir=self.root / "ev2")
        self.assertTrue(r2_t2["ok"])
        self.assertFalse(r2_t2["resumed"])
        self.assertEqual(r2_t2["results"][0]["reused"], "npm")
        self.assertEqual(len(calls), 21)
        self.assertEqual(verifier.finalize(tested_shas=merged + "," + tip2)["outcome"], "passed")

        # Cache directory stays valid under runtime_bundle.validate_cache_entry
        bundle.validate_cache_entry(home / "verify-cache")

        # Damaged log file forces fresh run on next reverify ticket
        ticket3 = "812.n3.verify." + vf.VER_ID
        claim3 = dict(claim, ticket=ticket3, run_id="run-3")
        meta.update(mtw_ticket=ticket3, mtw_native_claim=json.dumps(claim3))
        meta.pop("mtw_result", None)
        io.runs[vf.ISSUE_ID] = [dict(id="run-3", status="running", agent_id=vf.VER_ID)]
        self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip2])
        Path(r2_t1_again["results"][0]["log_file"]).write_text("tampered")
        io.git_state.update(head=merged, tree=vf.SHA_MERGED_TREE, head_tree=vf.SHA_MERGED_TREE)
        r3_t1 = verifier.run_checks(checks_file=spec, evidence_dir=self.root / "ev3")
        self.assertTrue(r3_t1["ok"])
        self.assertFalse(r3_t1["resumed"])
        self.assertEqual(len(calls), 26)

    def test_wake_uses_trigger_phase_cadence_and_worker_done_accepts_verify(self):
        cfg, io, item = df.NativeDispatchTests()._finished_dev()
        item["workspace_id"] = cfg["workspace"]
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        claim["dispatch_wake"] = dict(control=cfg["control_issue"], rule="ap-dev", agent=cfg["dispatcher_agent"])
        item["metadata"]["mtw_native_claim"] = json.dumps(claim)
        row = io.ap_runs["ap-dev"][0]
        row["triggered_at"] = row["created_at"]
        base_now = io.now().replace(hour=6, minute=14, second=50)
        triggers = [dict(
            kind="schedule",
            enabled=True,
            cron_expression="*/5 * * * *",
            last_fired_at=base_now.replace(minute=13, second=33).isoformat().replace("+00:00", "Z"),
            next_run_at=base_now.replace(minute=15, second=0).isoformat().replace("+00:00", "Z"),
        )]
        calls = []

        def cli(*args):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                            owner_id="owner", permission_mode="private")
            if args[:2] == ("autopilot", "get"):
                return {"autopilot": dict(io.autopilots[args[2]]), "triggers": list(triggers)}
            if args[:2] == ("autopilot", "trigger"):
                calls.append(args[-1])
                return {}
            return io.cli(*args)

        # At 06:14:50 nominal next_run_at is 10s away, but real cadence fired at 06:13:33 -> next is ~06:18:33 (223s away).
        self.assertEqual(dispatch.wake_dispatch(cli, item, claim, base_now), "requested")
        self.assertEqual(calls, ["ap-dev"])

        # At 06:18:15 real next fire (06:18:33) is 18s away (<= SCHEDULE_DUE_SECONDS=25s) -> genuinely schedule_due.
        near_real = base_now.replace(minute=18, second=15)
        self.assertEqual(dispatch.wake_dispatch(cli, item, claim, near_real), "schedule_due")
        self.assertEqual(calls, ["ap-dev"])

        # worker_done also allows verify role so Verify can wake Dispatch after posting a final comment.
        v_ticket = "500.n5.verify.agent-verify"
        v_claim = dict(claim, role="verify", agent="agent-verify", stage="mtw:verify:stage-1", ticket=v_ticket, run_id="run-v1")
        item["assignee_id"] = "agent-verify"
        item["metadata"]["mtw_ticket"] = v_ticket
        item["metadata"]["mtw_result"] = v_ticket + ":tested"
        item["metadata"]["mtw_native_claim"] = json.dumps(v_claim)
        io.runs["feature"] = [dict(id="run-v1", status="running", agent_id="agent-verify")]
        res = dispatch.worker_done(cli, "feature", v_ticket, now=base_now)
        self.assertEqual(res, {"files": 0, "wake": "requested"})
        self.assertEqual(calls, ["ap-dev", "ap-dev"])

    def test_ephemeral_starship_env_preserves_cache_and_dev_shares_npm_only_with_verify(self):
        work = self.root / "shared-wt"
        work.mkdir()
        home = self.root / "shared-home"
        home.mkdir()
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir()
        stub_tools = {}
        for tool_name in ("node", "npm", "uv", "pwsh", "python"):
            tool_file = fake_bin / tool_name
            tool_file.write_text(f"stub-{tool_name}\n", encoding="utf8")
            stub_tools[tool_name] = str(tool_file)
        for folder in ("frontend/node_modules", "backend/.venv"):
            (work / folder).mkdir(parents=True)
            (work / folder / "file").write_text("pkg-v1")
        (work / "frontend/package.json").write_text(json.dumps({"name": "fe", "scripts": {"build": "next build"}}))
        (work / "frontend/package-lock.json").write_text(json.dumps({"packages": {}}))
        (work / "packages/dokiworlds-ext-sdk").mkdir(parents=True)
        (work / "packages/dokiworlds-ext-sdk/package.json").write_text(json.dumps({"name": "ext-sdk"}))
        self.addCleanup(checks.clear_caches)

        with patch.object(checks, "_which_cached", side_effect=stub_tools.get):
            with patch.dict(os.environ, {"STARSHIP_SESSION_KEY": "sess-1", "AGY_TEST_VAR": "a", "TERM": "xterm-256color"}):
                env1 = checks._environment(work, require_npm=True)
            with patch.dict(os.environ, {"STARSHIP_SESSION_KEY": "sess-2", "AGY_TEST_VAR": "b", "TERM": "dumb"}):
                env2 = checks._environment(work, require_npm=True)
            self.assertEqual(env1, env2)

            dev_cache = checks.CheckCache(
                home, work, ["dev-scope1", "issue-1", "rel-1"], checks.BATCH, "t-dev", None, mode="dev",
            )
            self.assertTrue(dev_cache.ready)
            dev_cache.remember_npm()
            dev_cache.record_dev_full("a" * 40, "spec-1")
            self.assertTrue(dev_cache.has_dev_full("a" * 40, "spec-1"))

            # Verify in the same worktree reuses Dev's verified npm.json, but NEVER Dev's checks.json.
            verify_cache = checks.CheckCache(
                home, work, ["scope1", "issue-1", "rel-1", "b", "h", "t", "in", "spec"],
                checks.BATCH, "t-ver", "t-dev", mode="stage1",
            )
            self.assertTrue(verify_cache.ready)
            self.assertTrue(verify_cache.npm_ready())
            self.assertIsNone(verify_cache.restore())
            bundle.validate_cache_entry(home / "verify-cache")

    @patch("check_runtime._environment", return_value="same")
    def test_stage1_cache_without_npm_lane_still_resumes_after_quota(self, env):
        work = self.root / "be-wt"
        work.mkdir()
        home = self.root / "be-home"
        home.mkdir()
        (work / "backend/.venv").mkdir(parents=True)
        (work / "backend/.venv/file").write_text("v1")
        be_cmds = list(checks.BACKEND_LANE)
        log1 = self.root / "l1.log"
        log2 = self.root / "l2.log"
        log1.write_text("ok1")
        log2.write_text("ok2")
        c1 = checks.CheckCache(home, work, ["s", "i", "r", "b", "h", "t", "in", "sp"], be_cmds, "t1", None, mode="stage1")
        self.assertTrue(c1.ready)
        self.assertIsNone(c1.npm_key)
        c1.record([
            dict(index=1, command=be_cmds[0], passed=True, exit_code=0, log_file=str(log1)),
            dict(index=2, command=be_cmds[1], passed=True, exit_code=0, log_file=str(log2)),
        ])
        c2 = checks.CheckCache(home, work, ["s", "i", "r", "b", "h", "t", "in", "sp"], be_cmds, "t2", "t1", mode="stage1")
        restored = c2.restore()
        self.assertIsNotNone(restored)
        self.assertEqual([r["reused"] for r in restored], ["quota_resume", "quota_resume"])
        bundle.validate_cache_entry(home / "verify-cache")
