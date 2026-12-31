"""Immutable configuration publication and installed consumer behavior."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup
import dispatch_entry
import dispatch_snapshot as snapshots
import feishu_notify


class DispatchSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(dispatch_entry.api.workspace_id.set, dispatch_entry.api.workspace_id.get())
        self.addCleanup(dispatch_entry.api.profile.set, dispatch_entry.api.profile.get())
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / ".multica"
        self.old = {"workspace": "ws", "dispatcher_agent": "old", "profile": "private"}
        self.new = dict(self.old, dispatcher_agent="new")

    def test_preview_has_no_filesystem_side_effects(self):
        path = snapshots.config_path(self.home, self.old)
        self.assertTrue(path.is_absolute())
        self.assertFalse(self.home.exists())
        self.assertEqual(path, snapshots.config_path(self.home, dict(reversed(list(self.old.items())))))

    def test_publishing_changed_config_preserves_queued_command_bytes(self):
        old = snapshots.write_config(self.home, self.old)
        before, modified = old.read_bytes(), old.stat().st_mtime_ns
        shared = self.home / "dispatch-config.json"
        shared.write_bytes(b"historical legacy dependency")
        new = snapshots.write_config(self.home, self.new)
        self.assertNotEqual(old, new)
        self.assertEqual(snapshots.write_config(self.home, self.old), old)
        self.assertEqual((old.read_bytes(), old.stat().st_mtime_ns), (before, modified))
        self.assertEqual(shared.read_bytes(), b"historical legacy dependency")
        # Commands already queued with an absolute file argument keep their input.
        command = [sys.executable, "-c", "import json,sys; print(json.load(open(sys.argv[1]))['dispatcher_agent'])"]
        for path, expected in ((old, "old"), (new, "new")):
            result = subprocess.run([*command, str(path)], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), expected)
        self.assertEqual(snapshots.read_config(self.home, {"embedded": self.new}), self.new)

    def test_tampered_snapshot_is_never_overwritten_or_read(self):
        path = snapshots.write_config(self.home, self.old)
        path.write_text("{}", encoding="utf-8")
        for action in (lambda: snapshots.write_config(self.home, self.old),
                       lambda: snapshots.read_config(self.home, {"embedded": self.old}),
                       lambda: snapshots.config_home(path)):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_missing_snapshot_requests_full_update_without_shared_fallback(self):
        self.home.mkdir()
        (self.home / "dispatch-config.json").write_text(json.dumps(self.old), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "full update"):
            snapshots.read_config(self.home, {"embedded": self.old})
        self.assertFalse((self.home / snapshots.DIRECTORY).exists())

    def test_symlinked_snapshot_is_rejected(self):
        path = snapshots.config_path(self.home, self.old)
        path.parent.mkdir(parents=True)
        target = self.root / "target.json"
        target.write_text(json.dumps(self.old), encoding="utf-8")
        try:
            path.symlink_to(target)
        except OSError as error:
            self.skipTest(f"Symlinks unavailable: {error}")
        with self.assertRaises(ValueError):
            snapshots.write_config(self.home, self.old)
        with self.assertRaises(ValueError):
            snapshots.read_config(self.home, {"embedded": self.old})

    def test_hardlinked_snapshot_is_rejected(self):
        path = snapshots.write_config(self.home, self.old)
        os.link(path, self.root / "alias.json")
        with self.assertRaises(ValueError):
            snapshots.read_config(self.home, {"embedded": self.old})

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_junction_snapshot_directory_is_rejected(self):
        self.home.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        junction = self.home / snapshots.DIRECTORY
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                       capture_output=True, check=True)
        self.addCleanup(junction.rmdir)
        with self.assertRaises(ValueError):
            snapshots.write_config(self.home, self.old)
        self.assertEqual(list(outside.iterdir()), [])

    def test_noncanonical_escape_is_rejected(self):
        snapshots.write_config(self.home, self.old)
        with self.assertRaises(ValueError):
            snapshots.write_config(self.home / ".." / ".multica", self.old)

    def test_dispatch_entry_passes_current_snapshot_not_historical_shared_file(self):
        snapshots.write_config(self.home, self.old)
        path = snapshots.write_config(self.home, self.new)
        state = {"workspace": "ws", "embedded": self.new}
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf-8")
        (self.home / "dispatch-config.json").write_text(json.dumps(self.old), encoding="utf-8")
        observed = []

        def dispatch(argv):
            selected = Path(argv[argv.index("--config-file") + 1])
            observed.append((selected, json.loads(selected.read_text(encoding="utf-8"))))
            return 0

        with (patch.object(dispatch_entry, "installed_home", return_value=self.home),
              patch.object(dispatch_entry, "route", return_value=["dev", "scope"]),
              patch.object(dispatch_entry, "dispatch", side_effect=dispatch)):
            self.assertEqual(dispatch_entry.main(), 0)
        self.assertEqual(observed, [(path, self.new)])

    def test_dispatch_entry_does_not_start_without_snapshot(self):
        self.home.mkdir()
        (self.home / "native.json").write_text(json.dumps({"embedded": self.old}), encoding="utf-8")
        with (patch.object(dispatch_entry, "installed_home", return_value=self.home),
              patch.object(dispatch_entry, "dispatch") as dispatch,
              contextlib.redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(dispatch_entry.main(), 1)
        dispatch.assert_not_called()
        self.assertIn("full update", errors.getvalue())

    def test_feishu_context_uses_metadata_not_historical_shared_file(self):
        self.home.mkdir()
        (self.home / "dispatch-config.json").write_text("not valid JSON", encoding="utf-8")
        self.assertEqual(feishu_notify._load_native_context(self.home), {})
        state = {"workspace": "ws", "embedded": self.new}
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(feishu_notify._load_native_context(self.home), state)

    def test_cleanup_validates_snapshots_and_preserves_unknown_files(self):
        path = snapshots.write_config(self.home, self.old)
        self.assertEqual(cleanup.safe_home(self.home, self.root / "repo"), self.home)
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            cleanup.safe_home(self.home, self.root / "repo")
        self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
