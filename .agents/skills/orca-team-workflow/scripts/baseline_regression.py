"""Case-level & command-level baseline regression comparison, required-case guard, and deduplicated follow-up intake."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from checks import stable_digest
from contracts import (
    SOURCE_VERIFYBOT,
    STAGE_TODO,
    TYPE_BUG,
    encode_meta_comment,
    format_issue_title,
    issue_matches_scope,
    parse_meta_comments,
    valid_sha,
)
from github_api import GitHubClient
from state_store import ensure_safe_path, load_config, read_json

_REQUIRED_TEST_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:OTW_TEST|MTW_TEST)\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_FILE_EXT_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs")


def case_id_matches(a: str, b: str) -> bool:
    """Boundary-aware test identifier match (e.g. `test_login` matches `tests/a.py::test_login`, not `test_login_oauth`)."""
    ca = (a or "").strip()
    cb = (b or "").strip()
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    for short, long in ((ca, cb), (cb, ca)):
        if len(short) >= 4 and len(short) < len(long):
            pat = rf"(?:^|(?<=[:/.\s>(\[])){re.escape(short)}(?:$|(?=[:.\s>)\]]))"
            if re.search(pat, long):
                return True
    return False


def excused_case_covers(excused: str, failure_id: str) -> bool:
    """Strict allowlist check: an excused baseline case never blanket-excuses a whole test file or prefix."""
    ex = (excused or "").strip()
    fid = (failure_id or "").strip()
    if not ex or not fid:
        return False
    if ex == fid:
        return True
    # Only allow leaf test-name matching when `excused` is not a file path and is specific enough.
    if (
        len(ex) >= 6
        and "::" not in ex
        and "/" not in ex
        and "\\" not in ex
        and not ex.lower().endswith(_FILE_EXT_SUFFIXES)
        and len(ex) < len(fid)
    ):
        pat = rf"(?:^|(?<=[:.\s>(\[])){re.escape(ex)}(?:$|(?=[:.\s>)\]]))"
        return bool(re.search(pat, fid))
    return False


def extract_required_test_cases(issue: dict[str, Any] | None) -> set[str]:
    """Extract mandatory regression test identifiers (`OTW_TEST: <case>`) that must NEVER be excused as baseline failures."""
    if not isinstance(issue, dict):
        return set()
    body = str(issue.get("body") or "")
    cases: set[str] = set()
    for match in _REQUIRED_TEST_LINE_RE.finditer(body):
        for tok in re.split(r"[,，;；]+", match.group(1).strip()):
            cleaned = " ".join(tok.strip("`\"' ").split())
            if cleaned:
                cases.add(cleaned)
    return cases


def compare_baseline_report(
    report: dict[str, Any],
    *,
    allowed_bases: set[str],
    target_keys: list[str],
    ticket: str | None = None,
    required_cases: set[str] | None = None,
) -> tuple[bool, list[str], str | None]:
    """Validate structured baseline failure report: every target failure must match an identical failure on an allowed base."""
    if not isinstance(report, dict):
        return False, [], "invalid_baseline_report"
    if ticket and report.get("ticket") and report.get("ticket") != ticket:
        return False, [], "baseline_report_ticket_mismatch"
    valid_bases = {b for b in allowed_bases if valid_sha(b)}
    base_sha = report.get("base")
    if not isinstance(base_sha, str) or base_sha not in valid_bases:
        return False, [], "baseline_report_base_mismatch"

    base_failures = report.get("base_failures") if isinstance(report.get("base_failures"), dict) else report.get("baseline")
    targets = report.get("targets")
    if not isinstance(base_failures, dict) or not base_failures or not isinstance(targets, dict):
        return False, [], "missing_baseline_failures_or_targets"
    if set(targets) != set(target_keys):
        return False, [], "baseline_report_targets_mismatch"

    excused: set[str] = set()
    for t_key in target_keys:
        t_map = targets.get(t_key)
        if not isinstance(t_map, dict) or not t_map:
            return False, [], "empty_or_invalid_target_failure_map"
        for case_name, sig in t_map.items():
            if not isinstance(case_name, str) or not case_name.strip() or not isinstance(sig, str) or not sig.strip():
                return False, [], "invalid_failure_signature"
            if base_failures.get(case_name) != sig:
                return False, [], "new_or_changed_failure"
            excused.add(case_name)

    req = required_cases or set()
    if req and any(case_id_matches(r, c) for r in req for c in excused):
        return False, [], "required_case_excused_as_baseline"

    return True, sorted(excused), None


def load_baseline_report(path: str | Path) -> dict[str, Any]:
    safe = ensure_safe_path(Path(path).expanduser(), must_exist=True)
    doc = read_json(safe)
    if not isinstance(doc, dict):
        raise ValueError("Baseline report file must contain a JSON object")
    return doc


def baseline_signature(failures: list[str] | tuple[str, ...]) -> str:
    cleaned = sorted({str(f).strip() for f in failures if str(f).strip()})
    return stable_digest(cleaned)[:16]


def ensure_baseline_tracking_issue(
    home: Path,
    *,
    origin_issue: int,
    base_sha: str,
    checked_sha: str,
    failures: list[str],
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    """Find or create a single deduplicated open `otw:[bug] [基线回归]` issue for this failure signature."""
    config = load_config(home)
    scope = config["scope"]
    sig = baseline_signature(failures)
    gh_client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])

    open_issues = gh_client.list_issues(state="open", limit=500, include_body=False)
    verify_bugs = [
        row for row in open_issues
        if int(row.get("number", 0)) != int(origin_issue)
        and SOURCE_VERIFYBOT in (row.get("label_names") or ())
        and TYPE_BUG in (row.get("label_names") or ())
    ]
    if hasattr(gh_client, "hydrate_issue_bodies"):
        gh_client.hydrate_issue_bodies(verify_bugs, ignore_errors=True)
    else:
        for idx, row in enumerate(verify_bugs):
            if "body" not in row:
                verify_bugs[idx] = gh_client.get_issue(int(row["number"]))

    for row in verify_bugs:
        if not issue_matches_scope(row, scope):
            continue
        metas = parse_meta_comments([{"body": row.get("body") or ""}])
        if any(m.get("baseline_signature") == sig for m in metas):
            return {
                "created": False,
                "reused": True,
                "duplicate": True,
                "issue_number": row["number"],
                "title": row["title"],
                "url": row.get("url"),
                "baseline_signature": sig,
            }

    lead_item = failures[0][:48] if failures else "checks"
    suffix = f" 等 {len(failures)} 项" if len(failures) > 1 else ""
    title = format_issue_title("bug", f"[基线回归] 修复既有基线测试失败 ({lead_item}{suffix})")
    bullets = "\n".join(f"- OTW_TEST: `{item}`" for item in failures[:25])
    meta_comment = encode_meta_comment({
        "scope": scope,
        "source": "verifybot",
        "kind": "bug",
        "baseline_signature": sig,
        "origin_issue": int(origin_issue),
        "base_sha": base_sha,
    })
    body = (
        f"工单 #{origin_issue} 验收 (`{checked_sha}`) 期间核实以下失败项在基线 `{base_sha}` 上同样复现，"
        f"判定为既有上游/基线缺陷（非本单引入），纳入托管队列自动修复：\n\n"
        f"{bullets}\n\n"
        f"{meta_comment}"
    )
    created = gh_client.create_issue(
        title=title,
        body=body,
        labels=[TYPE_BUG, SOURCE_VERIFYBOT, STAGE_TODO, "otw:attempt:0"],
    )
    try:
        from dispatcher import wake_dispatch

        wake_dispatch(home, delay_seconds=0.5, background=True)
    except Exception:
        pass
    return {
        "created": True,
        "reused": False,
        "duplicate": False,
        "issue_number": created["number"],
        "title": created["title"],
        "url": created.get("url"),
        "baseline_signature": sig,
    }
