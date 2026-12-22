"""Core OTW dispatcher: reconciles Orca orchestration workers, advances GitHub issue stages, patrols branch CI, and enforces work windows."""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from contracts import (
    ATTEMPT_LABELS,
    CI_POLL_COOLDOWN_SECONDS,
    DEFAULT_CONCURRENCY,
    DEPLOY_WAIT_COOLDOWN_SECONDS,
    FAILURE_BUDGET,
    LABEL_NEED_HUMAN,
    LABEL_REGRESSION,
    QA_DEPLOY_WAIT_BUDGET,
    SOURCE_CI,
    STAGE_CI,
    STAGE_DELIVER,
    STAGE_IN_PROGRESS,
    STAGE_LABELS,
    STAGE_REVIEW,
    STAGE_TO_ROLE,
    STAGE_TODO,
    STAGE_VERIFY_1,
    STAGE_VERIFY_2,
    TRANSITIONS,
    TYPE_CI_REPAIR,
    TYPE_QA_SESSION,
    encode_meta_comment,
    extract_worker_output_text,
    format_issue_title,
    format_utc,
    issue_matches_scope,
    parse_utc,
    parse_worker_result,
    render_template,
)
from feishu_notify import send_notification
from finding_intake import intake_allowed
from github_api import GitHubClient
from issue_workspace import ensure_issue_worktree
from orca_cli import OrcaClient
from state_store import (
    SKILL_ROOT,
    load_config,
    load_runtime_state,
    save_runtime_state,
    state_lock,
)
from work_window import load_work_window, tick_work_window

STAGE_PRIORITY = {
    STAGE_VERIFY_2: 0,
    STAGE_CI: 1,
    STAGE_DELIVER: 2,
    STAGE_VERIFY_1: 3,
    STAGE_REVIEW: 4,
    STAGE_TODO: 5,
}


def _issue_stage(issue: dict[str, Any]) -> str | None:
    stages = [lbl for lbl in (issue.get("label_names") or []) if lbl in STAGE_LABELS]
    if len(stages) == 1:
        return stages[0]
    if len(stages) > 1:
        return "CONFLICT"
    return None


def _issue_attempts(issue: dict[str, Any]) -> int:
    for lbl in issue.get("label_names") or []:
        if lbl.startswith("otw:attempt:"):
            tail = lbl.split(":")[-1]
            if tail.isdigit():
                return int(tail)
    return 0


def _effective_concurrency(config: dict[str, Any], state: dict[str, Any], role: str, now_utc: datetime) -> int:
    base = int((config.get("concurrency") or {}).get(role, DEFAULT_CONCURRENCY))
    limit_rec = (state.get("worker_limits") or {}).get(role)
    if isinstance(limit_rec, dict) and limit_rec.get("until"):
        try:
            if now_utc < parse_utc(limit_rec["until"]):
                return max(0, min(base, int(limit_rec["slots"])))
        except (ValueError, TypeError):
            pass
    return base


def _render_worker_spec(
    role: str,
    config: dict[str, Any],
    issue: dict[str, Any],
    entry: dict[str, Any],
    ticket: str,
    scripts_dir: Path,
    templates_dir: Path,
) -> str:
    tmpl_name = f"{role}-worker.tmpl"
    tmpl_path = templates_dir / tmpl_name
    template = tmpl_path.read_text(encoding="utf-8") if tmpl_path.is_file() else (
        "Role: __ROLE__\nIssue: #__ISSUE__ __TITLE__\nStage: __STAGE__\nTicket: __TICKET__\n"
    )
    ws = entry.get("workspace") or {}
    replacements = {
        "__ROLE__": role,
        "__REPOSITORY__": config["repository"],
        "__BRANCH__": config["branch"],
        "__SCOPE__": config["scope"],
        "__STATE_DIR__": config["state_dir"],
        "__SCRIPTS__": str(scripts_dir),
        "__ISSUE__": str(issue["number"]),
        "__TITLE__": issue.get("title", ""),
        "__ISSUE_URL__": issue.get("url", ""),
        "__STAGE__": entry.get("stage") or "",
        "__TICKET__": ticket,
        "__WORKTREE__": ws.get("path", ""),
        "__LOCAL_BRANCH__": ws.get("branch", ""),
        "__REMOTE_BRANCH__": ws.get("remote", ""),
        "__BASE_SHA__": ws.get("base_sha", ""),
        "__TECH_LEAD__": config.get("tech_lead", ""),
        "__CI_MODE__": (config.get("ci_policy") or {}).get("ci_mode", "configured"),
        "__MERGE_POLICY__": config.get("merge_policy", "manual"),
    }
    return render_template(template, replacements)


