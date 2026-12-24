"""Contract tests for MTW -> OTW synced General deep analytics and General Control safety features."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from contracts import (
    CATALOG_FORMAT_V1,
    CATALOG_INDEX_PATH,
    LABEL_NEED_HUMAN,
    SOURCE_QABOT,
    SOURCE_TESTBOT,
    STAGE_IN_PROGRESS,
    STAGE_TODO,
    STAGE_VERIFY_1,
    TYPE_BUG,
    TYPE_QA_SESSION,
    format_utc,
)
from dispatcher import run_pass
from feishu_notify import GENERAL_FEISHU_CONFIG_FILENAME, default_config, save_feishu_config
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git, seed_installation
from general import run_general
from general_analytics import parse_product_summary_json
from general_control import execute_control
from state_store import SKILL_ROOT, load_config, load_runtime_state, save_config, save_runtime_state, write_json


class SyncedAdminTests(unittest.TestCase):
    def test_general_deep_patrol_quality_commits_release_efficiency_and_dedicated_channel(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            now = datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc)

            # Configure dedicated general-feishu-notify.json on a distinct bot name
            g_feishu = default_config()
            g_feishu["enabled"] = True
            g_feishu["mode"] = "orca_bot"
            g_feishu["orca_bot"]["bot_name"] = "巡检专员"
            save_feishu_config(state, g_feishu, filename=GENERAL_FEISHU_CONFIG_FILENAME)

            # Create recurring bugs + stale QA session (>30d old)
            b1 = gh.create_issue(
                title="otw:[bug] 登录鉴权 token 刷新超时失败",
                body="repro",
                labels=[TYPE_BUG, SOURCE_QABOT, STAGE_TODO, LABEL_NEED_HUMAN, "otw:attempt:2"],
                created_at="2026-12-24T01:00:00Z",
            )
            b2 = gh.create_issue(
                title="otw:[bug] 登录鉴权 token 刷新接口超时",
                body="repro2",
                labels=[TYPE_BUG, SOURCE_TESTBOT, STAGE_TODO],
                created_at="2026-12-24T02:00:00Z",
            )
            qa_old = gh.create_issue(
                title="otw:[qa] auth-login",
                body="tested",
                labels=[TYPE_QA_SESSION],
                created_at="2026-10-01T00:00:00Z",
            )
            gh.close_issue(qa_old["number"])
            gh.issues[qa_old["number"]]["closedAt"] = "2026-10-02T00:00:00Z"

            # Add an external commit touching app.py and referencing #1
            (repo / "app.py").write_text("X = 42\n", encoding="utf-8")
            run_git(repo, "add", "app.py")
            run_git(repo, "commit", "-m", f"hotfix: patch auth edge case (#{b1['number']})")
            head_sha = run_git(repo, "rev-parse", "HEAD")

            # Seed catalog
            cat_path = repo / CATALOG_INDEX_PATH
            cat_path.parent.mkdir(parents=True, exist_ok=True)
            cat_path.write_text(
                json.dumps({
                    "format": CATALOG_FORMAT_V1,
                    "scope": cfg["scope"],
                    "repository": "acme/demo",
                    "branch": "main",
                    "head": head_sha,
                    "categories": {
                        "auth": [{"id": "auth-login", "name": "登录", "priority": "P0", "commit": head_sha, "change": "c", "focus": "f"}]
                    },
                }),
                encoding="utf-8",
            )

            # Seed runtime state (hotspot file app.py on both bugs, >2h active worker on b2, merged receipt)
            rt = load_runtime_state(state)
            rt["issues"][str(b1["number"])] = {
                "issue_number": b1["number"],
                "stage": STAGE_TODO,
                "last_human_reason": "human_action:access",
                "candidate": {"staged_files": ["app.py"]},
            }
            rt["issues"][str(b2["number"])] = {
                "issue_number": b2["number"],
                "stage": STAGE_IN_PROGRESS,
                "candidate": {"staged_files": ["app.py"]},
                "active_worker": {
                    "dispatch_id": "d-slow",
                    "role": "dev",
                    "started_at": format_utc(now - timedelta(hours=3)),
                },
                "merged": {"pr_number": 9, "merge_sha": head_sha},
            }
            save_runtime_state(state, rt)

            # 1. Patrol intervention lifecycle: waiting_human -> resumed -> done
            p_w = run_general(state, mode="patrol", record=True, gh=gh, orca=orca, now=now)
            self.assertEqual(p_w["interventions_by_state"].get("waiting_human"), 1)
            self.assertEqual(len(p_w["stale_active_2h"]), 1)
            self.assertEqual(len(p_w["high_rework"]), 1)

            gh.edit_issue_labels(b1["number"], remove=[LABEL_NEED_HUMAN])
            p_r = run_general(state, mode="patrol", record=True, gh=gh, orca=orca, now=now + timedelta(minutes=5))
            self.assertEqual(p_r["interventions_by_state"].get("resumed"), 1)

            gh.close_issue(b1["number"])
            p_d = run_general(state, mode="patrol", record=True, gh=gh, orca=orca, now=now + timedelta(minutes=10))
            self.assertEqual(p_d["interventions_by_state"].get("done"), 1)

            # 2. Daily report with controlled product summary & dedicated general-feishu-notify.json channel
            prod_card = parse_product_summary_json(
                json.dumps({"headline": "鉴权稳定性专项推进", "highlights": ["完成 token 超时排查"]})
            )
            daily = run_general(
                state, mode="daily", notify=True, brief=True, product_summary=prod_card, gh=gh, orca=orca, now=now
            )
            self.assertEqual(daily["bugs_by_source"]["qabot"], 1)
            self.assertEqual(daily["bugs_by_source"]["testbot"], 1)
            self.assertEqual(daily["card"]["headline"], "鉴权稳定性专项推进")
            self.assertEqual(orca.bot_posts[-1]["bot"], "巡检专员")

            # 3. Quality recurring bug clustering, hotspot files & >30d stale QA audit
            qual = run_general(state, mode="quality", gh=gh, orca=orca, now=now)
            self.assertEqual(len(qual["patterns"]["recurring_clusters"]), 1)
            self.assertEqual(qual["patterns"]["hotspot_files"][0]["file"], "app.py")
            self.assertEqual(qual["coverage"]["stale_over_30d"][0]["id"], "auth-login")

            # 4. Commits overlap & issue reference correlation
            commits = run_general(state, mode="commits", gh=gh, orca=orca, now=now)
            latest_ext = commits["external_commits"][0]
            self.assertIn(b2["number"], latest_ext["overlapping_open_issues"])

            # 5. Release environment receipt matrix
            write_json(
                state / "general-receipts.json",
                {"environments": {"staging": {"sha": head_sha}, "prod": {"sha": "1" * 40}}},
            )
            rel = run_general(state, mode="release", gh=gh, orca=orca, now=now)
            stage_row = rel["receipts_matrix"]["issue_stages"][0]
            self.assertTrue(stage_row["environments"]["staging"])
            self.assertFalse(stage_row["environments"]["prod"])

            # 6. Efficiency 7-day metrics, slot utilization, quota warnings & trial summary
            trial_policy = json.loads((SKILL_ROOT / "examples" / "dev-effort.json").read_text(encoding="utf-8"))
            cfg_live = load_config(state)
            cfg_live["model_trial"] = trial_policy
            save_config(state, cfg_live)
            metrics_file = state / "worker-metrics.jsonl"
            sample_rows = [
                {
                    "ts": format_utc(now - timedelta(hours=2)),
                    "issue": 1,
                    "role": "dev",
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "outcome": "quota_retry",
                    "seconds": 120.0,
                    "started_at": format_utc(now - timedelta(hours=2, minutes=2)),
                    "completed_at": format_utc(now - timedelta(hours=2)),
                    "quota_interrupted": True,
                },
                {
                    "ts": format_utc(now - timedelta(hours=1)),
                    "issue": 1,
                    "role": "dev",
                    "agent": "codex",
                    "model": "gpt-5.4",
                    "effort": "high",
                    "outcome": "quota_retry",
                    "seconds": 180.0,
                    "started_at": format_utc(now - timedelta(hours=1, minutes=3)),
                    "completed_at": format_utc(now - timedelta(hours=1)),
                    "quota_interrupted": True,
                },
            ]
            metrics_file.write_text("\n".join(json.dumps(r) for r in sample_rows) + "\n", encoding="utf-8")
            (state / "trial-results").mkdir(exist_ok=True)

            eff = run_general(state, mode="efficiency", offset=0, gh=gh, orca=orca, now=now)
            self.assertEqual(eff["total_runs_7d"], 2)
            self.assertEqual(eff["slot_utilization"]["dev"]["peak_concurrency"], 1)
            self.assertTrue(any("配额中断" in msg for msg in eff["recommendations"]))
            self.assertIsNotNone(eff["model_trial"])

            # 7. Quality mode with notify=True sends general_quality notification
            posts_before = len(orca.bot_posts)
            qual_notified = run_general(state, mode="quality", notify=True, gh=gh, orca=orca, now=now)
            self.assertTrue(qual_notified["notification"]["sent"])
            self.assertEqual(qual_notified["notification"]["event"], "general_quality")
            self.assertEqual(len(orca.bot_posts), posts_before + 1)

            # 8. general.py patrol --precheck returns 0 when risks exist and notification was not sent/deduplicated, 1 when quiet or sent/deduplicated
            import general as general_mod
            with patch.object(
                general_mod,
                "run_general",
                return_value={"mode": "patrol", "health": {"blockers": []}, "risks": []},
            ), patch("sys.stdout"):
                self.assertEqual(general_mod.main(["--state-dir", str(state), "--mode", "patrol", "--precheck"]), 1)
                self.assertEqual(general_mod.main(["--state-dir", str(state), "--mode", "patrol", "--precheck", "--notify"]), 1)

            with patch.object(
                general_mod,
                "run_general",
                return_value={
                    "mode": "patrol",
                    "health": {"blockers": []},
                    "risks": ["need_human:1"],
                    "notification": {"sent": True, "transport": "orca_bot"},
                },
            ), patch("sys.stdout"):
                self.assertEqual(general_mod.main(["--state-dir", str(state), "--mode", "patrol", "--precheck"]), 0)
                self.assertEqual(general_mod.main(["--state-dir", str(state), "--mode", "patrol", "--precheck", "--notify"]), 1)

            with patch.object(
                general_mod,
                "run_general",
                return_value={
                    "mode": "patrol",
                    "health": {"blockers": []},
                    "risks": ["need_human:1"],
                    "notification": {"sent": False, "skipped": True, "reason": "deduplicated"},
                },
            ), patch("sys.stdout"):
                self.assertEqual(general_mod.main(["--state-dir", str(state), "--mode", "patrol", "--precheck", "--notify"]), 1)

            for unsent_notif in (
                {"sent": False, "skipped": True, "reason": "feishu_disabled"},
                {"sent": False, "skipped": True, "reason": "no_feishu_transport_configured"},
                {"sent": False, "reason": "send_failed", "error": "RuntimeError: webhook 500"},
                None,
            ):
                with patch.object(
                    general_mod,
                    "run_general",
                    return_value={"mode": "patrol", "health": {"blockers": []}, "risks": ["need_human:1"], "notification": unsent_notif},
                ), patch("sys.stdout"):
                    self.assertEqual(
                        general_mod.main(["--state-dir", str(state), "--mode", "patrol", "--precheck", "--notify"]),
                        0,
                    )

            with patch.object(general_mod, "send_notification", side_effect=RuntimeError("feishu timeout")):
                patrol_err = run_general(state, mode="patrol", notify=True, gh=gh, orca=orca, now=now)
                self.assertFalse(patrol_err["notification"]["sent"])
                self.assertEqual(patrol_err["notification"]["reason"], "send_failed")

            # 9. isolated_qa.resolve_evidence_base defaults outside repo and rejects --evidence-dir inside repo
            import isolated_qa
            ext_ev = root / "isolated-qa-ext"
            resolved_ev = isolated_qa.resolve_evidence_base(repo, ext_ev)
            self.assertEqual(resolved_ev, ext_ev)
            self.assertFalse(resolved_ev.is_relative_to(repo))
            with self.assertRaisesRegex(ValueError, "outside repository"):
                isolated_qa.resolve_evidence_base(repo, repo / ".yunxing" / "inside")

    def test_general_control_worker_guard_otw_reverify_and_pause_resume_role(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            t0 = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Unattended worker subprocess environment MUST be blocked from calling general_control.py!
            with patch.dict(os.environ, {"ORCA_DISPATCH_ID": "disp-unattended-1"}):
                with self.assertRaises(PermissionError):
                    execute_control(state, pause_role="dev", apply=False, gh=gh, orca=orca, now=t0)

            with patch.dict(
                os.environ,
                {"ORCA_DISPATCH_ID": "", "OTW_WORKER_ACTIVE": "", "MULTICA_AGENT_ID": "", "MULTICA_TASK_ID": ""},
            ):
                # 2. OTW_REVERIFY <tree_sha> jumps straight to STAGE_VERIFY_1 when matching reviewed candidate tree
                tree_sha = "e" * 40
                issue = gh.create_issue(
                    title="otw:[bug] env flake",
                    body="b",
                    labels=[TYPE_BUG, STAGE_TODO, LABEL_NEED_HUMAN, "otw:attempt:3"],
                )
                rt = load_runtime_state(state)
                rt["issues"][str(issue["number"])] = {
                    "issue_number": issue["number"],
                    "stage": STAGE_TODO,
                    "candidate": {"tree_sha": tree_sha, "base_sha": "a" * 40},
                    "review": {"ticket": "t-rev", "approved_at": format_utc(t0)},
                }
                save_runtime_state(state, rt)

                # Mismatched tree SHA must be rejected
                p_bad = execute_control(
                    state, unblock=issue["number"], evidence=f"OTW_REVERIFY {'f' * 40}", apply=False, gh=gh, orca=orca, now=t0
                )
                with self.assertRaises(ValueError):
                    execute_control(
                        state,
                        unblock=issue["number"],
                        evidence=f"OTW_REVERIFY {'f' * 40}",
                        apply=True,
                        confirm=p_bad["confirm"],
                        gh=gh,
                        orca=orca,
                        now=t0,
                    )

                # Matching tree SHA restores straight to STAGE_VERIFY_1!
                p_ok = execute_control(
                    state, unblock=issue["number"], evidence=f"OTW_REVERIFY {tree_sha}", apply=False, gh=gh, orca=orca, now=t0
                )
                applied = execute_control(
                    state,
                    unblock=issue["number"],
                    evidence=f"OTW_REVERIFY {tree_sha}",
                    apply=True,
                    confirm=p_ok["confirm"],
                    gh=gh,
                    orca=orca,
                    now=t0,
                )
                self.assertEqual(applied["outcome"]["stage"], STAGE_VERIFY_1)
                self.assertIn(STAGE_VERIFY_1, gh.get_issue(issue["number"])["label_names"])

                # 3. --pause-role verify blocks dispatching STAGE_VERIFY_1; --resume-role verify unblocks it!
                p_pause = execute_control(state, pause_role="verify", apply=False, gh=gh, orca=orca, now=t0)
                execute_control(state, pause_role="verify", apply=True, confirm=p_pause["confirm"], gh=gh, orca=orca, now=t0)
                self.assertEqual(load_runtime_state(state)["paused_roles"], ["verify"])

                d_paused = run_pass(state, gh=gh, orca=orca, now=t0 + timedelta(seconds=10))
                self.assertEqual(d_paused["dispatched"], [])

                p_resume = execute_control(state, resume_role="verify", apply=False, gh=gh, orca=orca, now=t0)
                execute_control(state, resume_role="verify", apply=True, confirm=p_resume["confirm"], gh=gh, orca=orca, now=t0)
                self.assertEqual(load_runtime_state(state)["paused_roles"], [])

                d_resumed = run_pass(state, gh=gh, orca=orca, now=t0 + timedelta(seconds=20))
                self.assertEqual(len(d_resumed["dispatched"]), 1)
                self.assertEqual(d_resumed["dispatched"][0]["role"], "verify")


if __name__ == "__main__":
    unittest.main()
