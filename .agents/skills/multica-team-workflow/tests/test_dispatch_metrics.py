"""The local efficiency report must be precise without recording private ticket data."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import dispatch_metrics as flow
import dispatch_runtime
import general_metrics
import generalbot
import native_dispatch as nd
import test_generalbot as gb
import test_native_dispatch as fx
from setup_workflow import scope_marker


class Progress(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.now = datetime(2026, 12, 30, 5, 0, tzinfo=timezone.utc)
        self.scope, self.control = "scope", "control"

    def event(self, iid, ticket, kind, *, stage="dev", seconds=0, age=1000, previous=None, cause=None):
        stamp = self.now - timedelta(seconds=seconds)
        claim = dict(ticket=ticket, previous_ticket=previous, role=stage)
        row = dict(id=iid, title="private title", labels=[{"name": "mtw:type:bug"}],
                   metadata=dict(mtw_ticket=ticket, mtw_native_claim=json.dumps(claim)))
        if age is not None:
            row["created_at"] = (stamp - timedelta(seconds=age)).isoformat()
        return flow.event(row, kind, stamp, reason=cause)

    def save(self, events, *, now=None, limited=False, failed=False):
        flow.record(self.home, self.scope, self.control, now or (self.now - timedelta(seconds=1)), .03,
                    dict(writes=4, exit_reason="write_budget_reached" if limited else "completed"),
                    events, failed=failed)

    def read(self):
        return flow.progress(self.home, self.scope, self.control, self.now)

    def test_rates_deduplicate_tickets_pending_retries_and_resumed_human_work(self):
        self.save([self.event("old", "o", "done")], now=self.now - timedelta(days=9))
        self.save([
            self.event("first", "a", "assigned", seconds=100),
            self.event("first", "a", "retry", seconds=90),
            self.event("first", "b", "assigned", previous="a", seconds=70),
            self.event("first", "b", "advanced", seconds=55),
            self.event("first", "c", "assigned", stage="review", previous="b", seconds=50),
            self.event("first", "c", "done", age=900),
            self.event("first", "c", "done", age=9999),  # same outcome read twice
            self.event("second", "d", "retry"),
            self.event("second", "e", "retry"),
            self.event("second", "f", "human", cause="infrastructure_retry_exhausted:secret"),
            self.event("second", "g", "done", age=1800),  # later manual recovery
            self.event("third", "h", "retry"),
            self.event("third", "h", "repair"),
            self.event("fourth", "i", "done", age=None),
        ], limited=True)
        data = self.read()
        current = data["current"]
        self.assertEqual(data["previous"]["issues"], 1)
        self.assertEqual((current["issues"], current["completed"], current["human_pct"]), (4, 3, 25))
        self.assertEqual(current["retries"], dict(issues=3, succeeded=1, pending=1, human=1, success_pct=50))
        self.assertEqual(current["cycle_seconds"], dict(count=2, median=1350, p90=1800))
        self.assertEqual(current["dispatch_wait_seconds"]["review"]["median"], 5)
        self.assertEqual(current["human_causes"], {"retry_limit": 1})
        self.assertEqual(current["repair"], 1)
        self.assertEqual(current["limited_passes"], 1)
        self.assertEqual(current["dispatch_ms"]["median"], 30)
        self.assertEqual(current["writes"], 4)
        self.assertNotIn("secret", str(data))
        self.assertEqual(flow.progress(self.home, self.scope, "new", self.now)["current"]["passes"], 0)

    def test_no_samples_and_incomplete_files_never_claim_zero_rates(self):
        empty = self.read()["current"]
        self.assertIsNone(empty["human_pct"])
        self.assertIsNone(empty["cycle_seconds"]["median"])
        self.assertIsNone(empty["retries"]["success_pct"])
        self.save([self.event("a", "a", "retry")])
        self.assertIsNone(self.read()["current"]["retries"]["success_pct"])
        path, = self.home.glob("dispatch-progress-*.json")
        path.write_text('{"private": "unknown"}', encoding="utf8")
        with self.assertRaises(ValueError):
            self.save([])
        self.assertEqual(self.read()["skipped_days"], 1)
        self.assertIn("unknown", path.read_text())

    def test_hourly_rollover_never_rereads_completed_hours_in_the_dispatch_path(self):
        first = self.now - timedelta(hours=1)
        self.save([self.event("a", "one", "retry")], now=first)
        stored, = self.home.glob("dispatch-progress-*.json")
        prior = stored.read_bytes()
        with patch.object(flow, "load", side_effect=AssertionError("old hour reopened")):
            self.save([self.event("a", "two", "done")], now=self.now)
        self.assertEqual(stored.read_bytes(), prior)
        data = flow.progress(self.home, self.scope, self.control, self.now + timedelta(seconds=1))
        self.assertEqual(data["current"]["retries"]["success_pct"], 100)
        stored.write_text("not a journal", encoding="utf8")
        data = flow.progress(self.home, self.scope, self.control, self.now + timedelta(seconds=1))
        self.assertEqual(data["skipped_days"], 1)
        self.assertEqual(data["current"]["completed"], 1)
        self.assertIsNone(data["current"]["retries"]["success_pct"])

    def test_bounded_rotation_and_window_boundaries(self):
        for day in range(21, 0, -1):
            self.save([self.event(str(day), str(day), "done")], now=self.now - timedelta(days=day))
        self.save([], now=self.now)  # right end excluded
        self.assertEqual(len(list(self.home.glob("dispatch-progress-*.json"))), 15)
        for section in ("previous", "current"):
            self.assertEqual(self.read()[section]["completed"], 7)
        with patch.object(flow, "MAX_PASSES", 2):
            for i in range(4):
                self.save([], now=self.now + timedelta(seconds=i+1))
            later = flow.progress(self.home, self.scope, self.control, self.now + timedelta(seconds=6))
            self.assertEqual(later["truncated_days"], 1)
        with self.assertRaises(ValueError):
            self.save([], now=self.now - timedelta(days=15))

    def test_dispatch_records_only_real_transitions_and_handles_unavailable_disk(self):
        for outcome in ("retry", "human", "review", "done", "dry", "invalid", "disk"):
            with self.subTest(outcome=outcome):
                home = self.home / outcome
                home.mkdir()
                cfg, io, item = fx.NativeDispatchTests()._finished_dev()
                if outcome == "done":
                    cfg, io = fx.NativeDispatchTests()._merged_issue()
                    item = io.issues["bug-same-tree"]
                else:
                    ticket = item["metadata"]["mtw_ticket"]
                    if outcome in ("retry", "human"):
                        item["metadata"]["mtw_result"] = ticket + ":" + outcome
                    if outcome == "human":
                        item["metadata"]["mtw_human_action"] = ticket + ":decision"
                item["title"] = "sensitive-title"
                item["metadata"]["unused"] = "secret-canary"
                io.ap_runs["ap-dev"][0].update(status="running", task_id="t", created_at=io.now().isoformat())
                d = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="wrong" if outcome == "invalid" else "t",
                                        dry_run=outcome == "dry")
                d.require_live_trigger = True
                d.runtime_home = home
                if outcome == "disk":
                    with patch.object(flow, "save", side_effect=OSError("secret-canary")):
                        report = dispatch_runtime.run_exclusive(d)
                    self.assertEqual(report["dispatched"], 1)
                    self.assertTrue(any(a["kind"] == "progress_record_unavailable" for a in report["actions"]))
                else:
                    dispatch_runtime.run_exclusive(d)
                result = flow.progress(home, io.scope, cfg["control_issue"], io.now() + timedelta(seconds=1))["current"]
                if outcome in ("dry", "invalid", "disk"):
                    self.assertEqual(result["passes"], 0)
                    self.assertFalse(list(home.glob("dispatch-progress-*.json")))
                    continue
                self.assertEqual(result["issues"], 1)
                self.assertEqual(result["completed"], int(outcome == "done"))
                self.assertEqual(result["retries"]["issues"], int(outcome == "retry"))
                if outcome == "human":
                    self.assertEqual(result["human_causes"], {"decision": 1})
                text = next(home.glob("dispatch-progress-*.json")).read_text(encoding="utf8")
                for value in ("sensitive-title", "secret-canary", item["id"], item["metadata"]["mtw_ticket"]):
                    self.assertNotIn(value, text)

    def test_efficiency_combines_timeline_and_metering_with_wrapped_task_pages(self):
        base = gb.GeneralbotTests()
        base.setUp()
        state, data = base.state, base.data
        scope = nd.scope_digest(state)
        io = self.now - timedelta(hours=1)
        data["issues"] = [gb.issue(1, "mtw:type:bug", metadata=dict(mtw_native_scope=scope))]
        node = dict(id="ib", name="Issue", runtime_id="rt", max_concurrent_tasks=1)
        state["agents"].append(dict(role="Issuebot", agent_id="ib"))
        data["agents"].append(dict(node, status="idle", instructions=scope_marker(state, "Issue", "issue")))
        state["embedded"] = dict(dispatcher_agent="Dispatch", issuebot_agent=node)
        self.scope, self.control = scope, state["control_issue"]
        self.save([self.event("1", "a", "assigned"), self.event("1", "a", "done")])
        calls = []
        row = dict(id="first", workspace_id="w", agent_id="ib", issue_id="1", status="completed",
                   created_at=io.isoformat(), started_at=io.isoformat(),
                   completed_at=(io + timedelta(minutes=2)).isoformat(),
                   usage=[dict(model="example", input_tokens=7, output_tokens=4)])

        def api(*args):
            calls.append(args)
            self.assertEqual(args[:3], ("agent", "tasks", "ib"))
            if "--before" in args:
                self.assertEqual(args[-1], "next")
                return dict(tasks=[dict(row, id="second", usage=None, status="failed",
                                        failure_reason="quota exceeded")], has_more=False)
            return dict(tasks=[row], has_more=True, next_cursor="next")

        with patch.object(generalbot, "snapshot", return_value=data):
            report = generalbot.run(self.home, state, api, "efficiency", self.now)
        stats = report["efficiency"]
        self.assertEqual(stats["progress"]["current"]["completed"], 1)
        self.assertEqual(stats["resources"]["runs"], 2)
        self.assertEqual(stats["resources"]["tokens"]["input_tokens"], dict(total=7, measured=1))
        self.assertEqual(stats["workers"][0]["quota"], 1)
        self.assertIn("已计量 1/2", str(report["summary"]))
        self.assertEqual(len(calls), 2)
        self.assertNotIn("Private title", str(stats))

    def test_history_does_not_count_unrelated_issues_or_ignore_a_truncated_window(self):
        row = dict(workspace_id="ws", agent_id="a", issue_id="other", created_at=self.now.isoformat())
        def api(*cmd):
            index = int(cmd[-1]) if "--before" in cmd else 0
            return dict(tasks=[dict(row, id=str(index))], has_more=True, next_cursor=str(index+1))
        self.assertEqual(general_metrics.history(api, {"workspace": "ws"}, "a", {"wanted"}, self.now), ([], True))
        with self.assertRaises(RuntimeError):
            general_metrics.history(lambda *args: {"tasks": [], "has_more": True}, {"workspace": "ws"},
                                    "a", {"wanted"}, self.now)
