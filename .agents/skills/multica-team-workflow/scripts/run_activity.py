"""Bounded progress observations for an exact managed Run. Advisory only."""

from collections import Counter
from hashlib import sha256
import json
import subprocess

from multica_api import is_real_cli, parallel_reads
from native_contract import RUN_TERMINAL, issue_labels, issue_meta, parse_json_str, parse_ticket, ticket_actions
from rsi_queue import HUMAN, PENDING
from run_metrics import controller_history, timestamp

START_AFTER = 600
QUIET_AFTER = 600
MAX_GAP = 1800
MAX_PROBES = 6
MAX_RECORDS = 64
ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError, subprocess.SubprocessError)


def _identity(scope, iid, claim, run):
    values = [scope, iid, claim.get("ticket"), claim.get("agent"), run.get("runtime_id"),
              run.get("id"), run.get("started_at")]
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:24]


def due(item, workers, now):
    meta = issue_meta(item)
    claim = parse_json_str(meta.get("mtw_native_claim"))
    if not isinstance(claim, dict) or claim.get("state") != "assigned" or not claim.get("run_id"):
        return False
    ticket = claim.get("ticket")
    parsed = parse_ticket(ticket) if isinstance(ticket, str) and len(ticket) <= 256 else None
    worker = workers.get(claim.get("agent")) if isinstance(claim.get("agent"), str) else None
    return bool(parsed and worker and worker.get("role") == claim.get("role") == parsed["role"]
                and parsed["agent"] == claim["agent"] == item.get("assignee_id")
                and item.get("assignee_type") == "agent" and not item.get("blocked_count") and not item.get("duplicate_of")
                and HUMAN not in issue_labels(item) and not ticket_actions(meta, ticket)
                and PENDING not in meta and "mtw_rsi_project_repair" not in meta
                and item.get("status") in ("in_progress", "in_review")
                and meta.get("mtw_ticket") == ticket != meta.get("mtw_consumed")
                and not meta.get("mtw_native_handoff") and not str(meta.get("mtw_result", "")).startswith(ticket + ":")
                and now - parsed["since"] >= START_AFTER)


def _bound(item, workers, runs, now):
    if not runs or not due(item, workers, now):
        return None
    active = [r for r in runs if r.get("status") not in RUN_TERMINAL]
    if len(active) != 1:
        return None
    run = active[0]
    claim = parse_json_str(issue_meta(item)["mtw_native_claim"])
    started = timestamp(run.get("started_at"))
    if (run.get("status") != "running" or not started or now - started < START_AFTER or run.get("completed_at")
            or run.get("workspace_id") != item.get("workspace_id") or run.get("issue_id") != item["id"]
            or run.get("id") != claim["run_id"] or run.get("agent_id") != claim["agent"]
            or not run.get("runtime_id") or run["runtime_id"] != workers[claim["agent"]].get("runtime_id")
            or not isinstance(run.get("attribution"), dict) or run["attribution"].get("source") != "delegation"):
        return None
    return claim, run


def _activity(api, iid, rid, previous):
    """Use only typed activity and sequence numbers. Drop all message content."""
    cursor = previous.get("cursor") if previous else None
    args = ("--since", str(cursor)) if type(cursor) is int and cursor > 0 else ()
    page = api("issue", "run-messages", rid, *args)
    if isinstance(page, dict):
        if page.get("has_more") or page.get("truncated") or page.get("next_cursor"):
            return None
        page = page.get("messages")
    if not isinstance(page, list):
        return None
    pending = previous.get("pending", 0) if args else 0
    progress = previous.get("progress", 0) if args else 0
    if not args:
        cursor = -1
    for row in page:
        if (not isinstance(row, dict) or row.get("task_id") != rid or row.get("issue_id") != iid
                or row.get("truncated")):
            return None
        seq = row.get("seq", row.get("sequence"))
        if type(seq) is not int or seq <= cursor:
            return None
        cursor = seq
        kind = row.get("type")
        if kind == "tool_use":
            pending += 1
        elif kind == "tool_result":
            pending = max(0, pending - 1)
        elif kind in ("heartbeat", "status", "turn_started"):
            continue
        elif kind not in ("assistant", "assistant_message", "message", "text", "reasoning", "thinking"):
            return None
        progress = seq
    return max(0, cursor), progress, pending


def _valid(row, now):
    return (isinstance(row, dict) and set(row) == {"key", "at", "since", "cursor", "progress", "pending", "samples", "state", "tokens"}
            and isinstance(row.get("key"), str) and len(row["key"]) == 24
            and (row.get("tokens") is None or (type(row["tokens"]) is int and row["tokens"] >= 0))
            and all(type(row.get(k)) is int and row[k] >= 0
                    for k in ("at", "since", "cursor", "progress", "pending", "samples"))
            and row["progress"] <= row["cursor"] and row["since"] <= row["at"]
            and 0 <= now - row["at"] <= MAX_GAP and row["samples"] >= 1
            and row.get("state") in ("observing", "moving", "quiet", "tool_pending"))


