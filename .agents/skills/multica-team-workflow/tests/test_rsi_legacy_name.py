"""Legacy-name dispatch and isolation contracts."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa
import qa_paths


class LegacyNameIsolation(unittest.TestCase):
    def test_dispatch_requires_exact_path_and_fixed_runner(self):
        feature = "character-creation-avatar-upgrade"
        path = {"id": "legacy-name"}
        self.assertEqual(qa_paths.isolated_case(feature, path, []), "legacy-name")
        self.assertIsNone(qa_paths.isolated_case(feature, {"id": "custom-name"}, []))
        self.assertIsNone(qa_paths.isolated_case(feature, path, ["paid"]))
        self.assertFalse(qa_paths.runner_supported({"isolated_qa": True}, "legacy-name"))
        self.assertTrue(qa_paths.runner_supported({"isolated_qa": True, "fixed_qa": True}, "legacy-name"))

    def test_runner_rejects_unpinned_remote_and_mixed_cases(self):
        case = isolated_qa.LEGACY_NAME
        sha = "a" * 40
        for mode, pin, cases in (
            ("local", None, [case]),
            ("remote", sha, [case]),
            ("local", sha, [case, "journey"]),
        ):
            with self.subTest(mode=mode, pin=pin, cases=cases):
                with patch.object(isolated_qa, "versions", return_value={"deployed_sha": sha, "mode": mode}):
                    with self.assertRaisesRegex(ValueError, "fixed paths require one case"):
                        isolated_qa.execute(Path.cwd(), cases, expected_sha=pin)
