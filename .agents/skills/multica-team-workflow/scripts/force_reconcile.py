"""Full --force reconciliation for Watchdog, extra managed agents, and Feishu status."""

import json
from pathlib import Path

from multica_api import agent_task_pages, hydrate_instructions, load, paginate_issues, uncached_reads
from native_contract import RUN_TERMINAL
from native_autopilots import TERMINAL, execution_history
from resources import admin_owned, save
from watchdog_identity import pinned_rules
from zero_token_runner import load_runner_binding, sync_runner_binding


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
    return load_runner_binding(
        home, state, filename="watchdog-binding.json", title="Watchdog",
        state_keys=("workspace", "project", "owner", "control_issue", "repository", "branch", "tech_lead"),
    )


def sync_watchdog(home, state, scripts_dir, cli, *, apply=False, force=False, python_cmd=None):
    """Keep an installed Watchdog pinned to the latest release and exact settings."""
    binding = watchdog_binding(home, state)
    if not binding:
        return None
    return sync_runner_binding(
        home, state, scripts_dir, cli, binding=binding,
        binding_filename="watchdog-binding.json", runtime_script="watchdog_runtime.py",
        bot_role="watchdog", title="Watchdog", label="watchdog",
        desired_cron=binding["cron"], extra_binding_updates={"rules": pinned_rules(state)},
        apply=apply, force=force, python_cmd=python_cmd, include_preview_command=True,
    )


def general_patrol_binding(home, state):
    return load_runner_binding(
        home, state, filename="general-patrol-binding.json", title="General patrol",
        state_keys=("workspace", "project", "owner", "control_issue", "repository", "branch"),
    )


def project_rsi_binding(home, state):
    return load_runner_binding(
        home, state, filename="project-rsi-binding.json", title="Project RSI",
        state_keys=("workspace", "project", "owner", "control_issue", "repository", "branch", "set_id"),
    )


def runner_keep_agent_ids(home, state):
    """Collect agent IDs belonging to bound zero-token and project RSI runners."""
    keep = set()
    for binding in (watchdog_binding(home, state), general_patrol_binding(home, state)):
        if binding and binding.get("agent"):
            keep.add(binding["agent"])
    prsi = project_rsi_binding(home, state)
    if prsi:
        if prsi.get("agent"):
            keep.add(prsi["agent"])
        engineer = prsi.get("engineer")
        if isinstance(engineer, dict) and engineer.get("agent"):
            keep.add(engineer["agent"])
    return keep


def sync_general_patrol(home, state, scripts_dir, cli, *, apply=False, force=False, allow_migration=True):
    """Keep an installed zero-token General Patrol runner pinned to the latest release and exact settings."""
    from native_autopilots import GENERAL_PATROL_LEGACY_CRONS, GENERAL_RULES
    binding = general_patrol_binding(home, state)
    if not binding:
        return None
    desired_cron = GENERAL_RULES["general_patrol"][1]
    return sync_runner_binding(
        home, state, scripts_dir, cli, binding=binding,
        binding_filename="general-patrol-binding.json", runtime_script="general_patrol_runtime.py",
        bot_role="patrol", title="General patrol", label="general patrol",
        desired_cron=desired_cron, legacy_crons=GENERAL_PATROL_LEGACY_CRONS if allow_migration else (),
        extra_binding_updates={"cron": desired_cron}, apply=apply, force=force,
    )


def extra_agents(home, config, keep_ids, agents):
    """Find non-archived agents owned by this admin and scoped to this project that are not in keep_ids."""
    project_marker = f"Project `{config['project']}`"
    retired_ids = set()
    for path in [Path(home) / "native.json", *Path(home).glob("local-node-*.json")]:
        if path.is_file() and not path.is_symlink() and path.resolve() == path:
            doc = load(path)
            if any(doc.get(k) != config.get(k) for k in ("owner", "workspace", "project", "repository", "branch")):
                continue
            for row in doc.get("retired_agents", []):
                if row.get("agent_id"):
                    retired_ids.add(row["agent_id"])
    extras = []
    for agent in agents:
        aid = agent.get("id")
        if not aid or aid in keep_ids or agent.get("archived_at") or agent.get("status") == "archived":
            continue
        if (agent.get("owner_id") != config["owner"] or agent.get("workspace_id") != config["workspace"]
                or not admin_owned(agent, config["owner"])):
            continue
        text = agent.get("instructions") or ""
        if aid in retired_ids and project_marker in text:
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
        if not apply:
            print("Inspect extra agent before archive", agent["name"], agent["id"], agent.get("status", "unknown"))
            continue
        with uncached_reads():
            fresh = cli("agent", "get", agent["id"])
        if (fresh.get("id") != agent["id"] or fresh.get("name") != agent["name"]
                or not extra_agents(home, config, set(keep_ids), [fresh])):
            raise ValueError("节点归属或退役记录已变化，取消归档")
        # Retirement is optional. Keep the original node and retirement record
        # rather than revoking access from an in-flight or still-claimed Run.
        reason = None
        with uncached_reads():
            if fresh.get("status") != "idle":
                reason = "status=" + str(fresh.get("status", "unknown"))
            elif any(row.get("agent_id") != agent["id"] or row.get("status") not in RUN_TERMINAL
                     for page in agent_task_pages(cli, agent["id"]) for row in page):
                reason = "queued/running Run"
            else:
                listing = cli("autopilot", "list")
                rules = listing.get("autopilots") if isinstance(listing, dict) else None
                if not isinstance(rules, list) or listing.get("total", len(rules)) != len(rules):
                    raise ValueError("Incomplete Autopilot inventory before agent retirement")
                for rule in rules:
                    if rule.get("assignee_id") != agent["id"]:
                        continue
                    if (rule.get("status") != "paused"
                            or any(run.get("status") not in TERMINAL for run in execution_history(cli, rule["id"]))):
                        reason = "Autopilot=" + rule["id"]
                        break
            if reason is None:
                for item in paginate_issues(cli, project=config["project"], include_closed=True):
                    meta = item.get("metadata") or {}
                    raw = meta.get("mtw_native_claim")
                    try:
                        claim = json.loads(raw) if isinstance(raw, str) else raw
                    except (ValueError, TypeError):
                        reason = "unreadable claim"
                        break
                    if raw is not None and (not isinstance(claim, dict) or not isinstance(claim.get("agent"), str)):
                        reason = "unreadable claim"
                        break
                    if ((isinstance(claim, dict) and claim.get("agent") == agent["id"])
                            or (item.get("assignee_id") == agent["id"] and item.get("status") not in ("done", "cancelled", "canceled"))):
                        reason = "Issue/claim=" + item["id"]
                        break
        if reason:
            print("Keep retired agent", agent["name"], agent["id"], reason, "（未归档，保留原权限与执行状态）")
            continue
        print("Archive extra agent", agent["name"], agent["id"])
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
                if any(doc.get(k) != config.get(k) for k in ("owner", "workspace", "project", "repository", "branch")):
                    continue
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
