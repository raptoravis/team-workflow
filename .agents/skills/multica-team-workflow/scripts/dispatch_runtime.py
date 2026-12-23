"""Read batching, local scheduling and completion hints for installed MTW releases."""

import json
import subprocess
from datetime import datetime, timezone

from issue_workspace import workspace_names
from multica_api import parallel_reads as parallel_reads
from native_contract import CONTROL_HOLDS, WORK_SCHEDULE_KEY, WORK_WINDOW_KEY, active_claim_run, matches_control, needs_claim_history, parse_candidate, work_schedule_summary, work_window_summary
from native_autopilots import TERMINAL, DEV_INTERVAL_MINUTES, dev_prompt, qa_prompt, qa_handoff_prompt


def run_exclusive(dispatcher):
    """A completion hint and the next scheduled pass can arrive together."""
    from contextlib import ExitStack
    from installation_lock import installation_lock
    with ExitStack() as stack:
        try:
            lane = "qa" if dispatcher.mode in ("qa", "qa_handoff") else "dev"
            stack.enter_context(installation_lock(dispatcher.runtime_home / (lane + "-pass"), lane + " pass"))
        except ValueError as exc:
            if not isinstance(exc.__cause__, OSError):
                raise
            dispatcher.report["exit_reason"] = "pass_already_running"
            return dispatcher.report
        return dispatcher.run()


def _paths(item):
    meta = item.get("metadata") or {}
    try:
        payload = json.loads(meta.get("mtw_candidate_files", ""))
    except (ValueError, TypeError):
        return set()
    if (not isinstance(payload, dict) or not payload.get("candidate")
            or payload["candidate"] != meta.get("mtw_candidate")):
        return set()
    paths = payload.get("files")
    if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
        return set()
    return set(paths)


def overlap_map(items, now):
    """Only earlier, live candidates can delay a later one. A stale hint cannot lock a queue."""
    owners, blocked = {}, {}
    for item in sorted(items, key=lambda i: (i.get("created_at") or "", i["id"])):
        if item.get("status") != "in_review" or item.get("blocked_count"):
            continue
        labels = {label.get("name") for label in item.get("labels", [])}
        if not labels.intersection({"mtw:review:pending", "mtw:verify:stage-1",
                                    "mtw:verify:deliver", "mtw:verify:ci"}):
            continue
        paths = _paths(item)
        if not paths:
            continue
        prior = {owners[p] for p in paths if p in owners}
        if prior:
            blocked[item["id"]] = (sorted(prior), len(paths.intersection(owners)))
        try:
            age = (now - datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00"))).total_seconds()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if -300 <= age < 1800 and not prior:
            for path in paths:
                owners[path] = item.get("identifier") or item["id"]
    return blocked


def priority(item):
    labels = {label.get("name") for label in item.get("labels", [])}
    for index, name in enumerate(("mtw:verify:ci", "mtw:merge:pending", "mtw:verify:deliver",
                                  "mtw:verify:stage-2", "mtw:verify:stage-1", "mtw:review:pending")):
        if name in labels:
            return index
    return 6


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _schedule_due(rule_res, now, seconds):
    """Decide whether a scheduled pass is genuinely imminent (<= 75s).

    When the platform returns schedule triggers, prefer each enabled trigger's
    real firing cadence (`last_fired_at + seconds`) over nominal wall-clock
    cron boundaries, because platforms with fixed cron phase jitter (e.g. firing
    at :03:33/:08:33 instead of :00/:05) still report nominal `next_run_at`.
    """
    if isinstance(rule_res, dict) and isinstance(rule_res.get("triggers"), list):
        for trig in rule_res["triggers"]:
            if not isinstance(trig, dict) or not trig.get("enabled", True) or trig.get("kind") != "schedule":
                continue
            last_fired = _parse_iso(trig.get("last_fired_at"))
            next_run = _parse_iso(trig.get("next_run_at"))
            if last_fired is not None:
                elapsed = (now - last_fired).total_seconds()
                if 0 <= elapsed < seconds:
                    if seconds - elapsed <= 75:
                        return True
                    continue
            if next_run is not None and 0 <= (next_run - now).total_seconds() <= 75:
                return True
        return False
    # Fallback when the CLI response omits trigger metadata.
    return seconds - int(now.timestamp()) % seconds <= 75


def wake_dispatch(cli, issue, claim, now):
    """Only nudge the already-bound rule. Failure never retries a result write."""
    meta = issue.get("metadata") or {}
    ticket = claim.get("ticket")
    wake = claim.get("dispatch_wake")
    if not wake and claim.get("merge_role") == "verify" and claim.get("autopilot_id"):
        wake = dict(rule=claim["autopilot_id"], agent=claim.get("dispatcher_agent"),
                    control=claim.get("control_issue"))
    if (not isinstance(wake, dict) or not ticket or ticket != meta.get("mtw_ticket")
            or ticket == meta.get("mtw_consumed") or issue.get("assignee_id") != claim.get("agent")
            or not str(meta.get("mtw_result", "")).startswith(ticket + ":")):
        return "not_eligible"
    qa = claim.get("role") == "qa"
    seconds = DEV_INTERVAL_MINUTES * 60
    try:
        project, scope = issue["project_id"], meta["mtw_native_scope"]
        ctrl = cli("issue", "get", wake["control"])
        cm = ctrl.get("metadata") or {}
        window = work_window_summary(cm.get(WORK_WINDOW_KEY), now=now)
        schedule = work_schedule_summary(cm.get(WORK_SCHEDULE_KEY), now=now)
        if (not matches_control(ctrl, wake["control"], project, scope)
                or cm.get("mtw_native_scope") != scope or cm.get("mtw_dispatcher_id") != wake["agent"]
                or cm.get("mtw_native_activation") in ("paused", "quota_blocked")
                or (window and window["state"] != "armed")
                or (schedule and schedule.get("state") == "invalid")
                or any(cm.get(k) for k in CONTROL_HOLDS)):
            return "held"
        rule_res = cli("autopilot", "get", wake["rule"])
        rule = rule_res["autopilot"]
        if (rule["id"] != wake["rule"] or rule.get("project_id") != project
                or rule.get("workspace_id") != issue["workspace_id"] or rule["status"] != "active"
                or rule.get("execution_mode") != "run_only" or rule["assignee_id"] != wake["agent"]
                or rule.get("description") != (qa_handoff_prompt(scope) if qa else dev_prompt(scope))):
            return "rule_changed"
        if _schedule_due(rule_res, now, seconds):
            return "schedule_due"
        recent = cli("autopilot", "runs", rule["id"], "--limit", "10")["runs"]
        for row in recent:
            raw_ts = row.get("triggered_at") or row.get("created_at")
            if not isinstance(raw_ts, str) or not raw_ts:
                return "coalesced"
            if row["autopilot_id"] != rule["id"] or row["status"] not in TERMINAL:
                return "coalesced"
        cli("autopilot", "trigger", rule["id"])
        return "requested"
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, AttributeError, subprocess.SubprocessError):
        return "schedule_fallback"


