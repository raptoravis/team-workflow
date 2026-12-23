"""CLI self-documentation contracts: dangerous look-alike entry points are labelled where the agent reads them (--help)."""

from __future__ import annotations

import unittest
from pathlib import Path

from wizard import build_parser

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


class CliContracts(unittest.TestCase):
    def test_uninstall_mode_names_itself_and_points_to_worktree_cleanup(self):
        help_text = " ".join(build_parser().format_help().split())
        self.assertIn("cleanup UNINSTALLS the managed workflow", help_text)
        self.assertIn("cleanup_worktrees.py", help_text)
        self.assertTrue((SCRIPTS / "cleanup_worktrees.py").is_file())

    def test_skill_checks_cache_and_asks_cache_or_fresh_install_first(self):
        body = (ROOT / "SKILL.md").read_text(encoding="utf8")
        self.assertIn(".orca/cache/", body)
        self.assertIn("config.json", body)
        self.assertIn("cache", body)
        self.assertIn("全新安装", body)
        self.assertLess(body.index(".orca/cache/"), body.index('python "<技能目录>/scripts/wizard.py"'))


if __name__ == "__main__":
    unittest.main()
