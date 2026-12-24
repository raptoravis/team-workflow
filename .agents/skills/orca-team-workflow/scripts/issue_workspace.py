"""Deterministic, ASCII-safe issue worktree naming, validation, and creation for OTW."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from contracts import scope_digest, valid_sha
from publisher_check import check_origin, common_git_dir, fetch_branch, git
from state_store import ensure_safe_path, load_config, load_runtime_state, save_runtime_state, state_lock


def ascii_slug(text: str, *, max_len: int = 28) -> str:
    """Produce a safe ASCII slug so Windows/Node/Playwright tools never choke on non-ASCII paths."""
    cleaned = re.sub(r"^otw:\[[a-z]+\]\s*", "", (text or "").strip(), flags=re.IGNORECASE)
    ascii_only = re.sub(r"[^a-zA-Z0-9]+", "-", cleaned).strip("-").lower()
    if ascii_only:
        return ascii_only[:max_len].strip("-") or "task"
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
    return f"item-{digest}"


def workspace_names(issue_number: int, title: str = "", *, after_pr: int | None = None) -> dict[str, str]:
    if not isinstance(issue_number, int) or issue_number <= 0:
        raise ValueError(f"Invalid GitHub issue number: {issue_number!r}")
    slug = ascii_slug(title)
    suffix = f"-after-{int(after_pr)}" if (isinstance(after_pr, int) and after_pr > 0) else ""
    directory = f"issue-{issue_number}-{slug}{suffix}"
    branch = f"otw/issue-{issue_number}-{slug}{suffix}"
    remote = f"fix/otw-{issue_number}-{slug}{suffix}"
    return {
        "directory": directory,
        "branch": branch,
        "remote": remote,
    }


def workspace_policy(repo_dir: str | Path, config: dict[str, Any]) -> dict[str, Any]:
    repo = Path(repo_dir).expanduser().resolve()
    root_raw = config.get("worktree_root")
    if root_raw:
        root = Path(root_raw).expanduser().resolve()
    else:
        repo_slug = re.sub(r"[^a-zA-Z0-9_.-]+", "-", repo.name.removesuffix(".git")).strip("-") or "repo"
        root = (repo.parent / ".otw-worktrees" / repo_slug).resolve()
    return {
        "scope": config.get("scope") or scope_digest(config["repository"], config["branch"], config.get("set_id", "default")),
        "root": str(root),
        "common_dir": str(common_git_dir(repo)),
        "branch": config["branch"],
    }


def issue_worktree_path(policy: dict[str, Any], names: dict[str, str]) -> Path:
    root = ensure_safe_path(Path(policy["root"]))
    target = (root / names["directory"]).resolve()
    if target.parent != root:
        raise ValueError(f"Escaped worktree root: {target}")
    return target


def validate_workspace_record(record: dict[str, Any], policy: dict[str, Any], issue_number: int) -> Path:
    if not isinstance(record, dict):
        raise ValueError("Missing workspace record")
    if record.get("scope") != policy["scope"]:
        raise ValueError("Workspace scope mismatch")
    if record.get("issue_number") != issue_number:
        raise ValueError("Workspace issue_number mismatch")
    if record.get("common_dir") != policy["common_dir"]:
        raise ValueError("Workspace common_dir mismatch")
    path = ensure_safe_path(Path(record["path"]))
    root = Path(policy["root"]).resolve()
    if path.parent != root:
        raise ValueError("Workspace path outside configured worktree_root")
    branch = record.get("branch") or ""
    if not branch.startswith(f"otw/issue-{issue_number}-"):
        raise ValueError(f"Unexpected local branch name: {branch!r}")
    return path


def _lookup_orca_worktree_id(
    orca: Any,
    repo_id: str | None,
    path: Path,
    *,
    orca_worktrees: list[dict[str, Any]] | None = None,
) -> str | None:
    rows = orca_worktrees
    if rows is None:
        if orca is None or not hasattr(orca, "worktree_list"):
            return None
        try:
            rows = orca.worktree_list(repo_id=repo_id)
        except Exception:
            return None
    target_norm = str(path).casefold().replace("\\", "/").rstrip("/")
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        rpath = str(row.get("path") or "").casefold().replace("\\", "/").rstrip("/")
        if rpath == target_norm and row.get("id"):
            return str(row["id"])
    return None


def ensure_issue_worktree(
    repo_dir: str | Path,
    config: dict[str, Any],
    issue_number: int,
    title: str,
    *,
    base_sha: str | None = None,
    existing_record: dict[str, Any] | None = None,
    orca: Any = None,
    orca_worktrees: list[dict[str, Any]] | None = None,
    refresh_base: bool = False,
    after_pr: int | None = None,
) -> dict[str, Any]:
    """Create or verify the dedicated git worktree for a GitHub issue."""
    repo = Path(repo_dir).expanduser().resolve()
    policy = workspace_policy(repo, config)
    root = ensure_safe_path(Path(policy["root"]))
    root.mkdir(parents=True, exist_ok=True)
    target_branch = config["branch"]

    if existing_record and existing_record.get("path") and (
        not after_pr or existing_record.get("rotated_after_pr") == int(after_pr)
    ):
        path = validate_workspace_record(existing_record, policy, issue_number)
        if path.is_dir() and (path / ".git").is_file():
            record = dict(existing_record)
            head = git(path, "rev-parse", "HEAD")
            if refresh_base:
                if valid_sha(base_sha):
                    latest_base = base_sha
                else:
                    latest_base = fetch_branch(repo, target_branch, timeout=60)
                if valid_sha(latest_base):
                    record["latest_target_sha"] = latest_base
                    dirty = git(path, "status", "--porcelain", check=False)
                    if not dirty and head == record.get("base_sha") and head != latest_base:
                        git(path, "checkout", "-B", record["branch"], latest_base)
                        head = latest_base
                        record["base_sha"] = latest_base
                    else:
                        try:
                            git(path, "merge-base", "--is-ancestor", latest_base, head)
                            record["base_sha"] = latest_base
                        except RuntimeError:
                            pass
            if not record.get("orca_worktree_id"):
                wt_id = _lookup_orca_worktree_id(
                    orca, config.get("orca_repo_id"), path, orca_worktrees=orca_worktrees
                )
                if wt_id:
                    record["orca_worktree_id"] = wt_id
            record["state"] = "ready"
            record["head_sha"] = head
            return record

    names = workspace_names(issue_number, title, after_pr=after_pr)
    path = issue_worktree_path(policy, names)
    if not base_sha:
        base_sha = fetch_branch(repo, target_branch, timeout=60)
    if not valid_sha(base_sha):
        raise ValueError(f"Invalid base_sha for worktree creation: {base_sha!r}")

    branch_exists = bool(git(repo, "for-each-ref", f"refs/heads/{names['branch']}", check=False))
    if path.exists():
        raise ValueError(f"Worktree path already exists without valid registration: {path}")
    if branch_exists:
        git(repo, "worktree", "add", str(path), names["branch"])
    else:
        git(repo, "worktree", "add", "-b", names["branch"], str(path), base_sha)

    head = git(path, "rev-parse", "HEAD")
    wt_id = _lookup_orca_worktree_id(
        orca, config.get("orca_repo_id"), path, orca_worktrees=orca_worktrees
    )
    out = {
        "version": 1,
        "scope": policy["scope"],
        "issue_number": issue_number,
        "path": str(path),
        "common_dir": policy["common_dir"],
        "branch": names["branch"],
        "remote": names["remote"],
        "base_sha": base_sha,
        "head_sha": head,
        "state": "ready",
    }
    if wt_id:
        out["orca_worktree_id"] = wt_id
    if isinstance(after_pr, int) and after_pr > 0:
        out["rotated_after_pr"] = int(after_pr)
    return out


def sync_worktree_to_target(home: Path, issue_number: int, *, stage_conflicts: bool = True) -> dict[str, Any]:
    """Rebase an outdated issue worktree onto latest origin/<branch>, keeping candidate changes staged on top.

    When rebase conflicts occur and stage_conflicts=True, safely snapshots the candidate under
    refs/otw-backup/issue-<N>, advances HEAD and base_sha onto latest_base, and applies a 3-way patch
    so Dev can resolve standard conflict markers directly without needing git commit/rebase.
    """
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    entry = (state.get("issues") or {}).get(str(issue_number)) or {}
    ws = entry.get("workspace")
    if not isinstance(ws, dict) or not ws.get("path"):
        raise ValueError(f"No registered workspace found for issue #{issue_number}")
    repo = Path(config["repo_dir"]).expanduser().resolve()
    policy = workspace_policy(repo, config)
    path = validate_workspace_record(ws, policy, issue_number)
    check_origin(path, config["repository"])

    target_branch = config["branch"]
    git(path, "fetch", "--no-tags", "origin", f"refs/heads/{target_branch}", timeout=60)
    latest_base = git(path, "rev-parse", "FETCH_HEAD")
    old_base = ws.get("base_sha") or git(path, "rev-parse", "HEAD")

    # Temporarily snapshot staged/working changes if present so git rebase can replay cleanly.
    temp_committed = False
    if git(path, "status", "--porcelain", check=False):
        git(path, "add", "-A")
        git(path, "-c", "user.name=otw-sync", "-c", "user.email=otw-sync@localhost", "commit", "-m", "temp: otw sync snapshot")
        temp_committed = True
    cand_commit = git(path, "rev-parse", "HEAD")
    backup_ref = f"refs/otw-backup/issue-{issue_number}"
    git(path, "update-ref", backup_ref, cand_commit)

    try:
        git(path, "rebase", "--onto", latest_base, old_base)
    except RuntimeError as exc:
        git(path, "rebase", "--abort", check=False)
        if stage_conflicts and cand_commit != old_base:
            diff_proc = subprocess.run(
                ["git", "-C", str(path), "diff", "--binary", old_base, cand_commit],
                capture_output=True,
                check=False,
            )
            git(path, "checkout", "-B", ws["branch"], latest_base)
            apply_rc = 1
            apply_err = ""
            if diff_proc.returncode == 0 and diff_proc.stdout:
                apply_proc = subprocess.run(
                    ["git", "-C", str(path), "apply", "--3way"],
                    input=diff_proc.stdout,
                    capture_output=True,
                    check=False,
                )
                apply_rc = apply_proc.returncode
                apply_err = apply_proc.stderr.decode("utf-8", errors="replace").strip()
            conflicted = [
                f.strip()
                for f in git(path, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
                if f.strip()
            ]
            if apply_rc != 0 and not conflicted:
                git(path, "checkout", "-B", ws["branch"], cand_commit)
                if temp_committed:
                    git(path, "reset", "--mixed", "HEAD~1", check=False)
                detail_msg = f"{exc}; apply --3way failed: {apply_err}".strip("; ") if apply_err else str(exc)
                return {
                    "ok": False,
                    "reason": "rebase_conflict",
                    "conflicts_staged": False,
                    "conflicted_files": [],
                    "backup_ref": backup_ref,
                    "latest_base": latest_base,
                    "detail": detail_msg,
                }
            if apply_rc == 0 and not conflicted:
                git(path, "add", "-A")
                head = git(path, "rev-parse", "HEAD")
                with state_lock(home):
                    live = load_runtime_state(home, config["scope"])
                    rec = live.setdefault("issues", {}).setdefault(str(issue_number), {"issue_number": issue_number})
                    rec_ws = dict(rec.get("workspace") or ws)
                    rec_ws["base_sha"] = latest_base
                    rec_ws["head_sha"] = head
                    rec_ws["latest_target_sha"] = latest_base
                    rec["workspace"] = rec_ws
                    save_runtime_state(home, live)
                return {"ok": True, "base_sha": latest_base, "head_sha": head, "path": str(path)}
            with state_lock(home):
                live = load_runtime_state(home, config["scope"])
                rec = live.setdefault("issues", {}).setdefault(str(issue_number), {"issue_number": issue_number})
                rec_ws = dict(rec.get("workspace") or ws)
                rec_ws["base_sha"] = latest_base
                rec_ws["head_sha"] = latest_base
                rec_ws["latest_target_sha"] = latest_base
                rec["workspace"] = rec_ws
                save_runtime_state(home, live)
            return {
                "ok": False,
                "reason": "rebase_conflict",
                "conflicts_staged": True,
                "conflicted_files": conflicted,
                "backup_ref": backup_ref,
                "base_sha": latest_base,
                "latest_base": latest_base,
                "detail": str(exc),
            }
        if temp_committed:
            git(path, "reset", "--mixed", "HEAD~1", check=False)
        return {"ok": False, "reason": "rebase_conflict", "detail": str(exc), "latest_base": latest_base}

    # Soft-reset all candidate commits on top of latest_base back into the staged index.
    git(path, "reset", "--soft", latest_base)
    head = git(path, "rev-parse", "HEAD")

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        rec = live.setdefault("issues", {}).setdefault(str(issue_number), {"issue_number": issue_number})
        rec_ws = dict(rec.get("workspace") or ws)
        rec_ws["base_sha"] = latest_base
        rec_ws["head_sha"] = head
        rec_ws["latest_target_sha"] = latest_base
        rec["workspace"] = rec_ws
        save_runtime_state(home, live)

    return {"ok": True, "base_sha": latest_base, "head_sha": head, "path": str(path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage or sync dedicated OTW issue worktrees.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--sync-target", action="store_true", help="Rebase issue worktree onto latest origin target branch")
    args = parser.parse_args(argv)
    home = ensure_safe_path(Path(args.state_dir))
    if not args.sync_target:
        parser.error("--sync-target is required")
    res = sync_worktree_to_target(home, args.issue)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
