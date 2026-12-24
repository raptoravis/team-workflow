"""Run-scoped Testbot execution gate for OTW. A failed or interrupted check blocks publication."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import testbot_deploy as deploy
from installation_lock import installation_lock
from publisher_check import check_publisher_worktree, repo_origin
from state_store import load_runtime_state, save_runtime_state, state_lock, write_json

RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,79}$")
CLI_MINIMUM = 64
CLI_CASES = (
    "full CLI workflow:",
    *(
        "asset transaction preserves the previous tree and can retry after " + fault
        for fault in ("last digest mismatch", "partial staging write", "project rename")
    ),
)


def git(repo: str | Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args],
        cwd=repo,
        timeout=60,
    ).decode("utf-8", errors="replace").strip()


def resolve_base_sha(repo: Path, base: str, *, committed: bool = False) -> str:
    cleaned = (base or "").strip()
    if cleaned.upper() == "HEAD":
        ref = "HEAD^1" if committed else "HEAD"
        return git(repo, "rev-parse", ref)
    return cleaned


def resolve_run_id(base: str, explicit_run_id: str | None = None) -> str:
    raw = (
        explicit_run_id
        or os.environ.get("OTW_TESTBOT_RUN_ID")
        or os.environ.get("ORCA_DISPATCH_ID")
        or os.environ.get("OTW_TICKET")
        or f"head-{base[:12]}"
    ).strip()
    if raw.startswith("scheduled."):
        suffix = (
            os.environ.get("ORCA_DISPATCH_ID")
            or os.environ.get("ORCA_AUTOMATION_RUN_ID")
            or base[:12]
        ).strip()
        suffix = re.sub(r"[^A-Za-z0-9._-]+", "-", suffix).strip("-")[:16]
        if suffix and not raw.endswith(f"-{suffix}"):
            raw = f"{raw[:60]}-{suffix}"
    if not RUN_ID_RE.fullmatch(raw):
        raise ValueError(f"Invalid Testbot run identifier: {raw!r}")
    return raw


def receipt_path(repo: Path, base: str, *, run_id: str | None = None) -> Path:
    rid = resolve_run_id(base, run_id)
    git_dir_raw = git(repo, "rev-parse", "--git-dir")
    folder = Path(git_dir_raw)
    if not folder.is_absolute():
        folder = (repo / folder).resolve()
    path = folder / f"otw-testbot-{rid}.json"
    if path.is_symlink():
        raise ValueError("Invalid Testbot receipt path")
    cutoff = time.time() - 7 * 86400
    for old in folder.glob("otw-testbot-*.json"):
        if old != path and not old.is_symlink():
            with suppress(OSError):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
    return path


def read_state(path: Path, base: str) -> dict[str, Any]:
    if not path.exists():
        return {"base": base, "task": path.stem, "checks": 0}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("base") != base or state.get("task") != path.stem or state.get("status") != "passed":
        raise ValueError("Testbot baseline changed or this Run has a failed or incomplete test")
    return state


def checked_tree(repo: Path, base: str, *, committed: bool = False) -> str:
    head = git(repo, "rev-parse", "HEAD")
    if not committed and head != base:
        raise ValueError("Testbot HEAD changed")
    if git(repo, "ls-files", "--others", "--exclude-standard") or git(repo, "diff", "--name-only"):
        raise ValueError("Unstaged changes would invalidate test evidence")
    tree = git(repo, "write-tree")
    if committed and git(repo, "rev-parse", "HEAD^{tree}") != tree:
        raise ValueError("Index differs from the commit")
    return tree


def check_report(data: dict[str, Any], minimum: int) -> int:
    stats = data["stats"]
    if (
        data.get("errors") != []
        or type(stats["expected"]) is not int
        or stats["expected"] < minimum
        or any(stats[key] != 0 for key in ("unexpected", "flaky", "skipped"))
    ):
        raise ValueError("Incomplete or non-green Playwright report")
    return stats["expected"]


def wait_for_port(port: int) -> None:
    deadline = time.monotonic() + 120
    while True:
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", port)) != 0:
                return
        if time.monotonic() >= deadline:
            raise ValueError(f"Local Playwright port {port} is busy")
        time.sleep(2)


def smoke(repo: Path) -> int:
    root = repo / "frontend"
    total = 0
    for name, minimum, port in (("director-transport", 7, 15191), ("conversation-notice", 17, 15263)):
        wait_for_port(port)
        with tempfile.TemporaryDirectory(prefix="otw-playwright-") as temp:
            report = Path(temp) / "report.json"
            cmd = [
                "node",
                "node_modules/@playwright/test/cli.js",
                "test",
                "--config",
                f"tests/playwright/playwright.{name}.config.ts",
                f"{name}.spec.ts",
                "--retries=0",
                "--workers=1",
                "--reporter=json",
                "--output",
                str(Path(temp) / "results"),
            ]
            if name == "conversation-notice":
                cmd.append("--project=chromium")
            local = ",".join(filter(None, [os.getenv("NO_PROXY"), "127.0.0.1", "localhost"]))
            result = subprocess.run(
                cmd,
                cwd=root,
                timeout=360,
                env=dict(os.environ, PLAYWRIGHT_JSON_OUTPUT_FILE=str(report), NO_PROXY=local),
                check=False,
            )
            if not report.is_file():
                raise ValueError(f"{name} report missing, exit {result.returncode}")
            data = json.loads(report.read_text(encoding="utf-8"))
            if result.returncode:
                failed_cases = [
                    deploy._classify_e2e_failure(spec)
                    for spec in deploy._iter_specs(data.get("suites"))
                    if isinstance(spec, dict) and not spec.get("ok", True)
                ][:10]
                raise ValueError(f"{name} failed, exit {result.returncode}, diagnostics: {failed_cases}")
            total += check_report(data, minimum)
    return total


def cli_regression(repo: Path) -> int:
    root = repo / "packages" / "doki-cli"
    files = sorted(path.relative_to(root).as_posix() for path in (root / "tests").glob("*.test.mjs"))
    if not files or not root.resolve().is_relative_to(repo.resolve()):
        raise ValueError("CLI suite unavailable")
    result = subprocess.run(
        ["node", "--test", "--test-reporter=tap", *files],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=240,
        check=False,
    )
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    passed = [line for line in lines if re.match(r"^ok \d+ - ", line)]
    count = len(passed)
    summary = [
        f"# tests {count}",
        f"# pass {count}",
        "# fail 0",
        "# cancelled 0",
        "# skipped 0",
        "# todo 0",
    ]
    if (
        result.returncode
        or count < CLI_MINIMUM
        or any(lines.count(row) != 1 for row in summary)
        or any(sum(line.split(" - ", 1)[1].startswith(case) for line in passed) != 1 for case in CLI_CASES)
    ):
        raise ValueError(f"CLI suite failed or incomplete (exit {result.returncode}, passed {count})")
    return count


def test_argv(command: list[str], *, cwd: Path | None = None, windows: bool = os.name == "nt") -> list[str]:
    """Resolve local .venv Python or npm/npx shims reliably on Windows."""
    if windows and cwd is not None and command[0].replace("\\", "/").removeprefix("./").lower() in (
        ".venv/scripts/python.exe",
        ".venv/scripts/python",
    ):
        resolved_cwd = Path(cwd).resolve()
        scripts_dir = resolved_cwd / ".venv" / "Scripts"
        python_exe = scripts_dir / "python.exe"
        if (
            (resolved_cwd / ".venv").is_symlink()
            or scripts_dir.is_symlink()
            or not scripts_dir.resolve().is_relative_to(resolved_cwd)
            or not python_exe.is_file()
        ):
            raise ValueError("Missing or redirected test environment interpreter")
        return [str(python_exe), *command[1:]]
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


def _is_doki_repo(repo: Path) -> bool:
    try:
        return repo_origin(repo).casefold() == deploy.DOKI_REPO
    except (RuntimeError, ValueError):
        return False


def _sync_baseline_blocked(
    state_dir: str | Path | None,
    base: str,
    run_id: str,
    *,
    clear: bool = False,
) -> bool:
    raw = state_dir or os.environ.get("OTW_STATE_DIR")
    if not raw:
        return False
    try:
        home = Path(raw).expanduser().resolve()
        if not (home / "config.json").is_file():
            return False
        with state_lock(home):
            rt = load_runtime_state(home)
            if clear:
                rt.pop("test_baseline_blocked", None)
            else:
                rt["test_baseline_blocked"] = {
                    "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "base": base,
                    "phase": "baseline",
                    "run_id": run_id,
                }
            save_runtime_state(home, rt)
        return True
    except Exception:
        return False


def record(
    repo: Path,
    base: str,
    phase: str,
    cwd: str,
    command: list[str],
    *,
    state_dir: str | Path | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    repo_path = repo.resolve(strict=True)
    base = resolve_base_sha(repo_path, base, committed=False)
    path = receipt_path(repo_path, base, run_id=run_id)
    rid = path.stem.removeprefix("otw-testbot-")
    with installation_lock(path, "Testbot check"):
        if phase == "baseline" and (run_id or "").strip().startswith("scheduled.") and path.exists():
            with suppress(OSError):
                path.unlink()
        state = read_state(path, base)
        state["status"] = "running"
        write_json(path, state)
        baseline_started = False
        tree = ""
        try:
            if git(repo_path, "rev-parse", "HEAD") != base:
                raise ValueError("Testbot HEAD changed")
            if phase == "baseline":
                chk = check_publisher_worktree(repo_path, require_clean=True)
                if not chk["ok"]:
                    raise ValueError(f"Worktree not ready for baseline: {chk['reasons']}")
                if state.get("baseline"):
                    raise ValueError("This Run already recorded its baseline")
                if _is_doki_repo(repo_path):
                    baseline_started = True
                    is_dev_target = deploy.is_dev(repo_path, state_dir=state_dir)
                    if is_dev_target:
                        deploy.require_version(repo_path, base, git)
                    state["browser_tests"] = smoke(repo_path)
                    if is_dev_target:
                        state["cli_tests"] = cli_regression(repo_path)
                        state["online_e2e"] = deploy.online(repo_path, base, git)
                elif not command:
                    raise ValueError("A baseline test command is required")
                else:
                    baseline_started = True
            elif not state.get("baseline"):
                raise ValueError("Run the baseline first")
            if phase == "final":
                tree = checked_tree(repo_path, base)
                if "tree" in state and state["tree"] != tree:
                    raise ValueError("Staged tree changed between final tests; restart verification in a new Run")
                if tree == git(repo_path, "rev-parse", "HEAD^{tree}"):
                    raise ValueError("No staged test changes")
            if command:
                directory = (repo_path / cwd).resolve(strict=True)
                if not directory.is_relative_to(repo_path):
                    raise ValueError("Test directory outside worktree")
                subprocess.run(test_argv(command, cwd=directory), cwd=directory, check=True, timeout=1200)
            elif phase != "baseline":
                raise ValueError("A test command is required")
            if phase == "baseline":
                chk_after = check_publisher_worktree(repo_path, require_clean=True)
                if not chk_after["ok"]:
                    raise ValueError(f"Baseline polluted worktree: {chk_after['reasons']}")
                state["baseline"] = True
            if phase == "final":
                if checked_tree(repo_path, base) != tree:
                    raise ValueError("Test files changed during verification")
                state["tree"] = tree
            state.update(status="passed", checks=int(state.get("checks") or 0) + 1)
        except BaseException as exc:
            state["status"] = "failed"
            write_json(path, state)
            if baseline_started and isinstance(exc, Exception):
                _sync_baseline_blocked(state_dir, base, rid, clear=False)
            raise
        write_json(path, state)
        if phase == "baseline":
            _sync_baseline_blocked(state_dir, base, rid, clear=True)
        return state


def require_green(
    repo: Path,
    base: str,
    committed: bool,
    *,
    state_dir: str | Path | None = None,
    run_id: str | None = None,
) -> int:
    repo_path = repo.resolve(strict=True)
    base = resolve_base_sha(repo_path, base, committed=committed)
    path = receipt_path(repo_path, base, run_id=run_id)
    with installation_lock(path, "Testbot publication"):
        state = read_state(path, base)
        if (
            not state.get("baseline")
            or int(state.get("checks") or 0) < 2
            or state.get("tree") != checked_tree(repo_path, base, committed=committed)
        ):
            raise ValueError("Missing successful verification for this run, base and exact publication tree")
        if _is_doki_repo(repo_path):
            if int(state.get("browser_tests") or 0) < 24:
                raise ValueError("Missing mandatory local browser regressions")
            if deploy.is_dev(repo_path, state_dir=state_dir):
                if type(state.get("cli_tests")) is not int or state["cli_tests"] < CLI_MINIMUM:
                    raise ValueError("Missing mandatory CLI regression evidence")
                deploy.verify_receipt(repo_path, base, state.get("online_e2e"), git)
        return int(state["checks"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--phase", required=True, choices=("baseline", "check", "final"))
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    chk = check_publisher_worktree(args.repo, require_clean=False)
    if not chk["ok"]:
        parser.exit(1, f"Testbot worktree invalid: {chk['reasons']}\n")
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        print(
            json.dumps(
                record(
                    args.repo,
                    args.base,
                    args.phase,
                    args.cwd,
                    command,
                    state_dir=args.state_dir,
                    run_id=args.run_id,
                ),
                ensure_ascii=False,
            )
        )
        return 0
    except (ValueError, RuntimeError, KeyError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Testbot gate blocked: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
