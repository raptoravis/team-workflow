"""Preview or safely clean up closed OTW issue worktrees, local otw/* branches, and origin fix/* branches."""

from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from contracts import valid_sha
from github_api import GitHubClient
from issue_workspace import validate_workspace_record, workspace_policy
from orca_cli import OrcaClient
from publisher_check import check_origin, common_git_dir, git
from qa_paths import is_doki_target
from session_cache import api_session, current_session, parallel_reads
from state_store import ensure_safe_path, load_config, load_runtime_state, save_runtime_state, state_lock

TEST_CACHES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
DEPENDENCIES = {"node_modules", ".venv"}
# DokiWorlds `dev` only: reproducible build outputs/test data may be ignored, never other ignored files.
DOKI_GENERATED = {
    "frontend/src/i18n/gameplay-slice.generated.json",
    "frontend/src/lib/world-first-screen-css.generated.ts",
}
DOKI_OUTPUTS = {
    "backend/.venv/", "frontend/node_modules/", "frontend/.next/", "frontend/.next-e2e/",
    "frontend/.next-run-all/", "frontend/next-env.d.ts", "frontend/tsconfig.tsbuildinfo",
}
REMOTE_CHUNK = 64
GIT_OPERATIONS = (
    "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD",
    "rebase-apply", "rebase-merge", "sequencer", "BISECT_START", "index.lock",
)


def registered_worktrees(repo: Path) -> dict[Path, dict[str, str]]:
    session = current_session()
    repo_key = str(Path(repo).resolve())
    if session is not None:
        with session.lock:
            cached = session.worktrees.get(repo_key)
        if cached is not None:
            return copy.deepcopy(cached)
    entries: dict[Path, dict[str, str]] = {}
    raw = git(repo, "worktree", "list", "--porcelain", "-z")
    for block in raw.split("\0\0"):
        if not block:
            continue
        fields: dict[str, str] = {}
        for line in block.split("\0"):
            if not line:
                continue
            k, sep, v = line.partition(" ")
            fields[k] = v if sep else "1"
        if "worktree" in fields:
            entries[Path(fields["worktree"]).resolve()] = fields
    if session is not None:
        with session.lock:
            session.worktrees[repo_key] = copy.deepcopy(entries)
    return entries


def _parse_ls_remote(listing: str, target: str) -> dict[str, str]:
    refs: dict[str, str] = {}
    for line in listing.splitlines():
        if "\t" not in line:
            continue
        value, ref = line.split("\t", 1)
        if value.startswith("ref: refs/heads/") and ref == "HEAD":
            refs["HEAD"] = value.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/") and valid_sha(value):
            refs[ref] = value
    if not refs.get("refs/heads/" + target) or not refs.get("HEAD"):
        raise ValueError("无法核实 origin 目标分支或默认分支")
    return refs


def remote_heads_batch(repo: Path, target: str, remotes: list[str]) -> tuple[str, str, dict[str, str]]:
    """Fetch origin HEAD, target branch, and all candidate remote branches in a single ls-remote call."""
    unique_remotes = [r for r in dict.fromkeys(remotes) if r]
    # Chunk candidate refs so a long backlog never exceeds the OS command-line limit.
    chunks = [unique_remotes[i:i + REMOTE_CHUNK] for i in range(0, len(unique_remotes), REMOTE_CHUNK)] or [[]]
    refs: dict[str, str] = {}
    for chunk in chunks:
        args = ["ls-remote", "--symref", "origin", "HEAD", f"refs/heads/{target}"]
        args.extend(f"refs/heads/{r}" for r in chunk)
        parsed = _parse_ls_remote(git(repo, *args, timeout=60), target)
        if refs and (
            refs["HEAD"] != parsed["HEAD"] or refs[f"refs/heads/{target}"] != parsed[f"refs/heads/{target}"]
        ):
            raise ValueError("origin 目标分支或默认分支在扫描期间发生变化，请重试")
        refs.update(parsed)
    remote_map = {r: refs[f"refs/heads/{r}"] for r in unique_remotes if f"refs/heads/{r}" in refs}
    return refs["HEAD"], refs[f"refs/heads/{target}"], remote_map


