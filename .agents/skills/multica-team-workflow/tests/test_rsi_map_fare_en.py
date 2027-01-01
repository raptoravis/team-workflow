"""English map-fare isolated runner dispatch, guard, and proof contracts."""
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
            "case": "free_and_paid_routes",
            "save_http": 200,
            "free_available": True,
            "free_room_moved": True,
            "free_coins_unchanged": True,
            "paid_available": True,
            "paid_room_moved": True,
            "paid_fare_amount": 5,
            "paid_currency_name": "coins",
            "persisted_http": 200,
        }),
        json.dumps({
            "case": "locked_route_rejected",
            "action_http": 200,
            "resolution_ok": False,
            "has_locked_reasons": True,
            "state_unchanged": True,
            "save_http": 200,
        }),
        json.dumps({
            "case": "insufficient_currency_and_recovery",
            "rejected_when_low": True,
            "coins_unchanged_on_reject": True,
            "recovered_when_funded": True,
            "recovered_room": "room_north_quarry",
        }),
        json.dumps({
            "case": "fault_injection_and_recovery",
            "invalid_pack_status": 404,
            "recovered_save_status": 200,
            "state_intact": True,
        }),
    ]


class MapFareEnIsolation(unittest.TestCase):
    def test_scoped_supplemental_binding_and_capability_gate(self):
        fid = "map-travel"
        fare_path = dict(path("map-fare-en"), requires=["story_en"])

        self.assertEqual(
            qa_paths.supplemental_case(fid, fare_path, ["story_en"]),
            isolated_qa.MAP_FARE_EN,
        )
        self.assertEqual(
            qa_paths.supplemental_case(fid, fare_path, []),
            isolated_qa.MAP_FARE_EN,
        )
        self.assertIsNone(qa_paths.isolated_case(fid, fare_path, ["story_en"]))

        for other in ("map-travel", "travel-preview", "scene-object"):
            self.assertIsNone(qa_paths.supplemental_case(fid, path(other), ["story_en"]))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", fare_path, ["story_en"]))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow", "story_zh"):
            self.assertIsNone(qa_paths.supplemental_case(fid, fare_path, ["story_en", extra]))

        self.assertFalse(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True},
                isolated_qa.MAP_FARE_EN,
            )
        )
        self.assertTrue(
            qa_paths.supplemental_supported(
                {"isolated_qa": True, "fixed_qa": True, "map_fare_en_qa": True},
                isolated_qa.MAP_FARE_EN,
            )
        )

    def test_unupgraded_worker_blocked_and_upgraded_worker_resumes_wait_fixture_early(self):
        fid = "map-travel"
        fare_path = dict(path("map-fare-en"), requires=["story_en"])
        io = catalog([fare_path], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER

        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{fid}/map-fare-en"],
            ["isolated_qa:map-fare-en"],
        )

        io.agents[0]["instructions"] += "\n" + qa_paths.MAP_FARE_EN_MARKER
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
            "\n" + qa_paths.MAP_FARE_EN_MARKER, ""
        )
        held = dispatch(io)
        self.assertEqual(held["dispatched"], 0, held)
        self.assertEqual(meta["mtw_ticket"], old_ticket)

        # Once upgraded, wait_fixture backoff is bypassed immediately and a fresh ticket is issued.
        io.agents[0]["instructions"] += "\n" + qa_paths.MAP_FARE_EN_MARKER
        resumed = dispatch(io)
        self.assertEqual(resumed["dispatched"], 1, resumed)
        self.assertNotEqual(meta["mtw_ticket"], old_ticket)

    def test_runner_rejects_missing_sha_mixed_cases_drift_and_remote(self):
        case = isolated_qa.MAP_FARE_EN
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
        case = isolated_qa.MAP_FARE_EN
        compile(qa_samples.sample("map-fare-en-backend.py"), "test_mtw_map_fare_en.py", "exec")
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "src/backend"
            (backend / "tests").mkdir(parents=True)
            report = backend.parent / (case + ".xml")
            proof = backend.parent / "map-fare-en-proof.ndjson"
            full_xml = "<testsuite>" + "".join(
                f'<testcase name="{name}"/>' for name in isolated_qa.MAP_FARE_EN_CASES
            ) + "</testsuite>"

            def fake_run(args, cwd, env):
                self.assertEqual(cwd, backend)
                self.assertIn("-I", args)
                self.assertIn(isolated_qa.HERE / "isolated_guard.py", args)
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
                self.assertEqual(args[-1], "tests/test_mtw_map_fare_en.py")
                report.write_text(full_xml, encoding="utf8")
                proof.write_text("\n".join(_full_proof_lines()) + "\n", encoding="utf8")
                return subprocess.CompletedProcess(args, 0)

            with patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(case, backend, Path(sys.executable), {})
            self.assertEqual(details["pytest"], 4)
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertEqual(details["map_fare_proof"]["free_and_paid_routes"]["paid_fare_amount"], 5)
            self.assertTrue(details["map_fare_proof"]["locked_route_rejected"]["state_unchanged"])
            self.assertTrue(details["map_fare_proof"]["insufficient_currency_and_recovery"]["recovered_when_funded"])
            self.assertEqual(details["map_fare_proof"]["fault_injection_and_recovery"]["invalid_pack_status"], 404)

            with self.assertRaises(FileExistsError):
                isolated_qa.run_backend(case, backend, Path(sys.executable), {})

        for mutate in ("missing_case", "missing_proof", "bad_paid_coins"):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as tmp:
                backend = Path(tmp) / "src/backend"
                (backend / "tests").mkdir(parents=True)
                report = backend.parent / (case + ".xml")
                proof = backend.parent / "map-fare-en-proof.ndjson"
                names = (
                    isolated_qa.MAP_FARE_EN_CASES[:-1]
                    if mutate == "missing_case"
                    else isolated_qa.MAP_FARE_EN_CASES
                )
                report.write_text(
                    "<testsuite>" + "".join(f'<testcase name="{n}"/>' for n in names) + "</testsuite>",
                    encoding="utf8",
                )
                if mutate != "missing_proof":
                    lines = _full_proof_lines()
                    if mutate == "bad_paid_coins":
                        lines[0] = lines[0].replace('"paid_fare_amount": 5', '"paid_fare_amount": 0')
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
                proof = isolated_qa.run_map_fare_en_frontend(frontend, {})
            self.assertEqual(proof, {
                "frontend_vitest": 14,
                "fare_labels_verified": True,
                "no_duplicate_fare_prefix": True,
                "locked_route_verified": True,
                "console_errors": [],
            })
            files = run_vitest.call_args.args[2]
            self.assertEqual(files, [
                "tests/unit/free-roam/ui/map-travel.test.tsx",
                "tests/unit/free-roam/ui/map-fare-en.mtw-isolated.test.tsx",
            ])
            written = (frontend / files[1]).read_text(encoding="utf8")
            self.assertIn("map-place-details", written)
            self.assertIn("map-fare-en-fixture.json", written)

        with tempfile.TemporaryDirectory() as tmp:
            frontend = Path(tmp) / "src/frontend"
            (frontend / "tests/unit/free-roam/ui").mkdir(parents=True)
            with patch.object(isolated_qa, "run_vitest", return_value=5):
                with self.assertRaisesRegex(ValueError, "incomplete map-fare-en frontend"):
                    isolated_qa.run_map_fare_en_frontend(frontend, {})

    @with_handbook
    def test_doki_instructions_document_map_fare_en_marker_and_command(self):
        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        text = instructions.doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        self.assertIn(qa_paths.MAP_FARE_EN_MARKER, text.splitlines())
        self.assertIn("map-travel / map-fare-en", text)
        self.assertIn("--case map-fare-en --expected-sha DEPLOYED_SHA", text)
        self.assertEqual(instructions.doki_qa_instructions(dict(scope, branch="main"), "D:/repo", "D:/runtime"), "")


if __name__ == "__main__":
    unittest.main()
