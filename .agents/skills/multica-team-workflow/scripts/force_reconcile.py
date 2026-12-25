"""Full --force reconciliation for Watchdog, extra managed agents, and Feishu status."""

import json
from pathlib import Path

from multica_api import hydrate_instructions, load, parallel_calls, parallel_reads
from naming import bot_name
from native_contract import scope_digest
from resources import save
from watchdog_identity import pinned_rules


def prune_ledger(home, kind, ids):
    """Remove deleted managed resource IDs from resources.json without touching other entries."""
    removed = set(ids)
    if not removed or not home:
        return
    path = Path(home) / "resources.json"
    if not path.is_file() or path.is_symlink() or path.resolve() != path:
        return
    data = load(path)
    before = data.get("created", [])
    after = [e for e in before if not (e.get("kind") == kind and e.get("id") in removed)]
    if len(after) != len(before):
        data["created"] = after
        save(path, data)


def watchdog_binding(home, state):
    path = Path(home) / "watchdog-binding.json"
    if not path.is_file():
        return None
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected watchdog-binding.json")
    binding = load(path)
    if (binding.get("scope") != scope_digest(state)
            or any(binding.get(k) != state.get(k)
                   for k in ("workspace", "project", "owner", "control_issue", "repository", "branch", "tech_lead"))):
        raise ValueError("Watchdog binding belongs to another installation")
    return binding