def remote_heads(repo: Path, target: str, remote: str | None) -> tuple[str, str, str | None]:
    args = ["ls-remote", "--symref", "origin", "HEAD", f"refs/heads/{target}"]
    if remote:
        args.append(f"refs/heads/{remote}")
    listing = git(repo, *args, timeout=60)
    refs = _parse_ls_remote(listing, target)
    return refs["HEAD"], refs[f"refs/heads/{target}"], refs.get(f"refs/heads/{remote}") if remote else None


def local_tip(repo: Path, branch: str) -> str | None:
    ref = f"refs/heads/{branch}"
    rows = git(repo, "for-each-ref", "--format=%(refname)%09%(objectname)", ref, check=False)
    if not rows:
        return None
    parts = rows.split("\t")
    if len(parts) != 2 or parts[0] != ref or not valid_sha(parts[1]):
        raise ValueError(f"本地分支引用异常: {branch}")
    return parts[1]


def _has_symlink_or_junction_component(path: Path) -> bool:
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or getattr(candidate, "is_junction", lambda: False)():
            return True
    return False


def only_test_databases(directory: Path, issue: int | str, tracked: Any = ()) -> bool:
    """Git reports a whole ignored directory or single ignored files; never assume all its data is disposable."""
    if _has_symlink_or_junction_component(directory) or not directory.is_dir():
        return False
    num = re.escape(str(issue).lower().lstrip("#"))
    pattern = re.compile(r"(?:pytest-import|(?:[a-z]+-?)?" + num + r"-e2e-[0-9]+)\.db(?:-shm|-wal|-journal)?")
    return all(
        child.is_file() and not child.is_symlink() and (child.name in tracked or pattern.fullmatch(child.name))
        for child in directory.iterdir()
    )


def check_worktree_files(
    path: Path, row: dict[str, Any], include_caches: bool, *, snapshot: bool, doki: bool = False,
) -> str | None:
    status = git(
        path, "--no-optional-locks", "status", "--porcelain=v2", "-z",
        "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=none",
    )
    dependencies: list[str] = []
    generated: list[str] = []
    outputs: set[str] = set()
    data_checked: bool | None = None
    for line in status.split("\0"):
        if not line:
            continue
        # Only unstaged regular-file edits to these exact build outputs are restorable.
        if doki and line.startswith("1 .M N... 100644 100644 100644 "):
            changed = line.split(" ", 8)[-1]
            if changed in DOKI_GENERATED:
                generated.append(changed)
                continue
        if not line.startswith("! "):
            return "有改动或未跟踪文件"
        name = line[2:]
        ignored = PurePosixPath(name)
        dirs = ignored.parts if name.endswith("/") else ignored.parts[:-1]
        if TEST_CACHES.intersection(dirs):
            continue
        if doki and name in DOKI_OUTPUTS:
            outputs.add(name)
        elif doki and (name == "backend/data/" or (not name.endswith("/") and ignored.parts[:-1] == ("backend", "data"))):
            if data_checked is None:
                tracked = () if name == "backend/data/" else {
                    PurePosixPath(p).name for p in git(path, "ls-files", "-z", "--", "backend/data").split("\0")
                    if p and PurePosixPath(p).parts[:-1] == ("backend", "data")
                }
                data_checked = only_test_databases(path / "backend/data", row.get("issue", ""), tracked)
            if not data_checked:
                return f"有其他 Git 忽略的文件 {name}"
            outputs.add("backend/data/")
        elif name.endswith("/") and ignored.name in DEPENDENCIES:
            dependencies.append(name)
        else:
            return f"有其他 Git 忽略的文件 {name}"
    if dependencies and not include_caches:
        return "有被忽略的依赖目录 " + ", ".join(sorted(dependencies))
    deps_sorted = sorted(dependencies)
    all_outputs = sorted(outputs.union(dependencies))
    if snapshot:
        row["caches"] = deps_sorted
        row["generated"] = sorted(generated)
        row["outputs"] = all_outputs
    elif (
        row.get("caches") != deps_sorted
        or row.get("generated", []) != sorted(generated)
        or row.get("outputs", []) != all_outputs
    ):
        return "生成文件或缓存清单在清理前已变化"
    return None


