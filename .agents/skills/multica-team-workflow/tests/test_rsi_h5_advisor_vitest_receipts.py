"""Failure receipts for the six pinned H5 Advisor source-review Vitest cases."""
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa  # noqa: E402


class H5AdvisorVitestReceiptTests(unittest.TestCase):
    def failure_receipt(self, report):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "frontend"
            frontend.mkdir()

            def fake_vitest(args, cwd, env, *, timeout):
                if report is not None:
                    path = Path(args[args.index("--outputFile") + 1])
                    path.write_text(json.dumps(report), encoding="utf8")
                return CompletedProcess(args, 1, stdout=b"synthetic-stdout-marker")

            with patch.object(isolated_qa, "run", side_effect=fake_vitest):
                with self.assertRaises(isolated_qa.FrontendCheckError) as caught:
                    isolated_qa.run_h5_advisor_source_review_frontend(frontend, {})
        return caught.exception.diagnostics

    def test_nonzero_receipt_identifies_the_one_pass_and_five_failures(self):
        titles = isolated_qa.H5_ADVISOR_FRONTEND_TESTS
        outcomes = dict.fromkeys(titles, "failed")
        outcomes[titles[0]] = "passed"
        report = {
            "numPassedTests": 1,
            "numFailedTests": 5,
            "testResults": [
                {
                    "name": "/isolated/tests/unit/authoring/H5Advisor.test.tsx",
                    "status": "failed",
                    "assertionResults": [
                        *({"title": title, "status": status,
                           "failureMessages": ["synthetic-assertion-marker"]}
                          for title, status in outcomes.items()),
                        {"title": "synthetic-unselected-marker", "status": "pending"},
                    ],
                },
                {
                    "name": "/isolated/not-tests/unit/authoring/H5Advisor.test.tsx",
                    "status": "failed",
                    "assertionResults": [{"title": titles[0], "status": "failed"}],
                },
            ],
        }

        receipt = self.failure_receipt(report)

        self.assertEqual(receipt["exit_code"], 1)
        self.assertEqual(receipt["reason"], "vitest_exit_nonzero")
        self.assertEqual(receipt["targeted_test_statuses"], outcomes)
        serialized = json.dumps(receipt)
        for marker in ("synthetic-stdout-marker", "synthetic-assertion-marker", "synthetic-unselected-marker"):
            self.assertNotIn(marker, serialized)

    def test_missing_report_does_not_attribute_a_failure_to_each_test(self):
        receipt = self.failure_receipt(None)
        self.assertFalse(receipt["report_present"])
        self.assertEqual(receipt["targeted_test_statuses"], dict.fromkeys(
            isolated_qa.H5_ADVISOR_FRONTEND_TESTS, "not_reported",
        ))


    def test_duplicate_title_is_ambiguous_and_unreported_titles_stay_unreported(self):
        titles = isolated_qa.H5_ADVISOR_FRONTEND_TESTS
        receipt = self.failure_receipt({"testResults": [{
            "name": r"C:\isolated\tests\unit\authoring\H5Advisor.test.tsx",
            "assertionResults": [
                {"title": titles[0], "status": "passed"},
                {"title": titles[0], "status": "failed"},
                {"title": titles[1], "status": "pending"},
            ],
        }]})
        expected = dict.fromkeys(titles, "not_reported")
        expected[titles[0]] = "ambiguous"
        expected[titles[1]] = "pending"
        self.assertEqual(receipt["targeted_test_statuses"], expected)


if __name__ == "__main__":
    unittest.main()

