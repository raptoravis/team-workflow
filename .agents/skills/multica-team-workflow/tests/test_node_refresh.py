"""Exercise the production refresh against the same in-memory service as full updates."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native as fixture
import multica_api as api
import native
import node_refresh
import execution_environment as execution
from installation_sets import host_name
from resources import save
import wizard


class NodeRefresh(unittest.TestCase):
    def setUp(self):
        self.install = fixture.NativeInstallation()
        self.addCleanup(self.install.doCleanups)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.install.setUp()
        self.install.team.update(set_id="default")
        self.install.args.set_id = "default"
        self.install.rows[0].update(workspace_id="ws", daemon_id="local", device_info=host_name())
        team = self.install.install()
        home = self.home = self.install.home
        self.state = native.native_state(home)
        save(home/"set.json", dict(self.install.team, hostname=host_name(), owner="owner", provisioning=False))
        save(home/"local-node-alice.json", dict(self.install.team, member="alice", agents=[], owner="owner"))
        save(home/"team.json", team)
        self.install.issues["control"]["workspace_id"] = "ws"
        self.install.calls.clear()
        self.enterContext(patch.dict(os.environ, MULTICA_DAEMON_ID="local"))
        self.gate = self.enterContext(patch("password_gate.require_update_authorization", return_value=True))
        self.enterContext(patch.object(api, "cli", self.remote))
        self.enterContext(patch.object(fixture.provision, "cli", self.remote))
        self.enterContext(patch.object(fixture.provision, "issues", api.issues))
        self.addCleanup(api.workspace_id.reset, api.workspace_id.set(None))
        self.addCleanup(api.profile.reset, api.profile.set(None))
        self.tasks = []
        self.delay = lambda: None
        self.after_write = lambda: None

    def remote(self, *args, **kw):
        self.delay()
        if args[:2] in (("project", "get"), ("agent", "tasks")):
            self.install.calls.append(args)
            return self.tasks if args[0] == "agent" else dict(id="project", workspace_id="ws")
        result = self.install.remote(*args, **kw)
        if args[:2] == ("agent", "update"):
            self.after_write()
        return result

    def stage_old(self, role="Dispatchbot"):
        node = next(n for n in self.state["agents"] if n["role"] == role)
        path = Path(node["instructions"])
        agent = next(a for a in self.install.agents if a["id"] == node["agent_id"])
        text = path.read_text(encoding="utf8")
        agent["instructions"] = text + "\nold release\n"
        path.write_text(agent["instructions"], encoding="utf8")
        return path, agent, text

    def refresh(self, roles="dispatch", apply=True, force=False):
        wizard.main(["--repo-dir", str(self.install.repo), "--state-dir", str(self.home),
                     "--non-interactive", "--reuse", "--refresh-nodes", roles]
                    + (["--apply"] if apply else []) + (["--force"] if force else []))

    def writes(self):
        return [a for a in self.install.calls if a[1] in ("update", "create", "trigger", "delete", "archive")]

    def test_full_update_moves_every_enrolled_member_node_to_the_local_release(self):
        from runtime_bundle import runtime_scripts
        from setup_workflow import ROLES
        for force in (False, True):
            with self.subTest(force=force), patch("member_sync.manual") as manual:
                node_refresh.sync_enrolled_members(self.home, self.install.repo, force=force)
            manual.assert_called_once()
            home, state, workers, roles, source, version, apply = manual.call_args.args
            self.assertEqual((home, roles, apply), (self.home, set(ROLES), True))
            self.assertEqual(state["set_id"], "default")
            self.assertEqual(version, runtime_scripts(self.home, apply=False).parent.name)
            self.assertEqual(source, Path(node_refresh.__file__).resolve().parents[1])

    def test_member_refusal_is_reported_after_the_local_update(self):
        for error in (ValueError("成员指令已由其他操作修改"), RuntimeError("成员运行环境离线，不能确认部署")):
            with self.subTest(error=str(error)), patch("member_sync.manual", side_effect=error):
                with self.assertRaises(RuntimeError) as caught:
                    node_refresh.sync_enrolled_members(self.home, self.install.repo)
            self.assertIn("本机节点已更新，但成员节点同步未完成", str(caught.exception))
            self.assertIn(str(error), str(caught.exception))

    def test_member_drift_is_only_overridden_by_force_through_the_password_gated_setup(self):
        from member_sync import MemberDrift
        drift = MemberDrift("成员指令已由其他操作修改：mtw:Dev-smudge")
        with patch("member_sync.manual", side_effect=drift) as manual, \
                patch("project_rsi_setup.configure") as configure:
            with self.assertRaises(RuntimeError) as caught:
                node_refresh.sync_enrolled_members(self.home, self.install.repo)
        self.assertIn("成员指令已由其他操作修改", str(caught.exception))
        configure.assert_not_called()
        manual.assert_called_once()
        with patch("member_sync.manual", side_effect=[drift, None]) as manual, \
                patch("project_rsi_setup.configure") as configure:
            node_refresh.sync_enrolled_members(self.home, self.install.repo, force=True)
        self.assertEqual(manual.call_count, 2)
        configure.assert_called_once_with(self.home, "sync", apply=True, cli=api.cli, force=True, sync_members=True)

    def test_forced_member_retry_happens_once_and_never_overrides_other_refusals(self):
        from member_sync import MemberDrift
        drift = MemberDrift("成员指令已由其他操作修改：mtw:Dev-smudge")
        with patch("member_sync.manual", side_effect=drift) as manual, patch("project_rsi_setup.configure") as configure:
            with self.assertRaises(RuntimeError):
                node_refresh.sync_enrolled_members(self.home, self.install.repo, force=True)
        self.assertEqual((manual.call_count, configure.call_count), (2, 1))
        for refusal in (ValueError("成员运行文件与发布提交不符: scripts/multica_api.py"),
                        RuntimeError("成员运行环境离线，不能确认部署"), ValueError("跨节点发布需要 main CI 通过")):
            with self.subTest(refusal=str(refusal)), patch("member_sync.manual", side_effect=refusal) as manual, \
                    patch("project_rsi_setup.configure") as configure:
                with self.assertRaises(RuntimeError):
                    node_refresh.sync_enrolled_members(self.home, self.install.repo, force=True)
            self.assertEqual((manual.call_count, configure.call_count), (1, 0))

    def test_preview_apply_and_noop_keep_schedule_and_skip_unrelated_busy_node(self):
        path, agent, target = self.stage_old()
        _, other, _ = self.stage_old("Featurebot")
        other["status"] = "working"
        self.install.autos["qa-ap"]["status"] = "paused"
        before = deepcopy(self.install.autos)
        self.refresh(apply=False)
        self.assertFalse(self.writes())
        self.assertNotEqual(path.read_text(encoding="utf8"), target)
        self.refresh()
        self.refresh()
        self.assertEqual(self.writes(), [("agent", "update", "dispatch", "--instructions", target)])
        self.assertEqual(agent["instructions"], target)
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(self.install.autos, before)

    def test_lost_response_and_interrupted_local_sync_are_idempotent(self):
        path, agent, target = self.stage_old()
        def lost():
            raise RuntimeError("connection lost")
        self.after_write = lost
        with patch.object(node_refresh, "replace", side_effect=OSError("disk full")), self.assertRaises(SystemExit):
            self.refresh()
        self.assertEqual(agent["instructions"], target)
        self.assertNotEqual(path.read_text(encoding="utf8"), target)
        self.refresh()
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(len(self.writes()), 1)

    def test_long_instructions_refresh_uses_temporary_utf8_file_and_verifies_busy_node(self):
        path, agent, target = self.stage_old()
        agent["status"] = "working"
        files = []

        def limit(command):
            if "--instructions" in command:
                raise ValueError("command too long")

        def upload(*args, **kwargs):
            if args[:2] == ("agent", "update"):
                self.assertEqual(args[3], "--instructions-file")
                files.append(Path(args[4]))
                args = (*args[:3], "--instructions", files[-1].read_bytes().decode("utf8"), *args[5:])
            return self.remote(*args, **kwargs)

        with patch.object(api, "check_command_length", side_effect=limit), patch.object(api, "cli", upload):
            self.refresh(apply=False)
            self.assertFalse(files)
            self.refresh()
        self.assertEqual(len(files), 1)
        self.assertFalse(files[0].exists())
        self.assertEqual(agent["status"], "working")
        self.assertEqual(agent["instructions"], target)
        self.assertEqual(path.read_text(encoding="utf8"), target)

    def test_refresh_updates_instructions_during_work_without_pausing_or_requeueing(self):
        path, agent, target = self.stage_old()
        agent["status"] = "working"
        self.tasks = [dict(id="live", agent_id="dispatch", status="running")]
        self.install.issues["task"] = dict(id="task", project_id="project", status="in_progress",
                                           metadata={"mtw_ticket": "keep"}, assignee_id="dispatch")
        before = deepcopy((self.tasks, self.install.issues, self.install.autos))
        expected = dict(agent, instructions=target)
        with patch.object(fixture.provision, "ensure_released", side_effect=AssertionError("handoff")):
            self.refresh(apply=False)
            self.assertFalse(self.writes())
            self.refresh()
            self.refresh()
        self.assertFalse(any(a[:2] == ("agent", "tasks") for a in self.install.calls))
        self.assertEqual(self.writes(), [("agent", "update", "dispatch", "--instructions", target)])
        self.assertEqual(agent, expected)
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual((self.tasks, self.install.issues, self.install.autos), before)

    def test_work_starting_during_publication_does_not_block_other_nodes(self):
        self.stage_old()
        path, other, target = self.stage_old("Featurebot")
        self.after_write = lambda: other.update(status="working")
        self.refresh("dispatch,scan")
        self.assertEqual([c[2] for c in self.writes()], ["dispatch", "scanbot"])
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(other["status"], "working")

    def test_force_reconciles_only_selected_nodes_preserving_active_work(self):
        path, agent, target = self.stage_old()
        _, other, _ = self.stage_old("Featurebot")
        other_before = deepcopy(other)
        before = deepcopy(self.install.autos)
        agent.update(status="working", model="drift", thinking_level="low", max_concurrent_tasks=7,
                     custom_args=["--extra"], public_to_member_ids=["extra"], permission_mode="public_to")
        agent["instructions"] += "manual edit"
        self.tasks = [dict(agent_id="dispatch", status="running")]
        self.install.issues["task"] = dict(id="task", project_id="project", status="in_progress",
                                           metadata={}, assignee_id="dispatch")
        with patch.object(fixture.provision, "ensure_released", side_effect=AssertionError("handoff")):
            self.refresh(apply=False, force=True)
            self.assertFalse(self.writes())
            self.assertNotEqual(path.read_text(encoding="utf8"), target)
            self.refresh(force=True)
            self.refresh(force=True)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(agent["instructions"], target)
        for key in ("custom_args", "model", "thinking_level"):
            self.assertEqual(agent[key], self.state["agents"][0][key])
        self.assertEqual(agent["max_concurrent_tasks"], 1)
        self.assertEqual(agent["permission_mode"], "private")
        self.assertEqual(agent["public_to_member_ids"], [])
        self.assertEqual(agent["status"], "working")
        self.assertEqual(other, other_before)
        self.assertEqual(self.install.autos, before)

    def test_force_updates_during_merge_and_keeps_delivery_progress(self):
        path, agent, target = self.stage_old()
        agent["status"] = "working"
        meta = self.install.issues["control"]["metadata"]
        original_slot = json.dumps(dict(issue="task", ticket="live-verify", pr=7, verify="verify"))
        meta[fixture.MERGE_SLOT_KEY] = original_slot
        task = dict(id="task", project_id="project", status="in_progress", assignee_id="dispatch",
                    metadata={"mtw_ticket": "live-verify", "mtw_native_claim": "original-claim"})
        self.install.issues["task"] = task
        self.tasks = [dict(id="live", agent_id="dispatch", status="running")]
        schedule = deepcopy(self.install.autos)

        def finish_delivery():
            meta.pop(fixture.MERGE_SLOT_KEY, None)
            task["metadata"]["mtw_merged"] = "7:merged-sha"
            self.tasks[0]["status"] = "completed"

        self.after_write = finish_delivery
        self.refresh(force=True)
        self.assertEqual(path.read_text(encoding="utf8"), target)
        self.assertEqual(agent["instructions"], target)
        self.assertEqual(agent["status"], "working")
        self.assertNotIn(fixture.MERGE_SLOT_KEY, meta)
        self.assertEqual(task["metadata"], {"mtw_ticket": "live-verify", "mtw_native_claim": "original-claim",
                                         "mtw_merged": "7:merged-sha"})
        self.assertEqual(self.tasks[0]["status"], "completed")
        self.assertEqual(self.install.autos, schedule)

    def test_force_keeps_live_merge_ticket_and_run_while_refreshing(self):
        _, agent, target = self.stage_old()
        meta = self.install.issues["control"]["metadata"]
        slot = json.dumps(dict(issue="task", ticket="live-verify", pr=8, verify="verify"))
        meta[fixture.MERGE_SLOT_KEY] = slot
        self.install.issues["task"] = dict(id="task", project_id="project", status="in_review",
            assignee_id="verify", metadata={"mtw_ticket": "live-verify", "mtw_native_claim": "original-claim"})
        self.tasks = [dict(id="live", agent_id="verify", status="running")]
        before = deepcopy((self.tasks, self.install.issues, self.install.autos))
        self.refresh(force=True)
        self.assertEqual(agent["instructions"], target)
        self.assertEqual((self.tasks, self.install.issues, self.install.autos), before)

    def test_force_repairs_environment_only_without_exposing_unmanaged_values(self):
        self.state["managed_task_environment"] = {"GODEBUG": "tlsmlkem=0"}
        save(self.home / "native.json", self.state)
        env = {"SECRET": "hidden", "GODEBUG": "drift"}
        writes = []
        def remote(*args, **kw):
            if args[:3] == ("agent", "env", "get"):
                values = env.copy() if "--show-values" in args else dict.fromkeys(env, "****")
                return dict(agent_id=args[3], custom_env=values)
            if args[:3] == ("agent", "env", "set"):
                update = json.loads(kw["stdin"])
                writes.append(update)
                env["GODEBUG"] = update["GODEBUG"]
                return {}
            return self.remote(*args, **kw)
        with patch.object(api, "cli", remote):
            self.refresh(apply=False, force=True)
            self.assertFalse(writes)
            self.refresh(force=True)
            self.refresh(force=True)
        self.assertEqual(writes, [{"SECRET": "****", "GODEBUG": "tlsmlkem=0"}])
        self.assertFalse(self.writes())

    def test_force_all_covers_installed_roles_without_creating_optional_nodes(self):
        targets = {}
        for role in ("Dispatchbot", "Issuebot", "Featurebot", "Explorebot"):
            _, agent, desired = self.stage_old(role)
            agent["status"] = "running"
            targets[agent["id"]] = desired
        self.refresh("all", force=True)
        self.assertCountEqual([a[2] for a in self.writes()], targets)
        for aid, desired in targets.items():
            self.assertEqual(self.remote("agent", "get", aid)["instructions"], desired)

    def test_force_detects_ignored_setting_and_retries_settings_only(self):
        path, agent, target = self.stage_old()
        agent["model"] = "drift"
        self.after_write = lambda: agent.update(model="drift")
        with self.assertRaises(SystemExit):
            self.refresh(force=True)
        self.assertNotEqual(path.read_text(encoding="utf8"), target)
        self.after_write = lambda: None
        self.refresh(force=True)
        self.assertEqual(agent["model"], self.state["agents"][0]["model"])
        agent["instructions"] += " "
        self.refresh(force=True)
        self.assertEqual(agent["instructions"], target)
        self.assertEqual(len(self.writes()), 3)

    def test_force_still_checks_scope_authority_and_grants(self):
        _, agent, _ = self.stage_old("Featurebot")
        for record, delta in [(agent, dict(owner_id="other")), (agent, dict(runtime_id="other")),
                              (agent, dict(instructions="no scope")),
                              (agent, dict(instructions=agent["instructions"].replace("清单模式=allow", "清单模式=deny")))]:
            with self.subTest(fields=tuple(delta)), patch.dict(record, delta), self.assertRaises(SystemExit):
                self.refresh("scan", force=True)
        self.assertFalse(self.writes())

    def test_identity_and_scope_drift_are_rejected(self):
        path, agent, _ = self.stage_old()
        for record, delta in [(agent, dict(owner_id="other")), (agent, dict(runtime_id="elsewhere")),
                              (agent, dict(instructions=agent["instructions"] + "manual edit")),
                              (self.install.autos["qa-ap"], dict(assignee_id="other")),
                              (self.install.issues["control"]["metadata"], {"mtw_admin_transfer":"pending"}),
                              (self.install.issues["control"]["metadata"], {fixture.MERGE_SLOT_KEY:"pending"})]:
            with self.subTest(fields=tuple(delta)), patch.dict(record, delta), self.assertRaises(SystemExit):
                self.refresh()
        self.assertFalse(self.writes())

    def test_no_config_changes_or_unknown_roles(self):
        for args in ([], ["--reuse", "--new-set"], ["--reuse", "--mode", "cleanup"]):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                wizard.main(["--force", "--state-dir", str(self.home), *args])
            self.assertEqual(error.exception.code, 2)
        for args in (["--merge-policy", "auto"], ["--team"], ["--new-set"], ["--mode", "cleanup"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                wizard.main(["--reuse", "--refresh-nodes", "scan", "--state-dir", str(self.home), *args])
        with self.assertRaises(SystemExit):
            self.refresh("unknown")
        self.assertFalse(self.writes())

    def test_refresh_nodes_requires_verified_password_on_apply(self):
        self.stage_old()
        self.gate.reset_mock()
        self.refresh("dispatch", apply=False)
        self.gate.assert_not_called()
        self.assertFalse(self.writes())
        self.gate.side_effect = ValueError("尚未设置有效的共享工作流授权密码，已拒绝更新线上设置")
        with self.assertRaises(SystemExit):
            self.refresh("dispatch", apply=True)
        self.gate.assert_called_once_with(self.home, interactive=False, purpose="refresh-nodes")
        self.assertFalse(self.writes())

    def test_failure_after_first_update_retries_only_the_unfinished_node(self):
        first, agent, target = self.stage_old()
        second, other, _ = self.stage_old("Featurebot")
        original_model = other.get("model")
        def drift():
            other["model"] = "concurrent-operator-edit"
        self.after_write = drift
        with self.assertRaises(SystemExit):
            self.refresh("dispatch,scan")
        self.assertEqual(first.read_text(encoding="utf8"), target)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(second.read_text(encoding="utf8"), other["instructions"])
        self.assertEqual(other["model"], "concurrent-operator-edit")
        self.after_write = lambda: None
        other["model"] = original_model
        self.refresh("dispatch,scan")
        self.assertEqual([c[2] for c in self.writes()], ["dispatch", "scanbot"])

    def test_readback_mismatch_does_not_record_success(self):
        path, agent, _ = self.stage_old()
        original = path.read_bytes()
        self.after_write = lambda: agent.update(instructions="concurrent edit")
        with self.assertRaises(SystemExit):
            self.refresh()
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(len(self.writes()), 1)

    def test_agent_and_workflow_switches_cannot_use_refresh(self):
        self.stage_old()
        with patch.dict(os.environ, MULTICA_AGENT_ID="worker"), self.assertRaises(SystemExit):
            self.refresh()
        self.install.member_role = "member"
        with self.assertRaises(SystemExit):
            self.refresh()
        self.assertFalse(self.writes())

    def test_refresh_cannot_restore_revoked_publisher_grant(self):
        path, agent, text = self.stage_old("Featurebot")
        self.assertIn("清单模式=allow", text)
        agent["instructions"] = text.replace("清单模式=allow", "清单模式=deny")
        path.write_text(agent["instructions"], encoding="utf8")
        with self.assertRaises(SystemExit):
            self.refresh("scan")
        self.assertFalse(self.writes())

    def test_worker_update_preserves_context_and_scheduled_pause(self):
        worker = next(a for a in self.install.agents if a["id"] == "qa")
        worker.update(workspace_id="ws", custom_args=[], status="working")
        worker["instructions"] = worker["instructions"].replace("MTW_VERIFY_MERGE allow\n", "")
        worker["instructions"] = "\n".join(
            line for line in worker["instructions"].splitlines()
            if not line.startswith(execution.CAPABILITIES_MARKER)
        ) + "\n"
        before_worker = deepcopy(worker)
        observed = dict(version=1, os="windows", python="3.15.2", tools=["git"])
        name = worker["name"]
        directory = self.install.root / "qa"
        fixture.setup.worktree(self.install.repo, directory, "HEAD")
        path = self.home / "skills" / node_refresh.local_name(name) / "SKILL.md"
        path.parent.mkdir()
        path.write_text(worker["instructions"], encoding="utf8")
        file = self.home / "local-node-alice.json"
        local = api.load(file)
        local.update(bindings={name: "runtime"}, agents=[dict(
            role="QAbot", agent_id="qa", agent_name=name, engine="codex", max_concurrent_tasks=1,
            instructions=str(path), working_directory=str(directory))])
        save(file, local)
        for rule in self.install.autos.values():
            rule["status"] = "paused"
        meta = self.install.issues["control"]["metadata"]
        meta.update(mtw_native_operator_hold="scheduled_pause", mtw_native_activation="paused")
        before = deepcopy(meta)
        release = "a" * 24
        old_scripts = self.home / "releases" / release / "scripts"
        old_scripts.mkdir(parents=True, exist_ok=True)
        (old_scripts / "worker_context.py").write_bytes(b"# pinned in-flight release\n")
        self.tasks = [dict(id="qa-live", agent_id="qa", status="running", scripts_dir=str(old_scripts))]
        self.install.issues["qa-live"] = dict(id="qa-live", project_id="project", assignee_id="qa",
            status="in_progress", metadata={"mtw_ticket": "keep", "mtw_native_claim": "pinned-claim"})
        before_work = deepcopy((self.tasks, self.install.issues))
        with patch.object(fixture.setup, "local_capabilities", return_value=observed):
            self.refresh("qa", apply=False)
            self.assertFalse(self.writes())
            self.refresh("qa")
            self.refresh("qa")
        self.assertEqual(len(self.writes()), 1)
        self.assertIn("intake_handoff.py", worker["instructions"])
        self.assertEqual(execution.read_capabilities(worker["instructions"]), observed)
        self.assertEqual(worker, dict(before_worker, instructions=worker["instructions"]))
        self.assertEqual(path.read_text(encoding="utf8"), worker["instructions"])
        self.assertEqual((self.tasks, self.install.issues), before_work)
        self.assertEqual((old_scripts / "worker_context.py").read_bytes(), b"# pinned in-flight release\n")
        self.assertEqual(meta, before)
        self.assertEqual({rule["status"] for rule in self.install.autos.values()}, {"paused"})

    def test_refresh_succeeds_with_paused_retired_rules_and_enforces_explorebot_qa_assignee(self):
        from native_autopilots import legacy_qa_handoff_spec, legacy_scan_spec

        # Simulate upgraded installation retaining paused retired scan, test, and qa_handoff rules
        for lane, rid, spec_fn, agent_id in (
            ("scan", "ret-scan", legacy_scan_spec, "scanbot"),
            ("qa_handoff", "ret-qah", legacy_qa_handoff_spec, "dispatch"),
        ):
            spec = spec_fn(self.state)
            self.install.autos[rid] = dict(
                id=rid, workspace_id="ws", project_id="project", title=spec["title"],
                description=spec["prompt"], execution_mode="run_only", status="paused",
                assignee_id=agent_id, assignee_type="agent", created_by_id="owner", created_by_type="member",
            )
            self.install.triggers[rid] = []
            self.state[f"retired_{lane}_autopilot_id"] = rid
        save(self.home / "native.json", self.state)

        path, agent, target = self.stage_old("Dispatchbot")
        self.refresh("dispatch")
        self.assertEqual(agent["instructions"], target)
        self.assertEqual(path.read_text(encoding="utf8"), target)

        # If retired rule is re-activated, refresh rejects it
        self.install.autos["ret-scan"]["status"] = "active"
        self.stage_old("Dispatchbot")
        with self.assertRaises(SystemExit):
            self.refresh("dispatch")
        self.install.autos["ret-scan"]["status"] = "paused"

        # When unified_intake is True, qa rule MUST be assigned to Explorebot (not Dispatchbot)
        self.install.autos["qa-ap"]["assignee_id"] = "dispatch"
        with self.assertRaises(SystemExit):
            self.refresh("dispatch")

    def test_refresh_testcase_feature_and_explore_aliases_preserve_cli_surface_and_member_pools(self):
        # Upgrade installation fixture to include Testcasebot, split catalog, CLI QA surface, and a 2nd member dev worker.
        self.install.args.test_publish = "allow"
        self.install.args.scan_publish = "split"
        self.install.args.qa_surface = "cli"
        bob_name = fixture.setup.bot_name("dev", "bob", "laptop", "codex")
        extra_dev = dict(
            self.install.workers[1],
            id="dev-bob",
            name=bob_name,
            instructions=(
                "MTW_NATIVE_WORKER 1\nMTW_NATIVE_LABEL_PREFIX mtw:\n"
                "MTW_NATIVE_ISSUE_WORKTREE 1\nMTW_NATIVE_PRECOMMIT 2\n"
                + fixture.setup.scope_marker(self.install.team, bob_name, "dev")
            ),
        )
        self.install.agents.append(deepcopy(extra_dev))
        self.install.team["dev"] = ["dev", "dev-bob"]
        self.install.team["qa_surface"] = "cli"
        team = self.install.install()
        self.state = native.native_state(self.home)
        save(self.home / "team.json", team)
        local = api.load(self.home / "local-node-alice.json")
        local["qa_surface"] = "cli"
        local["dev"] = ["dev", "dev-bob"]
        save(self.home / "local-node-alice.json", local)
        self.install.calls.clear()

        tc_path, tc_agent, tc_target = self.stage_old("Testcasebot")
        ft_path, ft_agent, ft_target = self.stage_old("Featurebot")
        ex_path, ex_agent, ex_target = self.stage_old("Explorebot")
        autos_before = deepcopy(self.install.autos)
        ctrl_meta_before = deepcopy(self.install.issues["control"]["metadata"])

        # Preview via legacy aliases `test,scan` causes zero mutations.
        self.refresh("test,scan", apply=False)
        self.assertFalse(self.writes())
        self.assertNotEqual(tc_path.read_text(encoding="utf8"), tc_target)
        self.assertNotEqual(ft_path.read_text(encoding="utf8"), ft_target)

        # Apply via aliases `test,scan` refreshes only Testcasebot and Featurebot, preserving CLI surface & split catalog.
        self.refresh("test,scan", apply=True)
        self.assertEqual([c[2] for c in self.writes()], ["scanbot", "testbot"])
        self.assertEqual(tc_agent["instructions"], tc_target)
        self.assertEqual(ft_agent["instructions"], ft_target)
        self.assertIn("纯 CLI/库形态", tc_agent["instructions"])
        self.assertIn("清单模式=split", ft_agent["instructions"])
        self.assertNotEqual(ex_agent["instructions"], ex_target)
        self.assertEqual(self.install.autos, autos_before)
        self.assertEqual(self.install.issues["control"]["metadata"], ctrl_meta_before)
        self.assertEqual(api.load(self.home / "team.json")["dev"], ["dev", "dev-bob"])

        # Subsequent canonical `testcase,feature,explore` refresh updates only Explorebot (others are already in sync).
        self.install.calls.clear()
        self.refresh("testcase,feature,explore", apply=True)
        self.assertEqual([c[2] for c in self.writes()], ["explorebot"])
        self.assertEqual(ex_path.read_text(encoding="utf8"), ex_target)
