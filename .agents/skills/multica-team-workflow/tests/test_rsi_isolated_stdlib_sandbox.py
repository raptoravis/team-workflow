"""Regression tests for POSIX/macOS stdlib host-path isolation under isolated_guard."""
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import qa_samples
import isolated_qa as runner


def _minimal_tzif2_cst8() -> bytes:
    """Build a minimal valid TZif version 2 payload representing fixed UTC+8 (CST-8)."""
    header = b"TZif2" + b"\x00" * 15 + struct.pack(">6I", 0, 0, 0, 0, 1, 4)
    body = struct.pack(">lbb", 8 * 3600, 0, 0) + b"CST\x00"
    return header + body + header + body + b"\nCST-8\n"


class IsolatedStdlibSandbox(unittest.TestCase):
    @qa_samples.with_samples
    def test_guarded_run_backend_loads_stdlib_isolation_plugin_for_fixed_and_publish_cases(self):
        for case in (runner.ROOM_IDENTITY, runner.CAPACITY_MIGRATION, runner.HISTORICAL_REVIEW, "publish-diagnostics"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "src/backend"
                (backend / "tests").mkdir(parents=True)
                report = backend.parent / f"{case}.xml"
                if case == "publish-diagnostics":
                    names = [
                        f"test_publish_endpoint_localizes_gate_rejections_in_all_locales[{lang}-{scenario}-{code}]"
                        for lang in ("en", "zh-CN", "zh-TW")
                        for scenario, code in (
                            ("legacy_rules", "creator_runtime_incompatible"),
                            ("placeholder_art", "creator_missing_media_fallback"),
                            ("playability_failed", "creator_draft_validation_required"),
                            ("guest_ineligible", "creator_runtime_incompatible"),
                        )
                    ] + [
                        f"test_publish_endpoint_rejects_unmaterialized_oss_content_with_coded_409_in_all_locales[{lang}]"
                        for lang in ("en", "zh-CN", "zh-TW")
                    ]
                    (backend.parent / "publish-proof.ndjson").write_text(
                        "\n".join('{"status": 409, "draft_unchanged": true}' for _ in names),
                        encoding="utf8",
                    )
                else:
                    names = list(runner.FIXED_CASES[case])
                report.write_text(
                    "<testsuite>" + "".join(f'<testcase name="{n}"/>' for n in names) + "</testsuite>",
                    encoding="utf8",
                )
                with patch.object(runner, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
                    runner.run_backend(case, backend, Path(sys.executable), {})
                cmd = run.call_args.args[0]
                self.assertIn(runner.HERE / "isolated_guard.py", cmd)
                idx = cmd.index("-p")
                self.assertEqual(cmd[idx + 1], runner.ISOLATED_STDLIB_PLUGIN)
                if case == "publish-diagnostics":
                    self.assertIn("isolated_publish", cmd)
                plugin_file = backend / f"{runner.ISOLATED_STDLIB_PLUGIN}.py"
                self.assertTrue(plugin_file.is_file())
                source = plugin_file.read_text(encoding="utf8")
                self.assertIn("zoneinfo.reset_tzpath(())", source)
                self.assertIn("mimetypes.knownfiles = []", source)
                self.assertIn("mimetypes.init([])", source)

    def test_stdlib_isolation_blocks_host_mime_files_and_keeps_packaged_tzdata_and_strict_guard(self):
        scripts = runner.HERE
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "root"
            backend = root / "src/backend"
            # Place a self-contained tzdata package inside the sandbox root.
            tz_asia = backend / "tzdata/zoneinfo/Asia"
            tz_asia.mkdir(parents=True)
            for pkg in (backend / "tzdata", backend / "tzdata/zoneinfo", tz_asia):
                (pkg / "__init__.py").write_text("", encoding="utf8")
            (tz_asia / "Shanghai").write_bytes(_minimal_tzif2_cst8())

            # Host files outside sandbox mimicking macOS /usr/share/zoneinfo and /etc/apache2/mime.types.
            host_tz = base / "host-zoneinfo"
            (host_tz / "Asia").mkdir(parents=True)
            (host_tz / "Asia/Shanghai").write_bytes(_minimal_tzif2_cst8())
            host_mime = base / "host-mime.types"
            host_mime.write_text("text/plain txt\n", encoding="utf8")

            plugin = runner._write_isolated_stdlib_plugin(backend)
            probe = (
                "import datetime, importlib, json, mimetypes, sys, zoneinfo\n"
                "from pathlib import Path\n"
                "sys.dont_write_bytecode = True\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "sys.path.insert(0, sys.argv[2])\n"
                "import isolated_guard\n"
                "root, host_tz, host_mime, mode, plugin = sys.argv[3:8]\n"
                "zoneinfo.reset_tzpath([host_tz])\n"
                "mimetypes.knownfiles = [host_mime]\n"
                "mimetypes._db = None\n"
                "mimetypes.inited = False\n"
                "isolated_guard.install(root)\n"
                "if mode == 'isolated':\n"
                "    importlib.import_module(plugin)\n"
                "out = {'tzpath': list(zoneinfo.TZPATH), 'knownfiles': list(mimetypes.knownfiles)}\n"
                "try:\n"
                "    z = zoneinfo.ZoneInfo('Asia/Shanghai')\n"
                "    out['tz'] = int(z.utcoffset(datetime.datetime(2026, 1, 1)).total_seconds())\n"
                "except PermissionError as exc:\n"
                "    out['tz'] = 'PermissionError:' + str(exc)\n"
                "try:\n"
                "    out['mime'] = mimetypes.guess_type('scene.png')[0]\n"
                "except PermissionError as exc:\n"
                "    out['mime'] = 'PermissionError:' + str(exc)\n"
                "try:\n"
                "    Path(host_mime).read_text(encoding='utf8')\n"
                "    out['direct_read'] = 'allowed'\n"
                "except PermissionError as exc:\n"
                "    out['direct_read'] = 'PermissionError:' + str(exc)\n"
                "print(json.dumps(out))\n"
            )

            # Without the stdlib plugin, isolated_guard already isolates zoneinfo,
            # while mimetypes.guess_type still tries to open host mime.types outside the sandbox.
            unisolated = subprocess.run(
                [sys.executable, "-I", "-B", "-c", probe, str(scripts), str(backend),
                 str(root), str(host_tz), str(host_mime), "unisolated", plugin],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(unisolated.returncode, 0, unisolated.stderr)
            before = json.loads(unisolated.stdout)
            self.assertEqual(before["tzpath"], [])
            self.assertEqual(before["tz"], 8 * 3600)
            self.assertIn("isolated QA file access outside sandbox", before["mime"])
            self.assertIn("guard_source=external", before["mime"])
            self.assertIn("isolated QA file access outside sandbox", before["direct_read"])

            # With the stdlib plugin loaded, mimetypes uses built-in mappings without touching host files.
            isolated = subprocess.run(
                [sys.executable, "-I", "-B", "-c", probe, str(scripts), str(backend),
                 str(root), str(host_tz), str(host_mime), "isolated", plugin],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(isolated.returncode, 0, isolated.stderr)
            after = json.loads(isolated.stdout)
            self.assertEqual(after["tzpath"], [])
            self.assertEqual(after["knownfiles"], [])
            self.assertEqual(after["tz"], 8 * 3600)
            self.assertEqual(after["mime"], "image/png")
            # Direct reads outside the sandbox remain strictly blocked by isolated_guard.
            self.assertIn("isolated QA file access outside sandbox", after["direct_read"])
            self.assertIn("guard_source=external", after["direct_read"])


if __name__ == "__main__":
    unittest.main()
