"""Project-local RSI. Reads structured events only. Never executes ticket text."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import re
import subprocess
from statistics import median

import general_control
import dispatch_capacity
import queue_drain
import rsi_queue
import qa_paths
import run_activity
from general_capacity import MARKER, PREFIX
from general_metrics import metering
from general_quality import labels, time_of
from multica_api import is_real_cli, is_transient_transport_error, paginate_issues, parallel_reads, uncached_reads
from native_contract import (
    BOT_PAUSE_PREFIX, CONTROL_HOLDS, CONTROL_LABEL, HUMAN_RECOVERY_KEY, MERGE_SLOT_KEY, RUN_TERMINAL,
    WORK_SCHEDULE_KEY, WORK_WINDOW_KEY, matches_control, parse_candidate, parse_ticket, resolve_claim_run_chain,
    run_retry_parent, scope_digest,
    work_schedule_summary, work_window_summary,
)
from native_health import unresolved_quota_failures
from resources import save

HUMAN = "mtw:need-human"
FIELDS = ("id,identifier,workspace_id,project_id,status,created_at,updated_at,assignee_id,"
          "assignee_type,creator_id,creator_type,requester_id,blocked_count,duplicate_of,labels,metadata,revision")
TRANSIENT = {"agent_error.provider_network", "environment_prepare_failed"}
SENSITIVE = {"mtw_pr", "mtw_remote", "mtw_merged", "mtw_published", "mtw_delivery",
             "mtw_merge_request", "mtw_native_handoff", "mtw_ci_origin", "mtw_human_action",
             "mtw_candidate", "mtw_intake_receipt", "mtw_intake_requests"}
SLOW = 30 * 60
MAX_DETAILS = 20
HISTORY = "project-rsi-history.json"
OPEN_STATUSES = "backlog,todo,in_progress,in_review,blocked"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def obj(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def pool(state):
    return {w["id"]: dict(w, role=role) for role, workers in state["embedded"]["pools"].items()
            for w in workers}


def human_notice(meta):
    if rsi_queue.PENDING in meta:
        return obj(meta.get(rsi_queue.PENDING))
    pending = meta.get("mtw_pending_human_notice")
    if pending is not None:
        return obj(pending)
    saved = obj(meta.get(HUMAN_RECOVERY_KEY))
    return saved if saved.get("ticket") == meta.get("mtw_ticket") else {}


def human_decision(meta):
    # Action markers can survive later tickets after an unblock. Unknown formats fail closed.
    human_action = meta.get("mtw_human_action")
    if human_action:
        if not isinstance(human_action, str):
            return True
        h_ticket, _, h_code = human_action.partition(":")
        if not h_code or not parse_ticket(h_ticket) or h_ticket == meta.get("mtw_ticket"):
            return True
    action = meta.get("mtw_qa_action")
    if not action:
        return False
    if not isinstance(action, str):
        return True
    ticket, _, code = action.partition(":")
    if ticket == meta.get("mtw_ticket") and parse_ticket(ticket) and code == "environment":
        return False
    return not code or not parse_ticket(ticket) or ticket == meta.get("mtw_ticket")


def open_issues(state, api, fields=FIELDS):
    return paginate_issues(api, project=state["project"], statuses=OPEN_STATUSES, fields=fields, strict_page=True)


def control(state, api, now, *, drain_ids=()):
    """Only the initial scan (None) or work bound to this drain batch (automatic or manual) may run after hours."""
    row = api("issue", "get", state["control_issue"])
    meta = row.get("metadata") or {}
    scope = scope_digest(state)
    require(matches_control(row, state["control_issue"], state["project"], scope)
            and row.get("workspace_id") == state["workspace"]
            and meta.get("mtw_native_scope") == scope
            and meta.get("mtw_dispatcher_id") == state["embedded"]["dispatcher_agent"], "CONTROL 身份变化")
    window = work_window_summary(meta.get(WORK_WINDOW_KEY), now=now)
    schedule = work_schedule_summary(meta.get(WORK_SCHEDULE_KEY), now=now)
    if (any(meta.get(k) for k in CONTROL_HOLDS) or queue_drain.CLOSING_KEY in meta or state.get("operator_hold")
            or state.get("pending_registration") or state.get("paused_for_update_ids")
            or meta.get("mtw_native_activation") != "active" or meta.get(MERGE_SLOT_KEY)
            or state.get("activation", {}).get("status") == "quota_blocked"):
        return meta, "暂停、维护、额度保护或合并中"
    if (window and (window["state"] != "armed" or window.get("expired"))
            or schedule and (schedule.get("state") == "invalid"
                             or not window and schedule.get("enabled") and not schedule.get("in_window"))):
        return meta, "非工作时段或正在收尾"
    if window and window.get("mode") == "drain":
        batch = queue_drain.current(meta)
        if (not queue_drain.rsi_open(batch) or not batch["issue_ids"]
                or drain_ids is not None and (not drain_ids or not set(drain_ids).issubset(batch["issue_ids"]))):
            return meta, "非工作时段或正在收尾"
    return meta, None


def dispatch_state(state, api, now):
    detail = api("autopilot", "get", state["autopilot_id"])
    if detail["autopilot"].get("status") == "paused":
        from native_autopilots import rule_specs
        rule = detail["autopilot"]
        spec = rule_specs(state)["dev"]
        require(rule["project_id"] == state["project"] and rule["workspace_id"] == state["workspace"]
                and rule["created_by_id"] == state["owner"] and rule["description"] == spec["prompt"]
                and rule["assignee_id"] == state["embedded"]["dispatcher_agent"]
                and not detail.get("collaborators"), "暂停规则身份不符")
        return "派单规则已暂停", False
    rule, trigger = general_control.bound_rule(state, api, "dev", state["embedded"]["dispatcher_agent"])
    page = api("autopilot", "runs", rule["id"], "--limit", "20")
    rows = page["runs"]
    require(rows and len(rows) == min(20, page["total"])
            and all(r["autopilot_id"] == rule["id"] for r in rows), "派单历史不完整")
    if unresolved_quota_failures(rows):
        return "模型额度不足", False
    remaining = (time_of(trigger["next_run_at"]) - now).total_seconds()
    # Combine all outstanding handoffs into at most one earlier Dispatch pass.
    can_wake = (remaining > 90 and all(r["status"] in general_control.TERMINAL for r in rows)
                and min((now - time_of(r["triggered_at"])).total_seconds() for r in rows) >= 90)
    return None, can_wake


def scoped(row, state):
    return (row.get("workspace_id") == state["workspace"] and row.get("project_id") == state["project"]
            and row["id"] != state["control_issue"] and CONTROL_LABEL not in labels(row)
            and (row.get("metadata") or {}).get("mtw_native_scope") == scope_digest(state)
            and not labels(row).intersection(state.get("excluded_labels", ["ai-fix"])))


def elapsed(start, now):
    return max(0, int((now - time_of(start)).total_seconds()))


def samples(rows, aid, workspace, issue_ids, now):
    """Compare only completed tasks from this project's managed tickets, never other workspaces."""
    result = []
    for r in rows:
        if (r.get("workspace_id") != workspace or r.get("agent_id") != aid
                or r.get("issue_id") not in issue_ids or r.get("status") != "completed"
                or not r.get("completed_at") or not r.get("started_at")):
            continue
        end = time_of(r["completed_at"])
        duration = (end - time_of(r["started_at"])).total_seconds()
        if not (0 < duration and 0 <= (now - end).total_seconds() <= 86400 * 7):
            continue
        _, usage = metering(r)
        tokens = (usage["input_tokens"] + usage["output_tokens"]
                  if "input_tokens" in usage and "output_tokens" in usage else None)
        result.append((end, duration, tokens))
    return sorted(result, key=lambda value: value[0], reverse=True)


