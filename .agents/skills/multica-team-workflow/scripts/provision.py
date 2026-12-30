"""Register this machine, or initialize one project's shared queue."""

import argparse
import json
from pathlib import Path
import sys
from sys import platform
from tempfile import TemporaryDirectory
import threading

import multica_api
from bot_avatars import apply_avatar, planned_avatar
from avatar_palettes import WORKER_ROLES, worker_palette
from setup_workflow import INACTIVE, matches_scope
from multica_api import check_command_length, check_scope, cli, cli_command, hydrate_instructions, issues, labels, load, parallel_calls, parallel_reads, profile
from native_contract import WORKFLOW_LABELS, valid_concurrency, worker_concurrency_matches
from resources import SCOPE, admin_owned
from task_environment import configure_environment, environment_matches, selected_defaults
from codex_binding import check_account

LABELS = WORKFLOW_LABELS
WORKSPACE_ACCESS = object()

# Same managed execution defaults as best-practices:scripts/multica-sync/agent_args.py.
CODEX_ARGS = ["-c", 'sandbox_mode="danger-full-access"', "-c", 'approval_policy="never"']

# Unattended intake cannot confirm elevated Windows sandbox setup (WinError 1223).
# Select the backend only. Leave filesystem, network and approval policies to Codex.
ISSUEBOT_WINDOWS_ARGS = ["-c", "features.prefer_mxc=true", "-c", 'windows.sandbox="unelevated"']


def arguments(value):
    if value is not None and (not isinstance(value, list) or any(not isinstance(x, str) for x in value)):
        raise ValueError("Agent custom_args must be an array of strings or null")
    return list(value or [])


def _general_record_dir(node):
    if node.get("role") != "Generalbot" or not node.get("instructions"):
        return None
    skill = Path(node["instructions"]).absolute()
    if skill.name != "SKILL.md" or skill.parent.parent.name != "skills" or skill.resolve() != skill:
        raise ValueError("Generalbot instruction path mismatch")
    from general_followup import history_file
    return history_file(skill.parents[2]).parent


def general_directory(node):
    return _general_record_dir(node) if node.get("engine") == "codex" else None


def record_args(folder):
    # Multica launches codex app-server, which accepts config overrides but not --add-dir.
    return ["-c", "sandbox_workspace_write.writable_roots=" + json.dumps([folder.as_posix()], ensure_ascii=False)]


def runtime_arguments(node, current, runtime_id):
    existing = arguments((current or {}).get("custom_args"))
    # Chat input can come from a group. Do not grant the coding workers'
    # full-access Codex defaults to the intake agent.
    if node.get("role") in ("Issuebot", "Generalbot"):
        folder = general_directory(node)
        if folder:
            flags = list(ISSUEBOT_WINDOWS_ARGS) if platform == "win32" else []
            if existing in ([], flags, [*flags, "--add-dir", str(folder)], [*flags, *record_args(folder)]):
                return [*flags, *record_args(folder)]
        prior_folder = _general_record_dir(node) if node.get("role") == "Generalbot" and node.get("engine") != "codex" else None
        managed_codex_variants = {tuple(ISSUEBOT_WINDOWS_ARGS)}
        if prior_folder:
            for base_flags in ([], list(ISSUEBOT_WINDOWS_ARGS)):
                managed_codex_variants.add(tuple([*base_flags, "--add-dir", str(prior_folder)]))
                managed_codex_variants.add(tuple([*base_flags, *record_args(prior_folder)]))
        if existing and tuple(existing) not in managed_codex_variants:
            if current.get("runtime_id") != runtime_id:
                raise ValueError(f"Check {node['role']} custom_args before switching Runtime")
            return existing
        if node["engine"] == "codex" and platform == "win32":
            return list(ISSUEBOT_WINDOWS_ARGS)
        return []
    if node.get("engine_switch_source") and node["engine"] != "codex" and existing == CODEX_ARGS:
        return []  # Retry an incomplete runtime switch even after runtime_id changed.
    switching = bool(current and node.get("engine_switch_source") and current.get("runtime_id") != runtime_id)
    if switching:
        if existing and existing != CODEX_ARGS:
            raise ValueError("Cannot switch provider with unmanaged custom_args")
        return list(CODEX_ARGS) if node["engine"] == "codex" else []
    return existing or (list(CODEX_ARGS) if node["engine"] == "codex" else [])


