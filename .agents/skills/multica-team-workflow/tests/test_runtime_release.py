"""Offline integration tests. No real Multica CLI, deployment or application credentials."""

import json
import sys
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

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

    def test_failed_import_cannot_publish_a_partial_release(self):
        src = self.root / "src"
        (src / "scripts").mkdir(parents=True)
        (src / "scripts/native_dispatch.py").write_text("if ", encoding="utf8")
        with self.assertRaises(SyntaxError):
            bundle.runtime_scripts(self.root, apply=True, source=src)
        self.assertFalse(any(p.is_dir() for p in (self.root / "releases").iterdir()))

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
        with patch.object(Path, "cwd", return_value=work), patch(
                "dispatch_runtime.subprocess.check_output", return_value=b"shared\0other\0") as git:
            result = dispatch.worker_done(io.cli, "feature", meta["mtw_ticket"])
            self.assertEqual(result["files"], 2)
            self.assertEqual(json.loads(meta["mtw_candidate_files"])["files"], ["other", "shared"])
            meta["mtw_consumed"] = meta["mtw_ticket"]
            with self.assertRaises(ValueError):
                dispatch.worker_done(io.cli, "feature", meta["mtw_ticket"])
            self.assertEqual(git.call_count, 1)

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
        calls = []
        def cli(*args):
            if args[:2] == ("autopilot", "trigger"):
                calls.append(args)
                return {}
            return io.cli(*args)
        row = io.ap_runs["ap-dev"][0]
        row["triggered_at"] = row["created_at"]
        def wake(instant):
            return dispatch.wake_dispatch(cli, item, claim, instant)
        self.assertEqual(wake(io.now() + timedelta(minutes=4)), "schedule_due")
        row["status"] = "running"
        self.assertEqual(wake(io.now()), "coalesced")
        row["status"] = "completed"
        self.assertEqual(wake(io.now()), "requested")
        io.autopilots["ap-dev"]["status"] = "paused"
        self.assertEqual(wake(io.now()), "rule_changed")
        item["metadata"]["mtw_consumed"] = claim["ticket"]
        self.assertEqual(wake(io.now()), "not_eligible")
        self.assertEqual(len(calls), 1)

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
