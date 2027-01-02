"""Dev-only checks for a staged candidate. Verify always uses its independent plan."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from check_runtime import (BACKEND_LANE, BATCH, CheckCache, DevProgress, FRONTEND, FRONTEND_LANE, check_environment,
                           digest, execute as parallel_execute, parallel_plan, transient_install)
import project_checks
from check_runtime import gate_policy
from checks import load_checks_spec, select_commands_for_paths
from dispatch_runtime import (
    git_changed_paths,
    snapshot_staged_tree,
    verify_registered_worktree,
    verify_worker_claim,
)
from native_contract import (
    QA_OPTIMIZATION_LABEL,
    TESTCASE_LABEL,
    parse_candidate,
    parse_ticket,
    scope_digest,
    valid_sha,
)
from native_verify import resolve_evidence_dir
from runtime_bundle import installed_home
from setup_workflow import WORKFLOW_VERSION
from verify_skill import is_verify_skill_maintain_issue, validate_verify_skill_paths


SAFE_PATH = re.compile(r"[A-Za-z0-9_./@()+\[\]-]+")
BACKEND_TEST = re.compile(r"backend/tests/(?:[\w-]+/)*test_[\w-]+\.py")
FRONTEND_TEST = re.compile(r"frontend/tests/unit/.+\.test\.[jt]sx?")
SENSITIVE = re.compile(
    r"(^|[/_.-])(auth|security|permissions?|payment|billing|db|database|migration[s]?|schema[s]?|"
    r"release|compatibility|storage|deploy|backup|saved?|contracts?|secrets?|conftest|middleware)([/_.-]|$)", re.I
)
DIFF = ["git", "diff", "--cached", "--check"]


def _known_scoped_lanes_only(spec):
    scoped = spec.get("scoped_commands") or []
    if not scoped:
        return True
    seen = set()
    for group in scoped:
        cmds = group.get("commands")
        if cmds == BACKEND_LANE:
            key = "backend"
        elif cmds == FRONTEND_LANE:
            key = "frontend"
        else:
            return False
        if key in seen:
            return False
        seen.add(key)
    return True


def _project_plan(spec, paths, existing, full, safe):
    commands = [cmd for _, cmd in full["steps"]]
    lanes = spec.get("lanes")
    full.update(project=True, release_gate=spec.get("release_gate"), parallel=project_checks.parallel_indices(commands, lanes),
                installer=lanes["frontend"][0] if spec.get("cache") else None)
    focus = spec.get("focus")
    if not safe or not focus or len(paths) > 16:
        return full
    selected = {}
    for path in sorted(set(paths)):
        if path not in existing or SENSITIVE.search(path):
            return full
        if path.startswith(tuple(focus["packages"])):
            # Always retain the complete approved package checks.
            return full
        for key in ("backend", "frontend"):
            row = focus[key]
            if not path.startswith(row["root"] + "/"):
                continue
            rel = path.split("/", 1)[1]
            tests = selected.setdefault(key, [])
            pattern = r"(?:[\w-]+/)*test_[\w-]+\.py" if key == "backend" and row.get("runner", "pytest") == "pytest" else r".+\.(?:test|spec)\.[cm]?[jt]sx?"
            if rel.startswith(row["tests"]) and re.fullmatch(pattern, rel[len(row["tests"]):]):
                tests.append(rel)
            elif not rel.startswith(tuple(row["sources"])):
                return full
            break
        else:
            return full
    if not selected or not all(selected.values()):
        return full
    # Replace only the final check of a matched lane. Preserve every serial
    # command and any other lanes selected by broader host rules.
    steps = []
    for cwd, cmd in full["steps"]:
        for key, tests in selected.items():
            if (cmd == lanes[key][-1] and commands.count(cmd) == 1 and cmd not in spec["commands"]
                    and all(commands.count(step) == 1 for step in lanes[key])):
                steps.append((focus[key]["root"], [*focus[key]["argv"], *tests]))
                break
        else:
            steps.append((cwd, cmd))
    if steps == full["steps"]:
        return full
    resume = {}
    for key in selected:
        if all(commands.count(cmd) == 1 for cmd in lanes[key]):
            resume[key] = [commands.index(cmd) + 1 for cmd in lanes[key]]
    return dict(full, mode="focused", steps=steps, resume_lanes=resume)


def plan(spec, repository, paths, *, ordinary, existing=None):
    """Only narrow a known host layout with matching tests. Never drop custom checks."""
    existing = set(paths) if existing is None else existing
    all_commands = select_commands_for_paths(spec, None)
    if spec["executor"] != "host":
        raise ValueError("Dev runner requires trusted host checks")
    repo_name = repository.removeprefix("github.com/")
    known_lanes = spec.get("project") or _known_scoped_lanes_only(spec)
    safe_for_scoped = (
        ordinary
        and known_lanes
        and bool(paths)
        and all(isinstance(p, str) and SAFE_PATH.fullmatch(p) and ".." not in p.split("/") for p in paths)
    )
    full_selected = select_commands_for_paths(spec, paths) if safe_for_scoped else all_commands
    full_cmds = [DIFF, *full_selected] if full_selected[:1] != [DIFF] else list(full_selected)
    full = {"mode": "full", "steps": [(".", cmd) for cmd in full_cmds], "repository": repo_name}
    if spec.get("project"):
        return _project_plan(spec, paths, existing, full, safe_for_scoped)
    layout = parallel_plan(repo_name, all_commands)
    if not ordinary or not paths or len(paths) > 16 or not known_lanes or layout is None:
        return full
    actual = parallel_plan(repo_name, full_cmds)
    if (actual and safe_for_scoped and all(
            p in existing and not SENSITIVE.search(p)
            and p.startswith(("backend/app/", "backend/tests/", "frontend/src/", "frontend/tests/", "frontend/messages/"))
            for p in paths)):
        # The build may produce files needed by later checks. Always run it again.
        full["resume_lanes"] = dict(backend=list(actual["backend"]), frontend=list(actual["frontend"][:2]))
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
            or ("packages" in areas and ["npm.cmd", "--prefix", "packages/doki-cli", "test"] not in all_commands)):
        return full
    steps = [(".", DIFF)]
    lanes = {}
    if backend:
        first = len(steps) + 1
        steps.extend([(".", BATCH[0]), ("backend", [
            "uv", "run", "--locked", "--python", "3.12", "python", "-m", "pytest",
            "-q", "--tb=short", "--", *backend,
        ])])
        lanes["backend"] = list(range(first, len(steps) + 1))
    if frontend:
        first = len(steps) + 1
        steps.extend([(".", BATCH[1]), (".", BATCH[3]), ("frontend", [
            "npm.cmd", "test", "--", *frontend,
        ])])
        lanes["frontend"] = list(range(first, len(steps) + 1))
    # Keep CLI/SDK/contracts and other trusted tail checks, including added site policy.
    steps.extend((".", all_commands[idx - 1]) for idx in layout["tail"])
    return {"mode": "focused", "steps": steps, "resume_lanes": lanes}


def git(*args):
    cmd = ["git", *(() if args[:1] == ("write-tree",) else ("--no-optional-locks",)), *args]
    for delay in (0.05, 0.15, None):
        try:
            return subprocess.check_output(cmd, timeout=45, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE).decode("utf8")
        except subprocess.CalledProcessError as exc:
            err = (exc.stderr or b"").decode("utf8", "replace").lower()
            if delay is None or "index.lock" not in err:
                raise
            time.sleep(delay)


def snapshot(base):
    snap = snapshot_staged_tree(base, include_paths=False, git_fn=git)
    raw = git("diff", "--no-ext-diff", "--no-textconv", "--raw", "--no-renames", "-z", base, snap["tree"], "--")
    import playwright_agents as pw
    entries = pw.parse_raw_diff(raw)
    snap["paths"] = [entry["path"] for entry in entries]
    snap["entries"] = entries
    return snap


def _raw_diff_entries(before, base):
    entries = before.get("entries")
    if isinstance(entries, list):
        return entries
    import playwright_agents as pw
    raw = git("diff", "--no-ext-diff", "--no-textconv", "--raw", "--no-renames", "-z", base, before["tree"], "--")
    return pw.parse_raw_diff(raw)


def predecessor(claim, meta):
    """A consumed ticket and its actual previous Run must agree, including actor and role."""
    prior = claim.get("previous_ticket")
    parsed = parse_ticket(prior) if isinstance(prior, str) and len(prior) <= 256 else None
    rid = meta.get("mtw_native_retry_run")
    if (not parsed or prior != meta.get("mtw_consumed") or prior == claim.get("ticket")
            or parsed["agent"] != claim.get("agent") or parsed["role"] != claim.get("role")
            or claim.get("role") not in ("dev", "testcase") or claim.get("stage")
            or not rid or not isinstance(claim.get("prior_run_ids"), list) or rid not in claim["prior_run_ids"]
            or meta.get("mtw_native_retries") not in ("1", "2")
            or any(meta.get(k) for k in ("mtw_human_action", "mtw_qa_action", "mtw_native_handoff", "mtw_published"))):
        return None
    return prior, rid


def authorize(cli, args):
    err = "Dev ticket, active run or registered worktree mismatch"
    issue, meta, claim, labels, rid = verify_worker_claim(
        cli, args.issue, ticket=args.ticket, roles=("dev", "testcase", "scan"),
        workspace=args.workspace, project=args.project, scope=args.scope, stage=None,
        check_work_types=True, expected_run_id=getattr(args, "run_id", None),
        error_message=err, run_error_message="Dev active run changed or ambiguous",
    )
    record, _ = verify_registered_worktree(issue, meta, scope=args.scope, check_git=True, git_fn=git, error_message=err)
    args.run_id = rid
    args.role = claim["role"]
    args.predecessor = predecessor(claim, meta)
    args.verify_skill_maintain = is_verify_skill_maintain_issue(issue)
    work_types = {s for s in labels if s.startswith("mtw:type:")}
    previous = parse_candidate(claim.get("input"))
    baseline = previous["base"] if previous else record.get("base_sha")
    ordinary = (work_types in ({"mtw:type:bug"}, {QA_OPTIMIZATION_LABEL}, {TESTCASE_LABEL})
                and "mtw:regression" not in labels and not meta.get("mtw_published")
                and baseline == args.base)
    return ordinary, previous


def run_step(root, command, log):
    with log.open("xb") as stream:
        proc = subprocess.run(command, cwd=root, stdout=stream, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, timeout=3600, env=check_environment(command, root))
    return proc.returncode


def execute(selected, before, evidence, validate, *, run=run_step, cache=None):
    """Persist a receipt even on timeout. Tool output never enters the JSON response."""
    try:
        evidence = resolve_evidence_dir(evidence, Path.cwd())
    except ValueError:
        raise ValueError("Evidence must be outside the worktree") from None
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
    checkpoint = getattr(cache, "checkpoint", None)
    cmds_only = [cmd for _, cmd in steps]
    def _focused_lanes(step_list):
        if selected.get("project"):
            return None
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
        bool(selected.get("parallel"))
        or (not selected.get("project") and selected["mode"] == "full"
            and all(cwd == "." for cwd, _ in steps)
            and parallel_plan(selected.get("repository"), cmds_only) is not None)
        or focused_plan is not None
    )

    def run_index(number, cwd, cmd):
        log = folder / f"{number:02d}.log"
        start = time.monotonic()
        install = cache is not None and cwd == "." and cmd == selected.get("installer", [*FRONTEND, "ci"])
        resumed = checkpoint.restored(number) if checkpoint else None
        reused = bool(resumed or (install and cache.npm_ready()))
        timed_out = False
        try:
            if reused:
                log.write_text("Revalidated completed Dev lane\n" if resumed else "Verified existing Dev dependencies\n",
                               encoding="utf8")
                step_rc = 0
            else:
                if install:
                    cache.invalidate("npm.json")
                with gate_policy(selected):
                    step_rc = run(cwd, cmd, log)
                if install and step_rc == 0:
                    cache.remember_npm()
        except subprocess.TimeoutExpired:
            step_rc = 124
            timed_out = True
        except OSError:
            step_rc = 127
        row = dict(index=number, cwd=cwd, command=cmd, exit_code=step_rc, reused=reused,
                   seconds=round(time.monotonic() - start, 3), log=log.name)
        if resumed:
            row["resumed"] = resumed
        if timed_out:
            row["timed_out"] = True
        if step_rc and cwd == "." and transient_install(cmd, log):
            row["retryable_setup"] = True
        with lock:
            report["results"].append(row)
            report["results"].sort(key=lambda r: r["index"])
            write()
            if checkpoint:
                checkpoint.record(number, folder, report["results"])
        return row

    if can_parallel and focused_plan is None:
        results = parallel_execute(cmds_only, lambda i, cmd: run_index(i, steps[i-1][0], cmd),
                                   stop_on_failure=True, plan=selected.get("parallel"))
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
    failures = [r for r in report["results"] if r["exit_code"] != 0]
    if checkpoint:
        interrupted = bool(report["unchanged"] and failures and all(
            row.get("timed_out") or row.get("retryable_setup") for row in failures))
        if not checkpoint.finish(interrupted=interrupted):
            report.update(ok=False, unchanged=False, reason="checkpoint_changed")
    if failures and report["unchanged"] and all(r.get("retryable_setup") for r in failures):
        report["outcome"] = "retry"
    write()
    return dict(ok=report["ok"], mode=selected["mode"], planned=len(steps),
                resumed=sum("resumed" in r for r in report["results"]),
                reused=sum(r["reused"] for r in report["results"]),
                passed=sum(r["exit_code"] == 0 for r in report["results"]),
                parallel=can_parallel, **({"outcome": "retry"} if report.get("outcome") == "retry" else {}),
                failed_log=str(log) if rc else None, unchanged=report["unchanged"], summary=str(target))


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("workspace", "project", "repository", "branch", "issue", "ticket", "base", "evidence-dir"):
        parser.add_argument("--" + key, required=True)
    parser.add_argument("--profile")
    return parser


def main():
    import multica_api
    parser = build_parser()
    args = parser.parse_args()
    home = installed_home(__file__)
    if not home:
        parser.error("Run from the installed runtime")
    ws_tok = multica_api.workspace_id.set(args.workspace)
    prof_tok = multica_api.profile.set(args.profile)
    try:
        args.scope = scope_digest(dict(workspace=args.workspace, project=args.project,
                                       repository=args.repository, branch=args.branch,
                                       workflow_version=WORKFLOW_VERSION))
        ordinary, previous = authorize(multica_api.cli, args)
        prior = getattr(args, "predecessor", None)
        host_digest = None
        before = snapshot(args.base)
        if not before["paths"]:
            raise ValueError("Empty candidate")

        def inputs_current():
            # Only local inputs are checked inside a lane. The caller independently
            # verifies the current ticket and Run again before reporting success.
            try:
                return ((host_digest is None or digest(load_checks_spec(home / "checks.json")) == host_digest)
                        and all(before[key] == value for key, value in snapshot(args.base).items()))
            except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError):
                return False

        def valid():
            return (authorize(multica_api.cli, args) == (ordinary, previous)
                    and getattr(args, "predecessor", None) == prior and inputs_current())

        cwd_resolved = Path.cwd().resolve()
        role = getattr(args, "role", "dev")
        nstate = None
        native_file = home / "native.json"
        if native_file.is_file():
            try:
                loaded_nstate = json.loads(native_file.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_nstate, dict):
                    nstate = loaded_nstate
            except (OSError, ValueError):
                nstate = None
        if role == "scan":
            import playwright_agents as pw
            configured_scan = (
                ((nstate.get("scan_git_authorization") or {}).get("publish"))
                if isinstance(nstate, dict) else None
            )
            if configured_scan == "deny":
                raise ValueError("Scanbot catalog publication denied by scan_git_authorization")
            scan_paths = pw.validate_raw_diff_entries(
                _raw_diff_entries(before, args.base),
                allow_delete=True,
                allow_mode_change=False,
                label="Featurebot catalog",
            )
            bad_catalog = [p for p in scan_paths if not (p.startswith(".mtw/features/") and p.endswith(".json"))]
            if bad_catalog:
                raise ValueError(f"Disallowed Featurebot catalog path(s): {bad_catalog!r}")
            cat_path = ".mtw/features/index.json"
            if cat_path not in before["paths"]:
                legacy_p = f".mtw/features/{args.scope}.json"
                if legacy_p in before["paths"] or (cwd_resolved / legacy_p).is_file():
                    cat_path = legacy_p
            try:
                raw_cat = json.loads((cwd_resolved / cat_path).read_text(encoding="utf-8-sig"))
                if not isinstance(raw_cat, dict):
                    raise ValueError("Catalog index must be a JSON object")
            except (OSError, ValueError):
                raise ValueError("Missing or invalid feature catalog JSON") from None
            if configured_scan in ("allow", "split"):
                cat_mode = configured_scan
            else:
                cat_mode = "split" if raw_cat.get("format") == "mtw-features-v2" else "allow"
            selected = {
                "mode": "catalog",
                "steps": [
                    (".", DIFF),
                    (".", [
                        sys.executable,
                        str(Path(__file__).resolve().parent / "feature_catalog.py"),
                        "--repo", str(cwd_resolved),
                        "--workspace", args.workspace,
                        "--project", args.project,
                        "--repository", args.repository,
                        "--branch", args.branch,
                        "--path", cat_path,
                        "--mode", cat_mode,
                        "--base", args.base,
                        "--issue-worktree",
                    ]),
                ],
            }
            summary = execute(selected, before, args.evidence_dir, valid, cache=None)
            print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
            return 0 if summary["ok"] else 1
        if role == "testcase":
            import playwright_agents as pw
            tgrant = (nstate.get("test_git_authorization") or {}) if isinstance(nstate, dict) else {}
            configured_test = tgrant.get("publish") if isinstance(tgrant, dict) else None
            if configured_test == "deny":
                raise ValueError("Testcasebot test publication denied by test_git_authorization")
            if getattr(args, "verify_skill_maintain", False):
                vs_paths = pw.validate_raw_diff_entries(
                    _raw_diff_entries(before, args.base),
                    allow_delete=True,
                    allow_mode_change=True,
                    label="Verify skill",
                )
                validate_verify_skill_paths(vs_paths)
                selected = {
                    "mode": "verify_skill",
                    "steps": [
                        (".", DIFF),
                        (".", [
                            sys.executable,
                            str(Path(__file__).resolve().parent / "verify_skill.py"),
                            "validate",
                            "--repo-dir", str(cwd_resolved),
                            "--strict",
                        ]),
                    ],
                }
                summary = execute(selected, before, args.evidence_dir, valid, cache=None)
                print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
                return 0 if summary["ok"] else 1
            tscope = (tgrant.get("scope") or {}) if isinstance(tgrant, dict) else {}
            pw_root = (
                (tscope.get("playwright_root") if isinstance(tscope, dict) else None)
                or (tgrant.get("playwright_root") if isinstance(tgrant, dict) else None)
                or ""
            )
            pw_dir = (
                (tscope.get("playwright_test_dir") if isinstance(tscope, dict) else None)
                or (tgrant.get("playwright_test_dir") if isinstance(tgrant, dict) else None)
                or pw.DEFAULT_TEST_DIR
            )
            tc_paths = pw.validate_raw_diff_entries(
                _raw_diff_entries(before, args.base),
                allow_delete=False,
                allow_mode_change=False,
                label="Testbot",
            )
            pw.validate_testbot_paths(tc_paths, playwright_root=pw_root, playwright_test_dir=pw_dir)
        existing = {p for p in before["paths"] if Path(p).is_file() and Path(p).resolve() == cwd_resolved / p}
        host = load_checks_spec(home / "checks.json")
        host_digest = digest(host)
        spec = project_checks.at_revision(host, cwd_resolved, args.base, repository=args.repository, branch=args.branch)
        spec_digest = digest(spec)
        if previous and valid_sha(previous["tree"]):
            try:
                before["rework_paths"] = git_changed_paths(previous["tree"], before["tree"], git_fn=git)
            except subprocess.CalledProcessError:
                before["rework_paths"] = None
        selected = plan(spec, args.repository, before["paths"], ordinary=ordinary, existing=existing)
        # Separate checks.json namespace: Dev can never produce a Verify acceptance receipt,
        # while npm.json is shared by worktree path after cryptographic dependency verification.
        identity = ["dev-" + args.scope, args.issue, Path(__file__).resolve().parents[1].name]
        all_cmds = select_commands_for_paths(spec, None)
        cache = CheckCache(home, cwd_resolved, identity, all_cmds, args.ticket, None, mode="dev", spec=spec)
        rework_scoped = False
        if (selected["mode"] == "full" and ordinary and previous and valid_sha(previous["tree"])
                and before.get("rework_paths") and cache.has_dev_full(previous["tree"], spec_digest)):
            rework_paths = before["rework_paths"]
            existing_rework = existing | {
                p for p in rework_paths
                if SAFE_PATH.fullmatch(p) and ".." not in p.split("/")
                and (cwd_resolved / p).is_file() and (cwd_resolved / p).resolve() == cwd_resolved / p
            }
            rework_candidate = plan(spec, args.repository, rework_paths, ordinary=True, existing=existing_rework)
            safe_rework_delta = all(
                SAFE_PATH.fullmatch(p) and ".." not in p.split("/") and p in existing_rework and not SENSITIVE.search(p)
                for p in rework_paths
            )
            if rework_candidate["mode"] == "focused" or (
                safe_rework_delta and len(rework_candidate["steps"]) < len(selected["steps"])
            ):
                selected = rework_candidate
                rework_scoped = True
        if ordinary and selected.get("resume_lanes") and not rework_scoped and getattr(args, "run_id", None):
            cache.checkpoint = DevProgress(cache, selected, before, spec_digest, args.run_id, previous=prior,
                                           inputs_current=inputs_current)
        summary = execute(selected, before, args.evidence_dir, valid, cache=cache)
        if summary["ok"] and selected["mode"] == "full" and not rework_scoped and not summary.get("resumed"):
            cache.record_dev_full(before["tree"], spec_digest)
        if rework_scoped:
            summary["rework_scoped"] = True
        if "rework_paths" in before:
            summary["rework_paths"] = (before["rework_paths"] or [])[:12] if before["rework_paths"] is not None else None
        print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
        return 0 if summary["ok"] else 1
    finally:
        multica_api.profile.reset(prof_tok)
        multica_api.workspace_id.reset(ws_tok)


if __name__ == "__main__":
    raise SystemExit(main())
