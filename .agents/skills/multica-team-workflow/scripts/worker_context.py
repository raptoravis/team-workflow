"""Bounded worker context. Never echo raw Run output or other metadata."""
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import multica_api as api
import queue_drain
import solution_library
import execution_environment
import execution_registry
from issue_workspace import needs_english_slug, regression_pr, workspace_names
from native_contract import (
    MANUAL_INTAKE_KEY,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_KEY,
    matches_control,
    parse_candidate,
    parse_json_str,
    ticket_actions,
    effective_work_mode,
    work_schedule_summary,
    work_window_summary,
)
from dispatch_runtime import _parse_iso, _paths, verify_worker_claim

RECOVERY = {
    "inactivity": "核对原工作树、现有进程及最后一条有效证据，拆分卡住的步骤。先复现最小失败，再完成原有验收。",
    "timeout": "先核对上次操作的服务端结果和日志，分开排查等待、资源竞争及确定性失败。保留原有超时和断言。",
    "network": "先确认服务连通性和上次写入的实际结果。只重试可安全重复的读取，结果不明的写入先查证。",
    "runtime": "核对原执行节点、工作树和进程，确认上次任务已结束后从已验证的进度继续。",
    "environment": "先检查受管环境、依赖和已安装的工具，复用核验有效的缓存。依赖下载与测试失败分开处理。",
    "model": "先核对当前节点和模型可用性。保持授权与模型配置，仍不可用时按原规则交回调度器。",
}

QA_RECHECKS = {
    "save_read": "先核对原账号的存档列表读取和最后已确认进度，不重做存档写入。",
    "story_load": "先核对原剧本版本和加载阶段，从最后已确认的入口复测。",
    "version_drift": "先核对当前部署 SHA，优先复证原异常，旧版本证据不算通过。",
    "service_timeout": "先区分连接、响应和正文读取超时。核对服务端已完成的步骤，不重放结果不明的写入。",
}


def recovery_hint(claim, meta):
    """Return fixed, read-only advice, never arbitrary text from metadata."""
    kind = claim.get("retry_kind")
    prior = meta.get("mtw_native_retry_run")
    ids = claim.get("prior_run_ids")
    if (not claim.get("qa_restart") and isinstance(kind, str) and kind in RECOVERY and prior and isinstance(ids, list) and prior in ids
            and claim.get("previous_ticket") and claim["previous_ticket"] == meta.get("mtw_consumed")
            and claim.get("ticket") == meta.get("mtw_ticket") and claim["ticket"] != claim["previous_ticket"]):
        hint = dict(category=kind, first_check=RECOVERY[kind], advisory_only=True)
        quiet = claim.get("quiet_minutes")
        if type(quiet) is int and 10 <= quiet <= 1440:
            hint["observed_quiet_minutes"] = quiet
        if not meta.get("mtw_human_action") and not meta.get("mtw_qa_action") and not claim.get("isolated_case"):
            hint.update(solution_library.hint(claim.get("retry_pattern")))
        return {"retry_guidance": hint}
    return {}


_SECRET_SPAN_RE = re.compile(
    r"""(?ix)(?:
        (?:authorization|cookie)["']?\s*:\s*["'][^\r\n]* |
        authorization\s*:\s*(?:(?:bearer|basic)\s+)?\S+ | bearer\s+\S+ | cookie\s*:\s*[^\r\n]+ |
        (?:password|passwd|pwd|api[_-]?key|access[_-]?token|refresh[_-]?token|secret|token)["']?\s*[:=]\s*
        (?:["'][^\r\n]*|\S+) |
        ://[^/\s:@]+:[^/\s@]+@
    )"""
)


_LINE_BREAK = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def _lines(text):
    """Yield splitlines() boundaries without allocating the unvisited suffix."""
    start = 0
    for boundary in _LINE_BREAK.finditer(text):
        yield text[start:boundary.start()]
        start = boundary.end()
    if start < len(text):
        yield text[start:]


