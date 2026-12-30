"""Recovery simulations for multi-write stage transitions."""
import json
from datetime import timedelta
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import dispatch_runtime
import dispatch_metrics
import intake_handoff
import native_dispatch as nd
import test_unified_intake as intake
import test_native_dispatch as fixtures
import technical_handoff as th


class Handoff(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.ticket = "200.n.issue.issue-1"

    def test_incomplete_json_after_commit_recovers_without_replaying_any_writes(self):
        io = fixtures.FakeIO(fixtures.make_config())
        item = io.add_issue("bug", labels=["mtw:type:bug", nd.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                            metadata=dict(mtw_native_scope=io.scope))
        original = io.cli
        def interrupted(*args, **kwargs):
            response = original(*args, **kwargs)
            if (args[:3] == ("issue", "assign", "bug") or
                    args[:4] in (("issue", "metadata", "set", "bug"), ("issue", "metadata", "delete", "bug"))):
                raise json.JSONDecodeError("incomplete reply", "{", 1)
            return response
        d = nd.NativeDispatcher(io.config, mode="dev", io=io)
        with patch.object(io, "cli", side_effect=interrupted):
            self.assertEqual(d.run()["dispatched"], 1)
            d._delete_meta("bug", "mtw_unused")
        run, = io.runs["bug"]
        self.assertEqual(json.loads(item["metadata"]["mtw_native_claim"])["run_id"], run["id"])
        self.assertEqual(sum(c[:3] == ("issue", "assign", "bug") for c in io.calls), 1)
        self.assertEqual(sum(c[:4] == ("issue", "metadata", "delete", "bug") for c in io.calls), 1)
        self.assertEqual(sum(c[:4] == ("issue", "metadata", "set", "bug") and "mtw_ticket" in c
                             for c in io.calls), 1)

    def test_unconfirmed_json_write_never_retries_on_its_own(self):
        io = fixtures.FakeIO(fixtures.make_config())
        io.add_issue("bug")
        original = io.cli
        def interrupted(*args):
            if args[:3] == ("issue", "metadata", "set"):
                raise json.JSONDecodeError("no proof", "{", 1)
            return original(*args)
        d = nd.NativeDispatcher(io.config, mode="dev", io=io)
        with patch.object(io, "cli", side_effect=interrupted) as calls, self.assertRaises(json.JSONDecodeError):
            d._set_meta("bug", "mtw_ticket", "new")
        self.assertEqual(calls.call_count, 2)
        self.assertNotIn("mtw_ticket", io.issues["bug"]["metadata"])

    def test_lost_assignment_response_is_confirmed_once_for_dev_and_merge(self):
        for mode in ("dev", "merge", "pr"):
            with self.subTest(mode=mode):
                if mode == "merge":
                    cfg, io = fixtures.NativeDispatchTests()._merge_ready()
                    iid = "bug-ci"
                else:
                    cfg = fixtures.make_config()
                    io = fixtures.FakeIO(cfg)
                    iid = mode
                    if mode == "dev":
                        io.add_issue(iid, labels=["mtw:type:bug", nd.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                                     metadata=dict(mtw_native_scope=io.scope))
                    else:
                        io.add_issue(iid, creator_type="member", creator_id=cfg["tech_lead"], labels=["mtw:type:pr"],
                                     description=f"MTW_PR_REQUEST org/repo#909 dev {fixtures.SHA_COMMIT} n",
                                     metadata=dict(mtw_native_scope=io.scope))
                        io.gh_responses = fixtures.NativeDispatchTests()._merge_ready()[1].gh_responses
                old = io.cli

                def lost(*args, **kwargs):
                    reply = old(*args, **kwargs)
                    if args[:3] == ("issue", "assign", iid):
                        raise subprocess.TimeoutExpired("multica", 60)
                    return reply

                with patch.object(io, "cli", side_effect=lost):
                    report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], 1)
                self.assertTrue(any(a["kind"] == "recovered_assignment_response" for a in report["actions"]))
                self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 0)
                claim = json.loads(io.issues[iid]["metadata"]["mtw_native_claim"])
                run, = io.runs[iid]
                self.assertEqual((claim["state"], claim["run_id"]), ("assigned", run["id"]))
                self.assertEqual(sum(c[:3] == ("issue", "assign", iid) for c in io.calls), 1)

    def test_no_takeover_after_status_change_during_ordinary_handoff_or_assignment(self):
        for transition in ("release", "assign", "escalate"):
            for race in ("new_owner", "hold", "active"):
                with self.subTest(transition=transition, race=race):
                    cfg, io, row = fixtures.NativeDispatchTests()._finished_dev()
                    meta = row["metadata"]
                    if transition == "assign":
                        row.update(status="todo", assignee_id=None, assignee_type=None)
                        io.runs["feature"].clear()
                        meta.clear()
                        meta["mtw_native_scope"] = io.scope
                    if transition == "escalate":
                        meta.update(mtw_result=meta["mtw_ticket"] + ":human",
                                    mtw_human_action=meta["mtw_ticket"] + ":decision")
                    d = nd.NativeDispatcher(cfg, mode="dev", io=io)
                    d.runtime_home = self.home
                    change_status = d._set_status

                    def take_over(iid, status):
                        result = change_status(iid, status)
                        if race == "new_owner":
                            row.update(assignee_id="operator", assignee_type="member")
                        if race == "hold":
                            io.issues[cfg["control_issue"]]["metadata"]["mtw_native_operator_hold"] = "maintenance"
                        if race == "active":
                            io.runs[iid].append(dict(id="other", agent_id="other", status="running"))
                        return result

                    with patch.object(d, "_set_status", side_effect=take_over):
                        report = d.run()
                    self.assertEqual(report["dispatched"], 0)
                    self.assertFalse(any(c[:2] == ("issue", "assign") for c in io.calls))
                    self.assertFalse(io.comments)
                    if race == "new_owner":
                        self.assertEqual(row["assignee_id"], "operator")
                    if transition == "release":
                        self.assertIn("mtw_native_handoff", meta)
                    if transition == "assign":
                        self.assertEqual(json.loads(meta["mtw_native_claim"])["state"], "prepared")
                    if transition == "escalate":
                        self.assertIn(nd.NOTICE_KEY, meta)

    def test_resume_rechecks_hold_and_new_run_during_status_update(self):
        for change in ("hold", "active"):
            with self.subTest(change=change):
                fx = fixtures.NativeDispatchTests()
                cfg, io, item = fx._finished_dev()
                fx._interrupt_handoff(cfg, io, ("issue", "status", "feature"))
                d = nd.NativeDispatcher(cfg, mode="dev", io=io)
                original = d._set_status

                def pause(iid, status):
                    original(iid, status)
                    if change == "hold":
                        io.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "maintenance"
                    else:
                        io.runs[iid].append(dict(id="other", agent_id="other", status="running"))

                with patch.object(d, "_set_status", side_effect=pause):
                    report = d.run()
                self.assertEqual(report["dispatched"], 0)
                self.assertEqual(item["assignee_id"], "agent-dev")
                self.assertIn("mtw_native_handoff", item["metadata"])

    def test_closure_requires_current_ownership_and_readback_even_after_lost_ack(self):
        for change in ("owner", "hold", "active", "ticket", "evidence", "lost", "delete", "reopen", "normal"):
            with self.subTest(change=change):
                cfg, io = fixtures.NativeDispatchTests()._merged_issue()
                d = nd.NativeDispatcher(cfg, mode="dev", io=io)
                iid = "bug-same-tree"
                row = io.issues[iid]
                original = io.cli

                def race(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if args[:4] == ("issue", "metadata", "set", iid) and "completion_submitted" in args[-1]:
                        if change == "owner":
                            row.update(assignee_id="operator", assignee_type="member")
                        if change == "hold":
                            io.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "maintenance"
                        if change == "active":
                            io.runs[iid].append(dict(id="late", agent_id="other", status="running"))
                        if change == "ticket":
                            row["metadata"]["mtw_ticket"] = "new"
                        if change == "evidence":
                            row["metadata"]["mtw_published"] = "new"
                    if args[:4] == ("issue", "status", iid, "done"):
                        if change == "lost":
                            raise subprocess.TimeoutExpired("multica", 60)
                        if change == "reopen":
                            row["status"] = "todo"
                    if (change == "delete" and args[:4] == ("issue", "metadata", "delete", iid)
                            and args[-1] == "mtw_native_handoff"):
                        raise RuntimeError("unexpected EOF")
                    return result

                with patch.object(io, "cli", side_effect=race), patch.object(d, "_cleanup_after_merge") as clean, \
                        patch.object(d, "_notify_completion") as notify:
                    result = d.run()
                success = change in ("normal", "lost", "delete")
                self.assertEqual(result["closed"], int(success))
                self.assertEqual(clean.call_count, int(success))
                self.assertEqual(notify.call_count, int(success))
                self.assertEqual(row["status"], "done" if success else "todo" if change == "reopen" else "in_review")
                attempts = sum(call[:4] == ("issue", "status", iid, "done") for call in io.calls)
                self.assertEqual(attempts, int(success or change == "reopen"))
                if success:
                    self.assertNotIn("mtw_native_handoff", row["metadata"])
                elif change != "reopen":
                    self.assertIn("mtw_native_handoff", row["metadata"])

    def test_interrupted_merge_close_rechecks_proof_and_never_replays_a_possible_reopen(self):
        for change in ("missing_label", "consumed", "already_consumed", "submitted", "new_pr", "active",
                       "new_owner", "reopened_pr", "new_merge", "hold", "action", "pending_ci", "stale_proof",
                       "bad_consumption"):
            with self.subTest(change=change):
                cfg, io = fixtures.NativeDispatchTests()._merged_issue()
                iid = "bug-same-tree"
                row = io.issues[iid]
                meta = row["metadata"]
                if change == "already_consumed":
                    meta["mtw_consumed"] = meta["mtw_ticket"]
                old = io.cli

                def interrupt(*args, **kwargs):
                    result = old(*args, **kwargs)
                    if change in ("missing_label", "already_consumed"):
                        stop = args[:4] == ("issue", "label", "remove", iid)
                    elif change == "submitted":
                        stop = args[:4] == ("issue", "metadata", "set", iid) and "completion_submitted" in args[-1]
                    else:
                        stop = args[:6] == ("issue", "metadata", "set", iid, "--key", "mtw_consumed")
                    if stop:
                        raise RuntimeError("crashed")
                    return result

                def tick():
                    return nd.NativeDispatcher(cfg, mode="dev", io=io).run()

                with patch.object(io, "cli", side_effect=interrupt), self.assertRaisesRegex(RuntimeError, "crashed"):
                    tick()
                self.assertNotIn("mtw:verify:ci", nd.issue_labels(row))
                pr = io.gh_responses["pr", "view", "905"]
                if change == "new_pr":
                    meta["mtw_pr"] = "909"
                elif change == "bad_consumption":
                    meta["mtw_consumed"] = "other"
                elif change == "new_owner":
                    row.update(assignee_id="operator", assignee_type="member")
                elif change == "active":
                    io.runs[iid].append(dict(id="late", status="running", agent_id="other"))
                elif change == "reopened_pr":
                    pr.update(state="OPEN", mergeCommit=None, mergeable="MERGEABLE", mergeStateStatus="CLEAN")
                elif change == "new_merge":
                    pr["mergeCommit"] = {"oid": fixtures.SHA_TIP}
                elif change == "hold":
                    io.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "maintenance"
                elif change == "action":
                    meta["mtw_human_action"] = meta["mtw_ticket"] + ":decision"
                elif change == "stale_proof":
                    meta["mtw_native_handoff"] = json.dumps(dict(json.loads(meta["mtw_native_handoff"]), poll="x"))
                elif change == "pending_ci":
                    check = io.gh_responses["pr", "checks", "905"][0]
                    check["state"] = "PENDING"
                    self.assertEqual(tick()["closed"], 0)
                    self.assertEqual(row["status"], "in_review")
                    check["state"] = "SUCCESS"
                success = change in ("missing_label", "consumed", "already_consumed", "pending_ci")
                self.assertEqual(tick()["closed"], int(success))
                self.assertEqual(tick()["closed"], 0)
                self.assertEqual(row["status"], "done" if success else "in_review")
                self.assertEqual(sum(c[:4] == ("issue", "status", iid, "done") for c in io.calls), int(success))
                self.assertFalse(any(c[:3] == ("issue", "assign", iid) for c in io.calls))
                self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_uncertain_close_requires_an_unbroken_status_history_and_only_one_retry(self):
        for change in ("safe", "explicit_pr", "reopened", "later", "owner", "missing", "truncated",
                       "foreign", "gap", "time_order", "unknown", "offline", "twice", "during_ci"):
            with self.subTest(change=change):
                cfg, io = fixtures.NativeDispatchTests()._merged_issue()
                iid = "bug-same-tree"
                row = io.issues[iid]
                row["updated_at"] = "2026-12-18T11:45:00Z"
                if change == "explicit_pr":
                    row.update(status="todo", creator_id=cfg["tech_lead"], creator_type="member",
                               labels=[dict(name=nd.PR_MERGE_LABEL, id="pr")],
                               description=f"MTW_PR_REQUEST org/repo#905 dev {fixtures.SHA_COMMIT} n",
                               metadata=dict(mtw_native_scope=io.scope))
                status = row["status"]
                history = [dict(action="status_changed", issue_id=iid, created_at="2026-12-18T11:00:00Z",
                                details={"from": "backlog", "to": status})]
                if change == "reopened":
                    history[0]["details"]["from"] = "done"
                elif change == "later":
                    history[0]["created_at"] = "2026-12-18T12:00:01Z"
                elif change == "owner":
                    history.append(dict(action="assignee_changed", created_at="2026-12-18T12:00:02Z"))
                elif change == "missing":
                    history.clear()
                elif change == "truncated":
                    history[0]["truncated"] = True
                elif change == "foreign":
                    history[0]["issue_id"] = "foreign"
                elif change in ("gap", "time_order"):
                    history.insert(0, dict(action="status_changed", created_at="2026-12-18T10:40:00Z",
                                           details={"from": "todo", "to": "in_progress" if change == "gap" else "backlog"}))
                    if change == "time_order":
                        history[0]["created_at"] = "2026-12-18T11:15:00Z"
                elif change == "unknown":
                    history[0]["details"].pop("from")
                original = io.cli
                lookups, attempts = [], []

                def fail_close(*args, **kwargs):
                    if args[:2] == ("issue", "timeline"):
                        lookups.append(args)
                        self.assertEqual(args[2:], (iid, "--action", "status_changed,assignee_changed"))
                        if change == "offline" and len(lookups) == 1:
                            raise TimeoutError("offline")
                        if change == "during_ci" and len(lookups) > 1:
                            return [*history, dict(action="status_changed", created_at="2026-12-18T12:00:01Z",
                                                   details={"from": "done", "to": status})]
                        return history
                    if args[:4] == ("issue", "status", iid, "done"):
                        attempts.append(args)
                        if len(attempts) == 1 or change == "twice":
                            raise RuntimeError("process stopped before submission")
                    return original(*args, **kwargs)

                def tick(seconds=0):
                    io.now_dt += timedelta(seconds=seconds)
                    io.issues["ctrl-1"]["metadata"]["mtw_native_ci_heartbeat"] = nd.format_utc(io.now())
                    return nd.NativeDispatcher(cfg, mode="dev", io=io).run()

                with patch.object(io, "cli", side_effect=fail_close):
                    with self.assertRaisesRegex(RuntimeError, "process stopped"):
                        tick()
                    self.assertEqual(tick(30)["closed"], 0)
                    self.assertFalse(lookups)
                    if change == "twice":
                        with self.assertRaisesRegex(RuntimeError, "process stopped"):
                            tick(100)
                        self.assertEqual(tick(130)["closed"], 0)
                    else:
                        result = tick(100)
                        if change == "offline":
                            self.assertEqual(result["closed"], 0)
                            self.assertFalse(io.comments)
                            result = tick(10)
                        self.assertEqual(result["closed"], int(change in ("safe", "explicit_pr", "offline")))
                self.assertEqual(len(attempts), 2 if change in ("safe", "explicit_pr", "offline", "twice") else 1)
                self.assertEqual(row["status"], "done" if change in ("safe", "explicit_pr", "offline") else status)

    def test_timeline_warning_cannot_be_used_as_proof_of_no_reopen(self):
        reply = subprocess.CompletedProcess([], 0, stdout="[]", stderr="Timeline truncated")
        with nd.multica_api.uncached_reads(), patch.object(subprocess, "run", return_value=reply), \
                self.assertRaisesRegex(ValueError, "incomplete"):
            nd.multica_api.cli("issue", "timeline", "i", "--action", "status_changed,assignee_changed")

    def test_every_write_boundary_in_review_merge_and_close_recovers_without_duplicate_runs(self):
        fx = fixtures.NativeDispatchTests()

        def exercise(factory, expected, position=None, after=False):
            cfg, io, *_ = factory()
            row, = [v for k, v in io.issues.items() if k != cfg["control_issue"]]
            iid = row["id"]
            row["updated_at"] = "2026-12-18T11:40:00Z"
            original, writes = io.cli, []
            existing = len(io.runs[iid])
            home = self.home / f"{factory.__name__}-{position}-{after}"
            home.mkdir()

            def transport(*args, **kwargs):
                if args[:2] == ("issue", "timeline"):
                    return [dict(action="status_changed", issue_id=iid, created_at="2026-12-18T11:25:00Z",
                                 details={"from": "in_progress", "to": "in_review"})]
                if args[0] == "issue" and args[1] in ("update", "assign", "metadata", "status", "label"):
                    writes.append(args[1])
                    if len(writes) == position:
                        if after:
                            original(*args, **kwargs)
                        raise RuntimeError("simulated interruption")
                return original(*args, **kwargs)

            def reached():
                if not expected:
                    return row["status"] == "done"
                claim = json.loads(row["metadata"].get("mtw_native_claim", "{}"))
                return (row["assignee_id"] == expected and claim.get("state") == "assigned"
                        and claim.get("run_id") == io.runs[iid][-1]["id"])

            with patch.object(io, "cli", side_effect=transport):
                for _ in range(7 if position else 1):
                    io.issues[cfg["control_issue"]]["metadata"]["mtw_native_ci_heartbeat"] = nd.format_utc(io.now())
                    runner = nd.NativeDispatcher(cfg, mode="dev", io=io)
                    runner.runtime_home = home
                    try:
                        runner.run()
                    except RuntimeError as exc:
                        if str(exc) != "simulated interruption":
                            raise
                    if reached():
                        break
                    io.now_dt += timedelta(seconds=135)
            self.assertTrue(reached())
            self.assertEqual(len(io.runs[iid]) - existing, int(bool(expected)))
            self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(row))
            if position:
                self.assertGreaterEqual(len(writes), position)
            return writes

        for factory, expected in ((fx._finished_dev, "agent-review"), (fx._merge_ready, "agent-verify"),
                                  (fx._merged_issue, None)):
            for position, op in enumerate(exercise(factory, expected), 1):
                for after in (False, True):
                    with self.subTest(path=factory.__name__, position=position, op=op, after=after):
                        exercise(factory, expected, position, after)

    def test_creation_to_close_with_failed_start_ci_delay_and_lost_merge_ack(self):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        item = io.add_issue("bug", labels=["mtw:type:bug", nd.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                            metadata=dict(mtw_native_scope=io.scope))
        item.update(identifier="BMTX-79", created_at=io.now().isoformat())
        meta = item["metadata"]
        ctrl = io.issues["ctrl-1"]["metadata"]
        pr = dict(number=905, state="OPEN", isDraft=False, isCrossRepository=False, baseRefName="dev",
                  headRefName="fix/bmtx-79-login", headRefOid=fixtures.SHA_COMMIT,
                  mergeable="MERGEABLE", mergeStateStatus="CLEAN")
        ref = dict(sha=fixtures.SHA_BASE)
        io.gh_responses = {
            ("pr", "view", "905"): pr, ("pr", "checks", "905"): [],
            "git/ref/heads/dev": {"object": ref},
            "git/commits/" + fixtures.SHA_COMMIT: dict(sha=fixtures.SHA_COMMIT, tree=dict(sha=fixtures.SHA_TREE)),
            f"compare/{fixtures.SHA_BASE}...{fixtures.SHA_COMMIT}": dict(status="ahead"),
            "actions/runs": dict(total_count=0, workflow_runs=[]),
        }

        def tick(seconds=10):
            io.now_dt += timedelta(seconds=seconds)
            io.ap_runs["ap-dev"][0].update(status="running", task_id="dispatch", created_at=io.now().isoformat())
            d = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch")
            d.runtime_home = self.home
            d.require_live_trigger = True
            with patch.object(d, "_cleanup_after_merge"):
                result = dispatch_runtime.run_exclusive(d)
            self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item), result)
            self.assertNotIn("mtw_native_handoff", meta)
            return result

        def finish(role, stage, outcome):
            claim = json.loads(meta["mtw_native_claim"])
            self.assertEqual((claim["role"], claim["stage"]), (role, stage))
            self.assertEqual(claim["run_id"], io.runs["bug"][-1]["id"])
            io.runs["bug"][-1].update(status="completed", completed_at=io.now().isoformat())
            meta["mtw_result"] = claim["ticket"] + ":" + outcome
            return claim["ticket"]

        self.assertEqual(tick()["dispatched"], 1)
        io.runs["bug"][-1].update(status="failed", started_at=None, failure_reason="environment_prepare_failed",
                                  runtime_id="rt-1", completed_at=io.now().isoformat())
        self.assertEqual(tick()["dispatched"], 0)
        self.assertEqual(item["status"], "todo")
        self.assertEqual(tick(61)["dispatched"], 1)
        dev = finish("dev", None, "review")
        meta.update(mtw_candidate=f"{dev}:{fixtures.SHA_BASE}:{fixtures.SHA_BASE}:-:-:{fixtures.SHA_TREE}",
                    mtw_issue_workspace=json.dumps(dict(version=1, issue="bug", scope=io.scope,
                        path="/wt/bmtx-79-login", branch="mtw/bmtx-79-login", dev_runtime_id="rt-1",
                        daemon_id="daemon-1", state="ready")))
        self.assertEqual(tick()["dispatched"], 1)
        review = finish("review", "mtw:review:pending", "approved")
        meta["mtw_reviewed"] = meta["mtw_review_input"] = review + ":" + meta["mtw_candidate"]
        self.assertEqual(tick()["dispatched"], 1)
        verify = finish("verify", "mtw:verify:stage-1", "tested")
        meta["mtw_tested"] = verify + ":" + meta["mtw_reviewed"]
        self.assertEqual(tick()["dispatched"], 1)
        delivery = finish("verify", "mtw:verify:deliver", "published")
        meta.update(mtw_pr="905", mtw_remote=pr["headRefName"],
                    mtw_delivery=f"{delivery}:{verify}:{fixtures.SHA_COMMIT}",
                    mtw_published=f"{delivery}:905:{fixtures.SHA_COMMIT}:" + meta["mtw_tested"])
        self.assertEqual(tick()["waiting"], 1)
        self.assertNotIn(nd.MERGE_SLOT_KEY, ctrl)
        io.gh_responses["pr", "checks", "905"] = [dict(name="Skill validation", state="SUCCESS")]
        self.assertEqual(tick()["dispatched"], 1)
        merge = finish("verify", "mtw:verify:ci", "human")
        self.assertEqual(json.loads(ctrl[nd.MERGE_SLOT_KEY])["ticket"], merge)
        meta.update(mtw_merge_request=f"{merge}|905|{fixtures.SHA_COMMIT}|{fixtures.SHA_BASE}",
                    mtw_human_action=merge + ":merge")
        pr.update(state="MERGED", mergeCommit={"oid": fixtures.SHA_COMMIT})
        ref["sha"] = fixtures.SHA_COMMIT
        self.assertEqual(tick()["closed"], 1)
        self.assertNotIn(nd.MERGE_SLOT_KEY, ctrl)
        self.assertEqual(item["status"], "done")
        self.assertEqual(tick()["dispatched"], 0)
        self.assertEqual(len(io.runs["bug"]), 6)
        self.assertFalse(any(c[:2] == ("pr", "merge") for c in io.gh_calls))
        stats = dispatch_metrics.progress(self.home, io.scope, cfg["control_issue"], io.now())["current"]
        self.assertEqual((stats["issues"], stats["completed"], stats["human"]), (1, 1, 0))
        self.assertEqual(stats["retries"]["success_pct"], 100)
        self.assertEqual(stats["cycle_seconds"]["median"], 141)

    def test_comment_recovery_requires_exact_unmodified_root_from_the_same_active_run(self):
        for change in ("ok", "other_run", "other_agent", "edited", "partial", "reply", "duplicate", "moved"):
            with self.subTest(change=change):
                fx = intake.UnifiedIntakeHandoffTest()
                fx.setUp()
                ticket = fx._start_qa_session()
                iid = "qa-sess-1"
                comment = Path(self.home) / "report.md"
                comment.write_text("first\nsecond", encoding="utf-8")
                item = fx.cli.issues[iid]

                def lost(*args, **kwargs):
                    result = fx.cli(*args, **kwargs)
                    if args[:3] == ("issue", "comment", "add"):
                        result.update(issue_id=iid, author_type="agent", author_id="qa-1", source_task_id="run-qa-1",
                                      revision=1, content="first\r\nsecond")
                        if change == "duplicate":
                            fx.cli.comments[iid].append(dict(result, id="duplicate"))
                        if change == "moved":
                            item["assignee_id"] = "another"
                        result.update(dict(other_run=dict(source_task_id="other"), other_agent=dict(author_id="other"),
                                           edited=dict(revision=2), partial=dict(content_truncated=True),
                                           reply=dict(parent_id="other")).get(change, {}))
                        raise RuntimeError("unexpected EOF")
                    return result

                def submit():
                    return dispatch_runtime.worker_submit(lost, iid, ticket, "qa", "qa-1", "retry", comment_file=comment)

                if change == "ok":
                    self.assertTrue(submit()["comment_posted"])
                    self.assertEqual(item["metadata"]["mtw_result"], ticket + ":retry")
                else:
                    with self.assertRaises((ValueError, RuntimeError)):
                        submit()
                    self.assertNotIn("mtw_result", item["metadata"])
                    self.assertNotIn("mtw_submit_comment", item["metadata"])
                self.assertEqual(len(fx.cli.comments[iid]), 2 if change == "duplicate" else 1)

    def test_intake_lost_receipt_and_result_responses_do_not_repost_or_replace_receipt(self):
        for fault in ("lost", "interrupted"):
            _, cli, item = self._testcase()
            meta = item["metadata"]
            rows = json.loads(meta.pop("mtw_intake_receipt"))["results"]
            del meta["mtw_result"]
            cli.runs["tc"][0]["status"] = "running"
            events = []

            def transport(*args, **kwargs):
                if args[:3] == ("issue", "metadata", "set"):
                    key = args[5]
                    events.append(key)
                    if key == "mtw_result" and fault == "interrupted" and events.count(key) == 1:
                        raise RuntimeError("not applied")
                    cli(*args, **kwargs)
                    raise subprocess.TimeoutExpired("multica", 60)
                return cli(*args, **kwargs)

            def finish(data):
                return intake_handoff.finalize_handoff(transport, project=cli.project, scope=cli.scope,
                    issue_id="tc", ticket=self.ticket, agent="issue-1", results=data, wake=False)

            if fault == "interrupted":
                with self.assertRaises(RuntimeError):
                    finish(rows)
                with self.assertRaisesRegex(ValueError, "Conflicting receipt"):
                    finish([dict(rows[0], issue_id="other")])
            self.assertEqual(finish(rows)["status"], "done")
            self.assertEqual(len(cli.comments["tc"]), 1)
            self.assertEqual(events.count("mtw_intake_receipt"), 1)
            self.assertEqual(meta["mtw_result"], self.ticket + ":done")

    def test_new_run_binding_requires_one_unambiguous_chain(self):
        for change in ("extra", "unrelated", "retry", "duplicate", "reassigned"):
            with self.subTest(change=change):
                cfg = fixtures.make_config()
                io = fixtures.FakeIO(cfg)
                item = io.add_issue("dev", labels=["mtw:type:bug", nd.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                                    metadata=dict(mtw_native_scope=io.scope))
                old = io.cli

                def assigned(*args, **kwargs):
                    reply = old(*args, **kwargs)
                    if args[:3] == ("issue", "assign", "dev"):
                        first, = io.runs["dev"]
                        if change == "reassigned":
                            item["assignee_id"] = "other"
                            raise TimeoutError("response lost")
                        if change == "extra":
                            io.runs["dev"].append(dict(first, id="unrelated", agent_id="other"))
                        elif change == "unrelated":
                            first["attribution"] = {"retry_of_task_id": "foreign"}
                        elif change == "duplicate":
                            io.runs["dev"].append(dict(first))
                        else:
                            first["status"] = "failed"
                            io.runs["dev"].append(dict(first, id="retry", status="running",
                                                       attribution={"retry_of_task_id": first["id"]}))
                    return reply

                with patch.object(io, "cli", side_effect=assigned):
                    d = nd.NativeDispatcher(cfg, mode="dev", io=io)
                    if change == "reassigned":
                        with self.assertRaises(TimeoutError):
                            d.run()
                    else:
                        d.run()
                claim = json.loads(item["metadata"]["mtw_native_claim"])
                if change == "retry":
                    self.assertEqual(claim["run_id"], "retry")
                    self.assertEqual(claim["prior_run_ids"], [io.runs["dev"][0]["id"]])
                else:
                    self.assertEqual(claim["state"], "prepared")
                    self.assertIsNone(claim["run_id"])

    def _testcase(self, after="human", bug_status="done"):
        d, cli, _ = intake.UnifiedTwoStepDispatchAndVerifyTest()._make_dispatcher("dev")
        d.runtime_home = self.home
        d._autopilots = {"dev": dict(id="ap-dev")}
        prior = "100.n.testcase.tc-1"
        ticket = self.ticket
        reqs = json.dumps(dict(version=1, ticket=prior, source="testcasebot",
                               items=[dict(id="d", kind="bug", title="bug", comment_id="c")]))
        receipt = json.dumps(dict(version=1, ticket=ticket, results=[
            dict(draft_id="d", issue_id="bug", status="duplicate")]))
        claim = json.dumps(dict(ticket=ticket, previous_ticket=prior, input=reqs, stage=nd.INTAKE_STAGE,
                                role="issue", agent="issue-1", state="assigned", run_id="r", prior_run_ids=[]))
        meta = dict(mtw_native_scope=d.scope, mtw_native_claim=claim, mtw_ticket=ticket,
                    mtw_consumed=prior, mtw_intake_after=after, mtw_intake_receipt=receipt,
                    mtw_intake_requests=reqs, mtw_result=ticket + ":done")
        if after == "review":
            meta.update(mtw_candidate=f"{prior}:{fixtures.SHA_BASE}:{fixtures.SHA_BASE}:-:-:{fixtures.SHA_TREE}")
        cli.add_issue("bug", title="bug", status=bug_status, creator_id="issue-1",
                      labels=["mtw:type:bug", "mtw:source:issuebot"], meta=dict(mtw_native_scope=d.scope))
        row = cli.add_issue("tc", title="test", status="in_review", creator_id="issue-1", assignee="issue-1",
                            labels=[nd.TESTCASE_LABEL, nd.INTAKE_STAGE, nd.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                            meta=meta)
        cli.runs["tc"].append(dict(id="r", status="completed", agent_id="issue-1"))
        return d, cli, row

    def settle(self, d, cli):
        d.writes = 0
        d._inspect_pools()
        d._run_dev_lane([cli("issue", "get", "tc")])

    def test_resolved_duplicate_resumes_now_but_a_reopened_bug_still_blocks(self):
        for reopened in (False, True):
            d, cli, row = self._testcase()
            old = d._claim_and_assign

            def assign(*args, **kwargs):
                if reopened:
                    cli.issues["bug"]["status"] = "todo"
                return old(*args, **kwargs)

            with patch.object(d, "_claim_and_assign", side_effect=assign):
                self.settle(d, cli)
            self.assertIn(th.WAIT, row["metadata"])
            self.assertEqual(row["assignee_id"], None if reopened else "tc-1")
            self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(row))

    def test_intake_interruption_cannot_erase_the_only_receipt_or_charge_a_second_run(self):
        for after in ("human", "review"):
            for step in ("mtw_consumed", "mtw_intake_after", "mtw_intake_requests", "mtw_intake_receipt"):
                with self.subTest(after=after, step=step):
                    d, cli, row = self._testcase(after)
                    method = "_set_meta" if step == "mtw_consumed" else "_delete_meta"
                    old = getattr(d, method)

                    def interrupt(iid, key, *args, **kwargs):
                        if key == step:
                            raise TimeoutError("interrupted")
                        return old(iid, key, *args, **kwargs)

                    with patch.object(d, method, side_effect=interrupt), self.assertRaises(TimeoutError):
                        self.settle(d, cli)
                    meta = row["metadata"]
                    if step == "mtw_consumed":
                        self.assertIn("mtw_intake_receipt", meta)
                    self.settle(d, cli)
                    self.settle(d, cli)
                    self.assertEqual(meta["mtw_consumed"], self.ticket)
                    self.assertEqual(row["assignee_id"], "rev-1" if after == "review" else "tc-1")
                    self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(row))
                    self.assertNotIn("mtw_native_handoff", meta)
                    self.assertNotIn("mtw_intake_receipt", meta)
                    self.assertEqual(len(cli.runs["tc"]), 2)

    def test_modified_receipt_after_consumption_stops_cleanup(self):
        d, cli, row = self._testcase("review")
        with patch.object(d, "_delete_meta", side_effect=TimeoutError("lost")), self.assertRaises(TimeoutError):
            self.settle(d, cli)
        meta = row["metadata"]
        self.assertEqual(meta["mtw_consumed"], self.ticket)
        meta["mtw_intake_receipt"] = "changed"
        self.settle(d, cli)
        self.assertEqual(row["assignee_id"], "issue-1")
        self.assertEqual(meta["mtw_intake_receipt"], "changed")
        self.assertIn("mtw_native_handoff", meta)
        self.assertEqual(len(cli.runs["tc"]), 1)

    def test_delivery_retains_tested_chain_until_consumed_then_recovers_once(self):
        for key in ("mtw_consumed", "mtw_tested", "mtw_delivery"):
            with self.subTest(key=key):
                cfg, io = fixtures.NativeDispatchTests()._merged_issue()
                row = io.issues["bug-same-tree"]
                row["identifier"] = "BMTX-79"
                row.update(assignee_id="agent-verify", assignee_type="agent")
                row["labels"] = [l for l in row["labels"] if l["name"] != "mtw:verify:ci"]
                row["labels"].append({"id": "lbl-mtw:verify:deliver", "name": "mtw:verify:deliver"})
                meta = row["metadata"]
                ticket, _, commit, tested = meta["mtw_published"].split(":", 3)
                meta.update(mtw_result=ticket + ":published", mtw_ticket=ticket, mtw_tested=tested,
                            mtw_delivery=f"{ticket}:{tested.split(':')[0]}:{commit}", mtw_remote="fix/bmtx-79-login",
                            mtw_native_claim=json.dumps(dict(ticket=ticket, role="verify", state="assigned",
                                agent="agent-verify", stage="mtw:verify:deliver", input=tested, run_id="r")),
                            mtw_issue_workspace=json.dumps(dict(issue=row["id"], path="/work/bmtx-79-login",
                                                                branch="mtw/bmtx-79-login")))
                io.gh_responses["pr", "view", "905"]["headRefName"] = meta["mtw_remote"]
                io.runs[row["id"]] = [dict(id="r", agent_id="agent-verify", status="completed")]
                d = nd.NativeDispatcher(cfg, mode="dev", io=io)
                method = "_set_meta" if key == "mtw_consumed" else "_delete_meta"
                old = getattr(d, method)

                def interrupt(iid, field, *args, **kwargs):
                    if field == key:
                        raise TimeoutError("interrupted")
                    return old(iid, field, *args, **kwargs)

                with patch.object(d, method, side_effect=interrupt), self.assertRaises(TimeoutError):
                    d.run()
                if key == "mtw_consumed":
                    self.assertEqual(meta["mtw_tested"], tested)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["closed"], 1)
                self.assertEqual(row["status"], "done")
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(row))
                self.assertNotIn("mtw_tested", meta)
                self.assertEqual(len(io.runs[row["id"]]), 1)
