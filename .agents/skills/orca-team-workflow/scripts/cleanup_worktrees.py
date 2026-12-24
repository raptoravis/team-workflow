"""Preview or safely clean up closed OTW issue worktrees, local otw/* branches, and origin fix/* branches."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from contracts import valid_sha
from github_api import GitHubClient
from issue_workspace import validate_workspace_record, workspace_policy
from orca_cli import OrcaClient
from publisher_check import check_origin, common_git_dir, git
from session_cache import api_session, current_session, parallel_reads
from state_store import ensure_safe_path, load_config, load_runtime_state, save_runtime_state, state_lock

TEST_CACHES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
DEPENDENCIES = {"node_modules", ".venv"}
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
    args = ["ls-remote", "--symref", "origin", "HEAD", f"refs/heads/{target}"]
    args.extend(f"refs/heads/{r}" for r in unique_remotes)
    listing = git(repo, *args, timeout=60)
    refs = _parse_ls_remote(listing, target)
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


def check_worktree_files(path: Path, row: dict[str, Any], include_caches: bool, *, snapshot: bool) -> str | None:
    status = git(
        path, "--no-optional-locks", "status", "--porcelain=v2", "-z",
        "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=none",
    )
    dependencies: list[str] = []
    for line in status.split("\0"):
        if not line:
            continue
        if not line.startswith("! "):
            return "有改动或未跟踪文件"
        name = line[2:]
        ignored = PurePosixPath(name)
        dirs = ignored.parts if name.endswith("/") else ignored.parts[:-1]
        if TEST_CACHES.intersection(dirs):
            continue
        if name.endswith("/") and ignored.name in DEPENDENCIES:
            dependencies.append(name)
        else:
            return f"有其他 Git 忽略的文件 {name}"
    if dependencies and not include_caches:
        return "有被忽略的依赖目录 " + ", ".join(sorted(dependencies))
    deps_sorted = sorted(dependencies)
    if snapshot:
        row["caches"] = deps_sorted
    elif row.get("caches") != deps_sorted:
        return "缓存清单在清理前已变化"
    return None


def local_check(repo: Path, path: Path, row: dict[str, Any], include_caches: bool, *, snapshot: bool = False) -> str | None:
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
    return check_worktree_files(path, row, include_caches, snapshot=snapshot)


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
) -> dict[str, Any]:
    """Safely delete a merged origin delivery branch using exact-SHA verification and lease."""
    target = config["branch"]
    if not remote_branch or remote_branch == target:
        return {"deleted": False, "skipped": "invalid_or_target_branch"}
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
    git(
        repo,
        "-c", "remote.origin.mirror=false",
        "push", "--no-follow-tags", "--recurse-submodules=no",
        f"--force-with-lease={ref}:{remote_sha}",
        "origin", ":" + ref,
        timeout=90,
    )
    return {"deleted": True, "remote": remote_branch, "sha": remote_sha}


def remove_group(repo: Path, config: dict[str, Any], path: Path | None, row: dict[str, Any], include_caches: bool, *, orca: OrcaClient | None = None) -> None:
    target = config["branch"]
    remote = row.get("remote")
    check_origin(repo, config["repository"])
    if path is not None and path.exists():
        state_validator = lambda: local_check(repo, path, row, include_caches)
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
        git(
            repo,
            "-c", "remote.origin.mirror=false",
            "push", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{row['remote_sha']}",
            "origin", ":" + ref,
            timeout=90,
        )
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
        git(repo, "worktree", "remove", "--", str(path))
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
        ws = entry.get("workspace") if isinstance(entry.get("workspace"), dict) else None
        pub = entry.get("published") if isinstance(entry.get("published"), dict) else None
        raw_remote_ws = entry.get("remote_workspaces")
        remote_workspaces = (
            {str(k): str(v) for k, v in raw_remote_ws.items() if k and v}
            if isinstance(raw_remote_ws, dict)
            else {}
        )
        remote_name = (ws.get("remote") if ws else None) or (pub.get("remote_branch") if pub else None)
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

        path: Path | None = None
        if ws and ws.get("path"):
            try:
                path = validate_workspace_record(ws, policy, num)
            except Exception as exc:
                kept.append({**row, "reason": f"登记校验失败: {exc}"})
                continue

        has_worktree = bool(path is not None and path.exists())
        has_local_branch = bool(row["branch"] and local_tip(repo, row["branch"]))
        if (
            (not ws or ws.get("state") == "cleaned")
            and not has_worktree
            and not has_local_branch
            and not remote_workspaces
            and not remote_name
        ):
            continue
        if (
            ws
            and ws.get("state") == "cleaned"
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
            local_reason = local_check(repo, path, row, include_caches, snapshot=True)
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
        if any(not _is_merged(repo, sha, target_sha, entry) for sha in shas_to_verify):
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
                    )
                    removed.append(row)
                    item = live_state.get("issues", {}).get(str(row["issue"]))
                    if isinstance(item, dict):
                        if isinstance(item.get("workspace"), dict):
                            item["workspace"]["state"] = "cleaned"
                        cleaned_servers = row.get("cleaned_remote_servers") or []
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
    parser = argparse.ArgumentParser(description="Preview or clean up closed OTW issue worktrees and branches.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--issue", type=int, action="append", default=[], help="Restrict cleanup to specific issue number(s)")
    parser.add_argument("--include-caches", action="store_true", help="Also allow removing ignored node_modules/.venv")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    res = cleanup(
        Path(args.state_dir).expanduser().resolve(),
        issues=tuple(args.issue),
        apply=args.apply,
        include_caches=args.include_caches,
        orca=OrcaClient(),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if not res["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
