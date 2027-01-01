"""Selective finished-ticket reviews that drive verified workflow improvements."""
from collections import Counter
from datetime import timedelta
import hashlib
import subprocess

from native_contract import RUN_TERMINAL, format_utc
from project_rsi import FIELDS, obj, require, scoped
from resources import save
from run_metrics import failure_class, timestamp
from worker_context import preview

CLOSED = {"done", "cancelled", "canceled"}
WINDOW = 2 * 86400
SLOW = 2 * 3600
PAGE_SIZE = 5
TIMELINE_LIMIT = 30
READ_ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError)
SAMPLE_MODULUS = 10


def validate(value):
    fields = {"conclusion", "modification_review", "recovery_review", "improvement", "validation"}
    require(isinstance(value, dict) and set(value) == fields
            and isinstance(value.get("conclusion"), str)
            and value.get("conclusion") in {"improve", "no_change", "insufficient_evidence", "outside_scope"}
            and all(isinstance(value.get(k), str) and 10 <= len(value[k]) <= 1000
                    for k in fields - {"conclusion"}), "复盘缺少修改、恢复流程评估或改进验证方法")
    return {k: preview(v, 1000) for k, v in value.items()}


def validate_report(answer):
    value = validate(answer.get("retrospective"))
    expected = "patch" if value["conclusion"] == "improve" else "diagnosed"
    require(answer.get("action") == expected and "learning" in answer,
            "允许范围内的改进必须提交工作流补丁和回归测试；无需改进、证据不足或超出允许范围时记录诊断")


def evidence(state, item, runs, data):
    """Elapsed age is a selection signal, never proof of a workflow bottleneck."""
    require(isinstance(runs, list) and all(isinstance(r, dict) and r.get("id")
            and r.get("issue_id") == item["id"] and r.get("workspace_id") == state["workspace"] for r in runs)
            and len({r["id"] for r in runs}) == len(runs), "复盘运行记录范围或编号异常")
    if item.get("status") not in CLOSED or any(r.get("status") not in RUN_TERMINAL for r in runs):
        return None
    # Only this installation's managed execution contributes timing/failure signals.
    workers = {w["id"]: w.get("runtime_id") for pool in state["embedded"]["pools"].values() for w in pool}
    managed = [r for r in runs if r.get("agent_id") in workers
               and r.get("runtime_id") == workers[r["agent_id"]]]
    managed.sort(key=lambda r: (timestamp(r.get("created_at")) or 0, r["id"]))
    created, updated = timestamp(item.get("created_at")), timestamp(item.get("updated_at"))
    elapsed = int(updated - created) if created is not None and updated is not None and updated >= created else None
    work = []
    for r in managed:
        start, end = timestamp(r.get("started_at")), timestamp(r.get("completed_at"))
        if start is not None and end is not None and end >= start:
            work.append(int(end - start))
    prior = [(key, c) for key, c in data["cases"].items() if c.get("issue") == item["id"]
             and c.get("kind") != "retrospective" and c.get("report") and not c.get("report_rejected")]
    prior.sort(key=lambda pair: (pair[1]["at"], pair[0]))
    failed = sum(r.get("status") in {"failed", "timed_out"} for r in managed)
    cancelled = sum(r.get("status") in {"cancelled", "canceled"} for r in managed)
    meta = item.get("metadata") or {}
    reasons = []
    if (elapsed is not None and elapsed >= SLOW) or sum(work) >= SLOW:
        reasons.append("long_duration")
    if failed or cancelled:
        reasons.append("abnormal_runs")
    if prior or meta.get("mtw_qa_retry") or meta.get("mtw_qa_resume") or meta.get("mtw_human_action"):
        reasons.append("recovery_history")
    # A small stable sample catches waste in otherwise successful executions.
    # The snapshot key keeps repeated scans from changing the selection.
    if (not reasons and managed and item["status"] == "done"
            and int(hashlib.sha256(f"{item['id']}:{item.get('created_at')}".encode()).hexdigest(), 16)
            % SAMPLE_MODULUS == 0):
        reasons.append("routine_sample")
    if not reasons:
        return None
    rows = managed if len(managed) <= TIMELINE_LIMIT else managed[:15] + managed[-15:]
    repairs = prior if len(prior) <= 10 else prior[:5] + prior[-5:]
    return dict(purpose="review_and_improve", reasons=reasons, issue_status=item["status"],
                elapsed_to_last_update_seconds=elapsed, measured_run_seconds=sum(work),
                timing_samples=len(work), managed_runs=len(managed), failed_runs=failed, cancelled_runs=cancelled,
                statuses=dict(Counter(r["status"] for r in managed)),
                last_run=managed[-1]["id"] if managed else None,
                timeline=[dict(run=r["id"], agent=r["agent_id"], status=r["status"],
                               created=r.get("created_at"), started=r.get("started_at"),
                               finished=r.get("completed_at"), failure_class=failure_class(r)) for r in rows],
                timeline_truncated=len(rows) < len(managed),
                repairs=[dict(case=key, at=c["at"], action=obj(c.get("report")).get("action"),
                              diagnosis=preview(obj(c.get("report")).get("diagnosis"), 400),
                              application=preview(c.get("application"), 160), resumed=c.get("resumed") is True,
                              outcome=obj(c.get("outcome"))) for key, c in repairs],
                repairs_truncated=len(repairs) < len(prior),
                limitations="updated_at 不是结束时间；运行时长之和可能重叠。等待、非工作时间与数据缺失须单列，不可推断修复因果效果。")


