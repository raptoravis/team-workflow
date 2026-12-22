"""Live authorization for shared MTW configuration, independent of local mode flags."""
import copy
import os

import multica_api
from native_contract import LEGACY_CI_TRIGGER, DISPATCH_TRIGGERS
from native_autopilots import known_titles, TITLES


def require_admin(members, account):
    if any(os.getenv(key) for key in ("MULTICA_AGENT_ID", "MULTICA_TASK_ID", "MULTICA_RUN_ID")):
        raise ValueError("禁止 Agent 或自动化代用管理员身份修改或清理工作流")
    current = [m for m in members if m.get("user_id") == account]
    if not account or len(current) != 1 or current[0].get("role") not in {"admin", "owner"}:
        raise ValueError("只有当前工作区管理员或所有者可以安装、更新团队流程；普通成员只能维护自己的执行节点")


def require_operator(api, owner):
    if not owner or api("user", "profile", "get").get("id") != owner:
        raise ValueError("当前登录账号与原安装管理员不一致，禁止更新团队流程")
    require_admin(api("workspace", "member", "list"), owner)


def project_rules(api, project):
    listing = api("autopilot", "list")
    rules = listing["autopilots"]
    if (not isinstance(rules, list) or listing.get("total", len(rules)) != len(rules)
            or len({r["id"] for r in rules}) != len(rules)):
        raise ValueError("项目自动化清单不完整或重复，无法确认管理员")
    names = set().union(*(known_titles(lane, project) for lane in TITLES))
    markers = tuple(p + " " for p in (*DISPATCH_TRIGGERS.values(), LEGACY_CI_TRIGGER, "MTW_NATIVE_SCAN", "MTW_NATIVE_TEST",
                                      *(f"MTW_NATIVE_{k.upper()}" for k in TITLES if k.startswith("general_"))))
    return [r for r in rules if r.get("project_id") == project
            and (r.get("title") in names or (r.get("description") or "").startswith(markers))]


def require_creator(rule, owner):
    if rule.get("created_by_type") != "member" or rule.get("created_by_id") != owner:
        raise ValueError("仅原安装管理员可以更新既有流程，禁止其他账号接管")


def verify_workflow(api, config, ledger, *, resuming=False):
    """Pin the workflow bound to this project even if its rules were removed."""
    entries = [e for e in ledger.get("created", []) if e["kind"] == "workflow"]
    if not entries:
        return
    if len(entries) != 1:
        raise ValueError("工作流归属记录不唯一")
    binding = api("project", "workflow", "get", config["project"])
    if binding.get("uses_default") and resuming:
        return  # A previous cleanup pass may have already unbound the workflow.
    entry = entries[0]
    if binding.get("uses_default") or (binding.get("workflow") or {}).get("id") != entry["id"]:
        raise ValueError("项目已切换工作流，禁止覆盖或删除")
    live = api("workflow", "get", entry["id"])
    if (live.get("id") != entry["id"] or live.get("name") != entry["name"]
            or live.get("owner_id") != config["owner"] or live.get("workspace_id") != config["workspace"]
            or set(live.get("project_ids", [])) != {config["project"]}):
        raise ValueError("工作流归属或绑定项目变化，禁止覆盖或删除")


