"""Measure the original queue and execution windows without treating a gap as an active Run."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import generalbot
import native_dispatch as nd
import run_metrics as measurements
from setup_workflow import scope_marker
import test_generalbot as gb


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.end = self.start + timedelta(days=7)

    def row(self, i, begin, finish, **extra):
        def stamp(seconds):
            return (self.start + timedelta(seconds=seconds)).isoformat()
        base = dict(issue_id="private", id=str(i), status="completed", created_at=stamp(begin - 5),
                    started_at=stamp(begin), completed_at=stamp(finish), error="private-secret")
        return dict(base, **extra)

    def test_separate_time_windows_failure_causes_and_observed_handoffs(self):
        dev = [self.row(1, 1, 20), self.row(2, 31, 81, status="failed", failure_reason="codex_semantic_inactivity"),
               self.row(3, 100, 180, status="cancelled"), self.row(4, 301, 300),
               self.row(5, -30, -10), self.row(6, 10, 604800)]
        rev = [self.row(7, 108, 125), self.row(8, 160, 234, status="timed_out")]
        report = measurements.bottlenecks({k: measurements.role_samples(rows, self.start, self.end)
                                           for k, rows in (("dev", dev), ("review", rev))}, partial=True)
        self.assertTrue(report["partial"])
        review, worker = report["roles"]
        self.assertEqual((review["role"], review["causes"], review["failed_seconds"]["total"]),
                         ("review", {"timeout": 1}, 74))
        self.assertEqual(worker["causes"], {"inactivity": 1})
        self.assertEqual(worker["queue_seconds"], dict(samples=2, total=10, median=5, p90=5))
        self.assertEqual(worker["execution_seconds"]["p90"], 50)
        self.assertEqual([(r["source"], r["target"], r["seconds"]["total"]) for r in report["observed_gaps"]],
                         [("review", "review", 30), ("dev", "dev", 6)])
        self.assertNotIn("private", json.dumps(report))
        self.assertIn("不完整", str(measurements.summary(report)))

    def test_overlaps_unknowns_and_missing_start_are_not_zero_time_successes(self):
        rows = [self.row(1, 2, 8), self.row(2, 5, 10), self.row(3, 18, 22),
                self.row(4, 40, 50, started_at=None, status="failed", failure_reason="provider password-secret")]
        results = measurements.bottlenecks(
            {"dev": measurements.role_samples(rows, self.start, self.end)}, partial=True)
        role, = results["roles"]
        self.assertEqual(role["failed_seconds"], dict(samples=0, total=None, median=None, p90=None))
        self.assertEqual(role["causes"], {"other": 1})
        gap, = results["observed_gaps"]
        self.assertEqual(gap["seconds"]["total"], 13)
        self.assertNotIn("password", json.dumps(results))
        self.assertFalse(measurements.summary({}))

    def test_token_cost_and_partial_coverage_are_explicit(self):
        valid = dict(input_tokens=150, output_tokens=40, cache_read_tokens=4000)
        rows = [self.row(1, 11, 20, status="failed", usage=[valid, valid]),
                self.row(2, 30, 40, status="failed", usage=[valid, {"input_tokens": 200}]),
                self.row(3, 60, 90, usage=[valid])]
        stats = measurements.bottlenecks({"verify": measurements.role_samples(rows, self.start, self.end)}, partial=False)
        role, = stats["roles"]
        self.assertEqual((role["failed_tokens"]["samples"], role["failed_tokens"]["total"]), (1, 380))
        self.assertEqual(role["completed_tokens"]["median"], 190)
        self.assertIn("1/2", str(measurements.summary(stats)))
        for value in (None, -1, False, 1.5, "10"):
            self.assertIsNone(measurements.direct_tokens(dict(usage=[dict(valid, input_tokens=value)])))

    def test_scope_runtime_and_late_pages_of_a_heavily_used_worker(self):
        base = gb.GeneralbotTests()
        base.setUp()
        state, data = base.state, base.data
        scope = nd.scope_digest(state)
        data["issues"] = [gb.issue(1, "mtw:type:bug", metadata=dict(mtw_native_scope=scope)),
                          gb.issue(2, "mtw:type:bug", metadata=dict(mtw_native_scope="other"))]
        node = dict(id="ib", name="Issue", runtime_id="live", max_concurrent_tasks=1)
        state["agents"].append(dict(role="Issuebot", agent_id="ib"))
        data["agents"].append(dict(node, status="idle", instructions=scope_marker(state, "Issue", "issue")))
        state["embedded"] = dict(dispatcher_agent="Dispatch", issuebot_agent=node)
        calls = []

        def api(*args):
            page = int(args[-1]) if "--before" in args else 1
            calls.append(page)
            row = self.row(page, 1200 - page * 20, 1210 - page * 20, workspace_id="w", agent_id="ib",
                           runtime_id="retired" if page == 2 else "live", issue_id="2" if page == 3 else "1")
            return dict(tasks=[row], has_more=page != 9, next_cursor=str(page + 1))

        with tempfile.TemporaryDirectory() as tmp, patch.object(generalbot, "snapshot", return_value=data):
            stats = generalbot.run(Path(tmp).resolve(), state, api, "efficiency", self.end)["efficiency"]
        self.assertEqual(calls, list(range(1, 10)))
        self.assertFalse(stats["workers"][0]["history_truncated"])
        self.assertEqual(stats["resources"]["runs"], 7)
        report = stats["bottlenecks"]
        self.assertEqual(report["roles"][0]["runs"], 7)
        self.assertIn("P90", str(measurements.summary(report)))
        self.assertNotIn("private", json.dumps(stats))
