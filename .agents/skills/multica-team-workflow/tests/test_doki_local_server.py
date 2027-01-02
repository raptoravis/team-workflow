import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doki_local_server as srv
from qa_setup_fixture import write_setup


def frontend_setup(snapshot):
    write_setup(snapshot, **{"server-frontend": [{"argv": ["npm", "ci", "--offline"], "timeout": 42}]})


class DokiLocalServerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        server_spec = srv.project.server(Path(__file__).parent / "fixtures/target")
        self.enterContext(patch.object(srv.project, "server", return_value=server_spec))
        self.root = Path(temp.name).resolve() / "local-server"
        self.repo = Path(temp.name).resolve() / "repo"
        self.repo.mkdir()
        self.sha1 = "a" * 40
        self.sha2 = "b" * 40
        self.started = []
        self.stopped = []
        self.alive_pids = set()
        self.next_pid = 41000
        self.next_port_offset = 0

    def _start_stub(self, root, sha, snapshot, python_exe, fp, bp):
        pid = self.next_pid
        self.next_pid += 1
        self.alive_pids.add(pid)
        self.started.append((sha, fp, bp, pid))
        return pid

    def _terminate_stub(self, pid):
        self.stopped.append(pid)
        self.alive_pids.discard(pid)

    def _run_ensure(self, sha, *, holder_pid=99999, now=1000.0):
        self.alive_pids.add(holder_pid)
        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or sha, "available": True}), \
                patch.object(srv, "_prepare_snapshot", side_effect=lambda r, repo, s: r / "snapshots" / s), \
                patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"), \
                patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"), \
                patch.object(srv, "_run_frontend_predev"), \
                patch.object(srv, "_start_supervisor", side_effect=self._start_stub), \
                patch.object(srv, "_wait_for_ready"), \
                patch.object(srv, "_port_available", return_value=True), \
                patch.object(srv.time, "time", return_value=now):
            return srv.ensure(self.repo, sha, holder_pid=holder_pid, root_override=self.root)

    def test_missed_probe_does_not_evict_a_leased_server(self):
        first = self._run_ensure(self.sha1, holder_pid=50001)
        with patch.object(srv.time, "sleep"), patch.object(srv, "_instance_alive", side_effect=[False, True]):
            self.assertTrue(self._run_ensure(self.sha1, holder_pid=50002, now=1005)["reused"])
        before = srv._load_state(self.root)["instances"][self.sha1]["leases"]
        self.assertIn(first["lease_id"], before)
        with patch.object(srv.time, "sleep"), patch.object(srv, "_instance_alive", return_value=False) as probe:
            with self.assertRaisesRegex(RuntimeError, "active leases preserved"):
                self._run_ensure(self.sha1, holder_pid=50003, now=1010)
            self.assertEqual(probe.call_count, 2)
        self.assertEqual(srv._load_state(self.root)["instances"][self.sha1]["leases"], before)
        self.assertEqual(self.stopped, [])
        self.assertEqual(len(self.started), 1)
        self.alive_pids.difference_update({50001, 50002})
        with patch.object(srv, "_instance_alive", return_value=False):
            self.assertFalse(self._run_ensure(self.sha1, holder_pid=50003, now=1020)["reused"])
        self.assertIn(self.started[0][3], self.stopped)

    def test_same_sha_is_shared_and_reused_across_concurrent_leases(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        self.assertEqual(first["frontend_package"], str(self.root / "snapshots" / self.sha1 / "frontend/package.json"))
        self.assertFalse(first["reused"])
        self.assertEqual(len(self.started), 1)

        second = self._run_ensure(self.sha1, holder_pid=50002, now=1005.0)
        self.assertEqual(second["frontend_package"], first["frontend_package"])
        self.assertTrue(second["reused"])
        self.assertEqual(second["origin"], first["origin"])
        self.assertEqual(second["backend_url"], first["backend_url"])
        self.assertNotEqual(second["lease_id"], first["lease_id"])
        self.assertEqual(len(self.started), 1)

        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv.time, "time", return_value=1010.0):
            self.assertTrue(srv.release(first["lease_id"], root_override=self.root))
            state = srv._load_state(self.root)
            self.assertEqual(list(state["instances"][self.sha1]["leases"]), [second["lease_id"]])
            self.assertEqual(self.stopped, [])

    def test_new_sha_coexists_with_active_old_sha_and_old_sha_reclaims_when_idle(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        second = self._run_ensure(self.sha2, holder_pid=50002, now=1020.0)
        self.assertNotEqual(first["frontend_port"], second["frontend_port"])
        self.assertNotEqual(first["backend_port"], second["backend_port"])
        self.assertEqual(self.stopped, [])

        # Release old SHA lease and advance past STALE_IDLE_TTL_SECONDS; old SHA is stopped, latest SHA remains.
        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv.time, "time", return_value=1025.0):
            srv.release(first["lease_id"], root_override=self.root)

        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "probe_deploy_info", return_value={"branch": "dev", "commit": self.sha2, "available": True}), \
                patch.object(srv.time, "time", return_value=1025.0 + srv.STALE_IDLE_TTL_SECONDS + 10):
            info = srv.status(root_override=self.root)
        self.assertNotIn(self.sha1, info["instances"])
        self.assertIn(self.sha2, info["instances"])
        self.assertIn(self.started[0][3], self.stopped)

    def test_dead_holder_pid_lease_is_pruned_and_stop_cleans_up(self):
        self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        self.alive_pids.discard(50001)
        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "probe_deploy_info", return_value={"branch": "dev", "commit": self.sha1, "available": True}), \
                patch.object(srv.time, "time", return_value=1010.0):
            info = srv.status(root_override=self.root)
            self.assertEqual(info["instances"][self.sha1]["leases"], 0)
            stopped = srv.stop(root_override=self.root)
        self.assertEqual(stopped, [self.sha1])
        self.assertIn(self.started[0][3], self.stopped)

    def test_concurrent_threaded_ensure_blocks_on_prepare_lock_and_reuses_cold_start(self):
        self.alive_pids.update({50001, 50002})
        prep_entered = threading.Event()
        release_prep = threading.Event()
        status_during_prep = {}

        def slow_prepare(r, repo, s):
            prep_entered.set()
            self.assertTrue(release_prep.wait(timeout=5.0))
            return r / "snapshots" / s

        results = [None, None]
        errors = []

        def worker(idx, holder):
            try:
                results[idx] = srv.ensure(self.repo, self.sha1, holder_pid=holder, root_override=self.root)
            except BaseException as exc:
                errors.append(exc)

        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or self.sha1, "available": True}), \
                patch.object(srv, "_prepare_snapshot", side_effect=slow_prepare), \
                patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"), \
                patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"), \
                patch.object(srv, "_run_frontend_predev"), \
                patch.object(srv, "_start_supervisor", side_effect=self._start_stub), \
                patch.object(srv, "_wait_for_ready"), \
                patch.object(srv, "_port_available", return_value=True):
            t1 = threading.Thread(target=worker, args=(0, 50001))
            t2 = threading.Thread(target=worker, args=(1, 50002))
            t1.start()
            self.assertTrue(prep_entered.wait(timeout=5.0))
            t2.start()
            # status() only needs _state_lock and must not block while t1 is preparing snapshot
            status_during_prep.update(srv.status(root_override=self.root))
            time.sleep(0.1)
            self.assertTrue(t2.is_alive())
            release_prep.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(status_during_prep["instances"], {})
        self.assertFalse(results[0]["reused"])
        self.assertTrue(results[1]["reused"])
        self.assertEqual(results[0]["origin"], results[1]["origin"])
        self.assertNotEqual(results[0]["lease_id"], results[1]["lease_id"])
        self.assertEqual(len(self.started), 1)
        state = srv._load_state(self.root)
        self.assertEqual(len(state["instances"][self.sha1]["leases"]), 2)

    def test_clean_tool_env_preserves_temp_and_strips_secrets(self):
        with patch.dict(
            os.environ,
            {
                "TEMP": "/tmp/custom-temp",
                "TMP": "/tmp/custom-tmp",
                "TMPDIR": "/tmp/custom-tmpdir",
                "SECRET_API_KEY": "do-not-leak",
            },
            clear=False,
        ):
            cleaned = srv._clean_tool_env()
        self.assertEqual(cleaned["TEMP"], "/tmp/custom-temp")
        self.assertEqual(cleaned["TMP"], "/tmp/custom-tmp")
        self.assertEqual(cleaned["TMPDIR"], "/tmp/custom-tmpdir")
        self.assertNotIn("SECRET_API_KEY", cleaned)

    def test_per_hash_backend_venv_isolation_and_pruning(self):
        snap1 = self.root / "snapshots" / self.sha1
        snap2 = self.root / "snapshots" / self.sha2
        for snap, lock_text in ((snap1, "lock-v1"), (snap2, "lock-v2")):
            write_setup(snap, **{"server-backend": [{"argv": ["uv", "sync", "--locked"], "timeout": 56}]})
            (snap / "backend").mkdir(parents=True, exist_ok=True)
            (snap / "backend" / "uv.lock").write_text(lock_text, encoding="utf-8")
            (snap / "backend" / "pyproject.toml").write_text("[project]\nname='app'\n", encoding="utf-8")

        def fake_uv_run(cmd, *, cwd=None, env=None, **kwargs):
            self.assertEqual(cmd[1:], ["sync", "--locked"])
            self.assertEqual(kwargs["timeout"], 56)
            venv_dir = Path(env["UV_PROJECT_ENVIRONMENT"])
            py = srv._venv_python(venv_dir)
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("stub", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        with patch.object(srv.shutil, "which", return_value="/usr/bin/uv"), \
                patch.object(srv.subprocess, "run", side_effect=fake_uv_run):
            py1 = srv._ensure_backend_venv(self.root, snap1, self.repo)
            py2 = srv._ensure_backend_venv(self.root, snap2, self.repo)

        venv1 = py1.parents[1]
        venv2 = py2.parents[1]
        self.assertNotEqual(venv1, venv2)
        self.assertTrue(venv1.name.startswith("backend-venv-"))
        self.assertTrue(venv2.name.startswith("backend-venv-"))
        self.assertTrue((venv1 / "ready.sha256").is_file())
        self.assertTrue((venv2 / "ready.sha256").is_file())
        with patch.object(srv.qa_setup, "backend_install", side_effect=AssertionError("duplicate install")), \
                patch.object(srv, "_candidate_checkouts", return_value=[]):
            self.assertEqual(srv._ensure_backend_venv(self.root, snap1, self.repo, reuse_only=True), py1)
            stamp = venv1 / "ready.sha256"
            digest = stamp.read_bytes()
            stamp.write_text("stale")
            with self.assertRaises(ValueError):
                srv._ensure_backend_venv(self.root, snap1, self.repo, reuse_only=True)
            stamp.write_bytes(digest)

        self.alive_pids.update({50001, 50002})
        snap_by_sha = {self.sha1: snap1, self.sha2: snap2}
        with patch.object(srv.shutil, "which", return_value="/usr/bin/uv"), \
                patch.object(srv.subprocess, "run", side_effect=fake_uv_run), \
                patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or self.sha2, "available": True}), \
                patch.object(srv, "_prepare_snapshot", side_effect=lambda r, repo, s: snap_by_sha[s]), \
                patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"), \
                patch.object(srv, "_run_frontend_predev"), \
                patch.object(srv, "_start_supervisor", side_effect=self._start_stub), \
                patch.object(srv, "_wait_for_ready"), \
                patch.object(srv, "_port_available", return_value=True):
            srv.ensure(self.repo, self.sha1, holder_pid=50001, root_override=self.root)
            srv.ensure(self.repo, self.sha2, holder_pid=50002, root_override=self.root)
            self.assertTrue(venv1.exists())
            self.assertTrue(venv2.exists())
            srv.stop(self.sha1, root_override=self.root)

        self.assertFalse(venv1.exists())
        self.assertTrue(venv2.exists())

    def test_failed_readiness_stops_instance_removes_snapshot_and_cleans_state(self):
        self.alive_pids.add(50001)
        snap = self.root / "snapshots" / self.sha1

        def make_snap(r, repo, s):
            snap.mkdir(parents=True, exist_ok=True)
            (snap / ".mtw-snapshot-ready").write_text(s, encoding="ascii")
            return snap

        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_prepare_snapshot", side_effect=make_snap), \
                patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"), \
                patch.object(srv, "_ensure_frontend_modules", return_value=self.root / "nm"), \
                patch.object(srv, "_run_frontend_predev"), \
                patch.object(srv, "_start_supervisor", side_effect=self._start_stub), \
                patch.object(srv, "_wait_for_ready", side_effect=RuntimeError("readiness failed")), \
                patch.object(srv, "_port_available", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "readiness failed"):
                srv.ensure(self.repo, self.sha1, holder_pid=50001, root_override=self.root)

        self.assertEqual(len(self.started), 1)
        self.assertIn(self.started[0][3], self.stopped)
        self.assertFalse(snap.exists())
        state = srv._load_state(self.root)
        self.assertEqual(state["instances"], {})
        self.assertIsNone(state["latest_sha"])

    def test_supervise_auth_echo_early_pid_file_and_no_write_fetch_head(self):
        # 1) _ensure_commit_available passes --no-write-fetch-head
        git_calls = []
        rev_answers = iter([subprocess.CalledProcessError(1, "git"), ".git", self.sha1])

        def fake_git(repo, *args, **kw):
            resp = next(rev_answers)
            if isinstance(resp, Exception):
                raise resp
            return resp

        def fake_run(cmd, **kw):
            git_calls.append(cmd)
            return SimpleNamespace(returncode=0)

        with patch.object(srv, "_git", side_effect=fake_git), \
                patch.object(srv.subprocess, "run", side_effect=fake_run):
            srv._ensure_commit_available(self.repo, self.sha1)
        self.assertEqual(len(git_calls), 1)
        self.assertIn("--no-write-fetch-head", git_calls[0])

        # 2) _supervise sets AUTH_LOCAL_CODE_ECHO="1" and writes pid file immediately after backend Popen
        snap = self.root / "snapshots" / self.sha1
        (snap / "backend").mkdir(parents=True, exist_ok=True)
        (snap / "frontend").mkdir(parents=True, exist_ok=True)
        seen_envs = []
        pid_snapshots = []

        class FakeProc:
            def __init__(self, pid, exit_after_polls=None):
                self.pid = pid
                self._polls = 0
                self._exit_after = exit_after_polls

            def poll(self):
                self._polls += 1
                if self._exit_after is not None and self._polls >= self._exit_after:
                    return 0
                return None

        procs = [FakeProc(71001), FakeProc(71002, exit_after_polls=1)]

        def fake_popen(cmd, **kw):
            seen_envs.append(dict(kw.get("env") or {}))
            return procs.pop(0)

        def check_health(port, **kw):
            pf = srv._pid_file(self.root, self.sha1)
            if pf.is_file():
                import json
                pid_snapshots.append(json.loads(pf.read_text(encoding="utf-8")))
            return True

        with patch.dict(os.environ, APP_ENV="master", BRANCH="master", H5_PRIVATE_DRAFTS_TARGET="prod",
                        DOKI_DEPLOYED_SERVICE="1", DOKI_BUILD_TARGET="master"), \
                patch.object(srv.subprocess, "Popen", side_effect=fake_popen), \
                patch.object(srv, "_health_ok", side_effect=check_health), \
                patch.object(srv, "_terminate_pid_tree"):
            rc = srv._supervise(self.root, self.sha1, snap, self.root / "py", 35178, 18875)
            self.assertEqual(os.environ["H5_PRIVATE_DRAFTS_TARGET"], "prod")

        self.assertEqual(rc, 1)
        self.assertEqual(len(seen_envs), 2)
        self.assertEqual(seen_envs[0].get("AUTH_LOCAL_CODE_ECHO"), "1")
        self.assertEqual(seen_envs[1].get("AUTH_LOCAL_CODE_ECHO"), "1")
        self.assertEqual({key: seen_envs[0].get(key) for key in (
            "APP_ENV", "BRANCH", "H5_PRIVATE_DRAFTS_TARGET", "DOKI_DEPLOYED_SERVICE",
        )}, {"APP_ENV": "dev", "BRANCH": "dev", "H5_PRIVATE_DRAFTS_TARGET": "dev",
             "DOKI_DEPLOYED_SERVICE": "0"})
        self.assertNotIn("DOKI_BUILD_TARGET", seen_envs[0])
        self.assertNotIn("H5_PRIVATE_DRAFTS_TARGET", seen_envs[1])
        self.assertTrue(pid_snapshots)
        self.assertEqual(pid_snapshots[0]["backend_pid"], 71001)
        self.assertNotIn("frontend_pid", pid_snapshots[0])

    def test_dead_supervisor_snapshot_is_reclaimed_and_node_modules_salvaged_into_frontend_spare(self):
        snap1 = self.root / "snapshots" / self.sha1
        snap2 = self.root / "snapshots" / self.sha2
        for snap in (snap1, snap2):
            frontend_setup(snap)
            (snap / "frontend").mkdir(parents=True, exist_ok=True)
            (snap / "frontend" / "package.json").write_text('{"name":"fe"}\n', encoding="utf-8")
            (snap / "frontend" / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
        lock_hash = srv._sha256_files(srv._frontend_lock_files(snap1))
        next_bin1 = snap1 / "frontend" / "node_modules" / "next" / "dist" / "bin" / "next"
        next_bin1.parent.mkdir(parents=True, exist_ok=True)
        next_bin1.write_text("next-stub", encoding="utf-8")
        (snap1 / "frontend" / ".mtw-node-modules.sha256").write_text(lock_hash, encoding="ascii")

        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        sup1 = self.started[0][3]
        # Simulate supervisor exiting on idle TTL before next ensure.
        self.alive_pids.discard(sup1)
        self.alive_pids.add(50002)

        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "probe_deploy_info", side_effect=lambda port, s=None, **kw: {"branch": "dev", "commit": s or self.sha2, "available": True}), \
                patch.object(srv, "_prepare_snapshot", side_effect=lambda r, repo, s: snap1 if s == self.sha1 else snap2), \
                patch.object(srv, "_ensure_backend_venv", return_value=self.root / "python"), \
                patch.object(srv, "_run_frontend_predev"), \
                patch.object(srv, "_start_supervisor", side_effect=self._start_stub), \
                patch.object(srv, "_wait_for_ready"), \
                patch.object(srv, "_port_available", return_value=True), \
                patch.object(srv.subprocess, "run", side_effect=AssertionError("npm ci must be skipped via frontend-spare")):
            second = srv.ensure(self.repo, self.sha2, holder_pid=50002, root_override=self.root)

        self.assertNotEqual(second["lease_id"], first["lease_id"])
        self.assertFalse(snap1.exists())
        self.assertTrue((snap2 / "frontend" / "node_modules" / "next" / "dist" / "bin" / "next").is_file())

    def test_status_and_release_during_prepare_preserve_in_flight_venv_and_drain_later(self):
        first = self._run_ensure(self.sha1, holder_pid=50001, now=1000.0)
        snap1 = self.root / "snapshots" / self.sha1
        snap1.mkdir(parents=True, exist_ok=True)
        in_flight_venv = self.root / "deps" / "backend-venv-inflight12345678"
        in_flight_venv.mkdir(parents=True, exist_ok=True)
        # Mark sha1 supervisor dead while prepare_lock is held by an in-flight ensure().
        self.alive_pids.discard(self.started[0][3])

        with srv._prepare_lock(self.root):
            with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                    patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub):
                t0 = time.monotonic()
                info = srv.status(root_override=self.root)
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(info["instances"], {})
                srv.release(first["lease_id"], root_override=self.root)
            # In-flight venv must NOT be deleted while _prepare_lock is held!
            self.assertTrue(in_flight_venv.exists())
            self.assertTrue(snap1.exists())

        # Once _prepare_lock is free, status() drains pending_evictions and cleans up snap1 & unreferenced venv.
        with patch.object(srv, "_pid_alive", side_effect=lambda p: p in self.alive_pids), \
                patch.object(srv, "_terminate_pid_tree", side_effect=self._terminate_stub):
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

        with patch.object(srv, "_git", return_value=str(main_checkout / ".git")), \
                patch.object(srv, "_home_state", return_value=None):
            found = srv._locate_backend_env(isolated_wt)
        self.assertEqual(found, env_file.resolve())

    def test_supervise_backend_timeout_skips_frontend_and_pid_birth_mismatch_skips_kill(self):
        snap = self.root / "snapshots" / self.sha1
        (snap / "backend").mkdir(parents=True, exist_ok=True)
        (snap / "frontend").mkdir(parents=True, exist_ok=True)
        popens = []
        killed = []

        class HungBackend:
            pid = 79001

            def poll(self):
                return None

        def fake_popen(cmd, **kw):
            popens.append(cmd)
            return HungBackend()

        clock = iter([100.0, 150.0, 225.0, 226.0])
        with patch.object(srv.subprocess, "Popen", side_effect=fake_popen), \
                patch.object(srv, "_health_ok", return_value=False), \
                patch.object(srv.time, "monotonic", side_effect=lambda: next(clock, 300.0)), \
                patch.object(srv.time, "sleep"), \
                patch.object(srv, "_terminate_pid_tree", side_effect=killed.append):
            rc = srv._supervise(self.root, self.sha1, snap, self.root / "py", 35178, 18875)

        self.assertEqual(rc, 1)
        self.assertEqual(len(popens), 1)
        self.assertEqual(killed, [79001])

        killed.clear()
        with patch.object(srv, "_pid_create_time", return_value=9999), \
                patch.object(srv, "_terminate_pid_tree", side_effect=killed.append):
            srv._stop_instance({"supervisor_pid": 88001, "supervisor_birth": 1111}, self.root)
            self.assertEqual(killed, [])
            srv._stop_instance({"supervisor_pid": 88001, "supervisor_birth": 9999}, self.root)
            self.assertEqual(killed, [88001])

    def test_workspace_rebind_posix_venv_symlink_supervisor_stop_order_and_node_qa_suite(self):
        import json
        import shutil

        # 1) _frontend_lock_files hashes all files under packages/dokiworlds-ext-sdk and _rebind_workspace_packages copies physical dir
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
        second = snap / "packages" / "client-lib"
        second.mkdir()
        (second / "package.json").write_text('{"name":"client-lib"}', encoding="utf8")
        (second / "index.js").write_text("version 1", encoding="utf8")
        prior = srv._sha256_files(srv._frontend_lock_files(snap))
        (second / "index.js").write_text("version 2", encoding="utf8")
        self.assertNotEqual(prior, srv._sha256_files(srv._frontend_lock_files(snap)))

        (snap / "frontend" / "node_modules" / "dokiworlds-ext-sdk" / "stale.txt").write_text("old", encoding="utf-8")
        srv._rebind_workspace_packages(snap, snap / "frontend" / "node_modules")
        rebound = snap / "frontend" / "node_modules" / "dokiworlds-ext-sdk"
        self.assertFalse(rebound.is_symlink())
        self.assertFalse((rebound / "stale.txt").exists())
        self.assertIn("V = 2", (rebound / "src" / "index.js").read_text(encoding="utf-8"))

        # 2) _venv_name_for_python preserves venv directory name even when bin/python is a symlink to /usr/bin/python3
        venv_bin = self.root / "deps" / "backend-venv-abcdef0123456789" / "bin"
        venv_bin.mkdir(parents=True, exist_ok=True)
        fake_py = venv_bin / "python"
        fake_py.write_text("", encoding="utf-8")
        self.assertEqual(srv._venv_name_for_python(self.root, str(fake_py)), "backend-venv-abcdef0123456789")

        # 3) _stop_instance kills supervisor_pid BEFORE child backend/frontend pids so supervisor cannot respawn or race
        pf = srv._pid_file(self.root, self.sha2)
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps({"backend_pid": 91002, "frontend_pid": 91003}), encoding="utf-8")
        kill_order = []
        with patch.object(srv, "_terminate_pid_tree", side_effect=kill_order.append):
            srv._stop_instance({"sha": self.sha2, "supervisor_pid": 91001}, self.root)
        self.assertEqual(kill_order, [91001, 91003, 91002])
        self.assertFalse(pf.exists())

        # 4) _candidate_checkouts filters extra roots by matching git common dir
        wt_root = self.root / "wt-root"
        same_repo = wt_root / "wt-same"
        other_repo = self.root / "other-repo"
        (same_repo / ".git").mkdir(parents=True, exist_ok=True)
        (other_repo / ".git").mkdir(parents=True, exist_ok=True)
        common_map = {
            self.repo.resolve(): Path("/git/doki"),
            same_repo.resolve(): Path("/git/doki"),
            other_repo.resolve(): Path("/git/unrelated"),
        }
        with patch.object(srv, "_git_common_dir", side_effect=lambda p: common_map.get(Path(p).resolve())), \
                patch.object(srv, "_home_state", return_value={"repo_dir": str(other_repo), "worktree_root": str(wt_root)}):
            cands = srv._candidate_checkouts(self.repo)
        self.assertIn(same_repo.resolve(), cands)
        self.assertNotIn(other_repo.resolve(), cands)

        # 5) Run Node doki_qa.test.mjs suite when node is installed
        node_bin = shutil.which("node")
        if node_bin:
            test_mjs = Path(__file__).resolve().parent / "doki_qa.test.mjs"
            proc = subprocess.run([node_bin, "--test", str(test_mjs)], capture_output=True, text=True, timeout=60, check=False)
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_windows_detached_flags_breakaway_and_fallback(self):
        cng = 0x00000200
        cnw = 0x08000000
        det = 0x00000008
        brk = 0x01000000
        with patch.object(srv.os, "name", "nt"), \
                patch.object(srv.subprocess, "CREATE_NEW_PROCESS_GROUP", cng, create=True), \
                patch.object(srv.subprocess, "CREATE_NO_WINDOW", cnw, create=True), \
                patch.object(srv.subprocess, "DETACHED_PROCESS", det, create=True), \
                patch.object(srv.subprocess, "CREATE_BREAKAWAY_FROM_JOB", brk, create=True):
            flags = srv._detached_flags()
            self.assertTrue(flags & brk)
            self.assertTrue(flags & cng)
            self.assertTrue(flags & cnw)
            self.assertFalse(flags & det)
            fb_flags = srv._detached_flags(breakaway=False)
            self.assertFalse(fb_flags & brk)
            self.assertTrue(fb_flags & cng)
            self.assertTrue(fb_flags & cnw)

            seen_flags = []

            def fake_popen(cmd, **kw):
                seen_flags.append(kw["creationflags"])
                if len(seen_flags) == 1:
                    err = PermissionError("access denied")
                    err.winerror = 5
                    raise err
                return SimpleNamespace(pid=65432)

            with patch.object(srv.subprocess, "Popen", side_effect=fake_popen):
                pid = srv._start_supervisor(self.root, self.sha1, self.root / "snapshots" / self.sha1, self.root / "py", 35178, 18875)
            self.assertEqual(pid, 65432)
            self.assertEqual(seen_flags, [flags, fb_flags])

    def test_frontend_modules_fast_copy_from_peer_snapshot_and_sdk_rebind_skips_npm_ci(self):
        snap1 = self.root / "snapshots" / self.sha1
        snap2 = self.root / "snapshots" / self.sha2
        for snap, sdk_ver in ((snap1, "1"), (snap2, "2")):
            frontend_setup(snap)
            (snap / "frontend").mkdir(parents=True, exist_ok=True)
            (snap / "frontend" / "package.json").write_text('{"name":"fe"}\n', encoding="utf-8")
            (snap / "frontend" / "package-lock.json").write_text('{"lockfileVersion":3}\n', encoding="utf-8")
            sdk = snap / "packages" / "dokiworlds-ext-sdk"
            (sdk / "src").mkdir(parents=True, exist_ok=True)
            (sdk / "package.json").write_text('{"name":"dokiworlds-ext-sdk"}\n', encoding="utf-8")
            (sdk / "src" / "index.js").write_text(f"export const V = {sdk_ver};\n", encoding="utf-8")

        nm1 = snap1 / "frontend" / "node_modules"
        next1 = nm1 / "next" / "dist" / "bin" / "next"
        next1.parent.mkdir(parents=True, exist_ok=True)
        next1.write_text("next-bin", encoding="utf-8")
        (nm1 / ".cache").mkdir(parents=True, exist_ok=True)
        (nm1 / ".cache" / "volatile.tmp").write_text("ignore-me", encoding="utf-8")
        (snap1 / "frontend" / ".mtw-node-modules.sha256").write_text(
            srv._sha256_files(srv._frontend_lock_files(snap1)), encoding="ascii"
        )
        (snap1 / "frontend" / ".mtw-node-modules-deps.sha256").write_text(
            srv._sha256_files(srv._frontend_deps_files(snap1)), encoding="ascii"
        )

        # Even though deps/frontend-spare is absent and sdk src changed between sha1 and sha2,
        # deps_hash matches so snap2 copies from peer snap1 and rebinds sdk without running npm ci.
        orig_run = subprocess.run

        def guard_run(cmd, *a, **kw):
            if any("npm" in str(part).lower() for part in cmd):
                raise AssertionError("npm ci must not run when matching peer snapshot exists")
            return orig_run(cmd, *a, **kw)

        with patch.object(srv.subprocess, "run", side_effect=guard_run):
            nm2 = srv._ensure_frontend_modules(self.root, snap2, self.repo)

        self.assertTrue((nm2 / "next" / "dist" / "bin" / "next").is_file())
        self.assertFalse((nm2 / ".cache").exists())
        self.assertIn("V = 2", (nm2 / "dokiworlds-ext-sdk" / "src" / "index.js").read_text(encoding="utf-8"))

        # When package-lock.json actually changes, both lock_hash and deps_hash differ -> must fall back to npm ci.
        sha3 = "c" * 40
        snap3 = self.root / "snapshots" / sha3
        frontend_setup(snap3)
        (snap3 / "frontend").mkdir(parents=True, exist_ok=True)
        (snap3 / "frontend" / "package.json").write_text('{"name":"fe"}\n', encoding="utf-8")
        (snap3 / "frontend" / "package-lock.json").write_text('{"lockfileVersion":3,"changed":true}\n', encoding="utf-8")
        npm_calls = []

        def fake_npm(cmd, *a, **kw):
            self.assertEqual(cmd[-2:], ["ci", "--offline"])
            self.assertEqual(kw["timeout"], 42)
            npm_calls.append(cmd)
            nb = snap3 / "frontend" / "node_modules" / "next" / "dist" / "bin" / "next"
            nb.parent.mkdir(parents=True, exist_ok=True)
            nb.write_text("next-new", encoding="utf-8")
            return SimpleNamespace(returncode=0)

        with patch.object(srv.subprocess, "run", side_effect=fake_npm), \
                patch.object(srv, "_candidate_checkouts", return_value=[]):
            nm3 = srv._ensure_frontend_modules(self.root, snap3, self.repo)
        self.assertEqual(len(npm_calls), 1)
        self.assertTrue((nm3 / "next" / "dist" / "bin" / "next").is_file())

    def test_supervise_survives_transient_state_read_error_and_exits_when_evicted(self):
        snap = self.root / "snapshots" / self.sha1
        (snap / "backend").mkdir(parents=True, exist_ok=True)
        (snap / "frontend").mkdir(parents=True, exist_ok=True)
        self.root.mkdir(parents=True, exist_ok=True)

        class AliveProc:
            def __init__(self, pid):
                self.pid = pid

            def poll(self):
                return None

        procs = [AliveProc(72001), AliveProc(72002)]
        my_pid = os.getpid()
        # Tick 1: not yet written (startup grace); Tick 2: registered; Tick 3: transient read error (None); Tick 4: evicted.
        states = iter([
            {"version": 1, "latest_sha": None, "instances": {}},
            {"version": 1, "latest_sha": self.sha1, "instances": {
                self.sha1: {"supervisor_pid": my_pid, "last_used_at": 1000.0, "leases": {}}
            }},
            None,
            {"version": 1, "latest_sha": None, "instances": {}},
        ])
        read_count = 0

        def fake_read_state(root):
            nonlocal read_count
            read_count += 1
            return next(states)

        with patch.object(srv.subprocess, "Popen", side_effect=lambda *a, **kw: procs.pop(0)), \
                patch.object(srv, "_health_ok", return_value=True), \
                patch.object(srv, "_read_state_checked", side_effect=fake_read_state), \
                patch.object(srv.time, "time", return_value=1005.0), \
                patch.object(srv.threading.Event, "wait", return_value=False), \
                patch.object(srv, "_terminate_pid_tree"):
            rc = srv._supervise(self.root, self.sha1, snap, self.root / "py", 35178, 18875)

        self.assertEqual(rc, 0)
        self.assertEqual(read_count, 4)


if __name__ == "__main__":
    unittest.main()