def project_issues(config, api, *, fields="id,project_id,metadata,assignee_id,status"):
    req_fields = {f.strip() for f in fields.split(",") if f.strip()}
    session = multica_api.current_session() if multica_api.is_real_cli(api) else None
    issue_ver = None
    if session is not None:
        with session.lock:
            issue_ver = session.versions["issue"]
            cached = session.project_issues.get(config["project"])
            if cached is not None and req_fields <= cached[0]:
                rows = copy.deepcopy(cached[1])
                yield from rows
                return

    def _finish(rows):
        if session is not None:
            with session.lock:
                if session.versions["issue"] == issue_ver:
                    session.project_issues[config["project"]] = (set(req_fields), copy.deepcopy(rows))

    for attempt in range(3):
        seen = set()
        rows = []
        total = None
        retry = False
        first_page = api("issue", "list", "--project", config["project"], "--include-closed", "--limit", "100", "--offset", "0",
                         "--fields", fields)
        total = first_page.get("total")
        first_batch = first_page.get("issues")
        if (not isinstance(first_batch, list) or type(first_page.get("has_more")) is not bool
                or first_page.get("offset", 0) != 0):
            raise ValueError("Incomplete project issue inventory")
        pages = [first_page]
        if first_page["has_more"]:
            if not first_batch:
                raise ValueError("Incomplete project issue inventory")
            step = len(first_batch)
            if multica_api.is_real_cli(api) and isinstance(total, int) and total > step:
                offsets = list(range(step, total, step))
                fetched = multica_api.parallel_reads({
                    off: lambda o=off: api("issue", "list", "--project", config["project"], "--include-closed",
                                           "--limit", "100", "--offset", str(o), "--fields", fields)
                    for off in offsets
                })
                pages.extend(fetched[off] for off in offsets)
            else:
                offset = step
                while True:
                    page = api("issue", "list", "--project", config["project"], "--include-closed", "--limit", "100",
                               "--offset", str(offset), "--fields", fields)
                    pages.append(page)
                    if (not isinstance(page.get("issues"), list) or type(page.get("has_more")) is not bool
                            or page.get("offset", offset) != offset):
                        raise ValueError("Incomplete project issue inventory")
                    if not page["has_more"]:
                        break
                    if not page["issues"]:
                        raise ValueError("Incomplete project issue inventory")
                    offset += len(page["issues"])
        for page in pages:
            if (not isinstance(page.get("issues"), list) or type(page.get("has_more")) is not bool):
                raise ValueError("Incomplete project issue inventory")
            if page.get("total") != total:
                if attempt < 2:
                    retry = True
                    break
                raise ValueError("Incomplete project issue inventory")
            for issue in page["issues"]:
                if issue["project_id"] != config["project"]:
                    raise ValueError("Invalid project issue inventory")
                if issue["id"] in seen:
                    if attempt < 2:
                        retry = True
                        break
                    raise ValueError("Invalid project issue inventory")
                seen.add(issue["id"])
                rows.append(issue)
            if retry:
                break
        if retry:
            continue
        if pages[-1].get("has_more") or (total is not None and len(seen) != total):
            if attempt < 2:
                continue
            raise ValueError("Incomplete project issue inventory")
        _finish(rows)
        yield from rows
        return


def check_project(api, config, state, actor):
    """Require a matching local binding and the live project authority, including orphan CONTROLs."""
    require_operator(api, actor)
    if (config.get("installation_mode") != "admin" or state.get("owner", actor) != actor
            or config.get("owner", actor) != actor):
        raise ValueError("当前套件不属于原安装管理员")
    dispatcher = next((a.get("agent_id") for a in state.get("agents", [])
                       if a.get("role", "Dispatchbot") == "Dispatchbot"), None)
    pinned = state.get("autopilot_id")
    control = state.get("control_issue")
    rules = project_rules(api, config["project"])
    for rule in rules:
        require_creator(rule, actor)
        if rule.get("workspace_id") != config["workspace"]:
            raise ValueError("团队自动化工作区不符")
    if rules and (not dispatcher or not control):
        raise ValueError("已有团队流程，缺少原管理员绑定，禁止覆盖")
    if pinned and not any(r["id"] == pinned and r.get("assignee_id") == dispatcher for r in rules):
        raise ValueError("原管理员派单规则缺失或身份变化")
    if dispatcher:
        agent = api("agent", "get", dispatcher)
        if (agent.get("id") != dispatcher or agent.get("owner_id") != actor
                or agent.get("archived_at") or agent.get("workspace_id") != config["workspace"]):
            raise ValueError("原 Dispatch 归属或工作区不符")
    found = False
    for row in project_issues(config, api):
        meta = row.get("metadata") or {}
        if meta.get("mtw_admin_transfer"):
            raise ValueError("发现旧管理员交接记录，保留原记录，禁止修改或接管")
        bound = meta.get("mtw_dispatcher_id")
        if not bound and row["id"] != control:
            continue
        if row["id"] != control or (bound and bound != dispatcher):
            raise ValueError("项目已有其他 CONTROL 或管理员，禁止覆盖")
        found = True
    if control and not found:
        raise ValueError("原管理员 CONTROL 不可见，禁止覆盖")

