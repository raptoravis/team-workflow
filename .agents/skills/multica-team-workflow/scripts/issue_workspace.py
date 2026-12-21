"""Shared names and identity checks for per-Issue worktrees."""

import re
import uuid
from pathlib import Path, PureWindowsPath

from multica_api import ISSUE_PREFIX
from native_contract import scope_digest

MARKER = "MTW_NATIVE_ISSUE_WORKTREE 1"
MAX_NAME = 44


def resolve_worktree_root(repo, worktree_root=None):
    repo = Path(repo).resolve()
    if not worktree_root:
        return repo.parent
    raw = Path(worktree_root)
    if not raw.is_absolute():
        raise ValueError("worktree_root must be an absolute path")
    root = raw.resolve()
    if root != raw or (root.exists() and root.is_symlink()):
        raise ValueError("Redirected worktree_root")
    if root == repo or repo in root.parents:
        raise ValueError("worktree_root cannot be inside the target repository")
    return root


def installation_root(repo, previous, requested):
    """Keep existing bootstrap paths and Issue workspace records usable across updates."""
    saved = previous.get("worktree_root")
    root = resolve_worktree_root(repo, requested or saved)
    nodes = previous.get("agents", []) + previous.get("retired_agents", [])
    if requested and (saved or any(n.get("working_directory") or n.get("issue_workspace_policy") for n in nodes)):
        if root != resolve_worktree_root(repo, saved):
            raise ValueError("Cannot change worktree_root on an existing installation. Keep the original root or migrate the worktrees first.")
    return root


def workspace_policy(repo, config, common_dir, worktree_root=None):
    repo = Path(repo).resolve()
    configured = worktree_root or (config.get("worktree_root") if isinstance(config, dict) else None)
    base = resolve_worktree_root(repo, configured)
    return dict(version=1, scope=scope_digest(config),
                root=str(base / ("mtw-issues-" + scope_digest(config))),
                common_dir=str(Path(common_dir).resolve()))


def _key(item):
    identifier = (item.get("identifier") or "").lower()
    if re.fullmatch(r"[a-z][a-z0-9]{0,15}-[1-9][0-9]{0,11}", identifier):
        return identifier
    # UUIDv7 starts with a timestamp. Keep the random end for missing identifiers.
    return "task-" + item["id"].replace("-", "")[-12:]


def _valid_name(item, name):
    if name == item["id"]:
        return True  # Existing UUID directory.
    key = _key(item)
    return (len(name) <= MAX_NAME and not re.search(r"-after-[0-9]+$", name)
            and re.fullmatch(re.escape(key) + r"(?:-[a-z0-9\u3400-\u9fff]+)*", name) is not None)


def regression_pr(labels, meta, record=None):
    """Use the merged PR that triggered post-merge regression, never an open rework PR."""
    if "mtw:regression" not in labels:
        return None
    merged = str((meta or {}).get("mtw_merged") or "")
    pr, sep, sha = merged.partition(":")
    if sep and re.fullmatch(r"[1-9][0-9]*", pr) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return pr
    branch = record.get("branch") if isinstance(record, dict) else ""
    match = re.search(r"-after-([1-9][0-9]*)$", branch if isinstance(branch, str) else "")
    if match and (meta or {}).get("mtw_remote") == "fix/" + branch.removeprefix("mtw/"):
        return match[1]
    return str((meta or {}).get("mtw_pr") or "")


def workspace_names(item, record=None, *, after_pr=None):
    """Freeze the first title in the registered path, even if the Issue is retitled."""
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", item["id"]):
        raise ValueError("Invalid Issue ID")
    if record is None:
        title = re.sub(r"^mtw[:-]\s*", "", (item.get("title") or "").strip())
        title = ISSUE_PREFIX.sub("", title).lower()
        slug = re.sub(r"[^a-z0-9\u3400-\u9fff]+", "-", title).strip("-")
        name = (_key(item) + "-" + slug)[:MAX_NAME].rstrip("-")
        # Reserve the exact -after-N suffix for post-merge regression branches.
        name = re.sub(r"-after-([0-9]+)$", r"-after\1", name)
    else:
        # Dispatch may run on a different OS from the registered Dev.
        if (not isinstance(record, dict) or record.get("issue") != item["id"]
                or not isinstance(record.get("path"), str)):
            raise ValueError("Invalid Issue workspace record")
        name = PureWindowsPath(record["path"]).name
    if not _valid_name(item, name):
        raise ValueError("Invalid Issue workspace name")
    stem = "issue-" + name if name == item["id"] else name
    if record is not None:
        branch = record.get("branch")
        if not isinstance(branch, str) or not re.fullmatch(
                "mtw/" + re.escape(stem) + r"(?:-after-[1-9][0-9]*)?", branch):
            raise ValueError("Issue branch does not match its workspace")
        if after_pr is None:
            stem = branch.removeprefix("mtw/")
    if after_pr is not None:
        if not re.fullmatch(r"[1-9][0-9]*", str(after_pr)):
            raise ValueError("Invalid regression PR")
        stem += f"-after-{after_pr}"
    return dict(directory=name, branch="mtw/" + stem, remote="fix/" + stem)


def issue_path(policy, issue_id, *, name=None, identifier=None):
    if not isinstance(issue_id, str) or str(uuid.UUID(issue_id)) != issue_id:
        raise ValueError("Use the canonical full Issue UUID")
    root = Path(policy["root"])
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Redirected or relative Issue worktree root")
    if name is None:
        name = issue_id
    if not _valid_name(dict(id=issue_id, identifier=identifier), name):
        raise ValueError("Invalid Issue worktree name")
    path = root / name
    if path.resolve() != path or path.is_symlink():
        raise ValueError("Redirected Issue worktree")
    return path


def validate_record(record, policy, issue_id, daemon_id, *, identifier=None):
    if not isinstance(record, dict):
        raise ValueError("Missing Issue workspace record")
    names = workspace_names(dict(id=issue_id, identifier=identifier), record)
    path = issue_path(policy, issue_id, name=names["directory"], identifier=identifier)
    if (record.get("version") != 1
            or record.get("scope") != policy["scope"] or record.get("issue") != issue_id
            or record.get("path") != str(path) or record.get("common_dir") != policy["common_dir"]
            or not daemon_id or record.get("daemon_id") != daemon_id
            or not isinstance(record.get("dev_runtime_id"), str) or not record["dev_runtime_id"]
            or record.get("state") not in ("prepared", "ready")
            or not isinstance(record.get("base_sha"), str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", record["base_sha"])
            or set(record["base_sha"]) == {"0"}):
        raise ValueError("Issue worktree identity does not match this Issue, repository and machine")
    return path
