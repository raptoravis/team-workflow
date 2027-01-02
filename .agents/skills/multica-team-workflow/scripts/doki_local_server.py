"""SHA-shared local frontend/backend server manager for DokiWorlds QA and Testbot."""

import argparse
import base64
from contextlib import contextmanager, suppress
import ctypes
import errno
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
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

import project_policy as policy
import qa_project as project
import qa_setup
from installation_lock import lock_root
from resources import save
from runtime_bundle import installed_home

HOST = "127.0.0.1"
MOBILE_FIXTURE_ROOT = "mobile-fixture-v1"
IDLE_TTL_SECONDS = 1800
STALE_IDLE_TTL_SECONDS = 120
MAX_INSTANCES = 3
DEFAULT_LEASE_SECONDS = 3600
STARTUP_TIMEOUT_SECONDS = 180
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CATALOG_TIMING = re.compile(
    r"(catalog_http|catalog_total|catalog_query|catalog_load|catalog_objects|"
    r"catalog_delivery|catalog_reviews|catalog_work_stats|content_wait);dur=([0-9]{1,9}(?:\.[0-9]{1,3})?)"
)
SAFE_ENV_KEYS = frozenset({
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
    "LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "PLAYWRIGHT_BROWSERS_PATH",
    "UV_CACHE_DIR", "NPM_CONFIG_CACHE", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "COMMONPROGRAMFILES", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "TEMP", "TMP", "TMPDIR",
})


_INPROC_LOCKS_GUARD = threading.Lock()
_INPROC_LOCKS = {}
_KERNEL32 = None
_SCRIPT_PATH = Path(__file__).resolve()


def _get_inproc_lock(key):
    with _INPROC_LOCKS_GUARD:
        lock = _INPROC_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INPROC_LOCKS[key] = lock
        return lock


def _open_lock_fd(lock_target):
    target = Path(lock_target).expanduser().resolve()
    lroot = lock_root()
    identity = hashlib.sha256(os.path.normcase(str(target)).encode("utf-8")).hexdigest()
    path = lroot / f"{identity}.lock"
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("Redirected local server management lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno == getattr(errno, "ELOOP", None):
            raise ValueError("Redirected local server management lock") from error
        raise
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        with suppress(OSError):
            os.close(fd)
        raise ValueError("Redirected local server management lock")
    with suppress(OSError):
        if os.fstat(fd).st_size == 0:
            os.write(fd, b" ")
    return path, fd


def _try_os_lock(fd):
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _release_os_lock(fd):
    with suppress(OSError):
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def _blocking_file_lock(lock_target, *, purpose, timeout_seconds):
    target = Path(lock_target).expanduser().resolve()
    key = os.path.normcase(str(target))
    inproc = _get_inproc_lock(key)
    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    while not inproc.acquire(blocking=False):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timed out waiting for {purpose} lock: {target}")
        time.sleep(0.05)
    fd = None
    os_locked = False
    try:
        path, fd = _open_lock_fd(target)
        while not _try_os_lock(fd):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for {purpose} lock: {path}")
            time.sleep(0.05)
        os_locked = True
        with suppress(OSError):
            os.lseek(fd, 1, os.SEEK_SET)
            os.ftruncate(fd, 1)
            os.write(fd, json.dumps(dict(pid=os.getpid(), purpose=purpose)).encode("utf-8"))
        yield path
    finally:
        if fd is not None:
            if os_locked:
                _release_os_lock(fd)
            with suppress(OSError):
                os.close(fd)
        inproc.release()


@contextmanager
def _try_file_lock(lock_target):
    target = Path(lock_target).expanduser().resolve()
    key = os.path.normcase(str(target))
    inproc = _get_inproc_lock(key)
    if not inproc.acquire(blocking=False):
        yield False
        return
    fd = None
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


def _prepare_lock(root, timeout_seconds=600.0):
    return _blocking_file_lock(
        Path(root) / "prepare.lock",
        purpose="DokiWorlds local server prepare",
        timeout_seconds=timeout_seconds,
    )


def _try_prepare_lock(root):
    return _try_file_lock(Path(root) / "prepare.lock")


def _state_lock(root, timeout_seconds=30.0):
    return _blocking_file_lock(
        Path(root) / "state.lock",
        purpose="DokiWorlds local server state",
        timeout_seconds=timeout_seconds,
    )


_WIN_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _no_window_flags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _detached_flags(*, breakaway=True):
    if os.name != "nt":
        return 0
    # Avoid combining DETACHED_PROCESS with CREATE_NO_WINDOW; explicitly request
    # CREATE_BREAKAWAY_FROM_JOB so the shared local server survives when an agent
    # command's Windows Job Object (KILL_ON_JOB_CLOSE | BREAKAWAY_OK) closes.
    flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    if breakaway:
        flags |= getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", _WIN_CREATE_BREAKAWAY_FROM_JOB)
    return flags


def _get_kernel32():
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


def _proc_stat_after_comm(pid):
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


def _pid_create_time(pid):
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


def _pid_matches_birth(pid, expected_birth):
    if expected_birth is None:
        return True
    actual = _pid_create_time(pid)
    if actual is None:
        return True
    return actual == expected_birth


def _pid_alive(pid):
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


def _pgid_alive(pgid):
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


def _terminate_pid_tree(pid):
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


def _port_available(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            with suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            sock.bind((HOST, port))
            return True
        except OSError:
            return False


def _select_port(candidates, reserved):
    for port in candidates:
        if port in reserved:
            continue
        if _port_available(port):
            return port
    raise RuntimeError("No available local port in pool")


def _http_get(port, path, *, timeout=4):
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


def probe_deploy_info(port, sha=None, *, timeout=4, path="/api/deploy-info"):
    status, body = _http_get(port, path, timeout=timeout)
    if status != 200:
        return None
    try:
        data = json.loads(body.decode("utf8", errors="replace"))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("available") is not True or data.get("branch") != policy.LIVE_DOKI[1]:
        return None
    commit = data.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{12,40}", commit):
        return None
    if sha and not sha.startswith(commit):
        return None
    return data


def _health_ok(port, *, timeout=3, path="/api/health"):
    status, _ = _http_get(port, path, timeout=timeout)
    return status is not None and 200 <= status < 300


def _discovery_request(port, path):
    conn = HTTPConnection(HOST, port, timeout=30)
    started = time.monotonic()
    try:
        conn.request("GET", path, headers={"X-Doki-Content-Language": "zh-TW"})
        response = conn.getresponse()
        result = {"status": response.status, "headers_ms": round((time.monotonic() - started) * 1000)}
        language = response.getheader("Content-Language")
        if language in ("en", "zh-TW", "zh-CN"):
            result["language"] = language
        if path == "/api/game/packs":
            timings = {}
            for metric in response.getheader("Server-Timing", "").split(","):
                match = CATALOG_TIMING.fullmatch(metric.strip())
                if match:
                    name, duration = match.groups()
                    timings[name] = float(duration)
            if timings:
                result["catalog_ms"] = timings
        return result
    except (HTTPException, OSError) as exc:
        failure = "timeout" if isinstance(exc, TimeoutError) else "transport"
        return {"failure": failure, "elapsed_ms": round((time.monotonic() - started) * 1000)}
    finally:
        conn.close()


def diagnose_home_discovery(root, sha):
    """Sample the existing managed instance without acquiring a QA account or lease."""
    if not SHA_RE.fullmatch(sha):
        raise ValueError("Invalid diagnostic SHA")
    instance = _load_state(root)["instances"].get(sha)
    if not instance or not _instance_alive(instance, sha):
        return {"sha": sha, "binding": "unavailable"}
    frontend = instance["frontend_port"]
    backend = instance["backend_port"]
    # Start with the failing browser-side path. A direct backend request can warm its caches.
    samples = {
        "proxy_dice": _discovery_request(frontend, "/api/world/public-dice"),
        "backend_dice": _discovery_request(backend, "/api/world/public-dice"),
        "backend_catalog": _discovery_request(backend, "/api/game/packs"),
    }
    current = _load_state(root)["instances"].get(sha)
    identity_fields = ("supervisor_pid", "supervisor_birth", "frontend_port", "backend_port")
    if (not current or any(current.get(key) != instance.get(key) for key in identity_fields)
            or not _instance_alive(current, sha)):
        return {"sha": sha, "binding": "changed_or_unavailable"}
    return {"sha": sha, "binding": "same_instance", "samples": samples,
            "measurement": {"request_order": list(samples), "cache_state": "uncontrolled", "body_validated": False}}


def _home_state():
    home = installed_home(__file__)
    if not home:
        return None
    path = home / "native.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def server_root(root_override=None):
    if root_override:
        raw_base = Path(root_override).expanduser()
    elif os.environ.get("MTW_DOKI_LOCAL_SERVER_DIR"):
        raw_base = Path(os.environ["MTW_DOKI_LOCAL_SERVER_DIR"]).expanduser()
    else:
        state = _home_state()
        wt_root = state.get("worktree_root") if isinstance(state, dict) else None
        if isinstance(wt_root, str) and wt_root.strip():
            wt_parent = Path(wt_root).expanduser()
            if wt_parent.is_symlink() or getattr(wt_parent, "is_junction", lambda: False)():
                raise ValueError("Redirected local server worktree root")
            raw_base = wt_parent.resolve() / ".mtw-local-server"
        else:
            uid_suffix = f"-{os.geteuid()}" if hasattr(os, "geteuid") else ""
            raw_base = Path(tempfile.gettempdir()) / f"mtw-doki-local-server{uid_suffix}"
    if raw_base.is_symlink() or getattr(raw_base, "is_junction", lambda: False)():
        raise ValueError("Redirected local server root directory")
    raw_base.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(raw_base)
    if (stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode)
            or getattr(raw_base, "is_junction", lambda: False)()):
        raise ValueError("Redirected local server root directory")
    if hasattr(os, "geteuid"):
        if st.st_uid != os.geteuid():
            raise ValueError("Untrusted local server root directory owner")
        if (st.st_mode & 0o077) != 0:
            os.chmod(raw_base, 0o700)
    return raw_base.resolve()


def _read_state_checked(root):
    """Return parsed state, empty default if missing, or None on transient read/parse errors."""
    path = root / "state.json"
    try:
        data = json.loads(path.read_text(encoding="utf8"))
    except FileNotFoundError:
        return {"version": 1, "latest_sha": None, "instances": {}}
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("instances"), dict):
        return None
    return data


