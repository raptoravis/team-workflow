"""Regressions for health warnings caused by incomplete or stale evidence."""
import copy
from datetime import timedelta
from pathlib import Path
import sys
import unittest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generalbot as gb
import general_followup as followup
import native_health as health
from native_autopilots import rule_specs
import test_generalbot as fixtures

NOW = fixtures.NOW


class HealthFalsePositives(unittest.TestCase):
    def test_scheduled_receipt_beyond_twenty_manual_runs(self):
        fixture = fixtures.GeneralbotTests()
        fixture.setUp()
        rule = next(r for r in fixture.data["rules"]["autopilots"] if r["id"] == "general_daily")
        spec = rule_specs(fixture.state)["general_daily"]
        trigger = dict(id="tr", autopilot_id=rule["id"], kind="schedule", enabled=True,
                       cron_expression=spec["cron"], timezone="Asia/Shanghai",
                       next_run_at=(NOW + timedelta(days=1)).isoformat(), last_fired_at=NOW.isoformat())
        rows = [dict(id=str(i), autopilot_id=rule["id"], source="manual", status="completed") for i in range(120)]
        scheduled = dict(id="scheduled", autopilot_id=rule["id"], source="schedule", trigger_id="tr",
                         triggered_at=NOW.isoformat(), status="completed")
        rows.append(scheduled)
        calls = []

        def api(*args):
            calls.append(args)
            if args[1] == "get":
                return dict(autopilot=rule, triggers=[trigger])
            limit = int(args[args.index("--limit") + 1])
            offset = int(args[args.index("--offset") + 1]) if "--offset" in args else 0
            return dict(runs=copy.deepcopy(rows[offset:offset + limit]), total=len(rows))

        self.assertEqual(gb.scheduled_run(api, rule, spec)["status"], "completed")
        scheduled["status"] = "failed"
        self.assertEqual(gb.scheduled_run(api, rule, spec)["status"], "failed")
        scheduled["source"] = "manual"
        self.assertEqual(gb.scheduled_run(api, rule, spec)["status"], "unknown")
        scheduled.update(source="schedule", trigger_id="wrong")
        self.assertEqual(gb.scheduled_run(api, rule, spec)["status"], "unknown")
        self.assertTrue(any("--offset" in call for call in calls))

    def test_recent_completion_of_long_test_run_is_fresh_during_drain(self):
        plans = dict(test=dict(data=dict(autopilot=dict(status="active"))))
        metadata = {health.WORK_WINDOW_KEY: dict(state="armed", mode="drain", issue_ids=[])}
        long_run = dict(id="long", status="completed", created_at=(NOW - timedelta(hours=4)).isoformat(),
                        completed_at=(NOW - timedelta(seconds=1)).isoformat())
        short_run = dict(id="short", status="completed", created_at=(NOW - timedelta(hours=3)).isoformat(),
                         completed_at=(NOW - timedelta(hours=2)).isoformat())

        def observe():
            return health.health_summary({}, plans, dict(test=[long_run, short_run]), metadata, NOW)["blockers"]

        self.assertEqual(observe(), [])
        long_run["completed_at"] = (NOW - timedelta(minutes=90)).isoformat()
        self.assertEqual(observe(), [])
        long_run["completed_at"] = (NOW - timedelta(minutes=90, seconds=1)).isoformat()
        self.assertEqual(observe(), ["stale_completed_run:test"])
        long_run["completed_at"] = (NOW + timedelta(seconds=1)).isoformat()
        self.assertEqual(observe(), ["stale_completed_run:test"])
        long_run.pop("completed_at")
        self.assertEqual(observe(), ["stale_completed_run:test"])

    def test_drain_does_not_require_embedded_ci_heartbeat(self):
        fixture = fixtures.GeneralbotTests()
        fixture.setUp()
        fixture.data["control"]["metadata"].update(
            mtw_native_heartbeat=NOW.isoformat(),
            mtw_native_ci_heartbeat=(NOW - timedelta(hours=3)).isoformat())

        def alerts():
            return {(a["target"], a["code"]) for a in
                    followup.diagnose(fixture.state, fixture.data, {}, NOW)["alerts"]}

        self.assertIn(("ci", "heartbeat_stale"), alerts())
        fixture.data["control"]["metadata"][health.WORK_WINDOW_KEY] = dict(state="armed", mode="drain", issue_ids=[])
        self.assertNotIn(("ci", "heartbeat_stale"), alerts())
        # Drain must not mask a real Dispatch heartbeat outage.
        fixture.data["control"]["metadata"]["mtw_native_heartbeat"] = (NOW - timedelta(hours=3)).isoformat()
        self.assertIn(("dev", "heartbeat_stale"), alerts())
        fixture.data["control"]["metadata"][health.WORK_WINDOW_KEY] = dict(
            state="armed", pause_at=(NOW + timedelta(hours=1)).isoformat())
        self.assertIn(("ci", "heartbeat_stale"), alerts())
        fixture.data["control"]["metadata"][health.WORK_WINDOW_KEY] = "invalid"
        self.assertIn(("ci", "heartbeat_stale"), alerts())

    def test_qa_handoff_staleness_blocks_and_deploy_timeout(self):
        import json
        from unittest.mock import Mock, patch
        import native_dispatch as nd
        import test_qa_paths as qa_fx

        fixture = fixtures.GeneralbotTests()
        fixture.setUp()
        fixture.state["qa_handoff_autopilot_id"] = "ap-qa_handoff"
        if not any(r.get("id") == "ap-qa_handoff" for r in fixture.data["rules"]["autopilots"]):
            fixture.data["rules"]["autopilots"].append(dict(id="ap-qa_handoff", status="active"))
        meta = fixture.data["control"]["metadata"]
        meta.update(
            mtw_native_heartbeat=NOW.isoformat(),
            mtw_native_qa_heartbeat=NOW.isoformat(),
            mtw_native_qa_handoff_heartbeat=(NOW - timedelta(minutes=20)).isoformat(),
            mtw_native_qa_handoff_health=json.dumps({
                "utc": NOW.isoformat(),
                "qa_gap_count": 5,
                "blocked": [{"id": "h1", "reason": "invalid_qa_retry:detail"}],
            }),
        )
        alerts = {(a["target"], a["code"]) for a in followup.diagnose(fixture.state, fixture.data, {}, NOW)["alerts"]}
        self.assertIn(("qa_handoff", "heartbeat_stale"), alerts)
        self.assertEqual(gb.recent_blocks(meta)["h1"]["code"], "invalid_qa_retry")
        self.assertEqual(gb.report(fixture.state, fixture.data, "overview", NOW)["qa_snapshot"]["qa_gap_count"], 5)

        plans = dict(qa_handoff=dict(data=dict(autopilot=dict(status="active"))))
        runs = dict(qa_handoff=[dict(id="r1", status="completed", created_at=(NOW - timedelta(hours=1)).isoformat())])
        summary = health.health_summary({}, plans, runs, meta, NOW)
        self.assertIn("missing_or_stale_heartbeat:qa_handoff", summary["blockers"])

        io = qa_fx.catalog([qa_fx.path()])
        io.config["qa_deploy_precheck"] = True
        io.add_issue("s1", creator_id=io.config["dispatcher_agent"], creator_type="agent",
                     title="mtw:[qa] gameplay-dialogue / default",
                     description=f"MTW_QA_SESSION {io.scope} n1\n- 功能 ID：`gameplay-dialogue`\n",
                     labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        notifier = Mock()
        notifier.notify.return_value = {"status": "sent"}
        with patch.object(nd.NativeDispatcher, "_verified_deployment", return_value=None):
            nd.NativeDispatcher(io.config, mode="qa_handoff", io=io, notifier=notifier).run()
            self.assertFalse(notifier.notify.called)
            io.now_dt += timedelta(minutes=91)
            nd.NativeDispatcher(io.config, mode="qa_handoff", io=io, notifier=notifier).run()
            self.assertTrue(notifier.notify.called)
            self.assertEqual(notifier.notify.call_args.kwargs["reason"], "qa_precheck_timeout")

    def test_inspect_samples_now_after_slow_snapshot_and_history_reads(self):
        from datetime import datetime, timezone
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        clock = [datetime(2026, 12, 22, 9, 14, 4, tzinfo=timezone.utc)]

        class AdvancingDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0] if tz is None else clock[0].astimezone(tz)

        state = {
            "owner": "u1",
            "control_issue": "ctrl-1",
            "project": "proj-1",
            "workspace": "ws-1",
            "repository": "github.com/org/repo",
            "branch": "dev",
            "agents": [
                {"agent_id": "a-dispatch", "agent_name": "mtw:Dispatch", "role": "Dispatchbot"},
                {"agent_id": "a-test", "agent_name": "mtw:Test", "role": "Testbot", "engine": "antigravity"},
            ],
            "test_git_authorization": {"publish": "allow"},
        }
        plans = {
            "dev": {"id": "ap-dev", "spec": {}, "data": {"autopilot": {"id": "ap-dev", "status": "active"}, "triggers": []}},
            "test": {"id": "ap-test", "spec": {}, "data": {"autopilot": {"id": "ap-test", "status": "active"}, "triggers": []}},
            "scan": {"id": None, "spec": {}, "data": None},
        }

        def fake_control_snapshot(*args, **kwargs):
            # Heartbeat lands after inspect() starts, before CONTROL is read.
            clock[0] = datetime(2026, 12, 22, 9, 14, 15, tzinfo=timezone.utc)
            meta = {
                "mtw_native_heartbeat": "2026-12-22T09:14:12Z",
                health.WORK_WINDOW_KEY: dict(state="armed", mode="drain", issue_ids=["i1"]),
            }
            return meta, {"instructions": "MTW_NATIVE_DISPATCH_GUARDS 1"}

        def fake_read_histories(*args, **kwargs):
            # Testbot run finishes after inspect() starts, before history pagination completes.
            clock[0] = datetime(2026, 12, 22, 9, 14, 30, tzinfo=timezone.utc)
            return {
                "dev": [
                    {"id": "d1", "status": "completed", "created_at": "2026-12-22T09:08:48Z", "completed_at": "2026-12-22T09:09:44Z"},
                    {"id": "d2", "status": "completed", "created_at": "2026-12-22T09:13:33Z", "completed_at": "2026-12-22T09:14:23Z"},
                ],
                "test": [
                    {"id": "t1", "status": "completed", "created_at": "2026-12-22T09:13:18Z", "completed_at": "2026-12-22T09:14:05Z"},
                ],
            }

        with (
            TemporaryDirectory() as tmp,
            patch.object(health, "datetime", AdvancingDateTime),
            patch.object(health, "native_state", return_value=state),
            patch.object(health, "check_scope"),
            patch.object(health, "cli", return_value={"id": "u1"}),
            patch.object(health, "native_agents", return_value=state["agents"]),
            patch.object(health, "control_snapshot", side_effect=fake_control_snapshot),
            patch.object(health, "plan_rules", side_effect=lambda *a, **kw: copy.deepcopy(plans)),
            patch.object(health, "read_histories", side_effect=fake_read_histories),
        ):
            summary = health.inspect(tmp)
        self.assertEqual(summary["blockers"], [])
        self.assertEqual(summary["status"], "active")
        self.assertEqual(summary["observed_at"], "2026-12-22T09:14:30+00:00")
        self.assertEqual(summary["lanes"]["dev"]["heartbeat_age_seconds"], 18.0)

        # A timestamp strictly in the future even after read_histories completes is still rejected.
        def future_snapshot(*args, **kwargs):
            clock[0] = datetime(2026, 12, 22, 9, 14, 15, tzinfo=timezone.utc)
            meta = {
                "mtw_native_heartbeat": "2026-12-22T09:15:00Z",
                health.WORK_WINDOW_KEY: dict(state="armed", mode="drain", issue_ids=["i1"]),
            }
            return meta, {"instructions": "MTW_NATIVE_DISPATCH_GUARDS 1"}

        clock[0] = datetime(2026, 12, 22, 9, 14, 4, tzinfo=timezone.utc)
        with (
            TemporaryDirectory() as tmp,
            patch.object(health, "datetime", AdvancingDateTime),
            patch.object(health, "native_state", return_value=state),
            patch.object(health, "check_scope"),
            patch.object(health, "cli", return_value={"id": "u1"}),
            patch.object(health, "native_agents", return_value=state["agents"]),
            patch.object(health, "control_snapshot", side_effect=future_snapshot),
            patch.object(health, "plan_rules", side_effect=lambda *a, **kw: copy.deepcopy(plans)),
            patch.object(health, "read_histories", side_effect=fake_read_histories),
        ):
            bad = health.inspect(tmp)
        self.assertIn("missing_or_stale_heartbeat:dev", bad["blockers"])

    def test_work_window_status_samples_now_after_history_reads(self):
        from datetime import datetime, timezone
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        import work_window

        clock = [datetime(2026, 12, 22, 9, 14, 4, tzinfo=timezone.utc)]

        class AdvancingDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock[0] if tz is None else clock[0].astimezone(tz)

        state = {
            "owner": "u1",
            "control_issue": "ctrl-1",
            "project": "proj-1",
            "workspace": "ws-1",
            "repository": "github.com/org/repo",
            "branch": "dev",
            "agents": [
                {"agent_id": "a-dispatch", "agent_name": "mtw:Dispatch", "role": "Dispatchbot"},
                {"agent_id": "a-test", "agent_name": "mtw:Test", "role": "Testbot", "engine": "antigravity"},
            ],
            "test_git_authorization": {"publish": "allow"},
        }
        plans = {
            "dev": {"id": "ap-dev", "spec": {}, "data": {"autopilot": {"id": "ap-dev", "status": "active"}, "triggers": []}},
            "test": {"id": "ap-test", "spec": {}, "data": {"autopilot": {"id": "ap-test", "status": "active"}, "triggers": []}},
            "scan": {"id": None, "spec": {}, "data": None},
        }

        def fake_control_snapshot(*args, **kwargs):
            clock[0] = datetime(2026, 12, 22, 9, 14, 15, tzinfo=timezone.utc)
            meta = {
                "mtw_native_heartbeat": "2026-12-22T09:14:12Z",
                health.WORK_WINDOW_KEY: dict(state="armed", mode="drain", issue_ids=["i1"]),
            }
            return meta, {"instructions": "MTW_NATIVE_DISPATCH_GUARDS 1\nMTW_NATIVE_WORK_WINDOW 2"}

        def fake_read_histories(*args, **kwargs):
            clock[0] = datetime(2026, 12, 22, 9, 14, 30, tzinfo=timezone.utc)
            return {
                "dev": [{"id": "d1", "status": "completed", "created_at": "2026-12-22T09:08:48Z", "completed_at": "2026-12-22T09:09:44Z"}],
                "test": [{"id": "t1", "status": "completed", "created_at": "2026-12-22T09:13:18Z", "completed_at": "2026-12-22T09:14:05Z"}],
            }

        with (
            TemporaryDirectory() as tmp,
            patch.object(work_window, "datetime", AdvancingDateTime),
            patch.object(health, "datetime", AdvancingDateTime),
            patch.object(work_window, "native_state", return_value=state),
            patch.object(work_window, "check_scope"),
            patch.object(work_window, "cli", return_value={"id": "u1"}),
            patch.object(work_window, "native_agents", return_value=state["agents"]),
            patch.object(work_window, "control_snapshot", side_effect=fake_control_snapshot),
            patch.object(work_window, "plan_rules", side_effect=lambda *a, **kw: copy.deepcopy(plans)),
            patch.object(work_window, "read_histories", side_effect=fake_read_histories),
            patch.object(work_window.queue_drain, "inventory", return_value={}),
        ):
            report = work_window.configure(tmp)
        self.assertEqual(report["status"], "active")


if __name__ == "__main__":
    unittest.main()
