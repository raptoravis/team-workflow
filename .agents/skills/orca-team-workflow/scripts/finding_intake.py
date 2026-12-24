"""Unified, duplicate-checked GitHub issue creation entry point honoring work-window / drain gates."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import (
    KIND_TO_TYPE_LABEL,
    TYPE_QA_SESSION,
    normalize_issue_kind,
    SOURCE_ISSUEBOT,
    SOURCE_QABOT,
    SOURCE_TESTBOT,
    SOURCE_VERIFYBOT,
    STAGE_TODO,
    encode_meta_comment,
    format_issue_title,
    issue_matches_scope,
)
from github_api import GitHubClient
from state_store import load_config, read_json


SOURCE_MAP = {
    "issuebot": SOURCE_ISSUEBOT,
    "qabot": SOURCE_QABOT,
    "testbot": SOURCE_TESTBOT,
    "verifybot": SOURCE_VERIFYBOT,
}


def _normalize_for_dedupe(title: str) -> str:
    stripped = re.sub(r"^otw:\[[a-z]+\]\s*", "", (title or "").strip(), flags=re.IGNORECASE)
    return re.sub(r"[\W_]+", "", stripped.casefold())


def intake_allowed(home: Path, *, now: datetime | None = None) -> tuple[bool, str | None]:
    """Check work-window.json to guarantee zero new exploration/issues once draining or paused."""
    from contracts import parse_utc, work_schedule_state

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    ww = read_json(Path(home) / "work-window.json", default={}) or {}
    window = ww.get("window")
    if isinstance(window, dict):
        state = window.get("state")
        mode = window.get("mode")
        if state == "paused":
            return False, f"work_window_paused:{mode}"
        if mode == "drain" and state == "armed":
            return False, "work_window_draining"
        pause_at_raw = window.get("pause_at")
        if pause_at_raw:
            try:
                if now_utc >= parse_utc(pause_at_raw):
                    return False, "work_window_expired"
            except ValueError:
                return False, "invalid_work_window"
    schedule = ww.get("schedule")
    if isinstance(schedule, dict) and schedule.get("enabled"):
        sched_state = work_schedule_state(schedule, now=now_utc)
        if not sched_state["in_window"] and not (isinstance(window, dict) and window.get("state") == "armed" and window.get("mode") in ("run_for", "pause_at")):
            return False, "outside_work_schedule"
    return True, None


def create_finding_issue(
    home: Path,
    *,
    kind: str,
    title: str,
    body: str,
    source: str,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
    bypass_window_for_followup: bool = False,
) -> dict[str, Any]:
    if source not in SOURCE_MAP:
        raise ValueError(f"Unsupported intake source: {source!r}")
    config = load_config(home)
    if not bypass_window_for_followup:
        allowed, reason = intake_allowed(home, now=now)
        if not allowed:
            return {"created": False, "blocked": True, "reason": reason}

    norm_kind = normalize_issue_kind(kind)
    target_type_label = KIND_TO_TYPE_LABEL[norm_kind]
    formatted_title = format_issue_title(kind, title)
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])

    # Full duplicate scan across open issues matching this suite's scope.
    existing = gh.list_issues(state="open", limit=1000)
    target_key = _normalize_for_dedupe(formatted_title)
    for row in existing:
        if not issue_matches_scope(row, config.get("scope")):
            continue
        row_labels = set(row.get("label_names") or ())
        if norm_kind != "qa" and TYPE_QA_SESSION in row_labels:
            continue
        if norm_kind in ("testcase", "catalog") and target_type_label not in row_labels:
            continue
        if _normalize_for_dedupe(row.get("title", "")) == target_key:
            return {
                "created": False,
                "duplicate": True,
                "issue_number": row["number"],
                "title": row["title"],
                "url": row.get("url"),
            }

    labels = [
        target_type_label,
        SOURCE_MAP[source],
        STAGE_TODO,
        "otw:attempt:0",
    ]
    meta_footer = "\n\n" + encode_meta_comment({"scope": config["scope"], "source": source, "kind": normalize_issue_kind(kind)})
    created = gh.create_issue(title=formatted_title, body=(body or "").rstrip() + meta_footer, labels=labels)
    return {
        "created": True,
        "duplicate": False,
        "issue_number": created["number"],
        "title": created["title"],
        "url": created.get("url"),
        "labels": created.get("label_names", labels),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create a deduplicated OTW GitHub issue.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--check-window", action="store_true", help="Precheck whether work window allows new intake")
    parser.add_argument(
        "--kind",
        choices=("bug", "feature", "opt", "refactor", "testcase", "test", "catalog", "qa"),
        help="'refactor' -> 'opt' and 'test' -> 'testcase' are normalized aliases",
    )
    parser.add_argument("--source", choices=tuple(SOURCE_MAP.keys()))
    parser.add_argument("--title")
    parser.add_argument("--body")
    parser.add_argument("--body-stdin", action="store_true")
    args = parser.parse_args(argv)
    home = Path(args.state_dir).expanduser().resolve()
    if args.check_window:
        allowed, reason = intake_allowed(home)
        print(json.dumps({"allowed": allowed, "reason": reason}, ensure_ascii=False))
        return 0 if allowed else 1
    if not args.kind or not args.source or not args.title:
        parser.error("--kind, --source, and --title are required unless --check-window is specified")
    body = sys.stdin.read() if args.body_stdin else (args.body or "")
    res = create_finding_issue(
        home,
        kind=args.kind,
        title=args.title,
        body=body,
        source=args.source,
    )
    if res.get("created"):
        try:
            from dispatcher import wake_dispatch

            wake_dispatch(home, delay_seconds=0.5, background=True)
        except Exception:
            pass
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if (res.get("created") or res.get("duplicate")) else 2


if __name__ == "__main__":
    raise SystemExit(main())
