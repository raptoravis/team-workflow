"""Advisory workflow diagnostics and local intervention history."""
from datetime import timedelta
from collections import Counter
import json
import subprocess
from pathlib import Path

from general_quality import closed, labels, time_of
from multica_api import load, parallel_reads
from native_contract import (BOT_PAUSE_PREFIX, CONTROL_HOLDS, CONTROL_LABEL, EXPLORE_LABELS, INTAKE_STAGE,
                             POLICY, issue_meta, parse_json_str, parse_ticket, scope_digest)
import qa_paths
import dispatch_capacity
import run_activity
from queue_drain import intake_closed
from resources import save

ACTIVE = {"queued", "dispatched", "running", "waiting_local_directory"}
ALERTS = {
    "run_stalled": "核实执行节点、最近日志及当前票据，不重复启动",
    "no_active_run": "核对是否等待交接、人工处理或调度窗口",
    "parallel_runs": "核对并发 Run 是否重复处理同一工单",
    "rework": "复核退回原因、验收标准和候选版本",
    "paused": "核对管理员暂停与工作窗口",
    "no_capacity": "核对配置的执行池、Runtime 和额度",
    "heartbeat_stale": "核对最近调度 Run 与 CONTROL 心跳",
    "repeated_failures": "检查连续失败的运行日志和额度",
    "no_dispatch": "核对标签、来源、前置依赖与节点授权",
}


def history_file(home):
    folder = Path(home).absolute() / "general-records"
    if folder.resolve() != folder or folder.is_symlink():
        raise ValueError("Generalbot history directory redirected")
    return folder / "general-history.json"


def read_history(home, state):
    path = history_file(home)
    if not path.exists():
        path = Path(home) / "general-history.json"
    if not path.exists():
        return {}
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("Generalbot 历史文件路径异常")
    data = load(path)
    if data["scope"] != scope_digest(state) or data["control"] != state["control_issue"]:
        raise ValueError("Generalbot 历史范围不符")
    return data


def store_history(home, state, history):
    path = history_file(home)
    path.parent.mkdir(exist_ok=True)
    save(path, dict(history, scope=scope_digest(state), control=state["control_issue"]))


def scheduled_wait(row, scope, now, control=None):
    """Recognize only an unassigned, consumed and still bounded automatic wait."""
    meta = issue_meta(row)
    ticket = meta.get("mtw_ticket")
    if (row.get("assignee_id") or row.get("blocked_count") or row["status"] not in ("todo", "in_review")
            or meta.get("mtw_native_scope") != scope or not parse_ticket(ticket)
            or ticket != meta.get("mtw_consumed") or meta.get("mtw_native_handoff")
            or "mtw:need-human" in labels(row)):
        return None
    stamp = int(now.timestamp())
    retry = parse_json_str(meta.get("mtw_qa_retry"))
    if (row["status"] == "todo" and labels(row) & EXPLORE_LABELS and INTAKE_STAGE not in labels(row)
            and qa_paths.valid_retry(retry) and retry["ticket"] == ticket
            and meta.get("mtw_result") == ticket + ":" + retry["reason"]
            and stamp < retry["retry_at"] <= stamp + 86400):
        return retry["reason"]
    claim = parse_json_str(meta.get("mtw_native_claim"))
    until = str(meta.get("mtw_native_retry_until") or "")
    if (isinstance(claim, dict) and claim.get("ticket") == ticket and claim.get("run_id")
            and meta.get("mtw_native_retry_run") == claim["run_id"]
            and until.isascii() and until.isdigit() and len(until) <= 12
            and stamp < int(until) <= stamp + POLICY["retry_cooldown_seconds"]):
        return "infrastructure_retry"
    if control and until == "0" and isinstance(claim, dict):
        parsed = parse_ticket(ticket)
        worker = parsed["agent"]
        record = parse_json_str(control.get("mtw_cooldown." + worker))
        if (isinstance(record, dict) and record.get("issue") == row["id"] and claim.get("agent") == worker
                and claim.get("ticket") == ticket and claim.get("role") == parsed["role"]
                and claim.get("run_id") and record.get("run_id") == meta.get("mtw_native_retry_run") == claim["run_id"]
                and record.get("reason") == "infrastructure_retry" and type(record.get("until")) is int
                and stamp < record["until"] <= stamp + POLICY["retry_cooldown_seconds"]
                and BOT_PAUSE_PREFIX + worker not in control):
            return "infrastructure_retry"
    return None


