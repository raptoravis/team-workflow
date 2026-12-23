"""Read-only General reporting & diagnostics: overview, patrol, daily, weekly, quality, commits, release, efficiency, and single-issue lookup."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from contracts import (
    CATALOG_INDEX_PATH,
    LABEL_NEED_HUMAN,
    TYPE_BUG,
    TYPE_FEATURE,
    TYPE_OPTIMIZATION,
    TYPE_QA_SESSION,
    format_utc,
    issue_matches_scope,
    parse_utc,
)
from feishu_notify import send_notification
from github_api import GitHubClient
from health import check_health
from orca_cli import OrcaClient
from publisher_check import git
from session_cache import api_session, parallel_reads
from state_store import load_config, load_ledger, load_runtime_state, read_json


# Watchdog runs every 10 minutes; its heartbeat is considered recent for 3 missed runs (30 minutes).
WATCHDOG_HEARTBEAT_MAX_AGE_SECONDS = 1800


def _watchdog_is_active(home: Path, orca: OrcaClient, now: datetime | None = None) -> bool:
    """True when a recorded, live, enabled Watchdog automation has also produced a *recent* heartbeat.

    Patrol may only delegate rule/heartbeat checks to Watchdog when Watchdog is demonstrably running; an enabled but
    silent (crashed / never-triggered) Watchdog must not leave those checks uncovered.
    """
    ledger = load_ledger(home)
    wd_id = (ledger.get("automations") or {}).get("watchdog")
    if not isinstance(wd_id, str) or not wd_id.strip():
        return False
    try:
        automations = orca.automations_list()
    except Exception:
        return False
    live = next((a for a in automations if isinstance(a, dict) and a.get("id") == wd_id), None)
    if not live:
        return False
    if not bool(live.get("enabled", live.get("status") != "paused")):
        return False
    try:
        hb = (load_runtime_state(home).get("heartbeats") or {}).get("watchdog")
        hb_dt = parse_utc(hb)
    except (ValueError, TypeError, OSError):
        return False
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age = (now_utc - hb_dt).total_seconds()
    return 0 <= age <= WATCHDOG_HEARTBEAT_MAX_AGE_SECONDS


def _in_range(ts: str | None, start: datetime, end: datetime) -> bool:
    if not ts:
        return False
    try:
        dt = parse_utc(ts)
        return start <= dt <= end
    except ValueError:
        return False


def _period_report(
    home: Path,
    *,
    label: str,
    start: datetime,
    end: datetime,
    gh: GitHubClient,
    config: dict[str, Any],
    notify: bool = False,
    orca: OrcaClient | None = None,
) -> dict[str, Any]:
    all_issues = gh.list_issues(state="all", limit=1000)
    managed = [
        i for i in all_issues
        if any(l.startswith("otw:type:") for l in (i.get("label_names") or []))
        and issue_matches_scope(i, config.get("scope"))
    ]

    created = [i for i in managed if _in_range(i.get("createdAt"), start, end)]
    completed = [i for i in managed if i.get("state") == "CLOSED" and _in_range(i.get("closedAt"), start, end)]
    open_now = [i for i in managed if i.get("state") == "OPEN"]
    need_human = [i for i in open_now if LABEL_NEED_HUMAN in (i.get("label_names") or [])]

    by_kind = {"bug": [], "feature": [], "optimization": [], "qa": []}
    for i in completed:
        lbls = set(i.get("label_names") or [])
        item = {"number": i["number"], "title": i["title"], "url": i.get("url")}
        if TYPE_BUG in lbls:
            by_kind["bug"].append(item)
        elif TYPE_FEATURE in lbls:
            by_kind["feature"].append(item)
        elif TYPE_OPTIMIZATION in lbls:
            by_kind["optimization"].append(item)
        elif TYPE_QA_SESSION in lbls:
            by_kind["qa"].append(item)

    report = {
        "mode": label,
        "repository": config["repository"],
        "branch": config["branch"],
        "period": {"start": format_utc(start), "end": format_utc(end)},
        "summary": {
            "created_count": len(created),
            "completed_count": len(completed),
            "open_count": len(open_now),
            "need_human_count": len(need_human),
            "truncated": len(all_issues) >= 1000,
        },
        "completed_by_kind": by_kind,
        "need_human": [{"number": i["number"], "title": i["title"], "url": i.get("url")} for i in need_human],
    }

    if notify:
        lines = [
            f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
            f"**周期**：`{format_utc(start)}` ~ `{format_utc(end)}`",
            f"**新增**：{len(created)} ｜ **完成**：{len(completed)} ｜ **未结**：{len(open_now)} ｜ **待人工**：{len(need_human)}",
        ]
        for kind_name, rows in by_kind.items():
            if rows:
                lines.append(f"**{kind_name}** ({len(rows)}): " + "；".join(f"#{r['number']} {r['title']}" for r in rows[:8]))
        if need_human:
            lines.append("**需人工介入**: " + "；".join(f"#{i['number']} {i['title']}" for i in need_human[:8]))
        event_name = "general_daily" if label == "daily" else "general_weekly"
        report["notification"] = send_notification(
            home,
            event=event_name,
            lines=lines,
            dedupe_key=f"general:{label}:{format_utc(end)[:10]}",
            orca=orca,
        )
    return report


def run_general(
    home: Path,
    *,
    mode: str = "overview",
    issue_number: int | None = None,
    notify: bool = False,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    with api_session():
        return _run_general_in_session(
            home, mode=mode, issue_number=issue_number, notify=notify, gh=gh, orca=orca, now=now
        )


def _run_general_in_session(
    home: Path,
    *,
    mode: str = "overview",
    issue_number: int | None = None,
    notify: bool = False,
    gh: GitHubClient | None = None,
    orca: OrcaClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    gh = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    orca = orca or OrcaClient(cwd=config["repo_dir"])

    if issue_number is not None:
        issue = gh.get_issue(issue_number)
        return {
            "mode": "issue",
            "issue": issue,
            "runtime_record": (state.get("issues") or {}).get(str(issue_number)),
        }

    if mode == "overview":
        open_issues = gh.list_issues(state="open", limit=1000)
        managed = [
            i for i in open_issues
            if any(l.startswith("otw:type:") for l in (i.get("label_names") or []))
            and issue_matches_scope(i, config.get("scope"))
        ]
        by_stage: dict[str, int] = {}
        need_human = []
        for i in managed:
            lbls = i.get("label_names") or []
            if LABEL_NEED_HUMAN in lbls:
                need_human.append(i["number"])
            stages = [l for l in lbls if l.startswith("otw:stage:")]
            key = stages[0] if len(stages) == 1 else ("conflict" if len(stages) > 1 else "unassigned")
            by_stage[key] = by_stage.get(key, 0) + 1
        return {
            "mode": "overview",
            "repository": config["repository"],
            "branch": config["branch"],
            "open_managed_count": len(managed),
            "by_stage": by_stage,
            "need_human_issues": need_human,
            "active_workers": [
                {"issue": int(k), **v["active_worker"]}
                for k, v in (state.get("issues") or {}).items()
                if isinstance(v.get("active_worker"), dict)
            ],
            "merge_slot": state.get("merge_slot"),
        }

    if mode == "patrol":
        watchdog_active = _watchdog_is_active(home, orca, now_utc)
        fetched = parallel_reads({
            "health": lambda: check_health(home, orca=orca, gh=gh, now=now_utc, check_rules=not watchdog_active),
            "open_issues": lambda: gh.list_issues(state="open", limit=1000),
        })
        h = fetched["health"]
        open_issues = fetched["open_issues"]
        stale_48h = []
        need_human = []
        for i in open_issues:
            lbls = i.get("label_names") or []
            if not any(l.startswith("otw:type:") for l in lbls) or not issue_matches_scope(i, config.get("scope")):
                continue
            if LABEL_NEED_HUMAN in lbls:
                need_human.append({"number": i["number"], "title": i["title"]})
            updated = i.get("updatedAt")
            if updated and (now_utc - parse_utc(updated)).total_seconds() > 48 * 3600:
                stale_48h.append({"number": i["number"], "title": i["title"], "updatedAt": updated})
        risks = list(h["blockers"]) + list(h["warnings"])
        if need_human:
            risks.append(f"need_human:{len(need_human)}")
        if stale_48h:
            risks.append(f"stale_48h:{len(stale_48h)}")
        delegated = h.get("rules_delegated_to") == "watchdog"
        out: dict[str, Any] = {
            "mode": "patrol",
            "health": h,
            "rules_delegated_to": h.get("rules_delegated_to"),
            "need_human": need_human,
            "stale_48h": stale_48h,
            "risks": risks,
        }
        if notify:
            if risks:
                lines = [
                    f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
                    f"**风险项** ({len(risks)})：" + ", ".join(risks[:10]),
                    f"**待人工工单**：{len(need_human)} ｜ **48h无活动**：{len(stale_48h)}",
                ]
                if delegated:
                    lines.append("**说明**：自动化规则失败与心跳巡检已由 Watchdog 负责，本卡片聚焦运行态与工单业务风险。")
                out["notification"] = send_notification(
                    home,
                    event="general_patrol",
                    lines=lines,
                    dedupe_key=f"general:patrol:{','.join(sorted(risks))[:80]}",
                    orca=orca,
                )
            else:
                out["notification"] = {"sent": False, "skipped": True, "reason": "quiet"}
        return out

    if mode == "daily":
        return _period_report(home, label="daily", start=now_utc - timedelta(days=1), end=now_utc, gh=gh, config=config, notify=notify, orca=orca)

    if mode == "weekly":
        return _period_report(home, label="weekly", start=now_utc - timedelta(days=7), end=now_utc, gh=gh, config=config, notify=notify, orca=orca)

    if mode == "quality":
        from feature_catalog import recommend_priority_targets

        repo = Path(config["repo_dir"]).resolve()
        catalog_path = repo / CATALOG_INDEX_PATH
        catalog_present = catalog_path.is_file()
        all_issues = gh.list_issues(state="all", limit=1000)
        scoped_all = [i for i in all_issues if issue_matches_scope(i, config.get("scope"))]
        qa_all = [i for i in scoped_all if TYPE_QA_SESSION in (i.get("label_names") or [])]
        qa_closed = [i for i in qa_all if i.get("state") == "CLOSED"]
        bugs = [i for i in scoped_all if TYPE_BUG in (i.get("label_names") or [])]
        out_quality: dict[str, Any] = {
            "mode": "quality",
            "catalog_present": catalog_present,
            "qa_sessions_completed": len(qa_closed),
            "total_bugs_tracked": len(bugs),
            "truncated": len(all_issues) >= 1000,
        }
        if catalog_present:
            try:
                rec = recommend_priority_targets(repo, qa_sessions=qa_all, scope=config.get("scope"))
                out_quality.update(rec)
            except Exception as exc:
                # No exception text/paths: it may embed local filesystem locations.
                out_quality["catalog_error"] = f"{type(exc).__name__}: catalog could not be read or is invalid"
        # The catalog is read from the local repo_dir checkout, which can lag the remote target branch.
        out_quality["catalog_source"] = "local_repo_checkout"
        out_quality["catalog_note"] = (
            "目录来自本地 repo_dir 检出，未必与目标分支最新提交同步；推荐结果可能滞后于远端。"
        )
        if catalog_present:
            try:
                out_quality["catalog_file_updated_at"] = format_utc(
                    datetime.fromtimestamp(catalog_path.stat().st_mtime, tz=timezone.utc)
                )
            except OSError:
                pass
        return out_quality

    if mode == "commits":
        repo = Path(config["repo_dir"]).resolve()
        log_out = git(repo, "log", "-n", "20", "--format=%H%x09%s%x09%cI", check=False)
        commits = []
        for line in log_out.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                commits.append({"sha": parts[0], "subject": parts[1], "committed_at": parts[2]})
        external = [c for c in commits if not c["subject"].startswith(("fix(otw):", "docs(otw):", "test(otw):"))]
        return {"mode": "commits", "recent_count": len(commits), "external_commits": external}

    if mode == "release":
        fetched = parallel_reads({
            "prs": lambda: gh.list_prs(base=config["branch"], state="all", limit=20),
            "runs": lambda: gh.list_workflow_runs(branch=config["branch"], limit=20),
        })
        prs = fetched["prs"]
        runs = fetched["runs"]
        return {"mode": "release", "recent_prs": prs[:10], "recent_workflow_runs": runs[:10]}

    if mode == "efficiency":
        issues_map = state.get("issues") or {}
        role_counts: dict[str, int] = {}
        active_count = 0
        for rec in issues_map.values():
            aw = rec.get("active_worker")
            if isinstance(aw, dict):
                active_count += 1
                role = aw.get("role", "unknown")
                role_counts[role] = role_counts.get(role, 0) + 1
        return {
            "mode": "efficiency",
            "tracked_issues": len(issues_map),
            "active_workers": active_count,
            "active_by_role": role_counts,
            "configured_concurrency": config.get("concurrency") or {},
            "temporary_limits": state.get("worker_limits") or {},
            "role_models": config.get("role_models") or {},
        }

    raise ValueError(f"Unknown general mode: {mode!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW read-only General reporting & diagnostics.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument(
        "--mode",
        choices=("overview", "patrol", "daily", "weekly", "quality", "commits", "release", "efficiency"),
        default="overview",
    )
    parser.add_argument("--issue", type=int)
    parser.add_argument("--notify", action="store_true")
    parser.add_argument(
        "--precheck",
        action="store_true",
        help="Zero-token precheck mode for patrol: exit 1 when healthy or already notified so LLM wakeup is skipped",
    )
    args = parser.parse_args(argv)
    res = run_general(
        Path(args.state_dir).expanduser().resolve(),
        mode=args.mode,
        issue_number=args.issue,
        notify=args.notify,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.precheck and args.mode == "patrol":
        has_blockers = bool((res.get("health") or {}).get("blockers"))
        return 0 if (has_blockers and not args.notify) else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
