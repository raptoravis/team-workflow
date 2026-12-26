"""Password-authorized management of one shared MTW project. Never remove remote user accounts."""
import argparse
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
import unicodedata
import warnings

import workflow_credentials
from multica_api import check_scope, cli, load
from native_autopilots import PROJECT_REPORTS, TITLES, known_titles
from native_contract import (CONTROL_HOLDS, LEGACY_CI_TRIGGER, DISPATCH_TRIGGERS, MERGE_SLOT_KEY, WORK_SCHEDULE_KEY, WORK_WINDOW_KEY, matches_control,
                             scope_digest, work_schedule_summary, work_window_summary)
from workflow_admin import project_issues, require_admin

KEY = "MTW_WORKFLOW_KEY_V1 "
GRANT = "MTW_WORKFLOW_GRANT_V1 "
SLOT = "MTW_WORKFLOW_SLOT_V1 "
ROTATION = "MTW_WORKFLOW_ROTATION_V1 "
REVOKED = "MTW_WORKFLOW_KEY_REVOKED"
REQUIRED = {"backlog", "todo", "in_progress", "in_review", "done", "cancelled"}
ACTIONS = ("status", "set-password", "change-password", "revoke", "takeover", "edit", "cleanup")
# Each online update needs a fresh proof, including when reusing a saved password.
UPDATE_PURPOSE = "mtw-workflow-update-v1"
UPDATE_MAX_AGE = 900
CHALLENGE = re.compile(r"(\d+)\.([a-z0-9-]{1,40})\.([0-9a-f]{32})")
MIN_PASSWORD_LENGTH = 8


class PasswordInputError(ValueError):
    """Retryable interactive password validation error."""


class MissingPasswordError(ValueError):
    """No valid shared workflow password is active on CONTROL."""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def read_password(prompt):
    require(sys.stdin.isatty(), "密码只能在交互终端输入")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt)
        except (getpass.GetPassWarning, EOFError):
            raise ValueError("终端不能安全隐藏输入，已停止") from None
    value = unicodedata.normalize("NFC", value)
    # The derived public key and salt live in shared Multica records, so avoid trivial passwords.
    if not (MIN_PASSWORD_LENGTH <= len(value) <= 512 and value.strip() == value):
        raise PasswordInputError(f"请使用 {MIN_PASSWORD_LENGTH} 至 512 字符的独立密码，首尾不能有空格")
    return value.encode("utf-8")


def keypair(password, salt, scope):
    # Import only on password operations; existing MTW runtimes need no new dependency.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    require(isinstance(salt, str) and re.fullmatch("[0-9a-f]{32}", salt), "授权盐值异常")
    seed = hashlib.scrypt(password, salt=bytes.fromhex(salt) + canonical(scope).encode(),
                          n=2**17, r=8, p=1, maxmem=256*1024*1024, dklen=32)
    return Ed25519PrivateKey.from_private_bytes(seed)


def authenticate(scope, root, password):
    key = keypair(password, root["salt"], root.get("scope", scope))
    if not secrets.compare_digest(key.public_key().public_bytes_raw().hex(), root["public"]):
        raise PasswordInputError("授权密码不正确")
    return key


def credential_target(config, state):
    scope = state["scope"]
    identity = canonical([config.get("profile") or "", scope, state["actor"]])
    digest = hashlib.sha256(identity.encode()).hexdigest()
    project = re.sub(r"[^a-zA-Z0-9_-]", "_", scope["project"])[:64]
    return f"Multica/MTW/{project}/{digest}"


def saved_signer(config, state, key):
    """Only reuse credentials after checking the live actor and active CONTROL record."""
    target = credential_target(config, state)
    password = workflow_credentials.read(target)
    if not password:
        return None
    try:
        return authenticate(state["scope"], key, password)
    except PasswordInputError:
        workflow_credentials.forget(target)
        return None
    finally:
        del password


def proof(scope, root, revision, manager):
    return canonical(dict(purpose="mtw-workflow-manager-v1", scope=root.get("scope", scope), root=root["id"],
                          slot=root["slot"], revision=revision, manager=manager)).encode()


def verified_manager(scope, root, slot):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    body = slot["content"]
    if not body.startswith(GRANT):
        return None
    try:
        data = json.loads(body[len(GRANT):])
        manager = data["manager"]
        require(isinstance(manager, str) and manager, "接管身份异常")
        public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(root["public"]))
        public.verify(bytes.fromhex(data["signature"]), proof(scope, root, slot["revision"], manager))
        return manager
    except (InvalidSignature, KeyError, ValueError, TypeError):
        return None


