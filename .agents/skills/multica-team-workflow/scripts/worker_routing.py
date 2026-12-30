"""Use observed service history only to break ties between already eligible workers."""

import json
from pathlib import Path
from statistics import median

from run_metrics import timing

WINDOW = 7 * 86400
FRESH = 2 * 86400
MIN_ISSUES = 8
MAX_ISSUES = 48
REASONS = frozenset({"reliability", "duration", "retry_alternate"})


def recent_issues(home, scope, now):
    """The controller already keeps a seven-day scoped inventory. Never fetch more just to rank a worker."""
    if not home:
        return set()
    path = Path(home).absolute() / "project-rsi-history.json"
    try:
        if not path.is_file() or path.resolve() != path or path.stat().st_size > 4 * 1024 * 1024:
            return set()
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or data.get("scope") != scope or not isinstance(data.get("seen"), dict):
            return set()
        return {key for key, stamp in data["seen"].items()
                if key and type(stamp) in (float, int) and 0 <= now - stamp < WINDOW}
    except (OSError, ValueError, OverflowError, RuntimeError):
        return set()


class History:
    """One sample per distinct issue. Do not keep prompts, identifiers of Runs or logs."""

    def __init__(self, workspace, agent, runtime, issues, now):
        self.workspace, self.agent, self.runtime = workspace, agent, runtime
        self.issues, self.now = issues, now
        self.rows = {}

    def add(self, row):
        iid = row.get("issue_id")
        if (not isinstance(iid, str) or iid not in self.issues or not self.runtime
                or row.get("workspace_id") != self.workspace or row.get("agent_id") != self.agent
                or row.get("runtime_id") != self.runtime or not isinstance(row.get("attribution"), dict)
                or row["attribution"].get("source") != "delegation"):
            return
        result = timing(row, self.now - WINDOW, self.now)
        if not result:
            return
        _, ended, _, duration, failure = result
        if (not failure and (duration is None or duration <= 0)) or failure == "quota":
            return
        if iid in self.rows and self.rows[iid][0] >= ended:
            return
        self.rows[iid] = (ended, duration, bool(failure))
        if len(self.rows) > MAX_ISSUES:
            del self.rows[min(self.rows, key=lambda k: self.rows[k][0])]

    def profile(self):
        rows = list(self.rows.values())
        if len(rows) < MIN_ISSUES or self.now - max(r[0] for r in rows) > FRESH:
            return None
        service = [duration for _, duration, failed in rows if not failed]
        return dict(issues=len(rows), failed=len(rows)-len(service),
                    median_seconds=median(service) if len(service) >= 4 else None,
                    latest=sorted((r[0] for r in rows), reverse=True)[:3])


def choose(tied, profiles, *, complex_work, last, retry_agent=None):
    """Return an existing worker and the reason for changing the normal rotating order."""
    default = tied[0]
    if len(tied) == 1:
        return default, None
    if retry_agent:
        # Never weaken affinity, capability checks or admission, even to avoid a failed node.
        other = next((w for w in tied if w["id"] != retry_agent), None)
        if other is not None:
            return other, "retry_alternate" if other is not default else None
    if not all(profiles.get(w["id"]) for w in tied):
        return default, None

    def failure_rate(worker):
        sample = profiles[worker["id"]]
        # Smooth small samples. A short successful run is not proof of better code quality.
        return (sample["failed"] + 1) / (sample["issues"] + 4)

    best = min(map(failure_rate, tied))
    tolerance = .05 if complex_work else .14
    stable = [w for w in tied if failure_rate(w) <= best + tolerance]
    selected = stable[0]
    reason = "reliability" if selected is not default else None
    if not complex_work and len(stable) > 1 and all(profiles[w["id"]]["median_seconds"] for w in stable):
        fastest = min(stable, key=lambda w: profiles[w["id"]]["median_seconds"])
        if profiles[fastest["id"]]["median_seconds"] <= .75 * profiles[selected["id"]]["median_seconds"]:
            selected = fastest
            reason = "duration"
    if selected is default:
        return default, None
    if reason == "duration" and selected["id"] == last and default in stable:
        # Protect rotation after three newer completions on the same fast machine.
        dates = profiles[last]["latest"]
        if len(dates) == 3 and dates[-1] > profiles[default["id"]]["latest"][0]:
            return default, None
    return selected, reason
