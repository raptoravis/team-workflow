"""Trusted checks specification (host & read-only Docker executors, scoped_commands) and dependency fingerprint caching."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from state_store import ensure_safe_path, read_json, write_json

CACHE_TTL_SECONDS = 6 * 3600

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PYTEST_FAIL_RE = re.compile(r"^\s*(?:FAILED|ERROR)\s+([^\s-]+(?:::\S+|\.py\b))", re.MULTILINE)
_VITEST_JEST_FAIL_RE = re.compile(
    r"^\s*FAIL\s+(?:\[[^\]]+\]\s+)?([^\r\n\[]+?\.(?:test|spec)\.[A-Za-z0-9]+(?:\s*>\s*[^\r\n\[]+?)?)\s*(?:\[[^\]]*\])?\s*$",
    re.MULTILINE,
)
_JEST_BULLET_RE = re.compile(r"^\s*●\s+(.+?)\s*$", re.MULTILINE)
_TAP_FAIL_RE = re.compile(r"^\s*not ok\s+\d+\s+-\s+(.+?)\s*$", re.MULTILINE)
_GO_FAIL_RE = re.compile(r"^\s*---\s*FAIL:\s+(\S+)", re.MULTILINE)
_RUST_FAIL_RE = re.compile(r"^\s*test\s+(\S+)\s+\.\.\.\s+FAILED\s*$", re.MULTILINE)
_UNITTEST_FAIL_RE = re.compile(r"^\s*(?:FAIL|ERROR):\s+([A-Za-z0-9_]+\s+\([^)\r\n]+\))\s*$", re.MULTILINE)


def extract_structured_failure_ids(output: str) -> set[str]:
    """Extract normalized failing test identifiers across pytest, vitest, jest, TAP, go, rust, and unittest."""
    if not output:
        return set()
    cleaned = _ANSI_ESCAPE_RE.sub("", output)
    found: set[str] = set()
    for pat in (
        _PYTEST_FAIL_RE,
        _VITEST_JEST_FAIL_RE,
        _JEST_BULLET_RE,
        _TAP_FAIL_RE,
        _GO_FAIL_RE,
        _RUST_FAIL_RE,
        _UNITTEST_FAIL_RE,
    ):
        for match in pat.finditer(cleaned):
            ident = " ".join(match.group(1).strip().split())
            if ident:
                found.add(ident)
    return found

_EPHEMERAL_ENV_EXACT = frozenset({
    "PWD", "OLDPWD", "SHLVL", "_", "TEMP", "TMP", "TMPDIR",
    "WT_SESSION", "WT_PROFILE_ID", "TERM_SESSION_ID",
    "TERM", "COLORTERM", "SESSIONNAME", "TRACEPARENT", "TRACESTATE",
})
_EPHEMERAL_ENV_PREFIXES = (
    "MULTICA_", "CODEX_", "CLAUDE_", "ORCA_", "OTW_", "ANTIGRAVITY_", "VSCODE_",
    "STARSHIP_", "AGY_", "GEMINI_", "OTEL_", "WT_",
)


def stable_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _normalize_cmd_entry(cmd: Any, loc: str) -> str | list[str]:
    if isinstance(cmd, str):
        s = cmd.strip()
        if not s or "\0" in s:
            raise ValueError(f"Empty or invalid command string in {loc}")
        first = shlex.split(s, posix=(os.name != "nt"))[0] if s else ""
        if first in {"true", "echo", ":", "exit"}:
            raise ValueError(f"Placeholder command {first!r} not allowed in {loc}")
        return s
    if isinstance(cmd, list) and cmd and all(isinstance(a, str) and a.strip() and "\0" not in a for a in cmd):
        if cmd[0].startswith("-") or cmd[0] in {"true", "echo", ":", "exit"}:
            raise ValueError(f"Placeholder or invalid command {cmd[0]!r} in {loc}")
        return list(cmd)
    raise ValueError(f"Expected command string or non-empty argument array in {loc}")


def command_to_shell(cmd: str | list[str]) -> str:
    if isinstance(cmd, str):
        return cmd.strip()
    if os.name == "nt":
        return subprocess.list2cmdline(cmd)
    return " ".join(shlex.quote(part) for part in cmd)


def _validate_commands_list(commands: Any, loc: str) -> list[str | list[str]]:
    if not isinstance(commands, list) or not commands:
        raise ValueError(f"Expected non-empty commands list in {loc}")
    return [_normalize_cmd_entry(c, loc) for c in commands]


def _validate_scoped_commands(scoped: Any, loc: str) -> list[dict[str, Any]]:
    if scoped is None:
        return []
    if not isinstance(scoped, list):
        raise ValueError(f"Expected scoped_commands list in {loc}")
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(scoped):
        if not isinstance(item, dict):
            raise ValueError(f"Invalid scoped_commands[{idx}] in {loc}")
        paths = item.get("paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() and "\0" not in p for p in paths):
            raise ValueError(f"Invalid scoped_commands[{idx}].paths in {loc}")
        cmds = _validate_commands_list(item.get("commands"), f"{loc}.scoped_commands[{idx}]")
        cleaned.append({
            "paths": [p.replace("\\", "/").lstrip("./") for p in paths],
            "commands": cmds,
        })
    return cleaned


def load_checks_spec(path_or_home: str | Path) -> dict[str, Any]:
    """Load and validate trusted checks.json specification."""
    raw = Path(path_or_home).expanduser()
    target = raw if raw.name.endswith(".json") else (raw / "checks.json")
    safe = ensure_safe_path(target, must_exist=True)
    data = read_json(safe)
    loc = str(safe)

    if isinstance(data, list):
        commands = _validate_commands_list(data, loc)
        return {
            "executor": "host",
            "image": None,
            "commands": commands,
            "scoped_commands": [],
            "diff_whitespace_check": False,
            "path": loc,
        }
    if not isinstance(data, dict):
        raise ValueError(f"checks.json must be an object or command list: {loc}")

    commands = _validate_commands_list(data.get("commands"), loc)
    scoped = _validate_scoped_commands(data.get("scoped_commands"), loc)
    diff_ws = bool(data.get("diff_whitespace_check", False))
    image = data.get("image") or os.environ.get("OTW_CHECK_IMAGE")
    executor = data.get("executor") or ("docker" if image else "host")
    if executor == "host":
        if data.get("image"):
            raise ValueError("Host checks must not specify a Docker image")
        return {
            "executor": "host",
            "image": None,
            "commands": commands,
            "scoped_commands": scoped,
            "diff_whitespace_check": diff_ws,
            "path": loc,
        }
    if executor != "docker":
        raise ValueError(f"Unsupported checks executor: {executor!r}")
    if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]*", image):
        raise ValueError("Docker executor requires a valid local image name in checks.json or OTW_CHECK_IMAGE")
    return {
        "executor": "docker",
        "image": image,
        "commands": commands,
        "scoped_commands": scoped,
        "diff_whitespace_check": diff_ws,
        "path": loc,
    }


def try_load_checks_spec(home: str | Path | None) -> dict[str, Any] | None:
    if not home:
        return None
    candidate = Path(home).expanduser()
    target = candidate if candidate.name.endswith(".json") else (candidate / "checks.json")
    if not target.is_file():
        return None
    return load_checks_spec(target)


def select_raw_commands_for_paths(
    spec: dict[str, Any],
    changed_paths: list[str] | tuple[str, ...] | None = None,
) -> list[str | list[str]]:
    """Select base commands plus matching scoped_commands preserving raw str / list[str] entries."""
    selected: list[str | list[str]] = list(spec.get("commands") or [])
    scoped = spec.get("scoped_commands") or []
    if scoped:
        if changed_paths is None:
            for group in scoped:
                selected.extend(group["commands"])
        else:
            norm_changed = [p.replace("\\", "/").lstrip("./") for p in changed_paths if isinstance(p, str) and p.strip()]
            for group in scoped:
                prefixes = group["paths"]
                matched = any(
                    (cp.startswith(pref) if pref.endswith("/") else (cp == pref or cp.startswith(pref.rstrip("/") + "/")))
                    for cp in norm_changed
                    for pref in prefixes
                )
                if matched:
                    selected.extend(group["commands"])
    out: list[str | list[str]] = []
    seen_shell: set[str] = set()
    for item in selected:
        s = command_to_shell(item)
        if s and s not in seen_shell:
            seen_shell.add(s)
            out.append(item)
    return out


def select_commands_for_paths(
    spec: dict[str, Any],
    changed_paths: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Select base commands plus matching scoped_commands formatted for execution."""
    return [command_to_shell(item) for item in select_raw_commands_for_paths(spec, changed_paths)]


