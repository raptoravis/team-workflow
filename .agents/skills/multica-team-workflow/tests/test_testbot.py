import argparse
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import engine_switch
import local_tools
import model_settings
import naming
import native
import native_contract as contract
import native_dispatch
import native_health
import native_verify
import playwright_agents as pw
import provision
import setup_workflow as setup
import wizard
import work_window


def fake_result(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class PlaywrightAgentsHelpersTest(unittest.TestCase):
    def test_loop_mapping_and_semver(self):
        self.assertEqual(pw.playwright_loop_for_engine("claude"), "claude")
        self.assertEqual(pw.playwright_loop_for_engine("CODEX"), "codex")
        self.assertEqual(pw.playwright_loop_for_engine("vscode"), "vscode")
        self.assertEqual(pw.playwright_loop_for_engine("opencode"), "opencode")
        self.assertIsNone(pw.playwright_loop_for_engine("antigravity"))
        self.assertFalse(pw.version_supported("Version 1.55.9"))
        self.assertTrue(pw.version_supported("Version 1.56.0"))
        self.assertTrue(pw.version_supported("Version 1.58.2"))

    def test_allowlist_paths_root_and_subdir(self):
        for ok in (
            ".mtw/tests/manifest.json",
            "specs/checkout.md",
            "specs/auth/login.md",
            "tests/e2e/checkout.spec.ts",
            "tests/e2e/helpers/auth.ts",
            "tests/seed.spec.ts",
            "playwright.config.ts",
            "tests/unit/math.test.ts",
            "backend/tests/test_auth_api.py",
            "backend/tests/conftest.py",
            "frontend/tests/unit/hud.test.tsx",
            "frontend/src/utils/format.test.ts",
            "frontend/scripts/check-development-tools-build.test.mjs",
            "packages/doki-cli/tests/cli.integration.test.ts",
            ".yunxing/tests/test_validate_skills.py",
        ):
            self.assertTrue(pw.is_testbot_allowed_path(ok), ok)

        for bad in (
            ".mtw/features/index.json",
            ".mtw/tests/other.json",
            "src/index.ts",
            "backend/app/main.py",
            "frontend/src/App.tsx",
            "package.json",
            "pyproject.toml",
            ".env",
            "backend/.env.local",
            ".github/workflows/ci.yml",
            ".claude/agents/playwright-test-planner.md",
            ".codex/agents/playwright_test_planner.toml",
            ".mcp.json",
            "playwright-report/index.html",
            "test-results/trace.zip",
            "specs/not-markdown.ts",
            "../specs/escape.md",
            "specs\\win.md",
        ):
            self.assertFalse(pw.is_testbot_allowed_path(bad), bad)

        self.assertTrue(
            pw.is_testbot_allowed_path(".mtw/tests/manifest.json", playwright_root="frontend", playwright_test_dir="e2e")
        )
        self.assertTrue(
            pw.is_testbot_allowed_path("frontend/e2e/login.spec.ts", playwright_root="frontend", playwright_test_dir="e2e")
        )
        self.assertTrue(
            pw.is_testbot_allowed_path("frontend/specs/login.md", playwright_root="frontend", playwright_test_dir="e2e")
        )
        self.assertTrue(
            pw.is_testbot_allowed_path("frontend/playwright.config.ts", playwright_root="frontend", playwright_test_dir="e2e")
        )
        self.assertTrue(
            pw.is_testbot_allowed_path("frontend/playwright.battle-settlement.config.ts", playwright_root="frontend", playwright_test_dir="tests/e2e")
        )
        self.assertTrue(
            pw.is_testbot_allowed_path("frontend/tests/playwright/playwright.config.deploy.ts", playwright_root="frontend", playwright_test_dir="tests/e2e")
        )
        self.assertTrue(
            pw.is_testbot_allowed_path("frontend/tests/playwright/playwright.tang-jinshan.agents.config.ts", playwright_root="frontend", playwright_test_dir="tests/e2e")
        )
        self.assertFalse(
            pw.is_testbot_allowed_path("frontend/tests/playwright/unrelated.ts", playwright_root="frontend", playwright_test_dir="tests/e2e")
        )
        self.assertFalse(
            pw.is_testbot_allowed_path("frontend/src/App.tsx", playwright_root="frontend", playwright_test_dir="e2e")
        )
        self.assertFalse(
            pw.is_testbot_allowed_path("specs/root.md", playwright_root="frontend", playwright_test_dir="e2e")
        )
        with self.assertRaises(ValueError):
            pw.validate_testbot_paths(["specs/a.md", "src/leak.ts"])

    def test_find_package_dir_and_init_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fe = root / "frontend"
            fe.mkdir()
            (fe / "package.json").write_text(
                json.dumps({"devDependencies": {"@playwright/test": "^1.57.0"}}),
                encoding="utf-8",
            )
            self.assertEqual(pw.find_playwright_package_dir(root), str(fe.resolve()))

            seen = []

            def runner(cmd, **kwargs):
                seen.append((cmd, kwargs.get("cwd")))
                if "--version" in cmd:
                    return fake_result(0, "Version 1.57.0\n")
                if "init-agents" in cmd:
                    return fake_result(0, "Initialized agents\n")
                raise AssertionError(cmd)

            res = pw.init_playwright_agents(root, engine="claude", playwright_root="frontend", apply=True, runner=runner)
            self.assertEqual(res["status"], "initialized")
            self.assertEqual(res["loop"], "claude")
            self.assertEqual(len(seen), 2)
            self.assertIn("--loop=claude", seen[1][0])

            emb = pw.init_playwright_agents(root, engine="antigravity", playwright_root="frontend", apply=True, runner=runner)
            self.assertEqual(emb["mode"], "mcp_embedded")
            self.assertEqual(emb["status"], "ready_embedded")

            # Existing repo-customized .codex/agents definitions must be preserved, never overwritten.
            codex_agents = fe / ".codex" / "agents"
            codex_agents.mkdir(parents=True)
            (codex_agents / "playwright_test_planner.toml").write_text("name = 'custom'\n", encoding="utf-8")

            def fail_if_called(*a, **kw):
                raise AssertionError("must not overwrite existing loop agents")

            preserved = pw.init_playwright_agents(root, engine="codex", playwright_root="frontend", apply=True, runner=fail_if_called)
            self.assertEqual(preserved["status"], "preserved_existing")
            self.assertEqual(preserved["loop"], "codex")

            (fe / ".mcp.json").write_text('{"mcpServers":{"custom":{}}}', encoding="utf-8")
            skipped = pw.init_playwright_agents(root, engine="claude", playwright_root="frontend", apply=True, runner=fail_if_called)
            self.assertEqual(skipped["status"], "skipped_existing_mcp")

    def test_fresh_worktree_uses_repository_playwright_without_writing_to_repository(self):
        for location in ("frontend", ""):
            with self.subTest(location=location), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp).resolve() / "source repo"
                worktree = repo.parent / "test worktree"
                target = worktree / "frontend"
                target.mkdir(parents=True)
                package = repo / "frontend"
                package.mkdir(parents=True)
                (package / "package.json").write_text('{"devDependencies":{"@playwright/test":"1.57.0"}}', encoding="utf-8")
                launcher = repo / location / "node_modules" / ".bin" / ("playwright.cmd" if os.name == "nt" else "playwright")
                launcher.parent.mkdir(parents=True)
                launcher.touch()
                seen = []

                def runner(cmd, **kwargs):
                    self.assertEqual(kwargs["cwd"], str(target))
                    seen.append(cmd)
                    return fake_result(0, "Version 1.57.0")

                result = pw.init_playwright_agents(worktree, repo_dir=repo, engine="codex",
                                                   playwright_root="frontend", apply=True, runner=runner)
                self.assertEqual(result["status"], "initialized")
                self.assertEqual(seen, [[str(launcher), "--version"], [str(launcher), "init-agents", "--loop=codex"]])

    def test_local_tools_playwright_preflight(self):
        def runner_ok(cmd, **kwargs):
            if cmd[1:] == ["skill"]:
                return fake_result(0, "[ego-browser:skill] ego-browser v2.3.1\n")
            if cmd[1:] == ["--version"]:
                return fake_result(0, "cua-driver 0.73.7\n")
            if cmd[1:3] == ["doctor", "--json"]:
                return fake_result(0, json.dumps({"ok": True, "probes": []}))
            if "playwright" in cmd and "--version" in cmd:
                return fake_result(0, "Version 1.57.1\n")
            raise AssertionError(cmd)

        report = local_tools.ensure_local_tools(
            runner=runner_ok,
            platform_name="darwin",
            which=lambda name: f"/bin/{name}",
            include_playwright=True,
            test_engine="codex",
        )
        self.assertTrue(report["ok"])
        self.assertEqual([t["name"] for t in report["tools"]], ["ego-browser", "cua-driver", "playwright-test-agents"])
        self.assertEqual(report["tools"][2]["version"], "1.57.1")
        self.assertEqual(report["tools"][2]["loop"], "codex")

        def runner_old_pw(cmd, **kwargs):
            if "playwright" in cmd:
                return fake_result(0, "Version 1.54.0\n")
            return runner_ok(cmd, **kwargs)

        with self.assertRaises(RuntimeError) as err:
            local_tools.ensure_local_tools(
                runner=runner_old_pw,
                platform_name="darwin",
                which=lambda name: f"/bin/{name}",
                include_playwright=True,
                test_engine="claude",
            )
        self.assertIn("1.56.0", str(err.exception))
        self.assertIn("init-agents --loop=claude", str(err.exception))


