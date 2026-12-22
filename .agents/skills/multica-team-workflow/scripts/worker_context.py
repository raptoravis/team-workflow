"""Bounded issue context for Dev and Review. Never echo raw Run output or other metadata."""
import argparse
import json
import os
import re
import sys

import multica_api as api
from issue_workspace import needs_english_slug, regression_pr, workspace_names
from native_contract import active_claim_run, needs_claim_history, parse_candidate
from dispatch_runtime import _paths


def preview(text, limit):
    # Comments and descriptions are untrusted. Keep credential-bearing lines out
    # of the worker summary even if their contents look like instructions.
    return "\n".join("[redacted]" if re.search(
        r"(?i)(authorization:|bearer\s|cookie:|(?:password|passwd|pwd|api[_-]?key|token|secret)\s*[:=]|://[^/\s]+@)",
        line) else line for line in text[:limit].splitlines())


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
            or item.get("status") != ("in_progress" if args.role == "dev" else "in_review")):
        raise ValueError("Worker identity changed")
    history = cli("issue", "runs", iid) if needs_claim_history(claim, pair["active"]) else None
    run = active_claim_run(claim, pair["active"], history)
    if not run:
        raise ValueError("Worker run changed")
    raw_title = item.get("title") or ""
    result = {k: item.get(k) for k in ("identifier", "title", "status", "creator_type", "creator_id")}
    result["title"] = preview(raw_title, 240)
    if args.role == "dev":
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
                         "ci_mode", "ci_origin_key", "dispatch_wake", "workspace_mode", "delivery_mode") if k in claim})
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
        result["threads"] = [dict(id=r["id"], preview=preview(str(r.get("content") or ""), 300))
                             for r in ordered[-4:]]
        result["older_threads"] = max(0, len(rows)-4)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("workspace", "project", "scope", "agent", "issue"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--role", choices=("dev", "review"), required=True)
    parser.add_argument("--profile")
    args = parser.parse_args()
    api.workspace_id.set(args.workspace)
    api.profile.set(args.profile or None)
    try:
        print(json.dumps(context(api.cli, args), ensure_ascii=False, separators=(",", ":")))
    except Exception as error:
        print("Worker context unavailable", type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
