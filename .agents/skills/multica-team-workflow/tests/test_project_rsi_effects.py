"""Post-repair evidence is scoped to the actual issue, execution environment and attempt."""
import copy
from datetime import datetime, timedelta, timezone
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import general_metrics
import project_rsi_cases as cases
import project_rsi_learning as learning
from native_contract import scope_digest


class RepairEffects(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 30, 16, tzinfo=timezone.utc)
        self.state = dict(workspace="w", project="p", repository="a/b", branch="dev", control_issue="ctrl",
                          embedded=dict(pools=dict(qa=[dict(id="qa", runtime_id="rt")])))
        self.scope = scope_digest(self.state)
        self.calls = []
        self.items, self.runs = {}, {}

    def when(self, minutes):
        return (self.now - timedelta(minutes=minutes)).isoformat()

    def example(self, iid, *, minutes=30, action="patch", **changes):
        ticket = "123.now.qa.qa"
        claim = dict(agent="qa", role="qa", run_id="new", ticket=ticket)
        self.items[iid] = dict(id=iid, workspace_id="w", project_id="p", status="done", labels=[],
                               metadata=dict(mtw_native_scope=self.scope, mtw_ticket=ticket, mtw_consumed=ticket,
                                             mtw_native_claim=json.dumps(claim), mtw_result=ticket + ":done"))
        self.runs[iid] = [dict(id="new", agent_id="qa", issue_id=iid, runtime_id="rt", workspace_id="w",
                               created_at=self.when(10), started_at=self.when(9), completed_at=self.when(1),
                               status="completed", attribution={"source": "delegation"})]
        report = dict(action=action, diagnosis="复核本机工具曾读取已经失效的临时文件",
                      resolution="保留消费记录后再清理临时文件并核验结果",
                      learning=dict(root_cause="early-cleanup", mechanism="清理临时文件发生在交接确认之前",
                                    prevention="check", proposal="增加消费前后中断的回归测试",
                                    validation="用独立快照复验原先失败的步骤"))
        packet = dict(cause="queue", facts=dict(mtw_native_claim=dict(role="qa")), labels=["mtw:type:bug"],
                      runs=[dict(id="old", failure_class="network")])
        c = dict(issue=iid, at=self.now.timestamp() - minutes*60 - 60, fingerprint="fp-" + iid,
                 status="applied", applied_at=self.when(minutes), report=report, packet=packet,
                 verified_release="a"*24, resumed=True)
        return dict(c, **changes)

    def data(self, *rows):
        return dict(scope=self.scope, cases={f"{i:032x}": c for i, c in enumerate(rows)})

    def api(self, *args):
        self.calls.append(args)
        target = {"get": self.items, "runs": self.runs}[args[1]][args[2]]
        if isinstance(target, Exception):
            raise target
        return copy.deepcopy(target)

    def check(self, data, *, open_ids=None, api=None, now=None):
        return cases.followup(None, self.state, api or self.api, data, now or self.now, observed_open=open_ids)

    def test_one_read_per_issue_latest_repair_and_reopen_revokes_success(self):
        old, latest, unrelated = self.example("a", minutes=60), self.example("a"), self.example("b")
        data = self.data(old, latest, unrelated)
        self.assertEqual(self.check(data)["issues"], 2)
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(old["outcome"]["attributed"])
        self.assertTrue(latest["outcome"]["attributed"])
        first = latest["outcome"].copy()
        self.calls.clear()
        self.assertEqual(self.check(data, open_ids=set())["retained_closed"], 3)
        self.assertEqual(self.calls, [])
        self.assertEqual(latest["outcome"], first)
        self.items["a"].update(status="blocked", assignee_type="member")
        self.check(data, open_ids={"a"}, now=self.now + timedelta(hours=1))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(latest["outcome"]["status"], "reblocked")
        self.assertTrue(latest["outcome"]["regressed"])
        self.assertEqual(latest["outcome"]["first_progress"], first["first_progress"])

    def test_unsupported_outcomes_never_count_as_confirmed_success(self):
        for reason in ("cancel", "wrong_runtime", "not_started", "wrong_scope", "diagnosis", "not_resumed",
                       "manual", "not_applied", "duplicate", "preexisting", "old_run", "active", "failed", "outage"):
            with self.subTest(reason=reason):
                c = self.example("x")
                row, run = self.items["x"], self.runs["x"][0]
                if reason == "cancel":
                    row["status"] = "cancelled"
                elif reason == "wrong_runtime":
                    run["runtime_id"] = "old"
                elif reason == "not_started":
                    run.pop("started_at")
                elif reason == "wrong_scope":
                    row["metadata"]["mtw_native_scope"] = "other"
                elif reason == "diagnosis":
                    c["report"]["action"] = "diagnosed"
                elif reason == "not_resumed":
                    c.pop("resumed")
                elif reason == "manual":
                    run["attribution"]["source"] = "manual"
                elif reason == "not_applied":
                    c.pop("applied_at")
                elif reason == "duplicate":
                    row["duplicate_of"] = "y"
                elif reason == "preexisting":
                    run["id"] = "old"
                elif reason == "old_run":
                    run["created_at"] = self.when(40)
                elif reason == "active":
                    run["status"] = "running"
                elif reason == "failed":
                    row["status"] = "in_progress"
                    run["status"] = "failed"
                elif reason == "outage":
                    self.runs["x"] = RuntimeError("offline")
                self.check(self.data(c))
                outcome = c.get("outcome") or {}
                self.assertFalse(outcome.get("attributed") and outcome.get("status") in ("closed", "advanced"))
                if reason == "cancel":
                    self.assertEqual(outcome["status"], "cancelled")
                if reason == "outage":
                    self.assertTrue(c.get("observation_pending"))

    def test_parallel_failure_isolation_and_recovery(self):
        a, b = self.example("a"), self.example("b")
        data = self.data(a, b)
        original = self.items["b"]
        self.items["b"] = TimeoutError("unavailable")
        barrier = threading.Barrier(2, timeout=4)

        def api(*args):
            if args[1] == "get":
                barrier.wait()
            return self.api(*args)

        with patch.object(cases, "is_real_cli", return_value=True):
            first = self.check(data, api=api)
        self.assertEqual(first["unavailable"], 1)
        self.assertTrue(a["outcome"]["attributed"])
        self.assertTrue(b["observation_pending"])
        self.items["b"] = original
        self.assertEqual(self.check(data, open_ids=set())["issues"], 1)
        self.assertTrue(b["outcome"]["attributed"])
        self.assertNotIn("observation_pending", b)

    def test_completed_run_needs_real_ticket_progress_before_it_is_a_positive_example(self):
        for state in ("retry", "reject", "fail", "regression", "unknown", "missing", "old_run",
                      "not_consumed", "in_handoff", "wrong_agent", "action", "closed_without_result",
                      "approved_intake", "missing_stage"):
            with self.subTest(state=state):
                c = self.example("x")
                row, run = self.items["x"], self.runs["x"][0]
                meta = row["metadata"]
                ticket = meta["mtw_ticket"]
                if state in ("retry", "reject", "fail", "regression", "unknown"):
                    row["status"] = "in_progress"
                    meta["mtw_result"] = ticket + ":" + state
                elif state in ("missing", "closed_without_result"):
                    if state == "missing":
                        row["status"] = "in_progress"
                    del meta["mtw_result"]
                elif state == "old_run":
                    run["id"] = "other"
                elif state == "not_consumed":
                    meta["mtw_consumed"] = "previous"
                elif state == "in_handoff":
                    meta["mtw_native_handoff"] = "pending"
                elif state == "wrong_agent":
                    run["agent_id"] = "operator"
                elif state == "action":
                    meta["mtw_qa_action"] = ticket + ":billing"
                else:
                    row["status"] = "in_review"
                    meta["mtw_result"] = ticket + ":intake"
                    if state == "approved_intake":
                        row["labels"].append(dict(name=cases.POLICY["transitions"]["qa:intake"]["stage"]))
                self.check(self.data(c))
                result = learning.effect(c)
                self.assertEqual(result in learning.GOOD, state == "approved_intake")
                if state in ("fail", "reject", "regression"):
                    self.assertEqual(result, "failed")
                if state in ("missing", "retry", "unknown", "missing_stage"):
                    self.assertEqual(result, "pending")

    def test_new_ticket_with_an_old_wait_is_observable_but_not_a_confirmed_fix(self):
        case = self.example("x")
        self.items["x"].update(status="in_progress")
        self.items["x"]["metadata"]["mtw_result"] = "111.past.qa.qa:wait_fixture"
        data = self.data(case)
        self.check(data)
        self.assertEqual(case["outcome"]["status"], "advanced")
        self.assertFalse(case["outcome"]["attributed"])
        stats = learning.effectiveness(data, self.now)["current"]
        self.assertEqual((stats["issues"], stats["assessed"], stats["progress"]), (1, 0, 0))
        self.assertIsNone(stats["progress_pct"])

    def test_verified_example_requires_matching_context_and_loses_priority_after_recurrence(self):
        history = self.example("prior")
        current = self.example("current", status="running", report={})
        self.check(self.data(history))

        def group(item):
            return learning.summarize(self.data(history), self.now, current=item)["groups"][0]

        self.assertEqual(group(current)["verified_example"]["outcome"], "done")
        for change in ("issue", "type", "cause", "action", "eligibility", "historical", "outage"):
            with self.subTest(change=change):
                row = copy.deepcopy(current)
                orig = copy.deepcopy(history)
                if change == "issue":
                    row["issue"] = history["issue"]
                elif change == "type":
                    row["packet"]["labels"] = ["mtw:type:feature"]
                elif change == "cause":
                    row["packet"]["runs"][0]["failure_class"] = "timeout"
                elif change == "action":
                    row["packet"]["facts"]["mtw_human_action"] = "ticket:decision"
                elif change == "eligibility":
                    del history["verified_release"]
                elif change == "historical":
                    history["outcome"] = dict(attributed=True, status="closed")
                elif change == "outage":
                    history["observation_pending"] = True
                self.assertNotIn("verified_example", group(row))
                history = orig
        self.items["prior"]["status"] = "blocked"
        self.check(self.data(history))
        self.assertTrue(group(current)["review_again"])
        self.assertNotIn("verified_example", group(current))
        self.assertEqual(group(current)["outcomes"], {"regressed": 1})

    def test_efficiency_is_deduplicated_scoped_read_only_and_excludes_indeterminate_outcomes(self):
        good = self.example("private", minutes=30)
        old = self.example("private", minutes=40)
        previous = self.example("previous", minutes=60*24*8)
        cancelled = self.example("cancelled")
        self.items["cancelled"]["status"] = "cancelled"
        pending = self.example("pending")
        self.items["pending"]["status"] = "in_progress"
        self.runs["pending"][0]["status"] = "running"
        failed = self.example("failure")
        self.items["failure"]["status"] = "blocked"
        unknown = self.example("unknown", resumed=False)
        data = self.data(good, old, previous, cancelled, pending, failed, unknown)
        self.check(data)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            path = home / cases.JOURNAL
            self.assertIsNone(general_metrics.repair_effects(home, self.scope, self.now))
            path.write_text(json.dumps(data), encoding="utf8")
            before = path.read_bytes()
            self.assertTrue(general_metrics.repair_effects(home, "elsewhere", self.now)["unavailable"])
            effects = general_metrics.repair_effects(home, self.scope, self.now)
            self.assertEqual(before, path.read_bytes())
            self.assertEqual(effects["previous"]["done"], 1)
            current = effects["current"]
            self.assertEqual((current["issues"], current["assessed"], current["progress_pct"]), (5, 2, 50))
            self.assertEqual([current[k] for k in ("pending", "cancelled", "unknown", "reblocked")], [1]*4)
            self.assertNotIn("private", json.dumps(effects))
            path.write_text("not json", encoding="utf8")
            self.assertTrue(general_metrics.repair_effects(home, self.scope, self.now)["unavailable"])
            self.assertIsNone(learning.effectiveness(self.data(), self.now)["current"]["progress_pct"])

    def test_verifier_feedback_is_bounded_and_redacts_before_clipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            text = ("password=" + "private" * 32000 + "\nFAIL: test_regression\n"
                    + "test passed\n" * 410 + "Authorization: Bearer do-not-emit\n")
            (root / "verification.log").write_text(text, encoding="utf8")
            (root / "node-verification.log").write_text("not ok 14 - browser\ntoken=hidden", encoding="utf8")
            with patch.object(Path, "read_text", side_effect=AssertionError("unbounded read")):
                report = cases.verifier_feedback(root, ValueError("validation failed"))
            self.assertLessEqual(len(report), 9000)
            self.assertIn("validation failed", report)
            self.assertIn("FAIL: test_regression", report)
            self.assertIn("not ok 14", report)
            for secret in ("private", "do-not-emit", "hidden"):
                self.assertNotIn(secret, report)

    def test_recent_failed_repair_has_priority_but_never_overrides_focus_or_a_newer_fix(self):
        c = self.example("recur")
        self.example("old")
        for key, row in self.items.items():
            row.update(identifier="T-" + key, status="blocked", created_at=self.when(600 if key == "old" else 300),
                       labels=[dict(name="mtw:need-human")])
        data = self.data(c)
        self.check(data)
        report = dict(issues=[dict(issue="T-" + iid, cause="manual") for iid in self.items])
        rows = list(self.items.values())
        self.assertEqual(cases.choose(rows, report, data, self.now)[0]["id"], "recur")
        info = learning.prior_failure(data, self.now, dict(issue="recur"))
        self.assertTrue(info["review_again"])
        self.assertEqual(info["outcome"], "reblocked")
        self.assertNotIn("resolution", info)
        with patch.dict(data, focus=dict(issue="old", until=self.now.timestamp()+600)):
            self.assertEqual(cases.choose(rows, report, data, self.now)[0]["id"], "old")
        self.assertEqual(learning.regression_cases(data, self.now + timedelta(days=8)), {})
        current = dict(c, applied_at=self.when(2), outcome=dict(version=2, status="running"))
        data["cases"]["b"*32] = current
        self.assertEqual(learning.regression_cases(data, self.now), {})
        self.assertIsNone(learning.prior_failure(data, self.now, dict(issue="recur")))

    def test_independent_validation_rejects_test_changes_in_source_or_verified_copy(self):
        for validation in ("candidate", "integrated"):
            for target in ("original", "copy"):
                for mutation in ("edit", "add", "remove"):
                    with self.subTest(validation=validation, target=target, mutation=mutation), \
                            tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp).resolve()
                        source = root / "candidate"
                        (source / "scripts").mkdir(parents=True)
                        (source / "tests").mkdir()
                        code = source / "scripts/native_dispatch.py"
                        code.write_text("value = 0\n")
                        runner = source / "tests/contracts.py"
                        runner.write_text("pass\n")
                        case = dict(base=cases.snapshot(source))
                        code.write_text("value = 1\n")
                        (source / "tests/test_rsi_sample.py").write_text("assert 1\n")

                        def mutate(cmd, **kwargs):
                            tests = source / "tests" if target == "original" else Path(cmd[2]).parent
                            if mutation == "remove":
                                (tests / "test_rsi_sample.py").unlink()
                            elif mutation == "edit":
                                (tests / "contracts.py").write_text("print('unchecked')\n")
                            else:
                                (tests / "test_rsi_extra.py").write_text("pass\n")
                            return subprocess.CompletedProcess(cmd, 0)

                        with patch.object(cases.subprocess, "run", side_effect=mutate), self.assertRaisesRegex(
                                ValueError, "回归测试"):
                            if validation == "candidate":
                                cases.validate_patch(root, case)
                            else:
                                cases.recheck_snapshot(root, "f"*40)
                        self.assertNotIn("verified_release", case)
