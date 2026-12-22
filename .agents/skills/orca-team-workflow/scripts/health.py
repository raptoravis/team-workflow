"""Health inspection for OTW installation: Orca runtime, GitHub access, automations, heartbeats, and active workers."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import format_utc, parse_utc, work_schedule_state
from github_api import GitHubClient
from orca_cli import OrcaClient
from state_store import load_config, load_ledger, load_runtime_state
from work_window import load_work_window


def check_health(
    home: Path,
    *,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
    stale_heartbeat_seconds: int = 1800,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    ledger = load_ledger(home)
    state = load_runtime_state(home, config["scope"])
    ww = load_work_window(home)
    orca = orca or OrcaClient(cwd=config["repo_dir"])
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])

    blockers: list[str] = []
    warnings: list[str] = []

    orca_ok = False
    try:
        st = orca.status()
        orca_ok = bool((st.get("runtime") or {}).get("reachable") or st.get("reachable", True))
    except Exception as exc:
        blockers.append(f"orca_unreachable:{exc}")

    gh_ok = False
    try:
        gh.auth_status()
        gh_ok = True
    except Exception as exc:
        blockers.append(f"github_auth_failed:{exc}")

    automations_report: dict[str, Any] = {}
    if orca_ok:
        try:
            live_by_id = {a["id"]: a for a in orca.automations_list() if isinstance(a, dict) and a.get("id")}
        except Exception as exc:
            live_by_id = {}
            blockers.append(f"automations_list_failed:{exc}")
        for lane, aid in sorted((ledger.get("automations") or {}).items()):
            live = live_by_id.get(aid)
            if not live:
                blockers.append(f"missing_automation:{lane}")
                automations_report[lane] = {"id": aid, "present": False}
            else:
                enabled = live.get("enabled", live.get("status") != "paused")
                automations_report[lane] = {"id": aid, "present": True, "enabled": enabled, "name": live.get("name")}

    # Heartbeat freshness (skip staleness warning if paused by work window).
    win = ww.get("window") or {}
    is_paused = win.get("state") == "paused"
    dispatch_hb = (state.get("heartbeats") or {}).get("dispatch")
    if dispatch_hb and not is_paused:
        try:
            age = (now_utc - parse_utc(dispatch_hb)).total_seconds()
            if age > stale_heartbeat_seconds:
                warnings.append(f"stale_dispatch_heartbeat:{int(age)}s")
        except ValueError:
            warnings.append("malformed_dispatch_heartbeat")
    elif not dispatch_hb and not is_paused:
        warnings.append("awaiting_first_dispatch_heartbeat")

    active_workers = [
        {"issue": int(k), **v["active_worker"]}
        for k, v in (state.get("issues") or {}).items()
        if isinstance(v.get("active_worker"), dict)
    ]

    return {
        "ok": not blockers,
        "checked_at": format_utc(now_utc),
        "repository": config["repository"],
        "branch": config["branch"],
        "scope": config["scope"],
        "orca_ok": orca_ok,
        "github_ok": gh_ok,
        "work_schedule": work_schedule_state(ww.get("schedule"), now=now_utc),
        "work_window": ww.get("window"),
        "automations": automations_report,
        "heartbeats": state.get("heartbeats") or {},
        "active_workers": active_workers,
        "merge_slot": state.get("merge_slot"),
        "blockers": blockers,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect OTW installation health.")
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    res = check_health(Path(args.state_dir).expanduser().resolve())
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
