"""预览或清理已结工单的工作树、本地分支和 origin 交付分支。"""

import argparse
from contextlib import nullcontext
import json
from pathlib import Path, PurePosixPath
import re
import subprocess

import multica_api as api
from cleanup import inventory
from installation_lock import installation_lock
from issue_workspace import validate_record, workspace_names, workspace_policy
from native_contract import valid_sha
from publisher_check import check_origin
from setup_workflow import common, git
from workflow_admin import project_issues


TEST_CACHES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
DEPENDENCIES = {"node_modules", ".venv"}
DOKI_REPO = "github.com/raptoravis/dokiworlds"
DOKI_GENERATED = {"frontend/src/i18n/gameplay-slice.generated.json",
                  "frontend/src/lib/world-first-screen-css.generated.ts"}
DOKI_OUTPUTS = {"backend/.venv/", "frontend/node_modules/", "frontend/.next/", "frontend/.next-e2e/",
                "frontend/.next-run-all/", "frontend/next-env.d.ts", "frontend/tsconfig.tsbuildinfo"}
OPERATIONS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "rebase-apply",
              "rebase-merge", "sequencer", "BISECT_START", "index.lock")


def registered(repo):
    entries = {}
    for block in git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        if block:
            fields = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
            entries[Path(fields["worktree"])] = fields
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


def only_test_databases(directory, issue, tracked=()):
    """Git reports the whole ignored directory or individual ignored files. Never infer that all its data is disposable."""
    if directory.is_symlink() or directory.resolve() != directory or not directory.is_dir():
        return False
    prefix = re.escape(issue.lower().replace("-", ""))
    pattern = re.compile(r"(?:pytest-import|" + prefix + r"-e2e-[0-9]+)\.db(?:-shm|-wal|-journal)?")
    return all(child.is_file() and not child.is_symlink()
               and (child.name in tracked or pattern.fullmatch(child.name))
               for child in directory.iterdir())


def check_files(path, row, include_caches, *, doki, snapshot):
    status = git(path, "--no-optional-locks", "status", "--porcelain=v2", "-z",
                 "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=none")
    generated, dependencies, outputs = [], [], set()
    data_checked = None
    for line in status.split("\0"):
        if not line:
            continue
        # Only unstaged regular-file modifications to these exact build outputs.
        if doki and line.startswith("1 .M N... 100644 100644 100644 "):
            name = line.split(" ", 8)[-1]
            if name in DOKI_GENERATED:
                generated.append(name)
                continue
        if not line.startswith("! "):
            return "有改动或未跟踪文件"
        name = line[2:]
        ignored = PurePosixPath(name)
        # --ignored=matching may report individual children of a cache directory.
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
                data_checked = only_test_databases(path / "backend/data", row["issue"], tracked)
            if not data_checked:
                return "有其他 Git 忽略的文件 " + name
            outputs.add("backend/data/")
        elif name.endswith("/") and ignored.name in DEPENDENCIES:
            dependencies.append(name)
        else:
            return "有其他 Git 忽略的文件 " + name
    if dependencies and not include_caches:
        return "有被忽略的依赖目录 " + ", ".join(sorted(dependencies))
    if snapshot:
        row.update(generated=generated, outputs=sorted(outputs.union(dependencies)))
    elif row["generated"] != generated or row["outputs"] != sorted(outputs.union(dependencies)):
        return "生成文件或缓存清单已变化"
    return None


def local_check(repo, path, row, include_caches, *, doki, snapshot=False):
    entries = registered(repo)
    entry = entries.get(path)
    if not entry or "locked" in entry or "prunable" in entry:
        return "未登记、已锁定或登记失效"
    if (path == repo or path.resolve() != path or Path.cwd().is_relative_to(path) or not (path / ".git").is_file()
            or (path / ".git").is_symlink() or common(path) != common(repo)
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
    return check_files(path, row, include_caches, doki=doki, snapshot=snapshot)


def _is_merged_sha(repo, sha, target_sha, item):
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", sha, target_sha)
        return True
    except RuntimeError:
        pass
    meta = item.get("metadata") or {}
    merged = meta.get("mtw_merged") or ""
    pr_num, sep, merge_sha = merged.partition(":")
    if item.get("status") == "done" and sep and pr_num.isdigit() and valid_sha(merge_sha):
        pub_parts = (meta.get("mtw_published") or "").split(":", 3)
        if len(pub_parts) == 4 and pub_parts[1] == pr_num and valid_sha(pub_parts[2]) and sha == pub_parts[2]:
            try:
                git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merge_sha, target_sha)
                return True
            except RuntimeError:
                pass
    return False


def plan_branches(repo, config, item, record, path, row, include_caches, *, cached_refs=None):
    target = config["branch"]
    remote = workspace_names(item, record)["remote"]
    row["remote"] = remote
    if target in (row["branch"], remote):
        return "禁止删除目标分支"
    reason = local_check(repo, path, row, include_caches, doki=config["repository"] == DOKI_REPO, snapshot=True)
    if reason:
        return reason
    if cached_refs is not None:
        default = cached_refs["HEAD"]
        row["target_sha"] = cached_refs["refs/heads/" + target]
        row["remote_sha"] = cached_refs.get("refs/heads/" + remote)
    else:
        default, row["target_sha"], row["remote_sha"] = remote_heads(repo, target, remote)
    if default in (row["branch"], remote):
        return "禁止删除默认分支"
    if row["remote_sha"] and item["metadata"].get("mtw_remote") != remote:
        return "远端分支缺少匹配的工单交付登记"
    for sha in {row["head"], row["local_sha"], row["remote_sha"]} - {None}:
        if not _is_merged_sha(repo, sha, row["target_sha"], item):
            return "无法确认工作树和分支均已合入 origin 目标分支，请核对本地历史"
    return None