def dispatch(home, state, binding, data, api, now, authorize):
    """Read one rotating page per idle pass; one review per finished execution snapshot."""
    from project_rsi_cases import JOURNAL, case_dir, digest, fingerprint, packet, prepare_candidate, prepare_project_case, trigger_analysis
    import project_rsi_worktrees as repair_git

    offset = data.get("retrospective_offset", 0)
    try:
        page = api("issue", "list", "--project", state["project"], "--status", "done,cancelled",
                   "--updated-since", format_utc(now - timedelta(seconds=WINDOW)),
                   "--fields", FIELDS, "--sort", "updated_at", "--direction", "desc",
                   "--limit", str(PAGE_SIZE), "--offset", str(offset))
        require(isinstance(page, dict) and isinstance(page.get("issues"), list)
                and type(page.get("has_more")) is bool and len(page["issues"]) <= PAGE_SIZE
                and all(isinstance(row, dict) and row.get("id") for row in page["issues"])
                and len({row["id"] for row in page["issues"]}) == len(page["issues"]),
                "结束工单清单不完整")
    except READ_ERRORS:
        return dict(deferred="closed_inventory_unavailable")
    data["retrospective_offset"] = offset + len(page["issues"]) if page["has_more"] and page["issues"] else 0
    if any((updated := timestamp(row.get("updated_at"))) is not None and now.timestamp() - updated > WINDOW
           for row in page["issues"]):
        data["retrospective_offset"] = 0  # Sorted history has passed the review window; revisit recent closures.
    save(home / JOURNAL, data)
    for row in page["issues"]:
        if not scoped(row, state) or row.get("status") not in CLOSED:
            continue
        updated = timestamp(row.get("updated_at"))
        if updated is None or not 0 <= now.timestamp() - updated <= WINDOW:
            continue
        prior = [c for c in data["cases"].values()
                 if c.get("kind") == "retrospective" and c.get("issue") == row["id"]]
        # One accepted review per original issue, even if comments, metadata or a
        # reopen/close cycle change its execution snapshot. Failed starts retain
        # the bounded retry budget across those changes.
        if any((c.get("report") and not c.get("report_rejected"))
               or c.get("status") in {"reserved", "running", "reviewed", "improved", "needs_maintainer"}
               for c in prior):
            continue
        if len(prior) >= 3 or any(now.timestamp() - c["at"] < 3600 for c in prior):
            continue
        try:
            item = api("issue", "get", row["id"])
            if item.get("id") != row["id"] or not scoped(item, state) or item.get("status") not in CLOSED:
                continue
            updated = timestamp(item.get("updated_at"))
            if updated is None or not 0 <= now.timestamp() - updated <= WINDOW:
                continue
            runs = api("issue", "runs", item["id"])
            review = evidence(state, item, runs, data)
            if not review:
                continue
            identity = digest([item["id"], item["status"], review["last_run"], fingerprint(item)])
            body = packet(state, item, api)
            if body.get("active_runs") or body["fingerprint"] != fingerprint(item):
                continue
        except READ_ERRORS:
            continue  # Partial evidence cannot authorize a review; retry on the next rotation.
        key = digest([identity, now.isoformat()])[:32]
        root = case_dir(home, key)
        authorize()
        fresh = api("issue", "get", item["id"])
        if not scoped(fresh, state) or fresh.get("revision") != item.get("revision") or fingerprint(fresh) != fingerprint(item):
            continue
        root.mkdir(parents=True, exist_ok=False)
        try:
            base = prepare_candidate(binding, root, authorize)
        except repair_git.SourceNotReady as error:
            root.rmdir()
            return dict(deferred=str(error), issue=item["identifier"])
        body.update(case=key, cause="finished_ticket_review", mode="retrospective", retrospective=review,
                    candidate=str(repair_git.candidate(root)), source=binding["source"])
        save(root / "context.json", body)
        case = dict(kind="retrospective", review_identity=identity, issue=item["id"], identifier=item["identifier"],
                    fingerprint=fingerprint(item), at=int(now.timestamp()), status="reserved", packet=body,
                    base=base, budget="retrospective")
        data["cases"][key] = case
        save(home / JOURNAL, data)
        prepare_project_case(home, state, binding, data, key, item, api, authorize)
        trigger_analysis(home, data, case, api, binding["engineer"]["rule"])
        return dict(created=item["identifier"], case=key, reasons=review["reasons"])
    return None


def summaries(data):
    latest = {}
    rows = [(key, case) for key, case in data["cases"].items() if case.get("kind") == "retrospective"]
    for key, case in sorted(rows, key=lambda pair: (pair[1]["at"], pair[1].get("attempt", 0), pair[0])):
        latest[case.get("review_identity", key)] = case
    cases = list(latest.values())  # A failed first draft is not a pending improvement after its revision succeeds.
    completed = {"reviewed", "improved"}
    return dict(total=len(cases), completed=sum(c.get("status") in completed for c in cases),
                improved=sum(c.get("status") == "improved" for c in cases),
                needs_maintainer=sum(c.get("status") == "needs_maintainer" for c in cases),
                pending=sum(c.get("status") not in completed for c in cases),
                recent=[dict(issue=c["identifier"], at=c["at"], status=c["status"],
                             application=c.get("application"), review=c["report"]["retrospective"])
                        for c in sorted(cases, key=lambda c: c["at"], reverse=True)
                        if c.get("report", {}).get("retrospective")][:5])