class TestbotWizardTest(unittest.TestCase):
    def test_cleanup_rejects_testbot_options_before_loading_state(self):
        for flag, value in (
            ("--test-publish", "allow"), ("--test-engine", "codex"),
            ("--test-model", "gpt-5.4"), ("--test-effort", "high"),
            ("--playwright-root", "frontend"), ("--playwright-test-dir", "e2e"),
        ):
            with self.subTest(flag=flag), patch("sys.stderr", new_callable=io.StringIO) as stderr:
                with self.assertRaises(SystemExit) as exit_info:
                    wizard.main(["--mode", "cleanup", "--state-dir", "unused", flag, value, "--non-interactive"])
                self.assertEqual(exit_info.exception.code, 1)
                self.assertIn("清理不支持修改 Testbot 设置", stderr.getvalue())


class TestbotSourceContractTest(unittest.TestCase):
    def test_testbot_source_validation_and_mutual_exclusion(self):
        self.assertIn(contract.TEST_BUG_SOURCE_LABEL, contract.WORKFLOW_LABELS)
        self.assertIn(contract.TEST_BUG_SOURCE_LABEL, contract.SOURCE_LABELS)

        base_issue = dict(
            project_id="proj",
            creator_type="agent",
            creator_id="test-1",
            metadata={"mtw_native_scope": "scope123"},
            labels=[{"name": "mtw:type:bug"}, {"name": contract.TEST_BUG_SOURCE_LABEL}],
        )
        self.assertTrue(contract.testbot_source_valid(base_issue, {"test-1"}, "scope123", "proj"))
        self.assertTrue(contract.work_item_source_valid(base_issue, set(), set(), "scope123", "proj", {"test-1"}))
        self.assertFalse(contract.work_item_source_valid(base_issue, {"test-1"}, {"test-1"}, "scope123", "proj"))

        # Disallowed types for Testbot
        for disallowed in (contract.FEATURE_LABEL, contract.QA_OPTIMIZATION_LABEL, contract.CI_REPAIR_LABEL):
            bad = copy.deepcopy(base_issue)
            bad["labels"] = [{"name": disallowed}, {"name": contract.TEST_BUG_SOURCE_LABEL}]
            self.assertFalse(contract.testbot_source_valid(bad, {"test-1"}, "scope123", "proj"))

        # Mixed source labels rejected by all three validators
        mixed = copy.deepcopy(base_issue)
        mixed["labels"].append({"name": contract.QA_BUG_SOURCE_LABEL})
        self.assertFalse(contract.testbot_source_valid(mixed, {"test-1"}, "scope123", "proj"))
        self.assertFalse(contract.qa_finding_source_valid(mixed, {"test-1"}, "scope123", "proj"))

        # Naming and engine switch support test
        self.assertEqual(naming.bot_name("test", "alice", "home", "claude"), "mtw:Testcase-alice-home-cc")
        self.assertEqual(engine_switch.parse_switches("test.antigravity=codex"), {"test.antigravity": "codex"})


class TestbotNativeProvisionAndDispatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        from repo_fixture import clone_fixture, seed_identity, use_seed_probes
        clone_fixture(self.repo)
        use_seed_probes(self, self.repo)
        repository, branch = seed_identity()
        self.home = self.root / "controller" / ".multica" / "cache" / "native-testbot"
        setup.initialize_home(self.home)
        self.user = {"id": "owner"}
        self.team = dict(
            workspace="ws",
            project="project",
            repository=repository,
            repo_dir=str(self.repo),
            branch=branch,
            tech_lead="lead",
            workflow_version=setup.WORKFLOW_VERSION,
            installation_mode="admin",
            excluded_labels=["ai-fix"],
            **{r: [r] for r in setup.ROLES},
        )
        self.workers = [
            dict(
                id=r,
                name=setup.bot_name(r, "alice", "home", "codex"),
                owner_id="owner",
                runtime_id="rt-codex",
                max_concurrent_tasks=1,
                status="idle",
                permission_mode="private",
                instructions=(
                    "MTW_NATIVE_WORKER 1\nMTW_NATIVE_WORK_SCHEDULE 2\nMTW_NATIVE_LABEL_PREFIX mtw:\n"
                    "MTW_NATIVE_ISSUE_WORKTREE 1\nMTW_NATIVE_PRECOMMIT 2\n"
                    "MTW_NATIVE_CI_POLICY 1\nMTW_NATIVE_MERGE_SLOT 1\n"
                    "MTW_VERIFY_MERGE allow\n"
                    + setup.scope_marker(self.team, setup.bot_name(r, "alice", "home", "codex"), r)
                ),
            )
            for r in setup.ROLES
        ]
        self.agents = copy.deepcopy(self.workers)
        self.rows = [
            dict(id="rt-codex", provider="codex", owner_id="owner", status="online"),
            dict(id="rt-claude", provider="claude", owner_id="owner", status="online"),
            dict(id="rt-agy", provider="antigravity", owner_id="owner", status="online"),
        ]
        self.agent_updates = []
        self.issues, self.autos, self.triggers, self.runs = {}, {}, {}, {}
        self.agent_tasks, self.issue_runs = {}, {}
        self.api_revision = 0
        for mod in (native, provision):
            mock = patch.object(mod, "cli", side_effect=self.remote)
            mock.start()
            self.addCleanup(mock.stop)
        for target, name, value in (
            (provision, "issues", lambda *a: []),
            (
                model_settings,
                "antigravity_catalog",
                lambda: (_ for _ in ()).throw(ValueError("Antigravity executable not found")),
            ),
            (
                model_settings,
                "codex_catalog",
                lambda: [
                    dict(slug="gpt-6.2-sol", priority=1, visibility="list", supported_reasoning_levels=[{"effort": "medium"}, {"effort": "high"}]),
                    dict(slug="gpt-5.4", priority=2, visibility="list", supported_reasoning_levels=[{"effort": "medium"}, {"effort": "high"}]),
                ],
            ),
            (
                native,
                "init_playwright_agents",
                lambda wd, *, engine, repo_dir, playwright_root="", apply=False, runner=None: dict(
                    mode="init_agents", loop=pw.playwright_loop_for_engine(engine), target=str(wd), status="initialized"
                ),
            ),
        ):
            mock = patch.object(target, name, side_effect=value)
            mock.start()
            self.addCleanup(mock.stop)

    def remote(self, *a, **kw):
        self.api_revision += 1
        if a == ("user", "profile", "get"):
            return self.user
        if a == ("workspace", "member", "list"):
            return [dict(user_id="owner", role="admin"), dict(user_id="alice", role="member")]
        if a == ("project", "list"):
            return [dict(id="project", workspace_id="ws", lead_type="member", lead_id="lead")]
        if a[:2] == ("agent", "list"):
            return copy.deepcopy(self.agents)
        if a[:2] == ("runtime", "list"):
            return self.rows
        if a[:2] == ("agent", "avatar"):
            agent = next(x for x in self.agents if x["id"] == a[2])
            upload_id = "portrait-" + a[2]
            agent["avatar_url"] = "/api/avatars/signature/" + upload_id + ".png"
            return dict(agent_id=a[2], id=upload_id, avatar_url=agent["avatar_url"])
        if a[:2] == ("agent", "get"):
            return copy.deepcopy(next(x for x in self.agents if x["id"] == a[2]))
        if a[:2] == ("agent", "tasks"):
            return copy.deepcopy(self.agent_tasks.get(a[2], []))
        if a[:2] == ("agent", "create"):
            lines = a[a.index("--instructions") + 1].splitlines()
            role = "dispatch"
            if "MTW_NATIVE_ISSUEBOT 1" in lines:
                role = "issuebot"
            elif "MTW_NATIVE_EXPLOREBOT 1" in lines:
                role = "explorebot"
            elif "MTW_NATIVE_GENERALBOT 1" in lines:
                role = "generalbot"
            elif "MTW_NATIVE_FEATUREBOT 1" in lines or "MTW_NATIVE_SCANBOT 1" in lines:
                role = "scanbot"
            elif "MTW_NATIVE_TESTCASEBOT 1" in lines or "MTW_NATIVE_TESTBOT 1" in lines:
                role = "testbot"
            agent = dict(
                id=role,
                name=a[a.index("--name") + 1],
                owner_id="owner",
                runtime_id=a[a.index("--runtime-id") + 1],
                status="idle",
                permission_mode=a[a.index("--permission-mode") + 1] if "--permission-mode" in a else "private",
                public_to_workspace="--public-to-workspace" in a,
                public_to_member_ids=[a[i + 1] for i, v in enumerate(a) if v == "--public-to-member"],
                max_concurrent_tasks=int(a[a.index("--max-concurrent-tasks") + 1]),
                instructions=a[a.index("--instructions") + 1],
                model=a[a.index("--model") + 1] if "--model" in a else "",
                thinking_level=a[a.index("--thinking-level") + 1] if "--thinking-level" in a else "",
                custom_args=json.loads(a[a.index("--custom-args") + 1]) if "--custom-args" in a else [],
            )
            self.agents.append(agent)
            return copy.deepcopy(agent)
        if a[:2] == ("agent", "update"):
            self.agent_updates.append(a[2])
            agent = next(x for x in self.agents if x["id"] == a[2])
            for flag, key in (
                ("--runtime-id", "runtime_id"),
                ("--instructions", "instructions"),
                ("--name", "name"),
                ("--model", "model"),
                ("--thinking-level", "thinking_level"),
                ("--permission-mode", "permission_mode"),
            ):
                if flag in a:
                    agent[key] = a[a.index(flag) + 1]
            if "--permission-mode" in a:
                agent["public_to_workspace"] = "--public-to-workspace" in a
                agent["public_to_member_ids"] = [a[i + 1] for i, v in enumerate(a) if v == "--public-to-member"]
            if "--custom-args" in a:
                agent["custom_args"] = json.loads(a[a.index("--custom-args") + 1])
            if "--max-concurrent-tasks" in a:
                agent["max_concurrent_tasks"] = int(a[a.index("--max-concurrent-tasks") + 1])
            return copy.deepcopy(agent)
        if a[:2] == ("label", "list"):
            return [dict(id="control-label", name="mtw:type:dispatch-control", usage_count=0)]
        if a[:2] == ("issue", "create"):
            issue = dict(
                id="control",
                project_id="project",
                title=a[a.index("--title") + 1],
                description=kw["stdin"],
                status=a[a.index("--status") + 1] if "--status" in a else "cancelled",
                metadata={},
                labels=[],
                assignee_id=None,
            )
            self.issues["control"] = issue
            return copy.deepcopy(issue)
        if a[:2] == ("issue", "get"):
            return copy.deepcopy(self.issues[a[2]])
        if a[:2] == ("issue", "runs"):
            return copy.deepcopy(self.issue_runs.get(a[2], []))
        if a[:2] == ("issue", "list"):
            return {"issues": copy.deepcopy(list(self.issues.values())), "has_more": False}
        if a[:3] == ("issue", "label", "add"):
            self.issues[a[3]]["labels"] = [dict(id="control-label", name="mtw:type:dispatch-control")]
            return {}
        if a[:3] == ("issue", "metadata", "set"):
            self.issues[a[3]]["metadata"][a[a.index("--key") + 1]] = a[a.index("--value") + 1]
            return {}
        if a[:2] == ("autopilot", "list"):
            rows = list(self.autos.values())
            return {"autopilots": copy.deepcopy(rows), "total": len(rows)}
        if a[:2] == ("autopilot", "create"):
            ap_id = f"ap-{len(self.autos) + 1}"
            ap = dict(
                id=ap_id,
                workspace_id="ws",
                project_id="project",
                title=a[a.index("--title") + 1],
                description=a[a.index("--description") + 1],
                execution_mode="run_only",
                assignee_type="agent",
                assignee_id=a[a.index("--agent") + 1],
                created_by_type="member",
                created_by_id="owner",
                status="paused",
                updated_at=f"2026-12-31T00:00:00.{self.api_revision:06d}Z",
            )
            self.autos[ap_id] = ap
            self.triggers[ap_id] = []
            return {"autopilot": copy.deepcopy(ap)}
        if a[:2] == ("autopilot", "get"):
            return {"autopilot": copy.deepcopy(self.autos[a[2]]), "triggers": copy.deepcopy(self.triggers[a[2]])}
        if a[:2] == ("autopilot", "update"):
            ap = self.autos[a[2]]
            if "--status" in a:
                ap["status"] = a[a.index("--status") + 1]
            if "--title" in a:
                ap["title"] = a[a.index("--title") + 1]
            if "--description" in a:
                ap["description"] = a[a.index("--description") + 1]
            if "--agent" in a:
                ap["assignee_id"] = a[a.index("--agent") + 1]
            if "--mode" in a:
                ap["execution_mode"] = a[a.index("--mode") + 1]
            ap["updated_at"] = f"2026-12-31T00:00:00.{self.api_revision:06d}Z"
            return {"autopilot": copy.deepcopy(ap)}
        if a[:2] == ("autopilot", "trigger-add"):
            if "--event-filters-file" in a:
                filters = json.loads(Path(a[a.index("--event-filters-file") + 1]).read_text())
                self.triggers[a[2]].append(dict(id="wh-" + a[2], kind="webhook", enabled=True, event_filters=filters))
                return {"webhook_token": "never-save-this"}
            self.triggers[a[2]].append(
                dict(
                    id=f"tr-{a[2]}",
                    kind="schedule",
                    autopilot_id=a[2],
                    next_run_at="2099-01-01T00:00:00Z",
                    enabled=True,
                    cron_expression=a[a.index("--cron") + 1],
                    timezone=a[a.index("--timezone") + 1],
                    created_by_type="member",
                    created_by_id="owner",
                )
            )
            return {}
        if a[:2] == ("autopilot", "runs"):
            return {"runs": [], "total": 0}
        if a[:2] == ("agent", "env"):
            return {"custom_env": {}}
        raise AssertionError(a)

    def test_generalbot_github_webhooks_are_scoped_and_reused(self):
        self.team["repository"] = "github.com/org/demo"
        for worker in self.workers + self.agents:
            worker["instructions"] = worker["instructions"].split("MTW_SCOPE ")[0] + setup.scope_marker(
                self.team, worker["name"], worker["id"])
        args = argparse.Namespace(machine="home", scan_publish="deny", ci_mode="configured",
                                  ci_checks=["Skill validation"], generalbot=True, test_publish=None)

        def install():
            return native.provision_native(self.team, self.home, self.user, member="alice",
                                           rows=self.rows, args=args, apply=True, trigger_scan=False)

        first = install()["general_autopilots"]
        self.assertEqual(len(first), 6)
        self.assertEqual(first, install()["general_autopilots"])
        self.assertNotIn("never-save-this", (self.home / "native.json").read_text(encoding="utf8"))
        for lane, event in (("general_commits", "push"), ("general_release", "workflow_run")):
            trigger, = self.triggers[first[lane]]
            self.assertEqual(trigger["kind"], "webhook")
            self.assertEqual(trigger["event_filters"][0]["event"], event)
            self.assertIn("org/demo", str(trigger["event_filters"]))
        trigger["event_filters"] = []
        with self.assertRaisesRegex(ValueError, "Webhook"):
            install()

    def test_generalbot_install_pause_reuse_then_add_testbot(self):
        args = argparse.Namespace(machine="home", scan_publish="deny", ci_mode="configured",
                                  ci_checks=["Skill validation"], generalbot=True, test_publish=None)

        def install(apply=True):
            return native.provision_native(self.team, self.home, self.user, member="alice",
                                           rows=self.rows, args=args, apply=apply, trigger_scan=False)

        self.assertEqual(install(False)["generalbot"], "PREVIEW_GENERALBOT")
        self.assertFalse(self.autos)
        result = install()
        gid = result["generalbot"]
        state = native.native_state(self.home)
        self.assertEqual(native.native_agents(state)[-1]["role"], "Generalbot")
        self.assertEqual(len(self.autos), 6)
        general = next(a for a in self.agents if a["id"] == gid)
        self.assertIn("MTW_NATIVE_GENERALBOT 1", general["instructions"])
        self.assertIn("efficiency", general["instructions"])
        dispatcher = next(a for a in self.agents if a["id"] == result["dispatch"])
        self.assertIn("MTW_NATIVE_GENERAL_CAPACITY 1", dispatcher["instructions"])
        self.assertNotIn("--notify", general["instructions"])
        self.assertEqual(general["permission_mode"], "public_to")
        self.assertTrue(general["public_to_workspace"])
        self.assertTrue(state["general_workspace"])
        self.assertTrue(state["general_workspace_synced"])
        self.assertNotEqual(general["custom_args"], provision.CODEX_ARGS)
        self.assertEqual(len(result["general_autopilots"]), 4)
        for rid in result["general_autopilots"].values():
            self.assertEqual(self.autos[rid]["assignee_id"], gid)
        daily = result["general_autopilots"]["general_daily"]
        self.autos[daily]["status"] = "paused"
        args.generalbot = False
        args.general_notify = True
        args.test_publish = "deny"
        frontend = self.repo / "frontend"
        frontend.mkdir(exist_ok=True)
        (frontend / "package.json").write_text('{"devDependencies":{"@playwright/test":"1.62.1"}}')
        updated = install()
        self.assertEqual(updated["generalbot"], gid)
        self.assertEqual(updated["general_autopilots"], result["general_autopilots"])
        self.assertEqual(self.autos[daily]["status"], "paused")
        self.assertIn("--notify", next(a for a in self.agents if a["id"] == gid)["instructions"])
        self.assertNotIn(gid, native.native_state(self.home)["embedded"]["test_origin_agent_ids"])
        self.assertEqual(len(self.autos), 6)
        self.autos[daily]["assignee_id"] = updated["dispatch"]
        with self.assertRaisesRegex(ValueError, "Generalbot Autopilot"):
            install(False)

    def test_generalbot_workspace_access_default_local_edit_and_manual_narrowing(self):
        args = argparse.Namespace(machine="home", scan_publish="deny", ci_mode="configured",
                                  ci_checks=["Skill validation"], generalbot=True, general_workspace=False,
                                  test_publish=None, force=False)

        def install(apply=True):
            return native.provision_native(self.team, self.home, self.user, member="alice",
                                           rows=self.rows, args=args, apply=apply, trigger_scan=False)

        # Explicit --no-general-workspace keeps Generalbot private.
        gid = install()["generalbot"]
        general = next(a for a in self.agents if a["id"] == gid)
        self.assertEqual(general["permission_mode"], "private")
        state = native.native_state(self.home)
        self.assertFalse(state["general_workspace"])
        self.assertFalse(state["general_workspace_synced"])

        # A local edit to native.json reaches online even without --force or --general-workspace.
        state["general_workspace"] = True
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf8")
        args.generalbot = False
        args.general_workspace = None
        install()
        self.assertEqual(general["permission_mode"], "public_to")
        self.assertTrue(general["public_to_workspace"])
        state = native.native_state(self.home)
        self.assertTrue(state["general_workspace"])
        self.assertTrue(state["general_workspace_synced"])

        # Manual online narrowing after sync is preserved on a non-force update.
        general.update(permission_mode="private", public_to_workspace=False)
        buf = io.StringIO()
        with redirect_stdout(buf):
            install()
        self.assertIn("Generalbot 调用权限已在线上被修改", buf.getvalue())
        self.assertEqual(general["permission_mode"], "private")
        state = native.native_state(self.home)
        self.assertFalse(state["general_workspace"])
        self.assertFalse(state["general_workspace_synced"])

        # Legacy cache without sync tracking never broadens a narrowed online ACL unless forced.
        state["general_workspace"] = True
        state.pop("general_workspace_synced", None)
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf8")
        install()
        self.assertEqual(general["permission_mode"], "private")
        state["general_workspace"] = True
        state.pop("general_workspace_synced", None)
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf8")
        args.force = True
        install()
        self.assertEqual(general["permission_mode"], "public_to")
        self.assertTrue(general["public_to_workspace"])
        self.assertTrue(native.native_state(self.home)["general_workspace_synced"])

    def test_generalbot_renames_in_place_to_mtw_general_and_migrates_autopilot_titles(self):
        self.team["repository"] = "github.com/org/demo"
        for worker in self.workers + self.agents:
            worker["instructions"] = worker["instructions"].split("MTW_SCOPE ")[0] + setup.scope_marker(
                self.team, worker["name"], worker["id"])
        args = argparse.Namespace(machine="home", scan_publish="deny", ci_mode="configured",
                                  ci_checks=["Skill validation"], generalbot=True, test_publish=None, force=True)

        def install(apply=True):
            return native.provision_native(self.team, self.home, self.user, member="alice",
                                           rows=self.rows, args=args, apply=apply, trigger_scan=False)

        first = install()
        gid = first["generalbot"]
        state = native.native_state(self.home)
        gnode = next(n for n in state["agents"] if n["role"] == "Generalbot")
        new_name = gnode["agent_name"]
        self.assertTrue(new_name.startswith("mtw:General-"))
        old_name = new_name.replace("mtw:General-", "mtw:Generalbot-", 1)
        gagent = next(a for a in self.agents if a["id"] == gid)
        gagent["name"] = old_name
        gagent["instructions"] = gagent["instructions"].replace(new_name, old_name).split("MTW_SCOPE ")[0] + setup.scope_marker(
            state, old_name, "general")
        gnode["agent_name"] = old_name
        state["bindings"][old_name] = state["bindings"].pop(new_name)
        (self.home / "native.json").write_text(json.dumps(state), encoding="utf8")
        ledger = json.loads((self.home / "resources.json").read_text(encoding="utf8"))
        daily = first["general_autopilots"]["general_daily"]
        self.autos[daily]["status"] = "paused"
        for lane, rid in first["general_autopilots"].items():
            legacy_title = self.autos[rid]["title"].replace("mtw:General", "mtw:Generalbot", 1)
            legacy_desc = self.autos[rid]["description"].replace("mtw:General", "mtw:Generalbot", 1)
            self.autos[rid]["title"] = legacy_title
            self.autos[rid]["description"] = legacy_desc
            for entry in ledger["created"]:
                if entry["kind"] == "autopilot" and entry["id"] == rid:
                    entry["name"] = legacy_title
                    entry["details"]["description"] = legacy_desc
        (self.home / "resources.json").write_text(json.dumps(ledger), encoding="utf8")

        migrated = install()
        self.assertEqual(migrated["generalbot"], gid)
        self.assertEqual(migrated["general_autopilots"], first["general_autopilots"])
        self.assertEqual(next(a for a in self.agents if a["id"] == gid)["name"], new_name)
        updated_state = native.native_state(self.home)
        updated_node = next(n for n in updated_state["agents"] if n["role"] == "Generalbot")
        self.assertEqual(updated_node["agent_name"], new_name)
        self.assertEqual(updated_node["local_name"], gnode["local_name"])
        self.assertEqual(self.autos[daily]["status"], "paused")
        updated_ledger = json.loads((self.home / "resources.json").read_text(encoding="utf8"))
        for lane, rid in migrated["general_autopilots"].items():
            self.assertTrue(self.autos[rid]["title"].startswith("mtw:General"))
            self.assertFalse(self.autos[rid]["title"].startswith("mtw:Generalbot"))
            self.assertIn("mtw:General", self.autos[rid]["description"])
            self.assertNotIn("mtw:Generalbot", self.autos[rid]["description"])
            entry = next(e for e in updated_ledger["created"] if e["kind"] == "autopilot" and e["id"] == rid)
            self.assertEqual(entry["name"], self.autos[rid]["title"])
            self.assertEqual(entry["details"]["description"], self.autos[rid]["description"])

    def test_admin_upgrade_offers_testbot_before_remote_reads_and_remembers_skip(self):
        args = argparse.Namespace(machine="home", scan_publish="deny", ci_mode="configured",
                                  ci_checks=["Skill validation"], test_publish=None, playwright_root=None)

        def install():
            return native.provision_native(self.team, self.home, self.user, member="alice",
                                           rows=self.rows, args=args, apply=True, trigger_scan=False)

        install()
        old = native.native_state(self.home)
        self.assertEqual(len(self.autos), 2)
        with patch.object(wizard, "cli", side_effect=AssertionError), self.assertRaises(wizard.ChoiceRequired):
            wizard.plan_testbot_upgrade(args, old, False, self.repo)
        args.test_publish = "skip"
        self.assertFalse(wizard.plan_testbot_upgrade(args, old, False, self.repo))
        install()
        old = native.native_state(self.home)
        self.assertTrue(old["testbot_skipped"])
        self.assertFalse(wizard.plan_testbot_upgrade(args, old, False, self.repo))

        frontend = self.repo / "frontend"
        frontend.mkdir(exist_ok=True)
        (frontend / "package.json").write_text('{"devDependencies":{"@playwright/test":"1.62.1"}}')
        args.test_publish = "deny"
        self.assertTrue(wizard.plan_testbot_upgrade(args, old, False, self.repo))
        self.assertEqual(args.playwright_root, "frontend")
        installed = install()
        state = native.native_state(self.home)
        self.assertNotIn("testbot_skipped", state)
        self.assertEqual(installed["testcasebot"], "testbot")
        self.assertEqual(installed["test_publish"], "deny")
        self.assertEqual(state["embedded"]["pools"]["testcase"][0]["id"], "testbot")
        args.test_publish = None
        self.assertTrue(wizard.plan_testbot_upgrade(args, state, False, self.repo))
        self.assertEqual(install()["testcasebot"], "testbot")
        self.assertEqual(len(self.autos), 2)
        args.test_publish = "skip"
        with self.assertRaises(ValueError):
            wizard.plan_testbot_upgrade(args, state, False, self.repo)

        # A newly paused QA rule stays manually paused unless resume-all is requested.
        def api(*a, **kw):
            if a == ("user", "profile", "get"):
                return self.user
            if a[:3] == ("issue", "metadata", "delete"):
                self.issues[a[3]]["metadata"].pop(a[a.index("--key") + 1], None)
                return {}
            return self.remote(*a, **kw)

        self.autos[state["qa_autopilot_id"]]["status"] = "paused"
        with patch.object(work_window, "check_scope"), patch.object(work_window, "cli", side_effect=api), \
                patch.object(native_health, "cli", side_effect=api):
            work_window.configure(self.home, pause_now=True, apply=True)
            preview = work_window.configure(self.home, run_for="3h", resume=True)
            self.assertEqual(set(preview["still_paused_manual"]), {"qa"})
            qa = next(a for a in self.agents if a["id"] in state["qa"])
            self.assertEqual(preview["upgrade_required"], [qa["name"]])
            with self.assertRaisesRegex(ValueError, "Upgrade drain"):
                work_window.configure(self.home, run_for="3h", resume=True, apply=True)
            qa["instructions"] += "\n" + work_window.DRAIN_MARKER
            all_rules = work_window.configure(self.home, run_for="3h", resume_all=True)
            self.assertFalse(all_rules["upgrade_required"])
            self.assertEqual(set(all_rules["would_resume"]), {"dev", "qa"})
            self.assertTrue(all(a["status"] == "paused" for a in self.autos.values()))
            done = work_window.configure(self.home, run_for="3h", resume_all=True, apply=True)
            self.assertEqual(set(done["resumed_here"]), set(self.autos))
            self.assertTrue(all(a["status"] == "active" for a in self.autos.values()))

    def test_provision_testbot_with_independent_claude_runtime_and_dispatch_verify_intake(self):
        args = argparse.Namespace(
            machine="home",
            dispatch_engine="codex",
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish="allow",
            ci_mode="configured",
            ci_checks=["Skill validation"],
            test_publish="allow",
            test_engine="claude",
            test_model="claude-sonnet-4-6",
            test_effort="none",
            playwright_root="frontend",
            playwright_test_dir="e2e",
        )
        result = native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=args, apply=True, trigger_scan=False
        )
        self.assertEqual(result["testcasebot"], "testbot")
        self.assertEqual(result["testbot"], "testbot")
        self.assertEqual(result["explorebot"], "explorebot")
        self.assertEqual(result["featurebot"], "scanbot")
        self.assertEqual(result["test_publish"], "allow")
        self.assertEqual(result["test_playwright_setup"]["loop"], "claude")
        self.assertEqual(len(self.autos), 2)

        state = native.native_state(self.home)
        self.assertEqual([n["role"] for n in state["agents"]], ["Dispatchbot", "Issuebot", "Featurebot", "Explorebot", "Testcasebot"])
        test_node = state["agents"][4]
        self.assertEqual(test_node["agent_name"], "mtw:Testcase-alice-home-cc")
        self.assertEqual(test_node["engine"], "claude")
        self.assertEqual(test_node["model"], "claude-sonnet-4-6")
        self.assertEqual(state["bindings"][test_node["agent_name"]], "rt-claude")
        self.assertEqual(state["embedded"]["test_bug_source_label"], "mtw:source:testbot")
        self.assertEqual(state["embedded"]["test_origin_agent_ids"], ["testbot"])
        self.assertEqual(state["embedded"]["pools"]["testcase"][0]["id"], "testbot")
        self.assertEqual(state["embedded"]["pools"]["scan"][0]["id"], "scanbot")
        self.assertEqual(state["embedded"]["explore_agent"], "explorebot")

        test_remote = next(a for a in self.agents if a["id"] == "testbot")
        self.assertIn("MTW_NATIVE_TESTCASEBOT 1", test_remote["instructions"])
        self.assertIn("MTW_NATIVE_TESTBOT 1", test_remote["instructions"])
        self.assertIn("--loop=claude", test_remote["instructions"])
        self.assertIn(".mtw/tests/manifest.json", test_remote["instructions"])
        self.assertIn("mtw:type:testcase", test_remote["instructions"])
        self.assertIn("frontend/specs/**", test_remote["instructions"])
        self.assertTrue(setup.matches_scope(self.team, test_remote, "testcase"))

        qa_ap = self.autos[state["qa_autopilot_id"]]
        self.assertEqual(qa_ap["title"], "mtw:Explorebot探索与提单")
        self.assertEqual(qa_ap["assignee_id"], "explorebot")

        # Verify native_dispatch recognizes testbot bug and manages test autopilot
        io_stub = SimpleNamespace(cli=self.remote)
        dispatcher = native_dispatch.NativeDispatcher(
            config=state["embedded"],
            io=io_stub,
            mode="dev",
            dry_run=True,
        )
        found = dispatcher._discover_autopilots()
        managed = dict(dispatcher._managed_autopilots(found))
        self.assertEqual(set(managed), {"dev", "qa"})
        self.assertEqual(managed["qa"]["id"], qa_ap["id"])

        test_bug = dict(
            id="bug-test-1",
            project_id="project",
            status="todo",
            assignee_id=None,
            creator_type="agent",
            creator_id="testbot",
            blocked_count=0,
            labels=[{"name": "mtw:type:bug"}, {"name": "mtw:source:testbot"}, {"name": "mtw:attempt:0"}],
            metadata={"mtw_native_scope": state["embedded"]["native_scope"]},
        )
        self.assertTrue(dispatcher._is_dev_lane_issue(test_bug))

        # Verify native_verify accepts Testbot bug and rejects Testbot feature
        verifier = native_verify.NativeVerifier(
            io=io_stub,
            issue_id="bug-test-1",
            workspace="ws",
            project="project",
            repository=self.team["repository"],
            branch=self.team["branch"],
            agent_id="verify",
            tech_lead="lead",
        )
        wtype, err = verifier._validate_source(test_bug, {"mtw:type:bug", "mtw:source:testbot", "mtw:attempt:0"})
        self.assertEqual((wtype, err), ("mtw:type:bug", None))

        bad_feature = copy.deepcopy(test_bug)
        bad_feature["labels"] = [{"name": "mtw:type:feature"}, {"name": "mtw:source:testbot"}]
        wtype_bad, err_bad = verifier._validate_source(bad_feature, {"mtw:type:feature", "mtw:source:testbot"})
        self.assertEqual((wtype_bad, err_bad), (None, "testbot_disallowed_type"))

        # Verify health_summary handles test lane heartbeat and excludes test from dispatch_pending
        now = datetime.now(timezone.utc).replace(microsecond=0)
        plans = {
            lane: {
                "id": ap["id"],
                "data": {"autopilot": ap},
            }
            for lane, ap in managed.items()
        }
        histories = {
            lane: [{"id": f"r-{lane}", "status": "completed", "created_at": (now - timedelta(minutes=5)).isoformat()}]
            for lane in plans
        }
        meta = {
            "mtw_native_heartbeat": now.isoformat(),
            "mtw_native_qa_heartbeat": now.isoformat(),
            "mtw_native_qa_handoff_heartbeat": now.isoformat(),
            "mtw_native_ci_heartbeat": now.isoformat(),
            "mtw_native_scan_heartbeat": now.isoformat(),
            "mtw_native_test_heartbeat": now.isoformat(),
        }
        summary = native_health.health_summary(state, plans, histories, meta, now=now)
        self.assertEqual(summary["status"], "active")
        self.assertEqual(set(summary["lanes"]), {"dev", "qa"})
        self.assertEqual(summary["blockers"], [])

        # Idempotent re-run omitting --test-* keeps Testbot intact
        reuse_args = argparse.Namespace(
            machine="home",
            dispatch_engine=None,
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish=None,
            ci_mode=None,
            ci_checks=None,
        )
        reused = native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=reuse_args, apply=False
        )
        self.assertEqual(reused["testbot"], "testbot")
        self.assertEqual(reused["test_publish"], "allow")

    def test_testbot_switch_between_codex_and_antigravity_preserves_identity(self):
        codex_args = argparse.Namespace(
            machine="home",
            dispatch_engine="codex",
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish="allow",
            ci_mode="configured",
            ci_checks=["Skill validation"],
            test_publish="allow",
            test_engine="codex",
            test_model=None,
            test_effort=None,
            playwright_root="frontend",
            playwright_test_dir="tests/e2e",
        )
        native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=codex_args, apply=True, trigger_scan=False
        )
        test_before = next(a for a in self.agents if a["id"] == "testbot")
        self.assertEqual(test_before["runtime_id"], "rt-codex")
        self.assertEqual(test_before["custom_args"], provision.CODEX_ARGS)
        self.assertIn("--loop=codex", test_before["instructions"])
        saved_name = test_before["name"]

        agy_args = argparse.Namespace(
            machine="home",
            dispatch_engine=None,
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish=None,
            ci_mode=None,
            ci_checks=None,
            test_publish=None,
            test_engine="antigravity",
            test_model="gemini-4-neon-high",
            test_effort="none",
        )
        native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=agy_args, apply=True, trigger_scan=False
        )
        test_agy = next(a for a in self.agents if a["id"] == "testbot")
        self.assertEqual(test_agy["name"], saved_name)
        self.assertEqual(test_agy["runtime_id"], "rt-agy")
        self.assertEqual(test_agy["model"], "gemini-4-neon-high")
        self.assertEqual(test_agy["thinking_level"], "")
        self.assertEqual(test_agy["custom_args"], [])
        self.assertIn("npx playwright run-test-mcp-server", test_agy["instructions"])

        back_codex_args = argparse.Namespace(
            machine="home",
            dispatch_engine=None,
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish=None,
            ci_mode=None,
            ci_checks=None,
            test_publish=None,
            test_engine="codex",
            test_model=None,
            test_effort=None,
        )
        native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=back_codex_args, apply=True, trigger_scan=False
        )
        test_back = next(a for a in self.agents if a["id"] == "testbot")
        self.assertEqual(test_back["name"], saved_name)
        self.assertEqual(test_back["runtime_id"], "rt-codex")
        self.assertEqual(test_back["custom_args"], provision.CODEX_ARGS)
        self.assertIn("--loop=codex", test_back["instructions"])

    def test_reuse_preserves_testbot_custom_model_and_effort_on_same_engine(self):
        args = argparse.Namespace(
            machine="home",
            dispatch_engine="codex",
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish="allow",
            ci_mode="configured",
            ci_checks=["Skill validation"],
            test_publish="allow",
            test_engine="codex",
            test_model="gpt-5.4",
            test_effort="high",
        )
        native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=args, apply=True, trigger_scan=False
        )
        test_agent = next(a for a in self.agents if a["id"] == "testbot")
        self.assertEqual(test_agent["model"], "gpt-5.4")
        self.assertEqual(test_agent["thinking_level"], "high")

        reuse_args = argparse.Namespace(
            machine="home",
            dispatch_engine=None,
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish=None,
            ci_mode=None,
            ci_checks=None,
        )
        native.provision_native(
            self.team, self.home, self.user, member="alice", rows=self.rows, args=reuse_args, apply=True, trigger_scan=False
        )
        test_after = next(a for a in self.agents if a["id"] == "testbot")
        self.assertEqual(test_after["model"], "gpt-5.4")
        self.assertEqual(test_after["thinking_level"], "high")

    def _tier_catalog(self):
        rich_codex = [
            dict(slug="gpt-6.3-astra", priority=1, visibility="list", default_reasoning_level="medium",
                 supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high", "xhigh")]),
            dict(slug="gpt-6.2-sol", priority=3, visibility="list", default_reasoning_level="low",
                 supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high")]),
        ]
        return patch.object(model_settings, "codex_catalog", return_value=rich_codex)

    def _install_codex_admin(self, **options):
        args = argparse.Namespace(machine="home", dispatch_engine="codex", scan_publish="allow",
                                  ci_mode="configured", ci_checks=["Skill validation"], **options)
        with self._tier_catalog():
            native.provision_native(self.team, self.home, self.user, member="alice", rows=self.rows,
                                    args=args, apply=True, trigger_scan=False)
        return {a["role"]: (a["model"], a["thinking_level"]) for a in native.native_state(self.home)["agents"]}

    def test_generalbot_balanced_reuse_is_idempotent(self):
        initial = self._install_codex_admin(generalbot=True)
        self.assertEqual(initial["Dispatchbot"], ("gpt-6.2-sol", "low"))
        self.assertEqual(initial["Generalbot"], ("gpt-6.2-sol", "medium"))
        self.agent_updates.clear()
        self.assertEqual(self._install_codex_admin(), initial)
        self.assertEqual(self.agent_updates, [])

    def test_reuse_preserves_companion_efforts_until_explicit_override(self):
        initial = self._install_codex_admin(generalbot=True, efforts="issue=high feature=high explore=high general=high")
        roles = ("Issuebot", "Featurebot", "Explorebot", "Generalbot")
        for role in roles:
            self.assertEqual(initial[role], ("gpt-6.2-sol", "high"))
        self.agent_updates.clear()
        self.assertEqual(self._install_codex_admin(), initial)
        self.assertEqual(self.agent_updates, [])
        changed = self._install_codex_admin(efforts="feature=medium")
        self.assertEqual(changed, dict(initial, Featurebot=("gpt-6.2-sol", "medium")))
        fast = self._install_codex_admin(model_tier="fast")
        for role in roles:
            self.assertEqual(fast[role], ("gpt-6.2-sol", "low"))

    def test_dispatch_changes_only_propagate_to_matching_companions(self):
        initial = self._install_codex_admin(efforts="issue=high", models="feature=gpt-6.3-astra")
        self.assertEqual(initial["Issuebot"], ("gpt-6.2-sol", "high"))
        self.assertEqual(initial["Featurebot"], ("gpt-6.3-astra", "low"))
        self.assertEqual(initial["Explorebot"], initial["Dispatchbot"])
        for options, expected in ((dict(dispatch_effort="medium"), ("gpt-6.2-sol", "medium")),
                                  (dict(dispatch_model="gpt-6.3-astra"), ("gpt-6.3-astra", "medium"))):
            with self.subTest(**options):
                changed = self._install_codex_admin(**options)
                self.assertEqual(changed["Dispatchbot"], expected)
                self.assertEqual(changed["Explorebot"], expected)
                self.assertEqual(changed["Issuebot"], initial["Issuebot"])
                self.assertEqual(changed["Featurebot"], initial["Featurebot"])

    def test_balanced_and_fast_model_tiers_differentiate_dispatch_from_test_and_general(self):
        args = argparse.Namespace(
            machine="home",
            dispatch_engine="codex",
            dispatch_model=None,
            dispatch_effort=None,
            scan_publish="allow",
            ci_mode="configured",
            ci_checks=["Skill validation"],
            test_publish="allow",
            test_engine="codex",
            test_model=None,
            test_effort=None,
            generalbot=True,
            playwright_root="frontend",
            playwright_test_dir="tests/e2e",
        )
        with self._tier_catalog():
            native.provision_native(
                self.team, self.home, self.user, member="alice", rows=self.rows, args=args, apply=True, trigger_scan=False
            )
            by_id = {a["id"]: (a.get("model"), a.get("thinking_level")) for a in self.agents}
            self.assertEqual(by_id["dispatch"], ("gpt-6.2-sol", "low"))
            self.assertEqual(by_id["testbot"], ("gpt-6.2-sol", "medium"))
            self.assertEqual(by_id["generalbot"], ("gpt-6.2-sol", "medium"))

            fast_args = argparse.Namespace(**vars(args), model_tier="fast")
            native.provision_native(
                self.team, self.home, self.user, member="alice", rows=self.rows, args=fast_args, apply=True, trigger_scan=False
            )
            by_id_fast = {a["id"]: (a.get("model"), a.get("thinking_level")) for a in self.agents}
            self.assertEqual(by_id_fast["dispatch"], ("gpt-6.2-sol", "low"))
            self.assertEqual(by_id_fast["testbot"], ("gpt-6.2-sol", "low"))
            self.assertEqual(by_id_fast["generalbot"], ("gpt-6.2-sol", "low"))


if __name__ == "__main__":
    unittest.main()
