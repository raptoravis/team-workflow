"""预览或清理已结工单的工作树、本地分支和 origin 交付分支。"""

import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import time
from urllib.parse import quote

import cleanup_rules
import multica_api as api
from cleanup import inventory
from installation_lock import installation_lock
from issue_workspace import validate_record, workspace_names, workspace_policy
from native_contract import parse_published, valid_sha
from publisher_check import check_origin
from setup_workflow import common, git
from workflow_admin import project_issues


POLICY_UNAVAILABLE = "无法核实目标版本的 .mtw/cleanup.json"
OPERATIONS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "rebase-apply",
              "rebase-merge", "sequencer", "BISECT_START", "index.lock")
WORKTREE_ROLES = {"Devbot", "Featurebot", "Scanbot", "Testcasebot", "Testbot", "Reviewbot", "Verifybot"}


def workspace_runtimes(nodes, policy):
    return {n["runtime_id"] for n in nodes if n["role"] in WORKTREE_ROLES
            and n.get("issue_workspace_policy") == policy and n.get("runtime_id")}


def workspace_daemons(config, runtimes, ids):
    return {r["id"]: r["daemon_id"] for r in runtimes
            if isinstance(r, dict) and r.get("id") in ids and r.get("owner_id") == config["owner"]
            and r.get("workspace_id") == config["workspace"] and r.get("daemon_id")}


def registered(repo):
    entries = {}
    for block in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        if block:
            fields = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
            entries[Path(fields["worktree"]).resolve()] = fields
    return entries


def _parse_ls_remote(listing, target):
    refs = {}
    for line in listing.splitlines():
        value, ref = line.split("\t")
        if value.startswith("ref: refs/heads/") and ref == "HEAD":
            refs["HEAD"] = value.removeprefix("ref: refs/heads/")
        elif ref.startswith("refs/heads/") and valid_sha(value):
            refs[ref] = value
        elif ref != "HEAD":
            raise ValueError("无法核实 origin 引用")
    if not refs.get("refs/heads/" + target) or not refs.get("HEAD"):
        raise ValueError("无法核实 origin 目标分支或默认分支")
    return refs


def batch_remote_heads(repo, target, remotes):
    """Read upstream HEAD, target branch, and candidate delivery branches in batched ls-remote calls."""
    unique_remotes = sorted({r for r in remotes if r})
    chunks = [unique_remotes[i : i + 64] for i in range(0, len(unique_remotes), 64)] or [[]]
    merged = {}
    for chunk in chunks:
        try:
            listing = git(
                repo, "ls-remote", "--symref", "origin", "HEAD", "refs/heads/" + target,
                *(f"refs/heads/{r}" for r in chunk), timeout=60,
            )
        except (RuntimeError, subprocess.TimeoutExpired):
            raise ValueError("无法读取 origin 分支") from None
        parsed = _parse_ls_remote(listing, target)
        if merged and (merged["HEAD"] != parsed["HEAD"] or merged["refs/heads/" + target] != parsed["refs/heads/" + target]):
            raise ValueError("origin 目标分支或默认分支在扫描期间发生变化，请重试")
        merged.update(parsed)
    return merged


def remote_heads(repo, target, remote):
    """Read the actual upstream refs, including the default branch, without fetching."""
    refs = batch_remote_heads(repo, target, [remote])
    return refs["HEAD"], refs["refs/heads/" + target], refs.get("refs/heads/" + remote)


def local_tip(repo, branch):
    ref = "refs/heads/" + branch
    rows = git(repo, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)", ref)
    if not rows:
        return None
    fields = rows.split("\t")
    if len(fields) != 2 or fields[0] != ref or not valid_sha(fields[1]):
        raise ValueError("本地分支引用异常")
    return fields[1]


def database_inventory(directory, issue, tracked, preserve, rules):
    """Git reports the whole ignored directory or individual ignored files. Never infer that all its data is disposable."""
    if directory.is_symlink() or directory.resolve() != directory or not directory.is_dir():
        return None
    protected = cleanup_rules.preserved_files(rules)
    retained = []
    for child in directory.iterdir():
        if child.is_symlink() or not child.is_file() or child.resolve() != child:
            return None
        if child.name in tracked or cleanup_rules.temporary_database(child.name, issue, rules):
            continue
        if not preserve or child.name not in protected:
            return None
        retained.append(child.name)
    if retained:
        if rules["preserve"] not in retained:
            return None
        with (directory / rules["preserve"]).open("rb") as stream:
            if stream.read(16) != b"SQLite format 3\0":
                return None
    return sorted(retained)


