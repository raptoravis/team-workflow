"""Contracts for CLI/RSI surface adaptation and zero-pollution isolation on Web/Doki projects."""

from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TESTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import instructions
import native_contract as contract
import native_dispatch as nd
import playwright_agents as pa
import repo_fixture
import setup_workflow as sw


class RsiSurfaceContracts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        repo_fixture.clone_fixture(self.repo)
        self.home = self.root / "state"
        self.home.mkdir()
        self.wt_root = self.root / "worktrees"
        self.wt_root.mkdir()

    def _base_scope(self, *, repository="github.com/raptoravis/team-workflow", branch="rsi", qa_surface=None):
        scope = dict(
            workspace="11111111-1111-1111-1111-111111111111",
            project="22222222-2222-2222-2222-222222222222",
            repository=repository,
            branch=branch,
            tech_lead="owner",
            workflow_version=sw.WORKFLOW_VERSION,
        )
        if qa_surface:
            scope["qa_surface"] = qa_surface
        return scope

    def test_discover_roundtrip_is_only_for_doki_dev_verify(self):
        for repo, branch, enabled in (("github.com/raptoravis/dokiworlds", "dev", True),
                                      ("github.com/raptoravis/dokiworlds", "main", False),
                                      ("github.com/example/webapp", "dev", False)):
            scope = self._base_scope(repository=repo, branch=branch)
            text, _ = sw.render_worker(scope, "verify", "mtw:verify", self.wt_root / "verify", 1,
                                       self.repo, self.home, SCRIPTS, self.wt_root, None)
            self.assertEqual("doki_discover_verify.py" in text, enabled)
        for suffix in (".py", ".mjs"):
            self.assertTrue((SCRIPTS / ("doki_discover_verify" + suffix)).is_file())

    def test_shared_catalog_qa_reads_only_the_selected_sha_and_retains_worker_scope(self):
        tip = "a" * 40
        for branch, peer in (("main", "rsi"), ("rsi", "main")):
            cfg = self._base_scope(branch=branch, qa_surface="cli")
            local_scope = contract.scope_digest(cfg)
            peer_scope = contract.scope_digest(dict(cfg, branch=peer))
            worker, _ = sw.render_worker(cfg, "qa", "mtw:qa", self.wt_root / "qa", 1,
                                         self.repo, self.home, SCRIPTS, self.wt_root, None)
            self.assertIn(f"branch 也可为 {peer}，scope 也可为 {peer_scope}", worker)
            self.assertIn(f"--scope {local_scope} stage", worker)
            self.assertNotIn(f"--scope {peer_scope}", worker)
            self.assertIn(f'--branch "{branch}"', worker)
            cfg.update(native_scope=local_scope, control_issue="ctrl", dispatcher_agent="dispatch",
                       ci_checks=["contracts"])
            runner = nd.NativeDispatcher(cfg, mode="qa", dry_run=True)
            index = dict(format="mtw-features-v2", repository=cfg["repository"], branch=peer,
                         scope=peer_scope, head=tip, parts={"core/part-login": "Account"})
            part = dict(format="mtw-features-part-v1", scope=peer_scope, category="Account",
                        features=[dict(id="login")])
            files = {".mtw/features/index.json": index, ".mtw/features/core/part-login.json": part}

            def read(sha, path):
                self.assertEqual(sha, tip)
                return files[path]

            with patch.object(runner, "_gh_read_file_at_sha", side_effect=read):
                self.assertEqual(runner._load_remote_features(tip),
                                 [("Account", ".mtw/features/core/part-login.json", part["features"])])
                index["scope"] = contract.scope_digest(dict(cfg, branch=peer, project="other"))
                with self.assertRaisesRegex(ValueError, "Invalid feature catalog identity"):
                    runner._load_remote_features(tip)
                index.update(scope=local_scope, repository="github.com/other/repo")
                with self.assertRaisesRegex(ValueError, "Invalid feature catalog identity"):
                    runner._load_remote_features(tip)

    def test_web_and_doki_projects_have_zero_prompt_or_schema_pollution(self):
        web_scope = self._base_scope(repository="github.com/example/webapp", branch="main")
        qa_web, _ = sw.render_worker(
            web_scope, "qa", "mtw:qa-dev-codex", self.wt_root / "wt-qa", 2,
            self.repo, self.home, SCRIPTS, self.wt_root, None,
        )
        self.assertNotIn("/api/deploy-info", qa_web)
        self.assertEqual(qa_web.count("awaiting_deploy 自动写 mtw_native_wait=deploy"), 1)
        self.assertNotIn("qa_snapshot.py", qa_web)
        self.assertNotIn("只读共享", qa_web)
        self.assertIn("ego-browser", qa_web)
        self.assertNotIn(contract.QA_SURFACE_CLI_MARKER, qa_web)
        self.assertEqual(instructions.cli_qa_instructions(qa_web, web_scope), qa_web)

        doki_scope = self._base_scope(repository="github.com/raptoravis/dokiworlds", branch="dev")
        qa_doki, _ = sw.render_worker(
            doki_scope, "qa", "mtw:qa-dev-codex", self.wt_root / "wt-qa-doki", 2,
            self.repo, self.home, SCRIPTS, self.wt_root, None,
        )
        self.assertIn("MTW_NATIVE_QA_DOKI 1", qa_doki)
        self.assertIn(".mtw/deploy.json", qa_doki)
        self.assertIn("本地模式勿再请求远端部署接口", qa_doki)
        self.assertNotIn("/api/deploy-info", qa_doki)
        self.assertNotIn("无缓存核对 /api/deploy-info", qa_doki)
        self.assertIn("核对项目验证指南指定的部署版本", qa_web)
        self.assertEqual(qa_doki.count("awaiting_deploy 自动写 mtw_native_wait=deploy"), 1)
        self.assertNotIn("qa_snapshot.py", qa_doki)
        self.assertNotIn(contract.QA_SURFACE_CLI_MARKER, qa_doki)

        guide_web = pa.playwright_loop_guide("codex")
        self.assertIn("Playwright --loop=codex", guide_web)
        self.assertEqual(pa.playwright_loop_guide("codex", qa_surface="web"), guide_web)

        # Default web install omits qa_surface key from manifest schema.
        branch = sw.git(self.repo, "branch", "--show-current") or "main"
        opts = types.SimpleNamespace(
            repo_dir=str(self.repo),
            state_dir=str(self.home),
            worktree_root=str(self.wt_root),
            workspace=web_scope["workspace"],
            project=web_scope["project"],
            member="alice",
            tech_lead="owner",
            branch=branch,
            mode="member",
            set_id="default",
            postfix=None,
            node_postfix=None,
            qa_engines="codex",
            dev_engines="",
            review_engines="",
            verify_engines="",
            qa_concurrency=2,
            dev_concurrency=None,
            review_concurrency=None,
            verify_concurrency=None,
        )
        manifest_web = sw.install(opts, preview=True)
        self.assertNotIn("qa_surface", manifest_web)

    def test_cli_surface_adapts_qa_and_testbot_without_web_deploy_gate(self):
        cli_scope = self._base_scope(qa_surface="cli")
        qa_cli, _ = sw.render_worker(
            cli_scope, "qa", "mtw:qa-rsi-codex", self.wt_root / "wt-qa-cli", 2,
            self.repo, self.home, SCRIPTS, self.wt_root, None,
        )
        self.assertIn(contract.QA_SURFACE_CLI_MARKER, qa_cli)
        self.assertIn(".mtw/verify/SKILL.md", qa_cli)
        self.assertNotIn("/api/deploy-info", qa_cli)
        self.assertIn("禁止请求网页部署接口或报 awaiting_deploy", qa_cli)
        self.assertEqual(qa_cli.count("awaiting_deploy"), 1)
        self.assertNotIn("mtw_native_wait=deploy", qa_cli)
        self.assertIn("报 human 可附 --qa-action CODE", qa_cli)
        self.assertEqual(qa_cli.count("--outcome done"), 1)
        self.assertIn("closed=true", qa_cli)
        self.assertNotIn("issue status ISSUE done", qa_cli)
        self.assertNotIn("ego-browser skill", qa_cli)
        self.assertIn(f'{SCRIPTS}/qa_snapshot.py', qa_cli)
        self.assertIn(f'--bootstrap "{self.wt_root / "wt-qa-cli"}"', qa_cli)
        self.assertIn('--branch "rsi"', qa_cli)
        self.assertIn("--tested", qa_cli)
        self.assertIn("contracts.py install -j 4", qa_cli)
        self.assertIn("--progress", qa_cli)

        guide_cli = pa.playwright_loop_guide("codex", qa_surface="cli")
        self.assertIn("纯 CLI/库形态", guide_cli)
        self.assertNotIn("npx playwright", guide_cli)

        branch = sw.git(self.repo, "branch", "--show-current") or "main"
        opts = types.SimpleNamespace(
            repo_dir=str(self.repo),
            state_dir=str(self.home),
            worktree_root=str(self.wt_root),
            workspace=cli_scope["workspace"],
            project=cli_scope["project"],
            member="alice",
            tech_lead="owner",
            branch=branch,
            mode="admin",
            set_id="default",
            postfix=None,
            node_postfix=None,
            qa_surface="cli",
            qa_engines="codex",
            dev_engines="",
            review_engines="",
            verify_engines="",
            qa_concurrency=2,
            dev_concurrency=None,
            review_concurrency=None,
            verify_concurrency=None,
        )
        manifest_cli = sw.install(opts, preview=True)
        self.assertEqual(manifest_cli.get("qa_surface"), "cli")

    def test_audit_modules_whitelist_and_dot_prefix_refactor_slug(self):
        slug = nd._refactor_slug(".agents/skills/multica-team-workflow/scripts")
        self.assertEqual(slug, "agents-skills-multica-team-workflow-scripts")
        self.assertFalse(slug.startswith("."))

        refactor_title = f"mtw:[explore] refactor:{slug}-architecture-bloat"
        m_ref = nd.REFACTOR_TARGET_RE.search(refactor_title)
        self.assertIsNotNone(m_ref)
        self.assertEqual(m_ref.group(1), f"{slug}-architecture-bloat")

        sweep_title = f"mtw:[explore] sweep:{slug}"
        m_swp = nd.SWEEP_TARGET_RE.search(sweep_title)
        self.assertIsNotNone(m_swp)
        self.assertEqual(m_swp.group(1), slug)

        valid = contract.normalize_audit_modules([
            ".agents/skills/multica-team-workflow/scripts/",
            ".agents/skills/multica-team-workflow/templates",
            "tools",
            "tools",
        ])
        self.assertEqual(valid, [
            ".agents/skills/multica-team-workflow/scripts",
            ".agents/skills/multica-team-workflow/templates",
            "tools",
        ])
        for bad in (
            ["../outside"],
            ["/abs/path"],
            ["a\\b"],
            [".git/hooks"],
            [".multica/cache"],
            [".mtw/verify"],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                contract.normalize_audit_modules(bad)

    def test_dispatcher_module_discovery_isolates_mtw_vs_default_repos(self):
        fake_tree = {
            "tree": [
                {"path": ".agents", "type": "tree", "sha": "1" * 40},
                {"path": ".agents/skills/multica-team-workflow/scripts", "type": "tree", "sha": "2" * 40},
                {"path": ".agents/skills/multica-team-workflow/templates", "type": "tree", "sha": "3" * 40},
                {"path": ".agents/skills/orca-team-workflow/scripts", "type": "tree", "sha": "4" * 40},
                {"path": "frontend", "type": "tree", "sha": "5" * 40},
                {"path": "tools", "type": "tree", "sha": "6" * 40},
            ]
        }

        class FakeDispatcher:
            repo = "raptoravis/dokiworlds"
            scope = "sc"
            repository = "github.com/raptoravis/dokiworlds"
            branch = "dev"
            _gh_list_code_modules = nd.NativeDispatcher._gh_list_code_modules

            def __init__(self, config):
                self.config = config
                self.io = types.SimpleNamespace(gh=lambda *a, **kw: fake_tree)

        # Normal repo without audit_modules strictly ignores .agents!
        normal = FakeDispatcher({})
        normal_mods = nd.NativeDispatcher._gh_list_code_modules(normal, "a" * 40)
        self.assertNotIn(".agents", normal_mods)
        self.assertTrue(all(not m.startswith(".agents") for m in normal_mods), normal_mods)

        # RSI repo with explicit mtw audit_modules includes ONLY mtw + tools, never otw!
        rsi_disp = FakeDispatcher({
            "qa_surface": "cli",
            "audit_modules": [
                ".agents/skills/multica-team-workflow/scripts",
                ".agents/skills/multica-team-workflow/templates",
                "tools",
            ],
        })
        rsi_mods = nd.NativeDispatcher._gh_list_code_modules(rsi_disp, "a" * 40)
        self.assertEqual(rsi_mods, [
            ".agents/skills/multica-team-workflow/scripts",
            ".agents/skills/multica-team-workflow/templates",
            "tools",
        ])
        self.assertTrue(all("orca-team-workflow" not in m for m in rsi_mods))

        # CLI surface activates the 5th workflow-prompt-efficiency refactor lens and CLI session criteria
        existing_sessions = [
            {
                "status": "done",
                "created_at": f"2026-12-25T0{idx}:00:00Z",
                "title": f"mtw:[explore] refactor:tools-{lid}",
                "description": f"重构目标 ID：`tools-{lid}`\n`tools`\n{lid}",
            }
            for idx, (lid, _, _) in enumerate(nd.REFACTOR_LENSES, 1)
        ]
        target = nd.NativeDispatcher._select_next_refactor_target(rsi_disp, "a" * 40, existing_sessions)
        self.assertEqual(target["lens_id"], "workflow-prompt-efficiency")

        desc = nd.NativeDispatcher._build_qa_session_description(
            rsi_disp,
            "nonce123",
            "a" * 40,
            dict(
                category="core",
                part_path=".mtw/features/index.json",
                feature={"id": "wizard-cli", "name": "Wizard CLI", "focus": "wizard --help"},
                path=None,
                priority="P0",
            ),
        )
        self.assertIn(".mtw/verify/SKILL.md", desc)
        self.assertNotIn("4xx/5xx", desc)


if __name__ == "__main__":
    unittest.main()
