"""Correlate landed fixes and run bounded regression checks, without changing a ticket."""
import hashlib
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import isolated_qa
import project_policy as policy
import qa_project
from general_delivery import github
from project_rsi import human_decision, require, scoped
from project_rsi_learning import regression_cases
from rsi_queue import held
from qa_paths import DOKI
from setup_workflow import git, repository_id


WORKFLOW = "github.com/raptoravis/team-workflow"
SKILL = ".agents/skills/multica-team-workflow"
GUEST = "scripts/doki_qa.mjs"
GUEST_TEST = "tests/doki_qa.test.mjs"
GUEST_FIXTURE = "scripts/doki_fixture_qa.mjs"
ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


def head(repo, expected, branch):
    require(repo.is_absolute() and repo.resolve() == repo and repository_id(repo) == expected, "仓库身份不符")
    ref = "refs/heads/" + branch
    git(repo, "check-ref-format", ref, timeout=5)
    sha, found = git(repo, "ls-remote", "--exit-code", "origin", ref, timeout=15).split()
    require(found == ref and re.fullmatch("[0-9a-f]{40}", sha), "远端分支身份不符")
    return sha


def history(repo, sha):
    # Read the actual branch tip even if the local checkout is behind. Never switch branches.
    try:
        git(repo, "--no-replace-objects", "cat-file", "-e", sha + "^{commit}", timeout=5)
    except RuntimeError:
        git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
            "origin", sha, timeout=25)
    rows = git(repo, "--no-replace-objects", "log", "-512", "--format=%H%x09%P%x09%s", sha, "--", timeout=15)
    return [line.split("\t", 2) for line in rows.splitlines() if line.count("\t") >= 2]


def linked(repo, tip, rows, identifier):
    """Subjects are untrusted. Retain only hashes and changed path names, never commands or text."""
    require(re.fullmatch(r"[A-Z][A-Z0-9_]*-[0-9]+", identifier), "工单编号无效")
    key = re.compile(r"(?<![A-Z0-9_])" + re.escape(identifier) + r"(?![A-Z0-9_])", re.I)
    matches, paths = [], set()
    candidates = 0
    for sha, parents, subject in rows:
        if not parents or not key.search(subject):
            continue
        if re.match(r"^(revert\b|回滚|撤销)", subject, re.I) or candidates == 4:
            break
        candidates += 1
        parent = parents.split()[0]
        require(all(re.fullmatch("[0-9a-f]{40}", v) for v in (sha, parent)), "提交身份无效")
        def changed(end):
            return set(git(repo, "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv",
                           "--name-only", "--no-renames", "-z", parent, end, "--", timeout=10).split("\0")) - {""}
        retained = changed(sha).intersection(changed(tip))
        if retained:
            matches.append(sha)
            paths.update(retained)
    return matches, paths


def guest_suite(root, workflow, tip, installed, env, test_digest):
    # Test the installed helper with the matching target branch test, outside both checkouts.
    helper = installed / GUEST
    require(helper.is_file() and helper.resolve() == helper, "缺少已部署的 QA 入口")
    expected = git(workflow, "--no-replace-objects", "show", f"{tip}:{SKILL}/{GUEST}", timeout=10)
    require(helper.read_text(encoding="utf8").strip() == expected.strip(), "QA 入口与合并版本不一致")
    test = git(workflow, "--no-replace-objects", "show", f"{tip}:{SKILL}/{GUEST_TEST}", timeout=10)
    require(hashlib.sha256(test.encode()).hexdigest() == test_digest, "QA 测试与管理员安装版本不一致")
    fixture = installed / GUEST_FIXTURE
    require(fixture.is_file() and fixture.resolve() == fixture
            and fixture.read_text(encoding="utf8").strip() == git(
                workflow, "--no-replace-objects", "show", f"{tip}:{SKILL}/{GUEST_FIXTURE}", timeout=10).strip(),
            "QA 夹具与合并版本不一致")
    for rel, body in ((GUEST, helper.read_bytes()), (GUEST_FIXTURE, fixture.read_bytes()), (GUEST_TEST, test.encode())):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(body)
    result = isolated_qa.run(["node", "--test", "--test-reporter=tap",
                              "--test-name-pattern=guest QA isolates only the local Google SDK", GUEST_TEST],
                             root, env, timeout=30)
    require(result.returncode == 0 and re.search(rb"(?m)^# pass 1\s*$", result.stdout)
            and b"guest QA isolates only the local Google SDK" in result.stdout, "游客 QA 回归未通过")
    return 1


