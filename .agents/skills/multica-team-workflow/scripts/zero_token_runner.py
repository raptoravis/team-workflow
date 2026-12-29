"""Shared zero-token runner primitives for Watchdog and General Patrol."""

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

PYTHON_COMMAND_NAMES = ("python", "python3", "python.exe", "python3.exe")
FIXED_RUNTIME_FLAGS = ("-I", "-B", "-X", "utf8")


def runner_fixed_args(scripts_dir, runtime_script):
    """Build the isolated Python fixed_args vector for a zero-token runner script."""
    return [*FIXED_RUNTIME_FLAGS, str(Path(scripts_dir) / runtime_script)]


def bound_runner_args(home, binding, scripts_dir, runtime_script):
    """RSI can switch a local release without giving an agent profile editing rights."""
    controller = binding.get("rsi_controller")
    if controller is None:
        return runner_fixed_args(scripts_dir, runtime_script)
    if (binding.get("repository") != "github.com/raptoravis/team-workflow" or binding.get("branch") != "rsi"
            or not isinstance(controller, str) or not re.fullmatch("[0-9a-f]{24}", controller)
            or runtime_script not in ("watchdog_runtime.py", "general_patrol_runtime.py")):
        raise ValueError("Invalid RSI inspection controller")
    entry = Path(home).parent / "controllers" / controller / "tools" / "rsi_inspection.py"
    if entry.resolve() != entry or not entry.is_file():
        raise ValueError("Missing or redirected RSI inspection controller")
    return [*FIXED_RUNTIME_FLAGS, str(entry), runtime_script]


def is_valid_python_command(command_name, pinned_cmd=None):
    """Validate a Runtime Profile's Python command against an exact pin or legacy names."""
    cmd_str = str(command_name or "")
    if pinned_cmd:
        return cmd_str == pinned_cmd
    cmd_path = Path(cmd_str)
    return (
        cmd_str.lower() in PYTHON_COMMAND_NAMES
        or (cmd_path.is_absolute() and cmd_path.name.lower() in PYTHON_COMMAND_NAMES)
    )


def has_stream_json(argv):
    if "--output-format=stream-json" in argv:
        return True
    return any(arg == "--output-format" and argv[idx + 1] == "stream-json" for idx, arg in enumerate(argv[:-1]))


def run_stream_json_runtime(version, run_once, *, argv=None):
    """Drive the fixed isolated Multica stream-json handshake and execute one pass."""
    args = sys.argv[1:] if argv is None else list(argv)
    if args == ["--version"]:
        print(version)
        return 0
    if not sys.flags.isolated or not has_stream_json(args):
        return 2
    # A single user frame starts the turn. No commands, tools or paths from it
    # are evaluated. Authorization comes only from the task and online Run.
    max_line = 4 * 1024 * 1024
    frame = None
    for _ in range(32):
        line = sys.stdin.buffer.readline(max_line)
        if not line or (len(line) >= max_line and not line.endswith(b"\n")):
            return 2
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            return 2
        if not isinstance(parsed, dict):
            return 2
        ftype = parsed.get("type")
        if ftype in ("keep_alive", "system"):
            continue
        if ftype == "control_request":
            req_id = parsed.get("request_id")
            if not isinstance(req_id, str) or not req_id:
                return 2
            reply = dict(subtype="success", request_id=req_id, response={})
            print(json.dumps(dict(type="control_response", response=reply)), flush=True)
            continue
        if ftype == "user":
            frame = parsed
            break
        return 2
    if not frame or frame.get("type") != "user":
        return 2
    code, message = run_once()
    print(json.dumps(dict(type="result", subtype="error_during_execution" if code else "success",
                          result=message, is_error=bool(code))), flush=True)
    return code


def _task_rows(tasks):
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks") or tasks.get("items") or []
    return [row for row in (tasks or []) if isinstance(row, dict)]


def _agent_settings_match(agent, binding, *, name=None, check_runtime=True):
    return (
        (name is None or agent.get("name") == name)
        and (not check_runtime or agent.get("runtime_id") == binding["runtime"])
        and agent.get("permission_mode") == "private"
        and agent.get("max_concurrent_tasks") == 1
        and agent.get("instructions") == binding["instructions"]
        and (agent.get("custom_args") or []) == binding.get("custom_args", [])
    )


