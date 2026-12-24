"""Unified Worker preflight, out-of-tree comment delivery, file-backed result handoff, and dispatch wakeup CLI."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import (
    HUMAN_ACTION_CODES,
    QA_ACTION_CODES,
    STAGE_VERIFY_1,
    STAGE_VERIFY_2,
    TRANSITIONS,
    format_utc,
    parse_meta_comments,
    valid_sha,
)
from dev_checks import run_dev_checks
from github_api import GitHubClient
from installation_lock import request_recheck
from publisher_check import git
from state_store import (
    ensure_safe_path,
    load_config,
    load_runtime_state,
    read_json,
    write_json,
)
from verification_receipt import verify_stored_receipt

TICKET_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def result_file_path(home: Path, ticket: str) -> Path:
    safe_name = TICKET_SAFE_RE.sub("_", ticket.strip()).strip("._-")
    if not safe_name:
        raise ValueError(f"Invalid worker ticket: {ticket!r}")
    return ensure_safe_path(Path(home) / "worker-results" / f"{safe_name}.json")


def read_submitted_result(home: Path, ticket: str | None) -> dict[str, Any] | None:
    if not ticket or not isinstance(ticket, str):
        return None
    try:
        path = result_file_path(home, ticket)
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        data = read_json(path, default=None)
    except Exception:
        return None
    if isinstance(data, dict) and data.get("ticket") == ticket and data.get("outcome"):
        return data
    return None


def clear_submitted_result(home: Path, ticket: str | None) -> None:
    if not ticket or not isinstance(ticket, str):
        return
    try:
        path = result_file_path(home, ticket)
        path.unlink(missing_ok=True)
    except OSError:
        pass


def preflight_worker(
    home: Path,
    *,
    issue_number: int,
    ticket: str,
    role: str,
    base_sha: str | None = None,
    expected_tree: str | None = None,
) -> dict[str, Any]:
    """Verify this worker's ticket is still current and optional base/tree preconditions hold."""
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    entry = (state.get("issues") or {}).get(str(issue_number))
    if not isinstance(entry, dict):
        raise ValueError(f"Issue #{issue_number} is not registered in runtime state")
    active = entry.get("active_worker")
    if not isinstance(active, dict):
        raise ValueError(f"No active worker for issue #{issue_number}; ticket {ticket!r} is no longer active")
    if active.get("ticket") != ticket:
        raise ValueError(f"Ticket superseded: active={active.get('ticket')!r}, got={ticket!r}")
    if active.get("role") != role:
        raise ValueError(f"Role mismatch: active={active.get('role')!r}, got={role!r}")

    ws = entry.get("workspace") if isinstance(entry.get("workspace"), dict) else {}
    if base_sha and ws.get("base_sha") and ws["base_sha"] != base_sha:
        raise ValueError(f"Workspace base_sha drifted: expected {base_sha}, state has {ws['base_sha']}")

    if expected_tree:
        if not valid_sha(expected_tree):
            raise ValueError(f"Invalid expected_tree SHA: {expected_tree!r}")
        cand_tree = (entry.get("candidate") or {}).get("tree_sha")
        if cand_tree and cand_tree != expected_tree:
            raise ValueError(f"Candidate tree mismatch: expected {expected_tree}, state has {cand_tree}")
        if ws.get("path") and Path(ws["path"]).is_dir():
            live_tree = git(ws["path"], "write-tree")
            if live_tree != expected_tree:
                raise ValueError(f"Worktree index tree drifted: expected {expected_tree}, live={live_tree}")

    return {
        "ok": True,
        "issue": issue_number,
        "ticket": ticket,
        "role": role,
        "stage": entry.get("stage"),
        "workspace": ws or None,
        "candidate": entry.get("candidate"),
    }


def _deliver_comment_idempotent(
    gh: GitHubClient,
    config: dict[str, Any],
    issue_number: int,
    *,
    ticket: str,
    role: str,
    outcome: str,
    comment_file: str | Path,
    disallowed_roots: list[Path],
) -> bool:
    cpath = ensure_safe_path(Path(comment_file).expanduser(), must_exist=True)
    resolved = cpath.resolve()
    for root in disallowed_roots:
        if root.exists() and resolved.is_relative_to(root.resolve()):
            raise ValueError(f"Comment file must reside outside repository/worktree ({root})")
    text = cpath.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError("Comment file cannot be empty")
    try:
        issue = gh.get_issue(issue_number, refresh=True)
        recent_comments = [row for row in (issue.get("comments") or ())[-30:] if isinstance(row, dict)]
        for meta in parse_meta_comments(recent_comments):
            if (
                meta.get("ticket") == ticket
                and meta.get("role") == role
                and meta.get("outcome") == outcome
                and not meta.get("event")
            ):
                return False
    except Exception:
        pass
    gh.comment_issue(
        issue_number,
        text,
        meta={"scope": config["scope"], "ticket": ticket, "role": role, "outcome": outcome},
    )
    return True


