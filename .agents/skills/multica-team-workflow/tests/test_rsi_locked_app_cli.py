"""Locked doki-app-cli isolated runner dispatch, fault-injection, and proof contracts."""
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa
import qa_paths
from qa_setup_fixture import write_setup
from test_qa_paths import catalog, dispatch, path, sessions


def _write_fake_cli_snapshot(src: Path, *, legacy_private=True):
    legacy = src / "packages/doki-cli"
    legacy.mkdir(parents=True)
    (legacy / "package.json").write_text(json.dumps({
        "name": "@dokiworlds/cli",
        "version": "0.1.8",
        "private": legacy_private,
    }), encoding="utf8")

    app_cli = src / "packages/doki-app-cli"
    app_cli.mkdir(parents=True)
    (app_cli / "package.json").write_text(json.dumps({
        "name": "dokiworlds-doki-app-local",
        "private": True,
        "scripts": {
            "doki-app": "node doki-app.mjs",
            "test": "node --test entry.test.mjs",
        },
        "dependencies": {"@doki-app/cli": "0.1.8"},
    }), encoding="utf8")
    (app_cli / "package-lock.json").write_text(json.dumps({
        "name": "dokiworlds-doki-app-local",
        "lockfileVersion": 3,
        "packages": {
            "": {"dependencies": {"@doki-app/cli": "0.1.8"}},
            "node_modules/@doki-app/cli": {
                "version": "0.1.8",
                "integrity": "sha512-synthetic-test-integrity",
                "bin": {"doki-app": "bin/doki-app"},
            },
        },
    }), encoding="utf8")
    (app_cli / "doki-app.mjs").write_text(
        "if (process.env.npm_lifecycle_event === 'doki-app' && process.env.INIT_CWD) {"
        " process.chdir(process.env.INIT_CWD); }\n"
        "await import('./node_modules/@doki-app/cli/bin/doki-app');\n",
        encoding="utf8",
    )
    (app_cli / "entry.test.mjs").write_text("// stubbed in unit test\n", encoding="utf8")
    return app_cli


def _install_stub_locked_cli(app_cli: Path, *, version="0.1.8"):
    pkg_dir = app_cli / "node_modules/@doki-app/cli"
    (pkg_dir / "bin").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "package.json").write_text(json.dumps({
        "name": "@doki-app/cli",
        "version": version,
        "type": "module",
    }), encoding="utf8")
    (pkg_dir / "bin/doki-app").write_text(
        "import { readFileSync } from 'node:fs';\n"
        "const args = process.argv.slice(2);\n"
        f"if (args[0] === '--version') {{ console.log('{version}'); process.exit(0); }}\n"
        "if (args[0] === 'h5' && args[1] === 'check') {\n"
        "  const content = readFileSync(args[2], 'utf8');\n"
        "  if (content.includes('<html>')) {\n"
        "    console.log(JSON.stringify({ ok: true, localOnly: true, bytes: Buffer.byteLength(content) }));\n"
        "    process.exit(0);\n"
        "  }\n"
        "  console.log(JSON.stringify({ ok: false, error: 'invalid html' }));\n"
        "  process.exit(1);\n"
        "}\n"
        "process.exit(1);\n",
        encoding="utf8",
    )


