"""Tests for work_window.py and watchdog.py: schedule, --drain settlement, deferred reporting, and auto-resume."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from contracts import LABEL_NEED_HUMAN, STAGE_TODO, TYPE_BUG
from feishu_notify import default_config, save_feishu_config
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, seed_installation
from health import check_health
from state_store import load_ledger, load_runtime_state, save_ledger, save_runtime_state
from watchdog import describe_blocker, main as watchdog_main, run_watchdog
from work_window import configure_work_window, tick_work_window


class WorkWindowTests(unittest.TestCase):
    def _setup_env(self, tmp: Path):
        _, repo, state = create_test_repo(tmp)
        seed_installation(state, repo)
        gh = FakeGitHubClient()
        orca = FakeOrcaClient(repo_path=str(repo))
        # Seed managed automations: dispatch, qa (pausable) + general_daily, watchdog (exempt)
        a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
        a_qa = orca.automations_create(name="otw:demo:default:qa", prompt="q")
        a_daily = orca.automations_create(name="otw:demo:default:general-daily", prompt="daily")
        a_wd = orca.automations_create(name="otw:demo:default:watchdog", prompt="wd")
        ledger = load_ledger(state)
        ledger["automations"] = {
            "dispatch": a_disp["id"],
            "qa": a_qa["id"],
            "general_daily": a_daily["id"],
            "watchdog": a_wd["id"],
        }
        save_ledger(state, ledger)
        # Enable Orca Bot Feishu relay to verify work_window alerts fire.
        fcfg = default_config()
        fcfg["enabled"] = True
        fcfg["mode"] = "orca_bot"
        fcfg["orca_bot"]["bot_name"] = "空明"
        save_feishu_config(state, fcfg)
        return state, gh, orca, a_disp["id"], a_qa["id"], a_daily["id"], a_wd["id"]

    def test_drain_locks_batch_and_auto_pauses_preserving_daily_and_watchdog(self):
        with tempfile.TemporaryDirectory() as td:
            state, gh, orca, a_disp, a_qa, a_daily, a_wd = self._setup_env(Path(td))
            i1 = gh.create_issue(title="otw:[bug] active", body="b", labels=[TYPE_BUG, STAGE_TODO])
            i2 = gh.create_issue(title="otw:[bug] human", body="b", labels=[TYPE_BUG, STAGE_TODO, LABEL_NEED_HUMAN])
            now = datetime(2026, 12, 22, 8, 0, 0, tzinfo=timezone.utc)  # 16:00 Shanghai

            # Preview drain does not write
            prev = configure_work_window(state, drain=True, apply=False, now=now, gh=gh, orca=orca)
            self.assertEqual(prev["mode"], "preview")
            self.assertEqual(prev["drain"]["remaining"], [i1["number"]])
            self.assertEqual(prev["drain"]["deferred"], [{"issue": i2["number"], "reason": "need_human"}])

            # Apply drain locks [1, 2]; i1 still active so not paused yet
            configure_work_window(state, drain=True, apply=True, now=now, gh=gh, orca=orca)
            rt = load_runtime_state(state)
            tick1 = tick_work_window(state, open_issues=gh.list_issues(state="open"), runtime_state=rt, orca=orca, now=now)
            self.assertEqual(tick1["phase"], "draining")
            self.assertTrue(orca.automations[a_disp]["enabled"])

            # Close i1 -> only deferred i2 remains -> settles and auto-pauses pipeline!
            gh.close_issue(i1["number"])
            tick2 = tick_work_window(state, open_issues=gh.list_issues(state="open"), runtime_state=rt, orca=orca, now=now)
            self.assertEqual(tick2["phase"], "paused")
            self.assertFalse(orca.automations[a_disp]["enabled"])
            self.assertFalse(orca.automations[a_qa]["enabled"])
            # Independent report & watchdog MUST stay active
            self.assertTrue(orca.automations[a_daily]["enabled"])
            self.assertTrue(orca.automations[a_wd]["enabled"])
            # Feishu work_window alert was posted via Orca bot
            self.assertTrue(any("工作窗口收尾完成" in p["message"] for p in orca.bot_posts))

            # Next workday 09:05 Shanghai (01:05Z) -> Watchdog auto-resumes!
            next_morning = datetime(2026, 12, 23, 1, 5, 0, tzinfo=timezone.utc)
            wd_res = run_watchdog(state, orca=orca, now=next_morning)
            self.assertTrue(any(a.startswith("auto_resumed:") for a in wd_res["actions"]))
            self.assertTrue(orca.automations[a_disp]["enabled"])
            self.assertTrue(orca.automations[a_qa]["enabled"])
            # Resume persists resumed_at so stale pre-pause heartbeats get a grace window in health.
            self.assertEqual(load_runtime_state(state).get("resumed_at"), "2026-12-23T01:05:00Z")

    def test_pause_now_does_not_auto_resume_on_next_workday(self):
        with tempfile.TemporaryDirectory() as td:
            state, gh, orca, a_disp, _, _, _ = self._setup_env(Path(td))
            now = datetime(2026, 12, 22, 8, 0, 0, tzinfo=timezone.utc)
            configure_work_window(state, pause_now=True, apply=True, now=now, gh=gh, orca=orca)
            self.assertFalse(orca.automations[a_disp]["enabled"])

            next_morning = datetime(2026, 12, 23, 1, 5, 0, tzinfo=timezone.utc)
            run_watchdog(state, orca=orca, now=next_morning)
            self.assertFalse(orca.automations[a_disp]["enabled"])
            # Watchdog --precheck exits 1 (skipping LLM wakeup) when no stall exists
            self.assertEqual(watchdog_main(["--state-dir", str(state), "--precheck"]), 1)

    def test_watchdog_auxiliary_vs_core_stalls_heartbeat_hints_and_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            state, gh, orca, a_disp, a_qa, a_daily, a_wd = self._setup_env(Path(td))
            a_test = orca.automations_create(name="otw:demo:default:test", prompt="test")
            ledger = load_ledger(state)
            ledger["automations"]["test"] = a_test["id"]
            save_ledger(state, ledger)

            now = datetime(2026, 12, 23, 3, 50, 0, tzinfo=timezone.utc)
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-23T03:45:00Z"
            rt["heartbeats"]["test"] = "2026-12-20T03:52:45Z"
            save_runtime_state(state, rt)

            orca.automation_run_history = {
                a_test["id"]: [
                    {
                        "id": "01a29bd8-1111",
                        "status": "completed",
                        "created_at": "2026-12-20T03:43:00Z",
                        "completed_at": "2026-12-20T03:52:45Z",
                    },
                    {
                        "id": "01a2a0c7-e0af",
                        "status": "completed",
                        "created_at": "2026-12-23T02:43:03Z",
                        "completed_at": "2026-12-23T02:53:56Z",
                        "result": {"output": 'Failed to resolve import "@noble/hashes/sha2"; secret=top_secret_token'},
                    },
                    {
                        "id": "01a2a0fe-cd66",
                        "status": "completed",
                        "created_at": "2026-12-23T03:43:03Z",
                        "completed_at": "2026-12-23T03:44:11Z",
                        "result": {"output": 'publisher_plan.py 返回 {"action": "wait_deployment"}，token=should_not_leak'},
                    },
                ]
            }

            h = check_health(state, orca=orca, gh=gh, now=now)
            self.assertEqual(h["blockers"], ["missing_or_stale_heartbeat:test"])
            test_lane = h["lanes"]["test"]
            self.assertEqual(test_lane["heartbeat_state"], "stale")
            self.assertEqual(test_lane["latest_completed_hint"], "wait_deployment")
            self.assertEqual(test_lane["recent_blocker_hint"], {"hint": "env_dependency_missing", "run_id": "01a2a0c7-e0af"})

            # Auxiliary-only stall sends orange alert ("主派单正常"), exposes actionable guidance, never leaks secrets.
            wd_aux = run_watchdog(state, orca=orca, gh=gh, now=now)
            self.assertEqual(wd_aux["alert_reason"], "auxiliary_stalled")
            self.assertEqual(wd_aux["notification"]["color"], "orange")
            self.assertIn("主派单正常", wd_aux["notification"]["title"])
            # Watchdog --precheck skips LLM wakeup (exit 1) when only auxiliary blockers exist.
            with patch("watchdog.run_watchdog", return_value=wd_aux):
                self.assertEqual(watchdog_main(["--state-dir", str(state), "--precheck"]), 1)
            detail = wd_aux["details"][0]
            self.assertIn("心跳已过期", detail)
            self.assertIn("阈值 49 小时", detail)
            self.assertIn("01a2a0fe", detail)
            self.assertIn("wait_deployment", detail)
            self.assertIn("01a2a0c7", detail)
            self.assertIn("依赖未同步", detail)
            self.assertNotIn("top_secret_token", detail)
            self.assertNotIn("should_not_leak", detail)
            self.assertTrue(any("主派单正常" in p["message"] and "top_secret_token" not in p["message"] for p in orca.bot_posts))

            # Mixed core + auxiliary blockers escalate to red dispatch_stalled (and --precheck exits 0).
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-23T01:00:00Z"
            save_runtime_state(state, rt)
            wd_core = run_watchdog(state, orca=orca, gh=gh, now=now)
            self.assertEqual(wd_core["alert_reason"], "dispatch_stalled")
            self.assertEqual(wd_core["notification"]["color"], "red")
            with patch("watchdog.run_watchdog", return_value=wd_core):
                self.assertEqual(watchdog_main(["--state-dir", str(state), "--precheck"]), 0)

            # Once all heartbeats recover, Watchdog clears active stall state and sends green recovery notice.
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-23T03:49:00Z"
            rt["heartbeats"]["test"] = "2026-12-23T03:44:11Z"
            save_runtime_state(state, rt)
            wd_rec = run_watchdog(state, orca=orca, gh=gh, now=now)
            self.assertTrue(wd_rec["ok"])
            self.assertIn("dispatch_recovered", wd_rec["actions"])
            self.assertEqual(wd_rec["notification"]["color"], "green")
            self.assertIsNone(load_runtime_state(state).get("watchdog_stalled"))

            # describe_blocker distinguishes pending/running, unmatched, invalid, and future states.
            running_detail = describe_blocker("missing_or_stale_heartbeat:dispatch", {
                "heartbeat": "2026-12-23T03:00:00Z",
                "heartbeat_age_seconds": 1800,
                "heartbeat_state": "stale",
                "stale_after_seconds": 900,
                "pending_or_running": 1,
                "latest_status": "running",
                "latest_run_id": "run-12345678-abcd",
            })
            self.assertIn("已滞后 30 分钟", running_detail)
            self.assertIn("1 个未结束 Run", running_detail)
            self.assertIn("run-1234", running_detail)

            unmatched_detail = describe_blocker("missing_or_stale_heartbeat:scan", {
                "heartbeat": "2026-12-20T00:00:00Z",
                "heartbeat_age_seconds": None,
                "heartbeat_state": "unmatched",
                "stale_after_seconds": 5400,
                "pending_or_running": 0,
                "latest_status": "completed",
                "latest_completed_run_id": "run-scan1234",
                "latest_completed_at": "2026-12-23T03:40:00Z",
                "latest_completed_age_seconds": 600,
                "latest_completed_hint": "preflight_failed",
            })
            self.assertIn("历史规则遗留", unmatched_detail)
            self.assertIn("publisher_check", unmatched_detail)
            self.assertIn("格式无效", describe_blocker("missing_or_stale_heartbeat:dispatch", {"heartbeat_state": "invalid"}))
            self.assertIn("时钟偏移", describe_blocker("missing_or_stale_heartbeat:dispatch", {"heartbeat_state": "future"}))


if __name__ == "__main__":
    unittest.main()
