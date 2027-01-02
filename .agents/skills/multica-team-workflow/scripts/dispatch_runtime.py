"""Read batching, local scheduling, worker handoff helpers and completion hints for installed MTW releases."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import execution_registry
import qa_paths
import work_handoff
from issue_workspace import workspace_names
from multica_api import is_real_cli, is_transient_transport_error, parallel_reads, uncached_reads
from native_contract import (
    CATALOG_LABEL,
    CONTROL_HOLDS,
    EXPLORE_LABELS,
    HUMAN_ACTION_CODES,
    INTAKE_STAGE,
    ISSUE_PRIORITY_RANK,
    TESTCASE_LABEL,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_KEY,
    active_claim_run,
    effective_issue_priority_rank,
    issue_labels,
    issue_meta,
    matches_control,
    needs_claim_history,
    normalize_issue_priority,
    parse_candidate,
    parse_json_str,
    ticket_actions,
    valid_sha,
    work_schedule_summary,
    work_window_summary,
)
from native_autopilots import TERMINAL, DEV_INTERVAL_MINUTES, dev_prompt, qa_handoff_prompt

_QA_ACTION_CODES = ("environment", "model", "art", "identity", "billing", "decision", "access", "scope")
_COMMON_OUTCOMES = ("retry", "human", "quota", "provider_limit")
_QA_OUTCOMES = (
    "done", "intake", "wait_account", "wait_fixture", "wait_guard", "wait_benefit",
    "awaiting_deploy", *_COMMON_OUTCOMES,
)
SUBMIT_OUTCOMES: dict[str, tuple[str, ...]] = {
    **{role: (success, "fail", *_COMMON_OUTCOMES) for role, success in work_handoff.PUBLISH_OUTCOMES.items()},
    "review": ("approved", "reject", "outdated", *_COMMON_OUTCOMES),
    "qa": _QA_OUTCOMES,
    "issue": ("done", *_COMMON_OUTCOMES),
}
SUBMIT_OUTCOMES["testcase"] += ("intake",)
SCHEDULE_DUE_SECONDS = 25
RECHECK_SKEW_SECONDS = 1.0


def _recheck_path(home, lane):
    from installation_lock import lock_root

    target = (Path(home).resolve() / (lane + "-pass"))
    identity = hashlib.sha256(os.path.normcase(str(target)).encode()).hexdigest()
    path = lock_root() / (identity + ".recheck")
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("Redirected dispatch recheck marker")
    return path


def _request_recheck(home, lane, now, issue_id=None, ticket=None):
    if not home:
        return False
    try:
        path = _recheck_path(home, lane)
        payload = json.dumps(
            dict(at=float(now.timestamp()), wall=time.time(), issue=issue_id, ticket=ticket),
            separators=(",", ":"),
        )
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            f.write(payload)
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except (OSError, ValueError):
        return False


def _consume_recheck(home, lane, since_ts, since_wall):
    if not home:
        return False
    try:
        path = _recheck_path(home, lane)
        if not path.is_file():
            return False
        raw = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
        if not isinstance(raw, dict):
            return False
        at = raw.get("at")
        wall = raw.get("wall")
        fresh_clock = isinstance(at, (int, float)) and at >= since_ts - RECHECK_SKEW_SECONDS
        fresh_wall = isinstance(wall, (int, float)) and wall >= since_wall - RECHECK_SKEW_SECONDS
        return bool(fresh_clock or fresh_wall)
    except (OSError, ValueError, TypeError):
        return False


def _merge_notifications(target, extra):
    if not isinstance(target, dict) or not isinstance(extra, dict):
        return
    for key in ("sent", "skipped_dedupe", "failed", "dry_run"):
        if isinstance(extra.get(key), int):
            target[key] = int(target.get(key, 0)) + extra[key]
    if isinstance(extra.get("events"), list):
        target.setdefault("events", []).extend(extra["events"])


def _merge_reports(first, second, dispatcher):
    merged = dict(first)
    for key in ("scanned", "dispatched", "handoffs", "closed", "writes", "eligible", "preflight_blocked", "unconsumed_handoffs"):
        if key in first or key in second:
            merged[key] = int(first.get(key, 0)) + int(second.get(key, 0))
    for key in ("waiting", "blocked", "exit_reason", "drain", "deployment_wait", "idle_exploration"):
        if key in second:
            merged[key] = second[key]
    if isinstance(first.get("actions"), list) and isinstance(second.get("actions"), list):
        merged["actions"] = [*first["actions"], *second["actions"]]
    if isinstance(second.get("notifications"), dict):
        merged_notif = dict(first.get("notifications") or {})
        if isinstance(merged_notif.get("events"), list):
            merged_notif["events"] = list(merged_notif["events"])
        _merge_notifications(merged_notif, second["notifications"])
        merged["notifications"] = merged_notif
        if isinstance(getattr(dispatcher, "report", None), dict) and isinstance(dispatcher.report.get("notifications"), dict):
            _merge_notifications(dispatcher.report["notifications"], second["notifications"])
    merged["rechecked"] = True
    return merged


def run_exclusive(dispatcher, *, rerun_factory=None):
    """A completion hint and the next scheduled pass can arrive together."""
    from contextlib import ExitStack
    from installation_lock import installation_lock
    with ExitStack() as stack:
        lane = "qa" if dispatcher.mode in ("qa", "qa_handoff") else "dev"
        try:
            stack.enter_context(installation_lock(dispatcher.runtime_home / (lane + "-pass"), lane + " pass"))
        except ValueError as exc:
            if not isinstance(exc.__cause__, OSError):
                raise
            # The running pass may already have scanned the completed ticket.
            # Coalesce competing triggers into its single bounded follow-up.
            if not dispatcher.dry_run:
                _request_recheck(dispatcher.runtime_home, lane, dispatcher.io.now())
            dispatcher.report["exit_reason"] = "pass_already_running"
            return dispatcher.report
        pass_start = dispatcher.io.now().timestamp()
        pass_wall = time.time()
        result = dispatcher.run()
        if (result.get("exit_reason") in (None, "completed")
                and _consume_recheck(dispatcher.runtime_home, lane, pass_start, pass_wall)):
            if rerun_factory is not None:
                follow = rerun_factory()
            else:
                follow = type(dispatcher)(
                    dispatcher.config,
                    mode=dispatcher.mode,
                    io=dispatcher.io,
                    task_id=dispatcher.task_id,
                    dry_run=dispatcher.dry_run,
                    notifier=dispatcher.notifier,
                )
                follow.require_live_trigger = getattr(dispatcher, "require_live_trigger", False)
                follow.claimed_run_id = getattr(dispatcher, "claimed_run_id", None)
                follow.config_home = getattr(dispatcher, "config_home", None)
                follow.runtime_home = dispatcher.runtime_home
                if hasattr(dispatcher, "write_limit"):
                    follow.write_limit = dispatcher.write_limit
            second = follow.run()
            result = _merge_reports(result, second, dispatcher)
        return result


def _paths(item):
    meta = issue_meta(item)
    payload = parse_json_str(meta.get("mtw_candidate_files"))
    if (not isinstance(payload, dict) or not payload.get("candidate")
            or payload["candidate"] != meta.get("mtw_candidate")):
        return set()
    paths = payload.get("files")
    if not isinstance(paths, list) or not all(isinstance(p, str) and p for p in paths):
        return set()
    return set(paths)


OVERLAP_STAGES = {"mtw:review:pending", "mtw:verify:stage-1", "mtw:verify:deliver", "mtw:verify:ci"}


def path_overlap(paths, owners):
    common = paths.intersection(owners)
    if common:
        return sorted({owners[path] for path in common}), len(common)
    return None


_TEXT_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
_TEXT_INDEX = re.compile(rb"^index [0-9a-f]+\.\.[0-9a-f]+ 100(?:644|755)$")


def _text_merge_spans(base, tree, paths, *, cwd=None):
    """Record bounded base-line edits for regular text files only (single batched git diff)."""
    if len(paths) > 32:
        return {}
    valid_paths = [p for p in paths if isinstance(p, str) and p and not any(c in p for c in "\r\n\0")]
    if not valid_paths:
        return {}
    try:
        raw = subprocess.check_output(
            ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.quotePath=false", "diff",
             "--src-prefix=a/", "--dst-prefix=b/", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
             "--unified=0", base, tree, "--", *valid_paths],
            timeout=10, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=cwd,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    # A removed line can itself look like a "--- a/..." header. Bind only
    # the actual diff header, with fixed prefixes and unescaped UTF-8 paths.
    headers = {f"diff --git a/{p} b/{p}".encode("utf-8"): p for p in valid_paths}
    chunks = []
    current_lines = []
    for line in raw.split(b"\n"):
        if line.startswith(b"diff --git "):
            if current_lines:
                chunks.append(current_lines)
            current_lines = [line]
        elif current_lines:
            current_lines.append(line)
    if current_lines:
        chunks.append(current_lines)
    result = {}
    for lines in chunks:
        if (not any(_TEXT_INDEX.fullmatch(line) for line in lines)
                or any(line.startswith((b"new file mode ", b"deleted file mode ", b"old mode ",
                                        b"GIT binary patch", b"Binary files ")) for line in lines)):
            continue
        matched_path = headers.get(lines[0])
        if matched_path is None or matched_path in result:
            continue
        spans = []
        for line in lines:
            if not line.startswith(b"@@ "):
                continue
            match = _TEXT_HUNK.match(line)
            if not match:
                spans = []
                break
            spans.append([int(match[1]), int(match[2]) if match[2] is not None else 1])
            if len(spans) > 64:
                spans = []
                break
        if spans:
            result[matched_path] = spans
    return result


def _review_text_spans(item, path):
    if "mtw:review:pending" not in issue_labels(item):
        return None
    meta = issue_meta(item)
    payload = parse_json_str(meta.get("mtw_candidate_files"))
    candidate = parse_candidate(meta.get("mtw_candidate"))
    if (not isinstance(payload, dict) or not candidate
            or payload.get("candidate") != meta.get("mtw_candidate")
            or not isinstance(payload.get("files"), list)
            or not all(isinstance(p, str) for p in payload["files"])
            or path not in payload["files"]
            or len(set(payload["files"])) != len(payload["files"])):
        return None
    proof = payload.get("text_merge")
    if not isinstance(proof, dict) or proof.get("base") != candidate["base"]:
        return None
    entries = proof.get("spans")
    if isinstance(entries, list) and len(entries) == len(payload["files"]):
        spans = entries[payload["files"].index(path)]
    else:
        spans = entries.get(path) if isinstance(entries, dict) else None
    if (not isinstance(spans, list) or not 0 < len(spans) <= 64
            or any(not isinstance(span, list) or len(span) != 2
                   or any(type(n) is not int or n < 0 or n > 10**9 for n in span)
                   for span in spans)):
        return None
    return candidate["base"], spans


def _review_text_mergeable(item, owner, path):
    left, right = _review_text_spans(item, path), _review_text_spans(owner, path)
    if not left or not right or left[0] != right[0]:
        return False
    # Leave three untouched base lines on both sides of every edit.
    for a_start, a_count in left[1]:
        for b_start, b_count in right[1]:
            if not (a_start + max(a_count, 1) + 2 < b_start - 3
                    or b_start + max(b_count, 1) + 2 < a_start - 3):
                return False
    return True


def candidate_overlap(item, paths, owners):
    """Release only certified independent review edits; retain later-stage locks."""
    conflicts = {}
    for path in paths:
        for owner in owners.get(path, ()):
            if not _review_text_mergeable(item, owner, path):
                conflicts[path] = owner.get("identifier") or owner["id"]
                break
    if conflicts:
        return sorted(set(conflicts.values())), len(conflicts)
    return None


def overlap_map(items, now, *, draining=False):
    """Only earlier/active/higher-priority live candidates can delay a later one. A stale hint cannot lock a queue."""
    owners, blocked = {}, {}
    for item in sorted(
        items,
        key=lambda i: (not i.get("assignee_id"), dispatch_key(i, now, draining=draining), i["id"]),
    ):
        if item.get("status") != "in_review" or item.get("blocked_count"):
            continue
        labels = issue_labels(item)
        if not labels.intersection(OVERLAP_STAGES):
            continue
        paths = _paths(item)
        if not paths:
            continue
        prior = candidate_overlap(item, paths, owners)
        if prior:
            blocked[item["id"]] = prior
            continue
        try:
            age = (now - datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00"))).total_seconds()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if -300 <= age < 1800:
            for path in paths:
                owners.setdefault(path, []).append(item)
    return blocked


PRIORITY_AGING_INTERVAL = timedelta(hours=1)
_STAGE_ORDER = (
    "mtw:verify:ci",
    "mtw:merge:pending",
    "mtw:verify:deliver",
    "mtw:verify:stage-2",
    "mtw:verify:stage-1",
    "mtw:review:pending",
    INTAKE_STAGE,
)
_TYPE_TIEBREAK = (
    ("mtw:type:ci-repair", 0),
    ("mtw:type:catalog", 1),
    ("mtw:type:feature", 2),
    ("mtw:type:bug", 3),
    ("mtw:type:testcase", 4),
    ("mtw:type:optimization", 5),
)


def _intake_priority_rank(item):
    ranks = []
    raw_prio = item.get("priority") if isinstance(item, dict) else None
    if isinstance(raw_prio, str) and raw_prio.strip().lower() in ISSUE_PRIORITY_RANK:
        ranks.append(ISSUE_PRIORITY_RANK[raw_prio.strip().lower()])
    data = parse_json_str(issue_meta(item).get("mtw_intake_requests"))
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        for entry in data["items"]:
            if isinstance(entry, dict) and isinstance(entry.get("priority"), str) and entry["priority"].strip():
                try:
                    resolved = normalize_issue_priority(entry["priority"], kind=entry.get("kind"))
                except ValueError:
                    continue
                if resolved in ISSUE_PRIORITY_RANK:
                    ranks.append(ISSUE_PRIORITY_RANK[resolved])
    return min(ranks) if ranks else effective_issue_priority_rank(item)


def priority(item):
    labels = issue_labels(item)
    stage_rank = len(_STAGE_ORDER)
    for index, name in enumerate(_STAGE_ORDER):
        if name in labels:
            stage_rank = index
            break
    prio_rank = _intake_priority_rank(item) if stage_rank == _STAGE_ORDER.index(INTAKE_STAGE) else effective_issue_priority_rank(item)
    type_rank = len(_TYPE_TIEBREAK)
    for name, rank in _TYPE_TIEBREAK:
        if name in labels:
            type_rank = rank
            break
    return (stage_rank, prio_rank, type_rank)


def dispatch_key(item, now, *, draining=False, qa_rank=None):
    """Order a queue at one clock instant without changing the issue's native priority."""
    stage, rank, kind = priority(item)
    if qa_rank is not None:
        rank = qa_rank

    # Edits must not reset an unstarted ticket. After a handoff, don't count
    # the previous worker's execution time as time waiting for the next slot.
    created = _parse_iso(item.get("created_at"))
    queued = created
    meta = item.get("metadata")
    if stage < len(_STAGE_ORDER) or (isinstance(meta, dict) and meta.get("mtw_ticket")):
        updated = _parse_iso(item.get("updated_at"))
        if updated and (not created or updated > created):
            queued = updated
    steps = max(0, (now - queued) // PRIORITY_AGING_INTERVAL) if queued else 0
    rank = max(ISSUE_PRIORITY_RANK["urgent"], rank - steps)
    if draining:
        rank = min(rank, ISSUE_PRIORITY_RANK["high"])

    # At the ceiling even a stream of higher-weight types must yield to older work.
    fifo = draining or steps > 0
    stamp = (queued if fifo else created) or datetime.max.replace(tzinfo=timezone.utc)
    return stage, rank, -1 if fifo else kind, stamp


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _schedule_due(rule_res, now, seconds):
    """Decide whether a scheduled pass is genuinely imminent (<= SCHEDULE_DUE_SECONDS).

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
                    if seconds - elapsed <= SCHEDULE_DUE_SECONDS:
                        return True
                    continue
            if next_run is not None and 0 <= (next_run - now).total_seconds() <= SCHEDULE_DUE_SECONDS:
                return True
        return False
    # Fallback when the CLI response omits trigger metadata.
    return seconds - int(now.timestamp()) % seconds <= SCHEDULE_DUE_SECONDS


def exploration_wake_due(cli, rule, config, now):
    """Recheck the discovered Explorebot binding and keep one dispatch interval between runs."""
    from native_autopilots import dispatch_specs, validate_schedule
    from native_health import run_time

    detail = cli("autopilot", "get", rule["id"])
    live = detail["autopilot"]
    if any(live.get(k) != rule[k] for k in (
            "id", "status", "workspace_id", "project_id", "assignee_id", "description", "execution_mode")):
        return False
    validate_schedule(detail["triggers"], dispatch_specs(config)["qa"])
    interval = timedelta(minutes=DEV_INTERVAL_MINUTES)
    due = _parse_iso(detail["triggers"][0].get("next_run_at"))
    if not due or due <= now + interval:
        return False
    # The full history was checked on entry. Catch a concurrent manual or
    # scheduled run before issuing the hint, including a fast completed one.
    recent = cli("autopilot", "runs", rule["id"], "--limit", "10")["runs"]
    return all(r["autopilot_id"] == rule["id"] and r["status"] in TERMINAL
               and now - run_time(r) >= interval for r in recent)


def _wake_permission(cli, issue, claim, target_agent):
    """Check the CLI's actual principal, not the worker owner or task originator."""
    from provision import can_invoke

    env_agent = os.environ.get("MULTICA_AGENT_ID")
    env_task = os.environ.get("MULTICA_TASK_ID")
    managed = any(os.environ.get(k) for k in (
        "MULTICA_AGENT_ID", "MULTICA_TASK_ID", "MULTICA_RUN_ID", "MULTICA_TASK_ENV_FILE",
    ))
    if managed and (
        env_agent != claim.get("agent")
        or os.environ.get("MULTICA_WORKSPACE_ID", issue["workspace_id"]) != issue["workspace_id"]
    ):
        return "caller_identity_changed"
    reads = {
        "user": lambda: cli("user", "profile", "get"),
        "target": lambda: cli("agent", "get", target_agent),
    }
    if managed:
        reads["tasks"] = lambda: cli("agent", "tasks", env_agent, "--limit", "100")
    fetched = parallel_reads(reads) if is_real_cli(cli) else {k: fn() for k, fn in reads.items()}
    user = fetched["user"]
    caller = user.get("id") if isinstance(user, dict) else None
    if not isinstance(caller, str) or not caller.strip():
        return "caller_unknown"
    if managed:
        _, _, _, _, current_run = verify_worker_claim(
            cli, issue["id"], issue=issue, ticket=claim["ticket"], check_status=False,
            require_result=True, check_role_labels=False,
        )
        rows = fetched["tasks"]
        rows = rows.get("tasks") if isinstance(rows, dict) else rows
        if not isinstance(rows, list):
            return "caller_unknown"
        matches = [row for row in rows if isinstance(row, dict) and row.get("id") == current_run]
        if len(matches) != 1:
            return "caller_identity_changed"
        task = matches[0]
        if (task.get("agent_id") != env_agent or task.get("workspace_id") != issue["workspace_id"]
                or task.get("issue_id") != issue["id"] or task.get("status") != "running"
                or (env_task and env_task != current_run)):
            return "caller_identity_changed"
        if not env_task:
            # Some pooled runners export only a managed-task marker. Bind that
            # session to the live task directory or this issue's registered worktree.
            cwd_resolved = Path.cwd().resolve()
            in_task_dir = bool(task.get("work_dir") and Path(task["work_dir"]).resolve() == cwd_resolved)
            if not os.environ.get("MULTICA_TASK_ENV_FILE"):
                return "caller_unknown"
            if not in_task_dir:
                try:
                    verify_registered_worktree(issue, issue_meta(issue), check_git=False)
                except (OSError, TypeError, ValueError, RuntimeError):
                    return "caller_unknown"
    target = fetched["target"]
    if (not isinstance(target, dict) or target.get("id") != target_agent
            or target.get("workspace_id") != issue["workspace_id"]
            or not isinstance(target.get("owner_id"), str) or not target["owner_id"]
            or target.get("archived_at") or target.get("status") == "archived"):
        return "target_identity_changed"
    if (target.get("permission_mode") or target.get("visibility")) not in ("private", "public_to", "workspace"):
        return "permission_unknown"
    return "allowed" if can_invoke(target, caller) else "invoke_not_granted"


def _defer_wake(home, lane, now, issue, ticket, rule_res, reason, *, operation=None, error=None, trigger=None):
    """Keep the handoff durable without pretending a manual trigger succeeded."""
    if home is None:
        try:
            from runtime_bundle import installed_home
            home = installed_home(__file__)
        except (ImportError, OSError, ValueError):
            home = None
    recheck = _request_recheck(home, lane, now, issue.get("id"), ticket)
    triggers = rule_res.get("triggers") if isinstance(rule_res, dict) else None
    scheduled = (any(isinstance(t, dict) and t.get("kind") == "schedule" and t.get("enabled") is True
                     and isinstance(t.get("cron_expression"), str) and t["cron_expression"].strip()
                     for t in triggers) if isinstance(triggers, list) else None)
    out = dict(status="awaiting_schedule" if scheduled else "unavailable", reason=reason,
               handoff="recorded", recheck_requested=recheck, scheduled=scheduled,
               trigger=trigger or "not_sent")
    if operation:
        out["operation"] = operation
    if error is not None:
        out["error_type"] = type(error).__name__
    return out


def wake_dispatch(cli, issue, claim, now, *, home=None):
    """Only nudge the bound rule with a verified caller. Never retry a result write."""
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
    lane, rule_res, validated_rule = "qa" if qa else "dev", None, False
    operation = "validate_rule"
    try:
        project, scope = issue["project_id"], meta["mtw_native_scope"]
        ctrl = cli("issue", "get", wake["control"])
        cm = ctrl.get("metadata") or {}
        window = work_window_summary(cm.get(WORK_WINDOW_KEY), now=now)
        schedule = work_schedule_summary(cm.get(WORK_SCHEDULE_KEY), now=now)
        allowed_dispatch_agents = {
            a for a in (cm.get("mtw_dispatcher_id"), cm.get("mtw_explore_id")) if isinstance(a, str) and a
        }
        if (not matches_control(ctrl, wake["control"], project, scope)
                or cm.get("mtw_native_scope") != scope or wake.get("agent") not in allowed_dispatch_agents
                or cm.get("mtw_native_activation") in ("paused", "quota_blocked")
                or (window and window["state"] != "armed")
                or (schedule and schedule.get("state") == "invalid")
                or any(cm.get(k) for k in CONTROL_HOLDS)):
            return "held"
        bound_lane = wake.get("lane")
        is_qa_handoff = bound_lane == "qa_handoff" or (bound_lane is None and qa)
        if bound_lane == "dev":
            expected_prompt = dev_prompt(scope)
            lane = "dev"
        elif is_qa_handoff:
            expected_prompt = qa_handoff_prompt(scope)
            lane = "qa"
        else:
            expected_prompt = dev_prompt(scope)
            lane = "dev"
        expected_agent = wake["agent"]
        rule_res = None
        rule = None
        try:
            rule_res = cli("autopilot", "get", wake["rule"])
            rule = rule_res["autopilot"] if isinstance(rule_res, dict) else None
        except (KeyError, RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            if not is_qa_handoff:
                raise
        if is_qa_handoff and (not isinstance(rule, dict) or rule.get("status") != "active"):
            dev_agent = cm.get("mtw_dispatcher_id")
            target_dev_prompt = dev_prompt(scope)
            listed = cli("autopilot", "list", "--project", project)
            ap_rows = listed.get("autopilots", []) if isinstance(listed, dict) else (listed or [])
            dev_matches = [
                row for row in ap_rows
                if isinstance(row, dict)
                and row.get("project_id") == project
                and row.get("workspace_id") == issue["workspace_id"]
                and row.get("status") == "active"
                and row.get("execution_mode") == "run_only"
                and row.get("assignee_id") == dev_agent
                and row.get("description") == target_dev_prompt
            ]
            if len(dev_matches) == 1:
                rule_res = cli("autopilot", "get", dev_matches[0]["id"])
                rule = rule_res["autopilot"]
                expected_prompt = target_dev_prompt
                expected_agent = dev_agent
                lane = "dev"
            elif rule is None:
                return "rule_changed"
        if (not isinstance(rule, dict)
                or (expected_agent == wake["agent"] and expected_prompt != dev_prompt(scope) and rule["id"] != wake["rule"])
                or (not is_qa_handoff and rule["id"] != wake["rule"])
                or rule.get("project_id") != project
                or rule.get("workspace_id") != issue["workspace_id"] or rule["status"] != "active"
                or rule.get("execution_mode") != "run_only" or rule["assignee_id"] != expected_agent
                or rule.get("description") != expected_prompt):
            return "rule_changed"
        validated_rule = True
        if _schedule_due(rule_res, now, seconds):
            return "schedule_due"
        operation = "autopilot.runs"
        recent = cli("autopilot", "runs", rule["id"], "--limit", "10")["runs"]
        for row in recent:
            raw_ts = row.get("triggered_at") or row.get("created_at")
            if not isinstance(raw_ts, str) or not raw_ts:
                return "coalesced"
            if row["autopilot_id"] != rule["id"] or row["status"] not in TERMINAL:
                target_home = home
                if target_home is None:
                    try:
                        from runtime_bundle import installed_home
                        target_home = installed_home(__file__)
                    except (ImportError, OSError, ValueError):
                        target_home = None
                _request_recheck(target_home, lane, now, issue.get("id"), ticket)
                return "coalesced"
        with uncached_reads():
            operation = "authorization"
            permission = _wake_permission(cli, issue, claim, expected_agent)
            operation = "issue.get"
            fresh = cli("issue", "get", issue["id"])
            fm = issue_meta(fresh)
            if (any(fresh.get(k) != issue.get(k) for k in ("id", "workspace_id", "project_id", "assignee_id"))
                    or fm.get("mtw_native_scope") != scope or fm.get("mtw_ticket") != ticket
                    or fm.get("mtw_consumed") == ticket or fm.get("mtw_result") != meta.get("mtw_result")
                    or parse_json_str(fm.get("mtw_native_claim")) != claim):
                return "not_eligible"
            if permission != "allowed":
                return _defer_wake(home, lane, now, issue, ticket, rule_res, permission)
            operation = "autopilot.trigger"
            triggered = cli("autopilot", "trigger", rule["id"])
        run = triggered.get("run", triggered) if isinstance(triggered, dict) else {}
        if isinstance(run, dict) and run.get("status") in ("skipped", "failed", "cancelled", "canceled", "timed_out"):
            out = _defer_wake(home, lane, now, issue, ticket, rule_res, "trigger_rejected", trigger="rejected")
            out["run_id"], out["run_status"] = run.get("id") or triggered.get("run_id"), run["status"]
            return out
        return "requested"
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, AttributeError, subprocess.SubprocessError) as error:
        if validated_rule:
            return _defer_wake(home, lane, now, issue, ticket, rule_res,
                               "trigger_failed" if operation == "autopilot.trigger" else "wake_check_failed",
                               operation=operation, error=error,
                               trigger="failed" if operation == "autopilot.trigger" else "not_sent")
        return dict(status="unavailable", reason="wake_check_failed", handoff="recorded",
                    trigger="not_sent", operation=operation, error_type=type(error).__name__,
                    recheck_requested=False, scheduled=None)


def _set_and_verify_meta(cli, iid, key, value):
    try:
        cli("issue", "metadata", "set", iid, "--key", key, "--type", "string", "--value", value)
    except (RuntimeError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        if (not isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError))
                and not is_transient_transport_error(exc)):
            raise
        # A lost response is not permission to repeat the write or the comment.
        with uncached_reads():
            fresh = cli("issue", "get", iid)
        if fresh.get("id") != iid or issue_meta(fresh).get(key) != value:
            raise
        return fresh
    fresh = cli("issue", "get", iid)
    actual = (fresh.get("metadata") or {}).get(key)
    if fresh.get("id") != iid or actual != value:
        raise ValueError(f"Metadata read-back mismatch for {key}")
    return fresh


