"""Manage OTW recurring work schedules, timed overrides, --drain batch settlement, and auto-pause."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from contracts import (
    LABEL_NEED_HUMAN,
    PAUSE_EXEMPT_LANES,
    TYPE_QA_SESSION,
    WORK_WINDOW_DEFAULT_TIMEZONE,
    build_work_schedule,
    format_utc,
    issue_matches_scope,
    parse_duration_seconds,
    parse_pause_at,
    parse_utc,
    validate_timezone,
    work_schedule_state,
)
from feishu_notify import send_work_window_alert
from finding_intake import intake_allowed
from github_api import GitHubClient
from orca_cli import OrcaClient
from session_cache import api_session, parallel_calls
from state_store import load_config, load_ledger, load_runtime_state, read_json, save_runtime_state, state_lock, write_json

WORK_WINDOW_FILE = "work-window.json"


def default_work_window_doc(schedule: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "version": 1,
        "schedule": schedule if schedule is not None else build_work_schedule("default"),
        "window": None,
        "last_pause_report": None,
    }


def load_work_window(home: Path) -> dict[str, Any]:
    data = read_json(Path(home) / WORK_WINDOW_FILE)
    if isinstance(data, dict):
        return data
    return default_work_window_doc()


def save_work_window(home: Path, doc: dict[str, Any]) -> Path:
    return write_json(Path(home) / WORK_WINDOW_FILE, doc)


def evaluate_drain_progress(
    locked_issues: list[int],
    open_issues: list[dict[str, Any]],
    runtime_state: dict[str, Any],
    *,
    excluded_labels: list[str] | tuple[str, ...] = ("ai-fix",),
) -> dict[str, Any]:
    """Classify locked drain batch issues into active/remaining, completed, and deferred."""
    open_by_num = {int(item["number"]): item for item in open_issues}
    excluded = set(excluded_labels)
    remaining: list[int] = []
    completed: list[int] = []
    deferred: list[dict[str, Any]] = []

    for num in locked_issues:
        issue = open_by_num.get(num)
        if issue is None or issue.get("state") == "CLOSED":
            completed.append(num)
            continue
        labels = set(issue.get("label_names") or [])
        if labels & excluded:
            deferred.append({"issue": num, "reason": "excluded_label"})
            continue
        if LABEL_NEED_HUMAN in labels:
            deferred.append({"issue": num, "reason": "need_human"})
            continue
        rec = (runtime_state.get("issues") or {}).get(str(num)) or {}
        if rec.get("wait_reason") == "merge_manual":
            deferred.append({"issue": num, "reason": "awaiting_manual_merge"})
            continue
        if rec.get("blocked_reason"):
            deferred.append({"issue": num, "reason": str(rec["blocked_reason"])})
            continue
        remaining.append(num)

    return {
        "locked_count": len(locked_issues),
        "remaining": remaining,
        "completed": completed,
        "deferred": deferred,
        "settled": len(remaining) == 0,
    }


def pause_managed_automations(
    home: Path,
    orca: OrcaClient,
    *,
    reason: str,
    runtime_state: dict[str, Any] | None = None,
) -> list[str]:
    """Pause managed pipeline automations while keeping independent report lanes & watchdog intact."""
    ledger = load_ledger(home)
    automations = ledger.get("automations") or {}
    to_pause: list[str] = []
    live_by_id = {row["id"]: row for row in orca.automations_list() if isinstance(row, dict) and row.get("id")}
    for lane, auto_id in sorted(automations.items()):
        if lane in PAUSE_EXEMPT_LANES or not auto_id:
            continue
        live = live_by_id.get(auto_id)
        if not live:
            continue
        if live.get("enabled", True) is False or live.get("status") == "paused":
            continue
        to_pause.append(auto_id)
    if to_pause:
        parallel_calls({
            aid: (lambda _id=aid: orca.automations_edit(_id, enabled=False))
            for aid in to_pause
        })
    paused_ids = to_pause
    with state_lock(home):
        rt = load_runtime_state(home)
        merged_paused = sorted(set(rt.get("paused_automations") or []) | set(paused_ids))
        rt["paused_automations"] = merged_paused
        rt["pause_reason"] = reason
        save_runtime_state(home, rt)
    if isinstance(runtime_state, dict):
        runtime_state["paused_automations"] = sorted(
            set(runtime_state.get("paused_automations") or []) | set(paused_ids)
        )
        runtime_state["pause_reason"] = reason
    return paused_ids


def resume_managed_automations(
    home: Path,
    orca: OrcaClient,
    *,
    resume_all: bool = False,
    now: datetime | None = None,
) -> dict[str, list[str]]:
    ledger = load_ledger(home)
    automations = ledger.get("automations") or {}
    rt = load_runtime_state(home)
    paused_by_window = set(rt.get("paused_automations") or [])
    live_by_id = {row["id"]: row for row in orca.automations_list() if isinstance(row, dict) and row.get("id")}

    to_resume: list[tuple[str, str]] = []
    still_paused_manual: list[str] = []
    for lane, auto_id in sorted(automations.items()):
        if not auto_id or auto_id not in live_by_id:
            continue
        live = live_by_id[auto_id]
        is_paused = live.get("enabled") is False or live.get("status") == "paused"
        if not is_paused:
            continue
        if resume_all or auto_id in paused_by_window:
            to_resume.append((lane, auto_id))
        else:
            still_paused_manual.append(lane)

    if to_resume:
        parallel_calls({
            lane: (lambda _id=aid: orca.automations_edit(_id, enabled=True))
            for lane, aid in to_resume
        })
    resumed = [lane for lane, _ in to_resume]

    with state_lock(home):
        live_rt = load_runtime_state(home)
        live_rt["paused_automations"] = []
        live_rt.pop("pause_reason", None)
        if resumed:
            # Health ignores stale-heartbeat blockers until resumed_at + stale_after (heartbeats are stale by design).
            live_rt["resumed_at"] = format_utc((now or datetime.now(timezone.utc)).astimezone(timezone.utc))
        save_runtime_state(home, live_rt)
    return {"resumed": resumed, "still_paused_manual": still_paused_manual}


def tick_work_window(
    home: Path,
    *,
    open_issues: list[dict[str, Any]],
    runtime_state: dict[str, Any],
    orca: OrcaClient,
    now: datetime | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    """Advance scheduled/timed window into drain and auto-pause once no actionable issues remain."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    doc = load_work_window(home)
    schedule = doc.get("schedule")
    window = doc.get("window")
    sched_state = work_schedule_state(schedule, now=now_utc)

    # Determine if an armed timed window or recurring schedule just expired.
    trigger_drain = False
    trigger_source = None
    if isinstance(window, dict) and window.get("state") == "armed":
        if window.get("mode") in ("run_for", "pause_at"):
            pause_at = parse_utc(window["pause_at"])
            if now_utc >= pause_at:
                trigger_drain = True
                trigger_source = window["mode"]
    elif window is None and sched_state["enabled"] and not sched_state["in_window"]:
        # Outside recurring work hours: enter drain if there are active managed issues, otherwise pause.
        trigger_drain = True
        trigger_source = "schedule"

    if trigger_drain:
        locked = sorted(
            int(i["number"])
            for i in open_issues
            if any(lbl.startswith("otw:type:") for lbl in (i.get("label_names") or []))
            and issue_matches_scope(i, config.get("scope"))
        )
        window = {
            "version": 1,
            "state": "armed",
            "mode": "drain",
            "source": trigger_source,
            "armed_at": format_utc(now_utc),
            "intake_until": (window or {}).get("pause_at") or format_utc(now_utc),
            "locked_issues": locked,
            "timezone": (schedule or {}).get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE,
        }
        doc["window"] = window
        save_work_window(home, doc)
        progress = evaluate_drain_progress(locked, open_issues, runtime_state, excluded_labels=config.get("excluded_labels", ["ai-fix"]))
        if notify and not progress["settled"]:
            next_text = sched_state.get("next_start_utc") or "需手动 --resume"
            send_work_window_alert(
                home,
                kind="work_window_expired_draining",
                repository=config["repository"],
                branch=config["branch"],
                runtime_summary=f"触发方式：{trigger_source}",
                processed_count=len(progress["completed"]),
                pending_issues=[f"#{n}" for n in progress["remaining"]],
                deferred_issues=progress["deferred"],
                next_resume_text=next_text,
                dedupe_key=f"ww:drain:{window['armed_at'][:13]}",
                orca=orca,
            )

    if isinstance(window, dict) and window.get("mode") == "drain" and window.get("state") == "armed":
        locked = list(window.get("locked_issues") or [])
        progress = evaluate_drain_progress(locked, open_issues, runtime_state, excluded_labels=config.get("excluded_labels", ["ai-fix"]))
        if progress["settled"]:
            paused_ids = pause_managed_automations(
                home, orca, reason="work_window_drain_settled", runtime_state=runtime_state
            )
            window["state"] = "paused"
            window["paused_at"] = format_utc(now_utc)
            window["paused_by"] = "drain"
            window["paused_automations"] = paused_ids
            window["deferred"] = progress["deferred"]
            doc["window"] = window
            doc["last_pause_report"] = {
                "paused_at": window["paused_at"],
                "completed": progress["completed"],
                "deferred": progress["deferred"],
                "paused_automations": paused_ids,
            }
            save_work_window(home, doc)
            if notify:
                next_text = sched_state.get("next_start_utc") or "需手动 --resume"
                send_work_window_alert(
                    home,
                    kind="work_window_drain_paused",
                    repository=config["repository"],
                    branch=config["branch"],
                    runtime_summary=f"收尾完成 ({window['armed_at']} -> {window['paused_at']})",
                    processed_count=len(progress["completed"]),
                    pending_issues=[],
                    deferred_issues=progress["deferred"],
                    next_resume_text=next_text,
                    dedupe_key=f"ww:paused:{window['paused_at'][:13]}",
                    orca=orca,
                )
            return {"phase": "paused", "progress": progress, "paused_automations": paused_ids}
        return {"phase": "draining", "progress": progress}

    if isinstance(window, dict) and window.get("state") == "paused":
        return {"phase": "paused", "window": window}

    return {"phase": "active", "schedule": sched_state}


