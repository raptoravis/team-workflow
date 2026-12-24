"""Orca CLI resolution and typed wrappers for automations, orchestration, worktrees, bots, and agents."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from contracts import extract_worker_output_text
from session_cache import api_session, current_session, parallel_calls, parallel_reads


_ORCA_CACHEABLE_READS: dict[tuple[str, ...], str] = {
    ("status",): "orca:status",
    ("repo", "list"): "orca:repo",
    ("agent", "installed"): "orca:agent",
    ("bot", "list"): "orca:bot",
    ("host", "list"): "orca:host",
    ("worktree", "list"): "orca:worktree",
    ("worktree", "ps"): "orca:worktree",
    ("automations", "list"): "orca:automations",
    ("automations", "show"): "orca:automations",
    ("automations", "runs"): "orca:automations_runs",
    ("orchestration", "run-list"): "orca:orchestration_run",
    ("orchestration", "worker-list"): "orca:worker",
    ("orchestration", "worker-show"): "orca:worker",
}


def _orca_read_namespace(args: tuple[str, ...]) -> str | None:
    if args[:2] in _ORCA_CACHEABLE_READS:
        return _ORCA_CACHEABLE_READS[args[:2]]
    if args[:1] in _ORCA_CACHEABLE_READS:
        return _ORCA_CACHEABLE_READS[args[:1]]
    return None


def _invalidate_orca_session(session: Any, args: tuple[str, ...]) -> None:
    if not args:
        session.invalidate_prefix("orca:")
        return
    if args[:2] == ("orchestration", "worker-read"):
        return
    cmd = args[0]
    sub = args[1] if len(args) > 1 else ""
    if cmd == "repo":
        session.invalidate("orca:repo")
    elif cmd in ("worktree", "reference"):
        session.invalidate("orca:worktree")
    elif cmd == "automations":
        target = args[2] if sub in ("edit", "remove", "run") and len(args) >= 3 and not args[2].startswith("-") else None
        if target is not None:
            session.invalidate(
                "orca:automations",
                predicate=lambda k: (
                    k[3][:2] == ("automations", "list")
                    or (k[3][:2] == ("automations", "show") and k[3][2:3] == (target,))
                ),
            )
        else:
            session.invalidate("orca:automations")
        session.invalidate("orca:automations_runs")
    elif cmd == "orchestration":
        if sub == "run-create":
            session.invalidate("orca:orchestration_run")
        elif sub in ("worker-start", "worker-stop", "worker-release", "deny"):
            dispatch_id = None
            if "--dispatch" in args:
                idx = args.index("--dispatch")
                if idx + 1 < len(args):
                    dispatch_id = args[idx + 1]
            if dispatch_id is not None and sub != "worker-start":
                session.invalidate(
                    "orca:worker",
                    predicate=lambda k: (
                        k[3][:2] == ("orchestration", "worker-list")
                        or (k[3][:2] == ("orchestration", "worker-show") and dispatch_id in k[3])
                    ),
                )
            else:
                session.invalidate("orca:worker")
            if sub == "worker-start":
                session.invalidate("orca:worktree")
        else:
            session.invalidate("orca:orchestration_run", "orca:worker", "orca:worktree")
    elif cmd == "bot":
        session.invalidate("orca:bot")
    else:
        session.invalidate_prefix("orca:")


class OrcaCliError(RuntimeError):
    """Raised when an Orca CLI invocation fails or returns an error payload."""

    def __init__(self, message: str, *, code: str | None = None, payload: Any = None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def resolve_orca_executable() -> str:
    """Follow Orca's official executable resolution precedence."""
    env_cmd = (os.environ.get("ORCA_CLI_COMMAND") or "").strip()
    if env_cmd:
        return env_cmd
    if (os.environ.get("ORCA_DEV_REPO_ROOT") or "").strip():
        return "orca-dev"
    if sys.platform.startswith("linux") and not os.environ.get("ORCA_TERMINAL_HANDLE"):
        return "orca-ide"
    return "orca"


