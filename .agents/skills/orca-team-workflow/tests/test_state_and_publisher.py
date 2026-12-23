"""Tests for state_store, release snapshot compilation, and publisher_check Git identity guards."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import github_api
import orca_cli
import publisher_check
from fixture_env import create_test_repo, run_git
from github_api import GitHubClient
from orca_cli import OrcaClient
from publisher_check import check_git_identity, check_publisher_worktree, common_git_dir, fetch_branch
from session_cache import api_session, parallel_reads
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

            bad_src = home / "bad_src"
            (bad_src / "scripts").mkdir(parents=True)
            (bad_src / "scripts" / "broken.py").write_text("def run():\n    return sys.argv\n", encoding="utf-8")
            with self.assertRaisesRegex(NameError, "run:sys"):
                publish_release(home / "bad_home", source_root=bad_src, apply=True)
            self.assertFalse((home / "bad_home" / "releases" / compute_release_digest(bad_src)).exists())

            bad_imp = home / "bad_imp"
            (bad_imp / "scripts").mkdir(parents=True)
            (bad_imp / "scripts" / "broken_import.py").write_text("import nonexistent_otw_module_xyz\n", encoding="utf-8")
            with self.assertRaises(ImportError):
                publish_release(home / "bad_imp_home", source_root=bad_imp, apply=True)
            self.assertFalse((home / "bad_imp_home" / "releases" / compute_release_digest(bad_imp)).exists())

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

    def test_orca_api_session_caches_deduplicates_and_invalidates_on_writes(self):
        calls: list[tuple[str, ...]] = []
        lock = threading.Lock()
        auto_state = {"id": "a1", "name": "otw:demo:default:dispatch", "prompt": "old"}

        def fake_run(cmd, *args, **kwargs):
            # cmd format: ['orca', *cli_args, '--json']
            cli_args = tuple(a for a in cmd[1:] if a != "--json")
            with lock:
                calls.append(cli_args)
            if cli_args[:2] == ("automations", "list"):
                time.sleep(0.03)
                payload = {"ok": True, "result": {"automations": [dict(auto_state)]}}
            elif cli_args[:3] == ("automations", "show", "a1"):
                payload = {"ok": True, "result": dict(auto_state)}
            elif cli_args[:3] == ("automations", "show", "a2"):
                payload = {"ok": True, "result": {"id": "a2", "name": "other"}}
            elif cli_args[:3] == ("automations", "edit", "a1"):
                auto_state["prompt"] = "new"
                payload = {"ok": True, "result": dict(auto_state)}
            else:
                raise AssertionError(cli_args)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        client = OrcaClient(executable="orca", environment="local")
        with patch.object(orca_cli.subprocess, "run", side_effect=fake_run), api_session():
            # Concurrent duplicate reads collapse to a single subprocess invocation.
            res = parallel_reads({
                "one": lambda: client.automations_list(),
                "two": lambda: client.automations_list(),
                "a1": lambda: client.automations_show("a1"),
                "a2": lambda: client.automations_show("a2"),
            })
            self.assertEqual(len(res["one"]), 1)
            self.assertEqual(res["a1"]["prompt"], "old")
            self.assertEqual(sum(1 for c in calls if c[:2] == ("automations", "list")), 1)

            # Subsequent cached read hits memory.
            self.assertEqual(client.automations_show("a1")["prompt"], "old")
            self.assertEqual(sum(1 for c in calls if c[:3] == ("automations", "show", "a1")), 1)

            # Mutating a1 invalidates automations_list and a1, while keeping unrelated a2 cached.
            client.automations_edit("a1", prompt="new")
            self.assertEqual(client.automations_show("a1")["prompt"], "new")
            self.assertEqual(client.automations_show("a2")["name"], "other")
            self.assertEqual(sum(1 for c in calls if c[:3] == ("automations", "show", "a1")), 2)
            self.assertEqual(sum(1 for c in calls if c[:3] == ("automations", "show", "a2")), 1)
            client.automations_list()
            self.assertEqual(sum(1 for c in calls if c[:2] == ("automations", "list")), 2)

    def test_github_api_session_caches_invalidates_and_parallel_sync_labels(self):
        calls: list[tuple[str, ...]] = []
        lock = threading.Lock()
        active_writes = 0
        max_concurrent_writes = 0
        labels: dict[str, dict[str, str]] = {}
        issues: dict[str, dict[str, object]] = {
            "1": {"number": 1, "title": "one", "state": "OPEN", "labels": []},
            "2": {"number": 2, "title": "two", "state": "OPEN", "labels": []},
        }

        def fake_run(cmd, *args, **kwargs):
            nonlocal active_writes, max_concurrent_writes
            cli_args = tuple(cmd[1:])
            with lock:
                calls.append(cli_args)
            if cli_args[:2] == ("label", "list"):
                time.sleep(0.02)
                with lock:
                    payload = list(labels.values())
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if cli_args[:2] in (("label", "create"), ("label", "edit")):
                with lock:
                    active_writes += 1
                    max_concurrent_writes = max(max_concurrent_writes, active_writes)
                time.sleep(0.03)
                name = cli_args[2]
                color = cli_args[cli_args.index("--color") + 1]
                desc = cli_args[cli_args.index("--description") + 1]
                with lock:
                    labels[name] = {"name": name, "color": color, "description": desc}
                    active_writes -= 1
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cli_args[:2] == ("issue", "view"):
                num = cli_args[2]
                with lock:
                    payload = dict(issues[num])
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if cli_args[:2] == ("issue", "edit"):
                num = cli_args[2]
                with lock:
                    issues[num]["labels"] = [{"name": "otw:stage:review"}]
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(cli_args)

        gh = GitHubClient("acme/demo")
        with patch.object(github_api.subprocess, "run", side_effect=fake_run), api_session():
            # Single-flight deduplication on concurrent label lists & issue views.
            res = parallel_reads({
                "l1": lambda: gh.list_labels(),
                "l2": lambda: gh.list_labels(),
                "i1": lambda: gh.get_issue(1),
                "i2": lambda: gh.get_issue(2),
            })
            self.assertEqual(res["l1"], [])
            self.assertEqual(sum(1 for c in calls if c[:2] == ("label", "list")), 1)

            # Mutating issue 1 invalidates issue 1 while keeping issue 2 cached.
            gh.edit_issue_labels(1, add=["otw:stage:review"])
            self.assertIn("otw:stage:review", gh.get_issue(1)["label_names"])
            self.assertEqual(gh.get_issue(2)["title"], "two")
            self.assertEqual(sum(1 for c in calls if c[:3] == ("issue", "view", "1")), 2)
            self.assertEqual(sum(1 for c in calls if c[:3] == ("issue", "view", "2")), 1)

            # Parallel sync_managed_labels hits cached list_labels first, creates all labels concurrently, and invalidates cache.
            sync_res = gh.sync_managed_labels(apply=True)
            self.assertGreater(len(sync_res["created"]), 10)
            self.assertGreater(max_concurrent_writes, 1)
            self.assertEqual(sum(1 for c in calls if c[:2] == ("label", "list")), 1)
            self.assertEqual(len(gh.list_labels()), len(sync_res["created"]))
            self.assertEqual(sum(1 for c in calls if c[:2] == ("label", "list")), 2)

    def test_publisher_check_session_caches_common_dir_and_fetch_branch(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, _ = create_test_repo(Path(td))
            seen_cmds: list[tuple[str, ...]] = []
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "git":
                    seen_cmds.append(tuple(cmd))
                return real_run(cmd, *args, **kwargs)

            with patch.object(publisher_check.subprocess, "run", side_effect=spy_run), api_session():
                c1 = common_git_dir(repo)
                c2 = common_git_dir(repo)
                self.assertEqual(c1, c2)
                self.assertEqual(sum(1 for c in seen_cmds if "--git-common-dir" in c), 1)

                sha1 = fetch_branch(repo, "main")
                sha2 = fetch_branch(repo, "main")
                self.assertEqual(sha1, sha2)
                self.assertEqual(sum(1 for c in seen_cmds if "fetch" in c), 1)

                # Pushing invalidates git_fetched so a subsequent fetch runs again.
                publisher_check.git(repo, "push", "origin", "main")
                sha3 = fetch_branch(repo, "main")
                self.assertEqual(sha3, sha1)
                self.assertEqual(sum(1 for c in seen_cmds if "fetch" in c), 2)


if __name__ == "__main__":
    unittest.main()
