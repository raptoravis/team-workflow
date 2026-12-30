"""Scoped model usage and time-weighted worker occupancy for Generalbot."""
from collections import Counter, defaultdict
from datetime import timedelta
from statistics import median
import json
import subprocess

from dispatch_metrics import progress
from general_capacity import capacity
from general_quality import time_of
from model_trial import summarize
from multica_api import agent_task_pages, load, parallel_reads
from native_contract import BOT_PAUSE_PREFIX, RUN_TERMINAL, scope_digest
import run_metrics
import dispatch_feedback
import run_activity
import solution_library
from setup_workflow import matches_scope

ADMIN_ROLES = {"issue": ("issue",), "testcase": ("testcase", "test"), "scan": ("scan", "feature")}
ROLES = ("dev", "review", "verify", "qa", *ADMIN_ROLES)
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
ERRORS = (OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError, RuntimeError, subprocess.TimeoutExpired)


def history(api, state, aid, issue_ids, start):
    """Walk newest-first. The cursor and all records must belong to one agent."""
    seen, rows = set(), []
    for number, (batch, more) in enumerate(agent_task_pages(api, aid, with_more=True), 1):
        for row in batch:
            if (row["workspace_id"] != state["workspace"] or row["agent_id"] != aid
                    or not row["id"] or row["id"] in seen):
                raise ValueError("Invalid agent task page")
            seen.add(row["id"])
            if row.get("issue_id") in issue_ids:
                rows.append(row)
        if not more:
            return rows, False
        tail = batch[-1]
        if time_of(tail["created_at"]) < start - timedelta(hours=24):
            return rows, False
        # The busiest Verify pools can exceed 1,000 executions in a week.
        # Keep an explicit cap for a drifting or unbounded cursor.
        if number >= 16:
            return rows, True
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
        quota = run_metrics.failure_class(row) == "quota"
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


