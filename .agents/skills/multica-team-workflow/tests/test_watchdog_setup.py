"""Tests for automatic zero-token Watchdog provisioning, sync, verification, and cleanup."""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup
import multica_api
import watchdog_identity as wd_id
import watchdog_setup as wd_setup
import watchdog_verify as wd_verify
from native_contract import scope_digest
from resources import save


class WatchdogAutoProvisionTests(unittest.TestCase):
    def _make_fixture(self):
        import test_testbot as tb

        fx = tb.TestbotNativeProvisionAndDispatchTest()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        for row in fx.rows:
            row["daemon_id"] = "daemon-1"
        profiles = []
        base_remote = fx.remote

        def remote_with_profiles(*args, **kwargs):
            if args == ("runtime", "profile", "list"):
                return copy.deepcopy(profiles)
            if args[:3] == ("runtime", "profile", "create"):
                rp = dict(
                    id=f"rp-{len(profiles) + 1}",
                    daemon_id=args[args.index("--daemon-id") + 1],
                    display_name=args[args.index("--display-name") + 1],
                    command_name=args[args.index("--command-name") + 1],
                    protocol_family=args[args.index("--protocol-family") + 1],
                    fixed_args=json.loads(args[args.index("--fixed-args") + 1]),
                    enabled=True,
                )
                profiles.append(rp)
                fx.rows.append(dict(
                    id=f"rt-custom-{len(profiles)}",
                    provider="claude",
                    profile_id=rp["id"],
                    daemon_id=rp["daemon_id"],
                    owner_id="owner",
                    status="online",
                ))
                return copy.deepcopy(rp)
            if args[:3] == ("runtime", "profile", "update"):
                for p in profiles:
                    if p["id"] == args[3]:
                        if "--command-name" in args:
                            p["command_name"] = args[args.index("--command-name") + 1]
                        if "--fixed-args" in args:
                            p["fixed_args"] = json.loads(args[args.index("--fixed-args") + 1])
                        if "--enabled" in args:
                            p["enabled"] = True
                        if "--disabled" in args:
                            p["enabled"] = False
                        return copy.deepcopy(p)
            if args[:2] == ("agent", "create") and (
                "MTW_WATCHDOG " in args[args.index("--instructions") + 1]
                or "MTW_GENERAL_PATROL " in args[args.index("--instructions") + 1]
            ):
                is_wd = "MTW_WATCHDOG " in args[args.index("--instructions") + 1]
                agent = dict(
                    id="watchdog-runner" if is_wd else "patrol-runner",
                    name=args[args.index("--name") + 1],
                    owner_id="owner",
                    workspace_id="ws",
                    runtime_id=args[args.index("--runtime-id") + 1],
                    status="idle",
                    permission_mode=args[args.index("--permission-mode") + 1],
                    max_concurrent_tasks=int(args[args.index("--max-concurrent-tasks") + 1]),
                    instructions=args[args.index("--instructions") + 1],
                    custom_args=json.loads(args[args.index("--custom-args") + 1]),
                    archived_at=None,
                )
                fx.agents.append(agent)
                return copy.deepcopy(agent)
            if args[:2] == ("autopilot", "trigger-update"):
                for trig in fx.triggers[args[2]]:
                    if trig["id"] == args[3]:
                        if "--cron" in args:
                            trig["cron_expression"] = args[args.index("--cron") + 1]
                        if "--timezone" in args:
                            trig["timezone"] = args[args.index("--timezone") + 1]
                        if "--enabled" in args:
                            trig["enabled"] = True
                return {}
            if args[:2] == ("agent", "get"):
                ag = base_remote(*args, **kwargs)
                ag.setdefault("workspace_id", "ws")
                return ag
            if args == ("user", "profile", "get"):
                return dict(id="owner")
            if args == ("workspace", "member", "list"):
                return [dict(user_id="owner", role="owner")]
            return base_remote(*args, **kwargs)

        return tb, fx, profiles, remote_with_profiles

    def test_native_install_preview_apply_reuse_and_verify_watchdog(self):
        tb, fx, profiles, remote = self._make_fixture()
        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=False, test_publish=None,
        )
        with (patch.object(tb.native, "cli", side_effect=remote),
              patch.object(tb.provision, "cli", side_effect=remote)):
            preview = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=False, trigger_scan=False,
            )
            self.assertEqual(preview["watchdog_agent"], "PREVIEW_WATCHDOG")
            self.assertEqual(preview["watchdog_autopilot"], "PREVIEW_WATCHDOG_AUTOPILOT")
            self.assertFalse(profiles)
            self.assertFalse((fx.home / "watchdog-binding.json").exists())

            applied = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            self.assertEqual(applied["watchdog_agent"], "watchdog-runner")
            wd_ap_id = applied["watchdog_autopilot"]
            self.assertEqual(len(profiles), 1)
            self.assertTrue(profiles[0]["fixed_args"][-1].endswith("watchdog_runtime.py"))
            self.assertEqual(fx.autos[wd_ap_id]["assignee_id"], "watchdog-runner")
            self.assertEqual(fx.autos[wd_ap_id]["status"], "active")
            self.assertEqual(fx.triggers[wd_ap_id][0]["cron_expression"], wd_setup.WATCHDOG_CRON)
            self.assertEqual(fx.triggers[wd_ap_id][0]["timezone"], "Asia/Shanghai")

            binding_path = fx.home / "watchdog-binding.json"
            self.assertTrue(binding_path.is_file())
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
            state = tb.native.native_state(fx.home)
            self.assertEqual(binding["scope"], scope_digest(state))
            self.assertEqual(binding["rules"], wd_id.pinned_rules(state))
            self.assertEqual(binding["agent"], "watchdog-runner")
            self.assertEqual(binding["autopilot"], wd_ap_id)
            self.assertEqual(binding["trigger"], fx.triggers[wd_ap_id][0]["id"])
            self.assertEqual(binding["daemon"], "daemon-1")

            # Re-running reuse update keeps the binding synced without duplicating resources.
            reused = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            self.assertEqual(reused["watchdog_agent"], "watchdog-runner")
            self.assertEqual(reused["watchdog_autopilot"], wd_ap_id)
            self.assertEqual(len(profiles), 1)
            self.assertEqual(sum(1 for a in fx.agents if a["id"] == "watchdog-runner"), 1)

            # Force reconcile keeps Watchdog autopilot excluded from extras.
            force_args = argparse.Namespace(**vars(args), force=True)
            forced = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=force_args, apply=True, trigger_scan=False,
            )
            self.assertEqual(forced["watchdog_autopilot"], wd_ap_id)
            self.assertIn(wd_ap_id, fx.autos)

            # Verify helper validates binding with profile/workspace context restored.
            state["profile"] = "yunxing"
            save(fx.home / "native.json", state)
            seen_ctx = []
            # The receipt and the remote row describe one completed pass, even
            # if local release checks take several seconds under parallel load.
            completed = datetime.now(timezone.utc).replace(microsecond=0)

            def remote_ctx(*cargs, **ckwargs):
                seen_ctx.append((multica_api.workspace_id.get(), multica_api.profile.get()))
                if cargs[:3] == ("autopilot", "runs", wd_ap_id):
                    ts = completed.isoformat().replace("+00:00", "Z")
                    return dict(runs=[dict(
                        id="run-1", task_id="task-1", autopilot_id=wd_ap_id,
                        trigger_id=binding["trigger"], source="schedule", status="completed",
                        created_at=ts, completed_at=ts,
                    )])
                return remote(*cargs, **ckwargs)

            fx.triggers[wd_ap_id][0]["next_run_at"] = (
                datetime.now(timezone.utc) + timedelta(minutes=4)
            ).isoformat().replace("+00:00", "Z")
            with patch.object(wd_verify, "check_scope"):
                verified_cfg = wd_verify.confirm(fx.home, api=remote_ctx, require_recent_run=False)
            self.assertEqual(verified_cfg["status"], "active")
            self.assertTrue(all(ctx == ("ws", "yunxing") for ctx in seen_ctx))
            self.assertIsNone(multica_api.profile.get())

            save(fx.home / "watchdog-run.json", dict(
                release=binding["release"], scope=binding["scope"],
                lanes=len(binding["rules"]), run="run-1", task="task-1",
                observed_at=int(completed.timestamp()),
                status="active", notices={},
            ))
            with patch.object(wd_verify, "check_scope"):
                verified_run = wd_verify.confirm(fx.home, api=remote_ctx, require_recent_run=True)
            self.assertEqual(verified_run["run"], "run-1")

            # Cleanup planner detects the auto-provisioned Watchdog resources.
            with patch.object(cleanup, "cli", side_effect=remote):
                wd_plan = cleanup._plan_watchdog(fx.home, state, fx.agents)
            self.assertIsNotNone(wd_plan)
            self.assertEqual(wd_plan["autopilot"]["id"], wd_ap_id)
            self.assertEqual(wd_plan["agent"]["id"], "watchdog-runner")
            self.assertEqual(wd_plan["runtime_profile"], profiles[0]["id"])

    def test_standalone_setup_preview_apply_and_sync(self):
        tb, fx, profiles, remote = self._make_fixture()
        # First install without daemon_id (legacy / non-daemon fixture) so Watchdog isn't bound yet.
        for row in fx.rows:
            row.pop("daemon_id", None)
        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=False, test_publish=None,
        )
        with (patch.object(tb.native, "cli", side_effect=remote),
              patch.object(tb.provision, "cli", side_effect=remote)):
            tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
        self.assertFalse((fx.home / "watchdog-binding.json").exists())
        for row in fx.rows:
            row["daemon_id"] = "daemon-1"

        with patch.object(wd_setup, "check_scope"), patch.object(wd_verify, "check_scope"):
            preview = wd_setup.setup(fx.home, apply=False, api=remote)
            self.assertEqual(preview["action"], "provision_watchdog")
            self.assertFalse(preview["applied"])
            self.assertEqual(preview["daemon"], "daemon-1")
            self.assertFalse(profiles)

            applied = wd_setup.setup(fx.home, apply=True, api=remote)
            self.assertEqual(applied["action"], "provisioned")
            self.assertTrue(applied["applied"])
            self.assertTrue((fx.home / "watchdog-binding.json").is_file())
            self.assertEqual(len(profiles), 1)

            synced = wd_setup.setup(fx.home, apply=True, api=remote)
            self.assertEqual(synced["action"], "synced")
            self.assertEqual(len(profiles), 1)

            # Explicit --python updates pinned command_name and passes confirm() & sync_watchdog()
            # even for versioned interpreter names like /usr/bin/python3.12.
            py_updated = wd_setup.setup(
                fx.home, apply=True, python_cmd="/usr/bin/python3.12", api=remote,
            )
            self.assertEqual(py_updated["action"], "synced")
            self.assertEqual(py_updated["binding"]["command_name"], "/usr/bin/python3.12")
            self.assertEqual(profiles[0]["command_name"], "/usr/bin/python3.12")

            wd_ap_id = py_updated["binding"]["autopilot"]
            fx.triggers[wd_ap_id][0]["next_run_at"] = (
                datetime.now(timezone.utc) + timedelta(minutes=4)
            ).isoformat().replace("+00:00", "Z")
            verified_py = wd_verify.confirm(fx.home, api=remote, require_recent_run=False)
            self.assertEqual(verified_py["status"], "active")

            # Re-running sync without --python keeps /usr/bin/python3.12 pinned instead of clobbering to "python".
            resynced = wd_setup.setup(fx.home, apply=True, api=remote)
            self.assertEqual(resynced["binding"]["command_name"], "/usr/bin/python3.12")
            self.assertEqual(profiles[0]["command_name"], "/usr/bin/python3.12")

            # Explicit --daemon-id rebinds Watchdog to the new daemon and disables the old profile.
            rebind_preview = wd_setup.setup(fx.home, apply=False, daemon_id="daemon-2", api=remote)
            self.assertEqual(rebind_preview["action"], "rebind_watchdog")
            self.assertEqual(rebind_preview["daemon"], "daemon-2")
            self.assertEqual(rebind_preview["previous_daemon"], "daemon-1")

            rebound = wd_setup.setup(fx.home, apply=True, daemon_id="daemon-2", api=remote)
            self.assertEqual(rebound["action"], "rebound")
            self.assertEqual(rebound["binding"]["daemon"], "daemon-2")
            self.assertEqual(rebound["binding"]["command_name"], "/usr/bin/python3.12")
            self.assertEqual(len(profiles), 2)
            self.assertFalse(profiles[0]["enabled"])
            self.assertTrue(profiles[1]["enabled"])

    def test_watchdog_agent_hydrates_omitted_instructions_and_refuses_foreign_same_name(self):
        tb, fx, profiles, remote = self._make_fixture()
        for row in fx.rows:
            row.pop("daemon_id", None)
        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=False, test_publish=None,
        )
        with (patch.object(tb.native, "cli", side_effect=remote),
              patch.object(tb.provision, "cli", side_effect=remote)):
            tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
        for row in fx.rows:
            row["daemon_id"] = "daemon-1"
        state = tb.native.native_state(fx.home)
        wd_name = wd_setup.watchdog_agent_name(state)

        # 1. Foreign same-name Watchdog agent in the same workspace is never hijacked.
        fx.agents.append(dict(
            id="foreign-wd",
            name=wd_name,
            owner_id="owner",
            workspace_id="ws",
            runtime_id="rt-other",
            status="idle",
            permission_mode="private",
            max_concurrent_tasks=1,
            instructions="MTW_WATCHDOG foreignscope Fixed single-pass runtime.",
            custom_args=[],
            archived_at=None,
        ))

        def list_omits_instructions(*cargs, **ckwargs):
            res = remote(*cargs, **ckwargs)
            if cargs[:2] == ("agent", "list"):
                for row in res:
                    row.pop("instructions", None)
            return res

        with patch.object(wd_setup, "check_scope"):
            with self.assertRaisesRegex(ValueError, "already in use"):
                wd_setup.setup(fx.home, apply=True, api=list_omits_instructions)
        foreign = next(a for a in fx.agents if a["id"] == "foreign-wd")
        self.assertIn("foreignscope", foreign["instructions"])

        # 2. Orphaned Watchdog agent whose hydrated instructions match this exact scope IS recovered.
        scope = scope_digest(state)
        foreign["id"] = "orphan-same-scope"
        foreign["instructions"] = wd_setup.watchdog_instructions(scope)
        with patch.object(wd_setup, "check_scope"):
            recovered = wd_setup.setup(fx.home, apply=True, api=list_omits_instructions)
        self.assertEqual(recovered["binding"]["agent"], "orphan-same-scope")

    def test_fresh_generalbot_and_watchdog_share_single_idle_daemon_restart(self):
        tb, fx, profiles, base_remote = self._make_fixture()
        pending_runtimes = []
        restarts = []

        def delayed_runtime_remote(*cargs, **ckwargs):
            if cargs[:3] == ("runtime", "profile", "create"):
                rp = dict(
                    id=f"rp-{len(profiles) + 1}",
                    daemon_id=cargs[cargs.index("--daemon-id") + 1],
                    display_name=cargs[cargs.index("--display-name") + 1],
                    command_name=cargs[cargs.index("--command-name") + 1],
                    protocol_family=cargs[cargs.index("--protocol-family") + 1],
                    fixed_args=json.loads(cargs[cargs.index("--fixed-args") + 1]),
                    enabled=True,
                )
                profiles.append(rp)
                pending_runtimes.append(dict(
                    id=f"rt-delayed-{len(profiles)}",
                    provider="claude",
                    profile_id=rp["id"],
                    daemon_id=rp["daemon_id"],
                    owner_id="owner",
                    status="online",
                ))
                return copy.deepcopy(rp)
            if cargs == ("daemon", "status"):
                return dict(
                    status="running",
                    daemon_id="daemon-1",
                    profile="",
                    active_task_count=0,
                    running_task_count=0,
                    resource_wait_task_count=0,
                    pending_terminal_report_count=0,
                    has_active_environments=False,
                )
            return base_remote(*cargs, **ckwargs)

        import general_patrol_setup as gp_setup

        orig_wait = gp_setup._wait_for_runtime

        def fast_restart_wait(profile_id, daemon_id, owner_id, api, *, timeout=15.0, interval=0.5, state=None, restart_runner=None):
            def fake_restart(cmd, env):
                restarts.append(cmd)
                fx.rows.extend(pending_runtimes)
                pending_runtimes.clear()

            return orig_wait(
                profile_id, daemon_id, owner_id, api,
                timeout=0.01, interval=0.005, state=state, restart_runner=fake_restart,
            )

        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=True,
            general_workspace=False, general_notify=False, test_publish=None,
        )
        with (
            patch.object(tb.native, "cli", side_effect=delayed_runtime_remote),
            patch.object(tb.provision, "cli", side_effect=delayed_runtime_remote),
            patch.object(gp_setup, "_wait_for_runtime", side_effect=fast_restart_wait),
            patch.object(wd_setup, "_wait_for_runtime", side_effect=fast_restart_wait),
        ):
            applied = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
        self.assertEqual(applied["general_patrol_agent"], "patrol-runner")
        self.assertEqual(applied["watchdog_agent"], "watchdog-runner")
        self.assertEqual(len(restarts), 1)

    def test_rebind_updates_legacy_pinned_watchdog_in_place_and_validates_contracts(self):
        tb, fx, profiles, base_remote = self._make_fixture()
        for row in fx.rows:
            row.pop("daemon_id", None)
        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=False, test_publish=None,
        )
        with (patch.object(tb.native, "cli", side_effect=base_remote),
              patch.object(tb.provision, "cli", side_effect=base_remote)):
            tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
        state = tb.native.native_state(fx.home)
        scope = scope_digest(state)
        scripts_dir = wd_setup.runtime_scripts(fx.home, apply=True)

        # Seed a legacy manually-provisioned Watchdog binding with older instructions/prompt and custom name.
        legacy_name = "mtw:Watchdog-legacy-custom"
        profiles.append(dict(
            id="rp-legacy",
            daemon_id="daemon-1",
            display_name=wd_setup.watchdog_display_name(state, scope),
            command_name="python",
            protocol_family="claude",
            fixed_args=["-I", "-B", "-X", "utf8", str(scripts_dir / "watchdog_runtime.py")],
            enabled=True,
        ))
        fx.rows.append(dict(
            id="rt-legacy",
            provider="claude",
            profile_id="rp-legacy",
            daemon_id="daemon-1",
            owner_id="owner",
            status="online",
        ))
        fx.agents.append(dict(
            id="wd-legacy-agent",
            name=legacy_name,
            owner_id=state["owner"],
            workspace_id=state["workspace"],
            runtime_id="rt-legacy",
            status="idle",
            permission_mode="private",
            max_concurrent_tasks=1,
            instructions=f"MTW_WATCHDOG {scope} Fixed",
            custom_args=[],
            archived_at=None,
        ))
        fx.autos["ap-legacy-wd"] = dict(
            id="ap-legacy-wd",
            workspace_id=state["workspace"],
            project_id=state["project"],
            title=wd_setup.WATCHDOG_TITLE,
            description=f"MTW_WATCHDOG {scope} Run",
            assignee_id="wd-legacy-agent",
            assignee_type="agent",
            execution_mode="run_only",
            status="active",
            created_by_id=state["owner"],
            created_by_type="member",
        )
        fx.triggers["ap-legacy-wd"] = [dict(
            id="tr-legacy-wd",
            autopilot_id="ap-legacy-wd",
            kind="schedule",
            cron_expression=wd_setup.WATCHDOG_CRON,
            timezone="Asia/Shanghai",
            enabled=True,
            next_run_at=(datetime.now(timezone.utc) + timedelta(minutes=4)).isoformat().replace("+00:00", "Z"),
        )]
        save(fx.home / "watchdog-binding.json", dict(
            workspace=state["workspace"], project=state["project"], owner=state["owner"], control_issue=state["control_issue"],
            tech_lead=state["tech_lead"], repository=state["repository"], branch=state["branch"],
            agent="wd-legacy-agent", runtime="rt-legacy", release=scripts_dir.parent.name,
            scope=scope, cron=wd_setup.WATCHDOG_CRON, trigger="tr-legacy-wd", autopilot="ap-legacy-wd",
            rules=wd_id.pinned_rules(state), instructions=f"MTW_WATCHDOG {scope} Fixed",
            prompt=f"MTW_WATCHDOG {scope} Run", custom_args=[], runtime_profile="rp-legacy",
            daemon="daemon-1", agent_name=legacy_name, member="alice", machine="home",
            postfix="", set_id="default", command_name="python",
        ))

        with patch.object(wd_setup, "check_scope"), patch.object(wd_verify, "check_scope"):
            preview = wd_setup.setup(fx.home, apply=False, daemon_id="daemon-2", api=base_remote)
            self.assertEqual(preview["action"], "rebind_watchdog")
            self.assertEqual(preview["agent_name"], legacy_name)

            rebound = wd_setup.setup(fx.home, apply=True, daemon_id="daemon-2", api=base_remote)
            self.assertEqual(rebound["action"], "rebound")
            self.assertEqual(rebound["binding"]["agent"], "wd-legacy-agent")
            self.assertEqual(rebound["binding"]["autopilot"], "ap-legacy-wd")
            self.assertEqual(rebound["binding"]["agent_name"], legacy_name)
            self.assertEqual(rebound["binding"]["daemon"], "daemon-2")
            self.assertEqual(rebound["binding"]["instructions"], wd_setup.watchdog_instructions(scope))
            self.assertEqual(rebound["binding"]["prompt"], wd_setup.watchdog_prompt(scope))
            self.assertFalse(profiles[0]["enabled"])
            self.assertEqual(sum(1 for a in fx.agents if "Watchdog" in a["name"]), 1)

            verified = wd_verify.confirm(fx.home, api=base_remote, require_recent_run=False)
            self.assertEqual(verified["status"], "active")

            # Existing profile with non-claude protocol_family is rejected.
            profiles.append(dict(
                id="rp-bad-proto",
                daemon_id="daemon-3",
                display_name=wd_setup.watchdog_display_name(state, scope),
                command_name="python",
                protocol_family="codex",
                fixed_args=[],
                enabled=True,
            ))
            with self.assertRaisesRegex(ValueError, "protocol_family"):
                wd_setup.setup(fx.home, apply=True, daemon_id="daemon-3", api=base_remote)

        # Fresh adoption rejects truncated autopilot list and collaborators on adopted autopilot.
        (fx.home / "watchdog-binding.json").unlink()
        for row in fx.rows:
            if row.get("provider") == "codex":
                row["daemon_id"] = "daemon-2"

        def truncated_list(*cargs, **ckwargs):
            res = base_remote(*cargs, **ckwargs)
            if cargs == ("autopilot", "list"):
                res["total"] = len(res["autopilots"]) + 1
            return res

        with patch.object(wd_setup, "check_scope"):
            with self.assertRaisesRegex(ValueError, "Incomplete Autopilot inventory"):
                wd_setup.setup(fx.home, apply=True, daemon_id="daemon-2", api=truncated_list)

        def collab_get(*cargs, **ckwargs):
            res = base_remote(*cargs, **ckwargs)
            if cargs == ("autopilot", "get", "ap-legacy-wd"):
                res["collaborators"] = [{"id": "someone"}]
            return res

        with patch.object(wd_setup, "check_scope"):
            with self.assertRaisesRegex(ValueError, "Failed to confirm Watchdog autopilot binding"):
                wd_setup.setup(fx.home, apply=True, daemon_id="daemon-2", api=collab_get)

    def test_force_preview_and_apply_preserve_adoptable_orphaned_watchdog(self):
        tb, fx, profiles, remote = self._make_fixture()
        args = argparse.Namespace(
            machine="home", scan_publish="deny", ci_mode="configured",
            ci_checks=["Skill validation"], generalbot=False, test_publish=None,
        )
        with (patch.object(tb.native, "cli", side_effect=remote),
              patch.object(tb.provision, "cli", side_effect=remote)):
            applied = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=args, apply=True, trigger_scan=False,
            )
            wd_agent_id = applied["watchdog_agent"]
            wd_ap_id = applied["watchdog_autopilot"]

            # Simulate missing local watchdog-binding.json while remote Watchdog still exists.
            (fx.home / "watchdog-binding.json").unlink()
            force_args = argparse.Namespace(**vars(args), force=True)
            preview = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=force_args, apply=False, trigger_scan=False,
            )
            self.assertEqual(preview["watchdog_agent"], wd_agent_id)
            self.assertEqual(preview["watchdog_autopilot"], wd_ap_id)

            reapplied = tb.native.provision_native(
                fx.team, fx.home, fx.user, member="alice",
                rows=fx.rows, args=force_args, apply=True, trigger_scan=False,
            )
            self.assertEqual(reapplied["watchdog_agent"], wd_agent_id)
            self.assertEqual(reapplied["watchdog_autopilot"], wd_ap_id)
            self.assertIn(wd_ap_id, fx.autos)


if __name__ == "__main__":
    unittest.main()