_ALL_WORKER_ROLES = frozenset({"dev", "testcase", "scan", "review", "verify", "qa", "issue"})
_ACTIVE_WORKER_ROLES = frozenset({"dev", "testcase", "scan", "review", "qa", "issue"})
_IN_PROGRESS_ROLES = frozenset({"dev", "testcase", "scan", "qa"})
_UNSET = object()


def verify_worker_claim(
    cli, iid, *, ticket=_UNSET, roles=None, agent=None, workspace=None, project=None, scope=None,
    check_status=True, stage=_UNSET, require_result=False, forbid_result=False,
    check_role_labels=True, check_work_types=False, require_testcase_label=False,
    forbid_intake_stage=False, expected_run_id=None, issue=None,
    error_message="Worker ticket, status or ownership mismatch", run_error_message="Worker run changed",
):
    """Unified worker ticket, ownership, role/stage label, env, and active-run verification."""
    allowed_roles = frozenset(roles) if roles is not None else _ALL_WORKER_ROLES
    if not allowed_roles or not allowed_roles.issubset(_ALL_WORKER_ROLES):
        raise ValueError(f"Unsupported worker role: {roles}")
    env_agent = os.environ.get("MULTICA_AGENT_ID")
    if agent is not None and env_agent and env_agent != agent:
        raise ValueError("Worker agent environment mismatch")
    if ticket is not _UNSET and not ticket:
        raise ValueError(error_message)
    if issue is not None:
        item, prefetched_active = issue, None
    else:
        # Ownership can change outside this session between two writes.
        with uncached_reads():
            if cli is getattr(sys.modules.get("multica_api"), "cli", None) and cli is not None:
                pair = parallel_reads({"issue": lambda: cli("issue", "get", iid),
                                       "active": lambda: cli("issue", "runs", iid, "--active")})
                item, prefetched_active = pair["issue"], pair["active"]
            else:
                item, prefetched_active = cli("issue", "get", iid), None
    meta, labels = issue_meta(item), issue_labels(item)
    claim = parse_json_str(meta.get("mtw_native_claim"))
    role = claim.get("role") if isinstance(claim, dict) else None
    resolved_agent = agent if agent is not None else (item.get("assignee_id") if isinstance(item, dict) else None)
    if env_agent and resolved_agent and env_agent != resolved_agent:
        raise ValueError("Worker agent environment mismatch")
    resolved_ticket = meta.get("mtw_ticket") if ticket is _UNSET else ticket
    expected_status = "in_progress" if role in _IN_PROGRESS_ROLES else "in_review"
    if (not isinstance(item, dict) or item.get("id") != iid
            or (workspace is not None and item.get("workspace_id") != workspace)
            or (project is not None and item.get("project_id") != project)
            or (scope is not None and meta.get("mtw_native_scope") != scope)
            or not resolved_agent or item.get("assignee_id") != resolved_agent or item.get("assignee_type") == "member"
            or not isinstance(claim, dict) or claim.get("agent") != resolved_agent or role not in allowed_roles
            or not resolved_ticket or claim.get("ticket") != resolved_ticket
            or meta.get("mtw_ticket") != resolved_ticket or meta.get("mtw_consumed") == resolved_ticket
            or (check_status and item.get("status") != expected_status)
            or (stage is None and claim.get("stage"))
            or (stage not in (_UNSET, None) and claim.get("stage") != stage)
            or bool(item.get("blocked_count")) or bool(labels & {"ai-fix", "mtw:need-human"})
            or (forbid_intake_stage and INTAKE_STAGE in labels)):
        raise ValueError(error_message)
    has_result = str(meta.get("mtw_result") or "").startswith(f"{resolved_ticket}:")
    if (require_result and not has_result) or (forbid_result and has_result):
        raise ValueError(error_message)
    if check_role_labels:
        if role == "review" and "mtw:review:pending" not in labels:
            raise ValueError("Review stage label missing")
        if role == "qa" and not (labels & EXPLORE_LABELS):
            raise ValueError("Explore session label missing")
        if role == "issue" and (not (labels & (EXPLORE_LABELS | {TESTCASE_LABEL})) or INTAKE_STAGE not in labels):
            raise ValueError("Issuebot intake handoff stage label missing")
        if require_testcase_label and role == "testcase" and TESTCASE_LABEL not in labels:
            raise ValueError(error_message)
    if check_work_types:
        work_types = {name for name in labels if name.startswith("mtw:type:")}
        if not ((role == "scan" and work_types == {CATALOG_LABEL})
                or (role == "testcase" and work_types == {TESTCASE_LABEL})
                or (role == "dev" and not (work_types & {CATALOG_LABEL, TESTCASE_LABEL}))):
            raise ValueError(error_message)
    run = None
    if cli is not None:
        active = prefetched_active if prefetched_active is not None else cli("issue", "runs", iid, "--active")
        if (isinstance(active, list) and len(active) == 1 and isinstance(active[0], dict)
                and (active[0].get("issue_id", iid) != iid
                     or (item.get("workspace_id")
                         and active[0].get("workspace_id", item["workspace_id"]) != item["workspace_id"]))):
            raise ValueError(run_error_message)
        if expected_run_id is not None and (not isinstance(active, list) or len(active) != 1
                or not isinstance(active[0], dict) or active[0].get("id") != expected_run_id):
            raise ValueError(run_error_message)
        history = cli("issue", "runs", iid) if needs_claim_history(claim, active) else None
        run = active_claim_run(claim, active, history)
        if not run or (expected_run_id is not None and run != expected_run_id):
            raise ValueError(run_error_message)
    return item, meta, claim, labels, run


