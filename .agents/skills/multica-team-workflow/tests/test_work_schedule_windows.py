"""Per-window exploration policies, boundary handoffs and recurring recovery."""
import copy
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import native_contract as c
import native_dispatch as nd
import native_health as health
import queue_drain
import work_window as ww
import test_native_dispatch as tnd
import test_unified_intake as unified_tests
import test_work_window as window_tests


ALL_HOURS = ["mon-fri@09:00-17:00=explore", "mon-fri@00:00-09:00=existing-only",
             "mon-fri@17:00-24:00=existing-only", "sat,sun@00:00-24:00=existing-only"]


def utc(day=22, hour=2, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)


class MultipleScheduleParsingTests(unittest.TestCase):
    def test_roundtrip_legacy_and_multiple_schedules(self):
        schedule_one = c.build_work_schedule("09:00-17:00")
        self.assertEqual(c.build_work_schedule(["09:00-17:00"]), schedule_one)
        self.assertEqual(schedule_one["version"], 2)
        self.assertEqual(schedule_one["windows"][0]["mode"], "explore")
        self.assertEqual(c.effective_work_mode({c.WORK_MODE_KEY: "existing-only",
                                                 c.WORK_SCHEDULE_KEY: schedule_one}, utc()), "explore")
        named_day = c.build_work_schedule("weekdays@09:00-17:00")
        self.assertEqual(named_day["windows"][0]["mode"], "explore")
        schedule = c.build_work_schedule(ALL_HOURS)
        self.assertEqual(schedule["version"], 2)
        self.assertEqual(c.parse_work_schedule(c.encode_work_schedule(schedule)), schedule)
        self.assertEqual(c.build_work_schedule(previous=schedule), schedule)
        changed = c.build_work_schedule(previous=schedule, timezone_name="Asia/Singapore")
        self.assertEqual(changed["windows"], schedule["windows"])
        self.assertEqual(changed["timezone"], "Asia/Singapore")
        self.assertEqual(c.build_work_schedule("default", previous=schedule), c.default_work_schedule())
        self.assertFalse(c.build_work_schedule("off", previous=schedule)["enabled"])
        replaced = c.build_work_schedule("10:00-18:00", previous=schedule)
        self.assertEqual(replaced["version"], 2)
        self.assertEqual(replaced["windows"][0]["mode"], "explore")

    def test_default_explores_weekdays_09_to_18_and_handles_issues_at_all_other_times(self):
        schedule = c.default_work_schedule()
        self.assertEqual(schedule["version"], 2)
        self.assertEqual(c.build_work_schedule(), schedule)
        self.assertEqual(c.build_work_schedule("default"), schedule)
        self.assertEqual(c.parse_work_schedule(c.encode_work_schedule(schedule)), schedule)
        self.assertEqual(schedule["timezone"], "Asia/Shanghai")
        # Check every hour of a complete week, plus the exact policy boundaries.
        monday = utc(day=20, hour=16)  # Monday 00:00 Asia/Shanghai
        for day in range(7):
            for minute in (*range(0, 24 * 60, 60), 8 * 60 + 59, 9 * 60,
                           17 * 60 + 59, 18 * 60, 23 * 60 + 59):
                now = monday + timedelta(days=day, minutes=minute)
                expected = "explore" if day < 5 and 9 * 60 <= minute < 18 * 60 else "existing-only"
                with self.subTest(day=day, minute=minute):
                    state = c.work_schedule_state(schedule, now)
                    self.assertTrue(state["in_window"])
                    self.assertEqual(state["work_mode"], expected)
                    metadata = {c.WORK_SCHEDULE_KEY: schedule}
                    self.assertFalse(queue_drain.intake_closed(metadata, now))
                    self.assertEqual(c.effective_work_mode(metadata, now), expected)

    def test_default_reset_and_custom_days_preserve_off_hours_processing(self):
        legacy = window_tests.legacy_work_schedule()
        self.assertEqual(c.build_work_schedule(previous=legacy), legacy)
        self.assertEqual(c.build_work_schedule("default", previous=legacy), c.default_work_schedule())
        custom = c.build_work_schedule("default", days="mon,tue", timezone_name="Asia/Singapore")
        self.assertEqual(custom["timezone"], "Asia/Singapore")
        self.assertEqual(c.work_schedule_state(custom, utc())["work_mode"], "explore")
        for now in (utc(hour=10), utc(day=23), utc(day=26)):
            state = c.work_schedule_state(custom, now)
            self.assertTrue(state["in_window"])
            self.assertEqual(state["work_mode"], "existing-only")
        self.assertEqual(c.build_work_schedule(days="mon,tue", timezone_name="Asia/Singapore"), custom)

    def test_boundaries_weekends_and_midnight(self):
        schedule = c.build_work_schedule(ALL_HOURS)
        for now, mode in [(utc(hour=0, minute=59), "existing-only"), (utc(hour=1), "explore"),
                          (utc(hour=8, minute=59), "explore"), (utc(hour=9), "existing-only"),
                          (utc(hour=16), "existing-only"), (utc(day=26, hour=2), "existing-only"),
                          (utc(day=28, hour=1), "explore")]:
            with self.subTest(now=now):
                state = c.work_schedule_state(schedule, now)
                self.assertTrue(state["in_window"])
                self.assertEqual(state["work_mode"], mode)
                self.assertGreater(state["period_end"], now)
                self.assertLessEqual(state["period_start"], now)
        summary = c.work_schedule_summary(schedule, utc(hour=9))
        self.assertEqual(summary["active_window"]["mode"], "existing-only")
        self.assertEqual(summary["current_close_at"], "2026-12-22T16:00:00Z")
        self.assertEqual(summary["windows"], schedule["windows"])

    def test_gaps_and_weekend_have_distinct_next_open_times(self):
        schedule = c.build_work_schedule(["09:00-12:00=explore", "13:00-17:00=existing-only"])
        gap = c.work_schedule_state(schedule, utc(hour=4, minute=30))
        self.assertFalse(gap["in_window"])
        self.assertEqual(gap["last_end"], utc(hour=4))
        self.assertEqual(gap["next_open_at"], utc(hour=5))
        weekend = c.work_schedule_state(schedule, utc(day=26, hour=2))
        self.assertFalse(weekend["in_window"])
        self.assertEqual(weekend["next_open_at"], utc(day=28, hour=1))

    def test_overlap_invalid_modes_and_incomplete_windows_are_rejected(self):
        invalid = [["09:00-17:00=explore", "16:00-18:00=existing-only"],
                   ["daily@09:00-17:00=explore", "sun@10:00-11:00=existing-only"],
                   ["09:00-10:00=explore", "09:00-10:00=explore"],
                   ["09:00-17:00=off"], ["17:00-09:00=existing-only"],
                   ["off", "09:00-17:00"], ["default", "09:00-17:00"], []]
        for specs in invalid:
            with self.subTest(specs=specs), self.assertRaises(ValueError):
                c.build_work_schedule(specs)
        for windows in ([], [None], [dict(start="09:00", end="10:00", mode=True)],
                        [dict(start="09:00", end="10:00")] * 33):
            with self.subTest(windows=windows), self.assertRaises(ValueError):
                c.parse_work_schedule(dict(version=2, enabled=True, windows=windows))
        # Different weekdays may use the same clock hours.
        self.assertEqual(len(c.build_work_schedule(["mon@09:00-10:00=explore",
                                                   "tue@09:00-10:00=existing-only"])["windows"]), 2)

    def test_per_window_policy_overrides_default_and_temporary_windows_use_default(self):
        metadata = {c.WORK_MODE_KEY: "existing-only", c.WORK_SCHEDULE_KEY: c.build_work_schedule(ALL_HOURS)}
        self.assertEqual(c.effective_work_mode(metadata, utc()), "explore")
        metadata[c.WORK_MODE_KEY] = "explore"
        self.assertEqual(c.effective_work_mode(metadata, utc(hour=9)), "existing-only")
        metadata[c.WORK_WINDOW_KEY] = dict(state="armed", mode="run_for", pause_at="2026-12-22T12:00:00Z")
        self.assertEqual(c.effective_work_mode(metadata, utc(hour=9)), "explore")
        metadata[c.WORK_MODE_KEY] = "existing-only"
        self.assertEqual(c.effective_work_mode(metadata, utc(hour=9)), "existing-only")
        del metadata[c.WORK_WINDOW_KEY]
        # Saved v2 windows without a mode retain their legacy fallback.
        metadata[c.WORK_SCHEDULE_KEY] = c.parse_work_schedule(dict(
            version=2, enabled=True, timezone="Asia/Shanghai", windows=[
                dict(days=["mon", "tue", "wed", "thu", "fri"], start="09:00", end="12:00"),
                dict(days=["mon", "tue", "wed", "thu", "fri"], start="13:00", end="17:00"),
            ]))
        self.assertEqual(c.effective_work_mode(metadata, utc()), "existing-only")


