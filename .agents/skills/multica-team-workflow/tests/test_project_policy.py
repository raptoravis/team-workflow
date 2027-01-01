"""Project-specific QA, deployment and verification contracts on disposable Git trees."""
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import isolated_qa as qa
import isolated_web
import qa_samples
import project_policy as policy
import qa_paths
from setup_workflow import git
import testbot_deploy as deploy
import testbot_gate as gate
import verify_recipes as recipes


class ProjectPolicy(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(self.repo, "init", "--template=")

    def commit(self, path, data):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf8")
        git(self.repo, "add", "--", path)
        git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@localhost",
            "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        return git(self.repo, "rev-parse", "HEAD")

    def test_environment_is_bound_to_commit_and_cannot_select_production_for_dev(self):
        doc = dict(policy.deployment(), format="mtw-deploy-v1")
        doc["environments"]["dev"]["path"] = "/api/v2/deploy-info"
        sha = self.commit(policy.DEPLOY, doc)
        doc["environments"]["dev"]["host"] = doc["environments"]["master"]["host"]
        other = self.commit(policy.DEPLOY, doc)
        with self.assertRaises(ValueError):
            deploy.deploy_spec(self.repo, other)
        selected = deploy.deploy_spec(self.repo, sha)
        with patch.object(deploy, "HTTPSConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"branch":"dev"}'
            deploy.deployment(selected)
            self.assertEqual(client.return_value.request.call_args.args[:2], ("GET", "/api/v2/deploy-info"))
        broken = self.commit(policy.DEPLOY, '{"format":"a","format":"b"}')
        with self.assertRaises(ValueError):
            deploy.deploy_spec(self.repo, broken)

    def test_mandatory_suites_can_be_extended_but_not_weakened(self):
        doc = json.loads((Path(__file__).parent / "fixtures/target/.mtw/tests/gates.json").read_text(encoding="utf8"))
        original_id = policy.digest(doc)
        required = sum(len(titles) for titles in doc["online"]["cases"].values())
        doc["smoke"][0]["minimum"] += 1
        doc["online"]["cases"]["extra.spec.ts"] = ["new mandatory evidence"]
        sha = self.commit(policy.GATES, doc)
        self.assertEqual(gate.gates(self.repo, sha)["smoke"][0]["minimum"], 8)
        _, _, _, checks, suite = deploy.online_policy(self.repo, sha)
        self.assertEqual(len(checks), required + 1)
        self.assertNotEqual(suite, original_id)
        doc["cli"]["minimum"] = 1
        doc["online"]["cases"].pop(next(iter(doc["online"]["cases"])))
        bad = self.commit(policy.GATES, doc)
        with self.assertRaises(ValueError):
            gate.gates(self.repo, bad)
        with self.assertRaises(ValueError):
            deploy.online_policy(self.repo, bad)
        with patch.object(deploy, "require_version", return_value=sha):
            with self.assertRaisesRegex(ValueError, "mandatory online"):
                deploy.verify_receipt(self.repo, sha, dict(host=deploy.LOCAL_HOST, base=sha, version=sha,
                                                         suite=original_id, passed=required), git)

    def test_verify_selection_is_bound_to_base_and_private_replays_cannot_be_redirected(self):
        doc = recipes.historical()
        extra = "backend/app/h5/policy.py"
        doc["changes"][0]["any"].append(extra)
        sha = self.commit(policy.RECIPES, doc)
        doc["pinned"][1]["slot"] = 3
        bad = self.commit(policy.RECIPES, doc)
        args = (*qa_paths.DOKI, dict(id="ordinary"), "mtw:verify:stage-1")
        candidate = dict(base=sha, tree="a"*40)
        selected, = recipes.select(*args, candidate, paths=[extra], repo=self.repo)
        self.assertEqual(selected["name"], "h5-storage-matrix")
        self.assertEqual(recipes.select("other", "dev", {}, args[-1], candidate, paths=[extra], repo=self.repo), [])
        with self.assertRaisesRegex(ValueError, "protected"):
            recipes.select(*args, dict(candidate, base=bad), paths=[extra], repo=self.repo)

    def test_cases_preserve_reviewed_adapters_and_data_only_fixture_inputs(self):
        spec = self.cases()
        sha = self.commit(policy.CASES, spec)
        plan = qa.case_plan(self.repo, sha)
        binding = qa_paths.case_bindings(plan)
        self.assertEqual(qa_paths.isolated_case("v3-objective-route-recap", {"id":"chapter-travel-scope"},
                                                [], binding), "chapter-travel")
        rendered = isolated_web.journey_script(plan["fixtures"], qa_samples.sample("journey.ts"))
        self.assertIn('"/api/demo/home"', rendered)
        self.assertIn(json.dumps(spec["fixtures"]["journey"]["offered"]["title"]), rendered)
        spec["isolated"][0]["runner"] = "private-playtest"
        with self.assertRaisesRegex(ValueError, "Unapproved"):
            qa_paths.case_bindings(spec)
        spec = self.cases()
        spec["suites"]["billing"]["pytest"].append("../../outside.py")
        bad = self.commit(policy.CASES, spec)
        with self.assertRaisesRegex(ValueError, "backend selection"):
            qa.case_plan(self.repo, bad)

    def test_catalog_can_rename_an_isolated_feature_without_reassigning_live_access(self):
        doc = json.loads(json.dumps(self.cases()))
        row = next(r for r in doc["isolated"] if r["runner"] == "chapter-travel")
        row["feature"] = "renamed-test-feature"
        rules = qa_paths.case_bindings(doc)
        path = dict(id=row["paths"][0])
        self.assertEqual(qa_paths.isolated_case(row["feature"], path, [], rules), "chapter-travel")
        self.assertIsNone(qa_paths.isolated_case("v3-objective-route-recap", path, [], rules))
        row["requires"] = ["paid"]
        with self.assertRaises(ValueError):
            qa_paths.case_bindings(doc)

    def test_portable_gates_are_local_only_and_require_matching_installation(self):
        project = dict(format="mtw-project-v1", repository="github.com/example/warehouse", branch="main",
                       capabilities=["test_gates"])
        self.commit(policy.PROJECT, project)
        doc = dict(format="mtw-gates-v1", frontend="ui", smoke=[],
                   cli=dict(root="tools/client", tests="specs", minimum=3, required=["inventory"]))
        sha = self.commit(policy.GATES, doc)
        state = self.repo / "native.json"
        state.write_text(json.dumps(project), encoding="utf8")
        with (patch.object(gate, "installed_home", return_value=self.repo),
              patch.object(gate, "repository_id", return_value=project["repository"])):
            self.assertEqual(gate.portable_gates(self.repo, sha), doc)
            bad = self.commit(policy.GATES, dict(doc, online={"host": "other.example"}))
            with self.assertRaises(ValueError):
                gate.portable_gates(self.repo, bad)
            state.write_text(json.dumps(dict(project, branch="another")), encoding="utf8")
            with self.assertRaises(ValueError):
                gate.portable_gates(self.repo, sha)

    def test_deployment_summary_uses_only_approved_host_and_branch(self):
        doc = dict(format="mtw-deploy-v1", target="main",
                   environments={"main": dict(host="preview.example.org", path="/version")})
        state = dict(branch="main", approved_deployment_hosts=["preview.example.org"])
        self.assertEqual(policy.portable_deployment(doc, state)["target"], "main")
        for change in (dict(branch="release"), dict(approved_deployment_hosts=[]),
                       dict(approved_deployment_hosts="preview.example.org")):
            with self.assertRaises(ValueError):
                policy.portable_deployment(doc, dict(state, **change))

    def test_project_context_is_scoped_and_descriptions_are_not_authority(self):
        from project_rsi_worker import instructions, project_guidance
        project = dict(format="mtw-project-v1", repository="github.com/example/warehouse", branch="main",
                       capabilities=["qa_cases", "verify_recipes", "checks", "rsi_guidance", "test_gates"])
        identity = (project["repository"], project["branch"])
        self.commit(policy.PROJECT, project)
        self.commit(policy.RSI_GUIDE, "Inspect stock and reservations.")
        state = dict(repository=identity[0], branch=identity[1], workspace="ws", project="demo", repo_dir=str(self.repo))
        text = instructions(self.repo, state)
        for word in ("私稿", "满档清理", "publish-diagnostics", "rule-review", "qa-summary-sync-cover-timeout"):
            self.assertNotIn(word, text)
        sha = self.commit(policy.RECIPES, dict(format="mtw-verify-recipes-v1", changes=[
            dict(name="warehouse", any=["inventory.py"], instructions="Verify stock.")]))
        with patch("general_quality.local_tip", return_value=sha):
            self.assertEqual(project_guidance(state)["text"], "Inspect stock and reservations.")
        data = recipes.select(*identity, {}, "mtw:verify:stage-1", dict(base=sha, tree="b"*40),
                              paths=["inventory.py"], repo=self.repo)
        self.assertEqual(data[0]["instructions"], "Verify stock.")
        with self.assertRaises(ValueError):
            policy.enabled(self.repo, sha, identity[0], "test", "qa_cases")
        doc = dict(format="mtw-qa-cases-v1", guides=[
            dict(feature="stock", path="count", instructions="Read inventory")])
        index = dict(repository=identity[0], branch=identity[1], project=policy.PROJECT, qa_cases=policy.CASES)
        rules = qa_paths.case_rules(index, {policy.PROJECT: project, policy.CASES: doc}.__getitem__)
        self.assertEqual(rules["guides"]["stock", "count"], "Read inventory")
        self.assertFalse(rules["isolated"])
        doc["isolated"] = [{"runner": "privileged"}]
        with self.assertRaises(ValueError):
            qa_paths.case_rules(index, {policy.PROJECT: project, policy.CASES: doc}.__getitem__)

    def test_edit_recipe_text_without_retargeting_authorization(self):
        doc = recipes.historical()
        for group in ("pinned", "changes"):
            doc[group][-1]["instructions"] = "Updated verification steps."
        self.assertEqual(recipes.validate(doc)["pinned"][-1]["instructions"], "Updated verification steps.")
        doc["pinned"][-1]["tree"] = "b"*40
        with self.assertRaises(ValueError):
            recipes.validate(doc)

    def test_project_checks_extend_approved_tools_without_removing_host_gates(self):
        import project_checks
        project = dict(format="mtw-project-v1", repository="github.com/example/warehouse", branch="main",
                       capabilities=["checks"])
        self.commit(policy.PROJECT, project)
        host = dict(executor="host", commands=[["npm", "test"], ["guard"]], scoped_commands=[
            dict(paths=["src/"], commands=[["guard-scope"]])])
        test = ["npm", "test", "--", "tests/order.spec.ts"]
        doc = dict(format="mtw-checks-v1", project=policy.PROJECT, executor="host", commands=[test])
        sha = self.commit(project_checks.PATH, doc)
        result = project_checks.at_revision(host, self.repo, sha, repository=project["repository"], branch="main")
        self.assertEqual(result["commands"], [*host["commands"], test])
        self.assertEqual(result["scoped_commands"], host["scoped_commands"])
        for unsafe in (["sh", "-c", "exit 0"], ["npm","test","--","../outside.js"],
                       ["npm","test","--","tests/a.ts","--config=x"]):
            with self.assertRaises(ValueError):
                project_checks.bind(host, dict(doc, commands=[unsafe]))

    def test_qa_selection_and_claim_keep_the_same_narrowed_binding(self):
        from test_qa_paths import catalog, path, dispatch, sessions, SHA_TIP
        from native_dispatch import NativeDispatcher
        import base64
        import instructions
        spec = json.loads(json.dumps(self.cases()))
        row = next(r for r in spec["supplemental"] if r["runner"] == "npc-payoff-refresh")
        row["requires"] = []
        feature = row["feature"]
        target = path(row["paths"][0], ["story_en"])
        io = catalog([target], fid=feature)
        idx = io.gh_responses["contents/.mtw/features/index.json"]
        index = json.loads(base64.b64decode(idx["content"]))
        index["qa_cases"] = policy.CASES
        idx["content"] = base64.b64encode(json.dumps(index).encode()).decode()
        io.gh_responses["contents/" + policy.CASES] = dict(type="file",
            content=base64.b64encode(json.dumps(spec).encode()).decode())
        dispatch(io)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertNotIn("supplemental_case", claim)
        self.assertEqual(claim["qa_policy"], dict(sha=SHA_TIP, digest=policy.digest(spec)))
        fresh = NativeDispatcher(io.config, mode="qa", io=io)
        self.assertIsNone(fresh._supplemental_case(item))
        with patch("setup_workflow.repository_id", return_value=qa_paths.DOKI[0]), \
                patch.object(policy, "revision", return_value=spec):
            self.assertNotIn("npc-payoff-refresh", instructions.doki_qa_guide(item, claim, io.scope, self.repo, self.repo))
            with self.assertRaises(ValueError):
                qa_paths.worker_binding(self.repo, item, dict(claim, qa_policy={}))

    def test_claim_uses_only_its_own_handbook_and_evidence_directory(self):
        import instructions
        import qa_project
        self.commit(policy.RESOURCES, dict(qa_project.resources(), format="mtw-qa-resources-v1",
                                          evidence=".mtw-evidence/sessions"))
        doc = self.cases()
        doc["handbook"] = dict(common=["{{evidence}}", "{{repo_json}}"], procedures=[
            dict(runner="account-profile", instructions='python "{{scripts}}isolated_qa.py" --repo-dir "{{repo}}"'),
            dict(runner="browser-session-exchange", instructions="unrelated procedure")])
        sha = self.commit(policy.CASES, doc)
        binding = qa_paths.case_bindings(doc)
        path = dict(id="account-profile", profile="gameplay", requires=[])
        item = dict(creator_type="agent", metadata=dict(mtw_native_scope="scope"),
                    description="MTW_QA_SESSION scope test\n" + qa_paths.marker(path)
                    + qa_paths.policy_marker(sha, binding) + "- 功能 ID：`account-settings-privacy`")
        claim = dict(role="qa", qa_paths=1, supplemental_case="account-profile",
                     qa_policy=dict(sha=sha, digest=binding["digest"]))
        self.commit(policy.CASES, {"handbook": "not the tested version"})
        context = {}
        with patch("setup_workflow.repository_id", return_value=qa_paths.DOKI[0]):
            guide = instructions.doki_qa_guide(item, claim, "scope", self.repo, self.repo / "tools",
                                               python="python3", context=context)
            self.assertIn(".mtw-evidence/sessions", context["qa_handbook"])
            self.assertIn(json.dumps(str(self.repo)), context["qa_handbook"])
            self.assertEqual(guide, f'python3 "{self.repo / "tools" / "isolated_qa.py"}" --repo-dir "{self.repo}"')
            self.assertFalse(instructions.doki_qa_guide(item, dict(claim, supplemental_case="wrong"),
                                                        "scope", self.repo, self.repo))
        for bad in ["{{issue}}", "MTW_NATIVE_QA_DOKI 1", "x\0"]:
            with self.assertRaises(ValueError):
                qa_paths.handbook(dict(doc["handbook"], common=[bad]))
        row = doc["handbook"]["procedures"][0]
        with self.assertRaises(ValueError):
            qa_paths.handbook(dict(common=["text"], procedures=[row, row]))

    def test_dispatch_can_defer_or_disable_but_cannot_grant_new_recovery(self):
        rules = dict(qa_paths.LEGACY_DISPATCH, recovery={}, fixture_retry=[],
                     wait_seconds=dict(qa_paths.WAIT_SECONDS, wait_fixture=900))
        doc = dict(self.cases(), dispatch=rules)
        binding = qa_paths.case_bindings(doc)
        record = qa_paths.retry_record(None, "wait_fixture", "test", 1000, binding=binding)
        self.assertEqual(record["retry_at"], 1900)
        self.assertFalse(qa_paths.dispatch_policy(binding)["recovery"])
        for change in (dict(recovery={"billing": "guest"}), dict(fixture_retry=["other"]),
                       dict(wait_seconds=dict(rules["wait_seconds"], wait_fixture=True)),
                       dict(backend_only=["journey"])):
            with self.assertRaises(ValueError):
                qa_paths.case_bindings(dict(doc, dispatch=dict(rules, **change)))

    def test_regression_filters_and_extraction_share_layout_at_tip(self):
        import project_rsi_regression as reg
        import qa_project
        self.commit(policy.CASES, self.cases())
        self.commit(policy.LAYOUT, dict(qa_project.LEGACY, frontend="ui", scripts="tools", format="mtw-qa-layout-v1"))
        config = json.loads((Path(__file__).parent / "fixtures/target" / policy.REGRESSION).read_text(encoding="utf8"))
        config.update(auth_tests=["tests/unit/new.test.ts"], script_inputs=["credentials.mjs"])
        tip = self.commit(policy.REGRESSION, config)
        bad = self.commit(policy.REGRESSION, dict(config, frontend_inputs=["../secrets"]))
        plan = reg.regression_plan(self.repo, tip)
        self.assertEqual(reg.suites(plan, {"tools/credentials.mjs"}, set()), ["frontend_auth"])
        self.assertEqual(reg.suites(plan, {"ui/tests/unit/new.test.ts"}, set()), ["frontend_auth"])
        self.assertFalse(reg.suites(plan, {"scripts/qa-credentials.mjs"}, set()))
        self.assertIn("ui/src", plan["paths"])
        with self.assertRaises(ValueError):
            reg.regression_plan(self.repo, bad)

    def test_release_workers_are_scoped_and_untrusted_links_block_reuse(self):
        import check_runtime as runtime
        import project_checks
        import os
        settings = dict(manifest_name="verify-app", script="service/scripts/safety.py",
                        worker_env="MTW_GATE_WORKERS", busy_workers=3)
        spec = project_checks._release_gate(dict(release_gate=settings))
        self.commit(".mtw/verify/manifest.json", dict(name="verify-app", format="mtw-verify-skill-v1"))
        self.commit(settings["script"], "MTW_GATE_WORKERS")
        command = ["python", settings["script"]]
        with patch.object(os, "getloadavg", return_value=(20, 0, 0), create=True), \
                patch.object(os, "cpu_count", return_value=8), patch.dict(os.environ, {}, clear=True):
            with runtime.gate_policy(spec):
                self.assertEqual(runtime.check_environment(command, self.repo)["MTW_GATE_WORKERS"], "3")
                self.assertIsNone(runtime.check_environment(["python", "other.py"], self.repo))
            self.assertIsNone(runtime.check_environment(command, self.repo))
        for bad in (dict(worker_env="PATH"), dict(script="../other.py"), dict(busy_workers=0)):
            with self.assertRaises(ValueError):
                project_checks._release_gate(dict(release_gate=dict(settings, **bad)))
        cache = dict(frontend="ui/node_modules", backend="service/.venv",
                     manifests=["ui/package-lock.json", "ui/package.json", "libs/ui-kit/package.json"],
                     workspace_links={"ui-kit": "libs/ui-kit"})
        focus = dict(frontend=dict(root="ui"), backend=dict(root="service"))
        self.assertEqual(project_checks._cache(cache, focus), cache)
        with self.assertRaises(ValueError):
            project_checks._cache(dict(cache, workspace_links={"ui-kit": "../ui-kit"}), focus)

    def test_cache_reuse_needs_both_the_declared_target_and_lockfile_link(self):
        import check_runtime as runtime
        import os
        import subprocess
        folder = self.repo / "ui/node_modules"
        folder.mkdir(parents=True)
        self.commit("libs/ui-kit/package.json", {"name": "ui-kit"})
        target = self.repo / "libs/ui-kit"
        link = folder / "ui-kit"
        if os.name == "nt":
            subprocess.run(["node", "-e", "require('node:fs').symlinkSync(process.argv[1],process.argv[2],'junction')",
                            str(target), str(link)], check=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
        declaration = {"ui-kit": "libs/ui-kit"}
        for relative in ("../libs/ui-kit", "../other/ui-kit"):
            lock = {"packages": {"node_modules/ui-kit": {"link": True, "resolved": relative}}}
            (folder.parent / "package-lock.json").write_text(json.dumps(lock), encoding="utf8")
            if relative == "../libs/ui-kit":
                self.assertTrue(runtime._dependencies(folder, declaration))
            else:
                with self.assertRaises(ValueError):
                    runtime._dependencies(folder, declaration)
            with self.assertRaises(ValueError):
                runtime._dependencies(folder, {})

    def test_routing_uses_explicit_requirements_and_narrows_restart_paths(self):
        inventory = dict(id="inventory-gifts", profile="gameplay", requires=["story_zh"])
        spec = self.cases()
        spec["routing"] = dict(text_prerequisites="legacy-only", restart={}, retest=[], save_locales=["en", "zh-TW"])
        spec["dispatch"] = dict(qa_paths.LEGACY_DISPATCH, fixture_retry=[])
        binding = qa_paths.case_bindings(spec)
        self.assertEqual(qa_paths.requirements("inventory-gifts", inventory, "库存扣减", True, binding), ["story_zh"])
        self.assertEqual(qa_paths.requirements("legacy", None, "库存扣减", True, binding), ["paid"])
        self.assertNotIn(qa_paths._OFFLINE_ADVISOR_PATH, binding["supplemental"])
        self.assertEqual(binding["dispatch"]["fixture_retry"], [])
        path = dict(id="save-language", profile="gameplay", requires=[])
        item = dict(description="- 功能 ID：`save-resume`\n" + qa_paths.marker(path) +
                    qa_paths.policy_marker("a"*40, binding))
        self.assertEqual(qa_paths.restart_reason(item, qa_paths._RESTART), "save_read")
        reason = qa_paths.restart_reason(item, binding["routing"]["restart"])
        self.assertIsNone(reason)
        item["metadata"] = dict(mtw_native_claim=json.dumps(
            dict(qa_restart_reason=reason, qa_policy=dict(sha="a"*40, digest=binding["digest"]))))
        self.assertIsNone(qa_paths.portable_reason(item))
        spec["routing"]["restart"] = {"save_read": dict(qa_paths._RESTART["save_read"], paths=["new"])}
        with self.assertRaises(ValueError):
            qa_paths.case_bindings(spec)

    def test_browser_project_and_runner_paths_are_bounded(self):
        spec = self.cases()
        spec["playwright"].update(project="chromium", config="playwright.config.ts")
        sha = self.commit(policy.CASES, spec)
        self.assertEqual(qa.case_plan(self.repo, sha)["playwright"]["project"], "chromium")
        for path in ("../playwright.config.ts", "--config.ts", "/tmp/playwright.config.ts"):
            self.assertFalse(policy.playwright_config(path))
        self.assertEqual(policy.test_runner(dict(runner=dict(playwright="node_modules/playwright/cli.js", workers=3))),
                         ("node_modules/playwright/cli.js", 3))
        for row in (dict(workers=True), dict(workers=99), dict(playwright="../other.js"),
                    dict(browser_timeout=601), dict(cli_pattern="../*.js")):
            with self.assertRaises(ValueError):
                policy.test_runner(dict(runner=row))

    def test_project_focus_supports_pnpm_and_direct_pytest_with_an_extra_step(self):
        import project_checks
        import dev_checks
        direct = ["python", "-m", "pytest", "-q", "--"]
        focus = dict(backend=dict(root="service", sources=["src/"], tests="tests/", runner="pytest", argv=direct),
                     frontend=dict(root="ui", sources=["src/"], tests="unit/", runner="pnpm", argv=["pnpm", "test", "--"]),
                     packages=["libs/"])
        groups = [dict(lane="frontend", paths=["ui/"], commands=[
            ["pnpm", "--dir", "ui", "install", "--frozen-lockfile"], ["pnpm", "--dir", "ui", "run", "build"]]),
            dict(lane="backend", paths=["service/"], commands=[[*direct[:-1], "service"]])]
        host = dict(executor="host", commands=[["git", "diff", "--check"]], allowed_commands=[direct],
                    scoped_commands=groups)
        doc = dict(format="mtw-checks-v1", executor="host", project=policy.PROJECT, commands=host["commands"],
                   scoped_commands=groups, parallel=["frontend", "backend"], focus=focus)
        spec = project_checks.bind(host, doc)
        result = dev_checks.plan(spec, "github.com/example/app", ["ui/unit/cart.test.ts", "service/tests/test_cart.py"],
                                ordinary=True)
        self.assertEqual(result["mode"], "focused")
        self.assertIn(("ui", ["pnpm", "test", "--", "unit/cart.test.ts"]), result["steps"])
        self.assertIn(("service", [*direct, "tests/test_cart.py"]), result["steps"])
        with self.assertRaises(ValueError):
            project_checks.bind(dict(host, allowed_commands=[]), doc)

    @staticmethod
    def cases():
        isolated = [dict(feature=f, paths=list(ids), runner=r, requires=list(req))
                    for f, (r, ids, req) in qa_paths._ISOLATED.items()]
        isolated.extend([dict(feature=qa.SCOPE[k][0], paths=[qa.SCOPE[k][1]], runner=k, requires=req)
                         for k, req in (("interaction-consent", ["story_zh"]), ("legacy-sqlite-migration", []))])
        supplemental = [dict(feature=f, paths=[p], runner=r, requires=list(req))
                        for (f, p), (r, req) in qa_paths._SUPPLEMENTAL.items()]
        prerequisites = [dict(feature=f, path=p, requires=list(req)) for (f, p), req in qa_paths._REQUIRED.items()]
        suites = {k: dict(pytest=list(v), expected=qa.FIXED_CASES.get(k), vitest=qa.VITEST.get(k),
                          browser=isolated_web.CASES.get(k)) for k, v in qa.PYTEST.items()}
        routes = {p[5:].replace("/", "_").replace("-", "_"): p
                  for p in re.findall(r"'(/api/[\w/-]+)'", qa_samples.sample("journey.ts"))}
        routes["home"] = "/api/demo/home"
        fixtures = dict(routes=routes, languages=["zh-CN", "zh-TW", "en"], warmup=dict(default=["/"], encounter=["/"]),
                        landing=dict(endpoint="/api/lp/demo", payload="app/lp/demo.json", languages=["en", "zh-TW"]),
                        journey=dict(player="a", avatar="b", pack="c", offered=dict(title="it's \"data\"", detail="a"),
                                     active=dict(title="done", detail="b")))
        return dict(format="mtw-qa-cases-v1", isolated=isolated, supplemental=supplemental,
                    prerequisites=prerequisites, suites=suites, fixtures=fixtures,
                    playwright=dict(config="tests/playwright/playwright.config.ts", project="desktop", timeout_ms=60000))
