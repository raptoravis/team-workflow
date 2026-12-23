"""Fail-closed identity checks for the zero-token Multica General Patrol task.

Strictly read-only on Multica tickets, Git, and automations: this runner may
only update local general-records history and send Generalbot Feishu summaries
when enabled.
"""

import os
from pathlib import Path


def task_id(binding, env, cli):
    """Pooled runtimes give the CLI the task session, not the shell's task ID."""
    if (env.get("MULTICA_AGENT_ID") != binding["agent"]
            or env.get("MULTICA_WORKSPACE_ID") != binding["workspace"]):
        raise ValueError("Wrong general patrol task identity")
    if env.get("MULTICA_TASK_ID"):
        return env["MULTICA_TASK_ID"]
    if not env.get("MULTICA_TASK_ENV_FILE"):
        raise ValueError("Missing general patrol session")
    tasks = cli("agent", "tasks", binding["agent"], "--limit", "100")
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks") or tasks.get("items") or []
    running = [
        r for r in (tasks or [])
        if isinstance(r, dict) and r.get("status") == "running" and r.get("agent_id") == binding["agent"]
    ]
    if (len(running) != 1 or not running[0].get("work_dir")
            or Path(running[0]["work_dir"]).resolve() != Path.cwd().resolve() or not running[0].get("id")):
        raise ValueError("Ambiguous general patrol work directory")
    return running[0]["id"]


def verify(binding, env, cli):
    """Verify the pinned owner, agent, runtime, project, autopilot, and active Run."""
    required = ("workspace", "project", "owner", "agent", "runtime", "autopilot", "trigger", "instructions", "prompt", "cron")
    if not isinstance(binding, dict) or any(not isinstance(binding.get(k), str) or not binding[k] for k in required):
        raise ValueError("Incomplete general patrol binding")
    task = task_id(binding, env, cli)
    agent = cli("agent", "get", binding["agent"])
    if (agent.get("permission_mode") != "private" or agent.get("max_concurrent_tasks") != 1
            or agent.get("instructions") != binding["instructions"]
            or (agent.get("custom_args") or []) != binding.get("custom_args", [])
            or agent.get("id") != binding["agent"] or agent.get("owner_id") != binding["owner"]
            or agent.get("workspace_id") != binding["workspace"]
            or agent.get("runtime_id") != binding["runtime"] or agent.get("archived_at")):
        raise ValueError("Wrong general patrol agent binding")
    detail = cli("autopilot", "get", binding["autopilot"])
    rule = detail["autopilot"]
    if (rule.get("description") != binding["prompt"] or detail.get("collaborators")
            or rule.get("id") != binding["autopilot"] or rule.get("workspace_id") != binding["workspace"]
            or rule.get("project_id") != binding["project"] or rule.get("assignee_id") != binding["agent"]
            or rule.get("assignee_type") != "agent" or rule.get("created_by_type") != "member"
            or rule.get("created_by_id") != binding["owner"] or rule.get("execution_mode") != "run_only"
            or rule.get("status") != "active"):
        raise ValueError("Wrong general patrol automation binding")
    triggers = [t for t in detail.get("triggers", []) if t.get("id") == binding["trigger"]]
    if (len(detail.get("triggers", [])) != 1 or len(triggers) != 1
            or triggers[0].get("autopilot_id") != binding["autopilot"]
            or triggers[0].get("cron_expression") != binding["cron"]
            or triggers[0].get("timezone") != "Asia/Shanghai"
            or triggers[0].get("kind") != "schedule" or triggers[0].get("enabled") is not True):
        raise ValueError("Wrong general patrol schedule")
    tasks = cli("agent", "tasks", binding["agent"], "--limit", "100")
    if isinstance(tasks, dict):
        tasks = tasks.get("tasks") or tasks.get("items") or []
    found = [row for row in (tasks or []) if isinstance(row, dict) and row.get("id") == task]
    if len(found) != 1:
        raise ValueError("General patrol task unavailable")
    current = found[0]
    if (current.get("agent_id") != binding["agent"] or current.get("workspace_id") != binding["workspace"]
            or current.get("runtime_id") != binding["runtime"] or current.get("kind") != "autopilot"
            or current.get("status") != "running"):
        raise ValueError("Wrong general patrol task")
    page = cli("autopilot", "runs", binding["autopilot"], "--limit", "100")
    matches = [row for row in page["runs"] if row.get("task_id") == task]
    if len(matches) != 1:
        raise ValueError("General patrol Run unavailable")
    run = matches[0]
    source = run.get("source")
    if (not run.get("id") or run.get("id") != current.get("autopilot_run_id")
            or run.get("autopilot_id") != binding["autopilot"]
            or source not in ("schedule", "manual")
            or (source == "schedule" and run.get("trigger_id") != binding["trigger"])
            or run.get("status") != "running"):
        raise ValueError("Wrong general patrol Run")
    return run, task


def authorize(home, state, cli):
    from multica_api import load, workspace_id, profile
    from native_contract import scope_digest
    from runtime_bundle import installed_home

    path = home / "general-patrol-binding.json"
    if installed_home(__file__) != home or not path.is_file() or path.is_symlink() or path.resolve() != path:
        raise ValueError("Unpinned general patrol installation")
    binding = load(path)
    if (not state.get("general_enabled")
            or binding.get("scope") != scope_digest(state)
            or binding.get("release") != Path(__file__).resolve().parents[1].name
            or any(binding.get(k) != state.get(k)
                   for k in ("workspace", "project", "owner", "control_issue", "repository", "branch"))
            or binding.get("autopilot") != state.get("general_patrol_autopilot_id")
            or binding.get("agent") != state.get("general_patrol_agent_id")
            or binding.get("agent") in {a.get("agent_id") for a in state.get("agents", [])}):
        raise ValueError("General patrol installation changed")
    workspace_id.set(binding["workspace"])
    profile.set(None)
    run, task = verify(binding, os.environ, cli)
    return binding, run, task
