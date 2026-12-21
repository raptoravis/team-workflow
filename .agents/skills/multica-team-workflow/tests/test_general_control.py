import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import general_control as ops
import general_metrics as metrics
from general_capacity import capacity, MARKER, PREFIX
from native_autopilots import rule_specs
from native_contract import CONTROL_STATUS, MERGE_SLOT_KEY, control_description, scope_digest
from native_dispatch import NativeDispatcher
from setup_workflow import scope_marker, WORKFLOW_VERSION
from test_native_dispatch import FakeIO, make_config


class Control(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.now = datetime.now(timezone.utc)
        self.args = argparse.Namespace(unblock=None, evidence=None, recover=None, limit=None, slots=None,
                                       minutes=60, restore=None, apply=False, confirm=None)
        pool = dict(qa=[dict(id="qa", runtime_id="rt", name="QA", max_concurrent_tasks=3)])
        self.state = dict(workspace="ws", project="p", repository="github.com/a/b", branch="dev",
                          owner="owner", tech_lead="lead", workflow_version=WORKFLOW_VERSION,
                          agents=[dict(role="Dispatchbot", agent_id="dispatch", agent_name="Dispatch")],
                          bindings={"Dispatch": "rt"}, general_enabled=True, control_issue="ctrl",
                          embedded=dict(dispatcher_agent="dispatch", pools=pool), qa=["qa"], qa_autopilot_id="ap",
                          qa_handoff_autopilot_id="handoff-ap")
        (self.home / "native.json").write_text(json.dumps(self.state))
        self.scope = scope_digest(self.state)
        self.control = dict(id="ctrl", workspace_id="ws", project_id="p", status=CONTROL_STATUS,
                            description=control_description(self.scope),
                            metadata=dict(mtw_native_scope=self.scope, mtw_dispatcher_id="dispatch"))
        self.ticket = "1.nonce.qa.qa"
        self.item = dict(id="bug", identifier="P-1", workspace_id="ws", project_id="p", revision=5,
                         blocked_count=0, status="in_progress", assignee_id="lead", assignee_type="member",
                         creator_type="agent", creator_id="dispatch", description=f"MTW_QA_SESSION {self.scope} n",
                         labels=[dict(name="mtw:type:qa-session"), dict(name="mtw:need-human", id="human")],
                         metadata=dict(mtw_ticket=self.ticket, mtw_consumed=self.ticket,
                                       mtw_result=self.ticket+":human", mtw_native_scope=self.scope,
                                       mtw_native_claim=json.dumps(dict(ticket=self.ticket, role="qa", agent="qa", run_id="r"))))
        spec = rule_specs(self.state)["qa"]
        self.ap = dict(id="ap", title=spec["title"], description=spec["prompt"], workspace_id="ws", project_id="p",
                       execution_mode="run_only", created_by_id="owner", created_by_type="member",
                       assignee_type="agent", assignee_id="dispatch", status="active")
        self.next_run = (self.now+timedelta(minutes=10)).isoformat()
        self.runs = [dict(id="old", autopilot_id="ap", status="failed", source="schedule",
                          trigger_id="tr", triggered_at=self.now.isoformat())]
        self.evidence = dict(id="e", issue_id="bug", author_type="member", author_id="lead", revision=1,
                             content="处理完毕，允许复验", created_at=self.now.isoformat())
        self.writes = []
        self.inflight = False
        for mock in (patch.object(ops, "check_scope"), patch.dict(os.environ, MULTICA_AGENT_ID="", MULTICA_RUN_ID="", MULTICA_TASK_ID="")):
            mock.start()
            self.addCleanup(mock.stop)

    def api(self, *a):
        if a == ("workspace", "member", "list"):
            return [dict(user_id="owner", role="admin")]
        if a == ("user", "profile", "get"):
            return dict(id="owner")
        if a[:2] == ("agent", "get"):
            name = "Dispatch" if a[2] == "dispatch" else "QA"
            return dict(id=a[2], name=name, status="idle", runtime_id="rt", owner_id="owner", max_concurrent_tasks=3,
                        instructions=f"MTW_NATIVE_WORKER 1\n{MARKER}\n"+scope_marker(self.state, name, a[2]))
        if a[:2] == ("issue", "get"):
            return copy.deepcopy(self.control if a[2] == "ctrl" else self.item)
        if a[:2] == ("issue", "runs"):
            return [dict(id="r", issue_id="bug", agent_id="qa", status="running" if self.inflight else "completed",
                         created_at=self.now.isoformat(), completed_at=self.now.isoformat())]
        if a[:2] == ("issue", "comment"):
            return [self.evidence]
        if a[:2] == ("runtime", "list"):
            return [dict(id="rt", status="online")]
        if a[:2] == ("autopilot", "get"):
            lane = "dev" if a[2] == "dev-ap" else "qa_handoff" if a[2] == "handoff-ap" else "qa"
            rule = self.ap
            if lane == "qa_handoff":
                spec = rule_specs(self.state)[lane]
                rule = dict(self.ap, id="handoff-ap", title=spec["title"], description=spec["prompt"])
            return dict(autopilot=rule, triggers=[dict(id="tr", kind="schedule", enabled=True,
                        autopilot_id=a[2], next_run_at=self.next_run,
                        timezone="Asia/Shanghai", cron_expression=rule_specs(self.state)[lane]["cron"])])
        if a[:2] == ("autopilot", "runs"):
            return dict(runs=self.runs, total=len(self.runs))
        self.writes.append(a)
        if a[:2] == ("autopilot", "trigger"):
            self.runs.insert(0, dict(id="new", autopilot_id=a[2], source="manual", status="running",
                                     triggered_at=datetime.now(timezone.utc).isoformat()))
        elif a[:2] == ("issue", "metadata"):
            if a[3] == self.item["id"]:
                self.assertEqual(a[2], "delete")
                self.assertIn("mtw:need-human", ops.labels(self.item))
                del self.item["metadata"][a[5]]
                self.item["revision"] += 1
            elif a[2] == "set":
                self.control["metadata"][a[5]] = a[-1]
            else:
                del self.control["metadata"][a[5]]
        elif a[:2] == ("issue", "status"):
            self.assertIn("--no-start", a)
            self.item.update(status=a[3], revision=6)
        elif a[:2] == ("issue", "assign"):
            self.assertIn("--unassign", a)
            self.assertNotIn("--no-start", a)
            self.item.update(assignee_id=None, revision=7)
        elif a[:3] == ("issue", "label", "remove"):
            self.item["labels"] = [lab for lab in self.item["labels"] if lab.get("id") != a[-1]]
        else:
            raise AssertionError(a)

    def call(self):
        return ops.manage(self.home, self.args, self.api)

    def preview(self):
        self.args.apply = False
        plan = self.call()
        self.args.apply = True
        self.args.confirm = plan["confirm"]
        return plan

    def test_review_feature_returns_to_same_stage_and_checks_evidence(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        self.state.update(autopilot_id="dev-ap", review=["review"])
        self.state["embedded"].update(qa_origin_agent_ids=[], issue_origin_agent_ids=["issue"])
        (self.home / "native.json").write_text(json.dumps(self.state))
        spec = rule_specs(self.state)["dev"]
        self.ap.update(id="dev-ap", title=spec["title"], description=spec["prompt"])
        ticket = "1.nonce.review.review"
        self.item.update(status="in_review", creator_id="issue")
        self.item["labels"] = [self.item["labels"][1], *[dict(name=s) for s in
                               ("mtw:source:issuebot", "mtw:type:feature", "mtw:review:pending")]]
        self.item["metadata"].update(mtw_result=ticket+":human", mtw_ticket=ticket, mtw_consumed=ticket,
            mtw_candidate="tree", mtw_native_claim=json.dumps(dict(ticket=ticket, role="review", agent="review",
            stage="mtw:review:pending", input="tree", run_id="r")))
        def api(*args):
            reply = self.api(*args)
            if args[:2] == ("issue", "runs"):
                reply[0]["agent_id"] = "review"
            return reply
        self.args.confirm = ops.manage(self.home, self.args, api)["confirm"]
        self.args.apply = True
        self.item["metadata"]["mtw_candidate"] = "other"
        with self.assertRaises(ValueError):
            ops.manage(self.home, self.args, api)
        self.assertFalse(self.writes)
        self.item["metadata"]["mtw_candidate"] = "tree"
        self.assertEqual(ops.manage(self.home, self.args, api)["result"], "awaiting_dispatch")
        self.assertEqual(self.item["status"], "in_review")
        self.assertIn("mtw:review:pending", ops.labels(self.item))

    def test_escalated_verify_reject_requires_reviewed_tree_and_specific_approval(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        self.state.update(autopilot_id="dev-ap", verify=["verify"])
        self.state["embedded"].update(qa_origin_agent_ids=[], issue_origin_agent_ids=["issue"])
        (self.home / "native.json").write_text(json.dumps(self.state))
        spec = rule_specs(self.state)["dev"]
        self.ap.update(id="dev-ap", title=spec["title"], description=spec["prompt"])
        ticket = "1.nonce.verify.verify"
        tree = "b" * 40
        candidate = ":".join(("2.n.dev.dev", "a"*40, "a"*40, "-", "-", tree))
        reviewed = "3.n.review.review:" + candidate
        self.item.update(status="in_review", creator_id="issue")
        self.item["labels"] = [self.item["labels"][1], *[dict(name=s) for s in
                               ("mtw:source:issuebot", "mtw:type:feature", "mtw:verify:stage-1", "mtw:attempt:2")]]
        meta = self.item["metadata"]
        meta.update(mtw_result=ticket+":reject", mtw_ticket=ticket, mtw_consumed=ticket,
                    mtw_candidate=candidate, mtw_review_input=reviewed, mtw_reviewed=reviewed,
                    mtw_native_claim=json.dumps(dict(ticket=ticket, role="verify", agent="verify",
                    stage="mtw:verify:stage-1", input=reviewed, run_id="r")))
        def api(*args):
            reply = self.api(*args)
            if args[:2] == ("issue", "runs"):
                reply[0]["agent_id"] = "verify"
            return reply
        with self.assertRaisesRegex(ValueError, "原候选树"):
            ops.manage(self.home, self.args, api)
        self.evidence["content"] += "\nMTW_REVERIFY " + tree
        self.args.confirm = ops.manage(self.home, self.args, api)["confirm"]
        self.args.apply = True
        for update in (dict(mtw_reviewed="stale"), dict(mtw_candidate="stale"), dict(mtw_delivery="published")):
            with patch.dict(meta, update), self.assertRaises(ValueError):
                ops.manage(self.home, self.args, api)
        self.assertFalse(self.writes)
        self.assertEqual(ops.manage(self.home, self.args, api)["result"], "awaiting_dispatch")
        self.assertEqual(self.item["status"], "in_review")
        self.assertIn("mtw:attempt:2", ops.labels(self.item))
        self.assertEqual(meta["mtw_result"], ticket+":reject")

    def test_unblock_rechecks_and_releases_label_last(self):
        self.args.unblock = "P-1"
        self.assertIsNone(self.preview()["confirm"])
        self.args.evidence = "e"
        self.preview()
        self.assertFalse(self.writes)
        self.assertEqual(self.call()["result"], "awaiting_dispatch")
        self.assertEqual([w[1] for w in self.writes], ["status", "assign", "label"])
        self.assertEqual(self.item["metadata"]["mtw_ticket"], self.ticket)
        with self.assertRaises(ValueError):
            self.call()

    def test_deploy_escalation_resets_timer_before_release_and_keeps_deploy_gate(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        meta = self.item["metadata"]
        meta.update(mtw_result=self.ticket + ":awaiting_deploy", mtw_native_wait="deploy",
                    mtw_native_deploy_wait=json.dumps(dict(since=1, count=1, run_id="old")))
        self.assertTrue(self.preview()["plan"]["awaiting_deploy"])
        self.assertEqual(self.call()["result"], "awaiting_dispatch")
        self.assertEqual([w[1] for w in self.writes], ["status", "assign", "metadata", "label"])
        self.assertNotIn("mtw_native_deploy_wait", meta)
        self.assertEqual(meta["mtw_native_wait"], "deploy")
        self.assertEqual(meta["mtw_result"], self.ticket + ":awaiting_deploy")

    def test_deploy_unblock_requires_consumed_qa_wait_and_fresh_review(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        meta = self.item["metadata"]
        meta.update(mtw_result=self.ticket + ":awaiting_deploy")
        with self.assertRaises(ValueError):
            self.preview()
        meta["mtw_native_wait"] = "deploy"
        self.preview()
        meta["mtw_native_deploy_wait"] = '{"count":2}'
        with self.assertRaises(ValueError):
            self.call()
        meta["mtw_consumed"] = "older"
        with self.assertRaises(ValueError):
            self.preview()
        self.assertFalse(self.writes)

    def test_deploy_timer_cleanup_failure_keeps_human_label_and_is_resumable(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        meta = self.item["metadata"]
        meta.update(mtw_result=self.ticket + ":awaiting_deploy", mtw_native_wait="deploy",
                    mtw_native_deploy_wait='{"count":1}')
        self.preview()

        def interrupted(*args):
            reply = self.api(*args)
            if args[:3] == ("issue", "metadata", "delete"):
                raise RuntimeError("lost response")
            return reply

        with self.assertRaises(RuntimeError):
            ops.manage(self.home, self.args, interrupted)
        self.assertIn("mtw:need-human", ops.labels(self.item))
        self.assertNotIn("mtw_native_deploy_wait", meta)
        self.preview()
        self.assertEqual(self.call()["result"], "awaiting_dispatch")
        self.assertEqual(sum(w[1] == "metadata" for w in self.writes), 1)

    def test_unblock_halts_if_active_or_evidence_changes(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        self.preview()
        self.evidence["revision"] += 1
        with self.assertRaises(ValueError):
            self.call()
        self.inflight = True
        with self.assertRaises(ValueError):
            self.preview()
        self.inflight = False
        self.evidence["author_id"] = "outsider"
        with self.assertRaises(ValueError):
            self.preview()
        self.assertFalse(self.writes)

    def test_unblock_interrupted_keeps_tag_and_resume_requires_new_plan(self):
        self.args.unblock, self.args.evidence = "P-1", "e"
        self.preview()

        def interrupted(*args):
            if args[:2] == ("issue", "assign"):
                raise RuntimeError("Interrupted")
            return self.api(*args)

        with self.assertRaises(RuntimeError):
            ops.manage(self.home, self.args, interrupted)
        self.assertEqual(self.item["status"], "todo")
        self.assertIn("mtw:need-human", ops.labels(self.item))
        with self.assertRaises(ValueError):
            self.call()
        self.preview()
        self.assertEqual(self.call()["result"], "awaiting_dispatch")

    def test_recover_uses_trigger_deadline_instead_of_rule_summary(self):
        self.args.recover = "qa"
        self.ap["next_run_at"] = self.next_run
        self.next_run = (self.now + timedelta(seconds=30)).isoformat()
        with self.assertRaises(ValueError):
            self.preview()
        self.assertFalse(self.writes)

    def test_recover_is_bound_to_failure_no_replay(self):
        self.args.recover = "qa"
        self.preview()
        self.assertEqual(self.call()["result"], "triggered")
        self.runs.pop(0)
        with self.assertRaises(ValueError):
            self.call()
        self.assertEqual(self.writes, [("autopilot", "trigger", "ap")])

        self.writes.clear()
        self.args.recover, self.args.apply, self.args.confirm = "qa_handoff", False, None
        self.runs = [dict(id="old-handoff", autopilot_id="handoff-ap", status="failed", source="schedule",
                          trigger_id="tr", triggered_at=self.now.isoformat())]
        self.preview()
        self.assertEqual(self.call()["result"], "triggered")
        self.assertEqual(self.writes, [("autopilot", "trigger", "handoff-ap")])

    def test_recovery_denies_holds_pauses_quota_and_inflight_merge(self):
        self.args.recover = "qa"
        for key in ("mtw_native_operator_hold", "mtw_admin_transfer", MERGE_SLOT_KEY):
            self.control["metadata"][key] = "active"
            with self.assertRaises(ValueError):
                self.preview()
            del self.control["metadata"][key]
        self.ap["status"] = "paused"
        with self.assertRaises(ValueError):
            self.preview()
        self.ap["status"] = "active"
        self.runs[0]["failure_reason"] = "usage_limit"
        with self.assertRaises(ValueError):
            self.preview()
        self.assertFalse(self.writes)

    def test_capacity_limit_expiry_and_restore(self):
        self.args.limit, self.args.slots = "QA", 4
        with self.assertRaises(ValueError):
            self.preview()
        self.args.slots = 1
        self.preview()
        with patch.dict(os.environ, MULTICA_TASK_ID="task"), self.assertRaises(ValueError):
            self.call()
        self.assertEqual(self.call()["result"], "confirmed")
        meta = self.control["metadata"]
        now = datetime.now(timezone.utc).timestamp()
        self.assertEqual(capacity(meta, self.scope, "dispatch", "qa", 3, now)[0], 1)
        self.assertEqual(capacity(meta, self.scope, "dispatch", "qa", 3, now + 3601)[0], 3)
        self.args.limit, self.args.restore, self.args.slots = None, "qa", None
        self.preview()
        self.call()
        self.assertNotIn(PREFIX+"qa", meta)

    def test_dispatch_enforces_capacity_and_reverts_after_deadline(self):
        cfg = make_config()
        io = FakeIO(cfg)
        meta = io.issues["ctrl-1"]["metadata"]
        now = int(io.now().timestamp())
        meta[PREFIX+"agent-dev"] = json.dumps(dict(scope=cfg["native_scope"], dispatcher="agent-dispatch",
                                                    worker="agent-dev", start=now, until=now+60, slots=0))
        io.add_issue("bug", status="todo", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata={"mtw_native_scope":cfg["native_scope"]})
        self.assertEqual(NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 0)
        io.now_dt += timedelta(seconds=61)
        self.assertEqual(NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 1)


class Metrics(unittest.TestCase):
    def test_time_clipping_overlaps_model_separation_and_missing_usage(self):
        start = datetime.now(timezone.utc)
        end = start + timedelta(seconds=100)

        def t(s):
            return (start + timedelta(seconds=s)).isoformat()
        usage = dict(model="m1", input_tokens=120, output_tokens=20, cache_read_tokens=99)
        tasks = [dict(started_at=t(-10), created_at=t(-10), completed_at=t(50), status="completed", usage=[usage]),
                 dict(started_at=t(25), created_at=t(20), completed_at=t(75), status="failed", error="quota_exceeded"),
                 dict(started_at=t(80), created_at=t(80), status="running")]
        stats, models = metrics.summarize_runs(tasks, start, end, 2)
        self.assertEqual((stats["busy_pct"], stats["utilization_pct"], stats["peak"]), (95, 60, 2))
        self.assertEqual(stats["quota"], 1)
        self.assertEqual(metrics.by_model("dev", "m1", models["m1"])["tokens"]["input_tokens"]["total"], 120)
        self.assertIsNone(metrics.by_model("dev", "unknown", models["unknown"])["tokens"]["input_tokens"]["total"])

    def test_comparison_and_action_thresholds(self):
        def sample(role, model, failures):
            return dict(role=role, model=model, runs=5, failures=failures, median_seconds=60)
        a = sample("dev", "a", 2)
        self.assertFalse(metrics.compare_models([a, sample("review", "b", 0), sample("dev", "mixed", 0)]))
        self.assertEqual(metrics.compare_models([a, sample("dev", "b", 0)])[0]["metric"], "failures")
        worker = dict(name="dev", role="dev", online=True, paused=False, cooling=False, quota=0, failed=0,
                      finished=10, slots=1, maximum=3, capacity_until=1, queued_now=1)
        self.assertIn("恢复登记上限", metrics.recommendations([worker])[0]["advice"])
        worker["paused"] = True
        self.assertIn("保留限制", metrics.recommendations([worker])[0]["advice"])

    def test_history_scope_and_duplicate_pages(self):
        row = dict(id="r", workspace_id="ws", agent_id="a", issue_id="other")
        def read(rows):
            return metrics.history(lambda *a: rows, dict(workspace="ws"), "a", {"i"}, datetime.now(timezone.utc))
        self.assertEqual(read([row]), ([], False))
        with self.assertRaises(ValueError):
            read([row, row])
        with self.assertRaises(ValueError):
            read([dict(row, workspace_id="other")])

