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
