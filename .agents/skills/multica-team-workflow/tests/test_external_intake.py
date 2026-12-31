"""Exercise Issuebot, Dispatch and Verify against the same external issue."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import external_intake as intake
import native_contract as contract
import native_dispatch
import native_verify
import queue_drain
import test_unified_intake as unified


class ExternalIntakeTest(unittest.TestCase):
    def setUp(self):
        self.d, self.cli, self.cfg = unified.UnifiedTwoStepDispatchAndVerifyTest()._make_dispatcher("dev")
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        # A letter prefix and all-decimal tail also match the issue-key pattern.
        self.iid = "a1234567-1111-4444-8888-012345678901"
        self.item = self.cli.add_issue(self.iid, title="本地 CLI 提交游戏", creator_type="agent", creator_id="external",
                                       assignee="issue-1", desc="以同一作品 ID 验证两版。")
        self.item.update(assignee_type="agent", identifier="DOKI-204")
        self.cli.agents["external"] = dict(id="external", owner_id="user-1")
        self.cli.agents["issue-1"]["owner_id"] = "admin"
        for agent in ("dev-1", "rev-1", "ver-1"):
            self.cli.agents[agent]["owner_id"] = "user-1"
        self.d._inspect_pools()
        self.run = dict(id="run-1", workspace_id=self.cli.workspace, issue_id=self.iid, runtime_id="rt-1",
                        agent_id="issue-1", status="running", kind="direct")
        self.cli.runs[self.iid] = [self.run]
        self.env = {"MULTICA_TASK_ID": "run-1", "MULTICA_AGENT_ID": "issue-1",
                    "MULTICA_WORKSPACE_ID": self.cfg["workspace"]}
        self.meta = self.cli.issues["ctrl-1"]["metadata"]
        self.comment_agent = "issue-1"
        self.verifier = native_verify.NativeVerifier(
            workspace=self.cli.workspace, project=self.cli.project, repository=self.cfg["repository"],
            branch=self.cfg["branch"], agent_id="ver-1", tech_lead="lead-1", issue_id=self.iid,
            io=native_verify.VerifyIO(workspace_id=self.cli.workspace, cli_fn=self.cli),
        )

    def api(self, *args, **kwargs):
        if args[:2] == ("issue", "create"):
            self.fail("External intake must never create another issue")
        if args[:2] == ("issue", "update") and "--priority" in args:
            self.item["priority"] = args[args.index("--priority")+1]
        result = self.cli(*args, **kwargs)
        if args[:3] == ("issue", "comment", "add"):
            result.update(issue_id=self.iid, author_id=self.comment_agent, author_type="agent",
                          source_task_id=self.run["id"], revision=1)
        return result

    def submit(self, api=None, kind="feature"):
        return intake.submit(api or self.api, self.cfg, self.env, issue_id=self.iid, kind=kind)

    def test_uuid_with_numeric_tail_skips_issue_key_lookup(self):
        def direct(*args, **kwargs):
            if args[:2] == ("issue", "get") and args[2] != self.cfg["control_issue"]:
                self.assertEqual(args[2], self.iid)
                self.assertNotIn("--fields", args)
            return self.api(*args, **kwargs)

        for value in (self.iid, self.iid.upper(), self.iid.replace("-", "")):
            with self.subTest(value=value):
                result = intake.submit(direct, self.cfg, self.env, issue_id=value, kind="feature")
                self.assertEqual(result["id"], self.iid)
        self.assertEqual(len(self.cli.comments[self.iid]), 1)

    def test_hex_issue_key_with_32_digits_still_requires_exact_lookup(self):
        # uuid.UUID accepts arbitrary hyphen placement, including this issue key.
        key = "ABCDEF0123456789ABCDEF012345-1234"
        self.item["identifier"] = key

        def resolve(*args, **kwargs):
            if args[:3] == ("issue", "get", key.lower()):
                return self.item
            return self.api(*args, **kwargs)

        result = intake.submit(resolve, self.cfg, self.env, issue_id=key.lower(), kind="feature")
        self.assertEqual(result["id"], self.iid)

    def test_identifier_requires_exact_key_even_when_cli_matches_by_number(self):
        def resolve(*args, **kwargs):
            if args[:2] == ("issue", "get") and args[2] in ("DOKI-204", "WRONG-204"):
                return self.item
            return self.api(*args, **kwargs)
        with self.assertRaises(ValueError):
            intake.submit(resolve, self.cfg, self.env, issue_id="WRONG-204", kind="feature")
        result = intake.submit(resolve, self.cfg, self.env, issue_id="DOKI-204", kind="feature")
        self.assertEqual(result["id"], self.iid)

    def test_issue_key_rejects_wrong_scope_or_invalid_resolved_uuid_before_writes(self):
        for change in (dict(workspace_id="other"), dict(project_id="other"), dict(id="not-a-uuid"), dict(id=None)):
            def resolve(*args):
                self.assertEqual(args[:3], ("issue", "get", "DOKI-204"))
                return dict(self.item, **change)

            with self.subTest(change=change), self.assertRaises(intake.IntakeRejected):
                intake.submit(resolve, self.cfg, self.env, issue_id="DOKI-204", kind="feature")

    def verify(self):
        return self.verifier._validate_source(self.item, contract.issue_labels(self.item))

    def test_original_issue_runs_through_dev_dispatch_and_verify_admission(self):
        initial = {k: self.item[k] for k in ("identifier", "id", "title", "description", "creator_id")}
        self.env.clear()
        first = self.submit()
        self.assertEqual(first["status"], "queued")
        self.assertEqual(first["id"], self.iid)
        self.assertEqual(self.item["priority"], "high")
        self.assertIn(contract.CREATOR_ROUTE_LABEL, contract.issue_labels(self.item))
        self.assertEqual(first, self.submit())
        self.assertEqual(len(self.cli.comments[self.iid]), 1)
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "issue-1")
        self.run["status"] = "completed"
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "dev-1")
        self.assertIn("mtw_ticket", self.item["metadata"])
        self.assertEqual(self.verify(), ("mtw:type:feature", None))
        self.assertEqual(len(self.cli.issues), 2)
        self.assertEqual({k: self.item[k] for k in initial}, initial)

    def test_member_and_existing_priority_and_description_missing_in_list(self):
        self.item.update(creator_type="member", creator_id="user-1", priority="urgent", status="backlog")
        self.submit(kind="bug")
        self.assertEqual(self.item["priority"], "urgent")
        self.assertIn(contract.CREATOR_ROUTE_LABEL, contract.issue_labels(self.item))
        self.assertTrue(self.d._is_dev_lane_issue(dict(self.item, description=None)))
        self.assertEqual(self.verify(), ("mtw:type:bug", None))

    def test_external_bot_uses_requester_even_when_bot_belongs_to_another_user(self):
        self.assertIn("requester_id", native_dispatch.ISSUE_LIST_FIELDS.split(","))
        self.item["requester_id"] = "user-1"
        self.cli.agents["external"]["owner_id"] = "admin"
        self.submit()
        self.run["status"] = "completed"
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "dev-1")

    def test_unavailable_requester_waits_until_explicitly_switched_to_shared(self):
        self.item["requester_id"] = "other-user"
        self.submit()
        self.run["status"] = "completed"
        self.d._run_dev_lane([self.item])
        self.assertIsNone(self.item["assignee_id"])
        self.assertNotIn("mtw_ticket", self.item["metadata"])
        self.api("issue", "label", "remove", self.iid, self.cli.labels[contract.CREATOR_ROUTE_LABEL])
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "dev-1")

    def test_existing_unlabelled_external_issue_is_not_retroactively_routed(self):
        self.submit()
        self.run["status"] = "completed"
        self.api("issue", "assign", self.iid, "--unassign")
        self.api("issue", "label", "remove", self.iid, self.cli.labels[contract.CREATOR_ROUTE_LABEL])
        self.item["requester_id"] = "other-user"
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "dev-1")
        self.assertNotIn(contract.CREATOR_ROUTE_LABEL, contract.issue_labels(self.item))

    def test_creator_routing_survives_external_intake_and_member_creator_is_used(self):
        self.item.update(creator_type="member", creator_id="user-1", requester_id="admin")
        self.item["labels"].append({"name": contract.CREATOR_ROUTE_LABEL})
        self.assertEqual(self.submit()["status"], "queued")
        self.assertIn(contract.CREATOR_ROUTE_LABEL, contract.issue_labels(self.item))
        self.run["status"] = "completed"
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "dev-1")
        self.assertEqual(self.item["creator_id"], "user-1")
        self.assertEqual(self.verify(), ("mtw:type:feature", None))

    def test_labels_and_metadata_cannot_replace_issuebot_comment(self):
        self.submit()
        c = self.cli.comments[self.iid][0]
        for change in (dict(author_id="wrong"), dict(author_type="member"), dict(source_task_id="other"),
                       dict(issue_id="other"), dict(revision=2), dict(content="已受理")):
            with self.subTest(change=change), patch.dict(c, change):
                self.assertFalse(self.d._is_dev_lane_issue(self.item))
                self.assertEqual(self.verify()[1], "invalid_external_intake")
        for change in (dict(description="edited"), dict(creator_id="other"), dict(title="changed"),
                       dict(labels=[{"name": intake.SOURCE}, {"name": "mtw:type:bug"}])):
            with self.subTest(change=change), patch.dict(self.item, change):
                self.assertFalse(self.d._is_dev_lane_issue(self.item))
                self.assertEqual(self.verify()[1], "invalid_external_intake")
        self.cli.comments[self.iid].clear()
        self.assertFalse(self.d._is_dev_lane_issue(self.item))
        self.assertEqual(self.verify()[1], "invalid_external_intake")

    def test_foreign_blocked_managed_and_ambiguous_assignments_do_not_write(self):
        for target, overrides in (
            (self.item, dict(workspace_id="other")), (self.item, dict(project_id="other")),
            (self.item, dict(assignee_id=None)), (self.item, dict(assignee_type="member")),
            (self.item, dict(creator_id="issue-1")), (self.item, dict(status="cancelled")),
            (self.item, dict(blocked_count=1)), (self.item, dict(duplicate_of="old")),
            (self.item, dict(labels=[{"name": "ai-fix"}])),
            (self.item, dict(labels=[{"name": contract.INTAKE_STAGE}])),
            (self.item, dict(metadata={"mtw_native_scope": self.cli.scope})),
            (self.run, dict(agent_id="wrong")), (self.run, dict(runtime_id="other")),
            (self.run, dict(status="queued")), (self.run, dict(issue_id="other")),
            (self.env, dict(MULTICA_TASK_ID="other")), (self.env, dict(MULTICA_AGENT_ID="other")),
            (self.env, dict(MULTICA_WORKSPACE_ID="other")), (self.cfg, dict(native_scope="stale")),
        ):
            with self.subTest(change=overrides), patch.dict(target, overrides), self.assertRaises(ValueError):
                self.submit()
        self.cli.runs[self.iid].append(dict(self.run, id="other"))
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(self.cli.comments[self.iid])
        self.assertFalse(self.item["metadata"])

    def test_wrong_comment_author_or_run_never_enrolls(self):
        self.comment_agent = "wrong"
        with self.assertRaises(ValueError):
            self.submit()
        self.assertFalse(self.item["labels"])
        self.assertFalse(self.item["metadata"])

    def test_draining_and_held_control_do_not_sign(self):
        for change in ({queue_drain.CLOSING_KEY: "now"}, {"mtw_native_activation": "paused"},
                       {"mtw_native_operator_hold": "1"}):
            with patch.dict(self.meta, change), self.assertRaises(ValueError):
                self.submit()
        self.assertFalse(self.cli.comments[self.iid])

    def test_drain_completes_only_external_handoffs_already_in_the_snapshot(self):
        self.submit()
        window = queue_drain.arm(self.cli.issues, self.cli.scope, "ctrl-1", self.d.io.now(), "UTC", None)
        self.assertEqual(window["issue_ids"], [self.iid])
        self.meta[contract.WORK_WINDOW_KEY] = contract.encode_work_window(window)
        self.d._verify_control()
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "issue-1")
        self.run["status"] = "completed"
        for blocked in (dict(window, issue_ids=[]), dict(window, state="paused")):
            self.meta[contract.WORK_WINDOW_KEY] = contract.encode_work_window(blocked)
            self.d._run_dev_lane([self.item])
            self.assertEqual(self.item["assignee_id"], "issue-1")
        self.meta[contract.WORK_WINDOW_KEY] = contract.encode_work_window(window)
        self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "dev-1")
        self.assertIn("mtw_ticket", self.item["metadata"])

    def test_interrupted_writes_recovered_only_after_run_and_if_still_assigned(self):
        def interrupted(*args, **kwargs):
            if args[:3] == ("issue", "label", "add"):
                raise RuntimeError("interrupted")
            return self.api(*args, **kwargs)
        with self.assertRaises(RuntimeError):
            self.submit(interrupted)
        self.run["status"] = "completed"
        with patch.dict(self.item, {"assignee_id": "elsewhere"}):
            self.d._run_dev_lane([self.item])
            self.assertEqual(self.item["assignee_id"], "elsewhere")
        self.assertFalse(self.item["labels"])
        self.d._run_dev_lane([self.item])
        self.assertIn(contract.CREATOR_ROUTE_LABEL, contract.issue_labels(self.item))
        self.assertEqual(self.item["assignee_id"], "dev-1")

    def test_routing_write_failure_cannot_release_to_the_shared_pool(self):
        def interrupted(*args, **kwargs):
            if args[:3] == ("issue", "label", "add") and args[4] == self.cli.labels[contract.CREATOR_ROUTE_LABEL]:
                raise RuntimeError("interrupted")
            return self.api(*args, **kwargs)

        with self.assertRaises(RuntimeError):
            self.submit(interrupted)
        self.assertNotIn(intake.SOURCE, contract.issue_labels(self.item))
        self.run["status"] = "completed"
        # Even with a source left by an old Issuebot, a lost routing write must block release.
        self.api("issue", "label", "add", self.iid, self.cli.labels[intake.SOURCE])
        with patch.object(self.d, "_add_label", return_value=None):
            self.d._run_dev_lane([self.item])
        self.assertEqual(self.item["assignee_id"], "issue-1")
        self.assertNotIn("mtw_ticket", self.item["metadata"])
        self.d._run_dev_lane([self.item])
        self.assertIn(contract.CREATOR_ROUTE_LABEL, contract.issue_labels(self.item))
        self.assertEqual(self.item["assignee_id"], "dev-1")

    def test_installed_entrypoint_only_returns_short_receipt(self):
        (self.home / "native.json").write_text(json.dumps({"embedded": self.cfg}), encoding="utf-8")
        # The historical shared file is not authoritative for this installed consumer.
        (self.home / "dispatch-config.json").write_text('{"workspace":"obsolete"}', encoding="utf-8")
        output = io.StringIO()
        with (patch.object(intake, "installed_home", return_value=self.home),
              patch.object(intake.multica_api, "cli", self.api),
              patch.dict(intake.os.environ, self.env), contextlib.redirect_stdout(output)):
            self.assertEqual(intake.main(["--issue", self.iid, "--kind", "feature"]), 0)
        receipt = json.loads(output.getvalue())
        self.assertEqual(receipt["status"], "queued")
        self.assertNotIn("description", receipt)
