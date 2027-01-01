"""Read-only change correlation. Webhooks only wake a new authoritative read."""
from datetime import timedelta
from http.client import HTTPSConnection, HTTPException
import json
import re
import subprocess
from urllib.parse import quote

from dispatch_runtime import _paths
from general_quality import ancestry, closed, labels, local_tip, time_of
from multica_api import load, parallel_reads
from native_contract import CONTROL_LABEL, parse_candidate, scope_digest, valid_sha
import project_policy as policy
from qa_paths import DOKI
from setup_workflow import git

READ_ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired, HTTPException)


def github(state, endpoint):
    repo = state["repository"]
    if not re.fullmatch(r"github\.com/[\w.-]+/[\w.-]+", repo) or ".." in repo.split("/"):
        raise ValueError("No GitHub repository")
    root = "repos/" + repo.split("/", 1)[1]
    result = subprocess.run(["gh", "api", "--hostname", "github.com", root + "/" + endpoint],
                            capture_output=True, timeout=20, check=False, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise RuntimeError("GitHub read unavailable")
    return json.loads(result.stdout)


def commit_window(state, cursor, since, api=github):
    """Read a bounded feed. Do not advance the cursor across a missing page."""
    branch = quote(state["branch"], safe="")
    tip = None
    commits = []
    seen = set()
    # Bootstrap needs pagination too: a busy day's history can exceed one page.
    max_pages = 3
    exhausted = False
    for page_num in range(1, max_pages + 1):
        ref = branch if page_num == 1 else tip
        suffix = f"&page={page_num}" if page_num > 1 else ""
        history = api(state, f"commits?sha={ref}&per_page=100{suffix}")
        if not history:
            if page_num == 1:
                raise ValueError("Empty commit feed")
            exhausted = True
            break
        if page_num == 1:
            tip = history[0]["sha"]
        reached_boundary = False
        for entry in history:
            sha = entry["sha"]
            if not valid_sha(sha) or sha in seen:
                raise ValueError("Invalid commit feed")
            seen.add(sha)
            if cursor and sha == cursor:
                reached_boundary = True
                break
            if not cursor and time_of(entry["commit"]["committer"]["date"]) < since:
                reached_boundary = True
                break
            commits.append(dict(sha=sha, title=entry["commit"]["message"].split("\n")[0][:300]))
        if reached_boundary:
            exhausted = True
            break
        if len(history) < 100:
            break
    incomplete = (bool(cursor and cursor not in seen)) or (not exhausted and len(commits) >= 100 * max_pages)
    return dict(tip=tip, commits=commits, incomplete=incomplete)


def changed_files(state, sha, api=github):
    try:
        # Local object reads do not fetch, check out, or move a working tree.
        local_tip(state)
        names = git(state["repo_dir"], "diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-only", "-z",
                    sha + "^1", sha, "--", timeout=8)
        return set(names.split("\0")) - {""}
    except READ_ERRORS:
        data = api(state, "commits/" + sha)
        if data["sha"] != sha or len(data["files"]) >= 300:
            raise ValueError("Incomplete diff")
        paths = set()
        for entry in data["files"]:
            paths.add(entry["filename"])
            if entry.get("previous_filename"):
                paths.add(entry["previous_filename"])
        return paths


def known_changes(rows):
    known = set()
    for row in rows:
        meta = row.get("metadata") or {}
        pr = str(meta.get("mtw_pr", ""))
        merged = str(meta.get("mtw_merged", ""))
        if pr.isdigit() and merged.startswith(pr + ":") and valid_sha(merged.split(":")[1]):
            known.add(merged.split(":")[1])
        candidate = parse_candidate(meta.get("mtw_candidate"), allow_legacy=True)
        if candidate:
            known.add(candidate["head"])
    return known


def correlate(rows, window, files):
    known = known_changes(rows)
    tasks = [(row, _paths(row)) for row in rows if not closed(row)
             and CONTROL_LABEL not in labels(row) and not (labels(row) & {"mtw:type:explore", "mtw:type:qa-session"})]
    changes = []
    for item in window["commits"]:
        sha, title = item["sha"], item["title"]
        if sha in known or title.startswith((
            "docs(mtw): update feature catalog ",
            "test(mtw): update automated test suite ",
            "fix: mtw:[catalog] ",
            "fix: mtw:[testcase] ",
        )):
            continue
        hits = []
        for row, paths in tasks:
            ident = row["identifier"]
            referenced = bool(re.search(r"(?<![\w-])" + re.escape(ident) + r"(?![\w-])", title, re.I))
            overlap = paths.intersection(files.get(sha) or set())
            if not (referenced or overlap):
                continue
            blocked = row.get("blocked_count") or row["status"] == "blocked" or "mtw:need-human" in labels(row)
            hits.append(dict(id=ident, referenced=referenced, overlap=sorted(overlap)[:8],
                             action="核对依赖，建议复验后再解阻" if blocked else "核对并行修改与回归范围"))
        changes.append(dict(sha=sha, files_checked=files.get(sha) is not None, related=hits))
    return dict(tip=window["tip"], incomplete=window["incomplete"], external_candidates=changes)


def changes(state, rows, cursor, since, api=github):
    window = commit_window(state, cursor, since, api)
    items = correlate(rows, window, {})["external_candidates"]

    def paths(sha):
        try:
            return changed_files(state, sha, api)
        except READ_ERRORS:
            return None

    files = parallel_reads({i["sha"]: lambda sha=i["sha"]: paths(sha) for i in items[:20]})
    return correlate(rows, window, files)


def live_commit(state, branch, info):
    if not isinstance(info, dict) or info.get("available", True) is not True or info.get("branch") != branch:
        return None
    commit = info.get("commit")
    if valid_sha(commit):
        return commit
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{12,39}", commit):
        return None
    local_tip(state)  # Verify the checkout's origin before resolving a short ID.
    repo = state["repo_dir"]
    full = git(repo, "rev-parse", "--disambiguate=" + commit, timeout=6)
    if (valid_sha(full) and full.startswith(commit)
            and git(repo, "--no-replace-objects", "cat-file", "-t", full, timeout=6) == "commit"):
        return full
    return None


def deploy_info(branch, state):
    spec = state.get("_deployment") or policy.for_summary(state)
    spec = (policy.deployment(spec) if (state["repository"], state["branch"]) == DOKI
            else policy.portable_deployment(spec, state))
    endpoint = spec["environments"][branch]
    host = endpoint["host"]
    connection = HTTPSConnection(host, timeout=6)
    try:
        connection.request("GET", endpoint["path"], headers={"Cache-Control": "no-cache"})
        response = connection.getresponse()
        if response.status != 200:
            return None
        info = json.loads(response.read(16384))
        return live_commit(state, branch, info)
    except READ_ERRORS:
        pass
    finally:
        connection.close()
    return None


def receipts(home, state, now):
    path = home / "general-receipts.json"
    if not path.exists():
        return {}
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("Invalid receipts path")
    doc = load(path)
    if not isinstance(doc, dict) or doc.get("scope") != scope_digest(state):
        raise ValueError("Invalid receipts scope")
    result = {}
    for env, record in doc["environments"].items():
        if not isinstance(record, dict):
            continue
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", env) or not valid_sha(record.get("commit"))
                or not timedelta(0) <= now - time_of(record["observed_at"]) <= timedelta(hours=24)):
            continue
        if isinstance(record.get("retests", {}), dict):
            result[env] = {k: record[k] for k in ("commit", "observed_at", "retests") if k in record}
    return result


