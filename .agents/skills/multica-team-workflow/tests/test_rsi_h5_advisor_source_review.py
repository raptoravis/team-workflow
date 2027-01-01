"""H5 Advisor author-consultation-and-source-review isolated QA contracts."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions  # noqa: E402
import isolated_qa  # noqa: E402
import qa_paths  # noqa: E402
from test_qa_paths import catalog, dispatch, path  # noqa: E402


FEATURE = "dev-h5-advisor-source-and-playtest"
PATH_ID = "author-consultation-and-source-review"
CASE = isolated_qa.H5_ADVISOR_SOURCE_REVIEW


class H5AdvisorSourceReviewQATests(unittest.TestCase):
    def test_supplemental_routing_is_scoped_and_capability_gated(self):
        focus = dict(path(PATH_ID), profile="creator")
        self.assertEqual(qa_paths.supplemental_case(FEATURE, focus, []), CASE)
        self.assertIsNone(qa_paths.isolated_case(FEATURE, focus, []))
        self.assertIsNone(
            qa_paths.supplemental_case(FEATURE, dict(path("sandboxed-offline-playtest"), profile="creator"), [])
        )
        self.assertIsNone(qa_paths.supplemental_case("other-feature", focus, []))
        for extra in ("paid", "admin", "story_zh", "ops_write", "advanced_mode", "free_story"):
            self.assertIsNone(qa_paths.supplemental_case(FEATURE, focus, [extra]))

        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{FEATURE}/{PATH_ID}"],
            [f"isolated_qa:{CASE}"],
        )

        io.agents[0]["instructions"] += "\n" + qa_paths.H5_ADVISOR_SOURCE_REVIEW_MARKER
        dispatched = dispatch(io)
        self.assertEqual(dispatched["dispatched"], 1, dispatched)
        issue = next(i for i in io.issues.values() if FEATURE in (i.get("description") or ""))
        claim = json.loads(issue["metadata"]["mtw_native_claim"])
        self.assertEqual(claim.get("supplemental_case"), CASE)
        self.assertNotIn("isolated_case", claim)

    def test_wait_fixture_is_immediately_replaced_once_capability_is_present(self):
        focus = dict(path(PATH_ID), profile="creator")
        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += (
            "\n" + qa_paths.ISOLATED_MARKER
            + "\n" + qa_paths.FIXED_MARKER
            + "\n" + qa_paths.H5_ADVISOR_SOURCE_REVIEW_MARKER
        )
        first = dispatch(io)
        self.assertEqual(first["dispatched"], 1, first)
        issue = next(i for i in io.issues.values() if FEATURE in (i.get("description") or ""))
        ticket = issue["metadata"]["mtw_ticket"]
        claim = json.loads(issue["metadata"]["mtw_native_claim"])
        claim.pop("supplemental_case", None)
        issue["status"] = "todo"
        issue["assignee_id"] = None
        issue["metadata"]["mtw_native_claim"] = json.dumps(claim)
        issue["metadata"]["mtw_consumed"] = ticket
        issue["metadata"]["mtw_result"] = f"{ticket}:wait_fixture"
        issue["metadata"]["mtw_qa_retry"] = json.dumps({
            "reason": "wait_fixture",
            "ticket": ticket,
            "count": 1,
            "fixture_count": 1,
            "since": int(io.now().timestamp()) - 60,
            "reason_since": int(io.now().timestamp()) - 60,
            "retry_at": int(io.now().timestamp()) + 1800,
        })
        io.runs[issue["id"]][0]["status"] = "completed"

        second = dispatch(io)
        self.assertEqual(second["dispatched"], 1, second)
        updated_claim = json.loads(issue["metadata"]["mtw_native_claim"])
        self.assertNotEqual(updated_claim["ticket"], ticket)
        self.assertEqual(updated_claim.get("supplemental_case"), CASE)

    @with_handbook
    def test_instructions_and_guide_expose_marker_and_scoped_command(self):
        scope = {"repository": qa_paths.DOKI[0], "branch": qa_paths.DOKI[1]}
        text = instructions.doki_qa_instructions(scope, Path("/repo"), Path("/scripts"))
        self.assertIn(qa_paths.H5_ADVISOR_SOURCE_REVIEW_MARKER, text.splitlines())
        self.assertIn("--case h5-advisor-source-review --expected-sha DEPLOYED_SHA", text)
        self.assertIn("pytest=8", text)
        self.assertIn("frontend_vitest=6", text)

        item = {
            "identifier": "DOKI-727",
            "creator_type": "agent",
            "metadata": {"mtw_native_scope": "scope1"},
            "description": (
                "MTW_QA_SESSION scope1 s1\n"
                f'MTW_QA_PATH {{"id":"{PATH_ID}","profile":"creator","requires":[]}}\n'
                f"- 功能 ID：`{FEATURE}`\n"
                "**实测路径**：运行 backend/tests/test_h5_advisor.py 与 frontend/tests/unit/authoring/H5Advisor.test.tsx\n"
                "## 通过条件\n"
            ),
        }
        claim = {"role": "qa", "qa_paths": 1, "supplemental_case": CASE}
        guide = instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts"))
        self.assertIn("--case h5-advisor-source-review --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("backend/tests/test_h5_advisor.py", guide)
        self.assertIn("frontend/tests/unit/authoring/H5Advisor.test.tsx", guide)

    def test_runner_rejects_unpinned_remote_and_mixed_cases(self):
        sha = "a" * 40
        for mode, pin, cases in (
            ("local", None, [CASE]),
            ("remote", sha, [CASE]),
            ("local", sha, [CASE, "billing"]),
        ):
            with patch.object(isolated_qa, "versions", return_value=dict(mode=mode, catalog_sha=sha, deployed_sha=sha)):
                with self.assertRaises(ValueError):
                    isolated_qa.execute(Path("."), cases, expected_sha=pin)

    def test_backend_runner_selects_exact_eight_cases_under_isolated_guard(self):
        self.assertEqual(len(isolated_qa.H5_ADVISOR_SOURCE_REVIEW_CASES), 8)
        self.assertEqual(
            isolated_qa.PYTEST[CASE],
            ["test_h5_advisor.py::" + name for name in isolated_qa.H5_ADVISOR_SOURCE_REVIEW_CASES],
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            backend = root / "src" / "backend"
            (backend / "tests").mkdir(parents=True)
            captured = {}

            def fake_run(args, cwd, env, timeout=240, **kwargs):
                captured["args"] = args
                captured["env"] = env
                report = Path(args[args.index("--junitxml") + 1])
                cases = "".join(
                    f'<testcase classname="test_h5_advisor" name="{name}"/>'
                    for name in isolated_qa.H5_ADVISOR_SOURCE_REVIEW_CASES
                )
                report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf8")
                return Mock(returncode=0, stdout=b"8 passed\n")

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(CASE, backend, Path("python"), {})

            self.assertIn("-I", captured["args"])
            self.assertIn(isolated_qa.HERE / "isolated_guard.py", captured["args"])
            self.assertEqual(captured["env"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
            self.assertEqual(details["pytest"], 8)
            self.assertEqual(details["cases"], list(isolated_qa.H5_ADVISOR_SOURCE_REVIEW_CASES))
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertTrue(details["supplemental_only"])
            self.assertFalse(details["live_model_verified"])

    def test_frontend_runner_validates_exact_six_targeted_vitest_cases(self):
        self.assertEqual(len(isolated_qa.H5_ADVISOR_FRONTEND_TESTS), 6)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            frontend = root / "frontend"
            frontend.mkdir()
            captured = {}

            def fake_vitest(args, cwd, env, timeout=240, **kwargs):
                captured["args"] = args
                out_path = Path(args[args.index("--outputFile") + 1])
                out_path.write_text(json.dumps({
                    "success": True,
                    "numTotalTests": 8,
                    "numPassedTests": 6,
                    "numFailedTests": 0,
                    "testResults": [{
                        "name": str(frontend / "tests/unit/authoring/H5Advisor.test.tsx"),
                        "status": "passed",
                        "assertionResults": [
                            *({"title": title, "status": "passed"} for title in isolated_qa.H5_ADVISOR_FRONTEND_TESTS),
                            {"title": "requires run permission, reviews real steps, and keeps code-only requests independent", "status": "pending"},
                            {"title": "keeps a pending playtest on its original work and revision across both polls", "status": "pending"},
                        ],
                    }],
                }), encoding="utf8")
                return Mock(returncode=0, stdout=b"")

            with patch.object(isolated_qa, "run", side_effect=fake_vitest):
                out = isolated_qa.run_h5_advisor_source_review_frontend(frontend, {})

            self.assertIn("-t", captured["args"])
            self.assertEqual(out["frontend_vitest"], 6)
            self.assertEqual(out["frontend_cases"], list(isolated_qa.H5_ADVISOR_FRONTEND_TESTS))
            self.assertEqual(out["frontend_file"], "tests/unit/authoring/H5Advisor.test.tsx")

            # Reject if a playtest case slipped in instead of one of the 6 expected titles.
            def fake_wrong(args, cwd, env, timeout=240, **kwargs):
                out_path = Path(args[args.index("--outputFile") + 1])
                wrong_titles = [*isolated_qa.H5_ADVISOR_FRONTEND_TESTS[:-1], "unexpected test"]
                out_path.write_text(json.dumps({
                    "success": True,
                    "numTotalTests": 8,
                    "numPassedTests": 6,
                    "numFailedTests": 0,
                    "testResults": [{
                        "name": str(frontend / "tests/unit/authoring/H5Advisor.test.tsx"),
                        "status": "passed",
                        "assertionResults": [
                            {"title": title, "status": "passed"} for title in wrong_titles
                        ],
                    }],
                }), encoding="utf8")
                return Mock(returncode=0, stdout=b"")

            with patch.object(isolated_qa, "run", side_effect=fake_wrong):
                with self.assertRaises(isolated_qa.FrontendCheckError) as ctx:
                    isolated_qa.run_h5_advisor_source_review_frontend(frontend, {})
                self.assertEqual(ctx.exception.diagnostics["reason"], "wrong_targeted_test")


if __name__ == "__main__":
    unittest.main()