def retain_database(path, row, rules):
    """Keep the actual inodes, including the WAL. Never copy a live SQLite file or overwrite a previous backup."""
    folder = path.parent.with_name("mtw-preserved-" + path.parent.name.removeprefix("mtw-issues-"))
    target = folder / (path.name + "-" + row["head"][:12])
    for directory in (folder, target):
        if directory.is_symlink() or directory.resolve() != directory:
            raise ValueError("数据库保留目录发生重定向")
        directory.mkdir(mode=0o700, exist_ok=True)
    if any(p.name not in row["retain"] for p in target.iterdir()):
        raise ValueError("保留目录已有其他文件")
    for name in row["retain"]:
        src, dest = path / rules["database"] / name, target / name
        if name not in cleanup_rules.preserved_files(rules) or src.resolve() != src or src.is_symlink() or not src.is_file():
            raise ValueError("数据库路径已变化")
        if not dest.exists():
            os.link(src, dest)
        if dest.is_symlink() or dest.resolve() != dest or not dest.samefile(src):
            raise ValueError("数据库保留副本核验失败")
    row["preserved_at"] = str(target)


def check_files(path, row, include_caches, *, rules, snapshot):
    status = git(path, "--no-optional-locks", "status", "--porcelain=v2", "-z",
                 "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=none")
    generated, dependencies, outputs = [], [], set()
    retained, blocked = None, None
    database, verify = rules.get("database"), rules.get("verify")
    for line in status.split("\0"):
        if not line:
            continue
        # Only unstaged regular-file modifications to these exact build outputs.
        if line.startswith("1 .M N... 100644 100644 100644 "):
            name = line.split(" ", 8)[-1]
            if name in rules["generated"]:
                if (path / name).resolve() != path / name or not (path / name).is_file():
                    return "生成文件路径已变化"
                if not git(path, "--no-replace-objects", "ls-tree", row["target_sha"], "--", name).startswith("100644 blob "):
                    return "目标版本未登记该生成文件"
                generated.append(name)
                continue
        if not line.startswith("! "):
            return "有改动或未跟踪文件"
        name = line[2:]
        ignored = PurePosixPath(name)
        # --ignored=matching may report individual children of a cache directory.
        dirs = ignored.parts if name.endswith("/") else ignored.parts[:-1]
        if database and (name == database or (not name.endswith("/") and ignored.parent == PurePosixPath(database))):
            if retained is None:
                tracked = {PurePosixPath(p).name for p in git(path, "ls-files", "-z", "--", database).split("\0")
                           if p and PurePosixPath(p).parent == PurePosixPath(database)}
                retained = database_inventory(path / database, row["issue"], tracked, include_caches, rules)
            if retained is None:
                blocked = "有其他 Git 忽略的文件 " + name
                continue
            outputs.add(database)
        elif rules["tests"].intersection(dirs):
            continue
        elif name in rules["outputs"] or (verify and name.startswith(verify)
                                         and re.fullmatch("[0-9a-f]{10}/", name[len(verify):])):
            entry = path / name
            if (entry.resolve() != entry or entry.is_symlink()
                    or not (entry.is_dir() if name.endswith("/") else entry.is_file())):
                return "生成目录或文件路径已变化"
            outputs.add(name)
        elif name in rules["empty"] or name == rules.get("results"):
            directory = path / name
            if (directory.is_symlink() or directory.resolve() != directory or not directory.is_dir()
                    or any(name != rules.get("results") or f.name != ".last-run.json"
                           or f.is_symlink() or not f.is_file() for f in directory.iterdir())):
                blocked = "有其他 Git 忽略的文件 " + name
                continue
            outputs.add(name)
        elif name.endswith("/") and ignored.name in rules["dependencies"]:
            dependencies.append(name)
        else:
            blocked = "有其他 Git 忽略的文件 " + name
    # A local recovery may evict whole ignored build directories even when a
    # private ignored file blocks removal. Never do so for dirty/unknown files.
    if blocked:
        caches = sorted((outputs | set(dependencies)) & rules["recover"])
        if not (include_caches and row.get("recover_caches") and caches and not generated):
            return blocked
        if any((path / name).resolve() != path / name or (path / name).is_symlink()
               or not (path / name).is_dir() for name in caches):
            return blocked
        if snapshot:
            row["cache_only"] = caches
        elif row.get("cache_only") != caches:
            return "缓存清单已变化"
    elif row.get("cache_only"):
        return "清理范围已变化"
    if dependencies and not include_caches:
        return "有被忽略的依赖目录 " + ", ".join(sorted(dependencies))
    if snapshot:
        row.update(generated=generated, outputs=sorted(outputs.union(dependencies)))
        if retained:
            row["retain"] = retained
    elif (row["generated"] != generated or row["outputs"] != sorted(outputs.union(dependencies))
          or row.get("retain", []) != (retained or [])):
        return "生成文件或缓存清单已变化"
    return None


