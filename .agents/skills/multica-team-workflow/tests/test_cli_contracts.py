"""CLI self-documentation contracts: dangerous look-alike entry points are labelled where the agent reads them (--help)."""
import contextlib
import io
import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import wizard  # noqa: E402


class CliContracts(unittest.TestCase):
    def test_uninstall_mode_names_itself_and_points_to_worktree_cleanup(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            wizard.main(["--help"])
        self.assertEqual(stop.exception.code, 0)
        help_text = " ".join(out.getvalue().split())
        self.assertIn("cleanup UNINSTALLS the managed workflow", help_text)
        self.assertIn("cleanup_worktrees.py", help_text)
        self.assertTrue((SCRIPTS / "cleanup_worktrees.py").is_file())


if __name__ == "__main__":
    unittest.main()
