"""Freeze and verify a Dev candidate (BASE/HEAD/TREE, staged diff checks, and optional test commands)."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import format_utc, valid_sha
from publisher_check import check_origin, git
from state_store import ensure_safe_path, read_json, write_json


def run_dev_checks(
    worktree: str | Path,
    *,
    repository: str,
    branch: str,
    issue_number: int,
    ticket: str,
    base_sha: str,
    evidence_dir: str | Path | None = None,
    commands: list[str] | None = None,
) -> dict[str, Any]:
    path = Path(worktree).expanduser().resolve()
    check_origin(path, repository)
    if not valid_sha(base_sha):
        raise ValueError(f"Invalid base_sha: {base_sha!r}")
    head = git(path, "rev-parse", "HEAD")
    # Ensure base is an ancestor of HEAD.
    git(path, "merge-base", "--is-ancestor", base_sha, head)

    staged = [line for line in git(path, "diff", "--cached", "--name-only").splitlines() if line.strip()]
    unstaged = [line for line in git(path, "diff", "--name-only").splitlines() if line.strip()]
    untracked = [
        line for line in git(path, "ls-files", "--others", "--exclude-standard").splitlines() if line.strip()
    ]
    reasons: list[str] = []
    if unstaged:
        reasons.append(f"unstaged_changes:{len(unstaged)}")
    if untracked:
        reasons.append(f"untracked_files:{len(untracked)}")

    # Check whitespace / conflict markers on staged diff.
    diff_check = subprocess.run(
        ["git", "-C", str(path), "diff", "--cached", "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if diff_check.returncode != 0:
        reasons.append("diff_check_failed")

    # Compute the exact staged tree SHA so Review and Verify can prove byte-for-byte continuity.
    tree_sha = git(path, "write-tree")
    if not valid_sha(tree_sha):
        reasons.append("invalid_tree_sha")

    # Check whether staged tree differs from base (either via commits on HEAD or staged index changes).
    base_tree = git(path, "rev-parse", f"{base_sha}^{{tree}}")
    if tree_sha == base_tree:
        reasons.append("no_changes_from_base")

    command_results: list[dict[str, Any]] = []
    for cmd in commands or ():
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            check=False,
        )
        command_results.append({
            "command": cmd,
            "returncode": proc.returncode,
            "ok": proc.returncode == 0,
            "stdout_tail": (proc.stdout or "")[-2000:],
            "stderr_tail": (proc.stderr or "")[-2000:],
        })
        if proc.returncode != 0:
            reasons.append(f"command_failed:{cmd}")

    candidate = {
        "ticket": ticket,
        "issue_number": issue_number,
        "repository": repository,
        "branch": branch,
        "base_sha": base_sha,
        "head_sha": head,
        "tree_sha": tree_sha,
        "staged_files": staged,
        "recorded_at": format_utc(datetime.now(timezone.utc)),
    }
    report = {
        "ok": not reasons,
        "reasons": reasons,
        "candidate": candidate,
        "diff_check_output": (diff_check.stdout or diff_check.stderr or "").strip(),
        "commands": command_results,
    }
    if evidence_dir is not None:
        ev_dir = ensure_safe_path(Path(evidence_dir).expanduser())
        # Enforce evidence directory lies outside the repository worktree.
        if ev_dir.resolve().is_relative_to(path):
            raise ValueError("Evidence directory must be outside the git worktree")
        ev_dir.mkdir(parents=True, exist_ok=True)
        write_json(ev_dir / f"dev-checks-issue-{issue_number}.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify and freeze a Dev candidate tree.")
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--state-dir", help="Optional OTW state-dir to pick up refreshed workspace base_sha")
    parser.add_argument("--evidence-dir")
    parser.add_argument("--check", action="append", default=[], help="Shell verification command (repeatable)")
    args = parser.parse_args(argv)
    effective_base = args.base
    if args.state_dir:
        rt = read_json(Path(args.state_dir).expanduser() / "state.json", default={}) or {}
        ws = ((rt.get("issues") or {}).get(str(args.issue)) or {}).get("workspace") or {}
        if valid_sha(ws.get("base_sha")):
            effective_base = ws["base_sha"]
    report = run_dev_checks(
        args.worktree,
        repository=args.repository,
        branch=args.branch,
        issue_number=args.issue,
        ticket=args.ticket,
        base_sha=effective_base,
        evidence_dir=args.evidence_dir,
        commands=args.check,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
