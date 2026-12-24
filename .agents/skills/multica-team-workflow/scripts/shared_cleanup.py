"""Password-confirmed cleanup of scoped Multica resources, never member machines."""
import hashlib
import json

from issue_views import VIEW_LABELS, _effective_view_labels, validate_view
from multica_api import hydrate_instructions
from native_autopilots import TITLES, TERMINAL
from native_contract import (BOT_PAUSE_PREFIX, LEGACY_EXPLORE_LABEL, MERGE_SLOT_KEY, matches_control, scope_digest)
from setup_workflow import INACTIVE, matches_scope
from workflow_admin import project_issues, project_rules, require_admin
from workflow_access import canonical, require, roots, shared_rule, shared_rule_titles

WORKERS = {"dev", "qa", "review", "verify"}
ADMINS = {"dispatch", "explore", "scan", "feature", "test", "testcase", "general", "issue"}
RECEIPT = "mtw_uninstall_v1"


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def node(agent, scope):
    text = agent.get("instructions") or ""
    markers = [s[10:] for s in text.splitlines() if s.startswith("MTW_SCOPE ")]
    if len(markers) != 1 or agent.get("workspace_id") != scope["workspace"]:
        return None
    try:
        version, workspace, project, repo, branch, name, role = json.loads(markers[0])
    except (TypeError, ValueError):
        return None
    config = dict(workspace=workspace, project=project, repository=repo, branch=branch, workflow_version=version)
    if (workspace != scope["workspace"] or project != scope["project"] or scope_digest(config) != scope["native"]
            or agent["name"] != name or not agent.get("owner_id") or not agent.get("runtime_id")):
        return None
    clean_text = text.removeprefix(INACTIVE + "\n")
    require(role in WORKERS | ADMINS and matches_scope(config, dict(agent, instructions=clean_text), role), "节点角色或版本无法核实")
    lines = set(text.splitlines())
    if role in WORKERS:
        expected_markers = {"MTW_NATIVE_WORKER 1"}
    elif role == "dispatch":
        expected_markers = {"MTW_NATIVE_DISPATCHER 1"}
    elif role in ("feature", "scan"):
        expected_markers = {"MTW_NATIVE_FEATUREBOT 1", "MTW_NATIVE_SCANBOT 1"}
    elif role in ("testcase", "test"):
        expected_markers = {"MTW_NATIVE_TESTCASEBOT 1", "MTW_NATIVE_TESTBOT 1"}
    else:
        expected_markers = {f"MTW_NATIVE_{role.upper()}BOT 1"}
    require(bool(lines & expected_markers), "节点缺少 MTW 身份标记")
    if role in ADMINS:
        require(agent["owner_id"] == scope["owner"], "管理节点不属于原安装管理员")
    if role == "dispatch":
        require(agent["id"] == scope["dispatcher"], "出现其他 Dispatch，禁止清理")
    if role == "explore" and scope.get("explore"):
        require(agent["id"] == scope["explore"], "出现其他 Explore，禁止清理")
    return dict(id=agent["id"], owner=agent["owner_id"], role=role, name=name,
                runtime=agent["runtime_id"], instructions=digest(text))


def idle(api, agent):
    require(agent["status"] == "idle", f"节点仍在运行或不可用 {agent['name']}")
    tasks = api("agent", "tasks", agent["id"], "--limit", "200")
    require(isinstance(tasks, list) and all(t.get("agent_id") == agent["id"] and t["status"] in TERMINAL for t in tasks),
            f"节点仍有活动任务 {agent['name']}")


def control(api, scope):
    item = api("issue", "get", scope["control"])
    meta = item["metadata"]
    require(matches_control(item, scope["control"], scope["project"], scope["native"])
            and item["workspace_id"] == scope["workspace"] and item.get("creator_type") == "member"
            and item.get("creator_id") == scope["owner"] and meta.get("mtw_dispatcher_id") == scope["dispatcher"]
            and (not scope.get("explore") or meta.get("mtw_explore_id") == scope["explore"])
            and meta.get("mtw_native_scope") == scope["native"], "CONTROL 身份已变化")
    require(not meta.get("mtw_admin_transfer") and not meta.get("mtw_native_maintenance")
            and not meta.get("mtw_native_ci_intake") and MERGE_SLOT_KEY not in meta, "存在维护、移交、CI 接单或合并票据")
    return meta


