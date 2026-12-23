"""Atomic state storage, symlink/redirect protection, file locking, and immutable release snapshots."""

from __future__ import annotations

import ast
import builtins
import contextlib
import hashlib
import json
import os
import py_compile
import shutil
import subprocess
import symtable
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

SKILL_ROOT = Path(__file__).resolve().parent.parent
_THREAD_LOCKS = threading.local()
_IMPLICIT_NAMES = frozenset(dir(builtins)) | frozenset({
    "__name__", "__file__", "__doc__", "__package__", "__loader__",
    "__spec__", "__annotations__", "__builtins__", "__cached__", "__path__",
    "__all__", "__class__", "__qualname__", "__module__", "__conditional_annotations__",
    "__firstlineno__", "__static_attributes__",  # Python 3.13+ class-body implicit names.
})


def check_undefined_names(source: str, filename: str = "<string>") -> list[tuple[str, str]]:
    """Fail fast on undefined global/free names inside module, class, or function bodies."""
    tree = ast.parse(source, filename=filename, mode="exec")
    if any(isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names)
           for node in ast.walk(tree)):
        return []
    root = symtable.symtable(source, filename, "exec")
    defined = set(_IMPLICIT_NAMES)
    for sym in root.get_symbols():
        if sym.is_assigned() or sym.is_imported() or sym.is_namespace():
            defined.add(sym.get_name())

    def collect_global_assigns(tbl: symtable.SymbolTable) -> None:
        for sym in tbl.get_symbols():
            if sym.is_declared_global() and (sym.is_assigned() or sym.is_imported()):
                defined.add(sym.get_name())
        for child in tbl.get_children():
            collect_global_assigns(child)

    collect_global_assigns(root)
    missing: list[tuple[str, str]] = []

    def walk(tbl: symtable.SymbolTable) -> None:
        if tbl.get_type() == "annotation":
            return
        for sym in tbl.get_symbols():
            name = sym.get_name()
            if name in defined:
                continue
            if tbl.get_type() == "module":
                if sym.is_referenced() and not (sym.is_assigned() or sym.is_imported() or sym.is_namespace()):
                    missing.append((tbl.get_name(), name))
            elif sym.is_global() and sym.is_referenced() and not (sym.is_assigned() or sym.is_imported()):
                missing.append((tbl.get_name(), name))
        for child in tbl.get_children():
            walk(child)

    walk(root)
    return sorted(set(missing))


def _held_lock_counts() -> dict[str, int]:
    counts = getattr(_THREAD_LOCKS, "counts", None)
    if counts is None:
        counts = {}
        _THREAD_LOCKS.counts = counts
    return counts


def _pid_is_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        if callable(is_junction) and is_junction():
            return True
    except OSError:
        return False
    return False


def ensure_safe_path(path: Path, *, must_exist: bool = False) -> Path:
    """Refuse symlinks, junctions, or redirected ancestor paths while tolerating .. and Windows 8.3 short paths."""
    lexical = Path(os.path.abspath(os.path.expanduser(str(path))))
    if _is_reparse_or_symlink(lexical):
        raise ValueError(f"Refusing symlink/junction path: {lexical}")
    for parent in lexical.parents:
        if parent.exists() and _is_reparse_or_symlink(parent):
            raise ValueError(f"Refusing redirected ancestor directory: {parent}")
    if lexical.exists():
        resolved = lexical.resolve()
        if not os.path.samestat(lexical.lstat(), resolved.stat()):
            raise ValueError(f"Path resolved to a different location: {lexical}")
        return resolved
    if must_exist:
        raise FileNotFoundError(f"Required path does not exist: {lexical}")
    # Canonicalize deepest existing ancestor so Windows 8.3 short parent paths normalize cleanly.
    missing_parts: list[str] = []
    cur = lexical
    while not cur.exists() and cur != cur.parent:
        missing_parts.append(cur.name)
        cur = cur.parent
    base = cur.resolve() if cur.exists() else cur
    for part in reversed(missing_parts):
        base = base / part
    return base