def regression_plan(repo, tip):
    spec = policy.revision(repo, tip, policy.REGRESSION)
    patterns = {
        "frontend_inputs": r"[\w-]+(?:\.[\w-]+)*",
        "script_inputs": r"[\w-]+\.mjs",
        "public_scripts": r"public/[\w.-]+\.js",
        "auth_triggers": r"(?:[\w-]+/)+[\w.-]+\.[jt]s",
        "auth_tests": r"(?:[\w-]+/)+[\w.-]+\.test\.[jt]sx?",
    }
    require(isinstance(spec, dict) and spec.get("format") == "mtw-regression-v1"
            and spec.keys() == {"format", "timeout", "unit_root", *patterns}
            and type(spec["timeout"]) is int and 1 <= spec["timeout"] <= 180
            and isinstance(spec["unit_root"], str) and re.fullmatch(r"[\w-]+(?:/[\w-]+)*", spec["unit_root"]),
            "无效的回归配置")
    for key, pattern in patterns.items():
        paths = spec[key]
        require(policy.titles(paths) and all(re.fullmatch(pattern, p) and not p.startswith("-")
                                              and not p.endswith(".") for p in paths), "无效的回归输入")
    unit = spec["unit_root"] + "/"
    require(unit.split("/")[0] in spec["frontend_inputs"] and all(p.startswith(unit) for p in spec["auth_tests"]),
            "回归用例不在单元测试目录")
    layout = qa_project.revision_layout(repo, tip)
    cases = isolated_qa.case_plan(repo, tip)
    require(cases, "缺少同版本 QA 用例")
    require(cases.get("execution", {}).get("unit_root", spec["unit_root"]) == spec["unit_root"], "回归目录与 QA 配置不一致")
    frontend, scripts = layout["frontend"], layout["scripts"]
    inputs = [frontend + "/" + f for f in spec["frontend_inputs"] + spec["public_scripts"]]
    extra = [scripts + "/" + name for name in spec["script_inputs"]]
    auth = set(spec["auth_tests"])
    return dict(frontend=frontend, paths=inputs + extra, timeout=spec["timeout"], execution=cases.get("execution", {}),
                triggers=set(extra) | {frontend + "/" + p for p in (*auth, *spec["auth_triggers"])},
                auth=auth, units={k: {unit + path for path in row["vitest"]}
                                  for k, row in cases["suites"].items() if row.get("vitest")})


def frontend_suite(root, repo, tip, env, files, plan):
    src = root / "src"
    isolated_qa.extract_paths(repo, src, tip, plan["paths"])
    frontend = src / plan["frontend"]
    modules = repo / plan["frontend"] / "node_modules"
    require(modules.resolve() == modules, "前端依赖目录被重定向")
    with isolated_qa.qa_matrix.use(plan), isolated_qa.dependencies(frontend, modules, env):
        return isolated_qa.run_vitest(frontend, env, files, root / "result.json", timeout=plan["timeout"])


def suites(plan, paths, workflow_paths):
    if not plan:
        return []
    selected = []
    if paths.intersection(plan["triggers"]):
        selected.append("frontend_auth")
    for suite, tests in plan["units"].items():
        if any(plan["frontend"] + "/" + path in paths for path in tests - plan["auth"]):
            selected.append(suite)
    if f"{SKILL}/{GUEST}" in workflow_paths and f"{SKILL}/{GUEST_TEST}" in workflow_paths:
        selected.append("guest_sdk")
    return selected


