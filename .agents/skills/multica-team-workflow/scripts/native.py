"""Install Multica-native orchestration. No code in this module runs as a scheduler."""

from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path

from model_settings import select_settings
from instructions import general_instructions, render, template
from general_capacity import MARKER as CAPACITY_MARKER
from codex_binding import device_binding
from engine_switch import switch_target
from feature_catalog import catalog_needs_bootstrap, catalog_path, legacy_catalog_path, part_patterns, parts_root
from issue_workspace import installation_root
from runtime_auth import auth_context_message, saved_auth_context, quota_block_message
import multica_api
from multica_api import cli, current_session, issue_title, load, parallel_calls, parallel_reads
from native_contract import CONTROL_LABEL, CONTROL_STATUS, DELIVERY_MARKER, ISSUE_BUG_SOURCE_LABEL, PROTOCOL, QA_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL, VERIFY_BUG_SOURCE_LABEL, scope_digest
from playwright_agents import (
    DEFAULT_TEST_DIR,
    allowlist_patterns,
    init_playwright_agents,
    normalize_rel_dir,
    playwright_loop_for_engine,
    playwright_loop_guide,
)
from native_contract import (
    CONTROL_HOLDS,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    build_work_schedule,
    control_description,
    default_work_schedule,
    encode_work_schedule,
    encode_work_window,
    matches_control,
    parse_work_schedule,
    parse_work_window,
)
from native_contract import CI_MARKER, ci_settings, verify_merge_grant, worker_concurrency_matches
from native_contract import BRANCH_CI_MARKER, MERGE_SLOT_KEY, MERGE_SLOT_MARKER, branch_ci_grant
from native_contract import DEFAULT_ISSUE_CONCURRENCY, valid_concurrency
from native_autopilots import (
    GENERAL_RULES,
    PROJECT_REPORTS,
    TERMINAL,
    execution_history,
    extra_autopilots,
    install_rules,
    parse_protection_receipt,
    plan_rules,
)
from issue_workspace import MARKER as ISSUE_WORKSPACE_MARKER
from naming import chosen_name, local_name, naming_options
from provision import WORKSPACE_ACCESS, can_invoke, permissions_need_update, register
from resources import Ledger, save
from setup_workflow import ROOT, ROLES, common, fetch_branch, git, machine_name, matches_scope, scope_marker, valid, worktree


def native_state(home):
    file = Path(home) / "native.json"
    if file.is_symlink() or file.resolve() != file:
        raise ValueError("Redirected native configuration")
    return load(file) if file.exists() else {}


def native_agents(state):
    # Existing rule and health checks pin the dispatcher at index zero.
    agents = state.get("agents", [])
    if (not isinstance(agents, list) or any(not isinstance(a, dict) for a in agents)
            or len(agents) > 5 or (agents and agents[0].get("role", "Dispatchbot") != "Dispatchbot")
            or (len(agents) >= 2 and agents[1].get("role") != "Issuebot")
            or (len(agents) >= 3 and agents[2].get("role") != "Scanbot")
            or [a.get("role") for a in agents[3:]] not in (
                [], ["Testbot"], ["Generalbot"], ["Testbot", "Generalbot"])):
        raise ValueError("Invalid native agent identities")
    return agents


def pause_native(home, config, *, force=False):
    """Pause only the pinned native rule before changing worker instructions or the roster."""
    state = native_state(home)
    retire_legacy(Path(home))
    if not state.get("autopilot_id"):
        return
    if any(state.get(k) != config.get(k) for k in ("workspace", "project", "repository", "branch", "owner")):
        raise ValueError("Native dispatcher belongs to another scope")
    plans = plan_rules(home, state, state, cli)
    paused = set(state.get("paused_for_update_ids", []))
    assignees = {state["agents"][0]["agent_id"]}
    to_pause = []
    for lane, plan in plans.items():
        if not plan["data"]:
            continue
        if force and lane in PROJECT_REPORTS:
            continue
        ap = plan["data"]["autopilot"]
        assignees.add(ap["assignee_id"])
        if ap["status"] == "active":
            paused.add(ap["id"])
            to_pause.append(ap["id"])
    if to_pause:
        if multica_api.is_real_cli(cli) and current_session() is not None:
            state["paused_for_update_ids"] = sorted(paused)
            save(Path(home) / "native.json", state)
            parallel_calls({
                apid: (lambda rid=apid: cli("autopilot", "update", rid, "--status", "paused"))
                for apid in to_pause
            })
        else:
            incremental = set(state.get("paused_for_update_ids", []))
            for apid in to_pause:
                incremental.add(apid)
                state["paused_for_update_ids"] = sorted(incremental)
                save(Path(home) / "native.json", state)
                cli("autopilot", "update", apid, "--status", "paused")
    if not state.get("qa_handoff_autopilot_id"):
        legacy_qa = plans.get("qa", {}).get("id")
        if legacy_qa and any(run.get("status") not in TERMINAL for run in execution_history(cli, legacy_qa)):
            raise ValueError("Legacy QA dispatch still has queued or active runs; wait before splitting QA rules")
    # Legacy QA passes do not acquire the new shared lock. Never overlap one
    # with the split rules, including during a forced protocol migration.
    if force and state.get("qa_handoff_autopilot_id"):
        return
    statuses = parallel_reads({
        id_: lambda agent=id_: cli("agent", "get", agent)["status"] for id_ in assignees
    })
    if any(status != "idle" for status in statuses.values()):
        raise ValueError("Native dispatch/QA/scan Run is still active; rules paused, wait for completion and retry")


def select_runtime(rows, owner, previous, requested=None, *, agent_name=None, default_provider="codex"):
    candidates = [r for r in rows if r["owner_id"] == owner and r["status"] == "online"]
    if agent_name:
        saved_binding = previous.get("bindings", {}).get(agent_name)
    else:
        old = (previous.get("agents") or [{}])[0]
        saved_binding = previous.get("bindings", {}).get(old.get("agent_name"))
    target = requested or saved_binding or default_provider
    matches = [r for r in candidates if r["id"] == target] or [r for r in candidates if r["provider"].lower() == target.lower()]
    if len(matches) != 1:
        raise ValueError("Native dispatch needs one local online runtime; select --dispatch-engine by runtime UUID or provider")
    return matches[0]


def render_admin_node(config, node, *, scripts_dir=None, **extra):
    if node["role"] == "Generalbot":
        content = general_instructions(config, extra["HOME"], scripts_dir or ROOT / "scripts")
    else:
        content = template(node["skill"])
    name = node["agent_name"]
    values = dict(NODE=name, WORKSPACE=config["workspace"], PROJECT=config["project"],
                  SCRIPTS=scripts_dir or ROOT / "scripts", **extra)
    content = render(content, values)
    return content + "\n" + scope_marker(config, name, node["role"][:-3].lower()) + "\n"


def render_publisher(scope, node, scripts_dir, control, grant, test_grant):
    catalog = grant["scope"]["path"]
    if node["role"] == "Scanbot":
        return render_admin_node(
            scope, node, scripts_dir=scripts_dir, ROOT=node["working_directory"], REPOSITORY=scope["repository"],
            BRANCH=scope["branch"], SCOPE=scope_digest(scope), CONTROL=control, CATALOG=catalog,
            PROFILE=scope.get("profile") or "", PARTS_ROOT=parts_root(catalog), PUBLISH=grant["publish"])
    if node["role"] == "Testbot":
        pw_root_rel = test_grant["scope"]["playwright_root"]
        pw_test_dir = test_grant["scope"]["playwright_test_dir"]
        test_allowlist = ", ".join(allowlist_patterns(playwright_root=pw_root_rel, playwright_test_dir=pw_test_dir))
        return render_admin_node(
            scope,
            node,
            scripts_dir=scripts_dir,
            ROOT=node["working_directory"],
            REPOSITORY=scope["repository"],
            BRANCH=scope["branch"],
            SCOPE=scope_digest(scope),
            CONTROL=control,
            PROFILE=scope.get("profile") or "",
            PUBLISH=test_grant["publish"],
            PLAYWRIGHT_ROOT=pw_root_rel or ".",
            PLAYWRIGHT_TEST_DIR=pw_test_dir,
            TEST_ALLOWLIST=test_allowlist,
            TEST_ORIGIN_LABEL=TEST_BUG_SOURCE_LABEL,
            PLAYWRIGHT_LOOP_GUIDE=playwright_loop_guide(
                node["engine"], playwright_root=pw_root_rel, playwright_test_dir=pw_test_dir
            ),
            CATALOG=catalog,
            PARTS_ROOT=parts_root(catalog),
        )
    raise ValueError("Not a publisher node")


