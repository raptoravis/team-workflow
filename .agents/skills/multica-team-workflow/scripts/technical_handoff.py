"""Reconcile technical stops without approving a change, writing Git or posting a comment."""

import json
import re
import subprocess
from urllib.parse import quote

from dispatch_recovery import issue_labels, issue_meta, parse_json_str
from intake_handoff import parse_intake_receipt, parse_intake_requests
from issue_workspace import workspace_names
from native_contract import (BOT_PAUSE_PREFIX, CATALOG_LABEL, INTAKE_STAGE, ISSUEBOT_TYPES, MERGE_SLOT_KEY,
                             POLICY, TESTCASE_LABEL, RUN_TERMINAL, issuebot_source_valid, parse_candidate,
                             parse_ticket, valid_sha)

NEED_HUMAN_LABEL = "mtw:need-human"
WAIT = "mtw_testcase_dependencies"
RESUMED = "mtw_delivery_resumed"
INTENT = "mtw_technical_resume_intent"
DELIVER = "mtw:verify:deliver"
# A human who already owns the decision records it once, in the thread, and Dispatch applies it. The
# marker binds the candidate tree, or the exact originating Run before a candidate exists.
DECISION = "mtw_decision_resumed"
DECISION_STAGES = frozenset({"mtw:review:pending", "mtw:verify:stage-1"})
PRE_CANDIDATE_ROLES = {"dev": ISSUEBOT_TYPES - {TESTCASE_LABEL, CATALOG_LABEL},
                       "testcase": {TESTCASE_LABEL}, "scan": {CATALOG_LABEL}}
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


def decision_target(meta, claim):
    """One binding for both the notice and the dispatcher. Never infer a pre-candidate decision."""
    ticket = meta.get("mtw_ticket")
    if (not isinstance(claim, dict) or not isinstance(ticket, str) or not ticket
            or claim.get("ticket") != ticket or meta.get("mtw_result") != ticket + ":human"
            or not decision_allowed(meta, ticket)):
        return None
    stage, role = claim.get("stage"), claim.get("role")
    if isinstance(stage, str) and stage in DECISION_STAGES:
        candidate = parse_candidate(meta.get("mtw_candidate"))
        preflight = parse_json_str(meta.get("mtw_native_preflight"))
        if (isinstance(preflight, dict) and preflight.get("ticket") == ticket
                and preflight.get("status") == "blocked" and not meta.get("mtw_human_action")):
            return None
        if candidate and candidate["tree"] and POLICY["stage_roles"][stage] == role:
            return stage, candidate["tree"]
    run = claim.get("run_id")
    if (stage is None and isinstance(role, str) and role in PRE_CANDIDATE_ROLES and not claim.get("input")
            and meta.get("mtw_human_action") == ticket + ":decision"
            and isinstance(run, str) and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", run, re.I)
            and not {"mtw_candidate", "mtw_review_input", "mtw_reviewed", "mtw_tested", "mtw_remote",
                     "mtw_ci_origin", "mtw_intake_requests", "mtw_intake_receipt", "mtw_intake_after", WAIT}.intersection(meta)):
        return role, run
    return None


def _decision_shape(m, item, stages):
    target = decision_target(m, parse_json_str(m.get("mtw_native_claim")))
    if not target:
        return False
    role_or_stage = target[0]
    if role_or_stage in DECISION_STAGES:
        return stages == {role_or_stage} and item.get("status") in ("blocked", "in_review")
    types = {name for name in issue_labels(item) if name.startswith("mtw:type:")}
    return (not stages and item.get("status") in ("blocked", "todo")
            and len(types) == 1 and types <= PRE_CANDIDATE_ROLES[role_or_stage])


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


def _decision(item, comments, target, since):
    """Only the latest human root can release this particular hold."""
    from general_quality import time_of
    if not isinstance(comments, list):
        return None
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
    lines = [line.strip() for line in latest["content"].splitlines() if line.strip()]
    markers = [line for line in lines if line.startswith(RESUME_MARKER)]
    if target[0] in PRE_CANDIDATE_ROLES and len(lines) < 2:
        return None  # A bare Run identifier does not answer the business question.
    return latest if markers == [RESUME_MARKER + " ".join(target)] else None


