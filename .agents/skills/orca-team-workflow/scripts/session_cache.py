"""Thread-safe per-run read cache with single-flight deduplication, write invalidation, and parallel executors."""

from __future__ import annotations

import copy
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import Any, Callable, Iterator

_api_session: ContextVar[ApiSession | None] = ContextVar("otw_api_session", default=None)


class ApiSession:
    """Per-run in-memory read cache shared safely across worker threads in the same context."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.cache: dict[Any, Any] = {}
        self.key_namespaces: dict[Any, str] = {}
        self.inflight: dict[Any, dict[str, Any]] = {}
        self.versions: defaultdict[str, int] = defaultdict(int)
        self.git_fetched: dict[tuple[str, str], str] = {}
        self.common_dir: dict[str, Path] = {}
        self.worktrees: dict[str, dict[Path, dict[str, str]]] = {}
        self.catalog_summaries: dict[Any, dict[str, Any]] = {}

    def cached_call(
        self,
        namespace: str,
        key: Any,
        invoke: Callable[[], Any],
        *,
        hydrate: Callable[[dict[Any, Any], dict[Any, str], Any], None] | None = None,
    ) -> Any:
        """Return cached value or collapse concurrent identical reads into a single invocation."""
        while True:
            leader = False
            with self.lock:
                if key in self.cache:
                    return copy.deepcopy(self.cache[key])
                entry = self.inflight.get(key)
                if entry is None:
                    entry = {
                        "event": threading.Event(),
                        "value": None,
                        "error": None,
                        "ver": self.versions[namespace],
                    }
                    self.inflight[key] = entry
                    leader = True
            if not leader:
                entry["event"].wait()
                if entry["error"] is not None:
                    raise entry["error"]
                # If a concurrent mutation invalidated during flight, retry fresh.
                with self.lock:
                    if key in self.cache:
                        return copy.deepcopy(self.cache[key])
                continue
            try:
                data = invoke()
                with self.lock:
                    if self.versions[namespace] == entry["ver"]:
                        self.cache[key] = copy.deepcopy(data)
                        self.key_namespaces[key] = namespace
                        if hydrate is not None:
                            hydrate(self.cache, self.key_namespaces, data)
                entry["value"] = data
                return copy.deepcopy(data)
            except BaseException as exc:
                entry["error"] = exc
                raise
            finally:
                with self.lock:
                    if self.inflight.get(key) is entry:
                        self.inflight.pop(key, None)
                entry["event"].set()

    def invalidate(
        self,
        *namespaces: str,
        predicate: Callable[[Any], bool] | None = None,
    ) -> None:
        """Bump namespace versions and evict matching cached entries."""
        ns_set = set(namespaces)
        with self.lock:
            for ns in ns_set:
                self.versions[ns] += 1
            for k in list(self.cache):
                if self.key_namespaces.get(k) not in ns_set:
                    continue
                if predicate is None or predicate(k):
                    self.cache.pop(k, None)
                    self.key_namespaces.pop(k, None)

    def invalidate_prefix(self, prefix: str) -> None:
        """Evict all cached entries whose namespace starts with prefix."""
        with self.lock:
            affected = {ns for ns in set(self.versions) | set(self.key_namespaces.values()) if ns.startswith(prefix)}
            for ns in affected:
                self.versions[ns] += 1
            for k in list(self.cache):
                ns = self.key_namespaces.get(k, "")
                if ns.startswith(prefix):
                    self.cache.pop(k, None)
                    self.key_namespaces.pop(k, None)


def current_session() -> ApiSession | None:
    return _api_session.get()


@contextmanager
def api_session() -> Iterator[ApiSession]:
    existing = _api_session.get()
    if existing is not None:
        yield existing
        return
    session = ApiSession()
    token = _api_session.set(session)
    try:
        yield session
    finally:
        _api_session.reset(token)


def parallel_calls(jobs: dict[Any, Callable[[], Any]], *, max_workers: int = 8) -> dict[Any, Any]:
    """Run independent tasks concurrently with isolated ContextVar copies."""
    if not jobs:
        return {}
    if len(jobs) < 2:
        return {key: copy_context().run(job) for key, job in jobs.items()}
    pool = ThreadPoolExecutor(max_workers=min(len(jobs), max_workers))
    try:
        pending = {key: pool.submit(copy_context().run, job) for key, job in jobs.items()}
        return {key: future.result() for key, future in pending.items()}
    finally:
        pool.shutdown(wait=True)


def parallel_reads(jobs: dict[Any, Callable[[], Any]], *, max_workers: int = 8) -> dict[Any, Any]:
    """One independent context per read. Never schedule writes on this executor."""
    return parallel_calls(jobs, max_workers=max_workers)
