"""Project-local RSI. Reads structured events only. Never executes ticket text."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import re
import subprocess
from statistics import median

import general_control
import queue_drain
import rsi_queue
import qa_paths
from general_capacity import MARKER, PREFIX
from general_metrics import metering
from general_quality import labels, time_of
from multica_api import paginate_issues
from native_contract import (
    BOT_PAUSE_PREFIX, CONTROL_HOLDS, CONTROL_LABEL, HUMAN_RECOVERY_KEY, MERGE_SLOT_KEY, RUN_TERMINAL,
    WORK_SCHEDULE_KEY, WORK_WINDOW_KEY, matches_control, parse_ticket, scope_digest,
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
    # QA action markers survive later tickets. Unknown formats fail closed.
    action = meta.get("mtw_qa_action")
    if meta.get("mtw_human_action"):
        return True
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
    """Only the initial scan (None) or work bound to this automatic batch may run after hours."""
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
        if (not queue_drain.automatic(batch) or not batch["issue_ids"]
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


def inspect_issue(item, runs, now):
    m = item["metadata"]
    data = obj(m.get("mtw_native_claim"))
    retry = obj(m.get("mtw_qa_retry"))
    issue_age = elapsed(item["created_at"], now)
    active = [r for r in runs if r.get("status") not in RUN_TERMINAL]
    duration = max((elapsed(r.get("started_at") or r["created_at"], now) for r in active), default=0)
    report = dict(issue=item["identifier"], minutes=issue_age // 60, run_minutes=duration // 60,
                  runs=len(runs), repeats=max(0, len(runs) - len({r.get("agent_id") for r in runs})))
    if rsi_queue.held(item):
        reason = str(human_notice(m).get("reason", "")).split(":")[0]
        reason = reason if reason in {"infrastructure_retry_exhausted", "qa_exhausted_wait_guard",
                                      "qa_exhausted_wait_fixture", "ci_origin_now_green",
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
    return report


def worker_release(agent):
    versions = set(re.findall(r"[/\\]releases[/\\]([0-9a-f]{24})[/\\]", agent["instructions"]))
    return next(iter(versions)) if len(versions) == 1 else None


def recovery(state, item, api, workers, recent, meta, now, observed=None):
    """A human decision is never inferred from free text. Reopen only proven technical failures."""
    m = item["metadata"]
    claim = obj(m.get("mtw_native_claim"))
    notice = human_notice(m)
    aid, ticket = claim.get("agent"), m.get("mtw_ticket")
    worker = workers.get(aid)
    if (not worker or worker["role"] not in {"qa", "dev", "testcase", "scan"}
            or claim.get("role") != worker["role"] or claim.get("stage") or not ticket
            or ticket != m.get("mtw_consumed") or ticket != notice.get("ticket")
            or notice.get("owner") != aid or notice.get("consume") is not True
            or item["status"] not in ("in_progress", "todo", "blocked") or not scoped(item, state)
            or human_decision(m) or SENSITIVE.intersection(m) or BOT_PAUSE_PREFIX + aid in meta
            or (obj(meta.get("mtw_cooldown." + aid)).get("until") or 0) > now.timestamp()):
        return None
    reason = notice.get("reason")
    run_id = claim.get("run_id")
    runs = api("issue", "runs", item["id"])
    if not runs or any(r.get("status") not in RUN_TERMINAL for r in runs):
        return None
    last = max(runs, key=lambda r: time_of(r["created_at"]))
    if (not run_id or last["id"] != run_id or last.get("workspace_id") != state["workspace"]
            or last.get("runtime_id") != worker["runtime_id"] or not last.get("completed_at")):
        return None
    agent = api("agent", "get", aid)
    if (agent.get("workspace_id") != state["workspace"] or agent.get("owner_id") != state["owner"]
            or agent.get("runtime_id") != worker["runtime_id"] or agent.get("status") != "idle"
            or not any(rt["id"] == worker["runtime_id"] and rt["status"] == "online"
                       and rt["owner_id"] == state["owner"] for rt in api("runtime", "list"))):
        return None
    if reason == "infrastructure_retry_exhausted:" + run_id:
        if (last.get("started_at") or last.get("status") != "failed" or last.get("failure_reason") not in TRANSIENT
                or m.get("mtw_native_retry_run") != run_id or not recent
                or recent[0][0] <= time_of(last["completed_at"])):
            return None
        proof = "同节点后续执行成功，基础设施已恢复"
    elif (reason == "qa_exhausted_wait_guard" and worker["role"] == "qa"
          and m.get("mtw_result") == ticket + ":wait_guard"):
        # mtw_qa_retry.release belongs to Dispatch. QA may have a different
        # release even when nothing changed since its failure.
        current = worker_release(agent)
        if (not current or not observed or observed.get("run") != run_id
                or not observed.get("release") or current == observed["release"]):
            return None
        proof = "QA 运行版本已更新，重新验证环境"
    else:
        return None
    plan = general_control.unblock_plan(state, api, item, state["embedded"]["dispatcher_agent"], None, rsi=True)
    return dict(plan, proof=proof)


def reopen(state, api, plan, recheck):
    """Keep the human flag until status and assignment have both been read back."""
    iid = plan["target"]
    current = plan
    resume = plan.get("resume_status", "todo")
    require(resume == ("in_review" if plan.get("stage") == "mtw:verify:stage-1" else "todo"),
            "恢复阶段不匹配")
    for field, value, command in (("status", resume, ("issue", "status", iid, resume, "--no-start")),
                                  ("owner", None, ("issue", "assign", iid, "--unassign"))):
        if current[field] == value:
            continue
        require(recheck() == current, "解阻前工单已变化")
        api(*command)
        fresh = recheck()
        require(fresh and fresh == dict(current, revision=fresh["revision"], **{field: value}), "解阻回读不一致")
        current = fresh
    require(recheck() == current, "人工标记移除前状态变化")
    if current.get("rsi_pending"):
        api("issue", "metadata", "delete", iid, "--key", rsi_queue.PENDING)
    else:
        api("issue", "label", "remove", iid, current["label"])
    final = api("issue", "get", iid)
    require(scoped(final, state) and HUMAN not in labels(final) and not final.get("assignee_id")
            and rsi_queue.PENDING not in final["metadata"]
            and final.get("status") == resume, "解阻结果未确认")



def retest_order(row, attempts):
    if not rsi_queue.held(row):
        return (2, 0)
    previous = attempts.get(row["id"]) or {}
    if previous.get("status") in ("checking", "unverified", "verified"):
        return (1, previous.get("at", 0))
    return (0, int(str((row.get("metadata") or {}).get("mtw_result", "")).endswith(":wait_fixture")))


def scan(home, state, api, now, *, scheduled=False, authorize=None):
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
    batch = set(window["issue_ids"]) if queue_drain.automatic(window) else None
    if not held:
        held, can_wake = dispatch_state(state, api, now)
    else:
        can_wake = False
    items = open_issues(state, api)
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

    def history(aid):
        if aid not in histories:
            tasks = api("agent", "tasks", aid, "--limit", "60")
            histories[aid] = samples([t for t in tasks if t.get("runtime_id") == workers[aid]["runtime_id"]],
                                     aid, state["workspace"], recent_ids, now)
        return histories[aid]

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
    for item in selected:
        iid = item["id"]
        m = item["metadata"]
        claim = obj(m.get("mtw_native_claim"))
        aid = claim.get("agent")
        human = rsi_queue.held(item)
        if rsi_queue.PENDING in m and not human:
            continue
        if not human and elapsed(item["created_at"], now) < SLOW and not (
                m.get("mtw_result") and m.get("mtw_ticket") != m.get("mtw_consumed")):
            continue
        runs = api("issue", "runs", iid)
        require(all(r["issue_id"] == iid and r["workspace_id"] == state["workspace"] for r in runs),
                "跨项目运行记录")
        runs = sorted(runs, key=lambda r: time_of(r["created_at"]), reverse=True)
        detail = inspect_issue(item, runs, now)
        report["issues"].append(detail)
        if runs:
            stamp = [runs[0]["id"], runs[0].get("completed_at"), len(runs)]
            cached = usage_cache.get(iid, {})
            if (cached.get("stamp") == stamp and now_ts - cached["at"] < 3600
                    and all(r.get("status") in RUN_TERMINAL for r in runs)):
                detail["tokens"] = cached["tokens"]
            else:
                try:
                    usage = api("issue", "usage", iid)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    # Optional metering must not prevent RSI from applying a verified repair.
                    detail["usage_unavailable"] = True
                else:
                    detail["tokens"] = {k: usage[k] for k in ("total_input_tokens", "total_output_tokens",
                                        "total_cache_read_tokens", "unreported_task_count") if type(usage.get(k)) is int}
                    usage_cache[iid] = dict(at=now_ts, stamp=stamp, tokens=detail["tokens"])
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

            def probe():
                return recovery(state, api("issue", "get", iid), api, workers, history(aid), fresh_control(),
                                datetime.now(timezone.utc), guards.get(iid))

            try:
                plan = recovery(state, api("issue", "get", iid), api, workers, history(aid), meta, now, guards.get(iid))
            except ValueError:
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
            require(dispatch_state(state, api, datetime.now(timezone.utc))[1], "派单已开始或即将开始")
            for iid, rid in pairs:
                fresh = api("issue", "get", iid)
                require(scoped(fresh, state) and inspect_issue(fresh, api("issue", "runs", iid), now)["cause"] == "handoff"
                        and obj(fresh["metadata"]["mtw_native_claim"])["run_id"] == rid, "结果已交接")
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
            events[key].update(limit=value, baseline=limit)
        confirm(key)

    for aid, worker in workers.items():
        event = events.get("pressure/" + aid, {})
        value = event.get("limit")
        if not value or event["at"] + 900 > now_ts:
            continue
        if not held and not event.get("outcome"):
            outcome = assess_change(event, history(aid))
            if outcome:
                event["outcome"] = outcome
                report["outcomes"].append(dict(role=worker["role"], **outcome))
        if event.get("restored"):
            continue
        # Expiry is enforced by Dispatch even during downtime. Remove only our exact record.
        if scheduled and meta.get(PREFIX + aid) == value and not held:
            require(fresh_control().get(PREFIX + aid) == value, "限额已由管理员修改")
            api("issue", "metadata", "delete", state["control_issue"], "--key", PREFIX + aid)
            require(PREFIX + aid not in control(state, api, now)[0], "恢复限额未确认")
            event["restored"] = True
            report["actions"].append(dict(kind="restore", role=worker["role"]))

    report["counts"] = dict(Counter(d["cause"] for d in report["issues"]))
    if scheduled:
        log["last"] = report
        log["history"] = (log.get("history", []) + [
            dict(at=now_ts, counts=report["counts"], hold=held, actions=report["actions"],
                 outcomes=report["outcomes"])])[-144:]
        save(path, log)
    return report

