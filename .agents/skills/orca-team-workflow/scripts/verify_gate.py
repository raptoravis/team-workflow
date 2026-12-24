"""Verify four-stage gatekeeper: stage-1 local verify, deliver (commit/push/PR), CI & merge, and stage-2 post-merge verify."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from baseline_regression import (
    case_id_matches,
    compare_baseline_report,
    ensure_baseline_tracking_issue,
    excused_case_covers,
    extract_required_test_cases,
    load_baseline_report,
)
from checks import (
    command_to_shell,
    extract_structured_failure_ids,
    run_docker_checks,
    select_commands_for_paths,
    select_raw_commands_for_paths,
    try_load_checks_spec,
)
from contracts import (
    STAGE_CI,
    STAGE_DELIVER,
    STAGE_VERIFY_1,
    STAGE_VERIFY_2,
    TYPE_CATALOG,
    TYPE_CI_REPAIR,
    TYPE_OPTIMIZATION,
    TYPE_PR_MERGE,
    TYPE_TESTCASE,
    format_utc,
    is_disjoint_drift_paths,
    is_metadata_only_paths,
    is_transient_network_error,
    parse_pr_request,
    valid_sha,
)
from dev_checks import _INSTALL_CMD_RE, TEST_CACHE_DIRS, execute_check_commands, validate_work_type_paths
from feature_catalog import validate_catalog
from github_api import GitHubClient
from orca_cli import OrcaClient
from publisher_check import check_git_identity, check_origin, git
from state_store import ensure_safe_path, load_config, load_runtime_state, save_runtime_state, state_lock
from verification_receipt import record_verification_receipt, verify_stored_receipt
from verify_skill import discover_for_verify, is_verify_skill_maintain_issue

_RUN_URL_ID_RE = re.compile(r"/actions/runs/(\d+)")
MERGEABILITY_POLL_DELAYS: tuple[float, ...] = (6.0, 6.0, 6.0)
_CONFLICT_OR_BEHIND_MARKERS = (
    "not mergeable",
    "merge conflict",
    "conflicting",
    "out-of-date",
    "out of date",
    "head branch is behind",
    "base branch was modified",
)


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
    if TYPE_CATALOG in issue_labels and str(config.get("scan_publish") or "") == "deny":
        # Scanbot catalog publication explicitly denied: never commit/push/merge a catalog candidate.
        return {"commit": "deny", "push": "deny", "merge": "deny"}
    if TYPE_TESTCASE in issue_labels and str(config.get("test_publish") or "") == "deny":
        # Only an explicit test_publish=deny blocks (legacy configs without the key keep working).
        return {"commit": "deny", "push": "deny", "merge": "deny"}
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
    details_url = str(item.get("detailsUrl") or item.get("url") or "")
    run_match = _RUN_URL_ID_RE.search(details_url)
    run_id = int(run_match.group(1)) if run_match else None
    transient_ci = conclusion in ("TIMED_OUT", "STARTUP_FAILURE")

    if status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED") or (status and status != "COMPLETED" and not conclusion):
        bucket = "pending"
    elif conclusion == "ACTION_REQUIRED":
        bucket = "action_required"
    elif conclusion in ("FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "STALE") or status in ("FAILURE", "ERROR"):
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
        "transient_ci": transient_ci,
        "run_id": run_id,
    }


def evaluate_ci_checks(pr: dict[str, Any], ci_policy: dict[str, Any]) -> dict[str, Any]:
    """Evaluate GitHub PR checks strictly according to project ci_mode (strict / configured / verify-only)."""
    mode = ci_policy.get("ci_mode", "configured")
    expected_checks = list(ci_policy.get("ci_checks") or [])
    rollup = pr.get("statusCheckRollup") or []

    mergeable = str(pr.get("mergeable") or "").upper()
    merge_state = str(pr.get("mergeStateStatus") or "").upper()
    if mergeable == "CONFLICTING" or merge_state == "DIRTY":
        return {"decision": "outdated", "mode": mode, "merge_state": merge_state or mergeable, "reason": "pr_merge_conflict"}
    if mode == "strict" and merge_state == "BEHIND":
        return {"decision": "outdated", "mode": mode, "merge_state": merge_state, "reason": "strict_branch_behind"}
    if mergeable == "UNKNOWN" or merge_state == "UNKNOWN":
        return {"decision": "wait_mergeability", "mode": mode, "merge_state": merge_state or mergeable, "reason": "mergeability_unknown"}

    parsed: list[dict[str, Any]] = []
    for item in rollup:
        if isinstance(item, dict):
            parsed.append(_classify_rollup_item(item))

    if mode == "verify-only":
        return {"decision": "pass", "mode": mode, "checks": parsed, "reason": "verify_only_mode"}

    action_req = [c for c in parsed if c["bucket"] == "action_required"]
    if action_req:
        return {"decision": "human", "mode": mode, "checks": parsed, "action_required": action_req, "reason": "ci_action_required"}

    pending = [c for c in parsed if c["bucket"] == "pending"]
    failed = [c for c in parsed if c["bucket"] == "failed"]
    if failed:
        all_transient = all(bool(c.get("transient_ci")) for c in failed)
        return {
            "decision": "fail",
            "mode": mode,
            "checks": parsed,
            "failed": failed,
            "all_transient": all_transient,
            "reason": "ci_failed",
        }
    if pending:
        return {"decision": "pending", "mode": mode, "checks": parsed, "pending": pending, "reason": "ci_pending"}

    if mode == "configured":
        # Index under both job name ("test") and "Workflow / job" ("CI / test"); worst bucket wins on duplicates.
        severity = {"action_required": 5, "failed": 4, "pending": 3, "other": 2, "skipped": 1, "passed": 0}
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
    if merge_state == "BLOCKED":
        return {"decision": "human", "mode": mode, "merge_state": merge_state, "reason": "strict_merge_state_blocked"}
    return {"decision": "pass", "mode": mode, "checks": parsed, "reason": "strict_checks_passed"}


def _check_target_drift(
    worktree: Path,
    config: dict[str, Any],
    base_sha: str | None,
    tree_sha: str,
    *,
    is_ci_repair: bool = False,
    origin_sha: str | None = None,
) -> str | None:
    """Detect history rewrite (non-ancestor), ci-repair origin drift, strict behind, or 3-way merge conflict."""
    if not valid_sha(base_sha) or not valid_sha(tree_sha):
        return None
    target = config["branch"]
    try:
        git(worktree, "fetch", "--no-tags", "origin", f"refs/heads/{target}", timeout=45)
        target_sha = git(worktree, "rev-parse", "FETCH_HEAD")
    except RuntimeError:
        return None
    if not valid_sha(target_sha):
        return None
    # Verify base_sha is still an ancestor of target_sha (detects target branch force-push / history rewrite).
    try:
        git(worktree, "merge-base", "--is-ancestor", str(base_sha), target_sha)
    except RuntimeError:
        return "base_drift_human"
    if is_ci_repair and valid_sha(origin_sha) and origin_sha != base_sha:
        try:
            git(worktree, "merge-base", "--is-ancestor", str(origin_sha), str(base_sha))
        except RuntimeError:
            return "base_drift_human"
    if target_sha == base_sha:
        return None
    ci_mode = (config.get("ci_policy") or {}).get("ci_mode", "configured")
    if ci_mode == "strict":
        return "strict_target_advanced"
    proc = subprocess.run(
        ["git", "-C", str(worktree), "merge-tree", "--write-tree", "--merge-base", base_sha, target_sha, tree_sha],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    # Exit code 1 indicates a genuine 3-way merge conflict; >1 or unknown option on older Git is ignored.
    if proc.returncode == 1:
        return "target_merge_conflict"
    return None


def _post_optional_comment(
    gh: GitHubClient | None,
    config: dict[str, Any],
    issue_number: int,
    *,
    worktree: Path | None = None,
    comment_file: str | Path | None = None,
    auto_body: str | None = None,
    meta: dict[str, Any] | None = None,
) -> bool:
    body_text = ""
    if comment_file is not None:
        cpath = ensure_safe_path(Path(comment_file).expanduser(), must_exist=True)
        if worktree is not None and cpath.is_relative_to(worktree.resolve()):
            raise ValueError("Comment file must be stored outside the git worktree")
        body_text = cpath.read_text(encoding="utf-8").strip()
        if not body_text:
            raise ValueError("Comment file cannot be empty")
    elif auto_body:
        body_text = auto_body.strip()
    if not body_text:
        return False
    client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    client.comment_issue(issue_number, body_text, meta=meta)
    return True


_extract_structured_failure_ids = extract_structured_failure_ids


def _row_output(row: dict[str, Any]) -> str:
    return f"{row.get('stdout_tail') or ''}\n{row.get('stderr_tail') or ''}".strip()


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MISSING_TOOL_OR_DEP_RE = re.compile(
    r"(?:command not found|not recognized as an internal or external command|"
    r"cannot find module|err_module_not_found|modulenotfounderror|no module named\b|"
    r"failed to resolve import|enoent.*node_modules)",
    re.IGNORECASE,
)


def _normalize_diag_lines(output: str, root_path: Path | None = None) -> set[str]:
    cleaned = _ANSI_RE.sub("", output or "")
    if root_path is not None:
        raw_root = str(root_path.resolve())
        for variant in (raw_root, raw_root.replace("\\", "/")):
            if variant:
                cleaned = cleaned.replace(variant, "<ROOT>")
    lines: set[str] = set()
    for raw in cleaned.splitlines():
        line = " ".join(raw.strip().split())
        if not line:
            continue
        # Ignore volatile duration-only summary lines.
        if re.fullmatch(r"(?:time|duration|elapsed|finished in)\b.*", line, re.IGNORECASE):
            continue
        lines.add(line)
    return lines


def _mentions_required_case(
    cmd: str,
    output: str,
    required_cases: set[str],
    failure_ids: list[str] | tuple[str, ...] | set[str] | None = None,
) -> bool:
    if not required_cases:
        return False
    all_fids = _extract_structured_failure_ids(output) | set(failure_ids or ())
    if all_fids:
        return any(case_id_matches(req, fid) for req in required_cases for fid in all_fids)
    haystack = f"{cmd}\n{output}"
    for req in required_cases:
        if case_id_matches(req, cmd):
            return True
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(req)}(?![A-Za-z0-9_])", haystack):
            return True
    return False


def _baseline_report_excuses_rows(
    failed_rows: list[dict[str, Any]],
    target_keys: list[str],
    excused_cases: list[str],
    required_cases: set[str],
) -> tuple[bool, str | None]:
    target_key_set = set(target_keys)
    for row in failed_rows:
        cmd = str(row.get("command") or "")
        out = _row_output(row)
        f_ids = row.get("failure_ids")
        if _mentions_required_case(cmd, out, required_cases, f_ids):
            return False, "required_case_excused_as_baseline"
        struct_ids = _extract_structured_failure_ids(out) | set(f_ids or ())
        explicitly_keyed = cmd in target_key_set
        mentions_excused = any(excused_case_covers(case, fid) for case in excused_cases for fid in struct_ids) or (
            not struct_ids
            and any(
                len(case) >= 6
                and re.search(rf"(?<![A-Za-z0-9_]){re.escape(case)}(?![A-Za-z0-9_])", out)
                for case in excused_cases
            )
        )
        if not (explicitly_keyed or mentions_excused):
            return False, cmd
        if struct_ids and not all(any(excused_case_covers(case, sid) for case in excused_cases) for sid in struct_ids):
            return False, cmd
    return True, None


def verify_stage1(
    home: Path,
    issue_number: int,
    *,
    commands: list[str] | None = None,
    gh: GitHubClient | None = None,
    require_checks: bool = False,
    scope_by_diff: bool = True,
    allow_upstream_baseline: bool = True,
    baseline_report: str | Path | None = None,
    comment_file: str | Path | None = None,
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

    unstaged = [line for line in git(worktree, "diff", "--name-only").splitlines() if line.strip()]
    untracked = [
        line
        for line in git(worktree, "ls-files", "--others", "--exclude-standard").splitlines()
        if line.strip() and not TEST_CACHE_DIRS.intersection(PurePosixPath(line.strip().replace("\\", "/")).parts[:-1])
    ]
    if unstaged or untracked:
        return {"ok": False, "outcome": "outdated", "reason": "dirty_worktree_since_review"}

    actual_tree = git(worktree, "write-tree")
    if actual_tree != cand.get("tree_sha"):
        return {"ok": False, "outcome": "outdated", "reason": "tree_changed_since_review"}

    ci_origin = entry.get("ci_origin") if isinstance(entry.get("ci_origin"), dict) else {}
    drift_reason = _check_target_drift(
        worktree,
        config,
        cand.get("base_sha"),
        actual_tree,
        is_ci_repair=bool(ci_origin),
        origin_sha=ci_origin.get("head_sha") or ci_origin.get("sha"),
    )
    if drift_reason:
        outcome = "human" if drift_reason == "base_drift_human" else "outdated"
        return {"ok": False, "outcome": outcome, "reason": drift_reason}

    work_type = cand.get("work_type") or entry.get("work_type")
    cached_issue_doc: dict[str, Any] | None = None
    is_vs_maintain = bool(cand.get("verify_skill_maintain") or entry.get("verify_skill_maintain"))
    if (not work_type or (work_type == TYPE_TESTCASE and not is_vs_maintain)) and (
        gh is not None
        or any(str(p).startswith((".otw/verify/", ".mtw/verify/")) for p in (cand.get("staged_files") or ()))
    ):
        try:
            cached_issue_doc = (gh or GitHubClient(config["repository"], cwd=config["repo_dir"])).get_issue(issue_number)
            issue_labels = cached_issue_doc.get("label_names") or ()
            if not work_type:
                for wt in (TYPE_CATALOG, TYPE_TESTCASE):
                    if wt in issue_labels:
                        work_type = wt
                        break
            if work_type == TYPE_TESTCASE and is_verify_skill_maintain_issue(cached_issue_doc):
                is_vs_maintain = True
        except Exception:
            pass
    if work_type != TYPE_TESTCASE:
        is_vs_maintain = False

    if work_type == TYPE_TESTCASE and str(config.get("test_publish") or "") == "deny":
        return {"ok": False, "outcome": "human", "reason": "testcase_publish_denied"}

    if work_type in (TYPE_CATALOG, TYPE_TESTCASE):
        path_errors = validate_work_type_paths(
            worktree,
            work_type,
            str(cand.get("base_sha") or ""),
            playwright_root=str(config.get("playwright_root") or ""),
            playwright_test_dir=str(config.get("playwright_test_dir") or "tests/e2e"),
            verify_skill_maintain=is_vs_maintain,
        )
        if path_errors:
            return {"ok": False, "outcome": "reject", "reason": path_errors[0]}

    if work_type == TYPE_CATALOG:
        scan_mode = str(config.get("scan_publish") or "split")
        if scan_mode == "deny":
            return {"ok": False, "outcome": "human", "reason": "catalog_publish_denied"}
        cat_mode = scan_mode if scan_mode in ("allow", "split") else "split"
        try:
            cat_res = validate_catalog(
                worktree,
                repository=config["repository"],
                branch=config["branch"],
                scope=config["scope"],
                mode=cat_mode,
                expected_base=str(cand.get("base_sha") or "") or None,
            )
        except Exception as exc:
            return {"ok": False, "outcome": "reject", "reason": f"invalid_feature_catalog:{exc}"}
        if not cat_res.get("ok"):
            errs = "; ".join(str(e) for e in (cat_res.get("errors") or ()))
            return {"ok": False, "outcome": "reject", "reason": f"invalid_feature_catalog:{errs}"}

    checks_spec = try_load_checks_spec(home)
    cli_commands = [str(c).strip() for c in (commands or ()) if str(c).strip()]
    cfg_commands = [str(c).strip() for c in (config.get("verify_commands") or ()) if str(c).strip()]
    changed = list(cand.get("staged_files") or ()) if scope_by_diff else None
    use_docker = bool(checks_spec is not None and checks_spec.get("executor") == "docker")
    docker_cmds: list[str | list[str]] = []
    raw_cmd_by_shell: dict[str, str | list[str]] = {}
    if use_docker and checks_spec is not None:
        docker_cmds = select_raw_commands_for_paths(checks_spec, changed) or list(cli_commands) or list(cfg_commands)
        resolved_commands = [command_to_shell(c) for c in docker_cmds]
        raw_cmd_by_shell = {command_to_shell(c): c for c in docker_cmds}
    elif checks_spec is not None:
        resolved_commands = select_commands_for_paths(checks_spec, changed) or cli_commands or cfg_commands
    else:
        resolved_commands = cli_commands or cfg_commands
    if is_vs_maintain:
        vs_cmd = f'"{sys.executable}" "{Path(__file__).resolve().parent / "verify_skill.py"}" validate --repo-dir "{worktree}" --strict'
        resolved_commands = [vs_cmd]
        use_docker = False
    if require_checks and not resolved_commands and work_type != TYPE_CATALOG:
        return {"ok": False, "outcome": "human", "reason": "missing_verification_commands"}

    verify_cache_dir = Path(home) / "verify-cache"
    if is_vs_maintain:
        t0 = time.monotonic()
        vs_proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve().parent / "verify_skill.py"),
                "validate",
                "--repo-dir",
                str(worktree),
                "--strict",
            ],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        results = [{
            "command": resolved_commands[0],
            "returncode": vs_proc.returncode,
            "ok": vs_proc.returncode == 0,
            "reused": False,
            "seconds": round(time.monotonic() - t0, 3),
            "stdout_tail": (vs_proc.stdout or "")[-2000:],
            "stderr_tail": (vs_proc.stderr or "")[-2000:],
        }]
    elif use_docker and checks_spec is not None:
        results = run_docker_checks(worktree, actual_tree, checks_spec["image"], docker_cmds) if docker_cmds else []
    else:
        results = execute_check_commands(
            worktree,
            resolved_commands,
            tree_sha=actual_tree,
            cache_dir=verify_cache_dir,
            timeout=900,
            parallel=True,
            include_tails=True,
        )

    failed_rows = [r for r in results if not r["ok"]]
    baseline_excused: list[str] = []
    followup_info: dict[str, Any] | None = None
    if failed_rows:
        if len(results) != len(resolved_commands) or any(
            _INSTALL_CMD_RE.search(str(r.get("command") or "")) for r in failed_rows
        ):
            return {"ok": False, "outcome": "reject", "reason": f"check_failed:{failed_rows[0]['command']}", "commands": results}
        gh_client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
        try:
            issue_doc = gh_client.get_issue(issue_number)
        except Exception:
            issue_doc = None
        required_cases = extract_required_test_cases(issue_doc)
        active_ticket = (entry.get("active_worker") or {}).get("ticket")
        for row in failed_rows:
            if _mentions_required_case(row["command"], _row_output(row), required_cases, row.get("failure_ids")):
                return {
                    "ok": False,
                    "outcome": "reject",
                    "reason": "required_case_excused_as_baseline",
                    "commands": results,
                }

        excused_for_issue: list[str] = []
        if baseline_report is not None:
            rep = load_baseline_report(baseline_report)
            rep_targets = rep.get("targets") if isinstance(rep.get("targets"), dict) else {}
            failed_cmd_set = {r["command"] for r in failed_rows}
            if actual_tree in rep_targets:
                target_keys = [actual_tree]
            elif rep_targets and set(rep_targets) == failed_cmd_set:
                target_keys = sorted(rep_targets)
            else:
                target_keys = [actual_tree]
            ok_rep, excused_cases, rep_err = compare_baseline_report(
                rep,
                allowed_bases={str(cand.get("base_sha") or "")},
                target_keys=target_keys,
                ticket=active_ticket,
                required_cases=required_cases,
            )
            if not ok_rep:
                return {"ok": False, "outcome": "reject", "reason": rep_err or "baseline_mismatch", "commands": results}
            ok_rows, unexcused = _baseline_report_excuses_rows(failed_rows, target_keys, excused_cases, required_cases)
            if not ok_rows:
                reason = unexcused if unexcused == "required_case_excused_as_baseline" else f"check_failed:{unexcused}"
                return {"ok": False, "outcome": "reject", "reason": reason, "commands": results}
            baseline_excused = [r["command"] for r in failed_rows]
            excused_for_issue = excused_cases or baseline_excused
        elif allow_upstream_baseline:
            repo_root = Path(config["repo_dir"]).resolve()
            docker_img = checks_spec["image"] if (use_docker and checks_spec is not None) else None
            setup_cmds = [c for c in resolved_commands if _INSTALL_CMD_RE.search(c)]
            raw_docker_setup = [raw_cmd_by_shell.get(c, c) for c in setup_cmds]
            for row in failed_rows:
                cmd = row["command"]
                if not _command_fails_on_baseline(
                    repo_root,
                    home,
                    issue_number,
                    cand.get("base_sha"),
                    cmd,
                    target_output=_row_output(row),
                    target_failure_ids=row.get("failure_ids"),
                    target_returncode=row.get("returncode"),
                    target_root=worktree,
                    setup_commands=setup_cmds,
                    raw_docker_setup_cmds=raw_docker_setup,
                    raw_docker_cmd=raw_cmd_by_shell.get(cmd),
                    docker_image=docker_img,
                ):
                    return {"ok": False, "outcome": "reject", "reason": f"check_failed:{cmd}", "commands": results}
                baseline_excused.append(cmd)
            excused_for_issue = baseline_excused
        else:
            return {"ok": False, "outcome": "reject", "reason": f"check_failed:{failed_rows[0]['command']}", "commands": results}

        try:
            followup_info = ensure_baseline_tracking_issue(
                home,
                origin_issue=issue_number,
                base_sha=str(cand.get("base_sha") or ""),
                checked_sha=actual_tree,
                failures=excused_for_issue,
                gh=gh_client,
            )
        except Exception:
            followup_info = {"created": False, "error": "followup_intake_unavailable"}

    receipt = record_verification_receipt(
        home,
        issue_number=issue_number,
        stage=STAGE_VERIFY_1,
        tree_sha=actual_tree,
        base_sha=cand.get("base_sha"),
        commands=resolved_commands,
        results=results,
        ticket=(entry.get("active_worker") or {}).get("ticket"),
        upstream_failed=baseline_excused or None,
    )

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        item = live["issues"][str(issue_number)]
        tested_rec: dict[str, Any] = {
            "tree_sha": actual_tree,
            "base_sha": cand["base_sha"],
            "verified_at": format_utc(datetime.now(timezone.utc)),
            "commands": results,
            "receipt_digest": receipt["receipt_digest"],
        }
        if baseline_excused:
            tested_rec["baseline_excused_commands"] = baseline_excused
            tested_rec["baseline_followup"] = followup_info
        item["tested"] = tested_rec
        save_runtime_state(home, live)

    if comment_file is not None:
        _post_optional_comment(
            gh, config, issue_number, worktree=worktree, comment_file=comment_file,
            meta={"role": "verify", "stage": STAGE_VERIFY_1, "outcome": "tested"},
        )

    out: dict[str, Any] = {"ok": True, "outcome": "tested", "tree_sha": actual_tree, "commands": results}
    vs_info = discover_for_verify(worktree)
    if vs_info is not None:
        out["verify_skill"] = vs_info
    if baseline_excused:
        out["baseline_excused_commands"] = baseline_excused
        out["baseline_followup"] = followup_info
    return out


def verify_deliver(
    home: Path,
    issue_number: int,
    *,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
    auto_comment: bool = False,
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
    if tested.get("receipt_digest"):
        expected_cmds = (
            [str(r["command"]) for r in tested["commands"] if isinstance(r, dict) and isinstance(r.get("command"), str)]
            if isinstance(tested.get("commands"), list)
            else None
        )
        ok_rcpt, rcpt_doc, _ = verify_stored_receipt(
            home,
            issue_number=issue_number,
            stage=STAGE_VERIFY_1,
            expected_tree_sha=actual_tree,
            expected_commands=expected_cmds,
        )
        if not ok_rcpt or (rcpt_doc or {}).get("receipt_digest") != tested.get("receipt_digest"):
            return {"ok": False, "outcome": "human", "reason": "invalid_verification_receipt"}

    ci_origin = entry.get("ci_origin") if isinstance(entry.get("ci_origin"), dict) else {}
    drift_reason = _check_target_drift(
        worktree,
        config,
        tested.get("base_sha") or (entry.get("candidate") or {}).get("base_sha"),
        actual_tree,
        is_ci_repair=(TYPE_CI_REPAIR in issue["label_names"]),
        origin_sha=ci_origin.get("head_sha") or ci_origin.get("sha"),
    )
    if drift_reason:
        outcome = "human" if drift_reason == "base_drift_human" else "outdated"
        return {"ok": False, "outcome": outcome, "reason": drift_reason}

    deliver_type = next((wt for wt in (TYPE_CATALOG, TYPE_TESTCASE) if wt in (issue.get("label_names") or ())), None)
    deliver_base = str(tested.get("base_sha") or (entry.get("candidate") or {}).get("base_sha") or "")
    if deliver_type and valid_sha(deliver_base):
        # Re-assert the catalog/testcase path boundary right before commit/push (stage-1 may predate later edits).
        path_errors = validate_work_type_paths(
            worktree,
            deliver_type,
            deliver_base,
            playwright_root=str(config.get("playwright_root") or ""),
            playwright_test_dir=str(config.get("playwright_test_dir") or "tests/e2e"),
            verify_skill_maintain=(deliver_type == TYPE_TESTCASE and is_verify_skill_maintain_issue(issue)),
        )
        if path_errors:
            return {"ok": False, "outcome": "human", "reason": path_errors[0]}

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

    out_deliver: dict[str, Any] = {
        "ok": True,
        "outcome": "published",
        "pr_number": pr["number"],
        "pr_url": pr.get("url"),
        "head_sha": head_sha,
    }
    if auto_comment:
        out_deliver["comment_posted"] = _post_optional_comment(
            gh,
            config,
            issue_number,
            auto_body=(
                f"**[OTW deliver]** 已推送分支 `{remote_branch}` (`{head_sha}`) 并关联 PR #{pr['number']}"
                + (f" ({pr.get('url')})" if pr.get("url") else "")
            ),
            meta={"role": "verify", "stage": STAGE_DELIVER, "outcome": "published", "pr_number": pr["number"]},
        )
    return out_deliver


def verify_ci(
    home: Path,
    issue_number: int,
    *,
    gh: GitHubClient | None = None,
    auto_comment: bool = False,
) -> dict[str, Any]:
    config = load_config(home)
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    issue = gh.get_issue(issue_number)
    is_pr_ticket = TYPE_PR_MERGE in (issue.get("label_names") or ())
    auth = _issue_git_auth(config, issue["label_names"])
    state = load_runtime_state(home, config["scope"])
    entry = state["issues"].get(str(issue_number))
    if not entry or entry.get("stage") != STAGE_CI:
        raise ValueError(f"Issue #{issue_number} is not in {STAGE_CI}")
    pub = dict(entry.get("published") or {})
    pr_number = pub.get("pr_number")
    if not pr_number and is_pr_ticket:
        req = parse_pr_request(issue.get("body"))
        if not req:
            return {"ok": False, "outcome": "human", "reason": "invalid_pr_request"}
        if req.get("base") and req["base"] != config["branch"]:
            return {"ok": False, "outcome": "human", "reason": "invalid_pr_request"}
        pr_view = gh.get_pr(int(req["number"]))
        if pr_view.get("baseRefName") and pr_view["baseRefName"] != config["branch"]:
            return {"ok": False, "outcome": "human", "reason": "invalid_pr_request"}
        if req.get("head") and pr_view.get("headRefOid") and pr_view["headRefOid"] != req["head"]:
            return {"ok": False, "outcome": "human", "reason": "pr_identity_mismatch"}
        pr_number = int(req["number"])
        pub = {
            "pr_number": pr_number,
            "pr_url": pr_view.get("url"),
            "head_sha": req.get("head") or pr_view.get("headRefOid"),
            "remote_branch": pr_view.get("headRefName", ""),
            "delegated_pr": True,
        }
        with state_lock(home):
            live = load_runtime_state(home, config["scope"])
            live["issues"].setdefault(str(issue_number), {"issue_number": issue_number})["published"] = pub
            save_runtime_state(home, live)
    if not pr_number:
        return {"ok": False, "outcome": "human", "reason": "incomplete_ci_published_chain"}

    pr = gh.get_pr(pr_number)
    if pr.get("baseRefName") != config["branch"]:
        return {"ok": False, "outcome": "human", "reason": "invalid_pr_request"}
    pr_state = (pr.get("state") or "").upper()
    if pr_state == "CLOSED":
        return {"ok": False, "outcome": "human", "reason": "pr_closed_without_merge"}
    if pr_state == "MERGED":
        merge_sha = (pr.get("mergeCommit") or {}).get("oid") or pr.get("headRefOid")
        return _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"), delegated_pr=is_pr_ticket)

    if pr.get("headRefOid") and pub.get("head_sha") and pr["headRefOid"] != pub["head_sha"]:
        return {"ok": False, "outcome": "human", "reason": "pr_identity_mismatch"}

    ci_pol = config.get("ci_policy") or {"ci_mode": "configured", "ci_checks": []}
    ci_eval = evaluate_ci_checks(pr, ci_pol)
    if ci_eval["decision"] == "wait_mergeability":
        expected_head = pub.get("head_sha") or pr.get("headRefOid")
        for delay in MERGEABILITY_POLL_DELAYS:
            if delay > 0:
                time.sleep(delay)
            refreshed = gh.get_pr(pr_number)
            if not isinstance(refreshed, dict):
                break
            if refreshed.get("baseRefName") != config["branch"]:
                return {"ok": False, "outcome": "human", "reason": "invalid_pr_request"}
            if expected_head and refreshed.get("headRefOid") and refreshed["headRefOid"] != expected_head:
                return {"ok": False, "outcome": "human", "reason": "pr_identity_mismatch"}
            pr = refreshed
            if (pr.get("state") or "").upper() != "OPEN":
                break
            ci_eval = evaluate_ci_checks(pr, ci_pol)
            if ci_eval["decision"] != "wait_mergeability":
                break
        if (pr.get("state") or "").upper() == "MERGED":
            merge_sha = (pr.get("mergeCommit") or {}).get("oid") or pr.get("headRefOid")
            return _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"), delegated_pr=is_pr_ticket)
        if (pr.get("state") or "").upper() == "CLOSED":
            return {"ok": False, "outcome": "human", "reason": "pr_closed_without_merge"}
        if ci_eval["decision"] == "wait_mergeability":
            return {"ok": True, "outcome": "awaiting_ci", "reason": "mergeability_unknown", "ci": ci_eval}
    if ci_eval["decision"] == "pending":
        return {"ok": True, "outcome": "awaiting_ci", "ci": ci_eval}
    if ci_eval["decision"] == "outdated":
        return {"ok": False, "outcome": "outdated", "reason": ci_eval["reason"], "ci": ci_eval}
    if ci_eval["decision"] == "fail":
        # Auto-rerun transient GitHub runner timeouts/startup failures ONCE per PR head before rejecting back to Dev.
        if ci_eval.get("all_transient") and not pub.get("ci_reran_once") and hasattr(gh, "rerun_failed_workflow"):
            run_ids = sorted({int(c["run_id"]) for c in (ci_eval.get("failed") or []) if c.get("run_id")})
            if not run_ids and hasattr(gh, "list_workflow_runs"):
                try:
                    runs = gh.list_workflow_runs(branch=pub.get("remote_branch"), limit=10)
                    run_ids = [
                        int(r["databaseId"])
                        for r in runs
                        if r.get("databaseId")
                        and r.get("headSha") == pub.get("head_sha")
                        and str(r.get("conclusion") or "").upper() in ("TIMED_OUT", "STARTUP_FAILURE", "FAILURE")
                    ][:2]
                except Exception:
                    run_ids = []
            reran_any = False
            for rid in run_ids:
                try:
                    gh.rerun_failed_workflow(rid)
                    reran_any = True
                except Exception:
                    pass
            if reran_any:
                with state_lock(home):
                    live = load_runtime_state(home, config["scope"])
                    item_pub = live["issues"][str(issue_number)].setdefault("published", {})
                    item_pub["ci_reran_once"] = True
                    save_runtime_state(home, live)
                return {"ok": True, "outcome": "awaiting_ci", "reason": "transient_ci_auto_rerun", "reran_runs": run_ids}
        return {"ok": False, "outcome": "reject", "reason": "ci_failed", "ci": ci_eval}
    if ci_eval["decision"] != "pass":
        return {"ok": False, "outcome": "human", "reason": ci_eval["reason"], "ci": ci_eval}

    merge_policy = config.get("merge_policy", "manual")
    if merge_policy != "auto":
        return {"ok": True, "outcome": "awaiting_merge", "reason": "merge_policy_manual", "pr_url": pr.get("url")}
    if auth["merge"] != "allow":
        return {"ok": True, "outcome": "awaiting_merge", "reason": "no_authorized_auto_merge_verify", "pr_url": pr.get("url")}
    if not valid_sha(pub.get("head_sha")):
        return {"ok": False, "outcome": "human", "reason": "pr_identity_mismatch"}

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
        for merge_attempt in range(2):
            try:
                gh.merge_pr(pr_number, method=config.get("merge_method", "merge"), match_head_sha=pub.get("head_sha"))
                break
            except Exception as merge_exc:
                err_str = str(merge_exc)
                try:
                    probed = gh.get_pr(pr_number)
                except Exception:
                    return {"ok": False, "outcome": "human", "reason": "merge_slot_uncertain", "detail": err_str}
                probed_state = (probed.get("state") or "").upper()
                if probed_state == "MERGED":
                    release_slot = True
                    merge_sha = (probed.get("mergeCommit") or {}).get("oid") or pub.get("head_sha")
                    res_m = _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"), delegated_pr=is_pr_ticket)
                    if auto_comment:
                        res_m["comment_posted"] = _post_optional_comment(
                            gh, config, issue_number,
                            auto_body=f"**[OTW ci]** PR #{pr_number} 已合并 (`{merge_sha}`) -> `{res_m['outcome']}`。",
                            meta={"role": "verify", "stage": STAGE_CI, "outcome": res_m["outcome"], "pr_number": pr_number},
                        )
                    return res_m
                if probed_state == "OPEN":
                    probed_mergeable = str(probed.get("mergeable") or "").upper()
                    probed_mstate = str(probed.get("mergeStateStatus") or "").upper()
                    if (
                        merge_attempt == 0
                        and is_transient_network_error(err_str)
                        and (not probed.get("headRefOid") or probed.get("headRefOid") == pub.get("head_sha"))
                        and probed_mergeable != "CONFLICTING"
                        and probed_mstate not in ("DIRTY", "BEHIND")
                    ):
                        time.sleep(1.5)
                        continue
                    release_slot = True
                    if (
                        probed_mergeable == "CONFLICTING"
                        or probed_mstate in ("DIRTY", "BEHIND")
                        or any(m in err_str.lower() for m in _CONFLICT_OR_BEHIND_MARKERS)
                    ):
                        return {"ok": False, "outcome": "outdated", "reason": "merge_conflict_or_behind", "detail": err_str}
                    return {"ok": False, "outcome": "human", "reason": "merge_rejected", "detail": err_str}
                return {"ok": False, "outcome": "human", "reason": "merge_slot_uncertain", "detail": err_str}

        merged_pr = gh.get_pr(pr_number)
        if (merged_pr.get("state") or "").upper() != "MERGED":
            return {"ok": False, "outcome": "human", "reason": "merge_slot_uncertain"}
        release_slot = True
        merge_sha = (merged_pr.get("mergeCommit") or {}).get("oid") or pub.get("head_sha")
        res_merged = _record_merge(home, config, issue_number, pr_number, merge_sha, pub.get("head_sha"), delegated_pr=is_pr_ticket)
        if auto_comment:
            res_merged["comment_posted"] = _post_optional_comment(
                gh, config, issue_number,
                auto_body=f"**[OTW ci]** PR #{pr_number} 已合并 (`{merge_sha}`) -> `{res_merged['outcome']}`。",
                meta={"role": "verify", "stage": STAGE_CI, "outcome": res_merged["outcome"], "pr_number": pr_number},
            )
        return res_merged
    finally:
        if release_slot:
            with state_lock(home):
                live = load_runtime_state(home, config["scope"])
                if (live.get("merge_slot") or {}).get("issue_number") == issue_number:
                    live["merge_slot"] = None
                    save_runtime_state(home, live)


def merged_tree_matches_tested(
    repo_dir: str | Path,
    target_branch: str,
    merge_sha: str | None,
    tested_tree_sha: str | None,
) -> bool:
    """Return True when merge_sha's root git tree is byte-for-byte identical to the already-verified stage1 tree."""
    if not valid_sha(merge_sha) or not valid_sha(tested_tree_sha):
        return False
    repo = Path(repo_dir).expanduser().resolve()
    if not repo.is_dir():
        return False
    merge_tree = git(repo, "rev-parse", f"{merge_sha}^{{tree}}", check=False)
    if not valid_sha(merge_tree):
        try:
            git(repo, "fetch", "--no-tags", "origin", f"refs/heads/{target_branch}", timeout=45)
        except RuntimeError:
            return False
        merge_tree = git(repo, "rev-parse", f"{merge_sha}^{{tree}}", check=False)
    return bool(valid_sha(merge_tree) and merge_tree == tested_tree_sha)


