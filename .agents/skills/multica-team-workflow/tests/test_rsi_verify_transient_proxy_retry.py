"""Regression tests for Verify transient isolated-stack proxy 5xx / flake retry guidance."""

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS = TESTS_DIR.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import instructions  # noqa: E402
import native_verify as nv  # noqa: E402


class VerifyTransientProxyRetryTests(unittest.TestCase):
    def test_verify_instructions_distinguish_proxy_flake_and_prefer_bounded_retry(self):
        role = instructions.template("multica-verifybot-gatekeeper")
        full = instructions.worker_template("multica-verifybot-gatekeeper", "verify")

        self.assertLess(len(role), 4500)
        self.assertIn("隔离栈脱敏前后端日志", role)
        self.assertIn("keep-alive", role)
        self.assertNotIn("DOKI_RUN_ALL_NEXT_DEV=1", role)
        self.assertIn("【Verify Skill 漂移】", role)
        self.assertIn("禁止弱化门禁或放过可复现/含后端异常的失败", role)
        self.assertIn("勿首轮直报 human", role)
        self.assertIn("--outcome retry", role)
        # Ensure full worker_template preserves the exact verify guidance.
        self.assertIn("勿首轮直报 human", full)

    def test_testbot_verify_skill_maintain_checks_next_dev_proxy_keepalive(self):
        testbot = instructions.template("multica-testbot-suite")
        self.assertIn("MTW_VERIFY_SKILL_MAINTAIN", testbot)
        self.assertNotIn("DOKI_RUN_ALL_NEXT_DEV=1", testbot)
        self.assertIn("keep-alive", testbot)

    def test_stage1_report_failure_retry_requires_ready_preflight_and_writes_no_tested(self):
        ticket = "1798602570.18abf8b7d9f243f78e9c3d53d7c46802.verify.agent-v"
        reviewed = "1798602387.review.agent-r:1798601519.dev.agent-d:" + "a" * 40 + ":" + "a" * 40 + ":-:-:" + "b" * 40
        base_issue = {
            "id": "issue-575",
            "identifier": "DOKI-575",
            "status": "in_review",
            "assignee_id": "agent-v",
            "labels": [
                {"name": "mtw:type:bug"},
                {"name": "mtw:source:issuebot"},
                {"name": "mtw:verify:stage-1"},
                {"name": "mtw:attempt:0"},
            ],
            "metadata": {
                "mtw_ticket": ticket,
                "mtw_reviewed": reviewed,
                "mtw_native_claim": json.dumps({
                    "ticket": ticket,
                    "agent": "agent-v",
                    "role": "verify",
                    "stage": "mtw:verify:stage-1",
                    "input": reviewed,
                }),
                "mtw_native_preflight": json.dumps({
                    "ticket": ticket,
                    "agent": "agent-v",
                    "status": "ready",
                }),
            },
        }
        writes = []

        def fake_cli(*args, stdin=None, json_output=True):
            if args[:2] == ("issue", "get"):
                return base_issue
            if args[:2] == ("issue", "metadata") and args[2] == "set":
                key = args[args.index("--key") + 1]
                val = args[args.index("--value") + 1]
                writes.append((key, val))
                base_issue["metadata"][key] = val
                return {}
            raise AssertionError(f"Unexpected CLI call: {args}")

        io = nv.VerifyIO(
            workspace_id="ws-1",
            cli_fn=fake_cli,
            now_fn=lambda: datetime(2026, 12, 30, 4, 15, tzinfo=timezone.utc),
        )
        verifier = nv.NativeVerifier(
            workspace="ws-1",
            project="proj-1",
            repository="github.com/raptoravis/dokiworlds",
            branch="dev",
            agent_id="agent-v",
            tech_lead="lead-1",
            issue_id="issue-575",
            io=io,
        )
        verifier._load_context = lambda: {
            "stage": "mtw:verify:stage-1",
            "ticket": ticket,
            "meta": base_issue["metadata"],
            "claim": json.loads(base_issue["metadata"]["mtw_native_claim"]),
            "reasons": [],
            "worktree": None,
        }
        verifier._current_assignment = lambda ctx, require_active=True: base_issue

        res = verifier.report_failure(ticket, "retry")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["outcome"], "retry")
        self.assertEqual(writes, [("mtw_result", f"{ticket}:retry")])
        self.assertNotIn("mtw_tested", base_issue["metadata"])

        # Without ready preflight, retry must be rejected.
        base_issue["metadata"]["mtw_result"] = ""
        base_issue["metadata"]["mtw_native_preflight"] = json.dumps({
            "ticket": ticket,
            "agent": "agent-v",
            "status": "blocked",
            "reasons": ["worktree_missing"],
        })
        rejected = verifier.report_failure(ticket, "retry")
        self.assertFalse(rejected["ok"])
        self.assertIn("missing_ready_preflight", rejected["reasons"])


if __name__ == "__main__":
    unittest.main()
