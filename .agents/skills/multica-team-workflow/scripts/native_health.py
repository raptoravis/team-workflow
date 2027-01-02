"""One-shot native health inspection and explicit pause protection; never a poller."""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from multica_api import agent_task_pages, check_scope, cli, parallel_reads
from native import native_agents, native_state, retire_resumed_protection
from feature_catalog import catalog_summary
from native_autopilots import (DEV_INTERVAL_MINUTES, PROJECT_REPORTS, TERMINAL, execution_history,
                               parse_protection_receipt, plan_rules,
                               refresh_overdue_schedule, schedule_overdue, scheduled_status, validate_schedule)
from native_contract import (
    EXPLORE_PAUSE_KEY,
    EXPLORE_RESUMED_AT_KEY,
    PY_DISPATCH_MARKER,
    MERGE_SLOT_KEY,
    PROVIDER_RESULTS,
    TEST_BASELINE_BLOCKED_KEY,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    WORK_MODE_KEY,
    encode_explore_pause,
    encode_explore_resumed_at,
    encode_work_window,
    effective_work_mode,
    format_utc,
    matches_control,
    parse_explore_pause,
    parse_explore_resumed_at,
    parse_work_schedule,
    parse_work_window,
    parse_work_mode,
    schedule_window_record,
    scope_digest,
    valid_sha,
    work_schedule_state,
    work_schedule_summary,
    work_window_summary,
)
from queue_drain import clear_report_parts, intake_closed
from resources import save
from setup_workflow import matches_scope


DISPATCH_BACKLOG_LIMIT = 6


def dispatch_instruction_support(instructions, primary_marker, primary_label):
    lines = (instructions or "").splitlines()
    if primary_marker in lines:
        return primary_label
    if PY_DISPATCH_MARKER in lines:
        return "py_dispatch"
    return "unsupported"

_WAIT_DEPLOYMENT_RE = re.compile(r"\bwait_deployment\b", re.IGNORECASE)
_TIP_CHANGED_RE = re.compile(r"\btip_changed\b", re.IGNORECASE)
_ENV_DEPENDENCY_RE = re.compile(
    r"modulenotfounderror|failed to resolve import|cannot find module|no module named"
    r"|node_modules.{0,40}(?:未安装|尚未安装|缺包|missing)"
    r"|\.venv.{0,40}(?:未同步|尚未同步|缺包|missing)"
    r"|(?:缺包|依赖未同步|同步最新依赖)",
    re.IGNORECASE,
)
_PREFLIGHT_FAILED_RE = re.compile(
    r"publisher_check\.py.{0,40}(?:失败|退出码\s*[1-9]|返回码\s*[1-9]|不干净|冲突)"
    r"|工作树(?:不干净|预检失败)",
    re.IGNORECASE,
)
_TEST_GATE_FAILED_RE = re.compile(
    r"testbot gate blocked|testbot_gate\.py.{0,60}(?:失败|退出码\s*[1-9]|blocked)",
    re.IGNORECASE,
)
_WINDOW_STOP_RE = re.compile(
    r"\bmode=drain\b|超出排班时段|命中排班与收口停止条件|非排班时段",
    re.IGNORECASE,
)


def _classify_heartbeat(heartbeat, completed, now, stale_after):
    """Return (age_seconds, state) while preserving strict rule-scoped heartbeat matching."""
    if heartbeat is None or heartbeat == "":
        return None, "missing"
    if not isinstance(heartbeat, str):
        return None, "invalid"
    try:
        stamp = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None, "invalid"
    except (ValueError, TypeError):
        return None, "invalid"
    if stamp > now:
        return None, "future"
    if not completed:
        return None, "unmatched"
    start = run_time(completed[0])
    if stamp < start:
        return None, "unmatched"
    age = (now - stamp).total_seconds()
    return age, ("stale" if age > stale_after else "fresh")


def _completed_timestamp(row):
    """Best-effort completion timestamp (falling back to created_at for legacy Run records)."""
    value = row.get("completed_at")
    if isinstance(value, str) and value:
        try:
            return value, run_time(dict(created_at=value))
        except ValueError:
            pass
    return row["created_at"], run_time(row)


def dispatch_error_hint(output):
    """An agent Run can be completed even when its dispatch command exited 1."""
    if not isinstance(output, str):
        return None
    match = re.search(r"\bMTW_DISPATCH_ERROR\b[^\r\n]{0,400}?\breason=([a-z_]+)\b", output)
    if not match:
        return None
    code = match[1]
    if code in {"server_unreachable", "connection_eof", "connection_reset", "tls_handshake_timeout",
                "timeout", "upstream_server_error"}:
        return "dispatch_network"
    if code in {"unauthorized", "permission_denied"}:
        return "dispatch_access_denied"
    if code in {"identity_mismatch", "ownership_mismatch"}:
        return "dispatch_binding_mismatch"
    if code in {"issue_metadata_capacity", "rate_limited", "write_not_confirmed", "command_timeout",
                "missing_file_or_executable"}:
        return code
    return None


def _classify_completed_run_hint(lane, row):
    """Map a completed Run's output to a closed-set safe hint without retaining raw text."""
    if not isinstance(row, dict):
        return None
    result = row.get("result")
    output = result.get("output") if isinstance(result, dict) else None
    if not isinstance(output, str) or not output.strip():
        return None
    if lane in ("dev", "qa", "qa_handoff"):
        return dispatch_error_hint(output)
    if lane not in ("test", "scan"):
        return None
    if _WAIT_DEPLOYMENT_RE.search(output):
        return "wait_deployment"
    if _TIP_CHANGED_RE.search(output):
        return "tip_changed"
    if _ENV_DEPENDENCY_RE.search(output):
        return "env_dependency_missing"
    if _PREFLIGHT_FAILED_RE.search(output):
        return "preflight_failed"
    if _TEST_GATE_FAILED_RE.search(output):
        return "test_gate_failed"
    if _WINDOW_STOP_RE.search(output):
        return "window_stopped"
    return None


def _recent_root_blocker_hint(lane, completed, now, stale_after):
    """Look back over recent completed runs when the latest run only waited on deploy/tip drift."""
    if lane not in ("test", "scan") or len(completed) < 2:
        return None
    window = 2 * stale_after
    for row in reversed(completed[:-1][-4:]):
        _, ts = _completed_timestamp(row)
        if not 0 <= (now - ts).total_seconds() <= window:
            continue
        hint = _classify_completed_run_hint(lane, row)
        if hint in ("env_dependency_missing", "preflight_failed", "test_gate_failed"):
            return dict(hint=hint, run_id=row["id"])
    return None


def quota_failure(reason):
    if not isinstance(reason, str):
        return False
    message = reason.lower().replace("_", " ").replace("-", " ")
    return any(code.replace("_", " ") in message for code in PROVIDER_RESULTS)


def run_time(row):
    # ISO strings may use different offsets or omit fractional seconds.
    value = row.get("created_at")
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return stamp
    raise ValueError("Missing or ambiguous native Run timestamp")


def unresolved_quota_failures(rows):
    """Only a strictly later success or a verified previous binding clears a quota failure."""
    failures = [row for row in rows if row.get("status") == "failed"
                and not row.get("_mtw_other_runtime") and quota_failure(row.get("failure_reason"))]
    if not failures:
        return []
    last_completed = max((run_time(row) for row in rows if row.get("status") == "completed"), default=None)
    return [row for row in failures if last_completed is None or run_time(row) >= last_completed]


def quota_assessment(state, lane, rule_id, rows, metadata, now):
    from quota_recovery import pending
    failures = unresolved_quota_failures(rows)
    probes = pending(state or {}, lane, rule_id, failures, metadata, now)
    return [r for r in failures if r not in probes], probes


