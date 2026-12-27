"""Manage native per-bot admission flags. Never dispatch or cancel a task."""

import argparse
import sys
from pathlib import Path

from multica_api import check_scope, cli
from native_contract import BOT_PAUSE_MARKER, BOT_PAUSE_PREFIX
from native_health import load_admin_control_context
from setup_workflow import ROLES, matches_scope


def manage(home, *, pause=(), resume=(), apply=False):
    from contextlib import nullcontext
    from installation_lock import installation_lock
    home = Path(home).expanduser().resolve()
    with installation_lock(home, "bot dispatch apply") if apply else nullcontext():
        _manage(home, pause=pause, resume=resume, apply=apply)


def _manage(home, *, pause=(), resume=(), apply=False):
    def _require_pause_support(agent):
        if BOT_PAUSE_MARKER not in (agent.get("instructions") or "").splitlines():
            raise ValueError("Installed Dispatch does not support per-bot pauses; upgrade this native installation first")

    ctx = load_admin_control_context(
        home, api=cli, apply=apply, verify_aux_publishers=False, initial_snapshot=False,
        require_control_issue=True, require_dispatcher_binding=True,
        dispatch_check=_require_pause_support, admin_switch_error="管理员切换中，不能修改派发权限",
        owner_error="Only the recorded installation administrator may change bot admission",
        dispatch_error="Native dispatcher identity changed", control_error="Native control Issue identity changed",
        hooks=dict(check_scope=check_scope),
    )
    state = ctx["state"]
    embedded = state.get("embedded") or {}
    if not isinstance(embedded, dict) or not isinstance(embedded.get("pools"), dict):
        raise ValueError("Missing native worker pool record")
    pools = embedded["pools"]
    pool_roles = (*ROLES, *(("deliver",) if "deliver" in pools else ()))
    if any(not isinstance(pools.get(role, []), list) for role in pool_roles):
        raise ValueError("Invalid native worker pool record")
    entries = [(role, node) for role in pool_roles for node in pools.get(role, [])]
    if any(not isinstance(node, dict) or any(not isinstance(node.get(k), str) or not node[k]
               for k in ("id", "name", "runtime_id")) for _, node in entries):
        raise ValueError("Incomplete native worker identity record")
    if len({node["id"] for _, node in entries}) != len(entries):
        raise ValueError("Ambiguous native worker pools")
    control = ctx["identity"]

    def resolve(target):
        matches = [(role, node) for role, node in entries if target in (node["id"], node["name"])]
        if len(matches) != 1:
            raise ValueError("Select one exact worker name or UUID from this installation: " + target)
        return matches[0]

    def worker(role, node):
        agent = cli("agent", "get", node["id"])
        valid_role = (
            (matches_scope(state, agent, "deliver") or matches_scope(state, agent, "verify"))
            if role == "deliver"
            else matches_scope(state, agent, role)
        )
        if (agent.get("id") != node["id"] or agent.get("name") != node["name"]
                or agent.get("runtime_id") != node["runtime_id"] or not valid_role
                or "MTW_NATIVE_WORKER 1" not in (agent.get("instructions") or "").splitlines()):
            raise ValueError("Native worker identity changed: " + node["name"])

    def valid_flag(metadata, key):
        if key in metadata and metadata[key] != "paused":
            raise ValueError("Malformed bot pause flag; review before changing: " + key)

    changes = [(resolve(target), value) for targets, value in ((pause, "paused"), (resume, None)) for target in targets]
    if len({node["id"] for (_, node), _ in changes}) != len(changes):
        raise ValueError("A bot may appear only once; pause and resume cannot overlap")
    metadata = control()
    for role, node in entries:
        key = BOT_PAUSE_PREFIX + node["id"]
        status = "accepting" if key not in metadata else "paused" if metadata[key] == "paused" else "blocked: invalid pause flag"
        print(node["name"], node["id"], role, status, "max_concurrent_tasks", node.get("max_concurrent_tasks", 1))
    # Validate the entire requested batch before the first mutation.
    for (role, node), _ in changes:
        worker(role, node)
        valid_flag(metadata, BOT_PAUSE_PREFIX + node["id"])
    for (role, node), value in changes:
        key = BOT_PAUSE_PREFIX + node["id"]
        print("Pause new dispatch" if value else "Resume admission", node["name"])
        if not apply:
            continue
        current = control()
        valid_flag(current, key)
        worker(role, node)
        if current.get(key) == value:
            continue
        if value:
            cli("issue", "metadata", "set", state["control_issue"], "--key", key, "--type", "string", "--value", value)
        else:
            cli("issue", "metadata", "delete", state["control_issue"], "--key", key)
        saved = control()
        if (value and saved.get(key) != value) or (not value and key in saved):
            raise ValueError("Bot admission read-back failed; read current flags before retrying")
    print("Applied bot admission flags only." if apply else "Read-only preview; no changes.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, help="Selected administrator set's exact cache directory")
    parser.add_argument("--pause-bot", action="append", default=[], help="Exact worker name or UUID; repeatable")
    parser.add_argument("--resume-bot", action="append", default=[], help="Exact worker name or UUID; repeatable")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.apply:
            from password_gate import require_update_authorization
            require_update_authorization(args.state_dir, interactive=sys.stdin.isatty(), purpose="bot-dispatch")
        manage(args.state_dir, pause=args.pause_bot, resume=args.resume_bot, apply=args.apply)
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
