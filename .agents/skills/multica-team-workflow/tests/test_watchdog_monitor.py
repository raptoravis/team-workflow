import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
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
            self.assertIn("mtw:Dispatchbot统一派发工单", detail)
            self.assertIn("心跳缺失", detail)
            self.assertIn("missing_or_stale_heartbeat:dev", detail)


    def test_scheduled_run_alert_explains_evidence_and_action(self):
        detail = watch.describe_blocker("scheduled_run_unverified:dev")
        self.assertIn("mtw:Dispatchbot统一派发工单", detail)
        self.assertIn("无法匹配到有状态的 Run", detail)
        self.assertIn("触发时间", detail)
        self.assertIn("手动 Run 不能证明", detail)
        self.assertIn("scheduled_run_unverified:dev", detail)
        self.assertIn("未识别", watch.describe_blocker("new_blocker:dev"))

    def test_completed_dispatch_error_only_informs_existing_heartbeat_alert(self):
        from datetime import datetime, timezone
        from native_health import health_summary
        now = datetime(2026, 12, 29, 10, 40, tzinfo=timezone.utc)
        state = dict(fixtures.make_config(), owner="admin-1")
        plans = {"dev": dict(id="dev-ap", data=dict(autopilot=dict(status="active")))}
        row = dict(id="dispatch", status="completed", created_at="2026-12-29T10:35:00Z",
                   completed_at="2026-12-29T10:36:00Z")
        for code, hint in (("issue_metadata_capacity", "8 KB"), ("server_unreachable", "网络"),
                           ("write_not_confirmed", "回读结果不一致"), ("unauthorized", "访问被拒绝")):
            error = f"MTW_DISPATCH_ERROR mode=dev exit=1 reason={code}\nsecret-canary"
            row["result"] = {"output": error}
            healthy = health_summary(state, plans, {"dev": [row]}, {"mtw_native_heartbeat": row["created_at"]}, now)
            self.assertFalse(healthy["blockers"])
            stale = health_summary(state, plans, {"dev": [row]}, {}, now)
            detail = watch.describe_blocker("missing_or_stale_heartbeat:dev", stale["lanes"]["dev"])
            self.assertIn(hint, detail)
            self.assertNotIn("secret-canary", str(stale))
            self.assertNotIn("secret-canary", detail)
            self.assertIn(hint, watch.classify_failure_reason(error))
            self.assertEqual(watch.is_transient_network_blocker("missing_or_stale_heartbeat:dev", stale),
                             code == "server_unreachable")


    def test_quota_not_deduplicated_by_heartbeat_warning(self):
        import os
        state = dict(fixtures.make_config(), owner="admin-1")
        server = feishu.FakeFeishuServer()
        notifier = feishu.NativeDispatchFeishuIntegrationTests()._make_notifier(self.home, server)
        health = dict(status="degraded", operator_hold=None, blockers=["missing_or_stale_heartbeat:dev"])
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


    def test_catalog_lag_stays_local_without_hiding_core_failures(self):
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
            record["catalog_behind_since"] = int(time.time()) - 86400
            path.write_text(json.dumps(record), encoding="utf8")
            self.alerts.notify.reset_mock()
            report = watch.check(self.home, apply=True)
            self.assertEqual(report["suppressed_blockers"], ["scan_catalog:behind"])
            self.alerts.notify.assert_not_called()
            health["blockers"] = []
            watch.check(self.home, apply=True)
            self.assertIsNone(json.loads(path.read_text(encoding="utf8"))["catalog_behind_since"])
            self.alerts.notify.reset_mock()
            health["blockers"] = ["scan_catalog:behind"]
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()


    def test_watchdog_tracks_labels_without_reminders_or_resolution_posts(self):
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
            self.alerts.notify.reset_mock()
            saved = json.loads(path.read_text())
            saved["pending"]["bug"]["since"] -= 86401
            path.write_text(json.dumps(saved))
            row["metadata"][nd.NOTICE_KEY] = json.dumps(dict(ticket="ticket", reason="qa_reported_human"))
            for hold in ("manual", None):
                health.update(status="active", operator_hold=hold)
                self.assertEqual(watch.check(self.home, apply=True)["pending"], 1)
                self.alerts.notify.assert_not_called()
            row["labels"] = []
            self.assertEqual(watch.check(self.home, apply=True)["pending"], 0)
            self.alerts.notify.assert_not_called()
            self.assertFalse(json.loads(path.read_text())["pending"])


    def test_ack_requires_current_issue_time_identity_and_human_comment(self):
        state = dict(owner="admin", tech_lead="lead")
        row = dict(author_type="member", author_id="lead", issue_id="i", content="/mtw ack",
                   created_at="1970-01-01T00:01:45Z")
        for diff in ({}, dict(author_id="other"), dict(issue_id="other"), dict(source_task_id="agent"),
                     dict(created_at="1970-01-01T00:00:01Z"), dict(content="ok")):
            with patch.object(watch, "cli", return_value=[dict(row, **diff)]):
                self.assertEqual(watch.acknowledged(state, "i", 100, 110), not diff)

    def test_classify_failure_reason_categorizes_safely_without_leaking_raw_text(self):
        eof_err = (
            'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo?token=secret123": '
            "EOF; agy stderr: error: Eligibility check failed"
        )
        cat = watch.classify_failure_reason(eof_err)
        self.assertEqual(cat, "Runtime 资格校验时网络中断（EOF/超时）")
        self.assertNotIn("secret123", cat)
        self.assertEqual(watch.classify_failure_reason("dial tcp 1.2.3.4:443: i/o timeout"), "网络或上游连接中断（EOF/超时/5xx）")
        self.assertEqual(watch.classify_failure_reason("HTTP 502 Bad Gateway"), "网络或上游连接中断（EOF/超时/5xx）")
        self.assertEqual(watch.classify_failure_reason("HTTP 429 Too Many Requests"), "上游频率限制（429）")
        self.assertEqual(watch.classify_failure_reason("oauth invalid_grant for user@example.com"), "Runtime 认证或权限校验失败")
        self.assertEqual(watch.classify_failure_reason("runtime offline on host"), "Runtime 不可用或进程异常退出")
        self.assertEqual(watch.classify_failure_reason("MTW_DISPATCH_ERROR RuntimeError"), "调度脚本执行异常")
        self.assertIsNone(watch.classify_failure_reason("generic error id-401502"))
        self.assertIsNone(watch.classify_failure_reason("thereof something"))
        self.assertIsNone(watch.classify_failure_reason(None))

    def test_high_freq_single_run_failure_is_debounced_until_second_failure_and_recovers(self):
        import os
        state = dict(fixtures.make_config(), owner="admin-1")
        raw_err = "agent offline: process exited with token=secret"
        health = dict(
            status="degraded",
            operator_hold=None,
            blockers=["latest_run_failed:dev"],
            lanes={"dev": dict(consecutive_failures=1, consecutive_scheduled_failures=1, latest_error=raw_err)},
        )
        path = self.home / "watchdog.json"
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            # 1st transient failure on high-freq lane: recorded as suppressed, no Feishu alert.
            first = watch.check(self.home, apply=True)
            self.assertEqual(first["suppressed_blockers"], ["latest_run_failed:dev"])
            self.assertEqual(first["blockers"], ["latest_run_failed:dev"])
            self.alerts.notify.assert_not_called()
            self.assertIsNone(json.loads(path.read_text(encoding="utf8"))["active_stalled"])

            # If it self-heals after 1 failure, no spurious recovery notice is sent either.
            health["blockers"] = []
            health["status"] = "active"
            health["lanes"]["dev"]["consecutive_failures"] = 0
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()

            # 2 consecutive failures DO alert with safe classification and count (never raw secret).
            health["blockers"] = ["latest_run_failed:dev"]
            health["status"] = "degraded"
            health["lanes"]["dev"]["consecutive_failures"] = 2
            second = watch.check(self.home, apply=True)
            self.assertEqual(second["notices"], {"sent": 1})
            self.assertNotIn("suppressed_blockers", second)
            kwargs = self.alerts.notify.call_args.kwargs
            self.assertEqual(kwargs["reason"], "dispatch_stalled")
            detail, = kwargs["details"]
            self.assertIn("已连续失败 2 次", detail)
            self.assertIn("Runtime 不可用或进程异常退出", detail)
            self.assertNotIn("secret", detail)
            self.assertIsNotNone(json.loads(path.read_text(encoding="utf8"))["active_stalled"])

            # Recovery clears the alert locally without posting a second card.
            health["blockers"] = []
            health["status"] = "active"
            health["lanes"]["dev"]["consecutive_failures"] = 0
            self.alerts.notify.reset_mock()
            recovered = watch.check(self.home, apply=True)
            self.assertEqual(recovered["notices"], {})
            self.alerts.notify.assert_not_called()
            self.assertIsNone(json.loads(path.read_text(encoding="utf8"))["active_stalled"])

            # Subsequent healthy checks stay silent.
            self.alerts.notify.reset_mock()
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()

    def test_transient_network_failure_gets_grace_then_alerts_and_self_heal_is_silent(self):
        import os
        import time
        state = dict(fixtures.make_config(), owner="admin-1")
        eof_err = 'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF'
        health = dict(
            status="degraded", operator_hold=None,
            blockers=["latest_run_failed:dev", "missing_or_stale_heartbeat:dev"],
            lanes={"dev": dict(consecutive_failures=5, latest_error=eof_err, heartbeat_state="stale",
                               heartbeat_age_seconds=960, stale_after_seconds=900)},
        )
        path = self.home / "watchdog.json"
        self.assertTrue(watch.is_transient_network_blocker("latest_run_failed:dev", health))
        self.assertFalse(watch.is_transient_network_blocker("latest_run_failed:general_daily", health))
        self.assertFalse(watch.is_transient_network_blocker("provider_quota:dev", health))
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            # Network-class failure: held back during the grace window, even with 5 consecutive failures.
            # All network-class blockers on the same lane share one per-lane grace start.
            first = watch.check(self.home, apply=True)
            self.assertEqual(sorted(first["suppressed_blockers"]),
                             ["latest_run_failed:dev", "missing_or_stale_heartbeat:dev"])
            self.alerts.notify.assert_not_called()
            self.assertEqual(set(json.loads(path.read_text(encoding="utf8"))["transient_network_since"]), {"dev"})

            # Self-heals within the grace window: nothing was alerted, so no recovery notice either.
            health["blockers"] = []
            health["status"] = "active"
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()
            self.assertEqual(json.loads(path.read_text(encoding="utf8"))["transient_network_since"], {})

            # Persisting past the grace window escalates both blockers together in ONE alert (no second alert 10m later).
            health["blockers"] = ["latest_run_failed:dev"]
            health["status"] = "degraded"
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()
            record = json.loads(path.read_text(encoding="utf8"))
            record["transient_network_since"]["dev"] = (
                int(time.time()) - watch.TRANSIENT_NETWORK_GRACE_SECONDS)
            path.write_text(json.dumps(record), encoding="utf8")
            health["blockers"] = ["latest_run_failed:dev", "missing_or_stale_heartbeat:dev"]
            result = watch.check(self.home, apply=True)
            self.assertEqual(result["notices"], {"sent": 1})
            self.assertNotIn("suppressed_blockers", result)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "dispatch_stalled")
            self.assertEqual(len(self.alerts.notify.call_args.kwargs["details"]), 2)

            # A non-network failure on the same lane is never held back, AND if a subsequent run hits a network
            # EOF error while the lane is still stalled, watchdog must NOT emit a false dispatch_recovered notice.
            self.alerts.notify.reset_mock()
            health["blockers"] = ["latest_run_failed:dev"]
            health["lanes"]["dev"]["latest_error"] = "agent offline"
            path.unlink()
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "dispatch_stalled")
            self.alerts.notify.reset_mock()
            health["lanes"]["dev"]["latest_error"] = eof_err
            still_stalled = watch.check(self.home, apply=True)
            self.assertNotIn("suppressed_blockers", still_stalled)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "dispatch_stalled")
            self.assertIsNotNone(json.loads(path.read_text(encoding="utf8"))["active_stalled"])

    def test_low_freq_and_quota_and_scheduled_run_failure_policies(self):
        import os
        state = dict(fixtures.make_config(), owner="admin-1")
        # Report delivery failures stay local. They are not a core dispatch outage.
        health_daily = dict(
            status="degraded",
            operator_hold=None,
            blockers=["latest_run_failed:general_daily"],
            lanes={"general_daily": dict(consecutive_failures=1, latest_error="HTTP 502 Bad Gateway")},
        )
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health_daily),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            res = watch.check(self.home, apply=True)
            self.assertEqual(res["notices"], {})
            self.assertEqual(res["suppressed_blockers"], ["latest_run_failed:general_daily"])
            self.alerts.notify.assert_not_called()

        # High-frequency scheduled_run_failed is debounced on 1st failure, alerts on 2nd.
        self.alerts.notify.reset_mock()
        health_sched = dict(
            status="degraded",
            operator_hold=None,
            blockers=["scheduled_run_failed:qa"],
            lanes={"qa": dict(consecutive_failures=0, consecutive_scheduled_failures=1, latest_error=None)},
        )
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health_sched),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            self.assertEqual(watch.check(self.home, apply=True)["suppressed_blockers"], ["scheduled_run_failed:qa"])
            self.alerts.notify.assert_not_called()
            health_sched["lanes"]["qa"]["consecutive_scheduled_failures"] = 2
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            self.assertIn("已连续失败 2 次", self.alerts.notify.call_args.kwargs["details"][0])

    def test_dispatch_recovered_feishu_card_renders_cleanly(self):
        import feishu_notify as fn
        card = fn.build_card(
            event_type="recovered",
            repository="github.com/org/repo",
            branch="dev",
            reason="dispatch_recovered",
            mentions=[],
            unmapped_names=[],
            details=[watch.describe_recovered_blocker("latest_run_failed:dev")],
        )
        self.assertEqual(card["header"]["template"], "green")
        body = card["elements"][0]["content"]
        self.assertIn("健康检查告警项已恢复正常", body)
        self.assertIn("此前巡检告警的异常项已恢复正常", body)
        self.assertIn("mtw:Dispatchbot统一派发工单", body)

    def test_testbot_stale_heartbeat_keeps_local_diagnostics_without_auxiliary_card(self):
        import os
        from datetime import datetime, timezone
        import feishu_notify as fn
        from native_health import health_summary

        now = datetime(2026, 12, 23, 3, 50, 0, tzinfo=timezone.utc)
        state = dict(fixtures.make_config(), owner="admin-1")
        plans = {"test": dict(id="ap-test", data=dict(autopilot=dict(status="active")))}
        rows = {
            "test": [
                dict(id="01a29bd8-1111", status="completed", created_at="2026-12-22T03:43:00Z", completed_at="2026-12-22T03:52:45Z"),
                dict(
                    id="01a2a0c7-e0af",
                    status="completed",
                    created_at="2026-12-23T02:43:03Z",
                    completed_at="2026-12-23T02:53:56Z",
                    result={"output": "Failed to resolve import \"@noble/hashes/sha2\"; secret=top_secret_token"},
                ),
                dict(
                    id="01a2a0fe-cd66",
                    status="completed",
                    created_at="2026-12-23T03:43:03Z",
                    completed_at="2026-12-23T03:44:11Z",
                    result={"output": "publisher_plan.py 返回 {\"action\": \"wait_deployment\"}，token=should_not_leak"},
                ),
            ]
        }
        health = health_summary(state, plans, rows, {"mtw_native_test_heartbeat": "2026-12-22T03:52:45Z"}, now)
        test_lane = health["lanes"]["test"]
        self.assertEqual(health["blockers"], ["missing_or_stale_heartbeat:test"])
        self.assertEqual(test_lane["heartbeat_state"], "stale")
        self.assertEqual(test_lane["latest_completed_hint"], "wait_deployment")
        self.assertEqual(test_lane["recent_blocker_hint"], {"hint": "env_dependency_missing", "run_id": "01a2a0c7-e0af"})

        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            result = watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()
            self.assertEqual(result["suppressed_blockers"], health["blockers"])
            detail = watch.describe_blocker(health["blockers"][0], test_lane)
            self.assertIn("心跳已过期", detail)
            self.assertIn("阈值 6 小时", detail)
            self.assertIn("调度与 Runtime 正常", detail)
            self.assertIn("01a2a0fe", detail)
            self.assertIn("wait_deployment", detail)
            self.assertIn("01a2a0c7", detail)
            self.assertIn("依赖未同步", detail)
            self.assertNotIn("top_secret_token", detail)
            self.assertNotIn("should_not_leak", detail)

        card = fn.build_card(
            event_type="system_block",
            repository="github.com/org/repo",
            branch="dev",
            reason="auxiliary_stalled",
            mentions=[],
            unmapped_names=[],
            details=[detail],
        )
        self.assertEqual(card["header"]["template"], "orange")
        self.assertIn("主派单正常", card["header"]["title"]["content"])
        self.assertIn("主开发/派单链路未受影响", card["elements"][0]["content"])

    def test_heartbeat_blocker_distinguishes_states_and_running_or_old_runs(self):
        # Pending/running Run
        running_detail = watch.describe_blocker("missing_or_stale_heartbeat:dev", {
            "heartbeat": "2026-12-23T03:00:00Z",
            "heartbeat_age_seconds": 1800,
            "heartbeat_state": "stale",
            "stale_after_seconds": 900,
            "pending_or_running": 1,
            "latest_status": "running",
            "latest_run_id": "run-12345678-abcd",
        })
        self.assertIn("心跳已过期", running_detail)
        self.assertIn("已滞后 30 分钟", running_detail)
        self.assertIn("阈值 15 分钟", running_detail)
        self.assertIn("1 个未结束 Run", running_detail)
        self.assertIn("run-1234", running_detail)

        # Unmatched historical heartbeat
        unmatched = watch.describe_blocker("missing_or_stale_heartbeat:scan", {
            "heartbeat": "2026-12-20T00:00:00Z",
            "heartbeat_age_seconds": None,
            "heartbeat_state": "unmatched",
            "stale_after_seconds": 5400,
            "pending_or_running": 0,
            "latest_status": "completed",
            "latest_run_id": "run-scan1234",
            "latest_completed_run_id": "run-scan1234",
            "latest_completed_at": "2026-12-23T03:40:00Z",
            "latest_completed_age_seconds": 600,
            "latest_completed_hint": "preflight_failed",
        })
        self.assertIn("历史规则遗留", unmatched)
        self.assertIn("publisher_check", unmatched)

        # Invalid & future heartbeats
        self.assertIn("格式无效", watch.describe_blocker("missing_or_stale_heartbeat:dev", {
            "heartbeat": "not-a-date", "heartbeat_state": "invalid", "pending_or_running": 0,
        }))
        self.assertIn("时钟偏移", watch.describe_blocker("missing_or_stale_heartbeat:dev", {
            "heartbeat": "2099-01-01T00:00:00Z", "heartbeat_state": "future", "pending_or_running": 0,
        }))

        # Mixed core + auxiliary blockers keep red dispatch_stalled
        import os
        state = dict(fixtures.make_config(), owner="admin-1")
        mixed_health = dict(status="degraded", operator_hold=None,
                            blockers=["missing_or_stale_heartbeat:dev", "missing_or_stale_heartbeat:test"])
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=mixed_health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "dispatch_stalled")
            first = self.alerts.notify.call_args.kwargs
            self.assertNotIn("heartbeat:test", str(first))
            mixed_health["blockers"] = ["missing_or_stale_heartbeat:dev"]
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs, first)

    def test_auxiliary_failures_always_stay_local_even_with_legacy_tracking(self):
        import os
        import time
        state = dict(fixtures.make_config(), owner="admin-1")

        blockers = ["missing_or_stale_heartbeat:scan", "latest_run_failed:test", "provider_quota:general_daily",
                    "schedule_overdue:general_patrol", "provider_quota:scan", "scan_catalog:missing"]
        health = dict(status="degraded", operator_hold=None, blockers=blockers)
        old = int(time.time()) - 86400
        path = self.home / "watchdog.json"
        path.write_text(json.dumps(dict(scope=watch.scope_digest(state),
                                        active_stalled=dict(since=old, blockers=blockers),
                                        aux_heartbeat_since={blockers[0]: old})), encoding="utf8")
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            report = watch.check(self.home, apply=True)
            self.assertEqual(report["suppressed_blockers"], blockers)
            self.assertEqual(report["blockers"], blockers)
            self.alerts.notify.assert_not_called()
            saved = json.loads(path.read_text(encoding="utf8"))
            self.assertIsNone(saved["active_stalled"])
            self.assertEqual(saved["aux_heartbeat_since"][blockers[0]], old)
            health["blockers"].append("provider_quota:dev")
            watch.check(self.home, apply=True)
            kwargs = self.alerts.notify.call_args.kwargs
            self.assertEqual(kwargs["reason"], "provider_quota")
            self.assertEqual(kwargs["details"][0], "受影响的自动化：dev")

    def test_invalid_general_config_keeps_watchdog_and_base_channel_running(self):
        import os
        import io
        import feishu_notify as fn

        state = dict(fixtures.make_config(), owner="admin-1", tech_lead="admin-1",
                     agents=[dict(role="Generalbot", agent_name="mtw:General-test")])
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf8")
        (self.home / fn.FEISHU_CONFIG_FILENAME).write_text(json.dumps(dict(
            mode="webhook", webhook=dict(url="https://open.feishu.cn/open-apis/bot/v2/hook/test"),
            members={"admin-1": "ou_admin"})), encoding="utf8")
        health = dict(status="degraded", operator_hold=None, blockers=["missing_or_stale_heartbeat:dev"])
        server = feishu.FakeFeishuServer()
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch, "cli", return_value=[]),
              patch.object(fn, "_default_http_post", side_effect=server.post),
              patch("sys.stderr", new_callable=io.StringIO) as stderr):
            path = self.home / fn.GENERAL_FEISHU_CONFIG_FILENAME
            path.write_text("{", encoding="utf8")
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            path.write_text('{"mode":"invalid-private-value"}', encoding="utf8")
            self.assertEqual(fn.FeishuNotifier.from_cache_dir(self.home).sender_source, "feishu")
            self.assertIn(path.name, stderr.getvalue())
            self.assertNotIn("invalid-private-value", stderr.getvalue())
        self.assertTrue((self.home / "watchdog.json").exists())
        self.assertEqual(len(server.requests), 1)
        self.assertIn("/hook/test", server.requests[0]["url"])

    def test_watchdog_protection_uses_general_feishu_app_and_ignores_resolved_issue(self):
        import os
        import time
        import feishu_notify as fn

        state = dict(
            fixtures.make_config(),
            owner="uid-li",
            tech_lead="uid-li",
            agents=[
                {"role": "Issuebot", "agent_name": "mtw:Issue-u", "agent_id": "ag-i"},
                {"role": "Generalbot", "agent_name": "mtw:General-u", "agent_id": "ag-g"},
            ],
        )
        scope = watch.scope_digest(state)
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf-8")
        (self.home / fn.FEISHU_CONFIG_FILENAME).write_text(json.dumps({
            "enabled": True,
            "mode": "app",
            "app": {"app_id": "cli_issue", "app_secret": "sec_issue", "chat_id": "oc_1"},
            "members": {"uid-li": {"name": "李勇刚", "open_id": "ou_li_issue"}},
            "multica_app_url": "https://yunxing.ccwu.cc",
        }), encoding="utf-8")
        (self.home / fn.GENERAL_FEISHU_CONFIG_FILENAME).write_text(json.dumps({
            "enabled": True,
            "mode": "app",
            "app": {
                "app_id": "cli_general",
                "app_secret": "sec_general",
                "chat_id": "oc_1",
                "receive_id_type": "chat_id",
                "base_url": "https://open.feishu.cn",
            },
        }), encoding="utf-8")
        (self.home / "watchdog.json").write_text(json.dumps({
            "scope": scope,
            "pending": {"iss-31": {"ticket": "t-1", "since": int(time.time()) - 600}},
        }), encoding="utf-8")

        row = {
            "id": "iss-31",
            "identifier": "DOKI-31",
            "title": "mtw:[bug] [P1] Creator 422 i18n",
            "status": "todo",
            "labels": [],
            "metadata": {"mtw_native_scope": scope, "mtw_ticket": "t-1"},
        }
        health = dict(status="paused", operator_hold="protection", blockers=[])
        sent_messages = []

        def fake_post(url, payload, headers=None, timeout=15):
            if url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
                return 200, {"code": 0, "tenant_access_token": f"tok-{payload['app_id']}", "expire": 7200}
            if "/open-apis/im/v1/messages" in url:
                sent_messages.append((dict(headers or {}), payload))
                return 200, {"code": 0, "data": {"message_id": "om_wd_1"}}
            raise AssertionError(f"Unexpected POST: {url}")

        def fake_get(url, headers=None, timeout=15):
            if "/open-apis/bot/v3/info" in url:
                return 200, {"code": 0, "bot": {"app_name": "mtw:General-u"}}
            if "/open-apis/im/v1/chats/oc_1/members" in url:
                return 200, {"code": 0, "data": {"items": [{"name": "李勇刚", "member_id": "ou_li_general"}], "has_more": False}}
            raise AssertionError(f"Unexpected GET: {url}")

        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={"iss-31": row}),
              patch.object(watch, "cli", return_value=[]),
              patch.object(fn, "_default_http_post", side_effect=fake_post),
              patch.object(fn, "_default_http_get", side_effect=fake_get)):
            report = watch.check(self.home, apply=True)

        self.assertEqual(report["notices"], {"sent": 1})
        self.assertEqual(len(sent_messages), 1)
        hdrs, payload = sent_messages[0]
        self.assertEqual(hdrs["Authorization"], "Bearer tok-cli_general")
        card = json.loads(payload["content"])
        self.assertIn("系统异常", card["header"]["title"]["content"])
        md = card["elements"][0]["content"]
        self.assertIn('<at id="ou_li_general"></at>', md)
        self.assertNotIn("ou_li_issue", md)
        self.assertIn("保护暂停", md)
        self.assertNotIn("DOKI-31", md)
        self.assertEqual(report["pending"], 0)


