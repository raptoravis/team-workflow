from io import BytesIO
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

import env_isolation  # noqa: F401
import isolated_qa as runner


class PairedH5FrontendReadyTests(unittest.TestCase):
    def test_browser_waits_for_one_cold_route_request_after_listen(self):
        with (
            patch.object(runner.socket, "socket") as socket_type,
            patch.object(runner.time, "sleep"),
            patch("http.client.HTTPConnection") as http,
        ):
            probe = socket_type.return_value.__enter__.return_value
            probe.connect_ex.side_effect = [10061, 0]
            conn = http.return_value
            conn.getresponse.return_value.status = 200
            runner.wait_for_paired_h5_frontend(SimpleNamespace(poll=lambda: None), 35178)
        self.assertEqual(probe.connect_ex.call_count, 2)
        http.assert_called_once_with("127.0.0.1", 35178, timeout=120)
        conn.request.assert_called_once_with("GET", "/internal-worlds/h5/play")
        conn.close.assert_called_once()

    def test_early_process_exit_surfaces_exit_code_without_probing_http(self):
        with subprocess.Popen([sys.executable, "-c", "raise SystemExit(9)"]) as frontend:
            frontend.wait(timeout=10)
            with patch("http.client.HTTPConnection") as http:
                with self.assertRaises(runner.FrontendCheckError) as raised:
                    runner.wait_for_paired_h5_frontend(frontend, 35178)
        http.assert_not_called()
        self.assertEqual(raised.exception.diagnostics, {
            "phase": "paired-h5-frontend", "probe": "process-exited",
            "http_status": None, "frontend_exit_code": 9,
        })

    def test_listen_timeout_does_not_attempt_route_compilation(self):
        with (
            patch.object(runner.time, "monotonic", side_effect=[0, 75]),
            patch("http.client.HTTPConnection") as http,
            self.assertRaises(runner.FrontendCheckError) as raised,
        ):
            runner.wait_for_paired_h5_frontend(SimpleNamespace(poll=lambda: None), 35178)
        http.assert_not_called()
        self.assertEqual(raised.exception.diagnostics["probe"], "listen-timeout")

    def test_route_failure_exposes_only_status_and_exit_code(self):
        for error, status, outcome in (
            (None, 307, "route-http-error"),
            (None, 500, "route-http-error"),
            (TimeoutError("private diagnostic"), None, "route-timeout"),
            (ConnectionResetError("private diagnostic"), None, "route-unavailable"),
        ):
            with (
                self.subTest(outcome=outcome, status=status),
                patch.object(runner.socket, "socket") as socket_type,
                patch("http.client.HTTPConnection") as http,
                self.assertRaises(runner.FrontendCheckError) as raised,
            ):
                socket_type.return_value.__enter__.return_value.connect_ex.return_value = 0
                conn = http.return_value
                conn.getresponse.side_effect = error
                conn.getresponse.return_value.status = status
                runner.wait_for_paired_h5_frontend(SimpleNamespace(poll=lambda: None), 35178)
            conn.close.assert_called_once()
            self.assertEqual(raised.exception.diagnostics, {
                "phase": "paired-h5-frontend", "probe": outcome,
                "http_status": status, "frontend_exit_code": None,
            })

    def test_frontend_readiness_failure_stops_both_fixtures_before_browser_launch(self):
        src = Path("snapshot") / "src"
        frontend = object()
        failure = runner.FrontendCheckError("readiness failed", {"probe": "listen-timeout"})
        layout = {"frontend": "frontend", "backend": "backend"}
        for package_preview in (False, True):
            backend = SimpleNamespace(stdout=BytesIO(b"{}"))
            with (
                self.subTest(package_preview=package_preview),
                patch.object(runner.qa_project, "layout", return_value=layout),
                patch.object(runner.qa_project, "server"),
                patch.object(runner.qa_project, "frontend_command", return_value=["node"]),
                patch.object(runner.Path, "resolve", return_value=src / "frontend" / "node_modules"),
                patch.object(runner.socket, "socket") as socket_type,
                patch.object(runner.subprocess, "Popen", side_effect=[backend, frontend]),
                patch.object(runner, "wait_for_paired_h5_frontend", side_effect=failure) as ready,
                patch.object(runner, "run") as run,
                patch.object(runner, "_stop_process_tree") as stop,
                self.assertRaises(runner.FrontendCheckError) as raised,
            ):
                listener = socket_type.return_value.__enter__.return_value
                listener.getsockname.return_value = ("127.0.0.1", 35178)
                runner.run_paired_grants_browser(
                    src, sys.executable, {"PLAYWRIGHT_BROWSERS_PATH": "unused"}, "a" * 40,
                    package_preview=package_preview,
                )
            self.assertIs(raised.exception, failure)
            ready.assert_called_once_with(frontend, 35178)
            run.assert_not_called()
            self.assertEqual(stop.call_args_list, [call(frontend), call(backend)])


if __name__ == "__main__":
    unittest.main()
