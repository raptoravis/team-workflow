"""Managed intake uses the receipt emitted by finalize."""
from pathlib import Path
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import instructions  # noqa: E402


class IntakeReceiptInstructionsTests(unittest.TestCase):
    def test_successful_managed_finalize_posts_only_the_fixed_receipt(self):
        guide = instructions.template("multica-issuebot-intake")
        self.assertIn('受管交接 finalize 返回 status="done" 后', guide)
        self.assertIn("禁止另发工单评论", guide)
        self.assertIn("--resume-ref REF 补交结果", guide)
        self.assertIn("报编号和链接", guide)


if __name__ == "__main__":
    unittest.main()
