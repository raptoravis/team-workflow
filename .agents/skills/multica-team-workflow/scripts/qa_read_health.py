"""Run-local counters only. Never forward raw URLs, bodies, headers or server log lines."""

import json
import re
import time

from resources import save

COUNTERS = ("slots_failed", "slots_ok", "pack_failed", "pack_ok", "summary_failed", "summary_ok", "writes")
ERRORS = ("TimeoutError", "OperationalError", "ECONNRESET", "ETIMEDOUT", "PoolTimeout", "ECONNREFUSED")


def log_counts(root, sha):
    if not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("Invalid diagnostic SHA")
    counts = {}
    for service in ("backend", "frontend"):
        path = root / "logs" / f"{service}-{sha[:12]}.log"
        if not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1:
            continue
        with path.open("rb") as log:
            log.seek(max(0, path.stat().st_size - 65536))
            data = log.read(65536)
        counts[service] = {k: data.count(k.encode()) for k in ERRORS if k.encode() in data}
    return counts


def _path(root, run):
    if not isinstance(run, str) or not re.fullmatch("[a-f0-9-]{36}", run):
        raise ValueError("Invalid QA run")
    path = root / ("qa-reads-" + run + ".json")
    if path.resolve() != path or (path.exists() and (not path.is_file() or path.stat().st_size > 2048)):
        raise ValueError("Invalid QA diagnostic path")
    return path


def _valid(counts):
    return isinstance(counts, dict) and counts.keys() == set(COUNTERS) and all(
        type(n) is int and 0 <= n <= 100000 for n in counts.values())


def collect(root, run, sha, counts):
    """Merge every closed browser for this run under the server lease lock."""
    if not _valid(counts) or not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("Invalid QA counters")
    path = _path(root, run)
    if path.exists():
        prior = json.loads(path.read_text(encoding="utf8"))["counts"]
        if not _valid(prior):
            raise ValueError("Invalid previous QA counters")
        counts = {k: min(100000, counts[k] + prior[k]) for k in COUNTERS}
    save(path, dict(sha=sha, counts=counts))
    for old in root.glob("qa-reads-*.json"):
        if (re.fullmatch(r"qa-reads-[a-f0-9-]{36}\.json", old.name) and old.resolve() == old
                and old.is_file() and old.stat().st_mtime < time.time() - 86400):
            old.unlink(missing_ok=True)


def report(run, *, root=None):
    try:
        if root is None:
            from doki_local_server import server_root
            root = server_root()
        path = _path(root, run)
        if not path.is_file() or not 0 <= time.time() - path.stat().st_mtime <= 7200:
            return None
        raw = json.loads(path.read_text(encoding="utf8"))
        if _valid(raw["counts"]):
            return dict(counts=raw["counts"], logs=log_counts(root, raw["sha"]), sha=raw["sha"][:12])
    except (OSError, TypeError, ValueError, KeyError):
        pass
    return None


def read_failure(report):
    c = (report or {}).get("counts")
    return bool(_valid(c) and c["slots_failed"] >= 2 and not c["slots_ok"] and not c["writes"])