def _waiting_after_resume(state, lane, rule_id, now, timeout):
    # Only a confirmed paused -> active transition starts this clock. A new
    # window, an awaiting_run flag or a completed Run under hold proves nothing.
    activation = state.get("activation") or {}
    rules = activation.get("window_resumed_rules")
    if (activation.get("status") != "awaiting_run" or not rule_id
            or not isinstance(rules, dict) or rules.get(lane) != rule_id):
        return False
    try:
        resumed = datetime.fromisoformat(activation["window_resumed_at"])
        return 0 <= (now - resumed).total_seconds() < timeout
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _waiting_after_explore_resume(metadata, rule_id, now, timeout):
    record = parse_explore_resumed_at(metadata.get(EXPLORE_RESUMED_AT_KEY))
    if not record or not rule_id or record["id"] != rule_id:
        return False
    return 0 <= (now - record["dt"]).total_seconds() < timeout


def _explore_resume_settled(metadata, resumed_rec, now, stale_after=5400):
    if (now - resumed_rec["dt"]).total_seconds() >= stale_after:
        return True
    hb = metadata.get("mtw_native_qa_heartbeat")
    if not isinstance(hb, str) or not hb:
        return False
    try:
        stamp = datetime.fromisoformat(hb.replace("Z", "+00:00"))
    except ValueError:
        return False
    return stamp.tzinfo is not None and stamp.astimezone(timezone.utc) >= resumed_rec["dt"]


def sync_explore_autopilot(
    api,
    control_id,
    metadata,
    qa_detail,
    work_mode,
    now,
    *,
    qa_spec=None,
    set_meta=None,
    delete_meta=None,
    get_metadata=None,
):
    """Pause Explorebot in existing-only mode and auto-resume it on returning to explore."""
    if not isinstance(qa_detail, dict) or not isinstance(qa_detail.get("autopilot"), dict):
        return dict(action="unchanged", detail=qa_detail)
    qa_ap = qa_detail["autopilot"]
    qa_id = qa_ap["id"]
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    get_meta = get_metadata or (lambda: (api("issue", "get", control_id).get("metadata") or {}))

    def _default_set(key, value):
        api("issue", "metadata", "set", control_id, "--key", key, "--type", "string", "--value", value)
        if get_meta().get(key) != value:
            raise ValueError(f"CONTROL update not confirmed: {key}")

    def _default_delete(key):
        api("issue", "metadata", "delete", control_id, "--key", key)
        if key in get_meta():
            raise ValueError(f"CONTROL delete not confirmed: {key}")

    write_meta = set_meta or _default_set
    remove_meta = delete_meta or _default_delete
    explore_pause = parse_explore_pause(metadata.get(EXPLORE_PAUSE_KEY))
    resumed_rec = parse_explore_resumed_at(metadata.get(EXPLORE_RESUMED_AT_KEY))

    if work_mode == "existing-only":
        if qa_ap.get("status") == "active":
            encoded = encode_explore_pause(qa_id, paused_at=format_utc(now_utc), reason="existing-only")
            write_meta(EXPLORE_PAUSE_KEY, encoded)
            try:
                api("autopilot", "update", qa_id, "--status", "paused")
                fresh_detail = api("autopilot", "get", qa_id)
                if fresh_detail["autopilot"].get("status") != "paused":
                    raise ValueError("Explorebot pause not confirmed")
            except Exception:
                if explore_pause is None:
                    try:
                        remove_meta(EXPLORE_PAUSE_KEY)
                    except Exception:
                        pass
                raise
            if EXPLORE_RESUMED_AT_KEY in metadata:
                remove_meta(EXPLORE_RESUMED_AT_KEY)
            return dict(action="paused", detail=fresh_detail)
        if EXPLORE_RESUMED_AT_KEY in metadata:
            remove_meta(EXPLORE_RESUMED_AT_KEY)
        return dict(action="unchanged", detail=qa_detail)

    if work_mode == "explore":
        if explore_pause and explore_pause["id"] == qa_id and qa_ap.get("status") == "paused":
            resumed_encoded = encode_explore_resumed_at(qa_id, now_utc)
            write_meta(EXPLORE_RESUMED_AT_KEY, resumed_encoded)
            resumed_active = False
            try:
                api("autopilot", "update", qa_id, "--status", "active")
                fresh_detail = api("autopilot", "get", qa_id)
                if fresh_detail["autopilot"].get("status") != "active":
                    raise ValueError("Explorebot resume not confirmed")
                resumed_active = True
                if qa_spec and fresh_detail.get("triggers"):
                    fresh_detail = refresh_overdue_schedule(api, fresh_detail, qa_spec, now_utc)
            except Exception:
                if resumed_active:
                    try:
                        api("autopilot", "update", qa_id, "--status", "paused")
                    except Exception:
                        pass
                if resumed_rec is None:
                    try:
                        remove_meta(EXPLORE_RESUMED_AT_KEY)
                    except Exception:
                        pass
                raise
            remove_meta(EXPLORE_PAUSE_KEY)
            return dict(action="resumed", detail=fresh_detail)
        if EXPLORE_PAUSE_KEY in metadata and (
            qa_ap.get("status") == "active" or not explore_pause or explore_pause["id"] != qa_id
        ):
            remove_meta(EXPLORE_PAUSE_KEY)
        if EXPLORE_RESUMED_AT_KEY in metadata and (
            qa_ap.get("status") != "active"
            or not resumed_rec
            or resumed_rec["id"] != qa_id
            or _explore_resume_settled(metadata, resumed_rec, now_utc)
        ):
            remove_meta(EXPLORE_RESUMED_AT_KEY)
    return dict(action="unchanged", detail=qa_detail)


