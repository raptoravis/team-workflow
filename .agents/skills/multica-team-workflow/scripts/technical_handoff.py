"""Reconcile technical stops without approving a change, writing Git or posting a comment."""

import json
import re
import subprocess
from urllib.parse import quote

from dispatch_recovery import issue_labels, issue_meta, parse_json_str
from intake_handoff import parse_intake_receipt, parse_intake_requests
from issue_workspace import workspace_names
from native_contract import (BOT_PAUSE_PREFIX, CATALOG_LABEL, INTAKE_STAGE, MERGE_SLOT_KEY, POLICY, TESTCASE_LABEL,
                             RUN_TERMINAL, issuebot_source_valid, parse_candidate, parse_ticket, valid_sha)

NEED_HUMAN_LABEL = "mtw:need-human"
WAIT = "mtw_testcase_dependencies"
RESUMED = "mtw_delivery_resumed"
INTENT = "mtw_technical_resume_intent"
DELIVER = "mtw:verify:deliver"
# A human who already owns the decision records it once, in the thread, and Dispatch applies it. The
# marker names the stage and the exact candidate tree, so it cannot approve a later or different change.
DECISION = "mtw_decision_resumed"
DECISION_STAGES = frozenset({"mtw:review:pending", "mtw:verify:stage-1"})
RESUME_MARKER = "MTW_RESUME "
PROTECTED = frozenset({
    "mtw_human_action", "mtw_qa_action", "mtw_qa_repair", "mtw_rsi_project_repair",
    "mtw_merge_request", "mtw_merged", "mtw_pr", "mtw_published", "mtw_pending_manual_merge",
    "mtw_native_wait", "mtw_native_deploy_wait", "mtw_pending_human_notice",
})


def compact(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _bug(d, parent, ref):
    if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", ref):
        return None
    row = d._get_issue(ref)
    if (ref not in (row.get("id"), row.get("identifier")) or row["id"] == parent["id"]
            or "mtw:type:bug" not in issue_labels(row)
            or not issuebot_source_valid(row, d.issue_origin_ids, d.scope, d.project)
            or row.get("workspace_id", d.workspace) != d.workspace):
        return None
    return row


def dependencies(d, item, requests, receipt, ticket):
    """Only a complete, ticket-bound set of scoped product bugs can defer a testcase."""
    reqs = parse_intake_requests(requests)
    if not reqs or reqs.get("source") != "testcasebot" or any(x["kind"] != "bug" for x in reqs["items"]):
        return None
    expected = {x["id"] for x in reqs["items"]}
    data = parse_intake_receipt(receipt, expected_ticket=ticket, expected_ids=expected)
    if not data or len(data["results"]) != len(expected):
        return None
    ids = set()
    for result in data["results"]:
        if result["status"] not in ("created", "duplicate"):
            return None
        bug = _bug(d, item, result["issue_id"])
        if not bug or result.get("identifier") not in (None, bug["identifier"]):
            return None
        ids.add(bug["id"])
    return compact(dict(ticket=ticket, bugs=sorted(ids)))


def ready(d, item):
    """Re-read dependencies at dispatch, including after a restart or a reopened bug."""
    meta = issue_meta(item)
    if WAIT not in meta:
        return True
    record = parse_json_str(meta[WAIT])
    if not isinstance(record, dict) or not record.get("ticket") or not isinstance(record.get("bugs"), list):
        return False
    if record["ticket"] != meta.get("mtw_ticket"):
        # A later ticket may itself have been rejected. A malformed record
        # on the original post-intake handoff must never bypass its wait.
        claim = parse_json_str(meta.get("mtw_native_claim"))
        return (isinstance(claim, dict) and claim.get("role") != "issue"
                and claim.get("ticket") == meta.get("mtw_ticket"))
    if not record["bugs"] or record["ticket"] != meta.get("mtw_consumed"):
        return False
    for ref in record["bugs"]:
        bug = _bug(d, item, ref)
        if (not bug or bug["id"] != ref or bug.get("status") != "done" or bug.get("blocked_count")
                or NEED_HUMAN_LABEL in issue_labels(bug) or bug.get("duplicate_of")):
            return False
    return True


def _delivery(d, item, claim):
    """Match the final local receipt to the exact tested tree and GitHub branch."""
    from native_verify import parse_tested
    m = issue_meta(item)
    ticket = claim["ticket"]
    tested = parse_tested(m.get("mtw_tested"), allow_skip_review=CATALOG_LABEL in issue_labels(item))
    parts = str(m.get("mtw_delivery", "")).split(":")
    if (m.get("mtw_ticket") != ticket or claim.get("state") != "assigned"
            or not tested or not tested["candidate"]["tree"] or claim.get("input") != tested["raw"]
            or m.get("mtw_reviewed") != tested["review_chain"] or m.get("mtw_review_input") != tested["review_chain"]
            or tested["candidate"]["raw"] != m.get("mtw_candidate")
            or len(parts) != 3 or parts[:2] != [ticket, tested["verify_ticket"]] or not valid_sha(parts[2])
            or m.get("mtw_result") != ticket + ":retry"
            or PROTECTED.intersection(m) or m.get("mtw_pr_request")):
        return None
    ws = parse_json_str(m.get("mtw_issue_workspace"))
    if not isinstance(ws, dict) or ws.get("scope") != d.scope or ws.get("state") != "ready":
        return None
    name = workspace_names(item, ws)["remote"]
    sha, cand = parts[2], tested["candidate"]
    ref = d._read_github("api", f"repos/{d.repo}/git/ref/heads/{quote(name, safe='')}")
    if (not isinstance(ref, dict) or ref.get("ref") != "refs/heads/" + name
            or (ref.get("object") or {}).get("sha") != sha):
        return None
    commit = d._gh_commit(sha)
    parents = [cand["head"]] + ([] if cand["merge"] == "-" else [cand["merge"]])
    if (commit.get("sha") != sha or (commit.get("tree") or {}).get("sha") != cand["tree"]
            or [p.get("sha") for p in commit["parents"]] != parents):
        return None
    prs = d._read_github("pr", "list", "--repo", d.repo, "--base", d.branch, "--head", name,
                         "--state", "all", "--json", "number,state,baseRefName,headRefName,headRefOid,isCrossRepository")
    if not isinstance(prs, list) or len(prs) > 1:
        return None
    if prs:
        pr = prs[0]
        if (pr.get("isCrossRepository") is not False or pr.get("baseRefName") != d.branch
                or pr.get("headRefName") != name or pr.get("headRefOid") != sha
                or pr.get("state") not in ("OPEN", "MERGED")):
            return None
    return sha


def delivery_resume(d, item, claim):
    if claim.get("role") != "verify" or claim.get("stage") != DELIVER:
        return None
    try:
        sha = _delivery(d, item, claim)
        return sha if sha and issue_meta(item).get(RESUMED) != sha else None
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, subprocess.SubprocessError):
        # Failed reads never prove that a PR is absent.
        return None


