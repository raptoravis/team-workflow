"""Bounded operational measurements. These aggregates never authorize a workflow action."""

from collections import Counter, defaultdict
from datetime import datetime
import json
import math
from pathlib import Path
from statistics import median
from typing import NamedTuple

from native_health import quota_failure

FAILURE_CLASSES = {
    "codex_semantic_inactivity": "inactivity",
    "idle_watchdog": "inactivity",
    "agent_error.provider_network": "network",
    "environment_prepare_failed": "environment",
    "agent_error.model_not_found_or_unavailable": "model",
    "agent_error.provider_quota_limit": "quota",
    "agent_error.provider_rate_limit": "quota",
    "runtime_recovery": "runtime",
    "timeout": "timeout",
}
FINISHED = frozenset({"completed", "failed", "timed_out"})


def controller_history(home, scope):
    """Read only advisory fields from one atomic, scoped snapshot. Never use this for authorization."""
    if not home:
        return {}
    try:
        path = Path(home).absolute() / "project-rsi-history.json"
        if not path.is_file() or path.resolve() != path or path.stat().st_size > 4 * 1024 * 1024:
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("scope") != scope:
            return {}
        return {key: data[key] for key in ("scope", "seen", "activity", "feedback", "solutions") if key in data}
    except (OSError, ValueError, RuntimeError, TypeError, OverflowError):
        return {}


class Sample(NamedTuple):
    issue: str
    created: float
    finished: float
    wait: float | None
    execution: float | None
    failure: str | None
    tokens: int | None


def direct_tokens(row):
    """Count only fully reported input and output. Cache tokens are metered separately."""
    usage = row.get("usage")
    if not isinstance(usage, list) or not usage:
        return None
    total = 0
    for entry in usage:
        if not isinstance(entry, dict):
            return None
        for key in ("input_tokens", "output_tokens"):
            value = entry.get(key)
            if type(value) is not int or not 0 <= value < 2**63:
                return None
            total += value
    return total


def failure_class(row):
    if row.get("status") not in ("failed", "timed_out"):
        return None
    reason = row.get("failure_reason")
    if isinstance(reason, str) and reason in FAILURE_CLASSES:
        return FAILURE_CLASSES[reason]
    if any(quota_failure(row.get(k)) for k in ("failure_reason", "error")):
        return "quota"
    return "timeout" if row["status"] == "timed_out" else "other"


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo is not None else None
    except (OSError, OverflowError, ValueError):
        return None


def timing(row, start, end):
    """Terminal sample by finish time, with separate queue and execution durations."""
    if row.get("status") not in FINISHED:
        return None
    created, began, finished = (timestamp(row.get(k)) for k in ("created_at", "started_at", "completed_at"))
    if created is None or finished is None or not start <= finished < end or created > finished:
        return None
    if began is not None and not created <= began <= finished:
        return None
    return (created, finished, None if began is None else began - created,
            None if began is None else finished - began, failure_class(row))


def distribution(values):
    values = sorted(v for v in values if v is not None)
    return dict(samples=len(values), median=round(median(values), 2) if values else None,
                p90=round(values[math.ceil(len(values) * .9) - 1], 2) if values else None,
                total=round(sum(values), 2) if values else None)


def role_samples(rows, start, end):
    """Discard prompts, paths, usage details and raw errors before collecting role-level statistics."""
    left, right = start.timestamp(), end.timestamp()
    return [Sample(row["issue_id"], *sample, direct_tokens(row)) for row in rows
            if row.get("issue_id") and (sample := timing(row, left, right)) is not None]


def bottlenecks(groups, *, partial):
    """Use role pairs only as an observed gap, never as proof of a dispatch delay."""
    by_issue, gaps = defaultdict(list), defaultdict(list)
    roles = []
    for role, rows in sorted(groups.items()):
        if not rows:
            continue
        causes = Counter(row.failure for row in rows if row.failure)
        roles.append(dict(role=role, runs=len(rows), failed=sum(causes.values()), causes=dict(causes),
                          queue_seconds=distribution(row.wait for row in rows),
                          execution_seconds=distribution(row.execution for row in rows),
                          failed_seconds=distribution(row.execution for row in rows if row.failure),
                          failed_tokens=distribution(row.tokens for row in rows if row.failure),
                          completed_tokens=distribution(row.tokens for row in rows if not row.failure)))
        for row in rows:
            by_issue[row.issue].append((row.created, row.finished, role, bool(row.failure)))
    for intervals in by_issue.values():
        prior = None
        for created, end, role, failed in sorted(intervals):
            if prior is not None and created < prior[0]:
                # Overlapping work has no unambiguous predecessor.
                prior = max(prior[0], end), None
                continue
            if prior and prior[1]:
                gaps[prior[1], role].append(created - prior[0])
            prior = end, None if failed else role
    pairs = [dict(source=source, target=target, seconds=distribution(values))
             for (source, target), values in sorted(gaps.items())]
    pairs.sort(key=lambda item: -item["seconds"]["total"])
    roles.sort(key=lambda item: (-(item["failed_seconds"]["total"] or 0), -item["failed"], item["role"]))
    return dict(roles=roles, observed_gaps=pairs[:10], partial=partial)


def summary(result):
    roles = result.get("roles") or []
    if not roles:
        return []
    lines = []
    if result["partial"]:
        lines.append("部分节点记录不完整，以下按可用样本统计")
    loss = roles[0]
    seconds = loss["failed_seconds"]["total"]
    if seconds:
        reasons = Counter(loss["causes"]).most_common(3)
        lines.append(f"失败执行耗时最多 {loss['role']}，{loss['failed']} 次，共 {seconds/60:.1f} 分钟，"
                     + "、".join(f"{key} {n} 次" for key, n in reasons))
    expensive = max(roles, key=lambda r: r["failed_tokens"]["total"] or 0)
    measured = expensive["failed_tokens"]
    if measured["total"]:
        lines.append(f"失败执行中已计量的输入和输出 Token 最多 {expensive['role']}，"
                     f"共 {measured['total']:,}，覆盖 {measured['samples']}/{expensive['failed']} 次")
    for key, title in (("execution_seconds", "执行"), ("queue_seconds", "排队")):
        choice = max((r for r in roles if r[key]["samples"] >= 5), key=lambda r: r[key]["p90"], default=None)
        if choice:
            lines.append(f"{title} P90 最长 {choice['role']}，{choice[key]['p90']:.1f} 秒，{choice[key]['samples']} 个样本")
    gap = next((g for g in result["observed_gaps"] if g["seconds"]["samples"] >= 5), None)
    if gap:
        lines.append(f"相邻执行间隔累计最长 {gap['source']} → {gap['target']}，"
                     f"中位数 {gap['seconds']['median']:.1f} 秒，可能包含人工、依赖和 CI 等待")
    return lines