def _apply_stage_labels(gh: GitHubClient, issue: dict[str, Any], next_stage: str | None, *, add_extra: list[str] = (), attempts: int | None = None) -> None:
    current_labels = set(issue.get("label_names") or [])
    remove = [lbl for lbl in STAGE_LABELS if lbl in current_labels and lbl != next_stage]
    add: list[str] = []
    if next_stage and next_stage not in current_labels:
        add.append(next_stage)
    for extra in add_extra:
        if extra not in current_labels:
            add.append(extra)
    if attempts is not None:
        target_attempt = f"otw:attempt:{min(attempts, FAILURE_BUDGET)}"
        for lbl in ATTEMPT_LABELS:
            if lbl in current_labels and lbl != target_attempt:
                remove.append(lbl)
        if target_attempt not in current_labels:
            add.append(target_attempt)
    if add or remove:
        gh.edit_issue_labels(issue["number"], add=add, remove=remove)


def _mark_need_human(home: Path, gh: GitHubClient, config: dict[str, Any], issue: dict[str, Any], reason: str, detail: str = "", *, orca: OrcaClient | None = None) -> None:
    if LABEL_NEED_HUMAN not in (issue.get("label_names") or []):
        gh.edit_issue_labels(issue["number"], add=[LABEL_NEED_HUMAN])
    gh.comment_issue(
        issue["number"],
        f"**[OTW 需要人工介入]** 原因：`{reason}`\n\n{detail}".strip(),
        meta={"event": "need_human", "reason": reason, "scope": config["scope"]},
    )
    send_notification(
        home,
        event="need_human",
        lines=[
            f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
            f"**工单**：#{issue['number']} {issue.get('title', '')}",
            f"**原因**：`{reason}`",
            f"**详情**：{detail or '请查看 GitHub 工单评论'}",
            f"**链接**：{issue.get('url', '')}",
        ],
        dedupe_key=f"need_human:{issue['number']}:{reason}",
        orca=orca,
    )


def _persist_runtime_state(home: Path, scope: str, state: dict[str, Any]) -> None:
    """Atomically merge concurrent receipt/limit/pause updates from disk before saving runtime state."""
    with state_lock(home):
        disk = load_runtime_state(home, scope)
        for num_str, disk_entry in (disk.get("issues") or {}).items():
            if not isinstance(disk_entry, dict):
                continue
            mem_entry = state.setdefault("issues", {}).get(num_str)
            if isinstance(mem_entry, dict):
                for receipt_key in ("tested", "published", "merged", "verified"):
                    if receipt_key in disk_entry and receipt_key not in mem_entry:
                        mem_entry[receipt_key] = disk_entry[receipt_key]
        if disk.get("merge_slot") and not state.get("merge_slot"):
            state["merge_slot"] = disk["merge_slot"]
        if disk.get("worker_limits") and not state.get("worker_limits"):
            state["worker_limits"] = disk["worker_limits"]
        save_runtime_state(home, state)


def _read_worker_text(orca: OrcaClient, dispatch_id: str) -> str:
    if hasattr(orca, "worker_read_all_text"):
        return orca.worker_read_all_text(dispatch_id)
    return extract_worker_output_text(orca.worker_read(dispatch_id))


