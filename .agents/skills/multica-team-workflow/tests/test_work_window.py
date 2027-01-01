import copy
import json
import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import native_dispatch as nd
import native_health as health
import dispatch_runtime
import work_window as ww
import issue_intake
import queue_drain
import worker_context
from native_autopilots import legacy_scan_spec, rule_specs
from native_contract import (
    WORK_MODE_KEY,
    WORK_MODE_MARKER,
    parse_work_mode,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    WORK_WINDOW_MARKER,
    build_work_schedule,
    default_work_schedule,
    encode_work_schedule,
    encode_work_window,
    parse_duration_seconds,
    parse_pause_at,
    parse_work_days,
    parse_work_schedule,
    parse_work_window,
    parse_work_window_range,
    work_schedule_state,
)
from resources import save
import test_native
import test_native_dispatch as tnd


def legacy_work_schedule():
    """Keep coverage for saved weekday 09:00-17:00 single-window schedules."""
    return parse_work_schedule(dict(version=1, enabled=True, start="09:00", end="17:00",
                                    days=["mon", "tue", "wed", "thu", "fri"], timezone="Asia/Shanghai"))


class WorkWindowParsingTests(unittest.TestCase):
    def test_work_mode_defaults_and_validation(self):
        for raw in (None, "", "explore"):
            self.assertEqual(parse_work_mode(raw), "explore")
        self.assertEqual(parse_work_mode("existing-only"), "existing-only")
        for raw in ("drain", "off", True, {}, []):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_work_mode(raw)

    def test_drain_requires_fixed_unique_ids_and_no_deadline(self):
        for delta in ({}, {"issue_ids":"one"}, {"issue_ids":[""]}, {"issue_ids":["x","x"]},
                      {"issue_ids":[], "pause_at":"2026-12-19T04:00:00Z"}):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                parse_work_window(dict(state="armed", mode="drain", **delta))

    def test_parse_duration_seconds_valid_and_invalid(self):
        self.assertEqual(parse_duration_seconds("90m"), 5400)
        self.assertEqual(parse_duration_seconds("2h"), 7200)
        self.assertEqual(parse_duration_seconds("1.5h"), 5400)
        self.assertEqual(parse_duration_seconds("2h30m"), 9000)
        self.assertEqual(parse_duration_seconds("1d2h15m"), 86400 + 7200 + 900)
        self.assertEqual(parse_duration_seconds("2 hours"), 7200)
        for bad in ("", "120", "0m", "-2h", "30s", "0.5m", "31d", "1h2h", "abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_duration_seconds(bad)

    def test_parse_pause_at_time_of_day_and_iso(self):
        # 2026-12-19 09:30:00+08:00 == 2026-12-19 01:30:00Z
        now = datetime(2026, 12, 19, 1, 30, 0, tzinfo=timezone.utc)
        dt, tz, rolled = parse_pause_at("18:00", now=now)
        self.assertEqual(tz, "Asia/Shanghai")
        self.assertFalse(rolled)
        self.assertEqual(dt, datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc))

        # Earlier time-of-day rolls to next day
        dt2, _, rolled2 = parse_pause_at("09:00", now=now)
        self.assertTrue(rolled2)
        self.assertEqual(dt2, datetime(2026, 12, 20, 1, 0, 0, tzinfo=timezone.utc))

        # Explicit naive date+time uses timezone
        dt3, _, rolled3 = parse_pause_at("2026-12-19 18:30", now=now)
        self.assertFalse(rolled3)
        self.assertEqual(dt3, datetime(2026, 12, 19, 10, 30, 0, tzinfo=timezone.utc))

        # Explicit UTC ISO
        dt4, _, _ = parse_pause_at("2026-12-19T12:00:00Z", now=now)
        self.assertEqual(dt4, datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc))

        # Past explicit datetime rejected
        with self.assertRaises(ValueError):
            parse_pause_at("2026-12-19 09:00", now=now)
        # Too far in the future rejected
        with self.assertRaises(ValueError):
            parse_pause_at("2027-02-01 18:00", now=now)
        # Invalid timezone rejected
        with self.assertRaises(ValueError):
            parse_pause_at("18:00", now=now, timezone_name="Mars/Olympus")


