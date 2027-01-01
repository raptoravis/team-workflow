"""Registration and proof requirements for the no-card quest supplemental check."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import qa_samples
import isolated_qa as runner


class QuestGates(unittest.TestCase):
    def test_requires_exact_managed_local_deployment(self):
        case = runner.QUEST_GATES
        sha = "a" * 40
        repo = Path(".")
        with patch.object(runner, "versions", return_value=dict(deployed_sha=sha, mode="local")) as versions:
            with self.assertRaisesRegex(ValueError, "requires the tested deployment SHA"):
                runner.execute(repo, [case])
            versions.assert_not_called()
            with self.assertRaisesRegex(ValueError, "version changed"):
                runner.execute(repo, [case], expected_sha="b" * 40)
            versions.return_value["mode"] = "remote"
            with self.assertRaisesRegex(ValueError, "managed local deployment"):
                runner.execute(repo, [case], expected_sha=sha)
        with self.assertRaisesRegex(ValueError, "invalid selection"):
            runner.execute(repo, [case, "chapter-travel"], expected_sha=sha)

    @qa_samples.with_samples
    def test_proof_requires_both_unskipped_node_cases(self):
        case = runner.QUEST_GATES
        current, wrong = runner.FIXED_CASES[case]
        for rows, valid in (
            ([(current, ""), (wrong, "")], True),
            ([(current, "")], False),
            ([(current, ""), (current, "")], False),
            ([(current, ""), (wrong, "<skipped/>")], False),
        ):
            with self.subTest(rows=rows), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "src/backend"
                (backend / "tests").mkdir(parents=True)
                report = backend.parent / (case + ".xml")
                report.write_text("<testsuite>" + "".join(
                    f'<testcase name="{name}">{body}</testcase>' for name, body in rows
                ) + "</testsuite>", encoding="utf8")
                with patch.object(runner, "run", return_value=SimpleNamespace(returncode=0)) as run:
                    if valid:
                        proof = runner.run_backend(case, backend, "python", {})
                        self.assertEqual(proof["cases"], [current, wrong])
                        self.assertEqual(proof["network"], "denied")
                    else:
                        with self.assertRaises(ValueError):
                            runner.run_backend(case, backend, "python", {})
                    self.assertIn(runner.HERE / "isolated_guard.py", run.call_args.args[0])
                fixture = backend / "tests/test_mtw_synthetic_quest_gates.py"
                original = fixture.read_text(encoding="utf8")
                compile(original, str(fixture), "exec")
                with self.assertRaises(FileExistsError):
                    runner.run_backend(case, backend, "python", {})
                self.assertEqual(fixture.read_text(encoding="utf8"), original)