def read_json(path: Path, default: Any = None) -> Any:
    safe = ensure_safe_path(path)
    if not safe.exists():
        return default
    text = safe.read_text(encoding="utf-8")
    return json.loads(text)


def write_json(path: Path, data: Any) -> Path:
    safe = ensure_safe_path(path)
    safe.parent.mkdir(parents=True, exist_ok=True)
    ensure_safe_path(safe.parent)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=safe.parent,
            prefix=safe.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=False)
            handle.write("\n")
        os.replace(tmp_path, safe)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return safe


def _try_reclaim_stale_lock(lock_path: Path, *, stale_seconds: float = 300.0) -> bool:
    """Atomically reclaim a lock file only if its owner PID is gone or corrupt/unreadable past stale_seconds."""
    try:
        stat = lock_path.stat()
    except OSError:
        return False
    age = time.time() - stat.st_mtime
    if age < 0.25:
        return False
    owner_pid: int | None = None
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        if raw:
            meta = json.loads(raw)
            if isinstance(meta, dict) and isinstance(meta.get("pid"), int):
                owner_pid = meta["pid"]
    except (OSError, json.JSONDecodeError):
        owner_pid = None

    if owner_pid is not None:
        if _pid_is_alive(owner_pid):
            return False
    elif age <= stale_seconds:
        return False

    tombstone = lock_path.with_name(f"{lock_path.name}.stale.{os.getpid()}.{time.monotonic_ns()}")
    try:
        os.replace(lock_path, tombstone)
    except OSError:
        return False
    try:
        tombstone.unlink(missing_ok=True)
    except OSError:
        pass
    return True


@contextlib.contextmanager
def state_lock(home: Path, name: str = "state.lock", timeout_seconds: float = 30.0) -> Iterator[Path]:
    """Cross-platform re-entrant exclusive lock file inside the state directory."""
    safe_home = ensure_safe_path(home)
    safe_home.mkdir(parents=True, exist_ok=True)
    lock_path = ensure_safe_path(safe_home / name)
    lock_key = str(lock_path).casefold() if os.name == "nt" else str(lock_path)
    held = _held_lock_counts()
    if held.get(lock_key, 0) > 0:
        held[lock_key] += 1
        try:
            yield lock_path
        finally:
            held[lock_key] -= 1
            if held[lock_key] <= 0:
                held.pop(lock_key, None)
        return

    deadline = time.monotonic() + max(0.5, timeout_seconds)
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            payload = json.dumps({"pid": os.getpid(), "acquired_at": time.time()}).encode("utf-8")
            os.write(fd, payload)
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if _try_reclaim_stale_lock(lock_path):
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Could not acquire lock {lock_path} within {timeout_seconds}s")
            time.sleep(0.05)
        except Exception:
            if fd is not None:
                os.close(fd)
            raise
    held[lock_key] = 1
    try:
        yield lock_path
    finally:
        held.pop(lock_key, None)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def default_runtime_state(scope: str) -> dict[str, Any]:
    return {
        "version": 1,
        "scope": scope,
        "issues": {},
        "merge_slot": None,
        "ci_patrol": {"last_checked_sha": None, "reported_runs": []},
        "heartbeats": {},
        "worker_limits": {},
        "worker_cooldowns": {},
        "protection": None,
        "paused_automations": [],
        "orchestration_run_id": None,
    }


def load_config(home: Path) -> dict[str, Any]:
    cfg = read_json(Path(home) / "config.json")
    if not isinstance(cfg, dict):
        raise FileNotFoundError(f"Installation config not found in {home}")
    return cfg


def save_config(home: Path, config: dict[str, Any]) -> Path:
    return write_json(Path(home) / "config.json", config)


