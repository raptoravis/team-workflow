import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa


class CreatorRecoverySelection(unittest.TestCase):
    def test_requires_exact_reviewed_tree_and_single_case(self):
        case = ["--case", "doki-315-creator-recovery"]
        base = ["isolated_qa.py", "--repo-dir", ".", *case]
        pin = ["--expected-sha", isolated_qa.DOKI_315_TREE]
        with patch.object(isolated_qa, "creator_recovery") as run:
            for extra in ([], ["--expected-sha", "0" * 40], [*pin, "--case", "billing"]):
                with self.subTest(extra=extra), patch.object(sys, "argv", base + extra):
                    self.assertEqual(isolated_qa.main(), 1)
            run.assert_not_called()
            run.return_value = {"passed": True}
            with patch.object(sys, "argv", base + pin):
                self.assertEqual(isolated_qa.main(), 0)
            run.assert_called_once_with(Path.cwd().resolve())
