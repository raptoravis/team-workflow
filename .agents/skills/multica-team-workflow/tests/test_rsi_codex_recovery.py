"""Recovery of delegated Codex runs with no progress before the first event."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_project_rsi as fixtures
from setup_workflow import scope_marker

rsi = fixtures.rsi
HANDSHAKE = "codex thread/resume failed: codex app-server handshake timeout: thread/resume did not respond after 1m0s"
INACTIVE = ("codex app-server no progress timeout after 1m0s: received turn start but no item, message, tool, "
            "turn/completed, or error event (codex_version=example)")


class CodexRecovery(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.ProjectRSI()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.m = f.issue["metadata"]
        f.items.append(dict(f.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=f.scope)))
        self.m["mtw_native_claim"] = json.dumps(dict(json.loads(self.m["mtw_native_claim"]), state="assigned"))
        f.run.update(failure_reason="codex_semantic_inactivity", error=INACTIVE, started_at=f.at(-43),
                     attribution=dict(source="delegation"), attempt=1)
        f.good.update(attribution=dict(source="delegation"))
        f.agent.update(id="qa", name="node", owner_id="member", status="working",
                       instructions="MTW_NATIVE_WORKER 1\n" + scope_marker(f.state, "node", "qa"))
        f.state["embedded"]["pools"]["qa"][0]["name"] = "node"
        self.runtime = dict(id="rt", workspace_id="ws", owner_id="member", provider="codex",
                            status="online", daemon_id="machine")
        self.member = dict(workspace_id="ws", user_id="member")
        self.messages = {"run": []}
        self.runs = [f.run]

    def api(self, *args):
        if args[:2] == ("issue", "runs") and args[2] == "i":
            return self.runs
        if args[:2] == ("issue", "run-messages"):
            result = self.messages[args[2]]
            if isinstance(result, Exception):
                raise result
            return result
        if args[:2] == ("runtime", "list"):
            return [self.runtime]
        if args[:3] == ("workspace", "member", "list"):
            return [self.member]
        if args[:3] == ("issue", "metadata", "delete"):
            self.assertEqual(args[3:], ("i", "--key", "mtw_rsi_pending"))
            self.f.writes.append(args)
            del self.m["mtw_rsi_pending"]
            return
        return self.f.api(*args)

    def scan(self, scheduled=True, authorize=lambda: None):
        f = self.f
        return rsi.scan(f.home, f.state, self.api, f.now, scheduled=scheduled, authorize=authorize)["actions"]

    def with_parent(self):
        f = self.f
        root = dict(f.run, id="first", created_at=f.at(-47), started_at=f.at(-46), completed_at=f.at(-45))
        self.runs.append(root)
        self.messages["first"] = []
        f.run.update(attempt=2, parent_task_id="first", failure_reason="timeout", error=HANDSHAKE,
                     attribution=dict(source="delegation", retry_of_task_id="first"))

    def test_silent_inactivity_requeues_once_after_another_delegation(self):
        self.assertEqual(self.scan(False)[0]["kind"], "reopen")
        self.assertFalse(self.f.writes)
        self.assertEqual(self.scan()[0]["kind"], "reopen")
        self.assertEqual(self.f.issue["status"], "todo")
        self.assertFalse(self.scan())
        self.assertEqual([a[1] for a in self.f.writes], ["status", "assign", "label"])

    def test_all_attempts_must_be_silent_bound_and_unambiguous(self):
        self.with_parent()
        root = self.runs[-1]
        for change in (dict(status="running"), dict(agent_id="another"), dict(runtime_id="other"),
                       dict(attempt=2), dict(result={"output": "started"}), dict(error="generic timeout"),
                       dict(attribution={"source": "direct_human"})):
            with self.subTest(change=change), patch.dict(root, change):
                self.assertFalse(self.scan())
        with patch.dict(root, issue_id="other"), self.assertRaisesRegex(ValueError, "跨项目运行记录"):
            self.scan()
        for run in ("first", "run"):
            for value in ([dict(type="tool_use")], [dict(type="text")], None, {}, RuntimeError("unavailable")):
                with self.subTest(run=run, value=value), patch.dict(self.messages, {run: value}):
                    self.assertFalse(self.scan())
        self.runs.pop()
        self.assertFalse(self.scan())
        self.runs.append(root)
        self.assertFalse(self.f.writes)
        self.assertEqual(self.scan()[0]["kind"], "reopen")

    def test_wrong_node_stale_success_or_handoff_stays_guarded(self):
        f = self.f
        for target, change in (
                (self.member, dict(user_id="different")), (self.runtime, dict(owner_id="other")),
                (self.runtime, dict(status="offline")), (self.runtime, dict(provider="other")),
                (f.agent, dict(instructions="MTW_NATIVE_WORKER 1")), (f.agent, dict(archived_at=f.at(-10))),
                (f.good, dict(attribution=dict(source="direct_human"))), (f.good, dict(started_at=f.at(-50))),
                (f.good, dict(runtime_id="other")), (f.run, dict(failure_reason="timeout", error="job timeout")),
                (self.m, dict(mtw_submit_comment=f.ticket + ":retry")), (self.m, dict(mtw_result=f.ticket + ":done")),
                (self.m, dict(mtw_issue_workspace="{}")), (self.m, dict(mtw_delivery="in progress")),
                (self.m, dict(mtw_human_action="decision")), (self.m, dict(mtw_native_handoff="pending"))):
            with self.subTest(change=change), patch.dict(target, change):
                self.assertFalse(self.scan())
        self.assertFalse(f.writes)

    def test_recheck_before_writing_preserves_new_activity(self):
        def race():
            self.messages["run"] = [dict(type="tool_result")]
        with self.assertRaisesRegex(ValueError, "解阻前工单已变化"):
            self.scan(authorize=race)
        self.assertFalse(self.f.writes)

    def test_review_preserves_exact_candidate_and_workspace(self):
        f = self.f
        f.state["review"] = ["qa"]
        origin = f.state["embedded"]
        origin.update(qa_origin_agent_ids=[], issue_origin_agent_ids=[])
        origin["pools"]["review"] = origin["pools"].pop("qa")
        f.agent["instructions"] = "MTW_NATIVE_WORKER 1\n" + scope_marker(f.state, "node", "review")
        stage = "mtw:review:pending"
        ticket = "1.nonce.review.qa"
        candidate = ":".join(["1.nonce.dev.dev", "b"*40, "b"*40, "-", "-", "a"*40])
        workspace = json.dumps(dict(issue="i", scope=f.scope, state="ready", daemon_id="machine"))
        f.issue.update(status="in_review", assignee_id=None, assignee_type=None, labels=[dict(name=stage)])
        self.m.pop("mtw_pending_human_notice")
        self.m.update(mtw_ticket=ticket, mtw_consumed=ticket, mtw_issue_workspace=workspace,
                      mtw_candidate=candidate, mtw_native_claim=json.dumps(dict(
                          ticket=ticket, agent="qa", role="review", stage=stage, input=candidate,
                          run_id="run", state="assigned")), mtw_rsi_pending=json.dumps(dict(
                              id="f"*32, run="run", owner="qa", issue="i", scope=f.scope, ticket=ticket,
                              reason="infrastructure_retry_exhausted:run", consume=True)))
        f.run.update(failure_reason="timeout", error=HANDSHAKE.replace("resume", "start"))
        with patch.object(rsi.general_control, "work_item_source_valid", return_value=True):
            for change in (dict(mtw_candidate=candidate[:-1]+"c"), dict(mtw_pr="1"), dict(mtw_reviewed="yes"),
                           dict(mtw_issue_workspace=workspace.replace("machine", "other"))):
                with patch.dict(self.m, change):
                    self.assertFalse(self.scan())
            self.assertEqual(self.scan()[0]["kind"], "reopen")
        self.assertEqual([a[1] for a in f.writes], ["metadata"])
        self.assertEqual(f.issue["status"], "in_review")
        self.assertEqual(self.m["mtw_issue_workspace"], workspace)
        self.assertEqual(self.m["mtw_candidate"], candidate)