def pressure(recent, active, maximum):
    """Only slow down admission after a simultaneous time AND token regression under saturation."""
    measured = [(s, t) for _, s, t in recent if t is not None]
    if maximum < 2 or len(active) < maximum or min(active) < 600 or len(measured) < 8:
        return None
    base = measured[3:13]
    seconds = median(s for s, _ in base)
    tokens = median(t for _, t in base)
    latest = measured[:3]
    if (median(s for s, _ in latest) >= max(900, seconds * 2)
            and median(t for _, t in latest) >= max(60000, tokens * 2)):
        return dict(slots=maximum - 1, seconds=int(seconds), tokens=int(tokens),
                    slow_seconds=int(median(s for s, _ in latest)), slow_tokens=int(median(t for _, t in latest)))
    return None


def assess_change(event, recent):
    """Check three new completions before repeating a concurrency experiment."""
    baseline = event.get("baseline") or {}
    if not baseline:
        return None
    completed = [(s, t) for end, s, t in reversed(recent)
                 if t is not None and end.timestamp() > event["at"]][:3]
    if len(completed) != 3:
        return None
    seconds = int(median(s for s, _ in completed))
    tokens = int(median(t for _, t in completed))
    return dict(seconds=seconds, tokens=tokens,
                improved=seconds < baseline["slow_seconds"] and tokens <= baseline["slow_tokens"])


def repeated_failures(rows, state, worker, seen, start, now):
    """Look only at the first three distinct delegated issues after our temporary reduction."""
    samples = {}
    for row in rows:
        if (row.get("workspace_id") != state["workspace"] or row.get("agent_id") != worker["id"]
                or row.get("runtime_id") != worker["runtime_id"] or row.get("issue_id") not in seen
                or row.get("status") not in ("failed", "timed_out", "completed") or not row.get("id")
                or obj(row.get("attribution")).get("source") != "delegation"):
            continue
        try:
            created = time_of(row["created_at"]).timestamp()
            ended = time_of(row["completed_at"]).timestamp()
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            continue
        if not start < created <= ended <= now:
            continue
        issue = row["issue_id"]
        if issue not in samples or ended < samples[issue][0]:
            samples[issue] = (ended, row["status"] != "completed")
    first = sorted(samples.values())[:3]
    failures = sum(failed for _, failed in first)
    if len(first) == 3 and failures >= 2:
        return dict(improved=False, failures=failures, reason="repeated_failures")
    return None


