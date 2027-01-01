"""H5 release separation-of-duties isolated runner dispatch, guard, and proof contracts."""
import json
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
import qa_samples
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


def _full_sod_proof():
    return {
        "case": "sod_and_non_browser_execute",
        "same_reviewer_queue_hidden": True,
        "same_reviewer_select_status": 403,
        "author_in_audience_status": 409,
        "author_in_audience_code": "INVALID_AUDIENCE",
        "duplicate_audience_status": 409,
        "independent_select_status": 200,
        "browser_origin_execute_status": 403,
        "browser_sec_fetch_execute_status": 403,
        "non_browser_execute_status": 200,
        "final_stage": "approved",
        "no_dirty_writes_on_rejects": True,
    }


def _junit_xml(names):
    suite = ElementTree.Element("testsuite", tests=str(len(names)))
    for name in names:
        ElementTree.SubElement(suite, "testcase", classname="tests.test_h5_release", name=name)
    return ElementTree.tostring(suite, encoding="unicode")


class H5ReleaseSodIsolation(unittest.TestCase):
    def test_scoped_supplemental_binding_only_matches_h5_release_sod(self):
        fid = "dev-h5-first-release-phone-lobby"
        target = {**path("submit-review-and-separation-of-duties"), "profile": "creator"}
        self.assertEqual(
            qa_paths.supplemental_case(fid, target, []),
            isolated_qa.H5_RELEASE_SOD,
        )
        self.assertIsNone(qa_paths.isolated_case(fid, target, []))
        for other in (
            "audience-phone-lobby-and-revocation",
            "developer-shortcut-delegate-and-all-dev-lobby",
        ):
            self.assertIsNone(qa_paths.supplemental_case(fid, {**path(other), "profile": "creator"}, []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", target, []))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow"):
            self.assertIsNone(qa_paths.supplemental_case(fid, target, [extra]))

    def test_worker_requires_explicit_h5_release_sod_capability_and_unblocks_wait_fixture(self):
        fid = "dev-h5-first-release-phone-lobby"
        target = {**path("submit-review-and-separation-of-duties"), "profile": "creator"}
        io = catalog([target], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{fid}/submit-review-and-separation-of-duties"],
            ["isolated_qa:h5-release-sod"],
        )

        io.agents[0]["instructions"] += "\n" + qa_paths.H5_RELEASE_SOD_MARKER
        first = dispatch(io)
        self.assertEqual(first["dispatched"], 1, first)
        item, = sessions(io)
        meta = item["metadata"]
        old_ticket = meta["mtw_ticket"]
        prior_claim = json.loads(meta["mtw_native_claim"])
        self.assertEqual(prior_claim.get("supplemental_case"), isolated_qa.H5_RELEASE_SOD)
        prior_claim.pop("isolated_case", None)
        prior_claim.pop("supplemental_case", None)
        meta["mtw_native_claim"] = json.dumps(prior_claim)
        meta["mtw_consumed"] = old_ticket
        meta["mtw_result"] = old_ticket + ":wait_fixture"
        meta["mtw_qa_retry"] = json.dumps(dict(
            ticket=old_ticket,
            reason="wait_fixture",
            count=1,
            retry_at=int(io.now().timestamp()) + 86400,
        ))
        item.update(status="todo", assignee_id=None)
        io.runs[item["id"]][0]["status"] = "completed"

        requeued = dispatch(io)
        self.assertEqual(requeued["dispatched"], 1, requeued)
        new_claim = json.loads(meta["mtw_native_claim"])
        self.assertNotEqual(new_claim["ticket"], old_ticket)
        self.assertNotIn("isolated_case", new_claim)
        self.assertEqual(new_claim.get("supplemental_case"), isolated_qa.H5_RELEASE_SOD)

    def test_runner_rejects_unpinned_remote_and_mixed_cases(self):
        case = isolated_qa.H5_RELEASE_SOD
        sha = "a" * 40
        for mode, pin, cases in (
            ("local", None, [case]),
            ("remote", sha, [case]),
            ("local", sha, [case, "billing"]),
        ):
            with patch.object(isolated_qa, "versions", return_value=dict(mode=mode, catalog_sha=sha, deployed_sha=sha)):
                with self.assertRaises(ValueError):
                    isolated_qa.execute(Path("."), cases, expected_sha=pin)

    def test_proof_validator_accepts_complete_proof_and_rejects_invalid_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            proof_path = Path(tmp) / "h5-release-sod-proof.ndjson"
            proof_path.write_text(json.dumps(_full_sod_proof()) + "\n", encoding="utf8")
            parsed = isolated_qa._validate_h5_release_sod_proof(proof_path)
            row = parsed["sod_and_non_browser_execute"]
            self.assertTrue(row["same_reviewer_queue_hidden"])
            self.assertEqual(row["same_reviewer_select_status"], 403)
            self.assertEqual(row["author_in_audience_code"], "INVALID_AUDIENCE")
            self.assertEqual(row["browser_origin_execute_status"], 403)
            self.assertEqual(row["browser_sec_fetch_execute_status"], 403)
            self.assertTrue(row["no_dirty_writes_on_rejects"])

            for field, bad_value in (
                ("same_reviewer_select_status", 200),
                ("same_reviewer_queue_hidden", False),
                ("browser_origin_execute_status", 200),
                ("no_dirty_writes_on_rejects", False),
            ):
                bad = _full_sod_proof()
                bad[field] = bad_value
                proof_path.write_text(json.dumps(bad) + "\n", encoding="utf8")
                with self.assertRaises(ValueError):
                    isolated_qa._validate_h5_release_sod_proof(proof_path)

    @qa_samples.with_samples
    def test_whole_file_includes_new_nodes_and_rejects_missing_duplicate_or_changed_evidence(self):
        for fault in (None, 'missing', 'duplicate', 'changed_collection', 'skipped', 'failed_collection'):
            with self.subTest(fault=fault):
                self._whole_file(fault)

    def _whole_file(self, fault):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            backend = src / "backend"
            (backend / "tests").mkdir(parents=True)
            captured = {}
            names = [*isolated_qa.H5_RELEASE_SOD_CASES,
                     'test_distribution_slot_and_catalog_conflict_isolation[]',
                     'test_distribution_slot_and_catalog_conflict_isolation[hosted:]',
                     'test_distribution_slot_and_catalog_conflict_isolation[h5:]',
                     'test_file_inbox_progress_is_chosen_at_review', 'test_future_regression']
            nodes = ['tests/' + ('test_mtw_h5_release_sod.py' if name.startswith('test_mtw')
                                 else 'test_h5_release.py') + '::' + name for name in names]

            def fake_run(args, cwd, env, timeout=240):
                captured["args"] = [str(a) for a in args]
                captured["cwd"] = Path(cwd)
                captured["env"] = dict(env)
                collecting = '--collect-only' in captured['args']
                selected = nodes[:-1] if fault == 'changed_collection' and not collecting else nodes
                Path(env['MTW_QA_COLLECTION']).write_text(json.dumps(selected), encoding='utf8')
                if collecting:
                    return CompletedProcess(args, 1 if fault == 'failed_collection' else 0, b'', None)
                report_idx = captured["args"].index("--junitxml") + 1
                executed = names[:-1] if fault == 'missing' else names + names[-1:] if fault == 'duplicate' else names
                report = _junit_xml(executed)
                if fault == 'skipped':
                    tree = ElementTree.fromstring(report)
                    ElementTree.SubElement(tree[-1], 'skipped')
                    report = ElementTree.tostring(tree, encoding='unicode')
                Path(captured["args"][report_idx]).write_text(
                    report,
                    encoding="utf8",
                )
                Path(env["MTW_H5_RELEASE_SOD_PROOF"]).write_text(
                    json.dumps(_full_sod_proof()) + "\n",
                    encoding="utf8",
                )
                return CompletedProcess(captured["args"], 0, b"31 passed\n", None)

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                if fault:
                    with self.assertRaises((ValueError, isolated_qa.BackendCheckError)):
                        isolated_qa.run_backend(isolated_qa.H5_RELEASE_SOD, backend, Path('python'), {})
                    return
                details = isolated_qa.run_backend(isolated_qa.H5_RELEASE_SOD, backend, Path("python"), {})

            self.assertTrue((backend / "tests/test_mtw_h5_release_sod.py").is_file())
            self.assertIn(str(Path(isolated_qa.HERE) / "isolated_guard.py"), captured["args"])
            self.assertIn(isolated_qa.ISOLATED_STDLIB_PLUGIN, captured["args"])
            self.assertEqual(captured["env"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
            self.assertEqual(captured["env"]["DATABASE_URL"], "sqlite:///:memory:")
            self.assertIn("tests/test_h5_release.py", captured["args"])
            self.assertIn('--h5-inbox-child', captured['args'])
            self.assertIn("tests/test_mtw_h5_release_sod.py", captured["args"])
            self.assertEqual(details["pytest"], len(names))
            self.assertEqual(details['collected'], details['executed'])
            self.assertIn('test_future_regression', details['cases'])
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "single_guarded_inbox_python")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertIn("sod_and_non_browser_execute", details["sod_proof"])

    def test_run_h5_release_sod_frontend_checks_required_titles_and_rejects_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frontend = root / "frontend"
            frontend.mkdir()
            titles = list(isolated_qa.H5_RELEASE_SOD_FRONTEND_TESTS) + [
                "uses the exact delegated edition, with optional play and a single decision for all DEV users",
            ]

            def fake_vitest(fe, env, files, report, *, timeout=240, test_name=None):
                self.assertEqual(files, ["tests/unit/authoring/h5-release.test.tsx"])
                report.write_text(json.dumps({
                    "success": True,
                    "numTotalTests": len(titles),
                    "numPassedTests": len(titles),
                    "numFailedTests": 0,
                    "testResults": [{
                        "name": str(fe / files[0]),
                        "status": "passed",
                        "assertionResults": [{"title": t, "status": "passed"} for t in titles],
                    }],
                }), encoding="utf8")
                return len(titles)

            with patch.object(isolated_qa, "run_vitest", side_effect=fake_vitest):
                out = isolated_qa.run_h5_release_sod_frontend(frontend, {})

            self.assertEqual(out["frontend_vitest"], len(titles))
            self.assertEqual(out["frontend_file"], "tests/unit/authoring/h5-release.test.tsx")
            self.assertEqual(out["queue_error_cases"], 4)
            self.assertEqual(out["required_frontend_cases"], len(isolated_qa.H5_RELEASE_SOD_FRONTEND_TESTS))

            missing_one = titles[:-2]

            def fake_vitest_missing(fe, env, files, report, *, timeout=240, test_name=None):
                report.write_text(json.dumps({
                    "success": True,
                    "numTotalTests": len(missing_one),
                    "numPassedTests": len(missing_one),
                    "numFailedTests": 0,
                    "testResults": [{
                        "name": str(fe / files[0]),
                        "status": "passed",
                        "assertionResults": [{"title": t, "status": "passed"} for t in missing_one],
                    }],
                }), encoding="utf8")
                return len(missing_one)

            with patch.object(isolated_qa, "run_vitest", side_effect=fake_vitest_missing):
                with self.assertRaises(isolated_qa.FrontendCheckError) as ctx:
                    isolated_qa.run_h5_release_sod_frontend(frontend, {})
            self.assertEqual(ctx.exception.diagnostics["reason"], "missing_required_h5_release_tests")
            self.assertEqual(ctx.exception.diagnostics["missing_required_cases"], 1)

    @with_handbook
    def test_instructions_and_guide_expose_marker_and_command(self):
        scope = {"repository": "github.com/raptoravis/dokiworlds", "branch": "dev"}
        common = instructions.doki_qa_instructions(scope, Path("/repo"), Path("/scripts"), full=False)
        full = instructions.doki_qa_instructions(scope, Path("/repo"), Path("/scripts"), full=True)
        self.assertIn(qa_paths.H5_RELEASE_SOD_MARKER, common.splitlines())
        self.assertIn("--case h5-release-sod --expected-sha DEPLOYED_SHA", full)
        self.assertEqual(
            instructions.doki_qa_instructions(dict(scope, branch="main"), Path("/repo"), Path("/scripts")),
            "",
        )

        item = {
            "creator_type": "agent",
            "identifier": "DOKI-734",
            "metadata": {"mtw_native_scope": "scope-1"},
            "description": (
                "MTW_QA_SESSION scope-1 nonce\n"
                + qa_paths.marker({**path("submit-review-and-separation-of-duties"), "profile": "creator"})
                + "- 功能 ID：`dev-h5-first-release-phone-lobby`\n"
            ),
        }
        claim = {"role": "qa", "qa_paths": 1, "supplemental_case": isolated_qa.H5_RELEASE_SOD}
        guide = instructions.doki_qa_guide(item, claim, "scope-1", Path("/repo"), Path("/scripts"))
        self.assertIn("--case h5-release-sod --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("collected=executed=pytest", guide)
        self.assertIn("coverage=whole_file", guide)
        self.assertIn("h5-release.test.tsx", guide)
        self.assertEqual(
            instructions.doki_qa_guide(item, {**claim, "supplemental_case": "other"}, "scope-1", Path("/repo"), Path("/scripts")),
            "",
        )


if __name__ == "__main__":
    unittest.main()
