import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import gate
import multica_api as api
import node
import setup_workflow as setup
import wizard
from revisions import BASE, HEAD, approve


class ReviewNode(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.item = dict(
            id="00000000-0000-0000-0000-000000000001",
            project_id="project",
            assignee_id="reviewer",
            status="in_review",
            labels=[{"name": "mtw:type:bug"}, {"name": "mtw:review:pending"}],
            metadata={
                "mtw_ticket": "100.nonce.reviewer",
                "mtw_pr": "42",
                "mtw_remote": "fix/issue-00000000-0000-0000-0000-000000000001",
            },
        )
        self.snapshot = "100.nonce.reviewer:42:base:head"
        self.config = dict(
            project="project",
            branch="main",
            repository="repo",
            agents=[
                dict(
                    agent_name="Review-Test",
                    agent_id="reviewer",
                    role="Reviewbot",
                    working_directory=str(self.repo),
                )
            ],
        )
        mocks = dict(
            load=lambda p: self.config,
            check_scope=lambda c: None,
            repository_id=lambda repo: "repo",
            resolve_agent=lambda *a: "reviewer",
            worktree=lambda *a: None,
            cli=lambda *a: copy.deepcopy(self.item),
            put=self.put,
            review_revision=lambda *a: (self.snapshot, "head"),
            clean=lambda *a: None,
            git=lambda *a: "head",
        )
        for name, fn in mocks.items():
            mock = patch.object(node, name, side_effect=fn)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def put(self, key, name, value):
        self.item["metadata"]["mtw_" + name] = value

    def run_action(self, action):
        with patch.object(
            sys,
            "argv",
            ["node.py", str(self.repo / "local.json"), "Review-Test", action, self.item["id"]],
        ):
            node.main()

    def test_consumed_ticket_refused(self):
        self.item["metadata"]["mtw_consumed"] = api.meta(self.item, "ticket")
        with self.assertRaisesRegex(ValueError, "No active assignment"):
            self.run_action("start")
        self.put.assert_not_called()

    def test_changed_origin_refused(self):
        self.repository_id.side_effect = lambda repo: "another-repo"
        with self.assertRaisesRegex(ValueError, "origin"):
            self.run_action("start")
        self.review_revision.assert_not_called()

    def test_new_blocker_before_report_stops_approval(self):
        self.run_action("start")

        def review(*args):
            self.item["blocked_count"] = 1
            return self.snapshot, "head"

        self.review_revision.side_effect = review
        with self.assertRaisesRegex(ValueError, "No active assignment"):
            self.run_action("approve")
        self.assertFalse(api.meta(self.item, "reviewed"))
        self.assertFalse(api.meta(self.item, "result"))

    def test_node_identity_change_before_approval(self):
        self.run_action("start")
        self.resolve_agent.side_effect = ["reviewer", "different"]
        with self.assertRaisesRegex(ValueError, "Node changed"):
            self.run_action("approve")
        self.assertFalse(api.meta(self.item, "reviewed"))

    def test_verify_reject_rechecks_approval(self):
        self.config["agents"][0]["role"] = "Verifybot"
        self.item["labels"][1]["name"] = "mtw:verify:stage-1"
        self.item["metadata"]["mtw_ticket"] = "123.rand.verify.reviewer"
        self.item["metadata"]["mtw_reviewed"] = "old-review:42:base:old"
        self.run_action("reject")
        self.assertEqual(api.meta(self.item, "result"), "123.rand.verify.reviewer:outdated")

    def test_stage_change_before_merge_stops_merge_and_report(self):
        self.config["agents"][0]["role"] = "Verifybot"
        self.item["metadata"]["mtw_ticket"] = "123.rand.verify.reviewer"
        approve(self.item)
        self.item["labels"][1]["name"] = "mtw:verify:stage-1"
        opened = dict(state="OPEN", headRefOid=HEAD, mergeCommit=None)

        def change_stage(key, field, value):
            self.assertEqual(field, "tested")
            self.item["labels"][1]["name"] = "mtw:verify:stage-2"

        with (
            patch.object(node, "load_checks", return_value=[]),
            patch.object(gate, "view", return_value=opened),
            patch.object(gate, "git", side_effect=[HEAD, BASE]),
            patch.object(gate, "sync", return_value=BASE),
            patch.object(gate, "test_revision", return_value=HEAD),
            patch.object(gate, "put", side_effect=change_stage),
            patch.object(gate, "github", return_value='[{"bucket":"pass"}]') as gh,
            patch.object(
                sys,
                "argv",
                [
                    "node.py",
                    str(self.repo / "local.json"),
                    "Review-Test",
                    "verify",
                    self.item["id"],
                    "--merge",
                ],
            ),
        ):
            with self.assertRaisesRegex(ValueError, "stage"):
                node.main()
        self.assertFalse(any(c.args[2] == "merge" for c in gh.call_args_list))
        self.put.assert_not_called()

    def test_start_then_approve(self):
        self.run_action("start")
        self.assertEqual(api.meta(self.item, "review_input"), self.snapshot)
        self.assertEqual(api.meta(self.item, "result"), "")
        self.run_action("approve")
        self.assertEqual(api.meta(self.item, "reviewed"), self.snapshot)
        self.assertEqual(api.meta(self.item, "result"), "100.nonce.reviewer:approved")

    def test_reject_records_no_approval(self):
        self.run_action("start")
        self.run_action("reject")
        self.assertEqual(api.meta(self.item, "result"), "100.nonce.reviewer:reject")
        self.assertEqual(api.meta(self.item, "reviewed"), "")

    def test_approval_requires_start_and_stable_revision(self):
        with self.assertRaises(ValueError):
            self.run_action("approve")
        self.run_action("start")
        self.snapshot = "100.nonce.reviewer:42:new-base:head"
        with self.assertRaises(ValueError):
            self.run_action("approve")
        self.assertEqual(api.meta(self.item, "reviewed"), "")

    def test_wrong_checkout_blocks_approval(self):
        self.run_action("start")
        self.git.side_effect = lambda *a: "other"
        with self.assertRaises(ValueError):
            self.run_action("approve")

    def test_ownership_change_blocks_approval(self):
        self.run_action("start")
        self.item["assignee_id"] = "human"
        with self.assertRaises(ValueError):
            self.run_action("approve")

    def test_role_selection_accepts_review(self):
        self.assertEqual(
            wizard.read_roles("review=codex", [{"provider": "codex", "id": "runtime"}]),
            {"review": {"codex": "runtime"}},
        )


class ReviewRevision(unittest.TestCase):
    def test_inactive_or_replaced_node_cannot_resolve(self):
        cfg = dict(
            workspace="ws",
            project="p",
            repository="repo",
            branch="main",
            workflow_version=setup.WORKFLOW_VERSION,
            owner="me",
        )
        name = "QA-Alex-home-cd"
        marker = setup.scope_marker(cfg, name, "qa")
        agent = dict(id="a", name=name, owner_id="me", instructions=marker)
        entry = dict(role="QAbot", agent_id="a")
        with patch.object(node, "cli", return_value=[agent]):
            self.assertEqual(node.resolve_agent(cfg, entry, name), "a")
            agent["instructions"] = setup.INACTIVE + "\n" + marker
            for manifest in (entry, dict(role="QAbot")):
                with self.assertRaises(ValueError):
                    node.resolve_agent(cfg, manifest, name)
            agent.update(id="replacement", instructions=marker)
            with self.assertRaises(ValueError):
                node.resolve_agent(cfg, entry, name)
            agent.update(id="a", owner_id="other")
            with self.assertRaises(ValueError):
                node.resolve_agent(cfg, entry, name)
            agent.update(owner_id="me", runtime_id="another-device")
            with self.assertRaises(ValueError):
                node.resolve_agent(dict(cfg, bindings={name: "registered"}), entry, name)

    def test_moving_head_blocks_snapshot(self):
        item = dict(metadata={"mtw_pr": "42", "mtw_ticket": "ticket"})
        with (
            patch.object(gate, "view", return_value=dict(state="OPEN", headRefOid="old")),
            patch.object(gate, "sync", return_value="base"),
            patch.object(gate, "git", return_value="new"),
        ):
            with self.assertRaises(ValueError):
                gate.review_revision("repo", "main", item, "fix")


if __name__ == "__main__":
    unittest.main()
