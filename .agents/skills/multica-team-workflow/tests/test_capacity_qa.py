from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import qa_paths
import isolated_qa
from test_qa_paths import catalog, dispatch, path


class CapacityQA(unittest.TestCase):
    def test_d20_browser_fixture_is_scoped_and_upgrade_gated(self):
        io = catalog([path('d20-formula-check')], version=2, fid='v3-opening-setup-d20-worldbook')
        io.agents[0]['instructions'] += '\n' + qa_paths.ISOLATED_MARKER + '\n' + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.D20_MARKER
        self.assertGreater(dispatch(io)['dispatched'], 0)
        self.assertIsNone(qa_paths.supplemental_case('v3-opening-setup-d20-worldbook', path('d20-formula-check'), ['paid']))

    def test_capacity_suite_requires_upgraded_worker(self):
        fid = 'save-manager-resume-layout'
        focus = path('capacity-migration')
        io = catalog([focus], version=2, fid=fid)
        io.agents[0]['instructions'] += '\n' + qa_paths.ISOLATED_MARKER + '\n' + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.CAPACITY_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.MATRIX_DEPS_MARKER
        self.assertGreater(dispatch(io)['dispatched'], 0)

    def test_historical_suite_requires_scoped_upgrade(self):
        fid = 'v3-official-reviewed-pack-actions'
        focus = path('historical-release')
        io = catalog([focus], version=2, fid=fid)
        io.agents[0]['instructions'] += '\n' + qa_paths.ISOLATED_MARKER + '\n' + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.HISTORY_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.MATRIX_DEPS_MARKER
        self.assertGreater(dispatch(io)['dispatched'], 0)
        self.assertEqual(len(set(isolated_qa.HISTORY_CASES)), 10)
        self.assertIsNone(qa_paths.supplemental_case(fid, path('historical-release'), ['admin']))

    def test_room_identity_matrix_is_scoped_and_upgrade_gated(self):
        fid = 'creator-deck-editor-draft-recovery'
        io = catalog([path('v3-recompile-room-identity')], version=2, fid=fid)
        io.agents[0]['instructions'] += '\n' + qa_paths.ISOLATED_MARKER + '\n' + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.ROOM_MARKER
        self.assertEqual(dispatch(io)['dispatched'], 0)
        io.agents[0]['instructions'] += '\n' + qa_paths.MATRIX_DEPS_MARKER
        self.assertGreater(dispatch(io)['dispatched'], 0)
        self.assertEqual(len(isolated_qa.ROOM_CASES), 2)
        self.assertIsNone(qa_paths.supplemental_case(fid, path('v3-recompile-room-identity'), ['admin']))

    def test_matrix_is_exact_and_does_not_grant_other_paths(self):
        self.assertEqual(len(isolated_qa.CAPACITY_CASES), 4)
        self.assertEqual(len(set(isolated_qa.CAPACITY_CASES)), 4)
        self.assertIsNone(qa_paths.supplemental_case('save-manager-resume-layout', path('resume-layout'), []))
        self.assertIsNone(qa_paths.supplemental_case('save-manager-resume-layout', path('capacity-migration'), ['paid']))
        self.assertFalse(qa_paths.supplemental_supported({'isolated_qa': True, 'fixed_qa': True}, 'capacity-migration'))


if __name__ == '__main__':
    unittest.main()
