"""Prepared fixture storage is shared across workers and confined to its own tree."""
from pathlib import Path
import sys
import tempfile
import unittest
import json

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from doki_fixture_app import FileObjects
from doki_fixture_server import prepare_assets
import doki_fixture_server as server
from unittest.mock import patch


class SharedFixtureObjectsTests(unittest.TestCase):
    def test_dead_supervisor_is_detected_without_waiting_for_the_readiness_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "snapshot").mkdir()
            with (patch.object(server, "root_for", return_value=root),
                  patch.object(server, "prepare_assets") as assets,
                  patch.object(server.local, "_ensure_backend_venv"),
                  patch.object(server.local, "_ensure_frontend_modules"),
                  patch.object(server.subprocess, "Popen") as launch,
                  patch.object(server.time, "sleep", side_effect=AssertionError("waiting on exited process"))):
                launch.return_value.poll.return_value = 3
                with self.assertRaisesRegex(ValueError, "supervisor exited"):
                    server.ensure(root, "a" * 40)
                self.assertEqual(assets.call_count, 1)
                self.assertEqual(launch.call_count, 1)

    def test_failed_or_stopping_stack_cannot_be_reused_even_with_responsive_ports(self):
        sha = "a" * 40
        state = dict(sha=sha, run_id="r", backend_a="a", backend_b="b", origin="front", health="/health")
        def get(url):
            if url == "front/health":
                return dict(ok=True)
            return dict(head_sha=sha, run_id="r", pid=1 if url.startswith("a") else 2)
        with patch.object(server, "get", side_effect=get):
            self.assertTrue(server.healthy(state))
            self.assertFalse(server.healthy(dict(state, stop=True)))
            self.assertFalse(server.healthy(dict(state, error="failed worker")))

    def test_changed_fixture_code_gets_a_new_stack_without_reusing_a_stale_process(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "scripts"
            source.mkdir()
            for name in ("doki_fixture_server.py", "doki_fixture_app.py", "doki_travel_fixture.py"):
                (source / name).write_bytes(b"old")
            with patch.object(server, "HERE", source), patch.object(server.local, "server_root", return_value=root):
                before = server.root_for("a" * 40)
                before.mkdir(parents=True)
                marker = before / "fixture.json"
                marker.write_bytes(b"existing-stack")
                (source / "doki_travel_fixture.py").write_bytes(b"new")
                after = server.root_for("a" * 40)
                self.assertNotEqual(before, after)
                self.assertEqual(server.root_for("a" * 40), after)
                self.assertEqual(marker.read_bytes(), b"existing-stack")
                self.assertFalse(after.exists())

    def test_missing_bundled_art_is_materialized_without_overwriting_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "backend/tests/fixtures/content/greystone.pack.json"
            source.parent.mkdir(parents=True)
            source.write_text(json.dumps({"manifest": {"assets": ["/assets/greystone/missing.png", "/assets/keep.png"]}}))
            public = root / "frontend/public"
            art = public / "assets/creator-placeholders/greystone-cover.jpeg"
            art.parent.mkdir(parents=True)
            art.write_bytes(b"bundled-art")
            keep = public / "assets/keep.png"
            keep.write_bytes(b"existing")
            result = prepare_assets(root)
            self.assertEqual(result["created"], ["/assets/greystone/missing.png"])
            self.assertEqual((public / "assets/greystone/missing.png").read_bytes(), b"bundled-art")
            self.assertEqual(keep.read_bytes(), b"existing")
            self.assertEqual(prepare_assets(root)["created"], [])

    def test_independent_handles_observe_each_others_writes(self):
        with tempfile.TemporaryDirectory() as root:
            a, b = FileObjects(root), FileObjects(root)
            a["packs/private/checkpoint.json"] = b"first"
            self.assertEqual(b["packs/private/checkpoint.json"], b"first")
            b["packs/private/checkpoint.json"] = b"second"
            self.assertEqual(a["packs/private/checkpoint.json"], b"second")
            self.assertEqual(list(a), ["packs/private/checkpoint.json"])
            self.assertEqual(len(a), 1)
            del b["packs/private/checkpoint.json"]
            self.assertIsNone(a.get("packs/private/checkpoint.json"))

    def test_parent_and_absolute_paths_cannot_escape_store(self):
        with tempfile.TemporaryDirectory() as root:
            objects = FileObjects(Path(root) / "objects")
            for name in ("../secret", str(Path(root) / "secret")):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    objects[name] = b"denied"
            self.assertFalse((Path(root) / "secret").exists())

    def test_missing_objects_have_mapping_semantics(self):
        with tempfile.TemporaryDirectory() as root:
            objects = FileObjects(root)
            self.assertNotIn("absent", objects)
            self.assertIsNone(objects.get("absent"))
            with self.assertRaises(KeyError):
                objects["absent"]


if __name__ == "__main__":
    unittest.main()