def verify(home, binding, repos, tips, selected, plan):
    repo, workflow = repos
    installed = home / "releases" / binding["release"]
    checks = {}
    with tempfile.TemporaryDirectory(prefix="mtw-regression-") as tmp:
        root = Path(tmp).resolve()
        env = isolated_qa.clean_env(root)
        for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            env[name] = str(root)
        if "guest_sdk" in selected:
            try:
                count = guest_suite(root, workflow, tips[1], installed, env, binding.get("guest_test_digest"))
                checks["guest_sdk"] = dict(status="passed", tests=count)
            except ERRORS as exc:
                checks["guest_sdk"] = dict(status="failed", error=type(exc).__name__)
        files = set(plan["auth"] if "frontend_auth" in selected else ())
        for name in selected:
            files.update(plan["units"].get(name, ()))
        if files:
            try:
                count = frontend_suite(root, repo, tips[0], env, sorted(files), plan)
                checks["vitest"] = dict(status="passed", tests=count, files=len(files))
            except ERRORS as exc:
                checks["vitest"] = dict(status="failed", error=type(exc).__name__)
    return checks


def ci_evidence(state, tip):
    """Only count completed, successful configured checks on this exact SHA as CI evidence."""
    required = set(state.get("ci_checks") or [])
    if not required:
        return "not_configured"
    page = github(state, f"commits/{tip}/check-runs?filter=latest&per_page=100")
    rows = page["check_runs"]
    if page["total_count"] != len(rows):
        return "incomplete"
    relevant = [r for r in rows if r["name"] in required and r["head_sha"] == tip]
    if {r["name"] for r in relevant} != required:
        return "incomplete"
    return "passed" if all(r["status"] == "completed" and r["conclusion"] == "success"
                           for r in relevant) else "not_green"


def tips_for(state, repos):
    return (head(repos[0], state["repository"], state["branch"]), head(repos[1], WORKFLOW, "main"))


def qa_versions(home, state, binding, api):
    """Pin the actual deployed QA helper, even if only the RSI controller was updated."""
    releases = home / "releases"
    expected = releases / binding["release"] / GUEST
    require(expected.is_file() and expected.resolve() == expected, "缺少已安装的 QA 入口")
    roots = "|".join(re.escape(p) for p in (releases.as_uri(), releases.as_posix()))
    helper = re.compile(r"(?<![\w./:-])(?:" + roots + r")/([a-f0-9]{24})/" + re.escape(GUEST) + r"(?![\w./-])")
    expected_bytes = expected.read_bytes()
    versions = set()
    for worker in state["embedded"]["pools"]["qa"]:
        agent = api("agent", "get", worker["id"])
        require(agent["id"] == worker["id"] and agent["workspace_id"] == state["workspace"]
                and not agent.get("archived_at"), "QA 身份不符")
        instr = agent.get("instructions") or ""
        found = set(helper.findall(instr.replace("\\", "/")))
        require(len(found) == 1, "QA 运行版本尚未同步")
        version = next(iter(found))
        deployed = releases / version / GUEST
        require(deployed.is_file() and deployed.resolve() == deployed and deployed.read_bytes() == expected_bytes,
                "QA 运行版本尚未同步")
        versions.add(version)
    require(versions, "没有 QA 节点")
    return sorted(versions)


