import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
import qa_samples

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions  # noqa: E402
import isolated_qa  # noqa: E402
import qa_paths  # noqa: E402
from test_qa_paths import catalog, dispatch, path  # noqa: E402


FEATURE = "v3-opening-setup-d20-worldbook"
PATH_ID = "conditional-worldbook"
CASE = isolated_qa.CONDITIONAL_WORLDBOOK


class ConditionalWorldbookQATests(unittest.TestCase):
    def test_supplemental_routing_is_scoped_and_upgrade_gated(self):
        focus = path(PATH_ID)
        self.assertEqual(qa_paths.supplemental_case(FEATURE, focus, []), CASE)
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, path("character-setup-and-prologue"), []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", focus, []))
        for extra in ("paid", "admin", "story_zh", "ops_write"):
            self.assertIsNone(qa_paths.supplemental_case(FEATURE, focus, [extra]))

        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.WORLDBOOK_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.MATRIX_DEPS_MARKER
        self.assertGreater(dispatch(io)["dispatched"], 0)

    @with_handbook
    def test_doki_instructions_advertise_marker_and_case_entry(self):
        scope = {"repository": qa_paths.DOKI[0], "branch": qa_paths.DOKI[1]}
        text = instructions.doki_qa_instructions(scope, Path("/repo"), Path("/scripts"))
        self.assertIn(qa_paths.WORLDBOOK_MARKER, text)
        self.assertIn("--case conditional-worldbook --expected-sha DEPLOYED_SHA", text)
        self.assertIn("worldbook_proof", text)
        self.assertIn("state.knowledge", text)

    def test_isolated_runner_configuration_and_proof_validation(self):
        self.assertIn(CASE, isolated_qa.BACKEND_ONLY_MATRICES)
        self.assertEqual(
            isolated_qa.FIXED_CASES[CASE],
            (
                "test_book_315",
                "test_mtw_conditional_worldbook_conditions_and_budget",
                "test_mtw_conditional_worldbook_isolation_and_fault_recovery",
            ),
        )
        self.assertEqual(
            isolated_qa.PYTEST[CASE],
            [
                "test_v3_opening.py::test_book_315",
                "test_mtw_conditional_worldbook.py",
            ],
        )
        self.assertNotIn(CASE, isolated_qa.VITEST)

        with tempfile.TemporaryDirectory() as tmp:
            proof = Path(tmp) / "conditional-worldbook-proof.ndjson"
            valid_rows = [
                {
                    "case": "conditions_and_budget",
                    "hit_count": 10,
                    "hit_ids": [
                        "wb_kw_hit", "wb_stat_hit", "wb_loc_hit", "wb_cal_day_hit", "wb_cal_year_hit",
                        "wb_cal_slot_hit", "wb_fill_1", "wb_fill_2", "wb_fill_3", "wb_fill_4",
                    ],
                    "miss_count": 0,
                    "oversize_skipped": True,
                    "capped_at_ten": True,
                    "protocols_checked": ["line", "json"],
                },
                {
                    "case": "isolation_and_fault_recovery",
                    "bootstrap_status": 200,
                    "bootstrap_worldbook_stripped": True,
                    "save_status": 200,
                    "knowledge_unchanged": True,
                    "fault_code": "ai_upstream_busy",
                    "fault_stage": "speech",
                    "upstream_status": 503,
                    "recovered_after_fault": True,
                },
            ]
            proof.write_text("\n".join(json.dumps(r) for r in valid_rows) + "\n", encoding="utf8")
            parsed = isolated_qa._validate_conditional_worldbook_proof(proof)
            self.assertEqual(set(parsed), {"conditions_and_budget", "isolation_and_fault_recovery"})

            # Reject missing section or tampered fields (including bool-as-int coercion).
            bad = dict(valid_rows[0], hit_count=9)
            proof.write_text(json.dumps(bad) + "\n" + json.dumps(valid_rows[1]) + "\n", encoding="utf8")
            with self.assertRaises(ValueError):
                isolated_qa._validate_conditional_worldbook_proof(proof)

            proof.write_text(json.dumps(valid_rows[0]) + "\n", encoding="utf8")
            with self.assertRaises(ValueError):
                isolated_qa._validate_conditional_worldbook_proof(proof)

    @qa_samples.with_samples
    def test_run_backend_wires_proof_and_isolated_flags(self):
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
                    f'<testcase classname="t" name="{name}"/>'
                    for name in isolated_qa.CONDITIONAL_WORLDBOOK_CASES
                )
                report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf8")
                proof_path = Path(env["MTW_CONDITIONAL_WORLDBOOK_PROOF"])
                rows = [
                    {
                        "case": "conditions_and_budget",
                        "hit_count": 10,
                        "hit_ids": [
                            "wb_kw_hit", "wb_stat_hit", "wb_loc_hit", "wb_cal_day_hit", "wb_cal_year_hit",
                            "wb_cal_slot_hit", "wb_fill_1", "wb_fill_2", "wb_fill_3", "wb_fill_4",
                        ],
                        "miss_count": 0,
                        "oversize_skipped": True,
                        "capped_at_ten": True,
                        "protocols_checked": ["line", "json"],
                    },
                    {
                        "case": "isolation_and_fault_recovery",
                        "bootstrap_status": 200,
                        "bootstrap_worldbook_stripped": True,
                        "save_status": 200,
                        "knowledge_unchanged": True,
                        "fault_code": "ai_upstream_busy",
                        "fault_stage": "speech",
                        "upstream_status": 503,
                        "recovered_after_fault": True,
                    },
                ]
                proof_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf8")
                return mock.Mock(returncode=0, stdout=b"3 passed\n")

            with mock.patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(CASE, backend, Path("python"), {})

            self.assertTrue((backend / "tests/test_mtw_conditional_worldbook.py").is_file())
            self.assertEqual(details["pytest"], 3)
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertTrue(details["supplemental_only"])
            self.assertFalse(details["browser_verified"])
            self.assertFalse(details["live_model_verified"])
            self.assertIn("worldbook_proof", details)
            self.assertEqual(details["worldbook_proof"]["conditions_and_budget"]["hit_count"], 10)
            self.assertTrue(details["worldbook_proof"]["isolation_and_fault_recovery"]["bootstrap_worldbook_stripped"])
            self.assertIn("tests/test_v3_opening.py::test_book_315", captured["args"])
            self.assertIn("tests/test_mtw_conditional_worldbook.py", captured["args"])


if __name__ == "__main__":
    unittest.main()
