"""Bounded reasoning jobs and independent verification for project RSI."""
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from collections import defaultdict

from general_quality import labels, time_of
from multica_api import is_real_cli, parallel_reads, uncached_reads
from native_contract import HUMAN_RECOVERY_KEY, POLICY, RUN_TERMINAL, parse_ticket, scope_digest, ticket_actions
from project_rsi import HUMAN, human_decision, human_notice, obj, open_issues, require, scoped
import rsi_queue
from project_rsi_runtime import agent_name
from resources import admin_owned, save
from worker_context import preview, recent_threads
import qa_paths
import project_rsi_worktrees as repair_git
import project_rsi_project as project_repair
import project_rsi_push as repair_push
import project_rsi_learning as learning
import run_metrics
import run_activity
import solution_library
import project_rsi_retrospective as retrospective

TITLE = "mtw:RSI 根因分析与修复"
JOURNAL = "project-rsi-cases.json"
MAX_MINUTES = 20
MAX_AUTO_ROUNDS = 3
REPORT_ACTIONS = ("diagnosed", "wait", "handoff", "retry_guard", "patch", "project_patch", "needs_human", "testcase_rework")
EDITABLE = {"scripts/native_dispatch.py", "scripts/dispatch_runtime.py", "scripts/worker_context.py",
            "scripts/intake_handoff.py", "scripts/general_followup.py", "scripts/general_metrics.py",
            "scripts/issue_workspace.py", "scripts/instructions.py", "scripts/verify_recipes.py",
            "scripts/native_verify.py", "scripts/dev_checks.py", "scripts/check_runtime.py",
            "scripts/verify_skill.py", "scripts/worktree_recovery.py", "scripts/external_intake.py",
            "scripts/doki_qa.mjs", "scripts/doki_local_server.py",
            "scripts/qa_paths.py", "scripts/isolated_qa.py"}


def validate_report(report):
    require(isinstance(report, dict) and set(report) <= {"diagnosis", "evidence", "action", "resolution", "next_check_minutes", "rework", "learning", "retrospective"}
            and report.get("action") in REPORT_ACTIONS
            and ("rework" in report) == (report["action"] == "testcase_rework")
            and all(isinstance(report.get(k), str) and 10 <= len(report[k]) <= 3000 for k in ("diagnosis", "resolution"))
            and isinstance(report.get("evidence"), list) and 1 <= len(report["evidence"]) <= 12
            and all(isinstance(e, str) and 5 <= len(e) <= 1000 for e in report["evidence"]), "报告缺少具体诊断或证据")
    if report["action"] == "testcase_rework":
        from project_rsi_testcase import validate_evidence
        validate_evidence(report["rework"])
    value = report.get("next_check_minutes", 60)
    require(type(value) is int and 15 <= value <= 1440, "复查时间不合法")
    if "learning" in report:
        report = dict(report, learning=learning.validate_learning(report["learning"]))
    if "retrospective" in report:
        report = dict(report, retrospective=retrospective.validate(report["retrospective"]))
    return {**report, "diagnosis": preview(report["diagnosis"], 3000),
            "resolution": preview(report["resolution"], 3000), "evidence": [preview(e, 1000) for e in report["evidence"]]}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def budget_kind(data, key):
    """Revisions inherit their root budget; legacy revision objectives are not operator grants."""
    seen = set()
    while key in data["cases"] and key not in seen:
        seen.add(key)
        case = data["cases"][key]
        if case.get("previous"):
            key = case["previous"]
            continue
        return case.get("budget", "operator" if case.get("packet", {}).get("objective") else "automatic")
    return "automatic"


def budget_usage(data, now):
    counts = dict(automatic=0, operator=0)
    for key, case in data["cases"].items():
        if (now.timestamp() - 86400 < case["at"] <= now.timestamp() and not missed_start(case)
                and not case.get("automatic_retest")):
            kind = budget_kind(data, key)
            if kind == "retrospective":
                counts.setdefault(kind, 0)
            counts[kind if kind in counts else "automatic"] += 1
    return counts


def fingerprint(item):
    m = item.get("metadata") or {}
    facts = {k: m.get(k) for k in (
        "mtw_ticket", "mtw_consumed", "mtw_result", "mtw_candidate", "mtw_native_claim",
        "mtw_qa_retry", "mtw_pending_human_notice", "mtw_human_action")}
    if m.get("mtw_qa_action"):
        facts["mtw_qa_action"] = m["mtw_qa_action"]
    if rsi_queue.PENDING in m:
        facts[rsi_queue.PENDING] = m[rsi_queue.PENDING]
    elif human_notice(m) and "mtw_pending_human_notice" not in m:
        facts["mtw_pending_human_notice"] = m[HUMAN_RECOVERY_KEY]
    return digest(dict(id=item["id"], status=item["status"], assignee=item.get("assignee_id"),
                       labels=sorted(labels(item)), facts=facts))


def journal(home, state):
    path = home / JOURNAL
    require(path.resolve() == path, "RSI 案例记录重定向")
    data = json.loads(path.read_text(encoding="utf8")) if path.exists() else dict(scope=scope_digest(state), cases={})
    require(data["scope"] == scope_digest(state), "RSI 案例范围变化")
    return data


def case_dir(home, key):
    require(bool(re.fullmatch("[0-9a-f]{32}", key)), "RSI 案例编号无效")
    path = home / "project-rsi-cases" / key
    require(path.resolve() == path, "RSI 案例路径重定向")
    return path


def reserve_qa_repair(state, api, key, case, item):
    """Expose only a bounded scheduling hold on the Issue, shared by every dispatcher."""
    if case.get("kind") == "retrospective":
        return
    m = item.get("metadata") or {}
    claim = obj(m.get("mtw_native_claim"))
    if claim.get("role") != "qa" or not claim.get("run_id"):
        return
    require(scoped(item, state) and fingerprint(item) == case["fingerprint"]
            and claim.get("ticket") == m.get("mtw_ticket"), "修复预约的原票已变化")
    record = dict(scope=scope_digest(state), case=key, ticket=m["mtw_ticket"], run=claim["run_id"],
                  since=case["at"], until=case["at"] + MAX_MINUTES * 60)
    fresh = api("issue", "get", item["id"])
    existing = obj(fresh["metadata"].get(qa_paths.REPAIR_KEY))
    require(scoped(fresh, state) and fingerprint(fresh) == case["fingerprint"]
            and (not qa_paths.repair_pending(fresh, record["scope"], case["at"])
                 or existing.get("case") in (key, case.get("previous"))), "原票已变化或存在其他 QA 修复预约")
    value = json.dumps(record, separators=(",", ":"))
    api("issue", "metadata", "set", item["id"], "--key", qa_paths.REPAIR_KEY, "--type", "string", "--value", value)
    saved = api("issue", "get", item["id"])
    require(saved["metadata"].get(qa_paths.REPAIR_KEY) == value and fingerprint(saved) == case["fingerprint"],
            "修复预约回读失败")


def release_qa_repairs(state, api, data, authorize):
    pending = {"reserved", "running", "submitted", "waiting", "patch_pending", "needs_revision"}
    for key, case in data["cases"].items():
        if case.get("kind") == "retrospective" or case.get("status") in pending or case.get("repair_released"):
            continue
        item = api("issue", "get", case["issue"])
        record = obj((item.get("metadata") or {}).get(qa_paths.REPAIR_KEY))
        if record.get("case") == key and record.get("scope") == scope_digest(state):
            authorize()
            fresh = api("issue", "get", item["id"])
            require(scoped(fresh, state), "修复预约工单范围变化")
            if obj((fresh.get("metadata") or {}).get(qa_paths.REPAIR_KEY)) == record:
                api("issue", "metadata", "delete", item["id"], "--key", qa_paths.REPAIR_KEY)
        case["repair_released"] = True


def check_engineer_agent(b, state, api):
    """Validate the bound node even while a missing rule is being reprovisioned."""
    e = b["engineer"]
    agent = api("agent", "get", e["agent"])
    require(admin_owned(agent, state["owner"]) and agent["workspace_id"] == state["workspace"] and agent["owner_id"] == state["owner"]
            and agent["runtime_id"] == e["runtime"] and agent["name"] == agent_name(b, repair=True)
            and agent["instructions"] == e["instructions"] and not agent.get("archived_at")
            and agent["permission_mode"] == "private" and agent["max_concurrent_tasks"] == 1
            and agent.get("model") == e["model"] and agent.get("thinking_level") == e["thinking_level"]
            and (agent.get("custom_args") or []) == e["custom_args"], "RSI 分析节点身份发生变化")
    return agent


def check_engineer(b, state, api):
    e = b["engineer"]
    agent = check_engineer_agent(b, state, api)
    doc = api("autopilot", "get", e["rule"])
    rule = doc["autopilot"]
    require(admin_owned(rule, state["owner"]) and not doc.get("triggers") and not doc.get("collaborators") and rule["id"] == e["rule"]
            and rule["title"] == TITLE and rule["description"] == e["prompt"]
            and rule["project_id"] == state["project"] and rule["workspace_id"] == state["workspace"]
            and rule["created_by_type"] == "member" and rule["created_by_id"] == state["owner"]
            and rule["assignee_type"] == "agent" and rule["assignee_id"] == e["agent"]
            and rule["execution_mode"] == "run_only", "RSI 分析规则身份变化")
    return agent, rule


