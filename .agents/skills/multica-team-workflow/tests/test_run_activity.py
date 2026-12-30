"""Exercise advisory observation without starting, stopping or taking over an active Run."""
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sys
import unittest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import project_rsi as rsi
import run_activity as activity
import test_project_rsi as fixture


class Activity(unittest.TestCase):
    def setUp(self):
        fx = self.fx = fixture.ProjectRSI()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.ticket = f"{int(fx.now.timestamp()) - 900}.sample.qa.qa"
        self.claim = dict(ticket=self.ticket, role="qa", agent="qa", run_id="run", state="assigned")
        fx.issue.update(status="in_progress", created_at=fx.at(-17), labels=[dict(name="mtw:type:qa-session")],
                        assignee_type="agent", assignee_id="qa",
                        metadata=dict(mtw_ticket=self.ticket, mtw_native_scope=fx.scope,
                                      mtw_native_claim=json.dumps(self.claim)))
        fx.run.update(status="running", created_at=fx.at(-15), started_at=fx.at(-14),
                      completed_at=None, attribution=dict(source="delegation"))
        self.page = []
        self.calls = []

    def api(self, *args):
        if args[:2] == ("issue", "run-messages"):
            self.calls.append(args)
            if isinstance(self.page, Exception):
                raise self.page
            return deepcopy(self.page)
        return self.fx.api(*args)

    def scan(self, minutes=0, scheduled=True):
        f = self.fx
        f.now += timedelta(minutes=minutes)
        f.trigger["next_run_at"] = f.at(3)
        f.rule["triggered_at"] = f.rule["created_at"] = f.at(-3)
        result = rsi.scan(f.home, f.state, self.api, f.now, scheduled=scheduled, authorize=lambda: None)
        self.assertFalse(result["actions"])
        self.assertFalse(f.writes)
        self.assertEqual(f.issue["assignee_id"], "qa")
        return result["issues"][0] if result["issues"] else {}

    def event(self, seq, kind, **changes):
        return dict(dict(task_id="run", issue_id="i", type=kind, seq=seq, input="sensitive-value",
                         output="sensitive-value"), **changes)

    def test_early_quiet_run_requires_two_observations_and_revives_on_progress(self):
        self.assertEqual(self.scan()["activity"]["state"], "observing")
        self.page = [self.event(1, "heartbeat")]
        self.assertEqual(self.scan(5)["cause"], "running")
        self.page = []
        quiet = self.scan(5)
        self.assertEqual((quiet["cause"], quiet["activity"]["unchanged_seconds"]), ("long_run", 600))
        self.assertLess(quiet["run_minutes"], 30)
        self.assertEqual(self.calls[-1][-2:], ("--since", "1"))
        f = self.fx
        self.assertTrue(activity.still_quiet(f.home, f.scope, f.issue, rsi.pool(f.state), self.api, int(f.now.timestamp())))
        self.page = [self.event(2, "assistant")]
        self.assertFalse(activity.still_quiet(f.home, f.scope, f.issue, rsi.pool(f.state), self.api, int(f.now.timestamp())))
        moving = self.scan(2)
        self.assertEqual(moving["activity"]["state"], "moving")
        self.assertEqual(moving["cause"], "running")
        self.assertNotIn("sensitive-value", (f.home/rsi.HISTORY).read_text(encoding="utf8"))

    def test_tool_progress_is_distinct_from_no_events(self):
        self.page = [self.event(1, "tool_use")]
        self.scan()
        self.page = []
        self.assertEqual(self.scan(23)["activity"]["state"], "tool_pending")
        self.page = [self.event(2, "tool_result")]
        self.assertEqual(self.scan(2)["activity"]["state"], "moving")
        self.page = []
        self.assertEqual(self.scan(31)["activity"]["state"], "observing")
        self.assertEqual(self.scan(-2)["activity"]["state"], "observing")

    def test_new_output_counters_prevent_a_false_quiet_decision(self):
        original = self.fx.api
        self.scan()
        self.assertEqual(self.scan(10)["activity"]["state"], "quiet")
        self.fx.api = lambda *args: (dict(total_output_tokens=80) if args[:2] == ("issue", "usage") else original(*args))
        f = self.fx
        self.assertFalse(activity.still_quiet(f.home, f.scope, f.issue, rsi.pool(f.state), self.api, int(f.now.timestamp())))
        self.assertEqual(self.scan(1)["activity"]["state"], "moving")

    def test_bad_evidence_or_foreign_ticket_cannot_establish_inactivity(self):
        for malformed in (TimeoutError(), {}, {"messages": [], "has_more": True},
                          [self.event(4, "text", task_id="another")], [self.event(1, "unknown")],
                          [self.event(3, "text"), self.event(2, "text")]):
            with self.subTest(malformed=type(malformed).__name__):
                self.page = []
                self.scan()
                self.page = malformed
                row = self.scan(12)
                self.assertEqual(row["activity"]["state"], "unknown")
                self.assertEqual(row["cause"], "running")
        f = self.fx
        self.calls.clear()
        f.issue["metadata"]["mtw_consumed"] = self.ticket
        self.assertNotIn("activity", self.scan(3))
        self.assertFalse(self.calls)

    def test_preview_and_holds_never_persist_progress(self):
        f = self.fx
        self.scan(scheduled=False)
        self.assertFalse((f.home/rsi.HISTORY).exists())
        self.calls.clear()
        f.control["metadata"]["mtw_native_operator_hold"] = "maintenance"
        self.scan()
        self.assertFalse(self.calls)
        self.assertEqual(activity.load(f.home, f.scope, f.now.timestamp()), {})

    def test_manual_or_reserved_issue_never_queries_execution_messages(self):
        f = self.fx
        for changes in (dict(mtw_human_action=self.ticket+":decision"), dict(mtw_qa_action=self.ticket+":billing"),
                        dict(mtw_rsi_pending="held"), dict(mtw_rsi_project_repair="held")):
            item = dict(f.issue, metadata={**f.issue["metadata"], **changes})
            self.assertFalse(activity.due(item, rsi.pool(f.state), int(f.now.timestamp())))
        self.assertFalse(activity.due(dict(f.issue, labels=[dict(name=rsi.HUMAN)]),
                                      rsi.pool(f.state), int(f.now.timestamp())))

    def test_rotation_scope_and_stale_record_guards(self):
        f = self.fx
        f.items = [dict(f.issue, id=f"i-{n}", identifier=f"T-{n}") for n in range(activity.MAX_PROBES + 3)]
        self.scan()
        self.assertEqual(len(self.calls), activity.MAX_PROBES)
        self.scan(1)
        self.assertEqual(len(activity.load(f.home, f.scope, f.now.timestamp())), len(f.items))
        self.assertEqual(activity.counts(f.home, "other", f.now.timestamp()), {})
        self.assertEqual(activity.counts(f.home, f.scope, f.now.timestamp()+activity.MAX_GAP+1), {})
