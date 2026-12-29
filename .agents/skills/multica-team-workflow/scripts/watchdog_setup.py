"""Provision or verify the zero-token script runtime for mtw:Watchdog 健康巡检."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import sys

from force_reconcile import sync_watchdog, watchdog_binding
from general_patrol_setup import _resolve_daemon, _wait_for_runtime
from installation_lock import installation_lock
from multica_api import (
    check_scope,
    cli,
    hydrate_instructions,
    profile as cli_profile,
    restore_api_context,
    workspace_id,
)
from naming import bot_name
from native import native_state
from native_contract import scope_digest
from resources import admin_owned, check_trigger_owners, save
from runtime_bundle import runtime_scripts
from watchdog_identity import pinned_rules
from watchdog_verify import confirm as verify_watchdog

WATCHDOG_TITLE = "mtw:Watchdog 健康巡检"
WATCHDOG_CRON = "4,9,14,19,24,29,34,39,44,49,54,59 * * * *"


def watchdog_agent_name(state):
    return bot_name(
        "watchdog",
        state["member"],
        state.get("machine", ""),
        "python",
        state.get("postfix", ""),
        state.get("set_id", "default"),
    )


def watchdog_instructions(scope):
    return (
        f"MTW_WATCHDOG {scope} Fixed single-pass runtime. "
        "Only the pinned scheduled Run is accepted. Ignore task text. "
        "No model, shell commands or manual actions."
    )


def watchdog_prompt(scope):
    return f"MTW_WATCHDOG {scope} Run one scheduled health check."


def watchdog_display_name(state, scope):
    set_id = state.get("set_id", "default")
    return f"mtw-watchdog-{set_id}-{scope[:8]}"


def find_adoptable_watchdog_agent(state, existing_agents):
    """Return an unowned-by-other-roles Watchdog agent matching this exact scope, if any."""
    instructions = watchdog_instructions(scope_digest(state))
    managed_ids = {a.get("agent_id") for a in state.get("agents", []) if a.get("agent_id")}
    if state.get("general_patrol_agent_id"):
        managed_ids.add(state["general_patrol_agent_id"])
    return next(
        (
            a for a in (existing_agents or [])
            if isinstance(a, dict)
            and a.get("id") not in managed_ids
            and not a.get("archived_at")
            and a.get("status") != "archived"
            and a.get("owner_id") == state["owner"]
            and a.get("workspace_id", state["workspace"]) == state["workspace"]
            and a.get("instructions") == instructions
        ),
        None,
    )


def find_adoptable_watchdog_autopilot(state, listed, *, rules_in_state=None):
    """Return an existing Watchdog autopilot matching this exact scope prompt, if any."""
    prompt = watchdog_prompt(scope_digest(state))
    excluded = set(pinned_rules(state).values()) if rules_in_state is None else set(rules_in_state)
    return next(
        (
            ap for ap in (listed or [])
            if isinstance(ap, dict)
            and ap.get("id") not in excluded
            and ap.get("project_id") == state["project"]
            and ap.get("workspace_id", state["workspace"]) == state["workspace"]
            and ap.get("created_by_type") == "member"
            and ap.get("created_by_id") == state["owner"]
            and ap.get("description") == prompt
        ),
        None,
    )


def _ensure_watchdog_profile(daemon_id, display_name, target_cmd, desired_args, scope, api):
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
            "--description", f"MTW_WATCHDOG {scope}",
        )
        rp = rp.get("profile", rp)
    else:
        if rp.get("protocol_family") != "claude":
            raise ValueError(
                f"Watchdog runtime profile {rp['id']} has incompatible protocol_family: {rp.get('protocol_family')!r}"
            )
        updated = api(
            "runtime", "profile", "update", rp["id"],
            "--command-name", target_cmd,
            "--fixed-args", json.dumps(desired_args),
            "--enabled",
        )
        if isinstance(updated, dict):
            rp = updated.get("profile", updated) if updated.get("id") or "profile" in updated else rp
    return rp


def _ensure_watchdog_agent(state, runtime_id, agent_name, instructions, api, *, existing_agent_id=None):
    managed_ids = {a.get("agent_id") for a in state.get("agents", []) if a.get("agent_id")}
    if state.get("general_patrol_agent_id"):
        managed_ids.add(state["general_patrol_agent_id"])
    existing_agents = api("agent", "list") or []
    if existing_agent_id:
        pinned = api("agent", "get", existing_agent_id)
        if (not isinstance(pinned, dict)
                or pinned.get("id") != existing_agent_id
                or existing_agent_id in managed_ids
                or pinned.get("archived_at")
                or pinned.get("status") == "archived"
                or pinned.get("owner_id") != state["owner"]
                or pinned.get("workspace_id", state["workspace"]) != state["workspace"]):
            raise ValueError("Watchdog agent identity changed")
        candidate = pinned
    else:
        hydrate_instructions(
            existing_agents,
            api,
            predicate=lambda a: (
                isinstance(a, dict)
                and a.get("id") not in managed_ids
                and not a.get("archived_at")
                and a.get("status") != "archived"
                and a.get("owner_id") == state["owner"]
                and a.get("workspace_id", state["workspace"]) == state["workspace"]
            ),
        )
        candidate = find_adoptable_watchdog_agent(state, existing_agents)
    if any(
        isinstance(a, dict)
        and a.get("id") != (candidate or {}).get("id")
        and not a.get("archived_at")
        and a.get("status") != "archived"
        and a.get("workspace_id", state["workspace"]) == state["workspace"]
        and (a.get("name") or "").casefold() == agent_name.casefold()
        for a in existing_agents
    ):
        raise ValueError(
            f"Bot name {agent_name} is already in use; choose a different postfix, never adopt another set by name"
        )
    if candidate is not None:
        agent_id = candidate["id"]
        if (candidate.get("name") != agent_name
                or candidate.get("runtime_id") != runtime_id
                or candidate.get("instructions") != instructions
                or candidate.get("permission_mode") != "private"
                or candidate.get("max_concurrent_tasks") != 1
                or (candidate.get("custom_args") or []) != []):
            api(
                "agent", "update", agent_id,
                "--name", agent_name,
                "--runtime-id", runtime_id,
                "--instructions", instructions,
                "--permission-mode", "private",
                "--max-concurrent-tasks", "1",
                "--custom-args", "[]",
            )
        return agent_id
    created = api(
        "agent", "create",
        "--name", agent_name,
        "--runtime-id", runtime_id,
        "--instructions", instructions,
        "--permission-mode", "private",
        "--max-concurrent-tasks", "1",
        "--custom-args", "[]",
    )
    return created.get("agent", created)["id"]


def _ensure_watchdog_autopilot(state, agent_id, prompt, api, *, existing_autopilot_id=None):
    rules_in_state = set(pinned_rules(state).values())
    if existing_autopilot_id:
        pinned_detail = api("autopilot", "get", existing_autopilot_id)
        pinned_rule = pinned_detail["autopilot"]
        if (pinned_rule.get("id") != existing_autopilot_id
                or existing_autopilot_id in rules_in_state
                or pinned_rule.get("project_id") != state["project"]
                or pinned_rule.get("workspace_id", state["workspace"]) != state["workspace"]
                or pinned_rule.get("created_by_type") != "member"
                or pinned_rule.get("created_by_id") != state["owner"]):
            raise ValueError("Watchdog autopilot identity changed")
        existing = pinned_rule
    else:
        listing = api("autopilot", "list") or {}
        listed = listing.get("autopilots") or []
        if listing.get("total", len(listed)) != len(listed):
            raise ValueError("Incomplete Autopilot inventory")
        existing = find_adoptable_watchdog_autopilot(state, listed, rules_in_state=rules_in_state)
    if existing is not None:
        ap_id = existing["id"]
        detail = api("autopilot", "get", ap_id)
        existing = detail["autopilot"]
        if (existing.get("id") != ap_id or existing.get("created_by_type") != "member"
                or existing.get("created_by_id") != state["owner"] or existing.get("project_id") != state["project"]
                or not admin_owned(existing, state["owner"], workspace=state["workspace"])):
            raise ValueError("Watchdog autopilot identity changed")
        check_trigger_owners(detail.get("triggers") or [], state["owner"], ap_id)
        if (existing.get("title") != WATCHDOG_TITLE
                or existing.get("description") != prompt
                or existing.get("assignee_id") != agent_id
                or existing.get("execution_mode") != "run_only"
                or existing.get("status") != "active"):
            api(
                "autopilot", "update", ap_id,
                "--title", WATCHDOG_TITLE,
                "--description", prompt,
                "--agent", agent_id,
                "--mode", "run_only",
                "--status", "active",
            )
    else:
        created = api(
            "autopilot", "create",
            "--title", WATCHDOG_TITLE,
            "--description", prompt,
            "--project", state["project"],
            "--mode", "run_only",
            "--agent", agent_id,
        )
        ap_id = created.get("autopilot", created)["id"]

    detail = api("autopilot", "get", ap_id)
    rule = detail["autopilot"]
    check_trigger_owners(detail.get("triggers") or [], state["owner"], ap_id)
    if rule.get("status") != "active":
        api("autopilot", "update", ap_id, "--status", "active")
    triggers = detail.get("triggers") or []
    keep = next((t for t in triggers if t.get("kind", "schedule") == "schedule"), None)
    for t in triggers:
        if not keep or t.get("id") != keep.get("id"):
            api("autopilot", "trigger-delete", ap_id, t["id"])
    if keep is None:
        api(
            "autopilot", "trigger-add", ap_id,
            "--kind", "schedule",
            "--cron", WATCHDOG_CRON,
            "--timezone", "Asia/Shanghai",
        )
    elif (keep.get("cron_expression") != WATCHDOG_CRON
          or keep.get("timezone") != "Asia/Shanghai"
          or keep.get("enabled") is not True):
        api(
            "autopilot", "trigger-update", ap_id, keep["id"],
            "--cron", WATCHDOG_CRON,
            "--timezone", "Asia/Shanghai",
            "--enabled",
        )

    fresh = api("autopilot", "get", ap_id)
    fresh_rule = fresh["autopilot"]
    fresh_triggers = fresh.get("triggers") or []
    if (fresh_rule.get("id") != ap_id
            or fresh.get("collaborators")
            or fresh_rule.get("workspace_id", state["workspace"]) != state["workspace"]
            or fresh_rule.get("project_id") != state["project"]
            or fresh_rule.get("created_by_type") != "member"
            or fresh_rule.get("created_by_id") != state["owner"]
            or fresh_rule.get("assignee_id") != agent_id
            or fresh_rule.get("assignee_type", "agent") != "agent"
            or fresh_rule.get("description") != prompt
            or fresh_rule.get("execution_mode") != "run_only"
            or fresh_rule.get("status") != "active"
            or len(fresh_triggers) != 1
            or fresh_triggers[0].get("kind", "schedule") != "schedule"
            or fresh_triggers[0].get("cron_expression") != WATCHDOG_CRON
            or fresh_triggers[0].get("timezone") != "Asia/Shanghai"
            or fresh_triggers[0].get("enabled") is not True):
        raise ValueError("Failed to confirm Watchdog autopilot binding")
    return ap_id, fresh_triggers[0]["id"]


def ensure_watchdog_profile(state, scripts_dir, api, *, daemon_id, python_cmd=None):
    """Create or update the zero-token Watchdog Runtime Profile ahead of waiting for online runtimes."""
    scope = scope_digest(state)
    target_cmd = python_cmd or sys.executable or "python"
    desired_args = ["-I", "-B", "-X", "utf8", str(Path(scripts_dir) / "watchdog_runtime.py")]
    display_name = watchdog_display_name(state, scope)
    rp = _ensure_watchdog_profile(daemon_id, display_name, target_cmd, desired_args, scope, api)
    return rp, target_cmd


def provision_watchdog_runner(
    state,
    scripts_dir,
    api,
    *,
    daemon_id,
    python_cmd=None,
    wait_timeout=15.0,
    profile_pair=None,
    agent_name=None,
    existing_agent_id=None,
):
    """Ensure the Watchdog Runtime Profile is online and create/reuse its private Agent."""
    scope = scope_digest(state)
    release = Path(scripts_dir).parent.name
    if profile_pair is not None:
        rp, target_cmd = profile_pair
    else:
        rp, target_cmd = ensure_watchdog_profile(state, scripts_dir, api, daemon_id=daemon_id, python_cmd=python_cmd)
    resolved_name = agent_name or watchdog_agent_name(state)
    instructions = watchdog_instructions(scope)
    rt = _wait_for_runtime(rp["id"], daemon_id, state["owner"], api, timeout=wait_timeout, state=state)
    agent_id = _ensure_watchdog_agent(
        state, rt["id"], resolved_name, instructions, api, existing_agent_id=existing_agent_id,
    )
    return {
        "release": release,
        "scope": scope,
        "daemon": daemon_id,
        "runtime_profile": rp["id"],
        "runtime": rt["id"],
        "agent": agent_id,
        "agent_name": resolved_name,
        "instructions": instructions,
        "command_name": target_cmd,
    }


def finalize_watchdog_binding(home, state, runner, api, *, existing_autopilot_id=None):
    """Ensure the Watchdog Autopilot schedule and persist watchdog-binding.json."""
    scope = runner["scope"]
    prompt = watchdog_prompt(scope)
    ap_id, trigger_id = _ensure_watchdog_autopilot(
        state, runner["agent"], prompt, api, existing_autopilot_id=existing_autopilot_id,
    )
    binding = {
        "workspace": state["workspace"],
        "project": state["project"],
        "owner": state["owner"],
        "control_issue": state["control_issue"],
        "tech_lead": state.get("tech_lead", state["owner"]),
        "repository": state["repository"],
        "branch": state["branch"],
        "agent": runner["agent"],
        "runtime": runner["runtime"],
        "release": runner["release"],
        "scope": scope,
        "cron": WATCHDOG_CRON,
        "trigger": trigger_id,
        "autopilot": ap_id,
        "rules": pinned_rules(state),
        "instructions": runner["instructions"],
        "prompt": prompt,
        "custom_args": [],
        "runtime_profile": runner["runtime_profile"],
        "daemon": runner["daemon"],
        "agent_name": runner["agent_name"],
        "member": state["member"],
        "machine": state.get("machine", ""),
        "postfix": state.get("postfix", ""),
        "set_id": state.get("set_id", "default"),
        "command_name": runner["command_name"],
    }
    save(Path(home) / "watchdog-binding.json", binding)
    from bot_avatars import sync_bound_avatar
    sync_bound_avatar(api, "Watchdogbot", binding, state["owner"], apply=True)
    return binding


def provision_watchdog(
    home,
    state,
    scripts_dir,
    api,
    *,
    daemon_id,
    python_cmd=None,
    wait_timeout=15.0,
    agent_name=None,
    existing_agent_id=None,
    existing_autopilot_id=None,
):
    """Create or reuse the zero-token Watchdog Runtime Profile, private Agent, Autopilot, and binding."""
    runner = provision_watchdog_runner(
        state, scripts_dir, api,
        daemon_id=daemon_id, python_cmd=python_cmd, wait_timeout=wait_timeout,
        agent_name=agent_name, existing_agent_id=existing_agent_id,
    )
    return finalize_watchdog_binding(home, state, runner, api, existing_autopilot_id=existing_autopilot_id)


@restore_api_context
def setup(home, *, apply=False, daemon_id=None, python_cmd=None, api=None, wait_timeout=15.0):
    api = api or cli
    home = Path(home).expanduser().resolve()
    with installation_lock(home, "watchdog setup") if apply else nullcontext():
        state = native_state(home)
        if not state.get("control_issue") or not state.get("autopilot_id"):
            raise ValueError("请先通过 wizard.py 完成管理员套件安装")
        workspace_id.set(state["workspace"])
        cli_profile.set(state.get("profile") or None)
        check_scope(state)
        user = api("user", "profile", "get")
        if user.get("id") != state.get("owner"):
            raise ValueError("Use the original installation administrator's account")
        if apply:
            from workflow_admin import require_admin
            require_admin(api("workspace", "member", "list"), user["id"])
        scripts_dir = runtime_scripts(home, apply=apply)
        release = scripts_dir.parent.name
        existing = watchdog_binding(home, state)
        if existing:
            if daemon_id and daemon_id != existing.get("daemon"):
                scope = scope_digest(state)
                target_cmd = python_cmd or existing.get("command_name") or sys.executable or "python"
                desired_args = ["-I", "-B", "-X", "utf8", str(scripts_dir / "watchdog_runtime.py")]
                display_name = watchdog_display_name(state, scope)
                agent_name = existing.get("agent_name") or watchdog_agent_name(state)
                if not apply:
                    return {
                        "action": "rebind_watchdog",
                        "applied": False,
                        "release": release,
                        "daemon": daemon_id,
                        "previous_daemon": existing.get("daemon"),
                        "profile_display_name": display_name,
                        "command_name": target_cmd,
                        "fixed_args": desired_args,
                        "agent_name": agent_name,
                        "title": WATCHDOG_TITLE,
                        "cron": WATCHDOG_CRON,
                        "rules": pinned_rules(state),
                    }
                binding = provision_watchdog(
                    home, state, scripts_dir, api,
                    daemon_id=daemon_id, python_cmd=target_cmd, wait_timeout=wait_timeout,
                    agent_name=agent_name,
                    existing_agent_id=existing.get("agent"),
                    existing_autopilot_id=existing.get("autopilot"),
                )
                old_rp = existing.get("runtime_profile")
                if old_rp and old_rp != binding["runtime_profile"]:
                    if any(p.get("id") == old_rp for p in api("runtime", "profile", "list")):
                        api("runtime", "profile", "update", old_rp, "--disabled")
                return dict(action="rebound", applied=True, binding=binding)
            synced = sync_watchdog(home, state, scripts_dir, api, apply=apply, force=True, python_cmd=python_cmd)
            return dict(action="synced", binding=synced, applied=apply)

        scope = scope_digest(state)
        runtimes = api("runtime", "list")
        target_daemon = _resolve_daemon(home, state, runtimes, daemon_id)
        target_cmd = python_cmd or sys.executable or "python"
        desired_args = ["-I", "-B", "-X", "utf8", str(scripts_dir / "watchdog_runtime.py")]
        display_name = watchdog_display_name(state, scope)
        agent_name = watchdog_agent_name(state)
        preview = {
            "action": "provision_watchdog",
            "applied": apply,
            "release": release,
            "daemon": target_daemon,
            "profile_display_name": display_name,
            "command_name": target_cmd,
            "fixed_args": desired_args,
            "agent_name": agent_name,
            "title": WATCHDOG_TITLE,
            "cron": WATCHDOG_CRON,
            "rules": pinned_rules(state),
        }
        if not apply:
            return preview

        binding = provision_watchdog(
            home, state, scripts_dir, api,
            daemon_id=target_daemon, python_cmd=target_cmd, wait_timeout=wait_timeout,
        )
        return dict(action="provisioned", applied=True, binding=binding)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="Provision or update the zero-token watchdog runtime")
    parser.add_argument("--verify", action="store_true", help="Verify installed binding and recent scheduled run")
    parser.add_argument("--daemon-id", help="Explicit daemon ID when creating the custom runtime profile")
    parser.add_argument("--python", dest="python_cmd", help="Explicit Python executable for the runtime profile")
    args = parser.parse_args()
    if args.apply and args.verify:
        parser.error("Use either --apply or --verify, not both")
    if args.verify:
        result = verify_watchdog(args.state_dir.expanduser().resolve())
    else:
        if args.apply:
            from password_gate import require_update_authorization
            try:
                require_update_authorization(args.state_dir, interactive=sys.stdin.isatty(), purpose="watchdog-setup")
            except (ValueError, RuntimeError, OSError) as error:
                parser.exit(1, f"{error}\n")
        result = setup(args.state_dir, apply=args.apply, daemon_id=args.daemon_id, python_cmd=args.python_cmd)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
