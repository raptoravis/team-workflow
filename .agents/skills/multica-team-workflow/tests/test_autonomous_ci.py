"""End-to-end checks for PR state changes between independent worker and dispatcher reads."""
import json
from datetime import timedelta
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import native_dispatch as nd
import native_verify as nv
from native_admission import ci_origin_blocker
import test_native_dispatch as dispatch
import test_native_verify as verify
from native_contract import ci_decision, ci_settings


GREEN = {"name": "Skill validation", "state": "SUCCESS"}


class AutonomousCI(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.fixture = dispatch.NativeDispatchTests()
        self.verifier = verify.NativeVerifyTests()

    def dispatch(self, io):
        runner = nd.NativeDispatcher(io.config, mode="dev", io=io)
        runner.runtime_home = self.home
        return runner.run()

    def test_merge_preview_does_not_require_a_written_slot(self):
        cfg, io = self.fixture._merge_ready()
        result = nd.NativeDispatcher(cfg, mode="dev", io=io, dry_run=True).run()
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(result["writes"], 0)
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertIsNone(io.issues["bug-ci"]["assignee_id"])

    def test_changed_merge_slot_never_starts_verify_or_releases_the_new_slot(self):
        for key in ("pr", "commit", "base", "scope", "ticket", "issue", "verify"):
            with self.subTest(key=key):
                cfg, io = self.fixture._merge_ready()
                runner = nd.NativeDispatcher(cfg, mode="dev", io=io)
                original = runner._set_meta
                control = io.issues["ctrl-1"]["metadata"]
                changed = 910 if key == "pr" else "f" * 40

                def replace(iid, name, value, **kwargs):
                    result = original(iid, name, value, **kwargs)
                    if iid == "bug-ci" and name == "mtw_ticket":
                        slot = json.loads(control[nd.MERGE_SLOT_KEY])
                        slot[key] = changed
                        control[nd.MERGE_SLOT_KEY] = json.dumps(slot)
                    return result

                with patch.object(runner, "_set_meta", side_effect=replace):
                    self.assertEqual(runner.run()["dispatched"], 0)
                self.assertEqual(json.loads(control[nd.MERGE_SLOT_KEY])[key], changed)
                self.assertIsNone(io.issues["bug-ci"]["assignee_id"])

    def test_branch_repair_rechecks_attempt_and_tip_before_creating(self):
        for change in ("tip", "green", "attempt", "job", "stale_view"):
            with self.subTest(change=change):
                _, io = self.fixture._failed_branch_ci()
                source = io.gh

                def view(*args, **kwargs):
                    response = source(*args, **kwargs)
                    if args[:2] == ("run", "view"):
                        original = io.gh_responses["actions/runs"]["workflow_runs"][0]
                        if change == "tip":
                            io.gh_responses["git/ref/heads/dev"]["object"]["sha"] = dispatch.SHA_BASE
                        elif change == "green":
                            original["conclusion"] = "success"
                        elif change == "attempt":
                            original["run_attempt"] += 1
                        elif change == "stale_view":
                            response["attempt"] = 7
                        else:
                            del response["jobs"][0]["databaseId"]
                    return response

                io.gh = view
                result = self.dispatch(io)
                self.assertEqual(result["ci"]["waiting_reason"], "incomplete_ci_snapshot")
                self.assertNotIn("mtw_native_ci_intake", io.issues["ctrl-1"]["metadata"])
                self.assertFalse(any(call[:2] == ("issue", "create") for call in io.calls))

    def test_partial_green_run_does_not_hide_remaining_known_code_failure(self):
        cfg, io = self.fixture._failed_branch_ci()
        run = io.gh_responses["actions/runs"]["workflow_runs"][0]
        rows = [dict(run, id=56, workflow_id=11, conclusion="success"), run]
        io.gh_responses["actions/runs"] = dict(total_count=2, workflow_runs=rows)
        origin = dict(scope=io.scope, event="push", branch="dev", repository=cfg["repository"],
                      sha=dispatch.SHA_TIP, failures=[dict(workflow_id=r["workflow_id"], run_id=r["id"],
                                                         attempt=1, job_id=1) for r in rows])
        self.assertIsNone(ci_origin_blocker(cfg, {nd.CI_REPAIR_LABEL}, origin, io.gh))
        run.update(conclusion="success")
        self.assertEqual(ci_origin_blocker(cfg, {nd.CI_REPAIR_LABEL}, origin, io.gh), "ci_origin_now_green")

    def test_lost_create_recovers_only_an_unmodified_dispatcher_issue_and_never_repeats(self):
        for change in ("", "creator", "metadata", "title", "body", "duplicate", "blocked", "prior"):
            with self.subTest(change=change):
                _, io = self.fixture._failed_branch_ci()
                for idx in range(15):
                    io.add_issue(f"old-{idx}", status="done", title="old")
                source = io.cli
                created = []

                def lose(*args, **kwargs):
                    reply = source(*args, **kwargs)
                    if args[:2] == ("issue", "create"):
                        iid = reply["id"]
                        created.append(iid)
                        row = io.issues[iid]
                        if change == "creator":
                            row["creator_id"] = "other"
                        elif change == "metadata":
                            row["metadata"]["mtw_native_scope"] = "foreign"
                        elif change == "title":
                            row["title"] += " changed"
                        elif change == "body":
                            row["description"] += " changed"
                        elif change == "duplicate":
                            io.add_issue("dup", title=row["title"], description=row["description"],
                                         creator_id=row["creator_id"])
                        elif change == "blocked":
                            row["blocked_count"] = 1
                        elif change == "prior":
                            io.runs[iid].append(dict(id="prior", agent_id="a", status="completed"))
                        raise subprocess.TimeoutExpired("multica", 60)
                    return reply

                io.cli = lose
                first = self.dispatch(io)
                self.dispatch(io)
                self.assertEqual(len(created), 1)
                row = io.issues[created[0]]
                self.assertFalse(any(c[:2] == ("issue", "get") and c[2].startswith("old-") for c in io.calls))
                if change:
                    self.assertIn("mtw_native_ci_intake", io.issues["ctrl-1"]["metadata"])
                    self.assertNotIn("mtw_ci_origin", row["metadata"])
                    self.assertNotIn(nd.CI_REPAIR_LABEL, nd.issue_labels(row))
                    self.assertIsNone(row["assignee_id"])
                else:
                    self.assertEqual(first["ci"]["created_issue"], created[0])
                    self.assertNotIn("mtw_native_ci_intake", io.issues["ctrl-1"]["metadata"])
                    self.assertEqual(row["assignee_id"], "agent-dev")
                    self.assertEqual(len(io.runs[created[0]]), 1)

    def test_partial_ci_registration_observes_open_and_merged_heads_without_authorizing_them(self):
        for merged in (False, True):
            with self.subTest(merged=merged):
                cfg, io = self.fixture._merged_issue() if merged else self.fixture._merge_ready()
                cfg["ci_checks"] = ["Skill validation", "Build"]
                checks = ("pr", "checks", "905") if merged else ("pr", "checks")
                item = io.issues["bug-same-tree" if merged else "bug-ci"]
                report = self.dispatch(io)
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                self.assertEqual((report["waiting"], report["closed"], report["dispatched"]), (1, 0, 0))
                self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
                io.gh_responses[checks].append(dict(name="Build", state="SUCCESS"))
                report = self.dispatch(io)
                self.assertEqual(report["closed" if merged else "dispatched"], 1)

    def test_missing_check_grace_is_bounded_and_never_waives_a_policy(self):
        for variant in ("partial", "duplicate", "unknown", "skipped", "malformed"):
            with self.subTest(variant=variant):
                cfg, io = self.fixture._merge_ready()
                cfg["ci_checks"] = ["Skill validation", "Build"]
                rows = io.gh_responses["pr", "checks"]
                if variant == "duplicate":
                    rows.append(dict(GREEN))
                if variant in ("unknown", "skipped"):
                    rows.append(dict(name="Build", state=variant.upper()))
                if variant == "malformed":
                    rows.append({})
                settings = ci_settings("configured", cfg["ci_checks"])
                self.assertEqual(ci_decision(settings, rows, current=True), "human")
                report = self.dispatch(io)
                item = io.issues["bug-ci"]
                if variant == "partial":
                    self.assertEqual(report["waiting"], 1)
                    io.now_dt += timedelta(seconds=nd.CHECK_REGISTRATION_SECONDS)
                    self.dispatch(io)
                self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_merged_while_verify_was_waiting_for_ci_uses_normal_post_merge_checks(self):
        for changed in ("", "head", "claim", "cross_repo", "draft", "unknown_merge"):
            _, io = self.fixture._merged_issue()
            item = io.issues["bug-same-tree"]
            meta = item["metadata"]
            ticket = meta["mtw_ticket"]
            item["assignee_id"] = "agent-verify"
            meta.update(mtw_result=ticket + ":awaiting_ci", mtw_native_wait="ci",
                        mtw_native_claim=json.dumps(dict(role="verify", agent="agent-verify", ticket=ticket,
                            run_id="r", state="assigned", stage="mtw:verify:ci", input=meta["mtw_published"])))
            io.runs[item["id"]] = [dict(id="r", agent_id="agent-verify", status="completed")]
            pr = io.gh_responses["pr", "view", "905"]
            if changed == "claim":
                meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), input="other"))
            pr.update({"head": dict(headRefOid=dispatch.SHA_TIP), "cross_repo": dict(isCrossRepository=True),
                       "draft": dict(isDraft=True), "unknown_merge": dict(mergeCommit=None)}.get(changed, {}))
            self.assertEqual(self.dispatch(io)["closed"], int(not changed))
            self.assertFalse(any(c[:2] == ("pr", "merge") for c in io.gh_calls))
            self.assertEqual(nd.NEED_HUMAN_LABEL in nd.issue_labels(item), bool(changed))

    def test_incomplete_comparison_never_claims_history_rewrite(self):
        _, io = self.fixture._merge_ready()
        key = f"compare/{dispatch.SHA_BASE}...{dispatch.SHA_TIP}"
        io.gh_responses[key] = {}
        report = self.dispatch(io)
        self.assertEqual(report["waiting"], 1)
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(io.issues["bug-ci"]))
        io.gh_responses[key] = {"status": "ahead"}
        self.assertEqual(self.dispatch(io)["dispatched"], 1)

    def test_same_base_does_not_override_github_conflict_or_unknown_state(self):
        for state, mergeable, target in (("UNKNOWN", "UNKNOWN", None), ("DIRTY", "CONFLICTING", "agent-dev")):
            _, io = self.fixture._merge_ready()
            io.gh_responses["git/ref/heads/dev"] = dict(object=dict(sha=dispatch.SHA_BASE))
            io.gh_responses["pr", "view"].update(mergeable=mergeable, mergeStateStatus=state)
            self.dispatch(io)
            self.assertEqual(io.issues["bug-ci"]["assignee_id"], target)
            self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_verify_defers_empty_checks_to_dispatch_and_never_merges(self):
        for state in ("OPEN", "MERGED"):
            io, ticket = self.verifier._seed_ci_merge(self.home)
            io.gh_state["pr_view"]["910"].update(state=state, mergeCommit={"oid": verify.SHA_MERGED})
            io.gh_state["pr_checks"] = []
            result = self.verifier._make_verifier(io).ci()
            expected = "awaiting_ci" if state == "OPEN" else "awaiting_merge"
            self.assertEqual(result["outcome"], expected)
            self.assertEqual(io.issues[verify.ISSUE_ID]["metadata"]["mtw_result"], ticket + ":" + expected)
            self.assertFalse(io.gh_state["merged_calls"])

    def test_verify_does_not_merge_after_a_partial_access_request(self):
        io, ticket = self.verifier._seed_ci_merge(self.home)
        meta = io.issues[verify.ISSUE_ID]["metadata"]
        meta["mtw_human_action"] = ticket + ":access"
        result = self.verifier._make_verifier(io).ci()
        self.assertTrue(result["stop_immediately"])
        self.assertIn("pending_human_request", result["reasons"])
        self.assertFalse(io.gh_state["merged_calls"])
        self.assertNotIn("mtw_result", meta)

    def test_transient_branch_protection_read_never_means_unprotected(self):
        io, ticket = self.verifier._seed_ci_merge(self.home)
        meta = io.issues[verify.ISSUE_ID]["metadata"]
        claim = dict(json.loads(meta["mtw_native_claim"]), ci_mode="strict", ci_checks=[])
        meta["mtw_native_claim"] = json.dumps(claim)
        original = io.gh

        def fail(*args, **kwargs):
            if args[0] == "api" and args[1].endswith("/protection"):
                raise RuntimeError("HTTP 503 secret-canary")
            return original(*args, **kwargs)

        io.gh = fail
        with patch.object(nv.time, "sleep"):
            result = self.verifier._make_verifier(io).ci()
        self.assertEqual(result["outcome"], "retry")
        self.assertNotIn("secret-canary", str(result))
        self.assertEqual(meta["mtw_result"], ticket + ":retry")
        self.assertFalse(io.gh_state["merged_calls"])

    def test_mergeability_poll_revalidates_pr_target_and_checks(self):
        for fault in ("draft", "wrong_pr", "foreign", "wrong_branch", "retarget", "failed", "pending"):
            with self.subTest(fault=fault):
                io, _ = self.verifier._seed_ci_merge(self.home)
                pr = io.gh_state["pr_view"]["910"]
                pr.update(mergeable="UNKNOWN")

                def change(_):
                    pr.update(mergeable="MERGEABLE")
                    if fault == "failed":
                        io.gh_state["pr_checks"] = [dict(GREEN, state="FAILURE")]
                    elif fault == "pending":
                        io.gh_state["pr_checks"] = [dict(GREEN, state="PENDING")]
                    else:
                        pr.update({"draft": dict(isDraft=True), "wrong_pr": dict(number=911),
                                   "foreign": dict(isCrossRepository=True), "wrong_branch": dict(headRefName="other"),
                                   "retarget": dict(baseRefName="other")}[fault])
                with patch.object(nv.time, "sleep", side_effect=change):
                    result = self.verifier._make_verifier(io).ci()
                self.assertEqual(result["outcome"], "reject" if fault == "failed" else "awaiting_ci")
                self.assertFalse(io.gh_state["merged_calls"])

    def test_uncertain_merge_rechecks_ticket_hold_ci_and_tip_before_one_retry(self):
        for fault in ("hold", "slot", "owner", "head", "tip", "checks", "timeout"):
            with self.subTest(fault=fault):
                io, ticket = self.verifier._seed_ci_merge(self.home)
                ctrl = io.issues[verify.CTRL_ID]["metadata"]
                item = io.issues[verify.ISSUE_ID]
                calls = []
                original = io.gh

                def merge(*args, **kwargs):
                    if args[:2] != ("pr", "merge"):
                        return original(*args, **kwargs)
                    calls.append(args)
                    if fault == "timeout":
                        raise subprocess.TimeoutExpired("gh", 90)
                    raise RuntimeError("secret-canary: EOF")

                def change(_):
                    if fault == "hold":
                        ctrl["mtw_native_operator_hold"] = "paused"
                    if fault == "slot":
                        del ctrl[nd.MERGE_SLOT_KEY]
                    if fault == "owner":
                        item["assignee_id"] = "another"
                    if fault == "head":
                        io.gh_state["pr_view"]["910"]["headRefOid"] = verify.SHA_BASE
                    if fault == "tip":
                        io.gh_state["ref_sha"] = verify.SHA_TIP
                    if fault == "checks":
                        io.gh_state["pr_checks"] = [dict(GREEN, state="PENDING")]

                io.gh = merge
                with patch.object(nv.time, "sleep", side_effect=change):
                    result = self.verifier._make_verifier(io).ci()
                self.assertEqual(len(calls), 1)
                self.assertNotIn("secret-canary", str(result))
                self.assertTrue(item["metadata"]["mtw_merge_request"].startswith(ticket + "|"))
                if fault in {"owner", "slot", "hold"}:
                    self.assertTrue(result["stop_immediately"])
                    self.assertNotIn("mtw_result", item["metadata"])

    def test_unavailable_comparison_is_not_cached_and_verified_ancestry_is_reused(self):
        cfg, io = self.fixture._merge_ready()
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        key = f"compare/{dispatch.SHA_BASE}...{dispatch.SHA_TIP}"
        io.gh_responses[key] = {"status": "unknown"}
        with self.assertRaises(nd.GitHubReadUnavailable):
            d._gh_is_ancestor(dispatch.SHA_BASE, dispatch.SHA_TIP)
        io.gh_responses[key] = {"status": "ahead"}
        for _ in range(3):
            self.assertTrue(d._gh_is_ancestor(dispatch.SHA_BASE, dispatch.SHA_TIP))
        self.assertEqual(len(io.gh_calls), 2)

    def test_confirmed_external_merge_enters_post_merge_validation_without_next_tick(self):
        cfg, io = self.fixture._merged_issue()
        row = io.issues["bug-same-tree"]
        row.update(status="blocked", assignee_id=cfg["tech_lead"], assignee_type="member")
        row["labels"].append(dict(id="lbl-mtw:need-human", name=nd.NEED_HUMAN_LABEL))
        meta = row["metadata"]
        ticket = meta["mtw_ticket"]
        slot = dict(scope=io.scope, issue=row["id"], pr=905, commit=dispatch.SHA_COMMIT,
                    base=dispatch.SHA_BASE, ticket=ticket, verify="agent-verify")
        io.issues[cfg["control_issue"]]["metadata"][nd.MERGE_SLOT_KEY] = json.dumps(slot)
        meta.update(mtw_consumed=ticket, mtw_auto_merge_ticket=ticket,
                    mtw_merge_request=f"{ticket}|905|{dispatch.SHA_COMMIT}|{dispatch.SHA_BASE}",
                    mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-verify", role="verify",
                        input=meta["mtw_published"], stage="mtw:verify:ci", run_id="r", prior_run_ids=[])))
        io.runs[row["id"]] = [dict(id="r", status="completed", agent_id="agent-verify")]
        result = self.dispatch(io)
        self.assertEqual(result["closed"], 1)
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues[cfg["control_issue"]]["metadata"])
        self.assertEqual(row["status"], "done")
        self.assertFalse(any(c[:2] == ("pr", "merge") for c in io.gh_calls))

    def test_github_timeout_classification_is_limited_to_reads(self):
        io = nv.VerifyIO(workspace_id="ws")
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 90)) as run:
            with self.assertRaises(nd.GitHubReadUnavailable):
                io.gh("pr", "view", "1")
            with self.assertRaises(subprocess.TimeoutExpired):
                io.gh("pr", "merge", "1")
            self.assertEqual(run.call_count, 2)

    def test_verify_batches_reads_and_pins_the_run_seen_before_slow_checks(self):
        io, ticket = self.verifier._seed_ci_merge(self.home)
        item = io.issues[verify.ISSUE_ID]
        meta = item["metadata"]
        claim = dict(json.loads(meta["mtw_native_claim"]), run_id="original", state="assigned")
        meta["mtw_native_claim"] = json.dumps(claim)
        runs = io.runs[verify.ISSUE_ID]
        runs.extend([dict(id="original", status="failed", agent_id=verify.VER_ID),
                     dict(id="retry", status="running", agent_id=verify.VER_ID,
                          attribution=dict(retry_of_task_id="original"))])
        v = self.verifier._make_verifier(io)
        v.runtime_home = self.home
        v.io = nv.VerifyIO(workspace_id=verify.WS, profile="worker")
        first = threading.Barrier(3, timeout=5)
        second = threading.Barrier(2, timeout=5)
        initial = True
        calls = []

        def read(*args, **kwargs):
            self.assertEqual(nv.multica_api.workspace_id.get(), verify.WS)
            self.assertEqual(nv.multica_api.profile.get(), "worker")
            calls.append(args)
            if initial:
                if args in (("issue", "get", verify.ISSUE_ID), ("issue", "runs", verify.ISSUE_ID, "--active"),
                            ("agent", "get", verify.VER_ID)):
                    first.wait()
                else:
                    second.wait()
            return io.cli(*args, **kwargs)

        with patch.object(nv.multica_api, "cli", side_effect=read):
            ctx = v._load_context()
            initial = False
            self.assertEqual(ctx["reasons"], [])
            self.assertEqual(ctx["active_run"], "retry")
            self.assertEqual(calls.count(("issue", "runs", verify.ISSUE_ID)), 1)
            runs[-1]["status"] = "failed"
            runs.append(dict(id="retry2", status="running", agent_id=verify.VER_ID,
                             attribution=dict(retry_of_task_id="retry")))
            self.assertIsNone(v._current_assignment(ctx))
        self.assertEqual(meta["mtw_ticket"], ticket)
        self.assertNotIn("mtw_result", meta)

    def test_preflight_retries_unavailable_reads_not_confirmed_history_rewrites(self):
        for failure in ("compare", "conflict_probe", "creator", "rewrite"):
            with self.subTest(failure=failure):
                io = verify.FakeVerifyIO(self.home)
                ticket = "500.v.verify." + verify.VER_ID
                _, meta = self.verifier._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
                io.git_state.update(fetch_head=verify.SHA_TIP)
                original_git, original_cli = io.git, io.cli

                def git(cwd, *args, **kw):
                    if args[0] == "merge-base" and failure in ("compare", "rewrite"):
                        return (1 if failure == "rewrite" else 128), "", "private"
                    if args[0] == "merge-tree" and failure == "conflict_probe":
                        return 128, "", "private"
                    return original_git(cwd, *args, **kw)

                def cli(*args, **kw):
                    if failure == "creator" and args == ("agent", "get", verify.QA_ID):
                        raise RuntimeError("503 service unavailable")
                    return original_cli(*args, **kw)

                io.git, io.cli = git, cli
                result = self.verifier._make_verifier(io).preflight(auto_report=True)
                outcome = "human" if failure == "rewrite" else "retry"
                self.assertEqual(result["outcome"], outcome)
                self.assertEqual(meta["mtw_result"], f"{ticket}:{outcome}")
                if outcome == "retry":
                    self.assertEqual(result["status"], "blocked")
                self.assertNotIn("private", json.dumps(result))
