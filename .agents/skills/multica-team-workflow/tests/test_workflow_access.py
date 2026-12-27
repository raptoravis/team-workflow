import copy
from functools import partial
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import warnings

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import password_gate as gate
import multica_api
import workflow_access as access
import workflow_credentials
from native_contract import control_description, CONTROL_STATUS
from native_autopilots import TITLES

SECRET = b"sample-phrase-in-fake-terminal-001"
OTHER = b"different-phrase-in-fake-terminal-002"


class SharedAccess(unittest.TestCase):
    def setUp(self):
        self.config = dict(workspace="ws", project="p")
        self.actor = "installer"
        self.roles = {"installer":"owner", "bob":"admin", "carol":"admin", "user":"member"}
        self.flow = dict(id="w", name="mtw:QA-Dev-Verify p", workspace_id="ws", project_ids=["p"],
                         owner_id="installer", steps=[dict(status_key=s) for s in sorted(access.REQUIRED)])
        self.ctrl = dict(id="ctrl", workspace_id="ws", project_id="p", creator_type="member", creator_id="installer",
                         status=CONTROL_STATUS, description=control_description("scope"),
                         metadata=dict(mtw_native_scope="scope", mtw_dispatcher_id="dispatch"))
        self.rule = dict(id="dev-rule", workspace_id="ws", project_id="p", title=TITLES["dev"], status="active",
                         created_by_type="member", created_by_id="installer", assignee_type="agent", assignee_id="dispatch",
                         execution_mode="run_only", description="MTW_NATIVE_DISPATCH scope do one pass")
        self.comments = {}
        self.writes = []
        self.mock = self.enterContext(patch.object(access, "read_password", return_value=SECRET))
        # Never read or write the developer's credential store, even on Windows.
        self.store = {}
        self.credentials = self.enterContext(patch.object(access, "workflow_credentials"))
        self.credentials.read.side_effect = self.store.get
        self.credentials.save.side_effect = self.store.__setitem__
        self.credentials.forget.side_effect = lambda target: self.store.pop(target, None)
        self.enterContext(patch.dict(os.environ, MULTICA_AGENT_ID="", MULTICA_RUN_ID="", MULTICA_TASK_ID=""))
        # Exercise real signatures. Keep repeated scenario tests light; test production KDF separately.
        real = hashlib.scrypt
        self.enterContext(patch.object(access.hashlib, "scrypt", side_effect=lambda pw, **kw:
                                      real(pw, **dict(kw, n=1024))))

    def api(self, *cmd, stdin=None):
        if cmd == ("user", "profile", "get"):
            return {"id":self.actor}
        if cmd == ("workspace", "member", "list"):
            return [dict(user_id=k, role=v) for k,v in self.roles.items()]
        if cmd == ("project", "workflow", "get", "p"):
            return dict(uses_default=False, workflow=dict(id="w"))
        if cmd == ("workflow", "get", "w"):
            return copy.deepcopy(self.flow)
        if cmd[:2] == ("issue", "list"):
            return dict(issues=[self.ctrl], has_more=False)
        if cmd == ("issue", "get", "ctrl"):
            return copy.deepcopy(self.ctrl)
        if cmd[:3] == ("issue", "comment", "list"):
            self.assertEqual(cmd[3], "ctrl")
            if "--thread" in cmd:
                return [copy.deepcopy(self.comments[cmd[5]])]
            return copy.deepcopy(list(self.comments.values()))
        if cmd == ("autopilot", "list"):
            return dict(autopilots=[self.rule])
        if cmd == ("autopilot", "get", "dev-rule"):
            return dict(autopilot=copy.deepcopy(self.rule))
        self.writes.append((cmd, stdin))
        if cmd[:3] == ("issue", "comment", "add"):
            key = str(len(self.comments)+1)
            self.comments[key] = dict(id=key, issue_id="ctrl", author_id=self.actor, author_type="member",
                                      revision=1, content=stdin)
        elif cmd[:3] == ("issue", "comment", "update"):
            row = self.comments[cmd[3]]
            self.assertEqual(row["revision"], int(cmd[5]))
            row.update(revision=row["revision"]+1, content=stdin)
        elif cmd[:3] == ("workflow", "update", "w"):
            if "--description" in cmd:
                self.flow["description"] = cmd[cmd.index("--description")+1]
            if "--steps-file" in cmd:
                self.flow["steps"] = json.loads(Path(cmd[-1]).read_text())
        elif cmd[:3] == ("autopilot", "update", "dev-rule"):
            self.rule.update(status=cmd[-1])
        else:
            raise AssertionError(cmd)

    def call(self, action, **kw):
        return access.manage(self.config, action, api=self.api, **kw)

    def apply(self, action, **kw):
        dry = self.call(action, **kw)
        return self.call(action, apply=True, confirm=dry["confirm"], **kw)

    def test_default_off_owner_only_and_wrong_password(self):
        self.actor = "bob"
        for action in ("set-password", "revoke", "takeover"):
            with self.assertRaises(ValueError):
                self.call(action)
        self.assertFalse(self.writes)
        self.actor = "installer"
        self.assertNotIn("password", self.call("set-password")["changes"])
        self.mock.assert_not_called()
        self.apply("set-password")
        self.actor = "bob"
        self.mock.return_value = OTHER
        for action, kw in (("takeover", {}), ("edit", {"description":"try"})):
            with self.assertRaisesRegex(ValueError, "密码不正确"):
                self.apply(action, **kw)
        self.assertEqual(len(self.writes), 2)
        self.assertNotIn(SECRET.decode(), str(self.writes))
        self.assertNotIn(OTHER.decode(), str(self.writes))

    def test_single_edit_never_grants_persistent_access(self):
        self.apply("set-password")
        self.actor = "bob"
        self.apply("edit", description="new", order=sorted(access.REQUIRED, reverse=True))
        self.assertEqual(self.flow["description"], "new")
        self.assertIsNone(self.call("status")["manager"])
        self.mock.return_value = OTHER
        with self.assertRaises(ValueError):
            self.apply("edit", description="next")
        self.assertEqual(self.flow["owner_id"], "installer")

    def test_takeover_replacement_replay_and_revoke(self):
        self.apply("set-password")
        self.actor = "bob"
        self.apply("takeover")
        first = self.comments["1"]["content"]
        self.mock.reset_mock()
        self.apply("edit", lane="dev", status="paused")
        self.assertEqual(self.rule["status"], "paused")
        self.mock.assert_called_once()
        self.actor = "carol"
        self.apply("takeover")
        self.actor = "bob"
        self.assertEqual(self.call("status")["manager"], "carol")
        self.assertTrue(self.call("edit", description="check")["requires_password"])
        self.comments["1"].update(content=first, revision=4)
        self.assertIsNone(self.call("status")["manager"])
        self.actor = "installer"
        self.apply("revoke")
        self.actor = "carol"
        with self.assertRaises(ValueError):
            self.call("edit", description="check")

    def test_rotation_invalidates_old_key_and_long_term_access(self):
        self.apply("set-password")
        self.actor = "bob"
        self.apply("takeover")
        with self.assertRaises(ValueError):
            self.apply("set-password")
        self.actor = "installer"
        self.mock.return_value = OTHER
        self.apply("set-password")
        self.actor = "bob"
        self.mock.return_value = SECRET
        with self.assertRaisesRegex(ValueError, "密码不正确"):
            self.apply("edit", description="check")
        self.mock.return_value = OTHER
        self.apply("edit", description="new password")

    def test_admin_changes_password_and_clears_takeover(self):
        self.apply("set-password")
        self.actor = "bob"
        self.apply("takeover")
        self.assertTrue(self.call("change-password")["requires_password"])
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        self.apply("change-password")
        self.mock.side_effect = None
        self.assertIsNone(self.call("status")["manager"])
        self.assertEqual(self.call("status")["owner"], "installer")
        self.mock.return_value = SECRET
        with self.assertRaisesRegex(ValueError, "密码不正确"):
            self.apply("edit", description="rejected")
        self.mock.return_value = OTHER
        self.apply("edit", description="approved")
        self.assertEqual(self.flow["description"], "approved")
        self.assertNotIn(SECRET.decode(), str(self.writes))
        self.assertNotIn(OTHER.decode(), str(self.writes))
        with self.assertRaises(ValueError):
            self.apply("revoke")

    def test_multiple_rotations_and_installer_recovery(self):
        self.apply("set-password")
        self.actor = "bob"
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        self.apply("set-password")
        self.actor = "carol"
        third = b"third-demo-terminal-secret-003"
        self.mock.side_effect = [OTHER, third, third]
        self.apply("change-password")
        self.mock.side_effect = None
        self.mock.return_value = third
        self.apply("takeover")
        self.assertEqual(self.call("status")["manager"], "carol")
        self.actor = "installer"
        self.mock.side_effect = [SECRET, SECRET]
        self.apply("set-password")
        self.mock.side_effect = None
        self.actor = "carol"
        with self.assertRaisesRegex(ValueError, "密码不正确"):
            self.apply("takeover")
        self.mock.return_value = SECRET
        self.apply("takeover")

    def test_rotation_rejects_missing_wrong_same_mismatched_and_non_admin(self):
        with self.assertRaises(ValueError):
            self.call("change-password")
        self.apply("set-password")
        self.actor = "bob"
        self.apply("takeover")
        before = copy.deepcopy(self.writes)
        for replies in ([OTHER], [SECRET, SECRET], [SECRET, OTHER, SECRET]):
            self.mock.side_effect = replies
            with self.assertRaises(ValueError):
                self.apply("change-password")
        self.actor = "user"
        with self.assertRaises(ValueError):
            self.apply("change-password")
        self.assertEqual(self.writes, before)
        self.actor = "installer"
        self.assertEqual(self.call("status")["manager"], "bob")

    def test_tampered_rotation_never_falls_back_to_the_old_password(self):
        self.apply("set-password")
        self.actor = "carol"
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        self.apply("change-password")
        self.mock.side_effect = None
        self.comments["1"]["revision"] += 1
        with self.assertRaisesRegex(ValueError, "轮换记录校验失败"):
            self.apply("takeover")
        self.actor = "installer"
        self.apply("revoke")
        self.assertFalse(self.call("status")["enabled"])

    def test_rotation_rechecks_after_input_and_after_allocating_slot(self):
        self.apply("set-password")
        self.actor = "bob"
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        original = access.create_record
        def demote(*args, **kwargs):
            result = original(*args, **kwargs)
            self.roles["bob"] = "member"
            return result
        with patch.object(access, "create_record", side_effect=demote), self.assertRaises(ValueError):
            self.apply("change-password")
        self.assertEqual(self.comments["1"]["revision"], 1)
        self.mock.side_effect = None
        self.actor = "carol"
        self.apply("takeover")
        self.assertEqual(self.call("status")["manager"], "carol")

    def test_modified_or_impersonated_owner_anchor_is_not_trusted(self):
        self.apply("set-password")
        self.actor = "bob"
        anchor = self.comments["2"]
        for delta in ({"revision":2}, {"author_id":"bob"}, {"source_task_id":"agent"}):
            with patch.dict(anchor, delta), self.assertRaisesRegex(ValueError, "尚未设置"):
                self.apply("takeover")
        self.assertEqual(len(self.writes), 2)

    def test_member_agent_and_demoted_manager_cannot_edit(self):
        self.apply("set-password")
        self.actor = "user"
        with self.assertRaises(ValueError):
            self.apply("takeover")
        self.actor = "bob"
        self.apply("takeover")
        with patch.dict(os.environ, MULTICA_TASK_ID="automated"), self.assertRaises(ValueError):
            self.apply("edit", description="x")
        self.roles["bob"] = "member"
        with self.assertRaises(ValueError):
            self.apply("edit", description="x")
        with self.assertRaises(ValueError):
            self.apply("cleanup")

    def test_recheck_after_password_prevents_stale_write(self):
        self.apply("set-password")
        self.actor = "bob"
        def change(prompt):
            self.flow["description"] = "changed by a different writer"
            return SECRET
        self.mock.side_effect = change
        with self.assertRaisesRegex(ValueError, "发生变化"):
            self.apply("edit", description="stale")
        self.assertEqual(len(self.writes), 2)

    def test_preview_cannot_be_reused_after_expiry_or_account_change(self):
        self.apply("set-password")
        self.actor = "bob"
        with patch.object(access.time, "time", return_value=1000):
            preview = self.call("takeover")
        with patch.object(access.time, "time", return_value=1600), self.assertRaisesRegex(ValueError, "重新预览"):
            self.call("takeover", apply=True, confirm=preview["confirm"])
        self.actor = "carol"
        with patch.object(access.time, "time", return_value=1005), self.assertRaisesRegex(ValueError, "重新预览"):
            self.call("takeover", apply=True, confirm=preview["confirm"])

    def test_held_rules_cannot_be_resumed_with_password(self):
        self.apply("set-password")
        self.actor = "bob"
        self.rule.update(status="paused")
        self.ctrl["metadata"]["mtw_native_activation"] = "quota_blocked"
        with self.assertRaisesRegex(ValueError, "不能绕过"):
            self.apply("edit", lane="dev", status="active")
        self.assertEqual(self.rule["status"], "paused")

    def test_rule_and_workflow_guards(self):
        self.apply("set-password")
        self.actor = "bob"
        with self.assertRaises(ValueError):
            self.apply("edit", order=["todo"])
        self.rule.update(created_by_id="other")
        with self.assertRaises(ValueError):
            self.apply("edit", lane="dev", status="paused")
        self.flow["project_ids"].append("other")
        with self.assertRaises(ValueError):
            self.apply("takeover")

    def test_password_mismatch_and_no_echo_fallback(self):
        self.mock.side_effect = [SECRET, OTHER]
        with self.assertRaisesRegex(ValueError, "不一致"):
            self.apply("set-password")
        self.assertFalse(self.writes)

    def test_owner_edit_requires_valid_password(self):
        with self.assertRaisesRegex(ValueError, "尚未设置"):
            self.call("edit", description="x")
        self.apply("set-password")
        self.store.clear()
        self.mock.return_value = OTHER
        with self.assertRaisesRegex(ValueError, "密码不正确"):
            self.apply("edit", description="rejected")
        self.assertNotEqual(self.flow.get("description"), "rejected")
        self.mock.return_value = SECRET
        self.apply("edit", description="approved")
        self.assertEqual(self.flow["description"], "approved")
        self.mock.side_effect = AssertionError("saved edit password should be reused")
        self.apply("edit", description="approved again")

    def test_online_update_needs_fresh_signature_from_the_valid_password(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.assertRaisesRegex(ValueError, "尚未设置有效"):
            access.sign_update(self.config, access.update_challenge("wizard-update"), tmp / "none.json", api=self.api)
        self.apply("set-password")
        challenge = access.update_challenge("wizard-update")
        out = tmp / "proof.json"
        access.sign_update(self.config, challenge, out, api=self.api)
        self.assertNotIn(SECRET.decode(), out.read_text())
        proof = json.loads(out.read_text())
        self.assertEqual(access.verify_update(self.config, challenge, proof, api=self.api),
                         dict(valid=True, purpose="wizard-update", actor="installer"))
        with self.assertRaisesRegex(ValueError, "不符"):
            access.verify_update(self.config, access.update_challenge("wizard-update"), proof, api=self.api)
        with self.assertRaisesRegex(ValueError, "签名无效"):
            access.verify_update(self.config, challenge, dict(proof, signature="00" * 64), api=self.api)
        with patch.object(access.time, "time", return_value=time.time() + access.UPDATE_MAX_AGE + 1):
            with self.assertRaisesRegex(ValueError, "过期"):
                access.verify_update(self.config, challenge, proof, api=self.api)
        self.actor = "bob"
        with self.assertRaisesRegex(ValueError, "只有原安装管理员"):
            access.verify_update(self.config, challenge, proof, api=self.api)
        self.actor = "installer"
        self.store.clear()
        self.mock.return_value = OTHER
        with self.assertRaisesRegex(ValueError, "次数过多"):
            access.sign_update(self.config, access.update_challenge("x"), tmp / "wrong.json", api=self.api, attempts=2)
        self.assertFalse((tmp / "wrong.json").exists())
        self.assertFalse(self.store)
        # A rotated password invalidates proofs signed with the previous key.
        self.mock.return_value = None
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        self.apply("change-password")
        with self.assertRaisesRegex(ValueError, "不符"):
            access.verify_update(self.config, challenge, proof, api=self.api)

    def test_update_window_saves_once_and_gate_verifies_every_request(self):
        self.apply("set-password")
        self.store.clear()  # Existing install predating password storage.
        self.credentials.save.reset_mock()
        self.mock.reset_mock()
        self.mock.side_effect = [OTHER, SECRET]
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "native.json").write_text(json.dumps(self.config))
        captured = io.StringIO()

        def window(cmd):
            self.assertNotIn("--saved-only", cmd)
            self.assertNotIn(SECRET.decode(), str(cmd))
            access.authorize(self.config, challenge=cmd[cmd.index("--challenge") + 1],
                             out=cmd[cmd.index("--out") + 1], api=self.api)
            return "launched"

        with (
            patch("sys.stdout", captured), patch("sys.stderr", captured),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(gate, "native_context"),
            patch.object(gate.multica_api, "cli", side_effect=self.api),
            patch.object(gate, "launch_window", side_effect=window) as launch,
            patch.object(access, "verify_update", wraps=access.verify_update) as verify,
        ):
            self.assertTrue(gate.require_update_authorization(home, interactive=False, purpose="wizard-update"))
            self.assertEqual(self.mock.call_count, 2)
            self.assertEqual(self.credentials.save.call_count, 1)
            self.assertTrue(gate.require_update_authorization(home, interactive=False, purpose="work-window"))
            self.assertTrue(gate.require_update_authorization(home, interactive=True, purpose="wizard-update"))
            launch.assert_called_once()
            self.assertEqual(self.mock.call_count, 2)
            self.assertEqual(self.credentials.save.call_count, 1)
            self.assertEqual(verify.call_count, 3)
            self.assertEqual(len({call.args[1] for call in verify.call_args_list}), 3)
            for call in verify.call_args_list:
                self.assertNotIn(SECRET.decode(), str(call.args[2]))
        for value in (SECRET, OTHER):
            self.assertNotIn(value.decode(), captured.getvalue())
            self.assertNotIn(value.decode(), str(self.writes))
            self.assertNotIn(value.decode(), str(list(self.store)))

    def test_gate_reads_live_identity_at_signing_and_verification_even_in_wizard_session(self):
        self.apply("set-password")
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "native.json").write_text(json.dumps(self.config))
        reads = []

        def run(cmd, **kwargs):
            args = tuple(cmd[1:-2])
            if args[:1] == ("--workspace-id",):
                args = args[2:]
            if args == ("workspace", "get"):
                data = dict(id="ws", name="ws", slug="ws")
            elif args == ("project", "get", "p"):
                data = dict(id="p", workspace_id="ws")
            else:
                reads.append(args)
                data = self.api(*args)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data), stderr="")

        def update():
            return gate.require_update_authorization(home, interactive=False, purpose="wizard-update")

        with (
            patch.object(multica_api.subprocess, "run", side_effect=run),
            patch.object(gate, "run_in_terminal", side_effect=AssertionError("unexpected prompt")),
            multica_api.api_session() as preview,
        ):
            self.addCleanup(multica_api.profile.reset, multica_api.profile.set(None))
            self.addCleanup(multica_api.workspace_id.reset, multica_api.workspace_id.set("ws"))
            multica_api.cli("user", "profile", "get")
            multica_api.cli("workspace", "member", "list")
            self.actor = "bob"
            with self.assertRaisesRegex(ValueError, "只有原安装管理员"):
                update()
            self.credentials.read.assert_not_called()
            self.assertIs(multica_api.current_session(), preview)
            self.actor = "installer"
            write = access.write_proof

            def demote_after_signing(*args):
                write(*args)
                self.roles["installer"] = "member"

            with patch.object(access, "write_proof", side_effect=demote_after_signing):
                with self.assertRaisesRegex(ValueError, "只有当前工作区管理员"):
                    update()
            self.assertEqual(reads.count(("user", "profile", "get")), 4)
            self.assertEqual(reads.count(("workspace", "member", "list")), 4)
            self.assertIs(multica_api.current_session(), preview)

    def test_switched_manager_cannot_access_credentials_for_the_previewing_actor(self):
        self.apply("set-password")
        self.actor = "bob"
        self.apply("takeover")
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (home / "native.json").write_text(json.dumps(self.config))

        def prompt(cmd, **kwargs):
            # The CLI account can also change between the cache miss and opening the terminal.
            self.actor = "bob"
            access.main(cmd[cmd.index("--workflow-access") + 1:])
            return True

        for initial_actor in ("bob", "installer"):
            self.actor = initial_actor
            self.store.clear()
            self.credentials.reset_mock()
            self.mock.reset_mock()
            with (
                self.subTest(initial_actor=initial_actor),
                patch.object(gate, "native_context"),
                patch.object(gate.multica_api, "cli", side_effect=self.api),
                patch.object(access, "check_scope"),
                patch.object(access, "authorize", side_effect=partial(access.authorize, api=self.api)),
                patch.object(sys.stdin, "isatty", return_value=True),
                patch.object(gate, "run_in_terminal", side_effect=prompt) as window,
            ):
                with self.assertRaisesRegex(ValueError, "账号"):
                    gate.require_update_authorization(home, interactive=False, purpose="wizard-update",
                                                      expected_actor="installer")
                self.assertEqual(window.call_count, int(initial_actor == "installer"))
                self.assertEqual(self.credentials.read.call_count, int(initial_actor == "installer"))
                self.mock.assert_not_called()
                self.assertEqual(self.credentials.save.call_count, 0)
                self.assertEqual(len(self.store), 0)

    def test_account_change_during_input_does_not_persist_the_password(self):
        self.apply("set-password")
        self.actor = "bob"
        self.apply("takeover")
        self.actor = "installer"
        self.store.clear()
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proof.json"

        def switch_actor(prompt):
            self.actor = "bob"
            return SECRET

        self.mock.side_effect = switch_actor
        with self.assertRaisesRegex(ValueError, "账号"):
            access.sign_update(self.config, access.update_challenge("wizard-update"), out, api=self.api)
        self.assertFalse(out.exists())
        self.assertEqual(len(self.store), 0)
        self.actor = "installer"
        with self.assertRaisesRegex(ValueError, "发生变化"):
            self.apply("edit", description="stale")
        self.assertEqual(len(self.store), 0)
        self.assertNotIn("description", self.flow)

    def test_update_uses_selected_profile_for_saved_password_prompt_and_verification(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config["profile"] = "original"
        (home / "native.json").write_text(json.dumps(self.config))
        self.apply("set-password")
        seen = []

        def check(config):
            seen.append((config.get("profile"), multica_api.profile.get()))

        def window(cmd, **kwargs):
            access.main(cmd[cmd.index("--workflow-access") + 1:])
            return True

        with (
            patch.object(gate.multica_api, "check_scope", side_effect=check),
            patch.object(access, "check_scope"),
            patch.object(gate.multica_api, "cli", side_effect=self.api),
            patch.object(access, "authorize", side_effect=partial(access.authorize, api=self.api)),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(gate, "run_in_terminal", side_effect=window) as prompt,
        ):
            self.addCleanup(multica_api.profile.reset, multica_api.profile.set("selected"))
            for selected in ("selected", ""):
                for _ in range(2):
                    self.assertTrue(gate.require_update_authorization(
                        home, interactive=False, purpose="wizard-update", profile=selected))
                self.assertEqual(seen[-4:], [(selected or None, selected or None)] * 4)
            self.assertEqual(prompt.call_count, 2)
            self.assertEqual(len(self.store), 3)
            self.assertEqual(json.loads((home / "native.json").read_text()), self.config)

    def test_saved_only_is_bound_to_live_workflow_account_and_profile(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proof.json"

        def attempt():
            return access.authorize(self.config, challenge=access.update_challenge("work-window"),
                                    out=out, api=self.api, saved_only=True)

        self.assertFalse(attempt()["enabled"])
        self.credentials.read.assert_not_called()
        self.apply("set-password")
        self.assertTrue(attempt()["signed"])
        out.unlink()
        with patch.dict(self.config, profile="other"):
            self.assertFalse(attempt()["signed"])
        self.actor = "bob"
        self.credentials.read.reset_mock()
        with self.assertRaisesRegex(ValueError, "只有原安装管理员"):
            attempt()
        self.credentials.read.assert_not_called()
        self.apply("takeover")
        self.assertFalse(attempt()["signed"])
        self.assertFalse(out.exists())
        self.actor = "installer"
        self.apply("revoke")
        self.assertFalse(self.store)
        self.assertFalse(attempt()["enabled"])
        self.assertFalse(out.exists())

    def test_remote_rotation_discards_stale_password_without_spending_a_retry(self):
        self.apply("set-password")
        self.actor = "bob"
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        self.apply("change-password")
        self.actor = "installer"
        out = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proof.json"
        challenge = access.update_challenge("wizard-update")
        self.mock.reset_mock()
        self.assertFalse(access.sign_update(self.config, challenge, out, api=self.api, saved_only=True)["signed"])
        self.mock.assert_not_called()
        self.assertFalse(self.store)
        self.assertFalse(out.exists())
        self.mock.side_effect = [OTHER]
        access.sign_update(self.config, challenge, out, api=self.api, attempts=1)
        self.mock.assert_called_once()
        self.assertTrue(access.verify_update(self.config, challenge, json.loads(out.read_text()), api=self.api)["valid"])
        self.assertTrue(access.sign_update(self.config, access.update_challenge("x"), out,
                                           api=self.api, saved_only=True)["signed"])

    def test_mandatory_first_password_retries_and_never_resets(self):
        self.mock.side_effect = [SECRET, OTHER, SECRET, SECRET]
        self.assertTrue(access.ensure_password(self.config, api=self.api))
        before = copy.deepcopy(self.comments)
        self.mock.side_effect = AssertionError("must not prompt again")
        self.assertFalse(access.ensure_password(self.config, api=self.api))
        self.assertEqual(self.comments, before)
        self.actor = "bob"
        self.comments.clear()
        with self.assertRaisesRegex(ValueError, "尚未设置"):
            access.ensure_password(self.config, api=self.api)

    def test_authorize_sets_then_signs_only_in_a_terminal(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        out = tmp / "proof.json"
        challenge = access.update_challenge("wizard-update")
        with patch.object(access.sys, "stdin") as stdin:
            stdin.isatty.return_value = False
            with self.assertRaisesRegex(ValueError, "交互终端"):
                access.authorize(self.config, challenge=challenge, out=out, api=self.api)
            self.assertFalse(self.writes)
            stdin.isatty.return_value = True
            # Updating without an existing valid password MUST be refused; never create one on the fly.
            with self.assertRaises(access.MissingPasswordError):
                access.authorize(self.config, challenge=challenge, out=out, api=self.api)
            self.assertFalse(self.writes)
            self.assertFalse(out.exists())
            # Bootstrap authorize (no challenge) sets the mandatory initial password.
            setup_res = access.authorize(self.config, api=self.api)
            self.assertEqual(setup_res, dict(action="authorize", created=True))
            # Now an online update can sign with the valid password.
            result = access.authorize(self.config, challenge=challenge, out=out, api=self.api)
        self.assertEqual(result, dict(action="authorize", signed=True))
        self.assertTrue(access.verify_update(self.config, challenge, json.loads(out.read_text()), api=self.api)["valid"])

        # entry() records completion to --status-file on both success and failure before pausing.
        status_ok = tmp / "ok.json"
        with patch.object(access, "main", return_value=None):
            access.entry(["status", "--status-file", str(status_ok)])
        self.assertEqual(json.loads(status_ok.read_text()), dict(ok=True))
        status_err = tmp / "err.json"
        with patch.object(access, "main", side_effect=ValueError("bad")), self.assertRaises(SystemExit):
            access.entry(["status", "--status-file", str(status_err)])
        self.assertEqual(json.loads(status_err.read_text()), dict(ok=False, error="bad"))

    def test_base_scope_anchor_survives_explore_upgrade_takeover_and_rotation(self):
        # Password configured before mtw_explore_id existed on CONTROL must remain valid after upgrade.
        self.apply("set-password")
        self.ctrl["metadata"]["mtw_explore_id"] = "explore-node"
        self.assertTrue(self.call("status")["enabled"])

        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        challenge = access.update_challenge("wizard-update")
        out = tmp / "proof.json"
        access.sign_update(self.config, challenge, out, api=self.api)
        self.assertTrue(access.verify_update(self.config, challenge, json.loads(out.read_text()), api=self.api)["valid"])

        self.actor = "bob"
        self.apply("takeover")
        self.assertEqual(self.call("status")["manager"], "bob")
        challenge_bob = access.update_challenge("work-window")
        out_bob = tmp / "proof-bob.json"
        access.sign_update(self.config, challenge_bob, out_bob, api=self.api)
        self.assertEqual(
            access.verify_update(self.config, challenge_bob, json.loads(out_bob.read_text()), api=self.api),
            dict(valid=True, purpose="work-window", actor="bob"),
        )

        self.actor = "carol"
        self.mock.side_effect = [SECRET, OTHER, OTHER]
        self.apply("change-password")
        self.mock.side_effect = None
        self.mock.return_value = OTHER
        self.assertIsNone(self.call("status")["manager"])
        self.apply("takeover")
        self.assertEqual(self.call("status")["manager"], "carol")
        self.assertNotIn(SECRET.decode(), str(self.writes))
        self.assertNotIn(OTHER.decode(), str(self.writes))

    def test_cli_entry_rejects_password_flags_and_conflicting_scope_options(self):
        import io
        import wizard

        for bad_argv in (
            ["status", "--workspace", "ws", "--project", "p", "--password", "12345678"],
            ["set-password", "--workspace", "ws", "--project", "p", "--password=12345678"],
            ["authorize", "--workspace", "ws", "--project", "p", "--passwd", "12345678"],
            ["status", "--state-dir", "some-dir", "--workspace", "ws"],
            ["status", "--workspace", "ws"],
        ):
            with self.subTest(argv=bad_argv), patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as exc:
                wizard.main(["--workflow-access", *bad_argv])
            self.assertNotEqual(exc.exception.code, 0)
        self.assertFalse(self.writes)

        with patch.object(access.sys, "stdin") as stdin:
            stdin.isatty.return_value = True
            with self.assertRaisesRegex(ValueError, "同时指定"):
                access.authorize(self.config, challenge=access.update_challenge("x"), out=None, api=self.api)
            with self.assertRaisesRegex(ValueError, "同时指定"):
                access.authorize(self.config, challenge=None, out=Path("out.json"), api=self.api)


class InputAndKey(unittest.TestCase):
    def test_native_keyrings_only_on_mac_and_linux(self):
        for platform, backend in (("darwin", "macOS"), ("linux", "SecretService")):
            saved = {}
            native = Mock()
            native.get_password.side_effect = lambda name, user: saved.get((name, user))
            native.set_password.side_effect = lambda name, user, value: saved.__setitem__((name, user), value)
            native.delete_password.side_effect = lambda name, user: saved.pop((name, user))
            module = Mock()
            module.Keyring.return_value = native
            with (
                self.subTest(platform=platform),
                patch.object(sys, "platform", platform),
                patch.dict(os.environ, MTW_REMEMBER_PASSWORD="1", PYTHON_KEYRING_BACKEND="untrusted"),
                patch.dict(sys.modules, {"keyring.backends." + backend: module}),
                patch("sys.stderr", io.StringIO()) as stderr,
            ):
                self.assertIsNone(workflow_credentials.read("one"))
                value = SECRET + "✓".encode()
                workflow_credentials.save("one", value)
                self.assertTrue(workflow_credentials.read("one") == value)
                self.assertIsNone(workflow_credentials.read("two"))
                workflow_credentials.forget("one")
                self.assertFalse(saved)
                native.get_password.side_effect = RuntimeError(SECRET.decode())
                native.set_password.side_effect = RuntimeError(SECRET.decode())
                self.assertIsNone(workflow_credentials.read("one"))
                workflow_credentials.save("one", value)
                self.assertIn("无法保存", stderr.getvalue())
                self.assertNotIn(SECRET.decode(), stderr.getvalue())

    def test_disabled_or_unavailable_credential_manager_never_stores_in_plaintext(self):
        with (
            patch.object(workflow_credentials, "_wincred") as wincred,
            patch.object(workflow_credentials, "_keyring") as keyring,
            patch.dict(os.environ, MTW_REMEMBER_PASSWORD="0"),
        ):
            workflow_credentials.save("test", SECRET)
            self.assertIsNone(workflow_credentials.read("test"))
            wincred.assert_not_called()
            keyring.assert_not_called()
        stderr = io.StringIO()
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(workflow_credentials, "enabled", return_value=True),
            patch.object(workflow_credentials, "_wincred", side_effect=OSError(SECRET.decode())),
            patch("sys.stderr", stderr),
        ):
            self.assertIsNone(workflow_credentials.read("test"))
            workflow_credentials.save("test", SECRET)
            workflow_credentials.forget("test")
        self.assertIn("无法保存", stderr.getvalue())
        self.assertNotIn(SECRET.decode(), stderr.getvalue())

    def test_no_password_in_argv_or_fallback(self):
        with patch.object(sys.stdin, "isatty", return_value=False), self.assertRaises(ValueError):
            access.read_password("test")
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass",
                side_effect=lambda prompt: warnings.warn("no terminal", getpass.GetPassWarning)), self.assertRaises(ValueError):
            access.read_password("test")
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass",
                side_effect=EOFError), self.assertRaisesRegex(ValueError, "不能安全隐藏输入"):
            access.read_password("test")
        self.assertEqual(access.MIN_PASSWORD_LENGTH, 8)
        for invalid in (
            "",
            "x" * (access.MIN_PASSWORD_LENGTH - 1),
            "x" * 513,
            " 12345678",
            "12345678 ",
            "\t12345678",
            "12345678\n",
            "e\u0301" + "123456",  # 8 code points in NFD, but only 7 NFC characters
        ):
            with self.subTest(invalid_len=len(invalid)), patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.object(getpass, "getpass", return_value=invalid), self.assertRaises(access.PasswordInputError):
                access.read_password("test")
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass",
                return_value="x" * access.MIN_PASSWORD_LENGTH):
            self.assertEqual(access.read_password("test"), b"x" * access.MIN_PASSWORD_LENGTH)
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass",
                return_value="x" * 512):
            self.assertEqual(access.read_password("test"), b"x" * 512)
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass",
                return_value="pass phrase 8"):
            self.assertEqual(access.read_password("test"), b"pass phrase 8")
        # NFD and NFC forms of an 8-character password normalize to identical UTF-8 bytes.
        nfd_eight = "e\u0301" + "1234567"
        nfc_eight = "\u00e9" + "1234567"
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass", return_value=nfd_eight):
            raw_nfd = access.read_password("test")
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(getpass, "getpass", return_value=nfc_eight):
            raw_nfc = access.read_password("test")
        self.assertEqual(raw_nfd, raw_nfc)

    def test_production_scrypt_and_signing(self):
        seed = access.keypair(SECRET, "01"*16, {"workflow":"test"})
        seed.public_key().verify(seed.sign(b"test"), b"test")
