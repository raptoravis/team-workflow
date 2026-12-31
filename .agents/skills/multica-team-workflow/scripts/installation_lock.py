"""Exclusive OS lock for one installation's administrative writes."""

import errno
import hashlib
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def lock_root():
    # Outside the target cache so cleanup can delete its state directory on Windows,
    # and inside a user-private directory rather than shared world-writable /tmp.
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        # Use a single consistent per-user directory across interactive shells and cron/systemd daemons.
        base = Path.home() / ".cache"
    try:
        base.mkdir(parents=True, exist_ok=True)
        root = base / "mtw-management-locks"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        suffix = str(os.getuid()) if hasattr(os, "getuid") else "user"
        root = Path(tempfile.gettempdir()) / f"mtw-management-locks-{suffix}"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        raise ValueError("Redirected installation management lock directory")
    if hasattr(os, "geteuid"):
        info = root.lstat()
        if info.st_uid != os.geteuid():
            raise ValueError("Untrusted installation management lock directory owner")
        if info.st_mode & 0o077:
            os.chmod(root, 0o700)
    return root


def _acquire(stream, wait):
    deadline = time.monotonic() + (120 if wait else 0)
    delay = 1
    while True:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or error.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 8)


@contextmanager
def installation_lock(home, purpose="installation update", *, wait_for_release=False):
    home = Path(home).resolve()
    root = lock_root()
    identity = hashlib.sha256(os.path.normcase(str(home)).encode()).hexdigest()
    path = root / (identity + ".lock")
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("Redirected installation management lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        if error.errno == getattr(errno, "ELOOP", None):
            raise ValueError("Redirected installation management lock") from error
        raise
    stream = os.fdopen(fd, "r+b")
    acquired = False
    try:
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Redirected installation management lock")
        if not os.fstat(stream.fileno()).st_size:
            stream.write(b" ")
            stream.flush()
        try:
            _acquire(stream, wait_for_release)
            acquired = True
        except OSError as error:
            raise ValueError(f"Another administrator operation owns this installation: {path}. Wait for it to finish; do not retry apply concurrently.") from error
        if wait_for_release and (path.resolve() != path or not os.path.samestat(path.stat(), os.fstat(stream.fileno()))):
            raise ValueError("Installation management lock changed while waiting")
        stream.seek(1)
        stream.truncate()
        stream.write(json.dumps(dict(pid=os.getpid(), purpose=purpose)).encode())
        stream.flush()
        yield
    finally:
        if acquired:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()
