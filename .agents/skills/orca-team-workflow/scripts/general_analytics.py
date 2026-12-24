"""Deep diagnostics & analytics helpers for OTW General reports (patrol history, quality patterns, commits, release matrix, efficiency)."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any

from contracts import (
    DEFAULT_CONCURRENCY,
    LABEL_NEED_HUMAN,
    PARALLEL_ROLES,
    SOURCE_CI,
    SOURCE_ISSUEBOT,
    SOURCE_QABOT,
    SOURCE_TESTBOT,
    SOURCE_VERIFYBOT,
    STAGE_CI,
    STAGE_DELIVER,
    STAGE_VERIFY_1,
    STAGE_VERIFY_2,
    format_utc,
    parse_utc,
    valid_sha,
)
from model_trial import summarize_trial
from publisher_check import git
from state_store import ensure_safe_path, read_json, write_json

ISSUE_REF_RE = re.compile(r"(?<![A-Za-z0-9_])#(\d+)\b")
TITLE_PREFIX_RE = re.compile(r"^otw:\[[a-z]+\]\s*", re.IGNORECASE)


def _is_ancestor(repo: Path, anc: str | None, desc: str | None) -> bool:
    if not valid_sha(anc) or not valid_sha(desc):
        return False
    if anc == desc:
        return True
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", str(anc), str(desc)],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    return proc.returncode == 0


# --- 1. Patrol intervention lifecycle & stuck-worker diagnostics ---

def evaluate_patrol_interventions(
    home: Path,
    *,
    managed_open: list[dict[str, Any]],
    runtime_issues: dict[str, Any],
    now_utc: datetime,
    record: bool = False,
) -> dict[str, Any]:
    """Track need-human intervention lifecycle (waiting_human -> resumed -> run_completed/run_failed -> done)."""
    history_path = ensure_safe_path(Path(home) / "general-records" / "general-history.json")
    doc = read_json(history_path, default={"version": 1, "interventions": {}})
    if not isinstance(doc, dict) or not isinstance(doc.get("interventions"), dict):
        doc = {"version": 1, "interventions": {}}
    interventions: dict[str, dict[str, Any]] = {
        str(k): dict(v) for k, v in doc["interventions"].items() if isinstance(v, dict)
    }

    open_map = {int(i["number"]): i for i in managed_open}
    now_str = format_utc(now_utc)
    stale_active_2h: list[dict[str, Any]] = []
    high_rework: list[dict[str, Any]] = []

    for num, issue in open_map.items():
        num_str = str(num)
        lbls = set(issue.get("label_names") or ())
        entry = runtime_issues.get(num_str) if isinstance(runtime_issues.get(num_str), dict) else {}
        aw = entry.get("active_worker")
        if isinstance(aw, dict) and aw.get("started_at"):
            try:
                age_sec = (now_utc - parse_utc(aw["started_at"])).total_seconds()
                if age_sec > 7200:
                    stale_active_2h.append({
                        "number": num,
                        "role": aw.get("role"),
                        "started_at": aw.get("started_at"),
                        "elapsed_minutes": round(age_sec / 60, 1),
                    })
            except ValueError:
                pass

        for lbl in lbls:
            if lbl.startswith("otw:attempt:"):
                tail = lbl.split(":")[-1]
                if tail.isdigit() and int(tail) >= 2:
                    high_rework.append({"number": num, "title": issue.get("title", ""), "attempts": int(tail)})

        if LABEL_NEED_HUMAN in lbls:
            prev = interventions.get(num_str) or {}
            interventions[num_str] = {
                "issue": num,
                "title": issue.get("title", ""),
                "state": "waiting_human",
                "reason": entry.get("last_human_reason") or prev.get("reason") or "need_human",
                "first_seen_at": prev.get("first_seen_at") or now_str,
                "updated_at": now_str,
            }
        elif num_str in interventions and interventions[num_str].get("state") != "done":
            prev = interventions[num_str]
            stage = entry.get("stage") or ""
            last_out = entry.get("last_outcome") or ""
            if stage in (STAGE_VERIFY_1, STAGE_DELIVER, STAGE_CI, STAGE_VERIFY_2):
                new_state = "run_completed"
            elif last_out in ("fail", "reject"):
                new_state = "run_failed"
            else:
                new_state = "resumed"
            prev["state"] = new_state
            prev["updated_at"] = now_str

    for num_str, rec in list(interventions.items()):
        num = int(num_str)
        if num not in open_map and rec.get("state") != "done":
            rec["state"] = "done"
            rec["resolved_at"] = now_str
            rec["updated_at"] = now_str

    if record:
        write_json(history_path, {"version": 1, "updated_at": now_str, "interventions": interventions})

    by_state: dict[str, int] = {}
    for rec in interventions.values():
        st = str(rec.get("state") or "unknown")
        by_state[st] = by_state.get(st, 0) + 1

    return {
        "interventions": interventions,
        "interventions_by_state": by_state,
        "stale_active_2h": stale_active_2h,
        "high_rework": high_rework,
    }


# --- 2. Daily / Weekly defect source breakdown & controlled product summary ---

def classify_bug_sources(issues: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"qabot": 0, "testbot": 0, "verifybot": 0, "ci": 0, "issuebot": 0, "other": 0}
    for issue in issues:
        lbls = set(issue.get("label_names") or ())
        if SOURCE_QABOT in lbls:
            counts["qabot"] += 1
        elif SOURCE_TESTBOT in lbls:
            counts["testbot"] += 1
        elif SOURCE_VERIFYBOT in lbls:
            counts["verifybot"] += 1
        elif SOURCE_CI in lbls:
            counts["ci"] += 1
        elif SOURCE_ISSUEBOT in lbls:
            counts["issuebot"] += 1
        else:
            counts["other"] += 1
    return counts


def parse_product_summary_json(raw_text: str) -> dict[str, Any]:
    """Validate controlled JSON product digest supplied via --product-stdin."""
    doc = json.loads(raw_text)
    if not isinstance(doc, dict):
        raise ValueError("Product summary must be a JSON object")
    allowed = {"headline", "highlights", "risks", "next_focus"}
    unknown = set(doc) - allowed
    if unknown:
        raise ValueError(f"Unsupported product summary field(s): {sorted(unknown)}")
    out: dict[str, Any] = {}
    if "headline" in doc:
        if not isinstance(doc["headline"], str) or len(doc["headline"]) > 300:
            raise ValueError("headline must be a string <= 300 chars")
        out["headline"] = doc["headline"].strip()
    for list_key in ("highlights", "risks", "next_focus"):
        if list_key in doc:
            val = doc[list_key]
            if not isinstance(val, list) or len(val) > 12 or not all(isinstance(x, str) and len(x) <= 300 for x in val):
                raise ValueError(f"{list_key} must be a list of <= 12 strings (<= 300 chars each)")
            out[list_key] = [x.strip() for x in val if x.strip()]
    return out


# --- 3. Quality recurring bug clustering & Git-ancestry QA coverage ---

def _bigrams(title: str) -> set[str]:
    cleaned = TITLE_PREFIX_RE.sub("", (title or "").strip()).casefold()
    cleaned = re.sub(r"\[[^\]]+\]", " ", cleaned)
    compact = re.sub(r"[\W_]+", "", cleaned)
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def cluster_bug_patterns(
    bugs: list[dict[str, Any]],
    runtime_issues: dict[str, Any],
    *,
    similarity_threshold: float = 0.38,
) -> dict[str, Any]:
    """Group recurring bugs by title bigram Jaccard similarity and identify multi-bug hotspot files."""
    grams = [(b, _bigrams(str(b.get("title") or ""))) for b in bugs]
    visited: set[int] = set()
    clusters: list[dict[str, Any]] = []

    for idx, (bug, g1) in enumerate(grams):
        if idx in visited or not g1:
            continue
        group = [bug]
        for jdx in range(idx + 1, len(grams)):
            if jdx in visited:
                continue
            other, g2 = grams[jdx]
            if not g2:
                continue
            union = len(g1 | g2)
            sim = (len(g1 & g2) / union) if union else 0.0
            if sim >= similarity_threshold:
                visited.add(jdx)
                group.append(other)
        if len(group) >= 2:
            visited.add(idx)
            clusters.append({
                "representative": group[0].get("title", ""),
                "count": len(group),
                "issues": [{"number": x["number"], "title": x.get("title", ""), "state": x.get("state")} for x in group[:10]],
            })
    clusters.sort(key=lambda c: (-c["count"], c["issues"][0]["number"]))

    file_to_issues: dict[str, set[int]] = {}
    bug_nums = {int(b["number"]) for b in bugs}
    for num_str, rec in (runtime_issues or {}).items():
        if not num_str.isdigit() or int(num_str) not in bug_nums or not isinstance(rec, dict):
            continue
        for fpath in ((rec.get("candidate") or {}).get("staged_files") or ()):
            if isinstance(fpath, str) and fpath:
                file_to_issues.setdefault(fpath, set()).add(int(num_str))
    hotspots = [
        {"file": fpath, "bug_count": len(nums), "issues": sorted(nums)}
        for fpath, nums in file_to_issues.items()
        if len(nums) >= 2
    ]
    hotspots.sort(key=lambda h: (-h["bug_count"], h["file"]))
    return {"recurring_clusters": clusters[:15], "hotspot_files": hotspots[:20]}


def audit_qa_git_coverage(
    repo_dir: Path,
    features: list[dict[str, Any]],
    qa_sessions: list[dict[str, Any]],
    now_utc: datetime,
) -> dict[str, Any]:
    """Audit feature QA freshness (>30d stale or feature commit newer than tested SHA)."""
    sha_re = re.compile(r"\b([0-9a-f]{40})\b")
    closed_sessions = [s for s in qa_sessions if str(s.get("state") or "").upper() == "CLOSED"]
    stale_over_30d: list[dict[str, Any]] = []
    outdated_by_commit: list[str] = []

    for feat in features:
        fid = feat["id"]
        pat = re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(fid)}(?![A-Za-z0-9._-])")
        matching = [
            s
            for s in closed_sessions
            if pat.search(f"{s.get('title', '')}\n{str(s.get('body') or '')[:4000]}")
        ]
        if not matching:
            continue
        latest = max(
            matching,
            key=lambda s: str(s.get("closedAt") or s.get("updatedAt") or s.get("createdAt") or ""),
        )
        closed_raw = latest.get("closedAt") or latest.get("updatedAt")
        if isinstance(closed_raw, str) and closed_raw:
            try:
                age_days = (now_utc - parse_utc(closed_raw)).total_seconds() / 86400.0
                if age_days > 30.0:
                    stale_over_30d.append({"id": fid, "last_qa_issue": latest["number"], "days_since_qa": round(age_days, 1)})
            except ValueError:
                pass
        feat_commit = feat.get("commit")
        if valid_sha(feat_commit):
            m_sha = sha_re.search(str(latest.get("body") or ""))
            if m_sha and not _is_ancestor(repo_dir, feat_commit, m_sha.group(1)):
                outdated_by_commit.append(fid)

    return {
        "stale_over_30d": stale_over_30d,
        "outdated_by_commit": outdated_by_commit,
    }


# --- 4. External commits overlap correlation ---

def correlate_external_commits(
    repo_dir: Path,
    external_commits: list[dict[str, Any]],
    managed_open: list[dict[str, Any]],
    runtime_issues: dict[str, Any],
) -> list[dict[str, Any]]:
    open_nums = {int(i["number"]) for i in managed_open}
    staged_by_issue: dict[int, set[str]] = {}
    for num in open_nums:
        rec = runtime_issues.get(str(num))
        if isinstance(rec, dict):
            files = set(((rec.get("candidate") or {}).get("staged_files")) or ())
            if files:
                staged_by_issue[num] = files

    enriched: list[dict[str, Any]] = []
    for commit in external_commits:
        sha = commit["sha"]
        refs = sorted({int(m.group(1)) for m in ISSUE_REF_RE.finditer(commit.get("subject") or "") if int(m.group(1)) in open_nums})
        touched_raw = git(repo_dir, "show", "--pretty=format:", "--name-only", sha, check=False)
        touched = {line.strip() for line in touched_raw.splitlines() if line.strip()}
        overlaps = sorted(
            num for num, files in staged_by_issue.items() if bool(touched & files)
        )
        enriched.append({
            **commit,
            "referenced_open_issues": refs,
            "overlapping_open_issues": overlaps,
        })
    return enriched


# --- 5. Release environment receipt matrix ---

def build_release_matrix(
    home: Path,
    repo_dir: Path,
    runtime_issues: dict[str, Any],
) -> dict[str, Any]:
    receipts_doc = read_json(ensure_safe_path(Path(home) / "general-receipts.json"), default={})
    envs = receipts_doc.get("environments") if isinstance(receipts_doc, dict) else None
    if not isinstance(envs, dict) or not envs:
        return {"environments": {}, "issue_stages": []}

    env_shas = {
        str(name): str(info.get("sha"))
        for name, info in envs.items()
        if isinstance(info, dict) and valid_sha(info.get("sha"))
    }
    rows: list[dict[str, Any]] = []
    for num_str, entry in sorted((runtime_issues or {}).items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0):
        if not isinstance(entry, dict):
            continue
        merged = entry.get("merged")
        if not isinstance(merged, dict) or not valid_sha(merged.get("merge_sha")):
            continue
        m_sha = str(merged["merge_sha"])
        reached = {
            env_name: _is_ancestor(repo_dir, m_sha, env_sha)
            for env_name, env_sha in env_shas.items()
        }
        rows.append({
            "issue": int(num_str),
            "pr_number": merged.get("pr_number"),
            "merge_sha": m_sha,
            "environments": reached,
        })
    return {"environments": envs, "issue_stages": rows[-30:]}


# --- 6. 7-day time-weighted slot utilization & model efficiency ---

def compute_efficiency_analytics(
    home: Path,
    config: dict[str, Any],
    now_utc: datetime,
    *,
    offset: int = 0,
    page_size: int = 25,
) -> dict[str, Any]:
    metrics_path = ensure_safe_path(Path(home) / "worker-metrics.jsonl")
    window_start = now_utc - timedelta(days=7)
    window_seconds = 7 * 86400.0
    rows: list[dict[str, Any]] = []
    if metrics_path.is_file():
        for line in metrics_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            ts_raw = item.get("completed_at") or item.get("ts")
            if isinstance(ts_raw, str):
                try:
                    if parse_utc(ts_raw) < window_start:
                        continue
                except ValueError:
                    pass
            rows.append(item)

    concurrency_cfg = config.get("concurrency") or {}
    busy_by_role: dict[str, float] = {r: 0.0 for r in PARALLEL_ROLES}
    intervals_by_role: dict[str, list[tuple[datetime, int]]] = {r: [] for r in PARALLEL_ROLES}
    by_model: dict[str, list[dict[str, Any]]] = {}

    for row in rows:
        role = str(row.get("role") or "unknown")
        sec = float(row["seconds"]) if isinstance(row.get("seconds"), (int, float)) and row["seconds"] >= 0 else 0.0
        if role in busy_by_role:
            busy_by_role[role] += min(sec, window_seconds)
        s_raw = row.get("started_at")
        e_raw = row.get("completed_at")
        if role in intervals_by_role and isinstance(s_raw, str) and isinstance(e_raw, str):
            try:
                s_dt = max(window_start, parse_utc(s_raw))
                e_dt = min(now_utc, parse_utc(e_raw))
                if e_dt > s_dt:
                    intervals_by_role[role].append((s_dt, 1))
                    intervals_by_role[role].append((e_dt, -1))
            except ValueError:
                pass
        m_key = f"{role}:{row.get('agent') or 'default'}/{row.get('model') or 'default'}@{row.get('effort') or 'default'}"
        by_model.setdefault(m_key, []).append(row)

    utilization_by_role: dict[str, dict[str, Any]] = {}
    for role in PARALLEL_ROLES:
        slots = max(1, int(concurrency_cfg.get(role, DEFAULT_CONCURRENCY)))
        capacity_sec = slots * window_seconds
        util_pct = round(min(100.0, (busy_by_role[role] / capacity_sec) * 100.0), 2)
        cur = 0
        peak = 0
        for _, delta in sorted(intervals_by_role[role], key=lambda ev: (ev[0], ev[1])):
            cur += delta
            if cur > peak:
                peak = cur
        utilization_by_role[role] = {
            "configured_slots": slots,
            "busy_seconds_7d": round(busy_by_role[role], 1),
            "utilization_pct": util_pct,
            "peak_concurrency": peak,
        }

    model_stats: dict[str, dict[str, Any]] = {}
    recommendations: list[str] = []
    failure_outcomes = {"fail", "reject", "unrecognized_result", "lost_unverifiable", "infra_retry"}
    for m_key, group in sorted(by_model.items()):
        secs = [float(g["seconds"]) for g in group if isinstance(g.get("seconds"), (int, float))]
        fails = sum(1 for g in group if str(g.get("outcome") or "") in failure_outcomes)
        quotas = sum(1 for g in group if g.get("quota_interrupted") or g.get("outcome") == "quota_retry")
        fail_rate = round(fails / len(group), 3) if group else 0.0
        model_stats[m_key] = {
            "runs": len(group),
            "median_seconds": round(median(secs), 1) if secs else None,
            "failure_rate": fail_rate,
            "quota_interruptions": quotas,
        }
        if quotas >= 2:
            recommendations.append(f"{m_key}: 近 7 天发生 {quotas} 次配额中断，建议检查配额或用 wizard.py --switch-engine/--models 分流。")
        if len(group) >= 4 and fail_rate >= 0.5:
            recommendations.append(f"{m_key}: 失败/驳回率较高 ({fail_rate:.0%})，建议提升推理档位 (--efforts) 或切换至 quality 分层。")

    trial_report = None
    trial_policy = config.get("model_trial")
    trial_dir = ensure_safe_path(Path(home) / "trial-results")
    if isinstance(trial_policy, dict) and trial_dir.is_dir():
        try:
            t_rows = [read_json(p) for p in sorted(trial_dir.glob("*.json"))]
            trial_report = summarize_trial(trial_policy, [r for r in t_rows if isinstance(r, dict)])
        except Exception:
            trial_report = None

    safe_offset = max(0, int(offset))
    recent_slice = list(reversed(rows))[safe_offset : safe_offset + page_size]
    return {
        "window_days": 7,
        "total_runs_7d": len(rows),
        "slot_utilization": utilization_by_role,
        "models_7d": model_stats,
        "recommendations": recommendations,
        "model_trial": trial_report,
        "pagination": {
            "offset": safe_offset,
            "limit": page_size,
            "has_more": (safe_offset + page_size) < len(rows),
        },
        "recent_runs": recent_slice,
    }
