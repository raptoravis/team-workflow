import copy
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_health as health
from native import native_state
import test_native


class NativeHealth(unittest.TestCase):
    def test_receipt_one_second_after_unique_scheduled_run(self):
        trigger = dict(id="tr", autopilot_id="ap", last_fired_at="2026-12-21T10:31:00Z")
        run = dict(source="schedule", trigger_id="tr", autopilot_id="ap", status="completed",
                   triggered_at="2026-12-21T10:30:59Z")
        self.assertEqual(health.scheduled_status(trigger, [run]), "completed")
        for edit in (dict(source="manual"), dict(autopilot_id="other"), dict(trigger_id="other"),
                     dict(triggered_at="2026-12-21T10:30:58Z")):
            self.assertEqual(health.scheduled_status(trigger, [dict(run, **edit)]), "unknown")
        self.assertEqual(health.scheduled_status(trigger, [run, dict(run, status="failed")]), "unknown")

    def test_overdue_schedule_survives_manual_success_and_rearms_in_place(self):
        from native_autopilots import refresh_overdue_schedule
        now = datetime(2026, 12, 21, 6, tzinfo=timezone.utc)
        rule = dict(id="ap", status="active")
        spec = dict(title="日报", cron="0 10 * * *")
        trigger = dict(id="tr", autopilot_id="ap", kind="schedule", enabled=True, timezone="Asia/Shanghai",
                       cron_expression=spec["cron"], next_run_at="2026-12-21T02:00:00Z")
        detail = dict(autopilot=rule, triggers=[trigger])
        plans = dict(general_daily=dict(data=detail, spec=spec))
        runs = dict(general_daily=[dict(id="run", status="completed", source="manual", created_at=now.isoformat())])
        self.assertIn("schedule_overdue:general_daily", health.health_summary({}, plans, runs, {}, now)["blockers"])
        calls = []
        def api(*args):
            calls.append(args)
            if args[1] == "get":
                return dict(autopilot=rule, triggers=[dict(trigger, next_run_at="2026-12-22T02:00:00Z")])
        fresh = refresh_overdue_schedule(api, detail, spec, now)
        self.assertEqual(calls, [("autopilot", "trigger-update", "ap", "tr", "--cron", spec["cron"],
                                  "--timezone", "Asia/Shanghai"), ("autopilot", "get", "ap")])
        self.assertIs(refresh_overdue_schedule(api, fresh, spec, now), fresh)
        with self.assertRaises(ValueError):
            refresh_overdue_schedule(lambda *args: detail, detail, spec, now)
        with self.assertRaises(ValueError):
            refresh_overdue_schedule(api, detail, dict(spec, cron="* * * * *"), now)
        refresh_overdue_schedule(api, detail, dict(filters=[]), now)
        plans["general_daily"]["data"] = fresh
        fresh["triggers"][0]["last_fired_at"] = "2026-12-21T02:00:00Z"
        runs["general_daily"].append(dict(id="earlier", source="schedule", trigger_id="tr", autopilot_id="ap",
                                          status="failed", triggered_at="2026-12-21T02:00:00Z",
                                          created_at="2026-12-21T02:00:00Z"))
        check = health.health_summary({}, plans, runs, {}, now)
        self.assertIn("scheduled_run_failed:general_daily", check["blockers"])
        self.assertEqual(check["lanes"]["general_daily"]["scheduled_status"], "failed")
        rule["status"] = "paused"
        refresh_overdue_schedule(api, detail, spec, now)
        self.assertEqual(len(calls), 2)
        self.assertFalse(health.health_summary({}, plans, runs, {}, now)["blockers"])

    def summary(self, statuses=("active", "active"), histories=None, metadata=None):
        plans={lane:{"data":{"autopilot":{"status":status}}} for lane,status in zip(("qa","dev"),statuses)}
        return health.health_summary({},plans,histories or {"qa":[],"dev":[]},metadata or {},datetime(2026,12,16,tzinfo=timezone.utc))

    def test_current_pause_and_failure_override_stale_active_flag(self):
        failed=dict(id="1",created_at="2026-12-15T23:00:00Z",status="failed",failure_reason="You have hit your usage limit")
        result=self.summary(("paused","paused"),{"qa":[],"dev":[failed]},dict(mtw_native_activation="active"))
        self.assertEqual(result["status"],"paused")
        self.assertIn("provider_quota:dev",result["blockers"])
        self.assertNotIn("missing_or_stale_heartbeat:dev",result["blockers"])

    def test_pending_does_not_hide_quota_but_later_success_clears_it(self):
        self.assertTrue(health.quota_failure("provider quota exhausted"))
        self.assertTrue(health.quota_failure("RESOURCE_EXHAUSTED"))
        failed=dict(id="1",created_at="2026-12-15T20:00:00Z",status="failed",failure_reason="usage limit")
        running=dict(id="2",created_at="2026-12-15T21:00:00Z",status="running")
        rows={"qa":[],"dev":[running,failed]}
        self.assertIn("provider_quota:dev",self.summary(histories=rows)["blockers"])
        for status in ('skipped','cancelled','canceled'):
            rows['dev'].append(dict(id='skip-'+status,created_at='2026-12-15T21:30:00Z',status=status))
            self.assertIn('provider_quota:dev',self.summary(histories=rows)['blockers'])
        rows["dev"].append(dict(id="3",created_at="2026-12-15T22:00:00Z",status="completed"))
        self.assertNotIn("provider_quota:dev",self.summary(histories=rows)["blockers"])

    def test_only_strictly_later_success_clears_quota_across_timezones(self):
        failure = dict(id="quota", status="failed", created_at="2026-12-15T12:00:00.500Z",
                       failure_reason="quota exhausted")
        success = dict(id="success", status="completed", created_at="2026-12-15T20:00:00+08:00")
        rows = {"dev": [success, failure], "qa": []}
        self.assertIn("provider_quota:dev", self.summary(histories=rows)["blockers"])
        success["created_at"] = "2026-12-15T20:00:00.500+08:00"
        self.assertIn("provider_quota:dev", self.summary(histories=rows)["blockers"])
        success["created_at"] = "2026-12-15T20:00:00.501+08:00"
        self.assertNotIn("provider_quota:dev", self.summary(histories=rows)["blockers"])

    def test_backlog_and_invalid_or_stale_heartbeat_are_reported(self):
        rows={"qa":[],"dev":[dict(id=str(i),created_at="2026-12-15T23:00:00Z",status="running") for i in range(7)]}
        result=self.summary(histories=rows,metadata=dict(mtw_native_heartbeat="invalid"))
        self.assertEqual(result["status"],"degraded")
        self.assertIn("dispatch_backlog",result["blockers"])
        self.assertIn("missing_or_stale_heartbeat:dev",result["blockers"])

    def test_scan_has_a_separate_heartbeat_and_does_not_inflate_dispatch_backlog(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {lane:dict(data=dict(autopilot=dict(status="active"))) for lane in ("dev", "qa", "scan")}
        runs = {
            "dev": [dict(id=f"dev-{i}", created_at=now.isoformat(), status="running") for i in range(3)]
                   + [dict(id="dev-prior", created_at="2026-12-15T23:55:00Z", status="completed")],
            "qa": [dict(id=f"qa-{i}", created_at=now.isoformat(), status="running") for i in range(3)]
                  + [dict(id="qa-prior", created_at="2026-12-15T23:55:00Z", status="completed")],
            "scan": [dict(id="scan", created_at=now.isoformat(), status="running"),
                     dict(id="scan-prior", created_at="2026-12-15T23:55:00Z", status="completed")],
        }
        meta = dict(mtw_native_heartbeat=now.isoformat(), mtw_native_qa_heartbeat=now.isoformat())
        result = health.health_summary({}, plans, runs, meta, now)
        self.assertEqual(result["blockers"], ["missing_or_stale_heartbeat:scan"])
        denied = {"scan_git_authorization": {"publish": "deny"}}
        self.assertEqual(health.health_summary(denied, plans, runs, meta, now)["blockers"], [])
        meta["mtw_native_scan_heartbeat"] = now.isoformat()
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "active")

    def test_testbot_drain_uses_run_freshness_without_faking_publication(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {k: dict(data=dict(autopilot=dict(status="active"))) for k in ("scan", "test")}
        old = "2026-12-15T20:00:00Z"
        runs = {k: [dict(id="old", created_at=old, status="completed"),
                    dict(id="new", created_at="2026-12-15T23:59:00Z", status="completed")] for k in plans}
        for meta in (
            {health.WORK_WINDOW_KEY: dict(state="armed", mode="drain", issue_ids=["one"])},
            {health.WORK_WINDOW_KEY: dict(state="armed", pause_at="2026-12-16T08:00:00+08:00")},
            {"mtw_native_drain_closing": "pending"},
        ):
            with self.subTest(meta=meta):
                result = health.health_summary({}, plans, runs, dict(meta, mtw_native_test_heartbeat=old), now)
                self.assertEqual(result["blockers"], ["missing_or_stale_heartbeat:scan"])
                self.assertEqual(result["lanes"]["test"]["heartbeat"], old)
                self.assertEqual(result["lanes"]["test"]["heartbeat_age_seconds"], 14400)
        for window in (None, dict(state="armed", pause_at="2026-12-16T00:00:01Z"), "invalid"):
            result = health.health_summary({}, plans, runs, {health.WORK_WINDOW_KEY: window}, now)
            self.assertIn("missing_or_stale_heartbeat:test", result["blockers"])

    def test_testbot_drain_still_reports_missing_stalled_and_failed_runs(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {"test": dict(data=dict(autopilot=dict(status="active")))}
        meta = {health.WORK_WINDOW_KEY: dict(state="armed", mode="drain", issue_ids=[])}
        recent = dict(id="ok", created_at="2026-12-15T22:30:00Z", status="completed")
        failed = dict(id="failed", created_at=now.isoformat(), status="failed", failure_reason="error")
        for rows, blockers in (
            ([recent], []),
            ([], ["awaiting_completed_run:test"]),
            ([dict(recent, created_at="2026-12-15T22:29:59Z")], ["stale_completed_run:test"]),
            ([recent, failed], ["latest_run_failed:test"]),
            ([recent, dict(failed, failure_reason="provider quota exhausted")], ["provider_quota:test"]),
        ):
            with self.subTest(rows=rows):
                result = health.health_summary({}, plans, {"test": rows}, meta, now)
                self.assertEqual(result["blockers"], blockers)

    def test_ci_has_its_own_heartbeat_and_shares_dispatch_capacity(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {k:dict(data=dict(autopilot=dict(status="active"))) for k in ("dev","qa","ci")}
        runs = {k:[dict(id=k, created_at=now.isoformat(), status="running"),
                   dict(id=k+"-done", created_at="2026-12-15T23:58:00Z", status="completed")] for k in plans}
        meta = dict(mtw_native_heartbeat=now.isoformat(), mtw_native_qa_heartbeat=now.isoformat())
        # One active run per Dispatch lane (total 3 <= 6) must not false-trigger backlog protection.
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["blockers"],
                         ["missing_or_stale_heartbeat:ci"])
        runs["dev"].extend(dict(id=f"dev-extra-{i}", created_at=now.isoformat(), status="running") for i in range(4))
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["blockers"],
                         ["missing_or_stale_heartbeat:ci", "dispatch_backlog"])
        meta["mtw_native_ci_heartbeat"] = now.isoformat()
        runs["ci"].pop(0)
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "active")

    def test_heartbeat_staleness_thresholds_match_dev_5m_and_ci_20m_schedules(self):
        now = datetime(2026, 12, 16, 1, 0, 0, tzinfo=timezone.utc)
        plans = {k: dict(data=dict(autopilot=dict(status="active"))) for k in ("dev", "ci")}
        runs = {k: [dict(id=k + "-done", created_at="2026-12-15T23:00:00Z", status="completed")] for k in plans}
        meta = dict(mtw_native_heartbeat="2026-12-16T00:45:01Z", mtw_native_ci_heartbeat="2026-12-16T00:00:01Z")
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["blockers"], [])
        stale = dict(mtw_native_heartbeat="2026-12-16T00:44:59Z", mtw_native_ci_heartbeat="2026-12-15T23:59:59Z")
        self.assertEqual(set(health.health_summary({}, plans, runs, stale, now)["blockers"]),
                         {"missing_or_stale_heartbeat:dev", "missing_or_stale_heartbeat:ci"})

    def test_resume_grace_is_scoped_and_does_not_mask_other_failures(self):
        now = datetime(2026, 12, 21, 8, tzinfo=timezone.utc)
        plans = {k: dict(id=k, data=dict(autopilot=dict(status="active"))) for k in ("dev", "qa")}
        old = "2026-12-21T05:00:00Z"
        rows = {k: [dict(id="old", status="completed", created_at=old)] for k in plans}
        meta = dict(mtw_native_heartbeat=old, mtw_native_qa_heartbeat=old,
                    mtw_native_work_window=dict(state="armed", mode="drain", issue_ids=[], armed_at=now.isoformat()))
        activation = dict(status="awaiting_run", window_resumed_at="2026-12-21T15:55:00+08:00",
                          window_resumed_rules={"dev": "dev"})

        def observe(**changes):
            return health.health_summary(dict(activation=dict(activation, **changes)), plans, rows, meta, now)

        self.assertEqual(observe()["blockers"], ["missing_or_stale_heartbeat:qa"])
        for changes in (dict(window_resumed_rules={"dev": "replaced"}), dict(window_resumed_rules=None),
                        dict(status="paused"), dict(window_resumed_at="bad"),
                        dict(window_resumed_at="2026-12-21T08:01:00Z"), dict(window_resumed_at="2026-12-21T07:59:00")):
            with self.subTest(changes=changes):
                self.assertIn("missing_or_stale_heartbeat:dev", observe(**changes)["blockers"])
        for stamp in ("bad", "2026-12-21T08:00:01Z", "2026-12-21T04:59:59Z"):
            meta["mtw_native_heartbeat"] = stamp
            self.assertIn("missing_or_stale_heartbeat:dev", observe()["blockers"])
        del meta["mtw_native_heartbeat"]
        self.assertEqual(observe()["waiting_after_resume"], ["dev"])
        rows["dev"].extend(dict(id=str(i), status="running", created_at=now.isoformat()) for i in range(7))
        failure = dict(id="fail", status="failed", failure_reason="error", created_at=now.isoformat())
        rows["dev"].append(failure)
        self.assertEqual(observe()["blockers"],
                         ["latest_run_failed:dev", "missing_or_stale_heartbeat:qa", "dispatch_backlog"])
        failure["failure_reason"] = "provider quota exhausted"
        self.assertIn("provider_quota:dev", observe()["blockers"])
        self.assertEqual(observe()["status"], "degraded")

    def test_resumed_drain_testbot_waits_only_until_run_freshness_deadline(self):
        now = datetime(2026, 12, 21, 8, tzinfo=timezone.utc)
        plans = dict(test=dict(id="test", data=dict(autopilot=dict(status="active"))))
        rows = dict(test=[dict(id="old", status="completed", created_at="2026-12-21T05:00:00Z")])
        meta = dict(mtw_native_work_window=dict(state="armed", mode="drain", issue_ids=[]))
        state = dict(activation=dict(status="awaiting_run", window_resumed_at="2026-12-21T06:30:01Z",
                                     window_resumed_rules={"test": "test"}))
        self.assertEqual(health.health_summary(state, plans, rows, meta, now)["blockers"], [])
        self.assertEqual(health.health_summary(state, plans, rows, meta, now.replace(second=1))["blockers"],
                         ["stale_completed_run:test"])

    def test_new_rules_cannot_reuse_heartbeats_from_previous_admin(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        plans = {lane:dict(data=dict(autopilot=dict(id="new-"+lane, status="active")))
                 for lane in ("dev", "qa", "scan")}
        runs = {lane:[] for lane in plans}
        meta = dict.fromkeys(("mtw_native_heartbeat", "mtw_native_qa_heartbeat", "mtw_native_scan_heartbeat"),
                             "2026-12-15T23:58:00Z")
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "degraded")
        for lane in plans:
            runs[lane].append(dict(id=lane, created_at="2026-12-15T23:59:00Z", status="completed"))
        summary = health.health_summary({}, plans, runs, meta, now)
        self.assertEqual(set(summary["blockers"]), {"missing_or_stale_heartbeat:"+lane for lane in plans})
        meta.update(mtw_native_heartbeat=now.isoformat(), mtw_native_qa_heartbeat=now.isoformat())
        denied = {"scan_git_authorization": {"publish": "deny"}}
        self.assertEqual(health.health_summary(denied, plans, runs, meta, now)["status"], "active")
        runs["scan"].clear()
        self.assertEqual(health.health_summary(denied, plans, runs, meta, now)["status"], "degraded")
        meta["mtw_native_scan_heartbeat"] = now.isoformat()
        runs["scan"].append(dict(id="new", created_at=now.isoformat(), status="completed"))
        self.assertEqual(health.health_summary({}, plans, runs, meta, now)["status"], "active")

    def fixture(self):
        case=test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.install()
        return case

    def test_hold_only_pauses_and_persists_with_no_fake_heartbeat(self):
        case=self.fixture()
        before=copy.deepcopy(case.issues['control']['metadata'])
        agents=copy.deepcopy(case.agents)
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            preview=health.inspect(case.home,hold=True)
            self.assertTrue(preview['pause_requested'])
            self.assertNotIn('operator_hold',native_state(case.home))
            result=health.inspect(case.home,hold=True,apply=True)
        self.assertEqual(result['status'],'paused')
        self.assertEqual(native_state(case.home)['operator_hold'],'optimization')
        self.assertEqual(case.issues['control']['metadata']['mtw_native_operator_hold'],'optimization')
        self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})
        self.assertEqual(case.agents,agents)
        self.assertEqual(case.issues['control']['metadata'],dict(before,mtw_native_operator_hold='optimization',mtw_native_activation='paused'))

    def test_retired_ci_does_not_require_a_separate_run(self):
        case = self.fixture()
        case.add_legacy_ci()
        case.install()
        def api(*a):
            if a[:2] == ("autopilot","runs"):
                return dict(runs=[],total=0)
            return case.remote(*a)
        with patch.object(health, "check_scope"),patch.object(health, "cli", side_effect=api):
            self.assertEqual(set(health.inspect(case.home)["lanes"]), {"dev","qa","qa_handoff","scan"})

    def test_protect_without_quota_or_backlog_does_not_pause_or_change_cache(self):
        case=self.fixture()
        before=(case.home/'native.json').read_bytes()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            result=health.inspect(case.home,protect=True,apply=True)
        self.assertFalse(result['pause_requested'])
        self.assertEqual((case.home/'native.json').read_bytes(),before)
        self.assertEqual({x['status'] for x in case.autos.values()},{'active'})

    def test_quota_protection_pauses_both_without_resuming_existing_manual_pause(self):
        case=self.fixture()
        case.autos['qa-ap']['status']='paused'
        def api(*a):
            if a[:2]==('autopilot','runs'):
                return {'runs':[dict(id='run-'+a[2],autopilot_id=a[2],created_at='2026-12-16T00:00:00Z',status='failed',failure_reason='usage limit')],'total':1}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            result=health.inspect(case.home,protect=True,apply=True)
        self.assertEqual(result['status'],'paused')
        self.assertEqual(native_state(case.home)['pause_protection']['paused_here'],['native-ap', 'qa-handoff-ap', 'scan-ap'])
        self.assertEqual(native_state(case.home)['activation']['paused_qa_handoff_autopilot_id'], 'qa-handoff-ap')
        self.assertEqual(native_state(case.home)['activation']['paused_scan_autopilot_id'], 'scan-ap')
        self.assertNotIn('paused_ci_autopilot_id', native_state(case.home)['activation'])
        self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})

    def test_hold_is_remote_before_first_pause_even_when_response_is_lost(self):
        case=self.fixture()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            result=case.remote(*a)
            if a[:2]==('autopilot','update') and '--status' in a:
                self.assertEqual(case.issues['control']['metadata']['mtw_native_operator_hold'],'optimization')
                raise RuntimeError('pause response lost')
            return result
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            with self.assertRaisesRegex(RuntimeError,'response lost'):
                health.inspect(case.home,hold=True,apply=True)
        self.assertEqual(native_state(case.home)['operator_hold'],'optimization')
        self.assertNotIn('mtw_native_heartbeat',case.issues['control']['metadata'])

    def test_protection_overrides_interrupted_update_resume_intent(self):
        case=self.fixture()
        state=native_state(case.home)
        state['paused_for_update_ids']=['native-ap','qa-ap']
        from resources import save
        save(case.home/'native.json',state)
        def api(*a):
            if a[:2]==('autopilot','runs'):
                return {'runs':[dict(id='run-'+a[2],autopilot_id=a[2],created_at='2026-12-16T00:00:00Z',status='failed',failure_reason='usage limit')],'total':1}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            health.inspect(case.home,protect=True,apply=True)
        self.assertEqual(native_state(case.home)['activation']['status'],'quota_blocked')
        self.assertEqual(native_state(case.home)['operator_hold'],'protection')
        self.assertNotIn('paused_for_update_ids',native_state(case.home))
        case.install()
        self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})

    def test_incomplete_history_or_changed_identity_prevents_protection_write(self):
        case=self.fixture()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 1}
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            with self.assertRaisesRegex(ValueError,'Incomplete'):
                health.inspect(case.home,hold=True,apply=True)
        self.assertEqual({x['status'] for x in case.autos.values()},{'active'})
        next(a for a in case.agents if a["id"] == "dispatch")['owner_id']='other'
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            with self.assertRaisesRegex(ValueError,'identity changed'):
                health.inspect(case.home,hold=True,apply=True)

    def recovery_api(self, case, runs=None):
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                rows = (runs or {}).get(a[2], [])
                return dict(runs=rows, total=len(rows))
            if a[:3] == ("issue", "metadata", "delete"):
                case.issues[a[3]]["metadata"].pop(a[a.index("--key")+1], None)
                return {}
            return case.remote(*a)
        self.enterContext(patch.object(health, "check_scope"))
        return api

    def test_watchdog_resumes_only_confirmed_backlog_rules(self):
        import json
        case = self.fixture()
        for rule in case.autos.values():
            rule["status"] = "paused"
        state = native_state(case.home)
        record = dict(scope=health.scope_digest(state), id="generation", kind="backlog", phase="paused",
                      paused=["native-ap"])
        meta = case.issues["control"]["metadata"]
        meta.update(mtw_native_operator_hold="protection", mtw_native_protection=json.dumps(record))
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, recover_backlog=True, apply=True)
            self.assertTrue(all(rule["status"] == "paused" for rule in case.autos.values()))
            health.save(case.home / "backlog-pause.json", record)
            health.inspect(case.home, recover_backlog=True, apply=True)
            self.assertEqual(case.autos["native-ap"]["status"], "active")
            self.assertEqual(case.autos["qa-ap"]["status"], "paused")
            self.assertNotIn("mtw_native_operator_hold", meta)
            self.assertNotIn("mtw_native_protection", meta)

    def test_scheduled_recovery_uses_task_session_and_witnessed_rules_only(self):
        import json
        import watchdog_identity
        case = self.fixture()
        for rule in case.autos.values():
            rule["status"] = "paused"
        state = native_state(case.home)
        binding = dict(scope=health.scope_digest(state), owner=state["owner"], control_issue="control",
                       rules=watchdog_identity.pinned_rules(state))
        record = dict(scope=binding["scope"], id="generation", kind="backlog", phase="paused", paused=["native-ap"])
        meta = case.issues["control"]["metadata"]
        meta.update(mtw_native_operator_hold="protection", mtw_native_protection=json.dumps(record))
        health.save(case.home / "backlog-pause.json", record)
        base = self.recovery_api(case)
        def api(*args):
            self.assertNotEqual(args[:2], ("user", "profile"))
            return base(*args)
        with (patch.object(health, "cli", side_effect=api),
              patch.object(watchdog_identity, "authorize", return_value=(binding, "run", "task")),
              patch.object(watchdog_identity, "verify", return_value="run") as verify):
            with self.assertRaises(ValueError):
                health.inspect(case.home, scheduled=True, apply=True, unhold=True, resume=True)
            result = health.inspect(case.home, scheduled=True, apply=True, recover_backlog=True,
                                    retire_quota_receipts=True)
            self.assertEqual(result["resumed_here"], ["native-ap"])
            self.assertGreaterEqual(verify.call_count, 4)
            self.assertEqual(case.autos["qa-ap"]["status"], "paused")
            self.assertNotIn("mtw_native_operator_hold", meta)
            self.assertNotIn("mtw_native_protection", meta)

    def test_watchdog_retries_interrupted_quota_cleanup_without_touching_rules(self):
        import json
        from datetime import timedelta
        import native_watchdog as watchdog
        case = self.fixture()
        state = native_state(case.home)
        meta = case.issues["control"]["metadata"]
        now = datetime.now(timezone.utc)
        def ago(minutes):
            return (now - timedelta(minutes=minutes)).isoformat()
        record = dict(scope=health.scope_digest(state), id="quota-1", kind="quota",
                      phase="paused", paused=["native-ap", "scan-ap"], since=ago(30))
        receipt = json.dumps(record)
        meta.update(mtw_native_activation="active", mtw_native_protection=receipt,
                    mtw_native_heartbeat=ago(1),
                    mtw_native_work_window=json.dumps(dict(state="armed", mode="drain", issue_ids=["i"])))
        runs = {"native-ap": [dict(id="d", autopilot_id="native-ap", created_at=ago(2), status="completed")]}
        base = self.recovery_api(case, runs)
        deletes = []
        def api(*args):
            if args[:3] == ("issue", "metadata", "delete"):
                deletes.append(args)
            return base(*args)
        case.calls.clear()
        self.enterContext(patch.object(health, "cli", side_effect=api))
        self.enterContext(patch.object(health, "catalog_summary", return_value={"status": "behind"}))
        self.enterContext(patch.object(watchdog, "inventory", return_value={}))
        self.enterContext(patch.object(watchdog.FeishuNotifier, "from_cache_dir", return_value=None))
        self.enterContext(patch.dict("os.environ", MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""))
        with self.assertRaisesRegex(ValueError, "independent apply"):
            health.inspect(case.home, retire_quota_receipts=True)
        watchdog.check(case.home, apply=True, recover=True)
        self.assertFalse(deletes)
        for change in (dict(mtw_native_activation="awaiting_run"), dict(mtw_native_heartbeat=ago(25)),
                       dict(mtw_native_operator_hold="protection"), dict(mtw_native_maintenance="handoff-only"),
                       dict(mtw_native_work_window=json.dumps(dict(state="paused"))),
                       *(dict(mtw_native_protection=json.dumps(dict(record, **edit))) for edit in
                         (dict(kind="backlog"), dict(since=ago(1)), dict(since="invalid"), dict(since=None)))):
            with self.subTest(change=change), patch.dict(meta, change):
                self.assertFalse(health.inspect(case.home, apply=True, retire_quota_receipts=True)["quota_receipt_retired"])
        with patch.dict(case.autos["scan-ap"], status="paused"):
            health.inspect(case.home, apply=True, retire_quota_receipts=True)
        with patch.dict(runs["native-ap"][0], created_at=ago(45)):
            # A new heartbeat alone cannot establish a completed post-pause Run.
            health.inspect(case.home, apply=True, retire_quota_receipts=True)
        with patch.dict(runs, {"scan-ap": [dict(id="s", autopilot_id="scan-ap", created_at=ago(3), status="failed",
                                                 failure_reason="usage limit")]}):
            health.inspect(case.home, apply=True, retire_quota_receipts=True)
        self.assertFalse(deletes)
        def interrupted(*args):
            if args[:3] == ("issue", "metadata", "delete"):
                raise RuntimeError("cleanup interrupted")
            return base(*args)
        with patch.object(health, "cli", side_effect=interrupted), self.assertRaisesRegex(RuntimeError, "interrupted"):
            watchdog.check(case.home, apply=True, retire_quota_receipts=True)
        self.assertEqual(meta["mtw_native_protection"], receipt)
        before = dict(meta)
        before.pop("mtw_native_protection")
        result = watchdog.check(case.home, apply=True, recover=True, retire_quota_receipts=True)
        self.assertTrue(result["quota_receipt_retired"])
        self.assertIn("scan_catalog:behind", result["blockers"])
        self.assertEqual(meta, before)
        self.assertFalse(watchdog.check(case.home, apply=True, retire_quota_receipts=True)["quota_receipt_retired"])
        self.assertEqual(deletes, [("issue", "metadata", "delete", "control", "--key", "mtw_native_protection")])
        self.assertFalse(any(c[:2] in (("autopilot", "trigger"), ("autopilot", "update")) for c in case.calls))

    def test_resume_reconciles_previous_quota_receipt_without_restarting_rules(self):
        import json
        case = self.fixture()
        state = native_state(case.home)
        meta = case.issues["control"]["metadata"]
        record = dict(scope=health.scope_digest(state), id="old", kind="quota", phase="paused",
                      paused=["native-ap", "scan-ap"])
        meta.update(mtw_native_activation="active", mtw_native_protection=json.dumps(record))
        case.calls.clear()
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, unhold=True, resume=True)
            self.assertIn("mtw_native_protection", meta)
            case.autos["native-ap"]["status"] = "paused"
            health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertIn("mtw_native_protection", meta)
            case.autos["native-ap"]["status"] = "active"
            result = health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertNotIn("mtw_native_protection", meta)
            self.assertEqual(result["resumed_here"], [])
            self.assertFalse(any(c[:2] in (("autopilot", "trigger"), ("autopilot", "update")) for c in case.calls))

    def test_quota_receipt_cleanup_preserves_unverified_or_replaced_protection(self):
        import json
        case = self.fixture()
        state = native_state(case.home)
        meta = case.issues["control"]["metadata"]
        record = dict(scope=health.scope_digest(state), id="original", kind="quota",
                      phase="paused", paused=["scan-ap"])
        receipt = json.dumps(record)
        meta["mtw_native_activation"] = "active"
        base = self.recovery_api(case)

        def no_delete(*args):
            self.assertNotEqual(args[:3], ("issue", "metadata", "delete"))
            return base(*args)

        for change in (dict(scope="other"), dict(phase="prepared"), dict(kind="backlog"),
                       dict(paused=["unknown"]), dict(paused=["scan-ap", "scan-ap"]), dict(id="")):
            with self.subTest(change=change):
                raw = json.dumps(dict(record, **change))
                meta["mtw_native_protection"] = raw
                health.retire_resumed_protection(case.home, state, no_delete, raw)
        for change in (dict(mtw_native_operator_hold="protection"), dict(mtw_native_maintenance="handoff-only"),
                       dict(mtw_admin_transfer="pending"), dict(mtw_native_activation="paused"),
                       dict(mtw_native_protection=json.dumps(dict(record, id="new")))):
            meta["mtw_native_protection"] = receipt
            with self.subTest(change=change), patch.dict(meta, change):
                health.retire_resumed_protection(case.home, state, no_delete, receipt)

        def lost(*args):
            return {} if args[:3] == ("issue", "metadata", "delete") else base(*args)
        with self.assertRaisesRegex(ValueError, "removal was not confirmed"):
            health.retire_resumed_protection(case.home, state, lost, receipt)

    def test_resume_preserves_manual_pause_across_hold_retry_and_upgrade(self):
        case = self.fixture()
        case.autos["qa-ap"]["status"] = "paused"
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, hold=True, apply=True)
            health.inspect(case.home, hold=True, apply=True)
            case.install()
            result = health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual(set(result["resumed_here"]), {"native-ap", "qa-handoff-ap", "scan-ap"})
            self.assertEqual(case.autos["qa-ap"]["status"], "paused")
            self.assertEqual(result["lanes"]["qa"]["status"], "paused")
            self.assertEqual(result["status"], "degraded")
            self.assertIn("awaiting_completed_run:dev", result["blockers"])
            self.assertNotIn("pause_protection", native_state(case.home))
            case.autos["native-ap"]["status"] = "paused"
            health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual(case.autos["native-ap"]["status"], "paused")

    def test_partial_resume_keeps_other_lanes_paused(self):
        case = self.fixture()
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, hold=True, apply=True)
            state = native_state(case.home)
            plans = health.plan_rules(case.home, state, state, health.cli)
            def identity():
                return case.issues["control"]["metadata"]
            with self.assertRaisesRegex(ValueError, "not part"):
                health.release_hold(case.home, state, plans, identity, True, only_ids={"unrelated"})
            _, _, resumed = health.release_hold(case.home, state, plans, identity, True,
                                                only_ids={"qa-ap", "qa-handoff-ap"})
            self.assertEqual(set(resumed), {"qa-ap", "qa-handoff-ap"})
            self.assertEqual(case.autos["native-ap"]["status"], "paused")
            self.assertEqual(case.autos["scan-ap"]["status"], "paused")
            self.assertNotIn("mtw_native_operator_hold", identity())

    def test_resume_requires_success_after_quota_even_if_latest_failure_changed(self):
        case = self.fixture()
        runs = {}
        with patch.object(health, "cli", side_effect=self.recovery_api(case, runs)):
            health.inspect(case.home, hold=True, apply=True)
            def run(hour, status, reason=None):
                return dict(id=str(hour), autopilot_id="qa-ap", created_at=f"2026-12-16T{hour:02d}:00:00Z",
                            status=status, failure_reason=reason)
            runs["qa-ap"] = [run(3, "failed", "network error"), run(1, "completed"), run(2, "failed", "usage limit")]
            report = health.inspect(case.home, protect=True)
            self.assertTrue(report["pause_requested"])
            self.assertEqual(report["lanes"]["qa"]["latest_error"], "network error")
            self.assertIn("provider_quota:qa", report["blockers"])
            with self.assertRaisesRegex(ValueError, "quota_blocked"):
                health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])
            self.assertEqual({ap["status"] for ap in case.autos.values()}, {"paused"})
            runs["qa-ap"].extend([run(4, "completed"), run(5, "failed", "network error")])
            report = health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertNotIn("provider_quota:qa", report["blockers"])
            self.assertIn("latest_run_failed:qa", report["blockers"])
            self.assertEqual(set(report["resumed_here"]), set(case.autos))

    def test_resume_rejects_schedule_drift_before_enabling_any_rule(self):
        case = self.fixture()
        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            health.inspect(case.home, hold=True, apply=True)
            original, = case.triggers["qa-ap"]
            for triggers in ([], [original, dict(original, id="extra")], [dict(original, enabled=False)],
                             [dict(original, kind="webhook")], [dict(original, timezone="UTC")],
                             [dict(original, cron_expression="* * * * *")]):
                with self.subTest(triggers=triggers):
                    case.triggers["qa-ap"] = triggers
                    case.calls.clear()
                    with self.assertRaisesRegex(ValueError, "trigger changed"):
                        health.inspect(case.home, unhold=True, resume=True, apply=True)
                    self.assertFalse(any(a[:2] == ("autopilot", "update") for a in case.calls))
                    self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])

    def test_trigger_change_during_resume_rolls_back_activation(self):
        case = self.fixture()
        base = self.recovery_api(case)
        def api(*a):
            response = base(*a)
            if a[:3] == ("autopilot", "update", "qa-ap") and a[-1] == "active":
                case.triggers["qa-ap"][0]["enabled"] = False
            return response
        with patch.object(health, "cli", side_effect=api):
            health.inspect(case.home, hold=True, apply=True)
            with self.assertRaisesRegex(ValueError, "trigger changed"):
                health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual({ap["status"] for ap in case.autos.values()}, {"paused"})
            self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])

    def test_resume_rolls_back_lost_update_and_lost_hold_deletion(self):
        case = self.fixture()
        base = self.recovery_api(case)
        meta = case.issues["control"]["metadata"]
        failure = None
        def api(*a):
            nonlocal failure
            if a[:2] == ("autopilot", "update") and a[-1] == "active":
                self.assertEqual(meta.get("mtw_native_operator_hold"), "optimization")
            result = base(*a)
            if a[:3] == failure:
                failure = None
                raise RuntimeError("response lost")
            return result
        with patch.object(health, "cli", side_effect=api):
            health.inspect(case.home, hold=True, apply=True)
            for failure in (("autopilot", "update", "qa-ap"), ("issue", "metadata", "delete")):
                with self.assertRaisesRegex(RuntimeError, "response lost"):
                    health.inspect(case.home, unhold=True, resume=True, apply=True)
                self.assertEqual({r["status"] for r in case.autos.values()}, {"paused"})
                self.assertEqual(meta["mtw_native_operator_hold"], "optimization")
                self.assertEqual(meta["mtw_native_activation"], "paused")
                self.assertEqual(native_state(case.home)["operator_hold"], "optimization")
            health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertEqual({r["status"] for r in case.autos.values()}, {"active"})

    def test_hold_and_live_quota_both_require_explicit_wizard_recovery(self):
        case = self.fixture()
        case.autos["native-ap"]["status"] = "paused"
        runs = {}
        with patch.object(health, "cli", side_effect=self.recovery_api(case, runs)):
            health.inspect(case.home, hold=True, apply=True)
            runs["qa-ap"] = [dict(id="r", autopilot_id="qa-ap", created_at="2026-12-16T00:00:00Z",
                                  status="failed", failure_reason="usage limit")]
            with self.assertRaisesRegex(ValueError, "quota_blocked"):
                health.inspect(case.home, unhold=True, resume=True, apply=True)
            self.assertIn("mtw_native_operator_hold", case.issues["control"]["metadata"])
            health.inspect(case.home, hold=True, apply=True)
            self.assertEqual(native_state(case.home)["activation"]["status"], "quota_blocked")
            health.inspect(case.home, unhold=True, apply=True)
            case.args.resume_native = True
            case.install()
            self.assertEqual(case.autos["native-ap"]["status"], "paused")
            self.assertEqual(case.autos["qa-ap"]["status"], "active")

    def test_unhold_clears_hold_and_optional_resume_respects_quota_block(self):
        case=self.fixture()
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return {"runs": [], "total": 0}
            if a[:3]==('issue','metadata','delete'):
                case.issues[a[3]]['metadata'].pop(a[a.index('--key')+1], None)
                return case.issues[a[3]]['metadata']
            return case.remote(*a)
        with patch.object(health,'check_scope'),patch.object(health,'cli',side_effect=api):
            health.inspect(case.home,hold=True,apply=True)
            preview=health.inspect(case.home,unhold=True,resume=True,apply=False)
            self.assertTrue(preview['unhold_requested'])
            self.assertTrue(preview['resume_requested'])
            self.assertEqual(preview['operator_hold'],'optimization')
            self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})
            # --unhold --apply clears hold without auto-enabling automations.
            cleared=health.inspect(case.home,unhold=True,apply=True)
            self.assertIsNone(cleared['operator_hold'])
            self.assertNotIn('operator_hold',native_state(case.home))
            self.assertNotIn('mtw_native_operator_hold',case.issues['control']['metadata'])
            self.assertEqual({x['status'] for x in case.autos.values()},{'paused'})
            # Separate explicit resume re-establishes the guard for the recorded rules.
            resumed=health.inspect(case.home,unhold=True,resume=True,apply=True)
            self.assertIsNone(resumed['operator_hold'])
            self.assertEqual({x['status'] for x in case.autos.values()},{'active'})
            self.assertEqual(case.issues['control']['metadata']['mtw_native_activation'],'awaiting_run')
            # Refuses --resume when quota_blocked.
            state=native_state(case.home)
            state['activation']={'status':'quota_blocked'}
            from resources import save
            save(case.home/'native.json',state)
            with self.assertRaisesRegex(ValueError,'quota_blocked'):
                health.inspect(case.home,unhold=True,resume=True,apply=True)

    def test_inspect_uses_local_ref_fallback_for_unfetched_remote_commits(self):
        import json
        from feature_catalog import catalog_path
        from native_contract import scope_digest
        import setup_workflow as setup

        case = test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        origin = case.root / "origin.git"
        local = case.root / "local-repo"
        branch = case.team["branch"]
        setup.git(case.root, "init", "--bare", "-b", branch, str(origin))
        setup.git(case.root, "clone", str(origin), str(local))
        setup.git(local, "config", "user.name", "Fixture")
        setup.git(local, "config", "user.email", "fixture@example.invalid")
        setup.git(local, "config", "commit.gpgsign", "false")
        (local / "app.txt").write_text("v1", encoding="utf-8")
        setup.git(local, "add", "app.txt")
        setup.git(local, "commit", "-m", "feat: v1")
        setup.git(local, "push", "origin", f"HEAD:refs/heads/{branch}")
        setup.git(local, "fetch", "origin", branch)
        case.repo = local
        case.team["repo_dir"] = str(local)
        case.team["repository"] = setup.repository_id(local)
        for worker, role in zip(case.workers, setup.ROLES):
            worker["instructions"] = (
                "MTW_NATIVE_WORKER 1\nMTW_NATIVE_LABEL_PREFIX mtw:\nMTW_NATIVE_ISSUE_WORKTREE 1\n"
                "MTW_NATIVE_PRECOMMIT 2\nMTW_NATIVE_CI_POLICY 1\nMTW_NATIVE_MERGE_SLOT 1\nMTW_VERIFY_MERGE allow\n"
                + setup.scope_marker(case.team, worker["name"], role)
            )
        case.agents = copy.deepcopy(case.workers)
        case.install()

        state = native_state(case.home)
        base = setup.git(local, "rev-parse", f"refs/remotes/origin/{branch}")

        path = catalog_path(state)
        data = dict(
            format="mtw-features-v1",
            scope=scope_digest(state),
            head=base,
            repository=state["repository"],
            branch=branch,
            categories={"core": [dict(id="v1", name="V1", change="init", commit=base, focus="check")]},
        )
        target = local / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data), encoding="utf-8")
        setup.git(local, "add", "--", path)
        setup.git(local, "commit", "-m", "docs(mtw): catalog", "--", path)
        setup.git(local, "push", "origin", f"HEAD:refs/heads/{branch}")
        setup.git(local, "fetch", "origin", branch)

        # Push a new product commit from another clone without fetching into local repo_dir.
        other = case.root / "other"
        setup.git(case.root, "clone", str(origin), str(other))
        setup.git(other, "config", "user.name", "Other")
        setup.git(other, "config", "user.email", "other@example.invalid")
        setup.git(other, "config", "commit.gpgsign", "false")
        (other / "app.txt").write_text("v2", encoding="utf-8")
        setup.git(other, "add", "app.txt")
        setup.git(other, "commit", "-m", "feat: v2")
        setup.git(other, "push", "origin", f"HEAD:refs/heads/{branch}")
        remote_sha = setup.git(other, "rev-parse", "HEAD")

        with patch.object(health, "cli", side_effect=self.recovery_api(case)):
            result = health.inspect(case.home)
        self.assertEqual(result["lanes"]["scan"]["catalog"]["status"], "behind")
        self.assertEqual(result["lanes"]["scan"]["catalog"]["tip"], remote_sha)
        self.assertIn("scan_catalog:behind", result["blockers"])
        self.assertNotIn("scan_catalog:unverified", result["blockers"])

        import watchdog_identity
        with (patch.object(health, "cli", side_effect=self.recovery_api(case)),
              patch.object(watchdog_identity, "authorize", return_value=({"owner": state["owner"]}, "wd-run", "wd-task")),
              patch.object(health, "catalog_summary", wraps=health.catalog_summary) as wrapped):
            scheduled = health.inspect(case.home, scheduled=True, apply=True)
        wrapped.assert_called_once_with(state, allow_local_ref=True, github_fallback=True)
        self.assertEqual(scheduled["lanes"]["scan"]["catalog"]["status"], "behind")
        self.assertIn("scan_catalog:behind", scheduled["blockers"])
        self.assertNotIn("scan_catalog:unverified", scheduled["blockers"])
