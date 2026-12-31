"""Durable, single-use deferrals for an explicitly assigned Issuebot that hit a closed window."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess

import multica_api as api
from general_quality import time_of
from native_contract import (
    BOT_PAUSE_PREFIX,
    CONTROL_HOLDS,
    RUN_TERMINAL,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    issue_labels,
    issue_meta,
    matches_control,
    parse_work_window,
    scope_digest,
    work_schedule_summary,
)
import queue_drain
from resources import save

ERRORS = (KeyError, ValueError, TypeError, AttributeError, RuntimeError, OSError, subprocess.SubprocessError)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def path_for(home, iid):
    path = Path(home) / ("dispatch-intake-wait-" + digest(iid)[:32] + ".json")
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("收单暂缓记录位置异常")
    return path


def snapshot(item):
    return digest(
        [
            item.get(k)
            for k in (
                "workspace_id",
                "project_id",
                "id",
                "identifier",
                "title",
                "creator_id",
                "creator_type",
                "requester_id",
                "status",
                "assignee_type",
                "assignee_id",
            )
        ]
        + [sorted(issue_labels(item))]
    )


def binding(cfg):
    worker = cfg["issuebot_agent"]
    return digest(
        [
            cfg["workspace"],
            cfg["project"],
            cfg["native_scope"],
            cfg["control_issue"],
            cfg["dispatcher_agent"],
            worker["id"],
            worker["runtime_id"],
        ]
    )


def _owner(cfg, row):
    return (
        row.get("assignee_type") == "agent"
        and bool(row.get("assignee_id"))
        and row.get("assignee_id") == (cfg.get("issuebot_agent") or {}).get("id")
        and row.get("status") in ("todo", "backlog")
        and not row.get("blocked_count")
        and not row.get("duplicate_of")
        and not any(k.startswith("mtw_") for k in issue_meta(row))
    )


def _run_matches(cfg, item, run):
    worker = cfg["issuebot_agent"]
    return bool(
        run.get("id")
        and run.get("agent_id") == worker["id"]
        and run.get("kind") == "direct"
        and run.get("runtime_id") == worker["runtime_id"]
        and run.get("issue_id") == item["id"]
        and run.get("workspace_id") == cfg["workspace"]
        and not run.get("autopilot_run_id")
    )


def next_open(cfg, control, now):
    """A verified schedule pause permits a local wait receipt only. Dispatch remains paused."""
    meta = issue_meta(control)
    schedule = work_schedule_summary(meta.get(WORK_SCHEDULE_KEY), now)
    if (
        not matches_control(control, cfg["control_issue"], cfg["project"], cfg["native_scope"])
        or meta.get("mtw_dispatcher_id") != cfg["dispatcher_agent"]
        or meta.get("mtw_native_scope") != cfg["native_scope"]
        or not schedule
        or not schedule.get("enabled")
        or schedule.get("in_window")
        or not schedule.get("next_open_at")
        or not queue_drain.intake_closed(meta, now)
        or meta.get("mtw_native_protection")
        or meta.get("mtw_native_activation") == "quota_blocked"
        or BOT_PAUSE_PREFIX + cfg["issuebot_agent"]["id"] in meta
    ):
        return None
    holds = {key for key in CONTROL_HOLDS if meta.get(key)}
    window = parse_work_window(meta.get(WORK_WINDOW_KEY)) or {}
    if holds or meta.get("mtw_native_activation") == "paused" or window.get("state") == "paused":
        if (
            holds != {"mtw_native_operator_hold"}
            or meta["mtw_native_operator_hold"] != WORK_WINDOW_HOLD_VALUE
            or meta.get("mtw_native_activation") != "paused"
            or window.get("state") != "paused"
            or window.get("origin") != "schedule"
            or window.get("paused_by") != "dispatch"
            or not window.get("paused_autopilot_ids")
            or not window.get("paused_at")
            or time_of(window["paused_at"]) > now
            or window.get("timezone") != schedule.get("timezone")
            or not (
                window.get("mode") == "schedule"
                or window.get("mode") == "drain"
                and window.get("window_mode") == "schedule"
            )
        ):
            return None
    elif window.get("origin") == "manual":
        return None
    until = int(time_of(schedule["next_open_at"]).timestamp())
    return until if now.timestamp() < until <= now.timestamp() + 8 * 86400 else None


def remember(home, cfg, item, run, kind, control, now, *, apply, legacy=False):
    """Record just the original request identity. Never sign or create an issue outside working hours."""
    from external_intake import eligible, KINDS

    if not (
        _owner(cfg, item)
        and kind in KINDS
        and eligible(item, cfg, kind)
        and cfg["native_scope"] == scope_digest(cfg)
        and cfg["issuebot_agent"]["id"] in cfg["issue_origin_agent_ids"]
        and _run_matches(cfg, item, run)
        and run["status"] == ("completed" if legacy else "running")
    ):
        return False
    until = next_open(cfg, control, now)
    if not until:
        return False
    path = path_for(home, item["id"])
    record = dict(
        version=1,
        phase="waiting",
        binding=binding(cfg),
        run=run["id"],
        kind=kind,
        snapshot=snapshot(item),
        description=digest(item["description"]),
        until=until,
        observed=int(now.timestamp()),
        revision=item["revision"] if legacy else None,
    )
    if path.exists():
        old = api.load(path)
        if old.get("run") == run["id"]:
            return old.get("phase") == "waiting" and all(
                old.get(k) == v for k, v in record.items() if k != "observed"
            )
    if apply:
        save(path, record)
        if api.load(path) != record:
            raise ValueError("收单暂缓回读异常")
    return True


def load_wait(home, cfg, item, now):
    if not home or not _owner(cfg, item):
        return None
    path = path_for(home, item["id"])
    if not path.is_file() or path.stat().st_size > 4096:
        return None
    record = api.load(path)
    if (
        record.get("version") != 1
        or record.get("phase") != "waiting"
        or record.get("binding") != binding(cfg)
        or record.get("snapshot") != snapshot(item)
        or (record.get("revision") is not None and record["revision"] != item.get("revision"))
        or not isinstance(record.get("run"), str)
        or not re.fullmatch(r"[a-z0-9-]{1,80}", record["run"])
        or type(record.get("until")) is not int
        or type(record.get("observed")) is not int
        or not record["observed"] <= now.timestamp() < record["until"] + 86400
        or not record["observed"] < record["until"] <= record["observed"] + 8 * 86400
    ):
        return None
    return record


def _history(cfg, item, record, runs):
    if (
        not isinstance(runs, list)
        or not runs
        or len({r["id"] for r in runs}) != len(runs)
        or not all(
            r.get("issue_id") == item["id"]
            and r.get("workspace_id") == cfg["workspace"]
            and r.get("status") in RUN_TERMINAL
            for r in runs
        )
    ):
        return False
    last = max(runs, key=lambda r: time_of(r["created_at"]))
    return (
        _run_matches(cfg, item, last)
        and last["id"] == record["run"]
        and last.get("status") == "completed"
        and bool(last.get("completed_at"))
        and sum(r["created_at"] == last["created_at"] for r in runs) == 1
    )


def pending_waits(home, state, data, now):
    """Index receipts before the bounded Run sample, including requests younger than two hours."""
    cfg = state.get("embedded", {})
    waits = {}
    until = None
    for item in data["issues"]:
        try:
            record = load_wait(home, cfg, item, now)
            if not record or now.timestamp() >= record["until"]:
                continue
            if until is None:
                until = next_open(cfg, data["control"], now)
                if not until:
                    return {}
            if record["until"] == until:
                waits[item["id"]] = record
        except ERRORS:
            continue
    return waits


def planned_waits(home, state, data, now, *, pending=None):
    """Only confirmed, still unstarted direct Runs can explain an automatic wait."""
    cfg = state.get("embedded", {})
    if pending is None:
        pending = pending_waits(home, state, data, now)
    waits = {}
    for item in data["issues"]:
        record = pending.get(item["id"])
        try:
            if record and _history(cfg, item, record, data["runs"].get(item["id"])):
                waits[item["id"]] = record["until"]
        except ERRORS:
            continue
    return waits


def resume(d, item):
    """A duplicate review still belongs to the original Issuebot. Never impersonate it or reassign the issue."""
    from external_intake import eligible, KINDS

    cfg = d.config
    if (
        not d.runtime_home
        or d.mode != "dev"
        or not d.require_live_trigger
        or d.dry_run
        or d._maintenance
        or d._intake_closed()
        or not _owner(cfg, item)
    ):
        return
    iid = item["id"]
    try:
        record = load_wait(d.runtime_home, cfg, item, d.io.now())
        if not record or record["kind"] not in KINDS or d.io.now().timestamp() < record["until"]:
            return
        if not d._pool_status:
            d._inspect_pools()
        worker = d._worker_info("issue", item["assignee_id"])
        if not worker or not d._can_dispatch_worker(worker):
            d.report["waiting"] += 1
            return
        with api.uncached_reads():
            fresh = d._get_issue(iid)
            if (
                not eligible(fresh, cfg, record["kind"])
                or snapshot(fresh) != record["snapshot"]
                or digest(fresh.get("description")) != record["description"]
                or load_wait(d.runtime_home, cfg, fresh, d.io.now()) != record
            ):
                return
            runs = d._issue_runs(iid)
            if not _history(cfg, fresh, record, runs):
                return
            last = next(r for r in runs if r["id"] == record["run"])
            comments = d.io.cli("issue", "comment", "list", iid, "--since", last["created_at"])
            if isinstance(comments, dict):
                comments = comments.get("comments")
            if not isinstance(comments, list) or any(
                c.get("author_type") != "agent"
                or c.get("author_id") != worker["id"]
                or c.get("source_task_id") != record["run"]
                or c.get("deleted_at")
                for c in comments
            ):
                return
            if (
                not d._admit_claim(fresh, worker)
                or d._intake_closed()
                or d._maintenance
                or d._control_meta.get("mtw_native_activation") != "active"
                or BOT_PAUSE_PREFIX + worker["id"] in d._control_meta
                or d._issue_runs(iid, active=True)
                or d._get_issue(iid) != fresh
            ):
                return
            path = path_for(d.runtime_home, iid)
            d._consume_write()
            # Persist the source Run before sending. An ambiguous response
            # never causes the old trigger to be replayed on the next pass.
            save(path, dict(record, phase="requested"))
            worker["reserved"] += 1
            try:
                d.io.cli("issue", "rerun-task", record["run"], "--fresh")
            except ERRORS:
                pass
            new = [r for r in d._issue_runs(iid) if r["id"] not in {old["id"] for old in runs}]
            if len(new) != 1 or not _run_matches(cfg, fresh, new[0]):
                d._block(iid, "external_intake_unconfirmed")
                return
            if api.load(path) == dict(record, phase="requested"):
                save(path, dict(record, phase="started", successor=new[0]["id"]))
            d._note("external_intake_restarted", issue=item["identifier"])
            d.report["dispatched"] += 1
    except ERRORS:
        d._block(iid, "external_intake_read_unavailable")


def register(home, issue, kind, *, apply):
    """Adopt an older closed-window refusal after explicit administrator review."""
    from native import native_state
    from password_gate import require_update_authorization
    from workflow_admin import check_project
    from installation_lock import installation_lock
    from project_rsi import require

    state = native_state(home)
    cfg = state["embedded"]
    api.check_scope(state)
    check_project(api.cli, state, state, state["owner"])
    if apply:
        require_update_authorization(
            home, interactive=False, purpose="general-control", expected_actor=state["owner"]
        )
    with installation_lock(home, "deferred intake"):
        item = api.cli("issue", "get", issue)
        iid = item["id"]
        runs = api.cli("issue", "runs", iid)
        require(
            item["identifier"] == issue
            and len(runs) == 1
            and _run_matches(cfg, item, runs[0])
            and runs[0]["status"] == "completed"
            and runs[0]["completed_at"],
            "原单执行已变化",
        )
        run = runs[0]
        comments = api.cli("issue", "comment", "list", iid, "--since", run["created_at"])
        require(
            isinstance(comments, list)
            and len(comments) == 1
            and comments[0].get("revision") == 1
            and comments[0].get("author_type") == "agent"
            and comments[0].get("author_id") == run["agent_id"]
            and comments[0].get("source_task_id") == run["id"]
            and not comments[0].get("deleted_at")
            and "draining" in comments[0].get("content", "")
            and "draining" in (run.get("result") or {}).get("output", ""),
            "未确认原 Issuebot 的收尾暂缓记录",
        )
        ctrl = api.cli("issue", "get", state["control_issue"])
        require(
            api.cli("issue", "get", iid) == item
            and api.cli("issue", "runs", iid, "--active") == []
            and remember(home, cfg, item, run, kind, ctrl, datetime.now(timezone.utc), apply=apply, legacy=True),
            "收单状态、身份或工作窗口不符",
        )
        print("Recorded" if apply else "Preview", issue, "Issuebot", "next open window")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--issue", required=True)
    parser.add_argument("--kind", choices=("feature", "bug", "opt", "catalog", "testcase"), required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    register(args.state_dir.resolve(), args.issue, args.kind, apply=args.apply)