def worker_done(cli, iid, ticket, *, now=None):
    """Wake Dispatch after a worker's ordinary result read-back."""
    from pathlib import Path
    item = cli("issue", "get", iid)
    meta = item.get("metadata") or {}
    claim = json.loads(meta["mtw_native_claim"])
    if (item.get("id") != iid or not ticket or claim.get("ticket") != ticket
            or meta.get("mtw_ticket") != ticket or ticket == meta.get("mtw_consumed")
            or not str(meta.get("mtw_result", "")).startswith(ticket + ":")
            or item.get("assignee_id") != claim.get("agent") or claim.get("role") not in ("dev", "review", "verify", "qa")
            or (claim.get("role") == "qa" and (meta["mtw_result"] == ticket + ":done"
                or not any(label["name"] == "mtw:type:qa-session" for label in item.get("labels", []))))
            or item.get("blocked_count") or any(label["name"] in ("ai-fix", "mtw:need-human")
                                                for label in item.get("labels", []))):
        raise ValueError("No active handoff for this ticket")
    runs = cli("issue", "runs", iid, "--active")
    history = cli("issue", "runs", iid) if needs_claim_history(claim, runs) else None
    if not active_claim_run(claim, runs, history):
        raise ValueError("Worker run changed")
    count = 0
    if claim["role"] == "dev" and meta["mtw_result"] == ticket + ":review":
        candidate = meta["mtw_candidate"]
        parsed = parse_candidate(candidate)
        ws = json.loads(meta["mtw_issue_workspace"])
        cwd_resolved = Path.cwd().resolve()
        if (not parsed or parsed["dev_ticket"] != ticket or not parsed["tree"]
                or ws["issue"] != iid or ws["state"] != "ready" or ws["scope"] != meta["mtw_native_scope"]
                or Path(ws["path"]).resolve() != cwd_resolved
                or cwd_resolved.name != workspace_names(item, ws)["directory"]):
            raise ValueError("Invalid candidate workspace")
        raw = subprocess.check_output(["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                                       "--name-only", "-z", parsed["base"], parsed["tree"], "--"],
                                      timeout=30, stdin=subprocess.DEVNULL)
        paths = sorted(set(raw.decode("utf-8").rstrip("\0").split("\0"))) if raw else []
        other_meta = {k: v for k, v in meta.items() if k != "mtw_candidate_files"}
        other_bytes = len(json.dumps(other_meta, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        max_bytes = min(2000, max(0, 5200 - other_bytes))
        payload = dict(candidate=candidate, files=paths)
        value = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        previous = parse_candidate(claim.get("input"))
        if previous and previous["tree"] and previous["tree"] != parsed["tree"]:
            try:
                diff = subprocess.check_output(
                    ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                     previous["tree"], parsed["tree"], "--"], timeout=15, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                delta = diff.decode("utf8").rstrip("\0").split("\0") if diff else []
                extended = json.dumps(dict(payload, rework=delta), separators=(",", ":"), ensure_ascii=False)
                if len(extended.encode()) <= max_bytes:
                    value = extended
            except (OSError, UnicodeError, subprocess.SubprocessError):
                pass  # Optional hint. Always retain the complete overlap list.

        if paths and len(value.encode()) <= max_bytes:
            try:
                cli("issue", "metadata", "set", iid, "--key", "mtw_candidate_files", "--type", "string", "--value", value)
                count = len(paths)
            except RuntimeError as exc:
                if "metadata exceeds the 8kb size limit" not in str(exc).lower():
                    raise
    return dict(files=count, wake=wake_dispatch(cli, item, claim, now or datetime.now(timezone.utc)))


if __name__ == "__main__":
    import argparse
    import multica_api

    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--ticket", required=True)
    args = parser.parse_args()
    multica_api.workspace_id.set(args.workspace)
    multica_api.profile.set(args.profile)
    print(json.dumps(worker_done(multica_api.cli, args.issue, args.ticket)))
