"""Keep the H5 package preview CLI receipt readable without rerunning the fixture."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import sys
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401

import isolated_qa


class H5PackagePreviewOutputTests(unittest.TestCase):
    def test_stdout_is_a_single_receipt_on_success_and_recorded_failure(self):
        phase = "MTW_ISOLATED_PHASE backend-dependencies"
        argv = [
            "isolated_qa.py", "--repo-dir", ".", "--case", isolated_qa.H5_PACKAGE_VALIDATION,
            "--expected-sha", "a" * 40, "--package-preview",
        ]

        for passed in (True, False):
            result = {"passed": passed, "eligible_for_acceptance": False}

            def preview(*args):
                print(phase, flush=True)
                return result

            stdout, stderr = StringIO(), StringIO()
            with (
                self.subTest(passed=passed),
                patch.object(sys, "argv", argv),
                patch.object(isolated_qa, "run_h5_package_preview", side_effect=preview) as run,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(isolated_qa.main(), int(not passed))
                self.assertEqual(json.loads(stdout.getvalue()), result)
                self.assertEqual(stderr.getvalue().splitlines(), [phase])
                run.assert_called_once()
