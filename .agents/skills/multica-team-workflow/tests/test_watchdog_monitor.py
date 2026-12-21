import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_watchdog as watch
import test_native_dispatch as fixtures
import test_feishu_notify as feishu
import native_dispatch as nd


class WatchdogMonitor(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.alerts = Mock()
        self.alerts.notify.return_value = {"status": "sent"}

    def test_watchdog_does_not_send_or_dedupe_until_resume_wait_expires(self):
        import os
        from datetime import datetime, timezone
        from native_health import health_summary

        now = datetime(2026, 12, 21, 7, 47, tzinfo=timezone.utc)
        state = dict(fixtures.make_config(), owner="admin-1",
                     activation=dict(status="awaiting_run", window_resumed_at=now.isoformat(),
                                     window_resumed_rules={"dev": "dev-ap"}))
        plans = {"dev": dict(id="dev-ap", data=dict(autopilot=dict(status="active")))}
        rows = {"dev": [dict(id="held", status="completed", created_at="2026-12-21T07:44:48Z")]}
        checks = [health_summary(state, plans, rows, {}, now + timedelta(minutes=i)) for i in (2, 15)]
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", side_effect=checks),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            waiting = watch.check(self.home, apply=True)
            self.assertEqual(waiting["waiting_after_resume"], ["dev"])
            self.alerts.notify.assert_not_called()
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "dispatch_stalled")
            detail, = self.alerts.notify.call_args.kwargs["details"]
            self.assertIn("mtw:Dispatchbot派发Dev处理工单", detail)
            self.assertIn("心跳缺失", detail)
            self.assertIn("missing_or_stale_heartbeat:dev", detail)


    def test_scheduled_run_alert_explains_evidence_and_action(self):
        detail = watch.describe_blocker("scheduled_run_unverified:dev")
        self.assertIn("mtw:Dispatchbot派发Dev处理工单", detail)
        self.assertIn("无法匹配到有状态的 Run", detail)
        self.assertIn("触发时间", detail)
        self.assertIn("手动 Run 不能证明", detail)
        self.assertIn("scheduled_run_unverified:dev", detail)
        self.assertIn("未识别", watch.describe_blocker("new_blocker:dev"))


    def test_quota_not_deduplicated_by_heartbeat_warning(self):
        import os
        state = dict(fixtures.make_config(), owner="admin-1")
        server = feishu.FakeFeishuServer()
        notifier = feishu.NativeDispatchFeishuIntegrationTests()._make_notifier(self.home, server)
        health = dict(status="degraded", operator_hold=None, blockers=["missing_or_stale_heartbeat:test"])
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=notifier)):
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            health["blockers"].append("provider_quota:qa")
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            self.assertIn("provider_quota", str(server.requests[-1]))
            self.assertIn("ou_admin", str(server.requests[-1]))
            health["blockers"].append("provider_quota:dev")
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"skipped_dedupe": 1})
            self.assertEqual(len(server.requests), 2)


    def test_catalog_lag_gets_time_to_recover_without_hiding_other_failures(self):
        import os
        import time
        state = dict(fixtures.make_config(), owner="admin-1")
        health = dict(status="degraded", operator_hold=None, blockers=["scan_catalog:behind"])
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()
            health["blockers"].append("missing_or_stale_heartbeat:dev")
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["details"], [watch.describe_blocker("missing_or_stale_heartbeat:dev")])
            health["blockers"] = ["scan_catalog:behind"]
            path = self.home / "watchdog.json"
            record = json.loads(path.read_text(encoding="utf8"))
            record["catalog_behind_since"] = int(time.time()) - watch.CATALOG_LAG_GRACE_SECONDS
            path.write_text(json.dumps(record), encoding="utf8")
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["details"], [watch.describe_blocker("scan_catalog:behind")])
            health["blockers"] = []
            watch.check(self.home, apply=True)
            self.assertIsNone(json.loads(path.read_text(encoding="utf8"))["catalog_behind_since"])
            self.alerts.notify.reset_mock()
            health["blockers"] = ["scan_catalog:behind"]
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()


    def test_watchdog_followup_escalation_resolution_and_preview(self):
        import os
        state = dict(fixtures.make_config(), owner="admin")
        row = dict(id="bug", identifier="P-1", status="todo",
                   metadata=dict(mtw_native_scope=watch.scope_digest(state), mtw_ticket="ticket"),
                   labels=[{"name": nd.NEED_HUMAN_LABEL}])
        health = dict(status="paused", operator_hold="protection", blockers=[])
        path = self.home / "watchdog.json"
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={"bug": row}),
              patch.object(watch, "cli", return_value=[]),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            watch.check(self.home)
            self.assertFalse(path.exists())
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "protection_paused")
            saved = json.loads(path.read_text())
            saved["pending"]["bug"]["since"] -= 21600
            path.write_text(json.dumps(saved))
            health.update(status="active", operator_hold=None)
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "intervention_pending")
            row["labels"] = []
            self.alerts.notify.return_value = {"status": "failed"}
            watch.check(self.home, apply=True)
            self.assertIn("bug", json.loads(path.read_text())["pending"])
            self.alerts.notify.return_value = {"status": "sent"}
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "intervention_recovered")
            self.assertFalse(json.loads(path.read_text())["pending"])


    def test_ack_requires_current_issue_time_identity_and_human_comment(self):
        state = dict(owner="admin", tech_lead="lead")
        row = dict(author_type="member", author_id="lead", issue_id="i", content="/mtw ack",
                   created_at="1970-01-01T00:01:45Z")
        for diff in ({}, dict(author_id="other"), dict(issue_id="other"), dict(source_task_id="agent"),
                     dict(created_at="1970-01-01T00:00:01Z"), dict(content="ok")):
            with patch.object(watch, "cli", return_value=[dict(row, **diff)]):
                self.assertEqual(watch.acknowledged(state, "i", 100, 110), not diff)


