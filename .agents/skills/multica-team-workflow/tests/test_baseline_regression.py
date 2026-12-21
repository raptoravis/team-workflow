import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from contextlib import nullcontext

import test_native_verify as fx
import baseline_regression as baseline


class BaselineRegression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.work = root / "work"
        self.work.mkdir()
        self.io = fx.FakeVerifyIO(self.work)
        seed = fx.NativeVerifyTests()
        self.ticket = "500.n5.verify." + fx.VER_ID
        _, self.meta = seed._seed_issue(self.io, stage="mtw:verify:stage-1", ticket=self.ticket)
        self.meta["mtw_native_claim"] = json.dumps(dict(json.loads(self.meta["mtw_native_claim"]), run_id="run"))
        self.io.runs[fx.ISSUE_ID].append(dict(id="run", status="running", agent_id=fx.VER_ID))
        self.worker = seed._make_verifier(self.io)
        self.worker.runtime_home = root
        self.spec = root / "checks.json"
        self.spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
        self.report = root / "report.json"
        self.cases = {"tests/test_old.py::test_case[1]": "AssertionError: 93 != 79"}
        self.data = dict(ticket=self.ticket, base=fx.SHA_BASE, command="pytest tests/test_old.py",
                         environment="sqlite", baseline=self.cases, targets={fx.SHA_TREE: self.cases})
        self.report.write_text(json.dumps(self.data))
        self.assertEqual(self.worker.preflight(auto_report=True)["outcome"], "ready")

    def checks(self):
        return self.worker.run_checks(checks_file=self.spec, evidence_dir=self.spec.parent / "logs")

    def test_required_check_failure_cannot_be_excused(self):
        self.io.cmd_results[("pytest",)] = 1
        self.assertFalse(self.checks()["ok"])
        res = self.worker.finalize(baseline_report=self.report)
        self.assertIn("missing_or_stale_check_receipt", res["reasons"])
        self.assertNotIn("mtw_result", self.meta)

    def test_unknown_and_new_failures_do_not_finalize(self):
        self.assertTrue(self.checks()["ok"])
        for fields, outcome in [
            (dict(base=fx.SHA_TIP), "human"), (dict(ticket="stale"), "human"),
            (dict(targets={}), "human"), (dict(environment=""), "human"),
            (dict(baseline={}), "reject"), (dict(targets={fx.SHA_TREE: {"new": "error"}}), "reject"),
            (dict(baseline=dict.fromkeys(self.cases, "different failure")), "reject"),
        ]:
            self.report.write_text(json.dumps(dict(self.data, **fields)))
            res = self.worker.finalize(baseline_report=self.report)
            self.assertEqual(res["outcome"], outcome)
            self.assertFalse(res["reported"])
            self.assertNotIn("mtw_result", self.meta)

    def test_followup_is_created_once_and_reused_during_drain(self):
        self.assertTrue(self.checks()["ok"])
        tracking = []
        original = self.io.cli
        def cli(*args, **kw):
            if args[:2] == ("issue", "list"):
                return dict(issues=tracking, has_more=False)
            if args[:2] == ("issue", "create"):
                self.assertIn("backlog", args)
                item = dict(id="track", status="backlog", project_id=fx.PROJ, workspace_id=fx.WS,
                            identifier="TRACK-1", description=kw["stdin"])
                self.io.issues["track"] = item
                tracking.append(item)
                return item
            return original(*args, **kw)
        self.io.cli = cli
        with patch.object(baseline, "reserve_intake", return_value=nullcontext("nonce")) as reserve:
            row = baseline.tracking_issue(self.worker, self.worker._load_context(), fx.SHA_BASE, self.cases)
            self.assertEqual(row["id"], "track")
            result = self.worker.finalize(baseline_report=self.report)
            reserve.assert_called_once()
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        self.assertEqual(json.loads(self.meta["mtw_baseline_regression"])["identifier"], "TRACK-1")

    def test_missing_tracking_is_not_silently_accepted(self):
        self.assertTrue(self.checks()["ok"])
        with patch.object(baseline, "tracking_issue", side_effect=ValueError("not confirmed")):
            result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "human")
        self.assertNotIn("mtw_result", self.meta)

    def test_live_followup_reservation_reconciles_with_dispatcher(self):
        import test_native_dispatch as nd_fx
        import native_dispatch as nd

        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        ctrl_meta = io.issues["ctrl-1"]["metadata"]
        nonce = "c" * 32
        key = "mtw_intake." + nonce
        ctrl_meta[key] = "followup:agent-verify"
        io.agent_tasks["agent-verify"] = [dict(id="t-ver", agent_id="agent-verify", status="running")]

        alerts = unittest.mock.Mock()
        alerts.notify.return_value = {"status": "sent"}
        d1 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts)
        report1 = d1.run()
        self.assertEqual(report1["blocked"], [])
        alerts.notify.assert_not_called()
        self.assertEqual(ctrl_meta.get(key), "followup:agent-verify")

        # Verifybot finishes creating the backlog tracking issue, then crashes before deleting mtw_intake.<nonce>.
        io.agent_tasks["agent-verify"] = []
        track = io.add_issue(
            "track-base",
            status="backlog",
            creator_id="agent-verify",
            creator_type="agent",
            title="[基线回归] 修复 BMTX-1 验收发现的既有测试失败",
            description=f"MTW_TEST tests/test_old.py::test_case[1]\nAssertionError\n\nMTW_BASELINE bug-1 {fx.SHA_BASE}\nMTW_FOLLOWUP {nonce}",
        )
        d2 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts)
        report2 = d2.run()
        self.assertEqual(report2["blocked"], [])
        alerts.notify.assert_not_called()
        self.assertNotIn(key, ctrl_meta)
        self.assertIsNone(track["assignee_id"])
        self.assertNotIn("mtw_native_scope", track["metadata"])
