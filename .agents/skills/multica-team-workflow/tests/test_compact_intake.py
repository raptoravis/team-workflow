"""Full title coverage, short confirmations, and resubmission without copying draft text."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import intake_handoff as intake
import native_contract as contract
import test_unified_intake as fixtures


class CompactIntake(unittest.TestCase):
    def setUp(self):
        fx = fixtures.UnifiedIntakeHandoffTest()
        fx.setUp()
        self.cli = fx.cli
        self.ticket = "200.a.issue.issue-1"
        self.params = dict(project=self.cli.project, scope=self.cli.scope, issue_id="carrier",
                           agent=self.cli.caller_id, ticket=self.ticket)
        self.first = dict(id="a", kind="explore", title="route one", priority="P1",
                          body="MTW_QA_SESSION scope nonce\nMTW_QA_PATH {}\n\n测试路径")
        self.second = dict(id="b", kind="catalog", title="second", priority="P0",
                           body="第二份原文\nemoji 🌊")
        self.source = self.cli.add_issue(
            "carrier", title="drafts", status="in_review", assignee=self.cli.caller_id,
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE])
        self.cli.runs["carrier"].append(dict(id="run", agent_id=self.cli.caller_id, status="running"))
        self.stage(self.first, self.second)
        self.cli.add_issue("old", title="older", status="done")
        self.cli.add_issue("active", title="another topic")

    def stage(self, *drafts):
        raw = json.dumps(dict(version=1, source="explorebot", items=drafts))
        claim = dict(ticket=self.ticket, agent=self.cli.caller_id, role="issue", stage=contract.INTAKE_STAGE,
                     state="assigned", input=raw, run_id="run", control_issue="ctrl-1")
        self.source["metadata"].update(mtw_native_scope=self.cli.scope, mtw_ticket=self.ticket,
                                       mtw_native_claim=json.dumps(claim), mtw_intake_requests=raw,
                                       mtw_intake_origin="explorebot")

    def inspect(self):
        return intake.inspect_handoff(self.cli, **self.params, with_inventory=True)

    def submit(self, view, i=0, snapshot=None):
        item = view["items"][i]
        return intake.submit_staged(self.cli, **self.params, draft_id=item["id"], draft_ref=item["draft_ref"],
                                    snapshot=snapshot or view["inventory"]["snapshot"])

    def test_intact_staged_body_and_priority_then_second_draft_without_reprinting_titles(self):
        view = self.inspect()
        index = view["inventory"]
        self.assertEqual(index["count"], 2)
        self.assertTrue(index["open_only"])
        self.assertNotIn("closed", index)
        self.assertNotIn("older", str(index))
        self.assertNotIn("mtw_native_claim", str(index))
        created = self.submit(view)
        self.assertEqual(created["status"], "created")
        self.assertEqual(created["priority"], "medium")
        self.assertNotIn(self.first["body"], str(created))
        row = self.cli.issues[created["id"]]
        self.assertTrue(row["description"].startswith(self.first["body"] + "\n\nMTW_ISSUE "))
        self.assertEqual(row["metadata"]["mtw_native_scope"], self.cli.scope)
        self.assertIn(contract.ISSUE_BUG_SOURCE_LABEL, contract.issue_labels(row))
        self.assertEqual(self.submit(view)["status"], "review_required")
        self.assertEqual(self.submit(view, snapshot=created["next_snapshot"])["status"], "check_matches")
        next_item = self.submit(view, 1, snapshot=created["next_snapshot"])
        self.assertEqual(next_item["priority"], "high")
        self.assertTrue(self.cli.issues[next_item["id"]]["description"].startswith(self.second["body"]))
        self.assertEqual(self.cli._seq, 2)
        updated = intake.inventory(self.cli, self.cli.project, open_only=True, known=next_item["next_snapshot"])
        self.assertTrue(updated["unchanged"])
        self.assertNotIn("open", updated)

    def test_changed_inventory_returns_for_review_without_writing(self):
        view = self.inspect()
        for changes in ({"title": "edited"}, {"status": "done"}):
            with patch.dict(self.cli.issues["active"], changes):
                self.assertEqual(self.submit(view)["status"], "review_required")
        with patch.dict(self.cli.issues["old"], status="in_review"):
            self.assertEqual(self.submit(view)["status"], "review_required")
        self.cli.add_issue("concurrent", title="same project")
        self.assertEqual(self.submit(view)["status"], "review_required")
        self.assertEqual(self.cli._seq, 0)

    def test_bug_review_includes_closed_and_does_not_treat_matching_title_as_a_verdict(self):
        self.stage(dict(self.first, kind="bug", title="older"))
        self.cli.issues["old"]["title"] = "mtw:[bug] older"
        view = self.inspect()
        self.assertFalse(view["inventory"]["open_only"])
        self.assertIn("mtw:[bug] older", str(view["inventory"]["closed"]))
        self.assertEqual(self.submit(view), dict(status="check_matches", identifiers=[self.cli.issues["old"]["identifier"]]))
        self.assertEqual(self.cli._seq, 0)

    def test_unknown_claim_replaced_run_receipt_or_edited_body_stops_before_mutation(self):
        view = self.inspect()
        meta = self.source["metadata"]
        for changes in [dict(mtw_consumed=self.ticket), dict(mtw_intake_receipt=json.dumps(dict(ticket=self.ticket))),
                        dict(mtw_intake_requests="[]"), dict(mtw_ticket="reassigned")]:
            with patch.dict(meta, changes), self.assertRaises(ValueError):
                self.submit(view)
        with patch.dict(self.cli.runs["carrier"][0], id="replaced"), self.assertRaises(ValueError):
            self.submit(view)
        self.stage(dict(self.first, body="replacement"), self.second)
        with self.assertRaisesRegex(ValueError, "Draft or Run changed"):
            self.submit(view)
        self.assertEqual(self.cli._seq, 0)

    def test_comment_draft_rechecks_the_one_exact_root_and_never_copies_a_secret(self):
        self.stage(dict(id="a", kind="bug", title="on login", comment_id="root"))
        root = dict(id="root", issue_id="carrier", content="MTW_INTAKE_DRAFT a bug on login\n\nreproduction")
        self.cli.comments["carrier"].append(root)
        view = self.inspect()
        root["content"] += "\nnew detail"
        with self.assertRaisesRegex(ValueError, "Draft or Run changed"):
            self.submit(view)
        root["content"] += "\nAuthorization: Bearer hidden-value"
        fresh = self.inspect()
        self.assertTrue(fresh["items"][0]["needs_redaction"])
        self.assertNotIn("draft_ref", fresh["items"][0])
        self.assertNotIn("hidden-value", str(fresh))
        self.assertEqual(self.cli._seq, 0)

    def test_cli_inspection_and_submission_use_current_ticket_not_source_draft_ticket(self):
        def run(*argv):
            out = io.StringIO()
            args = ["--workspace-id", self.cli.workspace, "--project", self.cli.project, "--scope", self.cli.scope]
            with patch.object(intake.multica_api, "cli", self.cli), redirect_stdout(out):
                self.assertEqual(intake.main([*args, *argv]), 0)
            return json.loads(out.getvalue())
        args = ["--issue", "carrier", "--agent", self.cli.caller_id]
        view = run("inspect", *args, "--with-inventory")
        self.assertEqual(view["ticket"], self.ticket)
        created = run("submit-staged", *args, "--ticket", view["ticket"], "--draft-id", "a",
                      "--draft-ref", view["items"][0]["draft_ref"], "--snapshot", view["inventory"]["snapshot"])
        self.assertEqual(created["status"], "created")
        self.assertTrue(run("inventory", "--open-only", "--known", created["next_snapshot"])["unchanged"])

    def test_inventory_paginates_redacts_and_fails_closed_on_drift_or_missing_page(self):
        calls = []
        rows = [dict(id=f"id-{i}", project_id="p", identifier=f"ABC-{i}", title=f"Title {i}", status="todo")
                for i in range(205)]
        rows[100]["title"] += " password=hidden"
        rows[200].update(status="custom", status_category="closed")
        def cli(*args):
            offset = int(args[args.index("--offset")+1])
            calls.append(offset)
            return dict(issues=rows[offset:offset+100], total=205, offset=offset, has_more=offset+100 < len(rows))
        result = intake.inventory(cli, "p")
        self.assertEqual(calls, [0, 100, 200])
        self.assertEqual(result["count"], 205)
        self.assertNotIn("hidden", str(result))
        self.assertNotIn("id-204", str(result))
        self.assertIn(["ABC-204", "Title 204"], result["open"])
        self.assertEqual(result["closed"], [["ABC-200", "Title 200"]])
        rows.pop()
        with self.assertRaisesRegex(RuntimeError, "Incomplete"):
            intake.inventory(cli, "p")
        rows.append(dict(rows[0]))
        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            intake.inventory(cli, "p")
