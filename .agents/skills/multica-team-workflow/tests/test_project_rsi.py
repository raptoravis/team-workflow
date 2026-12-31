"""Offline regression contracts for project-scoped RSI."""
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi as rsi
import project_rsi_setup as setup
from native_contract import control_description, CONTROL_STATUS, scope_digest
from setup_workflow import WORKFLOW_VERSION


class ProjectRSI(unittest.TestCase):
    def test_explicit_follow_general_switches_runtime_model_and_provider_args(self):
        engineer = dict(agent="repair", runtime="agy", rule="repair-rule", instructions="repair",
                        custom_args=[], model="gemini", thinking_level="")
        binding = dict(engineer=engineer)
        state = dict(owner="owner", workspace="ws", agents=[dict(role="Generalbot", agent_id="general")])
        bound = dict(id="repair", status="idle", custom_args=[], name="repair", owner_id="owner", workspace_id="ws",
                     instructions="repair", permission_mode="private", max_concurrent_tasks=1)
        general = dict(id="general", owner_id="owner", workspace_id="ws", runtime_id="codex", model="gpt-6.2-sol",
                       thinking_level="medium", custom_args=["-c", "windows.sandbox=\"unelevated\""])
        updates = []

        def api(*args):
            if args == ("agent", "get", "general"):
                return general
            if args == ("agent", "get", "repair"):
                return dict(bound)
            if args == ("runtime", "list"):
                return [dict(id="codex", provider="codex", status="online")]
            if args[:3] == ("agent", "update", "repair"):
                updates.append(args)
                for flag, key in (("--runtime-id", "runtime_id"), ("--model", "model"), ("--thinking-level", "thinking_level")):
                    bound[key] = args[args.index(flag) + 1]
                bound["custom_args"] = json.loads(args[args.index("--custom-args") + 1])
                return dict(bound)
            self.fail(f"Unexpected mutation or read: {args[:2]}")

        with patch.object(setup, "repair_instructions", return_value="repair"), \
                patch.object(setup, "check_engineer", side_effect=lambda *a: (dict(bound), dict(status="active"))), \
                patch.object(setup, "sync_bound_avatar"):
            setup.provision_engineer(self.home, state, binding, Path(setup.__file__).parent, api,
                                     activate=False, follow_general=True)
        self.assertEqual(len(updates), 1)
        self.assertEqual((engineer["runtime"], engineer["model"], engineer["thinking_level"]),
                         ("codex", "gpt-6.2-sol", "medium"))
        self.assertIn("windows.sandbox=\"unelevated\"", engineer["custom_args"])
        self.assertTrue(any("project-rsi-cases" in arg for arg in engineer["custom_args"]))

    def test_sync_preserves_engineer_provider_args_after_general_switch(self):
        engineer = dict(agent="repair", runtime="agy", rule="repair-rule", instructions="repair",
                        custom_args=[], model="gemini", thinking_level="")
        binding = dict(engineer=engineer)
        state = dict(owner="owner", workspace="ws", agents=[dict(role="Generalbot", agent_id="general")])
        bound = dict(id="repair", status="idle", custom_args=[])
        general = dict(id="general", owner_id="owner", workspace_id="ws", runtime_id="codex",
                       custom_args=["-c", "sandbox_mode=\"danger-full-access\""])

        def api(*args):
            if args == ("agent", "get", "general"):
                return general
            if args == ("runtime", "list"):
                return [dict(id="codex", provider="codex", status="online"),
                        dict(id="agy", provider="antigravity", status="online")]
            self.fail(f"Unexpected mutation or read: {args[:2]}")

        with patch.object(setup, "repair_instructions", return_value="repair"), \
                patch.object(setup, "check_engineer", return_value=(bound, dict(status="active"))), \
                patch.object(setup, "sync_bound_avatar"):
            setup.provision_engineer(self.home, state, binding, Path(setup.__file__).parent, api, activate=False)
        self.assertEqual(engineer["runtime"], "agy")
        self.assertEqual(engineer["custom_args"], [])

    def test_runtime_scope_failure_has_actionable_hint_without_raw_exception_text(self):
        import project_rsi_runtime as runtime
        with patch('runtime_bundle.installed_home', side_effect=runtime.GrantScopeChanged('private diagnostic')):
            code, message = runtime.run_once()
        self.assertEqual(code, 1)
        self.assertIn('GrantScopeChanged', message)
        self.assertIn('action=project_rsi_setup.py:sync', message)
        self.assertNotIn('private diagnostic', message)
        with patch('runtime_bundle.installed_home', side_effect=ValueError('untrusted diagnostic')):
            code, message = runtime.run_once()
        self.assertEqual(code, 1)
        self.assertNotIn('action=', message)
        self.assertNotIn('untrusted diagnostic', message)

    def test_legacy_and_recorded_node_names_remain_readable(self):
        from project_rsi_runtime import agent_name
        binding = dict(scope="scope")
        self.assertEqual(agent_name(binding), "mtw:RSI")
        self.assertEqual(agent_name(binding, repair=True), "mtw:RSI-修复")
        binding["scoped_names"] = True
        self.assertEqual(agent_name(binding), "mtw:RSI-scope")
        self.assertEqual(agent_name(binding, repair=True), "mtw:RSI-修复-scope")
        binding.update(agent_name="mtw:RSI-alex-desk", engineer=dict(agent_name="mtw:RSI-修复-alex-desk"))
        self.assertEqual(agent_name(binding), "mtw:RSI-alex-desk")
        self.assertEqual(agent_name(binding, repair=True), "mtw:RSI-修复-alex-desk")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.now = datetime.now(timezone.utc)
        self.writes = []
        self.usage_reads = 0
        self.state = dict(workspace="ws", project="p", repository="github.com/a/b", branch="dev", qa=["qa"],
                          workflow_version=WORKFLOW_VERSION, agents=[], owner="owner", tech_lead="lead",
                          autopilot_id="rule", control_issue="ctrl", embedded=dict(dispatcher_agent="dispatch",
                          pools={"qa": [dict(id="qa", runtime_id="rt", max_concurrent_tasks=3)]}))
        self.scope = scope_digest(self.state)
        self.control = dict(id="ctrl", workspace_id="ws", project_id="p", status=CONTROL_STATUS,
                            description=control_description(self.scope),
                            metadata=dict(mtw_native_scope=self.scope, mtw_dispatcher_id="dispatch",
                                          mtw_native_activation="active"))
        self.ticket = "1.nonce.qa.qa"
        self.issue = dict(id="i", identifier="T-1", workspace_id="ws", project_id="p", revision=1,
                          blocked_count=0, status="blocked", assignee_id="lead", assignee_type="member",
                          creator_type="agent", creator_id="dispatch", description=f"MTW_QA_SESSION {self.scope} n",
                          created_at=self.at(-80), updated_at=self.at(-40),
                          labels=[dict(name="mtw:type:qa-session"), dict(name=rsi.HUMAN, id="human")],
                          metadata=dict(mtw_ticket=self.ticket, mtw_consumed=self.ticket, mtw_native_scope=self.scope,
                                        mtw_native_retries="3", mtw_native_retry_run="run",
                                        mtw_pending_human_notice=json.dumps(dict(ticket=self.ticket, owner="qa",
                                            consume=True, reason="infrastructure_retry_exhausted:run")),
                                        mtw_native_claim=json.dumps(dict(ticket=self.ticket, agent="qa",
                                                                         role="qa", run_id="run"))))
        self.run = dict(id="run", issue_id="i", workspace_id="ws", agent_id="qa", runtime_id="rt", status="failed",
                        failure_reason="agent_error.provider_network", created_at=self.at(-44), completed_at=self.at(-42))
        self.good = dict(self.run, id="newer", issue_id="other", status="completed", started_at=self.at(-20),
                         completed_at=self.at(-9), usage=[dict(input_tokens=51, output_tokens=12)])
        self.items = [self.issue]
        self.agent = dict(id="qa", runtime_id="rt", status="idle", owner_id="owner", workspace_id="ws",
                          instructions="/releases/" + "b"*24 + "/scripts/worker.py", max_concurrent_tasks=3)
        self.rule = dict(autopilot_id="rule", status="completed", created_at=self.at(-3), triggered_at=self.at(-3))
        self.trigger = dict(next_run_at=self.at(3))
        self.enterContext(patch.object(rsi.general_control, "bound_rule", return_value=({"id": "rule"}, self.trigger)))

    def at(self, minutes):
        return (self.now + timedelta(minutes=minutes)).isoformat()

    def api(self, *args):
        if args[:2] == ("issue", "list"):
            return dict(issues=copy.deepcopy(self.items), total=len(self.items), has_more=False)
        if args[:2] == ("issue", "get"):
            return copy.deepcopy(self.control if args[2] == "ctrl" else self.issue)
        if args[:2] == ("agent", "get"):
            if args[2] == "dispatch":
                return dict(instructions=rsi.MARKER + "\n/releases/" + "b"*24 + "/scripts/dispatch.py")
            return dict(self.agent)
        if args[:2] == ("runtime", "list"):
            return [dict(id="rt", owner_id="owner", status="online")]
        if args[:2] == ("issue", "runs"):
            return [dict(self.run, issue_id=args[2])]
        if args[:2] == ("issue", "usage"):
            self.usage_reads += 1
            return dict(total_input_tokens=987, total_output_tokens=52, unreported_task_count=1)
        if args[:2] == ("autopilot", "runs"):
            return dict(runs=[self.rule], total=1)
        if args[:2] == ("autopilot", "get"):
            return dict(autopilot=dict(status="active"))
        if args[:2] == ("agent", "tasks"):
            return [self.good]
        self.writes.append(args)
        if args[:2] == ("issue", "status"):
            self.assertIn("--no-start", args)
            self.issue.update(status=args[3], revision=2)
        elif args[:2] == ("issue", "assign"):
            self.issue.update(assignee_id=None, revision=3)
        elif args[:3] == ("issue", "label", "remove"):
            self.issue["labels"].pop()
        elif args[:3] == ("issue", "metadata", "set"):
            self.control["metadata"][args[5]] = args[-1]
        elif args[:3] == ("issue", "metadata", "delete"):
            del self.control["metadata"][args[5]]
        elif args[:2] != ("autopilot", "trigger"):
            self.fail(str(args))

    def scan(self, scheduled=True):
        return rsi.scan(self.home, self.state, self.api, self.now, scheduled=scheduled, authorize=lambda: None)

    def test_read_only_no_unscoped_reports(self):
        self.items.append(dict(self.issue, id="foreign", metadata={}))
        report = self.scan(False)
        self.assertEqual(report["scanned"], 1)
        self.assertEqual(report["issues"][0]["tokens"]["total_input_tokens"], 987)
        self.assertFalse(self.writes)
        self.assertFalse(list(self.home.iterdir()))

    def test_scheduled_drain_only_recovers_in_batch_and_rechecks_control(self):
        window = dict(state="armed", mode="drain", origin="schedule", issue_ids=["i", "other"])
        meta = self.control["metadata"]
        meta[rsi.WORK_WINDOW_KEY] = json.dumps(window)
        self.items.extend(dict(self.issue, id=i, identifier=i, labels=[], metadata=dict(mtw_native_scope=self.scope))
                          for i in ("other", "late"))
        self.assertTrue(rsi.control(self.state, self.api, self.now, drain_ids=["late"])[1])
        self.assertTrue(rsi.control(self.state, self.api, self.now)[1])
        with patch.dict(meta, {rsi.WORK_WINDOW_KEY: json.dumps(dict(window, origin="manual"))}):
            self.assertIsNone(rsi.control(self.state, self.api, self.now, drain_ids=["i"])[1])
            self.assertTrue(rsi.control(self.state, self.api, self.now, drain_ids=["late"])[1])
        for change in (dict(state="paused"), dict(issue_ids=[])):
            with patch.dict(meta, {rsi.WORK_WINDOW_KEY: json.dumps(dict(window, **change))}):
                self.assertTrue(self.scan(False)["hold"])
        for key in ("mtw_native_maintenance", "mtw_native_operator_hold", "mtw_native_drain_closing"):
            with patch.dict(meta, {key:"stop"}):
                self.assertTrue(self.scan(False)["hold"])
        report = self.scan()
        self.assertEqual(report["scanned"], 2)
        self.assertEqual(report["drain_ids"], ["i", "other"])
        self.assertIsNone(report["hold"])
        self.assertEqual(report["actions"][0]["kind"], "reopen")
        self.assertEqual(self.issue["status"], "todo")

    def test_drain_membership_changed_before_recovery_blocks_writes(self):
        window = dict(state="armed", mode="drain", origin="schedule", issue_ids=["i", "other"])
        self.control["metadata"][rsi.WORK_WINDOW_KEY] = json.dumps(window)
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        def change():
            self.control["metadata"][rsi.WORK_WINDOW_KEY] = json.dumps(dict(window, issue_ids=["other"]))
        with self.assertRaisesRegex(ValueError, "保护"):
            rsi.scan(self.home, self.state, self.api, self.now, scheduled=True, authorize=change)
        self.assertFalse(self.writes)

    def test_recover_only_after_later_healthy_same_worker_and_consume_once(self):
        self.assertFalse(self.scan()["actions"])
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        self.assertEqual(self.scan()["actions"][0]["kind"], "reopen")
        self.assertEqual([x[1] for x in self.writes], ["status", "assign", "label"])
        self.assertFalse(self.scan()["actions"])
        self.assertNotIn(self.ticket, (self.home/rsi.HISTORY).read_text(encoding="utf8"))

    def test_legacy_human_handoff_still_recovers(self):
        self.issue["status"] = "in_progress"
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        self.assertEqual(self.scan()["actions"][0]["kind"], "reopen")
        self.assertEqual(self.issue["status"], "todo")
        self.assertEqual([x[1] for x in self.writes], ["status", "assign", "label"])

    def test_failed_run_after_execution_or_changed_owner_never_replayed(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        for mapping, fields in [(self.run, dict(started_at=self.at(-43))), (self.run, dict(status="running")),
                                (self.run, dict(failure_reason="agent_error.auth")), (self.issue, dict(assignee_id="alice")),
                                (self.issue, dict(blocked_count=1)), (self.issue["metadata"], dict(mtw_pr="11")),
                                (self.issue["metadata"], dict(mtw_consumed="other")), (self.good, dict(runtime_id="other")),
                                (self.good, dict(completed_at=self.at(-60))),
                                (self.issue["metadata"], dict(mtw_human_action="manual"))]:
            with self.subTest(fields=fields), patch.dict(mapping, fields):
                self.assertFalse(self.scan()["actions"])
        self.assertFalse(self.writes)

    def test_delivered_notice_still_recovers_only_its_original_ticket(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        m = self.issue["metadata"]
        m[rsi.HUMAN_RECOVERY_KEY] = m.pop("mtw_pending_human_notice")
        with patch.dict(m, {rsi.HUMAN_RECOVERY_KEY: json.dumps(dict(ticket="other"))}):
            self.assertFalse(self.scan()["actions"])
        with patch.dict(m, mtw_qa_action=self.ticket + ":access"):
            self.assertFalse(self.scan()["actions"])
        self.assertEqual(self.scan()["actions"][0]["kind"], "reopen")

    def test_guard_requires_changed_release(self):
        self.run.update(status="completed")
        m = self.issue["metadata"]
        m.update(mtw_result=self.ticket+":wait_guard",
                 mtw_pending_human_notice=json.dumps(dict(ticket=self.ticket, owner="qa", consume=True,
                                                           reason="qa_exhausted_wait_guard")))
        m["mtw_qa_retry"] = json.dumps(dict(reason="wait_guard", release="a"*24))
        self.assertFalse(self.scan()["actions"])
        self.assertFalse(self.scan()["actions"])
        m[rsi.HUMAN_RECOVERY_KEY] = m.pop("mtw_pending_human_notice")
        self.agent["instructions"] = "/releases/" + "c"*24 + "/scripts/worker.py"
        self.assertEqual(self.scan()["actions"][0]["kind"], "reopen")

    def test_never_nudge_quota_busy_or_held(self):
        self.issue.update(status="in_progress", assignee_id="qa", assignee_type="agent", labels=[])
        self.issue["metadata"].update(mtw_consumed="old", mtw_result=self.ticket+":done")
        self.run.update(status="completed")
        with patch.dict(self.rule, status="failed", failure_reason="usage limit"):
            self.assertTrue(self.scan()["hold"])
        with patch.dict(self.control["metadata"], mtw_native_maintenance="handoff-only"):
            self.assertTrue(self.scan()["hold"])
        with patch.dict(self.rule, status="running"):
            self.assertFalse(self.scan()["actions"])
        with patch.dict(self.trigger, next_run_at=self.at(1)):
            self.assertFalse(self.scan()["actions"])
        self.assertFalse(self.writes)
        self.assertEqual(self.scan()["actions"], [dict(kind="wake", count=1)])
        self.assertFalse(self.scan()["actions"])
        self.assertEqual(self.writes, [("autopilot", "trigger", "rule")])

    def test_pressure_requires_matched_samples_saturation_and_both_costs(self):
        data = [(self.now, 2100, 75000)]*3 + [(self.now, 300, 10000)]*5
        self.assertEqual(rsi.pressure(data, [800]*3, 3)["slots"], 2)
        self.assertIsNone(rsi.pressure(data, [800]*2, 3))
        self.assertIsNone(rsi.pressure(data[:6], [800]*3, 3))
        self.assertIsNone(rsi.pressure([(x, y, None) for x, y, _ in data], [800]*3, 3))
        self.assertIsNone(rsi.pressure([(x, y, 500) for x, y, _ in data], [800]*3, 3))

    def test_wrong_project_and_manual_decision(self):
        self.issue["metadata"].update(mtw_pending_human_notice=json.dumps(dict(reason="worker_reported_human")))
        self.assertEqual(self.scan()["issues"][0]["action"], "保留人工确认")
        self.control["project_id"] = "other"
        with self.assertRaises(ValueError):
            self.scan()
        self.assertFalse(self.writes)

    def test_stable_terminal_usage_cached_and_refreshed_on_new_run(self):
        self.scan()
        self.scan()
        self.assertEqual(self.usage_reads, 1)
        self.run["id"] = "different"
        self.scan()
        self.assertEqual(self.usage_reads, 2)

    def test_parallel_inspection_isolates_failed_history_and_bad_optional_usage(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        barrier = threading.Barrier(2, timeout=3)
        original = self.api
        first = {"i", "other"}

        def api(*args):
            if args[:2] == ("issue", "runs") and args[-1] in first:
                first.remove(args[-1])
                barrier.wait()
                if args[-1] == "other":
                    raise RuntimeError("temporary failure with private detail")
            if args[:2] == ("issue", "usage"):
                return ["invalid"]
            return original(*args)

        with patch.object(rsi, "is_real_cli", return_value=True):
            report = rsi.scan(self.home, self.state, api, self.now, scheduled=False)
        self.assertFalse(self.writes)
        self.assertNotIn("private detail", str(report))
        self.assertTrue(report["issues"][0]["usage_unavailable"])
        self.assertEqual(report["counts"]["run_history_unavailable"], 1)

    def test_foreign_run_aborts_before_any_recovery(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        with patch.dict(self.run, workspace_id="other"), self.assertRaisesRegex(ValueError, "跨项目"):
            self.scan()
        self.assertFalse(self.writes)

    def test_changed_handoff_does_not_steal_the_wakeup_of_an_unrelated_ticket(self):
        self.issue.update(labels=[], status="in_progress", assignee_id="qa", assignee_type="agent")
        self.issue["metadata"].update(mtw_consumed="old", mtw_result=self.ticket + ":done")
        self.run.update(status="completed")
        second = copy.deepcopy(self.issue)
        second.update(id="other", identifier="T-2")
        second["metadata"]["mtw_native_claim"] = json.dumps(dict(ticket=self.ticket, agent="qa", role="qa", run_id="r2"))
        self.items.append(second)

        def api(*args):
            if args == ("issue", "get", "i"):
                return dict(self.issue, status="done", assignee_id=None)
            if args == ("issue", "get", "other"):
                return second
            if args == ("issue", "runs", "other"):
                return [dict(self.run, id="r2", issue_id="other")]
            return self.api(*args)

        report = rsi.scan(self.home, self.state, api, self.now, scheduled=True, authorize=lambda: None)
        self.assertEqual(report["actions"], [dict(kind="wake", count=1)])
        self.assertEqual(self.writes, [("autopilot", "trigger", "rule")])
        events = json.loads((self.home / rsi.HISTORY).read_text(encoding="utf8"))["events"]
        self.assertIn("wake/r2", events)
        self.assertNotIn("wake/run", events)

    def test_lost_reopen_replies_can_only_continue_from_proven_writes(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))

        def api(*args):
            result = self.api(*args)
            if args[:2] == ("agent", "tasks"):
                return dict(tasks=result, has_more=False)
            if args[:2] in (("issue", "status"), ("issue", "assign"), ("issue", "label")):
                raise TimeoutError()
            return result

        report = rsi.scan(self.home, self.state, api, self.now, scheduled=True, authorize=lambda: None)
        self.assertEqual(report["actions"][0]["kind"], "reopen")
        self.assertEqual([w[1] for w in self.writes], ["status", "assign", "label"])
        self.assertEqual(self.issue["status"], "todo")
        self.assertFalse(self.issue["assignee_id"])
        self.assertFalse(self.scan()["actions"])

    def test_temporary_limit_and_restore_never_replace_administrator_value(self):
        self.agent.update(status="working")
        self.run.update(status="running", started_at=self.at(-39), completed_at=None)
        self.items = [dict(self.issue, id=str(i), status="in_progress", assignee_id="qa", labels=[]) for i in range(3)]
        key = rsi.PREFIX + "qa"
        data = [(self.now, 2100, 75000)]*3 + [(self.now, 300, 10000)]*5
        with patch.object(rsi, "samples", return_value=data):
            with patch.dict(self.control["metadata"], {key: "operator"}):
                self.assertFalse(self.scan()["actions"])
            self.assertEqual(self.scan()["actions"][0]["slots"], 2)
            record = json.loads(self.control["metadata"][key])
            self.assertEqual(record["until"] - record["start"], 900)
            self.assertFalse(self.scan()["actions"])
            self.now += timedelta(minutes=16)
            with patch.dict(self.control["metadata"], {key: "operator"}):
                self.assertFalse(self.scan()["actions"])
                self.assertEqual(self.control["metadata"][key], "operator")
            self.assertEqual(self.scan()["actions"][0]["kind"], "restore")
            self.assertNotIn(key, self.control["metadata"])
            self.assertFalse(self.scan()["actions"])

    def test_expired_window_or_other_project_prevents_automated_recovery(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))
        self.control["metadata"][rsi.WORK_WINDOW_KEY] = json.dumps(
            dict(version=1, state="armed", mode="run_for", timezone="Asia/Shanghai",
                 pause_at=self.at(-10), armed_at=self.at(-70), duration_seconds=3600))
        self.assertTrue(self.scan()["hold"])
        self.assertFalse(self.writes)
        self.control["metadata"].pop(rsi.WORK_WINDOW_KEY)
        self.issue["workspace_id"] = "other"
        self.assertEqual(self.scan()["scanned"], 1)
        self.assertFalse(self.writes)

    def test_failed_authorization_never_writes_to_multica(self):
        self.items.append(dict(self.issue, id="other", identifier="T-2", labels=[], metadata=dict(mtw_native_scope=self.scope)))

        def revoked():
            raise ValueError("revoked")

        with self.assertRaisesRegex(ValueError, "revoked"):
            rsi.scan(self.home, self.state, self.api, self.now, scheduled=True, authorize=revoked)
        self.assertFalse(self.writes)

    def test_rotating_detail_budget(self):
        self.items = [dict(self.issue, id=str(i), identifier="T-" + str(i), labels=[]) for i in range(23)]
        first = self.scan()
        again = self.scan()
        self.assertEqual(first["unattended"], 3)
        self.assertEqual(len(first["issues"]), 20)
        self.assertEqual(len({row["issue"] for row in first["issues"] + again["issues"]}), 23)

    def test_high_token_or_no_speedup_does_not_qualify_for_repeating_adjustment(self):
        event = dict(at=self.now.timestamp()-100, baseline=dict(slow_seconds=1500, slow_tokens=80000))
        self.assertIsNone(rsi.assess_change(event, [(self.now, 800, 1234)]*2))
        self.assertTrue(rsi.assess_change(event, [(self.now, 800, 1234)]*3)["improved"])
        self.assertFalse(rsi.assess_change(event, [(self.now, 2000, 1234)]*3)["improved"])
        self.assertFalse(rsi.assess_change(event, [(self.now, 800, 81000)]*3)["improved"])

    def test_rule_binding_refuses_collaborators_and_extra_triggers(self):
        b = dict(agent="a", owner="o", project="p", workspace="w", autopilot="rule",
                 prompt="prompt", cron=setup.CRON, trigger="t")
        rule = dict(id="rule", title=setup.TITLE, project_id="p", workspace_id="w", created_by_type="member",
                    created_by_id="o", assignee_type="agent", assignee_id="a", execution_mode="run_only",
                    description="prompt")
        tr = dict(id="t", autopilot_id="rule", cron_expression=setup.CRON, timezone="Asia/Shanghai",
                  kind="schedule", enabled=True)
        doc = dict(autopilot=rule, triggers=[tr])
        self.assertEqual(setup.rule_info(b, lambda *a: doc), (rule, tr))
        for change in (dict(collaborators=["x"]), dict(triggers=[tr, tr]), dict(triggers=[dict(tr, enabled=False)])):
            with self.assertRaises(ValueError):
                setup.rule_info(b, lambda *a: dict(doc, **change))

