"""Health inspection for OTW installation: Orca runtime, GitHub access, automations, heartbeats, run hints, and active workers."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from contracts import PAUSE_EXEMPT_LANES, format_utc, parse_utc, sanitize_exception, work_schedule_state
from github_api import GitHubClient
from orca_cli import OrcaClient
from session_cache import api_session, parallel_reads
from state_store import load_config, load_ledger, load_runtime_state
from work_window import load_work_window

RUN_FAILURE_ALERT_THRESHOLD = 2
RUN_HISTORY_LIMIT = 50
TERMINAL_RUN_STATUSES = frozenset({"completed", "succeeded", "success", "failed", "error", "timed_out", "timeout", "canceled", "cancelled"})
COMPLETED_RUN_STATUSES = frozenset({"completed", "succeeded", "success"})
FAILED_RUN_STATUSES = frozenset({"failed", "error", "timed_out", "timeout"})
PENDING_RUN_STATUSES = frozenset({"pending", "queued", "running", "in_progress", "starting"})

_WAIT_DEPLOYMENT_RE = re.compile(r"\bwait_deployment\b", re.IGNORECASE)
_TIP_CHANGED_RE = re.compile(r"\btip_changed\b", re.IGNORECASE)
_ENV_DEPENDENCY_RE = re.compile(
    r"modulenotfounderror|failed to resolve import|cannot find module|no module named"
    r"|node_modules.{0,40}(?:未安装|尚未安装|缺包|missing)"
    r"|\.venv.{0,40}(?:未同步|尚未同步|缺包|missing)"
    r"|(?:缺包|依赖未同步|同步最新依赖)",
    re.IGNORECASE,
)
_PREFLIGHT_FAILED_RE = re.compile(
    r"publisher_check\.py.{0,40}(?:失败|退出码\s*[1-9]|返回码\s*[1-9]|不干净|冲突)"
    r"|工作树(?:不干净|预检失败)",
    re.IGNORECASE,
)
_TEST_GATE_FAILED_RE = re.compile(
    r"testbot gate blocked|testbot_gate\.py.{0,60}(?:失败|退出码\s*[1-9]|blocked)",
    re.IGNORECASE,
)
_WINDOW_STOP_RE = re.compile(
    r"\bmode=drain\b|超出排班时段|命中排班与收口停止条件|非排班时段",
    re.IGNORECASE,
)


def _normalize_run_status(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("succeeded", "success"):
        return "completed"
    if val in ("error", "timeout"):
        return "failed"
    if val == "canceled":
        return "cancelled"
    return val or "unknown"


def _run_timestamp(row: dict[str, Any]) -> datetime | None:
    for key in ("created_at", "createdAt", "started_at", "startedAt", "updated_at", "updatedAt"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            try:
                return parse_utc(val)
            except ValueError:
                continue
    return None


def _completed_timestamp(row: dict[str, Any]) -> tuple[str | None, datetime | None]:
    """Best-effort completion timestamp (falling back to created_at for legacy Run records)."""
    for key in ("completed_at", "completedAt", "finished_at", "finishedAt"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            try:
                return val, parse_utc(val)
            except ValueError:
                continue
    for key in ("created_at", "createdAt", "started_at", "startedAt"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            try:
                return val, parse_utc(val)
            except ValueError:
                continue
    return None, None


def _run_id(row: dict[str, Any]) -> str | None:
    for key in ("id", "runId", "run_id"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _run_error(row: dict[str, Any]) -> str | None:
    for key in ("failure_reason", "failureReason", "error", "errorMessage"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    result = row.get("result")
    if isinstance(result, dict):
        for key in ("error", "failure_reason", "message"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _extract_run_output(row: dict[str, Any]) -> str:
    result = row.get("result")
    if isinstance(result, dict):
        for key in ("output", "text", "summary"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                return val
    for key in ("output", "summary", "stdout", "message"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _classify_heartbeat(
    heartbeat: Any,
    completed: list[dict[str, Any]],
    now: datetime,
    stale_after: int,
    *,
    history_truncated: bool = False,
) -> tuple[float | None, str]:
    """Return (age_seconds, state) while preserving strict rule-scoped heartbeat matching."""
    if heartbeat is None or heartbeat == "":
        return None, "missing"
    if not isinstance(heartbeat, str):
        return None, "invalid"
    try:
        stamp = parse_utc(heartbeat)
    except ValueError:
        return None, "invalid"
    if stamp > now:
        return None, "future"
    if completed and not history_truncated:
        # When `completed` comes from an untruncated history, `completed[0]` is the OLDEST known run of this rule:
        # a heartbeat that predates every known run cannot have been written by this rule (e.g. leftover from a
        # recreated automation). When `automations_runs` hit its limit, older runs scrolled off the page, so a
        # heartbeat older than `completed[0]` is treated by age ("stale"/"fresh") rather than misclassified.
        start = _run_timestamp(completed[0])
        if start is not None and stamp < start:
            return None, "unmatched"
    age = (now - stamp).total_seconds()
    return age, ("stale" if age > stale_after else "fresh")


def _classify_completed_run_hint(lane: str, row: Any) -> str | None:
    """Map a completed Run's output to a closed-set safe hint without retaining raw text."""
    if lane not in ("test", "scan") or not isinstance(row, dict):
        return None
    output = _extract_run_output(row)
    if not output.strip():
        return None
    if _WAIT_DEPLOYMENT_RE.search(output):
        return "wait_deployment"
    if _TIP_CHANGED_RE.search(output):
        return "tip_changed"
    if _ENV_DEPENDENCY_RE.search(output):
        return "env_dependency_missing"
    if _PREFLIGHT_FAILED_RE.search(output):
        return "preflight_failed"
    if _TEST_GATE_FAILED_RE.search(output):
        return "test_gate_failed"
    if _WINDOW_STOP_RE.search(output):
        return "window_stopped"
    return None


