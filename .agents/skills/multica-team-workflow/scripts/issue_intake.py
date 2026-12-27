"""Issuebot's only creation operation, using its current task identity."""
import argparse
import json
import re
import subprocess
import sys

import multica_api
from native_contract import ISSUE_PRIORITY_CLI_CHOICES, clarify_performance_hint, resolve_issue_priority
from queue_drain import IntakeClosed, reserve_intake, marked_body
from workflow_admin import project_issues


def create(cli, project, scope, title, body, *, followup_issue=None, priority=None):
    match = re.fullmatch(r"mtw:\[(bug|feature|opt|refactor|testcase|catalog|explore)\] \S.*", title)
    if not match or not body.strip():
        raise ValueError("Invalid issue title or description")
    kind = match.group(1)
    if title.startswith("mtw:[refactor] "):  # Deprecated alias: treated as opt.
        title = "mtw:[opt] " + title[len("mtw:[refactor] "):]
        kind = "opt"
    resolved_priority = resolve_issue_priority(priority, kind=kind)
    body = clarify_performance_hint(kind, body)
    reservation = (
        reserve_intake(cli, project, scope, owner=f"followup:{scope}", followup_issue=followup_issue)
        if followup_issue is not None
        else reserve_intake(cli, project, scope)
    )
    try:
        with reservation as nonce:
            marker = "MTW_ISSUE " + nonce
            marked = marked_body(body, marker, scope, title)
            try:
                item = cli("issue", "create", "--project", project, "--status", "backlog", "--title", title,
                           "--priority", resolved_priority, "--description-stdin", "--pr-auto-complete", "off",
                           stdin=marked)
            except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
                try:
                    rows = list(project_issues(
                        {"project": project},
                        cli,
                        fields="id,project_id,identifier,title,status",
                    ))
                    candidates = [
                        row for row in rows
                        if isinstance(row, dict) and row.get("title") == title
                    ]
                    multica_api.hydrate_descriptions(candidates, cli)
                except Exception:
                    raise exc
                matches = [
                    row for row in candidates
                    if marker in (row.get("description") or "").splitlines()
                ]
                if len(matches) == 1 and matches[0].get("id"):
                    return matches[0]
                raise exc
            if not isinstance(item, dict) or not item.get("id"):
                raise RuntimeError("Unconfirmed issue creation")
            return item
    except IntakeClosed:
        return {"status": "draining"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-id", "--workspace", dest="workspace_id", required=True)
    for field in ("project", "scope", "title"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--profile")
    parser.add_argument(
        "--priority",
        choices=ISSUE_PRIORITY_CLI_CHOICES,
        help="Issue priority: urgent, high, medium, low, none (or P0-P3). Defaults: feature/catalog=high, bug/testcase/explore=medium, opt=low.",
    )
    parser.add_argument("--description-stdin", action="store_true", required=True)
    args = parser.parse_args(argv)
    multica_api.workspace_id.set(args.workspace_id)
    multica_api.profile.set(args.profile or None)
    result = create(
        multica_api.cli,
        args.project,
        args.scope,
        args.title,
        sys.stdin.buffer.read().decode("utf-8-sig"),
        priority=args.priority,
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
