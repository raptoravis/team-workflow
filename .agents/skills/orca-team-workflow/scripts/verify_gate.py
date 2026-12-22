"""Verify four-stage gatekeeper: stage-1 local verify, deliver (commit/push/PR), CI & merge, and stage-2 post-merge verify."""

from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import (
    STAGE_CI,
    STAGE_DELIVER,
    STAGE_VERIFY_1,
    STAGE_VERIFY_2,
    TYPE_CI_REPAIR,
    TYPE_OPTIMIZATION,
    format_utc,
    valid_sha,
)
from github_api import GitHubClient
from orca_cli import OrcaClient
from publisher_check import check_git_identity, check_origin, git
from state_store import load_config, load_runtime_state, save_runtime_state, state_lock


def _issue_git_auth(config: dict[str, Any], issue_labels: list[str]) -> dict[str, str]:
    auth = config.get("verify_git_authorization") or {}
    if TYPE_CI_REPAIR in issue_labels:
        ci_grant = auth.get("ci_branch", "deny")
        if ci_grant == "auto":
            return {"commit": "allow", "push": "allow", "merge": "allow"}
        if ci_grant == "manual":
            return {"commit": "allow", "push": "allow", "merge": "deny"}
        return {"commit": "deny", "push": "deny", "merge": "deny"}
    if TYPE_OPTIMIZATION in issue_labels:
        opt = auth.get("optimization") or {}
        return {
            "commit": opt.get("commit", "deny"),
            "push": opt.get("push", "deny"),
            "merge": opt.get("merge", "deny"),
        }
    return {
        "commit": auth.get("commit", "deny"),
        "push": auth.get("push", "deny"),
        "merge": auth.get("merge", "deny"),
    }


def _classify_rollup_item(item: dict[str, Any]) -> dict[str, Any]:
    raw_name = str(item.get("name") or item.get("context") or "").strip()
    workflow = str(item.get("workflowName") or "").strip()
    full_name = f"{workflow} / {raw_name}" if (workflow and raw_name and not raw_name.startswith(f"{workflow} / ")) else raw_name
    aliases = [n for n in dict.fromkeys((raw_name, full_name)) if n]

    typename = str(item.get("__typename") or "").strip()
    is_status_ctx = typename == "StatusContext" or ("state" in item and "status" not in item and "conclusion" not in item)

    if is_status_ctx:
        state = str(item.get("state") or "").upper()
        if state in ("PENDING", "EXPECTED"):
            bucket = "pending"
        elif state in ("FAILURE", "ERROR"):
            bucket = "failed"
        elif state == "SUCCESS":
            bucket = "passed"
        else:
            bucket = "other"
        return {
            "name": full_name or raw_name,
            "aliases": aliases,
            "status": state,
            "conclusion": "",
            "bucket": bucket,
        }

    status = str(item.get("status") or "").upper()
    conclusion = str(item.get("conclusion") or "").upper()
    if status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED") or (status and status != "COMPLETED" and not conclusion):
        bucket = "pending"
    elif conclusion in ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE") or status in ("FAILURE", "ERROR"):
        bucket = "failed"
    elif conclusion in ("SUCCESS", "NEUTRAL") or (not conclusion and status == "SUCCESS"):
        bucket = "passed"
    elif conclusion == "SKIPPED":
        bucket = "skipped"
    else:
        bucket = "other"
    return {
        "name": full_name or raw_name,
        "aliases": aliases,
        "status": status,
        "conclusion": conclusion,
        "bucket": bucket,
    }


