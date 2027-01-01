"""Regression coverage for the pinned H5 Advisor offline playtest route."""
import base64
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: F401,E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
from guide_samples import with_handbook
import isolated_qa
import qa_paths
from test_qa_paths import catalog, dispatch, path

FEATURE = "dev-h5-advisor-source-and-playtest"
PATH = "sandboxed-offline-playtest"
CASE = isolated_qa.H5_ADVISOR_OFFLINE_PLAYTEST


def legacy_manifest():
    isolated = [
        dict(feature=feature, paths=list(ids), runner=runner, requires=sorted(allowed))
        for feature, (runner, ids, allowed) in qa_paths._ISOLATED.items()
    ]
    isolated += [
        dict(feature="v3-post-action-npc-reaction-english-opening", paths=["interaction-consent"],
             runner="interaction-consent", requires=["story_zh"]),
        dict(feature=qa_paths._TRIAL, paths=["legacy-sqlite-migration"],
             runner="legacy-sqlite-migration", requires=[]),
    ]
    supplemental = [
        dict(feature=feature, paths=[pid], runner=runner, requires=sorted(allowed))
        for (feature, pid), (runner, allowed) in qa_paths._SUPPLEMENTAL.items()
    ]
    prerequisites = [
        dict(feature=feature, path=pid, requires=sorted(requires))
        for (feature, pid), requires in qa_paths._REQUIRED.items()
    ]
    return dict(format="mtw-qa-cases-v1", isolated=isolated,
                supplemental=supplemental, prerequisites=prerequisites)


class H5AdvisorOfflinePlaytestTests(unittest.TestCase):
    def test_deployed_manifest_routes_only_the_creator_offline_path(self):
        binding = qa_paths.case_bindings(legacy_manifest())
        target = dict(path(PATH), profile="creator")
        self.assertEqual(qa_paths.supplemental_case(FEATURE, target, [], binding), CASE)
        self.assertIsNone(qa_paths.isolated_case(FEATURE, target, [], binding))
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, target, ["paid"], binding))
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, path(PATH), [], binding))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", target, [], binding))
        review = dict(target, id="author-consultation-and-source-review")
        self.assertEqual(qa_paths.supplemental_case(FEATURE, review, [], binding), "h5-advisor-source-review")

    @with_handbook
    def test_dispatch_requires_playtest_marker(self):
        io = catalog([dict(path(PATH), profile="creator")], version=2, fid=FEATURE)
        index_path = "contents/.mtw/features/index.json"
        index = json.loads(base64.b64decode(io.gh_responses[index_path]["content"]))
        index["qa_cases"] = ".mtw/qa/cases.json"
        for filename, document in ((index_path, index), ("contents/.mtw/qa/cases.json", legacy_manifest())):
            io.gh_responses[filename] = dict(type="file", content=base64.b64encode(json.dumps(document).encode()).decode())
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        report = dispatch(io)
        self.assertEqual(report["qa_gaps"][f"{FEATURE}/{PATH}"], [f"isolated_qa:{CASE}"])
        io.agents[0]["instructions"] += "\n" + qa_paths.H5_ADVISOR_OFFLINE_PLAYTEST_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 1)
        item = next(i for i in io.issues.values() if "MTW_QA_PATH" in (i.get("description") or ""))
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["supplemental_case"], CASE)
        with patch.object(qa_paths, 'worker_binding', return_value=qa_paths.case_bindings(legacy_manifest())):
            guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
        self.assertIn(f"--case {CASE} --expected-sha DEPLOYED_SHA", guide)

    def test_rejects_unpinned_remote_wrong_sha_and_mixed_invocations(self):
        sha = "a" * 40
        for mode, pin, cases in (
            ("local", None, [CASE]), ("remote", sha, [CASE]),
            ("local", "b" * 40, [CASE]), ("local", sha, [CASE, "billing"]),
        ):
            with self.subTest(mode=mode, pin=pin, cases=cases):
                with patch.object(isolated_qa, "versions", return_value=dict(mode=mode, deployed_sha=sha)):
                    with self.assertRaises(ValueError):
                        isolated_qa.execute(Path("."), cases, expected_sha=pin)

    def test_playtest_paths_are_bounded_by_the_pinned_project_plan(self):
        inputs = dict(vitest=["tests/unit/Advisor.test.tsx"], chromium="tests/offline.test.mjs", timeout=90)
        self.assertEqual(isolated_qa.advisor_inputs(dict(offline_playtest=inputs)), inputs)
        for change in (dict(chromium="../untrusted.test.mjs"), dict(timeout=181), dict(vitest=["--help"])):
            with self.assertRaises(ValueError):
                isolated_qa.advisor_inputs(dict(offline_playtest=dict(inputs, **change)))

    def test_chromium_requires_all_six_cases_and_redacts_diagnostics(self):
        titles = isolated_qa.H5_ADVISOR_CHROMIUM_CASES
        tap = "\n".join(f"ok {i} - {name}" for i, name in enumerate(titles, 1)).encode()
        with patch.object(isolated_qa, "run", return_value=Mock(returncode=0, stdout=tap)) as runner:
            result = isolated_qa.run_h5_advisor_offline_chromium(Path("frontend"), {"CI": "1"})
        self.assertEqual(result["chromium_tests"], 6)
        self.assertTrue(result["chromium_fault_injection_verified"])
        self.assertEqual(runner.call_args.args[0][-1], "internal-worlds/advisor-play.test.mjs")

        for returncode, output in (
            (0, tap.rsplit(b"\n", 1)[0]), (0, tap + b" # SKIP Chromium unavailable"),
            (1, tap + b"\n# simulator-only detail"),
        ):
            with patch.object(isolated_qa, "run", return_value=Mock(returncode=returncode, stdout=output)):
                with self.assertRaises(isolated_qa.FrontendCheckError) as error:
                    isolated_qa.run_h5_advisor_offline_chromium(Path("frontend"), {})
            self.assertNotIn("simulator-only detail", repr(error.exception.diagnostics))

        missing_binary = Mock(returncode=1, stdout=b"Executable doesn't exist at C:/private/cache")
        with patch.object(isolated_qa, "run", return_value=missing_binary):
            with self.assertRaises(isolated_qa.FrontendCheckError) as error:
                isolated_qa.run_h5_advisor_offline_chromium(Path("frontend"), {})
        self.assertEqual(error.exception.diagnostics["reason"], "managed_chromium_missing")
        self.assertNotIn("C:/private/cache", repr(error.exception.diagnostics))
