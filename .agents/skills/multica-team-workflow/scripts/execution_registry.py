"""Runtime-bound environment observations; never change node instructions or grants."""
import json
import os
import subprocess

import execution_environment as environment
import multica_api
from native_contract import issue_labels, issue_meta, matches_control, parse_json_str, ticket_actions

PREFIX = "mtw_execution_environment."


def can_observe(claim):
    """A manual inspector must not attribute its own host to a remote worker."""
    return bool(claim.get("agent") and os.environ.get("MULTICA_AGENT_ID") == claim["agent"])


def resolve(worker, metadata, scope):
    """A stale observation must not revive older installation-time capabilities."""
    aid = worker["id"]
    key = PREFIX + aid
    if key in metadata:
        record = parse_json_str(metadata[key])
        runtime = (worker.get("runtime") or {}).get("id") or (worker.get("agent") or {}).get("runtime_id")
        if (not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1
                or record.get("scope") != scope or record.get("agent") != aid
                or not runtime or record.get("runtime") != runtime
                or not worker.get("daemon_id") or record.get("daemon") != worker["daemon_id"]):
            return {}
        try:
            return environment.validate_capabilities(record.get("capabilities"))
        except ValueError:
            return {}
    try:
        return environment.read_capabilities((worker.get("agent") or {}).get("instructions", ""))
    except ValueError:
        return {}


def observe(cli, item, claim, capabilities, *, reads=None):
    changed, _ = observe_with_control(cli, item, claim, capabilities, reads=reads)
    return changed


def observe_with_control(cli, item, claim, capabilities, *, reads=None):
    """Return the verified CONTROL snapshot for this invocation only, never for authorizing writes."""
    wake = claim.get("dispatch_wake") or {}
    control_id = claim.get("control_issue") or wake.get("control")
    if not can_observe(claim) or not control_id or not capabilities:
        return False, None
    capabilities = environment.validate_capabilities(capabilities)
    scope = issue_meta(item).get("mtw_native_scope")
    aid = claim["agent"]
    jobs = dict(agent=lambda: cli("agent", "get", aid), runtimes=lambda: cli("runtime", "list"),
                control=lambda: cli("issue", "get", control_id))
    if reads:
        observed = reads(**jobs)
    elif multica_api.is_real_cli(cli):
        observed = multica_api.parallel_reads(jobs)
    else:
        observed = {key: read() for key, read in jobs.items()}
    agent, runtimes, control = observed["agent"], observed["runtimes"], observed["control"]
    runtime = next((r for r in runtimes if r["id"] == agent.get("runtime_id")), None)
    if (not item.get("workspace_id") or not agent.get("owner_id")
            or agent.get("id") != aid or agent.get("archived_at") or not runtime
            or runtime.get("status") != "online" or not runtime.get("daemon_id")
            or agent.get("workspace_id") != item.get("workspace_id")
            or runtime.get("workspace_id") != item.get("workspace_id")
            or agent.get("owner_id") != runtime.get("owner_id")
            or (os.environ.get("MULTICA_DAEMON_ID")
                and runtime["daemon_id"] != os.environ["MULTICA_DAEMON_ID"])):
        raise ValueError("Execution environment runtime identity changed")
    if (not scope or not matches_control(control, control_id, item["project_id"], scope)
            or issue_meta(control).get("mtw_native_scope") != scope
            or control.get("workspace_id") != item.get("workspace_id")):
        raise ValueError("Execution environment CONTROL identity changed")
    record = dict(version=1, scope=scope, agent=aid, runtime=runtime["id"], daemon=runtime["daemon_id"],
                  capabilities=capabilities)
    key = PREFIX + aid
    if parse_json_str(issue_meta(control).get(key)) == record:
        return False, control
    current = cli("issue", "get", item["id"])
    meta = issue_meta(current)
    bound = parse_json_str(meta.get("mtw_native_claim")) or {}
    if (current.get("id") != item["id"] or current.get("assignee_id") != aid or current.get("assignee_type") == "member"
            or current.get("status") != item.get("status") or current.get("status") not in ("in_progress", "in_review")
            or current.get("blocked_count") or issue_labels(current) & {"mtw:need-human", "ai-fix"}
            or ticket_actions(meta, claim["ticket"])
            or current.get("workspace_id") != item.get("workspace_id")
            or current.get("project_id") != item["project_id"] or meta.get("mtw_native_scope") != scope
            or meta.get("mtw_ticket") != claim["ticket"] or meta.get("mtw_consumed") == claim["ticket"]
            or any(bound.get(k) != claim.get(k) for k in ("agent", "ticket", "run_id", "role", "stage", "input"))
            or str(meta.get("mtw_result", "")).startswith(claim["ticket"] + ":")):
        raise ValueError("Execution environment worker assignment changed")
    value = json.dumps(record, sort_keys=True, separators=(",", ":"))
    lost = None
    try:
        cli("issue", "metadata", "set", control_id, "--key", key, "--type", "string", "--value", value)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        if (not isinstance(exc, (TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError))
                and not multica_api.is_transient_transport_error(exc)):
            raise
        lost = exc
    with multica_api.uncached_reads():
        confirmed = cli("issue", "get", control_id)
    if (not matches_control(confirmed, control_id, item["project_id"], scope)
            or confirmed.get("workspace_id") != item.get("workspace_id")
            or issue_meta(confirmed).get("mtw_native_scope") != scope
            or issue_meta(confirmed).get(key) != value):
        if lost:
            raise lost
        raise ValueError("Execution environment observation read-back mismatch")
    return True, confirmed


def preflight(item):
    required = environment.read_requirements(item)
    if not required:
        return None
    capabilities = environment.local_capabilities()
    return dict(required=required, capabilities=capabilities,
                missing=environment.missing(required, capabilities))


def blocked_handoff(item, claim, run):
    """Only a ticket-bound failed local preflight can return to capability waiting."""
    meta = issue_meta(item)
    pf = parse_json_str(meta.get("mtw_native_preflight"))
    if (not isinstance(pf, dict) or pf.get("status") != "blocked"
            or pf.get("ticket") != claim["ticket"] or pf.get("agent") != claim["agent"]
            or pf.get("run") != run.get("id")
            or (claim.get("run_id") and pf.get("run") != claim["run_id"])):
        return False
    observed = pf.get("execution_environment")
    if not isinstance(observed, dict):
        return False
    try:
        required = environment.read_requirements(item)
        capabilities = environment.validate_capabilities(observed.get("capabilities"))
    except ValueError:
        return False
    return bool(required and observed.get("required") == required
                and observed.get("missing") == environment.missing(required, capabilities)
                and observed["missing"])