def evaluate_ci_checks(pr: dict[str, Any], ci_policy: dict[str, Any]) -> dict[str, Any]:
    """Evaluate GitHub PR checks strictly according to project ci_mode (strict / configured / verify-only)."""
    mode = ci_policy.get("ci_mode", "configured")
    expected_checks = list(ci_policy.get("ci_checks") or [])
    rollup = pr.get("statusCheckRollup") or []

    parsed: list[dict[str, Any]] = []
    for item in rollup:
        if isinstance(item, dict):
            parsed.append(_classify_rollup_item(item))

    if mode == "verify-only":
        return {"decision": "pass", "mode": mode, "checks": parsed, "reason": "verify_only_mode"}

    pending = [c for c in parsed if c["bucket"] == "pending"]
    failed = [c for c in parsed if c["bucket"] == "failed"]
    if failed:
        return {"decision": "fail", "mode": mode, "checks": parsed, "failed": failed, "reason": "ci_failed"}
    if pending:
        return {"decision": "pending", "mode": mode, "checks": parsed, "pending": pending, "reason": "ci_pending"}

    if mode == "configured":
        # Index under both job name ("test") and "Workflow / job" ("CI / test"); worst bucket wins on duplicates.
        severity = {"failed": 4, "pending": 3, "other": 2, "skipped": 1, "passed": 0}
        by_name: dict[str, dict[str, Any]] = {}
        for c in parsed:
            for alias in c["aliases"]:
                prev = by_name.get(alias)
                if prev is None or severity.get(c["bucket"], 2) > severity.get(prev["bucket"], 2):
                    by_name[alias] = c
        missing = [name for name in expected_checks if name not in by_name]
        if missing:
            return {"decision": "human", "mode": mode, "missing": missing, "reason": "ci_missing_expected_checks"}
        bad = [name for name in expected_checks if by_name[name]["bucket"] != "passed"]
        if bad:
            return {"decision": "human", "mode": mode, "bad": bad, "reason": "ci_check_policy_human"}
        return {"decision": "pass", "mode": mode, "checks": parsed, "reason": "configured_checks_passed"}

    # strict mode
    if not parsed or not any(c["bucket"] == "passed" for c in parsed):
        return {"decision": "human", "mode": mode, "reason": "strict_requires_checks"}
    if any(c["bucket"] == "other" for c in parsed):
        return {"decision": "human", "mode": mode, "reason": "strict_unrecognized_check_state"}
    merge_state = (pr.get("mergeStateStatus") or "").upper()
    if merge_state in ("BLOCKED", "BEHIND", "DIRTY"):
        return {"decision": "human", "mode": mode, "merge_state": merge_state, "reason": "strict_merge_state_blocked"}
    return {"decision": "pass", "mode": mode, "checks": parsed, "reason": "strict_checks_passed"}


def verify_stage1(
    home: Path,
    issue_number: int,
    *,
    commands: list[str] | None = None,
    gh: GitHubClient | None = None,
    require_checks: bool = False,
) -> dict[str, Any]:
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    entry = state["issues"].get(str(issue_number))
    if not entry or entry.get("stage") != STAGE_VERIFY_1:
        raise ValueError(f"Issue #{issue_number} is not in {STAGE_VERIFY_1}")
    cand = entry.get("candidate") or {}
    ws = entry.get("workspace") or {}
    worktree = Path(ws["path"]).resolve()
    check_origin(worktree, config["repository"])

    actual_tree = git(worktree, "write-tree")
    if actual_tree != cand.get("tree_sha"):
        return {"ok": False, "outcome": "outdated", "reason": "tree_changed_since_review"}

    resolved_commands = [c for c in (commands or config.get("verify_commands") or ()) if str(c).strip()]
    if require_checks and not resolved_commands:
        return {"ok": False, "outcome": "human", "reason": "missing_verification_commands"}

    results = []
    for cmd in resolved_commands:
        proc = subprocess.run(
            cmd, shell=True, cwd=str(worktree),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, check=False,
        )
        results.append({"command": cmd, "returncode": proc.returncode, "ok": proc.returncode == 0})
        if proc.returncode != 0:
            return {"ok": False, "outcome": "reject", "reason": f"check_failed:{cmd}", "commands": results}

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        item = live["issues"][str(issue_number)]
        item["tested"] = {
            "tree_sha": actual_tree,
            "base_sha": cand["base_sha"],
            "verified_at": format_utc(datetime.now(timezone.utc)),
            "commands": results,
        }
        save_runtime_state(home, live)

    return {"ok": True, "outcome": "tested", "tree_sha": actual_tree, "commands": results}