def reconcile_active_workers(
    home: Path,
    config: dict[str, Any],
    state: dict[str, Any],
    open_by_num: dict[int, dict[str, Any]],
    gh: GitHubClient,
    orca: OrcaClient,
    now_utc: datetime,
) -> list[dict[str, Any]]:
    """Inspect active Orca dispatches, apply structured worker results, and guard against unverifiable liveness."""
    events: list[dict[str, Any]] = []
    has_remote = any(
        isinstance(cfg, dict) and cfg.get("on_server")
        for cfg in (config.get("role_models") or {}).values()
    )
    try:
        worker_rows = orca.worker_list(run_id=state.get("orchestration_run_id"), include_remote=has_remote)
    except TypeError:
        worker_rows = orca.worker_list(run_id=state.get("orchestration_run_id"))
    live_workers = {
        w.get("dispatchId") or w.get("id"): w
        for w in worker_rows
        if isinstance(w, dict) and (w.get("dispatchId") or w.get("id"))
    }

    # Sync any receipts written directly to state.json by verify_gate.py while workers ran.
    disk_snapshot = load_runtime_state(home, config["scope"])
    for num_str, disk_entry in (disk_snapshot.get("issues") or {}).items():
        if isinstance(disk_entry, dict) and num_str in (state.get("issues") or {}):
            for rk in ("tested", "published", "merged", "verified", "workspace"):
                if rk in disk_entry:
                    state["issues"][num_str][rk] = disk_entry[rk]

    for num_str, entry in list((state.get("issues") or {}).items()):
        active = entry.get("active_worker")
        if not isinstance(active, dict):
            continue
        issue_num = int(num_str)
        issue = open_by_num.get(issue_num)
        if not issue:
            entry["active_worker"] = None
            continue

        dispatch_id = active.get("dispatch_id")
        role = active.get("role")
        ticket = active.get("ticket")
        origin_stage = active.get("stage") or _issue_stage(issue)
        worker_info = live_workers.get(dispatch_id)
        if worker_info is None and dispatch_id:
            try:
                worker_info = orca.worker_show(dispatch_id)
            except Exception:
                worker_info = None

        # Real `orca orchestration worker-list/worker-show --json` uses `state` ("running", "succeeded", "failed").
        raw_state = (worker_info or {}).get("state") or (worker_info or {}).get("status") or "unknown"
        task_state = str(raw_state).lower()
        liveness = str((worker_info or {}).get("liveness") or "").lower()
        stop_reason = str((worker_info or {}).get("stopReason") or "").lower()

        if task_state in ("running", "working", "queued", "starting", "pending", "in_progress", "dispatched") and stop_reason != "lost":
            continue

        # Read bounded transcript/output across pages.
        output_text = ""
        if dispatch_id:
            try:
                output_text = _read_worker_text(orca, dispatch_id)
            except Exception:
                output_text = ""

        parsed = parse_worker_result(output_text)
        settled_ok = task_state in ("succeeded", "settled", "completed", "done")

        # Safety rule: never auto-retry on lost / unverifiable liveness when worker did not settle cleanly.
        if not settled_ok and parsed is None and (liveness == "unverifiable" or task_state == "lost" or stop_reason == "lost"):
            entry["active_worker"] = None
            _mark_need_human(
                home, gh, config, issue, "worker_liveness_unverifiable",
                f"Dispatch `{dispatch_id}` 状态为 `{task_state}` / liveness=`{liveness}`，已停止自动重试以防并发写冲突。",
                orca=orca,
            )
            events.append({"issue": issue_num, "action": "escalate_unverifiable", "dispatch_id": dispatch_id})
            continue

        # Best-effort release reclaimable worker terminal resource after reading transcript.
        if dispatch_id and hasattr(orca, "worker_release"):
            term_state = str((worker_info or {}).get("terminalState") or "").lower()
            next_hint = str((worker_info or {}).get("next") or "")
            if term_state == "reclaimable" or "worker-release" in next_hint:
                try:
                    orca.worker_release(dispatch_id)
                except Exception:
                    pass

        entry["active_worker"] = None
        if not parsed or (parsed.get("ticket") and parsed.get("ticket") != ticket):
            _mark_need_human(
                home, gh, config, issue, "unrecognized_worker_result",
                f"Worker `{role}` (`{dispatch_id}`) 已结束但未返回匹配票据 `{ticket}` 的 `OTW_WORKER_RESULT`。",
                orca=orca,
            )
            events.append({"issue": issue_num, "action": "unrecognized_result", "dispatch_id": dispatch_id})
            continue

        outcome = str(parsed["outcome"]).strip().lower()
        key = f"{role}:{outcome}"
        transition = TRANSITIONS.get(key)
        if not transition:
            _mark_need_human(
                home, gh, config, issue, "invalid_transition",
                f"Worker 返回了未注册的转移 `{key}`。",
                orca=orca,
            )
            events.append({"issue": issue_num, "action": "invalid_transition", "key": key})
            continue

        required_stages = transition.get("requires")
        if required_stages and origin_stage not in required_stages:
            _mark_need_human(
                home, gh, config, issue, "stage_precondition_mismatch",
                f"转移 `{key}` 要求前置阶段为 `{required_stages}`，当前实际阶段为 `{origin_stage}`。",
                orca=orca,
            )
            events.append({"issue": issue_num, "action": "precondition_mismatch", "key": key, "stage": origin_stage})
            continue

        entry["last_outcome"] = outcome

        # Record structured evidence payloads if supplied by worker (preserving verify_gate on-disk receipts).
        if transition.get("evidence") == "candidate" and isinstance(parsed.get("candidate"), dict):
            entry["candidate"] = parsed["candidate"]
        elif transition.get("evidence") == "review":
            entry["review"] = {"ticket": ticket, "approved_at": format_utc(now_utc), "summary": parsed.get("summary", "")}
        elif transition.get("evidence") == "tested" and isinstance(parsed.get("tested"), dict):
            entry["tested"] = parsed["tested"]
        elif transition.get("evidence") == "published" and isinstance(parsed.get("published"), dict):
            entry["published"] = parsed["published"]
        elif transition.get("evidence") == "merged" and isinstance(parsed.get("merged"), dict):
            entry["merged"] = parsed["merged"]

        if transition.get("human"):
            _mark_need_human(home, gh, config, issue, parsed.get("reason") or f"{role}_reported_human", parsed.get("summary", ""), orca=orca)
            events.append({"issue": issue_num, "action": "need_human", "role": role})
            continue

        if transition.get("wait"):
            wait_kind = transition["wait"]
            if wait_kind == "deploy":
                waits = int(entry.get("deploy_wait_count") or 0) + 1
                entry["deploy_wait_count"] = waits
                if waits >= QA_DEPLOY_WAIT_BUDGET:
                    _mark_need_human(
                        home, gh, config, issue, "qa_deploy_wait_budget_exhausted",
                        f"QA 等待测试环境部署同步已达上限 ({waits}/{QA_DEPLOY_WAIT_BUDGET})：{parsed.get('summary', '')}",
                        orca=orca,
                    )
                    events.append({"issue": issue_num, "action": "deploy_wait_exhausted"})
                    continue
                _apply_stage_labels(gh, issue, STAGE_TODO)
                entry["stage"] = STAGE_TODO
                entry["wait_reason"] = "deploy"
                entry["cooldown_until"] = format_utc(now_utc + timedelta(seconds=DEPLOY_WAIT_COOLDOWN_SECONDS))
            elif wait_kind == "merge" and parsed.get("reason") in ("merge_policy_manual", "no_authorized_auto_merge_verify"):
                entry["wait_reason"] = "merge_manual"
                send_notification(
                    home,
                    event="manual_merge",
                    lines=[
                        f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
                        f"**工单**：#{issue_num} {issue.get('title', '')}",
                        f"**PR**：{parsed.get('pr_url') or (entry.get('published') or {}).get('pr_url', '')}",
                        f"**说明**：CI 已通过，当前策略为 `{parsed.get('reason')}`，请人工审查并合并。",
                    ],
                    dedupe_key=f"manual_merge:{issue_num}",
                    orca=orca,
                )
            else:
                entry["wait_reason"] = wait_kind
                entry["cooldown_until"] = format_utc(now_utc + timedelta(seconds=CI_POLL_COOLDOWN_SECONDS))
            events.append({"issue": issue_num, "action": f"wait:{wait_kind}"})
            continue

        if transition.get("close"):
            _apply_stage_labels(gh, issue, None)
            gh.close_issue(issue_num, comment=f"**[OTW 完成]** {parsed.get('summary') or '已通过验收并关闭。'}")
            entry["stage"] = "done"
            entry.pop("wait_reason", None)
            entry.pop("cooldown_until", None)
            entry["closed_at"] = format_utc(now_utc)
            events.append({"issue": issue_num, "action": "closed", "role": role})
            continue

        attempts = _issue_attempts(issue)
        if transition.get("failure"):
            attempts += 1
            if attempts >= FAILURE_BUDGET:
                _apply_stage_labels(gh, issue, transition["stage"], attempts=attempts)
                _mark_need_human(
                    home, gh, config, issue, "failure_budget_exhausted",
                    f"连续失败/驳回已达上限 ({attempts}/{FAILURE_BUDGET})：{parsed.get('summary', '')}",
                    orca=orca,
                )
                entry["stage"] = transition["stage"]
                events.append({"issue": issue_num, "action": "budget_exhausted"})
                continue

        extra = [transition["add_label"]] if transition.get("add_label") else []
        next_stage = transition["stage"]
        _apply_stage_labels(gh, issue, next_stage, add_extra=extra, attempts=attempts if transition.get("failure") else None)
        entry["stage"] = next_stage
        entry.pop("wait_reason", None)
        entry.pop("cooldown_until", None)
        if parsed.get("summary"):
            gh.comment_issue(
                issue_num,
                f"**[OTW {role} -> {next_stage}]** {parsed['summary']}",
                meta={"role": role, "outcome": outcome, "ticket": ticket, "next_stage": next_stage},
            )
        events.append({"issue": issue_num, "action": "transition", "role": role, "to": next_stage})

    return events


