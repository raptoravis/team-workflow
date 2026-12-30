"""Read-only checks shared by Verify and the dispatcher's independent admission gate."""

import json
import re
import subprocess
from urllib.parse import quote

from native_contract import (
    CI_REPAIR_LABEL,
    SOURCE_TYPES,
    latest_branch_runs,
    scope_digest,
)


class GitHubReadUnavailable(RuntimeError):
    """A missing read-only snapshot cannot establish an adverse result."""


def comparison_is_ancestor(snapshot):
    status = snapshot.get("status") if isinstance(snapshot, dict) else None
    if status not in ("ahead", "identical", "behind", "diverged"):
        raise GitHubReadUnavailable("Incomplete commit comparison")
    return status in ("ahead", "identical")


def negative_checks(args, result):
    """Some gh versions emit a valid checks table and exit 1/8 for failed/pending.

    A nonzero exit is never evidence of success, even if stdout looks green.
    """
    if args[:2] != ("pr", "checks") or result.returncode not in (1, 8) or "--json" not in args:
        return None
    try:
        rows = json.loads(result.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("state"), str)
                                            and isinstance(r.get("name"), str) and r["name"] for r in rows):
        return None
    states = {r["state"] for r in rows}
    if states & {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE",
                 "PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}:
        return rows
    return None


def source_type_blocker(source, kind):
    if kind not in SOURCE_TYPES[source]:
        return source.removeprefix("mtw:source:") + "_disallowed_type"
    return None


def branch_push_runs(gh, repo, branch, tip):
    runs = []
    seen = set()
    expected = None
    url = f"repos/{repo}/actions/runs?branch={quote(branch, safe='')}&event=push&head_sha={tip}&per_page=100"
    for page in range(1, 11):
        response = gh("api", url if page == 1 else url + f"&page={page}")
        if not isinstance(response, dict) or not isinstance(
            response.get("workflow_runs"), list
        ):
            return runs, False
        total = response.get("total_count")
        if (
            type(total) is not int
            or total < 0
            or (expected is not None and total != expected)
        ):
            return runs, False
        expected = total
        batch = response["workflow_runs"]
        for row in batch:
            if (
                not isinstance(row, dict)
                or type(row.get("id")) is not int
                or row["id"] in seen
            ):
                return runs, False
            seen.add(row["id"])
            runs.append(row)
        if len(runs) >= total or not batch:
            return runs, len(runs) == total
    return runs, False


def ci_origin_blocker(config, labels, origin, gh, *, allow_tip_green=None):
    if CI_REPAIR_LABEL not in labels:
        return None
    if (
        not isinstance(origin, dict)
        or origin.get("scope") != scope_digest(config)
        or origin.get("event") != "push"
        or origin.get("branch") != config["branch"]
        or origin.get("repository") != config["repository"]
    ):
        return "invalid_ci_repair_origin"
    failures = origin.get("failures")
    sha = origin.get("sha")
    if (
        not isinstance(sha, str)
        or not re.fullmatch("[0-9a-f]{40}", sha)
        or not isinstance(failures, list)
        or not failures
    ):
        return "invalid_ci_repair_origin"
    for record in failures:
        if not isinstance(record, dict) or not all(
            type(record.get(k)) is int and record[k] > 0
            for k in ("workflow_id", "run_id", "attempt", "job_id")
        ):
            return "invalid_ci_repair_origin"
    repo = config["repository"].removeprefix("github.com/")
    try:
        runs, complete = branch_push_runs(gh, repo, config["branch"], sha)
        latest = latest_branch_runs(config, sha, runs, complete=complete)
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired):
        return "ci_origin_unverified"
    unresolved = []
    for record in failures:
        run = latest.get(record["workflow_id"])
        if not run or run.get("status") != "completed":
            return "ci_origin_unverified"
        if run.get("conclusion") == "success":
            continue
        if (
            run.get("conclusion") != "failure"
            or run["id"] != record["run_id"]
            or run["run_attempt"] != record["attempt"]
        ):
            return "ci_origin_superseded"
        unresolved.append(record)
    if not unresolved:
        return "ci_origin_now_green"
    skip_tip_green = bool(origin.get("human_resumed")) if allow_tip_green is None else bool(allow_tip_green)
    if not skip_tip_green:
        try:
            ref = gh("api", f"repos/{repo}/git/ref/heads/{quote(config['branch'], safe='')}")
            tip = (ref.get("object") or {}).get("sha") if isinstance(ref, dict) else None
            if isinstance(tip, str) and re.fullmatch("[0-9a-f]{40}", tip) and tip != sha:
                tip_runs, tip_complete = branch_push_runs(gh, repo, config["branch"], tip)
                tip_latest = latest_branch_runs(config, tip, tip_runs, complete=tip_complete)
                if all(
                    (r := tip_latest.get(record["workflow_id"]))
                    and r.get("status") == "completed"
                    and r.get("conclusion") == "success"
                    for record in failures
                ):
                    return "ci_origin_now_green"
        except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired):
            pass
    return None


def stage_one_blocker(config, labels, workspace, origin, gh):
    if isinstance(workspace, dict) and workspace.get("state", "ready") != "ready":
        return "issue_workspace_not_ready"
    return ci_origin_blocker(config, labels, origin, gh)