def _schedule_trigger_matches(trigger, *, trigger_id, crons, autopilot_id=None, default_kind=None):
    kind = trigger.get("kind") if default_kind is None else trigger.get("kind", default_kind)
    return (
        trigger.get("id") == trigger_id
        and (autopilot_id is None or trigger.get("autopilot_id") == autopilot_id)
        and kind == "schedule"
        and trigger.get("cron_expression") in crons
        and trigger.get("timezone") == "Asia/Shanghai"
        and trigger.get("enabled") is True
    )


def resolve_runner_task_id(binding, env, cli, *, label):
    """Pooled runtimes give the CLI the task session, not the shell's task ID."""
    if env.get("MULTICA_AGENT_ID") != binding["agent"] or env.get("MULTICA_WORKSPACE_ID") != binding["workspace"]:
        raise ValueError(f"Wrong {label} task identity")
    if env.get("MULTICA_TASK_ID"):
        return env["MULTICA_TASK_ID"]
    if not env.get("MULTICA_TASK_ENV_FILE"):
        raise ValueError(f"Missing {label} session")
    # Only the CLI consumes the task environment. Never open or log the file.
    running = [
        r for r in _task_rows(cli("agent", "tasks", binding["agent"], "--limit", "100"))
        if r.get("status") == "running" and r.get("agent_id") == binding["agent"]
    ]
    if (len(running) != 1 or not running[0].get("work_dir")
            or Path(running[0]["work_dir"]).resolve() != Path.cwd().resolve() or not running[0].get("id")):
        raise ValueError(f"Ambiguous {label} work directory")
    return running[0]["id"]


def verify_runner_binding(binding, env, cli, *, label, title, allowed_sources=("schedule",), task_id_fn=None):
    """Verify the pinned owner, agent, runtime, project, autopilot, and active Run."""
    required = ("workspace", "project", "owner", "agent", "runtime", "autopilot", "trigger", "instructions", "prompt", "cron")
    if not isinstance(binding, dict) or any(not isinstance(binding.get(k), str) or not binding[k] for k in required):
        raise ValueError(f"Incomplete {label} binding")
    task = task_id_fn(binding, env, cli) if task_id_fn else resolve_runner_task_id(binding, env, cli, label=label)
    agent = cli("agent", "get", binding["agent"])
    if (agent.get("id") != binding["agent"] or agent.get("owner_id") != binding["owner"]
            or agent.get("workspace_id") != binding["workspace"] or agent.get("archived_at")
            or not _agent_settings_match(agent, binding)):
        raise ValueError(f"Wrong {label} agent binding")
    detail = cli("autopilot", "get", binding["autopilot"])
    rule = detail["autopilot"]
    if (rule.get("description") != binding["prompt"] or detail.get("collaborators")
            or rule.get("id") != binding["autopilot"] or rule.get("workspace_id") != binding["workspace"]
            or rule.get("project_id") != binding["project"] or rule.get("assignee_id") != binding["agent"]
            or rule.get("assignee_type") != "agent" or rule.get("created_by_type") != "member"
            or rule.get("created_by_id") != binding["owner"] or rule.get("execution_mode") != "run_only"
            or rule.get("status") != "active"):
        raise ValueError(f"Wrong {label} automation binding")
    all_triggers = detail.get("triggers", [])
    if (len(all_triggers) != 1
            or not _schedule_trigger_matches(all_triggers[0], trigger_id=binding["trigger"],
                                             crons=(binding["cron"],), autopilot_id=binding["autopilot"])):
        raise ValueError(f"Wrong {label} schedule")
    found = [row for row in _task_rows(cli("agent", "tasks", binding["agent"], "--limit", "100")) if row.get("id") == task]
    if len(found) != 1:
        raise ValueError(f"{title} task unavailable")
    current = found[0]
    if (current.get("agent_id") != binding["agent"] or current.get("workspace_id") != binding["workspace"]
            or current.get("runtime_id") != binding["runtime"] or current.get("kind") != "autopilot"
            or current.get("status") != "running"):
        raise ValueError(f"Wrong {label} task")
    matches = [row for row in cli("autopilot", "runs", binding["autopilot"], "--limit", "100")["runs"] if row.get("task_id") == task]
    if len(matches) != 1:
        raise ValueError(f"{title} Run unavailable")
    run = matches[0]
    source = run.get("source")
    if (not run.get("id") or run.get("id") != current.get("autopilot_run_id")
            or run.get("autopilot_id") != binding["autopilot"] or source not in allowed_sources
            or (source == "schedule" and run.get("trigger_id") != binding["trigger"])
            or run.get("status") != "running"):
        raise ValueError(f"Wrong {label} Run")
    return run, task