def local_check(repo, path, row, include_caches, *, rules, snapshot=False, entries=None, repo_common=None):
    entries = registered(repo) if entries is None else entries
    entry = entries.get(path)
    if not entry or "locked" in entry or "prunable" in entry:
        return "未登记、已锁定或登记失效"
    expected_common = common(repo) if repo_common is None else repo_common
    if (path == repo or path.resolve() != path or Path.cwd().is_relative_to(path) or not (path / ".git").is_file()
            or (path / ".git").is_symlink() or common(path) != expected_common
            or Path(git(path, "rev-parse", "--show-toplevel")).resolve() != path):
        return "当前目录或仓库归属异常"
    ref = "refs/heads/" + row["branch"]
    if entry.get("branch") != ref and "detached" not in entry:
        return "本地分支与登记不符"
    if any(p != path and other.get("branch") == ref for p, other in entries.items()):
        return "另一工作树正在使用本地分支"
    tip = local_tip(repo, row["branch"])
    if snapshot:
        row.update(head=entry["HEAD"], local_sha=tip)
    elif entry["HEAD"] != row["head"] or tip != row["local_sha"]:
        return "工作树或本地分支已变化"
    git_dir = Path(git(path, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / op).exists() for op in OPERATIONS):
        return "Git 操作尚未结束"
    # Git status and worktree remove can both overlook changes under these index flags.
    if any(line and (line[0].islower() or line[0] == "S")
           for line in git(path, "ls-files", "-v", "-z").split("\0")):
        return "存在 assume-unchanged 或 skip-worktree 文件"
    return check_files(path, row, include_caches, rules=rules, snapshot=snapshot)


def _ensure_target_object(repo, target, target_sha):
    """Fetch origin/<target> only when target_sha is not yet in the local object store."""
    if not valid_sha(target_sha):
        return
    try:
        if git(repo, "cat-file", "-t", target_sha) == "commit":
            return
    except RuntimeError:
        pass
    try:
        git(repo, "fetch", "--no-tags", "origin", f"refs/heads/{target}", timeout=60)
    except (RuntimeError, subprocess.TimeoutExpired):
        pass


def _is_merged_sha(repo, sha, target_sha, item, *, allow_open_merged=False):
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", sha, target_sha)
        return True
    except RuntimeError:
        pass
    meta = item.get("metadata") or {}
    merged = meta.get("mtw_merged")
    if not isinstance(merged, str) or not isinstance(meta.get("mtw_published"), str):
        return False
    pr_num, sep, merge_sha = merged.partition(":")
    if (allow_open_merged or item.get("status") == "done") and sep and pr_num.isdigit() and valid_sha(merge_sha):
        pub_parts = meta["mtw_published"].split(":", 3)
        if len(pub_parts) == 4 and pub_parts[1] == pr_num and valid_sha(pub_parts[2]) and sha == pub_parts[2]:
            try:
                git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merge_sha, target_sha)
                return True
            except RuntimeError:
                pass
    return False


def _check_branch_only(repo, row, *, snapshot=False, entries=None):
    """Validate state when the worktree directory was already removed in a prior partial cleanup."""
    entries = registered(repo) if entries is None else entries
    ref = "refs/heads/" + row["branch"]
    if any(other.get("branch") == ref for other in entries.values()):
        return "另一工作树正在使用本地分支"
    tip = local_tip(repo, row["branch"])
    if snapshot:
        row.update(head=None, local_sha=tip, generated=[], outputs=[])
    elif tip != row["local_sha"]:
        return "本地分支已变化"
    return None