def packet(state, item, api, *, observed_tokens=None):
    """Only relevant text and whitelisted metadata enter the model context."""
    require(scoped(item, state), "工单不属于当前 RSI")
    iid = item["id"]

    def read_usage():
        if isinstance(observed_tokens, dict) and observed_tokens:
            return observed_tokens
        try:
            return api("issue", "usage", iid)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return {"unavailable": True}

    reads = dict(runs=lambda: api("issue", "runs", iid),
                 discussion=lambda: recent_threads(api, iid, for_repair=True, pinned_comments=item.get("pinned_comments")),
                 usage=read_usage)
    result = parallel_reads(reads) if is_real_cli(api) else {k: fn() for k, fn in reads.items()}
    runs = sorted(result["runs"], key=lambda r: time_of(r["created_at"]), reverse=True)
    require(all(r["workspace_id"] == state["workspace"] and r["issue_id"] == iid for r in runs), "运行范围不符")
    discussion = result["discussion"]
    comments = []
    for entry in reversed(discussion["threads"]):
        entry["text"] = entry.pop("preview")
        comments.append(entry)
    # Avoid raw provider errors and tool output that can contain credentials.
    recent = [dict(id=r["id"], agent=r.get("agent_id"), runtime=r.get("runtime_id"), status=r["status"],
                   failure_class=run_metrics.failure_class(r),
                   started=r.get("started_at"), finished=r.get("completed_at"), created=r["created_at"])
              for r in runs[:5]]
    meta = item.get("metadata") or {}
    if ("mtw:type:testcase" in labels(item) and "mtw:verify:stage-1" in labels(item)
            and runs and runs[0]["status"] == "completed"):
        output = (runs[0].get("result") or {}).get("output")
        if isinstance(output, str):
            recent[0]["verify_summary"] = preview(output, 1800)
    return dict(issue=iid, identifier=item["identifier"], title=preview(item.get("title"), 240),
                status=item["status"], revision=item.get("revision"), fingerprint=fingerprint(item),
                description_digest=digest(item.get("description") or ""),
                description=preview(item.get("description"), 3000), labels=sorted(labels(item)), runs=recent,
                comments=comments, older_threads=discussion["older_threads"],
                active_runs=sum(r.get("status") not in RUN_TERMINAL for r in runs),
                facts={k: obj(meta.get(k)) if k in {"mtw_qa_retry", "mtw_native_claim"} else meta.get(k)
                       for k in ("mtw_qa_retry", "mtw_qa_resume", "mtw_qa_retry_reason", "mtw_qa_reads", "mtw_native_claim", "mtw_result", "mtw_consumed",
                                  "mtw_ticket", "mtw_human_action", "mtw_qa_action", "mtw_pr", "mtw_issue_workspace",
                                  rsi_queue.PENDING) if k in meta},
                usage=result["usage"], repository=state["repository"], branch=state["branch"])


def _snapshot_excluded(rel):
    # The synthetic target is part of the contract tests. Never copy a real
    # project's .mtw directory or hidden files inside the fixture.
    parts = rel.parts
    if parts[:4] == ("tests", "fixtures", "target", ".mtw"):
        parts = parts[4:]
        if rel.suffix not in {".json", ".txt"}:
            return True
    return any(x.startswith(".") or x == "__pycache__" for x in parts)


def snapshot(source, target=None, *, tests_only=False):
    """Pin workflow code and runtime images, excluding caches and local credentials."""
    require(source.is_dir() and source.resolve() == source, "MTW 源码路径无效")
    manifest = {}
    folder = source / "tests" if tests_only else source
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(source)
        if "node_modules" in rel.parts or _snapshot_excluded(rel):
            continue
        require(not path.is_symlink() and path.resolve() == path, "源码重定向")
        runtime_image = rel.parent == Path("avatars") and path.suffix == ".png"
        if not path.is_file() or not (runtime_image or path.suffix in {".py", ".mjs", ".tmpl", ".md", ".txt", ".json"}):
            continue
        body = path.read_bytes()
        if target is not None and target != source:
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        manifest[rel.as_posix()] = hashlib.sha256(body).hexdigest()
    return manifest


def retired_patch(case):
    return (case.get("status") == "superseded" and case.get("application") == "landed_publication_retired"
            and case.get("report", {}).get("action") == "patch" and bool(case.get("retirement")))


def _repair_time(case):
    return run_metrics.timestamp(obj(case.get("resume_intent")).get("at") or case.get("applied_at"))


def _eligible_repair(case):
    if not case.get("applied_at") or case.get("report_rejected") or case.get("superseded_by"):
        return False
    action = obj(case.get("report")).get("action")
    if action == "patch":
        return bool(case.get("resumed") is True and (
            re.fullmatch("[0-9a-f]{24}", str(case.get("verified_release"))) or retired_patch(case)))
    return action in {"testcase_rework", "project_patch", "retry_guard"}


def _role_workers(state, role):
    embedded = state.get("embedded", {})
    pool = embedded.get("pools", {}).get(role, [])
    if role == "issue" and not pool and embedded.get("issuebot_agent"):
        pool = [embedded["issuebot_agent"]]
    return {w["id"]: w.get("runtime_id") for w in pool}


def _confirmed_advance(state, item, run, result):
    """A platform completion can report a rejection. Only a consumed workflow transition is progress."""
    meta = item.get("metadata") or {}
    ticket = meta.get("mtw_ticket")
    claim = obj(meta.get("mtw_native_claim"))
    parsed = parse_ticket(ticket)
    if (not parsed or ticket != meta.get("mtw_consumed") or ticket != claim.get("ticket")
            or any(claim.get(k) != parsed[k] for k in ("agent", "role"))
            or claim.get("run_id") != run["id"] or run.get("status") != "completed"
            or run.get("workspace_id") != state["workspace"] or run.get("issue_id") != item["id"]
            or run.get("agent_id") != parsed["agent"] or not run.get("runtime_id")
            or run["runtime_id"] != _role_workers(state, parsed["role"]).get(parsed["agent"])
            or obj(run.get("attribution")).get("source") != "delegation"
            or ticket_actions(meta, ticket) or meta.get("mtw_native_handoff")):
        return False
    step = POLICY["transitions"].get(parsed["role"] + ":" + result, {})
    if item["status"] == "done":
        if step.get("status") == "done":
            return True
        return bool(parsed["role"] == "verify" and meta.get("mtw_merged")
                    and (result == "merged" or (result in {"published", "awaiting_ci", "awaiting_merge"}
                         and str(meta.get("mtw_fast_forward", "")).startswith(ticket + ":"))))
    return (step.get("status") == item["status"] == "in_review"
            and step.get("stage") in labels(item) and not step.get("failure"))


def _case_outcome(state, item, runs, case, *, latest, now):
    """An applied patch, a new Run and an independently observed advance are different facts."""
    status = item.get("status")
    closed = status in {"done", "cancelled", "canceled"}
    packet = case.get("packet") or {}
    previous = {r["id"] for r in packet.get("runs", [])}
    cutoff = _repair_time(case) or run_metrics.timestamp(case.get("finished")) or now.timestamp()
    later = [r for r in runs if r["id"] not in previous and
             cutoff <= time_of(r["created_at"]).timestamp() <= now.timestamp()]
    meta = item.get("metadata") or {}
    value = str(meta.get("mtw_result", ""))
    prefix = str(meta.get("mtw_ticket") or "") + ":"
    result = value[len(prefix):] if meta.get("mtw_ticket") and value.startswith(prefix) else ""
    reblocked = (rsi_queue.held(item) or status == "blocked" or bool(item.get("blocked_count"))
                 or result in {"human", *qa_paths.WAIT_SECONDS})
    active = any(r.get("status") not in RUN_TERMINAL for r in later)
    succeeded = [r for r in later if r.get("status") == "completed"]
    newest = max(later, key=lambda r: time_of(r["created_at"]), default=None)
    confirmed = bool(newest and _confirmed_advance(state, item, newest, result))
    if closed:
        outcome = "closed" if status == "done" else "cancelled"
    elif not later:
        outcome = "awaiting_dispatch"
    elif reblocked:
        outcome = "reblocked"
    elif active:
        outcome = "running"
    elif newest["status"] in {"failed", "timed_out"} or result in {"fail", "reject", "regression"}:
        outcome = "failed"
    elif newest["status"] in {"cancelled", "canceled"}:
        outcome = "cancelled"
    else:
        # A fresh ticket can retain an old wait result until its own report arrives.
        # Expose that turnover as observed progress without crediting a repair.
        previous_ticket, _, previous_result = value.partition(":")
        moved = (newest.get("status") == "completed" and meta.get("mtw_ticket") and previous_ticket
                 and previous_result and previous_ticket != meta["mtw_ticket"])
        outcome = "advanced" if confirmed or moved else "awaiting_handoff"

    row = dict(status=outcome, issue_status=status, runs=len(later), succeeded=0 if reblocked else len(succeeded),
               at=now.isoformat(), attributed=False, version=2)
    if latest and _eligible_repair(case) and _repair_time(case) and not active and not item.get("duplicate_of"):
        role = obj(obj(packet.get("facts")).get("mtw_native_claim")).get("role")
        if obj(case.get("report")).get("action") == "testcase_rework":
            role = "testcase"
        workers = _role_workers(state, role)
        def matches(r):
            return (r.get("workspace_id") == state["workspace"] and r.get("issue_id") == item["id"]
                    and (r.get("status") != "completed" or r.get("started_at"))
                    and r.get("agent_id") in workers and r.get("runtime_id")
                    and r["runtime_id"] == workers[r["agent_id"]]
                    and obj(r.get("attribution")).get("source") == "delegation"
                    and run_metrics.timing(r, cutoff, now.timestamp() + 1))
        if (any(matches(r) for r in later) and (reblocked or item.get("assignee_type") != "member")
                and meta.get("mtw_native_scope") == scope_digest(state)
                and outcome in {"closed", "advanced", "reblocked", "failed"}):
            progress = outcome in {"closed", "advanced"}
            if not progress or (confirmed and any(matches(r) for r in succeeded) and not reblocked):
                row.update(attributed=True, evidence="managed_run")
    prior = obj(case.get("outcome"))
    if prior.get("version") == 2:
        if all(prior.get(k) == row[k] for k in row if k != "at"):
            return prior
        if prior.get("regressed") or (prior.get("attributed") and (
                (prior.get("status") == "closed" and not closed)
                or (prior.get("status") == "advanced" and outcome in {"reblocked", "failed"}))):
            row["regressed"] = True
        if prior.get("first_progress"):
            row["first_progress"] = prior["first_progress"]
    if row.get("attributed") and outcome in {"advanced", "closed"}:
        row.setdefault("first_progress", row["at"])
    return row


def followup(home, state, api, data, now, *, observed_open=None):
    """Check each affected issue once. Only advisory reads run concurrently."""
    grouped = defaultdict(list)
    latest = defaultdict(list)
    cached = 0
    for case in data["cases"].values():
        if case.get("kind") == "retrospective":
            continue
        if case.get("applied_at") and (stamp := _repair_time(case)):
            latest[case["issue"]].append(stamp)
        if (case.get("status") not in {"submitted", "applied", "diagnosed", "waiting", "failed", "patch_pending"}
                and not (retired_patch(case) and case.get("resumed"))):
            continue
        outcome = obj(case.get("outcome"))
        if (observed_open is not None and case["issue"] not in observed_open and not case.get("observation_pending")
                and outcome.get("issue_status") in {"done", "cancelled", "canceled"}
                and (outcome.get("version") == 2 or not case.get("applied_at"))):
            cached += 1
            continue
        grouped[case["issue"]].append(case)

    errors = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)
    def read(iid):
        try:
            item = api("issue", "get", iid)
            require(item.get("id") == iid and item["workspace_id"] == state["workspace"]
                    and item["project_id"] == state["project"], "工单范围改变")
            closed = item.get("status") in {"done", "cancelled", "canceled"}
            need_runs = any(_eligible_repair(c) for c in grouped[iid]) if closed else any(c.get("packet") for c in grouped[iid])
            runs = api("issue", "runs", iid) if need_runs else []
            if (not isinstance(runs, list) or any(not r.get("id") or r.get("issue_id", iid) != iid
                    or r.get("workspace_id", state["workspace"]) != state["workspace"] for r in runs)
                    or len({r["id"] for r in runs}) != len(runs)):
                return None
            return item, runs
        except errors:
            return None

    jobs = {iid: lambda i=iid: read(i) for iid in grouped}
    snapshots = parallel_reads(jobs) if is_real_cli(api) else {iid: fn() for iid, fn in jobs.items()}
    unavailable = 0
    for iid, snapshot in snapshots.items():
        if snapshot is None:
            unavailable += 1
            for case in grouped[iid]:
                case["observation_pending"] = True
            continue
        item, runs = snapshot
        last = max(latest[iid], default=None)
        for case in grouped[iid]:
            try:
                case["outcome"] = _case_outcome(state, item, runs, case, now=now,
                    latest=bool(last and last == _repair_time(case) and latest[iid].count(last) == 1))
                case.pop("observation_pending", None)
            except errors:
                case["observation_pending"] = True
                unavailable += 1
    return dict(issues=len(grouped), retained_closed=cached, unavailable=unavailable)


