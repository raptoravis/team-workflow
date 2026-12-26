"""Bounded issue context for Dev and Review. Never echo raw Run output or other metadata."""
import argparse
import json
import os
import re
import sys

import multica_api as api
from issue_workspace import needs_english_slug, regression_pr, workspace_names
from native_contract import (
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_KEY,
    active_claim_run,
    needs_claim_history,
    parse_candidate,
    work_schedule_summary,
    work_window_summary,
)
from dispatch_runtime import _paths


_SECRET_SPAN_RE = re.compile(
    r"(?i)(authorization\s*:\s*\S+|bearer\s+\S+|cookie\s*:\s*[^\r\n;]+|"
    r"(?:password|passwd|pwd|api[_-]?key|access[_-]?token|refresh[_-]?token|secret|token)\s*[:=]\s*\S+|"
    r"://[^/\s:@]+:[^/\s@]+@)"
)


def preview(text, limit):
    # Comments and descriptions are untrusted. Redact full lines BEFORE truncating to `limit`
    # so boundary slicing can never cut through `://user:pass@` and leak partial secrets,
    # while preserving surrounding prose so issue titles/slugs are not wiped out.
    redacted_lines = [_SECRET_SPAN_RE.sub("[redacted]", line) for line in (text or "").splitlines()]
    return "\n".join(redacted_lines)[:limit]


def context(cli, args):
    iid = args.issue
    pair = api.parallel_reads({
        "issue": lambda: cli("issue", "get", iid),
        "active": lambda: cli("issue", "runs", iid, "--active"),
    })
    item = pair["issue"]
    meta = item.get("metadata") or {}
    claim = json.loads(meta["mtw_native_claim"])
    labels = {l["name"] for l in (item.get("labels") or []) if isinstance(l, dict) and l.get("name")}
    if (item["id"] != iid or item["workspace_id"] != args.workspace or item["project_id"] != args.project
            or meta.get("mtw_native_scope") != args.scope or item.get("assignee_id") != args.agent
            or args.agent != os.environ.get("MULTICA_AGENT_ID", args.agent)
            or claim.get("agent") != args.agent or claim.get("role") != args.role
            or not claim.get("ticket") or claim["ticket"] != meta["mtw_ticket"]
            or meta.get("mtw_consumed") == claim["ticket"] or item.get("blocked_count")
            or labels & {"mtw:need-human", "ai-fix"}
            or item.get("status") != ("in_progress" if args.role in ("dev", "testcase", "scan", "qa") else "in_review")):
        raise ValueError("Worker identity changed")
    history = cli("issue", "runs", iid) if needs_claim_history(claim, pair["active"]) else None
    run = active_claim_run(claim, pair["active"], history)
    if not run:
        raise ValueError("Worker run changed")
    raw_title = item.get("title") or ""
    result = {k: item.get(k) for k in ("identifier", "title", "status", "priority", "creator_type", "creator_id")}
    result["title"] = preview(raw_title, 240)
    if args.role in ("dev", "testcase", "scan"):
        record = None
        if meta.get("mtw_issue_workspace"):
            record = json.loads(meta["mtw_issue_workspace"])
            if not isinstance(record, dict):
                raise ValueError("Invalid Issue workspace record")
        after_pr = regression_pr(labels, meta, record)
        result["workspace_names"] = workspace_names(
            dict(id=iid, identifier=result["identifier"], title=result["title"]), record,
            after_pr=after_pr)
        if record is None and needs_english_slug(result["title"]):
            result["needs_english_slug"] = True
            if after_pr:
                result["regression_pr"] = after_pr
    description = item.get("description") or ""
    result.update(run=run, labels=sorted(labels), description=preview(description, 2400),
                  truncated=len(description) > 2400, ticket=claim["ticket"],
                  claim={k: claim[k] for k in ("agent", "role", "stage", "state", "run_id", "input",
                         "ci_mode", "ci_origin_key", "dispatch_wake", "workspace_mode", "delivery_mode",
                         "isolated_case", "drain", "control_issue") if k in claim})
    if args.role == "qa":
        ctrl_id = claim.get("control_issue") or (claim.get("dispatch_wake") or {}).get("control")
        if isinstance(ctrl_id, str) and ctrl_id:
            try:
                ctrl = cli("issue", "get", ctrl_id)
                cmeta = ctrl.get("metadata") or {}
                result["control"] = {
                    "id": ctrl_id,
                    "work_window": work_window_summary(cmeta.get(WORK_WINDOW_KEY)),
                    "work_schedule": work_schedule_summary(cmeta.get(WORK_SCHEDULE_KEY)),
                    "drain_closing": bool(cmeta.get("mtw_native_drain_closing")),
                }
            except Exception:
                pass
    result["metadata"] = {k: meta[k] for k in (
        "mtw_candidate", "mtw_issue_workspace", "mtw_review_input", "mtw_reviewed", "mtw_next",
        "mtw_ci_origin", "mtw_result", "mtw_tested", "mtw_published", "mtw_native_retries") if k in meta}
    paths = sorted(_paths(item))
    if paths:
        delta = json.loads(meta["mtw_candidate_files"]).get("rework")
        result["path_count"] = len(paths)
        if isinstance(delta, list) and all(isinstance(p, str) for p in delta):
            result.update(rework_paths=delta[:24], rework_count=len(delta))
        else:
            result.update(paths=paths[:24])
    if parse_candidate(meta.get("mtw_candidate", "")) or meta.get("mtw_result"):
        rows = cli("issue", "comment", "list", iid, "--roots-only", "--summary", "--compact")
        if isinstance(rows, dict):
            rows = rows["comments"]
        ordered = sorted(rows, key=lambda r: r.get("last_activity_at") or r.get("created_at") or "")
        tail = ordered[-4:]
        result["threads"] = [
            dict(
                id=r["id"],
                preview=preview(str(r.get("content") or ""), 1200 if idx >= len(tail) - 2 else 300),
            )
            for idx, r in enumerate(tail)
        ]
        result["older_threads"] = max(0, len(rows)-4)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("workspace", "project", "scope", "agent", "issue"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--role", choices=("dev", "testcase", "scan", "review", "qa", "issue"), required=True)
    parser.add_argument("--profile")
    args = parser.parse_args()
    api.workspace_id.set(args.workspace)
    api.profile.set(args.profile or None)
    try:
        print(json.dumps(context(api.cli, args), ensure_ascii=False, separators=(",", ":")))
    except Exception as error:
        print("Worker context unavailable", type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
