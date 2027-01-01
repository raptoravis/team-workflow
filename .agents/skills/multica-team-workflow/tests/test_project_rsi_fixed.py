"""End-to-end offline checks for fixed QA recovery of historical handoffs."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi_fixed as fixed
import qa_paths
import test_project_rsi
from test_qa_paths import catalog, dispatch, path, sessions
from native_contract import control_description, scope_digest


RECOVERABLE = {(fid, path, qa_paths.LEGACY_DISPATCH["recovery"][runner]): runner
               for runner, (fid, path) in fixed.isolated_qa.SCOPE.items()
               if runner in qa_paths.LEGACY_DISPATCH["recovery"]}


class FixedRecovery(unittest.TestCase):
    def test_new_runner_shortens_only_the_old_wait_and_respects_late_reservations(self):
        import native_dispatch as nd
        io = catalog([path("chapter-travel-scope")], fid="v3-objective-route-recap")
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        dispatch(io)
        item, = sessions(io)
        meta = item["metadata"]
        old = meta["mtw_ticket"]
        claim = json.loads(meta["mtw_native_claim"])
        claim.pop("isolated_case")
        meta["mtw_native_claim"] = json.dumps(claim)
        meta["mtw_result"] = old + ":wait_fixture"
        io.runs[item["id"]][0]["status"] = "completed"
        item.update(status="todo", assignee_id=None)
        stamp = int(io.now().timestamp())
        meta.update(mtw_consumed=old, mtw_qa_retry=json.dumps(dict(
            ticket=old, count=1, reason="wait_fixture", retry_at=stamp + 1800)))
        original = nd.NativeDispatcher._claim_and_assign
        def reserve(dispatcher, *args, **kwargs):
            meta[qa_paths.REPAIR_KEY] = json.dumps(dict(scope=io.scope, case="a"*32, ticket=old,
                run=claim["run_id"], since=stamp, until=stamp + 1200))
            return original(dispatcher, *args, **kwargs)
        with patch.object(nd.NativeDispatcher, "_claim_and_assign", reserve):
            dispatch(io)
        self.assertIn(qa_paths.REPAIR_KEY, meta)
        self.assertEqual(meta["mtw_ticket"], old)
        meta.pop(qa_paths.REPAIR_KEY)
        dispatch(io)
        self.assertNotEqual(meta["mtw_ticket"], old)
        self.assertEqual(json.loads(meta["mtw_native_claim"])["isolated_case"], "chapter-travel")

    def setup_issue(self, case):
        fx = test_project_rsi.ProjectRSI()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.state.update(repository=qa_paths.DOKI[0], repo_dir=str(fx.home))
        scope = scope_digest(fx.state)
        fx.control["description"] = control_description(scope)
        fx.control["metadata"]["mtw_native_scope"] = scope
        fid, pid, profile = next(key for key, value in RECOVERABLE.items() if value == case)
        marker = qa_paths.marker(dict(id=pid, profile=profile, requires=[]))
        fx.issue["description"] = f"MTW_QA_SESSION {scope} session\n{marker}\n- 功能 ID：`{fid}`\nqa_mode=unified_intake"
        fx.issue["metadata"] = dict(mtw_native_scope=scope, mtw_ticket=fx.ticket, mtw_consumed=fx.ticket,
                                    mtw_native_claim=json.dumps(dict(role="qa", agent="qa", ticket=fx.ticket,
                                                                     control_issue="ctrl", run_id="run")))
        m = fx.issue["metadata"]
        if case in {"chapter-travel", "guest-action-save"}:
            m["mtw_result"] = fx.ticket + ":wait_fixture"
        else:
            m.update(mtw_result=fx.ticket + ":human", mtw_qa_action=fx.ticket + ":access")
        fx.run.update(status="completed", started_at=fx.at(-43), failure_reason=None)
        scripts = fixed.isolated_qa.HERE

        def release(files):
            root = fx.home / "releases" / fixed._version(files)
            (root / "scripts").mkdir(parents=True)
            for rel, body in files.items():
                (root / rel).write_bytes(body)
            return root

        old = release({"scripts/qa_paths.py": b"# legacy"})
        root = release({"scripts/" + name: (scripts / name).read_bytes() for name in (
            "isolated_qa.py", "project_policy.py", "qa_project.py", "qa_setup.py", "isolated_guard.py", "isolated_loopback.py",
            "qa_sources.py", "qa_matrix.py", "isolated_web.py", "qa_paths.py")})
        (fx.home / "project-rsi-binding.json").write_text(json.dumps(dict(release=root.name, scope=scope)))
        fx.agent["instructions"] = "\n".join([qa_paths.ISOLATED_MARKER, qa_paths.FIXED_MARKER,
                                               str(root / "scripts/worker.py")])
        original = fx.api
        fx.old_path = str(old / "scripts/worker.py").replace("/", "\\").replace("\\", "\\\\")

        def api(*args):
            if args[:2] == ("issue", "run-messages"):
                return [dict(type="tool_use", input=fx.old_path)]
            if args == ("agent", "get", "dispatch"):
                return dict(fx.agent, id="dispatch")
            return original(*args)
        fx.api = api
        return fx

    def setUp(self):
        self.version = dict(mode="local", deployed_sha="a"*40)
        self.versions = self.enterContext(patch.object(fixed.isolated_qa, "versions", return_value=self.version))
        self.execute = self.enterContext(patch.object(fixed.isolated_qa, "execute", side_effect=self.suite))

    def suite(self, repo, cases, *, expected_sha):
        case, = cases
        names = fixed.isolated_qa.FIXED_CASES[case]
        row = dict(passed=True, pytest=len(names), cases=names, network="denied", subprocess="denied",
                   sqlite="sandbox_only", integration=dict(passed=True, downloaded=1, revoked=True,
                                                          fallbacks=3, recovered=True, origin_refusal=True,
                                                          console_errors=[]))
        return dict(passed=True, version=self.version, environment="isolated", cases={case: row})

    def test_verified_fixed_cases_return_to_queue_once_with_original_evidence(self):
        for case in RECOVERABLE.values():
            with self.subTest(case=case):
                fx = self.setup_issue(case)
                self.execute.reset_mock()
                fx.scan(False)
                self.assertFalse(fx.writes)
                self.execute.assert_not_called()
                result = fx.scan()
                self.assertEqual(result["fixed_qa"]["status"], "requeued", result)
                self.assertEqual(result["fixed_qa"]["case"], case)
                self.assertEqual([x[1] for x in fx.writes], ["status", "assign", "label"])
                self.assertEqual(fx.issue["metadata"]["mtw_consumed"], fx.ticket)
                if case not in {"chapter-travel", "guest-action-save"}:
                    self.assertEqual(fx.issue["metadata"]["mtw_qa_action"], fx.ticket + ":access")
                self.assertFalse(fx.scan()["actions"])
                self.execute.assert_called_once()

    def test_protected_decisions_and_wrong_runner_never_execute(self):
        fx = self.setup_issue("loopback-assets")
        m = fx.issue["metadata"]
        claim = json.loads(m["mtw_native_claim"])
        for change in (dict(mtw_human_action="access"), dict(mtw_qa_action=fx.ticket + ":billing"),
                       dict(mtw_pr="3"), dict(mtw_consumed="old"),
                       dict(mtw_native_claim=json.dumps(dict(claim, isolated_case="loopback-assets")))):
            with self.subTest(change=change), patch.dict(m, change):
                self.assertFalse(fx.scan()["actions"])
        with patch.dict(fx.run, status="running"):
            self.assertFalse(fx.scan()["actions"])
        with patch.dict(fx.issue, description=fx.issue["description"].replace('"requires":[]', '"requires":["admin"]')):
            self.assertFalse(fx.scan()["actions"])
        with patch.dict(fx.control["metadata"], mtw_native_operator_hold="manual"):
            self.assertFalse(fx.scan()["actions"])
        fx.old_path = "/unrelated/worker.py"
        self.assertFalse(fx.scan()["actions"])
        self.execute.assert_not_called()
        self.assertFalse(fx.writes)

    def test_incomplete_proof_drift_or_midflight_change_preserves_handoff(self):
        for failure in ("revocation", "missing_test", "target", "decision", "active_run"):
            with self.subTest(failure=failure):
                fx = self.setup_issue("loopback-assets")
                def change(*args, **kwargs):
                    result = self.suite(*args, **kwargs)
                    row = result["cases"]["loopback-assets"]
                    if failure == "revocation":
                        row["integration"]["revoked"] = False
                    if failure == "missing_test":
                        row["cases"] = []
                    if failure == "target":
                        self.versions.return_value = dict(self.version, deployed_sha="b"*40)
                    if failure == "decision":
                        fx.issue["metadata"]["mtw_human_action"] = "decision"
                    if failure == "active_run":
                        fx.run["status"] = "running"
                    return result
                self.versions.return_value = self.version
                self.execute.side_effect = change
                self.assertEqual(fx.scan()["fixed_qa"]["status"], "unverified")
                self.assertFalse(fx.writes)
                self.assertNotIn("fixed_qa", fx.scan())