def _load_state(root):
    data = _read_state_checked(root)
    if data is None:
        raise RuntimeError("Managed local server state is unreadable")
    return data


def _save_state(root, state):
    for attempt in range(4):
        try:
            save(root / "state.json", state)
            return
        except PermissionError as exc:
            if os.name != "nt" or attempt >= 3 or getattr(exc, "winerror", None) not in (5, 32, None):
                raise
            time.sleep(0.05 * (attempt + 1))


def _active_leases(inst, now):
    leases = inst.get("leases") or {}
    kept = {}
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


def _supervisor_alive(inst):
    sup_pid = inst.get("supervisor_pid")
    return _pid_alive(sup_pid) and _pid_matches_birth(sup_pid, inst.get("supervisor_birth"))


def _instance_alive(inst, sha):
    if not _supervisor_alive(inst):
        return False
    fp = inst.get("frontend_port")
    bp = inst.get("backend_port")
    if not isinstance(fp, int) or not isinstance(bp, int):
        return False
    return (_health_ok(bp, timeout=2, path=inst.get("health", "/api/health"))
            and probe_deploy_info(fp, sha, timeout=3, path=inst.get("deploy", "/api/deploy-info")) is not None)


def _pid_file(root, sha):
    return root / f"pids-{sha}.json"


def _stop_instance(inst, root=None):
    # Terminate supervisor first so it cannot spawn new children while we read pids-<sha>.json.
    sup_pid = inst.get("supervisor_pid")
    sup_birth = inst.get("supervisor_birth")
    seen = set()
    if isinstance(sup_pid, int) and sup_pid > 0:
        seen.add(sup_pid)
        if _pid_matches_birth(sup_pid, sup_birth):
            _terminate_pid_tree(sup_pid)

    targets = []
    for pid_key, birth_key in (
        ("frontend_pid", "frontend_birth"),
        ("backend_pid", "backend_birth"),
    ):
        pid = inst.get(pid_key)
        if isinstance(pid, int) and pid > 0:
            targets.append((pid, inst.get(birth_key)))
    sha = inst.get("sha")
    pf = _pid_file(root, sha) if (root and sha) else None
    if pf is not None and pf.is_file():
        with suppress(OSError, ValueError):
            extra = json.loads(pf.read_text(encoding="utf8"))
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


def _unlink_junction_or_symlink(path):
    if not path.exists() and not path.is_symlink():
        return
    is_junc = hasattr(path, "is_junction") and path.is_junction()
    if path.is_symlink() or is_junc:
        if os.name == "nt" and is_junc:
            path.rmdir()
        else:
            path.unlink()


