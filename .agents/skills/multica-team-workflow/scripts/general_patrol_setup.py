"""Provision or verify the zero-token script runtime for mtw:General项目巡检."""
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from force_reconcile import general_patrol_binding, sync_general_patrol
import general_followup as followup
from general_patrol_entry import RECEIPT_NAME
from installation_lock import installation_lock
from multica_api import (
    check_scope,
    cli,
    current_session,
    is_real_cli,
    load,
    profile as cli_profile,
    restore_api_context,
    workspace_id,
)
from naming import bot_name
from native import native_state
from native_autopilots import TERMINAL, revise_record, rule_specs
from native_contract import scope_digest
from resources import Ledger, save
from runtime_bundle import _release_files, _version, runtime_scripts
from task_environment import daemon_process_env


def _resolve_daemon(home, state, runtimes, requested_daemon=None):
    if requested_daemon:
        return requested_daemon
    wd_path = home / "watchdog-binding.json"
    if wd_path.is_file() and not wd_path.is_symlink() and wd_path.resolve() == wd_path:
        try:
            wd = load(wd_path)
            if wd.get("scope") == scope_digest(state) and wd.get("daemon"):
                return wd["daemon"]
        except (OSError, ValueError):
            pass
    general = next((n for n in state.get("agents", []) if n.get("role") == "Generalbot"), None)
    if general:
        rt_id = (state.get("bindings") or {}).get(general["agent_name"])
        rt = next((r for r in runtimes if r.get("id") == rt_id), None)
        if rt and rt.get("daemon_id"):
            return rt["daemon_id"]
    dispatch = (state.get("agents") or [{}])[0]
    rt_id = (state.get("bindings") or {}).get(dispatch.get("agent_name"))
    rt = next((r for r in runtimes if r.get("id") == rt_id), None)
    if rt and rt.get("daemon_id"):
        return rt["daemon_id"]
    raise ValueError("Unable to determine local daemon ID; pass --daemon-id explicitly")


def _find_online_runtime(profile_id, daemon_id, owner_id, api):
    session = current_session()
    if session is not None:
        session.invalidate_for(("runtime",))
    runtimes = api("runtime", "list")
    matches = [
        r for r in runtimes
        if r.get("profile_id") == profile_id and r.get("daemon_id") == daemon_id
        and r.get("owner_id") == owner_id and r.get("status") == "online"
    ]
    return matches[0] if len(matches) == 1 else None


def _poll_for_runtime(profile_id, daemon_id, owner_id, api, *, timeout=15.0, interval=0.5):
    deadline = time.monotonic() + timeout
    while True:
        match = _find_online_runtime(profile_id, daemon_id, owner_id, api)
        if match is not None:
            return match
        if time.monotonic() >= deadline:
            return None
        time.sleep(interval)


def _restart_command_hint():
    prof = cli_profile.get()
    return f"multica --profile {prof} daemon restart" if prof else "multica daemon restart"


def _try_restart_idle_local_daemon(daemon_id, api, *, state=None, restart_runner=None):
    if restart_runner is None and not is_real_cli(api):
        return False
    try:
        status = api("daemon", "status")
    except (OSError, RuntimeError, ValueError):
        return False
    if not isinstance(status, dict):
        return False
    prof = cli_profile.get() or ""
    if (status.get("status") != "running"
            or status.get("daemon_id") != daemon_id
            or (status.get("profile") or "") != prof):
        return False
    if (status.get("active_task_count") != 0
            or status.get("running_task_count") != 0
            or status.get("resource_wait_task_count") != 0
            or status.get("pending_terminal_report_count") != 0
            or status.get("has_active_environments") is not False):
        return False
    cmd = ["multica", *(["--profile", prof] if prof else []), "daemon", "restart"]
    extra_env = None
    expected = ((state or {}).get("auth_context") or {}).get("expected_runtime") or {}
    if expected.get("codex_home"):
        codex_home = Path(expected["codex_home"])
        if ((expected.get("daemon_profile") or "") != prof
                or expected.get("daemon_id") != daemon_id
                or not codex_home.is_absolute()
                or not codex_home.is_dir()):
            return False
        cmd.extend(["--daemon-id", daemon_id])
        extra_env = {"CODEX_HOME": str(codex_home)}
    env = daemon_process_env(extra=extra_env)
    runner = restart_runner or (lambda c, e: subprocess.run(c, check=True, env=e, timeout=120))
    try:
        runner(cmd, env)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False
    session = current_session()
    if session is not None:
        session.invalidate_for(("runtime",))
    return True


