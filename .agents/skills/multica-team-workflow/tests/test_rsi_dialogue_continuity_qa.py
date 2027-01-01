"""Checks for the optional dialogue matrix and its evidence and scheduling boundaries."""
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
import instructions
import setup_workflow as setup
import isolated_qa as runner
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions

CASE = runner.DIALOGUE_CONTINUITY
FEATURE = "v3-post-action-npc-reaction-english-opening"


def proof_rows():
    return [
        dict(case="partial_and_last_transfer", partial_player_qty=1, partial_npc_remaining=1,
             last_player_qty=2, last_npc_remaining=0, speaker_ownership_checked=True, private_item_hidden=True),
        dict(case="fault_injection_and_recovery", replay_status=200, stale_revision_status=409,
             invalid_token_status=200, invalid_token_ok=False, fault_code="ai_upstream_busy",
             fault_stage="speech", upstream_status=503, gameplay_state_unchanged=True, recovered_after_fault=True),
    ]


def write_rows(target, rows):
    target.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")


class DialogueContinuityIsolation(unittest.TestCase):
    def test_old_and_new_workers_keep_live_path_and_backoff(self):
        selected = path(CASE, ["story_zh"])
        self.assertIsNone(qa_paths.isolated_case(FEATURE, selected, ["story_zh"]))
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, selected, ["story_zh"]))
        for reason in ("wait_benefit", "wait_fixture", "wait_guard"):
            with self.subTest(reason=reason):
                io = catalog([selected], version=2, fid=FEATURE)
                worker = io.agents[0]
                worker["instructions"] += "\n" + "\n".join([
                    qa_paths.ISOLATED_MARKER, qa_paths.FIXED_MARKER, qa_paths.MATRIX_DEPS_MARKER,
                ])
                self.assertEqual(dispatch(io)["dispatched"], 1)
                item, = sessions(io)
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                retry = qa_paths.retry_record(None, reason, ticket, int(io.now().timestamp()))
                meta.update(mtw_consumed=ticket, mtw_result=ticket + ":" + reason, mtw_qa_retry=json.dumps(retry))
                item.update(status="todo", assignee_id=None)
                io.runs[item["id"]][-1]["status"] = "completed"
                worker["instructions"] += "\n" + qa_paths.DIALOGUE_CONTINUITY_MARKER
                for _ in range(2):
                    self.assertEqual(dispatch(io)["dispatched"], 0)
                    self.assertEqual(meta["mtw_ticket"], ticket)
                    self.assertEqual(json.loads(meta["mtw_qa_retry"]), retry)

    def test_only_local_pinned_standalone_execution(self):
        sha = "a" * 40
        self.assertIn(CASE, runner.BACKEND_ONLY_MATRICES)
        with patch.object(runner, "versions") as versions:
            with self.assertRaisesRegex(ValueError, "supplement requires"):
                runner.execute(Path.cwd(), [CASE])
            with self.assertRaisesRegex(ValueError, "invalid selection"):
                runner.execute(Path.cwd(), [CASE, "journey"], expected_sha=sha)
            versions.assert_not_called()
            for mode, deployed in (("local", "b" * 40), ("remote", sha)):
                versions.return_value = dict(mode=mode, deployed_sha=deployed)
                with self.assertRaises(ValueError):
                    runner.execute(Path.cwd(), [CASE], expected_sha=sha)

    @qa_samples.with_samples
    def test_guard_and_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = Path(tmp) / "src/backend"
            (backend / "tests").mkdir(parents=True)

            def fake_run(args, cwd, env):
                self.assertIn("-I", args)
                self.assertIn(runner.HERE / "isolated_guard.py", args)
                self.assertEqual(env["DATABASE_URL"], "sqlite:///:memory:")
                self.assertEqual(env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"], "1")
                self.assertIn("tests/test_mtw_dialogue_continuity.py", args)
                fixture = backend / "tests/test_mtw_dialogue_continuity.py"
                self.assertEqual(fixture.read_bytes(), qa_samples.sample("isolated-dialogue.py").encode())
                compile(fixture.read_bytes(), fixture.name, "exec")
                xml = "".join(f'<testcase name="{name}"/>' for name in runner.DIALOGUE_CONTINUITY_CASES)
                Path(args[args.index("--junitxml") + 1]).write_text(f"<testsuite>{xml}</testsuite>", encoding="utf8")
                write_rows(Path(env["MTW_DIALOGUE_CONTINUITY_PROOF"]), proof_rows())
                return subprocess.CompletedProcess(args, 0)

            with patch.object(runner, "run", side_effect=fake_run):
                details = runner.run_backend(CASE, backend, Path(sys.executable), {})
                with self.assertRaises(FileExistsError):
                    runner.run_backend(CASE, backend, Path(sys.executable), {})

            self.assertEqual(details["pytest"], 6)
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertTrue(details["supplemental_only"])
            self.assertFalse(details["live_model_verified"])
            self.assertFalse(details["browser_verified"])
            self.assertEqual(details["continuity_proof"], {r["case"]: r for r in proof_rows()})

    @qa_samples.with_samples
    def test_rejects_missing_stale_or_incomplete_test_results(self):
        for mode in ("missing", "stale", "skipped", "duplicate"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "src"
                backend = src / "backend"
                (backend / "tests").mkdir(parents=True)
                proof = src / "dialogue-continuity-proof.ndjson"
                if mode == "stale":
                    write_rows(proof, proof_rows())

                def fake_run(args, cwd, env):
                    names = list(runner.DIALOGUE_CONTINUITY_CASES)
                    if mode == "duplicate":
                        names[-1] = names[0]
                    status = "<skipped/>" if mode == "skipped" else ""
                    xml = "".join(f'<testcase name="{n}">{status}</testcase>' for n in names)
                    (src / (CASE + ".xml")).write_text(f"<testsuite>{xml}</testsuite>", encoding="utf8")
                    if mode != "missing":
                        write_rows(proof, proof_rows())
                    return subprocess.CompletedProcess(args, 0)

                with patch.object(runner, "run", side_effect=fake_run) as run:
                    with self.assertRaises(ValueError):
                        runner.run_backend(CASE, backend, Path(sys.executable), {})
                    if mode == "stale":
                        run.assert_not_called()

    def test_rejects_ambiguous_or_wrong_proof(self):
        transfer, failure = proof_rows()
        invalid = [
            [], [transfer], [failure], [transfer, failure, None],
            [dict(transfer, partial_npc_remaining=0), transfer, failure],
            [dict(transfer, last_npc_remaining=False), failure],
            [dict(transfer, private_item_hidden=False), failure],
            [dict(transfer, partial_npc_remaining=0), failure],
        ]
        for field, value in (
            ("upstream_status", 500), ("fault_code", "ai_invalid_response"),
            ("fault_stage", "options"), ("recovered_after_fault", False),
            ("gameplay_state_unchanged", False), ("invalid_token_status", 500),
            ("invalid_token_ok", True), ("stale_revision_status", 200),
        ):
            invalid.append([transfer, {**failure, field: value}])
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "proof.ndjson"
            for rows in invalid:
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    write_rows(target, rows)
                    runner._validate_dialogue_continuity_proof(target)

    @with_handbook
    def test_qa_guidance_is_supplemental(self):
        scope = dict(repository=qa_paths.DOKI[0], branch="dev", workspace="ws", project="project",
                     tech_lead="lead", workflow_version=setup.WORKFLOW_VERSION)
        repo = Path.cwd()

        def render(role="qa", **changes):
            with (patch.object(setup, "common", return_value=repo),
                  patch.object(setup, "workspace_policy", return_value={})):
                text, _ = setup.render_worker(scope | changes, role, "test", repo, 1, repo, repo,
                                              repo / "scripts", repo, None)
            return text

        text = render()
        self.assertEqual(text.splitlines().count(qa_paths.DIALOGUE_CONTINUITY_MARKER), 1)
        self.assertIn("--doki-repo", text)
        self.assertNotIn("--case dialogue-continuity", text)
        io = catalog([path(CASE, ["story_zh"])], fid=FEATURE)
        dispatch(io)
        item, = sessions(io)
        guide = instructions.doki_qa_guide(
            item, json.loads(item["metadata"]["mtw_native_claim"]), io.scope, repo, repo / "scripts")
        self.assertEqual(guide.count("--case dialogue-continuity --expected-sha DEPLOYED_SHA"), 1)
        self.assertIn(FEATURE + " / " + CASE, guide)
        self.assertIn("不能替代浏览器实玩或真实对白验收", guide)
        self.assertIn("独立于 claim.isolated_case", guide)
        for other in (render(branch="main"), render(repository="github.com/other/repo"),
                      render(qa_surface="cli"), render("review")):
            self.assertNotIn(qa_paths.DIALOGUE_CONTINUITY_MARKER, other)
            self.assertNotIn("--case dialogue-continuity", other)
            self.assertNotIn("--doki-repo", other)


if __name__ == "__main__":
    unittest.main()