def reconcile_manual_merges(
    home: Path,
    config: dict[str, Any],
    state: dict[str, Any],
    open_by_num: dict[int, dict[str, Any]],
    gh: GitHubClient,
    orca: OrcaClient,
    now_utc: datetime,
) -> list[dict[str, Any]]:
    """Zero-token poll of PRs awaiting manual merge so post-merge stage2/closure advances automatically."""
    events: list[dict[str, Any]] = []
    for num_str, entry in list((state.get("issues") or {}).items()):
        if not isinstance(entry, dict) or entry.get("wait_reason") != "merge_manual":
            continue
        issue_num = int(num_str)
        issue = open_by_num.get(issue_num)
        if not issue or _issue_stage(issue) != STAGE_CI:
            continue
        pub = entry.get("published") or {}
        pr_number = pub.get("pr_number")
        if not pr_number:
            continue
        try:
            pr = gh.get_pr(int(pr_number))
        except Exception:
            continue
        pr_state = str(pr.get("state") or "").upper()
        if pr_state == "MERGED":
            entry.pop("wait_reason", None)
            entry.pop("cooldown_until", None)
            head_sha = pub.get("head_sha")
            merge_sha = (pr.get("mergeCommit") or {}).get("oid") or pr.get("headRefOid") or head_sha
            fast_forward = bool(merge_sha and head_sha and merge_sha == head_sha)
            entry["merged"] = {
                "pr_number": int(pr_number),
                "merge_sha": merge_sha,
                "fast_forward": fast_forward,
                "merged_at": format_utc(now_utc),
            }
            if fast_forward:
                _apply_stage_labels(gh, issue, None)
                gh.close_issue(issue_num, comment=f"**[OTW 完成]** PR #{pr_number} 已人工快进合并，自动关闭工单。")
                entry["stage"] = "done"
                entry["closed_at"] = format_utc(now_utc)
                events.append({"issue": issue_num, "action": "manual_merge_closed", "pr": pr_number})
            else:
                _apply_stage_labels(gh, issue, STAGE_VERIFY_2)
                entry["stage"] = STAGE_VERIFY_2
                gh.comment_issue(
                    issue_num,
                    f"**[OTW manual-merge -> {STAGE_VERIFY_2}]** 检测到 PR #{pr_number} 已人工合并 (`{merge_sha}`)，进入合并后目标分支复验。",
                    meta={"event": "manual_merge_detected", "pr_number": pr_number, "merge_sha": merge_sha},
                )
                events.append({"issue": issue_num, "action": "manual_merge_stage2", "pr": pr_number})
        elif pr_state == "CLOSED":
            entry.pop("wait_reason", None)
            _mark_need_human(
                home, gh, config, issue, "pr_closed_without_merge",
                f"等待人工合并期间 PR #{pr_number} 被关闭且未合并。",
                orca=orca,
            )
            events.append({"issue": issue_num, "action": "manual_merge_pr_closed", "pr": pr_number})
    return events


