import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doki_story as story
import instructions
import qa_paths


class StoryTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(repository=qa_paths.DOKI[0], branch="dev", project="project", workspace="workspace",
                          agents=[dict(role="Issuebot", agent_id="source")], qa=["qa"], control_issue="ctrl")
        self.path = dict(id="auto-publish", profile="creator", requires=["free_story"])
        self.scope = story.scope_digest(self.state)
        self.item = dict(creator_type="agent", creator_id="source",
                         description=f"MTW_QA_SESSION {self.scope} nonce\n" + qa_paths.marker(self.path))
        self.claim = dict(agent="qa", control_issue="ctrl", state="assigned", qa_paths=1, run_id="run")

    def test_only_assigned_regular_free_story_paths(self):
        self.assertEqual(story.validate_path(self.item, self.claim, self.state), self.path)
        for change in (dict(creator_id="unrelated"), dict(creator_type="member"), dict(description=""),
                       dict(description=self.item["description"].replace(self.scope, "other"))):
            with self.assertRaises(ValueError):
                story.validate_path(self.item | change, self.claim, self.state)
        for change in (dict(profile="guest", requires=[]), dict(requires=[]),
                       dict(requires=["free_story", "paid"]), dict(requires=["free_story", "ops_write"])):
            with self.assertRaises(ValueError):
                story.validate_path(self.item | dict(description=f"MTW_QA_SESSION {self.scope} nonce\n" +
                                    qa_paths.marker(self.path | change)), self.claim, self.state)
        for change in (dict(state="prepared"), dict(qa_paths=0), dict(control_issue="wrong"),
                       dict(isolated_case="billing")):
            with self.assertRaises(ValueError):
                story.validate_path(self.item, self.claim | change, self.state)

    def test_sandbox_reload_binds_the_named_issue_path_and_active_run(self):
        path = dict(id="sandbox-reload", profile="creator", requires=[])
        ticket = "1.nonce.qa.qa"
        self.state["repo_dir"] = str(Path.cwd())
        claim = dict(self.claim, role="qa", ticket=ticket)
        description = (f"MTW_QA_SESSION {self.scope} nonce\n" + qa_paths.marker(path)
                       + "- 功能 ID：`doki-cli-sdk-authoring`\n")
        item = dict(self.item, description=description, id="issue", identifier="DOKI-207", status="in_progress",
                    project_id="project", workspace_id="workspace", assignee_id="qa", assignee_type="agent",
                    labels=[dict(name="mtw:type:explore")], metadata=dict(mtw_ticket=ticket, mtw_native_scope=self.scope,
                                                                        mtw_native_claim=json.dumps(claim)))
        run = dict(id="run", issue_id="issue", agent_id="qa", workspace_id="workspace", status="running")

        def api(*args):
            if args == ("issue", "get", "DOKI-207"):
                return item
            self.assertEqual(args, ("issue", "runs", "issue", "--active"))
            return [run]

        with (patch.dict(os.environ, {}, clear=True), patch.object(story.server, "_home_state", return_value=self.state),
              patch.object(story, "repository_id", return_value=self.state["repository"]),
              patch.object(story.api, "cli", side_effect=api)):
            story.authorize_sandbox_reload(".", "run")
            for target, changes in ((item, dict(identifier="DOKI-208")), (item, dict(project_id="elsewhere")),
                                    (item, dict(description=description.replace("sandbox-reload", "other"))),
                                    (item["metadata"], dict(mtw_consumed=ticket)), (run, dict(id="other")),
                                    (run, dict(status="queued")), (run, dict(agent_id="other")),
                                    (os.environ, dict(MULTICA_TASK_ID="other"))):
                with self.subTest(changes=changes), patch.dict(target, changes), self.assertRaises(ValueError):
                    story.authorize_sandbox_reload(".", "run")

    def test_live_deployment_slot_and_ticket_are_required(self):
        server = story.server
        sha = "a"*40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            snap = root / "snapshots" / sha
            snap.mkdir(parents=True)
            (snap / ".mtw-snapshot-ready").write_text(sha, encoding="ascii")
            state = self.state | dict(repo_dir=str(root))
            request = dict(repo=str(root), action="prepare", issue="item", run="run", slot=1, sha=sha,
                           pid=99, lease="held", origin="http://127.0.0.1:35178")
            inst = dict(sha=sha, python_exe=sys.executable, snapshot_dir=str(snap), frontend_port=35178)
            live = dict(id="run", status="running", started_at="2026-01-01T00:00:00Z")
            version = dict(mode="local", catalog_sha=sha, deployed_sha=sha)
            with (patch.dict(os.environ, {}, clear=True),
                  patch.object(story, "verify_slot") as lock,
                  patch.object(story, "qa_versions", return_value=version) as versions,
                  patch.object(server, "_home_state", return_value=state),
                  patch.object(story, "repository_id", return_value=state["repository"]),
                  patch.object(server, "server_root", return_value=root),
                  patch.object(server, "_read_state_checked", return_value=dict(instances={sha:inst})),
                  patch.object(server, "_active_leases", return_value={"held":dict(holder_pid=99)}),
                  patch.object(server, "_instance_alive", return_value=True),
                  patch.object(story.api, "cli", return_value=[live]),
                  patch.object(story, "verify_worker_claim", return_value=(self.item, {}, self.claim, set(), "run")) as verify):
                self.assertEqual(story.authorize(request)[0], snap / "backend")
                lock.assert_called_once_with(request)
                versions.assert_called_once_with(root)
                with patch.object(story, "verify_slot", side_effect=ValueError), self.assertRaises(ValueError):
                    story.authorize(request)
                for drift in (dict(mode="remote"), dict(deployed_sha="b"*40), dict(catalog_sha="b"*40)):
                    with patch.dict(version, drift), self.assertRaises(ValueError):
                        story.authorize(request)
                self.assertFalse(story.authorize(request)[2])
                self.item["description"] += "\n- 功能 ID：`creator-auto-publish-playability-gate`\n"
                self.assertTrue(story.authorize(request)[2])
                self.assertTrue(verify.call_args.kwargs["forbid_result"])
                self.assertEqual(verify.call_args.kwargs["expected_run_id"], "run")
                for change in (dict(action="reset_all"), dict(slot=0), dict(slot=True), dict(slot=4),
                               dict(pid=1), dict(lease="expired"), dict(origin="https://dev.aimeng.ai")):
                    with self.assertRaises(ValueError):
                        story.authorize(request | change)
                for changed in (dict(branch="master"), dict(repository="other"), dict(qa=[])):
                    with patch.dict(state, changed), self.assertRaises(ValueError):
                        story.authorize(request)
                for env in (dict(MTW_DOKI_QA_ORIGIN="http://127.0.0.1:35178"), dict(MULTICA_TASK_ID="other"),
                            dict(MTW_DOKI_LOCAL_SERVER_DIR=tmp)):
                    with patch.dict(os.environ, env), self.assertRaises(ValueError):
                        story.authorize(request)
                with patch.dict(live, status="completed"), self.assertRaises(ValueError):
                    story.authorize(request)

    def test_story_evidence_requires_this_submissions_exact_pack_even_for_fresh_charges(self):
        uid = 42
        key = "01234567-1234-1234-1234-0123456789ab"
        pack = "creator_" + hashlib.sha256(f"{uid}:{key}".encode()).hexdigest()[:32]
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        wallet = dict(status="used", packId=pack)
        billing = SimpleNamespace(key=lambda user: "id", CODE="first", POLICY="waiver", view=lambda *_: wallet)
        db = MagicMock()
        db.execute.return_value.all.return_value = [(0, "settled", "creator.text", start.timestamp()+1,
                                                    json.dumps(dict(waived=True, policy="waiver")))]
        ent = SimpleNamespace(user_id=uid, code="first", source="first_login", meta_json=json.dumps(wallet))
        version = SimpleNamespace(id="v1", pack_id=pack, status="published", content_hash="c"*64,
                                  compiled_object_key=f"packs/{pack}/releases/v1",
                                  metadata_json=json.dumps(dict(validation=dict(feasibilityStatus="passed"))))
        obj = SimpleNamespace(owner_user_id=uid, current_version_id="v1", visibility="public")
        compiled = dict(packId=pack, entities=[], contentHash=version.content_hash)
        oss = MagicMock()
        oss.get_bytes_sync.return_value = json.dumps(compiled)
        modules = {"app": MagicMock(), "app.billing": SimpleNamespace(creator_first_story=billing),
                   "app.storage": MagicMock(), "app.oss_client": oss, "sqlalchemy": MagicMock(),
                   "app.ops.account_reset": MagicMock()}
        with patch.dict(sys.modules, modules):
            db.get.return_value = ent
            for status in ("held", "used"):
                with patch.dict(wallet, status=status):
                    for extra in ({}, dict(generationKey="bad"), dict(generationKey="9" + key[1:])):
                        with self.assertRaises(ValueError):
                            story.inspect_story(db, uid, dict(action="evidence", **extra), start)
            db.execute.assert_not_called()
            oss.get_bytes_sync.assert_not_called()
            db.get.side_effect = [ent, obj, version]
            result = story.inspect_story(db, uid, dict(action="evidence", generationKey=key), start)
            self.assertEqual((result["status"], result["versionId"], result["contentHash"]),
                             ("published", "v1", version.content_hash))
            # A lock lost between authorization and the transaction must prevent the reset.
            db.get.side_effect = [ent]
            db.scalar.return_value = None
            with (patch.object(story, "verify_slot", side_effect=ValueError("released")),
                  self.assertRaisesRegex(ValueError, "released")):
                story.inspect_story(db, uid, dict(action="prepare"), start.replace(year=2027))
            modules["app.ops.account_reset"].reset_account.assert_not_called()

    def test_only_a_previous_waived_and_closed_story_can_be_renewed(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        data = dict(status="used", packId="prior")
        def allowed(ent=data, text=start.timestamp()-10, charges=((0, "settled"),), busy=False):
            return story.reset_allowed(ent, text, charges, busy, start)
        self.assertTrue(allowed())
        self.assertTrue(allowed(charges=[(0, "released"), (0, "settled")]))
        self.assertFalse(allowed(busy=True))
        for arg in ([], [(1, "settled")], [(0, "reserved")], [(0, "settled"), (1, "released")]):
            self.assertFalse(allowed(charges=arg))
        for status in ("held", "none", "available"):
            self.assertFalse(allowed(data | dict(status=status)))
        self.assertFalse(allowed(text=start.timestamp()))
        self.assertFalse(allowed(text=start.timestamp()+1))
        self.assertFalse(allowed(data | dict(resetAt="2026-01-01T00:00:01")))

    def test_published_evidence_separates_missing_sample_from_executor_coverage(self):
        data = dict(packId="unique", entities=[dict(id="rest", payload=dict(verb="time"))])
        val = dict(feasibilityStatus="passed")
        with self.assertRaises(ValueError):
            story.publication(data, val, "another")
        data.update(bindings=[dict(action_id="other", operation="op.time")])
        self.assertEqual(story.publication(data, val, "unique")["explicit_time_bindings"], 0)
        data["bindings"][0]["action_id"] = "rest"
        self.assertEqual(story.publication(data, val, "unique")["explicit_time_bindings"], 1)
        data.update(entities=[], text="verb=time op.time", email="should-never-appear")
        result = story.publication(data, val, "unique")
        self.assertTrue(result["playability"])
        self.assertEqual(result["time_actions"], 0)
        self.assertNotIn("should-never-appear", json.dumps(result))
        self.assertFalse(story.publication(data, {}, "unique")["playability"])

    @with_handbook
    def test_doki_guidance_preserves_real_generation_and_issuebot_handoff(self):
        text = instructions.doki_qa_instructions(self.state, ".", ".")
        for marker in ("freeStoryIssue", "qa.firstStory", "qa.storyEvidence()", "实扣 0", "禁止重放",
                       "auto-publish", "--case time-binding --expected-sha", "intake_handoff.py stage",
                       "不代表该作品含时间交互"):
            self.assertIn(marker, text)
        self.assertEqual(instructions.doki_qa_instructions(self.state | dict(branch="master"), ".", "."), "")
