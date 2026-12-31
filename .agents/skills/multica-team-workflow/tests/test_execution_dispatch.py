"""Execution requirements constrain routing without weakening workspace or ownership guards."""
import copy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import execution_environment as environment
import execution_registry as registry
import dispatch_runtime
import native_dispatch as dispatch
import worker_context
import test_dispatch_balance as balance
import test_native_dispatch as fixtures
import test_native_verify as verify


def profile(os_name="windows", python="3.12.1", tools=("git",)):
    return dict(version=1, os=os_name, python=python, tools=list(tools))


def declaration(**requirements):
    return environment.requirement_marker(dict(version=1, **requirements))


class ExecutionDispatchTests(unittest.TestCase):
    def setUp(self):
        self.fx = balance.DispatchBalanceTests()
        self.fx.setUp()
        self.cfg, self.io = self.fx.cfg, self.fx.io
        self.item = self.fx.feature("environment-task")
        self.item["description"] = declaration(os=["windows"], python_min="3.12", tools=["git"])
        self.set_machine("rt-1", profile("macos"))
        self.set_machine("rt-user", profile())

    def set_machine(self, runtime, caps):
        for agent in self.io.agents:
            if agent.get("runtime_id") == runtime and agent.get("instructions"):
                lines = [s for s in agent["instructions"].splitlines()
                         if not s.startswith(environment.CAPABILITIES_MARKER)]
                if caps:
                    lines.append(environment.environment_marker(caps))
                agent["instructions"] = "\n".join(lines)

    def test_windows_task_uses_windows_chain_instead_of_first_macos_worker(self):
        report = self.fx.dispatcher().run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(self.item["assignee_id"], "agent-dev-user")
        self.assertEqual(len(self.io.runs[self.item["id"]]), 1)

    def test_unknown_wrong_python_and_missing_tool_wait_without_runs_retries_or_human(self):
        for caps in ({}, profile("macos"), profile(python="3.11.9"), profile(tools=())):
            with self.subTest(capabilities=caps):
                self.set_machine("rt-user", caps)
                for _ in range(2):
                    report = self.fx.dispatcher().run()
                    self.assertEqual(report["dispatched"], 0, report)
                    self.assertIn(self.item["id"], report["environment_waits"])
                self.assertEqual(self.item["status"], "todo")
                self.assertIsNone(self.item["assignee_id"])
                self.assertFalse(self.io.runs[self.item["id"]])
                self.assertNotIn("mtw_native_retries", self.item["metadata"])
                self.assertNotIn(dispatch.NEED_HUMAN_LABEL, dispatch.issue_labels(self.item))

    def test_capability_recovery_is_reconsidered_without_editing_the_ticket(self):
        self.set_machine("rt-user", {})
        self.assertEqual(self.fx.dispatcher().run()["dispatched"], 0)
        self.set_machine("rt-user", profile())
        self.assertEqual(self.fx.dispatcher().run()["dispatched"], 1)
        self.assertEqual(self.item["assignee_id"], "agent-dev-user")

    def test_ordinary_cross_platform_issue_keeps_legacy_unknown_worker_eligible(self):
        self.item["description"] = "No declared platform-specific acceptance criteria."
        self.set_machine("rt-1", {})
        self.set_machine("rt-user", {})
        report = self.fx.dispatcher().run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(self.item["assignee_id"], "agent-dev")

    def test_same_machine_companion_must_also_meet_requirements(self):
        for role in ("review", "verify"):
            with self.subTest(role=role):
                self.set_machine("rt-user", profile())
                agent = next(a for a in self.io.agents if a["id"] == "agent-" + role + "-user")
                agent["instructions"] = agent["instructions"].replace(
                    environment.environment_marker(profile()), environment.environment_marker(profile("macos")))
                report = self.fx.dispatcher().run()
                self.assertEqual(report["dispatched"], 0, report)
                self.assertFalse(self.io.runs[self.item["id"]])

    def test_registered_macos_workspace_is_not_migrated_to_windows(self):
        self.item["metadata"]["mtw_issue_workspace"] = json.dumps(dict(
            version=1, scope=self.io.scope, issue=self.item["id"], state="ready", daemon_id="daemon-1",
            dev_runtime_id="rt-1", path="/wt/environment-task"))
        before = self.item["metadata"]["mtw_issue_workspace"]
        report = self.fx.dispatcher().run()
        self.assertEqual(report["dispatched"], 0, report)
        self.assertEqual(self.item["metadata"]["mtw_issue_workspace"], before)
        self.assertIsNone(self.item["assignee_id"])

    def test_newer_observation_and_runtime_replacement_never_fall_back_to_static_windows(self):
        record = dict(version=1, scope=self.io.scope, agent="agent-dev-user", runtime="rt-user",
                      daemon="daemon-2", capabilities=profile("macos"))
        for changes in ({}, dict(runtime="retired"), dict(daemon="retired"), dict(scope="other"),
                        dict(capabilities={"os": "windows"})):
            with self.subTest(changes=changes):
                self.fx.control[registry.PREFIX + "agent-dev-user"] = json.dumps(dict(record, **changes))
                self.assertEqual(self.fx.dispatcher().run()["dispatched"], 0)
        self.fx.control[registry.PREFIX + "agent-dev-user"] = json.dumps(dict(record, capabilities=profile()))
        self.assertEqual(self.fx.dispatcher().run()["dispatched"], 1)

    def test_late_requirement_change_stops_claim_without_starting_a_run(self):
        runner = self.fx.dispatcher()
        runner._verify_control()
        runner._inspect_pools()
        runner._discover_autopilots()
        worker = runner._select_worker("dev", item=self.item, predicate=runner._todo_worker_filter(self.item, "dev"))
        stale = copy.deepcopy(self.item)
        self.item["description"] = declaration(os=["linux"])
        self.assertFalse(runner._claim_and_assign(stale, "dev", worker, target_status="in_progress"))
        self.assertFalse(self.io.runs[self.item["id"]])

    def test_malformed_requirements_never_start_a_worker(self):
        self.item["description"] += "\n" + declaration(os=["macos"])
        runner = self.fx.dispatcher()
        runner.run()
        self.assertFalse(self.io.runs[self.item["id"]])
        self.assertIsNone(self.item["assignee_id"])