def configure_work_window(
    home: Path,
    *,
    run_for: str | None = None,
    pause_at: str | None = None,
    drain: bool = False,
    pause_now: bool = False,
    clear: bool = False,
    resume: bool = False,
    resume_all: bool = False,
    schedule: str | None = None,
    days: str | None = None,
    timezone_name: str | None = None,
    apply: bool = False,
    now: datetime | None = None,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
) -> dict[str, Any]:
    actions = [
        name for name, flag in (
            ("run_for", run_for is not None),
            ("pause_at", pause_at is not None),
            ("drain", drain),
            ("pause_now", pause_now),
            ("clear", clear),
            ("schedule", schedule is not None or days is not None),
        ) if flag
    ]
    if len(actions) > 1:
        raise ValueError("Specify at most one of --run-for, --pause-at, --drain, --pause-now, --clear, or --schedule/--days")
    resume = resume or resume_all
    if resume and pause_now:
        raise ValueError("--resume cannot be combined with --pause-now")

    tz_name = timezone_name or WORK_WINDOW_DEFAULT_TIMEZONE
    validate_timezone(tz_name)
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)

    config = load_config(home)
    doc = load_work_window(home)
    ledger = load_ledger(home)
    rt = load_runtime_state(home, config["scope"])
    action = actions[0] if actions else ("resume" if resume else "status")

    result: dict[str, Any] = {
        "mode": "apply" if apply else "preview",
        "action": action,
        "upgrade_required": False,
        "current_schedule": work_schedule_state(doc.get("schedule"), now=now_utc),
        "current_window": doc.get("window"),
        "last_pause_report": doc.get("last_pause_report"),
        "warnings": [],
    }

    planned_doc = json.loads(json.dumps(doc))
    if action == "schedule":
        planned_doc["schedule"] = build_work_schedule(
            schedule, days=days, timezone_name=timezone_name, previous=doc.get("schedule")
        )
        result["planned_schedule"] = work_schedule_state(planned_doc["schedule"], now=now_utc)
    elif action == "run_for":
        secs = parse_duration_seconds(run_for or "")
        target = (now_utc + timedelta(seconds=secs)).replace(microsecond=0)
        planned_doc["window"] = {
            "version": 1,
            "state": "armed",
            "mode": "run_for",
            "duration_seconds": secs,
            "armed_at": format_utc(now_utc),
            "pause_at": format_utc(target),
            "timezone": tz_name,
        }
        result["planned_window"] = planned_doc["window"]
    elif action == "pause_at":
        target, tz_out, rolled = parse_pause_at(pause_at or "", now=now_utc, timezone_name=tz_name)
        planned_doc["window"] = {
            "version": 1,
            "state": "armed",
            "mode": "pause_at",
            "armed_at": format_utc(now_utc),
            "pause_at": format_utc(target),
            "timezone": tz_out,
            "rolled_to_next_day": rolled,
        }
        result["planned_window"] = planned_doc["window"]
    elif action == "drain":
        gh_client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
        open_issues = gh_client.list_issues(state="open")
        cur_win = doc.get("window")
        if isinstance(cur_win, dict) and cur_win.get("mode") == "drain" and cur_win.get("state") == "armed":
            locked = list(cur_win.get("locked_issues") or [])
            planned_win = dict(cur_win)
        else:
            locked = sorted(
                int(i["number"])
                for i in open_issues
                if any(lbl.startswith("otw:type:") for lbl in (i.get("label_names") or []))
                and issue_matches_scope(i, config.get("scope"))
            )
            planned_win = {
                "version": 1,
                "state": "armed",
                "mode": "drain",
                "source": "operator",
                "armed_at": format_utc(now_utc),
                "intake_until": format_utc(now_utc),
                "locked_issues": locked,
                "timezone": tz_name,
            }
        progress = evaluate_drain_progress(locked, open_issues, rt, excluded_labels=config.get("excluded_labels", ["ai-fix"]))
        planned_doc["window"] = planned_win
        result["planned_window"] = planned_win
        result["drain"] = progress
    elif action == "pause_now":
        planned_doc["window"] = {
            "version": 1,
            "state": "paused",
            "mode": "pause_now",
            "paused_at": format_utc(now_utc),
            "paused_by": "operator",
            "timezone": tz_name,
        }
        result["planned_window"] = planned_doc["window"]
        result["warnings"].append("--pause-now 属于显式立即暂停，不会在下个工作日自动恢复，恢复需运行 --resume。")
    elif action == "clear":
        planned_doc["window"] = None
        result["planned_window"] = None

    if resume:
        paused_by_win = set(rt.get("paused_automations") or [])
        automations = ledger.get("automations") or {}
        result["would_resume"] = sorted(
            lane for lane, aid in automations.items() if resume_all or aid in paused_by_win
        )
        result["still_paused_manual"] = sorted(
            lane for lane, aid in automations.items() if not resume_all and aid not in paused_by_win and lane not in PAUSE_EXEMPT_LANES
        )

    if apply and action != "status":
        with api_session():
            orca_client = orca or OrcaClient()
            if action == "pause_now":
                paused_ids = pause_managed_automations(home, orca_client, reason="operator_pause_now")
                planned_doc["window"]["paused_automations"] = paused_ids
            save_work_window(home, planned_doc)
            if resume:
                resumed_info = resume_managed_automations(home, orca_client, resume_all=resume_all)
                result["resumed"] = resumed_info["resumed"]
                result["still_paused_manual"] = resumed_info["still_paused_manual"]
                if action == "resume" and isinstance(planned_doc.get("window"), dict) and planned_doc["window"].get("state") == "paused":
                    planned_doc["window"] = None
                    save_work_window(home, planned_doc)
            if action == "drain" and result.get("drain", {}).get("settled"):
                tick = tick_work_window(home, open_issues=[], runtime_state=rt, orca=orca_client, now=now_utc, notify=True)
                result["settled_immediately"] = tick

    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage OTW recurring work schedule and drain windows.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--run-for")
    parser.add_argument("--pause-at")
    parser.add_argument("--drain", action="store_true")
    parser.add_argument("--pause-now", action="store_true")
    parser.add_argument("--clear", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--resume-all", action="store_true")
    parser.add_argument("--schedule", help="HH:MM-HH:MM, default, or off")
    parser.add_argument("--days", help="mon-fri, daily, or comma-separated weekdays")
    parser.add_argument("--timezone", default=None)
    parser.add_argument("--check-intake", action="store_true", help="Precheck: exit 0 if intake/exploration allowed, 1 otherwise")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    home = Path(args.state_dir).expanduser().resolve()
    if args.check_intake:
        allowed, reason = intake_allowed(home)
        print(json.dumps({"allowed": allowed, "reason": reason}, ensure_ascii=False))
        return 0 if allowed else 1
    res = configure_work_window(
        home,
        run_for=args.run_for,
        pause_at=args.pause_at,
        drain=args.drain,
        pause_now=args.pause_now,
        clear=args.clear,
        resume=args.resume,
        resume_all=args.resume_all,
        schedule=args.schedule,
        days=args.days,
        timezone_name=args.timezone,
        apply=args.apply,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
