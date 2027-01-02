import copy
import json
import io
import argparse
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import multica_api as api
import provision
import wizard as w
import model_settings
import task_environment
import issue_views
import resource_prefix
import execution_environment as execution
import setup_workflow as setup
from dispatch_snapshot import read_config
import node
from native_autopilots import dispatch_specs, legacy_scan_spec
from setup_workflow import WORKFLOW_VERSION, scope_marker, repository_id
from setup_workflow import bot_name, git, machine_name


def run_wizard(args):
    # Existing installation scenarios explicitly represent a member choice.
    if not any(flag in args for flag in ("--new-set", "--set", "--reuse")):
        args = [*args, "--reuse"]
    if not any(flag in args for flag in ("--mode", "--team")):
        args = [*args, "--mode", "member"]
    # Existing installation fixtures explicitly opt into the historical template.
    def option(name, default):
        return args[args.index(name) + 1] if name in args else default
    cache = Path(option("--state-dir", str(Path(option("--repo-dir", ".")) / ".multica")))
    if "--new-set" in args and option("--set", "default") != "default":
        cache = cache.with_name(cache.name + "--" + option("--set", "default"))
    if (not any(a == "--postfix" or a.startswith("--postfix=") for a in args)
            and not list(cache.glob("local-node-*.json*")) and not (cache / "native.json").exists()
            and "--node-postfix" not in args):
        args = [*args, "--postfix=-{machine}-{engine}"]
    if "--roles" in args and "verify=" in option("--roles", "") and "--verify-commit" not in args:
        args = [*args, "--verify-commit", "deny", "--verify-push", "deny", "--verify-merge", "deny"]
    return w.main(args)


