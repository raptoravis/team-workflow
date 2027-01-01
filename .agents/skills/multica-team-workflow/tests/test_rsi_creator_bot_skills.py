import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import env_isolation  # noqa: F401
import instructions
import isolated_qa as runner
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


FEATURE = "local-creator-bots-daemon-workbench"
PATH = dict(path("skills-zip-import-and-project-clone"), profile="creator")
CASE = "creator-bot-skills"
SHA = "a" * 40
BINDING = dict(supplemental={}, prerequisites={}, routing={}, dispatch={}, handbook=("", {}))


class CreatorBotSkillsTests(unittest.TestCase):
    def test_pinned_manifest_without_binding_routes_only_the_creator_path(self):
        self.assertEqual(qa_paths.supplemental_case(FEATURE, PATH, [], BINDING), CASE)
        for feature, target, requirements in (
            ("other-feature", PATH, []),
            (FEATURE, dict(PATH, id="another-path"), []),
            (FEATURE, dict(PATH, profile="guest"), []),
            (FEATURE, dict(PATH, requires=["paid"]), []),
            (FEATURE, PATH, ["paid"]),
        ):
            with self.subTest(target=target, requirements=requirements):
                self.assertIsNone(qa_paths.supplemental_case(feature, target, requirements, BINDING))

    def test_dispatch_requires_capable_node_and_exposes_exact_runner(self):
        io = catalog([PATH], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + "\n".join((qa_paths.ISOLATED_MARKER, qa_paths.FIXED_MARKER))
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.CREATOR_BOT_SKILLS_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 1)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["supplemental_case"], CASE)
        self.assertFalse(claim.get("isolated_case"))
        common = instructions.doki_qa_instructions(
            dict(repository=qa_paths.DOKI[0], branch="dev"), Path("/repo"), Path("/scripts"), full=False)
        self.assertIn("仅有 claim.supplemental_case 时", common)
        self.assertIn("无需另有 claim.isolated_case", common)
        with patch.object(qa_paths, "worker_binding", return_value=BINDING):
            guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
            self.assertIn("claim.supplemental_case=creator-bot-skills", guide)
            self.assertIn("--case creator-bot-skills --expected-sha DEPLOYED_SHA", guide)
            self.assertIn("非预期 4xx/5xx", guide)
            for invalid in (dict(claim, supplemental_case=None), dict(claim, isolated_case=CASE)):
                self.assertEqual(instructions.doki_qa_guide(
                    item, invalid, io.scope, Path("/repo"), Path("/scripts")
                ), "")
            mismatched = dict(claim, supplemental_case="other")
            self.assertEqual(instructions.doki_qa_guide(
                item, mismatched, io.scope, Path("/repo"), Path("/scripts")
            ), "")

    def test_runner_refuses_unpinned_mixed_or_nonmatching_deployment(self):
        for mode, catalog_sha, expected, cases in (
            ("local", SHA, None, [CASE]),
            ("local", SHA, SHA, [CASE, "billing"]),
            ("remote", SHA, SHA, [CASE]),
            ("project", SHA, SHA, [CASE]),
            ("local", "b" * 40, SHA, [CASE]),
            ("local", SHA, "b" * 40, [CASE]),
        ):
            with self.subTest(mode=mode, expected=expected, cases=cases), patch.object(
                runner, "versions", return_value=dict(mode=mode, catalog_sha=catalog_sha, deployed_sha=SHA)
            ), patch.object(runner, "test_dependencies") as dependencies:
                with self.assertRaises(ValueError):
                    runner.execute(Path("."), cases, expected_sha=expected)
                dependencies.assert_not_called()

    def test_backend_requires_both_guarded_api_tests_for_a_receipt(self):
        with TemporaryDirectory() as directory:
            backend = Path(directory) / "src" / "backend"
            backend.mkdir(parents=True)

            def run(args, cwd, env):
                self.assertIn(runner.HERE / "isolated_guard.py", args)
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                self.assertEqual(args[-2:], [
                    "tests/test_authoring_bots.py::" + name for name in runner.CREATOR_BOT_SKILLS_BACKEND
                ])
                report = args[args.index("--junitxml") + 1]
                cases = "".join(f'<testcase name="{name}"/>' for name in completed)
                report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf8")
                return Mock(returncode=0)

            completed = runner.CREATOR_BOT_SKILLS_BACKEND
            with patch.object(runner, "run", side_effect=run):
                result = runner.run_backend(CASE, backend, Path("python"), {})
                self.assertEqual(result["pytest"], 2)
                self.assertTrue(result["supplemental_only"])
                self.assertFalse(result["browser_verified"])
                completed = completed[:1]
                with self.assertRaisesRegex(ValueError, "incomplete isolated path evidence"):
                    runner.run_backend(CASE, backend, Path("python"), {})
