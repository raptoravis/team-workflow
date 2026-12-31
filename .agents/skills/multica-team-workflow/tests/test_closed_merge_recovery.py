"""A manual close cannot strand a confirmed merge or authorize an uncertain release."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import env_isolation  # noqa: F401
import multica_api
import native_dispatch as nd
import test_native_dispatch as fx
from native_admission import GitHubReadUnavailable
from native_contract import PR_MERGE_STAGE


class ClosedMergeRecovery(unittest.TestCase):
    def fixture(self, status="done"):
        cfg, io = fx.NativeDispatchTests()._merge_ready()
        item = io.issues["bug-ci"]
        item["workspace_id"] = cfg["workspace"]
        meta = item["metadata"]
        meta["mtw_published"] += ":" + ":".join(meta["mtw_candidate"].split(":")[1:])
        meta["mtw_remote"] = "fix/issue-bug-ci"
        self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 1)
        claim = json.loads(meta["mtw_native_claim"])
        ticket = claim["ticket"]
        io.runs[item["id"]][-1]["status"] = "completed"
        item["status"] = status
        meta.update(mtw_result=ticket + ":awaiting_merge", mtw_native_wait="merge",
                    mtw_merge_request=f"{ticket}|909|{fx.SHA_COMMIT}|{fx.SHA_BASE}")
        io.gh_responses["pr", "view"].update(
            state="MERGED", isCrossRepository=False, mergeCommit={"oid": fx.SHA_MERGED})
        io.gh_responses[f"compare/{fx.SHA_MERGED}...{fx.SHA_TIP}"] = {"status": "ahead"}
        alerts = Mock()
        alerts.notify.return_value = {"status": "sent"}
        io.calls.clear()
        io.gh_calls.clear()
        return cfg, io, item, alerts

    def run_pass(self, cfg, io, alerts):
        return nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts).run()

    def assert_slot_retained(self, io, report):
        self.assertIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertFalse(any(a["kind"] == "retired_closed_merge" for a in report["actions"]))

    def test_terminal_issue_is_fetched_and_only_its_confirmed_slot_is_released(self):
        for status in ("done", "cancelled", "archived"):
            with self.subTest(status=status):
                cfg, io, item, alerts = self.fixture(status)
                if status == "archived":
                    item["status_category"] = "closed"
                # Closing/reassigning a card is a human decision; preserve every field.
                item.update(assignee_id="lead-1", assignee_type="member")
                before, history = copy.deepcopy(item), copy.deepcopy(io.runs)
                report = self.run_pass(cfg, io, alerts)
                self.assertEqual(report["blocked"], [])
                self.assertEqual(report["dispatched"], 0)
                self.assertEqual(report["closed"], 0)
                self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
                self.assertEqual(item, before)
                self.assertEqual(io.runs, history)
                self.assertIn(("issue", "get", item["id"]), io.calls)
                alerts.notify.assert_not_called()
                # Later passes neither recreate the slot nor resume the closed claim.
                self.assertEqual(self.run_pass(cfg, io, alerts)["blocked"], [])
                self.assertEqual(item, before)
                self.assertEqual(io.runs, history)
                self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_absent_slot_dry_run_and_maintenance_do_not_fetch_closed_issue(self):
        for mode in ("absent", "dry_run", "maintenance"):
            with self.subTest(mode=mode):
                cfg, io, item, alerts = self.fixture()
                if mode == "absent":
                    del io.issues["ctrl-1"]["metadata"][nd.MERGE_SLOT_KEY]
                if mode == "maintenance":
                    io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
                d = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts, dry_run=mode == "dry_run")
                before = copy.deepcopy(item)
                d.run()
                self.assertNotIn(("issue", "get", item["id"]), io.calls)
                self.assertEqual(item, before)

    def test_closed_merge_is_recovered_when_drain_inventory_excludes_it(self):
        cfg, io, item, alerts = self.fixture()
        io.issues["ctrl-1"]["metadata"][nd.WORK_WINDOW_KEY] = nd.encode_work_window(dict(
            state="armed", mode="drain", issue_ids=[item["id"]], timezone="UTC"))
        before = copy.deepcopy(item)
        report = self.run_pass(cfg, io, alerts)
        self.assertFalse(any(b["reason"] == "merge_slot_uncertain" for b in report["blocked"]))
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertEqual(item, before)

    def test_closed_pr_request_uses_its_own_ticket_and_branch_base(self):
        cfg, io, item, alerts = self.fixture()
        item.update(creator_type="member", creator_id=cfg["tech_lead"],
                    description=f"MTW_PR_REQUEST org/repo#909 dev {fx.SHA_COMMIT} nonce",
                    labels=[dict(id="lbl-" + n, name=n) for n in ("mtw:type:pr", PR_MERGE_STAGE)])
        meta = item["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        claim.update(stage=PR_MERGE_STAGE, input=item["description"])
        meta["mtw_native_claim"] = json.dumps(claim)
        meta["mtw_merge_request"] = f"{claim['ticket']}|909|{fx.SHA_COMMIT}|dev"
        control = io.issues["ctrl-1"]["metadata"]
        slot = json.loads(control[nd.MERGE_SLOT_KEY])
        slot["base"] = "dev"
        control[nd.MERGE_SLOT_KEY] = json.dumps(slot)
        before = copy.deepcopy(item)
        self.assertEqual(self.run_pass(cfg, io, alerts)["blocked"], [])
        self.assertNotIn(nd.MERGE_SLOT_KEY, control)
        self.assertEqual(item, before)

    def test_strict_and_verify_only_ci_policies_are_respected(self):
        for mode in ("strict", "verify-only"):
            with self.subTest(mode=mode):
                cfg, io, item, alerts = self.fixture()
                cfg["ci_mode"] = mode
                cfg["ci_checks"] = []
                if mode == "strict":
                    io.gh_responses["branches/dev/protection"] = dict(
                        required_status_checks=dict(strict=True, contexts=["Skill validation"]))
                before = copy.deepcopy(item)
                self.assertEqual(self.run_pass(cfg, io, alerts)["blocked"], [])
                self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
                self.assertEqual(item, before)
                self.assertEqual(any(c[:2] == ("pr", "checks") for c in io.gh_calls), mode == "strict")

    def test_changed_issue_identity_or_ticket_keeps_the_fence(self):
        for field in ("project", "workspace", "scope", "claim", "claim_ticket", "claim_agent", "role",
                      "stage", "state", "run_id", "input", "candidate", "request", "human", "handoff", "source"):
            with self.subTest(field=field):
                cfg, io, item, alerts = self.fixture()
                meta = item["metadata"]
                claim = json.loads(meta["mtw_native_claim"])
                if field in ("project", "workspace"):
                    item[field + "_id"] = "other"
                elif field == "scope":
                    meta["mtw_native_scope"] = "other"
                elif field == "claim":
                    del meta["mtw_native_claim"]
                elif field in ("claim_ticket", "claim_agent", "role", "stage", "state", "run_id", "input"):
                    claim[field.removeprefix("claim_")] = "other"
                    meta["mtw_native_claim"] = json.dumps(claim)
                elif field == "candidate":
                    meta["mtw_candidate"] = "unrelated"
                elif field == "request":
                    meta["mtw_merge_request"] += "changed"
                elif field == "human":
                    meta["mtw_human_action"] = meta["mtw_ticket"] + ":decision"
                elif field == "handoff":
                    meta["mtw_native_handoff"] = "{}"
                elif field == "source":
                    item["creator_id"] = "unregistered-agent"
                before = copy.deepcopy(item)
                report = self.run_pass(cfg, io, alerts)
                self.assert_slot_retained(io, report)
                self.assertEqual(item, before)
                self.assertTrue(any(b["reason"] == "merge_slot_uncertain" for b in report["blocked"]))

    def test_unconfirmed_pr_or_target_ancestry_keeps_the_fence(self):
        for field in ("open", "closed", "head", "base", "remote", "fork", "draft", "missing_fork",
                      "missing_draft", "merge_oid", "ancestry", "recorded_merge"):
            with self.subTest(field=field):
                cfg, io, item, alerts = self.fixture()
                pr = io.gh_responses["pr", "view"]
                if field in ("open", "closed"):
                    pr["state"] = field.upper()
                elif field in ("head", "base", "remote"):
                    pr[{"head": "headRefOid", "base": "baseRefName", "remote": "headRefName"}[field]] = "other"
                elif field in ("fork", "draft"):
                    pr["isCrossRepository" if field == "fork" else "isDraft"] = True
                elif field in ("missing_fork", "missing_draft"):
                    del pr["isCrossRepository" if field == "missing_fork" else "isDraft"]
                elif field == "merge_oid":
                    pr["mergeCommit"] = None
                elif field == "ancestry":
                    io.gh_responses[f"compare/{fx.SHA_MERGED}...{fx.SHA_TIP}"] = {"status": "diverged"}
                elif field == "recorded_merge":
                    item["metadata"]["mtw_merged"] = f"909:{fx.SHA_COMMIT}"
                before = copy.deepcopy(item)
                report = self.run_pass(cfg, io, alerts)
                self.assert_slot_retained(io, report)
                self.assertEqual(item, before)

    def test_pending_failed_and_unknown_ci_never_release_or_edit_closed_issue(self):
        for state in ("PENDING", "FAILURE", "CANCELLED", "UNKNOWN", None):
            with self.subTest(state=state):
                cfg, io, item, alerts = self.fixture()
                io.gh_responses["pr", "checks"] = [] if state is None else [
                    {"name": "Skill validation", "state": state}]
                before = copy.deepcopy(item)
                report = self.run_pass(cfg, io, alerts)
                self.assert_slot_retained(io, report)
                self.assertEqual(item, before)

    def test_unavailable_github_and_issue_reads_preserve_the_fence(self):
        for boundary in ("github", "issue"):
            with self.subTest(boundary=boundary):
                cfg, io, item, alerts = self.fixture()
                before = copy.deepcopy(item)
                if boundary == "github":
                    context = patch.object(nd.NativeDispatcher, "_gh_pr_view",
                                           side_effect=GitHubReadUnavailable("read unavailable"))
                else:
                    original = io.cli

                    def unavailable(*args, **kwargs):
                        if args == ("issue", "get", item["id"]):
                            raise RuntimeError("read unavailable")
                        return original(*args, **kwargs)

                    context = patch.object(io, "cli", side_effect=unavailable)
                with context:
                    report = self.run_pass(cfg, io, alerts)
                self.assert_slot_retained(io, report)
                self.assertEqual(item, before)
                self.assertTrue(any(b["reason"] == (
                    "github_read_unavailable" if boundary == "github" else "issue_io_unavailable")
                    for b in report["blocked"]))
                alerts.notify.assert_not_called()

    def test_active_failed_or_unexpected_runs_keep_the_fence(self):
        for change in ("running", "failed", "extra", "wrong_agent", "wrong_workspace"):
            with self.subTest(change=change):
                cfg, io, item, alerts = self.fixture()
                runs = io.runs[item["id"]]
                if change in ("running", "failed"):
                    runs[-1]["status"] = change
                elif change == "extra":
                    runs.append(dict(id="extra", agent_id="agent-verify", status="completed"))
                elif change == "wrong_agent":
                    runs[-1]["agent_id"] = "other"
                elif change == "wrong_workspace":
                    runs[-1]["workspace_id"] = "other"
                before = copy.deepcopy((item, runs))
                report = self.run_pass(cfg, io, alerts)
                self.assert_slot_retained(io, report)
                self.assertEqual((item, runs), before)

    def test_concurrent_reopen_ticket_slot_run_and_maintenance_changes_are_respected(self):
        for change in ("reopen", "ticket", "slot", "run", "maintenance"):
            with self.subTest(change=change):
                cfg, io, item, alerts = self.fixture()
                original = io.gh
                changed = []

                def github(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[:2] == ("pr", "checks") and not changed:
                        if change == "reopen":
                            item["status"] = "blocked"
                        elif change == "ticket":
                            item["metadata"]["mtw_ticket"] = "new-ticket"
                        elif change == "slot":
                            slot = json.loads(io.issues["ctrl-1"]["metadata"][nd.MERGE_SLOT_KEY])
                            slot["ticket"] = "new-ticket"
                            io.issues["ctrl-1"]["metadata"][nd.MERGE_SLOT_KEY] = json.dumps(slot)
                        elif change == "run":
                            io.runs[item["id"]].append(dict(id="new-run", status="running"))
                        elif change == "maintenance":
                            io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
                        changed.append(copy.deepcopy(item))
                    return result

                with patch.object(io, "gh", side_effect=github), multica_api.api_session():
                    report = self.run_pass(cfg, io, alerts)
                self.assertTrue(changed)
                self.assert_slot_retained(io, report)
                self.assertEqual(item, changed[0])

    def test_lost_delete_acknowledgement_does_not_replay_or_change_issue(self):
        cfg, io, item, alerts = self.fixture()
        before = copy.deepcopy(item)
        original = io.cli
        deletes = []

        def lost(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:4] == ("issue", "metadata", "delete", "ctrl-1") and args[-1] == nd.MERGE_SLOT_KEY:
                deletes.append(args)
                raise RuntimeError("unexpected EOF")
            return result

        with patch.object(io, "cli", side_effect=lost):
            self.assertEqual(self.run_pass(cfg, io, alerts)["blocked"], [])
            self.assertEqual(self.run_pass(cfg, io, alerts)["blocked"], [])
        self.assertEqual(len(deletes), 1)
        self.assertEqual(item, before)
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])


if __name__ == "__main__":
    unittest.main()