def refresh_agent(snapshot):
    fresh = cli("agent", "get", snapshot["id"])
    if fresh.get("archived_at") or fresh.get("status") == "archived":
        raise ValueError("Agent archived: " + snapshot["name"])
    if ((snapshot.get("owner_id") and not admin_owned(fresh, snapshot["owner_id"]))
            or any(fresh.get(k) != snapshot.get(k) for k in ("id", "name", "runtime_id", "owner_id"))
            or ("workspace_id" in snapshot and fresh.get("workspace_id") != snapshot["workspace_id"])):
        raise ValueError("Agent identity changed before updating custom_args")
    if "custom_args" not in fresh:
        raise ValueError("Agent custom_args missing from authoritative read-back")
    if ("custom_args" in snapshot and arguments(fresh["custom_args"]) != arguments(snapshot["custom_args"])):
        raise ValueError("Agent custom_args changed after preview; preserve manual settings")
    def setting(record, key):
        value = record.get(key)
        if key in ("model", "thinking_level"):
            return value or ""
        if key == "invocation_targets":
            return permission_targets(record)
        if key == "permission_mode":
            return value or record.get("visibility")
        return value
    for key in ("model", "thinking_level", "instructions", "max_concurrent_tasks", "permission_mode", "invocation_targets"):
        if setting(fresh, key) != setting(snapshot, key):
            raise ValueError("Agent settings changed after preview: " + key)
    return fresh


def verify_arguments(id_, name, runtime_id, expected, owner=None, allowed=None, *, instructions=None, concurrency=None,
                     exact_node=None):
    saved = cli("agent", "get", id_)
    if (saved.get("id") != id_ or saved.get("name") != name or saved.get("runtime_id") != runtime_id
            or (owner and saved.get("owner_id") != owner)
            or (expected is not None and ("custom_args" not in saved or arguments(saved["custom_args"]) != expected))):
        raise ValueError("Agent custom_args read-back verification failed: " + name)
    if permissions_need_update(saved, allowed, exact=exact_node is not None):
        raise ValueError("Agent invocation permission read-back verification failed: " + name)
    if concurrency is not None and (type(saved.get("max_concurrent_tasks")) is not int
                                    or saved["max_concurrent_tasks"] != concurrency):
        raise ValueError("Agent max_concurrent_tasks read-back verification failed: " + name)
    if instructions is not None and (saved.get("instructions") or "").strip() != instructions.strip():
        raise ValueError("Agent instructions read-back failed: " + name)
    if exact_node is not None:
        if (saved.get("instructions") != instructions or saved.get("archived_at") or saved.get("status") == "archived"
                or any((saved.get(k) or "") != (exact_node.get(k) or "") for k in ("model", "thinking_level"))):
            raise ValueError("Agent settings read-back failed: " + name)
    return saved


def unique(rows, key, value):
    matches = [row for row in rows if (row[key].casefold() == value.casefold() if key == "name" else row[key] == value)]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous {key}: {value}")
    return matches[0] if matches else None


def permission_args(allow_members, owner=None):
    allowed = sorted({m for m in (allow_members or []) if m and m != owner})
    if not allowed:
        return [], [] if allow_members is None else ["--permission-mode", "private"]
    flags = ["--permission-mode", "public_to", "--public-to-workspace=false"]
    for member_id in allowed:
        flags.extend(["--public-to-member", member_id])
    return allowed, flags


def permission_targets(agent):
    """Normalize grants for access checks, exact reconciliation and stale reads."""
    if "invocation_targets" in agent:
        rows = agent["invocation_targets"]
        if not isinstance(rows, list):
            raise ValueError("Invalid agent invocation_targets")
        targets = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid agent invocation target")
            kind, target = row.get("target_type"), row.get("target_id")
            if not isinstance(kind, str) or not isinstance(target, str) or not target:
                raise ValueError("Invalid agent invocation target")
            if kind == "workspace":
                if agent.get("workspace_id") and target != agent["workspace_id"]:
                    raise ValueError("Agent invocation target belongs to another workspace")
                target = None
            targets.add((kind, target))
        return targets
    targets = set()
    if agent.get("public_to_workspace") or (
        "public_to_workspace" not in agent and agent.get("visibility") == "workspace"
    ):
        targets.add(("workspace", None))
    for field in ("public_to_member_ids", "allowed_member_ids", "permission_member_ids"):
        if isinstance(agent.get(field), list):
            targets.update(("member", member) for member in agent[field])
            break
    return targets


def can_invoke(agent, caller):
    if not caller:
        return False
    if agent.get("owner_id") == caller:
        return True
    mode = agent.get("permission_mode") or agent.get("visibility")
    if mode == "workspace":
        return True
    if mode != "public_to":
        return False
    targets = permission_targets(agent)
    return ("workspace", None) in targets or ("member", caller) in targets