def plan_branches(repo, config, item, record, path, row, include_caches, *, cached_refs=None, policy_cache=None,
                  entries=None, repo_common=None):
    target = config["branch"]
    remote = workspace_names(item, record)["remote"]
    row["remote"] = remote
    if target in (row["branch"], remote):
        return "禁止删除目标分支"
    if cached_refs is not None:
        default = cached_refs["HEAD"]
        row["target_sha"] = cached_refs["refs/heads/" + target]
        row["remote_sha"] = cached_refs.get("refs/heads/" + remote)
    else:
        default, row["target_sha"], row["remote_sha"] = remote_heads(repo, target, remote)
    if path.exists():
        sha = row["target_sha"]
        try:
            if policy_cache is None:
                policy_cache = {}
            if sha not in policy_cache:
                _ensure_target_object(repo, target, sha)
                policy_cache[sha] = cleanup_rules.load(repo, sha)
            rules = policy_cache[sha]
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            return POLICY_UNAVAILABLE
        row["cleanup_policy"] = rules["digest"]
        reason = local_check(repo, path, row, include_caches, rules=rules, snapshot=True,
                             entries=entries, repo_common=repo_common)
    else:
        reason = _check_branch_only(repo, row, snapshot=True, entries=entries)
    if reason:
        return reason
    if default in (row["branch"], remote):
        return "禁止删除默认分支"
    if row["remote_sha"] and item["metadata"].get("mtw_remote") != remote:
        return "远端分支缺少匹配的工单交付登记"
    published = _extract_published_commit(item["metadata"])
    if row["remote_sha"] and published and row["remote_sha"] != published:
        return "远端分支已离开交付提交"
    shas = {row["head"], row["local_sha"], row["remote_sha"]} - {None}
    if shas and row["head"] is None:
        _ensure_target_object(repo, target, row["target_sha"])
    for sha in shas:
        if not _is_merged_sha(repo, sha, row["target_sha"], item):
            return "无法确认工作树和分支均已合入 origin 目标分支，请核对本地历史"
    return None


