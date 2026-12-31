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
from verify_skill import verify_skill_needs_bootstrap
from issue_workspace import installation_root, workspace_policy
from runtime_auth import report_codex_accounts, saved_auth_context, quota_block_message
import multica_api
from multica_api import cli, current_session, hydrate_instructions, issue_title, load, parallel_calls, parallel_reads
from native_contract import CONTROL_LABEL, CONTROL_STATUS, DELIVERY_MARKER, ISSUE_BUG_SOURCE_LABEL, PROTOCOL, QA_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL, VERIFY_BUG_SOURCE_LABEL, normalize_audit_modules, normalize_qa_surface, scope_digest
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
    GENERAL_WORKSPACE_SYNCED,
    WORK_SCHEDULE_KEY,
    WORK_SCHEDULE_SYNCED,
    WORK_SCHEDULE_WINDOWS_MARKER,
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
from native_contract import CONCURRENCY_MARKER, DEFAULT_ISSUE_CONCURRENCY, valid_concurrency
from native_autopilots import (
    GENERAL_RULES,
    GENERAL_EVENT_LANES,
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
from resources import Ledger, admin_owned, save
from force_update import active_checkpoint, execution_checkpoint
from dispatch_snapshot import config_path, write_config
from setup_workflow import ROOT, ROLES, common, fetch_branch, git, machine_name, matches_scope, scope_marker, valid, worktree


def native_state(home):
    file = Path(home) / "native.json"
    if file.is_symlink() or file.resolve() != file:
        raise ValueError("Redirected native configuration")
    return load(file) if file.exists() else {}


def native_agents(state):
    # Existing rule and health checks pin the dispatcher at index zero.
    agents = state.get("agents", [])
    if not isinstance(agents, list) or any(not isinstance(a, dict) for a in agents) or len(agents) > 6:
        raise ValueError("Invalid native agent identities")
    if agents and agents[0].get("role", "Dispatchbot") != "Dispatchbot":
        raise ValueError("Invalid native agent identities")
    canonical = {
        "Issuebot": "Issuebot",
        "Scanbot": "Featurebot",
        "Featurebot": "Featurebot",
        "Explorebot": "Explorebot",
        "Testbot": "Testcasebot",
        "Testcasebot": "Testcasebot",
        "Generalbot": "Generalbot",
    }
    order = ("Issuebot", "Featurebot", "Explorebot", "Testcasebot", "Generalbot")
    seen = set()
    last_rank = -1
    for entry in agents[1:]:
        role = canonical.get(entry.get("role"))
        if not role or role in seen:
            raise ValueError("Invalid native agent identities")
        rank = order.index(role)
        if rank < last_rank:
            raise ValueError("Invalid native agent identities")
        seen.add(role)
        last_rank = rank
    return agents


def pause_native(home, config, *, force=False):
    """Pause only inside the forced update transaction before changing the roster."""
    if force and active_checkpoint(home) is None:
        raise ValueError("Force pause requires execution checkpoint")
    state = native_state(home)
    retire_legacy(Path(home))
    if not state.get("autopilot_id"):
        return
    if any(state.get(k) != config.get(k) for k in ("workspace", "project", "repository", "branch", "owner")):
        raise ValueError("Native dispatcher belongs to another scope")
    plans = plan_rules(home, state, state, cli, force=force)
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
    record = active_checkpoint(home)
    def pause_rule(apid):
        with multica_api.uncached_reads():
            if record is not None:
                record.record_pause(apid, cli("autopilot", "get", apid))
            cli("autopilot", "update", apid, "--status", "paused")
            if record is not None:
                record.record_pause(apid, cli("autopilot", "get", apid))
    if to_pause:
        if multica_api.is_real_cli(cli) and current_session() is not None:
            state["paused_for_update_ids"] = sorted(paused)
            save(Path(home) / "native.json", state)
            parallel_calls({apid: (lambda rid=apid: pause_rule(rid)) for apid in to_pause})
        else:
            incremental = set(state.get("paused_for_update_ids", []))
            for apid in to_pause:
                incremental.add(apid)
                state["paused_for_update_ids"] = sorted(incremental)
                save(Path(home) / "native.json", state)
                pause_rule(apid)
    has_split_or_unified = bool(
        state.get("qa_handoff_autopilot_id")
        or state.get("retired_qa_handoff_autopilot_id")
        or (state.get("embedded") or {}).get("unified_intake")
    )
    if force:
        from native_autopilots import prepare_legacy_run_fence
        prepare_legacy_run_fence(home, state, plans, cli)
        return
    if not has_split_or_unified:
        legacy_qa = plans.get("qa", {}).get("id")
        if legacy_qa and any(run.get("status") not in TERMINAL for run in execution_history(cli, legacy_qa)):
            raise ValueError("Legacy QA dispatch still has queued or active runs; wait before splitting QA rules")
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
    limit = node.get("max_concurrent_tasks", 1)
    concurrency_suffix = f"\n{CONCURRENCY_MARKER}{limit}" if (limit > 1 or (node.get("role") == "Issuebot" and limit != 1)) else ""
    scope_role = node["role"][:-3].lower()
    return content + concurrency_suffix + "\n" + scope_marker(config, name, scope_role) + "\n"


def render_publisher(scope, node, scripts_dir, control, grant, test_grant, *, wt_root=None):
    catalog = catalog_path(scope)
    repo = Path(scope["repo_dir"])
    policy = workspace_policy(repo, scope, common(repo), worktree_root=wt_root)
    policy_json = json.dumps(policy, ensure_ascii=False, separators=(",", ":"))
    if node["role"] in ("Scanbot", "Featurebot"):
        return render_admin_node(
            scope, node, scripts_dir=scripts_dir, ROOT=node["working_directory"], REPOSITORY=scope["repository"],
            BRANCH=scope["branch"], SCOPE=scope_digest(scope), CONTROL=control, CATALOG=catalog,
            TECH_LEAD=scope.get("tech_lead") or "owner",
            ISSUE_WORKSPACE_POLICY=policy_json,
            PROFILE=scope.get("profile") or "", PARTS_ROOT=parts_root(catalog), PUBLISH=grant["publish"])
    if node["role"] in ("Testbot", "Testcasebot"):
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
            TECH_LEAD=scope.get("tech_lead") or "owner",
            ISSUE_WORKSPACE_POLICY=policy_json,
            PROFILE=scope.get("profile") or "",
            PUBLISH=test_grant["publish"],
            PLAYWRIGHT_ROOT=pw_root_rel or ".",
            PLAYWRIGHT_TEST_DIR=pw_test_dir,
            TEST_ALLOWLIST=test_allowlist,
            TEST_ORIGIN_LABEL=TEST_BUG_SOURCE_LABEL,
            PLAYWRIGHT_LOOP_GUIDE=playwright_loop_guide(
                node["engine"],
                playwright_root=pw_root_rel,
                playwright_test_dir=pw_test_dir,
                qa_surface=scope.get("qa_surface", "web"),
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
    """Default to weekday 09:00-18:00 exploration and issue handling at other times; preserve saved choices."""
    spec = getattr(args, "work_window", None)
    days = getattr(args, "work_days", None)
    tz = getattr(args, "work_timezone", None)
    explicit = spec is not None or days is not None or tz is not None
    prior = None
    local = parse_work_schedule((old or {}).get("work_schedule"))
    online_raw = (metadata or {}).get(WORK_SCHEDULE_KEY)
    synced_raw = (old or {}).get(WORK_SCHEDULE_SYNCED)
    # A local edit must reach CONTROL instead of being overwritten by a stale online value,
    # but a change made online from another machine (work_window.py, another admin) since
    # this machine last synced must not be reverted by this machine's old copy.
    if local and online_raw and synced_raw:
        try:
            online = parse_work_schedule(online_raw)
            synced = parse_work_schedule(synced_raw)
        except ValueError:
            online = synced = None
        if online and synced and online != synced:
            prior = online
            if not explicit and local != online:
                print("工作时间窗口已在线上被修改，沿用线上设置；如需改回请使用 --work-window/--work-days/--work-timezone")
        else:
            prior = local
    elif local:
        prior = local
    elif online_raw:
        prior = parse_work_schedule(online_raw)
    if explicit:
        return build_work_schedule(spec, days=days, timezone_name=tz, previous=prior)
    if prior is not None:
        return prior
    return default_work_schedule()


def general_workspace_setting(old, agent, args, *, force=False):
    """Default Generalbot to workspace-accessible; honor local pending edits and manual online changes."""
    explicit = getattr(args, "general_workspace", None)
    if explicit is not None:
        return bool(explicit)
    local = (old or {}).get("general_workspace")
    if agent is None or force:
        return True if local is None else bool(local)
    online = not permissions_need_update(agent, WORKSPACE_ACCESS)
    synced = (old or {}).get(GENERAL_WORKSPACE_SYNCED)
    if isinstance(synced, bool) and local is not None:
        if online != synced:
            if bool(local) != online:
                print("Generalbot 调用权限已在线上被修改，沿用线上设置；如需改回请使用 --general-workspace / --no-general-workspace")
            return online
        return bool(local)
    # Never broaden an ACL manually narrowed since a previous install without sync tracking.
    return online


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


def render_explore(config, name, native_config, *, scripts_dir=None, config_file=None):
    content = template("multica-explorebot-coordinator")
    identity = {k: native_config[k] for k in ("explore_agent", "dispatcher_agent", "control_issue")
                if k in native_config}
    values = dict(NODE=name, WORKSPACE=config["workspace"], PROJECT=config["project"], BRANCH=config["branch"],
                  REPOSITORY=config.get("repository", ""),
                  TECH_LEAD=config["tech_lead"],
                  SCRIPTS=str(scripts_dir or (ROOT / "scripts")),
                  DISPATCH_CONFIG=str(config_file or "<DISPATCH_CONFIG>"),
                  SCOPE=scope_digest(config), CONFIG=json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    content = render(content, values)
    return content + "\n" + scope_marker(config, name, "explore") + "\n"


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
    retired_ids = {
        state[k]
        for k in ("retired_ci_autopilot_id", "retired_scan_autopilot_id", "retired_test_autopilot_id",
                  "retired_qa_handoff_autopilot_id", "retired_general_commits_autopilot_id",
                  "retired_general_release_autopilot_id")
        if state.get(k)
    }
    required_active = {rid for rid in paused if rid not in retired_ids and rid not in report_ids}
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
    scan_ap_id = state.get("scan_autopilot_id")
    scanner = next((n for n in native_agents(state) if n.get("role") in ("Featurebot", "Scanbot")), None)
    if not scan_ap_id or not scanner:
        return dict(action="deferred_unified_intake", catalog=catalog)
    if not apply:
        return dict(action="would_trigger" if scan_active else "skipped_paused", catalog=catalog)
    if transfer or meta.get("mtw_admin_transfer"):
        return dict(action="deferred_transfer", catalog=catalog)
    if not scanner.get("agent_id"):
        return dict(action="deferred_unified_intake", catalog=catalog)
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
    elif action == "deferred_unified_intake":
        print(f"目标仓库 {path} 不存在或无内容（{status}）；统一两步模式将由 Explorebot 经 Issuebot 提 catalog 单，再由 Dispatchbot 派给 Featurebot 刷新清单。")
    elif action in ("skipped_paused", "skipped_hold", "skipped_maintenance", "skipped_quota_blocked"):
        print(f"目标仓库 {path} 不存在或无内容（{status}）；Scanbot 当前受暂停/保持/配额策略限制（{action}），未触发首次扫描。")


def bootstrap_verify_skill_if_needed(state, *, control_metadata=None):
    """Inspect target repository `.mtw/verify/SKILL.md` for default bootstrap during installation."""
    needs_bootstrap, report = verify_skill_needs_bootstrap(state, allow_local_ref=True)
    if not needs_bootstrap:
        action = "unverified" if report.get("status") == "unverified" else "ready"
        return dict(action=action, verify_skill=report)
    publish = (state.get("test_git_authorization") or {}).get("publish")
    if publish != "allow":
        action = "skipped_readonly" if publish == "deny" else "skipped_disabled"
        return dict(action=action, verify_skill=report)
    meta = control_metadata or {}
    if state.get("operator_hold") or meta.get("mtw_native_operator_hold"):
        return dict(action="skipped_hold", verify_skill=report)
    if meta.get("mtw_native_maintenance"):
        return dict(action="skipped_maintenance", verify_skill=report)
    if state.get("activation", {}).get("status") == "quota_blocked":
        return dict(action="skipped_quota_blocked", verify_skill=report)
    return dict(action="deferred_unified_intake", verify_skill=report)


def print_verify_skill_bootstrap(result):
    action = result["action"]
    info = result.get("verify_skill") or {}
    status = info.get("status")
    path = info.get("path", ".mtw/verify/SKILL.md")
    if action == "deferred_unified_intake":
        print(f"目标仓库 {path} 不存在或无效（{status}）；统一两步模式将缺省由 Explorebot 经 Issuebot 提 verify-skill 初始化单，再由 Dispatchbot 派给 Testcasebot 创建并经 Review/Verify 合入。")
    elif action in ("skipped_readonly", "skipped_disabled"):
        print(f"目标仓库 {path} 不存在或无效（{status}）；当前 Testcasebot 发布未开启（{action}），不会自动初始化，可开启 --test-publish allow 或手工运行 verify_skill.py guide --mode create 初始化。")
    elif action in ("skipped_hold", "skipped_maintenance", "skipped_quota_blocked"):
        print(f"目标仓库 {path} 不存在或无效（{status}）；当前受暂停/保持/配额策略限制（{action}），待恢复后由 Explorebot 自动触发初始化。")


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
        any(n.get("role") in ("Testcasebot", "Testbot") for n in previous_nodes)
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
                if saved == "split":
                    scope["parts_dir"] = parts_root(scope["path"])
                return dict(scope=scope, publish=saved)
    if decision == "split":
        scope["parts_dir"] = parts_root(scope["path"])
    return dict(scope=scope, publish=decision)


def provision_native(team, home, user, *, member, rows=None, runtime_loader=None, args=None, agents=None,
                     apply=False, transfer=None, trigger_scan=True):
    with multica_api.api_session():
        checkpoint_enabled = bool(apply and getattr(args, "force", False))
        if checkpoint_enabled:
            if transfer is not None:
                raise ValueError("禁止接管现有工作流")
            check_admin(team, user["id"])
            if cli("user", "profile", "get")["id"] != user["id"]:
                raise ValueError("当前登录账号与安装管理员不一致")
        with execution_checkpoint(home, dict(team, owner=user["id"]), cli, enabled=checkpoint_enabled):
            return _provision_native(
                team, home, user, member=member, rows=rows, runtime_loader=runtime_loader,
                args=args, agents=agents, apply=apply, transfer=transfer, trigger_scan=trigger_scan,
            )


def _provision_native(team, home, user, *, member, rows=None, runtime_loader=None, args=None, agents=None,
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
    scope = dict(team, owner=user["id"], member=member, machine=machine_name(getattr(args, "machine", None) or old.get("machine") or team.get("machine")))
    qa_surface = normalize_qa_surface(getattr(args, "qa_surface", None) or old.get("qa_surface") or team.get("qa_surface"))
    if qa_surface == "cli":
        scope["qa_surface"] = "cli"
    else:
        scope.pop("qa_surface", None)
    raw_audit_modules = getattr(args, "audit_modules", None)
    if raw_audit_modules is not None:
        if [str(x).strip().lower() for x in raw_audit_modules if str(x).strip()] == ["off"]:
            audit_modules = []
        else:
            audit_modules = normalize_audit_modules(raw_audit_modules)
    else:
        audit_modules = normalize_audit_modules(
            old.get("audit_modules") or (old.get("embedded") or {}).get("audit_modules") or []
        )
    if audit_modules:
        scope["audit_modules"] = audit_modules
    else:
        scope.pop("audit_modules", None)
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
    hydrate_instructions(remote, cli)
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
    for key, default in (("general_workspace", True), ("general_notify", False)):
        option = getattr(args, key, None)
        if option is not None and not general_enabled:
            raise ValueError("请先用 --generalbot 启用 Generalbot")
        if general_enabled:
            scope[key] = old.get(key, default) if option is None else option
    if general_enabled:
        scope["general_enabled"] = True
        scope["general_version"] = 2
        if old.get("general_patrol_agent_id"):
            scope["general_patrol_agent_id"] = old["general_patrol_agent_id"]
    plans = plan_rules(home, scope, old, cli, force=force)
    if apply and force and old:
        from native_autopilots import prepare_legacy_run_fence
        prepare_legacy_run_fence(home, old, plans, cli)
    wd = None
    gp = None
    if old.get("control_issue"):
        from force_reconcile import general_patrol_binding, watchdog_binding
        wd = watchdog_binding(home, dict(scope, control_issue=old["control_issue"]))
        if general_enabled:
            gp = general_patrol_binding(home, dict(scope, control_issue=old["control_issue"]))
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
    test_prior = previous_by_role.get("Testcasebot") or previous_by_role.get("Testbot") or {}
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
    naming_cache=old if old.get("agents") else team
    selector = getattr(args, "postfix_selector", None)
    if selector:
        admin_pairs = [(role, engine) for role in ("dispatch", "issue", "scan", "explore")]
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

    def native_node(role, skill, previous, *, node_engine=None, role_title=None):
        chosen_engine = node_engine or engine
        role_title = role_title or (role.capitalize() + "bot")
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
    def companion(role, skill, *, node_runtime=None, role_title=None, legacy_roles=(), scope_roles=None, markers=None):
        canonical_role = role_title or (role.capitalize() + "bot")
        previous = previous_by_role.get(canonical_role)
        if previous is None:
            for alt in legacy_roles:
                if alt in previous_by_role:
                    previous = previous_by_role[alt]
                    break
        previous = previous or {}
        if node_runtime is not None:
            target_rt = node_runtime
        else:
            comp_switched = switch_target(previous, getattr(args, "engine_switches", {})) if previous else None
            old_disp_rt = old.get("bindings", {}).get(prior.get("agent_name")) if prior else None
            prev_rt = old.get("bindings", {}).get(previous.get("agent_name")) if previous else None
            pending_comp = (old.get("pending_runtime_updates") or {}).get(previous.get("agent_id")) if previous else None
            has_custom_rt = bool(
                prev_rt
                and old_disp_rt
                and prev_rt != old_disp_rt
                and not (pending_comp and pending_comp.get("target") == runtime["id"])
            )
            if comp_switched or has_custom_rt:
                target_rt = select_runtime(
                    all_rows,
                    user["id"],
                    old,
                    comp_switched,
                    agent_name=previous.get("agent_name") if previous else None,
                    default_provider=engine,
                )
            else:
                target_rt = runtime
        entry = native_node(role, skill, previous, node_engine=target_rt["provider"].lower(), role_title=canonical_role)
        entry["_runtime_id"] = target_rt["id"]
        accepted_markers = markers or ("MTW_NATIVE_" + entry["role"].upper() + " 1",)
        accepted_scopes = scope_roles or (role,)
        def _matches_any_scope(cfg, agent_row):
            return any(matches_scope(cfg, agent_row, sr) for sr in accepted_scopes)
        if any(a["id"] != entry.get("agent_id") and _matches_any_scope(scope, a)
               and any(m in a["instructions"].splitlines() for m in accepted_markers) for a in remote):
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
            if (not current or not _matches_any_scope(old, current)
                    or not any(m in current["instructions"].splitlines() for m in accepted_markers)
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
    scanner = companion(
        "scan", "multica-scanbot-catalog",
        role_title="Featurebot", legacy_roles=("Scanbot",),
        scope_roles=("scan", "feature"),
        markers=("MTW_NATIVE_FEATUREBOT 1", "MTW_NATIVE_SCANBOT 1"),
    )
    explore = companion(
        "explore", "multica-explorebot-coordinator",
        role_title="Explorebot",
        scope_roles=("explore",),
        markers=("MTW_NATIVE_EXPLOREBOT 1",),
    )
    test_node = companion(
        "test", "multica-testbot-suite",
        node_runtime=test_runtime,
        role_title="Testcasebot", legacy_roles=("Testbot",),
        scope_roles=("testcase", "test"),
        markers=("MTW_NATIVE_TESTCASEBOT 1", "MTW_NATIVE_TESTBOT 1"),
    ) if test_enabled else None
    general = companion("general", "multica-generalbot-reporter") if general_enabled else None
    nodes = [node, intake, scanner, explore] + [n for n in (test_node, general) if n]
    node_runtimes = {
        node["agent_name"]: runtime["id"],
        intake["agent_name"]: intake.pop("_runtime_id"),
        scanner["agent_name"]: scanner.pop("_runtime_id"),
        explore["agent_name"]: explore.pop("_runtime_id"),
    }
    if test_node:
        test_node.pop("_runtime_id", None)
        node_runtimes[test_node["agent_name"]] = test_runtime["id"]
    if general:
        general_rt_id = general.pop("_runtime_id")
        scope["general_workspace"] = general_workspace_setting(
            old,
            workers.get(general["agent_id"]) if general.get("agent_id") else None,
            args,
            force=force,
        )
        node_runtimes[general["agent_name"]] = general_rt_id
        print("Generalbot", general["agent_name"], "只读", "工作区可调用" if scope["general_workspace"] else "仅本人",
              "飞书推送" if scope["general_notify"] else "不推送")
    selected_ids = set(node_runtimes.values()) | getattr(args, "worker_codex_ids", set())
    from codex_accounts import preflight as account_preflight
    account_preflight(home, scope, all_rows, selected_ids, cli)
    reported = getattr(args, "reported_codex_ids", set())
    report_codex_accounts(home, all_rows, selected_ids - reported, cli, contexts={runtime["id"]: auth_context})
    reported.update(selected_ids)
    name, issue_name, scan_name, explore_name = node["agent_name"], intake["agent_name"], scanner["agent_name"], explore["agent_name"]
    test_name = test_node["agent_name"] if test_node else None
    from model_settings import assignments
    raw_models = assignments(getattr(args, "models", None))
    raw_efforts = assignments(getattr(args, "efforts", None))
    model_tier = getattr(args, "model_tier", None)

    _role_aliases = {
        "feature": ("feature", "scan"),
        "scan": ("scan", "feature"),
        "testcase": ("testcase", "test"),
        "test": ("test", "testcase"),
    }
    _legacy_role_titles = {
        "Featurebot": ("Featurebot", "Scanbot"),
        "Testcasebot": ("Testcasebot", "Testbot"),
    }

    def _role_override(table, role_key, eng_name):
        for rk in _role_aliases.get(role_key, (role_key,)):
            val = table.get(f"{rk}.{eng_name}") or table.get(rk)
            if val:
                return val
        return None

    model = getattr(args, "dispatch_model", None) or _role_override(raw_models, "dispatch", node["engine"])
    effort = getattr(args, "dispatch_effort", None) or _role_override(raw_efforts, "dispatch", node["engine"])
    select_settings([node], old, f"dispatch={model}" if model else None,
                    f"dispatch={effort}" if effort else None,
                    codex_home=pinned["codex_home"] if pinned else None,
                    model_tier=model_tier)
    dispatch_explicit_only = bool(model or effort) and model_tier is None
    for entry in (intake, scanner, explore, general):
        if entry is None:
            continue
        erole = entry["role"][:-3].lower()
        emodel = _role_override(raw_models, erole, entry["engine"])
        eeffort = _role_override(raw_efforts, erole, entry["engine"])
        accepted_titles = _legacy_role_titles.get(entry["role"], (entry["role"],))
        prior_entry = next(
            (n for n in old.get("agents", []) if n.get("role") in accepted_titles and (n.get("engine") or "").lower() == entry["engine"]),
            {},
        )
        explicit_request = bool(emodel or eeffort or model_tier is not None)
        first_general_on_catalog = (
            erole == "general"
            and entry["engine"] in ("codex", "antigravity")
            and not dispatch_explicit_only
            and not prior_entry.get("model")
        )
        # Compare with the previous Dispatch settings so matching companions
        # follow a Dispatch-only change while independent choices survive reuse.
        diverged_from_dispatch = bool(
            entry["engine"] != node["engine"]
            or (prior_entry.get("model") and prior_entry["model"] != prior.get("model"))
            or ("thinking_level" in prior_entry and prior_entry["thinking_level"] != prior.get("thinking_level"))
        )
        if explicit_request or first_general_on_catalog or diverged_from_dispatch:
            entry_rt = next((r for r in all_rows if r["id"] == node_runtimes[entry["agent_name"]]), runtime)
            entry_pinned = device_binding(entry_rt) if entry["engine"] == "codex" else None
            try:
                select_settings(
                    [entry],
                    old,
                    f"{erole}={emodel}" if emodel else None,
                    f"{erole}={eeffort}" if eeffort else None,
                    codex_home=entry_pinned["codex_home"] if entry_pinned else None,
                    model_tier=model_tier,
                )
            except ValueError:
                if emodel or eeffort or model_tier is not None or entry["engine"] != node["engine"]:
                    raise
                entry.update({k: node[k] for k in ("model", "thinking_level") if k in node})
        else:
            entry.update({k: node[k] for k in ("model", "thinking_level") if k in node})
    test_grant = None
    if test_node:
        test_model = getattr(args, "test_model", None) or _role_override(raw_models, "testcase", test_node["engine"])
        test_effort = getattr(args, "test_effort", None) or _role_override(raw_efforts, "testcase", test_node["engine"])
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
    watchdog_daemon = (wd.get("daemon") if wd else None) or (gp.get("daemon") if gp else None) or runtime.get("daemon_id")
    watchdog_preview_name = None
    adoptable_wd_agent = None
    adoptable_wd_ap = None
    if watchdog_daemon:
        from watchdog_setup import (
            find_adoptable_watchdog_agent,
            find_adoptable_watchdog_autopilot,
            watchdog_agent_name,
        )
        watchdog_preview_name = (wd.get("agent_name") if wd else None) or watchdog_agent_name(dict(scope, member=member))
        if not wd:
            adoptable_wd_agent = find_adoptable_watchdog_agent(
                dict(scope, agents=old.get("agents") or [], general_patrol_agent_id=old.get("general_patrol_agent_id")),
                remote,
            )
            if force or adoptable_wd_agent is not None:
                ap_listing = cli("autopilot", "list") or {}
                ap_rows = ap_listing.get("autopilots") or []
                if ap_listing.get("total", len(ap_rows)) != len(ap_rows):
                    raise ValueError("Incomplete Autopilot inventory")
                adoptable_wd_ap = find_adoptable_watchdog_autopilot(
                    scope,
                    ap_rows,
                    rules_in_state={p["id"] for p in plans.values() if p.get("id")},
                )
    effective_wd_ap_id = wd["autopilot"] if wd else (adoptable_wd_ap["id"] if adoptable_wd_ap else None)
    extras = extra_autopilots(home, scope, old, plans, cli, watchdog_id=effective_wd_ap_id) if force else []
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
        missing = [line for line in ("native.json", "resources.json", "dispatch-config.json", "dispatch-configs/", "force-updates/") if line not in current_ignore.splitlines()]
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
        if (not matches_control(item, control, scope["project"], scope_digest(scope))
                or not admin_owned(item, scope["owner"], workspace=scope["workspace"], recorded=True)):
            raise ValueError("Native control Issue identity changed")
        metadata = item.get("metadata") or {}
        if not force and MERGE_SLOT_KEY in metadata:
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
        for window in work_schedule.get("windows", [work_schedule]):
            print("工作时间窗口", ",".join(window["days"]),
                  f"{window['start']}-{window['end']}", work_schedule["timezone"],
                  window.get("mode", "沿用缺省模式"),
                  "（窗口外停探索建单并收尾已有工单后暂停，下个窗口开班自动恢复）")
        if work_schedule.get("version") == 2:
            outdated = [workers[aid].get("name", aid) for aid in team["qa"]
                        if WORK_SCHEDULE_WINDOWS_MARKER not in (workers[aid].get("instructions") or "").splitlines()]
            if outdated:
                print("多窗口排班需先更新 QAbot：", ", ".join(outdated))
                if apply:
                    raise ValueError("请先更新执行节点以支持多工作窗口：" + ", ".join(outdated))
    else:
        print("工作时间窗口", "关闭（全天运行）")
    embedded = {k:scope[k] for k in ("workspace", "project", "repository", "branch", "tech_lead", "merge_policy")}
    embedded.update(**ci, protocol=PROTOCOL, owner=scope["owner"], native_scope=scope_digest(scope), control_issue=control,
                    workspace_mode="issue-shared", ci_workers=ci_workers, qa_deploy_precheck=False,
                    unified_intake=True, repo_dir=str(repo),
                    scan_publish=grant["publish"],
                    test_publish=(test_grant["publish"] if test_grant else "skip"),
                    dispatcher_agent=node.get("agent_id", "PENDING_DISPATCH_ID"),
                    explore_agent=explore.get("agent_id", "PENDING_EXPLORE_ID"),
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
    if old.get("legacy_run_fence"):
        embedded["legacy_run_fence"] = old["legacy_run_fence"]
    if intake.get("agent_id"):
        embedded["issuebot_agent"] = {
            "id": intake["agent_id"], "runtime_id": node_runtimes[issue_name],
            "name": issue_name, "max_concurrent_tasks": issue_limit,
        }
    if scanner.get("agent_id"):
        embedded["pools"]["scan"] = [{
            "id": scanner["agent_id"], "runtime_id": node_runtimes[scan_name],
            "name": scan_name, "max_concurrent_tasks": 1,
        }]
    if test_node and test_node.get("agent_id"):
        embedded["pools"]["testcase"] = [{
            "id": test_node["agent_id"], "runtime_id": test_runtime["id"],
            "name": test_name, "max_concurrent_tasks": 1,
        }]
    if scope.get("profile"):
        embedded["profile"] = scope["profile"]
    if scope.get("qa_surface") == "cli":
        embedded["qa_surface"] = "cli"
    if scope.get("audit_modules"):
        embedded["audit_modules"] = list(scope["audit_modules"])
    if trial:
        embedded["model_trial"] = trial
    dispatch_config_path = write_config(home, embedded) if apply else config_path(home, embedded)
    instructions = render_dispatch(scope, name, embedded, scripts_dir=scripts_dir, config_file=dispatch_config_path)
    node["preview_instructions"] = instructions
    explore_instructions = render_explore(scope, explore_name, embedded, scripts_dir=scripts_dir, config_file=dispatch_config_path)
    explore["preview_instructions"] = explore_instructions
    issue_ws_policy = workspace_policy(repo, scope, common(repo), worktree_root=wt_root)
    for publisher in (scanner, test_node):
        if publisher:
            publisher["workspace_mode"] = "issue-shared"
            publisher["issue_workspace_policy"] = issue_ws_policy
            publisher["preview_instructions"] = render_publisher(
                scope, publisher, scripts_dir, control, grant, test_grant, wt_root=wt_root)
    registration = dict(scope, agents=nodes, retired_agents=list(old.get("retired_agents", [])), issue_members=issue_members, scan_git_authorization=grant,
                        issue_public_to_workspace=issue_workspace,
                        bindings=dict(node_runtimes))
    if test_grant:
        registration["test_git_authorization"] = test_grant
    kwargs = dict(owner=user["id"], local_ids={r["id"] for r in all_rows}, renames=renames,
                  force=force, previous=old)
    if not apply:
        register(registration, registration["bindings"], False, **kwargs)
    for lane, plan in plans.items():
        if lane in ("ci", "scan", "test", "qa_handoff"):
            print(f"Retire legacy {lane} Autopilot", plan["id"], "暂停并保留历史，改由统一两步探索与全工单派发调度")
            continue
        if plan["data"] and plan["data"]["autopilot"]["title"] != plan["spec"]["title"]:
            print("Rename Autopilot", plan["id"], plan["data"]["autopilot"]["title"], "→", plan["spec"]["title"])
        assignee_name = ((patrol_preview_name if (lane == "general_patrol" and patrol_preview_name) else general["agent_name"])
                         if lane in GENERAL_RULES else explore_name if lane in ("qa", "qa_handoff")
                         else scan_name if lane == "scan"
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
        scan_plan = plans.get("scan") or {}
        scan_initial = (scan_plan.get("data") or {}).get("autopilot", {}).get("status")
        scan_id = scan_plan.get("id")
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
        elif watchdog_daemon:
            print("Setup zero-token watchdog", watchdog_preview_name, scripts_dir.parent.name, f"daemon={watchdog_daemon}")
        if gp:
            sync_general_patrol(home, preview_state, scripts_dir, cli, apply=False, force=force)
        elif general and patrol_daemon:
            print("Setup zero-token general patrol", patrol_preview_name, scripts_dir.parent.name, f"daemon={patrol_daemon}")
        scan_bootstrap = bootstrap_scan_if_needed(preview_state, cli, control_metadata=metadata,
                                                  apply=False, scan_active=scan_active, transfer=transfer)
        print_scan_bootstrap(scan_bootstrap)
        verify_skill_bootstrap = bootstrap_verify_skill_if_needed(preview_state, control_metadata=metadata)
        print_verify_skill_bootstrap(verify_skill_bootstrap)
        from feishu_notify import setup_guidance
        feishu_guide = setup_guidance(home, issuebot_name=issue_name, generalbot_name=general["agent_name"] if general else None)
        print(feishu_guide["summary_line"])
        print_general_feishu_status(home, scope, general, renamed_from=renames.get(general["agent_name"]) if general else None)
        preview_result = dict(team, **ci, worker_limits=scope["worker_limits"], merge_policy=scope["merge_policy"], dispatch_backend="multica-native", dispatch=node.get("agent_id", "PREVIEW_DISPATCH"),
                    explorebot=explore.get("agent_id", "PREVIEW_EXPLORE"),
                    issuebot=intake.get("agent_id", "PREVIEW_ISSUEBOT"), featurebot=scanner.get("agent_id", "PREVIEW_FEATUREBOT"), scanbot=scanner.get("agent_id", "PREVIEW_SCANBOT"),
                    issue_concurrency=issue_limit, issue_public_to_workspace=workspace_access,
                    control_issue=control, runtime_status=runtime_status, scan_bootstrap=scan_bootstrap,
                    verify_skill_bootstrap=verify_skill_bootstrap,
                    work_schedule=work_schedule)
        if test_node:
            preview_result["testcasebot"] = test_node.get("agent_id", "PREVIEW_TESTBOT")
            preview_result["testbot"] = test_node.get("agent_id", "PREVIEW_TESTBOT")
            preview_result["test_publish"] = test_grant["publish"]
        if general:
            preview_result["generalbot"] = general.get("agent_id", "PREVIEW_GENERALBOT")
            if patrol_daemon:
                preview_result["general_patrol_agent"] = gp["agent"] if gp else "PREVIEW_GENERAL_PATROL"
        if wd or watchdog_daemon:
            preview_result["watchdog_agent"] = (
                wd["agent"] if wd else (adoptable_wd_agent["id"] if adoptable_wd_agent else "PREVIEW_WATCHDOG")
            )
            preview_result["watchdog_autopilot"] = (
                wd["autopilot"] if wd else (adoptable_wd_ap["id"] if adoptable_wd_ap else "PREVIEW_WATCHDOG_AUTOPILOT")
            )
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
        if scope.get("qa_surface") == "cli":
            test_setup = dict(mode="cli_only", loop=None, target=str(repo), status="skipped_cli_surface")
        else:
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
    for key in ("activation", "embedded", "autopilot_id", "qa_autopilot_id", "qa_handoff_autopilot_id",
                "scan_autopilot_id", "test_autopilot_id", "ci_autopilot_id",
                "retired_ci_autopilot_id", "retired_scan_autopilot_id", "retired_test_autopilot_id",
                "retired_qa_handoff_autopilot_id", "legacy_run_fence",
                "retired_general_commits_autopilot_id", "retired_general_release_autopilot_id",
                "general_patrol_agent_id", "paused_for_update",
                "paused_for_update_ids", "operator_hold", "pause_protection", "work_window",
                "quota_recovery",
                WORK_SCHEDULE_SYNCED, GENERAL_WORKSPACE_SYNCED):
        if key in old:
            state[key] = old[key]
    state["work_schedule"] = work_schedule
    # Save old identities for nodes whose rename or Runtime update is still pending.
    for lane in GENERAL_RULES:
        key = lane + "_autopilot_id"
        if key in old:
            state[key] = old[key]
    legacy_role_map = {"Featurebot": "Scanbot", "Testcasebot": "Testbot"}
    confirmed = []
    for n in nodes:
        prev = previous_by_role.get(n["role"]) or previous_by_role.get(legacy_role_map.get(n["role"], ""))
        if prev and prev.get("agent_id"):
            if "issue_workspace_policy" in n:
                prev = dict(prev, workspace_mode=n["workspace_mode"], issue_workspace_policy=n["issue_workspace_policy"])
            confirmed.append(prev)
        else:
            confirmed.append(n)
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
        if n.get("role") == "Generalbot":
            state[GENERAL_WORKSPACE_SYNCED] = bool(scope["general_workspace"])
        save_progress()
    ids = register(registration, registration["bindings"], True, checkpoint=checkpoint, **kwargs)
    if general:
        state[GENERAL_WORKSPACE_SYNCED] = bool(scope["general_workspace"])
    dispatcher = ids[name]
    explorer_id = ids[explore_name]
    embedded["dispatcher_agent"] = dispatcher
    embedded["explore_agent"] = explorer_id
    embedded["issue_origin_agent_ids"] = sorted(set(embedded.get("issue_origin_agent_ids", [])) | {ids[issue_name]})
    embedded["issuebot_agent"] = {
        "id": ids[issue_name], "runtime_id": node_runtimes[issue_name],
        "name": issue_name, "max_concurrent_tasks": issue_limit,
    }
    embedded["pools"]["scan"] = [{
        "id": ids[scan_name], "runtime_id": node_runtimes[scan_name],
        "name": scan_name, "max_concurrent_tasks": 1,
    }]
    if test_node:
        embedded["test_origin_agent_ids"] = sorted(set(embedded.get("test_origin_agent_ids", [])) | {ids[test_name]})
        embedded["pools"]["testcase"] = [{
            "id": ids[test_name], "runtime_id": test_runtime["id"],
            "name": test_name, "max_concurrent_tasks": 1,
        }]
    dispatch_config_path = write_config(home, embedded)
    final = render_dispatch(scope, name, embedded, scripts_dir=scripts_dir, config_file=dispatch_config_path)
    Path(node["instructions"]).write_text(final, encoding="utf-8")
    final_explore = render_explore(scope, explore_name, embedded, scripts_dir=scripts_dir, config_file=dispatch_config_path)
    Path(explore["instructions"]).write_text(final_explore, encoding="utf-8")
    # Keep runtime identity and merge policy visible in the remote contract.
    rerender_nodes = []
    if final != instructions:
        rerender_nodes.append(node)
    if final_explore != explore_instructions:
        rerender_nodes.append(explore)
    if rerender_nodes:
        register(dict(registration, agents=rerender_nodes), registration["bindings"], True, **dict(kwargs, renames={}))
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
            mtw_explore_id=explorer_id,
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
    with multica_api.uncached_reads():
        confirmed_control = cli("issue", "get", control)
    metadata = confirmed_control.get("metadata") or {}
    if ((not force and MERGE_SLOT_KEY in metadata) or metadata.get("mtw_native_merge_policy") != merge_config or metadata.get("mtw_dispatcher_id") != dispatcher
            or metadata.get("mtw_native_scope") != scope_digest(scope)
            or metadata.get(WORK_SCHEDULE_KEY) != encoded_schedule):
        raise ValueError("Verify merge policy read-back failed")
    state[WORK_SCHEDULE_SYNCED] = encoded_schedule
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
        if lane not in ("ci", "scan", "test", "qa_handoff") and lane not in PROJECT_REPORTS and plan.get("data") is None
    ]
    state["embedded"] = embedded
    precreated_wd_profile = None
    new_watchdog_runner = None
    if not wd and watchdog_daemon:
        from watchdog_setup import ensure_watchdog_profile
        precreated_wd_profile = ensure_watchdog_profile(
            dict(state, member=member),
            scripts_dir,
            cli,
            daemon_id=watchdog_daemon,
        )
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
    if precreated_wd_profile is not None:
        from watchdog_setup import provision_watchdog_runner
        new_watchdog_runner = provision_watchdog_runner(
            dict(state, member=member),
            scripts_dir,
            cli,
            daemon_id=watchdog_daemon,
            profile_pair=precreated_wd_profile,
        )
    resumed_rules = {}
    recovery = None
    if resume and quota_receipt is not None:
        from quota_recovery import KEY as RECOVERY_KEY, encode as encode_recovery, prepare as prepare_recovery
        recovery = prepare_recovery(home, state, plans, cli)
        if recovery is not None:
            state["quota_recovery"] = recovery
            save(home / "native.json", state)
            cli("issue", "metadata", "set", control, "--key", RECOVERY_KEY, "--type", "string",
                "--value", encode_recovery(recovery))
    runtime_status = install_rules(home, state, old, plans, dispatcher, ids[scan_name], ledger, cli,
                                   quota_blocked=blocked, resume=resume, transfer=transfer,
                                   explore_agent=explorer_id,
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
    elif new_watchdog_runner is not None:
        from watchdog_setup import finalize_watchdog_binding
        def _provision_wd():
            created_wd = finalize_watchdog_binding(home, dict(state, member=member), new_watchdog_runner, cli)
            print("Configured zero-token watchdog", created_wd["agent_name"], created_wd["release"])
            return created_wd
        post_jobs["watchdog"] = _provision_wd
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
    if post_results.get("watchdog"):
        wd = post_results["watchdog"]
    ledger.require_resolved()
    scan_bootstrap = post_results.get("scan", dict(action="deferred"))
    print("Native dispatch configured", dispatcher, ap_id, "control", control, "runtime",runtime_status)
    print("Explorebot", explore_name, explorer_id, "Autopilot", state["qa_autopilot_id"])
    print("Issuebot", issue_name, ids[issue_name], "飞书接入请核对该 Agent 的 Messaging → Feishu 绑定")
    print("Featurebot", scan_name, ids[scan_name], "工单化执行(mtw:type:catalog)", catalog)
    if test_node:
        print("Testcasebot", test_name, ids[test_name], "工单化执行(mtw:type:testcase)",
              f"publish={test_grant['publish']}", f"setup={test_setup['status'] if test_setup else 'none'}")
    from feishu_notify import setup_guidance
    from force_reconcile import print_general_feishu_status
    feishu_guide = setup_guidance(home, issuebot_name=issue_name, generalbot_name=general["agent_name"] if general else None)
    print(feishu_guide["summary_line"])
    print_general_feishu_status(home, scope, general, renamed_from=renames.get(general["agent_name"]) if general else None)
    if trigger_scan:
        print_scan_bootstrap(scan_bootstrap)
    verify_skill_bootstrap = bootstrap_verify_skill_if_needed(state, control_metadata=metadata)
    print_verify_skill_bootstrap(verify_skill_bootstrap)
    result = dict(team, **ci, worker_limits=scope["worker_limits"], merge_policy=scope["merge_policy"], dispatch_backend="multica-native", dispatch=dispatcher,
                explorebot=explorer_id,
                issuebot=ids[issue_name], control_issue=control, dispatch_autopilot=ap_id,
                issue_concurrency=issue_limit, issue_public_to_workspace=workspace_access,
                featurebot=ids[scan_name], scanbot=ids[scan_name],
                verify_skill_bootstrap=verify_skill_bootstrap,
                ci_workers=ci_workers,
                qa_dispatch_autopilot=state["qa_autopilot_id"], runtime_status=runtime_status,
                scan_bootstrap=scan_bootstrap, work_schedule=work_schedule)
    result.pop("ci_autopilot", None)
    if general:
        result["generalbot"] = ids[general["agent_name"]]
        result["general_autopilots"] = {
            lane: state[lane + "_autopilot_id"] for lane in GENERAL_RULES
            if lane in plans and lane not in GENERAL_EVENT_LANES
        }
        if state.get("general_patrol_agent_id"):
            result["general_patrol_agent"] = state["general_patrol_agent_id"]
    if test_node:
        result["testcasebot"] = ids[test_name]
        result["testbot"] = ids[test_name]
        result["test_publish"] = test_grant["publish"]
        result["test_playwright_setup"] = test_setup
    if wd:
        result["watchdog_agent"] = wd["agent"]
        result["watchdog_autopilot"] = wd["autopilot"]
    if recovery is not None:
        result["quota_recovery"] = dict(status="verification_pending", until=recovery["until"],
                                       id=recovery["id"])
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