def retry_waits_only(data, health, scope, now, capacity=()):
    """Require a complete, current explanation for every eligible item on this pass."""
    waits = health.get("retry_cooldowns", {})
    if (health.get("blocked") or not isinstance(waits, dict) or not (waits or capacity)
            or health.get("eligible") != len(set(waits).union(capacity))
            or (waits and health.get("mode") != "dev")):
        return False
    control = issue_meta(data["control"])
    rows = {r["id"]: r for r in data["issues"] if r["id"] in waits}
    return bool(waits.keys() == rows.keys() and all(
        type(until) is int and now.timestamp() < until <= now.timestamp() + POLICY["retry_cooldown_seconds"]
        and scheduled_wait(rows[iid], scope, now, control) == "infrastructure_retry"
        for iid, until in waits.items()))


def collect_runs(state, data, history, api, now, issue=None, *, check_rules=True):
    jobs = {}
    tracked = history.get("interventions", {})
    scope = scope_digest(state)
    candidates = []
    for row in data["issues"]:
        if closed(row) or CONTROL_LABEL in labels(row):
            continue
        changed = time_of(row.get("last_activity_at") or row["updated_at"])
        pending = row["id"] in tracked or "mtw:need-human" in labels(row)
        if not pending and row["identifier"] != issue and scheduled_wait(row, scope, now):
            continue  # Preserve the 20 detailed reads for work that can make progress.
        aged_todo = row["status"] == "todo" and now - changed >= timedelta(hours=2)
        if (row["identifier"] == issue or pending or row["status"] in ("in_progress", "in_review") or aged_todo
                or row["id"] in data.get("pending_intakes", ())):
            candidates.append((row["identifier"] != issue, not pending, changed, row["id"]))
    # Rotate through large queues so a long-lived wait does not starve later issues.
    ordered = sorted(candidates)
    if len(ordered) > 20 and not issue:
        start = (int(now.timestamp()) // 3600 * 20) % len(ordered)
        ordered = ordered[start:] + ordered[:start]
    for _, _, _, iid in ordered[:20]:
        jobs[iid] = lambda key=iid: api("issue", "runs", key)
    if check_rules:
        for rule in data["rules"]["autopilots"]:
            if (rule.get("project_id") == state["project"] and rule.get("last_run_status") == "failed"
                    and rule["id"] in {
                        v for k, v in state.items()
                        if k.endswith("autopilot_id") and not k.startswith("retired_")
                    }):
                jobs[rule["id"]] = lambda rid=rule["id"]: api("autopilot", "runs", rid, "--limit", "3")["runs"]

    def safe(read):
        try:
            return read()
        except (OSError, RuntimeError, KeyError, ValueError, TimeoutError, subprocess.TimeoutExpired):
            return None

    return parallel_reads({k: lambda fn=v: safe(fn) for k, v in jobs.items()}), max(0, len(candidates) - 20)


def progressing_after_rework(row, recent, now, scope):
    """An old attempt label survives acceptance. Distinguish it from a fresh rejection."""
    m = issue_meta(row)
    claim = parse_json_str(m.get("mtw_native_claim"))
    ticket = m.get("mtw_ticket")
    parsed = parse_ticket(ticket)
    if (not parsed or not isinstance(claim, dict) or claim.get("ticket") != ticket
            or claim.get("agent") != parsed["agent"] or claim.get("role") != parsed["role"]
            or claim.get("state") != "assigned" or m.get("mtw_native_scope") != scope
            or not claim.get("run_id") or "mtw:need-human" in labels(row) or row.get("blocked_count")
            or row.get("status") not in ("in_progress", "in_review") or not recent):
        return False
    run = max(recent, key=lambda r: time_of(r["created_at"]))
    if (run.get("id") != claim["run_id"] or run.get("agent_id") != claim["agent"]
            or not timedelta(0) <= now - time_of(run["created_at"]) < timedelta(hours=2)):
        return False
    current = str(m.get("mtw_result") or "")
    if current.startswith(ticket + ":") and current.split(":", 1)[1] not in {
            "review", "approved", "tested", "published", "awaiting_ci", "awaiting_merge", "merged", "passed"}:
        return False
    if run["status"] in ACTIVE:
        return (row.get("assignee_id") == claim["agent"] and m.get("mtw_consumed") != ticket
                and sum(r["status"] in ACTIVE for r in recent) == 1)
    return run["status"] == "completed" and current.startswith(ticket + ":")


def diagnose(state, data, history, now, *, check_rules=True):
    control = data["control"].get("metadata") or {}
    runs = data.get("runs", {})
    alerts, tracked, events = [], dict(history.get("interventions", {})), []
    workers = {aid for role in ("dev", "review", "qa", "verify") for aid in state[role]}
    embedded = state.get("embedded", {})
    workers.update(w["id"] for entries in embedded.get("pools", {}).values() for w in entries if w.get("id"))
    if (embedded.get("issuebot_agent") or {}).get("id"):
        workers.add(embedded["issuebot_agent"]["id"])
    scope = scope_digest(state)
    automatic = Counter()
    at_capacity = set()

    def warn(key, code):
        alerts.append(dict(target=key, code=code, action=ALERTS[code]))

    for lane, minutes in (("dev", 15), ("qa", 90), ("qa_handoff", 15)):
        rid = state.get("autopilot_id" if lane == "dev" else lane + "_autopilot_id")
        rule = next((r for r in data["rules"]["autopilots"] if r["id"] == rid), {})
        if rule.get("status") != "active":
            continue
        prefix = "mtw_native_" + ("" if lane == "dev" else lane + "_")
        if check_rules:
            heartbeat = control.get(prefix + "heartbeat")
            if ((heartbeat and now - time_of(heartbeat) > timedelta(minutes=minutes))
                    or (not heartbeat and rule.get("last_run_status") == "completed")):
                warn(lane, "heartbeat_stale")
            if lane == "dev":
                ci_stamp = control.get("mtw_native_ci_heartbeat")
                if ci_stamp and now - time_of(ci_stamp) > timedelta(minutes=60):
                    # Embedded CI deliberately stops accepting new work during drain.
                    # An invalid window cannot establish that exemption.
                    try:
                        draining = intake_closed(control, now)
                    except (ValueError, TypeError, KeyError):
                        draining = False
                    if not draining:
                        warn("ci", "heartbeat_stale")
            if len(runs.get(rid) or []) >= 3 and all(r["status"] == "failed" for r in runs[rid][:3]):
                warn(lane, "repeated_failures")
        health = control.get(prefix + "health") or {}
        if isinstance(health, str):
            try:
                health = json.loads(health)
            except ValueError:
                health = {}
        if isinstance(health, dict) and health.get("eligible") and not health.get("dispatched") and health.get("waiting"):
            busy = (dispatch_capacity.confirmed(state, control, health, data["issues"], runs, now,
                                                agents=data["agents"], runtimes=data["runtimes"])
                    if health.get("mode") == lane else set())
            at_capacity.update(busy)
            if not retry_waits_only(data, health, scope, now, busy):
                warn(lane, "no_dispatch")

    pending = set()
    for row in data["issues"]:
        iid, ident = row["id"], row["identifier"]
        if CONTROL_LABEL in labels(row):
            continue
        names = labels(row)
        previous = tracked.get(iid)
        needs = "mtw:need-human" in names and not closed(row)
        if closed(row) and not previous:
            continue
        recent = [r for r in runs.get(iid) or [] if r.get("issue_id") == iid
                  and r.get("workspace_id") == state["workspace"] and r.get("agent_id") in workers]
        active = [r for r in recent if r["status"] in ACTIVE]
        if needs or previous:
            since = previous["since"] if previous else now.isoformat()
            fresh = [r for r in recent if time_of(r["created_at"]) > time_of(since)]
            if closed(row):
                stage = "done" if (row.get("status_category") or row["status"]) == "done" else "closed"
            elif needs:
                stage = "waiting_human"
            elif iid not in runs or runs[iid] is None:
                stage = previous["stage"] if previous["stage"] != "waiting_human" else "awaiting_run"
            elif any(r["status"] in ACTIVE for r in fresh):
                stage = "resumed"
            elif fresh:
                last = max(fresh, key=lambda r: time_of(r["created_at"]))
                stage = "run_completed" if last["status"] == "completed" else "run_failed"
            else:
                stage = "awaiting_run"
            if stage == "waiting_human" and previous and previous["stage"] != stage:
                since = now.isoformat()
            record = dict(id=ident, stage=stage, since=since)
            if previous != record:
                events.append(record)
            if closed(row):
                tracked.pop(iid, None)
            else:
                tracked[iid] = record
        if closed(row):
            continue
        wait = scheduled_wait(row, scope, now, control)
        if not wait and iid in data.get("deferred_intake", {}):
            wait = "issuebot_next_window"
        if not wait and iid in at_capacity:
            wait = "worker_capacity"
        if not wait:
            import rsi_queue
            if rsi_queue.pending(row):
                wait = "rsi_pending"
        if wait and not active:
            automatic[wait] += 1
            continue
        age = now - time_of(row.get("last_activity_at") or row["updated_at"])
        if not needs and row["status"] in ("in_progress", "in_review", "todo"):
            pending.add(ident)
            if len(active) > 1:
                warn(ident, "parallel_runs")
            if age >= timedelta(hours=2) and iid in runs and runs[iid] is not None:
                if not active:
                    warn(ident, "no_active_run")
                elif any(now - time_of(r["created_at"]) >= timedelta(hours=2)
                         and not run_activity.fresh_activity(run_activity.lookup(
                             data.get("run_activity", {}), scope, iid,
                             parse_json_str(issue_meta(row).get("mtw_native_claim")), r)) for r in active):
                    warn(ident, "run_stalled")
        # Keep attempt counts intact. A review or handoff on the current
        # ticket is progress, not evidence that the previous rejection recurred.
        if (any(t.startswith("mtw:attempt:") and t[12:].isdecimal() and t[12:] not in ("0", "1") for t in names)
                and not progressing_after_rework(row, recent, now, scope)):
            warn(ident, "rework")
    if pending:
        if (state.get("operator_hold") or any(control.get(k) for k in CONTROL_HOLDS)
                or control.get("mtw_native_activation") in ("paused", "quota_blocked")):
            warn("dispatch", "paused")
        online = {r["id"] for r in data["runtimes"] if r.get("status") == "online"}
        now_ts = now.timestamp()
        available = set()
        for a in data["agents"]:
            aid = a.get("id")
            if not aid or a.get("runtime_id") not in online or BOT_PAUSE_PREFIX + aid in control:
                continue
            raw_cd = control.get("mtw_cooldown." + aid)
            if isinstance(raw_cd, str):
                try:
                    raw_cd = json.loads(raw_cd)
                except ValueError:
                    raw_cd = None
            until = raw_cd.get("until") if isinstance(raw_cd, dict) else None
            cd_rt = raw_cd.get("runtime_id") if isinstance(raw_cd, dict) else None
            if (isinstance(until, (int, float)) and until > now_ts
                    and not (cd_rt and a.get("runtime_id") and cd_rt != a.get("runtime_id"))):
                continue
            available.add(aid)
        for role in ("dev", "review", "verify", "qa"):
            if state[role] and not available.intersection(state[role]):
                warn(role, "no_capacity")
    return dict(alerts=sorted(alerts, key=lambda a: (a["target"], a["code"])), interventions=tracked, transitions=events,
                automatic_waits=dict(automatic),
                unchecked=data.get("unchecked", 0) + sum(value is None for value in runs.values()))