def read_thread(api, control, comment_id):
    listing = api("issue", "comment", "list", control, "--thread", comment_id, "--full")
    rows = listing["comments"] if isinstance(listing, dict) and "comments" in listing else listing
    found = [row for row in rows if row["id"] == comment_id and row["issue_id"] == control]
    require(len(found) == 1 and type(found[0]["revision"]) is int and found[0]["revision"] > 0
            and not found[0].get("parent_id") and not found[0].get("content_truncated"), "无法核实授权记录")
    return found[0]


def personal(row, owner):
    return (row.get("author_id") == owner and row.get("author_type") in ("member", "user")
            and not row.get("source_task_id") and not row.get("parent_id"))


def anchors(api, scope):
    # Any workspace admin may edit another user's comment. Never trust an edited
    # key, even when its original author still displays as the installer.
    result = []
    listing = api("issue", "comment", "list", scope["control"], "--roots-only", "--full")
    rows = listing["comments"] if isinstance(listing, dict) and "comments" in listing else listing
    for row in rows:
        if not personal(row, scope["owner"]) or not row.get("content", "").startswith(KEY):
            continue
        current = read_thread(api, scope["control"], row["id"])
        if not personal(current, scope["owner"]) or current["revision"] != 1 or not current["content"].startswith(KEY):
            continue
        value = json.loads(current["content"][len(KEY):])
        base_scope = {k: v for k, v in scope.items() if k != "explore"}
        require(value["scope"] in (scope, base_scope) and re.fullmatch("[0-9a-f]{64}", value["public"])
                and isinstance(value["slot"], str) and value["slot"], "授权记录与当前工作流不符")
        result.append(dict(value, id=current["id"]))
    return result


def rotation_proof(scope, current, revision, successor):
    return canonical(dict(purpose="mtw-workflow-rotation-v1", scope=current.get("scope", scope), root=current["id"],
                          slot=current["slot"], revision=revision, successor=successor)).encode()


def active_key(api, scope, anchor):
    """Follow signed transitions from the immutable owner record. Never fall back to an old key."""
    key_scope = anchor.get("scope", scope)
    current, seen = anchor, set()
    while True:
        require(current["slot"] not in seen, "密码轮换记录循环，请原管理员重设")
        seen.add(current["slot"])
        slot = read_thread(api, scope["control"], current["slot"])
        body = slot["content"]
        if slot["revision"] == 1 and body.startswith(SLOT):
            return current, slot, None
        if body.startswith(GRANT):
            manager = verified_manager(key_scope, current, slot)
            return (current, slot, manager) if manager else (None, None, None)
        require(body.startswith(ROTATION), "授权记录已变化，请原管理员重设")
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        try:
            record = json.loads(body[len(ROTATION):])
            successor = record["successor"]
            public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(current["public"]))
            public.verify(bytes.fromhex(record["signature"]),
                          rotation_proof(key_scope, current, slot["revision"], successor))
            require(set(successor) == {"actor", "public", "salt", "slot"}
                    and re.fullmatch("[0-9a-f]{64}", successor["public"])
                    and re.fullmatch("[0-9a-f]{32}", successor["salt"])
                    and isinstance(successor["slot"], str) and successor["slot"], "无效后继授权记录")
        except (InvalidSignature, ValueError, KeyError, TypeError):
            raise ValueError("密码轮换记录校验失败，请原管理员重设") from None
        current = dict(successor, id=slot["id"], scope=key_scope)


def roots(api, scope):
    """Expose only the effective key to cleanup, including its interruption receipts."""
    records = anchors(api, scope)
    if not records:
        return []
    require(len(records) == 1, "授权记录冲突，请原管理员撤销后重设")
    key, _, _ = active_key(api, scope, records[0])
    return [key] if key else []


def shared_rule_titles(lane, project, *, uninstall=False):
    # Retired CI/scan/test/qa_handoff and renamed QA rules keep their original titles until upgraded or uninstalled.
    if uninstall or lane in ("ci", "scan", "test", "qa_handoff"):
        return known_titles(lane, project)
    if lane == "qa":
        return {
            TITLES["qa"],
            "mtw:Dispatchbot派发QA探索提单",
            "mtw:Dispatchbot派发QA提单",
            "mtw:Dispatchbot派发QA",
        }
    return {TITLES[lane]}


