"""Regression tests for the review-fix batch: health/watchdog semantics, QA priority ordering, catalog heuristics, notifications."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

# Import `contracts` first so tests/contracts.py injects scripts/ onto sys.path during standalone runs.
from contracts import (  # isort: skip
    CATALOG_INDEX_PATH,
    STAGE_TODO,
    TEST_MANIFEST_FORMAT,
    TEST_MANIFEST_PATH,
    TYPE_BUG,
    TYPE_OPTIMIZATION,
    TYPE_QA_SESSION,
    sanitize_exception,
)
import feature_catalog
import health
import state_store
import watchdog
from dispatcher import _qa_issue_priority_rank, run_precheck, select_dispatchable_issues
from feature_catalog import feature_priority_rank, recommend_priority_targets
from feishu_notify import _is_reason_line, default_config, save_feishu_config, send_notification
from finding_intake import create_finding_issue
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, seed_installation
from general import run_general
from health import _classify_heartbeat, _lane_stale_after, check_health
from state_store import load_ledger, load_runtime_state, publish_release, save_ledger, save_runtime_state

NOW = datetime(2026, 12, 23, 3, 50, 0, tzinfo=timezone.utc)


def _env(tmp: Path, lanes=("dispatch",)):
    _, repo, state = create_test_repo(tmp)
    cfg = seed_installation(state, repo)
    gh = FakeGitHubClient()
    orca = FakeOrcaClient(repo_path=str(repo))
    ids = {}
    ledger = load_ledger(state)
    ledger["automations"] = {}
    for lane in lanes:
        auto = orca.automations_create(name=f"otw:demo:default:{lane}", prompt="p")
        ledger["automations"][lane] = auto["id"]
        ids[lane] = auto["id"]
    save_ledger(state, ledger)
    return state, repo, cfg, gh, orca, ids


def _enable_orca_bot(state: Path) -> None:
    fcfg = default_config()
    fcfg["enabled"] = True
    fcfg["mode"] = "orca_bot"
    fcfg["orca_bot"]["bot_name"] = "空明"
    save_feishu_config(state, fcfg)


class HealthSemanticsTests(unittest.TestCase):
    def test_lane_thresholds_follow_trigger_intervals(self):
        self.assertEqual(_lane_stale_after("dispatch", 2400), 2400)
        self.assertEqual(_lane_stale_after("qa", 2400), 2 * 7200 + 900)  # every 2h
        self.assertEqual(_lane_stale_after("scan", 2400), 2 * 86400 + 3600)  # daily
        self.assertEqual(_lane_stale_after("test", 2400), 2 * 86400 + 3600)  # daily

    def test_missing_heartbeat_is_not_a_blocker_for_lanes_without_a_writer(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, orca, ids = _env(Path(td), lanes=("scan", "qa"))
            orca.automation_run_history = {
                ids["scan"]: [{
                    "id": "scan-run-1", "status": "completed",
                    "created_at": "2026-12-23T02:43:00Z", "completed_at": "2026-12-23T02:50:00Z",
                    "result": {"output": 'Failed to resolve import "x"'},
                }],
                ids["qa"]: [{
                    "id": "qa-run-1", "status": "completed",
                    "created_at": "2026-12-23T02:00:00Z", "completed_at": "2026-12-23T02:10:00Z",
                }],
            }
            h = check_health(state, orca=orca, gh=gh, now=NOW)
            self.assertEqual(h["blockers"], [])
            self.assertEqual(h["lanes"]["scan"]["heartbeat_state"], "missing")
            # The root-cause hint is still surfaced, just as a warning instead of a heartbeat blocker.
            self.assertIn("lane_run_hint:scan:env_dependency_missing", h["warnings"])

    def test_resumed_at_grace_suppresses_stale_dispatch_heartbeat_until_one_stale_window(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, orca, ids = _env(Path(td))
            orca.automation_run_history = {ids["dispatch"]: [{
                "id": "d1", "status": "completed",
                "created_at": "2026-12-22T23:58:00Z", "completed_at": "2026-12-22T23:59:00Z",
            }]}
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-23T00:00:00Z"
            save_runtime_state(state, rt)

            base = check_health(state, orca=orca, gh=gh, now=NOW, stale_heartbeat_seconds=2400)
            self.assertIn("missing_or_stale_heartbeat:dispatch", base["blockers"])

            rt["resumed_at"] = "2026-12-23T03:30:00Z"  # grace until 04:10
            save_runtime_state(state, rt)
            graced = check_health(state, orca=orca, gh=gh, now=NOW, stale_heartbeat_seconds=2400)
            self.assertNotIn("missing_or_stale_heartbeat:dispatch", graced["blockers"])
            self.assertIn("dispatch_heartbeat_grace_after_resume", graced["warnings"])

            rt["resumed_at"] = "2026-12-23T01:00:00Z"  # grace expired at 01:40
            save_runtime_state(state, rt)
            expired = check_health(state, orca=orca, gh=gh, now=NOW, stale_heartbeat_seconds=2400)
            self.assertIn("missing_or_stale_heartbeat:dispatch", expired["blockers"])

    def test_probe_failures_emit_bare_codes_and_sanitized_details(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, orca, _ = _env(Path(td))

            def boom():
                raise RuntimeError("cannot reach C:\\Users\\me\\secret\\orca.sock via https://host/x?token=abc")

            orca.status = boom
            h = check_health(state, orca=orca, gh=gh, now=NOW)
            self.assertEqual(h["blockers"], ["orca_unreachable"])
            detail = h["probe_errors"]["orca_unreachable"]
            self.assertTrue(detail.startswith("RuntimeError"))
            self.assertNotIn("secret", detail)
            self.assertNotIn("token=abc", detail)

    def test_heartbeat_unmatched_compares_against_oldest_known_run(self):
        # `completed` is sorted ascending, so completed[0] is the oldest run: only a heartbeat older than every
        # known run is "unmatched"; one older than merely the newest run is plain "stale".
        runs = [
            {"id": "a", "created_at": "2026-12-23T01:00:00Z"},
            {"id": "b", "created_at": "2026-12-23T03:00:00Z"},
        ]
        _, state_between = _classify_heartbeat("2026-12-23T02:00:00Z", runs, NOW, 600)
        self.assertEqual(state_between, "stale")
        _, state_before_all = _classify_heartbeat("2026-12-23T00:30:00Z", runs, NOW, 600)
        self.assertEqual(state_before_all, "unmatched")
        # When run history hit its fetch limit, older runs scrolled off the page: do not misclassify as unmatched.
        _, state_truncated = _classify_heartbeat("2026-12-23T00:30:00Z", runs, NOW, 600, history_truncated=True)
        self.assertEqual(state_truncated, "stale")

    def test_truncated_run_history_preserves_stale_classification_and_resume_grace(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, orca, ids = _env(Path(td))
            orca.automation_run_history = {
                ids["dispatch"]: [
                    {
                        "id": f"r-{idx}",
                        "status": "completed",
                        "created_at": f"2026-12-23T02:{idx:02d}:00Z",
                        "completed_at": f"2026-12-23T02:{idx:02d}:10Z",
                    }
                    for idx in range(health.RUN_HISTORY_LIMIT)
                ]
            }
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-23T01:00:00Z"  # older than all 50 retained runs
            rt["resumed_at"] = "2026-12-23T03:30:00Z"  # within 2400s grace at NOW (03:50)
            save_runtime_state(state, rt)

            graced = check_health(state, orca=orca, gh=gh, now=NOW, stale_heartbeat_seconds=2400)
            self.assertEqual(graced["lanes"]["dispatch"]["heartbeat_state"], "stale")
            self.assertNotIn("missing_or_stale_heartbeat:dispatch", graced["blockers"])
            self.assertIn("dispatch_heartbeat_grace_after_resume", graced["warnings"])

    def test_idle_precheck_refreshes_dispatch_heartbeat_and_settles_expired_schedule(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, orca, _ = _env(Path(td))
            in_win = datetime(2026, 12, 23, 3, 45, 0, tzinfo=timezone.utc)  # Wed 11:45 CST
            pre = run_precheck(state, gh=gh, orca=orca, now=in_win)
            self.assertEqual(pre, {"should_run": False, "reason": "idle_queue"})
            self.assertEqual(load_runtime_state(state)["heartbeats"]["dispatch"], "2026-12-23T03:45:00Z")

            # Watchdog 5 minutes later sees fresh dispatch heartbeat -> no false dispatch_stalled!
            wd = watchdog.run_watchdog(state, orca=orca, gh=gh, now=NOW)
            self.assertTrue(wd["ok"])
            self.assertIsNone(wd["alert_reason"])

            # When actionable work exists, precheck returns should_run=True WITHOUT advancing the heartbeat.
            gh.create_issue(title="otw:[bug] crash", body="b", labels=[TYPE_BUG, STAGE_TODO])
            later = datetime(2026, 12, 23, 3, 55, 0, tzinfo=timezone.utc)
            self.assertTrue(run_precheck(state, gh=gh, orca=orca, now=later)["should_run"])
            self.assertEqual(load_runtime_state(state)["heartbeats"]["dispatch"], "2026-12-23T03:45:00Z")

            # After work hours with an idle queue, precheck settles the schedule into paused zero-token.
            gh.issues.clear()
            after_hours = datetime(2026, 12, 23, 9, 5, 0, tzinfo=timezone.utc)  # Wed 17:05 CST
            pre_after = run_precheck(state, gh=gh, orca=orca, now=after_hours)
            self.assertEqual(pre_after, {"should_run": False, "reason": "work_window_paused"})
            self.assertEqual(load_runtime_state(state)["heartbeats"]["dispatch"], "2026-12-23T09:05:00Z")

    def test_sanitize_exception_redacts_paths_urls_and_truncates(self):
        text = sanitize_exception(ValueError("open /home/u/.config/x/y.json and C:\\a\\b failed https://e.com/p " + "z" * 500))
        self.assertTrue(text.startswith("ValueError: "))
        self.assertNotIn("/home/u", text)
        self.assertNotIn("C:\\a", text)
        self.assertNotIn("e.com", text)
        self.assertLessEqual(len(text), 190)


class WatchdogFixTests(unittest.TestCase):
    def test_fingerprint_and_labels_ignore_volatile_exception_text(self):
        a = watchdog._blocker_fingerprint(["orca_unreachable:RuntimeError boom C:\\x\\1", "latest_run_failed:dispatch"])
        b = watchdog._blocker_fingerprint(["latest_run_failed:dispatch", "orca_unreachable:TimeoutError other /tmp/2"])
        self.assertEqual(a, b)
        self.assertEqual(watchdog._blocker_key("orca_unreachable:RuntimeError boom C:\\x\\1"), "orca_unreachable")
        self.assertEqual(watchdog._blocker_key("latest_run_failed:general_daily"), "latest_run_failed:general_daily")
        detail = watchdog.describe_blocker("orca_unreachable:RuntimeError boom C:\\x\\1")
        self.assertNotIn("C:\\x", detail)
        self.assertNotIn("boom", detail)

    def test_notification_failure_is_reported_and_does_not_lose_state(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, orca, _ = _env(Path(td))
            _enable_orca_bot(state)
            rt = load_runtime_state(state)
            rt["heartbeats"]["dispatch"] = "2026-12-23T01:00:00Z"
            save_runtime_state(state, rt)

            seen_lock_state = []

            def failing_send(home, **kwargs):
                # Must run outside state_lock: the lock file must not be held while talking to Feishu.
                seen_lock_state.append((Path(home) / "state.lock").exists())
                raise RuntimeError("feishu down C:\\secret\\path")

            with patch("watchdog.send_notification", side_effect=failing_send):
                res = watchdog.run_watchdog(state, orca=orca, gh=gh, now=NOW)

            self.assertEqual(seen_lock_state, [False])
            self.assertEqual(res["alert_reason"], "dispatch_stalled")
            self.assertTrue(res["notification_error"].startswith("RuntimeError"))
            self.assertNotIn("C:\\secret", res["notification_error"])
            self.assertFalse(res["ok"])
            live = load_runtime_state(state)
            self.assertIn("watchdog_stalled", live)
            self.assertEqual(live["heartbeats"]["watchdog"], "2026-12-23T03:50:00Z")
            self.assertEqual(live["watchdog_stalled"]["blockers"], ["missing_or_stale_heartbeat:dispatch"])

            # Once dispatch recovers, a failed recovery notification keeps watchdog_stalled so next pass retries.
            live["heartbeats"]["dispatch"] = "2026-12-23T03:49:30Z"
            save_runtime_state(state, live)
            with patch("watchdog.send_notification", side_effect=failing_send):
                rec_fail = watchdog.run_watchdog(state, orca=orca, gh=gh, now=NOW)
            self.assertTrue(rec_fail["ok"])
            self.assertIn("dispatch_recovered", rec_fail["actions"])
            self.assertTrue(rec_fail["notification_error"].startswith("RuntimeError"))
            self.assertIn("watchdog_stalled", load_runtime_state(state))

            rec_ok = watchdog.run_watchdog(state, orca=orca, gh=gh, now=NOW)
            self.assertTrue(rec_ok["ok"])
            self.assertIn("dispatch_recovered", rec_ok["actions"])
            self.assertIsNone(rec_ok["notification_error"])
            self.assertTrue(rec_ok["notification"]["sent"])
            self.assertNotIn("watchdog_stalled", load_runtime_state(state))

    def test_local_time_uses_configured_timezone_with_shanghai_fallback(self):
        tz = watchdog._display_timezone(Path("."), {"timezone": "America/New_York"}, {})
        self.assertEqual(watchdog._format_local_time("2026-12-23T03:00:00Z", tz), "2026-12-22 22:00 EST")
        fallback = watchdog._display_timezone(Path("."), {"timezone": "Not/AZone"}, {})
        self.assertEqual(watchdog._format_local_time("2026-12-23T03:00:00Z", fallback), "2026-12-23 11:00 CST")
        self.assertEqual(watchdog._display_timezone(Path("."), None, {"tz_name": "Europe/Berlin"}), ZoneInfo("Europe/Berlin"))

    def test_main_passes_github_client_so_auth_is_probed(self):
        sentinel = object()
        captured = {}

        def fake_run(home, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "alert_reason": None}

        with patch("watchdog._build_github_client", return_value=sentinel), patch("watchdog.run_watchdog", side_effect=fake_run):
            self.assertEqual(watchdog.main(["--state-dir", "."]), 0)
        self.assertIs(captured["gh"], sentinel)


class DispatcherPriorityTests(unittest.TestCase):
    def test_bracketed_priority_is_found_in_title_prefix_and_bare_titles(self):
        def rank(title, body=""):
            return _qa_issue_priority_rank({"title": title, "body": body})

        self.assertEqual(rank("otw:[qa] [P0] foo"), 0)
        self.assertEqual(rank("[P0] foo"), 0)
        self.assertEqual(rank("otw:[qa] [P2] foo"), 2)
        self.assertEqual(rank("otw:[qa] foo", "模块优先级：P2"), 2)
        self.assertEqual(rank("otw:[qa] foo", "优先级P0"), 0)
        self.assertEqual(rank("otw:[qa] foo", "优先级: `P1`"), 1)
        # Not a priority tag when glued to an identifier.
        self.assertEqual(rank("otw:[qa] ab[P0] foo"), 1)

    def test_body_keywords_do_not_drive_priority_but_title_keywords_do(self):
        self.assertEqual(_qa_issue_priority_rank({"title": "otw:[qa] profile page", "body": "touches billing checkout login"}), 1)
        self.assertEqual(_qa_issue_priority_rank({"title": "otw:[qa] billing-checkout", "body": ""}), 0)

    def test_qa_sessions_never_jump_ahead_of_non_qa_todo_issues(self):
        cfg = {"scope": "s1", "excluded_labels": ["ai-fix"]}
        open_issues = [
            {"number": 5, "title": "otw:[qa] [P1] profile", "body": "", "label_names": [TYPE_QA_SESSION, STAGE_TODO]},
            {"number": 7, "title": "otw:[qa] [P2] telemetry", "body": "", "label_names": [TYPE_QA_SESSION, STAGE_TODO]},
            {"number": 20, "title": "otw:[bug] crash", "body": "", "label_names": [TYPE_BUG, STAGE_TODO]},
            {"number": 30, "title": "otw:[qa] [P0] checkout", "body": "", "label_names": [TYPE_QA_SESSION, STAGE_TODO]},
        ]
        ordered = [row[2]["number"] for row in select_dispatchable_issues(open_issues, {"issues": {}}, cfg)]
        # Non-QA bug (sub-priority 1) is ahead of QA P1/P2 (1.1 / 1.2) and ties with QA P0 by issue number.
        self.assertEqual(ordered, [20, 30, 5, 7])


class CatalogHeuristicTests(unittest.TestCase):
    def test_core_wins_ties_and_cjk_management_is_not_secondary(self):
        def prio(name):
            return feature_priority_rank("", {"id": name, "name": name})[1]

        self.assertEqual(prio("账号管理"), "P0")
        self.assertEqual(prio("订单管理"), "P0")
        self.assertEqual(prio("audit ledger"), "P0")
        self.assertEqual(prio("admin login"), "P0")
        self.assertEqual(prio("后台管理"), "P2")
        self.assertEqual(prio("telemetry"), "P2")
        self.assertEqual(prio("profile"), "P1")

    def _write_manifest(self, repo: Path, items: dict) -> None:
        path = repo / TEST_MANIFEST_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"format": TEST_MANIFEST_FORMAT, "scope": "s1", "items": items}), encoding="utf-8")

    def test_manifest_entry_without_feature_commit_is_unverified_not_stale(self):
        sha = "a" * 40
        feats = [
            {"id": "auth-login", "name": "login", "category": "c", "part_path": "p", "commit": sha, "focus": "", "priority": "P0", "priority_rank": 0},
            {"id": "billing", "name": "billing", "category": "c", "part_path": "p", "commit": sha, "focus": "", "priority": "P0", "priority_rank": 0},
            {"id": "wallet", "name": "wallet", "category": "c", "part_path": "p", "commit": sha, "focus": "", "priority": "P0", "priority_rank": 0},
        ]
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve()
            self._write_manifest(repo, {
                "auth-login": {"status": "covered", "unit": ["t.py"]},  # commit unknown
                "billing": {"status": "covered", "unit": ["t.py"], "feature_commit": "b" * 40},  # really stale
                "wallet": {"status": "covered", "unit": ["t.py"], "feature_commit": sha},  # covered
            })
            with patch.object(feature_catalog, "load_catalog_features", return_value=feats):
                rec = recommend_priority_targets(repo, scope="s1")
            statuses = {t["id"]: t["status"] for t in rec["test_recommended_targets"]}
            self.assertEqual(statuses, {"billing": "stale", "auth-login": "unverified"})

    def test_qa_coverage_prefers_title_and_structured_feature_lines_over_free_body(self):
        feats = [
            {"id": fid, "name": fid, "category": "c", "part_path": "p", "commit": "", "focus": "", "priority": "P0", "priority_rank": 0}
            for fid in ("auth-login", "billing-checkout", "wallet-topup", "chat-room")
        ]
        sessions = [
            # Title names auth-login; the free body merely mentions billing-checkout -> only auth-login is covered.
            {"title": "otw:[qa] auth-login", "body": "also compare with billing-checkout", "state": "OPEN"},
            # Structured line names wallet-topup.
            {"title": "otw:[qa] misc", "body": "intro text\n- feature: wallet-topup\nchat-room mentioned in prose", "state": "OPEN"},
            # Nothing structured/in title -> fall back to free body text.
            {"title": "otw:[qa] session", "body": "exploring chat-room flows", "state": "CLOSED"},
        ]
        with tempfile.TemporaryDirectory() as td, patch.object(feature_catalog, "load_catalog_features", return_value=feats):
            rec = recommend_priority_targets(Path(td).resolve(), qa_sessions=sessions, limit=10)
        ids = [t["id"] for t in rec["qa_recommended_targets"]]
        self.assertNotIn("auth-login", ids)  # open session
        self.assertNotIn("wallet-topup", ids)  # open session via structured line
        self.assertIn("billing-checkout", ids)  # only mentioned in free body of another session's title-matched issue
        self.assertEqual(
            {t["id"]: t["qa_status"] for t in rec["qa_recommended_targets"]},
            {"billing-checkout": "uncovered", "chat-room": "revisit"},
        )


class FeishuAndStateTests(unittest.TestCase):
    def test_reason_line_is_prefix_matched_and_dedupe_state_written_under_lock(self):
        self.assertTrue(_is_reason_line("**原因**：xxx"))
        self.assertTrue(_is_reason_line("原因：xxx"))
        self.assertFalse(_is_reason_line("**说明**：原因未知"))
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            _enable_orca_bot(home)
            orca = FakeOrcaClient()
            send_notification(home, event="system_block", reason="dispatch_stalled", lines=["**说明**：原因待查"], dedupe_key="k1", orca=orca)
            self.assertIn("**原因**：健康检查发现待核实的问题", orca.bot_posts[-1]["message"])
            send_notification(home, event="system_block", reason="dispatch_stalled", lines=["**原因**：自定义原因"], dedupe_key="k2", orca=orca)
            self.assertEqual(orca.bot_posts[-1]["message"].count("**原因**"), 1)
            again = send_notification(home, event="system_block", reason="dispatch_stalled", lines=["x"], dedupe_key="k1", orca=orca)
            self.assertEqual(again["reason"], "deduplicated")
            sent = json.loads((home / "feishu-notify-state.json").read_text(encoding="utf-8"))["sent"]
            self.assertEqual(sorted(sent), ["k1", "k2"])
            self.assertFalse((home / "feishu-notify.lock").exists())

    def test_release_import_smoke_allows_user_site_and_reports_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            src = home / "src"
            (src / "scripts").mkdir(parents=True)
            (src / "scripts" / "ok_mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            calls = []

            def ok_run(cmd, **kwargs):
                calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(state_store.subprocess, "run", side_effect=ok_run):
                publish_release(home / "h1", source_root=src, apply=True)
            argv = calls[0]
            self.assertNotIn("-I", argv)  # -I implies -s and hides tzdata installed in the user site
            self.assertNotIn("-s", argv)
            self.assertIn("-E", argv)
            self.assertIn("-B", argv)

            def timeout_run(cmd, **kwargs):
                raise subprocess.TimeoutExpired(cmd, 30)

            with patch.object(state_store.subprocess, "run", side_effect=timeout_run):
                with self.assertRaisesRegex(ImportError, "timed out"):
                    publish_release(home / "h2", source_root=src, apply=True)
            releases = home / "h2" / "releases"
            self.assertEqual([p.name for p in releases.iterdir()] if releases.exists() else [], [])


class GeneralQualityAndIntakeTests(unittest.TestCase):
    def test_quality_mode_sanitizes_catalog_error_and_flags_local_checkout(self):
        with tempfile.TemporaryDirectory() as td:
            state, repo, _, gh, orca, _ = _env(Path(td))
            idx = repo / CATALOG_INDEX_PATH
            idx.parent.mkdir(parents=True, exist_ok=True)
            idx.write_text("{}", encoding="utf-8")
            with patch.object(feature_catalog, "recommend_priority_targets", side_effect=ValueError(f"bad file {idx}")):
                out = run_general(state, mode="quality", gh=gh, orca=orca, now=NOW)
            self.assertIn("catalog_error", out)
            self.assertNotIn(str(repo), out["catalog_error"])
            self.assertNotIn("index.json", out["catalog_error"])
            self.assertEqual(out["catalog_source"], "local_repo_checkout")
            self.assertIn("repo_dir", out["catalog_note"])
            self.assertIn("catalog_file_updated_at", out)

    def test_deprecated_refactor_kind_maps_to_opt(self):
        with tempfile.TemporaryDirectory() as td:
            state, _, _, gh, _, _ = _env(Path(td))
            in_win = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
            res = create_finding_issue(state, kind="refactor", title="拆分鉴权模块", body="b", source="qabot", gh=gh, now=in_win)
            self.assertTrue(res["created"])
            self.assertEqual(res["title"], "otw:[opt] 拆分鉴权模块")
            self.assertIn(TYPE_OPTIMIZATION, res["labels"])

    def test_feishu_channel_dedupe_finding_type_filter_unblock_state_set_identity_and_clean_3way_sync(self):
        from contracts import LABEL_NEED_HUMAN, STAGE_TODO, TYPE_CI_REPAIR, TYPE_QA_SESSION, TYPE_TESTCASE
        from dev_checks import execute_check_commands, run_dev_checks
        from fixture_env import create_test_repo, run_git, seed_installation
        from general_control import execute_control
        from installation_sets import write_set_descriptor
        from issue_workspace import ensure_issue_worktree, sync_worktree_to_target
        from state_store import load_runtime_state, save_runtime_state

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            in_win = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Secondary `general-feishu-notify.json` dedupe does NOT suppress primary `feishu-notify.json`!
            _enable_orca_bot(state)
            (state / "general-feishu-notify.json").write_text(
                (state / "feishu-notify.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            r_gen = send_notification(
                state, event="general_patrol", lines=["g"], dedupe_key="shared-k",
                orca=orca, config_filename="general-feishu-notify.json",
            )
            r_pri = send_notification(
                state, event="system_block", reason="dispatch_stalled", lines=["p"], dedupe_key="shared-k",
                orca=orca, config_filename="feishu-notify.json",
            )
            self.assertTrue(r_gen["sent"])
            self.assertTrue(r_pri["sent"])

            # 2. Open QA exploration session does NOT suppress creating a bug or testcase with the same normalized title!
            gh.create_issue(
                title="otw:[qa] [P0] auth-login",
                body=f"<!-- otw:{json.dumps({'scope': cfg['scope']})} -->",
                labels=[TYPE_QA_SESSION, STAGE_TODO],
            )
            bug_res = create_finding_issue(state, kind="bug", title="[P0] auth-login", body="b", source="qabot", gh=gh, now=in_win)
            tc_res = create_finding_issue(state, kind="testcase", title="[P0] auth-login", body="t", source="issuebot", gh=gh, now=in_win)
            self.assertTrue(bug_res["created"])
            self.assertTrue(tc_res["created"])
            self.assertIn(TYPE_TESTCASE, tc_res["labels"])

            # 3. general_control --unblock clears `qa_retry` and flips `ci_origin_escalated` -> `ci_origin_human_resumed`
            ci_issue = gh.create_issue(
                title="otw:[ci] fix main",
                body="ci",
                labels=[TYPE_CI_REPAIR, STAGE_TODO, LABEL_NEED_HUMAN],
            )
            rt = load_runtime_state(state)
            rt["issues"][str(ci_issue["number"])] = {
                "issue_number": ci_issue["number"],
                "stage": STAGE_TODO,
                "qa_retry": {"wait_account": 2},
                "ci_origin_escalated": True,
            }
            save_runtime_state(state, rt)
            prev = execute_control(state, unblock=ci_issue["number"], gh=gh, orca=orca, now=in_win)
            execute_control(state, unblock=ci_issue["number"], apply=True, confirm=prev["confirm"], gh=gh, orca=orca, now=in_win)
            unblocked_rec = load_runtime_state(state)["issues"][str(ci_issue["number"])]
            self.assertNotIn("qa_retry", unblocked_rec)
            self.assertNotIn("ci_origin_escalated", unblocked_rec)
            self.assertTrue(unblocked_rec["ci_origin_human_resumed"])

            # 4. write_set_descriptor rejects repository or branch change on an existing set
            write_set_descriptor(state, set_id="default", base_dir=state, config=cfg)
            with self.assertRaisesRegex(ValueError, "repository identity changed"):
                write_set_descriptor(state, set_id="default", base_dir=state, config={**cfg, "repository": "acme/other"})
            with self.assertRaisesRegex(ValueError, "branch identity changed"):
                write_set_descriptor(state, set_id="default", base_dir=state, config={**cfg, "branch": "develop"})

            # 5. dev_checks does NOT store install commands in `<tree_sha>.json` and persists `candidate` to `state.json`
            cache_dir = root / "tree-cache"
            tree_dummy = "1" * 40
            execute_check_commands(
                repo,
                ['python -c "import sys" # pip install noop', 'python -c "print(123)"'],
                tree_sha=tree_dummy,
                cache_dir=cache_dir,
            )
            cached_cmds = json.loads((cache_dir / f"{tree_dummy}.json").read_text(encoding="utf-8"))["commands"]
            self.assertEqual(len(cached_cmds), 1)
            self.assertNotIn("pip install", next(iter(cached_cmds.values()))["command"])

            ws = ensure_issue_worktree(repo, cfg, ci_issue["number"], ci_issue["title"])
            wt = Path(ws["path"])
            rt = load_runtime_state(state)
            rt["issues"][str(ci_issue["number"])]["workspace"] = ws
            save_runtime_state(state, rt)
            (wt / "patched.py").write_text("P = 1\n", encoding="utf-8")
            run_git(wt, "add", "patched.py")
            dc = run_dev_checks(
                wt, repository=cfg["repository"], branch=cfg["branch"],
                issue_number=ci_issue["number"], ticket="tk-persist", base_sha=ws["base_sha"], state_dir=state,
            )
            self.assertTrue(dc["ok"])
            self.assertEqual(load_runtime_state(state)["issues"][str(ci_issue["number"])]["candidate"]["tree_sha"], dc["candidate"]["tree_sha"])

            # 6. sync_worktree_to_target advances base cleanly onto latest origin/main
            (repo / "upstream_only.txt").write_text("u\n", encoding="utf-8")
            run_git(repo, "add", "upstream_only.txt")
            run_git(repo, "commit", "-m", "advance main")
            run_git(repo, "push", "origin", "main")
            latest_main = run_git(repo, "rev-parse", "HEAD")
            synced = sync_worktree_to_target(state, ci_issue["number"])
            self.assertTrue(synced["ok"], synced)
            self.assertEqual(synced["base_sha"], latest_main)


if __name__ == "__main__":
    unittest.main()
