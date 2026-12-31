"""Refresh pinned nodes in place without touching scheduling or active runs."""
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
import os
import socket
import subprocess
import tempfile
import time

import multica_api as api
import native
import provision
from installation_lock import installation_lock
from force_update import execution_checkpoint
from dispatch_snapshot import config_path, read_config
from installation_sets import descriptor, host_name
from naming import local_name
from native_autopilots import GENERAL_RULES, general_rule_assignee, plan_rules, validate_schedule
from native_contract import MERGE_SLOT_KEY, matches_control, scope_digest, valid_concurrency
from runtime_bundle import runtime_scripts
from resources import admin_owned
from setup_workflow import ROLES, WORKFLOW_VERSION, matches_scope, render_worker, repository_id, worktree
from task_environment import configure_environment, environment_matches, selected_defaults
from workflow_admin import check_project, verify_workflow


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read(home, name):
    path = home / name
    require(path.resolve() == path and path.is_file(), f"Missing or redirected {name}")
    return api.load(path)


def installation(home, repo, set_id):
    meta = descriptor(home)
    require(meta.get("hostname") == host_name() and not meta.get("provisioning")
            and not any(home.glob("*.new")) and not (home / "cleanup-state.json").exists()
            and not (home / "admin-switch.json").exists(), "Installation incomplete or on another machine")
    state = read(home, "native.json")
    manifests = list(home.glob("local-node-*.json"))
    require(len(manifests) == 1, "Expected one local worker manifest")
    workers = read(home, manifests[0].name)
    team = read(home, "team.json")
    require(manifests[0].name == f"local-node-{state['member']}.json"
            and state["workflow_version"] == WORKFLOW_VERSION and state["repository"] == repository_id(repo)
            and state["installation_mode"] == "admin" and state["set_id"] == set_id
            and Path(state["repo_dir"]) == repo and state["embedded"] == read_config(home, state)
            and state["embedded"]["native_scope"] == scope_digest(state)
            and state["embedded"]["control_issue"] == state["control_issue"]
            and not any(state.get(k) for k in ("pending_registration", "pending_runtime_updates",
                                               "activation_rollback_pending", "paused_for_update_ids",
                                               "paused_for_update")),
            "Installation changed or full update pending")
    require(meta.get("owner") == workers.get("owner") == team.get("owner", state["owner"]) == state["owner"],
            "Cached owner mismatch")
    for doc in (meta, team, workers):
        for key in ("workspace", "project", "repo_dir", "set_id", "installation_mode"):
            require(doc.get(key) == state[key], "Cached installation mismatch: " + key)
    for doc in (team, workers):
        for key in ("branch", "repository", "tech_lead", "profile", "workflow_version"):
            require(doc.get(key) == state.get(key), "Cached project mismatch: " + key)
        require((doc.get("qa_surface") or "web") == (state.get("qa_surface") or "web"),
                "Cached project mismatch: qa_surface")
    require(not read(home, "resources.json").get("pending"), "Unresolved resource creation")
    require(team.get("control_issue") == state["control_issue"]
            and team.get("merge_policy") == state["merge_policy"] == state["embedded"]["merge_policy"],
            "Inconsistent workflow or merge policy")
    for node in native.native_agents(state):
        key = "dispatch" if node["role"] == "Dispatchbot" else node["role"].lower()
        require(team.get(key) == node["agent_id"], "Admin node identity mismatch: " + key)
    for role in ROLES:
        require(team[role] == state[role], "Worker roster changed: " + role)
    return state, workers