def shared_rule(api, scope, lane, *, uninstall=False):
    """Only a state toggle on an existing, scoped, installer-created rule."""
    require(lane in TITLES, "未知的 MTW 规则")
    result = api("autopilot", "list")
    listing = result["autopilots"]
    require(result.get("total", len(listing)) == len(listing), "自动化清单不完整")
    titles = shared_rule_titles(lane, scope["project"], uninstall=uninstall)
    matches = [r for r in listing if r["project_id"] == scope["project"] and r["title"] in titles]
    require(len(matches) == 1, "未找到唯一的托管规则")
    rid = matches[0]["id"]
    rule = api("autopilot", "get", rid)["autopilot"]
    marker = LEGACY_CI_TRIGGER if lane == "ci" else DISPATCH_TRIGGERS.get(lane, "MTW_NATIVE_" + lane.upper())
    expected = dict(id=rid, workspace_id=scope["workspace"], project_id=scope["project"], title=matches[0]["title"],
                    created_by_type="member", created_by_id=scope["owner"], execution_mode="run_only",
                    assignee_type="agent")
    allowed_assignees = {scope["dispatcher"]}
    if lane in ("qa", "qa_handoff") and scope.get("explore"):
        allowed_assignees.add(scope["explore"])
    require(all(rule.get(k) == v for k, v in expected.items())
            and rule.get("status") in ("active", "paused") and rule.get("assignee_id")
            and rule.get("description", "").startswith(marker + " " + scope["native"] + " ")
            and ((lane != "ci" and lane not in DISPATCH_TRIGGERS) or rule["assignee_id"] in allowed_assignees),
            "自动化身份变化，禁止修改")
    return dict(id=rid, lane=lane, title=rule["title"], status=rule["status"], agent=rule["assignee_id"],
                prompt=hashlib.sha256(rule["description"].encode()).hexdigest())


def inspect(api, config, *, owner_action=False, owner_reset=False, lane=None, uninstall=False):
    actor = api("user", "profile", "get")["id"]
    require_admin(api("workspace", "member", "list"), actor)
    project, workspace = config["project"], config["workspace"]
    bound = api("project", "workflow", "get", project)
    if bound["uses_default"] and uninstall:
        from shared_cleanup import detached
        return detached(api, config, actor)
    require(not bound["uses_default"], "默认工作流不支持密码委托")
    wid = bound["workflow"]["id"]
    workflow = api("workflow", "get", wid)
    owner = workflow.get("owner_id")
    require(owner and workflow["id"] == wid and workflow["workspace_id"] == workspace
            and workflow["name"] == "mtw:QA-Dev-Verify " + project and set(workflow["project_ids"]) == {project},
            "仅允许操作本项目独占的 MTW 工作流")
    if owner_action:
        require(actor == owner, "只有原安装管理员可以首次设置、重置或撤销密码")
    controls = [r for r in project_issues(config, api) if (r.get("metadata") or {}).get("mtw_dispatcher_id")]
    require(len(controls) == 1, "无法唯一确认项目 CONTROL")
    cid = controls[0]["id"]
    item = api("issue", "get", cid)
    meta = item.get("metadata") or {}
    native = meta.get("mtw_native_scope")
    require(native and matches_control(item, cid, project, native) and item["workspace_id"] == workspace
            and item.get("creator_type") == "member" and item.get("creator_id") == owner
            and meta.get("mtw_dispatcher_id") and not meta.get("mtw_admin_transfer"), "CONTROL 与工作流归属不一致")
    explore = meta.get("mtw_explore_id")
    if config.get("control_issue"):
        embedded_cfg = config.get("embedded") or {}
        require(cid == config["control_issue"] and native == scope_digest(config)
                and owner == config.get("owner") and meta["mtw_dispatcher_id"] == embedded_cfg.get("dispatcher_agent")
                and (not explore or not embedded_cfg.get("explore_agent") or explore == embedded_cfg.get("explore_agent")),
                "本地套件与项目身份不匹配")
    scope = dict(workspace=workspace, project=project, workflow=wid, owner=owner,
                 control=cid, native=native, dispatcher=meta["mtw_dispatcher_id"])
    if explore:
        scope["explore"] = explore
    records = anchors(api, scope)
    state = dict(actor=actor, scope=scope, workflow=workflow, keys=records, manager=None,
                 busy=bool(MERGE_SLOT_KEY in meta or any(meta.get(k) for k in CONTROL_HOLDS)))
    if lane:
        state["rule"] = shared_rule(api, scope, lane)
        if lane in PROJECT_REPORTS:
            state["held"] = meta.get("mtw_native_activation") == "quota_blocked"
        else:
            now_utc = datetime.now(timezone.utc)
            window = work_window_summary(meta.get(WORK_WINDOW_KEY), now=now_utc)
            schedule = work_schedule_summary(meta.get(WORK_SCHEDULE_KEY), now=now_utc)
            schedule_blocked = bool(schedule and (
                schedule.get("state") == "invalid"
                or (not window and schedule.get("enabled") and not schedule.get("in_window"))
            ))
            state["held"] = (
                meta.get("mtw_native_activation") in ("paused", "quota_blocked")
                or (meta.get("mtw_native_operator_hold") == "protection" and bool(meta.get("mtw_native_protection")))
                or schedule_blocked
                or bool(window and (window["state"] != "armed" or window.get("expired")))
            )
    if owner_action or (owner_reset and actor == owner) or not records:
        return state
    require(len(records) == 1, "授权记录冲突，请原管理员撤销后重设")
    key, slot, manager = active_key(api, scope, records[0])
    state.update(keys=[key] if key else [], revision=slot["revision"] if slot else None, manager=manager)
    return state


