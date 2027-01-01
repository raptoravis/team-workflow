"""Prebuilt per-account color frames are stable, distinct and usable offline."""

import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import unittest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import avatar_palettes as colors
import bot_avatars
import runtime_bundle


class AvatarPalettes(unittest.TestCase):
    def test_local_administrator_prefers_rose_for_any_account(self):
        for owner in ("admin-a", "admin-b"):
            config = dict(installation_mode="admin", owner=owner, agents=[dict(role="Devbot")],
                          avatar_palettes={owner: "blue", "other": "teal"})
            self.assertEqual(colors.worker_palette(config, [], owner), "rose")
            self.assertEqual(config["avatar_palettes"]["other"], "teal")
            fresh = dict(installation_mode="admin", owner=owner, agents=[dict(role="QAbot")])
            self.assertEqual(colors.worker_palette(fresh, [], owner), "rose")
            member = dict(installation_mode="member", owner=owner, agents=[dict(role="Devbot")],
                          avatar_palettes={owner: "blue"})
            self.assertEqual(colors.worker_palette(member, [], owner), "blue")
        collision = dict(installation_mode="admin", owner="admin-a", agents=[dict(role="Devbot")],
                         avatar_palettes={"admin-a": "blue", "other": "rose"})
        with self.assertRaisesRegex(ValueError, "already assigned"):
            colors.worker_palette(collision, [], "admin-a")

    def test_existing_accounts_keep_colors_after_new_accounts_and_display_name_changes(self):
        previous = colors.assign_palettes(["uuid-a", "uuid-b"])
        extended = colors.assign_palettes(["new-user", "uuid-b", "uuid-a"], previous)
        self.assertEqual({key: extended[key] for key in previous}, previous)
        self.assertEqual(len(set(extended.values())), 3)
        records = [dict(name="mtw:Dev-old-name", owner_id="uuid-a", created_at="2026-01-01"),
                   dict(name="mtw:QA-another-name", owner_id="uuid-b", created_at="2026-01-02")]
        config = dict(agents=[dict(role="Devbot")], avatar_palettes=extended.copy())
        self.assertEqual(colors.worker_palette(config, records, "uuid-a"), previous["uuid-a"])
        records[0]["name"] = "mtw:Dev-renamed"
        self.assertEqual(colors.worker_palette(config, records, "uuid-a"), previous["uuid-a"])

    def test_existing_worker_order_is_shared_across_devices_and_new_user_joins_last(self):
        records = [dict(name="mtw:Dev-b", owner_id="b", created_at="2026-02-01"),
                   dict(name="mtw:QA-a", owner_id="a", created_at="2026-01-01")]
        first = dict(agents=[dict(role="QAbot")])
        second = dict(agents=[dict(role="Devbot")])
        one = colors.worker_palette(first, records, "a")
        self.assertEqual(colors.worker_palette(second, records[::-1], "a"), one)
        third = dict(agents=[dict(role="Verifybot")])
        colors.worker_palette(third, records, "c")
        self.assertEqual(third["avatar_palettes"]["a"], one)
        self.assertEqual(third["avatar_palettes"]["b"], first["avatar_palettes"]["b"])
        self.assertEqual(len(set(third["avatar_palettes"].values())), 3)

    def test_palette_collisions_resolve_and_exhaustion_never_reuses_another_users_color(self):
        assigned = colors.assign_palettes([f"account-{i}" for i in range(len(colors.PALETTES))])
        self.assertEqual(set(assigned.values()), set(colors.PALETTES))
        with self.assertRaisesRegex(ValueError, "已分配完"):
            colors.assign_palettes(["one-more-user"], assigned)
        with self.assertRaisesRegex(ValueError, "conflicting"):
            colors.assign_palettes([], {"a": "blue", "b": "blue"})
        with self.assertRaises(ValueError):
            colors.assign_palettes([], {"a": "../../unmanaged"})

    def test_all_48_packaged_portraits_match_their_source_and_palette_metadata(self):
        manifest = json.loads((bot_avatars.ROOT / "user-palettes.json").read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["files"]), len(colors.PALETTES) * 4)
        bundled = runtime_bundle._files(runtime_bundle.SOURCE)
        observed = set()
        for entry in manifest["files"]:
            body = (bot_avatars.ROOT / entry["file"]).read_bytes()
            self.assertEqual(hashlib.sha256(body).hexdigest(), entry["sha256"])
            self.assertEqual(struct.unpack(">II", body[16:24]), (512, 512))
            source = bot_avatars.ROOT / (entry["role"] + ".png")
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), entry["source_sha256"])
            self.assertIn(b"MTW_AVATAR_PALETTE\x00" + entry["palette"].encode(), body)
            self.assertEqual(bundled["avatars/" + entry["file"]], body)
            observed.add((entry["role"], entry["palette"]))
        self.assertEqual(observed, {(role, key) for role in ("dev", "review", "verify", "qa") for key in colors.PALETTES})

    def test_installed_selector_needs_no_pillow_or_image_generation(self):
        scripts = str(bot_avatars.ROOT.parent / "scripts")
        program = ("import sys; sys.path.insert(0,sys.argv[1]); sys.modules['PIL']=None; "
                   "import bot_avatars; "
                   "p=bot_avatars.planned_avatar({'role':'Devbot','avatar_palette':'blue'},None); "
                   "assert p.is_file(); print(p.name)")
        result = subprocess.run([sys.executable, "-I", "-c", program, scripts],
                                capture_output=True, text=True, check=True, timeout=15)
        self.assertEqual(result.stdout.strip(), "dev-blue.png")

    def test_non_worker_roles_do_not_receive_user_color_frames(self):
        for role in ("Dispatchbot", "Issuebot", "Watchdogbot", "Patrolbot", "RSIbot", "RSIFixbot"):
            actual = bot_avatars.planned_avatar(dict(role=role, avatar_palette="blue"), None)
            self.assertEqual(actual.name, bot_avatars.PORTRAITS[role])
        with self.assertRaisesRegex(ValueError, "Invalid user avatar palette"):
            bot_avatars.planned_avatar(dict(role="Devbot", avatar_palette="unmanaged"), None)


if __name__ == "__main__":
    unittest.main()
