"""Manual chat ownership is frozen before admission; workflow intake stays shared."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import issue_intake
import intake_handoff
from native_contract import CREATOR_ROUTE_LABEL, MANUAL_INTAKE_KEY, issue_labels
from test_unified_intake import FakeCLI


class ManualIntakeTests(unittest.TestCase):
    def setUp(self):
        self.cli = FakeCLI()
        self.env = dict(MULTICA_AGENT_ID="issue-1", MULTICA_TASK_ID="chat-1", MULTICA_WORKSPACE_ID="ws-1")
        self.enterContext(patch.dict(os.environ, self.env))
        self.reserve = self.enterContext(patch.object(issue_intake, "reserve_intake"))
        self.reserve.return_value.__enter__.return_value = "nonce"
        self.reserve.return_value.__exit__.return_value = False
        self.run = dict(id="chat-1", workspace_id="ws-1", agent_id="issue-1", status="running", kind="chat",
                        chat_session_id="session-1", attribution=dict(source="direct_human", precise=True,
                        originator=dict(id="alice"), initiator=dict(id="alice")))
        self.cli.runs["chat"] = [self.run]
        self.calls = []

    def api(self, *args, **kwargs):
        self.calls.append(args)
        return self.cli(*args, **kwargs)

    def create(self, **kwargs):
        return issue_intake.create_manual(self.api, "ws-1", "proj-1", self.cli.scope,
                                         "mtw:[feature] 保存", "验收条件", **kwargs)

    def test_manual_intake_applies_labels_and_scope_without_manual_writes(self):
        from intake_handoff import KIND_TO_LABEL
        for kind, label in KIND_TO_LABEL.items():
            with self.subTest(kind=kind):
                item = issue_intake.create_manual(self.api, "ws-1", "proj-1", self.cli.scope,
                                                  f"mtw:[{kind}] Example", "验收条件")
                self.assertIn("mtw:source:issuebot", issue_labels(item))
                self.assertIn("mtw:attempt:0", issue_labels(item))
                self.assertIn(label, issue_labels(item))
                self.assertFalse(item.get("assignee_id"))
                self.assertEqual(item["metadata"]["mtw_native_scope"], self.cli.scope)

    def test_chat_feishu_private_and_group_requests_freeze_the_actual_sender(self):
        for source, owner in ((None, "alice"), (dict(chat_type="p2p", sender_open_id="ou_bob"), "bob"),
                              (dict(chat_type="group", sender_open_id="ou_carol"), "carol")):
            with self.subTest(source=source):
                self.run["chat_feishu_source"] = source
                self.run["attribution"].update(originator=dict(id=owner), initiator=dict(id=owner))
                row = self.create()
                origin = json.loads(row["metadata"][MANUAL_INTAKE_KEY])
                self.assertEqual(origin["owner"], owner)
                self.assertEqual(origin["run"], "chat-1")
                self.assertIn(CREATOR_ROUTE_LABEL, issue_labels(row))
                self.assertEqual(row["priority"], "high")
                # Each source admission occurs only after routing metadata and label exist.
                source_call = next(i for i, c in enumerate(self.calls)
                                   if c[:3] == ("issue", "label", "add") and c[3] == row["id"]
                                   and c[4] == self.cli.labels["mtw:source:issuebot"])
                routing = [i for i, c in enumerate(self.calls) if c[:3] == ("issue", "metadata", "set")
                           and c[3] == row["id"] and MANUAL_INTAKE_KEY in c]
                label = [i for i, c in enumerate(self.calls) if c[:3] == ("issue", "label", "add")
                         and c[3] == row["id"] and c[4] == self.cli.labels[CREATOR_ROUTE_LABEL]]
                self.assertLess(routing[0], source_call)
                self.assertLess(label[0], source_call)

    def test_missing_ambiguous_untrusted_and_non_chat_identity_do_not_create(self):
        original = copy.deepcopy(self.run)
        bad = [dict(kind="autopilot"), dict(issue_id="issue"), dict(autopilot_run_id="auto"),
               dict(status="completed"), dict(workspace_id="other"), dict(chat_session_id=None),
               dict(attribution={}), dict(attribution=dict(source="owner_fallback", precise=False,
                    originator=dict(id="admin"), initiator=dict(id="admin"))),
               dict(attribution=dict(source="direct_human", precise=True,
                    originator=dict(id="alice"), initiator=dict(id="bob")))]
        for changes in bad:
            with self.subTest(changes=changes):
                self.run.clear()
                self.run.update(dict(original, **changes))
                with self.assertRaises(ValueError):
                    self.create()
                self.assertEqual(self.cli._seq, 0)
        self.run.clear()
        self.run.update(original)
        self.cli.runs["chat"].append(copy.deepcopy(self.run))
        with self.assertRaises(ValueError):
            self.create()
        self.cli.runs["chat"].pop()
        with patch.dict(os.environ, MULTICA_TASK_ID=""):
            with self.assertRaises(ValueError):
                self.create()
        self.assertEqual(self.cli._seq, 0)

    def test_automatic_issuebot_submission_remains_shared_even_in_chat_environment(self):
        row = intake_handoff.submit_as_issuebot(self.api, project="proj-1", scope=self.cli.scope,
                kind="bug", title="保存失败", body="复现步骤", agent="issue-1")
        fresh = self.cli.issues[row["id"]]
        self.assertNotIn(CREATOR_ROUTE_LABEL, issue_labels(fresh))
        self.assertNotIn(MANUAL_INTAKE_KEY, fresh["metadata"])

    def test_lost_create_response_and_resume_do_not_create_again(self):
        def lost(*args, **kwargs):
            row = self.api(*args, **kwargs)
            if args[:2] == ("issue", "create"):
                raise subprocess.TimeoutExpired("multica", 60)
            return row
        row = issue_intake.create_manual(lost, "ws-1", "proj-1", self.cli.scope,
                                         "mtw:[feature] 保存", "验收条件")
        self.assertEqual(self.cli._seq, 1)
        self.assertEqual(self.create(resume_issue=row["id"])["id"], row["id"])
        self.assertEqual(self.cli._seq, 1)
        self.run["attribution"].update(originator=dict(id="bob"), initiator=dict(id="bob"))
        with self.assertRaises(ValueError):
            self.create(resume_issue=row["id"])
        self.assertEqual(json.loads(self.cli.issues[row["id"]]["metadata"][MANUAL_INTAKE_KEY])["owner"], "alice")

    def test_routing_write_failure_cannot_expose_source_and_resumes_same_issue(self):
        def interrupted(*args, **kwargs):
            if args[:3] == ("issue", "label", "add") and args[4] == self.cli.labels[CREATOR_ROUTE_LABEL]:
                raise subprocess.TimeoutExpired("multica", 60)
            return self.api(*args, **kwargs)
        with self.assertRaisesRegex(RuntimeError, "--resume-issue created-1"):
            issue_intake.create_manual(interrupted, "ws-1", "proj-1", self.cli.scope,
                                       "mtw:[feature] 保存", "验收条件")
        row = self.cli.issues["created-1"]
        self.assertNotIn("mtw:source:issuebot", issue_labels(row))
        self.assertEqual(self.create(resume_issue=row["id"])["id"], row["id"])
        self.assertEqual(self.cli._seq, 1)
        self.assertIn("mtw:source:issuebot", issue_labels(row))
        for changes in (dict(status="done"), dict(assignee_id="worker"), dict(project_id="other")):
            with patch.dict(row, changes), self.assertRaises(ValueError):
                self.create(resume_issue=row["id"])

    def test_manual_optimization_qualifies_legacy_hint_before_adding_owner_stamp(self):
        row = issue_intake.create_manual(self.api, "ws-1", "proj-1", self.cli.scope,
                                        "mtw:[opt] 查询", "验收结果一致\nmake this 100x faster")
        self.assertIn("仅为优化方向，不作为硬性验收指标", row["description"])
        self.assertIn("MTW_MANUAL ", row["description"])

    def test_cli_defaults_to_manual_publication_and_preserves_priority(self):
        out = io.StringIO()
        with patch.object(issue_intake.multica_api, "cli", side_effect=self.api), \
                patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO("验收条件".encode()))), \
                contextlib.redirect_stdout(out):
            issue_intake.main(["--workspace-id", "ws-1", "--project", "proj-1", "--scope", self.cli.scope,
                               "--title", "mtw:[feature] 保存", "--priority", "urgent", "--description-stdin"])
        row = json.loads(out.getvalue())
        self.assertEqual(row["priority"], "urgent")
        self.assertIn(CREATOR_ROUTE_LABEL, issue_labels(row))

    def test_cli_restores_caller_workspace_and_profile_on_success_and_error(self):
        api = issue_intake.multica_api
        self.addCleanup(api.workspace_id.reset, api.workspace_id.set("outer-workspace"))
        self.addCleanup(api.profile.reset, api.profile.set("outer-profile"))
        args = ["--workspace-id", "ws-1", "--profile", "work", "--project", "proj-1",
                "--scope", self.cli.scope, "--title", "mtw:[feature] 保存", "--description-stdin"]

        for fail in (False, True):
            with self.subTest(fail=fail):
                def create(*args, **kwargs):
                    self.assertEqual(api.workspace_id.get(), "ws-1")
                    self.assertEqual(api.profile.get(), "work")
                    if fail:
                        raise RuntimeError("intake failed")
                    return {"id": "issue-1"}

                with patch.object(issue_intake, "create_manual", side_effect=create), \
                        patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"description"))), \
                        contextlib.redirect_stdout(io.StringIO()):
                    if fail:
                        with self.assertRaisesRegex(RuntimeError, "intake failed"):
                            issue_intake.main(args)
                    else:
                        issue_intake.main(args)
                self.assertEqual(api.workspace_id.get(), "outer-workspace")
                self.assertEqual(api.profile.get(), "outer-profile")


if __name__ == "__main__":
    unittest.main()
