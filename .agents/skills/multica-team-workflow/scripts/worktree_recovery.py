"""Retry local post-merge cleanup on the host that published the candidate."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid

import cleanup_worktrees as cleanup
from installation_lock import installation_lock
from multica_api import uncached_reads
from native_contract import issue_meta, parse_json_str, parse_published, valid_sha


PREFIX = "dispatch-worktree-"
BATCH = 3


def _receipt(item):
    """Never trust a saved path. Use the current authenticated Issue for every Git operation."""
    iid = item["id"]
    if str(uuid.UUID(iid)) != iid:
        raise ValueError("Invalid issue identity")
    meta = issue_meta(item)
    record = parse_json_str(meta.get("mtw_issue_workspace"))
    published = parse_published(meta.get("mtw_published"), allow_skip_review=True)
    if (not published or not isinstance(record, dict) or record.get("issue") != iid
            or record.get("state") != "ready" or record.get("scope") != meta.get("mtw_native_scope")
            or meta.get("mtw_pr") != str(published["pr"])
            or meta.get("mtw_remote") != cleanup.workspace_names(item, record)["remote"]):
        raise ValueError("Missing publication evidence")
    data = [item["project_id"], meta["mtw_native_scope"], record, published["raw"], meta["mtw_remote"]]
    return dict(issue=iid, publication=hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest())


def _file(home, receipt):
    # One file per publication, so replacement tickets cannot race an older cleanup.
    return home / (PREFIX + receipt["publication"] + ".json")


def register(home, item):
    """Called only after publication read-back, never by historical inventory or preview."""
    if not home:
        return None
    try:
        home = Path(home).absolute()
        receipt = _receipt(item)
        if home.resolve() != home or not home.is_dir():
            return "invalid_installation"
        target = _file(home, receipt)
        if target.is_symlink() or target.resolve() != target:
            return "redirected"
        if target.exists():
            return "pending" if json.loads(target.read_bytes()) == receipt else "invalid_receipt"
        with tempfile.NamedTemporaryFile(dir=home, suffix=".tmp", delete=False) as stream:
            stream.write(json.dumps(receipt).encode())
        try:
            os.replace(stream.name, target)
        finally:
            Path(stream.name).unlink(missing_ok=True)
        return "pending"
    except Exception as exc:
        # A published PR must not be resubmitted just because the disk is full.
        return type(exc).__name__


def _try_one(file, install, cli, daemons, exclude):
    config, repo, policy, _ = install
    if file.is_symlink() or file.resolve() != file or not file.is_file() or file.stat().st_size > 512:
        return "invalid_receipt"
    receipt = json.loads(file.read_bytes())
    iid = receipt["issue"]
    if str(uuid.UUID(iid)) != iid or _file(file.parent, receipt) != file:
        return "invalid_receipt"
    if iid == exclude:
        return "current"

    def read():
        item = cli("issue", "get", iid)
        if (item.get("id") != iid or item.get("workspace_id") != config["workspace"]
                or item.get("project_id") != config["project"]):
            raise ValueError("Issue identity changed")
        return item

    item = read()
    if _receipt(item) != receipt:
        return "superseded"
    meta = issue_meta(item)
    record = parse_json_str(meta["mtw_issue_workspace"])
    path = Path(record["path"])
    ticket = meta.get("mtw_ticket")
    pr, _, merged = str(meta.get("mtw_merged", "")).partition(":")

    def ready(current):
        cm = issue_meta(current)
        return (current["status"] == "done" and not current.get("assignee_id")
                and not current.get("blocked_count") and not current.get("duplicate_of")
                and ticket and cm.get("mtw_ticket") == ticket and cm.get("mtw_merged") == meta.get("mtw_merged")
                and pr == cm["mtw_pr"] and valid_sha(merged) and _receipt(current) == receipt
                and not cleanup.check_issue(current, record, path, config, policy, daemons))

    if not ready(item):
        return "pending"
    if not path.exists() and not cleanup.local_tip(repo, record["branch"]):
        return "already_clean"
    row = dict(issue=item.get("identifier") or iid, branch=record["branch"], completed=[])
    if cleanup.plan_branches(repo, config, item, record, path, row, True):
        return "protected"
    # The merge itself must be on the target, including when a squash replaced the PR head.
    cleanup.git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merged, row["target_sha"])

    def confirm():
        if not ready(read()) or cli("issue", "runs", iid, "--active") != []:
            raise ValueError("Issue changed or still running")

    cleanup.remove_group(repo, config, path, row, True, local_only=True, before_remove=confirm)
    return "removed"


def sweep(home, cli, scope, *, exclude=None):
    """Bound the work per invocation. No directory-wide adoption of historical checkouts."""
    if not home:
        return {}
    result = {}
    try:
        home = Path(home).absolute()
        files = [p for p in home.glob(PREFIX + "*.json")
                 if re.fullmatch(PREFIX + r"[0-9a-f]{64}\.json", p.name) and not p.is_symlink()]
        if not files:
            return {}
        with installation_lock(home, "local post-merge cleanup"), uncached_reads():
            install = cleanup.local_installation(home)
            config, _, policy, ids = install
            if scope != policy["scope"]:
                return {"scope_mismatch": 1}
            daemons = cleanup.workspace_daemons(config, cli("runtime", "list"), ids)
            if not daemons:
                return {"runtime_unavailable": 1}
            for file in sorted(files, key=lambda p: p.stat().st_mtime_ns)[:BATCH]:
                try:
                    outcome = _try_one(file, install, cli, daemons, exclude)
                    if outcome in ("removed", "already_clean", "superseded"):
                        file.unlink()
                except Exception as exc:
                    outcome = type(exc).__name__
                result[outcome] = result.get(outcome, 0) + 1
                # Move temporarily blocked entries to the back without following links.
                if file.is_file() and not file.is_symlink() and file.resolve() == file:
                    if os.utime in os.supports_follow_symlinks:
                        os.utime(file, follow_symlinks=False)
                    else:  # Windows has no AT_SYMLINK_NOFOLLOW for utime.
                        os.utime(file)
    except Exception as exc:
        result[type(exc).__name__] = result.get(type(exc).__name__, 0) + 1
    return result