def missed_start(case):
    """Retain the audit record without charging an unstarted repair round."""
    return (case.get("status") == "failed" and not case.get("report")
            and not case.get("report_rejected") and not case.get("applied_at")
            and case.get("application") in ("trigger_unconfirmed", "start_mismatch"))


def trigger_analysis(home, data, case, api, rule):
    # Snapshot creation, regression checks and workspace preparation can take minutes.
    # Persist the dispatch clock before the worker can see the case, including revisions.
    case["trigger_at"] = int(datetime.now(timezone.utc).timestamp())
    save(home / JOURNAL, data)
    api("autopilot", "trigger", rule)


def choose(items, report, data, now):
    candidates = {d["issue"]: d for d in report.get("issues", [])
                  if d["cause"] in {"worker_reported_human", "qa_reported_human", "manual",
                      "infrastructure_retry_exhausted", "qa_exhausted_wait_guard", "qa_exhausted_wait_fixture", "qa_resume_exhausted",
                      "ci_origin_now_green", "wait_guard", "wait_fixture", "long_run", "handoff", "queue", "await_dispatch"}}
    rechecks = learning.regression_cases(data, now)
    focus = data.get("focus")
    if focus and not focus.get("case") and focus["until"] > now.timestamp():
        selected = [r for r in items if r["id"] == focus["issue"]]
        if selected:
            return selected[0], candidates.get(selected[0]["identifier"], dict(cause="focused_verification"))
    validation = data.get("validation") or {}
    operator = not validation.get("case") and validation.get("until", 0) > now.timestamp()

    def actionable(row):
        detail = candidates.get(row["identifier"])
        if not detail or ("revision" in detail and detail["revision"] != row.get("revision")):
            return False
        if operator or rsi_queue.pending(row):
            return True
        if detail.get("analysis_deferred") == "worker_capacity":
            return False
        if row["id"] in rechecks:
            return True
        if detail.get("analysis_deferred") == "recent_handoff":
            return False
        meta = row.get("metadata") or {}
        ticket = meta.get("mtw_ticket")
        if (HUMAN in labels(row) and parse_ticket(ticket) and meta.get("mtw_consumed") == ticket
                and meta.get("mtw_result") == ticket + ":human"):
            # These explicit requests need the owner's answer. Environment and
            # workspace issues still qualify for read-only diagnosis and repair.
            if (meta.get("mtw_human_action") in (ticket + ":access", ticket + ":decision")
                    or meta.get("mtw_qa_action") in (ticket + ":access", ticket + ":decision",
                                                    ticket + ":billing", ticket + ":identity")):
                return False
        return True

    ordered = sorted(filter(actionable, items),
                     key=lambda r: (not rsi_queue.pending(r), HUMAN not in labels(r), r["id"] not in rechecks,
                                    candidates[r["identifier"]]["cause"] in {"queue", "await_dispatch", "handoff"},
                                    r["created_at"], r["id"]))
    history = {row["id"]: [] for row in ordered}
    for key, case in data["cases"].items():
        if case.get("kind") != "retrospective" and case["issue"] in history:
            history[case["issue"]].append((key, case))
    stamp = now.timestamp()
    for item in ordered:
        prior = history[item["id"]]
        old = [c for _, c in prior if c.get("status") != "installation_failed"]
        fp = fingerprint(item)
        if (not operator and candidates[item["identifier"]]["cause"] == "queue" and not rsi_queue.held(item)
                and not item.get("assignee_id") and not item.get("blocked_count")):
            m = item.get("metadata") or {}
            claim = obj(m.get("mtw_native_claim"))
            if any(c.get("resumed") and (intent := obj(c.get("resume_intent"))).get("restart")
                   and intent.get("original_run") == claim.get("run_id")
                   and intent.get("ticket") == m.get("mtw_ticket") == m.get("mtw_consumed")
                   and (resumed := run_metrics.timestamp(c.get("resumed_at") or intent.get("at")))
                   and 0 <= stamp - resumed < 600 for c in old):
                continue  # Give Dispatch two passes to observe the new local destination.
        missed = [c for c in old if missed_start(c) and c["fingerprint"] == fp
                  and c["at"] > stamp - 86400]
        if len(missed) >= 3 or any(c["at"] > stamp - 900 for c in missed):
            continue
        old = [c for c in old if not missed_start(c)]
        # Give a verified retirement the same bounded rollout window as a new
        # repair, even when its original analysis started more than a day ago.
        if any(c["fingerprint"] == fp and stamp - c.get("retired_at", c["at"]) < (
                max(15, c["report"].get("next_check_minutes", 60)) * 60
                if c.get("report", {}).get("action") in {"wait", "handoff"} else 86400) for c in old):
            continue
        rounds = sum(1 for k, c in prior if c["at"] > stamp - 86400 and not c.get("previous")
                     and not missed_start(c) and not c.get("automatic_retest") and budget_kind(data, k) == "automatic")
        if rounds >= MAX_AUTO_ROUNDS:
            continue
        failed_again = rsi_queue.held(item) and any(c.get("resumed") and c["fingerprint"] != fp for c in old)
        if rsi_queue.pending(item) and not any(c["fingerprint"] == fp for c in old):
            return item, candidates[item["identifier"]]
        if old and not failed_again:
            latest = max(old, key=lambda c: c["at"])
            requested = (latest["fingerprint"] == fp and
                         latest.get("report", {}).get("action") in {"wait", "handoff"})
            if not requested and latest["at"] > stamp - 3600:
                continue
        return item, candidates[item["identifier"]]
    return None


