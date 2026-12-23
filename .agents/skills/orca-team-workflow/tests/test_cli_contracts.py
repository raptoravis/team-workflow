"""CLI self-documentation contracts: dangerous look-alike entry points are labelled where the agent reads them (--help)."""

from __future__ import annotations

import unittest
from pathlib import Path

from wizard import build_parser

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class CliContracts(unittest.TestCase):
    def test_uninstall_mode_names_itself_and_points_to_worktree_cleanup(self):
        help_text = " ".join(build_parser().format_help().split())
        self.assertIn("cleanup UNINSTALLS the managed workflow", help_text)
        self.assertIn("cleanup_worktrees.py", help_text)
        self.assertTrue((SCRIPTS / "cleanup_worktrees.py").is_file())


if __name__ == "__main__":
    unittest.main()
