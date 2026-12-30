"""Controlled dispatch comparisons, automatic fallback and operator precedence."""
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
import dispatch_feedback as policy
import dispatch_metrics as flow
import native_dispatch as nd
import project_rsi as rsi
import test_native_dispatch as dispatch
import test_project_rsi as fixtures
import test_worker_routing as routing


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        self.stamp = int(self.now.timestamp())
        self.group = "a"*24
        self.events = []

    def sample(self, category, arm, index, *, failed=False, duration=180, group=None):
        group = group or self.group
        iid = flow._digest("case-" + arm + str(index))
        ticket = flow._digest("ticket-" + arm + str(index))
        previous = flow._digest("previous-" + arm + str(index))
        end = self.stamp - 30 - index
        common = dict(issue=iid, stage="dev", ticket=ticket)
        start = dict(common, kind="assigned", at=end-duration)
        if category == "route":
            start["route_key"] = group
            if arm != "rotation":
                start["selection"] = arm
        else:
            self.events.append(dict(common, at=end-duration-60, ticket=previous, kind="retry", pace=arm, pace_key=group))
            start.update(previous=previous, retry_key=group)
        self.events.extend([start, dict(common, at=end, kind="retry" if failed else "advanced")])

    def learn(self, scope="scope", control="control"):
        flow.record(self.home, scope, control, self.now, .2, dict(writes=5), self.events)
        snapshot = policy.refresh(self.home, scope, control, self.now, None)
        (self.home / rsi.HISTORY).write_text(json.dumps(dict(scope=scope, feedback=snapshot)), encoding="utf8")
        return policy.read(self.home, scope, control, self.stamp)

    def test_repeated_failures_suspend_only_the_affected_preference_and_expire(self):
        for i in range(10):
            self.sample("route", "rotation", i)
            self.sample("route", "duration", i, failed=i<4)
        decision = self.learn()
        self.assertTrue(policy.rotate(decision, self.group, "duration"))
        self.assertFalse(policy.rotate(decision, self.group, "tokens"))
        self.assertFalse(policy.rotate(decision, "b"*24, "duration"))
        self.assertEqual(policy.report(decision)["actions"], {"rotate": 1})
        rule, = decision["rules"]
        for bad in ([rule, rule], [dict(rule, observed=1)], [dict(rule, reason="unknown")],
                    [dict(rule, until=self.stamp+policy.HOLD+1)]):
            self.assertFalse(policy._live(dict(decision, rules=bad), "scope", "control", self.stamp))
        for scope, control, delta in (("scope", "other", 1), ("other", "control", 1),
                                      ("scope", "control", -1), ("scope", "control", policy.FRESH)):
            self.assertFalse(policy.read(self.home, scope, control, self.stamp + delta))
        self.assertEqual(policy.assess(self.events, self.stamp+policy.HOLD)["rules"], [])
        with patch.object(flow, "feedback_events", side_effect=AssertionError("unnecessary scan")):
            self.assertEqual(policy.refresh(self.home, "scope", "control", self.now, decision), decision)

    def test_slow_successes_regress_but_tiny_duplicate_or_incomplete_samples_do_not_tune(self):
        for i in range(8):
            self.sample("route", "rotation", i)
            self.sample("route", "tokens", i, duration=360)
        result = policy.assess(self.events, self.stamp)
        self.assertEqual(result["rules"][0]["reason"], "duration")
        for rows in (self.events[:-1], self.events[:-2]*30, self.events[1:],
                     self.events + [dict(self.events[-1], kind="retry")]):
            self.assertEqual(policy.assess(rows, self.stamp)["rules"], [])
        self.events[-1]["stage"] = "qa"
        self.assertEqual(policy.assess(self.events, self.stamp)["rules"], [])

    def test_cooldown_lengthens_then_rolls_back_on_no_improvement(self):
        for i in range(8):
            self.sample("retry", "standard", i, failed=i<5)
        tuned = policy.assess(self.events, self.stamp)
        self.assertEqual(policy.delay(tuned, self.group, 60), 180)
        self.assertEqual(policy.delay(tuned, self.group, 180), 360)
        self.assertEqual(policy.delay(tuned, self.group, 2700), 2700)
        for i in range(4):
            self.sample("retry", "extended", i, failed=i < 3)
        restored = self.learn()
        self.assertEqual(policy.delay(restored, self.group, 60), 60)
        self.assertEqual(policy.report(restored)["actions"], {"restore_retry": 1})
        for event in self.events:
            if "retry_key" in event:
                event["retry_key"] = "f"*24
        self.assertEqual(policy.assess(self.events, self.stamp)["rules"], [])

    def test_broken_records_failed_passes_and_truncation_restore_defaults(self):
        for i in range(9):
            self.sample("retry", "standard", i, failed=True)
        flow.record(self.home, "scope", "control", self.now, .1, dict(writes=1), self.events, failed=True)
        self.assertFalse(policy.refresh(self.home, "scope", "control", self.now, None)["rules"])
        path, = self.home.glob("dispatch-progress-*.json")
        data = json.loads(path.read_text(encoding="utf8"))
        data["truncated"] = True
        data["passes"][0]["failed"] = False
        for raw in (json.dumps(data), "invalid"):
            path.write_text(raw, encoding="utf8")
            result = policy.refresh(self.home, "scope", "control", self.now, None)
            self.assertTrue(result["incomplete"])
            self.assertEqual(policy.delay(result, self.group, 60), 60)

    def test_installed_worker_rotation_obeys_matching_scoped_rule(self):
        fx = routing.WorkerRouting()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.seed()
        d = fx.dispatch()
        self.home = fx.home
        members = d._pool_status["dev"]
        self.group = policy.route_key("dev", [], "ordinary", members)
        for i in range(9):
            self.sample("route", "rotation", i)
            self.sample("route", "duration", i, failed=i < 5)
        self.learn(d.scope, d.control_id)
        # Uninstrumented previews do not consume or update a live policy.
        self.assertEqual(d._select_worker("dev", item=fx.item)["id"], fx.agents[1])
        d._observations = []
        self.assertEqual(d._select_worker("dev", item=fx.item)["id"], fx.agents[0])
        with patch.dict(members[0], paused=True):
            self.assertEqual(d._select_worker("dev", item=fx.item)["id"], fx.agents[1])
        d._discover_autopilots()
        d._run_dev_lane([fx.item])
        self.assertEqual(fx.item["assignee_id"], fx.agents[0])
        self.assertEqual(d._observations[-1]["route_key"], self.group)
        self.assertNotIn("selection", d._observations[-1])

    def test_pacing_on_prestart_failure_never_changes_retry_budget_or_operator_hold(self):
        cfg, io, item = dispatch.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        meta.pop("mtw_result")
        meta.pop("mtw_candidate")
        run = io.runs["feature"][0]
        run.update(status="failed", started_at=None, failure_reason="agent_error.provider_network", runtime_id="rt-1",
                   workspace_id=cfg["workspace"], issue_id="feature", attribution=dict(source="delegation"))
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.runtime_home = self.home
        self.group = policy.retry_key("dev", None, "agent-dev", "rt-1", "network")
        for i in range(8):
            self.sample("retry", "standard", i, failed=i < 6)
        self.learn(d.scope, d.control_id)
        d._observations = []
        d._verify_control()
        d._inspect_pools()
        d._run_dev_lane([io.cli("issue", "get", "feature")])
        self.assertEqual(meta["mtw_native_retries"], "1")
        self.assertEqual(json.loads(io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])["until"],
                         self.stamp+180)
        self.assertEqual(d._observations[-1]["pace"], "extended")
        self.assertEqual(d._observations[-1]["pace_key"], self.group)
        self.assertNotIn("agent-dev", json.dumps(d._observations))

    def test_real_released_and_reassigned_tickets_feed_only_one_timing_sample(self):
        cfg, io, item = dispatch.NativeDispatchTests()._finished_dev()
        item["metadata"].pop("mtw_result")
        item["metadata"].pop("mtw_candidate")
        def tick():
            d = nd.NativeDispatcher(cfg, mode="dev", io=io)
            d.runtime_home = self.home
            d._observations = []
            d._verify_control()
            d._discover_autopilots()
            d._inspect_pools()
            d._run_dev_lane([io.cli("issue", "get", "feature")])
            self.events.extend(d._observations)
            return d.report["dispatched"]

        def fail():
            io.runs["feature"][-1].update(status="failed", started_at=None, runtime_id="rt-1",
                failure_reason="agent_error.provider_network", workspace_id=cfg["workspace"],
                issue_id="feature", attribution={"source": "delegation"})

        fail()
        self.assertEqual(tick(), 0)
        io.now_dt += timedelta(seconds=61)
        self.assertEqual(tick(), 1)
        fail()
        io.now_dt += timedelta(seconds=5)
        self.assertEqual(tick(), 0)
        cohorts = policy._outcomes(self.events + self.events)
        self.assertEqual(len(cohorts), 1)
        sample, = next(iter(cohorts.values())).values()
        self.assertEqual(sample[1:], (True, 66))
        self.assertEqual(len(io.runs["feature"]), 2)

    def test_one_history_read_per_live_pass_and_no_authorization_from_record_contents(self):
        fx = routing.WorkerRouting()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.seed()
        d = fx.fx.dispatcher()
        d.runtime_home = fx.home
        d._observations = []
        d._verify_control()
        original = Path.read_text
        reads = []

        def count(path, *args, **kwargs):
            if path == fx.path:
                reads.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", count):
            d._inspect_pools()
            d._select_worker("dev", item=fx.item)
            d._activity_for("target", {}, {})
            self.assertFalse(d._tuning_rules())
        self.assertEqual(reads, [fx.path])
        self.assertEqual(d.writes, 0)


