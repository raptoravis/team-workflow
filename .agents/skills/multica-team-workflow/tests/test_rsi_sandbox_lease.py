import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import env_isolation  # noqa: E402,F401
import doki_local_server as server


class SandboxReloadLeaseTests(unittest.TestCase):
    def test_cleanup_lease_retains_stale_sha_until_release_or_existing_ttl(self):
        sha = "a" * 40
        latest = "b" * 40
        with patch.object(server, "_ensure_once") as ensure_once:
            server.ensure(".", sha, sandbox_reload_lease=True)
            ensure_once.assert_called_once_with(".", sha, None, server.DEFAULT_LEASE_SECONDS, None)
        acquired = 1000
        expires = acquired + server.DEFAULT_LEASE_SECONDS
        with TemporaryDirectory() as temp, patch.object(server, "_supervisor_alive", return_value=True), \
                patch.object(server, "_pid_alive", return_value=False):
            root = Path(temp).resolve()
            current = {
                "last_used_at": acquired,
                "leases": {
                    "cleanup": {"holder_pid": None, "expires_at": expires},
                    "ordinary": {"holder_pid": 123, "expires_at": expires},
                },
            }
            state = {"latest_sha": latest, "instances": {sha: current}}
            after_stale_ttl = acquired + server.STALE_IDLE_TTL_SECONDS + 1
            server._prune_state_locked(root, state, now=after_stale_ttl)
            self.assertIn(sha, state["instances"])
            self.assertEqual(list(current["leases"]), ["cleanup"])
            server._prune_state_locked(root, state, now=expires)
            self.assertNotIn(sha, state["instances"])
            self.assertEqual(state["pending_evictions"], [current])

    def test_unreadable_registry_cannot_be_replaced_with_empty_state(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            path = root / "state.json"
            path.write_text("{", encoding="utf8")
            with self.assertRaisesRegex(RuntimeError, "state is unreadable"):
                server._load_state(root)
            self.assertEqual(path.read_text(encoding="utf8"), "{")
            path.unlink()
            self.assertEqual(server._load_state(root)["instances"], {})


    def test_supervisor_commits_its_idle_eviction_before_stopping_children(self):
        sha = "a" * 40
        other_sha = "b" * 40
        pid = 123
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            server._save_state(root, {
                "latest_sha": other_sha,
                "instances": {
                    sha: {"sha": sha, "supervisor_pid": pid, "last_used_at": 1},
                    other_sha: {"sha": other_sha, "supervisor_pid": 456, "last_used_at": 1},
                },
            })
            stopped = []

            def record_stop(child_pid):
                state = server._load_state(root)
                self.assertNotIn(sha, state["instances"])
                self.assertIn(other_sha, state["instances"])
                self.assertEqual([row["sha"] for row in state["pending_evictions"]], [sha])
                stopped.append(child_pid)

            child_processes = [Mock(pid=200), Mock(pid=201)]
            for process in child_processes:
                process.poll.return_value = None
            spec = server.project.server(Path(__file__).parent / "fixtures/target")
            self.enterContext(patch.object(server.project, "server", return_value=spec))
            with patch.object(server.subprocess, "Popen", side_effect=child_processes), \
                    patch.object(server.signal, "signal"), \
                    patch.object(server, "_state_lock", side_effect=lambda *a, **kw: nullcontext()), \
                    patch.object(server, "_health_ok", return_value=True), \
                    patch.object(server, "_pid_create_time", return_value=None), \
                    patch.object(server, "_pid_alive", return_value=True), \
                    patch.object(server, "_terminate_pid_tree", side_effect=record_stop), \
                    patch.object(server.os, "getpid", return_value=pid), \
                    patch.object(server.time, "time", return_value=server.IDLE_TTL_SECONDS + 10):
                self.assertEqual(server._supervise(root, sha, root, "python", 35178, 18875), 0)
            self.assertEqual(stopped, [201, 200])

