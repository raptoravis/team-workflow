"""Ticket-bound technical handoffs. A queue entry never authorizes a repair or Git write."""

import json
import re
import subprocess

import queue_drain
from native_contract import (RUN_TERMINAL, issue_labels,
                             parse_json_str, parse_ticket, scope_digest)

PENDING = "mtw_rsi_pending"
HUMAN = "mtw:need-human"
PROTECTED = {"mtw_pr", "mtw_remote", "mtw_published", "mtw_merged", "mtw_merge_request",
             "mtw_pending_manual_merge", "mtw_pr_request", "mtw_native_handoff", "mtw_qa_repair",
             "mtw_rsi_project_repair", "mtw_pending_human_notice"}


def obj(raw):
    value = parse_json_str(raw)
    return value if isinstance(value, dict) else {}


def pending(item, *, prepared=False):
    """Unfinished dispatch writes block assignment, but are invisible to the repair planner."""
    m = item.get("metadata") or {}
    entry = obj(m.get(PENDING))
    ticket = m.get("mtw_ticket")
    claim = obj(m.get("mtw_native_claim"))
    parsed = parse_ticket(ticket)
    if (not parsed or entry.get("ticket") != ticket or claim.get("ticket") != ticket
            or not claim.get("run_id") or claim["run_id"] != entry.get("run")
            or claim.get("state") != "assigned" or claim.get("agent") != parsed["agent"]
            or claim.get("role") != parsed["role"] or entry.get("owner") != parsed["agent"]
            or entry.get("issue") != item["id"] or not entry.get("scope")
            or entry["scope"] != m.get("mtw_native_scope") or entry.get("consume") is not True
            or not isinstance(entry.get("reason"), str)
            or not re.fullmatch(r"[a-zA-Z0-9_:.-]{1,180}", entry["reason"])
            or not re.fullmatch("[a-f0-9]{32}", str(entry.get("id", "")))
            or HUMAN in issue_labels(item)
            or (not prepared and (m.get("mtw_consumed") != ticket or item.get("assignee_id")))):
        return None
    return entry


def held(item):
    return HUMAN in issue_labels(item) or bool(pending(item))


def allowed(d, iid):
    if not d._intake_closed():
        return True
    window = queue_drain.current(d._control_meta)
    return (queue_drain.automatic(window) and queue_drain.CLOSING_KEY not in d._control_meta
            and iid in window["issue_ids"])


def drain_waiting(d, window, rows):
    """Wait for actionable cases, not for a disabled suite or a completed diagnosis."""
    if not queue_drain.automatic(window):
        return set()
    candidates = [rows[i] for i in window["issue_ids"] if i in rows
                  and not queue_drain.closed(rows[i]) and pending(rows[i], prepared=True)
                  and not rows[i].get("blocked_count") and not issue_labels(rows[i]) & d.excluded_labels]
    if not candidates or d.dry_run:
        return {r["id"] for r in candidates}
    if not available(d):
        return set()
    from multica_api import load
    from project_rsi_cases import fingerprint, journal
    state = load(d.runtime_home / "native.json")
    if scope_digest(state) != d.scope:
        return set()
    cases = journal(d.runtime_home, state)["cases"].values()
    waiting = set()
    for item in candidates:
        fp = fingerprint(item)
        case = max((c for c in cases if c["issue"] == item["id"] and c["fingerprint"] == fp),
                   key=lambda c: c["at"], default=None)
        if (not case or case["status"] in {"reserved", "running", "submitted", "needs_revision", "patch_pending"}
                or (case["status"] == "waiting" and case.get("report", {}).get("action") != "handoff")
                or case.get("application") == "requires_decision"):
            waiting.add(item["id"])
    return waiting


def available(d):
    """Only a bound, signed and active installation with this protocol can own a stop."""
    if not d.runtime_home or not d.require_live_trigger or d.dry_run:
        return False
    if hasattr(d, "_rsi_available"):
        return d._rsi_available
    from multica_api import load
    from project_rsi_cases import check_engineer
    from project_rsi_runtime import BINDING, check_grant
    from project_rsi_setup import rule_info
    d._rsi_available = False
    try:
        path = d.runtime_home / BINDING
        if not path.is_file() or path.resolve() != path:
            return False
        binding = load(path)
        if (not binding.get("signature") or binding.get("scope") != d.scope
                or not re.fullmatch("[a-f0-9]{24}", str(binding.get("release")))
                or not (d.runtime_home / "releases" / binding["release"] / "scripts/rsi_queue.py").is_file()):
            return False
        state = load(d.runtime_home / "native.json")
        check_grant(state, binding, d.io.cli)
        d._rsi_available = (rule_info(binding, d.io.cli)[0]["status"] == "active"
                            and check_engineer(binding, state, d.io.cli)[1]["status"] == "active")
    except Exception:
        # Invalid signatures and missing local dependencies cannot authorize a handoff.
        d._note("rsi_unavailable")
    return d._rsi_available