def inspect_issue(item, runs, now):
    m = item["metadata"]
    data = obj(m.get("mtw_native_claim"))
    retry = obj(m.get("mtw_qa_retry"))
    issue_age = elapsed(item["created_at"], now)
    active = [r for r in runs if r.get("status") not in RUN_TERMINAL]
    duration = max((elapsed(r.get("started_at") or r["created_at"], now) for r in active), default=0)
    report = dict(issue=item["identifier"], minutes=issue_age // 60, run_minutes=duration // 60,
                  runs=len(runs), repeats=max(0, len(runs) - len({r.get("agent_id") for r in runs})))
    if type(item.get("revision")) is int:
        report["revision"] = item["revision"]
    if rsi_queue.held(item):
        reason = str(human_notice(m).get("reason", "")).split(":")[0]
        reason = reason if reason in {"infrastructure_retry_exhausted", "qa_exhausted_wait_guard",
                                      "qa_exhausted_wait_fixture", "qa_resume_exhausted", "ci_origin_now_green",
                                      "worker_reported_human", "qa_reported_human"} else "manual"
        report.update(cause=reason, action="等待 RSI 诊断和复验" if rsi_queue.pending(item) else "保留人工确认")
    elif item.get("blocked_count") or item.get("status") == "blocked":
        report.update(cause="dependency", action="等待依赖")
    elif active:
        report.update(cause="long_run" if duration >= SLOW else "running", action="保留运行，避免重复派发")
    elif (type(retry.get("retry_at")) is int and retry["retry_at"] > now.timestamp()
          and retry.get("ticket") and retry["ticket"] == m.get("mtw_consumed")):
        wait = retry.get("reason")
        report.update(cause=wait if wait in {"wait_account", "wait_fixture", "wait_guard", "wait_benefit"}
                      else "backoff", action="保留退避，避免重复探测")
    elif (runs and data.get("run_id") and data["run_id"] == runs[0].get("id")
          and m.get("mtw_ticket") and m["mtw_ticket"] == data.get("ticket") != m.get("mtw_consumed")
          and item.get("assignee_id") == data.get("agent") == runs[0].get("agent_id")
          and runs[0]["status"] == "completed" and runs[0].get("completed_at")
          and elapsed(runs[0]["completed_at"], now) >= 120
          and str(m.get("mtw_result", "")).startswith(m["mtw_ticket"] + ":")):
        report.update(cause="handoff", action="等待合并唤醒派单")
    elif item.get("assignee_id"):
        settling = bool(runs and runs[0].get("completed_at") and elapsed(runs[0]["completed_at"], now) < 120)
        report.update(cause="settling" if settling else "await_dispatch", action="由调度器核对上次执行")
    else:
        report.update(cause="queue", action="保留原优先级和等待时长")
    # The age of a multi-stage issue says very little about its current queue.
    # Keep the ordinary scheduler and its wakeup active while a recent handoff
    # settles. A changed or unprovable Run must not suppress diagnosis.
    ticket = m.get("mtw_ticket")
    if (report["cause"] in {"queue", "handoff", "await_dispatch"} and runs
            and ticket and ticket == data.get("ticket")
            and data.get("run_id") and runs[0].get("id") == data["run_id"]
            and data.get("agent") and runs[0].get("agent_id") == data["agent"]
            and (not item.get("assignee_id") or (item.get("assignee_id") == data["agent"]
                                                  and item.get("assignee_type") != "member"))
            and runs[0].get("status") in RUN_TERMINAL and runs[0].get("completed_at")
            and (report["cause"] != "queue" or m.get("mtw_consumed") == ticket)):
        age = (now - time_of(runs[0]["completed_at"])).total_seconds()
        if 0 <= age < SLOW:
            report["stage_seconds"] = int(age)
            report["analysis_deferred"] = "recent_handoff"
    return report


def worker_release(agent):
    versions = set(re.findall(r"[/\\]releases[/\\]([0-9a-f]{24})[/\\]", agent["instructions"]))
    return next(iter(versions)) if len(versions) == 1 else None


def silent_codex_start(api, runs, last):
    """Require the exact startup failure and an empty transcript for every platform attempt."""
    by_id = {r["id"]: r for r in runs}
    run = last
    attempt = last.get("attempt")
    if type(attempt) is not int or attempt < 1 or attempt > len(by_id) or len(by_id) != len(runs):
        return False
    for number in range(attempt, 0, -1):
        if not run or run.get("attempt") != number:
            return False
        reason, error = run.get("failure_reason"), run.get("error") or ""
        handshake = reason == "timeout" and re.match(
            r"codex (thread/(?:start|resume)) failed: codex app-server handshake timeout: "
            r"\1 did not respond after \d+(?:m\d+)?s\b", error)
        inactive = reason == "codex_semantic_inactivity" and re.match(
            r"codex app-server no progress timeout after \d+(?:m\d+)?s: "
            r"received turn start but no item, message, tool, turn/completed, or error event\b", error)
        if (not (handshake or inactive) or run.get("status") != "failed" or not run.get("started_at")
                or not run.get("completed_at") or run.get("result")
                or any(run.get(k) != last[k] for k in ("workspace_id", "issue_id", "agent_id", "runtime_id"))
                or obj(run.get("attribution")).get("source") != "delegation"):
            return False
        try:
            if api("issue", "run-messages", run["id"]) != []:
                return False
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return False
        if number == 1:
            tip, _ = resolve_claim_run_chain(run["id"], last["agent_id"], runs)
            return tip == last and not run.get("parent_task_id") and not obj(run["attribution"]).get("retry_of_task_id")
        run = by_id.get(run_retry_parent(run))
    return False


