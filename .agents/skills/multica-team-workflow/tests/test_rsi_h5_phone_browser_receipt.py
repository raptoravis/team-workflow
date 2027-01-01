"""Phone lobby receipts preserve safe diagnostics and enforce browser acceptance."""
from contextlib import nullcontext
import json
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import env_isolation  # noqa: F401
import isolated_qa as runner


class PhoneLobbyReceiptTests(unittest.TestCase):
    def test_whole_file_failure_has_safe_id_and_status_difference(self):
        testcase = ElementTree.Element("testcase", classname="tests.test_h5_release",
                                       name="test_new_case[private-fixture-value]")
        failure = ElementTree.SubElement(testcase, "failure", message="assert 403 == 200")
        failure.text = "assert response.status_code == 200\nE assert 403 == 200\nprivate-fixture-value"
        outside = ElementTree.Element("testcase", classname="tests.another_file", name=testcase.get("name"))
        ElementTree.SubElement(outside, "failure", message="private-fixture-value")
        result = CompletedProcess([], 1, b"", b"")
        receipt = runner.backend_diagnostics(runner.H5_PHONE_LOBBY, result, [testcase, outside],
                                            collected=["tests/test_h5_release.py::" + testcase.get("name")])
        self.assertEqual(receipt["failed_cases"], [
            dict(name="test_new_case", kind="failure", file="test_h5_release.py", collection_index=1,
                 category="http_status", actual=403, expected=200),
            dict(name="unlisted-test", kind="failure"),
        ])
        self.assertNotIn("private-fixture-value", json.dumps(receipt))

    def test_backend_failure_still_runs_both_frontend_phases(self):
        row = {}
        observed = dict(exit_code=1, failed_cases=[dict(name="test_new_case")])
        with (
            patch.object(runner, "run_backend", side_effect=runner.BackendCheckError(observed)),
            patch.object(runner, "dependencies", return_value=nullcontext()),
            patch.object(runner, "run_h5_phone_lobby_frontend", return_value=dict(frontend_vitest=46)),
            patch.object(runner, "run_h5_phone_lobby_browser", return_value=dict(browser_verified=True)),
        ):
            runner.run_h5_phone_lobby_checks(row, None, None, None, None, {}, suite=None)
        self.assertFalse(row["passed"])
        self.assertEqual(row["backend_diagnostics"], observed)
        self.assertEqual(row["frontend_vitest"], 46)
        self.assertTrue(row["browser_verified"])

    def browser_report(self, extra=None, drop=None):
        specs = []
        for title, case in runner.H5_PHONE_BROWSER_TITLES.items():
            tests = []
            for project in ("desktop", "mobile"):
                counts = dict(phone_200=2, lobby_200=4, lease_200=2, bundle_200=2, opaque_fixture_init=3,
                              injected_401=1, injected_403=1, injected_503=1, injection_recovery=1)
                counts["revoked_403" if case == "unlist" else "revoked_409"] = 1
                if project == "mobile" and case == "reviewer":
                    counts.update(extra or {})
                    if drop:
                        counts.pop(drop)
                attempt = dict(status="passed", retry=0, stdout=[dict(text="MTW_PHONE_EVENTS " + json.dumps(counts))])
                tests.append(dict(projectName=project, expectedStatus="passed", results=[attempt]))
            specs.append(dict(title=title, file="mtw-" + runner.H5_PHONE_BROWSER_STEM + ".spec.ts", tests=tests))
        return dict(errors=[], stats=dict(expected=4, unexpected=0, flaky=0, skipped=0),
                    suites=[dict(suites=[dict(specs=specs)])])

    def test_only_clean_observations_can_certify_browser_coverage(self):
        report = self.browser_report()
        self.assertTrue(runner.h5_phone_browser_receipt(report, 0)["browser_verified"])
        self.assertFalse(runner.h5_phone_browser_receipt(report, 1)["browser_verified"])
        for change in (dict(page_error=1), dict(console_error=1), dict(unexpected_http_other_api_403=1),
                       dict(unexpected_external=1), dict(raw_secret="private-fixture-value")):
            with self.subTest(change=change):
                receipt = runner.h5_phone_browser_receipt(self.browser_report(extra=change), 0)
                self.assertFalse(receipt["browser_verified"])
                self.assertNotIn("private-fixture-value", json.dumps(receipt))

    def test_missing_recovery_revocation_or_project_fails(self):
        for key in ("injection_recovery", "revoked_409", "phone_200"):
            with self.subTest(key=key):
                self.assertFalse(runner.h5_phone_browser_receipt(self.browser_report(drop=key), 0)["browser_verified"])
        report = self.browser_report()
        report["suites"][0]["suites"][0]["specs"][0]["tests"].pop()
        self.assertFalse(runner.h5_phone_browser_receipt(report, 0)["browser_verified"])