_DOCKER_HOST_ENV_KEYS = frozenset({
    "PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE",
    "LOCALAPPDATA", "APPDATA", "DOCKER_HOST", "XDG_RUNTIME_DIR",
})


def _extract_git_tree_snapshot(worktree: Path, tree_or_commit_sha: str, dest: Path) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", str(tree_or_commit_sha or "")):
        raise ValueError(f"Invalid git tree or commit SHA for Docker checks: {tree_or_commit_sha!r}")
    archive_path = dest.parent / "snapshot.tar"
    proc = subprocess.run(
        [
            "git", "--no-replace-objects", "-C", str(worktree),
            "archive", "--format=tar", "-o", str(archive_path), tree_or_commit_sha,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git archive failed for {tree_or_commit_sha}: {(proc.stderr or proc.stdout).strip()}")
    with tarfile.open(archive_path, "r") as tf:
        for member in tf.getmembers():
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Unsafe archive entry in git snapshot: {member.name!r}")
        if hasattr(tarfile, "data_filter"):
            tf.extractall(dest, filter="data")
        else:
            tf.extractall(dest)
    archive_path.unlink(missing_ok=True)


def run_docker_checks(
    worktree: Path,
    tree_or_commit_sha: str,
    image: str,
    commands: list[str | list[str]],
) -> list[dict[str, Any]]:
    """Execute verification commands inside an isolated --network=none Docker container with read-only snapshot mount."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "SystemRoot", "TEMP", "TMP", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "DOCKER_HOST", "XDG_RUNTIME_DIR")
        or k.upper() in _DOCKER_HOST_ENV_KEYS
    }
    name = "otw-" + uuid.uuid4().hex[:16]
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp_root:
        root_dir = Path(tmp_root).resolve()
        docker_cfg = root_dir / "docker-cfg"
        snap_dir = root_dir / "snapshot"
        docker_cfg.mkdir(parents=True, exist_ok=True)
        snap_dir.mkdir(parents=True, exist_ok=True)
        _extract_git_tree_snapshot(Path(worktree).resolve(), tree_or_commit_sha, snap_dir)

        def _docker(*args: str, timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
            proc = subprocess.run(
                ["docker", "--config", str(docker_cfg), *args],
                env=env,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if check and proc.returncode != 0:
                raise RuntimeError(f"docker {' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()}")
            return proc

        inspected = _docker("image", "inspect", "--format", "{{.Os}} {{.Id}}", image)
        if not re.fullmatch(r"linux sha256:[0-9a-f]{64}", inspected.stdout.strip()):
            raise ValueError(f"Docker image {image!r} is not an inspected local Linux image")
        mount_args = (
            ["-v", f"{snap_dir}:/snapshot:ro"]
            if "," in str(snap_dir)
            else ["--mount", f"type=bind,src={snap_dir},dst=/snapshot,readonly"]
        )
        try:
            _docker(
                "run", "--detach", "--rm", "--pull=never", "--name", name,
                "--network=none", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                *mount_args,
                "--entrypoint", "sleep", image, str(900 * max(1, len(commands)) + 120),
            )
            _docker(
                "exec", name, "sh", "-ec",
                "mkdir -p /tmp/otw && cp -a /snapshot/. /tmp/otw/",
                timeout=180,
            )
            for raw_cmd in commands:
                t0 = time.monotonic()
                cmd_str = command_to_shell(raw_cmd)
                exec_args = ["exec", "--workdir", "/tmp/otw", name]
                if isinstance(raw_cmd, list):
                    exec_args.extend(raw_cmd)
                else:
                    exec_args.extend(["sh", "-lc", raw_cmd])
                proc = _docker(*exec_args, timeout=900, check=False)
                row_res: dict[str, Any] = {
                    "command": cmd_str,
                    "returncode": proc.returncode,
                    "ok": proc.returncode == 0,
                    "reused": False,
                    "seconds": round(time.monotonic() - t0, 3),
                    "stdout_tail": (proc.stdout or "")[-2000:],
                    "stderr_tail": (proc.stderr or "")[-2000:],
                }
                if proc.returncode != 0:
                    f_ids = sorted(extract_structured_failure_ids(f"{proc.stdout or ''}\n{proc.stderr or ''}"))[:500]
                    if f_ids:
                        row_res["failure_ids"] = f_ids
                results.append(row_res)
        finally:
            _docker("rm", "--force", name, check=False)
    return results


def _sanitized_env_digest() -> str:
    filtered = {
        k: v
        for k, v in os.environ.items()
        if k not in _EPHEMERAL_ENV_EXACT and not k.startswith(_EPHEMERAL_ENV_PREFIXES)
    }
    return stable_digest([platform.node(), sys.version, filtered])


def _directory_tree_fingerprint(directory: Path, *, max_entries: int = 25000) -> str | None:
    if not directory.is_dir() or directory.is_symlink():
        return None
    inventory: list[tuple[Any, ...]] = []
    stack = [(directory, "")]
    while stack:
        cur_dir, prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    rel = prefix + entry.name
                    info = entry.stat(follow_symlinks=False)
                    if entry.is_symlink():
                        target = os.readlink(entry.path)
                        inventory.append(("L", rel, target))
                    elif stat.S_ISDIR(info.st_mode):
                        if entry.name not in ("__pycache__", ".cache"):
                            stack.append((Path(entry.path), rel + "/"))
                    elif stat.S_ISREG(info.st_mode):
                        strong = rel in (".package-lock.json", "pyvenv.cfg")
                        inventory.append((
                            "F",
                            rel,
                            info.st_size,
                            info.st_mtime_ns,
                            file_sha256(Path(entry.path)) if strong else None,
                        ))
                    if len(inventory) > max_entries:
                        return None
        except OSError:
            return None
    if not inventory:
        return None
    return stable_digest(sorted(inventory))


def _dep_target_for_command(worktree: Path, cmd: str) -> tuple[Path, list[Path]] | None:
    low = cmd.strip().lower()
    if re.search(r"\bnpm(?:\.cmd)?\s+--prefix\s+([A-Za-z0-9_./-]+)\s+ci\b", low):
        m = re.search(r"\bnpm(?:\.cmd)?\s+--prefix\s+([A-Za-z0-9_./-]+)\s+ci\b", cmd, re.I)
        sub = worktree / m.group(1) if m else worktree
        return sub / "node_modules", [sub / "package.json", sub / "package-lock.json"]
    if re.search(r"\bnpm(?:\.cmd)?\s+ci\b", low):
        return worktree / "node_modules", [worktree / "package.json", worktree / "package-lock.json"]
    if re.search(r"\buv\s+sync\b", low):
        m = re.search(r"--project\s+([A-Za-z0-9_./-]+)", cmd, re.I)
        sub = worktree / m.group(1) if m else worktree
        return sub / ".venv", [sub / "pyproject.toml", sub / "uv.lock"]
    return None


def is_dependency_cache_valid(cache_dir: Path | None, worktree: Path, cmd: str) -> bool:
    if cache_dir is None:
        return False
    dep = _dep_target_for_command(worktree, cmd)
    if dep is None:
        return False
    dep_dir, manifests = dep
    if not all(m.is_file() and not m.is_symlink() for m in manifests):
        return False
    manifest_hashes = {m.name: file_sha256(m) for m in manifests}
    key = stable_digest(["dep", str(worktree.resolve()), cmd.strip(), manifest_hashes, _sanitized_env_digest()])[:24]
    rec = read_json(cache_dir / f"dep-{key}.json")
    if not isinstance(rec, dict) or not isinstance(rec.get("ts"), (int, float)):
        return False
    if (time.time() - float(rec["ts"])) >= CACHE_TTL_SECONDS:
        return False
    actual_fp = _directory_tree_fingerprint(dep_dir)
    return bool(actual_fp and actual_fp == rec.get("fingerprint"))


def record_dependency_cache(cache_dir: Path | None, worktree: Path, cmd: str) -> None:
    if cache_dir is None:
        return
    dep = _dep_target_for_command(worktree, cmd)
    if dep is None:
        return
    dep_dir, manifests = dep
    if not all(m.is_file() and not m.is_symlink() for m in manifests):
        return
    fp = _directory_tree_fingerprint(dep_dir)
    if not fp:
        return
    manifest_hashes = {m.name: file_sha256(m) for m in manifests}
    key = stable_digest(["dep", str(worktree.resolve()), cmd.strip(), manifest_hashes, _sanitized_env_digest()])[:24]
    cache_dir.mkdir(parents=True, exist_ok=True)
    write_json(cache_dir / f"dep-{key}.json", {"ts": time.time(), "fingerprint": fp, "command": cmd})


def record_dev_full_pass(cache_dir: Path | None, tree_sha: str, spec_digest: str) -> None:
    if cache_dir is None or not tree_sha or not spec_digest:
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        cache_dir / f"dev-full-{tree_sha[:20]}.json",
        {"tree_sha": tree_sha, "spec_digest": spec_digest, "ts": time.time()},
    )


def has_dev_full_pass(cache_dir: Path | None, tree_sha: str | None, spec_digest: str) -> bool:
    if cache_dir is None or not tree_sha or not spec_digest:
        return False
    rec = read_json(cache_dir / f"dev-full-{tree_sha[:20]}.json")
    return (
        isinstance(rec, dict)
        and rec.get("tree_sha") == tree_sha
        and rec.get("spec_digest") == spec_digest
        and isinstance(rec.get("ts"), (int, float))
        and (time.time() - float(rec["ts"])) < CACHE_TTL_SECONDS
    )
