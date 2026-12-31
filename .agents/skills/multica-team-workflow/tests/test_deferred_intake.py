"""Closed-window direct assignments must return to the same Issuebot exactly once."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import deferred_intake as deferred
import external_intake
import general_followup
import test_external_intake as external


class Deferred(unittest.TestCase):
    def setUp(self):
        fx = self.fx = external.ExternalIntakeTest()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.item["revision"] = 2
        fx.run.update(status="completed", created_at="2026-12-30T11:20:00Z", completed_at="2026-12-30T11:21:00Z")
        self.control = fx.cli.issues["ctrl-1"]
        self.now = datetime(2026, 12, 30, 14, tzinfo=timezone.utc)
        self.next_open = datetime(2026, 12, 31, 1, tzinfo=timezone.utc)
        self.scheduled = json.dumps(
            dict(
                version=1,
                enabled=True,
                days=["mon", "tue", "wed", "thu", "fri"],
                timezone="Asia/Shanghai",
                start="09:00",
                end="19:00",
            )
        )
        fx.meta.update(mtw_native_work_schedule=self.scheduled, mtw_native_activation="active")
        fx.d._control_meta = dict(fx.meta)
        fx.d.runtime_home = fx.home.resolve()
        fx.d.require_live_trigger = True
        self.worker = fx.d._worker_info("issue", "issue-1")
        self.attempts = []
        self.start = True
        self.raise_on_start = False

        def call(*args, **kw):
            if args[:2] == ("issue", "rerun-task"):
                self.attempts.append(args)
                if self.start:
                    fx.cli.runs[fx.iid].append(
                        dict(
                            fx.run,
                            id="second",
                            status="running",
                            completed_at=None,
                            created_at=self.next_open.isoformat(),
                        )
                    )
                if self.raise_on_start:
                    raise TimeoutError()
                return {}
            return fx.api(*args, **kw)

        self.enterContext(patch.object(fx.d.io, "cli", side_effect=call))
        self.clock = self.enterContext(patch.object(fx.d.io, "now", return_value=self.now))

    def queue(self, *, apply=True):
        fx = self.fx
        return deferred.remember(
            fx.home, fx.cfg, fx.item, fx.run, "feature", self.control, self.now, apply=apply, legacy=True
        )

    def run_pass(self):
        self.fx.d._run_dev_lane([self.fx.item])

    def schedule_pause(self):
        window = dict(
            version=1,
            state="paused",
            mode="drain",
            issue_ids=[],
            origin="schedule",
            window_mode="schedule",
            timezone="Asia/Shanghai",
            paused_by="dispatch",
            paused_at=(self.now - timedelta(minutes=1)).isoformat(),
            paused_autopilot_ids=["ap"],
        )
        self.fx.meta.update(
            mtw_native_operator_hold=deferred.WORK_WINDOW_HOLD_VALUE,
            mtw_native_activation="paused",
            mtw_native_work_window=json.dumps(window),
        )
        self.fx.d._control_meta = dict(self.fx.meta)
        return window

    def test_closed_schedule_never_signs_or_resumes_before_watchdog_opens(self):
        self.schedule_pause()
        fx = self.fx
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

    def test_only_the_dispatchers_own_recurring_pause_permits_a_wait_receipt(self):
        window = self.schedule_pause()
        for change in (
            dict(origin="manual"),
            dict(paused_by="operator"),
            dict(state="armed"),
            dict(mode="pause_now"),
            dict(window_mode="run_for"),
            dict(timezone="UTC"),
            dict(paused_at=self.next_open.isoformat()),
            dict(paused_autopilot_ids=[]),
        ):
            with (
                self.subTest(change=change),
                patch.dict(self.fx.meta, mtw_native_work_window=json.dumps({**window, **change})),
            ):
                self.assertFalse(self.queue())
        for change in (
            dict(mtw_native_operator_hold="protection"),
            dict(mtw_native_maintenance="updating"),
            dict(mtw_native_protection="active"),
            dict(mtw_native_activation="quota_blocked"),
            dict(mtw_admin_transfer="pending"),
            dict(mtw_native_activation="active"),
            {deferred.BOT_PAUSE_PREFIX + "issue-1": "paused"},
        ):
            with self.subTest(change=change), patch.dict(self.fx.meta, change):
                self.assertFalse(self.queue())
        self.assertFalse(list(self.fx.home.iterdir()))

    def test_live_and_legacy_runs_share_the_schedule_pause_verification(self):
        # Ablation 2026-12-31: 9/9 agents gated only the live-run path and let it accept unverifiable pauses,
        # quota blocks or a paused Issuebot. Both entry paths must apply the same verification.
        window = self.schedule_pause()
        fx = self.fx
        rejected_windows = (dict(origin="manual"), dict(paused_by="operator"), dict(state="armed"),
                            dict(mode="pause_now"), dict(window_mode="run_for"), dict(timezone="UTC"),
                            dict(paused_at=self.next_open.isoformat()), dict(paused_autopilot_ids=[]))
        rejected_meta = (dict(mtw_native_operator_hold="protection"), dict(mtw_native_maintenance="updating"),
                         dict(mtw_native_protection="active"), dict(mtw_native_activation="quota_blocked"),
                         dict(mtw_admin_transfer="pending"), dict(mtw_native_activation="active"),
                         {deferred.BOT_PAUSE_PREFIX + "issue-1": "paused"})
        for legacy, status in ((False, "running"), (True, "completed")):
            fx.run["status"] = status

            def accepted():
                return deferred.remember(fx.home, fx.cfg, fx.item, fx.run, "feature", self.control, self.now,
                                         apply=False, legacy=legacy)

            with self.subTest(legacy=legacy):
                self.assertTrue(accepted())
            for change in rejected_windows:
                with (self.subTest(legacy=legacy, change=change),
                      patch.dict(fx.meta, mtw_native_work_window=json.dumps({**window, **change}))):
                    self.assertFalse(accepted())
            for change in rejected_meta:
                with self.subTest(legacy=legacy, change=change), patch.dict(fx.meta, change):
                    self.assertFalse(accepted())
        self.assertFalse(list(fx.home.iterdir()))

    def test_patrol_verifies_young_receipt_without_reading_other_new_todos(self):
        fx = self.fx
        self.schedule_pause()
        self.assertTrue(self.queue())
        fx.item["updated_at"] = fx.item["last_activity_at"] = self.now.isoformat()
        other = dict(fx.item, id="unrelated", identifier="Z-1")
        state = dict(fx.cfg, embedded=fx.cfg)
        data = dict(issues=[other, fx.item], control=self.control)
        candidates = deferred.pending_waits(fx.home, state, data, self.now)
        self.assertEqual(set(candidates), {fx.iid})
        data["pending_intakes"] = set(candidates)
        calls = []

        def read(*args):
            calls.append(args)
            return fx.cli.runs[args[-1]]

        data["runs"], unchecked = general_followup.collect_runs(state, data, {}, read, self.now, check_rules=False)
        self.assertEqual(unchecked, 0)
        self.assertEqual(calls, [("issue", "runs", fx.iid)])
        self.assertEqual(
            deferred.planned_waits(fx.home, state, data, self.now, pending=candidates),
            {fx.iid: int(self.next_open.timestamp())},
        )
        with patch.dict(fx.meta, mtw_native_operator_hold="manual"):
            self.assertFalse(deferred.planned_waits(fx.home, state, data, self.now))
        with patch.dict(fx.run, status="running"):
            self.assertFalse(deferred.planned_waits(fx.home, state, data, self.now, pending=candidates))

    def test_live_issuebot_returns_local_receipt_during_schedule_pause(self):
        self.now = datetime.now(timezone.utc)
        self.schedule_pause()
        fx = self.fx
        fx.run["status"] = "running"
        with (
            patch("queue_drain.intake_closed", return_value=True),
            patch(
                "deferred_intake.work_schedule_summary",
                return_value=dict(
                    enabled=True,
                    in_window=False,
                    timezone="Asia/Shanghai",
                    next_open_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                ),
            ),
        ):
            result = external_intake.submit(fx.api, fx.cfg, fx.env, issue_id=fx.iid, kind="feature", home=fx.home)
        self.assertEqual(result, {"status": "draining", "deferred": True})
        self.assertFalse(fx.cli.comments[fx.iid])
        self.assertTrue(deferred.path_for(fx.home, fx.iid).is_file())

    def test_legacy_preview_does_not_change_assignment_and_reopens_in_regular_dispatch(self):
        fx = self.fx
        self.assertTrue(self.queue(apply=False))
        self.assertFalse(list(fx.home.iterdir()))
        self.assertTrue(self.queue())
        self.run_pass()
        self.assertFalse(self.attempts)
        self.assertEqual(fx.item["metadata"], {})
        self.assertEqual(fx.item["labels"], [])
        self.clock.return_value = self.next_open
        self.run_pass()
        self.assertEqual(self.attempts, [("issue", "rerun-task", "run-1", "--fresh")])
        self.assertEqual(fx.item["assignee_id"], "issue-1")
        self.assertEqual(self.worker["reserved"], 1)
        self.assertEqual(fx.d.report["dispatched"], 1)
        self.run_pass()
        self.assertEqual(len(self.attempts), 1)

    def test_closed_gate_persists_verified_direct_run_only(self):
        fx = self.fx
        fx.run["status"] = "running"
        with (
            patch(
                "deferred_intake.work_schedule_summary",
                return_value=dict(enabled=True, in_window=False, next_open_at=self.next_open.isoformat()),
            ),
            patch("queue_drain.intake_closed", return_value=True),
            patch("deferred_intake.time_of", return_value=datetime.now(timezone.utc) + timedelta(hours=5)),
        ):
            result = external_intake.submit(fx.api, fx.cfg, fx.env, issue_id=fx.iid, kind="feature", home=fx.home)
        self.assertTrue(result["deferred"])
        self.assertEqual(result["status"], "draining")
        self.assertEqual(fx.cli.comments[fx.iid], [])
        record = json.loads(deferred.path_for(fx.home, fx.iid).read_bytes())
        self.assertNotIn(fx.item["description"], str(record))
        self.assertNotIn(fx.item["title"], str(record))

    def test_lost_reply_never_duplicates_trigger(self):
        self.assertTrue(self.queue())
        self.clock.return_value = self.next_open
        self.raise_on_start = True
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(self.fx.d.report["dispatched"], 1)

    def test_no_early_run_even_if_schedule_is_removed(self):
        self.assertTrue(self.queue())
        with patch.object(self.fx.d, "_intake_closed", return_value=False):
            self.run_pass()
        self.assertEqual(self.attempts, [])

    def test_retry_wait_requires_current_issue_worker_run_and_complete_lane(self):
        stamp = int(self.now.timestamp()) + 120
        ticket = "100.n.dev.worker"
        claim = dict(agent="worker", role="dev", ticket=ticket, run_id="r")
        issue = dict(
            id="i",
            status="todo",
            labels=[],
            metadata=dict(
                mtw_native_scope="s",
                mtw_ticket=ticket,
                mtw_consumed=ticket,
                mtw_native_retry_run="r",
                mtw_native_retry_until="0",
                mtw_native_claim=json.dumps(claim),
            ),
        )
        cooldown = dict(reason="infrastructure_retry", run_id="r", issue="i", until=stamp)
        control = {"mtw_cooldown.worker": json.dumps(cooldown)}
        data = dict(control=dict(metadata=control), issues=[issue])
        health = dict(mode="dev", eligible=1, retry_cooldowns={"i": stamp})

        def known(now=self.now):
            return general_followup.retry_waits_only(data, health, "s", now)

        self.assertTrue(known())
        self.assertFalse(known(self.now + timedelta(seconds=120)))
        for target, change in (
            (health, dict(eligible=2)),
            (health, dict(blocked=[{}])),
            (issue, dict(assignee_id="human")),
            (issue, dict(blocked_count=1)),
            (issue["metadata"], dict(mtw_native_retry_run="older")),
            (control, {"mtw_cooldown.worker": json.dumps(dict(cooldown, issue="other"))}),
        ):
            with patch.dict(target, change):
                self.assertFalse(known())

    def test_uncertain_request_stays_visible_and_never_retries_blindly(self):
        self.assertTrue(self.queue())
        self.clock.return_value = self.next_open
        self.start = False
        self.raise_on_start = True
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(self.fx.d.report["dispatched"], 0)
        self.assertIn("external_intake_unconfirmed", [x["reason"] for x in self.fx.d.report["blocked"]])
        self.assertFalse(self.queue())

    def test_owner_input_run_pause_and_capacity_rechecked(self):
        fx = self.fx
        self.assertTrue(self.queue())
        self.clock.return_value = self.next_open
        for data, changes in (
            (fx.item, dict(assignee_id="other")),
            (fx.item, dict(description="changed")),
            (fx.item, dict(requester_id="foreign")),
            (fx.item, dict(revision=3)),
            (fx.item, dict(status="blocked")),
            (fx.item, dict(blocked_count=1)),
            (fx.item, dict(labels=[dict(name="mtw:need-human")])),
            (fx.run, dict(id="other")),
            (fx.run, dict(runtime_id="new")),
            (fx.run, dict(status="running")),
            (self.worker, dict(limit=0)),
            (self.worker, dict(paused=True)),
            (fx.meta, dict(mtw_native_operator_hold="hold")),
        ):
            with self.subTest(change=changes), patch.dict(data, changes):
                deferred.resume(fx.d, fx.item)
                self.assertFalse(self.attempts)
        fx.cli.comments[fx.iid].append(dict(id="response", author_type="member"))
        deferred.resume(fx.d, fx.item)
        self.assertFalse(self.attempts)

    def test_patrol_tracks_only_the_exact_wait_until_next_open(self):
        fx = self.fx
        state = dict(fx.cfg, embedded=fx.cfg)
        data = dict(issues=[fx.item], control=self.control, runs=fx.cli.runs)
        self.assertFalse(deferred.planned_waits(fx.home, state, data, self.now))
        self.assertTrue(self.queue())
        self.assertEqual(
            deferred.planned_waits(fx.home, state, data, self.now), {fx.iid: int(self.next_open.timestamp())}
        )
        self.assertFalse(deferred.planned_waits(fx.home, state, data, self.next_open))
        with patch.dict(fx.run, status="running"):
            self.assertFalse(deferred.planned_waits(fx.home, state, data, self.now))
        with patch.dict(fx.item, title="changed"):
            self.assertFalse(deferred.planned_waits(fx.home, state, data, self.now))

    def test_real_progress_after_rework_does_not_disable_stalled_or_new_rejection_alerts(self):
        ticket = "100.a.verify.v"
        claim = dict(ticket=ticket, agent="v", role="verify", state="assigned", run_id="active")
        item = dict(
            status="in_review",
            assignee_id="v",
            labels=[dict(name="mtw:attempt:2")],
            metadata=dict(mtw_native_scope="s", mtw_native_claim=json.dumps(claim), mtw_ticket=ticket),
        )
        run = dict(id="active", agent_id="v", status="running", created_at=self.now.isoformat())
        self.assertTrue(general_followup.progressing_after_rework(item, [run], self.now, "s"))
        for delta in (
            dict(id="other"),
            dict(status="failed"),
            dict(created_at=(self.now - timedelta(hours=3)).isoformat()),
        ):
            self.assertFalse(general_followup.progressing_after_rework(item, [dict(run, **delta)], self.now, "s"))
        item["metadata"]["mtw_result"] = ticket + ":reject"
        self.assertFalse(general_followup.progressing_after_rework(item, [run], self.now, "s"))
