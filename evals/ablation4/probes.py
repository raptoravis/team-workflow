"""Hidden outcome probes, copied beside pristine tests only by the grader."""
import errno
import importlib
import os
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
from test_installation_lock import InstallationLock

lock = importlib.import_module('installation_lock')
LOCKER = 'msvcrt.locking' if os.name == 'nt' else 'fcntl.flock'


class Probe(unittest.TestCase):
    def test_p1_default_failfast_and_release(self):
        InstallationLock().test_concurrent_process_is_rejected_and_release_allows_next_writer()

    def test_p2_wait_until_release(self):
        with tempfile.TemporaryDirectory() as home:
            first = lock.installation_lock(home)
            first.__enter__()
            released = False
            def release(delay):
                nonlocal released
                self.assertEqual(delay, 1)
                first.__exit__(None, None, None)
                released = True
            try:
                with patch('time.sleep', side_effect=release) as sleep:
                    with lock.installation_lock(home, wait_for_release=True):
                        self.assertTrue(released)
                    sleep.assert_called_once_with(1)
            finally:
                if not released:
                    first.__exit__(None, None, None)

    def test_p3_deadline(self):
        with tempfile.TemporaryDirectory() as home, lock.installation_lock(home):
            with patch('time.monotonic', side_effect=[100, 101, 220]), patch('time.sleep') as sleep:
                with self.assertRaisesRegex(ValueError, 'Another administrator operation'):
                    with lock.installation_lock(home, wait_for_release=True):
                        self.fail('contended lock admitted')
                sleep.assert_called_once_with(1)

    def test_p4_unexpected_os_error_is_not_retried(self):
        with tempfile.TemporaryDirectory() as home, patch(LOCKER, side_effect=OSError(errno.EIO, 'io failure')):
            with patch('time.sleep') as sleep:
                with self.assertRaises(ValueError):
                    with lock.installation_lock(home, wait_for_release=True):
                        self.fail('failed lock admitted')
                sleep.assert_not_called()

    def test_p5_replaced_identity_rejected(self):
        with tempfile.TemporaryDirectory() as home:
            with patch('os.path.samestat', return_value=False):
                with self.assertRaises(ValueError):
                    with lock.installation_lock(home, wait_for_release=True):
                        self.fail('replaced lock admitted')
            with lock.installation_lock(home):
                pass

    def test_p6_body_exception_never_replayed(self):
        with tempfile.TemporaryDirectory() as home:
            count = 0
            with patch('time.sleep') as sleep:
                with self.assertRaisesRegex(OSError, 'body failed'):
                    with lock.installation_lock(home, wait_for_release=True):
                        count += 1
                        raise OSError(errno.EAGAIN, 'body failed')
                self.assertEqual(count, 1)
                sleep.assert_not_called()
            with lock.installation_lock(home):
                pass

    def test_p7_backoff_cap_and_remaining_deadline(self):
        for times, expected in (([0, 1, 3, 7, 15, 23, 31, 120], [1, 2, 4, 8, 8, 8]),
                                ([0, 119.5, 120], [0.5])):
            with self.subTest(times=times), tempfile.TemporaryDirectory() as home:
                with patch(LOCKER, side_effect=OSError(errno.EAGAIN, 'busy')):
                    with patch('time.monotonic', side_effect=times), patch('time.sleep') as sleep:
                        with self.assertRaises(ValueError):
                            with lock.installation_lock(home, wait_for_release=True):
                                self.fail('contended lock admitted')
                        self.assertEqual([c.args[0] for c in sleep.call_args_list], expected)


if __name__ == '__main__':
    unittest.main()