def progress_summary(stats):
    """Keep missing coverage visible. Never turn a missing sample into a zero rate."""
    data = stats["progress"]
    current = data.get("current") or {}
    lines = []
    if not current.get("passes"):
        lines.append("本机暂无可用的业务单调度记录，完成耗时与介入率未知")
    else:
        def pct(value):
            return f"{value:g}%" if value is not None else "暂无样本"

        cycle, retries = current["cycle_seconds"], current["retries"]
        lines.append(f"本机记录 {current['passes']} 轮调度，涉及 {current['issues']} 张业务单，"
                     f"其中转人工 {current['human']} 张（{pct(current['human_pct'])}），"
                     f"交自动诊断 {current['repair']} 张")
        if cycle["count"]:
            lines.append(f"从创建到确认完成共 {cycle['count']} 张，中位 {cycle['median'] / 60:.1f} 分钟，"
                         f"P90 为 {cycle['p90'] / 60:.1f} 分钟")
        else:
            lines.append("暂无可核实创建和完成时间的业务单")
        lines.append(f"技术重试后自主完成 {retries['succeeded']} 张，转人工 {retries['human']} 张，"
                     f"仍待观察 {retries['pending']} 张。已知结果中的自主完成率为 {pct(retries['success_pct'])}")
        if current["human_causes"]:
            names = dict(access="权限", decision="业务决策", workspace="工作树", environment="环境",
                         merge="合并", delivery="交付", evidence="证据不一致", retry_limit="重试耗尽",
                         ci="CI", policy="策略", other="其他")
            lines.append("首次转人工原因 " + "、".join(
                f"{names[code]} {count} 张" for code, count in Counter(current["human_causes"]).most_common(4)))
        preferred = current.get("worker_preferences") or {}
        if preferred:
            lines.append(f"同负载下调整派单 {sum(preferred.values())} 次，其中稳定性 {preferred.get('reliability', 0)} 次，"
                         f"耗时 {preferred.get('duration', 0)} 次，Token 用量 {preferred.get('tokens', 0)} 次，"
                         f"重试换节点 {preferred.get('retry_alternate', 0)} 次")
        waits = current["dispatch_wait_seconds"]
        ranked = [stage for stage, row in waits.items() if row["count"] >= 3]
        if ranked:
            stage = max(ranked, key=lambda s: waits[s]["median"])
            delay = waits[stage]
            lines.append(f"至少 3 个样本的阶段中，{stage} 派单前等待最长，中位 {delay['median'] / 60:.1f} 分钟"
                         f"（{delay['count']} 次，含退避和依赖等待）")
        if current["failed_passes"] or current["limited_passes"]:
            lines.append(f"调度失败 {current['failed_passes']} 轮，触及写入上限 {current['limited_passes']} 轮")
        previous = data["previous"]
        if previous["issues"]:
            lines.append(f"此前 7 天记录到 {previous['issues']} 张业务单，转人工比例 {pct(previous['human_pct'])}，"
                         f"技术重试自主完成率 {pct(previous['retries']['success_pct'])}")
            baseline = previous["cycle_seconds"]
            if baseline["count"]:
                lines.append(f"此前 7 天的确认完成耗时中位 {baseline['median'] / 60:.1f} 分钟"
                             f"（{baseline['count']} 张）")
    if data.get("skipped_days") or data.get("truncated_days") or data.get("unavailable"):
        lines.append("本机调度记录存在缺失或截断，仅统计可核实的记录")
    feedback = stats.get("feedback")
    if feedback and feedback["actions"]:
        counts = feedback["actions"]
        lines.append(f"策略保护已生效，恢复轮换 {counts.get('rotate', 0)} 组，延长故障退避 "
                     f"{counts.get('extend_retry', 0)} 组，恢复默认退避 {counts.get('restore_retry', 0)} 组")
    library = stats.get("solutions")
    if library:
        lines.append(f"已验证排查方案 {library['available']} 类，最近七天业务单带入建议 "
                     f"{current.get('verified_pattern_assignments', 0)} 次")
    activity = stats.get("activity") or {}
    if activity:
        lines.append(f"近期执行观测 {sum(activity.values())} 项，连续无新进展 {activity.get('quiet', 0)} 项，"
                     f"等待工具返回 {activity.get('tool_pending', 0)} 项")
    effects = (stats.get("repair_effects") or {}).get("current")
    if effects and effects["issues"]:
        lines.append(f"修复后有执行证据的工单 {effects['assessed']} 张，"
                     f"推进或完成 {effects['progress']} 张，复发 {effects['regressed']} 张，"
                     f"等待观察 {effects['pending']} 张，证据不足 {effects['unknown']} 张，"
                     f"取消 {effects['cancelled']} 张")
    usage = stats["resources"]
    if usage["runs"]:
        parts = []
        for key, name in (("input_tokens", "输入"), ("output_tokens", "输出")):
            sample = usage["tokens"][key]
            value = f"{sample['total']:,}" if sample["total"] is not None else "未知"
            parts.append(f"{name} {value}（已计量 {sample['measured']}/{usage['runs']} 次）")
        lines.append("执行节点 Token 用量 " + "，".join(parts) + ("，节点样本不完整" if usage["partial"] else ""))
    return lines


def repair_effects(home, scope, now):
    """Read local aggregates only. Do not include journal text, names or issue IDs in the report."""
    from project_rsi_learning import effectiveness
    path = home / "project-rsi-cases.json"
    try:
        if not path.exists():
            return None
        if path.resolve() != path.absolute() or path.stat().st_size > 64 * 1024 * 1024:
            return dict(unavailable=True)
        data = load(path)
        if data.get("scope") != scope or not isinstance(data.get("cases"), dict):
            return dict(unavailable=True)
        return effectiveness(data, now)
    except ERRORS:
        return dict(unavailable=True)


