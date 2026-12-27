"""Temporarily close RSI worker admission without stopping dispatch handoffs."""
import json
import subprocess
import time
from contextlib import ExitStack, contextmanager

import multica_api as api
from general_capacity import MARKER, PREFIX, capacity
from installation_lock import installation_lock
from native_contract import CONTROL_HOLDS, MERGE_SLOT_KEY, matches_control, scope_digest
from workflow_access import require

WAIT_SECONDS = 30 * 60
LEASE_SECONDS = WAIT_SECONDS + 10 * 60
POLL_SECONDS = 20


def admission_grant(state, nodes):
    cfg = state["embedded"]
    workers = {w["id"] for pool in cfg["pools"].values() for w in pool}
    if cfg.get("issuebot_agent"):
        workers.add(cfg["issuebot_agent"]["id"])
    dispatcher = cfg["dispatcher_agent"]
    require(workers and workers.issubset(nodes) and dispatcher in nodes and dispatcher not in workers
            and cfg.get("native_scope") == scope_digest(state), "RSI 接单节点与已登记的工作流不一致")
    return {"dispatcher": dispatcher, "workers": sorted(workers), "slots": 0, "ttl": LEASE_SECONDS}


def _control(binding):
    control = binding["control_issue"]
    row = api.cli("issue", "get", control)
    meta = row.get("metadata") or {}
    require(matches_control(row, control, binding["project"], binding["scope"])
            and row.get("workspace_id") == binding["workspace"]
            and meta.get("mtw_native_scope") == binding["scope"]
            and meta.get("mtw_dispatcher_id") == binding["targets"]["admission"]["dispatcher"],
            "RSI CONTROL 身份变化")
    return meta


def _idle(binding, meta):
    if MERGE_SLOT_KEY in meta:
        return False
    ids = set(binding["targets"]["nodes"])
    rows = {a["id"]: a for a in api.cli("agent", "list") if a["id"] in ids}
    require(rows.keys() == ids and all(a.get("owner_id") == binding["owner"]
            and a.get("workspace_id") == binding["workspace"] and not a.get("archived_at")
            for a in rows.values()), "RSI 节点身份变化")
    if any(a["status"] != "idle" for a in rows.values()):
        return False
    # The worker may be idle before Dispatch has consumed its result.
    return not any(row.get("assignee_id") in ids for row in api.issues(
        binding["project"], "backlog,todo,in_progress,in_review,blocked"))


def _close(publisher, owned, now):
    b = publisher.binding
    grant = b["targets"]["admission"]
    require(grant == admission_grant(publisher.state, b["targets"]["nodes"]), "RSI 临时停派授权不匹配")
    dispatch = api.cli("agent", "get", grant["dispatcher"])
    require(MARKER in dispatch["instructions"].splitlines(), "派单节点尚不支持临时限额")
    for worker in grant["workers"]:
        key = PREFIX + worker
        meta = _control(b)
        require(not any(meta.get(k) for k in CONTROL_HOLDS), "已有人工暂停或维护")
        # Never replace an active administrator limit, even with a stricter one.
        slots, expiry = capacity(meta, b["scope"], grant["dispatcher"], worker, 1, now)
        if expiry is not None:
            require(slots == 0 and type(expiry) is int and expiry >= now + LEASE_SECONDS,
                    "已有节点临时限额，保留原设置")
            continue
        value = json.dumps({"scope": b["scope"], "dispatcher": grant["dispatcher"], "worker": worker,
                            "start": now, "until": now + LEASE_SECONDS, "slots": 0,
                            "rsi_promote_run": publisher.run_id}, separators=(",", ":"))
        # Record intent first. A transport error can follow a successful write.
        owned[key] = value
        api.cli("issue", "metadata", "set", b["control_issue"], "--key", key, "--type", "string", "--value", value)
        require(_control(b).get(key) == value, "RSI 停派限额回读不一致")


def _restore(publisher, owned):
    # Cleanup is restricted to the exact values written by this Run, including
    # after revocation. A crashed runner's limits expire in the dispatcher itself.
    b = publisher.binding
    pending = dict(owned)
    for attempt in range(3):
        if not pending:
            return
        if attempt:
            time.sleep(2)
        try:
            with installation_lock(publisher.home, "RSI resume admission"):
                for key, value in list(pending.items()):
                    try:
                        if _control(b).get(key) == value:
                            api.cli("issue", "metadata", "delete", b["control_issue"], "--key", key)
                        if _control(b).get(key) != value:
                            del pending[key]
                    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                        continue
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            continue
    require(not pending, "RSI 限额恢复未确认，到期后自动失效")


@contextmanager
def pause_dispatch(publisher, summary):
    """Hold admission through the checked publication, never while running the initial tests."""
    b = publisher.binding
    owned = {}
    started = time.monotonic()
    deadline = started + WAIT_SECONDS
    try:
        with installation_lock(publisher.home, "RSI close admission"):
            publisher.authorize()
            now = int(time.time())
            summary["dispatch_expires_at"] = now + LEASE_SECONDS
            _close(publisher, owned, now)
        summary["dispatch"] = "draining"
        while time.monotonic() < deadline:
            publisher.authorize()
            meta = _control(b)
            require(not any(meta.get(k) for k in CONTROL_HOLDS)
                    and all(meta.get(k) == v for k, v in owned.items()), "停派期间人工设置或限额已变更")
            if _idle(b, meta):
                # Dispatch and Explore must keep running during the wait. Fence
                # both passes only for the final idle check and publication.
                with ExitStack() as stack:
                    try:
                        for lane in ("dev", "qa"):
                            stack.enter_context(installation_lock(publisher.home / (lane + "-pass"), "RSI publish"))
                    except ValueError as exc:
                        if not isinstance(exc.__cause__, OSError):
                            raise
                    else:
                        fresh = _control(b)
                        require(not any(fresh.get(k) for k in CONTROL_HOLDS)
                                and all(fresh.get(k) == v for k, v in owned.items()), "发布前停派状态已变更")
                        if _idle(b, fresh) and time.monotonic() < deadline:
                            summary["wait_seconds"] = int(time.monotonic() - started)
                            summary["dispatch"] = "paused"
                            yield
                            return
            time.sleep(max(0, min(POLL_SECONDS, deadline - time.monotonic())))
        summary["drain_timeout"] = True
        raise ValueError("等待 RSI 节点空闲超时")
    finally:
        summary["dispatch"] = "restore_pending"
        _restore(publisher, owned)
        summary["dispatch"] = "restored"