def sync_watchdog(home, state, scripts_dir, cli, *, apply=False, force=False, python_cmd=None):
    """Keep an installed Watchdog pinned to the latest release and exact settings."""
    binding = watchdog_binding(home, state)
    if not binding:
        return None
    release = Path(scripts_dir).parent.name
    desired_args = ["-I", "-B", "-X", "utf8", str(Path(scripts_dir) / "watchdog_runtime.py")]
    desired_rules = pinned_rules(state)
    desired_name = binding.get("agent_name") or bot_name(
        "watchdog",
        state["member"],
        state.get("machine", ""),
        "python",
        state.get("postfix", ""),
        state.get("set_id", "default"),
    )
    initial = parallel_reads({
        "profiles": lambda: cli("runtime", "profile", "list"),
        "agent": lambda: cli("agent", "get", binding["agent"]),
        "autopilot": lambda: cli("autopilot", "get", binding["autopilot"]),
    })
    profile = next((p for p in initial["profiles"] if p["id"] == binding["runtime_profile"]), None)
    if not profile or profile.get("daemon_id") != binding.get("daemon"):
        raise ValueError("Watchdog runtime profile missing or moved")
    agent = initial["agent"]
    if (agent.get("id") != binding["agent"] or agent.get("archived_at")
            or agent.get("owner_id") != binding["owner"] or agent.get("workspace_id") != binding["workspace"]):
        raise ValueError("Watchdog agent identity changed")
    detail = initial["autopilot"]
    rule = detail["autopilot"]
    if (rule.get("id") != binding["autopilot"] or rule.get("project_id") != binding["project"]
            or rule.get("workspace_id") != binding["workspace"] or rule.get("created_by_id") != binding["owner"]
            or rule.get("created_by_type") != "member"):
        raise ValueError("Watchdog autopilot identity changed")

    cmd_name = str(profile.get("command_name") or "")
    cmd_path = Path(cmd_name)
    pinned_cmd = python_cmd or binding.get("command_name") or None
    if pinned_cmd:
        valid_cmd = cmd_name == pinned_cmd
    else:
        valid_cmd = (
            cmd_name.lower() in ("python", "python3", "python.exe", "python3.exe")
            or (cmd_path.is_absolute() and cmd_path.name.lower() in ("python", "python3", "python.exe", "python3.exe"))
        )
    target_cmd = pinned_cmd or (cmd_name if valid_cmd else "python")
    profile_changed = (
        not valid_cmd
        or not profile.get("enabled")
        or profile.get("fixed_args") != desired_args
    )
    agent_changed = (
        agent.get("name") != desired_name
        or agent.get("runtime_id") != binding["runtime"]
        or agent.get("permission_mode") != "private"
        or agent.get("max_concurrent_tasks") != 1
        or agent.get("instructions") != binding["instructions"]
        or (agent.get("custom_args") or []) != binding.get("custom_args", [])
    )
    rule_changed = (
        rule.get("description") != binding["prompt"]
        or rule.get("assignee_id") != binding["agent"]
        or rule.get("execution_mode") != "run_only"
    )
    triggers = detail.get("triggers") or []
    trigger_changed = (
        len(triggers) != 1
        or triggers[0].get("id") != binding["trigger"]
        or triggers[0].get("kind", "schedule") != "schedule"
        or triggers[0].get("cron_expression") != binding["cron"]
        or triggers[0].get("timezone") != "Asia/Shanghai"
        or triggers[0].get("enabled") is not True
    )
    binding_changed = (
        binding.get("release") != release
        or binding.get("rules") != desired_rules
        or binding.get("agent_name") != desired_name
        or (python_cmd is not None and binding.get("command_name") != target_cmd)
    )
    if not any((profile_changed, agent_changed, rule_changed, trigger_changed, binding_changed)):
        print("Unchanged watchdog", desired_name, release)
        return binding
    if not force and (agent_changed or rule_changed or trigger_changed):
        raise ValueError("Watchdog remote settings drifted; run with --force to reconcile")

    print("Update watchdog", desired_name, f"{binding.get('release')} -> {release}")
    if not apply:
        preview_binding = dict(binding, release=release, rules=desired_rules, agent_name=desired_name)
        if pinned_cmd or "command_name" in binding:
            preview_binding["command_name"] = target_cmd
        return preview_binding

    write_jobs = {}
    if profile_changed:
        def _sync_profile():
            cli("runtime", "profile", "update", binding["runtime_profile"],
                "--command-name", target_cmd, "--fixed-args", json.dumps(desired_args), "--enabled")
            refreshed = next((p for p in cli("runtime", "profile", "list") if p["id"] == binding["runtime_profile"]), None)
            if (not refreshed or refreshed.get("fixed_args") != desired_args or not refreshed.get("enabled")
                    or (pinned_cmd and refreshed.get("command_name") != target_cmd)):
                raise ValueError("Watchdog runtime profile read-back failed")
        write_jobs["profile"] = _sync_profile
    if agent_changed:
        def _sync_agent():
            cli("agent", "update", binding["agent"],
                "--name", desired_name,
                "--runtime-id", binding["runtime"],
                "--instructions", binding["instructions"],
                "--permission-mode", "private",
                "--max-concurrent-tasks", "1",
                "--custom-args", json.dumps(binding.get("custom_args", [])))
            saved_agent = cli("agent", "get", binding["agent"])
            if (saved_agent.get("name") != desired_name or saved_agent.get("instructions") != binding["instructions"]
                    or saved_agent.get("permission_mode") != "private" or saved_agent.get("max_concurrent_tasks") != 1
                    or (saved_agent.get("custom_args") or []) != binding.get("custom_args", [])):
                raise ValueError("Watchdog agent read-back failed")
        write_jobs["agent"] = _sync_agent
    new_trigger_id = binding["trigger"]
    if rule_changed or trigger_changed:
        def _sync_autopilot():
            if rule_changed:
                cli("autopilot", "update", binding["autopilot"],
                    "--description", binding["prompt"],
                    "--agent", binding["agent"],
                    "--mode", "run_only")
            tid = binding["trigger"]
            if trigger_changed:
                keep = next((t for t in triggers if t.get("id") == binding["trigger"] and t.get("kind", "schedule") == "schedule"), None)
                if not keep:
                    keep = next((t for t in triggers if t.get("kind", "schedule") == "schedule"), None)
                for t in triggers:
                    if not keep or t.get("id") != keep.get("id"):
                        cli("autopilot", "trigger-delete", binding["autopilot"], t["id"])
                if keep:
                    cli("autopilot", "trigger-update", binding["autopilot"], keep["id"],
                        "--cron", binding["cron"], "--timezone", "Asia/Shanghai", "--enabled")
                    tid = keep["id"]
                else:
                    cli("autopilot", "trigger-add", binding["autopilot"], "--kind", "schedule",
                        "--cron", binding["cron"], "--timezone", "Asia/Shanghai")
                    fresh_triggers = cli("autopilot", "get", binding["autopilot"])["triggers"]
                    if len(fresh_triggers) != 1:
                        raise ValueError("Watchdog trigger recreation failed")
                    tid = fresh_triggers[0]["id"]
            fresh_detail = cli("autopilot", "get", binding["autopilot"])
            fresh_rule = fresh_detail["autopilot"]
            fresh_triggers = fresh_detail["triggers"]
            if (fresh_rule.get("description") != binding["prompt"] or fresh_rule.get("assignee_id") != binding["agent"]
                    or len(fresh_triggers) != 1 or fresh_triggers[0].get("id") != tid
                    or fresh_triggers[0].get("cron_expression") != binding["cron"]
                    or fresh_triggers[0].get("timezone") != "Asia/Shanghai"
                    or fresh_triggers[0].get("enabled") is not True):
                raise ValueError("Watchdog autopilot read-back failed")
            return tid
        write_jobs["autopilot"] = _sync_autopilot
    if write_jobs:
        write_results = parallel_calls(write_jobs)
        if "autopilot" in write_results:
            new_trigger_id = write_results["autopilot"]

    updated = dict(binding, release=release, rules=desired_rules, agent_name=desired_name, trigger=new_trigger_id,
                   command_name=target_cmd)
    save(Path(home) / "watchdog-binding.json", updated)
    print("Verified watchdog", desired_name, release)
    return updated


