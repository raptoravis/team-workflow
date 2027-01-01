"""Regression checks for legacy-name QA instructions and dispatch contract."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa
import qa_paths


class LegacyNameGuidanceContract(unittest.TestCase):
    @with_handbook
    def test_doki_qa_instructions_specify_legacy_name_contract(self):
        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        text = instructions.doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        for expected in (
            "legacy-name",
            "character-creation-avatar-upgrade / legacy-name",
            "test_legacy_avatar_home",
            "HomeTab",
            "component_cases=1",
            "home_http",
            "勿再报 wait_fixture",
        ):
            self.assertIn(expected, text)
        self.assertEqual(
            instructions.doki_qa_instructions(dict(scope, branch="main"), "D:/repo", "D:/runtime"),
            "",
        )

    def test_legacy_name_dispatch_and_scope_stay_bound_to_fixed_runner(self):
        fid, path_id = isolated_qa.SCOPE[isolated_qa.LEGACY_NAME]
        self.assertEqual((fid, path_id), ("character-creation-avatar-upgrade", "legacy-name"))
        self.assertIn("legacy-name", qa_paths.FIXED_RUNNERS)
        path = {"id": path_id, "profile": "gameplay", "requires": []}
        self.assertEqual(qa_paths.isolated_case(fid, path, []), "legacy-name")
        self.assertEqual(qa_paths.execution_gap(fid, path, [], False), ["isolated_qa:legacy-name"])
        self.assertEqual(qa_paths.execution_gap(fid, path, [], True), [])
