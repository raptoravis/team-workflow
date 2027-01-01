"""Offline contracts for paired target-branch checks and scoped regression evidence."""
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi_cases as cases
import project_rsi_regression as reg
from native_contract import scope_digest


class RegressionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = dict(repository=reg.DOKI[0], branch="dev", workspace="ws", project="p", owner="admin",
                          repo_dir=str(self.root / "app"), control_issue="control",
                          embedded={"pools": {"qa": [{"id": "qa"}]}})
        self.binding = dict(source=str(self.root / reg.SKILL), release="a"*24, engineer=dict(rule="repair"))
        self.item = dict(identifier="TASK-21", id="issue", project_id="p", workspace_id="ws",
                         status="in_progress", labels=[dict(name="mtw:need-human")],
                         metadata=dict(mtw_native_scope=scope_digest(self.state), mtw_human_action="ticket:access"))
        helper = self.root / "releases" / self.binding["release"] / reg.GUEST
        helper.parent.mkdir(parents=True)
        helper.write_text("test", encoding="utf8")
        self.agent = dict(id="qa", workspace_id="ws", instructions=helper.as_uri())
        self.tips = ("a"*40, "b"*40)
        self.result = {"vitest": dict(status="passed", tests=4), "guest_sdk": dict(status="passed", tests=1)}
        self.report = dict(issues=[dict(issue="TASK-21", cause="manual")])
        self.now = datetime.now(timezone.utc)
        self.data = dict(cases={}, scope=scope_digest(self.state))

    def api(self, *args):
        if args == ("issue", "get", "issue"):
            return self.item
        if args == ("agent", "get", "qa"):
            return self.agent
        raise AssertionError(args)

    def review(self):
        return reg.review(self.root, self.state, self.binding, self.data, [self.item], self.report, self.api,
                          self.now, lambda: None)

    def mock_repos(self):
        self.heads = self.enterContext(patch.object(reg, "tips_for", return_value=self.tips))
        self.enterContext(patch.object(reg, "history", return_value=[]))
        def linked(repo, tip, rows, key):
            if tip == self.tips[0]:
                return ["c"*40], {"scripts/qa-credentials.mjs"}
            return ["d"*40], {reg.SKILL + "/" + rel for rel in (reg.GUEST_TEST, reg.GUEST)}
        self.match = self.enterContext(patch.object(reg, "linked", side_effect=linked))
        self.enterContext(patch.object(reg, "regression_plan",
                                       return_value=dict(triggers={"scripts/qa-credentials.mjs"}, units={})))
        self.tests = self.enterContext(patch.object(reg, "verify", return_value=self.result))

    def test_exact_id_only_and_reverted_files_are_not_evidence(self):
        rows = [("a"*40, "b"*40, msg) for msg in ("TASK-210", "MYTASK-21", "TASK-21a", "fix (TASK-21)")]
        with patch.object(reg, "git", side_effect=["one\0two\0", "one\0three\0"]):
            self.assertEqual(reg.linked(self.root, "c"*40, rows, "TASK-21"), (["a"*40], {"one"}))
        with patch.object(reg, "git", side_effect=["one\0", ""]):
            self.assertEqual(reg.linked(self.root, "c"*40, rows, "TASK-21"), ([], set()))
        rows.insert(0, ("d"*40, "a"*40, 'Revert "fix (TASK-21)"'))
        self.assertEqual(reg.linked(self.root, "c"*40, rows, "TASK-21"), ([], set()))

    def test_cross_scope_or_hold_never_runs_checks(self):
        self.mock_repos()
        self.report["hold"] = "收尾"
        self.assertIsNone(self.review())
        self.report["hold"] = None
        self.item["project_id"] = "other"
        self.assertIsNone(self.review())
        self.heads.assert_not_called()

    def test_unmatched_and_uncovered_never_claim_a_pass(self):
        self.mock_repos()
        self.match.side_effect = [(["a"*40], set()), ([], set())]
        self.assertEqual(self.review()["status"], "no_match")
        self.data.pop("regressions")
        self.match.side_effect = [(["a"*40], set()), (["b"*40], set())]
        self.assertEqual(self.review()["status"], "uncovered")
        self.tests.assert_not_called()

    def test_cached_proof_revalidates_runtime_and_never_unblocks(self):
        self.mock_repos()
        first = self.review()
        self.assertEqual(first["status"], "passed")
        self.assertTrue(first["human_decision"])
        self.assertEqual(self.review(), first)
        self.tests.assert_called_once()
        self.agent["instructions"] = "stale"
        self.assertEqual(self.review()["status"], "unavailable")
        self.assertEqual(self.item["metadata"]["mtw_human_action"], "ticket:access")
        self.assertEqual(self.data["cases"], {})

    def test_historical_case_after_reassignment_is_checked_without_changing_ticket(self):
        self.mock_repos()
        self.data["cases"]["old"] = dict(issue="issue", status="diagnosed")
        self.item.update(labels=[], assignee_id="dev")
        self.report["issues"] = []
        before = json.dumps(self.item)
        self.assertEqual(self.review()["status"], "passed")
        self.assertEqual(before, json.dumps(self.item))

    def test_other_projects_use_only_configured_tip_checks(self):
        self.mock_repos()
        self.state.update(repository="github.com/org/app", ci_checks=["tests"])
        self.item["metadata"]["mtw_native_scope"] = scope_digest(self.state)
        run = dict(head_sha="a"*40, status="completed", conclusion="success", name="tests")
        with patch.object(reg, "github", return_value=dict(total_count=1, check_runs=[run])):
            self.assertEqual(self.review()["project_ci"], "passed")
            run["head_sha"] = "0"*40
            result = self.review()
            self.assertEqual(result["project_ci"], "incomplete")
            self.assertEqual(result["status"], "uncovered")
        self.tests.assert_not_called()

    def test_unapproved_test_file_cannot_execute(self):
        installed = self.root / "releases" / self.binding["release"]
        with patch.object(reg, "git", side_effect=["test", "unapproved"]), patch.object(reg.isolated_qa, "run") as run:
            with self.assertRaises(ValueError):
                reg.guest_suite(self.root, self.root, self.tips[1], installed, {}, "bad")
        run.assert_not_called()

    def test_moving_ticket_or_only_one_suite_cannot_pass(self):
        self.mock_repos()
        self.result.pop("guest_sdk")
        self.assertEqual(self.review()["status"], "partial")
        self.data.pop("regressions")
        def mutate(*args):
            self.item["status"] = "done"
            return self.result
        self.tests.side_effect = mutate
        self.assertEqual(self.review()["status"], "unavailable")

    def test_changed_tip_invalidates_results_and_failures_do_not_leak(self):
        self.mock_repos()
        self.heads.side_effect = [self.tips, ("f"*40, self.tips[1])]
        self.assertEqual(self.review()["status"], "stale")
        self.heads.side_effect = None
        self.result["vitest"]["status"] = "failed"
        self.assertEqual(self.review()["status"], "failed")
        self.tests.side_effect = RuntimeError("private output")
        result = self.review()
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("private output", json.dumps(result))

    def test_scans_previous_diagnosis_even_inside_model_cooldown(self):
        self.mock_repos()
        self.item["created_at"] = self.now.isoformat()
        self.data["cases"]["a"*32] = dict(issue="issue", at=int(self.now.timestamp()), status="diagnosed",
                                         fingerprint=cases.fingerprint(self.item), application="requires_decision")
        (self.root / cases.JOURNAL).write_text(json.dumps(self.data), encoding="utf8")
        def api(*args):
            if args[:2] == ("issue", "list") and "done,cancelled" in args:
                return dict(issues=[], has_more=False)
            return {"runs": []} if args[:2] == ("autopilot", "runs") else self.api(*args)
        with patch.object(cases, "open_issues", return_value=[self.item]), patch.object(
                cases, "check_engineer", return_value=({"status": "idle"}, {"status": "active"})):
            result = cases.reconcile(self.root, self.state, self.binding, api, self.report, self.now,
                                     scheduled=True, authorize=lambda: None)
        self.assertEqual(result["regression"]["status"], "passed")
        saved = cases.journal(self.root, self.state)
        self.assertEqual(saved["regressions"]["issue"], result["regression"])
        self.assertEqual(saved["cases"]["a"*32]["application"], "requires_decision")
        self.assertNotIn("created", result)

    def test_relapse_refreshes_a_green_check_once_per_distinct_repair(self):
        self.mock_repos()
        self.assertEqual(self.review()["status"], "passed")
        self.assertEqual(self.tests.call_count, 1)
        issue = self.item["id"]
        case = dict(issue=issue, status="applied", report=dict(action="patch"), applied_at=self.now.isoformat(),
                    outcome=dict(version=2, attributed=True, evidence="managed_run", status="reblocked"))
        self.data["cases"]["c" * 32] = case
        result = self.review()
        self.assertEqual(result["repair_case"], "c" * 32)
        self.assertEqual(self.tests.call_count, 2)
        self.assertEqual(self.review()["status"], "passed")
        self.assertEqual(self.tests.call_count, 2)
        self.assertEqual(self.item["metadata"]["mtw_human_action"], "ticket:access")
