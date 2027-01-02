"""Offline verification must own its directories and use only local fixtures."""
import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".agents/skills/multica-team-workflow/scripts"
sys.path.insert(0, str(ROOT / ".mtw/verify/scripts"))
import sandbox_harness as harness


class SandboxTests(unittest.TestCase):
    _PREVERIFIED_BUNDLE = None

    @classmethod
    def setUpClass(cls):
        orig_path = list(sys.path)
        sys.path.insert(0, str(SCRIPTS))
        try:
            import runtime_bundle as rb
            cls._PREVERIFIED_BUNDLE = rb
            with tempfile.TemporaryDirectory() as tmp:
                scripts_out = rb.runtime_scripts(Path(tmp), apply=True, source=SCRIPTS.parent)
                rb.mark_verified(scripts_out.parent.name)
        finally:
            sys.path[:] = orig_path

    def setUp(self):
        orig_sys_path = list(sys.path)
        orig_sys_modules = dict(sys.modules)

        def _restore_import_state():
            api_mod = sys.modules.get("multica_api")
            if api_mod is not None:
                if hasattr(api_mod, "workspace_id"):
                    api_mod.workspace_id.set(None)
                if hasattr(api_mod, "profile"):
                    api_mod.profile.set(None)
            sys.path[:] = orig_sys_path
            for mod_name in list(sys.modules):
                if mod_name not in orig_sys_modules:
                    sys.modules.pop(mod_name, None)
                elif sys.modules[mod_name] is not orig_sys_modules[mod_name]:
                    sys.modules[mod_name] = orig_sys_modules[mod_name]

        self.addCleanup(_restore_import_state)
        self.enterContext(patch.dict(os.environ, {"MTW_PASSWORD_POPUP": "0"}))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.sandbox = self.base / "sandbox"
        self.evidence = self.base / "evidence"
        self.args = ["--repo-dir", str(ROOT), "--sandbox-dir", str(self.sandbox)]

    def invoke(self, command, *extra):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(harness.main([command, *self.args, *extra]), 0)
        return json.loads(buf.getvalue())

    def test_check_fails_before_reusing_directories_and_preserves_failed_run(self):
        with patch.object(harness, "cmd_launch", return_value=0) as launch, \
                patch.object(harness, "cmd_doctor", return_value=1), \
                patch.object(harness, "cmd_drive") as drive, patch.object(harness, "cmd_cleanup") as clean:
            self.sandbox.mkdir()
            for path in (self.sandbox, self.sandbox / "nested", self.base, ROOT):
                with self.assertRaises(ValueError):
                    self.invoke("check", "--evidence-dir", str(path))
            self.evidence.mkdir()
            sentinel = self.evidence / "previous"
            sentinel.touch()
            with self.assertRaises(ValueError):
                self.invoke("check", "--evidence-dir", str(self.evidence))
            launch.assert_not_called()
            sentinel.unlink()
            self.assertEqual(harness.main(["check", *self.args, "--evidence-dir", str(self.evidence)]), 1)
            launch.assert_called_once()
            drive.assert_not_called()
            clean.assert_not_called()

    def test_installed_verification_command_runs_every_journey_and_keeps_evidence(self):
        skill = (ROOT / ".mtw/verify/SKILL.md").read_text(encoding="utf8")
        manifest = json.loads((ROOT / ".mtw/verify/manifest.json").read_bytes())
        front, *steps = skill.strip().split("\n## ")
        self.assertIn("name: " + manifest["name"], front.splitlines())
        self.assertEqual([step.splitlines()[0] for step in steps], ["Launch", "Doctor", "Drive", "Evidence", "Cleanup"])
        command, doctor, drive, evidence, cleanup = [section.split("\n", 1)[1] for section in steps]
        self.assertEqual(doctor, harness.cmd_doctor.__name__)
        self.assertEqual(drive, harness.cmd_drive.__name__ + "(all)")
        self.assertEqual(cleanup, harness.cmd_cleanup.__name__)
        interpreter, script, *args = shlex.split(command)
        self.assertEqual(interpreter, "python")
        self.assertIn(script, manifest["helpers"])
        self.assertEqual(ROOT / script, Path(harness.__file__).resolve())
        values = {"$SANDBOX_DIR": str(self.sandbox), "$EVIDENCE_DIR": str(self.evidence)}
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            code = harness.main([values.get(a, a) for a in args] + ["--repo-dir", str(ROOT)])
        self.assertEqual(code, 0, buf.getvalue())
        self.assertTrue(json.loads(buf.getvalue())["evidence_intact"])
        self.assertFalse(self.sandbox.exists())
        summary_path = Path(evidence.replace("$EVIDENCE_DIR", str(self.evidence)))
        self.assertEqual(summary_path.parent, self.evidence)
        summary = json.loads(summary_path.read_bytes())
        self.assertIs(summary["ok"], True)
        self.assertEqual(len(summary["journeys"]), 3)
        for journey in ("wizard-preview", "work-window", "explore-audit"):
            self.assertTrue(json.loads((self.evidence / f"journey-{journey}.json").read_bytes())["ok"])

    def test_evidence_is_required_before_cleanup_and_checked_again_afterwards(self):
        self.invoke("launch")
        self.evidence.mkdir()
        summary = self.evidence / "verify-summary.json"
        args = ["--evidence-dir", str(self.evidence)]
        for raw in (None, b"{", b"[]", b'{"ok":false}', b'{"ok":"true"}', b'{"ok":1}', b"\xff"):
            if raw is not None:
                summary.write_bytes(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.invoke("cleanup", *args)
            self.assertTrue((self.sandbox / "sandbox.json").is_file())
        summary.write_text('{"ok":true}')
        with patch.object(harness, "_rmtree_force", side_effect=lambda _: summary.write_text('{ "ok":true }')):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.invoke("cleanup", *args)
        for _ in range(2):
            self.assertTrue(self.invoke("cleanup", *args)["evidence_intact"])

    def test_summary_cannot_point_into_sandbox(self):
        self.evidence.mkdir()
        summary = self.evidence / "verify-summary.json"
        self.sandbox.mkdir()
        target = self.sandbox / "result"
        target.write_text('{"ok":true}')
        try:
            summary.symlink_to(target)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaisesRegex(ValueError, "regular"):
            self.invoke("cleanup", "--evidence-dir", str(self.evidence))
        self.assertTrue(target.exists())

    def test_launch_and_cleanup_reject_unowned_directories(self):
        self.sandbox.mkdir()
        keep = self.sandbox / "unrelated.txt"
        keep.write_text("keep", encoding="utf-8")
        valid = dict(magic=harness.SANDBOX_MAGIC, sandbox_dir=str(self.sandbox), repo_dir=str(ROOT),
                     **{k: str(v) for k, v in harness._sandbox_paths(self.sandbox).items()})
        for marker in ({}, dict(valid, magic="other"), dict(valid, repo_dir=str(self.base)),
                       dict(valid, sandbox_dir=str(self.base)), dict(valid, state_dir=str(self.base))):
            (self.sandbox / "sandbox.json").write_text(json.dumps(marker), encoding="utf-8")
            for command in ("launch", "cleanup"):
                with self.subTest(command=command, marker=marker), patch.object(harness, "_rmtree_force") as remove:
                    with self.assertRaises(ValueError):
                        self.invoke(command)
                    remove.assert_not_called()
                    self.assertTrue(keep.exists())
        with self.assertRaises(ValueError):
            harness._ensure_outside_repo(self.sandbox, self.base, "sandbox")

    def test_real_preview_only_runs_local_git_and_keeps_evidence(self):
        meta = self.invoke("launch")
        try:
            seed = Path(meta["seed_repo"])
            self.assertEqual(Path(harness._git(seed, "remote", "get-url", "origin")).resolve(),
                             self.sandbox / "origin.git")
            calls = []
            popen = subprocess.Popen

            def check_process(cmd, *args, **kw):
                calls.append(cmd[1])
                self.assertEqual(cmd[0], "git")
                self.assertNotIn(cmd[1], ("ls-remote", "fetch", "push", "pull"))
                self.assertEqual(kw["env"]["GIT_ALLOW_PROTOCOL"], "file")
                self.assertNotIn("MTW_TEST_HOST_ONLY", kw["env"])
                return popen(cmd, *args, **kw)

            with patch.dict(os.environ, MTW_TEST_HOST_ONLY="1"), patch.object(subprocess, "Popen", check_process):
                result = harness._run_journey_wizard_preview(ROOT, meta, SCRIPTS)
                self.assertEqual(os.environ["MTW_TEST_HOST_ONLY"], "1")
            self.assertTrue(result["ok"])
            self.assertEqual(result["platform_writes"], 0)
            self.assertIn("rev-parse", calls)
            with self.assertRaises(ValueError):
                self.invoke("cleanup", "--evidence-dir", str(self.sandbox / "evidence"))
            self.assertTrue(seed.is_dir())
        finally:
            self.assertTrue(self.invoke("cleanup")["sandbox_removed"])

    def test_doctor_publishes_and_verifies_immutable_runtime_snapshot_in_external_sandbox(self):
        sys.path.insert(0, str(SCRIPTS))
        import runtime_bundle as bundle

        meta = self.invoke("launch")
        try:
            with patch.object(bundle, "_VERIFIED_SOURCES", set()):
                report = self.invoke("doctor")
            self.assertTrue(report["ok"])
            self.assertEqual(report["status"], "ok")
            by_name = {row["name"]: row for row in report["checks"]}
            snap = by_name["runtime_bundle_snapshot"]
            self.assertTrue(snap["ok"])
            self.assertRegex(snap["release"], r"^[0-9a-f]{24}$")
            releases_dir = Path(meta["state_dir"]) / "releases"
            release_root = releases_dir / snap["release"]
            self.assertEqual((release_root / ".mtw-release").read_text(encoding="ascii"), snap["release"])
            self.assertEqual(bundle.installed_home(release_root / "scripts" / "worker_context.py"), Path(meta["state_dir"]))
            bundle.validate_cache_entry(releases_dir)
        finally:
            self.assertTrue(self.invoke("cleanup")["sandbox_removed"])

    def test_forbidden_subprocess_fails_even_if_caller_swallows_error(self):
        meta = {"seed_repo": str(self.sandbox), "multica_config_root": str(self.base)}
        for cmd in (["git", "ls-remote", "origin"], ["gh", "api"], ["codex", "debug", "models"], ["multica"]):
            with self.subTest(cmd=cmd), patch.object(subprocess, "Popen") as spawn:
                with self.assertRaises(RuntimeError), harness._offline_preview(meta):
                    with contextlib.suppress(RuntimeError):
                        subprocess.run(cmd, cwd=self.sandbox)
                spawn.assert_not_called()

    def test_drive_wizard_preview_emits_full_admin_plan_with_zero_platform_or_disk_writes(self):
        meta = self.invoke("launch")
        drive_report = self.invoke(
            "drive",
            "--evidence-dir", str(self.evidence),
            "--journey", "wizard-preview",
        )
        self.assertTrue(drive_report["ok"])
        self.assertEqual(drive_report["format"], "mtw-verify-evidence-v1")

        journey_file = self.evidence / "journey-wizard-preview.json"
        summary_file = self.evidence / "verify-summary.json"
        self.assertTrue(journey_file.is_file())
        self.assertTrue(summary_file.is_file())
        journey_doc = json.loads(journey_file.read_text(encoding="utf-8"))
        self.assertTrue(journey_doc["ok"])
        self.assertEqual(journey_doc["platform_writes"], 0)
        self.assertTrue(any("仅预览，未修改项目或节点。" in line for line in journey_doc["excerpt"]))

        platform_doc = json.loads(Path(meta["mock_platform"]).read_text(encoding="utf-8"))
        self.assertEqual(platform_doc["writes"], 0)

        # Dry-run preview must not persist any installation manifests or create managed worktrees.
        state_dir = Path(meta["state_dir"])
        for forbidden in ("native.json", "team.json", "set.json", "resources.json", "dispatch-config.json"):
            self.assertFalse((state_dir / forbidden).exists(), forbidden)
        self.assertEqual(list(state_dir.glob("local-node-*.json*")), [])
        self.assertEqual(list(Path(meta["worktrees_dir"]).iterdir()), [])

        cleaned = self.invoke("cleanup", "--evidence-dir", str(self.evidence))
        self.assertTrue(cleaned["sandbox_removed"])
        self.assertTrue(cleaned["evidence_intact"])
        self.assertTrue(journey_file.is_file())
        self.assertTrue(summary_file.is_file())



if __name__ == "__main__":
    unittest.main()
