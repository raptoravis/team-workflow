import base64
import hashlib
import json
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import env_isolation  # noqa: E402,F401
import doki_local_server as server


class MobileFeedFixtureTests(unittest.TestCase):
    def test_fixture_has_valid_digests_and_isolated_catalog_and_database(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve() / server.MOBILE_FIXTURE_ROOT
            sha = "a" * 40
            snapshot = root / "snapshots" / sha
            snapshot.mkdir(parents=True)
            args, env = server._mobile_fixture_backend(root, snapshot, sha, {})
            _, second_env = server._mobile_fixture_backend(root, snapshot, sha, {})
            catalog = Path(env["MTW_SYNTHETIC_MOBILE_CATALOG"])
            second_catalog = Path(second_env["MTW_SYNTHETIC_MOBILE_CATALOG"])
            self.assertEqual(args[0], "-c")
            self.assertIn("mobile_works.ROOT", args[1])
            self.assertNotEqual(catalog, second_catalog)
            self.assertEqual(catalog.parent.parent, snapshot)
            self.assertEqual(env["DATABASE_URL"], "sqlite:///" + (catalog.parent / "game.db").as_posix())
            self.assertEqual(env["APP_ENV"], "dev")
            self.assertEqual(env["DOKI_DEPLOYED_SERVICE"], "0")
            index = json.loads((catalog / "catalog.json").read_bytes())
            work, = index
            release = catalog / work / index[work]["active"]
            manifest = json.loads((release / "manifest.json").read_bytes())
            self.assertEqual(manifest["id"], work)
            self.assertEqual(manifest["surfaces"], ["mobile-home"])
            for name, digest in manifest["files"].items():
                self.assertEqual(hashlib.sha256((release / name).read_bytes()).hexdigest(), digest)
            script = (release / "index.html").read_bytes().split(b"<script>")[1].split(b"</script>")[0]
            self.assertEqual(manifest["scripts"], [
                "sha256-" + base64.b64encode(hashlib.sha256(script).digest()).decode("ascii"),
            ])

    def test_fixture_refuses_snapshot_outside_its_sha(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            with self.assertRaisesRegex(ValueError, "managed SHA snapshot"):
                server._mobile_fixture_backend(root, root, "a" * 40, {})
            self.assertEqual(list(root.iterdir()), [])

    def test_fixture_ensure_and_release_use_same_separate_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(server, "server_root", return_value=root), \
                    patch.object(server, "ensure", return_value={}) as ensure, \
                    patch.object(server, "release", return_value=True) as release:
                self.assertEqual(server.main([
                    "ensure", "--repo", str(root), "--sha", "a" * 40, "--mobile-feed-fixture",
                ]), 0)
                self.assertEqual(server.main(["release", "--lease", "lease", "--mobile-feed-fixture"]), 0)
                self.assertEqual(ensure.call_args.kwargs["root_override"], root / server.MOBILE_FIXTURE_ROOT)
                self.assertEqual(release.call_args.kwargs["root_override"], root / server.MOBILE_FIXTURE_ROOT)
                self.assertEqual(server.main([
                    "ensure", "--repo", str(root), "--sha", "a" * 40,
                    "--mobile-feed-fixture", "--sandbox-reload-lease",
                ]), 1)
                ensure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