def _verify_worker_assignment(cli, iid, ticket, role, agent, *, issue=None):
    if role not in _ACTIVE_WORKER_ROLES:
        raise ValueError(f"Unsupported worker role: {role}")
    item, meta, claim, _, run = verify_worker_claim(cli, iid, ticket=ticket, roles=(role,), agent=agent, issue=issue)
    return item, meta, claim, run


def _git_output(*args):
    cmd = ["git", *(() if args[:1] == ("write-tree",) else ("--no-optional-locks",)), *args]
    for delay in (0.05, 0.15, None):
        try:
            return subprocess.check_output(cmd, timeout=45, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE).decode("utf-8")
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or b"").decode("utf-8", "replace").lower()
            if delay is None or "index.lock" not in err:
                raise
            time.sleep(delay)


def verify_registered_worktree(
    item, meta, *, scope=None, check_git=True, git_fn=None,
    error_message="Invalid Dev worktree for candidate submission",
):
    """Verify cwd matches the ready mtw_issue_workspace record (and optionally branch/common_dir)."""
    ws = parse_json_str(meta.get("mtw_issue_workspace"))
    cwd_resolved = Path.cwd().resolve()
    expected_scope = meta.get("mtw_native_scope") if scope is None else scope
    if (not isinstance(ws, dict) or ws.get("state") != "ready" or ws.get("issue") != item.get("id")
            or ws.get("scope") != expected_scope or not ws.get("path")
            or Path(ws["path"]).resolve() != cwd_resolved
            or cwd_resolved.name != workspace_names(item, ws)["directory"]):
        raise ValueError(error_message)
    if check_git:
        git_out = git_fn or _git_output
        if not ws.get("branch") or not ws.get("common_dir"):
            raise ValueError(error_message)
        identity = parallel_reads({"branch": lambda: git_out("branch", "--show-current").strip(),
                                   "common": lambda: git_out("rev-parse", "--git-common-dir").strip()})
        if (identity["branch"] != ws["branch"] or not identity["common"]
                or Path(identity["common"]).resolve() != Path(ws["common_dir"]).resolve()):
            raise ValueError(error_message)
    return ws, cwd_resolved


