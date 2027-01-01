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
        with patch.object(policy, "revision", return_value=None):
            doc = gate.gates(self.repo, "a" * 40)
        doc.update(format="mtw-gates-v1", online=dict(config="tests/playwright/playwright.config.deploy.ts",
                                                      project="chromium", cases=dict(deploy.CASES)))
        doc["smoke"][0]["minimum"] += 1
        doc["online"]["cases"]["extra.spec.ts"] = ["new mandatory evidence"]
        sha = self.commit(policy.GATES, doc)
        self.assertEqual(gate.gates(self.repo, sha)["smoke"][0]["minimum"], 8)
        _, _, _, checks, suite = deploy.online_policy(self.repo, sha)
        self.assertEqual(len(checks), len(deploy.REQUIRED) + 1)
        self.assertNotEqual(suite, deploy.SUITE_ID)
        doc["cli"]["minimum"] = 1
        doc["online"]["cases"].pop(next(iter(deploy.CASES)))
        bad = self.commit(policy.GATES, doc)
        with self.assertRaises(ValueError):
            gate.gates(self.repo, bad)
        with self.assertRaises(ValueError):
            deploy.online_policy(self.repo, bad)
        with patch.object(deploy, "require_version", return_value=sha):
            with self.assertRaisesRegex(ValueError, "mandatory online"):
                deploy.verify_receipt(self.repo, sha, dict(host=deploy.LOCAL_HOST, base=sha, version=sha,
                                                         suite=deploy.SUITE_ID, passed=len(deploy.REQUIRED)), git)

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
        rendered = isolated_web.journey_script(plan["fixtures"])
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

    @staticmethod
    def cases():
        isolated = [dict(feature=f, paths=list(ids), runner=r, requires=list(req))
                    for f, (r, ids, req) in qa_paths._ISOLATED.items()]
        isolated.extend([dict(feature=qa.SCOPE[k][0], paths=[qa.SCOPE[k][1]], runner=k, requires=req)
                         for k, req in (("interaction-consent", ["story_zh"]), ("legacy-sqlite-migration", []))])
        supplemental = [dict(feature=f, paths=[p], runner=r, requires=list(req))
                        for (f, p), (r, req) in qa_paths._SUPPLEMENTAL.items()]
        prerequisites = [dict(feature=f, path=p, requires=req) for (f, p), req in qa_paths._REQUIRED.items()]
        suites = {k: dict(pytest=list(v), expected=qa.FIXED_CASES.get(k), vitest=qa.VITEST.get(k),
                          browser=isolated_web.CASES.get(k)) for k, v in qa.PYTEST.items()}
        routes = {p[5:].replace("/", "_").replace("-", "_"): p
                  for p in re.findall(r"'(/api/[\w/-]+)'", isolated_web.JOURNEY)}
        routes["home"] = "/api/demo/home"
        fixtures = dict(routes=routes, languages=["zh-CN", "zh-TW", "en"], warmup=dict(default=["/"], encounter=["/"]),
                        landing=dict(endpoint="/api/lp/demo", payload="app/lp/demo.json", languages=["en", "zh-TW"]),
                        journey=dict(player="a", avatar="b", pack="c", offered=dict(title="it's \"data\"", detail="a"),
                                     active=dict(title="done", detail="b")))
        return dict(format="mtw-qa-cases-v1", isolated=isolated, supplemental=supplemental,
                    prerequisites=prerequisites, suites=suites, fixtures=fixtures,
                    playwright=dict(config="tests/playwright/playwright.config.ts", project="desktop", timeout_ms=60000))
