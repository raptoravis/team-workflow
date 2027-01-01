from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions  # noqa: E402
import isolated_qa as runner  # noqa: E402
import qa_paths  # noqa: E402
from test_qa_paths import catalog, dispatch, path  # noqa: E402


CASE = qa_paths.PACK_SEED_MIGRATION
FEATURE = "backend-startup-migration-guidance"
SHA = "a" * 40
TEST = "test_0005_reads_only_seed_candidates_and_matches_exact_ids"
NAMES = [f"{TEST}[greystone]", f"{TEST}[GREYSTONE]"]


class PackSeedMigrationTests(unittest.TestCase):
    def test_scoped_dispatch_waits_for_runner_and_private_backend(self):
        focus = dict(path(CASE), profile="creator")
        binding = {"supplemental": {}}
        self.assertEqual(qa_paths.supplemental_case(FEATURE, focus, [], binding), CASE)
        for fid, target, requirements in (
            ("other-feature", focus, []),
            (FEATURE, dict(focus, profile="guest"), []),
            (FEATURE, dict(focus, requires=["admin"]), []),
            (FEATURE, focus, ["admin"]),
        ):
            self.assertIsNone(qa_paths.supplemental_case(fid, target, requirements, binding))
        remote = dict(focus, id=qa_paths.MIGRATION_GUIDANCE)
        self.assertEqual(qa_paths.supplemental_case(FEATURE, remote, [], binding), qa_paths.MIGRATION_GUIDANCE)

        for missing in (qa_paths.PACK_SEED_MIGRATION_MARKER, qa_paths.MATRIX_DEPS_MARKER, None):
            with self.subTest(missing=missing):
                io = catalog([focus], version=2, fid=FEATURE)
                markers = (qa_paths.FIXED_MARKER, qa_paths.ISOLATED_MARKER,
                           qa_paths.PACK_SEED_MIGRATION_MARKER, qa_paths.MATRIX_DEPS_MARKER)
                io.agents[0]["instructions"] += "\n" + "\n".join(m for m in markers if m != missing)
                self.assertEqual(bool(dispatch(io)["dispatched"]), missing is None)

    def test_guide_requires_matching_supplemental_claim(self):
        item = {
            "creator_type": "agent",
            "metadata": {"mtw_native_scope": "scope1"},
            "description": (
                "MTW_QA_SESSION scope1 s1\n"
                'MTW_QA_PATH {"id":"pack-seed-migration","profile":"creator","requires":[]}\n'
                "- 功能 ID：\x60backend-startup-migration-guidance\x60\n"
                "**实测路径**：迁移\n## 通过条件\n"
            ),
        }
        claim = {"role": "qa", "qa_paths": 1, "supplemental_case": CASE}
        binding = dict(supplemental={}, prerequisites={}, routing={}, dispatch={}, handbook=("", {}))
        with patch.object(qa_paths, "worker_binding", return_value=binding):
            guide = instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts"))
            claim["supplemental_case"] = qa_paths.MIGRATION_GUIDANCE
            self.assertEqual(instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts")), "")
        self.assertIn("--case pack-seed-migration --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("非预期 4xx/5xx", guide)

    def test_execute_rejects_mixed_and_unpinned_or_nonlocal_sources(self):
        repo = Path("/repo")
        good = {"mode": "local", "deployed_sha": SHA, "catalog_sha": SHA}
        with patch.object(runner, "versions", return_value=good) as versions, \
                patch.object(runner, "_execute") as execute:
            for cases, expected in (([CASE], None), ([CASE, "billing"], SHA), ([CASE], "a" * 7)):
                with self.assertRaises(ValueError):
                    runner.execute(repo, cases, expected_sha=expected)
            execute.assert_not_called()
            for overrides in (
                {"mode": "remote"}, {"mode": "project"}, {"catalog_sha": "b" * 40},
                {"deployed_sha": "b" * 40},
            ):
                versions.return_value = dict(good, **overrides)
                with self.assertRaises(ValueError):
                    runner.execute(repo, [CASE], expected_sha=SHA)
            execute.assert_not_called()
            versions.return_value = good
            runner.execute(repo, [CASE], expected_sha=SHA)
            execute.assert_called_once_with(repo, [CASE], before=good, expected_sha=SHA)

    def test_runner_requires_exact_passes_and_rejects_cleanup_errors(self):
        for names, outcome in ((NAMES, None), (NAMES[:1], ValueError),
                               ([NAMES[0], NAMES[0]], ValueError), (NAMES, "skipped"), (NAMES, "error")):
            with self.subTest(names=names, outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "src" / "backend"
                backend.mkdir(parents=True)
                root = ElementTree.Element("testsuite")
                for name in names:
                    ElementTree.SubElement(root, "testcase", name=name)
                if isinstance(outcome, str):
                    ElementTree.SubElement(root[-1], outcome)
                ElementTree.ElementTree(root).write(backend.parent / f"{CASE}.xml")

                suite = {"pytest": ["test_other.py"], "expected": ["test_other"]}
                with patch.object(runner, "run", return_value=subprocess.CompletedProcess([], 0, b"")) as run:
                    if outcome is None:
                        result = runner.run_backend(CASE, backend, Path("python"), {}, suite=suite)
                        self.assertEqual(result["cases"], NAMES)
                        self.assertTrue(result["database_url_unchanged"])
                        self.assertTrue(result["sqlite_connections_closed"])
                        self.assertFalse(result["browser_verified"])
                    else:
                        exc = runner.BackendCheckError if isinstance(outcome, str) else outcome
                        with self.assertRaises(exc):
                            runner.run_backend(CASE, backend, Path("python"), {}, suite=suite)
                    args, _, env = run.call_args.args
                    self.assertEqual(args[-2:], [f"tests/test_identity_migration.py::{name}" for name in NAMES])
                    self.assertIn(runner.HERE / "isolated_guard.py", args)
                    self.assertIn("--noconftest", args)
                    self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