def git_changed_paths(left, right, *, git_fn=None, timeout=30, stderr=None):
    """Return NUL-delimited changed file paths between two Git tree-ish objects."""
    args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z", left, right, "--")
    if git_fn is not None:
        raw = git_fn(*args)
    else:
        kwargs = dict(timeout=timeout, stdin=subprocess.DEVNULL)
        if stderr is not None:
            kwargs["stderr"] = stderr
        raw = subprocess.check_output(["git", *args], **kwargs).decode("utf-8")
    return raw.rstrip("\0").split("\0") if raw else []


def snapshot_staged_tree(base, *, expected_tree=None, include_merge=False, include_paths=False, git_fn=None):
    """Verify clean worktree and capture HEAD, staged write-tree, and optional MERGE_HEAD / diff paths."""
    if not valid_sha(base):
        raise ValueError("BASE must be a full commit ID")
    git_out = git_fn or _git_output
    # Keep write-tree (which may update the index) strictly after every read-only probe.
    state = parallel_reads({
        "unstaged": lambda: git_out("diff", "--name-only", "-z"),
        "unmerged": lambda: git_out("ls-files", "-u"),
        "untracked": lambda: git_out("ls-files", "--others", "--exclude-standard", "-z"),
        "head": lambda: git_out("rev-parse", "HEAD").strip(),
    })
    if state["unstaged"] or state["unmerged"] or state["untracked"]:
        raise ValueError("Unstaged, untracked or unmerged paths in worktree")
    head, tree = state["head"], git_out("write-tree").strip()
    if not valid_sha(head) or not valid_sha(tree):
        raise ValueError("Invalid worktree HEAD or TREE")
    if expected_tree and tree != expected_tree:
        raise ValueError("Worktree TREE does not match expected TREE")
    snap = dict(base=base, head=head, tree=tree)
    if include_merge:
        merge_proc = subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                                    capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        merge_sha = merge_proc.stdout.strip()
        if merge_proc.returncode == 1 and not merge_sha:
            snap["merge"] = "-"
        elif merge_proc.returncode == 0 and valid_sha(merge_sha):
            snap["merge"] = merge_sha
        else:
            raise ValueError("Cannot determine worktree MERGE_HEAD")
    if include_paths:
        snap["paths"] = git_changed_paths(base, tree, git_fn=git_out)
    return snap


