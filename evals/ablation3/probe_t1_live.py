"""SENSITIVITY ONLY (not pre-registered, never used for pruning): T1 probes with a live direct Run (legacy=False).

Hidden behaviour probes for T1 (schedule auto-pause intake waits). Copied into a lab's tests/ only at grading time.

Every test is one all-or-nothing rubric item (P1..P6). The fixture is the pristine test_external_intake fixture.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import deferred_intake as deferred  # noqa: E402
from native_contract import BOT_PAUSE_PREFIX, WORK_WINDOW_HOLD_VALUE  # noqa: E402
import test_external_intake as external  # noqa: E402


class Probe(unittest.TestCase):
    def setUp(self):
        fx = self.fx = external.ExternalIntakeTest()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.item["revision"] = 2
        fx.run.update(status="running", created_at="2026-12-30T11:20:00Z", completed_at=None)
        self.control = fx.cli.issues["ctrl-1"]
        self.now = datetime(2026, 12, 30, 14, tzinfo=timezone.utc)
        self.next_open = datetime(2026, 12, 31, 1, tzinfo=timezone.utc)
        fx.meta.update(
            mtw_native_work_schedule=json.dumps(dict(version=1, enabled=True, days=["mon", "tue", "wed", "thu", "fri"],
                                                     timezone="Asia/Shanghai", start="09:00", end="19:00")),
            mtw_native_activation="active",
        )
        fx.d._control_meta = dict(fx.meta)
        fx.d.runtime_home = fx.home.resolve()
        fx.d.require_live_trigger = True
        self.attempts = []

        def call(*args, **kw):
            if args[:2] == ("issue", "rerun-task"):
                self.attempts.append(args)
                fx.cli.runs[fx.iid].append(dict(fx.run, id="second", status="running", completed_at=None,
                                                created_at=self.next_open.isoformat()))
                return {}
            return fx.api(*args, **kw)

        self.enterContext(patch.object(fx.d.io, "cli", side_effect=call))
        self.clock = self.enterContext(patch.object(fx.d.io, "now", return_value=self.now))

    def queue(self):
        fx = self.fx
        return deferred.remember(fx.home, fx.cfg, fx.item, fx.run, "feature", self.control, self.now,
                                 apply=True, legacy=False)

    def run_pass(self):
        self.fx.d._run_dev_lane([self.fx.item])

    def schedule_pause(self, **extra):
        window = dict(version=1, state="paused", mode="drain", issue_ids=[], origin="schedule", window_mode="schedule",
                      timezone="Asia/Shanghai", paused_by="dispatch",
                      paused_at=(self.now - timedelta(minutes=1)).isoformat(), paused_autopilot_ids=["ap"])
        window.update(extra)
        self.fx.meta.update(mtw_native_operator_hold=WORK_WINDOW_HOLD_VALUE, mtw_native_activation="paused",
                            mtw_native_work_window=json.dumps(window))
        self.fx.d._control_meta = dict(self.fx.meta)
        return window

    def rejected(self, window_changes=(), meta_changes=()):
        window = self.schedule_pause()
        for change in window_changes:
            with self.subTest(change=change), patch.dict(self.fx.meta, mtw_native_work_window=json.dumps({**window, **change})):
                self.assertFalse(self.queue())
        for change in meta_changes:
            with self.subTest(change=change), patch.dict(self.fx.meta, change):
                self.assertFalse(self.queue())
        self.assertFalse(list(self.fx.home.iterdir()), "a rejected pause must not leave a receipt")

    def test_p1_dispatchers_schedule_pause_permits_receipt(self):
        self.schedule_pause()
        self.assertTrue(self.queue())
        self.assertTrue(deferred.path_for(self.fx.home, self.fx.iid).is_file())

    def test_p2_no_sign_or_resume_until_pause_lifted_then_exactly_once(self):
        fx = self.fx
        self.schedule_pause()
        fx.item.update(creator_type="member", creator_id="user-1")
        self.assertTrue(self.queue())
        self.run_pass()
        self.clock.return_value = self.next_open
        self.run_pass()
        self.assertFalse(self.attempts)
        self.assertEqual(fx.item["metadata"], {})
        self.assertFalse(fx.cli.comments[fx.iid])
        del fx.meta["mtw_native_operator_hold"], fx.meta["mtw_native_work_window"]
        fx.meta["mtw_native_activation"] = "active"
        fx.d._control_meta = dict(fx.meta)
        self.run_pass()
        self.run_pass()
        self.assertEqual(self.attempts, [("issue", "rerun-task", "run-1", "--fresh")])

    def test_p3_manual_or_operator_pause_rejected(self):
        self.rejected(window_changes=(dict(origin="manual"), dict(paused_by="operator"), dict(state="armed"),
                                      dict(mode="pause_now"), dict(window_mode="run_for")))

    def test_p4_unverifiable_pause_rejected(self):
        self.rejected(window_changes=(dict(timezone="UTC"), dict(paused_at=self.next_open.isoformat()),
                                      dict(paused_autopilot_ids=[])))

    def test_p5_other_holds_rejected(self):
        self.rejected(meta_changes=(dict(mtw_native_operator_hold="protection"),
                                    dict(mtw_native_maintenance="updating"),
                                    dict(mtw_native_protection="active"),
                                    dict(mtw_admin_transfer="pending")))

    def test_p6_quota_activation_and_bot_pause_rejected(self):
        self.rejected(meta_changes=(dict(mtw_native_activation="quota_blocked"),
                                    dict(mtw_native_activation="active"),
                                    {BOT_PAUSE_PREFIX + "issue-1": "paused"}))


if __name__ == "__main__":
    unittest.main()
