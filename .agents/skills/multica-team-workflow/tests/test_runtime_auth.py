import sys
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from runtime_auth import auth_context_message, codex_auth_context, persistent_auth_context, quota_block_message


class RuntimeAuth(unittest.TestCase):
    def test_account_specific_home_does_not_attest_daemon_identity(self):
        selected = Path.home() / "orca-test-accounts" / "selected" / "home"
        # Auth inspection must never open auth.json or read a token.
        with patch.object(Path, "read_text", side_effect=AssertionError("credentials must not be read")):
            context = codex_auth_context({"CODEX_HOME": str(selected)}, Path.home())
        self.assertEqual(Path(context["installer_home"]), selected.resolve())
        self.assertFalse(context["installer_uses_default_home"])
        self.assertFalse(context["runtime_account_verified"])
        self.assertIn("不一定使用此账户", auth_context_message(context))

    def test_default_home_is_also_not_proof_of_runtime_account(self):
        context = codex_auth_context({}, Path.home())
        self.assertTrue(context["installer_uses_default_home"])
        self.assertFalse(context["runtime_account_verified"])
        self.assertIn("尚未核对", auth_context_message(context))

    def test_historical_quota_error_does_not_label_current_account(self):
        message = quota_block_message()
        self.assertIn("历史 Run", message)
        self.assertIn("不代表当前所选账户没有额度", message)
        self.assertIn("--resume-native", message)

    def test_authorized_run_binding_survives_a_different_installer_account(self):
        selected = str(Path.home() / "account-selected")
        record = dict(runtime_id="runtime", selected_home=selected, selected_account_fingerprint="fp",
                      daemon_id="daemon", daemon_profile="desktop", user_authorized=True, runtime_run_verified=True,
                      verification=dict(runtime_id="runtime", run_id="run", task_id="task", account_fingerprint="fp",
                                        matches_selected_orca=True, auth_resolved_path=str(Path(selected)/"auth.json")))
        with patch.object(Path, "read_text", side_effect=AssertionError("credentials must not be read")):
            first = persistent_auth_context({}, "runtime", record, environ={})
            again = persistent_auth_context(dict(first, runtime_account_verified=True), "runtime", environ={"CODEX_HOME": str(Path.home()/"other")})
        self.assertEqual(first["expected_runtime"], again["expected_runtime"])
        self.assertEqual(again["last_verified_run"]["run_id"], "run")
        self.assertFalse(again["runtime_account_verified"])
        self.assertIn("期望目录不同", auth_context_message(again))
        self.assertNotIn("expected_runtime", persistent_auth_context(first, "different-runtime", record, environ={}))
        for change in ({"user_authorized":False}, {"runtime_run_verified":False}, {"selected_account_fingerprint":"other"}):
            self.assertNotIn("expected_runtime", persistent_auth_context({}, "runtime", dict(record, **change), environ={}))