def _delivery_remote(item, ws, head):
    from native_verify import published_branch_matches

    branch = workspace_names(item, ws)["remote"]
    ref = "refs/heads/" + branch
    output = _git_output("ls-remote", "--heads", "origin", ref)
    if not output:
        if issue_meta(item).get("mtw_remote") == branch:
            raise ValueError("Previously published delivery branch is missing")
        return "-"
    remote, _, name = output.rstrip("\r\n").partition("\t")
    if name != ref or not valid_sha(remote):
        raise ValueError("Invalid delivery branch response from origin")
    if not published_branch_matches(item, branch, remote):
        raise ValueError("Existing delivery branch does not match this issue's publication")
    try:
        _git_output("merge-base", "--is-ancestor", remote, head)
    except subprocess.CalledProcessError as exc:
        raise ValueError("Cannot confirm delivery branch is contained in candidate HEAD") from exc
    return remote


def _record_dev_candidate(cli, item, meta, ticket, base, expected_tree=None, *, baseline_report=None):
    if not valid_sha(base):
        raise ValueError("BASE must be a full commit ID")
    ws, _ = verify_registered_worktree(item, meta, check_git=True, git_fn=_git_output)
    snap = snapshot_staged_tree(base, expected_tree=expected_tree, include_merge=True, git_fn=_git_output)
    remote = _delivery_remote(item, ws, snap["head"])
    candidate = f"{ticket}:{base}:{snap['head']}:{snap['merge']}:{remote}:{snap['tree']}"
    if baseline_report is not None:
        from baseline_regression import dev_evidence
        from differential import KEY
        # Bind the comparison before exposing this candidate to downstream workers.
        stamp = dev_evidence(baseline_report, item, ticket, parse_candidate(candidate), ws["path"])
        _set_and_verify_meta(cli, item["id"], KEY, stamp)
    fresh = _set_and_verify_meta(cli, item["id"], "mtw_candidate", candidate)
    return candidate, fresh


def worker_preflight(cli, iid, ticket, role, agent, *, status="ready", reasons=None, review_input=None,
                     acceptance_file=None, known_handoff=None, now=None):
    """Verify active Dev/Review claim and atomically record + read back preflight (and review_input)."""
    if status not in ("ready", "blocked"):
        raise ValueError("Invalid preflight status")
    item, meta, claim, run = _verify_worker_assignment(cli, iid, ticket, role, agent)
    if str(meta.get("mtw_result", "")).startswith(ticket + ":") or ticket_actions(meta, ticket):
        raise ValueError("Ticket already reported or waiting for intervention")
    if acceptance_file is not None:
        if role != "dev" or "mtw:type:feature" not in issue_labels(item):
            raise ValueError("--acceptance-file requires a feature Dev preflight")
        plan = _handoff_file(meta, acceptance_file)
        value = work_handoff.preparation(item, ticket, run, plan)
        fresh = _set_and_verify_meta(cli, iid, work_handoff.ACCEPTANCE, value)
        _, meta, bound, _, _ = verify_worker_claim(cli, iid, ticket=ticket, roles=(role,), agent=agent, issue=fresh,
                                                   expected_run_id=run, forbid_result=True)
        if bound != claim:
            raise ValueError("Worker assignment changed during acceptance preparation")
        item = fresh
    if role == "review":
        cand = claim.get("input") if review_input in (None, "", "auto") else review_input
        if not cand or cand != meta.get("mtw_candidate") or cand != claim.get("input"):
            raise ValueError("Review candidate input mismatch")
    observed = execution_registry.preflight(item)
    if observed and execution_registry.can_observe(claim):
        execution_registry.observe(cli, item, claim, observed["capabilities"])
    reasons = list(reasons or [])
    if (role == "dev" and "mtw:type:feature" in issue_labels(item) and not (observed and observed["missing"])
            and work_handoff.prepared(item) is None):
        status = "blocked"
        reasons.append("missing_acceptance_preparation")
    if observed and observed["missing"]:
        status = "blocked"
        reasons.extend("execution_environment:" + gap for gap in observed["missing"])
    now = now or datetime.now(timezone.utc)
    payload = json.dumps(
        dict(
            ticket=ticket,
            agent=agent,
            run=run,
            checked_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            status=status,
            reasons=reasons,
            **({"execution_environment": observed} if observed else {}),
        ),
        separators=(",", ":"),
        ensure_ascii=False,
    )
    fresh = _set_and_verify_meta(cli, iid, "mtw_native_preflight", payload)
    result = dict(action="preflight", role=role, ticket=ticket, run=run, status=status)
    if observed:
        result["execution_environment"] = observed
    # The metadata acknowledgement is a fresh issue snapshot. Reuse it to
    # reject a late handoff without issuing another issue get.
    _, current, bound, _, _ = verify_worker_claim(
        cli if role == "review" else None, iid, ticket=ticket, roles=(role,), agent=agent, issue=fresh,
        expected_run_id=run, forbid_result=True)
    if (ticket_actions(current, ticket) or bound.get("input") != claim.get("input")
            or current.get(work_handoff.ACCEPTANCE) != meta.get(work_handoff.ACCEPTANCE)
            or current.get(work_handoff.CHECKLIST) != meta.get(work_handoff.CHECKLIST)
            or bound.get("stage") != claim.get("stage")):
        raise ValueError("Worker assignment changed during preflight")
    result.update(work_handoff.worker_evidence(role, fresh, known=known_handoff))
    if role == "review":
        if cand != current.get("mtw_candidate"):
            raise ValueError("Review candidate input mismatch")
        val = f"{ticket}:{cand}"
        _set_and_verify_meta(cli, iid, "mtw_review_input", val)
        result["review_input"] = val
    return result


