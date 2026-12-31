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
    def test_shared_runtime_keeps_local_state_independent_and_explicit_sources_real(self):
        import runtime_bundle
        first, second = unittest.TestCase(), unittest.TestCase()
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        original = runtime_bundle.runtime_scripts
        try:
            repo_fixture.use_runtime_fixture(first)
            first_scripts = runtime_bundle.runtime_scripts(root / "first", apply=True)
            preview = runtime_bundle.runtime_scripts(root / "second", apply=False)
            self.assertFalse(preview.exists())
            self.assertEqual(runtime_bundle.installed_home(first_scripts / "fixture.py"), root / "first")
            runtime_bundle.validate_cache_entry(root / "first/releases")
            repo_fixture.use_runtime_fixture(second)
            other_scripts = runtime_bundle.runtime_scripts(root / "other", apply=True)
            original_body = (other_scripts / "fixture.py").read_bytes()
            (first_scripts / "fixture.py").write_bytes(b"changed\n")
            self.assertEqual((other_scripts / "fixture.py").read_bytes(), original_body)
            runtime_bundle.validate_cache_entry(root / "other/releases")
            # A custom source still computes its own digest/path, without
            # publishing anything in preview mode.
            source = root / "source"
            (source / "scripts").mkdir(parents=True)
            (source / "scripts/sample.py").write_text("VALUE = 1\n", encoding="utf8")
            custom = runtime_bundle.runtime_scripts(root / "custom", apply=False, source=source)
            self.assertEqual(custom, original(root / "custom", apply=False, source=source))
            self.assertNotEqual(custom, first_scripts)
        finally:
            second.doCleanups()
            first.doCleanups()
        self.assertIs(runtime_bundle.runtime_scripts, original)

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
        # Include an unknown integration module: adding tests must not require
        # updating a hand-maintained list of expensive modules in the runner.
        classes = ("test_native.Tests", "test_wizard.Unit", "test_wizard.EndToEnd", "test_new_git_integration.Tests")
        ids = [f"{cls}.test_{i}" for cls in classes for i in range(11)]
        suite = unittest.TestSuite()
        for name in ids:
            case = unittest.FunctionTestCase(lambda: None)
            case.id = lambda name=name: name
            suite.addTest(case)
        chunks = contracts._build_chunks(suite)
        self.assertCountEqual([name for chunk in chunks for name in chunk], ids)
        self.assertTrue(all(len(chunk) == 1 for chunk in chunks))
        self.assertEqual(chunks[:8], [[ids[i]] for i in (0, 11, 22, 33, 1, 12, 23, 34)])

    def test_cost_hints_prioritize_slow_cases_and_batch_only_known_fast_classes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "contract_costs.json").write_text(
            '{"test_fast.Cases": 0.01, "test_slow.Cases": 5}', encoding="utf-8")
        ids = [f"{name}.test_{i}" for name, count in (
            ("test_fast.Cases", 11), ("test_slow.Cases", 2), ("test_new.Cases", 2)) for i in range(count)]
        suite = unittest.TestSuite()
        for name in ids:
            case = unittest.FunctionTestCase(lambda: None)
            case.id = lambda name=name: name
            suite.addTest(case)
        with patch.object(contracts, "TESTS_DIR", root):
            chunks = contracts._build_chunks(suite)
        self.assertCountEqual([name for chunk in chunks for name in chunk], ids)
        self.assertEqual(chunks[:4], [[name] for name in ids[11:]])
        self.assertEqual([len(chunk) for chunk in chunks[4:]], [8, 3])

    def test_slow_method_hint_is_not_hidden_in_a_fast_class_batch(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "contract_costs.json").write_text(
            '{"test_fast.Cases": 0.01, "test_fast.Cases.test_5": 12}', encoding="utf8")
        ids = [f"test_fast.Cases.test_{i}" for i in range(11)]
        suite = unittest.TestSuite()
        for name in ids:
            case = unittest.FunctionTestCase(lambda: None)
            case.id = lambda name=name: name
            suite.addTest(case)
        with patch.object(contracts, "TESTS_DIR", root):
            chunks = contracts._build_chunks(suite)
        self.assertCountEqual([name for chunk in chunks for name in chunk], ids)
        self.assertEqual(chunks[0], [ids[5]])
        self.assertEqual([len(chunk) for chunk in chunks[1:]], [5, 5])

    def test_installation_host_probe_is_shared_but_results_and_overrides_are_isolated(self):
        import execution_environment
        import setup_workflow
        observed = dict(version=1, os="linux", python="3.12.1", tools=["git"])
        first, second = unittest.TestCase(), unittest.TestCase()
        repo_fixture._host_capabilities.cache_clear()
        try:
            with patch.object(execution_environment, "local_capabilities", return_value=observed) as probe:
                repo_fixture.use_host_capabilities(first)
                result = setup_workflow.local_capabilities()
                result["tools"].append("node")
                repo_fixture.use_host_capabilities(second)
                self.assertEqual(setup_workflow.local_capabilities(), observed)
                probe.assert_called_once_with()
                # Host discovery tests can still inject a different environment.
                with patch.object(setup_workflow, "local_capabilities", return_value={}):
                    self.assertEqual(setup_workflow.local_capabilities(), {})
                self.assertEqual(setup_workflow.local_capabilities(), observed)
        finally:
            second.doCleanups()
            first.doCleanups()
            repo_fixture._host_capabilities.cache_clear()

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
