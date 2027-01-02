"""Contract for validating verification-skill recipes before handoff."""

import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import instructions  # noqa: E402


class VerifySkillRecipeHandoffTests(unittest.TestCase):
    def test_maintenance_recipes_need_assertion_evidence_before_review(self):
        worker = instructions.worker_template("multica-testbot-suite", "testcase")
        maintenance = worker.split("若工单正文含 MTW_VERIFY_SKILL_MAINTAIN", 1)[1]
        before_review = maintenance.split("并送 Review", 1)[0]

        for requirement in (
            "在同一实测基线逐项执行新增或改写的验证配方",
            "确认每条原定断言均实际执行且通过",
            "既有测试因旧选择器或夹具失败",
            "保留原失败证据",
            "改用隔离环境中覆盖全部原定断言的可复跑配方",
            "提审时附配方结果及树外证据",
            "Live Pass",
            "仅允许修改 `.mtw/verify/**`",
            "validate --strict",
        ):
            with self.subTest(requirement=requirement):
                self.assertIn(requirement, before_review)
