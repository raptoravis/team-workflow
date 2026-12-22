"""Dev-only checks for a staged candidate. Verify always uses its independent plan."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

from check_runtime import BACKEND_LANE, BATCH, CheckCache, FRONTEND, batch_offset, execute as parallel_execute, parallel_plan
from checks import load_checks_spec, select_commands_for_paths
from issue_workspace import workspace_names
from native_contract import QA_OPTIMIZATION_LABEL, active_claim_run, needs_claim_history, scope_digest
from native_contract import parse_candidate, valid_sha
from native_verify import parse_json_str
from runtime_bundle import installed_home
from setup_workflow import WORKFLOW_VERSION


SAFE_PATH = re.compile(r"[A-Za-z0-9_./@()+\[\]-]+")
BACKEND_TEST = re.compile(r"backend/tests/(?:[\w-]+/)*test_[\w-]+\.py")
FRONTEND_TEST = re.compile(r"frontend/tests/unit/.+\.test\.[jt]sx?")
SENSITIVE = re.compile(
    r"(^|[/_.-])(auth|security|permissions?|payment|billing|db|database|migration[s]?|schema[s]?|"
    r"release|compatibility|storage|deploy|backup|saved?|contracts?|secrets?|conftest|middleware)([/_.-]|$)", re.I
)
DIFF = ["git", "diff", "--cached", "--check"]


def _known_backend_scoped_only(spec):
    scoped = spec.get("scoped_commands") or []
    if not scoped:
        return True
    return len(scoped) == 1 and scoped[0].get("commands") == BACKEND_LANE


def plan(spec, repository, paths, *, ordinary, existing=None):
    """Only narrow a known host layout with matching tests. Never drop custom checks."""
    existing = set(paths) if existing is None else existing
    commands = select_commands_for_paths(spec, None)
    if spec["executor"] != "host":
        raise ValueError("Dev runner requires trusted host checks")
    repo_name = repository.removeprefix("github.com/")
    full_cmds = [DIFF, *commands] if commands[:1] != [DIFF] else list(commands)
    full = {"mode": "full", "steps": [(".", cmd) for cmd in full_cmds]}
    layout = parallel_plan(repo_name, commands)
    if (not ordinary or not paths or len(paths) > 16 or not _known_backend_scoped_only(spec)
            or layout is None):
        return full
    backend, frontend = [], []
    areas = set()
    for path in sorted(set(paths)):
        if (not SAFE_PATH.fullmatch(path) or ".." in path.split("/") or path not in existing
                or SENSITIVE.search(path)):
            return full
        if BACKEND_TEST.fullmatch(path):
            backend.append(path.removeprefix("backend/"))
        elif FRONTEND_TEST.fullmatch(path):
            frontend.append(path.removeprefix("frontend/"))
        elif not path.startswith(("backend/app/", "backend/scripts/", "backend/skills/",
                                  "frontend/src/", "frontend/messages/",
                                  "packages/doki-cli/src/", "packages/doki-cli/tests/")):
            return full
        areas.add(path.split("/")[0])
    if (("backend" in areas and not backend) or ("frontend" in areas and not frontend)
            or ("packages" in areas and ["npm.cmd", "--prefix", "packages/doki-cli", "test"] not in commands)):
        return full
    steps = [(".", DIFF)]
    if backend:
        steps.extend([(".", BATCH[0]), ("backend", [
            "uv", "run", "--locked", "--python", "3.12", "python", "-m", "pytest",
            "-q", "--tb=short", "--", *backend,
        ])])
    if frontend:
        steps.extend([(".", BATCH[1]), (".", BATCH[3]), ("frontend", [
            "npm.cmd", "test", "--", *frontend,
        ])])
    # Keep CLI/SDK/contracts and other trusted tail checks, including added site policy.
    steps.extend((".", commands[idx - 1]) for idx in layout["tail"])
    return {"mode": "focused", "steps": steps}


def git(*args):
    return subprocess.check_output(["git", *args], timeout=45, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE).decode("utf8")


def snapshot(base):
    if not valid_sha(base):
        raise ValueError("BASE must be a full commit ID")
    head = git("rev-parse", "HEAD").strip()
    if (git("diff", "--name-only", "-z") or git("ls-files", "-u")
            or git("ls-files", "--others", "--exclude-standard", "-z")):
        raise ValueError("Unstaged, untracked or unmerged paths")
    tree = git("write-tree").strip()
    raw = git("diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "--no-renames", base, tree, "--")
    paths = raw.rstrip("\0").split("\0") if raw else []
    return dict(base=base, head=head, tree=tree, paths=paths)


def authorize(cli, args):
    real_cli = getattr(sys.modules.get("multica_api"), "cli", None)
    if cli is real_cli and real_cli is not None:
        from multica_api import parallel_reads
        pair = parallel_reads({
            "issue": lambda: cli("issue", "get", args.issue),
            "active": lambda: cli("issue", "runs", args.issue, "--active"),
        })
        issue = pair["issue"]
        prefetched_active = pair["active"]
    else:
        issue = cli("issue", "get", args.issue)
        prefetched_active = None
    meta = issue.get("metadata") or {}
    claim = parse_json_str(meta.get("mtw_native_claim"))
    record = parse_json_str(meta.get("mtw_issue_workspace"))
    labels = {row["name"] for row in (issue.get("labels") or [])}
    agent = issue.get("assignee_id")
    cwd_resolved = Path.cwd().resolve()
    if (issue["id"] != args.issue or issue.get("project_id") != args.project
            or issue.get("workspace_id") != args.workspace or meta.get("mtw_native_scope") != args.scope
            or issue.get("status") != "in_progress" or issue.get("blocked_count") or not agent
            or labels.intersection({"ai-fix", "mtw:need-human"})
            or not isinstance(claim, dict) or claim.get("role") != "dev" or claim.get("stage")
            or claim.get("agent") != agent or claim.get("ticket") != args.ticket
            or meta.get("mtw_ticket") != args.ticket or meta.get("mtw_consumed") == args.ticket
            or not isinstance(record, dict) or record.get("state") != "ready"
            or record.get("issue") != args.issue or record.get("scope") != args.scope
            or Path(record["path"]).resolve() != cwd_resolved
            or cwd_resolved.name != workspace_names(issue, record)["directory"]
            or git("branch", "--show-current").strip() != record["branch"]
            or Path(git("rev-parse", "--git-common-dir").strip()).resolve() != Path(record["common_dir"]).resolve()):
        raise ValueError("Dev ticket, active run or registered worktree mismatch")
    active = prefetched_active if prefetched_active is not None else cli("issue", "runs", args.issue, "--active")
    history = cli("issue", "runs", args.issue) if needs_claim_history(claim, active) else None
    rid = active_claim_run(claim, active, history)
    if not rid or rid != getattr(args, "run_id", rid):
        raise ValueError("Dev active run changed or ambiguous")
    args.run_id = rid
    previous = parse_candidate(claim.get("input"))
    baseline = previous["base"] if previous else record.get("base_sha")
    work_types = {s for s in labels if s.startswith("mtw:type:")}
    ordinary = (work_types in ({"mtw:type:bug"}, {QA_OPTIMIZATION_LABEL})
                and "mtw:regression" not in labels and not meta.get("mtw_published")
                and baseline == args.base)
    return ordinary, previous


def run_step(root, command, log):
    with log.open("xb") as stream:
        proc = subprocess.run(command, cwd=root, stdout=stream, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=3600)
    return proc.returncode


def execute(selected, before, evidence, validate, *, run=run_step, cache=None):
    """Persist a receipt even on timeout. Tool output never enters the JSON response."""
    evidence = Path(evidence).resolve()
    if evidence.is_relative_to(Path.cwd().resolve()):
        raise ValueError("Evidence must be outside the worktree")
    evidence.mkdir(exist_ok=True, parents=True)
    folder = Path(tempfile.mkdtemp(prefix="dev-", dir=evidence))
    report = dict(candidate=before, mode=selected["mode"], ok=False, results=[])
    target = folder / "summary.json"

    def write():
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        temp.replace(target)

    import threading
    lock = threading.Lock()
    write()
    steps = selected["steps"]
    cmds_only = [cmd for _, cmd in steps]
    def _focused_lanes(step_list):
        if selected["mode"] != "focused" or not step_list or step_list[0] != (".", DIFF):
            return None
        b_idx, f_idx, t_idx = [], [], []
        phase = "lanes"
        for idx in range(2, len(step_list) + 1):
            cwd_i, cmd_i = step_list[idx - 1]
            is_b = (cwd_i == "." and cmd_i == BATCH[0]) or cwd_i == "backend"
            is_f = (cwd_i == "." and cmd_i in (BATCH[1], BATCH[3])) or cwd_i == "frontend"
            if phase == "lanes" and is_b and not f_idx and not t_idx:
                b_idx.append(idx)
            elif phase == "lanes" and is_f and not t_idx:
                f_idx.append(idx)
            else:
                phase = "tail"
                if is_b or is_f:
                    return None
                t_idx.append(idx)
        return (b_idx, f_idx, t_idx) if (b_idx and f_idx) else None

    focused_plan = _focused_lanes(steps)
    can_parallel = (
        (selected["mode"] == "full"
         and all(cwd == "." for cwd, _ in steps)
         and parallel_plan("raptoravis/dokiworlds", cmds_only) is not None)
        or focused_plan is not None
    )

    def run_index(number, cwd, cmd):
        log = folder / f"{number:02d}.log"
        start = time.monotonic()
        install = cache is not None and cwd == "." and cmd == [*FRONTEND, "ci"]
        reused = bool(install and cache.npm_ready())
        try:
            if reused:
                log.write_text("Verified existing Dev dependencies\n", encoding="utf8")
                step_rc = 0
            else:
                if install:
                    cache.invalidate("npm.json")
                step_rc = run(cwd, cmd, log)
                if install and step_rc == 0:
                    cache.remember_npm()
        except subprocess.TimeoutExpired:
            step_rc = 124
        except OSError:
            step_rc = 127
        row = dict(index=number, cwd=cwd, command=cmd, exit_code=step_rc, reused=reused,
                   seconds=round(time.monotonic() - start, 3), log=log.name)
        with lock:
            report["results"].append(row)
            report["results"].sort(key=lambda r: r["index"])
            write()
        return row

    if can_parallel and focused_plan is None:
        results = parallel_execute(cmds_only, lambda i, cmd: run_index(i, ".", cmd), stop_on_failure=True)
        failed = next((r for r in results if r["exit_code"] != 0), None)
        rc = failed["exit_code"] if failed else 0
        log = folder / failed["log"] if failed else None
    elif focused_plan is not None:
        b_idx, f_idx, t_idx = focused_plan
        first = run_index(1, *steps[0])
        if first["exit_code"] != 0:
            rc = first["exit_code"]
            log = folder / first["log"]
        else:
            from concurrent.futures import ThreadPoolExecutor

            def _run_seq(indices):
                for idx in indices:
                    row = run_index(idx, *steps[idx - 1])
                    if row["exit_code"] != 0:
                        return row
                return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                fb = pool.submit(_run_seq, b_idx)
                ff = pool.submit(_run_seq, f_idx)
                fail_b = fb.result()
                fail_f = ff.result()
            lane_failures = sorted([r for r in (fail_b, fail_f) if r is not None], key=lambda r: r["index"])
            if lane_failures:
                rc = lane_failures[0]["exit_code"]
                log = folder / lane_failures[0]["log"]
            else:
                tail_fail = _run_seq(t_idx)
                rc = tail_fail["exit_code"] if tail_fail else 0
                log = folder / tail_fail["log"] if tail_fail else None
    else:
        rc = 0
        log = None
        for number, (cwd, cmd) in enumerate(steps, 1):
            row = run_index(number, cwd, cmd)
            rc = row["exit_code"]
            log = folder / row["log"]
            if rc != 0:
                break
    try:
        report["unchanged"] = validate()
    except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError):
        report["unchanged"] = False
    report["ok"] = bool(report["unchanged"] and report["results"] and rc == 0
                        and len(report["results"]) == len(steps))
    write()
    return dict(ok=report["ok"], mode=selected["mode"], planned=len(steps),
                reused=sum(r["reused"] for r in report["results"]),
                passed=sum(r["exit_code"] == 0 for r in report["results"]),
                parallel=can_parallel,
                failed_log=str(log) if rc else None, unchanged=report["unchanged"], summary=str(target))


def main():
    import multica_api
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("workspace", "project", "repository", "branch", "issue", "ticket", "base", "evidence-dir"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--profile")
    args = parser.parse_args()
    home = installed_home(__file__)
    if not home:
        parser.error("Run from the installed runtime")
    multica_api.workspace_id.set(args.workspace)
    multica_api.profile.set(args.profile)
    args.scope = scope_digest(dict(workspace=args.workspace, project=args.project,
                                   repository=args.repository, branch=args.branch,
                                   workflow_version=WORKFLOW_VERSION))
    ordinary, previous = authorize(multica_api.cli, args)
    before = snapshot(args.base)
    if not before["paths"]:
        raise ValueError("Empty candidate")
    cwd_resolved = Path.cwd().resolve()
    existing = {p for p in before["paths"] if Path(p).is_file() and Path(p).resolve() == cwd_resolved / p}
    spec = load_checks_spec(home / "checks.json")
    selected = plan(spec, args.repository, before["paths"], ordinary=ordinary, existing=existing)
    cache = None
    if (".", [*FRONTEND, "ci"]) in selected["steps"]:
        # Separate namespace: Dev can never produce a Verify acceptance receipt.
        identity = ["dev-" + args.scope, args.issue, Path(__file__).resolve().parents[1].name]
        cache = CheckCache(home, cwd_resolved, identity, spec["commands"], args.ticket, None)
    if previous and valid_sha(previous["tree"]):
        try:
            delta = git("diff", "--name-only", "--no-renames", "-z", previous["tree"], before["tree"], "--")
            before["rework_paths"] = delta.rstrip("\0").split("\0") if delta else []
        except subprocess.CalledProcessError:
            before["rework_paths"] = None
    def valid():
        return (authorize(multica_api.cli, args) == (ordinary, previous)
                and all(before[key] == value for key, value in snapshot(args.base).items()))
    summary = execute(selected, before, args.evidence_dir, valid, cache=cache)
    if "rework_paths" in before:
        summary["rework_paths"] = (before["rework_paths"] or [])[:12] if before["rework_paths"] is not None else None
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
