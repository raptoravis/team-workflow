"""Account-profile isolated runner dispatch, guard, and proof contracts."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


def _full_proof_lines():
    return [
        json.dumps({
            "case": "upload_and_relogin_persistence",
            "initial_me_status": 200,
            "upload_png_status": 200,
            "upload_webp_status": 200,
            "logout_status": 204,
            "me_after_logout_status": 401,
            "relogin_me_status": 200,
            "relogin_avatar_persisted": True,
            "initial_avatar_url": "https://cdn.test/avatars/100001/first.png",
            "updated_avatar_url": "https://cdn.test/avatars/100001/second.webp",
            "user_id": "100001",
            "email": "mtw-account-profile-1@e2e.dokiworlds.local",
        }),
        json.dumps({
            "case": "upload_failures_preserve_previous_avatar",
            "bad_type_status": 400,
            "oversized_status": 400,
            "unauth_status": 401,
            "oss_unavailable_status": 503,
            "recovered_status": 200,
            "original_preserved_on_all_failures": True,
            "recovered_changed_avatar": True,
        }),
        json.dumps({
            "case": "relogin_and_cross_account_isolation",
            "account_b_avatar_clean": True,
            "account_a_relogin_restored": True,
            "distinct_users": True,
        }),
    ]


class AccountProfileIsolation(unittest.TestCase):
    def test_scoped_supplemental_binding_only_matches_account_profile(self):
        fid = "account-settings-privacy"
        profile = path("account-profile")
        self.assertEqual(
            qa_paths.supplemental_case(fid, profile, []),
            isolated_qa.ACCOUNT_PROFILE,
        )
        self.assertIsNone(qa_paths.isolated_case(fid, profile, []))
        for other in ("privacy-consent-switches", "verified-session-retry-abort", "email-login", "google-login", "route-recovery"):
            self.assertIsNone(qa_paths.supplemental_case(fid, path(other), []))
        self.assertIsNone(qa_paths.supplemental_case("other-feature", profile, []))
        for extra in ("ops_write", "admin", "paid", "free_story", "login_flow"):
            self.assertIsNone(qa_paths.supplemental_case(fid, profile, [extra]))

    def test_worker_requires_explicit_account_profile_capability_and_unblocks_wait_guard(self):
        fid = "account-settings-privacy"
        profile = path("account-profile")
        io = catalog([profile], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
        blocked = dispatch(io)
        self.assertEqual(blocked["dispatched"], 0, blocked)
        self.assertEqual(
            blocked["qa_gaps"][f"{fid}/account-profile"],
            ["isolated_qa:account-profile"],
        )

        # Simulate an existing wait_guard-backed-off issue like DOKI-465 once worker is upgraded.
        io.agents[0]["instructions"] += "\n" + qa_paths.ACCOUNT_PROFILE_MARKER
        first = dispatch(io)
        self.assertEqual(first["dispatched"], 1, first)
        item, = sessions(io)
        meta = item["metadata"]
        old_ticket = meta["mtw_ticket"]
        prior_claim = json.loads(meta["mtw_native_claim"])
        prior_claim.pop("isolated_case", None)
        meta["mtw_native_claim"] = json.dumps(prior_claim)
        meta["mtw_consumed"] = old_ticket
        meta["mtw_result"] = old_ticket + ":wait_guard"
        meta["mtw_qa_retry"] = json.dumps(dict(
            ticket=old_ticket,
            reason="wait_guard",
            count=7,
            retry_at=int(io.now().timestamp()) + 86400,
        ))
        item.update(status="todo", assignee_id=None)
        io.runs[item["id"]][0]["status"] = "completed"

        requeued = dispatch(io)
        self.assertEqual(requeued["dispatched"], 1, requeued)
        new_claim = json.loads(meta["mtw_native_claim"])
        self.assertNotEqual(new_claim["ticket"], old_ticket)
        self.assertNotIn("isolated_case", new_claim)

    def test_runner_rejects_unpinned_remote_and_mixed_cases(self):
        case = isolated_qa.ACCOUNT_PROFILE
        sha = "a" * 40
        for mode, pin, cases in (
            ("local", None, [case]),
            ("remote", sha, [case]),
            ("local", sha, [case, "billing"]),
        ):
            with patch.object(isolated_qa, "versions", return_value=dict(mode=mode, catalog_sha=sha, deployed_sha=sha)):
                with self.assertRaises(ValueError):
                    isolated_qa.execute(Path("."), cases, expected_sha=pin)

    def test_proof_validator_accepts_complete_proof_and_rejects_partial_or_failed_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            proof_path = Path(tmp) / "proof.ndjson"
            proof_path.write_text("\n".join(_full_proof_lines()) + "\n", encoding="utf8")
            parsed = isolated_qa._validate_account_profile_proof(proof_path)
            self.assertEqual(parsed["upload_and_relogin_persistence"]["relogin_avatar_persisted"], True)
            self.assertEqual(parsed["upload_failures_preserve_previous_avatar"]["oss_unavailable_status"], 503)

            bad_rows = [json.loads(line) for line in _full_proof_lines()]
            bad_rows[1]["original_preserved_on_all_failures"] = False
            proof_path.write_text("\n".join(json.dumps(r) for r in bad_rows) + "\n", encoding="utf8")
            with self.assertRaises(ValueError):
                isolated_qa._validate_account_profile_proof(proof_path)

    @with_handbook
    def test_instructions_expose_marker_and_keep_auth_guard_intact(self):
        text = instructions.doki_qa_instructions(
            {"repository": "github.com/raptoravis/dokiworlds", "branch": "dev"},
            Path("/repo"),
            Path("/scripts"),
        )
        self.assertIn(qa_paths.ACCOUNT_PROFILE_MARKER, text)
        self.assertIn("--case account-profile --expected-sha DEPLOYED_SHA", text)
        self.assertIn("不要放宽普通浏览器 /api/auth 写守卫", text)


if __name__ == "__main__":
    unittest.main()