def create_record(api, scope, body, *, author=None):
    author = author or scope["owner"]
    cid = scope["control"]
    api("issue", "comment", "add", cid, "--content-stdin", stdin=body)
    listing = api("issue", "comment", "list", cid, "--roots-only", "--full")
    rows = listing["comments"] if isinstance(listing, dict) and "comments" in listing else listing
    ids = [r["id"] for r in rows if r.get("content") == body and personal(r, author)]
    require(len(ids) == 1, "未确认授权记录写入，请先检查当前状态")
    fresh = read_thread(api, cid, ids[0])
    require(fresh["revision"] == 1 and fresh["content"] == body and personal(fresh, author),
            "授权记录已变化")
    return ids[0]


def replace(api, scope, cid, revision, body):
    api("issue", "comment", "update", cid, "--expected-revision", str(revision), "--content-stdin", stdin=body)
    fresh = read_thread(api, scope["control"], cid)
    require(fresh["content"] == body and fresh["revision"] == revision + 1, "授权更新未确认，请先查询状态")


def edit_plan(workflow, description, order):
    changes = {}
    if description is not None:
        require(description.strip() and len(description) <= 4096, "工作流说明不能为空或超过 4096 字符")
        changes["description"] = description
    if order is not None:
        steps = workflow["steps"]
        indexed = {step["status_key"]: step for step in steps}
        require(len(steps) == len(indexed) == len(order) and set(order) == set(indexed)
                and REQUIRED <= set(order), "只允许调整现有列的顺序，禁止移除、复制或新增状态")
        require(all((step.get("handler") or {}).get("type", "none") == "none"
                    and not step.get("next_status_key") for step in steps), "存在额外交接配置，禁止覆盖")
        changes["steps"] = [indexed[key] for key in order]
    require(changes, "edit 需要 --description 或 --order")
    return changes


def update_workflow(api, state, changes):
    if "rule" in changes:
        rule = state["rule"]
        api("autopilot", "update", rule["id"], "--status", changes["status"])
        require(shared_rule(api, state["scope"], rule["lane"]) == dict(rule, status=changes["status"]),
                "自动化状态未确认，请核查实际状态")
        return
    wid = state["scope"]["workflow"]
    args = ["workflow", "update", wid]
    if "description" in changes:
        args.extend(("--description", changes["description"]))
    with tempfile.TemporaryDirectory() as tmp:
        if "steps" in changes:
            path = Path(tmp) / "steps.json"
            path.write_text(canonical(changes["steps"]), encoding="utf8")
            args.extend(("--steps-file", str(path)))
        api(*args)
    saved = api("workflow", "get", wid)
    require(saved.get("id") == wid and saved.get("owner_id") == state["scope"]["owner"]
            and all(saved.get(k) == v for k, v in changes.items()), "修改未能回读确认，请检查工作流")


