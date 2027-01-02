"""Serialize Testbot/QAbot creates on their shared Multica CONTROL, across hosts."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import uuid

import multica_api
import queue_drain
from execution_environment import read_requirements
from native_contract import (CONTROL_HOLDS, ISSUE_PRIORITY_CLI_CHOICES, clarify_performance_hint,
                             matches_control, resolve_issue_priority)

PREFIX = "mtw_finding."
LIST_FIELDS = "id,project_id,identifier,status,status_category,title,creator_type,creator_id"
FIELDS = "id,project_id,identifier,status,status_category,title,description,creator_type,creator_id"


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _snapshot(project, rows):
    # Terminal rows have already been filtered. Moving between open states
    # doesn't change the material the agent reviewed.
    fingerprints = sorted(_digest({k: v for k, v in row.items() if k not in ("status", "status_category")})[:16]
                          for row in rows)
    token = ".".join(["v2", _digest(project), *fingerprints])
    # Keep --snapshot within the Windows command line budget on large projects.
    return token if len(token) <= 16000 else "strict." + _digest(token)


def _covered(reviewed, current):
    if reviewed == current:
        return True
    # Only removals are safe. New, reopened or edited issues need review,
    # even if a different issue closed and the total stayed the same.
    if not reviewed.startswith("v2.") or not current.startswith("v2."):
        return False
    _, project, *before = reviewed.split(".")
    _, now_project, *after = current.split(".")
    return project == now_project and set(after).issubset(before)


class SnapshotChanged(ValueError):
    """A moving offset may hide an issue, even when no IDs repeat."""


def _scan_once(cli, project, *, hydrate_predicate=None):
    rows = {}
    seen = set()
    total = None
    paginated = False
    while True:
        page = cli("issue", "list", "--project", project, "--sort", "created_at", "--direction", "asc",
                   "--limit", "100", "--offset", str(len(seen)), "--fields", LIST_FIELDS)
        if (not isinstance(page, dict) or type(page.get("has_more")) is not bool
                or not isinstance(page.get("issues"), list) or (page["has_more"] and not page["issues"])):
            raise ValueError("Incomplete issue list")
        if not seen:
            total = page.get("total")
            paginated = page["has_more"]
        if (page.get("offset", len(seen)) != len(seen) or page.get("total") != total
                or (total is not None and (type(total) is not int or total < 0))):
            raise SnapshotChanged("Issue pagination changed")
        for row in page["issues"]:
            if (not isinstance(row, dict) or row.get("project_id") != project or not row.get("id")
                    or not row.get("status") or not row.get("title")):
                raise ValueError("Invalid issue row")
            if row["id"] in seen:
                raise SnapshotChanged("Repeated issue row")
            seen.add(row["id"])
            if row.get("status_category") in ("done", "closed") or row["status"] in ("done", "cancelled", "canceled"):
                continue
            rows[row["id"]] = {k: row.get(k) for k in FIELDS.split(",")}
        # Multica can report has_more=True on an exact full page (len(seen) == total)
        # followed by an empty final page with has_more=False. Keep probing so any
        # extra row or repeated empty has_more=True still fails closed.
        if total is not None and (len(seen) > total or (not page["has_more"] and len(seen) < total)):
            raise SnapshotChanged("Incomplete issue inventory")
        if not page["has_more"]:
            break
    values = list(rows.values())
    multica_api.hydrate_descriptions(values, cli, predicate=hydrate_predicate)
    return dict(issues=values, snapshot=_snapshot(project, values)), paginated


def scan(cli, project):
    """Confirm paginated results before treating missing issues as closed."""
    result, paginated = _scan_once(cli, project)
    if paginated:
        # A removal and an insertion can cancel out in the server's total.
        with multica_api.uncached_reads():
            confirmed, _ = _scan_once(cli, project)
        if confirmed["snapshot"] != result["snapshot"]:
            raise SnapshotChanged("Open issues changed during pagination")
        return confirmed
    return result


def reservations(cli, project, scope, control):
    item = cli("issue", "get", control)
    meta = item.get("metadata") or {}
    holds = {k for k in CONTROL_HOLDS if meta.get(k)}
    if (not matches_control(item, control, project, scope) or meta.get("mtw_native_scope") != scope
            or not meta.get("mtw_dispatcher_id")):
        raise ValueError("Invalid or held CONTROL")
    if queue_drain.intake_closed(meta):
        raise queue_drain.IntakeClosed("Draining existing issues")
    if holds:
        raise ValueError("Held CONTROL")
    return {k: v for k, v in meta.items() if k.startswith(PREFIX)}


def submit(cli, project, scope, control, agent, snapshot, title, description, kind="bug", *, priority=None):
    if not all(s.strip() for s in (project, scope, control, agent, snapshot, title, description)):
        raise ValueError("Missing finding input")
    if kind == "refactor":  # Deprecated alias: refactor findings are filed as opt.
        kind = "opt"
    if kind not in ("bug", "opt", "testcase", "catalog"):
        raise ValueError("Invalid finding kind")
    read_requirements({"description": description})
    resolved_priority = resolve_issue_priority(priority, kind=kind)
    description = clarify_performance_hint(kind, description)
    title = multica_api.issue_title(title, kind)

    def pending():
        with multica_api.uncached_reads():
            return reservations(cli, project, scope, control)

    existing = pending()
    if existing:
        return dict(status="busy", keys=sorted(existing))

    # A single last-writer-wins key is unsafe: two writers could each read back
    # their own value. Independent KV entries persist through list visibility.
    # With atomic per-key writes and fresh reads, a later contender must see
    # the earlier intent or a list that already includes the earlier create.
    nonce = uuid.uuid4().hex
    key = PREFIX + nonce
    marker = "MTW_FINDING " + nonce
    try:
        cli("issue", "metadata", "set", control, "--key", key, "--type", "string", "--value", agent)
    except Exception as exc:
        raise RuntimeError(f"Reservation unconfirmed on {control} {key}. No create attempted.") from exc
    uncertain = False
    try:
        active = pending()
        if active.get(key) != agent:
            raise RuntimeError("Missing finding reservation")
        if len(active) != 1:
            return dict(status="busy", keys=sorted(set(active) - {key}))
        try:
            current = scan(cli, project)["snapshot"]
        except SnapshotChanged:
            return dict(status="rescan")
        if not _covered(snapshot, current):
            return dict(status="rescan")

        # Scans may span multiple pages while the administrator closes intake.
        if pending().get(key) != agent:
            raise RuntimeError("Missing finding reservation")

        # Never retry create after a lost response. Reconcile by the unique
        # marker, also checking that the next scan can actually see this row.
        uncertain = True
        created_id = None
        try:
            result = cli("issue", "create", "--project", project, "--status", "todo", "--title", title,
                         "--priority", resolved_priority, "--description-stdin", "--pr-auto-complete", "off",
                         stdin=queue_drain.marked_body(description, marker, scope, title))
            if isinstance(result, dict):
                created_id = result.get("id")
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
            print(f"Create response unavailable ({type(exc).__name__}), checking {marker}.", file=sys.stderr)
        # Only the marker must be confirmed now. An unrelated edit between
        # two full scans must not strand a successful create's reservation.
        inventory = None
        for attempt in range(3):
            try:
                inventory, _ = _scan_once(
                    cli,
                    project,
                    hydrate_predicate=lambda r: (
                        (created_id and r.get("id") == created_id)
                        or (not created_id and r.get("title") == title and r.get("creator_id") == agent)
                    ),
                )
                break
            except SnapshotChanged:
                if attempt == 2:
                    raise
        matches = [row for row in inventory["issues"]
                   if marker in (row.get("description") or "").splitlines()]
        if (len(matches) != 1 or matches[0]["creator_type"] != "agent" or matches[0]["creator_id"] != agent
                or (created_id and matches[0]["id"] != created_id)):
            raise RuntimeError("Unconfirmed finding")
        uncertain = False
        return dict(status="created", id=matches[0]["id"], identifier=matches[0]["identifier"])
    finally:
        if uncertain:
            print(f"Creation uncertain. Keep {control} {key}, reconcile {marker} before release.", file=sys.stderr)
        else:
            try:
                cli("issue", "metadata", "delete", control, "--key", key)
            except Exception as exc:
                raise RuntimeError(f"Release unconfirmed on {control} {key}. Check {marker} before retry.") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--profile")
    actions = parser.add_subparsers(dest="action", required=True)
    scan_cmd = actions.add_parser("scan")
    scan_cmd.add_argument("--profile", dest="sub_profile", default=None)
    create = actions.add_parser("create")
    create.add_argument("--profile", dest="sub_profile", default=None)
    create.add_argument("--kind", choices=("bug", "opt", "refactor", "testcase", "catalog"), required=True,
                        help="refactor is a deprecated alias of opt")
    create.add_argument("--priority", choices=ISSUE_PRIORITY_CLI_CHOICES,
                        help="Finding priority: urgent, high, medium, low, none (or P0-P3)")
    for flag in ("scope", "control", "agent", "snapshot", "title", "description-file"):
        create.add_argument("--" + flag, required=True)
    args = parser.parse_args(argv)
    multica_api.workspace_id.set(args.workspace)
    multica_api.profile.set(args.sub_profile or args.profile or None)
    if args.action == "scan":
        try:
            raw_scan = scan(multica_api.cli, args.project)
            compact_issues = []
            for row in raw_scan.get("issues") or ():
                desc = str(row.get("description") or "")
                if desc.startswith(("MTW_NATIVE_CONTROL ", "MTW_QA_SESSION ")):
                    continue
                entry = {k: row.get(k) for k in ("id", "identifier", "status", "title") if k in row}
                entry["description"] = desc[:400]
                if len(desc) > 400:
                    entry["truncated"] = True
                compact_issues.append(entry)
            result = dict(issues=compact_issues, snapshot=raw_scan["snapshot"])
        except SnapshotChanged:
            result = dict(status="rescan")
    else:
        try:
            result = submit(multica_api.cli, args.project, args.scope, args.control, args.agent, args.snapshot,
                            args.title, Path(args.description_file).read_text(encoding="utf-8-sig"), args.kind,
                            priority=args.priority)
        except queue_drain.IntakeClosed:
            result = dict(status="draining")
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result.get("status") in (None, "created") else 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    with multica_api.api_session():
        sys.exit(main())
