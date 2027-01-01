from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions  # noqa: E402
import isolated_qa as runner  # noqa: E402
import qa_paths  # noqa: E402
from test_qa_paths import catalog, dispatch, path  # noqa: E402


CASE = qa_paths.MIGRATION_GUIDANCE
FEATURE = "backend-startup-migration-guidance"
SHA = "a" * 40


class MigrationGuidanceTests(unittest.TestCase):
    def test_exact_path_is_gated_with_and_without_project_manifest(self):
        focus = dict(path(CASE), profile="creator")
        self.assertEqual(qa_paths.supplemental_case(FEATURE, focus, [], {"supplemental": {}}), CASE)
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, focus, ["admin"]))
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, dict(focus, profile="gameplay"), []))
        self.assertIsNone(qa_paths.supplemental_case("other", focus, []))
        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += (
            "\n" + qa_paths.FIXED_MARKER + "\n" + qa_paths.ISOLATED_MARKER
            + "\n" + qa_paths.MATRIX_DEPS_MARKER
        )
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.MIGRATION_GUIDANCE_MARKER
        self.assertGreater(dispatch(io)["dispatched"], 0)

    def test_guide_binds_runner_to_the_qa_claim_and_preserves_page_check(self):
        item = {
            "creator_type": "agent",
            "metadata": {"mtw_native_scope": "scope1"},
            "description": (
                "MTW_QA_SESSION scope1 s1\n"
                'MTW_QA_PATH {"id":"remote-migration-guidance","profile":"creator","requires":[]}\n'
                "- 功能 ID：`backend-startup-migration-guidance`\n"
                "**实测路径**：启动、迁移与端口用例\n## 通过条件\n"
            ),
        }
        claim = {"role": "qa", "qa_paths": 1, "supplemental_case": CASE}
        binding = dict(supplemental={}, prerequisites={}, routing={}, dispatch={}, handbook=("", {}))
        with patch.object(qa_paths, "worker_binding", return_value=binding):
            guide = instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts"))
        self.assertIn("--case remote-migration-guidance --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("页面", guide)
        claim["supplemental_case"] = "dev-qa-env-gate"
        with patch.object(qa_paths, "worker_binding", return_value=binding):
            self.assertEqual(instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts")), "")

    def test_runner_requires_single_pinned_managed_local_snapshot(self):
        repo = Path("/repo")
        for cases, expected in (([CASE], None), ([CASE, "billing"], SHA)):
            with patch.object(runner, "versions") as versions:
                with self.assertRaises(ValueError):
                    runner.execute(repo, cases, expected_sha=expected)
                versions.assert_not_called()
        for version in (
            {"mode": "remote", "deployed_sha": SHA, "catalog_sha": SHA},
            {"mode": "local", "deployed_sha": "b" * 40, "catalog_sha": SHA},
            {"mode": "local", "deployed_sha": SHA, "catalog_sha": "b" * 40},
        ):
            with patch.object(runner, "versions", return_value=version), patch.object(runner, "_execute") as execute:
                with self.assertRaises(ValueError):
                    runner.execute(repo, [CASE], expected_sha=SHA)
                execute.assert_not_called()
        version = {"mode": "local", "deployed_sha": SHA, "catalog_sha": SHA}
        with patch.object(runner, "versions", return_value=version), patch.object(runner, "_execute") as execute:
            runner.execute(repo, [CASE], expected_sha=SHA)
            execute.assert_called_once_with(repo, [CASE], before=version, expected_sha=SHA)

    def test_backend_requires_evidence_from_all_ten_files_and_rejects_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "backend"
            backend.mkdir()
            files = ["tests/" + name for name in runner.MIGRATION_GUIDANCE_FILES]
            self.assertEqual(len(files), 10)
            report = backend.parent / "migration-guidance.xml"
            with patch.object(runner, "run", return_value=subprocess.CompletedProcess([], 0, b"")) as run:
                def write_xml(selected, skipped=""):
                    tests = "".join(f'<testcase file="{name}" name="test_{idx}">{skipped}</testcase>'
                                    for idx, name in enumerate(selected))
                    report.write_text(f"<testsuite>{tests}</testsuite>", encoding="utf8")

                write_xml(files[:-1])
                with self.assertRaises(runner.BackendCheckError) as incomplete:
                    runner.run_migration_guidance_backend(backend, Path("python"), {})
                self.assertEqual(incomplete.exception.diagnostics["missing_files"], [files[-1]])
                write_xml(files, "<skipped />")
                with self.assertRaises(runner.BackendCheckError) as skipped:
                    runner.run_migration_guidance_backend(backend, Path("python"), {})
                self.assertEqual(skipped.exception.diagnostics["skipped_files"], sorted(files))
                write_xml(files)
                self.assertEqual(runner.run_migration_guidance_backend(backend, Path("python"), {})["pytest"], 10)
                self.assertEqual(run.call_args.args[0][-10:], files)

    def test_node_requires_both_named_passes_and_reports_partial_failure(self):
        titles = runner.MIGRATION_GUIDANCE_NODE_TESTS
        passed = f"ok 1 - {titles[0]}\nok 2 - {titles[1]}\r\n"
        skipped = f"ok 1 - {titles[0]}\nok 2 - {titles[1]} # SKIP\n"
        with patch.object(runner, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, skipped.encode())
            with self.assertRaises(runner.FrontendCheckError) as error:
                runner.run_migration_guidance_node(Path("/snapshot"), {})
            self.assertEqual(error.exception.diagnostics["passed_tests"], [titles[0]])
            run.return_value = subprocess.CompletedProcess([], 0, passed.encode())
            self.assertEqual(runner.run_migration_guidance_node(Path("/snapshot"), {})["node_tests"], list(titles))

    def test_failed_node_phase_preserves_backend_and_startup_evidence(self):
        row = {}
        src = Path("/sandbox/src")
        node_failure = runner.FrontendCheckError("kill-port failed", {"exit_code": 1})
        with patch.object(runner, "run_migration_guidance_backend", return_value={"pytest": 42}), \
                patch.object(runner, "run_migration_guidance_node", side_effect=node_failure), \
                patch.object(runner, "run_migration_guidance_startup", return_value={"health_status": 200}):
            runner.run_migration_guidance(src, src / "backend", Path("python"), {}, row)
        self.assertEqual(row["pytest"], 42)
        self.assertEqual(row["health_status"], 200)
        self.assertFalse(row["browser_verified"])
        self.assertFalse(row["passed"])
        self.assertEqual(row["kill-port_diagnostics"]["exit_code"], 1)
