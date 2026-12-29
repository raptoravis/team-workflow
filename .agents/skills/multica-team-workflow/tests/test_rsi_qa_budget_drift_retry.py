"""Regression tests for QA screenshot-budget exhaustion with mid-run SHA drift."""

import env_isolation  # noqa: F401

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import dispatch_runtime
import instructions
import native_contract
import native_dispatch
import worker_context


class QaBudgetDriftRetryTest(unittest.TestCase):
    def test_qa_worker_instructions_route_mid_run_drift_budget_exhaustion_to_retry(self):
        text = instructions.worker_template("multica-qabot-runner", "qa")
        # Preserve existing budget and human-escalation contract markers.
        self.assertIn("qa_budget_exhausted", text)
        self.assertIn("mtw_result=TICKET:human", text)
        self.assertIn("8 张截图读取", text)
        # Require screenshot reservation, bounded retry on mid-run SHA drift, and focused carry-over.
        self.assertIn("至少 2 张截图读取预算", text)
        self.assertIn("--outcome retry（mtw_result=TICKET:retry）", text)
        self.assertIn("禁止仅为了签新票而报 human", text)
        self.assertIn("超重试上限仍自动转人工", text)
        self.assertIn("直奔疑似异常在最新部署 SHA 复证", text)

    def test_qa_retry_outcome_and_bounded_infrastructure_budget_remain_supported(self):
        self.assertIn("retry", dispatch_runtime._QA_OUTCOMES)
        self.assertIn("8 张截图读取", native_contract.budget_line("standard"))
        self.assertGreaterEqual(native_contract.POLICY["infrastructure_retry_budget"], 2)

    def test_qa_retry_submit_writes_result_without_closing_issue(self):
        iid = "issue-qa-468"
        agent = "agent-qa-1"
        ticket = "1798526580.abc.qa.agent-qa-1"
        run_id = "run-qa-1"
        issue = {
            "id": iid,
            "workspace_id": "ws-1",
            "project_id": "proj-1",
            "status": "in_progress",
            "assignee_id": agent,
            "labels": [{"name": "mtw:type:explore"}],
            "metadata": {
                "mtw_native_scope": "scope-1",
                "mtw_ticket": ticket,
                "mtw_native_claim": json.dumps(
                    {"agent": agent, "role": "qa", "ticket": ticket, "run_id": run_id, "state": "assigned"}
                ),
            },
        }
        comments = []

        def fake_cli(*args, stdin=None):
            if args[:2] == ("issue", "get"):
                return json.loads(json.dumps(issue))
            if args[:2] == ("issue", "runs"):
                return [{"id": run_id, "agent_id": agent, "status": "running"}]
            if args[:3] == ("issue", "comment", "add"):
                comments.append(stdin)
                return {"id": "comment-1"}
            if args[:3] == ("issue", "metadata", "set"):
                key = args[args.index("--key") + 1]
                val = args[args.index("--value") + 1]
                issue["metadata"][key] = val
                return {"ok": True}
            raise AssertionError(f"Unexpected CLI call: {args}")

        with tempfile.TemporaryDirectory() as tmp:
            comment_path = Path(tmp) / "qa-retry.md"
            comment_path.write_text("qa_budget_exhausted mid-run SHA drift; re-verify Richard Vance at 390x844", encoding="utf-8")
            out = dispatch_runtime.worker_submit(
                fake_cli, iid, ticket, "qa", agent, "retry",
                comment_file=str(comment_path), now=datetime(2026, 12, 29, 7, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(out["outcome"], "retry")
        self.assertTrue(out["comment_posted"])
        self.assertEqual(issue["metadata"]["mtw_result"], f"{ticket}:retry")
        self.assertEqual(issue["status"], "in_progress")
        self.assertEqual(len(comments), 1)

    def test_qa_retry_dispatcher_requeues_until_budget_then_escalates_human(self):
        ticket = "1798526580.abc.qa.agent-qa-1"
        claim = {"agent": "agent-qa-1", "role": "qa", "ticket": ticket, "run_id": "run-1", "state": "assigned"}
        run = {"id": "run-1", "status": "completed", "completed_at": "2026-12-29T06:51:55Z"}
        self.assertEqual(native_dispatch.terminal_result(ticket, f"{ticket}:retry", run), "retry")

        def make_dispatcher():
            d = native_dispatch.NativeDispatcher.__new__(native_dispatch.NativeDispatcher)
            d.io = MagicMock()
            d.io.now.return_value = datetime(2026, 12, 29, 6, 52, 0, tzinfo=timezone.utc)
            d.runtime_home = None
            d.report = {"waiting": 0, "actions": []}
            d._has_inflight_merge_request = MagicMock(return_value=False)
            d._release_merge_slot_if_held = MagicMock()
            d._set_cooldown = MagicMock()
            d._set_meta = MagicMock()
            d._escalate_human = MagicMock()
            d._complete_handoff = MagicMock()
            d._released_retry = MagicMock()
            return d

        # First retry: requeued to unassigned todo, NOT escalated to human.
        d1 = make_dispatcher()
        item1 = {
            "id": "issue-qa-468",
            "metadata": {"mtw_ticket": ticket, "mtw_result": f"{ticket}:retry", "mtw_native_retries": "0"},
        }
        d1._handle_terminal_without_result(item1, claim, run)
        d1._complete_handoff.assert_called_once()
        kwargs = d1._complete_handoff.call_args.kwargs
        self.assertEqual(kwargs["next_status"], "todo")
        self.assertTrue(kwargs["unassign"])
        self.assertEqual(kwargs["extra_meta"]["mtw_native_retries"], "1")
        d1._escalate_human.assert_not_called()

        # At infrastructure_retry_budget: automatically escalates to human.
        d2 = make_dispatcher()
        budget = native_contract.POLICY["infrastructure_retry_budget"]
        run_last = {"id": "run-3", "status": "completed", "completed_at": "2026-12-29T07:51:55Z"}
        item_last = {
            "id": "issue-qa-468",
            "metadata": {
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:retry",
                "mtw_native_retries": str(budget - 1),
                "mtw_native_retry_run": "run-2",
            },
        }
        d2._handle_terminal_without_result(item_last, claim, run_last)
        d2._escalate_human.assert_called_once()
        self.assertEqual(d2._escalate_human.call_args.args[1], f"infrastructure_retry_exhausted:{run_last['id']}")
        self.assertTrue(d2._escalate_human.call_args.kwargs["consume"])
        d2._complete_handoff.assert_not_called()

    def test_qa_retry_worker_context_carries_over_prior_focus_comment(self):
        iid = "issue-qa-468"
        agent = "agent-qa-1"
        ticket2 = "1798527000.def.qa.agent-qa-1"
        run2 = "run-qa-2"
        issue = {
            "id": iid,
            "identifier": "DOKI-468",
            "title": "mtw:[explore] v3-mobile-portrait-free-roam / hud-layout",
            "status": "in_progress",
            "priority": "high",
            "workspace_id": "ws-1",
            "project_id": "proj-1",
            "assignee_id": agent,
            "description": "MTW_QA_SESSION scope nonce\nfocus",
            "labels": [{"name": "mtw:type:explore"}],
            "metadata": {
                "mtw_native_scope": "scope-1",
                "mtw_ticket": ticket2,
                "mtw_native_claim": json.dumps(
                    {"agent": agent, "role": "qa", "ticket": ticket2, "run_id": run2, "state": "assigned"}
                ),
                "mtw_result": "1798526580.abc.qa.agent-qa-1:retry",
                "mtw_native_retries": "1",
            },
        }

        def fake_cli(*args, stdin=None):
            if args[:2] == ("issue", "get"):
                return issue
            if args[:2] == ("issue", "runs"):
                return [{"id": run2, "agent_id": agent, "status": "running"}]
            if args[:3] == ("issue", "comment", "list"):
                return [{
                    "id": "c-prev",
                    "created_at": "2026-12-29T06:51:39Z",
                    "content": "qa_budget_exhausted; prior SHA 61e855c -> 2394c13; re-verify Richard Vance 390x844",
                }]
            raise AssertionError(f"Unexpected CLI call: {args}")

        args = argparse.Namespace(
            workspace="ws-1", project="proj-1", scope="scope-1", role="qa", agent=agent, issue=iid,
        )
        ctx = worker_context.context(fake_cli, args)
        self.assertEqual(ctx["metadata"]["mtw_native_retries"], "1")
        self.assertEqual(len(ctx["threads"]), 1)
        self.assertIn("Richard Vance 390x844", ctx["threads"][0]["preview"])


if __name__ == "__main__":
    unittest.main()
