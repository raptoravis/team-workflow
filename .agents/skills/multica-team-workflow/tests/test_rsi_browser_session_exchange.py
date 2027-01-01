"""Browser-session-exchange isolated runner dispatch, guard, and proof contracts."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
import qa_samples
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


def _full_proof_lines():
    return [
        json.dumps({
            "case": "same_origin_and_logout_isolation",
            "same_origin_exchange": 200,
            "session_id_hex32": True,
            "cookie_httponly": True,
            "cookie_secure": True,
            "cookie_samesite": "strict",
            "cookie_path": "/api",
            "cookie_distinct_from_bearer": True,
            "webview_me_before_logout": 200,
            "webview_cross_site_me": 403,
            "webview_missing_cookie_me": 401,
            "webview_logout": 204,
            "webview_me_after_logout": 401,
            "webview_cookie_replay_after_logout": 401,
            "native_me_after_webview_logout": 200,
        }),
        json.dumps({
            "case": "rejections",
            "cross_site_exchange": 403,
            "foreign_origin_exchange": 403,
            "missing_origin_exchange": 403,
            "non_bearer_dokisession_exchange": 401,
            "missing_auth_exchange": 401,
            "basic_auth_exchange": 401,
            "invalid_bearer_exchange": 401,
            "revoked_bearer_exchange": 401,
            "suspended_bearer_exchange": 401,
        }),
        json.dumps({
            "case": "fault_injection_and_recovery",
            "fault_injected_status": 503,
            "fault_recovered_status": 200,
            "recovered_webview_me": 200,
        }),
    ]


class BrowserSessionExchangeIsolation(unittest.TestCase):
    def test_scoped_supplemental_binding_keeps_mobile_pkce_intact(self):
        fid = "expo-mobile-app-webview-bridge"
        exchange = path("browser-session-exchange")
        pkce = dict(path("pkce-google-oauth"), profile="guest")

        self.assertEqual(
            qa_paths.supplemental_case(fid, exchange, []),
            isolated_qa.BROWSER_SESSION_EXCHANGE,
        )
        # Keep existing mobile-pkce-oauth isolated_case contract intact.
        self.assertIsNone(qa_paths.isolated_case(fid, exchange, []))
        self.assertEqual(qa_paths.isolated_case(fid, pkce, []), isolated_qa.MOBILE_PKCE_OAUTH)

        for other in ("pkce-google-oauth", "webview-bridge-sync", "android-local-network-and-dev-home"):
            self.assertIsNone(qa_paths.supplemental_case(fid, path(other), []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", exchange, []))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow"):
            self.assertIsNone(qa_paths.supplemental_case(fid, exchange, [extra]))

        self.assertFalse(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True},
                isolated_qa.BROWSER_SESSION_EXCHANGE,
            )
        )
        self.assertTrue(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True, "browser_session_qa": True},
                isolated_qa.BROWSER_SESSION_EXCHANGE,
            )
        )

    def test_unupgraded_worker_blocked_and_upgraded_worker_resumes_wait_guard_early(self):
        fid = "expo-mobile-app-webview-bridge"
        exchange = path("browser-session-exchange")
        io = catalog([exchange], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER

        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{fid}/browser-session-exchange"],
            ["isolated_qa:browser-session-exchange"],
        )

        io.agents[0]["instructions"] += "\n" + qa_paths.BROWSER_SESSION_MARKER
        initial = dispatch(io)
        self.assertEqual(initial["dispatched"], 1, initial)
        item, = sessions(io)
        meta = item["metadata"]
        old_ticket = meta["mtw_ticket"]
        meta["mtw_consumed"] = old_ticket
        meta["mtw_result"] = old_ticket + ":wait_guard"
        meta["mtw_qa_retry"] = json.dumps(dict(
            ticket=old_ticket,
            reason="wait_guard",
            count=2,
            retry_at=int(io.now().timestamp()) + 3600,
        ))
        item.update(status="todo", assignee_id=None)
        io.runs[item["id"]][0]["status"] = "completed"

        # Without the marker, the existing wait_guard session must not be dispatched to an old worker.
        io.agents[0]["instructions"] = io.agents[0]["instructions"].replace(
            "\n" + qa_paths.BROWSER_SESSION_MARKER, ""
        )
        held = dispatch(io)
        self.assertEqual(held["dispatched"], 0, held)
        self.assertEqual(meta["mtw_ticket"], old_ticket)

        # Once upgraded, wait_guard backoff is bypassed immediately and a fresh ticket is issued.
        io.agents[0]["instructions"] += "\n" + qa_paths.BROWSER_SESSION_MARKER
        resumed = dispatch(io)
        self.assertEqual(resumed["dispatched"], 1, resumed)
        self.assertNotEqual(meta["mtw_ticket"], old_ticket)

    def test_runner_rejects_missing_sha_mixed_cases_drift_and_remote(self):
        case = isolated_qa.BROWSER_SESSION_EXCHANGE
        sha = "a" * 40
        with patch.object(isolated_qa, "versions") as versions:
            with self.assertRaisesRegex(ValueError, "supplement requires"):
                isolated_qa.execute(Path.cwd(), [case])
            with self.assertRaisesRegex(ValueError, "invalid selection"):
                isolated_qa.execute(Path.cwd(), [case, "journey"], expected_sha=sha)
            versions.assert_not_called()
        with patch.object(isolated_qa, "versions", return_value={"deployed_sha": "b" * 40, "mode": "local"}):
            with self.assertRaisesRegex(ValueError, "version changed"):
                isolated_qa.execute(Path.cwd(), [case], expected_sha=sha)
        with patch.object(isolated_qa, "versions", return_value={"deployed_sha": sha, "mode": "remote"}):
            with self.assertRaisesRegex(ValueError, "managed local deployment"):
                isolated_qa.execute(Path.cwd(), [case], expected_sha=sha)

    @qa_samples.with_samples
    def test_backend_runner_uses_isolated_guard_and_enforces_complete_proof(self):
        case = isolated_qa.BROWSER_SESSION_EXCHANGE
        compile(qa_samples.sample("browser-session-exchange-backend.py"), "test_mtw_browser_session_exchange.py", "exec")
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "src/backend"
            (backend / "tests").mkdir(parents=True)
            report = backend.parent / (case + ".xml")
            proof = backend.parent / "browser-session-proof.ndjson"
            full_xml = "<testsuite>" + "".join(
                f'<testcase name="{name}"/>' for name in isolated_qa.BROWSER_SESSION_EXCHANGE_CASES
            ) + "</testsuite>"

            def fake_run(args, cwd, env):
                self.assertEqual(cwd, backend)
                self.assertIn("-I", args)
                self.assertIn(isolated_qa.HERE / "isolated_guard.py", args)
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
                self.assertEqual(args[-1], "tests/test_mtw_browser_session_exchange.py")
                report.write_text(full_xml, encoding="utf8")
                proof.write_text("\n".join(_full_proof_lines()) + "\n", encoding="utf8")
                return subprocess.CompletedProcess(args, 0)

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(case, backend, Path(sys.executable), {})
            self.assertEqual(details["pytest"], 3)
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertEqual(
                details["exchange_proof"]["same_origin_and_logout_isolation"]["webview_me_after_logout"],
                401,
            )
            self.assertEqual(
                details["exchange_proof"]["same_origin_and_logout_isolation"]["native_me_after_webview_logout"],
                200,
            )
            self.assertEqual(details["exchange_proof"]["rejections"]["cross_site_exchange"], 403)
            self.assertEqual(details["exchange_proof"]["rejections"]["non_bearer_dokisession_exchange"], 401)
            self.assertEqual(details["exchange_proof"]["fault_injection_and_recovery"]["fault_injected_status"], 503)

            # Re-running against an existing fixture must fail instead of overwriting.
            with self.assertRaises(FileExistsError):
                isolated_qa.run_backend(case, backend, Path(sys.executable), {})

        # Incomplete backend cases or tampered proof must be rejected.
        for mutate in ("missing_case", "missing_proof", "bad_status"):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "src/backend"
                (backend / "tests").mkdir(parents=True)
                report = backend.parent / (case + ".xml")
                proof = backend.parent / "browser-session-proof.ndjson"
                names = (
                    isolated_qa.BROWSER_SESSION_EXCHANGE_CASES[:-1]
                    if mutate == "missing_case"
                    else isolated_qa.BROWSER_SESSION_EXCHANGE_CASES
                )
                report.write_text(
                    "<testsuite>" + "".join(f'<testcase name="{n}"/>' for n in names) + "</testsuite>",
                    encoding="utf8",
                )
                if mutate != "missing_proof":
                    lines = _full_proof_lines()
                    if mutate == "bad_status":
                        lines[1] = lines[1].replace('"cross_site_exchange": 403', '"cross_site_exchange": 200')
                    proof.write_text("\n".join(lines) + "\n", encoding="utf8")
                with patch.object(isolated_qa, "run", return_value=subprocess.CompletedProcess([], 0)):
                    with self.assertRaises(ValueError):
                        isolated_qa.run_backend(case, backend, Path(sys.executable), {})

    @qa_samples.with_samples
    def test_frontend_bridge_helper_writes_isolated_test_and_enforces_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/lib").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=7) as run_vitest:
                proof = isolated_qa.run_browser_session_frontend(frontend, {})
            self.assertEqual(proof, {
                "frontend_vitest": 7,
                "bridge_exchange_cases": 3,
                "bridge_fault_recovery": True,
                "console_errors": [],
            })
            files = run_vitest.call_args.args[2]
            self.assertEqual(files, [
                "tests/unit/lib/mobile-native-bridge.test.ts",
                "tests/unit/lib/mobile-native-bridge.mtw-browser-session.test.ts",
            ])
            written = (frontend / files[1]).read_text(encoding="utf8")
            self.assertIn("/api/auth/browser-session", written)
            self.assertIn("status: 503", written)

        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/lib").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=4):
                with self.assertRaisesRegex(ValueError, "incomplete browser-session frontend"):
                    isolated_qa.run_browser_session_frontend(frontend, {})

    @with_handbook
    def test_doki_instructions_document_browser_session_exchange_and_preserve_guards(self):
        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        text = instructions.doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        self.assertIn(qa_paths.BROWSER_SESSION_MARKER, text.splitlines())
        self.assertIn("expo-mobile-app-webview-bridge / browser-session-exchange", text)
        self.assertIn("--case browser-session-exchange --expected-sha DEPLOYED_SHA", text)
        self.assertIn("不要放宽普通浏览器 /api/auth 写守卫", text)
        self.assertIn("mobile-pkce-oauth", text)
        self.assertEqual(instructions.doki_qa_instructions(dict(scope, branch="main"), "D:/repo", "D:/runtime"), "")


if __name__ == "__main__":
    unittest.main()
