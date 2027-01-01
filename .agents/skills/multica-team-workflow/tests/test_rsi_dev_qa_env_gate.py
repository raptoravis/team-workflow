import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions  # noqa: E402
import isolated_qa  # noqa: E402
import qa_paths  # noqa: E402
from test_qa_paths import catalog, dispatch, path  # noqa: E402


FEATURE = "dev-qa-synthetic-identities"
PATH_ID = "env-gate-and-batch-prepare"
CASE = isolated_qa.DEV_QA_ENV_GATE


class DevQaEnvGateQATests(unittest.TestCase):
    def test_supplemental_routing_is_scoped_and_upgrade_gated(self):
        focus = dict(path(PATH_ID), profile="creator")
        self.assertEqual(qa_paths.supplemental_case(FEATURE, focus, []), CASE)
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, dict(path("paired-session-and-h5-grants"), profile="creator"), []))
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, dict(path("preview-and-directional-retirement"), profile="creator"), []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", focus, []))
        for extra in ("paid", "admin", "story_zh", "ops_write", "advanced_mode"):
            self.assertIsNone(qa_paths.supplemental_case(FEATURE, focus, [extra]))

        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.DEV_QA_ENV_GATE_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.MATRIX_DEPS_MARKER
        self.assertGreater(dispatch(io)["dispatched"], 0)

    def test_wait_fixture_is_immediately_replaced_once_dev_qa_env_gate_is_supported(self):
        focus = dict(path(PATH_ID), profile="creator")
        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += (
            "\n" + qa_paths.ISOLATED_MARKER
            + "\n" + qa_paths.FIXED_MARKER
            + "\n" + qa_paths.DEV_QA_ENV_GATE_MARKER
            + "\n" + qa_paths.MATRIX_DEPS_MARKER
        )
        first = dispatch(io)
        self.assertGreater(first["dispatched"], 0)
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
        self.assertEqual(second["dispatched"], 1)
        updated_claim = json.loads(issue["metadata"]["mtw_native_claim"])
        self.assertEqual(updated_claim.get("supplemental_case"), CASE)

    @with_handbook
    def test_doki_instructions_and_guide_advertise_marker_and_case_entry(self):
        scope = {"repository": qa_paths.DOKI[0], "branch": qa_paths.DOKI[1]}
        text = instructions.doki_qa_instructions(scope, Path("/repo"), Path("/scripts"))
        self.assertIn(qa_paths.DEV_QA_ENV_GATE_MARKER, text)
        self.assertIn("--case dev-qa-env-gate --expected-sha DEPLOYED_SHA", text)

        item = {
            "identifier": "DOKI-741",
            "creator_type": "agent",
            "metadata": {"mtw_native_scope": "scope1"},
            "description": (
                "MTW_QA_SESSION scope1 s1\n"
                'MTW_QA_PATH {"id":"env-gate-and-batch-prepare","profile":"creator","requires":[]}\n'
                "- 功能 ID：`dev-qa-synthetic-identities`\n"
                "**实测路径**：在隔离夹具运行 backend/tests/test_dev_qa.py 的四例\n## 通过条件\n"
            ),
        }
        claim = {"role": "qa", "qa_paths": 1, "supplemental_case": CASE}
        guide = instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts"))
        self.assertIn("--case dev-qa-env-gate --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("pytest=4", guide)
        self.assertIn("frontend_started=false", guide)

    def test_isolated_runner_configuration_and_execution_guards(self):
        self.assertIn(CASE, isolated_qa.BACKEND_ONLY_MATRICES)
        self.assertEqual(len(isolated_qa.FIXED_CASES[CASE]), 4)
        self.assertEqual(
            isolated_qa.PYTEST[CASE],
            [
                "test_dev_qa.py::test_retry_conflicts_and_no_registration",
                "test_dev_qa.py::test_isolation",
                "test_dev_qa.py::test_per_group_and_per_action_rbac_no_bypass_and_legacy_env_ignored",
                "test_dev_qa.py::test_audit_empty_lookup_and_distinct_outcomes_without_secrets",
            ],
        )
        self.assertNotIn(CASE, isolated_qa.VITEST)

        sha = "9e6fce8f9d73ead98c92bb61ed4819137c3f6475"
        with mock.patch.object(
            isolated_qa, "versions", return_value={"mode": "local", "catalog_sha": sha, "deployed_sha": sha}
        ):
            with self.assertRaises(ValueError):
                isolated_qa.execute(Path("."), [CASE], expected_sha=None)
            with self.assertRaises(ValueError):
                isolated_qa.execute(Path("."), [CASE, "billing"], expected_sha=sha)
        with mock.patch.object(
            isolated_qa, "versions", return_value={"mode": "remote", "catalog_sha": sha, "deployed_sha": sha}
        ):
            with self.assertRaises(ValueError):
                isolated_qa.execute(Path("."), [CASE], expected_sha=sha)

    def test_run_backend_runs_exact_four_cases_under_isolated_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "run"
            backend = root / "src" / "backend"
            (backend / "tests").mkdir(parents=True)
            captured = {}

            def fake_run(args, cwd, env, timeout=240, **kwargs):
                captured["args"] = [str(a) for a in args]
                captured["env"] = env
                report = Path(args[args.index("--junitxml") + 1])
                cases = "".join(
                    f'<testcase classname="tests.test_dev_qa" name="{name}"/>'
                    for name in isolated_qa.DEV_QA_ENV_GATE_CASES
                )
                report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf8")
                return mock.Mock(returncode=0, stdout=b"4 passed\n")

            with mock.patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(CASE, backend, Path("python"), {})

            self.assertEqual(details["pytest"], 4)
            self.assertEqual(sorted(details["cases"]), sorted(isolated_qa.DEV_QA_ENV_GATE_CASES))
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertTrue(details["supplemental_only"])
            self.assertFalse(details["browser_verified"])
            self.assertIn("-I", captured["args"])
            self.assertIn(isolated_qa.ISOLATED_STDLIB_PLUGIN, captured["args"])
            self.assertIn("--basetemp", captured["args"])
            for node in isolated_qa.PYTEST[CASE]:
                self.assertIn("tests/" + node, captured["args"])

            # Incomplete test report (missing one of the four cases) must be rejected.
            def incomplete_run(args, cwd, env, timeout=240, **kwargs):
                report = Path(args[args.index("--junitxml") + 1])
                cases = "".join(
                    f'<testcase classname="tests.test_dev_qa" name="{name}"/>'
                    for name in isolated_qa.DEV_QA_ENV_GATE_CASES[:3]
                )
                report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf8")
                return mock.Mock(returncode=0, stdout=b"3 passed\n")

            with mock.patch.object(isolated_qa, "run", side_effect=incomplete_run):
                with self.assertRaises(ValueError):
                    isolated_qa.run_backend(CASE, backend, Path("python"), {})


if __name__ == "__main__":
    unittest.main()
