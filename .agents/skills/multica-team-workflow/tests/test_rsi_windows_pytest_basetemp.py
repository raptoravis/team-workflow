"""Check the Windows pytest preflight guidance in the live Dev role body."""

import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

import instructions


class WindowsPytestBasetempTests(unittest.TestCase):
    def test_dev_worker_provides_short_isolated_basetemp_before_standard_gate(self):
        body = instructions.worker_template("multica-devbot-fixer", "dev")
        guidance = next(
            (line for line in body.splitlines() if "Windows 上定向运行 pytest" in line),
            "",
        )
        self.assertIn('--basetemp "<短路径>"', guidance)
        self.assertIn("本次调用独占", guidance)
        self.assertIn("保留原用例和断言", guidance)
        self.assertLess(
            body.index(guidance),
            body.index("定向自测后用 dev_checks.py 跑标准门禁"),
        )

    def test_review_worker_does_not_receive_dev_pytest_self_test_instructions(self):
        body = instructions.worker_template("multica-reviewbot-reviewer", "review")
        self.assertNotIn("Windows 上定向运行 pytest", body)


if __name__ == "__main__":
    unittest.main()
