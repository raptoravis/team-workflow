import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import general_control
import general_patrol_setup
import password_gate as gate
import provision
import watchdog_setup
import work_window
import workflow_access


class PasswordGate(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / ".multica"

    def test_provision_profile_is_consistent_from_scope_check_through_apply(self):
        self.home.mkdir()
        path = self.home / "team.json"
        config = dict(workspace="ws", project="p", control_issue="ctrl", profile="saved")
        path.write_text(json.dumps(config))
        api = gate.multica_api
        self.addCleanup(api.profile.reset, api.profile.set(None))
        self.addCleanup(api.workspace_id.reset, api.workspace_id.set(None))
        seen = []

        def read(*args):
            seen.append(api.profile.get())
            return {
                ("workspace", "get"): dict(id="ws", name="ws", slug="ws"),
                ("project", "get", "p"): dict(id="p", workspace_id="ws"),
                ("user", "profile", "get"): dict(id="admin"),
            }[args]

        for extra, expected in ((["--profile", "selected"], "selected"), (["--profile="], None), ([], "saved")):
            with (
                self.subTest(profile=expected),
                patch.object(api, "cli", side_effect=read),
                patch.object(provision, "cli", side_effect=read),
                patch.object(gate, "require_update_authorization") as authorize,
                patch.object(provision, "team", side_effect=lambda *a, **kw: seen.append(api.profile.get())) as team,
            ):
                seen.clear()
                provision.main([str(path), *extra])
                authorize.assert_not_called()
                provision.main([str(path), *extra, "--apply"])
                self.assertEqual(set(seen), {expected})
                self.assertEqual([call.args[0].get("profile") for call in team.call_args_list], [expected] * 2)
                self.assertEqual(authorize.call_args.kwargs["profile"], expected or "")
                self.assertEqual(authorize.call_args.kwargs["expected_actor"], "admin")
                self.assertEqual(json.loads(path.read_text()), config)

    def test_macos_window_preserves_opt_out_in_the_new_login_shell(self):
        with (
            patch.object(gate.sys, "platform", "darwin"),
            patch.dict(gate.os.environ, MTW_PASSWORD_POPUP="1", MTW_REMEMBER_PASSWORD="0",
                       SSH_CONNECTION="", SSH_TTY=""),
            patch.object(gate.subprocess, "run") as run,
        ):
            self.assertEqual(gate.launch_window(["python", "/with spaces/wizard.py"]), "launched")
            self.assertIn("env MTW_REMEMBER_PASSWORD=0 python '/with spaces/wizard.py'", run.call_args.args[0][2])

    def test_linux_window_passes_arguments_directly_only_on_local_desktops(self):
        cmd = ["python", "/with spaces/wizard.py", "--state-dir", "/work/a & b", "--pause"]
        with (
            patch.object(gate.sys, "platform", "linux"),
            patch.dict(gate.os.environ, MTW_PASSWORD_POPUP="1", SSH_CONNECTION="", SSH_TTY="",
                       DISPLAY="", WAYLAND_DISPLAY=""),
            patch.object(gate.shutil, "which") as which,
            patch.object(gate.subprocess, "Popen") as popen,
        ):
            self.assertIsNone(gate.launch_window(cmd))
            with patch.dict(gate.os.environ, DISPLAY=":1", SSH_CONNECTION="remote"):
                self.assertIsNone(gate.launch_window(cmd))
            popen.assert_not_called()
            for terminal, flags in (("gnome-terminal", ["--wait", "--"]), ("konsole", ["--separate", "-e"]),
                                    ("xterm", ["-e"])):
                with self.subTest(terminal=terminal), patch.dict(gate.os.environ, DISPLAY=":1"):
                    which.side_effect = lambda name: "/bin/" + name if name == terminal else None
                    self.assertIs(gate.launch_window(cmd), popen.return_value)
                    popen.assert_called_once_with(["/bin/" + terminal, *flags, *cmd])
                    popen.reset_mock()

    def test_online_update_gate_requires_a_verified_password_proof(self):
        home = self.home
        home.mkdir(parents=True, exist_ok=True)
        (home / "native.json").write_text(json.dumps(dict(workspace="ws", project="p", control_issue="ctrl")))
        verified = []

        def fake_verify(h, prefix, challenge, proof_file, **kwargs):
            verified.append((challenge, json.loads(proof_file.read_text())))

        def signer(cmd, **kw):
            out = Path(cmd[cmd.index("--out") + 1])
            out.write_text(json.dumps(dict(challenge=cmd[cmd.index("--challenge") + 1])))
            return subprocess.CompletedProcess(cmd, 0)

        # 0) Missing active password on CONTROL: refuses immediately without opening a prompt or window.
        buf = io.StringIO()
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password",
                         side_effect=workflow_access.MissingPasswordError(gate.MISSING_MSG)),
            patch.object(gate, "launch_window", side_effect=AssertionError("must not open window")),
            patch.object(gate.subprocess, "run", side_effect=AssertionError("must not prompt")),
            patch("sys.stdout", buf),
        ):
            with self.assertRaisesRegex(ValueError, "尚未设置有效"):
                gate.require_update_authorization(home, interactive=False, purpose="wizard-update")
        self.assertIn(gate.ACTION_MARKER, buf.getvalue())
        self.assertIn("--workflow-access authorize --state-dir", buf.getvalue())

        # 0b) The uv helper checks permissions and tries the credential store without prompting,
        # and passes PYTHONUTF8=1 + errors="replace" so Windows pipes decode Chinese output safely.
        challenge = workflow_access.update_challenge("wizard-update")
        proof_file = home / "proof.json"
        with (
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate.subprocess, "run",
                         return_value=subprocess.CompletedProcess([], 0, stdout='{"enabled":false,"signed":false}', stderr="")) as uv_run,
        ):
            with self.assertRaises(workflow_access.MissingPasswordError):
                gate.check_valid_password(home, ["uv"], challenge, proof_file)
            self.assertIn("--saved-only", uv_run.call_args.args[0])
            self.assertEqual(uv_run.call_args.kwargs["errors"], "replace")
            self.assertEqual(uv_run.call_args.kwargs["env"]["PYTHONUTF8"], "1")
        with (
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate.subprocess, "run",
                         return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="只有原安装管理员或经密码授权的接管管理员可以更新线上设置")),
        ):
            with self.assertRaisesRegex(ValueError, "只有原安装管理员"):
                gate.check_valid_password(home, ["uv"], challenge, proof_file)
        with (
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate.subprocess, "run",
                         return_value=subprocess.CompletedProcess([], 0, stdout='{"signed":false}', stderr="")),
        ):
            self.assertFalse(gate.check_valid_password(home, ["uv"], challenge, proof_file))

        saved_commands = []

        def saved_uv(cmd, **kw):
            self.assertIn("--profile=selected", cmd)
            if "verify-update" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"valid":true,"actor":"installer"}', stderr="")
            self.assertIn("--saved-only", cmd)
            saved_commands.append(cmd)
            signer(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"signed":true}', stderr="")

        with (
            patch.object(gate, "crypto_prefix", return_value=["uv"]),
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate.subprocess, "run", side_effect=saved_uv),
            patch.object(gate, "run_in_terminal", side_effect=AssertionError("unnecessary prompt")),
        ):
            with self.assertRaisesRegex(ValueError, "账号"):
                gate.require_update_authorization(home, interactive=False, purpose="wizard-update",
                                                  profile="selected", expected_actor="other")
            self.assertIn("--expected-actor=other", saved_commands[-1])
            self.assertTrue(gate.require_update_authorization(home, interactive=False, purpose="wizard-update",
                                                             profile="selected", expected_actor="installer"))
            self.assertIn("--expected-actor=installer", saved_commands[-1])
            with patch.object(gate, "_verify", side_effect=ValueError("签名无效")):
                with self.assertRaisesRegex(ValueError, "签名无效"):
                    gate.require_update_authorization(home, interactive=False, purpose="work-window", profile="selected")

        # 1) Interactive: prompt in this terminal, then verify the signed proof for this very request.
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password", return_value=None),
            patch.object(gate.subprocess, "run", side_effect=signer),
            patch.object(gate, "_verify", side_effect=fake_verify),
        ):
            self.assertTrue(gate.require_update_authorization(home, interactive=True, purpose="wizard-update"))
        challenge, proof = verified[0]
        self.assertEqual(proof["challenge"], challenge)
        self.assertEqual(challenge.split(".")[1], "wizard-update")

        # 2) No proof written (wrong password, Ctrl+C or closed window): refused before any change.
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password", return_value=None),
            patch.object(gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)),
            patch.object(gate, "_verify", side_effect=AssertionError("nothing to verify")),
        ):
            with self.assertRaisesRegex(ValueError, "已拒绝更新线上设置"):
                gate.require_update_authorization(home, interactive=True, purpose="wizard-update")

        # 3) Non-interactive: a window is opened for the human; without one the update is refused with the marker.
        def window_signer(cmd):
            self.assertEqual(cmd[-1], "--pause")
            self.assertIn("--status-file", cmd)
            signer(cmd)
            return "launched"

        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password", return_value=None),
            patch.object(gate, "launch_window", side_effect=window_signer),
            patch.object(gate, "_verify", side_effect=fake_verify),
            patch.object(gate.time, "sleep"),
        ):
            self.assertTrue(gate.require_update_authorization(home, interactive=False, purpose="work-window"))

        # 3b) When the popup writes status_file on failure/cancel, wait_for exits promptly without timing out.
        def window_cancel(cmd):
            sf = Path(cmd[cmd.index("--status-file") + 1])
            sf.write_text(json.dumps(dict(ok=False, error="已取消")))
            return "launched"

        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password", return_value=None),
            patch.object(gate, "launch_window", side_effect=window_cancel),
            patch.object(gate.time, "sleep", side_effect=AssertionError("status_file must wake wait_for immediately")),
        ):
            with self.assertRaisesRegex(ValueError, "未在密码窗口完成验证"):
                gate.require_update_authorization(home, interactive=False, purpose="work-window")

        buf = io.StringIO()
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password", return_value=None),
            patch.object(gate, "launch_window", return_value=None),
            patch("sys.stdout", buf),
        ):
            with self.assertRaisesRegex(ValueError, "已拒绝更新线上设置"):
                gate.require_update_authorization(home, interactive=False, purpose="wizard-update")
        self.assertIn(gate.ACTION_MARKER, buf.getvalue())
        self.assertNotIn("--workflow-access authorize", buf.getvalue())

        # 4) A failing verifier (invalid signature, other key, expired request) refuses the update.
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "check_valid_password", return_value=None),
            patch.object(gate.subprocess, "run", side_effect=signer),
            patch.object(gate, "_verify", side_effect=ValueError("授权凭据签名无效，已拒绝更新线上设置")),
        ):
            with self.assertRaisesRegex(ValueError, "签名无效"):
                gate.require_update_authorization(home, interactive=True, purpose="wizard-update")

        # 5) Without cryptography or uv, updates are refused rather than skipped.
        with patch.object(gate, "crypto_prefix", return_value=None):
            with self.assertRaisesRegex(ValueError, "已拒绝更新线上设置"):
                gate.require_update_authorization(home, interactive=True, purpose="wizard-update")

        # 6) The uv verifier must report valid=true explicitly and use UTF-8 pipe settings.
        proof_file = home / "proof.json"
        proof_file.write_text("{}")
        with (
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout='{"valid": false}', stderr="")) as verify_run,
        ):
            with self.assertRaisesRegex(ValueError, "已拒绝更新线上设置"):
                gate._verify(home, ["uv"], "1.x.00", proof_file)
            self.assertEqual(verify_run.call_args.kwargs["errors"], "replace")
            self.assertEqual(verify_run.call_args.kwargs["env"]["PYTHONUTF8"], "1")

        # 6b) Symlinked state-dir is rejected BEFORE resolving, never silently followed.
        link_home = home.parent / "linked-multica"
        real_is_symlink = Path.is_symlink
        with (
            patch.object(Path, "is_symlink", autospec=True,
                         side_effect=lambda p: True if p == link_home else real_is_symlink(p)),
            patch.object(gate, "check_valid_password", side_effect=AssertionError("must refuse before remote checks")),
        ):
            with self.assertRaisesRegex(ValueError, "未找到可信的 native.json"):
                gate.require_update_authorization(link_home, interactive=True, purpose="wizard-update")

        # 6c) password_enabled always checks "status" (verifying active_key), falling back to uv on ImportError.
        seen_actions = []
        def fake_manage(cfg, action, **kw):
            seen_actions.append(action)
            raise ImportError("no cryptography")
        with (
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate, "native_context"),
            patch.object(workflow_access, "manage", side_effect=fake_manage),
            patch.object(gate, "crypto_prefix", return_value=["uv"]),
            patch.object(gate.subprocess, "run",
                         return_value=subprocess.CompletedProcess([], 0, stdout='{"enabled": true}', stderr="")) as status_run,
        ):
            self.assertTrue(gate.password_enabled(home))
        self.assertEqual(seen_actions, ["status"])
        self.assertEqual(status_run.call_args.kwargs["errors"], "replace")
        self.assertEqual(status_run.call_args.kwargs["env"]["PYTHONUTF8"], "1")

        # 7) The popup can be disabled for headless hosts; then no window is attempted.
        with patch.dict(gate.os.environ, MTW_PASSWORD_POPUP="0"), patch.object(gate.subprocess, "Popen", side_effect=AssertionError):
            self.assertIsNone(gate.launch_window(["py"]))

    def test_admin_cli_entrypoints_gate_apply_but_not_preview(self):
        home = self.home
        home.mkdir(parents=True, exist_ok=True)
        err = ValueError("尚未设置有效的共享工作流授权密码，已拒绝更新线上设置")

        # work_window.main
        with (
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(work_window, "configure", return_value=dict(ok=True)) as cfg,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            work_window.main(["--state-dir", str(home), "--drain"])
            check.assert_not_called()
            cfg.assert_called_once()
            cfg.reset_mock()
            with self.assertRaises(SystemExit) as exc:
                work_window.main(["--state-dir", str(home), "--drain", "--apply"])
            self.assertNotEqual(exc.exception.code, 0)
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "work-window")
            cfg.assert_not_called()

        # general_control.main
        with (
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(general_control, "manage", return_value=dict(ok=True)) as mgr,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            with patch.object(sys, "argv", ["general_control.py", "--state-dir", str(home), "--recover", "dev"]):
                general_control.main()
            check.assert_not_called()
            mgr.assert_called_once()
            mgr.reset_mock()
            with patch.object(sys, "argv", ["general_control.py", "--state-dir", str(home), "--recover", "dev", "--apply"]):
                with self.assertRaises(SystemExit) as exc:
                    general_control.main()
            self.assertNotEqual(exc.exception.code, 0)
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "general-control")
            mgr.assert_not_called()

        # general_patrol_setup.main
        with (
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(general_patrol_setup, "setup", return_value=dict(ok=True)) as setup_fn,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            with patch.object(sys, "argv", ["general_patrol_setup.py", "--state-dir", str(home)]):
                general_patrol_setup.main()
            check.assert_not_called()
            setup_fn.assert_called_once()
            setup_fn.reset_mock()
            with patch.object(sys, "argv", ["general_patrol_setup.py", "--state-dir", str(home), "--apply"]):
                with self.assertRaises(SystemExit) as exc:
                    general_patrol_setup.main()
            self.assertNotEqual(exc.exception.code, 0)
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "general-patrol")
            setup_fn.assert_not_called()

        # watchdog_setup.main
        with (
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(watchdog_setup, "setup", return_value=dict(ok=True)) as setup_fn,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            with patch.object(sys, "argv", ["watchdog_setup.py", "--state-dir", str(home)]):
                watchdog_setup.main()
            check.assert_not_called()
            setup_fn.assert_called_once()
            setup_fn.reset_mock()
            with patch.object(sys, "argv", ["watchdog_setup.py", "--state-dir", str(home), "--apply"]):
                with self.assertRaises(SystemExit) as exc:
                    watchdog_setup.main()
            self.assertNotEqual(exc.exception.code, 0)
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "watchdog-setup")
            setup_fn.assert_not_called()

        # provision.main (team sync on an existing admin installation)
        team_cfg = home / "team.json"
        team_cfg.write_text(json.dumps(dict(workspace="ws", project="p", owner="admin-1", control_issue="ctrl")))
        with (
            patch.object(provision, "check_scope"),
            patch.object(provision, "cli", return_value=dict(id="admin-1")),
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(provision, "team") as team_fn,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            provision.main([str(team_cfg)])
            check.assert_not_called()
            team_fn.assert_called_once()
            team_fn.reset_mock()
            with self.assertRaises(SystemExit) as exc:
                provision.main([str(team_cfg), "--apply"])
            self.assertNotEqual(exc.exception.code, 0)
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "provision-team")
            team_fn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