def _handoff_file(meta, path):
    body = _read_submit_comment(meta, path)
    if body is None or len(body.encode("utf-8")) > work_handoff.LIMIT:
        raise ValueError("Invalid handoff file size")
    return json.loads(body)


def _read_submit_comment(meta, comment_file):
    if not comment_file:
        return None
    ws_doc = parse_json_str(meta.get("mtw_issue_workspace"))
    ws_path = None
    if isinstance(ws_doc, dict) and ws_doc.get("path"):
        try:
            ws_path = Path(ws_doc["path"]).resolve()
        except (TypeError, OSError):
            ws_path = None

    cpath = Path(comment_file)
    if cpath.is_symlink() or not cpath.is_file():
        raise ValueError("Comment file must be a regular file")
    resolved = cpath.resolve()
    if ws_path and resolved.is_relative_to(ws_path):
        raise ValueError("Comment file must be outside the worktree")
    comment_body = resolved.read_text(encoding="utf-8")
    if not comment_body.strip():
        raise ValueError("Comment file is empty")
    return comment_body


def post_worker_comment(cli, iid, body, claim, attachments=()):
    """Confirm ambiguous writes by exact Run and body. Never send the comment twice."""
    files = [arg for path in attachments for arg in ("--attachment", str(path))]
    if files:
        files.append("--allow-external-file")
    try:
        return cli("issue", "comment", "add", iid, "--content-stdin", *files, stdin=body)
    except (OSError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        if (not isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError))
                and not is_transient_transport_error(exc)):
            raise
        if not isinstance(claim, dict) or not all(claim.get(k) for k in ("agent", "run_id", "ticket", "role")):
            raise
        with uncached_reads():
            rows = cli("issue", "comment", "list", iid, "--roots-only", "--full")
            if isinstance(rows, dict):
                rows = rows.get("comments")
            if not isinstance(rows, list):
                raise
            matches = [c for c in rows if isinstance(c, dict) and c.get("id") and c.get("issue_id") == iid
                       and c.get("author_type") == "agent" and c.get("author_id") == claim["agent"]
                       and c.get("source_task_id") == claim["run_id"] and not c.get("parent_id")
                       and c.get("revision") == 1 and not c.get("deleted_at") and not c.get("content_truncated")
                       and isinstance(c.get("content"), str)
                       and c["content"].replace("\r\n", "\n") == body.replace("\r\n", "\n")]
            if len(matches) != 1:
                raise
            verify_worker_claim(cli, iid, ticket=claim["ticket"], roles=(claim["role"],), agent=claim["agent"],
                                expected_run_id=claim["run_id"], forbid_result=True)
            return matches[0]


def _post_submit_comment(cli, iid, meta, marker, body, run, attachments=()):
    if body is not None and meta.get("mtw_submit_comment") != marker:
        claim = parse_json_str(meta["mtw_native_claim"])
        post_worker_comment(cli, iid, body, dict(claim, run_id=run), attachments)
        return _set_and_verify_meta(cli, iid, "mtw_submit_comment", marker)


def _submit_qa_done(cli, iid, ticket, agent, comment_file):
    from intake_handoff import parse_intake_requests

    marker = f"{ticket}:done"

    def verify(issue=None, expected_run=None):
        item, meta, claim, _, run = verify_worker_claim(
            cli, iid, ticket=ticket, roles=("qa",), agent=agent, issue=issue,
            expected_run_id=expected_run, check_status=False, stage=None, forbid_intake_stage=True,
        )
        if claim.get("state") != "assigned" or item.get("status") not in ("in_progress", "done"):
            raise ValueError("QA assignment or status changed")
        if ticket_actions(meta, ticket):
            raise ValueError("A pending human request prevents QA closure")
        raw = meta.get("mtw_intake_requests")
        if raw:
            drafts = parse_intake_requests(raw)
            if not drafts or not drafts.get("ticket") or drafts["ticket"] == ticket:
                raise ValueError("Staged intake findings exist or are invalid; cannot close QA session")
        if item["status"] == "done" or str(meta.get("mtw_result", "")).startswith(ticket + ":"):
            if meta.get("mtw_result") != marker or meta.get("mtw_submit_comment") != marker:
                raise ValueError("QA completion does not match the registered report")
        return item, meta, run

    item, meta, run = verify()
    if meta.get("mtw_submit_comment") != marker:
        body = _read_submit_comment(meta, comment_file)
        if not body:
            raise ValueError("QA completion requires --comment-file")
        fresh = _post_submit_comment(cli, iid, meta, marker, body, run)
        item, meta, _ = verify(fresh, run)

    # Reuse each read-back as the ownership and draft check for the next write.
    if meta.get("mtw_result") != marker:
        fresh = _set_and_verify_meta(cli, iid, "mtw_result", marker)
        item, meta, _ = verify(fresh, run)
    if item["status"] != "done":
        cli("issue", "status", iid, "done", "--no-start")
        item, meta, _ = verify(expected_run=run)
        if item["status"] != "done":
            raise ValueError("QA status read-back mismatch")

    consumed = _set_and_verify_meta(cli, iid, "mtw_consumed", ticket)
    meta = issue_meta(consumed)
    if meta.get("mtw_ticket") != ticket or consumed.get("status") != "done":
        raise ValueError("QA ticket or status changed during consumption")
    for stale_key in ("mtw_native_wait", "mtw_native_deploy_wait", "mtw_qa_retry", qa_paths.RESUME_KEY):
        if stale_key in meta:
            try:
                cli("issue", "metadata", "delete", iid, "--key", stale_key)
            except RuntimeError as exc:
                print(f"warning: could not delete stale metadata {stale_key}: {exc}", file=sys.stderr)
    return dict(action="submit", role="qa", ticket=ticket, run=run, outcome="done",
                comment_posted=True, closed=True)


def validate_submission(role: str, outcome: str, *, base=None, expected_tree=None, human_action=None,
                        qa_action=None, qa_retry_reason=None, qa_restart_safe=False, comment_file=None,
                        baseline_report=None, checklist_file=None) -> bool:
    """Validate action-specific arguments before any I/O. Return whether this publishes a candidate."""
    allowed = SUBMIT_OUTCOMES.get(role, ())
    if outcome not in allowed:
        raise ValueError(f"Invalid {role} outcome: {outcome}")
    publishing = work_handoff.PUBLISH_OUTCOMES.get(role) == outcome
    if checklist_file is not None and not publishing and (role, outcome) != ("review", "reject"):
        raise ValueError("--checklist-file requires candidate submission or Review reject")
    if baseline_report is not None and (role != "dev" or outcome != "review" or not comment_file):
        raise ValueError("--baseline-report requires Dev review and --comment-file")
    if human_action is not None and human_action not in HUMAN_ACTION_CODES:
        raise ValueError(f"Invalid human_action code: {human_action}")
    if qa_action is not None and qa_action not in _QA_ACTION_CODES:
        raise ValueError(f"Invalid qa_action code: {qa_action}")
    if human_action is not None and (role == "qa" or outcome != "human"):
        raise ValueError("--human-action requires a non-QA human outcome")
    if qa_action is not None and (role != "qa" or outcome != "human"):
        raise ValueError("--qa-action requires a QA human outcome")
    if qa_retry_reason is not None and ((role, outcome) != ("qa", "retry") or
                                        qa_retry_reason not in qa_paths.RETRY_ACTIONS):
        raise ValueError("Expected a known --qa-retry-reason for QA retry")
    if qa_restart_safe and (role != "qa" or outcome != "retry" or qa_retry_reason not in {"save_read", "story_load"}):
        raise ValueError("--qa-restart-safe requires a QA save_read or story_load retry")
    if publishing and not base:
        raise ValueError(f"--base is required when submitting {role} outcome={outcome}")
    if base is not None and role not in work_handoff.PUBLISH_OUTCOMES:
        raise ValueError("--base requires a candidate-producing role")
    if expected_tree is not None and not base:
        raise ValueError("--expected-tree requires --base")
    if (role, outcome) == ("review", "reject") and not checklist_file:
        raise ValueError("Review reject requires --checklist-file; use the preflight rework_report schema")
    return publishing