def permissions_need_update(current, allowed, *, exact=False):
    if allowed is None:
        return False
    mode = current.get("permission_mode") or current.get("visibility")
    if allowed is WORKSPACE_ACCESS:
        return mode not in ("public_to", "workspace") or permission_targets(current) != {("workspace", None)}
    if not allowed:
        return mode != "private" or (exact and bool(permission_targets(current)))
    return mode != "public_to" or permission_targets(current) != {("member", m) for m in allowed}


def node_permissions(config, node, allow_members, owner, *, force=False):
    role = node.get("role")
    if role == "Issuebot":
        members = config.get("issue_members")
        if config.get("issue_public_to_workspace") is True:
            if members is not None:
                raise ValueError("Issuebot 工作区权限与成员名单互斥")
            return WORKSPACE_ACCESS, ["--permission-mode", "public_to", "--public-to-workspace"]
    elif role == "Generalbot" and config.get("general_workspace"):
        return WORKSPACE_ACCESS, ["--permission-mode", "public_to", "--public-to-workspace"]
    elif role in ("Scanbot", "Featurebot", "Testbot", "Testcasebot", "Generalbot", "Explorebot"):
        members = []
    else:
        members = allow_members
    if members is None and not force:
        return None, []
    return permission_args(members or [], owner)


def setting_flags(current, node, desired_args, allowed, permission_flags, *, force=False):
    """Return CLI settings and whether any managed field differs."""
    limit = node.get("max_concurrent_tasks", 1)
    flags = ["--max-concurrent-tasks", str(limit)]
    current = current or {}
    changed = current.get("max_concurrent_tasks") != limit
    for field, flag in (("model", "--model"), ("thinking_level", "--thinking-level")):
        if field in node or force:
            value = node.get(field) or ""
            flags.extend([flag, value])
            if (current.get(field) or "") != value:
                changed = True
    if arguments(current.get("custom_args")) != desired_args:
        flags.extend(["--custom-args", json.dumps(desired_args)])
        changed = True
    if current and permissions_need_update(current, allowed, exact=force):
        changed = True
    return flags + permission_flags, changed


def ensure_released(project, agents):
    if not agents:
        return
    for issue in issues(project, "backlog,todo,in_progress,in_review,blocked"):
        if issue.get("assignee_id") in agents:
            raise ValueError(f"节点仍有未完成的派单或交接 {issue['id']}，请等待调度器释放")


def check_identity(name, expected_id, current):
    if expected_id and (not current or current.get("id") != expected_id):
        raise ValueError(f"节点 {name} 的 Agent ID 已变化或记录缺失，请核对原节点再继续")


def _registration_flags(command, flags):
    try:
        check_command_length(cli_command(*command, *flags))
    except ValueError:
        # Validate long instructions at preview without creating an upload file.
        flags = list(flags)
        index = flags.index("--instructions")
        flags[index:index + 2] = ["--instructions-file", ""]
        check_command_length(cli_command(*command, *flags))
    return flags


def _write_registration(command, flags, instructions):
    if "--instructions-file" not in flags:
        return cli(*command, *flags)
    with TemporaryDirectory(prefix="mtw-register-") as directory:
        path = Path(directory) / "instructions.txt"
        path.write_bytes(instructions.encode("utf8"))
        flags = list(flags)
        flags[flags.index("--instructions-file") + 1] = str(path)
        check_command_length(cli_command(*command, *flags))
        return cli(*command, *flags)