def verify_deliver(
    home: Path,
    issue_number: int,
    *,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
) -> dict[str, Any]:
    config = load_config(home)
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    issue = gh.get_issue(issue_number)
    auth = _issue_git_auth(config, issue["label_names"])
    if auth["commit"] != "allow" or auth["push"] != "allow":
        return {"ok": False, "outcome": "human", "reason": "delivery_git_authorization_missing", "auth": auth}

    state = load_runtime_state(home, config["scope"])
    entry = state["issues"].get(str(issue_number))
    if not entry or entry.get("stage") != STAGE_DELIVER:
        raise ValueError(f"Issue #{issue_number} is not in {STAGE_DELIVER}")
    ws = entry["workspace"]
    tested = entry.get("tested") or {}
    worktree = Path(ws["path"]).resolve()
    check_origin(worktree, config["repository"])

    identity = check_git_identity(worktree)
    if not identity["ok"]:
        return {"ok": False, "outcome": "human", "reason": "git_identity_mismatch", "details": identity["reasons"]}

    actual_tree = git(worktree, "write-tree")
    if actual_tree != tested.get("tree_sha"):
        return {"ok": False, "outcome": "outdated", "reason": "tree_changed_since_stage1"}

    staged = git(worktree, "diff", "--cached", "--name-only")
    if staged:
        commit_msg = f"fix(otw): resolve #{issue_number} {issue['title']}"
        git(worktree, "commit", "-m", commit_msg)

    head_sha = git(worktree, "rev-parse", "HEAD")
    remote_branch = ws["remote"]
    if remote_branch == config["branch"]:
        raise ValueError("Refusing to push directly to target branch")

    prev_published_sha = (entry.get("published") or {}).get("head_sha")
    push_args = ["-c", "push.followTags=false", "push"]
    if valid_sha(prev_published_sha) and prev_published_sha != head_sha:
        is_ff = True
        try:
            git(worktree, "merge-base", "--is-ancestor", prev_published_sha, head_sha)
        except RuntimeError:
            is_ff = False
        if not is_ff:
            push_args.append(f"--force-with-lease=refs/heads/{remote_branch}:{prev_published_sha}")
    push_args.extend(["origin", f"{head_sha}:refs/heads/{remote_branch}"])
    git(worktree, *push_args, timeout=90)

    existing_prs = gh.list_prs(head=remote_branch, base=config["branch"], state="open")
    if existing_prs:
        pr = gh.get_pr(existing_prs[0]["number"])
    else:
        body = f"Refs #{issue_number}\n\nVerified by Orca Team Workflow (`otw:stage:deliver`)."
        pr = gh.create_pr(
            head=remote_branch,
            base=config["branch"],
            title=f"{issue['title']} (#{issue_number})",
            body=body,
        )

    # Best-effort link PR back onto the Orca worktree card.
    if orca and ws.get("orca_worktree_id"):
        try:
            orca.worktree_set(
                f"id:{ws['orca_worktree_id']}",
                pr=pr["number"],
                workspace_status="in-review",
                comment=f"PR #{pr['number']} opened; awaiting CI",
            )
            if pr.get("url"):
                orca.reference_add(f"id:{ws['orca_worktree_id']}", pr["url"])
        except Exception:
            pass

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        item = live["issues"][str(issue_number)]
        item["published"] = {
            "pr_number": pr["number"],
            "pr_url": pr.get("url"),
            "head_sha": head_sha,
            "remote_branch": remote_branch,
            "published_at": format_utc(datetime.now(timezone.utc)),
        }
        save_runtime_state(home, live)

    return {"ok": True, "outcome": "published", "pr_number": pr["number"], "pr_url": pr.get("url"), "head_sha": head_sha}


