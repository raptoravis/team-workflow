"""Freeze and verify a Dev candidate (BASE/HEAD/TREE, staged diff checks, and optional test commands)."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from contracts import discover_project_checks, format_utc, valid_sha
from publisher_check import check_origin, git
from state_store import ensure_safe_path, read_json, write_json

TEST_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})

_INSTALL_CMD_RE = re.compile(
    r"(?i)\b(?:npm(?:\.cmd)?\s+(?:ci|install|i)|pnpm\s+install|yarn\s+install|"
    r"pip\s+install|uv\s+sync|poetry\s+install|cargo\s+fetch|go\s+mod\s+download)\b"
)
CACHE_TTL_SECONDS = 6 * 3600


def _cmd_key(cmd: str) -> str:
    return hashlib.sha256(cmd.strip().encode("utf-8")).hexdigest()[:20]


def _load_tree_cache(cache_dir: Path | None, tree_sha: str) -> dict[str, Any]:
    if cache_dir is None or not valid_sha(tree_sha):
        return {}
    data = read_json(cache_dir / f"{tree_sha}.json", default={})
    return data if isinstance(data, dict) else {}


def _save_tree_cache(cache_dir: Path | None, tree_sha: str, cache_doc: dict[str, Any]) -> None:
    if cache_dir is None or not valid_sha(tree_sha):
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    write_json(cache_dir / f"{tree_sha}.json", cache_doc)


def execute_check_commands(
    worktree: Path,
    commands: list[str] | tuple[str, ...],
    *,
    tree_sha: str | None = None,
    cache_dir: Path | None = None,
    timeout: int = 600,
    parallel: bool = True,
    include_tails: bool = False,
) -> list[dict[str, Any]]:
    """Run install/setup commands first, then run independent verification commands in parallel with tree-SHA caching."""
    cleaned = [str(c).strip() for c in (commands or ()) if str(c).strip()]
    if not cleaned:
        return []

    now_ts = time.time()
    cache_doc = _load_tree_cache(cache_dir, tree_sha or "")
    cached_entries = cache_doc.get("commands") if isinstance(cache_doc.get("commands"), dict) else {}

    def _run_one(idx: int, cmd: str) -> tuple[int, dict[str, Any]]:
        key = _cmd_key(cmd)
        hit = cached_entries.get(key)
        if (
            isinstance(hit, dict)
            and hit.get("ok") is True
            and hit.get("command") == cmd
            and isinstance(hit.get("ts"), (int, float))
            and (now_ts - float(hit["ts"])) < CACHE_TTL_SECONDS
        ):
            row: dict[str, Any] = {"command": cmd, "returncode": 0, "ok": True, "reused": True, "seconds": 0.0}
            if include_tails:
                row["stdout_tail"] = ""
                row["stderr_tail"] = ""
            return idx, row

        t0 = time.monotonic()
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        elapsed = round(time.monotonic() - t0, 3)
        row = {
            "command": cmd,
            "returncode": proc.returncode,
            "ok": proc.returncode == 0,
            "reused": False,
            "seconds": elapsed,
        }
        if include_tails:
            row["stdout_tail"] = (proc.stdout or "")[-2000:]
            row["stderr_tail"] = (proc.stderr or "")[-2000:]
        return idx, row

    indexed = list(enumerate(cleaned))
    setup_items = [(i, c) for i, c in indexed if _INSTALL_CMD_RE.search(c)]
    verify_items = [(i, c) for i, c in indexed if not _INSTALL_CMD_RE.search(c)]

    results_by_idx: dict[int, dict[str, Any]] = {}
    aborted = False
    for idx, cmd in setup_items:
        _, row = _run_one(idx, cmd)
        results_by_idx[idx] = row
        if not row["ok"]:
            aborted = True
            break

    if not aborted and verify_items:
        if parallel and len(verify_items) > 1:
            workers = min(4, len(verify_items))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_run_one, idx, cmd) for idx, cmd in verify_items]
                for fut in concurrent.futures.as_completed(futs):
                    idx, row = fut.result()
                    results_by_idx[idx] = row
        else:
            for idx, cmd in verify_items:
                _, row = _run_one(idx, cmd)
                results_by_idx[idx] = row
                if not row["ok"]:
                    break

    ordered = [results_by_idx[i] for i in sorted(results_by_idx)]
    if cache_dir is not None and valid_sha(tree_sha):
        updated_cache = dict(cached_entries)
        changed = False
        for row in ordered:
            if row["ok"] and not row.get("reused"):
                updated_cache[_cmd_key(row["command"])] = {
                    "command": row["command"],
                    "ok": True,
                    "ts": now_ts,
                }
                changed = True
        if changed:
            _save_tree_cache(cache_dir, tree_sha, {"tree_sha": tree_sha, "commands": updated_cache})
    return ordered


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
    auto_check: bool = False,
    parallel: bool = True,
    cache_dir: str | Path | None = None,
    previous_tree_sha: str | None = None,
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
        line for line in git(path, "ls-files", "--others", "--exclude-standard").splitlines()
        if line.strip() and not TEST_CACHE_DIRS.intersection(PurePosixPath(line.strip().replace("\\", "/")).parts[:-1])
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

    resolved_commands = [c for c in (commands or ()) if str(c).strip()]
    if not resolved_commands and auto_check:
        resolved_commands = discover_project_checks(path)

    resolved_cache = ensure_safe_path(Path(cache_dir).expanduser()) if cache_dir else None
    command_results = execute_check_commands(
        path,
        resolved_commands,
        tree_sha=tree_sha if not reasons else None,
        cache_dir=resolved_cache,
        timeout=600,
        parallel=parallel,
        include_tails=True,
    )
    for row in command_results:
        if not row["ok"]:
            reasons.append(f"command_failed:{row['command']}")

    all_changed = [
        line for line in git(path, "diff", "--name-only", base_sha, tree_sha, "--", check=False).splitlines()
        if line.strip()
    ] or staged
    rework_files: list[str] = []
    if valid_sha(previous_tree_sha) and valid_sha(tree_sha) and previous_tree_sha != tree_sha:
        rework_files = [
            line for line in git(path, "diff", "--name-only", previous_tree_sha, tree_sha, "--", check=False).splitlines()
            if line.strip()
        ]

    candidate = {
        "ticket": ticket,
        "issue_number": issue_number,
        "repository": repository,
        "branch": branch,
        "base_sha": base_sha,
        "head_sha": head,
        "tree_sha": tree_sha,
        "staged_files": all_changed,
        "recorded_at": format_utc(datetime.now(timezone.utc)),
    }
    if rework_files:
        candidate["rework_files"] = rework_files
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
    parser.add_argument("--auto-check", action="store_true", help="Auto-discover fast project checks when --check is omitted")
    parser.add_argument("--serial", action="store_true", help="Disable parallel execution of independent check commands")
    args = parser.parse_args(argv)
    effective_base = args.base
    cache_dir: Path | None = None
    prev_tree: str | None = None
    if args.state_dir:
        state_home = Path(args.state_dir).expanduser().resolve()
        cache_dir = state_home / "dev-check-cache"
        rt = read_json(state_home / "state.json", default={}) or {}
        issue_rec = ((rt.get("issues") or {}).get(str(args.issue)) or {})
        ws = issue_rec.get("workspace") or {}
        if valid_sha(ws.get("base_sha")):
            effective_base = ws["base_sha"]
        prev_cand = issue_rec.get("candidate") or {}
        if valid_sha(prev_cand.get("tree_sha")):
            prev_tree = prev_cand["tree_sha"]
    report = run_dev_checks(
        args.worktree,
        repository=args.repository,
        branch=args.branch,
        issue_number=args.issue,
        ticket=args.ticket,
        base_sha=effective_base,
        evidence_dir=args.evidence_dir,
        commands=args.check,
        auto_check=args.auto_check,
        parallel=not args.serial,
        cache_dir=cache_dir,
        previous_tree_sha=prev_tree,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