class Discovery(unittest.TestCase):
    def test_roster_refresh_replaces_preview_limits_and_rejects_changed_identity(self):
        cfg = dict(workspace="ws", project="p", tech_lead="lead", repository="github.com/example/app",
                   branch="dev", workflow_version=WORKFLOW_VERSION)
        name = "mtw:Dev-member"
        old = dict(id="worker", name=name, owner_id="member", runtime_id="rt", max_concurrent_tasks=4,
                   instructions=f"Project `p`\n节点 `{name}`\nMTW_NATIVE_CONCURRENCY 4\n"
                   + scope_marker(cfg, name, "dev"))
        fresh = dict(old, max_concurrent_tasks=3,
                     instructions=old["instructions"].replace("MTW_NATIVE_CONCURRENCY 4", "MTW_NATIVE_CONCURRENCY 3"))
        reads = []

        def read(*args):
            reads.append(args)
            return copy.deepcopy(fresh)

        refreshed = w.refresh_roster_agents(cfg, [old], read)
        self.assertEqual(reads, [("agent", "get", "worker")])
        self.assertEqual(refreshed[0]["max_concurrent_tasks"], 3)
        self.assertEqual(old["max_concurrent_tasks"], 4)
        self.assertEqual(w.roster(cfg, refreshed, {})["dev"], ["worker"])
        fresh["instructions"] = old["instructions"]
        with self.assertRaisesRegex(ValueError, "并发配置与指令不匹配"):
            w.roster(cfg, w.refresh_roster_agents(cfg, [old], read), {})
        for field in ("id", "owner_id", "runtime_id", "name"):
            with self.subTest(field=field):
                changed = dict(fresh, **{field: "changed"})
                with self.assertRaisesRegex(ValueError, "身份在预览后发生变化"):
                    w.refresh_roster_agents(cfg, [old], lambda *args: changed)

    def test_member_auto_merge_default_requires_matching_control_and_preserves_choices(self):
        from native_contract import control_description, scope_digest
        scope = dict(owner="me", member="alex", set_id="default", workspace="ws", project="p",
                     profile=None, repository="github.com/example/app", branch="main")
        digest = scope_digest(scope)
        meta = dict(mtw_native_scope=digest, mtw_dispatcher_id="dispatch",
                    mtw_native_merge_policy=json.dumps({"merge_policy": "auto"}))
        item = dict(id="control", project_id="p", description=control_description(digest),
                    status="cancelled", assignee_id=None, creator_type="member", creator_id="admin", metadata=meta)
        agents = [dict(id="dispatch", owner_id="admin")]
        def read(*args):
            self.assertEqual(args, ("issue", "get", "control"))
            return item
        with patch("workflow_admin.project_issues", return_value=[item]):
            self.assertEqual(w.member_control_merge_policy(scope, agents, read), "auto")
            self.assertTrue(w.member_auto_merge_default(scope, agents, read))
            self.assertFalse(w.member_auto_merge_default(scope, [dict(id="dispatch", owner_id="other")], read))
            item["metadata"]["mtw_native_merge_policy"] = json.dumps({"merge_policy": "manual"})
            self.assertEqual(w.member_control_merge_policy(scope, agents, read), "manual")
            self.assertFalse(w.member_auto_merge_default(scope, agents, read))
        args = argparse.Namespace(verify_commit="allow", verify_push="allow", verify_merge=None)
        fresh = w.select_verify_git(args, {}, scope, default_merge=True, default_ci_branch="auto")
        self.assertEqual(fresh["merge"], "allow")
        self.assertEqual(fresh["ci_branch"], "auto")
        self.assertEqual(fresh["optimization"], {"commit": "deny", "push": "deny", "merge": "deny"})
        args.verify_merge = "deny"
        manual_merge = w.select_verify_git(args, {}, scope, default_merge=True, default_ci_branch="auto")
        self.assertEqual((manual_merge["merge"], manual_merge["ci_branch"]), ("deny", "manual"))
        args.verify_ci_branch = "deny"
        self.assertEqual(w.select_verify_git(args, {}, scope, default_merge=True, default_ci_branch="auto")["ci_branch"], "deny")
        args.verify_ci_branch = None
        args.verify_push = "deny"
        self.assertEqual(w.select_verify_git(args, {}, scope, default_merge=True, default_ci_branch="auto")["ci_branch"], "deny")
        args.verify_push = "allow"
        args.verify_merge = None
        saved = dict(fresh, merge="deny", ci_branch="deny")
        preserved = w.select_verify_git(args, {"verify_git_authorization": saved}, scope,
                                        default_merge=True, default_ci_branch="auto")
        self.assertEqual((preserved["merge"], preserved["ci_branch"]), ("deny", "deny"))

    def test_member_online_merge_checks_scope_identity_and_consistency(self):
        from setup_workflow import WORKFLOW_VERSION, scope_marker
        scope = dict(owner="me", member="alex", set_id="default", workspace="ws", project="p",
                     profile=None, repository="github.com/example/app", branch="main")
        agent = dict(id="a", name="mtw:Verify-alex", owner_id="me", runtime_id="rt", max_concurrent_tasks=3)
        agent["instructions"] = (
            scope_marker(dict(scope, workflow_version=WORKFLOW_VERSION), agent["name"], "verify")
            + "\nMTW_VERIFY_MERGE allow\nMTW_VERIFY_BRANCH_CI auto\nMTW_NATIVE_CONCURRENCY 3"
        )
        old = dict(scope, verify_git_authorization=dict(scope=scope, merge="deny", ci_branch="deny"),
                   bindings={agent["name"]: "rt"},
                   agents=[dict(role="Verifybot", agent_id="a", agent_name=agent["name"])])
        self.assertEqual(w.member_online_merge(old, scope, lambda *a: agent), "allow")
        self.assertEqual(w.member_online_ci_branch(old, scope, lambda *a: agent), "auto")
        self.assertEqual(w.member_online_concurrency(old, scope, {"verify": {"codex": "rt"}}, {"verify": None}, lambda *a: agent),
                         {"verify": 3})
        for change in ({"owner_id": "other"}, {"runtime_id": "other"},
                       {"instructions": agent["instructions"] + "\nMTW_VERIFY_MERGE deny"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                w.member_online_merge(old, scope, lambda *a: dict(agent, **change))
        for change in ({"owner_id": "other"}, {"runtime_id": "other"},
                       {"instructions": agent["instructions"] + "\nMTW_VERIFY_BRANCH_CI deny"}):
            with self.subTest(ci_change=change), self.assertRaises(ValueError):
                w.member_online_ci_branch(old, scope, lambda *a: dict(agent, **change))
        with self.assertRaises(ValueError):
            w.member_online_concurrency(old, scope, {"verify": {"codex": "rt"}}, {"verify": None},
                                        lambda *a: dict(agent, max_concurrent_tasks=1))
        self.assertIsNone(w.member_online_merge(old, dict(scope, branch="other"), lambda *a: agent))
        self.assertIsNone(w.member_online_ci_branch(old, dict(scope, branch="other"), lambda *a: agent))
        self.assertEqual(w.member_online_concurrency(old, dict(scope, branch="other"), {"verify": {"codex": "rt"}}, {"verify": None}, lambda *a: agent), {})

    def test_member_optimization_sync_honors_scope_and_per_action_consensus(self):
        from native_contract import OPTIMIZATION_GRANT
        scope = dict(owner="me", member="alex", set_id="default", workspace="ws", project="p",
                     profile=None, repository="github.com/example/app", branch="main")
        old = dict(scope, verify_git_authorization=dict(scope=scope), agents=[], bindings={})
        granted = dict(commit="allow", push="allow", merge="allow")
        actions = tuple(granted)
        agents = {}
        for aid in ("a", "b"):
            name = "mtw:Verify-" + aid
            marker = scope_marker(dict(scope, workflow_version=WORKFLOW_VERSION), name, "verify")
            old["agents"].append(dict(role="Verifybot", agent_id=aid, agent_name=name))
            old["bindings"][name] = "rt"
            agents[aid] = dict(id=aid, name=name, owner_id="me", runtime_id="rt", workspace_id="ws",
                               instructions=marker + "\n" + OPTIMIZATION_GRANT + json.dumps(granted))
        def live(*args):
            return agents[args[-1]]
        self.assertEqual(w.member_online_optimization(old, scope, live, actions), granted)
        self.assertIsNone(w.member_online_optimization(old, dict(scope, branch="other"), live, actions))
        self.assertIsNone(w.member_online_optimization(old, scope, live, ()))
        b = agents["b"]
        line = b["instructions"].splitlines()[0]
        for change in (dict(owner_id="other"), dict(workspace_id="other"), dict(archived_at="yesterday"),
                       dict(runtime_id="other"), dict(instructions=b["instructions"] + "\n" + OPTIMIZATION_GRANT + "{}"),
                       dict(instructions=line + "\n" + OPTIMIZATION_GRANT + '{"merge":"allow"}')):
            with self.subTest(change=change), patch.dict(b, change), self.assertRaises(ValueError):
                w.member_online_optimization(old, scope, live, actions)
        b["instructions"] = line + "\n" + OPTIMIZATION_GRANT + json.dumps(dict(granted, merge="deny"))
        with self.assertRaisesRegex(ValueError, "--verify-optimization-merge"):
            w.member_online_optimization(old, scope, live, actions)
        self.assertEqual(w.member_online_optimization(old, scope, live, ("commit", "push")),
                         dict(commit="allow", push="allow"))
        for agent in agents.values():
            agent["instructions"] = agent["instructions"].splitlines()[0]
        self.assertEqual(w.member_online_optimization(old, scope, live, actions), dict.fromkeys(actions, "deny"))

    def test_admin_merge_choice_and_upgrade_defaults(self):
        team = dict(repository="github.com/example/app", branch="main", workspace="ws", project="p")
        def select(old, answer=None, requested=None, transfer=None):
            args = argparse.Namespace(scan_publish="deny", merge_policy=requested, ci_mode="strict", ci_checks=None)
            with patch("builtins.input", return_value=answer) as prompt:
                w.select_admin_options(args, team, "owner", old, answer is not None, transfer)
                if answer is None or requested:
                    prompt.assert_not_called()
            return args.merge_policy
        self.assertEqual(select({}), "auto")
        self.assertEqual(select({}, ""), "auto")
        self.assertEqual(select({}, "2"), "manual")
        self.assertEqual(select({"embedded": {"merge_policy": "manual"}}, ""), "manual")
        self.assertEqual(select({"agents": []}), "manual")
        self.assertEqual(select({}, transfer={}), "manual")
        self.assertEqual(select({}, transfer={"merge_policy": "auto"}), "auto")
        self.assertEqual(select({"merge_policy": "manual"}, "", "auto"), "auto")
        with self.assertRaises(ValueError):
            select({"merge_policy": "invalid"})

    def test_verify_git_interactive_choice_and_scope_isolation(self):
        args = argparse.Namespace(verify_commit=None, verify_push=None, verify_merge=None)
        scope = dict(owner="me", member="alex", set_id="default", workspace="ws", project="p",
                     profile=None, repository="github.com/example/app", branch="main")
        with patch("builtins.input", side_effect=["", "1", "2", "1"]):
            decision = w.select_verify_git(args, {}, scope, True)
        with self.assertRaises(w.ChoiceRequired):
            w.select_verify_git(args, {"dev_git_authorization": dict(decision, push="allow")}, scope)
        self.assertEqual((decision["commit"], decision["push"], decision["merge"]), ("allow", "deny", "allow"))
        self.assertEqual(decision["ci_branch"], "deny")
        args.verify_ci_branch = "auto"
        granted = w.select_verify_git(args, {"verify_git_authorization":decision}, scope)
        args.verify_ci_branch = None
        self.assertEqual(w.select_verify_git(args, {"verify_git_authorization":granted}, scope)["ci_branch"], "auto")
        self.assertEqual(decision["ci_branch"], "deny")
        legacy = dict(decision)
        del legacy["merge"]
        with self.assertRaises(w.ChoiceRequired):
            w.select_verify_git(args, {"verify_git_authorization": legacy}, scope)
        args.verify_merge = "deny"
        self.assertEqual(w.select_verify_git(args, {"verify_git_authorization": legacy}, scope)["merge"], "deny")
        args.verify_merge = None
        for key in scope:
            with self.subTest(field=key), self.assertRaises(w.ChoiceRequired):
                w.select_verify_git(args, {"verify_git_authorization": decision}, dict(scope, **{key: "other"}))
        with self.assertRaises(w.ChoiceRequired):
            w.select_verify_git(args, {"verify_git_authorization": dict(decision, push=True)}, scope)

    def test_verify_git_remote_instructions_must_match(self):
        agent = dict(id="id", name="mtw:Dev-me", runtime_id="rt", owner_id="me", instructions="stale")
        with patch.object(provision, "cli", return_value=agent), self.assertRaisesRegex(ValueError, "read-back"):
            provision.verify_arguments("id", "mtw:Dev-me", "rt", None, "me", instructions="new")

    def test_postfix_requires_choice_and_does_not_silently_default(self):
        args = argparse.Namespace(postfix=None, node_postfix=None, set_id="default")
        with self.assertRaises(w.ChoiceRequired):
            w.select_postfix(args, {}, "alice", "home", [("dev", "codex")])
        self.assertIsNone(args.postfix)
        with patch("builtins.input", side_effect=["", "3"]):
            w.select_postfix(args, {}, "alice", "home", [("dev", "codex")], True)
        self.assertEqual(args.postfix, "")

    def test_postfix_custom_and_explicit_per_node_choices(self):
        args = argparse.Namespace(postfix=None, node_postfix=None, set_id="default")
        with patch("builtins.input", return_value="-night"):
            w.select_postfix(args, {}, "alice", "home", [("dev", "codex")], True)
        self.assertEqual(args.postfix, "-night")
        args.postfix = None
        args.node_postfix = ["dev.codex=-A"]
        w.select_postfix(args, {}, "alice", "home", [("dev", "codex")])
        self.assertIsNone(args.postfix)
        with self.assertRaises(w.ChoiceRequired):
            w.select_postfix(args, {}, "alice", "home", [("dev", "codex"), ("qa", "codex")])

    def test_postfix_update_preserves_cached_names_without_prompt(self):
        args = argparse.Namespace(postfix=None, node_postfix=None, set_id="default")
        with patch("builtins.input") as ask:
            for field in ("agents", "retired_agents"):
                w.select_postfix(args, {field: [{"agent_name": "mtw:Dev-legacy"}]}, "alice", "home", [("dev", "codex")], True)
            ask.assert_not_called()
        self.assertIsNone(args.postfix)
    def test_initial_mode_is_required_and_saved_choice_is_reused(self):
        args = argparse.Namespace(mode=None, team=False)
        with self.assertRaises(w.ChoiceRequired):
            w.select_mode(args, {}, False)
        self.assertEqual(w.select_mode(args, {"installation_mode": "admin"}, False), "admin")
        self.assertTrue(args.team)

    def test_mode_flags_and_conflicts(self):
        args = argparse.Namespace(mode=None, team=True)
        self.assertEqual(w.select_mode(args, {}, False), "admin")
        args = argparse.Namespace(mode="member", team=True)
        with self.assertRaises(ValueError):
            w.select_mode(args, {}, False)

    def test_removed_dispatcher_mode_is_rejected_before_discovery(self):
        with patch.object(w, "login") as login:
            for flags in (["--mode", "dispatcher"], ["--team-only"]):
                with self.subTest(flags=flags), self.assertRaises(SystemExit) as error:
                    w.main(flags + ["--apply"])
                self.assertEqual(error.exception.code, 2)
            login.assert_not_called()
        with patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as error:
            w.main(["--help"])
        self.assertEqual(error.exception.code, 0)
        self.assertIn("--mode {member,admin,cleanup}", output.getvalue())
        self.assertNotIn("--team-only", output.getvalue())

    def test_legacy_dispatcher_cache_requires_a_supported_mode_choice(self):
        args = argparse.Namespace(mode=None, team=False)
        with self.assertRaises(w.ChoiceRequired):
            w.select_mode(args, {"installation_mode": "dispatcher"}, False)
        with patch("builtins.input", return_value="2"):
            self.assertEqual(w.select_mode(args, {"installation_mode": "dispatcher"}, True), "admin")
        self.assertTrue(args.team)

    def test_existing_project_dispatcher_changes_later_installations_to_member(self):
        scope = dict(workspace="ws", project="p", repository="github.com/org/repo",
                     repo_dir="repo", owner="me")
        rule = dict(id="existing", title="Native dispatch p", project_id="p", status="paused")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            for title in ("Native dispatch p", "派发Devbot自动化", "mtw-派发Devbot自动化", "mtw:派发Devbot自动化",
                          "mtw:Dispatchbot派发Dev", "mtw:Dispatchbot派发Dev开发", "mtw:Dispatchbot派发Dev处理工单", "mtw:Dispatchbot统一派发工单"):
                args = argparse.Namespace(mode="admin", team=True)
                with patch.object(w, "cli", return_value={"autopilots": [dict(rule, title=title)]}) as remote:
                    self.assertTrue(w.select_project_mode(args, home, scope))
                self.assertEqual((args.mode, args.team), ("member", False))
                remote.assert_called_once_with("autopilot", "list")
            self.assertEqual(list(home.iterdir()), [])

    def test_dispatcher_detection_is_project_scoped_and_failures_do_not_downgrade(self):
        scope = dict(workspace="ws", project="p", repository="github.com/org/repo",
                     repo_dir="repo", owner="me")
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(mode="admin", team=True)
            for rules in ([], [dict(id="other", project_id="q", title="Native dispatch p")]):
                with patch.object(w, "cli", return_value={"autopilots": rules}):
                    self.assertFalse(w.select_project_mode(args, Path(tmp).resolve(), scope))
                self.assertEqual(args.mode, "admin")
            with patch.object(w, "cli", side_effect=RuntimeError("network down")):
                with self.assertRaisesRegex(RuntimeError, "network down"):
                    w.select_project_mode(args, Path(tmp).resolve(), scope)
            self.assertEqual(args.mode, "admin")

    def test_original_administrator_requires_recorded_identity(self):
        scope = dict(workspace="ws", project="p", repository="github.com/org/repo",
                     repo_dir="repo", owner="me")
        rule = dict(id="existing", title="Native dispatch p", project_id="p",
                    assignee_id="dispatch", execution_mode="run_only", status="paused", created_by_type="member", created_by_id="me")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            w.write_json(home / "native.json", dict(scope, autopilot_id="existing",
                                                   agents=[dict(agent_id="dispatch")]))
            args = argparse.Namespace(mode="admin", team=True)
            with patch.object(w, "cli", side_effect=[{"autopilots": [rule]}, {"autopilot": rule}]):
                self.assertFalse(w.select_project_mode(args, home, scope))
            self.assertEqual(args.mode, "admin")
            changed = dict(rule, assignee_id="replacement")
            with patch.object(w, "cli", side_effect=[{"autopilots": [changed]}, {"autopilot": changed}]):
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    w.select_project_mode(args, home, scope)
            with self.assertRaisesRegex(ValueError, "another installation"):
                w.select_project_mode(args, home, dict(scope, owner="other"))

    def test_recorded_rule_recovers_from_ledger_without_adopting_unknown_dispatcher(self):
        scope = dict(workspace="ws", project="p", repository="github.com/org/repo",
                     repo_dir="repo", owner="me")
        rule = dict(id="existing", title="Native dispatch p", project_id="p",
                    assignee_id="dispatch", execution_mode="run_only", created_by_type="member", created_by_id="me")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            w.write_json(home / "resources.json", dict(scope, created=[
                dict(kind="autopilot", name="Native dispatch p", id="existing")]))
            args = argparse.Namespace(mode="admin", team=True)
            with patch.object(w, "cli", side_effect=[{"autopilots": [rule]}, {"autopilot": rule}]):
                self.assertFalse(w.select_project_mode(args, home, scope))
            with patch.object(w, "cli", side_effect=[{"autopilots": [rule, dict(rule, id="duplicate")]},
                                                     {"autopilot": rule}]):
                with self.assertRaisesRegex(ValueError, "Multiple native dispatchers"):
                    w.select_project_mode(args, home, scope)

    def test_renamed_native_rule_still_counts_and_member_skips_admin_ownership_check(self):
        scope = dict(workspace="ws", project="p", repository="github.com/org/repo",
                     repo_dir="repo", owner="me")
        rule = dict(id="existing", title="Renamed", project_id="p", description="MTW_NATIVE_DISPATCH digest pass")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            args = argparse.Namespace(mode="admin", team=True)
            with patch.object(w, "cli", return_value={"autopilots": [rule]}):
                self.assertTrue(w.select_project_mode(args, home, scope))
            with patch.object(w, "cli") as remote:
                self.assertFalse(w.select_project_mode(args, home, scope))
                remote.assert_not_called()

    def test_partial_team_installation_is_not_silently_downgraded(self):
        scope = dict(workspace="ws", project="p", repository="github.com/org/repo",
                     repo_dir="repo", owner="me")
        rule = dict(id="existing", title="Native dispatch p", project_id="p")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            for resources in (
                dict(created=[dict(kind="workflow", name="mtw:QA-Dev-Verify p", id="workflow")]),
                dict(created=[dict(kind="autopilot", name="QA intake p", id="qa-rule")]),
                dict(created=[], pending=[dict(kind="autopilot", name="Native dispatch p")]),
            ):
                with self.subTest(resources=resources):
                    w.write_json(home / "resources.json", dict(scope, **resources))
                    args = argparse.Namespace(mode="admin", team=True)
                    with patch.object(w, "cli", return_value={"autopilots": [rule]}) as remote:
                        with self.assertRaisesRegex(ValueError, "partial installation"):
                            w.select_project_mode(args, home, scope)
                    self.assertEqual(args.mode, "admin")
                    remote.assert_called_once_with("autopilot", "list")

    def test_machine_names(self):
        with patch("socket.gethostname", return_value="HOME.example.net"):
            self.assertEqual(machine_name(), "home")
        for engine, alias in {
            "claude": "cc",
            "codex": "cd",
            "antigravity": "agy",
            "grok": "gk",
            "omp": "omp",
        }.items():
            self.assertEqual(bot_name("qa", "alice", "home", engine), "mtw:QA-alice-home-" + alias)
        self.assertEqual(bot_name("verify", "alice", "office", "codex"), "mtw:Verify-alice-office-cd")

    def tearDown(self):
        api.workspace_id.set(None)
        api.profile.set(None)

    def test_login(self):
        with (
            patch.object(w, "cli", side_effect=[RuntimeError("not logged in"), [{"id": "ws"}]]),
            patch.object(w.subprocess, "run") as run,
        ):
            self.assertEqual(w.login(), [{"id": "ws"}])
            run.assert_called_once_with(["multica", "login"], check=True)

    def test_network_not_auth(self):
        with (
            patch.object(w, "cli", side_effect=RuntimeError("network down")),
            patch.object(w.subprocess, "run") as run,
        ):
            with self.assertRaises(RuntimeError):
                w.login()
            run.assert_not_called()

    def test_clean_profile(self):
        with (
            patch.object(
                w,
                "cli",
                side_effect=RuntimeError("No server configured. Run 'multica setup' first."),
            ),
            patch.object(w.subprocess, "run") as run,
        ):
            with self.assertRaises(RuntimeError):
                w.login()
            run.assert_not_called()
        with (
            patch.object(
                w,
                "cli",
                side_effect=[
                    RuntimeError("No server configured. Run 'multica setup' first."),
                    [{"id": "ws"}],
                ],
            ),
            patch.object(w.subprocess, "run") as run,
        ):
            self.assertEqual(w.login(allow_cloud_setup=True), [{"id": "ws"}])
            run.assert_called_once()
            self.assertEqual(run.call_args.args, (["multica", "setup"],))
            self.assertTrue(run.call_args.kwargs.get("check"))
            if "env" in run.call_args.kwargs:
                self.assertNotIn("acp-temp", run.call_args.kwargs["env"].get("TEMP", "").lower())
                self.assertNotIn("acp-temp", run.call_args.kwargs["env"].get("TMP", "").lower())
        with (
            patch.dict(w.os.environ, {"TEMP": "/tmp/orca/acp-temp/run-1", "TMP": "/tmp/orca/acp-temp/run-1", "TMPDIR": "/tmp/orca/acp-temp/run-1"}),
            patch.object(
                w,
                "cli",
                side_effect=[
                    RuntimeError("No server configured. Run 'multica setup' first."),
                    [{"id": "ws"}],
                ],
            ),
            patch.object(w.subprocess, "run") as run,
        ):
            self.assertEqual(w.login(allow_cloud_setup=True), [{"id": "ws"}])
            env_passed = run.call_args.kwargs.get("env")
            self.assertIsNotNone(env_passed)
            self.assertNotIn("acp-temp", (env_passed.get("TEMP") or env_passed.get("TMPDIR") or "").lower())

    def test_scoped_cli(self):
        api.workspace_id.set("second")
        api.profile.set("staging")
        with patch.object(api.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "[]"
            api.cli("project", "list")
            self.assertEqual(
                run.call_args.args[0],
                [
                    "multica",
                    "--profile",
                    "staging",
                    "--workspace-id",
                    "second",
                    "project",
                    "list",
                    "--output",
                    "json",
                ],
            )

    def test_choice(self):
        rows = [dict(id="one", name="same"), dict(id="two", name="same")]
        with self.assertRaises(w.ChoiceRequired):
            w.choose("workspace", "Workspace", rows, "name", "same")
        with patch("builtins.input", return_value="2"):
            self.assertEqual(
                w.choose("workspace", "Workspace", rows, "name", interactive=True), rows[1]
            )

    def test_runtime_filter(self):
        runtime = dict(
            owner_id="me",
            workspace_id="ws",
            device_info="host · 1",
            status="online",
            daemon_id="d",
            id="r",
        )
        rows = [
            runtime,
            dict(runtime, owner_id="them"),
            dict(runtime, device_info="laptop · 1", daemon_id="other"),
            dict(runtime, workspace_id="other"),
        ]
        with (
            patch.object(w, "cli", return_value=rows),
            patch.object(w.socket, "gethostname", return_value="HOST"),
            patch.dict(w.os.environ, {"MULTICA_DAEMON_ID": ""}),
        ):
            self.assertEqual(w.local_runtimes("me", "ws"), [runtime])

    def test_same_hostname_requires_one_daemon(self):
        first = dict(
            owner_id="me",
            workspace_id="ws",
            device_info="host",
            status="online",
            name="Codex",
            daemon_id="d1",
            id="r1",
            provider="codex",
        )
        second = dict(first, id="r2", daemon_id="d2", provider="claude")
        with (
            patch.object(w, "cli", return_value=[first, second]),
            patch.object(w.socket, "gethostname", return_value="host"),
            patch.dict(w.os.environ, {"MULTICA_DAEMON_ID": ""}),
        ):
            with self.assertRaises(w.ChoiceRequired):
                w.local_runtimes("me", "ws")
            self.assertEqual(w.local_runtimes("me", "ws", device="d2"), [second])
            with self.assertRaises(w.ChoiceRequired):
                w.local_runtimes("me", "ws", device="host")

    def test_offline_start_uses_saved_account_and_exact_daemon_without_touching_online_daemon(self):
        row = dict(id="r", provider="codex", owner_id="me", workspace_id="ws", device_info="host",
                   status="offline", daemon_id="daemon")
        with tempfile.TemporaryDirectory() as tmp:
            binding = dict(runtime_id="r", daemon_id="daemon", daemon_profile="saved-profile", codex_home=str(Path(tmp).resolve()))
            token = api.profile.set("saved-profile")
            self.addCleanup(api.profile.reset, token)
            online = False
            def remote(*a):
                if a == ("runtime", "list"):
                    return [dict(row, status="online" if online else "offline")]
                if a == ("daemon", "status"):
                    return {"status": "stopped"}
                raise AssertionError(a)
            def start(*a, **kw):
                nonlocal online
                online = True
                self.assertEqual(a[0], ["multica", "--profile", "saved-profile", "daemon", "start", "--daemon-id", "daemon"])
                self.assertEqual(kw["env"]["CODEX_HOME"], binding["codex_home"])
            with patch.object(w, "cli", side_effect=remote), patch.object(w.socket, "gethostname", return_value="host"), \
                 patch.dict(w.os.environ, {"MULTICA_DAEMON_ID":"", "CODEX_HOME":"another-installer-account"}), \
                 patch.object(w.subprocess, "run", side_effect=start) as launch, patch.object(w.time, "sleep"):
                self.assertEqual(w.local_runtimes("me", "ws", start=True, saved_binding=binding)[0]["id"], "r")
                self.assertEqual(launch.call_count, 1)
                w.local_runtimes("me", "ws", start=True, saved_binding=binding)
                self.assertEqual(launch.call_count, 1)

    def test_offline_start_refuses_other_profile_runtime_or_daemon(self):
        row = dict(id="r", provider="codex", owner_id="me", workspace_id="ws", device_info="host",
                   status="offline", daemon_id="daemon")
        with tempfile.TemporaryDirectory() as tmp:
            binding = dict(runtime_id="r", daemon_id="daemon", daemon_profile=api.profile.get(), codex_home=str(Path(tmp).resolve()))
            with patch.object(w, "cli", return_value=[row]), patch.object(w.socket, "gethostname", return_value="host"), \
                 patch.dict(w.os.environ, {"MULTICA_DAEMON_ID":""}), patch.object(w.subprocess, "run") as launch:
                for field in ("runtime_id", "daemon_id", "daemon_profile"):
                    with self.subTest(field=field), self.assertRaisesRegex(ValueError, "does not match"):
                        w.local_runtimes("me", "ws", start=True, saved_binding=dict(binding, **{field:"other"}))
                launch.assert_not_called()

    def test_permissions_are_exact(self):
        current = dict(permission_mode="public_to", public_to_member_ids=["leader", "former"])
        self.assertTrue(provision.permissions_need_update(current, ["leader"]))
        self.assertTrue(provision.permissions_need_update(current, []))
        self.assertFalse(provision.permissions_need_update(current, ["former", "leader"]))
        self.assertTrue(
            provision.permissions_need_update(
                dict(current, public_to_workspace=True), ["leader", "former"]
            )
        )
        self.assertFalse(
            provision.can_invoke(
                dict(owner_id="other", permission_mode="public_to", public_to_member_ids=[]),
                "leader",
            )
        )
        self.assertEqual(provision.permission_args([], "me")[1], ["--permission-mode", "private"])

    def test_invocation_targets_are_authoritative_and_typed(self):
        grant = dict(target_type="member", target_id="leader")
        shared = dict(target_type="workspace", target_id="ws")
        agent = dict(owner_id="other", workspace_id="ws", permission_mode="public_to",
                     invocation_targets=[grant], public_to_workspace=True, public_to_member_ids=["former"])
        self.assertTrue(provision.can_invoke(agent, "leader"))
        self.assertFalse(provision.can_invoke(agent, "former"))
        self.assertFalse(provision.permissions_need_update(agent, ["leader"]))
        self.assertFalse(provision.can_invoke(dict(agent, invocation_targets=[]), "leader"))
        self.assertFalse(provision.can_invoke(dict(agent, permission_mode="private"), "leader"))
        agent["invocation_targets"].append(dict(target_type="team", target_id="former"))
        self.assertFalse(provision.can_invoke(agent, "former"))
        self.assertTrue(provision.permissions_need_update(agent, ["leader"]))
        agent["invocation_targets"].append(shared)
        self.assertTrue(provision.can_invoke(agent, "former"))
        self.assertTrue(provision.permissions_need_update(agent, ["leader"]))
        with self.assertRaisesRegex(ValueError, "another workspace"):
            provision.can_invoke(dict(agent, workspace_id="other"), "leader")

    def test_recheck_and_verify_detect_changed_invocation_targets(self):
        agent = dict(id="a", name="Dev", owner_id="me", runtime_id="r", custom_args=[],
                     permission_mode="public_to", invocation_targets=[
                         dict(target_type="member", target_id="lead")])
        with patch.object(provision, "cli", return_value=dict(agent, invocation_targets=[])):
            with self.assertRaisesRegex(ValueError, "invocation_targets"):
                provision.refresh_agent(agent)
            with self.assertRaisesRegex(ValueError, "permission read-back"):
                provision.verify_arguments("a", "Dev", "r", [], "me", ["lead"])

    def test_restrict_existing_allowlist_on_remote(self):
        name = "mtw:Dev-alex-home-cd"
        instructions = f"节点 `{name}` Project `p`"
        agent = dict(
            name=name,
            id="a",
            status="idle",
            runtime_id="r",
            owner_id="me",
            instructions=instructions,
            max_concurrent_tasks=1,
            permission_mode="public_to",
            public_to_member_ids=["leader", "former"],
            public_to_workspace=True,
            custom_args=provision.CODEX_ARGS,
        )
        config = dict(
            project="p",
            agents=[dict(agent_name=name, agent_id="a", engine="codex", preview_instructions=instructions)],
        )
        runtime = dict(id="r", provider="codex", owner_id="me")
        with (
            patch.object(provision, "issues", return_value=[]),
            patch.object(provision, "cli", side_effect=[[agent], [runtime], agent, agent, {},
                         dict(agent, public_to_workspace=False, public_to_member_ids=["leader"])]) as call,
        ):
            provision.register(config, {name: "r"}, True, owner="me", allow_members=["leader"])
            flags = call.call_args_list[-2].args
            self.assertEqual(flags[:3], ("agent", "update", "a"))
            self.assertIn("--public-to-workspace=false", flags)
            self.assertEqual(flags[flags.index("--public-to-member") + 1], "leader")
            self.assertNotIn("former", flags)

    def test_update_waits_for_handoff(self):
        current = dict(
            name="mtw:Dev-old",
            id="agent",
            runtime_id="r",
            owner_id="me",
            instructions="节点 `mtw:Dev-old` Project `p`",
            status="idle",
            max_concurrent_tasks=1,
            custom_args=provision.CODEX_ARGS,
        )
        runtime = dict(id="r", provider="codex", owner_id="me")
        for apply in (False, True):
            for name in ("mtw:Dev-old", "mtw:Dev-new"):
                config = dict(
                    project="p",
                    agents=[dict(agent_name=name, agent_id="agent", engine="codex", preview_instructions="updated")],
                )
                with (
                    patch.object(provision, "cli", side_effect=[[current], [runtime], current]) as call,
                    patch.object(
                        provision,
                        "issues",
                        return_value=[dict(id="busy-issue", assignee_id="agent")],
                    ),
                    self.assertRaisesRegex(ValueError, "busy-issue"),
                ):
                    provision.register(
                        config,
                        {name: "r"},
                        apply,
                        owner="me",
                        renames={name: "mtw:Dev-old"} if name != "mtw:Dev-old" else {},
                    )
                self.assertEqual(call.call_count, 3)

    def test_retire_waits_for_handoff_even_when_idle(self):
        agent = dict(
            name="old", id="a", owner_id="me", status="idle", instructions="节点 `old` Project `p`"
        )
        with (
            patch.object(provision, "cli", return_value=[agent]) as call,
            patch.object(provision, "issues", return_value=[dict(id="issue", assignee_id="a")]),
        ):
            with self.assertRaisesRegex(ValueError, "issue"):
                provision.retire({"old"}, {"project": "p"}, "me", True)
            call.assert_called_once_with("agent", "list")

    def test_role_mapping(self):
        options = [dict(id="aa", provider="codex"), dict(id="bb", provider="claude")]
        self.assertEqual(
            w.read_roles("dev=1,2 qa=claude", options),
            {"dev": {"codex": "aa", "claude": "bb"}, "qa": {"claude": "bb"}},
        )
        with self.assertRaises(ValueError):
            w.read_roles("dev=codex", [options[0], dict(options[0], id="another")])

    def test_repository_identity(self):
        for url in (
            "https://user:secret@github.com/Org/Repo.git",
            "git@github.com:org/repo",
            "ssh://git@github.com:22/org/repo.git",
        ):
            with patch("setup_workflow.git", return_value=url):
                self.assertEqual(repository_id("."), "github.com/org/repo")
        with patch("setup_workflow.git", return_value="https://example.com:8443/Org/repo"):
            self.assertEqual(repository_id("."), "example.com:8443/org/repo")

    def test_roster(self):
        a = dict(
            id="node",
            name="mtw:Dev-Me-Codex",
            instructions="节点 `mtw:Dev-Me-Codex` Project `p`",
            max_concurrent_tasks=1,
        )
        agents = [
            a,
            dict(a, id="paused", instructions=provision.INACTIVE + a["instructions"]),
            dict(a, id="other", instructions="节点 `mtw:Dev-Me-Codex` Project `q`"),
        ]
        config = dict(
            workspace="ws",
            project="p",
            tech_lead="lead",
            branch="main",
            repository="github.com/org/repo",
            workflow_version=WORKFLOW_VERSION,
        )
        a["instructions"] += "\n" + scope_marker(config, a["name"], "dev")
        for field, value in (
            ("branch", "other"),
            ("repository", "github.com/another/repo"),
            ("workflow_version", 1),
        ):
            wrong = dict(config, **{field: value})
            with self.assertRaises(ValueError):
                w.roster(wrong, agents, {})
        self.assertEqual(w.roster(config, agents, {"dev": ["paused", "other"]})["dev"], ["node"])
        for field, value in (("branch", "release"), ("repository", "github.com/fork/repo")):
            name = "mtw:Dev-B"
            second = dict(
                a,
                id="second",
                name=name,
                instructions=f"节点 `{name}` Project `p`\n"
                + scope_marker(dict(config, **{field: value}), name, "dev"),
            )
            with self.assertRaisesRegex(ValueError, "mtw:Dev-B"):
                w.roster(config, [a, second], {})

    def test_start_daemon_custom_device_fallback(self):
        runtime = dict(
            owner_id="me",
            workspace_id="ws",
            device_info="CustomBox · 1",
            status="online",
            daemon_id="d-custom",
            name="Codex",
            id="r",
        )
        with (
            patch.object(
                w, "cli", side_effect=[[runtime], {"status": "running"}] + [[runtime]] * 11
            ),
            patch.object(w.time, "sleep"),
            patch.object(w.socket, "gethostname", return_value="LOCALHOST"),
            patch.dict(w.os.environ, {"MULTICA_DAEMON_ID": ""}),
            self.assertRaises(w.ChoiceRequired),
        ):
            w.local_runtimes("me", "ws", start=True)

    def test_cross_account_permission_check(self):
        private_agent = dict(
            id="a1",
            name="mtw:Dev-Bob-home-cd",
            owner_id="bob",
            permission_mode="private",
            max_concurrent_tasks=1,
        )
        self.assertFalse(provision.can_invoke(private_agent, "alice"))
        shared_agent = dict(
            private_agent, permission_mode="public_to", public_to_member_ids=["alice"]
        )
        self.assertTrue(provision.can_invoke(shared_agent, "alice"))
        self.assertFalse(provision.can_invoke(shared_agent, "charlie"))

    def test_not_my_agent(self):
        config = dict(
            project="p",
            agents=[dict(agent_name="mtw:Dev-X", engine="codex", preview_instructions="new")],
        )
        with patch.object(
            provision,
            "cli",
            side_effect=[
                [dict(name="mtw:Dev-X", owner_id="other")],
                [dict(id="r", provider="codex", owner_id="me")],
            ],
        ) as remote:
            with self.assertRaises(ValueError):
                provision.register(config, {"mtw:Dev-X": "r"}, True, owner="me")
            self.assertEqual(remote.call_count, 2)


class Installation(unittest.TestCase):
    def setUp(self):
        # The password gate itself is covered by test_password_gate; never open a real window here.
        gate = patch("password_gate.require_update_authorization", return_value=True)
        gate.start()
        self.addCleanup(gate.stop)
        # View API behavior is covered by test_issue_views; never call a live
        # workspace from these isolated installation fixtures.
        namespace = patch.object(resource_prefix, "migrate_resources")
        namespace.start()
        self.addCleanup(namespace.stop)
        views = patch.object(issue_views, "ensure_issue_views")
        views.start()
        self.addCleanup(views.stop)
        environment = patch.object(task_environment, "host_defaults", return_value={})
        environment.start()
        self.addCleanup(environment.stop)
        native = patch.object(w, "provision_native", side_effect=lambda team, *a, **kw: team)
        native.start()
        self.addCleanup(native.stop)
        self.enterContext(patch("project_rsi_setup.sync_installation"))
        self.sync_members = self.enterContext(patch("node_refresh.sync_enrolled_members"))
        catalog = patch.object(model_settings, "codex_catalog", return_value=[dict(
            slug="test-model", priority=1, visibility="list", default_reasoning_level="high",
            supported_reasoning_levels=[{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}, {"effort": "xhigh"}])])
        catalog.start()
        self.addCleanup(catalog.stop)
        agy_catalog = patch.object(model_settings, "antigravity_catalog", side_effect=ValueError("Antigravity executable not found"))
        agy_catalog.start()
        self.addCleanup(agy_catalog.stop)
        tools_ok = patch.object(w, "ensure_local_tools", return_value={"ok": True, "tools": []})
        tools_ok.start()
        self.addCleanup(tools_ok.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(api.workspace_id.set, None)
        self.addCleanup(api.profile.set, None)
        self.repo = Path(tmp.name).resolve() / "repo"
        from repo_fixture import clone_fixture, use_host_capabilities, use_runtime_fixture
        use_host_capabilities(self)
        use_runtime_fixture(self)
        clone_fixture(self.repo)
        available = patch.object(provision, "issues", return_value=[])
        available.start()
        self.addCleanup(available.stop)
        self.agents = []
        self.writes = []
        for mod in (w, provision):
            mock = patch.object(mod, "cli", self.remote)
            mock.start()
            self.addCleanup(mock.stop)

    def remote(self, *a, stdin=None):
        if a == ("workspace", "list"):
            return [dict(id="ws", name="Workspace"), dict(id="ws2", name="Other")]
        self.assertEqual(api.workspace_id.get(), "ws")
        if a == ("project", "list"):
            return [
                dict(
                    id="p", title="Project", workspace_id="ws", lead_id="lead", lead_type="member"
                ),
                dict(id="q", title="Other", workspace_id="ws"),
            ]
        if a == ("user", "profile", "get"):
            return dict(id="me", github_login="alex")
        if a == ("workspace", "member", "list"):
            return [dict(user_id="me", name="Alex", role=getattr(self, "workspace_role", "admin")),
                    dict(user_id="lead", name="Leader", role=getattr(self, "leader_role", "admin"))]
        if a[:2] == ("issue", "list"):
            return {"issues": [*getattr(self, "project_controls", []),
                               *getattr(self, "work_issues", {}).values()], "has_more": False}
        if a[:2] == ("issue", "get"):
            rows = [*getattr(self, "project_controls", []), *getattr(self, "work_issues", {}).values()]
            return copy.deepcopy(next(row for row in rows if row["id"] == a[2]))
        if a[:2] == ("issue", "runs"):
            return copy.deepcopy(getattr(self, "issue_runs", {}).get(a[2], []))
        if a == ("runtime", "list"):
            return [
                dict(
                    owner_id="me",
                    workspace_id="ws",
                    device_info=w.socket.gethostname() + " · release",
                    status="online",
                    name="Codex",
                    daemon_id=w.os.environ.get("MULTICA_DAEMON_ID") or "daemon",
                    provider="codex",
                    id="r",
                )
            ] + getattr(self, "extra_runtimes", [])
        if a == ("agent", "list"):
            return self.agents + getattr(self, "dispatch_agents", [])
        if a[:2] == ("agent", "get"):
            agent=next(agent for agent in self.agents if agent["id"] == a[2])
            return dict(agent, custom_args=agent.get("custom_args", []))
        if a[:2] == ("agent", "tasks"):
            return copy.deepcopy(getattr(self, "agent_tasks", {}).get(a[2], []))
        if a[:3] == ("agent", "env", "get"):
            agent = next(agent for agent in self.agents if agent["id"] == a[3])
            return dict(agent_id=a[3], custom_env=dict(agent.get("custom_env", {})))
        if a[:3] == ("agent", "env", "set"):
            self.writes.append("environment")
            agent = next(agent for agent in self.agents if agent["id"] == a[3])
            agent["custom_env"] = json.loads(stdin)
            return {}
        if a == ("autopilot", "list"):
            return {"autopilots": getattr(self, "autopilots", [])}
        if a[:2] == ("autopilot", "get"):
            rule = next(r for r in self.autopilots if r["id"] == a[2])
            return dict(autopilot=rule, triggers=[dict(kind="schedule", id="schedule-" + a[2])])
        if a[:2] == ("agent", "avatar"):
            agent = next(agent for agent in self.agents if agent["id"] == a[2])
            upload_id = "portrait-" + a[2]
            agent["avatar_url"] = "/api/avatars/signature/" + upload_id + ".png"
            return dict(agent_id=a[2], id=upload_id, avatar_url=agent["avatar_url"])
        if a[:2] == ("agent", "create"):
            self.writes.append("create")
            self.agents.append(
                dict(
                    id=f"id-{len(self.agents) + 1}",
                    name=a[a.index("--name") + 1],
                    status="idle",
                    runtime_id=a[a.index("--runtime-id") + 1] if "--runtime-id" in a else "r",
                    owner_id="me",
                    max_concurrent_tasks=int(a[a.index("--max-concurrent-tasks") + 1]),
                    instructions=a[a.index("--instructions") + 1],
                    custom_args=json.loads(a[a.index("--custom-args") + 1]) if "--custom-args" in a else [],
                    model=a[a.index("--model") + 1] if "--model" in a else None,
                    thinking_level=a[a.index("--thinking-level") + 1] if "--thinking-level" in a else None,
                    permission_mode=a[a.index("--permission-mode") + 1]
                    if "--permission-mode" in a
                    else "private",
                    public_to_member_ids=[
                        a[i + 1] for i, flag in enumerate(a) if flag == "--public-to-member"
                    ],
                )
            )
            return {}
        if a[:2] == ("agent", "update"):
            self.writes.append("update")
            agent = next(agent for agent in self.agents if agent["id"] == a[2])
            if "--name" in a:
                agent["name"] = a[a.index("--name") + 1]
            if "--runtime-id" in a:
                agent["runtime_id"] = a[a.index("--runtime-id") + 1]
            if "--max-concurrent-tasks" in a:
                agent["max_concurrent_tasks"] = int(a[a.index("--max-concurrent-tasks") + 1])
            if "--custom-args" in a:
                agent["custom_args"] = json.loads(a[a.index("--custom-args") + 1])
            agent["instructions"] = a[a.index("--instructions") + 1]
            for field, flag in (("model", "--model"), ("thinking_level", "--thinking-level")):
                if flag in a:
                    agent[field] = a[a.index(flag) + 1]
            if "--permission-mode" in a:
                agent["permission_mode"] = a[a.index("--permission-mode") + 1]
                agent["public_to_member_ids"] = [
                    a[i + 1] for i, flag in enumerate(a) if flag == "--public-to-member"
                ]
            return {}
        raise AssertionError(a)

    def project_dispatch(self):
        config = dict(workspace="ws", project="p", repository=repository_id(self.repo),
                      branch=w.base_branch(self.repo), workflow_version=WORKFLOW_VERSION)
        self.dispatch_agents = [dict(id="dispatch", name="mtw:Dispatch-lead", owner_id="lead", runtime_id="other",
                                     instructions=scope_marker(config, "mtw:Dispatch-lead", "dispatch"))]
        self.autopilots = [
            dict(id=lane, title=spec["title"], description=spec["prompt"], project_id="p",
                 workspace_id="ws", execution_mode="run_only", status="paused",
                 assignee_type="agent", assignee_id="dispatch", created_by_type="member",
                 created_by_id="lead") for lane, spec in dispatch_specs(config).items()]
        return ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws",
                "--project", "p", "--tech-lead", "Alex", "--roles", "qa=codex dev=codex"]

    def test_force_updates_busy_workers_and_retires_only_removed_ids(self):
        run_wizard(self.project_dispatch() + ["--apply"])
        qa, dev = self.agents
        qa.update(status="working", model="drift", custom_args=["--extra"])
        dev.update(status="working")
        args = ["--repo-dir", str(self.repo), "--state-dir", str(self.repo / ".multica"),
                "--reuse", "--force", "--roles", "qa=codex"]
        self.writes.clear()
        with patch.object(provision, "ensure_released", side_effect=AssertionError("handoff")):
            run_wizard(args)
            self.assertFalse(self.writes)
            run_wizard(args + ["--apply"])
        self.assertEqual(qa["custom_args"], provision.CODEX_ARGS)
        self.assertEqual(qa["model"], "test-model")
        self.assertTrue(dev["instructions"].startswith(provision.INACTIVE))
        self.assertEqual(dev["permission_mode"], "private")
        self.assertEqual(self.writes, ["update", "update"])

    def test_force_member_update_preserves_queued_work_and_records_recovery_evidence(self):
        run_wizard(self.project_dispatch() + ["--apply"])
        qa, dev = self.agents
        qa["model"] = "drift"
        work = dict(id="member-work", project_id="p", workspace_id="ws", status="in_progress",
                    assignee_id=qa["id"], metadata={"mtw_ticket": "keep-ticket", "mtw_native_claim": "keep-claim"})
        run = dict(id="queued-member-run", issue_id=work["id"], agent_id=qa["id"], status="queued")
        self.agent_tasks = {qa["id"]: [run]}
        self.work_issues = {work["id"]: work}
        self.issue_runs = {work["id"]: [run]}
        before = copy.deepcopy((self.agent_tasks, self.work_issues, self.issue_runs))
        home = self.repo / ".multica"
        run_wizard(["--repo-dir", str(self.repo), "--state-dir", str(home), "--reuse", "--force", "--apply"])
        self.assertEqual(qa["model"], "test-model")
        self.assertEqual(qa["status"], "idle")
        self.assertEqual((self.agent_tasks, self.work_issues, self.issue_runs), before)
        self.assertTrue(list((home / "force-updates").glob("*/snapshot.json")))

    def test_long_registration_previews_without_files_and_uploads_full_utf8_on_create_and_update(self):
        files = []

        def limit(command):
            if "--instructions" in command:
                raise ValueError("command too long")

        def upload(*args, **kwargs):
            if "--instructions-file" in args:
                index = args.index("--instructions-file")
                path = Path(args[index + 1])
                files.append(path)
                args = (*args[:index], "--instructions", path.read_bytes().decode("utf8"), *args[index + 2:])
            return self.remote(*args, **kwargs)

        args = self.project_dispatch()
        with patch.object(provision, "check_command_length", side_effect=limit), patch.object(provision, "cli", upload):
            run_wizard(args)
            self.assertFalse(files)
            self.assertFalse(self.writes)
            run_wizard(args + ["--apply"])
            run_wizard(["--repo-dir", str(self.repo), "--state-dir", str(self.repo / ".multica"),
                        "--reuse", "--force", "--apply", "--qa-concurrency", "1", "--dev-concurrency", "1"])
        self.assertEqual(len(files), 4)
        self.assertTrue(all(not path.exists() for path in files))
        saved = api.load(self.repo / ".multica/local-node-alex.json")
        for saved_node in saved["agents"]:
            agent = next(a for a in self.agents if a["id"] == saved_node["agent_id"])
            self.assertEqual(agent["max_concurrent_tasks"], 1)
            self.assertEqual(agent["instructions"], Path(saved_node["instructions"]).read_text(encoding="utf8"))

    def test_parallel_worker_defaults_overrides_and_reuse(self):
        args = self.project_dispatch()
        manifest = self.repo / ".multica/local-node-alex.json"
        run_wizard(args + ["--apply"])
        def check(qa, dev):
            saved = api.load(manifest)
            self.assertEqual(saved["worker_concurrency"], {"qa":qa, "dev":dev, "review":"dev", "verify":"dev"})
            for saved_node in saved["agents"]:
                limit = qa if saved_node["role"] == "QAbot" else dev
                agent = next(a for a in self.agents if a["id"] == saved_node["agent_id"])
                self.assertEqual(saved_node["max_concurrent_tasks"], limit)
                self.assertEqual(agent["max_concurrent_tasks"], limit)
                self.assertIn(f"MTW_NATIVE_CONCURRENCY {limit}", agent["instructions"].splitlines())
            return saved
        before = check(3, 3)
        reuse = ["--repo-dir", str(self.repo), "--reuse", "--non-interactive", "--apply"]
        run_wizard(reuse + ["--qa-concurrency", "1", "--dev-concurrency", "5"])
        check(1, 5)
        run_wizard(reuse + ["--qa-concurrency", "2"])
        saved = check(2, 5)
        self.assertEqual(before["bindings"], saved["bindings"])
        self.assertEqual([a["agent_id"] for a in before["agents"]], [a["agent_id"] for a in saved["agents"]])
        self.writes.clear()
        run_wizard(reuse)
        check(2, 5)
        self.assertEqual(self.writes, [])

    def test_review_and_verify_inherit_dev_until_explicitly_overridden(self):
        args = self.project_dispatch()
        args[-1] += " review=codex verify=codex"
        manifest = self.repo / ".multica/local-node-alex.json"
        w.write_json(manifest.parent / "checks.json", dict(executor="host", commands=[["python", "-m", "unittest"]]))
        run_wizard(args + ["--apply"])
        ids = [a["id"] for a in self.agents]
        def check(dev, review, verify):
            saved = api.load(manifest)
            self.assertEqual([a["id"] for a in self.agents], ids)
            expected = dict(qa=3,dev=dev,review=review,verify=verify)
            for saved_node in saved["agents"]:
                role = saved_node["role"][:-3].lower()
                a = next(a for a in self.agents if a["id"] == saved_node["agent_id"])
                self.assertEqual(saved_node["max_concurrent_tasks"], expected[role])
                self.assertEqual(a["max_concurrent_tasks"], expected[role])
                self.assertIn(f"MTW_NATIVE_CONCURRENCY {expected[role]}", a["instructions"].splitlines())
            return saved["worker_concurrency"]
        self.assertEqual(check(3,3,3)["verify"], "dev")
        reuse = ["--repo-dir", str(self.repo), "--reuse", "--non-interactive", "--apply"]
        run_wizard(reuse + ["--dev-concurrency", "5", "--review-concurrency", "5"])
        self.assertEqual(check(5,5,5)["review"], 5)
        run_wizard(reuse + ["--dev-concurrency", "2"])
        check(2,5,2)
        run_wizard(reuse + ["--review-concurrency", "dev", "--verify-concurrency", "1"])
        check(2,2,1)
        run_wizard(reuse + ["--dev-concurrency", "4", "--verify-concurrency", "dev"])
        check(4,4,4)
        self.writes.clear()
        run_wizard(reuse)
        self.assertFalse(self.writes)

    def test_issue_options_are_scoped_to_admin_and_mutually_exclusive(self):
        args = self.project_dispatch()
        for flags in (["--issue-workspace"], ["--issue-concurrency", "3"],
                      ["--issue-concurrency", "0"], ["--issue-concurrency", "51"],
                      ["--issue-workspace", "--issue-private"], ["--issue-workspace","--allow-issue-member","Alex"]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit):
                run_wizard(args + flags + ["--apply"])
        self.assertFalse(self.writes)

    def test_invalid_worker_concurrency_is_rejected_before_writes(self):
        args = self.project_dispatch()
        for role in ("dev", "qa", "review", "verify"):
            for value in ("-1", "0", "51", "1.5"):
                with self.subTest(role=role,value=value), self.assertRaises(SystemExit):
                    run_wizard(args + ["--apply", f"--{role}-concurrency", value])
        self.assertFalse(self.writes)

    def test_interactive_cleanup_rejects_concurrency_and_issue_options(self):
        def pick_cleanup(args, last, interactive):
            args.mode, args.team = "cleanup", False
            return "cleanup"
        with patch.object(w, "select_mode", side_effect=pick_cleanup), \
                patch("cleanup.cleanup") as do_cleanup:
            for flags in (["--dev-concurrency", "4"], ["--issue-workspace"], ["--issue-concurrency", "2"]):
                with self.subTest(flags=flags), self.assertRaises(SystemExit):
                    run_wizard(["--repo-dir", str(self.repo), "--non-interactive"] + flags)
        do_cleanup.assert_not_called()

    def test_member_grants_only_the_dispatch_account_and_can_revoke(self):
        args = self.project_dispatch()
        scan = legacy_scan_spec(dict(workspace="ws", project="p", repository=repository_id(self.repo),
                                     branch=w.base_branch(self.repo)))
        self.autopilots.append(dict(self.autopilots[0], id="scan", title=scan["title"],
                                     description=scan["prompt"], assignee_id="scanner"))
        self.autopilots.append(dict(self.autopilots[0], project_id="q", created_by_id="other"))
        run_wizard(args)
        self.assertEqual(self.writes, [])
        run_wizard(args + ["--apply"])
        manifest = self.repo / ".multica/local-node-alex.json"
        self.assertEqual(api.load(manifest)["tech_lead"], "me")
        self.assertEqual(api.load(manifest)["allow_dispatchers"], ["lead"])
        for agent in self.agents:
            self.assertEqual(agent.pop("public_to_member_ids"), ["lead"])
            agent["invocation_targets"] = [dict(target_type="member", target_id="lead")]
            self.assertTrue(provision.can_invoke(agent, "lead"))
            self.assertFalse(provision.can_invoke(agent, "someone-else"))
        run_wizard(args + ["--apply"])
        self.assertEqual(self.writes, ["create", "create"])
        for rule in self.autopilots[:3]:
            rule["created_by_id"] = "me"
        with self.assertRaises(SystemExit):
            run_wizard(args + ["--apply"])
        self.assertEqual(self.writes, ["create", "create"])
        run_wizard(args + ["--apply", "--private"])
        self.assertNotIn("automatic_dispatcher", api.load(manifest))
        run_wizard(args + ["--apply"])
        self.assertEqual(api.load(manifest)["allow_dispatchers"], [])
        self.assertTrue(all(a["permission_mode"] == "private" for a in self.agents))

    def test_downgraded_admin_joins_with_automatic_grant(self):
        args = self.project_dispatch()
        with self.assertRaises(SystemExit):
            run_wizard(args + ["--mode", "admin", "--merge-policy", "auto", "--apply"])
        self.assertFalse(self.writes)
        with self.assertRaises(SystemExit):
            run_wizard(args + ["--mode", "admin", "--ci-mode", "verify-only", "--apply"])
        self.assertFalse(self.writes)
        run_wizard(args + ["--mode", "admin", "--apply"])
        self.assertTrue(all(provision.can_invoke(a, "lead") for a in self.agents))
        w.provision_native.assert_not_called()

    def test_promotion_revokes_automatic_grant_for_existing_and_new_workers(self):
        args = self.project_dispatch()
        run_wizard(args + ["--apply"])
        self.assertTrue(all(provision.can_invoke(a, "lead") for a in self.agents))
        self.autopilots = []
        self.dispatch_agents = []
        w.write_json(self.repo / ".multica/checks.json", dict(executor="host", commands=[["python", "-m", "unittest"]]))
        with patch.object(w, "team"):
            run_wizard([*args[:-1], args[-1] + " review=codex verify=codex", "--mode", "admin", "--scan-publish", "allow", "--ci-check", "Build", "--apply"])
        manifest = api.load(self.repo / ".multica/local-node-alex.json")
        self.assertNotIn("automatic_dispatcher", manifest)
        self.assertEqual(manifest["allow_dispatchers"], [])
        self.assertEqual(len(self.agents), 4)
        self.assertTrue(all(a["permission_mode"] == "private" for a in self.agents))

    def test_private_dispatch_requires_explicit_grant(self):
        args = self.project_dispatch()
        self.dispatch_agents = []
        run_wizard(args + ["--apply"])
        manifest = self.repo / ".multica/local-node-alex.json"
        self.assertNotIn("automatic_dispatcher", api.load(manifest))
        self.assertTrue(all(a["permission_mode"] == "private" for a in self.agents))
        run_wizard(args + ["--allow-dispatcher", "lead", "--apply"])
        self.assertTrue(all(provision.can_invoke(a, "lead") for a in self.agents))

    def test_matching_rules_and_agent_do_not_prove_admin_identity(self):
        args = self.project_dispatch()
        self.leader_role = "member"
        run_wizard(args + ["--apply"])
        self.assertTrue(all(a["permission_mode"] == "private" for a in self.agents))
        self.assertNotIn("automatic_dispatcher", api.load(self.repo / ".multica/local-node-alex.json"))

    def test_dispatch_disappearing_after_preview_aborts_grant(self):
        args = self.project_dispatch()
        with patch.object(w, "register", side_effect=lambda *a, **kw: self.dispatch_agents.clear()), \
                self.assertRaises(SystemExit):
            run_wizard(args + ["--apply"])
        self.assertFalse(self.writes)
        self.assertFalse((self.repo / ".multica").exists())

    def test_unsafe_dispatch_identity_never_grants(self):
        args = self.project_dispatch()
        self.dispatch_agents.append(dict(id="other", name="mtw:Explore-rogue", owner_id="other-owner",
                                         workspace_id="ws", instructions="unrelated"))
        dev, qa = self.autopilots
        for rules in ([dev], [dev, qa, dict(qa, id="copy")],
                      [dev, dict(qa, assignee_id="other")],
                      [dev, dict(qa, created_by_id="me")],
                      [dev, dict(qa, description="wrong scope")],
                      [dict(dev, created_by_id="former"), dict(qa, created_by_id="former")]):
            self.autopilots = rules
            with self.subTest(rules=rules), self.assertRaises(SystemExit):
                run_wizard(args + ["--apply"])
            self.assertEqual(self.writes, [])
        run_wizard(args + ["--allow-dispatcher", "Alex", "--apply"])
        self.assertTrue(all(a["permission_mode"] == "private" for a in self.agents))

    def test_dispatch_change_between_preview_and_apply_aborts(self):
        args = self.project_dispatch()
        def change(*args, **kwargs):
            for rule in self.autopilots:
                rule["created_by_id"] = "me"
        with patch.object(w, "register", side_effect=change), self.assertRaises(SystemExit):
            run_wizard(args + ["--apply"])
        self.assertFalse((self.repo / ".multica").exists())
        self.assertEqual(self.writes, [])

    def test_member_cannot_promote_via_team_or_admin_even_with_partial_pool(self):
        self.workspace_role = "member"
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p",
                  "--roles", "dev=codex", "--postfix=-new", "--apply"]
        for flags in (["--team"], ["--mode", "admin"]):
            with self.assertRaises(SystemExit):
                run_wizard(common + flags)
        self.assertFalse(self.writes)
        self.assertFalse((self.repo / ".multica").exists())

    def test_demoted_after_preview_stops_before_any_apply(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p",
                "--mode", "admin", "--roles", "dev=codex", "--postfix=-new", "--apply"]
        def preview(*args, **_):
            self.workspace_role = "member"
            return {r: [] for r in w.ROLES}
        with patch.object(w, "preview_team", side_effect=preview), patch.object(w, "pause_native") as pause:
            with self.assertRaises(SystemExit):
                run_wizard(args)
            pause.assert_not_called()
        self.assertFalse(self.writes)
        self.assertFalse((self.repo / ".multica").exists())

    def test_existing_control_without_dev_schedule_blocks_second_admin(self):
        self.project_controls = [dict(id="control", project_id="p", metadata={"mtw_dispatcher_id":"original"})]
        with self.assertRaises(SystemExit):
            run_wizard(["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p",
                        "--mode", "admin", "--roles", "dev=codex", "--postfix=-new", "--apply"])
        self.assertFalse(self.writes)
        self.assertFalse((self.repo / ".multica").exists())

    def test_later_admin_installs_member_without_modifying_team_resources(self):
        self.workspace_role = "member"
        self.autopilots = [dict(id="original", title="Native dispatch p", project_id="p", status="paused")]
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p",
                  "--roles", "dev=codex", "--postfix=-new"]
        for flags in (["--mode", "admin"], ["--team"]):
            with self.subTest(flags=flags), patch.object(w, "team") as team, patch.object(w, "pause_native") as pause:
                before = {str(p): p.read_bytes() for p in (self.repo / ".multica").rglob("*") if p.is_file()}
                writes = list(self.writes)
                run_wizard(common + flags)
                self.assertEqual(before, {str(p): p.read_bytes() for p in (self.repo / ".multica").rglob("*") if p.is_file()})
                self.assertEqual(self.writes, writes)
                run_wizard(common + flags + ["--apply"])
                manifest = api.load(self.repo / ".multica/local-node-alex.json")
                self.assertEqual(manifest["installation_mode"], "member")
                self.assertEqual(manifest["set_id"], "default")
                self.assertEqual(api.load(self.repo / ".multica/set.json")["installation_mode"], "member")
                self.assertEqual(api.load(self.repo / ".multica/set.json")["set_id"], "default")
                self.assertFalse((self.repo / ".multica/team.json").exists())
                self.assertFalse((self.repo / ".multica/native.json").exists())
                team.assert_not_called()
                pause.assert_not_called()
                w.provision_native.assert_not_called()
        self.assertEqual(self.writes, ["create"])
        self.assertEqual(self.autopilots[0]["status"], "paused")
        descriptor = self.repo / ".multica/set.json"
        w.write_json(descriptor, dict(api.load(descriptor), installation_mode="admin"))
        manifest = self.repo / ".multica/local-node-alex.json"
        w.write_json(manifest, dict(api.load(manifest), installation_mode="admin"))
        run_wizard(common + ["--mode", "admin", "--apply"])
        self.assertEqual(api.load(descriptor)["installation_mode"], "member")

    def test_dispatcher_appearing_after_preview_is_checked_before_writes(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p",
                  "--mode", "admin", "--roles", "dev=codex", "--postfix=-new", "--apply"]
        def preview(*args, **_):
            self.assertEqual(self.writes, [])
            self.autopilots = [dict(id="original", title="Native dispatch p", project_id="p")]
            return {r: [] for r in w.ROLES}
        with patch.object(w, "preview_team", side_effect=preview), patch.object(w, "team") as team:
            run_wizard(common)
            team.assert_not_called()
        self.assertEqual(api.load(self.repo / ".multica/local-node-alex.json")["installation_mode"], "member")
        self.assertEqual(api.load(self.repo / ".multica/local-node-alex.json")["set_id"], "default")
        self.assertEqual(api.load(self.repo / ".multica/set.json")["set_id"], "default")
        w.provision_native.assert_not_called()

    def test_dispatcher_appearing_after_preview_preserves_models_with_set_postfix_and_guards_interactive(self):
        # 1) Non-interactive --apply with --postfix=-{set} and explicit effort preserves model settings on downgrade.
        self.autopilots = []
        self.agents = []
        self.writes = []
        def preview_create_dispatcher(*args, **_):
            self.autopilots = [dict(id="original", title="Native dispatch p", project_id="p")]
            return {r: [] for r in w.ROLES}
        with patch.object(w, "preview_team", side_effect=preview_create_dispatcher), patch.object(w, "team") as team:
            w.main([
                "--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p",
                "--mode", "admin", "--roles", "dev=codex",
                "--efforts", "codex=high", "--postfix=-{set}", "--private", "--apply",
            ])
            team.assert_not_called()
        manifest = api.load(self.repo / ".multica/local-node-alex.json")
        self.assertEqual(manifest["installation_mode"], "member")
        self.assertEqual(manifest["set_id"], "default")
        self.assertEqual(manifest["agents"][0]["agent_name"], "mtw:Dev-alex-default")
        self.assertEqual(manifest["agents"][0]["model"], "test-model")
        self.assertEqual(manifest["agents"][0]["thinking_level"], "high")
        self.assertEqual(self.agents[0]["name"], "mtw:Dev-alex-default")
        self.assertEqual(self.agents[0]["model"], "test-model")
        self.assertEqual(self.agents[0]["thinking_level"], "high")

        # 2) Interactive preview (without --apply) refuses silent set/name mutation when project initializes mid-prompt.
        home2 = self.repo / ".multica-interactive"
        self.autopilots = []
        with (
            patch.object(w, "preview_team", side_effect=preview_create_dispatcher),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("builtins.input", side_effect=["2", "", "y"]),
            self.assertRaises(SystemExit) as err,
        ):
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home2), "--workspace", "ws", "--project", "p",
                "--member", "alex", "--machine", "home", "--tech-lead", "lead",
                "--roles", "dev=codex", "--postfix=-{set}", "--private",
            ])
        self.assertEqual(err.exception.code, 1)
        self.assertFalse((home2 / "local-node-alex.json").exists())

    def test_legacy_team_cache_downgrade_preserves_custom_nodes_and_retired_records(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p"]
        run_wizard(common + ["--roles", "qa=codex dev=codex", "--postfix=-custom", "--apply"])
        run_wizard(common + ["--roles", "dev=codex", "--apply"])
        home = self.repo / ".multica"
        manifest = home / "local-node-alex.json"
        original = api.load(manifest)
        w.write_json(home / "team.json", original)
        team_bytes = (home / "team.json").read_bytes()
        # Old manifests can use names instead of UUIDs; normalize them after reload.
        w.write_json(manifest, dict(original, workspace="Workspace", project="Project"))
        self.autopilots = [dict(id="original", title="Native dispatch p", project_id="p")]
        self.writes.clear()
        for flags in (["--mode", "admin"], ["--team"]):
            with self.subTest(flags=flags), patch.object(w, "team") as team:
                run_wizard(common + flags + ["--apply"])
                actual = api.load(manifest)
                self.assertEqual(actual["agents"], original["agents"])
                self.assertEqual(actual["retired_agents"], original["retired_agents"])
                self.assertEqual(actual["bindings"], original["bindings"])
                self.assertEqual(actual["installation_mode"], "member")
                self.assertEqual((home / "team.json").read_bytes(), team_bytes)
                team.assert_not_called()
        self.assertEqual(self.writes, [])
        w.provision_native.assert_not_called()

    def test_first_install_requires_postfix_before_any_creation(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--mode", "member", "--reuse",
                "--workspace", "ws", "--project", "p", "--roles", "dev=codex", "--apply"]
        with patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as error:
            w.main(args)
        self.assertEqual(error.exception.code, 2)
        self.assertIn("mtw:Dev-alex-", output.getvalue())
        self.assertEqual(self.writes, [])
        self.assertFalse((self.repo / ".multica").exists())
        w.main(args + ["--postfix="])
        self.assertEqual(self.agents[0]["name"], "mtw:Dev-alex")

    def test_verify_git_requires_three_decisions_and_reuses_only_the_same_scope(self):
        base = ["--repo-dir", str(self.repo), "--non-interactive", "--mode", "member",
                "--workspace", "ws", "--project", "p", "--apply"]
        first = base + ["--roles", "qa=codex dev=codex verify=codex", "--postfix="]
        for flags in ([], ["--verify-commit", "allow"], ["--verify-push", "allow"],
                      ["--verify-commit", "allow", "--verify-push", "allow"]):
            with self.assertRaises(SystemExit) as error:
                w.main(first + flags)
            self.assertEqual(error.exception.code, 2)
            self.assertFalse(self.writes)
            self.assertFalse((self.repo / ".multica").exists())
        w.write_json(self.repo / ".multica/checks.json", dict(executor="host", commands=[["python", "-m", "unittest"]]))
        w.main(first + ["--verify-commit", "allow", "--verify-push", "allow", "--verify-merge", "allow"])
        manifest = self.repo / ".multica/local-node-alex.json"
        saved = api.load(manifest)["verify_git_authorization"]
        self.assertEqual(saved["scope"]["owner"], "me")
        self.assertEqual((saved["commit"], saved["push"]), ("allow", "allow"))
        dev = next(a for a in self.agents if a["name"] == "mtw:Dev-alex")
        qa = next(a for a in self.agents if a["name"] == "mtw:QA-alex")
        verify = next(a for a in self.agents if a["name"] == "mtw:Verify-alex")
        self.assertNotIn("明确长期指令", dev["instructions"])
        self.assertIn("MTW_VERIFY_DELIVERY allow", verify["instructions"])
        self.assertEqual(saved["merge"], "allow")
        self.assertIn("MTW_VERIFY_MERGE allow", verify["instructions"])
        self.assertIn("MTW_NATIVE_MERGE_SLOT 1", verify["instructions"].splitlines())
        self.assertIn("MTW_VERIFY_BRANCH_CI deny", verify["instructions"].splitlines())
        self.assertIn("MTW_NATIVE_PY_VERIFY 1", verify["instructions"].splitlines())
        self.assertNotIn("gh pr merge", verify["instructions"])
        self.assertNotIn("gh pr merge", dev["instructions"])
        self.assertNotIn("gh pr merge", qa["instructions"])
        self.assertIn("Bug/需求单授权在本单登记的 mtw/分支名 提交", verify["instructions"])
        self.assertIn("，授权将该提交普通推送至同仓对应的 fix/分支名", verify["instructions"])
        self.assertNotIn("明确长期指令", qa["instructions"])
        self.writes.clear()
        reuse = base + ["--reuse", "--set", "default"]
        w.main(reuse)
        self.assertFalse(self.writes)
        for flags in (reuse + ["--branch", "release"], first + ["--new-set", "--set", "other"]):
            with self.assertRaises(SystemExit) as error:
                w.main(flags)
            self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.writes)
        w.main(reuse + ["--verify-merge", "deny"])
        self.assertEqual(self.writes, ["update"])
        self.assertIn("MTW_VERIFY_MERGE deny", verify["instructions"])
        self.assertIn("MTW_VERIFY_DELIVERY allow", verify["instructions"])
        self.assertNotIn("gh pr merge", verify["instructions"])
        self.assertEqual(api.load(manifest)["verify_git_authorization"]["merge"], "deny")
        self.writes.clear()
        w.main(reuse + ["--verify-push", "deny"])
        self.assertEqual(self.writes, ["update"])
        self.assertIn("Bug/需求单授权在本单登记的 mtw/分支名 提交", verify["instructions"])
        self.assertIn("，不授权将该提交普通推送至同仓对应的 fix/分支名", verify["instructions"])
        self.assertEqual(api.load(manifest)["verify_git_authorization"]["commit"], "allow")
        self.assertEqual(api.load(manifest)["verify_git_authorization"]["push"], "deny")
        self.writes.clear()
        w.main(reuse)
        self.assertFalse(self.writes)
        verify["instructions"] = verify["instructions"].replace("MTW_VERIFY_MERGE deny", "MTW_VERIFY_MERGE allow")
        verify["instructions"] = verify["instructions"].replace("MTW_VERIFY_BRANCH_CI deny", "MTW_VERIFY_BRANCH_CI auto")
        for agent in (qa, dev, verify):
            agent["max_concurrent_tasks"] = 1
            agent["instructions"] = agent["instructions"].replace("MTW_NATIVE_CONCURRENCY 3", "MTW_NATIVE_CONCURRENCY 1")
        w.main(reuse)
        self.assertEqual(api.load(manifest)["verify_git_authorization"]["merge"], "allow")
        self.assertEqual(api.load(manifest)["verify_git_authorization"]["ci_branch"], "auto")
        self.assertEqual(api.load(manifest)["worker_concurrency"], {"qa": 1, "dev": 1, "review": "dev", "verify": "dev"})
        self.assertIn("MTW_VERIFY_MERGE allow", verify["instructions"])
        self.assertIn("MTW_VERIFY_BRANCH_CI auto", verify["instructions"])
        for agent in (qa, dev, verify):
            self.assertEqual(agent["max_concurrent_tasks"], 1)
            self.assertIn("MTW_NATIVE_CONCURRENCY 1", agent["instructions"].splitlines())
        self.writes.clear()
        with patch.object(w, "member_online_merge", side_effect=["allow", "deny"]), self.assertRaises(SystemExit):
            w.main(reuse)
        self.assertEqual(self.writes, [])
        with patch.object(w, "member_online_ci_branch", side_effect=["auto", "deny"]), self.assertRaises(SystemExit):
            w.main(reuse)
        self.assertEqual(self.writes, [])
        with patch.object(w, "member_online_concurrency", side_effect=[{"qa": 1, "dev": 1, "verify": 1}, {"qa": 3, "dev": 3, "verify": 3}]), self.assertRaises(SystemExit):
            w.main(reuse)
        self.assertEqual(self.writes, [])

    def test_member_update_persists_online_optimization_and_detects_revocation(self):
        from native_contract import OPTIMIZATION_GRANT, optimization_grant
        base = ["--repo-dir", str(self.repo), "--non-interactive", "--mode", "member",
                "--workspace", "ws", "--project", "p", "--apply"]
        w.write_json(self.repo / ".multica/checks.json", dict(executor="host", commands=[["pytest"]]))
        w.main(base + ["--roles", "qa=codex dev=codex verify=codex", "--postfix=",
                       "--verify-commit", "allow", "--verify-push", "allow", "--verify-merge", "allow"])
        verify = next(a for a in self.agents if a["name"] == "mtw:Verify-alex")
        manifest = self.repo / ".multica/local-node-alex.json"
        original = api.load(manifest)["verify_git_authorization"]
        granted = dict(commit="allow", push="allow", merge="allow")
        denied = dict.fromkeys(granted, "deny")
        self.assertEqual(original["optimization"], denied)
        def marker(values):
            return OPTIMIZATION_GRANT + json.dumps(values, separators=(",", ":"))
        verify["instructions"] = verify["instructions"].replace(marker(denied), marker(granted))
        reuse = base + ["--reuse", "--set", "default"]
        self.writes.clear()
        w.main([arg for arg in reuse if arg != "--apply"])
        self.assertEqual(api.load(manifest)["verify_git_authorization"], original)
        self.assertFalse(self.writes)
        w.main(reuse)
        self.assertEqual(api.load(manifest)["verify_git_authorization"], dict(original, optimization=granted))
        self.assertEqual(optimization_grant(verify["instructions"].splitlines()), granted)
        self.assertFalse(self.writes)
        with patch.object(w, "member_online_optimization", side_effect=[granted, denied]), self.assertRaises(SystemExit):
            w.main(reuse)
        self.assertFalse(self.writes)
        self.assertEqual(api.load(manifest)["verify_git_authorization"]["optimization"], granted)
        w.main(reuse + ["--verify-optimization-merge", "deny"])
        partial = dict(granted, merge="deny")
        self.assertEqual(api.load(manifest)["verify_git_authorization"], dict(original, optimization=partial))
        self.assertEqual(optimization_grant(verify["instructions"].splitlines()), partial)
        verify["instructions"] = verify["instructions"].replace(marker(partial), marker(denied))
        w.main(reuse)
        self.assertEqual(api.load(manifest)["verify_git_authorization"], original)
        self.assertEqual(optimization_grant(verify["instructions"].splitlines()), denied)

    def test_new_set_requires_its_own_postfix_choice(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p"]
        run_wizard(common + ["--roles", "dev=codex", "--apply"])
        before = (self.repo / ".multica/local-node-alex.json").read_bytes()
        with self.assertRaises(SystemExit) as error:
            w.main(common + ["--mode", "member", "--new-set", "--set", "office", "--roles", "dev=codex", "--apply"])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.writes, ["create"])
        self.assertFalse((self.repo / ".multica--office").exists())
        self.assertEqual((self.repo / ".multica/local-node-alex.json").read_bytes(), before)

    def test_install_and_update(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive"]
        setup = common + [
            "--workspace",
            "Workspace",
            "--project",
            "Project",
            "--roles",
            "dev=codex",
            "--machine",
            "Home",
        ]
        run_wizard(setup)
        self.assertFalse((self.repo / ".multica").exists())
        self.assertEqual(self.writes, [])
        run_wizard(setup + ["--apply"])
        manifest = json.loads(
            (self.repo / ".multica/local-node-alex.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["bindings"], {"mtw:Dev-alex-home-cd": "r"})
        self.assertEqual(manifest["tech_lead"], "lead")
        self.assertEqual(manifest["branch"], git(self.repo, "branch", "--show-current"))
        self.assertEqual(self.writes, ["create"])
        run_wizard(common + ["--reuse", "--apply"])
        self.assertEqual(self.writes, ["create"])
        run_wizard(common + ["--reuse", "--tech-lead", "Alex", "--apply"])
        self.assertEqual(self.writes, ["create", "update"])
        self.assertIn("人工负责人 `me`", self.agents[0]["instructions"])
        run_wizard(common + ["--reuse", "--machine", "office", "--apply"])
        updated = api.load(self.repo / ".multica/local-node-alex.json")
        self.assertEqual(updated["bindings"], {"mtw:Dev-alex-office-cd": "r"})
        self.assertEqual(
            updated["agents"][0]["working_directory"], manifest["agents"][0]["working_directory"]
        )
        self.assertEqual(self.agents[0]["name"], "mtw:Dev-alex-office-cd")
        self.assertEqual(self.writes, ["create", "update", "update"])

    def test_repeated_entry_offers_reuse_or_new_set_before_login(self):
        common=["--repo-dir",str(self.repo),"--non-interactive","--mode","member"]
        run_wizard(common+["--workspace","ws","--project","p","--roles","qa=codex","--apply"])
        with patch.object(w,"login",side_effect=AssertionError("must choose a set first")):
            with self.assertRaises(SystemExit) as exited:
                w.main(common)
        self.assertEqual(exited.exception.code,2)

    def test_new_set_preserves_existing_ids_and_supports_postfix_rename(self):
        common=["--repo-dir",str(self.repo),"--non-interactive","--mode","member","--apply"]
        run_wizard(common+["--workspace","ws","--project","p","--machine","home","--roles","qa=codex dev=codex"])
        base=self.repo/".multica"
        original=api.load(base/"local-node-alex.json")
        snapshot={str(p.relative_to(base)):p.read_bytes() for p in base.rglob("*") if p.is_file()}
        second=common+["--new-set","--set","office","--machine","office","--postfix=-{machine}-custom","--roles","qa=codex dev=codex"]
        run_wizard(second)
        home=self.repo/".multica--office"
        installed=api.load(home/"local-node-alex.json")
        self.assertEqual(installed["set_id"],"office")
        self.assertEqual([n["agent_name"] for n in installed["agents"]],["mtw:QA-alex-office-custom","mtw:Dev-alex-office-custom"])
        self.assertFalse({n["agent_id"] for n in original["agents"]}&{n["agent_id"] for n in installed["agents"]})
        self.assertEqual(snapshot,{str(p.relative_to(base)):p.read_bytes() for p in base.rglob("*") if p.is_file()})
        self.assertEqual(len(self.agents),4)
        run_wizard(second)
        self.assertEqual(len(self.agents),4)
        oldpaths={n["agent_id"]:n["working_directory"] for n in installed["agents"]}
        run_wizard(common+["--set","office","--reuse","--postfix=[custom]"])
        renamed=api.load(home/"local-node-alex.json")
        self.assertEqual({n["agent_id"]:n["working_directory"] for n in renamed["agents"]},oldpaths)
        self.assertEqual([n["agent_name"] for n in renamed["agents"]],["mtw:QA-alex[custom]","mtw:Dev-alex[custom]"])
        self.assertEqual(snapshot,{str(p.relative_to(base)):p.read_bytes() for p in base.rglob("*") if p.is_file()})

    def test_empty_postfix_and_duplicate_new_set_name_never_take_over(self):
        common=["--repo-dir",str(self.repo),"--non-interactive","--mode","member","--apply"]
        args=common+["--workspace","ws","--project","p","--new-set","--set","plain","--postfix=","--roles","qa=codex"]
        run_wizard(args)
        self.assertEqual(self.agents[0]["name"],"mtw:QA-alex")
        id_=self.agents[0]["id"]
        self.writes.clear()
        with self.assertRaises(SystemExit):
            run_wizard(common+["--new-set","--set","other","--postfix=","--roles","qa=codex"])
        self.assertEqual(self.writes,[])
        self.assertEqual(self.agents[0]["id"],id_)
        self.assertFalse((self.repo/".multica--other").exists())

    def test_arbitrary_unicode_postfix_never_becomes_a_filesystem_or_branch_path(self):
        common=["--repo-dir",str(self.repo),"--non-interactive","--mode","member","--apply"]
        run_wizard(common+["--workspace","ws","--project","p","--roles","qa=codex dev=codex","--postfix=[电脑 A]/../custom"])
        config=api.load(self.repo/".multica/local-node-alex.json")
        for node_ in config["agents"]:
            self.assertTrue(node_["agent_name"].endswith("[电脑 A]/../custom"))
            self.assertRegex(node_["local_name"],r"^[A-Za-z0-9_-]+$")
            self.assertTrue(Path(node_["instructions"]).resolve().is_relative_to(self.repo/".multica/skills"))
        dev=config["agents"][1]
        text=Path(dev["instructions"]).read_text(encoding="utf-8")
        self.assertIn("workspace_names",text)
        self.assertEqual(dev["workspace_mode"],"issue-shared")
        from issue_workspace import issue_path, workspace_names
        issue_id="11111111-1111-4111-8111-111111111111"
        names=workspace_names(dict(id=issue_id, identifier="BMTX-79", title="Fix login"))
        path=issue_path(dev["issue_workspace_policy"],issue_id,name=names["directory"],identifier="BMTX-79")
        self.assertEqual(path.name,"bmtx-79-fix-login")
        self.assertNotIn("[电脑 A]/../custom",str(path))
        self.assertNotIn("mtw/"+dev["local_name"]+"/",text)
        self.assertNotIn("mtw/"+dev["agent_name"]+"/",text)

    def test_reuse_qa_surface_preserves_cli_until_explicit_web_switch(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(common + ["--workspace", "ws", "--project", "p", "--roles", "qa=codex",
                             "--qa-surface", "cli"])
        manifest = self.repo / ".multica/local-node-alex.json"
        for flags, expected in (([], "cli"), (["--qa-surface", "web"], "web"), ([], "web")):
            with self.subTest(flags=flags, expected=expected):
                run_wizard(common + ["--reuse", *flags])
                saved = api.load(manifest)
                self.assertEqual(saved.get("qa_surface", "web"), expected)
                self.assertEqual("qa_surface" in saved, expected == "cli")
                text = Path(saved["agents"][0]["instructions"]).read_text(encoding="utf-8")
                self.assertEqual("MTW_NATIVE_QA_SURFACE cli" in text, expected == "cli")
                self.assertEqual("核对项目验证指南指定的部署版本" in text, expected == "web")

    def test_foreign_machine_set_cannot_be_rebound_in_place(self):
        common=["--repo-dir",str(self.repo),"--non-interactive","--mode","member","--apply"]
        run_wizard(common+["--workspace","ws","--project","p","--roles","qa=codex"])
        file=self.repo/".multica/set.json"
        data = api.load(file)
        data["hostname"] = "other-machine"
        w.write_json(file, data)
        self.writes.clear()
        with self.assertRaises(SystemExit):
            run_wizard(common + ["--reuse"])
        self.assertEqual(self.writes,[])

    def test_legacy_cached_bot_name_is_not_reformatted_implicitly(self):
        common=["--repo-dir",str(self.repo),"--non-interactive","--mode","member","--apply"]
        run_wizard(common+["--workspace","ws","--project","p","--roles","qa=codex"])
        path = self.repo / ".multica/local-node-alex.json"
        config = api.load(path)
        node_ = config["agents"][0]
        previous = node_["agent_name"]
        legacy = "mtw:QA-Alex-legacy-name"
        text=Path(node_["instructions"]).read_text(encoding="utf-8").replace(f"节点 `{previous}`",f"节点 `{legacy}`").replace(f'"{previous}","qa"',f'"{legacy}","qa"')
        Path(node_["instructions"]).write_text(text,encoding="utf-8")
        config["bindings"][legacy] = config["bindings"].pop(previous)
        node_["agent_name"] = legacy
        w.write_json(path, config)
        self.agents[0].update(name=legacy, instructions=text)
        self.writes.clear()
        run_wizard(common+["--reuse"])
        self.assertEqual(self.writes,[])
        self.assertEqual(api.load(path)["agents"][0]["agent_name"],legacy)

    def test_same_name_replacement_refused_for_update_rename_and_retire(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(
            args
            + [
                "--workspace",
                "ws",
                "--project",
                "p",
                "--machine",
                "home",
                "--roles",
                "qa=codex dev=codex",
            ]
        )
        path = self.repo / ".multica/local-node-alex.json"
        before = path.read_bytes()
        self.agents[1]["id"] = "replacement"
        self.writes.clear()
        for change in (["--private"], ["--machine", "office"], ["--roles", "qa=codex"]):
            with self.subTest(change=change), self.assertRaises(SystemExit):
                run_wizard(args + ["--reuse", *change])
            self.assertEqual(self.writes, [])
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(api.load(path)["agents"][1]["agent_id"], "id-2")

    def test_effort_change_updates_remote_and_is_preserved(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(common + ["--workspace", "ws", "--project", "p", "--roles", "dev=codex"])
        self.assertEqual(self.agents[0]["model"], "test-model")
        self.assertEqual(self.agents[0]["thinking_level"], "high")
        run_wizard(common + ["--reuse", "--efforts", "dev=xhigh"])
        self.assertEqual(self.agents[0]["thinking_level"], "xhigh")
        manifest = api.load(self.repo / ".multica/local-node-alex.json")
        self.assertEqual(manifest["agents"][0]["thinking_level"], "xhigh")
        run_wizard(common + ["--reuse"])
        self.assertEqual(self.writes, ["create", "update"])
        run_wizard(common + ["--reuse", "--model-tier", "fast"])
        self.assertEqual(self.agents[0]["thinking_level"], "medium")
        self.assertEqual(api.load(self.repo / ".multica/local-node-alex.json")["agents"][0]["thinking_level"], "medium")

    def test_provider_switch_updates_same_bot_and_replays_without_new_resources(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive"]
        run_wizard(common + ["--apply", "--workspace", "ws", "--project", "p", "--roles", "dev=codex qa=codex"])
        path = self.repo / ".multica/local-node-alex.json"
        before = api.load(path)
        original = next(n for n in before["agents"] if n["role"] == "Devbot")
        target = dict(self.remote("runtime", "list")[0], id="agy", provider="antigravity", name="Antigravity")
        self.extra_runtimes = [target]
        args = common + ["--reuse", "--switch-engine", "dev.codex=antigravity", "--models", "dev.antigravity=gemini-test", "--efforts", "dev.antigravity=none"]
        run_wizard(args)
        self.assertEqual(api.load(path), before)
        self.assertEqual(self.writes, ["create", "create"])
        run_wizard(args + ["--apply"])
        after = api.load(path)
        changed = next(n for n in after["agents"] if n["role"] == "Devbot")
        for key in ("agent_id", "agent_name", "local_name", "working_directory"):
            self.assertEqual(changed[key], original[key])
        self.assertEqual(changed["engine"], "antigravity")
        self.assertEqual(changed["thinking_level"], "")
        self.assertEqual(after["retired_agents"], [])
        remote = next(a for a in self.agents if a["id"] == original["agent_id"])
        self.assertEqual((remote["runtime_id"], remote["model"], remote["thinking_level"]), ("agy", "gemini-test", ""))
        run_wizard(args + ["--apply"])
        self.assertEqual(self.writes, ["create", "create", "update"])
        run_wizard(common + ["--reuse", "--apply"])
        self.assertEqual(self.writes, ["create", "create", "update"])

    def test_provider_switch_requires_model_and_rejects_busy_bot_before_writes(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive"]
        run_wizard(common + ["--apply", "--workspace", "ws", "--project", "p", "--roles", "dev=codex"])
        self.extra_runtimes = [dict(self.remote("runtime", "list")[0], id="agy", provider="antigravity", name="Antigravity")]
        args = common + ["--reuse", "--switch-engine", "codex=antigravity"]
        with self.assertRaises(SystemExit):
            run_wizard(args + ["--apply"])
        self.agents[0]["status"] = "busy"
        with self.assertRaises(SystemExit):
            run_wizard(args + ["--models", "antigravity=gemini-test", "--apply"])
        self.assertEqual(self.writes, ["create"])

    def test_antigravity_auto_role_tiering_and_reuse_model_tier_rebalance(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p"]
        self.extra_runtimes = [dict(
            id="agy", provider="antigravity", name="Antigravity", owner_id="me", workspace_id="ws",
            status="online", device_info=w.socket.gethostname() + " · release",
            daemon_id=w.os.environ.get("MULTICA_DAEMON_ID") or "daemon",
        )]
        agy_models = [
            "gemini-4-neon-xhigh", "gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-neon-low",
            "gemini-4-carbon-high", "gemini-4-carbon-medium", "gemini-4-carbon-low",
        ]
        w.write_json(self.repo / ".multica/checks.json", dict(executor="host", commands=[["python", "-m", "unittest"]]))
        with patch.object(model_settings, "antigravity_catalog", return_value=agy_models):
            run_wizard(common + [
                "--roles", "qa=antigravity dev=antigravity review=antigravity verify=antigravity",
                "--verify-commit", "deny", "--verify-push", "deny", "--verify-merge", "deny", "--apply",
            ])
            by_role = {a["name"].split(":")[1].split("-")[0]: (a["model"], a["thinking_level"]) for a in self.agents}
            self.assertEqual(by_role["Dev"], ("gemini-4-neon-high", ""))
            self.assertEqual(by_role["Review"], ("gemini-4-neon-medium", ""))
            self.assertEqual(by_role["QA"], ("gemini-4-carbon-medium", ""))
            self.assertEqual(by_role["Verify"], ("gemini-4-carbon-low", ""))
            run_wizard(common + ["--reuse", "--model-tier", "fast", "--apply"])
            by_role_fast = {a["name"].split(":")[1].split("-")[0]: (a["model"], a["thinking_level"]) for a in self.agents}
            self.assertEqual(by_role_fast["Dev"], ("gemini-4-neon-medium", ""))
            self.assertEqual(by_role_fast["Review"], ("gemini-4-carbon-medium", ""))
            self.assertEqual(by_role_fast["QA"], ("gemini-4-carbon-low", ""))
            self.assertEqual(by_role_fast["Verify"], ("gemini-4-carbon-low", ""))

    def test_provider_switch_preserves_exclusive_legacy_worktree(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(common + ["--workspace", "ws", "--project", "p", "--roles", "dev=codex"])
        path = self.repo / ".multica/local-node-alex.json"
        before = api.load(path)
        legacy = self.repo.parent / "wt-dev"
        git(self.repo, "worktree", "move", before["agents"][0]["working_directory"], str(legacy))
        before["agents"][0]["working_directory"] = str(legacy)
        path.write_text(json.dumps(before), encoding="utf-8")
        self.extra_runtimes = [dict(self.remote("runtime", "list")[0], id="agy", provider="antigravity", name="Antigravity")]
        run_wizard(common + ["--reuse", "--switch-engine", "codex=antigravity", "--models", "antigravity=gemini-test"])
        self.assertEqual(api.load(path)["agents"][0]["working_directory"], str(legacy))

    def test_provider_switch_uses_selected_owner_manifest_in_multi_member_cache(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p"]
        run_wizard(common + ["--roles", "dev=codex", "--apply"])
        path = self.repo / ".multica/local-node-alex.json"
        foreign = path.with_name("local-node-bob.json")
        foreign.write_text(json.dumps(dict(api.load(path), member="bob", owner="other", agents=[])), encoding="utf-8")
        before = foreign.read_bytes()
        self.extra_runtimes = [dict(self.remote("runtime", "list")[0], id="agy", provider="antigravity", name="Antigravity")]
        run_wizard(common + ["--reuse", "--member", "alex", "--switch-engine", "dev.codex=agy", "--models", "antigravity=gemini-test", "--apply"])
        self.assertEqual(api.load(path)["agents"][0]["engine"], "antigravity")
        self.assertEqual(foreign.read_bytes(), before)

    def test_external_cache_keeps_target_repository_clear(self):
        cache = self.repo.parent / "workflow-project" / ".multica" / "cache" / "target"
        common = ["--repo-dir", str(self.repo), "--state-dir", str(cache), "--non-interactive"]
        chosen = ["--workspace", "ws", "--project", "p", "--roles", "qa=codex"]
        run_wizard(common + chosen)
        self.assertFalse(cache.exists())
        run_wizard(common + chosen + ["--apply"])
        self.assertFalse((self.repo / ".multica").exists())
        manifest = cache / "local-node-alex.json"
        config = api.load(manifest)
        self.assertEqual(config["repo_dir"], str(self.repo))
        agent = config["agents"][0]
        self.assertTrue(Path(agent["instructions"]).is_relative_to(cache))
        self.assertIn("MTW_NATIVE_WORKER 1", Path(agent["instructions"]).read_text(encoding="utf-8"))
        run_wizard(common + ["--reuse", "--apply"])
        self.assertEqual(self.writes, ["create"])
        # A relocated manifest must validate the worktree against the code repository.
        with patch.object(node, "check_scope"), patch.object(node, "resolve_agent", return_value="id-1"), \
             patch.object(node, "enqueue") as enqueue, \
             patch.object(sys, "argv", ["node.py", str(manifest), agent["agent_name"], "intake"]):
            node.main()
            enqueue.assert_called_once()

    def test_saved_codex_environment_empty_postfix_and_model_survive_reuse(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p"]
        with patch.object(task_environment, "host_defaults", return_value={"GODEBUG": "tlsmlkem=0"}):
            run_wizard(args + ["--roles", "qa=codex dev=codex", "--postfix=", "--apply"])
        manifest = self.repo / ".multica/local-node-alex.json"
        before = api.load(manifest)
        writes = list(self.writes)
        run_wizard(args + ["--reuse", "--apply"])
        self.assertEqual(self.writes, writes)
        after = api.load(manifest)
        self.assertEqual(after["managed_task_environment"], {"GODEBUG": "tlsmlkem=0"})
        self.assertEqual(after["agents"], before["agents"])
        self.assertEqual([a["agent_name"] for a in after["agents"]], ["mtw:QA-alex", "mtw:Dev-alex"])
        self.assertTrue(all(a["custom_env"] == {"GODEBUG": "tlsmlkem=0"} for a in self.agents))

    def test_legacy_authorized_account_record_is_resolved_before_starting_daemon(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--workspace", "ws", "--project", "p"]
        run_wizard(args + ["--roles", "dev=codex", "--apply"])
        home = self.repo / ".multica"
        state = api.load(home / "local-node-alex.json")
        w.write_json(home / "native.json", dict(state, auth_context={}))
        selected_home = str(self.repo.parent)
        record = dict(runtime_id="r", selected_home=selected_home, selected_account_fingerprint="fp",
                      daemon_id="daemon", daemon_profile=None, user_authorized=True, runtime_run_verified=True,
                      verification=dict(runtime_id="r", run_id="run", account_fingerprint="fp", matches_selected_orca=True,
                                        auth_resolved_path=str(Path(selected_home)/"auth.json")))
        w.write_json(home / "runtime-source-change.json", record)
        with patch.object(w, "local_runtimes", return_value=self.remote("runtime", "list")) as discover:
            run_wizard(args + ["--reuse", "--start-daemon"])
        expected = discover.call_args.kwargs["saved_binding"]
        self.assertEqual(expected["codex_home"], selected_home)
        self.assertEqual(expected["runtime_id"], "r")
        self.assertEqual(expected["daemon_id"], "daemon")

    def test_partial_registration_pins_first_agent_before_retry(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]

        def partial(*args):
            if args[:2] == ("agent", "create") and self.agents:
                raise RuntimeError("second registration interrupted")
            return self.remote(*args)

        with patch.object(provision, "cli", partial), self.assertRaises(SystemExit):
            run_wizard(args + ["--workspace", "ws", "--project", "p", "--roles", "qa=codex dev=codex"])
        pending = self.repo / ".multica/local-node-alex.json.new"
        self.assertEqual(api.load(pending)["agents"][0]["agent_id"], "id-1")
        self.agents[0]["id"] = "replacement"
        with self.assertRaises(SystemExit):
            run_wizard(args + ["--reuse"])
        self.assertEqual(self.writes, ["create"])
        self.agents[0]["id"] = "id-1"
        run_wizard(args + ["--reuse"])
        self.assertEqual(self.writes, ["create", "create"])
        self.assertFalse(pending.exists())

    def test_renamed_then_retired_node_reuses_id_and_original_worktree(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        roles = ["--roles", "qa=codex dev=codex"]
        run_wizard(args + ["--workspace", "ws", "--project", "p", "--machine", "home", *roles])
        path = self.repo / ".multica/local-node-alex.json"
        first = api.load(path)["agents"][1]
        marker = Path(first["working_directory"]) / "draft.txt"
        marker.write_text("draft")
        run_wizard(args + ["--reuse", "--machine", "office"])
        run_wizard(args + ["--reuse", "--roles", "qa=codex"])
        run_wizard(args + ["--reuse", "--machine", "travel"])
        self.assertEqual(len(api.load(path)["agents"]), 1)
        run_wizard(args + ["--reuse", *roles])
        restored = api.load(path)["agents"][1]
        self.assertEqual(restored["working_directory"], first["working_directory"])
        self.assertEqual(restored["local_name"], first["local_name"])
        self.assertEqual(restored["agent_id"], "id-2")
        self.assertEqual(restored["agent_name"], "mtw:Dev-alex-office-cd")
        self.assertEqual(marker.read_text(), "draft")
        self.assertEqual(len(self.agents), 2)
        self.writes.clear()
        run_wizard(args + ["--reuse"])
        self.assertFalse(self.writes)

    def test_legacy_dispatcher_migration_preserves_profile_and_branch(self):
        team = self.repo / ".multica/team.json"
        w.write_json(
            team,
            dict(
                workspace="ws", project="p", profile="scheduler", branch="release", tech_lead="lead",
                installation_mode="dispatcher"
            ),
        )
        native_file = self.repo / ".multica/native.json"
        native = dict(api.load(team), repo_dir=str(self.repo), repository=repository_id(self.repo),
                      owner="me", member="oldmember", machine="oldbox")
        w.write_json(native_file, native)
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--reuse"]
        with patch.object(w, "login") as login, self.assertRaises(SystemExit) as error:
            w.main(args)
        self.assertEqual(error.exception.code, 2)
        login.assert_not_called()
        args += ["--mode", "admin", "--roles", "dev=codex", "--postfix=-new", "--scan-publish", "allow",
                 "--ci-check", "Build"]
        for flags, expected in (([], "scheduler"), (["--profile", "explicit"], "explicit")):
            api.profile.set(None)
            with (
                patch.object(w, "login", wraps=w.login) as login,
                patch.object(w, "preview_team") as preview,
            ):

                def checked_login(**kwargs):
                    self.assertEqual(api.profile.get(), expected)
                    return self.remote("workspace", "list")

                login.side_effect = checked_login
                run_wizard(args + flags)
                cfg = preview.call_args.args[0]
                self.assertEqual(
                    (cfg["workspace"], cfg["project"], cfg["branch"], cfg["profile"]),
                    ("ws", "p", "release", expected),
                )
                self.assertEqual((cfg["member"], cfg["machine"]), ("oldmember", "oldbox"))
        # An interrupted legacy installation may retain only its native record.
        team.unlink()
        with patch.object(w, "preview_team") as preview:
            run_wizard(args + ["--profile", "explicit", "--member", "chosen", "--machine", "chosenbox"])
        cfg = preview.call_args.args[0]
        self.assertEqual((cfg["member"], cfg["machine"], cfg["branch"]), ("chosen", "chosenbox", "release"))
        self.assertEqual(api.load(native_file), native)
        self.assertFalse(self.writes)

    def test_two_machines(self):
        self.agents.append(
            dict(
                id="other",
                name="mtw:Dev-alex-office-cd",
                owner_id="me",
                runtime_id="other",
                instructions="节点 `mtw:Dev-alex-office-cd` Project `p`",
                status="idle",
                max_concurrent_tasks=1,
            )
        )
        options = [
            "--repo-dir",
            str(self.repo),
            "--non-interactive",
            "--workspace",
            "ws",
            "--project",
            "p",
            "--roles",
            "dev=codex",
            "--machine",
        ]
        with self.assertRaises(SystemExit):
            run_wizard(options + ["office", "--apply"])
        self.assertFalse(self.writes)
        run_wizard(options + ["home", "--apply"])
        self.assertEqual(
            [a["name"] for a in self.agents], ["mtw:Dev-alex-office-cd", "mtw:Dev-alex-home-cd"]
        )
        self.assertEqual(self.writes, ["create"])

    def test_resume_rename(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(
            common
            + ["--workspace", "ws", "--project", "p", "--machine", "home", "--roles", "dev=codex"]
        )

        def interrupt(*args):
            if args[:2] == ("agent", "update"):
                raise RuntimeError("interrupted")
            return self.remote(*args)

        with patch.object(provision, "cli", side_effect=interrupt), self.assertRaises(SystemExit):
            run_wizard(common + ["--reuse", "--machine", "office"])
        manifest = self.repo / ".multica/local-node-alex.json"
        self.assertEqual(api.load(manifest)["machine"], "home")
        self.assertTrue(manifest.with_suffix(".json.new").exists())
        run_wizard(common + ["--reuse"])
        self.assertFalse(manifest.with_suffix(".json.new").exists())
        self.assertEqual(self.writes, ["create", "update"])
        self.assertEqual(self.agents[0]["name"], "mtw:Dev-alex-office-cd")

    def test_failed_replacement_does_not_retire_old_node(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--apply", "--machine", "home"]
        run_wizard(args + ["--workspace", "ws", "--project", "p", "--roles", "dev=codex"])
        manifest = self.repo / ".multica/local-node-alex.json"
        before = manifest.read_bytes()

        def interrupt(*args):
            if args[:2] == ("agent", "create"):
                raise RuntimeError("registration interrupted")
            return self.remote(*args)

        with patch.object(provision, "issues", return_value=[]):
            with (
                patch.object(provision, "cli", side_effect=interrupt),
                self.assertRaises(SystemExit),
            ):
                run_wizard(args + ["--reuse", "--roles", "qa=codex"])
            self.assertEqual(manifest.read_bytes(), before)
            self.assertEqual(self.writes, ["create"])
            run_wizard(args + ["--reuse"])
        self.assertEqual(self.writes, ["create", "create", "update"])
        self.assertTrue(self.agents[0]["instructions"].startswith(provision.INACTIVE))
        self.assertEqual(api.load(manifest)["agents"][0]["role"], "QAbot")

    def test_migrate_named_manifest_and_reuse_exclusive_worktree(self):
        legacy = self.repo.parent / "wt-dev"
        git(self.repo, "worktree", "add", "--detach", str(legacy), "HEAD")
        marker = legacy / "unfinished.txt"
        marker.write_text("preserve")
        manifest = self.repo / ".multica/local-node-alex.json"
        w.write_json(
            manifest,
            dict(
                workspace="Workspace",
                project="Project",
                member="Alex",
                agents=[
                    dict(
                        agent_name="mtw:Dev-alex-Codex",
                        engine="Codex",
                        role="Devbot",
                        working_directory=str(legacy),
                    )
                ],
            ),
        )
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--apply", "--reuse"]
        run_wizard(args)
        result = api.load(manifest)
        self.assertEqual((result["workspace"], result["project"]), ("ws", "p"))
        self.assertEqual(result["agents"][0]["working_directory"], str(legacy))
        self.assertEqual(marker.read_text(), "preserve")
        self.assertEqual(self.writes, ["create"])

    def test_private_revokes_previous_grants(self):
        args = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(
            args
            + [
                "--workspace",
                "ws",
                "--project",
                "p",
                "--roles",
                "dev=codex",
                "--allow-dispatcher",
                "Leader",
            ]
        )
        self.agents[0].update(permission_mode="public_to", public_to_member_ids=["lead"])
        with patch.object(provision, "cli", side_effect=self.remote) as calls:
            run_wizard(args + ["--reuse", "--private"])
            update = next(c.args for c in calls.call_args_list if c.args[:2] == ("agent", "update"))
            self.assertEqual(update[update.index("--permission-mode") + 1], "private")
        self.assertEqual(
            api.load(self.repo / ".multica/local-node-alex.json")["allow_dispatchers"], []
        )

    def test_private_revokes_retired_and_active_nodes_and_repairs_legacy_retirement(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--machine", "home"]
        run_wizard(
            common
            + [
                "--workspace",
                "ws",
                "--project",
                "p",
                "--roles",
                "qa=codex dev=codex",
                "--allow-dispatcher",
                "Leader",
                "--apply",
            ]
        )
        qa, dev = self.agents
        private = common + ["--reuse", "--roles", "dev=codex", "--private"]
        run_wizard(private)
        self.assertTrue(all(provision.can_invoke(agent, "lead") for agent in self.agents))
        run_wizard(private + ["--apply"])
        self.assertTrue(qa["instructions"].startswith(provision.INACTIVE))
        self.assertFalse(dev["instructions"].startswith(provision.INACTIVE))
        self.assertFalse(any(provision.can_invoke(agent, "lead") for agent in self.agents))
        # Earlier versions could leave a shared inactive agent outside the local manifest.
        qa.update(permission_mode="public_to", public_to_member_ids=["lead"])
        self.assertTrue(provision.can_invoke(qa, "lead"))
        run_wizard(private + ["--apply"])
        self.assertFalse(provision.can_invoke(qa, "lead"))
        self.assertEqual(qa["instructions"].count(provision.INACTIVE), 1)
        self.writes.clear()
        run_wizard(private + ["--apply"])
        self.assertEqual(self.writes, [])

    def test_retiring_shared_node_always_revokes_invocation_and_reactivation_restores_grant(self):
        common = ["--repo-dir", str(self.repo), "--non-interactive", "--apply"]
        run_wizard(
            common
            + [
                "--workspace",
                "ws",
                "--project",
                "p",
                "--roles",
                "qa=codex dev=codex",
                "--allow-dispatcher",
                "Leader",
            ]
        )
        qa, dev = self.agents
        run_wizard(common + ["--reuse", "--roles", "dev=codex"])
        self.assertFalse(provision.can_invoke(qa, "lead"))
        self.assertTrue(provision.can_invoke(dev, "lead"))
        run_wizard(common + ["--reuse", "--roles", "qa=codex dev=codex"])
        self.assertFalse(qa["instructions"].startswith(provision.INACTIVE))
        self.assertTrue(provision.can_invoke(qa, "lead"))

    def test_recover_from_remote(self):
        self.agents.append(
            dict(
                id="id",
                name="mtw:Dev-alex-Codex",
                status="idle",
                runtime_id="r",
                owner_id="me",
                max_concurrent_tasks=1,
                instructions="节点 `mtw:Dev-alex-Codex` Project `p`",
            )
        )
        run_wizard(
            [
                "--repo-dir",
                str(self.repo),
                "--non-interactive",
                "--workspace",
                "ws",
                "--project",
                "p",
                "--apply",
            ]
        )
        self.assertEqual(self.writes, ["update"])
        self.assertEqual(self.agents[0]["name"], f"mtw:Dev-alex-{machine_name()}-cd")
        self.assertEqual(self.agents[0]["id"], "id")
        self.assertTrue((self.repo / ".multica/local-node-alex.json").is_file())

    def test_allow_dispatcher_and_admin_team_update(self):
        self.created_args = []
        base_remote = self.remote

        def extended(*a):
            if a[:2] == ("agent", "create"):
                self.created_args.append(a)
                base_remote(*a)
                self.agents[-1]["id"] = f"id-{len(self.agents)}"
                return {"id": self.agents[-1]["id"]}
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {
                    "id": "w", "owner_id": "me",
                    "steps": [
                        {"status_key": k, "handler": {"type": "none"}}
                        for k in ("todo", "in_progress", "in_review", "done")
                    ]
                }
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            if a[:2] == ("autopilot", "create"):
                self.ap_prompt = a[a.index("--description") + 1]
                self.ap_agent = a[a.index("--agent") + 1]
                return {"autopilot": {"id": "ap"}}
            if a[:2] == ("autopilot", "get"):
                return {
                    "autopilot": dict(
                        assignee_id=self.ap_agent,
                        project_id="p",
                        execution_mode="run_only",
                        description=self.ap_prompt,
                        status="active",
                    ),
                    "triggers": [],
                }
            if a[:2] == ("autopilot", "trigger-add"):
                return {}
            return base_remote(*a)

        with (
            patch.object(w, "cli", extended),
            patch.object(provision, "cli", extended),
            patch.object(api, "cli", extended),
            patch("setup_workflow.load_checks"),
        ):
            run_wizard(
                [
                    "--repo-dir",
                    str(self.repo),
                    "--non-interactive",
                    "--workspace",
                    "ws",
                    "--project",
                    "p",
                    "--machine",
                    "home",
                    "--roles",
                    "qa=codex dev=codex review=codex verify=codex",
                    "--allow-dispatcher",
                    "Leader",
                    "--apply",
                ]
            )
            self.assertIn("--permission-mode", self.created_args[0])
            self.assertIn("public_to", self.created_args[0])
            self.assertIn("lead", self.created_args[0])
            manifest = api.load(self.repo / ".multica/local-node-alex.json")
            self.assertEqual(manifest["allow_dispatchers"], ["lead"])
            self.assertTrue(all(a.get("agent_id") for a in manifest["agents"]))

            common = ["--repo-dir", str(self.repo), "--non-interactive", "--team", "--reuse", "--scan-publish", "allow", "--ci-check", "Build"]
            run_wizard(common + ["--allow-issue-member", "Leader"])
            self.assertEqual(w.provision_native.call_args.kwargs["args"].issue_members, ["lead"])
            self.assertEqual(w.provision_native.call_args.kwargs["args"].merge_policy, "auto")
            self.assertEqual(w.provision_native.call_args.kwargs["args"].ci_mode, "configured")
            self.assertEqual(w.provision_native.call_args.kwargs["args"].ci_checks, ["Build"])
            run_wizard(common + ["--merge-policy", "manual"])
            self.assertEqual(w.provision_native.call_args.kwargs["args"].merge_policy, "manual")
            self.assertFalse((self.repo / ".multica/team.json").exists())
            run_wizard(common + ["--apply"])
            team_cfg = api.load(self.repo / ".multica/team.json")
            for name in ("team.json", "dispatch-p.json", "dispatch-p.tmp", "dispatch-p.lock"):
                path = ".multica/" + name
                self.assertEqual(git(self.repo, "check-ignore", "--", path), path)
            ignore = self.repo / ".multica/.gitignore"
            ignore.write_text("custom-rule\n", encoding="utf-8")
            w.initialize_home(self.repo / ".multica")
            self.assertEqual(ignore.read_text(encoding="utf-8"), "custom-rule\n")
            self.assertEqual(team_cfg["repository"], repository_id(self.repo))
            self.assertEqual(team_cfg["branch"], manifest["branch"])
            self.assertEqual(team_cfg["workflow_version"], WORKFLOW_VERSION)
            for role in ("qa", "dev", "review", "verify"):
                self.assertEqual(len(team_cfg[role]), 1)

    def test_setup_blocks_before_login_when_local_tools_missing_but_cleanup_still_runs(self):
        stderr = io.StringIO()
        with (
            patch.object(w, "ensure_local_tools", side_effect=RuntimeError("缺少 ego-browser 和 cua-driver")) as check,
            patch.object(w, "login") as login_mock,
            patch("sys.stderr", stderr),
            self.assertRaises(SystemExit) as error,
        ):
            w.main(["--repo-dir", str(self.repo), "--state-dir", str(self.repo / ".multica"),
                    "--mode", "member", "--non-interactive"])
        self.assertEqual(error.exception.code, 1)
        self.assertIn("ego-browser", stderr.getvalue())
        self.assertIn("cua-driver", stderr.getvalue())
        check.assert_called_once()
        login_mock.assert_not_called()

        with (
            patch.object(w, "ensure_local_tools", side_effect=AssertionError("cleanup must not require local tools")),
            patch("cleanup.cleanup", return_value=None) as cleanup_mock,
        ):
            w.main(["--repo-dir", str(self.repo), "--state-dir", str(self.repo / ".multica"),
                    "--mode", "cleanup", "--non-interactive"])
        cleanup_mock.assert_called_once()

    def test_bootstrap_scan_runs_after_team_and_set_completion(self):
        home = self.repo / ".multica"
        observed = {}

        def fake_provision(team, *a, **kw):
            observed["trigger_scan"] = kw.get("trigger_scan")
            return dict(team, scan_bootstrap={"action": "deferred"})

        def failing_bootstrap(*a, **kw):
            observed["team_exists"] = (home / "team.json").exists()
            observed["provisioning"] = api.load(home / "set.json").get("provisioning")
            raise RuntimeError("transient trigger failure")

        def extended(*a, **kw):
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {"id": "w", "owner_id": "me", "steps": [{"status_key": k, "handler": {"type": "none"}} for k in ("todo", "in_progress", "in_review", "done")]}
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            return self.remote(*a)

        stderr = io.StringIO()
        with (
            patch.object(w, "cli", extended),
            patch.object(provision, "cli", extended),
            patch.object(api, "cli", extended),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=fake_provision),
            patch.object(w, "bootstrap_scan_if_needed", side_effect=failing_bootstrap),
            patch("sys.stderr", stderr),
            self.assertRaises(SystemExit) as error,
        ):
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--mode", "admin", "--team", "--non-interactive",
                "--workspace", "ws", "--project", "p", "--member", "alex", "--machine", "home",
                "--tech-lead", "lead",
                "--roles", "qa=codex dev=codex review=codex verify=codex",
                "--postfix", "", "--verify-commit", "deny", "--verify-push", "deny",
                "--verify-merge", "deny", "--verify-ci-branch", "deny",
                "--issue-private", "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])
        self.assertEqual(error.exception.code, 1)
        self.assertIn("transient trigger failure", stderr.getvalue())
        self.assertIs(observed.get("trigger_scan"), False)
        self.assertTrue(observed.get("team_exists"))
        self.assertFalse(observed.get("provisioning"))
        self.assertEqual(api.load(home / "set.json")["set_id"], "admin")
        self.assertEqual(api.load(home / "local-node-alex.json")["set_id"], "admin")
        self.assertEqual(api.load(home / "team.json")["set_id"], "admin")

    def test_first_admin_setup_uses_admin_set_id_including_interactive_mode(self):
        home = self.repo / ".multica"

        def fake_provision(team, *a, **kw):
            return dict(team)

        def extended(*a, **kw):
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {"id": "w", "owner_id": "me", "steps": [{"status_key": k, "handler": {"type": "none"}} for k in ("todo", "in_progress", "in_review", "done")]}
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            return self.remote(*a)

        with (
            patch.object(w, "cli", extended),
            patch.object(provision, "cli", extended),
            patch.object(api, "cli", extended),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=fake_provision),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch("builtins.input", side_effect=["2", "", "y", "n"]),
        ):
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--workspace", "ws", "--project", "p", "--member", "alex", "--machine", "home",
                "--tech-lead", "lead",
                "--roles", "qa=codex dev=codex review=codex verify=codex",
                "--postfix=-{set}", "--verify-commit", "deny", "--verify-push", "deny",
                "--verify-merge", "deny", "--verify-ci-branch", "deny",
                "--issue-private", "--scan-publish", "split", "--merge-policy", "auto", "--ci-mode", "verify-only",
            ])
        self.assertEqual(api.load(home / "set.json")["set_id"], "admin")
        manifest = api.load(home / "local-node-alex.json")
        self.assertEqual(manifest["set_id"], "admin")
        self.assertEqual(api.load(home / "team.json")["set_id"], "admin")
        self.assertIn("mtw:Dev-alex-admin", [n["agent_name"] for n in manifest["agents"]])
        # Without the shared workflow password nothing online may change, so members are not touched.
        self.sync_members.assert_not_called()
        with (
            patch.object(w, "cli", extended),
            patch.object(provision, "cli", extended),
            patch.object(api, "cli", extended),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=fake_provision),
            patch.object(w, "setup_initial_workflow_password", return_value=dict(status="configured")),
        ):
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])
        # A full administrator update ends by moving enrolled member nodes to the same release.
        self.sync_members.assert_called_once_with(home, self.repo, force=False)

    def test_first_admin_setup_password_is_mandatory_in_a_real_terminal(self):
        import password_gate as gate
        home = self.repo / ".multica"
        home.mkdir(parents=True, exist_ok=True)
        w.write_json(home / "native.json", dict(workspace="ws", project="p", control_issue="ctrl"))

        # 0) Missing native.json: no setup attempt, but the agent-facing marker and terminal command are printed.
        empty = self.repo / ".multica-empty"
        empty.mkdir()
        buf = io.StringIO()
        with patch("sys.stdout", buf), patch.object(gate, "password_enabled", side_effect=AssertionError):
            res = w.setup_initial_workflow_password(empty, interactive=True)
        self.assertEqual(res["status"], "missing_native")
        self.assertIn(gate.ACTION_MARKER, buf.getvalue())
        self.assertIn("--workflow-access authorize --state-dir", buf.getvalue())

        # 1) Already configured on CONTROL: nothing is launched and nothing is reset.
        with (
            patch.object(gate, "password_enabled", return_value=True),
            patch.object(gate.subprocess, "run", side_effect=AssertionError("must not run")),
            patch.object(gate, "launch_window", side_effect=AssertionError("must not open")),
        ):
            self.assertEqual(w.setup_initial_workflow_password(home, interactive=True)["status"], "already_set")

        # 2) Interactive: the prompt runs in this very terminal; it is not skippable, only aborted with Ctrl+C.
        state = dict(enabled=False)
        seen = []
        def terminal_run(cmd, **kw):
            seen.append((cmd, kw))
            self.assertNotIn("capture_output", kw)
            state["enabled"] = True
            return w.subprocess.CompletedProcess(cmd, 0)
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "password_enabled", side_effect=lambda h: state["enabled"]),
            patch.object(gate.subprocess, "run", side_effect=terminal_run),
            patch.object(gate, "launch_window", side_effect=AssertionError("interactive never opens a window")),
        ):
            self.assertEqual(w.setup_initial_workflow_password(home, interactive=True)["status"], "configured")
        self.assertEqual(seen[0][0], ["py", str(gate.WIZARD), "--workflow-access", "authorize", "--state-dir", str(home)])

        buf = io.StringIO()
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "password_enabled", return_value=False),
            patch.object(gate.subprocess, "run", side_effect=KeyboardInterrupt),
            patch("sys.stdout", buf),
        ):
            res = w.setup_initial_workflow_password(home, interactive=True)
        self.assertEqual(res, dict(status="pending", reason="not_set"))
        self.assertIn(gate.ACTION_MARKER, buf.getvalue())

        # 3) Non-interactive (agent): opens a terminal window for the human and waits for the live record.
        state = dict(enabled=False)
        opened = []
        class Window:
            def poll(self):
                return None
        def open_window(cmd):
            opened.append(cmd)
            state["enabled"] = True
            return Window()
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "password_enabled", side_effect=lambda h: state["enabled"]),
            patch.object(gate, "launch_window", side_effect=open_window),
            patch.object(gate.subprocess, "run", side_effect=AssertionError("agent terminal never prompts")),
            patch.object(gate.time, "sleep"),
        ):
            self.assertEqual(w.setup_initial_workflow_password(home, interactive=False)["status"], "configured")
        self.assertEqual(opened[0][-1], "--pause")
        self.assertIn("authorize", opened[0])

        # 4) No window possible: installation stays usable but marked pending, with the command for the human.
        buf = io.StringIO()
        with (
            patch.object(gate, "crypto_prefix", return_value=["py"]),
            patch.object(gate, "password_enabled", return_value=False),
            patch.object(gate, "launch_window", return_value=None),
            patch.object(gate.subprocess, "run", side_effect=AssertionError("must not run")),
            patch("sys.stdout", buf),
        ):
            res = w.setup_initial_workflow_password(home, interactive=False)
        self.assertEqual(res, dict(status="pending", reason="no_terminal"))
        self.assertIn(gate.ACTION_MARKER, buf.getvalue())
        self.assertIn("--workflow-access authorize --state-dir", buf.getvalue())

        # 5) Missing cryptography and uv: pending, with the pip command.
        buf = io.StringIO()
        with (
            patch.object(gate, "has_crypto", return_value=False),
            patch.object(gate.shutil, "which", return_value=None),
            patch.object(gate, "password_enabled", return_value=False),
            patch("sys.stdout", buf),
        ):
            res = w.setup_initial_workflow_password(home, interactive=True)
        self.assertEqual(res, dict(status="pending", reason="missing_crypto"))
        self.assertIn("pip install -r", buf.getvalue())

        # 6) Without cryptography the prompt runs through an isolated uv environment.
        with patch.object(gate, "has_crypto", return_value=False), patch.object(gate.shutil, "which", return_value="/usr/bin/uv"):
            prefix = gate.crypto_prefix()
        self.assertEqual(prefix[:2], ["/usr/bin/uv", "run"])
        self.assertIn("--with-requirements", prefix)

        self.assertEqual(
            w._format_cmd([r"C:\Program Files\Python312\python.exe", "wizard.py"], windows=True),
            r'& "C:\Program Files\Python312\python.exe" wizard.py',
        )
        self.assertEqual(
            w._format_cmd(["python", r"D:\work\proj(1)\$repo"], windows=True),
            'python "D:\\work\\proj(1)\\`$repo"',
        )
        self.assertEqual(
            w._format_cmd(["python", "/tmp/proj(1)/O'Brien"], windows=False),
            "python '/tmp/proj(1)/O'\"'\"'Brien'",
        )

    def test_configure_triggers_initial_password_only_on_first_admin_setup(self):
        from native_contract import CONTROL_STATUS, control_description, scope_digest
        home = self.repo / ".multica"

        def fake_provision(team, *a, **kw):
            if not kw.get("apply"):
                return dict(team)
            doc = dict(
                workspace="ws", project="p", owner="me", control_issue="ctrl",
                repository=team["repository"], repo_dir=str(self.repo), branch=team["branch"],
                workflow_version=WORKFLOW_VERSION, set_id=team["set_id"], installation_mode="admin",
                embedded=dict(dispatcher_agent="dispatch", control_issue="ctrl", merge_policy="auto"),
                agents=[dict(role="Dispatchbot", agent_id="dispatch")],
            )
            w.write_json(home / "native.json", doc)
            if not any(a_["id"] == "dispatch" for a_ in self.agents):
                self.agents.append(dict(
                    id="dispatch", name="mtw:Dispatch-alex", owner_id="me",
                    workspace_id="ws", runtime_id="r", status="idle",
                    instructions="MTW_NATIVE_DISPATCHER 1",
                ))
            scope = scope_digest(doc)
            self.project_controls = [dict(
                id="ctrl", workspace_id="ws", project_id="p",
                creator_type="member", creator_id="me", status=CONTROL_STATUS,
                description=control_description(scope),
                metadata=dict(mtw_native_scope=scope, mtw_dispatcher_id="dispatch"),
            )]
            return dict(team, control_issue="ctrl")

        def extended(*a, **kw):
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {"id": "w", "owner_id": "me", "steps": [{"status_key": k, "handler": {"type": "none"}} for k in ("todo", "in_progress", "in_review", "done")]}
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            if a[:2] == ("issue", "get") and a[2] == "ctrl":
                return self.project_controls[0]
            if a[:2] == ("agent", "get") and a[2] == "dispatch":
                return next(x for x in self.agents if x["id"] == "dispatch")
            return self.remote(*a)

        first_args = [
            "--repo-dir", str(self.repo), "--state-dir", str(home),
            "--mode", "admin", "--non-interactive",
            "--workspace", "ws", "--project", "p", "--member", "alex", "--machine", "home",
            "--tech-lead", "lead",
            "--roles", "qa=codex dev=codex review=codex verify=codex",
            "--postfix=", "--verify-commit", "deny", "--verify-push", "deny",
            "--verify-merge", "deny", "--verify-ci-branch", "deny",
            "--issue-private", "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
        ]
        with (
            patch.object(w, "cli", extended),
            patch.object(provision, "cli", extended),
            patch.object(api, "cli", extended),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=fake_provision),
            patch.object(w, "setup_initial_workflow_password") as pw_setup,
            patch("password_gate.require_update_authorization") as gate_check,
        ):
            w.main(first_args)
            pw_setup.assert_called_once_with(home, interactive=False)
            gate_check.assert_not_called()
            pw_setup.reset_mock()
            # Subsequent reuse update already has completed native.json -> must not re-run initial password setup.
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])
            pw_setup.assert_not_called()
            # ...but the online update itself requires the verified password.
            gate_check.assert_called_once_with(home, interactive=False, purpose="wizard-update",
                                               profile="", expected_actor="me")
            gate_check.reset_mock()
            # Preview never asks for the password; a refused password stops before any online change.
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only",
            ])
            gate_check.assert_not_called()
            gate_check.side_effect = ValueError("未通过共享工作流授权密码验证，已拒绝更新线上设置")
            with (
                patch.object(w, "pause_native", side_effect=AssertionError("must not reach online changes")),
                patch.object(w, "begin_set", side_effect=AssertionError("must not reach online changes")),
            ):
                with self.assertRaises(SystemExit):
                    w.main([
                        "--repo-dir", str(self.repo), "--state-dir", str(home),
                        "--set", "admin", "--reuse", "--non-interactive",
                        "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
                    ])
            gate_check.side_effect = None
            gate_check.reset_mock()
            # --force in an interactive terminal still prompts in the current terminal instead of treating it as headless.
            gate_check.side_effect = ValueError("stop after verifying interactive flag")
            with patch.object(w.sys, "stdin") as fake_stdin:
                fake_stdin.isatty.return_value = True
                with self.assertRaises(SystemExit):
                    w.main([
                        "--repo-dir", str(self.repo), "--state-dir", str(home),
                        "--set", "admin", "--reuse", "--force", "--profile", "selected",
                        "--verify-commit", "deny", "--verify-push", "deny",
                        "--verify-merge", "deny", "--verify-ci-branch", "deny",
                        "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
                    ])
            gate_check.assert_called_once_with(home, interactive=True, purpose="wizard-update",
                                               profile="selected", expected_actor="me")
            gate_check.side_effect = None
            gate_check.reset_mock()
            # Resuming an interrupted subsequent update (pending_registration=True while control_issue + embedded
            # already exist and provisioning=False) MUST STILL enforce the password gate and never bypass it.
            interrupted_update = dict(api.load(home / "native.json"), pending_registration=True)
            w.write_json(home / "native.json", interrupted_update)
            gate_check.reset_mock()
            pw_setup.reset_mock()
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])
            gate_check.assert_called_once_with(home, interactive=False, purpose="wizard-update",
                                               profile="", expected_actor="me")
            pw_setup.assert_not_called()
            gate_check.reset_mock()
            # Resuming an interrupted first admin setup (checkpointed control_issue without completed embedded state) still prompts.
            interrupted = dict(api.load(home / "native.json"), pending_registration=True)
            interrupted.pop("embedded", None)
            w.write_json(home / "native.json", interrupted)
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])
            pw_setup.assert_called_once_with(home, interactive=False)
            pw_setup.reset_mock()
            # Resuming when native.json finished writing but set.json still marks provisioning=True also prompts.
            set_doc = dict(api.load(home / "set.json"), provisioning=True)
            w.write_json(home / "set.json", set_doc)
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])
            pw_setup.assert_called_once_with(home, interactive=False)

    def test_force_reuse_update_succeeds_when_agent_list_omits_instructions(self):
        from native_contract import CONTROL_STATUS, control_description, scope_digest
        home = self.repo / ".multica"

        def fake_provision(team, *a, **kw):
            if not kw.get("apply"):
                return dict(team)
            doc = dict(
                workspace="ws", project="p", owner="me", control_issue="ctrl",
                repository=team["repository"], repo_dir=str(self.repo), branch=team["branch"],
                workflow_version=WORKFLOW_VERSION, set_id=team["set_id"], installation_mode="admin",
                embedded=dict(dispatcher_agent="dispatch", control_issue="ctrl", merge_policy="auto"),
                agents=[dict(role="Dispatchbot", agent_id="dispatch")],
            )
            w.write_json(home / "native.json", doc)
            if not any(a_["id"] == "dispatch" for a_ in self.agents):
                self.agents.append(dict(
                    id="dispatch", name="mtw:Dispatch-alex", owner_id="me",
                    workspace_id="ws", runtime_id="r", status="idle",
                    instructions="MTW_NATIVE_DISPATCHER 1",
                ))
            scope = scope_digest(doc)
            self.project_controls = [dict(
                id="ctrl", workspace_id="ws", project_id="p",
                creator_type="member", creator_id="me", status=CONTROL_STATUS,
                description=control_description(scope),
                metadata=dict(mtw_native_scope=scope, mtw_dispatcher_id="dispatch"),
            )]
            return dict(team, control_issue="ctrl")

        def list_omits_instructions(*a, **kw):
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {"id": "w", "owner_id": "me", "description": "",
                        "steps": [{"status_key": k, "handler": {"type": "none"}} for k in provision.WORKFLOW_STATUS_KEYS]}
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            if a[:2] == ("issue", "get") and a[2] == "ctrl":
                return self.project_controls[0]
            if a[:2] == ("agent", "list"):
                return [{k: v for k, v in row.items() if k != "instructions"} for row in self.remote(*a)]
            return self.remote(*a)

        first_args = [
            "--repo-dir", str(self.repo), "--state-dir", str(home),
            "--mode", "admin", "--non-interactive",
            "--workspace", "ws", "--project", "p", "--member", "alex", "--machine", "home",
            "--tech-lead", "lead",
            "--roles", "qa=codex dev=codex review=codex verify=codex",
            "--postfix=", "--verify-commit", "deny", "--verify-push", "deny",
            "--verify-merge", "deny", "--verify-ci-branch", "deny",
            "--issue-private", "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
        ]
        with (
            patch.object(w, "cli", list_omits_instructions),
            patch.object(provision, "cli", list_omits_instructions),
            patch.object(api, "cli", list_omits_instructions),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=fake_provision),
            patch.object(w, "setup_initial_workflow_password"),
        ):
            w.main(first_args)
            # Preview (--reuse --force without --apply) and apply (--reuse --force --apply) must both succeed.
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--force", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only",
            ])
            w.main([
                "--repo-dir", str(self.repo), "--state-dir", str(home),
                "--set", "admin", "--reuse", "--force", "--non-interactive",
                "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
            ])

    def test_fresh_admin_apply_with_real_cli_merges_newly_created_workers_for_team_sync(self):
        home = self.repo / ".multica"
        calls = []
        views = []

        def tracked_remote(*a, **kw):
            calls.append(a)
            if a[:2] == ("agent", "create"):
                self.remote(*a)
                return {"id": self.agents[-1]["id"]}
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {"id": "w", "owner_id": "me", "description": "",
                        "steps": [{"status_key": k, "handler": {"type": "none"}} for k in provision.WORKFLOW_STATUS_KEYS]}
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            if a[:2] == ("view", "list"):
                return list(views)
            if a[:2] == ("view", "create"):
                name = a[a.index("--name") + 1]
                v = {"id": f"v-{len(views) + 1}", "name": name, "scope": "project", "scope_id": "p",
                     "query": json.loads(a[a.index("--query") + 1])}
                views.append(v)
                return v
            if a[:3] == ("runtime", "profile", "list"):
                return []
            return self.remote(*a)

        first_args = [
            "--repo-dir", str(self.repo), "--state-dir", str(home),
            "--mode", "admin", "--non-interactive",
            "--workspace", "ws", "--project", "p", "--member", "alex", "--machine", "home",
            "--tech-lead", "lead",
            "--roles", "qa=codex dev=codex review=codex verify=codex",
            "--postfix=", "--verify-commit", "deny", "--verify-push", "deny",
            "--verify-merge", "deny", "--verify-ci-branch", "deny",
            "--issue-private", "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
        ]
        # Fresh workspace: zero existing agents before register().
        self.assertEqual(self.agents, [])
        with (
            patch.object(w, "cli", tracked_remote),
            patch.object(provision, "cli", tracked_remote),
            patch.object(api, "cli", tracked_remote),
            patch.object(api, "is_real_cli", return_value=True),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=lambda team, *a, **kw: dict(team)),
            patch.object(w, "setup_initial_workflow_password"),
        ):
            w.main(first_args)

        team_doc = json.loads((home / "team.json").read_text(encoding="utf-8"))
        for role in ("qa", "dev", "review", "verify"):
            self.assertEqual(len(team_doc[role]), 1, f"missing role {role} in synced team.json")
        # Ensure we didn't need an extra agent list after agent create when out_agents populated all new workers.
        last_create_idx = max(i for i, c in enumerate(calls) if c[:2] == ("agent", "create"))
        post_create_lists = [c for c in calls[last_create_idx + 1:] if c[:2] == ("agent", "list")]
        self.assertEqual(post_create_lists, [])

    def test_fresh_admin_apply_falls_back_to_agent_list_when_out_agents_incomplete(self):
        home = self.repo / ".multica"
        calls = []
        views = []
        orig_register = w.register

        def tracked_remote(*a, **kw):
            calls.append(a)
            if a[:2] == ("agent", "create"):
                self.remote(*a)
                return {"id": self.agents[-1]["id"]}
            if a[:3] == ("project", "workflow", "get"):
                return {"uses_default": False, "workflow": {"id": "w", "name": "mtw:QA-Dev-Verify p"}}
            if a[:2] == ("workflow", "list"):
                return [{"id": "w", "name": "mtw:QA-Dev-Verify p"}]
            if a[:2] == ("workflow", "get"):
                return {"id": "w", "owner_id": "me", "description": "",
                        "steps": [{"status_key": k, "handler": {"type": "none"}} for k in provision.WORKFLOW_STATUS_KEYS]}
            if a[:2] == ("label", "list"):
                return [{"name": x, "id": x, "resource_type": "issue"} for x in provision.LABELS]
            if a[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            if a[:2] == ("view", "list"):
                return list(views)
            if a[:2] == ("view", "create"):
                name = a[a.index("--name") + 1]
                v = {"id": f"v-{len(views) + 1}", "name": name, "scope": "project", "scope_id": "p",
                     "query": json.loads(a[a.index("--query") + 1])}
                views.append(v)
                return v
            if a[:3] == ("runtime", "profile", "list"):
                return []
            return self.remote(*a)

        def register_without_out_agents(*a, **kw):
            out = kw.get("out_agents")
            res = orig_register(*a, **kw)
            if isinstance(out, dict):
                out.clear()
            return res

        first_args = [
            "--repo-dir", str(self.repo), "--state-dir", str(home),
            "--mode", "admin", "--non-interactive",
            "--workspace", "ws", "--project", "p", "--member", "alex", "--machine", "home",
            "--tech-lead", "lead",
            "--roles", "qa=codex dev=codex review=codex verify=codex",
            "--postfix=", "--verify-commit", "deny", "--verify-push", "deny",
            "--verify-merge", "deny", "--verify-ci-branch", "deny",
            "--issue-private", "--scan-publish", "split", "--ci-mode", "verify-only", "--apply",
        ]
        with (
            patch.object(w, "cli", tracked_remote),
            patch.object(provision, "cli", tracked_remote),
            patch.object(api, "cli", tracked_remote),
            patch.object(api, "is_real_cli", return_value=True),
            patch.object(w, "register", side_effect=register_without_out_agents),
            patch("setup_workflow.load_checks"),
            patch.object(w, "provision_native", side_effect=lambda team, *a, **kw: dict(team)),
            patch.object(w, "setup_initial_workflow_password"),
        ):
            w.main(first_args)

        team_doc = json.loads((home / "team.json").read_text(encoding="utf-8"))
        for role in ("qa", "dev", "review", "verify"):
            self.assertEqual(len(team_doc[role]), 1)
        last_create_idx = max(i for i, c in enumerate(calls) if c[:2] == ("agent", "create"))
        post_create_lists = [c for c in calls[last_create_idx + 1:] if c[:2] == ("agent", "list")]
        self.assertGreaterEqual(len(post_create_lists), 1)

    def test_reuse_fast_wave_reports_clear_hint_when_profile_switched_away(self):
        home = (self.repo.parent / "cache-mismatch").resolve()
        home.mkdir()
        old_ws = "12ac36d9-97ac-484c-b00c-e763bf8221a1"
        old_proj = "434e4200-d2df-4f25-bac5-2c86f10c35e0"
        w.write_json(
            home / "set.json",
            dict(
                set_id="default",
                base_dir=str(home),
                base_name=home.name,
                hostname=w.socket.gethostname(),
                owner="me",
                workspace=old_ws,
                project=old_proj,
                repo_dir=str(self.repo),
                provisioning=False,
                branch="main",
                member="alex",
                machine="home",
                installation_mode="admin",
            ),
        )

        def mismatched_remote(*a, **kw):
            if a[:2] == ("workspace", "list"):
                return [{"id": "ebaf94d3-77e2-4fee-9014-d24a80d08493", "name": "OtherServer"}]
            if a[:2] == ("project", "list"):
                raise RuntimeError("('project', 'list'): The requested resource was not found.")
            return self.remote(*a)

        for err_msg in (
            "('project', 'list'): The requested resource was not found.",
            "('workspace', 'member', 'list'): 403 Forbidden: access denied",
        ):
            def _remote(*a, _msg=err_msg, **kw):
                if a[:2] == ("workspace", "list"):
                    self.assertIsNone(api.workspace_id.get())
                    return [{"id": "ebaf94d3-77e2-4fee-9014-d24a80d08493", "name": "OtherServer"}]
                if a[:2] == ("project", "list"):
                    raise RuntimeError(_msg)
                return mismatched_remote(*a, **kw)

            stderr = io.StringIO()
            with (
                patch.object(w, "cli", side_effect=_remote),
                patch.object(api, "cli", side_effect=_remote),
                patch.object(api, "is_real_cli", return_value=True),
                patch("sys.stderr", stderr),
                self.assertRaises(SystemExit) as ctx,
            ):
                w.main([
                    "--repo-dir", str(self.repo),
                    "--state-dir", str(home),
                    "--non-interactive", "--reuse",
                ])
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("--profile", stderr.getvalue())
            self.assertIn(old_ws, stderr.getvalue())


class WorkerEnvironmentRendering(unittest.TestCase):
    def setUp(self):
        self.scope = dict(workspace="ws", project="p", branch="main", repository="github.com/org/repo",
                          tech_lead="lead", workflow_version=WORKFLOW_VERSION)
        self.windows = dict(version=1, os="windows", python="3.15.2", tools=["git", "node"])
        self.linux = dict(version=1, os="linux", python="3.13.1", tools=["git"])

    def test_local_worker_replaces_cached_environment_without_mutating_scope(self):
        scope = dict(self.scope, execution_environment=self.windows)
        original = copy.deepcopy(scope)
        root = Path("local-worker")
        policy = dict(version=1, scope="fixed")
        with (
            patch.object(setup, "local_capabilities", return_value=self.linux) as observe,
            patch.object(setup, "common", return_value=root / ".git"),
            patch.object(setup, "workspace_policy", return_value=policy),
        ):
            text, actual_policy = setup.render_worker(
                scope, "dev", "worker", root / "wt", 2, root / "repo", root / "cache",
                root / "scripts", root / "worktrees", None,
            )
        observe.assert_called_once_with()
        self.assertEqual(execution.read_capabilities(text), self.linux)
        self.assertEqual(scope, original)
        self.assertIs(actual_policy, policy)
        self.assertTrue(setup.matches_scope(scope, dict(name="worker", instructions=text), "dev"))

    def test_text_renderer_uses_only_explicit_facts_not_foreign_path_style(self):
        cases = [
            (PurePosixPath("/Users/windows-worker"), None),
            (PurePosixPath("/Users/windows-worker"), {}),
            (PurePosixPath("/Users/windows-worker"), self.windows),
            (PureWindowsPath("C:/linux-worker"), self.linux),
        ]
        with patch.object(setup, "local_capabilities", side_effect=AssertionError("foreign host probe")):
            for root, environment in cases:
                with self.subTest(path=str(root), environment=environment):
                    scope = dict(self.scope)
                    if environment is not None:
                        scope["execution_environment"] = environment
                    original = copy.deepcopy(scope)
                    text = setup.render_worker_text(
                        scope, "dev", "remote", root / "wt", 2, root / "repo", root / "cache",
                        root / "scripts", {}, "",
                    )
                    self.assertEqual(execution.read_capabilities(text), environment or {})
                    self.assertEqual(scope, original)
            for malformed in (None, False, [], dict(self.windows, python="unknown")):
                with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                    setup.render_worker_text(
                        dict(self.scope, execution_environment=malformed), "dev", "remote",
                        PurePosixPath("/remote/wt"), 2, PurePosixPath("/remote/repo"),
                        PurePosixPath("/remote/cache"), PurePosixPath("/remote/scripts"), {}, "",
                    )


_PROV_AMBIENT_KEYS = (
    "MULTICA_AGENT_ID",
    "MULTICA_TASK_ID",
    "MULTICA_RUN_ID",
    "MULTICA_WORKSPACE_ID",
    "MULTICA_DAEMON_ID",
    "MULTICA_TASK_WORK_DIR",
    "MULTICA_TASK_ENV_FILE",
    "MULTICA_TASK_CONFIG_ROOT",
    "MULTICA_CLI_PATH",
    "MULTICA_GH_PATH",
)
_PROV_WS_ID = "11111111-1111-4111-8111-111111111111"
_PROV_PROJ_ID = "22222222-2222-4222-8222-222222222222"
_PROV_ADMIN_ID = "33333333-3333-4333-8333-333333333333"
_PROV_MEMBER_ID = "44444444-4444-4444-8444-444444444444"
_PROV_LEAD_ID = "55555555-5555-4555-8555-555555555555"

_PROV_CODEX_MODELS = [
    dict(
        slug="gpt-6.3-astra",
        priority=1,
        visibility="list",
        default_reasoning_level="medium",
        supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high", "xhigh")],
    ),
    dict(
        slug="gpt-6.2-sol",
        priority=3,
        visibility="list",
        default_reasoning_level="low",
        supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high", "xhigh")],
    ),
]

_PROV_AGY_MODELS = [
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-high",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-low",
]


def _prov_flag(args, flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default


def _prov_flags(args, flag):
    return [args[i + 1] for i, item in enumerate(args) if item == flag]


class _InMemoryProvisioningPlatform:
    """Full in-memory Multica CLI backend for unmocked wizard.py + native.py + node_refresh + cleanup workflows."""

    def __init__(self, host_device):
        import copy as _copy
        self._copy = _copy
        self.actor = _PROV_ADMIN_ID
        self.daemon_id = "daemon-admin"
        self.host_device = host_device
        self.writes = 0
        self._seq = 0
        self.avatar_uploads = []
        self.workspaces = [
            dict(id=_PROV_WS_ID, name="MTW Provisioning WS", slug="mtw-prov-ws", role="owner"),
        ]
        self.members = [
            dict(id=_PROV_ADMIN_ID, user_id=_PROV_ADMIN_ID, name="Alex Admin", github_login="alex", role="owner"),
            dict(id=_PROV_MEMBER_ID, user_id=_PROV_MEMBER_ID, name="Bob Member", github_login="bob", role="member"),
            dict(id=_PROV_LEAD_ID, user_id=_PROV_LEAD_ID, name="Tech Lead", github_login="lead", role="admin"),
        ]
        default_steps = [
            dict(status_key=k, handler=dict(type="none"), instructions="")
            for k in provision.WORKFLOW_STATUS_KEYS
        ]
        self.workflows = {
            "wf-default": dict(
                id="wf-default",
                name="Default Workflow",
                workspace_id=_PROV_WS_ID,
                owner_id=_PROV_ADMIN_ID,
                is_default=True,
                description="",
                project_ids=[],
                steps=_copy.deepcopy(default_steps),
            )
        }
        self.projects = {
            _PROV_PROJ_ID: dict(
                id=_PROV_PROJ_ID,
                workspace_id=_PROV_WS_ID,
                title="MTW Provisioning Project",
                lead_type="member",
                lead_id=_PROV_LEAD_ID,
                uses_default_workflow=True,
                workflow_id="wf-default",
            )
        }
        self.runtimes = [
            dict(
                id="rt-admin-codex",
                workspace_id=_PROV_WS_ID,
                owner_id=_PROV_ADMIN_ID,
                name="Admin Codex",
                provider="codex",
                status="online",
                daemon_id="daemon-admin",
                device_info=f"{host_device} · Windows",
            ),
            dict(
                id="rt-admin-agy",
                workspace_id=_PROV_WS_ID,
                owner_id=_PROV_ADMIN_ID,
                name="Admin Antigravity",
                provider="antigravity",
                status="online",
                daemon_id="daemon-admin",
                device_info=f"{host_device} · Windows",
            ),
            dict(
                id="rt-member-codex",
                workspace_id=_PROV_WS_ID,
                owner_id=_PROV_MEMBER_ID,
                name="Member Codex",
                provider="codex",
                status="online",
                daemon_id="daemon-member",
                device_info=f"{host_device} · Windows",
            ),
        ]
        self.runtime_profiles = []
        self.agents = {}
        self.agent_tasks = {}
        self.labels = {}
        self.views = {}
        self.autopilots = {}
        self.triggers = {}
        self.autopilot_runs = {}
        self.issues = {}

    def _next_id(self, prefix):
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def cli(self, *cmd, stdin=None, json_output=True):
        cp = self._copy.deepcopy
        if "--dry-run" in cmd:
            return {"dry_run": True}
        if cmd == ("workspace", "list"):
            return cp(self.workspaces)
        if cmd[:2] == ("workspace", "get"):
            return cp(self.workspaces[0])
        if cmd == ("user", "profile", "get"):
            member = next(m for m in self.members if m["user_id"] == self.actor)
            return dict(id=member["user_id"], name=member["name"], github_login=member["github_login"])
        if cmd == ("workspace", "member", "list"):
            return cp(self.members)
        if cmd == ("project", "list"):
            return cp(list(self.projects.values()))
        if cmd[:2] == ("project", "get"):
            return cp(self.projects[cmd[2]])
        if cmd[:3] == ("project", "workflow", "get"):
            proj = self.projects[cmd[3]]
            return dict(uses_default=bool(proj["uses_default_workflow"]), workflow=cp(self.workflows[proj["workflow_id"]]))
        if cmd[:3] == ("project", "workflow", "set"):
            self.writes += 1
            proj = self.projects[cmd[3]]
            wf_id = cmd[4]
            if wf_id == "default":
                proj["uses_default_workflow"] = True
                proj["workflow_id"] = "wf-default"
            else:
                proj["uses_default_workflow"] = False
                proj["workflow_id"] = wf_id
                wf = self.workflows[wf_id]
                if proj["id"] not in wf["project_ids"]:
                    wf["project_ids"].append(proj["id"])
            return {}
        if cmd == ("workflow", "list"):
            return cp([wf for wid, wf in self.workflows.items() if wid != "wf-default"])
        if cmd[:2] == ("workflow", "get"):
            return cp(self.workflows[cmd[2]])
        if cmd[:2] == ("workflow", "create"):
            self.writes += 1
            wid = self._next_id("wf")
            steps_raw = json.loads(Path(_prov_flag(cmd, "--steps-file")).read_text(encoding="utf-8"))
            steps = [
                dict(status_key=s["status_key"], handler=s.get("handler") or dict(type="none"), instructions=s.get("instructions") or "")
                for s in steps_raw
            ]
            wf = dict(
                id=wid,
                name=_prov_flag(cmd, "--name"),
                workspace_id=_PROV_WS_ID,
                owner_id=self.actor,
                is_default=False,
                description=_prov_flag(cmd, "--description", ""),
                project_ids=[],
                steps=steps,
            )
            self.workflows[wid] = wf
            return cp(wf)
        if cmd[:2] == ("workflow", "update"):
            self.writes += 1
            wf = self.workflows[cmd[2]]
            if "--name" in cmd:
                wf["name"] = _prov_flag(cmd, "--name")
            if "--description" in cmd:
                wf["description"] = _prov_flag(cmd, "--description")
            if "--steps-file" in cmd:
                steps_raw = json.loads(Path(_prov_flag(cmd, "--steps-file")).read_text(encoding="utf-8"))
                wf["steps"] = [
                    dict(status_key=s["status_key"], handler=s.get("handler") or dict(type="none"), instructions=s.get("instructions") or "")
                    for s in steps_raw
                ]
            return cp(wf)
        if cmd[:2] == ("workflow", "delete"):
            self.writes += 1
            self.workflows.pop(cmd[2], None)
            return {}
        if cmd == ("runtime", "list"):
            return cp(self.runtimes)
        if cmd == ("runtime", "profile", "list"):
            return cp(self.runtime_profiles)
        if cmd[:3] == ("runtime", "profile", "create"):
            self.writes += 1
            rpid = self._next_id("rp")
            daemon_id = _prov_flag(cmd, "--daemon-id")
            rp = dict(
                id=rpid,
                daemon_id=daemon_id,
                display_name=_prov_flag(cmd, "--display-name"),
                command_name=_prov_flag(cmd, "--command-name"),
                protocol_family=_prov_flag(cmd, "--protocol-family"),
                fixed_args=json.loads(_prov_flag(cmd, "--fixed-args", "[]")),
                description=_prov_flag(cmd, "--description", ""),
                enabled=True,
            )
            self.runtime_profiles.append(rp)
            self.runtimes.append(
                dict(
                    id=f"rt-{rpid}",
                    workspace_id=_PROV_WS_ID,
                    owner_id=self.actor,
                    name=rp["display_name"],
                    provider=rp["protocol_family"],
                    profile_id=rpid,
                    daemon_id=daemon_id,
                    device_info=f"{self.host_device} · Profile",
                    status="online",
                )
            )
            return cp(rp)
        if cmd[:3] == ("runtime", "profile", "update"):
            self.writes += 1
            rp = next(p for p in self.runtime_profiles if p["id"] == cmd[3])
            if "--command-name" in cmd:
                rp["command_name"] = _prov_flag(cmd, "--command-name")
            if "--fixed-args" in cmd:
                rp["fixed_args"] = json.loads(_prov_flag(cmd, "--fixed-args"))
            if "--enabled" in cmd:
                rp["enabled"] = True
            if "--disabled" in cmd:
                rp["enabled"] = False
            return cp(rp)
        if cmd[:3] == ("runtime", "profile", "delete"):
            self.writes += 1
            rpid = cmd[3]
            self.runtime_profiles = [p for p in self.runtime_profiles if p["id"] != rpid]
            self.runtimes = [r for r in self.runtimes if r.get("profile_id") != rpid]
            return {}
        if cmd == ("label", "list"):
            return cp(list(self.labels.values()))
        if cmd[:2] == ("label", "create"):
            self.writes += 1
            lid = self._next_id("lbl")
            row = dict(id=lid, name=_prov_flag(cmd, "--name"), color=_prov_flag(cmd, "--color", "#4768B2"), resource_type="issue", usage_count=0)
            self.labels[lid] = row
            return cp(row)
        if cmd[:2] == ("label", "update"):
            self.writes += 1
            row = self.labels[cmd[2]]
            if "--name" in cmd:
                row["name"] = _prov_flag(cmd, "--name")
            return cp(row)
        if cmd[:2] == ("label", "delete"):
            self.writes += 1
            self.labels.pop(cmd[2], None)
            return {}
        if cmd == ("view", "list"):
            return cp(list(self.views.values()))
        if cmd[:2] == ("view", "get"):
            return cp(self.views[cmd[2]])
        if cmd[:2] == ("view", "create"):
            self.writes += 1
            vid = self._next_id("view")
            query = {"labelFilters": _prov_flags(cmd, "--label")} if "--label" in cmd else {}
            negated = _prov_flags(cmd, "--negate")
            if negated:
                query["negatedFilters"] = negated
            v = dict(
                id=vid,
                name=_prov_flag(cmd, "--name"),
                workspace_id=_PROV_WS_ID,
                owner_id=self.actor,
                scope_type="project",
                scope_id=_prov_flag(cmd, "--project"),
                visibility=_prov_flag(cmd, "--visibility", "workspace"),
                display={"viewMode": _prov_flag(cmd, "--view-mode", "board")},
                query=query,
            )
            self.views[vid] = v
            return cp(v)
        if cmd[:2] == ("view", "update"):
            self.writes += 1
            v = self.views[cmd[2]]
            if "--name" in cmd:
                v["name"] = _prov_flag(cmd, "--name")
            if "--visibility" in cmd:
                v["visibility"] = _prov_flag(cmd, "--visibility")
            if "--view-mode" in cmd:
                v["display"] = {"viewMode": _prov_flag(cmd, "--view-mode")}
            if "--clear-filters" in cmd or "--label" in cmd:
                query = {"labelFilters": _prov_flags(cmd, "--label")} if "--label" in cmd else {}
                negated = _prov_flags(cmd, "--negate")
                if negated:
                    query["negatedFilters"] = negated
                v["query"] = query
            return cp(v)
        if cmd[:2] == ("view", "delete"):
            self.writes += 1
            self.views.pop(cmd[2], None)
            return {}
        if cmd[:2] == ("agent", "list"):
            inc = "--include-archived" in cmd
            return cp([a for a in self.agents.values() if inc or not a.get("archived_at")])
        if cmd[:2] == ("agent", "get"):
            return cp(self.agents[cmd[2]])
        if cmd[:2] == ("agent", "tasks"):
            return cp(self.agent_tasks.get(cmd[2], []))
        if cmd[:3] == ("agent", "env", "get"):
            env = self.agents[cmd[3]].get("custom_env", {})
            return dict(agent_id=cmd[3], custom_env=dict(env) if "--show-values" in cmd else dict.fromkeys(env, "****"))
        if cmd[:3] == ("agent", "env", "set"):
            self.writes += 1
            ag = self.agents[cmd[3]]
            cur = dict(ag.get("custom_env", {}))
            for k, val in json.loads(stdin or "{}").items():
                if val != "****":
                    cur[k] = val
            ag["custom_env"] = cur
            return {}
        if cmd[:2] == ("agent", "avatar"):
            self.writes += 1
            agent = self.agents[cmd[2]]
            self.avatar_uploads.append((agent["name"], Path(_prov_flag(cmd, "--file")).name))
            upload_id = self._next_id("portrait")
            agent["avatar_url"] = "/api/avatars/signature/" + upload_id + ".png"
            return dict(agent_id=cmd[2], id=upload_id, avatar_url=agent["avatar_url"])
        if cmd[:2] == ("agent", "create"):
            self.writes += 1
            aid = self._next_id("ag")
            ag = dict(
                id=aid,
                workspace_id=_PROV_WS_ID,
                owner_id=self.actor,
                name=_prov_flag(cmd, "--name"),
                runtime_id=_prov_flag(cmd, "--runtime-id"),
                status="idle",
                archived_at=None,
                avatar_url="/api/agent-avatars/v1/1.png",
                max_concurrent_tasks=int(_prov_flag(cmd, "--max-concurrent-tasks", "1")),
                instructions=_prov_flag(cmd, "--instructions", ""),
                custom_args=json.loads(_prov_flag(cmd, "--custom-args", "[]")),
                model=_prov_flag(cmd, "--model", ""),
                thinking_level=_prov_flag(cmd, "--thinking-level", ""),
                permission_mode=_prov_flag(cmd, "--permission-mode", "private"),
                public_to_workspace="--public-to-workspace" in cmd and "--public-to-workspace=false" not in cmd,
                public_to_member_ids=_prov_flags(cmd, "--public-to-member"),
            )
            self.agents[aid] = ag
            return cp(ag)
        if cmd[:2] == ("agent", "update"):
            self.writes += 1
            ag = self.agents[cmd[2]]
            for flag, field in (
                ("--name", "name"),
                ("--runtime-id", "runtime_id"),
                ("--instructions", "instructions"),
                ("--model", "model"),
                ("--thinking-level", "thinking_level"),
            ):
                if flag in cmd:
                    ag[field] = _prov_flag(cmd, flag)
            if "--max-concurrent-tasks" in cmd:
                ag["max_concurrent_tasks"] = int(_prov_flag(cmd, "--max-concurrent-tasks"))
            if "--custom-args" in cmd:
                ag["custom_args"] = json.loads(_prov_flag(cmd, "--custom-args"))
            if "--permission-mode" in cmd:
                ag["permission_mode"] = _prov_flag(cmd, "--permission-mode")
                ag["public_to_workspace"] = "--public-to-workspace" in cmd and "--public-to-workspace=false" not in cmd
                ag["public_to_member_ids"] = _prov_flags(cmd, "--public-to-member")
            return cp(ag)
        if cmd[:2] == ("agent", "archive"):
            self.writes += 1
            ag = self.agents[cmd[2]]
            ag["status"] = "archived"
            ag["archived_at"] = "2026-12-26T00:00:00Z"
            return {}
        if cmd[:2] == ("autopilot", "list"):
            rows = list(self.autopilots.values())
            if "--project" in cmd:
                pid = _prov_flag(cmd, "--project")
                rows = [r for r in rows if r.get("project_id") == pid]
            return dict(autopilots=cp(rows), total=len(rows))
        if cmd[:2] == ("autopilot", "get"):
            apid = cmd[2]
            if apid not in self.autopilots:
                raise RuntimeError(f"autopilot not found: {apid}")
            return dict(autopilot=cp(self.autopilots[apid]), triggers=cp(self.triggers.get(apid, [])), collaborators=[])
        if cmd[:2] == ("autopilot", "create"):
            self.writes += 1
            apid = self._next_id("ap")
            ap = dict(
                id=apid,
                workspace_id=_PROV_WS_ID,
                project_id=_prov_flag(cmd, "--project"),
                title=_prov_flag(cmd, "--title"),
                description=_prov_flag(cmd, "--description", ""),
                execution_mode=_prov_flag(cmd, "--mode", "run_only"),
                assignee_type="agent",
                assignee_id=_prov_flag(cmd, "--agent"),
                status="active",
                created_by_type="member",
                created_by_id=self.actor,
                updated_at=f"2026-12-31T00:00:00.{self.writes:06d}Z",
            )
            self.autopilots[apid] = ap
            self.triggers[apid] = []
            return dict(autopilot=cp(ap))
        if cmd[:2] == ("autopilot", "update"):
            self.writes += 1
            ap = self.autopilots[cmd[2]]
            for flag, field in (
                ("--status", "status"),
                ("--title", "title"),
                ("--description", "description"),
                ("--agent", "assignee_id"),
                ("--mode", "execution_mode"),
            ):
                if flag in cmd:
                    ap[field] = _prov_flag(cmd, flag)
            ap["updated_at"] = f"2026-12-31T00:00:00.{self.writes:06d}Z"
            return dict(autopilot=cp(ap))
        if cmd[:2] == ("autopilot", "trigger-add"):
            self.writes += 1
            apid = cmd[2]
            trig = dict(
                id=self._next_id("trig"),
                autopilot_id=apid,
                kind=_prov_flag(cmd, "--kind", "schedule"),
                enabled=True,
                cron_expression=_prov_flag(cmd, "--cron", ""),
                timezone=_prov_flag(cmd, "--timezone", "Asia/Shanghai"),
                next_run_at="2099-01-01T00:00:00Z",
            )
            self.triggers.setdefault(apid, []).append(trig)
            return cp(trig)
        if cmd[:2] == ("autopilot", "trigger-update"):
            self.writes += 1
            trig = next(t for t in self.triggers[cmd[2]] if t["id"] == cmd[3])
            if "--cron" in cmd:
                trig["cron_expression"] = _prov_flag(cmd, "--cron")
            if "--timezone" in cmd:
                trig["timezone"] = _prov_flag(cmd, "--timezone")
            return cp(trig)
        if cmd[:2] == ("autopilot", "runs"):
            rows = cp(self.autopilot_runs.get(cmd[2], []))
            return dict(runs=rows, total=len(rows))
        if cmd[:2] == ("autopilot", "trigger"):
            self.writes += 1
            return dict(run_id=self._next_id("run"))
        if cmd[:2] == ("autopilot", "delete"):
            if json_output:
                raise AssertionError("autopilot delete does not accept --output json")
            self.writes += 1
            self.autopilots.pop(cmd[2], None)
            self.triggers.pop(cmd[2], None)
            return {}
        if cmd[:2] == ("issue", "list"):
            rows = list(self.issues.values())
            if "--project" in cmd:
                pid = _prov_flag(cmd, "--project")
                rows = [r for r in rows if r.get("project_id") == pid]
            if "--status" in cmd:
                wanted = set(_prov_flag(cmd, "--status").split(","))
                rows = [r for r in rows if r.get("status") in wanted]
            elif "--include-closed" not in cmd:
                rows = [r for r in rows if r.get("status") not in ("done", "cancelled")]
            return dict(issues=cp(rows), total=len(rows), has_more=False, offset=0)
        if cmd[:2] == ("issue", "get"):
            iid = cmd[2]
            if iid not in self.issues:
                raise RuntimeError("The requested resource was not found.")
            return cp(self.issues[iid])
        if cmd[:2] == ("issue", "create"):
            self.writes += 1
            iid = self._next_id("iss")
            issue = dict(
                id=iid,
                workspace_id=_PROV_WS_ID,
                project_id=_prov_flag(cmd, "--project"),
                creator_type="member",
                creator_id=self.actor,
                title=_prov_flag(cmd, "--title"),
                description=(stdin or ""),
                status=_prov_flag(cmd, "--status", "backlog"),
                assignee_id=None,
                labels=[],
                metadata={},
            )
            self.issues[iid] = issue
            return cp(issue)
        if cmd[:2] == ("issue", "status"):
            self.writes += 1
            self.issues[cmd[2]]["status"] = cmd[3]
            return cp(self.issues[cmd[2]])
        if cmd[:3] == ("issue", "label", "add"):
            self.writes += 1
            issue = self.issues[cmd[3]]
            lbl = self.labels[cmd[4]]
            if not any(x["id"] == lbl["id"] for x in issue["labels"]):
                issue["labels"].append(cp(lbl))
            return {}
        if cmd[:3] == ("issue", "metadata", "set"):
            self.writes += 1
            self.issues[cmd[3]]["metadata"][_prov_flag(cmd, "--key")] = _prov_flag(cmd, "--value")
            return {}
        if cmd[:3] == ("issue", "metadata", "delete"):
            self.writes += 1
            self.issues[cmd[3]]["metadata"].pop(_prov_flag(cmd, "--key"), None)
            return {}
        if cmd[:2] == ("issue", "runs"):
            return []
        if cmd[:2] == ("issue", "delete"):
            self.writes += 1
            self.issues.pop(cmd[2], None)
            return {}
        raise AssertionError(f"Unhandled mock CLI command: {cmd!r}")


class WizardAdminMemberProvisioningEndToEnd(unittest.TestCase):
    _VERIFIED_VERSION = ""

    @classmethod
    def setUpClass(cls):
        import os as _os
        import runtime_bundle as _rb
        if cls._VERIFIED_VERSION and (cls._VERIFIED_VERSION, sys.executable) in _rb._VERIFIED_SOURCES:
            return
        cls._VERIFIED_VERSION = _rb._version(_rb._files(_rb.SOURCE))
        if (cls._VERIFIED_VERSION, sys.executable) in _rb._VERIFIED_SOURCES:
            return
        env_restore = {k: _os.environ.get(k) for k in _PROV_AMBIENT_KEYS}
        try:
            for k in _PROV_AMBIENT_KEYS:
                _os.environ.pop(k, None)
            with tempfile.TemporaryDirectory() as tmp:
                _rb.runtime_scripts(Path(tmp), apply=True)
            _rb.mark_verified(cls._VERIFIED_VERSION)
        finally:
            for k, v in env_restore.items():
                if v is not None:
                    _os.environ[k] = v

    def setUp(self):
        import cleanup as cleanup_mod
        # Load the cleanup module before mocking workflow_access.roots. Its imported
        # reference otherwise retains this test's mock in a reused contract worker.
        import shared_cleanup  # noqa: F401
        import codex_binding
        import general_patrol_setup
        import native
        import os as _os
        import runtime_bundle as _rb
        import watchdog_setup
        import watchdog_verify
        import work_window
        import workflow_access
        from repo_fixture import clone_fixture, use_host_capabilities, use_runtime_fixture
        use_host_capabilities(self)
        use_runtime_fixture(self)

        if self._VERIFIED_VERSION:
            _rb.mark_verified(self._VERIFIED_VERSION)
        clean_env = {k: "" for k in _PROV_AMBIENT_KEYS}
        clean_env["MTW_PASSWORD_POPUP"] = "0"
        self.enterContext(patch.dict(_os.environ, clean_env))
        for k in _PROV_AMBIENT_KEYS:
            _os.environ.pop(k, None)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(api.workspace_id.set, None)
        self.addCleanup(api.profile.set, None)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        clone_fixture(self.repo)
        self.admin_home = self.root / "admin-state" / ".multica"
        self.member_home = self.root / "member-state" / ".multica"
        self.admin_wt = self.root / "admin-worktrees"
        self.member_wt = self.root / "member-worktrees"
        self._native = native

        host = w.socket.gethostname().split(".")[0].lower()
        self.platform = _InMemoryProvisioningPlatform(host)

        real_subprocess_run = api.subprocess.run

        def guarded_subprocess_run(cmd, *a, **kw):
            prog = Path(str(cmd[0])).stem.lower() if isinstance(cmd, (list, tuple)) and cmd else ""
            if prog in ("multica", "gh", "codex", "agy"):
                raise AssertionError(f"Hermetic test must never invoke external CLI subprocess: {cmd!r}")
            return real_subprocess_run(cmd, *a, **kw)

        self.enterContext(patch.object(api.subprocess, "run", side_effect=guarded_subprocess_run))
        for mod in (
            api,
            w,
            provision,
            native,
            cleanup_mod,
            codex_binding,
            general_patrol_setup,
            issue_views,
            resource_prefix,
            watchdog_setup,
            watchdog_verify,
            work_window,
            workflow_access,
        ):
            if hasattr(mod, "cli"):
                self.enterContext(patch.object(mod, "cli", side_effect=self.platform.cli))
        self.enterContext(patch.object(w, "ensure_local_tools", return_value={"ok": True, "tools": []}))
        self.enterContext(patch.object(w, "device_binding", return_value=None))
        self.enterContext(patch.object(native, "device_binding", return_value=None))
        self.enterContext(patch.object(provision, "check_account", return_value=None))
        self.enterContext(patch.object(task_environment, "host_defaults", return_value={}))
        self.enterContext(patch.object(model_settings, "codex_catalog", return_value=_PROV_CODEX_MODELS))
        self.enterContext(patch.object(model_settings, "antigravity_catalog", return_value=_PROV_AGY_MODELS))
        self.enterContext(patch("setup_workflow.load_checks"))
        self.enterContext(patch.object(w, "setup_initial_workflow_password", return_value={"status": "configured"}))
        self.enterContext(patch("password_gate.require_update_authorization", return_value=True))
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from native_contract import scope_digest
        signer = Ed25519PrivateKey.generate()
        key = dict(id="test-root", public=signer.public_key().public_bytes_raw().hex())

        def effective_key(cli, state, *, expected_actor):
            self.assertEqual(state["owner"], expected_actor)
            scope = dict(workspace=state["workspace"], project=state["project"], owner=expected_actor,
                         control=state["control_issue"], native=scope_digest(state))
            return dict(scope=scope), key

        self.enterContext(patch.object(workflow_access, "effective_key", side_effect=effective_key))
        self.enterContext(patch.object(workflow_access, "saved_signer", return_value=signer))
        self.enterContext(patch.object(workflow_access, "roots", return_value=[key]))
        self.enterContext(patch.object(cleanup_mod, "service_control", return_value=None))

    def _run_wizard(self, argv, *, actor=_PROV_ADMIN_ID, daemon_id="daemon-admin"):
        import contextlib as _ctx
        import os as _os
        self.platform.actor = actor
        self.platform.daemon_id = daemon_id
        buf = io.StringIO()
        with patch.dict(_os.environ, {"MULTICA_DAEMON_ID": daemon_id}), _ctx.redirect_stdout(buf):
            w.main(argv)
        return buf.getvalue()

    def _admin_base_args(self):
        return [
            "--non-interactive",
            "--mode", "admin",
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--worktree-root", str(self.admin_wt),
            "--workspace", _PROV_WS_ID,
            "--project", _PROV_PROJ_ID,
            "--member", "alex",
            "--machine", "desk",
            "--postfix=-{machine}-{engine}",
            "--tech-lead", _PROV_LEAD_ID,
            "--roles", "qa=codex dev=codex review=codex verify=codex",
            "--dispatch-engine", "codex",
            "--qa-surface", "cli",
            "--issue-workspace",
            "--scan-publish", "split",
            "--test-publish", "allow",
            "--ci-mode", "configured",
            "--ci-check", "Workflow contracts",
            "--merge-policy", "manual",
            "--work-window", "08:30-18:30",
            "--work-days", "mon,wed,fri",
            "--verify-commit", "allow",
            "--verify-push", "allow",
            "--verify-merge", "deny",
            "--verify-ci-branch", "manual",
        ]

    def test_fresh_admin_install_uploads_all_fourteen_portraits_and_reuse_preserves_them(self):
        self._run_wizard(self._admin_base_args() + ["--generalbot", "--apply"])
        preset = api.load(self.admin_home / "local-node-alex.json")["avatar_palettes"][_PROV_ADMIN_ID]
        expected = dict(Dev=f"dev-{preset}.png", Review=f"review-{preset}.png", Verify=f"verify-{preset}.png", QA=f"qa-{preset}.png",
                        Dispatch="dispatch.png", Issue="issue.png", Feature="feature.png", Explore="explore.png",
                        Testcase="testcase.png", General="general.png", Patrol="patrol.png", Watchdog="watchdog.png",
                        RSI="rsi.png", RSIFix="rsi-fix.png")
        observed = {name.removeprefix("mtw:").split("-", 1)[0]: filename
                    for name, filename in self.platform.avatar_uploads}
        self.assertEqual(observed, expected)
        self.assertEqual(len(self.platform.avatar_uploads), 14)
        self.assertTrue(all("/api/avatars/" in agent["avatar_url"] for agent in self.platform.agents.values()))
        self._run_wizard(["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home),
                          "--reuse", "--apply"])
        self.assertEqual(len(self.platform.avatar_uploads), 14)

    def test_patrol_portrait_failure_keeps_the_binding_for_a_retry_without_duplicate_agents(self):
        import bot_avatars
        original = bot_avatars.apply_avatar

        def fail_patrol(*args, **kwargs):
            if args[-1].name == "patrol.png":
                raise RuntimeError("portrait upload interrupted")
            return original(*args, **kwargs)

        with patch.object(bot_avatars, "apply_avatar", side_effect=fail_patrol):
            with self.assertRaises(SystemExit):
                self._run_wizard(self._admin_base_args() + ["--generalbot", "--apply"])
        binding = api.load(self.admin_home / "general-patrol-binding.json")
        self.assertIn(binding["agent"], self.platform.agents)
        self._run_wizard(["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home),
                          "--reuse", "--apply"])
        patrols = [agent for agent in self.platform.agents.values() if agent["name"].startswith("mtw:Patrol-")]
        self.assertEqual([agent["id"] for agent in patrols], [binding["agent"]])
        self.assertIn("/api/avatars/", patrols[0]["avatar_url"])

    def test_shared_codex_profile_reports_verified_history_once_on_update(self):
        first = self._run_wizard(self._admin_base_args() + ["--apply"])
        self.assertIn("Runtime 账户尚未核对", first)
        runtime = self.platform.runtimes[0]
        runtime["profile_id"] = "managed"
        root = self.admin_home / "account-runtime"
        root.mkdir()
        runner = root / "codex_account.py"
        runner.touch()
        self.platform.runtime_profiles.append(dict(id="managed", fixed_args=[str(runner)]))
        state = self._native.native_state(self.admin_home)
        agent = state["agents"][0]["agent_id"]
        source = self.root / "selected"
        source.mkdir()
        fingerprint = "1234567890abcdef"
        w.write_json(root / "binding.json", dict(workspace=state["workspace"], owner=state["owner"],
                     agent_ids=[agent], codex_home=str(source), account_fingerprint=fingerprint))
        proof = dict(runtime_id=runtime["id"], run_id="run", agent_id=agent, status="completed",
                     runtime_run_verified=True, account_fingerprint=fingerprint,
                     auth_resolved_path=str(source / "auth.json"))
        args = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home), "--reuse"]
        with patch.dict(w.os.environ, {"CODEX_HOME": str(source)}), patch("codex_accounts.account_proof", return_value=dict(
                home=str(source), account_fingerprint=fingerprint, api_verified=True, ordinary_usage_allowed=True)):
            w.write_json(root / "real-run-verification.json", dict(proof, actual_account_api_verified=True))
            preview = self._run_wizard(args)
            w.write_json(root / "restart-verification.json", dict(proof, auth_link_verified_at_launch=True,
                         launch_account_source_api_verified=True))
            applied = self._run_wizard(args + ["--force", "--apply"])
        for output in (preview, applied):
            self.assertEqual(output.count("历史 Run 已核对 Runtime 账户"), 1)
            self.assertIn("本次未实时复核", output)
            self.assertIn("历史认证目录与安装会话一致", output)
            self.assertNotIn("尚未核对", output)
            self.assertNotIn(fingerprint, output)
        context = self._native.native_state(self.admin_home)["auth_context"]
        self.assertFalse(context["runtime_account_verified"])
        self.assertNotIn("expected_runtime", context)

    def test_regular_and_force_updates_preserve_team_settings_and_unregistered_lookalikes(self):
        self._run_wizard(self._admin_base_args() + ["--apply"])
        state = self._native.native_state(self.admin_home)
        platform = self.platform
        resources = (platform.agents, platform.autopilots, platform.views, platform.workflows, platform.labels)
        for owner in (_PROV_MEMBER_ID, _PROV_ADMIN_ID):
            key = "personal-" + owner
            name = "mtw:" + key
            platform.agents[key] = dict(next(iter(platform.agents.values())), id=key, owner_id=owner,
                                        name=name, instructions=f"Project `{state['project']}`")
            platform.autopilots[key] = dict(id=key, title=name, workspace_id=state["workspace"],
                                            created_by_type="member", created_by_id=owner,
                                            project_id=state["project"], description="team settings")
            platform.views[key] = dict(id=key, name=name, owner_id=owner, workspace_id=state["workspace"],
                                       scope_type="project", scope_id=state["project"], query={})
            platform.workflows[key] = dict(id=key, name=name, owner_id=owner, project_ids=[], steps=[])
            platform.labels[key] = dict(id=key, name=name, created_by_id=owner, resource_type="issue", usage_count=0)
        def personal():
            return [{k: v for k, v in rows.items() if k.startswith("personal-")} for rows in resources]
        before = platform._copy.deepcopy(personal())
        args = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home), "--reuse"]
        for flags in ([], ["--force"]):
            with self.subTest(flags=flags):
                writes = platform.writes
                self._run_wizard(args + flags)
                self.assertEqual(writes, platform.writes)
                self._run_wizard(args + flags + ["--apply"])
                self.assertEqual(personal(), before)

    def test_force_admin_update_preserves_busy_delivery_and_manual_schedule_pause(self):
        self._run_wizard(self._admin_base_args() + ["--apply"])
        state = self._native.native_state(self.admin_home)
        control = self.platform.issues[state["control_issue"]]
        verify = state["verify"][0]
        slot = json.dumps(dict(issue="delivery", ticket="keep-verify-ticket", pr=17, verify=verify))
        control["metadata"]["mtw_native_merge_slot"] = slot
        self.platform.issues["delivery"] = dict(id="delivery", workspace_id=state["workspace"],
            project_id=state["project"], status="in_review", assignee_id=verify, assignee_type="agent", labels=[],
            metadata={"mtw_native_scope": control["metadata"]["mtw_native_scope"],
                      "mtw_ticket": "keep-verify-ticket", "mtw_native_claim": "keep-claim"})
        self.platform.agent_tasks[verify] = [dict(id="live-delivery", issue_id="delivery", agent_id=verify,
                                                status="running")]
        for saved_node in state["agents"]:
            self.platform.agents[saved_node["agent_id"]]["status"] = "working"
        self.platform.autopilots[state["qa_autopilot_id"]]["status"] = "paused"
        task = copy.deepcopy(self.platform.issues["delivery"])
        running = copy.deepcopy(self.platform.agent_tasks[verify])
        statuses = {key: row["status"] for key, row in self.platform.autopilots.items()}
        args = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home), "--reuse"]

        with self.assertRaises(SystemExit):
            self._run_wizard(args + ["--apply"])
        self._run_wizard(args + ["--force", "--apply"])

        self.assertEqual(control["metadata"]["mtw_native_merge_slot"], slot)
        self.assertEqual(self.platform.issues["delivery"], task)
        self.assertEqual(self.platform.agent_tasks[verify], running)
        self.assertEqual({key: row["status"] for key, row in self.platform.autopilots.items()}, statuses)
        self.assertTrue(list((self.admin_home / "force-updates").glob("*/snapshot.json")))

    def test_force_failure_resumes_only_rules_paused_for_this_update(self):
        self._run_wizard(self._admin_base_args() + ["--apply"])
        state = self._native.native_state(self.admin_home)
        self.platform.autopilots[state["qa_autopilot_id"]]["status"] = "paused"
        before = {key: row["status"] for key, row in self.platform.autopilots.items()}
        original = w.register

        def fail_apply(*args, **kwargs):
            if args[2]:
                raise RuntimeError("registration interrupted")
            return original(*args, **kwargs)

        args = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home),
                "--reuse", "--force", "--apply"]
        with patch.object(w, "register", side_effect=fail_apply), self.assertRaises(SystemExit):
            self._run_wizard(args)
        self.assertEqual({key: row["status"] for key, row in self.platform.autopilots.items()}, before)
        self._run_wizard(args)
        self.assertEqual({key: row["status"] for key, row in self.platform.autopilots.items()}, before)

    def test_full_force_prunes_only_finished_projectless_account_checks(self):
        self._run_wizard(self._admin_base_args() + ["--generalbot", "--apply"])
        state = self._native.native_state(self.admin_home)
        aid = next(n["agent_id"] for n in state["agents"] if n["role"] == "Generalbot")
        platform = self.platform
        check = dict(id="probe", title="Codex account verification 2026-12-27", project_id=None,
                     workspace_id=state["workspace"], created_by_type="member", created_by_id=state["owner"],
                     assignee_type="agent", assignee_id=aid, execution_mode="run_only", status="paused",
                     description="账户连通性测试。只需文本回答，不要使用任何工具。",
                     updated_at="2026-12-27T09:19:51Z", last_run_at="2026-12-27T09:18:09Z", subscribers=[])
        platform.autopilots["probe"] = check
        platform.autopilots["custom"] = dict(check, id="custom", description="保留此人工任务")
        platform.autopilot_runs["probe"] = [dict(id="run", autopilot_id="probe", source="manual", status="completed")]
        platform.autopilot_runs["custom"] = [dict(id="custom-run", autopilot_id="custom", source="manual", status="completed")]
        before = set(platform.autopilots)
        args = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home), "--reuse"]
        self._run_wizard(args + ["--apply"])
        self.assertEqual(set(platform.autopilots), before)
        writes = platform.writes
        self.assertIn("Delete extra autopilot " + check["title"] + " probe", self._run_wizard(args + ["--force"]))
        self.assertEqual(platform.writes, writes)
        self._run_wizard(args + ["--force", "--apply"])
        self.assertEqual(set(platform.autopilots), before - {"probe"})
        self.assertNotIn(check["title"], self._run_wizard(args + ["--force"]))

    def test_project_rsi_bootstrap_force_repair_and_explicit_disable(self):
        import project_rsi_setup as rsi
        path = self.admin_home / rsi.BINDING
        force = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home),
                 "--reuse", "--force"]
        self._run_wizard(self._admin_base_args() + ["--apply"])
        initial = api.load(path)
        self.assertTrue(initial["signature"])
        rules = self.platform.autopilots
        scan, repair = initial["autopilot"], initial["engineer"]["rule"]
        self.assertEqual(rules[scan]["title"], rsi.TITLE)
        self.assertEqual(rules[repair]["title"], rsi.REPAIR_TITLE)
        self.assertEqual(self.platform.triggers[scan][0]["cron_expression"], rsi.CRON)
        self.assertFalse(self.platform.triggers[repair])
        del rules[repair]
        self.platform.triggers[scan] = []
        before = self.platform.writes
        self.assertIn(rsi.TITLE, self._run_wizard(force))
        self.assertEqual(before, self.platform.writes)
        self._run_wizard(force + ["--apply"])
        updated = api.load(path)
        self.assertEqual(updated["autopilot"], scan)
        self.assertEqual(updated["agent"], initial["agent"])
        self.assertEqual(updated["engineer"]["agent"], initial["engineer"]["agent"])
        repair = updated["engineer"]["rule"]
        self.assertIn(repair, rules)
        self.assertEqual(len(self.platform.triggers[scan]), 1)
        with patch.dict(rules[scan], assignee_id="other-agent"):
            before = self.platform.writes
            with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
                self._run_wizard(force + ["--apply"])
            self.assertEqual(self.platform.writes, before)
            self.assertEqual(api.load(path), updated)
        rules[repair]["status"] = "paused"
        self._run_wizard(force + ["--apply"])
        self.assertEqual(rules[repair]["status"], "paused")
        self._run_wizard(force + ["--no-project-rsi", "--apply"])
        self._run_wizard(force + ["--apply"])
        self.assertNotIn("signature", api.load(path))
        self.assertEqual([rules[k]["status"] for k in (scan, repair)], ["paused", "paused"])
        self._run_wizard(force + ["--project-rsi", "--apply"])
        self.assertEqual([rules[k]["status"] for k in (scan, repair)], ["active", "active"])
        self.assertTrue(api.load(path)["signature"])

    def test_project_rsi_opt_out_and_force_upgrade_of_legacy_installation(self):
        import project_rsi_setup as rsi
        path = self.admin_home / rsi.BINDING
        force = ["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home),
                 "--reuse", "--force", "--apply"]
        self._run_wizard(self._admin_base_args() + ["--generalbot", "--no-project-rsi", "--apply"])
        self.assertFalse(path.exists())
        self._run_wizard(force)
        self.assertFalse(path.exists())
        # Legacy sets have neither a preference nor an RSI binding.
        settings = api.load(self.admin_home / "set.json")
        self.assertFalse(settings.pop("project_rsi_enabled"))
        w.write_json(self.admin_home / "set.json", settings)
        other = dict(next(iter(self.platform.agents.values())), id="other-rsi", name="mtw:RSI",
                     instructions="Another project", owner_id=_PROV_MEMBER_ID)
        self.platform.agents["other-rsi"] = other.copy()
        self._run_wizard(force)
        first = api.load(path)
        self.assertTrue(first["signature"])
        self.assertEqual(self.platform.agents["other-rsi"], other)
        state = api.load(self.admin_home / "native.json")
        self.assertEqual(self.platform.agents[first["agent"]]["name"], rsi.desired_agent_name(state, "python"))
        runtime = self.platform.agents[first["engineer"]["agent"]]["runtime_id"]
        provider = next(row["provider"] for row in self.platform.runtimes if row["id"] == runtime)
        self.assertEqual(self.platform.agents[first["engineer"]["agent"]]["name"], rsi.desired_agent_name(state, provider, repair=True))
        self.assertEqual(self.platform.autopilots[first["autopilot"]]["status"], "active")
        del self.platform.autopilots[first["autopilot"]]
        self._run_wizard(force)
        current = api.load(path)
        self.assertNotEqual(current["autopilot"], first["autopilot"])
        self.assertNotEqual(current["trigger"], first["trigger"])
        self.assertEqual(current["engineer"]["rule"], first["engineer"]["rule"])
        self.assertEqual(current["agent"], first["agent"])

    def test_project_rsi_sync_migrates_both_legacy_names_preserving_ids_and_pauses(self):
        import project_rsi_setup as rsi
        from project_rsi_runtime import agent_name, check_grant
        self._run_wizard(self._admin_base_args() + ["--apply"])
        path = self.admin_home / rsi.BINDING
        state = api.load(self.admin_home / "native.json")
        initial = api.load(path)
        ids = [initial["agent"], initial["engineer"]["agent"]]
        rules = copy.deepcopy(self.platform.autopilots)
        rules[initial["autopilot"]]["status"] = "paused"
        rules[initial["engineer"]["rule"]]["status"] = "paused"
        self.platform.autopilots = copy.deepcopy(rules)
        for legacy in ("short", "scoped", "unified"):
            with self.subTest(legacy=legacy):
                binding = api.load(path)
                binding.pop("agent_name", None)
                binding["engineer"].pop("agent_name", None)
                binding["scoped_names"] = legacy == "scoped"
                if legacy == "unified":
                    binding["agent_name"] = "mtw:RSI-alex-desk-python"
                    binding["engineer"]["agent_name"] = "mtw:RSI-修复-alex-desk-cd"
                self.platform.agents[ids[0]]["name"] = agent_name(binding)
                self.platform.agents[ids[1]]["name"] = agent_name(binding, repair=True)
                w.write_json(path, binding)
                before = copy.deepcopy(self.platform.agents)
                rsi.configure(self.admin_home, "sync", apply=True, cli=self.platform.cli)
                updated = api.load(path)
                self.assertEqual([updated["agent"], updated["engineer"]["agent"]], ids)
                for aid, expected in zip(ids, ("mtw:RSI-alex-desk-python", "mtw:RSIFix-alex-desk-cd")):
                    self.assertEqual(self.platform.agents[aid], dict(before[aid], name=expected))
                self.assertEqual(self.platform.autopilots, rules)
                check_grant(state, updated, self.platform.cli)
                writes = self.platform.writes
                rsi.sync_agent_names(self.admin_home, state, updated, self.platform.cli)
                self.assertEqual(writes, self.platform.writes)
        self._run_wizard(["--non-interactive", "--repo-dir", str(self.repo), "--state-dir", str(self.admin_home),
                          "--reuse", "--postfix=-{machine}", "--apply"])
        self.assertEqual(self.platform.agents[ids[0]]["name"], "mtw:RSI-alex-desk")
        self.assertEqual(self.platform.agents[ids[1]]["name"], "mtw:RSIFix-alex-desk")

    def test_member_sync_is_signed_explicit_and_revocable(self):
        import project_rsi_setup as rsi
        import project_rsi_worktrees
        from project_rsi_runtime import check_grant
        self._run_wizard(self._admin_base_args() + ["--apply"])
        path = self.admin_home / rsi.BINDING
        state = api.load(self.admin_home / "native.json")
        self.assertNotIn("member_sync", api.load(path))
        with self.assertRaises(ValueError):
            rsi.configure(self.admin_home, "sync", cli=self.platform.cli, sync_members=True)
        target = {"qa-peer": {"role": "qa", "owner": "peer"}}
        primary = self.admin_home.parent / "test-workflow"
        (primary / project_rsi_worktrees.SKILL).mkdir(parents=True)
        with (patch.object(project_rsi_worktrees, "primary", return_value=primary),
              patch("node_refresh.installation", return_value=(state, {})),
              patch("member_sync.enroll", return_value=target)):
            rsi.configure(self.admin_home, "enable", apply=True, cli=self.platform.cli,
                          repair_worktrees=True, repair_push=True)
            before = path.read_bytes()
            preview = rsi.configure(self.admin_home, "sync", cli=self.platform.cli, sync_members=True)
            self.assertEqual(preview["sync_members"], 1)
            self.assertEqual(path.read_bytes(), before)
            rsi.configure(self.admin_home, "sync", apply=True, cli=self.platform.cli, sync_members=True)
            rsi.configure(self.admin_home, "sync", apply=True, cli=self.platform.cli)
            signed = api.load(path)
            self.assertEqual(signed["member_sync"], target)
            check_grant(state, signed, self.platform.cli)
            rsi.configure(self.admin_home, "sync", apply=True, cli=self.platform.cli, sync_members=False)
            self.assertNotIn("member_sync", api.load(path))
            check_grant(state, api.load(path), self.platform.cli)

    def test_project_rsi_sync_refreshes_working_engineer_without_resuming_rules(self):
        import project_rsi_setup as rsi
        from project_rsi_runtime import check_grant
        self._run_wizard(self._admin_base_args() + ["--apply"])
        path = self.admin_home / rsi.BINDING
        state = api.load(self.admin_home / "native.json")
        binding = api.load(path)
        engineer = binding["engineer"]
        agent = self.platform.agents[engineer["agent"]]
        agent["status"] = "working"
        self.platform.autopilots[engineer["rule"]]["status"] = "paused"
        rules = copy.deepcopy(self.platform.autopilots)
        before = copy.deepcopy(agent)
        desired = agent["instructions"] + "\nupdated instructions"
        with patch.object(rsi, "repair_instructions", return_value=desired):
            rsi.configure(self.admin_home, "sync", apply=True, cli=self.platform.cli)
        self.assertEqual(self.platform.agents[engineer["agent"]], dict(before, instructions=desired))
        self.assertEqual(self.platform.autopilots, rules)
        updated = api.load(path)
        self.assertEqual(updated["engineer"]["instructions"], desired)
        check_grant(state, updated, self.platform.cli)

    def test_project_rsi_pool_drift_requires_signed_sync_preserving_rules_and_permissions(self):
        import project_rsi_setup as rsi
        from project_rsi_runtime import GrantScopeChanged, check_grant
        self._run_wizard(self._admin_base_args() + ['--apply'])
        path = self.admin_home / rsi.BINDING
        initial = api.load(path)
        state = api.load(self.admin_home / 'native.json')
        pool = next(nodes for nodes in state['embedded']['pools'].values() if nodes)
        pool[0]['max_concurrent_tasks'] += 1
        w.write_json(self.admin_home / 'native.json', state)
        before = path.read_bytes()
        with self.assertRaises(GrantScopeChanged):
            check_grant(state, initial, self.platform.cli)
        self.assertEqual(path.read_bytes(), before)
        for rule in (initial['autopilot'], initial['engineer']['rule']):
            self.platform.autopilots[rule]['status'] = 'paused'
        rules = copy.deepcopy(self.platform.autopilots)
        rsi.configure(self.admin_home, 'sync', apply=True, cli=self.platform.cli)
        updated = api.load(path)
        check_grant(state, updated, self.platform.cli)
        self.assertEqual(updated['workers'], state['embedded']['pools'])
        self.assertNotEqual(initial['signature'], updated['signature'])
        self.assertEqual(self.platform.autopilots, rules)
        for key in ('agent', 'autopilot', 'repair_worktrees', 'repair_push', 'project_repairs'):
            self.assertEqual(initial.get(key), updated.get(key))

    def test_project_rsi_rename_checks_both_nodes_before_mutation(self):
        import project_rsi_setup as rsi
        self._run_wizard(self._admin_base_args() + ["--apply"])
        path = self.admin_home / rsi.BINDING
        state = api.load(self.admin_home / "native.json")
        binding = api.load(path)
        binding.pop("agent_name")
        binding["engineer"].pop("agent_name")
        scanner = self.platform.agents[binding["agent"]]
        engineer = self.platform.agents[binding["engineer"]["agent"]]
        scanner["name"], engineer["name"] = "mtw:RSI", "mtw:RSI-修复"
        w.write_json(path, binding)
        scenarios = [patch.dict(engineer, status="working"), patch.dict(scanner, owner_id="foreign"),
                     patch.dict(engineer, name="unmanaged-name"),
                     patch.dict(self.platform.agents, occupied=dict(id="occupied", name="MTW:RSIFIX-ALEX-DESK-CD", archived_at="date"))]
        for scenario in scenarios:
            with self.subTest(scenario=scenario), scenario:
                before = copy.deepcopy(self.platform.agents)
                writes, cache = self.platform.writes, path.read_bytes()
                with self.assertRaises(ValueError):
                    rsi.sync_agent_names(self.admin_home, state, binding, self.platform.cli)
                self.assertEqual(self.platform.writes, writes)
                self.assertEqual(self.platform.agents, before)
                self.assertEqual(path.read_bytes(), cache)

    def test_project_rsi_waits_for_initial_password_and_retries_on_full_update(self):
        import project_rsi_setup as rsi
        with patch.object(w, "setup_initial_workflow_password", return_value={"status": "pending"}):
            output = self._run_wizard(self._admin_base_args() + ["--apply"])
        self.assertIn("项目 RSI 尚未授权", output)
        self.assertFalse((self.admin_home / rsi.BINDING).exists())
        self._run_wizard(["--non-interactive", "--repo-dir", str(self.repo), "--state-dir",
                          str(self.admin_home), "--reuse", "--apply"])
        self.assertTrue(api.load(self.admin_home / rsi.BINDING)["signature"])

    def test_admin_preview_zero_writes_then_idempotent_apply_member_merge_and_reuse_preservation(self):
        native = self._native
        preview_out = self._run_wizard(self._admin_base_args() + ["--generalbot"])
        self.assertEqual(self.platform.writes, 0)
        self.assertEqual(self.platform.agents, {})
        self.assertEqual(self.platform.autopilots, {})
        self.assertEqual(self.platform.issues, {})
        self.assertEqual(self.platform.views, {})
        self.assertFalse(self.admin_home.exists())
        self.assertFalse(self.admin_wt.exists())
        self.assertIn("仅预览，未修改项目或节点。", preview_out)
        self.assertIn("Native Autopilot mtw:Dispatchbot统一派发工单", preview_out)
        self.assertIn("Native Autopilot mtw:Explorebot探索与提单", preview_out)
        self.assertIn("Setup zero-token watchdog", preview_out)
        self.assertIn("Setup zero-token general patrol", preview_out)
        self.assertIn("mtw:RSI 工单恢复与效率优化", preview_out)
        for prefix in ("mtw:QA-alex-desk-cd", "mtw:Dev-alex-desk-cd", "mtw:Review-alex-desk-cd", "mtw:Verify-alex-desk-cd"):
            self.assertIn(prefix, preview_out)

        self._run_wizard(self._admin_base_args() + ["--apply"])
        self.assertGreater(self.platform.writes, 0)
        team_doc = api.load(self.admin_home / "team.json")
        native_doc = native.native_state(self.admin_home)
        dispatch_cfg = read_config(self.admin_home, native_doc)
        self.assertEqual(native_doc["set_id"], "admin")
        self.assertEqual(native_doc["qa_surface"], "cli")
        self.assertEqual(native_doc["merge_policy"], "manual")
        self.assertEqual(native_doc["ci_mode"], "configured")
        self.assertEqual(native_doc["ci_checks"], ["Workflow contracts"])
        self.assertEqual(native_doc["scan_git_authorization"]["publish"], "split")
        self.assertEqual(native_doc["test_git_authorization"]["publish"], "allow")
        self.assertTrue(native_doc["issue_public_to_workspace"])

        created_names = [a["name"] for a in self.platform.agents.values()]
        self.assertTrue(all(n.startswith("mtw:") for n in created_names), created_names)
        for role in ("qa", "dev", "review", "verify"):
            self.assertEqual(len(team_doc[role]), 1)
            self.assertEqual(len(dispatch_cfg["pools"][role]), 1)

        agent_count_after_install = len(self.platform.agents)
        ap_count_after_install = len(self.platform.autopilots)
        view_count_after_install = len(self.platform.views)
        self.assertEqual({v["name"] for v in self.platform.views.values()},
                         {"mtw:业务看板", "mtw:内部调度记录", "mtw:全部"})

        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--apply",
        ])
        self.assertEqual(len(self.platform.agents), agent_count_after_install)
        self.assertEqual(len(self.platform.autopilots), ap_count_after_install)
        self.assertEqual(len(self.platform.views), view_count_after_install)

        writes_before_member_preview = self.platform.writes
        member_base = [
            "--non-interactive",
            "--mode", "admin",
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.member_home),
            "--worktree-root", str(self.member_wt),
            "--workspace", _PROV_WS_ID,
            "--project", _PROV_PROJ_ID,
            "--member", "bob",
            "--machine", "laptop",
            "--postfix=-{machine}-{engine}",
            "--tech-lead", _PROV_LEAD_ID,
            "--roles", "qa=codex dev=codex",
        ]
        member_preview_out = self._run_wizard(member_base, actor=_PROV_MEMBER_ID, daemon_id="daemon-member")
        self.assertEqual(self.platform.writes, writes_before_member_preview)
        self.assertFalse(self.member_home.exists())
        self.assertIn("改为普通成员模式", member_preview_out)

        self._run_wizard(member_base + ["--apply"], actor=_PROV_MEMBER_ID, daemon_id="daemon-member")
        member_manifest = api.load(self.member_home / "local-node-bob.json")
        self.assertEqual(member_manifest["installation_mode"], "member")
        self.assertFalse((self.member_home / "native.json").exists())
        bob_agent_ids = [n["agent_id"] for n in member_manifest["agents"]]
        self.assertEqual(len(bob_agent_ids), 2)
        for bid in bob_agent_ids:
            bob_remote = self.platform.agents[bid]
            self.assertTrue(bob_remote["name"].startswith("mtw:"))
            self.assertEqual(bob_remote["permission_mode"], "public_to")
            self.assertEqual(bob_remote["public_to_member_ids"], [_PROV_ADMIN_ID])

        ctrl_id = native_doc["control_issue"]
        online_sched = native.build_work_schedule("09:30-19:30", days="mon-thu", timezone_name="Asia/Shanghai")
        self.platform.issues[ctrl_id]["metadata"][native.WORK_SCHEDULE_KEY] = native.encode_work_schedule(online_sched)
        qa_ap_id = native_doc["qa_autopilot_id"]
        self.platform.autopilots[qa_ap_id]["status"] = "paused"

        reuse_out = self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--apply",
        ])
        self.assertIn("线上被修改", reuse_out)
        merged_team = api.load(self.admin_home / "team.json")
        merged_native = native.native_state(self.admin_home)
        merged_dispatch = read_config(self.admin_home, merged_native)

        self.assertEqual(len(merged_team["qa"]), 2)
        self.assertEqual(len(merged_team["dev"]), 2)
        self.assertEqual(len(merged_dispatch["pools"]["qa"]), 2)
        self.assertEqual(len(merged_dispatch["pools"]["dev"]), 2)
        self.assertTrue(set(bob_agent_ids).issubset(set(merged_team["qa"] + merged_team["dev"])))
        self.assertFalse((self.member_home / "project-rsi-binding.json").exists())
        self.assertEqual(api.load(self.admin_home / "project-rsi-binding.json")["workers"], merged_dispatch["pools"])
        self.assertEqual(merged_native["merge_policy"], "manual")
        self.assertEqual(merged_native["ci_mode"], "configured")
        self.assertEqual(merged_native["ci_checks"], ["Workflow contracts"])
        self.assertEqual(merged_native["scan_git_authorization"]["publish"], "split")
        self.assertEqual(merged_native["test_git_authorization"]["publish"], "allow")
        self.assertEqual(merged_native["qa_surface"], "cli")
        self.assertTrue(merged_native["issue_public_to_workspace"])
        self.assertEqual(merged_native["work_schedule"]["version"], 2)
        self.assertEqual(merged_native["work_schedule"]["windows"], [dict(
            start="09:30", end="19:30", days=["mon", "tue", "wed", "thu"], mode="explore")])
        self.assertEqual(self.platform.autopilots[qa_ap_id]["status"], "paused")

    def test_reuse_model_tiers_and_partial_node_refresh(self):
        native = self._native
        self._run_wizard(self._admin_base_args() + ["--apply"])

        def worker_models():
            manifest = api.load(self.admin_home / "local-node-alex.json")
            return {
                n["role"]: (self.platform.agents[n["agent_id"]]["model"], self.platform.agents[n["agent_id"]]["thinking_level"])
                for n in manifest["agents"]
            }

        def admin_models():
            state = native.native_state(self.admin_home)
            return {
                n["role"]: (self.platform.agents[n["agent_id"]]["model"], self.platform.agents[n["agent_id"]]["thinking_level"])
                for n in state["agents"]
            }

        self.assertEqual(worker_models(), {
            "Devbot": ("gpt-6.3-astra", "high"),
            "Reviewbot": ("gpt-6.3-astra", "medium"),
            "QAbot": ("gpt-6.2-sol", "medium"),
            "Verifybot": ("gpt-6.2-sol", "low"),
        })
        self.assertEqual(admin_models(), {
            "Dispatchbot": ("gpt-6.2-sol", "low"),
            "Issuebot": ("gpt-6.2-sol", "low"),
            "Featurebot": ("gpt-6.2-sol", "low"),
            "Explorebot": ("gpt-6.2-sol", "low"),
            "Testcasebot": ("gpt-6.2-sol", "medium"),
        })

        self._run_wizard([
            "--non-interactive",
            "--mode", "member",
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.member_home),
            "--worktree-root", str(self.member_wt),
            "--workspace", _PROV_WS_ID,
            "--project", _PROV_PROJ_ID,
            "--member", "bob",
            "--machine", "laptop",
            "--postfix=-{machine}-{engine}",
            "--tech-lead", _PROV_LEAD_ID,
            "--roles", "dev=codex",
            "--apply",
        ], actor=_PROV_MEMBER_ID, daemon_id="daemon-member")

        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--model-tier", "fast",
            "--apply",
        ])
        self.assertEqual(worker_models(), {
            "Devbot": ("gpt-6.3-astra", "medium"),
            "Reviewbot": ("gpt-6.2-sol", "medium"),
            "QAbot": ("gpt-6.2-sol", "low"),
            "Verifybot": ("gpt-6.2-sol", "low"),
        })
        self.assertEqual(admin_models()["Testcasebot"], ("gpt-6.2-sol", "low"))

        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--model-tier", "quality",
            "--apply",
        ])
        self.assertEqual(worker_models(), {
            "Devbot": ("gpt-6.3-astra", "xhigh"),
            "Reviewbot": ("gpt-6.3-astra", "xhigh"),
            "QAbot": ("gpt-6.3-astra", "high"),
            "Verifybot": ("gpt-6.3-astra", "high"),
        })
        self.assertEqual(admin_models(), {
            "Dispatchbot": ("gpt-6.2-sol", "medium"),
            "Issuebot": ("gpt-6.2-sol", "medium"),
            "Featurebot": ("gpt-6.2-sol", "medium"),
            "Explorebot": ("gpt-6.2-sol", "medium"),
            "Testcasebot": ("gpt-6.2-sol", "medium"),
        })
        self.assertEqual(len(api.load(self.admin_home / "team.json")["dev"]), 2)

        admin_manifest = api.load(self.admin_home / "local-node-alex.json")
        admin_state = native.native_state(self.admin_home)
        dev_node = next(n for n in admin_manifest["agents"] if n["role"] == "Devbot")
        qa_node = next(n for n in admin_manifest["agents"] if n["role"] == "QAbot")
        tc_node = next(n for n in admin_state["agents"] if n["role"] == "Testcasebot")

        for node_entry in (dev_node, tc_node):
            p = Path(node_entry["instructions"])
            stale = p.read_text(encoding="utf-8") + "\n# stale-release\n"
            p.write_text(stale, encoding="utf-8")
            self.platform.agents[node_entry["agent_id"]]["instructions"] = stale

        self.platform.agents[qa_node["agent_id"]]["status"] = "working"
        writes_before_refresh = self.platform.writes
        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--refresh-nodes", "dev,test",
        ])
        self.assertEqual(self.platform.writes, writes_before_refresh)

        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--refresh-nodes", "dev,test",
            "--apply",
        ])
        self.assertEqual(self.platform.writes - writes_before_refresh, 2)
        self.assertNotIn("# stale-release", self.platform.agents[dev_node["agent_id"]]["instructions"])
        self.assertNotIn("# stale-release", self.platform.agents[tc_node["agent_id"]]["instructions"])
        self.assertIn("纯 CLI/库形态", self.platform.agents[tc_node["agent_id"]]["instructions"])

        self.platform.agents[qa_node["agent_id"]].update(model="drifted-model", thinking_level="low")
        self.platform.agents[qa_node["agent_id"]]["instructions"] += "\nmanual drift"
        with self.assertRaises(SystemExit):
            self._run_wizard([
                "--repo-dir", str(self.repo),
                "--state-dir", str(self.admin_home),
                "--non-interactive",
                "--reuse",
                "--refresh-nodes", "qa",
                "--apply",
            ])
        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--reuse",
            "--refresh-nodes", "qa",
            "--force",
            "--apply",
        ])
        self.assertEqual(self.platform.agents[qa_node["agent_id"]]["model"], "gpt-6.3-astra")
        self.assertEqual(self.platform.agents[qa_node["agent_id"]]["thinking_level"], "high")

    def test_reuse_engine_switch_in_place_and_cleanup_ownership_gates(self):
        native = self._native
        self._run_wizard(self._admin_base_args() + ["--apply"])
        self._run_wizard([
            "--non-interactive",
            "--mode", "member",
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.member_home),
            "--worktree-root", str(self.member_wt),
            "--workspace", _PROV_WS_ID,
            "--project", _PROV_PROJ_ID,
            "--member", "bob",
            "--machine", "laptop",
            "--postfix=-{machine}-{engine}",
            "--tech-lead", _PROV_LEAD_ID,
            "--roles", "dev=codex",
            "--apply",
        ], actor=_PROV_MEMBER_ID, daemon_id="daemon-member")

        ids_before_switch = {
            n["role"]: (n["agent_id"], n["agent_name"])
            for n in [*api.load(self.admin_home / "local-node-alex.json")["agents"], *native.native_state(self.admin_home)["agents"]]
        }
        writes_before_switch_preview = self.platform.writes
        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--switch-engine", "codex=antigravity",
        ])
        self.assertEqual(self.platform.writes, writes_before_switch_preview)

        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--reuse",
            "--switch-engine", "codex=antigravity",
            "--model-tier", "balanced",
            "--apply",
        ])
        ids_after_switch = {
            n["role"]: (n["agent_id"], n["agent_name"])
            for n in [*api.load(self.admin_home / "local-node-alex.json")["agents"], *native.native_state(self.admin_home)["agents"]]
        }
        self.assertEqual(ids_after_switch, ids_before_switch)
        worker_models = {
            n["role"]: (self.platform.agents[n["agent_id"]]["model"], self.platform.agents[n["agent_id"]]["thinking_level"])
            for n in api.load(self.admin_home / "local-node-alex.json")["agents"]
        }
        admin_models = {
            n["role"]: (self.platform.agents[n["agent_id"]]["model"], self.platform.agents[n["agent_id"]]["thinking_level"])
            for n in native.native_state(self.admin_home)["agents"]
        }
        self.assertEqual(worker_models, {
            "Devbot": ("gemini-4-neon-high", ""),
            "Reviewbot": ("gemini-4-neon-medium", ""),
            "QAbot": ("gemini-4-carbon-medium", ""),
            "Verifybot": ("gemini-4-carbon-low", ""),
        })
        self.assertEqual(admin_models["Dispatchbot"], ("gemini-4-carbon-low", ""))
        self.assertEqual(admin_models["Testcasebot"], ("gemini-4-carbon-medium", ""))

        writes_before_member_cleanup = self.platform.writes
        member_err_buf = io.StringIO()
        with patch("sys.stderr", member_err_buf), self.assertRaises(SystemExit) as mem_clean_err:
            self._run_wizard([
                "--repo-dir", str(self.repo),
                "--state-dir", str(self.member_home),
                "--non-interactive",
                "--mode", "cleanup",
            ], actor=_PROV_MEMBER_ID, daemon_id="daemon-member")
        self.assertEqual(mem_clean_err.exception.code, 1)
        self.assertIn("只有原安装管理员的管理套件可以执行 cleanup", member_err_buf.getvalue())
        self.assertEqual(self.platform.writes, writes_before_member_cleanup)
        self.assertTrue(self.member_home.exists())

        stderr_buf = io.StringIO()
        with patch("sys.stderr", stderr_buf), self.assertRaises(SystemExit) as clean_err:
            self._run_wizard([
                "--repo-dir", str(self.repo),
                "--state-dir", str(self.admin_home),
                "--non-interactive",
                "--mode", "cleanup",
            ])
        self.assertEqual(clean_err.exception.code, 1)
        self.assertIn("--workflow-access cleanup --whole-workflow", stderr_buf.getvalue())

        for ag in self.platform.agents.values():
            if ag["owner_id"] == _PROV_ADMIN_ID:
                ag["status"] = "archived"
                ag["archived_at"] = "2026-12-26T00:00:00Z"
        for wid in list(self.platform.workflows):
            if wid != "wf-default":
                self.platform.workflows.pop(wid)
        self.platform.projects[_PROV_PROJ_ID]["uses_default_workflow"] = True
        self.platform.projects[_PROV_PROJ_ID]["workflow_id"] = "wf-default"
        self.platform.autopilots.clear()
        self.platform.triggers.clear()
        self.platform.issues.clear()

        writes_before_admin_cleanup_preview = self.platform.writes
        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--mode", "cleanup",
        ])
        self.assertEqual(self.platform.writes, writes_before_admin_cleanup_preview)
        self.assertTrue(self.admin_home.exists())

        self._run_wizard([
            "--repo-dir", str(self.repo),
            "--state-dir", str(self.admin_home),
            "--non-interactive",
            "--mode", "cleanup",
            "--apply",
        ])
        self.assertFalse(self.admin_home.exists())
        admin_agents = [a for a in self.platform.agents.values() if a["owner_id"] == _PROV_ADMIN_ID]
        member_agents = [a for a in self.platform.agents.values() if a["owner_id"] == _PROV_MEMBER_ID]
        self.assertTrue(all(a["status"] == "archived" for a in admin_agents))
        self.assertTrue(all(a["status"] == "idle" for a in member_agents))