def general_patrol_binding(home, state):
    path = Path(home) / "general-patrol-binding.json"
    if not path.is_file():
        return None
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected general-patrol-binding.json")
    binding = load(path)
    if (binding.get("scope") != scope_digest(state)
            or any(binding.get(k) != state.get(k)
                   for k in ("workspace", "project", "owner", "control_issue", "repository", "branch"))):
        raise ValueError("General patrol binding belongs to another installation")
    return binding


def sync_general_patrol(home, state, scripts_dir, cli, *, apply=False, force=False):
    """Keep an installed zero-token General Patrol runner pinned to the latest release and exact settings."""
    from native_autopilots import GENERAL_PATROL_LEGACY_CRONS, GENERAL_RULES
    binding = general_patrol_binding(home, state)
    if not binding:
        return None
    release = Path(scripts_dir).parent.name
    desired_args = ["-I", "-B", "-X", "utf8", str(Path(scripts_dir) / "general_patrol_runtime.py")]
    desired_cron = GENERAL_RULES["general_patrol"][1]
    legacy_crons = set(GENERAL_PATROL_LEGACY_CRONS)
    desired_name = binding.get("agent_name") or bot_name(
        "patrol",
        state["member"],
        state.get("machine", ""),
        "python",
        state.get("postfix", ""),
        state.get("set_id", "default"),
    )
    initial = parallel_reads({
        "profiles": lambda: cli("runtime", "profile", "list"),
        "agent": lambda: cli("agent", "get", binding["agent"]),
        "autopilot": lambda: cli("autopilot", "get", binding["autopilot"]),
    })
    profile = next((p for p in initial["profiles"] if p["id"] == binding["runtime_profile"]), None)
    if not profile or profile.get("daemon_id") != binding.get("daemon"):
        raise ValueError("General patrol runtime profile missing or moved")
    agent = initial["agent"]
    if (agent.get("id") != binding["agent"] or agent.get("archived_at")
            or agent.get("owner_id") != binding["owner"] or agent.get("workspace_id") != binding["workspace"]):
        raise ValueError("General patrol agent identity changed")
    detail = initial["autopilot"]
    rule = detail["autopilot"]
    if (rule.get("id") != binding["autopilot"] or rule.get("project_id") != binding["project"]
            or rule.get("workspace_id") != binding["workspace"] or rule.get("created_by_id") != binding["owner"]
            or rule.get("created_by_type") != "member"):
        raise ValueError("General patrol autopilot identity changed")

    cmd_name = str(profile.get("command_name") or "")
    cmd_path = Path(cmd_name)
    # A binding that recorded its interpreter pins the profile to exactly that command.
    # Older bindings did not record it, so they keep the previous "any Python" tolerance
    # until the next write stores the observed (valid) command.
    pinned_cmd = binding.get("command_name") or None
    if pinned_cmd:
        valid_cmd = cmd_name == pinned_cmd
    else:
        valid_cmd = (
            cmd_name.lower() in ("python", "python3", "python.exe", "python3.exe")
            or (cmd_path.is_absolute() and cmd_path.name.lower() in ("python", "python3", "python.exe", "python3.exe"))
        )
    target_cmd = pinned_cmd or (cmd_name if valid_cmd else "python")
    profile_changed = (
        not valid_cmd
        or not profile.get("enabled")
        or profile.get("fixed_args") != desired_args
    )
    agent_changed = (
        agent.get("name") != desired_name
        or agent.get("runtime_id") != binding["runtime"]
        or agent.get("permission_mode") != "private"
        or agent.get("max_concurrent_tasks") != 1
        or agent.get("instructions") != binding["instructions"]
        or (agent.get("custom_args") or []) != binding.get("custom_args", [])
    )
    rule_changed = (
        rule.get("description") != binding["prompt"]
        or rule.get("assignee_id") != binding["agent"]
        or rule.get("execution_mode") != "run_only"
    )
    triggers = detail.get("triggers") or []
    trigger_legacy_migration = (
        len(triggers) == 1
        and triggers[0].get("id") == binding["trigger"]
        and triggers[0].get("kind", "schedule") == "schedule"
        and triggers[0].get("cron_expression") in legacy_crons
        and triggers[0].get("timezone") == "Asia/Shanghai"
        and triggers[0].get("enabled") is True
    )
    trigger_changed = (
        len(triggers) != 1
        or triggers[0].get("id") != binding["trigger"]
        or triggers[0].get("kind", "schedule") != "schedule"
        or triggers[0].get("cron_expression") != desired_cron
        or triggers[0].get("timezone") != "Asia/Shanghai"
        or triggers[0].get("enabled") is not True
    )
    binding_changed = (
        binding.get("release") != release
        or binding.get("agent_name") != desired_name
        or binding.get("cron") != desired_cron
    )
    if not any((profile_changed, agent_changed, rule_changed, trigger_changed, binding_changed)):
        print("Unchanged general patrol", desired_name, release)
        return binding
    if not force and (agent_changed or rule_changed or (trigger_changed and not trigger_legacy_migration)):
        raise ValueError("General patrol remote settings drifted; run with --force to reconcile")

    print("Update general patrol", desired_name, f"{binding.get('release')} -> {release}")
    if not apply:
        return dict(binding, release=release, agent_name=desired_name, cron=desired_cron)

    write_jobs = {}
    if profile_changed:
        def _sync_profile():
            cli("runtime", "profile", "update", binding["runtime_profile"],
                "--command-name", target_cmd, "--fixed-args", json.dumps(desired_args), "--enabled")
            refreshed = next((p for p in cli("runtime", "profile", "list") if p["id"] == binding["runtime_profile"]), None)
            if not refreshed or refreshed.get("fixed_args") != desired_args or not refreshed.get("enabled"):
                raise ValueError("General patrol runtime profile read-back failed")
        write_jobs["profile"] = _sync_profile
    if agent_changed:
        def _sync_agent():
            cli("agent", "update", binding["agent"],
                "--name", desired_name,
                "--runtime-id", binding["runtime"],
                "--instructions", binding["instructions"],
                "--permission-mode", "private",
                "--max-concurrent-tasks", "1",
                "--custom-args", json.dumps(binding.get("custom_args", [])))
            saved_agent = cli("agent", "get", binding["agent"])
            if (saved_agent.get("name") != desired_name or saved_agent.get("instructions") != binding["instructions"]
                    or saved_agent.get("permission_mode") != "private" or saved_agent.get("max_concurrent_tasks") != 1
                    or (saved_agent.get("custom_args") or []) != binding.get("custom_args", [])):
                raise ValueError("General patrol agent read-back failed")
        write_jobs["agent"] = _sync_agent
    new_trigger_id = binding["trigger"]
    if rule_changed or trigger_changed:
        def _sync_autopilot():
            if rule_changed:
                cli("autopilot", "update", binding["autopilot"],
                    "--description", binding["prompt"],
                    "--agent", binding["agent"],
                    "--mode", "run_only")
            tid = binding["trigger"]
            if trigger_changed:
                keep = next((t for t in triggers if t.get("id") == binding["trigger"] and t.get("kind", "schedule") == "schedule"), None)
                if not keep:
                    keep = next((t for t in triggers if t.get("kind", "schedule") == "schedule"), None)
                for t in triggers:
                    if not keep or t.get("id") != keep.get("id"):
                        cli("autopilot", "trigger-delete", binding["autopilot"], t["id"])
                if keep:
                    cli("autopilot", "trigger-update", binding["autopilot"], keep["id"],
                        "--cron", desired_cron, "--timezone", "Asia/Shanghai", "--enabled")
                    tid = keep["id"]
                else:
                    cli("autopilot", "trigger-add", binding["autopilot"], "--kind", "schedule",
                        "--cron", desired_cron, "--timezone", "Asia/Shanghai")
                    fresh_triggers = cli("autopilot", "get", binding["autopilot"])["triggers"]
                    if len(fresh_triggers) != 1:
                        raise ValueError("General patrol trigger recreation failed")
                    tid = fresh_triggers[0]["id"]
            fresh_detail = cli("autopilot", "get", binding["autopilot"])
            fresh_rule = fresh_detail["autopilot"]
            fresh_triggers = fresh_detail["triggers"]
            if (fresh_rule.get("description") != binding["prompt"] or fresh_rule.get("assignee_id") != binding["agent"]
                    or len(fresh_triggers) != 1 or fresh_triggers[0].get("id") != tid
                    or fresh_triggers[0].get("cron_expression") != desired_cron
                    or fresh_triggers[0].get("timezone") != "Asia/Shanghai"
                    or fresh_triggers[0].get("enabled") is not True):
                raise ValueError("General patrol autopilot read-back failed")
            return tid
        write_jobs["autopilot"] = _sync_autopilot
    if write_jobs:
        write_results = parallel_calls(write_jobs)
        if "autopilot" in write_results:
            new_trigger_id = write_results["autopilot"]

    updated = dict(binding, release=release, agent_name=desired_name, trigger=new_trigger_id, cron=desired_cron,
                   command_name=target_cmd)
    save(Path(home) / "general-patrol-binding.json", updated)
    print("Verified general patrol", desired_name, release)
    return updated