def _command_prefix(executable: str | None = None) -> list[str]:
    exe = executable or resolve_orca_executable()
    # Allow tests to point ORCA_CLI_COMMAND at a python script ("python path/to/fake_orca.py").
    if exe.endswith(".py") and Path(exe).is_file():
        return [sys.executable, exe]
    if " " in exe and not Path(exe).exists():
        import shlex
        return shlex.split(exe, posix=(os.name != "nt"))
    return [exe]


def run_orca(
    *args: str,
    expect_json: bool = True,
    timeout: int = 60,
    retries: int = 2,
    cwd: str | Path | None = None,
    executable: str | None = None,
) -> Any:
    """Invoke the resolved Orca CLI with transient runtime_unavailable retry handling."""
    prefix = _command_prefix(executable)
    cmd = [*prefix, *args]
    if expect_json and "--json" not in cmd:
        cmd.append("--json")

    def invoke() -> Any:
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(cwd) if cwd else None,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise OrcaCliError(f"Orca CLI executable not found: {cmd[0]}") from exc
            except subprocess.TimeoutExpired as exc:
                raise OrcaCliError(f"Orca CLI timed out after {timeout}s: {' '.join(args[:3])}") from exc

            stdout = (proc.stdout or "").strip()
            stderr = (proc.stderr or "").strip()
            parsed: Any = None
            if expect_json and stdout:
                try:
                    parsed = json.loads(stdout)
                except json.JSONDecodeError:
                    parsed = None

            if proc.returncode == 0:
                if not expect_json:
                    return stdout
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    err = parsed.get("error") or {}
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    if code == "runtime_unavailable" and attempt < retries:
                        time.sleep(2)
                        continue
                    raise OrcaCliError(msg or "Orca command returned ok=false", code=code, payload=parsed)
                if isinstance(parsed, dict) and "result" in parsed:
                    return parsed["result"]
                return parsed if parsed is not None else stdout

            code = None
            msg = stderr or stdout or f"orca exited with code {proc.returncode}"
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    code = err.get("code")
                    msg = err.get("message") or msg
            if (code == "runtime_unavailable" or "runtime_unavailable" in msg) and attempt < retries:
                time.sleep(2)
                last_error = OrcaCliError(msg, code=code, payload=parsed)
                continue
            raise OrcaCliError(msg, code=code, payload=parsed)

        raise last_error or OrcaCliError("Orca CLI failed")

    session = current_session()
    if session is None:
        return invoke()

    namespace = _orca_read_namespace(args) if expect_json else None
    if namespace is None:
        _invalidate_orca_session(session, args)
        try:
            return invoke()
        finally:
            _invalidate_orca_session(session, args)

    cwd_key = str(Path(cwd).resolve()) if cwd else ""
    cache_key = ("orca", tuple(prefix), cwd_key, args)
    return session.cached_call(namespace, cache_key, invoke)


