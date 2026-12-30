"""Local, bounded observations for the dispatcher's read-only efficiency report.

One writer under the existing Dev pass lock. Never consult this data to decide
what can be dispatched, approved or closed.
"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import math
from pathlib import Path
import re
from statistics import median

from multica_api import load
from native_contract import CONTROL_LABEL, EXPLORE_LABELS, PR_MERGE_STAGE, issue_labels, issue_meta, parse_json_str
from resources import save
from worker_routing import REASONS
import solution_library

FORMAT = "mtw-dispatch-progress-v1"
DAY = 86400
HOUR = 3600
SLOTS = 15 * 24  # Bound each atomic write to the current UTC hour.
MAX_PASSES = 120
MAX_EVENTS = 1024
STAGES = {"dev", "review", "scan", "testcase", "issue", "verify", "stage1", "deliver", "ci", "stage2", "pr", "unknown"}
EVENTS = {"assigned", "advanced", "retry", "rework", "repair", "human", "done", "wait"}
CAUSES = {"access", "decision", "workspace", "environment", "merge", "delivery", "evidence",
          "retry_limit", "ci", "policy", "other"}
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RuntimeError)


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()[:24]


def _stage(claim):
    marker = claim.get("stage")
    if marker:
        return {"mtw:verify:stage-1": "stage1", "mtw:verify:stage-2": "stage2",
                "mtw:verify:ci": "ci", "mtw:verify:deliver": "deliver",
                PR_MERGE_STAGE: "pr"}.get(marker, claim.get("role"))
    return claim.get("role")


def _cause(reason, meta, ticket):
    action = meta.get("mtw_human_action")
    if ticket and isinstance(action, str) and action.startswith(ticket + ":"):
        code = action[len(ticket) + 1:]
        if code in CAUSES:
            return code
        if code in ("pr", "git_identity"):
            return "delivery"
    if "exhausted" in reason or "budget" in reason:
        return "retry_limit"
    if reason.startswith(("ci_", "pr_request_ci_")):
        return "ci"
    if "merge" in reason:
        return "merge"
    if "denied" in reason or "policy" in reason:
        return "policy"
    if any(word in reason for word in ("invalid", "missing", "mismatch", "incomplete")):
        return "evidence"
    return "other"


def event(item, kind, now, *, claim=None, reason=None):
    """Project only whitelisted fields. No titles, comments, Run output or raw IDs."""
    labels, meta = issue_labels(item), issue_meta(item)
    if CONTROL_LABEL in labels or labels & EXPLORE_LABELS or kind not in EVENTS:
        return None
    claim = claim or parse_json_str(meta.get("mtw_native_claim")) or {}
    if not isinstance(claim, dict):
        claim = {}
    ticket = claim.get("ticket") if kind == "assigned" else meta.get("mtw_ticket")
    stage = _stage(claim) if ticket and claim.get("ticket") == ticket else "unknown"
    row = dict(issue=_digest(item["id"]), kind=kind, at=int(now.timestamp()),
               stage=stage if stage in STAGES else "unknown")
    if ticket:
        row["ticket"] = _digest(ticket)
    if kind == "assigned":
        if solution_library.hint(claim.get("retry_pattern")):
            row["pattern"] = True
        previous = claim.get("previous_ticket", meta.get("mtw_ticket"))
        if previous and previous != ticket:
            row["previous"] = _digest(previous)
    if kind == "human":
        row["cause"] = _cause(reason or "", meta, ticket)
    if kind == "done" or (kind == "assigned" and not row.get("previous") and not claim.get("prior_run_ids")):
        try:
            created = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
            if created.tzinfo is not None and created <= now:
                row["age"] = int((now - created).total_seconds())
        except ERRORS:
            pass
    return row


def handoff_kind(plan):
    if plan["next_status"] == "done":
        return "done"
    if plan.get("retry_run"):
        return "retry"
    if any(label.startswith("mtw:attempt:") for label in plan.get("add_labels", ())):
        return "rework"
    return "advanced" if plan.get("next_key") else "wait"


def _slot(home, identity, hour):
    path = Path(home).absolute() / f"dispatch-progress-{identity}-{hour % SLOTS}.json"
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected progress file")
    return path


def _valid_batch(batch, hour):
    if (not isinstance(batch, dict) or set(batch) != {"at", "ms", "limited", "writes", "failed", "events"}
            or any(type(batch[k]) is not int or batch[k] < 0 for k in ("at", "ms", "writes"))
            or batch["at"] // HOUR != hour or type(batch["limited"]) is not bool
            or type(batch["failed"]) is not bool or not isinstance(batch["events"], list)):
        return False
    for row in batch["events"]:
        if (not isinstance(row, dict) or not {"issue", "kind", "stage", "at"} <= row.keys()
                or row.keys() - {"issue", "ticket", "previous", "stage", "kind", "cause", "at", "age", "selection",
                                 "pattern", "route_key", "retry_key", "pace_key", "pace"}
                or ("pattern" in row and (row["kind"] != "assigned" or row["pattern"] is not True))
                or (("route_key" in row or "retry_key" in row) and row["kind"] != "assigned")
                or ("pace_key" in row) != ("pace" in row)
                or ("pace" in row and (row["kind"] != "retry" or row["pace"] not in ("standard", "extended")))
                or ("selection" in row and (row["kind"] != "assigned" or row["selection"] not in REASONS))
                or row["kind"] not in EVENTS or row["stage"] not in STAGES
                or ("cause" in row and row["cause"] not in CAUSES)
                or any(type(row[k]) is not int or row[k] < 0 for k in ("at", "age") if k in row)
                or any(not isinstance(row[k], str) or not re.fullmatch("[a-f0-9]{24}", row[k])
                       for k in ("issue", "ticket", "previous", "route_key", "retry_key", "pace_key") if k in row)):
            return False
    return True


def _bucket(path, identity, hour):
    if not path.exists():
        return dict(format=FORMAT, identity=identity, hour=hour, passes=[], truncated=False)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Unexpected progress file size")
    data = load(path)
    if (not isinstance(data, dict) or set(data) != {"format", "identity", "hour", "passes", "truncated"}
            or data.get("format") != FORMAT or data.get("identity") != identity
            or type(data.get("hour")) is not int or data["hour"] % SLOTS != hour % SLOTS
            or not isinstance(data.get("passes"), list) or type(data.get("truncated")) is not bool
            or not all(_valid_batch(b, data["hour"]) for b in data["passes"])):
        raise ValueError("Unexpected progress file")
    return data


def record(home, scope, control, now, duration, report, events, *, failed=False):
    """Persist one batch, replacing only our own expired slot under the Dev pass lock."""
    identity = _digest(scope + "/" + control)
    stamp = int(now.timestamp())
    hour = stamp // HOUR
    path = _slot(home, identity, hour)
    data = _bucket(path, identity, hour)
    if data["hour"] > hour:
        raise ValueError("Clock moved behind recorded progress")
    if data["hour"] < hour:
        data.update(hour=hour, passes=[], truncated=False)
    data["passes"].append(dict(at=stamp, ms=max(0, round(duration * 1000)),
                               limited=report.get("exit_reason") == "write_budget_reached",
                               writes=report["writes"], failed=failed, events=events))
    batches = data["passes"]
    count = 0
    for idx, entry in enumerate(reversed(batches)):
        count += len(entry["events"])
        if count > MAX_EVENTS or idx >= MAX_PASSES:
            data["truncated"] = True
            del batches[:len(batches) - idx]
            break
    save(path, data)


def _distribution(values):
    values = sorted(values)
    return dict(count=len(values), median=median(values) if values else None,
                p90=values[math.ceil(len(values) * .9) - 1] if values else None)


def _rate(success, total):
    return round(100 * success / total, 2) if total else None


def _summarize(batches, start, end):
    """Count unique business issues. A pending retry is not a success or a failure."""
    samples = [b for b in batches if start <= b["at"] < end]
    issues, interventions, repairs = set(), {}, set()
    done, retries, stage_waits = {}, {}, defaultdict(list)
    releases, seen = {}, set()
    selection = Counter()
    patterns = 0
    for batch in samples:
        for row in batch["events"]:
            iid, kind, stage = row["issue"], row["kind"], row["stage"]
            token = row.get("ticket")
            key = (iid, token, kind)
            if token and key in seen:
                continue
            seen.add(key)
            issues.add(iid)
            if kind == "assigned":
                patterns += int(row.get("pattern", False))
                if row.get("selection") in REASONS:
                    selection[row["selection"]] += 1
                if row.get("previous"):
                    release = releases.get((iid, row["previous"]))
                    wait = row["at"] - release if release is not None else None
                else:
                    wait = row.get("age")
                if type(wait) is int and wait >= 0:
                    stage_waits[stage].append(wait)
            elif kind == "done":
                done[iid] = row.get("age")
                if retries.get(iid) == "pending":
                    retries[iid] = "success"
            elif kind == "human":
                cause = row.get("cause")
                interventions.setdefault(iid, cause if cause in CAUSES else "other")
                if retries.get(iid) == "pending":
                    retries[iid] = "human"
            elif kind == "repair":
                repairs.add(iid)
            elif kind == "retry":
                retries.setdefault(iid, "pending")
            if token and kind not in ("assigned", "done"):
                releases[iid, token] = row["at"]
    settled = Counter(retries.values())
    return dict(
        passes=len(samples), days=len({b["at"] // DAY for b in samples}),
        first_sample=samples[0]["at"] if samples else None, last_sample=samples[-1]["at"] if samples else None,
        dispatch_ms=_distribution(b["ms"] for b in samples),
        limited_passes=sum(b["limited"] for b in samples), failed_passes=sum(b["failed"] for b in samples),
        writes=sum(b["writes"] for b in samples),
        issues=len(issues), completed=len(done), human=len(interventions), repair=len(repairs),
        worker_preferences=dict(selection), verified_pattern_assignments=patterns,
        human_pct=_rate(len(interventions), len(issues)), human_causes=dict(Counter(interventions.values())),
        cycle_seconds=_distribution(v for v in done.values() if type(v) is int and v >= 0),
        retries=dict(issues=len(retries), succeeded=settled["success"], human=settled["human"],
                     pending=settled["pending"], success_pct=_rate(settled["success"], len(retries) - settled["pending"])),
        dispatch_wait_seconds={k: _distribution(v) for k, v in sorted(stage_waits.items())},
    )


def feedback_events(home, scope, control, since, until):
    """Read complete hours only. A partial sample may be reported, never used for tuning."""
    identity = _digest(scope + "/" + control)
    present = {p.name for p in Path(home).glob(f"dispatch-progress-{identity}-*.json")}
    for hour in range(since // HOUR, until // HOUR + 1):
        if f"dispatch-progress-{identity}-{hour % SLOTS}.json" not in present:
            continue
        data = _bucket(_slot(home, identity, hour), identity, hour)
        if data["hour"] != hour:
            continue
        if data["truncated"]:
            raise ValueError("Incomplete feedback window")
        for batch in data["passes"]:
            if not batch["failed"] and since < batch["at"] <= until:
                yield from batch["events"]


def progress(home, scope, control, end):
    identity = _digest(scope + "/" + control)
    since, until = math.ceil((end - timedelta(days=14)).timestamp()), math.ceil(end.timestamp())
    batches = []
    skipped, truncated = set(), set()
    try:
        # Avoid resolving hundreds of missing paths on a new or idle node.
        present = {p.name for p in Path(home).glob(f"dispatch-progress-{identity}-*.json")}
    except ERRORS:
        return dict(unavailable=True)
    for hour in range(since // HOUR, (until - 1) // HOUR + 1):
        if f"dispatch-progress-{identity}-{hour % SLOTS}.json" not in present:
            continue
        try:
            data = _bucket(_slot(home, identity, hour), identity, hour)
            if data["hour"] != hour:
                continue
            batches.extend(data["passes"])
            if data["truncated"]:
                truncated.add(hour // 24)
        except ERRORS:
            skipped.add(hour // 24)
    batches.sort(key=lambda b: b["at"])
    midpoint = since + 7 * DAY
    try:
        return dict(current=_summarize(batches, midpoint, until), previous=_summarize(batches, since, midpoint),
                    skipped_days=len(skipped), truncated_days=len(truncated))
    except ERRORS:
        return dict(unavailable=True)