def _legacy_dependencies(d, item, claim, comments):
    # Older handoffs deleted the structured receipt but preserved the original
    # draft IDs in the claim. Only accept the exact machine receipt of that Run.
    reqs = parse_intake_requests(claim.get("input"))
    if (not reqs or not reqs.get("ticket") or reqs["ticket"] != claim.get("previous_ticket")
            or (parse_ticket(reqs["ticket"]) or {}).get("role") != "testcase"
            or issue_meta(item).get("mtw_next") != f"{reqs['ticket']}|{INTAKE_STAGE}|{claim['input']}"):
        return None
    header = "【Issuebot 统一提单回执】"
    matches = [c["content"].splitlines() for c in comments if c.get("author_type") == "agent"
               and c.get("author_id") == claim["agent"] and c.get("source_task_id") == claim["run_id"]
               and c.get("issue_id") == item["id"] and not c.get("parent_id")
               and (c.get("content") or "").startswith(header)]
    if len(matches) != 1 or matches[0][0] != header:
        return None
    results = []
    for line in matches[0][1:]:
        match = re.fullmatch(r"- `([0-9a-f]{12})`: created → `([A-Z][A-Z0-9]*-[1-9][0-9]*)`", line)
        if not match:
            return None
        results.append(dict(draft_id=match[1], status="created", issue_id=match[2]))
    return dependencies(d, item, reqs, dict(version=1, ticket=claim["ticket"], results=results), claim["ticket"])


def decision_allowed(meta, ticket):
    """The owner can settle a business question, never a separate authorization or technical hold."""
    return (("mtw_human_action" not in meta or meta["mtw_human_action"] == ticket + ":decision")
            and not (PROTECTED - {"mtw_human_action", "mtw_pending_human_notice"}).intersection(meta)
            and not {"mtw_delivery", "mtw_pr_request", "mtw_rsi_pending"}.intersection(meta))