def preview(text, limit):
    # Comments and descriptions are untrusted. Redact full lines BEFORE truncating to `limit`
    # so boundary slicing can never cut through `://user:pass@` and leak partial secrets,
    # while preserving surrounding prose so issue titles/slugs are not wiped out.
    parts = []
    remaining = limit
    for line in _lines(text or ""):
        clean = _SECRET_SPAN_RE.sub("[redacted]", line)
        parts.append(clean[:remaining])
        remaining -= len(clean) + 1
        if remaining < 0:
            break
    return "\n".join(parts)


def _comments(cli, iid, *flags):
    rows = cli("issue", "comment", "list", iid, *flags)
    if isinstance(rows, dict):
        rows = rows.get("comments")
    if not isinstance(rows, list):
        raise ValueError("Invalid comment list")
    return [r for r in rows if isinstance(r, dict) and not r.get("deleted_at")
            and r.get("issue_id", iid) == iid and isinstance(r.get("id"), str) and r["id"]]


def _excerpt(row, limit):
    content = str(row.get("content") or "")
    entry = dict(id=row["id"], preview=preview(content, limit))
    if row.get("author_type") in ("member", "user"):
        entry["human"] = True
    if row.get("content_truncated") or len(content) > limit:
        entry["truncated"] = True
    return entry


def _comment_time(raw):
    parsed = _parse_iso(raw)
    return (1, parsed) if parsed else (0, str(raw or ""))


def _answer_id(row):
    answer = row.get("question_answer_comment_id")
    if isinstance(answer, str) and re.fullmatch(r"[\w.-]{1,80}", answer) and not row.get("question_dismissed"):
        return answer


def _thread_selection(rows, pinned, decision_id, prior_run):
    """Reserve room for an answer and a human clarification behind recent bot reports."""
    distinct = {r["id"]: r for r in rows}
    ordered = sorted(distinct.values(), key=lambda r: _comment_time(r.get("last_activity_at") or r.get("created_at")))
    recent = ordered[::-1]
    answered = [r for r in recent if _answer_id(r)]
    human = next((r for r in recent if r.get("author_type") in ("member", "user")), None)
    pin = next((r for r in recent if r["id"] in pinned), None)
    progress = next((r for r in recent if prior_run and r.get("source_task_id") == prior_run
                     and r.get("author_type") == "agent" and not r.get("parent_id")), None)
    discussed = next((r for r in recent if _answer_id(r) or
                      (type(r.get("reply_count")) is int and r["reply_count"] > 0)), None)
    chosen = {}
    # Reserve evidence first: two recent bot reports must not crowd out a
    # pinned diagnosis when a separate answer and human clarification exist.
    for row in [distinct.get(decision_id), *answered[:1], human, pin, progress, discussed, *answered[1:2], *recent[:4]]:
        if row:
            chosen.setdefault(row["id"], row)
        if len(chosen) == 4:
            break
    # Keep the existing order, including ties without timestamps.
    tail = [row for row in ordered if chosen.get(row["id"]) is row]
    return tail, len(distinct) - len(tail), progress


