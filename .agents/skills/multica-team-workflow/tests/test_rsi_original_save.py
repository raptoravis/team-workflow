import env_isolation  # noqa: F401
import copy
from pathlib import Path
import unittest
from unittest.mock import patch

import doki_original_save as probe


class OriginalSaveAuthorization(unittest.TestCase):
    def test_requires_live_original_claim_reviewed_tree_and_local_deployment(self):
        repo = Path.cwd().resolve()
        state = dict(workspace='ws', project='project', verify=['verify'], repo_dir=str(repo),
                     repository='github.com/raptoravis/dokiworlds', branch='dev')
        meta = dict(mtw_candidate='candidate', mtw_review_input='input:candidate',
                    mtw_reviewed='input:candidate', mtw_issue_workspace='{}')
        claim = dict(agent='verify', input='input:candidate')
        cand = dict(tree=probe.TREE, raw='candidate')
        version = dict(mode='local', deployed_sha='a' * 40)
        def git(_path, *args):
            return probe.TREE if args[0] == 'write-tree' else str(repo) if args[0] == 'rev-parse' else ''
        with patch.object(probe.server, 'installed_home', return_value=repo), \
             patch.object(probe.server, '_home_state', return_value=state), \
             patch.object(probe, 'verify_worker_claim', return_value=(dict(identifier='DOKI-321'), meta, claim, None, None)) as verify, \
             patch.object(probe, 'parse_candidate', return_value=cand), \
             patch.object(probe, 'scope_digest', return_value='scope'), \
             patch.object(probe, 'versions', return_value=version), \
             patch.object(probe.api, 'load', return_value=dict(daemon='daemon')), \
             patch.object(probe, 'workspace_policy', return_value={}), \
             patch.object(probe, 'validate_record', return_value=repo), \
             patch.object(probe, 'git', side_effect=git), \
             patch.dict(probe.os.environ, {}, clear=True):
            self.assertEqual(probe.authorize(probe.ISSUE, 'run', str(repo), 'a' * 40)['slot'], 2)
            self.assertTrue(verify.call_args.kwargs['forbid_result'])
            self.assertEqual(verify.call_args.kwargs['expected_run_id'], 'run')
            for target, field, value in [(cand, 'tree', 'b' * 40), (meta, 'mtw_pr', '1'),
                                          (claim, 'agent', 'other'), (version, 'mode', 'remote'),
                                          (meta, 'mtw_reviewed', 'different')]:
                with self.subTest(field=field), patch.dict(target, {field: value}):
                    with self.assertRaises(ValueError):
                        probe.authorize(probe.ISSUE, 'run', str(repo), 'a' * 40)
            with self.assertRaises(ValueError):
                probe.authorize('different-issue', 'run', str(repo), 'a' * 40)
            with self.assertRaises(ValueError):
                probe.authorize(probe.ISSUE, 'run', str(repo), 'b' * 40)

    def test_completed_or_mismatched_run_rejection_propagates(self):
        with patch.object(probe.server, 'installed_home', return_value=Path.cwd()), \
             patch.object(probe.server, '_home_state', return_value=dict(workspace='w', project='p')), \
             patch.object(probe, 'scope_digest', return_value='s'), \
             patch.object(probe, 'verify_worker_claim', side_effect=ValueError('run ended')), \
             patch.dict(probe.os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, 'run ended'):
                probe.authorize(probe.ISSUE, 'run', '.', 'a' * 40)
