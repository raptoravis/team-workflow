"""Creator-only routing across shared pools, stage handoffs and fresh claims."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_dispatch as nd
from native_contract import CREATOR_ROUTE_LABEL, MANUAL_INTAKE_KEY, MERGE_SLOT_KEY, WORKFLOW_LABELS
import test_native_dispatch as fixtures


def add_user_workers(cfg, io):
    # Deliberately share a daemon and workspace: those must not bypass user routing.
    io.runtimes.append(dict(id="rt-user", daemon_id="daemon-1", status="online", owner_id="user-1"))
    for agent in list(io.agents):
        agent["owner_id"] = "admin"
        worker = dict(copy.deepcopy(agent), id=agent["id"] + "-user", runtime_id="rt-user", owner_id="user-1")
        io.agents.append(worker)
        for pool in cfg["pools"].values():
            entry = next((w for w in pool if w["id"] == agent["id"]), None)
            if entry:
                pool.append(dict(entry, id=worker["id"], runtime_id="rt-user"))
    io.agents.append(dict(id="agent-issue", owner_id="user-1", runtime_id="rt-user"))


class CreatorRoutingTests(unittest.TestCase):
    def setup_issue(self, *, routed=True):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        add_user_workers(cfg, io)
        labels = ["mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0"]
        if routed:
            labels.append(CREATOR_ROUTE_LABEL)
        item = io.add_issue("feature", creator_id="agent-issue", labels=labels,
                            metadata={"mtw_native_scope": cfg["native_scope"]})
        return cfg, io, item

    def human_issue(self, *, routed=True):
        cfg, io, item = self.setup_issue(routed=routed)
        ticket = "100.nonce.dev.agent-dev"
        # A historical worker may belong to somebody other than the requester.
        item.update(status="in_progress", assignee_id="agent-dev", assignee_type="agent")
        item["metadata"].update(mtw_ticket=ticket, mtw_result=ticket + ":human",
                                mtw_human_action=ticket + ":decision",
                                mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-dev", role="dev",
                                                                 run_id="human-run", state="assigned")))
        io.runs[item["id"]] = [dict(id="human-run", agent_id="agent-dev", status="completed")]
        return cfg, io, item

    def test_creator_concurrency_drift_reports_exact_limits_and_recovers_on_original_issue(self):
        for broken_role in ("dev", "review", "verify"):
            with self.subTest(role=broken_role):
                cfg, io, item = self.setup_issue()
                for role in ("dev", "review", "verify"):
                    entry = next(w for w in cfg["pools"][role] if w["id"] == f"agent-{role}-user")
                    entry["max_concurrent_tasks"] = 4
                    worker = next(a for a in io.agents if a["id"] == entry["id"])
                    worker["max_concurrent_tasks"] = 3 if role == broken_role else 4
                    worker["instructions"] = worker["instructions"].replace(
                        "MTW_NATIVE_CONCURRENCY 3", f"MTW_NATIVE_CONCURRENCY {worker['max_concurrent_tasks']}")
                notifier = Mock()
                notifier.notify.return_value = dict(status="sent")
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
                self.assertEqual(report["dispatched"], 0, report)
                self.assertIsNone(item["assignee_id"])
                self.assertNotIn("mtw_ticket", item["metadata"])
                event = next(call.kwargs for call in notifier.notify.call_args_list
                             if call.kwargs.get("reason") == "required_worker_unavailable")
                details = "\n".join(event["details"])
                self.assertIn(f"（{broken_role}）：并发登记=4，线上=3", details)
                self.assertIn("MTW_NATIVE_CONCURRENCY 3", details)
                self.assertIn("同步节点并发、指令标记和管理员调度登记", details)

                worker = next(a for a in io.agents if a["id"] == f"agent-{broken_role}-user")
                worker["max_concurrent_tasks"] = 4
                worker["instructions"] = worker["instructions"].replace(
                    "MTW_NATIVE_CONCURRENCY 3", "MTW_NATIVE_CONCURRENCY 4")
                resumed = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(resumed["dispatched"], 1, resumed)
                self.assertEqual(item["assignee_id"], "agent-dev-user")

    def test_concurrency_audit_keeps_temporary_admission_limit_visible(self):
        cfg, io, _ = self.setup_issue()
        aid = "agent-dev-user"
        now = int(io.now().timestamp())
        io.issues[cfg["control_issue"]]["metadata"]["mtw_general_limit." + aid] = json.dumps(dict(
            scope=cfg["native_scope"], dispatcher=cfg["dispatcher_agent"], worker=aid,
            start=now, until=now + 1800, slots=1))
        report = nd.NativeDispatcher(cfg, mode="audit", io=io).run()
        rows = report["pools"]["dev"]
        row = next(w for w in rows if w["id"] == aid)
        self.assertEqual(row["concurrency"], dict(
            registered=3, actual=3, markers=["MTW_NATIVE_CONCURRENCY 3"]))
        self.assertEqual(row["limit"], 1)
        self.assertEqual(row["capacity_until"], now + 1800)
        self.assertEqual(row["reasons"], [])

    def test_human_handoff_uses_original_sender_and_mentions_them(self):
        for routed, frozen, expected in ((False, False, "lead-1"), (True, False, "user-1"),
                                         (True, True, "sender-2")):
            with self.subTest(routed=routed, frozen=frozen):
                cfg, io, item = self.human_issue(routed=routed)
                if frozen:
                    item["metadata"][MANUAL_INTAKE_KEY] = json.dumps(dict(
                        version=1, scope=cfg["native_scope"], agent="agent-issue", run="chat", owner=expected))
                notifier = Mock()
                notifier.notify.return_value = dict(status="sent")
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
                self.assertEqual(report["handoffs"], 1, report)
                self.assertEqual(item["assignee_id"], expected)
                self.assertEqual(item["status"], "blocked")
                self.assertEqual(item["metadata"]["mtw_consumed"], item["metadata"]["mtw_ticket"])
                self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                self.assertIn(expected, notifier.notify.call_args.kwargs["target_user_ids"])
                self.assertEqual(len(io.runs[item["id"]]), 1)

    def test_human_owner_resolution_matches_bot_routing(self):
        for source in ("member", "requester", "agent", "runtime"):
            with self.subTest(source=source):
                cfg, io, item = self.human_issue()
                if source == "member":
                    item.update(creator_type="member", creator_id="user-1")
                elif source == "requester":
                    item["requester_id"] = "requester-2"
                    item["metadata"]["mtw_external_intake"] = "{}"
                elif source == "runtime":
                    next(a for a in io.agents if a["id"] == "agent-issue").pop("owner_id")
                dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io)
                dispatcher._inspect_pools()
                dispatcher._escalate_human(item, "worker_reported_human:dev",
                                           ticket=item["metadata"]["mtw_ticket"], consume=True)
                self.assertEqual(item["assignee_id"], "requester-2" if source == "requester" else "user-1")

    def test_unknown_manual_sender_keeps_handoff_pending_until_corrected(self):
        for changes in (dict(owner=None), dict(owner=""), dict(owner="agent-dev"), dict(scope="other"),
                        dict(agent="other"), dict(version=2), dict(run=None), None):
            with self.subTest(changes=changes):
                cfg, io, item = self.human_issue()
                origin = dict(version=1, scope=cfg["native_scope"], agent="agent-issue", run="chat", owner="user-1")
                item["metadata"][MANUAL_INTAKE_KEY] = "bad-json" if changes is None else json.dumps(dict(origin, **changes))
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(item["assignee_id"], "agent-dev")
                self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                self.assertIn(nd.NOTICE_KEY, item["metadata"])
                self.assertEqual(item["status"], "blocked")
                self.assertIn(dict(id=item["id"], reason="creator_owner_unknown"), report["blocked"])
                item["metadata"][MANUAL_INTAKE_KEY] = json.dumps(origin)
                nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(item["assignee_id"], "user-1")
                self.assertEqual(item["status"], "blocked")

    def test_interrupted_human_assignment_resumes_with_creator(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                cfg, io, item = self.human_issue()
                dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io)
                dispatcher._inspect_pools()
                original = io.cli
                def interrupted(*args, **kwargs):
                    if args[:2] == ("issue", "assign"):
                        if applied:
                            original(*args, **kwargs)
                        raise RuntimeError("lost response")
                    return original(*args, **kwargs)
                with patch.object(io, "cli", side_effect=interrupted), self.assertRaises(RuntimeError):
                    dispatcher._escalate_human(item, "worker_reported_human:dev",
                                               ticket=item["metadata"]["mtw_ticket"], consume=True)
                nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(item["assignee_id"], "user-1")
                self.assertEqual(item["status"], "blocked")
                self.assertEqual(len(io.runs[item["id"]]), 1)
                self.assertEqual(item["metadata"]["mtw_consumed"], item["metadata"]["mtw_ticket"])

    def test_legacy_human_assignment_is_corrected_once_and_respects_manual_takeover(self):
        for condition in ("ready", "other_member", "active", "blocked", "unconsumed", "wrong_scope",
                          "closed", "excluded", "dry_run"):
            with self.subTest(condition=condition):
                cfg, io, item = self.human_issue()
                item.update(assignee_id=cfg["tech_lead"], assignee_type="member")
                item["labels"].append(dict(name=nd.NEED_HUMAN_LABEL, id="human"))
                item["metadata"]["mtw_consumed"] = item["metadata"]["mtw_ticket"]
                if condition == "other_member":
                    item["assignee_id"] = "another-member"
                elif condition == "active":
                    io.runs[item["id"]][0]["status"] = "running"
                elif condition == "blocked":
                    item["blocked_count"] = 1
                elif condition == "unconsumed":
                    item["metadata"].pop("mtw_consumed")
                elif condition == "wrong_scope":
                    item["metadata"]["mtw_native_scope"] = "other"
                elif condition == "closed":
                    item["status"] = "done"
                elif condition == "excluded":
                    item["labels"].append(dict(name="ai-fix", id="excluded"))
                before = copy.deepcopy(item)
                for _ in range(2):
                    nd.NativeDispatcher(cfg, mode="dev", io=io, dry_run=condition == "dry_run").run()
                if condition == "ready":
                    self.assertEqual(item["assignee_id"], "user-1")
                    expected = copy.deepcopy(before)
                    expected["assignee_id"] = "user-1"
                    self.assertEqual(item, expected)
                    self.assertEqual(sum(c[:2] == ("issue", "assign") for c in io.calls), 1)
                else:
                    self.assertEqual(item, before)

    def test_unlabelled_uses_shared_pool_and_labelled_uses_creators_pool(self):
        self.assertIn(CREATOR_ROUTE_LABEL, WORKFLOW_LABELS)
        for routed, expected in ((False, "agent-dev"), (True, "agent-dev-user")):
            with self.subTest(routed=routed):
                cfg, io, item = self.setup_issue(routed=routed)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], 1, report)
                self.assertEqual(item["assignee_id"], expected)

    def test_runtime_owner_fallback_and_explicit_agent_owner_take_precedence(self):
        cfg, io, item = self.setup_issue()
        for agent in io.agents:
            agent.pop("owner_id", None)
        # rt-1 belongs to owner-1 while rt-user belongs to user-1.
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(item["assignee_id"], "agent-dev-user")

        cfg, io, item = self.setup_issue()
        # Explicit owner must beat the runtime owner, even on a shared runtime.
        next(a for a in io.agents if a["id"] == "agent-issue")["owner_id"] = "admin"
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(item["assignee_id"], "agent-dev")

    def test_manual_sender_overrides_shared_issuebot_owner_and_stays_frozen(self):
        cfg, io, item = self.setup_issue()
        next(a for a in io.agents if a["id"] == "agent-issue")["owner_id"] = "admin"
        item["metadata"][MANUAL_INTAKE_KEY] = json.dumps(dict(
            version=1, scope=cfg["native_scope"], agent="agent-issue", run="chat-run", owner="user-1"))
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(item["assignee_id"], "agent-dev-user")

    def test_invalid_or_unavailable_manual_owner_never_falls_back_to_bot_owner(self):
        for changes in (dict(owner=None), dict(owner="unknown"), dict(scope="other"), dict(agent="other"),
                        dict(version=2), dict(run=None), None):
            with self.subTest(changes=changes):
                cfg, io, item = self.setup_issue()
                origin = dict(version=1, scope=cfg["native_scope"], agent="agent-issue", run="chat", owner="user-1")
                item["metadata"][MANUAL_INTAKE_KEY] = "bad-json" if changes is None else json.dumps(dict(origin, **changes))
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], 0, report)
                self.assertIsNone(item["assignee_id"])
                item["labels"] = [l for l in item["labels"] if l["name"] != CREATOR_ROUTE_LABEL]
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], 1, report)

    def test_missing_busy_paused_offline_and_unknown_owner_never_fall_back(self):
        for condition in ("busy", "paused", "offline", "cooldown", "unknown_creator", "unknown_worker",
                          "missing_review", "missing_verify"):
            with self.subTest(condition=condition):
                cfg, io, item = self.setup_issue()
                control = io.issues[cfg["control_issue"]]["metadata"]
                if condition == "busy":
                    io.agent_tasks["agent-dev-user"] = [dict(id=f"busy-{n}") for n in range(3)]
                elif condition == "paused":
                    control[nd.BOT_PAUSE_PREFIX + "agent-dev-user"] = "paused"
                elif condition == "offline":
                    io.runtimes[-1]["status"] = "offline"
                elif condition == "cooldown":
                    control["mtw_cooldown.agent-dev-user"] = json.dumps({"until": io.now().timestamp() + 3600})
                elif condition == "unknown_creator":
                    io.agents = [a for a in io.agents if a["id"] != "agent-issue"]
                elif condition == "unknown_worker":
                    agent = next(a for a in io.agents if a["id"] == "agent-dev-user")
                    agent.pop("owner_id")
                    agent["runtime_id"] = "missing"
                else:
                    role = condition.split("_")[1]
                    io.agents = [a for a in io.agents if a["id"] != f"agent-{role}-user"]
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], 0, report)
                self.assertIsNone(item["assignee_id"])
                self.assertNotIn("mtw_ticket", item["metadata"])

                item["labels"] = [label for label in item["labels"] if label["name"] != CREATOR_ROUTE_LABEL]
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], 1, report)
                self.assertEqual(item["assignee_id"], "agent-dev")

    def test_review_verify_and_delivery_stay_with_creator_after_legacy_dev_run(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        add_user_workers(cfg, io)
        item["labels"].append({"id": f"lbl-{CREATOR_ROUTE_LABEL}", "name": CREATOR_ROUTE_LABEL})
        meta = item["metadata"]
        for stage, role, result in (("mtw:review:pending", "review", "approved"),
                                    ("mtw:verify:stage-1", "verify", "tested"),
                                    ("mtw:verify:deliver", "verify", None)):
            report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
            self.assertEqual(report["dispatched"], 1, report)
            self.assertEqual(item["assignee_id"], f"agent-{role}-user")
            claim = json.loads(meta["mtw_native_claim"])
            self.assertEqual(claim["stage"], stage)
            self.assertIn(CREATOR_ROUTE_LABEL, nd.issue_labels(item))
            if result:
                io.runs["feature"][-1]["status"] = "completed"
                meta["mtw_result"] = f"{claim['ticket']}:{result}"
                proof = f"{claim['ticket']}:{claim['input']}"
                if result == "approved":
                    meta.update(mtw_review_input=proof, mtw_reviewed=proof)
                else:
                    meta["mtw_tested"] = proof

    def test_ci_merge_ignores_preferred_verifier_owned_by_another_user(self):
        cfg, io = fixtures.NativeDispatchTests()._merge_ready()
        add_user_workers(cfg, io)
        item = io.issues["bug-ci"]
        item["labels"].append({"id": f"lbl-{CREATOR_ROUTE_LABEL}", "name": CREATOR_ROUTE_LABEL})
        # The historical publisher is the admin verifier. The source QA belongs to user-1.
        next(a for a in io.agents if a["id"] == "agent-qa")["owner_id"] = "user-1"
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(item["assignee_id"], "agent-verify-user")
        slot = json.loads(io.issues[cfg["control_issue"]]["metadata"][MERGE_SLOT_KEY])
        self.assertEqual(slot["verify"], "agent-verify-user")

    def test_fresh_claim_rejects_a_label_added_after_selection(self):
        cfg, io, item = self.setup_issue(routed=False)
        dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io)
        dispatcher._inspect_pools()
        snapshot = copy.deepcopy(item)
        worker = dispatcher._select_worker("dev", item=snapshot)
        self.assertEqual(worker["id"], "agent-dev")
        item["labels"].append({"id": f"lbl-{CREATOR_ROUTE_LABEL}", "name": CREATOR_ROUTE_LABEL})
        with patch.object(dispatcher, "_check_control_safe_for_write", return_value=False):
            self.assertFalse(dispatcher._claim_and_assign(snapshot, "dev", worker, target_status="in_progress"))
        self.assertIsNone(item["assignee_id"])
        self.assertNotIn("mtw_ticket", item["metadata"])

    def test_member_pr_merge_request_uses_only_members_verifier(self):
        for owned in (True, False):
            with self.subTest(owned=owned):
                cfg = fixtures.make_config()
                io = fixtures.FakeIO(cfg)
                add_user_workers(cfg, io)
                cfg["tech_lead"] = "user-1"
                if not owned:
                    io.agents = [a for a in io.agents if a["id"] != "agent-verify-user"]
                item = io.add_issue("pr-1", creator_type="member", creator_id="user-1",
                                    labels=("mtw:type:pr", CREATOR_ROUTE_LABEL),
                                    metadata={"mtw_native_scope": cfg["native_scope"]},
                                    description=f"MTW_PR_REQUEST org/repo#950 dev {fixtures.SHA_COMMIT} nonce-pr1")
                io.gh_responses = {
                    "git/ref/heads/dev": {"object": {"sha": fixtures.SHA_BASE}},
                    ("pr", "view", "950"): {
                        "number": 950, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                        "baseRefName": "dev", "headRefName": "feat/x", "headRefOid": fixtures.SHA_COMMIT,
                        "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
                    },
                    ("pr", "checks", "950"): [{"name": "Skill validation", "state": "SUCCESS"}],
                }
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], int(owned), report)
                self.assertEqual(item["assignee_id"], "agent-verify-user" if owned else None)
                self.assertEqual(MERGE_SLOT_KEY in io.issues[cfg["control_issue"]]["metadata"], owned)


if __name__ == "__main__":
    unittest.main()