class CapacityRollback(unittest.TestCase):
    def test_no_successful_sample_needed_to_detect_three_distinct_failed_tasks(self):
        f = fixtures.ProjectRSI()
        f.setUp()
        self.addCleanup(f.doCleanups)
        worker = rsi.pool(f.state)["qa"]
        rows = [dict(f.run, id=f"run-{n}", issue_id=str(n), attribution={"source": "delegation"},
                     created_at=f.at(-4), completed_at=f.at(-2)) for n in range(3)]
        def evaluate(tasks):
            return rsi.repeated_failures(tasks, f.state, worker, {"0", "1", "2"},
                                         f.now.timestamp()-300, f.now.timestamp())
        self.assertEqual(evaluate(rows)["failures"], 3)
        self.assertIsNone(evaluate(rows[:2]*4))
        for change in (dict(runtime_id="old"), dict(attribution={"source": "manual"}),
                       dict(workspace_id="other"), dict(issue_id="other"), dict(created_at=f.at(-8)),
                       dict(completed_at=f.at(1)), dict(status="running")):
            self.assertIsNone(evaluate(rows[:2]+[dict(rows[2], **change)]))

    def test_only_restore_our_own_limit_after_three_verified_non_improving_completions(self):
        for change in ("poor", "better", "two", "admin", "paused", "different_runtime", "expired"):
            with self.subTest(change=change):
                f = fixtures.ProjectRSI()
                f.setUp()
                self.addCleanup(f.doCleanups)
                f.agent.update(status="working")
                f.run.update(status="running", started_at=f.at(-39), completed_at=None)
                f.items = [dict(f.issue, id=str(i), status="in_progress", assignee_id="qa", labels=[]) for i in range(3)]
                key = rsi.PREFIX + "qa"
                old = [(f.now, 2100, 75000)] * 3 + [(f.now, 300, 10000)] * 5
                with patch.object(rsi, "samples", return_value=old):
                    self.assertEqual(f.scan()["actions"][0]["kind"], "reduce_contention")
                f.now += timedelta(minutes=16 if change == "expired" else 6)
                if change == "admin":
                    f.control["metadata"][key] = "operator"
                if change == "paused":
                    f.control["metadata"][rsi.BOT_PAUSE_PREFIX+"qa"] = "paused"
                if change == "different_runtime":
                    f.agent["runtime_id"] = "replacement"
                cohort = [(f.now, 800 if change == "better" else 2600, 70000)] * (2 if change == "two" else 3)
                with patch.object(rsi, "samples", return_value=cohort):
                    report = f.scan()
                if change in ("poor", "expired"):
                    self.assertNotIn(key, f.control["metadata"])
                    self.assertEqual(report["actions"][0]["early"], change == "poor")
                else:
                    self.assertIn(key, f.control["metadata"])
                if change == "admin":
                    self.assertEqual(f.control["metadata"][key], "operator")
