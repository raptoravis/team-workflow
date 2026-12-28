"""Shared names and identity checks for per-Issue worktrees."""

import argparse
import json
import re
import sys
import uuid
from pathlib import Path, PureWindowsPath

from multica_api import ISSUE_PREFIX
from native_contract import CATALOG_LABEL, issue_labels, scope_digest, valid_sha

MARKER = "MTW_NATIVE_ISSUE_WORKTREE 1"
MAX_BRANCH = 80
PREDECESSOR = "mtw_delivery_predecessor"
PREFIX_LEN = 4  # len("mtw/") == len("fix/") == 4
MAX_NAME = MAX_BRANCH - PREFIX_LEN
LEGACY_MAX_NAME = 44


def _is_link(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def resolve_worktree_root(repo, worktree_root=None):
    repo = Path(repo).resolve()
    if not worktree_root:
        return repo.parent
    raw = Path(worktree_root)
    if not raw.is_absolute():
        raise ValueError("worktree_root must be an absolute path")
    root = raw.resolve()
    if root != raw or (root.exists() and _is_link(root)):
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


def _clean_title(title):
    text = re.sub(r"^mtw[:-]\s*", "", (title or "").strip(), flags=re.I)
    return ISSUE_PREFIX.sub("", text)


def needs_english_slug(title):
    return any(ch.isalnum() and not ch.isascii() for ch in _clean_title(title))


def _slugify_ascii(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _build_name(key, raw_slug, *, max_len=MAX_NAME, strict_ascii=False):
    if strict_ascii:
        if not isinstance(raw_slug, str) or any(ch.isalnum() and not ch.isascii() for ch in raw_slug):
            raise ValueError("English ASCII slug required")
    slug = _slugify_ascii(_clean_title(raw_slug))
    if slug == key:
        slug = ""
    elif slug.startswith(key + "-"):
        slug = slug[len(key) + 1:].lstrip("-")
    if strict_ascii and not slug:
        raise ValueError("English slug cannot be empty")
    if not slug:
        name = key
    else:
        candidate = key + "-" + slug
        if len(candidate) <= max_len:
            name = candidate
        else:
            cut = candidate[:max_len + 1]
            prefix_end = len(key) + 1
            if "-" in cut[prefix_end:]:
                name = cut.rsplit("-", 1)[0]
            else:
                name = candidate[:max_len].rstrip("-")
    # Reserve the exact -after-N suffix for post-merge regression branches.
    return re.sub(r"-after-([0-9]+)$", r"-after\1", name)


def _valid_name(item, name, *, allow_legacy_cjk=False):
    if name == item["id"]:
        return True  # Existing UUID directory.
    key = _key(item)
    if re.search(r"-after-[0-9]+$", name):
        return False
    if len(name) <= MAX_NAME and re.fullmatch(re.escape(key) + r"(?:-[a-z0-9]+)*", name) is not None:
        return True
    if allow_legacy_cjk and len(name) <= LEGACY_MAX_NAME:
        return re.fullmatch(re.escape(key) + r"(?:-[a-z0-9\u3400-\u9fff]+)*", name) is not None
    return False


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


def workspace_names(item, record=None, *, after_pr=None, slug=None):
    """Freeze the first title in the registered path, even if the Issue is retitled."""
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", item["id"]):
        raise ValueError("Invalid Issue ID")
    if after_pr is not None and not re.fullmatch(r"[1-9][0-9]*", str(after_pr)):
        raise ValueError("Invalid regression PR")
    if record is None:
        key = _key(item)
        suffix_len = len(f"-after-{after_pr}") if after_pr is not None else 0
        limit = max(len(key), MAX_NAME - suffix_len)
        if slug is not None:
            name = _build_name(key, slug, max_len=limit, strict_ascii=True)
        else:
            name = _build_name(key, item.get("title") or "", max_len=limit, strict_ascii=False)
    else:
        if slug is not None:
            raise ValueError("Cannot override slug for an existing Issue workspace")
        # Dispatch may run on a different OS from the registered Dev.
        if (not isinstance(record, dict) or record.get("issue") != item["id"]
                or not isinstance(record.get("path"), str)):
            raise ValueError("Invalid Issue workspace record")
        name = PureWindowsPath(record["path"]).name
    if not _valid_name(item, name, allow_legacy_cjk=record is not None):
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
        stem += f"-after-{after_pr}"
    remote = "fix/" + stem
    meta = item.get("metadata") or {}
    if record and PREDECESSOR in meta and after_pr is None and not re.search(r"-after-[1-9][0-9]*$", stem):
        old = meta[PREDECESSOR]
        if (not valid_sha(old) or old != meta.get("mtw_delivery_resumed")
                or not record.get("scope") or record["scope"] != meta.get("mtw_native_scope")
                or CATALOG_LABEL not in issue_labels(item)):
            raise ValueError("Invalid replacement delivery proof")
        # Never accept a branch name from metadata. Keep the registered local branch.
        remote = replacement_remote(item["id"], old)
    return dict(directory=name, branch="mtw/" + stem, remote=remote)


def replacement_remote(iid, sha):
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", iid) or not valid_sha(sha):
        raise ValueError("Invalid replacement branch identity")
    name = f"fix/issue-{iid}-retry-{sha[:12]}"
    if len(name) > MAX_BRANCH:
        raise ValueError("Replacement branch too long")
    return name


def issue_path(policy, issue_id, *, name=None, identifier=None, allow_legacy_cjk=False):
    if not isinstance(issue_id, str) or str(uuid.UUID(issue_id)) != issue_id:
        raise ValueError("Use the canonical full Issue UUID")
    root = Path(policy["root"])
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("Redirected or relative Issue worktree root")
    if name is None:
        name = issue_id
    if not _valid_name(dict(id=issue_id, identifier=identifier), name, allow_legacy_cjk=allow_legacy_cjk):
        raise ValueError("Invalid Issue worktree name")
    path = root / name
    if path.resolve() != path or _is_link(path):
        raise ValueError("Redirected Issue worktree")
    return path


def same_workspace_path(left, right):
    """Compare registered paths across hosts, tolerating only Windows separator changes."""
    if not isinstance(left, str) or not isinstance(right, str) or not left or not right:
        return False
    if left == right:
        return True
    # Dispatch may run on POSIX. Do not resolve paths on its host or fold case,
    # dot segments, or backslashes in POSIX filenames.
    return (PureWindowsPath(left).is_absolute() and PureWindowsPath(right).is_absolute()
            and left.replace("/", "\\") == right.replace("/", "\\"))


def validate_record(record, policy, issue_id, daemon_id, *, identifier=None):
    if not isinstance(record, dict):
        raise ValueError("Missing Issue workspace record")
    names = workspace_names(dict(id=issue_id, identifier=identifier), record)
    path = issue_path(policy, issue_id, name=names["directory"], identifier=identifier, allow_legacy_cjk=True)
    if (record.get("version") != 1
            or record.get("scope") != policy["scope"] or record.get("issue") != issue_id
            or not same_workspace_path(record.get("path"), str(path))
            or not same_workspace_path(record.get("common_dir"), policy["common_dir"])
            or not daemon_id or record.get("daemon_id") != daemon_id
            or not isinstance(record.get("dev_runtime_id"), str) or not record["dev_runtime_id"]
            or record.get("state") not in ("prepared", "ready")
            or not isinstance(record.get("base_sha"), str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", record["base_sha"])
            or set(record["base_sha"]) == {"0"}):
        raise ValueError("Issue worktree identity does not match this Issue, repository and machine")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compute canonical English per-Issue worktree and branch names.")
    parser.add_argument("--issue", required=True, help="Canonical Issue UUID")
    parser.add_argument("--identifier", default="", help="Issue identifier, e.g. BMTX-109")
    parser.add_argument("--slug", required=True, help="Concise English kebab-case slug translated from the issue title")
    parser.add_argument("--after-pr", default=None, help="Merged PR number for post-merge regression")
    args = parser.parse_args(argv)
    try:
        names = workspace_names(
            dict(id=args.issue, identifier=args.identifier or None),
            after_pr=args.after_pr,
            slug=args.slug,
        )
    except ValueError as error:
        print(f"Invalid workspace name: {error}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(names, ensure_ascii=True, separators=(",", ":")))


if __name__ == "__main__":
    main()
