"""Offline verification must own its directories and use only local fixtures."""
import contextlib
import io
import json
import os
from pathlib import Path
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
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.sandbox = self.base / "sandbox"
        self.args = ["--repo-dir", str(ROOT), "--sandbox-dir", str(self.sandbox)]

    def invoke(self, command, *extra):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(harness.main([command, *self.args, *extra]), 0)
        return json.loads(buf.getvalue())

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


if __name__ == "__main__":
    unittest.main()
