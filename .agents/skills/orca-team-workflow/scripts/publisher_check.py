"""Git helper, origin verification, and personal global Git identity checks for publishers and Verify."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from contracts import canonical_repo, is_transient_network_error


def _is_readonly_network_git(args: tuple[str, ...]) -> bool:
    return bool(args and args[0] in ("fetch", "ls-remote"))


def git(repo: str | Path, *args: str, timeout: int = 60, check: bool = True) -> str:
    max_attempts = 3 if _is_readonly_network_git(args) else 1
    proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(max_attempts):
        if attempt > 0:
            time.sleep(0.5 * attempt)
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if attempt + 1 < max_attempts:
                continue
            raise RuntimeError(f"git {' '.join(args[:3])} timed out after {timeout}s") from exc
        if proc.returncode == 0:
            break
        detail = (proc.stderr or proc.stdout or "").strip()
        if attempt + 1 >= max_attempts or not is_transient_network_error(detail):
            break
    assert proc is not None
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"git exited {proc.returncode}").strip()
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {detail}")
    return proc.stdout.strip()


def git_global(*args: str, timeout: int = 15) -> str:
    proc = subprocess.run(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def common_git_dir(repo: str | Path) -> Path:
    raw = git(repo, "rev-parse", "--git-common-dir")
    path = Path(raw)
    if not path.is_absolute():
        path = (Path(repo) / path).resolve()
    return path.resolve()


def repo_origin(repo: str | Path) -> str:
    configured = git(repo, "config", "--get", "remote.origin.url")
    declared = canonical_repo(configured)
    effective_push = git(repo, "remote", "get-url", "--push", "origin", check=False)
    if effective_push and effective_push.startswith(("http://", "https://", "ssh://", "git@")):
        push_repo = canonical_repo(effective_push)
        if push_repo.casefold() != declared.casefold():
            raise ValueError(f"Push origin URL mismatch: {declared} vs {push_repo}")
    return declared


def check_origin(repo: str | Path, expected_repository: str) -> str:
    actual = repo_origin(repo)
    expected = canonical_repo(expected_repository)
    if actual.casefold() != expected.casefold():
        raise ValueError(f"Origin repository mismatch: expected {expected}, found {actual}")
    return actual


def detect_default_branch(repo: str | Path) -> str:
    try:
        output = git(repo, "ls-remote", "--symref", "origin", "HEAD", timeout=30)
        for line in output.splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                return line.removeprefix("ref: refs/heads/").removesuffix("\tHEAD").strip()
    except RuntimeError:
        pass
    try:
        sym = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        return sym.removeprefix("origin/")
    except RuntimeError:
        pass
    current = git(repo, "branch", "--show-current", check=False)
    if current:
        return current
    raise ValueError("Unable to detect default branch from origin; pass --branch explicitly")


def check_git_identity(repo: str | Path) -> dict[str, Any]:
    """Verify the worktree's effective Git author/committer matches the user's global personal identity.

    Never returns raw name or email values so credentials/PII stay out of logs.
    """
    global_name = git_global("config", "--global", "--get", "user.name")
    global_email = git_global("config", "--global", "--get", "user.email")
    eff_name = git(repo, "config", "--get", "user.name", check=False)
    eff_email = git(repo, "config", "--get", "user.email", check=False)

    reasons = []
    if not global_name or not global_email:
        reasons.append("global_git_identity_missing")
    if not eff_name or not eff_email:
        reasons.append("effective_git_identity_missing")
    if global_name and eff_name and global_name != eff_name:
        reasons.append("git_user_name_overridden")
    if global_email and eff_email and global_email.casefold() != eff_email.casefold():
        reasons.append("git_user_email_overridden")
    return {
        "ok": not reasons,
        "matches_global": not reasons,
        "reasons": reasons,
    }


def check_publisher_worktree(
    repo: str | Path,
    *,
    expected_repository: str | None = None,
    require_detached: bool = False,
    require_clean: bool = True,
) -> dict[str, Any]:
    path = Path(repo).expanduser().resolve()
    reasons: list[str] = []
    if not path.is_dir():
        return {"ok": False, "reasons": ["worktree_missing"]}
    if expected_repository:
        try:
            check_origin(path, expected_repository)
        except (RuntimeError, ValueError):
            reasons.append("origin_mismatch")
    if require_clean:
        status = git(path, "status", "--porcelain", check=False)
        if status:
            reasons.append("worktree_not_clean")
    if require_detached:
        branch = git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False)
        if branch:
            reasons.append("worktree_not_detached")
    identity = check_git_identity(path)
    if not identity["ok"]:
        reasons.extend(identity["reasons"])
    head = git(path, "rev-parse", "HEAD", check=False)
    return {
        "ok": not reasons,
        "path": str(path),
        "head": head,
        "identity_ok": identity["ok"],
        "reasons": reasons,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify publisher worktree cleanliness and Git personal identity.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--repository")
    parser.add_argument("--require-detached", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)
    result = check_publisher_worktree(
        args.repo,
        expected_repository=args.repository,
        require_detached=args.require_detached,
        require_clean=not args.allow_dirty,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
