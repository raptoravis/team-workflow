"""Offline contracts for the Multica-only RSI promotion permission."""
import copy
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rsi
import rsi_autopilot as ap
import rsi_drain as drain
import rsi_inspection
from native_contract import CONTROL_STATUS, control_description

# node_refresh imports issue_views, which binds the CLI at import time. Do not
# leak that binding into the offline sandbox's separate runtime installation.
with patch.dict(sys.modules):
    import rsi_refresh


class PromotionPermissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = rsi.layout(Path(tmp.name))
        self.home = self.paths["state"]
        self.state = {"workspace": "ws", "project": "rsi-project", "owner": "alice", "branch": "rsi",
                      "control_issue": "control", "set_id": "admin", "repository": "github.com/raptoravis/team-workflow"}
        scope = ap.scope_digest(self.state)
        self.binding = {
            **self.state, "scope": scope, "agent": "publisher", "cron": "10 */2 * * *",
            "autopilot": "promotion", "trigger": "scheduled", "key_id": "k",
            "workflow_scope": {"workspace": "ws", "project": "rsi-project", "owner": "alice",
                               "native": scope, "control": "control"},
            "targets": {"nodes": ["dev"], "profiles": {
                "watchdog": {"runtime_profile": "wd", "command_name": "python"},
                "general-patrol": {"runtime_profile": "gp", "command_name": "python"}}},
        }
        controller = "a" * 24
        tools = self.paths["root"] / "controllers" / controller / "tools"
        tools.mkdir(parents=True)
        (tools / "rsi_inspection.py").touch()
        for profile in self.binding["targets"]["profiles"].values():
            profile.update(daemon="machine", rsi_controller=controller)

    def test_two_hour_cadence_across_midnight(self):
        for hour in (0, 1, 12, 23):
            now = datetime(2026, 12, 31, hour, 58)
            minute, hours, *_ = ap.next_cron(now).split()
            self.assertEqual(minute, "1")
            self.assertEqual(list(map(int, hours.split(","))), list(range((hour + 1) % 2, 24, 2)))

    def test_single_trigger_no_webhooks(self):
        t = {"id": "scheduled", "kind": "schedule", "cron_expression": "10 */2 * * *",
             "enabled": True, "timezone": "Asia/Shanghai"}
        self.assertEqual(ap.check_trigger(self.binding, [t]), t)
        for triggers in ([], [t, t], [dict(t, kind="webhook")], [dict(t, enabled=False)],
                         [dict(t, id="new")], [dict(t, cron_expression="* * * * *")]):
            with self.assertRaises(ValueError):
                ap.check_trigger(self.binding, triggers)

    def test_resume_minute_change_after_interruption_before_or_after_remote_write(self):
        file = self.home / ap.FILE
        tree = self.paths["root"] / "controllers" / ("a"*24)
        rsi._atomic_json(self.home / "watchdog-binding.json", {"daemon": "machine"})
        self.enterContext(patch.object(ap, "check_installation", return_value=self.state))
        self.enterContext(patch.object(ap.api, "check_scope"))
        self.enterContext(patch.object(ap, "check_project"))
        self.enterContext(patch("password_gate.require_update_authorization"))
        auth = dict(scope=self.binding["workflow_scope"])
        self.enterContext(patch.object(ap.workflow_access, "effective_key", return_value=(auth, dict(id="k"))))
        signer = Mock()
        signer.sign.return_value = b"new"
        self.enterContext(patch.object(ap.workflow_access, "saved_signer", return_value=signer))
        self.enterContext(patch.object(ap, "install_controller", return_value=tree))
        self.enterContext(patch.object(ap, "install_inspections"))
        self.enterContext(patch.object(ap, "check_runtime"))
        self.enterContext(patch("general_patrol_setup._poll_for_runtime", return_value=dict(id="rt")))
        self.enterContext(patch.object(ap, "targets", return_value=self.binding["targets"]))
        self.enterContext(patch.object(ap, "verify_grant"))

        for accepted in (True, False):
            binding = dict(self.binding, signature="old", daemon="machine", runtime_profile="rp", runtime="rt",
                           fixed_args=ap.runner_fixed_args(tree / "tools", "rsi_autopilot.py"))
            rsi._atomic_json(file, binding)
            live = dict(id=binding["trigger"], kind="schedule", cron_expression=binding["cron"],
                        enabled=True, timezone="Asia/Shanghai")
            calls = []
            def cli(*args):
                self.assertEqual(args[:4], ("autopilot", "trigger-update", "promotion", "scheduled"))
                calls.append(args)
                if accepted or len(calls) > 1:
                    live["cron_expression"] = args[5]
                if len(calls) == 1:
                    raise RuntimeError("lost reply")
            with patch.object(ap, "get_rule", return_value=({"status": "active"}, [live])):
                with self.assertRaisesRegex(RuntimeError, "lost reply"):
                    ap.configure(self.paths, "rsi", "enable", apply=True, minute=21, cli=cli)
                stored = ap.read(file)
                self.assertNotIn("signature", stored)
                self.assertEqual(stored["pending_minute"], 21)
                status = ap.configure(self.paths, "rsi", "status", cli=cli)
                self.assertFalse(status["enabled"])
                self.assertEqual(status["cron"], live["cron_expression"])
                for drift in (dict(id="unknown"), dict(cron_expression="22 */2 * * *"),
                              dict(cron_expression="21 * * * *")):
                    with self.assertRaises(ValueError):
                        ap.check_trigger(stored, [dict(live, **drift)], allow_pending=True)
                resumed = ap.configure(self.paths, "rsi", "enable", apply=True, cli=cli)
                self.assertTrue(resumed["enabled"])
                self.assertEqual(ap.read(file)["signature"], b"new".hex())
                self.assertEqual(len(calls), 1 if accepted else 2)
                self.assertEqual(ap.read(file)["cron"], "21 */2 * * *")
                self.assertNotIn("pending_minute", ap.read(file))
                ap.check_trigger(ap.read(file), [live])

    def test_candidate_hash_render_and_offline_checks_do_not_inherit_task_context(self):
        candidate = self.paths["root"] / "candidate"
        scripts = candidate / rsi.MTW_REL / "scripts"
        scripts.mkdir(parents=True)
        (candidate / "tools").mkdir()
        probe = ("import os\nassert not any(k.startswith('MULTICA_') for k in os.environ)\n"
                 "assert 'HOST_ONLY' not in os.environ and os.environ['HOME'] != 'host-profile'\n")
        (scripts / "runtime_bundle.py").write_text(probe +
            "def _files(*a, **kw): return {}\ndef _version(files): return 'a'*24\n", encoding="utf8")
        (scripts / "node_refresh.py").write_text(probe +
            "def read(*args): return dict(member='local',agents=[])\n"
            "class native:\n    def native_agents(state): return []\n", encoding="utf8")
        def offline(cmd, **kw):
            env = kw["env"]
            self.assertFalse(any(k.startswith("MULTICA_") for k in env))
            self.assertNotIn("HOST_ONLY", env)
            self.assertTrue(Path(env["HOME"]).is_dir())
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
            return SimpleNamespace(returncode=0, stdout="a"*24, stderr="")
        with patch.dict(os.environ, MULTICA_TASK_ENV_FILE="placeholder", MULTICA_TASK_ID="task",
                        MULTICA_AGENT_ID="agent", HOME="host-profile", HOST_ONLY="private"):
            self.assertEqual(rsi.compute_mtw_release_hash(candidate), "a"*24)
            self.assertEqual(rsi_refresh.render_candidate(candidate, self.home, scripts), {})
            preview = Mock()
            with self.assertRaisesRegex(ValueError, "隔离构建"):
                rsi.run_canary_checks(candidate, self.home, runner=offline, refresh=preview, expected_release="b"*24)
            preview.assert_not_called()
            rsi.run_canary_checks(candidate, self.home, runner=offline, refresh=preview, expected_release="a"*24)
            preview.assert_called_once_with(candidate, apply=False, expected_release="a"*24)
            self.assertEqual(os.environ["MULTICA_TASK_ID"], "task")

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "workflow-access dependencies unavailable")
    def test_grant_is_bound_to_live_key_exact_rule_and_targets(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.binding["signature"] = key.sign(ap.signing_input(self.binding)).hex()
        with (patch.object(ap.workflow_access, "roots", return_value=[{"id": "k", "public": public.hex()}]) as roots,
              patch.object(ap, "targets", return_value=copy.deepcopy(self.binding["targets"])) as targets):
            def verify(b):
                ap.verify_grant(self.home, self.state, b, Mock())

            verify(self.binding)
            for field in (*ap.KEYS, "cron", "agent", "autopilot", "trigger", "signature", "runtime", "fixed_args"):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    verify({**self.binding, field: "other"})
            targets.return_value["nodes"].append("extra")
            with self.assertRaises(ValueError):
                verify(self.binding)
            targets.return_value = self.binding["targets"]
            roots.return_value = []
            with self.assertRaises(ValueError):
                verify(self.binding)

    def test_task_rechecked_before_writes_and_revocation_is_immediate(self):
        publisher = rsi_refresh.Publisher(self.paths, self.state, self.binding)
        rsi._atomic_json(self.home / ap.FILE, self.binding)
        run = {"id": "run", "source": "schedule"}
        members = [{"user_id": "alice", "role": "owner"}]
        with (patch.object(rsi_refresh, "verify_runner_binding", return_value=(run, "task")),
              patch.object(ap.api, "cli", return_value=members), patch.object(rsi_refresh, "get_rule"),
              patch.object(rsi_refresh, "check_runtime"), patch.object(rsi_refresh, "verify_grant")):
            run.update(source="manual")
            with self.assertRaises(ValueError):
                publisher.authorize()
            self.assertEqual(rsi_refresh.Publisher(self.paths, self.state, self.binding).authorize(probe=True), run)
            run.update(source="schedule")
            publisher.authorize()
            for change in ({"id": "new"}, {"source": "manual"}, {"source": "webhook"}):
                run.update(change)
                with self.assertRaises(ValueError):
                    publisher.authorize()
                run.update(id="run", source="schedule")
            members[0]["role"] = "member"
            with self.assertRaises(ValueError):
                publisher.authorize()
            members[0]["role"] = "owner"
            rsi._atomic_json(self.home / ap.FILE, {})
            with self.assertRaises(ValueError):
                publisher.authorize()

    def test_profile_api_denies_other_operators_and_other_targets(self):
        publisher = rsi_refresh.Publisher(self.paths, self.state, self.binding)
        scripts = self.home / "releases" / ("a" * 24) / "scripts"
        scoped = publisher.profile_api("watchdog", scripts)
        args = json.dumps(ap.runner_fixed_args(scripts, "watchdog_runtime.py"))
        with (patch.object(publisher, "authorize"), patch.object(rsi_refresh.nodes, "control"),
              patch.object(ap.api, "cli") as cli):
            for denied in (("agent", "update", "dev"), ("autopilot", "update", "promotion"),
                           ("runtime", "profile", "update", "gp", "--command-name", "python",
                            "--fixed-args", args, "--enabled"),
                           ("runtime", "profile", "update", "wd", "--command-name", "python",
                            "--fixed-args", "[]", "--enabled")):
                with self.assertRaises(ValueError):
                    scoped(*denied)
            cli.assert_not_called()
            with self.assertRaises(ValueError):
                scoped("runtime", "profile", "update", "wd", "--command-name", "python", "--fixed-args", args, "--enabled")
            cli.assert_not_called()
            expected = ap.bound_runner_args(self.home, dict(self.state, rsi_controller="a" * 24),
                                            scripts, "watchdog_runtime.py")
            cli.return_value = [{"id": "wd", "enabled": True, "protocol_family": "claude", "daemon_id": "machine",
                                 "command_name": "python", "fixed_args": expected}]
            self.assertEqual(scoped("runtime", "profile", "list"), cli.return_value)
            cli.return_value[0]["fixed_args"] = []
            with self.assertRaises(ValueError):
                scoped("runtime", "profile", "list")

    def test_refresh_only_publishes_prechecked_instructions_and_two_registered_profiles(self):
        publisher = rsi_refresh.Publisher(self.paths, self.state, self.binding)
        self.state.update(embedded={"unified_intake": True})
        workers = {"agents": [{"agent_id": "dev", "role": "Devbot"}]}
        scripts = self.home / "releases" / ("a" * 24) / "scripts"
        change = SimpleNamespace(agent={"id": "dev", "status": "running"}, environment=False,
                                 flags=["--instructions", "new"], desired="new")
        nodes = rsi_refresh.nodes
        candidate = self.paths["root"] / "candidate"
        with (patch.object(publisher, "authorize"), patch.object(nodes, "installation", return_value=(self.state, workers)),
              patch.object(nodes.native, "native_agents", return_value=[]),
              patch.object(nodes, "plan_changes", return_value=[change]) as plan,
              patch.object(nodes.provision, "ensure_released", side_effect=AssertionError("handoff")),
              patch.object(nodes, "publish") as write,
              patch.object(nodes, "control"),
              patch.object(rsi_refresh, "runtime_scripts", return_value=scripts) as bundle,
              patch.object(rsi_refresh, "render_candidate", return_value={"dev": "new"}),
              patch.object(rsi_refresh, "sync_watchdog") as wd, patch.object(rsi_refresh, "sync_general_patrol") as gp):
            for apply in (False, True):
                with self.assertRaisesRegex(ValueError, "控制器打包"):
                    publisher.refresh(candidate, apply=apply, expected_release="b"*24)
            plan.assert_not_called()
            publisher.refresh(candidate, apply=False, expected_release=scripts.parent.name)
            self.assertFalse(plan.call_args.kwargs["force"])
            for key, value in (("flags", ["--permission-mode", "private"]), ("environment", True),
                               ("desired", "other"), ("agent", {"id": "other", "status": "running"})):
                with patch.object(change, key, value), self.assertRaises(ValueError):
                    publisher.refresh(candidate, apply=True, expected_release=scripts.parent.name)
            write.assert_not_called()
            self.assertFalse(any(c.kwargs["apply"] for c in wd.call_args_list + gp.call_args_list))
            with patch.dict(os.environ, MULTICA_TASK_ID="task"):
                publisher.refresh(candidate, apply=True, expected_release=scripts.parent.name)
            self.assertNotIn("MULTICA_TASK_ID", bundle.call_args.kwargs["import_env"])
            self.assertTrue(all(not call.kwargs["allow_migration"] for call in gp.call_args_list))
            write.assert_called_once_with(self.state, change)
            for sync in (wd, gp):
                self.assertTrue(sync.call_args.kwargs["apply"])
                self.assertEqual(sync.call_args.args[:3], (self.home, self.state, scripts))

    def test_legacy_patrol_cron_fails_preview_before_any_publication(self):
        self.state.update(embedded={"unified_intake": True})
        publisher = rsi_refresh.Publisher(self.paths, self.state, self.binding)
        scripts = self.home / "releases" / ("c" * 24) / "scripts"
        target = self.binding["targets"]["profiles"]["general-patrol"]
        binding = dict(self.state, **target, scope=self.binding["scope"], release="a"*24, agent="patrol",
                       runtime="rt", agent_name="Patrol", instructions="fixed", prompt="check",
                       autopilot="rule", trigger="t", cron="0 * * * *")
        path = self.home / "general-patrol-binding.json"
        rsi._atomic_json(path, binding)
        fixed = ap.bound_runner_args(self.home, binding, scripts, "general_patrol_runtime.py")
        trigger = dict(id="t", kind="schedule", cron_expression=binding["cron"], enabled=True, timezone="Asia/Shanghai")
        calls = {
            ("runtime", "profile", "list"): [dict(id="gp", daemon_id="machine", command_name="python",
                                                  protocol_family="claude", enabled=True, fixed_args=fixed)],
            ("agent", "get", "patrol"): dict(id="patrol", name="Patrol", workspace_id="ws", owner_id="alice",
                                             runtime_id="rt", permission_mode="private", max_concurrent_tasks=1,
                                             instructions="fixed"),
            ("autopilot", "get", "rule"): dict(autopilot=dict(id="rule", project_id="rsi-project", workspace_id="ws",
                created_by_id="alice", created_by_type="member", description="check", execution_mode="run_only",
                assignee_id="patrol"), triggers=[trigger]),
        }
        nodes = rsi_refresh.nodes
        workers = dict(agents=[dict(agent_id="dev", role="Devbot")])
        with (patch.object(publisher, "authorize"), patch.object(nodes, "installation", return_value=(self.state, workers)),
              patch.object(nodes.native, "native_agents", return_value=[]),
              patch.object(nodes, "plan_changes", return_value=[]), patch.object(nodes, "publish") as publish,
              patch.object(ap.api, "cli", side_effect=lambda *args: calls[args]),
              patch.object(rsi_refresh, "runtime_scripts", return_value=scripts) as bundle,
              patch.object(rsi_refresh, "render_candidate", return_value={"dev": "new"}),
              patch.object(rsi_refresh, "sync_watchdog") as wd):
            for trigger["cron_expression"] in ("0 * * * *", "0,30 * * * *"):
                for apply in (False, True):
                    with self.assertRaisesRegex(ValueError, "remote settings drifted"):
                        publisher.refresh(self.paths["root"], apply=apply, expected_release=scripts.parent.name)
            publish.assert_not_called()
            self.assertFalse(any(c.kwargs["apply"] for c in wd.call_args_list + bundle.call_args_list))
            self.assertEqual(ap.read(path), binding)

    def test_immutable_controller_rejects_tampering(self):
        tree = ap.install_controller(self.paths["root"])
        self.assertEqual(ap.install_controller(self.paths["root"]), tree)
        (tree / "tools" / "rsi.py").write_bytes(b"modified")
        with self.assertRaises(ValueError):
            ap.install_controller(self.paths["root"])

    def test_inspection_entry_accepts_only_pinned_intact_releases(self):
        tree = ap.install_controller(self.paths["root"])
        entry = tree / "tools/rsi_inspection.py"
        release = ap.runtime_bundle._version({"scripts/watchdog_runtime.py": b"pass"})
        target = self.home / "releases" / release
        (target / "scripts").mkdir(parents=True)
        (target / ".mtw-release").write_text(release, encoding="ascii")
        script = target / "scripts/watchdog_runtime.py"
        script.write_bytes(b"pass")
        rsi._atomic_json(self.home / "watchdog-binding.json", dict(self.state, release=release))
        self.assertEqual(rsi_inspection.resolve_script(entry, script.name), script)
        with self.assertRaises(ValueError):
            rsi_inspection.resolve_script(entry, "wizard.py")
        script.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            rsi_inspection.resolve_script(entry, script.name)

    def test_inspection_upgrade_keeps_fixed_online_profile_and_switches_local_binding(self):
        from zero_token_runner import sync_runner_binding
        binding = dict(self.state, agent="watch", runtime="rt", agent_name="Watchdog", instructions="fixed",
                       prompt="check", daemon="machine", runtime_profile="profile", command_name="python",
                       release="b" * 24, rsi_controller="a" * 24, autopilot="rule", trigger="trigger")
        scripts = self.home / "releases" / ("c" * 24) / "scripts"
        args = ap.bound_runner_args(self.home, binding, scripts, "watchdog_runtime.py")
        calls = {
            ("runtime", "profile", "list"): [{"id": "profile", "daemon_id": "machine", "command_name": "python",
                                             "enabled": True, "fixed_args": args}],
            ("agent", "get", "watch"): {"id": "watch", "name": "Watchdog", "workspace_id": "ws", "owner_id": "alice",
                                        "runtime_id": "rt", "permission_mode": "private", "max_concurrent_tasks": 1,
                                        "instructions": "fixed"},
            ("autopilot", "get", "rule"): {
                "autopilot": {"id": "rule", "project_id": "rsi-project", "workspace_id": "ws", "created_by_id": "alice",
                              "created_by_type": "member", "description": "check", "execution_mode": "run_only",
                              "assignee_id": "watch"},
                "triggers": [{"id": "trigger", "kind": "schedule", "cron_expression": "*/5 * * * *",
                              "timezone": "Asia/Shanghai", "enabled": True}]},
        }
        self.home.mkdir()
        with patch("builtins.print"):
            sync_runner_binding(self.home, self.state, scripts, lambda *cmd: calls[cmd], binding=binding,
                                binding_filename="watchdog-binding.json", runtime_script="watchdog_runtime.py",
                                bot_role="watchdog", title="Watchdog", label="watchdog", desired_cron="*/5 * * * *",
                                apply=True)
        updated = ap.read(self.home / "watchdog-binding.json")
        self.assertEqual(updated["release"], "c" * 24)
        self.assertEqual(ap.bound_runner_args(self.home, updated, scripts, "watchdog_runtime.py"), args)


class DispatchPauseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = {"workspace": "ws", "project": "p", "owner": "owner", "branch": "rsi",
                      "control_issue": "ctrl", "repository": "repo"}
        scope = ap.scope_digest(self.state)
        self.state["embedded"] = {"native_scope": scope, "dispatcher_agent": "dispatch",
                                  "pools": {"dev": [{"id": "dev"}]}, "issuebot_agent": {"id": "issue"}}
        nodes = ["dispatch", "dev", "issue"]
        grant = drain.admission_grant(self.state, nodes)
        binding = {**self.state, "scope": scope, "targets": {"admission": grant, "nodes": nodes}}
        self.publisher = SimpleNamespace(home=Path(tmp.name), run_id="run", binding=binding,
                                         state=self.state, authorize=Mock())
        self.workers = [{"id": n, "owner_id": "owner", "workspace_id": "ws", "status": "idle"} for n in nodes]
        self.meta = {"mtw_native_scope": scope, "mtw_dispatcher_id": "dispatch", "manual": "keep"}
        self.control = {"id": "ctrl", "workspace_id": "ws", "project_id": "p", "status": CONTROL_STATUS,
                        "description": control_description(scope), "metadata": self.meta}
        self.summary = {}
        self.rows = []
        self.now = 100
        self.enterContext(patch.object(drain.api, "cli", side_effect=self.api))
        self.enterContext(patch.object(drain.api, "issues", side_effect=lambda *args: self.rows))
        self.clock = self.enterContext(patch.object(drain, "time"))
        self.clock.monotonic.side_effect = self.clock.time.side_effect = lambda: self.now
        self.clock.sleep.side_effect = lambda seconds: setattr(self, "now", self.now + seconds)

    def api(self, *args):
        if args == ("issue", "get", "ctrl"):
            return copy.deepcopy(self.control)
        if args == ("agent", "get", "dispatch"):
            return {"instructions": drain.MARKER}
        if args == ("agent", "list"):
            return self.workers
        self.assertEqual(args[:2], ("issue", "metadata"))
        self.assertEqual(args[3:5], ("ctrl", "--key"))
        key = args[5]
        self.assertIn(key, [drain.PREFIX + wid for wid in ("dev", "issue")])
        if args[2] == "set":
            self.assertEqual(args[6:9], ("--type", "string", "--value"))
            self.meta[key] = args[9]
        else:
            self.assertEqual(args[2], "delete")
            del self.meta[key]

    def test_refresh_does_not_wait_for_active_work_or_handoffs(self):
        self.workers[1]["status"] = "working"
        self.rows = [{"assignee_id": "dev"}]
        initial = self.meta.copy()
        with drain.pause_dispatch(self.publisher, self.summary):
            self.assertEqual(self.summary["wait_seconds"], 0)
            self.clock.sleep.assert_not_called()
            drain.api.issues.assert_not_called()
            for worker in ("dev", "issue"):
                slots, until = drain.capacity(self.meta, self.meta["mtw_native_scope"], "dispatch", worker, 2, self.now)
                self.assertEqual(slots, 0)
                self.assertEqual(until, 100 + drain.LEASE_SECONDS)
                self.assertEqual(drain.capacity(self.meta, self.meta["mtw_native_scope"], "dispatch", worker, 2, until),
                                 (2, None))
            for lane in ("dev", "qa"):
                with self.assertRaises(ValueError), drain.installation_lock(self.publisher.home / (lane + "-pass")):
                    self.fail("concurrent dispatch during publication")
        self.assertEqual(self.meta, initial)
        self.assertEqual(self.summary["dispatch"], "restored")
        self.assertEqual(self.workers[1]["status"], "working")

    def test_merge_and_concurrent_dispatch_protection_restore_without_polling(self):
        self.meta[drain.MERGE_SLOT_KEY] = "finishing"
        with self.assertRaisesRegex(ValueError, "自动合并票据"), drain.pause_dispatch(self.publisher, self.summary):
            self.fail("merge in progress")
        self.assertEqual(self.meta.pop(drain.MERGE_SLOT_KEY), "finishing")
        initial = self.meta.copy()
        with drain.installation_lock(self.publisher.home / "qa-pass"):
            with self.assertRaises(ValueError), drain.pause_dispatch(self.publisher, self.summary):
                self.fail("dispatch in progress")
        self.assertEqual(self.meta, initial)
        self.assertEqual(self.summary["dispatch"], "restored")
        self.clock.sleep.assert_not_called()

    def test_lost_write_reply_restores_all_owned_limits(self):
        initial = self.meta.copy()
        def lost_reply(*args):
            out = self.api(*args)
            if args[:3] == ("issue", "metadata", "set") and args[5] == drain.PREFIX + "issue":
                raise RuntimeError("lost reply")
            return out
        drain.api.cli.side_effect = lost_reply
        with self.assertRaisesRegex(RuntimeError, "lost reply"), drain.pause_dispatch(self.publisher, {}):
            self.fail("incomplete pause")
        self.assertEqual(self.meta, initial)

    def test_failure_and_concurrent_operator_change_never_resume_another_pause(self):
        with self.assertRaisesRegex(ValueError, "publish failed"), drain.pause_dispatch(self.publisher, self.summary):
            self.meta[drain.PREFIX + "dev"] = "other-owner"
            self.meta["mtw_native_operator_hold"] = "manual"
            raise ValueError("publish failed")
        self.assertEqual(self.meta[drain.PREFIX + "dev"], "other-owner")
        self.assertEqual(self.meta["mtw_native_operator_hold"], "manual")
        self.assertNotIn(drain.PREFIX + "issue", self.meta)
        before = self.meta.copy()
        with self.assertRaises(ValueError), drain.pause_dispatch(self.publisher, {}):
            self.fail("operator pause must be honored")
        self.assertEqual(self.meta, before)
        del self.meta["mtw_native_operator_hold"]
        with self.assertRaises(ValueError), drain.pause_dispatch(self.publisher, {}):
            self.fail("existing limit must not be replaced")
        self.assertEqual(self.meta[drain.PREFIX + "dev"], "other-owner")