class OrcaClient:
    """High-level interface to Orca runtime primitives used by OTW."""

    def __init__(
        self,
        *,
        executable: str | None = None,
        cwd: str | Path | None = None,
        environment: str | None = "local",
    ):
        self.executable = executable
        self.cwd = cwd
        self.environment = environment

    def _call(self, *args: str, expect_json: bool = True, timeout: int = 60, retries: int = 2) -> Any:
        call_args = list(args)
        if self.environment and "--environment" not in call_args and "--pairing-code" not in call_args:
            call_args.extend(["--environment", self.environment])
        return run_orca(
            *call_args,
            expect_json=expect_json,
            timeout=timeout,
            retries=retries,
            cwd=self.cwd,
            executable=self.executable,
        )

    # --- Runtime / discovery ---
    def status(self) -> dict[str, Any]:
        return self._call("status")

    def repo_list(self) -> list[dict[str, Any]]:
        res = self._call("repo", "list")
        if isinstance(res, dict):
            return list(res.get("repos") or [])
        return list(res or [])

    def installed_agents(self) -> list[dict[str, Any]]:
        res = self._call("agent", "installed")
        if isinstance(res, dict):
            return list(res.get("agents") or [])
        return list(res or [])

    def bot_list(self) -> list[dict[str, Any]]:
        res = self._call("bot", "list")
        if isinstance(res, dict):
            return list(res.get("bots") or [])
        return list(res or [])

    def host_list(self) -> list[dict[str, Any]]:
        res = self._call("host", "list")
        if isinstance(res, dict):
            return list(res.get("hosts") or [])
        return list(res or [])

    def repo_set_external_worktree_visibility(self, repo_id: str, mode: str = "show") -> Any:
        return self._call(
            "repo", "set", "--repo", f"id:{repo_id}", "--external-worktree-visibility", mode,
            retries=0,
        )

    def bot_post(self, message: str, *, bot: str | None = None) -> Any:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="otw-bot-post-", suffix=".txt", delete=False
            ) as handle:
                handle.write(message)
                tmp_path = Path(handle.name)
            args = ["bot", "post", "--to", "owner", "--text-file", str(tmp_path)]
            if bot:
                args.extend(["--bot", bot])
            return self._call(*args, retries=0)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    # --- Worktrees ---
    def worktree_list(self, *, repo_id: str | None = None) -> list[dict[str, Any]]:
        args = ["worktree", "list"]
        if repo_id:
            args.extend(["--repo", f"id:{repo_id}"])
        res = self._call(*args)
        if isinstance(res, dict):
            return list(res.get("worktrees") or [])
        return list(res or [])

    def worktree_ps(self) -> list[dict[str, Any]]:
        res = self._call("worktree", "ps")
        if isinstance(res, dict):
            return list(res.get("worktrees") or res.get("rows") or [])
        return list(res or [])

    def worktree_set(
        self,
        selector: str,
        *,
        comment: str | None = None,
        workspace_status: str | None = None,
        pr: int | None = None,
        unread: bool = False,
    ) -> Any:
        args = ["worktree", "set", "--worktree", selector]
        if comment is not None:
            args.extend(["--comment", comment])
        if workspace_status is not None:
            args.extend(["--workspace-status", workspace_status])
        if pr is not None:
            args.extend(["--pr", str(pr)])
        if unread:
            args.append("--unread")
        return self._call(*args)

    def worktree_rm(
        self,
        selector: str,
        *,
        force: bool = False,
        delete_branch: bool = False,
        environment: str | None = None,
    ) -> Any:
        args = ["worktree", "rm", "--worktree", selector]
        if force:
            args.append("--force")
        if delete_branch:
            args.append("--delete-branch")
        if environment:
            args.extend(["--environment", environment])
        return self._call(*args, retries=0)

    def reference_add(self, selector: str, *urls: str) -> Any:
        if not urls:
            return None
        return self._call("reference", "add", *urls, "--worktree", selector)

    # --- Automations ---
    def automations_list(self) -> list[dict[str, Any]]:
        res = self._call("automations", "list")
        if isinstance(res, dict):
            return list(res.get("automations") or [])
        return list(res or [])

    def automations_show(self, automation_id: str) -> dict[str, Any]:
        return self._call("automations", "show", automation_id)

    def automations_create(
        self,
        *,
        name: str,
        prompt: str,
        trigger: str | None = None,
        time_hhmm: str | None = None,
        day: int | None = None,
        timezone: str | None = None,
        on_events: list[str] | None = None,
        bot: str | None = None,
        provider: str | None = None,
        repo: str | None = None,
        workspace: str | None = None,
        workspace_mode: str | None = None,
        base_branch: str | None = None,
        reuse_session: bool = False,
        setup: str | None = None,
        precheck: str | None = None,
        precheck_timeout: int | None = None,
        agent: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        extra_agent_args: str | None = None,
        runs_in: str | None = None,
        results_to: str | None = None,
        disabled: bool = False,
    ) -> dict[str, Any]:
        args = ["automations", "create", "--name", name, "--prompt", prompt]
        if trigger:
            args.extend(["--trigger", trigger])
        if time_hhmm:
            args.extend(["--time", time_hhmm])
        if day is not None:
            args.extend(["--day", str(day)])
        if timezone:
            args.extend(["--timezone", timezone])
        for ev in on_events or ():
            args.extend(["--on", ev])
        if bot:
            args.extend(["--bot", bot])
            if agent:
                args.extend(["--agent", agent])
            if model:
                args.extend(["--model", model])
            if effort and model:
                args.extend(["--effort", effort])
            if runs_in:
                args.extend(["--runs-in", runs_in])
            if results_to:
                args.extend(["--results-to", results_to])
        else:
            if provider:
                args.extend(["--provider", provider])
            if workspace:
                args.extend(["--workspace", workspace])
            elif repo:
                args.extend(["--repo", repo])
            if workspace_mode:
                args.extend(["--workspace-mode", workspace_mode])
            if base_branch and not workspace:
                args.extend(["--base-branch", base_branch])
            if reuse_session and workspace:
                args.append("--reuse-session")
            if setup and not workspace:
                args.extend(["--setup", setup])
            if extra_agent_args:
                args.append(f"--extra-agent-args={extra_agent_args}")
        if precheck:
            args.extend(["--precheck", precheck])
        if precheck_timeout is not None:
            args.extend(["--precheck-timeout", str(precheck_timeout)])
        if disabled:
            args.append("--disabled")
        return self._call(*args, retries=0)

    def automations_edit(
        self,
        automation_id: str,
        *,
        name: str | None = None,
        prompt: str | None = None,
        trigger: str | None = None,
        time_hhmm: str | None = None,
        day: int | None = None,
        timezone: str | None = None,
        precheck: str | None = None,
        precheck_timeout: int | None = None,
        base_branch: str | None = None,
        enabled: bool | None = None,
        provider: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> dict[str, Any]:
        args = ["automations", "edit", automation_id]
        if name is not None:
            args.extend(["--name", name])
        if prompt is not None:
            args.extend(["--prompt", prompt])
        if trigger is not None:
            args.extend(["--trigger", trigger])
        if time_hhmm is not None:
            args.extend(["--time", time_hhmm])
        if day is not None:
            args.extend(["--day", str(day)])
        if timezone is not None:
            args.extend(["--timezone", timezone])
        if precheck is not None:
            args.extend(["--precheck", precheck])
        if precheck_timeout is not None:
            args.extend(["--precheck-timeout", str(precheck_timeout)])
        if base_branch is not None:
            args.extend(["--base-branch", base_branch])
        if enabled is True:
            args.append("--enabled")
        elif enabled is False:
            args.append("--disabled")
        if provider is not None:
            if provider == "":
                raise ValueError("provider cannot be an empty string in automations_edit")
            args.extend(["--provider", provider])
        if agent is not None:
            if agent == "":
                raise ValueError("Use agent='bot' to reset bot automation agent overrides instead of empty string")
            args.extend(["--agent", agent])
        if model is not None:
            if model == "":
                raise ValueError("Use agent='bot' to reset bot automation model overrides instead of empty string")
            args.extend(["--model", model])
        if effort is not None:
            if effort == "":
                raise ValueError("Use agent='bot' to reset bot automation effort overrides instead of empty string")
            args.extend(["--effort", effort])
        return self._call(*args, retries=0)

    def automations_remove(self, automation_id: str) -> Any:
        return self._call("automations", "remove", automation_id, retries=0)

    def automations_run(self, automation_id: str) -> dict[str, Any]:
        return self._call("automations", "run", automation_id, retries=0)

    def automations_runs(self, automation_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        res = self._call("automations", "runs", "--id", automation_id, "--limit", str(limit))
        if isinstance(res, dict):
            return list(res.get("runs") or [])
        return list(res or [])

    # --- Orchestration (Runs / Tasks / Workers) ---
    def run_create(self, objective: str) -> dict[str, Any]:
        return self._call("orchestration", "run-create", "--objective", objective, retries=0)

    def run_list(self) -> list[dict[str, Any]]:
        res = self._call("orchestration", "run-list")
        if isinstance(res, dict):
            return list(res.get("runs") or [])
        return list(res or [])

    def worker_start(
        self,
        *,
        spec: str,
        agent: str,
        worktree: str | None = None,
        task_title: str | None = None,
        repo: str | None = None,
        name: str | None = None,
        base_branch: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        on_server: str | None = None,
        run_id: str | None = None,
        keep_open: bool = False,
        setup: str | None = None,
    ) -> dict[str, Any]:
        if effort and not model:
            raise ValueError("orca orchestration worker-start requires --model whenever --effort is specified")
        creates_worktree = worktree in ("new-child", "new-top-level")
        if not creates_worktree and any(v is not None for v in (repo, name, base_branch, setup)):
            raise ValueError(
                "Creation flags (repo, name, base_branch, setup) are only valid with worktree='new-child' or 'new-top-level'"
            )
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="otw-spec-", suffix=".md", delete=False
            ) as handle:
                handle.write(spec)
                tmp_path = Path(handle.name)
            args = ["orchestration", "worker-start", "--agent", agent, "--spec-file", str(tmp_path)]
            if worktree:
                args.extend(["--worktree", worktree])
            if task_title:
                args.extend(["--task-title", task_title])
            if creates_worktree:
                if repo:
                    args.extend(["--repo", repo])
                if name:
                    args.extend(["--name", name])
                if base_branch:
                    args.extend(["--base-branch", base_branch])
                if setup:
                    args.extend(["--setup", setup])
            if model:
                args.extend(["--model", model])
                if effort:
                    args.extend(["--effort", effort])
            if on_server:
                args.extend(["--on", on_server])
            if run_id:
                args.extend(["--run", run_id])
            if keep_open:
                args.append("--keep-open")
            return self._call(*args, timeout=120, retries=0)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def worker_list(self, *, run_id: str | None = None, include_remote: bool = False) -> list[dict[str, Any]]:
        args = ["orchestration", "worker-list"]
        if run_id:
            args.extend(["--run", run_id])
        if include_remote:
            args.append("--include-remote")
        res = self._call(*args)
        if isinstance(res, dict):
            return list(res.get("workers") or res.get("dispatches") or [])
        return list(res or [])

    def worker_show(self, dispatch_id: str) -> dict[str, Any]:
        return self._call("orchestration", "worker-show", "--dispatch", dispatch_id)

    def worker_read(
        self,
        dispatch_id: str,
        *,
        source: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        args = ["orchestration", "worker-read", "--dispatch", dispatch_id]
        if source:
            args.extend(["--source", source])
        if cursor:
            args.extend(["--cursor", cursor])
        if limit is not None:
            args.extend(["--limit", str(limit)])
        return self._call(*args)

    def worker_read_all_text(self, dispatch_id: str, *, max_pages: int = 12) -> str:
        """Read and concatenate bounded pages from a worker Dispatch across transcript or terminal sources."""
        pages: list[str] = []
        cursor: str | None = None
        source: str | None = None
        seen_cursors: set[str] = set()
        reset_once = False
        for _ in range(max_pages):
            try:
                res = self.worker_read(dispatch_id, source=source, cursor=cursor)
            except OrcaCliError as exc:
                # Real Orca pins cursors to the active source; restart fresh once if source switched mid-read.
                if not reset_once and (exc.code == "source_changed" or "source_changed" in str(exc)):
                    reset_once = True
                    pages.clear()
                    seen_cursors.clear()
                    cursor = None
                    source = "transcript"
                    continue
                raise
            text = extract_worker_output_text(res)
            if text:
                pages.append(text)
            if not isinstance(res, dict):
                break
            transcript = res.get("transcript") if isinstance(res.get("transcript"), dict) else {}
            limited = bool(res.get("limited") or transcript.get("limited"))
            next_cursor = transcript.get("nextCursor") or res.get("nextCursor")
            if not limited or not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return "\n".join(pages)

    def worker_deny(self, dispatch_id: str, prompt_id: str, reason: str) -> dict[str, Any]:
        return self._call(
            "orchestration", "deny",
            "--dispatch", dispatch_id,
            "--prompt", prompt_id,
            "--reason", reason,
            retries=0,
        )

    def worker_stop(self, dispatch_id: str) -> dict[str, Any]:
        return self._call("orchestration", "worker-stop", "--dispatch", dispatch_id, retries=0)

    def worker_release(self, dispatch_id: str) -> dict[str, Any]:
        return self._call("orchestration", "worker-release", "--dispatch", dispatch_id, retries=0)

    def is_available(self) -> bool:
        exe = resolve_orca_executable()
        if exe.endswith(".py") and Path(exe).is_file():
            return True
        return bool(shutil.which(exe) or Path(exe).is_file())