def register(
    config,
    bindings,
    apply,
    *,
    owner=None,
    renames=None,
    local_ids=None,
    allow_members=None,
    checkpoint=None,
    force=False,
    previous=None,
    out_agents=None,
):
    cached = {n["agent_id"]: n for n in (previous or {}).get("agents", []) if n.get("agent_id")}
    inventory = parallel_reads({
        "agents": lambda: cli("agent", "list"),
        "runtimes": lambda: cli("runtime", "list"),
    })
    existing, runtimes = inventory["agents"], inventory["runtimes"]
    target_names = {node["agent_name"] for node in config["agents"]} | set((renames or {}).values())
    hydrate_instructions(existing, cli, predicate=lambda a: a.get("name") in target_names)
    # Check the whole batch before the first write, including direct CLI
    # registrations and Dispatch. An unrelated edit needs no model quota.
    checked = set()
    for node in config["agents"]:
        role = node.get("role", "").lower().removesuffix("bot")
        if not valid_concurrency(role, node.get("max_concurrent_tasks", 1)):
            raise ValueError("Invalid max_concurrent_tasks for " + node["agent_name"])
        if node.get("role") in {"Dispatchbot", "Explorebot", "Issuebot", "Scanbot", "Featurebot", "Testbot", "Testcasebot", "Generalbot"} and (
                config.get("installation_mode") != "admin" or not owner or owner != config.get("owner")):
            raise ValueError(node["role"] + " requires the installation administrator")
        name = node["agent_name"]
        target = bindings[name]
        if node["engine"].lower() != "codex" or target in checked:
            continue
        current = unique(existing, "name", (renames or {}).get(name, name))
        if current and current.get("runtime_id") == target:
            continue
        runtime = unique(runtimes, "id", target)
        if runtime and (not owner or runtime["owner_id"] == owner):
            check_account(runtime)
            checked.add(target)

    defaults = selected_defaults(config) if "managed_task_environment" in config else {}

    def inspect_node(node):
        name = node["agent_name"]
        current = unique(existing, "name", name)
        original = (renames or {}).get(name)
        if original:
            source = unique(existing, "name", original)
            if current and source and current["id"] != source["id"]:
                raise ValueError(f"节点名 {name} 已被占用，请使用 --machine 指定其他机器名")
            current = source or current
        check_identity(name, node.get("agent_id"), current)
        if current:
            if owner and not node.get("agent_id"):
                raise ValueError(f"Bot name {name} is already in use; choose a different postfix, never adopt another set by name")
            if local_ids is not None and current["runtime_id"] not in local_ids:
                raise ValueError(f"{name} 已绑定其他设备，请使用 --machine 指定其他机器名")
            previous_text = current.get("instructions") or ""
            if owner and (
                current["owner_id"] != owner or not admin_owned(current, owner, workspace=config.get("workspace"))
                or f"节点 `{current['name']}`" not in previous_text
                or f"Project `{config['project']}`" not in previous_text
            ):
                raise ValueError(f"Refusing to take over unrelated agent {name}")
            current = refresh_agent(current)
            # Only read values for an independently verified, already bound identity.
            # Return a boolean, never cache secrets or reuse a snapshot for an env write.
            if (defaults and owner and node["engine"] == "codex" and current["name"] == name
                    and current["runtime_id"] == bindings[name]):
                return current, environment_matches(cli, current["id"], defaults, force=force)
        return current, False

    snapshots = parallel_reads({
        index: lambda n=node: inspect_node(n) for index, node in enumerate(config["agents"])
    })
    pending_release = set()
    planned = []
    avatars = []
    palette = worker_palette(config, existing, owner)
    for index, node in enumerate(config["agents"]):
        name = node["agent_name"]
        concurrency = node.get("max_concurrent_tasks", 1)
        runtime = unique(runtimes, "id", bindings[name])
        if not runtime or runtime["provider"].lower() != node["engine"].lower():
            raise ValueError(f"Wrong runtime for {name}")
        if owner and runtime["owner_id"] != owner:
            raise ValueError(f"Runtime ownership changed for {name}")
        instructions = node.get("preview_instructions") or Path(node["instructions"]).read_text(
            encoding="utf-8"
        )
        desired_permissions, perm_flags = node_permissions(config, node, allow_members, owner, force=force)
        general = node.get("role") == "Generalbot"
        verify_text = instructions if node.get("role") in (
            "Issuebot", "Scanbot", "Featurebot", "Testbot", "Testcasebot", "Generalbot", "Dispatchbot", "Explorebot", "Devbot", "Verifybot", "QAbot", "Reviewbot"
        ) else None
        if "workflow_version" in config and not matches_scope(
            config, {"name": name, "instructions": instructions}, node["role"][:-3].lower()
        ):
            raise ValueError(f"节点 {name} 的注册信息与清单不匹配")
        current, environment_ready = snapshots[index]
        if node.get("role") in WORKER_ROLES and palette:
            node["avatar_palette"] = palette
        portrait = planned_avatar(node, current)
        if portrait:
            avatars.append((node, runtime["id"], portrait))
        saved = cached.get(node.get("agent_id"), {})
        if force and current and (not owner or current.get("archived_at") or current.get("status") == "archived"):
            raise ValueError("Cannot force update an archived or unmanaged node: " + name)
        if force and saved.get("engine") == node["engine"] and "custom_args" in saved:
            desired_args = arguments(saved["custom_args"])
        else:
            desired_args = runtime_arguments(node, None if force else current, runtime["id"])
        node["custom_args"] = desired_args
        settings, changed = setting_flags(current, node, desired_args, desired_permissions, perm_flags, force=force)
        flags = ["--name", name, "--runtime-id", runtime["id"], "--instructions", instructions, *settings]
        needs_update = False
        if current:
            previous_text = current.get("instructions") or ""
            needs_update = (
                current["name"] != name
                or current["runtime_id"] != runtime["id"]
                or (previous_text != instructions if force else previous_text.strip() != instructions.strip())
                or changed
            )
            if needs_update:
                if not owner or (not force and current["status"] != "idle"):
                    raise ValueError(f"{name} is busy or unmanaged. Cannot update.")
                if not force:
                    pending_release.add(current["id"])
                flags = _registration_flags(("agent", "update", current["id"]), flags)
        else:
            flags = _registration_flags(("agent", "create"), flags)
        planned.append((node, name, concurrency, runtime, instructions, desired_permissions,
                        general, verify_text, current, environment_ready, desired_args,
                        settings, flags, needs_update))
    if apply and pending_release:
        ensure_released(config["project"], pending_release)
    ids = {}
    ckpt_lock = threading.Lock()
    existing_jobs = {}
    for (node, name, concurrency, runtime, instructions, desired_permissions,
         general, verify_text, current, environment_ready, desired_args,
         settings, flags, needs_update) in planned:
        if apply and general:
            folder = general_directory(node)
            if folder and desired_args[-2:] == record_args(folder):
                folder.mkdir(exist_ok=True)
        if "--custom-args" in settings:
            print("Custom args", name, "updated" if force else json.dumps(desired_args))
        if current:
            if needs_update:
                print(
                    "Rename " + current["name"] + " ->" if current["name"] != name else "Update",
                    name,
                )
            else:
                print("Unchanged", name)
            if current.get("id"):
                ids[name] = current["id"]
                keep_env = environment_ready and (not apply or current["runtime_id"] == runtime["id"])
                if (apply and needs_update) or not keep_env:
                    def _apply_existing(
                        _node=node, _name=name, _conc=concurrency, _rt=runtime,
                        _perm=desired_permissions, _vtext=verify_text, _cur=current,
                        _env_ok=keep_env, _dargs=desired_args, _settings=settings,
                        _flags=flags, _needs=needs_update, _instructions=instructions,
                    ):
                        if apply and _needs:
                            with multica_api.uncached_reads():
                                _cur = refresh_agent(_cur)
                            if not force and _cur["status"] != "idle":
                                raise ValueError(f"{_name} became busy before update")
                            _write_registration(("agent", "update", _cur["id"]), _flags, _instructions)
                            saved = verify_arguments(
                                _cur["id"], _name, _rt["id"],
                                _dargs if force or "--custom-args" in _settings else None,
                                owner, _perm,
                                instructions=_vtext, concurrency=_conc,
                                exact_node=_node if force else None,
                            )
                            if out_agents is not None:
                                with ckpt_lock:
                                    out_agents[_cur["id"]] = saved
                        if apply and checkpoint:
                            with ckpt_lock:
                                checkpoint(_node, _cur["id"])
                        if not _env_ok:
                            env_node = _node if apply else dict(_node, agent_name=_cur["name"])
                            env_runtime = _rt["id"] if apply else _cur["runtime_id"]
                            configure_environment(config, env_node, _cur["id"], env_runtime, owner, apply, cli, force=force)

                    existing_jobs[name] = _apply_existing
                elif apply and checkpoint:
                    with ckpt_lock:
                        checkpoint(node, ids[name])
            continue
        print("Register", name)
        if apply:
            created = _write_registration(("agent", "create"), flags, instructions)
            if isinstance(created, dict) and created.get("id"):
                ids[name] = created["id"]
            elif owner:
                # Some CLI versions acknowledge creation without returning its ID.
                confirmed = unique(cli("agent", "list"), "name", name)
                if confirmed:
                    hydrate_instructions([confirmed], cli)
                if (
                    not confirmed
                    or not confirmed.get("id")
                    or confirmed.get("owner_id") != owner
                    or confirmed.get("runtime_id") != runtime["id"]
                    or (confirmed.get("instructions") or "").strip() != instructions.strip()
                ):
                    raise ValueError(f"无法确认新节点 {name} 的身份，请核对后重试")
                ids[name] = confirmed["id"]
            if checkpoint and name in ids:
                with ckpt_lock:
                    checkpoint(node, ids[name])
            if name in ids:
                saved = verify_arguments(ids[name], name, runtime["id"],
                                         desired_args if force or "--custom-args" in settings else None, owner, desired_permissions,
                                         instructions=verify_text, concurrency=concurrency, exact_node=node if force else None)
                if out_agents is not None and isinstance(saved, dict) and saved.get("id"):
                    with ckpt_lock:
                        out_agents[ids[name]] = saved
                configure_environment(config, node, ids[name], runtime["id"], owner, True, cli, force=force)
    if existing_jobs:
        parallel_calls(existing_jobs)
    for node, runtime_id, portrait in avatars:
        print("Default avatar", node["agent_name"], portrait.name)
        if apply:
            agent_id = ids.get(node["agent_name"])
            if not agent_id:
                raise ValueError("Cannot confirm BOT identity for avatar: " + node["agent_name"])
            with multica_api.uncached_reads():
                saved = apply_avatar(cli, node, agent_id, runtime_id, owner, portrait)
            if out_agents is not None:
                out_agents[agent_id] = saved
    if not apply and pending_release:
        ensure_released(config["project"], pending_release)
    return ids