def _remove_snapshot(path_str, root=None):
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
    try:
        layout = project.layout(snap)
        binary = project.frontend_binary(snap)
    except qa_setup.SetupError:
        # Never follow a malformed layout to salvage cache entries. The owned
        # snapshot still needs cleanup, including its private environment file.
        if root is not None and snap.resolve() == snap:
            shutil.rmtree(snap, ignore_errors=True)
        return
    nm = snap / layout["frontend"] / "node_modules"
    stamp = snap / layout["frontend"] / ".mtw-node-modules.sha256"
    deps_stamp = snap / layout["frontend"] / ".mtw-node-modules-deps.sha256"
    # Salvage clean node_modules into deps/frontend-spare so the next SHA avoids npm ci.
    if (root and nm.is_dir() and nm.resolve() == nm and not nm.is_symlink()
            and not (hasattr(nm, "is_junction") and nm.is_junction())
            and (nm / binary).is_file()
            and stamp.is_file()):
        with suppress(OSError):
            stamp_hash = stamp.read_text(encoding="ascii").strip()
            deps_hash = deps_stamp.read_text(encoding="ascii").strip() if deps_stamp.is_file() else ""
            if not deps_hash and (snap / layout["frontend"] / layout["frontend_lock"]).is_file():
                deps_hash = _sha256_files(_frontend_deps_files(snap))
            spare_dir = Path(root) / "deps" / "frontend-spare"
            spare_nm = spare_dir / "node_modules"
            spare_lock = spare_dir / "lock.sha256"
            spare_deps = spare_dir / "deps.sha256"
            spare_valid = (
                (spare_nm / binary).is_file()
                and spare_lock.is_file()
                and spare_lock.read_text(encoding="ascii").strip() == stamp_hash
                and (not deps_hash or (spare_deps.is_file() and spare_deps.read_text(encoding="ascii").strip() == deps_hash))
            )
            if not spare_valid:
                if spare_nm.exists() or spare_nm.is_symlink():
                    _unlink_junction_or_symlink(spare_nm)
                    if spare_nm.exists():
                        shutil.rmtree(spare_nm, ignore_errors=True)
                spare_dir.mkdir(parents=True, exist_ok=True)
                nm.rename(spare_nm)
                spare_lock.write_text(stamp_hash, encoding="ascii")
                if deps_hash:
                    spare_deps.write_text(deps_hash, encoding="ascii")
                elif spare_deps.exists():
                    spare_deps.unlink()
    with suppress(OSError):
        _unlink_junction_or_symlink(nm)
    with suppress(OSError):
        shutil.rmtree(snap, ignore_errors=True)


def _venv_name_for_python(root, python_exe):
    if not python_exe:
        return None
    with suppress(OSError, ValueError):
        deps_root = (Path(root).resolve() / "deps").resolve()
        py_raw = Path(python_exe)
        # Do not dereference the leaf `python` binary symlink on POSIX (<venv>/bin/python -> /usr/bin/python3).
        if py_raw.parent.name in ("bin", "Scripts"):
            venv_dir = py_raw.parent.resolve().parent
            if venv_dir.parent == deps_root and venv_dir.name.startswith("backend-venv-"):
                return venv_dir.name
        py_path = py_raw.resolve()
        if py_path.is_relative_to(deps_root):
            parts = py_path.relative_to(deps_root).parts
            if parts and parts[0].startswith("backend-venv-"):
                return parts[0]
    return None


def _prune_backend_venvs(root, state):
    deps_root = Path(root) / "deps"
    if not deps_root.is_dir():
        return
    instances = (state.get("instances") or {}) if isinstance(state, dict) else {}
    referenced = set()
    for inst in instances.values():
        if not isinstance(inst, dict):
            continue
        vname = inst.get("backend_venv")
        if isinstance(vname, str) and vname.startswith("backend-venv-"):
            referenced.add(vname)
        vn = _venv_name_for_python(root, inst.get("python_exe"))
        if vn:
            referenced.add(vn)
        snap_str = inst.get("snapshot_dir")
        if snap_str:
            snap = Path(snap_str)
            with suppress(qa_setup.SetupError, OSError):
                if (snap / project.layout(snap)["backend"]).is_dir():
                    lh = _backend_hash(snap)
                    referenced.add(f"backend-venv-{lh[:16]}")
    latest_venv = state.get("latest_backend_venv") if isinstance(state, dict) else None
    keep = set(referenced)
    if isinstance(latest_venv, str) and latest_venv.startswith("backend-venv-"):
        keep.add(latest_venv)
    with suppress(OSError):
        for child in deps_root.iterdir():
            if child.name.startswith("backend-venv-") and child.name not in keep:
                with suppress(OSError):
                    shutil.rmtree(child, ignore_errors=True)


def _idle_expired(inst, active, now, *, latest):
    ttl = IDLE_TTL_SECONDS if latest else STALE_IDLE_TTL_SECONDS
    return not active and now - float(inst.get("last_used_at") or 0) > ttl


def _prune_state_locked(root, state, *, now=None, target_sha=None):
    now = time.time() if now is None else now
    instances = state.get("instances") or {}
    pending = state.get("pending_evictions")
    if not isinstance(pending, list):
        pending = []
        state["pending_evictions"] = pending
    latest = state.get("latest_sha")
    changed = False
    targets = list(instances) if target_sha is None else (target_sha,)
    for sha in targets:
        inst = instances[sha]
        if not isinstance(inst, dict):
            del instances[sha]
            changed = True
            continue
        active = _active_leases(inst, now)
        if active != (inst.get("leases") or {}):
            inst["leases"] = active
            changed = True
        if not _supervisor_alive(inst):
            pending.append(instances.pop(sha))
            changed = True
            continue
        if _idle_expired(inst, active, now, latest=sha == latest):
            pending.append(instances.pop(sha))
            changed = True
    if latest and latest not in instances:
        state["latest_sha"] = max(
            instances, key=lambda s: float(instances[s].get("last_used_at") or 0), default=None
        )
        changed = True
    if changed:
        _save_state(root, state)
    return state


_prune_state = _prune_state_locked


def _drain_pending_evictions(root, *, exclude_shas=()):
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


def _git(repo, *args, timeout=60):
    return subprocess.check_output(
        ["git", "--no-replace-objects", *args],
        cwd=repo,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_no_window_flags(),
    ).decode("utf8", errors="replace").strip()


def _ensure_commit_available(repo, sha):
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
        ["git", "--git-dir", str(common_path), "fetch", "--no-write-fetch-head", "origin", "refs/heads/" + policy.LIVE_DOKI[1]],
        check=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_no_window_flags(),
    )
    if _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}") != sha:
        raise ValueError(f"Commit {sha} not found in repository")


def _git_common_dir(repo):
    with suppress(OSError, subprocess.SubprocessError):
        common = _git(repo, "rev-parse", "--git-common-dir", timeout=10)
        if common:
            common_path = Path(common)
            if not common_path.is_absolute():
                return (Path(repo) / common_path).resolve()
            return common_path.resolve()
    return None


def _git_main_checkout(repo):
    common_path = _git_common_dir(repo)
    if common_path is not None and common_path.name == ".git" and common_path.parent.is_dir():
        return common_path.parent
    return None


def _candidate_checkouts(repo):
    repo_resolved = Path(repo).resolve()
    roots = [repo_resolved]
    main_co = _git_main_checkout(repo_resolved)
    if main_co is not None:
        roots.append(main_co)
    repo_common = _git_common_dir(repo_resolved)
    extra_roots = []
    state = _home_state()
    if isinstance(state, dict):
        for key in ("repo_dir", "repository_path"):
            val = state.get(key)
            if isinstance(val, str) and val.strip():
                extra_roots.append(Path(val).resolve())
        for agent in state.get("agents") or ():
            if isinstance(agent, dict):
                wd = agent.get("working_directory")
                if isinstance(wd, str) and wd.strip():
                    extra_roots.append(Path(wd).resolve())
        wt_root = state.get("worktree_root")
        if isinstance(wt_root, str) and wt_root.strip():
            root_path = Path(wt_root).resolve()
            if root_path.is_dir():
                for child in sorted(root_path.iterdir()):
                    if child.is_dir() and child.name.startswith("wt-"):
                        extra_roots.append(child)
    for cand in extra_roots:
        if repo_common is not None:
            if not (cand / ".git").exists() or _git_common_dir(cand) != repo_common:
                continue
        roots.append(cand)
    deduped = []
    seen = set()
    for path in roots:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def _locate_backend_env(repo, backend=None):
    backend = backend or project.LEGACY["backend"]
    for checkout in _candidate_checkouts(repo):
        path = checkout / backend / ".env"
        if path.is_file() and not path.is_symlink() and path.resolve() == path:
            return path
    raise ValueError("Missing private backend environment for QA")


