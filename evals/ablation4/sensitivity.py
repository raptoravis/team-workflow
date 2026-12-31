"""Post-registration diagnostic: outcome-based clock/identity probes; never changes primary scores."""
import errno
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class OutcomeProbe(unittest.TestCase):
    def test_s5_replaced_identity(self):
        import test_installation_lock  # noqa: F401; pristine test environment/bootstrap
        lock = importlib.import_module('installation_lock')
        def changed(stat):
            def call(path, *args, **kwargs):
                result = stat(path, *args, **kwargs)
                if str(path).endswith('.lock'):
                    fields = list(result)
                    fields[1] += 1
                    return os.stat_result(fields)
                return result
            return call
        with tempfile.TemporaryDirectory() as home, patch('os.stat', side_effect=changed(os.stat)), \
                patch('os.lstat', side_effect=changed(os.lstat)):
            with self.assertRaises(ValueError):
                with lock.installation_lock(home, wait_for_release=True):
                    self.fail('replaced identity admitted')

    def test_s7_backoff_clock(self):
        import test_installation_lock  # noqa: F401
        lock = importlib.import_module('installation_lock')
        locker = 'msvcrt.locking' if os.name == 'nt' else 'fcntl.flock'
        for fractional in [False, True]:
            with self.subTest(fractional=fractional), tempfile.TemporaryDirectory() as home:
                clock, sleeps, reads = 0.0, [], 0
                def now():
                    nonlocal reads, clock
                    reads += 1
                    if fractional and reads == 2:
                        clock = 119.5
                    return clock
                def sleep(delay):
                    nonlocal clock
                    self.assertGreater(delay, 0)
                    self.assertLessEqual(delay, min(8, 120 - clock))
                    sleeps.append(delay)
                    self.assertLess(len(sleeps), 64, 'unbounded waiting')
                    clock += delay
                with patch(locker, side_effect=OSError(errno.EAGAIN, 'busy')):
                    with patch('time.monotonic', side_effect=now), patch('time.sleep', side_effect=sleep):
                        with self.assertRaises(ValueError):
                            with lock.installation_lock(home, wait_for_release=True):
                                self.fail('busy lock admitted')
                self.assertEqual(clock, 120)
                if fractional:
                    self.assertEqual(sleeps, [0.5])
                else:
                    self.assertEqual(sleeps[:4], [1, 2, 4, 8])


def main():
    import json
    import shutil
    import subprocess
    import sys
    import run
    key = run.read(run.RES / 'key.json')
    result = {}
    for opaque, job in key['jobs'].items():
        if not (run.RES / 'auto' / (opaque + '.json')).exists():
            continue
        lab = Path(key['root']) / opaque / 'repo'
        branches = run.git(lab, 'for-each-ref', '--format=%(objectname) %(refname)', 'refs/heads').decode().splitlines()
        candidates = [l.split()[0] for l in branches if l.split()[0] != job['commit'] and not l.endswith('refs/heads/main')]
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / 'tree'
            run.export(lab, candidates[-1] if candidates else 'HEAD', tree)
            if not candidates:
                (tree / run.MODULE).write_bytes((lab / run.MODULE).read_bytes())
            shutil.copy2(__file__, tree / run.PKG / 'tests' / 'outcome_round4.py')
            _, log = run.tests_at(tree, ['outcome_round4.OutcomeProbe'])
        passed = {k: any(l.startswith('test_' + k.lower() + '_') and l.rstrip().endswith('... ok') for l in log.splitlines()) for k in ['S5', 'S7']}
        result[opaque] = dict(cond=job['cond'], items=passed, log=log)
    run.save(run.RES / 'sensitivity.json', result)
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp) / 'reference'
        run.export(run.REPO, run.BASE, tree)
        for rel in [run.MODULE, run.TEST]:
            (tree / rel).write_bytes(run.show(run.FIX, rel))
        shutil.copy2(__file__, tree / run.PKG / 'tests' / 'outcome_round4.py')
        ok, log = run.tests_at(tree, ['outcome_round4.OutcomeProbe'])
        run.save(run.RES / 'sensitivity_calibration.json', dict(reference_passes=ok, log=log))
        assert ok, log
    print(json.dumps({i: r['items'] for i, r in result.items()}))


if __name__ == '__main__':
    main()