def retire(names, config, owner, apply, *, local_ids=None, force=False):
    if not names:
        return
    agents = cli("agent", "list")
    hydrate_instructions(agents, cli, predicate=lambda a: a.get("name") in names)
    known = {n["agent_name"]: n.get("agent_id") for n in config.get("retired_agents", [])}
    if not force:
        ensure_released(config["project"], {a["id"] for a in agents if a["name"] in names})
    for name in sorted(names):
        agent = unique(agents, "name", name)
        check_identity(name, known.get(name), agent)
        if not agent:
            continue
        previous = agent.get("instructions") or ""
        if (
            agent["owner_id"] != owner or not admin_owned(agent, owner, workspace=config.get("workspace"))
            or (local_ids is not None and agent["runtime_id"] not in local_ids)
            or f"节点 `{name}`" not in previous
            or f"Project `{config['project']}`" not in previous
            or (not force and agent["status"] != "idle")
            or (force and (not known.get(name) or agent.get("archived_at") or agent["status"] == "archived"))
        ):
            raise ValueError(f"不能停用其他人、忙碌或非托管节点 {name}")
        inactive = previous.startswith(INACTIVE)
        if not inactive or permissions_need_update(agent, [], exact=force):
            print("Pause", name)
            if apply:
                with multica_api.uncached_reads():
                    refresh_agent(agent)
                target = previous if inactive else INACTIVE + "\n" + previous
                cli(
                    "agent",
                    "update",
                    agent["id"],
                    "--instructions",
                    target,
                    "--permission-mode",
                    "private",
                )
                if force:
                    saved = cli("agent", "get", agent["id"])
                    if (any(saved.get(k) != agent[k] for k in ("id", "name", "owner_id", "runtime_id"))
                            or saved.get("instructions") != target or permissions_need_update(saved, [], exact=True)):
                        raise ValueError("Agent retirement read-back failed: " + name)