class LockedAppCliIsolation(unittest.TestCase):
    def test_scoped_supplemental_binding_keeps_loopback_assets_intact(self):
        fid = "doki-cli-sdk-authoring"
        locked = path("locked-app-cli-entry")
        loopback = path("loopback-asset-origin")

        self.assertEqual(
            qa_paths.supplemental_case(fid, locked, []),
            isolated_qa.LOCKED_APP_CLI,
        )
        # Keep existing loopback-assets isolated_case contract intact.
        self.assertIsNone(qa_paths.isolated_case(fid, locked, []))
        self.assertEqual(qa_paths.isolated_case(fid, loopback, []), "loopback-assets")

        for other in ("loopback-asset-origin", "loopback-device-login", "push-yaml-zip"):
            self.assertIsNone(qa_paths.supplemental_case(fid, path(other), []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", locked, []))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow"):
            self.assertIsNone(qa_paths.supplemental_case(fid, locked, [extra]))

        self.assertFalse(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True},
                isolated_qa.LOCKED_APP_CLI,
            )
        )
        self.assertTrue(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True, "locked_app_cli_qa": True},
                isolated_qa.LOCKED_APP_CLI,
            )
        )

    def test_unupgraded_worker_blocked_and_upgraded_worker_resumes_wait_fixture_early(self):
        fid = "doki-cli-sdk-authoring"
        locked = path("locked-app-cli-entry")
        io = catalog([locked], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER

        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{fid}/locked-app-cli-entry"],
            ["isolated_qa:locked-app-cli-entry"],
        )

        io.agents[0]["instructions"] += "\n" + qa_paths.LOCKED_APP_CLI_MARKER
        initial = dispatch(io)
        self.assertEqual(initial["dispatched"], 1, initial)
        item, = sessions(io)
        meta = item["metadata"]
        old_ticket = meta["mtw_ticket"]
        meta["mtw_consumed"] = old_ticket
        meta["mtw_result"] = old_ticket + ":wait_fixture"
        meta["mtw_qa_retry"] = json.dumps(dict(
            ticket=old_ticket,
            reason="wait_fixture",
            count=1,
            retry_at=int(io.now().timestamp()) + 1800,
        ))
        item.update(status="todo", assignee_id=None)
        for run_row in io.runs.get(item["id"], []):
            run_row["status"] = "completed"

        resumed = dispatch(io)
        self.assertEqual(resumed["dispatched"], 1, resumed)
        self.assertEqual(resumed["waiting"], 0, resumed)

    @with_handbook
    def test_doki_instructions_advertise_locked_app_cli_marker_and_command(self):
        scope = dict(repository=qa_paths.DOKI[0], branch=qa_paths.DOKI[1])
        text = instructions.doki_qa_instructions(scope, "D:/repo", "D:/scripts")
        self.assertIn(qa_paths.LOCKED_APP_CLI_MARKER, text)
        self.assertIn("--case locked-app-cli-entry --expected-sha DEPLOYED_SHA", text)
        self.assertIn("openGuestQA", text)
        self.assertIn("/create/cli", text)
        self.assertIn("doki-cli-sdk-authoring / locked-app-cli-entry", text)

    def test_execute_enforces_local_mode_and_expected_sha(self):
        sha = "1" * 40
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            with self.assertRaises(ValueError):
                isolated_qa.execute(repo, [isolated_qa.LOCKED_APP_CLI])
            with patch.object(
                isolated_qa,
                "versions",
                return_value={"catalog_sha": sha, "deployed_sha": sha, "mode": "remote"},
            ):
                with self.assertRaises(ValueError):
                    isolated_qa.execute(repo, [isolated_qa.LOCKED_APP_CLI], expected_sha=sha)

    def test_run_locked_app_cli_verifies_fault_injection_recovery_and_proof(self):
        real_run = isolated_qa.run
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            app_cli = _write_fake_cli_snapshot(src)
            write_setup(src, **{"locked-app-cli": [
                {"argv": ["npm", "ci", "--ignore-scripts", "--offline"], "timeout": 45},
                {"argv": ["npm", "ci", "--ignore-scripts"], "timeout": 100},
            ]})
            env = isolated_qa.clean_env(root)

            def fake_run(args, cwd, run_env, timeout=240, *, input=None):
                str_args = [str(a) for a in args]
                if len(str_args) >= 2 and str_args[1] == "ci":
                    self.assertIn("--ignore-scripts", str_args)
                    if "--offline" in str_args:
                        self.assertEqual(timeout, 45)
                        return subprocess.CompletedProcess(str_args, 1, b"cache miss", None)
                    self.assertEqual(timeout, 100)
                    _install_stub_locked_cli(app_cli)
                    return subprocess.CompletedProcess(str_args, 0, b"added 1 package\n", None)
                if len(str_args) >= 2 and str_args[1] == "test":
                    out = (
                        "ok 1 - entry runs the exact dependency version\n"
                        "ok 2 - npm --prefix preserves caller paths and produces clean offline JSON\n"
                        "ok 3 - invalid input keeps the CLI failure status and JSON error\n"
                        "# tests 3\n# pass 3\n# fail 0\n"
                    ).encode("utf8")
                    return subprocess.CompletedProcess(str_args, 0, out, None)
                if len(str_args) >= 6 and str_args[1] == "--prefix" and str_args[3] == "run":
                    cli_args = str_args[str_args.index("--") + 1:]
                    return real_run(
                        ["node", str(app_cli / "doki-app.mjs"), *cli_args],
                        cwd,
                        dict(run_env, npm_lifecycle_event="doki-app", INIT_CWD=str(cwd)),
                        timeout=timeout,
                    )
                return real_run(args, cwd, run_env, timeout=timeout, input=input)

            with patch.object(isolated_qa, "_npm_command", return_value="npm"), \
                 patch.object(isolated_qa, "run", side_effect=fake_run):
                proof = isolated_qa.run_locked_app_cli(src, env)

            self.assertEqual(proof["locked_version"], "0.1.8")
            self.assertTrue(proof["legacy_cli_private"])
            self.assertTrue(proof["lockfile_unchanged"])
            self.assertTrue(proof["fault_injection"]["global_fallback_blocked"])
            self.assertTrue(proof["fault_injection"]["recovered_after_install"])
            self.assertEqual(proof["entry_tests"], {"total": 3, "passed": 3, "failed": 0})
            self.assertEqual(proof["cli_proof"]["version"], "0.1.8")
            self.assertTrue(proof["cli_proof"]["prefix_h5_check"]["localOnly"])
            self.assertTrue(proof["cli_proof"]["invalid_html"]["has_error"])
            self.assertTrue(proof["cli_proof"]["global_decoy_untouched"])

    def test_run_locked_app_cli_rejects_public_legacy_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            _write_fake_cli_snapshot(src, legacy_private=False)
            with self.assertRaises(ValueError):
                isolated_qa.run_locked_app_cli(src, isolated_qa.clean_env(root))


if __name__ == "__main__":
    unittest.main()
