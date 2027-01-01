import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import doki_local_server as server
import doki_story
import instructions
import isolated_qa as iq
import multica_api as api
import native_contract as contract


def _write_cache_entry(snapshot: Path, key: str, data: bytes, *, lad: str) -> str:
    path = iq._release_cache_path(snapshot, key, local_app_data=lad)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data)
    path.write_bytes(digest.digest() + data)
    return digest.hexdigest()


def _make_source_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class Doki330PinnedReplayTests(unittest.TestCase):
    def test_load_pinned_release_snapshot_verifies_digests_baseline_and_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            snap = root / "snap"
            snap.mkdir()
            lad = str(root / "lad")
            pack_id = iq.DOKI_330_PACK_ID
            ver_id = iq.DOKI_330_VERSION_ID
            content_hash = "c" * 64
            pack_bytes = json.dumps({"packId": pack_id, "contentHash": content_hash}).encode("utf-8")
            assets_bytes = json.dumps({"packId": pack_id, "assets": {}}).encode("utf-8")
            ckpt_bytes = json.dumps({"packId": pack_id, "stages": {}}).encode("utf-8")
            source_bytes = _make_source_zip({"authoring-checkpoint.json": ckpt_bytes, "pack.yaml": b"id: test\n"})

            sha_pack = _write_cache_entry(snap, f"packs/{pack_id}/releases/{ver_id}/pack.json", pack_bytes, lad=lad)
            sha_src = _write_cache_entry(snap, f"packs/{pack_id}/releases/{ver_id}/source.zip", source_bytes, lad=lad)
            sha_assets = _write_cache_entry(snap, f"packs/{pack_id}/releases/{ver_id}/assets.json", assets_bytes, lad=lad)
            baseline = hashlib.sha256(
                json.dumps([ver_id, sha_src, sha_pack, sha_assets],
                           ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()

            blobs, hashes = iq.load_pinned_release_snapshot(
                snap, pack_id=pack_id, version_id=ver_id,
                expected_baseline=baseline, expected_content_hash=content_hash, local_app_data=lad,
            )
            self.assertEqual(blobs["pack.json"], pack_bytes)
            self.assertEqual(hashes["baseline"], baseline)
            self.assertEqual(hashes["contentHash"], content_hash)
            self.assertEqual(hashes["checkpointSha256"], hashlib.sha256(ckpt_bytes).hexdigest())

            # Reject arbitrary pack/version and hash mismatches.
            for kwargs in (
                dict(pack_id="proj_other0000000000"),
                dict(version_id="pv_other0000000000000000000000000000"),
                dict(expected_baseline="0" * 64),
                dict(expected_content_hash="f" * 64),
            ):
                params = dict(pack_id=pack_id, version_id=ver_id,
                              expected_baseline=baseline, expected_content_hash=content_hash, local_app_data=lad)
                params.update(kwargs)
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    iq.load_pinned_release_snapshot(snap, **params)

            # Reject corrupted cache file header digest.
            pack_cache = iq._release_cache_path(snap, f"packs/{pack_id}/releases/{ver_id}/pack.json", local_app_data=lad)
            raw = bytearray(pack_cache.read_bytes())
            raw[-1] ^= 0xFF
            pack_cache.write_bytes(bytes(raw))
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                iq.load_pinned_release_snapshot(
                    snap, pack_id=pack_id, version_id=ver_id,
                    expected_baseline=baseline, expected_content_hash=content_hash, local_app_data=lad,
                )

            # Reject source archive missing authoring-checkpoint.json.
            _write_cache_entry(snap, f"packs/{pack_id}/releases/{ver_id}/pack.json", pack_bytes, lad=lad)
            bad_src = _make_source_zip({"pack.yaml": b"id: test\n"})
            sha_bad_src = _write_cache_entry(snap, f"packs/{pack_id}/releases/{ver_id}/source.zip", bad_src, lad=lad)
            bad_baseline = hashlib.sha256(
                json.dumps([ver_id, sha_bad_src, sha_pack, sha_assets],
                           ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            with self.assertRaisesRegex(ValueError, "authoring-checkpoint.json"):
                iq.load_pinned_release_snapshot(
                    snap, pack_id=pack_id, version_id=ver_id,
                    expected_baseline=bad_baseline, expected_content_hash=content_hash, local_app_data=lad,
                )

    def test_authorize_doki_330_pinned_enforces_ticket_run_slot_lease_and_tree(self):
        sha = "d" * 40
        run_id = "01a2bcf2-11b4-7901-ba5f-85537fcfdee4"
        ticket = "1798466304.a1d831c37e3049d7a4eb7f842c5e22e4.verify.verify-agent"
        cand_raw = (
            f"1798450532.61cd32f78f6d496db9e3d24678bfddda.dev.3d5dead1-e77b-4ff9-8bb4-f459a617dc67"
            f":{iq.DOKI_330_BASE}:{iq.DOKI_330_BASE}:-:-:{iq.DOKI_330_TREE}"
        )
        review_input = f"1798451731.c69bb047ebf1483c916c15630c6522aa.review.ca910ba5-9e3e-436c-837b-499375f5b210:{cand_raw}"
        changed_files = [
            "backend/app/creator/library/v3_framework_editing.py",
            "backend/tests/creator/test_v3_framework_preserves_draft_edits.py",
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            common = repo / ".git"
            common.mkdir()
            wt_root = root / "worktrees"
            state = {
                "repository": iq.DOKI,
                "branch": "dev",
                "workspace": "ws-1",
                "project": "proj-1",
                "control_issue": "ctrl-1",
                "repo_dir": str(repo),
                "worktree_root": str(wt_root),
                "verify": ["verify-agent"],
            }
            scope = contract.scope_digest(state)
            wt = wt_root / f"mtw-issues-{scope}" / "doki-330-v3-framework-save"
            wt.mkdir(parents=True)
            (home / "project-rsi-binding.json").write_text(json.dumps({"daemon": "daemon-1"}), encoding="utf-8")

            snap_root = root / "server"
            snap = snap_root / "snapshots" / sha
            snap.mkdir(parents=True)
            (snap / ".mtw-snapshot-ready").write_text(sha, encoding="ascii")

            ws_record = {
                "version": 1,
                "scope": scope,
                "issue": iq.DOKI_330_ISSUE,
                "path": str(wt),
                "common_dir": str(common),
                "daemon_id": "daemon-1",
                "dev_runtime_id": "rt-1",
                "branch": "mtw/doki-330-v3-framework-save",
                "base_sha": iq.DOKI_330_BASE,
                "state": "ready",
            }
            meta = {
                "mtw_native_scope": scope,
                "mtw_candidate": cand_raw,
                "mtw_candidate_files": json.dumps({"candidate": cand_raw, "files": changed_files}),
                "mtw_review_input": review_input,
                "mtw_reviewed": review_input,
                "mtw_native_preflight": json.dumps({"ticket": ticket, "status": "ready", "agent": "verify-agent"}),
                "mtw_issue_workspace": json.dumps(ws_record),
            }
            item = {
                "id": iq.DOKI_330_ISSUE,
                "identifier": "DOKI-330",
                "workspace_id": "ws-1",
                "project_id": "proj-1",
                "labels": [],
                "metadata": meta,
            }
            claim = {
                "agent": "verify-agent",
                "role": "verify",
                "stage": "mtw:verify:stage-1",
                "ticket": ticket,
                "run_id": run_id,
                "input": review_input,
            }
            active_run = {
                "id": run_id,
                "status": "running",
                "agent_id": "verify-agent",
                "issue_id": iq.DOKI_330_ISSUE,
                "workspace_id": "ws-1",
            }
            request = {
                "action": "pinned_replay",
                "issue": iq.DOKI_330_ISSUE,
                "run": run_id,
                "repo": str(repo),
                "sha": sha,
                "slot": 1,
                "user": "42",
                "origin": "http://127.0.0.1:35178",
                "lease": "a" * 32,
                "pid": 1234,
                "packId": iq.DOKI_330_PACK_ID,
                "versionId": iq.DOKI_330_VERSION_ID,
                "baseSha": iq.DOKI_330_BASE,
                "tree": iq.DOKI_330_TREE,
                "baseline": "b" * 64,
                "contentHash": "c" * 64,
                "nonce": "e" * 64,
            }
            inst = {"sha": sha, "frontend_port": 35178, "snapshot_dir": str(snap)}
            version_info = {"mode": "local", "deployed_sha": sha, "catalog_sha": sha}

            def fake_git(path, *args):
                if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
                    return str(common)
                if args == ("branch", "--show-current"):
                    return "mtw/doki-330-v3-framework-save"
                if args == ("rev-parse", "HEAD"):
                    return iq.DOKI_330_BASE
                if args == ("cat-file", "-t", iq.DOKI_330_TREE):
                    return "tree"
                if args[:3] == ("diff", "--cached", "--name-only"):
                    return ""
                if args == ("diff", "--name-only", "--"):
                    return ""
                if args[:2] == ("ls-files", "--others"):
                    return ""
                if args[:3] == ("diff", "--name-only", "--no-renames"):
                    return "\n".join(changed_files)
                if args == ("merge-base", iq.DOKI_330_BASE, sha):
                    return iq.DOKI_330_BASE
                if args[:4] == ("diff", "--name-only", iq.DOKI_330_BASE, sha):
                    return ""
                raise AssertionError(f"unexpected git call: {path} {args}")

            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(server, "installed_home", return_value=home),
                patch.object(server, "_home_state", return_value=state),
                patch.object(server, "server_root", return_value=snap_root),
                patch.object(server, "_read_state_checked", return_value={"instances": {sha: inst}}),
                patch.object(server, "_active_leases", return_value={"a" * 32: {"holder_pid": 1234}}),
                patch.object(server, "_instance_alive", return_value=True),
                patch.object(iq, "repository_id", return_value=iq.DOKI),
                patch.object(iq, "git", side_effect=fake_git),
                patch.object(iq, "qa_versions", return_value=version_info),
                patch.object(doki_story, "verify_slot") as slot_mock,
                patch.object(api, "cli", side_effect=lambda *a: item if a[:2] == ("issue", "get") else [active_run]),
                patch("dispatch_runtime.verify_worker_claim",
                      return_value=(item, meta, claim, {"mtw:verify:stage-1"}, run_id)) as claim_mock,
            ):
                meta["mtw_native_claim"] = json.dumps(claim)
                got_repo, got_wt, got_snap, replay = iq.authorize_doki_330_pinned(request)
                self.assertIsNone(replay)
                self.assertEqual((got_repo, got_wt, got_snap), (repo, wt, snap))
                slot_mock.assert_called_once_with(request)
                self.assertEqual(claim_mock.call_args.kwargs["roles"], ("verify",))
                self.assertEqual(claim_mock.call_args.kwargs["stage"], "mtw:verify:stage-1")
                self.assertTrue(claim_mock.call_args.kwargs["forbid_result"])
                self.assertEqual(claim_mock.call_args.kwargs["expected_run_id"], run_id)

                # Reject every out-of-scope mutation.
                for mutation in (
                    {"action": "other"},
                    {"action": "confirm_pinned_replay"},
                    {"issue": "00000000-0000-0000-0000-000000000000"},
                    {"slot": 2},
                    {"slot": True},
                    {"packId": "proj_other0000000000"},
                    {"versionId": "pv_other0000000000000000000000000000"},
                    {"tree": "0" * 40},
                    {"baseSha": "0" * 40},
                    {"pid": 9999},
                    {"lease": "f" * 32},
                    {"origin": "https://dev.aimeng.ai"},
                    {"extra": "forbidden"},
                ):
                    with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                        iq.authorize_doki_330_pinned(request | mutation)

                for bad_env in (
                    {"MTW_DOKI_QA_ORIGIN": "http://127.0.0.1:35178"},
                    {"MTW_DOKI_LOCAL_SERVER_DIR": tmp},
                    {"MULTICA_TASK_ID": "00000000-0000-0000-0000-000000000000"},
                ):
                    with self.subTest(bad_env=bad_env), patch.dict(os.environ, bad_env), self.assertRaises(ValueError):
                        iq.authorize_doki_330_pinned(request)

                with patch.object(doki_story, "verify_slot", side_effect=ValueError("slot lost")), self.assertRaises(ValueError):
                    iq.authorize_doki_330_pinned(request)

                with patch.dict(meta, {"mtw_native_preflight": json.dumps({"ticket": ticket, "status": "blocked", "agent": "verify-agent"})}), self.assertRaises(ValueError):
                    iq.authorize_doki_330_pinned(request)

                # Use the same active slot but only the retained post-delivery metadata.
                for name in ("mtw_candidate", "mtw_review_input", "mtw_reviewed", "mtw_candidate_files"):
                    meta.pop(name)
                claim["stage"] = "mtw:verify:stage-2"
                meta["mtw_native_claim"] = json.dumps(claim)
                claim_mock.return_value = (item, meta, claim, {claim["stage"]}, run_id)
                key = dict(name=iq.DOKI_330_CASE, head=sha, tree="b"*40)
                target = dict(target=sha, tip=sha, merged="e"*40, base=iq.DOKI_330_BASE, tree=key["tree"],
                              reviewed_tree=iq.DOKI_330_TREE, replay=key)
                receipt = Mock()
                with patch("stage2_acceptance.authorize_replay", return_value=(target, receipt)), \
                        patch.object(iq, "load_pinned_release_snapshot", return_value=({}, {})), \
                        patch.object(iq, "run_doki_330_pinned_replay", return_value={"passed": True}) as run:
                    iq.execute_doki_330_pinned(request)
                    self.assertEqual(run.call_args.kwargs["target"], target)
                    self.assertEqual(receipt.update_replay.call_args.kwargs["phase"], "tested")
                    confirmed = iq.execute_doki_330_pinned(dict(request, action="confirm_pinned_replay"))
                    self.assertEqual(confirmed, dict(confirmed=sha, tree=key["tree"]))
                    self.assertEqual(receipt.update_replay.call_args.kwargs["phase"], "confirm")
                    for field in ("tip", "reviewed_tree", "base"):
                        with patch.dict(target, {field: "f"*40}), self.assertRaises(ValueError):
                            iq.execute_doki_330_pinned(request)
                    run.assert_called_once()
                with patch("stage2_acceptance.authorize_replay", side_effect=ValueError("stale")):
                    with self.assertRaises(ValueError):
                        iq.execute_doki_330_pinned(request)

    def test_replay_extracts_each_authorized_commit_and_reports_its_actual_tree(self):
        self.enterContext(patch.object(iq.qa_sources, "pinned", return_value="# offline replay"))
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            python.parent.mkdir(parents=True)
            python.touch()
            blobs = {f: b"test" for f in ("pack.json", "source.zip", "assets.json")}
            refs = []
            def extract(worktree, path, ref, web):
                refs.append(ref)
                (path / "backend/tests").mkdir(parents=True)
            def run(args, cwd, env, **kwargs):
                report = Path(args[args.index("--junitxml") + 1])
                report.write_text(f'<testsuite><testcase name="{iq.DOKI_330_TEST}"/></testsuite>')
                base = env["MTW_DOKI_330_MODE"] == "base"
                result = dict(putStatus=422 if base else 200, errorCode="creator_v3_framework_invalid",
                              onlyInspectLanternRevealBeatChanged=True, modifiedTransitionRejected422=True,
                              staleBaselineRejected409=True, npcOmitPreservedAfterRecompile=True,
                              npcExplicitClearPersistedAfterRecompile=True)
                Path(env["MTW_DOKI_330_PROOF"]).write_text(json.dumps(result))
                return Mock(returncode=0)
            with patch.object(iq, "extract", side_effect=extract), patch.object(iq, "run", side_effect=run):
                merged, tip = "a"*40, "b"*40
                for sha, tree in ((merged, "c"*40), (tip, "d"*40)):
                    result = iq.run_doki_330_pinned_replay(
                        repo, repo, blobs, {}, expected_baseline="baseline", expected_content_hash="hash",
                        target=dict(target=sha, tree=tree, merged=merged))
                    self.assertEqual(result["verifiedMergedCommit"], merged)
                    self.assertEqual(result["verifiedTarget"], sha)
                    self.assertEqual(result["verifiedTree"], tree)
                    self.assertEqual(result["reviewedCandidateTree"], iq.DOKI_330_TREE)
                self.assertEqual(refs, [iq.DOKI_330_BASE, merged, iq.DOKI_330_BASE, tip])

    def test_verify_instructions_document_doki_330_pinned_replay(self):
        from verify_recipes import select
        generic = instructions.template("multica-verifybot-gatekeeper")
        self.assertNotIn("verifyDoki330PinnedDraft", generic)
        recipe, = select(iq.DOKI, "dev", dict(id=iq.DOKI_330_ISSUE), "mtw:verify:stage-2",
                         dict(base=iq.DOKI_330_BASE, tree=iq.DOKI_330_TREE))
        text = generic + recipe["instructions"]
        for token in (
            "verifyDoki330PinnedDraft",
            iq.DOKI_330_PACK_ID,
            iq.DOKI_330_VERSION_ID,
            iq.DOKI_330_TREE,
            "槽位 1",
            "勿用 reconnect",
            "--action stage2-target",
            "verifiedMergedCommit",
            "verifiedTarget",
            "verifiedTree",
        ):
            self.assertIn(token, text)


if __name__ == "__main__":
    unittest.main()
