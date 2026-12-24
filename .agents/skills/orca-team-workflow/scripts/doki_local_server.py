"""SHA-shared local frontend/backend server manager for DokiWorlds QA and Testbot in OTW."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from installation_lock import lock_root
from state_store import read_json, write_json

FRONTEND_PORTS = tuple(range(35178, 35188))
BACKEND_PORTS = tuple(range(18875, 19875))
HOST = "127.0.0.1"
IDLE_TTL_SECONDS = 1800
STALE_IDLE_TTL_SECONDS = 120
MAX_INSTANCES = 3
DEFAULT_LEASE_SECONDS = 3600
STARTUP_TIMEOUT_SECONDS = 180
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SAFE_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
    "LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "PLAYWRIGHT_BROWSERS_PATH",
    "UV_CACHE_DIR", "NPM_CONFIG_CACHE", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "TEMP", "TMP", "TMPDIR",
})

_INPROC_LOCKS_GUARD = threading.Lock()
_INPROC_LOCKS: dict[str, threading.Lock] = {}
_KERNEL32: Any = None


def _get_inproc_lock(key: str) -> threading.Lock:
    with _INPROC_LOCKS_GUARD:
        lock = _INPROC_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INPROC_LOCKS[key] = lock
        return lock


def _open_lock_fd(target: Path) -> tuple[Path, int]:
    resolved = str(Path(target).expanduser().resolve())
    ident = hashlib.sha256(os.path.normcase(resolved).encode("utf-8")).hexdigest()
    lock_path = lock_root() / f"doki-srv-{ident}.lock"
    if lock_path.is_symlink() or (hasattr(lock_path, "is_junction") and lock_path.is_junction()):
        raise ValueError(f"Redirected local server lock file: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as error:
        if error.errno == getattr(errno, "ELOOP", None):
            raise ValueError(f"Redirected local server lock file: {lock_path}") from error
        raise
    if lock_path.is_symlink() or (hasattr(lock_path, "is_junction") and lock_path.is_junction()):
        with suppress(OSError):
            os.close(fd)
        raise ValueError(f"Redirected local server lock file: {lock_path}")
    with suppress(OSError):
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
    return lock_path, fd


def _try_os_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _release_os_lock(fd: int) -> None:
    with suppress(OSError):
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def _blocking_file_lock(target: Path, *, purpose: str, timeout_seconds: float) -> Iterator[Path]:
    resolved = str(Path(target).expanduser().resolve())
    key = os.path.normcase(resolved)
    inproc = _get_inproc_lock(key)
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))

    while not inproc.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out acquiring {purpose} lock for {target}")
        time.sleep(0.05)

    fd: int | None = None
    os_locked = False
    try:
        lock_path, fd = _open_lock_fd(target)
        while not _try_os_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring {purpose} OS lock for {target}")
            time.sleep(0.05)
        os_locked = True
        yield lock_path
    finally:
        if fd is not None:
            if os_locked:
                _release_os_lock(fd)
            with suppress(OSError):
                os.close(fd)
        inproc.release()


@contextlib.contextmanager
def _try_file_lock(target: Path) -> Iterator[bool]:
    resolved = str(Path(target).expanduser().resolve())
    key = os.path.normcase(resolved)
    inproc = _get_inproc_lock(key)
    if not inproc.acquire(blocking=False):
        yield False
        return
    fd: int | None = None
    os_locked = False
    try:
        _, fd = _open_lock_fd(target)
        if not _try_os_lock(fd):
            yield False
            return
        os_locked = True
        yield True
    finally:
        if fd is not None:
            if os_locked:
                _release_os_lock(fd)
            with suppress(OSError):
                os.close(fd)
        inproc.release()


@contextlib.contextmanager
def _prepare_lock(root: Path, timeout_seconds: float = 600.0) -> Iterator[Path]:
    with _blocking_file_lock(Path(root) / "prepare.lock", purpose="DokiWorlds prepare", timeout_seconds=timeout_seconds) as lp:
        yield lp


@contextlib.contextmanager
def _try_prepare_lock(root: Path) -> Iterator[bool]:
    with _try_file_lock(Path(root) / "prepare.lock") as acquired:
        yield acquired


@contextlib.contextmanager
def _state_lock(root: Path, timeout_seconds: float = 30.0) -> Iterator[Path]:
    with _blocking_file_lock(Path(root) / "state.lock", purpose="DokiWorlds state", timeout_seconds=timeout_seconds) as lp:
        yield lp


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _detached_flags() -> int:
    if os.name != "nt":
        return 0
    return (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )


def _get_kernel32() -> Any:
    global _KERNEL32
    if _KERNEL32 is None and os.name == "nt":
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        _KERNEL32 = k32
    return _KERNEL32


def _proc_stat_after_comm(pid: int) -> list[str] | None:
    stat_path = Path(f"/proc/{pid}/stat")
    if not stat_path.is_file():
        return None
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    return raw[rparen + 2:].split()


def _pid_create_time(pid: Any) -> int | None:
    if not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = _get_kernel32()
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            if not k32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                return None
            return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        finally:
            k32.CloseHandle(handle)
    fields = _proc_stat_after_comm(pid)
    if fields and len(fields) > 19:
        with suppress(ValueError):
            return int(fields[19])
    return None


def _pid_matches_birth(pid: Any, expected_birth: Any) -> bool:
    if expected_birth is None:
        return True
    actual = _pid_create_time(pid)
    if actual is None:
        return True
    return actual == expected_birth


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_ACCESS_DENIED = 5
        STILL_ACTIVE = 259
        k32 = _get_kernel32()
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    fields = _proc_stat_after_comm(pid)
    if fields and fields[0] == "Z":
        return False
    return True


def _pgid_alive(pgid: Any) -> bool:
    if os.name == "nt" or not isinstance(pgid, int) or pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid_tree(pid: Any) -> None:
    if not isinstance(pid, int) or pid <= 0 or (not _pid_alive(pid) and not _pgid_alive(pid)):
        return
    if os.name == "nt":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                timeout=15,
                creationflags=_no_window_flags(),
                check=False,
            )
        return
    with suppress(OSError):
        os.killpg(pid, signal.SIGTERM)
    with suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with suppress(OSError):
            os.waitpid(pid, os.WNOHANG)
        if not _pid_alive(pid) and not _pgid_alive(pid):
            break
        time.sleep(0.1)
    if _pid_alive(pid) or _pgid_alive(pid):
        with suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        with suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        with suppress(OSError):
            os.waitpid(pid, os.WNOHANG)


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            with suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((HOST, port))
            return True
        except OSError:
            return False


def _select_port(candidates: tuple[int, ...], reserved: set[int | None]) -> int:
    for port in candidates:
        if port in reserved:
            continue
        if _port_available(port):
            return port
    raise RuntimeError("No available local port in pool")


def _http_get(port: int, path: str, *, timeout: int = 4) -> tuple[int | None, bytes]:
    conn = HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
        resp = conn.getresponse()
        body = resp.read(65536)
        return resp.status, body
    except (HTTPException, OSError):
        return None, b""
    finally:
        conn.close()


def probe_deploy_info(port: int, sha: str | None = None, *, timeout: int = 4) -> dict[str, Any] | None:
    status_code, body = _http_get(port, "/api/deploy-info", timeout=timeout)
    if status_code != 200:
        return None
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("available") is not True or data.get("branch") != "dev":
        return None
    commit = data.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{12,40}", commit):
        return None
    if sha and not sha.startswith(commit):
        return None
    return data


def _health_ok(port: int, *, timeout: int = 3) -> bool:
    status_code, _ = _http_get(port, "/api/health", timeout=timeout)
    return status_code is not None and 200 <= status_code < 300


def _home_config() -> dict[str, Any] | None:
    raw = (os.environ.get("OTW_STATE_DIR") or "").strip()
    if raw:
        cfg = read_json(Path(raw).expanduser().resolve() / "config.json", default=None)
        if isinstance(cfg, dict):
            return cfg
    # If invoked from <state_dir>/releases/<digest>/scripts/doki_local_server.py:
    here = Path(__file__).resolve()
    if len(here.parents) >= 4 and here.parents[2].name == "releases":
        cfg = read_json(here.parents[3] / "config.json", default=None)
        if isinstance(cfg, dict):
            return cfg
    return None


def server_root(root_override: str | Path | None = None) -> Path:
    env_override = os.environ.get("OTW_DOKI_LOCAL_SERVER_DIR") or os.environ.get("MTW_DOKI_LOCAL_SERVER_DIR")
    if root_override:
        raw_base = Path(root_override).expanduser()
    elif env_override:
        raw_base = Path(env_override).expanduser()
    else:
        cfg = _home_config()
        wt_root = cfg.get("worktree_root") if isinstance(cfg, dict) else None
        if isinstance(wt_root, str) and wt_root.strip():
            wt_parent = Path(wt_root).expanduser()
            if wt_parent.is_symlink() or (hasattr(wt_parent, "is_junction") and wt_parent.is_junction()):
                raise ValueError("Redirected local server worktree root")
            raw_base = wt_parent.resolve() / ".otw-local-server"
        else:
            uid_suffix = f"-{os.geteuid()}" if hasattr(os, "geteuid") else ""
            raw_base = Path(tempfile.gettempdir()) / f"otw-doki-local-server{uid_suffix}"
    if raw_base.is_symlink() or (hasattr(raw_base, "is_junction") and raw_base.is_junction()):
        raise ValueError("Redirected local server root directory")
    raw_base.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(raw_base)
    if (
        stat.S_ISLNK(st.st_mode)
        or not stat.S_ISDIR(st.st_mode)
        or (hasattr(raw_base, "is_junction") and raw_base.is_junction())
    ):
        raise ValueError("Redirected local server root directory")
    if hasattr(os, "geteuid"):
        if st.st_uid != os.geteuid():
            raise ValueError("Untrusted local server root directory owner")
        if (st.st_mode & 0o077) != 0:
            os.chmod(raw_base, 0o700)
    return raw_base.resolve()


def _load_state(root: Path) -> dict[str, Any]:
    path = root / "state.json"
    if not path.is_file():
        return {"version": 1, "latest_sha": None, "instances": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "latest_sha": None, "instances": {}}
    if not isinstance(data, dict) or not isinstance(data.get("instances"), dict):
        return {"version": 1, "latest_sha": None, "instances": {}}
    return data


def _save_state(root: Path, state: dict[str, Any]) -> None:
    write_json(root / "state.json", state)


def _active_leases(inst: dict[str, Any], now: float) -> dict[str, Any]:
    leases = inst.get("leases") or {}
    kept: dict[str, Any] = {}
    for lid, row in leases.items():
        if not isinstance(row, dict):
            continue
        if (row.get("expires_at") or 0) <= now:
            continue
        pid = row.get("holder_pid")
        if pid is not None:
            if not _pid_alive(pid) or not _pid_matches_birth(pid, row.get("holder_birth")):
                continue
        kept[lid] = row
    return kept


def _supervisor_alive(inst: dict[str, Any]) -> bool:
    sup_pid = inst.get("supervisor_pid")
    return _pid_alive(sup_pid) and _pid_matches_birth(sup_pid, inst.get("supervisor_birth"))


def _instance_alive(inst: dict[str, Any], sha: str) -> bool:
    if not _supervisor_alive(inst):
        return False
    fp = inst.get("frontend_port")
    bp = inst.get("backend_port")
    if not isinstance(fp, int) or not isinstance(bp, int):
        return False
    return _health_ok(bp, timeout=2) and probe_deploy_info(fp, sha, timeout=3) is not None


def _pid_file(root: Path, sha: str) -> Path:
    return root / f"pids-{sha}.json"


def _stop_instance(inst: dict[str, Any], root: Path | None = None) -> None:
    # Terminate supervisor first so it cannot spawn new children while we read pids-<sha>.json.
    sup_pid = inst.get("supervisor_pid")
    sup_birth = inst.get("supervisor_birth")
    seen: set[int] = set()
    if isinstance(sup_pid, int) and sup_pid > 0:
        seen.add(sup_pid)
        if _pid_matches_birth(sup_pid, sup_birth):
            _terminate_pid_tree(sup_pid)

    targets: list[tuple[int, Any]] = []
    for pid_key, birth_key in (
        ("frontend_pid", "frontend_birth"),
        ("backend_pid", "backend_birth"),
    ):
        pid = inst.get(pid_key)
        if isinstance(pid, int) and pid > 0:
            targets.append((pid, inst.get(birth_key)))
    sha = inst.get("sha")
    pf = _pid_file(root, sha) if (root and isinstance(sha, str) and sha) else None
    if pf is not None and pf.is_file():
        with suppress(OSError, ValueError):
            extra = json.loads(pf.read_text(encoding="utf-8"))
            if isinstance(extra, dict):
                for pid_key, birth_key in (
                    ("supervisor_pid", "supervisor_birth"),
                    ("frontend_pid", "frontend_birth"),
                    ("backend_pid", "backend_birth"),
                ):
                    pid = extra.get(pid_key)
                    if isinstance(pid, int) and pid > 0:
                        targets.append((pid, extra.get(birth_key)))
    for pid, expected_birth in targets:
        if pid in seen:
            continue
        seen.add(pid)
        if _pid_matches_birth(pid, expected_birth):
            _terminate_pid_tree(pid)
    if pf is not None:
        with suppress(OSError):
            pf.unlink()


def _unlink_junction_or_symlink(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    is_junc = hasattr(path, "is_junction") and path.is_junction()
    if path.is_symlink() or is_junc:
        if os.name == "nt" and is_junc:
            path.rmdir()
        else:
            path.unlink()


def _remove_snapshot(path_str: Any, root: Path | None = None) -> None:
    if not isinstance(path_str, str) or not path_str:
        return
    snap = Path(path_str)
    if root is not None:
        snaps_root = (Path(root).resolve() / "snapshots").resolve()
        try:
            resolved_snap = snap.resolve()
        except OSError:
            return
        if resolved_snap == snaps_root or not resolved_snap.is_relative_to(snaps_root):
            return
    if not snap.exists():
        return
    nm = snap / "frontend" / "node_modules"
    stamp = snap / "frontend" / ".otw-node-modules.sha256"
    # Salvage clean physical node_modules into deps/frontend-spare so the next SHA avoids npm ci.
    if (
        root is not None
        and nm.is_dir()
        and not nm.is_symlink()
        and not (hasattr(nm, "is_junction") and nm.is_junction())
        and (nm / "next" / "dist" / "bin" / "next").is_file()
        and stamp.is_file()
    ):
        with suppress(OSError):
            stamp_hash = stamp.read_text(encoding="ascii").strip()
            spare_dir = Path(root) / "deps" / "frontend-spare"
            spare_nm = spare_dir / "node_modules"
            spare_lock = spare_dir / "lock.sha256"
            spare_valid = (
                (spare_nm / "next" / "dist" / "bin" / "next").is_file()
                and spare_lock.is_file()
                and spare_lock.read_text(encoding="ascii").strip() == stamp_hash
            )
            if not spare_valid:
                if spare_nm.exists() or spare_nm.is_symlink():
                    _unlink_junction_or_symlink(spare_nm)
                    if spare_nm.exists():
                        shutil.rmtree(spare_nm, ignore_errors=True)
                spare_dir.mkdir(parents=True, exist_ok=True)
                nm.rename(spare_nm)
                spare_lock.write_text(stamp_hash, encoding="ascii")
    with suppress(OSError):
        _unlink_junction_or_symlink(nm)
    with suppress(OSError):
        shutil.rmtree(snap, ignore_errors=True)


def _venv_dir_for_python(root: Path, python_exe: str | Path | None) -> Path | None:
    if not python_exe:
        return None
    with suppress(OSError, ValueError):
        deps_root = (Path(root).resolve() / "deps").resolve()
        py_raw = Path(python_exe)
        # Do not dereference the leaf `python` binary symlink on POSIX (<venv>/bin/python -> /usr/bin/python3).
        if py_raw.parent.name in ("bin", "Scripts"):
            venv_dir = py_raw.parent.resolve().parent
            if venv_dir.parent == deps_root and venv_dir.name.startswith("backend-venv-"):
                return venv_dir
        py_path = py_raw.resolve()
        if py_path.is_relative_to(deps_root):
            parts = py_path.relative_to(deps_root).parts
            if parts and parts[0].startswith("backend-venv-"):
                return (deps_root / parts[0]).resolve()
    return None


def _prune_backend_venvs(root: Path, state: dict[str, Any]) -> None:
    deps_root = (Path(root).resolve() / "deps").resolve()
    if not deps_root.is_dir():
        return
    referenced: set[Path] = set()
    for inst in (state.get("instances") or {}).values():
        if not isinstance(inst, dict):
            continue
        venv_raw = inst.get("backend_venv_dir")
        if isinstance(venv_raw, str) and venv_raw:
            with suppress(OSError):
                referenced.add(Path(venv_raw).resolve())
        vd = _venv_dir_for_python(root, inst.get("python_exe"))
        if vd is not None:
            referenced.add(vd)
        snap_raw = inst.get("snapshot_dir")
        if isinstance(snap_raw, str) and snap_raw:
            snap_path = Path(snap_raw)
            if snap_path.is_dir():
                lock_hash = _sha256_files([snap_path / "backend" / "uv.lock", snap_path / "backend" / "pyproject.toml"])
                referenced.add((deps_root / f"backend-venv-{lock_hash[:16]}").resolve())
    latest_venv = state.get("latest_backend_venv") if isinstance(state, dict) else None
    if isinstance(latest_venv, str) and latest_venv:
        with suppress(OSError):
            lv_path = Path(latest_venv).resolve()
            if lv_path.parent == deps_root and lv_path.name.startswith("backend-venv-"):
                referenced.add(lv_path)
    with suppress(OSError):
        for child in deps_root.glob("backend-venv-*"):
            if not child.is_dir():
                continue
            with suppress(OSError):
                if child.resolve() not in referenced:
                    shutil.rmtree(child, ignore_errors=True)


def _prune_state_locked(root: Path, state: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    now_ts = time.time() if now is None else now
    instances = state.get("instances") or {}
    pending = state.get("pending_evictions")
    if not isinstance(pending, list):
        pending = []
        state["pending_evictions"] = pending
    latest = state.get("latest_sha")
    changed = False
    for sha in list(instances):
        inst = instances[sha]
        if not isinstance(inst, dict):
            del instances[sha]
            changed = True
            continue
        active = _active_leases(inst, now_ts)
        if active != (inst.get("leases") or {}):
            inst["leases"] = active
            changed = True
        if not _supervisor_alive(inst):
            pending.append(instances.pop(sha))
            changed = True
            continue
        ttl = IDLE_TTL_SECONDS if sha == latest else STALE_IDLE_TTL_SECONDS
        if not active and (now_ts - float(inst.get("last_used_at") or 0)) > ttl:
            pending.append(instances.pop(sha))
            changed = True
    if latest and latest not in instances:
        state["latest_sha"] = max(
            instances,
            key=lambda s: float(instances[s].get("last_used_at") or 0),
            default=None,
        )
        changed = True
    if changed:
        _save_state(root, state)
    return state


_prune_state = _prune_state_locked


def _drain_pending_evictions(root: Path, *, exclude_shas: set[str] | tuple[str, ...] = ()) -> None:
    """Run heavy process/snapshot/venv GC. Caller MUST hold _prepare_lock(root)."""
    excluded = set(exclude_shas or ())
    with _state_lock(root):
        state = _prune_state_locked(root, _load_state(root))
        raw_pending = state.get("pending_evictions")
        pending = [row for row in raw_pending if isinstance(row, dict)] if isinstance(raw_pending, list) else []
        if raw_pending:
            state["pending_evictions"] = []
            _save_state(root, state)
        live_shas = set((state.get("instances") or {}).keys()) | excluded

    for inst in pending:
        _stop_instance(inst, root)
        if inst.get("sha") not in live_shas:
            _remove_snapshot(inst.get("snapshot_dir"), root)

    if pending:
        with _state_lock(root):
            live_state = _load_state(root)
        _prune_backend_venvs(root, live_state)


def _git(repo: Path, *args: str, timeout: int = 60) -> str:
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args],
        cwd=repo,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_no_window_flags(),
    ).decode("utf-8", errors="replace").strip()


def _ensure_commit_available(repo: Path, sha: str) -> None:
    try:
        resolved = _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
        if resolved == sha:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    common = _git(repo, "rev-parse", "--git-common-dir")
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = (Path(repo) / common_path).resolve()
    subprocess.run(
        ["git", "--git-dir", str(common_path), "fetch", "--no-write-fetch-head", "origin", "refs/heads/dev"],
        check=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_no_window_flags(),
    )
    if _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}") != sha:
        raise ValueError(f"Commit {sha} not found in repository")


def _git_common_dir(repo: Path) -> Path | None:
    with suppress(OSError, subprocess.SubprocessError):
        common = _git(repo, "rev-parse", "--git-common-dir", timeout=10)
        if common:
            common_path = Path(common)
            if not common_path.is_absolute():
                return (Path(repo) / common_path).resolve()
            return common_path.resolve()
    return None


def _git_main_checkout(repo: Path) -> Path | None:
    common_path = _git_common_dir(repo)
    if common_path is not None and common_path.name == ".git" and common_path.parent.is_dir():
        return common_path.parent
    return None


def _candidate_checkouts(repo: Path) -> list[Path]:
    repo_resolved = Path(repo).resolve()
    roots = [repo_resolved]
    main_co = _git_main_checkout(repo_resolved)
    if main_co is not None:
        roots.append(main_co)
    repo_common = _git_common_dir(repo_resolved)
    extra_roots: list[Path] = []
    cfg = _home_config()
    if isinstance(cfg, dict):
        if isinstance(cfg.get("repo_dir"), str) and cfg["repo_dir"].strip():
            extra_roots.append(Path(cfg["repo_dir"]).resolve())
        for wd in (cfg.get("publisher_worktrees") or {}).values():
            if isinstance(wd, str) and wd.strip():
                extra_roots.append(Path(wd).resolve())
        wt_root = cfg.get("worktree_root")
        if isinstance(wt_root, str) and wt_root.strip():
            root_path = Path(wt_root).resolve()
            if root_path.is_dir():
                for child in sorted(root_path.iterdir()):
                    if child.is_dir() and not child.name.startswith("."):
                        extra_roots.append(child)
    for cand in extra_roots:
        if repo_common is not None:
            if not (cand / ".git").exists() or _git_common_dir(cand) != repo_common:
                continue
        roots.append(cand)
    deduped: list[Path] = []
    seen: set[str] = set()
    for path in roots:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def _locate_backend_env(repo: Path) -> Path:
    for checkout in _candidate_checkouts(repo):
        path = checkout / "backend" / ".env"
        if path.is_file() and not path.is_symlink():
            return path
    raise ValueError("Missing backend/.env for local DokiWorlds server")


def _sha256_files(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for path in paths:
        if path.is_file():
            h.update(path.name.encode("utf-8"))
            h.update(b"\0")
            h.update(path.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def _clean_tool_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV_KEYS}
    env.update(
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PYTHONUNBUFFERED="1",
        NO_COLOR="1",
        NEXT_TELEMETRY_DISABLED="1",
        NO_PROXY="localhost,127.0.0.1,.aliyuncs.com",
        UV_LINK_MODE="copy",
    )
    return env


def _venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _ensure_backend_venv(root: Path, snapshot: Path, repo: Path) -> Path:
    deps_root = root / "deps"
    deps_root.mkdir(parents=True, exist_ok=True)
    lock_hash = _sha256_files([snapshot / "backend" / "uv.lock", snapshot / "backend" / "pyproject.toml"])
    venv_dir = deps_root / f"backend-venv-{lock_hash[:16]}"
    stamp = venv_dir / "ready.sha256"
    python_exe = _venv_python(venv_dir)
    if python_exe.is_file() and stamp.is_file() and stamp.read_text(encoding="ascii").strip() == lock_hash:
        return python_exe
    uv = shutil.which("uv")
    if uv:
        env = _clean_tool_env()
        env["UV_PROJECT_ENVIRONMENT"] = str(venv_dir)
        for cmd in ([uv, "sync", "--frozen", "--link-mode=copy"], [uv, "sync", "--link-mode=copy"]):
            res = subprocess.run(
                cmd,
                cwd=snapshot / "backend",
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                creationflags=_no_window_flags(),
                check=False,
            )
            if res.returncode == 0 and python_exe.is_file():
                stamp.parent.mkdir(parents=True, exist_ok=True)
                stamp.write_text(lock_hash, encoding="ascii")
                return python_exe
    for checkout in _candidate_checkouts(repo):
        py = _venv_python(checkout / "backend" / ".venv")
        if py.is_file():
            return py
    raise ValueError("Unable to prepare backend Python environment for local server")


def _npm_command(args: list[str]) -> list[str]:
    if os.name == "nt":
        shim = shutil.which("npm.cmd")
        node = shutil.which("node.exe")
        if shim and node:
            entry = Path(shim).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if entry.is_file():
                return [node, str(entry), *args]
        return ["cmd.exe", "/d", "/s", "/c", "npm", *args]
    return ["npm", *args]


def _page_ok(port: int, path: str = "/", *, timeout: int = 30) -> bool:
    status_code, _ = _http_get(port, path, timeout=timeout)
    return status_code is not None and 200 <= status_code < 300


def _frontend_lock_files(root_dir: Path) -> list[Path]:
    fe = root_dir / "frontend"
    files = [fe / "package.json", fe / "package-lock.json"]
    sdk_dir = root_dir / "packages" / "dokiworlds-ext-sdk"
    pkg_json = sdk_dir / "package.json"
    files.append(pkg_json)
    if sdk_dir.is_dir():
        for p in sorted(sdk_dir.rglob("*")):
            if p == pkg_json or not p.is_file() or p.is_symlink():
                continue
            rel_parts = p.relative_to(sdk_dir).parts
            if any(part in ("node_modules", ".git", ".turbo", "__pycache__") for part in rel_parts):
                continue
            files.append(p)
    return files


def _rebind_workspace_packages(snapshot: Path, nm: Path) -> None:
    """Replace workspace junctions/symlinks inside node_modules with hermetic in-snapshot copies."""
    pkgs_root = snapshot / "packages"
    if not pkgs_root.is_dir() or not nm.is_dir():
        return
    for pkg_dir in sorted(pkgs_root.iterdir()):
        if not pkg_dir.is_dir() or pkg_dir.is_symlink() or getattr(pkg_dir, "is_junction", lambda: False)():
            continue
        manifest = pkg_dir / "package.json"
        if not manifest.is_file():
            continue
        try:
            pkg_name = str(json.loads(manifest.read_text(encoding="utf-8")).get("name") or "").strip()
        except (OSError, ValueError):
            continue
        if not pkg_name or ".." in pkg_name.split("/"):
            continue
        target = nm.joinpath(*pkg_name.split("/"))
        is_junc = bool(getattr(target, "is_junction", lambda: False)())
        if target.exists() or target.is_symlink() or is_junc:
            _unlink_junction_or_symlink(target)
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            pkg_dir,
            target,
            symlinks=False,
            ignore=shutil.ignore_patterns("node_modules", ".git", ".turbo", "__pycache__"),
        )


def _copy_checkout_node_modules(cand_nm: Path, nm: Path) -> None:
    def _ignore(dirpath: str, names: list[str]) -> list[str]:
        ignored: list[str] = []
        base = Path(dirpath)
        for name in names:
            entry = base / name
            if getattr(entry, "is_junction", lambda: False)():
                ignored.append(name)
        return ignored

    try:
        shutil.copytree(cand_nm, nm, symlinks=True, ignore=_ignore)
    except OSError:
        if nm.exists() or nm.is_symlink():
            _unlink_junction_or_symlink(nm)
            if nm.exists():
                shutil.rmtree(nm, ignore_errors=True)
        shutil.copytree(cand_nm, nm, symlinks=False, ignore=_ignore)


def _ensure_frontend_modules(root: Path, snapshot: Path, repo: Path) -> Path:
    fe = snapshot / "frontend"
    nm = fe / "node_modules"
    stamp = fe / ".otw-node-modules.sha256"
    lock_hash = _sha256_files(_frontend_lock_files(snapshot))
    next_bin = nm / "next" / "dist" / "bin" / "next"
    if (
        next_bin.is_file()
        and not nm.is_symlink()
        and not (hasattr(nm, "is_junction") and nm.is_junction())
        and stamp.is_file()
        and stamp.read_text(encoding="ascii").strip() == lock_hash
    ):
        _rebind_workspace_packages(snapshot, nm)
        return nm
    # Next.js 16 Turbopack enforces hermetic root resolution inside <snapshot>;
    # keep node_modules physically inside <snapshot>/frontend (no out-of-root junction).
    _unlink_junction_or_symlink(nm)
    if nm.exists():
        shutil.rmtree(nm, ignore_errors=True)
    # Fast path: adopt a matching idle cached node_modules from deps/frontend-spare via same-volume rename.
    spare_dir = root / "deps" / "frontend-spare"
    spare_nm = spare_dir / "node_modules"
    spare_stamp = spare_dir / "lock.sha256"
    if (
        (spare_nm / "next" / "dist" / "bin" / "next").is_file()
        and spare_stamp.is_file()
        and spare_stamp.read_text(encoding="ascii").strip() == lock_hash
    ):
        with suppress(OSError):
            spare_nm.rename(nm)
            if next_bin.is_file():
                _rebind_workspace_packages(snapshot, nm)
                stamp.write_text(lock_hash, encoding="ascii")
                return nm
    env = _clean_tool_env()
    res = subprocess.run(
        _npm_command(["ci", "--prefer-offline", "--no-audit", "--no-fund"]),
        cwd=fe,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=480,
        creationflags=_no_window_flags(),
        check=False,
    )
    if res.returncode == 0 and next_bin.is_file():
        _rebind_workspace_packages(snapshot, nm)
        stamp.write_text(lock_hash, encoding="ascii")
        return nm
    for checkout in _candidate_checkouts(repo):
        cand_fe = checkout / "frontend"
        cand_nm = cand_fe / "node_modules"
        if not (cand_nm / "next" / "dist" / "bin" / "next").is_file():
            continue
        cand_hash = _sha256_files(_frontend_lock_files(checkout))
        if cand_hash == lock_hash:
            if nm.exists() or nm.is_symlink():
                _unlink_junction_or_symlink(nm)
                if nm.exists():
                    shutil.rmtree(nm, ignore_errors=True)
            _copy_checkout_node_modules(cand_nm, nm)
            if next_bin.is_file():
                _rebind_workspace_packages(snapshot, nm)
                stamp.write_text(lock_hash, encoding="ascii")
                return nm
    raise ValueError("Unable to prepare frontend node_modules for local server")


def _prepare_snapshot(root: Path, repo: Path, sha: str) -> Path:
    snaps = root / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    dest = snaps / sha
    marker = dest / ".otw-snapshot-ready"
    env_source = _locate_backend_env(repo)
    if (
        marker.is_file()
        and marker.read_text(encoding="ascii").strip() == sha
        and (dest / ".deploy-info").is_file()
        and (dest / "backend" / ".env").is_file()
    ):
        return dest
    _ensure_commit_available(repo, sha)
    tmp = snaps / f"{sha}.tmp-{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True, exist_ok=False)
    archive = tmp / "archive.zip"
    try:
        subprocess.run(
            [
                "git", "--no-replace-objects", "-C", str(repo), "archive",
                "--format=zip", "-o", str(archive), sha, "--",
                ":(exclude,glob)**/.env*", ":(exclude,glob)**/*.pem", ":(exclude,glob)**/*.key",
            ],
            check=True,
            timeout=180,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_no_window_flags(),
        )
        with zipfile.ZipFile(archive) as zf:
            for entry in zf.infolist():
                path = Path(entry.filename)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or path.name.startswith(".env")
                    or (entry.external_attr >> 16) & 0o170000 == 0o120000
                ):
                    raise ValueError("Unsafe snapshot archive entry")
            zf.extractall(tmp)
        archive.unlink()
        (tmp / ".deploy-info").write_text(f"branch=dev\ncommit={sha}\n", encoding="ascii")
        env_dest = tmp / "backend" / ".env"
        shutil.copyfile(env_source, env_dest)
        with suppress(OSError):
            os.chmod(env_dest, 0o600)
        (tmp / ".otw-snapshot-ready").write_text(sha, encoding="ascii")
        if dest.exists():
            _remove_snapshot(str(dest), root)
        tmp.rename(dest)
        return dest
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _run_frontend_predev(snapshot: Path) -> None:
    frontend = snapshot / "frontend"
    env = _clean_tool_env()
    for rel in ("scripts/generate-gameplay-i18n-slice.mjs", "scripts/generate-world-first-screen-css.mjs"):
        script = frontend / rel
        if script.is_file():
            subprocess.run(
                ["node", str(script)],
                cwd=frontend,
                env=env,
                check=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_no_window_flags(),
            )
    stale_cache = frontend / ".next-run-all"
    if stale_cache.exists():
        shutil.rmtree(stale_cache, ignore_errors=True)


def _start_supervisor(
    root: Path,
    sha: str,
    snapshot: Path,
    python_exe: Path,
    frontend_port: int,
    backend_port: int,
) -> int:
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    sup_log = logs / f"supervisor-{sha[:12]}.log"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "_supervise",
        "--root", str(root),
        "--sha", sha,
        "--snapshot", str(snapshot),
        "--python", str(python_exe),
        "--frontend-port", str(frontend_port),
        "--backend-port", str(backend_port),
    ]
    with sup_log.open("ab") as log_file:
        proc = subprocess.Popen(
            cmd,
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            creationflags=_detached_flags(),
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )
    return proc.pid


def _wait_for_ready(
    supervisor_pid: int,
    sha: str,
    frontend_port: int,
    backend_port: int,
    *,
    timeout: int = STARTUP_TIMEOUT_SECONDS,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(supervisor_pid):
            raise RuntimeError("Local DokiWorlds server supervisor exited before readiness")
        if _health_ok(backend_port, timeout=2) and _health_ok(frontend_port, timeout=2):
            if probe_deploy_info(frontend_port, sha, timeout=3) is not None:
                if _page_ok(frontend_port, "/", timeout=30):
                    return
        time.sleep(0.5)
    raise RuntimeError("Local DokiWorlds server timed out waiting for readiness")


def ensure(
    repo: str | Path,
    sha: str,
    *,
    holder_pid: int | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    root_override: str | Path | None = None,
) -> dict[str, Any]:
    repo_path = Path(repo).resolve(strict=True)
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ValueError("Invalid target SHA")
    holder = os.getpid() if holder_pid is None else int(holder_pid)
    holder_birth = _pid_create_time(holder)
    root = server_root(root_override)
    with _prepare_lock(root):
        dead_existing: dict[str, Any] | None = None
        reused_payload: dict[str, Any] | None = None
        with _state_lock(root):
            now = time.time()
            state = _prune_state_locked(root, _load_state(root), now=now)
            instances = state["instances"]
            existing = instances.get(sha)
            if existing and _instance_alive(existing, sha):
                lease_id = uuid.uuid4().hex
                lease_row: dict[str, Any] = {
                    "holder_pid": holder,
                    "acquired_at": now,
                    "expires_at": now + max(60, int(lease_seconds)),
                }
                if holder_birth is not None:
                    lease_row["holder_birth"] = holder_birth
                existing.setdefault("leases", {})[lease_id] = lease_row
                existing["last_used_at"] = now
                state["latest_sha"] = sha
                if existing.get("backend_venv_dir"):
                    state["latest_backend_venv"] = existing["backend_venv_dir"]
                _save_state(root, state)
                reused_payload = {
                    "sha": sha,
                    "origin": f"http://{HOST}:{existing['frontend_port']}",
                    "host": HOST,
                    "frontend_port": existing["frontend_port"],
                    "backend_port": existing["backend_port"],
                    "backend_url": f"http://{HOST}:{existing['backend_port']}",
                    "lease_id": lease_id,
                    "reused": True,
                }
            else:
                state_dirty = False
                if existing:
                    dead_existing = instances.pop(sha)
                    state_dirty = True

                while len(instances) >= MAX_INSTANCES:
                    idle_shas = [s for s, row in instances.items() if not _active_leases(row, now)]
                    if not idle_shas:
                        break
                    victim = min(idle_shas, key=lambda s: float(instances[s].get("last_used_at") or 0))
                    state.setdefault("pending_evictions", []).append(instances.pop(victim))
                    state_dirty = True

                if state_dirty:
                    if state.get("latest_sha") not in instances:
                        state["latest_sha"] = max(
                            instances,
                            key=lambda s: float(instances[s].get("last_used_at") or 0),
                            default=None,
                        )
                    _save_state(root, state)

        if reused_payload is not None:
            _drain_pending_evictions(root, exclude_shas={sha})
            return reused_payload

        if dead_existing is not None:
            _stop_instance(dead_existing, root)
        # Drain expired/idle snapshots BEFORE _ensure_frontend_modules so node_modules is salvaged into frontend-spare.
        _drain_pending_evictions(root, exclude_shas={sha})

        snapshot = _prepare_snapshot(root, repo_path, sha)
        try:
            python_exe = _ensure_backend_venv(root, snapshot, repo_path)
            _ensure_frontend_modules(root, snapshot, repo_path)
            _run_frontend_predev(snapshot)
            with _state_lock(root):
                cur_instances = (_load_state(root).get("instances") or {})
                reserved_ports: set[int | None] = set()
                for row in cur_instances.values():
                    if isinstance(row, dict):
                        reserved_ports.add(row.get("frontend_port"))
                        reserved_ports.add(row.get("backend_port"))
                frontend_port = _select_port(FRONTEND_PORTS, reserved_ports)
                backend_port = _select_port(BACKEND_PORTS, reserved_ports | {frontend_port})
            sup_pid = _start_supervisor(root, sha, snapshot, python_exe, frontend_port, backend_port)
        except BaseException:
            _remove_snapshot(str(snapshot), root)
            raise

        sup_birth = _pid_create_time(sup_pid)
        venv_dir = _venv_dir_for_python(root, python_exe)
        backend_venv_dir = str(venv_dir) if venv_dir is not None else None
        lease_id = uuid.uuid4().hex
        with _state_lock(root):
            now = time.time()
            state = _load_state(root)
            instances = state["instances"]
            lease_row = {
                "holder_pid": holder,
                "acquired_at": now,
                "expires_at": now + max(60, int(lease_seconds)),
            }
            if holder_birth is not None:
                lease_row["holder_birth"] = holder_birth
            record: dict[str, Any] = {
                "sha": sha,
                "supervisor_pid": sup_pid,
                "frontend_port": frontend_port,
                "backend_port": backend_port,
                "snapshot_dir": str(snapshot),
                "python_exe": str(python_exe),
                "started_at": now,
                "last_used_at": now,
                "leases": {lease_id: lease_row},
            }
            if sup_birth is not None:
                record["supervisor_birth"] = sup_birth
            if backend_venv_dir:
                record["backend_venv_dir"] = backend_venv_dir
                state["latest_backend_venv"] = backend_venv_dir
            instances[sha] = record
            state["latest_sha"] = sha
            _save_state(root, state)
        _prune_backend_venvs(root, state)

        try:
            _wait_for_ready(sup_pid, sha, frontend_port, backend_port)
        except BaseException:
            _stop_instance(record, root)
            _remove_snapshot(str(snapshot), root)
            with _state_lock(root):
                err_state = _load_state(root)
                err_instances = err_state.get("instances") or {}
                cur = err_instances.get(sha)
                if isinstance(cur, dict) and cur.get("supervisor_pid") == sup_pid:
                    err_instances.pop(sha, None)
                    if err_state.get("latest_sha") == sha:
                        err_state["latest_sha"] = max(
                            err_instances,
                            key=lambda s: float(err_instances[s].get("last_used_at") or 0),
                            default=None,
                        )
                    _save_state(root, err_state)
            _prune_backend_venvs(root, err_state)
            raise
        return {
            "sha": sha,
            "origin": f"http://{HOST}:{frontend_port}",
            "host": HOST,
            "frontend_port": frontend_port,
            "backend_port": backend_port,
            "backend_url": f"http://{HOST}:{backend_port}",
            "lease_id": lease_id,
            "reused": False,
        }


def release(lease_id: str | None, *, root_override: str | Path | None = None) -> bool:
    if not lease_id:
        return False
    root = server_root(root_override)
    with _state_lock(root):
        now = time.time()
        state = _prune_state_locked(root, _load_state(root), now=now)
        removed = False
        for inst in state["instances"].values():
            leases = inst.get("leases") or {}
            if lease_id in leases:
                del leases[lease_id]
                inst["last_used_at"] = now
                removed = True
        if removed:
            _save_state(root, state)
    with _try_prepare_lock(root) as acquired:
        if acquired:
            _drain_pending_evictions(root)
    return removed


def stop(sha: str | None = None, *, root_override: str | Path | None = None) -> list[str]:
    root = server_root(root_override)
    with _prepare_lock(root):
        with _state_lock(root):
            state = _load_state(root)
            instances = state.get("instances") or {}
            targets = [sha] if sha else list(instances)
            stopped: list[str] = []
            for key in targets:
                inst = instances.pop(key, None)
                if inst:
                    state.setdefault("pending_evictions", []).append(inst)
                    stopped.append(key)
            if state.get("latest_sha") in stopped:
                state["latest_sha"] = max(
                    instances,
                    key=lambda s: float(instances[s].get("last_used_at") or 0),
                    default=None,
                )
            _save_state(root, state)
        _drain_pending_evictions(root)
        return stopped


def status(*, root_override: str | Path | None = None) -> dict[str, Any]:
    root = server_root(root_override)
    with _state_lock(root):
        now = time.time()
        state = _prune_state_locked(root, _load_state(root), now=now)
        summary: dict[str, Any] = {}
        for sha, inst in state["instances"].items():
            summary[sha] = {
                "origin": f"http://{HOST}:{inst['frontend_port']}",
                "backend_url": f"http://{HOST}:{inst['backend_port']}",
                "alive": _instance_alive(inst, sha),
                "leases": len(inst.get("leases") or {}),
                "started_at": inst.get("started_at"),
                "last_used_at": inst.get("last_used_at"),
            }
        result = {"root": str(root), "latest_sha": state.get("latest_sha"), "instances": summary}
    with _try_prepare_lock(root) as acquired:
        if acquired:
            _drain_pending_evictions(root)
    return result


def _supervise(
    root: Path,
    sha: str,
    snapshot: Path,
    python_exe: Path,
    frontend_port: int,
    backend_port: int,
) -> int:
    root_path = Path(root).resolve()
    snap_path = Path(snapshot).resolve()
    logs = root_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    backend_url = f"http://{HOST}:{backend_port}"
    env = _clean_tool_env()
    env.update(
        BACKEND_URL=backend_url,
        DOKI_RUN_ALL_NEXT_DEV="1",
        AUTH_LOCAL_CODE_ECHO="1",
    )
    backend_log = (logs / f"backend-{sha[:12]}.log").open("ab")
    frontend_log = (logs / f"frontend-{sha[:12]}.log").open("ab")
    backend: subprocess.Popen[bytes] | None = None
    frontend: subprocess.Popen[bytes] | None = None
    stop_event = threading.Event()

    def handle_signal(*_args: Any) -> None:
        stop_event.set()

    with suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, handle_signal)
    with suppress(ValueError, OSError):
        signal.signal(signal.SIGINT, handle_signal)

    try:
        backend = subprocess.Popen(
            [
                str(python_exe), "-m", "uvicorn", "app.main:app",
                "--host", HOST, "--port", str(backend_port),
                "--timeout-graceful-shutdown", "15",
            ],
            cwd=str(snap_path / "backend"),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=backend_log,
            stderr=backend_log,
            creationflags=_no_window_flags(),
            start_new_session=(os.name != "nt"),
        )
        sup_pid = os.getpid()
        sup_birth = _pid_create_time(sup_pid)
        backend_birth = _pid_create_time(backend.pid)
        pid_payload: dict[str, Any] = {
            "supervisor_pid": sup_pid,
            "backend_pid": backend.pid,
        }
        if sup_birth is not None:
            pid_payload["supervisor_birth"] = sup_birth
        if backend_birth is not None:
            pid_payload["backend_birth"] = backend_birth
        with suppress(OSError):
            write_json(_pid_file(root_path, sha), pid_payload)
        backend_ready = False
        deadline = time.monotonic() + 120
        while not stop_event.is_set() and time.monotonic() < deadline:
            if backend.poll() is not None:
                return 1
            if _health_ok(backend_port, timeout=2):
                backend_ready = True
                break
            stop_event.wait(0.4)
        if stop_event.is_set() or not backend_ready or backend.poll() is not None:
            return 1

        frontend = subprocess.Popen(
            [
                "node", "node_modules/next/dist/bin/next", "dev",
                "--hostname", HOST, "--port", str(frontend_port),
            ],
            cwd=str(snap_path / "frontend"),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=frontend_log,
            stderr=frontend_log,
            creationflags=_no_window_flags(),
            start_new_session=(os.name != "nt"),
        )
        pid_payload["frontend_pid"] = frontend.pid
        frontend_birth = _pid_create_time(frontend.pid)
        if frontend_birth is not None:
            pid_payload["frontend_birth"] = frontend_birth
        with suppress(OSError):
            write_json(_pid_file(root_path, sha), pid_payload)
        while not stop_event.is_set():
            if backend.poll() is not None or frontend.poll() is not None:
                return 1
            now = time.time()
            state = _load_state(root_path)
            inst = state.get("instances", {}).get(sha)
            if not isinstance(inst, dict) or inst.get("supervisor_pid") != os.getpid():
                return 0
            active = _active_leases(inst, now)
            ttl = IDLE_TTL_SECONDS if state.get("latest_sha") == sha else STALE_IDLE_TTL_SECONDS
            if not active and (now - float(inst.get("last_used_at") or 0)) > ttl:
                return 0
            stop_event.wait(10)
        return 0
    finally:
        for proc in (frontend, backend):
            if proc and proc.poll() is None:
                _terminate_pid_tree(proc.pid)
            if proc and hasattr(proc, "wait"):
                with suppress(Exception):
                    proc.wait(timeout=1)
        with suppress(OSError):
            _pid_file(root_path, sha).unlink()
        backend_log.close()
        frontend_log.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ensure = sub.add_parser("ensure")
    p_ensure.add_argument("--repo", required=True, type=Path)
    p_ensure.add_argument("--sha", required=True)
    p_ensure.add_argument("--holder-pid", type=int, default=None)
    p_ensure.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    p_ensure.add_argument("--root", type=Path, default=None)

    p_release = sub.add_parser("release")
    p_release.add_argument("--lease", required=True)
    p_release.add_argument("--root", type=Path, default=None)

    p_stop = sub.add_parser("stop")
    p_stop.add_argument("--sha", default=None)
    p_stop.add_argument("--root", type=Path, default=None)

    p_status = sub.add_parser("status")
    p_status.add_argument("--root", type=Path, default=None)

    p_sup = sub.add_parser("_supervise")
    p_sup.add_argument("--root", required=True, type=Path)
    p_sup.add_argument("--sha", required=True)
    p_sup.add_argument("--snapshot", required=True, type=Path)
    p_sup.add_argument("--python", required=True, type=Path)
    p_sup.add_argument("--frontend-port", required=True, type=int)
    p_sup.add_argument("--backend-port", required=True, type=int)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "ensure":
            print(json.dumps(ensure(
                args.repo, args.sha, holder_pid=args.holder_pid,
                lease_seconds=args.lease_seconds, root_override=args.root,
            )))
            return 0
        if args.cmd == "release":
            print(json.dumps({"released": release(args.lease, root_override=args.root)}))
            return 0
        if args.cmd == "stop":
            print(json.dumps({"stopped": stop(args.sha, root_override=args.root)}))
            return 0
        if args.cmd == "status":
            print(json.dumps(status(root_override=args.root)))
            return 0
        if args.cmd == "_supervise":
            return _supervise(
                args.root, args.sha, args.snapshot, args.python,
                args.frontend_port, args.backend_port,
            )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Local server error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
