"""Use observed service history only to break ties between already eligible workers."""

import json
from pathlib import Path
from statistics import median

from native_contract import POLICY, parse_json_str, parse_ticket, ticket_actions
from run_metrics import direct_tokens, failure_class, timing

WINDOW = 7 * 86400
FRESH = 2 * 86400
MIN_ISSUES = 8
MAX_ISSUES = 48
REASONS = frozenset({"reliability", "duration", "tokens", "retry_alternate"})


def prior_retry(meta, role):
    if not meta.get("mtw_native_retry_run"):
        return None
    previous = parse_json_str(meta.get("mtw_native_claim"))
    ticket = meta.get("mtw_ticket")
    parsed = parse_ticket(ticket) if isinstance(ticket, str) and len(ticket) <= 256 else None
    if (not isinstance(previous, dict) or not parsed or parsed["role"] != role
            or previous.get("role") != role or parsed["agent"] != previous.get("agent")
            or not previous.get("run_id") or meta.get("mtw_native_retry_run") != previous["run_id"]
            or previous.get("ticket") != ticket or meta.get("mtw_consumed") != ticket
            or not any(meta.get("mtw_native_retries") == str(n) for n in range(1, POLICY["infrastructure_retry_budget"]))
            or ticket_actions(meta, ticket)):
        return None
    return previous


def retry_kind(item, claim, history, workspace):
    """Use only the exact terminal record already fetched at admission, never text supplied by the issue."""
    prior = prior_retry(item.get("metadata") or {}, claim["role"])
    if (not prior or prior.get("stage") != claim.get("stage") or prior.get("isolated_case") or claim.get("qa_restart")
            or claim.get("stage") not in (None, "mtw:review:pending", "mtw:verify:stage-1")):
        return None
    run = next((r for r in history if r.get("id") == prior["run_id"]), None)
    if (not run or run.get("agent_id") != prior["agent"] or run.get("workspace_id") != workspace
            or run.get("issue_id") != item["id"] or not isinstance(run.get("attribution"), dict)
            or run["attribution"].get("source") != "delegation"):
        return None
    reason = failure_class(run)
    return reason if reason in {"network", "inactivity", "runtime", "timeout", "environment", "model"} else None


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
        self.rows[iid] = (ended, duration, bool(failure), direct_tokens(row))
        if len(self.rows) > MAX_ISSUES:
            del self.rows[min(self.rows, key=lambda k: self.rows[k][0])]

    def profile(self):
        rows = list(self.rows.values())
        if len(rows) < MIN_ISSUES or self.now - max(r[0] for r in rows) > FRESH:
            return None
        service = [duration for _, duration, failed, _ in rows if not failed]
        tokens = [value for _, _, failed, value in rows if not failed and value]
        measured = len(tokens) >= MIN_ISSUES and len(tokens) * 5 >= len(service) * 4
        return dict(issues=len(rows), failed=len(rows)-len(service),
                    median_seconds=median(service) if len(service) >= 4 else None,
                    median_tokens=median(tokens) if measured else None,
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
        elif all(profiles[w["id"]].get("median_tokens") for w in stable):
            # Do not trade poorer service or a higher observed failure rate for fewer tokens.
            current = profiles[selected["id"]]
            comparable = [w for w in stable if profiles[w["id"]]["median_seconds"] <= current["median_seconds"]
                          and profiles[w["id"]]["failed"] * current["issues"]
                          <= current["failed"] * profiles[w["id"]]["issues"]]
            efficient = min(comparable, key=lambda w: profiles[w["id"]]["median_tokens"])
            if profiles[efficient["id"]]["median_tokens"] <= .7 * current["median_tokens"]:
                selected = efficient
                reason = "tokens"
    if selected is default:
        return default, None
    if reason in {"duration", "tokens"} and selected["id"] == last and default in stable:
        # Protect rotation after three newer completions on the same fast machine.
        dates = profiles[last]["latest"]
        if len(dates) == 3 and dates[-1] > profiles[default["id"]]["latest"][0]:
            return default, None
    return selected, reason
