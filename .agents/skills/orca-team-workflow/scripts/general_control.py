"""Controlled local administrator operations with 10-minute preview/confirm tokens: unblock, recover, and temporary worker limits."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from contracts import (
    ATTEMPT_LABELS,
    DEFAULT_CONCURRENCY,
    LABEL_NEED_HUMAN,
    LABEL_QUOTA_RETRY,
    PARALLEL_ROLES,
    STAGE_IN_PROGRESS,
    STAGE_LABELS,
    STAGE_TODO,
    STAGE_VERIFY_1,
    WORKER_ROLES,
    format_utc,
    parse_utc,
)
from github_api import GitHubClient
from orca_cli import OrcaClient
from state_store import load_config, load_ledger, load_runtime_state, read_json, save_runtime_state, state_lock, write_json

OPS_FILE = "general-operations.json"
CONFIRM_TTL_SECONDS = 600
REVERIFY_RE = re.compile(r"\b(?:OTW_REVERIFY|MTW_REVERIFY)\s+([0-9a-f]{40})\b")
UNATTENDED_WORKER_ENV_VARS = ("OTW_WORKER_ACTIVE", "ORCA_DISPATCH_ID", "MULTICA_AGENT_ID", "MULTICA_TASK_ID")


def _refuse_unattended_worker_caller() -> None:
    for env_key in UNATTENDED_WORKER_ENV_VARS:
        if (os.environ.get(env_key) or "").strip():
            raise PermissionError(
                f"general_control.py is restricted to local administrator sessions (blocked by {env_key})"
            )


def _make_confirm(plan: dict[str, Any], issued_at: datetime) -> str:
    payload = json.dumps(plan, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{payload}|{format_utc(issued_at)}".encode("utf-8")).hexdigest()[:16]
    return digest


def _record_preview(home: Path, plan: dict[str, Any], now_utc: datetime) -> str:
    ops = read_json(home / OPS_FILE, default={"previews": {}, "history": []}) or {"previews": {}, "history": []}
    confirm = _make_confirm(plan, now_utc)
    ops.setdefault("previews", {})[confirm] = {
        "plan": plan,
        "issued_at": format_utc(now_utc),
        "expires_at": format_utc(now_utc + timedelta(seconds=CONFIRM_TTL_SECONDS)),
    }
    write_json(home / OPS_FILE, ops)
    return confirm


def _validate_confirm(home: Path, confirm: str | None, expected_plan: dict[str, Any], now_utc: datetime) -> None:
    if not confirm:
        raise ValueError("--apply requires --confirm <token> from the matching preview")
    ops = read_json(home / OPS_FILE, default={"previews": {}, "history": []}) or {"previews": {}, "history": []}
    rec = (ops.get("previews") or {}).get(confirm)
    if not rec:
        raise ValueError("Unknown or expired --confirm token; run preview again")
    if now_utc > parse_utc(rec["expires_at"]):
        raise ValueError("--confirm token expired (10 minute TTL); run preview again")
    if rec.get("plan") != expected_plan:
        raise ValueError("--confirm token does not match the current operation parameters")


def _log_history(home: Path, plan: dict[str, Any], outcome: dict[str, Any], now_utc: datetime, confirm: str) -> None:
    ops = read_json(home / OPS_FILE, default={"previews": {}, "history": []}) or {"previews": {}, "history": []}
    ops.get("previews", {}).pop(confirm, None)
    ops.setdefault("history", []).append({"applied_at": format_utc(now_utc), "plan": plan, "outcome": outcome})
    ops["history"] = ops["history"][-100:]
    write_json(home / OPS_FILE, ops)


def execute_control(
    home: Path,
    *,
    unblock: int | None = None,
    evidence: str | None = None,
    recover: str | None = None,
    limit_role: str | None = None,
    slots: int | None = None,
    minutes: int = 60,
    restore_role: str | None = None,
    pause_role: str | None = None,
    resume_role: str | None = None,
    apply: bool = False,
    confirm: str | None = None,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    _refuse_unattended_worker_caller()
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    chosen = [
        name
        for name, on in (
            ("unblock", unblock is not None),
            ("recover", recover is not None),
            ("limit", limit_role is not None),
            ("restore", restore_role is not None),
            ("pause_role", pause_role is not None),
            ("resume_role", resume_role is not None),
        )
        if on
    ]
    if len(chosen) != 1:
        raise ValueError(
            "Specify exactly one of --unblock, --recover, --limit, --restore, --pause-role, or --resume-role"
        )

    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    ledger = load_ledger(home)
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    orca = orca or OrcaClient(cwd=config["repo_dir"])

    op = chosen[0]
    if op == "unblock":
        issue = gh.get_issue(unblock)
        if LABEL_NEED_HUMAN not in (issue.get("label_names") or []):
            raise ValueError(f"Issue #{unblock} does not carry {LABEL_NEED_HUMAN}")
        entry = (state.get("issues") or {}).get(str(unblock)) or {}
        if entry.get("active_worker"):
            raise ValueError(f"Issue #{unblock} still has an active worker; stop or wait before unblocking")
        plan = {"op": "unblock", "issue": unblock, "evidence": evidence or ""}
        if not apply:
            token = _record_preview(home, plan, now_utc)
            return {"mode": "preview", "plan": plan, "confirm": token, "issue_title": issue.get("title")}
        _validate_confirm(home, confirm, plan, now_utc)
        cur_labels = set(issue.get("label_names") or [])
        cur_stages = [l for l in STAGE_LABELS if l in cur_labels]
        remove_labels = [LABEL_NEED_HUMAN]
        if LABEL_QUOTA_RETRY in cur_labels:
            remove_labels.append(LABEL_QUOTA_RETRY)
        add_labels: list[str] = []

        # OTW_REVERIFY <tree_sha>: jump straight to STAGE_VERIFY_1 when matching an already-reviewed candidate tree!
        reverify_match = REVERIFY_RE.search(evidence or "")
        reverify_tree = reverify_match.group(1) if reverify_match else None
        cand_tree = ((entry.get("candidate") or {}).get("tree_sha")) if isinstance(entry, dict) else None
        has_review_approval = isinstance(entry.get("review"), dict)

        if reverify_tree:
            if cand_tree != reverify_tree or not has_review_approval:
                raise ValueError(
                    "OTW_REVERIFY requires a matching candidate.tree_sha and recorded Review approval"
                )
            for st_lbl in cur_stages:
                if st_lbl != STAGE_VERIFY_1:
                    remove_labels.append(st_lbl)
            if STAGE_VERIFY_1 not in cur_labels:
                add_labels.append(STAGE_VERIFY_1)
            target_stage = STAGE_VERIFY_1
        elif not cur_stages or len(cur_stages) > 1 or cur_stages == [STAGE_IN_PROGRESS]:
            for st_lbl in cur_stages:
                if st_lbl != STAGE_TODO:
                    remove_labels.append(st_lbl)
            if STAGE_TODO not in cur_labels:
                add_labels.append(STAGE_TODO)
            target_stage = STAGE_TODO
        else:
            target_stage = cur_stages[0]

        for att_lbl in ATTEMPT_LABELS:
            if att_lbl in cur_labels and att_lbl != "otw:attempt:0":
                remove_labels.append(att_lbl)
        if "otw:attempt:0" not in cur_labels:
            add_labels.append("otw:attempt:0")

        gh.edit_issue_labels(unblock, remove=remove_labels, add=add_labels)
        gh.comment_issue(
            unblock,
            f"**[OTW 管理员解阻]** 已移除 `{LABEL_NEED_HUMAN}` 并恢复自动调度（阶段：`{target_stage}`）。" + (f" 依据：`{evidence}`" if evidence else ""),
            meta={"event": "admin_unblock", "evidence": evidence or "", "stage": target_stage},
        )
        with state_lock(home):
            live = load_runtime_state(home, config["scope"])
            rec = live.setdefault("issues", {}).setdefault(str(unblock), {"issue_number": unblock})
            rec["stage"] = target_stage
            rec["deploy_wait_count"] = 0
            rec["infra_retries"] = 0
            rec["quota_retries"] = 0
            rec.pop("qa_retry", None)
            rec.pop("blocked_reason", None)
            rec.pop("wait_reason", None)
            rec.pop("cooldown_until", None)
            if rec.pop("ci_origin_escalated", None):
                rec["ci_origin_human_resumed"] = True
            if (live.get("merge_slot") or {}).get("issue_number") == unblock:
                live["merge_slot"] = None
            save_runtime_state(home, live)
        outcome = {"unblocked": unblock, "stage": target_stage}
        _log_history(home, plan, outcome, now_utc, confirm)
        return {"mode": "apply", "plan": plan, "outcome": outcome}

    if op == "recover":
        auto_id = (ledger.get("automations") or {}).get(recover)
        if not auto_id:
            raise ValueError(f"Unknown automation lane: {recover!r}")
        plan = {"op": "recover", "lane": recover, "automation_id": auto_id}
        if not apply:
            token = _record_preview(home, plan, now_utc)
            return {"mode": "preview", "plan": plan, "confirm": token}
        _validate_confirm(home, confirm, plan, now_utc)
        run_res = orca.automations_run(auto_id)
        outcome = {"lane": recover, "automation_id": auto_id, "run": run_res}
        _log_history(home, plan, outcome, now_utc, confirm)
        return {"mode": "apply", "plan": plan, "outcome": outcome}

    if op == "limit":
        if limit_role not in PARALLEL_ROLES:
            raise ValueError(f"--limit role must be one of {PARALLEL_ROLES}")
        max_slots = int((config.get("concurrency") or {}).get(limit_role, DEFAULT_CONCURRENCY))
        if slots is None or not (0 <= slots <= max_slots):
            raise ValueError(f"--slots must be between 0 and {max_slots} for {limit_role}")
        if not (1 <= minutes <= 1440):
            raise ValueError("--minutes must be between 1 and 1440")
        plan = {"op": "limit", "role": limit_role, "slots": slots, "minutes": minutes}
        if not apply:
            token = _record_preview(home, plan, now_utc)
            return {"mode": "preview", "plan": plan, "confirm": token}
        _validate_confirm(home, confirm, plan, now_utc)
        until = format_utc(now_utc + timedelta(minutes=minutes))
        with state_lock(home):
            live = load_runtime_state(home, config["scope"])
            live.setdefault("worker_limits", {})[limit_role] = {"slots": slots, "until": until, "set_at": format_utc(now_utc)}
            save_runtime_state(home, live)
        outcome = {"role": limit_role, "slots": slots, "until": until}
        _log_history(home, plan, outcome, now_utc, confirm)
        return {"mode": "apply", "plan": plan, "outcome": outcome}

    if op in ("pause_role", "resume_role"):
        target_role = pause_role if op == "pause_role" else resume_role
        if target_role not in WORKER_ROLES:
            raise ValueError(f"Role must be one of {WORKER_ROLES}")
        plan = {"op": op, "role": target_role}
        if not apply:
            token = _record_preview(home, plan, now_utc)
            return {"mode": "preview", "plan": plan, "confirm": token}
        _validate_confirm(home, confirm, plan, now_utc)
        with state_lock(home):
            live = load_runtime_state(home, config["scope"])
            paused = set(live.get("paused_roles") or ())
            if op == "pause_role":
                paused.add(target_role)
            else:
                paused.discard(target_role)
            live["paused_roles"] = sorted(paused)
            save_runtime_state(home, live)
        outcome = {"role": target_role, "paused_roles": sorted(paused)}
        _log_history(home, plan, outcome, now_utc, confirm)
        return {"mode": "apply", "plan": plan, "outcome": outcome}

    # restore
    if restore_role not in PARALLEL_ROLES:
        raise ValueError(f"--restore role must be one of {PARALLEL_ROLES}")
    plan = {"op": "restore", "role": restore_role}
    if not apply:
        token = _record_preview(home, plan, now_utc)
        return {"mode": "preview", "plan": plan, "confirm": token}
    _validate_confirm(home, confirm, plan, now_utc)
    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        live.setdefault("worker_limits", {}).pop(restore_role, None)
        save_runtime_state(home, live)
    outcome = {"restored": restore_role}
    _log_history(home, plan, outcome, now_utc, confirm)
    return {"mode": "apply", "plan": plan, "outcome": outcome}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW controlled local admin actions (preview -> --apply --confirm).")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--unblock", type=int)
    parser.add_argument("--evidence")
    parser.add_argument("--recover")
    parser.add_argument("--limit")
    parser.add_argument("--slots", type=int)
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--restore")
    parser.add_argument("--pause-role")
    parser.add_argument("--resume-role")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    res = execute_control(
        Path(args.state_dir).expanduser().resolve(),
        unblock=args.unblock,
        evidence=args.evidence,
        recover=args.recover,
        limit_role=args.limit,
        slots=args.slots,
        minutes=args.minutes,
        restore_role=args.restore,
        pause_role=args.pause_role,
        resume_role=args.resume_role,
        apply=args.apply,
        confirm=args.confirm,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
