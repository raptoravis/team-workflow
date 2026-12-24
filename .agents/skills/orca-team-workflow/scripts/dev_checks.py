"""Freeze and verify a Dev candidate (BASE/HEAD/TREE, staged diff checks, and optional test commands)."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from checks import (
    command_to_shell,
    extract_structured_failure_ids,
    has_dev_full_pass,
    is_dependency_cache_valid,
    record_dependency_cache,
    record_dev_full_pass,
    run_docker_checks,
    select_commands_for_paths,
    select_raw_commands_for_paths,
    stable_digest,
    try_load_checks_spec,
)
from contracts import (
    CATALOG_FORMAT_V2,
    CATALOG_INDEX_PATH,
    TYPE_CATALOG,
    TYPE_TESTCASE,
    discover_project_checks,
    format_utc,
    valid_sha,
)
from feature_catalog import validate_catalog
from playwright_agents import DEFAULT_TEST_DIR, validate_testbot_paths
from publisher_check import check_origin, git
from state_store import ensure_safe_path, load_runtime_state, read_json, save_runtime_state, state_lock, write_json
from verify_skill import validate_verify_skill_paths


def validate_work_type_paths(
    worktree: Path,
    work_type: str | None,
    base_sha: str,
    *,
    playwright_root: str = "",
    playwright_test_dir: str = DEFAULT_TEST_DIR,
    verify_skill_maintain: bool = False,
) -> list[str]:
    """Enforce strict path boundaries for catalog (`otw:type:catalog`) and testcase (`otw:type:testcase`) candidates."""
    if work_type not in (TYPE_CATALOG, TYPE_TESTCASE):
        return []
    raw_paths = git(worktree, "diff", "--cached", "--no-renames", "--name-only", base_sha, "--", check=False)
    paths = [p.strip() for p in raw_paths.splitlines() if p.strip()]
    if not paths:
        return ["empty_staged_diff"]
    if work_type == TYPE_CATALOG:
        bad = [
            p
            for p in paths
            if not ((p.startswith(".otw/features/") or p.startswith(".mtw/features/")) and p.endswith(".json"))
        ]
        return ["catalog_disallowed_paths"] if bad else []
    if verify_skill_maintain:
        try:
            validate_verify_skill_paths(paths)
        except ValueError:
            return ["verify_skill_disallowed_paths"]
        return []
    try:
        validate_testbot_paths(paths, playwright_root=playwright_root, playwright_test_dir=playwright_test_dir)
    except ValueError:
        return ["testcase_disallowed_paths"]
    return []

TEST_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})

_INSTALL_CMD_RE = re.compile(
    r"(?i)\b(?:npm(?:\.cmd)?(?:\s+--prefix\s+\S+)?\s+(?:ci|install|i)|pnpm\s+install|yarn\s+install|"
    r"pip\s+install|uv\s+sync|poetry\s+install|cargo\s+fetch|go\s+mod\s+download)\b"
)
_SAFE_REWORK_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_SENSITIVE_REWORK_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:auth|security|permission|billing|payment|migration|schema|deploy|contracts|conftest|"
    r"\.github|package(?:-lock)?\.json|pnpm-lock\.yaml|pyproject\.toml|uv\.lock|Cargo\.(?:toml|lock)|go\.(?:mod|sum))(?:$|/|\.)"
)
CACHE_TTL_SECONDS = 6 * 3600


def _cmd_key(cmd: str) -> str:
    return hashlib.sha256(cmd.strip().encode("utf-8")).hexdigest()[:20]


def _load_tree_cache(cache_dir: Path | None, tree_sha: str) -> dict[str, Any]:
    if cache_dir is None or not valid_sha(tree_sha):
        return {}
    data = read_json(cache_dir / f"{tree_sha}.json", default={})
    return data if isinstance(data, dict) else {}


def _save_tree_cache(cache_dir: Path | None, tree_sha: str, cache_doc: dict[str, Any]) -> None:
    if cache_dir is None or not valid_sha(tree_sha):
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    write_json(cache_dir / f"{tree_sha}.json", cache_doc)


def execute_check_commands(
    worktree: Path,
    commands: list[str] | tuple[str, ...],
    *,
    tree_sha: str | None = None,
    cache_dir: Path | None = None,
    timeout: int = 600,
    parallel: bool = True,
    include_tails: bool = False,
) -> list[dict[str, Any]]:
    """Run install/setup commands first, then run independent verification commands in parallel with tree-SHA caching."""
    cleaned = [str(c).strip() for c in (commands or ()) if str(c).strip()]
    if not cleaned:
        return []

    now_ts = time.time()
    cache_doc = _load_tree_cache(cache_dir, tree_sha or "")
    cached_entries = cache_doc.get("commands") if isinstance(cache_doc.get("commands"), dict) else {}

    def _run_one(idx: int, cmd: str) -> tuple[int, dict[str, Any]]:
        is_install = bool(_INSTALL_CMD_RE.search(cmd))
        key = _cmd_key(cmd)
        if not is_install:
            hit = cached_entries.get(key)
            if (
                isinstance(hit, dict)
                and hit.get("ok") is True
                and hit.get("command") == cmd
                and isinstance(hit.get("ts"), (int, float))
                and (now_ts - float(hit["ts"])) < CACHE_TTL_SECONDS
            ):
                row: dict[str, Any] = {"command": cmd, "returncode": 0, "ok": True, "reused": True, "seconds": 0.0}
                if include_tails:
                    row["stdout_tail"] = ""
                    row["stderr_tail"] = ""
                return idx, row

        if is_install and is_dependency_cache_valid(cache_dir, worktree, cmd):
            row = {"command": cmd, "returncode": 0, "ok": True, "reused": True, "reused_dependency": True, "seconds": 0.0}
            if include_tails:
                row["stdout_tail"] = ""
                row["stderr_tail"] = ""
            return idx, row

        t0 = time.monotonic()
        proc = subprocess.run(
            cmd,
            shell=True,
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        elapsed = round(time.monotonic() - t0, 3)
        row = {
            "command": cmd,
            "returncode": proc.returncode,
            "ok": proc.returncode == 0,
            "reused": False,
            "seconds": elapsed,
        }
        if row["ok"] and _INSTALL_CMD_RE.search(cmd):
            record_dependency_cache(cache_dir, worktree, cmd)
        if not row["ok"]:
            f_ids = sorted(extract_structured_failure_ids(f"{proc.stdout or ''}\n{proc.stderr or ''}"))[:500]
            if f_ids:
                row["failure_ids"] = f_ids
        if include_tails:
            row["stdout_tail"] = (proc.stdout or "")[-2000:]
            row["stderr_tail"] = (proc.stderr or "")[-2000:]
        return idx, row

    indexed = list(enumerate(cleaned))
    setup_items = [(i, c) for i, c in indexed if _INSTALL_CMD_RE.search(c)]
    verify_items = [(i, c) for i, c in indexed if not _INSTALL_CMD_RE.search(c)]

    results_by_idx: dict[int, dict[str, Any]] = {}
    aborted = False
    for idx, cmd in setup_items:
        _, row = _run_one(idx, cmd)
        results_by_idx[idx] = row
        if not row["ok"]:
            aborted = True
            break

    if not aborted and verify_items:
        if parallel and len(verify_items) > 1:
            workers = min(4, len(verify_items))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_run_one, idx, cmd) for idx, cmd in verify_items]
                for fut in concurrent.futures.as_completed(futs):
                    idx, row = fut.result()
                    results_by_idx[idx] = row
        else:
            for idx, cmd in verify_items:
                _, row = _run_one(idx, cmd)
                results_by_idx[idx] = row
                if not row["ok"]:
                    break

    ordered = [results_by_idx[i] for i in sorted(results_by_idx)]
    if cache_dir is not None and valid_sha(tree_sha):
        updated_cache = dict(cached_entries)
        changed = False
        for row in ordered:
            if row["ok"] and not row.get("reused") and not _INSTALL_CMD_RE.search(row["command"]):
                updated_cache[_cmd_key(row["command"])] = {
                    "command": row["command"],
                    "ok": True,
                    "ts": now_ts,
                }
                changed = True
        if changed:
            _save_tree_cache(cache_dir, tree_sha, {"tree_sha": tree_sha, "commands": updated_cache})
    return ordered


def run_dev_checks(
    worktree: str | Path,
    *,
    repository: str,
    branch: str,
    issue_number: int,
    ticket: str,
    base_sha: str,
    evidence_dir: str | Path | None = None,
    commands: list[str] | None = None,
    auto_check: bool = False,
    parallel: bool = True,
    cache_dir: str | Path | None = None,
    previous_tree_sha: str | None = None,
    state_dir: str | Path | None = None,
    work_type: str | None = None,
    verify_skill_maintain: bool | None = None,
) -> dict[str, Any]:
    path = Path(worktree).expanduser().resolve()
    check_origin(path, repository)
    if not valid_sha(base_sha):
        raise ValueError(f"Invalid base_sha: {base_sha!r}")
    head = git(path, "rev-parse", "HEAD")
    # Ensure base is an ancestor of HEAD.
    git(path, "merge-base", "--is-ancestor", base_sha, head)

    staged = [line for line in git(path, "diff", "--cached", "--name-only").splitlines() if line.strip()]
    unstaged = [line for line in git(path, "diff", "--name-only").splitlines() if line.strip()]
    untracked = [
        line for line in git(path, "ls-files", "--others", "--exclude-standard").splitlines()
        if line.strip() and not TEST_CACHE_DIRS.intersection(PurePosixPath(line.strip().replace("\\", "/")).parts[:-1])
    ]
    reasons: list[str] = []
    if unstaged:
        reasons.append(f"unstaged_changes:{len(unstaged)}")
    if untracked:
        reasons.append(f"untracked_files:{len(untracked)}")

    # Check whitespace / conflict markers on staged diff.
    diff_check = subprocess.run(
        ["git", "-C", str(path), "diff", "--cached", "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if diff_check.returncode != 0:
        reasons.append("diff_check_failed")

    # Compute the exact staged tree SHA so Review and Verify can prove byte-for-byte continuity.
    tree_sha = git(path, "write-tree")
    if not valid_sha(tree_sha):
        reasons.append("invalid_tree_sha")

    # Check whether staged tree differs from base (either via commits on HEAD or staged index changes).
    base_tree = git(path, "rev-parse", f"{base_sha}^{{tree}}")
    if tree_sha == base_tree:
        reasons.append("no_changes_from_base")

    all_changed = [
        line for line in git(path, "diff", "--name-only", base_sha, tree_sha, "--", check=False).splitlines()
        if line.strip()
    ] or staged
    state_home: Path | None = None
    state_cfg: dict[str, Any] = {}
    if state_dir:
        state_home = ensure_safe_path(Path(state_dir).expanduser())
        loaded_cfg = read_json(state_home / "config.json", default={})
        if isinstance(loaded_cfg, dict):
            state_cfg = loaded_cfg
        prev_state = read_json(state_home / "state.json", default={})
        if isinstance(prev_state, dict):
            prev_rec = (prev_state.get("issues") or {}).get(str(issue_number)) or {}
            if not previous_tree_sha:
                prev_cand = prev_rec.get("candidate")
                if isinstance(prev_cand, dict) and valid_sha(prev_cand.get("tree_sha")):
                    previous_tree_sha = prev_cand["tree_sha"]
            if not work_type and isinstance(prev_rec.get("work_type"), str):
                work_type = prev_rec["work_type"]
            if verify_skill_maintain is None and "verify_skill_maintain" in prev_rec:
                verify_skill_maintain = bool(prev_rec.get("verify_skill_maintain"))

    is_vs_maintain = bool(verify_skill_maintain) and work_type == TYPE_TESTCASE
    if work_type in (TYPE_CATALOG, TYPE_TESTCASE):
        reasons.extend(
            validate_work_type_paths(
                path,
                work_type,
                base_sha,
                playwright_root=str(state_cfg.get("playwright_root") or ""),
                playwright_test_dir=str(state_cfg.get("playwright_test_dir") or DEFAULT_TEST_DIR),
                verify_skill_maintain=is_vs_maintain,
            )
        )
    if work_type == TYPE_TESTCASE and str(state_cfg.get("test_publish") or "") == "deny":
        reasons.append("testcase_publish_denied")
    if work_type == TYPE_CATALOG:
        scan_mode = str(state_cfg.get("scan_publish") or "")
        if scan_mode == "deny":
            reasons.append("catalog_publish_denied")
        elif state_cfg.get("scope") and not {"empty_staged_diff", "catalog_disallowed_paths"}.intersection(reasons):
            # Fail fast on an invalid catalog before Review/Verify spend tokens on it.
            try:
                cat_res = validate_catalog(
                    path,
                    repository=repository,
                    branch=branch,
                    scope=str(state_cfg["scope"]),
                    mode=scan_mode if scan_mode in ("allow", "split") else "split",
                    expected_base=base_sha,
                )
            except Exception as exc:  # noqa: BLE001 - surface any validation failure as a rejection reason
                reasons.append(f"invalid_feature_catalog:{exc}")
            else:
                if not cat_res.get("ok"):
                    reasons.append("invalid_feature_catalog:" + "; ".join(str(e) for e in (cat_res.get("errors") or ())))

    rework_files: list[str] = []
    if valid_sha(previous_tree_sha) and valid_sha(tree_sha) and previous_tree_sha != tree_sha:
        rework_files = [
            line for line in git(path, "diff", "--name-only", previous_tree_sha, tree_sha, "--", check=False).splitlines()
            if line.strip()
        ]

    if cache_dir:
        resolved_cache = ensure_safe_path(Path(cache_dir).expanduser())
    elif state_home is not None:
        resolved_cache = ensure_safe_path(state_home / "dev-check-cache")
    else:
        resolved_cache = None
    checks_spec = try_load_checks_spec(state_home) if state_home is not None else try_load_checks_spec(path / ".otw")
    managed_spec = checks_spec if state_home is not None else None
    rework_scoped = False
    spec_digest = ""

    explicit_commands = [str(c).strip() for c in (commands or ()) if str(c).strip()]
    cfg_verify_cmds = [str(c).strip() for c in (state_cfg.get("verify_commands") or ()) if str(c).strip()]
    use_docker = bool(checks_spec is not None and checks_spec.get("executor") == "docker")
    docker_cmds: list[str | list[str]] = []
    resolved_commands: list[str] = []
    if checks_spec is not None and (use_docker or managed_spec is not None or not explicit_commands):
        spec_digest = stable_digest(checks_spec)
        raw_full = select_raw_commands_for_paths(checks_spec, all_changed)
        full_for_cand = [command_to_shell(c) for c in raw_full]
        selected_raw = raw_full
        if (
            rework_files
            and valid_sha(previous_tree_sha)
            and has_dev_full_pass(resolved_cache, previous_tree_sha, spec_digest)
            and all(
                _SAFE_REWORK_PATH_RE.fullmatch(p)
                and ".." not in p.split("/")
                and (path / p).is_file()
                and not _SENSITIVE_REWORK_PATH_RE.search(p)
                for p in rework_files
            )
        ):
            raw_rework = select_raw_commands_for_paths(checks_spec, rework_files)
            if raw_rework and len(raw_rework) < len(full_for_cand):
                selected_raw = raw_rework
                rework_scoped = True
        if not selected_raw:
            selected_raw = list(explicit_commands) or list(cfg_verify_cmds)
        docker_cmds = selected_raw
        resolved_commands = [command_to_shell(c) for c in selected_raw]
    elif explicit_commands:
        resolved_commands = list(explicit_commands)
    elif cfg_verify_cmds:
        resolved_commands = cfg_verify_cmds
    elif auto_check:
        resolved_commands = discover_project_checks(path)

    if not spec_digest and resolved_commands:
        spec_digest = stable_digest(resolved_commands)

    if is_vs_maintain:
        if not reasons:
            vs_cmd = f'"{sys.executable}" "{Path(__file__).resolve().parent / "verify_skill.py"}" validate --repo-dir "{path}" --strict'
            t0 = time.monotonic()
            vs_proc = subprocess.run(
                [
                    sys.executable,
                    str(Path(__file__).resolve().parent / "verify_skill.py"),
                    "validate",
                    "--repo-dir",
                    str(path),
                    "--strict",
                ],
                cwd=str(path),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
            )
            command_results = [{
                "command": vs_cmd,
                "returncode": vs_proc.returncode,
                "ok": vs_proc.returncode == 0,
                "reused": False,
                "seconds": round(time.monotonic() - t0, 3),
                "stdout_tail": (vs_proc.stdout or "")[-2000:],
                "stderr_tail": (vs_proc.stderr or "")[-2000:],
            }]
        else:
            command_results = []
    elif use_docker and checks_spec is not None:
        command_results = (
            run_docker_checks(path, tree_sha, checks_spec["image"], docker_cmds)
            if (docker_cmds and not reasons)
            else []
        )
    else:
        command_results = execute_check_commands(
            path,
            resolved_commands,
            tree_sha=tree_sha if not reasons else None,
            cache_dir=resolved_cache,
            timeout=600,
            parallel=parallel,
            include_tails=True,
        )
    for row in command_results:
        if not row["ok"]:
            reasons.append(f"command_failed:{row['command']}")

    if not reasons and resolved_cache is not None and spec_digest and not rework_scoped:
        record_dev_full_pass(resolved_cache, tree_sha, spec_digest)

    candidate = {
        "ticket": ticket,
        "issue_number": issue_number,
        "repository": repository,
        "branch": branch,
        "base_sha": base_sha,
        "head_sha": head,
        "tree_sha": tree_sha,
        "staged_files": all_changed,
        "recorded_at": format_utc(datetime.now(timezone.utc)),
    }
    if work_type:
        candidate["work_type"] = work_type
    if is_vs_maintain:
        candidate["verify_skill_maintain"] = True
    if rework_files:
        candidate["rework_files"] = rework_files
    report = {
        "ok": not reasons,
        "reasons": reasons,
        "candidate": candidate,
        "diff_check_output": (diff_check.stdout or diff_check.stderr or "").strip(),
        "commands": command_results,
    }
    if rework_scoped:
        report["rework_scoped"] = True
    if not reasons and state_home is not None and issue_number and (state_home / "state.json").is_file():
        try:
            with state_lock(state_home):
                live_rt = load_runtime_state(state_home, str(state_cfg.get("scope") or ""))
                live_rec = (live_rt.get("issues") or {}).get(str(issue_number))
                if isinstance(live_rec, dict):
                    aw = live_rec.get("active_worker")
                    if not isinstance(aw, dict) or not aw.get("ticket") or aw.get("ticket") == ticket:
                        live_rec["candidate"] = candidate
                        save_runtime_state(state_home, live_rt)
        except Exception:
            pass
    if evidence_dir is not None:
        ev_dir = ensure_safe_path(Path(evidence_dir).expanduser())
        # Enforce evidence directory lies outside the repository worktree.
        if ev_dir.resolve().is_relative_to(path):
            raise ValueError("Evidence directory must be outside the git worktree")
        ev_dir.mkdir(parents=True, exist_ok=True)
        write_json(ev_dir / f"dev-checks-issue-{issue_number}.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify and freeze a Dev candidate tree.")
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--ticket", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--state-dir", help="Optional OTW state-dir to pick up refreshed workspace base_sha")
    parser.add_argument("--work-type", choices=(TYPE_CATALOG, TYPE_TESTCASE), default=None)
    parser.add_argument("--verify-skill-maintain", action="store_true", default=None,
                        help="Validate candidate as an `.otw/verify/` (or `.mtw/verify/`) verification-skill maintenance PR")
    parser.add_argument("--evidence-dir")
    parser.add_argument("--check", action="append", default=[], help="Shell verification command (repeatable)")
    parser.add_argument("--auto-check", action="store_true", help="Auto-discover fast project checks when --check is omitted")
    parser.add_argument("--serial", action="store_true", help="Disable parallel execution of independent check commands")
    args = parser.parse_args(argv)
    effective_base = args.base
    cache_dir: Path | None = None
    prev_tree: str | None = None
    if args.state_dir:
        state_home = Path(args.state_dir).expanduser().resolve()
        cache_dir = state_home / "dev-check-cache"
        rt = read_json(state_home / "state.json", default={}) or {}
        issue_rec = ((rt.get("issues") or {}).get(str(args.issue)) or {})
        ws = issue_rec.get("workspace") or {}
        if valid_sha(ws.get("base_sha")):
            effective_base = ws["base_sha"]
        prev_cand = issue_rec.get("candidate") or {}
        if valid_sha(prev_cand.get("tree_sha")):
            prev_tree = prev_cand["tree_sha"]
    report = run_dev_checks(
        args.worktree,
        repository=args.repository,
        branch=args.branch,
        issue_number=args.issue,
        ticket=args.ticket,
        base_sha=effective_base,
        evidence_dir=args.evidence_dir,
        commands=args.check,
        auto_check=args.auto_check,
        parallel=not args.serial,
        cache_dir=cache_dir,
        previous_tree_sha=prev_tree,
        state_dir=args.state_dir,
        work_type=args.work_type,
        verify_skill_maintain=args.verify_skill_maintain,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