def apply_report(home, state, b, api, key, case, report, now, authorize):
    """Apply an evidence-backed request; retain the distinction between diagnosis and recovery."""
    answer = case["report"]
    if case.get("kind") == "retrospective":
        retrospective.validate_report(answer)
        if answer["action"] == "diagnosed":
            conclusion = answer["retrospective"]["conclusion"]
            case.update(status="needs_maintainer" if conclusion == "outside_scope" else "reviewed",
                        application=conclusion, reviewed_at=now.isoformat())
            repair_git.cleanup_unused(case_dir(home, key))
            return
    item = api("issue", "get", case["issue"])
    require(scoped(item, state), "案例工单范围已变化")
    action = answer["action"]
    receipt_path = case_dir(home, key) / "patch-receipt.json"
    already_published = action == "patch" and receipt_path.exists() and json.loads(
        receipt_path.read_text(encoding="utf8")).get("status") in {"published_local", "deployed"}
    if fingerprint(item) != case["fingerprint"] and not already_published and not case.get("project_resume_intent") and not case.get("project_retest_queued"):
        case.update(status="diagnosed", application="原单已变化，保留诊断供复查")
        return
    if action == "testcase_rework":
        if report.get("hold") or report.get("actions"):
            case.update(status="waiting", application=report.get("hold") or "等待下一轮派单")
            return
        from project_rsi_testcase import handoff
        data = journal_with_case(home, state, key, case)
        focus = data.get("focus") or {}
        focused = (focus.get("case") == key and focus.get("issue") == item["id"]
                   and focus.get("until", 0) > now.timestamp() and case["packet"].get("objective"))
        for prior in data["cases"].values():
            if prior.get("issue") != item["id"]:
                continue
            require(not (prior.get("resume_intent") or {}).get("tree") or
                    prior["resume_intent"]["tree"] != str(item["metadata"].get("mtw_candidate")).split(":")[-1],
                    "同一候选已退回或退回结果待核对")
            require(focused or prior.get("fingerprint") != case["fingerprint"]
                    or prior.get("report", {}).get("action") != "needs_human", "已有待确认决定")
        handoff(state, b, api, item, case, now, authorize, lambda: save(home / JOURNAL, data))
        report.setdefault("actions", []).append(dict(kind="testcase_rework", issue=item["identifier"]))
    elif action == "project_patch":
        if report.get("hold"):
            case.update(status="waiting", application=report["hold"])
            return
        project_repair.handoff(home, state, b, case, key, api, authorize)
    elif action == "patch":
        if report.get("hold"):
            case.update(status="waiting", application=report["hold"])
            return
        root = receipt_path.parent
        gated = bool(b.get("repair_push") or case.get("push_grant") or case.get("push"))
        if gated:
            # A pre-opt-in draft needs a new case, worker review and full verification.
            # Never adopt a previous publication or renew a revoked case's grant.
            if (repair_push.enabled(b) and "push_grant" not in case and "push" not in case
                    and not receipt_path.exists() and not (root / "git-publication.json").exists()):
                case.update(status="needs_revision", application="migrate_push_worktree",
                            feedback="自动推送已启用。请在本次新工作树重新审查旧候选和回归测试，并基于当前 main 验证。")
                return
            if (not repair_push.enabled(b) or not b.get("repair_push_epoch")
                    or case.get("push_grant", {}).get("epoch") != b["repair_push_epoch"]):
                case.update(status="patch_pending", application="push_authorization_required")
                return
            if not (root / repair_git.RECORD).is_file() or (receipt_path.exists() and not case.get("push")):
                case.update(status="patch_pending", application="missing_publication_proof")
                return
        if not receipt_path.exists():
            if gated and any(k != key and prior.get("push") and prior.get("status") in {"patch_pending", "waiting"}
                             for k, prior in journal(home, state)["cases"].items()):
                case.update(status="waiting", application="awaiting_previous_publication")
                return
            install_patch(home, state, b, case, root, authorize)
            if gated:
                case["status"] = "patch_pending"
                save(home / JOURNAL, journal_with_case(home, state, key, case))
        elif not case.get("verified_release"):
            # Older or interrupted publications have no trusted pin in the controller journal.
            receipt = json.loads(receipt_path.read_text(encoding="utf8"))
            checked = dict(case)
            changed = validate_patch(root, checked)
            require(receipt.get("files") == patch_hashes(changed)
                    and receipt.get("release", checked["verified_release"]) == checked["verified_release"],
                    "历史发布记录与复验版本不符")
            case["verified_release"] = checked["verified_release"]
            receipt["verified_release"] = checked["verified_release"]
            save(receipt_path, receipt)
        if gated:
            def persist():
                save(home / JOURNAL, journal_with_case(home, state, key, case))

            def authorize_publication():
                from project_rsi import control, dispatch_state
                authorize()
                current = datetime.now(timezone.utc)
                require(not control(state, api, current, drain_ids=[item["id"]])[1]
                        and not dispatch_state(state, api, current)[0],
                        "发布期间调度保护已变化")

            try:
                retirement = repair_push.retire_landed(b, root, case, authorize_publication)
            except (ValueError, TypeError, KeyError, AttributeError, OSError, RuntimeError, subprocess.SubprocessError):
                retirement = None
            if retirement:
                case.update(status="superseded", application="landed_publication_retired",
                            retirement=retirement, retired_at=int(now.timestamp()))
                persist()
                return
            if not repair_push.gate(b, root, case, authorize_publication, persist):
                return
            deploy_authorize = authorize_publication
        elif (root / repair_git.RECORD).is_file():
            refresh_integrated_main(root, case, authorize)
        case["status"] = "patch_pending"
        save(home / JOURNAL, journal_with_case(home, state, key, case))
        case["application"] = deploy_patch(home, state, b, root, api, deploy_authorize if gated else authorize,
                                          verified_release=case["verified_release"])
        receipt = json.loads(receipt_path.read_text(encoding="utf8"))
        original_agent = obj(case["packet"].get("facts", {}).get("mtw_native_claim")).get("agent")
        if (case.get("kind") != "retrospective" and original_agent and original_agent not in receipt.get("pending", [])
                and state["embedded"]["dispatcher_agent"] not in receipt.get("pending", [])):
            case.setdefault("applied_at", now.isoformat())
            restore_repaired_issue(home, state, api, key, case, now, authorize)
        if case["application"] == "deployed":
            case["status"] = "applied"
            case.setdefault("applied_at", now.isoformat())
            if (root / repair_git.RECORD).is_file():
                repair_git.cleanup(root)
    elif action == "retry_guard":
        if report.get("hold"):
            case.update(status="waiting", application=report["hold"])
            return
        from project_rsi_worker import retry_plan
        from project_rsi import control
        authorize()
        require(not control(state, api, now, drain_ids=[item["id"]])[1], "项目保护状态已变化")
        fresh = retry_plan(state, case, api)
        value = fresh["metadata"]["mtw_qa_retry"]
        retry = obj(value)
        # Retain counters and reason; only make this one justified recheck due.
        retry["retry_at"] = int(now.timestamp())
        case["application"] = "retry_intent"
        save(home / JOURNAL, journal_with_case(home, state, key, case))
        require(api("issue", "get", fresh["id"])["metadata"]["mtw_qa_retry"] == value, "退避记录已变化")
        api("issue", "metadata", "set", fresh["id"], "--key", "mtw_qa_retry", "--type", "string",
            "--value", json.dumps(retry, separators=(",", ":")))
        require(obj(api("issue", "get", fresh["id"])["metadata"]["mtw_qa_retry"]) == retry, "退避回读失败")
        case.update(status="applied", application="environment_recheck", applied_at=now.isoformat())
    elif action == "handoff":
        case.update(status="waiting", application=report.get("hold") or "由原调度器核实交接")
    else:
        case.update(status="diagnosed", application="requires_decision" if action == "needs_human" else "diagnosis_recorded")
        if action == "needs_human" and rsi_queue.pending(item):
            from rsi_catalog import candidate, prove
            if candidate(item):
                try:
                    prove(state, item)
                except ValueError:
                    case["branch_check_failed"] = True
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    case.update(status="waiting", application="awaiting_github_read")
                    return
    if action != "patch":
        repair_git.cleanup_unused(case_dir(home, key))
    if case.get("kind") == "retrospective":
        if case.get("status") == "applied":
            case.update(status="improved", reviewed_at=now.isoformat())
        return  # Workflow improvement is deployed without reopening or commenting on the closed ticket.
    if (not case.get("comment") and case.get("status") != "waiting"
            and rsi_queue.PENDING not in case.get("packet", {}).get("facts", {})):
        text = (f"[RSI {key}]\n根因分析\n{answer['diagnosis']}\n\n证据\n"
                + "\n".join("- " + e for e in answer["evidence"]) + f"\n\n处理与复查\n{answer['resolution']}"
                + f"\n\nRSI 实际结果 {case.get('application')}。原单是否完成以原流程结果为准。")
        if "learning" in answer:
            note = learning.validate_learning(answer["learning"])
            text += (f"\n\n防复发建议（仍需独立验证）\n{note['root_cause']} / {note['prevention']}"
                     f"\n{note['proposal']}\n验证方法：{note['validation']}")
        # This marker is persisted before sending; uncertain comments are read
        # back by marker, never blindly repeated.
        case["comment"] = "pending"
        save(home / JOURNAL, journal_with_case(home, state, key, case))
        authorize()
        result = api("issue", "comment", "add", item["id"], "--content", text)
        case["comment"] = result.get("id", "posted") if isinstance(result, dict) else "posted"


def journal_with_case(home, state, key, case):
    data = journal(home, state)
    data["cases"][key] = case
    return data


def _old_qa_draft(meta, claim):
    from intake_handoff import parse_intake_requests
    draft = parse_intake_requests(meta.get("mtw_intake_requests"))
    prior = parse_ticket(draft.get("ticket")) if draft and draft.get("source") == "qabot" else None
    current = parse_ticket(meta.get("mtw_ticket"))
    return bool(prior and current and prior["role"] == current["role"] == claim.get("role") == "qa"
                and prior["agent"] == current["agent"] and prior["since"] < current["since"])


def _live_releases(state, api, claim):
    from project_rsi import worker_release
    agent = claim["agent"]
    dispatcher = state["embedded"]["dispatcher_agent"]
    workers = state["embedded"]["pools"].get(claim["role"], [])
    worker = next((w for w in workers if w["id"] == agent), None)
    require(worker and agent != dispatcher, "原执行节点未登记")
    releases = {}
    for aid in (agent, dispatcher):
        node = api("agent", "get", aid)
        bound = (node.get("runtime_id") == worker["runtime_id"] if aid == agent
                 else node.get("owner_id") == state["owner"])
        require(bound and node.get("id") == aid and node.get("workspace_id") == state["workspace"]
                and not node.get("archived_at"), "退役修复的节点身份变化")
        releases[aid] = worker_release(node)
        require(releases[aid], "无法确认节点运行版本")
    return releases


def _repair_needs_decision(item, case):
    """Only an exact technical stop still in RSI may use an environment/workspace repair."""
    meta = item.get("metadata") or {}
    if not human_decision(meta):
        return False
    pending = rsi_queue.pending(item)
    claim = obj(meta.get("mtw_native_claim"))
    facts = case["packet"].get("facts", {})
    role = claim.get("role")
    is_review = role == "review" and claim.get("stage") == "mtw:review:pending"
    expected_statuses = ("in_review",) if is_review else ("in_progress", "todo")
    if (not pending or (not is_review and (role not in ("dev", "testcase", "scan") or claim.get("stage")))
            or item.get("status") not in expected_statuses or meta.get("mtw_qa_action")
            or pending["reason"] not in ("worker_reported_human:" + role,
                                         "infrastructure_retry_exhausted:" + str(claim.get("run_id", "")))
            or meta.get("mtw_human_action") != pending["ticket"] + ":environment"
            or (pending["reason"].startswith("worker_reported_human:") and meta.get("mtw_result") != pending["ticket"] + ":human")
            or obj(facts.get("mtw_native_claim")) != claim
            or any(meta.get(k) != facts.get(k) for k in
                   ("mtw_human_action", "mtw_issue_workspace", rsi_queue.PENDING))):
        return True
    return False


