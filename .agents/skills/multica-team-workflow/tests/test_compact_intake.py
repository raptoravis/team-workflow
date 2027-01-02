"""Full title coverage, short confirmations, and resubmission without copying draft text."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import threading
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

    def test_single_inventory_pass_still_checks_unique_control_and_late_owner_or_hold(self):
        view = self.inspect()
        ctrl = self.cli.issues["ctrl-1"]["metadata"]
        with patch.dict(self.cli.issues["old"]["metadata"], **ctrl), self.assertRaisesRegex(ValueError, "unique CONTROL"):
            self.submit(view)
        for change in ("owner", "hold", "origin", "none"):
            calls = []
            def attempt(*args, change=change, calls=calls, **kwargs):
                calls.append(args)
                result = self.cli(*args, **kwargs)
                if args[:4] == ("issue", "metadata", "set", "ctrl-1"):
                    if change == "owner":
                        self.source["assignee_id"] = "other"
                    elif change == "hold":
                        ctrl["mtw_native_operator_hold"] = "manual"
                    elif change == "origin":
                        self.source["metadata"]["mtw_intake_origin"] = "changed"
                return result
            params = dict(self.params, draft_id="a", draft_ref=view["items"][0]["draft_ref"],
                          snapshot=view["inventory"]["snapshot"])
            with self.subTest(change=change), patch.dict(self.source), patch.dict(self.source["metadata"]), patch.dict(ctrl):
                if change == "none":
                    self.assertEqual(intake.submit_staged(attempt, **params)["status"], "created")
                else:
                    with self.assertRaises(ValueError):
                        intake.submit_staged(attempt, **params)
                    self.assertFalse(any(c[:2] == ("issue", "create") for c in calls))
                self.assertFalse(any(k.startswith(intake.queue_drain.RESERVATION_PREFIX) for k in ctrl))
                self.assertEqual(sum(c[:2] == ("issue", "list") for c in calls), 1)

    def test_empty_create_acknowledgement_recovers_only_the_exact_original_with_right_owner(self):
        view = self.inspect()
        def empty(*args, **kwargs):
            result = self.cli(*args, **kwargs)
            if args[:2] == ("issue", "create"):
                return None
            return result
        created = intake.submit_staged(empty, **self.params, draft_id="a",
            draft_ref=view["items"][0]["draft_ref"], snapshot=view["inventory"]["snapshot"])
        self.assertEqual(created["status"], "created")
        self.assertEqual(self.cli._seq, 1)
        def replaced(*args, **kwargs):
            result = self.cli(*args, **kwargs)
            if args[:2] == ("issue", "create"):
                self.cli.issues[result["id"]]["creator_id"] = "unrelated"
                return {}
            return result
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            intake.submit_staged(replaced, **self.params, draft_id="b", draft_ref=view["items"][1]["draft_ref"],
                                 snapshot=created["next_snapshot"])
        self.assertEqual(self.cli.issues["created-2"]["metadata"], {})
        self.assertEqual(self.cli.issues["created-2"]["labels"], [])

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
        for n in range(30):
            self.cli.add_issue("old-" + str(n), title=f"mtw:[testcase] scope {n}")
        view = run("inspect", *args, "--with-inventory", "--group-titles")
        self.assertIn("groups", view["inventory"])
        self.assertEqual(view["ticket"], self.ticket)
        again = run("inspect", *args, "--with-inventory", "--group-titles", "--known", view["inventory"]["snapshot"])
        self.assertTrue(again["inventory"]["unchanged"])
        self.assertNotIn("groups", again["inventory"])
        self.assertEqual(again["items"], view["items"])
        with patch.dict(self.cli.issues["active"], title="new title"):
            changed = run("inspect", *args, "--with-inventory", "--group-titles", "--known", view["inventory"]["snapshot"])
            self.assertIn("new title", str(changed["inventory"]))
            self.assertNotEqual(changed["inventory"]["snapshot"], view["inventory"]["snapshot"])
        created = run("submit-staged", *args, "--group-titles", "--ticket", view["ticket"], "--draft-id", "a",
                      "--draft-ref", view["items"][0]["draft_ref"], "--snapshot", view["inventory"]["snapshot"])
        self.assertEqual(created["status"], "created")
        self.assertTrue(run("inventory", "--open-only", "--known", created["next_snapshot"])["unchanged"])

    def test_single_comment_and_inventory_read_overlap_only_after_ownership(self):
        self.stage(dict(id="a", kind="bug", title="on login", comment_id="root"))
        self.cli.comments["carrier"].append(dict(
            id="root", issue_id="carrier", content="MTW_INTAKE_DRAFT a bug on login\n\nreproduction"))
        seen = []
        barrier = threading.Barrier(2, timeout=2)

        def read(*args, **kwargs):
            if args[:3] == ("issue", "comment", "list") or args[:2] == ("issue", "list"):
                seen.append(args)
                barrier.wait()
            return self.cli(*args, **kwargs)

        with patch.object(intake.multica_api, "is_real_cli", return_value=True):
            with patch.dict(self.source, assignee_id="other"), self.assertRaises(ValueError):
                intake.inspect_handoff(read, **self.params, with_inventory=True)
            self.assertEqual(seen, [])
            result = intake.inspect_handoff(read, **self.params, with_inventory=True)
        self.assertEqual(len(seen), 2)
        self.assertIn(("issue", "comment", "list", "carrier", "--thread", "root", "--tail", "0"), seen)
        self.assertEqual(result["items"][0]["body"], "reproduction")
        self.assertIn("older", str(result["inventory"]))
        self.assertEqual(self.cli._seq, 0)

    def test_long_shared_title_text_is_paid_once_per_group(self):
        prefix = "mtw:[bug] 设置页切换语言后仍显示旧文案 / "
        rows = {str(n): (f"MTW-{n:04d}", f"{prefix}{n}", n % 3 == 0) for n in range(75)}
        view = intake._inventory_view(rows, "project", False)
        compact = intake.group_titles(view)
        self.assertEqual(json.dumps(compact, ensure_ascii=False).count("设置页切换语言"), 2)
        for state in ("closed", "open"):
            self.assertCountEqual([[g["id_prefix"] + number, g["title_prefix"] + title]
                                   for g in compact["groups"] if g["state"] == state
                                   for number, title in g["rows"]], view[state])

    def test_grouped_titles_preserve_exact_redacted_review_and_open_closed_membership(self):
        entries = {str(n): (f"MTW-{n:04d}", f"mtw:[bug] 导出 {n}", n % 3 == 0) for n in range(75)}
        entries.update(extra=("OTHER-1", "mtw:[feature] export\npassword=secret", False),
                       unusual=("uuid", "[x] hello", True))
        view = intake._inventory_view(entries, "project", False)
        compact = intake.group_titles(view)
        self.assertEqual(compact["snapshot"], view["snapshot"])
        self.assertNotIn("secret", str(compact))
        self.assertLess(len(json.dumps(compact)), len(json.dumps(view)))
        for state in ("open", "closed"):
            restored = [[g["id_prefix"] + n, g["title_prefix"] + t] for g in compact["groups"]
                        if g["state"] == state for n, t in g["rows"]]
            self.assertCountEqual(restored, view[state])
        same = intake._inventory_view(entries, "project", False, known=compact["snapshot"])
        self.assertEqual(intake.group_titles(same), same)
        self.assertTrue(same["unchanged"])

    def test_interrupted_receipt_only_finishes_missing_result_without_inventory_or_reposting(self):
        view = self.inspect()
        a = self.submit(view)
        b = self.submit(view, 1, a["next_snapshot"])
        results = [dict(draft_id=key, status="created", issue_id=created["id"])
                   for key, created in (("a", a), ("b", b))]
        def interrupted(*args, **kw):
            if args[:3] == ("issue", "metadata", "set") and "mtw_result" in args:
                raise RuntimeError("interrupted")
            return self.cli(*args, **kw)
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            intake.finalize_handoff(interrupted, **self.params, results=results, wake=False)
        meta = self.source["metadata"]
        self.assertNotIn("mtw_result", meta)
        self.assertEqual(len(self.cli.comments["carrier"]), 1)
        with patch.object(intake, "inventory", side_effect=AssertionError("already reviewed")):
            hint = self.inspect()
        self.assertNotIn("items", hint)
        self.assertNotIn("inventory", hint)
        ref = hint["resume_ref"]
        receipt = json.loads(meta["mtw_intake_receipt"])
        for change in ([results[0]], [dict(results[0], issue_id="edited"), results[1]]):
            with patch.dict(meta, mtw_intake_receipt=json.dumps(dict(receipt, results=change))):
                with self.assertRaises(ValueError):
                    intake.finalize_handoff(self.cli, **self.params, resume_ref=ref, wake=False)
                self.assertNotIn("mtw_result", meta)
        out = io.StringIO()
        with patch.object(intake.multica_api, "cli", self.cli), patch.object(intake, "_best_effort_wake", return_value="requested"), redirect_stdout(out):
            intake.main(["--workspace", self.cli.workspace, "--project", self.cli.project, "--scope", self.cli.scope,
                         "finalize", "--agent", self.cli.caller_id, "--ticket", self.ticket,
                         "--issue", "carrier", "--resume-ref", ref])
        self.assertEqual(json.loads(out.getvalue())["resumed_count"], 2)
        self.assertEqual(meta["mtw_result"], self.ticket + ":done")
        self.assertEqual(len(self.cli.comments["carrier"]), 1)
        self.assertEqual(len([k for k in self.cli.issues if k.startswith("created-")]), 2)

    def test_wake_receipt_preserves_structured_deferral_and_never_defaults_to_success(self):
        deferred = dict(status="awaiting_schedule", reason="invoke_not_granted", handoff="recorded",
                        recheck_requested=True, scheduled=True, trigger="not_sent")
        for wake in ("requested", deferred):
            with self.subTest(wake=wake), patch.object(intake.dispatch_runtime, "worker_done", return_value={"wake": wake}):
                self.assertEqual(intake._best_effort_wake(self.cli, "carrier", self.ticket), wake)
        for missing in ({}, {"wake": None}, {"wake": ""}):
            with self.subTest(missing=missing), patch.object(intake.dispatch_runtime, "worker_done", return_value=missing):
                result = intake._best_effort_wake(self.cli, "carrier", self.ticket)
                self.assertEqual((result["status"], result["reason"]), ("unavailable", "missing_wake_receipt"))
        with patch.object(intake.dispatch_runtime, "worker_done", side_effect=RuntimeError("token=must-not-leak")):
            result = intake._best_effort_wake(self.cli, "carrier", self.ticket)
        self.assertEqual((result["status"], result["error_type"]), ("unavailable", "RuntimeError"))
        self.assertNotIn("must-not-leak", json.dumps(result))

    def test_owner_change_after_receipt_preserves_the_handoff(self):
        def change_owner(*args, **kwargs):
            result = self.cli(*args, **kwargs)
            if args[:3] == ("issue", "metadata", "set") and "mtw_intake_receipt" in args:
                self.source.update(assignee_id="human", assignee_type="member")
            return result
        with self.assertRaises(ValueError):
            intake.finalize_handoff(change_owner, **self.params, wake=False,
                                    results=[dict(draft_id=k, status="skipped") for k in ("a", "b")])
        self.assertIn("mtw_intake_receipt", self.source["metadata"])
        self.assertNotIn("mtw_result", self.source["metadata"])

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
