"""Regression tests ensuring Verifybot executes repo verify_skill isolated steps when task_recipes is empty."""

import json
import sys
import tempfile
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
import isolated_qa as iq  # noqa: E402
import test_native_verify as vf  # noqa: E402


class VerifySkillEmptyTaskRecipesTests(unittest.TestCase):
    def test_verify_instructions_distinguish_verify_skill_isolation_from_task_recipes(self):
        role = instructions.template("multica-verifybot-gatekeeper")
        full = instructions.worker_template("multica-verifybot-gatekeeper", "verify")

        self.assertLess(len(role), 4500)
        self.assertNotIn("DOKI-626", role)
        for required in (
            ".mtw/verify/SKILL.md",
            "零 .env/合成账号/临时目录隔离步骤",
            "task_recipes 为空时可直接执行",
            "禁触实站/真号/凭据",
            "勿因此报 human",
            "真号 QA 槽位或私稿桥接等专项",
            "task_recipes",
            "禁按标题/正文/旧评自选",
            "不授额外权限",
            "标准检查",
        ):
            self.assertIn(required, role)
        self.assertIn("task_recipes 为空时可直接执行", full)
        self.assertIn("禁触实站/真号/凭据", full)

    def test_stage1_preflight_surfaces_valid_verify_skill_alongside_empty_task_recipes(self):
        fixture = vf.NativeVerifyTests()
        with tempfile.TemporaryDirectory() as tmp:
            io = vf.FakeVerifyIO(tmp)
            fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket="500.n5.verify." + vf.VER_ID)
            wt = Path(io.worktree)
            vdir = wt / ".mtw" / "verify"
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "SKILL.md").write_text(
                "---\n"
                "name: verify-dokiworlds\n"
                "description: Isolated zero-dotenv local verification playbook.\n"
                "---\n\n"
                "## Launch\nRun isolated local stack.\n\n"
                "## Doctor\nCheck local health.\n\n"
                "## Drive\nDrive synthetic accounts on local loopback.\n\n"
                "## Evidence\nWrite out-of-tree evidence.\n\n"
                "## Cleanup\nStop PIDs and delete temp state.\n",
                encoding="utf-8",
            )
            (vdir / "manifest.json").write_text(
                json.dumps({
                    "format": "mtw-verify-skill-v1",
                    "name": "verify-dokiworlds",
                    "last_verified_sha": "a" * 40,
                    "surface": ["web"],
                }),
                encoding="utf-8",
            )

            worker = fixture._make_verifier(io)
            worker.repository = iq.DOKI
            worker.branch = "dev"
            res = worker.preflight()
            self.assertEqual(res["status"], "ready")
            self.assertEqual(res["outcome"], "ready")
            self.assertEqual(res["task_recipes"], [])
            self.assertEqual(res["verify_skill"]["path"], ".mtw/verify/SKILL.md")
            self.assertEqual(res["verify_skill"]["name"], "verify-dokiworlds")
            self.assertTrue(res["verify_skill"]["valid"])

            # Stale ownership must still gate both verify_skill and task_recipes.
            io.issues[vf.ISSUE_ID]["assignee_id"] = "other-agent"
            blocked = worker.preflight()
            self.assertEqual(blocked["status"], "blocked")
            self.assertNotIn("task_recipes", blocked)
            self.assertNotIn("verify_skill", blocked)


if __name__ == "__main__":
    unittest.main()