def render(home, state, workers, node, scripts):
    name, role = node["agent_name"], node["role"][:-3].lower()
    repo = Path(state["repo_dir"])
    directory = Path(node["working_directory"])
    require(directory.is_dir(), f"Missing worktree for {name}")
    worktree(repo, directory, "refs/remotes/origin/" + state["branch"])
    if role in ROLES:
        grant = workers.get("verify_git_authorization")
        if role == "verify":
            fields = ("workspace", "project", "owner", "repository", "branch", "member", "set_id", "profile")
            require(grant and grant.get("scope") == {k: workers.get(k) for k in fields},
                    "Verify authorization scope changed")
        text, policy = render_worker(workers, role, name, directory, node["max_concurrent_tasks"],
                                     repo, home, scripts, workers.get("worktree_root"), grant)
        if role != "qa":
            require(node.get("issue_workspace_policy") == policy, "Issue workspace policy changed")
        return text
    if role == "dispatch":
        return native.render_dispatch(state, name, state["embedded"], scripts_dir=scripts,
                                      config_file=config_path(home, state["embedded"]))
    if role == "explore":
        return native.render_explore(state, name, state["embedded"], scripts_dir=scripts,
                                     config_file=config_path(home, state["embedded"]))
    if role in ("scan", "feature", "test", "testcase"):
        scan = native.scan_authorization(state, state["owner"], state, None)
        test = native.test_authorization(state, state["owner"], state, None) if role in ("test", "testcase") else None
        require(scan["publish"] in ("allow", "split", "deny") and
                (not test or test["publish"] in ("allow", "deny")), "Publisher authorization changed")
        return native.render_publisher(state, node, scripts, state["control_issue"], scan, test, wt_root=state.get("worktree_root"))
    return native.render_admin_node(state, node, scripts_dir=scripts, HOME=home, SCOPE=scope_digest(state))


def control(state, *, force=False):
    iid = state["control_issue"]
    item = api.cli("issue", "get", iid)
    meta = item.get("metadata") or {}
    require(matches_control(item, iid, state["project"], scope_digest(state))
            and admin_owned(item, state["owner"], recorded=True)
            and item.get("workspace_id") == state["workspace"]
            and meta.get("mtw_native_scope") == scope_digest(state)
            and meta.get("mtw_dispatcher_id") == state["embedded"]["dispatcher_agent"]
            and (force or MERGE_SLOT_KEY not in meta) and not meta.get("mtw_admin_transfer")
            and not meta.get("mtw_native_maintenance"), "CONTROL changed, merging or under maintenance")


def rules(home, state):
    plans = plan_rules(home, state, state, api.cli)
    unified = (state.get("embedded") or {}).get("unified_intake") is True
    for lane, plan in plans.items():
        data, spec = plan["data"], plan["spec"]
        if lane == "test" and not plan["id"] and not any(n["role"] in ("Testcasebot", "Testbot") for n in state["agents"]):
            continue
        if lane in ("ci", "scan", "test", "qa_handoff") and state.get(f"retired_{lane}_autopilot_id") == plan["id"]:
            require(data and data["autopilot"]["status"] == "paused", "Rule migration requires full update")
            continue
        role_set = {"Generalbot"} if lane.startswith("general_") else {
            "dev": {"Dispatchbot"},
            "qa": {"Explorebot"} if unified else {"Explorebot", "Dispatchbot"},
            "qa_handoff": {"Explorebot", "Dispatchbot"},
            "scan": {"Featurebot", "Scanbot"}, "test": {"Testcasebot", "Testbot"},
        }.get(lane, set())
        assignee_ok = (
            any(n["role"] == "Generalbot" for n in state["agents"])
            and data["autopilot"]["assignee_id"] == general_rule_assignee(state, lane)
            if (data and lane in GENERAL_RULES)
            else bool(data and any(n["role"] in role_set and n["agent_id"] == data["autopilot"]["assignee_id"]
                                   for n in state["agents"]))
        )
        require(data and lane not in ("ci", "scan", "test", "qa_handoff") and state.get(spec["state_key"]) == plan["id"]
                and assignee_ok
                and data["autopilot"]["title"] == spec["title"]
                and data["autopilot"]["description"] == spec["prompt"], "Rule migration requires full update")
        validate_schedule(data["triggers"], spec, allow_legacy=(lane == "general_patrol"))