def load_installed_runner_binding(home, state, *, filename, caller_file, label, title, state_keys, extra_valid=None):
    """Load and pin a runner binding from an installed release tree and set task API context."""
    from multica_api import load, profile, workspace_id
    from native_contract import scope_digest
    from runtime_bundle import installed_home

    path = home / filename
    if installed_home(caller_file) != home or not path.is_file() or path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Unpinned {label} installation")
    binding = load(path)
    if (binding.get("scope") != scope_digest(state)
            or binding.get("release") != Path(caller_file).resolve().parents[1].name
            or any(binding.get(k) != state.get(k) for k in state_keys)
            or binding.get("agent") in {a.get("agent_id") for a in state.get("agents", [])}
            or (extra_valid is not None and not extra_valid(binding, state))):
        raise ValueError(f"{title} installation changed")
    workspace_id.set(binding["workspace"])
    profile.set(None)
    return binding


def load_runner_binding(home, state, *, filename, title, state_keys):
    """Safely load a local runner binding file, rejecting symlinks and cross-installation scopes."""
    from multica_api import load
    from native_contract import scope_digest

    path = Path(home) / filename
    if not path.is_file():
        return None
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Redirected {filename}")
    binding = load(path)
    if binding.get("scope") != scope_digest(state) or any(binding.get(k) != state.get(k) for k in state_keys):
        raise ValueError(f"{title} binding belongs to another installation")
    return binding


def confirm_runner_installation(
    home, *, api, check_scope_fn, binding_filename, runtime_script, title, label,
    validate_binding=None, require_active_rule=True, require_recent_run=True,
    receipt_path=None, receipt_error=None, validate_receipt=None, runs_limit=1,
    pick_first_schedule_run=False, max_receipt_age=600, require_future_next_run=False, validate_post_run=None,
):
    """Verify an installed zero-token runner using Multica history and local release/run evidence."""
    from multica_api import load, profile as cli_profile, workspace_id
    from native import native_state
    from native_contract import scope_digest
    from runtime_bundle import _release_files, _version

    home = Path(home).expanduser().resolve()
    state = native_state(home)
    workspace_id.set(state["workspace"])
    cli_profile.set(state.get("profile") or None)
    check_scope_fn(state)
    binding = load(home / binding_filename)
    release = binding["release"]
    tree = home / "releases" / release
    if (not release.isalnum() or len(release) != 24 or tree.resolve() != tree
            or _version(_release_files(tree)) != release or binding.get("scope") != scope_digest(state)
            or (validate_binding is not None and not validate_binding(binding, state))):
        raise ValueError(f"{title} release or scope mismatch")
    rid = binding["autopilot"]
    detail = api("autopilot", "get", rid)
    rule = detail["autopilot"]
    trigger, = detail["triggers"]
    agent = api("agent", "get", binding["agent"])
    runtime, = [r for r in api("runtime", "list") if r["id"] == binding["runtime"]]
    profile, = [p for p in api("runtime", "profile", "list") if p["id"] == binding["runtime_profile"]]
    if (runtime["status"] != "online" or runtime["owner_id"] != state["owner"]
            or runtime["profile_id"] != profile["id"] or runtime["daemon_id"] != binding["daemon"]
            or profile["daemon_id"] != binding["daemon"] or not profile["enabled"]
            or not is_valid_python_command(profile.get("command_name"), binding.get("command_name"))
            or profile["protocol_family"] != "claude"
            or profile["fixed_args"] != bound_runner_args(home, binding, tree / "scripts", runtime_script)):
        raise ValueError(f"{title} runtime changed or offline")
    if (agent["id"] != binding["agent"] or agent.get("archived_at") or agent["owner_id"] != state["owner"]
            or not _agent_settings_match(agent, binding)
            or rule["id"] != rid or (require_active_rule and rule["status"] != "active")
            or rule["project_id"] != state["project"] or rule["workspace_id"] != state["workspace"]
            or rule["created_by_id"] != state["owner"] or rule["assignee_id"] != agent["id"]
            or rule["execution_mode"] != "run_only" or rule["description"] != binding["prompt"]
            or not _schedule_trigger_matches(trigger, trigger_id=binding["trigger"], crons=(binding["cron"],))):
        raise ValueError(f"{title} binding changed")
    if not require_recent_run:
        return dict(binding=binding, status=rule["status"], next_run_at=trigger.get("next_run_at"))
    proof = load(receipt_path(home) if callable(receipt_path) else (home / receipt_path))
    if (proof.get("release") != release or proof.get("scope") != binding["scope"]
            or (validate_receipt is not None and not validate_receipt(proof, binding))):
        raise ValueError(receipt_error or f"{title} release or scope mismatch")

    def _ts(iso_str):
        return datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).timestamp()

    now = datetime.now(timezone.utc).timestamp()
    runs = api("autopilot", "runs", rid, "--limit", str(runs_limit))["runs"]
    if pick_first_schedule_run:
        row = next((r for r in runs if r.get("source") == "schedule"), None)
    else:
        row, = runs
    try:
        # A completed Run with a missing/invalid completed_at proves nothing.
        matched = bool(
            row and row["status"] == "completed" and row["source"] == "schedule"
            and row["trigger_id"] == trigger["id"] and row["autopilot_id"] == rid
            and row["task_id"] == proof["task"] and row["id"] == proof["run"]
            and 0 <= now - proof["observed_at"] <= max_receipt_age
            and _ts(row["created_at"]) - 2 <= proof["observed_at"] <= _ts(row["completed_at"]) + 2
            and (not require_future_next_run or _ts(trigger["next_run_at"]) > now)
        )
    except (KeyError, TypeError, ValueError):
        matched = False
    if not matched:
        raise ValueError(f"No matching recent completed scheduled {label} pass")
    if validate_post_run is not None:
        validate_post_run(proof, state)
    return dict(proof, next_run_at=trigger.get("next_run_at"))


