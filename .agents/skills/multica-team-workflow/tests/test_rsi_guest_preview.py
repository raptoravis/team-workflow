from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import isolated_qa as runner


class TestGuestPreview(unittest.TestCase):
    def test_requires_exact_local_deployment(self):
        case = runner.GUEST_PREVIEW
        repo = Path(".")
        self.assertNotIn(case, runner.SCOPE)
        with self.assertRaisesRegex((RuntimeError, ValueError), "supplement requires"):
            runner.execute(repo, [case])
        with self.assertRaisesRegex((RuntimeError, ValueError), "invalid selection"):
            runner.execute(repo, [case, "guest-action-save"], expected_sha="a" * 40)

        with patch.object(runner, "versions", return_value={"deployed_sha": "a" * 40, "mode": "remote"}):
            with self.assertRaisesRegex((RuntimeError, ValueError), "version changed"):
                runner.execute(repo, [case], expected_sha="b" * 40)
            with self.assertRaisesRegex((RuntimeError, ValueError), "verified managed local"):
                runner.execute(repo, [case], expected_sha="a" * 40)

    def test_rejects_incomplete_backend_evidence(self):
        from tempfile import TemporaryDirectory

        case = runner.GUEST_PREVIEW
        with TemporaryDirectory() as directory:
            root = Path(directory)
            backend = root / "backend"
            backend.mkdir()

            def run(args, cwd, env):
                self.assertEqual(args[4].name, "isolated_guard.py")
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                cases = runner.FIXED_CASES[case][:-1]
                (root / f"{case}.xml").write_text("<testsuite>" + "".join(
                    f'<testcase name="{name}"/>' for name in cases) + "</testsuite>", encoding="utf8")
                return subprocess.CompletedProcess(args, 0)

            with patch.object(runner, "run", side_effect=run):
                with self.assertRaisesRegex((RuntimeError, ValueError), "incomplete isolated path evidence"):
                    runner.run_backend(case, backend, sys.executable, {})

    def test_isolated_child_imports_runner_modules(self):
        result = subprocess.run(
            runner.guest_preview_command(sys.executable, Path("invalid-snapshot")),
            cwd=env_isolation.TESTS_DIR, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid Greystone snapshot", result.stderr)