def release_evidence(state, home, now, api=github):
    """Separate workflow conclusion, observed deployment and issue-specific retest."""
    warnings = []
    try:
        evidence = receipts(home, state, now)
    except (AttributeError, *READ_ERRORS):
        evidence = {}
        warnings.append("部署回执无效")
    try:
        enabled = policy.summary_enabled(state)
    except READ_ERRORS:
        enabled = False
        warnings.append("未能核实项目能力")
    if enabled:
        try:
            spec = policy.for_summary(state)
        except READ_ERRORS:
            warnings.append("未能核实目标仓库的部署配置")
            spec = {"environments": {}}
        state = dict(state, _deployment=spec)
        probes = parallel_reads({env: lambda key=env: deploy_info(key, state) for env in spec["environments"]})
        for env, tip in probes.items():
            if tip:
                if evidence.get(env, {}).get("commit") != tip:
                    evidence[env] = dict(commit=tip)
                evidence[env]["live"] = True
            else:
                warnings.append(env + " 未能读取实时版本")
    workflows = {}
    branches = {state["branch"], *evidence}
    if enabled:
        branches.update(spec["environments"])
    try:
        runs = api(state, "actions/runs?per_page=100")["workflow_runs"]
        for run in runs:
            branch = run["head_branch"]
            if (run.get("event") not in ("push", "workflow_dispatch", "workflow_run")
                    or not valid_sha(run.get("head_sha")) or not branch):
                continue
            if branch not in branches:
                continue
            deploy = re.search(r"deploy|release|发版|部署", run["name"], re.I)
            key = branch + (":deploy" if deploy else ":ci")
            workflows.setdefault(key, dict(sha=run["head_sha"], status=run["conclusion"] or run["status"],
                                           id=run["id"], name=run["name"][:100]))
    except READ_ERRORS:
        warnings.append("GitHub Actions 不可用")
    return evidence, workflows, warnings


