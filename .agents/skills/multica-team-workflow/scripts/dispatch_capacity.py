"""Prove a queue is waiting on real, active work without extra platform reads."""

from collections import Counter

from native_contract import (
    BOT_PAUSE_PREFIX,
    CATALOG_LABEL,
    CONTROL_HOLDS,
    EXPLORE_LABELS,
    ISSUE_BUG_SOURCE_LABEL,
    POLICY,
    RUN_TERMINAL,
    TESTCASE_LABEL,
    issue_labels,
    issue_meta,
    issuebot_source_valid,
    parse_json_str,
    parse_ticket,
    scope_digest,
)
from run_metrics import timestamp

MAX_WAIT_RECORDS = 20


def report_busy(d, item, ready):
    """Only a single eligible, fully occupied worker can explain a pinned wait."""
    if not item or len(ready) != 1 or type(item.get("revision")) is not int:
        return
    w = ready[0]
    if (
        not w.get("limit")
        or w["limit"] != w.get("maximum")
        or w.get("cooldown_until")
        or w.get("reserved")
        or w.get("occupied") != w["limit"]
        or len(w.get("active_keys", ())) != w["limit"]
        or item["id"] in w["active_keys"]
    ):
        return
    d._note("wait_capacity_confirmed", issue=item["id"], revision=item["revision"], worker=w["id"])


def _scope(row, state, scope):
    meta = issue_meta(row)
    return (
        row.get("project_id") == state["project"]
        and row.get("workspace_id") == state["workspace"]
        and meta.get("mtw_native_scope") == scope
        and not row.get("blocked_count")
        and not row.get("duplicate_of")
        and not issue_labels(row).intersection({"mtw:need-human", *state.get("excluded_labels", ["ai-fix"])})
        and not any(
            k in meta
            for k in (
                "mtw_native_handoff",
                "mtw_qa_repair",
                "mtw_rsi_pending",
                "mtw_rsi_project_repair",
                "mtw_human_action",
                "mtw_qa_action",
            )
        )
    )


def _queued(row, state, scope, role):
    """A Backlog row enters the ready queue only through a registered Issuebot handoff."""
    if row.get("status") in ("todo", "in_review"):
        return True
    if row.get("status") != "backlog":
        return False
    labels = issue_labels(row)
    origins = state.get("embedded", {}).get("issue_origin_agent_ids", ())
    if not labels.isdisjoint(POLICY["stage_roles"]) or ISSUE_BUG_SOURCE_LABEL not in labels:
        return False
    if role == "qa":
        kinds = {name for name in labels if name.startswith("mtw:type:")}
        sources = {name for name in labels if name.startswith("mtw:source:")}
        return (len(kinds) == 1 and kinds <= EXPLORE_LABELS and sources == {ISSUE_BUG_SOURCE_LABEL}
                and row.get("creator_type") == "agent" and row.get("creator_id") in origins)
    expected = "scan" if CATALOG_LABEL in labels else "testcase" if TESTCASE_LABEL in labels else "dev"
    return role == expected and issuebot_source_valid(row, origins, scope, state["project"])


def confirmed(state, control, health, rows, runs, now, *, agents=None, runtimes=None):
    """Count only distinct, ticket-bound running issues. Stale or incomplete data restores normal diagnosis."""
    waiting = health.get("capacity_waits")
    if not isinstance(waiting, dict) or not 0 < len(waiting) <= MAX_WAIT_RECORDS or health.get("blocked"):
        return set()
    scope = scope_digest(state)
    observed = timestamp(health.get("utc"))
    if (
        not observed
        or not 0 <= now.timestamp() - observed < 600
        or control.get("mtw_native_scope") != scope
        or control.get("mtw_native_activation") != "active"
        or any(control.get(k) for k in CONTROL_HOLDS)
    ):
        return set()
    pool = {
        w["id"]: (role, w)
        for role, entries in state.get("embedded", {}).get("pools", {}).items()
        for w in entries
        if type(w.get("max_concurrent_tasks")) is int and w["max_concurrent_tasks"] > 0
    }
    live = {a["id"]: a for a in agents or ()}
    online = {rt["id"] for rt in runtimes or () if rt.get("status") == "online"}
    by_id = {row["id"]: row for row in rows}
    busy = Counter()
    for iid, row in by_id.items():
        aid = row.get("assignee_id")
        if (
            aid not in pool
            or row.get("assignee_type") != "agent"
            or row.get("status") not in ("in_progress", "in_review")
        ):
            continue
        role, worker = pool[aid]
        m = issue_meta(row)
        ticket = m.get("mtw_ticket")
        claim = parse_json_str(m.get("mtw_native_claim"))
        parsed = parse_ticket(ticket)
        if (
            not parsed
            or not isinstance(claim, dict)
            or claim.get("ticket") != ticket
            or not _scope(row, state, scope)
            or parsed["agent"] != aid
            or parsed["role"] != role
            or claim.get("role") != role
            or claim.get("agent") != aid
            or claim.get("state") != "assigned"
            or not claim.get("run_id")
            or ticket == m.get("mtw_consumed")
            or str(m.get("mtw_result") or "").startswith(ticket + ":")
            or BOT_PAUSE_PREFIX + aid in control
        ):
            continue
        if agents is not None:
            agent = live.get(aid, {})
            if (
                agent.get("archived_at")
                or agent.get("status") != "working"
                or worker.get("runtime_id") != agent.get("runtime_id")
                or agent.get("runtime_id") not in online
                or agent.get("max_concurrent_tasks") != worker["max_concurrent_tasks"]
            ):
                continue
        active = [r for r in runs.get(iid) or [] if r.get("status") not in RUN_TERMINAL]
        if len(active) != 1:
            continue
        (r,) = active
        started = timestamp(r.get("started_at"))
        if (
            r.get("status") == "running"
            and r.get("agent_id") == aid
            and r.get("id") == claim["run_id"]
            and r.get("issue_id") == iid
            and r.get("workspace_id") == state["workspace"]
            and worker.get("runtime_id")
            and worker["runtime_id"] == r.get("runtime_id")
            and not r.get("completed_at")
            and started
            and started <= observed
            and now.timestamp() - started < 7200
        ):
            busy[aid] += 1
    result = set()
    for iid, pair in waiting.items():
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or type(pair[0]) is not int
            or not isinstance(pair[1], str)
            or pair[1] not in pool
        ):
            continue
        revision, aid = pair
        row = by_id.get(iid)
        if (
            row
            and row.get("revision") == revision
            and not row.get("assignee_id")
            and _queued(row, state, scope, pool[aid][0])
            and _scope(row, state, scope)
            and busy[aid] == pool[aid][1]["max_concurrent_tasks"]
            and (
                iid not in runs or runs[iid] is not None and all(r.get("status") in RUN_TERMINAL for r in runs[iid])
            )
        ):
            result.add(iid)
    return result
