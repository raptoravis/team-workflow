"""Verify an installed watchdog using both Multica history and local evidence."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from multica_api import cli, check_scope, load
from native import native_state
from native_contract import scope_digest
from runtime_bundle import _release_files, _version
from watchdog_identity import pinned_rules


def confirm(home):
    state = native_state(home)
    check_scope(state)
    binding = load(home / "watchdog-binding.json")
    proof = load(home / "watchdog-run.json")
    release = binding["release"]
    tree = home / "releases" / release
    if (not release.isalnum() or len(release) != 24 or tree.resolve() != tree
            or proof["release"] != release or _version(_release_files(tree)) != release
            or proof["scope"] != scope_digest(state) or binding["scope"] != proof["scope"]
            or binding["rules"] != pinned_rules(state) or proof["lanes"] != len(binding["rules"])):
        raise ValueError("Watchdog release or scope mismatch")
    rid = binding["autopilot"]
    detail = cli("autopilot", "get", rid)
    rule = detail["autopilot"]
    trigger, = detail["triggers"]
    agent = cli("agent", "get", binding["agent"])
    runtime, = [r for r in cli("runtime", "list") if r["id"] == binding["runtime"]]
    profile, = [p for p in cli("runtime", "profile", "list") if p["id"] == binding["runtime_profile"]]
    if (runtime["status"] != "online" or runtime["owner_id"] != state["owner"]
            or runtime["profile_id"] != profile["id"] or runtime["daemon_id"] != binding["daemon"]
            or profile["daemon_id"] != binding["daemon"] or not profile["enabled"]
            or profile["command_name"] != "python" or profile["protocol_family"] != "claude"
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
    now = datetime.now(timezone.utc).timestamp()
    row, = cli("autopilot", "runs", rid, "--limit", "1")["runs"]
    if (row["status"] != "completed" or row["source"] != "schedule" or row["trigger_id"] != trigger["id"]
            or row["autopilot_id"] != rid or row["task_id"] != proof["task"] or row["id"] != proof["run"]
            or not 0 <= now - proof["observed_at"] <= 600
            or not datetime.fromisoformat(row["created_at"]).timestamp() - 2 <= proof["observed_at"] <=
                   datetime.fromisoformat(row["completed_at"]).timestamp() + 2
            or datetime.fromisoformat(trigger["next_run_at"]).timestamp() <= now):
        raise ValueError("No matching recent completed scheduled watchdog pass")
    if state.get("scan_autopilot_id") and (proof.get("catalog") or {}).get("status") in (None, "unverified"):
        raise ValueError("Scan catalog not verified by watchdog")
    if (proof["status"] not in ("active", "paused", "degraded", "awaiting_run")
            or set(proof["notices"]) - {"sent", "skipped_dedupe"}):
        raise ValueError("Watchdog failed or notifications were not delivered")
    return dict(proof, next_run_at=trigger["next_run_at"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(confirm(args.state_dir.resolve())))
