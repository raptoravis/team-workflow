"""NPC payoff refresh isolated runner dispatch, guard, and proof contracts."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
import qa_samples
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


def _full_proof_lines():
    return [
        json.dumps({
            "case": "exact_240",
            "raw_len": 240,
            "approved_len": 240,
            "retained_verbatim": True,
            "face_detail_match_before": True,
            "face_detail_match_after": True,
            "preserved_after_refresh": True,
            "save_http": 200,
        }),
        json.dumps({
            "case": "over_240_payoff",
            "raw_len": 259,
            "approved_len": 90,
            "extracted_payoff": True,
            "face_detail_match_before": True,
            "face_detail_match_after": True,
            "preserved_after_refresh": True,
            "save_http": 200,
        }),
        json.dumps({
            "case": "indivisible_authored",
            "raw_len": 280,
            "raw_indivisible": True,
            "used_authored_hint": True,
            "face_detail_match_before": True,
            "face_detail_match_after": True,
            "preserved_after_refresh": True,
            "save_http": 200,
        }),
        json.dumps({
            "case": "indivisible_rule_grounded",
            "raw_len": 280,
            "raw_indivisible": True,
            "grounded_non_empty": True,
            "grounded_len": 48,
            "face_detail_match_before": True,
            "face_detail_match_after": True,
            "preserved_after_refresh": True,
            "save_http": 200,
        }),
        json.dumps({
            "case": "indivisible_omit",
            "raw_len": 280,
            "raw_indivisible": True,
            "omitted_before": True,
            "omitted_after": True,
            "save_http": 200,
        }),
        json.dumps({
            "case": "fault_injection_and_recovery",
            "model_fault_returned_empty": True,
            "recovered_after_model_fault": True,
            "invalid_pack_status": 404,
            "recovered_save_status": 200,
        }),
    ]


class NpcPayoffRefreshIsolation(unittest.TestCase):
    def test_scoped_supplemental_binding_and_capability_gate(self):
        fid = "creator-english-copy-punctuation-closure"
        npc_path = dict(path("npc-payoff-refresh"), requires=["story_en"])

        self.assertEqual(
            qa_paths.supplemental_case(fid, npc_path, ["story_en"]),
            isolated_qa.NPC_PAYOFF_REFRESH,
        )
        self.assertEqual(
            qa_paths.supplemental_case(fid, npc_path, []),
            isolated_qa.NPC_PAYOFF_REFRESH,
        )
        self.assertIsNone(qa_paths.isolated_case(fid, npc_path, ["story_en"]))

        for other in ("english-generation", "rule-review", "tool-copy-review", "fallback-action"):
            self.assertIsNone(qa_paths.supplemental_case(fid, path(other), ["story_en"]))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", npc_path, ["story_en"]))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow", "story_zh"):
            self.assertIsNone(qa_paths.supplemental_case(fid, npc_path, ["story_en", extra]))

        self.assertFalse(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True},
                isolated_qa.NPC_PAYOFF_REFRESH,
            )
        )
        self.assertTrue(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True, "npc_payoff_refresh_qa": True},
                isolated_qa.NPC_PAYOFF_REFRESH,
            )
        )

    def test_unupgraded_worker_blocked_and_upgraded_worker_resumes_wait_fixture_early(self):
        fid = "creator-english-copy-punctuation-closure"
        npc_path = dict(path("npc-payoff-refresh"), requires=["story_en"])
        io = catalog([npc_path], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER

        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{fid}/npc-payoff-refresh"],
            ["isolated_qa:npc-payoff-refresh"],
        )

        io.agents[0]["instructions"] += "\n" + qa_paths.NPC_PAYOFF_REFRESH_MARKER
        initial = dispatch(io)
        self.assertEqual(initial["dispatched"], 1, initial)
        item, = sessions(io)
        meta = item["metadata"]
        old_ticket = meta["mtw_ticket"]
        meta["mtw_consumed"] = old_ticket
        meta["mtw_result"] = old_ticket + ":wait_fixture"
        meta["mtw_qa_retry"] = json.dumps(dict(
            ticket=old_ticket,
            reason="wait_fixture",
            count=1,
            fixture_count=1,
            retry_at=int(io.now().timestamp()) + 1800,
        ))
        item.update(status="todo", assignee_id=None)
        io.runs[item["id"]][0]["status"] = "completed"

        # Without the marker, the wait_fixture session must not be dispatched to an old worker.
        io.agents[0]["instructions"] = io.agents[0]["instructions"].replace(
            "\n" + qa_paths.NPC_PAYOFF_REFRESH_MARKER, ""
        )
        held = dispatch(io)
        self.assertEqual(held["dispatched"], 0, held)
        self.assertEqual(meta["mtw_ticket"], old_ticket)

        # Once upgraded, wait_fixture backoff is bypassed immediately and a fresh ticket is issued.
        io.agents[0]["instructions"] += "\n" + qa_paths.NPC_PAYOFF_REFRESH_MARKER
        resumed = dispatch(io)
        self.assertEqual(resumed["dispatched"], 1, resumed)
        self.assertNotEqual(meta["mtw_ticket"], old_ticket)

    def test_runner_rejects_missing_sha_mixed_cases_drift_and_remote(self):
        case = isolated_qa.NPC_PAYOFF_REFRESH
        sha = "a" * 40
        with patch.object(isolated_qa, "versions") as versions:
            with self.assertRaisesRegex(ValueError, "supplement requires"):
                isolated_qa.execute(Path.cwd(), [case])
            with self.assertRaisesRegex(ValueError, "invalid selection"):
                isolated_qa.execute(Path.cwd(), [case, "journey"], expected_sha=sha)
            versions.assert_not_called()
        with patch.object(isolated_qa, "versions", return_value={"deployed_sha": "b" * 40, "mode": "local"}):
            with self.assertRaisesRegex(ValueError, "version changed"):
                isolated_qa.execute(Path.cwd(), [case], expected_sha=sha)
        with patch.object(isolated_qa, "versions", return_value={"deployed_sha": sha, "mode": "remote"}):
            with self.assertRaisesRegex(ValueError, "managed local deployment"):
                isolated_qa.execute(Path.cwd(), [case], expected_sha=sha)

    @qa_samples.with_samples
    def test_backend_runner_uses_isolated_guard_and_enforces_complete_proof(self):
        case = isolated_qa.NPC_PAYOFF_REFRESH
        compile(qa_samples.sample("npc-payoff-refresh-backend.py"), "test_mtw_npc_payoff_refresh.py", "exec")
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "src/backend"
            (backend / "tests").mkdir(parents=True)
            report = backend.parent / (case + ".xml")
            proof = backend.parent / "npc-payoff-refresh-proof.ndjson"
            full_xml = "<testsuite>" + "".join(
                f'<testcase name="{name}"/>' for name in isolated_qa.NPC_PAYOFF_REFRESH_CASES
            ) + "</testsuite>"

            def fake_run(args, cwd, env):
                self.assertEqual(cwd, backend)
                self.assertIn("-I", args)
                self.assertIn(isolated_qa.HERE / "isolated_guard.py", args)
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
                self.assertEqual(args[-1], "tests/test_mtw_npc_payoff_refresh.py")
                report.write_text(full_xml, encoding="utf8")
                proof.write_text("\n".join(_full_proof_lines()) + "\n", encoding="utf8")
                return subprocess.CompletedProcess(args, 0)

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(case, backend, Path(sys.executable), {})
            self.assertEqual(details["pytest"], 6)
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertTrue(details["payoff_proof"]["exact_240"]["retained_verbatim"])
            self.assertTrue(details["payoff_proof"]["over_240_payoff"]["extracted_payoff"])
            self.assertTrue(details["payoff_proof"]["indivisible_authored"]["used_authored_hint"])
            self.assertTrue(details["payoff_proof"]["indivisible_rule_grounded"]["grounded_non_empty"])
            self.assertTrue(details["payoff_proof"]["indivisible_omit"]["omitted_after"])
            self.assertTrue(details["payoff_proof"]["fault_injection_and_recovery"]["recovered_after_model_fault"])

            with self.assertRaises(FileExistsError):
                isolated_qa.run_backend(case, backend, Path(sys.executable), {})

        for mutate in ("missing_case", "missing_proof", "bad_exact_240"):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "src/backend"
                (backend / "tests").mkdir(parents=True)
                report = backend.parent / (case + ".xml")
                proof = backend.parent / "npc-payoff-refresh-proof.ndjson"
                names = (
                    isolated_qa.NPC_PAYOFF_REFRESH_CASES[:-1]
                    if mutate == "missing_case"
                    else isolated_qa.NPC_PAYOFF_REFRESH_CASES
                )
                report.write_text(
                    "<testsuite>" + "".join(f'<testcase name="{n}"/>' for n in names) + "</testsuite>",
                    encoding="utf8",
                )
                if mutate != "missing_proof":
                    lines = _full_proof_lines()
                    if mutate == "bad_exact_240":
                        lines[0] = lines[0].replace('"retained_verbatim": true', '"retained_verbatim": false')
                    proof.write_text("\n".join(lines) + "\n", encoding="utf8")
                with patch.object(isolated_qa, "run", return_value=subprocess.CompletedProcess([], 0)):
                    with self.assertRaises(ValueError):
                        isolated_qa.run_backend(case, backend, Path(sys.executable), {})

    @qa_samples.with_samples
    def test_frontend_helper_writes_isolated_test_and_enforces_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/free-roam/ui").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=14) as run_vitest:
                proof = isolated_qa.run_npc_payoff_refresh_frontend(frontend, {})
            self.assertEqual(proof, {
                "frontend_vitest": 14,
                "card_detail_parity": True,
                "scenarios_rendered": 5,
                "console_errors": [],
            })
            files = run_vitest.call_args.args[2]
            self.assertEqual(files, [
                "tests/unit/free-roam/ui/english-proposal-copy.test.ts",
                "tests/unit/free-roam/ui/npc-payoff-refresh.mtw-isolated.test.tsx",
            ])
            written = (frontend / files[1]).read_text(encoding="utf8")
            self.assertIn("tool-proposal-detail-panel", written)
            self.assertIn("npc-payoff-refresh-cards.json", written)

        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/free-roam/ui").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=5):
                with self.assertRaisesRegex(ValueError, "incomplete npc-payoff-refresh frontend"):
                    isolated_qa.run_npc_payoff_refresh_frontend(frontend, {})

    @with_handbook
    def test_doki_instructions_document_npc_payoff_refresh_marker_and_command(self):
        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        text = instructions.doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        self.assertIn(qa_paths.NPC_PAYOFF_REFRESH_MARKER, text.splitlines())
        self.assertIn("creator-english-copy-punctuation-closure / npc-payoff-refresh", text)
        self.assertIn("--case npc-payoff-refresh --expected-sha DEPLOYED_SHA", text)
        self.assertEqual(instructions.doki_qa_instructions(dict(scope, branch="main"), "D:/repo", "D:/runtime"), "")


if __name__ == "__main__":
    unittest.main()