def sync_runner_binding(
    home, state, scripts_dir, cli, *, binding, binding_filename, runtime_script, bot_role,
    title, label, desired_cron, legacy_crons=(), extra_binding_updates=None,
    apply=False, force=False, python_cmd=None, include_preview_command=False,
):
    """Keep an installed zero-token runner pinned to the latest release and exact settings."""
    from multica_api import parallel_calls, parallel_reads
    from naming import bot_name
    from resources import admin_owned, check_trigger_owners, save
    from bot_avatars import sync_bound_avatar

    if not binding:
        return None
    extra_updates = dict(extra_binding_updates or {})
    release = Path(scripts_dir).parent.name
    desired_args = bound_runner_args(home, binding, scripts_dir, runtime_script)
    legacy_cron_set = set(legacy_crons)
    desired_name = binding.get("agent_name") or bot_name(
        bot_role, state["member"], state.get("machine", ""), "python",
        state.get("postfix", ""), state.get("set_id", "default"),
    )
    initial = parallel_reads({
        "profiles": lambda: cli("runtime", "profile", "list"),
        "agent": lambda: cli("agent", "get", binding["agent"]),
        "autopilot": lambda: cli("autopilot", "get", binding["autopilot"]),
    })
    profile = next((p for p in initial["profiles"] if p["id"] == binding["runtime_profile"]), None)
    if (not profile or profile.get("daemon_id") != binding.get("daemon")
            or not admin_owned(profile, binding["owner"], workspace=binding["workspace"], recorded=True)):
        raise ValueError(f"{title} runtime profile missing or moved")
    agent = initial["agent"]
    if (agent.get("id") != binding["agent"] or agent.get("archived_at") or not admin_owned(agent, binding["owner"])
            or agent.get("owner_id") != binding["owner"] or agent.get("workspace_id") != binding["workspace"]):
        raise ValueError(f"{title} agent identity changed")
    detail = initial["autopilot"]
    rule = detail["autopilot"]
    if (rule.get("id") != binding["autopilot"] or not admin_owned(rule, binding["owner"]) or rule.get("project_id") != binding["project"]
            or rule.get("workspace_id") != binding["workspace"] or rule.get("created_by_id") != binding["owner"]
            or rule.get("created_by_type") != "member"):
        raise ValueError(f"{title} autopilot identity changed")

    cmd_name = str(profile.get("command_name") or "")
    # Older bindings did not record their interpreter; keep "any Python" tolerance until the next write.
    pinned_cmd = python_cmd or binding.get("command_name") or None
    valid_cmd = is_valid_python_command(cmd_name, pinned_cmd)
    target_cmd = pinned_cmd or (cmd_name if valid_cmd else "python")
    profile_changed = not valid_cmd or not profile.get("enabled") or profile.get("fixed_args") != desired_args
    agent_changed = not _agent_settings_match(agent, binding, name=desired_name)
    rule_changed = (
        rule.get("description") != binding["prompt"]
        or rule.get("assignee_id") != binding["agent"]
        or rule.get("execution_mode") != "run_only"
    )
    triggers = detail.get("triggers") or []
    check_trigger_owners(triggers, binding["owner"], binding["autopilot"], pinned=binding["trigger"])
    trigger_legacy_migration = bool(legacy_cron_set) and len(triggers) == 1 and _schedule_trigger_matches(
        triggers[0], trigger_id=binding["trigger"], crons=legacy_cron_set, default_kind="schedule",
    )
    trigger_changed = len(triggers) != 1 or not _schedule_trigger_matches(
        triggers[0], trigger_id=binding["trigger"], crons=(desired_cron,), default_kind="schedule",
    )
    binding_changed = (
        binding.get("release") != release or binding.get("agent_name") != desired_name
        or any(binding.get(k) != v for k, v in extra_updates.items())
        or (python_cmd is not None and binding.get("command_name") != target_cmd)
    )
    if not any((profile_changed, agent_changed, rule_changed, trigger_changed, binding_changed)):
        print(f"Unchanged {label}", desired_name, release)
        sync_bound_avatar(cli, bot_role.capitalize() + "bot", binding, state["owner"], apply=apply, agent=agent)
        return binding
    if not force and (agent_changed or rule_changed or (trigger_changed and not trigger_legacy_migration)):
        raise ValueError(f"{title} remote settings drifted; run with --force to reconcile")

    print(f"Update {label}", desired_name, f"{binding.get('release')} -> {release}")
    if not apply:
        sync_bound_avatar(cli, bot_role.capitalize() + "bot", binding, state["owner"], agent=agent)
        preview_binding = dict(binding, release=release, agent_name=desired_name, **extra_updates)
        if include_preview_command and (pinned_cmd or "command_name" in binding):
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
                raise ValueError(f"{title} runtime profile read-back failed")
        write_jobs["profile"] = _sync_profile
    if agent_changed:
        def _sync_agent():
            cli("agent", "update", binding["agent"], "--name", desired_name, "--runtime-id", binding["runtime"],
                "--instructions", binding["instructions"], "--permission-mode", "private",
                "--max-concurrent-tasks", "1", "--custom-args", json.dumps(binding.get("custom_args", [])))
            saved_agent = cli("agent", "get", binding["agent"])
            if not _agent_settings_match(saved_agent, binding, name=desired_name, check_runtime=False):
                raise ValueError(f"{title} agent read-back failed")
        write_jobs["agent"] = _sync_agent
    new_trigger_id = binding["trigger"]
    if rule_changed or trigger_changed:
        def _sync_autopilot():
            if rule_changed:
                cli("autopilot", "update", binding["autopilot"],
                    "--description", binding["prompt"], "--agent", binding["agent"], "--mode", "run_only")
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
                        raise ValueError(f"{title} trigger recreation failed")
                    tid = fresh_triggers[0]["id"]
            fresh_detail = cli("autopilot", "get", binding["autopilot"])
            fresh_rule, fresh_triggers = fresh_detail["autopilot"], fresh_detail["triggers"]
            if (fresh_rule.get("description") != binding["prompt"] or fresh_rule.get("assignee_id") != binding["agent"]
                    or len(fresh_triggers) != 1
                    or not _schedule_trigger_matches(fresh_triggers[0], trigger_id=tid,
                                                     crons=(desired_cron,), default_kind="schedule")):
                raise ValueError(f"{title} autopilot read-back failed")
            return tid
        write_jobs["autopilot"] = _sync_autopilot
    if write_jobs:
        write_results = parallel_calls(write_jobs)
        if "autopilot" in write_results:
            new_trigger_id = write_results["autopilot"]

    updated = dict(binding, release=release, agent_name=desired_name, trigger=new_trigger_id,
                   command_name=target_cmd, **extra_updates)
    save(Path(home) / binding_filename, updated)
    sync_bound_avatar(cli, bot_role.capitalize() + "bot", updated, state["owner"], apply=True, agent=agent)
    print(f"Verified {label}", desired_name, release)
    return updated