def fingerprint(state, action, changes):
    relevant = {k: state.get(k) for k in ("scope", "actor", "keys", "revision", "manager")}
    if action in ("edit", "cleanup"):
        relevant["workflow"] = state["workflow"]
        relevant["rule"] = state.get("rule")
        relevant["held"] = state.get("held")
    return hashlib.sha256(canonical([action, changes, relevant]).encode()).hexdigest()


def manage(config, action, *, api=cli, apply=False, confirm=None, description=None, order=None,
           lane=None, status=None, target_user=None, whole_workflow=False):
    require(action in ACTIONS, "未知操作")
    if action == "cleanup":
        require((target_user is None and whole_workflow is True) or (bool(target_user) and whole_workflow is False), "清理须明确指定 --target-user 或 --whole-workflow")
    else:
        require(target_user is None and not whole_workflow, "清理范围只能用于 cleanup")
    require(action == "edit" or all(v is None for v in (description, order, lane, status)), "只有 edit 可以修改工作流")
    require((lane is None and status is None) or (lane in TITLES and lane != "ci" and status in ("active", "paused")
            and description is None and order is None), "规则状态须单独修改")
    checks = dict(owner_action=action == "revoke", owner_reset=action == "set-password",
                  lane=lane, uninstall=whole_workflow)
    state = inspect(api, config, **checks)
    actor, scope = state["actor"], state["scope"]
    records = state["keys"]
    is_owner = actor == scope["owner"]
    if action == "takeover":
        require(not is_owner, "当前账号已经是原安装管理员")
    rotate = action == "change-password" or (action == "set-password" and not is_owner)
    owner_action = action == "revoke" or (action == "set-password" and is_owner)
    # Every online edit needs the valid password, including the installer's own.
    requires_password = rotate or action in ("takeover", "cleanup", "edit")
    if requires_password:
        require(len(records) == 1, "尚未设置有效授权密码，请联系原安装管理员")
    if action == "cleanup":
        from shared_cleanup import plan, execute
        changes = plan(api, state, target_user)
    elif lane:
        require(state["rule"]["status"] != status, "规则已处于目标状态")
        require(status != "active" or not state["held"], "不能绕过暂停、配额保护或工作窗口")
        changes = dict(rule=lane, rule_id=state["rule"]["id"], before=state["rule"]["status"], status=status)
    else:
        changes = edit_plan(state["workflow"], description, order) if action == "edit" else {}
    result = dict(action=action, actor=actor, workflow=scope["workflow"], owner=scope["owner"],
                  enabled=len(records) == 1, requires_password=requires_password)
    if owner_action or rotate:
        result["impact"] = ("设置新密码，旧密码和现有接管授权将失效" if action != "revoke"
                            else "撤销授权密码和现有接管授权")
    else:
        result["manager"] = state["manager"]
    if action == "status":
        result["order"] = [s["status_key"] for s in state["workflow"]["steps"]]
        return result
    if action == "edit":
        require(not state["busy"], "合并或维护中，请待原流程收尾")
    expected = fingerprint(state, action, changes)
    if not apply:
        issued = str(int(time.time()))
        token = hashlib.sha256((issued + expected).encode()).hexdigest()
        return dict(result, changes=changes, confirm=issued + "." + token)
    issued, _, token = (confirm or "").partition(".")
    require(issued.isdecimal() and 0 <= time.time() - int(issued) < 600
            and token == hashlib.sha256((issued + expected).encode()).hexdigest(), "请重新预览并核对目标和账号")
    # A one-off edit by another admin, takeover, cleanup and rotation always need manual input.
    remember_edit = action == "edit" and (is_owner or actor == state["manager"])
    previous = first = None
    try:
        if requires_password:
            signer = saved_signer(config, state, records[0]) if remember_edit else None
            if signer is None:
                previous = read_password("输入当前授权密码：")
                signer = authenticate(scope, records[0], previous)
        if action == "set-password" or rotate:
            first = read_password("设置新授权密码：")
            if rotate and secrets.compare_digest(previous, first):
                raise PasswordInputError("新密码不能与当前密码相同")
            if not secrets.compare_digest(first, read_password("再次输入：")):
                raise PasswordInputError("两次密码不一致")
            salt = secrets.token_hex(16)
            key_derivation_scope = records[0].get("scope", scope) if rotate else scope
            public = keypair(first, salt, key_derivation_scope).public_key().public_bytes_raw().hex()
        current = inspect(api, config, **checks)
        require(fingerprint(current, action, changes) == expected and (action != "edit" or not current["busy"]),
                "操作期间角色、授权、工作流或运行状态发生变化")
        if remember_edit and previous is not None:
            workflow_credentials.save(credential_target(config, state), previous)
    finally:
        del previous
    if action == "cleanup":
        require(plan(api, current, target_user) == changes, "清理目标发生变化，请重新预览")
        return dict(result, applied=True, cleanup=execute(api, current, changes, signer))
    if rotate:
        root, revision = records[0], state["revision"]
        # Prepare a fresh, unprivileged slot before committing the transition.
        # A revision conflict leaves only an unreferenced slot, never two active passwords.
        slot = create_record(api, scope, SLOT + secrets.token_hex(16), author=actor)
        successor = dict(actor=actor, public=public, salt=salt, slot=slot)
        signature = signer.sign(rotation_proof(scope, root, revision + 1, successor)).hex()
        require(fingerprint(inspect(api, config), action, changes) == expected,
                "改密期间账号、权限或授权记录发生变化")
        replace(api, scope, root["slot"], revision,
                ROTATION + canonical(dict(successor=successor, signature=signature)))
        updated = inspect(api, config)
        require(updated["keys"] and updated["keys"][0]["slot"] == slot
                and updated["keys"][0]["public"] == public and updated["manager"] is None, "改密未确认，请先核对授权状态")
        result.update(enabled=True, manager=None)
    elif owner_action:
        if action == "set-password":
            slot = create_record(api, scope, SLOT + secrets.token_hex(16))
            create_record(api, scope, KEY + canonical(dict(scope=scope, salt=salt, public=public, slot=slot)))
        for root in records:
            replace(api, scope, root["id"], 1, REVOKED)
        updated = inspect(api, config, owner_action=True)
        require(len(updated["keys"]) == int(action == "set-password"), "请核对原管理员授权状态")
        result.update(enabled=bool(updated["keys"]), manager=None)
    elif action == "takeover":
        root, revision = records[0], state["revision"]
        signature = signer.sign(proof(scope, root, revision + 1, actor)).hex()
        replace(api, scope, root["slot"], revision, GRANT + canonical(dict(manager=actor, signature=signature)))
        require(inspect(api, config)["manager"] == actor, "接管未确认")
        result["manager"] = actor
    else:
        update_workflow(api, state, changes)
    if is_owner and action in ("set-password", "change-password"):
        # Persist a new password only after CONTROL confirms the write for this account.
        require(updated["actor"] == actor and updated["scope"] == scope and updated["keys"][0]["public"] == public
                and updated["keys"][0]["salt"] == salt,
                "新授权记录与当前账号或工作流不符")
        workflow_credentials.save(credential_target(config, state), first)
    elif action == "revoke" or rotate:
        workflow_credentials.forget(credential_target(config, state))
    return dict(result, applied=True)


