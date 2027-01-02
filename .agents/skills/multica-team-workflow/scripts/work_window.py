"""Manage Multica work windows. Draining continues dispatch for existing issues until the queue settles."""

import argparse
import json
import sys
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from multica_api import check_scope, cli, hydrate_instructions
import queue_drain
from native import native_agents, native_state
from native_autopilots import PROJECT_REPORTS, plan_rules, validate_schedule
from native_contract import (
    DRAIN_MARKER,
    EXPLORE_PAUSE_KEY,
    EXPLORE_PERCENT_KEY,
    EXPLORE_PERCENT_MARKER,
    WORK_MODE_KEY,
    WORK_MODE_MARKER,
    WORK_MODES,
    WORK_SCHEDULE_WINDOWS_MARKER,
    WORK_SCHEDULE_KEY,
    WORK_SCHEDULE_SYNCED,
    WORK_WINDOW_DEFAULT_TIMEZONE,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    WORK_WINDOW_MARKER,
    build_work_schedule,
    encode_work_schedule,
    encode_work_window,
    effective_work_mode,
    format_utc,
    parse_duration_seconds,
    parse_explore_pause,
    parse_explore_percent,
    parse_pause_at,
    parse_work_mode,
    parse_work_schedule,
    parse_work_window,
    schedule_window_record,
    scope_digest,
    work_schedule_state,
    work_schedule_summary,
    work_window_summary,
)
from native_health import (
    PY_DISPATCH_MARKER as PY_DISPATCH_MARKER, active_rule_plans, control_snapshot, dispatch_instruction_support,
    health_summary, load_admin_control_context, pause_managed_rules, protection_state,
    read_histories, release_hold, retired_autopilot_ids, sync_explore_autopilot,
)
from resources import save


IN_FLIGHT_POLICY = "stop_new_dispatch_only_never_kill_running"
DRAIN_POLICY = "stop_exploration_and_creation_continue_existing_issues"
TIMED_POLICY = "explore_and_create_until_deadline_then_drain_existing_issues"


def _runtime_support(instructions):
    return dispatch_instruction_support(instructions, WORK_WINDOW_MARKER, "work_window_marker")


def _validate_timezone(tz_name):
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid timezone: {tz_name!r}") from exc
    return tz_name


@contextmanager
def _close_intake(control, identity, previous):
    """Fence every producer before taking the authoritative snapshot."""
    key = queue_drain.CLOSING_KEY
    token = uuid.uuid4().hex

    def verify():
        live = identity()
        if (live.get(key) != token or live.get(WORK_WINDOW_KEY) != previous
                or queue_drain.intake_pending(live)):
            raise ValueError("Work window changed or issue intake still pending; retry after reconciliation")
        return live

    if identity().get(WORK_WINDOW_KEY) != previous:
        raise ValueError("Work window changed before closing intake")
    try:
        cli("issue", "metadata", "set", control, "--key", key, "--type", "string", "--value", token)
        verify()
        yield verify
    finally:
        if identity().get(key) == token:
            cli("issue", "metadata", "delete", control, "--key", key)
            if key in identity():
                raise ValueError("Intake gate removal unconfirmed; inspect CONTROL before retrying")