def _decision_shape(m, item, stages):
    """A review or first-stage verify node that stopped for a person, with nothing else holding the issue."""
    return (len(stages) == 1 and stages <= DECISION_STAGES and item.get("status") in ("blocked", "in_review")
            and m.get("mtw_result") == m["mtw_ticket"] + ":human" and bool(parse_candidate(m.get("mtw_candidate")))
            and decision_allowed(m, m["mtw_ticket"]))


def _kind(d, item):
    names, m = issue_labels(item), issue_meta(item)
    if (NEED_HUMAN_LABEL not in names or names & d.excluded_labels or "mtw:regression" in names
            or m.get("mtw_native_scope") != d.scope or item.get("blocked_count") or item.get("duplicate_of")
            or "mtw_pending_human_notice" in m or m.get("mtw_native_handoff") or m.get("mtw_pr_request")
            or (item.get("assignee_id") and item.get("assignee_type") != "member")
            or not isinstance(m.get("mtw_ticket"), str) or not m["mtw_ticket"] or m["mtw_ticket"] != m.get("mtw_consumed")):
        return None
    stages = names.intersection(POLICY["stage_roles"])
    tech_owned = item.get("assignee_id") in (None, d.tech_lead)
    if _decision_shape(m, item, stages) and (
            tech_owned or item.get("assignee_id") == d._human_assignee(item)):
        return DECISION
    if not tech_owned or PROTECTED.intersection(m):
        return None
    if stages == {DELIVER} and item.get("status") in ("in_review", "blocked"):
        reason = parse_json_str(m.get("mtw_human_recovery"))
        if (isinstance(reason, dict) and reason.get("ticket") == m["mtw_ticket"]
                and reason.get("consume") is True and m.get("mtw_native_retry_run")
                and reason.get("reason") == "infrastructure_retry_exhausted:" + m["mtw_native_retry_run"]
                and m.get("mtw_result") == m["mtw_ticket"] + ":retry"):
            return RESUMED
    if TESTCASE_LABEL in names and d.test_publish == "allow" and not ({"mtw_tested", "mtw_delivery"} & m.keys()):
        if not stages and item.get("status") in ("todo", "blocked") and not m.get("mtw_candidate"):
            return WAIT
    return None


def _decision(item, comments, stage, tree, since):
    """The newest root comment by a person, if it is a resume marker for exactly this stage and tree."""
    from general_quality import time_of
    roots = [c for c in comments if isinstance(c, dict) and c.get("author_type") in ("member", "user")
             and not c.get("parent_id") and not c.get("source_task_id") and c.get("issue_id", item["id"]) == item["id"]
             and (c.get("content") or "").strip() and time_of(c["created_at"]) >= time_of(since)]
    if not roots:
        return None
    latest = max(roots, key=lambda c: time_of(c["created_at"]))
    if (latest.get("deleted_at") or latest.get("content_truncated") or not latest.get("author_id")
            or not isinstance(latest.get("id"), str) or not latest["id"]
            or sum(time_of(c["created_at"]) == time_of(latest["created_at"]) for c in roots) != 1):
        return None
    lines = [line.strip() for line in latest["content"].splitlines()]
    return latest if f"{RESUME_MARKER}{stage} {tree}" in lines else None


