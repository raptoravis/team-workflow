"""Real Git checks for the controller's local-only repair transaction."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import project_rsi_worktrees as flow


class GitRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'RSI tests')
        self.git('config', 'user.email', 'rsi@example.invalid')
        self.git('remote', 'add', 'origin', 'https://github.com/raptoravis/team-workflow.git')
        self.source = self.repo / flow.SKILL
        (self.source / 'scripts').mkdir(parents=True)
        (self.source / 'scripts/native_dispatch.py').write_text('VALUE = 1\n')
        (self.source / 'tests').mkdir()
        (self.source / 'tests/contracts.py').write_text('pass\n')
        self.git('add', '.')
        self.git('commit', '-m', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.case = self.root / ('a' * 32)
        self.case.mkdir()
        self.binding = dict(source=str(self.source), repair_worktrees=True)

    def git(self, *args):
        return flow.git(self.repo, *args)

    def patch(self):
        candidate = flow.prepare(self.binding, self.case)
        (candidate / 'scripts/native_dispatch.py').write_text('VALUE = 2\n')
        (candidate / 'tests').mkdir(exist_ok=True)
        (candidate / 'tests/test_rsi_fix.py').write_text('assert True\n')
        return {p: (candidate / p).read_bytes() for p in ['scripts/native_dispatch.py', 'tests/test_rsi_fix.py']}

    def test_verified_repair_commits_merges_and_cleans_without_push(self):
        changed = self.patch()
        self.assertEqual((self.source / 'scripts/native_dispatch.py').read_text(), 'VALUE = 1\n')
        result = flow.publish(self.case, changed, 'APP-1', lambda: None)
        self.assertTrue(result['merged'])
        self.assertEqual(self.git('rev-parse', 'main'), result['commit'])
        self.assertIn('APP-1', self.git('log', '-1', '--format=%s'))
        self.assertEqual(flow.publish(self.case, changed, 'APP-1', lambda: None), result)
        flow.cleanup(self.case)
        flow.cleanup(self.case)
        self.assertFalse((self.case / 'workflow').exists())
        self.assertFalse(self.git('branch', '--list', 'mtw-rsi/*'))
        self.assertFalse(self.git('branch', '-r'))

    def prepare_pending(self):
        import project_rsi_cases as cases
        from runtime_bundle import _files, _version
        changed = self.patch()
        publication = flow.publish(self.case, changed, 'APP-1', lambda: None)
        version = _version(_files(flow.candidate(self.case)))
        receipt = dict(files=cases.patch_hashes(changed), status='published_local',
                       verified_release=version, git_commit=publication['commit'])
        (self.case/'patch-receipt.json').write_text(json.dumps(receipt))
        (self.source/'scripts/worker_context.py').write_text('NEW = 3\n')
        self.git('add', '.')
        self.git('commit', '-m', 'parallel main update')
        return dict(verified_release=version), receipt

    def test_a_later_main_is_independently_revalidated_before_deployment(self):
        import project_rsi_cases as cases
        case, before = self.prepare_pending()
        original = subprocess.run
        calls = []
        def execute(args, *a, **kw):
            if str(args[0]) == sys.executable:
                calls.append(args)
                return subprocess.CompletedProcess(args, 0)
            return original(args, *a, **kw)
        with patch.object(cases.subprocess, 'run', side_effect=execute):
            cases.refresh_integrated_main(self.case, case, lambda: None)
        self.assertEqual(len(calls), 1)
        after = json.loads((self.case/'patch-receipt.json').read_text())
        self.assertEqual(after['git_commit'], self.git('rev-parse', 'main'))
        self.assertNotEqual(before['verified_release'], case['verified_release'])
        self.assertEqual(after['verified_release'], case['verified_release'])
        flow.cleanup(self.case)

    def test_failed_new_main_validation_preserves_the_pending_repair(self):
        import project_rsi_cases as cases
        case, before = self.prepare_pending()
        original = subprocess.run
        def execute(args, *a, **kw):
            if str(args[0]) == sys.executable:
                return subprocess.CompletedProcess(args, 1)
            return original(args, *a, **kw)
        with patch.object(cases.subprocess, 'run', side_effect=execute), self.assertRaisesRegex(ValueError, '独立契约'):
            cases.refresh_integrated_main(self.case, case, lambda: None)
        self.assertEqual(json.loads((self.case/'patch-receipt.json').read_text()), before)
        self.assertTrue((self.case/'workflow').is_dir())

    def test_dirty_main_no_permission_and_wrong_repository_stop_before_creation(self):
        with self.assertRaisesRegex(ValueError, '授权'):
            flow.prepare(dict(self.binding, repair_worktrees=False), self.case)
        (self.repo / 'other.txt').write_text('in progress')
        with self.assertRaisesRegex(flow.SourceNotReady, 'workflow_source_dirty'):
            flow.prepare(self.binding, self.case)
        self.assertFalse((self.case / 'workflow').exists())
        (self.repo / 'other.txt').unlink()
        self.git('remote', 'set-url', 'origin', 'https://github.com/other/business.git')
        with self.assertRaisesRegex(ValueError, 'team-workflow'):
            flow.prepare(self.binding, self.case)

    def test_source_busy_defers_new_and_revision_cases_then_retries_without_charging_budget(self):
        import project_rsi_cases as cases
        from native_contract import scope_digest
        for revision in (False, True):
            for condition in ('dirty', 'not_main'):
                with self.subTest(revision=revision, condition=condition):
                    home = self.root / f'state-{revision}-{condition}'
                    home.mkdir()
                    now = datetime.now(timezone.utc)
                    state = dict(workspace='ws', project='p', repository='a/b', branch='dev', control_issue='ctrl')
                    item = dict(id='i', identifier='P-1', workspace_id='ws', project_id='p', status='todo',
                                revision=1, created_at=(now-timedelta(hours=2)).isoformat(), labels=[],
                                metadata=dict(mtw_native_scope=scope_digest(state)))
                    data = dict(scope=scope_digest(state), cases={},
                                focus=dict(issue='i', objective='Check the original recovery path', until=now.timestamp()+600),
                                validation=dict(until=now.timestamp()+600))
                    if revision:
                        key = 'b'*32
                        (cases.case_dir(home, key) / 'candidate').mkdir(parents=True)
                        data['cases'][key] = dict(issue='i', at=int(now.timestamp()), status='needs_revision',
                            fingerprint=cases.fingerprint(item), base={}, packet={}, feedback='regression failed')
                    cases.save(home / cases.JOURNAL, data)
                    before = (home / cases.JOURNAL).read_bytes()
                    binding = dict(self.binding, engineer=dict(rule='repair'))
                    report = dict(issues=[dict(issue='P-1', cause='manual')])
                    writes = []
                    def api(*args):
                        if args[:2] == ('autopilot', 'runs'):
                            return dict(runs=[])
                        if args[:2] == ('issue', 'list'):
                            return dict(issues=[item], has_more=False)
                        if args[:2] == ('issue', 'get'):
                            return item
                        writes.append(args)
                    def run():
                        return cases.reconcile(home, state, binding, api, report, now,
                                               scheduled=True, authorize=lambda: None)
                    dirty = self.repo / 'in-progress.txt'
                    if condition == 'dirty':
                        dirty.write_text('user work in progress')
                    else:
                        self.git('checkout', '-b', f'operator-{revision}')
                    with patch.object(cases, 'check_engineer', return_value=({'status': 'idle'}, {'status': 'active'})), \
                            patch.object(cases, 'packet', return_value=dict(runs=[])):
                        for _ in range(2):
                            result = run()
                            self.assertEqual(result['deferred'], 'workflow_source_'+condition)
                            self.assertNotIn('created', result)
                            self.assertEqual((home / cases.JOURNAL).read_bytes(), before)
                            self.assertEqual(len(list((home / 'project-rsi-cases').iterdir())), int(revision))
                            self.assertFalse(writes)
                        if condition == 'dirty':
                            self.assertEqual(dirty.read_text(), 'user work in progress')
                            dirty.unlink()
                        else:
                            self.assertEqual(self.git('branch', '--show-current'), f'operator-{revision}')
                            self.git('checkout', 'main')
                        result = run()
                    self.assertEqual(result['created'], 'P-1')
                    self.assertEqual(writes, [('autopilot', 'trigger', 'repair')])
                    self.assertTrue((cases.case_dir(home, result['case']) / 'workflow').is_dir())
                    self.assertEqual(len(cases.journal(home, state)['cases']), 1+int(revision))

    def test_main_drift_or_unreviewed_files_never_enter_main(self):
        changed = self.patch()
        (self.repo / 'parallel.txt').write_text('parallel')
        self.git('add', 'parallel.txt')
        self.git('commit', '-m', 'parallel')
        with self.assertRaisesRegex(ValueError, 'main 已推进'):
            flow.publish(self.case, changed, 'APP-1', lambda: None)
        self.assertEqual((self.source / 'scripts/native_dispatch.py').read_text(), 'VALUE = 1\n')
        self.assertTrue((self.case / 'workflow').exists())

    def test_outside_package_and_dirty_cleanup_are_rejected(self):
        changed = self.patch()
        extra = self.case / 'workflow/extra.txt'
        extra.write_text('unreviewed')
        with self.assertRaisesRegex(ValueError, '未经验证'):
            flow.publish(self.case, changed, 'APP-1', lambda: None)
        extra.unlink()
        flow.publish(self.case, changed, 'APP-1', lambda: None)
        extra.write_text('later edit')
        with self.assertRaisesRegex(ValueError, '新增修改'):
            flow.cleanup(self.case)
        self.assertTrue(extra.exists())


if __name__ == '__main__':
    unittest.main()