def metrics(home, state, data, api, start, end, now):
    if end <= start:
        raise ValueError("统计周期必须大于零")
    scope = scope_digest(state)
    issue_ids = {r["id"] for r in data["issues"] if r["id"] != state["control_issue"]
                 and r.get("project_id", state["project"]) == state["project"]
                 and r.get("workspace_id", state["workspace"]) == state["workspace"]
                 and isinstance(r.get("metadata"), dict) and r["metadata"].get("mtw_native_scope") == scope}
    agents = {a["id"]: a for a in data["agents"]}
    online = {r["id"] for r in data["runtimes"] if r["status"] == "online"}
    control = data["control"].get("metadata") or {}
    embedded = state.get("embedded", {})
    dispatcher = embedded.get("dispatcher_agent") or next(
        (n["agent_id"] for n in state.get("agents", []) if n.get("role") == "Dispatchbot"), None)
    pools = dict(embedded.get("pools", {}))
    if "issue" not in pools and embedded.get("issuebot_agent"):
        pools["issue"] = [embedded["issuebot_agent"]]
    admins = {n.get("agent_id"): n.get("role") for n in state.get("agents", [])}

    def read(role, entry):
        aid = entry["id"]
        node = dict(name=entry["name"], id=aid, role=role)
        try:
            agent = agents[aid]
            maximum = entry.get("max_concurrent_tasks", 1)
            roles = ADMIN_ROLES.get(role, (role,))
            registered = (admins.get(aid) in {r.capitalize() + "bot" for r in roles}
                          if role in ADMIN_ROLES else aid in state.get(role, []))
            if (not registered or agent["name"] != entry["name"] or not any(matches_scope(state, agent, r) for r in roles)
                    or agent["runtime_id"] != entry["runtime_id"] or type(maximum) is not int or maximum < 1
                    or agent["max_concurrent_tasks"] != maximum):
                raise ValueError("Worker drift")
            installed = time_of(agent["created_at"]) if agent.get("created_at") else start
            if installed >= end:
                return dict(node, unavailable=True, reason="outside_window"), {}, []
            rows, truncated = history(api, state, aid, issue_ids, max(start, installed))
            rows = [row for row in rows if row.get("runtime_id", entry["runtime_id"]) == entry["runtime_id"]]
            stats, groups = summarize_runs(rows, max(start, installed), end, maximum)
            stats["observed_from"] = max(start, installed).isoformat()
            slots, expiry = capacity(control, scope, dispatcher, aid, maximum, now.timestamp())
            cd = control.get("mtw_cooldown." + aid) or {}
            if isinstance(cd, str):
                cd = json.loads(cd)
            cooling = cd.get("until", 0) > now.timestamp() and cd.get("runtime_id") in (None, "", agent["runtime_id"])
            node.update(stats, slots=slots, maximum=maximum, capacity_until=expiry,
                        online=agent["runtime_id"] in online, paused=BOT_PAUSE_PREFIX + aid in control,
                        cooling=cooling, configured_model=agent.get("model"),
                        history_truncated=truncated, partial=truncated or bool(stats["missing_times"]))
            return node, groups, run_metrics.role_samples(rows, max(start, installed), end)
        except ERRORS:
            return dict(node, unavailable=True), {}, []

    runs = parallel_reads({entry["id"]: lambda r=role, e=entry: read(r, e)
                           for role in ROLES for entry in pools.get(role, [])})
    groups = defaultdict(list)
    role_runs = defaultdict(list)
    nodes = []
    for node, models, samples_for_role in runs.values():
        nodes.append(node)
        role_runs[node["role"]].extend(samples_for_role)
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
    tokens = {}
    for field in TOKENS:
        measured = sum(m["tokens"][field]["measured"] for m in models)
        total = sum(m["tokens"][field]["total"] or 0 for m in models)
        tokens[field] = dict(total=total if measured else None, measured=measured)
    resources = dict(runs=sum(m["runs"] for m in models), tokens=tokens,
                     partial=any(n.get("partial") or n.get("unavailable") for n in nodes))
    snapshot = run_metrics.controller_history(home, scope)
    tuning = dispatch_feedback.read(home, scope, state["control_issue"], now.timestamp(), snapshot=snapshot)
    return dict(start=start.isoformat(), end=end.isoformat(), workers=nodes,
                progress=progress(home, scope, state["control_issue"], end), resources=resources,
                bottlenecks=run_metrics.bottlenecks(role_runs, partial=resources["partial"]),
                repair_effects=repair_effects(home, scope, end),
                activity=run_activity.counts(home, scope, now.timestamp(), snapshot=snapshot),
                solutions=solution_library.coverage(home, scope, state["control_issue"], now.timestamp(), snapshot=snapshot),
                feedback=dispatch_feedback.report(tuning),
                models=models, comparisons=compare_models(models),
                trial_cumulative=trial, suggestions=recommendations(nodes))

