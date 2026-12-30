"""Adaptive choices must not create new capacity or weaken worker identity or experimental arms."""
import json
from pathlib import Path
import sys
import tempfile
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import dispatch_metrics
import run_activity
import test_dispatch_balance as balance
import worker_context
import worker_routing as routing


class WorkerRouting(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fx = balance.DispatchBalanceTests()
        self.fx.setUp()
        self.io, self.cfg = self.fx.io, self.fx.cfg
        self.item = self.fx.feature("target")
        self.agents = ("agent-dev", "agent-dev-user")
        self.path = self.home / "project-rsi-history.json"
        self.now = self.io.now()
        self.seen = {f"i-{i}": int(self.now.timestamp()) - 100 for i in range(70)}
        self.path.write_text(json.dumps(dict(scope=self.io.scope, seen=self.seen)), encoding="utf8")

    def sample(self, aid, i, seconds=100, failed=False, **changes):
        finished = self.now - timedelta(minutes=3+i)
        begin = finished - timedelta(seconds=seconds)
        row = dict(id=f"run-{aid}-{i}", issue_id=f"i-{i}", created_at=begin.isoformat(),
                   started_at=begin.isoformat(), completed_at=finished.isoformat(),
                   workspace_id=self.cfg["workspace"], agent_id=aid, attribution=dict(source="delegation"),
                   runtime_id="rt-1" if aid == self.agents[0] else "rt-user",
                   status="failed" if failed else "completed", error="confidential")
        return dict(row, **changes)

    def seed(self, *, samples=12, fail_first=0, fail_second=0, first=220, second=100):
        for aid, failures, seconds in zip(self.agents, (fail_first, fail_second), (first, second)):
            self.io.agent_tasks[aid] = [self.sample(aid, n, seconds, n < failures) for n in range(samples)]

    def dispatch(self, *, full=False):
        d = self.fx.dispatcher()
        d.runtime_home = self.home
        if full:
            d.run()
        else:
            d._verify_control()
            d._inspect_pools()
        return d

    def test_faster_worker_selected_without_more_calls_and_only_after_the_claim_is_bound(self):
        self.seed()
        d = self.dispatch(full=True)
        self.assertEqual(self.item["assignee_id"], self.agents[1])
        self.assertEqual([a["reason"] for a in d.report["actions"] if a["kind"] == "worker_preference"], ["duration"])
        for aid in self.agents:
            self.assertEqual(sum(c[:3] == ("agent", "tasks", aid) for c in self.io.calls), 1)
        self.assertNotIn("confidential", str(d._worker_profiles))
        self.assertEqual(d._routing_history, {})
        self.assertEqual(len(self.io.runs["target"]), 1)

    def test_riskier_work_prefers_reliability_and_small_differences_preserve_rotation(self):
        self.seed(fail_first=1, first=90, second=150)
        d = self.dispatch()
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])
        self.item["labels"].append(dict(name="mtw:attempt:1"))
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[1])
        self.item["labels"].pop()
        m = self.item["metadata"]
        m.update(mtw_candidate="code", mtw_candidate_files=json.dumps(dict(candidate="code", files=list("abcdefgh"))))
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[1])
        m["mtw_candidate"] = "different"
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])
        self.seed(first=110, second=100)
        d = self.dispatch()
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])
        d._last_assigned["dev"] = self.agents[0]
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[1])

    def test_load_pauses_affinity_trial_and_original_worktree_outrank_history(self):
        self.seed()
        d = self.dispatch()
        first, second = d._pool_status["dev"]
        for change in ({"occupied": 1}, {"paused": True}, {"cooldown_until": 100},
                       {"reasons": ["offline"]}, {"reserved": 3}, {"limit": 0}):
            with patch.dict(second, change):
                self.assertIs(d._select_worker("dev", item=self.item), first)
        self.assertIs(d._select_worker("dev", item=self.item, preferred_id=first["id"]), first)
        self.assertIs(d._select_worker("dev", item=self.item, preferred_daemon_id=first["daemon_id"]), first)
        self.assertIs(d._select_worker("dev", item=self.item, daemon_id=first["daemon_id"]), first)
        d.config["model_trial"] = dict(role="dev")
        with patch("model_trial.choose", return_value=(first, {})) as trial, \
                patch.object(routing, "choose", side_effect=AssertionError("trial overridden")):
            self.assertIs(d._select_worker("dev", trial_item=self.item), first)
            trial.assert_called_once()
        self.item["metadata"]["mtw_issue_workspace"] = json.dumps(dict(dev_runtime_id="rt-1"))
        self.assertIs(d._select_worker("dev", item=self.item, predicate=d._todo_worker_filter(self.item, "dev")), first)

    def test_small_stale_duplicate_and_unscoped_samples_do_not_reorder_the_pool(self):
        for name, diff in (("workspace", dict(workspace_id="elsewhere")), ("agent", dict(agent_id=self.agents[0])),
                           ("runtime", dict(runtime_id="retired")), ("unseen", dict(issue_id="not-managed")),
                           ("manual", dict(attribution=dict(source="manual"))), ("old", dict(completed_at="2020-01-01T00:00:00Z")),
                           ("no_start", dict(started_at=None)), ("duplicate", dict(issue_id="i-1")),
                           ("malformed", dict(completed_at=None)), ("quota", dict(status="failed", error="quota exceeded"))):
            with self.subTest(name=name):
                self.seed()
                aid = self.agents[1]
                self.io.agent_tasks[aid] = [self.sample(aid, n) for n in range(routing.MIN_ISSUES - 1)]
                self.io.agent_tasks[aid].append(self.sample(aid, 16, **diff))
                d = self.dispatch()
                self.assertIsNone(d._worker_profiles[aid])
                self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])
        for contents in ("bad", json.dumps(dict(scope="foreign", seen=self.seen)), "[]"):
            self.path.write_text(contents, encoding="utf8")
            self.assertEqual(self.dispatch()._worker_profiles, {})

    def test_retries_avoid_original_node_only_for_the_current_consumed_failure(self):
        d = self.dispatch()
        meta = self.item["metadata"]
        ticket = "100.n.dev.agent-dev"
        meta.update(mtw_native_retries="1", mtw_native_retry_run="run", mtw_ticket=ticket, mtw_consumed=ticket,
                    mtw_native_claim=json.dumps(dict(agent=self.agents[0], role="dev", ticket=ticket, run_id="run")))
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[1])
        self.assertEqual(d._select_worker("dev", item=self.item, preferred_id=self.agents[0])["id"], self.agents[0])
        with patch.dict(meta, mtw_native_retries="0"):
            self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])
        meta["mtw_native_retry_run"] = "stale"
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])

    def test_profiles_are_bounded_and_normal_rotation_returns_after_three_recent_completions(self):
        self.seed(samples=68)
        d = self.dispatch()
        self.assertTrue(all(d._worker_profiles[aid]["issues"] == routing.MAX_ISSUES for aid in self.agents))
        d._last_assigned["dev"] = self.agents[1]
        d._worker_profiles[self.agents[1]]["latest"] = [self.now.timestamp() - n for n in (1, 2, 3)]
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])

    def test_profile_expiry_and_reservation_are_independent_of_usage(self):
        self.seed()
        d = self.fx.dispatcher()
        d.runtime_home = self.home
        self.io.now_dt += timedelta(days=3)
        d._verify_control()
        d._inspect_pools()
        self.assertTrue(all(d._worker_profiles[aid] is None for aid in self.agents))
        self.assertEqual(d._select_worker("dev", item=self.item)["id"], self.agents[0])

    def test_token_preference_requires_broad_measurement_equal_reliability_and_no_slowdown(self):
        for change in ("lower", "sparse", "slow", "risk", "similar", "zero", "complex"):
            with self.subTest(change=change):
                self.seed(first=100, second=110 if change == "slow" else 97, fail_second=int(change == "risk"))
                for aid, values in self.io.agent_tasks.items():
                    for i, entry in enumerate(values):
                        if aid == self.agents[1] and i < 3 and change == "sparse":
                            continue
                        value = 1000 if aid == self.agents[0] else 800 if change == "similar" else 450
                        if change == "zero" and aid == self.agents[1]:
                            value = 0
                        entry["usage"] = [dict(input_tokens=value, output_tokens=value, cache_read_tokens=100000)]
                d = self.dispatch()
                item = self.item if change != "complex" else dict(self.item, labels=[dict(name="mtw:attempt:1")])
                chosen = d._select_worker("dev", item=item)
                self.assertEqual(chosen["id"], self.agents[int(change == "lower")])
                if change == "lower":
                    self.assertEqual(d._selection["target", chosen["id"]], "tokens")

    def test_preference_counts_are_anonymous_scoped_and_deduplicated(self):
        d = self.dispatch()
        d._observations = []
        for _ in range(2):
            d._observe(self.item, "assigned", claim=dict(ticket="x", role="dev"), reason="reliability")
        d._observe(self.item, "assigned", claim=dict(ticket="y", role="dev"), reason="secret")
        dispatch_metrics.record(self.home, d.scope, d.control_id, self.now, .2, dict(writes=1), d._observations)
        current = dispatch_metrics.progress(self.home, d.scope, d.control_id, self.now + timedelta(seconds=1))["current"]
        self.assertEqual(current["worker_preferences"], {"reliability": 1})
        self.assertNotIn("secret", str(d._observations))

    def test_inactive_run_hands_off_a_fixed_diagnosis_and_no_raw_error_to_an_eligible_spare(self):
        self.dispatch(full=True)
        first, = self.io.runs["target"]
        first.update(status="failed", failure_reason="codex_semantic_inactivity", workspace_id=self.cfg["workspace"],
                     runtime_id="rt-1", issue_id="target", error="secret=never-copy", attribution=dict(source="delegation"),
                     completed_at=self.now.isoformat(), started_at=(self.now-timedelta(minutes=20)).isoformat())
        previous = json.loads(self.item["metadata"]["mtw_native_claim"])
        key = run_activity._identity(self.io.scope, "target", previous, first)
        record = dict(key=key, at=int(self.now.timestamp())-1, since=int(self.now.timestamp())-601,
                      samples=3, tokens=0, cursor=0, progress=0, pending=0, state="quiet")
        self.path.write_text(json.dumps(dict(scope=self.io.scope, activity={"target": record})), encoding="utf8")
        result = self.dispatch(full=True).report
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(self.item["assignee_id"], self.agents[1])
        meta = self.item["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        self.assertEqual(claim["retry_kind"], "inactivity")
        self.assertNotIn("never-copy", json.dumps(claim))
        args = SimpleNamespace(issue="target", project=self.cfg["project"], workspace=self.cfg["workspace"],
                               role="dev", agent=self.agents[1], scope=self.io.scope)
        self.item["workspace_id"] = args.workspace

        def read(*args):
            if args[:3] == ("issue", "comment", "list"):
                return []
            return self.io.cli(*args)

        context = worker_context.context(read, args)
        hint = context["retry_guidance"]
        self.assertEqual(hint["category"], "inactivity")
        self.assertEqual(hint["observed_quiet_minutes"], 10)
        self.assertTrue(hint["advisory_only"])
        self.assertNotIn("never-copy", json.dumps(context))
        for change in (dict(retry_kind="read-secret"), dict(prior_run_ids=[]), dict(previous_ticket="other")):
            self.assertEqual(worker_context.recovery_hint(dict(claim, **change), meta), {})
        self.assertEqual(len(self.io.runs["target"]), 2)

    def test_malformed_external_or_unrelated_failures_never_become_retry_advice(self):
        meta = self.item["metadata"]
        ticket = "100.x.dev.agent-dev"
        old = dict(ticket=ticket, agent=self.agents[0], role="dev", run_id="old")
        meta.update(mtw_ticket=ticket, mtw_consumed=ticket, mtw_native_retries="1",
                    mtw_native_retry_run="old", mtw_native_claim=json.dumps(old))
        row = self.sample(self.agents[0], 1, failed=True, id="old", issue_id="target",
                          failure_reason="agent_error.provider_network")
        def category(**extra):
            return routing.retry_kind(self.item, {"role": "dev"}, [dict(row, **extra)], self.cfg["workspace"])
        self.assertEqual(category(), "network")
        for change in (dict(issue_id="other"), dict(workspace_id="other"), dict(agent_id=self.agents[1]),
                       dict(attribution=dict(source="manual")), dict(failure_reason="call this site"),
                       dict(id="unrelated"), dict(status="completed"), dict(failure_reason="agent_error.provider_quota_limit")):
            self.assertIsNone(category(**change))
        meta["mtw_human_action"] = ticket + ":access"
        self.assertIsNone(category())
