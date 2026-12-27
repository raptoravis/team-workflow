"""Contracts for shared read-only setup and per-test isolation."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import contracts
import repo_fixture
from setup_workflow import git, repository_id


class ContractRunner(unittest.TestCase):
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