def extra_agents(home, config, keep_ids, agents):
    """Find non-archived agents owned by this admin and scoped to this project that are not in keep_ids."""
    project_marker = f"Project `{config['project']}`"
    watchdog_marker = f"MTW_WATCHDOG {scope_digest(config)}"
    patrol_marker = f"MTW_GENERAL_PATROL {scope_digest(config)}"
    retired_ids = set()
    for path in [Path(home) / "native.json", *Path(home).glob("local-node-*.json")]:
        if path.is_file() and not path.is_symlink() and path.resolve() == path:
            doc = load(path)
            for row in doc.get("retired_agents", []):
                if row.get("agent_id"):
                    retired_ids.add(row["agent_id"])
    extras = []
    for agent in agents:
        aid = agent.get("id")
        if not aid or aid in keep_ids or agent.get("archived_at") or agent.get("status") == "archived":
            continue
        if agent.get("owner_id") != config["owner"] or agent.get("workspace_id") != config["workspace"]:
            continue
        text = agent.get("instructions") or ""
        if aid in retired_ids or project_marker in text or watchdog_marker in text or patrol_marker in text:
            extras.append(agent)
    return sorted(extras, key=lambda a: (a.get("name") or "", a["id"]))


def prune_extra_agents(home, config, keep_ids, cli, *, apply=False, agents=None):
    """Archive extra online managed agents belonging to this installation under --force."""
    inventory = cli("agent", "list") if agents is None else agents
    hydrate_instructions(
        inventory,
        cli,
        predicate=lambda a: (
            a.get("id") not in keep_ids
            and a.get("owner_id") == config["owner"]
            and a.get("workspace_id") == config["workspace"]
            and not a.get("archived_at")
            and a.get("status") != "archived"
        ),
    )
    extras = extra_agents(home, config, set(keep_ids), inventory)
    archived = []
    for agent in extras:
        print("Archive extra agent", agent["name"], agent["id"])
        if not apply:
            archived.append(agent["id"])
            continue
        cli("agent", "update", agent["id"], "--permission-mode", "private")
        cli("agent", "archive", agent["id"])
        saved = cli("agent", "get", agent["id"])
        if not saved.get("archived_at"):
            raise ValueError("Extra agent archive read-back failed: " + agent["name"])
        archived.append(agent["id"])
    if apply and archived:
        removed = set(archived)
        for path in [Path(home) / "native.json", *Path(home).glob("local-node-*.json")]:
            if path.is_file() and not path.is_symlink() and path.resolve() == path:
                doc = load(path)
                before = doc.get("retired_agents", [])
                after = [r for r in before if r.get("agent_id") not in removed]
                if len(after) != len(before):
                    doc["retired_agents"] = after
                    save(path, doc)
    return archived


def print_general_feishu_status(home, state, general_node, *, renamed_from=None):
    """Report General's dedicated Feishu notification config status without disclosing secrets."""
    if not general_node:
        return
    from generalbot import general_feishu_config
    cfg = general_feishu_config(Path(home))
    name = general_node["agent_name"]
    if not state.get("general_notify"):
        print("General 专用飞书推送 未开启（--general-notify 可开启）")
        return
    if not cfg:
        feishu_script = Path(__file__).resolve().with_name("feishu_notify.py")
        print(
            "General 专用飞书推送 已开启，但尚未配置 general-feishu-notify.json；可运行 "
            f'python "{feishu_script}" --state-dir "{Path(home)}" --general --enable '
            '--app-id <cli_...> --app-secret-stdin --chat-id <oc_...> --apply'
        )
        return
    app = cfg.get("app") or {}
    chat_id = app.get("chat_id") or ""
    print(f"General 专用飞书推送 已配置（模式 app，群 {chat_id}，预期飞书应用名 {name[:32]}）")
    if renamed_from and renamed_from != name:
        print(f"提示：节点已从 {renamed_from} 改名为 {name}，请同步将飞书开放平台应用名更新为 {name[:32]} 以通过严格身份校验。")
