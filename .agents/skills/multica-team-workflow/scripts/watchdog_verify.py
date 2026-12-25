"""Verify an installed watchdog using both Multica history and local evidence."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from multica_api import cli, check_scope, load, profile as cli_profile, restore_api_context, workspace_id
from native import native_state
from native_contract import scope_digest
from runtime_bundle import _release_files, _version
from watchdog_identity import pinned_rules


@restore_api_context
def confirm(home, *, api=None, require_recent_run=True):
    api = api or cli
    home = Path(home).expanduser().resolve()
    state = native_state(home)
    workspace_id.set(state["workspace"])
    cli_profile.set(state.get("profile") or None)
    check_scope(state)
    binding = load(home / "watchdog-binding.json")
    release = binding["release"]
    tree = home / "releases" / release
    if (not release.isalnum() or len(release) != 24 or tree.resolve() != tree
            or _version(_release_files(tree)) != release
            or binding["scope"] != scope_digest(state)
            or binding["rules"] != pinned_rules(state)):
        raise ValueError("Watchdog release or scope mismatch")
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
    else:
        valid_python = (
            cmd_str.lower() in ("python", "python3", "python.exe", "python3.exe")
            or (cmd_path.is_absolute() and cmd_path.name.lower() in ("python", "python3", "python.exe", "python3.exe"))
        )
    if (runtime["status"] != "online" or runtime["owner_id"] != state["owner"]
            or runtime["profile_id"] != profile["id"] or runtime["daemon_id"] != binding["daemon"]
            or profile["daemon_id"] != binding["daemon"] or not profile["enabled"]
            or not valid_python
            or profile["protocol_family"] != "claude"
            or profile["fixed_args"] != ["-I", "-B", "-X", "utf8", str(tree / "scripts" / "watchdog_runtime.py")]):
        raise ValueError("Watchdog runtime changed or offline")
    if (agent["id"] != binding["agent"] or agent.get("archived_at")
            or agent["owner_id"] != state["owner"] or agent["runtime_id"] != binding["runtime"]
            or agent["permission_mode"] != "private" or agent["max_concurrent_tasks"] != 1
            or agent["instructions"] != binding["instructions"] or (agent.get("custom_args") or []) != binding["custom_args"]
            or rule["id"] != rid or rule["status"] != "active" or rule["project_id"] != state["project"]
            or rule["workspace_id"] != state["workspace"] or rule["created_by_id"] != state["owner"]
            or rule["assignee_id"] != agent["id"] or rule["execution_mode"] != "run_only"
            or rule["description"] != binding["prompt"] or trigger["id"] != binding["trigger"]
            or not trigger["enabled"] or trigger["cron_expression"] != binding["cron"]
            or trigger["kind"] != "schedule" or trigger["timezone"] != "Asia/Shanghai"):
        raise ValueError("Watchdog binding changed")
    if not require_recent_run:
        return dict(binding=binding, status=rule["status"], next_run_at=trigger.get("next_run_at"))
    proof = load(home / "watchdog-run.json")
    if (proof["release"] != release or proof["scope"] != binding["scope"]
            or proof["lanes"] != len(binding["rules"])):
        raise ValueError("Watchdog release or scope mismatch")
    def _ts(iso_str):
        return datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).timestamp()

    now = datetime.now(timezone.utc).timestamp()
    row, = api("autopilot", "runs", rid, "--limit", "1")["runs"]
    if (row["status"] != "completed" or row["source"] != "schedule" or row["trigger_id"] != trigger["id"]
            or row["autopilot_id"] != rid or row["task_id"] != proof["task"] or row["id"] != proof["run"]
            or not 0 <= now - proof["observed_at"] <= 600
            or not _ts(row["created_at"]) - 2 <= proof["observed_at"] <= _ts(row["completed_at"]) + 2
            or _ts(trigger["next_run_at"]) <= now):
        raise ValueError("No matching recent completed scheduled watchdog pass")
    if state.get("scan_autopilot_id") and (proof.get("catalog") or {}).get("status") in (None, "unverified"):
        raise ValueError("Scan catalog not verified by watchdog")
    allowed_notices = {"sent", "skipped_dedupe", "unconfigured", "disabled", "event_disabled", "unmapped"}
    if (proof["status"] not in ("active", "paused", "degraded", "awaiting_run")
            or set(proof["notices"]) - allowed_notices):
        raise ValueError("Watchdog failed or notifications were not delivered")
    return dict(proof, next_run_at=trigger["next_run_at"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(confirm(args.state_dir.resolve())))