def grants(text):
    # Do not restore a revoked grant from an out-of-date local manifest.
    return [line for line in text.splitlines() if line.startswith(
        ("MTW_VERIFY_", "提交和推送选择为 ", "清单模式=", "授权 allow。", "授权 deny。"))]


@dataclass
class Change:
    agent: dict
    node: dict
    manifest: dict
    path: Path
    previous: str
    desired: str
    flags: list
    allowed: object
    environment: bool


def inspect(home, state, workers, roles, scripts, *, force=False):
    return plan_changes(home, state, workers, roles, scripts, force=force, render_node=render,
                        authority=lambda: check_project(api.cli, workers, state, state["owner"]))


def plan_changes(home, state, workers, roles, scripts, *, force, render_node, authority):
    """Read-only plan shared by administrator refresh and the scoped RSI publisher."""
    admins = native.native_agents(state)
    require(admins and admins[0]["agent_id"] == state["embedded"]["dispatcher_agent"], "Dispatch mismatch")
    role_aliases = {"scan": "feature", "test": "testcase"}
    normalized_roles = {role_aliases.get(r, r) for r in roles}
    selected = [n for n in workers["agents"] + admins if role_aliases.get(n["role"][:-3].lower(), n["role"][:-3].lower()) in normalized_roles]
    require(normalized_roles == {role_aliases.get(n["role"][:-3].lower(), n["role"][:-3].lower()) for n in selected}
            and len(selected) == len({n["agent_id"] for n in selected}), "Unknown or duplicate node")
    project = state["project"]
    jobs = {
        "authority": authority,
        "workflow": lambda: verify_workflow(api.cli, state, read(home, "resources.json")),
        "rules": lambda: rules(home, state),
        "control": lambda: control(state, force=force),
        "project": lambda: api.cli("project", "get", project),
        "runtimes": lambda: api.cli("runtime", "list"),
    }
    for node in selected:
        jobs[node["agent_id"]] = lambda n=node: api.cli("agent", "get", n["agent_id"])
    data = api.parallel_reads(jobs)
    p = data["project"]
    require(p["id"] == project and p["workspace_id"] == state["workspace"] and not p.get("archived_at"),
            "Project changed or archived")
    changes = []
    for node in selected:
        name, aid, role = node["agent_name"], node["agent_id"], node["role"][:-3].lower()
        manifest = workers if role in ROLES else state
        agent = data[aid]
        runtime = provision.unique(data["runtimes"], "id", manifest["bindings"][name])
        daemon = os.environ.get("MULTICA_DAEMON_ID")
        host = socket.gethostname().lower()
        require(runtime and runtime["owner_id"] == state["owner"] and runtime["provider"].lower() == node["engine"]
                and runtime["workspace_id"] == state["workspace"]
                and (runtime.get("daemon_id") == daemon if daemon else
                     (runtime.get("device_info") or "").split(" · ")[0].strip().lower() in {host, host_name()})
                and agent["id"] == aid and agent["name"] == name and agent["workspace_id"] == state["workspace"]
                and admin_owned(agent, state["owner"]) and agent["owner_id"] == state["owner"]
                and agent["runtime_id"] == runtime["id"]
                and not agent.get("archived_at") and agent["status"] != "archived" and matches_scope(state, agent, role)
                and (role not in ROLES or aid in state[role]),
                "Node binding changed: " + name)
        require(valid_concurrency(role, node.get("max_concurrent_tasks", 1)), "Invalid concurrency: " + name)
        allowed, permissions = None, []
        if force:
            allowed, permissions = provision.node_permissions(
                manifest, node, manifest.get("allow_dispatchers"), state["owner"], force=True)
        settings, changed = provision.setting_flags(
            agent, node, provision.arguments(node.get("custom_args")), allowed, permissions,
            force=force)
        require(force or not changed, "Node settings changed: " + name)
        path = home / "skills" / local_name(name) / "SKILL.md"
        require(path.resolve() == path == Path(node["instructions"]), "Invalid node instructions path")
        previous = path.read_text(encoding="utf8")
        desired = render_node(home, state, workers, node, scripts)
        current = agent["instructions"].strip()
        require(grants(current) == grants(desired), "Git authorization change requires full update: " + name)
        require(matches_scope(state, dict(name=name, instructions=desired), role)
                and (force or current in (previous.strip(), desired.strip())), "Remote instructions changed: " + name)
        environment = False
        if force and node["engine"] == "codex" and manifest.get("managed_task_environment"):
            environment = not environment_matches(api.cli, aid, selected_defaults(manifest), force=True)
        remote_changed = agent["instructions"] != desired if force else current != desired.strip()
        local_changed = previous != desired if force else previous.strip() != desired.strip()
        if not (changed or remote_changed or local_changed or environment):
            print("Unchanged", name)
            continue
        flags = []
        if remote_changed or changed:
            flags = ["--instructions", desired]
            if changed:
                flags.extend(settings)
            try:
                api.check_command_length(api.cli_command("agent", "update", aid, *flags))
            except ValueError:
                # Long QA instructions can exceed CreateProcessW's limit.
                # Validate the remaining settings at preview without writing a file.
                flags = ["--instructions-file", "", *flags[2:]]
                api.check_command_length(api.cli_command("agent", "update", aid, *flags))
        changes.append(Change(agent, node, manifest, path, previous, desired, flags, allowed, environment))
    return changes