def eligible(d, item, notice):
    m = item.get("metadata") or {}
    ticket, reason = notice["ticket"], notice["reason"]
    claim = obj(m.get("mtw_native_claim"))
    role = claim.get("role")
    if (not notice.get("consume") or not ticket or claim.get("ticket") != ticket
            or item.get("assignee_id") != claim.get("agent") or not claim.get("run_id")
            or role not in ("dev", "qa", "testcase", "scan", "review", "verify")
            or not any(w["id"] == claim["agent"] for w in d.pools.get(role, ()))
            or m.get("mtw_native_scope") != d.scope or item.get("project_id") != d.project
            or issue_labels(item) & (d.excluded_labels | {HUMAN, "mtw:regression"})
            or item.get("blocked_count") or item.get("duplicate_of") or PENDING in m
            or PROTECTED.intersection(m) or "mtw_ci_origin" in m
            or claim.get("stage") in ("mtw:verify:deliver", "mtw:verify:ci", "mtw:verify:stage-2", "mtw:merge:pending")):
        return False
    if "mtw_delivery" in m:
        # The only safe exception is a catalog worker blocked after a verified
        # pre-PR push. The read-only RSI branch proof is still mandatory.
        if not (role == "scan" and reason == "worker_reported_human:scan"
                and m.get("mtw_delivery_resumed") and m.get("mtw_human_action") == ticket + ":workspace"):
            return False
    # Never turn a real request for consent into a retry.
    if m.get("mtw_human_action") not in (None, ticket + ":environment", ticket + ":workspace"):
        return False
    qa = m.get("mtw_qa_action")
    if qa and (not isinstance(qa, str) or qa not in (ticket + ":art", ticket + ":model", ticket + ":environment")
               and (not parse_ticket(qa.partition(":")[0]) or qa.startswith(ticket + ":"))):
        return False
    return (reason == "worker_reported_human:" + role or reason == "qa_reported_human" and role == "qa"
            or reason == "infrastructure_retry_exhausted:" + claim["run_id"]
            or reason.startswith("transition_human:" + role + ":")
            or role == "qa" and reason in ("qa_exhausted_wait_fixture", "qa_exhausted_wait_guard"))


def enqueue(d, item, notice):
    if not eligible(d, item, notice) or not allowed(d, item["id"]) or d._maintenance or not available(d):
        return False
    iid = item["id"]
    m = item["metadata"]
    entry = dict(notice, issue=iid, scope=d.scope, run=obj(m["mtw_native_claim"])["run_id"])
    raw = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    if not pending(dict(item, metadata={**m, PENDING: raw}), prepared=True):
        return False
    if not current(d, item, entry):
        d._note("rsi_admission_changed", issue=iid)
        return True
    d._set_meta(iid, PENDING, raw)
    finish(d, d._get_issue(iid), entry)
    return True


def current(d, item, entry):
    if (d._check_control_safe_for_write() or d._maintenance or not allowed(d, item["id"])
            or item.get("status") != entry["status"] or item.get("assignee_id") not in (None, entry["owner"])
            or item.get("project_id") != d.project or item.get("blocked_count") or item.get("duplicate_of")
            or issue_labels(item) & (d.excluded_labels | {HUMAN})):
        return False
    runs = d._issue_runs(item["id"])
    if (not runs or any(r.get("issue_id") != item["id"] or r.get("workspace_id") != d.workspace
                        or r.get("status") not in RUN_TERMINAL for r in runs)):
        return False
    from general_quality import time_of
    latest = max(runs, key=lambda x: time_of(x["created_at"]))
    return (latest.get("id") == entry["run"] and latest.get("agent_id") == entry["owner"]
            and d._handoff_current(item, entry["status"], item.get("assignee_id")))


def finish(d, item, entry):
    iid = item["id"]
    if pending(item, prepared=True) != entry or not current(d, item, entry):
        return
    if item["metadata"].get("mtw_consumed") != entry["ticket"]:
        d._set_meta(iid, "mtw_consumed", entry["ticket"])
        item = d._get_issue(iid)
    if item.get("assignee_id"):
        if (pending(item, prepared=True) != entry or not current(d, item, entry)
                or item["metadata"].get("mtw_consumed") != entry["ticket"]):
            return
        d._assign(iid, unassign=True)
    if pending(d._get_issue(iid)) == entry:
        d.report["handoffs"] += 1
        d._observe(item, "repair")
        d._note("rsi_queued", issue=item.get("identifier", iid), reason=entry["reason"])


def reconcile(d, items):
    """Complete interrupted intake. Only a verified RSI decision may promote a queued ticket."""
    if d.dry_run or not d.runtime_home or not d.require_live_trigger or d._maintenance:
        return
    from multica_api import load, uncached_reads
    from project_rsi_cases import fingerprint, journal
    from rsi_catalog import candidate as catalog_stop
    data = None
    for row in items:
        if (PENDING not in (row.get("metadata") or {}) or d.writes + 6 > d.write_limit
                or not allowed(d, row["id"])):
            continue
        try:
            item = d._get_issue(row["id"])
            entry = pending(item, prepared=True)
            if not entry or entry["scope"] != d.scope:
                continue
            if not pending(item):
                finish(d, item, entry)
                continue
            if data is None:
                state = load(d.runtime_home / "native.json")
                if scope_digest(state) != d.scope:
                    return
                data = journal(d.runtime_home, state)
            fp = fingerprint(item)
            cases = [c for c in data["cases"].values() if c.get("issue") == item["id"]
                     and c.get("fingerprint") == fp]
            case = max(cases, key=lambda c: c["at"], default={})
            if (case.get("status") != "diagnosed" or case.get("application") != "requires_decision"
                    or (case.get("report") or {}).get("action") != "needs_human" or not case.get("analysis_run")
                    or case.get("resumed") or not available(d)):
                continue
            if catalog_stop(item) and not case.get("branch_check_failed"):
                continue  # RSI must examine the stale branch before an operator is needed.
            with uncached_reads():
                if not current(d, item, entry):
                    continue
                d._escalate_human(item, entry["reason"], ticket=entry["ticket"], consume=True, from_rsi=True)
                fresh = d._get_issue(item["id"])
                human = d._human_assignee(fresh)
                if (human and HUMAN in issue_labels(fresh) and fresh.get("assignee_id") == human
                        and fresh["metadata"].get(PENDING) == item["metadata"][PENDING]):
                    d._delete_meta(item["id"], PENDING)
        except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            d._note("rsi_handoff_deferred", issue=row.get("identifier"))
