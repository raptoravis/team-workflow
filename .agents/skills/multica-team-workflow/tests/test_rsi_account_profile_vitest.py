"""Regression tests for account-profile frontend Vitest include path and sanitized diagnostics."""
from contextlib import contextmanager
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import qa_samples
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa


class AccountProfileVitestRegression(unittest.TestCase):
    @qa_samples.with_samples
    def test_account_profile_frontend_writes_under_vitest_included_components_glob(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frontend = root / "frontend"
            (frontend / "tests/unit/components").mkdir(parents=True)
            captured = {}

            def fake_run_vitest(fe, env, files, report, *, timeout=240, test_name=None):
                captured["files"] = list(files)
                captured["report"] = report
                return 39

            with patch.object(isolated_qa, "run_vitest", side_effect=fake_run_vitest):
                out = isolated_qa.run_account_profile_frontend(frontend, {})

            expected = "tests/unit/components/account-profile.mtw.test.tsx"
            self.assertTrue((frontend / expected).is_file())
            self.assertFalse((frontend / "tests/unit/auth/account-profile.mtw.test.tsx").exists())
            self.assertEqual(
                captured["files"],
                [
                    "tests/unit/auth/api.test.ts",
                    "tests/unit/components/AuthUser.test.tsx",
                    expected,
                ],
            )
            self.assertEqual(
                out,
                dict(
                    frontend_vitest=39,
                    avatar_sync_cases=3,
                    failure_preserves_original=True,
                    console_errors=[],
                ),
            )

    def test_run_vitest_reports_sanitized_missing_files_and_never_leaks_private_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frontend = root / "frontend"
            frontend.mkdir()
            report = root / "report.json"
            files = [
                "tests/unit/auth/api.test.ts",
                "tests/unit/components/AuthUser.test.tsx",
                "tests/unit/auth/account-profile.mtw.test.tsx",
            ]
            payload = {
                "success": True,
                "numTotalTests": 36,
                "numPassedTests": 36,
                "numFailedTests": 0,
                "testResults": [
                    {"name": "/abs/secret-host/frontend/tests/unit/auth/api.test.ts", "status": "passed", "assertionResults": []},
                    {"name": "/abs/secret-host/frontend/tests/unit/components/AuthUser.test.tsx", "status": "passed", "assertionResults": []},
                ],
            }

            def fake_run(args, cwd, env, timeout=240):
                report.write_text(json.dumps(payload), encoding="utf8")
                return CompletedProcess(args, 0, b"private-token-value\nTypeError: secret-detail\n", None)

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                with self.assertRaises(isolated_qa.FrontendCheckError) as ctx:
                    isolated_qa.run_vitest(frontend, {}, files, report)

            diag = ctx.exception.diagnostics
            serialized = json.dumps(diag)
            self.assertNotIn("private-token-value", serialized)
            self.assertNotIn("secret-detail", serialized)
            self.assertNotIn("secret-host", serialized)
            self.assertEqual(diag["reason"], "missing_requested_files")
            self.assertEqual(diag["exit_code"], 0)
            self.assertTrue(diag["report_present"])
            self.assertEqual(diag["missing_files"], ["tests/unit/auth/account-profile.mtw.test.tsx"])
            self.assertEqual(diag["failed_files"], [])
            self.assertEqual(diag["reported_suites"], 2)
            self.assertEqual(diag["passed_tests"], 36)
            self.assertEqual(diag["error_types"], ["TypeError"])

    def test_run_vitest_reports_sanitized_failed_files_on_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frontend = root / "frontend"
            frontend.mkdir()
            report = root / "report.json"
            files = [
                "tests/unit/components/AuthUser.test.tsx",
                "tests/unit/components/account-profile.mtw.test.tsx",
            ]
            payload = {
                "success": False,
                "numTotalTests": 5,
                "numPassedTests": 4,
                "numFailedTests": 1,
                "testResults": [
                    {
                        "name": "/host/frontend/tests/unit/components/AuthUser.test.tsx",
                        "status": "passed",
                        "assertionResults": [{"title": "ok", "status": "passed"}],
                    },
                    {
                        "name": "/host/frontend/tests/unit/components/account-profile.mtw.test.tsx",
                        "status": "failed",
                        "assertionResults": [{"title": "private-assertion-title", "status": "failed", "failureMessages": ["secret-msg"]}],
                    },
                ],
            }

            def fake_run(args, cwd, env, timeout=240):
                report.write_text(json.dumps(payload), encoding="utf8")
                return CompletedProcess(args, 1, b"AssertionError: secret-msg", None)

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                with self.assertRaises(isolated_qa.FrontendCheckError) as ctx:
                    isolated_qa.run_vitest(frontend, {}, files, report)

            diag = ctx.exception.diagnostics
            serialized = json.dumps(diag)
            self.assertNotIn("secret-msg", serialized)
            self.assertNotIn("private-assertion-title", serialized)
            self.assertEqual(diag["reason"], "vitest_exit_nonzero")
            self.assertEqual(diag["exit_code"], 1)
            self.assertEqual(diag["failed_files"], ["tests/unit/components/account-profile.mtw.test.tsx"])
            self.assertEqual(diag["failed_case_count"], 1)
            self.assertEqual(diag["error_types"], ["AssertionError"])

    def test_execute_records_frontend_diagnostics_in_result_json(self):
        sha = "a" * 40
        diag = dict(
            reason="missing_requested_files",
            exit_code=0,
            report_present=True,
            requested_files=["tests/unit/components/account-profile.mtw.test.tsx"],
            missing_files=["tests/unit/components/account-profile.mtw.test.tsx"],
            failed_files=[],
            reported_suites=2,
            total_tests=36,
            passed_tests=36,
            failed_tests=0,
            failed_case_count=0,
            error_types=[],
        )

        @contextmanager
        def fake_deps(*_args, **_kwargs):
            yield

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            python = root / "python.exe"
            python.touch()
            with (
                patch.object(isolated_qa, "extract"),
                patch.object(isolated_qa, "dependencies", side_effect=fake_deps),
                patch.object(isolated_qa, "run_backend", return_value=dict(pytest=3)),
                patch.object(
                    isolated_qa,
                    "run_account_profile_frontend",
                    side_effect=isolated_qa.FrontendCheckError("incomplete frontend tests", diag),
                ),
                patch.object(isolated_qa, "versions", return_value=dict(mode="local", deployed_sha=sha)),
            ):
                result = isolated_qa._execute(
                    root,
                    [isolated_qa.ACCOUNT_PROFILE],
                    expected_sha=sha,
                    before=dict(mode="local", deployed_sha=sha),
                    python=python,
                    modules=root / "node_modules",
                )
            self.assertFalse(result["passed"])
            case_row = result["cases"][isolated_qa.ACCOUNT_PROFILE]
            self.assertEqual(case_row["failure"], "account-profile-frontend:FrontendCheckError")
            self.assertEqual(case_row["frontend_diagnostics"], diag)
            records = list((root / ".yunxing/validation/evaluate-scenario").glob("*/result.json"))
            self.assertEqual(len(records), 1)
            stored = json.loads(records[0].read_text(encoding="utf8"))
            self.assertEqual(stored["cases"][isolated_qa.ACCOUNT_PROFILE]["frontend_diagnostics"], diag)


if __name__ == "__main__":
    unittest.main()
