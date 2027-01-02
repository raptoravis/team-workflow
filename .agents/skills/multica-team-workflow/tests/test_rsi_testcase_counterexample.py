"""Regression for the Testcasebot handoff guidance on reproducible failures."""

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS = TESTS_DIR.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import instructions  # noqa: E402


class TestcaseCounterexampleTests(unittest.TestCase):
    def test_rendered_testcase_role_checks_both_counterexample_paths(self):
        body = instructions.template("multica-testbot-suite")
        values = {key: key.lower() for key in instructions.TOKEN.findall(body)}
        rendered = instructions.render(body, dict(values, NODE="testcase"))
        guidance = next(
            (line for line in rendered.splitlines() if line.startswith("若验收要求生成样例失败可复现")),
            "",
        )

        self.assertIn("送审前", guidance)
        self.assertIn("合法样例意外抛错", guidance)
        self.assertIn("非法样例被错误接受", guidance)
        self.assertIn("失败输出能定位固定种子和样例标识", guidance)
        self.assertIn("保留原有异常类型、消息与异常链断言", guidance)