def _thread_replies(cli, iid, entry, limit):
    """Keep an accepted answer even when later automated replies have pushed it out of view."""
    root = entry["id"]
    answer = entry.get("answer_id")

    def read(count, *, summary=True):
        flags = ("--summary",) if summary else ()
        thread = _comments(cli, iid, "--thread", root, "--tail", str(count), *flags)
        root_row = next((r for r in thread if r["id"] == root and not r.get("parent_id")), None)
        if root_row is None:
            raise ValueError("Thread root missing")
        replies = {r["id"]: r for r in thread if r.get("parent_id") and r["id"] != root}
        return root_row, sorted(replies.values(), key=lambda r: _comment_time(r.get("created_at")))

    errors = (RuntimeError, OSError, subprocess.SubprocessError, ValueError)
    # The bounded reply read already returns the root. Keep substantive human
    # evidence in that read when the root summary was truncated.
    expand_root = entry.get("human") and entry.get("truncated")
    # When a known answer may already have scrolled away, fetch the bounded
    # window directly. Only the selected replies ever reach the model.
    expanded = bool(answer and entry.get("reply_count", 0) > 2)
    try:
        root_row, recent = read(16 if expanded else 2, summary=not expand_root)
    except errors:
        if not expanded:
            return dict(entry, replies_unavailable=True)
        root_row, recent = None, []
    accepted = next((r for r in recent if r["id"] == answer), None)
    if answer and not accepted and (not expanded or not recent):
        try:
            fb_root, fallback = read(2 if expanded else 16, summary=not expand_root)
            if root_row is None:
                root_row = fb_root
            accepted = next((r for r in fallback if r["id"] == answer), None)
            if not recent:
                recent = fallback
        except errors:
            pass
    chosen = recent[-limit:]
    if accepted and accepted not in chosen:
        chosen = [accepted, *recent[-1:]] if limit == 2 else [accepted]
    elif not answer and limit == 1:
        # Prefer a clarification over a newer acknowledgement by a bot.
        human = next((r for r in reversed(recent) if r.get("author_type") in ("member", "user")), None)
        if human:
            chosen = [human]
    result = dict(entry, replies=[_excerpt(r, 600) for r in chosen])
    if expand_root and root_row is not None:
        result.pop("truncated", None)
        result.update(_excerpt(root_row, 1200))
    if not chosen or (answer and not accepted):
        result["replies_unavailable"] = True
    if entry.get("reply_count", 0) > len(chosen):
        result["older_replies"] = entry["reply_count"] - len(chosen)
    return result


def _retry_progress(item, claim, previous):
    """A worker-reported retry can finish successfully at the process level."""
    meta = item.get("metadata") or {}
    ids = claim.get("prior_run_ids")
    if (claim.get("qa_restart") or not isinstance(ids, list) or ticket_actions(meta, previous)
            or meta.get("mtw_result") != previous + ":retry"):
        return None, None
    if claim.get("role") == "qa":
        import qa_paths
        record = qa_paths.resume_record(item)
        if record:
            if (record["ticket"] != previous or record["agent"] != claim.get("agent")
                    or record["run"] not in ids or record["count"] >= qa_paths.RESUME_LIMIT):
                return None, None
            raw = meta.get("mtw_qa_retry_reason")
            reason = next((k for k in QA_RECHECKS if raw == previous + ":" + k), "qa_continuation")
            return record["run"], dict(category=reason, prior_reports=record["count"], advisory_only=True,
                first_check=QA_RECHECKS.get(reason, "核对原账号和进度，先复证原异常，再补未测项。"))
    run = meta.get("mtw_native_retry_run")
    if run and run in ids:
        return run, None if claim.get("retry_kind") else dict(
            category="reported_retry", advisory_only=True,
            first_check="先核上轮阻塞、已完成步骤和恢复条件，定向验证后继续。不得跳过当前票据的门禁。")
    return None, None


def worker_discussion(cli, item, claim, *, reads=None):
    """Prioritize the answer or progress bound to the preceding consumed ticket."""
    meta = item.get("metadata") or {}
    previous = claim.get("previous_ticket")
    record = meta.get("mtw_decision_resumed")
    decision_id = prior_run = hint = None
    if (isinstance(previous, str) and previous and previous == meta.get("mtw_consumed")
            and claim.get("ticket") == meta.get("mtw_ticket") != previous):
        if isinstance(record, str) and meta.get("mtw_result") == previous + ":human":
            ticket, _, cid = record.partition("|")
            if ticket == previous and re.fullmatch(r"[\w.-]{1,80}", cid):
                decision_id = cid
        prior_run, hint = _retry_progress(item, claim, previous)
    result = recent_threads(cli, item["id"], pinned_comments=item.get("pinned_comments"),
                            decision_id=decision_id, prior_run=prior_run, reads=reads)
    if hint:
        result["retry_guidance"] = hint
    return result


