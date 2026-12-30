"""Bounded, advisory recurrence summaries from controller-accepted RSI reports."""
from collections import Counter
from datetime import timedelta
import re

from project_rsi import obj, require
from run_metrics import timestamp
from worker_context import preview

WINDOW_DAYS = 30
SAMPLE_LIMIT = 200
PREVENTIONS = frozenset({"code", "check", "guidance", "none"})
REPAIRS = frozenset({"patch", "project_patch", "testcase_rework", "retry_guard"})
GOOD = frozenset({"done", "advanced"})
BAD = frozenset({"regressed", "reblocked", "failed"})


def effect(case):
    """No credit for diagnosis alone, an old unverified closure or work still in flight."""
    out = obj(case.get("outcome"))
    if (case.get("observation_pending") or not case.get("applied_at") or case.get("report_rejected")
            or case.get("superseded_by") or obj(case.get("report")).get("action") not in REPAIRS
            or out.get("version") != 2):
        return "unknown"
    if out.get("status") == "cancelled":
        return "cancelled"
    if out.get("regressed"):
        return "regressed"
    if out.get("status") in {"awaiting_dispatch", "running", "awaiting_handoff"}:
        return "pending"
    if out.get("evidence") != "managed_run" or out.get("attributed") is not True:
        return "unknown"
    if out.get("status") in {"reblocked", "failed"}:
        return out["status"]
    if type(out.get("succeeded")) is not int or out["succeeded"] <= 0:
        return "unknown"
    if out.get("status") == "closed" and out.get("issue_status") == "done":
        return "done"
    return "advanced" if out.get("status") == "advanced" else "unknown"


def effectiveness(data, now):
    """Two seven-day cohorts by last application per issue, with outcomes observed as of now."""
    end = now.timestamp()
    mid = (now - timedelta(days=7)).timestamp()
    start = (now - timedelta(days=14)).timestamp()
    cohorts = {"current": {}, "previous": {}}
    for key, case in data["cases"].items():
        if (not isinstance(case, dict) or not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key)
                or not isinstance(case.get("issue"), str) or not case["issue"] or case.get("report_rejected")
                or obj(case.get("report")).get("action") not in REPAIRS):
            continue
        at = timestamp(case.get("applied_at"))
        if at is None or not start <= at < end:
            continue
        cohort = cohorts["current" if at >= mid else "previous"]
        old = cohort.get(case["issue"])
        if not old or at > old[0]:
            cohort[case["issue"]] = (at, effect(case))
        elif at == old[0]:
            cohort[case["issue"]] = (at, "unknown")
    stats = {}
    for name, cohort in cohorts.items():
        counts = Counter(state for _, state in cohort.values())
        progress = sum(counts[k] for k in GOOD)
        assessed = progress + sum(counts[k] for k in BAD)
        stats[name] = dict(issues=len(cohort), assessed=assessed, progress=progress,
                           progress_pct=round(100 * progress / assessed, 2) if assessed else None,
                           **{k: counts[k] for k in sorted(GOOD | BAD | {"cancelled", "pending", "unknown"})})
    return stats


def regression_cases(data, now):
    """Only the most recent repair per issue can request another diagnostic check."""
    stop = now.timestamp()
    latest = {}
    for key, case in data.get("cases", {}).items():
        if (not isinstance(case, dict) or not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key)
                or not isinstance(case.get("issue"), str) or not case["issue"]):
            continue
        stamp = timestamp(case.get("applied_at"))
        if stamp is None or not 0 <= stop - stamp < 7 * 86400:
            continue
        issue = case["issue"]
        old = latest.get(issue)
        if old is None or stamp > old[0]:
            latest[issue] = (stamp, key)
        elif stamp == old[0]:
            latest[issue] = (stamp, None)
    return {iid: key for iid, (_, key) in latest.items() if key and effect(data["cases"][key]) in BAD}


def prior_failure(data, now, current):
    """A concrete regression may recur at a different stage after a repair."""
    key = regression_cases(data, now).get(current["issue"])
    if not key:
        return None
    prior = data["cases"][key]
    if key == obj(current.get("packet")).get("case"):
        return None
    result = dict(case=key, outcome=effect(prior), review_again=True, advisory_only=True)
    try:
        note = validate_learning(obj(prior.get("report")).get("learning"))
    except (ValueError, TypeError):
        return result
    if note["root_cause"] != "unconfirmed":
        result.update(root_cause=note["root_cause"], previous_proposal=preview(note["proposal"], 240),
                      validation=preview(note["validation"], 240))
    return result


def _context_key(case):
    packet = obj(case.get("packet"))
    facts = obj(packet.get("facts"))
    runs = packet.get("runs") or []
    failure = obj(runs[0]).get("failure_class") if isinstance(runs, list) and runs else None
    kinds = tuple(sorted(k for k in (packet.get("labels") or []) if isinstance(k, str) and k.startswith("mtw:type:")))
    reason = str(facts.get("mtw_qa_retry_reason") or "").partition(":")[2]
    return (_signature(case), kinds, failure, obj(facts.get("mtw_qa_retry")).get("reason"), reason)


