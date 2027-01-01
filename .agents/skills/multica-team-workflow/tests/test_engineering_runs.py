"""An original engineering handoff survives only fully observed text-only replies."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import engineering_runs as runs


class QuestionRuns(unittest.TestCase):
    def setUp(self):
        self.item = dict(id="i", workspace_id="ws")
        self.claim = dict(run_id="engineering", agent="verify")
        self.origin = dict(id="engineering", agent_id="verify", issue_id="i", workspace_id="ws", status="completed",
                           created_at="2026-12-31T10:00:00Z", completed_at="2026-12-31T10:10:00Z")
        self.question = dict(id="question", agent_id="verify", issue_id="i", workspace_id="ws", status="completed",
                             trigger_comment_id="c", created_at="2026-12-31T10:11:00Z", completed_at="2026-12-31T10:12:00Z")
        self.messages = [dict(task_id="question", issue_id="i", seq=1, type="assistant", content="仍等待环境维护人恢复。")]

    def api(self, *args):
        self.assertEqual(args, ("issue", "run-messages", "question"))
        return copy.deepcopy(self.messages)

    def select(self):
        return runs.handoff_run(self.api, self.item, self.claim, [self.origin, self.question], allow_questions=True)

    def test_text_only_comment_run_preserves_the_original_engineering_run(self):
        origin, questions = self.select()
        self.assertEqual(origin["id"], "engineering")
        self.assertEqual(questions, ["question"])

    def test_tool_activity_unknown_or_partial_records_do_not_unlock(self):
        for change in (dict(type="tool_use"), dict(type="tool_result"), dict(type="unknown"), dict(truncated=True),
                       dict(tool_calls=[dict(name="write")]), dict(content=[dict(type="tool_use")]),
                       dict(task_id="other"), dict(seq=True)):
            original = self.messages
            self.messages = [dict(original[0], **change)]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select()
            self.messages = original
        for page in ([], dict(messages=self.messages, has_more=True), dict(messages=self.messages, truncated=True)):
            original, self.messages = self.messages, page
            with self.assertRaises(ValueError):
                self.select()
            self.messages = original

    def test_running_foreign_or_overlapping_question_runs_remain_blocked(self):
        for change in (dict(status="running"), dict(status="failed"), dict(workspace_id="other"), dict(issue_id="other"),
                       dict(trigger_comment_id=None), dict(created_at="2026-12-31T10:09:00Z")):
            original = self.question
            self.question = dict(original, **change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select()
            self.question = original

    def test_unrelated_handoffs_do_not_gain_the_question_exception(self):
        with self.assertRaises(ValueError):
            runs.handoff_run(self.api, self.item, self.claim, [self.origin, self.question])
        self.assertEqual(runs.handoff_run(self.api, self.item, self.claim, [self.origin]), (self.origin, []))


if __name__ == "__main__":
    unittest.main()