class ExecutionPreflightTests(unittest.TestCase):
    def active(self):
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        item["description"] = declaration(os=["windows"])
        item["workspace_id"] = cfg["workspace"]
        item["metadata"].pop("mtw_result")
        io.runs["feature"][0]["status"] = "running"
        return cfg, io, item

    def test_context_exposes_actual_gap_and_preflight_cannot_record_ready(self):
        cfg, io, item = self.active()
        with patch.object(environment, "local_capabilities", return_value=profile("macos")):
            args = SimpleNamespace(issue=item["id"], role="dev", agent="agent-dev", workspace=cfg["workspace"],
                                   project=cfg["project"], scope=io.scope)
            context = worker_context.context(io.cli, args)
            self.assertTrue(context["execution_environment"]["missing"])
            result = dispatch_runtime.worker_preflight(io.cli, item["id"], item["metadata"]["mtw_ticket"],
                                                       "dev", "agent-dev")
        self.assertEqual(result["status"], "blocked")
        stamp = json.loads(item["metadata"]["mtw_native_preflight"])
        self.assertTrue(stamp["execution_environment"]["missing"])
        self.assertTrue(all(r.startswith("execution_environment:") for r in stamp["reasons"]))

    def test_verified_gap_returns_to_wait_without_spending_retry_budget(self):
        cfg, io, item = self.active()
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        with patch.object(environment, "local_capabilities", return_value=profile("macos")):
            dispatch_runtime.worker_preflight(io.cli, item["id"], ticket, "dev", "agent-dev")
        meta["mtw_result"] = ticket + ":retry"
        io.runs["feature"][0]["status"] = "completed"
        for agent in io.agents:
            agent["instructions"] += "\n" + environment.environment_marker(profile("macos"))
        for _ in range(2):
            report = dispatch.NativeDispatcher(cfg, mode="dev", io=io).run()
            self.assertEqual(report["dispatched"], 0, report)
        self.assertEqual(item["status"], "todo")
        self.assertIsNone(item["assignee_id"])
        self.assertEqual(meta["mtw_consumed"], ticket)
        self.assertNotIn("mtw_native_retries", meta)
        self.assertEqual(len(io.runs["feature"]), 1)
        self.assertNotIn(dispatch.NEED_HUMAN_LABEL, dispatch.issue_labels(item))

    def test_foreign_ticket_preflight_cannot_bypass_normal_retry_policy(self):
        cfg, io, item = self.active()
        with patch.object(environment, "local_capabilities", return_value=profile("macos")):
            dispatch_runtime.worker_preflight(io.cli, item["id"], item["metadata"]["mtw_ticket"], "dev", "agent-dev")
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        run = io.runs["feature"][0]
        self.assertTrue(registry.blocked_handoff(item, claim, run))
        for changes in (dict(ticket="other"), dict(agent="other"), dict(run_id="other")):
            self.assertFalse(registry.blocked_handoff(item, dict(claim, **changes), run))
        item["description"] = declaration(os=["macos"])
        self.assertFalse(registry.blocked_handoff(item, claim, run))

    def test_verify_platform_gap_reports_retry_before_worktree_or_git_changes(self):
        fx = verify.NativeVerifyTests()
        with tempfile.TemporaryDirectory() as tmp:
            io = verify.FakeVerifyIO(tmp)
            ticket = "500.n5.verify." + verify.VER_ID
            fx._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket,
                           description=declaration(os=["windows"]))
            verifier = fx._make_verifier(io)
            with patch.object(environment, "local_capabilities", return_value=profile("macos")), \
                    patch.object(verifier, "_inspect_worktree", side_effect=AssertionError("must stop before worktree")):
                result = verifier.preflight(auto_report=True)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(result["outcome"], "retry")
            item = io.issues[verify.ISSUE_ID]
            self.assertEqual(item["metadata"]["mtw_result"], ticket + ":retry")
            stamp = json.loads(item["metadata"]["mtw_native_preflight"])
            claim = json.loads(item["metadata"]["mtw_native_claim"])
            self.assertTrue(registry.blocked_handoff(item, claim, dict(id=stamp["run"])))
            self.assertFalse(io.git_state["committed"])
            self.assertFalse(io.git_state["pushed"])


if __name__ == "__main__":
    unittest.main()
