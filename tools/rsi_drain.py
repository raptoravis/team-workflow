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

# Preserve the expiry in existing signed admission grants for crash recovery.
LEASE_SECONDS = 40 * 60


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


def _check_targets(binding, meta):
    require(MERGE_SLOT_KEY not in meta, "项目仍有自动合并票据")
    ids = set(binding["targets"]["nodes"])
    rows = {a["id"]: a for a in api.cli("agent", "list") if a["id"] in ids}
    require(rows.keys() == ids and all(a.get("owner_id") == binding["owner"]
            and a.get("workspace_id") == binding["workspace"] and not a.get("archived_at")
            for a in rows.values()), "RSI 节点身份变化")
    require(all(a.get("status") != "archived" for a in rows.values()), "RSI 节点已归档")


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
        require(MERGE_SLOT_KEY not in meta, "项目仍有自动合并票据")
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
    try:
        with installation_lock(publisher.home, "RSI close admission"):
            publisher.authorize()
            now = int(time.time())
            summary["dispatch_expires_at"] = now + LEASE_SECONDS
            _close(publisher, owned, now)
        # Fence concurrent dispatch passes only. Existing workers keep their pinned releases.
        with ExitStack() as stack:
            for lane in ("dev", "qa"):
                stack.enter_context(installation_lock(publisher.home / (lane + "-pass"), "RSI publish"))
            publisher.authorize()
            meta = _control(b)
            require(not any(meta.get(k) for k in CONTROL_HOLDS)
                    and all(meta.get(k) == v for k, v in owned.items()), "发布前停派状态已变更")
            _check_targets(b, meta)
            summary["wait_seconds"] = 0
            summary["dispatch"] = "paused"
            yield
    finally:
        summary["dispatch"] = "restore_pending"
        _restore(publisher, owned)
        summary["dispatch"] = "restored"
