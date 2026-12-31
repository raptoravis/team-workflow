"""Deterministic dispatch for a compatible task runner. No prompts or caller-supplied commands."""

import os
from pathlib import Path
import sys

import multica_api as api
from dispatch_snapshot import config_path, read_config
from native_contract import DISPATCH_TRIGGERS, scope_digest
from native_dispatch import main as dispatch
from runtime_bundle import installed_home


def _unwrap_tasks(payload):
    rows = payload.get("tasks") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Invalid dispatcher tasks response")
    return rows


def _resolve_task_id(agent, env, tasks):
    if env.get("MULTICA_TASK_ID"):
        return env["MULTICA_TASK_ID"]
    if not env.get("MULTICA_TASK_ENV_FILE"):
        raise ValueError("Missing dispatcher task session")
    cwd = Path.cwd().resolve()
    running = [
        r for r in tasks
        if r.get("status") == "running" and r.get("agent_id") == agent
        and r.get("work_dir") and Path(r["work_dir"]).resolve() == cwd and r.get("id")
    ]
    if len(running) != 1:
        raise ValueError("Ambiguous dispatcher work directory")
    return running[0]["id"]


def route(state, env, cli):
    agent = env.get("MULTICA_AGENT_ID")
    cfg = state["embedded"]
    allowed_agents = {cfg["dispatcher_agent"]}
    if cfg.get("explore_agent"):
        allowed_agents.add(cfg["explore_agent"])
    if (not agent or agent not in allowed_agents
            or env.get("MULTICA_WORKSPACE_ID") != state["workspace"]
            or scope_digest(state) != cfg["native_scope"] or cfg["workspace"] != state["workspace"]):
        raise ValueError("Wrong dispatch identity")
    node, = [n for n in state["agents"] if n["role"] in ("Dispatchbot", "Explorebot") and n["agent_id"] == agent]
    lane_keys = [(mode, key) for mode, key in (
        ("dev", "autopilot_id"),
        ("qa", "qa_autopilot_id"),
        ("qa_handoff", "qa_handoff_autopilot_id"),
    ) if state.get(key)]
    jobs = {mode: (lambda rid=state[key]: cli("autopilot", "runs", rid, "--limit", "100")["runs"])
            for mode, key in lane_keys}
    jobs["tasks"] = lambda: cli("agent", "tasks", agent, "--limit", "100")
    live = api.parallel_reads(jobs)
    tasks = _unwrap_tasks(live.pop("tasks"))
    task = _resolve_task_id(agent, env, tasks)
    if not task:
        raise ValueError("Wrong dispatch identity")
    matches = [r for r in tasks if r.get("id") == task]
    if len(matches) != 1:
        raise ValueError("Wrong dispatcher task")
    current = matches[0]
    if (current.get("workspace_id") != state["workspace"] or current.get("agent_id") != agent
            or current.get("runtime_id") != state["bindings"][node["agent_name"]]
            or current.get("kind") != "autopilot" or current.get("status") != "running"):
        raise ValueError("Wrong dispatcher task")
    key_by_lane = dict(lane_keys)
    mode, = [lane for lane, rows in live.items() for r in rows
             if r.get("task_id") == task and r.get("status") == "running"
             and r.get("source") in ("manual", "schedule")
             and r.get("id") and r["id"] == current.get("autopilot_run_id")
             and r.get("autopilot_id") == state[key_by_lane[lane]]]
    return [DISPATCH_TRIGGERS[mode], cfg["native_scope"]]


def main():
    try:
        home = installed_home(__file__)
        if not home:
            raise ValueError("Requires installed release")
        state = api.load(home / "native.json")
        read_config(home, state)
        config = config_path(home, state["embedded"])
        api.workspace_id.set(state["workspace"])
        api.profile.set(state["embedded"].get("profile") or None)
        trigger = route(state, os.environ, api.cli)
    except Exception as error:
        print("MTW_DISPATCH_ERROR daemon_identity", type(error).__name__,
              "check installation / run full update (--force --apply)", file=sys.stderr)
        return 1
    return dispatch(["--config-file", str(config), "--trigger", *trigger])


if __name__ == "__main__":
    raise SystemExit(main())
