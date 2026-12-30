"""Retry local post-merge cleanup on the host that published the candidate."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import cleanup_worktrees as cleanup
from installation_lock import installation_lock
from multica_api import uncached_reads
from native_contract import issue_meta, parse_json_str, parse_published, parse_ticket, valid_sha
from resources import save


PREFIX = "dispatch-worktree-"
BATCH = 3
SCAN_INTERVAL = 600
STATE = "dispatch-recovery.json"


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
    """Persist a publication identity, never an instruction to delete a local path."""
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


def _bound(home, config):
    path = home / "set.json"
    if not path.is_file() or path.is_symlink() or path.resolve() != path:
        return False
    installed = json.loads(path.read_bytes())
    return (not installed.get("provisioning") and config.get("installation_mode") in ("member", "admin")
            and all(config.get(k) and installed.get(k) == config[k] for k in
                    ("installation_mode", "workspace", "project", "owner", "repo_dir", "set_id")))


def _discover(home, install, cli, daemons, exclude):
    """Recover missing receipts only for unique live records and registered local checkouts."""
    config, repo, policy, _ = install
    root = Path(policy["root"])
    paths = {p for p in cleanup.registered(repo) if p.parent == root and p.is_dir()}
    if not paths:
        return 0
    by_path = {}
    for item in cleanup.project_issues(config, cli, fields="id,identifier,project_id,status,metadata,labels"):
        record = parse_json_str((item.get("metadata") or {}).get("mtw_issue_workspace"))
        if isinstance(record, dict) and isinstance(record.get("path"), str):
            path = Path(record["path"])
            if path in paths:
                by_path.setdefault(path, []).append((item, record))
    added = 0
    for path, matches in by_path.items():
        if len(matches) != 1:
            continue
        item, record = matches[0]
        if (item["id"] == exclude or item.get("status") != "done"
                or not item["metadata"].get("mtw_merged")
                or cleanup.check_issue(item, record, path, config, policy, daemons)):
            continue
        try:
            target = _file(home, _receipt(item))
        except (ValueError, KeyError, TypeError):
            continue
        if not target.exists() and register(home, item) == "pending":
            added += 1
    return added


def _closed_owner(item):
    # A completed stage-2 handoff can retain its final Verify assignee.
    owner = item.get("assignee_id")
    if not owner:
        return True
    meta = issue_meta(item)
    ticket = parse_ticket(meta.get("mtw_ticket"))
    claim = parse_json_str(meta.get("mtw_native_claim"))
    return (item.get("assignee_type") == "agent" and bool(ticket) and isinstance(claim, dict)
            and ticket["agent"] == owner == claim.get("agent") and ticket["role"] == claim.get("role") == "verify"
            and claim.get("stage") == "mtw:verify:stage-2" and claim.get("ticket") == ticket["raw"]
            and str(meta.get("mtw_verified")).startswith(f"{ticket['raw']}:{meta.get('mtw_merged')}:")
            and meta.get("mtw_result") == ticket["raw"] + ":passed")


def _try_one(file, install, cli, daemons, exclude, details):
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
        return (current["status"] == "done" and _closed_owner(current)
                and current.get("assignee_id") == item.get("assignee_id")
                and not current.get("blocked_count") and not current.get("duplicate_of")
                and ticket and cm.get("mtw_ticket") == ticket and cm.get("mtw_merged") == meta.get("mtw_merged")
                and pr == cm["mtw_pr"] and valid_sha(merged) and _receipt(current) == receipt
                and not cleanup.check_issue(current, record, path, config, policy, daemons))

    if not ready(item):
        return "pending"
    if not path.exists() and not cleanup.local_tip(repo, record["branch"]):
        return "already_clean"
    row = dict(issue=item.get("identifier") or iid, branch=record["branch"], completed=[], recover_caches=True)
    reason = cleanup.plan_branches(repo, config, item, record, path, row, True)
    if reason:
        # Do not put paths, filenames, Git messages or issue contents in run output.
        category = ("ignored" if "忽略" in reason else "dirty" if "改动" in reason else
                    "history" if "合入" in reason else "ref" if "远端" in reason else "checkout")
        details[category] = details.get(category, 0) + 1
        return "protected"
    # The merge itself must be on the target, including when a squash replaced the PR head.
    cleanup.git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", merged, row["target_sha"])

    def confirm():
        if not ready(read()) or cli("issue", "runs", iid, "--active") != []:
            raise ValueError("Issue changed or still running")

    cleanup.remove_group(repo, config, path, row, True, local_only=True, before_remove=confirm)
    if "caches" in row["completed"]:
        return "cache_only"
    if "database_preserved" in row["completed"]:
        details["database_preserved"] = details.get("database_preserved", 0) + 1
    return "removed"


def _files(home):
    return [p for p in home.glob(PREFIX + "*.json")
            if re.fullmatch(PREFIX + r"[0-9a-f]{64}\.json", p.name) and not p.is_symlink()]


def sweep(home, cli, scope, *, exclude=None, background=False):
    """Bound each pass, including after discovery. A failed scan cannot block existing receipts."""
    if not home:
        return {}
    result, details = {}, {}
    try:
        home = Path(home).absolute()
        if not (home / "set.json").is_file() and not _files(home):
            return {}
        with installation_lock(home, "local post-merge cleanup"), uncached_reads():
            install = cleanup.local_installation(home)
            config, _, policy, ids = install
            if scope != policy["scope"]:
                return {"scope_mismatch": 1}
            bound = _bound(home, config)
            if (home / "set.json").exists() and not bound:
                return {"installation_mismatch": 1}
            state = home / STATE
            stats = {}
            if bound and state.is_file():
                try:
                    saved = json.loads(state.read_bytes())
                    if isinstance(saved, dict):
                        stats = {k: v for k, v in saved.items() if type(v) in (int, float)}
                except ValueError:
                    pass  # Statistics never authorize removal or invalidate a receipt.
            due = bound and not 0 <= time.time() - stats.get("scanned", 0) < SCAN_INTERVAL
            if not due and not _files(home):
                return _summary(stats) if stats.get("removed") or stats.get("cache_only") else {}
            daemons = cleanup.workspace_daemons(config, cli("runtime", "list"), ids)
            if not daemons:
                return {"runtime_unavailable": 1}
            if due:
                try:
                    result["discovered"] = _discover(home, install, cli, daemons, exclude)
                    stats["scanned"] = time.time()
                except Exception as exc:
                    result["scan_" + type(exc).__name__] = 1
            files = _files(home)
            root = Path(policy["root"])
            volume = root if root.is_dir() else root.parent
            free = shutil.disk_usage(volume).free if bound else 0
            for file in sorted(files, key=lambda p: p.stat().st_mtime_ns)[:BATCH]:
                try:
                    outcome = _try_one(file, install, cli, daemons, exclude, details)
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
            if bound:
                result.update(details)
                after = shutil.disk_usage(volume).free
                for key in ("removed", "cache_only", "database_preserved"):
                    stats[key] = stats.get(key, 0) + result.get(key, 0)
                stats["queue"] = len(_files(home))
                stats["free_bytes"] = after
                if result.get("removed") or result.get("cache_only"):
                    stats["delta_bytes"] = stats.get("delta_bytes", 0) + after - free
                stats["worktrees"] = sum(p.parent == root for p in cleanup.registered(install[1]))
                stats["last"] = result.copy()
                save(state, stats)
                result.update(_summary(stats))
        if not background and result.get("discovered") and result.get("queue"):
            schedule(home, scope)
    except Exception as exc:
        result[type(exc).__name__] = result.get(type(exc).__name__, 0) + 1
    return result


def _summary(stats):
    return dict(queue=stats["queue"], worktrees=stats["worktrees"], free_mib=stats["free_bytes"] // 2**20,
                removed_total=stats["removed"], cache_only_total=stats["cache_only"],
                preserved_total=stats["database_preserved"], delta_mib=stats.get("delta_bytes", 0) // 2**20)


def schedule(home, scope):
    """A member has no Dispatch timer. Retry after the publishing run ends, even on an idle host."""
    try:
        from runtime_bundle import installed_home
        if not home or installed_home(__file__) != Path(home).absolute():
            return
        installed = json.loads((Path(home) / "set.json").read_bytes())
        if installed.get("installation_mode") != "member" or installed.get("provisioning"):
            return
        command = ("import sys;sys.path.insert(0,sys.argv[1]);"
                   "import worktree_recovery as recovery;recovery.follow(sys.argv[2])")
        subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", command, str(Path(__file__).resolve().parent), scope],
            cwd=home, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never"),
            start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        # Best effort. The durable queue is also serviced at the next worker entry.
        return


def follow(scope):
    import multica_api as api
    from runtime_bundle import installed_home

    home = installed_home(__file__)
    if not home:
        return
    # Only one short-lived poller per installation. Never hold the management
    # lock while waiting for a merge or for an active run to finish.
    with installation_lock(home / "worktree-retry", "member post-merge retry"):
        config, _, policy, _ = cleanup.local_installation(home)
        if not (_bound(home, config) and config["installation_mode"] == "member" and scope == policy["scope"]):
            return
        api.workspace_id.set(config["workspace"])
        api.profile.set(config.get("profile") or None)
        deadline = time.monotonic() + 3600
        for _ in range(60):
            if time.monotonic() >= deadline or not _files(home):
                break
            result = sweep(home, api.cli, scope, background=True)
            if not _files(home):
                break
            time.sleep(5 if result.get("removed") or result.get("cache_only") else 90)