def restore_repaired_issue(home, state, api, key, case, now, authorize, *, binding=None):
    """Requeue only a verified, deployed repair of the unchanged completed human handoff."""
    from project_rsi import control, reopen
    from native_contract import parse_candidate
    import general_control
    from multica_api import uncached_reads
    retired = retired_patch(case)
    if (case.get("kind") == "retrospective" or case.get("resumed") or case.get("report", {}).get("action") != "patch"
            or not (retired or case.get("applied_at"))):
        return
    original = obj(case["packet"].get("facts", {}).get("mtw_native_claim"))
    agent = original.get("agent")
    if not agent or not original.get("run_id"):
        return
    if not retired:
        receipt = json.loads((case_dir(home, key) / "patch-receipt.json").read_text(encoding="utf8"))
        if (agent in receipt.get("pending", []) or state["embedded"]["dispatcher_agent"] in receipt.get("pending", [])
                or receipt.get("status") not in {"published_local", "deployed"} or not receipt.get("release")
                or receipt["release"] != case.get("verified_release")):
            return
    item = api("issue", "get", case["issue"])
    m = item.get("metadata") or {}
    claim = obj(m.get("mtw_native_claim"))
    is_review = claim.get("role") == "review" and claim.get("stage") == "mtw:review:pending"
    intent = case.get("resume_intent")
    if retired and (not scoped(item, state) or item.get("id") != case["issue"]):
        return
    if retired and (item["status"] in {"done", "cancelled", "canceled"}
                    or (claim.get("run_id") and claim["run_id"] != original["run_id"])):
        case["restore_obsolete"] = True
        return
    if claim.get("run_id") != original["run_id"] or claim.get("agent") != agent or (retired and original != claim):
        return
    if intent and intent.get("original_run") != claim.get("run_id"):
        return  # A fresh owner or Run is already responsible for this ticket.
    target_resume_status = "in_review" if is_review else "todo"
    if intent and not rsi_queue.held(item) and item["status"] == target_resume_status and not item.get("assignee_id"):
        case["resumed"] = True
        return
    if not intent and fingerprint(item) != case["fingerprint"]:
        return
    if retired and intent and fingerprint(dict(item, status=intent["status"],
                                               assignee_id=intent["owner"])) != case["fingerprint"]:
        return
    protected = {"mtw_pr", "mtw_remote", "mtw_published", "mtw_merged", "mtw_delivery", "mtw_native_handoff",
                 "mtw_candidate", "mtw_merge_request", "mtw_ci_origin", "mtw_intake_requests", "mtw_intake_receipt",
                 "mtw_intake_after", "mtw_pending_manual_merge", "mtw_pr_request"}
    if is_review:
        cand = parse_candidate(m.get("mtw_candidate"))
        if (not cand or cand["raw"] != claim.get("input") or cand["remote"] != "-" or cand["merge"] != "-"
                or "mtw_reviewed" in m or "mtw_tested" in m):
            return
        protected.remove("mtw_candidate")
    if retired and _old_qa_draft(m, claim):
        protected.remove("mtw_intake_requests")
    continuation = qa_paths.exhausted_resume(item)
    if continuation and (case["packet"]["facts"].get(qa_paths.RESUME_KEY) != m[qa_paths.RESUME_KEY]
                         or case["packet"].get("description_digest") != digest(item.get("description") or "")
                         or original != claim):
        return
    pending_entry = rsi_queue.pending(item)
    # A workflow patch cannot grant another attempt to a rejected business candidate.
    exhausted = pending_entry and pending_entry["reason"] == f"infrastructure_retry_exhausted:{claim.get('run_id')}"
    allowed_results = {
        str(m.get("mtw_ticket")) + ":" + code
        for code in (("human", "wait_guard", "wait_fixture") if claim.get("role") == "qa" else ("human",))
    }
    if (not rsi_queue.held(item)
            or (not is_review and (claim.get("role") not in {"qa", "dev", "testcase", "scan"} or claim.get("stage")))
            or (not continuation and not exhausted and m.get("mtw_result") not in allowed_results)
            or _repair_needs_decision(item, case) or any(k in m for k in protected)):
        return
    data = journal(home, state)
    focus = data.get("focus", {})
    ancestor = key
    for _ in range(4):
        if ancestor == focus.get("case") or not ancestor:
            break
        ancestor = data.get("cases", {}).get(ancestor, {}).get("previous")
    reviewed = (bool(focus.get("case")) and focus.get("issue") == case["issue"] and focus.get("case") == ancestor
                and focus.get("until", 0) > now.timestamp() and bool(case["packet"].get("objective")))
    # A targeted administrator review can resolve a model's decision request.
    # Explicit human-action metadata and all protected workflow states above remain binding.
    if not reviewed and any(c.get("issue") == case["issue"] and c.get("fingerprint") == case["fingerprint"]
                            and c.get("report", {}).get("action") == "needs_human" for c in data["cases"].values()):
        return
    if retired:
        if not binding or any(c["issue"] == case["issue"] and c["at"] > case["at"]
                              and c.get("report", {}).get("action") == "patch" for c in data["cases"].values()):
            return
        releases = _live_releases(state, api, claim)
        nodes = repair_push.landed_releases(binding, case, releases)
        if not nodes:
            return
    elif continuation or m.get("mtw_human_action"):
        # A pending environment action is eligible only with both live node
        # identities bound to the independently verified repair.
        releases = _live_releases(state, api, claim)
        require(set(releases.values()) == {receipt["release"]},
                "环境修复版本或节点身份已变化")
    else:
        from project_rsi import worker_release
        for aid in (agent, state["embedded"]["dispatcher_agent"]):
            require(worker_release(api("agent", "get", aid)) == receipt["release"], "原执行节点或调度器未运行已验证修复版本")
    proof = "RSI 技术修复已通过独立验证并更新原执行节点和调度器"

    def probe():
        with uncached_reads():
            return inspect_current()

    def inspect_current():
        authorize()
        require(not control(state, api, datetime.now(timezone.utc), drain_ids=[case["issue"]])[1],
                "恢复期间工作窗口或保护状态变化")
        fresh = api("issue", "get", case["issue"])
        fm = fresh.get("metadata") or {}
        if retired or continuation:
            require(fm == m and labels(fresh) == labels(item) and _live_releases(state, api, claim) == releases
                    and (not continuation or fresh.get("description") == item.get("description")),
                    "恢复期间原单或运行版本变化")
        require(not _repair_needs_decision(fresh, case) and not any(k in fm for k in protected)
                and fingerprint(dict(fresh, status=item["status"], assignee_id=item.get("assignee_id"),
                                     labels=item["labels"])) == fingerprint(item), "恢复期间原单决策或票据变化")
        plan = general_control.unblock_plan(state, api, fresh, state["embedded"]["dispatcher_agent"], None, rsi=True)
        return dict(plan, proof=proof)

    plan = probe()
    if not intent:
        case["resume_intent"] = dict(at=now.isoformat(), original_run=plan["run"],
                                     status=item["status"], owner=item.get("assignee_id"))
    if retired:
        case["resume_intent"]["nodes"] = nodes
    save(home / JOURNAL, journal_with_case(home, state, key, case))
    reopen(state, api, plan, probe)
    case["resumed"] = True


def verifier_feedback(root, error):
    from check_runtime import log_tail
    parts = [preview(str(error), 400)]
    for name in ("verification.log", "node-verification.log"):
        path = root / name
        try:
            if not path.is_file() or path.resolve() != path:
                continue
            # Redact complete lines before clipping. Keep the first diagnostic from
            # the bounded tail even if a long test summary would normally hide it.
            safe = preview(log_tail(path, lines=600), 65536)
            failures = [line[:260] for line in safe.splitlines() if re.match(
                r"^\s*(?:FAIL:|ERROR:|AssertionError|not ok |✖ |failureType:|error:)", line)]
            parts.append("\n".join([name, *dict.fromkeys(failures[:6]), safe[-2450:]]))
        except (OSError, ValueError, RuntimeError):
            parts.append(name + " unavailable")
    return "\n".join(parts)[:9000]


def revision_candidate(home, state, binding, data, api, report, now, authorize):
    """A verifier rejection returns the existing candidate to the model with concrete failures."""
    revisions = [(key, c) for key, c in data["cases"].items() if c.get("status") == "needs_revision"]
    for previous_key, previous in revisions:
        if "drain_ids" in report and previous["issue"] not in report["drain_ids"]:
            continue
        if previous.get("attempt", 0) >= 2:
            previous.update(status="diagnosed", application="revision_budget_exhausted")
            continue
        item = api("issue", "get", previous["issue"])
        if not scoped(item, state) or fingerprint(item) != previous["fingerprint"]:
            previous.update(status="diagnosed", application="original_changed_during_revision")
            continue
        key = digest([previous_key, now.isoformat()])[:32]
        root = case_dir(home, key)
        root.mkdir(parents=True, exist_ok=False)
        try:
            base = prepare_candidate(binding, root, authorize)
        except repair_git.SourceNotReady as error:
            root.rmdir()  # SourceNotReady is raised before any worktree writes.
            return dict(deferred=str(error), issue=item['identifier'])
        older = repair_git.candidate(case_dir(home, previous_key))
        review_tests = {}
        # Warm-start the permitted changes and newly added regression tests.
        # Protected files and existing baseline tests always come from source.
        for path in older.rglob("*"):
            if not path.is_file() or path.resolve() != path:
                continue
            rel = path.relative_to(older).as_posix()
            if rel in EDITABLE or (rel not in previous["base"] and re.fullmatch(r"tests/test_rsi_[a-z0-9_]+\.(?:py|mjs)", rel)):
                body = path.read_bytes()
                before = previous["base"].get(rel)
                if before and hashlib.sha256(body).hexdigest() == before:
                    continue
                # Never overwrite a source edit made while the previous model ran.
                if base.get(rel) != before:
                    continue
                target = repair_git.candidate(root) / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
                if re.fullmatch(r"tests/test_rsi_[a-z0-9_]+_review\.(?:py|mjs)", rel):
                    review_tests[rel] = hashlib.sha256(body).hexdigest()
        body = packet(state, item, api)
        body.update(case=key, source=binding["source"], candidate=str(repair_git.candidate(root)),
                    cause="verifier_rejected_patch", feedback=previous["feedback"])
        if previous.get("kind") == "retrospective":
            body.update(mode="retrospective", retrospective=previous["packet"]["retrospective"])
        if budget_kind(data, previous_key) == "operator":
            body["objective"] = previous["packet"].get("objective", "管理员指定案例的修订")
        save(root / "context.json", body)
        current = dict(issue=item["id"], identifier=item["identifier"], fingerprint=fingerprint(item),
                       at=int(now.timestamp()), status="reserved", packet=body, base=base,
                       previous=previous_key, attempt=previous.get("attempt", 0) + 1,
                       budget=budget_kind(data, previous_key))
        if previous.get("kind") == "retrospective":
            current.update(kind="retrospective", review_identity=previous["review_identity"])
        current["review_tests"] = review_tests
        previous.update(status="revision_requested", revision=key)
        data["cases"][key] = current
        authorize()
        save(home / JOURNAL, data)
        reserve_qa_repair(state, api, key, current, item)
        prepare_project_case(home, state, binding, data, key, item, api, authorize)
        trigger_analysis(home, data, current, api, binding["engineer"]["rule"])
        return dict(created=item["identifier"], case=key, revision=current["attempt"])
    return None


def wake_repaired(home, state, data, api, now, authorize, *, batch=None, at_capacity=()):
    """Coalesce repaired handoffs into one wake; persist intent before the request."""
    from project_rsi import control, dispatch_state
    ready = [(key, c) for key, c in data["cases"].items() if c.get("resumed") and not c.get("wake_intent")
             and c.get("identifier") not in at_capacity
             and not c.get("observation_pending")
             and c.get("outcome", {}).get("status") == "awaiting_dispatch"
             and (batch is None or c["issue"] in batch)]
    if not ready or control(state, api, now, drain_ids=batch or ())[1] or not dispatch_state(state, api, now)[1]:
        return
    eligible = []
    for key, case in ready:
        item = api("issue", "get", case["issue"])
        reverify = case.get("resume_intent", {}).get("reverify")
        claim_stage = obj(item["metadata"].get("mtw_native_claim")).get("stage")
        if reverify:
            stage = "mtw:verify:stage-1"
            ready_stage = item["status"] == "in_review" and stage in labels(item) and claim_stage == stage
        elif claim_stage == "mtw:review:pending":
            ready_stage = item["status"] == "in_review" and "mtw:review:pending" in labels(item)
        else:
            ready_stage = item["status"] == "todo"
        if (scoped(item, state) and ready_stage and not item.get("assignee_id")
                and not rsi_queue.held(item) and obj(item["metadata"].get("mtw_native_claim")).get("run_id")
                == case.get("resume_intent", {}).get("original_run")):
            eligible.append(case)
    if not eligible:
        return
    authorize()
    stamp = datetime.now(timezone.utc)
    require(not control(state, api, stamp, drain_ids=batch or ())[1] and dispatch_state(state, api, stamp)[1],
            "派单或工作窗口已变化")
    for case in eligible:
        case["wake_intent"] = stamp.isoformat()
    save(home / JOURNAL, data)
    api("autopilot", "trigger", state["autopilot_id"])


