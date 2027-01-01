"""New catalog paths require an executable, versioned capability and complete evidence."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import qa_samples
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa as runner
import project_rsi_cases as cases
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions, nd


PATHS = (
    ("v3-post-action-npc-reaction-english-opening", "guest-action-save", "guest-action-save"),
    ("v3-objective-route-recap", "chapter-travel-scope", "chapter-travel"),
    ("guest-trial-save-transfer", "legacy-sqlite-migration", "legacy-sqlite-migration"),
    ("doki-cli-sdk-authoring", "loopback-asset-origin", "loopback-assets"),
)


class FixedRunners(unittest.TestCase):
    def test_old_worker_cannot_claim_new_path_and_new_worker_gets_exact_runner(self):
        for fid, pid, case in PATHS:
            for version in (0, 1, 2):
                with self.subTest(path=pid, capability=version):
                    io = catalog([path(pid)], fid=fid)
                    if version:
                        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER
                    if version == 2:
                        io.agents[0]["instructions"] += "\n" + qa_paths.FIXED_MARKER
                    result = dispatch(io)
                    self.assertEqual(result["dispatched"], int(version == 2), result)
                    if version == 2:
                        item, = sessions(io)
                        self.assertEqual(json.loads(item["metadata"]["mtw_native_claim"])["isolated_case"], case)
                        if case != "loopback-assets":
                            self.assertIn("纯后端路径无页面", item["description"])
                            self.assertNotIn("页面与接口无未捕获", item["description"])
                    else:
                        self.assertEqual(result["qa_gaps"][fid + "/" + pid], ["isolated_qa:" + case])

    def test_fixed_case_does_not_grant_another_path_or_explicit_live_requirement(self):
        for fid, pid, case in PATHS:
            self.assertEqual(qa_paths.isolated_case(fid, path(pid), []), case)
            for extra in ("ops_write", "admin", "paid", "free_story", "login_flow"):
                self.assertIsNone(qa_paths.isolated_case(fid, path(pid), [extra]))
            self.assertIsNone(qa_paths.isolated_case(fid, path("other"), []))

    def test_repair_reservation_defers_retry_without_reissuing_a_ticket(self):
        io = catalog([path()])
        dispatch(io)
        item, = sessions(io)
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        claim = json.loads(meta["mtw_native_claim"])
        item.update(status="todo", assignee_id=None)
        io.runs[item["id"]][0]["status"] = "completed"
        meta.update(mtw_result=ticket + ":wait_fixture", mtw_consumed=ticket,
                    mtw_qa_retry=json.dumps(dict(ticket=ticket, count=1, reason="wait_fixture", retry_at=1)))
        now = int(io.now().timestamp())
        record = dict(scope=io.scope, case="a" * 32, ticket=ticket, run=claim["run_id"], since=now, until=now + 1200)
        meta[qa_paths.REPAIR_KEY] = json.dumps(record)
        dispatcher = nd.NativeDispatcher(io.config, mode="qa", io=io)
        result = dispatcher.run()
        self.assertEqual(result["dispatched"], 0, result)
        self.assertEqual(meta["mtw_ticket"], ticket)
        for change in (dict(until=now), dict(until=now + 1201), dict(since=now + 1),
                       dict(scope="other"), dict(ticket="stale"), dict(run="other")):
            meta[qa_paths.REPAIR_KEY] = json.dumps(dict(record, **change))
            self.assertFalse(dispatcher._qa_repair_pending(item))
        meta[qa_paths.REPAIR_KEY] = '[]'
        self.assertFalse(dispatcher._qa_repair_pending(item))

    @qa_samples.with_samples
    def test_incomplete_backend_evidence_is_rejected(self):
        for case in ("chapter-travel", "legacy-sqlite-migration", "loopback-assets", "guest-action-save"):
            with tempfile.TemporaryDirectory() as directory:
                backend = Path(directory) / "src/backend"
                (backend / "tests").mkdir(parents=True)
                name = runner.FIXED_CASES[case][0]
                (backend.parent / (case + ".xml")).write_text(
                    '<testsuite><testcase name="' + name + '"/></testsuite>', encoding="utf8")
                with patch.object(runner, "run", return_value=subprocess.CompletedProcess([], 0)), \
                        self.assertRaisesRegex(ValueError, "incomplete"):
                    if case == "loopback-assets":
                        (backend.parent / (case + ".xml")).write_text(
                            '<testsuite><testcase name="other"/></testsuite>', encoding="utf8")
                    runner.run_backend(case, backend, Path(sys.executable), {})

    def test_fixed_controller_reserves_and_releases_only_its_own_issue_hold(self):
        io = catalog([path()])
        dispatch(io)
        item, = sessions(io)
        item["workspace_id"] = io.config["workspace"]
        case = dict(issue=item["id"], at=int(io.now().timestamp()), fingerprint=cases.fingerprint(item), status="running")
        key = "a" * 32
        cases.reserve_qa_repair(io.config, io.cli, key, case, item)
        self.assertTrue(qa_paths.repair_pending(item, io.scope, int(io.now().timestamp())))
        self.assertEqual(cases.fingerprint(item), case["fingerprint"])
        data = dict(cases={key: case})
        cases.release_qa_repairs(io.config, io.cli, data, lambda: None)
        self.assertIn(qa_paths.REPAIR_KEY, item["metadata"])
        case["status"] = "diagnosed"
        cases.release_qa_repairs(io.config, io.cli, data, lambda: None)
        self.assertNotIn(qa_paths.REPAIR_KEY, item["metadata"])
        self.assertTrue(case["repair_released"])

    def test_runner_registration_can_be_repaired_but_guard_remains_protected(self):
        self.assertTrue({"scripts/qa_paths.py", "scripts/isolated_qa.py"} <= cases.EDITABLE)
        self.assertNotIn("scripts/isolated_guard.py", cases.EDITABLE)
        self.assertNotIn("scripts/project_rsi_cases.py", cases.EDITABLE)

    def test_loopback_guard_still_denies_external_network_credentials_and_children(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as directory:
            code = '''
import sys,socket,subprocess
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from isolated_guard import install
root=Path(sys.argv[2]);install(root,loopback=True)
with socket.socket() as server:
 server.bind(('127.0.0.1',0));server.listen(1)
for action in (lambda: socket.getaddrinfo('example.invalid',443),
               lambda: socket.create_connection(('192.0.2.1',443)),
               lambda: subprocess.Popen([sys.executable,'-c','pass']),
               lambda: (root/'.env').read_text()):
 try: action()
 except PermissionError: pass
 else: raise AssertionError('sandbox escape')
print('ok')
'''
            result = subprocess.run([sys.executable, "-I", "-c", code, str(scripts), directory],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
