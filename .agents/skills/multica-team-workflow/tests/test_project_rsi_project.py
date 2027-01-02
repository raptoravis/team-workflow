"""Business repairs keep the registered Issue worktree, ownership and delivery stages."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_rsi_project as project
from issue_workspace import workspace_names, workspace_policy
from native_contract import scope_digest
from project_rsi_worktrees import git


class OriginalWorktree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.repo = root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.name', 'RSI tests')
        git(self.repo, 'config', 'user.email', 'rsi@example.invalid')
        git(self.repo, 'remote', 'add', 'origin', 'https://github.com/example/business.git')
        (self.repo / 'app.py').write_text('VALUE = 1\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        self.state = dict(repository='github.com/example/business', branch='main', workflow_version=3,
                          workspace='ws', project='p', owner='owner', control_issue='ctrl',
                          repo_dir=str(self.repo), worktree_root=str(root / 'managed'))
        self.item = dict(id='00000000-0000-4000-8000-000000000001', identifier='APP-1',
                         title='Fix issue', workspace_id='ws', project_id='p', status='todo',
                         assignee_id=None, blocked_count=0, labels=[], metadata={})
        scope = scope_digest(self.state)
        common = git(self.repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        policy = workspace_policy(self.repo, self.state, common)
        names = workspace_names(self.item, slug='fix-issue')
        self.path = Path(policy['root']) / names['directory']
        self.path.parent.mkdir(parents=True)
        git(self.repo, 'worktree', 'add', '-b', names['branch'], str(self.path), 'main')
        record = dict(version=1, issue=self.item['id'], scope=scope, path=str(self.path),
                      common_dir=common, branch=names['branch'], state='ready', daemon_id='daemon',
                      dev_runtime_id='runtime', base_sha=git(self.repo, 'rev-parse', 'HEAD'))
        self.item['metadata'].update(mtw_native_scope=scope, mtw_ticket='ticket', mtw_consumed='ticket',
            mtw_native_claim=json.dumps(dict(role='dev', ticket='ticket', run_id='run')),
            mtw_issue_workspace=json.dumps(record))
        self.binding = dict(project_repairs=True, daemon='daemon')
        self.runs = [dict(id='run', status='completed')]
        self.key = 'a' * 32
        self.writes = []

    def api(self, *args):
        if args[:2] == ('runtime', 'list'):
            return [dict(id='runtime', owner_id='owner', daemon_id='daemon')]
        if args[:2] == ('issue', 'get'):
            return copy.deepcopy(self.item)
        if args[:2] == ('issue', 'runs'):
            return self.runs
        self.writes.append(args)
        if args[:3] == ('issue', 'metadata', 'set'):
            self.item['metadata'][args[args.index('--key') + 1]] = args[args.index('--value') + 1]
        elif args[:3] == ('issue', 'metadata', 'delete'):
            self.item['metadata'].pop(args[-1], None)
        else:
            raise AssertionError(args)

    def reserve(self):
        return project.reserve(self.state, self.binding, self.item, self.key, self.api, lambda: None, lambda _: None)

    def test_uses_the_existing_registered_worktree_and_preserves_prior_changes(self):
        (self.path / 'app.py').write_text('VALUE = 2\n')
        before = self.reserve()
        self.assertEqual(before['path'], str(self.path))
        self.assertEqual((self.path / 'app.py').read_text(), 'VALUE = 2\n')
        (self.path / 'app.py').write_text('VALUE = 3\n')
        (self.path / 'tests').mkdir()
        (self.path / 'tests/test_repair.py').write_text('assert True\n')
        case = dict(issue=self.item['id'], packet=dict(project_worktree=before))
        _, actual, changed = project.inspect(self.state, self.binding, case, self.key, self.api)
        self.assertEqual(actual, self.path)
        self.assertEqual(changed, ['app.py', 'tests/test_repair.py'])
        self.assertEqual(git(self.repo, 'show', 'HEAD:app.py'), 'VALUE = 1')
        self.assertTrue(project.pending(self.item, scope_digest(self.state)))
        self.assertEqual(len(self.writes), 1)

    def test_business_patch_requeues_for_original_acceptance_without_committing(self):
        import project_rsi_cases as cases
        (self.path / 'app.py').write_text('VALUE = 2\n')
        before = self.reserve()
        case = dict(issue=self.item['id'], packet=dict(project_worktree=before))
        case_root = self.repo.parent / 'project-rsi-cases' / self.key
        case_root.mkdir(parents=True)
        import hashlib
        (case_root / 'project-patch.json').write_text(json.dumps([dict(path='app.py', before_sha256=hashlib.sha256((self.path/'app.py').read_bytes()).hexdigest(), content='VALUE = 3\n'), dict(path='tests/test_regression.py', before_sha256=None, content='assert True\n')]))
        with patch('project_rsi.control', return_value=({}, None)):
            project.handoff(self.repo.parent, self.state, self.binding, case, self.key, self.api, lambda: None)
        self.assertEqual(case['application'], 'project_retest_queued')
        self.assertNotEqual(self.item['status'], 'done')
        self.assertEqual(git(self.path, 'rev-parse', 'HEAD'), before['head'])
        self.item['status'] = 'done'  # Only the original delivery pipeline reports completion.
        case['status'] = 'diagnosed'
        from datetime import datetime, timezone
        cases.followup(self.repo.parent, self.state, self.api, dict(cases={self.key: case}), datetime.now(timezone.utc))
        self.assertEqual(case['outcome']['status'], 'closed')

    def test_dispatcher_respects_the_reservation_before_signing_a_new_ticket(self):
        from test_qa_paths import catalog, dispatch, path, sessions
        io = catalog([path()])
        dispatch(io)
        item, = sessions(io)
        meta = item['metadata'];ticket = meta['mtw_ticket']
        item.update(status='todo', assignee_id=None)
        io.runs[item['id']][0]['status'] = 'completed'
        meta.update(mtw_result=ticket + ':wait_fixture', mtw_consumed=ticket,
                    mtw_qa_retry=json.dumps(dict(ticket=ticket, count=1, reason='wait_fixture', retry_at=1)))
        meta[project.HOLD] = json.dumps(dict(scope=io.scope, issue=item['id'], ticket=ticket, case=self.key))
        self.assertEqual(dispatch(io)['dispatched'], 0)
        self.assertEqual(meta['mtw_ticket'], ticket)
        meta.pop(project.HOLD)
        self.assertEqual(dispatch(io)['dispatched'], 1)

    def test_proposal_checks_every_path_and_version_before_writing(self):
        import hashlib
        root = self.repo.parent / 'proposal'
        root.mkdir()
        body = (self.path / 'app.py').read_bytes()
        row = dict(path='app.py', before_sha256=hashlib.sha256(body).hexdigest(), content='VALUE = 9\n')
        for other in ['../outside.py', '.github/workflows/build.yml', 'app.py:hidden']:
            (root / 'project-patch.json').write_text(json.dumps([row, dict(path=other, before_sha256=None, content='x=1')]))
            with self.subTest(path=other), self.assertRaises(ValueError):
                project.apply_proposal(root, self.path, lambda: None)
            self.assertEqual((self.path / 'app.py').read_bytes(), body)
        (root / 'project-patch.json').write_text(json.dumps([dict(row, before_sha256='a'*64)]))
        with self.assertRaisesRegex(ValueError, '并发修改'):
            project.apply_proposal(root, self.path, lambda: None)
        self.assertEqual((self.path / 'app.py').read_bytes(), body)

    def test_active_run_decision_delivery_and_disabled_permission_prevent_writes(self):
        changes = [dict(mtw_human_action='decision'), dict(mtw_pr='3'), dict(mtw_consumed='old')]
        original = copy.deepcopy(self.item['metadata'])
        for change in changes:
            with self.subTest(patch=change):
                self.item['metadata'] = original | change
                with self.assertRaises(ValueError):
                    self.reserve()
        self.item['metadata'] = original
        self.runs[0]['status'] = 'running'
        with self.assertRaisesRegex(ValueError, '在途'):
            self.reserve()
        self.runs[0]['status'] = 'completed'
        self.binding['project_repairs'] = False
        with self.assertRaisesRegex(ValueError, '授权'):
            self.reserve()
        self.assertFalse(self.writes)

    def test_head_index_or_workspace_replacement_is_rejected(self):
        before = self.reserve()
        case = dict(issue=self.item['id'], packet=dict(project_worktree=before))
        (self.path / 'app.py').write_text('VALUE = 2\n')
        git(self.path, 'add', 'app.py')
        with self.assertRaisesRegex(ValueError, '暂存区'):
            project.inspect(self.state, self.binding, case, self.key, self.api)

    def test_hold_is_released_only_after_actual_rsi_run_terminates(self):
        before = self.reserve()
        case = dict(issue=self.item['id'], analysis_run='rsi', packet=dict(project_worktree=before))
        data = dict(cases={self.key: case})
        project.release(self.state, data, [dict(id='rsi', status='running')], self.api, lambda: None)
        self.assertIn(project.HOLD, self.item['metadata'])
        project.release(self.state, data, [dict(id='rsi', status='completed')], self.api, lambda: None)
        self.assertNotIn(project.HOLD, self.item['metadata'])
        self.assertTrue(self.path.exists())

    def test_prepared_patch_waits_through_pause_but_revocation_releases_hold(self):
        before = self.reserve()
        case = dict(issue=self.item['id'], analysis_run='rsi', status='waiting', project_patch_ready=True,
                    packet=dict(project_worktree=before))
        data = dict(cases={self.key: case});runs = [dict(id='rsi', status='completed')]
        project.release(self.state, data, runs, self.api, lambda: None, binding=self.binding)
        self.assertIn(project.HOLD, self.item['metadata'])
        project.release(self.state, data, runs, self.api, lambda: None, binding=dict(project_repairs=False))
        self.assertNotIn(project.HOLD, self.item['metadata'])

    def test_credentials_or_delivery_settings_are_not_business_patch_inputs(self):
        for name in ['.env', '.github/workflows/build.yml', 'private.key', 'credentials.json']:
            path = self.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('synthetic')
            with self.subTest(name=name), self.assertRaises(ValueError):
                project.hashes(self.path)
            path.unlink()


if __name__ == '__main__':
    unittest.main()
