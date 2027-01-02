"""Regression tests for stage-1 Verify Vitest timeout isolation and retry-before-human flow."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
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
import test_native_verify as tnv
from setup_workflow import ROLES


class _CommentRecordingVerifyIO(tnv.FakeVerifyIO):
    def __init__(self, worktree):
        super().__init__(worktree)
        self.comments = []

    def cli(self, *args, stdin=None, json_output=True):
        if args[:3] == ("issue", "comment", "add"):
            self.comments.append((args[3], stdin))
            return {"id": f"c-{len(self.comments)}"}
        return super().cli(*args, stdin=stdin, json_output=json_output)


class VerifyVitestIsolationContractTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.enterContext(patch("verification_receipt.Path.home", return_value=Path(root.name).resolve()))

    def test_verify_instructions_specify_vitest_isolation_and_retry_without_loosening_timeouts(self):
        role = instructions.template("multica-verifybot-gatekeeper")
        worker = instructions.worker_template("multica-" + ROLES["verify"], "verify")
        self.assertTrue(worker.startswith(role))
        self.assertLess(len(role), 4500)
        self.assertIn("acceptance_retry", worker)
        self.assertIn("补测勿与构建、安装或标准门禁重叠", role)
        self.assertNotIn("多文件合跑若遇超时", worker)

    def check_isolation_guidance(self, guidance):
        for snippet in (
            "补测避开 run-checks 和依赖安装、构建",
            "多文件合跑若遇超时或结果波动，保留原超时阈值（禁放宽超时或削弱断言）",
            "改为逐文件隔离复跑并定向复跑超时用例（候选与 BASE 同口径）",
            "隔离后稳定通过或与 BASE 同特征失败则按规 finalize（既有稳定失败走 --baseline-report）",
            "若仅因共享宿主机短暂高负载在隔离后仍双向超时波动且无断言失败或候选独有失败，优先报 retry 待低负载自动复测，勿直接报 human",
        ):
            self.assertIn(snippet, guidance)

    def test_stage1_verify_accepts_retry_failure_report_after_ready_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            work = base / "work"
            work.mkdir(exist_ok=True)
            io = _CommentRecordingVerifyIO(work)
            ticket = f"601.n1.verify.{tnv.VER_ID}"
            claim, meta = tnv.NativeVerifyTests._seed_issue(self, io, stage="mtw:verify:stage-1", ticket=ticket)
            io.runs[tnv.ISSUE_ID].append({"id": "run-verify-active", "agent_id": tnv.VER_ID, "status": "running"})
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-verify-active"))
            verifier = tnv.NativeVerifyTests._make_verifier(self, io)

            pf = verifier.preflight(auto_report=True)
            self.assertEqual(pf["outcome"], "ready")
            self.check_isolation_guidance(pf["acceptance_retry"])

            comment = base / "retry-comment.md"
            comment.write_text("共享宿主机短暂高负载导致双向 Vitest 超时波动，请求低负载自动重试。", encoding="utf-8")
            res = verifier.report_failure(ticket, "retry", comment_file=str(comment))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["outcome"], "retry")
            self.assertTrue(res["comment_posted"])
            self.assertEqual(len(io.comments), 1)
            self.assertEqual(io.comments[0][0], tnv.ISSUE_ID)
            self.assertIn("Vitest", io.comments[0][1])
            self.assertEqual(io.issues[tnv.ISSUE_ID]["metadata"]["mtw_result"], f"{ticket}:retry")

    def test_dispatcher_routes_stage1_verify_retry_without_human_escalation(self):
        d = nd.NativeDispatcher.__new__(nd.NativeDispatcher)
        d.config = {}
        d.runtime_home = None
        d.report = {"unconsumed_handoffs": 0}
        d._verification_blocker = lambda item: None
        calls = []
        d._handle_terminal_without_result = lambda item, claim, run: calls.append(("retry", claim["ticket"]))
        d._escalate_human = lambda *args, **kwargs: calls.append(("human", args))

        ticket = f"602.n2.verify.{tnv.VER_ID}"
        claim = {
            "agent": tnv.VER_ID,
            "role": "verify",
            "stage": "mtw:verify:stage-1",
            "state": "assigned",
            "ticket": ticket,
            "run_id": "run-v1",
        }
        item = {
            "id": tnv.ISSUE_ID,
            "status": "in_review",
            "assignee_id": tnv.VER_ID,
            "labels": [{"name": "mtw:type:bug"}, {"name": "mtw:attempt:1"}, {"name": "mtw:verify:stage-1"}],
            "metadata": {
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:retry",
                "mtw_native_claim": json.dumps(claim),
            },
        }
        run = {"id": "run-v1", "status": "completed"}

        d._process_dev_handoff(item, claim, run)
        self.assertEqual(calls, [("retry", ticket)])


if __name__ == "__main__":
    unittest.main()
