import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import playwright_agents as pw


class Publication(unittest.TestCase):
    def test_protection_precedes_directory_and_colocated_exceptions(self):
        options = dict(playwright_root="web", playwright_test_dir="e2e")
        for segment in ("package.json", "PYPROJECT.toml", ".mCp.JsOn", ".Env.local", "NUL.log",
                        "aux.py", "COM1.test.ts", "lpt9.txt", "package.json.", ".git.", ".mcp.json ",
                        "pyproject.toml:ads", ".mtw", "node_modules", "..", "", "a\nb"):
            for prefix in ("tests", "pkg/__tests__", "web/e2e"):
                for suffix in ("", "/ok.test.js"):
                    path = f"{prefix}/{segment}{suffix}"
                    with self.subTest(path=path):
                        self.assertFalse(pw.is_testbot_allowed_path(path, **options))
                        with self.assertRaises(ValueError):
                            pw.validate_testbot_paths(["tests/a.ts", path], **options)
        valid = ["tests/fixtures/go.mod", "tests/fixtures/setup.py", "tests/fixtures/package-lock.json",
                 "tests/package.json.fixture", "tests/com10.ts", "tests/auxiliary.ts",
                 "web/e2e/测试.json", "src/foo_test.go", "src/conftest.py", ".mtw/tests/manifest.json"]
        self.assertEqual(pw.validate_testbot_paths(valid, **options), valid)

    def test_index_and_commit_are_checked_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args], cwd=repo
                ).decode().strip()

            git("init", "-q")
            git("commit", "-qm", "base", "--allow-empty")
            base = git("rev-parse", "HEAD")
            (repo / "tests").mkdir()
            path = "tests/ok test.py"
            (repo / path).write_text("pass\n")
            git("add", path)
            self.assertEqual(pw.publication_paths(repo, base, committed=False), [path])
            blob = git("rev-parse", ":" + path)
            git("update-index", "--add", "--cacheinfo", f"120000,{blob},tests/link")
            with self.assertRaises(ValueError):
                pw.publication_paths(repo, base, committed=False)
            git("update-index", "--force-remove", "tests/link")
            with self.assertRaises(ValueError):
                pw.publication_paths(repo, base, committed=True)
            git("commit", "-qm", "test")
            self.assertEqual(pw.publication_paths(repo, base, committed=True), [path])
            with self.assertRaises(ValueError):
                pw.publication_paths(repo, base, committed=False)
            head = git("rev-parse", "HEAD")
            git("rm", "-q", path)
            with self.assertRaises(ValueError):
                pw.publication_paths(repo, head, committed=False)
            git("restore", "--staged", "--worktree", path)
            (repo / "tests/package.json").write_text("{}\n")
            git("add", "tests/package.json")
            with self.assertRaises(ValueError):
                pw.publication_paths(repo, head, committed=False)
            git("commit", "-qm", "protected")
            with self.assertRaises(ValueError):
                pw.publication_paths(repo, head, committed=True)

    def test_raw_diff_parser_and_validator_enforce_modes_and_statuses(self):
        z = "\0"
        sha0, sha1 = "0" * 40, "a" * 40
        raw_ok = f":000000 100644 {sha0} {sha1} A{z}tests/a.py{z}:100644 100644 {sha1} {sha1} M{z}tests/b.py{z}"
        entries = pw.parse_raw_diff(raw_ok)
        self.assertEqual(pw.validate_raw_diff_entries(entries), ["tests/a.py", "tests/b.py"])

        # Delete rejected by default, allowed when allow_delete=True
        raw_del = f":100644 000000 {sha1} {sha0} D{z}tests/a.py{z}"
        del_entries = pw.parse_raw_diff(raw_del)
        with self.assertRaises(ValueError):
            pw.validate_raw_diff_entries(del_entries, allow_delete=False)
        self.assertEqual(pw.validate_raw_diff_entries(del_entries, allow_delete=True), ["tests/a.py"])

        # Mode flip rejected by default, allowed only when allow_mode_change=True
        raw_chmod = f":100644 100755 {sha1} {sha1} M{z}.mtw/verify/scripts/run.sh{z}"
        chmod_entries = pw.parse_raw_diff(raw_chmod)
        with self.assertRaises(ValueError):
            pw.validate_raw_diff_entries(chmod_entries, allow_mode_change=False)
        self.assertEqual(
            pw.validate_raw_diff_entries(chmod_entries, allow_mode_change=True),
            [".mtw/verify/scripts/run.sh"],
        )

        # Symlink (120000), gitlink (160000), typechange (T) always rejected
        for bad_raw in (
            f":000000 120000 {sha0} {sha1} A{z}tests/link.py{z}",
            f":000000 160000 {sha0} {sha1} A{z}tests/submod{z}",
            f":100644 120000 {sha1} {sha1} T{z}tests/a.py{z}",
        ):
            with self.subTest(bad_raw=bad_raw):
                with self.assertRaises(ValueError):
                    pw.validate_raw_diff_entries(
                        pw.parse_raw_diff(bad_raw), allow_delete=True, allow_mode_change=True
                    )

        # Truncated / malformed raw diff rejected
        for malformed in ("not-a-header\0a.py\0", f":000000 100644 {sha0} {sha1} A\0tests/a.py"):
            with self.assertRaises(ValueError):
                pw.parse_raw_diff(malformed)
