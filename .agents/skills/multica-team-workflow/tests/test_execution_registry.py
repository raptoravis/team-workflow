"""Local capability observations cannot rewrite instructions or cross runtime/scope identity."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import execution_registry as registry
import test_native_dispatch as fixtures
from test_execution_dispatch import profile


class ExecutionRegistryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"MULTICA_AGENT_ID": "agent-dev"}))
        self.cfg, self.io, self.item = fixtures.NativeDispatchTests()._finished_dev()
        self.item["workspace_id"] = self.cfg["workspace"]
        self.item["metadata"].pop("mtw_result")
        self.claim = json.loads(self.item["metadata"]["mtw_native_claim"])
        self.claim["dispatch_wake"] = dict(control=self.cfg["control_issue"])
        self.item["metadata"]["mtw_native_claim"] = json.dumps(self.claim)
        self.io.issues[self.cfg["control_issue"]]["workspace_id"] = self.cfg["workspace"]
        self.agent = next(a for a in self.io.agents if a["id"] == "agent-dev")
        self.agent.update(workspace_id=self.cfg["workspace"], owner_id="owner-1")
        self.io.runtimes[0]["workspace_id"] = self.cfg["workspace"]
        self.key = registry.PREFIX + "agent-dev"
        self.control = self.io.issues[self.cfg["control_issue"]]["metadata"]

    def cli(self, *args, **kwargs):
        if args[:2] == ("agent", "get"):
            self.io.calls.append(args)
            return copy.deepcopy(next(a for a in self.io.agents if a["id"] == args[2]))
        return self.io.cli(*args, **kwargs)

    def test_manual_or_foreign_agent_cannot_publish_local_facts_for_another_worker(self):
        for agent in ("", "other-worker"):
            with self.subTest(agent=agent), patch.dict("os.environ", {"MULTICA_AGENT_ID": agent}):
                self.assertFalse(registry.observe(self.fail, self.item, self.claim, profile()))
        self.assertNotIn(self.key, self.control)

    def test_publish_is_runtime_bound_idempotent_and_preserves_inflight_work(self):
        agents, runs, item = copy.deepcopy(self.io.agents), copy.deepcopy(self.io.runs), copy.deepcopy(self.item)
        with patch.dict("os.environ", {"MULTICA_DAEMON_ID": "daemon-1"}):
            self.assertTrue(registry.observe(self.cli, self.item, self.claim, profile("macos")))
            self.assertFalse(registry.observe(self.cli, self.item, self.claim, profile("macos")))
        record = json.loads(self.control[self.key])
        self.assertEqual(record, dict(version=1, scope=self.io.scope, agent="agent-dev", runtime="rt-1",
                                      daemon="daemon-1", capabilities=profile("macos")))
        self.assertEqual(self.io.agents, agents)
        self.assertEqual(self.io.runs, runs)
        self.assertEqual(self.item, item)
        writes = [c for c in self.io.calls if c[:3] == ("issue", "metadata", "set")]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0][3], self.cfg["control_issue"])

    def test_foreign_daemon_runtime_owner_and_scope_are_rejected_before_writes(self):
        for change in ("daemon", "owner", "workspace", "scope", "claim", "consumed"):
            with self.subTest(change=change):
                self.setUp()
                daemon = "wrong" if change == "daemon" else "daemon-1"
                if change == "owner":
                    self.agent["owner_id"] = "other"
                elif change == "workspace":
                    self.io.runtimes[0]["workspace_id"] = "other"
                elif change == "scope":
                    self.control["mtw_native_scope"] = "other"
                elif change == "claim":
                    self.item["metadata"]["mtw_native_claim"] = json.dumps(dict(self.claim, run_id="other"))
                elif change == "consumed":
                    self.item["metadata"]["mtw_consumed"] = self.claim["ticket"]
                with patch.dict("os.environ", {"MULTICA_DAEMON_ID": daemon}), self.assertRaises(ValueError):
                    registry.observe(self.cli, self.item, self.claim, profile())
                self.assertNotIn(self.key, self.control)

    def test_unconfirmed_write_is_not_replayed_or_reported_registered(self):
        original = self.cli
        attempts = []

        def lose_reply(*args, **kwargs):
            if args[:3] == ("issue", "metadata", "set"):
                attempts.append(args)
                raise RuntimeError("network response lost")
            return original(*args, **kwargs)

        with self.assertRaisesRegex(RuntimeError, "response lost"):
            registry.observe(lose_reply, self.item, self.claim, profile())
        self.assertEqual(len(attempts), 1)
        self.assertNotIn(self.key, self.control)

    def test_readback_mismatch_never_reports_registration_success(self):
        original = self.cli

        def ignore_write(*args, **kwargs):
            if args[:3] == ("issue", "metadata", "set"):
                return {}
            return original(*args, **kwargs)

        with self.assertRaisesRegex(ValueError, "read-back"):
            registry.observe(ignore_write, self.item, self.claim, profile())
        self.assertNotIn(self.key, self.control)


if __name__ == "__main__":
    unittest.main()