def patrol_branch_ci(
    home: Path,
    config: dict[str, Any],
    state: dict[str, Any],
    open_issues: list[dict[str, Any]],
    gh: GitHubClient,
    *,
    now_utc: datetime,
) -> dict[str, Any] | None:
    """Detect failed push workflow runs on target branch and file a single deduplicated CI repair issue."""
    allowed, _ = intake_allowed(home, now=now_utc)
    if not allowed:
        return None
    runs = gh.list_workflow_runs(branch=config["branch"], event="push", limit=10)
    if not runs:
        return None
    latest = runs[0]
    run_id = latest.get("databaseId")
    if latest.get("status") != "completed" or latest.get("conclusion") != "failure":
        return None
    patrol = state.setdefault("ci_patrol", {"last_checked_sha": None, "reported_runs": []})
    if run_id in (patrol.get("reported_runs") or []):
        return None
    # Check if an open CI repair issue already exists for this suite's scope.
    if any(
        TYPE_CI_REPAIR in (i.get("label_names") or []) and issue_matches_scope(i, config.get("scope"))
        for i in open_issues
    ):
        return None

    head_sha = latest.get("headSha", "")
    title = format_issue_title("ci", f"{config['branch']} 分支 CI 失败 ({latest.get('name') or 'workflow'})")
    meta = encode_meta_comment({"scope": config["scope"], "source": "ci", "kind": "ci", "run_id": run_id})
    body = (
        f"目标分支 `{config['branch']}` 的 push CI 失败。\n\n"
        f"- Workflow: `{latest.get('name')}`\n"
        f"- Run ID: `{run_id}`\n"
        f"- Commit: `{head_sha}`\n"
        f"- URL: {latest.get('url', '')}\n\n"
        f"{meta}"
    )
    created = gh.create_issue(
        title=title,
        body=body,
        labels=[TYPE_CI_REPAIR, SOURCE_CI, STAGE_TODO, "otw:attempt:0"],
    )
    patrol.setdefault("reported_runs", []).append(run_id)
    patrol["reported_runs"] = patrol["reported_runs"][-50:]
    patrol["last_checked_sha"] = head_sha
    return {"created_ci_issue": created["number"], "run_id": run_id, "head_sha": head_sha}


