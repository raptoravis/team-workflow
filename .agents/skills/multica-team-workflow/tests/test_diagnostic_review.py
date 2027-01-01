"""An owner must explicitly review every unchanged diagnostic wakeup."""
import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: F401,E402
import diagnostic_review as review  # noqa: E402


class DiagnosticReview(unittest.TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        ts = lambda minutes: (now + timedelta(minutes=minutes)).isoformat()
        self.item = {"id": "issue", "workspace_id": "ws"}
        self.claim = {"ticket": "ticket", "role": "qa", "agent": "worker", "run_id": "origin"}
        self.origin = dict(id="origin", workspace_id="ws", issue_id="issue", agent_id="worker",
                           runtime_id="runtime", status="completed", created_at=ts(-8), completed_at=ts(-7))
        self.run = dict(id="diag", workspace_id="ws", issue_id="issue", agent_id="worker",
                        runtime_id="runtime", status="completed", created_at=ts(-5), completed_at=ts(-4),
                        wakeup_id="wake", attribution={"source": "trigger_owner", "precise": True,
                            "initiator": {"id": "owner"}, "originator": {"id": "owner"},
                            "evidence": {"kind": "issue_wakeup", "ref_id": "wake"}})
        self.wakeup = dict(id="wake", workspace_id="ws", issue_id="issue", agent_id="worker", created_by="owner",
                           kind="at", mode="once", revision=1, enabled=False, fire_count=1,
                           last_task_id="diag", last_task_status="completed", source_task_id=None,
                           instruction="Scoped diagnostic", created_at=ts(-6), updated_at=ts(-4))
        self.messages = [dict(task_id="diag", issue_id="issue", seq=1, type="tool_use",
                              tool="exec_command", input={"command": "diagnose"}),
                         dict(task_id="diag", issue_id="issue", seq=2, type="tool_result",
                              output='{"binding":"unavailable"}')]
        self.comment = dict(issue_id="issue", author_type="member", author_id="owner",
                            revision=1, created_at=ts(-2), content="")
        self.trigger = dict(id="trigger", issue_id="issue", author_type="member", author_id="owner",
                            revision=1, created_at=ts(-6), content="Inspect the same issue")
        self.runs = [self.origin, self.run]

    def api(self, *args):
        if args == ("issue", "wakeup", "get", "issue", "wake"):
            return copy.deepcopy(self.wakeup)
        if args == ("issue", "run-messages", "diag"):
            return copy.deepcopy(self.messages)
        if args == ("issue", "comment", "list", "issue", "--thread", "trigger", "--tail", "0"):
            return [copy.deepcopy(self.trigger)]
        raise AssertionError(args)

    def attest(self):
        _, snapshots = review.snapshot(self.api, self.item, self.claim, self.runs, "owner")
        line = "MTW_QA_DIAGNOSTIC_REVIEW " + review._digest(self.claim["ticket"]) + " origin"
        self.comment["content"] = "Audited execution and its result.\n" + line + "\n" + "\n".join(
            f"MTW_QA_DIAGNOSTIC_RUN {r['run']} {r['wakeup']} {r['digest']}" for r in snapshots)

    def check(self):
        return review.reviewed(self.api, self.item, self.claim, self.runs, "owner", self.comment)

    def test_owner_review_preserves_exact_complete_tool_run(self):
        self.attest()
        origin, rows = self.check()
        self.assertEqual(origin["id"], "origin")
        self.assertEqual([r["run"] for r in rows], ["diag"])

    def test_older_terminal_runs_are_not_reclassified_as_diagnostics(self):
        previous = dict(self.origin, id="earlier", status="failed",
                        created_at=(datetime.fromisoformat(self.origin["created_at"]) - timedelta(minutes=1)).isoformat())
        self.runs.insert(0, previous)
        self.attest()
        self.assertEqual(self.check()[1][0]["run"], "diag")

    def test_owner_can_review_a_diagnostic_agent_on_the_original_runtime(self):
        self.run["agent_id"] = self.wakeup["agent_id"] = "local-diagnostic-agent"
        self.attest()
        self.assertEqual(self.check()[1][0]["run"], "diag")

    def test_owner_comment_trigger_requires_the_unchanged_authorized_root(self):
        self.run.update(wakeup_id=None, trigger_comment_id="trigger")
        self.run["attribution"].update(source="direct_human", evidence={"kind": "comment", "ref_id": "trigger"})
        self.attest()
        self.assertEqual(self.check()[1][0]["wakeup"], "trigger")
        self.trigger["content"] = "Changed after the review"
        with self.assertRaises(ValueError):
            self.check()
        self.trigger["content"] = "Inspect the same issue"
        self.trigger["author_id"] = "other"
        with self.assertRaises(ValueError):
            self.check()

    def test_owner_review_rejects_changed_trace_or_wakeup(self):
        for target, change in (
            ("messages", {"output": "changed"}), ("messages", {"output_truncated": True}),
            ("wakeup", {"instruction": "changed"}), ("wakeup", {"revision": 2}),
            ("wakeup", {"created_by": "other"}), ("wakeup", {"fire_count": 2}),
            ("wakeup", {"enabled": True}), ("wakeup", {"last_task_id": "other"}),
        ):
            with self.subTest(target=target, change=change):
                self.setUp()
                self.attest()
                (self.messages[-1] if target == "messages" else self.wakeup).update(change)
                with self.assertRaises(ValueError):
                    self.check()

    def test_rejects_unsigned_edited_stale_or_incomplete_acknowledgement(self):
        for change in ({"author_id": "other"}, {"author_type": "agent"}, {"revision": 2},
                       {"source_task_id": "diag"}, {"parent_id": "thread"},
                       {"created_at": self.origin["created_at"]}):
            with self.subTest(change=change):
                self.setUp()
                self.attest()
                self.comment.update(change)
                with self.assertRaises(ValueError):
                    self.check()
        self.attest()
        self.comment["content"] = self.comment["content"].replace("MTW_QA_DIAGNOSTIC_RUN", "MISSING")
        with self.assertRaises(ValueError):
            self.check()

    def test_latest_human_root_must_be_the_reviewing_owner(self):
        self.attest()
        def api(*args):
            if args == ("issue", "comment", "list", "issue", "--full"):
                return [copy.deepcopy(self.comment)]
            return self.api(*args)
        self.comment["id"] = "review"
        self.assertEqual(review.latest_owner_review(api, self.item, self.claim, self.runs, "owner")[2]["id"],
                         "review")
        newer = dict(self.comment, id="new", author_id="another", content="Stop",
                     created_at=(datetime.fromisoformat(self.comment["created_at"]) + timedelta(seconds=1)).isoformat())
        def changed(*args):
            if args == ("issue", "comment", "list", "issue", "--full"):
                return [copy.deepcopy(self.comment), newer]
            return self.api(*args)
        with self.assertRaises(ValueError):
            review.latest_owner_review(changed, self.item, self.claim, self.runs, "owner")
        newer.update(author_id="owner", parent_id="thread")
        with self.assertRaises(ValueError):
            review.latest_owner_review(changed, self.item, self.claim, self.runs, "owner")

    def test_rejects_new_active_foreign_or_partial_followup(self):
        for change in ({"status": "running"}, {"agent_id": "other"}, {"runtime_id": "other"},
                       {"workspace_id": "other"}, {"issue_id": "other"}, {"wakeup_id": "other"}):
            with self.subTest(change=change):
                self.setUp()
                self.attest()
                self.run.update(change)
                with self.assertRaises(ValueError):
                    self.check()
        self.setUp()
        self.attest()
        self.messages[-1]["seq"] = 1
        with self.assertRaises(ValueError):
            self.check()
        self.setUp()
        self.attest()
        self.runs.append(dict(self.run, id="unknown"))
        with self.assertRaises(ValueError):
            self.check()


if __name__ == "__main__":
    unittest.main()