def update_challenge(purpose):
    challenge = f"{int(time.time())}.{purpose}.{secrets.token_hex(16)}"
    require(CHALLENGE.fullmatch(challenge), "授权用途异常")
    return challenge


def check_challenge(challenge):
    match = CHALLENGE.fullmatch(challenge or "")
    require(match and 0 <= time.time() - int(match[1]) < UPDATE_MAX_AGE, "授权请求无效或已过期，请重新运行本次更新")
    return match[2]


def effective_key(api, config, *, expected_actor=None):
    """The single valid key and an actor allowed to manage this workflow."""
    state = inspect(api, config)
    require(expected_actor is None or state["actor"] == expected_actor, "当前账号与预览账号不一致，请重新预览")
    if len(state["keys"]) != 1:
        raise MissingPasswordError("尚未设置有效的共享工作流授权密码，已拒绝更新线上设置")
    require(state["actor"] in (state["scope"]["owner"], state["manager"]),
            "只有原安装管理员或经密码授权的接管管理员可以更新线上设置")
    return state, state["keys"][0]


def update_message(key, challenge, actor):
    return canonical(dict(purpose=UPDATE_PURPOSE, scope=key.get("scope"), root=key["id"], slot=key["slot"],
                          public=key["public"], challenge=challenge, actor=actor)).encode()


