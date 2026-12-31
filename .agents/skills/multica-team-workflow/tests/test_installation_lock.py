import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(pathlib.Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
from installation_lock import installation_lock

ROOT = pathlib.Path(__file__).resolve().parents[1] / "scripts"


class InstallationLock(unittest.TestCase):
    def test_scheduled_check_waits_for_release_without_replaying_its_body(self):
        with tempfile.TemporaryDirectory() as home:
            first = installation_lock(home)
            first.__enter__()
            released = False
            def release(_delay):
                nonlocal released
                self.assertFalse(released)
                first.__exit__(None,None,None)
                released = True
            count = 0
            try:
                with patch("installation_lock.time.sleep", side_effect=release) as sleep:
                    with self.assertRaisesRegex(OSError,"body failed"):
                        with installation_lock(home,"watchdog",wait_for_release=True):
                            count += 1
                            raise OSError("body failed")
                    sleep.assert_called_once_with(1)
            finally:
                if not released:
                    first.__exit__(None,None,None)
            self.assertEqual(count,1)
            with installation_lock(home):
                pass

    def test_scheduled_lock_deadline_still_reports_contention(self):
        with tempfile.TemporaryDirectory() as home, installation_lock(home):
            with patch("installation_lock.time.monotonic",side_effect=[100,101,220]), \
                    patch("installation_lock.time.sleep") as sleep:
                with self.assertRaisesRegex(ValueError, "Another administrator operation"):
                    with installation_lock(home,"watchdog",wait_for_release=True):
                        self.fail("lock was still held")
                sleep.assert_called_once_with(1)

    def test_concurrent_process_is_rejected_and_release_allows_next_writer(self):
        with tempfile.TemporaryDirectory() as home:
            code = 'import sys; sys.path.insert(0,sys.argv[1]); from installation_lock import installation_lock;\nwith installation_lock(sys.argv[2]): print("acquired")'
            def child():
                return subprocess.run([sys.executable, "-c", code, str(ROOT), home], capture_output=True, text=True)
            with installation_lock(home):
                blocked = child()
                self.assertNotEqual(blocked.returncode, 0)
                self.assertIn("Another administrator operation", blocked.stderr)
            released = child()
            self.assertEqual(released.returncode, 0, released.stderr)

    def test_cleanup_and_bot_dispatch_respect_installation_lock(self):
        import argparse
        import bot_dispatch
        import cleanup
        with tempfile.TemporaryDirectory() as home:
            resolved = pathlib.Path(home).resolve()
            with installation_lock(resolved):
                with self.assertRaisesRegex(ValueError, "Another administrator operation"):
                    bot_dispatch.manage(resolved, pause=["qa"], apply=True)
                args = argparse.Namespace(state_dir=str(resolved), repo_dir=".", profile=None, apply=True)
                with self.assertRaisesRegex(ValueError, "Another administrator operation"):
                    cleanup.cleanup(args)


if __name__ == "__main__":
    unittest.main()
