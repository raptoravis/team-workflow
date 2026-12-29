"""Load balancing in the shared native dispatch pools."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fixtures
from test_creator_routing import add_user_workers
import native_dispatch as nd


class DispatchBalanceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = fixtures.make_config()
        self.io = fixtures.FakeIO(self.cfg)
        add_user_workers(self.cfg, self.io)
        self.io.runtimes[-1]["daemon_id"] = "daemon-2"
        self.control = self.io.issues[self.cfg["control_issue"]]["metadata"]

    def dispatcher(self, **kwargs):
        return nd.NativeDispatcher(self.cfg, mode="dev", io=self.io, **kwargs)

    def feature(self, iid, **meta):
        return self.io.add_issue(
            iid, creator_id="agent-issue", labels=["mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0"],
            metadata=dict(mtw_native_scope=self.io.scope, **meta),
        )

    def test_batch_uses_both_machines_and_respects_one_and_three_slots(self):
        self.cfg["pools"]["dev"][1]["max_concurrent_tasks"] = 1
        second = next(a for a in self.io.agents if a["id"] == "agent-dev-user")
        second["max_concurrent_tasks"] = 1
        second["instructions"] = second["instructions"].replace("MTW_NATIVE_CONCURRENCY 3", "MTW_NATIVE_CONCURRENCY 1")
        items = [self.feature(f"feature-{i}") for i in range(5)]
        report = self.dispatcher().run()
        self.assertEqual(report["dispatched"], 4, report)
        self.assertEqual([i["assignee_id"] for i in items],
                         ["agent-dev", "agent-dev-user", "agent-dev", "agent-dev", None])

    def test_unreadable_worker_history_never_takes_a_slot_or_blocks_other_workers(self):
        d = self.dispatcher()
        item = self.feature("other")
        read = d._agent_active_tasks

        def load(aid):
            if aid == "agent-dev":
                raise RuntimeError("Invalid agent task cursor")
            return read(aid)

        with patch.object(d, "_agent_active_tasks", side_effect=load):
            result = d.run()
        self.assertEqual(item["assignee_id"], "agent-dev-user")
        self.assertIn({"id": "agent-dev", "reason": "worker_tasks_unavailable"}, result["blocked"])

    def test_uses_active_share_of_effective_limit_and_ignores_zero_capacity(self):
        now = int(self.io.now().timestamp())
        for slots, expected in ((2, "agent-dev-user"), (0, "agent-dev-user")):
            with self.subTest(slots=slots):
                self.control["mtw_general_limit.agent-dev"] = json.dumps(dict(
                    scope=self.io.scope, dispatcher=self.cfg["dispatcher_agent"], worker="agent-dev",
                    slots=slots, start=now, until=now + 60))
                self.io.agent_tasks["agent-dev"] = [dict(id="one", status="running")]
                # Two Runs for a single issue occupy one slot, so 1/3 beats 1/2.
                self.io.agent_tasks["agent-dev-user"] = [
                    dict(id=f"other-{n}", issue_id="same", status="running") for n in range(2)]
                d = self.dispatcher()
                d._verify_control()
                d._inspect_pools()
                self.assertEqual(d._select_worker("dev")["id"], expected)

    def test_serial_jobs_rotate_across_empty_passes_previews_and_rejected_claims(self):
        picked = []
        for i in range(4):
            self.assertEqual(self.dispatcher().run()["dispatched"], 0)
            item = self.feature(f"serial-{i}")
            before = dict(self.control)
            self.dispatcher(dry_run=True).run()
            self.assertEqual(self.control, before)
            with patch.object(nd.NativeDispatcher, "_admit_claim", return_value=False):
                self.assertEqual(self.dispatcher().run()["dispatched"], 0)
            self.assertEqual(self.dispatcher().run()["dispatched"], 1)
            picked.append(item["assignee_id"])
            item["status"] = "done"
            self.io.runs[item["id"]][-1]["status"] = "completed"
        self.assertEqual(picked, ["agent-dev", "agent-dev-user"] * 2)

    def test_qa_and_dev_take_independent_turns_in_unified_dispatch(self):
        self.cfg["unified_intake"] = True
        for n, suffix in enumerate(("", "-user")):
            dev = self.feature(f"dev-{n}")
            qa = self.io.add_issue(f"qa-{n}", labels=["mtw:type:explore"],
                                   metadata={"mtw_native_scope": self.io.scope})
            report = self.dispatcher().run()
            self.assertEqual(report["dispatched"], 2, report)
            for role, item in (("qa", qa), ("dev", dev)):
                self.assertEqual(item["assignee_id"], f"agent-{role}{suffix}")
                item["status"] = "done"
                self.io.runs[item["id"]][-1]["status"] = "completed"

    def test_rotation_continues_after_paused_worker_and_ignores_stale_ids(self):
        first = self.cfg["pools"]["dev"][0]
        self.cfg["pools"]["dev"].append(dict(first, id="third"))
        agent = next(a for a in self.io.agents if a["id"] == first["id"])
        self.io.agents.append(dict(agent, id="third"))
        self.control["mtw_native_health"] = json.dumps(dict(last_assigned={
            "dev": "agent-dev-user", "review": "retired", "unknown": "third",
        }))
        self.control[nd.BOT_PAUSE_PREFIX + "agent-dev-user"] = "paused"
        item = self.feature("rotated")
        self.assertEqual(self.dispatcher().run()["dispatched"], 1)
        self.assertEqual(item["assignee_id"], "third")
        self.assertEqual(json.loads(self.control["mtw_native_health"])["last_assigned"], {"dev": "third"})

    def test_idle_machine_without_optimization_permissions_cannot_take_the_job(self):
        verifier = next(a for a in self.io.agents if a["id"] == "agent-verify-user")
        verifier["instructions"] = verifier["instructions"].replace('"push":"allow"', '"push":"deny"')
        self.io.agent_tasks["agent-dev"] = [dict(id="busy", status="running")]
        item = self.io.add_issue("opt", creator_id="agent-issue",
                                 labels=["mtw:type:optimization", "mtw:source:issuebot", "mtw:attempt:0"],
                                 metadata={"mtw_native_scope": self.io.scope})
        self.assertEqual(self.dispatcher().run()["dispatched"], 1)
        self.assertEqual(item["assignee_id"], "agent-dev")

    def test_member_workers_with_ci_auto_and_opt_deny_take_ci_repair_and_regular_unrouted_issues(self):
        cfg, io = fixtures.NativeDispatchTests()._failed_branch_ci()
        add_user_workers(cfg, io)
        io.runtimes[-1]["daemon_id"] = "daemon-2"
        verifier = next(a for a in io.agents if a["id"] == "agent-verify-user")
        verifier["instructions"] = verifier["instructions"].replace(
            'MTW_VERIFY_OPTIMIZATION {"commit":"allow","push":"allow","merge":"allow"}',
            'MTW_VERIFY_OPTIMIZATION {"commit":"deny","push":"deny","merge":"deny"}',
        )
        cfg["ci_workers"].update({
            "agent-dev-user": "dev",
            "agent-review-user": "review",
            "agent-verify-user": "auto",
        })
        io.agent_tasks["agent-dev"] = [dict(id=f"busy-{n}", status="running") for n in range(3)]
        bug_item = io.add_issue(
            "bug-unrouted", creator_id="agent-issue",
            labels=["mtw:type:bug", "mtw:source:issuebot", "mtw:attempt:0"],
            metadata={"mtw_native_scope": io.scope},
        )
        opt_item = io.add_issue(
            "opt-unrouted", creator_id="agent-issue",
            labels=["mtw:type:optimization", "mtw:source:issuebot", "mtw:attempt:0"],
            metadata={"mtw_native_scope": io.scope},
        )
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        ci_id = report["ci"].get("created_issue")
        self.assertTrue(ci_id, report)
        self.assertEqual(report["dispatched"], 2, report)
        self.assertEqual(io.issues[ci_id]["assignee_id"], "agent-dev-user")
        self.assertEqual(bug_item["assignee_id"], "agent-dev-user")
        self.assertIsNone(opt_item["assignee_id"])

    def test_member_verify_optimization_grant_admits_same_machine_development(self):
        self.io.agent_tasks["agent-dev"] = [dict(id=f"busy-{n}", status="running") for n in range(3)]
        item = self.io.add_issue(
            "opt-member", creator_id="agent-issue",
            labels=["mtw:type:optimization", "mtw:source:issuebot", "mtw:attempt:0"],
            metadata={"mtw_native_scope": self.io.scope})
        report = self.dispatcher().run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(item["assignee_id"], "agent-dev-user")

    def test_lower_load_does_not_override_workspace_or_preferred_verifier(self):
        for role in ("dev", "review", "verify"):
            self.io.agent_tasks[f"agent-{role}"] = [dict(id="busy", status="running")]
        item = self.feature("return", mtw_issue_workspace=json.dumps({"dev_runtime_id": "rt-1"}))
        d = self.dispatcher()
        d._inspect_pools()
        self.assertEqual(d._select_worker("dev", predicate=d._todo_worker_filter(item, "dev"))["id"], "agent-dev")
        for role in ("review", "verify"):
            self.assertEqual(d._select_worker(role)["id"], f"agent-{role}-user")
            self.assertEqual(d._select_worker(role, daemon_id="daemon-1")["id"], f"agent-{role}")
        self.assertEqual(d._select_delivery_worker(preferred_id="agent-verify", trial_role="merge")["id"],
                         "agent-verify")


if __name__ == "__main__":
    unittest.main()
