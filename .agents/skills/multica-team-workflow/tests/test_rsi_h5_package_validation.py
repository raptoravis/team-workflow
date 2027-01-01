
"""Regression coverage for the pinned CLI private H5 package path."""
import json
from contextlib import nullcontext
import os
from pathlib import Path
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
from test_qa_paths import catalog, dispatch, path, sessions

import instructions
import isolated_qa as runner
import qa_paths


FEATURE = "doki-cli-private-h5-preview"
PATH = dict(path("package-validation"), profile="creator")
CASE = qa_paths.H5_PACKAGE_VALIDATION
SHA = "a" * 40
BINDING = dict(guides={}, isolated={}, supplemental={}, prerequisites={}, digest="b" * 64, handbook=("", {}))
VERSION = dict(mode="local", catalog_sha=SHA, deployed_sha=SHA)


class H5PackageValidationTests(unittest.TestCase):
    def test_only_pinned_creator_package_path_selects_runner(self):
        for feature, target, requirements, binding in (
            ("other-feature", PATH, [], BINDING),
            (FEATURE, dict(PATH, id="preview"), [], BINDING),
            (FEATURE, dict(PATH, profile="guest"), [], BINDING),
            (FEATURE, dict(PATH, requires=["paid"]), [], BINDING),
            (FEATURE, PATH, ["paid"], BINDING),
            (FEATURE, PATH, [], None),
        ):
            self.assertIsNone(qa_paths.supplemental_case(feature, target, requirements, binding))

    def test_worker_requires_capability_and_receives_scoped_guide(self):
        io = catalog([PATH], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + qa_paths.FIXED_MARKER + "\n" + qa_paths.ISOLATED_MARKER
        with patch.object(qa_paths, "case_rules", return_value=BINDING):
            blocked = dispatch(io)
            self.assertEqual(blocked["dispatched"], 0)
            self.assertEqual(blocked["qa_gaps"][FEATURE + "/" + PATH["id"]], ["isolated_qa:" + CASE])
            io.agents[0]["instructions"] += "\n" + qa_paths.H5_PACKAGE_VALIDATION_MARKER
            self.assertEqual(dispatch(io)["dispatched"], 1)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["supplemental_case"], CASE)
        with patch.object(qa_paths, "worker_binding", return_value=BINDING):
            guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
            self.assertIn("--case h5-package-validation --expected-sha DEPLOYED_SHA", guide)
            self.assertIn("--package-preview", guide)
            self.assertIn("browser_verified", guide)
            self.assertIn("非预期 4xx/5xx", guide)
            self.assertEqual(instructions.doki_qa_guide(
                item, dict(claim, supplemental_case="private-playtest"), io.scope, Path("/repo"), Path("/scripts")
            ), "")

    def test_rejects_unpinned_mixed_remote_and_mismatched_snapshots(self):
        for cases, expected, version in (
            ([CASE], None, VERSION),
            ([CASE], SHA[:7], VERSION),
            ([CASE, "billing"], SHA, VERSION),
            ([CASE], SHA, dict(VERSION, mode="remote")),
            ([CASE], SHA, dict(VERSION, mode="project")),
            ([CASE], SHA, dict(VERSION, catalog_sha="c" * 40)),
            ([CASE], SHA, dict(VERSION, deployed_sha="c" * 40)),
        ):
            with self.subTest(cases=cases, expected=expected, mode=version["mode"]), \
                    patch.object(runner, "versions", return_value=version), \
                    patch.object(runner, "extract_paths") as extract:
                with self.assertRaises(ValueError):
                    runner.execute(Path("."), cases, expected_sha=expected)
                extract.assert_not_called()

    def test_http_receipt_rejects_missing_limits_phantom_writes_and_extra_fields(self):
        good = dict(upload_status=[200, 422, 422, 200], work_counts=[0, 1, 1, 1, 2],
                    stored_bytes_verified=True, rejection="INVALID_UPLOAD")
        self.assertEqual(runner.validate_package_http(good), good)
        for change in (dict(upload_status=[200, 422, 200]), dict(upload_status=[200, 422, 403, 200]),
                       dict(work_counts=[0, 1, 1, 2, 3]), dict(work_counts=[0, 1, 1, 1, 1]),
                       dict(work_counts=[False, 1, 1, 1, 2]), dict(rejection="AUTH_FAILED"),
                       dict(stored_bytes_verified=False), dict(stored_bytes_verified=1), dict(raw="private")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                runner.validate_package_http({**good, **change})

    def test_preview_needs_same_sha_and_real_browser_success(self):
        with self.assertRaises(ValueError):
            runner.run_h5_package_preview(Path("."), [CASE, "billing"], SHA)
        for fails, drift in ((True, False), (False, True), (False, False)):
            row = dict(candidate_checks=2, passed=True, browser_verified=False, http_verified=False)
            layer = dict(version=VERSION, passed=True, eligible_for_acceptance=False, cases={CASE: row})
            with (
                self.subTest(fails=fails, drift=drift),
                patch.object(runner, "run_h5_package_validation", return_value=layer),
                patch.object(runner, "extract"),
                patch.object(runner, "prepare_matrix_python", return_value=Path("fixed-python")),
                patch.object(runner, "test_dependencies", return_value=nullcontext((None, Path(".")))),
                patch.object(runner, "dependencies", return_value=nullcontext()),
                patch.object(runner, "versions", return_value=({**VERSION, "deployed_sha": "b"*40} if drift else VERSION)),
                patch.object(runner, "run_paired_grants_browser", return_value={"browser": {}, "http": {}},
                             side_effect=runner.FrontendCheckError("failed", {"phase": "render"}) if fails else None) as run,
            ):
                if drift:
                    with self.assertRaises(ValueError):
                        runner.run_h5_package_preview(Path("."), [CASE], SHA)
                    continue
                result = runner.run_h5_package_preview(Path("."), [CASE], SHA)
                self.assertTrue(run.call_args.kwargs["package_preview"])
                self.assertEqual(run.call_args.args[-1], SHA)
                self.assertEqual(result["passed"], not fails)
                self.assertFalse(result["eligible_for_acceptance"])
                self.assertEqual(row["browser_verified"], not fails)
                self.assertEqual(row["http_verified"], not fails)
                self.assertEqual(row["candidate_checks"], 2)
                if fails:
                    self.assertEqual(row["frontend_diagnostics"], {"phase": "render"})

    def test_receipt_requires_complete_success_and_stable_version(self):
        evidence = dict(candidate_checks=2, input_bytes_verified=True, reject_status=422,
                        list_unchanged_after_rejection=True, recovery_verified=True, http_verified=False,
                        browser_verified=False, windows_test_lock_shim=os.name == "nt",
                        native_posix_lock_verified=os.name != "nt")
        for exit_code, overrides, after, valid in (
            (0, {}, VERSION, True),
            (1, {}, VERSION, False),
            (0, {"candidate_checks": 1}, VERSION, False),
            (0, {"recovery_verified": False}, VERSION, False),
            (0, {"http_verified": True}, VERSION, False),
            (0, {"native_posix_lock_verified": os.name == "nt"}, VERSION, False),
            (0, {}, dict(VERSION, deployed_sha="c" * 40), False),
        ):
            output = json.dumps(dict(evidence, **overrides))
            with self.subTest(exit_code=exit_code, overrides=overrides, after=after), \
                    patch.object(runner, "versions", side_effect=[VERSION, after]), \
                    patch.object(runner, "extraction_layout", return_value=(runner.qa_project.LEGACY, [])), \
                    patch.object(runner, "extract_paths") as extract, \
                    patch.object(runner, "run", return_value=CompletedProcess([], exit_code, output.encode())) as child:
                if valid:
                    report = runner.execute(Path("."), [CASE], expected_sha=SHA)
                    self.assertTrue(report["passed"])
                    self.assertFalse(report["eligible_for_acceptance"])
                    self.assertFalse(report["cases"][CASE]["http_verified"])
                    self.assertFalse(report["cases"][CASE]["browser_verified"])
                else:
                    with self.assertRaises(ValueError):
                        runner.execute(Path("."), [CASE], expected_sha=SHA)
                self.assertEqual(extract.call_args.args[2], SHA)
                self.assertIn("frontend/internal-worlds/test_h5.py", extract.call_args.args[3])
                self.assertIn("--check-h5-package-snapshot", child.call_args.args[0])