def write_proof(out, proof):
    out = Path(out)
    require(out.parent.is_dir() and not out.is_symlink(), "授权凭据路径异常")
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(canonical(proof), encoding="utf-8")
    os.replace(tmp, out)


def sign_update(config, challenge, out, *, api=cli, attempts=5, saved_only=False, expected_actor=None):
    """Sign this request with a verified password. A cache miss never prompts in saved-only mode."""
    check_challenge(challenge)
    state, key = effective_key(api, config, expected_actor=expected_actor)
    signer = saved_signer(config, state, key)
    if signer is None:
        if saved_only:
            return dict(action="authorize", signed=False)
        if workflow_credentials.enabled():
            print("验证成功后将尝试把密码保存到系统凭据库，后续线上更新自动验密。")
        for attempt in range(attempts):
            password = None
            try:
                password = read_password("输入共享工作流授权密码以确认本次线上更新：")
                signer = authenticate(state["scope"], key, password)
                if workflow_credentials.enabled():
                    # The CLI account or CONTROL may have changed while the terminal was open.
                    current, active = effective_key(api, config, expected_actor=state["actor"])
                    require(current["scope"] == state["scope"] and active == key, "输入期间工作流或授权记录发生变化")
                    check_challenge(challenge)
                    workflow_credentials.save(credential_target(config, state), password)
                break
            except PasswordInputError as exc:
                print(exc)
                if attempt == attempts - 1:
                    raise ValueError("授权密码验证失败次数过多，已拒绝更新线上设置") from None
            finally:
                del password
    check_challenge(challenge)
    signature = signer.sign(update_message(key, challenge, state["actor"])).hex()
    write_proof(out, dict(challenge=challenge, root=key["id"], actor=state["actor"], signature=signature))
    return dict(action="authorize", signed=True)


