"""Creator-only routing across shared pools, stage handoffs and fresh claims."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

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
