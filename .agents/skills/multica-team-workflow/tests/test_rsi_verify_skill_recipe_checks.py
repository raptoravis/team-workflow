"""Surface recipe checks before Verify Skill maintenance candidates reach review."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import worker_context  # noqa: E402


class VerifySkillMaintenanceContextTests(unittest.TestCase):
    def context(self, role, description, metadata=None):
        metadata = metadata or {}
        item = dict(id="issue", identifier="T-1", title="Verify skill", description=description,
                    labels=[], metadata=metadata)
        claim = dict(ticket="ticket", role=role, state="assigned")
        args = SimpleNamespace(issue="issue", role=role, agent="worker",
                               workspace="workspace", project="project", scope="scope")
        cli = Mock()
        with patch.object(worker_context, "verify_worker_claim",
                          return_value=(item, metadata, claim, set(), "run")), patch(
            "execution_registry.can_observe", return_value=False
        ), patch("worktree_recovery.sweep", return_value=None):
            result = worker_context.context(cli, args)
        cli.assert_not_called()
        return result

    def test_maintenance_context_includes_route_and_selector_checks(self):
        description = "Existing acceptance criteria. " * 110 + "\nMTW_VERIFY_SKILL_MAINTAIN maintain"
        ctx = self.context("testcase", description)
        self.assertTrue(ctx["truncated"])
        checks = ctx["verify_skill_recipe_checks"]
        self.assertIn("HTTP 方法", checks[0])
        self.assertIn("路由", checks[0])
        self.assertIn("挂载前缀", checks[0])
        self.assertIn("--list", checks[1])
        self.assertIn("只列出预期用例", checks[1])

    def test_uses_existing_metadata_marker(self):
        ctx = self.context("testcase", "Maintenance", {"mtw_verify_skill_maintain": "1"})
        self.assertIn("verify_skill_recipe_checks", ctx)

    def test_ordinary_testcase_and_other_roles_keep_existing_context(self):
        for role, description in (
            ("testcase", "Add a regression test"),
            ("testcase", "Discuss MTW_VERIFY_SKILL_MAINTAIN maintain"),
            ("dev", "MTW_VERIFY_SKILL_MAINTAIN maintain"),
        ):
            with self.subTest(role=role, description=description):
                self.assertNotIn("verify_skill_recipe_checks", self.context(role, description))

