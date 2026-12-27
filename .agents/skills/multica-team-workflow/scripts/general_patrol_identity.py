"""Fail-closed identity checks for the zero-token Multica General Patrol task.

Strictly read-only on Multica tickets, Git, and automations: this runner may
only update local general-records history and send Generalbot Feishu summaries
when enabled.
"""

import os

from zero_token_runner import load_installed_runner_binding, resolve_runner_task_id, verify_runner_binding


def task_id(binding, env, cli):
    """Pooled runtimes give the CLI the task session, not the shell's task ID."""
    return resolve_runner_task_id(binding, env, cli, label="general patrol")


def verify(binding, env, cli):
    """Verify the pinned owner, agent, runtime, project, autopilot, and active Run."""
    return verify_runner_binding(
        binding, env, cli, label="general patrol", title="General patrol",
        allowed_sources=("schedule", "manual"), task_id_fn=task_id,
    )


def authorize(home, state, cli):
    binding = load_installed_runner_binding(
        home, state, filename="general-patrol-binding.json", caller_file=__file__,
        label="general patrol", title="General patrol",
        state_keys=("workspace", "project", "owner", "control_issue", "repository", "branch"),
        extra_valid=lambda b, s: (
            bool(s.get("general_enabled"))
            and b.get("autopilot") == s.get("general_patrol_autopilot_id")
            and b.get("agent") == s.get("general_patrol_agent_id")
        ),
    )
    run, task = verify(binding, os.environ, cli)
    return binding, run, task