def submit_worker_result(
    home: Path,
    *,
    issue_number: int,
    ticket: str,
    role: str,
    outcome: str,
    summary: str = "",
    reason: str | None = None,
    human_action: str | None = None,
    qa_action: str | None = None,
    base_sha: str | None = None,
    expected_tree: str | None = None,
    comment_file: str | Path | None = None,
    gh: GitHubClient | None = None,
    wake: bool = True,
) -> dict[str, Any]:
    norm_role = role.strip().lower()
    norm_outcome = outcome.strip().lower()
    t_key = f"{norm_role}:{norm_outcome}"
    if t_key not in TRANSITIONS:
        raise ValueError(f"Unregistered OTW worker transition: {t_key!r}")

    if human_action and human_action not in HUMAN_ACTION_CODES:
        raise ValueError(f"Invalid human_action {human_action!r}; choose from {HUMAN_ACTION_CODES}")
    if qa_action and qa_action not in QA_ACTION_CODES:
        raise ValueError(f"Invalid qa_action {qa_action!r}; choose from {QA_ACTION_CODES}")

    pre = preflight_worker(
        home,
        issue_number=issue_number,
        ticket=ticket,
        role=norm_role,
        base_sha=base_sha,
        expected_tree=expected_tree,
    )
    config = load_config(home)
    ws = pre.get("workspace") or {}
    candidate = pre.get("candidate")

    if norm_role in ("dev", "test", "testcase", "scan", "feature") and norm_outcome in ("review", "verify"):
        wt_path = ws.get("path")
        eff_base = base_sha or ws.get("base_sha")
        if not wt_path or not Path(wt_path).is_dir() or not valid_sha(eff_base):
            raise ValueError(f"{norm_role} {norm_outcome} handoff requires a valid registered worktree and base_sha")
        live_tree = git(wt_path, "write-tree")
        if not (
            isinstance(candidate, dict)
            and candidate.get("ticket") == ticket
            and candidate.get("tree_sha") == live_tree
            and candidate.get("base_sha") == eff_base
        ):
            chk = run_dev_checks(
                wt_path,
                repository=config["repository"],
                branch=config["branch"],
                issue_number=issue_number,
                ticket=ticket,
                base_sha=eff_base,
                state_dir=home,
                auto_check=True,
            )
            if not chk.get("ok"):
                raise ValueError(f"{norm_role} worktree failed handoff snapshot checks: {chk.get('reasons')}")
            candidate = chk["candidate"]

    if norm_role == "verify":
        live_state = load_runtime_state(home, config["scope"])
        live_entry = (live_state.get("issues") or {}).get(str(issue_number)) or {}
        if norm_outcome == "tested":
            tested_rec = live_entry.get("tested") if isinstance(live_entry.get("tested"), dict) else {}
            cand_rec = candidate if isinstance(candidate, dict) else (
                live_entry.get("candidate") if isinstance(live_entry.get("candidate"), dict) else {}
            )
            exp_tree = tested_rec.get("tree_sha") or cand_rec.get("tree_sha")
            if not valid_sha(exp_tree) or (
                cand_rec.get("tree_sha") and tested_rec.get("tree_sha") and tested_rec["tree_sha"] != cand_rec["tree_sha"]
            ):
                raise ValueError(
                    f"Missing or mismatched stage-1 tested state for issue #{issue_number}; run verify_gate.py --action stage1 first"
                )
            ok_rcpt, _, rcpt_reason = verify_stored_receipt(
                home, issue_number=issue_number, stage=STAGE_VERIFY_1, expected_tree_sha=exp_tree
            )
            if not ok_rcpt:
                raise ValueError(f"Missing or invalid stage-1 verification receipt for issue #{issue_number}: {rcpt_reason}")
        elif norm_outcome == "passed" and pre.get("stage") == STAGE_VERIFY_2:
            verified_rec = live_entry.get("verified") if isinstance(live_entry.get("verified"), dict) else {}
            if not verified_rec.get("reused_stage1_tree"):
                checked_sha = verified_rec.get("checked_sha") or (live_entry.get("merged") or {}).get("merge_sha")
                exp_s2_tree: str | None = None
                if valid_sha(checked_sha) and Path(config["repo_dir"]).is_dir():
                    t_sha = git(config["repo_dir"], "rev-parse", f"{checked_sha}^{{tree}}", check=False)
                    if valid_sha(t_sha):
                        exp_s2_tree = t_sha
                ok_rcpt, _, rcpt_reason = verify_stored_receipt(
                    home, issue_number=issue_number, stage=STAGE_VERIFY_2, expected_tree_sha=exp_s2_tree
                )
                if not ok_rcpt:
                    raise ValueError(
                        f"Missing or invalid stage-2 verification receipt for issue #{issue_number}: {rcpt_reason}"
                    )

    eff_reason = reason
    if not eff_reason:
        if qa_action:
            eff_reason = f"qa_action:{qa_action}"
        elif human_action:
            eff_reason = f"human_action:{human_action}"

    payload: dict[str, Any] = {
        "ticket": ticket,
        "issue": issue_number,
        "role": norm_role,
        "outcome": norm_outcome,
        "summary": (summary or "").strip()[:1000],
        "submitted_at": format_utc(datetime.now(timezone.utc)),
    }
    if eff_reason:
        payload["reason"] = eff_reason
    if human_action:
        payload["human_action"] = human_action
    if qa_action:
        payload["qa_action"] = qa_action
    if norm_role in ("dev", "test", "testcase", "scan", "feature") and norm_outcome in ("review", "verify") and isinstance(candidate, dict):
        payload["candidate"] = candidate

    comment_posted = False
    if comment_file is not None:
        disallowed = [Path(config["repo_dir"]).expanduser()]
        if ws.get("path"):
            disallowed.append(Path(ws["path"]).expanduser())
        client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
        comment_posted = _deliver_comment_idempotent(
            client,
            config,
            issue_number,
            ticket=ticket,
            role=norm_role,
            outcome=norm_outcome,
            comment_file=comment_file,
            disallowed_roots=disallowed,
        )
    payload["comment_posted"] = comment_posted

    out_path = result_file_path(home, ticket)
    write_json(out_path, payload)
    request_recheck(home, issue_number=issue_number, ticket=ticket)

    if wake:
        try:
            from dispatcher import wake_dispatch

            wake_dispatch(home, delay_seconds=1.0, background=True)
        except Exception:
            pass

    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--action", choices=("preflight", "submit", "wake"), default="submit")
    parser.add_argument("--issue", type=int, default=None)
    parser.add_argument("--ticket", default=None)
    parser.add_argument(
        "--role",
        choices=("dev", "review", "qa", "verify", "scan", "feature", "test", "testcase", "issue"),
        default=None,
    )
    parser.add_argument("--outcome", default=None)
    parser.add_argument("--summary", default="")
    parser.add_argument("--reason", default=None)
    parser.add_argument("--human-action", choices=HUMAN_ACTION_CODES, default=None)
    parser.add_argument("--qa-action", choices=QA_ACTION_CODES, default=None)
    parser.add_argument("--base", default=None)
    parser.add_argument("--expected-tree", default=None)
    parser.add_argument("--comment-file", type=Path, default=None)
    parser.add_argument("--no-wake", action="store_true")
    args = parser.parse_args(argv)

    home = ensure_safe_path(args.state_dir.expanduser())
    if args.action == "wake":
        from dispatcher import wake_dispatch

        request_recheck(home, issue_number=args.issue, ticket=args.ticket)
        res = wake_dispatch(home, delay_seconds=1.0, background=True)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if not args.issue or not args.ticket or not args.role:
        parser.error("--issue, --ticket, and --role are required for preflight and submit")

    if args.action == "preflight":
        res = preflight_worker(
            home,
            issue_number=args.issue,
            ticket=args.ticket,
            role=args.role,
            base_sha=args.base,
            expected_tree=args.expected_tree,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if not args.outcome:
        parser.error("--outcome is required for submit")
    payload = submit_worker_result(
        home,
        issue_number=args.issue,
        ticket=args.ticket,
        role=args.role,
        outcome=args.outcome,
        summary=args.summary,
        reason=args.reason,
        human_action=args.human_action,
        qa_action=args.qa_action,
        base_sha=args.base,
        expected_tree=args.expected_tree,
        comment_file=args.comment_file,
        wake=not args.no_wake,
    )
    print("OTW_WORKER_RESULT " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
