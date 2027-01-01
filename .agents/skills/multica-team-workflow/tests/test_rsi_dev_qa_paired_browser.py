from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path, PureWindowsPath
import sys
import tempfile
import unittest
from unittest import mock

import env_isolation  # noqa: F401
import instructions
import isolated_qa as runner
import qa_paths
from test_qa_paths import catalog, dispatch, path


class PairedBrowserTests(unittest.TestCase):
    def test_cross_drive_next_client_uses_managed_staging_and_preserves_short_same_drive_temp(self):
        server = PureWindowsPath("D:/dev/worktrees/project/.mtw-local-server")
        other = PureWindowsPath("C:/Users/qa/AppData/Local/Temp")
        short = PureWindowsPath("d:/Temp")
        with (mock.patch.object(runner, "os", name="windows") as platform,
              mock.patch.object(runner, "Path") as path,
              mock.patch("doki_local_server.server_root", return_value=server)):
            platform.name = "nt"
            path.return_value.resolve.return_value = other
            self.assertEqual(runner._paired_run_parent(), server)
            path.return_value.resolve.return_value = short
            self.assertEqual(runner._paired_run_parent(), short)

    def test_previous_backend_only_worker_cannot_claim_the_browser_path(self):
        target = dict(path("paired-session-and-h5-grants"), profile="creator")
        feature = "dev-qa-synthetic-identities"
        io = catalog([target], version=2, fid=feature)
        scope = {"repository": qa_paths.DOKI[0], "branch": qa_paths.DOKI[1]}
        brief = instructions.doki_qa_instructions(scope, Path("/repo"), Path("/scripts"), full=False)
        io.agents[0]["instructions"] += brief.replace(
            qa_paths.DEV_QA_PAIRED_GRANTS_MARKER, "MTW_NATIVE_QA_DEV_QA_PAIRED_GRANTS 1",
        )
        with mock.patch.object(qa_paths, "case_rules", return_value={
            "digest": "b" * 64, "supplemental": {}, "isolated": {}, "prerequisites": {},
            "guides": {}, "handbook": ("Shared QA rules", {}),
        }):
            result = dispatch(io)
        self.assertEqual(result["dispatched"], 0)
        self.assertEqual(result["qa_gaps"][feature + "/" + target["id"]],
                         ["isolated_qa:dev-qa-paired-grants"])

    def test_browser_receipt_requires_real_render_and_clean_observations(self):
        receipt = dict(scope="synthetic_paired_h5_browser", paired=True, private_h5_rendered=True,
                       expected_http_denials=1, page_errors=0, console_errors=0,
                       unexpected_http_errors=0, blocked_requests=0)
        self.assertEqual(runner.validate_paired_grants_browser(receipt), receipt)
        for field, wrong in (
            ("scope", "backend_only"), ("paired", False), ("private_h5_rendered", False),
            ("expected_http_denials", 0), ("expected_http_denials", 2), ("page_errors", 1),
            ("console_errors", 1), ("unexpected_http_errors", 1), ("blocked_requests", 1),
        ):
            with self.subTest(field=field, wrong=wrong), self.assertRaises(ValueError):
                runner.validate_paired_grants_browser(dict(receipt, **{field: wrong}))
        with self.assertRaises(ValueError):
            runner.validate_paired_grants_browser({"pytest": 8, "browser_verified": False})

    def test_backend_pass_with_failed_browser_keeps_the_case_incomplete(self):
        sha = "a" * 40
        version = {"mode": "local", "catalog_sha": sha, "deployed_sha": sha}
        backend_result = dict(pytest=8, supplemental_only=True, browser_verified=False, frontend_started=False)
        browser_result = {"private_h5_rendered": True}
        for browser_fails in (False, True):
            failure = runner.FrontendCheckError("browser failed", {"phase": "paired-h5-render"})
            with (
                self.subTest(browser_fails=browser_fails),
                tempfile.TemporaryDirectory() as temp,
                mock.patch.object(runner.policy, "revision", return_value=None),
                mock.patch.object(runner, "versions", return_value=version),
                mock.patch.object(runner, "extract") as extract,
                mock.patch.object(runner, "prepare_matrix_python", return_value=Path(sys.executable)),
                mock.patch.object(runner, "run_backend", return_value=backend_result),
                mock.patch.object(runner, "dependencies", return_value=nullcontext()),
                mock.patch.object(runner, "test_dependencies", return_value=nullcontext((None, Path(temp)))),
                mock.patch.object(runner, "run_paired_grants_browser", return_value=browser_result,
                                  side_effect=failure if browser_fails else None) as browser,
                redirect_stdout(StringIO()),
            ):
                case = runner.DEV_QA_PAIRED_GRANTS
                report = runner._execute_plan(Path(temp).resolve(), [case], sha, version,
                                              Path(sys.executable), Path(temp).resolve(), None)
                self.assertTrue(extract.call_args.args[3])
                self.assertIsNotNone(browser.call_args, report)
                self.assertEqual(browser.call_args.args[-1], sha)
                self.assertEqual(report["passed"], not browser_fails)
                self.assertEqual(report["cases"][case]["pytest"], 8)
                self.assertEqual(report["cases"][case]["browser_verified"], not browser_fails)
                if browser_fails:
                    self.assertEqual(report["cases"][case]["frontend_diagnostics"], {"phase": "paired-h5-render"})
                else:
                    self.assertEqual(report["cases"][case]["browser"], browser_result)


if __name__ == "__main__":
    unittest.main()