def _sha256_files(paths):
    h = hashlib.sha256()
    for path in paths:
        if path.is_file():
            h.update(path.name.encode("utf8"))
            h.update(b"\0")
            h.update(path.read_bytes())
            h.update(b"\0")
    return h.hexdigest()


def _clean_tool_env():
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


def _venv_python(venv_dir):
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _backend_hash(snapshot):
    cfg = project.layout(snapshot)
    backend = snapshot / cfg["backend"]
    return _sha256_files([snapshot / qa_setup.PATH, snapshot / project.LAYOUT,
                          backend / cfg["backend_lock"], backend / cfg["backend_manifest"]])


def _ensure_backend_venv(root, snapshot, repo, *, reuse_only=False):
    layout = project.layout(snapshot)
    attempts = qa_setup.commands(snapshot, "server-backend", "backend", limit=2, max_timeout=300)
    deps_root = root / "deps"
    deps_root.mkdir(parents=True, exist_ok=True)
    lock_hash = _backend_hash(snapshot)
    venv_dir = deps_root / f"backend-venv-{lock_hash[:16]}"
    stamp = venv_dir / "ready.sha256"
    python_exe = _venv_python(venv_dir)
    if python_exe.is_file() and stamp.is_file() and stamp.read_text(encoding="ascii").strip() == lock_hash:
        return python_exe
    env = dict(_clean_tool_env(), UV_PROJECT_ENVIRONMENT=str(venv_dir))
    backend = snapshot / layout["backend"]

    def install(cmd, cwd, env, *, timeout):
        return subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=timeout, creationflags=_no_window_flags())

    first_command, _ = attempts[0]
    if not reuse_only and (first_command[0] != "uv" or shutil.which("uv")):
        for argv, timeout in attempts:
            res = qa_setup.backend_install(argv, backend, backend / layout["backend_lock"],
                                           venv_dir, env, install, timeout)
            if res.returncode == 0 and python_exe.is_file():
                stamp.parent.mkdir(parents=True, exist_ok=True)
                stamp.write_text(lock_hash, encoding="ascii")
                return python_exe
    if first_command[0] != "uv":
        raise ValueError("Locked QA backend installation failed")
    # Only borrow an environment for the same dependency and setup inputs.
    for checkout in _candidate_checkouts(repo):
        py = _venv_python(checkout / layout["backend"] / project.snapshot_resources(snapshot)["venv"])
        if py.is_file() and _backend_hash(checkout) == lock_hash:
            return py
    raise ValueError("Unable to prepare backend Python environment for local server")


def _npm_command(args):
    if os.name == "nt":
        shim = shutil.which("npm.cmd")
        node = shutil.which("node.exe")
        if shim and node:
            entry = Path(shim).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
            if entry.is_file():
                return [node, str(entry), *args]
        return ["cmd.exe", "/d", "/s", "/c", "npm", *args]
    return ["npm", *args]


def _page_ok(port, path="/", *, timeout=30):
    status, _ = _http_get(port, path, timeout=timeout)
    return status is not None and 200 <= status < 300


def _frontend_deps_files(root_dir):
    """Manifests that determine third-party npm packages (workspace packages are rebound separately)."""
    cfg = project.layout(root_dir)
    fe = root_dir / cfg["frontend"]
    files = [root_dir / qa_setup.PATH, root_dir / project.LAYOUT, root_dir / project.SERVER,
             fe / cfg["frontend_manifest"], fe / cfg["frontend_lock"]]
    pkgs_root = root_dir / cfg["packages"]
    if pkgs_root.is_dir():
        for pkg_dir in sorted(pkgs_root.iterdir()):
            if not pkg_dir.is_dir() or pkg_dir.is_symlink() or getattr(pkg_dir, "is_junction", lambda: False)():
                continue
            manifest = pkg_dir / "package.json"
            if manifest.is_file() and not manifest.is_symlink():
                files.append(manifest)
    return files


def _frontend_lock_files(root_dir):
    # Fingerprint the same workspace packages that will be copied into the sandbox.
    files = _frontend_deps_files(root_dir)
    packages = root_dir / project.layout(root_dir)["packages"]
    for manifest in list(files):
        if manifest.parent.parent != packages:
            continue
        for path in sorted(manifest.parent.rglob("*")):
            if path == manifest or not path.is_file() or path.resolve() != path:
                continue
            parts = path.relative_to(manifest.parent).parts
            if not any(part in ("node_modules", ".git", ".turbo", "__pycache__") for part in parts):
                files.append(path)
    return files


def _rebind_workspace_packages(snapshot, nm):
    """Replace workspace junctions/symlinks inside node_modules with hermetic in-snapshot copies."""
    pkgs_root = snapshot / project.layout(snapshot)["packages"]
    if not pkgs_root.is_dir() or not nm.is_dir():
        return
    for pkg_dir in sorted(pkgs_root.iterdir()):
        if not pkg_dir.is_dir() or pkg_dir.is_symlink() or getattr(pkg_dir, "is_junction", lambda: False)():
            continue
        manifest = pkg_dir / "package.json"
        if not manifest.is_file():
            continue
        try:
            pkg_name = (json.loads(manifest.read_text(encoding="utf-8")).get("name") or "").strip()
        except (OSError, ValueError):
            continue
        if not pkg_name:
            continue
        if not re.fullmatch(r"(?:@[\w-]+/)?[\w-][\w.-]*", pkg_name):
            raise ValueError("Unsafe workspace package name")
        target = nm.joinpath(*pkg_name.split("/"))
        if target.parent.resolve() != target.parent or not target.parent.is_relative_to(nm):
            raise ValueError("Redirected workspace package directory")
        is_junc = getattr(target, "is_junction", lambda: False)()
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