def select_dispatchable_issues(
    open_issues: list[dict[str, Any]],
    state: dict[str, Any],
    config: dict[str, Any],
    *,
    drain_locked: set[int] | None = None,
    now_utc: datetime | None = None,
) -> list[tuple[int, str, dict[str, Any]]]:
    """Return sorted (priority, stage, issue) tuples eligible for worker dispatch."""
    excluded = set(config.get("excluded_labels") or ["ai-fix"])
    scope = config.get("scope")
    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    for issue in open_issues:
        num = int(issue["number"])
        labels = set(issue.get("label_names") or [])
        if not any(lbl.startswith("otw:type:") for lbl in labels):
            continue
        if not issue_matches_scope(issue, scope):
            continue
        if labels & excluded or LABEL_NEED_HUMAN in labels:
            continue
        if drain_locked is not None and num not in drain_locked:
            continue
        entry = (state.get("issues") or {}).get(str(num)) or {}
        if entry.get("active_worker"):
            continue
        if now_utc is not None and entry.get("cooldown_until"):
            try:
                if now_utc < parse_utc(entry["cooldown_until"]):
                    continue
            except ValueError:
                pass
        stage = _issue_stage(issue)
        if stage in (None, STAGE_IN_PROGRESS, "CONFLICT"):
            continue
        if stage == STAGE_CI and entry.get("wait_reason") == "merge_manual":
            continue
        prio = STAGE_PRIORITY.get(stage, 99)
        candidates.append((prio, num, stage, issue))
    candidates.sort(key=lambda row: (row[0], row[1]))
    return [(row[0], row[2], row[3]) for row in candidates]


def _has_manual_merge_activity(state: dict[str, Any], gh: GitHubClient) -> bool:
    for entry in (state.get("issues") or {}).values():
        if not isinstance(entry, dict) or entry.get("wait_reason") != "merge_manual":
            continue
        pr_num = (entry.get("published") or {}).get("pr_number")
        if not pr_num:
            continue
        try:
            pr = gh.get_pr(int(pr_num))
        except Exception:
            continue
        if str(pr.get("state") or "").upper() in ("MERGED", "CLOSED"):
            return True
    return False


