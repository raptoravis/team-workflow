import io
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

import env_isolation  # noqa: F401
import qa_samples
import isolated_guard
import isolated_qa as runner


class GuestPreviewWindows(unittest.TestCase):
    def test_backend_selects_fixture_inside_the_snapshot_before_imports(self):
        with TemporaryDirectory() as tmp:
            src = Path(tmp).resolve() / "evaluate-scenario" / "run-test" / "src"
            fixture = src / "backend/tests/fixtures/content"
            fixture.mkdir(parents=True)
            path = sys.path[:]

            def check_guard(root, *, loopback):
                self.assertEqual(root, src.parent)
                self.assertTrue(loopback)
                self.assertEqual(runner.os.environ["PACK_FIXTURE_DIR"], str(fixture))
                raise RuntimeError("stop before application import")

            with patch.dict(runner.os.environ, {"PACK_FIXTURE_DIR": "outside-snapshot"}), \
                    patch.object(sys, "path", path), patch.object(sys, "dont_write_bytecode"), \
                    patch.object(isolated_guard, "install", side_effect=check_guard):
                with self.assertRaisesRegex(RuntimeError, "stop before application import"):
                    runner.serve_guest_preview(src)

    @qa_samples.with_samples
    def test_browser_resolves_dependencies_without_linking_or_changing_backend_environment(self):
        src = Path.cwd() / "src"
        modules = Path.cwd() / "existing-node-modules"
        backend = MagicMock()
        backend.stdout = io.BytesIO(b'MTW_GREYSTONE [1234, "npc_fixture"]\n')
        backend.poll.return_value = None
        socket = MagicMock()
        socket.__enter__.return_value.connect_ex.return_value = 0
        row = {}
        with patch.object(runner.subprocess, "Popen", return_value=backend) as launch, \
                patch.object(runner.socket, "socket", return_value=socket), \
                patch.object(runner, "_stop_process_tree") as stop, \
                patch.object(runner, "run", return_value=subprocess.CompletedProcess(
                    [], 0, b'{"same_revision": true}\n')) as browser:
            result = runner.run_guest_preview(src, sys.executable, {}, modules, row)
        self.assertEqual(result, {"browser": {"same_revision": True}})
        self.assertNotIn("NODE_PATH", launch.call_args.kwargs["env"])
        args, cwd, env = browser.call_args.args
        self.assertEqual(args[-2:], ["http://127.0.0.1:1234", "npc_fixture"])
        self.assertEqual(cwd, src / "frontend")
        self.assertEqual(env["NODE_PATH"], str(modules.resolve()))
        self.assertEqual(row["phase"], "guest-preview-browser-http")
        stop.assert_called_once_with(backend)
        self.assertTrue(backend.stdout.closed)
