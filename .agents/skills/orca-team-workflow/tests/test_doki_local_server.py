"""Tests for doki_local_server.py: same-SHA lease sharing/reuse, new-SHA coexistence & idle reclaim, and dead-holder pruning."""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

# Import `contracts` first so tests/contracts.py injects scripts/ onto sys.path during standalone runs.
from contracts import valid_sha  # noqa: F401  # isort: skip
import doki_local_server as srv


class DokiLocalServerTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "local-server"
        self.lock_dir = Path(temp.name).resolve() / "locks"
        self.repo = Path(temp.name).resolve() / "repo"
        self.repo.mkdir()
        env_patcher = patch.dict(os.environ, {"OTW_LOCK_ROOT": str(self.lock_dir)})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.sha1 = "a" * 40
        self.sha2 = "b" * 40
        self.started: list[tuple[str, int, int, int]] = []
        self.stopped: list[int] = []
        self.alive_pids: set[int] = set()
        self.next_pid = 41000

    def _start_stub(self, root, sha, snapshot, python_exe, fp, bp):
        pid = self.next_pid
        self.next_pid += 1
        self.alive_pids.add(pid)
        self.started.append((sha, fp, bp, pid))
        return pid

    def _terminate_stub(self, pid):
        self.stopped.append(pid)
        self.alive_pids.discard(pid)

    def _prepare_snap_stub(self, r: Path, repo: Path, s: str) -> Path:
        dest = r / "snapshots" / s
        dest.mkdir(parents=True, exist_ok=True)
        (dest / ".otw-snapshot-ready").write_text(s, encoding="ascii")
        return dest

    def _run_ensure(self, sha: str, *, holder_pid: int = 99999, now: float = 1000.0):
        self.alive_pids.add(holder_pid)
        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv, "_health_ok", return_value=True),
            patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or sha, "available": True}),
            patch.object(srv, "_prepare_snapshot", side_effect=self._prepare_snap_stub),
            patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"),
            patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"),
            patch.object(srv, "_run_frontend_predev"),
            patch.object(srv, "_start_supervisor", side_effect=self._start_stub),
            patch.object(srv, "_wait_for_ready"),
            patch.object(srv, "_port_available", return_value=True),
            patch.object(srv.time, "time", return_value=now),
        ):
            return srv.ensure(self.repo, sha, holder_pid=holder_pid, root_override=self.root)

    def test_same_sha_is_shared_and_reused_across_concurrent_leases(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        self.assertFalse(first["reused"])
        self.assertEqual(len(self.started), 1)

        second = self._run_ensure(self.sha1, holder_pid=50002, now=1005.0)
        self.assertTrue(second["reused"])
        self.assertEqual(second["origin"], first["origin"])
        self.assertEqual(second["backend_url"], first["backend_url"])
        self.assertNotEqual(second["lease_id"], first["lease_id"])
        self.assertEqual(len(self.started), 1)

        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv.time, "time", return_value=1010.0),
        ):
            self.assertTrue(srv.release(first["lease_id"], root_override=self.root))
            state = srv._load_state(self.root)
            self.assertEqual(list(state["instances"][self.sha1]["leases"]), [second["lease_id"]])
            self.assertEqual(self.stopped, [])

    def test_two_concurrent_threads_during_slow_cold_start_share_single_instance_and_status_stays_unblocked(self):
        self.alive_pids.update({60001, 60002})
        ready_entered = threading.Event()
        allow_ready_finish = threading.Event()
        results: dict[int, dict] = {}
        errors: list[BaseException] = []

        def slow_wait_for_ready(*_args, **_kwargs):
            ready_entered.set()
            if not allow_ready_finish.wait(timeout=5.0):
                raise RuntimeError("timed out waiting for test barrier")

        def worker(idx: int, holder: int):
            try:
                res = srv.ensure(self.repo, self.sha1, holder_pid=holder, root_override=self.root)
                results[idx] = res
            except BaseException as exc:
                errors.append(exc)

        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv, "_health_ok", return_value=True),
            patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or self.sha1, "available": True}),
            patch.object(srv, "_prepare_snapshot", side_effect=self._prepare_snap_stub),
            patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"),
            patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"),
            patch.object(srv, "_run_frontend_predev"),
            patch.object(srv, "_start_supervisor", side_effect=self._start_stub),
            patch.object(srv, "_wait_for_ready", side_effect=slow_wait_for_ready),
            patch.object(srv, "_port_available", return_value=True),
        ):
            t1 = threading.Thread(target=worker, args=(1, 60001))
            t2 = threading.Thread(target=worker, args=(2, 60002))
            t1.start()
            self.assertTrue(ready_entered.wait(timeout=5.0))
            t2.start()
            time.sleep(0.12)
            # While t1 holds _prepare_lock inside _wait_for_ready, status() must NOT block on _state_lock!
            t0 = time.monotonic()
            live_status = srv.status(root_override=self.root)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertIn(self.sha1, live_status["instances"])

            allow_ready_finish.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(self.started), 1)
        self.assertEqual({results[1]["reused"], results[2]["reused"]}, {False, True})
        self.assertEqual(results[1]["origin"], results[2]["origin"])
        self.assertNotEqual(results[1]["lease_id"], results[2]["lease_id"])

    def test_failed_startup_cleans_up_instance_process_and_snapshot_and_temp_env_preserved(self):
        with patch.dict(os.environ, {"TEMP": "/tmp/custom-temp", "TMP": "/tmp/custom-tmp", "TMPDIR": "/tmp/custom-tmpdir"}):
            cleaned_env = srv._clean_tool_env()
            self.assertEqual(cleaned_env.get("TEMP"), "/tmp/custom-temp")
            self.assertEqual(cleaned_env.get("TMP"), "/tmp/custom-tmp")
            self.assertEqual(cleaned_env.get("TMPDIR"), "/tmp/custom-tmpdir")

        self.alive_pids.add(70001)
        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv, "_prepare_snapshot", side_effect=self._prepare_snap_stub),
            patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"),
            patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"),
            patch.object(srv, "_run_frontend_predev"),
            patch.object(srv, "_start_supervisor", side_effect=self._start_stub),
            patch.object(srv, "_wait_for_ready", side_effect=RuntimeError("readiness boom")),
            patch.object(srv, "_port_available", return_value=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "readiness boom"):
                srv.ensure(self.repo, self.sha1, holder_pid=70001, root_override=self.root)

        self.assertEqual(len(self.started), 1)
        self.assertIn(self.started[0][3], self.stopped)
        self.assertFalse((self.root / "snapshots" / self.sha1).exists())
        self.assertEqual(srv._load_state(self.root)["instances"], {})

    def test_isolated_backend_venv_per_hash_and_no_write_fetch_head(self):
        snap1 = self.root / "snapshots" / self.sha1
        (snap1 / "backend").mkdir(parents=True, exist_ok=True)
        (snap1 / "backend" / "pyproject.toml").write_text("[project]\nname='a'\n", encoding="utf-8")
        (snap1 / "backend" / "uv.lock").write_text("lock=1\n", encoding="utf-8")
        h1 = srv._sha256_files([snap1 / "backend" / "uv.lock", snap1 / "backend" / "pyproject.toml"])

        stale_venv = self.root / "deps" / "backend-venv-0000000000000000"
        stale_venv.mkdir(parents=True, exist_ok=True)

        def fake_uv_run(cmd, **kwargs):
            venv_target = Path(kwargs["env"]["UV_PROJECT_ENVIRONMENT"])
            py = srv._venv_python(venv_target)
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(srv.shutil, "which", return_value="uv"), patch.object(srv.subprocess, "run", side_effect=fake_uv_run):
            py_exe = srv._ensure_backend_venv(self.root, snap1, self.repo)
        expected_venv = self.root / "deps" / f"backend-venv-{h1[:16]}"
        self.assertEqual(py_exe, srv._venv_python(expected_venv))
        self.assertEqual((expected_venv / "ready.sha256").read_text(encoding="ascii").strip(), h1)

        # Active instance referencing expected_venv preserves it while pruning unreferenced stale_venv!
        srv._prune_backend_venvs(
            self.root,
            {"instances": {self.sha1: {"snapshot_dir": str(snap1), "backend_venv_dir": str(expected_venv)}}},
        )
        self.assertTrue(expected_venv.exists())
        self.assertFalse(stale_venv.exists())

        # _ensure_commit_available passes --no-write-fetch-head
        fetch_calls: list[list[str]] = []

        def fake_git(_repo, *args, **_kw):
            if args[:2] == ("rev-parse", "--git-common-dir"):
                return str(self.repo / ".git")
            if fetch_calls:
                return self.sha1
            raise subprocess.CalledProcessError(1, "git")

        def fake_fetch_run(cmd, **_kw):
            fetch_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(srv, "_git", side_effect=fake_git), patch.object(srv.subprocess, "run", side_effect=fake_fetch_run):
            srv._ensure_commit_available(self.repo, self.sha1)
        self.assertEqual(len(fetch_calls), 1)
        self.assertIn("--no-write-fetch-head", fetch_calls[0])

    def test_new_sha_coexists_with_active_old_sha_and_old_sha_reclaims_when_idle(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        second = self._run_ensure(self.sha2, holder_pid=50002, now=1020.0)
        self.assertNotEqual(first["frontend_port"], second["frontend_port"])
        self.assertNotEqual(first["backend_port"], second["backend_port"])
        self.assertEqual(self.stopped, [])

        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv.time, "time", return_value=1025.0),
        ):
            srv.release(first["lease_id"], root_override=self.root)

        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv, "_health_ok", return_value=True),
            patch.object(srv, "probe_deploy_info", return_value={"branch": "dev", "commit": self.sha2, "available": True}),
            patch.object(srv.time, "time", return_value=1025.0 + srv.STALE_IDLE_TTL_SECONDS + 10),
        ):
            info = srv.status(root_override=self.root)
        self.assertNotIn(self.sha1, info["instances"])
        self.assertIn(self.sha2, info["instances"])
        self.assertIn(self.started[0][3], self.stopped)

    def test_dead_holder_pid_lease_is_pruned_and_stop_cleans_up(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        self.alive_pids.discard(50001)
        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv, "_health_ok", return_value=True),
            patch.object(srv, "probe_deploy_info", return_value={"branch": "dev", "commit": self.sha1, "available": True}),
            patch.object(srv.time, "time", return_value=1010.0),
        ):
            info = srv.status(root_override=self.root)
            self.assertEqual(info["instances"][self.sha1]["leases"], 0)
            stopped = srv.stop(root_override=self.root)
        self.assertEqual(stopped, [self.sha1])
        self.assertIn(self.started[0][3], self.stopped)

    def test_dead_supervisor_snapshot_is_reclaimed_and_node_modules_salvaged_into_frontend_spare(self):
        snap1 = self.root / "snapshots" / self.sha1
        snap2 = self.root / "snapshots" / self.sha2
        for snap in (snap1, snap2):
            (snap / "frontend").mkdir(parents=True, exist_ok=True)
            (snap / "frontend" / "package.json").write_text('{"name":"fe"}\n', encoding="utf-8")
            (snap / "frontend" / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
        lock_hash = srv._sha256_files([
            snap1 / "frontend" / "package.json",
            snap1 / "frontend" / "package-lock.json",
            snap1 / "packages" / "dokiworlds-ext-sdk" / "package.json",
        ])
        next_bin1 = snap1 / "frontend" / "node_modules" / "next" / "dist" / "bin" / "next"
        next_bin1.parent.mkdir(parents=True, exist_ok=True)
        next_bin1.write_text("next-stub", encoding="utf-8")
        (snap1 / "frontend" / ".otw-node-modules.sha256").write_text(lock_hash, encoding="ascii")

        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        sup1 = self.started[0][3]
        self.alive_pids.discard(sup1)
        self.alive_pids.add(50002)

        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            patch.object(srv, "_health_ok", return_value=True),
            patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or self.sha2, "available": True}),
            patch.object(srv, "_prepare_snapshot", side_effect=lambda r, repo, s: snap1 if s == self.sha1 else snap2),
            patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"),
            patch.object(srv, "_run_frontend_predev"),
            patch.object(srv, "_start_supervisor", side_effect=self._start_stub),
            patch.object(srv, "_wait_for_ready"),
            patch.object(srv, "_port_available", return_value=True),
            patch.object(srv.subprocess, "run", side_effect=AssertionError("npm ci must be skipped via frontend-spare")),
        ):
            second = srv.ensure(self.repo, self.sha2, holder_pid=50002, root_override=self.root)

        self.assertNotEqual(second["lease_id"], first["lease_id"])
        self.assertFalse(snap1.exists())
        self.assertTrue((snap2 / "frontend" / "node_modules" / "next" / "dist" / "bin" / "next").is_file())
        self.assertFalse((snap2 / "frontend" / "node_modules").is_symlink())

    def test_status_and_release_during_prepare_preserve_in_flight_venv_and_drain_later(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        snap1 = self.root / "snapshots" / self.sha1
        in_flight_venv = self.root / "deps" / "backend-venv-inflight12345678"
        in_flight_venv.mkdir(parents=True, exist_ok=True)
        self.alive_pids.discard(self.started[0][3])

        with srv._prepare_lock(self.root):
            with (
                patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
            ):
                t0 = time.monotonic()
                info = srv.status(root_override=self.root)
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(info["instances"], {})
                srv.release(first["lease_id"], root_override=self.root)
            self.assertTrue(in_flight_venv.exists())
            self.assertTrue(snap1.exists())

        with (
            patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids),
            patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub),
        ):
            srv.status(root_override=self.root)
        self.assertFalse(snap1.exists())
        self.assertFalse(in_flight_venv.exists())

    def test_locate_backend_env_discovers_main_checkout_via_git_common_dir(self):
        main_checkout = self.root.parent / "main-checkout"
        (main_checkout / ".git").mkdir(parents=True)
        (main_checkout / "backend").mkdir(parents=True)
        env_file = main_checkout / "backend" / ".env"
        env_file.write_text("AUTH_E2E_FIXED_CODE=123456\n", encoding="utf-8")
        isolated_wt = self.root.parent / "isolated-wt"
        isolated_wt.mkdir(parents=True)

        with patch.object(srv, "_git", return_value=str(main_checkout / ".git")), patch.object(srv, "_home_config", return_value=None):
            found = srv._locate_backend_env(isolated_wt)
        self.assertEqual(found, env_file.resolve())

    def test_supervise_backend_timeout_skips_frontend_and_pid_birth_mismatch_skips_kill(self):
        snap = self.root / "snapshots" / self.sha1
        (snap / "backend").mkdir(parents=True, exist_ok=True)
        (snap / "frontend").mkdir(parents=True, exist_ok=True)
        popens: list[list[str]] = []
        killed: list[int] = []

        class HungBackend:
            pid = 79001

            def poll(self):
                return None

        def fake_popen(cmd, **_kw):
            popens.append(list(cmd))
            return HungBackend()

        clock = iter([100.0, 150.0, 225.0, 226.0])
        with (
            patch.object(srv.subprocess, "Popen", side_effect=fake_popen),
            patch.object(srv, "_health_ok", return_value=False),
            patch.object(srv.time, "monotonic", side_effect=lambda: next(clock, 300.0)),
            patch.object(srv.time, "sleep"),
            patch.object(srv, "_terminate_pid_tree", side_effect=killed.append),
        ):
            rc = srv._supervise(self.root, self.sha1, snap, self.root / "py", 35178, 18875)

        self.assertEqual(rc, 1)
        self.assertEqual(len(popens), 1)
        self.assertEqual(killed, [79001])

        killed.clear()
        with patch.object(srv, "_pid_create_time", return_value=9999), patch.object(srv, "_terminate_pid_tree", side_effect=killed.append):
            srv._stop_instance({"supervisor_pid": 88001, "supervisor_birth": 1111}, self.root)
            self.assertEqual(killed, [])
            srv._stop_instance({"supervisor_pid": 88001, "supervisor_birth": 9999}, self.root)
            self.assertEqual(killed, [88001])

    def test_workspace_rebind_posix_venv_symlink_supervisor_stop_order_and_node_qa_suite(self):
        import json
        import shutil

        snap = self.root / "snapshots" / self.sha1
        sdk_src = snap / "packages" / "dokiworlds-ext-sdk"
        (sdk_src / "src").mkdir(parents=True, exist_ok=True)
        (snap / "frontend" / "node_modules" / "dokiworlds-ext-sdk").mkdir(parents=True, exist_ok=True)
        (snap / "frontend" / "package.json").write_text('{"name":"fe"}\n', encoding="utf-8")
        (snap / "frontend" / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
        (sdk_src / "package.json").write_text('{"name":"dokiworlds-ext-sdk"}\n', encoding="utf-8")
        (sdk_src / "src" / "index.js").write_text("export const V = 1;\n", encoding="utf-8")
        h1 = srv._sha256_files(srv._frontend_lock_files(snap))
        (sdk_src / "src" / "index.js").write_text("export const V = 2;\n", encoding="utf-8")
        h2 = srv._sha256_files(srv._frontend_lock_files(snap))
        self.assertNotEqual(h1, h2)

        (snap / "frontend" / "node_modules" / "dokiworlds-ext-sdk" / "stale.txt").write_text("old", encoding="utf-8")
        srv._rebind_workspace_packages(snap, snap / "frontend" / "node_modules")
        rebound = snap / "frontend" / "node_modules" / "dokiworlds-ext-sdk"
        self.assertFalse(rebound.is_symlink())
        self.assertFalse((rebound / "stale.txt").exists())
        self.assertIn("V = 2", (rebound / "src" / "index.js").read_text(encoding="utf-8"))

        venv_bin = self.root / "deps" / "backend-venv-abcdef0123456789" / "bin"
        venv_bin.mkdir(parents=True, exist_ok=True)
        fake_py = venv_bin / "python"
        fake_py.write_text("", encoding="utf-8")
        venv_dir = srv._venv_dir_for_python(self.root, str(fake_py))
        self.assertIsNotNone(venv_dir)
        self.assertEqual(venv_dir.name, "backend-venv-abcdef0123456789")

        pf = srv._pid_file(self.root, self.sha2)
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps({"backend_pid": 91002, "frontend_pid": 91003}), encoding="utf-8")
        kill_order: list[int] = []
        with patch.object(srv, "_terminate_pid_tree", side_effect=kill_order.append):
            srv._stop_instance({"sha": self.sha2, "supervisor_pid": 91001}, self.root)
        self.assertEqual(kill_order, [91001, 91003, 91002])
        self.assertFalse(pf.exists())

        wt_root = self.root / "wt-root"
        same_repo = wt_root / "same-repo"
        other_repo = self.root / "other-repo"
        (same_repo / ".git").mkdir(parents=True, exist_ok=True)
        (other_repo / ".git").mkdir(parents=True, exist_ok=True)
        common_map = {
            self.repo.resolve(): Path("/git/doki"),
            same_repo.resolve(): Path("/git/doki"),
            other_repo.resolve(): Path("/git/unrelated"),
        }
        with (
            patch.object(srv, "_git_common_dir", side_effect=lambda p: common_map.get(Path(p).resolve())),
            patch.object(srv, "_home_config", return_value={"repo_dir": str(other_repo), "worktree_root": str(wt_root)}),
        ):
            cands = srv._candidate_checkouts(self.repo)
        self.assertIn(same_repo.resolve(), cands)
        self.assertNotIn(other_repo.resolve(), cands)

        node_bin = shutil.which("node")
        if node_bin:
            test_mjs = Path(__file__).resolve().parent / "doki_qa.test.mjs"
            proc = subprocess.run([node_bin, "--test", str(test_mjs)], capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)


if __name__ == "__main__":
    unittest.main()