def remove_group(repo, config, path, row, include_caches, *, local_only=False, before_remove=None):
    """Use exact old object IDs for both deletions. A rejected push leaves the checkout intact."""
    target, remote = config["branch"], row["remote"]
    rules = None
    if row["head"] is not None:
        rules = cleanup_rules.load(repo, row["target_sha"])
        if row.get("cleanup_policy") != rules["digest"]:
            raise ValueError("工作树清理配置已变化")
    if row.get("cache_only") and not (local_only and include_caches and before_remove
                                      and rules and set(row["cache_only"]) <= rules["recover"]):
        raise ValueError("仅允许已核验的本机缓存回收")
    check_origin(repo, config["repository"])
    def state_check():
        if path.exists() != (row["head"] is not None):
            return "工作树登记已变化"
        if path.exists():
            return local_check(repo, path, row, include_caches, rules=rules)
        return _check_branch_only(repo, row)

    if row["remote_sha"] and not local_only:
        default, target_sha, remote_sha = remote_heads(repo, target, remote)
        if before_remove:
            before_remove()
        if (target_sha != row["target_sha"] or remote_sha != row["remote_sha"]
                or default in (remote, row["branch"]) or state_check()):
            raise ValueError("清理前分支或工作树已变化")
        ref = "refs/heads/" + remote
        git(repo, "-c", "remote.origin.mirror=false", "push", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{row['remote_sha']}", "origin", ":" + ref, timeout=90)
        row["completed"].append("remote")
    default, target_sha, remote_sha = remote_heads(repo, target, remote)
    if (remote_sha != (row["remote_sha"] if local_only else None)
            or target_sha != row["target_sha"] or default in (row["branch"], remote)):
        raise ValueError("远端分支状态变化")
    if before_remove:
        before_remove()
    if state_check():
        raise ValueError("本地工作树状态变化")
    if path.exists():
        if row.get("cache_only"):
            # -X only removes ignored files. No force removal of the worktree or its branches.
            git(path, "--literal-pathspecs", "clean", "-fdX", "--", *row["cache_only"])
            if any((path / name).exists() for name in row["cache_only"]):
                raise ValueError("缓存仍存在")
            row["completed"].append("caches")
            return
        if row.get("retain"):
            retain_database(path, row, rules)
            if state_check() or any(not (Path(row["preserved_at"]) / name).samefile(path / rules["database"] / name)
                                    for name in row["retain"]):
                raise ValueError("保留数据库时工作树已变化")
            row["completed"].append("database_preserved")
        if row["generated"]:
            # Keep Git's normal worktree removal protections for every other path.
            git(path, "restore", "--worktree", "--", *row["generated"])
            row["completed"].append("generated")
        for attempt in range(2):
            try:
                git(repo, "worktree", "remove", "--", str(path))
                break
            except (RuntimeError, OSError):
                if attempt == 0 and path.exists():
                    time.sleep(0.5)
                    if before_remove:
                        before_remove()
                    if row["generated"] or row.get("retain") or state_check():
                        raise ValueError("重试前工作树已变化")
                    continue
                raise
        row["completed"].append("worktree")
    if row["local_sha"]:
        ref = "refs/heads/" + row["branch"]
        if any(e.get("branch") == ref for e in registered(repo).values()):
            raise ValueError("分支已在其他工作树检出")
        git(repo, "update-ref", "--no-deref", "-d", ref, row["local_sha"])
        row["completed"].append("local")
    if local_tip(repo, row["branch"]) or path.exists():
        raise ValueError("本地清理结果不符")


def delete_merged_remote_branch_local(repo, config, item, remote_branch, *, expected_sha=None):
    """Safely delete an already-merged origin delivery branch using local git with exact-SHA lease."""
    target = config["branch"]
    if not remote_branch or remote_branch == target:
        return dict(deleted=False, skipped="invalid_or_target_branch")
    check_origin(repo, config["repository"])
    default, target_sha, remote_sha = remote_heads(repo, target, remote_branch)
    if not remote_sha:
        return dict(deleted=False, already_deleted=True, remote=remote_branch)
    if default == remote_branch:
        return dict(deleted=False, skipped="default_branch", remote=remote_branch)
    if valid_sha(expected_sha) and remote_sha != expected_sha:
        return dict(deleted=False, skipped="remote_branch_moved", remote=remote_branch)
    _ensure_target_object(repo, target, target_sha)
    if not _is_merged_sha(repo, remote_sha, target_sha, item, allow_open_merged=True):
        return dict(deleted=False, skipped="not_merged", remote=remote_branch)
    ref = "refs/heads/" + remote_branch
    git(repo, "-c", "remote.origin.mirror=false", "push", "--no-follow-tags", "--recurse-submodules=no",
        f"--force-with-lease={ref}:{remote_sha}", "origin", ":" + ref, timeout=90)
    return dict(deleted=True, remote=remote_branch, sha=remote_sha, via="git")


def delete_merged_remote_branch_gh(gh_fn, repo_slug_str, target_branch, remote_branch, *, expected_sha=None):
    """Safely delete an already-merged remote branch via GitHub API after verifying exact SHA and default branch."""
    if not gh_fn or not repo_slug_str or not remote_branch or remote_branch == target_branch:
        return dict(deleted=False, skipped="invalid_or_target_branch")
    if not valid_sha(expected_sha):
        return dict(deleted=False, skipped="missing_expected_sha", remote=remote_branch)
    repo_info = gh_fn("api", f"repos/{repo_slug_str}")
    default_branch = repo_info.get("default_branch") if isinstance(repo_info, dict) else None
    if not default_branch or remote_branch == default_branch:
        return dict(deleted=False, skipped="default_branch", remote=remote_branch)
    try:
        ref_info = gh_fn("api", f"repos/{repo_slug_str}/git/ref/heads/{quote(remote_branch, safe='')}")
    except RuntimeError as exc:
        msg = str(exc).lower()
        if "404" in msg or "not found" in msg:
            return dict(deleted=False, already_deleted=True, remote=remote_branch)
        raise
    ref_sha = (ref_info.get("object") or {}).get("sha") if isinstance(ref_info, dict) else None
    if ref_sha != expected_sha:
        return dict(deleted=False, skipped="remote_branch_moved", remote=remote_branch)
    try:
        gh_fn("api", "-X", "DELETE", f"repos/{repo_slug_str}/git/refs/heads/{quote(remote_branch, safe='')}", parse_json=False)
    except RuntimeError as exc:
        msg = str(exc).lower()
        # A bare 422 can also mean a protected branch or other rejection; only treat the explicit
        # "reference does not exist" as already deleted.
        if "404" in msg or "reference does not exist" in msg:
            return dict(deleted=False, already_deleted=True, remote=remote_branch)
        raise
    return dict(deleted=True, remote=remote_branch, sha=expected_sha, via="gh")


def _extract_published_commit(meta):
    pub_parts = str((meta or {}).get("mtw_published") or "").split(":", 3)
    if len(pub_parts) == 4 and valid_sha(pub_parts[2]):
        return pub_parts[2]
    return None


def confirm_closed(cli_fn, config, item):
    """Recheck immediately before deleting: Git and origin inspection may take minutes."""
    iid = item["id"]
    with api.uncached_reads():
        fresh = cli_fn("issue", "get", iid)
        fields = ("mtw_native_scope", "mtw_issue_workspace", "mtw_remote", "mtw_ticket", "mtw_consumed",
                  "mtw_native_handoff", "mtw_merged", "mtw_published", "mtw_pr")
        if (fresh.get("id") != iid or fresh.get("project_id") != config["project"]
                or fresh.get("workspace_id", config["workspace"]) != config["workspace"]
                or fresh.get("status") != item.get("status")
                or any((fresh.get("metadata") or {}).get(k) != item["metadata"].get(k) for k in fields)
                or cli_fn("issue", "runs", iid, "--active") != []):
            raise ValueError("工单、交接或活动 Run 已变化")


def cleanup_merged_issue(
    home,
    item,
    *,
    runtimes_by_id=None,
    cli_fn=None,
    gh_fn=None,
    include_caches=True,
    repo_slug_str=None,
    target_branch=None,
    pr_head_branch=None,
    pr_head_sha=None,
    remote_only=False,
):
    """Best-effort post-merge cleanup for a merged issue's local worktree, local branch, and remote branch.

    Safe to invoke from Dispatchbot without requiring human `user profile get` or nested installation locks.
    When the Dev worktree belongs to another machine (or does not exist locally), still cleans the remote branch.
    """
    meta = item.get("metadata") or {}
    remote_branch = meta.get("mtw_remote") or pr_head_branch
    expected_sha = pr_head_sha if valid_sha(pr_head_sha) else _extract_published_commit(meta)
    iid = item.get("id", "")
    ident = item.get("identifier") or iid

    config = None
    nodes = []
    repo = None
    policy = None
    home_error = None
    if home is not None:
        try:
            home_path = Path(home).absolute()
            if home_path.resolve() != home_path or any(home_path.glob("local-node-*.json.new")):
                raise ValueError("安装目录无效或存在未结束节点更新")
            if any(p.is_symlink() or p.resolve() != p for p in home_path.glob("*.json")):
                raise ValueError("安装记录发生重定向")
            config, nodes, _ = inventory(home_path)
            repo_cand = Path(config["repo_dir"])
            if repo_cand.is_absolute() and repo_cand.resolve() == repo_cand:
                check_origin(repo_cand, config["repository"])
                repo = repo_cand
                policy = workspace_policy(repo, config, common(repo))
        except Exception as exc:
            home_error = str(exc)

    def _cleanup_remote():
        if not remote_branch:
            return dict(deleted=False, skipped="no_remote_branch")
        if repo is not None and config is not None:
            try:
                return delete_merged_remote_branch_local(repo, config, item, remote_branch, expected_sha=expected_sha)
            except Exception as exc:
                if not gh_fn:
                    return dict(deleted=False, error=str(exc))
        if gh_fn and repo_slug_str and (target_branch or (config or {}).get("branch")):
            try:
                return delete_merged_remote_branch_gh(
                    gh_fn,
                    repo_slug_str,
                    target_branch or config["branch"],
                    remote_branch,
                    expected_sha=expected_sha,
                )
            except Exception as exc:
                return dict(deleted=False, error=str(exc))
        return dict(deleted=False, skipped="no_remote_cleaner")

    if remote_only:
        rem_res = _cleanup_remote()
        return dict(
            ok=bool(rem_res.get("deleted") or rem_res.get("already_deleted")),
            mode="remote_only",
            issue=ident,
            completed=["remote"] if rem_res.get("deleted") else [],
            remote=rem_res,
        )

    kept_reason = None
    raw_ws = meta.get("mtw_issue_workspace")
    if repo is not None and config is not None and policy is not None and raw_ws:
        try:
            record = json.loads(raw_ws)
        except (ValueError, TypeError):
            record = None
        if isinstance(record, dict) and isinstance(record.get("path"), str):
            dev_ids = workspace_runtimes(nodes, policy)
            rt_rows = None
            if isinstance(runtimes_by_id, dict):
                rt_rows = list(runtimes_by_id.values())
            elif cli_fn is not None:
                try:
                    rt_rows = cli_fn("runtime", "list")
                except Exception:
                    rt_rows = []
            daemons = workspace_daemons(config, rt_rows or (), dev_ids)
            path = Path(record["path"])
            row = dict(path=str(path), issue=ident, branch=record.get("branch"), completed=[])
            reason = check_issue(item, record, path, config, policy, daemons)
            if not reason and cli_fn is None:
                reason = "无法核实活动 Run"
            if not reason:
                try:
                    active_runs = cli_fn("issue", "runs", iid, "--active")
                except Exception:
                    active_runs = None
                if active_runs != []:
                    reason = "仍有活动 Run 或无法确认"
            if not reason:
                has_local = path.exists() or bool(record.get("branch") and local_tip(repo, record["branch"]))
                reason = plan_branches(repo, config, item, record, path, row, include_caches)
                if not reason and (has_local or row.get("remote_sha")):
                    remove_group(repo, config, path, row, include_caches,
                                 before_remove=lambda: confirm_closed(cli_fn, config, item))
                    return dict(
                        ok=True,
                        mode="local_and_remote",
                        issue=ident,
                        completed=row["completed"],
                    )
                if not reason:
                    return dict(ok=True, mode="already_clean", issue=ident, completed=[])
            if reason == POLICY_UNAVAILABLE:
                return dict(ok=False, mode="local_and_remote", issue=ident, completed=[], kept_reason=reason)
            kept_reason = reason

    rem_res = _cleanup_remote()
    completed = ["remote"] if rem_res.get("deleted") else []
    return dict(
        ok=not raw_ws and bool(rem_res.get("deleted") or rem_res.get("already_deleted")),
        mode="remote_fallback",
        local="deferred" if raw_ws else "not_registered",
        remote_ok=bool(rem_res.get("deleted") or rem_res.get("already_deleted")),
        issue=ident,
        completed=completed,
        remote=rem_res,
        **(dict(kept_reason=kept_reason) if kept_reason else {}),
        **(dict(home_error=home_error) if home_error else {}),
    )


def check_issue(item, record, path, config, policy, daemons):
    meta = item.get("metadata") or {}
    if (item.get("project_id") != config["project"] or meta.get("mtw_native_scope") != policy["scope"]
            or record.get("state") != "ready" or not isinstance(record.get("dev_runtime_id"), str)):
        return "工单归属不符或工作树未就绪"
    daemon = daemons.get(record["dev_runtime_id"])
    try:
        expected = validate_record(record, policy, item["id"], daemon, identifier=item.get("identifier"))
    except (ValueError, TypeError, OSError):
        return "工作树、分支或机器登记不符"
    if expected != path:
        return "登记路径不符"
    if item.get("status") not in ("done", "cancelled", "canceled"):
        return "工单尚未关闭"
    if (meta.get("mtw_native_handoff") or not meta.get("mtw_ticket")
            or meta.get("mtw_ticket") != meta.get("mtw_consumed")):
        return "仍有交接或未消费的票据"
    return None


def local_installation(home):
    home = Path(home).absolute()
    if (home.resolve() != home or any(home.glob("local-node-*.json.new"))
            or any((home / flag).exists() for flag in ("cleanup-state.json", "admin-switch.json"))):
        raise ValueError("请使用原安装目录，先完成未结束的节点更新")
    if any(p.is_symlink() or p.resolve() != p for p in home.glob("*.json")):
        raise ValueError("安装记录发生重定向")
    config, nodes, _ = inventory(home)
    repo = Path(config["repo_dir"])
    if not repo.is_absolute() or repo.resolve() != repo:
        raise ValueError("仓库路径与安装记录不符")
    check_origin(repo, config["repository"])
    policy = workspace_policy(repo, config, common(repo))
    root = Path(policy["root"])
    if root.resolve() != root or root.is_symlink():
        raise ValueError("工单工作树根目录发生重定向")
    dev_ids = workspace_runtimes(nodes, policy)
    if not dev_ids:
        raise ValueError("未找到本套登记的 Dev 工单工作树策略")
    return config, repo, policy, dev_ids


def merged_history_guard(repo, item, row):
    """For a local backlog sweep require both the recorded PR and its merge on target."""
    meta = item["metadata"]
    published = parse_published(meta.get("mtw_published"), allow_skip_review=True)
    merged = meta.get("mtw_merged")
    number, _, merge = merged.partition(":") if isinstance(merged, str) else ("", "", "")
    if (item.get("status") != "done" or not published or number != str(published["pr"])
            or meta.get("mtw_pr") != number or meta.get("mtw_remote") != row["remote"]
            or not valid_sha(merge)):
        return "缺少匹配的已完成交付和合并记录"
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merge, row["target_sha"])
    except RuntimeError:
        return "无法核实合并提交在目标分支上"
    return None


