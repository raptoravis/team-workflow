"""CLI self-documentation contracts: dangerous look-alike entry points are labelled where the agent reads them (--help)."""
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import wizard  # noqa: E402


class CliContracts(unittest.TestCase):
    def test_contract_progress_keeps_failures_and_reports_finished_batches(self):
        import contracts
        import repo_fixture
        from concurrent.futures import ThreadPoolExecutor
        out, err = io.StringIO(), io.StringIO()
        chunks = [["test_wizard.Installation.sample"], ["test_node_refresh.NodeRefresh.sample"]]

        def sample(ids):
            failed = ids == chunks[1]
            return 1, 0, not failed, "sample failure" if failed else "", 0.1, ids[0]

        with (
            # A nested run must not leave this worker using its deleted temporary checkout.
            patch.object(repo_fixture, "create_seed", return_value=repo_fixture.seed()),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(contracts, "_discover", return_value=unittest.TestSuite([self, self])),
            patch.object(contracts, "_build_chunks", return_value=chunks),
            patch.object(contracts, "_preverify_runtime", return_value=""),
            patch.object(contracts, "_run_chunk", sample),
            patch.object(contracts.concurrent.futures, "ProcessPoolExecutor", ThreadPoolExecutor),
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit) as stop,
        ):
            contracts.main(["install", "--progress", "-j", "2"])
        self.assertEqual(stop.exception.code, 1)
        self.assertIn("OK test_wizard.Installation.sample batch=1", out.getvalue())
        self.assertIn("FAILED test_node_refresh.NodeRefresh.sample batch=1", out.getvalue())
        self.assertIn("Ran 2 tests", out.getvalue())
        self.assertIn("sample failure", err.getvalue())
        self.assertNotIn("Expected", err.getvalue())

    def test_uninstall_mode_names_itself_and_points_to_worktree_cleanup(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            wizard.main(["--help"])
        self.assertEqual(stop.exception.code, 0)
        help_text = " ".join(out.getvalue().split())
        self.assertIn("cleanup UNINSTALLS the managed workflow", help_text)
        self.assertIn("cleanup_worktrees.py", help_text)
        self.assertTrue((SCRIPTS / "cleanup_worktrees.py").is_file())


if __name__ == "__main__":
    unittest.main()