WORKFLOW_STATUS_KEYS = (
    "backlog",
    "todo",
    "in_progress",
    "in_review",
    "blocked",
    "done",
    "cancelled",
)


def workflow_steps_exact(steps):
    if not isinstance(steps, list) or len(steps) != len(WORKFLOW_STATUS_KEYS):
        return False
    return all(
        s.get("status_key") == key
        and (s.get("handler") or {}).get("type", "none") == "none"
        and not (s.get("instructions") or "")
        for s, key in zip(steps, WORKFLOW_STATUS_KEYS)
    )


def workflow(project, apply, *, resource_log=None, resource_begin=None, caller=None, force=False, home=None):
    name = "mtw:QA-Dev-Verify " + project
    current = cli("project", "workflow", "get", project)
    if not current["uses_default"] and current["workflow"]["name"] != name:
        # Reuse a compatible custom workflow without replacing or renaming it.
        if not current["workflow"].get("id"):
            raise ValueError("Cannot validate existing custom workflow")
        detail = cli("workflow", "get", current["workflow"]["id"])
        steps = detail["steps"]
        if not {"todo", "in_progress", "in_review", "done"}.issubset(
            {s["status_key"] for s in steps}
        ) or any((s.get("handler") or {}).get("type", "none") != "none" for s in steps):
            raise ValueError("Custom workflow conflicts with dispatcher; preserve it for manual review")
        print("Reuse workflow", current["workflow"]["name"])
        return
    all_workflows = cli("workflow", "list")
    item = unique(all_workflows, "name", name)
    if apply and (not item or current["uses_default"] or force):
        from workflow_admin import require_operator
        require_operator(cli, caller)
    if not item:
        print("Create workflow", name)
        if not apply:
            return
        with TemporaryDirectory() as directory:
            file = Path(directory) / "steps.json"
            file.write_text(
                json.dumps([{"status_key": k} for k in WORKFLOW_STATUS_KEYS]),
                encoding="utf-8",
            )
            if resource_begin:
                resource_begin("workflow", name, restore="default")
            item = cli("workflow", "create", "--name", name, "--steps-file", str(file))
            if resource_log:
                resource_log("workflow", item.get("id"), name, restore="default")
    detail = cli("workflow", "get", item["id"])
    if (detail.get("owner_id") != caller or not admin_owned(detail, caller) or detail.get("id") != item["id"]
            or set(detail.get("project_ids") or []) - {project}
            or (not current["uses_default"] and current["workflow"].get("id") != item["id"])):
        raise ValueError("托管工作流归属或绑定不符，禁止覆盖")
    steps = detail["steps"]
    if force and (not workflow_steps_exact(steps) or (detail.get("description") or "")):
        print("Update workflow", name)
        if apply:
            with TemporaryDirectory() as directory:
                file = Path(directory) / "steps.json"
                file.write_text(
                    json.dumps([{"status_key": k} for k in WORKFLOW_STATUS_KEYS]),
                    encoding="utf-8",
                )
                cli("workflow", "update", item["id"], "--name", name, "--description", "", "--steps-file", str(file))
            detail = cli("workflow", "get", item["id"])
            steps = detail["steps"]
            if not workflow_steps_exact(steps) or (detail.get("description") or ""):
                raise ValueError("Workflow force update read-back failed")
    elif not {"todo", "in_progress", "in_review", "done"}.issubset(
        {s["status_key"] for s in steps}
    ) or any((s.get("handler") or {}).get("type", "none") != "none" for s in steps):
        raise ValueError("Workflow steps conflict with dispatcher")
    if current["uses_default"]:
        print("Bind workflow", name)
        cmd = ("project", "workflow", "set", project, item["id"])
        if apply:
            cli(*cmd)
        else:
            cli(*cmd, "--dry-run")
    if force and home:
        path = Path(home) / "resources.json"
        if not path.is_file() or path.resolve() != path:
            return
        ledger = load(path)
        if ledger.get("project") != project or ledger.get("owner") != caller or ledger.get("pending"):
            return
        known = {e["id"]: e["name"] for e in ledger.get("created", []) if e["kind"] == "workflow"}
        extra_ids = []
        for other in all_workflows:
            oid = other.get("id")
            if (not oid or oid == item["id"] or oid not in known or other.get("name") != known[oid]
                    or other.get("owner_id") != caller or other.get("is_default")
                    or not admin_owned(other, caller, workspace=ledger["workspace"])):
                continue
            if other.get("project_ids") == []:
                print("Delete extra workflow", other["name"], oid)
                if apply:
                    with multica_api.uncached_reads():
                        live = cli("workflow", "get", oid)
                    if (not admin_owned(live, caller, workspace=ledger["workspace"])
                            or live.get("owner_id") != caller or live.get("is_default")
                            or live.get("id") != oid or live.get("name") != known[oid] or live.get("project_ids") != []):
                        raise ValueError("工作流归属或使用范围已变化，保留线上设置")
                    cli("workflow", "delete", oid)
                    extra_ids.append(oid)
        if apply and extra_ids and home:
            from force_reconcile import prune_ledger
            prune_ledger(home, "workflow", extra_ids)


