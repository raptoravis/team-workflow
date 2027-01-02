"""Regression tests for transient host-contention flake retry handling in Verify."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import instructions
import native_dispatch as nd
from native_contract import POLICY
import test_native_dispatch as tnd
import test_native_verify as tnv


class VerifyTransientFlakeRetryTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.enterContext(patch("verification_receipt.Path.home", return_value=Path(root.name).resolve()))

    def _stage1_verifier(self, tmp, ticket):
        base = Path(tmp).resolve()
        work = base / "work"
        work.mkdir(exist_ok=True)
        io = tnv.FakeVerifyIO(work)
        posted_comments = []
        orig_cli = io.cli

        def cli_with_comments(*args, stdin=None, json_output=True):
            if args[:3] == ("issue", "comment", "add"):
                posted_comments.append((args[3], stdin))
                return {"id": f"cmt-{len(posted_comments)}"}
            return orig_cli(*args, stdin=stdin, json_output=json_output)

        io.cli = cli_with_comments
        claim, meta = tnv.NativeVerifyTests._seed_issue(self, io, stage="mtw:verify:stage-1", ticket=ticket)
        io.runs[tnv.ISSUE_ID].append({"id": "run-verify-active", "agent_id": tnv.VER_ID, "status": "running"})
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-verify-active"))
        verifier = tnv.NativeVerifyTests._make_verifier(self, io)
        return io, verifier, base, posted_comments

    def test_verify_instructions_route_transient_contention_flakes_to_retry_within_budget(self):
        role = instructions.template("multica-verifybot-gatekeeper")
        worker = instructions.worker_template("multica-verifybot-gatekeeper", "verify")
        self.assertTrue(worker.startswith(role))
        self.assertLess(len(role), 4500)
        self.assertIn("acceptance_retry", worker)
        with tempfile.TemporaryDirectory() as tmp:
            _, verifier, _, _ = self._stage1_verifier(tmp, f"558.n1.verify.{tnv.VER_ID}")
            ready = verifier.preflight(auto_report=True)
        self.assertEqual(ready["outcome"], "ready")
        for expected in (
            "补测避开 run-checks 和依赖安装",
            "瞬时定时/并发峰值/超时波动",
            "单跑原用例通过或跨轮失败项漂移，无确定性失败及候选独有失败",
            "保持原阈值不删改或跳过门禁",
            "换新 --evidence-dir 干净重跑一次",
            "留证报 --outcome retry 交调度冷却自动复验，勿直接报 human",
            "候选回归报 reject/regression",
            "确定性环境故障查证后报 human --human-action environment",
            "重试次数由调度器核验",
        ):
            self.assertIn(expected, ready["acceptance_retry"])
            self.assertNotIn(expected, worker)
        self.assertIn("每个已验目标树", ready["baseline_report_format"])
        self.assertNotIn("缺证据、波动或无法判断报 human", worker)

    def test_stage1_report_failure_retry_posts_evidence_and_requires_ready_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            ticket = f"558.n1.verify.{tnv.VER_ID}"
            io, verifier, base, posted_comments = self._stage1_verifier(tmp, ticket)
            comment_text = "两次 run-checks 均在无关并发峰值用例上波动，单跑通过，申请冷却后自动复验。"
            comment = base / "retry-evidence.md"
            comment.write_text(comment_text, encoding="utf-8")

            # Without ready preflight, retry must be rejected.
            blocked = verifier.report_failure(ticket, "retry", comment_file=str(comment))
            self.assertFalse(blocked["ok"])
            self.assertIn("missing_ready_preflight", blocked["reasons"])
            self.assertNotIn("mtw_result", io.issues[tnv.ISSUE_ID]["metadata"])
            self.assertEqual(posted_comments, [])

            # After ready preflight, retry records mtw_result=TICKET:retry without forging mtw_tested.
            pf = verifier.preflight(auto_report=True)
            self.assertEqual(pf["outcome"], "ready")
            res = verifier.report_failure(ticket, "retry", comment_file=str(comment))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["outcome"], "retry")
            self.assertTrue(res["comment_posted"])
            self.assertEqual(posted_comments, [(tnv.ISSUE_ID, comment_text)])
            meta = io.issues[tnv.ISSUE_ID]["metadata"]
            self.assertEqual(meta["mtw_result"], f"{ticket}:retry")
            self.assertFalse(str(meta.get("mtw_tested", "")).startswith(ticket + ":"))

    def test_dispatcher_stage1_verify_retry_cools_down_and_bounds_retries(self):
        config = tnd.make_config()
        io = tnd.FakeIO(config, now=datetime(2026, 12, 30, 3, 20, 0, tzinfo=timezone.utc))
        dispatcher = nd.NativeDispatcher(config, mode="dev", io=io)
        dispatcher._control_id = config["control_issue"]
        dispatcher._control_meta = {}
        dispatcher._ensure_labels = lambda: {l["name"]: l["id"] for l in io.labels}
        dispatcher._label_ids = dispatcher._ensure_labels()

        ticket = "1798599984.n1.verify.agent-verify"
        cand = f"100.n0.dev.agent-dev:{tnd.SHA_BASE}:{tnd.SHA_BASE}:-:-:{tnd.SHA_TREE}"
        review_chain = f"200.n0.review.agent-review:{cand}"
        claim = {
            "ticket": ticket,
            "agent": "agent-verify",
            "role": "verify",
            "stage": "mtw:verify:stage-1",
            "input": review_chain,
            "run_id": "run-v1",
            "since": 1798599984,
            "state": "assigned",
            "original_status": "in_review",
            "ci_mode": "configured",
            "delivery_mode": "precommit-v2",
            "workspace_mode": "issue-shared",
        }
        issue_id = "issue-558"
        io.issues[issue_id] = {
            "id": issue_id,
            "identifier": "DOKI-558",
            "title": "mtw:[bug] authoring_bots locales",
            "project_id": config["project"],
            "status": "in_review",
            "assignee_id": "agent-verify",
            "blocked_count": 0,
            "labels": [
                {"id": "lbl-mtw:type:bug", "name": "mtw:type:bug"},
                {"id": "lbl-mtw:source:issuebot", "name": "mtw:source:issuebot"},
                {"id": "lbl-mtw:attempt:0", "name": "mtw:attempt:0"},
                {"id": "lbl-mtw:verify:stage-1", "name": "mtw:verify:stage-1"},
            ],
            "metadata": {
                "mtw_native_scope": config["native_scope"],
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:retry",
                "mtw_candidate": cand,
                "mtw_reviewed": review_chain,
                "mtw_review_input": review_chain,
                "mtw_native_claim": json.dumps(claim),
            },
        }
        run = {"id": "run-v1", "agent_id": "agent-verify", "status": "completed", "completed_at": "2026-12-30T03:18:24Z"}

        # First retry: releases issue for re-dispatch and cools down the worker instead of escalating to human.
        dispatcher._handle_terminal_without_result(io.issues[issue_id], claim, run)
        updated = io.issues[issue_id]
        self.assertEqual(updated["status"], "in_review")
        self.assertIsNone(updated["assignee_id"])
        self.assertEqual(updated["metadata"]["mtw_native_retries"], "1")
        self.assertEqual(updated["metadata"]["mtw_native_retry_run"], "run-v1")
        self.assertNotIn("mtw:need-human", {l["name"] for l in updated["labels"]})
        self.assertIn("mtw:verify:stage-1", {l["name"] for l in updated["labels"]})
        self.assertTrue(
            any("mtw_cooldown.agent-verify" in str(call) for call in io.calls),
            "Expected worker cooldown to be recorded for agent-verify",
        )

        # Exhausted retry budget: escalates to human cleanly.
        budget = POLICY["infrastructure_retry_budget"]
        ticket2 = "1798600999.n2.verify.agent-verify"
        claim2 = dict(claim, ticket=ticket2, run_id="run-v3")
        updated["assignee_id"] = "agent-verify"
        updated["metadata"].update({
            "mtw_ticket": ticket2,
            "mtw_result": f"{ticket2}:retry",
            "mtw_native_claim": json.dumps(claim2),
            "mtw_native_retries": str(budget - 1),
            "mtw_native_retry_run": "run-v2",
        })
        run3 = {"id": "run-v3", "agent_id": "agent-verify", "status": "completed", "completed_at": "2026-12-30T03:25:00Z"}
        dispatcher._handle_terminal_without_result(updated, claim2, run3)
        final = io.issues[issue_id]
        self.assertEqual(final["metadata"]["mtw_native_retries"], str(budget))
        self.assertIn("mtw:need-human", {l["name"] for l in final["labels"]})


if __name__ == "__main__":
    unittest.main()
