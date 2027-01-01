"""Mobile PKCE Google OAuth isolated runner dispatch, guard, and execution contracts."""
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


class MobilePkceOAuthIsolation(unittest.TestCase):
    def test_dispatch_binds_exact_pkce_path_and_requires_fixed_runner(self):
        fid = "expo-mobile-app-webview-bridge"
        pkce = path("pkce-google-oauth")
        pkce["profile"] = "guest"
        self.assertEqual(qa_paths.isolated_case(fid, pkce, []), isolated_qa.MOBILE_PKCE_OAUTH)
        self.assertIsNone(qa_paths.isolated_case(fid, path("webview-bridge-sync"), []))
        self.assertIsNone(qa_paths.isolated_case(fid, path("browser-session-exchange"), []))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow"):
            self.assertIsNone(qa_paths.isolated_case(fid, pkce, [extra]))
        self.assertFalse(qa_paths.runner_supported({"isolated_qa": True}, isolated_qa.MOBILE_PKCE_OAUTH))
        self.assertTrue(
            qa_paths.runner_supported({"isolated_qa": True, "fixed_qa": True}, isolated_qa.MOBILE_PKCE_OAUTH)
        )

    def test_existing_wait_guard_issue_is_reassigned_with_isolated_case_without_backoff(self):
        fid = "expo-mobile-app-webview-bridge"
        pkce = dict(path("pkce-google-oauth"), profile="guest")
        io = catalog([pkce], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        dispatch(io)
        item, = sessions(io)
        meta = item["metadata"]
        old_ticket = meta["mtw_ticket"]
        prior_claim = json.loads(meta["mtw_native_claim"])
        prior_claim.pop("isolated_case", None)
        meta["mtw_native_claim"] = json.dumps(prior_claim)
        meta["mtw_consumed"] = old_ticket
        meta["mtw_result"] = old_ticket + ":wait_guard"
        meta["mtw_qa_retry"] = json.dumps(dict(
            ticket=old_ticket,
            reason="wait_guard",
            count=22,
            retry_at=int(io.now().timestamp()) + 86400,
        ))
        item.update(status="todo", assignee_id=None)
        io.runs[item["id"]][0]["status"] = "completed"

        report = dispatch(io)
        self.assertEqual(report["dispatched"], 1, report)
        claim = json.loads(meta["mtw_native_claim"])
        self.assertEqual(claim["isolated_case"], isolated_qa.MOBILE_PKCE_OAUTH)
        self.assertNotEqual(claim["ticket"], old_ticket)

    def test_runner_rejects_unpinned_remote_and_mixed_cases(self):
        case = isolated_qa.MOBILE_PKCE_OAUTH
        sha = "a" * 40
        for mode, pin, cases in (
            ("local", None, [case]),
            ("remote", sha, [case]),
            ("local", sha, [case, "journey"]),
        ):
            with self.subTest(mode=mode, pin=pin, cases=cases):
                with patch.object(isolated_qa, "versions", return_value={"deployed_sha": sha, "mode": mode}):
                    with self.assertRaisesRegex(ValueError, "fixed paths require one case"):
                        isolated_qa.execute(Path.cwd(), cases, expected_sha=pin)

    def test_incomplete_backend_evidence_is_rejected(self):
        case = isolated_qa.MOBILE_PKCE_OAUTH
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "src/backend"
            (backend / "tests").mkdir(parents=True)
            partial = isolated_qa.MOBILE_PKCE_OAUTH_CASES[:-1]
            (backend.parent / (case + ".xml")).write_text(
                "<testsuite>" + "".join(f'<testcase name="{n}"/>' for n in partial) + "</testsuite>",
                encoding="utf8",
            )
            with patch.object(isolated_qa, "run", return_value=subprocess.CompletedProcess([], 0)):
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    isolated_qa.run_backend(case, backend, Path(sys.executable), {})

    @qa_samples.with_samples
    def test_frontend_bridge_helper_writes_isolated_test_and_enforces_complete_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/components").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=8) as run_vitest:
                proof = isolated_qa.run_mobile_pkce_frontend(frontend, {})
            self.assertEqual(proof, {
                "frontend_vitest": 8,
                "bridge_page_cases": 4,
                "bridge_fault_recovery": True,
                "console_errors": [],
            })
            files = run_vitest.call_args.args[2]
            self.assertEqual(files, [
                "tests/unit/auth/google.test.ts",
                "tests/unit/components/MobileAuthPage.mtw-pkce.test.tsx",
            ])
            written = (frontend / files[1]).read_text(encoding="utf8")
            self.assertIn("/api/auth/mobile/oauth/bind", written)
            self.assertIn("ux_mode: 'redirect'", written)

        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/components").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=4):
                with self.assertRaisesRegex(ValueError, "incomplete mobile PKCE frontend"):
                    isolated_qa.run_mobile_pkce_frontend(frontend, {})

    @qa_samples.with_samples
    def test_mobile_client_helper_requires_exact_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            mobile = Path(tmp) / "src/mobile"
            mobile.mkdir(parents=True)
            payload = json.dumps({
                "mobile_client_cases": 4,
                "mobile_client_checks": [
                    "pkce_s256_and_callback_url_parsing",
                    "concurrent_and_ttl_repeat_deduplication",
                    "unknown_and_failed_completion_recovery",
                    "bounded_fifo_cache_eviction",
                ],
            }).encode("utf8")
            with patch.object(isolated_qa, "run", return_value=subprocess.CompletedProcess([], 0, payload, None)):
                proof = isolated_qa.run_mobile_pkce_client(mobile, {})
            self.assertEqual(proof["mobile_client_cases"], 4)

        with tempfile.TemporaryDirectory() as tmp:
            mobile = Path(tmp) / "src/mobile"
            mobile.mkdir(parents=True)
            partial = json.dumps({"mobile_client_cases": 2, "mobile_client_checks": ["a", "b"]}).encode("utf8")
            with patch.object(isolated_qa, "run", return_value=subprocess.CompletedProcess([], 0, partial, None)):
                with self.assertRaisesRegex(ValueError, "incomplete mobile PKCE client"):
                    isolated_qa.run_mobile_pkce_client(mobile, {})

    @with_handbook
    def test_doki_instructions_document_mobile_pkce_oauth_without_weakening_guest_guard(self):
        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        text = instructions.doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        self.assertIn("mobile-pkce-oauth", text)
        self.assertIn("expo-mobile-app-webview-bridge / pkce-google-oauth", text)
        self.assertIn("不放宽 openGuestQA 的 /api/auth 守卫", text)


if __name__ == "__main__":
    unittest.main()
