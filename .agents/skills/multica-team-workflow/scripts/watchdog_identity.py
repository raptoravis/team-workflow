"""Fail-closed identity checks for a dedicated Multica watchdog task.

Identity alone does not authorize administrative mutations. A caller must also
use an independently scoped capability for every privileged action.
"""

import json
import os

from zero_token_runner import (
    load_installed_runner_binding,
    resolve_runner_task_id,
    verify_runner_binding,
)


def task_id(binding, env, cli):
    """Pooled runtimes give the CLI the task session, not the shell's task ID."""
    return resolve_runner_task_id(binding, env, cli, label="watchdog")


def verify(binding, env, cli):
    """Verify the pinned owner, agent, runtime, project and active scheduled Run."""
    run, _ = verify_runner_binding(
        binding, env, cli, label="watchdog", title="Watchdog",
        allowed_sources=("schedule",), task_id_fn=task_id,
    )
    return run["id"]


def pinned_rules(state):
    retired_keys = {
        "retired_ci_autopilot_id",
        "retired_scan_autopilot_id",
        "retired_test_autopilot_id",
        "retired_qa_handoff_autopilot_id",
        "retired_general_commits_autopilot_id",
        "retired_general_release_autopilot_id",
    }
    return {
        key: value
        for key, value in state.items()
        if (key == "autopilot_id" or key.endswith("_autopilot_id")) and value and key not in retired_keys
    }


def authorize(home, state, cli):
    binding = load_installed_runner_binding(
        home, state, filename="watchdog-binding.json", caller_file=__file__,
        label="watchdog", title="Watchdog",
        state_keys=("workspace", "project", "owner", "control_issue", "repository", "branch", "tech_lead"),
        extra_valid=lambda b, s: (
            isinstance(b.get("rules"), dict)
            and b["rules"] == pinned_rules(s)
            and b.get("autopilot") not in b["rules"].values()
        ),
    )
    run = verify(binding, os.environ, cli)
    members = cli("workspace", "member", "list")
    if [m["role"] for m in members if m.get("user_id") == binding["owner"]] not in (["owner"], ["admin"]):
        raise ValueError("Watchdog owner no longer administers workspace")
    return binding, run, task_id(binding, os.environ, cli)


def _allow_target_autopilot_ops(allowed, plans, targets):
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


def _make_scoped_cli(binding, run, cli, allowed, check_meta):
    control = binding["control_issue"]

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
        check_meta(meta, args)
        return cli(*args)

    return scoped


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
        _allow_target_autopilot_ops(allowed, plans, targets)

    def _check_meta(meta, args):
        if (meta.get("mtw_native_scope") != binding["scope"] or meta.get("mtw_native_protection") != receipt
                or (args[:2] == ("autopilot", "update") and args[-1] == "active"
                    and meta.get("mtw_native_operator_hold") != "protection")
                or any(meta.get(k) for k in ("mtw_admin_transfer", "mtw_native_maintenance"))
                or meta.get("mtw_native_operator_hold") not in (None, "protection")
                or (targets and any(k in meta for k in ("mtw_native_work_window", "mtw_native_merge_slot")))):
            raise ValueError("Watchdog protection changed")

    return _make_scoped_cli(binding, run, cli, allowed, _check_meta)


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
    _allow_target_autopilot_ops(allowed, plans, targets)

    def _check_meta(meta, args):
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

    return _make_scoped_cli(binding, run, cli, allowed, _check_meta)
