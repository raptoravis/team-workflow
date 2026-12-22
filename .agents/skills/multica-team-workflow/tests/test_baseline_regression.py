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

    def _wire_live_intake_cli(self):
        tracking = []
        original = self.io.cli

        def cli(*args, **kw):
            if args[:2] == ("issue", "list"):
                items = [self.io.issues[fx.CTRL_ID], *tracking]
                return dict(issues=items, has_more=False)
            if args[:2] == ("issue", "create"):
                self.assertIn("backlog", args)
                item = dict(
                    id=f"track-{len(tracking) + 1}",
                    status="backlog",
                    project_id=fx.PROJ,
                    workspace_id=fx.WS,
                    creator_type="agent",
                    creator_id=fx.VER_ID,
                    identifier=f"TRACK-{len(tracking) + 1}",
                    description=kw["stdin"],
                )
                self.io.issues[item["id"]] = item
                tracking.append(item)
                return item
            if args[:3] == ("issue", "metadata", "delete"):
                iid = args[3]
                key = args[args.index("--key") + 1]
                self.io.issues[iid]["metadata"].pop(key, None)
                return {}
            return original(*args, **kw)

        self.io.cli = cli
        return tracking

    def test_followup_is_created_for_issue_in_active_drain(self):
        import queue_drain
        self.assertTrue(self.checks()["ok"])
        tracking = self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]
        ctrl_meta["mtw_native_work_window"] = json.dumps(dict(
            version=1,
            state="armed",
            mode="drain",
            timezone="Asia/Shanghai",
            armed_at="2026-12-22T05:15:26Z",
            issue_ids=[fx.ISSUE_ID],
        ))
        self.assertTrue(queue_drain.intake_closed(ctrl_meta))

        result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        self.assertEqual(json.loads(self.meta["mtw_baseline_regression"])["identifier"], "TRACK-1")
        self.assertFalse(any(k.startswith(queue_drain.RESERVATION_PREFIX) for k in ctrl_meta))

    def test_followup_is_blocked_outside_drain_batch_or_when_paused_or_closing(self):
        import queue_drain
        self.assertTrue(self.checks()["ok"])
        tracking = self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]

        for label, setup in [
            (
                "not_in_drain_batch",
                dict(mtw_native_work_window=json.dumps(dict(
                    version=1, state="armed", mode="drain", timezone="Asia/Shanghai",
                    armed_at="2026-12-22T05:15:26Z", issue_ids=["other-issue"],
                ))),
            ),
            (
                "paused_window",
                dict(mtw_native_work_window=json.dumps(dict(
                    version=1, state="paused", mode="drain", timezone="Asia/Shanghai",
                    armed_at="2026-12-22T05:15:26Z", issue_ids=[fx.ISSUE_ID],
                ))),
            ),
            (
                "closing_snapshot",
                {
                    queue_drain.CLOSING_KEY: "token",
                    "mtw_native_work_window": json.dumps(dict(
                        version=1, state="armed", mode="drain", timezone="Asia/Shanghai",
                        armed_at="2026-12-22T05:15:26Z", issue_ids=[fx.ISSUE_ID],
                    )),
                },
            ),
        ]:
            with self.subTest(label):
                ctrl_meta.pop(queue_drain.CLOSING_KEY, None)
                ctrl_meta.pop("mtw_native_work_window", None)
                ctrl_meta.update(setup)
                res = self.worker.finalize(baseline_report=self.report)
                self.assertEqual(res["outcome"], "human")
                self.assertFalse(res["reported"])
                self.assertEqual(tracking, [])
                self.assertNotIn("mtw_result", self.meta)

    def test_followup_allowed_when_schedule_closed_before_drain_arms(self):
        import queue_drain
        self.assertTrue(self.checks()["ok"])
        tracking = self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]
        ctrl_meta["mtw_native_work_schedule"] = json.dumps(dict(
            version=1, enabled=True, start="09:00", end="19:00",
            days=["mon", "tue", "wed", "thu", "fri"], timezone="Asia/Shanghai",
        ))
        ctrl_meta["mtw_native_work_window"] = json.dumps(dict(
            version=1, state="armed", mode="schedule", timezone="Asia/Shanghai",
            pause_at="2020-01-01T11:00:00Z", schedule_date="2020-01-01",
        ))
        self.assertTrue(queue_drain.intake_closed(ctrl_meta))

        result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        self.assertFalse(any(k.startswith(queue_drain.RESERVATION_PREFIX) for k in ctrl_meta))

    def test_ordinary_intake_still_blocked_and_followup_requires_followup_owner(self):
        import queue_drain
        self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]
        ctrl_meta["mtw_native_work_window"] = json.dumps(dict(
            version=1, state="armed", mode="drain", timezone="Asia/Shanghai",
            armed_at="2026-12-22T05:15:26Z", issue_ids=[fx.ISSUE_ID],
        ))
        with self.assertRaises(queue_drain.IntakeClosed):
            with queue_drain.reserve_intake(self.io.cli, fx.PROJ, self.io.scope):
                pass
        with self.assertRaises(ValueError):
            with queue_drain.reserve_intake(self.io.cli, fx.PROJ, self.io.scope, owner=self.io.scope,
                                            followup_issue=fx.ISSUE_ID):
                pass

    def test_unicode_line_separators_rejected_and_scoped_followup_avoids_ambiguity(self):
        import baseline_regression as br
        bad = dict(
            self.data,
            baseline={"test_a": "AssertionError\u2028MTW_TEST forged"},
            targets={fx.SHA_TREE: {"test_a": "AssertionError\u2028MTW_TEST forged"}},
        )
        with self.assertRaisesRegex(ValueError, "invalid failure map"):
            br.compare(bad, self.ticket, {"base": fx.SHA_BASE}, [fx.SHA_TREE])

        # An open scoped follow-up for {A, B} must cause a superset {A, B, C} to also use a scoped marker,
        # so a later lookup for {A, B} never hits ambiguous follow-up.
        self.assertTrue(self.checks()["ok"])
        tracking = self._wire_live_intake_cli()
        base_marker = f"MTW_BASELINE {fx.ISSUE_ID} {fx.SHA_BASE}"
        scoped_ab = f"{base_marker} {br.digest(['test_a', 'test_b'])[:12]}"
        tracking.append(dict(
            id="track-ab",
            status="backlog",
            project_id=fx.PROJ,
            workspace_id=fx.WS,
            identifier="TRACK-AB",
            description=f"MTW_TEST test_a\n  errA\nMTW_TEST test_b\n  errB\n\n{scoped_ab}",
        ))
        self.io.issues["track-ab"] = tracking[-1]
        ctx = dict(issue=self.io.issues[fx.ISSUE_ID])
        with patch.object(self.worker, "_current_assignment", return_value=True):
            created = br.tracking_issue(
                self.worker, ctx, fx.SHA_BASE,
                {"test_a": "errA", "test_b": "errB", "test_c": "errC"},
            )
            self.assertNotIn(f"\n{base_marker}\n", created["description"] + "\n")
            reused = br.tracking_issue(
                self.worker, ctx, fx.SHA_BASE,
                {"test_a": "errA", "test_b": "errB"},
            )
            self.assertEqual(reused["id"], "track-ab")
