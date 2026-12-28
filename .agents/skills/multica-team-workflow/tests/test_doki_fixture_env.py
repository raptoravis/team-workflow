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


class SharedFixtureObjectsTests(unittest.TestCase):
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