def _valid_test_baseline_blocked(raw, completed, now, stale_after):
    """Accept a baseline-blocked record only when fresh and tied to the latest completed Testbot Run."""
    if not raw or not completed:
        return None
    try:
        record = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict) or record.get("phase") != "baseline":
        return None
    base = record.get("base")
    task_id = record.get("task_id")
    at_raw = record.get("at")
    if (not valid_sha(base) or not isinstance(task_id, str) or not task_id
            or not isinstance(at_raw, str) or not at_raw):
        return None
    try:
        stamp = datetime.fromisoformat(at_raw.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
    except ValueError:
        return None
    latest_completed = completed[-1]
    if latest_completed.get("task_id") != task_id:
        return None
    if not run_time(latest_completed) <= stamp <= now:
        return None
    if (now - stamp).total_seconds() > stale_after:
        return None
    return dict(at=at_raw, base=base, task_id=task_id)


def health_summary(state, plans, histories, metadata, now=None):
    now = now or datetime.now(timezone.utc)
    window = work_window_summary(metadata.get(WORK_WINDOW_KEY), now=now)
    schedule = work_schedule_summary(metadata.get(WORK_SCHEDULE_KEY), now=now)
    result = dict(observed_at=now.isoformat(), operator_hold=state.get("operator_hold") or metadata.get("mtw_native_operator_hold"),
                  merge_slot_held=MERGE_SLOT_KEY in metadata, work_window=window, work_schedule=schedule, lanes={})
    pending = dispatch_pending = 0
    blockers = []
    try:
        result["work_mode"] = parse_work_mode(metadata.get(WORK_MODE_KEY))
    except ValueError:
        result["work_mode"] = "invalid"
        blockers.append("invalid_work_mode")
    waiting = []
    invalid_window = window is not None and window["state"] == "invalid"
    if invalid_window:
        blockers.append("invalid_work_window")
    invalid_schedule = schedule is not None and schedule.get("state") == "invalid"
    if invalid_schedule:
        blockers.append("invalid_work_schedule")
    if not (invalid_window or invalid_schedule) and result["work_mode"] != "invalid":
        result["work_mode"] = effective_work_mode(metadata, now)
    for lane, plan in plans.items():
        ap = plan["data"]["autopilot"]
        spec = plan.get("spec", {})
        scheduled = None
        if ap["status"] == "active" and spec.get("cron"):
            try:
                triggers = plan["data"].get("triggers")
                validate_schedule(triggers, spec, allow_legacy=(lane == "general_patrol"))
                if schedule_overdue(triggers[0], now):
                    blockers.append("schedule_overdue:" + lane)
                scheduled = scheduled_status(triggers[0], histories[lane])
                if scheduled == "unknown":
                    blockers.append("scheduled_run_unverified:" + lane)
            except (KeyError, AttributeError, TypeError, ValueError):
                blockers.append("schedule_unverified:" + lane)
        rows = histories[lane]
        ordered = sorted(rows, key=lambda row: (run_time(row), row["id"]))
        latest = ordered[-1] if ordered else None
        # Skipped/cancelled runs do not prove that a provider accepted work.
        terminal = [row for row in ordered if row["status"] in {"completed", "failed"}]
        settled = terminal[-1] if terminal else None
        consecutive_failures = 0
        for row in reversed(terminal):
            if row["status"] == "failed":
                consecutive_failures += 1
            else:
                break
        consecutive_scheduled_failures = 0
        if scheduled is not None:
            triggers = plan["data"].get("triggers") or []
            trigger_id = triggers[0].get("id") if triggers and isinstance(triggers[0], dict) else None
            sched_terminal = [
                row for row in ordered
                if row.get("source") == "schedule"
                and (trigger_id is None or row.get("trigger_id") == trigger_id)
                and row.get("status") in {"completed", "failed", "timed_out", "canceled", "cancelled"}
            ]
            for row in reversed(sched_terminal):
                if row["status"] != "completed":
                    consecutive_scheduled_failures += 1
                else:
                    break
        outstanding = sum(row["status"] not in TERMINAL for row in rows)
        pending += outstanding
        if lane in ("dev", "qa", "qa_handoff", "ci"):
            dispatch_pending += outstanding
        stale_after = {"dev": 3 * DEV_INTERVAL_MINUTES * 60, "qa_handoff": 3 * DEV_INTERVAL_MINUTES * 60,
                       "ci": 3600,
                       "scan": 6 * 3600, "test": 6 * 3600,
                       "general_patrol": 12 * 3600}.get(lane, 5400)
        heartbeat = metadata.get("mtw_native_heartbeat" if lane == "dev" else f"mtw_native_{lane}_heartbeat")
        # CONTROL survives handover. Only runs of this exact rule can establish
        # when its own heartbeats could have started.
        completed = [row for row in terminal if row["status"] == "completed"]
        age, heartbeat_state = _classify_heartbeat(heartbeat, completed, now, stale_after)
        latest_completed_at = latest_completed_run_id = latest_completed_age = None
        if completed:
            latest_completed_run_id = completed[-1]["id"]
            latest_completed_at, completed_dt = _completed_timestamp(completed[-1])
            latest_completed_age = (now - completed_dt).total_seconds()
        error = settled.get("failure_reason") if settled and settled["status"] == "failed" else None
        # A different failure is useful diagnostic information, not proof of quota recovery.
        quota_failures, probes = quota_assessment(state, lane, plan.get("id"), terminal, metadata, now)
        if quota_failures:
            blockers.append("provider_quota:" + lane)
        if probes:
            result.setdefault("quota_recovery_pending", {})[lane] = [r["id"] for r in probes]
            waiting.append(lane)
        if error and not quota_failure(error):
            blockers.append("latest_run_failed:" + lane)
        historical_schedule_failure = False
        if scheduled in ("failed", "timed_out", "canceled", "cancelled") and not error:
            failures = [r for r in ordered if r.get("source") == "schedule" and r.get("status") in
                        ("failed", "timed_out", "canceled", "cancelled")]
            historical_schedule_failure = bool(
                lane in ("dev", "qa", "qa_handoff") and heartbeat_state == "fresh" and completed and failures
                and all(quota_failure(r.get("failure_reason")) for r in failures)
                and run_time(completed[-1]) > max(run_time(r) for r in failures)
                and datetime.fromisoformat(heartbeat.replace("Z", "+00:00")) >= run_time(completed[-1]))
            if not historical_schedule_failure:
                blockers.append("scheduled_run_failed:" + lane)
        read_only = lane.startswith("general_") or (
            (lane == "scan" and state.get("scan_git_authorization", {}).get("publish") == "deny")
            or (lane == "test" and state.get("test_git_authorization", {}).get("publish") == "deny")
        )
        if ap["status"] == "active" and not completed and not lane.startswith("general_"):
            blockers.append("awaiting_completed_run:" + lane)
        baseline_blocked = None
        if ap["status"] == "active" and not read_only:
            grace = (not result["operator_hold"] and (not window or window["state"] == "armed")
                     and (_waiting_after_resume(state, lane, plan.get("id"), now, stale_after)
                          or (lane == "qa" and _waiting_after_explore_resume(metadata, plan.get("id"), now, stale_after))))
            if lane == "test":
                baseline_blocked = _valid_test_baseline_blocked(
                    metadata.get(TEST_BASELINE_BLOCKED_KEY), completed, now, stale_after
                )
            # With intake closed, Testbot can finish without publishing or writing a heartbeat.
            if lane == "test" and not invalid_window and not invalid_schedule and intake_closed(metadata, now):
                # Long-running work may have just finished. Creation time only
                # serves as a conservative fallback for older Run records.
                finished = max((run_time(dict(created_at=row.get("completed_at") or row["created_at"]))
                                for row in completed), default=None)
                drain_stale_after = 5400
                drain_grace = (not result["operator_hold"] and (not window or window["state"] == "armed")
                               and _waiting_after_resume(state, lane, plan.get("id"), now, drain_stale_after))
                if finished and not 0 <= (now - finished).total_seconds() <= drain_stale_after:
                    if drain_grace and finished <= now:
                        waiting.append(lane)
                    else:
                        blockers.append("stale_completed_run:test")
            elif age is None or age > stale_after:
                # A verified baseline gate failure keeps Testbot alive without faking publication heartbeat.
                if lane == "test" and baseline_blocked is not None:
                    pass
                # Never excuse malformed, future or unrelated heartbeat evidence.
                elif grace and completed and (heartbeat is None or age is not None):
                    waiting.append(lane)
                else:
                    blockers.append("missing_or_stale_heartbeat:" + lane)
        latest_completed_hint = _classify_completed_run_hint(lane, completed[-1]) if completed else None
        recent_blocker_hint = (
            _recent_root_blocker_hint(lane, completed, now, stale_after)
            if latest_completed_hint in ("wait_deployment", "tip_changed")
            else None
        )
        lane_summary = dict(status=ap["status"], runs=len(rows), pending_or_running=outstanding,
            scheduled_status=scheduled,
            latest_status=latest["status"] if latest else None, latest_error=error,
            latest_terminal_status=settled["status"] if settled else None,
            consecutive_failures=consecutive_failures,
            consecutive_scheduled_failures=consecutive_scheduled_failures,
            latest_run_id=latest["id"] if latest else None, heartbeat=heartbeat, heartbeat_age_seconds=age,
            heartbeat_state=heartbeat_state, stale_after_seconds=stale_after,
            latest_completed_at=latest_completed_at, latest_completed_run_id=latest_completed_run_id,
            latest_completed_age_seconds=latest_completed_age)
        if latest_completed_hint is not None:
            lane_summary["latest_completed_hint"] = latest_completed_hint
        if historical_schedule_failure:
            lane_summary["historical_scheduled_failure"] = True
        if recent_blocker_hint is not None:
            lane_summary["recent_blocker_hint"] = recent_blocker_hint
        if baseline_blocked is not None:
            lane_summary["baseline_blocked"] = baseline_blocked
        result["lanes"][lane] = lane_summary
    if dispatch_pending > DISPATCH_BACKLOG_LIMIT:
        blockers.append("dispatch_backlog")
    pipeline = [p for lane, p in plans.items() if lane not in PROJECT_REPORTS]
    paused = pipeline and all(p["data"]["autopilot"]["status"] == "paused" for p in pipeline)
    result.update(pending_or_running=pending, blockers=blockers,
        status="paused" if paused else "degraded" if blockers or result["operator_hold"] else "active")
    if waiting:
        result["waiting_after_resume"] = list(dict.fromkeys(waiting))
        if result["status"] == "active":
            result["status"] = "awaiting_run"
    return result


def quota_activation(state, plans, paused, *, metadata=None):
    """Preserve the exact set eligible for the wizard's explicit quota recovery."""
    activation = dict(state.get("activation", {}), status="quota_blocked")
    # Explicit None distinguishes manual Dev pause from old caches without this key.
    if state.get("activation", {}).get("status") != "quota_blocked":
        activation.setdefault("paused_dispatch_autopilot_id", None)
    paused_set = set(paused)
    if metadata:
        quota_rec = parse_protection_receipt(metadata.get("mtw_native_protection"), scope_digest(state), kind="quota")
        if quota_rec:
            paused_set.update(quota_rec["paused"])
    for lane, plan in plans.items():
        if plan["id"] in paused_set:
            if lane == "qa":
                activation["paused_qa_autopilot_ids"] = [plan["id"]]
            else:
                key = "dispatch" if lane == "dev" else lane
                activation[f"paused_{key}_autopilot_id"] = plan["id"]
    return activation


def _verify_live_rule(api, plan, state):
    """Fetch a single rule and verify its pinned ownership and target identity."""
    detail = api("autopilot", "get", plan["id"])
    expected = plan["data"]["autopilot"]
    current = detail["autopilot"]
    keys = ("id", "project_id", "title", "description", "assignee_id",
            "execution_mode", "created_by_type", "created_by_id")
    if (current.get("status") not in ("active", "paused")
            or any(k in expected and current.get(k) != expected.get(k) for k in keys)):
        raise ValueError("Native Autopilot identity changed")
    return detail


def _paused_window_ids(metadata):
    raw = metadata.get(WORK_WINDOW_KEY)
    if raw is None or raw == "":
        return set(), False
    window = parse_work_window(raw)
    if window["state"] == "paused":
        return set(window.get("paused_autopilot_ids") or []), True
    # An armed deadline closes intake only. Resume must preserve the batch.
    return set(), False


def scheduled_work_window_resume(state, plans, summary, metadata, now):
    """Resume a schedule-paused installation in the next period, including later the same day."""
    raw_schedule = metadata.get(WORK_SCHEDULE_KEY)
    raw_window = metadata.get(WORK_WINDOW_KEY)
    if not raw_schedule or not raw_window:
        return None, None
    try:
        schedule = parse_work_schedule(raw_schedule)
        window = parse_work_window(raw_window)
    except ValueError:
        return None, None
    if not schedule or not schedule["enabled"] or not window:
        return None, None
    st = work_schedule_state(schedule, now=now)
    if not st["in_window"]:
        return None, None
    if (metadata.get("mtw_native_operator_hold") != WORK_WINDOW_HOLD_VALUE
            or state.get("operator_hold") not in (None, WORK_WINDOW_HOLD_VALUE)
            or any(metadata.get(k) for k in ("mtw_admin_transfer", "mtw_native_maintenance",
                                             "mtw_native_protection", MERGE_SLOT_KEY))
            or any(state.get(k) for k in ("pending_registration", "paused_for_update",
                                          "paused_for_update_ids", "activation_rollback_pending"))
            or state.get("activation", {}).get("status") == "quota_blocked"
            or any(b.startswith("provider_quota:") or b in ("invalid_work_window", "invalid_work_schedule")
                   for b in summary.get("blockers", []))):
        return None, None
    if window.get("state") != "paused" or window.get("mode") == "pause_now" or window.get("origin") == "manual":
        return None, None
    if (window.get("origin") != "schedule"
            and window.get("mode") not in ("schedule", "run_for", "pause_at")
            and window.get("window_mode") not in ("run_for", "pause_at")):
        return None, None
    if schedule.get("version") != 2 and window.get("schedule_date") and window.get("schedule_date") >= st["period_date"]:
        return None, None
    paused_at_raw = window.get("paused_at")
    if not isinstance(paused_at_raw, str) or not paused_at_raw:
        return None, None
    try:
        paused_at = datetime.fromisoformat(paused_at_raw.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if paused_at.tzinfo is None:
        return None, None
    if schedule.get("version") == 2 or not (window.get("schedule_date") and window["schedule_date"] < st["period_date"]):
        if paused_at.astimezone(timezone.utc) >= st["period_start"]:
            return None, None
    next_window = schedule_window_record(schedule, now=now)
    report_ids = {p["id"] for lane, p in plans.items() if lane in PROJECT_REPORTS}
    retired = retired_autopilot_ids(state)
    plan_ids = {p["id"] for p in plans.values()}
    candidates = [rid for rid in (window.get("paused_autopilot_ids") or [])
                  if rid not in report_ids and rid not in retired]
    qa_id = plans["qa"]["id"] if "qa" in plans else None
    explore_pause = parse_explore_pause(metadata.get(EXPLORE_PAUSE_KEY))
    explore_id = explore_pause["id"] if (explore_pause and explore_pause["id"] == qa_id and qa_id not in retired) else None
    if next_window.get("work_mode") == "existing-only":
        candidates = [rid for rid in candidates if rid != qa_id]
    elif explore_id and explore_id not in candidates and plans["qa"]["data"]["autopilot"]["status"] == "paused":
        candidates.append(explore_id)
    if not candidates or set(candidates) - plan_ids:
        return None, None
    return sorted(set(candidates)), next_window


def release_hold(home, state, plans, identity, resume, *, extra_resume_ids=(), now=None, api=None, only_ids=None,
                 replace_window_encoded=None):
    """Keep CONTROL guarded until the last rule is confirmed and undo uncertain writes."""
    api = api or cli
    control = state["control_issue"]
    key = "mtw_native_operator_hold"
    metadata = identity()
    original_window_raw = metadata.get(WORK_WINDOW_KEY)
    original_explore_paused_raw = metadata.get(EXPLORE_PAUSE_KEY)
    replacement_window = parse_work_window(replace_window_encoded) if replace_window_encoded is not None else None
    window_ids, clear_window = _paused_window_ids(metadata)
    projected_meta = dict(metadata)
    if replace_window_encoded is not None:
        projected_meta[WORK_WINDOW_KEY] = replace_window_encoded
    elif clear_window:
        projected_meta.pop(WORK_WINDOW_KEY, None)
    target_mode = effective_work_mode(projected_meta, now or datetime.now(timezone.utc))
    retired_ids = retired_autopilot_ids(state)
    qa_id = plans["qa"]["id"] if "qa" in plans else None
    explore_pause = parse_explore_pause(original_explore_paused_raw)
    explore_id = explore_pause["id"] if (explore_pause and explore_pause["id"] == qa_id and qa_id not in retired_ids) else None

    wanted = (set(state.get("pause_protection", {}).get("paused_here", [])) | window_ids | set(extra_resume_ids)) if resume else set()
    if resume and only_ids is None and target_mode != "existing-only" and explore_id:
        wanted.add(explore_id)
    wanted.difference_update(retired_ids)
    if only_ids is not None:
        selected = set(only_ids)
        if not resume or not selected or not selected <= wanted:
            raise ValueError("Selected rules were not part of this pause")
        wanted = selected
    # Older pause receipts may include reports. Only explicit resume-all can select them.
    wanted.difference_update(p["id"] for lane, p in plans.items()
                             if lane in PROJECT_REPORTS and p["id"] not in extra_resume_ids)
    keep_explore_pause_encoded = None
    delete_explore_pause = False
    hold = metadata.get(key)
    work_window_resume = (hold == WORK_WINDOW_HOLD_VALUE or clear_window or replace_window_encoded is not None)
    if resume:
        if work_window_resume and target_mode == "existing-only" and qa_id:
            if qa_id in wanted and (only_ids is None or qa_id not in only_ids):
                wanted.discard(qa_id)
                if not explore_id:
                    parsed_win = parse_work_window(original_window_raw) if original_window_raw else None
                    keep_explore_pause_encoded = encode_explore_pause(
                        qa_id,
                        paused_at=parsed_win.get("paused_at") if parsed_win else None,
                        reason="existing-only",
                    )
            elif only_ids is not None and qa_id in window_ids and qa_id not in wanted and not explore_id:
                parsed_win = parse_work_window(original_window_raw) if original_window_raw else None
                keep_explore_pause_encoded = encode_explore_pause(
                    qa_id,
                    paused_at=parsed_win.get("paused_at") if parsed_win else None,
                    reason="existing-only",
                )
        elif target_mode != "existing-only" and original_explore_paused_raw is not None and (only_ids is None or (explore_id and explore_id in wanted)):
            delete_explore_pause = True
    if wanted - {plan["id"] for plan in plans.values()}:
        raise ValueError("Held automation identity changed; re-inspect before resuming")
    for lane, plan in plans.items():
        if plan["id"] in wanted:
            validate_schedule(plan["data"].get("triggers"), plan["spec"], allow_legacy=(lane == "general_patrol"))
    protection = metadata.get("mtw_native_protection")
    if hold and state.get("operator_hold", hold) != hold:
        raise ValueError("Operator hold changed; re-inspect before proceeding")
    attempted = []
    window_replaced = False
    explore_pause_written = False
    explore_pause_deleted = False

    def set_control(field, value):
        api("issue", "metadata", "set", control, "--key", field, "--type", "string", "--value", value)
        if identity().get(field) != value:
            raise ValueError(f"CONTROL update not confirmed: {field}")

    if wanted and not hold:
        # A previous --unhold may have cleared the guard without enabling any rule.
        hold = state.get("operator_hold") or "protection"
        state["operator_hold"] = hold
        save(home / "native.json", state)
        set_control(key, hold)

    try:
        for lane, plan in plans.items():
            if plan["id"] not in wanted:
                continue
            detail = _verify_live_rule(api, plan, state)
            validate_schedule(detail.get("triggers"), plan["spec"], allow_legacy=(lane == "general_patrol"))
            fresh = detail["autopilot"]
            if identity().get(key) != hold:
                raise ValueError("Operator hold changed during resume")
            if fresh["status"] == "paused":
                # Include the current write even if its response is lost.
                attempted.append((lane, fresh["id"]))
                api("autopilot", "update", fresh["id"], "--status", "active")
            detail = _verify_live_rule(api, plan, state)
            validate_schedule(detail.get("triggers"), plan["spec"], allow_legacy=(lane == "general_patrol"))
            current = detail["autopilot"]
            if current.get("id") != plan["id"] or current.get("status") != "active":
                raise ValueError("Autopilot resume not confirmed")
            plan["data"] = refresh_overdue_schedule(
                api, detail, plan["spec"], now or datetime.now(timezone.utc),
                allow_legacy=(lane == "general_patrol"),
            )
        if wanted:
            set_control("mtw_native_activation", "awaiting_run")
        metadata = identity()
        if metadata.get(key) != hold:
            raise ValueError("Operator hold changed during resume")
        if keep_explore_pause_encoded is not None:
            set_control(EXPLORE_PAUSE_KEY, keep_explore_pause_encoded)
            explore_pause_written = True
            metadata = identity()
        if replace_window_encoded is not None:
            set_control(WORK_WINDOW_KEY, replace_window_encoded)
            window_replaced = True
            metadata = identity()
        elif clear_window and WORK_WINDOW_KEY in metadata:
            api("issue", "metadata", "delete", control, "--key", WORK_WINDOW_KEY)
            metadata = identity()
            if WORK_WINDOW_KEY in metadata:
                raise ValueError("Work window removal was not confirmed")
        if delete_explore_pause and EXPLORE_PAUSE_KEY in metadata:
            api("issue", "metadata", "delete", control, "--key", EXPLORE_PAUSE_KEY)
            explore_pause_deleted = True
            metadata = identity()
            if EXPLORE_PAUSE_KEY in metadata:
                raise ValueError("Explore pause removal was not confirmed")
        if key in metadata:
            api("issue", "metadata", "delete", control, "--key", key)
            metadata = identity()
            if key in metadata:
                raise ValueError("Operator hold removal was not confirmed")
        if replace_window_encoded is not None or clear_window:
            if clear_report_parts(api, control, metadata):
                metadata = identity()
        updated = dict(state)
        updated.pop("operator_hold", None)
        if replacement_window is not None:
            updated["work_window"] = replacement_window
        elif clear_window:
            updated.pop("work_window", None)
        if resume:
            updated.pop("pause_protection", None)
        if wanted:
            updated["activation"] = {"status": "awaiting_run"}
            if hold in (WORK_WINDOW_HOLD_VALUE, "protection") and attempted:
                # Start after the hold is confirmed gone, not at command start.
                updated["activation"].update(
                    window_resumed_at=(now or datetime.now(timezone.utc)).isoformat(),
                    window_resumed_rules=dict(attempted),
                )
        save(home / "native.json", updated)
    except Exception as error:
        if not wanted:
            raise
        pending = []
        try:
            if not identity().get(key):
                set_control(key, hold)
        except Exception:
            pending.append(key)
        if window_replaced and original_window_raw is not None:
            try:
                set_control(WORK_WINDOW_KEY, original_window_raw)
            except Exception:
                pending.append(WORK_WINDOW_KEY)
        if explore_pause_written:
            try:
                if original_explore_paused_raw is None:
                    api("issue", "metadata", "delete", control, "--key", EXPLORE_PAUSE_KEY)
                else:
                    set_control(EXPLORE_PAUSE_KEY, original_explore_paused_raw)
            except Exception:
                pending.append(EXPLORE_PAUSE_KEY)
        if explore_pause_deleted and original_explore_paused_raw is not None:
            try:
                set_control(EXPLORE_PAUSE_KEY, original_explore_paused_raw)
            except Exception:
                pending.append(EXPLORE_PAUSE_KEY)
        for lane, rule_id in reversed(attempted):
            try:
                fresh = _verify_live_rule(api, plans[lane], state)["autopilot"]
                identity()
                if fresh["status"] == "active":
                    api("autopilot", "update", rule_id, "--status", "paused")
                if api("autopilot", "get", rule_id)["autopilot"]["status"] != "paused":
                    pending.append(rule_id)
            except Exception:
                pending.append(rule_id)
        try:
            if identity().get(key) == hold:
                set_control("mtw_native_activation", "paused")
        except Exception:
            pending.append("mtw_native_activation")
        if pending:
            raise RuntimeError("Resume failed; rollback unconfirmed: " + ", ".join(pending)) from error
        raise
    if resume and protection and metadata.get("mtw_native_protection") == protection:
        metadata = retire_resumed_protection(
            home, updated, api, protection, backlog_ids=wanted if hold == "protection" else (),
        ) or metadata
    return updated, metadata, [rule_id for _, rule_id in attempted]


def retired_autopilot_ids(state):
    return {state[k] for k in ("retired_ci_autopilot_id", "retired_scan_autopilot_id",
                               "retired_test_autopilot_id", "retired_qa_handoff_autopilot_id",
                               "retired_general_commits_autopilot_id", "retired_general_release_autopilot_id") if state.get(k)}


def protection_state(state, summary, metadata):
    scope = scope_digest(state)
    quota_rec = parse_protection_receipt(metadata.get("mtw_native_protection"), scope, kind="quota")
    backlog_rec = parse_protection_receipt(metadata.get("mtw_native_protection"), scope, kind="backlog")
    active_quota_hold = quota_rec is not None and (
        metadata.get("mtw_native_operator_hold") == "protection"
        or metadata.get("mtw_native_activation") in ("paused", "quota_blocked"))
    quota = (state.get("activation", {}).get("status") == "quota_blocked"
             or active_quota_hold
             or any(b.startswith("provider_quota:") for b in summary["blockers"]))
    return quota, quota_rec, backlog_rec


def pause_managed_rules(home, state, plans, identity, summary, metadata, *, hold_value, reasons, paused_here, quota,
                        api=None, before_activation=None):
    """Hold CONTROL first, pause active non-report rules with read-back, then mark activation paused."""
    api = cli if api is None else api
    control_id = state["control_issue"]
    identity()
    state["operator_hold"] = hold_value
    state["pause_protection"] = dict(observed_at=summary["observed_at"], reasons=reasons, paused_here=paused_here)
    state.pop("paused_for_update_ids", None)
    state.pop("paused_for_update", None)
    if quota:
        state["activation"] = quota_activation(state, plans, paused_here, metadata=metadata)
    save(home / "native.json", state)  # Persist intent before a request can lose its response.
    api("issue", "metadata", "set", control_id, "--key", "mtw_native_operator_hold", "--type", "string", "--value", hold_value)
    if identity().get("mtw_native_operator_hold") != hold_value:
        raise ValueError("Operator hold was not confirmed; pause intent remains in the cache")
    for lane, plan in plans.items():
        if lane in PROJECT_REPORTS:
            continue
        fresh = _verify_live_rule(api, plan, state)["autopilot"]
        identity()
        if fresh["status"] == "active":
            if fresh["id"] not in paused_here:
                paused_here.append(fresh["id"])
                if quota:
                    state["activation"] = quota_activation(state, plans, paused_here, metadata=metadata)
                save(home / "native.json", state)
            api("autopilot", "update", fresh["id"], "--status", "paused")
        if api("autopilot", "get", fresh["id"])["autopilot"]["status"] != "paused":
            raise ValueError("Autopilot pause not confirmed; re-inspect before proceeding")
    if before_activation is not None:
        before_activation()
    api("issue", "metadata", "set", control_id, "--key", "mtw_native_activation", "--type", "string", "--value", "paused")
    if not quota:
        state["activation"] = dict(state.get("activation", {}), status="paused")
    save(home / "native.json", state)


def control_snapshot(state, owner, dispatch, scan, test, api, *, verify_aux_publishers=True, check_archived=False,
                     check_workspace=False, dispatch_check=None, dispatch_error=None, control_error=None):
    """Read each pinned identity once per check. Never reuse a snapshot across writes."""
    nodes = {"dispatch": dispatch}
    if verify_aux_publishers:
        nodes.update(scan=scan, test=test,
                     explore=next((n for n in state.get("agents", []) if n.get("role") == "Explorebot"), None),
                     general=next((n for n in state.get("agents", []) if n.get("role") == "Generalbot"), None))
    rows = ({"dispatch": api("agent", "get", dispatch["agent_id"])} if not verify_aux_publishers else
            parallel_reads({role: lambda agent=n["agent_id"]: api("agent", "get", agent)
                            for role, n in nodes.items() if n}))
    scope_aliases = {"scan": ("feature", "scan"), "test": ("testcase", "test")}
    for role, current in rows.items():
        n = nodes[role]
        accepted_roles = scope_aliases.get(role, (role,))
        if (current.get("id") != n["agent_id"] or current.get("name") != n["agent_name"]
                or current.get("owner_id") != owner or current.get("runtime_id") != state["bindings"][n["agent_name"]]
                or (check_archived and current.get("archived_at"))
                or not any(matches_scope(state, current, sr) for sr in accepted_roles)):
            if role == "dispatch" and dispatch_error:
                raise ValueError(dispatch_error)
            label = {"dispatch": "Dispatch", "explore": "Explorebot", "scan": "Featurebot", "test": "Testcasebot", "general": "Generalbot"}[role]
            raise ValueError(f"Native {label} identity changed")
    if dispatch_check is not None:
        dispatch_check(rows["dispatch"])
    # CONTROL is deliberately last: a hold may arrive during the parallel agent reads.
    item = api("issue", "get", state["control_issue"])
    meta, scope = item.get("metadata"), scope_digest(state)
    if (not isinstance(meta, dict) or not matches_control(item, state["control_issue"], state["project"], scope)
            or (check_workspace and item.get("workspace_id") != state["workspace"])
            or meta.get("mtw_native_scope") != scope or meta.get("mtw_dispatcher_id") != dispatch["agent_id"]):
        raise ValueError(control_error or "Native control identity changed")
    return meta, rows["dispatch"]


def check_admin_cache_locks(home, *, block_admin_switch=False,
                            admin_switch_error="管理员切换中，不能修改自动化",
                            cleanup_error="Cleanup is in progress"):
    home = Path(home).expanduser().resolve()
    if block_admin_switch and (home / "admin-switch.json").exists():
        raise ValueError(admin_switch_error)
    if (home / "cleanup-state.json").exists():
        raise ValueError(cleanup_error)
    return home


def load_admin_control_context(
    home_or_state, *, api=None, apply=False, require_member_admin=False, verify_aux_publishers=True,
    owner_id=None, initial_snapshot=True, require_control_issue=False, require_dispatcher_binding=False,
    check_archived=False, check_workspace=False, dispatch_check=None,
    admin_switch_error="管理员切换中，不能修改自动化", cleanup_error="Cleanup is in progress",
    owner_error="Use the original administrator's native cache and account",
    dispatch_error=None, control_error=None, hooks=None,
):
    """Load and verify local administrator suite state, operator identity, and CONTROL snapshot."""
    h = hooks or {}
    api = cli if api is None else api
    home = None if isinstance(home_or_state, dict) else check_admin_cache_locks(
        home_or_state, block_admin_switch=apply, admin_switch_error=admin_switch_error, cleanup_error=cleanup_error)
    state = home_or_state if home is None else h.get("native_state", native_state)(home)
    nodes = h.get("native_agents", native_agents)(state)
    if require_control_issue and (not nodes or not state.get("control_issue")):
        raise ValueError("Select the original administrator's native installation cache")
    if home is not None:
        h.get("check_scope", check_scope)(state)
    if owner_id is None:
        user = api("user", "profile", "get")
        if not state.get("owner") or user.get("id") != state.get("owner"):
            raise ValueError(owner_error)
        owner_id = user["id"]
        if apply or require_member_admin:
            from workflow_admin import require_admin
            require_admin(api("workspace", "member", "list"), owner_id)
    node = nodes[0]
    if require_dispatcher_binding and (
        not isinstance(node, dict) or not node.get("agent_id") or not node.get("agent_name")
        or not isinstance(state.get("bindings"), dict) or not state["bindings"].get(node["agent_name"])
    ):
        raise ValueError("Incomplete native dispatcher identity record")
    scan = next((n for n in nodes if n.get("role") in ("Featurebot", "Scanbot")), None) if verify_aux_publishers else None
    test_node = next((n for n in nodes if n.get("role") in ("Testcasebot", "Testbot")), None) if verify_aux_publishers else None
    snap_kw = {k: v for k, v in (
        ("verify_aux_publishers", verify_aux_publishers), ("check_archived", check_archived),
        ("check_workspace", check_workspace), ("dispatch_check", dispatch_check),
        ("dispatch_error", dispatch_error), ("control_error", control_error),
    ) if (k == "verify_aux_publishers" and not v) or (k != "verify_aux_publishers" and v)}
    snap_fn = h.get("control_snapshot", control_snapshot)
    snapshot = lambda: snap_fn(state, owner_id, node, scan, test_node, api, **snap_kw)
    identity = lambda: snapshot()[0]
    metadata, dispatch = snapshot() if initial_snapshot else (None, None)
    return dict(home=home, state=state, owner=owner_id, nodes=nodes, node=node, scan=scan, test_node=test_node,
                snapshot=snapshot, identity=identity, metadata=metadata, dispatch=dispatch)


def active_rule_plans(home, state, scan, test_node, *, api=None, plan_rules_fn=None):
    """Build managed Autopilot plans and omit optional unconfigured scan/test lanes."""
    plans = (plan_rules if plan_rules_fn is None else plan_rules_fn)(home, state, state, cli if api is None else api)
    if "scan" in plans and not scan and not plans["scan"]["id"]:
        del plans["scan"]  # Preserve read-only inspection and holds for older installations.
    if "test" in plans and not test_node and not plans["test"]["id"]:
        del plans["test"]  # Testbot is optional per installation.
    return plans


def read_histories(plans, api, *, state=None):
    for lane, plan in plans.items():
        if not plan["data"]:
            raise ValueError(f"Missing native automation: {lane}")
    histories = parallel_reads({
        lane: lambda rid=plan["id"]: execution_history(api, rid) for lane, plan in plans.items()
    })
    autopilots = {lane: plan["data"]["autopilot"] for lane, plan in plans.items()}
    identify_previous_runtime_failures(state, autopilots, histories, api)
    return histories


def _quota_tasks(api, aid, wanted):
    """Read newest-first until the failed runs' tasks are found or history ends."""
    by_id = {}
    for tasks in agent_task_pages(api, aid):
        for task in tasks:
            if isinstance(task, dict) and task.get("id") in wanted:
                tid = task["id"]
                # A duplicate, even across pages, cannot prove the runtime.
                by_id[tid] = task if tid not in by_id else {}
        if len(by_id) == len(wanted):
            break
    return by_id


def identify_previous_runtime_failures(state, autopilots, histories, api):
    """Exclude old quota failures only when the run and current binding are verified."""
    for lane, rows in histories.items():
        for row in rows:
            row.pop("_mtw_other_runtime", None)  # Never trust a marker from a previous check or the API.
        failures = [r for r in unresolved_quota_failures(rows) if r.get("task_id")]
        if not failures or not state:
            continue
        ap = autopilots[lane]
        aid = ap.get("assignee_id") if ap.get("assignee_type", "agent") == "agent" else None
        if not aid:
            continue
        nodes = state.get("agents")
        bindings = state.get("bindings")
        if not isinstance(nodes, list) or not isinstance(bindings, dict):
            continue
        matches = [n for n in nodes if isinstance(n, dict) and n.get("agent_id") == aid]
        if len(matches) != 1 or not isinstance(matches[0].get("agent_name"), str):
            continue
        current = bindings.get(matches[0]["agent_name"])
        if not isinstance(current, str) or not current or not state.get("owner") or not state.get("workspace"):
            continue
        try:
            agent = api("agent", "get", aid)
            if (not isinstance(agent, dict) or agent.get("id") != aid or agent.get("runtime_id") != current
                    or agent.get("owner_id") != state.get("owner")
                    or agent.get("workspace_id") != state.get("workspace")):
                continue
            by_id = _quota_tasks(api, aid, {row["task_id"] for row in failures})
            for row in failures:
                task = by_id.get(row["task_id"], {})
                old_runtime = task.get("runtime_id")
                if (task.get("status") == "failed" and task.get("kind", "autopilot") == "autopilot"
                        and isinstance(old_runtime, str) and old_runtime.strip()
                        and old_runtime != current and task.get("agent_id", aid) == aid
                        and task.get("workspace_id", state["workspace"]) == state["workspace"]
                        and task.get("autopilot_run_id", row["id"]) == row["id"]):
                    row["_mtw_other_runtime"] = True
        except (RuntimeError, ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired):
            continue


def reconcile_quota_receipt(home, state, metadata, histories, summary, *, api=None):
    """Retry interrupted cleanup only after Dev has demonstrably resumed."""
    key = "mtw_native_protection"
    receipt = metadata.get(key)
    if (not receipt or summary["operator_hold"] or metadata.get("mtw_native_activation") != "active"
            or state.get("activation", {}).get("status") in ("paused", "quota_blocked")
            or any(state.get(k) for k in ("pause_protection", "paused_for_update", "paused_for_update_ids",
                                          "pending_registration", "activation_rollback_pending"))
            or any(b == "dispatch_backlog" or b.startswith("provider_quota:") or b.endswith(":dev")
                   for b in summary["blockers"])):
        return False

    def recovered(record, plans, fresh):
        # Scan may itself be waiting on this receipt. Use independent Dev evidence.
        window = work_window_summary(fresh.get(WORK_WINDOW_KEY))
        heartbeat = fresh.get("mtw_native_heartbeat")
        if (record["kind"] != "quota" or fresh.get("mtw_native_activation") != "active"
                or plans["dev"]["data"]["autopilot"]["status"] != "active"
                or (window and window["state"] != "armed")
                or not isinstance(heartbeat, str) or heartbeat != metadata.get("mtw_native_heartbeat")
                or not isinstance(record.get("since"), str)):
            return False
        try:
            since = datetime.fromisoformat(record["since"].replace("Z", "+00:00"))
            stamp = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - stamp).total_seconds()
            return (0 <= age <= 3 * DEV_INTERVAL_MINUTES * 60
                    and any(r["status"] == "completed" and since < run_time(r) <= stamp
                            for r in histories["dev"]))
        except (ValueError, TypeError, OverflowError):
            return False

    result = retire_resumed_protection(home, state, api or cli, receipt, recovery_check=recovered)
    return result is not None and key not in result


def inspect(home, *, hold=False, protect=False, unhold=False, resume=False, apply=False, notifier=None,
            recover_backlog=False, retire_quota_receipts=False, recover_work_window=False, scheduled=False, now=None):
    if retire_quota_receipts and (not apply or hold or protect or unhold or resume):
        raise ValueError("Quota receipt cleanup requires an independent apply pass")
    if recover_backlog and (not apply or hold or protect or unhold or resume):
        raise ValueError("Backlog recovery requires an independent apply pass")
    if recover_work_window and (not apply or hold or protect or unhold or resume):
        raise ValueError("Work window recovery requires an independent apply pass")
    if unhold and (hold or protect):
        raise ValueError("--unhold cannot be combined with --hold or --protect")
    if resume and not unhold:
        raise ValueError("--resume requires --unhold")
    def observe_now():
        return now or datetime.now(timezone.utc)

    if scheduled:
        home = check_admin_cache_locks(home, block_admin_switch=apply, admin_switch_error="管理员切换中，不能修改自动化")
        state = native_state(home)
        from watchdog_identity import authorize, recovery_api, work_window_resume_api
        if hold or protect or unhold or resume or not apply:
            raise ValueError("Unsupported watchdog operation")
        binding, run, task = authorize(home, state, cli)
        check_scope(dict(state, profile=None))
        ctx = load_admin_control_context(state, api=cli, owner_id=binding["owner"])
    else:
        ctx = load_admin_control_context(home, api=cli, apply=apply, admin_switch_error="管理员切换中，不能修改自动化")
        home, state = ctx["home"], ctx["state"]
    scan, test_node = ctx["scan"], ctx["test_node"]
    identity, metadata, dispatch = ctx["identity"], ctx["metadata"], ctx["dispatch"]
    runtime_guard = "MTW_NATIVE_DISPATCH_GUARDS 1" in (dispatch.get("instructions") or "").splitlines()
    plans = active_rule_plans(home, state, scan, test_node, api=cli)
    histories = read_histories(plans, cli, state=state)
    current_now = observe_now()
    summary = health_summary(state, plans, histories, metadata, now=current_now)
    reasons = [b for b in summary["blockers"] if b.startswith("provider_quota:") or b == "dispatch_backlog"]
    should_pause = hold or bool(protect and reasons)
    quota, quota_rec, backlog_rec = protection_state(state, summary, metadata)
    report_ids = {p["id"] for lane, p in plans.items() if lane in PROJECT_REPORTS}
    paused_here = [rid for rid in state.get("pause_protection", {}).get("paused_here", []) if rid not in report_ids]
    if retire_quota_receipts:
        receipt = metadata.get("mtw_native_protection")
        def retire(*args):
            return recovery_api(binding, run, cli, plans, receipt)(*args)
        summary["quota_receipt_retired"] = reconcile_quota_receipt(
            home, state, metadata, histories, summary, api=retire if scheduled and receipt else None)
    if recover_backlog and metadata.get("mtw_native_operator_hold") == "protection":
        from native_watchdog import backlog_ids
        wanted = backlog_ids(home, state, plans, summary, metadata)
        if wanted:
            def unchanged():
                fresh = identity()
                if (fresh.get("mtw_native_protection") != metadata.get("mtw_native_protection")
                        or any(fresh.get(k) for k in ("mtw_admin_transfer", "mtw_native_maintenance",
                                                      WORK_WINDOW_KEY, MERGE_SLOT_KEY))):
                    raise ValueError("Protection changed during recovery")
                return fresh

            if unchanged().get("mtw_native_operator_hold") != "protection":
                raise ValueError("Hold changed before recovery")
            api = recovery_api(binding, run, cli, plans, metadata["mtw_native_protection"], wanted) if scheduled else None
            state, metadata, resumed = release_hold(home, state, plans, unchanged, True, extra_resume_ids=wanted,
                                                    now=now, api=api)
            current_now = observe_now()
            summary = health_summary(state, plans, histories, metadata, now=current_now)
            summary["resumed_here"] = resumed
    if recover_work_window and metadata.get("mtw_native_operator_hold") == WORK_WINDOW_HOLD_VALUE:
        wanted, next_window = scheduled_work_window_resume(state, plans, summary, metadata, current_now)
        if wanted and next_window:
            schedule_raw = metadata[WORK_SCHEDULE_KEY]
            window_raw = metadata[WORK_WINDOW_KEY]
            next_encoded = encode_work_window(next_window)

            def unchanged_window():
                fresh = identity()
                if (fresh.get(WORK_SCHEDULE_KEY) != schedule_raw
                        or fresh.get(WORK_WINDOW_KEY) not in (window_raw, next_encoded)
                        or any(fresh.get(k) for k in ("mtw_admin_transfer", "mtw_native_maintenance",
                                                      "mtw_native_protection", MERGE_SLOT_KEY))
                        or fresh.get("mtw_native_operator_hold") not in (None, WORK_WINDOW_HOLD_VALUE)):
                    raise ValueError("Work window state changed during scheduled resume")
                return fresh

            if unchanged_window().get("mtw_native_operator_hold") != WORK_WINDOW_HOLD_VALUE:
                raise ValueError("Hold changed before work window resume")
            api = (work_window_resume_api(binding, run, cli, plans, schedule_raw, window_raw, next_encoded, wanted,
                                          explore_paused_raw=metadata.get(EXPLORE_PAUSE_KEY))
                   if scheduled else None)
            state, metadata, resumed = release_hold(
                home,
                state,
                plans,
                unchanged_window,
                True,
                extra_resume_ids=wanted,
                only_ids=wanted,
                now=now,
                api=api,
                replace_window_encoded=next_encoded,
            )
            current_now = observe_now()
            summary = health_summary(state, plans, histories, metadata, now=current_now)
            summary["work_window_resumed"] = resumed
    if unhold and apply:
        if resume and quota:
            raise ValueError("Installation is quota_blocked; confirm provider quota and resume via wizard --reuse --resume-native")
        if quota:
            state["activation"] = quota_activation(state, plans, paused_here, metadata=metadata)
        retired_ids = retired_autopilot_ids(state)
        extra_backlog_ids = (
            [rid for rid in backlog_rec["paused"] if rid not in report_ids and rid not in retired_ids]
            if (resume and backlog_rec is not None and metadata.get("mtw_native_operator_hold") == "protection")
            else ()
        )
        state, metadata, resumed = release_hold(
            home, state, plans, identity, resume, extra_resume_ids=extra_backlog_ids, now=now
        )
        current_now = observe_now()
        summary = health_summary(state, plans, histories, metadata, now=current_now)
        summary["resumed_here"] = resumed
    if scan:
        try:
            catalog = catalog_summary(state, allow_local_ref=True, github_fallback=scheduled)
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            catalog = dict(status="unverified")
            if scheduled:
                import traceback
                catalog["diagnostic"] = [type(error).__name__, *[
                    f"{Path(frame.filename).stem}.{frame.name}:{frame.lineno}"
                    for frame in traceback.extract_tb(error.__traceback__) if Path(frame.filename).parent == Path(__file__).parent]]
        if "scan" in summary["lanes"]:
            lane = summary["lanes"]["scan"]
            lane["catalog"] = catalog
            lane["publish"] = state.get("scan_git_authorization", {}).get("publish")
            if catalog["status"] != "valid" and lane["status"] == "active" and lane["publish"] != "deny":
                summary["blockers"].append("scan_catalog:" + catalog["status"])
                summary["status"] = "degraded"
        else:
            summary["catalog"] = catalog
    if test_node and "test" in summary["lanes"]:
        test_lane = summary["lanes"]["test"]
        test_lane["publish"] = state.get("test_git_authorization", {}).get("publish")
        test_lane["engine"] = test_node.get("engine")
        if state.get("test_playwright_setup"):
            test_lane["playwright_setup"] = state["test_playwright_setup"]
    if scheduled:
        summary.update(watchdog_run=run, watchdog_task=task)
    summary.update(runtime_guard_installed=runtime_guard,
                   queue_protection="read_on_next_guarded_run" if runtime_guard else "requires_dispatch_instruction_upgrade")
    summary.update(pause_requested=should_pause, unhold_requested=unhold, resume_requested=resume, apply=apply)
    if should_pause and apply:
        hold_value = "optimization" if hold else state.get("operator_hold") or metadata.get("mtw_native_operator_hold") or "protection"
        # Keep historical Run evidence; observed pause is not a new execution heartbeat.
        pause_managed_rules(home, state, plans, identity, summary, metadata,
                            hold_value=hold_value, reasons=reasons, paused_here=paused_here, quota=quota, api=cli)
        summary["status"] = "paused"
        summary["operator_hold"] = state.get("operator_hold")
        for lane, data in summary["lanes"].items():
            if lane not in PROJECT_REPORTS:
                data["status"] = "paused"
        if protect and reasons and not hold:
            feishu = notifier
            if feishu is None:
                try:
                    from feishu_notify import FeishuNotifier
                    feishu = FeishuNotifier.from_cache_dir(home, cli_fn=cli, dry_run=False)
                except Exception as exc:
                    summary["feishu_notification"] = {"status": "failed", "error": str(exc)}
                    feishu = None
            if feishu is not None:
                try:
                    targets = [x for x in (state.get("owner"), state.get("tech_lead")) if x]
                    summary["feishu_notification"] = feishu.notify(
                        event_type="system_block",
                        repository=state.get("repository", ""),
                        branch=state.get("branch", ""),
                        reason="native_health_protection_pause",
                        target_user_ids=targets,
                        fallback_user_ids=[state["tech_lead"]] if state.get("tech_lead") else (),
                        dedupe_key=f"system_block:{scope_digest(state)}:native_health_protection_pause:{','.join(sorted(reasons))}",
                        details=[
                            f"触发阻塞原因：{', '.join(reasons)}",
                            f"已暂停自动化数量：{len(paused_here)}",
                        ],
                    )
                except Exception as exc:
                    summary["feishu_notification"] = {"status": "failed", "error": str(exc)}
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--hold", action="store_true", help="Keep managed automations paused for optimization")
    parser.add_argument("--protect", action="store_true", help=f"Pause managed rules on observed quota failures or >{DISPATCH_BACKLOG_LIMIT} outstanding dispatch runs")
    parser.add_argument("--unhold", action="store_true", help="Remove operator_hold from CONTROL and local cache (keeps automations paused unless --resume is also passed)")
    parser.add_argument("--resume", action="store_true", help="With --unhold --apply, resume only rules paused by this hold when not quota_blocked")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.apply:
            from password_gate import require_update_authorization
            require_update_authorization(args.state_dir, interactive=sys.stdin.isatty(), purpose="native-health")
        from contextlib import nullcontext
        from installation_lock import installation_lock
        with installation_lock(args.state_dir, "native health apply") if args.apply else nullcontext():
            print(json.dumps(inspect(args.state_dir, hold=args.hold, protect=args.protect, unhold=args.unhold, resume=args.resume, apply=args.apply), ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
