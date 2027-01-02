import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fx
import test_project_rsi as fixtures
import general_control
import native_dispatch as nd
import project_rsi as rsi
import project_rsi_cases as cases
import queue_drain
import rsi_queue as queue


class RsiFirst(unittest.TestCase):
    def setUp(self):
        cfg, self.io, self.item = fx.NativeDispatchTests()._finished_dev()
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = dict(cfg, workflow_version=nd.WORKFLOW_VERSION, embedded=cfg)
        (self.home / "native.json").write_text(json.dumps(self.state))
        self.io.runs["feature"][0].update(issue_id="feature", workspace_id=cfg["workspace"],
                                         created_at=self.io.now().isoformat())
        self.meta = self.item["metadata"]
        self.ticket = self.meta["mtw_ticket"]
        self.meta["mtw_result"] = self.ticket + ":human"
        self.item["workspace_id"] = cfg["workspace"]
        self.alert = Mock()
        self.alert.notify.return_value = dict(status="sent")
        self.d = nd.NativeDispatcher(cfg, mode="dev", io=self.io, notifier=self.alert)
        self.d.require_live_trigger = True
        self.d.runtime_home = self.home
        self.d._rsi_available = True

    def stop(self, reason="worker_reported_human:dev"):
        self.d._escalate_human(self.item, reason, ticket=self.ticket, consume=True)

    def test_technical_stop_is_immediately_visible_to_rsi_but_not_workers_or_feishu(self):
        self.stop()
        self.assertIsNone(self.item["assignee_id"])
        self.assertNotIn(queue.HUMAN, nd.issue_labels(self.item))
        self.assertFalse(self.io.comments)
        self.assertEqual(self.item["status"], "in_progress")
        self.assertNotIn(nd.NOTICE_KEY, self.meta)
        self.assertEqual(queue.pending(self.item)["run"], "dev-run")
        self.assertFalse(self.d._is_dev_lane_issue(self.item))
        self.assertEqual(queue_drain.reason(self.item, set(), self.io.now(), control={}), "rsi_pending")
        detail = rsi.inspect_issue(self.item, self.io.runs["feature"], self.io.now())
        self.assertEqual(detail["cause"], "worker_reported_human")
        old = dict(self.item, id="old", identifier="OLD", labels=[dict(name=queue.HUMAN)], metadata={})
        report = dict(issues=[dict(issue="OLD", cause="manual"), detail])
        self.assertEqual(cases.choose([old, self.item], report, dict(cases={}), self.io.now())[0], self.item)
        self.assertTrue(cases.fingerprint(self.item))
        self.alert.notify.assert_not_called()

    def test_decision_and_missing_rsi_follow_normal_handoff(self):
        self.meta["mtw_human_action"] = self.ticket + ":decision"
        self.stop()
        self.assertNotIn(queue.PENDING, self.meta)
        self.assertEqual(self.item["assignee_id"], self.d.tech_lead)
        self.assertEqual(self.item["status"], "blocked")
        self.assertEqual(self.alert.notify.call_args.kwargs["route"], "decision")

    def test_qa_environment_routes_to_rsi_while_access_still_requests_consent(self):
        import test_qa_paths as qa
        for action in ("environment", "access"):
            with self.subTest(action=action):
                io = qa.catalog([qa.path()])
                qa.dispatch(io)
                item, = qa.sessions(io)
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                meta.update(mtw_result=ticket + ":human", mtw_qa_action=ticket + ":" + action)
                io.runs[item["id"]][0].update(status="completed", created_at=io.now().isoformat(),
                                             issue_id=item["id"], workspace_id=io.config["workspace"])
                alert = Mock()
                alert.notify.return_value = dict(status="sent")
                d = nd.NativeDispatcher(io.config, mode="qa", io=io, notifier=alert)
                d.require_live_trigger = True
                d.runtime_home = self.home
                d._rsi_available = True
                d._escalate_human(item, "qa_reported_human", ticket=ticket, consume=True)
                if action == "environment":
                    self.assertTrue(queue.pending(item))
                    self.assertFalse(rsi.human_decision(meta))
                    self.assertNotIn(queue.HUMAN, nd.issue_labels(item))
                    self.assertIsNone(item["assignee_id"])
                    alert.notify.assert_not_called()
                else:
                    self.assertNotIn(queue.PENDING, meta)
                    self.assertTrue(rsi.human_decision(meta))
                    self.assertIn(queue.HUMAN, nd.issue_labels(item))
                    self.assertEqual(alert.notify.call_args.kwargs["route"], "access")

    def test_no_binding_does_not_strand_issue(self):
        del self.d._rsi_available
        self.stop()
        self.assertNotIn(queue.PENDING, self.meta)
        self.assertIn(queue.HUMAN, nd.issue_labels(self.item))

    def test_technical_queue_does_not_need_the_larger_human_comment_budget(self):
        self.d.write_limit = self.d.writes + 3
        self.stop()
        self.assertEqual(self.d.writes, self.d.write_limit)
        self.assertIsNotNone(queue.pending(self.item))
        self.assertNotIn(queue.HUMAN, nd.issue_labels(self.item))
        self.assertFalse(self.io.comments)
        self.alert.notify.assert_not_called()

    def test_drain_keeps_technical_stop_until_rsi_can_finish(self):
        ctrl = self.io.issues["ctrl-1"]["metadata"]
        window = dict(state="armed", mode="drain", origin="schedule", issue_ids=["feature"])
        ctrl[nd.WORK_WINDOW_KEY] = nd.encode_work_window(window)
        self.d._verify_control()
        self.stop()
        self.assertTrue(queue.pending(self.item))
        self.alert.notify.assert_not_called()
        self.assertTrue(self.d._intake_closed())
        self.assertFalse(queue.allowed(self.d, "outside"))
        self.assertFalse(self.d._is_dev_lane_issue(self.item))
        def progress():
            return queue_drain.progress(window, self.io.issues, ctrl, set(), self.io.now(),
                                        rsi_waiting=queue.drain_waiting(self.d, window, self.io.issues))
        self.assertEqual(progress()["remaining"], [self.item["identifier"]])
        with patch.object(self.d, "_rsi_available", False):
            self.assertTrue(progress()["ready"])
        case = dict(issue="feature", fingerprint=cases.fingerprint(self.item), at=1, status="waiting",
                    report=dict(action="patch"), analysis_run="rsi")
        with patch.object(cases, "journal", return_value=dict(cases={"k": case})):
            self.assertFalse(progress()["ready"])
            case.update(status="diagnosed", application="diagnosis_recorded", report=dict(action="wait"))
            self.assertTrue(progress()["ready"])
            case.update(application="requires_decision", report=dict(action="needs_human"))
            self.assertFalse(progress()["ready"])
            queue.reconcile(self.d, [self.item])
        self.assertIn(queue.HUMAN, nd.issue_labels(self.item))
        self.assertEqual(progress()["deferred"], {self.item["identifier"]: "need_human"})

    def test_manual_drain_admits_snapshot_rsi_but_fence_still_holds(self):
        window = dict(state="armed", mode="drain", origin="manual", issue_ids=["feature"])
        self.d._control_meta[nd.WORK_WINDOW_KEY] = nd.encode_work_window(window)
        self.assertTrue(queue.allowed(self.d, "feature"))
        self.assertFalse(queue.allowed(self.d, "outside"))
        for change in (dict(state="paused"), dict(issue_ids=["other"])):
            window = dict(state="armed", mode="drain", origin="schedule", issue_ids=["feature"])
            window.update(change)
            self.d._control_meta[nd.WORK_WINDOW_KEY] = nd.encode_work_window(window)
            self.assertFalse(queue.allowed(self.d, "feature"))
        self.d._control_meta[queue_drain.CLOSING_KEY] = "closing"
        self.assertFalse(queue.allowed(self.d, "feature"))

    def test_exhaustion_passes_post_write_snapshot_to_queue(self):
        self.meta.update(mtw_native_retries="2", mtw_result=self.ticket + ":retry")
        self.d._handle_terminal_without_result(copy.deepcopy(self.item), json.loads(self.meta["mtw_native_claim"]),
                                               self.io.runs["feature"][0])
        self.assertEqual(self.meta["mtw_native_retries"], "3")
        self.assertEqual(queue.pending(self.item)["reason"], "infrastructure_retry_exhausted:dev-run")
        self.assertNotIn(queue.HUMAN, nd.issue_labels(self.item))
        self.assertIsNone(self.item["assignee_id"])
        self.alert.notify.assert_not_called()

    def test_deployed_workflow_patch_cannot_grant_another_rejected_review(self):
        self.ticket = "200.rev.review.agent-review"
        claim = dict(ticket=self.ticket, role="review", stage="mtw:review:pending", agent="agent-review",
                     input=self.meta["mtw_candidate"], state="assigned", run_id="review-run")
        self.item.update(status="in_review", assignee_id="agent-review", revision=3)
        self.item["labels"] = [dict(name=n) for n in (
            "mtw:type:feature", "mtw:source:issuebot", "mtw:review:pending", "mtw:attempt:2")]
        self.meta.update(mtw_ticket=self.ticket, mtw_result=self.ticket + ":reject",
                         mtw_native_claim=json.dumps(claim), mtw_native_retries="0")
        run = dict(self.io.runs["feature"][0], id="review-run", agent_id="agent-review")
        self.io.runs["feature"] = [run]
        self.d._process_dev_handoff(self.item, claim, run)
        self.assertEqual(queue.pending(self.item)["reason"], "transition_human:review:reject")

        key, version = "b" * 32, "a" * 24
        case = dict(issue="feature", at=10, analysis_run="rsi", status="patch_pending",
                    report=dict(action="patch"), verified_release=version,
                    fingerprint=cases.fingerprint(self.item), packet=dict(facts=dict(self.meta)))
        root = cases.case_dir(self.home, key)
        root.mkdir(parents=True)
        cases.save(root / "patch-receipt.json", dict(status="deployed", release=version, verified_release=version))
        cases.save(self.home / cases.JOURNAL, dict(scope=self.d.scope, cases={key: case}))

        def api(*args):
            if args[:2] == ("agent", "get"):
                return dict(id=args[2], instructions=f"/releases/{version}/scripts/worker.py")
            return self.io.cli(*args)

        with patch.object(rsi, "control", return_value=({}, None)):
            cases.apply_report(self.home, self.state, {}, api, key, case, {}, self.io.now(), lambda: None)
        self.assertEqual((case["status"], case["application"]), ("applied", "deployed"))
        self.assertFalse(case.get("resumed"))
        cases.save(self.home / cases.JOURNAL, dict(scope=self.d.scope, cases={key: case}))
        queue.reconcile(self.d, [self.item])
        self.assertNotIn(queue.PENDING, self.meta)
        self.assertIn(queue.HUMAN, nd.issue_labels(self.item))
        self.assertEqual(self.item["assignee_id"], self.d.tech_lead)
        self.assertEqual(self.meta["mtw_result"], self.ticket + ":reject")
        self.assertNotIn("mtw_attempt_grant", self.meta)

    def test_no_promotion_for_stale_pending_or_unsuccessful_case(self):
        self.stop()
        fp = cases.fingerprint(self.item)
        report = dict(issue="feature", at=10, status="diagnosed", application="requires_decision",
                      report=dict(action="needs_human"), fingerprint=fp, analysis_run="rsi-1")
        with patch.object(cases, "journal", return_value=dict(cases={"case": report})):
            for overrides in (dict(status="running"), dict(fingerprint="other"), dict(analysis_run=None),
                              dict(report=dict(action="wait")), dict(resumed=True), dict(application="repair_pending")):
                with patch.dict(report, overrides):
                    queue.reconcile(self.d, [self.item])
                    self.assertTrue(queue.pending(self.item))
                    self.assertIsNone(self.item["assignee_id"])
            queue.reconcile(self.d, [self.item])
            self.assertEqual(self.item["assignee_id"], self.d.tech_lead)
            self.assertIn(queue.HUMAN, nd.issue_labels(self.item))
            self.assertEqual(self.item["status"], "blocked")
            self.assertNotIn(queue.PENDING, self.meta)
            queue.reconcile(self.d, [self.item])
            self.assertEqual(sum(cmd[:2] == ("issue", "assign") for cmd in self.io.calls), 2)

    def test_rsi_promotion_to_human_uses_creator_and_retires_pending(self):
        self.item["labels"].append(dict(name=nd.CREATOR_ROUTE_LABEL))
        self.meta["mtw_manual_intake"] = json.dumps(dict(
            version=1, scope=self.d.scope, agent=self.item["creator_id"], run="chat", owner="sender"))
        self.stop()
        report = dict(issue="feature", at=10, status="diagnosed", application="requires_decision",
                      report=dict(action="needs_human"), fingerprint=cases.fingerprint(self.item), analysis_run="rsi-1")
        with patch.object(cases, "journal", return_value=dict(cases={"case": report})):
            queue.reconcile(self.d, [self.item])
        self.assertEqual(self.item["assignee_id"], "sender")
        self.assertIn(queue.HUMAN, nd.issue_labels(self.item))
        self.assertEqual(len(self.io.comments[self.item["id"]]), 1)
        self.assertNotIn(queue.PENDING, self.meta)

    def test_interrupted_promotion_requires_original_verified_decision_at_every_resume(self):
        original, history = copy.deepcopy(self.item), copy.deepcopy(self.io.runs["feature"])
        for step in ("notice", "label", "status", "assignment", "retire"):
            with self.subTest(step=step):
                self.io.runs["feature"] = copy.deepcopy(history)
                self.item = self.io.issues["feature"] = copy.deepcopy(original)
                self.meta = self.item["metadata"]
                self.d.writes = 0
                self.io.calls.clear()
                self.io.comments.clear()
                self.stop()
                evidence = dict(issue="feature", at=10, status="diagnosed", application="requires_decision",
                                report=dict(action="needs_human"), fingerprint=cases.fingerprint(self.item), analysis_run="r")
                api = self.io.cli

                def interrupt(*args, **kw):
                    if step == "retire" and args[:3] == ("issue", "metadata", "delete") and queue.PENDING in args:
                        raise RuntimeError("interrupted")
                    result = api(*args, **kw)
                    if ((step == "notice" and args[:3] == ("issue", "metadata", "set") and nd.NOTICE_KEY in args)
                            or (step == "label" and args[:3] == ("issue", "label", "add"))
                            or (step == "status" and args[:2] == ("issue", "status"))
                            or (step == "assignment" and args[:2] == ("issue", "assign"))):
                        raise RuntimeError("response lost")
                    return result

                with patch.object(cases, "journal", return_value=dict(cases={"c": evidence})):
                    with patch.object(self.io, "cli", side_effect=interrupt):
                        queue.reconcile(self.d, [self.item])
                    self.assertIn(queue.PENDING, self.meta)
                    before = copy.deepcopy(self.item)
                    with patch.dict(evidence, application="diagnosis_recorded"):
                        self.d._retry_interventions([self.item])
                        queue.reconcile(self.d, [self.item])
                        self.assertEqual(self.item, before)
                    with patch.dict(self.meta, mtw_human_action=self.ticket + ":access"):
                        queue.reconcile(self.d, [self.item])
                        self.assertIn(queue.PENDING, self.meta)
                    queue.reconcile(self.d, [self.item])
                    queue.reconcile(self.d, [self.item])
                self.assertNotIn(queue.PENDING, self.meta)
                self.assertIn(queue.HUMAN, nd.issue_labels(self.item))
                self.assertEqual(self.item["status"], "blocked")
                self.assertEqual(self.item["assignee_id"], self.d.tech_lead)
                self.assertEqual(sum(c[:2] == ("issue", "assign") and "--no-start" in c for c in self.io.calls), 1)
                self.assertEqual(len(self.io.comments["feature"]), 1)
                self.assertIn("人工操作", next(iter(self.io.comments["feature"].values()))["content"])

    def test_requested_recheck_obeys_fifteen_minute_boundary_and_automatic_budget(self):
        self.stop()
        now = self.io.now()
        report = dict(issues=[dict(issue=self.item["identifier"], cause="worker_reported_human")])
        case = dict(issue=self.item["id"], at=int(now.timestamp()) - 899, fingerprint=cases.fingerprint(self.item),
                    status="diagnosed", report=dict(action="wait", next_check_minutes=15))
        data = dict(cases={"c": case})
        self.assertIsNone(cases.choose([self.item], report, data, now))
        case["at"] -= 1
        self.assertEqual(cases.choose([self.item], report, data, now)[0], self.item)
        case["report"]["next_check_minutes"] = 180
        self.assertIsNone(cases.choose([self.item], report, data, now))
        case["report"]["next_check_minutes"] = 15
        for n in range(1, cases.MAX_AUTO_ROUNDS):
            data["cases"][str(n)] = dict(case, at=case["at"] - n*3600)
        self.assertIsNone(cases.choose([self.item], report, data, now))

    def test_interrupted_ticket_is_consumed_once_and_cannot_steal_a_new_owner(self):
        original = self.d._set_meta
        def fail(iid, key, value):
            if key == "mtw_consumed":
                raise RuntimeError("interrupted")
            return original(iid, key, value)
        with patch.object(self.d, "_set_meta", side_effect=fail), self.assertRaises(RuntimeError):
            self.stop()
        self.assertIsNone(queue.pending(self.item))
        self.assertFalse(self.d._is_dev_lane_issue(self.item))
        with patch.dict(self.item, assignee_id="member"):
            queue.reconcile(self.d, [self.item])
            self.assertNotIn("mtw_consumed", self.meta)
        queue.reconcile(self.d, [self.item])
        self.assertEqual(self.meta["mtw_consumed"], self.ticket)
        self.assertIsNone(self.item["assignee_id"])
        self.alert.notify.assert_not_called()

    def test_automatic_recovery_runs_before_reasoning_even_when_usage_is_unavailable(self):
        f = fixtures.ProjectRSI()
        f.setUp()
        self.addCleanup(f.doCleanups)
        item = f.issue
        item.update(assignee_id=None, assignee_type=None, created_at=f.at(-2))
        item["labels"] = item["labels"][:1]
        m = item["metadata"]
        m.pop("mtw_pending_human_notice")
        m["mtw_native_claim"] = json.dumps(dict(json.loads(m["mtw_native_claim"]), state="assigned"))
        m[queue.PENDING] = json.dumps(dict(id="a" * 32, run="run", owner="qa", issue="i", scope=f.scope,
                                           ticket=f.ticket, reason="infrastructure_retry_exhausted:run", consume=True))
        def api(*args):
            if args[:2] == ("issue", "usage"):
                raise RuntimeError("meter unavailable")
            if args[:3] == ("issue", "metadata", "delete"):
                self.assertEqual(args[5], queue.PENDING)
                del m[queue.PENDING]
                return
            return f.api(*args)
        with self.assertRaises(ValueError):
            general_control.unblock_plan(f.state, api, item, "dispatch", None)
        with patch.object(rsi, "samples", return_value=[(f.now, 10, 0, 0)]):
            report = rsi.scan(f.home, f.state, api, f.now, scheduled=True, authorize=lambda: None)
        self.assertTrue(report["issues"][0]["usage_unavailable"])
        self.assertEqual(report["actions"][0]["kind"], "reopen")
        self.assertNotIn(queue.PENDING, m)
        self.assertEqual(item["status"], "todo")
        self.assertIsNone(item["assignee_id"])