def reconcile(home, state, binding, api, report, now, *, scheduled, authorize, observed_open=None, solutions=None):
    """One analysis in flight, with deduplication and durable write intents."""
    if not binding.get("engineer"):
        return {}
    batch = set(report["drain_ids"]) if "drain_ids" in report else None
    if scheduled and batch is not None:
        from project_rsi import control
        check_grant = authorize

        def authorize():
            check_grant()
            require(not control(state, api, datetime.now(timezone.utc), drain_ids=batch)[1],
                    "收尾批次或项目保护状态已变化")
    data = journal(home, state)
    e = binding["engineer"]
    agent, rule = check_engineer(binding, state, api)
    for key, case in data["cases"].items():
        if case.get("status") not in {"patch_pending", "revision_requested"}:
            continue
        newer = [(k, c) for k, c in data["cases"].items() if c["issue"] == case["issue"]
                 and c["at"] > case["at"] and c.get("applied_at") and c.get("report", {}).get("action") == "patch"]
        if newer:
            latest, _ = max(newer, key=lambda value: value[1]["at"])
            case.update(status="superseded", application="superseded_by_later_repair", superseded_by=latest)
    for key, case in data["cases"].items():
        if case.get("status") != "revision_requested":
            continue
        receipt = case_dir(home, key) / "patch-receipt.json"
        if receipt.is_file():
            value = json.loads(receipt.read_text(encoding="utf8"))
            source = Path(binding["source"])
            if value.get("status") == "published_local" and all(
                    (source / rel).is_file() and hashlib.sha256((source / rel).read_bytes()).hexdigest() == expected
                    for rel, expected in value.get("files", {}).items()):
                case.update(status="patch_pending", application="deployment_pending")
    runs = api("autopilot", "runs", e["rule"], "--limit", "20")["runs"]
    for case in data["cases"].values():
        started = case.get("trigger_at", case["at"])
        if case.get("status") == "failed" and case.get("analysis_run") and not case.get("application"):
            prior = next((r for r in runs if r["id"] == case["analysis_run"]), None)
            if (prior and prior["status"] in RUN_TERMINAL and prior.get("source") == "manual"
                    and time_of(prior["created_at"]).timestamp() - started >= 120):
                case["application"] = "start_mismatch"
        if case.get("status") not in {"reserved", "running"}:
            continue
        after = [r for r in runs if time_of(r["created_at"]).timestamp() >= started - 2
                 and (not case.get("analysis_run") or case["analysis_run"] == r["id"])]
        if after:
            run = min(after, key=lambda r: time_of(r["created_at"]))
            case["analysis_run"] = run["id"]
            case["status"] = "failed" if run["status"] in RUN_TERMINAL else "running"
            if case["status"] == "failed" and time_of(run["created_at"]).timestamp() - started >= 120:
                case["application"] = "start_mismatch"
        elif now.timestamp() - started > 120:
            case.update(status="failed", application="trigger_unconfirmed")
        if now.timestamp() - started > MAX_MINUTES * 60:
            case["overdue"] = True
    for key, case in data["cases"].items():
        if (case.get("report") or case.get("status") not in {"reserved", "running", "failed"}
                or case.get("report_rejected")):
            continue
        try:
            report_file = case_dir(home, key) / "report.json"
            if not report_file.is_file():
                continue
            require(report_file.resolve() == report_file and report_file.stat().st_size < 25000, "报告文件重定向或超限")
            envelope = json.loads(report_file.read_text(encoding="utf8"))
            require(isinstance(envelope, dict), "报告格式不符")
            matches = [r for r in runs if r["id"] == envelope.get("analysis_run")]
            require(len(matches) == 1 and matches[0]["autopilot_id"] == e["rule"]
                    and matches[0]["source"] == "manual" and matches[0]["id"] == case.get("analysis_run")
                    and abs(time_of(matches[0]["created_at"]).timestamp() - case.get("trigger_at", case["at"])) < 120
                    and envelope.get("case") == key and envelope.get("fingerprint") == case["fingerprint"], "报告运行身份不符")
            # finish may precede a final worker error. Never apply a still-running worker's report.
            if matches[0]["status"] not in RUN_TERMINAL:
                continue
            require(matches[0]["status"] == "completed", "分析运行未成功完成")
            require(isinstance(envelope.get("finished"), str), "报告缺少完成时间")
            time_of(envelope["finished"])
            answer = validate_report(envelope["report"])
            if case.get("kind") == "retrospective":
                retrospective.validate_report(answer)
        except (ValueError, TypeError, KeyError) as error:
            if scheduled:
                case.update(status="failed", application="report_rejected", report_rejected=True,
                            error=type(error).__name__)
            continue
        if scheduled:
            case.update(status="submitted", report=answer, analysis_run=envelope["analysis_run"], finished=envelope["finished"])
    if scheduled:
        for key, case in data["cases"].items():
            if batch is not None and (case["issue"] not in batch or report.get("hold")):
                continue
            if (binding.get("repair_worktrees") and case.get("report", {}).get("action") == "patch"
                    and case.get("status") in {"submitted", "waiting", "patch_pending"}
                    and not (case_dir(home, key) / repair_git.RECORD).exists()):
                case.update(status="needs_revision", application="migrate_case_worktree",
                            feedback="已改为按案例创建 team-workflow Git worktree；保留旧候选，基于当前 main 重新验证。")
                continue
            if case.get("status") in {"submitted", "waiting", "patch_pending"}:
                try:
                    apply_report(home, state, binding, api, key, case, report, now, authorize)
                except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
                    receipt = case_dir(home, key) / "patch-receipt.json"
                    published = receipt.is_file() and json.loads(receipt.read_text(encoding="utf8")).get("status") in {"published_local", "deployed"}
                    retry_patch = not published and case.get("report", {}).get("action") in {"patch", "project_patch"} and case.get("attempt", 0) < 2
                    project_ready = case.get("project_patch_ready") and case.get("report", {}).get("action") == "project_patch"
                    case.update(status="waiting" if project_ready else "patch_pending" if published else "needs_revision" if retry_patch else "diagnosed",
                                application="project_retest_pending" if project_ready else "deployment_pending" if published else "verification_failed", error=type(error).__name__,
                                feedback=verifier_feedback(case_dir(home, key), error))
                save(home / JOURNAL, data)
        # Retirement is final for publication. A late node rollout or failed read
        # can only retry the handoff, never put the patch back in the push queue.
        if not report.get("hold") and repair_push.enabled(binding):
            for key, case in data["cases"].items():
                if (not retired_patch(case) or case.get("resumed") or case.get("restore_obsolete")
                        or (batch is not None and case["issue"] not in batch)):
                    continue
                try:
                    if case.get("kind") == "retrospective":
                        claim = obj(case["packet"].get("facts", {}).get("mtw_native_claim"))
                        nodes = repair_push.landed_releases(binding, case, _live_releases(state, api, claim))
                        if nodes:
                            case.update(status="improved", application="landed_deployment_verified",
                                        applied_at=now.isoformat(), reviewed_at=now.isoformat())
                    else:
                        restore_repaired_issue(home, state, api, key, case, now, authorize, binding=binding)
                    case.pop("restore_error", None)
                    if case.get("resumed"):
                        case.setdefault("applied_at", now.isoformat())
                except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError, subprocess.SubprocessError) as error:
                    case["restore_error"] = type(error).__name__
                save(home / JOURNAL, data)
        if not report.get("hold") and rule["status"] == "active":
            from project_rsi_resume import follow_retries
            from project_rsi_reverify import follow
            follow(home, state, binding, data, api, report, authorize, batch)
            follow_retries(home, state, binding, data, api, authorize, batch)
    coverage = followup(home, state, api, data, now, observed_open=observed_open)
    if scheduled:
        releases = data if batch is None else dict(data, cases={
            k: c for k, c in data["cases"].items() if c["issue"] in batch
        })
        if batch is None or not report.get("hold"):
            project_repair.release(state, releases, runs, api, authorize, binding=binding)
            release_qa_repairs(state, api, releases, authorize)
        busy = {row["issue"] for row in report.get("issues", []) if row.get("analysis_deferred") == "worker_capacity"}
        wake_repaired(home, state, data, api, now, authorize, batch=batch, at_capacity=busy)
    active = [r for r in runs if r["status"] not in RUN_TERMINAL]
    usage = budget_usage(data, now)
    focus = data.get("focus") or {}
    explicit = bool(focus.get("issue") and not focus.get("case") and focus.get("until", 0) > now.timestamp())
    validation = data.get("validation", {})
    untargeted = bool(not validation.get("case") and validation.get("until", 0) > now.timestamp())
    summary = dict(cases=len(data["cases"]), followup=coverage, daily=usage["automatic"], operator_daily=usage["operator"],
                   total_daily=sum(usage.values()), retrospective_daily=usage.get("retrospective", 0), daily_limit=None, active=len(active),
                   diagnoses=sum(bool(c.get("report")) for c in data["cases"].values()),
                   applied=sum(bool(c.get("applied_at")) for c in data["cases"].values()),
                   advanced=sum(learning.effect(c) == "advanced" for c in data["cases"].values()),
                   observed_progress=sum(not c.get("observation_pending")
                                         and c.get("outcome", {}).get("status") in {"advanced", "closed"}
                                         and c["outcome"].get("issue_status") not in {"cancelled", "canceled"}
                                         for c in data["cases"].values()))
    summary["pushes"] = repair_push.summaries(data)
    summary["recurring_roots"] = learning.summarize(data, now)
    summary["repair_effects"] = learning.effectiveness(data, now)
    summary["retrospectives"] = retrospective.summaries(data)
    index = solution_library.build(data, scope_digest(state), state["control_issue"], now)
    summary["solution_patterns"] = dict(available=len(index.get("entries", {})), withheld=index.get("blocked", 0))
    if scheduled and solutions is not None:
        solutions.update(index)
    if scheduled:
        save(home / JOURNAL, data)
    # Paused Dispatch is observed but RSI still diagnoses the queue. Explicit
    # operator holds, quota failures or a paused reasoning rule block new model work.
    stopped = report.get("hold") not in (None, "派单规则已暂停")
    if (not scheduled or stopped or report.get("fixed_qa") or rule["status"] != "active" or agent["status"] != "idle"
            or active
            or any(c.get("status") in {"reserved", "running"} for c in data["cases"].values())):
        return summary
    if (revision := revision_candidate(home, state, binding, data, api, report, now, authorize)):
        summary.update(revision)
        return summary
    items = [r for r in open_issues(state, api) if scoped(r, state) and (batch is None or r["id"] in batch)]
    selected = choose(items, report, data, now)
    from project_rsi_regression import review
    evidence = review(home, state, binding, data, items, report, api, now, authorize,
                      priority=selected[0]["id"] if selected else None)
    if evidence:
        summary["regression"] = evidence
        save(home / JOURNAL, data)
    # Give finished-ticket learning a bounded turn even while the open queue is
    # continuously nonempty. Explicit operator work and holds keep priority.
    if (batch is None and not explicit and not untargeted and not report.get("hold")
            and (not selected or now.timestamp() - data.get("retrospective_scan_at", 0) >= 3600)):
        data["retrospective_scan_at"] = int(now.timestamp())
        result = retrospective.dispatch(home, state, binding, data, api, now, authorize)
        save(home / JOURNAL, data)
        if result:
            summary["retrospective"] = result
            if result.get("created"):
                return summary
    if not selected:
        return summary
    item, detail = selected
    is_operator = (explicit and focus["issue"] == item["id"]) or untargeted
    latest = api("issue", "get", item["id"])
    require(scoped(latest, state) and fingerprint(latest) == fingerprint(item), "分析前工单状态已变化")
    if detail.get("activity", {}).get("state") == "quiet":
        from project_rsi import pool
        with uncached_reads():
            if not run_activity.still_quiet(home, scope_digest(state), latest, pool(state), api,
                                            int(datetime.now(timezone.utc).timestamp())):
                return summary
    item = latest
    body = packet(state, item, api, observed_tokens=detail.get("tokens"))
    if (not is_operator and detail["cause"] in {"queue", "await_dispatch", "handoff"}
            and body.get("active_runs")):
        return summary
    key = digest([item["id"], fingerprint(item), now.isoformat()])[:32]
    if not is_operator and not report.get("hold") and detail["cause"] == "qa_resume_exhausted":
        from project_rsi_resume import try_read_restart
        if try_read_restart(home, state, binding, data, key, body, api, authorize, now):
            summary.update(qa_retest=item["identifier"], case=key)
            return summary
    root = case_dir(home, key)
    root.mkdir(parents=True, exist_ok=False)
    # Snapshots are evidence directories under the existing project cache.
    try:
        base = prepare_candidate(binding, root, authorize)
    except repair_git.SourceNotReady as error:
        root.rmdir()
        summary.update(deferred=str(error), issue=item['identifier'])
        return summary
    candidate = repair_git.candidate(root)
    source = Path(binding["source"])
    body.update(cause=detail["cause"], case=key, candidate=str(candidate), source=str(source))
    if detail.get("activity", {}).get("state") == "quiet":
        body["activity"] = detail["activity"]
    if evidence and evidence.get("pin", {}).get("fingerprint") == fingerprint(item):
        body["regression"] = evidence
    focus = data.get("focus")
    if focus and not focus.get("case") and focus["issue"] == item["id"] and focus["until"] > now.timestamp():
        body["objective"] = focus["objective"]
        focus["case"] = key
    save(root / "context.json", body)
    case = dict(issue=item["id"], identifier=item["identifier"], fingerprint=fingerprint(item), at=int(now.timestamp()),
                status="reserved", packet=body, base=base, budget="operator" if is_operator else "automatic")
    if untargeted:
        validation["case"] = key
        case["unattended_validation"] = True
    data["cases"][key] = case
    authorize()
    require(api("issue", "get", item["id"])["revision"] == item["revision"], "分析派发前工单已变化")
    save(home / JOURNAL, data)
    reserve_qa_repair(state, api, key, case, item)
    prepare_project_case(home, state, binding, data, key, item, api, authorize)
    trigger_analysis(home, data, case, api, e["rule"])
    summary.update(created=item["identifier"], case=key)
    return summary