def merge_policy(old, requested=None, transfer=None):
    """Only a fresh installation defaults to auto. Older dispatchers were manual."""
    if requested is None:
        if old:
            requested = old.get("merge_policy", old.get("embedded", {}).get("merge_policy", "manual"))
        elif transfer is not None:
            requested = transfer.get("merge_policy", "manual")
        else:
            requested = "auto"
    if requested not in ("auto", "manual"):
        raise ValueError("Invalid merge policy; specify --merge-policy auto or manual")
    return requested


def work_schedule_setting(old, metadata, args):
    """Default new and upgraded installations to weekday 09:00-17:00 Asia/Shanghai; preserve saved choices."""
    spec = getattr(args, "work_window", None)
    days = getattr(args, "work_days", None)
    tz = getattr(args, "work_timezone", None)
    prior = None
    if metadata and metadata.get(WORK_SCHEDULE_KEY):
        prior = parse_work_schedule(metadata[WORK_SCHEDULE_KEY])
    elif old and old.get("work_schedule"):
        prior = parse_work_schedule(old["work_schedule"])
    if spec is not None or days is not None or tz is not None:
        return build_work_schedule(spec, days=days, timezone_name=tz, previous=prior)
    if prior is not None:
        return prior
    return default_work_schedule()


def saved_ci(old, transfer=None):
    source = old or transfer or {}
    if "ci_mode" not in source:
        source = source.get("embedded", {})
    if "ci_mode" not in source:
        return {}
    return ci_settings(source["ci_mode"], source.get("ci_checks", []))


