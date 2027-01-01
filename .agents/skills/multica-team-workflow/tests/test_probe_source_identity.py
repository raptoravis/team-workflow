"""Diagnostic text equivalence must preserve raw evidence and reject changed source."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import probe_source_identity as identity  # noqa: E402
import runtime_bundle  # noqa: E402


class ProbeSourceIdentity(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.source = self.root / "export"
        (self.source / "app").mkdir(parents=True)
        (self.repo / "app").mkdir()
        self.original = b"VALUE = 1\nSECOND = 2\n"
        (self.repo / "app/worker.py").write_bytes(self.original)
        self.git("init", "--quiet")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("add", "--", "app/worker.py")
        self.git("-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "baseline")
        self.sha = self.git("rev-parse", "HEAD").decode().strip()

    def git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                                capture_output=True, env=dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                                                             GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0"))
        return result.stdout

    def compare(self, paths=("app/worker.py",)):
        return identity.compare_sources(self.repo, self.sha, self.source, paths)

    def test_lf_and_crlf_match_without_rewriting_files_or_losing_raw_evidence(self):
        observed = self.original.replace(b"\n", b"\r\n")
        path = self.source / "app/worker.py"
        path.write_bytes(observed)
        result = self.compare()
        row, = result["files"]
        self.assertTrue(result["matches"])
        self.assertTrue(result["advisory_only"])
        self.assertFalse(row["raw_matches_ref"])
        self.assertNotEqual(row["raw_sha256"], row["reference_raw_sha256"])
        self.assertEqual(row["lf_sha256"], row["reference_lf_sha256"])
        self.assertEqual(path.read_bytes(), observed)
        self.assertEqual((self.repo / "app/worker.py").read_bytes(), self.original)

    def test_text_changes_and_bom_are_not_normalized_away(self):
        for content in (b"VALUE = 3\nSECOND = 2\n", b"VALUE=1\nSECOND=2\n",
                        b"\xef\xbb\xbf" + self.original, self.original + b"# changed\n"):
            with self.subTest(content=content):
                (self.source / "app/worker.py").write_bytes(content)
                self.assertFalse(self.compare()["matches"])

    def test_checkout_default_and_duplicate_paths(self):
        result = identity.compare_sources(self.repo, self.sha, None, ["app/worker.py", "app\\worker.py"])
        self.assertTrue(result["matches"])
        self.assertEqual(len(result["files"]), 1)
        self.assertTrue(result["files"][0]["raw_matches_ref"])

    def test_cli_distinguishes_match_mismatch_and_invalid_request(self):
        base = ["--repo", str(self.repo), "--sha", self.sha, "--source-root", str(self.source),
                "--path", "app/worker.py"]
        for data, code in ((self.original, 0), (b"VALUE = 9\n", 2)):
            (self.source / "app/worker.py").write_bytes(data)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(identity.main(base), code)
            receipt = json.loads(output.getvalue())
            self.assertEqual(receipt["matches"], code == 0)
            self.assertNotIn("VALUE", output.getvalue())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(identity.main(["--repo", str(self.repo), "--sha", "HEAD",
                                            "--path", "app/worker.py"]), 1)
        self.assertEqual(json.loads(output.getvalue())["error"], "full_commit_required")

    def test_private_and_escaping_paths_are_rejected_before_git_or_file_reads(self):
        for path in ("../worker.py", "/tmp/worker.py", "C:/worker.py", ".env",
                     ".env.local/worker.py", ".git/hooks/worker.py", ".ssh/key.py", "settings.json"):
            with self.subTest(path=path), patch.object(identity, "_git", side_effect=AssertionError("unexpected Git")):
                with self.assertRaises(identity.IdentityError):
                    identity.compare_sources(self.repo, self.sha, self.source, [path])

    def test_symbolic_source_is_not_followed(self):
        outside = self.root / "outside.py"
        outside.write_bytes(self.original)
        path = self.source / "app/worker.py"
        try:
            path.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("Symbolic link creation unavailable")
        with self.assertRaisesRegex(identity.IdentityError, "redirected_source_path"):
            self.compare()

    def test_source_and_reference_size_limits(self):
        path = self.source / "app/worker.py"
        path.write_bytes(self.original)
        with patch.object(identity, "MAX_SOURCE_BYTES", 4):
            with self.assertRaisesRegex(identity.IdentityError, "invalid_source_file"):
                self.compare()
            path.write_bytes(b"x\n")
            with self.assertRaisesRegex(identity.IdentityError, "invalid_reference_file"):
                self.compare()

    def test_non_commit_or_missing_reference_is_not_accepted(self):
        (self.source / "app/worker.py").write_bytes(self.original)
        tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        with self.assertRaisesRegex(identity.IdentityError, "commit_reference_required"):
            identity.compare_sources(self.repo, tree, self.source, ["app/worker.py"])
        with self.assertRaises(identity.IdentityError):
            identity.compare_sources(self.repo, "0" * 40, self.source, ["app/worker.py"])

    def test_missing_partial_clone_blob_is_not_lazily_fetched(self):
        self.git("config", "uploadpack.allowFilter", "true")
        target = self.root / "partial"
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        subprocess.run(["git", "clone", "--quiet", "--filter=blob:none", "--no-checkout", "--no-local",
                        self.repo.as_uri(), str(target)], check=True, capture_output=True, env=env)
        blob = self.git("rev-parse", "HEAD:app/worker.py").decode().strip()
        (self.source / "app/worker.py").write_bytes(self.original)
        with self.assertRaises(identity.IdentityError):
            identity.compare_sources(target, self.sha, self.source, ["app/worker.py"])
        result = subprocess.run(["git", "--no-lazy-fetch", "-C", str(target), "cat-file", "-e", blob],
                                capture_output=True, env=env)
        self.assertNotEqual(result.returncode, 0)

    def test_diagnostic_equivalence_does_not_replace_runtime_byte_integrity(self):
        windows = self.original.replace(b"\n", b"\r\n")
        (self.source / "app/worker.py").write_bytes(windows)
        self.assertTrue(self.compare()["matches"])
        self.assertNotEqual(runtime_bundle._version({"scripts/worker.py": windows}),
                            runtime_bundle._version({"scripts/worker.py": self.original}))

    def test_helper_runs_from_a_published_runtime_outside_the_checkout(self):
        package = Path(__file__).resolve().parents[1]
        installed = runtime_bundle.runtime_scripts(self.root / "installed", apply=True, source=package)
        (self.source / "app/worker.py").write_bytes(self.original.replace(b"\n", b"\r\n"))
        result = subprocess.run([sys.executable, str(installed / "probe_source_identity.py"),
                                 "--repo", str(self.repo), "--sha", self.sha,
                                 "--source-root", str(self.source), "--path", "app/worker.py"],
                                cwd=self.root, capture_output=True, check=True)
        self.assertTrue(json.loads(result.stdout)["matches"])


if __name__ == "__main__":
    unittest.main()
