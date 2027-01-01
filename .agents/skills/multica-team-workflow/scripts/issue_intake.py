"""Issuebot's only creation operation, using its current task identity."""
import argparse
import json
import os
import re
import subprocess
import sys

import multica_api
from execution_environment import read_requirements
from native_contract import (CREATOR_ROUTE_LABEL, MANUAL_INTAKE_KEY, ISSUE_PRIORITY_CLI_CHOICES,
                             clarify_performance_hint, issue_labels, issue_meta, resolve_issue_priority)
from queue_drain import IntakeClosed, reserve_intake, marked_body
from workflow_admin import project_issues


def create(cli, project, scope, title, body, *, followup_issue=None, priority=None, control_id=None, before_create=None):
    """Low-level creation for workflow handoffs; no creator-only routing is implied."""
    match = re.fullmatch(r"mtw:\[(bug|feature|opt|refactor|testcase|catalog|explore)\] \S.*", title)
    if not match or not body.strip():
        raise ValueError("Invalid issue title or description")
    kind = match.group(1)
    if title.startswith("mtw:[refactor] "):  # Deprecated alias: treated as opt.
        title = "mtw:[opt] " + title[len("mtw:[refactor] "):]
        kind = "opt"
    read_requirements({"description": body})
    resolved_priority = resolve_issue_priority(priority, kind=kind)
    body = clarify_performance_hint(kind, body)
    options = {}
    if control_id is not None or before_create is not None:
        options.update(control_id=control_id, before_create=before_create)
    if followup_issue is not None:
        options.update(owner=f"followup:{scope}", followup_issue=followup_issue)
    reservation = reserve_intake(cli, project, scope, **options)
    try:
        with reservation as nonce:
            marker = "MTW_ISSUE " + nonce
            marked = marked_body(body, marker, scope, title)
            try:
                item = cli("issue", "create", "--project", project, "--status", "backlog", "--title", title,
                           "--priority", resolved_priority, "--description-stdin", "--pr-auto-complete", "off",
                           stdin=marked)
                if not isinstance(item, dict) or not item.get("id"):
                    raise RuntimeError("Unconfirmed issue creation")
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
                    if (row.get("description") or "").replace("\r\n", "\n").rstrip() == marked
                ]
                if len(matches) == 1 and matches[0].get("id"):
                    return matches[0]
                raise exc
            return item
    except IntakeClosed:
        return {"status": "draining"}


def manual_origin(cli, workspace, scope):
    """Use this exact chat Run's server attribution, never the bot/runtime owner."""
    agent, task = os.getenv("MULTICA_AGENT_ID"), os.getenv("MULTICA_TASK_ID")
    if not agent or not task or os.getenv("MULTICA_WORKSPACE_ID", workspace) != workspace:
        raise ValueError("无法确认当前聊天 Run 和提单用户")
    rows = cli("agent", "tasks", agent, "--limit", "100")
    if isinstance(rows, dict):
        rows = rows.get("tasks")
    if not isinstance(rows, list):
        raise ValueError("无法读取当前聊天 Run")
    matches = [r for r in rows if isinstance(r, dict) and r.get("id") == task]
    if len(matches) != 1:
        raise ValueError("找不到唯一的当前聊天 Run")
    run = matches[0]
    attr = run.get("attribution")
    attr = attr if isinstance(attr, dict) else {}
    originator = attr.get("originator")
    originator = originator if isinstance(originator, dict) else {}
    initiator = attr.get("initiator")
    initiator = initiator if isinstance(initiator, dict) else {}
    owner = originator.get("id")
    if (run.get("workspace_id") != workspace or run.get("agent_id") != agent
            or run.get("status") != "running" or run.get("kind") != "chat"
            or not run.get("chat_session_id") or run.get("issue_id") or run.get("autopilot_run_id")
            or attr.get("source") != "direct_human" or attr.get("precise") is not True
            or not isinstance(owner, str) or not owner.strip() or initiator.get("id") != owner):
        raise ValueError("无法确认实际提单用户，请先核对聊天用户的 Multica 身份；不会使用其他用户的 bot")
    return dict(version=1, scope=scope, agent=agent, run=task, owner=owner)