def _recent_root_blocker_hint(
    lane: str,
    completed: list[dict[str, Any]],
    now: datetime,
    stale_after: int,
) -> dict[str, str] | None:
    """Look back over recent completed runs when the latest run only waited on deploy/tip drift."""
    if lane not in ("test", "scan") or len(completed) < 2:
        return None
    window = 2 * stale_after
    for row in reversed(completed[:-1][-4:]):
        _, ts = _completed_timestamp(row)
        if ts is not None and not (0 <= (now - ts).total_seconds() <= window):
            continue
        hint = _classify_completed_run_hint(lane, row)
        if hint in ("env_dependency_missing", "preflight_failed", "test_gate_failed"):
            return {"hint": hint, "run_id": _run_id(row) or ""}
    return None


def _lane_stale_after(lane: str, default_dispatch_stale: int) -> int:
    """Per-lane staleness threshold = 2 x trigger interval + slack (see wizard `_automation_specs` triggers)."""
    if lane == "dispatch":
        return int(default_dispatch_stale)
    return {
        "qa": 15300,  # every 2h: 2 x 7200 + 15 min slack
        "scan": 176400,  # daily: 2 x 86400 + 1h slack
        "test": 176400,  # daily: 2 x 86400 + 1h slack
        "general_patrol": 43200,  # every 4h: 3 x 14400 (12h, aligned with MTW 85f902c)
        "general_daily": 90000,
        "general_quality": 90000,
        "general_weekly": 608400,
    }.get(lane, 5400)


