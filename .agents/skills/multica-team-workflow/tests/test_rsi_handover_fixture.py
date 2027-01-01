"""The supplemental handover fixture must run under the fixed backend guard."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import qa_samples
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import isolated_qa as runner


class HandoverFixture(unittest.TestCase):
    @qa_samples.with_samples
    def test_guarded_fixture_requires_the_full_matrix(self):
        with tempfile.TemporaryDirectory() as directory:
            backend = Path(directory) / "src/backend"
            (backend / "tests").mkdir(parents=True)
            report = backend.parent / (runner.HANDOVER + ".xml")

            def run(args, cwd, env):
                self.assertEqual(cwd, backend)
                self.assertIn(runner.HERE / "isolated_guard.py", args)
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                self.assertEqual(args[-1], "tests/test_mtw_synthetic_handover.py")
                report.write_text("<testsuite>" + "".join(
                    f'<testcase name="{name}"/>' for name in runner.HANDOVER_CASES[:-1]
                ) + "</testsuite>", encoding="utf8")
                return subprocess.CompletedProcess(args, 0)

            with patch.object(runner, "run", side_effect=run):
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    runner.run_backend(runner.HANDOVER, backend, Path(sys.executable), {})
                with self.assertRaises(FileExistsError):
                    runner.run_backend(runner.HANDOVER, backend, Path(sys.executable), {})