def load_ledger(home: Path) -> dict[str, Any]:
    data = read_json(Path(home) / "ledger.json")
    if isinstance(data, dict):
        return data
    return {"version": 1, "labels": [], "automations": {}, "cleanup_pending": False}


def save_ledger(home: Path, ledger: dict[str, Any]) -> Path:
    return write_json(Path(home) / "ledger.json", ledger)


def load_runtime_state(home: Path, scope: str = "") -> dict[str, Any]:
    data = read_json(Path(home) / "state.json")
    if isinstance(data, dict):
        return data
    return default_runtime_state(scope)


def save_runtime_state(home: Path, state: dict[str, Any]) -> Path:
    return write_json(Path(home) / "state.json", state)


def compute_release_digest(source_root: Path = SKILL_ROOT) -> str:
    """Content-addressable digest across scripts/ and templates/."""
    hasher = hashlib.sha256()
    for folder in ("scripts", "templates"):
        base = source_root / folder
        if not base.is_dir():
            continue
        for file_path in sorted(base.rglob("*")):
            if not file_path.is_file() or "__pycache__" in file_path.parts or file_path.suffix == ".pyc":
                continue
            rel = file_path.relative_to(source_root).as_posix()
            hasher.update(rel.encode("utf-8"))
            hasher.update(b"\0")
            hasher.update(file_path.read_bytes())
            hasher.update(b"\0")
    return hasher.hexdigest()[:12]


def publish_release(home: Path, *, source_root: Path = SKILL_ROOT, apply: bool = False) -> dict[str, Any]:
    """Compile-check and atomically publish an immutable release snapshot under <home>/releases/<digest>/."""
    safe_home = ensure_safe_path(home)
    digest = compute_release_digest(source_root)
    releases_dir = safe_home / "releases"
    target = releases_dir / digest
    info = {
        "version": digest,
        "path": str(target),
        "scripts_dir": str(target / "scripts"),
        "templates_dir": str(target / "templates"),
        "already_present": target.is_dir(),
    }
    if not apply or target.is_dir():
        return info

    releases_dir.mkdir(parents=True, exist_ok=True)
    ensure_safe_path(releases_dir)
    staging = Path(tempfile.mkdtemp(prefix=f".staging-{digest}-", dir=str(releases_dir)))
    try:
        for folder in ("scripts", "templates"):
            src = source_root / folder
            if src.is_dir():
                shutil.copytree(
                    src,
                    staging / folder,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
        # Validate syntax and static name resolution of every shipped Python script before publishing.
        py_files = sorted((staging / "scripts").glob("*.py"))
        for py_file in py_files:
            py_compile.compile(str(py_file), doraise=True)
            undefined = check_undefined_names(py_file.read_text(encoding="utf-8"), py_file.name)
            if undefined:
                detail = ", ".join(f"{scope}:{ident}" for scope, ident in undefined)
                raise NameError(f"Undefined names in {py_file.name}: {detail}")
        if py_files:
            mod_names = [f.stem for f in py_files if f.stem != "__init__"]
            if mod_names:
                probe = (
                    "import importlib, sys; sys.path.insert(0, sys.argv[1]); "
                    "[importlib.import_module(m) for m in sys.argv[2:]]"
                )
                # `-I` implies `-s` (no user site), which breaks `zoneinfo` imports when tzdata is installed only in the
                # user site. Keep isolation from env vars / cwd (`-E`, neutral cwd) and bytecode (`-B`) but allow user site.
                try:
                    proc = subprocess.run(
                        [sys.executable, "-E", "-B", "-c", probe, str(staging / "scripts"), *mod_names],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                        check=False,
                        cwd=str(staging),
                    )
                except subprocess.TimeoutExpired as exc:
                    raise ImportError("Release import smoke check timed out after 30s") from exc
                if proc.returncode != 0:
                    err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
                    raise ImportError(f"Release import smoke check failed: {err}")
        os.replace(staging, target)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    info["published"] = True
    return info
