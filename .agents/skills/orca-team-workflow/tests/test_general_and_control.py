"""Tests for general.py, health.py, and general_control.py (preview -> confirm -> apply)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from contracts import LABEL_NEED_HUMAN, STAGE_IN_PROGRESS, STAGE_TODO, TYPE_BUG
from feishu_notify import default_config, save_feishu_config
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, seed_installation
from general import run_general
from general_control import execute_control
from health import check_health
from state_store import load_ledger, load_runtime_state, save_ledger, save_runtime_state


class GeneralAndControlTests(unittest.TestCase):
    def test_general_reports_and_health(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
            ledger = load_ledger(state)
            ledger["automations"] = {"dispatch": a_disp["id"]}
            save_ledger(state, ledger)

            now = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
            i1 = gh.create_issue(title="otw:[bug] open bug", body="b", labels=[TYPE_BUG, STAGE_TODO, LABEL_NEED_HUMAN], created_at="2026-12-22T01:00:00Z")
            i2 = gh.create_issue(title="otw:[bug] closed bug", body="b", labels=[TYPE_BUG], created_at="2026-12-21T10:00:00Z")
            gh.close_issue(i2["number"])
            gh.issues[i2["number"]]["closedAt"] = "2026-12-22T01:30:00Z"

            h = check_health(state, orca=orca, gh=gh, now=now)
            self.assertTrue(h["ok"])

            ov = run_general(state, mode="overview", gh=gh, orca=orca, now=now)
            self.assertEqual(ov["open_managed_count"], 1)
            self.assertEqual(ov["need_human_issues"], [i1["number"]])

            daily = run_general(state, mode="daily", gh=gh, orca=orca, now=now)
            self.assertEqual(daily["summary"]["completed_count"], 1)

            eff = run_general(state, mode="efficiency", gh=gh, orca=orca, now=now)
            self.assertIn("configured_concurrency", eff)

    def test_patrol_delegates_rules_to_active_watchdog_and_falls_back_when_paused(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
            a_wd = orca.automations_create(name="otw:demo:default:watchdog", prompt="wd")
            ledger = load_ledger(state)
            ledger["automations"] = {"dispatch": a_disp["id"], "watchdog": a_wd["id"]}
            save_ledger(state, ledger)

            fcfg = default_config()
            fcfg["enabled"] = True
            fcfg["mode"] = "orca_bot"
            fcfg["orca_bot"]["bot_name"] = "空明"
            save_feishu_config(state, fcfg)

            now = datetime(2026, 12, 23, 3, 50, 0, tzinfo=timezone.utc)
            # Break dispatch heartbeat and inject consecutive failed runs.
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-22T00:00:00Z"
            rt["heartbeats"]["watchdog"] = "2026-12-23T03:45:00Z"  # recent: delegation allowed
            save_runtime_state(state, rt)
            orca.automation_run_history = {
                a_disp["id"]: [
                    {"id": "r1", "status": "failed", "created_at": "2026-12-23T03:00:00Z", "error": "timeout"},
                    {"id": "r2", "status": "failed", "created_at": "2026-12-23T03:10:00Z", "error": "timeout"},
                ]
            }

            runs_called = []
            orig_runs = orca.automations_runs

            def spy_runs(aid, *, limit=20):
                runs_called.append(aid)
                return orig_runs(aid, limit=limit)

            orca.automations_runs = spy_runs

            # 1. With active Watchdog, patrol delegates rule/heartbeat checks, skips automations_runs, and stays quiet!
            patrol_active = run_general(state, mode="patrol", notify=True, gh=gh, orca=orca, now=now)
            self.assertEqual(patrol_active["rules_delegated_to"], "watchdog")
            self.assertEqual(patrol_active["health"]["rules_delegated_to"], "watchdog")
            self.assertEqual(patrol_active["health"]["blockers"], [])
            self.assertEqual(patrol_active["risks"], [])
            self.assertEqual(patrol_active["notification"]["reason"], "quiet")
            self.assertEqual(runs_called, [])
            self.assertEqual(len(orca.bot_posts), 0)

            # Still reports business issue risks (need_human) while delegated.
            gh.create_issue(
                title="otw:[bug] stuck human",
                body="b",
                labels=[TYPE_BUG, STAGE_TODO, LABEL_NEED_HUMAN],
                created_at="2026-12-23T02:00:00Z",
            )
            patrol_risk = run_general(state, mode="patrol", notify=True, gh=gh, orca=orca, now=now)
            self.assertIn("need_human:1", patrol_risk["risks"])
            self.assertTrue(patrol_risk["notification"]["sent"])
            self.assertIn("Watchdog", orca.bot_posts[-1]["message"])

            # 2. Direct check_health always checks rules/heartbeats even when Watchdog is active.
            full_h = check_health(state, orca=orca, gh=gh, now=now)
            self.assertNotIn("rules_delegated_to", full_h)
            self.assertIn("missing_or_stale_heartbeat:dispatch", full_h["blockers"])
            self.assertIn("latest_run_failed:dispatch", full_h["blockers"])

            # 2b. An enabled Watchdog with a stale/missing heartbeat must NOT receive delegated rule checks.
            rt = load_runtime_state(state)
            rt["heartbeats"]["watchdog"] = "2026-12-23T02:00:00Z"
            save_runtime_state(state, rt)
            runs_called.clear()
            patrol_silent = run_general(state, mode="patrol", notify=False, gh=gh, orca=orca, now=now)
            self.assertIsNone(patrol_silent["rules_delegated_to"])
            self.assertIn("missing_or_stale_heartbeat:dispatch", patrol_silent["health"]["blockers"])
            self.assertEqual(runs_called, [a_disp["id"]])
            rt["heartbeats"].pop("watchdog")
            save_runtime_state(state, rt)
            self.assertIsNone(run_general(state, mode="patrol", gh=gh, orca=orca, now=now)["rules_delegated_to"])

            # 3. When Watchdog is paused, patrol falls back to full rule/heartbeat checks.
            runs_called.clear()
            orca.automations_edit(a_wd["id"], enabled=False)
            patrol_fallback = run_general(state, mode="patrol", notify=False, gh=gh, orca=orca, now=now)
            self.assertIsNone(patrol_fallback["rules_delegated_to"])
            self.assertIn("missing_or_stale_heartbeat:dispatch", patrol_fallback["health"]["blockers"])
            self.assertIn("latest_run_failed:dispatch", patrol_fallback["health"]["blockers"])
            self.assertEqual(runs_called, [a_disp["id"]])

    def test_general_control_requires_matching_non_expired_confirm(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
            ledger = load_ledger(state)
            ledger["automations"] = {"dispatch": a_disp["id"]}
            save_ledger(state, ledger)

            issue = gh.create_issue(title="otw:[bug] blocked", body="b", labels=[TYPE_BUG, STAGE_IN_PROGRESS, "otw:attempt:3", LABEL_NEED_HUMAN])
            t0 = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Unblock preview -> apply (must reset stranded STAGE_IN_PROGRESS -> STAGE_TODO and attempt:3 -> attempt:0)
            prev = execute_control(state, unblock=issue["number"], evidence="fixed creds", apply=False, gh=gh, orca=orca, now=t0)
            token = prev["confirm"]

            # Expired confirm (>10m) must be refused
            with self.assertRaises(ValueError):
                execute_control(state, unblock=issue["number"], evidence="fixed creds", apply=True, confirm=token, gh=gh, orca=orca, now=t0 + timedelta(minutes=11))

            # Valid confirm succeeds, removes otw:need-human & otw:stage:in-progress, restores otw:stage:todo & otw:attempt:0
            applied = execute_control(state, unblock=issue["number"], evidence="fixed creds", apply=True, confirm=token, gh=gh, orca=orca, now=t0 + timedelta(minutes=2))
            self.assertEqual(applied["outcome"]["unblocked"], issue["number"])
            after_labels = gh.get_issue(issue["number"])["label_names"]
            self.assertNotIn(LABEL_NEED_HUMAN, after_labels)
            self.assertNotIn(STAGE_IN_PROGRESS, after_labels)
            self.assertIn(STAGE_TODO, after_labels)
            self.assertIn("otw:attempt:0", after_labels)

            # 2. Recover automation
            rprev = execute_control(state, recover="dispatch", apply=False, gh=gh, orca=orca, now=t0)
            execute_control(state, recover="dispatch", apply=True, confirm=rprev["confirm"], gh=gh, orca=orca, now=t0)
            self.assertEqual(orca.automation_runs, [a_disp["id"]])

            # 3. Temporary limit & restore
            lprev = execute_control(state, limit_role="dev", slots=1, minutes=30, apply=False, gh=gh, orca=orca, now=t0)
            execute_control(state, limit_role="dev", slots=1, minutes=30, apply=True, confirm=lprev["confirm"], gh=gh, orca=orca, now=t0)
            self.assertEqual(load_runtime_state(state)["worker_limits"]["dev"]["slots"], 1)

            sprev = execute_control(state, restore_role="dev", apply=False, gh=gh, orca=orca, now=t0)
            execute_control(state, restore_role="dev", apply=True, confirm=sprev["confirm"], gh=gh, orca=orca, now=t0)
            self.assertNotIn("dev", load_runtime_state(state)["worker_limits"])


if __name__ == "__main__":
    unittest.main()
