"""Regression coverage for late verification evidence like DOKI-746."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from worker_context import recent_threads  # noqa: E402


class VerificationThreadEvidenceTests(unittest.TestCase):
    def discussion(self, *, author="member", suffix="", unavailable=False):
        intro = "Late compatibility evidence. " + "Context for the independent verifier. " * 5
        root = dict(id="evidence", author_type=author, created_at="2", reply_count=1)
        complete = dict(root, content=intro + "\nExpected: authorized update writes exactly once."
                        + "\ntoken=synthetic-test-marker" + suffix)
        summary = dict(root, content=intro[:200] + "…", content_truncated=True)
        reply = dict(id="follow-up", parent_id="evidence", author_type="member",
                     content="Recheck in stage two.")
        calls = []

        def read(*args):
            calls.append(args[4:])
            if "--roots-only" in args:
                return [dict(id="delivery", created_at="1"), summary,
                        dict(id="ci", created_at="3"), dict(id="status", created_at="4")]
            if unavailable:
                raise RuntimeError("Thread unavailable")
            return [summary if "--summary" in args else complete, reply]

        packet = recent_threads(read, "issue")
        thread = next(row for row in packet["threads"] if row["id"] == "evidence")
        return calls, thread

    def test_late_human_evidence_is_read_with_the_reply_in_two_calls(self):
        calls, thread = self.discussion()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1], ("--thread", "evidence", "--tail", "2"))
        self.assertIn("Expected: authorized update writes exactly once.", thread["preview"])
        self.assertNotIn("synthetic-test-marker", thread["preview"])
        self.assertNotIn("truncated", thread)
        self.assertEqual(thread["reply_count"], 1)
        self.assertEqual(thread["replies"][0]["id"], "follow-up")

    def test_large_human_evidence_keeps_a_truncation_indicator(self):
        _, thread = self.discussion(suffix="\n" + "x" * 1500)
        self.assertTrue(thread["truncated"])
        self.assertLessEqual(len(thread["preview"]), 1200)
        self.assertNotIn("synthetic-test-marker", thread["preview"])

    def test_agent_discussion_still_uses_summary_and_two_calls(self):
        calls, thread = self.discussion(author="agent")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1], ("--thread", "evidence", "--tail", "2", "--summary"))
        self.assertTrue(thread["truncated"])

    def test_unavailable_expansion_keeps_summary_and_marks_missing_replies(self):
        calls, thread = self.discussion(unavailable=True)
        self.assertEqual(len(calls), 2)
        self.assertTrue(thread["truncated"])
        self.assertTrue(thread["replies_unavailable"])
        self.assertIn("Late compatibility evidence.", thread["preview"])
