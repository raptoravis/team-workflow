import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from xml.etree import ElementTree

import env_isolation  # noqa: F401
from test_qa_paths import catalog, dispatch, path, sessions

import instructions
import isolated_qa as runner
import qa_paths


FEATURE = "dev-qa-synthetic-identities"
PATH = dict(path("paired-session-and-h5-grants"), profile="creator")
CASE = "dev-qa-paired-grants"
SHA = "a" * 40
BINDING = {
    "digest": "b" * 64,
    "isolated": {},
    "supplemental": {},
    "prerequisites": {},
    "guides": {},
    "handbook": ("Shared QA rules", {}),
}
EXPECTED = {
    "test_dev_qa.py": (
        "test_anonymous_pair_forbidden",
        "test_pairing_deadline_and_grant_continuity",
        "test_pre_cutover_approval_and_logged_out_operator_cannot_exchange",
        "test_manual_roles_real_h5_invites_and_device_revoke",
        "test_partial_failure_retry_pair_binding_and_switch_off",
    ),
    "test_h5_release.py": (
        "test_qa_operator_permissions_do_not_grant_content_review",
        "test_qa_review_scope_even_with_ops_roles",
        "test_qa_review_and_delegated_publish_keep_separate_authority",
    ),
}


class DevQaPairedGrantsTests(unittest.TestCase):
    def test_older_pinned_manifest_routes_only_the_creator_pairing_path(self):
        self.assertEqual(qa_paths.supplemental_case(FEATURE, PATH, [], BINDING), CASE)
        for feature, focus, required, binding in (
            (FEATURE, PATH, [], None),
            (FEATURE, dict(PATH, id="env-gate-and-batch-prepare"), [], BINDING),
            (FEATURE, dict(PATH, profile="guest"), [], BINDING),
            (FEATURE, dict(PATH, requires=["admin"]), [], BINDING),
            (FEATURE, PATH, ["admin"], BINDING),
            ("other-feature", PATH, [], BINDING),
        ):
            with self.subTest(feature=feature, focus=focus, required=required):
                self.assertIsNone(qa_paths.supplemental_case(feature, focus, required, binding))

    def test_dispatch_and_guide_require_an_equipped_node_and_the_current_claim(self):
        markers = {
            qa_paths.ISOLATED_MARKER,
            qa_paths.FIXED_MARKER,
            qa_paths.MATRIX_DEPS_MARKER,
            qa_paths.DEV_QA_PAIRED_GRANTS_MARKER,
        }
        for missing in sorted(markers):
            with self.subTest(missing=missing):
                io = catalog([PATH], version=2, fid=FEATURE)
                io.agents[0]["instructions"] += "\n" + "\n".join(sorted(markers - {missing}))
                with mock.patch.object(qa_paths, "case_rules", return_value=BINDING):
                    report = dispatch(io)
                self.assertEqual(report["dispatched"], 0, report)
                self.assertEqual(report["qa_gaps"][FEATURE + "/" + PATH["id"]], ["isolated_qa:" + CASE])

        io = catalog([PATH], version=2, fid=FEATURE)
        scope = {"repository": qa_paths.DOKI[0], "branch": qa_paths.DOKI[1]}
        io.agents[0]["instructions"] += instructions.doki_qa_instructions(
            scope, Path("/repo"), Path("/scripts"), full=False
        )
        with mock.patch.object(qa_paths, "case_rules", return_value=BINDING):
            self.assertEqual(dispatch(io)["dispatched"], 1)
        issue, = sessions(io)
        claim = json.loads(issue["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["qa_policy"]["digest"], BINDING["digest"])
        self.assertEqual(claim["supplemental_case"], CASE)

        with mock.patch.object(qa_paths, "worker_binding", return_value=BINDING):
            args = (io.scope, Path("/repo"), Path("/scripts"))
            guide = instructions.doki_qa_guide(issue, claim, *args)
            self.assertIn("--case dev-qa-paired-grants --expected-sha DEPLOYED_SHA", guide)
            self.assertIn("node --test scripts/dev-qa-identities.test.mjs", guide)
            self.assertIn("console error", guide)
            self.assertEqual(instructions.doki_qa_guide(issue, dict(claim, supplemental_case=None), *args), "")

    def test_only_one_case_at_the_same_full_managed_local_sha(self):
        for mode, catalog_sha, expected, cases in (
            ("local", SHA, None, [CASE]),
            ("local", SHA, SHA, [CASE, "billing"]),
            ("remote", SHA, SHA, [CASE]),
            ("project", SHA, SHA, [CASE]),
            ("local", "b" * 40, SHA, [CASE]),
            ("local", SHA, "b" * 40, [CASE]),
            ("local", SHA[:12], SHA[:12], [CASE]),
        ):
            with self.subTest(mode=mode, catalog_sha=catalog_sha, expected=expected, cases=cases):
                with mock.patch.object(runner, "versions", return_value={
                    "mode": mode, "catalog_sha": catalog_sha, "deployed_sha": SHA,
                }), mock.patch.object(runner, "case_plan") as plan:
                    with self.assertRaises(ValueError):
                        runner.execute(Path("."), cases, expected_sha=expected)
                    plan.assert_not_called()

        before = {"mode": "local", "catalog_sha": SHA, "deployed_sha": SHA}
        with (
            mock.patch.object(runner, "versions", return_value=before),
            mock.patch.object(runner, "case_plan", return_value=None),
            mock.patch.object(runner, "_execute_plan") as execute_plan,
        ):
            runner.execute(Path("."), [CASE], expected_sha=SHA)
        execute_plan.assert_called_once_with(Path("."), [CASE], SHA, before, None, None, None)

    def test_requires_all_eight_passing_guarded_pytest_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backend = root / "src" / "backend"
            backend.mkdir(parents=True)
            expected_nodes = [
                f"tests/{file}::{name}" for file, names in EXPECTED.items() for name in names
            ]
            expected_names = [name for names in EXPECTED.values() for name in names]

            for invalid in (None, "missing", "duplicate", "skipped"):
                def run(args, cwd, env):
                    self.assertEqual(cwd, backend)
                    self.assertEqual(args[-8:], expected_nodes)
                    self.assertIn("-I", args)
                    guard = args.index(runner.HERE / "isolated_guard.py")
                    self.assertEqual(args[guard + 1:guard + 3], [root, "-p"])
                    self.assertEqual(args[args.index("--basetemp") + 1], root / "pt")
                    self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                    self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")

                    report = args[args.index("--junitxml") + 1]
                    suite = ElementTree.Element("testsuite")
                    names = expected_names[:-1] if invalid == "missing" else expected_names
                    for index, name in enumerate(names):
                        if invalid == "duplicate" and index == 7:
                            name = names[0]
                        row = ElementTree.SubElement(suite, "testcase", name=name)
                        if invalid == "skipped" and index == 7:
                            ElementTree.SubElement(row, "skipped")
                    ElementTree.ElementTree(suite).write(report, encoding="utf8")
                    return mock.Mock(returncode=0, stdout=b"")

                with self.subTest(evidence=invalid), mock.patch.object(runner, "run", side_effect=run):
                    if invalid:
                        error = runner.BackendCheckError if invalid == "skipped" else ValueError
                        with self.assertRaises(error):
                            runner.run_backend(CASE, backend, Path("python"), {})
                    else:
                        details = runner.run_backend(CASE, backend, Path("python"), {})
                        self.assertEqual(details["cases"], expected_names)
                        self.assertEqual(details["pytest"], 8)
                        self.assertEqual(details["network"], "denied")
                        self.assertEqual(details["subprocess"], "denied")
                        self.assertEqual(details["sqlite"], "sandbox_only")
                        self.assertTrue(details["supplemental_only"])
                        self.assertFalse(details["browser_verified"])


if __name__ == "__main__":
    unittest.main()