def recheck(api, state, *, bound=True):
    scope = state["scope"]
    require(api("user", "profile", "get")["id"] == state["actor"], "登录身份发生变化")
    require_admin(api("workspace", "member", "list"), state["actor"])
    binding = api("project", "workflow", "get", scope["project"])
    if bound:
        require(not binding["uses_default"] and binding["workflow"]["id"] == scope["workflow"],
                "项目已切换工作流，停止清理")
    else:
        require(binding["uses_default"], "项目未恢复默认流程")
    meta = control(api, scope)
    require(roots(api, scope) == state["keys"] and len(state["keys"]) == 1, "密码已撤销或变更")
    return meta


def released(api, scope, ids, whole):
    for item in project_issues(scope, api):
        meta = item.get("metadata") or {}
        if meta.get("mtw_dispatcher_id") and item["id"] != scope["control"]:
            raise ValueError("存在其他 CONTROL")
        if item.get("status") not in ("done", "cancelled", "canceled") and item.get("assignee_id") in ids:
            raise ValueError("执行节点仍有未结束工单 " + item["id"])
        if meta.get("mtw_native_scope") != scope["native"]:
            continue
        pending = meta.get("mtw_ticket") and meta["mtw_ticket"] != meta.get("mtw_consumed")
        if pending or meta.get("mtw_native_handoff"):
            claim = json.loads(meta.get("mtw_native_claim") or "{}")
            require(not whole and claim.get("agent") and claim["agent"] not in ids, "仍有未交接票据 " + item["id"])


def views(api, scope):
    inventory = api("view", "list")
    candidates = [v for v in inventory if v.get("scope_id") == scope["project"] and v["name"] in VIEW_LABELS
                  and v.get("owner_id") == scope["owner"] and v.get("visibility") == "workspace"]
    if not candidates:
        return []
    raw_labels = [x for x in api("label", "list") if x.get("resource_type", "issue") == "issue"]
    label_map = {}
    duplicate_labels = set()
    for row in raw_labels:
        if row["name"] in label_map:
            duplicate_labels.add(row["name"])
        label_map[row["name"]] = row["id"]
    result = []
    for view in candidates:
        base_names = list(VIEW_LABELS[view["name"]])
        require(all(n in label_map and n not in duplicate_labels for n in base_names), "共享视图的标签归属不明确")
        live_view = api("view", "get", view["id"])
        live_filters = (live_view.get("query") or {}).get("labelFilters") or []
        effective_names = _effective_view_labels(base_names, label_map, duplicate_labels)
        legacy_id = label_map.get(LEGACY_EXPLORE_LABEL)
        use_names = effective_names if (legacy_id and legacy_id in live_filters) else base_names
        ids = [label_map[n] for n in use_names]
        query = dict(labelFilters=ids)
        if view["name"] == "mtw:业务看板":
            query["negatedFilters"] = ["label"]
        entry = dict(id=view["id"], name=view["name"], details=dict(query=query))
        validate_view(live_view, entry, scope)
        result.append(entry)
    require(len({r["name"] for r in result}) == len(result), "同名共享视图重复")
    return sorted(result, key=lambda x: x["id"])


def rules(api, scope, targets, whole):
    listed = project_rules(api, scope["project"])
    inventory = api("autopilot", "list")
    require(len(inventory["autopilots"]) == inventory.get("total", len(inventory["autopilots"])), "自动化清单不完整")
    managed = {r["id"] for r in listed} if whole else set()
    for r in inventory["autopilots"]:
        if r.get("assignee_id") in targets:
            require(r["id"] in managed, "目标节点仍被其他自动化使用")
    result = []
    if whole:
        for row in listed:
            lane = next((key for key in TITLES if row["title"] in shared_rule_titles(key, scope["project"], uninstall=True)), None)
            require(lane, "存在无法识别的托管规则")
            rule = shared_rule(api, scope, lane, uninstall=True)
            if lane.startswith("general_"):
                allowed_roles = {"general"}
            elif lane == "scan":
                allowed_roles = {"feature", "scan"}
            elif lane == "test":
                allowed_roles = {"testcase", "test"}
            elif lane in ("qa", "qa_handoff"):
                allowed_roles = {"explore", "dispatch"}
            else:
                allowed_roles = {"dispatch"}
            require(rule["id"] == row["id"] and targets.get(rule["agent"]) in allowed_roles, "规则执行人不属于对应管理节点")
            result.append(rule)
    return sorted(result, key=lambda x: x["id"])