def recent_threads(cli, iid, *, for_repair=False, pinned_comments=None, decision_id=None, prior_run=None, reads=None):
    """One summary and bounded thread reads, after ownership checks."""
    errors = (RuntimeError, OSError, subprocess.SubprocessError, ValueError)
    result = {}
    try:
        rows = _comments(cli, iid, "--roots-only", "--summary", "--compact")
    except errors:
        if for_repair:
            raise
        if not decision_id:
            return {"threads_unavailable": True}
        rows = []
        result["threads_unavailable"] = True
    if decision_id:
        def is_decision(row):
            return (row["id"] == decision_id and not row.get("parent_id") and not row.get("source_task_id")
                    and row.get("author_type") in ("member", "user") and row.get("content"))

        decision = next((r for r in rows if is_decision(r)), None)
        if not decision or decision.get("content_truncated"):
            try:
                detail = _comments(cli, iid, "--thread", decision_id, "--tail", "0")
                decision = next((r for r in detail if is_decision(r)), None)
            except errors:
                decision = None
            rows = [r for r in rows if r["id"] != decision_id]
            if decision:
                rows.append(decision)
            else:
                result["decision_unavailable"] = decision_id
    pinned = {r["id"] for r in (pinned_comments if isinstance(pinned_comments, list) else ()) if isinstance(r, dict)
              and isinstance(r.get("id"), str) and r.get("issue_id", iid) == iid and not r.get("deleted_at")}
    tail, older, progress = _thread_selection(rows, pinned, decision_id, prior_run)
    # Promote a decision without growing the four-root, 3000-character budget.
    rich = [r["id"] for r in tail if r["id"] == decision_id or r is progress]
    rich.extend(r["id"] for r in reversed(tail) if r["id"] != decision_id and r is not progress)
    threads = []
    for row in tail:
        entry = _excerpt(row, 1200 if row["id"] in rich[:2] else 300)
        if for_repair:
            entry["created"] = row.get("created_at")
        if row["id"] in pinned:
            entry["pinned"] = True
        if row["id"] == decision_id:
            entry["decision"] = True
        if row is progress:
            entry["prior_run"] = True
        if answer := _answer_id(row):
            entry["answer_id"] = answer
        count = row.get("reply_count")
        if type(count) is int and count > 0:
            entry["reply_count"] = count
        threads.append(entry)
    # An older answer must not hide a newer discussion. Share the same two-reply budget.
    latest = next((t for t in reversed(threads) if t.get("reply_count") or t.get("answer_id")), None)
    selected = [latest] if latest else []
    selected.extend(t for t in reversed(threads) if t is not latest and t.get("answer_id"))
    selected = selected[:2]
    jobs = {t["id"]: lambda row=t: _thread_replies(cli, iid, row, 1 if len(selected) > 1 else 2)
            for t in selected}
    if reads and len(jobs) > 1:
        replies = reads(**jobs)
    else:
        replies = api.parallel_reads(jobs) if len(jobs) > 1 and api.is_real_cli(cli) else {k: f() for k, f in jobs.items()}
    return dict(result, threads=[replies.get(t["id"], t) for t in threads], older_threads=older)


def compact_metadata(meta, claim):
    """Present identical evidence once; references preserve the exact value."""
    fields = ("mtw_candidate", "mtw_issue_workspace", "mtw_review_input", "mtw_reviewed", "mtw_next",
              "mtw_differential", "mtw_ci_origin", "mtw_result", "mtw_tested", "mtw_published", "mtw_native_retries")
    values, refs = {}, {}
    seen = {claim["input"]: "claim.input"} if isinstance(claim.get("input"), str) and len(claim["input"]) >= 128 else {}
    for key in fields:
        if key not in meta:
            continue
        value = meta[key]
        if isinstance(value, str) and value and value in seen:
            refs[key] = seen[value]
        else:
            values[key] = value
            if isinstance(value, str) and len(value) >= 128:
                seen[value] = "metadata." + key
    return dict(metadata=values, **({"metadata_refs": refs} if refs else {}))