def _decision_plan(d, state, item, claim):
    """Resume a stage the owner has explicitly cleared. The same unblock proof as the admin command applies."""
    from general_control import digest, unblock_plan
    m, t, stage = issue_meta(item), issue_meta(item)["mtw_ticket"], claim.get("stage")
    candidate = parse_candidate(m.get("mtw_candidate"))
    if (claim.get("ticket") != t or not claim.get("run_id") or not claim.get("agent")
            or stage not in DECISION_STAGES or stage not in issue_labels(item) or not candidate or not candidate["tree"]
            or m.get("mtw_result") != t + ":human"
            or (not item.get("assignee_id") and (m.get(INTENT) != t or item["status"] != "in_review"))
            or (item.get("assignee_id") and item["assignee_id"] not in (d.tech_lead, d._human_assignee(item)))
            or d._control_meta.get(BOT_PAUSE_PREFIX + claim["agent"])):
        return None
    history = d._issue_runs(item["id"])
    if (not history or any(r.get("workspace_id") != d.workspace or r.get("issue_id") != item["id"] for r in history)):
        return None
    from engineering_runs import handoff_run
    try:
        run, _ = handoff_run(d.io.cli, item, claim, history, allow_questions=True)
    except (ValueError, KeyError, TypeError):
        return None
    if run["id"] != claim["run_id"] or run["status"] != "completed" or not run.get("completed_at"):
        return None
    links = d.io.cli("issue", "pull-requests", item["id"])
    if links.get("pull_requests") != [] or links.get("auto_complete", {}).get("pull_request_ids"):
        return None
    comments = d.io.cli("issue", "comment", "list", item["id"], "--since", run["completed_at"])
    decision = _decision(item, comments, stage, candidate["tree"], run["completed_at"]) if isinstance(comments, list) else None
    if not decision:
        return None
    try:
        plan = unblock_plan(state, d.io.cli, item, d.dispatcher_id, decision["id"])
    except ValueError:
        return None  # Not the owner or creator, wrong stage, or another guard of the admin path failed.
    if (plan.get("run") != run["id"] or plan.get("stage") != stage
            or ("revision" in decision and plan.get("evidence_revision") != digest([decision["revision"], decision["content"]]))):
        return None
    value = f"{t}|{decision['id']}"
    if not item.get("assignee_id") and m.get(DECISION) != value:
        return None
    if INTENT in m:
        # The owner may replace a withdrawn decision before unassignment. Once
        # unassigned, only the recorded decision may finish that same release.
        if m[INTENT] != t:
            return None
    elif str(m.get(DECISION, "")).startswith(t + "|"):
        return None
    return DECISION, value


def automatic_plan(d, state, item):
    """Admit only a proven technical stop. Reuse the workflow's ticket, origin and live-rule checks."""
    from general_control import unblock_plan
    from general_quality import time_of
    kind = _kind(d, item)
    if not kind:
        return None
    m = issue_meta(item)
    claim = parse_json_str(m.get("mtw_native_claim"))
    if not isinstance(claim, dict) or claim.get("state") != "assigned":
        return None
    if kind == DECISION:
        return _decision_plan(d, state, item, claim)
    t = m["mtw_ticket"]
    if (claim.get("ticket") != t or not claim.get("run_id") or not claim.get("agent")
            or not issuebot_source_valid(item, d.issue_origin_ids, d.scope, d.project)
            or not (m.get("mtw_next") or "").endswith("|" + str(claim.get("input")))
            or (kind == RESUMED and (m["mtw_native_retry_run"] != claim["run_id"]
                                    or int(m.get("mtw_native_retries", "0")) < POLICY["infrastructure_retry_budget"]))
            or (kind == WAIT and (claim.get("role") != "issue" or claim.get("stage") != INTAKE_STAGE
                                  or claim["agent"] not in d.issue_origin_ids
                                  or m.get("mtw_result") != t + ":done"))
            or d._control_meta.get(BOT_PAUSE_PREFIX + claim["agent"])):
        return None
    plan = unblock_plan(state, d.io.cli, item, d.dispatcher_id, None)
    history = d._issue_runs(item["id"])
    if (not history or {r["id"] for r in history} != set(claim["prior_run_ids"]) | {claim["run_id"]}
            or any(r.get("workspace_id") != d.workspace or r.get("issue_id") != item["id"] for r in history)):
        return None
    run = max(history, key=lambda r: time_of(r["created_at"]))
    if run["id"] != plan["run"] or run["status"] != "completed" or not run.get("completed_at"):
        return None
    links = d.io.cli("issue", "pull-requests", item["id"])
    if links.get("pull_requests") != [] or links.get("auto_complete", {}).get("pull_request_ids"):
        return None
    comments = d.io.cli("issue", "comment", "list", item["id"], "--since", run["created_at"])
    if not isinstance(comments, list) or any(c.get("author_type") != "agent"
            and time_of(c["created_at"]) >= time_of(run["created_at"]) for c in comments):
        return None
    if kind == RESUMED:
        value = _delivery(d, item, claim)
    else:
        value = _legacy_dependencies(d, item, claim, comments)
    if not value:
        return None
    if INTENT in m:
        if m[INTENT] != t or m.get(kind, value) != value:
            return None
    elif kind in m or item.get("assignee_id") != d.tech_lead:
        return None
    return kind, value


