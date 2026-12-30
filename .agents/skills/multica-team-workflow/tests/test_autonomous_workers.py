"""Worker replacement, cooldown and verified deployment handoffs, using offline transports."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import dispatch_runtime
import native_dispatch as nd
import test_native_dispatch as fx
import test_qa_paths as qa


class WorkerContinuity(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def runner(self, io, mode="dev"):
        runner = nd.NativeDispatcher(io.config, mode=mode, io=io)
        runner.runtime_home = self.home
        return runner

    def test_workspace_keeps_machine_and_directory_when_a_runtime_disappears(self):
        for change in ("same", "other", "conflict", "unknown", "other_root", "other_issue"):
            with self.subTest(change=change):
                _, io, item = fx.NativeDispatchTests()._finished_dev()
                record = dict(version=1, scope=io.scope, issue=item["id"], state="ready", daemon_id="daemon-1",
                              dev_runtime_id="retired", path="/wt/feature")
                if change == "other":
                    record["daemon_id"] = "daemon-2"
                if change == "conflict":
                    record.update(daemon_id="daemon-2", dev_runtime_id="rt-1")
                if change == "unknown":
                    record.pop("daemon_id")
                if change == "other_root":
                    record["path"] = "/elsewhere/feature"
                if change == "other_issue":
                    record["issue"] = "other"
                item["metadata"]["mtw_issue_workspace"] = json.dumps(record)
                report = self.runner(io).run()
                self.assertEqual(report["dispatched"], int(change == "same"))
                self.assertEqual(item["assignee_id"], "agent-review" if change == "same" else None)
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))

    def test_expired_runtime_failure_does_not_freeze_replacement(self):
        cfg, io, item = fx.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        meta.pop("mtw_result")
        io.runs["feature"][0].update(status="failed", runtime_id="retired", failure_reason="environment_prepare_failed")
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        self.assertEqual(meta["mtw_consumed"], ticket)
        self.assertNotIn("mtw_cooldown.agent-dev", io.issues[cfg["control_issue"]]["metadata"])
        self.assertEqual(meta["mtw_native_retries"], "1")

    def test_infrastructure_failure_does_not_shorten_quota_cooldown(self):
        cfg, io, item = fx.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":retry"
        holds = io.issues[cfg["control_issue"]]["metadata"]
        prior = json.dumps(dict(runtime_id="rt-1", reason="quota", until=int(io.now().timestamp()) + 3600))
        holds["mtw_cooldown.agent-dev"] = prior
        self.assertEqual(self.runner(io).run()["dispatched"], 0)
        self.assertEqual(holds["mtw_cooldown.agent-dev"], prior)

    def test_late_cooldown_or_repair_and_late_finished_run_stop_a_prepared_ticket(self):
        for change in ("cooldown", "retired", "expired", "repair", "queue", "workspace", "late_run"):
            with self.subTest(change=change):
                cfg, io, item = fx.NativeDispatchTests()._finished_dev()
                meta = item["metadata"]
                control = io.issues[cfg["control_issue"]]["metadata"]
                runner = self.runner(io)
                original = runner._set_meta

                def intervene(iid, name, value, **kwargs):
                    result = original(iid, name, value, **kwargs)
                    if iid == "feature" and name == "mtw_ticket":
                        if change == "repair":
                            meta["mtw_rsi_project_repair"] = "new"
                        elif change == "queue":
                            meta["mtw_rsi_pending"] = "new"
                        elif change == "workspace":
                            meta["mtw_issue_workspace"] = "new"
                        elif change == "late_run":
                            io.runs[iid].append(dict(id="late", status="completed", agent_id="agent-dev"))
                        else:
                            delay = -60 if change == "expired" else 3600
                            hold = dict(until=int(io.now().timestamp()) + delay,
                                        runtime_id="old-node" if change == "retired" else "rt-1")
                            control["mtw_cooldown.agent-review"] = json.dumps(hold)
                    return result

                with patch.object(runner, "_set_meta", side_effect=intervene):
                    report = runner.run()
                expected = change in ("retired", "expired")
                self.assertEqual(report["dispatched"], int(expected))
                self.assertEqual(item["assignee_id"], "agent-review" if expected else None)
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))

    def test_explicit_provider_limit_is_quota_even_without_an_error_log(self):
        _, io, item = fx.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        meta["mtw_result"] = ticket + ":provider_limit"
        self.runner(io).run()
        self.assertEqual(item["status"], "todo")
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertNotIn("mtw_native_retries", meta)
        cd = json.loads(io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])
        self.assertEqual(cd["reason"], "quota")

    def test_ticket_bound_consent_survives_quota_and_missing_result(self):
        for role, action in (("dev", "access"), ("dev", "decision"), ("qa", "billing"), ("qa", "identity")):
            for outcome in ("human", None):
                with self.subTest(role=role, action=action, outcome=outcome):
                    if role == "dev":
                        _, io, item = fx.NativeDispatchTests()._finished_dev()
                    else:
                        io = qa.catalog([qa.path()])
                        qa.dispatch(io)
                        item, = qa.sessions(io)
                    meta = item["metadata"]
                    ticket = meta["mtw_ticket"]
                    field = "mtw_qa_action" if role == "qa" else "mtw_human_action"
                    meta[field] = ticket + ":" + action
                    if outcome:
                        meta["mtw_result"] = ticket + ":" + outcome
                    else:
                        meta.pop("mtw_result", None)
                    io.runs[item["id"]][0].update(status="failed", error="quota exceeded")
                    self.runner(io, "qa_handoff" if role == "qa" else "dev").run()
                    self.assertEqual(item["status"], "blocked")
                    self.assertEqual(meta[field], ticket + ":" + action)
                    self.assertNotIn("mtw_native_retries", meta)
                    self.assertEqual(len(io.runs[item["id"]]), 1)
        self.assertEqual(nd.terminal_result("t", "t:quota", {}, meta={"mtw_human_action": "old:access"}), "quota")

    def test_contradictory_worker_results_are_rejected_before_any_io(self):
        for role, result, extra in (("qa", "done", dict(qa_action="access")),
                                    ("dev", "retry", dict(human_action="access")),
                                    ("dev", "human", dict(qa_action="billing")),
                                    ("qa", "human", dict(human_action="workspace"))):
            with self.assertRaises(ValueError):
                dispatch_runtime.worker_submit(self.fail, "i", "t", role, "a", result, **extra)

    def test_partial_account_consent_request_cannot_be_overwritten_or_self_closed(self):
        for result, extra in (("done", {}), ("retry", {}), ("human", dict(qa_action="environment"))):
            io = qa.catalog([qa.path()])
            qa.dispatch(io)
            row, = qa.sessions(io)
            meta = row["metadata"]
            ticket = meta["mtw_ticket"]
            meta["mtw_qa_action"] = ticket + ":billing"
            io.calls.clear()
            with self.assertRaisesRegex(ValueError, "human request"):
                dispatch_runtime.worker_submit(io.cli, row["id"], ticket, "qa", "agent-qa", result, **extra)
            self.assertFalse(any(c[1] not in ("get", "runs") for c in io.calls))
            self.assertEqual(meta["mtw_qa_action"], ticket + ":billing")

    def test_qa_environment_retry_is_guest_only_and_respects_rsi_and_consent(self):
        for profile, code in (("guest", "environment"), ("guest", "access"), ("guest", "billing"),
                              ("gameplay", "environment"), ("creator", "environment")):
            with self.subTest(profile=profile, code=code):
                io, item = qa.QAPathTests()._two_machine_retry(profile)
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                meta.update(mtw_result=ticket + ":human", mtw_qa_action=ticket + ":" + code, mtw_native_retries="0")
                report = self.runner(io, "qa_handoff").run()
                allowed = profile == "guest" and code == "environment"
                self.assertEqual(report["dispatched"], int(allowed))
                self.assertEqual(nd.NEED_HUMAN_LABEL in nd.issue_labels(item), not allowed)
                if allowed:
                    self.assertEqual(item["assignee_id"], "spare")
                    self.assertEqual(meta["mtw_native_retries"], "1")
                    self.assertEqual(meta["mtw_consumed"], ticket)
                    meta.update(mtw_result=meta["mtw_ticket"] + ":human",
                                mtw_qa_action=meta["mtw_ticket"] + ":environment")
                    io.runs[item["id"]][-1]["status"] = "completed"
                    self.runner(io, "qa_handoff").run()
                    self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))

    def test_handoff_without_ready_qa_does_not_probe_deployment(self):
        io = qa.catalog([qa.path()])
        qa.dispatch(io)
        io.config["qa_deploy_precheck"] = True
        with patch.object(nd.NativeDispatcher, "_verified_deployment") as probe:
            self.runner(io, "qa_handoff").run()
            probe.assert_not_called()

    def test_manual_block_cannot_be_cleared_by_a_staged_review(self):
        _, io, item = fx.NativeDispatchTests()._finished_dev()
        item.update(status="blocked", assignee_id=None)
        item["labels"].append(dict(name="mtw:review:pending"))
        self.assertEqual(self.runner(io).run()["dispatched"], 0)
        self.assertEqual(item["status"], "blocked")

    def test_verified_deployment_releases_only_automatic_holds_to_ordinary_qa_admission(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                io = qa.catalog([qa.path()])
                qa.dispatch(io)
                item, = qa.sessions(io)
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                meta.update(mtw_result=ticket + ":awaiting_deploy", mtw_native_wait="deploy")
                io.runs[item["id"]][0]["status"] = "completed"
                qa.dispatch(io)
                deploy = dict(name="Deploy", status="completed", conclusion="failure")
                io.gh_responses["actions/runs"] = {"workflow_runs": [deploy]}
                self.runner(io, "qa_handoff").run()
                self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                if manual:
                    meta["mtw_qa_action"] = ticket + ":access"
                io.config["qa_deploy_precheck"] = True
                deploy["conclusion"] = "success"
                with patch.object(nd.NativeDispatcher, "_verified_deployment", return_value=fx.SHA_TIP):
                    result = self.runner(io, "qa_handoff").run()
                self.assertEqual(result["dispatched"], int(not manual))
                self.assertEqual(nd.NEED_HUMAN_LABEL in nd.issue_labels(item), manual)
                self.assertEqual(meta["mtw_ticket"] == ticket, manual)

    def test_fresh_deployment_finishes_wait_in_same_pass_and_rechecks_the_claim(self):
        for variant in ("ok", "pending", "held", "reassigned", "drift", "changed"):
            with self.subTest(variant=variant):
                io = qa.catalog([qa.path()])
                qa.dispatch(io)
                item, = qa.sessions(io)
                io.config["qa_deploy_precheck"] = True
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                meta.update(mtw_result=ticket + ":awaiting_deploy", mtw_native_wait="deploy")
                io.runs[item["id"]][0]["status"] = "completed"
                runner = self.runner(io, "qa_handoff")

                def deployment(tip):
                    if variant == "held":
                        io.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "maintenance"
                    if variant == "reassigned":
                        item["assignee_id"] = "human"
                    if variant == "drift":
                        io.gh_responses["git/ref/heads/dev"]["object"]["sha"] = fx.SHA_BASE
                    if variant == "changed":
                        meta["mtw_ticket"] = "replacement"
                    return tip

                status = "in_progress" if variant == "pending" else "completed"
                io.gh_responses["actions/runs"] = dict(workflow_runs=[dict(name="Deploy", status=status, conclusion="success")])
                with patch.object(runner, "_verified_deployment", side_effect=deployment):
                    report = runner.run()
                self.assertEqual(report["dispatched"], int(variant == "ok"))
                self.assertEqual(meta["mtw_consumed"], ticket)
                if variant == "ok":
                    self.assertNotIn("mtw_native_wait", meta)
                    self.assertNotEqual(meta["mtw_ticket"], ticket)
                else:
                    self.assertEqual(meta["mtw_native_wait"], "deploy")
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
