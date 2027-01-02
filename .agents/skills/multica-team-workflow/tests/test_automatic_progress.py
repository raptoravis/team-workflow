import json
import subprocess
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fixtures
import test_native_verify as verify
import test_qa_paths as qa
import test_feishu_notify as feishu
import dispatch_runtime
import instructions
import native_dispatch as nd
from general_capacity import PREFIX
from setup_workflow import WORKFLOW_VERSION, scope_marker


class AutomaticProgress(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def runner(self, io, mode="dev", notifier=None):
        runner = nd.NativeDispatcher(io.config, mode=mode, io=io, notifier=notifier)
        runner.runtime_home = self.home
        return runner

    def test_worker_wakes_only_the_correct_lane(self):
        for role, name in (("dev", "fixer"), ("review", "reviewer"), ("qa", "runner")):
            body = instructions.worker_template(f"multica-{role}bot-{name}", role)
            self.assertEqual(body.count("dispatch_runtime.py"), 1)
        io = qa.catalog([qa.path()])
        self.runner(io, "qa").run()
        item, = qa.sessions(io)
        item["workspace_id"] = io.config["workspace"]
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        meta["mtw_result"] = ticket + ":human"
        row = io.ap_runs["ap-qa_handoff"][0]
        row["triggered_at"] = row["created_at"]
        calls = []

        def cli(*args):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", io.config["dispatcher_agent"]):
                return dict(id=io.config["dispatcher_agent"], workspace_id=io.config["workspace"],
                            owner_id="owner", permission_mode="private")
            if args[:2] == ("autopilot", "trigger"):
                calls.append(args[-1])
                return {}
            return io.cli(*args)

        def finish():
            return dispatch_runtime.worker_done(cli, item["id"], ticket, now=io.now())["wake"]

        self.assertEqual(finish(), "requested")
        io.issues["ctrl-1"]["metadata"][nd.WORK_WINDOW_KEY] = json.dumps(dict(
            state="armed", mode="run_for", pause_at=io.now().isoformat()))
        self.assertEqual(finish(), "requested")
        io.issues["ctrl-1"]["metadata"][nd.WORK_WINDOW_KEY] = json.dumps(dict(state="paused"))
        self.assertEqual(finish(), "held")
        del io.issues["ctrl-1"]["metadata"][nd.WORK_WINDOW_KEY]
        io.autopilots["ap-qa_handoff"]["description"] = io.autopilots["ap-dev"]["description"]
        self.assertEqual(finish(), "rule_changed")
        self.assertEqual(calls, ["ap-qa_handoff", "ap-qa_handoff"])

    def test_assigned_but_never_started_restores_queue_before_retiring_claim(self):
        for role, original in (("dev", "todo"), ("dev", "backlog"), ("qa", "todo")):
            with self.subTest(role=role, original=original):
                cfg = fixtures.make_config()
                io = fixtures.FakeIO(cfg)
                agent = "agent-" + role
                since = int(io.now().timestamp()) - nd.POLICY["claim_grace_seconds"]
                ticket = f"{since}.a.{role}.{agent}"
                claim = dict(ticket=ticket, agent=agent, role=role, state="prepared", since=since,
                             run_id=None, prior_run_ids=[], original_status=original)
                item = io.add_issue("orphan", status="in_progress", assignee=agent, creator_id="agent-issue",
                    labels=("mtw:type:qa-session",) if role == "qa" else
                           ("mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0"),
                    metadata=dict(mtw_native_scope=io.scope, mtw_ticket=ticket, mtw_native_claim=json.dumps(claim)))
                mode = "qa_handoff" if role == "qa" else "dev"
                for _ in range(nd.POLICY["claim_absence_reads"] - 1):
                    self.assertEqual(self.runner(io, mode).run()["dispatched"], 0)
                    self.assertEqual(item["assignee_id"], agent)
                report = self.runner(io, mode).run()
                self.assertIn(("issue", "status", "orphan", original), [c[:4] for c in io.calls])
                self.assertEqual(report["dispatched"], 1)
                self.assertNotEqual(item["metadata"]["mtw_ticket"], ticket)
                self.assertEqual(len(io.runs["orphan"]), 1)
                self.assertEqual(self.runner(io, mode).run()["dispatched"], 0)

    def test_early_wake_requires_terminal_run_and_unchanged_ownership(self):
        for outcome in ("terminal", "active", "reassigned", "held"):
            _, io, item = fixtures.NativeDispatchTests()._finished_dev()
            io.runs["feature"][0]["status"] = "running"
            original = item["metadata"]["mtw_ticket"]

            def during_wait(seconds):
                if outcome != "active":
                    io.runs["feature"][0]["status"] = "completed"
                if outcome == "reassigned":
                    item["assignee_id"] = "another"
                if outcome == "held":
                    io.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "maintenance"

            with patch.object(nd.time, "sleep", side_effect=during_wait) as wait:
                report = self.runner(io).run()
            wait.assert_called_once_with(2)
            self.assertEqual(report["dispatched"], int(outcome == "terminal"))
            if outcome != "terminal":
                self.assertEqual(item["metadata"]["mtw_ticket"], original)
                self.assertNotIn("mtw_consumed", item["metadata"])

    def test_assignment_recovery_survives_lost_release_and_never_replaces_late_runs(self):
        for fault in ("lost_release", "late", "foreign", "held"):
            with self.subTest(fault=fault):
                cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
                meta = item["metadata"]
                claim = json.loads(meta["mtw_native_claim"])
                claim.update(state="prepared", run_id=None, original_status="todo", since=100,
                             misses=nd.POLICY["claim_absence_reads"] - 1, prior_run_ids=[])
                meta["mtw_native_claim"] = json.dumps(claim)
                meta.pop("mtw_result")
                io.runs["feature"] = []
                runner = self.runner(io)
                if fault == "lost_release":
                    assign = runner._assign

                    def release(*args, **kwargs):
                        assign(*args, **kwargs)
                        raise TimeoutError("lost response")

                    with patch.object(runner, "_assign", side_effect=release), self.assertRaises(TimeoutError):
                        runner.run()
                    self.assertIn("mtw_native_claim", meta)
                    self.assertIsNone(item["assignee_id"])
                    self.assertEqual(self.runner(io).run()["dispatched"], 1)
                    self.assertEqual(len(json.loads(meta["mtw_native_superseded"])), 1)
                    continue
                if fault == "held":
                    io.issues[cfg["control_issue"]]["metadata"]["mtw_native_operator_hold"] = "pause"
                else:
                    aid = "other" if fault == "foreign" else claim["agent"]
                    io.runs["feature"].append(dict(id="late", status="completed" if fault == "foreign" else "running",
                                                   agent_id=aid))
                self.assertEqual(runner.run()["dispatched"], 0)
                self.assertEqual(item["assignee_id"], claim["agent"])
                self.assertNotIn("mtw_native_superseded", meta)
                if fault == "late":
                    self.assertEqual(json.loads(meta["mtw_native_claim"])["run_id"], "late")

    def test_qa_lost_create_response_completes_only_the_dispatchers_original_issue(self):
        for kind in ("lost_response", "missing_scope", "other_creator", "duplicate"):
            io = qa.catalog([qa.path()])
            self.runner(io, "qa").run()
            item, = qa.sessions(io)
            iid = item["id"]
            nonce = item["description"].splitlines()[0].split()[-1]
            control = io.issues["ctrl-1"]["metadata"]
            control["mtw_native_qa_session"] = json.dumps(dict(nonce=nonce, state="prepared",
                issue_id=iid if kind != "lost_response" else None))
            io.runs[iid] = []
            item.update(status="todo", assignee_id=None, metadata={})
            if kind == "lost_response":
                item["labels"] = []
            if kind == "other_creator":
                item["creator_id"] = "other"
            if kind == "duplicate":
                io.add_issue("duplicate", description=item["description"])
            io.calls.clear()
            report = self.runner(io, "qa").run()
            self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
            if kind in ("other_creator", "duplicate"):
                self.assertEqual(report["dispatched"], 0)
                self.assertIn("mtw_native_qa_session", control)
            else:
                self.assertEqual(report["dispatched"], 1)
                self.assertNotIn("mtw_native_qa_session", control)
                self.assertEqual(item["metadata"]["mtw_native_scope"], io.scope)
                self.assertIn(nd.QA_SESSION_LABEL, nd.issue_labels(item))

    def test_non_lowercase_catalog_ids_do_not_duplicate_open_sessions(self):
        for fid in ("featureA", "x", "支付-确认"):
            io = qa.catalog([qa.path()])
            features = [("test", None, [dict(id=fid, name="test", paths=[qa.path()])])]
            with patch.object(nd.NativeDispatcher, "_load_remote_features", return_value=features):
                self.runner(io, "qa").run()
                item, = qa.sessions(io)
                item["labels"].append(dict(name=nd.NEED_HUMAN_LABEL))
                self.runner(io, "qa").run()
                self.assertEqual(len(qa.sessions(io)), 1)

    def test_verify_retry_requires_current_acceptance_ticket_and_preflight(self):
        helper = verify.NativeVerifyTests()
        io = verify.FakeVerifyIO(self.home)
        ticket = f"500.n5.verify.{verify.VER_ID}"
        claim, meta = helper._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
        io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
        worker = helper._make_verifier(io)
        self.assertFalse(worker.report_failure(ticket, "retry")["ok"])
        worker.preflight()
        self.assertTrue(worker.report_failure(ticket, "retry")["ok"])
        self.assertFalse(worker.report_failure(ticket, "retry")["ok"])

    def test_verify_merge_wakes_dispatch_after_result_readback(self):
        helper = verify.NativeVerifyTests()
        io = verify.FakeVerifyIO(self.home)
        ticket = f"500.n5.verify.{verify.VER_ID}"
        claim, meta = helper._seed_issue(io, stage="mtw:verify:ci", ticket=ticket)
        worker = helper._make_verifier(io)
        worker.runtime_home = self.home
        with patch.object(dispatch_runtime, "wake_dispatch") as wake:
            worker._report_result(ticket, "awaiting_merge")
        self.assertEqual(wake.call_args.args[1]["metadata"]["mtw_result"], ticket + ":awaiting_merge")
        self.assertEqual(wake.call_args.args[2], claim)

    def test_infrastructure_retry_switches_to_eligible_spare_only_once(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        old = meta["mtw_ticket"]
        meta["mtw_result"] = old + ":retry"
        io.runs["feature"][0]["completed_at"] = io.now().isoformat()
        original = next(a for a in io.agents if a["id"] == "agent-dev")
        spare = dict(original, id="spare", name="mtw:Dev-spare")
        spare["instructions"] = "\n".join(
            scope_marker(dict(cfg, workflow_version=WORKFLOW_VERSION), spare["name"], "dev")
            if line.startswith("MTW_SCOPE ") else line for line in original["instructions"].splitlines())
        io.agents.append(spare)
        cfg["pools"]["dev"].append(dict(cfg["pools"]["dev"][0], id="spare", name=spare["name"]))
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        self.assertEqual(meta["mtw_consumed"], old)
        self.assertNotEqual(meta["mtw_ticket"], old)
        self.assertEqual(item["assignee_id"], "spare")
        self.assertEqual(meta["mtw_native_retries"], "1")
        self.assertEqual(self.runner(io).run()["dispatched"], 0)

    def test_environment_stop_retries_once_without_rsi_then_hands_off(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": fixtures.SHA_TIP}}
        io.gh_responses["actions/runs?branch=dev&event=push"] = {"total_count": 0, "workflow_runs": []}
        meta = item["metadata"]
        first = meta["mtw_ticket"]
        meta.update(mtw_result=first + ":human", mtw_human_action=first + ":environment")
        result = self.runner(io).run()
        self.assertEqual(result["handoffs"], 1)
        self.assertEqual(item["status"], "todo")
        self.assertIsNone(item["assignee_id"])
        self.assertEqual(meta["mtw_native_retries"], "1")
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        io.now_dt += timedelta(minutes=5)
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        second = meta["mtw_ticket"]
        self.assertNotEqual(first, second)
        io.runs["feature"][-1]["status"] = "completed"
        meta.update(mtw_result=second + ":human", mtw_human_action=second + ":environment")
        self.runner(io).run()
        self.assertEqual(item["assignee_id"], cfg["tech_lead"])
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertEqual(len(io.runs["feature"]), 2)

    def test_environment_fallback_preserves_human_requests_and_rsi_priority(self):
        for code, extra in (("access", {}), ("decision", {}), ("workspace", {}),
                            ("environment", {"mtw_pr": "42"}), ("environment", {"mtw_qa_action": "unknown"}),
                            ("environment", {"mtw_issue_workspace": "unknown"}),
                            ("environment", {"mtw_intake_requests": "pending"}), ("environment", {"rsi": True})):
            with self.subTest(code=code, extra=extra):
                cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                meta.update(mtw_result=ticket + ":human", mtw_human_action=ticket + ":" + code)
                if not extra.get("rsi"):
                    meta.update(extra)
                with patch.object(nd.rsi_queue, "available", return_value=bool(extra.get("rsi"))), \
                        patch.object(nd.rsi_queue, "enqueue", return_value=bool(extra.get("rsi"))) as enqueue:
                    self.runner(io).run()
                enqueue.assert_called_once()
                self.assertNotIn("mtw_native_retries", meta)
                if not extra.get("rsi"):
                    self.assertEqual(item["assignee_id"], cfg["tech_lead"])
                    self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))

    def test_stage_one_environment_stop_retries_only_the_verified_input_once(self):
        for fault in ("", "access", "decision", "workspace", "no_preflight", "different_run", "input", "repeat"):
            with self.subTest(fault=fault):
                cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
                meta = item["metadata"]
                ticket, stage = "300.v.verify.agent-verify", "mtw:verify:stage-1"
                reviewed = "200.r.review.agent-review:" + meta["mtw_candidate"]
                item.update(status="in_review", assignee_id="agent-verify")
                item["labels"].append(dict(id="lbl-" + stage, name=stage))
                claim = dict(ticket=ticket, role="verify", state="assigned", stage=stage,
                             run_id="v", agent="agent-verify", input=reviewed)
                action = fault if fault in ("access", "decision", "workspace") else "environment"
                meta.update(mtw_ticket=ticket, mtw_result=ticket + ":human", mtw_human_action=ticket + ":" + action,
                            mtw_reviewed=reviewed, mtw_review_input=reviewed if fault != "input" else "other",
                            mtw_native_claim=json.dumps(claim), mtw_native_retries="1" if fault == "repeat" else "0",
                            mtw_issue_workspace=json.dumps(dict(state="ready", scope=io.scope, issue=item["id"])))
                if fault != "no_preflight":
                    meta["mtw_native_preflight"] = json.dumps(dict(ticket=ticket, agent="agent-verify",
                        run="other" if fault == "different_run" else "v", status="ready", reasons=[]))
                io.runs["feature"].append(dict(id="v", agent_id="agent-verify", status="completed"))
                result = self.runner(io).run()
                if fault:
                    self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item), result)
                    continue
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item), result)
                self.assertEqual(meta["mtw_consumed"], ticket)
                self.assertEqual(meta["mtw_native_retries"], "1")
                self.assertEqual(meta["mtw_reviewed"], reviewed)
                self.assertEqual(item["status"], "in_review")
                self.assertIn(stage, nd.issue_labels(item))
                self.assertIsNone(item["assignee_id"])
                self.assertNotIn("mtw_tested", meta)

    def test_no_spare_waits_then_retries_and_stops_at_budget(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": fixtures.SHA_TIP}}
        io.gh_responses["actions/runs?branch=dev&event=push"] = {"total_count": 0, "workflow_runs": []}
        meta = item["metadata"]
        for attempt in (1, 2, 3):
            meta["mtw_result"] = meta["mtw_ticket"] + ":retry"
            io.runs["feature"][-1]["status"] = "completed"
            self.assertEqual(self.runner(io).run()["dispatched"], 0)
            self.assertEqual(int(meta["mtw_native_retries"]), attempt)
            if attempt < 3:
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                io.now_dt += timedelta(minutes=5 * attempt)
                self.assertEqual(self.runner(io).run()["dispatched"], 1)
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertEqual(item["assignee_id"], cfg["tech_lead"])

    def test_intervention_retries_delivery_after_outage_without_replaying_work(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        helpers = feishu.NativeDispatchFeishuIntegrationTests()
        helpers._wire_agent_owners(io)
        server = feishu.FakeFeishuServer(fail=True)
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        meta.update(mtw_result=ticket + ":human", mtw_human_action=ticket + ":decision")
        item["title"] = 'Do not mention <at id="all"></at>'

        def run():
            return self.runner(io, notifier=helpers._make_notifier(self.home, server)).run()

        self.assertEqual(run()["notifications"]["failed"], 1)
        self.assertIn(nd.NOTICE_KEY, meta)
        server.fail = False
        self.assertEqual(run()["notifications"]["sent"], 1)
        self.assertNotIn(nd.NOTICE_KEY, meta)
        md = server.requests[-1]["payload"]["card"]["elements"][0]["content"]
        for text in ("ou_lead", "ou_dev_owner", "需求或验收条件有冲突", "下一步", "dev-run"):
            self.assertIn(text, md)
        self.assertNotIn('<at id="all">', md)
        self.assertEqual(run()["notifications"]["sent"], 0)
        self.assertEqual(len(io.runs["feature"]), 1)
        self.assertEqual(sum(c[:2] == ("issue", "assign") for c in io.calls), 1)

    def test_drain_silently_retires_generic_handoff_even_during_outage(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
        control = io.issues[cfg["control_issue"]]["metadata"]
        control[nd.WORK_WINDOW_KEY] = nd.encode_work_window(dict(
            state="armed", mode="drain", timezone="UTC", issue_ids=["feature"]))
        server = feishu.FakeFeishuServer(fail=True)
        notifier = feishu.NativeDispatchFeishuIntegrationTests()._make_notifier(self.home, server)
        result = self.runner(io, notifier=notifier).run()
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertEqual(item["assignee_id"], cfg["tech_lead"])
        self.assertEqual(meta["mtw_consumed"], meta["mtw_ticket"])
        self.assertNotIn(nd.NOTICE_KEY, meta)
        self.assertEqual(result["notifications"]["failed"], 0)
        self.assertFalse(server.requests)

    def test_legacy_pending_generic_notice_cannot_bypass_filter(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        meta.update(mtw_result=ticket + ":human", mtw_human_action=ticket + ":access")
        self.runner(io).run()
        self.assertIn(nd.NOTICE_KEY, meta)
        meta["mtw_human_action"] = "old:access"
        notifier = Mock()
        for _ in range(2):
            self.runner(io, notifier=notifier).run()
        notifier.notify.assert_not_called()
        self.assertNotIn(nd.NOTICE_KEY, meta)
        self.assertEqual(item["assignee_id"], cfg["tech_lead"])
        self.assertEqual(len(io.runs["feature"]), 1)

    def test_drain_retries_last_intervention_before_pausing(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        helpers = feishu.NativeDispatchFeishuIntegrationTests()
        helpers._wire_agent_owners(io)
        server = feishu.FakeFeishuServer(fail=True)
        control = io.issues[cfg["control_issue"]]["metadata"]
        control[nd.WORK_WINDOW_KEY] = nd.encode_work_window(dict(
            state="armed", mode="drain", timezone="UTC", issue_ids=["feature"]))
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
        meta["mtw_human_action"] = meta["mtw_ticket"] + ":decision"

        def run(mode="dev"):
            return self.runner(io, mode, notifier=helpers._make_notifier(self.home, server)).run()

        self.assertEqual(run()["notifications"]["failed"], 1)
        self.assertIn(nd.NOTICE_KEY, meta)
        self.assertFalse(run("qa")["drain"]["ready"])
        self.assertNotIn("mtw_native_operator_hold", control)
        server.fail = False
        result = run()
        self.assertEqual(result["notifications"]["sent"], 1)
        self.assertEqual(
            [ev["event_type"] for ev in result["notifications"]["events"]],
            ["need_human", "work_window"],
        )
        self.assertEqual(result["notifications"]["events"][-1]["status"], "event_disabled")
        self.assertNotIn(nd.NOTICE_KEY, meta)
        self.assertEqual(result["exit_reason"], "work_window_paused")
        self.assertEqual(result["drain"]["deferred"], {"FEATURE": "need_human"})
        self.assertEqual(len(io.runs["feature"]), 1)
        self.assertEqual(sum(c[:2] == ("issue", "assign") for c in io.calls), 1)

    def test_stale_intervention_is_never_resent(self):
        for change in ("released", "reticketed", "closed"):
            _, io, item = fixtures.NativeDispatchTests()._finished_dev()
            meta = item["metadata"]
            meta["mtw_result"] = meta["mtw_ticket"] + ":human"
            meta["mtw_human_action"] = meta["mtw_ticket"] + ":decision"
            self.runner(io).run()
            self.assertIn(nd.NOTICE_KEY, meta)
            if change == "released":
                item["labels"] = [lab for lab in item["labels"] if lab["name"] != nd.NEED_HUMAN_LABEL]
            elif change == "reticketed":
                meta["mtw_ticket"] = "new"
            else:
                item["status"] = "done"
            notifier = Mock()
            self.runner(io, notifier=notifier).run()
            notifier.notify.assert_not_called()

    def test_checks_exit_status_never_turns_a_cli_error_into_success(self):
        for boundary in (nd.DispatcherIO(), verify.nv.VerifyIO(workspace_id="w")):
            for code, state in ((1, "FAILURE"), (8, "PENDING"), (1, "SUCCESS"), (2, "FAILURE")):
                rows = [dict(name="build", state=state)]
                reply = subprocess.CompletedProcess([], code, json.dumps(rows), "")
                with patch("subprocess.run", return_value=reply):
                    args = ("pr", "checks", "1", "--json", "name,state")
                    if code == 2 or state == "SUCCESS":
                        with self.assertRaises(RuntimeError):
                            boundary.gh(*args)
                    else:
                        self.assertEqual(boundary.gh(*args), rows)

    def test_merged_checks_outage_isolated_from_next_issue_then_recovers(self):
        cfg, io = fixtures.NativeDispatchTests()._merged_issue()
        io.gh_responses["actions/runs?branch=dev&event=push"] = {"total_count": 0, "workflow_runs": []}
        io.add_issue("other", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata=dict(mtw_native_scope=cfg["native_scope"]))
        original = io.gh

        def unavailable(*args, **kwargs):
            if args[:2] == ("pr", "checks"):
                raise RuntimeError("temporary failure")
            return original(*args, **kwargs)

        notifier = Mock()
        notifier.notify.return_value = {"status": "sent"}
        with patch.object(io, "gh", side_effect=unavailable), patch("native_dispatch.time.sleep"):
            first = self.runner(io, notifier=notifier).run()
            self.assertEqual((first["dispatched"], first["waiting"]), (1, 1))
            notifier.notify.assert_not_called()
            io.now_dt += timedelta(minutes=16)
            later = self.runner(io, notifier=notifier).run()
            notifier.notify.assert_not_called()
            self.assertTrue(any(b["reason"] == "github_read_unavailable" for b in later["blocked"]))
        self.assertEqual(self.runner(io).run()["closed"], 1)

    def test_confirmed_merge_can_close_in_same_pass(self):
        cfg, io = fixtures.NativeDispatchTests()._merged_issue()
        item = io.issues["bug-same-tree"]
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        item["assignee_id"] = "agent-verify"
        meta.update(mtw_result=ticket + ":awaiting_merge", mtw_native_claim=json.dumps(dict(
            role="verify", agent="agent-verify", ticket=ticket, state="assigned", run_id="r",
            stage="mtw:verify:ci", input=meta["mtw_published"])))
        io.runs[item["id"]] = [dict(id="r", agent_id="agent-verify", status="completed")]
        self.assertEqual(self.runner(io).run()["closed"], 1)
        self.assertEqual(item["status"], "done")

    def test_pr_manual_policy_alert_and_mid_pass_capacity(self):
        for manual in (True, False):
            cfg = fixtures.make_config()
            cfg["merge_policy"] = "manual" if manual else "auto"
            io = fixtures.FakeIO(cfg)
            io.add_issue("pr", creator_type="member", creator_id=cfg["tech_lead"], labels=("mtw:type:pr",),
                         metadata=dict(mtw_native_scope=cfg["native_scope"]),
                         description=f"MTW_PR_REQUEST org/repo#950 dev {fixtures.SHA_COMMIT} nonce")
            io.gh_responses = {
                "git/ref/heads/dev": {"object": {"sha": fixtures.SHA_BASE}},
                ("pr", "view"): dict(number=950, state="OPEN", baseRefName="dev", headRefOid=fixtures.SHA_COMMIT,
                                     mergeable="MERGEABLE", mergeStateStatus="CLEAN"),
                ("pr", "checks"): [dict(name="Skill validation", state="SUCCESS")],
            }
            notifier = Mock()
            runner = self.runner(io, notifier=notifier)
            original = runner._poll_pr_merge_request

            def limit(item):
                now = int(io.now().timestamp())
                io.issues["ctrl-1"]["metadata"][PREFIX + "agent-verify"] = json.dumps(dict(
                    scope=cfg["native_scope"], dispatcher=cfg["dispatcher_agent"], worker="agent-verify",
                    start=now, until=now + 3600, slots=0))
                return original(item)

            with patch.object(runner, "_poll_pr_merge_request", side_effect=limit):
                self.assertEqual(runner.run()["dispatched"], 0)
            self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
            if manual:
                self.assertEqual(notifier.notify.call_args.kwargs["event_type"], "manual_merge")
            else:
                notifier.notify.assert_not_called()
