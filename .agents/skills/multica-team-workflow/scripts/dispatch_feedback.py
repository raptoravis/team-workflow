"""Advisory performance guardrails over observed, matched ticket outcomes.

No admission, permission, retry budget or merge policy is derived from these data.
Only the existing scoped RSI pass can refresh this short-lived view.
"""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median

from worker_routing import REASONS
from run_metrics import controller_history

WINDOW = 3 * 86400
HOLD = 86400
REFRESH = 1800
FRESH = 7200
MIN_SAMPLE = 8
CAP = 64
RELEASE = Path(__file__).resolve().parents[1].name
SUCCESS = {"advanced", "done"}
FAILURE = {"retry", "rework", "repair"}
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError)


def _key(*values):
    return sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def route_key(role, stage, complexity, tied):
    pool = sorted((w["id"], (w.get("runtime") or {}).get("id"), w["limit"]) for w in tied)
    return _key(RELEASE, "route", role, stage, complexity, pool)


def retry_key(role, stage, agent, runtime, category):
    return _key(RELEASE, "retry", role, stage, agent, runtime, category)


def _outcomes(events):
    """Pair on both issue and ticket. Unfinished, duplicate and conflicting records give no credit."""
    assigned, decisions, results = {}, {}, {}
    for row in events:
        key = row["issue"], row.get("ticket")
        if not key[1]:
            continue
        kind = row["kind"]
        if kind == "assigned":
            assigned[key] = row if key not in assigned or assigned[key] == row else None
            continue
        if kind == "retry" and row.get("pace_key"):
            decisions[key] = row if key not in decisions or decisions[key] == row else None
        if kind in SUCCESS | FAILURE:
            results[key] = row if key not in results or results[key] == row else None

    cohorts = defaultdict(dict)
    for key, start in assigned.items():
        finish = results.get(key)
        if (not start or not finish or start["at"] > finish["at"]
                or start["stage"] != finish["stage"] or start["stage"] == "unknown"):
            continue
        issue = key[0]
        def sample(kind, group, arm, since):
            cohort = cohorts[kind, group, arm]
            stamp = finish["at"]
            if issue not in cohort or stamp > cohort[issue][0]:
                cohort[issue] = (stamp, finish["kind"] in FAILURE, stamp - since)
        if start.get("route_key"):
            sample("route", start["route_key"], start.get("selection", "rotation"), start["at"])
        if start.get("retry_key") and start.get("previous"):
            old = decisions.get((issue, start["previous"]))
            if (old and old["pace_key"] == start["retry_key"] and old["stage"] == start["stage"]
                    and old["at"] <= start["at"]):
                sample("retry", old["pace_key"], old["pace"], old["at"])
    return cohorts


def _summary(samples):
    rows = sorted(samples.values(), reverse=True)[:48]
    durations = [seconds for _, failed, seconds in rows if not failed]
    failed = sum(row[1] for row in rows)
    return dict(n=len(rows), failed=failed, last=rows[0][0] if rows else 0,
                rate=failed / len(rows) if rows else None,
                seconds=median(durations) if len(durations) >= 4 else None)


def assess(events, now):
    """Form bounded exceptions to normal routing. Old evidence never renews its own expiry."""
    groups = _outcomes(row for row in events if now-WINDOW < row["at"] <= now)
    stats = {key: _summary(rows) for key, rows in groups.items()}
    rules = []
    for (kind, group, arm), trial in stats.items():
        if kind == "route":
            base = stats.get((kind, group, "rotation"))
            if (arm not in REASONS or not base or min(base["n"], trial["n"]) < MIN_SAMPLE
                    or min(trial["last"], base["last"]) + HOLD <= now):
                continue
            failures = trial["failed"] >= 3 and trial["rate"] >= base["rate"] + .20
            slower = (base["seconds"] is not None and trial["seconds"] is not None
                      and trial["seconds"] >= max(base["seconds"] * 1.5, base["seconds"] + 60)
                      and trial["rate"] >= base["rate"])
            if failures or slower:
                rules.append(dict(group=group, action="rotate", arm=arm, reason="failures" if failures else "duration",
                                  until=trial["last"] + HOLD, baseline=base["n"], observed=trial["n"]))
        elif arm == "standard" and trial["n"] >= MIN_SAMPLE and trial["last"] + HOLD > now:
            slower = stats.get((kind, group, "extended"))
            if (slower and slower["n"] >= 4 and slower["last"] + HOLD > now
                    and slower["rate"] >= trial["rate"] - .10):
                rules.append(dict(group=group, action="restore_retry", arm="standard", reason="no_improvement",
                                  until=slower["last"] + HOLD, baseline=trial["n"], observed=slower["n"]))
            elif trial["rate"] >= .5:
                rules.append(dict(group=group, action="extend_retry", arm="extended", reason="repeat_failure",
                                  until=trial["last"] + HOLD, baseline=trial["n"], observed=trial["failed"]))
    rules.sort(key=lambda row: (-row["until"], row["group"], row["arm"]))
    return dict(rules=rules[:CAP], sampled=sum(s["n"] for s in stats.values()), truncated=len(rules) > CAP)


