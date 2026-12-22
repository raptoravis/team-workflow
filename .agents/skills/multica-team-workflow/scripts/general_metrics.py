"""Scoped model usage and time-weighted worker occupancy for Generalbot."""
from collections import Counter, defaultdict
from datetime import timedelta
from statistics import median
import json
import subprocess

from general_capacity import capacity
from general_quality import time_of
from model_trial import summarize
from multica_api import load, parallel_reads
from native_contract import BOT_PAUSE_PREFIX, RUN_TERMINAL, scope_digest
from native_health import quota_failure
from setup_workflow import matches_scope

ROLES = ("dev", "review", "verify", "qa")
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
ERRORS = (OSError, TypeError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired)


def history(api, state, aid, issue_ids, start):
    """Walk newest-first. The cursor and all records must belong to one agent."""
    seen, rows, before = set(), [], []
    for _ in range(5):
        batch = api("agent", "tasks", aid, "--limit", "200", *before)
        if not isinstance(batch, list):
            raise ValueError("Incomplete agent task history")
        for row in batch:
            if (row["workspace_id"] != state["workspace"] or row["agent_id"] != aid
                    or not row["id"] or row["id"] in seen):
                raise ValueError("Invalid agent task page")
            seen.add(row["id"])
            if row.get("issue_id") in issue_ids:
                rows.append(row)
        if len(batch) < 200:
            return rows, False
        tail = batch[-1]
        if time_of(tail["created_at"]) < start - timedelta(hours=24):
            return rows, False
        before = ["--before", tail["created_at"] + "|" + tail["id"]]
    return rows, True


def occupied(intervals, slots):
    """Count slot-seconds, wall-clock busy seconds and observed peak concurrency."""
    changes = Counter()
    for left, right in intervals:
        if left < right:
            changes[left] += 1
            changes[right] -= 1
    previous = None
    busy = used = count = peak = 0
    for instant in sorted(changes):
        if previous is not None and count:
            delta = (instant - previous).total_seconds()
            used += delta * min(slots, count)
            busy += delta
        count += changes[instant]
        peak = max(peak, count)
        previous = instant
    return used, busy, peak


def metering(row):
    usage = row.get("usage")
    if not isinstance(usage, list) or not usage or not all(isinstance(item, dict) for item in usage):
        return "unknown", {}
    models = {str(item.get("model") or "unknown") for item in usage}
    name = next(iter(models)) if len(models) == 1 else "mixed"
    if not (1 <= len(name) <= 100 and all(ch.isalnum() or ch in "-_/.:+" for ch in name)):
        name = "unknown"
    return name, {field: sum(item[field] for item in usage) for field in TOKENS
                  if all(type(item.get(field)) is int and item[field] >= 0 for item in usage)}


def summarize_runs(rows, start, end, slots):
    groups = defaultdict(list)
    intervals, waiting = [], []
    count = Counter()
    for row in rows:
        created = time_of(row["created_at"])
        began = time_of(row["started_at"]) if row.get("started_at") else None
        finished = time_of(row["completed_at"]) if row.get("completed_at") else None
        terminal = row["status"] in RUN_TERMINAL
        if began and (finished or not terminal):
            intervals.append((max(began, start), min(finished or end, end)))
        if began and start <= began < end and created <= began:
            waiting.append((began - created).total_seconds())
        if not terminal:
            count["running" if began else "queued"] += 1
            continue
        if began is None and row["status"] in ("cancelled", "canceled", "skipped"):
            continue
        if (finished and finished < start) or created >= end:
            continue
        if not finished or not began or began > finished:
            count["missing_times"] += 1
        if not finished or not start <= finished < end:
            continue
        model, usage = metering(row)
        quota = row["status"] in ("failed", "timed_out") and quota_failure(row.get("error"))
        failed = row["status"] in ("failed", "timed_out")
        count["quota"] += quota
        count["failed"] += failed
        count["finished"] += 1
        elapsed = (finished - began).total_seconds() if began and began <= finished else None
        groups[model].append((row["status"], elapsed, quota, usage))
    used, busy, peak = occupied(intervals, slots)
    duration = (end - start).total_seconds()
    return dict(finished=count["finished"], failed=count["failed"], quota=count["quota"],
                running_now=count["running"], queued_now=count["queued"], missing_times=count["missing_times"],
                peak=peak, median_wait_seconds=median(waiting) if waiting else None,
                busy_pct=round(100 * busy / duration, 2),
                utilization_pct=round(100 * used / (duration * slots), 2)), groups


def by_model(role, model, runs):
    seconds = [row[1] for row in runs if row[1] is not None]
    totals = {}
    for key in TOKENS:
        values = [row[3][key] for row in runs if key in row[3]]
        totals[key] = dict(total=sum(values) if values else None, measured=len(values))
    return dict(role=role, model=model, runs=len(runs),
                completed=sum(row[0] == "completed" for row in runs),
                failures=sum(row[0] in ("failed", "timed_out") for row in runs),
                quota_interruptions=sum(row[2] for row in runs),
                median_seconds=median(seconds) if seconds else None, tokens=totals)