def _probe(api, key, iid, run, previous, now, tokens=None):
    try:
        previous = previous if _valid(previous, now) and previous["key"] == key else None
        observed = _activity(api, iid, run["id"], previous)
        if observed is None:
            return None
        cursor, progress, pending = observed
        moving = previous and (progress != previous["progress"] or
                               (tokens is not None and previous["tokens"] is not None and tokens != previous["tokens"]))
        since = previous["since"] if previous and not moving else now
        samples = min(1000, previous["samples"] + int(now > previous["at"])) if previous and not moving else 1
        if pending:
            state = "tool_pending"
        elif moving:
            state = "moving"
        elif samples >= 2 and now - since >= QUIET_AFTER:
            state = "quiet"
        else:
            state = "observing"
        return dict(key=key, cursor=cursor, progress=progress, pending=pending, tokens=tokens,
                    at=now, since=since, samples=samples, state=state)
    except ERRORS:
        return None


def observe(api, scope, workers, selected, observations, previous, now):
    """Limit transcript probes independently of the ordinary issue-read budget."""
    keys, bound = {}, {}
    for item in selected:
        iid = item["id"]
        result = _bound(item, workers, observations.get(iid, (None,))[0], now)
        if result:
            claim, run = result
            keys[iid] = _identity(scope, iid, claim, run)
            bound[iid] = run
    kept = {iid: row for iid, row in previous.items() if _valid(row, now) and iid not in observations}
    for iid, key in keys.items():
        old = previous.get(iid)
        if _valid(old, now) and old["key"] == key:
            kept[iid] = old
    due_ids = sorted(bound, key=lambda iid: kept.get(iid, {}).get("at", 0))[:MAX_PROBES]
    def read(iid):
        usage = observations[iid][1] or {}
        tokens = usage.get("tokens", {}).get("total_output_tokens")
        return _probe(api, keys[iid], iid, bound[iid], kept.get(iid), now, tokens)

    jobs = {iid: (lambda i=iid: read(i)) for iid in due_ids}
    checked = parallel_reads(jobs, max_workers=4) if is_real_cli(api) else {iid: read() for iid, read in jobs.items()}
    for iid, row in checked.items():
        if row:
            kept[iid] = row
        else:
            kept.pop(iid, None)
    for iid in bound:
        checked.setdefault(iid, None)  # Never infer a stall when this pass reached its observation cap.
    return dict(sorted(kept.items(), key=lambda pair: -pair[1]["at"])[:MAX_RECORDS]), checked


def summary(record):
    if not record:
        return {"state": "unknown"}
    return dict(state=record["state"], samples=record["samples"],
                unchanged_seconds=record["at"] - record["since"])


def load(home, scope, now, *, snapshot=None):
    try:
        data = controller_history(home, scope) if snapshot is None else snapshot
        if data.get("scope") != scope:
            return {}
        return {iid: row for iid, row in data.get("activity", {}).items() if _valid(row, now)}
    except ERRORS:
        return {}


def lookup(records, scope, iid, claim, run):
    row = records.get(iid)
    if row and isinstance(claim, dict) and row["key"] == _identity(scope, iid, claim, run):
        return summary(row)
    return {}


def fresh_activity(info):
    return (info.get("state") == "moving" or
            (info.get("state") == "tool_pending" and info.get("unchanged_seconds", 0) < 7200))


def still_quiet(home, scope, item, workers, api, now):
    """Recheck after potentially slow independent tests and before spending a diagnostic round."""
    iid = item["id"]
    previous = load(home, scope, now).get(iid)
    if not previous or previous["state"] != "quiet":
        return False
    try:
        runs = api("issue", "runs", iid)
        if not isinstance(runs, list):
            return False
        result = _bound(item, workers, runs, now)
        if not result:
            return False
        tokens = None
        if previous.get("tokens") is not None:
            usage = api("issue", "usage", iid)
            tokens = usage.get("total_output_tokens")
            if type(tokens) is not int or previous["tokens"] != tokens:
                return False
        claim, run = result
        current = _probe(api, _identity(scope, iid, claim, run), iid, run, previous, now, tokens)
        return bool(current and current["state"] == "quiet")
    except ERRORS:
        return False


def counts(home, scope, now, *, snapshot=None):
    return dict(Counter(row["state"] for row in load(home, scope, now, snapshot=snapshot).values()))