def _record_merge(
    home: Path,
    config: dict[str, Any],
    issue_number: int,
    pr_number: int,
    merge_sha: str | None,
    head_sha: str | None,
    *,
    delegated_pr: bool = False,
) -> dict[str, Any]:
    fast_forward = bool(delegated_pr or (merge_sha and head_sha and merge_sha == head_sha))
    tree_verified = False
    if not fast_forward:
        cur_state = load_runtime_state(home, config["scope"])
        tested_tree = (((cur_state.get("issues") or {}).get(str(issue_number)) or {}).get("tested") or {}).get("tree_sha")
        tree_verified = merged_tree_matches_tested(
            config["repo_dir"], config["branch"], merge_sha, tested_tree
        )
    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        item = live["issues"][str(issue_number)]
        item["merged"] = {
            "pr_number": pr_number,
            "merge_sha": merge_sha,
            "fast_forward": fast_forward,
            "tree_verified": fast_forward or tree_verified,
            "merged_at": format_utc(datetime.now(timezone.utc)),
        }
        if fast_forward or tree_verified:
            item["verified"] = {
                "target_sha": merge_sha,
                "merge_sha": merge_sha,
                "tree_verified": True,
                "verified_at": format_utc(datetime.now(timezone.utc)),
            }
        save_runtime_state(home, live)
    if fast_forward or tree_verified:
        return {"ok": True, "outcome": "passed", "fast_forward": fast_forward, "tree_verified": True, "merge_sha": merge_sha}
    return {"ok": True, "outcome": "stage2", "fast_forward": False, "merge_sha": merge_sha}