def _wait_for_runtime(profile_id, daemon_id, owner_id, api, *, timeout=15.0, interval=0.5, state=None, restart_runner=None):
    match = _poll_for_runtime(profile_id, daemon_id, owner_id, api, timeout=timeout, interval=interval)
    if match is not None:
        return match
    if _try_restart_idle_local_daemon(daemon_id, api, state=state, restart_runner=restart_runner):
        match = _poll_for_runtime(profile_id, daemon_id, owner_id, api, timeout=timeout, interval=interval)
        if match is not None:
            return match
    raise ValueError(
        f"Timed out waiting for online runtime for profile {profile_id} on daemon {daemon_id}"
        f"（若服务端 WebSocket 不可用，请在空闲时执行 {_restart_command_hint()} 后重试）"
    )


def patrol_agent_name(state):
    return bot_name(
        "patrol",
        state["member"],
        state.get("machine", ""),
        "python",
        state.get("postfix", ""),
        state.get("set_id", "default"),
    )


def provision_patrol_runner(home, state, scripts_dir, api, *, daemon_id, python_cmd=None, wait_timeout=15.0):
    """Create or reuse the zero-token Patrol Runtime Profile and private Agent."""
    scope = scope_digest(state)
    spec = rule_specs(state)["general_patrol"]
    release = Path(scripts_dir).parent.name
    target_cmd = python_cmd or sys.executable or "python"
    desired_args = ["-I", "-B", "-X", "utf8", str(Path(scripts_dir) / "general_patrol_runtime.py")]
    set_id = state.get("set_id", "default")
    display_name = f"mtw-general-patrol-{set_id}-{scope[:8]}"
    agent_name = patrol_agent_name(state)
    instructions = f"MTW_GENERAL_PATROL {scope} Zero-token read-only runner for {spec['title']}."

    profiles = api("runtime", "profile", "list")
    rp = next(
        (p for p in profiles if p.get("daemon_id") == daemon_id and p.get("display_name") == display_name),
        None,
    )
    if rp is None:
        rp = api(
            "runtime", "profile", "create",
            "--display-name", display_name,
            "--command-name", target_cmd,
            "--protocol-family", "claude",
            "--daemon-id", daemon_id,
            "--fixed-args", json.dumps(desired_args),
            "--description", f"MTW_GENERAL_PATROL {scope}",
        )
        rp = rp.get("profile", rp)
    else:
        api(
            "runtime", "profile", "update", rp["id"],
            "--command-name", target_cmd,
            "--fixed-args", json.dumps(desired_args),
            "--enabled",
        )
    rt = _wait_for_runtime(rp["id"], daemon_id, state["owner"], api, timeout=wait_timeout, state=state)

    existing_id = state.get("general_patrol_agent_id")
    agent_id = None
    if existing_id:
        try:
            existing = api("agent", "get", existing_id)
        except (OSError, RuntimeError, ValueError):
            existing = None
        if (isinstance(existing, dict) and existing.get("id") == existing_id
                and not existing.get("archived_at")
                and existing.get("owner_id") == state["owner"]
                and existing.get("workspace_id") == state["workspace"]
                and existing.get("runtime_id") == rt["id"]):
            if (existing.get("name") != agent_name or existing.get("instructions") != instructions
                    or existing.get("permission_mode") != "private"
                    or existing.get("max_concurrent_tasks") != 1
                    or (existing.get("custom_args") or []) != []):
                api(
                    "agent", "update", existing_id,
                    "--name", agent_name,
                    "--runtime-id", rt["id"],
                    "--instructions", instructions,
                    "--permission-mode", "private",
                    "--max-concurrent-tasks", "1",
                    "--custom-args", "[]",
                )
            agent_id = existing_id
    if not agent_id:
        created_agent = api(
            "agent", "create",
            "--name", agent_name,
            "--runtime-id", rt["id"],
            "--instructions", instructions,
            "--permission-mode", "private",
            "--max-concurrent-tasks", "1",
            "--custom-args", "[]",
        )
        agent_id = created_agent.get("agent", created_agent)["id"]

    return {
        "release": release,
        "daemon": daemon_id,
        "runtime_profile": rp["id"],
        "runtime": rt["id"],
        "agent": agent_id,
        "agent_name": agent_name,
        "instructions": instructions,
        "custom_args": [],
        "command_name": target_cmd,
    }