def create_manual(cli, workspace, project, scope, title, body, *, priority=None, resume_issue=None):
    """Publish manual chat requests with their frozen human owner before source admission."""
    from intake_handoff import KIND_TO_LABEL, publish_issuebot, resolve_label_ids

    origin = manual_origin(cli, workspace, scope)
    kind = re.fullmatch(r"mtw:\[(bug|feature|opt|refactor|testcase|catalog|explore)\] \S.*", title)
    if not kind or not body.strip():
        raise ValueError("Invalid issue title or description")
    requirements = read_requirements({"description": body})
    names = ["mtw:attempt:0", KIND_TO_LABEL[kind.group(1)], CREATOR_ROUTE_LABEL, "mtw:source:issuebot"]
    labels = resolve_label_ids(cli, names)
    record = json.dumps(origin, sort_keys=True, separators=(",", ":"))
    stamp = "MTW_MANUAL " + record
    body = clarify_performance_hint("opt" if kind.group(1) == "refactor" else kind.group(1), body)
    item = (cli("issue", "get", resume_issue) if resume_issue else
            create(cli, project, scope, title, body.rstrip() + "\n\n" + stamp, priority=priority))
    if item.get("status") == "draining":
        return item
    iid = item.get("id")
    fresh = cli("issue", "get", iid)
    expected_title = title.replace("mtw:[refactor] ", "mtw:[opt] ", 1)
    if (not iid or (resume_issue and iid != resume_issue) or fresh.get("id") != iid
            or fresh.get("workspace_id") != workspace or fresh.get("project_id") != project
            or fresh.get("creator_type") != "agent" or fresh.get("creator_id") != origin["agent"]
            or fresh.get("title") != expected_title or fresh.get("assignee_id") or fresh.get("status") != "backlog"
            or issue_meta(fresh).get("mtw_native_scope", scope) != scope
            or issue_meta(fresh).get(MANUAL_INTAKE_KEY, record) != record
            or stamp not in (fresh.get("description") or "").splitlines()):
        raise ValueError("手工提单回查不符，只能恢复当前 Run 创建的同一工单")
    if read_requirements(fresh) != requirements:
        raise ValueError("手工提单的执行环境要求与原单不符")
    try:
        cli("issue", "metadata", "set", iid, "--key", MANUAL_INTAKE_KEY, "--type", "string", "--value", record)
        publish_issuebot(cli, iid, scope, labels, initial=fresh)
        fresh = cli("issue", "get", iid)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
        raise RuntimeError(f"手工提单尚未完成，请先回查并使用 --resume-issue {iid} 恢复") from None
    if (issue_meta(fresh).get(MANUAL_INTAKE_KEY) != record
            or issue_meta(fresh).get("mtw_native_scope") != scope or not set(names) <= issue_labels(fresh)):
        raise RuntimeError(f"手工提单尚未完成，请使用 --resume-issue {iid} 恢复")
    return fresh


@multica_api.restore_api_context
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace-id", "--workspace", dest="workspace_id", required=True)
    for field in ("project", "scope", "title"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--profile")
    parser.add_argument("--resume-issue", help="恢复当前聊天 Run 已创建但尚未完成入队的工单 UUID")
    parser.add_argument(
        "--priority",
        choices=ISSUE_PRIORITY_CLI_CHOICES,
        help="Issue priority: urgent, high, medium, low, none (or P0-P3). Defaults: feature/catalog=high, bug/testcase/explore=medium, opt=low.",
    )
    parser.add_argument("--description-stdin", action="store_true", required=True)
    args = parser.parse_args(argv)
    multica_api.workspace_id.set(args.workspace_id)
    multica_api.profile.set(args.profile or None)
    result = create_manual(
        multica_api.cli,
        args.workspace_id,
        args.project,
        args.scope,
        args.title,
        sys.stdin.buffer.read().decode("utf-8-sig"),
        priority=args.priority,
        resume_issue=args.resume_issue,
    )
    # The full readback contains private chat attribution and the entire
    # description the author just sent. Only the confirmation belongs in stdout.
    summary = {k: result[k] for k in ("id", "identifier", "status", "priority", "url") if k in result}
    if "labels" in result:
        summary["labels"] = [{"name": name} for name in sorted(issue_labels(result))]
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