def verify_update(config, challenge, proof, *, api=cli):
    """Accept an update only with a fresh signature from the currently valid password."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    purpose = check_challenge(challenge)
    state, key = effective_key(api, config)
    require(isinstance(proof, dict) and proof.get("challenge") == challenge and proof.get("root") == key["id"]
            and proof.get("actor") == state["actor"], "授权凭据与本次更新不符，已拒绝更新线上设置")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key["public"])).verify(
            bytes.fromhex(proof["signature"]), update_message(key, challenge, state["actor"]))
    except (InvalidSignature, KeyError, ValueError, TypeError):
        raise ValueError("授权凭据签名无效，已拒绝更新线上设置") from None
    return dict(valid=True, purpose=purpose, actor=state["actor"])


def ensure_password(config, *, api=cli):
    """Installer-only mandatory first password. Never resets an existing one."""
    preview = manage(config, "set-password", api=api)
    if preview.get("enabled"):
        print("共享工作流授权密码已设置。")
        return False
    print(f"必须设置共享工作流授权密码（{MIN_PASSWORD_LENGTH}–512 字符）。每次更新线上设置都要验密。"
          "密码仅在终端隐藏输入，不上传。")
    if workflow_credentials.enabled():
        print("设置成功后将尝试把密码保存到系统凭据库，后续线上更新自动验密。")
    while True:
        try:
            manage(config, "set-password", api=api, apply=True, confirm=preview["confirm"])
            print("共享工作流授权密码已设置，验签记录已写入 CONTROL。")
            return True
        except PasswordInputError as exc:
            print(exc)
        # Confirm tokens expire after 600 s; every retry starts from a fresh preview.
        preview = manage(config, "set-password", api=api)
        if preview.get("enabled"):
            return False


def authorize(config, *, challenge=None, out=None, api=cli, saved_only=False, expected_actor=None):
    if saved_only:
        require(challenge and out, "--saved-only 需要 --challenge 和 --out")
        try:
            return sign_update(config, challenge, out, api=api, saved_only=True, expected_actor=expected_actor)
        except MissingPasswordError:
            return dict(action="authorize", enabled=False, signed=False)
    require(sys.stdin.isatty(), "密码只能在交互终端输入")
    require(bool(challenge) == bool(out), "--challenge 与 --out 须同时指定")
    if challenge:
        # Online updates must verify an already-configured valid password; never create one on the fly.
        return sign_update(config, challenge, out, api=api, expected_actor=expected_actor)
    created = ensure_password(config, api=api)
    return dict(action="authorize", created=created)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=(*ACTIONS, "authorize", "verify-update"),
                        help="authorize：在本终端设置（首次）并验证密码，为一次线上更新签发凭据；verify-update：核验该凭据")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--workspace")
    parser.add_argument("--project")
    parser.add_argument("--profile", help="Multica CLI 配置名，authorize 和 verify-update 可覆盖原套件的配置名")
    parser.add_argument("--description")
    cleanup = parser.add_mutually_exclusive_group()
    cleanup.add_argument("--target-user", help="仅归档 self 或指定工作区成员 UUID 名下的本项目执行节点")
    cleanup.add_argument("--whole-workflow", action="store_true", help="卸载当前项目的整套共享工作流")
    parser.add_argument("--rule", choices=sorted(set(TITLES) - {"ci"}))
    parser.add_argument("--rule-status", choices=("active", "paused"))
    parser.add_argument("--order", help="现有状态键的完整顺序，以英文逗号分隔")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm")
    parser.add_argument("--challenge", help="authorize/verify-update：本次更新的授权请求")
    parser.add_argument("--expected-actor", help="authorize 签发更新凭据前核对的预览账号 ID")
    parser.add_argument("--out", type=Path, help="authorize：授权凭据写入路径")
    parser.add_argument("--saved-only", action="store_true", help="authorize 仅尝试本机保存的密码，未命中时不弹窗、不读取输入")
    parser.add_argument("--proof-file", type=Path, help="verify-update：授权凭据路径")
    parser.add_argument("--status-file", type=Path, help="弹出密码窗口完成时写入结束信号路径")
    parser.add_argument("--pause", action="store_true", help="结束后等待回车再退出（用于弹出的密码窗口）")
    args = parser.parse_args(argv)
    if args.saved_only and args.action != "authorize":
        parser.error("--saved-only 仅用于 authorize")
    if args.expected_actor is not None and (args.action != "authorize" or not args.challenge):
        parser.error("--expected-actor 仅用于 authorize --challenge")
    if args.state_dir:
        if args.workspace or args.project or (args.profile is not None and args.action not in ("authorize", "verify-update")):
            parser.error("原套件和显式工作区参数不能混用")
        config = load(args.state_dir / "native.json")
        if args.profile is not None:
            config["profile"] = args.profile or None
    else:
        if not args.workspace or not args.project:
            parser.error("指定 --state-dir 或 --workspace 和 --project")
        config = dict(workspace=args.workspace, project=args.project, profile=args.profile)
    check_scope(config)
    if args.action == "authorize":
        print(json.dumps(authorize(config, challenge=args.challenge, out=args.out, saved_only=args.saved_only,
                                   expected_actor=args.expected_actor),
                         ensure_ascii=False))
        return
    if args.action == "verify-update":
        require(args.challenge and args.proof_file, "verify-update 需要 --challenge 和 --proof-file")
        proof = json.loads(args.proof_file.read_text(encoding="utf-8"))
        print(json.dumps(verify_update(config, args.challenge, proof), ensure_ascii=False))
        return
    print(json.dumps(manage(config, args.action, apply=args.apply, confirm=args.confirm,
                            description=args.description, order=args.order.split(",") if args.order else None,
                            lane=args.rule, status=args.rule_status, target_user=args.target_user,
                            whole_workflow=args.whole_workflow),
                     ensure_ascii=False, indent=2))


def _status_file_from_argv(argv):
    for i, item in enumerate(argv):
        if item == "--status-file" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if item.startswith("--status-file="):
            return Path(item.split("=", 1)[1])
    return None


def _write_status(path, ok, error=None):
    if path is None:
        return
    try:
        if path.parent.is_dir() and not path.is_symlink():
            payload = dict(ok=ok) if ok else dict(ok=False, error=error or "")
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(canonical(payload), encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        pass


def entry(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    status_file = _status_file_from_argv(argv)
    error = None
    try:
        main(argv)
    except ImportError:
        error = "加密依赖不可用，请使用独立环境安装 requirements-workflow-access.txt"
    except KeyboardInterrupt:
        error = "已取消"
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        error = str(exc)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            error = str(exc.code)
    _write_status(status_file, ok=error is None, error=error)
    if "--pause" in argv:
        if error:
            print(error)
        try:
            input("按回车关闭此窗口…")
        except (KeyboardInterrupt, EOFError):
            pass
    if error:
        sys.exit(error)


if __name__ == "__main__":
    entry()