class NativeDispatchWorkWindowTests(unittest.TestCase):
    def test_existing_only_keeps_legacy_qa_and_manual_intake_without_new_exploration(self):
        import test_qa_paths
        io = test_qa_paths.catalog([test_qa_paths.path()])
        io.now_dt = datetime(2026, 12, 22, 2, tzinfo=timezone.utc)
        meta = io.issues[io.config["control_issue"]]["metadata"]
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        meta[WORK_MODE_KEY] = "existing-only"
        io.add_issue("old-qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        first = test_qa_paths.dispatch(io)
        self.assertEqual(first["work_mode"], "existing-only")
        self.assertEqual(first["dispatched"], 1)
        self.assertEqual(io.issues["old-qa"]["assignee_id"], "agent-qa")
        self.assertNotIn("drain", json.loads(io.issues["old-qa"]["metadata"]["mtw_native_claim"]))
        self.assertFalse(test_qa_paths.sessions(io))
        # Manual Issuebot creates still use the ordinary intake gate.
        actual_gate = queue_drain.intake_closed
        with patch.object(queue_drain, "intake_closed", side_effect=lambda m, now=None: actual_gate(m, io.now())):
            self.assertTrue(issue_intake.create(io.cli, io.config["project"], io.scope,
                                               "mtw:[bug] 手工新增", "复现步骤")["id"])

    def test_existing_only_idle_does_not_probe_or_pause_and_explicit_explore_restores_creation(self):
        import test_qa_paths
        io = test_qa_paths.catalog([test_qa_paths.path()])
        io.now_dt = datetime(2026, 12, 22, 2, tzinfo=timezone.utc)
        meta = io.issues[io.config["control_issue"]]["metadata"]
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        meta[WORK_MODE_KEY] = "existing-only"
        for _ in range(2):
            report = test_qa_paths.dispatch(io)
            self.assertEqual(report["exit_reason"], "completed")
            self.assertFalse(test_qa_paths.sessions(io))
        self.assertFalse(io.gh_calls)
        self.assertNotIn("mtw_native_operator_hold", meta)
        meta[WORK_MODE_KEY] = "explore"
        test_qa_paths.dispatch(io)
        self.assertEqual(len(test_qa_paths.sessions(io)), 1)

    def test_existing_only_keeps_work_schedule_cutoff_and_defers_late_manual_ticket(self):
        cfg, io = self.make_io(datetime(2026, 12, 22, 9, 0, 5, tzinfo=timezone.utc))
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_MODE_KEY] = "existing-only"
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        for iid, created in (("old", "2026-12-22T08:00:00Z"), ("late", "2026-12-22T09:00:01Z")):
            row = io.add_issue(iid, labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                               metadata={"mtw_native_scope": io.scope})
            row["created_at"] = created
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(parse_work_window(meta[WORK_WINDOW_KEY])["issue_ids"], ["old"])
        self.assertEqual(io.issues["old"]["assignee_id"], "agent-dev")
        self.assertIsNone(io.issues["late"]["assignee_id"])
        self.assertEqual(result["work_mode"], "existing-only")
        self.assertEqual(meta[WORK_MODE_KEY], "existing-only")

    def test_invalid_work_mode_blocks_dispatch(self):
        cfg, io = self.make_io()
        io.issues[cfg["control_issue"]]["metadata"][WORK_MODE_KEY] = "unknown"
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "invalid_work_mode")
        self.assertEqual(report["dispatched"], 0)

    def test_existing_only_without_any_work_window_blocks_dispatch(self):
        cfg, io = self.make_io()
        io.issues[cfg["control_issue"]]["metadata"][WORK_MODE_KEY] = "existing-only"
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "work_mode_requires_window")
        self.assertEqual(report["dispatched"], 0)

    def make_io(self, now=None, *, with_scan=True):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=now or datetime(2026, 12, 19, 10, 0, 0, tzinfo=timezone.utc))
        if with_scan:
            scan_spec = legacy_scan_spec(cfg)
            io.autopilots["ap-scan"] = {
                "id": "ap-scan",
                "workspace_id": cfg["workspace"],
                "project_id": cfg["project"],
                "title": scan_spec["title"],
                "description": scan_spec["prompt"],
                "execution_mode": "run_only",
                "assignee_id": "agent-scan",
                "status": "active",
            }
            io.ap_runs["ap-scan"] = []
        return cfg, io

    def drain(self, io, *ids):
        meta = io.issues[io.config["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1, state="armed", mode="drain", issue_ids=list(ids), timezone="UTC"))
        return meta

    def test_drain_limits_both_lanes_and_never_creates(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "old-bug", "old-qa")
        meta.pop("mtw_native_ci_heartbeat")
        for prefix in ("old", "new"):
            io.add_issue(prefix+"-bug", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                         metadata={"mtw_native_scope": io.scope})
            io.add_issue(prefix+"-qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        for lane in ("dev", "qa"):
            report = nd.NativeDispatcher(cfg, mode=lane, io=io).run()
            self.assertEqual(report["dispatched"], 1)
            self.assertFalse(report["drain"]["ready"])
        self.assertEqual(io.issues["old-bug"]["assignee_id"], "agent-dev")
        self.assertEqual(io.issues["old-qa"]["assignee_id"], "agent-qa")
        self.assertIs(json.loads(io.issues["old-qa"]["metadata"]["mtw_native_claim"])["drain"], True)
        self.assertNotIn("drain", json.loads(io.issues["old-bug"]["metadata"]["mtw_native_claim"]))
        for key in ("new-bug", "new-qa"):
            self.assertIsNone(io.issues[key]["assignee_id"])
        # Existing QA tickets still obey archive rules while draining. Only
        # the branch ref and catalog may be read; no code exploration starts.
        self.assertTrue(all(c[0] == "api" and any(path in c[1] for path in (
            "/git/ref/heads/", "/contents/.mtw/features/")) for c in io.gh_calls))
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_drain_idle_qa_skips_deployment_and_catalog_when_only_dev_work_remains(self):
        import test_qa_paths

        io = test_qa_paths.catalog([test_qa_paths.path()])
        io.config["qa_deploy_precheck"] = True
        self.drain(io, "bug")
        io.add_issue("bug", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})
        report = nd.NativeDispatcher(io.config, mode="qa", io=io).run()
        self.assertEqual(report["drain"]["remaining"], ["BUG"])
        self.assertFalse(io.gh_calls)
        self.assertFalse(test_qa_paths.sessions(io))

    def test_scheduled_drain_adopts_exact_regression_of_closed_parent_once(self):
        cfg, io = self.make_io()
        ctrl = self.drain(io, "parent")
        window = dict(parse_work_window(ctrl[WORK_WINDOW_KEY]), origin="schedule",
                      intake_until="2026-12-18T09:59:00Z", armed_at="2026-12-18T10:00:00Z")
        ctrl[WORK_WINDOW_KEY] = encode_work_window(window)
        base = "b" * 40
        title = "mtw:[bug] [基线回归] 修复 PARENT 验收发现的既有测试失败"
        body = queue_drain.marked_body(f"MTW_TEST example\n  failure\n\nMTW_BASELINE parent {base}",
                                      "MTW_FOLLOWUP " + "a" * 32, io.scope, title)
        child = io.add_issue("child", creator_id="agent-verify", description=body, title=title,
                             labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:verifybot"),
                             metadata=dict(mtw_native_scope=io.scope))
        parent = io.add_issue("parent", status="done", labels=("mtw:type:optimization",),
                              metadata=dict(mtw_native_scope=io.scope, mtw_baseline_regression=json.dumps(dict(
                                  ticket="101.test.verify.agent-verify", base=base, issue="child", identifier="CHILD"))))
        late = io.add_issue("late", creator_id="agent-issue", labels=("mtw:type:bug", "mtw:source:issuebot"),
                            metadata=dict(mtw_native_scope=io.scope))
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        def additions(batch=window):
            return nd.dispatch_recovery.drain_followups(d, batch, io.issues)
        self.assertEqual(additions(), {"child"})
        self.assertFalse(additions(dict(window, origin="manual")))
        self.assertFalse(additions(dict(window, state="paused")))
        self.assertFalse(additions(dict(window, issue_ids=["late"])))
        for row, change in ((parent["metadata"], dict(mtw_baseline_regression="{}")),
                            (child, dict(description=body.replace("example", "tampered"))),
                            (child, dict(creator_id="agent-issue")), (child, dict(labels=[])),
                            (child, dict(created_at="2026-12-18T09:00:00Z")),
                            (child["metadata"], dict(mtw_native_scope="foreign"))):
            with self.subTest(change=change), patch.dict(row, change):
                self.assertFalse(additions())
        # A worker can publish the receipt after the first inventory but before pause.
        original = queue_drain.inventory
        def before_receipt(*args):
            rows = original(*args)
            rows["parent"]["metadata"].pop("mtw_baseline_regression")
            return rows
        with patch.object(queue_drain, "inventory", side_effect=[
                before_receipt(cfg["project"], io.cli), original(cfg["project"], io.cli)]):
            raced = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertFalse(raced["drain"]["ready"])
        self.assertTrue(raced["drain"]["pending"])
        self.assertEqual(parse_work_window(ctrl[WORK_WINDOW_KEY])["state"], "armed")
        result = d.run()
        self.assertEqual(result["drain"]["remaining"], ["CHILD"])
        self.assertFalse(result["drain"]["ready"])
        self.assertEqual(parse_work_window(ctrl[WORK_WINDOW_KEY]), dict(window, issue_ids=["child", "parent"]))
        for _ in range(2):
            nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(child["assignee_id"], "agent-dev")
        self.assertEqual(len(io.runs["child"]), 1)
        self.assertIsNone(late["assignee_id"])
        self.assertTrue(queue_drain.intake_closed(ctrl))

    def test_testcase_dependencies_only_import_confirmed_issuebot_bugs(self):
        cfg, io = self.make_io()
        ticket = "100.test.issue.agent-issue"
        window = dict(state="armed", mode="drain", origin="schedule", issue_ids=["parent"],
                      intake_until="2026-12-18T09:00:00Z")
        parent = io.add_issue("parent", labels=("mtw:type:testcase",), metadata=dict(
            mtw_native_scope=io.scope, mtw_ticket=ticket, mtw_consumed=ticket,
            mtw_testcase_dependencies=json.dumps(dict(ticket=ticket, bugs=["child"]))))
        title = "mtw:[bug] 业务回归"
        child = io.add_issue("child", creator_id="agent-issue", title=title, status="backlog",
                             description=queue_drain.marked_body("details", "MTW_ISSUE " + "f"*32, io.scope, title),
                             labels=("mtw:type:bug", "mtw:source:issuebot"), metadata=dict(mtw_native_scope=io.scope))
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        self.assertEqual(nd.dispatch_recovery.drain_followups(d, window, io.issues), {"child"})
        with patch.dict(parent["metadata"], mtw_consumed="old"):
            self.assertFalse(nd.dispatch_recovery.drain_followups(d, window, io.issues))
        with patch.dict(child, creator_id="other"):
            self.assertFalse(nd.dispatch_recovery.drain_followups(d, window, io.issues))

    def test_drain_finishes_handoff_and_reports_without_touching_blocked_or_human(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "human", "dep", "blocked", "tested")
        io.add_issue("human", labels=("mtw:need-human", "mtw:type:qa-session"))
        io.add_issue("dep", labels=("mtw:type:qa-session",))["blocked_count"] = 1
        io.add_issue("blocked", status="blocked", labels=("mtw:type:qa-session",))
        before = {k: copy.deepcopy(io.issues[k]) for k in ("human", "dep", "blocked")}
        io.add_issue("tested", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        task = io.issues["tested"]["metadata"]
        task["mtw_result"] = task["mtw_ticket"] + ":done"
        io.runs["tested"][0]["status"] = "completed"
        io.autopilots["ap-scan"]["status"] = "paused"
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(io.issues["tested"]["status"], "done")
        self.assertEqual(meta["mtw_native_activation"], "paused")
        for key in before:
            self.assertEqual(io.issues[key], before[key])
        window = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(window["report"]["deferred"],
                         {"HUMAN":"need_human", "DEP":"blocked", "BLOCKED":"blocked"})
        self.assertEqual(set(window["paused_autopilot_ids"]), {"ap-dev", "ap-qa", "ap-qa_handoff"})

    def test_drain_waits_for_active_run_missing_issue_merge_and_intake(self):
        for problem in ("active", "missing", "handoff", "merge", "finding"):
            with self.subTest(problem=problem):
                cfg, io = self.make_io()
                meta = self.drain(io, "last")
                if problem != "missing":
                    io.add_issue("last", status="done")
                if problem == "active":
                    io.runs["last"] = [dict(id="run", status="running")]
                if problem == "handoff":
                    io.issues["last"]["metadata"]["mtw_native_handoff"] = "pending"
                if problem == "merge":
                    meta[nd.MERGE_SLOT_KEY] = "pending"
                if problem == "finding":
                    meta["mtw_finding.abc"] = "qa"
                result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
                self.assertFalse(result["drain"]["ready"])
                self.assertNotIn("mtw_native_operator_hold", meta)

    def test_empty_drain_and_issuebot_intake(self):
        cfg, io = self.make_io()
        meta = self.drain(io)
        def submit():
            return issue_intake.create(io.cli, cfg["project"], io.scope, "mtw:[bug] test", "steps")
        self.assertEqual(submit(), dict(status="draining"))
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(submit(), dict(status="draining"))
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
        del meta[WORK_WINDOW_KEY]
        self.assertTrue(submit()["id"])

    def test_reopened_during_run_check_prevents_pause(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "last")
        io.add_issue("last", status="done", labels=("mtw:type:qa-session",))
        original = io.cli
        def reopen(*args, **kwargs):
            if args[:3] == ("issue", "runs", "last"):
                io.issues["last"]["status"] = "todo"
            return original(*args, **kwargs)
        with patch.object(io, "cli", side_effect=reopen):
            result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["remaining"], ["LAST"])
        self.assertNotIn("mtw_native_operator_hold", meta)

    def test_paused_worker_pool_is_reported_without_changing_issue(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "one")
        meta["mtw_dispatch_pause.agent-qa"] = "paused"
        io.add_issue("one", labels=("mtw:type:qa-session",))
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["drain"]["deferred"], {"ONE": "worker_pool_paused"})
        self.assertEqual(io.issues["one"]["status"], "todo")

    def test_drain_snapshot_scope_and_retry(self):
        cfg, io = self.make_io()
        io.agents[0]["instructions"] += "\n" + nd.qa_paths.PATH_MARKER
        item = io.add_issue("qa", labels=("mtw:type:qa-session",), metadata=dict(
            mtw_native_scope=io.scope, mtw_ticket="ticket",
            mtw_consumed="ticket", mtw_qa_retry=json.dumps(dict(
                ticket="ticket", count=1, retry_at=int(io.now().timestamp())+90, reason="wait_fixture"))))
        io.add_issue("foreign", labels=("mtw:type:bug",), metadata={"mtw_native_scope": "other"})
        io.add_issue("unmanaged", creator_type="member")
        io.add_issue("cancelled", status="cancelled", labels=("mtw:type:qa-session",))
        ids = queue_drain.snapshot(io.issues, io.scope, cfg["control_issue"])
        self.assertEqual(ids, ["qa"])
        self.drain(io, *ids)
        for mode in ("dev", "qa"):
            report = nd.NativeDispatcher(cfg, mode=mode, io=io).run()
            self.assertEqual(report["drain"]["deferred"], {})
            self.assertEqual(report["drain"]["remaining"], ["QA"])
            self.assertFalse(report["drain"]["ready"])
            self.assertEqual(report["dispatched"], 0)
            self.assertTrue(all(ap["status"] == "active" for ap in io.autopilots.values()))
        io.now_dt += timedelta(seconds=90)
        self.assertEqual(nd.NativeDispatcher(cfg, mode="qa", io=io).run()["dispatched"], 1)
        self.assertNotEqual(item["metadata"]["mtw_ticket"], "ticket")
        self.assertEqual(item["metadata"]["mtw_consumed"], "ticket")
        self.assertEqual(nd.NativeDispatcher(cfg, mode="qa", io=io).run()["dispatched"], 0)
        self.assertEqual(len(io.runs["qa"]), 1)
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
        item["metadata"]["mtw_result"] = item["metadata"]["mtw_ticket"] + ":done"
        io.runs["qa"][0]["status"] = "completed"
        final = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(final["exit_reason"], "work_window_paused")
        self.assertEqual(item["status"], "done")

    def test_timed_drain_keeps_future_retries_but_identifies_real_gaps(self):
        import test_qa_paths
        for lane in ("dev", "qa"):
            io = test_qa_paths.catalog([test_qa_paths.path()])
            ctrl = io.issues["ctrl-1"]["metadata"]
            ctrl[WORK_WINDOW_KEY] = encode_work_window(dict(
                state="armed", mode="run_for", timezone="UTC", duration_seconds=3600,
                armed_at=nd.format_utc(io.now()-timedelta(hours=1)), pause_at=nd.format_utc(io.now())))
            for key, reason in enumerate(nd.qa_paths.WAIT_SECONDS):
                iid = str(key)
                io.add_issue(iid, labels=("mtw:type:qa-session",), metadata=dict(
                    mtw_native_scope=io.scope, mtw_ticket=iid, mtw_consumed=iid,
                    mtw_qa_retry=json.dumps(dict(ticket=iid, count=1, reason=reason,
                                               retry_at=int(io.now().timestamp())+3600))))
            io.add_issue("gap", labels=("mtw:type:qa-session",),
                         title="mtw:[qa] billing-membership-checkout-ledger",
                         metadata=dict(mtw_native_scope=io.scope, mtw_ticket="g", mtw_consumed="g",
                                       mtw_qa_retry=json.dumps(dict(ticket="g", count=2, reason="wait_guard",
                                                                  retry_at=int(io.now().timestamp())+3600))))
            result = nd.NativeDispatcher(io.config, mode=lane, io=io).run()
            self.assertEqual(result["drain"]["remaining"], ["0", "1", "2", "3"])
            self.assertEqual(result["drain"]["deferred"], {"GAP": "qa_gap:paid"})
            self.assertEqual(result["dispatched"], 0)
            self.assertFalse(result["drain"]["ready"])
            self.assertNotIn("mtw_native_operator_hold", ctrl)

    def test_overnight_qa_wait_does_not_hold_drain_or_lose_retry(self):
        now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        opening = datetime(2026, 12, 30, 1, 0, tzinfo=timezone.utc)
        for lane in ("dev", "qa"):
            cfg, io = self.make_io(now=now)
            ctrl = self.drain(io, "guard")
            ctrl[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
            window = dict(parse_work_window(ctrl[WORK_WINDOW_KEY]), origin="schedule",
                          armed_at="2026-12-29T09:00:11Z")
            ctrl[WORK_WINDOW_KEY] = encode_work_window(window)
            record = dict(ticket="t", reason="wait_guard", count=7, retry_at=int(opening.timestamp()) + 36000)
            item = io.add_issue("guard", labels=("mtw:type:explore", "mtw:source:issuebot"),
                                metadata=dict(mtw_native_scope=io.scope, mtw_ticket="t", mtw_consumed="t",
                                              mtw_result="t:wait_guard", mtw_qa_retry=json.dumps(record)))
            before = copy.deepcopy(item)
            with patch.dict(item["metadata"], mtw_qa_retry=json.dumps(dict(record, retry_at=int(opening.timestamp())-1))):
                self.assertIsNone(queue_drain.deferred_retry(item, ctrl, now))
            with patch.dict(item["metadata"], mtw_consumed="old"):
                self.assertIsNone(queue_drain.deferred_retry(item, ctrl, now))
            with patch.dict(item, assignee_id="busy"):
                self.assertIsNone(queue_drain.deferred_retry(item, ctrl, now))
            ts = int(now.timestamp())
            claim = json.dumps(dict(ticket="t", run_id="run", role="qa"))
            repair = dict(scope=io.scope, case="a"*32, ticket="t", run="run", since=ts, until=ts+1200)
            with patch.dict(item["metadata"], mtw_native_claim=claim, mtw_qa_repair=json.dumps(repair)):
                self.assertFalse(queue_drain.progress(window, io.issues, ctrl, set(), now)["ready"])
                self.assertTrue(queue_drain.progress(window, io.issues, ctrl, set(), now+timedelta(minutes=20))["ready"])
            with patch.dict(ctrl, {WORK_WINDOW_KEY: encode_work_window(dict(window, origin="manual"))}):
                self.assertIsNone(queue_drain.deferred_retry(item, ctrl, now))
            self.assertIsNone(queue_drain.deferred_retry(item, ctrl, opening))
            report = nd.NativeDispatcher(cfg, mode=lane, io=io).run()
            self.assertEqual(report["exit_reason"], "work_window_paused")
            self.assertEqual(report["drain"]["deferred"], {"GUARD": "qa_retry_next_window"})
            self.assertEqual(item, before)
            self.assertFalse(io.runs["guard"])

    def test_off_hours_drain_defers_confirmed_benefit_wait_and_resumes_on_open(self):
        # DOKI-134: the second benefit check backed off 12h, expiring on Sunday.
        for lane in ("dev", "qa"):
            with self.subTest(lane=lane):
                cfg, io = self.make_io(now=datetime(2026, 12, 26, 22, 15, tzinfo=timezone.utc))
                cfg["unified_intake"] = lane == "dev"
                io.agents[0]["instructions"] += "\n" + nd.qa_paths.PATH_MARKER
                ctrl = self.drain(io, "story", "other")
                ctrl[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
                ctrl[WORK_WINDOW_KEY] = encode_work_window(dict(
                    parse_work_window(ctrl[WORK_WINDOW_KEY]), origin="schedule",
                    armed_at="2026-12-26T15:47:37Z"))
                retry = dict(ticket="prior", count=2, reason="wait_benefit",
                             retry_at=int(io.now().timestamp()) - 180)
                story = io.add_issue("story", labels=("mtw:type:explore", "mtw:source:issuebot"),
                                     metadata=dict(mtw_native_scope=io.scope, mtw_ticket="prior",
                                                   mtw_consumed="prior", mtw_result="prior:wait_benefit",
                                                   mtw_qa_retry=json.dumps(retry)))
                before = copy.deepcopy(story)
                other = io.add_issue("other", labels=("mtw:type:qa-session",),
                                     metadata={"mtw_native_scope": io.scope})
                for minutes in (0, 10, 15):
                    io.now_dt += timedelta(minutes=minutes)
                    result = nd.NativeDispatcher(cfg, mode=lane, io=io).run()
                    self.assertEqual(result["drain"]["deferred"], {"STORY": "qa_wait_benefit"})
                    self.assertEqual(result["drain"]["remaining"], ["OTHER"])
                    self.assertEqual(story, before)
                    self.assertFalse(io.runs["story"])
                    self.assertEqual(other["assignee_id"], "agent-qa")
                self.assertEqual(len(io.runs["other"]), 1)
                io.now_dt = datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc)
                # Resume existing tickets only, without planning unrelated QA sessions.
                resume_lane = "qa_handoff" if lane == "qa" else lane
                result = nd.NativeDispatcher(cfg, mode=resume_lane, io=io).run()
                self.assertEqual(story["assignee_id"], "agent-qa", result)
                self.assertEqual(len(io.runs["story"]), 1)
                self.assertNotEqual(story["metadata"]["mtw_ticket"], "prior")
                self.assertEqual(story["metadata"]["mtw_consumed"], "prior")

    def test_drain_qa_context_distinguishes_intake_from_current_assignment(self):
        cfg, io = self.make_io()
        io.agents[0]["instructions"] += "\n" + nd.qa_paths.PATH_MARKER
        ctrl = self.drain(io, "qa")
        ctrl[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        item = io.add_issue("qa", labels=("mtw:type:explore",), metadata={"mtw_native_scope": io.scope})
        item["workspace_id"] = cfg["workspace"]
        nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        args = SimpleNamespace(issue="qa", role="qa", agent="agent-qa", project=cfg["project"],
                               workspace=cfg["workspace"], scope=io.scope)
        ctx = worker_context.context(io.cli, args)
        self.assertTrue(ctx["claim"]["drain"])
        self.assertEqual(ctx["claim"]["qa_paths"], 1)
        self.assertTrue(ctx["control"]["intake_closed"])
        self.assertEqual(ctx["ticket"], item["metadata"]["mtw_ticket"])
        # A new wait must be submitted against this ticket even without a repeat comment.
        dispatch_runtime.worker_submit(io.cli, "qa", ctx["ticket"], role="qa", agent=args.agent,
                                       outcome="wait_benefit", now=io.now())
        io.runs["qa"][0]["status"] = "completed"
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(result["drain"]["deferred"], {"QA": "qa_wait_benefit"})
        self.assertEqual(item["status"], "todo")
        self.assertIsNone(item["assignee_id"])
        self.assertEqual(item["metadata"]["mtw_consumed"], ctx["ticket"])
        self.assertEqual(item["metadata"]["mtw_native_retries"], "0")
        self.assertNotIn("mtw:need-human", nd.issue_labels(item))

    def test_off_hours_benefit_retry_honors_override_and_skips_stale_records(self):
        for case in ("overtime", "stale", "pending_snapshot", "disabled"):
            with self.subTest(case=case):
                cfg, io = self.make_io()
                io.agents[0]["instructions"] += "\n" + nd.qa_paths.PATH_MARKER
                ctrl = self.drain(io, "qa")
                schedule = dict(legacy_work_schedule(), enabled=case != "disabled")
                ctrl[WORK_SCHEDULE_KEY] = encode_work_schedule(schedule)
                if case in ("overtime", "pending_snapshot"):
                    cutoff = io.now() + timedelta(hours=1) if case == "overtime" else io.now()
                    ctrl[WORK_WINDOW_KEY] = encode_work_window(dict(
                        state="armed", mode="run_for", pause_at=cutoff.isoformat()))
                    if case == "pending_snapshot":
                        ctrl["mtw_finding.pending"] = "agent-qa"
                retry = dict(ticket="prior", count=1, reason="wait_benefit", retry_at=int(io.now().timestamp()))
                last = "newer" if case == "stale" else "prior"
                item = io.add_issue("qa", labels=("mtw:type:explore",), metadata=dict(
                    mtw_native_scope=io.scope, mtw_ticket=last, mtw_consumed=last,
                    mtw_result="prior:wait_benefit", mtw_qa_retry=json.dumps(retry)))
                result = nd.NativeDispatcher(cfg, mode="qa_handoff", io=io).run()
                self.assertEqual(result["dispatched"], int(case != "pending_snapshot"), result)
                self.assertEqual(item["metadata"]["mtw_consumed"], last)
                if case == "overtime":
                    self.assertNotIn("drain", json.loads(item["metadata"]["mtw_native_claim"]))

    def test_drain_classifies_all_sessions_and_mixed_paused_pools(self):
        for lane in ("qa", "dev"):
            with self.subTest(lane=lane):
                cfg, io = self.make_io()
                ids = ["qa1", "qa2"]
                if lane == "dev":
                    ids.append("bug")
                    io.add_issue("bug", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                                 metadata={"mtw_native_scope": io.scope})
                meta = self.drain(io, *ids)
                for role in ("qa", "dev"):
                    meta["mtw_dispatch_pause.agent-" + role] = "paused"
                for iid in ("qa1", "qa2"):
                    io.add_issue(iid, labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
                if lane == "dev":
                    first = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
                    self.assertEqual(first["drain"]["remaining"], ["BUG"])
                result = nd.NativeDispatcher(cfg, mode=lane, io=io).run()
                self.assertEqual(result["exit_reason"], "work_window_paused")
                self.assertEqual(result["drain"]["deferred"], {i.upper(): "worker_pool_paused" for i in ids})
                self.assertFalse(any(c[:2] == ("issue", "assign") for c in io.calls))

    def test_drain_respects_manual_lane_pause_and_active_run(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "old")
        io.add_issue("old", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        io.autopilots["ap-qa_handoff"]["status"] = "paused"
        io.runs["old"] = [dict(id="r", status="running")]
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["active"], ["OLD"])
        self.assertNotIn("mtw_native_operator_hold", meta)
        io.runs["old"][0]["status"] = "completed"
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(result["drain"]["deferred"], {"OLD": "lane_paused"})
        self.assertNotIn("ap-qa_handoff", result["work_window"]["paused_autopilot_ids"])

    def test_drain_rechecks_paused_workers_before_finishing(self):
        cfg, io = self.make_io()
        meta = self.drain(io, "qa")
        key = nd.BOT_PAUSE_PREFIX + "agent-qa"
        meta[key] = "paused"
        io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        original = io.cli

        def resume(*args, **kwargs):
            if args[:3] == ("issue", "runs", "qa"):
                meta.pop(key, None)
            return original(*args, **kwargs)

        with patch.object(io, "cli", side_effect=resume):
            nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn("mtw_native_operator_hold", meta)
        self.assertEqual(nd.NativeDispatcher(cfg, mode="qa", io=io).run()["dispatched"], 1)

    def test_issuebot_rereads_gate_after_registering_and_keeps_uncertain_intent(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]

        def race(*args, **kwargs):
            reply = io.cli(*args, **kwargs)
            if args[:3] == ("issue", "metadata", "set"):
                self.assertTrue(queue_drain.intake_pending(meta))
                meta[queue_drain.CLOSING_KEY] = "closing"
            return reply

        args = (cfg["project"], io.scope, "mtw:[bug] test", "details")
        self.assertEqual(issue_intake.create(race, *args), {"status": "draining"})
        self.assertFalse(queue_drain.intake_pending(meta))
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
        del meta[queue_drain.CLOSING_KEY]

        def lost(*cmd, **kwargs):
            if cmd[:2] == ("issue", "create"):
                self.assertTrue(queue_drain.intake_pending(meta))
                raise RuntimeError("response lost")
            return io.cli(*cmd, **kwargs)

        with self.assertRaisesRegex(RuntimeError, "response lost"):
            issue_intake.create(lost, *args)
        self.assertTrue(queue_drain.intake_pending(meta))

    def test_large_drain_splits_report_before_windows_pause(self):
        cfg, io = self.make_io()
        ids = [str(uuid.UUID(int=i)) for i in range(500)]
        meta = self.drain(io, *ids)
        for n, iid in enumerate(ids):
            io.add_issue(iid, status="blocked", labels=("mtw:type:qa-session",))["identifier"] = f"BUG-{1000+n}"
        original = io.cli

        def checked(*cmd, **kwargs):
            nd.multica_api.check_command_length(nd.multica_api.cli_command(*cmd))
            if cmd[:2] == ("autopilot", "update"):
                self.assertIn(queue_drain.REPORT_PREFIX + "0", meta)
            return original(*cmd, **kwargs)

        with patch.object(sys, "platform", "win32"), patch.object(io, "cli", side_effect=checked):
            result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        saved = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(saved["state"], "paused")
        self.assertEqual(set(saved["paused_autopilot_ids"]), {"ap-dev", "ap-qa", "ap-qa_handoff", "ap-scan"})
        self.assertEqual(len(result["drain"]["deferred"]), 500)
        self.assertEqual(queue_drain.saved_report(saved, meta), result["drain"])
        del meta[queue_drain.REPORT_PREFIX + "0"]
        with self.assertRaisesRegex(ValueError, "Incomplete drain report"):
            queue_drain.saved_report(saved, meta)

    def test_unwritable_pause_record_cannot_leave_a_hold(self):
        cfg, io = self.make_io()
        meta = self.drain(io)
        with patch.object(nd.multica_api, "check_command_length", side_effect=ValueError("too long")):
            with self.assertRaisesRegex(ValueError, "too long"):
                nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn("mtw_native_operator_hold", meta)
        self.assertFalse(any(c[:2] == ("autopilot", "update") for c in io.calls))

    def test_armed_future_window_allows_normal_dispatch(self):
        now = datetime(2026, 12, 19, 8, 0, 0, tzinfo=timezone.utc)
        cfg, io = self.make_io(now=now)
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(version=1, state="armed", mode="run_for", pause_at="2026-12-19T10:00:00Z", timezone="Asia/Shanghai")
        )
        io.add_issue(
            "bug-1",
            status="todo",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "completed")
        self.assertEqual(res["dispatched"], 1)
        self.assertEqual(res["work_window"]["state"], "armed")
        self.assertEqual(res["work_window"]["remaining_seconds"], 7200)
        self.assertFalse(res["work_window"]["expired"])
        self.assertEqual(io.autopilots["ap-dev"]["status"], "active")

    def test_expired_window_dispatches_todo_and_preserves_inflight_until_drained(self):
        now = datetime(2026, 12, 19, 10, 0, 5, tzinfo=timezone.utc)
        cfg, io = self.make_io(now=now, with_scan=True)
        # QA was manually paused beforehand -> must NOT be recorded in paused_autopilot_ids
        io.autopilots["ap-qa"]["status"] = "paused"
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(version=1, state="armed", mode="pause_at", pause_at="2026-12-19T10:00:00Z", timezone="Asia/Shanghai")
        )
        # Existing in-flight issue with active run must remain untouched
        inflight_claim = json.dumps(dict(ticket="100.n.dev.agent-dev", agent="agent-dev", role="dev", state="assigned", run_id="run-live"))
        io.add_issue(
            "bug-inflight",
            status="in_progress",
            assignee="agent-dev",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"], "mtw_native_claim": inflight_claim, "mtw_ticket": "100.n.dev.agent-dev"},
        )
        io.runs["bug-inflight"] = [{"id": "run-live", "status": "running", "agent_id": "agent-dev"}]
        # A waiting bug is still eligible after the deadline.
        io.add_issue(
            "bug-todo",
            status="todo",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )

        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "completed")
        self.assertEqual(res["dispatched"], 1)
        cmeta = io.issues[cfg["control_issue"]]["metadata"]
        saved_win = parse_work_window(cmeta[WORK_WINDOW_KEY])
        self.assertEqual(saved_win["state"], "armed")
        self.assertEqual(saved_win["mode"], "drain")
        self.assertEqual(saved_win["issue_ids"], ["bug-inflight", "bug-todo"])
        self.assertEqual(io.autopilots["ap-dev"]["status"], "active")
        self.assertEqual(io.autopilots["ap-qa"]["status"], "paused")
        self.assertNotIn("mtw_native_operator_hold", cmeta)
        self.assertEqual(io.issues["bug-inflight"]["metadata"]["mtw_native_claim"], inflight_claim)
        self.assertEqual(io.runs["bug-inflight"][0]["status"], "running")
        self.assertEqual(io.issues["bug-todo"]["assignee_id"], "agent-dev")
        self.assertFalse(any("cancel" in " ".join(c) for c in io.calls))
        for iid in saved_win["issue_ids"]:
            io.issues[iid]["status"] = "done"
            io.runs[iid][0]["status"] = "completed"
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "work_window_paused")
        self.assertEqual(cmeta["mtw_native_operator_hold"], WORK_WINDOW_HOLD_VALUE)
        self.assertEqual(set(res["work_window"]["paused_autopilot_ids"]), {"ap-dev", "ap-qa_handoff", "ap-scan"})

    def test_timed_qa_freezes_at_deadline_even_if_first_poll_is_late(self):
        for mode in ("run_for", "pause_at"):
            with self.subTest(mode=mode):
                cfg, io = self.make_io()
                meta = io.issues[cfg["control_issue"]]["metadata"]
                cutoff = "2026-12-19T17:58:00+08:00"
                meta[WORK_WINDOW_KEY] = encode_work_window(dict(state="armed", mode=mode, pause_at=cutoff))
                for iid, stamp in (("before", "2026-12-19T09:57:59Z"), ("at", cutoff), ("later", "2026-12-19T09:59:30Z")):
                    io.add_issue(iid, labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})["created_at"] = stamp
                result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
                self.assertEqual(result["drain"]["remaining"], ["BEFORE"])
                self.assertEqual(result["work_window"]["intake_until"], cutoff)
                self.assertIs(json.loads(io.issues["before"]["metadata"]["mtw_native_claim"])["drain"], True)
                self.assertIsNone(io.issues["at"]["assignee_id"])
                self.assertIsNone(io.issues["later"]["assignee_id"])
                self.assertTrue(all(c[0] == "api" and any(path in c[1] for path in (
                    "/git/ref/heads/", "/contents/.mtw/features/")) for c in io.gh_calls))
                self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_timed_empty_queue_pauses_at_deadline_without_creating_sessions(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(state="armed", mode="run_for", pause_at=io.now().isoformat()))
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(result["drain"]["total"], 0)
        self.assertFalse(io.gh_calls)
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_expiring_during_issuebot_reservation_stops_create_before_first_poll(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(state="armed", mode="run_for", pause_at=io.now().isoformat()))
        with patch.object(queue_drain, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = [io.now() - timedelta(seconds=1), io.now()]
            result = issue_intake.create(io.cli, cfg["project"], io.scope, "mtw:[bug] test", "steps")
        self.assertEqual(result, {"status": "draining"})
        self.assertFalse(queue_drain.intake_pending(meta))
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_pending_intake_delays_snapshot_but_not_existing_work(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(state="armed", mode="run_for", pause_at=io.now().isoformat()))
        meta["mtw_finding.pending"] = "agent-qa"
        io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": io.scope})
        result = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(result["dispatched"], 1)
        self.assertTrue(json.loads(io.issues["qa"]["metadata"]["mtw_native_claim"])["drain"])
        self.assertEqual(parse_work_window(meta[WORK_WINDOW_KEY])["mode"], "run_for")
        del meta["mtw_finding.pending"]
        io.add_issue("bug", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["remaining"], ["BUG", "QA"])
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_timed_drain_waits_for_unlabelled_finding_and_then_dispatches_it(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(state="armed", mode="run_for", pause_at=io.now().isoformat()))
        title = "mtw:[bug] example"
        body = queue_drain.marked_body("steps", "MTW_FINDING " + "a"*32, io.scope, title)
        row = io.add_issue("found", title=title, description=body)
        nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(parse_work_window(meta[WORK_WINDOW_KEY])["mode"], "run_for")
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["remaining"], ["FOUND"])
        self.assertEqual(row["assignee_id"], "agent-dev")
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_timed_drain_rechecks_operator_changes_before_freezing(self):
        cfg, io = self.make_io()
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(state="armed", mode="run_for", pause_at=io.now().isoformat()))
        replacement = encode_work_window(dict(state="armed", mode="run_for",
                                               pause_at=(io.now() + timedelta(hours=2)).isoformat()))
        original = queue_drain.inventory
        def extend(*args):
            meta[WORK_WINDOW_KEY] = replacement
            return original(*args)
        with patch.object(queue_drain, "inventory", side_effect=extend):
            result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["exit_reason"], "drain_changed")
        self.assertEqual(meta[WORK_WINDOW_KEY], replacement)
        self.assertNotIn("mtw_native_operator_hold", meta)

    def test_malformed_work_window_fails_closed(self):
        cfg, io = self.make_io()
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = "{bad-json"
        io.add_issue(
            "bug-1",
            status="todo",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "invalid_work_window")
        self.assertEqual(res["dispatched"], 0)
        self.assertIsNone(io.issues["bug-1"]["assignee_id"])

    def test_audit_is_read_only_even_when_window_expired(self):
        now = datetime(2026, 12, 19, 10, 5, 0, tzinfo=timezone.utc)
        cfg, io = self.make_io(now=now)
        io.issues[cfg["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(version=1, state="armed", mode="pause_at", pause_at="2026-12-19T10:00:00Z", timezone="Asia/Shanghai")
        )
        res = nd.NativeDispatcher(cfg, mode="audit", io=io).run()
        self.assertEqual(res["exit_reason"], "audit_ok")
        self.assertTrue(res["work_window"]["expired"])
        self.assertEqual(io.autopilots["ap-dev"]["status"], "active")
        self.assertNotIn("mtw_native_operator_hold", io.issues[cfg["control_issue"]]["metadata"])


class WorkWindowManagementCLITests(unittest.TestCase):
    def test_explore_percent_is_project_scoped_and_preserves_full_window(self):
        case = self.fixture()
        self.make_api(case)
        ww.configure(case.home, schedule="09:00-19:00", apply=True)
        live = case.issues["control"]["metadata"]
        before = copy.deepcopy(live)
        self.assertEqual(ww.configure(case.home)["explore_percent"], 100)
        preview = ww.configure(case.home, explore_percent=60)
        self.assertEqual(preview["planned_explore_percent"], 60)
        self.assertFalse(preview["upgrade_required"])
        self.assertEqual(live, before)
        ww.configure(case.home, explore_percent=60, apply=True)
        self.assertEqual(live, {**before, ww.EXPLORE_PERCENT_KEY: "60"})
        self.assertEqual(ww.configure(case.home)["explore_percent"], 60)
        case.install()
        self.assertEqual(live[ww.EXPLORE_PERCENT_KEY], "60")
        ww.configure(case.home, explore_percent=100, apply=True)
        self.assertEqual(live[ww.EXPLORE_PERCENT_KEY], "100")

    def test_explore_percent_rejects_invalid_settings_and_legacy_explorer(self):
        case = self.fixture()
        self.make_api(case)
        for invalid in (-1, 101, True, 1.5, "bad"):
            with self.assertRaises(ValueError):
                ww.configure(case.home, explore_percent=invalid, apply=True)
        with self.assertRaises(ValueError):
            ww.configure(case.home, explore_percent=60, schedule="off", apply=True)
        explorer = next(a for a in case.agents if a["id"] == "explorebot")
        explorer["instructions"] = explorer["instructions"].replace(ww.EXPLORE_PERCENT_MARKER, "")
        self.assertTrue(ww.configure(case.home, explore_percent=60)["upgrade_required"])
        with self.assertRaisesRegex(ValueError, "Refresh Explorebot"):
            ww.configure(case.home, explore_percent=60, apply=True)
        self.assertNotIn(ww.EXPLORE_PERCENT_KEY, case.issues["control"]["metadata"])

    def test_mode_preview_apply_resume_and_install_preserve_operator_choice(self):
        case = self.fixture()
        self.make_api(case)
        live = case.issues["control"]["metadata"]
        before = copy.deepcopy(live)
        preview = ww.configure(case.home, mode="existing-only")
        self.assertEqual(preview["planned_work_mode"], "existing-only")
        self.assertEqual(preview["current_work_mode"], "explore")
        self.assertEqual(live, before)
        result = ww.configure(case.home, mode="existing-only", apply=True)
        self.assertEqual(result["work_mode"], "existing-only")
        self.assertEqual(health.inspect(case.home)["work_mode"], "existing-only")
        now = datetime(2026, 12, 22, 2, tzinfo=timezone.utc)
        ww.configure(case.home, pause_now=True, apply=True, now=now)
        ww.configure(case.home, resume=True, apply=True, now=now)
        ww.configure(case.home, run_for="2h", apply=True, now=now)
        ww.configure(case.home, clear=True, apply=True, now=now)
        self.assertEqual(live[WORK_MODE_KEY], "existing-only")
        case.install()
        self.assertEqual(live[WORK_MODE_KEY], "existing-only")
        self.assertEqual(ww.configure(case.home)["work_mode"], "existing-only")
        ww.configure(case.home, mode="explore", apply=True)
        self.assertEqual(live[WORK_MODE_KEY], "explore")

    def test_existing_only_requires_schedule_or_unexpired_timed_window(self):
        case = self.fixture()
        self.make_api(case)
        now = datetime(2026, 12, 22, 2, tzinfo=timezone.utc)
        ww.configure(case.home, schedule="off", apply=True, now=now)
        with self.assertRaisesRegex(ValueError, "requires.*work"):
            ww.configure(case.home, mode="existing-only", apply=True, now=now)
        self.assertNotIn(WORK_MODE_KEY, case.issues["control"]["metadata"])
        result = ww.configure(case.home, mode="existing-only", run_for="2h", apply=True, now=now)
        self.assertEqual(result["work_mode"], "existing-only")
        with self.assertRaisesRegex(ValueError, "requires.*work"):
            ww.configure(case.home, clear=True, apply=True, now=now)
        with self.assertRaisesRegex(ValueError, "requires.*work"):
            ww.configure(case.home, mode="existing-only", now=now + timedelta(hours=3))
        ww.configure(case.home, schedule="default", apply=True, now=now)
        ww.configure(case.home, clear=True, apply=True, now=now)
        with self.assertRaisesRegex(ValueError, "requires.*work"):
            ww.configure(case.home, schedule="off", apply=True, now=now)

    def test_mode_requires_upgraded_producers_before_writing(self):
        case = self.fixture()
        self.make_api(case)
        dispatch = next(a for a in case.agents if a["id"] == "dispatch")
        dispatch["instructions"] = dispatch["instructions"].replace(WORK_MODE_MARKER, "")
        result = ww.configure(case.home, mode="existing-only")
        self.assertIn(dispatch["name"], result["mode_upgrade_required"])
        with self.assertRaisesRegex(ValueError, "Upgrade work mode"):
            ww.configure(case.home, mode="existing-only", apply=True)
        self.assertNotIn(WORK_MODE_KEY, case.issues["control"]["metadata"])

    def test_drain_fences_intake_before_final_snapshot_and_unwinds_on_pending(self):
        case = self.fixture()
        api = self.make_api(case)
        live = case.issues["control"]["metadata"]
        key = queue_drain.CLOSING_KEY
        pending = queue_drain.RESERVATION_PREFIX + "test"

        def raced(*cmd):
            if cmd[:3] == ("issue", "metadata", "set") and key in cmd:
                case.issues["late"] = dict(id="late", project_id="project", status="todo",
                                           labels=[dict(name="mtw:type:qa-session")])
            if cmd[:2] == ("issue", "list") and key in live:
                self.assertTrue(queue_drain.intake_closed(live))
            return api(*cmd)

        with patch.object(ww, "cli", side_effect=raced):
            live[pending] = "producer"
            with self.assertRaisesRegex(ValueError, "intake still pending"):
                ww.configure(case.home, drain=True, apply=True)
            self.assertNotIn(key, live)
            self.assertNotIn(WORK_WINDOW_KEY, live)
            del live[pending], case.issues["late"]
            result = ww.configure(case.home, drain=True, apply=True)
        self.assertNotIn(key, live)
        self.assertEqual(result["drain"]["remaining"], ["late"])
        self.assertEqual(parse_work_window(live[WORK_WINDOW_KEY])["issue_ids"], ["late"])

    def test_drain_preview_resume_and_retry_keep_original_snapshot(self):
        case = self.fixture()
        self.make_api(case)
        live = case.issues["control"]["metadata"]
        case.issues["first"] = dict(id="first", project_id="project", status="todo",
                                    labels=[dict(name="mtw:type:qa-session")])
        qa = next(agent for agent in case.agents if agent["id"] == "qa")
        qa["instructions"] = qa["instructions"].replace(ww.DRAIN_MARKER, "MTW_NATIVE_DRAIN 3")
        preview = ww.configure(case.home, drain=True)
        self.assertIn(qa["name"], preview["upgrade_required"])
        self.assertEqual(preview["in_flight_policy"], ww.DRAIN_POLICY)
        self.assertEqual(preview["drain"]["remaining"], ["first"])
        self.assertNotIn(WORK_WINDOW_KEY, live)
        with self.assertRaisesRegex(ValueError, "Upgrade drain"):
            ww.configure(case.home, drain=True, apply=True)
        qa["instructions"] = qa["instructions"].replace("MTW_NATIVE_DRAIN 3", ww.DRAIN_MARKER)
        case.autos["qa-ap"]["status"] = "paused"
        ww.configure(case.home, pause_now=True, apply=True)
        result = ww.configure(case.home, drain=True, resume=True, apply=True)
        self.assertEqual(result["work_window"]["mode"], "drain")
        self.assertEqual(set(result["resumed_here"]), {"native-ap"})
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")
        case.issues["later"] = dict(case.issues["first"], id="later")
        result = ww.configure(case.home, drain=True, apply=True)
        self.assertEqual(result["drain"]["remaining"], ["first"])
        status = ww.configure(case.home)
        self.assertEqual(status["in_flight_policy"], ww.DRAIN_POLICY)
        self.assertEqual(status["drain"]["total"], 1)
        with self.assertRaises(ValueError):
            ww.configure(case.home, run_for="2h", drain=True)
        ww.configure(case.home, clear=True, apply=True)
        self.assertNotIn(WORK_WINDOW_KEY, live)

    def fixture(self):
        case = test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.install()
        # Global mode tests use an existing single-window schedule without slot overrides.
        case.issues["control"]["metadata"][WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        next(agent for agent in case.agents if agent["id"] == "qa")["instructions"] += "\n" + ww.DRAIN_MARKER
        return case

    def make_api(self, case, runs=None):
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                rows = (runs or {}).get(a[2], [])
                return dict(runs=rows, total=len(rows))
            if a[:3] == ("issue", "metadata", "delete"):
                case.issues[a[3]]["metadata"].pop(a[a.index("--key") + 1], None)
                return {}
            return case.remote(*a)
        self.enterContext(patch.object(ww, "check_scope"))
        self.enterContext(patch.object(health, "check_scope"))
        self.enterContext(patch.object(ww, "cli", side_effect=api))
        self.enterContext(patch.object(health, "cli", side_effect=api))
        return api

    def test_rendered_dispatch_template_declares_work_window_marker(self):
        case = self.fixture()
        dispatch_text = case.remote("agent", "get", "dispatch")["instructions"]
        self.assertIn(WORK_WINDOW_MARKER, dispatch_text.splitlines())

    def test_resume_waits_for_real_heartbeat_even_after_a_completed_held_run(self):
        case = self.fixture()
        self.make_api(case)
        meta = case.issues["control"]["metadata"]
        start = datetime(2026, 12, 21, 7, 45, 35, tzinfo=timezone.utc)
        old = "2026-12-21T07:25:00Z"
        meta["mtw_native_heartbeat"] = old
        ww.configure(case.home, pause_now=True, apply=True, now=start - timedelta(minutes=19))
        ww.configure(case.home, drain=True, resume=True, apply=True, now=start)
        plans = {"dev": dict(id="native-ap", data=dict(autopilot=case.autos["native-ap"]))}
        runs = {"dev": [dict(id="old", created_at="2026-12-21T07:23:56Z", status="completed"),
                        dict(id="held", created_at="2026-12-21T07:44:48Z", status="completed")]}

        def observe(seconds):
            return health.health_summary(health.native_state(case.home), plans, runs, meta,
                                         start + timedelta(seconds=seconds))

        observed = observe(92)
        self.assertEqual(observed["blockers"], [])
        self.assertEqual(observed["status"], "awaiting_run")
        self.assertEqual(observed["lanes"]["dev"]["heartbeat"], old)
        self.assertEqual(observed["lanes"]["dev"]["heartbeat_age_seconds"], 1327)
        # Re-arming a running window cannot reset the clock.
        ww.configure(case.home, run_for="2h", resume=True, apply=True, now=start + timedelta(minutes=8))
        self.assertEqual(observe(899)["blockers"], [])
        self.assertEqual(observe(900)["blockers"], ["missing_or_stale_heartbeat:dev"])
        self.assertEqual(meta["mtw_native_heartbeat"], old)
        meta["mtw_native_heartbeat"] = "2026-12-21T07:49:12Z"
        self.assertEqual(observe(230)["status"], "active")
        self.assertEqual(observe(1118)["blockers"], ["missing_or_stale_heartbeat:dev"])

    def test_preview_is_read_only_and_apply_arms_run_for_and_pause_at(self):
        case = self.fixture()
        self.make_api(case)
        now = datetime(2026, 12, 19, 1, 30, 0, tzinfo=timezone.utc)
        before_cache = (case.home / "native.json").read_bytes()
        before_meta = copy.deepcopy(case.issues["control"]["metadata"])

        preview = ww.configure(case.home, run_for="3h", apply=False, now=now)
        self.assertEqual(preview["action"], "run_for")
        self.assertEqual(preview["planned_work_window"]["pause_at"], "2026-12-19T04:30:00Z")
        self.assertEqual(preview["in_flight_policy"], ww.TIMED_POLICY)
        self.assertEqual((case.home / "native.json").read_bytes(), before_cache)
        self.assertEqual(case.issues["control"]["metadata"], before_meta)

        applied = ww.configure(case.home, run_for="3h", apply=True, now=now)
        self.assertEqual(applied["work_window"]["state"], "armed")
        self.assertEqual(applied["work_window"]["pause_at"], "2026-12-19T04:30:00Z")
        self.assertEqual(applied["work_window"]["duration_seconds"], 10800)
        saved = parse_work_window(case.issues["control"]["metadata"][WORK_WINDOW_KEY])
        self.assertEqual(saved["pause_at"], "2026-12-19T04:30:00Z")

        # Update to --pause-at 18:00 (Asia/Shanghai -> 10:00Z)
        updated = ww.configure(case.home, pause_at="18:00", apply=True, now=now)
        self.assertFalse(updated["rolled_to_next_day"])
        self.assertEqual(updated["work_window"]["pause_at"], "2026-12-19T10:00:00Z")
        self.assertEqual(updated["work_window"]["pause_at_local"], "2026-12-19T18:00:00+08:00")

        # Health summary exposes work_window
        h = health.inspect(case.home)
        self.assertEqual(h["work_window"]["state"], "armed")
        self.assertEqual(h["work_window"]["pause_at"], "2026-12-19T10:00:00Z")
        after = now + timedelta(hours=10)
        self.assertEqual(ww.configure(case.home, now=after)["in_flight_policy"], ww.DRAIN_POLICY)
        resumed = ww.configure(case.home, resume=True, apply=True, now=after)
        self.assertTrue(resumed["work_window"]["expired"])
        self.assertTrue(queue_drain.intake_closed(case.issues["control"]["metadata"], after))

    def test_reports_stay_active_during_window_pause_and_operator_hold(self):
        case = self.fixture()
        self.make_api(case)
        original = ww.plan_rules

        def plans(*args):
            result = original(*args)
            for lane in ("general_daily", "general_weekly"):
                result[lane] = dict(id=lane, spec={}, data=dict(autopilot=dict(id=lane, status="active")))
            return result

        with patch.object(ww, "plan_rules", plans), patch.object(health, "plan_rules", plans):
            preview = ww.configure(case.home, pause_now=True)
            paused = ww.configure(case.home, pause_now=True, apply=True)
            observed = health.inspect(case.home)
            held = health.inspect(case.home, hold=True, apply=True)
            for lane in ("general_daily", "general_weekly"):
                self.assertNotIn(lane, preview["planned_work_window"]["paused_autopilot_ids"])
                self.assertNotIn(lane, paused["work_window"]["paused_autopilot_ids"])
                self.assertEqual(paused["lanes"][lane], "active")
                self.assertEqual(observed["status"], "paused")
                self.assertEqual(held["lanes"][lane]["status"], "active")

    def test_pause_now_and_resume_preserve_manual_pause_and_never_kill_runs(self):
        case = self.fixture()
        case.autos["qa-ap"]["status"] = "paused"
        self.make_api(case)
        now = datetime(2026, 12, 19, 2, 0, 0, tzinfo=timezone.utc)

        paused = ww.configure(case.home, pause_now=True, apply=True, now=now)
        self.assertEqual(paused["status"], "paused")
        self.assertEqual(paused["operator_hold"], WORK_WINDOW_HOLD_VALUE)
        self.assertEqual({ap["status"] for ap in case.autos.values()}, {"paused"})
        # Idempotent retry keeps paused_autopilot_ids intact
        paused_again = ww.configure(case.home, pause_now=True, apply=True, now=now + timedelta(minutes=1))
        self.assertEqual(set(paused_again["work_window"]["paused_autopilot_ids"]), {"native-ap"})

        # Resume and arm a new 4h window in one command
        resumed = ww.configure(case.home, run_for="4h", resume=True, apply=True, now=now + timedelta(hours=1))
        self.assertIsNone(resumed["operator_hold"])
        self.assertEqual(set(resumed["resumed_here"]), {"native-ap"})
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")
        self.assertEqual(resumed["still_paused_manual"], ["qa"])
        self.assertEqual(resumed["work_window"]["state"], "armed")
        self.assertEqual(resumed["work_window"]["pause_at"], "2026-12-19T07:00:00Z")
        self.assertNotIn("mtw_native_operator_hold", case.issues["control"]["metadata"])

    def test_remote_dispatch_scheduled_pause_resumes_via_health_and_via_clear_then_resume(self):
        case = self.fixture()
        case.add_legacy_ci()
        case.install()
        case.autos["qa-ap"]["status"] = "paused"
        self.make_api(case)
        # Simulate native_dispatch.py pausing remotely (only CONTROL + autopilots updated, native.json untouched!)
        case.autos["native-ap"]["status"] = "paused"
        case.issues["control"]["metadata"]["mtw_native_operator_hold"] = WORK_WINDOW_HOLD_VALUE
        case.issues["control"]["metadata"]["mtw_native_activation"] = "paused"
        case.issues["control"]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(
                version=1,
                state="paused",
                mode="run_for",
                pause_at="2026-12-19T04:00:00Z",
                paused_at="2026-12-19T04:00:08Z",
                paused_by="dispatch",
                timezone="Asia/Shanghai",
                paused_autopilot_ids=["native-ap", "ci-ap"],
            )
        )

        # Case A: clear without --resume saves paused_autopilot_ids into local cache so subsequent --resume works
        cleared = ww.configure(case.home, clear=True, apply=True)
        self.assertIsNone(cleared["work_window"])
        self.assertEqual(cleared["operator_hold"], WORK_WINDOW_HOLD_VALUE)
        self.assertNotIn(WORK_WINDOW_KEY, case.issues["control"]["metadata"])

        # Now resume via native_health --unhold --resume --apply
        resumed = health.inspect(case.home, unhold=True, resume=True, apply=True)
        self.assertIsNone(resumed["operator_hold"])
        self.assertEqual(set(resumed["resumed_here"]), {"native-ap"})
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")

        # Case B: direct native_health --unhold --resume --apply right after remote dispatch scheduled_pause
        case.autos["native-ap"]["status"] = "paused"
        case.issues["control"]["metadata"]["mtw_native_operator_hold"] = WORK_WINDOW_HOLD_VALUE
        case.issues["control"]["metadata"][WORK_WINDOW_KEY] = encode_work_window(
            dict(
                version=1,
                state="paused",
                mode="pause_at",
                pause_at="2026-12-19T05:00:00Z",
                paused_at="2026-12-19T05:00:05Z",
                paused_by="dispatch",
                timezone="Asia/Shanghai",
                paused_autopilot_ids=["native-ap", "ci-ap"],
            )
        )
        resumed2 = health.inspect(case.home, unhold=True, resume=True, apply=True)
        self.assertIsNone(resumed2["operator_hold"])
        self.assertNotIn(WORK_WINDOW_KEY, case.issues["control"]["metadata"])
        self.assertEqual(set(resumed2["resumed_here"]), {"native-ap"})
        self.assertEqual(case.autos["ci-ap"]["status"], "paused")
        self.assertEqual(case.autos["qa-ap"]["status"], "paused")

    def test_resume_and_inspection_share_quota_evidence_after_rebind(self):
        case = self.fixture()
        case.autos["native-ap"]["assignee_type"] = "agent"
        run = dict(id="old-run", task_id="old-task", autopilot_id="native-ap",
                   created_at="2026-12-19T00:00:00Z", status="failed", failure_reason="usage limit")
        task = dict(id="old-task", status="failed", runtime_id="old", workspace_id="ws",
                    agent_id="dispatch", autopilot_run_id="old-run")
        remote = case.remote

        def api(*args):
            if args[:2] == ("agent", "tasks"):
                if task["runtime_id"] == "timeout":
                    raise subprocess.TimeoutExpired("multica", 60)
                return [task]
            return remote(*args)

        self.enterContext(patch.object(case, "remote", side_effect=api))
        self.make_api(case, runs={"native-ap": [run]})
        self.assertNotIn("provider_quota:dev", health.inspect(case.home)["blockers"])
        self.assertTrue(ww.configure(case.home, resume=True)["resume_requested"])
        for runtime in ("runtime", "timeout"):
            with self.subTest(runtime=runtime):
                task["runtime_id"] = runtime
                self.assertIn("provider_quota:dev", health.inspect(case.home)["blockers"])
                with self.assertRaisesRegex(ValueError, "quota_blocked"):
                    ww.configure(case.home, resume=True)

    def test_resume_blocked_on_quota_without_writing_work_window(self):
        case = self.fixture()
        runs = {
            "native-ap": [
                dict(
                    id="r-quota",
                    autopilot_id="native-ap",
                    created_at="2026-12-19T00:00:00Z",
                    status="failed",
                    failure_reason="usage limit exceeded",
                )
            ]
        }
        self.make_api(case, runs=runs)
        with self.assertRaisesRegex(ValueError, "quota_blocked"):
            ww.configure(case.home, run_for="2h", resume=True, apply=True)
        self.assertNotIn(WORK_WINDOW_KEY, case.issues["control"]["metadata"])

    def test_legacy_non_python_dispatch_rejected_for_scheduled_window(self):
        case = self.fixture()
        self.make_api(case)
        dispatch = next(a for a in case.agents if a["id"] == "dispatch")
        dispatch["instructions"] = "\n".join(
            line for line in dispatch["instructions"].splitlines()
            if line not in (WORK_WINDOW_MARKER, ww.PY_DISPATCH_MARKER)
        )
        with self.assertRaisesRegex(ValueError, "does not support scheduled work windows"):
            ww.configure(case.home, run_for="2h", apply=True)
        # Immediate pause still allowed even on legacy dispatch
        res = ww.configure(case.home, pause_now=True, apply=True)
        self.assertEqual(res["status"], "paused")

    def test_validation_guards_and_mutually_exclusive_flags(self):
        case = self.fixture()
        self.make_api(case)
        with self.assertRaisesRegex(ValueError, "at most one"):
            ww.configure(case.home, run_for="1h", pause_at="18:00")
        with self.assertRaisesRegex(ValueError, "cannot be combined"):
            ww.configure(case.home, pause_now=True, resume=True)

        # admin-switch blocks apply
        save(case.home / "admin-switch.json", {"phase": "releasing"})
        with self.assertRaisesRegex(ValueError, "管理员切换中"):
            ww.configure(case.home, run_for="1h", apply=True)
        (case.home / "admin-switch.json").unlink()

        # cleanup-state blocks even preview
        save(case.home / "cleanup-state.json", {"step": "rules"})
        with self.assertRaisesRegex(ValueError, "Cleanup is in progress"):
            ww.configure(case.home, run_for="1h", apply=False)
        (case.home / "cleanup-state.json").unlink()

        # wrong owner rejected
        case.user = {"id": "other-user"}
        with self.assertRaisesRegex(ValueError, "original administrator"):
            ww.configure(case.home)


class RecurringWorkScheduleTests(unittest.TestCase):
    def test_legacy_schedule_and_weekday_window_evaluation(self):
        sched = legacy_work_schedule()
        self.assertEqual(sched, dict(
            version=1,
            enabled=True,
            start="09:00",
            end="17:00",
            days=["mon", "tue", "wed", "thu", "fri"],
            timezone="Asia/Shanghai",
        ))
        self.assertEqual(parse_work_days("weekdays"), ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(parse_work_days("daily"), ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
        self.assertEqual(parse_work_days("fri,mon,wed"), ["mon", "wed", "fri"])
        self.assertEqual(parse_work_window_range("9:00-17:00"), ("09:00", "17:00"))
        for bad in ("17:00-09:00", "09:00-09:00", "25:00-26:00", "abc"):
            with self.assertRaises(ValueError):
                parse_work_window_range(bad)

        # 2026-12-21 is Monday.
        # Monday 08:59 CST == 00:59Z -> outside window, opens Monday 09:00 CST (01:00Z)
        mon_before = datetime(2026, 12, 21, 0, 59, 0, tzinfo=timezone.utc)
        st = work_schedule_state(sched, now=mon_before)
        self.assertFalse(st["in_window"])
        self.assertEqual(st["next_open_at"], datetime(2026, 12, 21, 1, 0, 0, tzinfo=timezone.utc))

        # Monday 09:00 CST == 01:00Z -> inside window, closes Monday 17:00 CST (09:00Z)
        mon_open = datetime(2026, 12, 21, 1, 0, 0, tzinfo=timezone.utc)
        st = work_schedule_state(sched, now=mon_open)
        self.assertTrue(st["in_window"])
        self.assertEqual(st["period_date"], "2026-12-21")
        self.assertEqual(st["period_end"], datetime(2026, 12, 21, 9, 0, 0, tzinfo=timezone.utc))

        # Friday 17:00 CST (2026-12-25 09:00Z) -> outside window, next open Monday 2026-12-28 09:00 CST (01:00Z)
        fri_close = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
        st = work_schedule_state(sched, now=fri_close)
        self.assertFalse(st["in_window"])
        self.assertEqual(st["next_open_at"], datetime(2026, 12, 28, 1, 0, 0, tzinfo=timezone.utc))

        # Saturday 10:00 CST (2026-12-26 02:00Z) -> outside window, next open Monday 09:00 CST
        sat_morning = datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
        st = work_schedule_state(sched, now=sat_morning)
        self.assertFalse(st["in_window"])
        self.assertEqual(st["next_open_at"], datetime(2026, 12, 28, 1, 0, 0, tzinfo=timezone.utc))

        # Disabled schedule is always open
        off = build_work_schedule("off")
        self.assertFalse(off["enabled"])
        self.assertTrue(work_schedule_state(off, now=sat_morning)["in_window"])

    def _make_io(self, now):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=now)
        scan_spec = legacy_scan_spec(cfg)
        io.autopilots["ap-scan"] = {
            "id": "ap-scan",
            "workspace_id": cfg["workspace"],
            "project_id": cfg["project"],
            "title": scan_spec["title"],
            "description": scan_spec["prompt"],
            "execution_mode": "run_only",
            "assignee_id": "agent-scan",
            "status": "active",
        }
        io.ap_runs["ap-scan"] = []
        return cfg, io

    def test_dispatch_arms_daily_window_at_workday_and_drains_at_17_00(self):
        # Tuesday 2026-12-22 10:00 CST == 02:00Z
        tue_morning = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
        cfg, io = self._make_io(tue_morning)
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        io.add_issue("bug-1", status="todo",
                     labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})

        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "completed")
        self.assertEqual(res["dispatched"], 1)
        armed = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(armed["mode"], "schedule")
        self.assertEqual(armed["origin"], "schedule")
        self.assertEqual(armed["schedule_date"], "2026-12-22")
        self.assertEqual(armed["pause_at"], "2026-12-22T09:00:00Z")
        self.assertFalse(queue_drain.intake_closed(meta, tue_morning))

        # Advance to Tuesday 17:00 CST (09:00Z) -> intake closes immediately, existing issue continues draining
        io.now_dt = datetime(2026, 12, 22, 9, 0, 5, tzinfo=timezone.utc)
        self.assertTrue(queue_drain.intake_closed(meta, io.now_dt))
        with patch.object(queue_drain, "datetime", wraps=datetime) as clock:
            clock.now.return_value = io.now_dt
            self.assertEqual(issue_intake.create(io.cli, cfg["project"], io.scope, "mtw:[bug] late", "steps"),
                             {"status": "draining"})
        res2 = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res2["exit_reason"], "completed")
        draining = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(draining["mode"], "drain")
        self.assertEqual(draining["origin"], "schedule")
        self.assertEqual(draining["issue_ids"], ["bug-1"])
        self.assertNotIn("mtw_native_operator_hold", meta)

        # Finish bug-1 -> dispatch pauses managed automations
        io.issues["bug-1"]["status"] = "done"
        io.runs["bug-1"][0]["status"] = "completed"
        res3 = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res3["exit_reason"], "work_window_paused")
        self.assertEqual(meta["mtw_native_operator_hold"], WORK_WINDOW_HOLD_VALUE)
        paused = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(paused["state"], "paused")
        self.assertEqual(paused["origin"], "schedule")

    def test_weekend_closes_intake_and_explicit_run_for_overrides_schedule(self):
        # Saturday 2026-12-26 10:00 CST == 02:00Z
        sat = datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc)
        cfg, io = self._make_io(sat)
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        self.assertTrue(queue_drain.intake_closed(meta, sat))
        # Explicit operator overtime override allows intake and dispatch
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1, state="armed", mode="run_for",
            pause_at="2026-12-26T04:00:00Z", timezone="Asia/Shanghai",
            armed_at="2026-12-26T02:00:00Z", duration_seconds=7200,
        ))
        self.assertFalse(queue_drain.intake_closed(meta, sat))
        io.add_issue("ot-bug", status="todo",
                     labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["dispatched"], 1)
        self.assertEqual(parse_work_window(meta[WORK_WINDOW_KEY])["mode"], "run_for")

    def test_overnight_schedule_drain_rolls_into_next_workday_but_manual_drain_does_not(self):
        # Wednesday 09:05 CST == 01:05Z
        wed_open = datetime(2026, 12, 23, 1, 5, 0, tzinfo=timezone.utc)
        cfg, io = self._make_io(wed_open)
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        io.add_issue("carry", status="todo",
                     labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope": io.scope})
        # Schedule-origin drain from Tuesday night rolls over to Wednesday's 09:00-17:00 window
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1, state="armed", mode="drain", origin="schedule",
            armed_at="2026-12-22T09:01:00Z", timezone="Asia/Shanghai", issue_ids=["carry"],
        ))
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "completed")
        rolled = parse_work_window(meta[WORK_WINDOW_KEY])
        self.assertEqual(rolled["mode"], "schedule")
        self.assertEqual(rolled["schedule_date"], "2026-12-23")
        self.assertEqual(rolled["pause_at"], "2026-12-23T09:00:00Z")

        # Manual drain (no origin="schedule") stays in drain mode
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1, state="armed", mode="drain",
            armed_at="2026-12-22T09:01:00Z", timezone="Asia/Shanghai", issue_ids=["carry"],
        ))
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(parse_work_window(meta[WORK_WINDOW_KEY])["mode"], "drain")

    def test_overdue_temporary_drain_yields_to_next_shift_with_pending_human_issue(self):
        now = datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc)
        for mode in ("run_for", "pause_at"):
            with self.subTest(mode=mode):
                cfg, io = self._make_io(now)
                meta = io.issues[cfg["control_issue"]]["metadata"]
                meta[WORK_SCHEDULE_KEY] = encode_work_schedule(build_work_schedule("09:00-19:00"))
                meta[WORK_WINDOW_KEY] = encode_work_window(dict(
                    version=1, state="armed", mode="drain", window_mode=mode, timezone="Asia/Shanghai",
                    armed_at="2026-12-27T12:45:31Z", intake_until="2026-12-27T11:17:31Z", issue_ids=["human"]))
                ticket = "1700000000.abcdef.dev.agent-dev"
                notice = nd.compact_json(dict(id="f"*32, ticket=ticket, reason="worker_reported_human:dev"))
                io.add_issue("human", status="in_progress", labels=("mtw:type:bug", "mtw:need-human"),
                             metadata={"mtw_native_scope": io.scope, "mtw_ticket": ticket,
                                       "mtw_human_action": ticket + ":decision",
                                       nd.NOTICE_KEY: notice})
                io.add_issue("new", status="todo", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                             metadata={"mtw_native_scope": io.scope})
                notifier = SimpleNamespace(notify=lambda **kw: dict(status="unmapped"))
                result = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
                window = parse_work_window(meta[WORK_WINDOW_KEY])
                self.assertEqual(window["mode"], "schedule")
                self.assertEqual(window["pause_at"], "2026-12-28T11:00:00Z")
                self.assertEqual(result["dispatched"], 1)
                self.assertEqual(result["notifications"]["unmapped"], 1)
                self.assertEqual(io.issues["human"]["metadata"][nd.NOTICE_KEY], notice)
                self.assertEqual(io.issues["human"]["metadata"]["mtw_human_action"], ticket + ":decision")
                self.assertFalse(queue_drain.intake_closed(meta, now))

    def test_late_timed_deadline_rolls_into_correct_slot_without_overriding_manual_drain(self):
        now = datetime(2026, 12, 22, 5, 5, tzinfo=timezone.utc)
        schedule = build_work_schedule(["09:00-12:00=explore", "13:00-17:00=existing-only"])
        drain = dict(mode="drain", window_mode="pause_at", armed_at="2026-12-22T05:01:00Z",
                     intake_until="2026-12-22T04:00:00Z", issue_ids=[])
        for record in (drain, dict(mode="run_for", pause_at="2026-12-22T04:00:00Z")):
            with self.subTest(record=record):
                cfg, io = self._make_io(now)
                meta = io.issues[cfg["control_issue"]]["metadata"]
                meta[WORK_SCHEDULE_KEY] = encode_work_schedule(schedule)
                meta[WORK_WINDOW_KEY] = encode_work_window(dict(record, version=1, state="armed", timezone="Asia/Shanghai"))
                result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(parse_work_window(meta[WORK_WINDOW_KEY])["mode"], "schedule")
                self.assertEqual(result["work_mode"], "existing-only")
        period = work_schedule_state(schedule, now=now)
        for override in (dict(origin="manual"), dict(intake_until="2026-12-22T05:02:00Z"),
                         dict(state="paused"), dict(intake_until="invalid")):
            self.assertFalse(nd._previous_timed_window({**drain, "state": "armed", **override}, period))

    def test_malformed_work_schedule_fails_closed(self):
        cfg, io = self._make_io(datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc))
        io.issues[cfg["control_issue"]]["metadata"][WORK_SCHEDULE_KEY] = "{broken"
        res = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(res["exit_reason"], "invalid_work_schedule")
        self.assertEqual(res["dispatched"], 0)

    def test_install_defaults_to_weekday_schedule_and_preserves_operator_choices(self):
        case = test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.install()
        meta = case.issues["control"]["metadata"]
        self.assertEqual(parse_work_schedule(meta[WORK_SCHEDULE_KEY]), default_work_schedule())

        # Upgrading an older installation without mtw_native_work_schedule enables the default
        del meta[WORK_SCHEDULE_KEY]
        state = health.native_state(case.home)
        state.pop("work_schedule", None)
        save(case.home / "native.json", state)
        case.install()
        self.assertEqual(parse_work_schedule(meta[WORK_SCHEDULE_KEY]), default_work_schedule())

        # Disabling via work_window.py --schedule off persists across subsequent upgrades
        next(agent for agent in case.agents if agent["id"] == "qa")["instructions"] += "\n" + ww.DRAIN_MARKER
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return dict(runs=[], total=0)
            if a[:3] == ("issue", "metadata", "delete"):
                case.issues[a[3]]["metadata"].pop(a[a.index("--key") + 1], None)
                return {}
            return case.remote(*a)
        with (patch.object(ww, "check_scope"), patch.object(health, "check_scope"),
              patch.object(ww, "cli", side_effect=api), patch.object(health, "cli", side_effect=api)):
            off_res = ww.configure(case.home, schedule="off", apply=True)
        self.assertFalse(off_res["work_schedule"]["enabled"])
        case.install()
        self.assertFalse(parse_work_schedule(meta[WORK_SCHEDULE_KEY])["enabled"])

        # Another machine updating CONTROL's schedule is preserved when this machine later runs an update
        remote_sched = build_work_schedule("09:30-18:30")
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(remote_sched)
        case.install()
        self.assertEqual(parse_work_schedule(meta[WORK_SCHEDULE_KEY]), remote_sched)
        self.assertEqual(health.native_state(case.home)["work_schedule"], remote_sched)

    def test_watchdog_auto_resumes_on_next_workday_09_00_and_never_resumes_weekend_or_manual_pause(self):
        case = test_native.NativeInstallation()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.install()
        case.autos["qa-ap"]["status"] = "paused"  # Manually paused beforehand
        case.autos["native-ap"]["status"] = "paused"
        meta = case.issues["control"]["metadata"]
        # Retain coverage for an existing weekday-only custom schedule.
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        meta["mtw_native_operator_hold"] = WORK_WINDOW_HOLD_VALUE
        meta["mtw_native_activation"] = "paused"
        # Paused Friday 17:05 CST (2026-12-25 09:05Z)
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1, state="paused", mode="drain", origin="schedule",
            paused_at="2026-12-25T09:05:00Z", paused_by="dispatch",
            timezone="Asia/Shanghai", issue_ids=[],
            paused_autopilot_ids=["native-ap"],
        ))
        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return dict(runs=[], total=0)
            if a[:3] == ("issue", "metadata", "delete"):
                case.issues[a[3]]["metadata"].pop(a[a.index("--key") + 1], None)
                return {}
            return case.remote(*a)

        with patch.object(health, "check_scope"), patch.object(health, "cli", side_effect=api):
            # Saturday 10:00 CST -> stays paused
            sat = health.inspect(case.home, apply=True, recover_work_window=True,
                                 now=datetime(2026, 12, 26, 2, 0, 0, tzinfo=timezone.utc))
            self.assertNotIn("work_window_resumed", sat)
            self.assertEqual(case.autos["native-ap"]["status"], "paused")

            # Monday 08:59 CST -> stays paused
            mon_early = health.inspect(case.home, apply=True, recover_work_window=True,
                                       now=datetime(2026, 12, 28, 0, 59, 0, tzinfo=timezone.utc))
            self.assertNotIn("work_window_resumed", mon_early)
            self.assertEqual(case.autos["native-ap"]["status"], "paused")

            # Monday 09:00 CST (01:00Z) -> auto-resumes paused rules (keeping manual qa-ap paused)
            mon_open = health.inspect(case.home, apply=True, recover_work_window=True,
                                      now=datetime(2026, 12, 28, 1, 0, 0, tzinfo=timezone.utc))
            self.assertEqual(set(mon_open["work_window_resumed"]), {"native-ap"})
            self.assertIsNone(mon_open["operator_hold"])
            self.assertEqual(case.autos["qa-ap"]["status"], "paused")
            self.assertEqual(case.autos["native-ap"]["status"], "active")
            rearmed = parse_work_window(meta[WORK_WINDOW_KEY])
            self.assertEqual(rearmed["mode"], "schedule")
            self.assertEqual(rearmed["schedule_date"], "2026-12-28")
            self.assertEqual(rearmed["pause_at"], "2026-12-28T09:00:00Z")

            # Manual pause_now is NEVER auto-resumed
            case.autos["native-ap"]["status"] = "paused"
            meta["mtw_native_operator_hold"] = WORK_WINDOW_HOLD_VALUE
            meta[WORK_WINDOW_KEY] = encode_work_window(dict(
                version=1, state="paused", mode="pause_now",
                pause_at="2026-12-28T02:00:00Z", paused_at="2026-12-28T02:00:00Z",
                paused_by="operator", timezone="Asia/Shanghai",
                paused_autopilot_ids=["native-ap"],
            ))
            tue_open = health.inspect(case.home, apply=True, recover_work_window=True,
                                      now=datetime(2026, 12, 29, 1, 0, 0, tzinfo=timezone.utc))
            self.assertNotIn("work_window_resumed", tue_open)
            self.assertEqual(case.autos["native-ap"]["status"], "paused")


