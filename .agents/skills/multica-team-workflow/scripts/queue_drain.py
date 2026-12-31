"""Managed drain batches shared by the admin preview and both dispatch lanes."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import uuid

import qa_paths
from native_contract import (CONTROL_HOLDS, CONTROL_LABEL, EXPLORE_LABELS, INTAKE_STAGE, ISSUE_BUG_SOURCE_LABEL, MERGE_SLOT_KEY,
                             POLICY, PR_TYPE_LABELS, WORK_SCHEDULE_KEY, WORK_WINDOW_KEY, format_utc, issue_labels,
                             issue_meta, matches_control, parse_json_str, parse_work_schedule, parse_work_window,
                             work_schedule_state)
from workflow_admin import project_issues

CLOSING_KEY = "mtw_native_drain_closing"
RESERVATION_PREFIX = "mtw_intake."
REPORT_PREFIX = "mtw_drain_report."


def split_report(window):
    """Keep resume data in the window. Reuse bounded CONTROL keys for large reports."""
    raw = json.dumps(window["report"], ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    parts = {REPORT_PREFIX + str(i // 8000): raw[i:i+8000] for i in range(0, len(raw), 8000)}
    record = dict(window, report_parts=len(parts), report_sha256=hashlib.sha256(raw.encode()).hexdigest())
    del record["report"]
    return record, parts


def saved_report(window, meta):
    if "report_parts" not in window:
        return window.get("report")
    count = window["report_parts"]
    if type(count) is not int or not 0 < count <= len(meta):
        raise ValueError("Incomplete drain report")
    parts = [meta.get(REPORT_PREFIX + str(i)) for i in range(count)]
    if not all(isinstance(p, str) and p for p in parts):
        raise ValueError("Incomplete drain report")
    raw = "".join(parts)
    if hashlib.sha256(raw.encode()).hexdigest() != window.get("report_sha256"):
        raise ValueError("Drain report changed")
    return json.loads(raw)


def clear_report_parts(api, control, meta):
    """Remove any sharded mtw_drain_report.* keys left by a previous drain pause."""
    removed = []
    for key in sorted(k for k in (meta or {}) if k.startswith(REPORT_PREFIX)):
        api("issue", "metadata", "delete", control, "--key", key)
        removed.append(key)
    return removed


class IntakeClosed(ValueError):
    """A drain is intentional. Report findings on the existing issue instead."""


def expired_cutoff(window, now):
    if window and window.get("pause_at") and window.get("mode") != "pause_now":
        cutoff = datetime.fromisoformat(window["pause_at"].replace("Z", "+00:00"))
        if now >= cutoff:
            return cutoff
    return None


def intake_closed(meta, now=None):
    current_now = now or datetime.now(timezone.utc)
    if CLOSING_KEY in meta:
        return True
    window = parse_work_window(meta.get(WORK_WINDOW_KEY))
    if window is not None:
        if window.get("state") == "armed" and window.get("mode") == "schedule":
            schedule = parse_work_schedule(meta.get(WORK_SCHEDULE_KEY))
            if schedule and schedule.get("version") == 2:
                return not work_schedule_state(schedule, current_now)["in_window"]
        return (window.get("mode") == "drain" or window.get("state") == "paused"
                or expired_cutoff(window, current_now) is not None)
    schedule = parse_work_schedule(meta.get(WORK_SCHEDULE_KEY))
    if schedule and schedule["enabled"]:
        return not work_schedule_state(schedule, current_now)["in_window"]
    return False


def check_intake_control(api, iid, project, scope, *, followup_issue=None, check_holds=False, item=None):
    if item is None:
        item = api("issue", "get", iid)
    meta = issue_meta(item)
    if (not matches_control(item, iid, project, scope) or meta.get("mtw_native_scope") != scope
            or not meta.get("mtw_dispatcher_id")):
        raise ValueError("Invalid intake CONTROL")
    if followup_issue is not None:
        if CLOSING_KEY in meta:
            raise IntakeClosed("Closing intake snapshot")
        window = parse_work_window(meta.get(WORK_WINDOW_KEY))
        if window is not None:
            if window.get("state") == "paused":
                raise IntakeClosed("Work window is paused")
            if window.get("mode") == "drain" and followup_issue not in (window.get("issue_ids") or ()):
                raise IntakeClosed("Issue not in active drain batch")
    elif intake_closed(meta):
        raise IntakeClosed("Draining existing issues")
    if check_holds and any(meta.get(k) for k in CONTROL_HOLDS):
        raise ValueError("Held CONTROL")
    return meta


_check_control = check_intake_control


@contextmanager
def reserve_intake(api, project, scope, *, require_control=True, owner=None, followup_issue=None,
                   control_id=None, before_create=None):
    """Publish intent before the final gate read. An uncertain create must be reconciled."""
    if followup_issue is not None and not (isinstance(owner, str) and owner.startswith("followup:")):
        raise ValueError("Invalid follow-up reservation")
    if control_id:
        iid = control_id
    else:
        controls = [row for row in project_issues({"project": project}, api)
                    if (row.get("metadata") or {}).get("mtw_dispatcher_id")
                    and row["metadata"].get("mtw_native_scope") == scope]
        if not controls and not require_control and before_create is None:
            yield
            return
        if len(controls) != 1:
            raise ValueError("No unique CONTROL")
        iid = controls[0]["id"]
    _check_control(api, iid, project, scope, followup_issue=followup_issue, check_holds=before_create is not None)
    holder = owner or scope
    key = RESERVATION_PREFIX + uuid.uuid4().hex
    api("issue", "metadata", "set", iid, "--key", key, "--type", "string", "--value", holder)
    uncertain = False
    try:
        if before_create is not None:
            # A slow reservation can outlive the source Run. Release a known
            # unused reservation on failure, then recheck CONTROL before yielding.
            before_create()
        current = _check_control(api, iid, project, scope, followup_issue=followup_issue,
                                 check_holds=before_create is not None)
        if current.get(key) != holder:
            raise RuntimeError("Missing intake reservation")
        uncertain = True
        yield key.removeprefix(RESERVATION_PREFIX)
        uncertain = False
    finally:
        if not uncertain:
            api("issue", "metadata", "delete", iid, "--key", key)


def current(meta):
    window = parse_work_window(meta.get(WORK_WINDOW_KEY))
    return window if window and window.get("mode") == "drain" else None


def automatic(window):
    """Explicit --drain always keeps its original snapshot, even after a timed window."""
    return bool(window and window.get("state") == "armed" and window.get("mode") == "drain"
                and window.get("origin") != "manual"
                and (window.get("origin") == "schedule"
                     or window.get("window_mode") in ("schedule", "run_for", "pause_at")))


def rsi_open(window):
    """Closing only stops exploration and new tickets; RSI may still finish the snapshot's existing issues.

    Unlike automatic(), this admits every armed drain, including an explicit manual one.
    """
    return bool(window and window.get("state") == "armed" and window.get("mode") == "drain")


def intake_pending(meta):
    return any(meta.get(k) for k in ("mtw_native_qa_session", "mtw_native_ci_intake")) or any(
        k.startswith(("mtw_finding.", RESERVATION_PREFIX)) for k in meta)


def inventory(project, api):
    fields = "id,identifier,project_id,title,status,status_category,assignee_id,assignee_type,labels,metadata,blocked_count,created_at,updated_at"
    return {r["id"]: r for r in project_issues({"project": project}, api, fields=fields)}


def closed(row):
    return row["status"] in ("done", "cancelled", "canceled") or row.get("status_category") in ("done", "closed", "cancelled", "canceled")


def before_cutoff(row, cutoff):
    created = datetime.fromisoformat((row.get("created_at") or "").replace("Z", "+00:00"))
    if created.tzinfo is None:
        raise ValueError("Missing issue creation timezone")
    return created < cutoff


def snapshot(rows, scope, control, *, cutoff=None):
    ids = []
    for iid, row in rows.items():
        labels = issue_labels(row)
        owner = issue_meta(row).get("mtw_native_scope")
        if iid == control or CONTROL_LABEL in labels or closed(row):
            continue
        if ((owner == scope and labels & PR_TYPE_LABELS)
                or (not owner and (labels & EXPLORE_LABELS))):
            if cutoff is None or before_cutoff(row, cutoff):
                ids.append(iid)
    return sorted(ids)


def arm(rows, scope, control, now, timezone_name, prior, *, origin=None, cutoff_override=None):
    """Both automatic and explicit drains respect an already elapsed deadline."""
    active_prior = prior if prior and prior.get("state") == "armed" else None
    cutoff = cutoff_override if cutoff_override is not None else (
        expired_cutoff(active_prior, now) if active_prior else None
    )
    record = dict(version=1, state="armed", mode="drain", timezone=timezone_name,
                  armed_at=format_utc(now), issue_ids=snapshot(rows, scope, control, cutoff=cutoff))
    resolved_origin = origin or (active_prior.get("origin") if active_prior else None) or (
        "schedule" if active_prior and active_prior.get("mode") == "schedule" else None
    )
    if resolved_origin:
        record["origin"] = resolved_origin
    if active_prior and active_prior.get("schedule_date"):
        record["schedule_date"] = active_prior["schedule_date"]
    window_mode = None
    if active_prior:
        if active_prior.get("window_mode") in ("schedule", "run_for", "pause_at"):
            window_mode = active_prior["window_mode"]
        elif active_prior.get("mode") in ("schedule", "run_for", "pause_at"):
            window_mode = active_prior["mode"]
    if window_mode:
        record["window_mode"] = window_mode
    started_at = None
    if active_prior:
        started_at = active_prior.get("started_at") or active_prior.get("armed_at")
        if not started_at and active_prior.get("duration_seconds") and active_prior.get("pause_at"):
            try:
                end_dt = datetime.fromisoformat(active_prior["pause_at"].replace("Z", "+00:00"))
                started_at = format_utc(end_dt - timedelta(seconds=int(active_prior["duration_seconds"])))
            except (ValueError, TypeError):
                started_at = None
    if started_at:
        record["started_at"] = started_at
    if cutoff and active_prior and active_prior.get("pause_at"):
        record["intake_until"] = active_prior["pause_at"]
    elif cutoff_override is not None:
        record["intake_until"] = format_utc(cutoff_override)
    return record


def deferred_retry(row, control, now):
    """Only a consumed QA wait can yield to the next scheduled window."""
    meta = issue_meta(row)
    if (not meta.get("mtw_qa_retry") or row.get("assignee_id") or row.get("status") != "todo"
            or meta.get("mtw_native_handoff") or meta.get("mtw_native_wait") == "deploy"):
        return None
    labels = issue_labels(row)
    retry = parse_json_str(meta["mtw_qa_retry"])
    if (not labels & EXPLORE_LABELS or INTAKE_STAGE in labels
            or not qa_paths.valid_retry(retry)
            or not retry["ticket"] == meta.get("mtw_consumed") == meta.get("mtw_ticket")):
        return None
    schedule = parse_work_schedule(control.get(WORK_SCHEDULE_KEY))
    if not schedule or not schedule["enabled"]:
        return None
    period = work_schedule_state(schedule, now)
    if period["in_window"]:
        return None
    if retry["reason"] == "wait_benefit":
        return "qa_wait_benefit"
    next_open = period["next_open_at"]
    if (next_open and retry["retry_at"] >= next_open.timestamp()
            and automatic(current(control))):
        return "qa_retry_next_window"
    return None


def reason(row, excluded, now, *, control):
    labels = issue_labels(row)
    if "mtw_rsi_pending" in (row.get("metadata") or {}):
        return "rsi_pending"
    if "mtw:need-human" in labels or row.get("assignee_type") == "member":
        return "need_human"
    if row["status"] == "blocked" or row.get("blocked_count"):
        return "blocked"
    if labels.intersection(excluded):
        return "excluded"
    if row["status"] == "backlog":
        if ISSUE_BUG_SOURCE_LABEL not in labels or (labels & set(POLICY["stage_roles"])):
            return "backlog"
    return deferred_retry(row, control, now)


def progress(window, rows, meta, excluded, now, *, stalled=None, paused_lanes=(), pending_notices=(),
             system_blocked=None, rsi_waiting=None):
    remaining, deferred, missing = [], {}, []
    for iid in window["issue_ids"]:
        row = rows.get(iid)
        if not row:
            missing.append(iid)
            continue
        key = row.get("identifier") or iid
        fields = row.get("metadata") or {}
        if iid in pending_notices:
            remaining.append(key)
        elif system_blocked and iid in system_blocked and not closed(row):
            deferred[key] = system_blocked[iid]
        elif fields.get("mtw_native_handoff"):
            remaining.append(key)
        elif not closed(row):
            if (rsi_open(window) and meta.get("mtw_native_scope")
                    and qa_paths.repair_pending(row, meta["mtw_native_scope"], int(now.timestamp()))):
                # An RSI Run uses its own rule, so the issue's active Run list can be empty.
                remaining.append(key)
                continue
            why = reason(row, excluded, now, control=meta)
            if why == "rsi_pending" and rsi_open(window):
                # Keep the scheduler alive, but never make the same ticket assignable.
                from rsi_queue import pending as rsi_pending
                if ((rsi_waiting is None and rsi_pending(row, prepared=True))
                        or (rsi_waiting is not None and iid in rsi_waiting)):
                    remaining.append(key)
                    continue
            lane = "qa_handoff" if (
                any(l["name"] in EXPLORE_LABELS for l in row.get("labels") or [])
                and "qa_handoff" in paused_lanes
            ) else "dev"
            if (not why and lane in paused_lanes and not row.get("assignee_id")
                    and fields.get("mtw_ticket") == fields.get("mtw_consumed")):
                why = "lane_paused"
            if not why and stalled and iid in stalled and not row.get("assignee_id"):
                stamp, cause = stalled[iid]
                if stamp == row.get("updated_at"):
                    why = cause
            if why:
                deferred[key] = why
            else:
                remaining.append(key)
    pending = MERGE_SLOT_KEY in meta or intake_pending(meta)
    return dict(total=len(window["issue_ids"]), remaining=remaining, deferred=deferred,
                missing=missing, pending=pending, ready=not (remaining or pending or missing))

def marked_body(body, marker, scope, title):
    body = body.rstrip().replace("\r\n", "\n")
    digest = hashlib.sha256(f"{scope}\n{title}\n{body}\n{marker}".encode()).hexdigest()
    return f"{body}\n\n{marker}\nMTW_INTAKE {scope} {digest}"