def worker_submit(
    cli,
    iid,
    ticket,
    role,
    agent,
    outcome,
    *,
    base=None,
    expected_tree=None,
    human_action=None,
    qa_action=None,
    qa_retry_reason=None,
    qa_restart_safe=False,
    comment_file=None,
    baseline_report=None,
    checklist_file=None,
    now=None,
    home=None,
):
    """Single-command Dev/Review/QA handoff: verify ownership, record state, post comment, set result, wake Dispatch."""
    publishing = validate_submission(
        role, outcome, base=base, expected_tree=expected_tree, human_action=human_action, qa_action=qa_action,
        qa_retry_reason=qa_retry_reason, qa_restart_safe=qa_restart_safe, comment_file=comment_file,
        baseline_report=baseline_report, checklist_file=checklist_file,
    )
    if role == "qa" and outcome == "done":
        return _submit_qa_done(cli, iid, ticket, agent, comment_file)

    item, meta, claim, run = _verify_worker_assignment(cli, iid, ticket, role, agent)
    if str(meta.get("mtw_result", "")).startswith(ticket + ":"):
        raise ValueError("Ticket result already reported")
    existing = ticket_actions(meta, ticket)
    action = qa_action or human_action
    if existing and (outcome != "human" or (action and
            existing != {"mtw_qa_action" if role == "qa" else "mtw_human_action": f"{ticket}:{action}"})):
        raise ValueError("Current ticket already has a human request")
    if outcome == "intake":
        from intake_handoff import parse_intake_requests
        staged_reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
        if not staged_reqs or staged_reqs.get("ticket") != ticket:
            raise ValueError(
                "Outcome 'intake' requires staged findings in mtw_intake_requests for this ticket; run intake_handoff.py stage first"
            )
    now = now or datetime.now(timezone.utc)
    if outcome == "human" and not existing and human_action in (None, "environment") and qa_action in (None, "environment"):
        observed_env = execution_registry.preflight(item)
        if observed_env and observed_env.get("missing"):
            if execution_registry.can_observe(claim):
                execution_registry.observe(cli, item, claim, observed_env["capabilities"])
            pf_payload = json.dumps(
                dict(
                    ticket=ticket,
                    agent=agent,
                    run=run,
                    checked_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    status="blocked",
                    reasons=["execution_environment:" + gap for gap in observed_env["missing"]],
                    execution_environment=observed_env,
                ),
                separators=(",", ":"),
                ensure_ascii=False,
            )
            item = _set_and_verify_meta(cli, iid, "mtw_native_preflight", pf_payload)
            meta = issue_meta(item)
            outcome = "retry"
            human_action = None
            qa_action = None
            action = None

    comment_body = _read_submit_comment(meta, comment_file)
    checklist_value = None
    checklist_payload = _handoff_file(meta, checklist_file) if checklist_file else None
    if publishing:
        work_handoff.require_ready(item)
        work_handoff.validate_resolution(item, checklist_payload, ticket)
    if role == "review" and outcome == "reject":
        if checklist_payload is None:
            raise ValueError("Review reject requires --checklist-file; use the preflight rework_report schema")
        if claim.get("input") != meta.get("mtw_candidate"):
            raise ValueError("Review candidate changed before rejection")
        checklist_value = work_handoff.update(item, checklist_payload, ticket, claim["input"])
    candidate_val = None
    reviewed_val = None
    attachments = []
    if role in work_handoff.PUBLISH_OUTCOMES:
        if base:
            candidate_val, recorded = _record_dev_candidate(cli, item, meta, ticket, base, expected_tree,
                                                            baseline_report=baseline_report)
            if checklist_payload is not None:
                if issue_meta(recorded).get(work_handoff.CHECKLIST) != meta.get(work_handoff.CHECKLIST):
                    raise ValueError("Findings changed during candidate submission")
                checklist_value = work_handoff.update(item, checklist_payload, ticket, candidate_val, resolving=True)
            if role == "dev" and outcome == "review" and comment_body is not None:
                comment_body = _attach_candidate_patch(candidate_val, comment_body, attachments)
    elif role == "review" and outcome == "approved":
        work_handoff.require_resolved(item)
        expected_input = f"{ticket}:{claim.get('input')}"
        if (not claim.get("input") or meta.get("mtw_candidate") != claim.get("input")
                or meta.get("mtw_review_input") != expected_input):
            raise ValueError("Review input or candidate changed before approval")
        reviewed_val = expected_input
        _set_and_verify_meta(cli, iid, "mtw_reviewed", reviewed_val)
    elif role == "qa":
        if outcome == "awaiting_deploy":
            _set_and_verify_meta(cli, iid, "mtw_native_wait", "deploy")
        if qa_action:
            _set_and_verify_meta(cli, iid, "mtw_qa_action", f"{ticket}:{qa_action}")
        if outcome == "retry" and comment_body:
            import qa_read_health
            reads = qa_read_health.report(run)
            if reads:
                comment_body += "\n\n受管读取统计（本轮浏览器和最近日志）\n" + json.dumps(reads, sort_keys=True)
                safe = bool(qa_restart_safe and qa_paths.portable_reason(item) == qa_retry_reason
                            and qa_read_health.restart_failure(reads, qa_retry_reason))
                _set_and_verify_meta(cli, iid, "mtw_qa_reads", json.dumps(
                    dict(ticket=ticket, run=run, safe=safe, release=Path(__file__).resolve().parents[1].name, **reads), separators=(",", ":")))
        if qa_retry_reason:
            # An observation is not a human decision and must not change automatic repair eligibility.
            _set_and_verify_meta(cli, iid, "mtw_qa_retry_reason", f"{ticket}:{qa_retry_reason}")

    if human_action:
        _set_and_verify_meta(cli, iid, "mtw_human_action", f"{ticket}:{human_action}")

    if checklist_value is not None:
        fresh = _set_and_verify_meta(cli, iid, work_handoff.CHECKLIST, checklist_value)
        verify_worker_claim(cli, iid, ticket=ticket, roles=(role,), agent=agent, issue=fresh,
                            expected_run_id=run, forbid_result=True)
    result_val = f"{ticket}:{outcome}"
    try:
        fresh = _post_submit_comment(cli, iid, meta, result_val, comment_body, run, attachments)
    finally:
        for att_path in attachments:
            try:
                att_dir = Path(att_path).parent
                if att_dir.name.startswith("candidate-patch-") and att_dir.is_dir():
                    import shutil
                    shutil.rmtree(att_dir, ignore_errors=True)
            except OSError:
                pass

    # Bind both sides of the result write to the original Run. A platform
    # retry can inherit the ticket while this process is still exiting.
    _, current, bound, _, _ = verify_worker_claim(cli, iid, ticket=ticket, roles=(role,), agent=agent, issue=fresh,
                                                 expected_run_id=run, forbid_result=True)
    expected_actions = ({"mtw_qa_action" if role == "qa" else "mtw_human_action": f"{ticket}:{action}"}
                        if action else existing)
    if ticket_actions(current, ticket) != expected_actions:
        raise ValueError("Human request changed during submission")
    if (bound.get("stage") != claim.get("stage") or bound.get("input") != claim.get("input")
            or (role == "review" and current.get("mtw_candidate") != claim.get("input"))
            or ((publishing or role == "review") and current.get(work_handoff.CHECKLIST) !=
                (checklist_value if checklist_value is not None else meta.get(work_handoff.CHECKLIST)))
            or (role == "dev" and outcome == "review" and current.get(work_handoff.ACCEPTANCE) != meta.get(work_handoff.ACCEPTANCE))
            or (candidate_val and current.get("mtw_candidate") != candidate_val)
            or (reviewed_val and (current.get("mtw_candidate") != bound["input"]
                                  or current.get("mtw_review_input") != reviewed_val
                                  or current.get("mtw_reviewed") != reviewed_val))):
        raise ValueError("Candidate or stage changed during submission")
    reported = _set_and_verify_meta(cli, iid, "mtw_result", result_val)
    item, meta, claim, labels, _ = verify_worker_claim(
        cli, iid, ticket=ticket, roles=(role,), agent=agent, issue=reported,
        expected_run_id=run, require_result=True)
    done = _wake_reported(cli, item, meta, claim, labels, now, home)
    out = dict(
        action="submit",
        role=role,
        ticket=ticket,
        run=run,
        outcome=outcome,
        comment_posted=comment_body is not None,
        files=done["files"],
        wake=done["wake"],
    )
    if candidate_val is not None:
        out["candidate"] = candidate_val
    if reviewed_val is not None:
        out["reviewed"] = reviewed_val
    return out