class WorkWindowFeishuNotificationTests(unittest.TestCase):
    def _make_io(self, now):
        cfg = tnd.make_config()
        io = tnd.FakeIO(cfg, now=now)
        scan_spec = legacy_scan_spec(cfg)
        io.autopilots["ap-scan"] = {
            "id": "ap-scan",
            "workspace_id": cfg["workspace"],
            "project_id": cfg["project"],
            "title": scan_spec["title"],
            "description": scan_spec["prompt"],
            "execution_mode": "run_only",
            "assignee_id": "agent-scan",
            "status": "active",
        }
        io.ap_runs["ap-scan"] = []
        return cfg, io

    def _make_notifier(self, sent, *, fail=False, enabled_event=True, routes=None):
        import feishu_notify as fn

        def post(url, payload, headers=None, timeout=15):
            if fail:
                raise RuntimeError("simulated feishu outage")
            sent.append(copy.deepcopy(payload))
            return 200, {"code": 0, "msg": "success"}

        cfg = {
            "enabled": True,
            "mode": "webhook",
            "webhook": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-ww-hook"},
            "default_mentions": ["ou_default"],
            "fallback_mention_all": True,
            "events": {"work_window": enabled_event},
            "routes": routes or {},
            "members": {"u1": {"name": "Alice", "open_id": "ou_alice"}},
        }
        return fn.FeishuNotifier(cfg, http_post=post)

    def test_schedule_expiry_notifies_draining_then_pause_with_duration_counts_and_waiting(self):
        # Tuesday 2026-12-22 09:00 CST == 01:00Z -> armed at 09:00 CST, closes 17:00 CST (09:00Z)
        start_utc = datetime(2026, 12, 22, 1, 0, 0, tzinfo=timezone.utc)
        expire_utc = datetime(2026, 12, 22, 9, 0, 5, tzinfo=timezone.utc)
        cfg, io = self._make_io(expire_utc)
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_SCHEDULE_KEY] = encode_work_schedule(legacy_work_schedule())
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1,
            state="armed",
            mode="schedule",
            origin="schedule",
            schedule_date="2026-12-22",
            armed_at=nd.format_utc(start_utc),
            pause_at="2026-12-22T09:00:00Z",
            timezone="Asia/Shanghai",
        ))
        # Two issues completed during the 09:00-17:00 window (1 business + 1 QA)
        done_bug = io.add_issue(
            "bug-done",
            status="done",
            title="mtw:[bug] 已修复的导出问题",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": io.scope},
        )
        done_bug["created_at"] = "2026-12-22T02:00:00Z"
        done_bug["updated_at"] = "2026-12-22T06:00:00Z"
        done_qa = io.add_issue(
            "qa-done",
            status="done",
            title="mtw:[qa] login / desktop",
            labels=("mtw:type:qa-session",),
            metadata={"mtw_native_scope": io.scope},
        )
        done_qa["created_at"] = "2026-12-22T03:00:00Z"
        done_qa["updated_at"] = "2026-12-22T04:00:00Z"
        # An old issue done yesterday must NOT be counted in today's window
        old_done = io.add_issue(
            "bug-old",
            status="done",
            title="mtw:[bug] 昨天已结单",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": io.scope},
        )
        old_done["created_at"] = "2026-12-21T02:00:00Z"
        old_done["updated_at"] = "2026-12-21T08:00:00Z"
        # One issue still waiting in review, one deferred needing human
        wait_bug = io.add_issue(
            "bug-wait",
            status="in_review",
            title="mtw:[bug] 登录按钮防连点",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:review:pending", "mtw:attempt:0"),
            metadata={"mtw_native_scope": io.scope, "mtw_candidate": f"100.n.dev.agent-dev:{tnd.SHA_BASE}:{tnd.SHA_COMMIT}:-:-:{tnd.SHA_TREE}"},
        )
        wait_bug["created_at"] = "2026-12-22T08:00:00Z"
        wait_bug["updated_at"] = "2026-12-22T08:30:00Z"
        human_bug = io.add_issue(
            "bug-human",
            status="todo",
            title="mtw:[bug] 支付回调超时",
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:need-human", "mtw:attempt:0"),
            metadata={"mtw_native_scope": io.scope},
        )
        human_bug["created_at"] = "2026-12-22T07:00:00Z"
        human_bug["updated_at"] = "2026-12-22T07:30:00Z"

        sent = []
        notifier = self._make_notifier(sent)
        res1 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
        self.assertEqual(res1["exit_reason"], "completed")
        self.assertEqual(len(sent), 1)
        card1 = sent[0]["card"]
        self.assertEqual(card1["header"]["template"], "orange")
        self.assertIn("已到期，正在收尾剩余工单", card1["header"]["title"]["content"])
        md1 = card1["elements"][0]["content"]
        self.assertNotIn("相关人员", md1)
        self.assertNotIn('<at id="all">', md1)
        self.assertIn("8 小时", md1)
        self.assertIn("循环排班", md1)
        self.assertIn("已完成 2 单（业务单 1、QA 会话 1）", md1)
        self.assertIn("本批共 2 单，等待完成 1 单，暂缓未完成 1 单", md1)
        self.assertIn("等待完成：`BUG-WAIT` mtw:[bug] 登录按钮防连点", md1)
        self.assertIn("暂缓未完成：`BUG-HUMAN` mtw:[bug] 支付回调超时（需要人工介入）", md1)

        # Second pass while still draining does NOT send a duplicate notice
        io.now_dt = datetime(2026, 12, 22, 9, 5, 0, tzinfo=timezone.utc)
        nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
        self.assertEqual(len(sent), 1)

        # Complete waiting issue 22 minutes after 17:00 -> pauses and sends completion notice
        io.now_dt = datetime(2026, 12, 22, 9, 22, 0, tzinfo=timezone.utc)
        io.issues["bug-wait"]["status"] = "done"
        io.issues["bug-wait"]["assignee_id"] = None
        io.issues["bug-wait"]["updated_at"] = "2026-12-22T09:21:00Z"
        for run in io.runs.get("bug-wait", []):
            run["status"] = "completed"
        res3 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
        self.assertEqual(res3["exit_reason"], "work_window_paused")
        self.assertEqual(len(sent), 2)
        card2 = sent[1]["card"]
        self.assertEqual(card2["header"]["template"], "green")
        self.assertIn("收尾完成，托管自动化已暂停", card2["header"]["title"]["content"])
        md2 = card2["elements"][0]["content"]
        self.assertIn("8 小时 22 分钟", md2)
        self.assertIn("收尾耗时 22 分钟", md2)
        self.assertIn("已完成 3 单（业务单 2、QA 会话 1）", md2)
        self.assertIn("本批共 2 单，已完成 1 单，暂缓未完成 1 单", md2)
        self.assertIn("暂缓未完成：`BUG-HUMAN`", md2)
        self.assertIn("2026-12-23 09:00 (Asia/Shanghai)", md2)
        self.assertIn("已暂停自动化", md2)

    def test_empty_single_shot_expiry_coalesces_into_one_paused_notice_and_outage_never_blocks_pause(self):
        start_utc = datetime(2026, 12, 22, 6, 0, 0, tzinfo=timezone.utc)
        expire_utc = datetime(2026, 12, 22, 8, 0, 5, tzinfo=timezone.utc)
        cfg, io = self._make_io(expire_utc)
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1,
            state="armed",
            mode="run_for",
            duration_seconds=7200,
            armed_at=nd.format_utc(start_utc),
            pause_at="2026-12-22T08:00:00Z",
            timezone="Asia/Shanghai",
        ))
        sent = []
        notifier = self._make_notifier(sent)
        res = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
        self.assertEqual(res["exit_reason"], "work_window_paused")
        # Coalesced into ONE notification (not two!)
        self.assertEqual(len(sent), 1)
        card = sent[0]["card"]
        self.assertEqual(card["header"]["template"], "blue")
        self.assertIn("已到期，托管自动化已暂停", card["header"]["title"]["content"])
        md = card["elements"][0]["content"]
        self.assertIn("2 小时", md)
        self.assertIn("限时窗口", md)
        self.assertIn("无待收尾工单", md)
        # Single-shot run_for does NOT claim Watchdog auto-resume
        self.assertNotIn("Watchdog 自动恢复", md)

        # Feishu outage NEVER blocks pause
        cfg2, io2 = self._make_io(expire_utc)
        io2.issues[cfg2["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1,
            state="armed",
            mode="run_for",
            duration_seconds=7200,
            armed_at=nd.format_utc(start_utc),
            pause_at="2026-12-22T08:00:00Z",
            timezone="Asia/Shanghai",
        ))
        failing = self._make_notifier([], fail=True)
        res_fail = nd.NativeDispatcher(cfg2, mode="dev", io=io2, notifier=failing).run()
        self.assertEqual(res_fail["exit_reason"], "work_window_paused")
        self.assertEqual(res_fail["notifications"]["failed"], 1)

        # Disabling work_window event suppresses the notice cleanly
        cfg3, io3 = self._make_io(expire_utc)
        io3.issues[cfg3["control_issue"]]["metadata"][WORK_WINDOW_KEY] = encode_work_window(dict(
            version=1,
            state="armed",
            mode="run_for",
            duration_seconds=7200,
            armed_at=nd.format_utc(start_utc),
            pause_at="2026-12-22T08:00:00Z",
            timezone="Asia/Shanghai",
        ))
        sent_off = []
        muted = self._make_notifier(sent_off, enabled_event=False)
        res_off = nd.NativeDispatcher(cfg3, mode="dev", io=io3, notifier=muted).run()
        self.assertEqual(res_off["exit_reason"], "work_window_paused")
        self.assertEqual(len(sent_off), 0)

    def test_manual_drain_after_paused_schedule_does_not_inherit_schedule_metadata(self):
        import queue_drain
        now = datetime(2026, 12, 22, 3, 0, 0, tzinfo=timezone.utc)
        paused_schedule = dict(
            version=1,
            state="paused",
            mode="drain",
            origin="schedule",
            window_mode="schedule",
            schedule_date="2026-12-21",
            started_at="2026-12-21T01:00:00Z",
            armed_at="2026-12-21T11:00:00Z",
            paused_at="2026-12-21T11:10:00Z",
            timezone="Asia/Shanghai",
            issue_ids=[],
        )
        record = queue_drain.arm({}, "scope", "ctrl-1", now, "Asia/Shanghai", paused_schedule)
        self.assertNotIn("origin", record)
        self.assertNotIn("schedule_date", record)
        self.assertNotIn("window_mode", record)
        self.assertNotIn("started_at", record)

    def test_scheduled_resume_handles_drained_run_for_and_pause_at_windows(self):
        from native_health import scheduled_work_window_resume
        from native_contract import default_work_schedule, encode_work_schedule, encode_work_window, WORK_SCHEDULE_KEY, WORK_WINDOW_KEY
        # Wednesday 09:05 CST (01:05Z) after Tuesday run_for window drained and paused at 18:10 CST (10:10Z)
        now = datetime(2026, 12, 23, 1, 5, 0, tzinfo=timezone.utc)
        meta = {
            WORK_SCHEDULE_KEY: encode_work_schedule(legacy_work_schedule()),
            WORK_WINDOW_KEY: encode_work_window(dict(
                version=1,
                state="paused",
                mode="drain",
                window_mode="run_for",
                armed_at="2026-12-22T10:00:00Z",
                paused_at="2026-12-22T10:10:00Z",
                timezone="Asia/Shanghai",
                issue_ids=[],
                paused_autopilot_ids=["ap-dev"],
            )),
            "mtw_native_operator_hold": "scheduled_pause",
        }
        plans = {"dev": dict(id="ap-dev", data=dict(autopilot=dict(status="paused")))}
        summary = dict(operator_hold="scheduled_pause")
        ids, replacement = scheduled_work_window_resume({}, plans, summary, meta, now)
        self.assertEqual(ids, ["ap-dev"])
        self.assertEqual(replacement["mode"], "schedule")


if __name__ == "__main__":
    unittest.main()