def team(config, apply, *, caller=None, agents=None, resource_log=None, resource_begin=None, planned_labels=(), admin_state=None, force=False, home=None):
    if apply:
        from workflow_admin import check_project
        check_project(cli, config, admin_state or {}, caller)
    project = config["project"]
    if not unique(cli("workspace", "member", "list"), "user_id", config["tech_lead"]):
        raise ValueError("Use the human lead's user_id")
    agents = cli("agent", "list") if agents is None else agents
    selected_ids = {id_ for role in ("qa", "dev", "review", "verify") for id_ in config.get(role, ())}
    hydrate_instructions(agents, cli, predicate=lambda a: a.get("id") in selected_ids)
    selected = []
    for role in ("qa", "dev", "review", "verify"):
        if not config[role]:
            raise ValueError(f"Missing {role}")
        for id_ in config[role]:
            agent = unique(agents, "id", id_)
            if (
                not agent
                or (agent.get("instructions") or "").startswith(INACTIVE)
                or not worker_concurrency_matches(role, agent)
                or not agent["name"].removeprefix("mtw:").lower().startswith(role + "-")
                or not matches_scope(config, agent, role)
                or id_ in selected
            ):
                raise ValueError(f"Invalid or duplicate {role} agent {id_}")
            if caller and not can_invoke(agent, caller):
                raise ValueError(
                    f"节点 {agent['name']} 归属其他账号且未向当前调度账号开放调用权限，"
                    f"请由节点归属者使用 --allow-dispatcher {caller} 更新权限。"
                )
            selected.append(id_)
    workflow(project, apply, resource_log=resource_log, resource_begin=resource_begin, caller=caller, force=force, home=home)
    live_labels = labels()
    for name in sorted(LABELS - live_labels.keys() - set(planned_labels)):
        print("Create label", name)
        if apply:
            if resource_begin:
                resource_begin("label", name)
            created = cli("label", "create", "--name", name, "--color", "#4768B2")
            if resource_log:
                resource_log("label", (created or {}).get("id"), name)
    if force and home:
        ledger_path = Path(home) / "resources.json"
        if ledger_path.is_file() and not ledger_path.is_symlink() and ledger_path.resolve() == ledger_path:
            record = load(ledger_path)
            if (record.get("pending") or record.get("owner") != caller
                    or any(record.get(k) != config.get(k) for k in SCOPE if k != "owner")):
                raise ValueError("标签创建记录不属于当前管理员套件，取消清理")
            created_labels = [
                e for e in record.get("created", [])
                if e.get("kind") == "label" and e.get("name") not in LABELS
            ]
            raw_label_rows = {
                row["id"]: row
                for row in (cli("label", "list") or ())
                if isinstance(row, dict) and row.get("id") and row.get("resource_type", "issue") == "issue"
            } if created_labels else {}
            deleted = []
            for entry in created_labels:
                row = raw_label_rows.get(entry["id"])
                if not _unused_managed_label(row, entry, caller, config["workspace"]):
                    continue
                print("Delete extra label", entry["name"], entry["id"])
                if apply:
                    with multica_api.uncached_reads():
                        fresh = [v for v in cli("label", "list") if v.get("id") == entry["id"]]
                    if len(fresh) != 1 or not _unused_managed_label(fresh[0], entry, caller, config["workspace"]):
                        raise ValueError("标签归属或使用情况已变化，保留原标签")
                    cli("label", "delete", entry["id"])
                    deleted.append(entry["id"])
            if apply and deleted:
                from force_reconcile import prune_ledger
                prune_ledger(home, "label", deleted)


