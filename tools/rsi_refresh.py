"""Narrow publication capability for one verified Multica schedule Run."""
import json
import os
import sys
from contextlib import nullcontext
from functools import partial

import multica_api as api
import node_refresh as nodes
import rsi
from force_reconcile import sync_general_patrol, sync_watchdog
from installation_lock import installation_lock
from rsi_autopilot import (
    FILE,
    RUNNERS,
    TITLE,
    check_runtime,
    get_rule,
    read,
    verify_grant,
)
from rsi_drain import pause_dispatch
from runtime_bundle import runtime_scripts
from workflow_access import require
from workflow_admin import check_project_binding
from zero_token_runner import bound_runner_args, verify_runner_binding


def render_candidate(candidate, home, scripts):
    # Use the candidate's templates and rendering logic, never its administrator entry point.
    code = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import node_refresh as n
home, scripts = map(Path, sys.argv[2:])
state = n.read(home, 'native.json')
workers = n.read(home, 'local-node-' + state['member'] + '.json')
print(json.dumps({row['agent_id']: n.render(home, state, workers, row, scripts)
                  for row in workers['agents'] + n.native.native_agents(state)}))
"""
    with rsi.candidate_environment() as env:
        proc = rsi._run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code,
                         str(candidate / rsi.MTW_REL / "scripts"), str(home), str(scripts)], cwd=candidate, env=env)
    return json.loads(proc.stdout)


class Publisher:
    def __init__(self, paths, state, binding):
        self.paths, self.home = paths, paths["state"]
        self.state, self.binding = state, binding
        self.run_id = None

    def pause_dispatch(self, summary):
        return pause_dispatch(self, summary)

    def authorize(self, *, probe=False):
        b = self.binding
        require(b == read(self.home / FILE), "RSI 授权文件已变化")
        sources = ("schedule", "manual") if probe else ("schedule",)
        run, _ = verify_runner_binding(b, os.environ, api.cli, label="RSI", title=TITLE, allowed_sources=sources)
        require(run["source"] in sources, "仅允许定时 Run 晋升")
        if self.run_id is not None:
            require(run["id"] == self.run_id and run["source"] == "schedule", "仅允许原定时 Run 晋升")
        members = api.cli("workspace", "member", "list")
        require([m["role"] for m in members if m["user_id"] == b["owner"]] in (["admin"], ["owner"]),
                "RSI 授权人已不再管理此工作区")
        get_rule(b, api.cli)
        check_runtime(b, api.cli)
        verify_grant(self.home, self.state, b, api.cli)
        self.run_id = run["id"]
        return run

    def profile_api(self, name, scripts):
        """Inspect the fixed profile. The delegated Run cannot modify any runtime profile."""
        target = self.binding["targets"]["profiles"][name]
        require(target.get("rsi_controller"), "请管理员重新启用 RSI 自动晋升以固定巡检入口")
        expected = bound_runner_args(self.home, {**self.binding, **target}, scripts, RUNNERS[name])

        def scoped(*args):
            if args[:2] in (("agent", "get"), ("autopilot", "get")) and len(args) == 3:
                return api.cli(*args)
            require(args == ("runtime", "profile", "list"), "超出 RSI 巡检更新范围")
            profiles = api.cli(*args)
            profile, = [p for p in profiles if p["id"] == target["runtime_profile"]]
            require(profile["enabled"] and profile["protocol_family"] == "claude"
                    and profile["daemon_id"] == target["daemon"] and profile["command_name"] == target["command_name"]
                    and profile["fixed_args"] == expected, "巡检入口已变化，需管理员重新授权")
            return profiles
        return scoped

    def refresh(self, candidate, *, apply, expected_release):
        home, repo = self.home, self.paths["repo"]
        source = candidate / rsi.MTW_REL
        with installation_lock(home, "RSI promote") if apply else nullcontext():
            self.authorize()
            state, workers = nodes.installation(home, repo, self.binding["set_id"])
            require(state == self.state, "RSI 套件已变更")
            roles = {row["role"][:-3].lower() for row in workers["agents"] + nodes.native.native_agents(state)}
            require(roles <= nodes.SUPPORTED_ROLES and (state.get("qa_handoff_autopilot_id")
                    or state.get("retired_qa_handoff_autopilot_id") or state["embedded"].get("unified_intake")),
                    "需要管理员迁移现有工作流")
            scripts = runtime_scripts(home, apply=False, source=source)
            require(scripts.parent.name == expected_release, "控制器打包结果与预检版本不一致，请管理员更新控制器")
            desired = render_candidate(candidate, home, scripts)
            require(sorted(desired) == self.binding["targets"]["nodes"], "候选节点清单不匹配")
            # A legacy patrol cron needs a remote trigger edit. Reject it during
            # preview, before publishing any node, and enforce the same rule on apply.
            inspections = (("watchdog", sync_watchdog),
                           ("general-patrol", partial(sync_general_patrol, allow_migration=False)))
            with api.api_session():
                changes = nodes.plan_changes(
                    home, state, workers, roles, scripts, force=False,
                    render_node=lambda h, s, w, node, path: desired[node["agent_id"]],
                    authority=lambda: check_project_binding(api.cli, workers, state, state["owner"]),
                )
                for name, sync in inspections:
                    sync(home, state, scripts, self.profile_api(name, scripts), apply=False)
            for change in changes:
                aid = change.agent["id"]
                require(aid in desired and change.desired == desired[aid] and not change.environment
                        and change.flags in ([], ["--instructions", desired[aid]]),
                        "仅允许刷新已授权的节点指令")
            nodes.provision.ensure_released(state["project"], {c.agent["id"] for c in changes})
            require(all(c.agent["status"] == "idle" for c in changes), "Selected nodes still busy")
            if not apply:
                return
            self.authorize()
            with rsi.candidate_environment() as env:
                require(runtime_scripts(home, apply=True, source=source, import_env=env) == scripts,
                        "候选运行时在预检后变化")
            for change in changes:
                self.authorize()
                nodes.publish(state, change)
            for name, sync in inspections:
                self.authorize()
                nodes.control(state)
                sync(home, state, scripts, self.profile_api(name, scripts), apply=True)
