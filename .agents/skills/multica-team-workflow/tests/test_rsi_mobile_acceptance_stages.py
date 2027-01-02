"""The managed roles carry approved device sign-off across mobile handoffs."""
from pathlib import Path
import sys
import unittest

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(TESTS_DIR.parent / "scripts"))
import instructions  # noqa: E402


class MobileAcceptanceInstructionsTests(unittest.TestCase):
    def test_intake_preserves_confirmed_stages_and_requests_missing_decision(self):
        guide = instructions.template("multica-issuebot-intake")
        self.assertIn("合入前门禁", guide)
        self.assertIn("部署后真机签收", guide)
        self.assertIn("未获确认时记录待决项", guide)
        self.assertIn("已有外部工单不改正文", guide)

    def test_feature_preparation_keeps_only_approved_checks_in_post_merge(self):
        guide = instructions.worker_template("multica-devbot-fixer", "dev")
        self.assertIn("已明确同意后置的项目才填 post_merge", guide)
        self.assertIn("合入前所需环境填 resources", guide)

    def test_verify_tracks_post_deploy_signoff_without_replacing_gate_evidence(self):
        guide = instructions.worker_template("multica-verifybot-gatekeeper", "verify")
        self.assertIn("沿用当前工单已确认的 post_merge", guide)
        self.assertIn("部署 SHA/run、完整包及设备版本", guide)
        self.assertIn("模拟通过不能替代真机签收", guide)
        self.assertIn("合入前必测仍须通过", guide)


if __name__ == "__main__":
    unittest.main()
