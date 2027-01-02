"""A diagnosed interruption is not a Verify result. Recovery can only requeue the exact reviewed tree."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import native_contract as contract
import project_rsi_reverify as check
import rsi_queue
import test_native_dispatch as fx


class Reverify(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = state = fx.make_config()
        state["embedded"] = dict(state)
        self.i = item = dict(
            id="i",
            identifier="T-9",
            workspace_id=state["workspace"],
            project_id=state["project"],
            status="in_review",
            revision=3,
            assignee_id=None,
            description="approved scope",
            labels=[dict(name=k) for k in ("mtw:type:bug", "mtw:attempt:2", check.STAGE)],
        )
        self.t = t = "300.t.verify.agent-verify"
        candidate = f"100.t.dev.agent-dev:{fx.SHA_BASE}:{fx.SHA_BASE}:-:-:{fx.SHA_TREE}"
        reviewer = "200.t.review.agent-review"
        reviewed = reviewer + ":" + candidate
        scope = contract.scope_digest(state)
        self.claim = claim = dict(
            agent="agent-verify",
            role="verify",
            stage=check.STAGE,
            state="assigned",
            ticket=t,
            run_id="last",
            input=reviewed,
            prior_run_ids=[],
        )
        queue = dict(
            id="a" * 32,
            scope=scope,
            issue="i",
            ticket=t,
            run="last",
            consume=True,
            owner="agent-verify",
            reason="worker_reported_human:verify",
            status="in_review",
        )
        self.meta = item["metadata"] = dict(
            mtw_native_scope=scope,
            mtw_native_claim=json.dumps(claim),
            mtw_ticket=t,
            mtw_consumed=t,
            mtw_result=t + ":human",
            mtw_rsi_pending=json.dumps(queue),
            mtw_issue_workspace=json.dumps(dict(state="ready", scope=scope, version=1, issue="i")),
            mtw_candidate=candidate,
            mtw_reviewed=reviewed,
            mtw_review_input=reviewed,
            mtw_native_preflight=json.dumps(dict(ticket=t, agent="agent-verify", status="ready", reasons=[])),
            mtw_next=reviewer + "|" + check.STAGE + "|" + reviewed,
        )
        self.key = "a" * 32
        self.packet = dict(facts=dict(self.meta, mtw_native_claim=claim), revision=3, description="approved scope")
        self.case = dict(
            issue="i",
            identifier="T-9",
            status="applied",
            application="deployed",
            applied_at="2026-12-30T07:00:00Z",
            analysis_run="analysis",
            at=100,
            report=dict(action="patch"),
            packet=self.packet,
            push=dict(status="ci_passed"),
            fingerprint=check.cases.fingerprint(item),
        )
        self.data = dict(cases={self.key: self.case})
        self.writes = []
        self.approved = Mock()

    def test_exhausted_startup_ignores_only_results_from_earlier_tickets(self):
        entry = json.loads(self.meta[rsi_queue.PENDING])
        self.meta[rsi_queue.PENDING] = json.dumps(dict(entry, reason="infrastructure_retry_exhausted:last"))
        self.meta.update(mtw_native_retries="3", mtw_native_retry_run="last")
        del self.meta["mtw_native_preflight"]
        for result, allowed in (
            ("200.t.review.agent-review:approved", True),
            ("299.t.verify.agent-verify:retry", True),
            (self.t + ":retry", True),
            (self.t + ":reject", False),
            (self.t + ":human", False),
            ("broken", False),
            ("301.t.verify.agent-verify:retry", False),
        ):
            with self.subTest(result=result):
                self.meta["mtw_result"] = result
                self.packet["facts"] = dict(self.meta, mtw_native_claim=self.claim)
                self.case["fingerprint"] = check.cases.fingerprint(self.i)
                self.assertEqual(check.matches(self.i, self.case, self.state), allowed)

    def test_failed_run_requires_matching_exhausted_retry(self):
        run = dict(id="last", agent_id=self.claim["agent"], status="failed", runtime_id="rt", completed_at="now")
        def matches():
            return check._original_run_matches(self.i, self.claim, [run], "rt")

        self.assertFalse(matches())
        entry = json.loads(self.meta["mtw_rsi_pending"])
        self.meta["mtw_rsi_pending"] = json.dumps(dict(entry, reason="infrastructure_retry_exhausted:last"))
        self.assertFalse(matches())
        self.meta["mtw_native_retry_run"] = "last"
        self.assertTrue(matches())
        for change in (dict(status="cancelled"), dict(agent_id="other"), dict(runtime_id="other"), dict(id="other")):
            with patch.dict(run, change):
                self.assertFalse(matches())

    def test_never_converts_technical_wait_to_acceptance_or_replaces_unverified_work(self):
        self.assertTrue(check.matches(self.i, self.case, self.state))
        for key in check.PROTECTED:
            with self.subTest(key=key), patch.dict(self.meta, {key: "held"}):
                self.assertFalse(check.matches(self.i, self.case, self.state))
        for change in (
            dict(status="blocked"),
            dict(revision=4),
            dict(assignee_id="owner"),
            dict(blocked_count=1),
            dict(description="changed"),
            dict(labels=[*self.i["labels"], dict(name=rsi_queue.HUMAN)]),
        ):
            with self.subTest(change=change), patch.dict(self.i, change):
                self.assertFalse(check.matches(self.i, self.case, self.state))
        for change in (
            dict(mtw_candidate="other"),
            dict(mtw_review_input="other"),
            dict(mtw_reviewed="other"),
            dict(mtw_result=self.t + ":reject"),
            dict(mtw_consumed="earlier"),
            dict(mtw_next="bad"),
            dict(mtw_native_preflight="{}"),
        ):
            with self.subTest(change=change), patch.dict(self.meta, change):
                self.assertFalse(check.matches(self.i, self.case, self.state))
        for change in (
            dict(resumed=True),
            dict(status="patch_pending"),
            dict(analysis_run=None),
            dict(application="deployment_pending"),
            dict(report=dict(action="needs_human")),
        ):
            with self.subTest(change=change), patch.dict(self.case, change):
                self.assertFalse(check.matches(self.i, self.case, self.state))

    def api(self, *args):
        if args[:2] == ("issue", "get"):
            return deepcopy(self.i)
        if args[:3] == ("issue", "comment", "list"):
            return []
        if args[:3] == ("issue", "metadata", "delete"):
            self.assertEqual(args[3:], ("i", "--key", rsi_queue.PENDING))
            self.writes.append(args)
            del self.meta[rsi_queue.PENDING]
            return
        self.fail(str(args[:3]))

    def prepare(self):
        mock = self.enterContext
        mock(patch.object(check.rsi, "control", return_value=({}, None)))
        mock(patch.object(check.rsi, "dispatch_state", return_value=(None, True)))
        mock(patch.object(check, "check_live"))
        mock(patch.object(check, "repair_proof", return_value=dict(release="current")))
        mock(
            patch.object(
                check.general_control,
                "unblock_plan",
                return_value=dict(
                    run="last",
                    stage=check.STAGE,
                    target="i",
                    resume_status="in_review",
                    status="in_review",
                    owner=None,
                    ticket=check.general_control.digest(self.t),
                    rsi_pending=self.meta[rsi_queue.PENDING],
                ),
            )
        )

    def resume(self, apply=True):
        return check.resume(
            self.home, self.state, {}, self.api, self.data, self.key, None, self.approved, apply=apply
        )

    def test_release_only_pending_guard_exactly_once(self):
        self.prepare()
        before = deepcopy(self.i)
        self.resume(False)
        self.assertEqual(self.i, before)
        self.assertNotIn("resume_intent", self.case)
        self.resume()
        del before["metadata"][rsi_queue.PENDING]
        self.assertEqual(self.i, before)
        self.assertTrue(self.case["resumed"])
        with self.assertRaises(ValueError):
            self.resume()
        self.assertEqual(len(self.writes), 1)

    def test_verified_repair_can_requeue_a_typed_environment_stop_but_never_consent(self):
        self.prepare()
        facts = self.packet["facts"]
        pf = dict(json.loads(self.meta["mtw_native_preflight"]), run="last")
        for code in ("access", "decision", "workspace", "unknown", "environment"):
            self.meta["mtw_human_action"] = facts["mtw_human_action"] = self.t + ":" + code
            self.case["fingerprint"] = check.cases.fingerprint(self.i)
            self.meta["mtw_native_preflight"] = json.dumps(pf)
            self.assertEqual(check.matches(self.i, self.case, self.state), code == "environment")
        for change in (dict(run="other"), dict(status="blocked"), dict(reasons=["missing_delivery_authorization"])):
            with patch.dict(self.meta, mtw_native_preflight=json.dumps(dict(pf, **change))):
                self.assertFalse(check.matches(self.i, self.case, self.state))
        with patch.dict(facts, mtw_human_action=self.t + ":decision"):
            self.assertFalse(check.matches(self.i, self.case, self.state))
        before = deepcopy(self.i)
        self.resume()
        del before["metadata"][rsi_queue.PENDING]
        self.assertEqual(self.i, before)
        self.assertEqual(len(self.writes), 1)

    def test_late_actions_or_changed_ownership_leave_protection(self):
        self.prepare()

        def takeover():
            if self.approved.call_count == 2:
                self.i["assignee_id"] = "human"

        self.approved.side_effect = takeover
        with self.assertRaises(ValueError):
            self.resume()
        self.assertIn(rsi_queue.PENDING, self.meta)
        self.assertFalse(self.writes)

    def test_new_decision_and_newer_case_win(self):
        self.prepare()
        for later in (
            dict(at=101),
            dict(at=98, fingerprint=self.case["fingerprint"], report=dict(action="needs_human")),
        ):
            self.data["cases"]["other"] = dict(issue="i", **later)
            with self.assertRaises(ValueError):
                self.resume()
        self.assertFalse(self.writes)

    def test_scanner_only_resumes_the_latest_observed_case_in_this_batch(self):
        report = dict(issues=[dict(issue="T-9", cause="worker_reported_human")])
        with (
            patch.object(check.publication, "enabled", return_value=True),
            patch.object(check, "verified_main", return_value="current") as main,
            patch.object(check, "resume") as resumed,
        ):

            def follow(batch):
                check.follow(self.home, self.state, {}, self.data, self.api, report, self.approved, batch)

            follow({"other"})
            with patch.dict(report, hold="paused"):
                follow(None)
            with patch.dict(self.data["cases"], other=dict(self.case, status="running", at=102)):
                follow(None)
            main.assert_not_called()
            resumed.assert_not_called()
            with patch.object(check, "verified_main", side_effect=RuntimeError):
                follow(None)
            self.assertEqual(report["outcomes"][0]["kind"], "reverify_deferred")
            resumed.assert_not_called()
            follow({"i"})
            resumed.assert_called_once()
            self.assertEqual(report["actions"], [dict(kind="reverify", issue="T-9")])

    def test_snapshot_and_receipt_need_a_confirmed_green_release(self):
        case = deepcopy(self.case)
        case.update(
            push_grant=dict(epoch="e"),
            push_files={"tests/test_rsi_e.py": "a", "scripts/instructions.py": "b"},
            push_contents={"tests/test_rsi_e.py": "a", "scripts/instructions.py": "b"},
            verified_release="old",
        )
        case["push"].update(commit=fx.SHA_BASE, pushed=fx.SHA_BASE, run_id=88, run_attempt=1)
        root = check.cases.case_dir(self.home, self.key)
        root.mkdir(parents=True)
        file = root / "patch-receipt.json"
        proof = dict(
            status="deployed",
            pending=[],
            git_commit=fx.SHA_BASE,
            files=case["push_files"],
            release="old",
            verified_release="old",
        )
        binding = dict(repair_worktrees=True, repair_push=True, repair_push_epoch="e")
        for changes in (
            dict(status="published_local"),
            dict(pending=["agent-verify"]),
            dict(files={}),
            dict(release="unrelated"),
            dict(git_commit=fx.SHA_COMMIT),
        ):
            file.write_text(json.dumps(dict(proof, **changes)), encoding="utf8")
            with self.assertRaises(ValueError):
                check.repair_proof(self.home, binding, self.key, case, (self.home, fx.SHA_TIP, "live"))
        file.write_text(json.dumps(proof), encoding="utf8")
        with (
            patch.object(check.work, "git", return_value=fx.SHA_BASE),
            patch.object(check.subprocess, "check_output", return_value=b"changed test"),
            self.assertRaises(ValueError),
        ):
            check.repair_proof(self.home, binding, self.key, case, (self.home, fx.SHA_TIP, "live"))
