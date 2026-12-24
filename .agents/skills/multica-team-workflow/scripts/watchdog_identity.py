"""Fail-closed identity checks for a dedicated Multica watchdog task.

Identity alone does not authorize administrative mutations. A caller must also
use an independently scoped capability for every privileged action.
"""


import json
import os
from pathlib import Path


def task_id(binding, env, cli):
    """Pooled runtimes give the CLI the task session, not the shell's task ID."""
    if (env.get("MULTICA_AGENT_ID") != binding["agent"]
            or env.get("MULTICA_WORKSPACE_ID") != binding["workspace"]):
        raise ValueError("Wrong watchdog task identity")
    if env.get("MULTICA_TASK_ID"):
        return env["MULTICA_TASK_ID"]
    if not env.get("MULTICA_TASK_ENV_FILE"):
        raise ValueError("Missing watchdog session")
    # Only the CLI consumes the task environment. Never open or log the file.
    tasks = cli("agent", "tasks", binding["agent"], "--limit", "100")
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks") or tasks.get("items") or []
    running = [r for r in (tasks or []) if isinstance(r, dict) and r.get("status") == "running" and r.get("agent_id") == binding["agent"]]
    if (len(running) != 1 or not running[0].get("work_dir")
            or Path(running[0]["work_dir"]).resolve() != Path.cwd().resolve() or not running[0].get("id")):
        raise ValueError("Ambiguous watchdog work directory")
    return running[0]["id"]


def verify(binding, env, cli):
    """Verify the pinned owner, agent, runtime, project and active scheduled Run."""
    required = ("workspace", "project", "owner", "agent", "runtime", "autopilot", "trigger", "instructions", "prompt", "cron")
    if not isinstance(binding, dict) or any(not isinstance(binding.get(k), str) or not binding[k] for k in required):
        raise ValueError("Incomplete watchdog binding")
    task = task_id(binding, env, cli)
    agent = cli("agent", "get", binding["agent"])
    if (agent.get("permission_mode") != "private" or agent.get("max_concurrent_tasks") != 1
            or agent.get("instructions") != binding["instructions"] or (agent.get("custom_args") or []) != binding["custom_args"]
            or agent.get("id") != binding["agent"] or agent.get("owner_id") != binding["owner"]
            or agent.get("workspace_id") != binding["workspace"]
            or agent.get("runtime_id") != binding["runtime"] or agent.get("archived_at")):
        raise ValueError("Wrong watchdog agent binding")
    detail = cli("autopilot", "get", binding["autopilot"])
    rule = detail["autopilot"]
    if (rule.get("description") != binding["prompt"] or detail.get("collaborators")
            or rule.get("id") != binding["autopilot"] or rule.get("workspace_id") != binding["workspace"]
            or rule.get("project_id") != binding["project"] or rule.get("assignee_id") != binding["agent"]
            or rule.get("assignee_type") != "agent" or rule.get("created_by_type") != "member"
            or rule.get("created_by_id") != binding["owner"] or rule.get("execution_mode") != "run_only"
            or rule.get("status") != "active"):
        raise ValueError("Wrong watchdog automation binding")
    triggers = [t for t in detail.get("triggers", []) if t.get("id") == binding["trigger"]]
    if (len(detail["triggers"]) != 1 or len(triggers) != 1 or triggers[0].get("autopilot_id") != binding["autopilot"]
            or triggers[0].get("cron_expression") != binding["cron"] or triggers[0].get("timezone") != "Asia/Shanghai"
            or triggers[0].get("kind") != "schedule" or triggers[0].get("enabled") is not True):
        raise ValueError("Wrong watchdog schedule")
    tasks = cli("agent", "tasks", binding["agent"], "--limit", "100")
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks") or tasks.get("items") or []
    found = [row for row in (tasks or []) if isinstance(row, dict) and row.get("id") == task]
    if len(found) != 1:
        raise ValueError("Watchdog task unavailable")
    current = found[0]
    if (current.get("agent_id") != binding["agent"] or current.get("workspace_id") != binding["workspace"]
            or current.get("runtime_id") != binding["runtime"] or current.get("kind") != "autopilot"
            or current.get("status") != "running"):
        raise ValueError("Wrong watchdog task")
    page = cli("autopilot", "runs", binding["autopilot"], "--limit", "100")
    matches = [row for row in page["runs"] if row.get("task_id") == task]
    if len(matches) != 1:
        raise ValueError("Watchdog Run unavailable")
    run = matches[0]
    if (not run.get("id") or run.get("id") != current.get("autopilot_run_id") or run.get("autopilot_id") != binding["autopilot"]
            or run.get("trigger_id") != binding["trigger"] or run.get("source") != "schedule"
            or run.get("status") != "running"):
        raise ValueError("Wrong watchdog Run")
    return run["id"]