def recovery_worker(state, api, agent, worker, *, startup, item, qa_retest=False):
    """A member node must be registered in this pool and owned by its live runtime's workspace member."""
    owner = agent.get("owner_id")
    if (not owner or agent.get("workspace_id") != state["workspace"] or agent.get("archived_at")
            or agent.get("runtime_id") != worker["runtime_id"]
            or agent.get("status") not in ({"idle", "working"} if startup else {"idle"})):
        return False
    rt = next((r for r in api("runtime", "list") if r["id"] == worker["runtime_id"]), {})
    if rt.get("status") != "online" or rt.get("owner_id") != owner:
        return False
    if not startup:
        return owner == state["owner"]
    if "mtw_issue_workspace" in item["metadata"] or worker["role"] == "review":
        record = obj(item["metadata"].get("mtw_issue_workspace"))
        if (record.get("issue") != item["id"] or record.get("scope") != scope_digest(state)
                or record.get("state") != "ready" or not rt.get("daemon_id")
                or record.get("daemon_id") != rt["daemon_id"]):
            return False
    engines = ("codex", "antigravity") if qa_retest and worker["role"] == "qa" else ("codex",)
    return (rt.get("provider") in engines and rt.get("workspace_id") == state["workspace"]
            and agent.get("id") == worker["id"] and agent.get("name") == worker.get("name")
            and worker["id"] in state.get(worker["role"], ())
            and "MTW_NATIVE_WORKER 1" in (agent.get("instructions") or "").splitlines()
            and general_control.matches_scope(state, agent, worker["role"])
            and (owner == state["owner"] or any(m.get("user_id") == owner and m.get("workspace_id") == state["workspace"]
                                                for m in api("workspace", "member", "list"))))


def recovery(state, item, api, workers, recent, meta, now, observed=None):
    """A human decision is never inferred from free text. Reopen only proven technical failures."""
    m = item["metadata"]
    claim = obj(m.get("mtw_native_claim"))
    notice = human_notice(m)
    aid, ticket = claim.get("agent"), m.get("mtw_ticket")
    worker = workers.get(aid)
    review = claim.get("role") == "review" and claim.get("stage") == "mtw:review:pending"
    if review:
        candidate = parse_candidate(m.get("mtw_candidate"))
        if (not candidate or candidate["raw"] != claim.get("input") or candidate["remote"] != "-"
                or candidate["merge"] != "-" or "mtw_reviewed" in m or "mtw_tested" in m):
            return None
    if (not worker or (not review and (worker["role"] not in {"qa", "dev", "testcase", "scan"} or claim.get("stage")))
            or claim.get("role") != worker["role"] or not ticket
            or ticket != m.get("mtw_consumed") or ticket != notice.get("ticket")
            or notice.get("owner") != aid or notice.get("consume") is not True
            or item["status"] not in (("in_review", "blocked") if review else ("in_progress", "todo", "blocked"))
            or not scoped(item, state) or human_decision(m) or BOT_PAUSE_PREFIX + aid in meta
            or SENSITIVE.intersection(m) - {"mtw_human_action"} - ({"mtw_candidate"} if review else set())
            or (obj(meta.get("mtw_cooldown." + aid)).get("until") or 0) > now.timestamp()):
        return None
    reason = notice.get("reason")
    run_id = claim.get("run_id")
    runs = api("issue", "runs", item["id"])
    if not runs or any(r.get("status") not in RUN_TERMINAL for r in runs):
        return None
    last = max(runs, key=lambda r: time_of(r["created_at"]))
    if (not run_id or last["id"] != run_id or last.get("workspace_id") != state["workspace"]
            or last.get("issue_id") != item["id"] or last.get("agent_id") != aid
            or last.get("runtime_id") != worker["runtime_id"] or not last.get("completed_at")):
        return None
    infrastructure = reason == "infrastructure_retry_exhausted:" + run_id
    startup = infrastructure and bool(last.get("started_at"))
    if infrastructure:
        if (last.get("status") != "failed" or m.get("mtw_native_retry_run") != run_id or not recent
                or recent[0][0] <= time_of(last["completed_at"])):
            return None
        if startup:
            if (claim.get("state") != "assigned" or str(m.get("mtw_result", "")).startswith(ticket + ":")
                    or str(m.get("mtw_submit_comment", "")).startswith(ticket + ":")
                    or rsi_queue.PROTECTED.intersection(m) - {"mtw_pending_human_notice"}
                    or not silent_codex_start(api, runs, last)):
                return None
            proof = "Codex 启动超时，整轮无消息，同一节点后续已完成受管任务"
        elif last.get("failure_reason") not in TRANSIENT:
            return None
        else:
            proof = "同节点后续执行成功，基础设施已恢复"
    agent = api("agent", "get", aid)
    if not recovery_worker(state, api, agent, worker, startup=startup, item=item):
        return None
    if not infrastructure:
        if (reason != "qa_exhausted_wait_guard" or worker["role"] != "qa"
                or m.get("mtw_result") != ticket + ":wait_guard"):
            return None
        # mtw_qa_retry.release belongs to Dispatch. QA may have a different
        # release even when nothing changed since its failure.
        current = worker_release(agent)
        if (not current or not observed or observed.get("run") != run_id
                or not observed.get("release") or current == observed["release"]):
            return None
        proof = "QA 运行版本已更新，重新验证环境"
    plan = general_control.unblock_plan(state, api, item, state["embedded"]["dispatcher_agent"], None, rsi=True)
    if startup:
        plan["input_digest"] = general_control.digest([claim.get("input"), m.get("mtw_issue_workspace")])
    return dict(plan, proof=proof)