def check_one(home, state, binding, item, api, previous, authorize):
    from project_rsi_cases import fingerprint

    identifier = item["identifier"]
    source = Path(binding["source"])
    require(source.as_posix().endswith("/" + SKILL), "未找到 MTW 源仓库")
    repos = Path(state["repo_dir"]), source.parents[2]
    tips = tips_for(state, repos)
    pin = dict(identifier=identifier, fingerprint=fingerprint(item), release=binding["release"],
               guest_test_digest=binding.get("guest_test_digest"),
               project_sha=tips[0], workflow_sha=tips[1], repository=state["repository"], branch=state["branch"])

    def validate_live(selected):
        authorize()
        fresh = api("issue", "get", item["id"])
        require(scoped(fresh, state) and fresh["id"] == item["id"] and fresh["identifier"] == identifier
                and fingerprint(fresh) == pin["fingerprint"], "工单已变化")
        return qa_versions(home, state, binding, api) if "guest_sdk" in selected else []

    if previous.get("pin") == pin:
        if previous.get("status") == "no_match":
            return previous
        if previous.get("status") in ("passed", "partial"):
            if validate_live(previous["suites"]) == previous["qa_releases"]:
                return previous
    result = dict(pin=pin, status="no_match", human_decision=human_decision(item.get("metadata") or {}),
                  checked_at=datetime.now(timezone.utc).isoformat())
    project, workflow = [linked(repo, tip, history(repo, tip), identifier) for repo, tip in zip(repos, tips)]
    result.update(project_commits=project[0], workflow_commits=workflow[0])
    if not project[0] or not workflow[0]:
        return result
    plan = regression_plan(repos[0], tips[0]) if (state["repository"], state["branch"]) == DOKI else None
    selected = suites(plan, project[1], workflow[1])
    result["suites"] = selected
    if not selected:
        result["status"] = "uncovered"
        try:
            result["project_ci"] = ci_evidence(state, tips[0])
        except ERRORS:
            result["project_ci"] = "unavailable"
        return result

    result["qa_releases"] = validate_live(selected)
    result["environment"] = "local_snapshot"
    result["checks"] = verify(home, binding, repos, tips, selected, plan)
    if validate_live(selected) != result["qa_releases"] or tips_for(state, repos) != tips:
        result["status"] = "stale"
    elif not result["checks"] or any(row["status"] != "passed" for row in result["checks"].values()):
        result["status"] = "failed"
    elif set(result["checks"]) == {"guest_sdk", "vitest"}:
        result["status"] = "passed"
    else:
        result["status"] = "partial"
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    return result


def review(home, state, binding, data, items, report, api, now, authorize, *, priority=None):
    """Rotate one eligible issue per scan, independently of the model's retry cooldown."""
    if (report.get("hold") or not binding.get("release") or not state.get("repo_dir")
            or state["repository"] == WORKFLOW):
        return None
    scanned = {r["issue"] for r in report["issues"]}
    tracked = {case["issue"] for case in data["cases"].values()}
    candidates = [i for i in items if scoped(i, state) and (i["id"] == priority or i["id"] in tracked
                  or i["identifier"] in scanned and (held(i) or i["status"] == "blocked"))]
    if not candidates:
        return None
    records = data.setdefault("regressions", {})
    repairs = regression_cases(data, now)

    def needs_check(iid):
        return iid in repairs and records.get(iid, {}).get("repair_case") != repairs[iid]

    item = min(candidates, key=lambda i: (i["id"] != priority, not needs_check(i["id"]),
                                         records.get(i["id"], {}).get("at", 0), i["id"]))
    try:
        # Re-run a previously green check once when the repaired issue regresses,
        # even if the two Git tips and the issue fingerprint are unchanged.
        previous = {} if needs_check(item["id"]) else records.get(item["id"], {})
        result = check_one(home, state, binding, item, api, previous, authorize)
    except ERRORS as exc:
        # Never include Git/CLI output, test logs or sensitive ticket text.
        result = dict(identifier=item["identifier"], status="unavailable", error=type(exc).__name__)
    records[item["id"]] = dict(result, at=int(now.timestamp()))
    if item["id"] in repairs:
        records[item["id"]]["repair_case"] = repairs[item["id"]]
    return records[item["id"]]