def _attach_candidate_patch(candidate_val, comment_body, attachments):
    """Add a portable BASE..TREE patch to the Dev handoff so another node can continue after a stop."""
    import candidate_patch
    parsed = parse_candidate(candidate_val)
    if not parsed or not parsed.get("tree"):
        return comment_body
    info, reason = candidate_patch.best_effort(parsed["base"], parsed["tree"], os.getcwd())
    if info is None:
        # Only a refusal the author can act on is worth a line; environment noise must not alter the comment.
        if reason in ("secret_like", "env_file", "too_large", "too_many_files"):
            comment_body += f"\n\n候选补丁未导出（{reason}）。"
        return comment_body
    attachments.append(info["path"])
    return comment_body + "\n" + candidate_patch.describe(info)


def record_candidate_files(cli, item, meta, claim, ticket):
    iid = item["id"]
    candidate = meta["mtw_candidate"]
    parsed = parse_candidate(candidate)
    if not parsed or parsed["dev_ticket"] != ticket or not parsed["tree"]:
        raise ValueError("Invalid candidate workspace")
    verify_registered_worktree(item, meta, check_git=False, error_message="Invalid candidate workspace")
    paths = sorted(set(git_changed_paths(parsed["base"], parsed["tree"])))
    other_meta = {k: v for k, v in meta.items() if k != "mtw_candidate_files"}
    other_bytes = len(json.dumps(other_meta, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    max_bytes = min(2000, max(0, 5200 - other_bytes))
    payload = dict(candidate=candidate, files=paths)
    value = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    if paths and max_bytes - len(value.encode("utf-8")) >= 120:
        spans = _text_merge_spans(parsed["base"], parsed["tree"], paths)
        if spans:
            indexed = [spans.get(path, []) for path in paths]
            with_proof = json.dumps(dict(payload, text_merge=dict(base=parsed["base"], spans=indexed)),
                                    separators=(",", ":"), ensure_ascii=False)
            if len(with_proof.encode("utf-8")) <= max_bytes:
                value = with_proof
    previous = parse_candidate(claim.get("input"))
    if previous and previous["tree"] and previous["tree"] != parsed["tree"]:
        try:
            delta = git_changed_paths(previous["tree"], parsed["tree"], timeout=15, stderr=subprocess.DEVNULL)
            extended = json.dumps(dict(json.loads(value), rework=delta), separators=(",", ":"), ensure_ascii=False)
            if len(extended.encode()) <= max_bytes:
                value = extended
        except (OSError, UnicodeError, subprocess.SubprocessError):
            pass  # Optional hint. Always retain the complete overlap list.

    count = 0
    if paths and len(value.encode()) <= max_bytes:
        try:
            cli("issue", "metadata", "set", iid, "--key", "mtw_candidate_files", "--type", "string", "--value", value)
            count = len(paths)
        except RuntimeError as exc:
            if "metadata exceeds the 8kb size limit" not in str(exc).lower():
                raise
    return count


def worker_done(cli, iid, ticket, *, now=None, home=None):
    """Wake Dispatch after a worker's ordinary result read-back."""
    item, meta, claim, item_labels, _ = verify_worker_claim(
        cli, iid, ticket=ticket, roles=_ALL_WORKER_ROLES, check_status=False,
        require_result=True, check_role_labels=False, error_message="No active handoff for this ticket",
    )
    return _wake_reported(cli, item, meta, claim, item_labels, now, home)


def _wake_reported(cli, item, meta, claim, item_labels, now, home):
    ticket = claim["ticket"]
    if ((claim["role"] == "qa" and (meta["mtw_result"] == ticket + ":done" or not (item_labels & EXPLORE_LABELS)))
            or (claim["role"] == "issue" and INTAKE_STAGE not in item_labels)):
        raise ValueError("No active handoff for this ticket")
    count = 0
    if claim["role"] in ("dev", "testcase") and meta["mtw_result"] == ticket + ":review":
        count = record_candidate_files(cli, item, meta, claim, ticket)
    return dict(files=count, wake=wake_dispatch(cli, item, claim, now or datetime.now(timezone.utc), home=home))


def parse_worker_args(argv=None):
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--action", choices=("wake", "preflight", "submit"), default="wake")
    parser.add_argument("--role", choices=tuple(SUBMIT_OUTCOMES))
    parser.add_argument("--agent")
    parser.add_argument("--status", choices=("ready", "blocked"))
    parser.add_argument("--reason", action="append", default=[])
    parser.add_argument("--review-input")
    parser.add_argument("--outcome")
    parser.add_argument("--base")
    parser.add_argument("--expected-tree")
    parser.add_argument("--human-action", choices=HUMAN_ACTION_CODES)
    parser.add_argument("--qa-action", choices=_QA_ACTION_CODES)
    parser.add_argument("--qa-retry-reason", choices=qa_paths.RETRY_ACTIONS)
    parser.add_argument("--qa-restart-safe", action="store_true", help="All attempts were read-only, no account state to preserve")
    parser.add_argument("--comment-file")
    parser.add_argument("--acceptance-file", help="Feature acceptance preparation JSON, before development")
    parser.add_argument("--known-handoff", help="Omit unchanged worker_context handoff evidence at preflight")
    parser.add_argument("--checklist-file", help="Shared finding or resolution JSON")
    parser.add_argument("--baseline-report", help="Repeated differential suite results for Dev review")
    args = parser.parse_args(argv)
    if args.action == "preflight" and not (args.role and args.agent):
        parser.error("--role and --agent are required for --action preflight")
    if args.action == "submit" and not (args.role and args.agent and args.outcome):
        parser.error("--role, --agent and --outcome are required for --action submit")
    if args.review_input is not None and args.role != "review":
        parser.error("--review-input requires --role review")
    if args.acceptance_file is not None and args.role != "dev":
        parser.error("--acceptance-file requires --role dev")
    for action, fields in (
        ("submit", ("outcome", "base", "expected_tree", "human_action", "qa_action", "qa_retry_reason",
                    "qa_restart_safe", "comment_file", "checklist_file", "baseline_report")),
        ("preflight", ("acceptance_file", "known_handoff", "review_input", "status", "reason")),
    ):
        if action != args.action:
            for field in fields:
                if getattr(args, field) != parser.get_default(field):
                    parser.error(f"--{field.replace('_', '-')} requires --action {action}")
    if args.action == "preflight":
        args.status = args.status or "ready"
    return args


if __name__ == "__main__":
    import multica_api

    args = parse_worker_args()
    multica_api.workspace_id.set(args.workspace)
    multica_api.profile.set(args.profile)
    with multica_api.api_session():
        if args.action == "wake":
            result = worker_done(multica_api.cli, args.issue, args.ticket)
        elif args.action == "preflight":
            result = worker_preflight(
                multica_api.cli, args.issue, args.ticket, args.role, args.agent,
                status=args.status, reasons=args.reason, review_input=args.review_input, acceptance_file=args.acceptance_file,
                known_handoff=args.known_handoff,
            )
        else:
            result = worker_submit(
                multica_api.cli, args.issue, args.ticket, args.role, args.agent, args.outcome,
                base=args.base, expected_tree=args.expected_tree,
                human_action=args.human_action, qa_action=args.qa_action, comment_file=args.comment_file,
                baseline_report=args.baseline_report, qa_retry_reason=args.qa_retry_reason, qa_restart_safe=args.qa_restart_safe,
                checklist_file=args.checklist_file,
            )
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
