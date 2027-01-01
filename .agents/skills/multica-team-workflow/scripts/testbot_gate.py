"""Run-scoped Testbot evidence. A failed or interrupted check blocks this Run."""
import argparse
from contextlib import suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time

from installation_lock import installation_lock
import multica_api
from native_contract import TEST_BASELINE_BLOCKED_KEY
from publisher_check import require_local
from resources import save
from runtime_bundle import installed_home
from setup_workflow import repository_id
import testbot_deploy as deploy
import project_policy as policy


def git(repo, *args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=repo, timeout=60).decode().strip()


def daemon_task_id(repo):
    """Recover a missing task ID from the exact daemon workdir and two live platform records."""
    from native_autopilots import legacy_test_spec

    home = installed_home(__file__)
    if not home:
        raise ValueError("Missing Multica task ID outside an installed release")
    state = multica_api.load(home / "native.json")
    nodes = [n for n in state["agents"] if n.get("role") in ("Testcasebot", "Testbot")]
    if (len(nodes) != 1 or Path(nodes[0]["working_directory"]).resolve() != Path(repo).resolve()
            or repository_id(repo) != state["repository"]):
        raise ValueError("Testbot worktree mismatch")
    node = nodes[0]
    aid = node["agent_id"]
    rid = state["test_autopilot_id"]
    workspace = state["workspace"]
    directory = Path(os.environ.get("MULTICA_TASK_WORK_DIR") or Path.cwd())
    context = directory / ".multica" / "daemon_task_context.json"
    if (not directory.is_absolute() or context.resolve() != context or not context.is_file()
            or os.environ.get("MULTICA_AGENT_ID", aid) != aid
            or os.environ.get("MULTICA_WORKSPACE_ID", workspace) != workspace):
        raise ValueError("Missing or conflicting Multica task context; launch in the original task workdir")
    marker = multica_api.load(context)
    if marker.get("managed_by") != "multica-daemon-task" or marker.get("agent_id") != aid:
        raise ValueError("Testbot daemon context mismatch")

    token = multica_api.workspace_id.set(workspace)
    profile = multica_api.profile.set(state.get("profile") or None)
    try:
        live = multica_api.parallel_reads({
            "rule": lambda: multica_api.cli("autopilot", "get", rid)["autopilot"],
            "runs": lambda: multica_api.cli("autopilot", "runs", rid, "--limit", "10")["runs"],
            "tasks": lambda: multica_api.cli("agent", "tasks", aid, "--limit", "20"),
        })
    finally:
        multica_api.profile.reset(profile)
        multica_api.workspace_id.reset(token)
    expected = dict(id=rid, workspace_id=workspace, project_id=state["project"], status="active",
                    created_by_type="member", created_by_id=state["owner"], execution_mode="run_only",
                    assignee_type="agent", assignee_id=aid, description=legacy_test_spec(state)["prompt"])
    if any(live["rule"].get(k) != v for k, v in expected.items()):
        raise ValueError("Testbot automation inactive or changed")
    tasks = [row for row in live["tasks"] if row.get("status") == "running"]
    runs = [row for row in live["runs"] if row.get("status") == "running"]
    if len(tasks) != 1 or len(runs) != 1:
        raise ValueError("No unique live Testbot Run")
    task, run = tasks[0], runs[0]
    if (task.get("workspace_id") != workspace or task.get("agent_id") != aid
            or task.get("runtime_id") != state["bindings"][node["agent_name"]]
            or task.get("kind") != "autopilot" or not task.get("work_dir")
            or Path(task["work_dir"]).resolve() != directory.resolve() or run.get("autopilot_id") != rid
            or run.get("source") not in ("manual", "schedule") or not run.get("id")
            or task.get("autopilot_run_id") != run["id"] or task.get("id") != run.get("task_id")):
        raise ValueError("Testbot task and Run do not match the daemon workdir")
    return task["id"]


