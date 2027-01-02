"""Issuebot 原单受理。由 Multica 保存签收评论的作者和来源 Run，调度与验收分别回查。"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import uuid

import multica_api
import queue_drain
from execution_environment import read_requirements
from native_contract import (CREATOR_ROUTE_LABEL, ISSUE_BUG_SOURCE_LABEL, ISSUEBOT_TYPES, canonical_text, issue_labels,
                             issue_meta, parse_json_str, resolve_issue_priority, scope_digest)
from runtime_bundle import installed_home

KEY = "mtw_external_intake"
KINDS = {("opt" if name.endswith(":optimization") else name.split(":")[-1]): name
         for name in sorted(ISSUEBOT_TYPES)}
SOURCE = ISSUE_BUG_SOURCE_LABEL


class IntakeRejected(ValueError):
    """Only fixed, public reasons belong in the receipt."""


def required_labels(kind):
    """Original issues enter through manual intake. Publish the source last, including on recovery."""
    return ["mtw:attempt:0", KINDS[kind], CREATOR_ROUTE_LABEL, SOURCE]


def _body(item, scope, kind):
    # Bind the original content, but allow ordinary status, priority and assignment changes.
    content = [item["project_id"], item["id"], item["creator_type"], item["creator_id"],
               item["title"], canonical_text(item["description"])]
    digest = hashlib.sha256(json.dumps(content, separators=(",", ":")).encode()).hexdigest()
    return (f"【Issuebot 原单签收】按 {kind} 处理，沿用本单。入队结果以调度记录为准。\n"
            f"MTW_EXTERNAL {scope} {item['id']} {kind} {digest}")


def _valid_comment(cli, item, scope, proof):
    rows = cli("issue", "comment", "list", item["id"], "--thread", proof["comment"], "--full")
    if isinstance(rows, dict):
        rows = rows.get("comments")
    if not isinstance(rows, list):
        return False
    matches = [c for c in rows if c.get("id") == proof["comment"]]
    if len(matches) != 1:
        return False
    c = matches[0]
    return (c.get("issue_id") == item["id"] and c.get("author_type") == "agent"
            and c.get("author_id") == proof["agent"] and c.get("source_task_id") == proof["run"]
            and c.get("revision") == 1 and not c.get("deleted_at")
            and canonical_text(c.get("content")) == _body(item, scope, proof["kind"]))


def signed_by(cli, item, scope, project, allowed, *, pending=False):
    """No metadata or label alone asserts trust. Never replace the actual creator."""
    try:
        meta = issue_meta(item)
        proof = parse_json_str(meta.get(KEY))
        if (not isinstance(proof, dict) or proof.get("kind") not in KINDS
                or not all(isinstance(proof.get(k), str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", proof[k])
                           for k in ("agent", "comment", "run"))
                or (allowed is not None and proof["agent"] not in allowed)
                or item["project_id"] != project or item.get("creator_type") not in ("member", "agent")
                or not item.get("creator_id") or item["creator_id"] == proof["agent"]):
            return None
        if not pending:
            tags = {t for t in issue_labels(item) if t.startswith(("mtw:type:", "mtw:source:"))}
            if meta.get("mtw_native_scope") != scope or tags != {SOURCE, KINDS[proof["kind"]]}:
                return None
        if not isinstance(item.get("description"), str):
            fresh = cli("issue", "get", item["id"])
            if (any(fresh.get(k) != item.get(k) for k in ("id", "project_id", "creator_id", "creator_type", "title"))
                    or issue_meta(fresh).get(KEY) != meta[KEY]):
                return None
            item = fresh
        if _valid_comment(cli, item, scope, proof):
            return proof["agent"]
    except (TimeoutError, subprocess.TimeoutExpired):
        raise
    except RuntimeError as exc:
        if multica_api.is_transient_transport_error(exc):
            raise
    except (AttributeError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        pass
    return None


def eligible(item, cfg, kind):
    """Only an explicitly assigned, unclaimed business issue may be enrolled."""
    agent = cfg["issuebot_agent"]["id"]
    labels, meta = issue_labels(item), issue_meta(item)
    # A routing preference does not make an otherwise external issue managed.
    workflow = {name for name in labels if name.startswith("mtw:")} - {CREATOR_ROUTE_LABEL}
    keys = {key for key in meta if key.startswith("mtw_")}
    return (item.get("workspace_id") == cfg["workspace"] and item.get("project_id") == cfg["project"]
            and item.get("assignee_type") == "agent" and item.get("assignee_id") == agent
            and item.get("creator_type") in ("member", "agent") and bool(item.get("creator_id"))
            and item["creator_id"] not in cfg["issue_origin_agent_ids"]
            and item.get("status") in ("todo", "backlog")
            and not (item.get("blocked_count") or item.get("blocked_by") or item.get("duplicate_of"))
            and not labels.intersection(cfg.get("excluded_labels", ["ai-fix"]))
            and keys <= {KEY, "mtw_native_scope"} and meta.get("mtw_native_scope", cfg["native_scope"]) == cfg["native_scope"]
            and workflow <= {"mtw:attempt:0", KINDS[kind], SOURCE}
            and (KEY in meta or not (workflow or keys)))


def _source(cli, cfg, env, iid, kind):
    agent = cfg["issuebot_agent"]
    aid = agent["id"]
    workspace = cfg["workspace"]
    if (not aid or aid not in cfg["issue_origin_agent_ids"] or scope_digest(cfg) != cfg["native_scope"]
            or env.get("MULTICA_WORKSPACE_ID", workspace) != workspace
            or env.get("MULTICA_AGENT_ID", aid) != aid):
        raise IntakeRejected("Issuebot 身份或工作区与安装配置不符")
    item = cli("issue", "get", iid)
    if item.get("id") != iid or not eligible(item, cfg, kind):
        raise IntakeRejected("只受理本项目明确指派给本人的未阻塞 Todo 或 Backlog 外部工单")
    try:
        read_requirements(item)
    except ValueError:
        raise IntakeRejected("执行环境要求声明无效，请使用唯一且有效的 MTW_EXECUTION_REQUIREMENTS 单行 JSON") from None
    active = cli("issue", "runs", iid, "--active")
    if not isinstance(active, list) or len(active) != 1:
        raise IntakeRejected("外部工单没有唯一活动 Run")
    run = active[0]
    # A pooled runtime need not export a task ID. The comment must still be authored
    # by the assigned agent in this exact live Run before any workflow field is set.
    if (not run.get("id") or env.get("MULTICA_TASK_ID", run["id"]) != run["id"]
            or run.get("agent_id") != aid or run.get("issue_id") != iid
            or run.get("workspace_id") != workspace or run.get("runtime_id") != agent["runtime_id"]
            or run.get("status") != "running"):
        raise IntakeRejected("当前 Run 与外部工单、Issuebot 或运行节点不符")
    return item, run


def _parse_uuid(value):
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def submit(cli, cfg, env, *, issue_id, kind, home=None):
    from intake_handoff import publish_issuebot, resolve_label_ids
    resolved = _parse_uuid(issue_id)
    # Only canonical UUIDs take precedence over a matching issue key. UUID()
    # also accepts arbitrary hyphen placement in 32 hex digits.
    if (isinstance(issue_id, str) and resolved != issue_id.lower()
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*-\d+", issue_id)):
        named = cli("issue", "get", issue_id, "--fields", "id,identifier,workspace_id,project_id")
        if (named.get("identifier") != issue_id.upper() or named.get("workspace_id") != cfg["workspace"]
                or named.get("project_id") != cfg["project"]):
            raise IntakeRejected("工单号与工作区或项目不匹配")
        resolved = _parse_uuid(named.get("id"))
    if not resolved:
        raise IntakeRejected("缺少有效的原单编号或 UUID")
    issue_id = resolved
    if kind not in KINDS:
        raise IntakeRejected("不支持此工单类型")
    scope = cfg["native_scope"]
    aid = cfg["issuebot_agent"]["id"]
    # The single live Run and its server-side idempotency key serialize signing.
    with multica_api.uncached_reads():
        item, run = _source(cli, cfg, env, issue_id, kind)
        control = cli("issue", "get", cfg["control_issue"])
        try:
            gate = queue_drain.check_intake_control(cli, cfg["control_issue"], cfg["project"], scope,
                                                    check_holds=True, item=control)
        except queue_drain.IntakeClosed:
            if home:
                from datetime import datetime, timezone
                from deferred_intake import remember
                if remember(home, cfg, item, run, kind, control, datetime.now(timezone.utc), apply=True):
                    return dict(status="draining", deferred=True)
            raise
        if gate.get("mtw_native_activation") in ("paused", "quota_blocked"):
            raise queue_drain.IntakeClosed()
        if gate.get("mtw_dispatcher_id") != cfg["dispatcher_agent"]:
            raise IntakeRejected("调度器与安装配置不符")
        required = required_labels(kind)
        label_ids = resolve_label_ids(cli, required)
        body = _body(item, scope, kind)
        if KEY not in issue_meta(item):
            parent = run.get("trigger_comment_id")
            args = ("--parent", parent) if parent else ()
            reply = cli("issue", "comment", "add", issue_id, "--content-stdin",
                        "--idempotency-key", f"mtw-ext-{scope}-{run['id']}", *args, stdin=body)
            proof = dict(comment=reply["id"], kind=kind, agent=aid, run=run["id"])
            if not _valid_comment(cli, item, scope, proof):
                raise IntakeRejected("签收评论的作者、来源 Run 或内容不符")
            current, active = _source(cli, cfg, env, issue_id, kind)
            if active["id"] != run["id"] or KEY in issue_meta(current) or _body(current, scope, kind) != body:
                raise IntakeRejected("签收期间任务或工单已变化")
            cli("issue", "metadata", "set", issue_id, "--key", KEY, "--type", "string",
                "--value", json.dumps(proof, separators=(",", ":")))

        def verified():
            current, active = _source(cli, cfg, env, issue_id, kind)
            proof = parse_json_str(issue_meta(current).get(KEY))
            if (active["id"] != run["id"] or not isinstance(proof, dict) or proof.get("kind") != kind
                    or signed_by(cli, current, scope, cfg["project"], {aid}, pending=True) != aid):
                raise IntakeRejected("原单签收校验未通过")
            return current

        current = verified()
        if current.get("priority") in (None, "none"):
            cli("issue", "update", issue_id, "--priority", resolve_issue_priority(kind=kind), "--no-start")
        publish_issuebot(cli, issue_id, scope, label_ids, initial=current, before_source=verified)
        fresh = verified()
        if not set(required) <= issue_labels(fresh) or issue_meta(fresh).get("mtw_native_scope") != scope:
            raise IntakeRejected("原单标签或作用域未确认")
        return dict(status="queued", id=issue_id, identifier=fresh["identifier"], kind=kind)


@multica_api.restore_api_context
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue", required=True, help="当前 Run 对应的完整工单号或 UUID")
    parser.add_argument("--kind", choices=tuple(KINDS), required=True)
    args = parser.parse_args(argv)
    phase = "installation"

    def cli(*command, **kwargs):
        nonlocal phase
        phase = " ".join(command[:3] if command[1] in ("comment", "label", "metadata") else command[:2])
        return multica_api.cli(*command, **kwargs)

    cli._is_real_cli = True

    try:
        home = installed_home(__file__)
        if not home:
            raise IntakeRejected("需要已安装的 Issuebot")
        phase = "binding"
        cfg = multica_api.load(home / "native.json")["embedded"]
        multica_api.workspace_id.set(cfg["workspace"])
        phase = "request"
        result = submit(cli, cfg, os.environ, issue_id=args.issue, kind=args.kind, home=home)
    except queue_drain.IntakeClosed:
        result = {"status": "draining"}
    except IntakeRejected as exc:
        print(json.dumps({"status": "unconfirmed", "reason": str(exc)}))
        return 1
    except (ValueError, KeyError, TypeError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "unconfirmed", "phase": phase, "error": type(exc).__name__}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
