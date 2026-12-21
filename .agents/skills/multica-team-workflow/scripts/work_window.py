"""Manage Multica work windows. Draining continues dispatch for existing issues until the queue settles."""

import argparse
import json
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from multica_api import check_scope, cli
import queue_drain
from native import native_agents, native_state
from native_autopilots import PROJECT_REPORTS, plan_rules, validate_schedule
from native_contract import (
    DRAIN_MARKER,
    WORK_WINDOW_DEFAULT_TIMEZONE,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    WORK_WINDOW_MARKER,
    encode_work_window,
    format_utc,
    parse_duration_seconds,
    parse_pause_at,
    parse_work_window,
    scope_digest,
    work_window_summary,
)
from native_health import control_snapshot, health_summary, quota_activation, read_histories, release_hold
from resources import save


PY_DISPATCH_MARKER = "MTW_NATIVE_PY_DISPATCH 1"
IN_FLIGHT_POLICY = "stop_new_dispatch_only_never_kill_running"
DRAIN_POLICY = "stop_exploration_and_creation_continue_existing_issues"
TIMED_POLICY = "explore_and_create_until_deadline_then_drain_existing_issues"


def _runtime_support(instructions):
    lines = (instructions or "").splitlines()
    if WORK_WINDOW_MARKER in lines:
        return "work_window_marker"
    if PY_DISPATCH_MARKER in lines:
        return "py_dispatch"
    return "unsupported"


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
    timezone_name=WORK_WINDOW_DEFAULT_TIMEZONE,
    apply=False,
    now=None,
):
    actions = [
        name
        for name, enabled in (
            ("run_for", run_for is not None),
            ("pause_at", pause_at is not None),
            ("drain", drain),
            ("pause_now", pause_now),
            ("clear", clear),
        )
        if enabled
    ]
    if len(actions) > 1:
        raise ValueError("Specify at most one of --run-for, --pause-at, --drain, --pause-now, or --clear")
    resume = resume or resume_all
    if resume and pause_now:
        raise ValueError("--resume cannot be combined with --pause-now")
    tz_name = _validate_timezone(timezone_name)
    action = actions[0] if actions else ("resume" if resume else "status")

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    duration_seconds = None
    pause_utc = None
    rolled_to_next_day = False
    if run_for is not None:
        duration_seconds = parse_duration_seconds(run_for)
        pause_utc = (now_utc + timedelta(seconds=duration_seconds)).replace(microsecond=0)
    elif pause_at is not None:
        pause_utc, tz_name, rolled_to_next_day = parse_pause_at(pause_at, now=now_utc, timezone_name=tz_name)

    home = Path(home).expanduser().resolve()
    if apply and (home / "admin-switch.json").exists():
        raise ValueError("管理员切换中，不能修改工作窗口或自动化状态")
    if (home / "cleanup-state.json").exists():
        raise ValueError("Cleanup is in progress")
    state = native_state(home)
    check_scope(state)
    user = cli("user", "profile", "get")
    if user["id"] != state.get("owner"):
        raise ValueError("Use the original administrator's native cache and account")
    if apply:
        from workflow_admin import require_admin
        require_admin(cli("workspace", "member", "list"), user["id"])
    nodes = native_agents(state)
    if not nodes or not state.get("control_issue"):
        raise ValueError("Select the original administrator's native installation cache")
    node = nodes[0]
    scan = next((n for n in nodes if n.get("role") == "Scanbot"), None)
    test_node = next((n for n in nodes if n.get("role") == "Testbot"), None)

    def identity():
        return control_snapshot(state, user["id"], node, scan, test_node, cli)[0]

    metadata, dispatch = control_snapshot(state, user["id"], node, scan, test_node, cli)
    support = _runtime_support(dispatch.get("instructions"))
    if action in ("run_for", "pause_at") and support == "unsupported":
        raise ValueError("Installed Dispatch does not support scheduled work windows; upgrade this native installation first")

    plans = plan_rules(home, state, state, cli)
    if not scan and not plans["scan"]["id"]:
        del plans["scan"]
    if "test" in plans and not test_node and not plans["test"]["id"]:
        del plans["test"]
    histories = read_histories(plans, cli)
    summary = health_summary(state, plans, histories, metadata, now=now_utc)
    quota = (
        state.get("activation", {}).get("status") == "quota_blocked"
        or any(b.startswith("provider_quota:") for b in summary["blockers"])
    )
    current_window_raw = metadata.get(WORK_WINDOW_KEY)
    current_window = work_window_summary(current_window_raw, now=now_utc)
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
    prior_window_ids.difference_update(report_ids)
    paused_here = [rid for rid in state.get("pause_protection", {}).get("paused_here", []) if rid not in report_ids]
    retired = state.get("retired_ci_autopilot_id")
    prior_window_ids.discard(retired)
    paused_here = [pid for pid in paused_here if pid != retired]
    for pid in sorted(prior_window_ids):
        if pid not in paused_here:
            paused_here.append(pid)
    resume_candidates = sorted(set(paused_here))
    plan_id_set = {plan["id"] for plan in plans.values()}
    extra_ids = set(prior_window_ids)
    if resume_all:
        extra_ids.update(p["id"] for p in plans.values() if p["data"]["autopilot"]["status"] == "paused")
        resume_candidates = sorted(set(resume_candidates) | extra_ids)
    if resume:
        if quota:
            raise ValueError("Installation is quota_blocked; confirm provider quota and resume via wizard --reuse --resume-native")
        if set(resume_candidates) - plan_id_set:
            raise ValueError("Held automation identity changed; re-inspect before resuming")
        for plan in plans.values():
            if plan["id"] in resume_candidates:
                validate_schedule(plan["data"].get("triggers"), plan["spec"])

    def plan_drain(live):
        rows = queue_drain.inventory(state["project"], cli)
        prior = parse_work_window(live.get(WORK_WINDOW_KEY))
        if prior and prior.get("mode") == "drain" and prior["state"] == "armed":
            record = prior  # Retrying must never expand the original batch.
        else:
            record = queue_drain.arm(rows, scope_digest(state), state["control_issue"], now_utc, tz_name, prior)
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

    warnings = []
    if action in ("run_for", "pause_at", "drain") and not resume:
        if summary["operator_hold"] or any(p["data"]["autopilot"]["status"] != "active" for p in plans.values()):
            warnings.append("Managed automations are currently paused or held; pass --resume to resume them now.")

    still_paused_manual = sorted(
        lane
        for lane, plan in plans.items()
        if plan["data"]["autopilot"]["status"] == "paused" and plan["id"] not in set(resume_candidates)
    )

    policy = IN_FLIGHT_POLICY
    effective = planned_record or (current_window if action in ("status", "resume") else None)
    if drain or (effective and effective.get("state") == "armed"):
        policy = DRAIN_POLICY if drain or effective.get("mode") == "drain" or effective.get("expired") else TIMED_POLICY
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
        planned_work_window=work_window_summary(planned_record, now=now_utc) if planned_record else None,
        warnings=warnings,
    )
    if action == "pause_at":
        result["rolled_to_next_day"] = rolled_to_next_day
    if action in ("run_for", "pause_at", "drain"):
        creators = set(state["qa"]) | {n["agent_id"] for n in nodes if n.get("role", "Dispatchbot") in (
            "Dispatchbot", "Issuebot", "Testbot")}
        agents = {a["id"]: a for a in cli("agent", "list")}
        outdated = [agents.get(i, {}).get("name", i) for i in sorted(creators)
                    if DRAIN_MARKER not in (agents.get(i, {}).get("instructions") or "").splitlines()]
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
            if plan["id"] in set(resume_candidates) and plan["data"]["autopilot"]["status"] == "paused"
        ]
        result["still_paused_manual"] = still_paused_manual

    if not apply or action == "status":
        return result

    control_id = state["control_issue"]
    if action == "pause_now":
        identity()
        state["operator_hold"] = WORK_WINDOW_HOLD_VALUE
        state["pause_protection"] = dict(
            observed_at=summary["observed_at"],
            reasons=["scheduled_pause"],
            paused_here=paused_here,
        )
        state.pop("paused_for_update_ids", None)
        state.pop("paused_for_update", None)
        if quota:
            state["activation"] = quota_activation(state, plans, paused_here)
        save(home / "native.json", state)
        cli("issue", "metadata", "set", control_id, "--key", "mtw_native_operator_hold", "--type", "string", "--value", WORK_WINDOW_HOLD_VALUE)
        if identity().get("mtw_native_operator_hold") != WORK_WINDOW_HOLD_VALUE:
            raise ValueError("Operator hold was not confirmed; pause intent remains in the cache")
        for lane, plan in plans.items():
            if lane in PROJECT_REPORTS:
                continue
            fresh = plan_rules(home, state, state, cli)[lane]["data"]["autopilot"]
            identity()
            if fresh["status"] == "active":
                if fresh["id"] not in paused_here:
                    paused_here.append(fresh["id"])
                    if quota:
                        state["activation"] = quota_activation(state, plans, paused_here)
                    save(home / "native.json", state)
                cli("autopilot", "update", fresh["id"], "--status", "paused")
            if cli("autopilot", "get", fresh["id"])["autopilot"]["status"] != "paused":
                raise ValueError("Autopilot pause not confirmed; re-inspect before proceeding")
        record = dict(planned_record, paused_autopilot_ids=list(paused_here))
        encoded = encode_work_window(record)
        cli("issue", "metadata", "set", control_id, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", encoded)
        if identity().get(WORK_WINDOW_KEY) != encoded:
            raise ValueError("Work window pause record was not confirmed on CONTROL")
        cli("issue", "metadata", "set", control_id, "--key", "mtw_native_activation", "--type", "string", "--value", "paused")
        state["work_window"] = record
        if not quota:
            state["activation"] = dict(state.get("activation", {}), status="paused")
        save(home / "native.json", state)
        result["work_window"] = work_window_summary(record, now=now_utc)
        result["operator_hold"] = WORK_WINDOW_HOLD_VALUE
        result["status"] = "paused"
        result["lanes"] = {lane: status if lane in PROJECT_REPORTS else "paused" for lane, status in result["lanes"].items()}
        return result

    if action in ("run_for", "pause_at", "drain"):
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
            else:
                identity()
            encoded = encode_work_window(planned_record)
            cli("issue", "metadata", "set", control_id, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", encoded)
            metadata = identity()
            if metadata.get(WORK_WINDOW_KEY) != encoded:
                raise ValueError("Work window write was not confirmed on CONTROL")
        state["work_window"] = planned_record
        if prior_window_ids and not resume:
            state["pause_protection"] = dict(
                state.get("pause_protection", {}),
                observed_at=summary["observed_at"],
                paused_here=list(paused_here),
            )
            if metadata.get("mtw_native_operator_hold") and not state.get("operator_hold"):
                state["operator_hold"] = metadata["mtw_native_operator_hold"]
        save(home / "native.json", state)
        if resume:
            state, metadata, resumed = release_hold(
                home,
                state,
                plans,
                identity,
                True,
                extra_resume_ids=extra_ids,
                now=now,
            )
            result["resumed_here"] = resumed
        refreshed = health_summary(state, plans, histories, metadata, now=now)
        result["work_window"] = refreshed["work_window"]
        result["operator_hold"] = refreshed["operator_hold"]
        result["status"] = refreshed["status"]
        result["lanes"] = {lane: data["status"] for lane, data in refreshed["lanes"].items()}
        return result

    if action == "clear":
        metadata = identity()
        if queue_drain.CLOSING_KEY in metadata:
            cli("issue", "metadata", "delete", control_id, "--key", queue_drain.CLOSING_KEY)
            metadata = identity()
            if queue_drain.CLOSING_KEY in metadata:
                raise ValueError("Intake gate removal was not confirmed on CONTROL")
        if WORK_WINDOW_KEY in metadata:
            cli("issue", "metadata", "delete", control_id, "--key", WORK_WINDOW_KEY)
            metadata = identity()
            if WORK_WINDOW_KEY in metadata:
                raise ValueError("Work window removal was not confirmed on CONTROL")
        state.pop("work_window", None)
        if prior_window_ids and not resume:
            state["pause_protection"] = dict(
                state.get("pause_protection", {}),
                observed_at=summary["observed_at"],
                paused_here=list(paused_here),
            )
            if metadata.get("mtw_native_operator_hold") and not state.get("operator_hold"):
                state["operator_hold"] = metadata["mtw_native_operator_hold"]
        save(home / "native.json", state)
        if resume:
            state, metadata, resumed = release_hold(
                home,
                state,
                plans,
                identity,
                True,
                extra_resume_ids=extra_ids,
                now=now,
            )
            result["resumed_here"] = resumed
        refreshed = health_summary(state, plans, histories, metadata, now=now)
        result["work_window"] = refreshed["work_window"]
        result["operator_hold"] = refreshed["operator_hold"]
        result["status"] = refreshed["status"]
        result["lanes"] = {lane: data["status"] for lane, data in refreshed["lanes"].items()}
        return result

    # action == "resume"
    state, metadata, resumed = release_hold(home, state, plans, identity, True, extra_resume_ids=extra_ids, now=now)
    refreshed = health_summary(state, plans, histories, metadata, now=now)
    result["resumed_here"] = resumed
    result["work_window"] = refreshed["work_window"]
    result["operator_hold"] = refreshed["operator_hold"]
    result["status"] = refreshed["status"]
    result["lanes"] = {lane: data["status"] for lane, data in refreshed["lanes"].items()}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, help="Selected administrator set's exact cache directory")
    parser.add_argument("--drain", action="store_true", help="停止探索新问题和新建工单，继续派发并完成已有工单，自动暂停时汇报未完成项")
    parser.add_argument("--run-for", help="限时探索和建单（如 2h、4h），到期后继续处理已有工单，完成后暂停")
    parser.add_argument("--pause-at", help="指定停止探索和建单的时间（如 18:00 或 ISO-8601），已有工单处理完后暂停")
    parser.add_argument("--timezone", default=WORK_WINDOW_DEFAULT_TIMEZONE, help="IANA timezone for naive --pause-at and display (default Asia/Shanghai)")
    parser.add_argument("--pause-now", action="store_true", help="Pause all managed automations immediately without killing in-flight runs")
    parser.add_argument("--clear", action="store_true", help="Clear any scheduled work window from CONTROL and local cache")
    parser.add_argument("--resume", action="store_true", help="Clear non-quota hold and resume rules paused by hold/work-window")
    parser.add_argument("--resume-all", action="store_true", help="Explicitly resume all managed rules including manual pauses and newly installed Testbot")
    parser.add_argument("--apply", action="store_true", help="Apply changes (default is read-only preview)")
    args = parser.parse_args(argv)
    try:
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
                timezone_name=args.timezone,
                apply=args.apply,
            )
            print(json.dumps(output, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
