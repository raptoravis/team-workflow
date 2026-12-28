"""A successful model execution must not hide a renewed QA fixture failure."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi_cases as cases


class ClosureEvidence(unittest.TestCase):
    def test_completed_run_with_wait_or_human_label_is_reblocked_until_original_issue_closes(self):
        now = datetime(2026, 12, 28, 4, tzinfo=timezone.utc)
        state = dict(workspace="ws", project="p")
        item = dict(id="i", workspace_id="ws", project_id="p", status="in_progress", labels=[], metadata={})
        run = dict(id="new", status="completed", created_at="2026-12-28T03:30:00Z")
        def api(*args):
            return item if args[:2] == ("issue", "get") else [run]
        with tempfile.TemporaryDirectory() as directory:
            for result, labels in [("wait_fixture", []), ("wait_guard", []), ("human", []),
                                   ("done", [{"name": "mtw:need-human"}])]:
                with self.subTest(result=result, labels=labels):
                    item.update(labels=labels, metadata={"mtw_ticket": "ticket", "mtw_result": "ticket:" + result})
                    case = dict(issue="i", status="diagnosed", finished="2026-12-28T03:15:00Z",
                                packet=dict(runs=[]))
                    data = dict(cases={"case": case})
                    cases.followup(Path(directory), state, api, data, now)
                    self.assertEqual(case["outcome"]["status"], "reblocked")
                    self.assertEqual(case["outcome"]["succeeded"], 0)
                    self.assertFalse(case["outcome"]["attributed"])
            item.update(labels=[], metadata={"mtw_ticket": "new-ticket", "mtw_result": "old-ticket:wait_fixture"})
            cases.followup(Path(directory), state, api, data, now)
            self.assertEqual(case["outcome"]["status"], "advanced")
            item.update(status="done", labels=[], metadata={"mtw_result": "ticket:done"})
            cases.followup(Path(directory), state, api, data, now)
            self.assertEqual(case["outcome"]["status"], "closed")
            self.assertEqual(case["outcome"]["issue_status"], "done")


if __name__ == "__main__":
    unittest.main()
