"""Read batching, local scheduling, worker handoff helpers and completion hints for installed MTW releases."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from issue_workspace import workspace_names
from multica_api import parallel_reads as parallel_reads
from native_contract import (
    CONTROL_HOLDS,
    EXPLORE_LABELS,
    INTAKE_STAGE,
    ISSUE_PRIORITY_RANK,
    TESTCASE_LABEL,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_KEY,
    active_claim_run,
    effective_issue_priority_rank,
    matches_control,
    needs_claim_history,
    normalize_issue_priority,
    parse_candidate,
    valid_sha,
    work_schedule_summary,
    work_window_summary,
)
from native_autopilots import TERMINAL, DEV_INTERVAL_MINUTES, dev_prompt, qa_prompt, qa_handoff_prompt

_HUMAN_ACTION_CODES = ("access", "decision", "workspace", "environment")
_QA_ACTION_CODES = ("model", "art", "identity", "billing", "decision", "access", "scope")
_DEV_OUTCOMES = ("review", "fail", "retry", "human", "quota", "provider_limit")
_TESTCASE_OUTCOMES = ("review", "intake", "fail", "retry", "human", "quota", "provider_limit")
_SCAN_OUTCOMES = ("verify", "fail", "retry", "human", "quota", "provider_limit")
_REVIEW_OUTCOMES = ("approved", "reject", "outdated", "retry", "human", "quota", "provider_limit")
_QA_OUTCOMES = (
    "done", "intake", "wait_account", "wait_fixture", "wait_guard", "wait_benefit",
    "awaiting_deploy", "retry", "human", "quota", "provider_limit",
)
_ISSUE_OUTCOMES = ("done", "retry", "human", "quota", "provider_limit")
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
    for key in ("waiting", "blocked", "exit_reason", "drain", "deployment_wait"):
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
                follow.runtime_home = dispatcher.runtime_home
                if hasattr(dispatcher, "write_limit"):
                    follow.write_limit = dispatcher.write_limit
            second = follow.run()
            result = _merge_reports(result, second, dispatcher)
        return result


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


OVERLAP_STAGES = {"mtw:review:pending", "mtw:verify:stage-1", "mtw:verify:deliver", "mtw:verify:ci"}


def path_overlap(paths, owners):
    common = paths.intersection(owners)
    if common:
        return sorted({owners[path] for path in common}), len(common)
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
        labels = {label.get("name") for label in item.get("labels", [])}
        if not labels.intersection(OVERLAP_STAGES):
            continue
        paths = _paths(item)
        if not paths:
            continue
        prior = path_overlap(paths, owners)
        if prior:
            blocked[item["id"]] = prior
            continue
        try:
            age = (now - datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00"))).total_seconds()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if -300 <= age < 1800:
            for path in paths:
                owners[path] = item.get("identifier") or item["id"]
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
    meta = item.get("metadata") if isinstance(item, dict) else None
    raw_reqs = meta.get("mtw_intake_requests") if isinstance(meta, dict) else None
    if isinstance(raw_reqs, str) and raw_reqs.strip():
        try:
            data = json.loads(raw_reqs)
        except ValueError:
            data = None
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
    labels = {label.get("name") for label in item.get("labels", []) if isinstance(label, dict)}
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


def wake_dispatch(cli, issue, claim, now, *, home=None):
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
        if _schedule_due(rule_res, now, seconds):
            return "schedule_due"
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
        cli("autopilot", "trigger", rule["id"])
        return "requested"
    except (KeyError, TypeError, ValueError, RuntimeError, OSError, AttributeError, subprocess.SubprocessError):
        return "schedule_fallback"


def _set_and_verify_meta(cli, iid, key, value):
    cli("issue", "metadata", "set", iid, "--key", key, "--type", "string", "--value", value)
    fresh = cli("issue", "get", iid)
    actual = (fresh.get("metadata") or {}).get(key)
    if actual != value:
        raise ValueError(f"Metadata read-back mismatch for {key}")
    return fresh


def _verify_worker_assignment(cli, iid, ticket, role, agent):
    if role not in ("dev", "testcase", "scan", "review", "qa", "issue"):
        raise ValueError(f"Unsupported worker role: {role}")
    env_agent = os.environ.get("MULTICA_AGENT_ID")
    if env_agent and env_agent != agent:
        raise ValueError("Worker agent environment mismatch")
    pair = parallel_reads({
        "issue": lambda: cli("issue", "get", iid),
        "active": lambda: cli("issue", "runs", iid, "--active"),
    })
    item = pair["issue"]
    meta = item.get("metadata") or {}
    claim = json.loads(meta["mtw_native_claim"])
    labels = {label["name"] for label in (item.get("labels") or []) if isinstance(label, dict) and label.get("name")}
    expected_status = "in_progress" if role in ("dev", "testcase", "scan", "qa") else "in_review"
    if (item.get("id") != iid or not ticket or claim.get("ticket") != ticket
            or meta.get("mtw_ticket") != ticket or ticket == meta.get("mtw_consumed")
            or item.get("assignee_id") != agent or claim.get("agent") != agent
            or claim.get("role") != role or item.get("status") != expected_status
            or item.get("blocked_count") or labels.intersection({"ai-fix", "mtw:need-human"})):
        raise ValueError("Worker ticket, status or ownership mismatch")
    if role == "review" and "mtw:review:pending" not in labels:
        raise ValueError("Review stage label missing")
    if role == "qa" and not (labels & EXPLORE_LABELS):
        raise ValueError("Explore session label missing")
    if role == "issue" and (not (labels & (EXPLORE_LABELS | {TESTCASE_LABEL})) or INTAKE_STAGE not in labels):
        raise ValueError("Issuebot intake handoff stage label missing")
    history = cli("issue", "runs", iid) if needs_claim_history(claim, pair["active"]) else None
    run = active_claim_run(claim, pair["active"], history)
    if not run:
        raise ValueError("Worker run changed")
    return item, meta, claim, run


def _git_output(*args):
    return subprocess.check_output(["git", *args], timeout=45, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE).decode("utf-8")


def _dev_worktree_snapshot(item, meta, base, expected_tree=None):
    if not valid_sha(base):
        raise ValueError("BASE must be a full commit ID")
    ws = json.loads(meta["mtw_issue_workspace"])
    cwd_resolved = Path.cwd().resolve()
    if (not isinstance(ws, dict) or ws.get("state") != "ready"
            or ws.get("issue") != item["id"] or ws.get("scope") != meta.get("mtw_native_scope")
            or Path(ws["path"]).resolve() != cwd_resolved
            or cwd_resolved.name != workspace_names(item, ws)["directory"]
            or _git_output("branch", "--show-current").strip() != ws.get("branch")
            or Path(_git_output("rev-parse", "--git-common-dir").strip()).resolve() != Path(ws["common_dir"]).resolve()):
        raise ValueError("Invalid Dev worktree for candidate submission")
    if (_git_output("diff", "--name-only", "-z") or _git_output("ls-files", "-u")
            or _git_output("ls-files", "--others", "--exclude-standard", "-z")):
        raise ValueError("Unstaged, untracked or unmerged paths in worktree")
    head = _git_output("rev-parse", "HEAD").strip()
    merge_proc = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
        capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL,
    )
    merge = merge_proc.stdout.strip() if merge_proc.returncode == 0 and valid_sha(merge_proc.stdout.strip()) else "-"
    tree = _git_output("write-tree").strip()
    if expected_tree and tree != expected_tree:
        raise ValueError("Worktree TREE does not match expected TREE")
    return dict(base=base, head=head, merge=merge, tree=tree, worktree=cwd_resolved)


def worker_preflight(cli, iid, ticket, role, agent, *, status="ready", reasons=None, review_input=None, now=None):
    """Verify active Dev/Review claim and atomically record + read back preflight (and review_input)."""
    if status not in ("ready", "blocked"):
        raise ValueError("Invalid preflight status")
    item, meta, claim, run = _verify_worker_assignment(cli, iid, ticket, role, agent)
    now = now or datetime.now(timezone.utc)
    payload = json.dumps(
        dict(
            ticket=ticket,
            agent=agent,
            checked_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            status=status,
            reasons=list(reasons or []),
        ),
        separators=(",", ":"),
        ensure_ascii=False,
    )
    _set_and_verify_meta(cli, iid, "mtw_native_preflight", payload)
    result = dict(action="preflight", role=role, ticket=ticket, run=run, status=status)
    if role == "review":
        cand = claim.get("input") if review_input in (None, "", "auto") else review_input
        if not cand or cand != meta.get("mtw_candidate") or cand != claim.get("input"):
            raise ValueError("Review candidate input mismatch")
        val = f"{ticket}:{cand}"
        _set_and_verify_meta(cli, iid, "mtw_review_input", val)
        result["review_input"] = val
    return result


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
    comment_file=None,
    now=None,
    home=None,
):
    """Single-command Dev/Review/QA handoff: verify ownership, record state, post comment, set result, wake Dispatch."""
    outcomes_by_role = {
        "dev": _DEV_OUTCOMES,
        "testcase": _TESTCASE_OUTCOMES,
        "scan": _SCAN_OUTCOMES,
        "review": _REVIEW_OUTCOMES,
        "qa": _QA_OUTCOMES,
        "issue": _ISSUE_OUTCOMES,
    }
    allowed = outcomes_by_role.get(role, ())
    if outcome not in allowed:
        raise ValueError(f"Invalid {role} outcome: {outcome}")
    if human_action is not None and human_action not in _HUMAN_ACTION_CODES:
        raise ValueError(f"Invalid human_action code: {human_action}")
    if qa_action is not None and qa_action not in _QA_ACTION_CODES:
        raise ValueError(f"Invalid qa_action code: {qa_action}")
    item, meta, claim, run = _verify_worker_assignment(cli, iid, ticket, role, agent)
    if str(meta.get("mtw_result", "")).startswith(ticket + ":"):
        raise ValueError("Ticket result already reported")
    if role in ("qa", "testcase"):
        from intake_handoff import parse_intake_requests
        staged_reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
        has_staged_for_ticket = bool(staged_reqs and staged_reqs.get("ticket") == ticket)
        if role == "qa" and outcome == "done" and has_staged_for_ticket:
            raise ValueError(
                "Staged intake findings exist for this ticket; use intake_handoff.py handoff (or --outcome intake) instead of --outcome done"
            )
        if outcome == "intake" and not has_staged_for_ticket:
            raise ValueError(
                "Outcome 'intake' requires staged findings in mtw_intake_requests for this ticket; run intake_handoff.py stage first"
            )
    now = now or datetime.now(timezone.utc)

    ws_path = None
    if meta.get("mtw_issue_workspace"):
        try:
            ws_doc = json.loads(meta["mtw_issue_workspace"])
            if isinstance(ws_doc, dict) and ws_doc.get("path"):
                ws_path = Path(ws_doc["path"]).resolve()
        except (ValueError, TypeError, OSError):
            ws_path = None

    comment_body = None
    if comment_file:
        cpath = Path(comment_file)
        if cpath.is_symlink() or not cpath.is_file():
            raise ValueError("Comment file must be a regular file")
        resolved = cpath.resolve()
        if ws_path and resolved.is_relative_to(ws_path):
            raise ValueError("Comment file must be outside the worktree")
        comment_body = resolved.read_text(encoding="utf-8")
        if not comment_body.strip():
            raise ValueError("Comment file is empty")

    candidate_val = None
    reviewed_val = None
    if role in ("dev", "testcase", "scan"):
        needs_base = (outcome == "review" and role in ("dev", "testcase")) or (outcome == "verify" and role == "scan")
        if needs_base and not base:
            raise ValueError(f"--base is required when submitting {role} outcome={outcome}")
        if base:
            snap = _dev_worktree_snapshot(item, meta, base, expected_tree=expected_tree)
            candidate_val = f"{ticket}:{snap['base']}:{snap['head']}:{snap['merge']}:-:{snap['tree']}"
            _set_and_verify_meta(cli, iid, "mtw_candidate", candidate_val)
    elif role == "review" and outcome == "approved":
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

    if human_action:
        _set_and_verify_meta(cli, iid, "mtw_human_action", f"{ticket}:{human_action}")

    comment_posted = False
    if comment_body is not None:
        # A retry after a partial failure must not post the same handoff comment twice.
        comment_marker = f"{ticket}:{outcome}"
        if meta.get("mtw_submit_comment") != comment_marker:
            cli("issue", "comment", "add", iid, "--content-stdin", stdin=comment_body)
            _set_and_verify_meta(cli, iid, "mtw_submit_comment", comment_marker)
        comment_posted = True

    # Re-confirm ownership right before setting terminal result.
    _verify_worker_assignment(cli, iid, ticket, role, agent)
    result_val = f"{ticket}:{outcome}"
    _set_and_verify_meta(cli, iid, "mtw_result", result_val)
    if role == "qa" and outcome == "done":
        _set_and_verify_meta(cli, iid, "mtw_consumed", ticket)
        for stale_key in ("mtw_native_wait", "mtw_native_deploy_wait", "mtw_qa_retry"):
            if stale_key in meta:
                try:
                    cli("issue", "metadata", "delete", iid, "--key", stale_key)
                except RuntimeError as exc:
                    print(f"warning: could not delete stale metadata {stale_key}: {exc}", file=sys.stderr)
        cli("issue", "status", iid, "done")
        return dict(
            action="submit",
            role=role,
            ticket=ticket,
            run=run,
            outcome=outcome,
            comment_posted=comment_posted,
            closed=True,
        )
    done = worker_done(cli, iid, ticket, now=now, home=home)
    out = dict(
        action="submit",
        role=role,
        ticket=ticket,
        run=run,
        outcome=outcome,
        comment_posted=comment_posted,
        files=done["files"],
        wake=done["wake"],
    )
    if candidate_val is not None:
        out["candidate"] = candidate_val
    if reviewed_val is not None:
        out["reviewed"] = reviewed_val
    return out


def record_candidate_files(cli, item, meta, claim, ticket):
    iid = item["id"]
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
    item = cli("issue", "get", iid)
    meta = item.get("metadata") or {}
    claim = json.loads(meta["mtw_native_claim"])
    item_labels = {label["name"] for label in item.get("labels", []) if isinstance(label, dict) and label.get("name")}
    if (item.get("id") != iid or not ticket or claim.get("ticket") != ticket
            or meta.get("mtw_ticket") != ticket or ticket == meta.get("mtw_consumed")
            or not str(meta.get("mtw_result", "")).startswith(ticket + ":")
            or item.get("assignee_id") != claim.get("agent")
            or claim.get("role") not in ("dev", "testcase", "scan", "review", "verify", "qa", "issue")
            or (claim.get("role") == "qa" and (meta["mtw_result"] == ticket + ":done"
                or not (item_labels & EXPLORE_LABELS)))
            or (claim.get("role") == "issue" and INTAKE_STAGE not in item_labels)
            or item.get("blocked_count") or bool(item_labels & {"ai-fix", "mtw:need-human"})):
        raise ValueError("No active handoff for this ticket")
    runs = cli("issue", "runs", iid, "--active")
    history = cli("issue", "runs", iid) if needs_claim_history(claim, runs) else None
    if not active_claim_run(claim, runs, history):
        raise ValueError("Worker run changed")
    count = 0
    if claim["role"] in ("dev", "testcase") and meta["mtw_result"] == ticket + ":review":
        count = record_candidate_files(cli, item, meta, claim, ticket)
    return dict(files=count, wake=wake_dispatch(cli, item, claim, now or datetime.now(timezone.utc), home=home))


if __name__ == "__main__":
    import argparse
    import multica_api

    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--action", choices=("wake", "preflight", "submit"), default="wake")
    parser.add_argument("--role", choices=("dev", "testcase", "scan", "review", "qa", "issue"))
    parser.add_argument("--agent")
    parser.add_argument("--status", choices=("ready", "blocked"), default="ready")
    parser.add_argument("--reason", action="append", default=[])
    parser.add_argument("--review-input")
    parser.add_argument("--outcome")
    parser.add_argument("--base")
    parser.add_argument("--expected-tree")
    parser.add_argument("--human-action", choices=_HUMAN_ACTION_CODES)
    parser.add_argument("--qa-action", choices=_QA_ACTION_CODES)
    parser.add_argument("--comment-file")
    args = parser.parse_args()
    multica_api.workspace_id.set(args.workspace)
    multica_api.profile.set(args.profile)
    if args.action == "wake":
        print(json.dumps(worker_done(multica_api.cli, args.issue, args.ticket), ensure_ascii=False))
    elif args.action == "preflight":
        if not args.role or not args.agent:
            parser.error("--role and --agent are required for --action preflight")
        print(json.dumps(worker_preflight(
            multica_api.cli, args.issue, args.ticket, args.role, args.agent,
            status=args.status, reasons=args.reason, review_input=args.review_input,
        ), ensure_ascii=False))
    else:
        if not args.role or not args.agent or not args.outcome:
            parser.error("--role, --agent and --outcome are required for --action submit")
        print(json.dumps(worker_submit(
            multica_api.cli, args.issue, args.ticket, args.role, args.agent, args.outcome,
            base=args.base, expected_tree=args.expected_tree,
            human_action=args.human_action, qa_action=args.qa_action, comment_file=args.comment_file,
        ), ensure_ascii=False))