def _copy_checkout_node_modules(cand_nm, nm, binary):
    def _clean_dest():
        if nm.exists() or nm.is_symlink():
            _unlink_junction_or_symlink(nm)
            if nm.exists():
                shutil.rmtree(nm, ignore_errors=True)

    if os.name == "nt":
        robocopy = shutil.which("robocopy")
        if robocopy:
            _clean_dest()
            nm.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(
                [
                    robocopy, str(cand_nm), str(nm),
                    "/E", "/XJ", "/MT:16", "/R:1", "/W:1",
                    "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
                    "/XD", ".cache",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=300,
                creationflags=_no_window_flags(),
            )
            src_next = cand_nm / binary
            dst_next = nm / binary
            # robocopy returns 0..7 on success; >=8 indicates copy failure.
            if 0 <= res.returncode < 8 and (not src_next.is_file() or dst_next.is_file()):
                return
            _clean_dest()

    def _ignore(dirpath, names):
        ignored = []
        base = Path(dirpath)
        for name in names:
            if name == ".cache":
                ignored.append(name)
                continue
            entry = base / name
            if getattr(entry, "is_junction", lambda: False)():
                ignored.append(name)
        return ignored

    try:
        shutil.copytree(cand_nm, nm, symlinks=True, ignore=_ignore)
    except OSError:
        _clean_dest()
        shutil.copytree(cand_nm, nm, symlinks=False, ignore=_ignore)


def _read_stamp(path):
    if not path.is_file():
        return ""
    with suppress(OSError):
        return path.read_text(encoding="ascii").strip()
    return ""


def _peer_snapshot_node_modules(root, snapshot, lock_hash, deps_hash, binary):
    snaps = Path(root) / "snapshots"
    if not snaps.is_dir():
        return []
    snap_resolved = Path(snapshot).resolve()
    candidates = []
    for child in sorted(snaps.iterdir()):
        if not child.is_dir() or child.is_symlink() or getattr(child, "is_junction", lambda: False)():
            continue
        if ".tmp-" in child.name or child.resolve() == snap_resolved:
            continue
        try:
            peer_fe = child / project.layout(child)["frontend"]
        except qa_setup.SetupError:
            continue
        cand_nm = peer_fe / "node_modules"
        if (cand_nm.is_symlink() or getattr(cand_nm, "is_junction", lambda: False)()
                or not (cand_nm / binary).is_file()):
            continue
        cand_lock = _read_stamp(peer_fe / ".mtw-node-modules.sha256")
        cand_deps = _read_stamp(peer_fe / ".mtw-node-modules-deps.sha256")
        if cand_lock == lock_hash or (deps_hash and cand_deps == deps_hash):
            candidates.append(cand_nm)
    return candidates


def _ensure_frontend_modules(root, snapshot, repo):
    (argv, timeout), = qa_setup.commands(snapshot, "server-frontend", "frontend", max_timeout=480)
    layout = project.layout(snapshot)
    fe = snapshot / layout["frontend"]
    nm = fe / "node_modules"
    stamp = fe / ".mtw-node-modules.sha256"
    deps_stamp = fe / ".mtw-node-modules-deps.sha256"
    lock_hash = _sha256_files(_frontend_lock_files(snapshot))
    deps_hash = _sha256_files(_frontend_deps_files(snapshot))
    binary = project.frontend_binary(snapshot)
    next_bin = nm / binary

    def _finalize():
        _rebind_workspace_packages(snapshot, nm)
        stamp.write_text(lock_hash, encoding="ascii")
        deps_stamp.write_text(deps_hash, encoding="ascii")
        return nm

    if (next_bin.is_file() and not nm.is_symlink()
            and not (hasattr(nm, "is_junction") and nm.is_junction())
            and (_read_stamp(stamp) == lock_hash or _read_stamp(deps_stamp) == deps_hash)):
        return _finalize()
    # Next.js 16 Turbopack enforces hermetic root resolution inside <snapshot>;
    # keep node_modules physically inside <snapshot>/frontend (no out-of-root junction).
    _unlink_junction_or_symlink(nm)
    if nm.exists():
        shutil.rmtree(nm, ignore_errors=True)
    # Tier 1: O(1) adopt a matching idle cached node_modules from deps/frontend-spare via same-volume rename.
    spare_dir = root / "deps" / "frontend-spare"
    spare_nm = spare_dir / "node_modules"
    spare_lock = spare_dir / "lock.sha256"
    spare_deps = spare_dir / "deps.sha256"
    if ((spare_nm / binary).is_file()
            and (_read_stamp(spare_lock) == lock_hash or _read_stamp(spare_deps) == deps_hash)):
        with suppress(OSError):
            spare_nm.rename(nm)
            if next_bin.is_file():
                return _finalize()
    # Tier 2: fast local copy from an active sibling snapshot or matching checkout BEFORE slow npm ci.
    def _try_copy(cand_nm):
        try:
            _unlink_junction_or_symlink(nm)
            if nm.exists():
                shutil.rmtree(nm, ignore_errors=True)
            _copy_checkout_node_modules(cand_nm, nm, binary)
            if next_bin.is_file():
                return _finalize()
        except (OSError, subprocess.SubprocessError):
            with suppress(OSError):
                _unlink_junction_or_symlink(nm)
                if nm.exists():
                    shutil.rmtree(nm, ignore_errors=True)
        return None

    for cand_nm in _peer_snapshot_node_modules(root, snapshot, lock_hash, deps_hash, binary):
        copied = _try_copy(cand_nm)
        if copied is not None:
            return copied
    for checkout in _candidate_checkouts(repo):
        cand_nm = checkout / layout["frontend"] / "node_modules"
        if (cand_nm.is_symlink() or getattr(cand_nm, "is_junction", lambda: False)()
                or not (cand_nm / binary).is_file()):
            continue
        if (_sha256_files(_frontend_lock_files(checkout)) == lock_hash
                or _sha256_files(_frontend_deps_files(checkout)) == deps_hash):
            copied = _try_copy(cand_nm)
            if copied is not None:
                return copied
    # Tier 3: install from the configured lock when no local modules match.
    env = _clean_tool_env()
    res = subprocess.run(
        qa_setup.frontend_install(argv, _npm_command),
        cwd=fe,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        creationflags=_no_window_flags(),
    )
    if res.returncode == 0 and next_bin.is_file():
        return _finalize()
    raise ValueError("Unable to prepare frontend node_modules for local server")


def _prepare_snapshot(root, repo, sha):
    snaps = root / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    dest = snaps / sha
    marker = dest / ".mtw-snapshot-ready"
    fixture = root.name == MOBILE_FIXTURE_ROOT
    if (marker.is_file() and marker.read_text(encoding="ascii").strip() == sha
            and (dest / ".deploy-info").is_file()
            and (fixture or (dest / project.layout(dest)["backend"] / ".env").is_file())):
        return dest
    if not (repo / ".git").exists() and not (repo / "HEAD").is_file():
        raise ValueError("Missing Git repository for local QA")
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
                if (path.is_absolute() or ".." in path.parts or path.name.startswith(".env")
                        or (entry.external_attr >> 16) & 0o170000 == 0o120000):
                    raise ValueError("Unsafe snapshot archive entry")
            zf.extractall(tmp)
        archive.unlink()
        deploy_path = tmp / policy.DEPLOY
        deployment = policy.deployment(project.read(tmp, policy.DEPLOY) if deploy_path.exists() else None)
        (tmp / ".deploy-info").write_text(f"branch={deployment['target']}\ncommit={sha}\n", encoding="ascii")
        layout = project.layout(tmp)
        project.server(tmp)
        project.snapshot_resources(tmp)
        env_source = None if fixture else _locate_backend_env(repo, layout["backend"])
        env_dest = tmp / layout["backend"] / ".env"
        if env_source is not None:
            shutil.copyfile(env_source, env_dest)
            with suppress(OSError):
                os.chmod(env_dest, 0o600)
        (tmp / ".mtw-snapshot-ready").write_text(sha, encoding="ascii")
        if dest.exists():
            _remove_snapshot(str(dest), root)
        tmp.rename(dest)
        return dest
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def _run_frontend_predev(snapshot):
    frontend = snapshot / project.layout(snapshot)["frontend"]
    env = _clean_tool_env()
    for argv, timeout in qa_setup.commands(snapshot, "frontend-assets", "assets", limit=8):
        subprocess.run(
            argv, cwd=frontend, env=env, check=True, timeout=timeout,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=_no_window_flags(),
        )
    stale_cache = frontend / project.snapshot_resources(snapshot)["frontend_cache"]
    if stale_cache.exists():
        if stale_cache.resolve() != stale_cache or stale_cache.is_symlink():
            raise ValueError("Unsafe frontend cache")
        shutil.rmtree(stale_cache, ignore_errors=True)


def _start_supervisor(root, sha, snapshot, python_exe, frontend_port, backend_port):
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    sup_log = logs / f"supervisor-{sha[:12]}.log"
    cmd = [
        sys.executable,
        str(_SCRIPT_PATH),
        "_supervise",
        "--root", str(root),
        "--sha", sha,
        "--snapshot", str(snapshot),
        "--python", str(python_exe),
        "--frontend-port", str(frontend_port),
        "--backend-port", str(backend_port),
    ]
    with sup_log.open("ab") as log_file:
        kwargs = dict(
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            creationflags=_detached_flags(breakaway=True),
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )
        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except PermissionError as exc:
            # Nested Windows Job Objects without BREAKAWAY_OK reject CREATE_BREAKAWAY_FROM_JOB (ERROR_ACCESS_DENIED=5).
            if os.name != "nt" or getattr(exc, "winerror", None) not in (5, None):
                raise
            kwargs["creationflags"] = _detached_flags(breakaway=False)
            proc = subprocess.Popen(cmd, **kwargs)
    return proc.pid


def _wait_for_ready(supervisor_pid, sha, frontend_port, backend_port, spec, *, timeout=STARTUP_TIMEOUT_SECONDS):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(supervisor_pid):
            raise RuntimeError("Local DokiWorlds server supervisor exited before readiness")
        if _health_ok(backend_port, timeout=2, path=spec["health"]) and _health_ok(frontend_port, timeout=2, path=spec["health"]):
            if probe_deploy_info(frontend_port, sha, timeout=3, path=spec["deploy"]) is not None:
                if _page_ok(frontend_port, "/", timeout=30):
                    return
        time.sleep(0.5)
    raise RuntimeError("Local DokiWorlds server timed out waiting for readiness")


class _LeasedProbeError(RuntimeError):
    """A live supervisor still has clients, but its HTTP probe failed."""


def ensure(repo, sha, *, holder_pid=None, lease_seconds=DEFAULT_LEASE_SECONDS, root_override=None,
           sandbox_reload_lease=False):
    # The sandbox lease is released after DELETE and token revocation. Its
    # ordinary TTL bounds retention if the QA process disappears during cleanup.
    if sandbox_reload_lease:
        if holder_pid is not None or lease_seconds != DEFAULT_LEASE_SECONDS or root_override is not None:
            raise ValueError("Sandbox reload requires the default managed lease")
    elif holder_pid is None:
        holder_pid = os.getpid()
    try:
        return _ensure_once(repo, sha, holder_pid, lease_seconds, root_override)
    except _LeasedProbeError:
        # A busy backend can miss a probe while streaming. Let holders release
        # their leases and the supervisor update its state during the retry.
        time.sleep(0.5)
        return _ensure_once(repo, sha, holder_pid, lease_seconds, root_override)


def _ensure_once(repo, sha, holder_pid, lease_seconds, root_override):
    repo = Path(repo).resolve(strict=True)
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ValueError("Invalid target SHA")
    holder = None if holder_pid is None else int(holder_pid)
    holder_birth = _pid_create_time(holder)
    root = server_root(root_override)
    with _prepare_lock(root):
        dead_existing = None
        reused_payload = None
        with _state_lock(root):
            now = time.time()
            state = _prune_state_locked(root, _load_state(root), now=now)
            instances = state["instances"]
            existing = instances.get(sha)
            if existing and _instance_alive(existing, sha):
                lease_id = uuid.uuid4().hex
                lease_row = {
                    "holder_pid": holder,
                    "acquired_at": now,
                    "expires_at": now + max(60, int(lease_seconds)),
                }
                if holder_birth is not None:
                    lease_row["holder_birth"] = holder_birth
                existing.setdefault("leases", {})[lease_id] = lease_row
                existing["last_used_at"] = now
                state["latest_sha"] = sha
                if existing.get("backend_venv"):
                    state["latest_backend_venv"] = existing["backend_venv"]
                _save_state(root, state)
                reused_payload = dict(
                    sha=sha,
                    origin=f"http://{HOST}:{existing['frontend_port']}",
                    host=HOST,
                    frontend_port=existing["frontend_port"],
                    deploy_path=existing.get("deploy", "/api/deploy-info"),
                    backend_port=existing["backend_port"],
                    backend_url=f"http://{HOST}:{existing['backend_port']}",
                    backend_python=existing.get("python_exe"),
                    frontend_package=existing.get("frontend_package") or str(root / "snapshots" / sha / project.LEGACY["frontend"] / project.LEGACY["frontend_manifest"]),
                    lease_id=lease_id,
                    reused=True,
                )
            else:
                mutated = False
                if existing:
                    # _prune_state_locked has already discarded dead supervisors
                    # and expired holders. Never evict a live stream on HTTP alone.
                    if existing.get("leases"):
                        raise _LeasedProbeError("Shared server is busy or unavailable; active leases preserved")
                    dead_existing = instances.pop(sha)
                    mutated = True

                # Evict oldest idle instances if at capacity.
                while len(instances) >= MAX_INSTANCES:
                    idle_shas = [s for s, row in instances.items() if not _active_leases(row, now)]
                    if not idle_shas:
                        break
                    victim = min(idle_shas, key=lambda s: float(instances[s].get("last_used_at") or 0))
                    state.setdefault("pending_evictions", []).append(instances.pop(victim))
                    mutated = True

                if mutated:
                    if state.get("latest_sha") not in instances:
                        state["latest_sha"] = max(
                            instances, key=lambda s: float(instances[s].get("last_used_at") or 0), default=None
                        )
                    _save_state(root, state)

        if reused_payload is not None:
            _drain_pending_evictions(root, exclude_shas={sha})
            return reused_payload

        if dead_existing:
            _stop_instance(dead_existing, root)
        # Drain expired/idle snapshots BEFORE _ensure_frontend_modules so node_modules is salvaged into frontend-spare.
        _drain_pending_evictions(root, exclude_shas={sha})

        snapshot = _prepare_snapshot(root, repo, sha)
        try:
            spec = project.server(snapshot)
            layout = project.layout(snapshot)
            python_exe = _ensure_backend_venv(root, snapshot, repo)
            _ensure_frontend_modules(root, snapshot, repo)
            _run_frontend_predev(snapshot)
            with _state_lock(root):
                cur_instances = (_load_state(root).get("instances") or {})
                reserved_ports = set()
                for row in cur_instances.values():
                    if isinstance(row, dict):
                        reserved_ports.add(row.get("frontend_port"))
                        reserved_ports.add(row.get("backend_port"))
                prefix = "mobile_" if root.name == MOBILE_FIXTURE_ROOT else ""
                frontend_ports = spec[prefix + "frontend_ports"]
                backend_ports = spec[prefix + "backend_ports"]
                frontend_port = _select_port(frontend_ports, reserved_ports)
                backend_port = _select_port(backend_ports, reserved_ports | {frontend_port})
            sup_pid = _start_supervisor(root, sha, snapshot, python_exe, frontend_port, backend_port)
        except BaseException:
            _remove_snapshot(str(snapshot), root)
            raise

        sup_birth = _pid_create_time(sup_pid)
        lease_id = uuid.uuid4().hex
        venv_name = _venv_name_for_python(root, python_exe)
        with _state_lock(root):
            now = time.time()
            state = _load_state(root)
            instances = state.setdefault("instances", {})
            lease_row = {
                "holder_pid": holder,
                "acquired_at": now,
                "expires_at": now + max(60, int(lease_seconds)),
            }
            if holder_birth is not None:
                lease_row["holder_birth"] = holder_birth
            record = {
                "sha": sha,
                "supervisor_pid": sup_pid,
                "health": spec["health"], "deploy": spec["deploy"],
                "frontend_package": str(snapshot / layout["frontend"] / layout["frontend_manifest"]),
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
            if venv_name:
                record["backend_venv"] = venv_name
                state["latest_backend_venv"] = venv_name
            instances[sha] = record
            state["latest_sha"] = sha
            _save_state(root, state)
        _prune_backend_venvs(root, state)

        try:
            _wait_for_ready(sup_pid, sha, frontend_port, backend_port, spec)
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
                            err_instances, key=lambda s: float(err_instances[s].get("last_used_at") or 0), default=None
                        )
                    _save_state(root, err_state)
            _prune_backend_venvs(root, err_state)
            raise
        return dict(
            sha=sha,
            origin=f"http://{HOST}:{frontend_port}",
            deploy_path=spec["deploy"],
            host=HOST,
            frontend_port=frontend_port,
            backend_port=backend_port,
            backend_url=f"http://{HOST}:{backend_port}",
            backend_python=str(python_exe),
            frontend_package=str(snapshot / layout["frontend"] / layout["frontend_manifest"]),
            lease_id=lease_id,
            reused=False,
        )


def release(lease_id, *, root_override=None, qa_reads=None):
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
                if qa_reads and root_override is None:
                    # Optional diagnostics must never prevent releasing a lease.
                    with suppress(OSError, KeyError, TypeError, ValueError):
                        import qa_read_health
                        record = json.loads(qa_reads)
                        qa_read_health.collect(root, record["run"], inst["sha"], record["counts"])
                del leases[lease_id]
                inst["last_used_at"] = now
                removed = True
        if removed:
            _save_state(root, state)
    with _try_prepare_lock(root) as acquired:
        if acquired:
            _drain_pending_evictions(root)
    return removed


def stop(sha=None, *, root_override=None):
    root = server_root(root_override)
    with _prepare_lock(root):
        with _state_lock(root):
            state = _load_state(root)
            instances = state.get("instances") or {}
            targets = [sha] if sha else list(instances)
            stopped = []
            for key in targets:
                inst = instances.pop(key, None)
                if inst:
                    state.setdefault("pending_evictions", []).append(inst)
                    stopped.append(key)
            if state.get("latest_sha") in stopped:
                state["latest_sha"] = max(
                    instances, key=lambda s: float(instances[s].get("last_used_at") or 0), default=None
                )
            _save_state(root, state)
        _drain_pending_evictions(root)
        return stopped


def status(*, root_override=None):
    root = server_root(root_override)
    with _state_lock(root):
        now = time.time()
        state = _prune_state_locked(root, _load_state(root), now=now)
        summary = {}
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


def _mobile_fixture_backend(root, snapshot, sha, env):
    """Seed an isolated catalog and bind the real backend to it for this start."""
    if not SHA_RE.fullmatch(sha) or snapshot != root / "snapshots" / sha:
        raise ValueError("Mobile fixture requires its managed SHA snapshot")
    if any(os.path.lexists(snapshot / project.layout(snapshot)["backend"] / name) for name in (".env", ".env.local")):
        raise ValueError("Mobile fixture snapshot must be credential-free")
    # A fresh child per start avoids overwriting partial or previous fixtures.
    # The existing snapshot eviction also removes this catalog and SQLite DB.
    fixture = Path(tempfile.mkdtemp(prefix="synthetic-mobile-", dir=snapshot))
    catalog = fixture / "mobile-home"
    work = "mtw-synthetic-mobile-language"
    version = "1.0.0"
    release = catalog / work / version
    release.mkdir(parents=True)
    script = b'document.title = "MTW synthetic mobile fixture";'
    files = {
        "index.html": b'<!doctype html><title>MTW synthetic mobile fixture</title><script>'
                      + script + b'</script>',
        "cover.svg": b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>',
    }
    for name, data in files.items():
        (release / name).write_bytes(data)
    script_hash = base64.b64encode(hashlib.sha256(script).digest()).decode("ascii")
    manifest = dict(
        id=work, version=version, visibility="internal", packageType="world",
        schemaVersion=3, surfaces=["mobile-home"], save="none", entry="index.html",
        cover="cover.svg", scripts=["sha256-" + script_hash],
        locales={"en": {"name": "MTW synthetic mobile fixture",
                        "description": "Disposable local mobile feed language fixture."}},
        files={name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
    )
    (release / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (catalog / "catalog.json").write_text(
        json.dumps({work: dict(active=version, latest=version, save="none")}), encoding="utf-8",
    )
    backend_env = dict(
        env, APP_ENV="dev", BRANCH="dev", DOKI_DEPLOYED_SERVICE="0",
        DATABASE_URL=f"sqlite:///{(fixture / 'game.db').as_posix()}",
        MTW_SYNTHETIC_MOBILE_CATALOG=str(catalog),
    )
    # Use the same ROOT seam as backend/tests/test_mobile_works.py in this
    # disposable process. The router, catalog parser and DB stay real.
    launch = (
        "import os, runpy; from pathlib import Path; "
        "from app.ops import mobile_works; "
        "mobile_works.ROOT = Path(os.environ['MTW_SYNTHETIC_MOBILE_CATALOG']); "
        "runpy.run_module('uvicorn', run_name='__main__', alter_sys=True)"
    )
    return ["-c", launch], backend_env


def _supervise(root, sha, snapshot, python_exe, frontend_port, backend_port):
    root = Path(root).resolve()
    snapshot = Path(snapshot).resolve()
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    backend_url = f"http://{HOST}:{backend_port}"
    env = _clean_tool_env()
    spec = project.server(snapshot)
    layout = project.layout(snapshot)
    env.update(spec["environment"], BACKEND_URL=backend_url)
    backend_entry = project.command(spec["backend"], backend_port)
    backend_env = dict(env, **spec["backend_environment"])
    if root.name == MOBILE_FIXTURE_ROOT:
        if backend_entry[:2] != ["-m", "uvicorn"]:
            raise ValueError("Mobile synthetic fixture requires its reviewed ASGI adapter")
        env.pop("AUTH_LOCAL_CODE_ECHO", None)
        prefix, backend_env = _mobile_fixture_backend(root, snapshot, sha, env)
        backend_entry = prefix + backend_entry[2:]
    backend_log = (logs / f"backend-{sha[:12]}.log").open("ab")
    frontend_log = (logs / f"frontend-{sha[:12]}.log").open("ab")
    backend = None
    frontend = None
    stop_event = threading.Event()

    def handle_signal(*_args):
        stop_event.set()

    with suppress(ValueError, OSError):
        signal.signal(signal.SIGTERM, handle_signal)
    with suppress(ValueError, OSError):
        signal.signal(signal.SIGINT, handle_signal)

    try:
        backend = subprocess.Popen(
            [str(python_exe), *backend_entry],
            cwd=str(snapshot / layout["backend"]),
            env=backend_env,
            stdin=subprocess.DEVNULL,
            stdout=backend_log,
            stderr=backend_log,
            creationflags=_no_window_flags(),
            start_new_session=(os.name != "nt"),
        )
        # Record supervisor & backend PID immediately before waiting on readiness.
        sup_pid = os.getpid()
        sup_birth = _pid_create_time(sup_pid)
        backend_birth = _pid_create_time(backend.pid)
        pid_payload = {
            "supervisor_pid": sup_pid,
            "backend_pid": backend.pid,
        }
        if sup_birth is not None:
            pid_payload["supervisor_birth"] = sup_birth
        if backend_birth is not None:
            pid_payload["backend_birth"] = backend_birth
        with suppress(OSError):
            save(_pid_file(root, sha), pid_payload)
        # Wait briefly for backend before launching Next.js.
        backend_ready = False
        deadline = time.monotonic() + 120
        while not stop_event.is_set() and time.monotonic() < deadline:
            if backend.poll() is not None:
                return 1
            if _health_ok(backend_port, timeout=2, path=spec["health"]):
                backend_ready = True
                break
            stop_event.wait(0.4)
        if stop_event.is_set() or not backend_ready or backend.poll() is not None:
            return 1

        frontend = subprocess.Popen(
            project.command(spec["frontend"], frontend_port),
            cwd=str(snapshot / layout["frontend"]),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=frontend_log,
            stderr=frontend_log,
            creationflags=_no_window_flags(),
            start_new_session=(os.name != "nt"),
        )

        # Update child PIDs once frontend starts.
        pid_payload["frontend_pid"] = frontend.pid
        frontend_birth = _pid_create_time(frontend.pid)
        if frontend_birth is not None:
            pid_payload["frontend_birth"] = frontend_birth
        with suppress(OSError):
            save(_pid_file(root, sha), pid_payload)

        seen_registered = False
        loop_started = time.monotonic()
        while not stop_event.is_set():
            backend_exit = backend.poll()
            frontend_exit = frontend.poll()
            if backend_exit is not None or frontend_exit is not None:
                print(f"Local server child exited: backend={backend_exit}, frontend={frontend_exit}", flush=True)
                return 1
            state = None
            with suppress(TimeoutError, OSError):
                with _state_lock(root, timeout_seconds=5.0):
                    current = _read_state_checked(root)
                    if current is not None:
                        # Decide and persist idle eviction under the same lock as acquisition.
                        # Otherwise ensure() can reuse the instance after the idle decision.
                        now = time.time()
                        inst = current["instances"].get(sha)
                        if isinstance(inst, dict) and inst.get("supervisor_pid") == os.getpid():
                            active = _active_leases(inst, now)
                            if _idle_expired(inst, active, now, latest=current.get("latest_sha") == sha):
                                _prune_state_locked(root, current, now=now, target_sha=sha)
                                print("Local server idle eviction committed", flush=True)
                                return 0
                        state = current
            if state is None:
                stop_event.wait(10)
                continue
            inst = state.get("instances", {}).get(sha)
            if not isinstance(inst, dict) or inst.get("supervisor_pid") != os.getpid():
                if not seen_registered and (time.monotonic() - loop_started) < 30:
                    stop_event.wait(1)
                    continue
                print("Local server instance no longer registered", flush=True)
                return 0
            seen_registered = True
            stop_event.wait(10)
        print("Local server supervisor received a stop signal", flush=True)
        return 0
    finally:
        for proc in (frontend, backend):
            if proc and proc.poll() is None:
                _terminate_pid_tree(proc.pid)
            if proc and hasattr(proc, "wait"):
                with suppress(Exception):
                    proc.wait(timeout=1)
        with suppress(OSError):
            _pid_file(root, sha).unlink()
        backend_log.close()
        frontend_log.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    endpoint = sub.add_parser("deployment")
    endpoint.add_argument("--repo", required=True, type=Path)
    endpoint.add_argument("--sha", required=True)
    p_ensure = sub.add_parser("ensure")
    p_ensure.add_argument("--repo", required=True, type=Path)
    p_ensure.add_argument("--sha", required=True)
    holder_mode = p_ensure.add_mutually_exclusive_group()
    holder_mode.add_argument("--holder-pid", type=int, default=None)
    holder_mode.add_argument("--sandbox-reload-lease", action="store_true")
    p_ensure.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    p_ensure.add_argument("--root", type=Path, default=None)

    p_release = sub.add_parser("release")
    p_release.add_argument("--lease", required=True)
    p_release.add_argument("--qa-reads")
    p_diag = sub.add_parser("diagnose")
    p_diag.add_argument("--sha", required=True)
    p_diag.add_argument("--home-discovery", action="store_true",
                        help="Time public zh-TW requests on the existing local instance")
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

    for command in (p_ensure, p_release, p_stop, p_status):
        command.add_argument("--mobile-feed-fixture", action="store_true")

    args = parser.parse_args(argv)
    try:
        if getattr(args, "mobile_feed_fixture", False):
            if args.root is not None or getattr(args, "sandbox_reload_lease", False):
                raise ValueError("Mobile fixture requires its own managed server root")
            args.root = server_root() / MOBILE_FIXTURE_ROOT
        if args.cmd == "ensure":
            result = ensure(
                args.repo, args.sha, holder_pid=args.holder_pid,
                lease_seconds=args.lease_seconds, root_override=args.root,
                sandbox_reload_lease=args.sandbox_reload_lease,
            )
            try:
                if (args.repo / ".git").exists():
                    result["settings"] = project.browser_settings(args.repo, args.sha)
                print(json.dumps(result))
            except BaseException:
                if result.get("lease_id"):
                    release(result["lease_id"], root_override=args.root)
                raise
            return 0
        if args.cmd == "deployment":
            from testbot_deploy import DOKI
            from general_delivery import github
            from setup_workflow import repository_id
            if repository_id(args.repo) != DOKI or not SHA_RE.fullmatch(args.sha):
                raise ValueError("Incorrect QA deployment target")
            settings = project.browser_settings(args.repo, args.sha, remote=lambda path: github({"repository": DOKI}, path))
            print(json.dumps(settings))
            return 0
        if args.cmd == "diagnose":
            if args.home_discovery:
                print(json.dumps(diagnose_home_discovery(server_root(), args.sha)))
                return 0
            import qa_read_health
            print(json.dumps(qa_read_health.log_counts(server_root(), args.sha)))
            return 0
        if args.cmd == "release":
            print(json.dumps({"released": release(args.lease, root_override=args.root, qa_reads=args.qa_reads)}))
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