def run_precheck(home: Path, *, gh: GitHubClient | None = None, orca: OrcaClient | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Fast zero-token check returning whether a dispatch pass has actionable work."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    ww = load_work_window(home)
    win = ww.get("window")
    if isinstance(win, dict) and win.get("state") == "paused":
        return {"should_run": False, "reason": "work_window_paused"}

    open_issues = gh.list_issues(state="open", limit=1000)
    has_active_workers = any(
        isinstance(e.get("active_worker"), dict) for e in (state.get("issues") or {}).values()
    )
    drain_locked = set(win.get("locked_issues") or []) if (isinstance(win, dict) and win.get("mode") == "drain" and win.get("state") == "armed") else None
    dispatchable = select_dispatchable_issues(open_issues, state, config, drain_locked=drain_locked, now_utc=now_utc)
    manual_merge_ready = _has_manual_merge_activity(state, gh)
    if has_active_workers or dispatchable or manual_merge_ready:
        return {
            "should_run": True,
            "active_workers": has_active_workers,
            "dispatchable_count": len(dispatchable),
            "manual_merge_ready": manual_merge_ready,
        }
    return {"should_run": False, "reason": "idle_queue"}


def run_pass(
    home: Path,
    *,
    dry_run: bool = False,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Execute one full deterministic dispatch cycle."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    orca = orca or OrcaClient(cwd=config["repo_dir"])

    scripts_dir = Path(config.get("release_scripts_dir") or (SKILL_ROOT / "scripts"))
    templates_dir = Path(config.get("release_templates_dir") or (SKILL_ROOT / "templates"))

    with state_lock(home, name="dispatch.lock"):
        state = load_runtime_state(home, config["scope"])
        open_issues = gh.list_issues(state="open", limit=1000)
        open_by_num = {int(i["number"]): i for i in open_issues}

        # 1. Reconcile active Orca workers and any manually-merged PRs first.
        reconciled = [] if dry_run else reconcile_active_workers(home, config, state, open_by_num, gh, orca, now_utc)
        manual_events = [] if dry_run else reconcile_manual_merges(home, config, state, open_by_num, gh, orca, now_utc)
        if manual_events:
            reconciled.extend(manual_events)
        if reconciled:
            if not dry_run:
                _persist_runtime_state(home, config["scope"], state)
            open_issues = gh.list_issues(state="open", limit=1000)
            open_by_num = {int(i["number"]): i for i in open_issues}

        # 2. Evaluate work window / drain / auto-pause.
        ww_status = tick_work_window(home, open_issues=open_issues, runtime_state=state, orca=orca, now=now_utc, notify=not dry_run)
        if ww_status["phase"] == "paused":
            state["heartbeats"]["dispatch"] = format_utc(now_utc)
            if not dry_run:
                _persist_runtime_state(home, config["scope"], state)
            return {"status": "paused", "work_window": ww_status, "reconciled": reconciled, "dispatched": []}

        ww = load_work_window(home)
        win = ww.get("window")
        drain_locked = set(win.get("locked_issues") or []) if (isinstance(win, dict) and win.get("mode") == "drain" and win.get("state") == "armed") else None

        # 3. Patrol target branch CI (skipped automatically during drain/outside window).
        ci_event = None if dry_run else patrol_branch_ci(home, config, state, open_issues, gh, now_utc=now_utc)
        if ci_event:
            open_issues = gh.list_issues(state="open", limit=1000)

        # 4. Count active workers per role to respect concurrency limits.
        running_by_role: dict[str, int] = {}
        for entry in (state.get("issues") or {}).values():
            aw = entry.get("active_worker")
            if isinstance(aw, dict) and aw.get("role"):
                running_by_role[aw["role"]] = running_by_role.get(aw["role"], 0) + 1

        # Ensure an orchestration Run exists for grouping this project's workers.
        if not dry_run and not state.get("orchestration_run_id"):
            try:
                created_run = orca.run_create(f"otw:{config['repository']}:{config['branch']}")
                state["orchestration_run_id"] = created_run.get("runId") or created_run.get("id")
            except Exception:
                pass

        # 5. Dispatch highest-priority eligible issues.
        dispatched: list[dict[str, Any]] = []
        for _, stage, issue in select_dispatchable_issues(open_issues, state, config, drain_locked=drain_locked, now_utc=now_utc):
            num = int(issue["number"])
            labels = set(issue.get("label_names") or [])
            role = "qa" if (stage == STAGE_TODO and TYPE_QA_SESSION in labels) else STAGE_TO_ROLE.get(stage)
            if not role:
                continue
            # Merge slot gate: only one STAGE_CI worker merges at a time when merge_policy=auto.
            if stage == STAGE_CI and state.get("merge_slot") and state["merge_slot"].get("issue_number") != num:
                continue

            limit = _effective_concurrency(config, state, role, now_utc)
            if running_by_role.get(role, 0) >= limit:
                continue

            entry = state.setdefault("issues", {}).setdefault(str(num), {"issue_number": num, "stage": stage})
            entry["stage"] = stage
            ticket = f"{int(now_utc.timestamp())}.{uuid.uuid4().hex[:8]}.{role}"

            if not dry_run:
                role_cfg = (config.get("role_models") or {}).get(role) or {}
                on_server = role_cfg.get("on_server")
                create_repo = None
                create_name = None
                create_base = None

                if on_server:
                    # Paired server execution: reuse recorded remote workspace or create a remote top-level worktree.
                    remote_ws = (entry.get("remote_workspaces") or {}).get(on_server)
                    if remote_ws:
                        ws_selector = remote_ws
                    else:
                        ws_selector = "new-top-level"
                        create_repo = role_cfg.get("remote_repo") or (
                            f"id:{config['orca_repo_id']}" if config.get("orca_repo_id") else None
                        )
                        create_name = f"otw-issue-{num}"
                        create_base = config["branch"] if role in ("dev", "review", "verify") else None
                elif role in ("dev", "review", "verify"):
                    ws = ensure_issue_worktree(
                        config["repo_dir"],
                        config,
                        num,
                        issue.get("title", ""),
                        existing_record=entry.get("workspace"),
                        orca=orca,
                        refresh_base=(role == "dev" and entry.get("last_outcome") == "outdated"),
                    )
                    entry["workspace"] = ws
                    ws_selector = f"id:{ws['orca_worktree_id']}" if ws.get("orca_worktree_id") else f"path:{ws['path']}"
                else:
                    # Local read-only QA runs in the existing repository checkout without creation flags.
                    ws_selector = f"path:{config['repo_dir']}"

                spec = _render_worker_spec(role, config, issue, entry, ticket, scripts_dir, templates_dir)
                agent_id = role_cfg.get("agent") or config.get("default_agent") or "codex"
                model_id = role_cfg.get("model")
                effort_level = role_cfg.get("effort") if model_id else None

                start_res = orca.worker_start(
                    spec=spec,
                    agent=agent_id,
                    worktree=ws_selector,
                    task_title=f"otw-{role}-#{num}",
                    repo=create_repo,
                    name=create_name,
                    base_branch=create_base,
                    model=model_id,
                    effort=effort_level,
                    on_server=on_server,
                    run_id=state.get("orchestration_run_id"),
                )
                if on_server and isinstance(start_res, dict) and start_res.get("workspace"):
                    entry.setdefault("remote_workspaces", {})[on_server] = start_res["workspace"]
                dispatch_id = start_res.get("dispatchId") or start_res.get("id") or f"disp-{uuid.uuid4().hex[:8]}"
                entry["active_worker"] = {
                    "dispatch_id": dispatch_id,
                    "role": role,
                    "stage": stage,
                    "ticket": ticket,
                    "agent": agent_id,
                    "started_at": format_utc(now_utc),
                }
                # Persist immediately after worker launch so a later error never orphans the live dispatch!
                _persist_runtime_state(home, config["scope"], state)
                if stage == STAGE_TODO:
                    _apply_stage_labels(gh, issue, STAGE_IN_PROGRESS)
                    entry["stage"] = STAGE_IN_PROGRESS
                    _persist_runtime_state(home, config["scope"], state)

            running_by_role[role] = running_by_role.get(role, 0) + 1
            dispatched.append({"issue": num, "role": role, "stage": stage, "ticket": ticket, "dry_run": dry_run})

        state["heartbeats"]["dispatch"] = format_utc(now_utc)
        if not dry_run:
            _persist_runtime_state(home, config["scope"], state)

    return {
        "status": "ok",
        "work_window": ww_status,
        "reconciled": reconciled,
        "ci_patrol": ci_event,
        "dispatched": dispatched,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW core dispatcher for Orca + GitHub Issues.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--precheck", action="store_true", help="Exit 0 if actionable work exists, 1 if idle")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    home = Path(args.state_dir).expanduser().resolve()
    if args.precheck:
        res = run_precheck(home)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["should_run"] else 1
    res = run_pass(home, dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