def pinned_rules(state):
    retired_keys = {
        "retired_ci_autopilot_id",
        "retired_scan_autopilot_id",
        "retired_test_autopilot_id",
        "retired_qa_handoff_autopilot_id",
    }
    return {
        key: value
        for key, value in state.items()
        if (key == "autopilot_id" or key.endswith("_autopilot_id")) and value and key not in retired_keys
    }


def authorize(home, state, cli):
    from multica_api import load, workspace_id, profile
    from runtime_bundle import installed_home
    path = home / "watchdog-binding.json"
    if installed_home(__file__) != home or path.resolve() != path:
        raise ValueError("Unpinned watchdog installation")
    binding = load(path)
    from native_contract import scope_digest
    if (binding["scope"] != scope_digest(state) or binding["release"] != Path(__file__).resolve().parents[1].name
            or any(binding[k] != state[k] for k in ("workspace", "project", "owner", "control_issue",
                                                    "repository", "branch", "tech_lead"))
            or binding["rules"] != pinned_rules(state) or binding["autopilot"] in binding["rules"].values()
            or binding["agent"] in {a["agent_id"] for a in state["agents"]}):
        raise ValueError("Watchdog installation changed")
    workspace_id.set(binding["workspace"])
    profile.set(None)
    run = verify(binding, os.environ, cli)
    members = cli("workspace", "member", "list")
    if [m["role"] for m in members if m.get("user_id") == binding["owner"]] not in (["owner"], ["admin"]):
        raise ValueError("Watchdog owner no longer administers workspace")
    return binding, run, task_id(binding, os.environ, cli)


def recovery_api(binding, run, cli, plans, receipt, wanted=()):
    """Only pass exact operations for the witnessed incident, using task CLI credentials."""
    record = json.loads(receipt)
    targets = set(wanted)
    if (record.get("phase") != "paused" or not record.get("id") or record.get("scope") != binding["scope"]
            or not record.get("paused") or len(record["paused"]) != len(set(record["paused"]))
            or record.get("kind") != ("backlog" if targets else "quota")
            or not set(record["paused"]) <= set(binding["rules"].values())
            or (targets and targets != set(record["paused"]))):
        raise ValueError("Wrong protection receipt")
    control = binding["control_issue"]
    allowed = {("issue", "metadata", "delete", control, "--key", "mtw_native_protection")}
    if targets:
        allowed.add(("issue", "metadata", "delete", control, "--key", "mtw_native_operator_hold"))
        for field, value in (("mtw_native_activation", "awaiting_run"), ("mtw_native_activation", "paused"),
                             ("mtw_native_operator_hold", "protection")):
            allowed.add(("issue", "metadata", "set", control, "--key", field, "--type", "string", "--value", value))
        for lane, plan in plans.items():
            rid = plan["id"]
            if rid not in targets:
                continue
            for status in ("active", "paused"):
                allowed.add(("autopilot", "update", rid, "--status", status))
            if plan["spec"].get("cron"):
                trigger, = plan["data"]["triggers"]
                allowed_crons = {plan["spec"]["cron"]}
                if lane == "general_patrol":
                    allowed_crons.update(plan["spec"].get("legacy_crons") or ())
                for cron in allowed_crons:
                    allowed.add(("autopilot", "trigger-update", rid, trigger["id"], "--cron",
                                 cron, "--timezone", "Asia/Shanghai"))

    def scoped(*args):
        if (args == ("autopilot", "list") or args == ("issue", "get", control)
                or (len(args) == 3 and args[:2] == ("autopilot", "get") and args[2] in binding["rules"].values())):
            return cli(*args)
        is_drain_report_delete = (
            len(args) == 6 and args[:5] == ("issue", "metadata", "delete", control, "--key")
            and isinstance(args[5], str) and args[5].startswith("mtw_drain_report.")
        )
        if (args not in allowed and not is_drain_report_delete) or verify(binding, os.environ, cli) != run:
            raise ValueError("Unauthorized watchdog write")
        meta = cli("issue", "get", control)["metadata"]
        if (meta.get("mtw_native_scope") != binding["scope"] or meta.get("mtw_native_protection") != receipt
                or (args[:2] == ("autopilot", "update") and args[-1] == "active"
                    and meta.get("mtw_native_operator_hold") != "protection")
                or any(meta.get(k) for k in ("mtw_admin_transfer", "mtw_native_maintenance"))
                or meta.get("mtw_native_operator_hold") not in (None, "protection")
                or (targets and any(k in meta for k in ("mtw_native_work_window", "mtw_native_merge_slot")))):
            raise ValueError("Watchdog protection changed")
        return cli(*args)
    return scoped