def reopen(state, api, plan, recheck):
    """Keep the human flag until status and assignment have both been read back."""
    iid = plan["target"]
    current = plan
    resume = plan.get("resume_status", "todo")
    def write_once(command):
        try:
            api(*command)
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, RuntimeError) and not is_transient_transport_error(exc):
                raise
            # Only a matching independent read-back below permits the next step.
    require(resume == ("in_review" if plan.get("stage") in ("mtw:review:pending", "mtw:verify:stage-1") else "todo"),
            "恢复阶段不匹配")
    for field, value, command in (("status", resume, ("issue", "status", iid, resume, "--no-start")),
                                  ("owner", None, ("issue", "assign", iid, "--unassign"))):
        if current[field] == value:
            continue
        require(recheck() == current, "解阻前工单已变化")
        write_once(command)
        with uncached_reads():
            fresh = recheck()
        require(fresh and fresh == dict(current, revision=fresh["revision"], **{field: value}), "解阻回读不一致")
        current = fresh
    require(recheck() == current, "人工标记移除前状态变化")
    if current.get("rsi_pending"):
        write_once(("issue", "metadata", "delete", iid, "--key", rsi_queue.PENDING))
    else:
        write_once(("issue", "label", "remove", iid, current["label"]))
    with uncached_reads():
        final = api("issue", "get", iid)
    require(scoped(final, state) and HUMAN not in labels(final) and not final.get("assignee_id")
            and rsi_queue.PENDING not in final["metadata"]
            and (not current.get("ticket") or general_control.digest(final["metadata"].get("mtw_ticket")) == current["ticket"])
            and final.get("status") == resume, "解阻结果未确认")



def retest_order(row, attempts):
    if not rsi_queue.held(row):
        return (2, 0)
    previous = attempts.get(row["id"]) or {}
    if previous.get("status") in ("checking", "unverified", "verified"):
        return (1, previous.get("at", 0))
    return (0, int(str((row.get("metadata") or {}).get("mtw_result", "")).endswith(":wait_fixture")))


_READ_ERRORS = (RuntimeError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError)
_USAGE_KEYS = ("total_input_tokens", "total_output_tokens", "total_cache_read_tokens", "unreported_task_count")


def _read_runs(api, state, iid):
    try:
        runs = api("issue", "runs", iid)
        if (not isinstance(runs, list) or any(not isinstance(r, dict) or not r.get("id") for r in runs)
                or len({r["id"] for r in runs}) != len(runs)):
            return None
        runs = sorted(runs, key=lambda r: time_of(r["created_at"]), reverse=True)
        for row in runs:
            for field in ("completed_at", "started_at"):
                if row.get(field):
                    time_of(row[field])
    except _READ_ERRORS:
        return None
    require(all(r.get("issue_id") == iid and r.get("workspace_id") == state["workspace"] for r in runs),
            "跨项目运行记录")
    return runs


def _inspect_samples(state, api, selected, usage_cache, now):
    """One bounded read-only batch. Do not request usage for absent or cached histories."""
    now_ts = int(now.timestamp())
    workers = pool(state)
    jobs = {}

    def read(iid):
        runs = _read_runs(api, state, iid)
        if not runs:
            return runs, None
        stamp = [runs[0]["id"], runs[0].get("completed_at"), len(runs)]
        cached = usage_cache.get(iid)
        valid = (isinstance(cached, dict) and cached.get("stamp") == stamp
                 and type(cached.get("at")) is int and 0 <= now_ts - cached["at"] < 3600
                 and isinstance(cached.get("tokens"), dict)
                 and all(r.get("status") in RUN_TERMINAL for r in runs))
        try:
            usage = cached["tokens"] if valid else api("issue", "usage", iid)
            tokens = {k: usage[k] for k in _USAGE_KEYS if type(usage.get(k)) is int and usage[k] >= 0}
        except _READ_ERRORS:
            return runs, None
        return runs, dict(stamp=stamp, at=cached["at"] if valid else now_ts, tokens=tokens) if tokens else None

    for item in selected:
        meta = item["metadata"]
        held = rsi_queue.held(item)
        if rsi_queue.PENDING in meta and not held:
            continue
        if not held and elapsed(item["created_at"], now) < SLOW and not run_activity.due(item, workers, now_ts) and not (
                meta.get("mtw_result") and meta.get("mtw_ticket") != meta.get("mtw_consumed")):
            continue
        jobs[item["id"]] = lambda iid=item["id"]: read(iid)
    return parallel_reads(jobs) if is_real_cli(api) else {iid: read_one() for iid, read_one in jobs.items()}


