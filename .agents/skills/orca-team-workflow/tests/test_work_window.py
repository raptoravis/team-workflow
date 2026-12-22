"""Tests for work_window.py and watchdog.py: schedule, --drain settlement, deferred reporting, and auto-resume."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from contracts import LABEL_NEED_HUMAN, STAGE_TODO, TYPE_BUG
from feishu_notify import default_config, save_feishu_config
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, seed_installation
from state_store import load_ledger, load_runtime_state, save_ledger
from watchdog import main as watchdog_main, run_watchdog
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


if __name__ == "__main__":
    unittest.main()