def render_dispatch(config, name, native_config, *, scripts_dir=None, config_file=None):
    content = template("multica-dispatchbot-coordinator")
    if config.get("general_enabled"):
        content = content.replace("__IDENTITY__", CAPACITY_MARKER + "\n__IDENTITY__")
    identity = {k: native_config[k] for k in ("dispatcher_agent", "control_issue", "merge_policy")
                if k in native_config}
    values = dict(NODE=name, WORKSPACE=config["workspace"], PROJECT=config["project"], BRANCH=config["branch"],
                  REPOSITORY=config.get("repository", ""),
                  TECH_LEAD=config["tech_lead"],
                  SCRIPTS=str(scripts_dir or (ROOT / "scripts")),
                  DISPATCH_CONFIG=str(config_file or "<DISPATCH_CONFIG>"),
                  SCOPE=scope_digest(config), CONFIG=json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    content = render(content, values)
    return content + "\n" + scope_marker(config, name, "dispatch") + "\n"


def activation_decision(old, ap_status, resume=False, recovered=False):
    if old.get("operator_hold"):
        return "paused", False
    if old.get("activation", {}).get("status") == "quota_blocked" and not resume and not recovered:
        return "quota_blocked", False
    if old.get("autopilot_id") and ap_status == "paused" and not old.get("paused_for_update") and not resume:
        return "paused", False
    return "awaiting_run", True


def retire_resumed_protection(home, state, api, receipt, *, backlog_ids=(), recovery_check=None):
    """Retire one exact pause receipt after recovery. Never enable a rule from a receipt."""
    if not receipt or state.get("operator_hold") or state.get("activation", {}).get("status") == "quota_blocked":
        return
    try:
        record = json.loads(receipt)
    except (TypeError, ValueError):
        return
    scope = scope_digest(state)
    if (not isinstance(record, dict) or record.get("scope") != scope or record.get("phase") != "paused"
            or not isinstance(record.get("id"), str) or not record["id"].strip()
            or record.get("kind") not in ("quota", "backlog")):
        return
    paused = record.get("paused")
    if (not isinstance(paused, list) or not paused or not all(isinstance(i, str) and i for i in paused)
            or len(set(paused)) != len(paused)):
        return
    # Backlog recovery must still be tied to this invocation's verified pause set.
    if record["kind"] == "backlog" and not set(paused).issubset(backlog_ids):
        return
    plans = plan_rules(home, state, state, api)
    active = {p["id"] for p in plans.values() if p["data"] and p["data"]["autopilot"]["status"] == "active"}
    report_ids = {p["id"] for lane, p in plans.items() if lane in PROJECT_REPORTS and p.get("id")}
    retired_ci = state.get("retired_ci_autopilot_id")
    required_active = {rid for rid in paused if rid != retired_ci and rid not in report_ids}
    if not required_active <= active:
        return

    control = state["control_issue"]
    key = "mtw_native_protection"

    def read_control():
        item = api("issue", "get", control)
        meta = item.get("metadata") or {}
        if (not matches_control(item, control, state["project"], scope)
                or meta.get("mtw_native_scope") != scope
                or meta.get("mtw_dispatcher_id") != native_agents(state)[0]["agent_id"]):
            raise ValueError("CONTROL identity changed during protection recovery")
        return meta

    meta = read_control()
    if (meta.get(key) != receipt or any(meta.get(k) for k in CONTROL_HOLDS)
            or meta.get("mtw_native_activation") not in ("active", "awaiting_run")):
        return meta
    if recovery_check is not None and not recovery_check(record, plans, meta):
        return meta
    api("issue", "metadata", "delete", control, "--key", key)
    meta = read_control()
    if meta.get(key) == receipt:
        raise ValueError("Rules resumed but stale protection removal was not confirmed")
    if record["kind"] == "backlog":
        (Path(home) / "backlog-pause.json").unlink(missing_ok=True)
    return meta


def check_admin(team, owner):
    if team.get("installation_mode") != "admin":
        raise ValueError("Dispatchbot, Issuebot and Scanbot require admin mode")
    from workflow_admin import require_admin
    require_admin(cli("workspace", "member", "list"), owner)


def bootstrap_scan_if_needed(state, api, *, control_metadata=None, apply=False, scan_active=None, transfer=None):
    """Trigger Scanbot once when .mtw/features is missing or empty on the target branch."""
    needs_scan, catalog = catalog_needs_bootstrap(state, allow_local_ref=True)
    if not needs_scan:
        action = "unverified" if catalog.get("status") == "unverified" else "ready"
        return dict(action=action, catalog=catalog)
    publish = (state.get("scan_git_authorization") or {}).get("publish")
    if publish not in ("allow", "split"):
        return dict(action="skipped_readonly", catalog=catalog)
    meta = control_metadata
    if meta is None and apply and state.get("control_issue"):
        meta = (api("issue", "get", state["control_issue"]).get("metadata") or {})
    meta = meta or {}
    if state.get("operator_hold") or meta.get("mtw_native_operator_hold"):
        return dict(action="skipped_hold", catalog=catalog)
    if meta.get("mtw_native_maintenance"):
        return dict(action="skipped_maintenance", catalog=catalog)
    if state.get("activation", {}).get("status") == "quota_blocked":
        return dict(action="skipped_quota_blocked", catalog=catalog)
    if not apply:
        return dict(action="would_trigger" if scan_active else "skipped_paused", catalog=catalog)
    if transfer or meta.get("mtw_admin_transfer"):
        return dict(action="deferred_transfer", catalog=catalog)
    scan_ap_id = state.get("scan_autopilot_id")
    scanner = next((n for n in native_agents(state) if n.get("role") == "Scanbot"), None)
    if not scan_ap_id or not scanner or not scanner.get("agent_id"):
        return dict(action="skipped_unconfigured", catalog=catalog)
    ap = api("autopilot", "get", scan_ap_id)["autopilot"]
    if (ap.get("id") != scan_ap_id or ap.get("project_id") != state["project"]
            or ap.get("assignee_id") != scanner["agent_id"] or ap.get("execution_mode") != "run_only"):
        raise ValueError("Native Scanbot Autopilot identity changed")
    if ap.get("status") != "active":
        return dict(action="skipped_paused", autopilot_id=scan_ap_id, catalog=catalog)
    agent = api("agent", "get", scanner["agent_id"])
    if agent.get("status") != "idle":
        return dict(action="already_running", autopilot_id=scan_ap_id, catalog=catalog)
    if any(r.get("status") not in TERMINAL for r in execution_history(api, scan_ap_id)):
        return dict(action="already_running", autopilot_id=scan_ap_id, catalog=catalog)
    triggered = api("autopilot", "trigger", scan_ap_id)
    run_id = None
    if isinstance(triggered, dict):
        run_id = triggered.get("run_id") or triggered.get("id") or (triggered.get("run") or {}).get("id")
    return dict(action="triggered", autopilot_id=scan_ap_id, run_id=run_id, catalog=catalog)


def print_scan_bootstrap(result):
    action = result["action"]
    status = result["catalog"].get("status")
    path = result["catalog"].get("path", ".mtw/features/index.json")
    if action == "would_trigger":
        print(f"目标仓库 {path} 不存在或无内容（{status}）；应用后将首先触发 Scanbot 扫描刷新功能清单。")
    elif action == "triggered":
        run = f" run={result['run_id']}" if result.get("run_id") else ""
        print(f"目标仓库 {path} 不存在或无内容（{status}）；已触发 Scanbot 首次扫描 {result['autopilot_id']}{run}，请等待该 Run 完成并核对清单。")
    elif action == "already_running":
        print(f"目标仓库 {path} 不存在或无内容（{status}）；Scanbot 已有扫描任务在途，跳过重复触发。")
    elif action == "skipped_readonly":
        print(f"目标仓库 {path} 不存在或无内容（{status}）；当前 Scanbot 为只读模式（deny），不会自动刷新写入清单。")
    elif action in ("skipped_paused", "skipped_hold", "skipped_maintenance", "skipped_quota_blocked"):
        print(f"目标仓库 {path} 不存在或无内容（{status}）；Scanbot 当前受暂停/保持/配额策略限制（{action}），未触发首次扫描。")


def test_authorization(team, owner, old, decision, *, playwright_root=None, playwright_test_dir=None):
    previous = old.get("test_git_authorization") or {}
    prev_scope = previous.get("scope") if isinstance(previous.get("scope"), dict) else {}
    resolved_root = normalize_rel_dir(
        prev_scope.get("playwright_root", "") if playwright_root is None else playwright_root,
        allow_empty=True,
        field="playwright_root",
    )
    resolved_test_dir = normalize_rel_dir(
        prev_scope.get("playwright_test_dir", DEFAULT_TEST_DIR) if playwright_test_dir is None else playwright_test_dir,
        allow_empty=False,
        field="playwright_test_dir",
    )
    scope = {k: team.get(k) for k in ("workspace", "project", "repository", "repo_dir", "branch", "profile", "set_id")}
    scope.update(owner=owner, playwright_root=resolved_root, playwright_test_dir=resolved_test_dir)
    if decision is None:
        saved = previous.get("publish")
        if saved in ("allow", "deny") and prev_scope == scope:
            return dict(scope=scope, publish=saved)
    return dict(scope=scope, publish=decision)


def testbot_options_requested(args):
    return any(
        getattr(args, key, None) is not None
        for key in ("test_publish", "test_engine", "test_model", "test_effort", "playwright_root", "playwright_test_dir")
    )


def testbot_enabled_for_install(old, args=None, transfer=None):
    previous_nodes = native_agents(old) if old else []
    has_saved = (
        any(n.get("role") == "Testbot" for n in previous_nodes)
        or bool((old or {}).get("test_git_authorization"))
    )
    return bool(has_saved or testbot_options_requested(args) or (transfer and transfer.get("test_enabled")))


def scan_authorization(team, owner, old, decision):
    scope = {k: team.get(k) for k in ("workspace", "project", "repository", "repo_dir", "branch", "profile", "set_id")}
    scope.update(owner=owner, path=catalog_path(team))
    previous = old.get("scan_git_authorization") or {}
    if decision is None:
        saved = previous.get("publish")
        for path in (scope["path"], legacy_catalog_path(team)):
            expected = dict(scope, path=path)
            if saved == "split":
                expected["parts_dir"] = parts_root(path)
            if previous.get("scope") == expected:
                return dict(scope=expected, publish=saved)
    if decision == "split":
        scope["parts_dir"] = parts_root(scope["path"])
    return dict(scope=scope, publish=decision)


def provision_native(team, home, user, *, member, rows=None, runtime_loader=None, args=None, agents=None,
                     apply=False, transfer=None, trigger_scan=True):
    if transfer is not None:
        raise ValueError("禁止接管现有工作流")
    check_admin(team, user["id"])
    force = getattr(args, "force", False)
    if cli("user", "profile", "get")["id"] != user["id"]:
        raise ValueError("当前登录账号与安装管理员不一致")
    home = Path(home)
    member=valid(member.strip()).lower()
    old = native_state(home)
    # Read before this run: the descriptor is always "provisioning" while this very run executes.
    from installation_sets import descriptor as _set_descriptor
    set_was_provisioning = bool(_set_descriptor(home).get("provisioning"))
    scope = dict(team, owner=user["id"], member=member, machine=machine_name(getattr(args, "machine", None) or old.get("machine") or team.get("machine")))
    from model_trial import load_policy, validate
    trial_file = getattr(args, "model_trial", None)
    trial = (old.get("embedded") or {}).get("model_trial")
    if trial_file:
        trial = None if trial_file == "off" else load_policy(trial_file)
    if trial:
        validate(trial)
        print("模型对照实验", trial["name"], trial["role"], trial["percent"], "%", trial["control"], trial["variant"])
    scope["merge_policy"] = merge_policy(old, getattr(args, "merge_policy", None), transfer)
    previous_ci = saved_ci(old, transfer)
    mode = getattr(args, "ci_mode", None) or previous_ci.get("ci_mode", "configured")
    checks = getattr(args, "ci_checks", None)
    if checks is None:
        checks = previous_ci.get("ci_checks", []) if mode == "configured" else []
    ci = ci_settings(mode, checks)
    scope.update(ci)
    for field in ("workspace", "project", "repository", "repo_dir", "owner"):
        if old and old.get(field) != scope[field]:
            raise ValueError("Native configuration belongs to another installation")
    if not all(team.get(role) for role in ROLES):
        raise ValueError("Native dispatcher requires all four worker pools")
    remote = cli("agent", "list") if agents is None else agents
    workers = {a["id"]:a for a in remote}
    merge_agents = []
    ci_workers = {}
    for role in ROLES:
        for id_ in team[role]:
            a = workers.get(id_)
            lines = (a.get("instructions") or "").splitlines() if a else []
            if (not a or "MTW_NATIVE_WORKER 1" not in lines
                    or not worker_concurrency_matches(role, a)
                    or lines.count("MTW_NATIVE_LABEL_PREFIX mtw:") != 1
                    or (role == "verify" and (lines.count(CI_MARKER) != 1 or lines.count(MERGE_SLOT_MARKER) != 1))
                    or (role in ("dev", "review", "verify") and
                        (ISSUE_WORKSPACE_MARKER not in lines or
                         [line for line in lines if line.startswith("MTW_NATIVE_PRECOMMIT ")] != [DELIVERY_MARKER]))
                    or not matches_scope(team, a, role) or not can_invoke(a, user["id"])):
                raise ValueError(f"Upgrade/authorize native worker before enabling dispatch: {id_}")
            if role == "verify" and verify_merge_grant(lines):
                merge_agents.append(a["name"])
            if role != "qa" and lines.count(BRANCH_CI_MARKER) == 1:
                ci_workers[id_] = branch_ci_grant(lines) if role == "verify" else role
    scope["ci_workers"] = ci_workers
    scope["worker_limits"] = {id_: workers[id_]["max_concurrent_tasks"] for role in ROLES for id_ in team[role]}
    created = load(home / "resources.json").get("created", []) if (home / "resources.json").exists() else []
    general_enabled = bool(getattr(args, "generalbot", False) or old.get("general_enabled"))
    for key in ("general_workspace", "general_notify"):
        option = getattr(args, key, None)
        if option is not None and not general_enabled:
            raise ValueError("请先用 --generalbot 启用 Generalbot")
        if general_enabled:
            scope[key] = old.get(key, False) if option is None else option
    if general_enabled:
        scope["general_enabled"] = True
        scope["general_version"] = 2
        if old.get("general_patrol_agent_id"):
            scope["general_patrol_agent_id"] = old["general_patrol_agent_id"]
    plans = plan_rules(home, scope, old, cli, force=force)
    wd = None
    gp = None
    if old.get("control_issue"):
        from force_reconcile import general_patrol_binding, watchdog_binding
        wd = watchdog_binding(home, dict(scope, control_issue=old["control_issue"]))
        if general_enabled:
            gp = general_patrol_binding(home, dict(scope, control_issue=old["control_issue"]))
    extras = extra_autopilots(home, scope, old, plans, cli, watchdog_id=wd["autopilot"] if wd else None) if force else []
    test_enabled = testbot_enabled_for_install(old, args, transfer)
    if not test_enabled and plans.get("test", {}).get("id"):
        raise ValueError("Testbot 自动化已存在，但本套缺少 Testbot 节点，拒绝覆盖")
    if not test_enabled and "test" in plans and not plans["test"]["id"]:
        plans.pop("test", None)
    if not old.get("control_issue"):
        from admin_switch import check_available
        check_available(scope, cli)
    all_rows = rows if rows is not None else runtime_loader()
    previous_nodes = native_agents(old)
    prior = previous_nodes[0] if previous_nodes else {}
    switched = switch_target(prior, getattr(args, "engine_switches", {})) if prior else None
    if switched and getattr(args, "dispatch_engine", None):
        raise ValueError("Use either --switch-engine for Dispatch or --dispatch-engine, not both")
    runtime = select_runtime(all_rows, user["id"], old,
                             switched or getattr(args, "dispatch_engine", None))
    engine = runtime["provider"].lower()
    previous_by_role = {n.get("role", "Dispatchbot"): n for n in previous_nodes}
    test_prior = previous_by_role.get("Testbot", {})
    test_runtime = None
    test_engine = None
    if test_enabled:
        test_switched = switch_target(test_prior, getattr(args, "engine_switches", {})) if test_prior else None
        if test_switched and getattr(args, "test_engine", None):
            raise ValueError("Use either --switch-engine for Testbot or --test-engine, not both")
        requested_test = test_switched or getattr(args, "test_engine", None)
        if requested_test or (test_prior and old.get("bindings", {}).get(test_prior.get("agent_name"))):
            test_runtime = select_runtime(
                all_rows,
                user["id"],
                old,
                requested_test,
                agent_name=test_prior.get("agent_name") if test_prior else None,
                default_provider=engine,
            )
        else:
            test_runtime = runtime
        test_engine = test_runtime["provider"].lower()
    auth_context = None
    pinned = device_binding(runtime)
    if engine == "codex":
        auth_context = saved_auth_context(home, old.get("auth_context", {}), runtime["id"])
        if pinned:
            if auth_context.get("expected_runtime", pinned) != pinned:
                raise ValueError("本机固定的 Codex 账户与套件期望账户不符")
            auth_context["expected_runtime"] = pinned
        print(auth_context_message(auth_context))
    naming_cache=old if old.get("agents") else team
    selector = getattr(args, "postfix_selector", None)
    if selector:
        admin_pairs = [(role, engine) for role in ("dispatch", "issue", "scan")]
        if test_enabled:
            admin_pairs.append(("test", test_engine))
        if general_enabled:
            admin_pairs.append(("general", engine))
        selector(old, member, scope["machine"], admin_pairs)
    postfix,overrides,_ = naming_options(args,naming_cache)
    scope.update(postfix=postfix, node_postfix=overrides,
                 set_id=getattr(args, "set_id", old.get("set_id", team.get("set_id", "default"))))
    repo = Path(scope["repo_dir"])
    requested_root = getattr(args, "worktree_root", None) or team.get("worktree_root")
    wt_root = installation_root(repo, old, requested_root)
    if requested_root or old.get("worktree_root"):
        scope["worktree_root"] = str(wt_root)
    key = hashlib.sha256(f"{common(repo)}|{scope['workspace']}|{scope['project']}".encode()).hexdigest()[:12]
    renames = {}

    def native_node(role, skill, previous, *, node_engine=None):
        chosen_engine = node_engine or engine
        role_title = role.capitalize() + "bot"
        name = chosen_name(role, member, scope["machine"], chosen_engine, args, naming_cache, previous, scope["set_id"])
        local = previous.get("local_name") or local_name(previous.get("agent_name") or name)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", local):
            raise ValueError("Invalid native worktree identity")
        directory = wt_root / f"wt-{key}-{local}"
        if directory.exists():
            worktree(repo, directory, "refs/remotes/origin/" + scope["branch"])
        entry = dict(agent_name=name, local_name=local, role=role_title, engine=chosen_engine,
                     working_directory=str(directory), skill=skill,
                     instructions=str(home / "skills" / local_name(name) / "SKILL.md"))
        if previous and previous.get("engine") != chosen_engine:
            entry["thinking_level"] = ""
            entry["engine_switch_source"] = previous["engine"]
        elif previous.get("engine_switch_source"):
            entry["engine_switch_source"] = previous["engine_switch_source"]
        if previous.get("agent_id"):
            entry["agent_id"] = previous["agent_id"]
            if previous["agent_name"] != name:
                renames[name] = previous["agent_name"]
        elif any(a["name"].casefold() == name.casefold() for a in remote):
            raise ValueError("Native Agent ID record is missing; refusing to adopt a same-name Agent")
        return entry

    # A successful update can lose its response before the per-node checkpoint.
    # Pin both endpoints by Agent ID so a retry cannot adopt arbitrary drift.
    runtime_updates = {}
    node = native_node("dispatch", "multica-dispatchbot-coordinator", prior)
    def companion(role, skill, *, node_runtime=None):
        target_rt = node_runtime or runtime
        previous = previous_by_role.get(role.capitalize() + "bot", {})
        entry = native_node(role, skill, previous, node_engine=target_rt["provider"].lower())
        marker = "MTW_NATIVE_" + entry["role"].upper() + " 1"
        if any(a["id"] != entry.get("agent_id") and matches_scope(scope, a, role)
               and marker in a["instructions"].splitlines() for a in remote):
            raise ValueError(f"Native {entry['role']} identity changed or duplicated; verify its exact Agent ID")
        if entry.get("agent_id"):
            id_ = entry["agent_id"]
            current = workers.get(id_)
            original = old["bindings"].get(previous["agent_name"])
            if not original:
                raise ValueError(f"Native {entry['role']} Runtime binding missing")
            if original != target_rt["id"]:
                runtime_updates[id_] = dict(source=original, target=target_rt["id"], name=entry["agent_name"])
            recovered = (id_ in runtime_updates
                         and old.get("pending_runtime_updates", {}).get(id_) == runtime_updates[id_]
                         and current and current["name"] == entry["agent_name"]
                         and current["runtime_id"] == target_rt["id"])
            if (not current or not matches_scope(old, current, role)
                    or marker not in current["instructions"].splitlines()
                    or (current["runtime_id"] != original and not recovered)):
                raise ValueError(f"Native {entry['role']} identity changed")
        return entry

    intake = companion("issue", "multica-issuebot-intake")
    issue_limit = getattr(args, "issue_concurrency", None)
    if issue_limit is None:
        issue_limit = old.get("issue_concurrency", DEFAULT_ISSUE_CONCURRENCY)
    if not valid_concurrency("issue", issue_limit):
        raise ValueError("Invalid Issuebot concurrency")
    intake["max_concurrent_tasks"] = issue_limit
    scope["issue_concurrency"] = issue_limit
    scanner = companion("scan", "multica-scanbot-catalog")
    test_node = companion("test", "multica-testbot-suite", node_runtime=test_runtime) if test_enabled else None
    general = companion("general", "multica-generalbot-reporter") if general_enabled else None
    nodes = [node, intake, scanner] + [n for n in (test_node, general) if n]
    node_runtimes = {node["agent_name"]: runtime["id"], intake["agent_name"]: runtime["id"], scanner["agent_name"]: runtime["id"]}
    if test_node:
        node_runtimes[test_node["agent_name"]] = test_runtime["id"]
    if general:
        if not force and general.get("agent_id") and getattr(args, "general_workspace", None) is None:
            # Never broaden an ACL manually narrowed since the previous install.
            scope["general_workspace"] = not permissions_need_update(workers[general["agent_id"]], WORKSPACE_ACCESS)
        node_runtimes[general["agent_name"]] = runtime["id"]
        print("Generalbot", general["agent_name"], "只读", "工作区可调用" if scope["general_workspace"] else "仅本人",
              "飞书推送" if scope["general_notify"] else "不推送")
    name, issue_name, scan_name = node["agent_name"], intake["agent_name"], scanner["agent_name"]
    test_name = test_node["agent_name"] if test_node else None
    from model_settings import assignments
    raw_models = assignments(getattr(args, "models", None))
    raw_efforts = assignments(getattr(args, "efforts", None))
    model_tier = getattr(args, "model_tier", None)

    def _role_override(table, role_key, eng_name):
        return table.get(f"{role_key}.{eng_name}") or table.get(role_key)

    model = getattr(args, "dispatch_model", None) or _role_override(raw_models, "dispatch", node["engine"])
    effort = getattr(args, "dispatch_effort", None) or _role_override(raw_efforts, "dispatch", node["engine"])
    select_settings([node], old, f"dispatch={model}" if model else None,
                    f"dispatch={effort}" if effort else None,
                    codex_home=pinned["codex_home"] if pinned else None,
                    model_tier=model_tier)
    dispatch_explicit_only = bool(model or effort) and model_tier is None
    for entry in (intake, scanner, general):
        if entry is None:
            continue
        erole = entry["role"][:-3].lower()
        emodel = _role_override(raw_models, erole, entry["engine"])
        eeffort = _role_override(raw_efforts, erole, entry["engine"])
        prior_entry = next(
            (n for n in old.get("agents", []) if n.get("role") == entry["role"] and (n.get("engine") or "").lower() == entry["engine"]),
            {},
        )
        # Tier this entry independently of Dispatch only when the operator asked for it
        # (explicit override or --model-tier), when Generalbot has no saved model on a
        # catalog engine, or when its saved model already diverged from Dispatch.
        explicit_request = bool(emodel or eeffort or model_tier is not None)
        first_general_on_catalog = (
            erole == "general"
            and entry["engine"] in ("codex", "antigravity")
            and not dispatch_explicit_only
            and not prior_entry.get("model")
        )
        diverged_from_dispatch = bool(prior_entry.get("model") and prior_entry.get("model") != node.get("model"))
        if explicit_request or first_general_on_catalog or diverged_from_dispatch:
            try:
                select_settings(
                    [entry],
                    old,
                    f"{erole}={emodel}" if emodel else None,
                    f"{erole}={eeffort}" if eeffort else None,
                    codex_home=pinned["codex_home"] if pinned else None,
                    model_tier=model_tier,
                )
            except ValueError:
                if emodel or eeffort or model_tier is not None:
                    raise
                entry.update({k: node[k] for k in ("model", "thinking_level") if k in node})
        else:
            entry.update({k: node[k] for k in ("model", "thinking_level") if k in node})
    test_grant = None
    if test_node:
        test_model = getattr(args, "test_model", None) or _role_override(raw_models, "test", test_node["engine"])
        test_effort = getattr(args, "test_effort", None) or _role_override(raw_efforts, "test", test_node["engine"])
        has_saved_test_model = (
            bool(test_prior.get("model"))
            and test_node["engine"] == (test_prior.get("engine") or "").lower()
        )
        if (
            test_model
            or test_effort
            or model_tier is not None
            or test_node["engine"] != node["engine"]
            or has_saved_test_model
            or (test_node["engine"] in ("codex", "antigravity") and not dispatch_explicit_only)
        ):
            test_pinned = device_binding(test_runtime) if test_node["engine"] == "codex" else None
            try:
                select_settings(
                    [test_node],
                    old,
                    f"test={test_model}" if test_model else None,
                    f"test={test_effort}" if test_effort else None,
                    codex_home=test_pinned["codex_home"] if test_pinned else None,
                    model_tier=model_tier,
                )
            except ValueError:
                if test_model or test_effort or model_tier is not None or test_node["engine"] != node["engine"]:
                    raise
                test_node.update({k: node[k] for k in ("model", "thinking_level") if k in node})
        else:
            test_node.update({k: node[k] for k in ("model", "thinking_level") if k in node})
        test_grant = test_authorization(
            team,
            user["id"],
            old,
            getattr(args, "test_publish", None),
            playwright_root=getattr(args, "playwright_root", None),
            playwright_test_dir=getattr(args, "playwright_test_dir", None),
        )
        if test_grant["publish"] not in ("allow", "deny"):
            raise ValueError("Specify --test-publish allow or deny for Testbot commit and push")
        test_patterns = ", ".join(allowlist_patterns(
            playwright_root=test_grant["scope"]["playwright_root"],
            playwright_test_dir=test_grant["scope"]["playwright_test_dir"],
        ))
        print(
            "Testbot",
            test_name,
            f"engine={test_node['engine']}",
            f"loop={playwright_loop_for_engine(test_node['engine']) or 'mcp_embedded'}",
            "仅本人。",
            "仅只读验证与提真 Bug，不提交或推送测试代码" if test_grant["publish"] == "deny" else f"仅提交并普通推送白名单测试路径（{test_patterns}）",
            scope["repository"],
            "origin/" + scope["branch"],
        )
    from runtime_bundle import runtime_scripts
    scripts_dir = runtime_scripts(home, apply=apply)
    patrol_daemon = None
    patrol_preview_name = None
    if general:
        patrol_daemon = (gp.get("daemon") if gp else None) or (wd.get("daemon") if wd else None) or runtime.get("daemon_id")
        if patrol_daemon:
            from general_patrol_setup import patrol_agent_name
            patrol_preview_name = (gp.get("agent_name") if gp else None) or patrol_agent_name(dict(scope, member=member))
        general_scope = (
            dict(scope, general_patrol_agent_id=scope.get("general_patrol_agent_id") or "zero-token")
            if patrol_daemon else scope
        )
        general["preview_instructions"] = render_admin_node(
            general_scope, general, scripts_dir=scripts_dir, HOME=home)
    intake["preview_instructions"] = render_admin_node(scope, intake, scripts_dir=scripts_dir, SCOPE=scope_digest(scope))
    grant = scan_authorization(team, user["id"], old, getattr(args, "scan_publish", None))
    catalog = grant["scope"]["path"]
    if grant["publish"] not in ("allow", "split", "deny"):
        raise ValueError("Specify --scan-publish allow, split or deny for Scanbot commit and push")
    print("Scanbot", scan_name, "沿用 Dispatch Runtime 和模型，仅本人。",
          "只读分析，不提交或推送" if grant["publish"] == "deny" else "仅提交并普通推送",
          catalog, part_patterns(catalog) if grant["publish"] == "split" else "",
          scope["repository"], "origin/" + scope["branch"])
    issue_members = getattr(args, "issue_members", None)
    issue_workspace = getattr(args, "issue_workspace", False) is True
    if force and issue_members is None and not issue_workspace:
        issue_workspace = old.get("issue_public_to_workspace", False)
        issue_members = None if issue_workspace else old.get("issue_members") or []
    if issue_workspace and issue_members is not None:
        raise ValueError("Issuebot 工作区权限与成员名单互斥")
    if not issue_workspace and not intake.get("agent_id") and issue_members is None:
        issue_members = []
    # Omitted ACL options preserve live permissions, even after a manual revocation.
    live_workspace = (issue_members is None and intake.get("agent_id") is not None and
                      not permissions_need_update(workers[intake["agent_id"]], WORKSPACE_ACCESS))
    workspace_access = issue_workspace or live_workspace
    print("Issuebot", issue_name, "并行上限", issue_limit, "调用权限",
          "当前工作区全体成员" if workspace_access else
          "保留原设置" if issue_members is None else issue_members or "仅本人")
    ledger = Ledger(home, scope) if apply else None
    if ledger:
        ledger.require_resolved()
        ignore = home / ".gitignore"
        if ignore.is_symlink() or ignore.resolve() != ignore:
            raise ValueError("Redirected cache ignore file")
        current_ignore = ignore.read_text(encoding="utf-8") if ignore.exists() else ""
        missing = [line for line in ("native.json", "resources.json", "dispatch-config.json") if line not in current_ignore.splitlines()]
        if missing:
            with ignore.open("a", encoding="utf-8") as stream:
                stream.write(("\n" if current_ignore and not current_ignore.endswith("\n") else "") + "\n".join(missing) + "\n")
    controls = [e for e in created if e["kind"] == "control_issue"]
    if len(controls) > 1:
        raise ValueError("Ambiguous native control Issue; review exact installation records")
    description = control_description(scope_digest(scope))
    control = old.get("control_issue") or (controls[0]["id"] if controls else None)
    metadata = {}
    created_control = False
    if control:
        item = cli("issue", "get", control)
        if not matches_control(item, control, scope["project"], scope_digest(scope)):
            raise ValueError("Native control Issue identity changed")
        metadata = item.get("metadata") or {}
        if MERGE_SLOT_KEY in metadata:
            raise ValueError("项目仍有自动合并票据，请先核对合并请求和真实 Run，保留合并记录")
        if metadata.get("mtw_admin_transfer"):
            raise ValueError("发现旧管理员移交记录，禁止修改或接管")
        if (metadata.get("mtw_native_scope") not in (None, scope_digest(scope))
                or metadata.get("mtw_dispatcher_id") not in (None, node.get("agent_id"))):
            raise ValueError("Native control ownership metadata changed")
        if metadata.get("mtw_native_operator_hold"):
            old["operator_hold"] = metadata["mtw_native_operator_hold"]
        if item.get("status") == "blocked":
            if apply:
                cli("issue", "status", control, CONTROL_STATUS)
                item = cli("issue", "get", control)
                if not matches_control(item, control, scope["project"], scope_digest(scope)) or item["status"] != CONTROL_STATUS:
                    raise ValueError("Native control Issue migration not confirmed")
            else:
                print("Hide native control Issue", control, "blocked ->", CONTROL_STATUS)
    elif apply:
        control_title = issue_title("MTW native dispatch " + scope["project"], "control")
        ledger.begin("control_issue", control_title, description=description)
        item = cli("issue", "create", "--project", scope["project"], "--status", CONTROL_STATUS,
                   "--title", control_title, "--description-stdin", "--pr-auto-complete", "off", stdin=description)
        control = item["id"]
        created_control = True
        ledger.record("control_issue", control, control_title, description=description)
    else:
        control = "PREVIEW_CONTROL"
        print("Create native control Issue", description.splitlines()[0])
    prior_protection = metadata.get("mtw_native_protection")
    if apply:
        labels = [label for label in cli("label", "list") if label["name"] == CONTROL_LABEL and label.get("resource_type", "issue") == "issue"]
        if len(labels) != 1:
            raise ValueError("Native control label is missing or ambiguous")
        if labels[0]["id"] not in {label["id"] for label in item.get("labels", [])}:
            cli("issue", "label", "add", control, labels[0]["id"])
    print("项目 PR 合并策略", scope["merge_policy"], scope["repository"], "→", scope["branch"],
          "获授权的 Verify " + repr(merge_agents) if scope["merge_policy"] == "auto" and merge_agents
          else "等待人工合并（手动模式或尚无获授权的 Verify）")
    print("PR CI", mode, {"configured": "检查全部实际任务，预期检查 " + repr(ci["ci_checks"]),
                          "strict": "要求严格分支保护和非空必需检查",
                          "verify-only": "仅依赖本地验收，仍遵守 GitHub 合并限制"}[mode])
    print("CI 失败修复仅检查", scope["repository"], "refs/heads/" + scope["branch"], "最新 push",
          "Verify 授权", [(workers[i]["name"], ci_workers.get(i, "deny")) for i in team["verify"]])
    work_schedule = work_schedule_setting(old, metadata, args)
    if work_schedule["enabled"]:
        print("工作时间窗口", ",".join(work_schedule["days"]),
              f"{work_schedule['start']}-{work_schedule['end']}", work_schedule["timezone"],
              "（到点停探索建单并收尾已有工单后暂停，下个工作日开班自动恢复）")
    else:
        print("工作时间窗口", "关闭（全天运行）")
    embedded = {k:scope[k] for k in ("workspace", "project", "repository", "branch", "tech_lead", "merge_policy")}
    embedded.update(**ci, protocol=PROTOCOL, native_scope=scope_digest(scope), control_issue=control,
                    workspace_mode="issue-shared", ci_workers=ci_workers, qa_deploy_precheck=True,
                    dispatcher_agent=node.get("agent_id", "PENDING_DISPATCH_ID"),
                    qa_bug_source_label=QA_BUG_SOURCE_LABEL,
                    issue_bug_source_label=ISSUE_BUG_SOURCE_LABEL,
                    test_bug_source_label=TEST_BUG_SOURCE_LABEL,
                    verify_bug_source_label=VERIFY_BUG_SOURCE_LABEL,
                    qa_origin_agent_ids=sorted(set(team["qa"]) | set(old.get("embedded", {}).get("qa_origin_agent_ids", []))
                                              | {a["id"] for a in old.get("embedded", {}).get("pools", {}).get("qa", [])}),
                    issue_origin_agent_ids=sorted(
                        ({intake["agent_id"]} if intake.get("agent_id") else set())
                        | set(old.get("embedded", {}).get("issue_origin_agent_ids", []))
                        | ({previous_nodes[1]["agent_id"]} if len(previous_nodes) > 1 and previous_nodes[1].get("agent_id") else set())
                    ),
                    test_origin_agent_ids=sorted(
                        ({test_node["agent_id"]} if test_node and test_node.get("agent_id") else set())
                        | set(old.get("embedded", {}).get("test_origin_agent_ids", []))
                        | ({test_prior["agent_id"]} if test_prior.get("agent_id") else set())
                    ),
                    verify_origin_agent_ids=sorted(
                        set(team["verify"])
                        | set(old.get("embedded", {}).get("verify_origin_agent_ids", []))
                        | {a["id"] for a in old.get("embedded", {}).get("pools", {}).get("verify", [])}
                    ),
                    excluded_labels=team.get("excluded_labels", ["ai-fix"]),
                    pools={r: [{"id": id_, "runtime_id": workers[id_]["runtime_id"], "name": workers[id_]["name"],
                                "max_concurrent_tasks": workers[id_]["max_concurrent_tasks"]}
                               for id_ in team[r]] for r in ROLES})
    if scope.get("profile"):
        embedded["profile"] = scope["profile"]
    if trial:
        embedded["model_trial"] = trial
    dispatch_config_path = home / "dispatch-config.json"
    instructions = render_dispatch(scope, name, embedded, scripts_dir=scripts_dir, config_file=dispatch_config_path)
    node["preview_instructions"] = instructions
    for publisher in (scanner, test_node):
        if publisher:
            publisher["preview_instructions"] = render_publisher(
                scope, publisher, scripts_dir, control, grant, test_grant)
    registration = dict(scope, agents=nodes, retired_agents=[], issue_members=issue_members, scan_git_authorization=grant,
                        issue_public_to_workspace=issue_workspace,
                        bindings=dict(node_runtimes))
    if test_grant:
        registration["test_git_authorization"] = test_grant
    kwargs = dict(owner=user["id"], local_ids={r["id"] for r in all_rows}, renames=renames,
                  force=force, previous=old)
    if not apply:
        register(registration, registration["bindings"], False, **kwargs)
    for lane, plan in plans.items():
        if lane == "ci":
            print("Retire CI repair Autopilot", plan["id"], "暂停并保留历史，由 Dev 每 20 分钟检查")
            continue
        if plan["data"] and plan["data"]["autopilot"]["title"] != plan["spec"]["title"]:
            print("Rename Autopilot", plan["id"], plan["data"]["autopilot"]["title"], "→", plan["spec"]["title"])
        assignee_name = ((patrol_preview_name if (lane == "general_patrol" and patrol_preview_name) else general["agent_name"])
                         if lane in GENERAL_RULES else scan_name if lane == "scan"
                         else test_name if lane == "test" else name)
        print("Native Autopilot", plan["spec"]["title"], plan["spec"]["cron"] or "Webhook", "Asia/Shanghai" if plan["spec"]["cron"] else "",
              assignee_name, "max_concurrent_tasks=1")
    for extra in extras:
        print("Delete extra autopilot", extra.get("title", ""), extra["id"])
    if not apply:
        from force_reconcile import print_general_feishu_status, sync_general_patrol, sync_watchdog
        listed_ap = (plans["dev"]["data"] or {}).get("autopilot", {})
        resume = getattr(args, "resume_native", False)
        quota_receipt = parse_protection_receipt(prior_protection, scope_digest(scope), kind="quota")
        active_quota_receipt = (
            quota_receipt is not None
            and (metadata.get("mtw_native_operator_hold") == "protection"
                 or metadata.get("mtw_native_activation") in ("paused", "quota_blocked"))
        )
        quota_hold_resuming = (
            resume and active_quota_receipt and old.get("operator_hold") == "protection"
        )
        decision_old = dict(old, operator_hold=None) if quota_hold_resuming else old
        if active_quota_receipt and not resume:
            decision_old = dict(decision_old, operator_hold=None, activation={"status": "quota_blocked"})
        runtime_status, _ = activation_decision(decision_old, listed_ap.get("status"), resume)
        if runtime_status == "quota_blocked":
            print(quota_block_message())
        blocked = (
            (old.get("activation", {}).get("status") == "quota_blocked" or active_quota_receipt)
            and not resume
        )
        effective_preview_hold = None if quota_hold_resuming else old.get("operator_hold")
        scan_plan = plans["scan"]
        scan_initial = (scan_plan["data"] or {}).get("autopilot", {}).get("status")
        scan_id = scan_plan["id"]
        paused_scan = old.get("activation", {}).get("paused_scan_autopilot_id")
        receipt_paused_scan = scan_id and quota_receipt and scan_id in quota_receipt["paused"]
        update_pauses = set(old.get("paused_for_update_ids", []))
        scan_active = (not blocked and not effective_preview_hold
                       and ((resume and scan_id and (scan_id == paused_scan or receipt_paused_scan))
                            or scan_initial in (None, "active") or scan_id in update_pauses))
        preview_state = dict(registration, operator_hold=effective_preview_hold,
                             control_issue=control,
                             activation={"status": "quota_blocked"} if blocked else {})
        for lane, plan in plans.items():
            if plan.get("id"):
                preview_state[plan["spec"]["state_key"]] = plan["id"]
        if wd:
            sync_watchdog(home, preview_state, scripts_dir, cli, apply=False, force=force)
        if gp:
            sync_general_patrol(home, preview_state, scripts_dir, cli, apply=False, force=force)
        elif general and patrol_daemon:
            print("Setup zero-token general patrol", patrol_preview_name, scripts_dir.parent.name, f"daemon={patrol_daemon}")
        scan_bootstrap = bootstrap_scan_if_needed(preview_state, cli, control_metadata=metadata,
                                                  apply=False, scan_active=scan_active, transfer=transfer)
        print_scan_bootstrap(scan_bootstrap)
        from feishu_notify import setup_guidance
        feishu_guide = setup_guidance(home, issuebot_name=issue_name)
        print(feishu_guide["summary_line"])
        print_general_feishu_status(home, scope, general, renamed_from=renames.get(general["agent_name"]) if general else None)
        preview_result = dict(team, **ci, worker_limits=scope["worker_limits"], merge_policy=scope["merge_policy"], dispatch_backend="multica-native", dispatch=node.get("agent_id", "PREVIEW_DISPATCH"),
                    issuebot=intake.get("agent_id", "PREVIEW_ISSUEBOT"), scanbot=scanner.get("agent_id", "PREVIEW_SCANBOT"),
                    issue_concurrency=issue_limit, issue_public_to_workspace=workspace_access,
                    control_issue=control, runtime_status=runtime_status, scan_bootstrap=scan_bootstrap,
                    work_schedule=work_schedule)
        if test_node:
            preview_result["testbot"] = test_node.get("agent_id", "PREVIEW_TESTBOT")
            preview_result["test_publish"] = test_grant["publish"]
        if general:
            preview_result["generalbot"] = general.get("agent_id", "PREVIEW_GENERALBOT")
            if patrol_daemon:
                preview_result["general_patrol_agent"] = gp["agent"] if gp else "PREVIEW_GENERAL_PATROL"
        return preview_result
    # Only install-time setup runs locally. All future dispatch state and work run in Multica.
    fetch_branch(repo, scope["branch"])
    for entry in nodes:
        worktree(repo, Path(entry["working_directory"]), "refs/remotes/origin/" + scope["branch"])
        target = Path(entry["instructions"])
        if target.resolve() != target or target.is_symlink():
            raise ValueError("Redirected native instructions")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(entry.pop("preview_instructions"), encoding="utf-8")
    test_setup = None
    if test_node:
        test_setup = init_playwright_agents(
            test_node["working_directory"],
            repo_dir=repo,
            engine=test_node["engine"],
            playwright_root=test_grant["scope"]["playwright_root"],
            apply=True,
        )
    state = dict(registration, control_issue=control, dispatch_backend="multica-native",
                 issue_public_to_workspace=workspace_access)
    if not test_node and (getattr(args, "skip_testbot", False) or old.get("testbot_skipped")):
        state["testbot_skipped"] = True
    if test_setup is not None:
        state["test_playwright_setup"] = test_setup
    if engine == "codex":
        state["auth_context"] = auth_context
    for key in ("activation", "embedded", "autopilot_id", "qa_autopilot_id", "qa_handoff_autopilot_id", "scan_autopilot_id", "test_autopilot_id", "ci_autopilot_id", "retired_ci_autopilot_id", "general_patrol_agent_id", "paused_for_update",
                "paused_for_update_ids", "operator_hold", "pause_protection", "work_window"):
        if key in old:
            state[key] = old[key]
    state["work_schedule"] = work_schedule
    # Save old identities for nodes whose rename or Runtime update is still pending.
    for lane in GENERAL_RULES:
        key = lane + "_autopilot_id"
        if key in old:
            state[key] = old[key]
    confirmed = [previous_by_role[n["role"]] if previous_by_role.get(n["role"], {}).get("agent_id")
                 else n for n in nodes]
    def save_progress():
        bindings = {entry["agent_name"]: (node_runtimes[entry["agent_name"]] if entry is nodes[i] else old["bindings"][entry["agent_name"]])
                    for i, entry in enumerate(confirmed)}
        snapshot = dict(state, agents=confirmed, bindings=bindings)
        if runtime_updates:
            snapshot["pending_runtime_updates"] = runtime_updates
        if any(not entry.get("agent_id") for entry in confirmed):
            snapshot["pending_registration"] = True
        save(home / "native.json", snapshot)

    if runtime_updates or any(not n.get("agent_id") for n in nodes):
        save_progress()
    def checkpoint(n, id_):
        n["agent_id"] = id_
        confirmed[nodes.index(n)] = n
        runtime_updates.pop(id_, None)
        save_progress()
    ids = register(registration, registration["bindings"], True, checkpoint=checkpoint, **kwargs)
    dispatcher = ids[name]
    embedded["dispatcher_agent"] = dispatcher
    embedded["issue_origin_agent_ids"] = sorted(set(embedded.get("issue_origin_agent_ids", [])) | {ids[issue_name]})
    if test_node:
        embedded["test_origin_agent_ids"] = sorted(set(embedded.get("test_origin_agent_ids", [])) | {ids[test_name]})
    if dispatch_config_path.is_symlink() or (dispatch_config_path.exists() and dispatch_config_path.resolve() != dispatch_config_path):
        raise ValueError("Redirected dispatch config file")
    save(dispatch_config_path, embedded)
    final = render_dispatch(scope, name, embedded, scripts_dir=scripts_dir, config_file=dispatch_config_path)
    Path(node["instructions"]).write_text(final, encoding="utf-8")
    # Keep runtime identity and merge policy visible in the remote contract.
    if final != instructions:
        register(dict(registration, agents=[node]), registration["bindings"], True, **dict(kwargs, renames={}))
    # Workers on other machines recheck this against their CI ticket before merging.
    merge_config = json.dumps(dict(**ci, merge_policy=scope["merge_policy"], merge_role="verify",
                                   merge_slot=MERGE_SLOT_KEY, max_concurrent_merges=1),
                              ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    encoded_schedule = encode_work_schedule(work_schedule)
    meta_updates = {
        key: value
        for key, value in dict(
            mtw_native_scope=scope_digest(scope),
            mtw_dispatcher_id=dispatcher,
            mtw_native_version=str(PROTOCOL),
            mtw_native_merge_policy=merge_config,
            **{WORK_SCHEDULE_KEY: encoded_schedule},
        ).items()
        if (item.get("metadata") or {}).get(key) != value
    }
    if meta_updates:
        parallel_calls({
            key: (lambda k=key, v=value: cli("issue", "metadata", "set", control, "--key", k, "--type", "string", "--value", v))
            for key, value in meta_updates.items()
        })
    confirmed_control = cli("issue", "get", control) if (meta_updates or created_control) else item
    metadata = confirmed_control.get("metadata") or {}
    if (MERGE_SLOT_KEY in metadata or metadata.get("mtw_native_merge_policy") != merge_config or metadata.get("mtw_dispatcher_id") != dispatcher
            or metadata.get("mtw_native_scope") != scope_digest(scope)
            or metadata.get(WORK_SCHEDULE_KEY) != encoded_schedule):
        raise ValueError("Verify merge policy read-back failed")
    retire_legacy(home)
    resume = getattr(args, "resume_native", False)
    quota_receipt = parse_protection_receipt(prior_protection, scope_digest(scope), kind="quota")
    active_quota_receipt = (
        quota_receipt is not None
        and (metadata.get("mtw_native_operator_hold") == "protection"
             or metadata.get("mtw_native_activation") in ("paused", "quota_blocked"))
    )
    blocked = (
        (old.get("activation", {}).get("status") == "quota_blocked" or active_quota_receipt)
        and not resume
    )
    newly_created_lanes = [
        lane for lane, plan in plans.items()
        if lane != "ci" and lane not in PROJECT_REPORTS and plan.get("data") is None
    ]
    state["embedded"] = embedded
    new_patrol_runner = None
    if general and not gp and patrol_daemon:
        from general_patrol_setup import provision_patrol_runner
        new_patrol_runner = provision_patrol_runner(
            home,
            dict(state, member=member),
            scripts_dir,
            cli,
            daemon_id=patrol_daemon,
        )
        state["general_patrol_agent_id"] = new_patrol_runner["agent"]
        save(home / "native.json", state)
    resumed_rules = {}
    runtime_status = install_rules(home, state, old, plans, dispatcher, ids[scan_name], ledger, cli,
                                   quota_blocked=blocked, resume=resume, transfer=transfer,
                                   test_agent=ids[test_name] if test_node else None,
                                   general_agent=ids[general["agent_name"]] if general else None,
                                   force=force, extras=extras,
                                   protection_receipt=prior_protection,
                                   resumed_rules=resumed_rules)
    if new_patrol_runner is not None:
        from general_patrol_setup import save_general_patrol_binding
        gp = save_general_patrol_binding(home, state, new_patrol_runner, cli)
        print("Configured zero-token general patrol", gp["agent_name"], gp["release"])
    ap_id = state["autopilot_id"]
    if newly_created_lanes and metadata.get("mtw_native_operator_hold") == WORK_WINDOW_HOLD_VALUE and metadata.get(WORK_WINDOW_KEY):
        try:
            paused_win = parse_work_window(metadata[WORK_WINDOW_KEY])
        except ValueError:
            paused_win = None
        if paused_win and paused_win.get("state") == "paused":
            existing_paused = list(paused_win.get("paused_autopilot_ids") or [])
            added = False
            for lane in newly_created_lanes:
                new_ap_id = state.get(plans[lane]["spec"]["state_key"])
                if new_ap_id and new_ap_id not in existing_paused:
                    existing_paused.append(new_ap_id)
                    added = True
            if added:
                updated_win = dict(paused_win, paused_autopilot_ids=existing_paused)
                encoded_win = encode_work_window(updated_win)
                cli("issue", "metadata", "set", control, "--key", WORK_WINDOW_KEY, "--type", "string", "--value", encoded_win)
                metadata = (cli("issue", "get", control).get("metadata") or {})
                state["work_window"] = updated_win
    if resume and runtime_status == "awaiting_run":
        try:
            if quota_receipt is not None and state.get("operator_hold") == "protection":
                if metadata.get("mtw_native_operator_hold") == "protection":
                    cli("issue", "metadata", "delete", control, "--key", "mtw_native_operator_hold")
                    metadata = (cli("issue", "get", control).get("metadata") or {})
                    if metadata.get("mtw_native_operator_hold") == "protection":
                        raise ValueError("Quota operator hold removal was not confirmed")
                state.pop("operator_hold", None)
            state.pop("pause_protection", None)
            activation = {"status": "awaiting_run"}
            if resumed_rules:
                activation.update(
                    window_resumed_at=datetime.now(timezone.utc).isoformat(),
                    window_resumed_rules=dict(resumed_rules),
                )
            state["activation"] = activation
            cli("issue","metadata","set",control,"--key","mtw_native_activation","--type","string","--value","awaiting_run")
            metadata = (cli("issue", "get", control).get("metadata") or {})
        except Exception:
            for ap_rid in reversed(list(resumed_rules.values())):
                try:
                    cli("autopilot", "update", ap_rid, "--status", "paused")
                except Exception:
                    pass
            raise
    # Clear stale worker cooldowns when a worker changed Runtime/engine or after explicit quota resume.
    old_pool_runtimes = {
        w["id"]: w.get("runtime_id")
        for members in (old.get("embedded") or {}).get("pools", {}).values()
        for w in (members or []) if isinstance(w, dict) and w.get("id")
    }
    new_pool_runtimes = {
        w["id"]: w.get("runtime_id")
        for members in embedded.get("pools", {}).values()
        for w in (members or []) if isinstance(w, dict) and w.get("id")
    }
    cleared_cooldowns = False
    for ckey in sorted(k for k in metadata if k.startswith("mtw_cooldown.")):
        aid = ckey.split(".", 1)[1]
        raw_cd = metadata.get(ckey)
        try:
            cd = json.loads(raw_cd) if isinstance(raw_cd, str) else raw_cd
        except (ValueError, TypeError):
            cd = None
        new_rt = new_pool_runtimes.get(aid)
        old_rt = old_pool_runtimes.get(aid)
        cd_rt = cd.get("runtime_id") if isinstance(cd, dict) else None
        runtime_changed = bool(new_rt) and (
            (bool(old_rt) and old_rt != new_rt) or (bool(cd_rt) and cd_rt != new_rt)
        )
        quota_resumed = bool(resume and runtime_status == "awaiting_run" and isinstance(cd, dict) and cd.get("reason") == "quota")
        if runtime_changed or quota_resumed:
            cli("issue", "metadata", "delete", control, "--key", ckey)
            cleared_cooldowns = True
    if cleared_cooldowns:
        metadata = (cli("issue", "get", control).get("metadata") or {})
    save(home / "native.json", state)
    post_jobs = {}
    if wd:
        from force_reconcile import sync_watchdog
        post_jobs["watchdog"] = lambda: sync_watchdog(home, state, scripts_dir, cli, apply=True, force=force)
    if gp and new_patrol_runner is None:
        from force_reconcile import sync_general_patrol
        post_jobs["general_patrol"] = lambda: sync_general_patrol(home, state, scripts_dir, cli, apply=True, force=force)
    if resume and runtime_status == "awaiting_run" and prior_protection:
        def _retire_and_scan():
            meta = retire_resumed_protection(home, state, cli, prior_protection) or metadata
            if trigger_scan:
                return bootstrap_scan_if_needed(state, cli, control_metadata=meta, apply=True, transfer=transfer)
            return dict(action="deferred")
        post_jobs["scan"] = _retire_and_scan
    elif trigger_scan:
        post_jobs["scan"] = lambda: bootstrap_scan_if_needed(state, cli, control_metadata=metadata, apply=True, transfer=transfer)
    post_results = parallel_calls(post_jobs) if post_jobs else {}
    ledger.require_resolved()
    scan_bootstrap = post_results.get("scan", dict(action="deferred"))
    print("Native dispatch configured", dispatcher, ap_id, "control", control, "runtime",runtime_status)
    had_completed_admin = bool(
        old.get("control_issue")
        and (old.get("embedded") or {}).get("dispatcher_agent")
        and not old.get("pending_registration")
        and not set_was_provisioning
    )
    if had_completed_admin:
        print("如需授权其他管理员，请原管理员在交互终端使用 wizard.py --workflow-access set-password --state-dir", home)
    print("Issuebot", issue_name, ids[issue_name], "飞书接入请核对该 Agent 的 Messaging → Feishu 绑定")
    print("Scanbot", scan_name, ids[scan_name], "Autopilot", state["scan_autopilot_id"], catalog)
    if test_node:
        print("Testbot", test_name, ids[test_name], "Autopilot", state["test_autopilot_id"],
              f"publish={test_grant['publish']}", f"setup={test_setup['status'] if test_setup else 'none'}")
    from feishu_notify import setup_guidance
    from force_reconcile import print_general_feishu_status
    feishu_guide = setup_guidance(home, issuebot_name=issue_name)
    print(feishu_guide["summary_line"])
    print_general_feishu_status(home, scope, general, renamed_from=renames.get(general["agent_name"]) if general else None)
    if trigger_scan:
        print_scan_bootstrap(scan_bootstrap)
    result = dict(team, **ci, worker_limits=scope["worker_limits"], merge_policy=scope["merge_policy"], dispatch_backend="multica-native", dispatch=dispatcher,
                issuebot=ids[issue_name], control_issue=control, dispatch_autopilot=ap_id,
                issue_concurrency=issue_limit, issue_public_to_workspace=workspace_access,
                scanbot=ids[scan_name], scan_autopilot=state["scan_autopilot_id"],
                ci_workers=ci_workers,
                qa_dispatch_autopilot=state["qa_autopilot_id"], runtime_status=runtime_status,
                scan_bootstrap=scan_bootstrap, work_schedule=work_schedule)
    result.pop("ci_autopilot", None)
    if general:
        result["generalbot"] = ids[general["agent_name"]]
        result["general_autopilots"] = {lane: state[lane + "_autopilot_id"] for lane in GENERAL_RULES if lane in plans}
        if state.get("general_patrol_agent_id"):
            result["general_patrol_agent"] = state["general_patrol_agent_id"]
    if test_node:
        result["testbot"] = ids[test_name]
        result["test_autopilot"] = state["test_autopilot_id"]
        result["test_publish"] = test_grant["publish"]
        result["test_playwright_setup"] = test_setup
    return result


def retire_legacy(home):
    if (home / "dispatcher-service.json").exists():
        from cleanup import service_control
        service_control(home, apply=True)
        verified = service_control(home)
        if verified["task_exists"] or verified["worker_count"]:
            raise ValueError("Old external dispatch service remains; native activation blocked")
        legacy = load(home / "dispatcher-service.json")
        legacy["status"] = "removed"
        save(home / "dispatcher-service.json", legacy)
        bootstrap = home / "install-dispatcher.ps1"
        if bootstrap.exists():
            bootstrap.write_text("throw 'External dispatcher is retired. Use the native Multica Dispatch Agent and Autopilot.'\n", encoding="utf-8")