def _live(snapshot, scope, control, now):
    if (not isinstance(snapshot, dict) or snapshot.get("binding") != _key(scope, control, RELEASE)
            or type(snapshot.get("at")) is not int or not 0 <= now - snapshot["at"] < FRESH
            or not isinstance(snapshot.get("rules"), list) or len(snapshot["rules"]) > CAP
            or snapshot.get("truncated") or snapshot.get("incomplete")):
        return {}
    rules, seen = [], set()
    for rule in snapshot["rules"]:
        if (not isinstance(rule, dict) or not isinstance(rule.get("group"), str)
                or not re.fullmatch("[a-f0-9]{24}", rule["group"]) or type(rule.get("until")) is not int
                or rule["until"] > snapshot["at"] + HOLD or type(rule.get("baseline")) is not int
                or not MIN_SAMPLE <= rule["baseline"] <= 48 or type(rule.get("observed")) is not int
                or not 4 <= rule["observed"] <= 48 or rule.get("action") not in ("rotate", "extend_retry", "restore_retry")
                or (rule["action"] == "rotate" and (rule["observed"] < MIN_SAMPLE or rule.get("arm") not in REASONS
                                                   or rule.get("reason") not in ("duration", "failures")))
                or (rule["action"] == "extend_retry" and (rule.get("arm") != "extended"
                    or rule.get("reason") != "repeat_failure" or not rule["baseline"] <= 2 * rule["observed"] <= 2 * rule["baseline"]))
                or (rule["action"] == "restore_retry" and (rule.get("arm") != "standard"
                                                          or rule.get("reason") != "no_improvement"))):
            return {}
        key = (rule["group"], rule["arm"] if rule["action"] == "rotate" else "pacing")
        if key in seen:
            return {}
        seen.add(key)
        if rule["until"] > now:
            rules.append(rule)
    return dict(snapshot, rules=rules)


def refresh(home, scope, control, now, previous):
    """Do not rescan the hourly inventory for each worker or dispatch decision."""
    from dispatch_metrics import feedback_events
    stamp = int(now.timestamp())
    binding = _key(scope, control, RELEASE)
    try:
        old = _live(previous, scope, control, stamp)
        if old and stamp - old["at"] < REFRESH:
            return old
        result = assess(feedback_events(home, scope, control, stamp-WINDOW, stamp), stamp)
        return dict(result, at=stamp, binding=binding)
    except ERRORS:
        return dict(at=stamp, binding=binding, incomplete=True, rules=[])


def read(home, scope, control, now, *, snapshot=None):
    try:
        log = controller_history(home, scope) if snapshot is None else snapshot
        if log["scope"] != scope:
            return {}
        return _live(log.get("feedback"), scope, control, now)
    except ERRORS:
        return {}


def rotate(snapshot, group, reason):
    return bool(reason and any(r["group"] == group and r["action"] == "rotate" and r["arm"] == reason
                               for r in snapshot.get("rules", [])))


def delay(snapshot, group, normal):
    if normal not in (60, 180):
        return normal
    matches = [r["action"] for r in snapshot.get("rules", []) if r["group"] == group]
    return {60: 180, 180: 360}[normal] if matches == ["extend_retry"] else normal


def report(snapshot):
    if not snapshot:
        return None
    samples = snapshot.get("sampled")
    return dict(actions=dict(Counter(row["action"] for row in snapshot["rules"])),
                observations=samples if type(samples) is int and samples >= 0 else 0, as_of=snapshot["at"])