class MultipleScheduleDispatchTests(unittest.TestCase):
    def test_default_18_00_transition_keeps_processing_manual_tickets(self):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=utc(hour=9, minute=59))
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(c.default_work_schedule())
        before = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(before["work_mode"], "explore")
        io.now_dt = utc(hour=10)  # 18:00 Asia/Shanghai
        io.add_issue("after-work", creator_id="agent-issue",
                     labels=("mtw:type:bug", "mtw:source:issuebot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})
        after = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(after["exit_reason"], "completed")
        self.assertEqual(after["work_mode"], "existing-only")
        self.assertEqual(io.issues["after-work"]["assignee_id"], "agent-dev")
        self.assertNotIn("drain", after)
        self.assertNotIn("mtw_native_operator_hold", meta)
        self.assertFalse(any(call[:2] == ("issue", "create") for call in io.calls))

    def test_adjacent_policy_transition_does_not_drain_or_block_new_manual_issue(self):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=utc(hour=8, minute=59))
        meta = io.issues[cfg["control_issue"]]["metadata"]
        schedule = c.build_work_schedule(ALL_HOURS)
        meta[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(schedule)
        first = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(first["exit_reason"], "completed")
        self.assertEqual(first["work_mode"], "explore")
        # Even before a dispatch pass rewrites the old expired schedule record,
        # the Issuebot intake gate must recognize the next contiguous window.
        io.now_dt = utc(hour=9)
        self.assertFalse(queue_drain.intake_closed(meta, io.now_dt))
        row = io.add_issue("manual", creator_id="agent-issue",
                           labels=("mtw:type:bug", "mtw:source:issuebot", "mtw:attempt:0"),
                           metadata={"mtw_native_scope": io.scope})
        row["created_at"] = "2026-12-22T09:00:00Z"
        after = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(after["exit_reason"], "completed")
        self.assertEqual(after["work_mode"], "existing-only")
        self.assertEqual(io.issues["manual"]["assignee_id"], "agent-dev")
        self.assertEqual(c.parse_work_window(meta[c.WORK_WINDOW_KEY])["mode"], "schedule")
        self.assertEqual(c.parse_work_window(meta[c.WORK_WINDOW_KEY])["pause_at"], "2026-12-22T16:00:00Z")
        self.assertNotIn("drain", after)
        self.assertNotIn("mtw_native_operator_hold", meta)

    def test_exploration_plans_only_in_the_explore_window_and_stops_at_boundary(self):
        exp, cli, _ = unified_tests.UnifiedTwoStepDispatchAndVerifyTest()._make_dispatcher("qa")
        now = [utc()]
        exp.io._now = lambda: now[0]
        cli.issues["ctrl-1"]["metadata"][c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(c.build_work_schedule(ALL_HOURS))
        exp._verify_control()
        with patch.object(exp, "_gh_branch_tip", return_value="a" * 40) as tip, \
             patch.object(exp, "_collect_probe_drafts", return_value=[]) as probes, \
             patch.object(exp, "_select_next_qa_target", return_value=None):
            exp._plan_unified_explore_intake(list(cli.issues.values()), [])
            self.assertEqual(probes.call_count, 1)
            now[0] = utc(hour=9)
            exp._plan_unified_explore_intake(list(cli.issues.values()), [])
            self.assertEqual(probes.call_count, 1)
            self.assertEqual(tip.call_count, 1)
        now[0] = utc(hour=8, minute=59)
        original = exp._set_meta

        def cross_boundary(iid, key, value, **kwargs):
            original(iid, key, value, **kwargs)
            if key == "mtw_native_qa_session":
                now[0] = utc(hour=9)

        with patch.object(exp, "_set_meta", side_effect=cross_boundary):
            self.assertFalse(exp._create_explore_intake_carrier(
                drafts=[dict(id="draft", kind="catalog", title="mtw:[catalog] 缺口", body="补齐清单")], tip="a" * 40))
        self.assertEqual(set(cli.issues), {"ctrl-1"})
        self.assertNotIn("mtw_native_qa_session", cli.issues["ctrl-1"]["metadata"])

    def test_gaps_close_intake_and_temporary_expiry_still_wins(self):
        schedule = c.build_work_schedule(["09:00-12:00=explore", "13:00-17:00=existing-only"])
        metadata = {c.WORK_SCHEDULE_KEY: schedule,
                    c.WORK_WINDOW_KEY: c.schedule_window_record(schedule, utc())}
        self.assertTrue(queue_drain.intake_closed(metadata, utc(hour=4)))
        self.assertFalse(queue_drain.intake_closed(metadata, utc(hour=5)))
        metadata[c.WORK_WINDOW_KEY] = dict(state="armed", mode="run_for", pause_at="2026-12-22T04:00:00Z")
        self.assertTrue(queue_drain.intake_closed(metadata, utc(hour=5)))

    def test_watchdog_resumes_later_window_on_same_day_but_never_manual_pause(self):
        schedule = c.build_work_schedule(["09:00-12:00=explore", "13:00-17:00=existing-only"])
        window = dict(state="paused", mode="drain", origin="schedule", schedule_date="2026-12-22",
                      paused_at="2026-12-22T04:10:00Z", issue_ids=[], paused_autopilot_ids=["ap-dev"])
        metadata = {c.WORK_SCHEDULE_KEY: c.encode_work_schedule(schedule),
                    c.WORK_WINDOW_KEY: c.encode_work_window(window),
                    "mtw_native_operator_hold": c.WORK_WINDOW_HOLD_VALUE}
        plans = {"dev": dict(id="ap-dev", data=dict(autopilot=dict(status="paused")))}
        self.assertEqual(health.scheduled_work_window_resume({}, plans, {}, metadata, utc(hour=4, minute=59)), (None, None))
        ids, replacement = health.scheduled_work_window_resume({}, plans, {}, metadata, utc(hour=5))
        self.assertEqual(ids, ["ap-dev"])
        self.assertEqual(replacement["work_mode"], "existing-only")
        metadata[c.WORK_WINDOW_KEY] = c.encode_work_window(dict(window, paused_at="2026-12-22T05:10:00Z"))
        self.assertEqual(health.scheduled_work_window_resume({}, plans, {}, metadata, utc(hour=5, minute=11)), (None, None))
        metadata[c.WORK_WINDOW_KEY] = c.encode_work_window(dict(window, mode="pause_now"))
        self.assertEqual(health.scheduled_work_window_resume({}, plans, {}, metadata, utc(hour=5)), (None, None))


class MultipleScheduleManagementTests(unittest.TestCase):
    def fixture(self):
        helper = window_tests.WorkWindowManagementCLITests()
        self.addCleanup(helper.doCleanups)
        case = helper.fixture()
        helper.make_api(case)
        for agent in case.agents:
            agent["instructions"] = (agent.get("instructions") or "") + "\n" + c.WORK_SCHEDULE_WINDOWS_MARKER
        return case

    def test_manual_drain_keeps_its_batch_when_the_default_evening_slot_opens(self):
        case = self.fixture()
        live = case.issues["control"]["metadata"]
        before = utc(hour=9, minute=59)
        schedule = c.default_work_schedule()
        live[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(schedule)
        live[c.WORK_WINDOW_KEY] = c.encode_work_window(c.schedule_window_record(schedule, before))
        ww.configure(case.home, drain=True, apply=True, now=before)
        batch = c.parse_work_window(live[c.WORK_WINDOW_KEY])
        self.assertEqual(batch["origin"], "manual")
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=utc(hour=10))
        meta = io.issues[cfg["control_issue"]]["metadata"]
        for key in (c.WORK_SCHEDULE_KEY, c.WORK_WINDOW_KEY):
            meta[key] = live[key]
        row = io.add_issue("later", creator_id="agent-issue",
                           labels=("mtw:type:bug", "mtw:source:issuebot", "mtw:attempt:0"),
                           metadata={"mtw_native_scope": io.scope})
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertFalse(row.get("assignee_id"))
        after = c.parse_work_window(meta[c.WORK_WINDOW_KEY])
        self.assertEqual(after["mode"], "drain")
        self.assertEqual(after["issue_ids"], batch["issue_ids"])
        self.assertEqual(after["state"], "paused")

    def test_preview_apply_status_install_and_timezone_updates_preserve_all_windows(self):
        case = self.fixture()
        live = case.issues["control"]["metadata"]
        before = copy.deepcopy(live)
        preview = ww.configure(case.home, schedule=ALL_HOURS, now=utc(hour=9))
        self.assertEqual(live, before)
        self.assertEqual(preview["planned_work_schedule"]["version"], 2)
        self.assertEqual(preview["work_mode"], "existing-only")
        result = ww.configure(case.home, schedule=ALL_HOURS, apply=True, now=utc(hour=9))
        self.assertEqual(result["work_mode"], "existing-only")
        self.assertEqual(ww.configure(case.home, now=utc())["work_mode"], "explore")
        schedule = c.parse_work_schedule(live[c.WORK_SCHEDULE_KEY])
        self.assertEqual(schedule, c.build_work_schedule(ALL_HOURS))
        case.install()
        self.assertEqual(c.parse_work_schedule(live[c.WORK_SCHEDULE_KEY]), schedule)

    def test_overlap_and_outdated_producer_never_write(self):
        case = self.fixture()
        live = case.issues["control"]["metadata"]
        before = copy.deepcopy(live)
        with self.assertRaisesRegex(ValueError, "重叠"):
            ww.configure(case.home, schedule=["09:00-17:00=explore", "16:00-18:00=existing-only"], apply=True)
        qa = next(a for a in case.agents if a["id"] == "qa")
        qa["instructions"] = qa["instructions"].replace(c.WORK_SCHEDULE_WINDOWS_MARKER, "")
        preview = ww.configure(case.home, schedule=ALL_HOURS)
        self.assertIn(qa["name"], preview["upgrade_required"])
        with self.assertRaisesRegex(ValueError, "Upgrade"):
            ww.configure(case.home, schedule=ALL_HOURS, apply=True)
        self.assertEqual(live, before)

    def test_existing_only_pauses_only_explorebot_and_resumes_on_explore(self):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=utc(hour=8, minute=59))
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(c.default_work_schedule())
        first = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(first["work_mode"], "explore")
        self.assertEqual(io.autopilots["ap-qa"]["status"], "active")
        self.assertNotIn(c.EXPLORE_PAUSE_KEY, meta)

        # Entering existing-only pauses Explorebot while keeping Dispatchbot active.
        io.now_dt = utc(hour=10)
        meta["mtw_native_ci_heartbeat"] = io.now_dt.isoformat()
        io.add_issue("after-hours", creator_id="agent-issue",
                     labels=("mtw:type:bug", "mtw:source:issuebot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})
        evening = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(evening["work_mode"], "existing-only")
        self.assertEqual(io.autopilots["ap-dev"]["status"], "active")
        self.assertEqual(io.autopilots["ap-qa"]["status"], "paused")
        self.assertEqual(io.issues["after-hours"]["assignee_id"], "agent-dev")
        self.assertEqual(c.parse_explore_pause(meta.get(c.EXPLORE_PAUSE_KEY))["id"], "ap-qa")

        # Returning to explore auto-resumes Explorebot and sets heartbeat grace.
        io.now_dt = utc(day=23, hour=1)
        meta["mtw_native_ci_heartbeat"] = io.now_dt.isoformat()
        morning = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(morning["work_mode"], "explore")
        self.assertEqual(io.autopilots["ap-qa"]["status"], "active")
        self.assertNotIn(c.EXPLORE_PAUSE_KEY, meta)
        self.assertEqual(c.parse_explore_resumed_at(meta.get(c.EXPLORE_RESUMED_AT_KEY))["id"], "ap-qa")

        # Health summary respects the explore resume grace until the next QA heartbeat.
        plans = {
            "dev": dict(id="ap-dev", data=dict(autopilot=dict(status="active"))),
            "qa": dict(id="ap-qa", data=dict(autopilot=dict(status="active"))),
        }
        histories = {
            "dev": [dict(id="r-dev", status="completed", created_at="2026-12-23T00:55:00Z")],
            "qa": [dict(id="r-qa", status="completed", created_at="2026-12-22T08:37:00Z")],
        }
        meta["mtw_native_heartbeat"] = "2026-12-23T01:00:00Z"
        meta["mtw_native_qa_heartbeat"] = "2026-12-22T08:37:00Z"
        summary = health.health_summary(cfg, plans, histories, meta, now=utc(day=23, hour=1, minute=5))
        self.assertEqual(summary["blockers"], [])
        self.assertEqual(summary["waiting_after_resume"], ["qa"])

    def test_manual_qa_pause_is_not_auto_resumed_when_explore_returns(self):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=utc(hour=10))
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(c.default_work_schedule())
        io.autopilots["ap-qa"]["status"] = "paused"
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn(c.EXPLORE_PAUSE_KEY, meta)
        io.now_dt = utc(day=23, hour=1)
        meta["mtw_native_ci_heartbeat"] = io.now_dt.isoformat()
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(io.autopilots["ap-qa"]["status"], "paused")

    def test_watchdog_gap_resume_handles_explore_pause_across_existing_only_and_explore(self):
        case = self.fixture()
        live = case.issues["control"]["metadata"]
        schedule = c.build_work_schedule(["09:00-12:00=explore", "13:00-17:00=existing-only", "18:00-22:00=explore"])
        live[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(schedule)
        dev_ap = case.autos["native-ap"]
        qa_ap = case.autos["qa-ap"]
        dev_ap["status"] = "paused"
        qa_ap["status"] = "paused"
        # Case A: gap paused both dev and qa, and next window is existing-only -> keep qa paused via EXPLORE_PAUSE_KEY
        win_gap = dict(state="paused", mode="drain", origin="schedule", schedule_date="2026-12-22",
                       paused_at="2026-12-22T04:10:00Z", issue_ids=[], paused_autopilot_ids=["native-ap", "qa-ap"])
        live[c.WORK_WINDOW_KEY] = c.encode_work_window(win_gap)
        live["mtw_native_operator_hold"] = c.WORK_WINDOW_HOLD_VALUE
        res = health.inspect(case.home, recover_work_window=True, apply=True, now=utc(hour=5))
        self.assertEqual(res["work_window_resumed"], ["native-ap"])
        self.assertEqual(dev_ap["status"], "active")
        self.assertEqual(qa_ap["status"], "paused")
        self.assertEqual(c.parse_explore_pause(live.get(c.EXPLORE_PAUSE_KEY))["id"], "qa-ap")

        # Case B: next gap pauses dev while qa already had EXPLORE_PAUSE_KEY, then explore opens -> resume both
        dev_ap["status"] = "paused"
        win_gap2 = dict(state="paused", mode="drain", origin="schedule", schedule_date="2026-12-22",
                        paused_at="2026-12-22T09:05:00Z", issue_ids=[], paused_autopilot_ids=["native-ap"])
        live[c.WORK_WINDOW_KEY] = c.encode_work_window(win_gap2)
        live["mtw_native_operator_hold"] = c.WORK_WINDOW_HOLD_VALUE
        res2 = health.inspect(case.home, recover_work_window=True, apply=True, now=utc(hour=10))
        self.assertEqual(set(res2["work_window_resumed"]), {"native-ap", "qa-ap"})
        self.assertEqual(dev_ap["status"], "active")
        self.assertEqual(qa_ap["status"], "active")
        self.assertNotIn(c.EXPLORE_PAUSE_KEY, live)

    def test_work_window_cli_syncs_explorebot_on_mode_and_resume(self):
        case = self.fixture()
        live = case.issues["control"]["metadata"]
        schedule = c.default_work_schedule()
        live[c.WORK_SCHEDULE_KEY] = c.encode_work_schedule(schedule)
        qa_ap = case.autos["qa-ap"]
        dev_ap = case.autos["native-ap"]

        # Applying schedule during existing-only hours pauses Explorebot immediately.
        res = ww.configure(case.home, schedule="default", apply=True, now=utc(hour=10))
        self.assertEqual(res["work_mode"], "existing-only")
        self.assertEqual(res["lanes"]["dev"], "active")
        self.assertEqual(res["lanes"]["qa"], "paused")
        self.assertEqual(qa_ap["status"], "paused")

        # Switching to explore via run-for resumes Explorebot immediately.
        res2 = ww.configure(case.home, run_for="2h", apply=True, now=utc(hour=10))
        self.assertEqual(res2["work_mode"], "explore")
        self.assertEqual(res2["lanes"]["qa"], "active")
        self.assertEqual(qa_ap["status"], "active")
        self.assertNotIn(c.EXPLORE_PAUSE_KEY, live)

        # Resume during existing-only keeps Explorebot paused and warns cleanly.
        live[c.WORK_WINDOW_KEY] = c.encode_work_window(dict(
            state="paused", mode="drain", origin="schedule", schedule_date="2026-12-22",
            paused_at="2026-12-22T09:50:00Z", issue_ids=[], paused_autopilot_ids=["native-ap", "qa-ap"],
        ))
        live["mtw_native_operator_hold"] = c.WORK_WINDOW_HOLD_VALUE
        dev_ap["status"] = "paused"
        qa_ap["status"] = "paused"
        preview = ww.configure(case.home, resume=True, now=utc(hour=10))
        self.assertEqual(preview["would_resume"], ["dev"])
        self.assertTrue(any("existing-only" in w for w in preview["warnings"]))
        applied = ww.configure(case.home, resume=True, apply=True, now=utc(hour=10))
        self.assertEqual(applied["lanes"]["dev"], "active")
        self.assertEqual(applied["lanes"]["qa"], "paused")
        self.assertEqual(c.parse_explore_pause(live.get(c.EXPLORE_PAUSE_KEY))["id"], "qa-ap")


if __name__ == "__main__":
    unittest.main()
