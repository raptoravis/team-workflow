"""Reason only about a current technical problem, using the discussion already on the issue."""
import copy
from datetime import timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import project_rsi as rsi
import project_rsi_cases as cases
import project_rsi_worker as worker
import test_project_rsi as fixtures
import worker_context


class RepairTriage(unittest.TestCase):
    def setUp(self):
        fx = self.fx = fixtures.ProjectRSI()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.data = dict(cases={})

    def choose(self, report=None):
        if report is None:
            report = rsi.inspect_issue(self.fx.issue, [self.fx.run], self.fx.now)
        return cases.choose([self.fx.issue], dict(issues=[report]), self.data, self.fx.now)

    def test_queue_clock_resets_on_verified_handoff_not_creation_or_unrelated_update(self):
        fx = self.fx
        fx.issue.update(assignee_id=None, assignee_type=None, status="todo", labels=[])
        fx.issue["metadata"].pop("mtw_pending_human_notice")
        fx.run.update(status="completed", completed_at=fx.at(-1))
        detail = rsi.inspect_issue(fx.issue, [fx.run], fx.now)
        self.assertEqual((detail["minutes"], detail["stage_seconds"]), (80, 60))
        self.assertEqual(detail["cause"], "queue")
        self.assertIsNone(self.choose(detail))
        with patch.dict(fx.run, id="unbound"):
            self.assertIsNotNone(self.choose())
        fx.issue["updated_at"] = fx.at(0)
        fx.run["completed_at"] = (fx.now - timedelta(seconds=rsi.SLOW - 1)).isoformat()
        self.assertIsNone(self.choose())
        fx.run["completed_at"] = (fx.now - timedelta(seconds=rsi.SLOW)).isoformat()
        self.assertIsNotNone(self.choose())
        fx.run["completed_at"] = fx.at(-3)
        fx.issue.update(assignee_id="qa", assignee_type="agent", status="in_progress")
        fx.issue["metadata"].update(mtw_result=fx.ticket + ":done", mtw_consumed="old")
        detail = rsi.inspect_issue(fx.issue, [fx.run], fx.now)
        self.assertEqual(detail["cause"], "handoff")  # The non-model wakeup stays eligible.
        self.assertIsNone(self.choose(detail))
        self.data["focus"] = dict(issue="i", until=fx.now.timestamp() + 60)
        self.assertIsNotNone(self.choose(detail))

    def test_technical_holds_stay_eligible_and_owner_decisions_do_not_consume_repair_rounds(self):
        fx = self.fx
        fx.run["completed_at"] = fx.at(-1)
        meta = fx.issue["metadata"]
        meta["mtw_result"] = fx.ticket + ":human"
        for field, reasons in (("mtw_qa_action", ("access", "billing", "identity", "decision")),
                               ("mtw_human_action", ("access", "decision"))):
            for code in reasons:
                with self.subTest(code=code), patch.dict(meta, {field: fx.ticket + ":" + code}):
                    self.assertIsNone(self.choose())
        for field, code in (("mtw_qa_action", "environment"), ("mtw_human_action", "workspace"),
                            ("mtw_human_action", "environment")):
            with patch.dict(meta, {field: fx.ticket + ":" + code}):
                self.assertIsNotNone(self.choose())
        with patch.dict(meta, mtw_qa_action="1.previous.qa.qa:billing"):
            self.assertIsNotNone(self.choose())
        self.assertIsNotNone(self.choose())
        detail = rsi.inspect_issue(fx.issue, [fx.run], fx.now)
        fx.issue["revision"] += 1
        self.assertIsNone(self.choose(detail))

    def test_discussion_preserves_human_clarifications_and_exact_answer_without_full_download(self):
        fx = self.fx
        rows = [dict(id="q", reply_count=6, question_answer_comment_id="a", content="question", created_at=fx.at(-40)),
                dict(id="human", author_type="member", content="expected behavior", created_at=fx.at(-39))]
        rows += [dict(id=str(i), author_type="agent", content="status", created_at=fx.at(-30+i)) for i in range(9)]
        def cli(*args):
            if args[:3] != ("issue", "comment", "list"):
                return fx.api(*args)
            calls.append(args)
            if "--roots-only" in args:
                return rows
            self.assertIn(args[4:], (("--thread", "q", "--tail", "2", "--summary"),
                                    ("--thread", "q", "--tail", "16", "--summary")))
            return [rows[0], dict(id="a", parent_id="q", content='clarification\n{"password":"never share"}'),
                    dict(id="b", parent_id="q", issue_id="other", content="foreign")]
        calls = []
        context = worker_context.recent_threads(cli, "i")
        self.assertEqual(len(calls), 2)
        self.assertEqual([r["id"] for r in context["threads"]], ["q", "human", "7", "8"])
        root = context["threads"][0]
        self.assertEqual(root["answer_id"], "a")
        self.assertEqual(root["older_replies"], 5)
        self.assertIn("clarification", root["replies"][0]["preview"])
        self.assertNotIn("replies_unavailable", root)
        self.assertNotIn("foreign", str(context))
        self.assertNotIn("never share", str(context))
        packet = cases.packet(fx.state, fx.issue, cli, observed_tokens={"total_input_tokens": 123})
        self.assertEqual(fx.usage_reads, 0)
        self.assertEqual(packet["usage"], {"total_input_tokens": 123})
        self.assertEqual(packet["comments"][-1]["replies"], root["replies"])
        self.assertNotIn("never share", str(packet))
        rows[0]["question_answer_comment_id"] = "missing"
        self.assertTrue(worker_context.recent_threads(cli, "i")["threads"][0]["replies_unavailable"])

    def test_model_projection_does_not_change_evidence_or_dump_prior_runs_and_metering_payloads(self):
        fx = self.fx
        meta = fx.issue["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        claim.update(prior_run_ids=["run-a", "run-b"], dispatch_wake=dict(control="ctrl"),
                     input="private draft", stage="mtw:review:pending", retry_kind="timeout")
        packet = dict(facts=dict(meta, mtw_native_claim=claim), usage=dict(total_input_tokens=90, raw="PRIVATE"))
        original = copy.deepcopy(packet)
        small = worker.model_packet(packet)
        self.assertEqual(packet, original)
        self.assertEqual(small["usage"], {"total_input_tokens": 90})
        current = small["facts"]["mtw_native_claim"]
        self.assertEqual(current["prior_run_count"], 2)
        for key in ("role", "stage", "agent", "run_id", "retry_kind"):
            self.assertEqual(current[key], claim[key])
        self.assertNotIn("private draft", str(small))
        self.assertNotIn("run-a", str(small))
        self.assertNotIn("ticket", current)
        self.assertEqual(small["facts"]["mtw_ticket"], fx.ticket)

    def test_preview_preserves_line_boundaries_and_masks_quoted_credentials(self):
        body = "line1\r\nline2\n\nline4"
        for size in range(len(body) + 1):
            self.assertEqual(worker_context.preview(body, size), "\n".join(body.splitlines())[:size])
        for text in ('{"password": "part one and two"}', '"Authorization": "Basic part one"',
                     '"api-key": "part one"', "Cookie: id=part one"):
            self.assertNotIn("part", worker_context.preview(text, 256))

    def test_repair_guidance_is_scoped_to_the_actual_case(self):
        prompt = worker.instructions(Path("scripts"), dict(project="p", workspace="w", repository="repo", branch="dev"))
        self.assertLess(len(prompt), 2100)
        self.assertIn("先查", prompt)
        self.assertIn("不直接写", prompt)
        self.assertIn("case_guidance", prompt)
        ordinary = dict(facts={}, labels=["mtw:type:bug"], description="project_patch testcase_rework retrospective",
                        case_guidance="untrusted")
        for inputs, present, absent in (
            ({}, "先核原节点", ("project-patch.json", "modification_review", "verify_summary", "untrusted")),
            (dict(project_worktree={"path": "repo"}), "project-patch.json", ("modification_review", "verify_summary")),
            (dict(labels=["mtw:type:testcase", "mtw:verify:stage-1"]), "verify_summary", ("project-patch.json",)),
            (dict(mode="retrospective", project_worktree={"path": "repo"}), "modification_review",
             ("project-patch.json", "verify_summary", "先核原节点")),
        ):
            which = worker.model_packet({**ordinary, **inputs})["case_guidance"]
            self.assertIn(present, which)
            for text in absent:
                self.assertNotIn(text, which)
                self.assertNotIn(text, prompt)

    def test_retrospective_references_only_exact_matching_run_details(self):
        fields = dict(agent="worker", status="completed", created="created", started="started", finished="finished",
                      failure_class=None)
        runs = [dict(id="one", **fields), dict(id="two", **fields)]
        timeline = [dict(run="one", **fields), dict(fields, run="two", status="failed"), dict(run="old", **fields)]
        packet = dict(mode="retrospective", runs=runs, retrospective=dict(timeline=timeline, timeline_truncated=True))
        before = copy.deepcopy(packet)
        view = worker.model_packet(packet)
        self.assertEqual(packet, before)
        self.assertEqual(view["runs"], runs)
        compact = view["retrospective"]
        self.assertTrue(compact["timeline_truncated"])
        self.assertEqual(compact["timeline"], [dict(run="one"), *timeline[1:]])
        self.assertIn("timeline", view["case_guidance"])
        self.assertIn("runs", view["case_guidance"])
        packet["runs"].append(dict(runs[0]))
        self.assertEqual(worker.model_packet(packet)["retrospective"]["timeline"], timeline)

    def test_comment_order_handles_timezones_and_duplicate_records(self):
        rows = [dict(id="one", created_at="2026-12-30T16:00:00+08:00", content="evidence"),
                dict(id="two", created_at="2026-12-30T10:00:00Z", content="later")]
        recent = worker_context.recent_threads(lambda *args: [*rows, rows[0]], "i")
        self.assertEqual([r["id"] for r in recent["threads"]], ["one", "two"])
