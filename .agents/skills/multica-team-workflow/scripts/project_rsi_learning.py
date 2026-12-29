"""Bounded, advisory recurrence summaries from controller-accepted RSI reports."""
import re

from project_rsi import obj, require
from worker_context import preview

WINDOW_DAYS = 30
SAMPLE_LIMIT = 200
PREVENTIONS = frozenset({"code", "check", "guidance", "none"})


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
    packet = case.get("packet") or {}
    claim = obj((packet.get("facts") or {}).get("mtw_native_claim"))
    return packet.get("cause"), claim.get("role"), claim.get("stage")


def _groups(data, now, *, current=None):
    rows = []
    for key, case in data.get("cases", {}).items():
        if (not re.fullmatch(r"[a-f0-9]{32}", key) or case.get("report_rejected")
                or not isinstance(case.get("at"), (int, float))
                or not now.timestamp() - WINDOW_DAYS * 86400 < case["at"] <= now.timestamp()
                or not case.get("issue") or not case.get("fingerprint")):
            continue
        # Only reports already accepted into the controller journal participate.
        # Neither submission files nor unaccepted worker output are read here.
        try:
            learning = validate_learning(case.get("report", {}).get("learning"))
        except (ValueError, TypeError):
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
                                             advanced=0, signatures=set(), examples=[]))
        group["occurrences"] += 1
        group["issues"].add(case["issue"])
        group["signatures"].add(_signature(case))
        group["verified_repairs"] += bool(case.get("verified_release"))
        group["advanced"] += bool(case.get("outcome", {}).get("attributed")
                                  and case["outcome"].get("status") in {"advanced", "closed"})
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
    for group in sorted(groups.values(), key=lambda g: (-g["occurrences"], g["root_cause"])):
        if current:
            if not all(signature[:2]) or signature not in group["signatures"]:
                continue
        elif group["occurrences"] < 2:
            continue
        row = {k: group[k] for k in ("root_cause", "occurrences", "verified_repairs", "advanced")}
        row.update({k: preview(group[k], 240) for k in ("mechanism", "prevention", "proposal", "validation")})
        row["distinct_issues"] = len(group["issues"])
        if current:
            row.update(match="same_trigger_role_stage", examples=group["examples"])
        selected.append(row)
        if len(selected) >= (3 if current else 5):
            break
    return dict(advisory_only=True, window_days=WINDOW_DAYS, sample_limit=SAMPLE_LIMIT,
                sampled_cases=sampled, truncated=limited, groups=selected)