def _decision_plan(d, state, item, claim, proof):
    """Resume a stage the owner has explicitly cleared. The same unblock proof as the admin command applies."""
    from general_control import digest, unblock_plan
    m, t, stage = issue_meta(item), issue_meta(item)["mtw_ticket"], claim.get("stage")
    target = decision_target(m, claim)
    resume = "in_review" if stage else "todo"
    if (claim.get("ticket") != t or not claim.get("run_id") or not claim.get("agent")
            or not target or (not item.get("assignee_id") and (m.get(INTENT) != t or item["status"] != resume))
            or (item.get("assignee_id") and item["assignee_id"] not in (d.tech_lead, d._human_assignee(item)))
            or BOT_PAUSE_PREFIX + claim["agent"] in d._control_meta):
        return None
    if stage is None:
        if ((claim["role"] == "scan" and d.scan_publish not in ("allow", "split"))
                or (claim["role"] == "testcase" and d.test_publish != "allow")):
            return None
        if "mtw_issue_workspace" in m:
            ws = parse_json_str(m["mtw_issue_workspace"])
            if (not isinstance(ws, dict) or ws.get("issue") != item["id"]
                    or ws.get("scope") != d.scope or ws.get("state") != "ready"):
                return None
    history = d._issue_runs(item["id"])
    if (not history or any(r.get("workspace_id") != d.workspace or r.get("issue_id") != item["id"] for r in history)):
        return None
    origin = next((r for r in history if r.get("id") == claim["run_id"]), None)
    if (not origin or origin.get("status") != "completed" or origin.get("agent_id") != claim["agent"]
            or not origin.get("completed_at") or any(r.get("status") not in RUN_TERMINAL for r in history)):
        return None
    since = origin["completed_at"]
    comments = d.io.cli("issue", "comment", "list", item["id"], "--since", since)
    decision = _decision(item, comments, target, since)
    if not decision:
        return None  # No need to inspect PRs or comment Run transcripts on routine waiting passes.
    from engineering_runs import handoff_run
    try:
        run, _ = handoff_run(d.io.cli, item, claim, history, allow_questions=True)
    except (ValueError, KeyError, TypeError):
        return None
    links = d.io.cli("issue", "pull-requests", item["id"])
    if links.get("pull_requests") != [] or links.get("auto_complete", {}).get("pull_request_ids"):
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
    if proof is not None:
        proof.update(history=_history_binding(history), target=target, since=since, resume=resume,
                     agent=claim["agent"], comment=_comment_binding(decision))
    return DECISION, value


def automatic_plan(d, state, item, *, decision_proof=None):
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
        return _decision_plan(d, state, item, claim, decision_proof)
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


def _history_binding(history):
    return sorted(tuple(r.get(k) for k in ("id", "status", "agent_id", "workspace_id", "issue_id",
                                          "trigger_comment_id", "created_at", "completed_at")) for r in history)


def _comment_binding(comment):
    return tuple(comment.get(k) for k in ("id", "revision", "content", "author_id", "author_type", "created_at"))


def _decision_current(d, item, proof):
    comments = d.io.cli("issue", "comment", "list", item["id"], "--since", proof["since"])
    latest = _decision(item, comments, proof["target"], proof["since"])
    return bool(latest and _comment_binding(latest) == proof["comment"])


def _release_current(d, state, expected, owner, proof):
    """Take a new, independent snapshot on each side of every release write."""
    import multica_api
    from project_rsi import control
    iid = expected["id"]
    jobs = dict(control=lambda: control(state, d.io.cli, d.io.now()),
                active=lambda: d._issue_runs(iid, active=True))
    if proof:
        jobs["history"] = lambda: d._issue_runs(iid)
    with multica_api.uncached_reads():
        if multica_api.is_real_cli(getattr(d.io, "_cli", None)):
            observed = multica_api.parallel_reads(jobs)
        else:
            observed = {name: read() for name, read in jobs.items()}
        meta, held = observed["control"]
        if held or meta.get(MERGE_SLOT_KEY) or observed["active"]:
            return False
        if proof and _history_binding(observed["history"]) != proof["history"]:
            return False
        if d._check_control_safe_for_write() or d._maintenance or d._intake_closed():
            return False
        if proof and BOT_PAUSE_PREFIX + proof["agent"] in d._control_meta:
            return False
        return d._handoff_current(expected, expected["status"], owner)


def reconcile(d, items):
    """Replace one confirmed release in the pass inventory. Return True only when ready for admission."""
    import multica_api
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
            proof = {}
            action = automatic_plan(d, state, item, decision_proof=proof)
            if not action:
                continue
            key, value = action
            owner = item.get("assignee_id")
            expected = dict(item, metadata=dict(issue_meta(item)))
            with multica_api.uncached_reads():
                if d._get_issue(iid)["revision"] != item["revision"]:
                    continue
            if not _release_current(d, state, expected, owner, proof):
                continue
            # A lost acknowledgement leaves the human label in place. The next
            # pass must independently reconstruct the same proof before resuming.
            for field, data in ((INTENT, issue_meta(item)["mtw_ticket"]), (key, value)):
                if expected["metadata"].get(field) != data:
                    d._set_meta(iid, field, data)
                    expected["metadata"][field] = data
                    if not _release_current(d, state, expected, owner, proof):
                        return
            if expected["status"] == "blocked":
                resume = proof.get("resume", "in_review" if key == RESUMED else "todo")
                d._set_status(iid, resume)
                expected = dict(expected, status=resume)
                if not _release_current(d, state, expected, owner, proof):
                    return
            if proof and owner and not _decision_current(d, item, proof):
                return
            if owner:
                d._assign(iid, unassign=True)
            if not _release_current(d, state, expected, None, proof) or (proof and not _decision_current(d, item, proof)):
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