def cleanup(home, *, issues=(), apply=False, include_caches=False, local_only=False):
    selected = {key.strip().casefold() for key in issues}
    if "" in selected:
        raise ValueError("--issue 不能为空")
    if local_only and apply and not selected:
        raise ValueError("本机历史清理需先预览，再用 --issue 指定工单")
    config, repo, policy, dev_ids = local_installation(home)
    root = Path(policy["root"])
    output = dict(mode="apply" if apply else "preview", root=str(root), target=config["branch"],
                  eligible=[], removed=[], kept=[], failed=[])
    if local_only:
        output["local_only"] = True
        volume = root if root.is_dir() else root.parent
        free = shutil.disk_usage(volume).free
        output["disk"] = dict(free_before=free, free_after=free, delta_bytes=0)
    paths = sorted(root.iterdir()) if root.exists() else []
    if not paths:
        return output
    workspace = api.check_scope(config)
    if api.cli("user", "profile", "get")["id"] != config["owner"]:
        raise ValueError("当前账号与本机安装账号不符")
    daemons = workspace_daemons(config, api.cli("runtime", "list"), dev_ids)
    by_path = {}
    for item in project_issues(config, api.cli, fields="id,identifier,project_id,status,metadata"):
        raw = (item.get("metadata") or {}).get("mtw_issue_workspace")
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(record, dict) and isinstance(record.get("path"), str):
            by_path.setdefault(Path(record["path"]), []).append((item, record))

    candidate_remotes = []
    for path in paths:
        matches = by_path.get(path, [])
        if len(matches) != 1:
            continue
        item, record = matches[0]
        if selected and not selected.intersection({item["id"], (item.get("identifier") or "").casefold()}):
            continue
        if not check_issue(item, record, path, config, policy, daemons):
            try:
                candidate_remotes.append(workspace_names(item, record)["remote"])
            except (ValueError, TypeError):
                pass
    policy_cache = {}
    cached_refs = batch_remote_heads(repo, config["branch"], candidate_remotes) if candidate_remotes else None
    cached_entries = registered(repo) if paths else None
    cached_common = common(repo) if paths else None
    for path in paths:
        matches = by_path.get(path, [])
        if selected and not any(selected.intersection({i["id"], (i.get("identifier") or "").casefold()})
                                for i, _ in matches):
            continue
        row = dict(path=str(path))
        if len(matches) != 1:
            output["kept"].append(dict(row, reason="缺少唯一工单登记"))
            continue
        item, record = matches[0]
        iid = item["id"]
        row.update(issue=item.get("identifier") or iid, branch=record.get("branch"))
        reason = check_issue(item, record, path, config, policy, daemons)
        if not reason:
            reason = plan_branches(repo, config, item, record, path, row, include_caches, cached_refs=cached_refs,
                                   policy_cache=policy_cache, entries=cached_entries, repo_common=cached_common)
        if not reason and local_only:
            reason = merged_history_guard(repo, item, row)
        if not reason and apply:
            fresh = api.cli("issue", "get", iid)
            if (fresh["id"] != iid or fresh.get("workspace_id") != workspace
                    or fresh.get("status") != item.get("status")
                    or any((fresh.get("metadata") or {}).get(k) != item["metadata"].get(k)
                           for k in ("mtw_issue_workspace", "mtw_remote", "mtw_ticket",
                                     "mtw_merged", "mtw_published"))):
                reason = "工单登记已变化"
            else:
                reason = check_issue(fresh, record, path, config, policy, daemons)
        if not reason and api.cli("issue", "runs", iid, "--active") != []:
            reason = "仍有活动 Run 或无法确认"
        if reason:
            output["kept"].append(dict(row, reason=reason))
        elif apply:
            row["completed"] = []
            try:
                remove_group(repo, config, path, row, include_caches, local_only=local_only,
                             before_remove=lambda: confirm_closed(api.cli, config, item))
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                output["failed"].append(dict(row, reason="清理中断，请核实已完成步骤及远端状态后重新预览"))
                break
            output["removed"].append(row)
            if cached_entries is not None:
                cached_entries.pop(path, None)
        else:
            output["eligible"].append(row)
    if local_only and apply:
        after = shutil.disk_usage(volume).free
        output["disk"].update(free_after=after, delta_bytes=after - free)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--state-dir", required=True, help="本机管理员或成员套件缓存目录")
    parser.add_argument("--issue", action="append", default=[], help="只处理指定工单号或 UUID，可重复")
    parser.add_argument("--include-caches", action="store_true", help="额外允许移除被 Git 忽略的 node_modules 和 .venv 目录")
    parser.add_argument("--local-only", action="store_true",
                        help="仅处理已合并结单的工作树和本地分支，保留远端分支，报告磁盘可用字节变化。执行时须指定 --issue")
    parser.add_argument("--apply", action="store_true", help="执行删除，未选 --local-only 时还会删除远端交付分支。默认预览")
    args = parser.parse_args(argv)
    try:
        with installation_lock(args.state_dir) if args.apply else nullcontext():
            result = cleanup(args.state_dir, issues=args.issue, apply=args.apply, include_caches=args.include_caches,
                             local_only=args.local_only)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["failed"]:
            parser.exit(1)
    except (ValueError, RuntimeError, OSError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"清理中止，请重新预览。{error}\n")


if __name__ == "__main__":
    main()
