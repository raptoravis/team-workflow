import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_accounts as accounts
import codex_account_runtime as launcher


class CodexAccounts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "account-runtime"
        self.root.mkdir()
        self.source = self.home / "selected"
        self.source.mkdir()
        self.fp = hashlib.sha256(b"selected-account").hexdigest()[:16]
        self.pin = dict(owner="owner", workspace="ws", agent_ids=["a"], codex_home=str(self.source),
                        account_fingerprint=self.fp, codex_executable="codex", epoch="before")
        (self.root / "binding.json").write_text(json.dumps(self.pin), encoding="utf-8")
        (self.root / "codex_account.py").write_text("# previous launcher\n", encoding="utf-8")
        self.state = dict(owner="owner", workspace="ws", project="p", bindings={"Dev": "rt"}, quota_recovery={"old": True})
        (self.home / "native.json").write_text(json.dumps(self.state), encoding="utf-8")
        self.runtime = dict(id="rt", profile_id="profile", provider="codex", owner_id="owner", workspace_id="ws", status="online")
        self.agent = dict(id="a", name="Dev", owner_id="owner", workspace_id="ws", runtime_id="rt", status="idle")
        self.calls = []

    def api(self, *args):
        self.calls.append(args)
        if args == ("runtime", "list"):
            return [self.runtime]
        if args == ("runtime", "profile", "list"):
            return [dict(id="profile", fixed_args=[str(self.root / "codex_account.py")])]
        if args == ("agent", "get", "a"):
            return dict(self.agent)
        if args == ("user", "profile", "get"):
            return dict(id="owner")
        self.fail(args[:2])

    def binding(self, apply=False):
        with patch("native.native_state", return_value=copy.deepcopy(self.state)), \
                patch("workflow_admin.check_project"), patch("password_gate.require_update_authorization"), \
                patch.object(accounts, "read_limits", return_value=dict(accountId="selected-account", ordinaryUsageAllowed=True)):
            return accounts.bind(self.home, codex_home=self.source, apply=apply, cli=self.api)

    def test_preview_is_read_only_and_does_not_read_credentials(self):
        before = (self.root / "binding.json").read_bytes()
        original = Path.read_text
        def read(path, *args, **kwargs):
            if path.name == "auth.json":
                self.fail("Installer must use the account API, not credential files")
            return original(path, *args, **kwargs)
        with patch.object(Path, "read_text", new=read):
            result = self.binding()
        self.assertEqual(result["runtime_id"], "rt")
        self.assertEqual(result["account_fingerprint"], self.fp)
        self.assertEqual((self.root / "binding.json").read_bytes(), before)
        self.assertFalse((self.root / "account-switch.json").exists())
        self.assertFalse(any(c[:2] == ("agent", "update") for c in self.calls))

    def test_bind_changes_only_private_pin_and_invalidates_previous_probe(self):
        other = self.home / "another"
        other.mkdir()
        original = self.pin.copy()
        original["codex_home"] = str(other)
        (self.root / "binding.json").write_text(json.dumps(original), encoding="utf-8")
        result = self.binding(True)
        pin = json.loads((self.root / "binding.json").read_text(encoding="utf-8"))
        self.assertEqual(pin["codex_home"], str(self.source))
        self.assertEqual(pin["agent_ids"], ["a"])
        self.assertNotEqual(pin["epoch"], "before")
        self.assertEqual(result["nodes"], ["Dev"])
        self.assertNotIn("quota_recovery", json.loads((self.home / "native.json").read_text(encoding="utf-8")))
        self.assertFalse(any(c[:2] in (("agent", "update"), ("daemon", "restart")) for c in self.calls))

    def test_busy_agent_and_scope_drift_cannot_replace_pin(self):
        before = (self.root / "binding.json").read_bytes()
        for changes in (dict(status="running"), dict(owner_id="other"), dict(workspace_id="other"), dict(runtime_id="other")):
            self.agent.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.binding(True)
            self.assertEqual((self.root / "binding.json").read_bytes(), before)
            self.agent = dict(id="a", name="Dev", owner_id="owner", workspace_id="ws", runtime_id="rt", status="idle")

    def test_quota_and_selected_identity_must_be_verified(self):
        for response in (dict(accountId="selected-account", ordinaryUsageAllowed=False),
                         dict(accountId="selected-account"), dict(ordinaryUsageAllowed=True)):
            with self.subTest(response=response), patch.object(accounts, "read_limits", return_value=response), \
                    self.assertRaises(ValueError):
                accounts.account_proof(self.source)
        with patch.object(accounts, "read_limits", return_value=dict(accountId="other", ordinaryUsageAllowed=True)), \
                self.assertRaisesRegex(ValueError, "不一致"):
            accounts.account_proof(self.source, expected=self.fp)

    def test_orca_selection_is_explicit_and_local_without_selecting_global_default(self):
        appdata = self.home / "appdata"
        target = appdata / "orca/codex-accounts/account-id/home"
        target.mkdir(parents=True)
        payload = dict(ok=True, result=dict(codex=dict(accounts=[dict(id="account-id", email="selected@example.invalid",
                       providerAccountId="selected-account", managedHomeRuntime="host")])))
        response = type("Response", (), dict(returncode=0, stdout=json.dumps(payload)))()
        with patch.dict(accounts.os.environ, {"APPDATA": str(appdata), "ORCA_CLI_COMMAND": "orca-test"}), \
                patch.object(accounts.sys, "platform", "win32"), patch.object(accounts.subprocess, "run", return_value=response) as run:
            selected = accounts.account_selection(account="SELECTED@example.invalid")
        self.assertEqual(Path(selected["home"]), target)
        self.assertEqual(selected["expected_fingerprint"], self.fp)
        self.assertEqual(run.call_args.args[0], ["orca-test", "account", "list", "--json"])
        for change in (dict(managedHomeRuntime="wsl"), dict(id="../escape")):
            payload["result"]["codex"]["accounts"][0].update(change)
            response.stdout = json.dumps(payload)
            with patch.dict(accounts.os.environ, {"ORCA_CLI_COMMAND": "orca-test"}), \
                    patch.object(accounts.subprocess, "run", return_value=response), self.assertRaises(ValueError):
                accounts.account_selection(account="selected@example.invalid")

    def test_update_preflight_rechecks_live_quota_and_identity_without_changing_pin(self):
        before = (self.root / "binding.json").read_bytes()
        for response in (dict(accountId="selected-account", ordinaryUsageAllowed=False),
                         dict(accountId="other-account", ordinaryUsageAllowed=True)):
            with self.subTest(response=response), patch.object(accounts, "read_limits", return_value=response), \
                    self.assertRaises(ValueError):
                accounts.preflight(self.home, self.state, [self.runtime], {"rt"}, self.api)
            self.assertEqual((self.root / "binding.json").read_bytes(), before)
        with patch.object(accounts, "read_limits", return_value=dict(accountId="selected-account", ordinaryUsageAllowed=True)):
            self.assertIsNone(accounts.preflight(self.home, self.state, [self.runtime], {"rt"}, self.api))
        self.assertEqual((self.root / "binding.json").read_bytes(), before)

    def test_unrelated_profile_and_shared_runtime_cannot_be_rebound(self):
        self.runtime.pop("profile_id")
        with self.assertRaisesRegex(ValueError, "共享 daemon"):
            self.binding(True)
        self.assertFalse((self.root / "account-switch.json").exists())

    def test_launcher_preserves_isolated_task_home_and_proves_actual_account(self):
        # Synthetic authentication fixture: no provider credential is used.
        (self.source / "auth.json").write_text(json.dumps(dict(tokens=dict(account_id="selected-account"))), encoding="utf-8")
        target = self.home / "task/codex-home"
        target.mkdir(parents=True)
        env = dict(CODEX_HOME=str(target), MULTICA_TASK_ID="task", MULTICA_AGENT_ID="a", MULTICA_WORKSPACE_ID="ws")
        launcher.prepare(self.pin, env, self.root)
        self.assertEqual(env["CODEX_HOME"], str(target))
        self.assertEqual((target / "auth.json").resolve(), self.source / "auth.json")
        evidence = json.loads((self.root / "account-evidence.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(evidence["account_fingerprint"], self.fp)
        with self.assertRaises(ValueError):
            launcher.prepare(self.pin, dict(env, MULTICA_WORKSPACE_ID="other"), self.root)
        with self.assertRaises(ValueError):
            launcher.prepare(dict(self.pin, account_fingerprint="different"), env, self.root)


if __name__ == "__main__":
    unittest.main()
