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


FEATURE = "creator-deck-editor-draft-recovery"
PATH_ID = "private-playtest"
CASE = isolated_qa.PRIVATE_PLAYTEST


class PrivatePlaytestQATests(unittest.TestCase):
    def test_supplemental_routing_is_scoped_and_upgrade_gated(self):
        focus = dict(path(PATH_ID), profile="creator")
        self.assertEqual(qa_paths.supplemental_case(FEATURE, focus, []), CASE)
        self.assertIsNone(qa_paths.supplemental_case(FEATURE, dict(path("mobile-playtest"), profile="creator"), []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", focus, []))
        for extra in ("paid", "admin", "story_zh", "ops_write", "advanced_mode"):
            self.assertIsNone(qa_paths.supplemental_case(FEATURE, focus, [extra]))

        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.PRIVATE_PLAYTEST_MARKER
        self.assertEqual(dispatch(io)["dispatched"], 0)
        io.agents[0]["instructions"] += "\n" + qa_paths.MATRIX_DEPS_MARKER
        self.assertGreater(dispatch(io)["dispatched"], 0)

    def test_wait_fixture_is_immediately_replaced_once_private_playtest_is_supported(self):
        focus = dict(path(PATH_ID), profile="creator")
        io = catalog([focus], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += (
            "\n" + qa_paths.ISOLATED_MARKER
            + "\n" + qa_paths.FIXED_MARKER
            + "\n" + qa_paths.PRIVATE_PLAYTEST_MARKER
            + "\n" + qa_paths.MATRIX_DEPS_MARKER
        )
        # First dispatch creates the issue and assigns it.
        first = dispatch(io)
        self.assertGreater(first["dispatched"], 0)
        issue = next(i for i in io.issues.values() if FEATURE in (i.get("description") or ""))
        ticket = issue["metadata"]["mtw_ticket"]
        # Simulate a prior wait_fixture without supplemental_case and a future retry_at.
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
        self.assertIn(qa_paths.PRIVATE_PLAYTEST_MARKER, text)
        self.assertIn("--case private-playtest --expected-sha DEPLOYED_SHA", text)
        self.assertIn("playtest_proof", text)
        self.assertIn("pending_review", text)

        item = {
            "identifier": "DOKI-682",
            "creator_type": "agent",
            "metadata": {"mtw_native_scope": "scope1"},
            "description": (
                "MTW_QA_SESSION scope1 s1\n"
                'MTW_QA_PATH {"id":"private-playtest","profile":"creator","requires":[]}\n'
                "- 功能 ID：`creator-deck-editor-draft-recovery`\n"
                "**实测路径**：作者试玩未发布的修改\n## 通过条件\n"
            ),
        }
        claim = {"role": "qa", "qa_paths": 1, "supplemental_case": CASE}
        guide = instructions.doki_qa_guide(item, claim, "scope1", Path("/repo"), Path("/scripts"))
        self.assertIn("--case private-playtest --expected-sha DEPLOYED_SHA", guide)
        self.assertIn("playtest_proof", guide)

    def test_isolated_runner_configuration_and_proof_validation(self):
        self.assertIn(CASE, isolated_qa.BACKEND_ONLY_MATRICES)
        self.assertEqual(len(isolated_qa.FIXED_CASES[CASE]), 11)
        self.assertEqual(
            isolated_qa.PYTEST[CASE],
            [
                *("test_playtest_entry.py::" + name for name in isolated_qa.PRIVATE_PLAYTEST_UPSTREAM_NODES),
                "test_mtw_private_playtest.py",
            ],
        )
        self.assertNotIn(CASE, isolated_qa.VITEST)

        valid_rows = [
            {
                "case": "content_and_save_isolation",
                "playtest_entry_status": 200,
                "draft_bootstrap_status": 200,
                "published_bootstrap_status": 200,
                "draft_revision_ahead_of_published": True,
                "playtest_hidden_from_public_packs": True,
                "playtest_hidden_from_library": True,
                "outsider_entry_status": 403,
                "outsider_bootstrap_status": 403,
                "guest_entry_status": 404,
                "pending_review_author_status": 404,
            },
            {
                "case": "permissions_and_fault_recovery",
                "viewer_initial_status": 200,
                "publish_denied_status": 403,
                "unpublish_denied_status": 403,
                "restore_denied_status": 403,
                "revoked_entry_status": 403,
                "revoked_bootstrap_status": 403,
                "saves_unchanged_after_revoke_and_fault": True,
                "pack_unchanged_after_denied_writes_and_fault": True,
                "fault_status": 500,
                "recovered_draft_status": 200,
                "recovered_published_status": 200,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            proof = Path(tmp) / "private-playtest-proof.ndjson"
            proof.write_text("\n".join(json.dumps(r) for r in valid_rows) + "\n", encoding="utf8")
            parsed = isolated_qa._validate_private_playtest_proof(proof)
            self.assertEqual(set(parsed), {"content_and_save_isolation", "permissions_and_fault_recovery"})

            # Reject tampered status or missing section.
            bad = dict(valid_rows[0], outsider_entry_status=200)
            proof.write_text(json.dumps(bad) + "\n" + json.dumps(valid_rows[1]) + "\n", encoding="utf8")
            with self.assertRaises(ValueError):
                isolated_qa._validate_private_playtest_proof(proof)

            proof.write_text(json.dumps(valid_rows[0]) + "\n", encoding="utf8")
            with self.assertRaises(ValueError):
                isolated_qa._validate_private_playtest_proof(proof)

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
                    for name in isolated_qa.PRIVATE_PLAYTEST_CASES
                )
                report.write_text(f"<testsuite>{cases}</testsuite>", encoding="utf8")
                proof_path = Path(env["MTW_PRIVATE_PLAYTEST_PROOF"])
                rows = [
                    {
                        "case": "content_and_save_isolation",
                        "playtest_entry_status": 200,
                        "draft_bootstrap_status": 200,
                        "published_bootstrap_status": 200,
                        "draft_revision_ahead_of_published": True,
                        "playtest_hidden_from_public_packs": True,
                        "playtest_hidden_from_library": True,
                        "outsider_entry_status": 403,
                        "outsider_bootstrap_status": 403,
                        "guest_entry_status": 404,
                        "pending_review_author_status": 404,
                    },
                    {
                        "case": "permissions_and_fault_recovery",
                        "viewer_initial_status": 200,
                        "publish_denied_status": 403,
                        "unpublish_denied_status": 403,
                        "restore_denied_status": 403,
                        "revoked_entry_status": 403,
                        "revoked_bootstrap_status": 403,
                        "saves_unchanged_after_revoke_and_fault": True,
                        "pack_unchanged_after_denied_writes_and_fault": True,
                        "fault_status": 500,
                        "recovered_draft_status": 200,
                        "recovered_published_status": 200,
                    },
                ]
                proof_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf8")
                return mock.Mock(returncode=0, stdout=b"11 passed\n")

            with mock.patch.object(isolated_qa, "run", side_effect=fake_run):
                details = isolated_qa.run_backend(CASE, backend, Path("python"), {})

            self.assertTrue((backend / "tests/test_mtw_private_playtest.py").is_file())
            self.assertEqual(details["pytest"], 11)
            self.assertEqual(details["network"], "denied")
            self.assertEqual(details["subprocess"], "denied")
            self.assertEqual(details["sqlite"], "sandbox_only")
            self.assertTrue(details["supplemental_only"])
            self.assertFalse(details["browser_verified"])
            self.assertIn("playtest_proof", details)
            self.assertEqual(details["playtest_proof"]["content_and_save_isolation"]["outsider_entry_status"], 403)
            self.assertEqual(details["playtest_proof"]["permissions_and_fault_recovery"]["publish_denied_status"], 403)
            self.assertIn("tests/test_playtest_entry.py::test_entry_rechecks_membership_and_preserves_account_avatar_and_save_isolation", captured["args"])
            self.assertIn("tests/test_mtw_private_playtest.py", captured["args"])


if __name__ == "__main__":
    unittest.main()
