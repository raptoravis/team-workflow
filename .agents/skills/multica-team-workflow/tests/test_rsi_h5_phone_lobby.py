"""Regression coverage for the pinned H5 audience and phone-lobby runner."""
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import env_isolation  # noqa: F401
from test_qa_paths import catalog, dispatch, path, sessions

import instructions
import isolated_qa as runner
import qa_paths


FEATURE = "dev-h5-first-release-phone-lobby"
PATH = dict(path("audience-phone-lobby-and-revocation"), profile="creator")
CASE = "h5-phone-lobby"
SHA = "a" * 40
BINDING = dict(guides={}, isolated={}, supplemental={}, prerequisites={}, digest='b' * 64, handbook=("", {}))


class H5PhoneLobbyTests(unittest.TestCase):
    def test_pinned_path_requires_worker_capability_and_exposes_its_guide(self):
        for feature, target, needs in (
            ("other-feature", PATH, []),
            (FEATURE, dict(PATH, id="developer-shortcut-delegate-and-all-dev-lobby"), []),
            (FEATURE, dict(PATH, profile="guest"), []),
            (FEATURE, dict(PATH, requires=["paid"]), []),
            (FEATURE, PATH, ["paid"]),
        ):
            self.assertIsNone(qa_paths.supplemental_case(feature, target, needs, BINDING))

        io = catalog([PATH], version=2, fid=FEATURE)
        common = "\n" + qa_paths.FIXED_MARKER + "\n" + qa_paths.ISOLATED_MARKER
        io.agents[0]["instructions"] += common
        with patch.object(qa_paths, "case_rules", return_value=BINDING):
            blocked = dispatch(io)
            self.assertEqual(blocked["dispatched"], 0, blocked)
            self.assertEqual(blocked["qa_gaps"][FEATURE + "/" + PATH["id"]], ["isolated_qa:" + CASE])
            io.agents[0]["instructions"] += "\n" + qa_paths.H5_PHONE_LOBBY_MARKER
            dispatched = dispatch(io)
            self.assertEqual(dispatched["dispatched"], 1, dispatched)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["supplemental_case"], CASE)
        with patch.object(qa_paths, "worker_binding", return_value=BINDING):
            guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
            self.assertIn("--case h5-phone-lobby --expected-sha DEPLOYED_SHA", guide)
            self.assertIn("未捕获页面异常", guide)
            self.assertEqual(instructions.doki_qa_guide(
                item, dict(claim, supplemental_case="h5-release-sod"), io.scope, Path("/repo"), Path("/scripts")
            ), "")

    def test_requires_one_case_and_matching_full_local_sha(self):
        for mode, catalog_sha, expected, cases in (
            ("local", SHA, None, [CASE]),
            ("local", SHA, SHA, [CASE, "billing"]),
            ("remote", SHA, SHA, [CASE]),
            ("project", SHA, SHA, [CASE]),
            ("local", "b" * 40, SHA, [CASE]),
            ("local", SHA[:7], SHA[:7], [CASE]),
        ):
            with self.subTest(mode=mode, expected=expected, cases=cases), patch.object(
                runner, "versions", return_value=dict(mode=mode, catalog_sha=catalog_sha, deployed_sha=catalog_sha)
            ):
                with self.assertRaises(ValueError):
                    runner.execute(Path("."), cases, expected_sha=expected)

    def test_guarded_backend_requires_whole_file_and_each_live_revocation(self):
        for missing in (False, True):
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "backend"
                (backend / "tests").mkdir(parents=True)
                names = list(runner.H5_PHONE_LOBBY_CASES)
                if missing:
                    names.remove("test_live_phone_lobby_revocation[reviewer]")
                node_ids = [f"tests/test_h5_release.py::{name}" for name in names]

                def pytest_run(args, workdir, env):
                    self.assertEqual(workdir, backend)
                    self.assertIn(runner.HERE / "isolated_guard.py", args)
                    self.assertIn("tests/test_h5_release.py", args)
                    self.assertIn("tests/" + runner.H5_PHONE_TEST_FILE, args)
                    self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                    self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
                    Path(env["MTW_QA_COLLECTION"]).write_text(json.dumps(node_ids), encoding="utf8")
                    if "--collect-only" not in args:
                        suite = ElementTree.Element("testsuite")
                        for name in names:
                            ElementTree.SubElement(suite, "testcase", name=name)
                        ElementTree.ElementTree(suite).write(args[args.index("--junitxml") + 1])
                    return CompletedProcess(args, 0, b"", b"")

                with patch.object(runner, "run", side_effect=pytest_run):
                    if missing:
                        with self.assertRaisesRegex(ValueError, "incomplete H5 whole-file evidence"):
                            runner.run_backend(CASE, backend, Path("python"), {})
                    else:
                        receipt = runner.run_backend(CASE, backend, Path("python"), {})
                        self.assertEqual(receipt["executed"], len(names))
                        self.assertEqual(receipt["coverage"], "whole_file")
                        self.assertEqual(receipt["network"], "denied")

    def test_requires_both_frontend_files_and_their_own_revocation_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "frontend"
            pairs = list(runner.H5_PHONE_FRONTEND_CASES.items())
            for swapped in (False, True):
                with self.subTest(swapped=swapped):
                    def vitest_run(args, workdir, env, **kwargs):
                        self.assertEqual(workdir, frontend)
                        self.assertNotIn("-t", args)
                        suites = [{
                            "name": str(frontend / file),
                            "assertionResults": [{
                                "title": pairs[1 - i][1] if swapped else title, "status": "passed"
                            }],
                        } for i, (file, title) in enumerate(pairs)]
                        report = args[args.index("--outputFile") + 1]
                        report.write_text(json.dumps(dict(success=True, numPassedTests=2,
                                                          numTotalTests=2, testResults=suites)), encoding="utf8")
                        return CompletedProcess(args, 0, b"", b"")

                    with patch.object(runner, "run", side_effect=vitest_run):
                        if swapped:
                            with self.assertRaises(runner.FrontendCheckError):
                                runner.run_h5_phone_lobby_frontend(frontend, {})
                        else:
                            receipt = runner.run_h5_phone_lobby_frontend(frontend, {})
                            self.assertEqual(receipt["frontend_files"], dict.fromkeys(dict(pairs), 1))
                            self.assertFalse(receipt["browser_verified"])

    @unittest.skipUnless(os.name == "nt", "Windows long paths only")
    def test_disposable_run_removes_nested_windows_artifacts(self):
        with tempfile.TemporaryDirectory() as base:
            with runner.temporary_run_root(Path(base), long_paths=True) as root:
                artifact = root / "p" / ("a" * 70) / ("b" * 70) / ("c" * 55) / "asset.webp"
                self.assertGreater(len(str(artifact)), 260)
                os.makedirs("\\\\?\\" + str(artifact.parent))
                with open("\\\\?\\" + str(artifact), "wb") as output:
                    output.write(b"test")
            self.assertFalse(root.exists())