def _sort_runs_chronologically(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    valid = [r for r in rows if isinstance(r, dict)]
    if len(valid) <= 1:
        return valid
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return sorted(valid, key=lambda r: _run_timestamp(r) or epoch)


def check_health(
    home: Path,
    *,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
    stale_heartbeat_seconds: int = 1800,
    check_rules: bool = True,
    check_github: bool = True,
) -> dict[str, Any]:
    config = load_config(home)
    ledger = load_ledger(home)
    state = load_runtime_state(home, config["scope"])
    ww = load_work_window(home)
    orca = orca or OrcaClient(cwd=config["repo_dir"])
    gh = gh or (GitHubClient(config["repository"], cwd=config["repo_dir"]) if check_github else None)

    blockers: list[str] = []
    warnings: list[str] = []
    probe_errors: dict[str, str] = {}

    def _probe(fn):
        try:
            return (True, fn())
        except Exception as exc:
            return (False, exc)

    recorded_automations = dict(ledger.get("automations") or {})
    run_histories: dict[str, list[dict[str, Any]]] = {}

    with api_session():
        probe_jobs: dict[str, Any] = {
            "orca_status": lambda: _probe(orca.status),
            "automations": lambda: _probe(orca.automations_list),
        }
        if check_github and gh is not None:
            probe_jobs["gh_auth"] = lambda: _probe(gh.auth_status)
        probes = parallel_reads(probe_jobs)

        orca_ok = False
        st_ok, st_val = probes["orca_status"]
        if st_ok:
            orca_ok = bool((st_val.get("runtime") or {}).get("reachable") or st_val.get("reachable", True))
        else:
            # Blocker codes carry no volatile exception text (they feed alert fingerprints / chat cards).
            blockers.append("orca_unreachable")
            probe_errors["orca_unreachable"] = sanitize_exception(st_val)

        gh_ok = True
        if "gh_auth" in probes:
            gh_ok, gh_val = probes["gh_auth"]
            if not gh_ok:
                blockers.append("github_auth_failed")
                probe_errors["github_auth_failed"] = sanitize_exception(gh_val)

        live_by_id: dict[str, dict[str, Any]] = {}
        if orca_ok:
            auto_ok, auto_val = probes["automations"]
            if auto_ok:
                live_by_id = {a["id"]: a for a in auto_val if isinstance(a, dict) and a.get("id")}
            else:
                blockers.append("automations_list_failed")
                probe_errors["automations_list_failed"] = sanitize_exception(auto_val)

        if check_rules and orca_ok and hasattr(orca, "automations_runs"):
            run_jobs: dict[str, Any] = {}
            for lane, aid in sorted(recorded_automations.items()):
                if lane == "watchdog":
                    continue
                live = live_by_id.get(aid)
                if live and live.get("enabled", live.get("status") != "paused"):
                    run_jobs[lane] = lambda _aid=aid: _probe(lambda: orca.automations_runs(_aid, limit=RUN_HISTORY_LIMIT))
            if run_jobs:
                fetched_runs = parallel_reads(run_jobs)
                for lane, (ok_r, val_r) in fetched_runs.items():
                    if ok_r and isinstance(val_r, list):
                        run_histories[lane] = val_r

    # Sample clock after snapshot and history reads so fresh heartbeats are never misclassified as future.
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)

    automations_report: dict[str, Any] = {}
    if orca_ok:
        for lane, aid in sorted(recorded_automations.items()):
            live = live_by_id.get(aid)
            if not live:
                blockers.append(f"missing_automation:{lane}")
                automations_report[lane] = {"id": aid, "present": False}
            else:
                enabled = live.get("enabled", live.get("status") != "paused")
                automations_report[lane] = {"id": aid, "present": True, "enabled": enabled, "name": live.get("name")}

    win = ww.get("window") or {}
    is_paused = win.get("state") == "paused"
    heartbeats = state.get("heartbeats") or {}
    lanes_report: dict[str, dict[str, Any]] = {}
    # After an automatic/manual resume the stored heartbeats are stale by construction; give each lane one
    # `stale_after` window (counted from `resumed_at`) to produce a fresh heartbeat before flagging it.
    resumed_at: datetime | None = None
    raw_resumed = state.get("resumed_at")
    if isinstance(raw_resumed, str) and raw_resumed.strip():
        try:
            resumed_at = parse_utc(raw_resumed)
        except ValueError:
            resumed_at = None

    if check_rules:
        lanes_to_inspect = sorted(
            {lane for lane in recorded_automations if lane != "watchdog"}
            | ({"dispatch"} if "dispatch" in heartbeats or not recorded_automations else set())
        )
        for lane in lanes_to_inspect:
            auto_info = automations_report.get(lane) or {}
            enabled = auto_info.get("enabled", True) if auto_info.get("present", True) else False
            raw_rows = run_histories.get(lane, [])
            history_truncated = len(raw_rows) >= RUN_HISTORY_LIMIT
            rows = _sort_runs_chronologically(raw_rows)
            latest = rows[-1] if rows else None
            latest_status = _normalize_run_status(latest.get("status")) if latest else None
            pending = sum(1 for r in rows if _normalize_run_status(r.get("status")) in PENDING_RUN_STATUSES)
            terminal = [r for r in rows if _normalize_run_status(r.get("status")) in TERMINAL_RUN_STATUSES]
            completed = [r for r in terminal if _normalize_run_status(r.get("status")) in COMPLETED_RUN_STATUSES]
            settled = terminal[-1] if terminal else None
            settled_status = _normalize_run_status(settled.get("status")) if settled else None

            consecutive_failures = 0
            for row in reversed(terminal):
                if _normalize_run_status(row.get("status")) in FAILED_RUN_STATUSES:
                    consecutive_failures += 1
                else:
                    break

            stale_after = _lane_stale_after(lane, stale_heartbeat_seconds)
            hb = heartbeats.get(lane)
            age, hb_state = _classify_heartbeat(
                hb, completed, now_utc, stale_after, history_truncated=history_truncated
            )

            latest_completed_at: str | None = None
            latest_completed_run_id: str | None = None
            latest_completed_age: float | None = None
            if completed:
                latest_completed_run_id = _run_id(completed[-1])
                latest_completed_at, completed_dt = _completed_timestamp(completed[-1])
                if completed_dt is not None:
                    latest_completed_age = (now_utc - completed_dt).total_seconds()

            latest_completed_hint = _classify_completed_run_hint(lane, completed[-1]) if completed else None
            recent_blocker_hint = (
                _recent_root_blocker_hint(lane, completed, now_utc, stale_after)
                if latest_completed_hint in ("wait_deployment", "tip_changed")
                else None
            )

            lane_summary: dict[str, Any] = {
                "status": "active" if enabled else "paused",
                "runs": len(rows),
                "pending_or_running": pending,
                "latest_status": latest_status,
                "latest_error": _run_error(settled) if settled and settled_status in FAILED_RUN_STATUSES else None,
                "latest_terminal_status": settled_status,
                "consecutive_failures": consecutive_failures,
                "latest_run_id": _run_id(latest) if latest else None,
                "heartbeat": hb,
                "heartbeat_age_seconds": age,
                "heartbeat_state": hb_state,
                "stale_after_seconds": stale_after,
                "latest_completed_at": latest_completed_at,
                "latest_completed_run_id": latest_completed_run_id,
                "latest_completed_age_seconds": latest_completed_age,
            }
            if latest_completed_hint is not None:
                lane_summary["latest_completed_hint"] = latest_completed_hint
            if recent_blocker_hint is not None:
                lane_summary["recent_blocker_hint"] = recent_blocker_hint
            lanes_report[lane] = lane_summary

            lane_active = enabled and (not is_paused or lane in PAUSE_EXEMPT_LANES)
            if not lane_active:
                continue

            if consecutive_failures >= RUN_FAILURE_ALERT_THRESHOLD:
                blockers.append(f"latest_run_failed:{lane}")

            in_resume_grace = resumed_at is not None and now_utc < resumed_at + timedelta(seconds=stale_after)
            if lane == "dispatch":
                if hb_state == "stale" and in_resume_grace:
                    warnings.append("dispatch_heartbeat_grace_after_resume")
                elif hb_state in ("stale", "invalid", "future", "unmatched") or (hb_state == "missing" and bool(completed)):
                    blockers.append("missing_or_stale_heartbeat:dispatch")
                    if hb_state == "stale" and age is not None:
                        warnings.append(f"stale_dispatch_heartbeat:{int(age)}s")
                    elif hb_state == "invalid":
                        warnings.append("malformed_dispatch_heartbeat")
                elif hb_state == "missing":
                    warnings.append("awaiting_first_dispatch_heartbeat")
            else:
                # Only dispatch has an in-tree heartbeat writer (dispatcher.py). A *missing* heartbeat is therefore
                # never a blocker for qa/scan/test/general_*; a heartbeat that someone did record is still checked.
                if lane in heartbeats and hb_state in ("stale", "invalid", "future", "unmatched"):
                    if hb_state == "stale" and in_resume_grace:
                        pass
                    else:
                        blockers.append(f"missing_or_stale_heartbeat:{lane}")
                if latest_completed_hint in ("env_dependency_missing", "preflight_failed", "test_gate_failed"):
                    warnings.append(f"lane_run_hint:{lane}:{latest_completed_hint}")

    active_workers = [
        {"issue": int(k), **v["active_worker"]}
        for k, v in (state.get("issues") or {}).items()
        if isinstance(v.get("active_worker"), dict)
    ]
    if isinstance(state.get("test_baseline_blocked"), dict):
        warnings.append("testbot_baseline_blocked")

    result: dict[str, Any] = {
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
        "lanes": lanes_report,
        "heartbeats": heartbeats,
        "active_workers": active_workers,
        "merge_slot": state.get("merge_slot"),
        "blockers": blockers,
        "warnings": warnings,
    }
    if probe_errors:
        result["probe_errors"] = probe_errors
    if not check_rules:
        result["rules_delegated_to"] = "watchdog"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect OTW installation health.")
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    res = check_health(Path(args.state_dir).expanduser().resolve())
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
