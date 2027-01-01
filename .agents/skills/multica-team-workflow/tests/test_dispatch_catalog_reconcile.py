"""The deployed QA capabilities and the catalog guard must survive reconciliation together."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import feature_catalog
import instructions
import qa_paths


class DispatchCatalogReconcile(unittest.TestCase):
    def test_parallel_qa_capabilities_remain_explicit_and_scoped(self):
        for fid, pid, case, capability in (
            ("save-manager-resume-layout", "capacity-migration", "capacity-migration", "capacity_qa"),
            ("v3-official-reviewed-pack-actions", "historical-release", "historical-reviewed-release", "reviewed_history_qa"),
        ):
            with self.subTest(case=case):
                path = {"id": pid}
                self.assertEqual(qa_paths.supplemental_case(fid, path, []), case)
                self.assertIsNone(qa_paths.supplemental_case(fid, path, ["paid"]))
                worker = dict(isolated_qa=True, fixed_qa=True)
                self.assertFalse(qa_paths.supplemental_supported(worker, case))
                upgraded = dict(worker, **{capability: True})
                if case in {'capacity-migration', 'historical-reviewed-release', 'v3-room-identity'}:
                    self.assertFalse(qa_paths.supplemental_supported(upgraded, case))
                    upgraded['private_backend_qa'] = True
                self.assertTrue(qa_paths.supplemental_supported(upgraded, case))

    @with_handbook
    def test_qa_instructions_and_featurebot_guard_coexist(self):
        scope = dict(repository=qa_paths.DOKI[0], branch=qa_paths.DOKI[1])
        text = instructions.doki_qa_instructions(scope, Path.cwd(), Path(__file__).resolve().parents[1] / "scripts")
        for marker in (qa_paths.CAPACITY_MARKER, qa_paths.HISTORY_MARKER):
            self.assertIn(marker, text)
        self.assertIn("唯一写入入口 `.mtw/features/index.json`", instructions.template("multica-scanbot-catalog"))

    def test_old_catalog_writes_still_fail_before_any_git_mutation(self):
        config = dict(workspace="w", project="p", repository=qa_paths.DOKI[0], branch=qa_paths.DOKI[1])
        legacy = feature_catalog.legacy_catalog_path(config)
        for mode in ("allow", "split"):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(ValueError, "Invalid catalog publication grant"):
                    feature_catalog.check_publication("missing-worktree", config, legacy, mode, "0" * 40)
                with self.assertRaisesRegex(ValueError, "Invalid catalog publication grant"):
                    feature_catalog.validate_head_catalog("missing-worktree", config, legacy, mode)