def configure(
    home,
    *,
    run_for=None,
    pause_at=None,
    drain=False,
    pause_now=False,
    clear=False,
    resume=False,
    resume_all=False,
    mode=None,
    explore_percent=None,
    schedule=None,
    days=None,
    timezone_name=None,
    apply=False,
    now=None,
):
    schedule_requested = schedule is not None or days is not None
    actions = [
        name
        for name, enabled in (
            ("run_for", run_for is not None),
            ("pause_at", pause_at is not None),
            ("drain", drain),
            ("pause_now", pause_now),
            ("clear", clear),
            ("schedule", schedule_requested),
        )
        if enabled
    ]
    if len(actions) > 1:
        raise ValueError("Specify at most one of --run-for, --pause-at, --drain, --pause-now, --clear, or --schedule/--days")
    resume = resume or resume_all
    if explore_percent is not None:
        if actions or resume or mode is not None:
            raise ValueError("Set --explore-percent separately from schedule or mode changes")
        explore_percent = parse_explore_percent(explore_percent)
        actions.append("explore_percent")
    if resume and pause_now:
        raise ValueError("--resume cannot be combined with --pause-now")
    explicit_tz = timezone_name
    tz_name = _validate_timezone(timezone_name or WORK_WINDOW_DEFAULT_TIMEZONE)
    if mode is not None and mode not in WORK_MODES:
        raise ValueError("--mode must be explore or existing-only")
    action = actions[0] if actions else ("mode" if mode is not None else "resume" if resume else "status")

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    duration_seconds = None
    pause_utc = None
    rolled_to_next_day = False
    if run_for is not None:
        duration_seconds = parse_duration_seconds(run_for)
        pause_utc = (now_utc + timedelta(seconds=duration_seconds)).replace(microsecond=0)
    elif pause_at is not None:
        pause_utc, tz_name, rolled_to_next_day = parse_pause_at(pause_at, now=now_utc, timezone_name=tz_name)

    ctx = load_admin_control_context(
        home, api=cli, apply=apply, require_control_issue=True,
        admin_switch_error="管理员切换中，不能修改工作窗口或自动化状态",
        hooks=dict(check_scope=check_scope, native_state=native_state,
                   native_agents=native_agents, control_snapshot=control_snapshot),
    )
    home, state, nodes = ctx["home"], ctx["state"], ctx["nodes"]
    scan, test_node = ctx["scan"], ctx["test_node"]
    identity, metadata, dispatch = ctx["identity"], ctx["metadata"], ctx["dispatch"]
    support = _runtime_support(dispatch.get("instructions"))
    current_percent = metadata.get(EXPLORE_PERCENT_KEY)
    if explore_percent is not None:
        embedded = state.get("embedded") or {}
        explorer = embedded.get("explore_agent")
        if not explorer or not embedded.get("unified_intake"):
            raise ValueError("Exploration percentage requires unified Explorebot intake")
        agent = cli("agent", "get", explorer)
        supported = EXPLORE_PERCENT_MARKER in (agent.get("instructions") or "").splitlines()
        result = dict(action=action, apply=apply, observed_at=now_utc.isoformat(),
                      current_explore_percent=parse_explore_percent(current_percent),
                      planned_explore_percent=explore_percent, upgrade_required=not supported)
        if not apply:
            return result
        if not supported:
            raise ValueError("Refresh Explorebot before setting --explore-percent")
        if identity().get(EXPLORE_PERCENT_KEY) != current_percent:
            raise ValueError("Exploration percentage changed; re-inspect before applying")
        cli("issue", "metadata", "set", state["control_issue"], "--key", EXPLORE_PERCENT_KEY,
            "--type", "string", "--value", str(explore_percent))
        if identity().get(EXPLORE_PERCENT_KEY) != str(explore_percent):
            raise ValueError("Exploration percentage write was not confirmed on CONTROL")
        result["explore_percent"] = explore_percent
        return result
    # CONTROL is authoritative across machines; never restore a stale local mode.
    current_mode_raw = metadata.get(WORK_MODE_KEY)
    try:
        current_mode = parse_work_mode(current_mode_raw)
    except ValueError:
        if mode is None:
            raise
        current_mode = "invalid"
    mode_upgrade_required = []
    if mode is not None:
        actors = {dispatch["id"]}
        actors.update(n["agent_id"] for n in nodes if n.get("role") == "Explorebot")
        for aid in sorted(actors):
            agent = dispatch if aid == dispatch["id"] else cli("agent", "get", aid)
            if WORK_MODE_MARKER not in (agent.get("instructions") or "").splitlines():
                mode_upgrade_required.append(agent.get("name", aid))
        if apply and mode_upgrade_required:
            raise ValueError("Upgrade work mode support before applying: " + ", ".join(mode_upgrade_required))
    if action in ("run_for", "pause_at", "schedule") and support == "unsupported":
        raise ValueError("Installed Dispatch does not support scheduled work windows; upgrade this native installation first")

    plans = active_rule_plans(home, state, scan, test_node, api=cli, plan_rules_fn=plan_rules)
    histories = read_histories(plans, cli, state=state)
    summary = health_summary(state, plans, histories, metadata, now=now_utc if now is not None else None)
    quota, _, backlog_rec = protection_state(state, summary, metadata)
    current_window_raw = metadata.get(WORK_WINDOW_KEY)
    current_window = work_window_summary(current_window_raw, now=now_utc)
    current_schedule_raw = metadata.get(WORK_SCHEDULE_KEY)
    current_schedule = work_schedule_summary(current_schedule_raw, now=now_utc)
    parsed_schedule = None
    if current_schedule_raw:
        try:
            parsed_schedule = parse_work_schedule(current_schedule_raw)
        except ValueError:
            if action != "schedule":
                raise ValueError("Malformed mtw_native_work_schedule on CONTROL; update or disable it with --schedule")
    planned_schedule = None
    if action == "schedule":
        planned_schedule = build_work_schedule(
            schedule,
            days=days,
            timezone_name=explicit_tz,
            previous=parsed_schedule,
        )
    effective_schedule = planned_schedule if planned_schedule is not None else parsed_schedule
    watchdog_configured = (home / "watchdog-binding.json").is_file()
    prior_window_ids = set()
    if current_window_raw:
        try:
            parsed_prior = parse_work_window(current_window_raw)
            if parsed_prior and parsed_prior.get("state") == "paused":
                prior_window_ids = set(parsed_prior.get("paused_autopilot_ids") or [])
        except ValueError:
            if action not in ("clear", "pause_now", "run_for", "pause_at"):
                raise ValueError("Malformed mtw_native_work_window on CONTROL; clear or replace it first")

    report_ids = {p["id"] for lane, p in plans.items() if lane in PROJECT_REPORTS}
    if backlog_rec is not None and metadata.get("mtw_native_operator_hold") == "protection":
        prior_window_ids.update(backlog_rec["paused"])
    prior_window_ids.difference_update(report_ids)
    paused_here = [rid for rid in state.get("pause_protection", {}).get("paused_here", []) if rid not in report_ids]
    retired = retired_autopilot_ids(state)
    prior_window_ids.difference_update(retired)
    paused_here = [pid for pid in paused_here if pid not in retired]
    for pid in sorted(prior_window_ids):
        if pid not in paused_here:
            paused_here.append(pid)
    resume_candidates = sorted(set(paused_here))
    plan_id_set = {plan["id"] for plan in plans.values()}
    extra_ids = set(prior_window_ids)
    qa_plan = plans.get("qa")
    qa_id = qa_plan["id"] if qa_plan else None
    explore_pause = parse_explore_pause(metadata.get(EXPLORE_PAUSE_KEY))
    explore_paused_id = explore_pause["id"] if (explore_pause and explore_pause["id"] == qa_id and qa_id not in retired) else None
    if resume_all:
        extra_ids.update(p["id"] for p in plans.values() if p["data"]["autopilot"]["status"] == "paused")
        resume_candidates = sorted(set(resume_candidates) | extra_ids)
    elif explore_paused_id:
        extra_ids.add(explore_paused_id)
        resume_candidates = sorted(set(resume_candidates) | {explore_paused_id})
    if resume:
        if quota:
            raise ValueError("Installation is quota_blocked; confirm provider quota and resume via wizard --reuse --resume-native")
        if set(resume_candidates) - plan_id_set:
            raise ValueError("Held automation identity changed; re-inspect before resuming")
        for lane, plan in plans.items():
            if plan["id"] in resume_candidates:
                validate_schedule(plan["data"].get("triggers"), plan["spec"], allow_legacy=(lane == "general_patrol"))

    def plan_drain(live):
        rows = queue_drain.inventory(state["project"], cli)
        prior = parse_work_window(live.get(WORK_WINDOW_KEY))
        if prior and prior.get("mode") == "drain" and prior["state"] == "armed":
            record = dict(prior, origin="manual")  # Keep the batch even across a schedule transition.
        else:
            record = queue_drain.arm(rows, scope_digest(state), state["control_issue"], now_utc, tz_name, prior,
                                     origin="manual")
        paused = {lane for lane, plan in plans.items() if plan["data"]["autopilot"]["status"] == "paused"
                  and not (resume and plan["id"] in resume_candidates)}
        return record, queue_drain.progress(record, rows, live, state.get("excluded_labels", ["ai-fix"]),
                                            now_utc, paused_lanes=paused)

    planned_record = None
    if action in ("run_for", "pause_at"):
        planned_record = dict(
            version=1,
            state="armed",
            mode=action,
            pause_at=format_utc(pause_utc),
            timezone=tz_name,
            armed_at=format_utc(now_utc),
        )
        if duration_seconds is not None:
            planned_record["duration_seconds"] = duration_seconds
    elif action == "pause_now":
        would_pause = sorted(
            set(paused_here)
            | {p["id"] for lane, p in plans.items() if lane not in PROJECT_REPORTS and p["data"]["autopilot"]["status"] == "active"}
        )
        planned_record = dict(
            version=1,
            state="paused",
            mode="pause_now",
            pause_at=format_utc(now_utc),
            timezone=tz_name,
            paused_at=format_utc(now_utc),
            paused_by="operator",
            paused_autopilot_ids=would_pause,
        )

    projected = dict(metadata)
    if mode is not None:
        projected[WORK_MODE_KEY] = mode
    if planned_schedule is not None:
        projected[WORK_SCHEDULE_KEY] = planned_schedule
    if planned_record:
        projected[WORK_WINDOW_KEY] = planned_record
    elif action == "clear":
        projected.pop(WORK_WINDOW_KEY, None)
    effective_mode = effective_work_mode(projected, now_utc)
    effective_window = planned_record or (current_window if action != "clear" else None)
    if effective_mode == "existing-only" and action not in ("status", "pause_now", "drain"):
        timed_window = bool(effective_window and effective_window.get("state") == "armed"
                            and effective_window.get("mode") in ("run_for", "pause_at")
                            and not effective_window.get("expired"))
        if not (effective_schedule and effective_schedule.get("enabled")) and not timed_window:
            raise ValueError("existing-only requires an enabled work schedule or an unexpired timed work window")

    warnings = []
    if action in ("run_for", "pause_at", "drain", "mode") and not resume:
        if summary["operator_hold"] or any(
            p["data"]["autopilot"]["status"] != "active"
            for lane, p in plans.items()
            if not (lane == "qa" and explore_paused_id == p["id"])
        ):
            warnings.append("Managed automations are currently paused or held; pass --resume to resume them now.")
    if effective_schedule and effective_schedule.get("enabled") and not watchdog_configured:
        warnings.append("未检测到本机 Watchdog 绑定，到点收尾暂停后不会在下个工作窗口自动恢复；请安装 Watchdog 或手动运行 --resume。")
    if action == "resume" and effective_schedule and effective_schedule.get("enabled"):
        if not work_schedule_state(effective_schedule, now=now_utc)["in_window"]:
            warnings.append("当前时间不在循环工作时段内；如要临时加班运行，请配合 --run-for 或 --pause-at，或用 --schedule off 关闭排班。")
    if resume and effective_mode == "existing-only" and qa_id and qa_id in set(resume_candidates):
        warnings.append("当前处于 existing-only 模式，mtw:Explorebot探索与提单保持暂停；切换到 explore 时将自动恢复。")
    if action == "pause_now" and effective_schedule and effective_schedule.get("enabled"):
        warnings.append("--pause-now 属于显式立即暂停，不会在下个工作窗口由排班自动恢复；恢复请运行 --resume。")

    still_paused_manual = sorted(
        lane
        for lane, plan in plans.items()
        if plan["data"]["autopilot"]["status"] == "paused" and plan["id"] not in set(resume_candidates)
    )

    policy = IN_FLIGHT_POLICY
    effective = planned_record or (current_window if action in ("status", "resume", "mode") else None)
    if drain or (effective and effective.get("state") == "armed"):
        policy = DRAIN_POLICY if drain or effective.get("mode") == "drain" or effective.get("expired") else TIMED_POLICY
    elif effective_schedule and effective_schedule.get("enabled") and action in ("status", "schedule", "resume"):
        st_sched = work_schedule_state(effective_schedule, now=now_utc)
        policy = TIMED_POLICY if st_sched["in_window"] else DRAIN_POLICY
    result = dict(
        observed_at=now_utc.isoformat(),
        action=action,
        apply=apply,
        resume_requested=resume,
        in_flight_policy=policy,
        runtime_support=support,
        status=summary["status"],
        operator_hold=summary["operator_hold"],
        lanes={lane: data["status"] for lane, data in summary["lanes"].items()},
        current_work_window=current_window,
        current_work_mode=current_mode,
        explore_percent=parse_explore_percent(current_percent),
        planned_work_mode=mode,
        work_mode=effective_mode,
        mode_upgrade_required=mode_upgrade_required,
        exploration_policy="manual_intake_only" if effective_mode == "existing-only" else "automatic",
        planned_work_window=work_window_summary(planned_record, now=now_utc) if planned_record else None,
        current_work_schedule=current_schedule,
        planned_work_schedule=work_schedule_summary(planned_schedule, now=now_utc) if planned_schedule is not None else None,
        watchdog_configured=watchdog_configured,
        warnings=warnings,
    )
    if action == "pause_at":
        result["rolled_to_next_day"] = rolled_to_next_day
    if action in ("run_for", "pause_at", "drain") or (action == "schedule" and planned_schedule and planned_schedule.get("enabled")):
        creators = set(state["qa"]) | {n["agent_id"] for n in nodes if n.get("role", "Dispatchbot") in (
            "Dispatchbot", "Explorebot", "Issuebot", "Testbot", "Testcasebot")}
        agents = {a["id"]: a for a in cli("agent", "list")}
        hydrate_instructions(agents.values(), cli, predicate=lambda a: a.get("id") in creators)
        outdated = [agents.get(i, {}).get("name", i) for i in sorted(creators)
                    if DRAIN_MARKER not in (agents.get(i, {}).get("instructions") or "").splitlines()
                    or (planned_schedule and planned_schedule.get("version") == 2
                        and WORK_SCHEDULE_WINDOWS_MARKER not in (agents.get(i, {}).get("instructions") or "").splitlines())]
        result["upgrade_required"] = outdated
        if drain and not apply:
            planned_record, result["drain"] = plan_drain(metadata)
            result["planned_work_window"] = work_window_summary(planned_record, now=now_utc)
        if apply and outdated:
            raise ValueError("Upgrade drain support before applying: " + ", ".join(outdated))
        if drain and apply and any(agents[i].get("status") != "idle" for i in creators):
            raise ValueError("Wait for active issue producers to finish before arming drain")
    elif current_window and current_window.get("mode") == "drain" and action == "status":
        window = queue_drain.current(metadata)
        result["drain"] = queue_drain.saved_report(window, metadata) or queue_drain.progress(
            window, queue_drain.inventory(state["project"], cli), metadata,
            state.get("excluded_labels", ["ai-fix"]), now_utc,
            paused_lanes={lane for lane, status in result["lanes"].items() if status == "paused"})
    if resume:
        result["would_resume"] = [
            lane for lane, plan in plans.items()
            if plan["id"] in set(resume_candidates)
            and plan["data"]["autopilot"]["status"] == "paused"
            and not (effective_mode == "existing-only" and lane == "qa")
        ]
        result["still_paused_manual"] = still_paused_manual

    if not apply or action == "status":
        return result

    control_id = state["control_issue"]

    def _preserve_paused():
        if prior_window_ids and not resume:
            state["pause_protection"] = dict(
                state.get("pause_protection", {}), observed_at=summary["observed_at"], paused_here=list(paused_here))
            if metadata.get("mtw_native_operator_hold") and not state.get("operator_hold"):
                state["operator_hold"] = metadata["mtw_native_operator_hold"]
            save(home / "native.json", state)

    def _finish_apply(meta, *, replace_window_encoded=None, include_schedule=False):
        nonlocal state
        if resume:
            state, meta, resumed = release_hold(
                home, state, plans, identity, True,
                extra_resume_ids=extra_ids, now=now, api=cli, replace_window_encoded=replace_window_encoded)
            result["resumed_here"] = resumed
        meta = identity()
        if not meta.get("mtw_native_operator_hold") and not queue_drain.current(meta) and not quota and qa_plan:
            apply_now = now or datetime.now(timezone.utc)
            target_mode = effective_work_mode(meta, apply_now)
            sync_res = sync_explore_autopilot(
                cli,
                control_id,
                meta,
                qa_plan["data"],
                target_mode,
                apply_now,
                qa_spec=qa_plan["spec"],
                get_metadata=identity,
            )
            qa_plan["data"] = sync_res["detail"]
            meta = identity()
            if sync_res["action"] == "resumed" and qa_plan["id"] not in result.get("resumed_here", []):
                result.setdefault("resumed_here", []).append(qa_plan["id"])
        refreshed = health_summary(state, plans, histories, meta, now=now)
        if include_schedule:
            result["work_schedule"] = refreshed["work_schedule"]
        result.update(work_window=refreshed["work_window"], operator_hold=refreshed["operator_hold"],
                      work_mode=effective_work_mode(meta, now or datetime.now(timezone.utc)),
                      status=refreshed["status"],
                      lanes={lane: data["status"] for lane, data in refreshed["lanes"].items()})
        return result

    if mode is not None:
        live = identity()
        if live.get(WORK_MODE_KEY) != current_mode_raw:
            raise ValueError("Work mode changed; re-inspect before applying")
        cli("issue", "metadata", "set", control_id, "--key", WORK_MODE_KEY, "--type", "string", "--value", mode)
        metadata = identity()
        if metadata.get(WORK_MODE_KEY) != mode:
            raise ValueError("Work mode write was not confirmed on CONTROL")

    if action == "pause_now":
        record = None

        def _save_window_pause():
            nonlocal record
            record = dict(planned_record, paused_autopilot_ids=list(paused_here))
            encoded = encode_work_window(record)
            cli("issue", "metadata", "set", control_id, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", encoded)
            if identity().get(WORK_WINDOW_KEY) != encoded:
                raise ValueError("Work window pause record was not confirmed on CONTROL")
            state["work_window"] = record

        pause_managed_rules(home, state, plans, identity, summary, metadata,
                            hold_value=WORK_WINDOW_HOLD_VALUE, reasons=["scheduled_pause"],
                            paused_here=paused_here, quota=quota, api=cli, before_activation=_save_window_pause)
        result.update(work_window=work_window_summary(record, now=now_utc), operator_hold=WORK_WINDOW_HOLD_VALUE,
                      status="paused",
                      lanes={lane: status if lane in PROJECT_REPORTS else "paused" for lane, status in result["lanes"].items()})
        return result

    if action in ("run_for", "pause_at", "drain"):
        _preserve_paused()
        with _close_intake(control_id, identity, current_window_raw) if drain else nullcontext() as verify:
            if drain:
                # A Run may have started after the preview. Once fenced, even a
                # newly started producer must decline creation at its last read.
                agents = {a["id"]: a for a in cli("agent", "list")}
                if any(agents.get(i, {}).get("status") != "idle" for i in creators):
                    raise ValueError("Wait for active issue producers to finish before arming drain")
                planned_record, result["drain"] = plan_drain(metadata)
                result["planned_work_window"] = work_window_summary(planned_record, now=now_utc)
                verify()
            encoded = encode_work_window(planned_record)
            cli("issue", "metadata", "set", control_id, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", encoded)
            metadata = identity()
            if metadata.get(WORK_WINDOW_KEY) != encoded:
                raise ValueError("Work window write was not confirmed on CONTROL")
            if queue_drain.clear_report_parts(cli, control_id, metadata):
                metadata = identity()
        state["work_window"] = planned_record
        save(home / "native.json", state)
        return _finish_apply(metadata)

    if action == "clear":
        metadata = identity()
        _preserve_paused()
        for key_name, err in ((queue_drain.CLOSING_KEY, "Intake gate removal was not confirmed on CONTROL"),
                              (WORK_WINDOW_KEY, "Work window removal was not confirmed on CONTROL")):
            if key_name in metadata:
                cli("issue", "metadata", "delete", control_id, "--key", key_name)
                metadata = identity()
                if key_name in metadata:
                    raise ValueError(err)
        if queue_drain.clear_report_parts(cli, control_id, metadata):
            metadata = identity()
        state.pop("work_window", None)
        save(home / "native.json", state)
        return _finish_apply(metadata)

    if action == "schedule":
        metadata = identity()
        encoded_schedule = encode_work_schedule(planned_schedule)
        cli("issue", "metadata", "set", control_id, "--key", WORK_SCHEDULE_KEY, "--type", "string", "--value", encoded_schedule)
        metadata = identity()
        if metadata.get(WORK_SCHEDULE_KEY) != encoded_schedule:
            raise ValueError("Work schedule write was not confirmed on CONTROL")
        state["work_schedule"] = planned_schedule
        state[WORK_SCHEDULE_SYNCED] = encoded_schedule
        # Keep an existing schedule-generated armed window aligned with the updated schedule.
        live_window = parse_work_window(metadata.get(WORK_WINDOW_KEY)) if metadata.get(WORK_WINDOW_KEY) else None
        is_sched_window = bool(
            live_window and live_window.get("state") == "armed"
            and (live_window.get("mode") == "schedule"
                 or (live_window.get("mode") == "drain" and live_window.get("origin") == "schedule"))
        )
        if is_sched_window:
            if planned_schedule["enabled"] and work_schedule_state(planned_schedule, now=now_utc)["in_window"]:
                refreshed_win = schedule_window_record(planned_schedule, now=now_utc)
                encoded_win = encode_work_window(refreshed_win)
                cli("issue", "metadata", "set", control_id, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", encoded_win)
                metadata = identity()
                if metadata.get(WORK_WINDOW_KEY) != encoded_win:
                    raise ValueError("Work window alignment write was not confirmed on CONTROL")
                if queue_drain.clear_report_parts(cli, control_id, metadata):
                    metadata = identity()
                state["work_window"] = refreshed_win
            elif live_window.get("mode") == "schedule":
                cli("issue", "metadata", "delete", control_id, "--key", WORK_WINDOW_KEY)
                metadata = identity()
                if WORK_WINDOW_KEY in metadata:
                    raise ValueError("Stale schedule window removal was not confirmed on CONTROL")
                state.pop("work_window", None)
        save(home / "native.json", state)
        replace_win = None
        if resume and planned_schedule["enabled"] and work_schedule_state(planned_schedule, now=now_utc)["in_window"]:
            live_after = parse_work_window(metadata.get(WORK_WINDOW_KEY)) if metadata.get(WORK_WINDOW_KEY) else None
            if not live_after or live_after.get("state") == "paused":
                replace_win = encode_work_window(schedule_window_record(planned_schedule, now=now_utc))
        return _finish_apply(metadata, replace_window_encoded=replace_win, include_schedule=True)

    # action == "resume"
    replace_win = None
    if parsed_schedule and parsed_schedule.get("enabled") and work_schedule_state(parsed_schedule, now=now_utc)["in_window"]:
        live_now = parse_work_window(metadata.get(WORK_WINDOW_KEY)) if metadata.get(WORK_WINDOW_KEY) else None
        if not live_now or live_now.get("state") == "paused":
            replace_win = encode_work_window(schedule_window_record(parsed_schedule, now=now_utc))
    return _finish_apply(metadata, replace_window_encoded=replace_win, include_schedule=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, help="Selected administrator set's exact cache directory")
    parser.add_argument("--explore-percent", type=int, metavar="N",
                        help="每轮保留的自动探索单百分比（0–100，默认 100），不改变排班、探针补单或 QA 并发")
    parser.add_argument("--mode", choices=WORK_MODES, help="缺省工作模式：explore 自动探索提单；existing-only 仅处理已有及 Issuebot 手工工单。窗口显式 =MODE 优先；临时窗口使用此缺省值")
    parser.add_argument("--schedule", action="append", help="可重复，整组替换排班：[DAYS@]HH:MM-HH:MM[=explore|existing-only]。新建窗口省略 =MODE 时默认 explore；已有旧版排班如无窗口模式则继承 CONTROL 的缺省工作模式。default 恢复缺省多窗口（工作日 09:00-18:00 探索，其余时间仅处理工单），off 关闭排班；窗口不得重叠")
    parser.add_argument("--days", help="配合 --schedule 设置生效星期（如 mon-fri、weekdays、daily 或 mon,tue,wed,thu,fri）")
    parser.add_argument("--drain", action="store_true", help="停止探索新问题和新建工单，继续派发并完成已有工单，自动暂停时汇报未完成项")
    parser.add_argument("--run-for", help="临时工作窗口（如 2h、4h），使用缺省 --mode，到期收尾已有工单后暂停（单次覆盖）")
    parser.add_argument("--pause-at", help="指定临时窗口截止时间（如 18:00 或 ISO-8601），使用缺省 --mode，截止后收尾暂停（单次覆盖）")
    parser.add_argument("--timezone", default=None, help="IANA timezone for naive --pause-at, --schedule and display (default Asia/Shanghai)")
    parser.add_argument("--pause-now", action="store_true", help="Pause all managed automations immediately without killing in-flight runs")
    parser.add_argument("--clear", action="store_true", help="Clear any active/paused work window from CONTROL and local cache (preserves --schedule)")
    parser.add_argument("--resume", action="store_true", help="Clear non-quota hold and resume rules paused by hold/work-window")
    parser.add_argument("--resume-all", action="store_true", help="Explicitly resume all managed rules including manual pauses and newly installed Testbot")
    parser.add_argument("--apply", action="store_true", help="Apply changes (default is read-only preview)")
    args = parser.parse_args(argv)
    try:
        if args.apply:
            from password_gate import require_update_authorization
            require_update_authorization(args.state_dir, interactive=sys.stdin.isatty(), purpose="work-window")
        from installation_lock import installation_lock
        with installation_lock(args.state_dir, "work window apply") if args.apply else nullcontext():
            output = configure(
                args.state_dir,
                run_for=args.run_for,
                pause_at=args.pause_at,
                drain=args.drain,
                pause_now=args.pause_now,
                clear=args.clear,
                resume=args.resume,
                resume_all=args.resume_all,
                mode=args.mode,
                explore_percent=args.explore_percent,
                schedule=args.schedule,
                days=args.days,
                timezone_name=args.timezone,
                apply=args.apply,
            )
            print(json.dumps(output, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