def scan(home, state, api, now, *, scheduled=False, authorize=None, observed_open=None):
    """One bounded pass. Only a verified scheduled runtime can opt in to writes."""
    scope = scope_digest(state)
    path = home / HISTORY
    require(path.resolve() == path, "巡检记录位置异常")
    log = json.loads(path.read_text(encoding="utf8")) if path.exists() else dict(scope=scope)
    require(log.get("scope") == scope, "巡检记录属于其他套件")
    now_ts = int(now.timestamp())
    events = {key: value for key, value in log.get("events", {}).items() if value["at"] > now_ts - 7 * 86400}
    workers = pool(state)
    meta, held = control(state, api, now, drain_ids=None)
    window = (queue_drain.current(meta)
              if (work_window_summary(meta.get(WORK_WINDOW_KEY), now=now) or {}).get("mode") == "drain" else None)
    batch = set(window["issue_ids"]) if queue_drain.rsi_open(window) else None
    if not held:
        held, can_wake = dispatch_state(state, api, now)
    else:
        can_wake = False
    items = open_issues(state, api)
    if observed_open is not None:
        # Collect before filters and rotation. A previously closed issue can reopen
        # outside the current batch. An absent issue is never proof of completion.
        observed_open.update(r["id"] for r in items)
    items = [r for r in items if scoped(r, state) and (batch is None or r["id"] in batch)]
    candidates = sorted(items, key=lambda x: (not rsi_queue.pending(x), HUMAN not in labels(x), x["updated_at"], x["id"]))
    recent_ids = {k: v for k, v in log.get("seen", {}).items() if v > now_ts - 7 * 86400}
    recent_ids.update({r["id"]: now_ts for r in items})
    guards = {k: v for k, v in log.get("guards", {}).items() if k in recent_ids}
    if "fixed_qa" in log:
        log["fixed_qa"] = {k: v for k, v in log["fixed_qa"].items() if k in recent_ids}
    log.update(events=events, seen=recent_ids, guards=guards)
    report = dict(scope=scope, observed_at=now.isoformat(), scanned=len(items), hold=held, issues=[],
                  actions=[], outcomes=[], unattended=0, preview=not scheduled)
    if batch is not None:
        report["drain_ids"] = sorted(batch)
    # Rotate the detail budget, including in a large queue with many human tickets.
    offset = log.get("offset", 0) % max(1, len(candidates))
    log["offset"] = offset + MAX_DETAILS if len(candidates) > MAX_DETAILS else 0
    selected = (candidates[offset:] + candidates[:offset])[:MAX_DETAILS]
    # Preserve rotation and the one-recheck bound. A slow fixture that lost
    # its version/dispatch window must not starve untouched technical tickets.
    if (state["repository"], state["branch"]) == qa_paths.DOKI:
        selected.sort(key=lambda row: retest_order(row, log.get("fixed_qa", {})))
    report["unattended"] = len(items) - len(selected)
    histories = {}

    def history(aid, *, after=None):
        if aid not in histories:
            try:
                page = api("agent", "tasks", aid, "--limit", "60")
                tasks = page.get("tasks") if isinstance(page, dict) else page
                histories[aid] = [t for t in tasks if t.get("runtime_id") == workers[aid]["runtime_id"]]
            except _READ_ERRORS:
                histories[aid] = []
        tasks = histories[aid]
        if after:
            # A manually restarted task can finish successfully without ever obtaining a ticket.
            tasks = [t for t in tasks if not t.get("error") and t.get("started_at")
                     and time_of(t["started_at"]) > after and obj(t.get("attribution")).get("source") == "delegation"]
        return samples(tasks, aid, state["workspace"], recent_ids, now)

    def fresh_control():
        authorize()
        stamp = datetime.now(timezone.utc)
        current, stopped = control(state, api, stamp, drain_ids=batch or ())
        require(not stopped and not dispatch_state(state, api, stamp)[0], "保护或额度状态已变化")
        return current

    def reserve(key, action):
        if scheduled:
            events[key] = dict(at=now_ts, status="pending")
            save(path, log)  # Never replay a write after losing its response.
        report["actions"].append(action)

    def confirm(key):
        if scheduled:
            events[key]["status"] = "confirmed"
            save(path, log)

    slow = defaultdict(list)
    ready = []
    open_ids = {row["id"] for row in items}
    usage_cache = {key: value for key, value in log.get("usage", {}).items() if key in open_ids}
    log["usage"] = usage_cache
    observations = _inspect_samples(state, api, selected, usage_cache, now)
    capacity_waits = dispatch_capacity.confirmed(state, meta, obj(meta.get("mtw_native_health")), selected,
                                                 {k: v[0] for k, v in observations.items()}, now)
    prior = obj(log.get("activity"))
    prior = {iid: row for iid, row in prior.items() if iid in open_ids}
    log["activity"], activity = run_activity.observe(
        api, scope, workers, selected if not held else [], observations, prior, now_ts)
    for item in selected:
        iid = item["id"]
        m = item["metadata"]
        claim = obj(m.get("mtw_native_claim"))
        aid = claim.get("agent")
        human = rsi_queue.held(item)
        if iid not in observations:
            continue
        runs, usage = observations[iid]
        if runs is None:
            report["issues"].append(dict(issue=item["identifier"], cause="run_history_unavailable",
                                         action="保留原票，下一轮复查运行历史"))
            continue
        detail = inspect_issue(item, runs, now)
        if iid in capacity_waits and detail["cause"] == "queue":
            detail.update(analysis_deferred="worker_capacity", action="目标节点正在执行其他工单，保留排队顺序")
        if iid in activity and detail["cause"] in {"running", "long_run"}:
            detail["activity"] = run_activity.summary(activity[iid])
            status = detail["activity"]["state"]
            if status == "quiet":
                detail.update(cause="long_run", action="连续观测未发现新进展，保留原执行，先复查当前步骤和现场")
            elif status in {"moving", "observing", "tool_pending"}:
                detail.update(cause="running", action="保留运行，等待工具结果或下一次观测")
            else:
                detail.update(cause="running", action="活动记录不完整，保留原执行并复查")
        report["issues"].append(detail)
        if runs:
            if usage:
                detail["tokens"] = usage["tokens"]
                usage_cache[iid] = usage
            else:
                detail["usage_unavailable"] = True
            detail["work_minutes"] = sum(elapsed(r["started_at"], time_of(r["completed_at"]))
                                         for r in runs if r.get("started_at") and r.get("completed_at")) // 60
        if aid not in workers:
            continue
        detail["role"] = workers[aid]["role"]
        if human:
            if workers[aid]["role"] == "scan" and not held and not report["actions"]:
                from rsi_catalog import candidate as catalog_stop, recover as recover_catalog
                if catalog_stop(item):
                    try:
                        if recover_catalog(home, state, api, item, runs, now,
                                           scheduled=scheduled, fresh_control=fresh_control):
                            detail["action"] = "旧分支保留，清单重新排队" if scheduled else "可用独立交付分支重排清单"
                            report["actions"].append(dict(kind="catalog_requeue", issue=item["identifier"]))
                    except (KeyError, ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError):
                        detail["action"] = "待核实交付记录、分支或运行版本，保留保护"
                    continue
            key = "recover/" + iid
            if (workers[aid]["role"] in ("qa", "verify") and not held and not report["actions"]
                    and not report.get("fixed_qa") and detail["cause"] in (
                        "manual", "qa_reported_human", "worker_reported_human", "qa_exhausted_wait_fixture")):
                from project_rsi_retest import recover_technical
                if recover_technical(home, state, api, item, workers[aid], runs, log, report, detail, now,
                                     scheduled=scheduled, fresh_control=fresh_control):
                    continue
            if workers[aid]["role"] == "qa" and detail["cause"] in ("manual", "qa_reported_human", "qa_exhausted_wait_fixture"):
                from project_rsi_fixed import recover
                recover(home, state, api, item, workers[aid], meta, log, report, detail, now,
                        scheduled=scheduled, fresh_control=fresh_control)
                continue
            if detail["cause"] == "qa_exhausted_wait_guard" and workers[aid]["role"] == "qa":
                if guards.get(iid, {}).get("run") != claim.get("run_id"):
                    guards[iid] = dict(run=claim.get("run_id"), release=worker_release(api("agent", "get", aid)))
                    continue
            if held or key in events or detail["cause"] not in {"infrastructure_retry_exhausted", "qa_exhausted_wait_guard"}:
                continue

            after = (time_of(runs[0]["completed_at"]) if runs and runs[0].get("started_at")
                     and runs[0].get("completed_at") and detail["cause"] == "infrastructure_retry_exhausted" else None)
            recent = history(aid, after=after)

            def probe():
                return recovery(state, api("issue", "get", iid), api, workers, recent, fresh_control(),
                                datetime.now(timezone.utc), guards.get(iid))

            try:
                plan = recovery(state, api("issue", "get", iid), api, workers, recent, meta, now, guards.get(iid))
            except _READ_ERRORS:
                plan = None
            if plan and not report["actions"]:
                reserve(key, dict(issue=item["identifier"], kind="reopen", reason=plan["proof"]))
                if scheduled:
                    reopen(state, api, plan, probe)
                confirm(key)
                detail["action"] = "恢复原队列" if scheduled else "可恢复原队列"
        elif detail["cause"] == "handoff" and not item.get("duplicate_of"):
            if "wake/" + runs[0]["id"] not in events:
                ready.append((item, runs[0]["id"]))
        elif (detail["cause"] in {"long_run", "running"} and item.get("assignee_id") == aid
              and runs[0].get("agent_id") == aid and runs[0].get("status") == "running"):
            slow[aid].append(detail["run_minutes"] * 60)

    if ready and not held and can_wake and not report["actions"]:
        pairs = [(row["id"], rid) for row, rid in ready]
        if scheduled:
            fresh_control()
            current_pairs = []
            for iid, rid in pairs:
                with uncached_reads():
                    try:
                        fresh = api("issue", "get", iid)
                    except _READ_ERRORS:
                        continue
                    if (not isinstance(fresh, dict) or not scoped(fresh, state) or fresh.get("id") != iid or fresh.get("duplicate_of")
                            or fresh.get("status") not in ("in_progress", "in_review") or fresh.get("blocked_count")
                            or fresh.get("assignee_type") == "member"
                            or obj(fresh["metadata"].get("mtw_native_claim")).get("run_id") != rid):
                        continue
                    live = _read_runs(api, state, iid)
                    if live and inspect_issue(fresh, live, now)["cause"] == "handoff":
                        current_pairs.append((iid, rid))
            pairs = current_pairs
        if pairs:
            if scheduled:
                fresh_control()
                require(dispatch_state(state, api, datetime.now(timezone.utc))[1], "派单已开始或即将开始")
                for _, rid in pairs:
                    events["wake/" + rid] = dict(at=now_ts, status="coalesced")
            key = "wake/" + pairs[0][1]
            reserve(key, dict(kind="wake", count=len(pairs)))
            if scheduled:
                api("autopilot", "trigger", state["autopilot_id"])
            confirm(key)

    # Learn per-worker throughput; do not increase permissions, touch running tasks, or replace a manual limit.
    for aid, ages in slow.items():
        worker = workers[aid]
        maximum = worker.get("max_concurrent_tasks", 1)
        if (held or batch is not None or report["actions"] or min(ages) < 600 or len(ages) < maximum
                or worker["role"] not in {"dev", "review", "verify", "qa"}
                or BOT_PAUSE_PREFIX + aid in meta or PREFIX + aid in meta):
            continue
        key = "pressure/" + aid
        last = events.get(key)
        if last and (last["at"] > now_ts - 86400 or not last.get("outcome", {}).get("improved")):
            continue
        limit = pressure(history(aid), ages, maximum)
        if not limit:
            continue
        reserve(key, dict(kind="reduce_contention", role=worker["role"], minutes=15, **limit))
        if scheduled:
            current = fresh_control()
            dispatcher = state["embedded"]["dispatcher_agent"]
            agent = api("agent", "get", aid)
            require(agent["runtime_id"] == worker["runtime_id"] and agent["owner_id"] == state["owner"]
                    and agent["workspace_id"] == state["workspace"] and agent["max_concurrent_tasks"] == maximum
                    and agent["status"] == "working" and PREFIX + aid not in current and BOT_PAUSE_PREFIX + aid not in current
                    and MARKER in api("agent", "get", dispatcher)["instructions"].splitlines(), "节点限额或状态变化")
            value = json.dumps(dict(scope=scope, dispatcher=dispatcher, worker=aid, start=now_ts,
                                    until=now_ts + 900, slots=limit["slots"], project_rsi=True), separators=(",", ":"))
            api("issue", "metadata", "set", state["control_issue"], "--key", PREFIX + aid, "--type", "string",
                "--value", value)
            require(control(state, api, now)[0].get(PREFIX + aid) == value, "限额回读失败")
            events[key].update(limit=value, baseline=limit, runtime=worker["runtime_id"])
        confirm(key)

    for aid, worker in workers.items():
        event = events.get("pressure/" + aid, {})
        value = event.get("limit")
        baseline = event.get("baseline") or {}
        if (not value or event["at"] > now_ts or not isinstance(baseline, dict)
                or type(baseline.get("slots")) is not int or baseline["slots"] < 1
                or obj(value) != dict(scope=scope, dispatcher=state["embedded"]["dispatcher_agent"],
                                      worker=aid, start=event["at"], until=event["at"] + 900,
                                      slots=baseline["slots"], project_rsi=True)):
            continue
        expired = event["at"] + 900 <= now_ts
        early = (not expired and event["at"] + 300 <= now_ts and event.get("status") == "confirmed"
                 and meta.get(PREFIX + aid) == value and BOT_PAUSE_PREFIX + aid not in meta
                 and event.get("runtime") == worker.get("runtime_id")
                 and not event.get("restored") and batch is None and not report["actions"])
        if not expired and not early:
            continue
        if not held and not event.get("outcome"):
            # Never rate a limit using the long-running tasks that caused it.
            recent = history(aid, after=datetime.fromtimestamp(event["at"], timezone.utc))
            outcome = (repeated_failures(histories[aid], state, worker, recent_ids, event["at"], now_ts)
                       or assess_change(event, recent))
            if outcome:
                event["outcome"] = outcome
                report["outcomes"].append(dict(role=worker["role"], **outcome))
        rollback = early and event.get("outcome", {}).get("improved") is False
        if event.get("restored") or (not expired and not rollback):
            continue
        # Expiry is enforced by Dispatch even during downtime. Remove only our exact record.
        if scheduled and meta.get(PREFIX + aid) == value and not held:
            if rollback:
                agent = api("agent", "get", aid)
                if (agent.get("workspace_id") != state["workspace"] or agent.get("owner_id") != state["owner"]
                        or agent.get("runtime_id") != event["runtime"] or agent.get("archived_at")
                        or agent.get("max_concurrent_tasks") != worker.get("max_concurrent_tasks", 1)):
                    continue
            latest = fresh_control()
            if latest.get(PREFIX + aid) != value or (rollback and BOT_PAUSE_PREFIX + aid in latest):
                continue
            api("issue", "metadata", "delete", state["control_issue"], "--key", PREFIX + aid)
            require(PREFIX + aid not in control(state, api, now)[0], "恢复限额未确认")
            event["restored"] = True
            report["actions"].append(dict(kind="restore", role=worker["role"], early=bool(rollback)))

    report["counts"] = dict(Counter(d["cause"] for d in report["issues"]))
    if scheduled:
        log["last"] = report
        log["history"] = (log.get("history", []) + [
            dict(at=now_ts, counts=report["counts"], hold=held, actions=report["actions"],
                 outcomes=report["outcomes"])])[-144:]
        save(path, log)
    return report