def _reusable(case, current):
    if not current or current.get("issue") == case.get("issue") or _context_key(case) != _context_key(current):
        return False
    facts = obj(obj(current.get("packet")).get("facts"))
    if facts.get("mtw_human_action") or facts.get("mtw_qa_action"):
        return False
    return bool(effect(case) in GOOD and re.fullmatch("[a-f0-9]{24}", str(case.get("verified_release")))
                and case.get("resumed") is True
                and obj(case.get("report")).get("action") == "patch")


def validate_learning(value):
    fields = {"root_cause", "mechanism", "prevention", "proposal", "validation"}
    require(isinstance(value, dict) and set(value) == fields
            and isinstance(value.get("root_cause"), str)
            and re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", value["root_cause"])
            and len(value["root_cause"]) <= 80
            and isinstance(value.get("prevention"), str) and value["prevention"] in PREVENTIONS
            and all(isinstance(value.get(k), str) and 10 <= len(value[k]) <= 600
                    for k in ("mechanism", "proposal", "validation")), "根因归纳缺少机制、预防方案或验证方法")
    return {k: preview(v, 600) for k, v in value.items()}


def _signature(case):
    packet = obj(case.get("packet"))
    claim = obj(obj(packet.get("facts")).get("mtw_native_claim"))
    values = (packet.get("cause"), claim.get("role"), claim.get("stage"))
    return tuple(v if isinstance(v, str) else None for v in values)


def _groups(data, now, *, current=None):
    rows = []
    for key, case in data.get("cases", {}).items():
        if (not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key) or not isinstance(case, dict)
                or case.get("report_rejected")
                or not isinstance(case.get("at"), (int, float))
                or not now.timestamp() - WINDOW_DAYS * 86400 < case["at"] <= now.timestamp()
                or not case.get("issue") or not case.get("fingerprint")):
            continue
        # Only reports already accepted into the controller journal participate.
        # Neither submission files nor unaccepted worker output are read here.
        try:
            learning = validate_learning(case.get("report", {}).get("learning"))
        except (ValueError, TypeError, AttributeError):
            continue
        if learning["root_cause"] == "unconfirmed":
            continue
        if current:
            if (_signature(case) != _signature(current)
                    or (case["issue"], case["fingerprint"]) == (current["issue"], current["fingerprint"])):
                continue
        rows.append((key, case, learning))
    rows.sort(key=lambda r: (r[1]["at"], r[0]), reverse=True)
    limited = len(rows) > SAMPLE_LIMIT
    rows = rows[:SAMPLE_LIMIT]
    groups, seen = {}, set()
    for key, case, learning in rows:
        root = learning["root_cause"]
        incident = (case["issue"], case["fingerprint"], root)
        if incident in seen:
            continue  # Revisions and repeated analyses of one snapshot count once.
        seen.add(incident)
        group = groups.setdefault(root, dict(root_cause=root, mechanism=learning["mechanism"],
                                             prevention=learning["prevention"], proposal=learning["proposal"],
                                             validation=learning["validation"],
                                             occurrences=0, issues=set(), verified_repairs=0,
                                             advanced=0, signatures=set(), examples=[], effects=Counter(),
                                             reusable=None, failed_issues=set()))
        group["occurrences"] += 1
        group["issues"].add(case["issue"])
        group["signatures"].add(_signature(case))
        group["verified_repairs"] += bool(case.get("verified_release"))
        result = effect(case)
        group["effects"][result] += 1
        group["advanced"] += result in GOOD
        if result in BAD:
            group["failed_issues"].add(case["issue"])
        if group["reusable"] is None and _reusable(case, current):
            group["reusable"] = dict(case=key, outcome=result,
                                     proposal=preview(learning["proposal"], 240),
                                     validation=preview(learning["validation"], 240))
        if len(group["examples"]) < 3:
            group["examples"].append(dict(case=key, identifier=preview(case.get("identifier"), 80),
                                           prevention=learning["prevention"],
                                           proposal=preview(learning["proposal"], 240),
                                           validation=preview(learning["validation"], 240)))
    return groups, len(rows), limited


def summarize(data, now, *, current=None):
    """Exact model-proposed keys are leads, not independently proven shared causes."""
    groups, sampled, limited = _groups(data, now, current=current)
    selected = []
    signature = _signature(current) if current else None
    def priority(g):
        # Surface a regression before recommending any repetition of the same repair.
        tier = 0 if g["failed_issues"] else 1 if g["reusable"] else 2
        return tier, -g["occurrences"], g["root_cause"]

    for group in sorted(groups.values(), key=priority):
        if current:
            if not all(signature[:2]) or signature not in group["signatures"]:
                continue
        elif group["occurrences"] < 2 and not group["failed_issues"]:
            continue
        row = {k: group[k] for k in ("root_cause", "occurrences", "verified_repairs", "advanced")}
        row.update({k: preview(group[k], 240) for k in ("mechanism", "prevention", "proposal", "validation")})
        row["distinct_issues"] = len(group["issues"])
        row["outcomes"] = dict(group["effects"])
        row["review_again"] = bool(group["failed_issues"])
        if group["reusable"] and not row["review_again"]:
            row["verified_example"] = group["reusable"]
        if current:
            row.update(match="same_trigger_role_stage", examples=group["examples"])
        selected.append(row)
        if len(selected) >= (3 if current else 5):
            break
    return dict(advisory_only=True, window_days=WINDOW_DAYS, sample_limit=SAMPLE_LIMIT,
                sampled_cases=sampled, truncated=limited, groups=selected)