def _command_fails_on_baseline(
    repo: Path,
    home: Path,
    issue_number: int,
    base_sha: str | None,
    cmd: str,
    *,
    target_output: str = "",
    target_failure_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    target_returncode: int | None = None,
    target_root: Path | None = None,
    setup_commands: list[str] | None = None,
    raw_docker_setup_cmds: list[str | list[str]] | None = None,
    raw_docker_cmd: str | list[str] | None = None,
    docker_image: str | None = None,
) -> bool:
    """Check whether a failing check command already fails with covering failure IDs or diagnostics on base_sha."""
    if not valid_sha(base_sha) or _INSTALL_CMD_RE.search(cmd):
        return False
    if not git(repo, "cat-file", "-t", base_sha, check=False):
        return False
    base_extra_ids: set[str] = set()
    base_root: Path | None = None
    baseline_returncode: int | None = None
    if docker_image:
        try:
            d_cmds = [*(raw_docker_setup_cmds or ()), raw_docker_cmd if raw_docker_cmd is not None else cmd]
            d_res = run_docker_checks(repo, base_sha, docker_image, d_cmds)
            if len(d_res) != len(d_cmds):
                return False
            if any(not r.get("ok") for r in d_res[:-1]):
                return False
            last_row = d_res[-1]
            if last_row.get("ok"):
                return False
            baseline_returncode = last_row.get("returncode")
            if baseline_returncode in (126, 127, 9009):
                return False
            baseline_output = _row_output(last_row)
            base_extra_ids = set(last_row.get("failure_ids") or ())
        except Exception:
            return False
    else:
        base_dir = Path(home) / "stage2-check" / f"baseline-{issue_number}"
        base_root = base_dir
        if base_dir.exists():
            git(repo, "worktree", "remove", "--force", str(base_dir), check=False)
        base_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            git(repo, "worktree", "add", "--detach", str(base_dir), base_sha)
            for setup_cmd in setup_commands or ():
                if setup_cmd == cmd:
                    continue
                s_proc = subprocess.run(
                    setup_cmd,
                    shell=True,
                    cwd=str(base_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=900,
                    check=False,
                )
                if s_proc.returncode != 0:
                    return False
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(base_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=900,
                check=False,
            )
            if proc.returncode == 0 or proc.returncode in (126, 127, 9009):
                return False
            baseline_returncode = proc.returncode
            baseline_output = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        except Exception:
            return False
        finally:
            git(repo, "worktree", "remove", "--force", str(base_dir), check=False)

    if _MISSING_TOOL_OR_DEP_RE.search(baseline_output) and not _MISSING_TOOL_OR_DEP_RE.search(target_output):
        return False

    target_ids = _extract_structured_failure_ids(target_output) | set(target_failure_ids or ())
    base_ids = _extract_structured_failure_ids(baseline_output) | base_extra_ids
    if target_ids:
        return target_ids.issubset(base_ids)
    if base_ids:
        return False
    if not target_output.strip():
        return not baseline_output.strip() and (
            target_returncode is None or baseline_returncode == target_returncode
        )
    t_lines = _normalize_diag_lines(target_output, target_root)
    b_lines = _normalize_diag_lines(baseline_output, base_root)
    return bool(t_lines) and t_lines.issubset(b_lines)


def verify_stage2(
    home: Path,
    issue_number: int,
    *,
    commands: list[str] | None = None,
    require_checks: bool = False,
    gh: GitHubClient | None = None,
    scope_by_diff: bool = True,
    allow_upstream_baseline: bool = True,
    baseline_report: str | Path | None = None,
    comment_file: str | Path | None = None,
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

    tested = entry.get("tested") or {}
    cand = entry.get("candidate") or {}
    stage1_cmds = [
        str(r["command"]).strip()
        for r in (tested.get("commands") or ())
        if isinstance(r, dict) and str(r.get("command") or "").strip()
    ]
    checks_spec = try_load_checks_spec(home)
    cli_commands = [str(c).strip() for c in (commands or ()) if str(c).strip()]
    cfg_commands = [str(c).strip() for c in (config.get("verify_commands") or ()) if str(c).strip()]
    changed = list(cand.get("staged_files") or ()) if scope_by_diff else None
    use_docker = bool(checks_spec is not None and checks_spec.get("executor") == "docker")
    docker_cmds: list[str | list[str]] = []
    raw_cmd_by_shell: dict[str, str | list[str]] = {}
    if use_docker and checks_spec is not None:
        spec_cmds = select_raw_commands_for_paths(checks_spec, changed)
        spec_map = {command_to_shell(c): c for c in spec_cmds}
        if spec_cmds:
            docker_cmds = spec_cmds
        elif cli_commands:
            docker_cmds = [spec_map.get(c, c) for c in cli_commands]
        elif cfg_commands:
            docker_cmds = [spec_map.get(c, c) for c in cfg_commands]
        elif stage1_cmds:
            docker_cmds = [spec_map.get(c, c) for c in stage1_cmds]
        else:
            docker_cmds = []
        resolved_commands = [command_to_shell(c) for c in docker_cmds]
        raw_cmd_by_shell = {command_to_shell(c): c for c in docker_cmds}
    elif checks_spec is not None:
        resolved_commands = select_commands_for_paths(checks_spec, changed) or cli_commands or cfg_commands or stage1_cmds
    else:
        resolved_commands = cli_commands or cfg_commands or stage1_cmds
    is_vs_maintain_s2 = bool(cand.get("verify_skill_maintain") or entry.get("verify_skill_maintain"))
    if not is_vs_maintain_s2 and (
        (cand.get("work_type") or entry.get("work_type")) == TYPE_TESTCASE
        or any(str(p).startswith((".otw/verify/", ".mtw/verify/")) for p in (cand.get("staged_files") or ()))
    ):
        try:
            probe_doc = (gh or GitHubClient(config["repository"], cwd=config["repo_dir"])).get_issue(issue_number)
            if is_verify_skill_maintain_issue(probe_doc):
                is_vs_maintain_s2 = True
        except Exception:
            pass
    if is_vs_maintain_s2:
        resolved_commands = [
            f'"{sys.executable}" "{Path(__file__).resolve().parent / "verify_skill.py"}" validate --repo-dir "{Path(config["repo_dir"]).resolve()}" --strict'
        ]
        use_docker = False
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

    parent_raw = git(repo, "rev-parse", f"{merge_sha}^1", check=False)
    parent_sha = parent_raw if valid_sha(parent_raw) else None

    # Determine whether post-merge drift on target_sha is disjoint from the PR's changed files.
    base_sha = tested.get("base_sha") or cand.get("base_sha")
    head_sha = (entry.get("published") or {}).get("head_sha")
    check_sha = target_sha
    if target_sha != merge_sha:
        drift_files = [
            f.strip()
            for f in git(repo, "diff", "--name-only", f"{merge_sha}..{target_sha}", check=False).splitlines()
            if f.strip()
        ]
        pr_files = list(cand.get("staged_files") or ())
        if not pr_files and valid_sha(base_sha) and valid_sha(head_sha):
            pr_files = [
                f.strip()
                for f in git(repo, "diff", "--name-only", f"{base_sha}..{head_sha}", check=False).splitlines()
                if f.strip()
            ]
        if is_metadata_only_paths(drift_files) or is_disjoint_drift_paths(pr_files, drift_files):
            check_sha = merge_sha

    check_tree = git(repo, "rev-parse", f"{check_sha}^{{tree}}", check=False)
    # Fast-path: if check_tree equals already-tested stage1 tree and stage1 already passed these exact commands!
    if (
        valid_sha(check_tree)
        and check_tree == tested.get("tree_sha")
        and stage1_cmds
        and set(resolved_commands).issubset(set(stage1_cmds))
    ):
        with state_lock(home):
            live = load_runtime_state(home, config["scope"])
            live["issues"][str(issue_number)]["verified"] = {
                "target_sha": target_sha,
                "checked_sha": check_sha,
                "merge_sha": merge_sha,
                "reused_stage1_tree": True,
                "verified_at": format_utc(datetime.now(timezone.utc)),
            }
            save_runtime_state(home, live)
        return {
            "ok": True,
            "outcome": "passed",
            "target_sha": target_sha,
            "merge_sha": merge_sha,
            "reused_stage1_tree": True,
            **({"verify_skill": vs_fast} if (vs_fast := discover_for_verify(repo, rev=check_sha)) is not None else {}),
        }

    gh_client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    issue_doc: dict[str, Any] | None = None
    try:
        issue_doc = gh_client.get_issue(issue_number)
    except Exception:
        issue_doc = None
    required_cases = extract_required_test_cases(issue_doc)

    # Run stage-2 commands in Docker when configured, else in a clean detached worktree at check_sha.
    stage2_dir = Path(home) / "stage2-check" / f"issue-{issue_number}"
    if stage2_dir.exists():
        git(repo, "worktree", "remove", "--force", str(stage2_dir), check=False)
    verify_cache_dir = Path(home) / "verify-cache"
    baseline_excused: list[str] = []
    excused_signatures: list[str] = []
    matched_baseline_sha: str | None = None
    active_ticket = (entry.get("active_worker") or {}).get("ticket")
    docker_img = checks_spec["image"] if (use_docker and checks_spec is not None) else None
    try:
        if is_vs_maintain_s2:
            t0 = time.monotonic()
            vs_proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parent / "verify_skill.py"),
                    "validate",
                    "--repo-dir",
                    str(repo),
                    "--rev",
                    check_sha,
                    "--strict",
                ],
                cwd=str(repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            results = [{
                "command": resolved_commands[0],
                "returncode": vs_proc.returncode,
                "ok": vs_proc.returncode == 0,
                "reused": False,
                "seconds": round(time.monotonic() - t0, 3),
                "stdout_tail": (vs_proc.stdout or "")[-2000:],
                "stderr_tail": (vs_proc.stderr or "")[-2000:],
            }]
        elif use_docker and checks_spec is not None:
            results = (
                run_docker_checks(repo, check_tree if valid_sha(check_tree) else check_sha, checks_spec["image"], docker_cmds)
                if docker_cmds
                else []
            )
        else:
            stage2_dir.parent.mkdir(parents=True, exist_ok=True)
            git(repo, "worktree", "add", "--detach", str(stage2_dir), check_sha)
            results = execute_check_commands(
                stage2_dir,
                resolved_commands,
                tree_sha=check_tree if valid_sha(check_tree) else None,
                cache_dir=verify_cache_dir,
                timeout=900,
                parallel=True,
                include_tails=True,
            )
        failed_rows = [row for row in results if not row["ok"]]
        if failed_rows:
            if len(results) != len(resolved_commands) or any(
                _INSTALL_CMD_RE.search(str(r.get("command") or "")) for r in failed_rows
            ):
                return {
                    "ok": False,
                    "outcome": "regression",
                    "reason": f"stage2_failed:{failed_rows[0]['command']}",
                    "commands": results,
                }
            for row in failed_rows:
                if _mentions_required_case(row["command"], _row_output(row), required_cases, row.get("failure_ids")):
                    return {
                        "ok": False,
                        "outcome": "regression",
                        "reason": "required_case_excused_as_baseline",
                        "commands": results,
                    }
            if baseline_report is not None:
                rep = load_baseline_report(baseline_report)
                allowed_bases = {b for b in (base_sha, parent_sha) if isinstance(b, str) and valid_sha(b)}
                rep_targets = rep.get("targets") if isinstance(rep.get("targets"), dict) else {}
                failed_cmd_set = {r["command"] for r in failed_rows}
                if valid_sha(check_tree) and check_tree in rep_targets:
                    target_keys = [check_tree]
                elif check_sha in rep_targets:
                    target_keys = [check_sha]
                elif rep_targets and set(rep_targets) == failed_cmd_set:
                    target_keys = sorted(rep_targets)
                else:
                    target_keys = [check_sha]
                ok_rep, excused_cases, rep_err = compare_baseline_report(
                    rep,
                    allowed_bases=allowed_bases,
                    target_keys=target_keys,
                    ticket=active_ticket,
                    required_cases=required_cases,
                )
                if not ok_rep:
                    return {"ok": False, "outcome": "regression", "reason": rep_err or "baseline_mismatch", "commands": results}
                ok_rows, unexcused = _baseline_report_excuses_rows(failed_rows, target_keys, excused_cases, required_cases)
                if not ok_rows:
                    reason = unexcused if unexcused == "required_case_excused_as_baseline" else f"stage2_failed:{unexcused}"
                    return {"ok": False, "outcome": "regression", "reason": reason, "commands": results}
                baseline_excused = [r["command"] for r in failed_rows]
                excused_signatures = excused_cases
                matched_baseline_sha = str(rep.get("base"))
            else:
                setup_cmds = [c for c in resolved_commands if _INSTALL_CMD_RE.search(c)]
                raw_docker_setup = [raw_cmd_by_shell.get(c, c) for c in setup_cmds]
                s2_target_root = None if use_docker else stage2_dir
                for row in failed_rows:
                    cmd = row["command"]
                    row_out = _row_output(row)
                    row_fids = row.get("failure_ids")
                    row_rc = row.get("returncode")
                    matched_parent = bool(
                        allow_upstream_baseline
                        and valid_sha(parent_sha)
                        and parent_sha != merge_sha
                        and _command_fails_on_baseline(
                            repo,
                            home,
                            issue_number,
                            parent_sha,
                            cmd,
                            target_output=row_out,
                            target_failure_ids=row_fids,
                            target_returncode=row_rc,
                            target_root=s2_target_root,
                            setup_commands=setup_cmds,
                            raw_docker_setup_cmds=raw_docker_setup,
                            raw_docker_cmd=raw_cmd_by_shell.get(cmd),
                            docker_image=docker_img,
                        )
                    )
                    matched_orig = bool(
                        allow_upstream_baseline
                        and not matched_parent
                        and _command_fails_on_baseline(
                            repo,
                            home,
                            issue_number,
                            base_sha,
                            cmd,
                            target_output=row_out,
                            target_failure_ids=row_fids,
                            target_returncode=row_rc,
                            target_root=s2_target_root,
                            setup_commands=setup_cmds,
                            raw_docker_setup_cmds=raw_docker_setup,
                            raw_docker_cmd=raw_cmd_by_shell.get(cmd),
                            docker_image=docker_img,
                        )
                    )
                    if matched_parent or matched_orig:
                        baseline_excused.append(cmd)
                        matched_baseline_sha = parent_sha if matched_parent else base_sha
                    else:
                        return {"ok": False, "outcome": "regression", "reason": f"stage2_failed:{cmd}", "commands": results}
    finally:
        if stage2_dir.exists():
            git(repo, "worktree", "remove", "--force", str(stage2_dir), check=False)

    receipt = record_verification_receipt(
        home,
        issue_number=issue_number,
        stage=STAGE_VERIFY_2,
        tree_sha=check_tree if valid_sha(check_tree) else merge_sha,
        base_sha=matched_baseline_sha or base_sha,
        commands=resolved_commands,
        results=results,
        ticket=(entry.get("active_worker") or {}).get("ticket"),
        upstream_failed=baseline_excused or None,
    )

    followup_info = None
    if baseline_excused:
        try:
            followup_info = ensure_baseline_tracking_issue(
                home,
                origin_issue=issue_number,
                base_sha=str(matched_baseline_sha or base_sha or merge_sha),
                checked_sha=check_sha,
                failures=excused_signatures or baseline_excused,
                gh=gh_client,
            )
        except Exception:
            followup_info = {"created": False, "error": "followup_intake_unavailable"}

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        verified_rec: dict[str, Any] = {
            "target_sha": target_sha,
            "checked_sha": check_sha,
            "merge_sha": merge_sha,
            "receipt_digest": receipt["receipt_digest"],
            "verified_at": format_utc(datetime.now(timezone.utc)),
        }
        if parent_sha:
            verified_rec["parent_sha"] = parent_sha
        if baseline_excused:
            verified_rec["baseline_excused_commands"] = baseline_excused
            verified_rec["baseline_followup"] = followup_info
        live["issues"][str(issue_number)]["verified"] = verified_rec
        save_runtime_state(home, live)

    if comment_file is not None:
        _post_optional_comment(
            gh_client, config, issue_number, comment_file=comment_file,
            meta={"role": "verify", "stage": STAGE_VERIFY_2, "outcome": "passed"},
        )

    out: dict[str, Any] = {"ok": True, "outcome": "passed", "target_sha": target_sha, "merge_sha": merge_sha}
    vs_info_s2 = discover_for_verify(repo, rev=check_sha)
    if vs_info_s2 is not None:
        out["verify_skill"] = vs_info_s2
    if parent_sha:
        out["parent_sha"] = parent_sha
    if baseline_excused:
        out["baseline_excused_commands"] = baseline_excused
        out["baseline_followup"] = followup_info
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW Verify four-stage gatekeeper.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--action", choices=("stage1", "deliver", "ci", "stage2"), required=True)
    parser.add_argument("--check", action="append", default=[])
    parser.add_argument("--allow-no-checks", action="store_true", help="Explicitly allow zero verification commands")
    parser.add_argument("--scope-by-diff", dest="scope_by_diff", action="store_true", default=True,
                        help="Select scoped_commands from checks.json by candidate diff paths (default)")
    parser.add_argument("--no-scope-by-diff", dest="scope_by_diff", action="store_false",
                        help="Run all scoped_commands in checks.json regardless of diff paths")
    parser.add_argument("--allow-upstream-baseline", dest="allow_upstream_baseline", action="store_true", default=True,
                        help="Stage-2: verify failed checks against merge^1 first-parent baseline before flagging regression")
    parser.add_argument("--no-upstream-baseline", dest="allow_upstream_baseline", action="store_false")
    parser.add_argument(
        "--baseline-report",
        default=None,
        help=(
            'Structured case-level baseline comparison JSON path '
            '(schema: {"ticket":"<ticket>","base":"<40-hex-sha>","base_failures":{"<case>":"<sig>"},'
            '"targets":{"<tree_or_cmd>":{"<case>":"<sig>"}}}).'
        ),
    )
    parser.add_argument("--comment-file", default=None, help="UTF-8 markdown report file outside worktree to post on pass")
    parser.add_argument("--auto-comment", action="store_true", help="Post concise deterministic summary comment on deliver/ci")
    args = parser.parse_args(argv)
    home = Path(args.state_dir).expanduser().resolve()
    if args.action == "stage1":
        res = verify_stage1(
            home,
            args.issue,
            commands=args.check,
            require_checks=not args.allow_no_checks,
            scope_by_diff=args.scope_by_diff,
            allow_upstream_baseline=args.allow_upstream_baseline,
            baseline_report=args.baseline_report,
            comment_file=args.comment_file,
        )
    elif args.action == "deliver":
        res = verify_deliver(home, args.issue, orca=OrcaClient(), auto_comment=args.auto_comment)
    elif args.action == "ci":
        res = verify_ci(home, args.issue, auto_comment=args.auto_comment)
    else:
        res = verify_stage2(
            home,
            args.issue,
            commands=args.check,
            require_checks=not args.allow_no_checks,
            scope_by_diff=args.scope_by_diff,
            allow_upstream_baseline=args.allow_upstream_baseline,
            baseline_report=args.baseline_report,
            comment_file=args.comment_file,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
