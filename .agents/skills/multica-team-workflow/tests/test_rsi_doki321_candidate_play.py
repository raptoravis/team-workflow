from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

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


def _start_mock_server(routes: dict[str, tuple[int, dict | str]]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, payload = routes.get(self.path, (404, {"detail": "not found"}))
            if status in (301, 302, 307, 308):
                self.send_response(status)
                self.send_header("Location", str(payload))
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8") if isinstance(payload, dict) else str(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, httpd.server_address[1], thread


class Doki321CandidatePlayAuthorizationTests(unittest.TestCase):
    def test_authorize_doki_321_candidate_play_enforces_ticket_run_slot2_lease_tree_and_doctor(self):
        sha = "d" * 40
        run_id = "01a2bd54-5212-70ad-a67b-579185c61a32"
        ticket = "1798472748.59b399d64d4f42c09234caab07aef6e6.verify.verify-agent"
        cand_raw = (
            f"1798448206.34e97dd26baf466ab616651d1750ccf9.dev.3d5dead1-e77b-4ff9-8bb4-f459a617dc67"
            f":{iq.DOKI_321_BASE}:{iq.DOKI_321_BASE}:-:-:{iq.DOKI_321_TREE}"
        )
        review_input = f"1798448841.6034e8ca1f624e2db3ed68c8b499517f.review.ca910ba5-9e3e-436c-837b-499375f5b210:{cand_raw}"
        changed_files = list(iq.DOKI_321_CHANGED_FILES)
        stack_run_id = "verify-0123456789"

        be_routes = {
            "/api/health": (200, {"ok": True}),
            "/api/_verify/meta": (200, {"run_id": stack_run_id, "head_sha": iq.DOKI_321_BASE}),
        }
        fe_routes = {
            "/api/health": (200, {"ok": True}),
            "/api/_verify/meta": (200, {"run_id": stack_run_id, "head_sha": iq.DOKI_321_BASE}),
        }
        be_srv, be_port, be_thread = _start_mock_server(be_routes)
        fe_srv, fe_port, fe_thread = _start_mock_server(fe_routes)
        try:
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
                wt = wt_root / f"mtw-issues-{scope}" / "doki-321-refresh-home-save-goal"
                next_dist_dir = f".next-{stack_run_id}"
                (wt / "frontend" / next_dist_dir).mkdir(parents=True)
                (home / "project-rsi-binding.json").write_text(json.dumps({"daemon": "daemon-1"}), encoding="utf-8")

                snap_root = root / "server"
                snap = snap_root / "snapshots" / sha
                snap.mkdir(parents=True)
                (snap / ".mtw-snapshot-ready").write_text(sha, encoding="ascii")

                state_dir = root / "verify-state"
                state_dir.mkdir()
                stack_data = {
                    "format": "dokiworlds-verify-stack-v1",
                    "run_id": stack_run_id,
                    "repo_dir": str(wt),
                    "head_sha": iq.DOKI_321_BASE,
                    "state_dir": str(state_dir),
                    "backend_pid": 41001,
                    "frontend_pid": 41002,
                    "backend_port": be_port,
                    "frontend_port": fe_port,
                    "backend_url": f"http://127.0.0.1:{be_port}",
                    "frontend_url": f"http://127.0.0.1:{fe_port}",
                    "next_dist_dir": next_dist_dir,
                }
                (state_dir / "stack.json").write_text(json.dumps(stack_data), encoding="utf-8")

                ws_record = {
                    "version": 1,
                    "scope": scope,
                    "issue": iq.DOKI_321_ISSUE,
                    "path": str(wt),
                    "common_dir": str(common),
                    "daemon_id": "daemon-1",
                    "dev_runtime_id": "rt-1",
                    "branch": "mtw/doki-321-refresh-home-save-goal",
                    "base_sha": iq.DOKI_321_BASE,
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
                    "id": iq.DOKI_321_ISSUE,
                    "identifier": "DOKI-321",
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
                    "issue_id": iq.DOKI_321_ISSUE,
                    "workspace_id": "ws-1",
                }
                managed_fe_port = max(fe_port, be_port) + 100
                managed_be_port = managed_fe_port + 1
                request = {
                    "action": "doki_321_candidate_play",
                    "issue": iq.DOKI_321_ISSUE,
                    "run": run_id,
                    "repo": str(repo),
                    "sha": sha,
                    "slot": 2,
                    "saveSlot": 2,
                    "user": "42",
                    "origin": f"http://127.0.0.1:{managed_fe_port}",
                    "lease": "a" * 32,
                    "pid": 1234,
                    "stateDir": str(state_dir),
                    "baseSha": iq.DOKI_321_BASE,
                    "tree": iq.DOKI_321_TREE,
                    "nonce": "e" * 64,
                }
                inst = {
                    "sha": sha,
                    "frontend_port": managed_fe_port,
                    "backend_port": managed_be_port,
                    "snapshot_dir": str(snap),
                }
                version_info = {"mode": "local", "deployed_sha": sha, "catalog_sha": sha}

                def fake_git(path, *args):
                    if args == ("rev-parse", "--path-format=absolute", "--git-common-dir"):
                        return str(common)
                    if args == ("branch", "--show-current"):
                        return "mtw/doki-321-refresh-home-save-goal"
                    if args == ("rev-parse", "HEAD"):
                        return iq.DOKI_321_BASE
                    if args == ("cat-file", "-t", iq.DOKI_321_TREE):
                        return "tree"
                    if args[:3] == ("diff", "--cached", "--name-only"):
                        return ""
                    if args == ("diff", "--name-only", "--"):
                        return ""
                    if args[:2] == ("ls-files", "--others"):
                        return ""
                    if args[:3] == ("diff", "--name-only", "--no-renames"):
                        return "\n".join(changed_files)
                    if args == ("merge-base", iq.DOKI_321_BASE, sha):
                        return iq.DOKI_321_BASE
                    if args[:4] == ("diff", "--name-only", iq.DOKI_321_BASE, sha):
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
                    patch.object(server, "_pid_alive", side_effect=lambda p: p in (41001, 41002)),
                    patch.object(iq, "repository_id", return_value=iq.DOKI),
                    patch.object(iq, "git", side_effect=fake_git),
                    patch.object(iq, "qa_versions", return_value=version_info),
                    patch.object(doki_story, "verify_slot") as slot_mock,
                    patch.object(api, "cli", return_value=[active_run]),
                    patch("dispatch_runtime.verify_worker_claim",
                          return_value=(item, meta, claim, {"mtw:verify:stage-1"}, run_id)) as claim_mock,
                ):
                    result = iq.authorize_doki_321_candidate_play(request)
                    self.assertEqual(result["issue"], iq.DOKI_321_ISSUE)
                    self.assertEqual(result["slot"], 2)
                    self.assertEqual(result["saveSlot"], 2)
                    self.assertEqual(result["title"], iq.DOKI_321_TITLE)
                    self.assertEqual(result["tree"], iq.DOKI_321_TREE)
                    self.assertEqual(result["origin"], f"http://127.0.0.1:{fe_port}")
                    self.assertEqual(result["stackRunId"], stack_run_id)
                    self.assertTrue(result["doctor"]["healthy"])
                    slot_mock.assert_called_once_with(request)
                    self.assertEqual(claim_mock.call_args.kwargs["roles"], ("verify",))
                    self.assertEqual(claim_mock.call_args.kwargs["stage"], "mtw:verify:stage-1")
                    self.assertTrue(claim_mock.call_args.kwargs["forbid_result"])
                    self.assertEqual(claim_mock.call_args.kwargs["expected_run_id"], run_id)

                    # Reject out-of-scope request mutations.
                    for mutation in (
                        {"action": "pinned_replay"},
                        {"issue": iq.DOKI_330_ISSUE},
                        {"slot": 1},
                        {"slot": True},
                        {"saveSlot": 1},
                        {"saveSlot": True},
                        {"baseSha": "0" * 40},
                        {"tree": "0" * 40},
                        {"pid": 9999},
                        {"lease": "f" * 32},
                        {"origin": "https://dev.aimeng.ai"},
                        {"stateDir": str(wt)},
                        {"stateDir": str(repo)},
                        {"extra": "forbidden"},
                    ):
                        with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                            iq.authorize_doki_321_candidate_play(request | mutation)

                    # Reject forbidden environment overrides.
                    for bad_env in (
                        {"MTW_DOKI_QA_ORIGIN": f"http://127.0.0.1:{managed_fe_port}"},
                        {"MTW_DOKI_LOCAL_SERVER_DIR": tmp},
                        {"MULTICA_TASK_ID": "00000000-0000-0000-0000-000000000000"},
                    ):
                        with self.subTest(bad_env=bad_env), patch.dict(os.environ, bad_env), self.assertRaises(ValueError):
                            iq.authorize_doki_321_candidate_play(request)

                    # Reject slot lock loss, unready preflight, or dead stack PIDs.
                    with patch.object(doki_story, "verify_slot", side_effect=ValueError("slot lost")), self.assertRaises(ValueError):
                        iq.authorize_doki_321_candidate_play(request)
                    with patch.dict(meta, {"mtw_native_preflight": json.dumps({"ticket": ticket, "status": "blocked", "agent": "verify-agent"})}), self.assertRaises(ValueError):
                        iq.authorize_doki_321_candidate_play(request)
                    with patch.object(server, "_pid_alive", return_value=False), self.assertRaises(ValueError):
                        iq.authorize_doki_321_candidate_play(request)

                    # Reject stack port collision with managed local server.
                    colliding_inst = dict(inst, frontend_port=fe_port)
                    with patch.object(server, "_read_state_checked", return_value={"instances": {sha: colliding_inst}}), \
                         self.assertRaises(ValueError):
                        iq.authorize_doki_321_candidate_play(request | {"origin": f"http://127.0.0.1:{fe_port}"})

                    # Reject Doctor frontend/backend ownership mismatch or redirect.
                    fe_routes["/api/_verify/meta"] = (200, {"run_id": "verify-wrong00000", "head_sha": iq.DOKI_321_BASE})
                    with self.assertRaises(ValueError):
                        iq.authorize_doki_321_candidate_play(request)
                    fe_routes["/api/_verify/meta"] = (302, "http://127.0.0.1:9999/steal")
                    with self.assertRaises(Exception):
                        iq.authorize_doki_321_candidate_play(request)
                    fe_routes["/api/_verify/meta"] = (200, {"run_id": stack_run_id, "head_sha": iq.DOKI_321_BASE})
        finally:
            be_srv.shutdown()
            be_srv.server_close()
            be_thread.join(timeout=5)
            fe_srv.shutdown()
            fe_srv.server_close()
            fe_thread.join(timeout=5)

    def test_verify_instructions_document_doki_321_candidate_play_and_preserve_doki_330(self):
        from verify_recipes import select
        generic = instructions.template("multica-verifybot-gatekeeper")
        self.assertNotIn("openDoki321CandidatePlay", generic)
        recipe, = select(iq.DOKI, "dev", dict(id=iq.DOKI_321_ISSUE), "mtw:verify:stage-1",
                         dict(base=iq.DOKI_321_BASE, tree=iq.DOKI_321_TREE))
        text = recipe["instructions"]
        self.assertNotIn("verifyDoki330PinnedDraft", text)
        for token in (
            "openDoki321CandidatePlay",
            iq.DOKI_321_TREE,
            iq.DOKI_321_TITLE,
            "槽位 2",
            "readOriginalSaveSummary",
            "actionReceipts",
        ):
            self.assertIn(token, text)


if __name__ == "__main__":
    unittest.main()
