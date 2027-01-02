"""Unified exploration / Testcasebot -> Issuebot intake handoff bridge for Multica Team Workflow.

Step 1 & worker bug-discovery intake bridge:
  - Explorebot (zero-token probes & exploration planning) stages `explore`, `catalog`,
    and `testcase` intake requests onto `mtw:intake:pending` for Issuebot to create.
  - QAbot stages structured findings (`bug`, `opt`, `testcase`, `catalog`) onto its
    `mtw:type:explore` ticket and hands off via `mtw:intake:pending`.
  - Testcasebot stages discovered product defects (`bug`) onto its `mtw:type:testcase`
    ticket and hands off via `mtw:intake:pending` (`--after review` when tests passed,
    or `--after human` when blocked by the product bug).
  - Issuebot inspects staged drafts, deduplicates against all open/closed issues,
    creates deduplicated issues via `issue_intake.create` under its own authoritative
    identity (`mtw:source:issuebot`), and records a ticket-bound `mtw_intake_receipt`
    + `TICKET:done` so Dispatchbot closes or advances the source ticket.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from os.path import commonprefix
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import dispatch_runtime
import issue_intake
import metadata_budget
import multica_api
import qa_history
import queue_drain
from execution_environment import read_requirements, requirement_marker
from worker_context import preview
from native_contract import (
    CATALOG_LABEL,
    EXPLICIT_ISSUE_PRIORITIES,
    EXPLORE_LABEL,
    FEATURE_LABEL,
    INTAKE_STAGE,
    ISSUE_BUG_SOURCE_LABEL,
    ISSUE_PRIORITY_CLI_CHOICES,
    QA_OPTIMIZATION_LABEL,
    TESTCASE_LABEL,
    issue_labels,
    ticket_actions,
    issue_meta,
    normalize_issue_priority,
    parse_candidate,
    parse_json_str,
    resolve_issue_priority,
)

DRAFT_MARKER_PREFIX = "MTW_INTAKE_DRAFT "
ALLOWED_STAGED_KINDS = ("bug", "opt", "testcase", "catalog", "explore")
QA_STAGED_KINDS = frozenset({"bug", "opt", "testcase", "catalog"})
TESTCASE_STAGED_KINDS = frozenset({"bug"})
KIND_TO_LABEL = {
    "bug": "mtw:type:bug",
    "feature": FEATURE_LABEL,
    "opt": QA_OPTIMIZATION_LABEL,
    "refactor": QA_OPTIMIZATION_LABEL,
    "testcase": TESTCASE_LABEL,
    "catalog": CATALOG_LABEL,
    "explore": EXPLORE_LABEL,
}
VALID_PRIORITIES = (*EXPLICIT_ISSUE_PRIORITIES, "P0", "P1", "P2", "P3")
STAGE_PRIORITY_CLI_CHOICES = (*EXPLICIT_ISSUE_PRIORITIES, "P0", "P1", "P2", "P3", "p0", "p1", "p2", "p3")
VALID_TEST_LAYERS = ("unit", "integration", "e2e")
VALID_AFTER = ("done", "review", "human")


def _compact_json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()[:32]


def _inventory_rows(cli, project, open_only, *, control_scope=None):
    """Scan every relevant page locally. UUIDs stay local until a candidate needs inspection."""
    fields = "id,project_id,identifier,status,status_category,title"
    if control_scope:
        # CONTROL may be closed. The creation gate needs the unique scoped
        # controller even when only open titles participate in duplicate review.
        fields += ",metadata"
    rows = multica_api.paginate_issues(
        cli, project=project, include_closed=bool(control_scope) or not open_only,
        strict_page=True, parallel_pages=True, fields=fields, sort="created_at", direction="asc",
    )
    entries = {}
    controls = []
    for row in rows:
        if (control_scope and issue_meta(row).get("mtw_dispatcher_id")
                and issue_meta(row).get("mtw_native_scope") == control_scope):
            controls.append(row["id"])
        closed = queue_drain.closed(row) if row.get("status") else False
        if open_only and closed:
            continue
        iid, number = row["id"], row.get("identifier") or row["id"]
        if not all(isinstance(s, str) and s.strip() for s in (iid, number, row.get("title"), row.get("status"))):
            raise ValueError("Incomplete issue title inventory")
        entries[iid] = (number, row["title"], closed)
    if control_scope and len(controls) != 1:
        raise ValueError("No unique CONTROL")
    return entries, controls[0] if controls else None


def _inventory_view(entries, project, open_only, known=None):
    # Changes between open states don't affect a title review. Reopens,
    # additions, edits to titles and removals always invalidate the snapshot.
    stamp = _digest([project, open_only, entries])
    result = dict(snapshot=stamp, open_only=open_only, count=len(entries))
    if known == stamp:
        return dict(result, unchanged=True)
    groups = {"open": [], "closed": []}
    for number, title, closed in entries.values():
        title = " ".join(preview(title, len(title)).splitlines())
        groups["closed" if closed else "open"].append([number, title])
    return dict(result, **{k: v for k, v in groups.items() if v})


def inventory(cli, project, *, open_only=False, known=None):
    entries, _ = _inventory_rows(cli, project, open_only)
    return _inventory_view(entries, project, open_only, known)


_NUMBER_PREFIX = re.compile(r"[A-Z][A-Z0-9]{0,31}-(?=[0-9]+\Z)")
_TITLE_PREFIX = re.compile(r"mtw:\[(?:bug|opt|feature|testcase|catalog|explore|ci-repair)\] ")


def group_titles(view):
    """Factor common prefixes out of already redacted titles. Keep the original snapshot and every row."""
    if view.get("count", 0) < 12 or view.get("unchanged"):
        return view
    groups = {}
    saved = 0
    for state in ("open", "closed"):
        for number, title in view.get(state, ()):
            code, label = _NUMBER_PREFIX.match(number), _TITLE_PREFIX.match(title)
            prefix, kind = code.group() if code else "", label.group() if label else ""
            key = state, prefix, kind
            if key not in groups:
                groups[key] = dict(state=state, id_prefix=prefix, title_prefix=kind, rows=[])
                saved -= len(_compact_json(groups[key])) + 1
            saved += len(prefix) + len(kind)
            groups[key]["rows"].append([number[len(prefix):], title[len(kind):]])
    for group in groups.values():
        rows = group["rows"]
        if len(rows) < 2:
            continue
        # Work only on the redacted view. The same two concatenations restore
        # every title, including identical titles in different issue states.
        shared = commonprefix([title for _, title in rows])
        if shared:
            group["title_prefix"] += shared
            saved += (len(rows) - 1) * len(shared)
            for row in rows:
                row[1] = row[1][len(shared):]
    if saved <= 0:
        return view
    return dict({k: v for k, v in view.items() if k not in ("open", "closed")}, groups=list(groups.values()))


def normalize_kind(kind: str) -> str:
    normalized = (kind or "").strip().lower()
    if normalized == "refactor":
        return "opt"
    if normalized == "test":
        return "testcase"
    if normalized not in ALLOWED_STAGED_KINDS:
        raise ValueError(f"Unsupported intake kind: {kind!r}")
    return normalized


def parse_intake_requests(raw: Any) -> dict[str, Any] | None:
    """Validate mtw_intake_requests metadata payload."""
    data = parse_json_str(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return None
    is_explorebot = data.get("source") == "explorebot"
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            return None
        did = entry.get("id")
        kind = entry.get("kind")
        title = entry.get("title")
        if (
            not isinstance(did, str) or not did.strip() or did in seen
            or kind not in ALLOWED_STAGED_KINDS
            or not isinstance(title, str) or not title.strip()
        ):
            return None
        for key in ("feature_id", "path_id"):
            if key in entry and (not isinstance(entry[key], str)
                                 or not entry[key].strip() or entry[key] != entry[key].strip()):
                return None
        if "path_id" in entry and (kind != "explore" or "feature_id" not in entry):
            return None
        cid = entry.get("comment_id")
        if cid and (not isinstance(cid, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,79}", cid)):
            return None
        raw_body = entry.get("body")
        if raw_body is not None:
            if not isinstance(raw_body, str) or not raw_body.strip():
                return None
            try:
                read_requirements({"description": raw_body})
            except ValueError:
                return None
        if not is_explorebot and not entry.get("comment_id") and not raw_body:
            return None
        seen.add(did)
    return data


def parse_intake_receipt(raw: Any, *, expected_ticket: str | None = None, expected_ids: set[str] | None = None) -> dict[str, Any] | None:
    """Validate mtw_intake_receipt metadata payload written by Issuebot."""
    data = parse_json_str(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    ticket = data.get("ticket")
    if not isinstance(ticket, str) or not ticket.strip():
        return None
    if expected_ticket is not None and ticket != expected_ticket:
        return None
    results = data.get("results")
    if not isinstance(results, list):
        return None
    seen: set[str] = set()
    normalized_results: list[dict[str, Any]] = []
    for row in results:
        if not isinstance(row, dict):
            return None
        did = row.get("draft_id")
        if (not isinstance(did, str) or not did.strip()) and isinstance(row.get("id"), str) and row["id"].strip():
            did = row["id"].strip()
            row = {**row, "draft_id": did}
        if not isinstance(did, str) or not did.strip() or did in seen:
            return None
        status = row.get("status")
        if status not in ("created", "duplicate", "draining", "skipped"):
            return None
        if status in ("created", "duplicate") and not (isinstance(row.get("issue_id"), str) and row["issue_id"].strip()):
            return None
        seen.add(did)
        normalized_results.append(row)
    if expected_ids is not None and expected_ids != seen:
        return None
    return {**data, "results": normalized_results}


def _check_control_open(cli, control_id: str, project: str, scope: str, *, followup_issue: str | None = None) -> None:
    queue_drain.check_intake_control(cli, control_id, project, scope, followup_issue=followup_issue, check_holds=True)


def _verify_staging_owner(
    cli, issue_id: str, *, project: str, scope: str, ticket: str, agent: str, issue: dict[str, Any] | None = None
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str], str]:
    item, meta, claim, _, run = dispatch_runtime.verify_worker_claim(
        cli, issue_id, ticket=ticket, roles=("qa", "testcase"), agent=agent, project=project, scope=scope,
        forbid_result=True, forbid_intake_stage=True, require_testcase_label=True, issue=issue,
        error_message="Worker exploration/testcase ticket or ownership mismatch",
    )
    if ticket_actions(meta, ticket):
        raise ValueError("Current ticket already has a human request")
    return item, dict(claim, run_id=run), meta, claim["role"]


def _verify_issuebot_owner(
    cli, issue_id: str, *, project: str, scope: str, ticket: Any = dispatch_runtime._UNSET, agent: str,
    issue: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    item, meta, claim, _, run = dispatch_runtime.verify_worker_claim(
        cli, issue_id, ticket=ticket, roles=("issue",), agent=agent, project=project, scope=scope,
        stage=INTAKE_STAGE, forbid_result=True, issue=issue,
        error_message="Issuebot intake handoff ticket or ownership mismatch",
    )
    if ticket_actions(meta, claim["ticket"]):
        raise ValueError("Current ticket already has a human request")
    if "input" in claim and claim["input"] != meta.get("mtw_intake_requests"):
        raise ValueError("Staged requests changed after Issuebot assignment")
    return item, dict(claim, run_id=run), meta


def _write_intake_field(cli, iid, claim, key, value):
    """Use the returned metadata map, falling back to a live read on uncertain delivery."""
    try:
        reply = cli("issue", "metadata", "set", iid, "--key", key, "--type", "string", "--value", value)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        if (not isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError))
                and not multica_api.is_transient_transport_error(exc)):
            raise
        reply = None
    if isinstance(reply, dict):
        fields = reply.get("metadata", reply)
        if (isinstance(fields, dict) and fields.get(key) == value and fields.get("mtw_ticket") == claim["ticket"]
                and fields.get("mtw_consumed") != claim["ticket"]):
            return
    with multica_api.uncached_reads():
        _, current, _, _, _ = dispatch_runtime.verify_worker_claim(
            cli, iid, ticket=claim["ticket"], roles=(claim["role"],), agent=claim["agent"],
            expected_run_id=claim["run_id"], forbid_result=key != "mtw_result")
    if current.get(key) != value:
        raise RuntimeError(f"Intake write not confirmed for {key}")


def stage_finding(
    cli,
    *,
    project: str,
    scope: str,
    issue_id: str,
    ticket: str,
    agent: str,
    kind: str,
    title: str,
    description: str,
    priority: str | None = None,
    feature_id: str | None = None,
    test_layers: list[str] | None = None,
) -> dict[str, Any]:
    """Stage one finding draft on an exploration session for Issuebot to deduplicate and create."""
    norm_kind = normalize_kind(kind)
    formatted_title = multica_api.issue_title(title, norm_kind)
    body = (description or "").strip()
    if not body:
        raise ValueError("Finding description cannot be empty")
    read_requirements({"description": body})
    if priority is not None:
        priority = normalize_issue_priority(priority, kind=norm_kind, allow_none=False)
        if not priority:
            priority = None
    layers: list[str] = []
    if test_layers:
        for layer in test_layers:
            val = layer.strip().lower()
            if val not in VALID_TEST_LAYERS:
                raise ValueError(f"Invalid test layer: {layer!r}")
            if val not in layers:
                layers.append(val)

    _, claim, meta, role = _verify_staging_owner(
        cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent,
    )
    allowed_for_role = TESTCASE_STAGED_KINDS if role == "testcase" else QA_STAGED_KINDS
    if norm_kind not in allowed_for_role:
        raise ValueError(f"Role {role!r} may not stage intake kind {norm_kind!r}")
    control_id = claim.get("control_issue") or (
        claim["dispatch_wake"].get("control") if isinstance(claim.get("dispatch_wake"), dict) else None
    )
    if isinstance(control_id, str) and control_id.strip():
        _check_control_open(cli, control_id.strip(), project, scope, followup_issue=issue_id if role == "testcase" else None)
    else:
        raise ValueError(f"Missing control_issue on {role} claim")

    draft_id = uuid.uuid4().hex[:12]
    existing = parse_intake_requests(meta.get("mtw_intake_requests"))
    items = list(existing["items"]) if existing and existing.get("ticket") == ticket else []
    entry: dict[str, Any] = {
        "id": draft_id,
        "kind": norm_kind,
        "title": formatted_title,
        # Reserve the exact serialized width of a Multica comment UUID before posting.
        "comment_id": str(uuid.UUID(int=0)),
    }
    if priority:
        entry["priority"] = priority
    if feature_id and feature_id.strip():
        entry["feature_id"] = feature_id.strip()
    if layers:
        entry["test_layers"] = layers
    items.append(entry)
    payload = {
        "version": 1,
        "ticket": ticket,
        "source": "testcasebot" if role == "testcase" else "qabot",
        "items": items,
    }
    compact_payload = _compact_json(payload)
    set_requests = ("issue", "metadata", "set", issue_id, "--key", "mtw_intake_requests", "--type", "string", "--value")
    projected = dict(meta, mtw_intake_requests=compact_payload)
    over_limit = metadata_budget.encoded_size(projected) > metadata_budget.LIMIT
    if not over_limit and sys.platform == "win32":
        command = multica_api.cli_command(*set_requests, compact_payload)
        try:
            multica_api.check_command_length(command)
        except ValueError:
            over_limit = True
    if over_limit:
        message = "mtw_intake_requests 超过命令行/元数据上限，未发布本条评论。请缩短标题或功能 ID，或先用 handoff 交接已登记的草案。"
        return {
            "status": "error",
            "error": message,
            "count": len(items) - 1,
        }

    comment_header = f"{DRAFT_MARKER_PREFIX}{draft_id} {norm_kind} {formatted_title}"
    comment_body = f"{comment_header}\n\n{body}"
    comment = dispatch_runtime.post_worker_comment(cli, issue_id, comment_body, claim)
    comment_id = comment.get("id") if isinstance(comment, dict) else None
    if not isinstance(comment_id, str) or not comment_id:
        raise RuntimeError("Failed to confirm staged draft comment")
    entry["comment_id"] = comment_id
    _write_intake_field(cli, issue_id, claim, "mtw_intake_requests", _compact_json(payload))
    return {"status": "staged", "draft_id": draft_id, "comment_id": comment_id, "count": len(items), "item": entry}


def _best_effort_wake(cli, issue_id: str, ticket: str) -> str | dict:
    try:
        from runtime_bundle import installed_home

        done = dispatch_runtime.worker_done(cli, issue_id, ticket, home=installed_home(__file__))
        wake = done.get("wake") if isinstance(done, dict) else None
        if isinstance(wake, (str, dict)) and wake:
            return wake
        return dict(status="unavailable", reason="missing_wake_receipt", trigger="unknown")
    except Exception as error:
        return dict(status="unavailable", reason="wake_failed", trigger="unknown",
                    error_type=type(error).__name__)


def handoff_to_issuebot(
    cli,
    *,
    project: str,
    scope: str,
    issue_id: str,
    ticket: str,
    agent: str,
    after: str | None = None,
    base: str | None = None,
    expected_tree: str | None = None,
    checklist_file: str | None = None,
    wake: bool = True,
) -> dict[str, Any]:
    """Finalize QAbot/Testcasebot run with staged findings and hand off to Issuebot (`TICKET:intake`)."""
    issue, claim, meta, role = _verify_staging_owner(
        cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent,
    )
    reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
    if not reqs or reqs.get("ticket") != ticket:
        raise ValueError("No staged intake requests found for this ticket")
    candidate_val: str | None = None
    files_count = 0
    if checklist_file is not None and (role, after) != ("testcase", "review"):
        raise ValueError("--checklist-file requires Testcasebot --after review")
    if role == "qa":
        resolved_after = after or "done"
        if resolved_after != "done":
            raise ValueError("QAbot explore handoff only supports --after done")
    else:
        resolved_after = after or "human"
        if resolved_after not in ("review", "human"):
            raise ValueError("Testcasebot intake handoff requires --after review or human")
        if resolved_after == "review":
            import work_handoff
            payload = dispatch_runtime._handoff_file(meta, checklist_file) if checklist_file else None
            work_handoff.validate_resolution(issue, payload, ticket)
            original_checklist = meta.get(work_handoff.CHECKLIST)
            cand = parse_candidate(meta.get("mtw_candidate", ""))
            if base is not None or not cand or cand["dev_ticket"] != ticket:
                if not base:
                    raise ValueError("Testcasebot --after review requires a valid mtw_candidate or --base for this ticket")
                candidate_val, issue = dispatch_runtime._record_dev_candidate(
                    cli, issue, meta, ticket, base, expected_tree,
                )
                meta = issue_meta(issue)
                files_count = dispatch_runtime.record_candidate_files(cli, issue, meta, claim, ticket)
            if meta.get(work_handoff.CHECKLIST) != original_checklist:
                raise ValueError("Findings changed during candidate submission")
            if payload is not None:
                candidate = meta["mtw_candidate"]
                resolved = work_handoff.update(issue, payload, ticket, candidate, resolving=True)
                fresh = dispatch_runtime._set_and_verify_meta(cli, issue_id, work_handoff.CHECKLIST, resolved)
                _, current, fields, _ = _verify_staging_owner(
                    cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent, issue=fresh)
                if (current != claim or fields.get("mtw_candidate") != candidate
                        or fields.get("mtw_intake_requests") != meta.get("mtw_intake_requests")):
                    raise ValueError("Testcase handoff changed during resolution")
        _write_intake_field(cli, issue_id, claim, "mtw_intake_after", resolved_after)
    result_val = f"{ticket}:intake"
    _write_intake_field(cli, issue_id, claim, "mtw_result", result_val)
    out: dict[str, Any] = {"status": "handoff", "result": result_val, "count": len(reqs["items"]), "after": resolved_after}
    if candidate_val is not None:
        out["candidate"] = candidate_val
        out["files"] = files_count
    if wake:
        out["wake"] = _best_effort_wake(cli, issue_id, ticket)
    return out


def _extract_explorebot_draft_body(description: str, item: dict[str, Any]) -> str:
    if not description:
        return ""
    did = item["id"]
    heading = f"## [{item['kind']}] {item['title']}"
    start_tag = f"<!-- {DRAFT_MARKER_PREFIX}{did} -->"
    end_tag = f"<!-- /{DRAFT_MARKER_PREFIX}{did} -->"
    if start_tag in description and end_tag in description:
        chunk = description.split(start_tag, 1)[1].split(end_tag, 1)[0].strip("\r\n")
        lines = chunk.splitlines()
        if lines and lines[0].strip() == heading:
            lines = lines[1:]
        return "\n".join(lines).strip()
    pattern = re.compile(
        r"^" + re.escape(heading) + r"\s*\r?\n(.*?)(?=^## \[(?:bug|opt|testcase|catalog|explore)\] |\Z)",
        re.M | re.S,
    )
    match = pattern.search(description)
    return match.group(1).strip() if match else ""


def inspect_handoff(
    cli, *, project: str, scope: str, issue_id: str, agent: str, ticket: Any = dispatch_runtime._UNSET,
    with_inventory=False, draft_id=None, known=None,
) -> dict[str, Any]:
    """Read staged findings and full descriptions for an Issuebot intake handoff run."""
    if known is not None and not with_inventory:
        raise ValueError("--known requires --with-inventory for inspect")
    issue, bound, meta = _verify_issuebot_owner(
        cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent,
    )
    reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
    if not reqs:
        raise ValueError("Missing or malformed mtw_intake_requests on exploration session")
    if with_inventory and _receipt_blocks_submission(meta, bound["ticket"]):
        # The summary and receipt already landed. Don't re-read the project,
        # request another duplicate decision or publish a second set of drafts.
        return dict(issue_id=issue_id, identifier=issue.get("identifier"), ticket=bound["ticket"],
                    resume_ref=_resume_ref(bound, meta, reqs))

    drafts = [entry for entry in reqs["items"] if draft_id is None or entry["id"] == draft_id]
    if not drafts:
        raise ValueError("Unknown staged draft")
    requested = {entry["comment_id"] for entry in drafts if entry.get("comment_id") and not entry.get("body")}
    def read_comments():
        comments_by_id: dict[str, str] = {}
        raw_comments = [] if len(requested) == 1 else cli("issue", "comment", "list", issue_id) or []
        if isinstance(raw_comments, dict):
            raw_comments = raw_comments.get("comments") or []
        for c in raw_comments:
            if (isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"] in requested
                    and c.get("issue_id", issue_id) == issue_id and not c.get("parent_id")
                    and not c.get("deleted_at") and not c.get("content_truncated")):
                comments_by_id[c["id"]] = str(c.get("content") or "")

        # The default list is paginated. Retrieve only missing roots, never
        # scan the entire history or substitute a similarly titled comment.
        def fetch_root(cid):
            rows = cli("issue", "comment", "list", issue_id, "--thread", cid, "--tail", "0")
            if isinstance(rows, dict):
                rows = rows.get("comments")
            matches = [r for r in rows or [] if isinstance(r, dict) and r.get("id") == cid
                       and r.get("issue_id") == issue_id and not r.get("parent_id")
                       and not r.get("deleted_at") and not r.get("content_truncated")]
            return str(matches[0].get("content") or "") if len(matches) == 1 else ""

        missing = requested - comments_by_id.keys()
        if missing:
            comments_by_id.update(multica_api.parallel_reads({cid: lambda c=cid: fetch_root(c) for cid in missing}))
        return comments_by_id

    def read_inventory():
        return inventory(cli, project, open_only=_only_open(reqs), known=known)

    # Inspect is read-only. submit_staged still scans the live inventory first,
    # then rechecks the exact draft, Run, controller and ownership before creation.
    index = None
    if requested and with_inventory and multica_api.is_real_cli(cli):
        found = multica_api.parallel_reads(dict(comments=read_comments, inventory=read_inventory))
        comments_by_id, index = found["comments"], found["inventory"]
    else:
        comments_by_id = read_comments() if requested else {}

    carrier_desc = str(issue.get("description") or "")
    hydrated = []
    for item in drafts:
        body = item.get("body")
        referenceable = True
        if not body and item.get("comment_id"):
            raw_content = comments_by_id.get(item["comment_id"], "")
            lines = raw_content.splitlines()
            if lines and lines[0].startswith(DRAFT_MARKER_PREFIX + item["id"] + " "):
                body = "\n".join(lines[1:]).strip()
            elif raw_content and not raw_content.startswith(DRAFT_MARKER_PREFIX):
                body = raw_content.strip()
                referenceable = False  # Legacy unmarked comments need an explicit review and submit.
        if not body and reqs.get("source") == "explorebot":
            body = _extract_explorebot_draft_body(carrier_desc, item)
        if not body:
            raise ValueError(f"Missing draft body for {item['id']}")
        read_requirements({"description": body})
        draft = {
            **item,
            "issue_priority": resolve_issue_priority(item.get("priority"), kind=item["kind"]),
            "body": body,
        }
        if with_inventory or draft_id is not None:
            # A reference is evidence of what was shown, never authority to submit.
            for field in ("draft_ref", "needs_redaction"):
                draft.pop(field, None)
            if any(preview(draft[k], len(draft[k])) != "\n".join(draft[k].splitlines())
                   for k in ("title", "body")):
                draft.update(needs_redaction=True, title=preview(draft["title"], 300), body=preview(body, len(body)))
            elif referenceable and bound.get("input") == meta["mtw_intake_requests"]:
                draft["draft_ref"] = _digest([project, scope, issue_id, agent, bound["ticket"],
                                              bound["run_id"], bound["input"], draft])
        hydrated.append(draft)
    result = {
        "issue_id": issue_id,
        "identifier": issue.get("identifier"),
        "ticket": meta["mtw_ticket"],
        "source": reqs.get("source") or "qabot",
        "items": hydrated,
    }
    if with_inventory:
        result["inventory"] = index if index is not None else read_inventory()
    return result


def _only_open(requests):
    return all(draft["kind"] in ("explore", "testcase", "catalog") for draft in requests["items"])


def submit_staged(cli, *, project, scope, issue_id, agent, ticket, draft_id, draft_ref, snapshot):
    """Publish one reviewed, unchanged draft. Never make the semantic duplicate decision for the agent."""
    if not draft_id or not draft_ref or not snapshot:
        raise ValueError("Missing review evidence")
    with multica_api.uncached_reads():
        _, claim, meta = _verify_issuebot_owner(
            cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent)
        reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
        if not reqs or not claim.get("input") or _receipt_blocks_submission(meta, ticket):
            raise ValueError("Missing ticket-bound staged requests")
        open_only = _only_open(reqs)
        entries, control = _inventory_rows(cli, project, open_only, control_scope=scope)
        if claim.get("control_issue", control) != control:
            raise ValueError("Issuebot CONTROL changed")
        review = _inventory_view(entries, project, open_only, snapshot)
        if not review.get("unchanged"):
            return dict(status="review_required", inventory=review)
        # Rehydrate the particular original after the scan, including the full
        # comment if needed. An edit, a retry Run or a new ticket invalidates it.
        view = inspect_handoff(cli, project=project, scope=scope, issue_id=issue_id,
                               agent=agent, ticket=ticket, draft_id=draft_id)
        draft, = view["items"]
        if draft.get("draft_ref") != draft_ref:
            raise ValueError("Draft or Run changed, inspect the handoff again")
        title = multica_api.issue_title(draft["title"], draft["kind"])
        possible = [number for iid, (number, current, closed) in entries.items()
                    if iid != issue_id and current == title
                    and (not closed or draft["kind"] in ("bug", "opt"))]
        if possible:
            return dict(status="check_matches", identifiers=possible)
        origin = meta.get("mtw_intake_origin")

        def confirm_owner():
            _, current, live = _verify_issuebot_owner(
                cli, issue_id, project=project, scope=scope, agent=agent, ticket=ticket)
            if (current != claim or live.get("mtw_intake_origin") != origin
                    or _receipt_blocks_submission(live, ticket)):
                raise ValueError("Issuebot handoff changed before issue creation")

        followup = issue_id if origin != "explorebot" and draft["kind"] != "explore" else None
        created = _create_issuebot_issue(
            cli, project, scope, agent, draft["kind"], title, draft["body"], draft["issue_priority"],
            followup_issue=followup, control_id=control, before_create=confirm_owner)
    if created["status"] == "created":
        iid = created["id"]
        entries[iid] = (created.get("identifier") or iid, created["title"], False)
        created["next_snapshot"] = _digest([project, open_only, entries])
    return created


def _receipt_blocks_submission(meta, ticket):
    raw = meta.get("mtw_intake_receipt")
    receipt = parse_intake_receipt(raw)
    return raw is not None and (not receipt or receipt["ticket"] == ticket)


def _resume_ref(claim, meta, requests):
    raw = meta.get("mtw_intake_receipt")
    receipt = parse_intake_receipt(raw, expected_ticket=claim["ticket"],
                                   expected_ids={item["id"] for item in requests["items"]})
    if not receipt or not claim.get("input") or claim["input"] != meta.get("mtw_intake_requests"):
        raise ValueError("Cannot resume an ambiguous or incomplete receipt")
    return _digest([claim["ticket"], claim["run_id"], claim["agent"], claim["input"], raw])


def resolve_label_ids(cli, names: list[str]) -> dict[str, str]:
    rows = cli("label", "list") or []
    by_name: dict[str, list[str]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("resource_type", "issue") == "issue" and row.get("name") in names:
            by_name.setdefault(row["name"], []).append(row["id"])
    resolved: dict[str, str] = {}
    for name in names:
        ids = by_name.get(name, [])
        if len(ids) != 1:
            raise ValueError(f"Label {name!r} is missing or ambiguous")
        resolved[name] = ids[0]
    return resolved


def publish_issuebot(cli, iid, scope, label_ids, *, initial=None, before_source=None):
    """Expose the source label last, after the scope and type are visible."""
    read_requirements(initial or {})
    if not issue_meta(initial).get("mtw_native_scope"):
        cli("issue", "metadata", "set", iid, "--key", "mtw_native_scope", "--type", "string", "--value", scope)
    for name, lid in label_ids.items():
        if name not in issue_labels(initial):
            if name == ISSUE_BUG_SOURCE_LABEL and before_source:
                before_source()
            cli("issue", "label", "add", iid, lid)


def _staged_draft_priority(
    src_meta: dict[str, str], *, kind: str, formatted_title: str, draft_id: str | None = None
) -> str | None:
    reqs = parse_intake_requests(src_meta.get("mtw_intake_requests"))
    if not reqs:
        return None
    if draft_id:
        for entry in reqs["items"]:
            if entry.get("id") == draft_id:
                raw = entry.get("priority")
                return raw if isinstance(raw, str) and raw.strip() else None
        return None
    matched = [
        entry for entry in reqs["items"]
        if entry.get("kind") == kind
        and multica_api.issue_title(entry.get("title") or "", kind) == formatted_title
    ]
    if len(matched) == 1:
        raw = matched[0].get("priority")
        return raw if isinstance(raw, str) and raw.strip() else None
    return None


def _preserve_staged_requirements(cli, *, project, scope, issue_id, agent, ticket, meta,
                                  kind, title, draft_id, body):
    requests = parse_intake_requests(meta.get("mtw_intake_requests"))
    if not requests:
        raise ValueError("Missing or malformed staged intake requests")
    entries = [entry for entry in requests["items"] if
               (entry["id"] == draft_id if draft_id else
                entry["kind"] == kind and multica_api.issue_title(entry["title"], kind) == title)]
    if not entries and not draft_id:
        view = inspect_handoff(cli, project=project, scope=scope, issue_id=issue_id,
                               agent=agent, ticket=ticket)
        if any(read_requirements({"description": draft["body"]}) for draft in view["items"]):
            raise ValueError("A rewritten constrained draft requires an explicit draft_id")
        return body
    if len(entries) != 1 or entries[0]["kind"] != kind:
        raise ValueError("Unknown or ambiguous staged draft")
    view = inspect_handoff(cli, project=project, scope=scope, issue_id=issue_id,
                           agent=agent, ticket=ticket, draft_id=entries[0]["id"])
    original = read_requirements({"description": view["items"][0]["body"]})
    supplied = read_requirements({"description": body})
    if original and supplied and original != supplied:
        raise ValueError("Staged execution requirements cannot be changed during intake")
    if original and not supplied:
        body = body.rstrip() + "\n\n" + requirement_marker(original)
    return body


def submit_as_issuebot(
    cli,
    *,
    project: str,
    scope: str,
    kind: str,
    title: str,
    body: str,
    agent: str,
    source_issue: str | None = None,
    source_ticket: str | None = None,
    priority: str | None = None,
    draft_id: str | None = None,
) -> dict[str, Any]:
    """Create one deduplicated business issue under Issuebot identity and apply full MTW labels & scope."""
    norm_kind = normalize_kind(kind) if kind not in ("feature",) else "feature"
    formatted_title = multica_api.issue_title(title, norm_kind)
    read_requirements({"description": body})
    explicit_priority = normalize_issue_priority(priority, kind=norm_kind, allow_none=True) if priority is not None else None
    followup_issue: str | None = None
    inherited_priority: str | None = None
    control_id: str | None = None
    if source_issue is not None:
        _, source_claim, src_meta = _verify_issuebot_owner(
            cli, source_issue, project=project, scope=scope, agent=agent,
            ticket=dispatch_runtime._UNSET if source_ticket is None else source_ticket,
        )
        raw_ctrl = source_claim.get("control_issue") or (
            source_claim["dispatch_wake"].get("control")
            if isinstance(source_claim.get("dispatch_wake"), dict) else None
        )
        if isinstance(raw_ctrl, str) and raw_ctrl.strip():
            control_id = raw_ctrl.strip()
        body = _preserve_staged_requirements(
            cli, project=project, scope=scope, issue_id=source_issue, agent=agent,
            ticket=source_claim["ticket"], meta=src_meta, kind=norm_kind,
            title=formatted_title, draft_id=draft_id, body=body,
        )
        if src_meta.get("mtw_intake_origin") != "explorebot" and norm_kind != "explore":
            followup_issue = source_issue
        if explicit_priority is None:
            inherited_priority = _staged_draft_priority(
                src_meta, kind=norm_kind, formatted_title=formatted_title, draft_id=draft_id,
            )
    resolved_priority = resolve_issue_priority(
        explicit_priority if explicit_priority is not None else inherited_priority,
        kind=norm_kind,
    )
    return _create_issuebot_issue(cli, project, scope, agent, norm_kind, formatted_title, body,
                                  resolved_priority, followup_issue=followup_issue, control_id=control_id)


def _create_issuebot_issue(cli, project, scope, agent, norm_kind, formatted_title, body, resolved_priority,
                           *, followup_issue=None, control_id=None, before_create=None):
    """Use the same publication order and admission checks for copied and referenced drafts."""
    requirements = read_requirements({"description": body})
    type_label = KIND_TO_LABEL[norm_kind]
    required_labels = ["mtw:attempt:0", type_label, ISSUE_BUG_SOURCE_LABEL]
    label_ids = resolve_label_ids(cli, required_labels)
    create_options = {}
    if followup_issue is not None:
        create_options["followup_issue"] = followup_issue
    if control_id is not None:
        create_options["control_id"] = control_id
    if before_create is not None:
        create_options["before_create"] = before_create
    created = issue_intake.create(cli, project, scope, formatted_title, body,
                                  priority=resolved_priority, **create_options)
    if isinstance(created, dict) and created.get("status") == "draining":
        return {"status": "draining"}
    iid = created.get("id") if isinstance(created, dict) else None
    if not isinstance(iid, str) or not iid:
        raise RuntimeError("Unconfirmed Issuebot creation")

    # A lost acknowledgement can be recovered from a projected inventory
    # row. Check the actual creator before exposing any assignment labels.
    initial = created
    if not {"creator_id", "creator_type", "project_id", "status", "title", "description", "assignee_id", "metadata", "labels"} <= created.keys():
        initial = cli("issue", "get", iid)
    if (initial.get("id") != iid or initial.get("project_id") != project
            or initial.get("creator_type") != "agent" or initial.get("creator_id") != agent
            or initial.get("status") != "backlog" or initial.get("assignee_id") or initial.get("blocked_count")
            or initial.get("title") != formatted_title or issue_labels(initial) & {"mtw:need-human", "ai-fix"}
            or issue_meta(initial).get("mtw_native_scope", scope) != scope or issue_meta(initial).get("mtw_ticket")):
        raise RuntimeError("Unconfirmed Issuebot creation ownership")
    if read_requirements(initial) != requirements:
        raise RuntimeError("Unconfirmed Issuebot execution requirements")
    target = qa_history.description_target(initial, scope) if norm_kind == "explore" else None
    if target:
        cli("issue", "metadata", "set", iid, "--key", qa_history.FEATURE_ID_KEY,
            "--type", "string", "--value", target[0])
        if target[1] is not None:
            cli("issue", "metadata", "set", iid, "--key", qa_history.PATH_ID_KEY,
                "--type", "string", "--value", target[1])
    publish_issuebot(cli, iid, scope, label_ids, initial=initial)
    fresh = cli("issue", "get", iid)
    fresh_labels = issue_labels(fresh)
    fresh_meta = issue_meta(fresh)
    if (
        fresh.get("id") != iid
        or fresh.get("project_id") != project
        or fresh.get("creator_type") != "agent"
        or fresh.get("creator_id") != agent
        or fresh_meta.get("mtw_native_scope") != scope
        or (target is not None and qa_history.structured_target(fresh) != target)
        or not set(required_labels).issubset(fresh_labels)
    ):
        raise RuntimeError(f"Failed to verify Issuebot labels/scope on {iid}")
    return {
        "status": "created",
        "id": iid,
        "identifier": fresh.get("identifier"),
        "kind": norm_kind,
        "priority": fresh.get("priority") or resolved_priority,
        "title": fresh.get("title") or formatted_title,
        "labels": sorted(fresh_labels),
    }


def finalize_handoff(
    cli,
    *,
    project: str,
    scope: str,
    issue_id: str,
    ticket: str,
    agent: str,
    results: list[dict[str, Any]] | None = None,
    resume_ref: str | None = None,
    wake: bool = True,
) -> dict[str, Any]:
    """Validate receipt, post summary comment, record mtw_intake_receipt and TICKET:done."""
    _, claim, meta = _verify_issuebot_owner(
        cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent,
    )
    reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
    if not reqs:
        raise ValueError("Missing or malformed mtw_intake_requests")
    previous = parse_json_str(meta.get("mtw_intake_receipt"))
    if resume_ref is not None:
        if results is not None or _resume_ref(claim, meta, reqs) != resume_ref:
            raise ValueError("Receipt or Run changed, inspect the handoff again")
        results = previous["results"]
    expected_ids = {item["id"] for item in reqs["items"]}
    normalized = parse_intake_receipt(
        {"version": 1, "ticket": ticket, "results": results},
        expected_ticket=ticket,
        expected_ids=expected_ids,
    )
    if not normalized:
        raise ValueError("Incomplete or invalid intake receipt; every staged draft_id must be accounted for")
    receipt = normalized
    results = receipt["results"]

    lines = ["【Issuebot 统一提单回执】"]
    for row in results:
        status = row["status"]
        ident = row.get("identifier") or row.get("issue_id") or "-"
        note = f"（{row['note']}）" if row.get("note") else ""
        lines.append(f"- `{row['draft_id']}`: {status} → `{ident}`{note}")
    if isinstance(previous, dict) and previous.get("ticket") == ticket:
        if previous != receipt:
            raise ValueError("Conflicting receipt for the current intake ticket")
    else:
        dispatch_runtime.post_worker_comment(cli, issue_id, "\n".join(lines), claim)
        _write_intake_field(cli, issue_id, claim, "mtw_intake_receipt", _compact_json(receipt))
        with multica_api.uncached_reads():
            _, current, latest = _verify_issuebot_owner(
                cli, issue_id, project=project, scope=scope, ticket=ticket, agent=agent)
        if (current["run_id"] != claim["run_id"] or current.get("input") != claim.get("input")
                or latest.get("mtw_intake_requests") != meta["mtw_intake_requests"]
                or parse_json_str(latest.get("mtw_intake_receipt")) != receipt):
            raise ValueError("Handoff changed after recording receipt")
    result_val = f"{ticket}:done"
    _write_intake_field(cli, issue_id, claim, "mtw_result", result_val)
    out: dict[str, Any] = {"status": "done", "result": result_val, "receipt": receipt}
    if wake:
        out["wake"] = _best_effort_wake(cli, issue_id, ticket)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-id", "--workspace", dest="workspace_id", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--profile")
    sub = parser.add_subparsers(dest="action", required=True)

    p_stage = sub.add_parser("stage", help="Stage a finding draft on the active QA exploration session")
    for flag in ("issue", "ticket", "agent", "title", "description-file"):
        p_stage.add_argument("--" + flag, required=True)
    p_stage.add_argument("--kind", choices=("bug", "opt", "refactor", "testcase", "test", "catalog"), required=True)
    p_stage.add_argument(
        "--priority",
        choices=STAGE_PRIORITY_CLI_CHOICES,
        help="Finding priority: urgent, high, medium, low (or P0-P3 shorthand).",
    )
    p_stage.add_argument("--feature-id")
    p_stage.add_argument("--test-layers", help="Comma-separated layers: unit,integration,e2e")

    p_handoff = sub.add_parser("handoff", help="Complete QAbot/Testcasebot run and hand off staged drafts to Issuebot")
    for flag in ("issue", "ticket", "agent"):
        p_handoff.add_argument("--" + flag, required=True)
    p_handoff.add_argument("--after", choices=VALID_AFTER, help="Post-intake transition: done (QAbot), review or human (Testcasebot)")
    p_handoff.add_argument("--base", help="Base commit SHA for Testcasebot --after review worktree snapshot")
    p_handoff.add_argument("--expected-tree", help="Optional expected git write-tree SHA for Testcasebot --after review")
    p_handoff.add_argument("--checklist-file", help="Testcasebot rework evidence for --after review")

    p_inspect = sub.add_parser("inspect", help="Inspect staged finding drafts on an mtw:intake:pending session")
    for flag in ("issue", "agent"):
        p_inspect.add_argument("--" + flag, required=True)
    p_inspect.add_argument("--ticket", default=dispatch_runtime._UNSET,
                           help="Optional expected current Issuebot ticket, checked against the active claim")
    p_inspect.add_argument("--with-inventory", action="store_true",
                           help="Include a compact project title index and references to reviewed drafts")
    p_inspect.add_argument("--known", help="With --with-inventory, omit titles only when this snapshot still matches")

    p_inventory = sub.add_parser("inventory", help="Review issue titles without emitting full JSON pages")
    p_inventory.add_argument("--open-only", action="store_true")
    p_inventory.add_argument("--known", help="Omit titles when the reviewed snapshot is unchanged")

    p_staged = sub.add_parser("submit-staged", help="Submit an unchanged draft after duplicate review")
    for command in (p_inventory, p_inspect, p_staged):
        command.add_argument("--group-titles", action="store_true",
                             help="Share repeated identifier and title prefixes in large duplicate-review lists")
    for flag in ("agent", "issue", "ticket", "draft-id", "draft-ref", "snapshot"):
        p_staged.add_argument("--" + flag, required=True)

    p_submit = sub.add_parser("submit", help="Create one deduplicated business or explore issue as Issuebot with full labels")
    for flag in ("agent", "title", "description-file"):
        p_submit.add_argument("--" + flag, required=True)
    p_submit.add_argument("--kind", choices=("bug", "feature", "opt", "refactor", "testcase", "test", "catalog", "explore"), required=True)
    p_submit.add_argument(
        "--priority",
        choices=ISSUE_PRIORITY_CLI_CHOICES,
        help="Issue priority: urgent, high, medium, low, none (or P0-P3). Inherits staged draft priority when omitted, else kind default.",
    )
    p_submit.add_argument("--draft-id", help="Bind a rewritten staged draft on --source-issue; preserve execution requirements and inherit priority")
    p_submit.add_argument("--source-issue", help="Active mtw:intake:pending source issue UUID (enables in-batch drain defect follow-up)")
    p_submit.add_argument("--source-ticket", help="Active Issuebot ticket on --source-issue")

    p_fin = sub.add_parser(
        "finalize",
        help=(
            "Record Issuebot intake receipt and complete the handoff session. "
            'Receipt JSON format: {"results":[{"draft_id":"<id>","status":"created|duplicate|draining|skipped",'
            '"issue_id":"<uuid>","identifier":"<ABC-1>"}]} (issue_id required for created/duplicate; id accepted as alias for draft_id).'
        ),
    )
    for flag in ("issue", "ticket", "agent"):
        p_fin.add_argument("--" + flag, required=True)
    receipt_source = p_fin.add_mutually_exclusive_group(required=True)
    receipt_source.add_argument("--receipt-file")
    receipt_source.add_argument("--resume-ref", help="Complete the unchanged receipt returned by inspect")

    args = parser.parse_args(argv)
    multica_api.workspace_id.set(args.workspace_id)
    multica_api.profile.set(args.profile or None)

    try:
        if args.action == "stage":
            layers = [x for x in (args.test_layers or "").split(",") if x.strip()]
            res = stage_finding(
                multica_api.cli,
                project=args.project,
                scope=args.scope,
                issue_id=args.issue,
                ticket=args.ticket,
                agent=args.agent,
                kind=args.kind,
                title=args.title,
                description=Path(args.description_file).read_text(encoding="utf-8-sig"),
                priority=args.priority,
                feature_id=args.feature_id,
                test_layers=layers,
            )
        elif args.action == "handoff":
            res = handoff_to_issuebot(
                multica_api.cli,
                project=args.project,
                scope=args.scope,
                issue_id=args.issue,
                ticket=args.ticket,
                agent=args.agent,
                after=args.after,
                base=args.base,
                expected_tree=args.expected_tree,
                checklist_file=args.checklist_file,
                wake=True,
            )
        elif args.action == "inspect":
            res = inspect_handoff(
                multica_api.cli,
                project=args.project,
                scope=args.scope,
                issue_id=args.issue,
                ticket=args.ticket,
                agent=args.agent,
                with_inventory=args.with_inventory,
                known=args.known,
            )
        elif args.action == "inventory":
            res = inventory(multica_api.cli, args.project, open_only=args.open_only, known=args.known)
        elif args.action == "submit-staged":
            res = submit_staged(
                multica_api.cli, project=args.project, scope=args.scope, issue_id=args.issue,
                agent=args.agent, ticket=args.ticket, draft_id=args.draft_id,
                draft_ref=args.draft_ref, snapshot=args.snapshot,
            )
        elif args.action == "submit":
            res = submit_as_issuebot(
                multica_api.cli,
                project=args.project,
                scope=args.scope,
                kind=args.kind,
                title=args.title,
                body=Path(args.description_file).read_text(encoding="utf-8-sig"),
                agent=args.agent,
                source_issue=args.source_issue,
                source_ticket=args.source_ticket,
                priority=args.priority,
                draft_id=args.draft_id,
            )
        else:
            results = None
            if args.receipt_file:
                raw_receipt = json.loads(Path(args.receipt_file).read_text(encoding="utf-8-sig"))
                results = raw_receipt["results"] if isinstance(raw_receipt, dict) else raw_receipt
            res = finalize_handoff(
                multica_api.cli,
                project=args.project,
                scope=args.scope,
                issue_id=args.issue,
                ticket=args.ticket,
                agent=args.agent,
                results=results,
                resume_ref=args.resume_ref,
                wake=True,
            )
            if args.resume_ref:
                res["resumed_count"] = len(res.pop("receipt")["results"])
            elif "receipt" in res:
                res["recorded_count"] = len(res.pop("receipt")["results"])
    except queue_drain.IntakeClosed:
        res = {"status": "draining"}
    if getattr(args, "group_titles", False):
        if "inventory" in res:
            res["inventory"] = group_titles(res["inventory"])
        elif args.action == "inventory":
            res = group_titles(res)
    print(_compact_json(res))
    return 0 if res.get("status") not in ("error",) else 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    with multica_api.api_session():
        raise SystemExit(main())
