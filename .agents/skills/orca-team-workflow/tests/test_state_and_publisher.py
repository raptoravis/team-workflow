"""Tests for state_store, release snapshot compilation, and publisher_check Git identity guards."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from fixture_env import create_test_repo, run_git
from orca_cli import OrcaClient
from publisher_check import check_git_identity, check_publisher_worktree
from state_store import SKILL_ROOT, compute_release_digest, ensure_safe_path, publish_release, read_json, state_lock, write_json


class StateAndPublisherTests(unittest.TestCase):
    def test_atomic_json_and_lock(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            # Relative '..' path normalization must succeed without false symlink errors
            via_dotdot = ensure_safe_path(home / "sub" / ".." / "sample.json")
            self.assertEqual(via_dotdot.parent, home)

            # Nested re-entrant state_lock in same thread must not deadlock
            with state_lock(home):
                with state_lock(home):
                    write_json(home / "sample.json", {"k": "v"})
                    self.assertEqual(read_json(home / "sample.json"), {"k": "v"})
                self.assertTrue((home / "state.lock").exists())
            self.assertFalse((home / "state.lock").exists())

            # Stale lock owned by a dead PID is reclaimed automatically, while live PID is respected
            lock_file = home / "state.lock"
            lock_file.write_text(json.dumps({"pid": 99999999, "acquired_at": 1.0}), encoding="utf-8")
            old_ts = time.time() - 5
            os.utime(lock_file, (old_ts, old_ts))
            with state_lock(home, timeout_seconds=1.5):
                self.assertTrue(lock_file.exists())

    def test_orca_client_real_cli_argv_and_paged_worker_read(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            log_file = root / "argv.jsonl"
            fake_orca = root / "fake_orca.py"
            fake_orca.write_text(
                "import json, pathlib, sys\n"
                f"log = pathlib.Path({str(log_file)!r})\n"
                "args = sys.argv[1:]\n"
                "with log.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(json.dumps(args) + '\\n')\n"
                "if args[:2] == ['bot', 'post']:\n"
                "    idx = args.index('--text-file')\n"
                "    body = pathlib.Path(args[idx + 1]).read_text(encoding='utf-8')\n"
                "    print(json.dumps({'ok': True, 'result': {'posted': body}}))\n"
                "elif args[:2] == ['orchestration', 'run-create']:\n"
                "    idx = args.index('--objective')\n"
                "    print(json.dumps({'ok': True, 'result': {'runId': 'run-1', 'objective': args[idx + 1]}}))\n"
                "elif args[:2] == ['orchestration', 'worker-read']:\n"
                "    if '--cursor' not in args:\n"
                "        print(json.dumps({'ok': True, 'result': {'source': 'transcript', 'transcript': {'messages': [{'role': 'assistant', 'blocks': [{'type': 'text', 'text': 'page1'}]}], 'limited': True, 'nextCursor': 'cur-2'}}}))\n"
                "    else:\n"
                "        print(json.dumps({'ok': True, 'result': {'source': 'transcript', 'transcript': {'messages': [{'role': 'assistant', 'blocks': [{'type': 'text', 'text': 'OTW_WORKER_RESULT {\"ticket\":\"t\",\"outcome\":\"done\"}'}]}], 'limited': False}}}))\n"
                "elif args[:2] == ['orchestration', 'worker-start']:\n"
                "    print(json.dumps({'ok': True, 'result': {'dispatchId': 'd-1', 'state': 'running'}}))\n"
                "else:\n"
                "    print(json.dumps({'ok': True, 'result': {}}))\n",
                encoding="utf-8",
            )
            client = OrcaClient(executable=str(fake_orca), cwd=root)
            post_res = client.bot_post("hello\nworld", bot="空明")
            self.assertEqual(post_res["posted"], "hello\nworld")

            run_res = client.run_create("otw:acme/demo:main")
            self.assertEqual(run_res["runId"], "run-1")

            client.worker_start(spec="task", agent="codex", worktree=f"path:{root}", task_title="otw-dev-#1")
            full_text = client.worker_read_all_text("d-1")
            self.assertIn("page1", full_text)
            self.assertIn("OTW_WORKER_RESULT", full_text)

            recorded = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(all("--environment" in call and "local" in call for call in recorded))
            self.assertIn("--to", recorded[0])
            self.assertIn("owner", recorded[0])
            self.assertIn("--objective", recorded[1])
            self.assertIn("--task-title", recorded[2])
            self.assertNotIn("--name", recorded[2])

    def test_immutable_release_publish_compiles_all_scripts(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            preview = publish_release(home, source_root=SKILL_ROOT, apply=False)
            self.assertEqual(preview["version"], compute_release_digest(SKILL_ROOT))
            self.assertFalse(Path(preview["path"]).exists())

            applied = publish_release(home, source_root=SKILL_ROOT, apply=True)
            self.assertTrue(Path(applied["scripts_dir"]).is_dir())
            self.assertTrue((Path(applied["scripts_dir"]) / "dispatcher.py").is_file())
            self.assertTrue((Path(applied["templates_dir"]) / "dev-worker.tmpl").is_file())

    def test_publisher_check_detects_dirty_and_identity_override(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, _ = create_test_repo(Path(td))
            res_clean = check_publisher_worktree(repo, expected_repository="acme/demo")
            self.assertTrue(res_clean["ok"], res_clean)

            # Dirty file should fail clean check
            (repo / "dirty.txt").write_text("x", encoding="utf-8")
            res_dirty = check_publisher_worktree(repo, expected_repository="acme/demo")
            self.assertFalse(res_dirty["ok"])
            self.assertIn("worktree_not_clean", res_dirty["reasons"])
            (repo / "dirty.txt").unlink()

            # Local override differing from global identity must be rejected
            run_git(repo, "config", "--local", "user.name", "SomeBotOverrideName999")
            ident = check_git_identity(repo)
            self.assertFalse(ident["ok"])
            self.assertIn("git_user_name_overridden", ident["reasons"])


if __name__ == "__main__":
    unittest.main()