def save_general_patrol_binding(home, state, runner, api):
    """Verify the assigned mtw:General项目巡检 rule and persist general-patrol-binding.json."""
    scope = scope_digest(state)
    spec = rule_specs(state)["general_patrol"]
    ap_id = state["general_patrol_autopilot_id"]
    detail = api("autopilot", "get", ap_id)
    rule = detail["autopilot"]
    triggers = detail.get("triggers") or []
    if (rule.get("id") != ap_id or rule.get("assignee_id") != runner["agent"]
            or rule.get("description") != spec["prompt"]
            or len(triggers) != 1 or triggers[0].get("kind") != "schedule"
            or triggers[0].get("cron_expression") != spec["cron"]):
        raise ValueError("Failed to confirm mtw:General项目巡检 binding")
    binding = {
        "workspace": state["workspace"],
        "project": state["project"],
        "owner": state["owner"],
        "control_issue": state["control_issue"],
        "tech_lead": state.get("tech_lead", state["owner"]),
        "repository": state["repository"],
        "branch": state["branch"],
        "scope": scope,
        "release": runner["release"],
        "daemon": runner["daemon"],
        "runtime_profile": runner["runtime_profile"],
        "runtime": runner["runtime"],
        "agent": runner["agent"],
        "agent_name": runner["agent_name"],
        "autopilot": ap_id,
        "trigger": triggers[0]["id"],
        "cron": spec["cron"],
        "prompt": spec["prompt"],
        "instructions": runner["instructions"],
        "custom_args": list(runner.get("custom_args", [])),
    }
    if runner.get("command_name"):
        binding["command_name"] = runner["command_name"]
    save(Path(home) / "general-patrol-binding.json", binding)
    return binding


