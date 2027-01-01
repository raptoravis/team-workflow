import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import env_isolation  # noqa: F401
from test_qa_paths import catalog, dispatch, path, sessions

import instructions
import isolated_qa as runner
import qa_paths


FEATURE = "platform-action-cabinet-settings"
PATH = dict(path("public-catalog"), profile="guest")
CASE = "cabinet-public-catalog"
SHA = "a" * 40


class CabinetPublicCatalogTests(unittest.TestCase):
    def test_only_guest_catalog_tickets_use_the_new_runner(self):
        binding = {"supplemental": {}, "prerequisites": {}, "routing": {}, "dispatch": {}}
        self.assertEqual(qa_paths.supplemental_case(FEATURE, PATH, [], binding), CASE)
        self.assertEqual(qa_paths.supplemental_case(FEATURE, PATH, []), CASE)
        for feature, target, needs in [
            (FEATURE, dict(PATH, id="first-check"), []),
            (FEATURE, dict(PATH, profile="creator"), []),
            (FEATURE, dict(PATH, requires=["paid"]), []),
            (FEATURE, PATH, ["paid"]),
            ("other-feature", PATH, []),
        ]:
            self.assertIsNone(qa_paths.supplemental_case(feature, target, needs, binding))

        io = catalog([PATH], version=2, fid=FEATURE)
        markers = (qa_paths.ISOLATED_MARKER, qa_paths.FIXED_MARKER, qa_paths.CABINET_PUBLIC_CATALOG_MARKER)
        io.agents[0]["instructions"] += "\n" + "\n".join(markers)
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.MATRIX_DEPS_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 1)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["supplemental_case"], CASE)

        with mock.patch.object(qa_paths, "worker_binding", return_value={**binding, "handbook": ("", {})}):
            guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
            self.assertIn('--case cabinet-public-catalog --expected-sha DEPLOYED_SHA', guide)
            self.assertIn("未捕获页面异常", guide)
            self.assertEqual(instructions.doki_qa_guide(
                item, dict(claim, supplemental_case="other"), io.scope, Path("/repo"), Path("/scripts")
            ), "")

    def test_runner_rejects_unpinned_mixed_and_nonlocal_or_mismatched_deployments(self):
        for mode, catalog_sha, expected, cases in [
            ("local", SHA, None, [CASE]),
            ("local", SHA, SHA, [CASE, "billing"]),
            ("remote", SHA, SHA, [CASE]),
            ("project", SHA, SHA, [CASE]),
            ("local", "b" * 40, SHA, [CASE]),
            ("local", SHA, "b" * 40, [CASE]),
        ]:
            with self.subTest(mode=mode, expected=expected, cases=cases), mock.patch.object(
                runner, "versions", return_value=dict(mode=mode, catalog_sha=catalog_sha, deployed_sha=SHA)
            ):
                with self.assertRaises(ValueError):
                    runner.execute(Path("."), cases, expected_sha=expected)

    def test_requires_all_anonymous_http_comparisons_under_the_backend_guard(self):
        samples = ("fresh", "legacy", "precreated", "edited")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            backend = root / "src" / "backend"
            (backend / "tests").mkdir(parents=True)

            def run(args, cwd, env, **kwargs):
                self.assertIn("-I", args)
                self.assertIn(runner.HERE / "isolated_guard.py", args)
                self.assertIn("tests/" + runner.CABINET_TEST_FILE, args)
                report = args[args.index("--junitxml") + 1]
                tests = "".join(f'<testcase name="test_public_catalog[{s}]"/>' for s in samples)
                report.write_text(f"<testsuite>{tests}</testsuite>", encoding="utf8")
                receipt = Path(env["MTW_CABINET_PROOF"])
                receipts = []
                for s in samples:
                    ids = ["confront", "bandage"] + ([] if s == "edited" else ["observe"])
                    receipts.append(dict(sample=s, ids=[ids, ids], statuses=[200, 200], repeat_equal=True))
                receipt.write_text("\n".join(map(json.dumps, receipts)), encoding="utf8")
                return mock.Mock(returncode=0)

            with mock.patch.object(runner, "run", side_effect=run):
                result = runner.run_backend(CASE, backend, Path("python"), {})
            self.assertEqual(result["pytest"], 4)
            self.assertFalse(result["browser_verified"])
            self.assertEqual(set(result["cabinet_proof"]), set(samples))

            receipt = backend.parent / "cabinet-catalog-proof.ndjson"
            rows = list(result["cabinet_proof"].values())
            for invalid in (
                rows[:-1],
                [*rows[:-1], dict(rows[-1], statuses=[200, 500])],
                [*rows[:-1], dict(rows[-1], ids=rows[0]["ids"])],
                [*rows[:-1], dict(rows[-1], repeat_equal=False)],
            ):
                receipt.write_text("\n".join(map(json.dumps, invalid)), encoding="utf8")
                with self.assertRaises(ValueError):
                    runner._cabinet_catalog_proof(receipt)


if __name__ == "__main__":
    unittest.main()
