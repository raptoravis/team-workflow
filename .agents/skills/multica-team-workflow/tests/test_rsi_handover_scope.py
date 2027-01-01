"""The handover fixture may only run against one SHA-pinned managed local deployment."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa as runner


class HandoverScope(unittest.TestCase):
    def test_rejects_missing_sha_and_mixed_paths_before_reading_deployment(self):
        with patch.object(runner, "versions") as versions:
            with self.assertRaisesRegex(ValueError, "requires the tested deployment SHA"):
                runner.execute(Path.cwd(), [runner.HANDOVER])
            with self.assertRaisesRegex(ValueError, "invalid selection"):
                runner.execute(Path.cwd(), [runner.HANDOVER, "guest-action-save"], expected_sha="a" * 40)
            versions.assert_not_called()

    def test_rejects_sha_drift_and_remote_deployment_before_creating_evidence(self):
        sha = "a" * 40
        with patch.object(runner, "versions", return_value={"deployed_sha": "b" * 40, "mode": "local"}):
            with self.assertRaisesRegex(ValueError, "version changed"):
                runner.execute(Path.cwd(), [runner.HANDOVER], expected_sha=sha)
        with patch.object(runner, "versions", return_value={"deployed_sha": sha, "mode": "remote"}):
            with self.assertRaisesRegex(ValueError, "managed local deployment"):
                runner.execute(Path.cwd(), [runner.HANDOVER], expected_sha=sha)


class HandoverInstructions(unittest.TestCase):
    @with_handbook
    def test_dev_qa_instructions_include_supplement_and_browser_requirement(self):
        from instructions import doki_qa_instructions

        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        guide = doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        self.assertIn("--case handover-with-cards --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("页面交互与控制台仍按原单验收", guide)

        self.assertEqual(doki_qa_instructions(dict(scope, branch="main"), "D:/repo", "D:/runtime"), "")