def reconcile(d, items):
    """Replace one confirmed release in the pass inventory. Return True only when ready for admission."""
    import multica_api
    from project_rsi import control
    if (not d.runtime_home or not d.require_live_trigger or d.mode != "dev" or d.dry_run
            or d._maintenance or d._intake_closed() or d.writes + 6 > d.write_limit):
        return
    state = None
    for index, row in enumerate(items):
        try:
            if not _kind(d, row):
                continue
            if state is None:
                state = multica_api.load(d.runtime_home / "native.json")
                if (dict(state["embedded"], workflow_version=state["workflow_version"]) != d.config
                        or state["control_issue"] != d.control_id):
                    return
            iid = row["id"]
            item = d._get_issue(iid)
            if item.get("id") != iid or issue_meta(row) != issue_meta(item):
                continue
            action = automatic_plan(d, state, item)
            if not action:
                continue
            key, value = action
            approved_history = None
            if key == DECISION:
                from engineering_runs import handoff_run
                history = d._issue_runs(iid)
                origin, _ = handoff_run(d.io.cli, item, parse_json_str(issue_meta(item)["mtw_native_claim"]), history,
                                        allow_questions=True)
                approved_history = {r["id"] for r in history}
            def current(expected, owner):
                with multica_api.uncached_reads():
                    meta, held = control(state, d.io.cli, d.io.now())
                    if approved_history is not None:
                        history = d._issue_runs(iid)
                        if ({r["id"] for r in history} != approved_history
                                or any(r.get("status") not in RUN_TERMINAL for r in history)):
                            return False
                    return (not held and not meta.get(MERGE_SLOT_KEY) and not d._check_control_safe_for_write()
                            and not d._maintenance and not d._issue_runs(iid, active=True)
                            and d._handoff_current(expected, expected["status"], owner))

            owner = item.get("assignee_id")
            expected = dict(item, metadata=dict(issue_meta(item)))
            with multica_api.uncached_reads():
                if d._get_issue(iid)["revision"] != item["revision"]:
                    continue
            if not current(expected, owner):
                continue
            # A lost acknowledgement leaves the human label in place. The next
            # pass must independently reconstruct the same proof before resuming.
            for field, data in ((INTENT, issue_meta(item)["mtw_ticket"]), (key, value)):
                if expected["metadata"].get(field) != data:
                    d._set_meta(iid, field, data)
                    expected["metadata"][field] = data
                    if not current(expected, owner):
                        return
            if expected["status"] == "blocked":
                resume = "in_review" if key in (RESUMED, DECISION) else "todo"
                d._set_status(iid, resume)
                expected = dict(expected, status=resume)
                if not current(expected, owner):
                    return
            if key == DECISION:
                # An edit or withdrawal can arrive while the guarded writes are in flight.
                stage = parse_json_str(issue_meta(item)["mtw_native_claim"])["stage"]
                tree = parse_candidate(issue_meta(item)["mtw_candidate"])["tree"]
                comments = d.io.cli("issue", "comment", "list", iid, "--since", origin["completed_at"])
                latest = _decision(item, comments, stage, tree, origin["completed_at"]) if isinstance(comments, list) else None
                if not latest or value != f"{issue_meta(item)['mtw_ticket']}|{latest['id']}":
                    return
            if owner:
                d._assign(iid, unassign=True)
            if not current(expected, None):
                return
            d._remove_label(iid, NEED_HUMAN_LABEL)
            final = d._get_issue(iid)
            if (NEED_HUMAN_LABEL in issue_labels(final) or final.get("assignee_id")
                    or final.get("status") != expected["status"] or issue_meta(final) != issue_meta(expected)):
                d._note("technical_resume_unconfirmed", issue=item["identifier"])
                return
            ready = d._delete_meta(iid, INTENT)
            expected["metadata"].pop(INTENT)
            if (ready.get("status") != expected["status"] or ready.get("assignee_id")
                    or issue_labels(ready) != issue_labels(item) - {NEED_HUMAN_LABEL}
                    or issue_meta(ready) != expected["metadata"]):
                d._note("technical_resume_unconfirmed", issue=item["identifier"])
                return
            # Feed only the confirmed readback to the normal admission checks this pass.
            items[index] = ready
            d._note("technical_resume", issue=item["identifier"], evidence=key)
            return True
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, AttributeError, subprocess.SubprocessError):
            d._note("technical_resume_deferred", issue=row.get("identifier"))
            if d.writes + 6 > d.write_limit:
                return
