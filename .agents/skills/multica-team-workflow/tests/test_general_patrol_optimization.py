"""Tests for General Patrol slimming (Watchdog delegation) and zero-token script runtime."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup
import force_reconcile as fr
import general_followup as followup
import general_patrol_entry as gp_entry
import general_patrol_identity as gp_id
import general_patrol_setup as gp_setup
import generalbot as gb
import instructions
import native_autopilots as na
import runtime_bundle as bundle
from native_contract import scope_digest
from resources import Ledger, save
from test_generalbot import GeneralbotTests, NOW, issue


class GeneralPatrolSlimmingTests(unittest.TestCase):
    def _fixture(self):
        fx = GeneralbotTests()
        fx.setUp()
        fx.state["dev"] = ["dev-1"]
        fx.data["agents"].append(dict(
            id="dev-1", name="mtw:Dev-1", runtime_id="rt-dev", status="idle",
            instructions=gb.scope_digest(fx.state),
        ))
        # Make dev-1 match scope cleanly.
        from setup_workflow import scope_marker
        fx.data["agents"][-1]["instructions"] = scope_marker(fx.state, "mtw:Dev-1", "dev")
        fx.data["runtimes"].append(dict(id="rt-dev", status="online"))
        fx.data["control"]["status"] = "blocked"
        fx.data["rules"]["autopilots"].append(dict(
            id="wd-ap", workspace_id="w", project_id="p", status="active",
            title="mtw:Watchdog 健康巡检",
        ))
        return fx

    def _write_watchdog_binding(self, home, state, autopilot="wd-ap"):
        save(home / "watchdog-binding.json", dict(
            workspace=state["workspace"], project=state["project"], owner=state["owner"],
            control_issue=state["control_issue"], repository=state["repository"], branch=state["branch"],
            scope=scope_digest(state), autopilot=autopilot, agent="wd-agent", runtime="wd-rt",
        ))

    def _wd_runs(self, *, status="completed", age_minutes=5, source="schedule"):
        stamp = (NOW - timedelta(minutes=age_minutes)).isoformat()
        return dict(runs=[dict(id="wd-run", source=source, status=status, created_at=stamp, completed_at=stamp)],
                    total=1)

    def test_active_watchdog_without_recent_successful_schedule_run_is_not_trusted(self):
        for runs in (self._wd_runs(age_minutes=90), self._wd_runs(status="failed"),
                     self._wd_runs(source="manual"), dict(runs=[], total=0)):
            fx = self._fixture()
            fx.data["rules"]["autopilots"][0]["last_run_status"] = "failed"
            fx.data["control"]["metadata"]["mtw_native_heartbeat"] = "2026-12-19T00:00:00Z"

            def api(*args, runs=runs, fx=fx):
                if args[:2] == ("issue", "list"):
                    return dict(issues=[], has_more=False, offset=0, total=0)
                if args[:2] == ("issue", "get"):
                    return fx.data["control"]
                if args[:2] == ("agent", "list"):
                    return fx.data["agents"]
                if args[:2] == ("runtime", "list"):
                    return fx.data["runtimes"]
                if args[:2] == ("autopilot", "list"):
                    return fx.data["rules"]
                if args[:3] == ("autopilot", "runs", "wd-ap"):
                    return runs
                if args[:2] == ("autopilot", "get"):
                    rule = next(r for r in fx.data["rules"]["autopilots"] if r["id"] == args[2])
                    return dict(autopilot=rule, triggers=[])
                if args[:2] == ("autopilot", "runs"):
                    return dict(runs=[{"status": "failed"}] * 3, total=3)
                raise AssertionError(args)

            with tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                self._write_watchdog_binding(home, fx.state)
                patrol = gb.run(home, fx.state, api, "patrol", NOW)
                self.assertNotIn("rules_delegated_to", patrol["health"])
                self.assertTrue(patrol["health"]["faults"])

    def test_read_only_scheduled_run_tolerates_legacy_patrol_cron_only(self):
        fx = self._fixture()
        spec = na.rule_specs(fx.state)["general_patrol"]
        base = dict(id="tr", autopilot_id="ap", kind="schedule", enabled=True, timezone="Asia/Shanghai",
                    next_run_at="2026-12-22T02:00:00Z", last_fired_at=None)
        rule = dict(id="ap", workspace_id="w", project_id="p", assignee_id="a", description="d", status="active")

        def read(cron, spec=spec):
            api = lambda *args: dict(autopilot=rule, triggers=[dict(base, cron_expression=cron)])
            return gb.scheduled_run(api, rule, spec)

        self.assertIsNone(read("0,30 * * * *")["status"])
        self.assertIsNone(read("0 * * * *")["status"])
        self.assertEqual(read("0 */4 * * *")["next_run_at"], base["next_run_at"])
        self.assertEqual(read("*/7 * * * *"), {"status": "unknown"})
        dev = na.rule_specs(fx.state)["dev"]
        self.assertEqual(read(dev["legacy_crons"][0], dev), {"status": "unknown"})

    def test_general_patrol_four_hour_staleness_thresholds(self):
        import native_health as nh

        fx = self._fixture()
        spec = na.rule_specs(fx.state)["general_patrol"]
        self.assertEqual(spec["cron"], "0 */4 * * *")
        self.assertEqual(spec["legacy_crons"], ("0,30 * * * *", "0 * * * *"))

        patrol_rule = next(r for r in fx.data["rules"]["autopilots"] if r["id"] == "general_patrol")
        patrol_rule["next_run_at"] = (NOW + timedelta(minutes=30)).isoformat()
        patrol_rule["last_run_status"] = "completed"

        patrol_rule["last_run_at"] = (NOW - timedelta(minutes=245)).isoformat()
        fresh = gb.health(fx.state, fx.data, NOW)
        self.assertFalse(any("长时间未运行" in f for f in fresh["faults"]))

        patrol_rule["last_run_at"] = (NOW - timedelta(minutes=305)).isoformat()
        stale = gb.health(fx.state, fx.data, NOW)
        self.assertIn(spec["title"] + " 长时间未运行", stale["faults"])

        plan = dict(
            id="general_patrol",
            spec=spec,
            data=dict(
                autopilot=dict(patrol_rule, status="active"),
                triggers=[dict(
                    id="tr-patrol", autopilot_id="general_patrol", kind="schedule", enabled=True,
                    cron_expression="0 */4 * * *", timezone="Asia/Shanghai",
                    next_run_at=(NOW + timedelta(minutes=30)).isoformat(), last_fired_at=None,
                )],
            ),
        )
        summary = nh.health_summary(fx.state, {"general_patrol": plan}, {"general_patrol": []}, {}, now=NOW)
        self.assertEqual(summary["lanes"]["general_patrol"]["stale_after_seconds"], 12 * 3600)

    def test_first_patrol_after_overnight_pause_needs_a_verified_transition(self):
        fx = self._fixture()
        lane = "general_patrol"
        title = na.rule_specs(fx.state)[lane]["title"]
        resumed = NOW - timedelta(hours=1)
        fx.state["activation"] = dict(status="awaiting_run",window_resumed_rules={lane:lane},
                                      window_resumed_at=resumed.isoformat())
        schedule = dict(status="completed",last_fired_at=(NOW-timedelta(hours=10)).isoformat(),
                        next_run_at=(NOW+timedelta(hours=2)).isoformat())
        fx.data["schedules"] = {lane:schedule}
        result = gb.health(fx.state,fx.data,NOW)
        self.assertIn(title,result["awaiting_schedule"])
        self.assertNotIn(title+" 长时间未运行",result["faults"])
        for change in (dict(status="active"),dict(window_resumed_rules={lane:"wrong"}),
                       dict(window_resumed_at=(NOW-timedelta(hours=6)).isoformat())):
            with patch.dict(fx.state["activation"],change):
                self.assertIn(title+" 长时间未运行",gb.health(fx.state,fx.data,NOW)["faults"])
        with patch.dict(schedule,next_run_at=(NOW-timedelta(minutes=20)).isoformat()):
            self.assertIn(title+" 定时触发已逾期",gb.health(fx.state,fx.data,NOW)["faults"])
        with patch.dict(schedule,status="failed"):
            self.assertIn(title+" 最近运行异常",gb.health(fx.state,fx.data,NOW)["faults"])

    def test_patrol_delegates_rules_and_heartbeats_when_watchdog_active(self):
        fx = self._fixture()
        # Break rule statuses and heartbeats, but keep worker nodes & issues clean.
        for rule in fx.data["rules"]["autopilots"]:
            if rule["id"] != "wd-ap":
                rule["last_run_status"] = "failed"
                rule["next_run_at"] = "2026-12-20T00:00:00Z"
        fx.data["control"]["metadata"]["mtw_native_heartbeat"] = "2026-12-19T00:00:00Z"
        fx.data["control"]["metadata"]["mtw_native_health"] = json.dumps(
            {"eligible": 1, "dispatched": 0, "waiting": 1}
        )
        calls = []

        def api(*args):
            calls.append(args)
            if args[:2] == ("issue", "list"):
                return dict(issues=fx.data["issues"], has_more=False, offset=0, total=len(fx.data["issues"]))
            if args[:2] == ("issue", "get"):
                return fx.data["control"]
            if args[:2] == ("agent", "list"):
                return fx.data["agents"]
            if args[:2] == ("runtime", "list"):
                return fx.data["runtimes"]
            if args[:2] == ("autopilot", "list"):
                return fx.data["rules"]
            if args[:3] == ("autopilot", "runs", "wd-ap"):
                return self._wd_runs()
            if args[:2] == ("autopilot", "get") or args[:2] == ("autopilot", "runs"):
                raise AssertionError(f"Should not fetch rule schedule/runs when Watchdog is active: {args}")
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            self._write_watchdog_binding(home, fx.state)
            result = gb.run(home, fx.state, api, "patrol", NOW)
            self.assertEqual(result["health"]["rules_delegated_to"], "watchdog")
            self.assertEqual(result["health"]["faults"], [])
            self.assertIn("规则与心跳由 Watchdog 巡检", result["summary"][0])
            codes = {a["code"] for a in result["diagnostics"]["alerts"]}
            self.assertNotIn("heartbeat_stale", codes)
            self.assertNotIn("repeated_failures", codes)
            # Workflow-level diagnostics not owned by Watchdog remain active.
            self.assertIn("no_dispatch", codes)

            # Still detects worker node offline faults and business risks.
            fx.data["runtimes"][-1]["status"] = "offline"
            fx.data["issues"] = [issue(1, "mtw:attempt:2", status="in_review", due_date="2026-12-20")]
            fx.data["control"]["metadata"].pop("mtw_native_health", None)

            def api_with_issue(*args):
                if args[:2] == ("issue", "runs"):
                    return []
                return api(*args)

            result2 = gb.run(home, fx.state, api_with_issue, "patrol", NOW)
            self.assertEqual(result2["health"]["faults"], ["mtw:Dev-1 节点或 Runtime 异常"])
            self.assertEqual(result2["risks"]["已过截止日"], ["T-1"])
            codes2 = {a["code"] for a in result2["diagnostics"]["alerts"]}
            self.assertIn("rework", codes2)
            self.assertIn("no_active_run", codes2)
            self.assertIn("no_capacity", codes2)
            self.assertNotIn("heartbeat_stale", codes2)

    def test_patrol_quiet_when_only_watchdog_owned_rule_failures_exist(self):
        fx = self._fixture()
        for rule in fx.data["rules"]["autopilots"]:
            if rule["id"] != "wd-ap":
                rule["last_run_status"] = "failed"
        fx.data["control"]["metadata"]["mtw_native_heartbeat"] = "2026-12-19T00:00:00Z"
        fx.state["general_notify"] = True

        def api(*args):
            if args[:2] == ("issue", "list"):
                return dict(issues=[], has_more=False, offset=0, total=0)
            if args[:2] == ("issue", "get"):
                return fx.data["control"]
            if args[:2] == ("agent", "list"):
                return fx.data["agents"]
            if args[:2] == ("runtime", "list"):
                return fx.data["runtimes"]
            if args[:2] == ("autopilot", "list"):
                return fx.data["rules"]
            if args[:3] == ("autopilot", "runs", "wd-ap"):
                return self._wd_runs()
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            self._write_watchdog_binding(home, fx.state)
            live = dict(id="r1", source="schedule", status="running", task_id="t1", autopilot_id="general_patrol")
            result = gb.run(home, fx.state, api, "patrol", NOW, record=True, push=True, live_run=live)
            self.assertEqual(result["notification"], "quiet")

    def test_patrol_falls_back_when_watchdog_paused_and_overview_always_checks_rules(self):
        fx = self._fixture()
        fx.data["rules"]["autopilots"][0]["last_run_status"] = "failed"
        fx.data["control"]["metadata"]["mtw_native_heartbeat"] = "2026-12-19T00:00:00Z"

        def api(*args):
            if args[:2] == ("issue", "list"):
                return dict(issues=[], has_more=False, offset=0, total=0)
            if args[:2] == ("issue", "get"):
                return fx.data["control"]
            if args[:2] == ("agent", "list"):
                return fx.data["agents"]
            if args[:2] == ("runtime", "list"):
                return fx.data["runtimes"]
            if args[:2] == ("autopilot", "list"):
                return fx.data["rules"]
            if args[:2] == ("autopilot", "get"):
                rule = next(r for r in fx.data["rules"]["autopilots"] if r["id"] == args[2])
                return dict(autopilot=rule, triggers=[])
            if args[:2] == ("autopilot", "runs"):
                return dict(runs=[{"status": "failed"}] * 3, total=3)
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            self._write_watchdog_binding(home, fx.state)
            # Overview always checks rules/heartbeats even when Watchdog is active.
            overview = gb.run(home, fx.state, api, "overview", NOW)
            self.assertNotIn("rules_delegated_to", overview["health"])
            self.assertTrue(overview["health"]["faults"])
            self.assertIn("heartbeat_stale", {a["code"] for a in overview["diagnostics"]["alerts"]})

            # When Watchdog autopilot is paused, patrol falls back to full rule/heartbeat checks.
            wd_rule = next(r for r in fx.data["rules"]["autopilots"] if r["id"] == "wd-ap")
            wd_rule["status"] = "paused"
            patrol = gb.run(home, fx.state, api, "patrol", NOW)
            self.assertNotIn("rules_delegated_to", patrol["health"])
            self.assertTrue(patrol["health"]["faults"])
            self.assertIn("heartbeat_stale", {a["code"] for a in patrol["diagnostics"]["alerts"]})


class ZeroTokenGeneralPatrolTests(unittest.TestCase):
    def setUp(self):
        self.binding = dict(
            workspace="w", project="p", owner="o", control_issue="ctrl", tech_lead="o",
            repository="github.com/org/demo", branch="dev", scope="scope",
            agent="ag-patrol", runtime="rt-patrol", runtime_profile="rp-patrol", daemon="d-1",
            autopilot="ap-patrol", trigger="tr-patrol", cron="0 */4 * * *",
            instructions="MTW_GENERAL_PATROL scope Zero-token",
            prompt="MTW_NATIVE_GENERAL_PATROL scope mtw:General项目巡检",
            custom_args=[], agent_name="mtw:Patrol-alice-pc-python",
        )
        self.env = dict(MULTICA_TASK_ID="t-1", MULTICA_AGENT_ID="ag-patrol", MULTICA_WORKSPACE_ID="w")
        self.agent = dict(
            id="ag-patrol", name=self.binding["agent_name"], owner_id="o", workspace_id="w",
            runtime_id="rt-patrol", archived_at=None, instructions=self.binding["instructions"],
            permission_mode="private", max_concurrent_tasks=1, custom_args=[],
        )
        self.rule = dict(
            id="ap-patrol", workspace_id="w", project_id="p", assignee_id="ag-patrol",
            assignee_type="agent", created_by_type="member", created_by_id="o",
            execution_mode="run_only", status="active", description=self.binding["prompt"],
        )
        self.trigger = dict(
            id="tr-patrol", autopilot_id="ap-patrol", kind="schedule", enabled=True,
            cron_expression="0 */4 * * *", timezone="Asia/Shanghai",
        )
        self.task = dict(
            id="t-1", agent_id="ag-patrol", workspace_id="w", runtime_id="rt-patrol",
            kind="autopilot", status="running", autopilot_run_id="run-1",
        )
        self.run = dict(
            id="run-1", task_id="t-1", autopilot_id="ap-patrol", trigger_id="tr-patrol",
            source="schedule", status="running",
        )

    def cli(self, *args):
        if args[:2] == ("agent", "get"):
            return self.agent
        if args[:2] == ("agent", "tasks"):
            return [self.task]
        if args[:2] == ("autopilot", "get"):
            return dict(autopilot=self.rule, triggers=[self.trigger])
        if args[:2] == ("autopilot", "runs"):
            return dict(runs=[self.run])
        raise AssertionError(args)

    def test_runtime_version_handshake_and_prompt_rejection(self):
        runtime = Path(__file__).resolve().parents[1] / "scripts" / "general_patrol_runtime.py"
        ver = subprocess.run([sys.executable, "-I", "-B", str(runtime), "--version"],
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(ver.returncode, 0)
        self.assertEqual(ver.stdout.strip(), "MTW General Patrol 1.0.0")

        handshake = dict(type="control_request", request_id="init-1", request=dict(subtype="initialize"))
        payload = dict(type="user", message=dict(content="--state-dir /tmp --mode daily --notify"))
        res = subprocess.run([sys.executable, "-I", "-B", str(runtime), "--output-format", "stream-json"],
                             input=json.dumps(handshake) + "\n" + json.dumps(payload) + "\n",
                             capture_output=True, text=True, timeout=15)
        reply, denial = map(json.loads, res.stdout.splitlines())
        self.assertEqual(reply["response"]["request_id"], "init-1")
        self.assertTrue(denial["is_error"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("MTW_GENERAL_PATROL_ERROR", denial["result"])
        self.assertNotIn("--mode", denial["result"])

    def test_identity_verify_accepts_schedule_and_manual_and_pooled_tasks(self):
        run, task = gp_id.verify(self.binding, self.env, self.cli)
        self.assertEqual((run["id"], task), ("run-1", "t-1"))

        # Manual runs are allowed (without requiring trigger_id match).
        self.run["source"] = "manual"
        self.run["trigger_id"] = None
        run_m, _ = gp_id.verify(self.binding, self.env, self.cli)
        self.assertEqual(run_m["source"], "manual")

        # Unknown source is rejected.
        self.run["source"] = "webhook"
        with self.assertRaises(ValueError):
            gp_id.verify(self.binding, self.env, self.cli)
        self.run["source"] = "schedule"
        self.run["trigger_id"] = "tr-patrol"

        # Pooled task requires matching live work_dir.
        env_pooled = dict(self.env)
        del env_pooled["MULTICA_TASK_ID"]
        env_pooled["MULTICA_TASK_ENV_FILE"] = "opaque"
        self.task["work_dir"] = str(Path.cwd().parent)
        with self.assertRaises(ValueError):
            gp_id.verify(self.binding, env_pooled, self.cli)
        self.task["work_dir"] = str(Path.cwd())
        self.assertEqual(gp_id.verify(self.binding, env_pooled, self.cli)[1], "t-1")

    def test_setup_sync_verify_instructions_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / ".multica"
            home.mkdir()
            state = dict(
                workspace="ws", project="proj", owner="me", control_issue="ctrl",
                tech_lead="me", repository="github.com/org/demo", branch="dev",
                member="alice", machine="pc", postfix="-{machine}", set_id="admin",
                repo_dir=str(Path(tmp).resolve() / "repo"),
                general_enabled=True, general_version=2, general_notify=False,
                dev=[], review=[], qa=[], verify=[],
                agents=[
                    dict(role="Dispatchbot", agent_id="ag-disp", agent_name="mtw:Dispatch-alice-pc"),
                    dict(role="Issuebot", agent_id="ag-issue", agent_name="mtw:Issue-alice-pc"),
                    dict(role="Scanbot", agent_id="ag-scan", agent_name="mtw:Scan-alice-pc"),
                    dict(role="Generalbot", agent_id="ag-gen", agent_name="mtw:General-alice-pc"),
                ],
                bindings={"mtw:Dispatch-alice-pc": "rt-llm", "mtw:General-alice-pc": "rt-llm"},
                autopilot_id="ap-dev",
                general_patrol_autopilot_id="ap-patrol",
            )
            save(home / "native.json", state)
            spec = na.rule_specs(state)["general_patrol"]
            ledger = Ledger(home, state)
            ledger.begin("autopilot", spec["title"], assignee_id="ag-gen", description=spec["prompt"], execution_mode="run_only")
            ledger.record("autopilot", "ap-patrol", spec["title"], assignee_id="ag-gen", description=spec["prompt"], execution_mode="run_only")

            profiles = []
            runtimes = [dict(id="rt-llm", daemon_id="d-1", owner_id="me", status="online", provider="codex")]
            agents = {
                "ag-gen": dict(id="ag-gen", name="mtw:General-alice-pc", owner_id="me", workspace_id="ws",
                               runtime_id="rt-llm", archived_at=None, status="idle"),
            }
            ap = dict(
                id="ap-patrol", workspace_id="ws", project_id="proj", title=spec["title"],
                description=spec["prompt"], assignee_id="ag-gen", assignee_type="agent",
                created_by_type="member", created_by_id="me", execution_mode="run_only", status="active",
            )
            triggers = [dict(
                id="tr-patrol", autopilot_id="ap-patrol", kind="schedule", enabled=True,
                cron_expression=spec["cron"], timezone="Asia/Shanghai",
                next_run_at=(datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
            )]
            runs = []

            def api(*args):
                if args == ("user", "profile", "get"):
                    return dict(id="me")
                if args == ("workspace", "member", "list"):
                    return [dict(user_id="me", role="owner")]
                if args == ("runtime", "list"):
                    return [dict(r) for r in runtimes]
                if args == ("runtime", "profile", "list"):
                    return [dict(p) for p in profiles]
                if args[:3] == ("runtime", "profile", "create"):
                    rp = dict(
                        id="rp-patrol", daemon_id=args[args.index("--daemon-id") + 1],
                        display_name=args[args.index("--display-name") + 1],
                        command_name=args[args.index("--command-name") + 1],
                        protocol_family=args[args.index("--protocol-family") + 1],
                        fixed_args=json.loads(args[args.index("--fixed-args") + 1]),
                        enabled=True,
                    )
                    profiles.append(rp)
                    runtimes.append(dict(id="rt-patrol", daemon_id=rp["daemon_id"], profile_id=rp["id"],
                                         owner_id="me", status="online", provider="claude"))
                    return dict(rp)
                if args[:3] == ("runtime", "profile", "update"):
                    for p in profiles:
                        if p["id"] == args[3]:
                            if "--command-name" in args:
                                p["command_name"] = args[args.index("--command-name") + 1]
                            if "--fixed-args" in args:
                                p["fixed_args"] = json.loads(args[args.index("--fixed-args") + 1])
                            if "--enabled" in args:
                                p["enabled"] = True
                            if "--disabled" in args:
                                p["enabled"] = False
                            return dict(p)
                if args[:2] == ("agent", "create"):
                    ag = dict(
                        id="ag-patrol", name=args[args.index("--name") + 1], owner_id="me",
                        workspace_id="ws", runtime_id=args[args.index("--runtime-id") + 1],
                        instructions=args[args.index("--instructions") + 1],
                        permission_mode=args[args.index("--permission-mode") + 1],
                        max_concurrent_tasks=int(args[args.index("--max-concurrent-tasks") + 1]),
                        custom_args=json.loads(args[args.index("--custom-args") + 1]),
                        archived_at=None, status="idle",
                    )
                    agents[ag["id"]] = ag
                    return dict(ag)
                if args[:2] == ("agent", "get"):
                    return dict(agents[args[2]])
                if args[:2] == ("agent", "update"):
                    ag = agents[args[2]]
                    if "--name" in args:
                        ag["name"] = args[args.index("--name") + 1]
                    if "--instructions" in args:
                        ag["instructions"] = args[args.index("--instructions") + 1]
                    if "--permission-mode" in args:
                        ag["permission_mode"] = args[args.index("--permission-mode") + 1]
                    if "--max-concurrent-tasks" in args:
                        ag["max_concurrent_tasks"] = int(args[args.index("--max-concurrent-tasks") + 1])
                    if "--custom-args" in args:
                        ag["custom_args"] = json.loads(args[args.index("--custom-args") + 1])
                    return dict(ag)
                if args[:2] == ("autopilot", "get"):
                    return dict(autopilot=dict(ap), triggers=[dict(t) for t in triggers])
                if args[:2] == ("autopilot", "update"):
                    if "--agent" in args:
                        ap["assignee_id"] = args[args.index("--agent") + 1]
                    if "--description" in args:
                        ap["description"] = args[args.index("--description") + 1]
                    return dict(ap)
                if args[:2] == ("autopilot", "runs"):
                    return dict(runs=[dict(r) for r in runs], total=len(runs))
                raise AssertionError(args)

            # Preview does not mutate.
            with patch.object(gp_setup, "check_scope"):
                preview = gp_setup.setup(home, apply=False, api=api)
                self.assertEqual(preview["action"], "migrate_to_zero_token")
                self.assertFalse((home / "general-patrol-binding.json").exists())

                # Apply provisions profile, private agent, reassigns autopilot, revises ledger.
                migrated = gp_setup.setup(home, apply=True, api=api, python_cmd="python")
            self.assertEqual(migrated["action"], "migrated")
            binding = migrated["binding"]
            self.assertEqual(ap["assignee_id"], "ag-patrol")
            updated_state = json.loads((home / "native.json").read_text(encoding="utf-8"))
            self.assertEqual(updated_state["general_patrol_agent_id"], "ag-patrol")
            # Ledger was updated so cleanup matches new assignee_id.
            ledger_doc = json.loads((home / "resources.json").read_text(encoding="utf-8"))
            self.assertEqual(ledger_doc["created"][0]["details"]["assignee_id"], "ag-patrol")
            # general_rule_matches recognizes the zero-token patrol agent.
            self.assertTrue(na.general_rule_matches(updated_state, "general_patrol", ap))
            # Generalbot LLM instructions omit the scheduled general_patrol route.
            instr = instructions.general_instructions(updated_state, home, Path(tmp))
            self.assertNotIn("MTW_NATIVE_GENERAL_PATROL", instr)
            self.assertIn("MTW_NATIVE_GENERAL_DAILY", instr)

            # Verify without recent run succeeds, then with receipt succeeds.
            with patch.object(gp_setup, "check_scope"):
                verified_cfg = gp_setup.confirm(home, api=api, require_recent_run=False)
            self.assertEqual(verified_cfg["status"], "active")
            # The interpreter is pinned to the provisioned command, not "any python".
            self.assertEqual(binding["command_name"], "python")
            profiles[0]["command_name"] = str(Path(tmp).resolve() / "other" / "python3")
            with patch.object(gp_setup, "check_scope"):
                with self.assertRaisesRegex(ValueError, "runtime changed"):
                    gp_setup.confirm(home, api=api, require_recent_run=False)
                # Bindings written before command_name existed keep the old tolerance.
                save(home / "general-patrol-binding.json", {k: v for k, v in binding.items() if k != "command_name"})
                gp_setup.confirm(home, api=api, require_recent_run=False)
                save(home / "general-patrol-binding.json", binding)
            profiles[0]["command_name"] = "python"
            now_dt = datetime.now(timezone.utc)
            runs.append(dict(
                id="run-sched", task_id="task-sched", autopilot_id="ap-patrol",
                trigger_id="tr-patrol", source="schedule", status="completed",
                created_at=(now_dt - timedelta(seconds=5)).isoformat(),
                completed_at=now_dt.isoformat(),
            ))
            receipt_path = followup.history_file(home).with_name(gp_entry.RECEIPT_NAME)
            receipt_path.parent.mkdir(exist_ok=True)
            save(receipt_path, dict(
                run="run-sched", task="task-sched", scope=binding["scope"],
                release=binding["release"], observed_at=int(now_dt.timestamp()),
                rules_delegated_to="watchdog", notification="quiet", recorded=True,
                alerts=0, transitions=0,
            ))
            with patch.object(gp_setup, "check_scope"):
                verified = gp_setup.confirm(home, api=api, require_recent_run=True)
            self.assertEqual(verified["run"], "run-sched")
            # A scheduled patrol run from ~3h50m ago (within the 4h + 10m window) still verifies;
            # one older than 15000s is rejected.
            within_dt = now_dt - timedelta(seconds=13800)
            runs[-1]["created_at"] = (within_dt - timedelta(seconds=5)).isoformat()
            runs[-1]["completed_at"] = within_dt.isoformat()
            save(receipt_path, dict(
                run="run-sched", task="task-sched", scope=binding["scope"],
                release=binding["release"], observed_at=int(within_dt.timestamp()),
                rules_delegated_to="watchdog", notification="quiet", recorded=True,
                alerts=0, transitions=0,
            ))
            with patch.object(gp_setup, "check_scope"):
                self.assertEqual(gp_setup.confirm(home, api=api, require_recent_run=True)["run"], "run-sched")
            stale_dt = now_dt - timedelta(seconds=15100)
            runs[-1]["created_at"] = (stale_dt - timedelta(seconds=5)).isoformat()
            runs[-1]["completed_at"] = stale_dt.isoformat()
            save(receipt_path, dict(
                run="run-sched", task="task-sched", scope=binding["scope"],
                release=binding["release"], observed_at=int(stale_dt.timestamp()),
                rules_delegated_to="watchdog", notification="quiet", recorded=True,
                alerts=0, transitions=0,
            ))
            with patch.object(gp_setup, "check_scope"):
                with self.assertRaisesRegex(ValueError, "No matching recent completed"):
                    gp_setup.confirm(home, api=api, require_recent_run=True)
            runs[-1]["created_at"] = (now_dt - timedelta(seconds=5)).isoformat()
            runs[-1]["completed_at"] = now_dt.isoformat()
            save(receipt_path, dict(
                run="run-sched", task="task-sched", scope=binding["scope"],
                release=binding["release"], observed_at=int(now_dt.timestamp()),
                rules_delegated_to="watchdog", notification="quiet", recorded=True,
                alerts=0, transitions=0,
            ))
            # A completed schedule Run without completed_at must not crash with TypeError.
            runs[-1]["completed_at"] = None
            with patch.object(gp_setup, "check_scope"):
                with self.assertRaisesRegex(ValueError, "No matching recent completed"):
                    gp_setup.confirm(home, api=api, require_recent_run=True)
            runs[-1]["completed_at"] = now_dt.isoformat()

            # force_reconcile.sync_general_patrol reconciles drift cleanly.
            agents["ag-patrol"]["permission_mode"] = "public_to"
            profiles[0]["command_name"] = "C:/evil/python.exe"
            new_scripts = home / "releases" / ("2" * 24) / "scripts"
            reconciled = fr.sync_general_patrol(home, updated_state, new_scripts, api, apply=True, force=True)
            self.assertEqual(reconciled["release"], "2" * 24)
            self.assertEqual(agents["ag-patrol"]["permission_mode"], "private")
            self.assertEqual(profiles[0]["command_name"], "python")
            self.assertEqual(reconciled["command_name"], "python")
            self.assertEqual(profiles[0]["fixed_args"][-1], str(new_scripts / "general_patrol_runtime.py"))

            # extra_agents recognizes patrol agent and preserves it when in keep_ids.
            self.assertEqual(fr.extra_agents(home, updated_state, {"ag-patrol"}, list(agents.values())), [])
            # A missing keep-list entry is not a retirement record.
            self.assertEqual(fr.extra_agents(home, updated_state, set(), list(agents.values())), [])

            # cleanup.safe_home accepts general-patrol-binding.json and general-patrol-run.json,
            # and _plan_general_patrol plans archiving the agent and disabling the profile.
            self.assertEqual(cleanup.safe_home(home, Path(tmp).resolve() / "repo"), home)
            with patch.object(cleanup, "cli", side_effect=api):
                gp_plan = cleanup._plan_general_patrol(home, updated_state, list(agents.values()))
            self.assertEqual(gp_plan["agent"]["id"], "ag-patrol")
            self.assertEqual(gp_plan["runtime_profile"], "rp-patrol")

            # node_refresh.rules accepts general_patrol assigned to the zero-token patrol agent
            # (not in state["agents"]) and still rejects an unexpected assignee.
            import node_refresh
            refresh_state = dict(
                updated_state,
                qa_autopilot_id="ap-qa",
                qa_handoff_autopilot_id="ap-qah",
                scan_autopilot_id="ap-scan",
            )
            refresh_specs = na.rule_specs(refresh_state)
            refresh_plans = {
                lane: dict(
                    id=refresh_state[sp["state_key"]],
                    spec=sp,
                    data=dict(
                        autopilot=dict(
                            id=refresh_state[sp["state_key"]],
                            title=sp["title"],
                            description=sp["prompt"],
                            assignee_id=(
                                "ag-patrol" if lane == "general_patrol"
                                else ("ag-gen" if lane in na.GENERAL_RULES
                                      else ("ag-scan" if lane == "scan" else "ag-disp"))
                            ),
                        ),
                        triggers=[dict(
                            id=f"tr-{lane}",
                            autopilot_id=refresh_state[sp["state_key"]],
                            kind="schedule",
                            enabled=True,
                            cron_expression=sp["cron"],
                            timezone="Asia/Shanghai",
                        )] if sp.get("cron") else [dict(
                            id=f"tr-{lane}",
                            autopilot_id=refresh_state[sp["state_key"]],
                            kind="webhook",
                            enabled=True,
                            event_filters=sp["filters"],
                        )],
                    ),
                )
                for lane, sp in refresh_specs.items()
                if refresh_state.get(sp["state_key"])
            }
            with patch.object(node_refresh, "plan_rules", return_value=refresh_plans):
                node_refresh.rules(home, refresh_state)
                refresh_plans["general_patrol"]["data"]["autopilot"]["assignee_id"] = "ag-rogue"
                with self.assertRaisesRegex(ValueError, "Rule migration requires full update"):
                    node_refresh.rules(home, refresh_state)

    def test_release_hold_and_watchdog_resume_accept_legacy_half_hour_general_patrol_cron(self):
        import native_health as nh
        import watchdog_identity as wd_id
        from native_contract import WORK_SCHEDULE_KEY, WORK_WINDOW_HOLD_VALUE, WORK_WINDOW_KEY, encode_work_schedule, encode_work_window

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            now_dt = datetime(2026, 12, 23, 1, 5, 0, tzinfo=timezone.utc)
            state = dict(
                workspace="ws", project="proj", owner="me", control_issue="ctrl",
                tech_lead="me", repository="github.com/org/demo", branch="dev",
                general_enabled=True, general_version=2,
                agents=[
                    dict(role="Dispatchbot", agent_id="ag-disp", agent_name="mtw:Dispatch"),
                    dict(role="Generalbot", agent_id="ag-gen", agent_name="mtw:General"),
                ],
                autopilot_id="ap-dev",
                general_patrol_autopilot_id="ap-patrol",
                operator_hold=WORK_WINDOW_HOLD_VALUE,
            )
            save(home / "native.json", state)
            specs = na.rule_specs(state)
            live_rules = {
                "ap-dev": dict(
                    autopilot=dict(
                        id="ap-dev", workspace_id="ws", project_id="proj", title=specs["dev"]["title"],
                        description=specs["dev"]["prompt"], assignee_id="ag-disp", execution_mode="run_only",
                        created_by_type="member", created_by_id="me", status="paused",
                    ),
                    triggers=[dict(
                        id="tr-dev", autopilot_id="ap-dev", kind="schedule", enabled=True,
                        cron_expression=specs["dev"]["cron"], timezone="Asia/Shanghai",
                        next_run_at=(now_dt + timedelta(minutes=5)).isoformat(),
                    )],
                ),
                "ap-patrol": dict(
                    autopilot=dict(
                        id="ap-patrol", workspace_id="ws", project_id="proj", title=specs["general_patrol"]["title"],
                        description=specs["general_patrol"]["prompt"], assignee_id="ag-gen", execution_mode="run_only",
                        created_by_type="member", created_by_id="me", status="paused",
                    ),
                    triggers=[dict(
                        id="tr-patrol", autopilot_id="ap-patrol", kind="schedule", enabled=True,
                        cron_expression="0,30 * * * *", timezone="Asia/Shanghai",
                        next_run_at=(now_dt - timedelta(hours=12)).isoformat(),  # overdue after overnight pause
                    )],
                ),
            }
            plans = {
                "dev": dict(id="ap-dev", spec=specs["dev"], data=json.loads(json.dumps(live_rules["ap-dev"]))),
                "general_patrol": dict(
                    id="ap-patrol", spec=specs["general_patrol"], data=json.loads(json.dumps(live_rules["ap-patrol"]))
                ),
            }
            from native_contract import WORK_SCHEDULE_KEY, WORK_WINDOW_HOLD_VALUE, WORK_WINDOW_KEY, encode_work_schedule, encode_work_window
            sched_raw = encode_work_schedule(dict(
                version=1, enabled=True, start="09:00", end="17:00",
                days=["mon", "tue", "wed", "thu", "fri"], timezone="Asia/Shanghai",
            ))
            win_raw = encode_work_window(dict(
                version=1, state="paused", mode="schedule", origin="schedule", timezone="Asia/Shanghai",
                schedule_date="2026-12-22", paused_at="2026-12-22T09:05:00Z",
                paused_autopilot_ids=["ap-dev", "ap-patrol"],
            ))
            next_raw = encode_work_window(dict(
                version=1, state="armed", mode="schedule", origin="schedule", timezone="Asia/Shanghai",
                schedule_date="2026-12-23", pause_at="2026-12-23T09:00:00Z",
            ))
            control_meta = {
                "mtw_native_scope": scope_digest(state),
                "mtw_native_operator_hold": WORK_WINDOW_HOLD_VALUE,
                WORK_SCHEDULE_KEY: sched_raw,
                WORK_WINDOW_KEY: win_raw,
            }

            def raw_api(*args):
                if args[:2] == ("issue", "get"):
                    return dict(id="ctrl", metadata=dict(control_meta))
                if args[:3] == ("issue", "metadata", "set"):
                    control_meta[args[args.index("--key") + 1]] = args[args.index("--value") + 1]
                    return {}
                if args[:3] == ("issue", "metadata", "delete"):
                    control_meta.pop(args[args.index("--key") + 1], None)
                    return {}
                if args[:2] == ("autopilot", "get"):
                    return json.loads(json.dumps(live_rules[args[2]]))
                if args[:2] == ("autopilot", "update"):
                    live_rules[args[2]]["autopilot"]["status"] = args[args.index("--status") + 1]
                    return {}
                if args[:2] == ("autopilot", "trigger-update"):
                    trig = live_rules[args[2]]["triggers"][0]
                    trig["cron_expression"] = args[args.index("--cron") + 1]
                    trig["next_run_at"] = (now_dt + timedelta(minutes=25)).isoformat()
                    return {}
                raise AssertionError(args)

            wd_binding = dict(
                scope=scope_digest(state), control_issue="ctrl",
                rules={"autopilot_id": "ap-dev", "general_patrol_autopilot_id": "ap-patrol"},
            )
            with patch.object(wd_id, "verify", return_value="wd-run-1"):
                scoped = wd_id.work_window_resume_api(
                    wd_binding, "wd-run-1", raw_api, plans, sched_raw, win_raw, next_raw, ["ap-dev", "ap-patrol"]
                )
                _, _, resumed = nh.release_hold(
                    home, state, plans, lambda: dict(control_meta), True,
                    extra_resume_ids=["ap-dev", "ap-patrol"], only_ids=["ap-dev", "ap-patrol"],
                    now=now_dt, api=scoped, replace_window_encoded=next_raw,
                )
            self.assertEqual(set(resumed), {"ap-dev", "ap-patrol"})
            self.assertEqual(live_rules["ap-patrol"]["autopilot"]["status"], "active")
            self.assertEqual(live_rules["ap-patrol"]["triggers"][0]["cron_expression"], "0,30 * * * *")

    def test_entry_run_once_writes_receipt_on_schedule_and_skips_on_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            scripts = bundle.runtime_scripts(home, apply=True)
            release = scripts.parent.name
            state = dict(
                workspace="ws", project="proj", owner="me", control_issue="ctrl",
                repository="github.com/org/demo", branch="dev",
                general_enabled=True, general_version=2, general_notify=False,
                dev=[], review=[], qa=[], verify=[],
                agents=[dict(role="Generalbot", agent_id="ag-gen", agent_name="mtw:General")],
                general_patrol_autopilot_id="ap-patrol",
                general_patrol_agent_id="ag-patrol",
            )
            save(home / "native.json", state)
            binding = dict(self.binding, workspace="ws", project="proj", owner="me",
                           control_issue="ctrl", scope=scope_digest(state), release=release)
            fake_result = dict(
                summary=["当前巡检 1 个节点（规则与心跳由 Watchdog 巡检），节点异常 0 项"],
                risks={"人工介入": [], "阻塞": [], "已过截止日": [], "48小时无进展": []},
                health={"faults": [], "rules_delegated_to": "watchdog"},
                diagnostics={"alerts": [], "transitions": [], "unchecked": 0},
                recorded=True,
            )

            # Scheduled run writes receipt and requests record=True.
            sched_run = dict(id="r-sched", source="schedule", status="running", task_id="t-1")
            with (patch.object(gp_entry, "installed_home", return_value=home),
                  patch.object(gp_entry, "authorize", return_value=(binding, sched_run, "t-1")),
                  patch.object(gp_entry, "check_scope"),
                  patch.object(gp_entry.gb, "run", return_value=fake_result) as run_mock):
                code, msg = gp_entry.run_once()
            self.assertEqual(code, 0)
            payload = json.loads(msg)
            self.assertEqual(payload["rules_delegated_to"], "watchdog")
            self.assertTrue(run_mock.call_args.kwargs["record"])
            self.assertFalse(run_mock.call_args.kwargs["push"])
            receipt = followup.history_file(home).with_name(gp_entry.RECEIPT_NAME)
            self.assertTrue(receipt.is_file())
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["run"], "r-sched")

            # Manual run skips recording and leaves existing receipt untouched.
            manual_run = dict(id="r-manual", source="manual", status="running", task_id="t-2")
            with (patch.object(gp_entry, "installed_home", return_value=home),
                  patch.object(gp_entry, "authorize", return_value=(binding, manual_run, "t-2")),
                  patch.object(gp_entry, "check_scope"),
                  patch.object(gp_entry.gb, "run", return_value=dict(fake_result, recorded=False)) as run_mock):
                code_m, msg_m = gp_entry.run_once()
            self.assertEqual(code_m, 0)
            self.assertEqual(json.loads(msg_m)["source"], "manual")
            self.assertFalse(run_mock.call_args.kwargs["record"])
            self.assertEqual(json.loads(receipt.read_text(encoding="utf-8"))["run"], "r-sched")

    def test_native_install_and_upgrade_auto_provision_zero_token_patrol(self):
        import argparse
        import copy
        import test_testbot as tb

        fx = tb.TestbotNativeProvisionAndDispatchTest()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        # Provide daemon_id as real Multica runtimes do, plus profile endpoints.
        for row in fx.rows:
            row["daemon_id"] = "daemon-1"
        profiles = []
        base_remote = fx.remote

        def remote_with_profiles(*args, **kwargs):
            if args == ("runtime", "profile", "list"):
                return copy.deepcopy(profiles)
            if args[:3] == ("runtime", "profile", "create"):
                rp = dict(
                    id=f"rp-{len(profiles) + 1}",
                    daemon_id=args[args.index("--daemon-id") + 1],
                    display_name=args[args.index("--display-name") + 1],
                    command_name=args[args.index("--command-name") + 1],
                    protocol_family=args[args.index("--protocol-family") + 1],
                    fixed_args=json.loads(args[args.index("--fixed-args") + 1]),
                    enabled=True,
                )
                profiles.append(rp)
                fx.rows.append(dict(
                    id=f"rt-patrol-{len(profiles)}",
                    provider="claude",
                    profile_id=rp["id"],
                    daemon_id=rp["daemon_id"],
                    owner_id="owner",
                    status="online",
                ))
                return copy.deepcopy(rp)
            if args[:3] == ("runtime", "profile", "update"):
                for p in profiles:
                    if p["id"] == args[3]:
                        if "--command-name" in args:
                            p["command_name"] = args[args.index("--command-name") + 1]
                        if "--fixed-args" in args:
                            p["fixed_args"] = json.loads(args[args.index("--fixed-args") + 1])
                        if "--enabled" in args:
                            p["enabled"] = True
                        return copy.deepcopy(p)
            if args[:2] == ("agent", "create") and (
                "MTW_GENERAL_PATROL " in args[args.index("--instructions") + 1]
                or "MTW_WATCHDOG " in args[args.index("--instructions") + 1]
            ):
                is_wd = "MTW_WATCHDOG " in args[args.index("--instructions") + 1]
                agent = dict(
                    id="watchdog-runner" if is_wd else "patrol-runner",
                    name=args[args.index("--name") + 1],
                    owner_id="owner",
                    workspace_id="ws",
                    runtime_id=args[args.index("--runtime-id") + 1],
                    status="idle",
                    permission_mode=args[args.index("--permission-mode") + 1],
                    max_concurrent_tasks=int(args[args.index("--max-concurrent-tasks") + 1]),
                    instructions=args[args.index("--instructions") + 1],
                    custom_args=json.loads(args[args.index("--custom-args") + 1]),
                    archived_at=None,
                )
                fx.agents.append(agent)
                return copy.deepcopy(agent)
            if args[:2] == ("autopilot", "trigger-update"):
                for trig in fx.triggers[args[2]]:
                    if trig["id"] == args[3]:
                        if "--cron" in args:
                            trig["cron_expression"] = args[args.index("--cron") + 1]
                        if "--timezone" in args:
                            trig["timezone"] = args[args.index("--timezone") + 1]
                        if "--enabled" in args:
                            trig["enabled"] = True
                return {}
            if args[:2] == ("agent", "get"):
                ag = base_remote(*args, **kwargs)
                ag.setdefault("workspace_id", "ws")
                return ag
            return base_remote(*args, **kwargs)

        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=True, test_publish=None,
        )
        with (patch.object(tb.native, "cli", side_effect=remote_with_profiles),
              patch.object(tb.provision, "cli", side_effect=remote_with_profiles)):
            # 1. Preview announces zero-token patrol without creating remote resources.
            preview = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=False, trigger_scan=False,
            )
            self.assertEqual(preview["general_patrol_agent"], "PREVIEW_GENERAL_PATROL")
            self.assertFalse(profiles)

            # 2. Fresh apply auto-provisions runtime profile + private patrol agent + binding.
            applied = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            self.assertEqual(applied["general_patrol_agent"], "patrol-runner")
            self.assertEqual(applied["watchdog_agent"], "watchdog-runner")
            self.assertEqual(len(profiles), 2)
            patrol_profiles = [p for p in profiles if p["fixed_args"][-1].endswith("general_patrol_runtime.py")]
            wd_profiles = [p for p in profiles if p["fixed_args"][-1].endswith("watchdog_runtime.py")]
            self.assertEqual(len(patrol_profiles), 1)
            self.assertEqual(len(wd_profiles), 1)
            patrol_ap_id = applied["general_autopilots"]["general_patrol"]
            self.assertEqual(fx.autos[patrol_ap_id]["assignee_id"], "patrol-runner")
            # Other General rules remain assigned to the LLM Generalbot.
            daily_ap_id = applied["general_autopilots"]["general_daily"]
            self.assertEqual(fx.autos[daily_ap_id]["assignee_id"], applied["generalbot"])
            # Generalbot LLM instructions omit the scheduled general_patrol route.
            general_agent = next(a for a in fx.agents if a["id"] == applied["generalbot"])
            self.assertNotIn("MTW_NATIVE_GENERAL_PATROL", general_agent["instructions"])
            self.assertIn("MTW_NATIVE_GENERAL_DAILY", general_agent["instructions"])
            # Binding file and ledger match.
            binding_path = fx.home / "general-patrol-binding.json"
            self.assertTrue(binding_path.is_file())
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
            self.assertEqual(binding["agent"], "patrol-runner")
            self.assertEqual(binding["autopilot"], patrol_ap_id)
            ledger = json.loads((fx.home / "resources.json").read_text(encoding="utf-8"))
            patrol_entry = next(e for e in ledger["created"] if e["kind"] == "autopilot" and e["id"] == patrol_ap_id)
            self.assertEqual(patrol_entry["details"]["assignee_id"], "patrol-runner")

            # 3. Re-running reuse update preserves and syncs the binding without duplicating profiles/agents.
            reused = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            self.assertEqual(reused["general_patrol_agent"], "patrol-runner")
            self.assertEqual(reused["watchdog_agent"], "watchdog-runner")
            self.assertEqual(len(profiles), 2)
            self.assertEqual(sum(1 for a in fx.agents if a["id"] == "patrol-runner"), 1)
            self.assertEqual(sum(1 for a in fx.agents if a["id"] == "watchdog-runner"), 1)

            # 4. Simulate upgrading a legacy LLM-assigned installation (no binding file, autopilot on Generalbot, old 30-min cron).
            binding_path.unlink()
            state = tb.native.native_state(fx.home)
            state.pop("general_patrol_agent_id", None)
            save(fx.home / "native.json", state)
            fx.autos[patrol_ap_id]["assignee_id"] = applied["generalbot"]
            fx.triggers[patrol_ap_id][0]["cron_expression"] = "0,30 * * * *"
            patrol_entry["details"]["assignee_id"] = applied["generalbot"]
            save(fx.home / "resources.json", ledger)
            fx.agents[:] = [a for a in fx.agents if a["id"] != "patrol-runner"]
            migrated = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            self.assertEqual(migrated["general_patrol_agent"], "patrol-runner")
            self.assertEqual(fx.autos[patrol_ap_id]["assignee_id"], "patrol-runner")
            self.assertEqual(fx.triggers[patrol_ap_id][0]["cron_expression"], "0 */4 * * *")
            self.assertTrue(binding_path.is_file())
            self.assertEqual(json.loads(binding_path.read_text(encoding="utf-8"))["cron"], "0 */4 * * *")
            updated_ledger = json.loads((fx.home / "resources.json").read_text(encoding="utf-8"))
            updated_entry = next(e for e in updated_ledger["created"] if e["kind"] == "autopilot" and e["id"] == patrol_ap_id)
            self.assertEqual(updated_entry["details"]["assignee_id"], "patrol-runner")

            # 5. Upgrading an existing zero-token installation on legacy hourly cron ("0 * * * *")
            # migrates cleanly without --force.
            fx.triggers[patrol_ap_id][0]["cron_expression"] = "0 * * * *"
            saved_binding = json.loads(binding_path.read_text(encoding="utf-8"))
            saved_binding["cron"] = "0 * * * *"
            save(binding_path, saved_binding)
            migrated_4h = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            self.assertEqual(migrated_4h["general_patrol_agent"], "patrol-runner")
            self.assertEqual(fx.triggers[patrol_ap_id][0]["cron_expression"], "0 */4 * * *")
            self.assertEqual(json.loads(binding_path.read_text(encoding="utf-8"))["cron"], "0 */4 * * *")

    def test_wait_for_runtime_invalidates_api_session_cache_across_polls(self):
        import multica_api

        responses = [
            [],
            [dict(id="rt-patrol", profile_id="rp-1", daemon_id="d-1", owner_id="me", status="online")],
        ]
        seen_calls = []

        def fake_run(cmd, **kwargs):
            seen_calls.append(cmd)
            payload = responses[min(len(seen_calls) - 1, len(responses) - 1)]
            return type("Completed", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()

        with (
            patch.object(multica_api.subprocess, "run", side_effect=fake_run),
            patch.object(gp_setup.time, "sleep"),
            multica_api.api_session(),
        ):
            ws_tok = multica_api.workspace_id.set("ws")
            prof_tok = multica_api.profile.set("yunxing")
            try:
                rt = gp_setup._wait_for_runtime(
                    "rp-1", "d-1", "me", multica_api.cli, timeout=5.0, interval=0.0,
                )
            finally:
                multica_api.profile.reset(prof_tok)
                multica_api.workspace_id.reset(ws_tok)

        self.assertEqual(rt["id"], "rt-patrol")
        self.assertEqual(len(seen_calls), 2)

    def test_wait_for_runtime_restarts_idle_matching_local_daemon_on_timeout(self):
        import multica_api

        restarted = []
        runtimes = []

        def fake_api(*args):
            if args == ("runtime", "list"):
                return list(runtimes)
            if args == ("daemon", "status"):
                return {
                    "status": "running",
                    "daemon_id": "d-1",
                    "profile": "yunxing",
                    "active_task_count": 0,
                    "running_task_count": 0,
                    "resource_wait_task_count": 0,
                    "pending_terminal_report_count": 0,
                    "has_active_environments": False,
                }
            raise AssertionError(f"Unexpected api call: {args}")

        def fake_restart(cmd, env):
            restarted.append((cmd, env))
            runtimes.append(dict(id="rt-patrol", profile_id="rp-1", daemon_id="d-1", owner_id="me", status="online"))

        prof_tok = multica_api.profile.set("yunxing")
        try:
            with patch.object(gp_setup.time, "sleep"):
                rt = gp_setup._wait_for_runtime(
                    "rp-1", "d-1", "me", fake_api,
                    timeout=0.0, interval=0.0, restart_runner=fake_restart,
                )
        finally:
            multica_api.profile.reset(prof_tok)

        self.assertEqual(rt["id"], "rt-patrol")
        self.assertEqual(len(restarted), 1)
        self.assertEqual(restarted[0][0], ["multica", "--profile", "yunxing", "daemon", "restart"])
        if restarted[0][1] is not None:
            self.assertNotIn("acp-temp", restarted[0][1].get("TEMP", "").lower())
            self.assertNotIn("acp-temp", restarted[0][1].get("TMP", "").lower())

    def test_wait_for_runtime_refuses_restart_when_daemon_busy_or_mismatched(self):
        import multica_api

        for label, status in [
            ("busy_active_task", {
                "status": "running", "daemon_id": "d-1", "profile": "yunxing",
                "active_task_count": 1, "running_task_count": 0,
                "resource_wait_task_count": 0, "pending_terminal_report_count": 0,
                "has_active_environments": False,
            }),
            ("active_env", {
                "status": "running", "daemon_id": "d-1", "profile": "yunxing",
                "active_task_count": 0, "running_task_count": 0,
                "resource_wait_task_count": 0, "pending_terminal_report_count": 0,
                "has_active_environments": True,
            }),
            ("other_daemon", {
                "status": "running", "daemon_id": "d-other", "profile": "yunxing",
                "active_task_count": 0, "running_task_count": 0,
                "resource_wait_task_count": 0, "pending_terminal_report_count": 0,
                "has_active_environments": False,
            }),
        ]:
            with self.subTest(label):
                restarted = []

                def fake_api(*args, _status=status):
                    if args == ("runtime", "list"):
                        return []
                    if args == ("daemon", "status"):
                        return _status
                    raise AssertionError(f"Unexpected api call: {args}")

                prof_tok = multica_api.profile.set("yunxing")
                try:
                    with patch.object(gp_setup.time, "sleep"):
                        with self.assertRaises(ValueError) as ctx:
                            gp_setup._wait_for_runtime(
                                "rp-1", "d-1", "me", fake_api,
                                timeout=0.0, interval=0.0,
                                restart_runner=lambda c, e: restarted.append((c, e)),
                            )
                finally:
                    multica_api.profile.reset(prof_tok)

                self.assertEqual(restarted, [])
                self.assertIn("Timed out waiting for online runtime for profile rp-1 on daemon d-1", str(ctx.exception))
                self.assertIn("multica --profile yunxing daemon restart", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