@restore_api_context
def setup(home, *, apply=False, daemon_id=None, python_cmd=None, api=None, wait_timeout=15.0):
    api = api or cli
    home = Path(home).expanduser().resolve()
    with installation_lock(home, "general patrol setup") if apply else nullcontext():
        state = native_state(home)
        if not state.get("general_enabled") or not state.get("general_patrol_autopilot_id"):
            raise ValueError("请先通过 wizard.py --generalbot 安装 Generalbot 与 mtw:General项目巡检")
        check_scope(state)
        workspace_id.set(state["workspace"])
        cli_profile.set(state.get("profile") or None)
        user = api("user", "profile", "get")
        if user.get("id") != state.get("owner"):
            raise ValueError("Use the original installation administrator's account")
        if apply:
            from workflow_admin import require_admin
            require_admin(api("workspace", "member", "list"), user["id"])
        scripts_dir = runtime_scripts(home, apply=apply)
        release = scripts_dir.parent.name
        existing = general_patrol_binding(home, state)
        if existing:
            synced = sync_general_patrol(home, state, scripts_dir, api, apply=apply, force=True)
            return dict(action="synced", binding=synced, applied=apply)

        scope = scope_digest(state)
        spec = rule_specs(state)["general_patrol"]
        ap_id = state["general_patrol_autopilot_id"]
        detail = api("autopilot", "get", ap_id)
        rule = detail["autopilot"]
        triggers = detail.get("triggers") or []
        allowed_crons = {spec["cron"], *(spec.get("legacy_crons") or ())}
        if (rule.get("id") != ap_id or rule.get("workspace_id") != state["workspace"]
                or rule.get("project_id") != state["project"]
                or rule.get("created_by_type") != "member" or rule.get("created_by_id") != state["owner"]
                or rule.get("execution_mode") != "run_only"
                or rule.get("description") != spec["prompt"]
                or len(triggers) != 1 or triggers[0].get("kind") != "schedule"
                or triggers[0].get("cron_expression") not in allowed_crons):
            raise ValueError("mtw:General项目巡检 identity or schedule mismatch; reconcile with wizard first")
        trigger = triggers[0]
        runtimes = api("runtime", "list")
        target_daemon = _resolve_daemon(home, state, runtimes, daemon_id)
        target_cmd = python_cmd or sys.executable or "python"
        desired_args = ["-I", "-B", "-X", "utf8", str(scripts_dir / "general_patrol_runtime.py")]
        set_id = state.get("set_id", "default")
        display_name = f"mtw-general-patrol-{set_id}-{scope[:8]}"
        agent_name = patrol_agent_name(state)
        preview = {
            "action": "migrate_to_zero_token",
            "applied": apply,
            "release": release,
            "daemon": target_daemon,
            "profile_display_name": display_name,
            "command_name": target_cmd,
            "fixed_args": desired_args,
            "agent_name": agent_name,
            "autopilot": ap_id,
            "trigger": trigger["id"],
        }
        if not apply:
            return preview

        runs = (api("autopilot", "runs", ap_id, "--limit", "20") or {}).get("runs") or []
        if any(r.get("status") not in TERMINAL for r in runs):
            raise ValueError("mtw:General项目巡检 currently has an active run; retry after it finishes")

        runner = provision_patrol_runner(
            home, state, scripts_dir, api,
            daemon_id=target_daemon, python_cmd=target_cmd, wait_timeout=wait_timeout,
        )
        agent_id = runner["agent"]

        api(
            "autopilot", "update", ap_id,
            "--title", spec["title"],
            "--description", spec["prompt"],
            "--agent", agent_id,
            "--mode", "run_only",
        )
        if trigger.get("cron_expression") != spec["cron"]:
            api(
                "autopilot", "trigger-update", ap_id, trigger["id"],
                "--cron", spec["cron"], "--timezone", "Asia/Shanghai", "--enabled",
            )
        refreshed = api("autopilot", "get", ap_id)["autopilot"]
        if refreshed.get("assignee_id") != agent_id or refreshed.get("description") != spec["prompt"]:
            raise ValueError("Failed to confirm mtw:General项目巡检 reassignment")

        ledger_path = home / "resources.json"
        if ledger_path.is_file():
            ledger = Ledger(home, state)
            ledger_data = load(ledger_path)
            prior = next(
                (e for e in ledger_data.get("created", []) if e.get("kind") == "autopilot" and e.get("id") == ap_id),
                None,
            )
            if prior is not None:
                revise_record(
                    ledger,
                    prior,
                    spec["title"],
                    dict(assignee_id=agent_id, description=spec["prompt"], execution_mode="run_only"),
                )

        binding = save_general_patrol_binding(home, state, runner, api)
        state["general_patrol_agent_id"] = agent_id
        save(home / "native.json", state)
        return dict(action="migrated", applied=True, binding=binding)