def definition(workflow):
    return digest({k:workflow.get(k) for k in ("id", "name", "owner_id", "workspace_id", "description", "steps")})


def plan(api, state, target_user):
    scope = state["scope"]
    whole = target_user is None
    if state.get("detached"):
        require(whole, "仅可继续已授权的整套卸载")
        return dict(kind="finish", workflow=scope["workflow"], control=scope["control"])
    target = state["actor"] if target_user == "self" else target_user
    if not whole:
        require(target and sum(m["user_id"] == target for m in api("workspace", "member", "list")) == 1,
                "请指定 self 或当前工作区的唯一成员 UUID")
    control(api, scope)
    active = api("agent", "list")
    hydrate_instructions(active, api, predicate=lambda a: not a.get("archived_at") and (whole or a.get("owner_id") == target))
    selected = []
    for agent in active:
        if agent.get("archived_at") or (not whole and agent.get("owner_id") != target):
            continue
        record = node(agent, scope)
        if not record or (not whole and record["role"] not in WORKERS):
            continue
        idle(api, agent)
        selected.append(record)
    require(whole or selected, "指定成员在本工作流下没有可清理的执行节点")
    targets = {n["id"]: n["role"] for n in selected}
    require(len(targets) == len(selected), "节点清单重复")
    released(api, scope, targets, whole)
    autos = rules(api, scope, targets, whole)
    if whole:
        require(not api("issue", "runs", scope["control"], "--active"), "CONTROL 仍有活动 Run")
        api("project", "workflow", "set", scope["project"], "default", "--dry-run")
    return dict(kind="uninstall" if whole else "workers", user=target,
                archive=sorted(selected, key=lambda n: n["id"]), delete_rules=autos,
                delete_views=views(api, scope) if whole else [],
                delete_workflow=scope["workflow"] if whole else None,
                delete_control=scope["control"] if whole else None)


def receipt_body(scope, key, snapshot):
    return dict(purpose=RECEIPT, scope=scope, key=key["id"], definition=snapshot)


def detached(api, config, actor):
    """After unbinding only a signed, scoped finalization receipt can resume."""
    entries = [i for i in project_issues(config, api) if (i.get("metadata") or {}).get("mtw_dispatcher_id")]
    require(len(entries) == 1, "缺少唯一卸载记录")
    envelope = json.loads(entries[0]["metadata"].get(RECEIPT) or "{}")
    body = envelope.get("body", {})
    scope = body.get("scope", {})
    require(scope.get("workspace") == config["workspace"] and scope.get("project") == config["project"]
            and scope.get("control") == entries[0]["id"], "缺少匹配的卸载记录")
    if config.get("control_issue"):
        require(scope["control"] == config["control_issue"] and scope["owner"] == config["owner"]
                and scope_digest(config) == scope["native"], "卸载记录与本地套件不符")
    control(api, scope)
    keys = roots(api, scope)
    require(len(keys) == 1 and body == receipt_body(scope, keys[0], body["definition"]), "卸载授权已变化")
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys[0]["public"])).verify(
            bytes.fromhex(envelope["signature"]), canonical(body).encode())
    except InvalidSignature:
        raise ValueError("卸载记录签名无效") from None
    return dict(scope=scope, actor=actor, keys=keys, manager=None, workflow={"definition":body["definition"]},
                detached=True)


def finish(api, state, expected):
    scope = state["scope"]
    recheck(api, state, bound=False)
    present = [w for w in api("workflow", "list") if w["id"] == scope["workflow"]]
    if present:
        workflow = api("workflow", "get", scope["workflow"])
        require(definition(workflow) == expected and workflow.get("project_ids") == []
                and workflow.get("owner_id") == scope["owner"] and workflow.get("workspace_id") == scope["workspace"]
                and workflow.get("name") == "mtw:QA-Dev-Verify " + scope["project"], "流程内容或项目绑定变化")
        api("workflow", "delete", scope["workflow"])
    require(not any(w["id"] == scope["workflow"] for w in api("workflow", "list")), "未确认流程删除")
    recheck(api, state, bound=False)
    require(not api("issue", "runs", scope["control"], "--active"), "CONTROL 存在活动 Run")
    api("issue", "delete", scope["control"], "--yes")
    require(not any(i["id"] == scope["control"] for i in project_issues(scope, api)), "未确认 CONTROL 删除")


