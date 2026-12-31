"""Conservative reconciliation of interrupted operations. Never replay a create or merge."""

import json
import re
from datetime import datetime, timezone

import multica_api
from native_admission import GitHubReadUnavailable
from native_contract import (CATALOG_LABEL, CREATOR_ROUTE_LABEL, MERGE_SLOT_KEY, PR_MERGE_STAGE, RUN_TERMINAL, POLICY,
                             ci_decision, parse_ticket, parse_pr_request, parse_published, valid_sha, merge_slot_action,
                             QA_BUG_SOURCE_LABEL, ISSUE_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL,
                             VERIFY_BUG_SOURCE_LABEL, SOURCE_LABELS, TESTCASE_LABEL,
                             verifybot_source_valid, issuebot_source_valid)
from queue_drain import automatic, closed, marked_body, RESERVATION_PREFIX


def parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_json_str(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def issue_labels(item):
    return {label["name"] for label in (item.get("labels") or []) if isinstance(label, dict) and isinstance(label.get("name"), str)}


def issue_meta(item):
    meta = item.get("metadata")
    return meta if isinstance(meta, dict) else {}


def _merge_history(d, iid, claim):
    history = d._issue_runs(iid)
    expected = set(claim.get("prior_run_ids", [])) | {claim["run_id"]}
    if (len(history) != len(expected) or {r.get("id") for r in history} != expected
            or not any(r.get("id") == claim["run_id"] and r.get("agent_id") == claim["agent"] for r in history)
            or any(r.get("status") not in RUN_TERMINAL or r.get("issue_id", iid) != iid
                   or r.get("workspace_id", d.workspace) != d.workspace for r in history)):
        return None
    return history


def _requested_pr_state(d, slot, meta, *, pr=None):
    if pr is None:
        pr = d._gh_pr_view(slot["pr"])
    if (not isinstance(pr, dict) or pr.get("number") != slot["pr"] or pr.get("headRefOid") != slot["commit"]
            or pr.get("baseRefName") != d.branch or pr.get("isCrossRepository") or pr.get("isDraft")
            or (meta.get("mtw_remote") and pr.get("headRefName") != meta["mtw_remote"])):
        return "uncertain"
    if pr.get("state") == "OPEN":
        return "open"
    commit = pr.get("mergeCommit")
    merged = commit.get("oid") if isinstance(commit, dict) else None
    if (pr.get("state") == "MERGED" and valid_sha(merged)
            and meta.get("mtw_merged") in (None, f"{slot['pr']}:{merged}")
            and d._gh_is_ancestor(merged, d._gh_branch_tip())):
        return "merged"
    return "uncertain"


def _merge_input_matches(d, item, claim, slot):
    meta = issue_meta(item)
    if claim.get("stage") == PR_MERGE_STAGE:
        req = parse_pr_request(d._ensure_description(item))
        return bool(req and parse_pr_request(claim.get("input")) == req
                    and (int(req["number"]), req["head"], req["base"]) == (slot["pr"], slot["commit"], slot["base"]))
    pub = parse_published(meta.get("mtw_published"), allow_skip_review=CATALOG_LABEL in issue_labels(item))
    return bool(pub and claim.get("input") == pub["raw"] and meta.get("mtw_pr") == str(slot["pr"])
                and pub["pr"] == slot["pr"] and pub["commit"] == slot["commit"]
                and pub["tested"]["candidate"]["base"] == slot["base"]
                and pub["tested"]["candidate"]["raw"] == meta.get("mtw_candidate"))


def merged_during_ci(d, item, claim, run, pr):
    """A stale awaiting_ci signal is insufficient. Verify the exact intervening merge."""
    meta = issue_meta(item)
    labels = issue_labels(item)
    stage, ticket = claim.get("stage"), claim.get("ticket")
    parsed = parse_ticket(ticket)
    if (not parsed or parsed["role"] != "verify" or parsed["agent"] != claim.get("agent")
            or stage not in ("mtw:verify:ci", PR_MERGE_STAGE) or labels & set(POLICY["stage_roles"]) != {stage}
            or claim.get("state") != "assigned" or run.get("status") != "completed"
            or run.get("id") != claim.get("run_id") or run.get("agent_id") != claim.get("agent")
            or meta.get("mtw_native_wait") != "ci" or meta.get("mtw_result") != ticket + ":awaiting_ci"
            or meta.get("mtw_human_action") or meta.get("mtw_merge_request")
            or item.get("status") != "in_review" or labels & d.excluded_labels
            or not isinstance(pr, dict) or pr.get("state") != "MERGED" or type(pr.get("number")) is not int
            or pr.get("isCrossRepository") is not False or pr.get("isDraft") is not False
            or pr.get("baseRefName") != d.branch or not valid_sha(pr.get("headRefOid"))
            or (meta.get("mtw_remote") and pr.get("headRefName") != meta["mtw_remote"])):
        return False
    merge = pr.get("mergeCommit")
    sha = merge.get("oid") if isinstance(merge, dict) else None
    if not valid_sha(sha) or meta.get("mtw_merged") not in (None, f"{pr['number']}:{sha}"):
        return False
    if stage == PR_MERGE_STAGE:
        base = d.branch
    else:
        published = parse_published(meta.get("mtw_published"), allow_skip_review=CATALOG_LABEL in labels)
        if not published:
            return False
        base = published["tested"]["candidate"]["base"]
    slot = dict(pr=pr["number"], commit=pr["headRefOid"], base=base)
    return _merge_input_matches(d, item, claim, slot) and d._gh_is_ancestor(sha, d._gh_branch_tip())


def observe_requested_merge(d, item, claim, run):
    """Classify a lost merge acknowledgement. Never release the slot or issue a Git write."""
    raw = d._control_meta.get(MERGE_SLOT_KEY)
    slot = parse_json_str(raw)
    meta, labels = issue_meta(item), issue_labels(item)
    iid, ticket, stage = item["id"], claim["ticket"], claim.get("stage")
    parsed = parse_ticket(ticket)
    if d._maintenance or labels & d.excluded_labels or item.get("status") != "in_review":
        return "changed"
    if (d.dry_run or merge_slot_action(d._control_meta, slot, ready=True) != "resume"
            or not parsed or parsed["role"] != "verify" or parsed["agent"] != slot["verify"]
            or slot["scope"] != d.scope or slot["issue"] != iid or slot["ticket"] != ticket
            or claim.get("agent") != slot["verify"] or item.get("assignee_id") != slot["verify"]
            or claim.get("role") != "verify" or claim.get("run_id") != run["id"]
            or stage not in ("mtw:verify:ci", PR_MERGE_STAGE) or labels & set(POLICY["stage_roles"]) != {stage}
            or meta.get("mtw_human_action") not in (None, ticket + ":merge")
            or meta.get("mtw_merge_request") != f"{ticket}|{slot['pr']}|{slot['commit']}|{slot['base']}"
            or not _merge_input_matches(d, item, claim, slot)):
        return "uncertain"
    try:
        state = _requested_pr_state(d, slot, meta)
    except GitHubReadUnavailable:
        state = "unavailable"
    if (d._check_control_safe_for_write() or d._maintenance or d._control_meta.get(MERGE_SLOT_KEY) != raw
            or d._issue_runs(iid, active=True) or not d._handoff_current(item, "in_review", claim["agent"])):
        return "changed"
    if not _merge_history(d, iid, claim):
        return "uncertain"
    return state


def _retire_closed_merge(d, item, claim, slot, raw):
    """Release a confirmed merge's fence, preserving the human's terminal issue verbatim.

    This does not consume the claim or certify post-merge verification. A merged
    PR can still need stage-2, just as in the ordinary merge poll after release.
    """
    meta, labels = issue_meta(item), issue_labels(item)
    iid, ticket = item["id"], slot["ticket"]
    stage = claim.get("stage") if isinstance(claim, dict) else None
    if (meta.get("mtw_native_scope") != d.scope or meta.get("mtw_ticket") != ticket
            or not isinstance(claim, dict) or claim.get("ticket") != ticket
            or claim.get("state") != "assigned" or claim.get("role") != "verify"
            or claim.get("agent") != slot["verify"] or not claim.get("run_id")
            or stage not in ("mtw:verify:ci", PR_MERGE_STAGE)
            or labels & set(POLICY["stage_roles"]) != {stage}
            or meta.get("mtw_native_handoff")
            or meta.get("mtw_human_action") not in (None, ticket + ":merge")
            or meta.get("mtw_merge_request") != f"{ticket}|{slot['pr']}|{slot['commit']}|{slot['base']}"
            or not d._is_dev_lane_issue(dict(item, assignee_id=None, assignee_type=None))
            or not _merge_input_matches(d, item, claim, slot)):
        return "uncertain"
    if d._issue_runs(iid, active=True):
        d._wait_for_evidence(item, "merge_run_pending", persist=False)
        return "wait"
    history = _merge_history(d, iid, claim)
    if not history or not any(r["id"] == claim["run_id"] and r["status"] == "completed" for r in history):
        return "uncertain"
    try:
        pr = d._gh_pr_view(slot["pr"])
        if (not isinstance(pr, dict) or pr.get("isCrossRepository") is not False
                or pr.get("isDraft") is not False or _requested_pr_state(d, slot, meta, pr=pr) != "merged"):
            return "uncertain"
        ci = ci_decision(d.ci_policy, d._gh_pr_checks(slot["pr"]), current=True,
                         protected=d._gh_strict_branch_protected())
    except GitHubReadUnavailable:
        d._wait_for_evidence(item, "github_read_unavailable", persist=False)
        return "wait"
    if ci in ("retry", "awaiting_ci"):
        d._wait_for_evidence(item, "github_check_pending", persist=False)
        return "wait"
    if ci not in ("pass", "not_requested"):
        return "uncertain"
    with multica_api.uncached_reads():
        if (d._check_control_safe_for_write() or d._maintenance or d._control_meta.get(MERGE_SLOT_KEY) != raw
                or d._issue_runs(iid, active=True) or d._issue_runs(iid) != history
                or d._get_issue(iid) != item):
            return "changed"
    d._release_merge_slot_if_held(ticket)
    d._note("retired_closed_merge", issue=iid, pr=slot["pr"], status=item["status"])
    return "retired"


def reconcile_merge(d, items):
    raw = d._control_meta.get(MERGE_SLOT_KEY)
    if raw is None or d.dry_run or d._maintenance:
        return
    slot = parse_json_str(raw)
    item = None

    def alert():
        iid = item["id"] if item else d.control_id
        d._block(iid, "merge_slot_uncertain")
        d._notify_system_block(iid, "merge_slot_uncertain", issue=item,
                               details=[f"核查 CONTROL 的 {MERGE_SLOT_KEY}、对应工单和最近 Verify Run。"])

    if not isinstance(slot, dict) or merge_slot_action(d._control_meta, slot, ready=True) != "resume":
        return alert()
    ticket = slot["ticket"]
    parsed = parse_ticket(ticket)
    if (not parsed or parsed["role"] != "verify" or parsed["agent"] != slot["verify"]
            or not valid_sha(slot["commit"])):
        return alert()
    iid = slot["issue"]
    item = next((i for i in items if i["id"] == iid), None)
    if item is None:
        # The ordinary inventory excludes terminal issues, including a manual
        # close between Verify's merge request and Dispatch's next poll.
        with multica_api.uncached_reads():
            item = d._get_issue(iid)
        if not isinstance(item, dict) or not closed(item):
            return alert()
    if (item.get("id") != iid or item.get("project_id") != d.project
            or item.get("workspace_id", d.workspace) != d.workspace):
        return alert()
    meta = issue_meta(item)
    claim = parse_json_str(meta.get("mtw_native_claim"))
    if closed(item):
        outcome = _retire_closed_merge(d, item, claim, slot, raw)
        if outcome == "uncertain":
            return alert()
        return iid if outcome == "retired" else None
    matches = isinstance(claim, dict) and claim.get("ticket") == ticket
    if (matches and item.get("assignee_id") == slot["verify"] and meta.get("mtw_ticket") == ticket
            and meta.get("mtw_consumed") != ticket and d._is_dev_lane_issue(item)):
        return  # Ordinary claim processing owns the terminal transition.
    if (matches and meta.get("mtw_native_handoff") and d._is_dev_lane_issue(item)):
        return
    if d.io.now().timestamp() - parsed["since"] < POLICY["claim_grace_seconds"]:
        return
    if (matches and meta.get("mtw_auto_merge_ticket") == ticket == meta.get("mtw_consumed") == meta.get("mtw_ticket")
            and "mtw:need-human" in issue_labels(item)):
        # Resume only this system-owned post-request wait. Never synthesize a
        # successful result: the ordinary poll must still verify CI and trees.
        inventory_row = item
        released = dict(item, status="in_review", assignee_id=None, assignee_type=None,
                        labels=[lab for lab in item["labels"] if lab["name"] != "mtw:need-human"])
        stage = claim.get("stage")
        if CREATOR_ROUTE_LABEL in issue_labels(item) and not d._pool_status:
            d._inspect_pools()
        human = d._human_assignee(item)
        if (not d._is_dev_lane_issue(released) or item.get("status") not in ("in_review", "blocked")
                or not human or item.get("assignee_id") not in (None, human)
                or meta.get("mtw_human_action") not in (None, ticket + ":merge")
                or claim.get("agent") != slot["verify"] or not claim.get("run_id")
                or stage not in ("mtw:verify:ci", PR_MERGE_STAGE)
                or issue_labels(item) & set(POLICY["stage_roles"]) != {stage}
                or issue_labels(item) & d.excluded_labels
                or ("input" in claim and not _merge_input_matches(d, item, claim, slot))
                or meta.get("mtw_merge_request") != f"{ticket}|{slot['pr']}|{slot['commit']}|{slot['base']}"):
            return alert()
        history = _merge_history(d, iid, claim)
        if not history:
            return alert()
        try:
            if _requested_pr_state(d, slot, meta) != "merged":
                return alert()
        except GitHubReadUnavailable:
            return d._wait_for_evidence(item, "github_read_unavailable")
        def current(owner):
            return (not d._check_control_safe_for_write() and not d._maintenance
                    and d._control_meta.get(MERGE_SLOT_KEY) == raw and not d._issue_runs(iid, active=True)
                    and d._issue_runs(iid) == history and d._handoff_current(item, item["status"], owner))
        if item["status"] == "blocked":
            if not current(item.get("assignee_id")):
                return
            d._set_status(iid, "in_review")
            item = dict(item, status="in_review")
        if item.get("assignee_id") and current(human):
            d._assign(iid, unassign=True)
        if current(None):
            d._remove_label(iid, "mtw:need-human")
            fresh = d._delete_meta(iid, "mtw_auto_merge_ticket")
            d._note("observed_completed_merge", issue=iid)
            # Carry the confirmed read-back into this pass. The request marker
            # still fences all new merges while the normal poll checks CI and trees.
            if (isinstance(fresh, dict) and fresh.get("id") == iid and fresh.get("status") == "in_review"
                    and not fresh.get("assignee_id") and not fresh.get("blocked_count")
                    and fresh.get("project_id") == d.project and issue_labels(fresh) == issue_labels(released)
                    and issue_meta(fresh) == {k: v for k, v in meta.items() if k != "mtw_auto_merge_ticket"}):
                inventory_row.update(fresh)
                return
            return iid
        return
    if (not d._is_dev_lane_issue(item) or item.get("assignee_id") or meta.get("mtw_native_handoff")
            or meta.get("mtw_native_scope") != d.scope):
        return alert()
    req = None
    if "mtw:type:pr" in issue_labels(item):
        desc = d._ensure_description(item) if hasattr(d, "_ensure_description") else (item.get("description") or "")
        req = parse_pr_request(desc)
    if req:
        evidence = (int(req["number"]), req["head"], req["base"])
    else:
        pub = str(meta.get("mtw_published", "")).split(":")
        candidate = str(meta.get("mtw_candidate", "")).split(":")
        if ("mtw:verify:ci" not in issue_labels(item) or len(pub) < 4 or not pub[1].isdigit()
                or len(candidate) < 2 or meta.get("mtw_pr") != pub[1]):
            return alert()
        evidence = (int(pub[1]), pub[2], candidate[1])
    if evidence != (slot["pr"], slot["commit"], slot["base"]):
        return alert()
    if meta.get("mtw_consumed") == ticket and meta.get("mtw_ticket") == ticket:
        if d._has_inflight_merge_request(meta, ticket) or meta.get("mtw_merged"):
            return  # The ordinary poll revalidates the exact PR, ancestry and checks.
    if (meta.get("mtw_merge_request") or meta.get("mtw_merged")
            or str(meta.get("mtw_result", "")).startswith(ticket + ":")
            or (meta.get("mtw_ticket") != meta.get("mtw_consumed") and not
                (matches and meta.get("mtw_ticket") == ticket))
            or (matches and (claim.get("state") != "prepared" or claim.get("run_id")
                             or claim.get("agent") != slot["verify"]
                             or claim.get("stage") not in ("mtw:verify:ci", PR_MERGE_STAGE)))):
        return alert()
    history = d._issue_runs(iid)
    if any(r.get("status") not in RUN_TERMINAL or not r.get("id") for r in history):
        return alert()
    if matches:
        if sorted(r["id"] for r in history) != sorted(claim.get("prior_run_ids") or []):
            return alert()
    elif any(not parse_iso(r.get("completed_at")) or parse_iso(r["completed_at"]).timestamp()
             >= parsed["since"] for r in history):
        return alert()
    try:
        pr = d._gh_pr_view(slot["pr"])
    except GitHubReadUnavailable:
        return d._wait_for_evidence(item, "github_read_unavailable")
    if (pr.get("number") != slot["pr"] or pr.get("headRefOid") != slot["commit"]
            or pr.get("baseRefName") != d.branch or pr.get("isCrossRepository")
            or pr.get("state") not in ("OPEN", "MERGED")):
        return alert()
    if (d._issue_runs(iid, active=True) or d._issue_runs(iid) != history
            or not d._dev_dispatch_current(item, d._get_issue(iid))
            or d._check_control_safe_for_write() or d._maintenance
            or d._control_meta.get(MERGE_SLOT_KEY) != raw):
        return
    if matches:
        # No execution since the exact pre-assignment snapshot. Retire the
        # prepared claim first so a crash leaves the serial fence in place.
        if meta.get("mtw_ticket") == ticket:
            d._set_meta(iid, "mtw_consumed", ticket)
        d._delete_meta(iid, "mtw_native_claim")
    d._release_merge_slot_if_held(ticket)
    d._note("retired_unstarted_merge", issue=iid)
    return iid if matches else None


def _verify_origin_ids(d):
    return set(getattr(d, "verify_origin_ids", ())) | {
        w["id"]
        for role in ("verify", "deliver")
        for w in d.pools.get(role, [])
        if isinstance(w, dict) and w.get("id")
    }


def intake_marker(d, row):
    if row.get("creator_type") != "agent" or not isinstance(row.get("description"), str):
        return None
    body = row["description"].replace("\r\n", "\n").rstrip()
    match = re.search(r"\n\n(MTW_(ISSUE|FINDING|FOLLOWUP) ([0-9a-f]{32}))\nMTW_INTAKE \S+ [0-9a-f]{64}$", body)
    if not match or body.splitlines()[-1].split()[1] != d.scope:
        return None
    return body, match


def drain_followups(d, window, rows):
    """Use both ends of the recorded relationship, including after the parent closed."""
    if not automatic(window):
        return set()
    cutoff = parse_iso(window.get("intake_until") or window.get("armed_at"))
    if not cutoff:
        return set()
    original = set(window["issue_ids"])
    additions = set()

    def candidate(iid):
        if not isinstance(iid, str) or iid in original or iid not in rows or closed(rows[iid]):
            return None
        created = parse_iso(rows[iid].get("created_at"))
        if not created or created < cutoff or "mtw:type:bug" not in issue_labels(rows[iid]):
            return None
        row = d._get_issue(iid)
        if (row.get("id") != iid or row.get("workspace_id", d.workspace) != d.workspace or closed(row)
                or row.get("created_at") != rows[iid].get("created_at")
                or "mtw:type:bug" not in issue_labels(row) or issue_labels(row) & d.excluded_labels):
            return None
        marker = intake_marker(d, row)
        if not marker:
            return None
        body, match = marker
        if body != marked_body(body[:match.start()], match[1], d.scope, row.get("title") or ""):
            return None
        return row, match[2], body[:match.start()]

    for iid in window["issue_ids"]:
        parent = rows.get(iid)
        if not parent or parent.get("project_id") != d.project:
            continue
        meta = issue_meta(parent)
        if meta.get("mtw_native_scope") != d.scope:
            continue
        receipt = parse_json_str(meta.get("mtw_baseline_regression"))
        if isinstance(receipt, dict) and valid_sha(receipt.get("base")):
            ticket = parse_ticket(receipt.get("ticket"))
            child = candidate(receipt.get("issue"))
            if ticket and ticket["role"] == "verify" and child:
                row, kind, body = child
                marker = f"MTW_BASELINE {iid} {receipt['base']}"
                if (kind == "FOLLOWUP" and body and row.get("creator_id") == ticket["agent"]
                        and row.get("identifier") == receipt.get("identifier")
                        and verifybot_source_valid(row, d.verify_origin_ids, d.scope, d.project)
                        and re.fullmatch(re.escape(marker) + r"(?: [0-9a-f]{12})?", body.splitlines()[-1])):
                    additions.add(row["id"])
        # Testcasebot waits for the product bugs confirmed by its Issuebot receipt.
        deps = parse_json_str(meta.get("mtw_testcase_dependencies"))
        if TESTCASE_LABEL not in issue_labels(parent) or not isinstance(deps, dict):
            continue
        ticket = parse_ticket(deps.get("ticket"))
        if (not ticket or ticket["role"] != "issue" or not isinstance(deps.get("bugs"), list)
                or deps["ticket"] != meta.get("mtw_ticket") or deps["ticket"] != meta.get("mtw_consumed")):
            continue
        for ref in deps["bugs"]:
            child = candidate(ref)
            if child and child[1] == "ISSUE" and issuebot_source_valid(child[0], d.issue_origin_ids, d.scope, d.project):
                additions.add(ref)
    return additions


def unfinished_intake(d, row):
    """Catch the gap between a confirmed create and its separate label writes."""
    if issue_labels(row) & SOURCE_LABELS:
        return False
    all_allowed = _verify_origin_ids(d) | d.issue_origin_ids | d.qa_origin_ids | d.test_origin_ids
    if row.get("creator_type") != "agent" or row.get("creator_id") not in all_allowed:
        return False
    if hasattr(d, "_ensure_description"):
        d._ensure_description(row)
    marker = intake_marker(d, row)
    if not marker:
        return False
    body, match = marker
    allowed = (
        _verify_origin_ids(d) if match[2] == "FOLLOWUP"
        else d.issue_origin_ids if match[2] == "ISSUE"
        else d.qa_origin_ids | d.test_origin_ids
    )
    return (row.get("creator_id") in allowed
            and body == marked_body(body[:match.start()], match[1], d.scope, row.get("title") or ""))


def _unchanged_intake(row, current, labels, meta):
    fields = ("id", "project_id", "creator_type", "creator_id", "requester_id", "title",
              "description", "status", "assignee_id", "blocked_count")
    return (all(current.get(k) == row.get(k) for k in fields)
            and issue_labels(current) == labels and issue_meta(current) == meta)


def reconcile_intake(d, items, *, draining=False):
    """Only repair untouched rows carrying an exact tool-generated trailing marker."""
    if d.dry_run or d._maintenance:
        return
    reservations = {k: v for k, v in d._control_meta.items()
                    if k.startswith(("mtw_finding.", RESERVATION_PREFIX))}
    verify_ids = _verify_origin_ids(d)
    all_allowed = verify_ids | d.issue_origin_ids | d.qa_origin_ids | d.test_origin_ids
    # A live writer owns its reservation. Avoid fetching every closed issue's
    # description just to discover that recovery cannot act on that reservation.
    busy = {}
    deferred = set()
    for key, owner in reservations.items():
        if not isinstance(owner, str):
            continue
        if key.startswith(RESERVATION_PREFIX) and owner in (d.scope, f"followup:{d.scope}"):
            writers = d.issue_origin_ids
        else:
            writers = {owner.removeprefix("followup:")} & all_allowed
        for aid in writers:
            if aid not in busy:
                busy[aid] = not d._agent_idle(aid)
        if writers and all(busy[aid] for aid in writers):
            deferred.add(key)
    for key in deferred:
        del reservations[key]
    if hasattr(d, "_ensure_descriptions"):
        d._ensure_descriptions(
            items,
            predicate=lambda row: (
                row.get("creator_type") == "agent"
                and row.get("creator_id") in all_allowed
                and (
                    bool(reservations)
                    or (
                        not draining
                        and not (issue_labels(row) & SOURCE_LABELS)
                        and not issue_meta(row).get("mtw_ticket")
                        and not row.get("assignee_id")
                    )
                )
            ),
        )
    candidates = {}
    for row in items:
        marker = intake_marker(d, row)
        if not marker:
            continue
        body, match = marker
        key = (RESERVATION_PREFIX if match[2] in ("ISSUE", "FOLLOWUP") else "mtw_finding.") + match[3]
        if key in deferred or (draining and key not in reservations):
            continue
        if key not in reservations and (issue_labels(row) & SOURCE_LABELS):
            continue
        if key not in reservations and (issue_meta(row).get("mtw_ticket") or row.get("assignee_id")):
            continue
        candidates.setdefault(key, []).append((row, body, match))
    all_rows = d._list_issues(include_closed=True) if reservations else []
    if reservations and hasattr(d, "_ensure_descriptions"):
        d._ensure_descriptions(
            all_rows,
            predicate=lambda r: "mtw:type:dispatch-control" not in issue_labels(r),
        )
    for key in sorted(set(reservations) | set(candidates)):
        issuer = key.startswith(RESERVATION_PREFIX)
        raw_owner = reservations.get(key)
        rows = candidates.get(key, [])
        row_kind = rows[0][2][2] if len(rows) == 1 else None
        issue_followup = issuer and raw_owner == f"followup:{d.scope}"
        followup = issuer and not issue_followup and (
            (isinstance(raw_owner, str) and raw_owner.startswith("followup:"))
            or (raw_owner is None and row_kind == "FOLLOWUP")
        )
        agent = raw_owner.removeprefix("followup:") if ((followup or issue_followup) and isinstance(raw_owner, str)) else raw_owner
        nonce = key.split(".", 1)[1]
        marker = ("MTW_FOLLOWUP " if followup else "MTW_ISSUE " if issuer else "MTW_FINDING ") + nonce
        known = [r for r in all_rows if marker in (r.get("description") or "").splitlines()]
        allowed = verify_ids if followup else d.issue_origin_ids if issuer else d.qa_origin_ids | d.test_origin_ids

        def unresolved(key=key):
            d._block(d.control_id, "intake_uncertain")
            d._notify_system_block(d.control_id, "intake_uncertain",
                                   details=[f"请核对 {key}"] if re.fullmatch(r"mtw_\w+\.[a-f0-9]{32}", key) else [])

        if key in reservations:
            if (len(known) != 1 or known[0].get("creator_type") != "agent"
                    or known[0].get("creator_id") not in allowed
                    or (agent != d.scope if (issuer and not followup) else known[0].get("creator_id") != agent)):
                if issuer and not followup and agent == d.scope and any(not d._agent_idle(uid) for uid in allowed):
                    continue
                if (followup or not issuer) and agent in allowed and not d._agent_idle(agent):
                    continue
                unresolved()
                continue
            if (not d._agent_idle(known[0]["creator_id"]) or d._check_control_safe_for_write()
                    or d._maintenance or d._control_meta.get(key) != raw_owner):
                continue
            d._delete_meta(d.control_id, key)
            d._note("intake_reconciled", issue=known[0]["id"])
        if not rows:
            continue
        if len(rows) != 1:
            unresolved()
            continue
        row, body, match = rows[0]
        creator = row.get("creator_id")
        if creator not in allowed or d._is_dev_lane_issue(row):
            continue
        created = parse_iso(row.get("created_at"))
        if not created or (key not in reservations and (d.io.now() - created).total_seconds() < 300):
            continue
        title = row.get("title") or ""
        kind = re.match(r"mtw:\[(bug|feature|refactor|opt|testcase|catalog|explore)\] .+", title)
        if not kind or body != marked_body(body[:match.start()], match[1], d.scope, title):
            unresolved()
            continue
        source = (VERIFY_BUG_SOURCE_LABEL if followup else
                  ISSUE_BUG_SOURCE_LABEL if issuer else
                  (QA_BUG_SOURCE_LABEL if creator in d.qa_origin_ids else TEST_BUG_SOURCE_LABEL))
        label = "mtw:type:" + ({"opt": "optimization", "refactor": "optimization"}.get(kind[1], kind[1]))
        expected = ["mtw:attempt:0", label, source]
        meta = issue_meta(row)
        expected_status = "backlog" if (issuer and not followup) else "todo"
        if (row["status"] != expected_status or row.get("blocked_count")
                or row.get("assignee_id") or not issue_labels(row) <= set(expected)
                or meta not in ({}, {"mtw_native_scope": d.scope})
                or (not (issuer and not followup) and kind[1] in ("feature", "explore"))
                or (source in (TEST_BUG_SOURCE_LABEL, VERIFY_BUG_SOURCE_LABEL) and kind[1] != "bug")):
            unresolved()
            continue
        if not d._agent_idle(creator) or d._issue_runs(row["id"]):
            continue
        labels = issue_labels(row)
        for name in [None, *expected]:
            if (not name and meta) or name in labels:
                continue
            current = d._get_issue(row["id"])
            if not _unchanged_intake(row, current, labels, meta) or d._check_control_safe_for_write() or d._maintenance:
                break
            if name:
                d._add_label(row["id"], name)
                labels.add(name)
            else:
                meta = {"mtw_native_scope": d.scope}
                d._set_meta(row["id"], "mtw_native_scope", d.scope)
        else:
            # Only the final platform read-back can enter this pass's normal queue.
            fresh = d._get_issue(row["id"])
            if _unchanged_intake(row, fresh, labels, meta):
                row.update(fresh)