def replace(path, previous, text):
    require(path.resolve() == path and path.read_text(encoding="utf8") == previous, "Local instructions changed")
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            stream.write(text)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def publish(state, change, *, force=False):
    agent, node = change.agent, change.node
    aid = agent["id"]
    if change.flags or change.environment:
        # A run keeps its pinned release. Only the next run reads the new instructions.
        # Force additionally reconciles managed settings.
        with api.uncached_reads():
            api.parallel_reads({"control": lambda: control(state, force=force), "agent": lambda: provision.refresh_agent(agent)})
    if change.flags:
        # A lost response may already have applied the change. Always verify, never replay.
        use_file = change.flags[0] == "--instructions-file"
        with tempfile.TemporaryDirectory(prefix="mtw-refresh-") if use_file else nullcontext() as folder:
            flags = change.flags
            if use_file:
                path = Path(folder) / "instructions.txt"
                path.write_bytes(change.desired.encode("utf8"))
                flags = ["--instructions-file", str(path), *flags[2:]]
                api.check_command_length(api.cli_command("agent", "update", aid, *flags))
            with suppress(RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                api.cli("agent", "update", aid, *flags)
        if force:
            provision.verify_arguments(aid, agent["name"], agent["runtime_id"],
                                       provision.arguments(node.get("custom_args")), state["owner"], change.allowed,
                                       instructions=change.desired, concurrency=node.get("max_concurrent_tasks", 1),
                                       exact_node=node)
        else:
            provision.refresh_agent(dict(agent, instructions=change.desired))
    if change.environment:
        configure_environment(change.manifest, node, aid, agent["runtime_id"], state["owner"], True, api.cli, force=True)
    replace(change.path, change.previous, change.desired)
    print("Verified", agent["name"])


def _sync_members_once(home, repo, force):
    from member_sync import manual

    set_id = read(home, "native.json")["set_id"]
    with installation_lock(home, "member sync"):
        state, workers = installation(home, repo, set_id)
        api.workspace_id.set(state["workspace"])
        api.profile.set(state.get("profile") or None)
        with execution_checkpoint(home, state, api.cli, enabled=force):
            scripts = runtime_scripts(home, apply=False)
            manual(home, state, workers, set(ROLES), Path(__file__).resolve().parents[1],
                   scripts.parent.name, True)


def sync_enrolled_members(home, repo, *, force=False):
    """A full administrator update also moves every enrolled member node to the same release.

    The local nodes and settings are already current when this runs. Enrollment, signed
    authorization, main CI and offline checks are enforced by member_sync itself; a refused
    member never blocks the local update, but it is reported to the caller.

    With force, one specific refusal is resolved: a member edited their node after the
    approved enrollment. The administrator then re-enrolls through the password-gated RSI
    setup, which records the node's current state as the new baseline, and the sync is
    retried exactly once. Every other refusal stays final.
    """
    from member_sync import MemberDrift

    try:
        try:
            _sync_members_once(home, repo, force)
        except MemberDrift as drift:
            if not force:
                raise
            print(f"{drift}。--force：由管理员验密重新登记成员基线并覆盖其自行修改，然后重试一次。")
            from project_rsi_setup import configure
            configure(home, "sync", apply=True, cli=api.cli, force=True, sync_members=True)
            _sync_members_once(home, repo, force)
    except (ValueError, RuntimeError, OSError) as error:
        raise RuntimeError(f"本机节点已更新，但成员节点同步未完成：{error}") from error


SUPPORTED_ROLES = set(ROLES) | {"dispatch", "explore", "issue", "scan", "feature", "test", "testcase", "general"}


def validate_requested_roles(requested):
    names = requested.split(",")
    roles = set(names)
    require(requested == "all" or (len(roles) == len(names) and roles <= SUPPORTED_ROLES),
            "Specify comma-separated node roles or all")
    return roles


def refresh(home, repo, set_id, requested, *, apply=False, force=False):
    start = time.monotonic()
    roles = validate_requested_roles(requested)
    supported = SUPPORTED_ROLES
    with installation_lock(home, "node refresh") if apply else nullcontext():
        state, workers = installation(home, repo, set_id)
        if requested == "all":
            roles = {n["role"][:-3].lower() for n in workers["agents"] + native.native_agents(state)}
            require(roles <= supported, "Unknown installed role")
        require(
            "dispatch" not in roles
            or state.get("qa_handoff_autopilot_id")
            or state.get("retired_qa_handoff_autopilot_id")
            or (state.get("embedded") or {}).get("unified_intake"),
            "QA handoff protocol requires a full workflow update before refreshing Dispatch",
        )
        api.workspace_id.set(state["workspace"])
        api.profile.set(state.get("profile") or None)
        with execution_checkpoint(home, state, api.cli, enabled=apply and force):
            scripts = runtime_scripts(home, apply=False)
            changes = inspect(home, state, workers, roles, scripts, force=force)
            wd_active = (home / "watchdog-binding.json").is_file() and ("dispatch" in roles or requested == "all")
            gp_active = (home / "general-patrol-binding.json").is_file() and ("general" in roles or requested == "all")
            if wd_active:
                from force_reconcile import sync_watchdog
                sync_watchdog(home, state, scripts, api.cli, apply=False, force=force)
            if gp_active:
                from force_reconcile import sync_general_patrol
                sync_general_patrol(home, state, scripts, api.cli, apply=False, force=force)
            for change in changes:
                print("Update", change.agent["name"], change.agent["status"])
            from member_sync import manual
            manual(home, state, workers, roles, Path(__file__).resolve().parents[1], scripts.parent.name, apply)
            if apply and (changes or wd_active or gp_active):
                require(runtime_scripts(home, apply=True) == scripts, "Runtime changed after preview")
                for change in changes:
                    publish(state, change, force=force)
                if wd_active:
                    from force_reconcile import sync_watchdog
                    sync_watchdog(home, state, scripts, api.cli, apply=True, force=force)
                if gp_active:
                    from force_reconcile import sync_general_patrol
                    sync_general_patrol(home, state, scripts, api.cli, apply=True, force=force)
            print("Applied" if apply else "Preview", scripts.parent.name, len(changes), "nodes",
                  round(time.monotonic() - start, 2), "seconds")
