"""External user-private installation & pass locks plus atomic .recheck markers for OTW."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator

from state_store import _pid_is_alive

_HELD_LOCKS = threading.local()
RECHECK_SKEW_SECONDS = 1.0


def _held_counts() -> dict[str, int]:
    counts = getattr(_HELD_LOCKS, "counts", None)
    if counts is None:
        counts = {}
        _HELD_LOCKS.counts = counts
    return counts


def _is_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junc = getattr(path, "is_junction", None)
        if callable(is_junc) and is_junc():
            return True
    except OSError:
        return False
    return False


def lock_root() -> Path:
    """Return a user-private lock directory outside target state_dir caches."""
    override = (os.environ.get("OTW_LOCK_ROOT") or "").strip()
    if override:
        base = Path(override).expanduser()
    elif os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        base = (Path(local_app) if local_app else (Path.home() / "AppData" / "Local")) / "orca-team-workflow" / "locks"
    else:
        xdg = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
        if xdg and Path(xdg).is_dir() and not _is_reparse(Path(xdg)):
            base = Path(xdg) / "orca-team-workflow" / "locks"
        else:
            cache_home = (os.environ.get("XDG_CACHE_HOME") or "").strip()
            root_cache = Path(cache_home) if cache_home else (Path.home() / ".cache")
            base = root_cache / "orca-team-workflow" / "locks"

    base.mkdir(parents=True, mode=0o700, exist_ok=True)
    if _is_reparse(base):
        raise ValueError(f"Redirected installation lock root: {base}")
    if os.name != "nt":
        info = base.lstat()
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            raise ValueError(f"Untrusted lock root owner: {base}")
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.chmod(base, 0o700)
    return base.resolve()


def _lock_identity(target: Path) -> str:
    resolved = str(Path(target).expanduser().resolve())
    norm = os.path.normcase(resolved)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _reclaim_stale_external_lock(lock_path: Path, *, stale_seconds: float = 300.0) -> bool:
    try:
        st = lock_path.stat()
    except OSError:
        return False
    age = time.time() - st.st_mtime
    if age < 0.25:
        return False
    owner_pid: int | None = None
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        if raw:
            doc = json.loads(raw)
            if isinstance(doc, dict) and isinstance(doc.get("pid"), int):
                owner_pid = doc["pid"]
    except (OSError, json.JSONDecodeError):
        owner_pid = None

    if owner_pid is not None:
        if _pid_is_alive(owner_pid):
            return False
    elif age <= stale_seconds:
        return False

    tomb = lock_path.with_name(f"{lock_path.name}.stale.{os.getpid()}.{time.monotonic_ns()}")
    try:
        os.replace(lock_path, tomb)
    except OSError:
        return False
    try:
        tomb.unlink(missing_ok=True)
    except OSError:
        pass
    return True


@contextlib.contextmanager
def installation_lock(
    target: Path,
    purpose: str = "installation update",
    *,
    timeout_seconds: float = 30.0,
    non_blocking: bool = False,
) -> Iterator[Path]:
    """Acquire a re-entrant exclusive lock stored outside the target cache directory."""
    root = lock_root()
    ident = _lock_identity(Path(target))
    lock_path = root / f"{ident}.lock"
    if _is_reparse(lock_path):
        raise ValueError("Redirected installation management lock")

    held = _held_counts()
    key = str(lock_path).casefold() if os.name == "nt" else str(lock_path)
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield lock_path
        finally:
            held[key] -= 1
            if held[key] <= 0:
                held.pop(key, None)
        return

    deadline = time.monotonic() + (0.0 if non_blocking else max(0.5, timeout_seconds))
    fd: int | None = None
    while True:
        try:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(lock_path), flags, 0o600)
            payload = json.dumps({"pid": os.getpid(), "purpose": purpose, "acquired_at": time.time()}).encode("utf-8")
            os.write(fd, payload)
            os.close(fd)
            fd = None
            break
        except FileExistsError as exc:
            if _reclaim_stale_external_lock(lock_path):
                continue
            if non_blocking or time.monotonic() >= deadline:
                raise TimeoutError(f"Another OTW operation holds the lock for {purpose}: {target}") from exc
            time.sleep(0.05)
        except Exception:
            if fd is not None:
                os.close(fd)
            raise

    held[key] = 1
    try:
        yield lock_path
    finally:
        held.pop(key, None)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def recheck_marker_path(home: Path, lane: str = "dispatch") -> Path:
    target = Path(home).expanduser().resolve() / f"{lane}-pass"
    path = lock_root() / f"{_lock_identity(target)}.recheck"
    if _is_reparse(path):
        raise ValueError("Redirected dispatch recheck marker")
    return path


def request_recheck(
    home: Path | None,
    *,
    lane: str = "dispatch",
    now_ts: float | None = None,
    issue_number: int | None = None,
    ticket: str | None = None,
) -> bool:
    """Atomically record that a worker completed while a dispatch pass was already running."""
    if home is None:
        return False
    try:
        path = recheck_marker_path(home, lane)
        wall = time.time()
        payload = json.dumps(
            {
                "at": float(now_ts if now_ts is not None else wall),
                "wall": wall,
                "issue": issue_number,
                "ticket": ticket,
            },
            separators=(",", ":"),
        )
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as fh:
            tmp = Path(fh.name)
            fh.write(payload)
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except (OSError, ValueError):
        return False


def consume_recheck(
    home: Path | None,
    *,
    since_ts: float,
    since_wall: float,
    lane: str = "dispatch",
) -> bool:
    """Consume a fresh .recheck marker written at or after the start of the current pass."""
    if home is None:
        return False
    try:
        path = recheck_marker_path(home, lane)
        if not path.is_file():
            return False
        raw = json.loads(path.read_text(encoding="utf-8"))
        path.unlink(missing_ok=True)
        if not isinstance(raw, dict):
            return False
        at = raw.get("at")
        wall = raw.get("wall")
        fresh_clock = isinstance(at, (int, float)) and at >= since_ts - RECHECK_SKEW_SECONDS
        fresh_wall = isinstance(wall, (int, float)) and wall >= since_wall - RECHECK_SKEW_SECONDS
        return bool(fresh_clock or fresh_wall)
    except (OSError, ValueError, TypeError):
        return False
