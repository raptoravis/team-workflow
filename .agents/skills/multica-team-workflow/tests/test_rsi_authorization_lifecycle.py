"""Regression coverage for authorization lifecycle guidance before stage-one Verify."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions


class AuthorizationLifecycleInstructions(unittest.TestCase):
    def test_dev_and_review_check_regrant_when_existing_acceptance_requires_invalidation(self):
        roles = {
            "dev": "multica-devbot-fixer",
            "review": "multica-reviewbot-reviewer",
        }
        for role, template in roles.items():
            with self.subTest(role=role):
                body = instructions.worker_template(template, role)
                guidance = [line for line in body.splitlines() if line.startswith("若原验收要求撤权使")]
                self.assertEqual(len(guidance), 1)
                for step in (
                    "撤权使既有批准等持久结果失效",
                    "隔离夹具",
                    "撤权后不访问旧结果",
                    "向同一主体恢复原权限",
                    "旧结果仍不可用",
                    "重新完成原流程才可产生有效结果",
                ):
                    self.assertIn(step, guidance[0])
        self.assertIn("提审前覆盖", instructions.template(roles["dev"]))
        self.assertIn("批准前核对候选测试与实测证据", instructions.template(roles["review"]))

    def test_qa_and_verify_instructions_do_not_gain_a_separate_early_check(self):
        for role, template in (
            ("qa", "multica-qabot-runner"),
            ("verify", "multica-verifybot-gatekeeper"),
        ):
            with self.subTest(role=role):
                self.assertNotIn("若原验收要求撤权使", instructions.worker_template(template, role))


if __name__ == "__main__":
    unittest.main()
