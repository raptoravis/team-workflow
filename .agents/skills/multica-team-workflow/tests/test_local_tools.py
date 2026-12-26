import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import local_tools
import setup_workflow


def fake_result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class LocalToolsCheck(unittest.TestCase):
    def test_both_tools_ready_on_path(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            if cmd == ["/bin/ego-browser", "skill"]:
                return fake_result(0, "[ego-browser:skill] ego-browser usage guide v2.3.1\n[ego-browser:skill] end of guide\n")
            if cmd == ["/bin/cua-driver", "--version"]:
                return fake_result(0, "cua-driver 0.73.7\n")
            if cmd == ["/bin/cua-driver", "doctor", "--json"]:
                return fake_result(0, json.dumps({"ok": True, "probes": [{"label": "binary", "status": "ok"}]}))
            raise AssertionError(cmd)

        report = local_tools.ensure_local_tools(
            runner=runner,
            platform_name="darwin",
            which=lambda name: f"/bin/{name}",
        )
        self.assertTrue(report["ok"])
        self.assertEqual([t["name"] for t in report["tools"]], ["ego-browser", "cua-driver"])
        self.assertEqual(report["tools"][0]["version"], "2.3.1")
        self.assertTrue(report["tools"][0]["on_path"])
        self.assertEqual(report["tools"][1]["version"], "cua-driver 0.73.7")
        self.assertTrue(report["tools"][1]["on_path"])
        self.assertEqual(len(calls), 3)

    def test_missing_both_tools_reports_both_with_platform_hints(self):
        with tempfile.TemporaryDirectory() as tmp:
            for platform_name, ego_hint, cua_hint in (
                ("win32", "install.ps1", "irm https://cua.ai/driver/install.ps1 | iex"),
                ("darwin", "install.sh", "https://cua.ai/driver/install.sh"),
                ("linux", "https://lite.ego.app/", "https://cua.ai/driver/install.sh"),
            ):
                with self.subTest(platform=platform_name):
                    with self.assertRaises(RuntimeError) as error:
                        local_tools.ensure_local_tools(
                            platform_name=platform_name,
                            home=tmp,
                            env={},
                            which=lambda _: None,
                        )
                    message = str(error.exception)
                    self.assertIn("ego-browser", message)
                    self.assertIn("cua-driver", message)
                    self.assertIn(ego_hint, message)
                    self.assertIn(cua_hint, message)

    def test_windows_fallback_paths_work_with_path_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            local_app = Path(tmp) / "localappdata"
            ego_exe = home / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe"
            cua_exe = local_app / "Programs" / "Cua" / "cua-driver" / "bin" / "cua-driver.exe"
            ego_exe.parent.mkdir(parents=True)
            cua_exe.parent.mkdir(parents=True)
            ego_exe.write_text("stub", encoding="utf-8")
            cua_exe.write_text("stub", encoding="utf-8")

            def runner(cmd, **kwargs):
                if cmd == [str(ego_exe), "skill"]:
                    return fake_result(0, "[ego-browser:skill] ego-browser usage guide v2.3.1 (windows)\n")
                if cmd == [str(cua_exe), "--version"]:
                    return fake_result(0, "cua-driver 0.73.7\n")
                if cmd == [str(cua_exe), "doctor", "--json"]:
                    return fake_result(0, json.dumps({"ok": True, "probes": []}))
                raise AssertionError(cmd)

            report = local_tools.ensure_local_tools(
                runner=runner,
                platform_name="win32",
                home=home,
                env={"LOCALAPPDATA": str(local_app)},
                which=lambda _: None,
            )
            self.assertTrue(report["ok"])
            self.assertFalse(report["tools"][0]["on_path"])
            self.assertFalse(report["tools"][1]["on_path"])
            self.assertIn("PATH", report["tools"][0]["note"])
            self.assertIn("PATH", report["tools"][1]["note"])

    def test_outdated_ego_browser_suggests_upgrade(self):
        def runner(cmd, **kwargs):
            if cmd[1:] == ["skill"]:
                return fake_result(1, "", "Unknown command: skill")
            raise AssertionError(cmd)

        result = local_tools.check_ego_browser(
            runner=runner,
            platform_name="win32",
            which=lambda _: "C:/ego-browser.exe",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "outdated")
        self.assertIn("ego-browser upgrade", result["hint"])

    def test_cua_driver_doctor_failure_and_legacy_text_fallback(self):
        # JSON doctor reporting ok=false on macOS includes permissions grant hint.
        def failing_doctor(cmd, **kwargs):
            if cmd[1:] == ["--version"]:
                return fake_result(0, "cua-driver 0.73.7\n")
            if cmd[1:] == ["doctor", "--json"]:
                return fake_result(
                    1,
                    json.dumps(
                        {
                            "ok": False,
                            "probes": [
                                {"label": "binary", "status": "ok", "message": "ok"},
                                {"label": "accessibility", "status": "error", "message": "permission denied"},
                            ],
                        }
                    ),
                )
            raise AssertionError(cmd)

        failed = local_tools.check_cua_driver(
            runner=failing_doctor,
            platform_name="darwin",
            which=lambda _: "/usr/local/bin/cua-driver",
        )
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["reason"], "doctor_failed")
        self.assertIn("accessibility: permission denied", failed["message"])
        self.assertIn("cua-driver permissions grant", failed["hint"])

        # Older cua-driver without --json flag falls back to plain `cua-driver doctor`.
        seen = []

        def legacy_doctor(cmd, **kwargs):
            seen.append(cmd)
            if cmd[1:] == ["--version"]:
                return fake_result(0, "cua-driver 0.50.0\n")
            if cmd[1:] == ["doctor", "--json"]:
                return fake_result(2, "", "error: unexpected argument '--json'")
            if cmd[1:] == ["doctor"]:
                return fake_result(0, "All checks passed\n")
            raise AssertionError(cmd)

        ok = local_tools.check_cua_driver(
            runner=legacy_doctor,
            platform_name="linux",
            which=lambda _: "/usr/local/bin/cua-driver",
        )
        self.assertTrue(ok["ok"])
        self.assertEqual(seen[-1], ["/usr/local/bin/cua-driver", "doctor"])

    def test_cua_driver_handles_non_dict_json_and_probes(self):
        for payload, code, expected_ok in (
            ("[]", 0, True),
            ("true", 0, True),
            ('{"ok": false, "probes": ["raw", {"label": "gpu", "status": "error", "message": "missing"}]}', 1, False),
        ):
            with self.subTest(payload=payload):
                def runner(cmd, **kwargs):
                    if cmd[1:] == ["--version"]:
                        return fake_result(0, "cua-driver 0.73.7\n")
                    if cmd[1:] == ["doctor", "--json"]:
                        return fake_result(code, payload)
                    raise AssertionError(cmd)

                result = local_tools.check_cua_driver(
                    runner=runner,
                    platform_name="linux",
                    which=lambda _: "/usr/local/bin/cua-driver",
                )
                self.assertEqual(result["ok"], expected_ok)
                if not expected_ok:
                    self.assertIn("gpu: missing", result["message"])

    def test_timeout_reports_failure(self):
        def timeout_runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 15))

        result = local_tools.check_ego_browser(
            runner=timeout_runner,
            platform_name="linux",
            which=lambda _: "/usr/bin/ego-browser",
        )
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["message"])

    def test_cli_json_and_exit_codes(self):
        ok_report = {
            "ok": True,
            "tools": [
                {"name": "ego-browser", "ok": True, "message": "ego-browser 已就绪", "path": "/bin/ego-browser"},
                {"name": "cua-driver", "ok": True, "message": "cua-driver 已就绪", "path": "/bin/cua-driver"},
            ],
        }
        buf = io.StringIO()
        with patch.object(local_tools, "check_local_tools", return_value=ok_report), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as exit_ok:
                local_tools.main(["--json"])
        self.assertEqual(exit_ok.exception.code, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])

        bad_report = {
            "ok": False,
            "tools": [
                {"name": "ego-browser", "ok": False, "message": "missing", "hint": "install ego"},
                {"name": "cua-driver", "ok": True, "message": "ok", "path": "/bin/cua-driver"},
            ],
        }
        buf = io.StringIO()
        with patch.object(local_tools, "check_local_tools", return_value=bad_report), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as exit_bad:
                local_tools.main([])
        self.assertEqual(exit_bad.exception.code, 1)
        self.assertIn("[MISSING] ego-browser", buf.getvalue())
        self.assertIn("install ego", buf.getvalue())

    def test_legacy_setup_workflow_cli_requires_local_tools(self):
        argv = [
            "setup_workflow.py",
            "--workspace", "ws",
            "--project", "p",
            "--member", "alex",
            "--tech-lead", "lead",
            "--dev-engines", "codex",
        ]
        stderr = io.StringIO()
        with (
            patch.object(sys, "argv", argv),
            patch.object(local_tools, "ensure_local_tools", side_effect=RuntimeError("missing ego-browser and cua-driver")),
            patch.object(setup_workflow, "install") as install_mock,
            patch("sys.stderr", stderr),
            self.assertRaises(SystemExit) as error,
        ):
            setup_workflow.main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("missing ego-browser and cua-driver", stderr.getvalue())
        install_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
