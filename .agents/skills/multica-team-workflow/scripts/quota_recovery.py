"""Bounded, explicitly authorized verification of a recovered private Codex account.

Old failures remain visible. Only exact recorded failures get a five-minute probe
window; fresh failures, a changed binding, missing evidence or expiry fail closed.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import uuid

import multica_api
from native_contract import CONTROL_HOLDS, scope_digest
from resources import save

KEY = "mtw_native_quota_recovery"
WINDOW_SECONDS = 300


def encode(record):
    return json.dumps(record, sort_keys=True, separators=(",", ":"))


def prepare(home, state, plans, cli, *, now=None):
    from codex_accounts import runtime_account
    from native_health import unresolved_quota_failures
    now = now or datetime.now(timezone.utc)
    runtimes = None
    accounts, lanes = {}, {}
    for lane, plan in plans.items():
        if lane not in ("dev", "qa", "qa_handoff") or not plan.get("data"):
            continue
        rule = plan["data"]["autopilot"]
        recent = cli("autopilot", "runs", rule["id"], "--limit", "20")["runs"]
        failures = unresolved_quota_failures(recent)
        if not failures:
            continue
        node = next((a for a in state["agents"] if a.get("agent_id") == rule.get("assignee_id")), None)
        if not node or any(not r.get("id") or not r.get("task_id") for r in failures):
            return None
        rid = state["bindings"].get(node["agent_name"])
        if runtimes is None:
            runtimes = cli("runtime", "list")
        runtime = next((r for r in runtimes if r.get("id") == rid and r.get("status") == "online"), None)
        if not runtime:
            return None
        if rid not in accounts:
            proof = runtime_account(Path(home), state, runtime, cli)
            if proof is None:
                return None  # Shared/unverified providers retain the existing strict recovery path.
            accounts[rid] = proof
        if node["agent_id"] not in accounts[rid]["agent_ids"]:
            raise ValueError("额度恢复节点未登记在独立账户入口")
        tasks = multica_api.agent_task_pages(cli, node["agent_id"])
        wanted = {r["task_id"] for r in failures}
        found = {}
        for page in tasks:
            for task in page:
                if task.get("id") in wanted:
                    if task["id"] in found:
                        raise ValueError("额度失败任务身份不唯一")
                    found[task["id"]] = task
            if wanted <= found.keys():
                break
        for failure in failures:
            task = found.get(failure["task_id"], {})
            if (task.get("runtime_id") != rid or task.get("status") != "failed"
                    or task.get("agent_id", node["agent_id"]) != node["agent_id"]
                    or task.get("workspace_id", state["workspace"]) != state["workspace"]
                    or task.get("autopilot_run_id", failure["id"]) != failure["id"]):
                raise ValueError("无法核实额度失败的实际 Runtime 和任务")
        lanes[lane] = dict(rule_id=rule["id"], agent_id=node["agent_id"], agent_name=node["agent_name"],
                           runtime_id=rid, failures=[dict(id=r["id"], task_id=r["task_id"], created_at=r["created_at"])
                                                   for r in failures])
    if not lanes:
        return None
    return dict(version=1, id=uuid.uuid4().hex, scope=scope_digest(state), owner=state["owner"],
                workspace=state["workspace"], installation_home=str(Path(home).resolve()),
                created_at=now.isoformat(), until=(now + timedelta(seconds=WINDOW_SECONDS)).isoformat(),
                accounts=accounts, lanes=lanes)


def pending(state, lane, rule_id, failures, metadata, now):
    """Return only old failures covered by an unchanged local + CONTROL record."""
    try:
        record = state.get("quota_recovery")
        if (not isinstance(record, dict) or record.get("version") != 1 or not record.get("id")
                or state.get("operator_hold") or any(metadata.get(k) for k in CONTROL_HOLDS)
                or record.get("scope") != scope_digest(state) or record.get("owner") != state.get("owner")
                or record.get("workspace") != state.get("workspace") or metadata.get(KEY) != encode(record)):
            return []
        since = datetime.fromisoformat(record["created_at"])
        until = datetime.fromisoformat(record["until"])
        if not (since <= now < until and 0 < (until - since).total_seconds() <= WINDOW_SECONDS):
            return []
        bound = record["lanes"][lane]
        if (bound["rule_id"] != rule_id
                or state["bindings"].get(bound["agent_name"]) != bound["runtime_id"]
                or not any(a.get("agent_id") == bound["agent_id"] and a.get("agent_name") == bound["agent_name"]
                           for a in state["agents"])):
            return []
        proof = record["accounts"][bound["runtime_id"]]
        if proof.get("api_verified") is not True or proof.get("ordinary_usage_allowed") is not True:
            return []
        home = Path(record["installation_home"])
        pinfile = home / "account-runtime/binding.json"
        if not home.is_absolute() or home.resolve() != home or pinfile.resolve() != pinfile:
            return []
        pin = multica_api.load(pinfile)
        if (pin.get("owner") != state["owner"] or pin.get("workspace") != state["workspace"]
                or pin.get("codex_home") != proof["home"] or pin.get("account_fingerprint") != proof["account_fingerprint"]
                or pin.get("epoch", pin["account_fingerprint"]) != proof["epoch"]
                or bound["agent_id"] not in pin.get("agent_ids", [])):
            return []
        recorded = {(r["id"], r["task_id"], r["created_at"]) for r in bound["failures"]}
        return [r for r in failures if (r.get("id"), r.get("task_id"), r.get("created_at")) in recorded
                and datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) < since]
    except (KeyError, TypeError, ValueError, OSError):
        return []


def start_passes(home, state, record, cli, *, now=None):
    """One pass per affected lane. Never replay a trigger after an uncertain reply."""
    receipt = {}
    control = cli("issue", "get", state["control_issue"])
    metadata = control.get("metadata") or {}
    if (metadata.get(KEY) != encode(record) or any(metadata.get(k) for k in CONTROL_HOLDS)
            or metadata.get("mtw_native_protection")):
        raise ValueError("额度恢复保护尚未解除或验证记录变化")
    now = now or datetime.now(timezone.utc)
    for lane, target in record["lanes"].items():
        if len(pending(state, lane, target["rule_id"], target["failures"], metadata, now)) != len(target["failures"]):
            raise ValueError("额度恢复验证窗口已过期或账户绑定变化；核对后重新执行 --resume-native")
        rule = cli("autopilot", "get", target["rule_id"])["autopilot"]
        if (rule.get("status") != "active" or rule.get("assignee_id") != target["agent_id"]
                or rule.get("project_id") != state["project"] or rule.get("created_by_id") != state["owner"]):
            raise ValueError("额度验证规则身份或状态变化")
        runs = cli("autopilot", "runs", rule["id"], "--limit", "5")["runs"]
        active = [r for r in runs if r.get("status") in ("queued", "pending", "running", "dispatched")]
        run = active[0] if active else cli("autopilot", "trigger", rule["id"])
        receipt[lane] = dict(id=run["id"], task_id=run.get("task_id"), reused=bool(active))
        save(Path(home) / "quota-recovery-runs.json", dict(recovery_id=record["id"], runs=receipt))
    return receipt
