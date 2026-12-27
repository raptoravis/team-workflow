import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bot_dispatch
import general_control
import general_patrol_setup
import multica_api
from native_contract import CONTROL_STATUS, control_description, scope_digest
import native_health
import node_refresh
import password_gate as gate
import provision
from setup_workflow import WORKFLOW_VERSION
import watchdog_setup
import wizard
import work_window
import workflow_access


class PasswordGate(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(
            os.environ,
            {
                "MTW_PASSWORD_POPUP": "0",
                "MULTICA_AGENT_ID": "",
                "MULTICA_TASK_ID": "",
                "MULTICA_RUN_ID": "",
            },
        ))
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

        # bot_dispatch.main
        with (
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(bot_dispatch, "manage") as mgr,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            bot_dispatch.main(["--state-dir", str(home), "--pause-bot", "qa"])
            check.assert_not_called()
            mgr.assert_called_once()
            mgr.reset_mock()
            for flags in (["--pause-bot", "qa", "--apply"], ["--resume-bot", "qa", "--apply"]):
                check.reset_mock()
                with self.subTest(bot_dispatch_flags=flags):
                    with self.assertRaises(SystemExit) as exc:
                        bot_dispatch.main(["--state-dir", str(home), *flags])
                    self.assertNotEqual(exc.exception.code, 0)
                    check.assert_called_once()
                    self.assertEqual(check.call_args.kwargs["purpose"], "bot-dispatch")
                    mgr.assert_not_called()

        # native_health.main
        with (
            patch.object(gate, "require_update_authorization", side_effect=err) as check,
            patch.object(native_health, "inspect", return_value=dict(status="ok")) as insp,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            for preview_flags in ([], ["--hold"], ["--protect"], ["--unhold", "--resume"]):
                insp.reset_mock()
                with self.subTest(native_health_preview=preview_flags):
                    native_health.main(["--state-dir", str(home), *preview_flags])
                    check.assert_not_called()
                    insp.assert_called_once()
            insp.reset_mock()
            for apply_flags in (
                ["--hold", "--apply"],
                ["--protect", "--apply"],
                ["--unhold", "--apply"],
                ["--unhold", "--resume", "--apply"],
            ):
                check.reset_mock()
                with self.subTest(native_health_apply=apply_flags):
                    with self.assertRaises(SystemExit) as exc:
                        native_health.main(["--state-dir", str(home), *apply_flags])
                    self.assertNotEqual(exc.exception.code, 0)
                    check.assert_called_once()
                    self.assertEqual(check.call_args.kwargs["purpose"], "native-health")
                    insp.assert_not_called()

        # Authorized apply proceeds for both bot_dispatch.main and native_health.main
        with (
            patch.object(gate, "require_update_authorization", return_value=True) as check,
            patch.object(bot_dispatch, "manage") as mgr,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            bot_dispatch.main(["--state-dir", str(home), "--pause-bot", "qa", "--apply"])
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "bot-dispatch")
            mgr.assert_called_once_with(str(home), pause=["qa"], resume=[], apply=True)

        with (
            patch.object(gate, "require_update_authorization", return_value=True) as check,
            patch.object(native_health, "inspect", return_value=dict(status="paused")) as insp,
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            native_health.main(["--state-dir", str(home), "--hold", "--apply"])
            check.assert_called_once()
            self.assertEqual(check.call_args.kwargs["purpose"], "native-health")
            insp.assert_called_once_with(str(home), hold=True, protect=False, unhold=False, resume=False, apply=True)

    def test_bot_dispatch_and_native_health_apply_emit_action_marker_without_password_or_popup(self):
        home = self.home
        home.mkdir(parents=True, exist_ok=True)
        (home / "native.json").write_text(json.dumps(dict(workspace="ws", project="p", control_issue="ctrl")))
        cases = (
            ("bot-dispatch pause", bot_dispatch.main, ["--state-dir", str(home), "--pause-bot", "qa", "--apply"]),
            ("bot-dispatch resume", bot_dispatch.main, ["--state-dir", str(home), "--resume-bot", "qa", "--apply"]),
            ("native-health hold", native_health.main, ["--state-dir", str(home), "--hold", "--apply"]),
            ("native-health protect", native_health.main, ["--state-dir", str(home), "--protect", "--apply"]),
            ("native-health unhold resume", native_health.main, ["--state-dir", str(home), "--unhold", "--resume", "--apply"]),
        )
        # 1) Missing password refuses online writes immediately with MTW_ACTION_REQUIRED workflow-password.
        for label, entry, argv in cases:
            buf = io.StringIO()
            err_buf = io.StringIO()
            with self.subTest(mode="missing-password", case=label):
                with (
                    patch.object(gate, "crypto_prefix", return_value=["py"]),
                    patch.object(gate, "check_valid_password",
                                 side_effect=workflow_access.MissingPasswordError(gate.MISSING_MSG)),
                    patch.object(gate, "launch_window", side_effect=AssertionError("must not open window")),
                    patch.object(bot_dispatch, "manage", side_effect=AssertionError("must not mutate online state")),
                    patch.object(native_health, "inspect", side_effect=AssertionError("must not mutate online state")),
                    patch("sys.stdout", buf),
                    patch("sys.stderr", err_buf),
                ):
                    with self.assertRaises(SystemExit) as exc:
                        entry(argv)
                    self.assertNotEqual(exc.exception.code, 0)
                self.assertIn(gate.ACTION_MARKER, buf.getvalue())

        # 2) Non-interactive with MTW_PASSWORD_POPUP=0 refuses online writes and outputs the action marker.
        for label, entry, argv in cases:
            buf = io.StringIO()
            err_buf = io.StringIO()
            fake_stdin = io.StringIO()
            with self.subTest(mode="no-popup", case=label):
                with (
                    patch.dict(gate.os.environ, MTW_PASSWORD_POPUP="0"),
                    patch.object(gate, "crypto_prefix", return_value=["py"]),
                    patch.object(gate, "check_valid_password", return_value=None),
                    patch.object(gate.subprocess, "Popen", side_effect=AssertionError("must not spawn popup")),
                    patch.object(bot_dispatch, "manage", side_effect=AssertionError("must not mutate online state")),
                    patch.object(native_health, "inspect", side_effect=AssertionError("must not mutate online state")),
                    patch("sys.stdin", fake_stdin),
                    patch("sys.stdout", buf),
                    patch("sys.stderr", err_buf),
                ):
                    with self.assertRaises(SystemExit) as exc:
                        entry(argv)
                    self.assertNotEqual(exc.exception.code, 0)
                self.assertIn(gate.ACTION_MARKER, buf.getvalue())

        # 3) Scheduled Watchdog recovery path (scheduled=True) bypasses interactive password gate.
        with (
            patch.object(gate, "require_update_authorization",
                         side_effect=AssertionError("scheduled watchdog must not require password")),
            patch.object(native_health, "native_state", return_value=dict(workspace="ws", project="p", control_issue="ctrl")),
            patch("watchdog_identity.authorize", side_effect=RuntimeError("reached-watchdog-auth")) as auth,
        ):
            with self.assertRaisesRegex(RuntimeError, "reached-watchdog-auth"):
                native_health.inspect(home, apply=True, recover_backlog=True, scheduled=True)
            auth.assert_called_once()

    def test_end_to_end_cryptographic_gate_handover_member_denial_and_refresh_nodes(self):
        self.enterContext(patch.dict(os.environ, {"MTW_REMEMBER_PASSWORD": "0"}))
        ws_id = "11111111-1111-1111-1111-111111111111"
        proj_id = "22222222-2222-2222-2222-222222222222"
        home = self.home
        home.mkdir(parents=True, exist_ok=True)
        native_doc = dict(
            workspace=ws_id,
            project=proj_id,
            owner="installer",
            control_issue="ctrl",
            repository="github.com/org/repo",
            branch="rsi",
            workflow_version=WORKFLOW_VERSION,
            embedded=dict(dispatcher_agent="dispatch"),
        )
        scope = scope_digest(native_doc)
        (home / "native.json").write_text(json.dumps(native_doc), encoding="utf-8")

        state = dict(actor="installer")
        roles = {"installer": "owner", "bob": "admin", "carol": "admin", "mallory": "member"}
        flow = dict(
            id="wf-1",
            name=f"mtw:QA-Dev-Verify {proj_id}",
            workspace_id=ws_id,
            project_ids=[proj_id],
            owner_id="installer",
            description="initial",
            steps=[dict(status_key=s) for s in sorted(workflow_access.REQUIRED)],
        )
        ctrl = dict(
            id="ctrl",
            workspace_id=ws_id,
            project_id=proj_id,
            creator_type="member",
            creator_id="installer",
            status=CONTROL_STATUS,
            description=control_description(scope),
            metadata=dict(mtw_native_scope=scope, mtw_dispatcher_id="dispatch"),
        )
        comments = {}
        writes = []

        def fake_cli(*cmd, stdin=None, json_output=True):
            if cmd == ("workspace", "get"):
                return dict(id=ws_id, slug="ws", name="WS")
            if cmd == ("project", "get", proj_id):
                return dict(id=proj_id, workspace_id=ws_id)
            if cmd == ("user", "profile", "get"):
                return dict(id=state["actor"])
            if cmd == ("workspace", "member", "list"):
                return [dict(user_id=u, role=r) for u, r in roles.items()]
            if cmd == ("project", "workflow", "get", proj_id):
                return dict(uses_default=False, workflow=dict(id="wf-1"))
            if cmd == ("workflow", "get", "wf-1"):
                return copy.deepcopy(flow)
            if cmd[:2] == ("issue", "list"):
                return dict(issues=[copy.deepcopy(ctrl)], has_more=False, offset=0, total=1)
            if cmd == ("issue", "get", "ctrl"):
                return copy.deepcopy(ctrl)
            if cmd[:3] == ("issue", "comment", "list"):
                if "--thread" in cmd:
                    cid = cmd[cmd.index("--thread") + 1]
                    return [copy.deepcopy(comments[cid])]
                return copy.deepcopy(list(comments.values()))
            writes.append((cmd, stdin))
            if cmd[:3] == ("issue", "comment", "add"):
                cid = str(len(comments) + 1)
                comments[cid] = dict(
                    id=cid,
                    issue_id="ctrl",
                    author_id=state["actor"],
                    author_type="member",
                    revision=1,
                    content=stdin,
                )
                return dict(id=cid)
            if cmd[:3] == ("issue", "comment", "update"):
                row = comments[cmd[3]]
                self.assertEqual(row["revision"], int(cmd[cmd.index("--expected-revision") + 1]))
                row.update(revision=row["revision"] + 1, content=stdin)
                return dict(id=cmd[3])
            if cmd[:3] == ("workflow", "update", "wf-1"):
                if "--description" in cmd:
                    flow["description"] = cmd[cmd.index("--description") + 1]
                return {}
            raise AssertionError(f"Unexpected CLI call: {cmd}")

        def inproc_terminal(cmd, **kw):
            self.assertIn("--workflow-access", cmd, f"Unexpected subprocess in offline test: {cmd}")
            idx = cmd.index("--workflow-access")
            try:
                with patch.object(sys, "stdin") as tty:
                    tty.isatty.return_value = True
                    wizard.main(cmd[idx:])
                rc = 0
            except SystemExit as exc:
                rc = 0 if exc.code in (None, 0) else 1
            return subprocess.CompletedProcess(cmd, rc)

        real_scrypt = hashlib.scrypt
        pw_eight = "Abcd1234"  # exact 8-character minimum
        pw_wrong = "Wrong123"

        for fn in (
            workflow_access.manage,
            workflow_access.sign_update,
            workflow_access.verify_update,
            workflow_access.ensure_password,
            workflow_access.authorize,
        ):
            self.enterContext(patch.dict(fn.__kwdefaults__, {"api": fake_cli}))

        with (
            patch.object(multica_api, "cli", side_effect=fake_cli),
            patch.object(workflow_access, "cli", side_effect=fake_cli),
            patch.object(workflow_access.hashlib, "scrypt",
                         side_effect=lambda pw, **kw: real_scrypt(pw, **dict(kw, n=1024))),
            patch.object(gate.subprocess, "run", side_effect=inproc_terminal),
        ):
            # 1) Unconfigured CONTROL: password_enabled is False; non-interactive bootstrap outputs marker;
            #    online --apply updates (incl. wizard --refresh-nodes --apply) refuse with zero writes,
            #    while read-only preview succeeds without prompting.
            self.assertFalse(gate.password_enabled(home))
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                boot_pending = gate.ensure_configured(home, interactive=False)
            self.assertEqual(boot_pending, dict(status="pending", reason="no_terminal"))
            self.assertIn(gate.ACTION_MARKER, buf.getvalue())
            self.assertFalse(writes)

            with (
                patch.object(wizard, "git", return_value=str(home.parent)),
                patch.object(wizard, "select_set", return_value=home),
                patch.object(node_refresh, "refresh") as refresh_fn,
                patch("sys.stdout", io.StringIO()) as out_preview,
            ):
                wizard.main([
                    "--repo-dir", str(home.parent), "--state-dir", str(home),
                    "--reuse", "--non-interactive", "--refresh-nodes", "dispatch",
                ])
                refresh_fn.assert_called_once_with(home, home.parent.resolve(), None, "dispatch", apply=False, force=False)
                self.assertNotIn(gate.ACTION_MARKER, out_preview.getvalue())

                refresh_fn.reset_mock()
                out_apply = io.StringIO()
                with patch("sys.stdout", out_apply), patch("sys.stderr", io.StringIO()):
                    with self.assertRaises(SystemExit) as stop:
                        wizard.main([
                            "--repo-dir", str(home.parent), "--state-dir", str(home),
                            "--reuse", "--non-interactive", "--refresh-nodes", "dispatch", "--apply",
                        ])
                self.assertNotEqual(stop.exception.code, 0)
                self.assertIn(gate.ACTION_MARKER, out_apply.getvalue())
                refresh_fn.assert_not_called()

            # 2) Interactive bootstrap sets an exact 8-character password (first rejecting a 7-char attempt).
            prompts = iter(["Short12", pw_eight, pw_eight])
            with (
                patch("getpass.getpass", side_effect=lambda _p: next(prompts)),
                patch("sys.stdout", io.StringIO()) as out_boot,
            ):
                boot_ok = gate.ensure_configured(home, interactive=True)
            self.assertEqual(boot_ok, dict(status="configured"))
            self.assertTrue(gate.password_enabled(home))
            self.assertNotIn(pw_eight, out_boot.getvalue())
            self.assertNotIn(pw_eight, json.dumps(comments))

            # 3) Installer online update: wrong password fails; valid 8-char password signs & verifies Ed25519 proof;
            #    non-interactive without popup outputs MTW_ACTION_REQUIRED workflow-password.
            with (
                patch("getpass.getpass", return_value=pw_wrong),
                patch("sys.stdout", io.StringIO()),
                patch("sys.stderr", io.StringIO()),
            ):
                with self.assertRaisesRegex(ValueError, "未完成密码验证"):
                    gate.require_update_authorization(home, interactive=True, purpose="work-window")

            with (
                patch("getpass.getpass", return_value=pw_eight),
                patch("sys.stdout", io.StringIO()) as out_ok,
            ):
                self.assertTrue(gate.require_update_authorization(home, interactive=True, purpose="work-window"))
            self.assertNotIn(pw_eight, out_ok.getvalue())

            out_headless = io.StringIO()
            with patch("sys.stdout", out_headless):
                with self.assertRaisesRegex(ValueError, "无法打开密码窗口"):
                    gate.require_update_authorization(home, interactive=False, purpose="wizard-update")
            self.assertIn(gate.ACTION_MARKER, out_headless.getvalue())

            # 4) Ordinary workspace member (even knowing the password) has zero admin write privileges.
            state["actor"] = "mallory"
            writes_before_member = len(writes)
            with patch("getpass.getpass", return_value=pw_eight), patch("sys.stdout", io.StringIO()):
                with self.assertRaisesRegex(ValueError, "工作区管理员"):
                    gate.require_update_authorization(home, interactive=True, purpose="work-window")
                for act, kw in (("takeover", {}), ("edit", dict(description="hijack"))):
                    with self.assertRaisesRegex(ValueError, "工作区管理员"):
                        workflow_access.manage(native_doc, act, api=fake_cli, **kw)
            self.assertEqual(len(writes), writes_before_member)

            # 5) Another workspace admin (bob) cannot run state-dir --apply updates until password takeover,
            #    can perform a one-off --workflow-access edit with the password, and gains update access after takeover.
            state["actor"] = "bob"
            with patch("getpass.getpass", return_value=pw_eight), patch("sys.stdout", io.StringIO()):
                with self.assertRaisesRegex(ValueError, "只有原安装管理员或经密码授权的接管管理员"):
                    gate.require_update_authorization(home, interactive=True, purpose="general-control")
                preview_edit = workflow_access.manage(native_doc, "edit", api=fake_cli, description="delegated")
                with patch.object(sys.stdin, "isatty", return_value=True):
                    workflow_access.manage(
                        native_doc, "edit", api=fake_cli, description="delegated",
                        apply=True, confirm=preview_edit["confirm"],
                    )
                self.assertEqual(flow["description"], "delegated")
                self.assertIsNone(workflow_access.manage(native_doc, "status", api=fake_cli)["manager"])

                preview_takeover = workflow_access.manage(native_doc, "takeover", api=fake_cli)
                with patch.object(sys.stdin, "isatty", return_value=True):
                    workflow_access.manage(
                        native_doc, "takeover", api=fake_cli,
                        apply=True, confirm=preview_takeover["confirm"],
                    )
                self.assertEqual(workflow_access.manage(native_doc, "status", api=fake_cli)["manager"], "bob")
                self.assertTrue(gate.require_update_authorization(home, interactive=True, purpose="general-control"))

            # 6) Original installer revokes password & takeover; all online --apply updates are refused again.
            state["actor"] = "installer"
            preview_revoke = workflow_access.manage(native_doc, "revoke", api=fake_cli)
            workflow_access.manage(native_doc, "revoke", api=fake_cli, apply=True, confirm=preview_revoke["confirm"])
            self.assertFalse(gate.password_enabled(home))
            state["actor"] = "bob"
            out_revoked = io.StringIO()
            with patch("sys.stdout", out_revoked):
                with self.assertRaises(workflow_access.MissingPasswordError):
                    gate.require_update_authorization(home, interactive=False, purpose="general-control")
            self.assertIn(gate.ACTION_MARKER, out_revoked.getvalue())
            self.assertNotIn(pw_eight, json.dumps(writes))


if __name__ == "__main__":
    unittest.main()