def local_check(
    repo: Path, path: Path, row: dict[str, Any], include_caches: bool, *, snapshot: bool = False, doki: bool = False,
) -> str | None:
    entries = registered_worktrees(repo)
    entry = entries.get(path)
    if not entry or "locked" in entry or "prunable" in entry:
        return "未登记、已锁定或登记失效"
    if (
        path == repo
        or path.resolve() != path
        or Path.cwd().resolve().is_relative_to(path)
        or not (path / ".git").is_file()
        or (path / ".git").is_symlink()
        or common_git_dir(path) != common_git_dir(repo)
        or Path(git(path, "rev-parse", "--show-toplevel")).resolve() != path
    ):
        return "当前目录或仓库归属异常"
    ref = f"refs/heads/{row['branch']}"
    if entry.get("branch") != ref and "detached" not in entry:
        return "本地分支与登记不符"
    if any(p != path and other.get("branch") == ref for p, other in entries.items()):
        return "另一工作树正在使用本地分支"
    tip = local_tip(repo, row["branch"])
    if snapshot:
        row["head"] = entry.get("HEAD")
        row["local_sha"] = tip
    elif entry.get("HEAD") != row.get("head") or tip != row.get("local_sha"):
        return "工作树或本地分支已变化"
    git_dir = Path(git(path, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / op).exists() for op in GIT_OPERATIONS):
        return "Git 操作尚未结束"
    # Git status and worktree remove can both overlook changes hidden by these index flags.
    if any(
        line and (line[0].islower() or line[0] == "S")
        for line in git(path, "ls-files", "-v", "-z").split("\0")
    ):
        return "存在 assume-unchanged 或 skip-worktree 文件"
    return check_worktree_files(path, row, include_caches, snapshot=snapshot, doki=doki)


def _ensure_target_object(repo: Path, target: str, target_sha: str | None) -> None:
    """Fetch origin/<target> only when target_sha is not yet in the local object store."""
    if not valid_sha(target_sha):
        return
    if git(repo, "cat-file", "-t", str(target_sha), check=False) == "commit":
        return
    try:
        git(repo, "fetch", "--no-tags", "origin", f"refs/heads/{target}", timeout=60)
    except RuntimeError:
        pass


def _is_merged(repo: Path, sha: str, target_sha: str, entry: dict[str, Any]) -> bool:
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", sha, target_sha)
        return True
    except RuntimeError:
        pass
    # Handle squash/merge commits recorded in state when PR head was squashed into target.
    merged = entry.get("merged") or {}
    pub = entry.get("published") or {}
    merge_sha = merged.get("merge_sha")
    if valid_sha(merge_sha) and pub.get("head_sha") == sha:
        try:
            git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merge_sha, target_sha)
            return True
        except RuntimeError:
            pass
    return False


def _check_branch_only(repo: Path, row: dict[str, Any], *, snapshot: bool = False) -> str | None:
    """Validate state when the worktree directory was already removed in a prior partial cleanup."""
    entries = registered_worktrees(repo)
    ref = f"refs/heads/{row['branch']}"
    if any(other.get("branch") == ref for other in entries.values()):
        return "另一工作树正在使用本地分支"
    tip = local_tip(repo, row["branch"])
    if snapshot:
        row["head"] = None
        row["local_sha"] = tip
        row["caches"] = []
        row["generated"] = []
        row["outputs"] = []
    elif tip != row.get("local_sha"):
        return "本地分支已变化"
    return None