def delivery(rows, evidence, workflows, includes, now, branch):
    items = []
    for row in rows:
        meta = row.get("metadata") or {}
        pr = str(meta.get("mtw_pr", ""))
        if not re.fullmatch("[1-9][0-9]*", pr):
            continue
        merged = str(meta.get("mtw_merged", "")).partition(pr + ":")
        sha = merged[2] if not merged[0] and valid_sha(merged[2]) else None
        ident = row["identifier"]
        stages = {}
        for env, record in evidence.items():
            head = record["commit"]
            included = includes(sha, head) if sha else None
            stage = "unknown" if included is None else "not_in_version" if not included else "awaiting_retest"
            test = (record.get("retests") or {}).get(ident)
            if included and isinstance(test, dict) and test.get("commit") == head and test.get("result") in ("pass", "fail"):
                stage = "retest_" + test["result"]
            stages[env] = stage
        items.append(dict(id=ident, pr=int(pr), merged=sha, environments=stages,
                          target=stages.get(branch, "unknown"), last_activity=row.get("last_activity_at") or row["updated_at"]))
    items.sort(key=lambda r: r["last_activity"], reverse=True)
    versions = {env: dict(commit=r["commit"], source="live" if r.get("live") else "receipt")
                for env, r in evidence.items()}
    return dict(environments=versions, workflows=workflows, issues=items)


def pr_status(state, number, api=github):
    """Only inspect the exact PR head of the configured base branch."""
    try:
        pr = api(state, f"pulls/{number}")
        sha = pr["head"]["sha"]
        if (pr["number"] != number or pr["base"]["ref"] != state["branch"] or not valid_sha(sha)
                or ("github.com/" + pr["base"]["repo"]["full_name"]).lower() != state["repository"].lower()):
            return {"status": "identity_mismatch"}
        checks = api(state, f"commits/{sha}/check-runs?per_page=100")
        runs = checks["check_runs"]
        conclusions = [r.get("conclusion") for r in runs]
        if (len(runs) != checks["total_count"] or not runs or
                any(r["head_sha"] != sha for r in runs)):
            ci = "unknown"
        elif any(v in ("failure", "timed_out", "action_required", "cancelled") for v in conclusions):
            ci = "failed"
        elif any(v == "success" for v in conclusions) and all(v in ("success", "skipped", "neutral") for v in conclusions):
            ci = "success"
        else:
            ci = "pending_or_other"
        return dict(status="merged" if pr["merged"] else pr["state"], head=sha, checks=ci)
    except READ_ERRORS:
        return {"status": "unavailable"}


def release(state, rows, home, now, issue=None):
    evidence, workflows, warnings = release_evidence(state, home, now)
    try:
        local_tip(state)
        includes = ancestry(state["repo_dir"])
    except READ_ERRORS:
        def includes(base, tip):
            return True if base == tip else None
        warnings.append("无法核实本地提交历史")
    result = delivery(rows, evidence, workflows, includes, now, state["branch"])
    inspect = [r for r in result["issues"] if (r["id"] == issue if issue else not r["merged"])][:8]
    prs = parallel_reads({r["pr"]: lambda number=r["pr"]: pr_status(state, number) for r in inspect})
    for row in result["issues"]:
        if row["pr"] in prs:
            row["github"] = prs[row["pr"]]
    return dict(result, warnings=warnings)

