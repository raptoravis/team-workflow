"""Target-owned QA setup must follow the tested commit and preserve isolation."""
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import doki_local_server as server
import isolated_qa as runner
import qa_setup
from qa_setup_fixture import write_setup
from setup_workflow import git


class TargetSetup(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.src = self.root / "src"

    def test_matrix_uses_tested_commit_even_when_checkout_has_a_different_recipe(self):
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "--template=")
        for folder in ("backend", "frontend/messages", "scripts", "packages"):
            (repo / folder).mkdir(parents=True)
            (repo / folder / "data").touch()
        (repo / "backend/uv.lock").write_bytes(b"locked")
        argv = ["uv", "sync", "--offline", "--frozen", "--python", "3.13"]
        path = write_setup(repo, **{"isolated-backend": [dict(argv=argv, timeout=39)]})
        git(repo, "add", ".")
        git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "target")
        sha = git(repo, "rev-parse", "HEAD")
        path.write_text("invalid checkout recipe")
        runner.extract(repo, self.src, sha, False, setup=True)

        def install(args, cwd, env, timeout):
            self.assertEqual(args, argv)
            self.assertEqual(timeout, 39)
            self.assertEqual(cwd, self.src / "backend")
            python = server._venv_python(Path(env["UV_PROJECT_ENVIRONMENT"]))
            python.parent.mkdir(parents=True)
            python.touch()
            return subprocess.CompletedProcess(args, 0)

        receipt = {}
        with patch.object(runner.shutil, "which", return_value="uv"), patch.object(runner, "run", side_effect=install):
            runner.prepare_matrix_python(self.src / "backend", self.root, {}, receipt=receipt)
        self.assertEqual(receipt["python"], "3.13")
        self.assertEqual(path.read_text(), "invalid checkout recipe")

    def test_missing_or_untrusted_config_never_runs_an_implicit_install(self):
        with patch.object(server.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "setup.json.*server-frontend"):
                server._ensure_frontend_modules(self.root, self.src, self.root)
            for argv in (["cmd", "/c", "echo"], ["npm", "ci", "--prefix", "../other"],
                         ["npm", "ci", "&"], "npm ci", []):
                with self.subTest(argv=argv), self.assertRaises(ValueError):
                    write_setup(self.src, **{"server-frontend": [dict(argv=argv, timeout=30)]})
                    server._ensure_frontend_modules(self.root, self.src, self.root)
            run.assert_not_called()

    def test_absent_profile_in_target_commit_is_reported_without_checkout_fallback(self):
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "--template=")
        (repo / "data").touch()
        git(repo, "add", "data")
        git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "old")
        sha = git(repo, "rev-parse", "HEAD")
        write_setup(repo, **{"server-frontend": [dict(argv=["npm", "ci"], timeout=30)]})
        with self.assertRaisesRegex(qa_setup.SetupError, "setup.json.*" + sha):
            runner.extract_paths(repo, self.src, sha, ["data", qa_setup.PATH])

    def test_isolated_install_cannot_relax_guards(self):
        for kind, argv, timeout in (
            ("isolated-npm", ["npm", "ci"], 60),
            ("isolated-uv", ["uv", "sync", "--python", "3.12"], 60),
            ("isolated-uv", ["uv", "sync", "--frozen", "--python", "../python"], 60),
            ("assets", ["node", "scripts/../escape.mjs"], 60),
            ("npm", ["npm", "ci"], True),
            ("npm", ["npm", "ci"], 241),
        ):
            with self.subTest(argv=argv, timeout=timeout), self.assertRaises(ValueError):
                write_setup(self.src, test=[dict(argv=argv, timeout=timeout)])
                qa_setup.commands(self.src, "test", kind)

    def test_setup_change_invalidates_cached_dependencies_with_unchanged_locks(self):
        def hashes():
            return (server._backend_hash(self.src),
                    server._sha256_files(server._frontend_lock_files(self.src)),
                    server._sha256_files(server._frontend_deps_files(self.src)))

        write_setup(self.src, **{"server-frontend": [dict(argv=["npm", "ci"], timeout=30)]})
        old = hashes()
        write_setup(self.src, **{"server-frontend": [dict(argv=["npm", "ci", "--offline"], timeout=30)]})
        for previous, current in zip(old, hashes()):
            self.assertNotEqual(previous, current)

    def test_assets_run_in_target_order_in_frontend(self):
        steps = [dict(argv=["node", "scripts/first.mjs"], timeout=15),
                 dict(argv=["node", "scripts/second.mjs"], timeout=25)]
        write_setup(self.src, **{"frontend-assets": steps})
        with patch.object(server.subprocess, "run") as run:
            server._run_frontend_predev(self.src)
        self.assertEqual([call.args[0] for call in run.call_args_list], [step["argv"] for step in steps])
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [15, 25])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["cwd"], self.src / "frontend")