@restore_api_context
def confirm(home, *, api=None, require_recent_run=True):
    """Verify an installed zero-token General Patrol using Multica history and local evidence."""
    api = api or cli
    home = Path(home).expanduser().resolve()
    state = native_state(home)
    check_scope(state)
    workspace_id.set(state["workspace"])
    cli_profile.set(state.get("profile") or None)
    binding = load(home / "general-patrol-binding.json")
    release = binding["release"]
    tree = home / "releases" / release
    if (not release.isalnum() or len(release) != 24 or tree.resolve() != tree
            or _version(_release_files(tree)) != release
            or binding.get("scope") != scope_digest(state)
            or binding.get("autopilot") != state.get("general_patrol_autopilot_id")
            or binding.get("agent") != state.get("general_patrol_agent_id")):
        raise ValueError("General patrol release or scope mismatch")
    rid = binding["autopilot"]
    detail = api("autopilot", "get", rid)
    rule = detail["autopilot"]
    trigger, = detail["triggers"]
    agent = api("agent", "get", binding["agent"])
    runtime, = [r for r in api("runtime", "list") if r["id"] == binding["runtime"]]
    profile, = [p for p in api("runtime", "profile", "list") if p["id"] == binding["runtime_profile"]]
    cmd_str = str(profile.get("command_name") or "")
    cmd_path = Path(cmd_str)
    if binding.get("command_name"):
        valid_python = cmd_str == binding["command_name"]
    else:  # Bindings written before the interpreter was recorded.
        valid_python = (
            cmd_str.lower() in ("python", "python3", "python.exe", "python3.exe")
            or (cmd_path.is_absolute() and cmd_path.name.lower() in ("python", "python3", "python.exe", "python3.exe"))
        )
    if (runtime["status"] != "online" or runtime["owner_id"] != state["owner"]
            or runtime["profile_id"] != profile["id"] or runtime["daemon_id"] != binding["daemon"]
            or profile["daemon_id"] != binding["daemon"] or not profile["enabled"]
            or not valid_python
            or profile["protocol_family"] != "claude"
            or profile["fixed_args"] != ["-I", "-B", "-X", "utf8", str(tree / "scripts" / "general_patrol_runtime.py")]):
        raise ValueError("General patrol runtime changed or offline")
    if (agent["id"] != binding["agent"] or agent.get("archived_at")
            or agent["owner_id"] != state["owner"] or agent["runtime_id"] != binding["runtime"]
            or agent["permission_mode"] != "private" or agent["max_concurrent_tasks"] != 1
            or agent["instructions"] != binding["instructions"]
            or (agent.get("custom_args") or []) != binding.get("custom_args", [])
            or rule["id"] != rid or rule["project_id"] != state["project"]
            or rule["workspace_id"] != state["workspace"] or rule["created_by_id"] != state["owner"]
            or rule["assignee_id"] != agent["id"] or rule["execution_mode"] != "run_only"
            or rule["description"] != binding["prompt"] or trigger["id"] != binding["trigger"]
            or not trigger["enabled"] or trigger["cron_expression"] != binding["cron"]
            or trigger["kind"] != "schedule" or trigger["timezone"] != "Asia/Shanghai"):
        raise ValueError("General patrol binding changed")
    if not require_recent_run:
        return dict(binding=binding, status=rule["status"], next_run_at=trigger.get("next_run_at"))
    proof = load(followup.history_file(home).with_name(RECEIPT_NAME))
    if proof.get("release") != release or proof.get("scope") != binding["scope"]:
        raise ValueError("General patrol receipt mismatch")
    now = datetime.now(timezone.utc).timestamp()

    def _ts(iso_str):
        return datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).timestamp()

    runs = api("autopilot", "runs", rid, "--limit", "20")["runs"]
    row = next((r for r in runs if r.get("source") == "schedule"), None)
    try:
        # A completed Run with a missing/invalid completed_at proves nothing.
        matched = bool(
            row and row["status"] == "completed" and row["trigger_id"] == trigger["id"]
            and row["autopilot_id"] == rid and row["task_id"] == proof["task"] and row["id"] == proof["run"]
            and 0 <= now - proof["observed_at"] <= 15000
            and _ts(row["created_at"]) - 2 <= proof["observed_at"] <= _ts(row["completed_at"]) + 2
        )
    except (KeyError, TypeError, ValueError):
        matched = False
    if not matched:
        raise ValueError("No matching recent completed scheduled general patrol pass")
    return dict(proof, next_run_at=trigger.get("next_run_at"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="Provision or update the zero-token patrol runtime")
    parser.add_argument("--verify", action="store_true", help="Verify installed binding and recent scheduled run")
    parser.add_argument("--daemon-id", help="Explicit daemon ID when creating the custom runtime profile")
    parser.add_argument("--python", dest="python_cmd", help="Explicit Python executable for the runtime profile")
    args = parser.parse_args()
    if args.apply and args.verify:
        parser.error("Use either --apply or --verify, not both")
    if args.verify:
        result = confirm(args.state_dir)
    else:
        if args.apply:
            from password_gate import require_update_authorization
            try:
                require_update_authorization(args.state_dir, interactive=sys.stdin.isatty(), purpose="general-patrol")
            except (ValueError, RuntimeError, OSError) as error:
                parser.exit(1, f"{error}\n")
        result = setup(args.state_dir, apply=args.apply, daemon_id=args.daemon_id, python_cmd=args.python_cmd)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
