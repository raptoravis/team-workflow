import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_lab as lab


class HistoricalLabs(unittest.TestCase):
    def test_conditions_have_the_same_code_and_distinct_docs(self):
        # Exercise archive export and file selection without creating any commits.
        def fake_git(repo, *args):
            if args[0] == "ls-files":
                return "\n".join(p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_file())
            return ""

        with tempfile.TemporaryDirectory() as tmp, patch.object(lab, "git", side_effect=fake_git):
            root = Path(tmp)
            key = root / "key.json"
            plan = [("t1", condition) for condition in "ABC"]
            labs = lab.main(root, key, plan)
            self.assertEqual(json.loads(key.read_text(encoding="utf8"))["source_revision"], lab.SOURCE_REVISION)
            self.assertEqual(len(labs), 3)
            for record in labs.values():
                repo = Path(record["path"])
                for package in ("orca", "multica"):
                    skill = repo / lab.SKILLS / f"{package}-team-workflow"
                    self.assertTrue((skill / "scripts/wizard.py").is_file())
                expected = {rel for group in lab.CONDITIONS[record["condition"]] for rel in lab.TEXT[group]}
                self.assertEqual(set(record["text_files"]), expected)

    def test_missing_history_reports_the_required_revision(self):
        with patch.object(lab.subprocess, "run") as run:
            run.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, lab.SOURCE_REVISION):
                with lab.historical_source():
                    self.fail("missing archive must not fall back to mixed local sources")
