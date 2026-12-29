"""Role portraits use bundled files and the same guarded registration path for both installers."""

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import bot_avatars
import provision
import runtime_bundle


class BotAvatars(unittest.TestCase):
    def setUp(self):
        self.agents = {}
        self.calls = []
        self.fail_upload = False
        self.ignore_upload = False
        self.config = dict(project="p", owner="me", agents=[
            dict(role=role, agent_name="mtw:" + role, engine="claude",
                 preview_instructions="节点 `mtw:" + role + "` Project `p`")
            for role in ("Devbot", "Reviewbot", "Verifybot", "QAbot")
        ])
        self.bindings = {n["agent_name"]: "r" for n in self.config["agents"]}
        self.enterContext(patch.object(provision, "cli", side_effect=self.remote))
        self.enterContext(patch.object(provision, "issues", return_value=[]))

    def remote(self, *args):
        self.calls.append(args)
        if args == ("runtime", "list"):
            return [dict(id="r", provider="claude", owner_id="me")]
        if args == ("agent", "list"):
            return copy.deepcopy(list(self.agents.values()))
        if args[:2] == ("agent", "get"):
            return copy.deepcopy(self.agents[args[2]])
        if args[:2] == ("agent", "create"):
            agent_id = "a" + str(len(self.agents))
            self.agents[agent_id] = dict(
                id=agent_id, name=args[args.index("--name") + 1], owner_id="me", runtime_id="r",
                status="idle", instructions=args[args.index("--instructions") + 1],
                max_concurrent_tasks=int(args[args.index("--max-concurrent-tasks") + 1]),
                custom_args=[], avatar_url="/api/agent-avatars/v1/10.png",
                permission_mode=args[args.index("--permission-mode") + 1] if "--permission-mode" in args else "private",
            )
            return copy.deepcopy(self.agents[agent_id])
        if args[:2] == ("agent", "avatar"):
            self.assertTrue(Path(args[4]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            if self.fail_upload:
                raise RuntimeError("upload interrupted")
            upload_id = "upload-" + args[2]
            if not self.ignore_upload:
                self.agents[args[2]]["avatar_url"] = "/api/avatars/signature/" + upload_id + ".png"
            return dict(id=upload_id, agent_id=args[2], avatar_url="https://storage.invalid/" + upload_id + ".png")
        if args[:2] == ("agent", "update"):
            agent = self.agents[args[2]]
            for flag, field in (("--name", "name"), ("--runtime-id", "runtime_id"),
                                ("--instructions", "instructions"), ("--model", "model"),
                                ("--thinking-level", "thinking_level"), ("--permission-mode", "permission_mode")):
                if flag in args:
                    agent[field] = args[args.index(flag) + 1]
            return copy.deepcopy(agent)
        self.fail(args[:2])

    def register(self, apply=True, **kwargs):
        def checkpoint(node, agent_id):
            node["agent_id"] = agent_id
        return provision.register(self.config, self.bindings, apply, owner="me", checkpoint=checkpoint, **kwargs)

    def uploads(self):
        return [call for call in self.calls if call[:2] == ("agent", "avatar")]

    def test_member_and_admin_create_all_four_portraits_and_read_back(self):
        for mode in ("member", "admin"):
            with self.subTest(mode=mode):
                self.config["installation_mode"] = mode
                self.agents.clear()
                self.calls.clear()
                for node in self.config["agents"]:
                    node.pop("agent_id", None)
                saved = {}
                self.register(out_agents=saved)
                self.assertEqual([Path(c[4]).name for c in self.uploads()],
                                 [f"{bot_avatars.PORTRAITS[n['role']][:-4]}-{n['avatar_palette']}.png"
                                  for n in self.config["agents"]])
                self.assertTrue(all("/api/avatars/" in a["avatar_url"] for a in saved.values()))
                self.calls.clear()
                self.register()
                self.assertFalse(self.uploads())
                self.assertFalse(any(c[:2] == ("agent", "create") for c in self.calls))

    def test_preview_has_no_remote_or_local_writes(self):
        self.register(apply=False)
        self.assertEqual(set(c[:2] for c in self.calls), {("agent", "list"), ("runtime", "list")})
        self.assertFalse(self.agents)

    def test_admin_creates_all_six_role_portraits(self):
        roles = ("Dispatchbot", "Issuebot", "Featurebot", "Explorebot", "Testcasebot", "Generalbot")
        self.config.update(installation_mode="admin", agents=[
            dict(role=role, agent_name="mtw:" + role, engine="claude",
                 preview_instructions="节点 `mtw:" + role + "` Project `p`") for role in roles
        ])
        self.bindings = {n["agent_name"]: "r" for n in self.config["agents"]}
        self.register()
        self.assertEqual([Path(call[4]).name for call in self.uploads()],
                         [bot_avatars.PORTRAITS[role] for role in roles])

    def test_all_four_bound_runner_roles_preview_apply_and_preserve_custom_avatars(self):
        self.register()
        agent = next(iter(self.agents.values()))
        binding = dict(agent=agent["id"], agent_name=agent["name"], runtime=agent["runtime_id"])
        for role in ("Patrolbot", "Watchdogbot", "RSIbot", "RSIFixbot"):
            with self.subTest(role=role):
                agent["avatar_url"] = "/api/agent-avatars/v1/5.png"
                self.calls.clear()
                bot_avatars.sync_bound_avatar(self.remote, role, binding, "me", agent=agent)
                self.assertFalse(self.calls)
                bot_avatars.sync_bound_avatar(self.remote, role, binding, "me", apply=True)
                self.assertEqual(Path(self.uploads()[0][4]).name, bot_avatars.PORTRAITS[role])
                self.calls.clear()
                bot_avatars.sync_bound_avatar(self.remote, role, binding, "me", apply=True)
                self.assertFalse(self.uploads())

    def test_ten_animal_files_match_their_portable_provenance_manifest(self):
        document = json.loads((bot_avatars.ROOT / "prompts.json").read_text(encoding="utf-8"))
        self.assertEqual(len(document["roles"]), 10)
        self.assertEqual(len(bot_avatars.PORTRAITS), 14)
        for entry in document["roles"]:
            body = (bot_avatars.ROOT / entry["file"]).read_bytes()
            self.assertEqual(hashlib.sha256(body).hexdigest(), entry["sha256"])
            self.assertNotIn("saved_path", entry)
        for legacy, canonical in bot_avatars.ROLE_ALIASES.items():
            self.assertEqual(bot_avatars.planned_avatar(dict(role=legacy), None),
                             bot_avatars.planned_avatar(dict(role=canonical), None))

    def test_failed_upload_keeps_ids_and_retry_completes_without_recreating(self):
        self.fail_upload = True
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.register()
        self.assertTrue(all(node.get("agent_id") for node in self.config["agents"]))
        self.assertEqual(len(self.agents), 4)
        self.calls.clear()
        self.fail_upload = False
        self.register()
        self.assertEqual(len(self.uploads()), 4)
        self.assertFalse(any(c[:2] == ("agent", "create") for c in self.calls))

    def test_existing_custom_images_and_emoji_survive_force(self):
        self.register()
        values = ["emoji:🐱", "https://example.test/custom.png", "/api/avatars/manual/custom.png", "data:image/png;base64,abc"]
        for agent, value in zip(self.agents.values(), values):
            agent["avatar_url"] = value
        self.calls.clear()
        self.register(force=True)
        self.assertFalse(self.uploads())
        self.assertEqual([a["avatar_url"] for a in self.agents.values()], values)

    def test_existing_system_and_empty_avatars_are_filled_without_settings_updates(self):
        self.register()
        for agent, value in zip(self.agents.values(), (None, "", "/api/agent-avatars/v1/7.png", "emoji:🐱")):
            agent["avatar_url"] = value
        self.calls.clear()
        self.register()
        self.assertEqual(len(self.uploads()), 3)
        self.assertFalse(any(c[:2] in (("agent", "create"), ("agent", "update")) for c in self.calls))

    def test_lost_response_after_success_does_not_repeat_the_completed_upload(self):
        def interrupted(*args):
            result = self.remote(*args)
            if args[:2] == ("agent", "avatar"):
                raise RuntimeError("response lost")
            return result
        with patch.object(provision, "cli", side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, "response lost"):
                self.register()
        self.calls.clear()
        self.register()
        self.assertEqual(len(self.uploads()), 3)
        self.assertFalse(any(c[:2] == ("agent", "create") for c in self.calls))

    def test_missing_asset_fails_before_creating_any_bot(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(bot_avatars, "ROOT", Path(folder)):
            with self.assertRaisesRegex(ValueError, "Missing"):
                self.register()
        self.assertFalse(self.agents)

    def test_upload_readback_rejects_ignored_avatar(self):
        self.ignore_upload = True
        with self.assertRaisesRegex(ValueError, "avatar read-back"):
            self.register()

    def test_identity_changes_block_upload_and_recent_manual_portrait_is_preserved(self):
        node = self.config["agents"][0]
        self.register()
        agent_id = node["agent_id"]
        path = bot_avatars.ROOT / "dev.png"
        for change in ({"owner_id": "other"}, {"runtime_id": "other"}, {"name": "other"}, {"archived_at": "now"}):
            original = self.agents[agent_id].copy()
            self.agents[agent_id].update(change)
            self.calls.clear()
            with self.assertRaisesRegex(ValueError, "identity changed"):
                bot_avatars.apply_avatar(self.remote, node, agent_id, "r", "me", path)
            self.assertFalse(self.uploads())
            self.agents[agent_id] = original
        self.calls.clear()
        bot_avatars.apply_avatar(self.remote, node, agent_id, "r", "me", path)
        self.assertFalse(self.uploads())

    def test_assets_are_in_the_immutable_runtime_and_affect_its_version(self):
        files = runtime_bundle._files(runtime_bundle.SOURCE)
        for filename in bot_avatars.PORTRAITS.values():
            self.assertTrue(files["avatars/" + filename].startswith(b"\x89PNG"))
        with tempfile.TemporaryDirectory() as folder:
            scripts = runtime_bundle.runtime_scripts(Path(folder), apply=True)
            for filename in bot_avatars.PORTRAITS.values():
                self.assertEqual((scripts.parent / "avatars" / filename).read_bytes(), files["avatars/" + filename])
        modified = dict(files)
        modified["avatars/dev.png"] += b"changed"
        self.assertNotEqual(runtime_bundle._version(files), runtime_bundle._version(modified))

    def test_only_known_roles_and_explicit_generated_existing_avatars_are_planned(self):
        for role in ("Unknownbot", "", None):
            self.assertIsNone(bot_avatars.planned_avatar(dict(role=role), None))
        node = self.config["agents"][0]
        self.assertIsNone(bot_avatars.planned_avatar(node, {}))
        for value in (None, "", "/api/agent-avatars/v1/5.png", "https://multica.test/api/agent-avatars/v1/6.png"):
            self.assertEqual(bot_avatars.planned_avatar(node, dict(avatar_url=value)).name, "dev.png")


if __name__ == "__main__":
    unittest.main()