def _unused_managed_label(row, entry, owner, workspace):
    return (admin_owned(row, owner, workspace=workspace, recorded=True)
            and row.get("resource_type", "issue") == "issue" and row.get("name") == entry["name"]
            and type(row.get("usage_count")) is int and row["usage_count"] == 0)


@multica_api.restore_api_context
def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config")
    parser.add_argument("--bindings", help="Local agent name to runtime UUID JSON")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--profile", help="覆盖配置文件中的 Multica CLI 配置名，留空使用 CLI 默认配置")
    args = parser.parse_args(argv)
    data = load(args.config)
    # check_scope selects the CLI profile from this in-memory configuration.
    data["profile"] = (args.profile if args.profile is not None else data.get("profile")) or None
    check_scope(data)
    actor = cli("user", "profile", "get")["id"]
    if data.get("owner", actor) != actor:
        parser.error("当前登录账号与配置归属不符")
    if args.bindings:
        if any(n.get("role") not in {"Devbot", "Reviewbot", "Verifybot", "QAbot"} for n in data["agents"]):
            parser.error("管理节点只能通过管理员向导更新")
        register(data, load(args.bindings), args.apply, owner=actor)
    else:
        if args.apply:
            state_dir = Path(args.config).resolve().parent
            if data.get("control_issue") or (state_dir / "native.json").is_file():
                from password_gate import require_update_authorization
                try:
                    require_update_authorization(state_dir, interactive=sys.stdin.isatty(), purpose="provision-team",
                                                 profile=profile.get() or "", expected_actor=actor)
                except (ValueError, RuntimeError, OSError) as error:
                    parser.exit(1, f"{error}\n")
        recorded = dict(agents=[dict(role="Dispatchbot", agent_id=data.get("dispatch"))],
                        autopilot_id=data.get("dispatch_autopilot"), control_issue=data.get("control_issue"))
        team(data, args.apply, caller=actor, admin_state=recorded)


if __name__ == "__main__":
    main()
