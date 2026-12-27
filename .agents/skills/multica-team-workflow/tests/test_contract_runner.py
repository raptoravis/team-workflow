"""Contracts for shared read-only setup and per-test isolation."""
from pathlib import Path
import os
import sys
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import contracts
import repo_fixture
from setup_workflow import git, repository_id


class ContractRunner(unittest.TestCase):
    def run_chunk(self, writes, *, fail=False):
        def emit():
            for i, text in enumerate(writes):
                stream = sys.stderr if i % 2 else sys.stdout
                self.assertEqual(stream.write(text), len(text))
            if fail:
                self.fail("chunk assertion")

        def skip():
            self.skipTest("skipped case")

        suite = unittest.TestSuite([unittest.FunctionTestCase(emit), unittest.FunctionTestCase(skip)])
        with patch.object(unittest.defaultTestLoader, "loadTestsFromName", return_value=suite):
            ran, skipped, ok, report, _, first = contracts._run_chunk(["sample"])
        self.assertEqual((ran, skipped, ok, first), (2, 1, not fail, "sample"))
        return report

    def test_chunk_failure_keeps_stripped_combined_tail(self):
        for writes in (
            [],
            [" \t", "\u3000\n" * 5000],
            [" \n", " 甲\t", " \n", "乙 ", "\u2003" * 9000],
            ["甲" * 8000 + "🙂末行" + " " * 65536],
            ["甲", " \t" * 3000, "\u3000", "乙", "\n"],
            [" " * 5000 + "甲", "\t", " " * 3999 + "乙", "\n" * 8000],
            ["甲" * 4000, "乙" * 65536, "🙂", " " * 65536],
            list(" 甲🙂\t乙\n" * 2000),
        ):
            with self.subTest(count=len(writes)):
                report = self.run_chunk(writes, fail=True)
                head, marker, logs = report.partition("--- captured output ---\n")
                self.assertIn("Traceback", head)
                self.assertIn("AssertionError: chunk assertion", head)
                expected = "".join(writes).strip()[-4000:]
                self.assertEqual(bool(marker), bool(expected))
                self.assertEqual(logs, expected)

    def test_passing_chunk_discards_large_output_with_bounded_memory(self):
        if tracemalloc.is_tracing():
            self.skipTest("preserve existing allocation tracing")
        writes = ["甲" * 65536, "x" * 65536] * 64
        tracemalloc.start()
        try:
            report = self.run_chunk(writes)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(report, "")
        self.assertLess(peak, 1024 * 1024)

    def test_interleaving_keeps_each_selected_case_once(self):
        ids = [f"{mod}.Tests.test_{i}" for mod in ("test_native", "test_wizard", "test_light") for i in range(11)]
        suite = unittest.TestSuite()
        for name in ids:
            case = unittest.FunctionTestCase(lambda: None)
            case.id = lambda name=name: name
            suite.addTest(case)
        chunks = contracts._build_chunks(suite)
        self.assertCountEqual([name for chunk in chunks for name in chunk], ids)
        self.assertEqual(chunks[:2], [[ids[0]], [ids[11]]])

    def test_independent_checkouts_do_not_change_seed_or_sibling(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        first, second = root / "first", root / "second"
        repo_fixture.clone_fixture(first)
        repo_fixture.clone_fixture(second)
        self.assertTrue((first / ".git" / "info").is_dir())
        self.assertEqual(repo_fixture.seed_identity(), (repository_id(first), git(first, "branch", "--show-current")))
        original = (first / "README.md").read_bytes()
        (first / "README.md").write_bytes(b"changed")
        git(first, "add", "README.md")
        git(first, "branch", "local-only")
        for repo in (second, repo_fixture.seed()):
            self.assertEqual((repo / "README.md").read_bytes(), original)
            self.assertEqual(git(repo, "branch", "--list", "local-only"), "")
            self.assertEqual(git(repo, "diff", "--cached", "--name-only"), "")

    def test_git_path_only_uses_existing_sibling_binary_on_windows(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        direct = root / "mingw64" / "bin"
        path = os.environ.get("PATH", "")
        with patch.object(contracts.sys, "platform", "win32"), patch.object(
            contracts.shutil, "which", return_value=str(root / "cmd" / "git.exe")
        ):
            self.assertEqual(contracts._git_path(), path)
            direct.mkdir(parents=True)
            (direct / "git.exe").touch()
            self.assertEqual(contracts._git_path(), str(direct) + os.pathsep + path)
        self.assertEqual(os.environ.get("PATH", ""), path)

    def test_branch_probes_are_isolated_and_bypass_changed_repositories(self):
        import native
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo = root / "copy"
        repo_fixture.clone_fixture(repo)
        repo_fixture.use_seed_probes(self, repo)
        repository, branch = repo_fixture.seed_identity()
        state = dict(repo_dir=str(repo), workspace="ws", project="p", repository=repository, branch=branch)
        _, report = native.catalog_needs_bootstrap(state, allow_local_ref=True)
        self.assertEqual(report["status"], "missing")
        report["status"] = "changed"
        self.assertEqual(native.catalog_needs_bootstrap(state, allow_local_ref=True)[1]["status"], "missing")
        git(repo, "remote", "set-url", "origin", str(root / "different"))
        self.assertEqual(native.catalog_needs_bootstrap(state, allow_local_ref=True)[1]["status"], "unverified")