def prepare_project_case(home, state, binding, data, key, item, api, authorize):
    if repair_push.enabled(binding):
        repair_push.arm(binding, case_dir(home, key), data["cases"][key])
        save(home / JOURNAL, data)
    if data["cases"][key].get("kind") == "retrospective":
        return  # Reuse workflow publication grants, never reserve a finished business worktree.
    if not binding.get("project_repairs"):
        return
    case = data["cases"][key]
    def persist(before):
        case["project_reservation"] = before
        save(home / JOURNAL, data)
    try:
        case["packet"]["project_worktree"] = project_repair.reserve(state, binding, item, key, api, authorize, persist)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        case["packet"]["project_repair_unavailable"] = preview(str(error), 240)
    save(case_dir(home, key) / "context.json", case["packet"])
    save(home / JOURNAL, data)


def prepare_candidate(binding, root, authorize=None):
    if binding.get("repair_worktrees"):
        require(authorize is not None, "创建修复 worktree 需要实时授权")
        authorize()
        path = repair_git.prepare(binding, root)
        return snapshot(path, path)
    return snapshot(Path(binding["source"]), root / "candidate")


def patch_hashes(changed):
    return {rel: hashlib.sha256(body).hexdigest() for rel, body in changed.items()}


def _unchanged_tests(folder, manifest):
    expected = {name: value for name, value in manifest.items() if name.startswith("tests/")}
    tests = folder / "tests"
    return snapshot(folder, tests_only=True) == expected if tests.is_dir() else not expected


def validate_patch(root, case):
    from runtime_bundle import _files, _version
    candidate = repair_git.candidate(root)
    runtime_before = _files(candidate, use_cache=False)
    for rel, expected in case.get("review_tests", {}).items():
        path = candidate / rel
        require(path.is_file() and path.resolve() == path
                and hashlib.sha256(path.read_bytes()).hexdigest() == expected, "返修不得删除或修改独立复核用例")
    changed = {}
    for rel, before in case["base"].items():
        path = candidate / rel
        require(path.is_file() and path.resolve() == path, "候选删除或重定向了基线文件")
        body = path.read_bytes()
        if hashlib.sha256(body).hexdigest() != before:
            require(rel in EDITABLE, "修复超出允许的流水线文件")
            changed[rel] = body
    for path in candidate.rglob("*"):
        if _snapshot_excluded(path.relative_to(candidate)):
            continue
        require(not path.is_symlink() and path.resolve() == path, "候选重定向")
        if path.is_file() and path.relative_to(candidate).as_posix() not in case["base"]:
            rel = path.relative_to(candidate).as_posix()
            require(re.fullmatch(r"tests/test_rsi_[a-z0-9_]+\.(?:py|mjs)", rel), "只能新增 RSI 回归测试")
            changed[rel] = path.read_bytes()
    require(changed and any(rel.startswith("tests/") for rel in changed), "代码修复必须新增回归测试")
    require(EDITABLE.intersection(changed), "代码修复必须包含运行代码或模板变更")
    for rel, body in changed.items():
        if rel.endswith(".py"):
            compile(body, rel, "exec")
    # Discovery contracts depend on the package name in SKILL.md. Execute in
    # the canonical package directory, independently of the case directory name.
    verified = root / "verification" / "multica-team-workflow"
    if verified.exists():
        import shutil
        require(verified.resolve() == verified, "验证目录重定向")
        shutil.rmtree(verified)
    manifest = snapshot(candidate, verified)
    require(manifest == {**case["base"], **patch_hashes(changed)}
            and _files(verified, use_cache=False) == runtime_before, "验证快照与审查内容不符")
    # Execute the standard unchanged contract runner, not model-supplied commands.
    log = root / "verification.log"
    with log.open("wb") as output:
        proc = subprocess.run([sys.executable, "-B", str(verified / "tests/contracts.py"), "all"],
                              stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, timeout=1200)
    require(proc.returncode == 0, "候选未通过全部契约测试")
    if any(rel.endswith(".mjs") for rel in changed):
        tests = [verified / "tests/doki_qa.test.mjs", *sorted((verified / "tests").glob("test_rsi_*.mjs"))]
        with (root / "node-verification.log").open("wb") as output:
            result = subprocess.run(["node", "--test", *map(str, tests)], stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=180)
        require(result.returncode == 0, "候选未通过 QA 浏览器保护回归测试")
    require(_files(candidate, use_cache=False) == runtime_before == _files(verified, use_cache=False),
            "验证期间候选运行代码发生变化")
    require(_unchanged_tests(candidate, manifest) and _unchanged_tests(verified, manifest),
            "验证期间回归测试或测试入口发生变化")
    case["verified_release"] = _version(runtime_before)
    case["verified_component"] = solution_library.component(changed)
    return changed


def recheck_snapshot(root, tip):
    """Independently test a changed base, including Node regressions."""
    from runtime_bundle import _files, _version
    candidate = repair_git.candidate(root)
    files = _files(candidate, use_cache=False)
    verified = Path(tempfile.mkdtemp(prefix="main-recheck-" + tip[:12] + "-", dir=root)) / "multica-team-workflow"
    manifest = snapshot(candidate, verified)
    with (root / "main-recheck.log").open("wb") as output:
        result = subprocess.run([sys.executable, "-B", str(verified / "tests/contracts.py"), "all"],
                                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, timeout=1200)
    require(result.returncode == 0, "最新 main 未通过独立契约复验")
    with (root / "main-node-recheck.log").open("wb") as output:
        tests = [verified / "tests/doki_qa.test.mjs", *sorted((verified / "tests").glob("test_rsi_*.mjs"))]
        if tests[0].is_file():
            result = subprocess.run(["node", "--test", *map(str, tests)], stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT, timeout=180)
            require(result.returncode == 0, "最新 main 未通过 Node 回归复验")
    require(_files(candidate, use_cache=False) == files == _files(verified, use_cache=False),
            "复验期间候选发生变化")
    require(_unchanged_tests(candidate, manifest) and _unchanged_tests(verified, manifest),
            "复验期间回归测试或测试入口发生变化")
    return _version(files)


def refresh_integrated_main(root, case, authorize):
    """A concurrent main advance is revalidated, never overwritten or deployed backwards."""
    record, repo, path = repair_git.inspect(root)
    receipt_file = root / "patch-receipt.json"
    receipt = json.loads(receipt_file.read_text())
    if receipt["status"] == "deployed":
        return
    tip = repair_git.git(repo, "rev-parse", "main")
    if tip == receipt.get("git_commit"):
        return
    require(not repair_git.git(repo, "status", "--porcelain")
            and not repair_git.git(path, "status", "--porcelain"), "并发修改尚未提交，等待 main 稳定")
    repair_git.git(repo, "merge-base", "--is-ancestor", receipt["git_commit"], tip)
    authorize()
    repair_git.git(path, "merge", "--ff-only", "main")
    candidate = repair_git.candidate(root)
    release = recheck_snapshot(root, tip)
    require(repair_git.git(repo, "rev-parse", "main") == tip, "复验期间 main 又变化，等待下一轮自动复验")
    for rel in receipt["files"]:
        require((candidate / rel).is_file(), "修复文件已被 main 的其它变更替代，需重新诊断")
    publication = json.loads((root / "git-publication.json").read_text())
    publication.setdefault("original_commit", publication["commit"])
    publication.update(commit=tip, revalidated_main=tip)
    save(root / "git-publication.json", publication)
    receipt.update(git_commit=tip, verified_release=release, release=release,
                   files={rel: hashlib.sha256((candidate / rel).read_bytes()).hexdigest() for rel in receipt["files"]})
    case["verified_release"] = release
    save(receipt_file, receipt)