def execute(api, state, changes, signer):
    scope = state["scope"]
    require(signer is not None and len(state["keys"]) == 1
            and signer.public_key().public_bytes_raw().hex() == state["keys"][0]["public"],
            "缺少本次清理的密码验证")
    if changes["kind"] == "finish":
        finish(api, state, state["workflow"]["definition"])
        return changes
    whole = changes["kind"] == "uninstall"
    meta = recheck(api, state)
    require(changes["kind"] in ("uninstall", "workers") and whole == (changes["user"] is None),
            "清理范围不明确")
    if whole:
        for rule in changes["delete_rules"]:
            require(shared_rule(api, scope, rule["lane"], uninstall=True) == rule, "自动化身份变化")
            if rule["status"] == "active":
                api("autopilot", "update", rule["id"], "--status", "paused")
        for rule in changes["delete_rules"]:
            require(shared_rule(api, scope, rule["lane"], uninstall=True) == dict(rule, status="paused"), "未确认暂停")
            runs = api("autopilot", "runs", rule["id"], "--limit", "20")["runs"]
            require(all(r["autopilot_id"] == rule["id"] and r["status"] in TERMINAL for r in runs), "自动化仍有活动 Run")
    else:
        for entry in changes["archive"]:
            key = BOT_PAUSE_PREFIX + entry["id"]
            if key not in meta:
                api("issue", "metadata", "set", scope["control"], "--key", key, "--type", "string", "--value", "paused")
    refreshed = plan(api, state, changes["user"])
    require(refreshed == dict(changes, delete_rules=[dict(r, status="paused") for r in changes["delete_rules"]]),
            "暂停后目标已变化，请重新预览")
    recheck(api, state)
    for rule in changes["delete_rules"]:
        recheck(api, state)
        require(shared_rule(api, scope, rule["lane"], uninstall=True) == dict(rule, status="paused"), "自动化变化，停止删除")
        api("autopilot", "delete", rule["id"], json_output=False)
    for entry in changes["archive"]:
        aid = entry["id"]
        fresh = api("agent", "get", aid)
        require(node(fresh, scope) == entry, "节点归属变化，停止归档")
        idle(api, fresh)
        meta = recheck(api, state)
        require(whole or meta.get(BOT_PAUSE_PREFIX+aid) == "paused", "未确认停止派单")
        released(api, scope, {aid}, whole)
        if (fresh.get("permission_mode") or fresh.get("visibility")) not in (None, "private"):
            api("agent", "update", aid, "--permission-mode", "private")
        api("agent", "archive", aid)
        require(any(a["id"] == aid and a.get("archived_at") for a in api("agent", "list", "--include-archived")),
                "归档未确认，请核实实际状态")
    if whole:
        for view in changes["delete_views"]:
            recheck(api, state)
            validate_view(api("view", "get", view["id"]), view, scope)
            api("view", "delete", view["id"])
        remaining = plan(api, state, None)
        require(not any(remaining[k] for k in ("archive", "delete_rules", "delete_views")), "清单未清空，停止解绑")
        recheck(api, state)
        wid = scope["workflow"]
        bound = api("project", "workflow", "get", scope["project"])
        require(not bound["uses_default"] and bound["workflow"]["id"] == wid
                and api("workflow", "get", wid) == state["workflow"], "工作流已变化")
        expected = definition(state["workflow"])
        body = receipt_body(scope, state["keys"][0], expected)
        envelope = canonical(dict(body=body, signature=signer.sign(canonical(body).encode()).hex()))
        api("issue", "metadata", "set", scope["control"], "--key", RECEIPT, "--type", "string", "--value", envelope)
        require(recheck(api, state).get(RECEIPT) == envelope, "未确认卸载凭据")
        api("project", "workflow", "set", scope["project"], "default")
        finish(api, state, expected)
    return changes