def work_window_resume_api(binding, run, cli, plans, schedule_raw, window_raw, next_window_encoded, wanted):
    """Scoped capability allowing Watchdog to resume rules paused by a recurring work window."""
    from native_autopilots import PROJECT_REPORTS
    from native_contract import (
        WORK_SCHEDULE_KEY,
        WORK_WINDOW_HOLD_VALUE,
        WORK_WINDOW_KEY,
        parse_work_schedule,
        parse_work_window,
    )

    schedule = parse_work_schedule(schedule_raw)
    window = parse_work_window(window_raw)
    next_window = parse_work_window(next_window_encoded)
    targets = set(wanted)
    report_ids = {p["id"] for lane, p in plans.items() if lane in PROJECT_REPORTS}
    if (not schedule or not schedule["enabled"]
            or not window or window.get("state") != "paused" or window.get("mode") == "pause_now"
            or not next_window or next_window.get("state") != "armed" or next_window.get("mode") != "schedule"
            or not targets or targets & report_ids
            or not targets <= set(window.get("paused_autopilot_ids") or [])
            or not targets <= set(binding["rules"].values())):
        raise ValueError("Wrong work window resume authorization")
    control = binding["control_issue"]
    allowed = {
        ("issue", "metadata", "delete", control, "--key", "mtw_native_operator_hold"),
        ("issue", "metadata", "set", control, "--key", "mtw_native_operator_hold", "--type", "string", "--value", WORK_WINDOW_HOLD_VALUE),
        ("issue", "metadata", "set", control, "--key", "mtw_native_activation", "--type", "string", "--value", "awaiting_run"),
        ("issue", "metadata", "set", control, "--key", "mtw_native_activation", "--type", "string", "--value", "paused"),
        ("issue", "metadata", "set", control, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", next_window_encoded),
        ("issue", "metadata", "set", control, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", window_raw),
    }
    for lane, plan in plans.items():
        rid = plan["id"]
        if rid not in targets:
            continue
        for status in ("active", "paused"):
            allowed.add(("autopilot", "update", rid, "--status", status))
        if "cron" in plan["spec"] and plan["spec"]["cron"]:
            trigger, = plan["data"]["triggers"]
            allowed_crons = {plan["spec"]["cron"]}
            if lane == "general_patrol":
                allowed_crons.update(plan["spec"].get("legacy_crons") or ())
            for cron in allowed_crons:
                allowed.add(("autopilot", "trigger-update", rid, trigger["id"], "--cron",
                             cron, "--timezone", "Asia/Shanghai"))

    def scoped(*args):
        if (args == ("autopilot", "list") or args == ("issue", "get", control)
                or (len(args) == 3 and args[:2] == ("autopilot", "get") and args[2] in binding["rules"].values())):
            return cli(*args)
        is_drain_report_delete = (
            len(args) == 6 and args[:5] == ("issue", "metadata", "delete", control, "--key")
            and isinstance(args[5], str) and args[5].startswith("mtw_drain_report.")
        )
        if (args not in allowed and not is_drain_report_delete) or verify(binding, os.environ, cli) != run:
            raise ValueError("Unauthorized watchdog write")
        meta = cli("issue", "get", control).get("metadata") or {}
        if (meta.get("mtw_native_scope") != binding["scope"]
                or meta.get(WORK_SCHEDULE_KEY) != schedule_raw
                or meta.get(WORK_WINDOW_KEY) not in (window_raw, next_window_encoded)
                or any(meta.get(k) for k in ("mtw_admin_transfer", "mtw_native_maintenance",
                                             "mtw_native_protection", "mtw_native_merge_slot"))
                or meta.get("mtw_native_operator_hold") not in (None, WORK_WINDOW_HOLD_VALUE)
                or (((args[:2] == ("autopilot", "update") and args[-1] == "active")
                     or (args[:3] == ("issue", "metadata", "set") and WORK_WINDOW_KEY in args and next_window_encoded in args))
                    and meta.get("mtw_native_operator_hold") != WORK_WINDOW_HOLD_VALUE)):
            raise ValueError("Watchdog work window state changed")
        return cli(*args)
    return scoped
