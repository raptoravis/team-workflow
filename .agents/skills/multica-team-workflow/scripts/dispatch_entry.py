"""Deterministic dispatch for a compatible task runner. No prompts or caller-supplied commands."""

import os
import sys

import multica_api as api
from native_contract import DISPATCH_TRIGGERS, scope_digest
from native_dispatch import main as dispatch
from runtime_bundle import installed_home


def route(state, env, cli):
    task = env["MULTICA_TASK_ID"]
    agent = env["MULTICA_AGENT_ID"]
    cfg = state["embedded"]
    if (not task or not agent or agent != cfg["dispatcher_agent"]
            or env["MULTICA_WORKSPACE_ID"] != state["workspace"]
            or scope_digest(state) != cfg["native_scope"] or cfg["workspace"] != state["workspace"]):
        raise ValueError("Wrong dispatch identity")
    node, = [n for n in state["agents"] if n["role"] == "Dispatchbot" and n["agent_id"] == agent]
    jobs = {mode: lambda rid=state[key]: cli("autopilot", "runs", rid, "--limit", "20")["runs"]
            for mode, key in (("dev", "autopilot_id"), ("qa", "qa_autopilot_id"),
                              ("qa_handoff", "qa_handoff_autopilot_id"))}
    jobs["tasks"] = lambda: cli("agent", "tasks", agent, "--limit", "20")
    live = api.parallel_reads(jobs)
    current, = [r for r in live.pop("tasks") if r["id"] == task]
    if (current.get("workspace_id") != state["workspace"] or current.get("agent_id") != agent
            or current.get("runtime_id") != state["bindings"][node["agent_name"]]
            or current.get("kind") != "autopilot" or current.get("status") != "running"):
        raise ValueError("Wrong dispatcher task")
    mode, = [lane for lane, rows in live.items() for r in rows
             if r.get("task_id") == task and r.get("status") == "running"
             and r.get("source") in ("manual", "schedule")
             and r.get("id") and r["id"] == current.get("autopilot_run_id")
             and r.get("autopilot_id") == state[{"dev": "autopilot_id", "qa": "qa_autopilot_id",
                                                   "qa_handoff": "qa_handoff_autopilot_id"}[lane]]]
    return [DISPATCH_TRIGGERS[mode], cfg["native_scope"]]


def main():
    try:
        home = installed_home(__file__)
        if not home:
            raise ValueError("Requires installed release")
        state = api.load(home / "native.json")
        config = home / "dispatch-config.json"
        if config.resolve() != config or api.load(config) != state["embedded"]:
            raise ValueError("Inconsistent dispatcher release")
        api.workspace_id.set(state["workspace"])
        api.profile.set(state["embedded"].get("profile") or None)
        trigger = route(state, os.environ, api.cli)
    except Exception as error:
        print("MTW_DISPATCH_ERROR daemon_identity", type(error).__name__, file=sys.stderr)
        return 1
    return dispatch(["--config-file", str(config), "--trigger", *trigger])


if __name__ == "__main__":
    raise SystemExit(main())