def receipt_path(repo):
    task = os.environ.get("MULTICA_TASK_ID")
    if not task:
        try:
            task = daemon_task_id(repo)
        except (OSError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError("Unable to verify live Testbot identity") from error
    if not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", task):
        raise ValueError("Missing Multica task ID")
    folder = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    path = folder / f"mtw-testbot-{task}.json"
    if not folder.is_absolute() or path.is_symlink() or path.resolve() != path:
        raise ValueError("Invalid Testbot receipt path")
    cutoff = time.time() - 7 * 86400
    for old in folder.glob("mtw-testbot-*.json"):
        if old != path and not old.is_symlink():
            with suppress(OSError):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
    return path


def read_state(path, base):
    if not path.exists():
        return {"base": base, "task": path.stem, "checks": 0}
    state = json.loads(path.read_text(encoding="utf8"))
    if state["base"] != base or state["task"] != path.stem or state["status"] != "passed":
        raise ValueError("Testbot baseline changed or this Run has a failed or incomplete test")
    return state


def checked_tree(repo, base, *, committed=False):
    head = git(repo, "rev-parse", "HEAD")
    if not committed and head != base:
        raise ValueError("Testbot HEAD changed")
    if git(repo, "ls-files", "--others", "--exclude-standard") or git(repo, "diff", "--name-only"):
        raise ValueError("Unstaged changes would invalidate test evidence")
    tree = git(repo, "write-tree")
    if committed and git(repo, "rev-parse", "HEAD^{tree}") != tree:
        raise ValueError("Index differs from the commit")
    return tree


def check_report(data, minimum):
    stats = data["stats"]
    if (data.get("errors") != [] or type(stats["expected"]) is not int or stats["expected"] < minimum
            or any(stats[key] != 0 for key in ("unexpected", "flaky", "skipped"))):
        raise ValueError("Incomplete or non-green Playwright report")
    return stats["expected"]


def wait_for_port(port):
    # Other worktrees run their own Vite fixtures. Do not reuse a foreign server.
    deadline = time.monotonic() + 120
    while True:
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return
        if time.monotonic() >= deadline:
            raise ValueError(f"Local Playwright port {port} is busy")
        time.sleep(2)


def portable_gates(repo, base):
    """Opted-in local suites do not imply access to a live QA environment."""
    home = installed_home(__file__)
    if home is None or not (home / "native.json").is_file():
        return None
    state = multica_api.load(home / "native.json")
    repository = repository_id(repo)
    if repository != state.get("repository") or not policy.enabled(
            repo, base, repository, state.get("branch"), "test_gates"):
        return None
    return gates(repo, base, portable=True)


def gates(repo, base, *, portable=False):
    doc = policy.revision(repo, base, policy.GATES)
    policy.test_runner(doc or {})
    contract = {} if portable else deploy.coverage(doc)
    floors = contract.get("smoke", {})
    if portable and (not doc or set(doc) - {"format", "frontend", "smoke", "cli", "runner"}):
        raise ValueError("Portable test gates require a local project plan")
    if (doc.get("format") != "mtw-gates-v1" or not policy.component(doc.get("frontend"))
            or not isinstance(doc.get("smoke"), list) or not (0 if portable else 1) <= len(doc["smoke"]) <= 32):
        raise ValueError("Invalid project test gates")
    seen = set()
    for row in doc["smoke"]:
        if (not isinstance(row, dict) or not policy.component(row.get("name")) or row["name"] in seen
                or not policy.playwright_config(row.get("config")) or not policy.spec_name(row.get("spec"))
                or (row.get("project") is not None and not policy.component(row["project"]))
                or (row["name"] in floors and row.get("project") != floors[row["name"]]["project"])
                or type(row.get("port")) is not int or not 1024 <= row["port"] <= 65535
                or type(row.get("minimum")) is not int or row["minimum"] < floors.get(row["name"], {}).get("minimum", 1)):
            raise ValueError("Invalid or weakened smoke suite")
        seen.add(row["name"])
    cli = doc.get("cli")
    if portable and "cli" not in doc and seen:
        return doc
    if (not floors.keys() <= seen or not isinstance(cli, dict)
            or not isinstance(cli.get("root"), str) or not all(policy.component(p) for p in cli["root"].split("/"))
            or not policy.component(cli.get("tests")) or type(cli.get("minimum")) is not int
            or cli["minimum"] < contract.get("cli", 1) or not policy.titles(cli.get("required"))):
        raise ValueError("Invalid or weakened mandatory test gates")
    if not portable:
        deploy.check_ids(cli.get("ids"), contract["cli_ids"], len(cli["required"]))
    return doc


def smoke(repo, plan=None):
    """Local smoke suites have independent loopback servers and need no deployment."""
    plan = plan or gates(repo, git(repo, "rev-parse", "HEAD"))
    root = policy.directory(repo, plan["frontend"])
    total = 0
    for row in plan["smoke"]:
        name, minimum, port = row["name"], row["minimum"], row["port"]
        wait_for_port(port)
        with tempfile.TemporaryDirectory(prefix="mtw-playwright-") as temp:
            report = Path(temp) / "report.json"
            binary, workers = policy.test_runner(plan)
            cmd = ["node", binary, "test",
                   "--config", row["config"], row["spec"],
                   "--retries=0", f"--workers={workers}", "--reporter=json", "--output", str(Path(temp) / "results")]
            if row.get("project"):
                cmd.append("--project=" + row["project"])
            local = ",".join(filter(None, [os.getenv("NO_PROXY"), "127.0.0.1", "localhost"]))
            result = subprocess.run(cmd, cwd=root, timeout=plan.get("runner", {}).get("smoke_timeout", 360),
                                    env=dict(os.environ, PLAYWRIGHT_JSON_OUTPUT_FILE=str(report), NO_PROXY=local))
            if not report.is_file():
                raise ValueError(f"{name} report missing, exit {result.returncode}")
            data = json.loads(report.read_text(encoding="utf8"))
            print(name, data["stats"], flush=True)
            if result.returncode:
                failed_cases = [
                    deploy._classify_e2e_failure(spec)
                    for spec in deploy._iter_specs(data.get("suites"))
                    if isinstance(spec, dict) and not spec.get("ok", True)
                ][:10]
                raise ValueError(f"{name} failed, exit {result.returncode}, diagnostics: {failed_cases}")
            total += check_report(data, minimum)
    return total


def cli_regression(repo, plan=None):
    """Keep TAP output private, including test fixtures and failure diagnostics."""
    plan = plan or gates(repo, git(repo, "rev-parse", "HEAD"))
    policy.test_runner(plan)
    cli = plan["cli"]
    root = policy.directory(repo, cli["root"])
    tests = policy.directory(root, cli["tests"])
    files = sorted(path.relative_to(root).as_posix() for path in tests.glob(plan.get("runner", {}).get("cli_pattern", "*.test.mjs")))
    if (not files or not root.resolve().is_relative_to(repo.resolve())
            or any(not policy.relative(name) or (root / name).resolve() != root.resolve() / name for name in files)):
        raise ValueError("CLI suite unavailable")
    result = subprocess.run(["node", "--test", "--test-reporter=tap", *files], cwd=root,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=plan.get("runner", {}).get("cli_timeout", 240))
    lines = result.stdout.decode("utf8", errors="replace").splitlines()
    # Node includes both parents and nested tests in the final TAP totals.
    passed = [line.lstrip() for line in lines if re.match(r"^(?:    )*ok \d+ - ", line)]
    rejected = any(re.match(r"^\s*not ok\b", line) for line in lines)
    count = len(passed)
    summary = [f"# tests {count}", f"# pass {count}", "# fail 0", "# cancelled 0", "# skipped 0", "# todo 0"]
    if (result.returncode or rejected or count < cli["minimum"] or any(lines.count(row) != 1 for row in summary)
            or any(sum(line.split(" - ", 1)[1].startswith(case) for line in passed) != 1 for case in cli["required"])):
        raise ValueError(f"CLI suite failed or incomplete (exit {result.returncode}, passed {count})")
    return count


def test_argv(command, *, cwd=None, windows=os.name == "nt"):
    """Windows looks up the executable before switching to the subprocess cwd."""
    interpreter = re.fullmatch(r"(\.venv(?:-[\w-]+)?)/scripts/python(?:\.exe)?",
                               command[0].replace("\\", "/").removeprefix("./"), flags=re.I)
    if windows and cwd is not None and interpreter:
        resolved_cwd = Path(cwd).resolve()
        venv = resolved_cwd / interpreter[1]
        scripts_dir = venv / "Scripts"
        python = scripts_dir / "python.exe"
        if (
            venv.is_symlink() or python.is_symlink()
            or scripts_dir.is_symlink()
            or not scripts_dir.resolve().is_relative_to(resolved_cwd)
            or not python.is_file()
        ):
            raise ValueError("Missing or redirected test environment interpreter")
        return [str(python), *command[1:]]
    if not windows or command[0].lower() not in ("npm", "npm.cmd", "npx", "npx.cmd"):
        return command
    is_npx = command[0].lower().startswith("npx")
    shim = shutil.which("npx.cmd" if is_npx else "npm.cmd")
    node = shutil.which("node.exe")
    if shim and node:
        cli_script = "npx-cli.js" if is_npx else "npm-cli.js"
        entry = Path(shim).parent / "node_modules" / "npm" / "bin" / cli_script
        if entry.is_file():
            return [node, str(entry), *command[1:]]
    raise ValueError(f"{'npx' if is_npx else 'npm'} CLI unavailable; use node with the test runner entry point")


def _sync_baseline_blocked(repo, base, task_id, *, clear=False):
    """Best-effort CONTROL status for Testbot baseline gate failures without faking publication heartbeat."""
    home = installed_home(__file__)
    if not home:
        return False
    try:
        state = multica_api.load(home / "native.json")
        nodes = [n for n in state.get("agents", []) if n.get("role") in ("Testcasebot", "Testbot")]
        if (len(nodes) != 1 or Path(nodes[0]["working_directory"]).resolve() != Path(repo).resolve()
                or repository_id(repo) != state.get("repository")):
            return False
        control = state.get("control_issue")
        workspace = state.get("workspace")
        if not control or not workspace:
            return False
        token = multica_api.workspace_id.set(workspace)
        prof = multica_api.profile.set(state.get("profile") or None)
        try:
            if clear:
                meta = (multica_api.cli("issue", "get", control).get("metadata") or {})
                if TEST_BASELINE_BLOCKED_KEY in meta:
                    multica_api.cli("issue", "metadata", "delete", control, "--key", TEST_BASELINE_BLOCKED_KEY)
            else:
                payload = json.dumps(
                    dict(
                        at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        base=base,
                        phase="baseline",
                        task_id=task_id,
                    ),
                    separators=(",", ":"),
                    sort_keys=True,
                )
                multica_api.cli(
                    "issue", "metadata", "set", control,
                    "--key", TEST_BASELINE_BLOCKED_KEY,
                    "--type", "string",
                    "--value", payload,
                )
            return True
        finally:
            multica_api.profile.reset(prof)
            multica_api.workspace_id.reset(token)
    except Exception:
        return False


def record(repo, base, phase, cwd, command):
    repo = repo.resolve(strict=True)
    path = receipt_path(repo)
    task_id = path.stem.removeprefix("mtw-testbot-")
    with installation_lock(path, "Testbot check"):
        state = read_state(path, base)
        state["status"] = "running"
        save(path, state)  # Interrupted processes must never leave an older green receipt.
        baseline_started = False
        try:
            if git(repo, "rev-parse", "HEAD") != base:
                raise ValueError("Testbot HEAD changed")
            if phase == "baseline":
                require_local(repo, clean=True)
                if state.get("baseline"):
                    raise ValueError("This Run already recorded its baseline")
                if repository_id(repo) == deploy.DOKI:
                    baseline_started = True
                    is_dev_target = deploy.is_dev(repo)
                    if is_dev_target:
                        deploy.require_version(repo, base, git)
                    plan = gates(repo, base)
                    state["gates"] = policy.digest(plan)
                    state["browser_tests"] = smoke(repo, plan)
                    if is_dev_target:
                        state["cli_tests"] = cli_regression(repo, plan)
                        state["online_e2e"] = deploy.online(repo, base, git)
                else:
                    if not command:
                        raise ValueError("A baseline test command is required")
                    baseline_started = True
                    plan = portable_gates(repo, base)
                    if plan:
                        state["gates"] = policy.digest(plan)
                        state["browser_tests"] = smoke(repo, plan)
                        if "cli" in plan:
                            state["cli_tests"] = cli_regression(repo, plan)
            elif not state.get("baseline"):
                raise ValueError("Run the baseline first")
            if phase == "final":
                tree = checked_tree(repo, base)
                if "tree" in state and state["tree"] != tree:
                    raise ValueError("Staged tree changed between final tests; restart verification in a new Run")
                if tree == git(repo, "rev-parse", "HEAD^{tree}"):
                    raise ValueError("No staged test changes")
            if command:
                directory = (repo / cwd).resolve(strict=True)
                if not directory.is_relative_to(repo):
                    raise ValueError("Test directory outside worktree")
                subprocess.run(test_argv(command, cwd=directory), cwd=directory, check=True, timeout=1200)
            elif phase != "baseline":
                raise ValueError("A test command is required")
            if phase == "baseline":
                require_local(repo, clean=True)
                state["baseline"] = True
            if phase == "final":
                if checked_tree(repo, base) != tree:
                    raise ValueError("Test files changed during verification")
                state["tree"] = tree
            state.update(status="passed", checks=state["checks"] + 1)
        except BaseException as exc:
            state["status"] = "failed"
            save(path, state)
            if baseline_started and isinstance(exc, Exception):
                _sync_baseline_blocked(repo, base, task_id, clear=False)
            raise
        save(path, state)
        if phase == "baseline":
            _sync_baseline_blocked(repo, base, task_id, clear=True)
        return state


def require_green(repo, base, committed):
    path = receipt_path(repo)
    with installation_lock(path, "Testbot publication"):
        state = read_state(path, base)
        if not state.get("baseline") or state["checks"] < 2 or state.get("tree") != checked_tree(repo, base, committed=committed):
            raise ValueError("Missing successful verification for this task, base and exact publication tree")
        live = repository_id(repo) == deploy.DOKI
        plan = gates(repo, base) if live else portable_gates(repo, base)
        if plan:
            if "format" in plan and state.get("gates") != policy.digest(plan):
                raise ValueError("Stale project test gates")
            if state.get("browser_tests", 0) < sum(row["minimum"] for row in plan["smoke"]):
                raise ValueError("Missing mandatory local browser regressions")
            if (live and deploy.is_dev(repo)) or (not live and "cli" in plan):
                if type(state.get("cli_tests")) is not int or state["cli_tests"] < plan["cli"]["minimum"]:
                    raise ValueError("Missing mandatory CLI regression evidence")
                if live:
                    deploy.verify_receipt(repo, base, state.get("online_e2e"), git)
        return state["checks"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--phase", required=True, choices=("baseline", "check", "final"))
    parser.add_argument("--cwd", default=".")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    require_local(args.repo)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        print(json.dumps(record(args.repo, args.base, args.phase, args.cwd, command)))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Testbot gate blocked: {exc}\n")