def compare_models(models):
    """Surface differences for investigation, without attributing task mix to the model."""
    result = []
    for role in ROLES:
        comparable = [m for m in models if m["role"] == role and m["runs"] >= 5
                      and m["model"] not in ("unknown", "mixed")]
        if len(comparable) < 2:
            continue
        def failure_rate(row):
            return row["failures"] / row["runs"]
        fastest = min((m for m in comparable if m["median_seconds"] is not None),
                      key=lambda m: m["median_seconds"], default=None)
        slowest = max((m for m in comparable if m["median_seconds"] is not None),
                      key=lambda m: m["median_seconds"], default=None)
        best, worst = min(comparable, key=failure_rate), max(comparable, key=failure_rate)
        if failure_rate(worst) - failure_rate(best) >= .1:
            result.append(dict(role=role, metric="failures",
                               advice=f"{worst['model']} 的失败比例比 {best['model']} 高至少 10 个百分点，先核对额度和任务难度"))
        elif fastest and fastest["median_seconds"] and slowest["median_seconds"] >= 1.5 * fastest["median_seconds"]:
            result.append(dict(role=role, metric="duration",
                               advice=f"{slowest['model']} 的耗时中位数至少为 {fastest['model']} 的 1.5 倍，建议做同类任务对照"))
    return result


def recommendations(nodes):
    result = []
    for node in nodes:
        reasons = []
        if node.get("reason") == "outside_window":
            continue
        if node.get("unavailable"):
            reasons.append("运行记录或节点身份未核实，先检查调用权限与绑定")
        elif node["paused"] or node["cooling"]:
            reasons.append("已暂停或冷却，保留限制，检查同角色备用节点")
        elif not node["online"]:
            reasons.append("Runtime 离线，先恢复运行环境")
        elif node["quota"]:
            reasons.append("有额度中断，先检查同角色备用容量与配额窗口")
        elif node["failed"] >= 2 and node["failed"] * 4 >= node["finished"]:
            reasons.append("失败集中，建议检查日志并临时降低新派并发")
        elif node["slots"] < node["maximum"] and node["capacity_until"] == "invalid":
            reasons.append("临时并发配置无效，核对后恢复登记上限")
        elif node["queued_now"] or (node["median_wait_seconds"] or 0) >= 120 or node["utilization_pct"] >= 80:
            spare = [n["name"] for n in nodes if n["role"] == node["role"] and n is not node
                     and not n.get("unavailable") and n["online"] and not n["paused"] and not n["cooling"]
                     and n["running_now"] + n["queued_now"] < n["slots"]]
            if node["slots"] < node["maximum"]:
                reasons.append("有排队或高占用，核对临时限额后可恢复登记上限")
            elif spare:
                reasons.append("核对共享工作树、机器与授权后考虑分流到 " + "、".join(spare))
            else:
                reasons.append("排队或占用较高，检查上下游瓶颈及同角色备用容量")
        if reasons:
            result.append(dict(node=node["name"], role=node["role"], advice=reasons[0]))
    return result


def metrics(home, state, data, api, start, end, now):
    if end <= start:
        raise ValueError("统计周期必须大于零")
    issue_ids = {r["id"] for r in data["issues"] if r["id"] != state["control_issue"]}
    agents = {a["id"]: a for a in data["agents"]}
    online = {r["id"] for r in data["runtimes"] if r["status"] == "online"}
    control = data["control"].get("metadata") or {}
    dispatcher = state.get("embedded", {}).get("dispatcher_agent") or next(
        (n["agent_id"] for n in state.get("agents", []) if n.get("role") == "Dispatchbot"),
        state["agents"][0]["agent_id"],
    )
    scope = scope_digest(state)
    pools = state.get("embedded", {}).get("pools", {})

    def read(role, entry):
        aid = entry["id"]
        node = dict(name=entry["name"], id=aid, role=role)
        try:
            agent = agents[aid]
            maximum = entry.get("max_concurrent_tasks", 1)
            if (aid not in state[role] or agent["name"] != entry["name"] or not matches_scope(state, agent, role)
                    or agent["runtime_id"] != entry["runtime_id"] or type(maximum) is not int or maximum < 1
                    or agent["max_concurrent_tasks"] != maximum):
                raise ValueError("Worker drift")
            rows, truncated = history(api, state, aid, issue_ids, start)
            installed = time_of(agent["created_at"]) if agent.get("created_at") else start
            if installed >= end:
                return dict(node, unavailable=True, reason="outside_window"), {}
            stats, groups = summarize_runs(rows, max(start, installed), end, maximum)
            stats["observed_from"] = max(start, installed).isoformat()
            slots, expiry = capacity(control, scope, dispatcher, aid, maximum, now.timestamp())
            cd = control.get("mtw_cooldown." + aid) or {}
            if isinstance(cd, str):
                cd = json.loads(cd)
            return dict(node, **stats, slots=slots, maximum=maximum, capacity_until=expiry,
                        online=agent["runtime_id"] in online, paused=BOT_PAUSE_PREFIX + aid in control,
                        cooling=cd.get("until", 0) > now.timestamp(), configured_model=agent.get("model"),
                        partial=truncated or bool(stats["missing_times"])), groups
        except ERRORS:
            return dict(node, unavailable=True), {}

    runs = parallel_reads({entry["id"]: lambda r=role, e=entry: read(r, e)
                           for role in ROLES for entry in pools.get(role, [])})
    groups = defaultdict(list)
    nodes = []
    for node, models in runs.values():
        nodes.append(node)
        for model, samples in models.items():
            groups[node["role"], model].extend(samples)
    trial = None
    policy = state.get("embedded", {}).get("model_trial")
    root = home / "trial-results"
    if policy and root.is_dir() and root.resolve() == root.absolute():
        try:
            trial = summarize(policy, [load(p) for p in root.glob("*.json") if p.resolve() == p.absolute()])
        except ERRORS:
            trial = {"unavailable": True}
    models = [by_model(role, model, samples) for (role, model), samples in sorted(groups.items())]
    return dict(start=start.isoformat(), end=end.isoformat(), workers=nodes,
                models=models, comparisons=compare_models(models),
                trial_cumulative=trial, suggestions=recommendations(nodes))