def delete_merged_remote_branch(
    repo: Path,
    config: dict[str, Any],
    entry: dict[str, Any],
    remote_branch: str | None,
    *,
    expected_sha: str | None = None,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    """Safely delete a merged origin delivery branch using exact-SHA verification and lease (with GitHub API fallback)."""
    target = config["branch"]
    if not remote_branch or remote_branch == target:
        return {"deleted": False, "skipped": "invalid_or_target_branch"}
    pub = entry.get("published") if isinstance(entry.get("published"), dict) else {}
    if pub.get("delegated_pr"):
        return {"deleted": False, "skipped": "delegated_external_branch", "remote": remote_branch}
    check_origin(repo, config["repository"])
    default, target_sha, remote_sha = remote_heads(repo, target, remote_branch)
    if not remote_sha:
        return {"deleted": False, "already_deleted": True, "remote": remote_branch}
    if default == remote_branch:
        return {"deleted": False, "skipped": "default_branch", "remote": remote_branch}
    if valid_sha(expected_sha) and remote_sha != expected_sha:
        return {"deleted": False, "skipped": "remote_branch_moved", "remote": remote_branch}
    _ensure_target_object(repo, target, target_sha)
    if not _is_merged(repo, remote_sha, target_sha, entry):
        return {"deleted": False, "skipped": "not_merged", "remote": remote_branch}
    ref = f"refs/heads/{remote_branch}"
    try:
        git(
            repo,
            "-c", "remote.origin.mirror=false",
            "push", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{remote_sha}",
            "origin", ":" + ref,
            timeout=90,
        )
    except RuntimeError:
        if gh is None or not hasattr(gh, "api"):
            raise
        # Verify remote head has not moved right before GitHub REST fallback delete.
        _, _, recheck_sha = remote_heads(repo, target, remote_branch)
        if recheck_sha != remote_sha:
            return {"deleted": False, "skipped": "remote_branch_moved", "remote": remote_branch}
        try:
            gh.api(
                f"repos/{config['repository']}/git/refs/heads/{quote(remote_branch, safe='')}",
                method="DELETE", expect_json=False,
            )
        except RuntimeError as exc:
            msg = str(exc).lower()
            # A bare 422 can also mean a protected branch; only an explicit missing ref is "already deleted".
            if "404" in msg or "reference does not exist" in msg:
                return {"deleted": False, "already_deleted": True, "remote": remote_branch}
            raise
    return {"deleted": True, "remote": remote_branch, "sha": remote_sha}


def remove_group(
    repo: Path,
    config: dict[str, Any],
    path: Path | None,
    row: dict[str, Any],
    include_caches: bool,
    *,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
) -> None:
    target = config["branch"]
    remote = row.get("remote")
    check_origin(repo, config["repository"])
    doki = is_doki_target(config["repository"], target)
    if path is not None and path.exists():
        state_validator = lambda: local_check(repo, path, row, include_caches, doki=doki)
    elif row.get("branch"):
        state_validator = lambda: _check_branch_only(repo, row)
    else:
        state_validator = lambda: None

    if row.get("remote_sha") and remote:
        default, target_sha, remote_sha = remote_heads(repo, target, remote)
        if (
            target_sha != row["target_sha"]
            or remote_sha != row["remote_sha"]
            or default in (remote, row.get("branch"))
            or state_validator()
        ):
            raise ValueError("清理前远端分支或工作树状态已变化")
        ref = f"refs/heads/{remote}"
        try:
            git(
                repo,
                "-c", "remote.origin.mirror=false",
                "push", "--no-follow-tags", "--recurse-submodules=no",
                f"--force-with-lease={ref}:{row['remote_sha']}",
                "origin", ":" + ref,
                timeout=90,
            )
        except RuntimeError:
            if gh is None or not hasattr(gh, "api"):
                raise
            _, recheck_target, recheck_sha = remote_heads(repo, target, remote)
            if recheck_target != row["target_sha"] or recheck_sha != row["remote_sha"]:
                raise ValueError("清理前远端分支或目标分支已变化") from None
            try:
                gh.api(
                    f"repos/{config['repository']}/git/refs/heads/{quote(remote, safe='')}",
                    method="DELETE",
                    expect_json=False,
                )
            except RuntimeError as exc:
                msg = str(exc).lower()
                if "404" not in msg and "reference does not exist" not in msg:
                    raise
        row["completed"].append("remote")

    default, target_sha, remote_sha = remote_heads(repo, target, remote)
    if remote_sha or target_sha != row["target_sha"] or default in (row.get("branch"), remote):
        raise ValueError("远端分支回读校验不符")
    if state_validator():
        raise ValueError("本地工作树或分支状态变化")

    remote_workspaces = row.get("remote_workspaces") or {}
    if orca and isinstance(remote_workspaces, dict) and remote_workspaces:
        cleaned_servers: list[str] = []
        for server, selector in sorted(remote_workspaces.items()):
            if not server or not selector:
                continue
            orca.worktree_rm(str(selector), delete_branch=True, environment=str(server))
            cleaned_servers.append(str(server))
        if cleaned_servers:
            row["cleaned_remote_servers"] = cleaned_servers
            row["completed"].append("remote_worktree")

    existed_before = bool(path is not None and path.exists())
    if existed_before and row.get("generated"):
        # Keep Git's normal worktree-removal protections for every other path.
        git(path, "restore", "--worktree", "--", *row["generated"])
        row["completed"].append("generated")
    # Best-effort unregister from Orca before git worktree remove if tracked.
    if orca and row.get("orca_worktree_id"):
        try:
            orca.worktree_rm(f"id:{row['orca_worktree_id']}")
        except Exception:
            pass
        session = current_session()
        if session is not None:
            with session.lock:
                session.worktrees.pop(str(Path(repo).resolve()), None)

    if path is not None and path.exists():
        for attempt in range(3):
            try:
                git(repo, "worktree", "remove", "--", str(path))
                break
            except RuntimeError:
                if not path.exists():
                    break
                if attempt == 2:
                    raise
                time.sleep(0.5)
    if existed_before and path is not None and not path.exists():
        row["completed"].append("worktree")

    if row.get("local_sha") and row.get("branch"):
        ref = f"refs/heads/{row['branch']}"
        if any(e.get("branch") == ref for e in registered_worktrees(repo).values()):
            raise ValueError("本地分支仍被其他工作树检出")
        if local_tip(repo, row["branch"]):
            git(repo, "update-ref", "--no-deref", "-d", ref, row["local_sha"])
        row["completed"].append("local")

    if (row.get("branch") and local_tip(repo, row["branch"])) or (path is not None and path.exists()):
        raise ValueError("本地清理结果核验失败")


def cleanup(
    home: Path,
    *,
    issues: tuple[int, ...] = (),
    apply: bool = False,
    include_caches: bool = False,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
) -> dict[str, Any]:
    with api_session():
        return _cleanup_in_session(
            home, issues=issues, apply=apply, include_caches=include_caches, gh=gh, orca=orca
        )


def _cleanup_in_session(
    home: Path,
    *,
    issues: tuple[int, ...] = (),
    apply: bool = False,
    include_caches: bool = False,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
) -> dict[str, Any]:
    safe_home = ensure_safe_path(home)
    config = load_config(safe_home)
    repo = ensure_safe_path(Path(config["repo_dir"]).expanduser())
    check_origin(repo, config["repository"])
    policy = workspace_policy(repo, config)
    target = config["branch"]

    gh = gh or GitHubClient(config["repository"], cwd=repo)
    state = load_runtime_state(safe_home, config["scope"])

    issue_filter = set(issues)
    eligible: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    candidate_remotes: list[str] = []
    for num_str, entry in (state.get("issues") or {}).items():
        if issue_filter and int(num_str) not in issue_filter:
            continue
        ws = entry.get("workspace")
        pub = entry.get("published")
        rem = (ws.get("remote") if isinstance(ws, dict) else None) or (pub.get("remote_branch") if isinstance(pub, dict) else None)
        if rem:
            candidate_remotes.append(str(rem))
        for prev_ws in (entry.get("previous_workspaces") or ()):
            if isinstance(prev_ws, dict) and prev_ws.get("remote"):
                candidate_remotes.append(str(prev_ws["remote"]))
        for prev_del in (entry.get("previous_deliveries") or ()):
            prev_pub = prev_del.get("published") if isinstance(prev_del, dict) else None
            if isinstance(prev_pub, dict) and prev_pub.get("remote_branch"):
                candidate_remotes.append(str(prev_pub["remote_branch"]))

    # Pre-fetch GitHub issue states, remote branch heads, and local worktree registry in parallel.
    def _load_bulk_issues() -> dict[int, dict[str, Any]]:
        if not hasattr(gh, "list_issues"):
            return {}
        try:
            return {
                int(item["number"]): item
                for item in gh.list_issues(state="all", limit=1000)
                if isinstance(item, dict) and item.get("number") is not None
            }
        except Exception:
            return {}

    def _load_batched_origin() -> tuple[str, str, dict[str, str]] | None:
        if not candidate_remotes:
            return None
        try:
            return remote_heads_batch(repo, target, candidate_remotes)
        except Exception:
            return None

    prefetch = parallel_reads({
        "issues": _load_bulk_issues,
        "origin": _load_batched_origin,
        "worktrees": lambda: registered_worktrees(repo),
    })
    bulk_issues: dict[int, dict[str, Any]] = prefetch["issues"]
    batched_origin: tuple[str, str, dict[str, str]] | None = prefetch["origin"]

    for num_str, entry in sorted((state.get("issues") or {}).items(), key=lambda kv: int(kv[0])):
        num = int(num_str)
        if issue_filter and num not in issue_filter:
            continue
        primary_ws = entry.get("workspace") if isinstance(entry.get("workspace"), dict) else None
        primary_pub = entry.get("published") if isinstance(entry.get("published"), dict) else None
        raw_remote_ws = entry.get("remote_workspaces")
        primary_remote_ws = (
            {str(k): str(v) for k, v in raw_remote_ws.items() if k and v}
            if isinstance(raw_remote_ws, dict)
            else {}
        )
        groups: list[tuple[int | None, dict[str, Any] | None, dict[str, Any] | None, dict[str, str], dict[str, Any]]] = [
            (None, primary_ws, primary_pub, primary_remote_ws, entry)
        ]
        prev_ws_list = entry.get("previous_workspaces") if isinstance(entry.get("previous_workspaces"), list) else []
        prev_del_list = entry.get("previous_deliveries") if isinstance(entry.get("previous_deliveries"), list) else []
        prev_rem_ws_list = (
            entry.get("previous_remote_workspaces")
            if isinstance(entry.get("previous_remote_workspaces"), list)
            else []
        )
        for idx in range(max(len(prev_ws_list), len(prev_del_list), len(prev_rem_ws_list))):
            p_ws = prev_ws_list[idx] if idx < len(prev_ws_list) and isinstance(prev_ws_list[idx], dict) else None
            p_del = prev_del_list[idx] if idx < len(prev_del_list) and isinstance(prev_del_list[idx], dict) else {}
            p_pub = p_del.get("published") if isinstance(p_del.get("published"), dict) else None
            raw_p_rem = prev_rem_ws_list[idx] if idx < len(prev_rem_ws_list) else None
            p_rem_ws = (
                {str(k): str(v) for k, v in raw_p_rem.items() if k and v}
                if isinstance(raw_p_rem, dict)
                else {}
            )
            eff_entry = {**entry, "published": p_pub, "merged": p_del.get("merged") or entry.get("merged")}
            groups.append((idx, p_ws, p_pub, p_rem_ws, eff_entry))

        for prev_index, ws, pub, remote_workspaces, eff_entry in groups:
            pub_remote = None
            if isinstance(pub, dict) and pub.get("remote_branch") and not pub.get("delegated_pr"):
                pub_remote = str(pub["remote_branch"])
            remote_name = (ws.get("remote") if ws else None) or pub_remote
            if not (ws and ws.get("path")) and not remote_workspaces and not remote_name:
                continue

            row: dict[str, Any] = {
                "issue": num,
                "path": ws["path"] if (ws and ws.get("path")) else None,
                "branch": ws.get("branch") if ws else None,
                "remote": remote_name,
                "orca_worktree_id": ws.get("orca_worktree_id") if ws else None,
                "remote_workspaces": remote_workspaces,
                "completed": [],
            }
            if prev_index is not None:
                row["prev_index"] = prev_index

            path: Path | None = None
            if ws and ws.get("path"):
                try:
                    path = validate_workspace_record(ws, policy, num)
                except Exception as exc:
                    kept.append({**row, "reason": f"登记校验失败: {exc}"})
                    continue

            has_worktree = bool(path is not None and path.exists())
            has_local_branch = bool(row["branch"] and local_tip(repo, row["branch"]))
            del_cleaned = (
                prev_index is not None
                and prev_index < len(prev_del_list)
                and isinstance(prev_del_list[prev_index], dict)
                and prev_del_list[prev_index].get("state") == "cleaned"
            )
            ws_cleaned = (ws.get("state") == "cleaned") if ws else del_cleaned
            if (
                ws_cleaned
                and not has_worktree
                and not has_local_branch
                and not remote_workspaces
                and not remote_name
            ):
                continue
            if (
                ws_cleaned
                and not has_worktree
                and not has_local_branch
                and not remote_workspaces
                and (batched_origin is None or not batched_origin[2].get(str(remote_name or "")))
            ):
                continue

            if entry.get("active_worker"):
                kept.append({**row, "reason": "仍有活动 Worker 在途"})
                continue

            gh_issue = bulk_issues.get(num)
            if gh_issue is None:
                try:
                    gh_issue = gh.get_issue(num)
                except Exception as exc:
                    kept.append({**row, "reason": f"无法读取 GitHub 工单状态: {exc}"})
                    continue

            if gh_issue.get("state") != "CLOSED":
                kept.append({**row, "reason": "工单尚未关闭"})
                continue

            if target in (row["branch"], row["remote"]):
                kept.append({**row, "reason": "禁止删除目标分支"})
                continue

            if batched_origin is not None:
                default, target_sha, remote_map = batched_origin
                remote_sha = remote_map.get(row["remote"]) if row.get("remote") else None
            else:
                try:
                    default, target_sha, remote_sha = remote_heads(repo, target, row["remote"])
                except Exception as exc:
                    kept.append({**row, "reason": f"无法核实 origin 引用: {exc}"})
                    continue
            row["target_sha"] = target_sha
            row["remote_sha"] = remote_sha

            if not has_worktree and not has_local_branch and not remote_sha and not remote_workspaces:
                continue

            if has_worktree and path is not None:
                local_reason = local_check(
                    repo, path, row, include_caches, snapshot=True, doki=is_doki_target(config["repository"], target),
                )
            elif row["branch"]:
                local_reason = _check_branch_only(repo, row, snapshot=True)
            else:
                local_reason = None
            if local_reason:
                kept.append({**row, "reason": local_reason})
                continue

            if default in (row["branch"], row["remote"]):
                kept.append({**row, "reason": "禁止删除默认分支"})
                continue

            shas_to_verify = {s for s in (row.get("head"), row.get("local_sha"), row.get("remote_sha")) if s}
            if shas_to_verify:
                _ensure_target_object(repo, target, target_sha)
            if any(not _is_merged(repo, sha, target_sha, eff_entry) for sha in shas_to_verify):
                kept.append({**row, "reason": "无法确认工作树、本地分支和远端分支均已合入 origin 目标分支"})
                continue

            eligible.append(row)

    if apply and eligible:
        with state_lock(safe_home):
            live_state = load_runtime_state(safe_home, config["scope"])
            for row in eligible:
                try:
                    remove_group(
                        repo,
                        config,
                        Path(row["path"]) if row.get("path") else None,
                        row,
                        include_caches,
                        orca=orca,
                        gh=gh,
                    )
                    removed.append(row)
                    item = live_state.get("issues", {}).get(str(row["issue"]))
                    if isinstance(item, dict):
                        p_idx = row.get("prev_index")
                        cleaned_servers = row.get("cleaned_remote_servers") or []
                        if isinstance(p_idx, int):
                            if isinstance(item.get("previous_workspaces"), list) and p_idx < len(item["previous_workspaces"]):
                                if isinstance(item["previous_workspaces"][p_idx], dict):
                                    item["previous_workspaces"][p_idx]["state"] = "cleaned"
                            if isinstance(item.get("previous_deliveries"), list) and p_idx < len(item["previous_deliveries"]):
                                if isinstance(item["previous_deliveries"][p_idx], dict):
                                    item["previous_deliveries"][p_idx]["state"] = "cleaned"
                            if (
                                cleaned_servers
                                and isinstance(item.get("previous_remote_workspaces"), list)
                                and p_idx < len(item["previous_remote_workspaces"])
                                and isinstance(item["previous_remote_workspaces"][p_idx], dict)
                            ):
                                for srv in cleaned_servers:
                                    item["previous_remote_workspaces"][p_idx].pop(srv, None)
                                if all(not d for d in item["previous_remote_workspaces"] if isinstance(d, dict)):
                                    item.pop("previous_remote_workspaces", None)
                        else:
                            if isinstance(item.get("workspace"), dict):
                                item["workspace"]["state"] = "cleaned"
                            if cleaned_servers and isinstance(item.get("remote_workspaces"), dict):
                                for srv in cleaned_servers:
                                    item["remote_workspaces"].pop(srv, None)
                                if not item["remote_workspaces"]:
                                    item.pop("remote_workspaces", None)
                except Exception as exc:
                    failed.append({**row, "error": str(exc)})
            save_runtime_state(safe_home, live_state)

    return {
        "mode": "apply" if apply else "preview",
        "repository": config["repository"],
        "target": target,
        "root": policy["root"],
        "include_caches": include_caches,
        "eligible": eligible,
        "kept": kept,
        "removed": removed,
        "failed": failed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Preview or clean up closed OTW issue worktrees and branches.", allow_abbrev=False,
    )
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--issue", type=int, action="append", default=[], help="Restrict cleanup to specific issue number(s)")
    parser.add_argument("--include-caches", action="store_true", help="Also allow removing ignored node_modules/.venv")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        res = cleanup(
            Path(args.state_dir).expanduser().resolve(),
            issues=tuple(args.issue),
            apply=args.apply,
            include_caches=args.include_caches,
            orca=OrcaClient(),
        )
    except (ValueError, RuntimeError, OSError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"清理中止，请重新预览。{error}\n")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if not res["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