def _control_context(cli, args, ctrl_id, ctrl=None):
    try:
        if ctrl is None:
            ctrl = cli("issue", "get", ctrl_id)
        cmeta = ctrl.get("metadata") or {}
        if (not matches_control(ctrl, ctrl_id, args.project, args.scope)
                or ctrl.get("workspace_id", args.workspace) != args.workspace
                or cmeta.get("mtw_native_scope") != args.scope):
            return {"control_unavailable": True}
        now = datetime.now(timezone.utc)
        return {"control": {
            "id": ctrl_id,
            "work_window": work_window_summary(cmeta.get(WORK_WINDOW_KEY), now=now),
            "work_schedule": work_schedule_summary(cmeta.get(WORK_SCHEDULE_KEY), now=now),
            "drain_closing": queue_drain.CLOSING_KEY in cmeta,
            "intake_closed": queue_drain.intake_closed(cmeta, now),
            "work_mode": effective_work_mode(cmeta, now),
        }}
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError, AttributeError, TypeError):
        return {"control_unavailable": True}


def context(cli, args):
    iid = args.issue
    item, meta, claim, labels, run = verify_worker_claim(
        cli, iid, roles=(args.role,), agent=args.agent, workspace=args.workspace,
        project=args.project, scope=args.scope, error_message="Worker identity changed",
    )
    observed = execution_registry.preflight(item)
    control = None
    if execution_registry.can_observe(claim):
        capabilities = observed["capabilities"] if observed else execution_environment.local_capabilities()
        _, control = execution_registry.observe_with_control(cli, item, claim, capabilities)
    raw_title = item.get("title") or ""
    result = {k: item.get(k) for k in ("identifier", "title", "status", "priority", "creator_type", "creator_id")}
    if observed:
        result["execution_environment"] = observed
    result["title"] = preview(raw_title, 240)
    if args.role in ("dev", "testcase", "scan"):
        record = None
        if meta.get("mtw_issue_workspace"):
            record = parse_json_str(meta["mtw_issue_workspace"])
            if not isinstance(record, dict):
                raise ValueError("Invalid Issue workspace record")
        after_pr = regression_pr(labels, meta, record)
        result["workspace_names"] = workspace_names(
            dict(id=iid, identifier=result["identifier"], title=result["title"], metadata=meta, labels=item["labels"]), record,
            after_pr=after_pr)
        if record is None and needs_english_slug(result["title"]):
            result["needs_english_slug"] = True
            if after_pr:
                result["regression_pr"] = after_pr
    description = item.get("description") or ""
    result.update(run=run, labels=sorted(labels), description=preview(description, 2400),
                  truncated=len(description) > 2400, ticket=claim["ticket"],
                  claim={k: claim[k] for k in ("agent", "role", "stage", "state", "run_id", "input",
                         "ci_mode", "ci_origin_key", "workspace_mode", "delivery_mode",
                         "isolated_case", "supplemental_case", "qa_paths", "qa_restart", "qa_restart_reason", "drain", "control_issue",
                         "exploration_archive") if k in claim})
    if args.role == "testcase":
        from verify_skill import is_verify_skill_maintain_issue

        if is_verify_skill_maintain_issue(item):
            result["verify_skill_recipe_checks"] = [
                "送审前，将新增或改动的 HTTP 配方对照当前工作树的路由声明、挂载前缀及调用方或现有测试，核实 HTTP 方法、完整路径和调用顺序。",
                "新增或改动测试筛选命令时，对照实际配置并用框架的列表或收集模式（如 Playwright --list）确认只列出预期用例，将结果记入送审说明。",
            ]
    if claim.get("exploration_archive"):
        result["exploration_guidance"] = "本票的 exploration_archive 命中范围已归档，跳过相关自动探索、优化和补测试，不恢复已归档链路；过时草案记 skipped。"
    result.update(recovery_hint(claim, meta))
    if result["claim"].get("run_id") == run:
        result["claim"].pop("run_id", None)
    reads = {}
    if args.role == "qa":
        if claim.get("qa_policy"):
            import qa_paths
            pin = qa_paths.policy_pin(item)
            if not pin or claim["qa_policy"] != dict(sha=pin[0], digest=pin[1]):
                raise ValueError("QA policy changed after claim")
            result["qa_policy"] = claim["qa_policy"]
            if claim.get("qa_guide"):
                result["qa_guidance"] = claim["qa_guide"]
        if getattr(args, "doki_repo", None):
            from instructions import doki_qa_guide
            interpreter = Path(sys.executable).stem if sys.platform == "win32" else Path(sys.executable).name
            guide = doki_qa_guide(item, claim, args.scope, args.doki_repo, Path(__file__).resolve().parent,
                                  context=result, python=interpreter if re.fullmatch(r"python(?:3(?:\.\d+)?)?", interpreter) else "python")
            if guide:
                result["qa_guide"] = guide
        wake = claim.get("dispatch_wake")
        ctrl_id = claim.get("control_issue") or (wake.get("control") if isinstance(wake, dict) else None)
        if isinstance(ctrl_id, str) and ctrl_id:
            reads["control"] = lambda: _control_context(cli, args, ctrl_id, control)
        else:
            result["control_unavailable"] = True
    result.update(compact_metadata(meta, result["claim"]))
    if args.role in ("dev", "testcase", "scan", "review"):
        import work_handoff
        result.update(work_handoff.worker_evidence(args.role, item))
    paths = sorted(_paths(item))
    if paths:
        delta = json.loads(meta["mtw_candidate_files"]).get("rework")
        result["path_count"] = len(paths)
        if isinstance(delta, list) and all(isinstance(p, str) for p in delta):
            result.update(rework_paths=delta[:24], rework_count=len(delta))
        else:
            result.update(paths=paths[:24])
    # Human requests can already carry clarifications on the first ticket.
    # A crashed Run may also have left evidence but no mtw_result.
    if (MANUAL_INTAKE_KEY in meta or "mtw_external_intake" in meta or item.get("pinned_comments")
            or item.get("creator_type") in ("member", "user")
            or meta.get("mtw_native_retry_run") or meta.get("mtw_result")
            or parse_candidate(meta.get("mtw_candidate", ""))):
        reads["discussion"] = lambda: worker_discussion(cli, item, claim)
    # Read independent context in parallel only after ownership is established.
    extra = api.parallel_reads(reads) if len(reads) > 1 and api.is_real_cli(cli) else {k: f() for k, f in reads.items()}
    for fields in extra.values():
        result.update(fields)
    if args.role in ("dev", "review", "testcase", "scan", "qa"):
        from runtime_bundle import installed_home
        from worktree_recovery import sweep
        recovered = sweep(installed_home(__file__), cli, args.scope, exclude=iid)
        if recovered:
            result["local_cleanup"] = recovered
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    for key in ("workspace", "project", "scope", "agent", "issue"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--role", choices=("dev", "testcase", "scan", "review", "qa", "issue"), required=True)
    parser.add_argument("--profile")
    parser.add_argument("--doki-repo", help="本机 Doki 网页 QA 的只读引导仓库，仅用于展示本票专项步骤")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    api.workspace_id.set(args.workspace)
    api.profile.set(args.profile or None)
    try:
        with api.api_session():
            print(json.dumps(context(api.cli, args), ensure_ascii=False, separators=(",", ":")))
    except Exception as error:
        print("Worker context unavailable", type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