def remove_group(repo, config, path, row, include_caches):
    """Use exact old object IDs for both deletions. A rejected push leaves the checkout intact."""
    target, remote = config["branch"], row["remote"]
    doki = config["repository"] == DOKI_REPO
    check_origin(repo, config["repository"])
    if row["remote_sha"]:
        default, target_sha, remote_sha = remote_heads(repo, target, remote)
        if (target_sha != row["target_sha"] or remote_sha != row["remote_sha"]
                or default in (remote, row["branch"]) or local_check(repo, path, row, include_caches, doki=doki)):
            raise ValueError("清理前分支或工作树已变化")
        ref = "refs/heads/" + remote
        git(repo, "-c", "remote.origin.mirror=false", "push", "--no-follow-tags", "--recurse-submodules=no",
            f"--force-with-lease={ref}:{row['remote_sha']}", "origin", ":" + ref, timeout=90)
        row["completed"].append("remote")
    default, target_sha, remote_sha = remote_heads(repo, target, remote)
    if remote_sha or target_sha != row["target_sha"] or default in (row["branch"], remote):
        raise ValueError("远端分支状态变化")
    if local_check(repo, path, row, include_caches, doki=doki):
        raise ValueError("本地工作树状态变化")
    if row["generated"]:
        # Keep Git's normal worktree removal protections for every other path.
        git(path, "restore", "--worktree", "--", *row["generated"])
        row["completed"].append("generated")
    git(repo, "worktree", "remove", "--", str(path))
    row["completed"].append("worktree")
    if row["local_sha"]:
        ref = "refs/heads/" + row["branch"]
        if any(e.get("branch") == ref for e in registered(repo).values()):
            raise ValueError("分支已在其他工作树检出")
        git(repo, "update-ref", "--no-deref", "-d", ref, row["local_sha"])
        row["completed"].append("local")
    if local_tip(repo, row["branch"]) or path.exists():
        raise ValueError("本地清理结果不符")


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
    if meta.get("mtw_native_handoff") or meta.get("mtw_ticket") != meta.get("mtw_consumed"):
        return "仍有交接或未消费的票据"
    return None


def cleanup(home, *, issues=(), apply=False, include_caches=False):
    home = Path(home).absolute()
    if home.resolve() != home or any(home.glob("local-node-*.json.new")):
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
    dev_ids = {n["runtime_id"] for n in nodes if n["role"] == "Devbot"
               and n.get("issue_workspace_policy") == policy and n.get("runtime_id")}
    if not dev_ids:
        dev_ids = {n["runtime_id"] for n in nodes if n["role"] in ("Devbot", "Reviewbot", "Verifybot")
                   and n.get("issue_workspace_policy") == policy and n.get("runtime_id")}
    if not dev_ids:
        raise ValueError("未找到本套登记的 Dev 工单工作树策略")
    output = dict(mode="apply" if apply else "preview", root=str(root), target=config["branch"],
                  eligible=[], removed=[], kept=[], failed=[])
    paths = sorted(root.iterdir()) if root.exists() else []
    if not paths:
        return output
    workspace = api.check_scope(config)
    if api.cli("user", "profile", "get")["id"] != config["owner"]:
        raise ValueError("当前账号与本机安装账号不符")
    daemons = {r["id"]: r["daemon_id"] for r in api.cli("runtime", "list")
               if r["id"] in dev_ids and r["owner_id"] == config["owner"] and r["workspace_id"] == workspace}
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

    selected = {key.casefold() for key in issues}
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
    cached_refs = batch_remote_heads(repo, config["branch"], candidate_remotes) if candidate_remotes else None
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
            reason = plan_branches(repo, config, item, record, path, row, include_caches, cached_refs=cached_refs)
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
                remove_group(repo, config, path, row, include_caches)
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                output["failed"].append(dict(row, reason="清理中断，请核实已完成步骤及远端状态后重新预览"))
                break
            output["removed"].append(row)
        else:
            output["eligible"].append(row)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--state-dir", required=True, help="本机管理员或成员套件缓存目录")
    parser.add_argument("--issue", action="append", default=[], help="只处理指定工单号或 UUID，可重复")
    parser.add_argument("--include-caches", action="store_true", help="额外允许移除被 Git 忽略的 node_modules 和 .venv 目录")
    parser.add_argument("--apply", action="store_true", help="删除工作树及对应本地和远端分支，默认只预览")
    args = parser.parse_args(argv)
    try:
        with installation_lock(args.state_dir) if args.apply else nullcontext():
            result = cleanup(args.state_dir, issues=args.issue, apply=args.apply, include_caches=args.include_caches)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result["failed"]:
            parser.exit(1)
    except (ValueError, RuntimeError, OSError, KeyError, subprocess.SubprocessError) as error:
        parser.exit(1, f"清理中止，请重新预览。{error}\n")


if __name__ == "__main__":
    main()