def replace_bytes(target, body):
    """Keep the original source intact if writing the replacement fails."""
    require(target.resolve() == target, "源码路径发生重定向")
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".rsi-", suffix=".tmp")
    pending = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def refresh_controller_baseline(home, binding, case, root):
    """Only administrator-installed, immutable RSI control files may refresh the baseline."""
    source = Path(binding["source"])
    # An administrator may update RSI itself during a long analysis. Bring only
    # unchanged RSI controller files forward from the signed installed snapshot,
    # then include them in the independent verification. Model edits cannot do this.
    signed = home / "releases" / binding["release"]
    changed = False
    controller_paths = set(case["base"]) | {"scripts/project_rsi_learning.py", "scripts/project_rsi_retrospective.py", "scripts/run_metrics.py",
                                           "scripts/run_activity.py", "scripts/solution_library.py",
                                           "scripts/dispatch_feedback.py"}
    for rel in sorted(controller_paths):
        before = case["base"].get(rel)
        if not re.fullmatch(r"scripts/(?:project_rsi(?:_cases|_runtime|_setup|_worker|_regression|_fixed|_learning|_retrospective)?|run_metrics|run_activity|solution_library|dispatch_feedback)\.py", rel):
            continue
        candidate = repair_git.candidate(root) / rel
        current = source / rel
        pinned = signed / rel
        untouched = (candidate.is_file() and hashlib.sha256(candidate.read_bytes()).hexdigest() == before) if before else not candidate.exists()
        if (all(path.resolve() == path for path in (candidate, pinned, current))
                and pinned.is_file() and untouched and current.is_file()
                and current.read_bytes() == pinned.read_bytes()):
            body = pinned.read_bytes()
            changed = changed or hashlib.sha256(body).hexdigest() != before
            candidate.write_bytes(body)
            case["base"][rel] = hashlib.sha256(body).hexdigest()
    # Corresponding controller regressions are explicitly hashed into the
    # administrator-signed binding. A model cannot change this test baseline.
    for rel, expected in binding.get("controller_tests", {}).items():
        require(re.fullmatch(r"tests/test_project_rsi[a-z0-9_]*\.py", rel), "控制器测试路径异常")
        original = source / rel
        candidate = repair_git.candidate(root) / rel
        before = case["base"].get(rel)
        untouched = (candidate.is_file() and hashlib.sha256(candidate.read_bytes()).hexdigest() == before) if before else not candidate.exists()
        if untouched and original.is_file() and hashlib.sha256(original.read_bytes()).hexdigest() == expected:
            body = original.read_bytes()
            changed = changed or before != expected
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.write_bytes(body)
            case["base"][rel] = expected
    return changed


def install_patch(home, state, binding, case, root, authorize):
    """Publish a tested MTW change locally; node installation is recorded separately."""
    from installation_lock import installation_lock
    source = Path(binding["source"])
    if (root / repair_git.RECORD).is_file():
        require(binding.get("repair_worktrees") is True, "工作流本地提交合并授权已撤销")
        if binding.get("repair_push") or case.get("push_grant"):
            repair_push.authorized(binding, case)
            record, repo, _ = repair_git.inspect(root)
            require(repo == repair_git.primary(source) and record["base"] == case["push_grant"]["base"],
                    "推送授权与工作树基线不符")
        changed = validate_patch(root, case)
        with installation_lock(repair_git.primary(source), "RSI Git publication"):
            publication = repair_git.publish(root, changed, case.get("identifier", "RSI"), authorize)
        receipt = dict(files=patch_hashes(changed), status="published_local",
                       verified_release=case["verified_release"], git_commit=publication["commit"])
        if binding.get("repair_push"):
            case["push"] = dict(status="published_local", commit=publication["commit"], base=record["base"], attempts=0)
            receipt["push_required"] = True
            case["push_files"] = receipt["files"]
            case["push_contents"] = repair_git.content_hashes(changed)
        save(root / "patch-receipt.json", receipt)
        return receipt
    require(not binding.get("repair_worktrees"), "旧案例须在新的 Git worktree 中重新验证")
    refresh_controller_baseline(home, binding, case, root)
    changed = validate_patch(root, case)
    with installation_lock(source, "RSI verified code repair"):
        authorize()
        for rel in changed:
            target = source / rel
            require(target.resolve() == target, "源码路径重定向")
            if rel in case["base"]:
                require(hashlib.sha256(target.read_bytes()).hexdigest() == case["base"][rel], "源码已有并发修改")
            else:
                require(not target.exists(), "同名测试已由其他任务创建")
        receipt = dict(files=patch_hashes(changed), status="verified", verified_release=case["verified_release"])
        save(root / "patch-receipt.json", receipt)
        backups = {rel: (source / rel).read_bytes() if (source / rel).exists() else None for rel in changed}
        published = []
        try:
            for rel, body in changed.items():
                target = source / rel
                replace_bytes(target, body)
                published.append(rel)
        except OSError:
            for rel in reversed(published):
                target = source / rel
                if target.read_bytes() != changed[rel]:
                    continue  # A concurrent editor owns this file now.
                if backups[rel] is None:
                    target.unlink()
                else:
                    replace_bytes(target, backups[rel])
            receipt["status"] = "publication_failed"
            save(root / "patch-receipt.json", receipt)
            raise
        receipt["status"] = "published_local"
        save(root / "patch-receipt.json", receipt)
    return receipt


def deploy_patch(home, state, binding, root, api, authorize, *, verified_release):
    """Refresh pinned instructions without draining workers or changing their settings."""
    import node_refresh as nodes
    from installation_lock import installation_lock
    from runtime_bundle import runtime_scripts
    from workflow_admin import check_project_binding

    receipt_file = root / "patch-receipt.json"
    receipt = json.loads(receipt_file.read_text(encoding="utf8"))
    gated = binding.get("repair_push") or receipt.get("push_required")
    if gated:
        authorized_case = journal(home, state)["cases"][root.name]
        repair_push.before_deploy(binding, root, authorized_case, verified_release)
    require(verified_release and receipt.get("verified_release") == verified_release
            and receipt.get("release", verified_release) == verified_release, "发布回执与验证版本不符")
    if receipt["status"] == "deployed":
        require(receipt.get("release") == verified_release, "缺少已部署版本")
        if not binding.get("member_sync"):
            return "deployed"
    require(receipt["status"] in ("published_local", "deployed"), "本地代码发布未完成")
    source = Path(binding["source"])
    if (root / repair_git.RECORD).is_file():
        require(repair_git.git(repair_git.primary(source), "rev-parse", "main") == receipt.get("git_commit"),
                "合并后 main 已推进，保留案例待重新验证，不回退运行版本")
        source = repair_git.primary(source) / repair_git.SKILL
    candidate = repair_git.candidate(root)
    # Deploy exactly the verified candidate. Unrelated work in the shared source
    # tree is preserved and must not accidentally enter this repair's runtime.
    for rel, expected in receipt["files"].items():
        target = source / rel
        require(target.is_file() and target.resolve() == target, "已发布文件缺失或重定向")
        if gated:
            expected_contents = authorized_case.get("push", {}).get("merged_contents", authorized_case["push_contents"])
            require(repair_git.content_hashes({rel: target.read_bytes()})[rel] == expected_contents[rel],
                    "已发布修复文件又被并发修改")
        else:
            require(hashlib.sha256(target.read_bytes()).hexdigest() == expected, "已发布修复文件又被并发修改")
    scripts = runtime_scripts(home, apply=True, source=candidate, expected_version=verified_release)
    with installation_lock(home, "RSI verified workflow refresh"):
        authorize()
        live, workers = nodes.installation(home, Path(state["repo_dir"]), state.get("set_id"))
        require(live == state, "管理员套件已变化")
        all_nodes = workers["agents"] + nodes.native.native_agents(state)
        # Render from the pinned release, including templates. The existing publisher
        # independently checks identity, permissions and every managed setting.
        code = ("import sys,json;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
                "import node_refresh as n,multica_api as a;h=Path(sys.argv[2]);s,w=n.installation(h,Path(sys.argv[3]),sys.argv[4]);"
                "a.workspace_id.set(s['workspace']);a.profile.set(None);"
                "print(json.dumps({v['agent_id']:n.render(h,s,w,v,Path(sys.argv[1])) for v in w['agents']+n.native.native_agents(s)},ensure_ascii=False))")
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(scripts), str(home),
                                 state["repo_dir"], state.get("set_id", "default")],
                                capture_output=True, text=True, encoding="utf8", timeout=120)
        require(result.returncode == 0, "候选节点渲染失败")
        desired = json.loads(result.stdout)
        require(set(desired) == {n["agent_id"] for n in all_nodes}, "节点清单不匹配")
        roles = {n["role"][:-3].lower() for n in all_nodes}
        changes = nodes.plan_changes(home, state, workers, roles, scripts, force=False,
                                     render_node=lambda h, s, w, n, path: desired[n["agent_id"]],
                                     authority=lambda: check_project_binding(api, workers, state, state["owner"]))
        if gated:
            repair_push.before_deploy(binding, root, authorized_case, verified_release)
        if binding.get("member_sync"):
            import member_sync
            from multica_api import uncached_reads
            require(gated and receipt.get("git_commit"), "跨节点发布需要已验证的 main 提交")
            with uncached_reads():
                members = member_sync.sync(home, state, workers, roles, scripts.parent, verified_release,
                                           binding, apply=True, authorize=authorize, commit=receipt["git_commit"])
            require(set(members) == set(binding["member_sync"]) and
                    all(v == verified_release for v in members.values()), "成员部署回执不完整")
            receipt["members"] = members
        for change in changes:
            authorize()
            from contextlib import redirect_stdout
            from io import StringIO
            with redirect_stdout(StringIO()):
                nodes.publish(state, change, force=False)
        # Mark old pending entries complete only after every changed node passed read-back.
        receipt.update(release=scripts.parent.name, pending=[], status="deployed")
        save(receipt_file, receipt)
        return "deployed"
