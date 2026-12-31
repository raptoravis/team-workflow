import argparse
import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup as c
import setup_workflow as setup
import wizard
from multica_api import profile
import multica_api
from resources import Ledger


class Cleanup(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(profile.set, None)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        from repo_fixture import clone_fixture, seed_identity, use_host_capabilities, use_runtime_fixture
        use_host_capabilities(self)
        use_runtime_fixture(self)
        clone_fixture(self.repo)
        self.home = self.root / "controller" / ".multica" / "cache" / "test"
        args = argparse.Namespace(repo_dir=self.repo, state_dir=self.home, workspace="ws", project="p",
                                  member="alice", tech_lead="lead", branch=seed_identity()[1],
                                  qa_engines="codex", dev_engines="", review_engines="", verify_engines="")
        self.config = setup.install(args)
        self.node = self.config["agents"][0]
        self.node.update(agent_id="agent", role="Dispatchbot")
        self.config.update(installation_mode="admin", embedded={"dispatcher_agent":"agent"})
        self.account = "owner"
        self.workspace_role = "admin"
        self.config.update(owner="owner", bindings={self.node["agent_name"]: "runtime"})
        self.manifest = self.home / "local-node-alice.json"
        self.manifest.write_text(json.dumps(self.config), encoding="utf-8")
        (self.home / "native.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.remote = [dict(id="agent", name=self.node["agent_name"], owner_id="owner", runtime_id="runtime",
                            workspace_id="ws", instructions=setup.scope_marker(self.config, self.node["agent_name"], "dispatch"),
                            status="idle", permission_mode="private", archived_at=None)]
        self.labels = {"label": dict(id="label", name="mtw:type:bug")}
        self.autos = {"auto": dict(id="auto", title="QA intake p", project_id="p", description="owned intake",
                                  workspace_id="ws", created_by_type="member", created_by_id="owner",
                                  assignee_id="agent", execution_mode="run_only")}
        self.ledger = Ledger(self.home, self.config)
        self.ledger.record("label", "label", "mtw:type:bug")
        self.ledger.record("autopilot", "auto", "QA intake p", description="owned intake", assignee_id="agent", execution_mode="run_only")
        (self.home / "team.json").write_text(json.dumps(self.config), encoding="utf-8")
        self.calls = []
        self.all_issues = []
        self.fail_label = False
        self.args = argparse.Namespace(state_dir=str(self.home), repo_dir=str(self.repo), profile=None, apply=False)
        for name, value in (("cli", self.cli), ("check_scope", lambda cfg: None),
                            ("ensure_released", lambda project, agents: None), ("service_control", lambda *a, **kw: None)):
            mock = patch.object(c, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def cli(self, *args, **kwargs):
        self.calls.append(args)
        if args == ("workspace", "member", "list"):
            return [dict(user_id=self.account, role=self.workspace_role)]
        if args == ("user", "profile", "get"):
            return {"id": self.account}
        if args[:2] == ("agent", "list"):
            return copy.deepcopy(self.remote)
        if args[:2] == ("agent", "update"):
            next(a for a in self.remote if a["id"] == args[2])["permission_mode"] = "private"
            return {}
        if args[:2] == ("agent", "archive"):
            next(a for a in self.remote if a["id"] == args[2]).update(archived_at="now", status="archived")
            return {}
        if args[:2] == ("label", "list"):
            return list(self.labels.values())
        if args[:2] == ("label", "delete"):
            if self.fail_label:
                raise RuntimeError("temporary label deletion failure")
            self.labels.pop(args[2])
            return {}
        if args[:2] == ("autopilot", "list"):
            return {"autopilots": list(self.autos.values())}
        if args[:2] == ("autopilot", "get"):
            return {"autopilot": self.autos[args[2]]}
        if args[:2] == ("autopilot", "delete"):
            self.autos.pop(args[2])
            return {}
        if args[:2] == ("issue", "list"):
            return {"issues": self.all_issues, "has_more": False}
        raise AssertionError(args)

    def mutations(self):
        return [a for a in self.calls if a[1] in {"delete", "update", "archive", "set"}]

    def project_rsi_fixture(self):
        import project_rsi_cleanup as rsi
        from project_rsi_setup import CRON
        state = dict(self.config, control_issue="ctrl", autopilot_id="auto", set_id="default")
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf8")
        scope = rsi.scope_digest(state)
        binding = {k: state[k] for k in rsi.KEYS}
        binding.update(scope=scope, daemon="local", runtime_profile="private-profile",
                       command_name="python", fixed_args=["fixed"], cron=CRON, trigger="clock",
                       autopilot="scan-rule", agent="scanner", runtime="scanner-rt", instructions="scanner",
                       prompt="MTW_PROJECT_RSI " + scope,
                       engineer=dict(agent="repair", runtime="shared-general", rule="repair-rule",
                                     instructions="repair", prompt="MTW_PROJECT_RSI_REPAIR " + scope))
        (self.home / rsi.BINDING).write_text(json.dumps(binding), encoding="utf8")
        key = "c"*32
        root = self.home / rsi.CASES / key
        (root / "candidate").mkdir(parents=True)
        packet = dict(case=key, issue="one", candidate=str(root / "candidate"))
        (root / "context.json").write_text(json.dumps(packet), encoding="utf8")
        data = dict(scope=scope, cases={key: dict(packet=packet, issue="one", status="diagnosed")})
        (self.home / rsi.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        (self.home / rsi.HISTORY).write_text(json.dumps(dict(scope=scope)), encoding="utf8")
        for node, rid, title, name in ((binding, "scan-rule", rsi.TITLE, "mtw:RSI"),
                                       (binding["engineer"], "repair-rule", rsi.REPAIR_TITLE, "mtw:RSI-修复")):
            self.remote.append(dict(id=node["agent"], name=name, owner_id="owner", runtime_id=node["runtime"],
                                    workspace_id="ws", instructions=node["instructions"], status="idle",
                                    permission_mode="private"))
            self.autos[rid] = dict(id=rid, title=title, created_by_type="member", created_by_id="owner",
                                   assignee_type="agent", assignee_id=node["agent"], execution_mode="run_only",
                                   description=node["prompt"], workspace_id="ws", project_id="p", status="paused")
        profile = dict(id="private-profile", enabled=True, protocol_family="claude", daemon_id="local",
                       command_name="python", fixed_args=["fixed"], display_name="mtw-project-rsi-" + scope)
        trigger = dict(id="clock", autopilot_id="scan-rule", enabled=True, kind="schedule", timezone="Asia/Shanghai",
                       cron_expression=CRON)

        def api(*args, **kwargs):
            if args[:2] in (("agent", "tasks"), ("autopilot", "runs")):
                return [] if args[0] == "agent" else dict(runs=[])
            if args[:3] == ("autopilot", "get", "scan-rule"):
                return dict(autopilot=self.autos["scan-rule"], triggers=[trigger])
            if args[:2] == ("autopilot", "update"):
                self.autos[args[2]]["status"] = args[-1]
                return {}
            if args == ("runtime", "profile", "list"):
                return [dict(profile)]
            if args == ("runtime", "profile", "update", "private-profile", "--disabled"):
                profile["enabled"] = False
                return {}
            return self.cli(*args, **kwargs)

        self.enterContext(patch.object(c, "cli", side_effect=api))
        return root, profile

    def test_disabled_project_rsi_is_inventoried_and_retired_with_cache(self):
        root, profile = self.project_rsi_fixture()
        c.cleanup(self.args)
        self.assertFalse(self.mutations())
        self.assertTrue(root.exists())
        self.assertTrue(profile["enabled"])
        self.autos["scan-rule"]["status"] = "active"
        self.args.apply = True
        c.cleanup(self.args)
        self.assertFalse(profile["enabled"])
        self.assertFalse(self.home.exists())
        self.assertFalse(self.autos)
        self.assertEqual({a["id"] for a in self.remote if a.get("archived_at")}, {"agent", "repair", "scanner"})

    def test_rsi_busy_or_changed_resources_and_unknown_files_prevent_removal(self):
        root, profile = self.project_rsi_fixture()
        self.args.apply = True
        for target, change in ((self.remote[-1], dict(status="working")), (profile, dict(daemon_id="foreign")),
                               (self.autos["repair-rule"], dict(assignee_id="other"))):
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(ValueError):
                c.cleanup(self.args)
        (root / "candidate" / "unrelated.txt").write_text("preserve", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "未知 RSI"):
            c.cleanup(self.args)
        self.assertFalse(self.mutations())
        self.assertTrue(profile["enabled"])
        self.assertTrue(root.exists())

    def test_cleanup_rejects_member_other_admin_and_revoked_owner(self):
        for account, role in (("other", "admin"), ("other", "owner"), ("owner", "member"), ("owner", "guest")):
            self.account, self.workspace_role = account, role
            for self.args.apply in (False, True):
                with self.subTest(account=account, role=role, apply=self.args.apply), self.assertRaises(ValueError):
                    c.cleanup(self.args)
        self.assertFalse(self.mutations())
        self.assertTrue(self.manifest.exists())

    def test_forged_local_owner_cannot_delete_remote_installation(self):
        self.account = "other"
        for path in (self.manifest, self.home / "native.json", self.home / "team.json", self.home / "resources.json"):
            data = json.loads(path.read_text(encoding="utf8"))
            data["owner"] = self.account
            path.write_text(json.dumps(data), encoding="utf8")
        self.args.apply = True
        with self.assertRaisesRegex(ValueError, "Dispatch 归属"):
            c.cleanup(self.args)
        self.assertFalse(self.mutations())

    def test_revocation_before_apply_and_foreign_rule_block_all_changes(self):
        self.args.apply = True
        def revoke(*a):
            plan = original(*a)
            self.workspace_role = "member"
            return plan
        original = c.build_plan
        with patch.object(c, "build_plan", side_effect=revoke), self.assertRaises(ValueError):
            c.cleanup(self.args)
        self.workspace_role = "admin"
        self.autos["auto"]["created_by_id"] = "other"
        with self.assertRaises(ValueError):
            c.cleanup(self.args)
        self.assertFalse(self.mutations())

    def test_preview_has_no_mutations_and_removes_nothing(self):
        before = {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        wizard.main(["--mode", "cleanup", "--state-dir", str(self.home), "--non-interactive"])
        self.assertEqual(self.mutations(), [])
        self.assertEqual(before, {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
        self.assertTrue(Path(self.node["working_directory"]).exists())

    def test_apply_removes_owned_resources_worktree_and_cache(self):
        self.args.apply = True
        self.autos["other"] = dict(id="other", title="Business reminder")
        self.labels["other"] = dict(id="other", name="Business label")
        c.cleanup(self.args)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.home.parent.parent.exists())
        self.assertFalse(Path(self.node["working_directory"]).exists())
        self.assertEqual(set(self.labels), {"other"})
        self.assertEqual(set(self.autos), {"other"})
        self.assertEqual(self.remote[0]["archived_at"], "now")
        self.assertTrue((self.repo / ".git").is_dir())
        c.cleanup(self.args)  # A second cleanup is a no-op, without remote calls.

    def test_failed_delete_preserves_cache_and_resume_does_not_repeat_archive(self):
        self.args.apply = True
        self.fail_label = True
        with self.assertRaisesRegex(RuntimeError, "temporary"):
            c.cleanup(self.args)
        self.assertTrue((self.home / "cleanup-state.json").is_file())
        self.assertTrue(self.manifest.is_file())
        self.assertTrue(Path(self.node["working_directory"]).exists())
        self.fail_label = False
        c.cleanup(self.args)
        self.assertEqual(sum(a[:2] == ("agent", "archive") for a in self.calls), 1)
        self.assertFalse(self.home.exists())

    def test_control_issue_deletion_accepts_current_cli_not_found_on_readback(self):
        self.ledger.record("control_issue", "control", "Native dispatch", description="owned")
        control = dict(id="control", project_id="p", title="Native dispatch", description="owned", creator_type="member", creator_id="owner")
        base = self.cli
        deleted = []

        def backend(*args, **kwargs):
            if args[:2] == ("issue", "get"):
                if deleted:
                    raise RuntimeError("('issue', 'get'): The requested resource was not found. "
                                       "Check the ID, or run the matching `list` command.")
                return control
            if args[:2] == ("issue", "runs"):
                return []
            if args[:2] == ("issue", "delete"):
                deleted.append(args[2])
                return {}
            return base(*args, **kwargs)

        self.args.apply = True
        with patch.object(c, "cli", side_effect=backend):
            c.cleanup(self.args)
        self.assertEqual(deleted, ["control"])
        self.assertFalse(self.home.exists())

    def test_control_issue_read_errors_preserve_cache(self):
        self.ledger.record("control_issue", "control", "Native dispatch", description="owned")
        base = self.cli
        cases = [
            ("issue deadbeef not found", [], False),
            ("The requested resource was not found.", [], False),
            ("The requested resource was not found.", [dict(id="control")], True),
            ("permission denied", [], True),
            ("network timeout", [], True),
            ("model not found", [], True),
        ]
        for message, issues, fails in cases:
            with self.subTest(message=message, issues=issues):
                self.all_issues = issues

                def backend(*args, **kwargs):
                    if args[:2] == ("issue", "get"):
                        raise RuntimeError(message)
                    return base(*args, **kwargs)

                with patch.object(c, "cli", side_effect=backend):
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, message):
                            c.cleanup(self.args)
                    else:
                        c.cleanup(self.args)
                self.assertTrue(self.home.exists())
                self.assertEqual(self.mutations(), [])

    def test_dirty_worktree_blocks_every_mutation(self):
        Path(self.node["working_directory"], "work.txt").write_text("unsaved")
        self.args.apply = True
        with self.assertRaisesRegex(ValueError, "Uncommitted"):
            c.cleanup(self.args)
        self.assertEqual(self.mutations(), [])
        self.assertTrue(self.home.exists())

    def test_same_name_different_agent_id_is_never_deleted(self):
        self.remote[0]["id"] = "replacement"
        self.args.apply = True
        with self.assertRaisesRegex(ValueError, "ID changed"):
            c.cleanup(self.args)
        self.assertEqual(self.mutations(), [])

    def test_explicit_target_mismatch_is_rejected(self):
        from repo_fixture import seed
        self.args.repo_dir = str(seed())
        self.args.apply = True
        with self.assertRaisesRegex(ValueError, "Explicit target repository differs"):
            c.cleanup(self.args)
        self.assertTrue(self.home.exists())
        self.assertEqual(self.mutations(), [])

    def test_busy_run_and_unreleased_assignment_block_cleanup(self):
        self.remote[0]["status"] = "running"
        with self.assertRaisesRegex(ValueError, "unfinished run"):
            c.cleanup(self.args)
        self.remote[0]["status"] = "idle"
        with patch.object(c, "ensure_released", side_effect=ValueError("unfinished assignment")):
            with self.assertRaisesRegex(ValueError, "unfinished assignment"):
                c.cleanup(self.args)
        self.assertEqual(self.mutations(), [])

    def test_labels_shared_with_other_projects_are_preserved(self):
        self.all_issues = [dict(id="foreign", project_id="other", labels=[{"id": "label"}])]
        with self.assertRaisesRegex(ValueError, "another project"):
            c.cleanup(self.args)
        self.assertEqual(self.mutations(), [])

    def test_global_resources_still_used_by_another_bot_set_are_preserved(self):
        other = copy.deepcopy(self.remote[0])
        other.update(id="another-set", name="QA-alice-office")
        other["instructions"]=setup.scope_marker(self.config,other["name"],"qa")
        self.remote.append(other)
        self.args.apply=True
        with self.assertRaisesRegex(ValueError,"Other bot sets"):
            c.cleanup(self.args)
        self.assertEqual(self.mutations(),[])
        self.assertTrue(self.home.exists())

    def test_member_set_cleanup_does_not_delete_another_sets_nodes_or_resources(self):
        home=self.home.parent/"test--second"
        args=argparse.Namespace(repo_dir=self.repo,state_dir=home,workspace="ws",project="p",member="alice",tech_lead="lead",
                                branch=self.config["branch"],qa_engines="",dev_engines="codex",review_engines="",verify_engines="",postfix="-second")
        config = setup.install(args)
        node_ = config["agents"][0]
        node_["agent_id"] = "second"
        config.update(owner="owner",bindings={node_["agent_name"]:"runtime"})
        (home/"local-node-alice.json").write_text(json.dumps(config),encoding="utf-8")
        other=dict(id="second",name=node_["agent_name"],owner_id="owner",runtime_id="runtime",status="idle",permission_mode="private",
                   instructions=Path(node_["instructions"]).read_text(encoding="utf-8"),archived_at=None)
        self.remote.append(other)
        for apply in (False, True):
            with self.assertRaisesRegex(ValueError, "原安装管理员"):
                c.cleanup(argparse.Namespace(state_dir=str(home),repo_dir=str(self.repo),profile=None,apply=apply))
        self.assertTrue(home.exists())
        self.assertFalse(self.mutations())
        self.assertTrue(self.home.exists())
        self.assertIsNone(self.remote[0]["archived_at"])
        self.assertTrue(self.labels)
        self.assertTrue(self.autos)

    def test_unknown_cache_files_and_legacy_inventory_are_not_silently_lost(self):
        note = self.home / "notes.md"
        note.write_text("user notes")
        with self.assertRaisesRegex(ValueError, "Unrecognized cache"):
            c.cleanup(self.args)
        note.unlink()
        (self.home / "resources.json").unlink()
        with self.assertRaisesRegex(ValueError, "lacks resources"):
            c.cleanup(self.args)
        self.assertTrue(self.home.exists())
        self.assertEqual(self.mutations(), [])

    def test_unconfirmed_creation_prevents_cache_loss(self):
        self.ledger.begin("label", "unknown-create-response")
        self.args.apply = True
        with self.assertRaisesRegex(ValueError, "Unconfirmed"):
            c.cleanup(self.args)
        self.assertTrue(self.home.exists())
        self.assertEqual(self.mutations(), [])

    def test_repurposed_autopilot_is_not_deleted(self):
        self.autos["auto"]["description"] = "Now a different business automation"
        with self.assertRaisesRegex(ValueError, "repurposed"):
            c.cleanup(self.args)
        self.assertEqual(self.mutations(), [])

    def test_only_merged_managed_local_branches_are_deleted(self):
        branch = "mtw/" + self.node["local_name"] + "/fix-test"
        setup.git(self.repo, "branch", branch, "HEAD")
        original = c.git
        def unmerged(repo, *args):
            if args[:2] == ("merge-base", "--is-ancestor"):
                raise RuntimeError("not merged")
            return original(repo, *args)
        self.args.apply = True
        with patch.object(c, "git", side_effect=unmerged):
            with self.assertRaisesRegex(ValueError, "Unmerged"):
                c.cleanup(self.args)
        self.assertEqual(self.mutations(), [])
        c.cleanup(self.args)
        self.assertEqual(setup.git(self.repo, "branch", "--list", branch), "")

    def test_sibling_cache_is_preserved(self):
        other = self.home.parent / "other-project"
        other.mkdir()
        note = other / "notes.txt"
        note.write_text("other installation")
        log = self.home.parent / "native-health-tests.log"
        log.write_text("shared")
        self.args.apply = True
        c.cleanup(self.args)
        self.assertEqual(note.read_text(), "other installation")
        self.assertEqual(log.read_text(), "shared")

    def test_last_set_previews_then_removes_test_logs_and_multica(self):
        container = self.home.parent.parent
        (container / ".gitignore").write_bytes(b"cache/\r\n")
        logs = [self.home.parent / name for name in c.TEST_LOGS]
        for log in logs:
            log.write_text("test output")
        output = io.StringIO()
        with redirect_stdout(output):
            c.cleanup(self.args)
        self.assertIn("native-health-tests.log", output.getvalue())
        self.assertIn(f"Remove empty directory {container}\n", output.getvalue())
        self.assertTrue(all(log.exists() for log in logs))
        self.assertTrue(self.manifest.exists())
        self.assertFalse(self.mutations())
        self.args.apply = True
        c.cleanup(self.args)
        self.assertFalse(container.exists())
        self.assertTrue(container.parent.is_dir())

    def test_locked_parent_log_restores_ownership_for_authorized_retry(self):
        log = self.home.parent / "issue-workspace-tests.log"
        log.write_text("test output")
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == log:
                raise PermissionError("locked test log")
            return unlink(path, *args, **kwargs)

        self.args.apply = True
        with patch.object(Path, "unlink", locked), self.assertRaisesRegex(PermissionError, "locked test log"):
            c.cleanup(self.args)
        self.assertTrue(self.manifest.exists())
        self.calls.clear()
        args = ["--mode", "cleanup", "--state-dir", str(self.home), "--non-interactive", "--set", "default"]
        wizard.main(args)
        self.assertTrue(log.is_file())
        wizard.main(args + ["--apply"])
        self.assertFalse(self.home.parent.parent.exists())
        self.assertIn(("workspace", "member", "list"), self.calls)

    def test_preserve_custom_files_and_log_named_directory(self):
        cache = self.home.parent
        custom = cache / "private-tests.log"
        custom.write_text("user data")
        nested = cache / "settings-wizard-tests.log"
        nested.mkdir()
        self.args.apply = True
        c.cleanup(self.args)
        self.assertEqual(custom.read_text(), "user data")
        self.assertTrue(nested.is_dir())
        custom.unlink()
        c.cleanup(self.args)
        self.assertTrue(nested.is_dir())

    def test_custom_parent_ignore_is_preserved(self):
        ignore = self.home.parent.parent / ".gitignore"
        ignore.write_text("custom/\n")
        self.args.apply = True
        c.cleanup(self.args)
        self.assertFalse(self.home.parent.exists())
        self.assertEqual(ignore.read_text(), "custom/\n")

    def test_preserve_redirected_test_log(self):
        log = self.home.parent / "settings-legacy-tests.log"
        target = self.root / "outside.txt"
        target.write_text("preserve")
        try:
            log.symlink_to(target)
        except OSError as error:
            self.skipTest(str(error))
        self.args.apply = True
        c.cleanup(self.args)
        self.assertTrue(log.is_symlink())
        self.assertEqual(target.read_text(), "preserve")

    def test_partial_cache_removal_restores_records_for_retry(self):
        (self.home / "watchdog-binding.json").write_text("{}", encoding="utf-8")
        (self.home / "watchdog-run.json").write_text("{}", encoding="utf-8")
        def locked(path):
            (path / "local-node-alice.json").unlink()
            (path / "resources.json").unlink()
            raise OSError("locked log")
        self.args.apply = True
        with patch.object(c.shutil, "rmtree", side_effect=locked):
            with self.assertRaisesRegex(OSError, "locked log"):
                c.cleanup(self.args)
        self.assertTrue(self.manifest.is_file())
        self.assertTrue((self.home / "resources.json").is_file())
        self.assertTrue((self.home / "cleanup-state.json").is_file())
        c.cleanup(self.args)
        self.assertFalse(self.home.exists())

    def test_only_created_workflow_is_unbound_and_deleted(self):
        self.ledger.record("workflow", "workflow", "QA-Dev-Verify p", restore="default")
        workflows = {"workflow": dict(id="workflow", name="QA-Dev-Verify p", workspace_id="ws", project_ids=["p"], owner_id="owner")}
        bound = ["workflow"]
        base = self.cli
        changes = []
        def backend(*args, **kwargs):
            if args[:2] == ("workflow", "list"):
                return list(workflows.values())
            if args[:2] == ("workflow", "get"):
                return workflows[args[2]]
            if args[:2] == ("workflow", "delete"):
                changes.append(args)
                workflows.pop(args[2])
                return {}
            if args[:3] == ("project", "workflow", "get"):
                return dict(uses_default=bound[0]=="default", workflow={"id":bound[0]})
            if args[:3] == ("project", "workflow", "set"):
                if "--dry-run" not in args:
                    changes.append(args)
                    bound[0] = args[4]
                return {}
            return base(*args, **kwargs)
        self.args.apply = True
        with patch.object(c, "cli", side_effect=backend):
            c.cleanup(self.args)
        self.assertEqual(bound[0], "default")
        self.assertEqual(len(changes), 2)
        self.assertFalse(workflows)

    def test_unpublished_testbot_detached_commit_preserves_worktree(self):
        import hashlib
        key = hashlib.sha256(f"{setup.common(self.repo)}|{self.config['workspace']}|{self.config['project']}".encode()).hexdigest()[:12]
        local = "test-alice-pc-cd"
        wt = self.repo.parent / f"wt-{key}-{local}"
        branch = self.config["branch"]
        setup.worktree(self.repo, wt, f"refs/remotes/origin/{branch}")
        setup.git(wt, "config", "user.name", "Testbot fixture")
        setup.git(wt, "config", "user.email", "testbot@example.com")
        (wt / "specs").mkdir()
        (wt / "specs" / "smoke.md").write_text("# smoke\n", encoding="utf-8")
        setup.git(wt, "add", "specs/smoke.md")
        setup.git(wt, "commit", "-m", "test(mtw): unpublished test asset")
        node = dict(agent_name="mtw:Test-alice-pc-cd", local_name=local, role="Testbot", working_directory=str(wt))
        with self.assertRaisesRegex(ValueError, "Unpublished Testbot commit"):
            c.node_paths(self.config, [node])

    def test_apply_stops_and_removes_scoped_local_server_dir(self):
        import doki_local_server
        wt_root = self.repo.parent
        server_dir = wt_root / ".mtw-local-server"
        (server_dir / "logs").mkdir(parents=True)
        (server_dir / "state.json").write_text('{"version":1,"instances":{}}', encoding="utf-8")
        stopped_roots = []
        with patch.object(doki_local_server, "stop", side_effect=lambda *a, **kw: stopped_roots.append(kw.get("root_override"))):
            # Preview does NOT stop or remove .mtw-local-server
            c.cleanup(self.args)
            self.assertEqual(stopped_roots, [])
            self.assertTrue(server_dir.exists())
            # Apply stops and removes .mtw-local-server
            self.args.apply = True
            c.cleanup(self.args)
        self.assertEqual(stopped_roots, [server_dir])
        self.assertFalse(server_dir.exists())


class ResourceLedger(unittest.TestCase):
    def test_creation_intent_survives_lost_response_until_exact_id_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = dict(workspace="ws", project="p", repository="origin", repo_dir="repo", owner="owner")
            ledger = Ledger(Path(tmp), config)
            ledger.begin("label", "name")
            with self.assertRaises(ValueError):
                ledger.record("label", None, "name")
            with self.assertRaisesRegex(ValueError, "Unconfirmed"):
                ledger.require_resolved()
            ledger.record("label", "verified-id", "name")
            ledger.require_resolved()
            self.assertEqual(json.loads(ledger.path.read_text(encoding="utf-8"))["pending"], [])

    def test_autopilot_delete_does_not_pass_unsupported_output_flag(self):
        with patch.object(multica_api.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "Autopilot deleted.\n"
            result = multica_api.cli("autopilot", "delete", "id", json_output=False)
            self.assertEqual(result, "Autopilot deleted.")
            self.assertNotIn("--output", run.call_args.args[0])

    def test_exact_ids_persist_and_scope_cannot_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = dict(workspace="ws", project="p", repository="origin", repo_dir="repo", owner="owner")
            ledger = Ledger(Path(tmp), config)
            ledger.record("label", "id", "name")
            ledger.record("label", "id", "name")
            data = json.loads(ledger.path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["created"]), 1)
            with self.assertRaises(ValueError):
                Ledger(Path(tmp), dict(config, project="other"))
            with self.assertRaises(ValueError):
                ledger.record("label", "id", "renamed")