def verify_ci(
    home: Path,
    issue_number: int,
    *,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    config = load_config(home)
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    issue = gh.get_issue(issue_number)
    auth = _issue_git_auth(config, issue["label_names"])
    state = load_runtime_state(home, config["scope"])
    entry = state["issues"].get(str(issue_number))
    if not entry or entry.get("stage") != STAGE_CI:
        raise ValueError(f"Issue #{issue_number} is not in {STAGE_CI}")
    pub = entry.get("published") or {}
    pr_number = pub.get("pr_number")
    if not pr_number:
        return {"ok": False, "outcome": "human", "reason": "incomplete_ci_published_chain"}

    pr = gh.get_pr(pr_number)
    pr_state = (pr.get("state") or "").upper()
    if pr_state == "CLOSED":
        return {"ok": False, "outcome": "human", "reason": "pr_closed_without_merge"}
    if pr_state == "MERGED":
        merge_sha = (pr.get("mergeCommit") or {}).get("oid") or pr.get("headRefOid")
        return _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"))

    if pr.get("headRefOid") and pub.get("head_sha") and pr["headRefOid"] != pub["head_sha"]:
        return {"ok": False, "outcome": "human", "reason": "pr_identity_mismatch"}

    ci_eval = evaluate_ci_checks(pr, config.get("ci_policy") or {"ci_mode": "configured", "ci_checks": []})
    if ci_eval["decision"] == "pending":
        return {"ok": True, "outcome": "awaiting_ci", "ci": ci_eval}
    if ci_eval["decision"] == "fail":
        return {"ok": False, "outcome": "reject", "reason": "ci_failed", "ci": ci_eval}
    if ci_eval["decision"] != "pass":
        return {"ok": False, "outcome": "human", "reason": ci_eval["reason"], "ci": ci_eval}

    merge_policy = config.get("merge_policy", "manual")
    if merge_policy != "auto":
        return {"ok": True, "outcome": "awaiting_merge", "reason": "merge_policy_manual", "pr_url": pr.get("url")}
    if auth["merge"] != "allow":
        return {"ok": True, "outcome": "awaiting_merge", "reason": "no_authorized_auto_merge_verify", "pr_url": pr.get("url")}

    # Enforce single-writer merge slot.
    slot = state.get("merge_slot")
    if slot and slot.get("issue_number") != issue_number:
        return {"ok": True, "outcome": "awaiting_merge", "reason": "merge_slot_busy", "holder": slot}

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        if live.get("merge_slot") and live["merge_slot"].get("issue_number") != issue_number:
            return {"ok": True, "outcome": "awaiting_merge", "reason": "merge_slot_busy"}
        live["merge_slot"] = {
            "issue_number": issue_number,
            "pr_number": pr_number,
            "acquired_at": format_utc(datetime.now(timezone.utc)),
        }
        save_runtime_state(home, live)

    release_slot = False
    try:
        try:
            gh.merge_pr(pr_number, method=config.get("merge_method", "merge"), match_head_sha=pub.get("head_sha"))
        except Exception as merge_exc:
            try:
                probed = gh.get_pr(pr_number)
            except Exception:
                return {"ok": False, "outcome": "human", "reason": "merge_slot_uncertain", "detail": str(merge_exc)}
            probed_state = (probed.get("state") or "").upper()
            if probed_state == "MERGED":
                release_slot = True
                merge_sha = (probed.get("mergeCommit") or {}).get("oid") or pub.get("head_sha")
                return _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"))
            if probed_state == "OPEN":
                release_slot = True
                return {"ok": False, "outcome": "human", "reason": "merge_rejected", "detail": str(merge_exc)}
            return {"ok": False, "outcome": "human", "reason": "merge_slot_uncertain", "detail": str(merge_exc)}

        merged_pr = gh.get_pr(pr_number)
        if (merged_pr.get("state") or "").upper() != "MERGED":
            return {"ok": False, "outcome": "human", "reason": "merge_slot_uncertain"}
        release_slot = True
        merge_sha = (merged_pr.get("mergeCommit") or {}).get("oid") or pub.get("head_sha")
        return _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"))
    finally:
        if release_slot:
            with state_lock(home):
                live = load_runtime_state(home, config["scope"])
                if (live.get("merge_slot") or {}).get("issue_number") == issue_number:
                    live["merge_slot"] = None
                    save_runtime_state(home, live)


def _record_merge(
    home: Path,
    config: dict[str, Any],
    issue_number: int,
    pr_number: int,
    merge_sha: str | None,
    head_sha: str | None,
) -> dict[str, Any]:
    fast_forward = bool(merge_sha and head_sha and merge_sha == head_sha)
    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        item = live["issues"][str(issue_number)]
        item["merged"] = {
            "pr_number": pr_number,
            "merge_sha": merge_sha,
            "fast_forward": fast_forward,
            "merged_at": format_utc(datetime.now(timezone.utc)),
        }
        save_runtime_state(home, live)
    if fast_forward:
        return {"ok": True, "outcome": "passed", "fast_forward": True, "merge_sha": merge_sha}
    return {"ok": True, "outcome": "stage2", "fast_forward": False, "merge_sha": merge_sha}


def verify_stage2(
    home: Path,
    issue_number: int,
    *,
    commands: list[str] | None = None,
    require_checks: bool = False,
) -> dict[str, Any]:
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    entry = state["issues"].get(str(issue_number))
    if not entry or entry.get("stage") != STAGE_VERIFY_2:
        raise ValueError(f"Issue #{issue_number} is not in {STAGE_VERIFY_2}")
    merged = entry.get("merged") or {}
    merge_sha = merged.get("merge_sha")
    if not valid_sha(merge_sha):
        return {"ok": False, "outcome": "human", "reason": "post_merge_verification_failed"}

    resolved_commands = [c for c in (commands or config.get("verify_commands") or ()) if str(c).strip()]
    if require_checks and not resolved_commands:
        return {"ok": False, "outcome": "human", "reason": "missing_verification_commands"}

    repo = Path(config["repo_dir"]).resolve()
    target = config["branch"]
    git(repo, "fetch", "--no-tags", "origin", f"refs/heads/{target}", timeout=60)
    target_sha = git(repo, "rev-parse", "FETCH_HEAD")
    try:
        git(repo, "merge-base", "--is-ancestor", merge_sha, target_sha)
    except RuntimeError:
        return {"ok": False, "outcome": "human", "reason": "merge_sha_not_in_target_branch"}

    # Run stage-2 commands in a temporary clean detached worktree at target_sha.
    stage2_dir = Path(home) / "stage2-check" / f"issue-{issue_number}"
    if stage2_dir.exists():
        git(repo, "worktree", "remove", "--force", str(stage2_dir), check=False)
    stage2_dir.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", str(stage2_dir), target_sha)
    try:
        results = []
        for cmd in resolved_commands:
            proc = subprocess.run(
                cmd, shell=True, cwd=str(stage2_dir),
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900, check=False,
            )
            results.append({"command": cmd, "returncode": proc.returncode, "ok": proc.returncode == 0})
            if proc.returncode != 0:
                return {"ok": False, "outcome": "regression", "reason": f"stage2_failed:{cmd}", "commands": results}
    finally:
        git(repo, "worktree", "remove", "--force", str(stage2_dir), check=False)

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        live["issues"][str(issue_number)]["verified"] = {
            "target_sha": target_sha,
            "merge_sha": merge_sha,
            "verified_at": format_utc(datetime.now(timezone.utc)),
        }
        save_runtime_state(home, live)
    return {"ok": True, "outcome": "passed", "target_sha": target_sha, "merge_sha": merge_sha}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW Verify four-stage gatekeeper.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--action", choices=("stage1", "deliver", "ci", "stage2"), required=True)
    parser.add_argument("--check", action="append", default=[])
    parser.add_argument("--allow-no-checks", action="store_true", help="Explicitly allow zero verification commands")
    args = parser.parse_args(argv)
    home = Path(args.state_dir).expanduser().resolve()
    if args.action == "stage1":
        res = verify_stage1(home, args.issue, commands=args.check, require_checks=not args.allow_no_checks)
    elif args.action == "deliver":
        res = verify_deliver(home, args.issue, orca=OrcaClient())
    elif args.action == "ci":
        res = verify_ci(home, args.issue)
    else:
        res = verify_stage2(home, args.issue, commands=args.check, require_checks=not args.allow_no_checks)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
