"""Tests for cleanup_worktrees.py: closed+merged safety checks, cache gating, and remote+local removal."""

from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from pathlib import Path

from contracts import STAGE_TODO, TYPE_BUG
from cleanup_worktrees import cleanup, delete_merged_remote_branch, local_tip
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git, seed_installation
from issue_workspace import ensure_issue_worktree
from state_store import load_runtime_state, save_runtime_state


class CleanupWorktreesTests(unittest.TestCase):
    def test_cleanup_keeps_unmerged_or_open_and_removes_closed_merged(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))

            # Issue 1: closed & merged -> eligible
            i1 = gh.create_issue(title="otw:[bug] done item", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws1 = ensure_issue_worktree(repo, cfg, i1["number"], i1["title"])
            wt1 = Path(ws1["path"])
            (wt1 / "a.txt").write_text("done\n", encoding="utf-8")
            run_git(wt1, "add", "a.txt")
            run_git(wt1, "commit", "-m", "fix 1")
            run_git(wt1, "push", "origin", f"HEAD:refs/heads/{ws1['remote']}")
            # Merge into origin/main
            run_git(wt1, "push", "origin", "HEAD:refs/heads/main")
            run_git(repo, "fetch", "origin", "main")
            gh.close_issue(i1["number"])

            # Issue 2: closed but unmerged -> MUST be kept!
            i2 = gh.create_issue(title="otw:[bug] unmerged item", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws2 = ensure_issue_worktree(repo, cfg, i2["number"], i2["title"])
            wt2 = Path(ws2["path"])
            (wt2 / "b.txt").write_text("unmerged\n", encoding="utf-8")
            run_git(wt2, "add", "b.txt")
            run_git(wt2, "commit", "-m", "unmerged 2")
            gh.close_issue(i2["number"])

            rt = load_runtime_state(state)
            rt["issues"][str(i1["number"])] = {"issue_number": i1["number"], "workspace": ws1}
            rt["issues"][str(i2["number"])] = {"issue_number": i2["number"], "workspace": ws2}
            save_runtime_state(state, rt)

            # Preview
            prev = cleanup(state, apply=False, gh=gh, orca=orca)
            self.assertEqual([r["issue"] for r in prev["eligible"]], [i1["number"]])
            self.assertEqual([r["issue"] for r in prev["kept"]], [i2["number"]])
            self.assertTrue(wt1.exists())

            # Apply cleanup for issue 1
            applied = cleanup(state, issues=(i1["number"],), apply=True, gh=gh, orca=orca)
            self.assertEqual(len(applied["removed"]), 1)
            self.assertEqual(applied["failed"], [])
            self.assertIn("remote", applied["removed"][0]["completed"])
            self.assertIn("worktree", applied["removed"][0]["completed"])
            self.assertIn("local", applied["removed"][0]["completed"])
            self.assertFalse(wt1.exists())
            self.assertIsNone(local_tip(repo, ws1["branch"]))
            # Remote delivery branch deleted
            refs = run_git(bare, "for-each-ref", f"refs/heads/{ws1['remote']}")
            self.assertEqual(refs, "")
            # Issue 2 untouched
            self.assertTrue(wt2.exists())

            # Already-cleaned Issue 1 must NOT pollute `kept` on subsequent previews
            prev_after = cleanup(state, apply=False, gh=gh, orca=orca)
            self.assertEqual([r["issue"] for r in prev_after["kept"]], [i2["number"]])

            # Simulate interrupted partial cleanup: Issue 3 worktree already deleted, but local branch remains
            i3 = gh.create_issue(title="otw:[bug] partial cleanup", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws3 = ensure_issue_worktree(repo, cfg, i3["number"], i3["title"])
            wt3 = Path(ws3["path"])
            run_git(repo, "worktree", "remove", "--", str(wt3))
            gh.close_issue(i3["number"])
            rt = load_runtime_state(state)
            rt["issues"][str(i3["number"])] = {"issue_number": i3["number"], "workspace": ws3}
            save_runtime_state(state, rt)

            resumed = cleanup(state, issues=(i3["number"],), apply=True, gh=gh, orca=orca)
            self.assertEqual(len(resumed["removed"]), 1)
            self.assertIn("local", resumed["removed"][0]["completed"])
            self.assertIsNone(local_tip(repo, ws3["branch"]))

    def test_cleanup_fetches_missing_target_sha_and_removes_remote_workspaces_and_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))

            # Create issue, push to remote delivery branch, and create a merge commit directly in bare
            # WITHOUT fetching origin/main into local repo first!
            i1 = gh.create_issue(title="otw:[bug] remote merge commit", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws1 = ensure_issue_worktree(repo, cfg, i1["number"], i1["title"])
            wt1 = Path(ws1["path"])
            (wt1 / "m.txt").write_text("merged\n", encoding="utf-8")
            run_git(wt1, "add", "m.txt")
            run_git(wt1, "commit", "-m", "fix remote")
            head_sha = run_git(wt1, "rev-parse", "HEAD")
            run_git(wt1, "push", "origin", f"HEAD:refs/heads/{ws1['remote']}")
            # Advance origin/main with a brand-new commit not yet in local repo's object store.
            base_tree = run_git(bare, "rev-parse", f"{head_sha}^{{tree}}")
            base_main = run_git(bare, "rev-parse", "refs/heads/main")
            merge_sha = run_git(
                bare,
                "-c", "user.name=GitHub", "-c", "user.email=noreply@github.com",
                "commit-tree", base_tree, "-p", base_main, "-p", head_sha, "-m", "Merge PR",
            )
            run_git(bare, "update-ref", "refs/heads/main", merge_sha)
            gh.close_issue(i1["number"])

            rt = load_runtime_state(state)
            rt["issues"][str(i1["number"])] = {
                "issue_number": i1["number"],
                "workspace": ws1,
                "remote_workspaces": {"gpu-box": "id:remote-wt-42"},
                "published": {"pr_number": 7, "head_sha": head_sha, "remote_branch": ws1["remote"]},
                "merged": {"pr_number": 7, "merge_sha": merge_sha},
            }
            save_runtime_state(state, rt)

            # delete_merged_remote_branch refuses when expected_sha does not match
            refused = delete_merged_remote_branch(repo, cfg, rt["issues"][str(i1["number"])], ws1["remote"], expected_sha="f" * 40)
            self.assertFalse(refused["deleted"])
            self.assertEqual(refused["skipped"], "remote_branch_moved")

            # Full cleanup fetches missing merge_sha, deletes remote branch, remote Orca worktree, local worktree, local branch!
            applied = cleanup(state, issues=(i1["number"],), apply=True, include_caches=True, gh=gh, orca=orca)
            self.assertEqual(applied["failed"], [])
            self.assertEqual(len(applied["removed"]), 1)
            completed = applied["removed"][0]["completed"]
            self.assertIn("remote", completed)
            self.assertIn("remote_worktree", completed)
            self.assertIn("worktree", completed)
            self.assertIn("local", completed)
            self.assertFalse(wt1.exists())
            self.assertIsNone(local_tip(repo, ws1["branch"]))
            self.assertEqual(run_git(bare, "for-each-ref", f"refs/heads/{ws1['remote']}"), "")
            self.assertTrue(
                any(
                    r["removed"] == "id:remote-wt-42"
                    and r["delete_branch"] is True
                    and r["environment"] == "gpu-box"
                    for r in orca.removed_worktrees
                )
            )
            rt_after = load_runtime_state(state)
            self.assertEqual(rt_after["issues"][str(i1["number"])]["workspace"]["state"], "cleaned")
            self.assertNotIn("remote_workspaces", rt_after["issues"][str(i1["number"])])

    def test_remote_workspace_removal_error_is_not_retried_without_environment(self):
        class StrictOrca(FakeOrcaClient):
            def worktree_rm(self, selector, **kwargs):
                if kwargs.get("environment"):
                    raise TypeError("boom from remote environment")
                return super().worktree_rm(selector, **kwargs)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = StrictOrca(repo_path=str(repo))

            i1 = gh.create_issue(title="otw:[bug] remote env failure", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws1 = ensure_issue_worktree(repo, cfg, i1["number"], i1["title"])
            wt1 = Path(ws1["path"])
            (wt1 / "e.txt").write_text("x\n", encoding="utf-8")
            run_git(wt1, "add", "e.txt")
            run_git(wt1, "commit", "-m", "fix env")
            run_git(wt1, "push", "origin", f"HEAD:refs/heads/{ws1['remote']}")
            run_git(wt1, "push", "origin", "HEAD:refs/heads/main")
            run_git(repo, "fetch", "origin", "main")
            gh.close_issue(i1["number"])

            rt = load_runtime_state(state)
            rt["issues"][str(i1["number"])] = {
                "issue_number": i1["number"],
                "workspace": ws1,
                "remote_workspaces": {"gpu-box": "id:remote-wt-1"},
            }
            save_runtime_state(state, rt)

            res = cleanup(state, issues=(i1["number"],), apply=True, gh=gh, orca=orca)
            self.assertEqual(len(res["failed"]), 1)
            self.assertEqual(res["removed"], [])
            # No fallback call without --environment may have removed anything (e.g. a same-named local worktree).
            self.assertEqual(orca.removed_worktrees, [])
            self.assertTrue(wt1.exists())
            self.assertIn("remote_workspaces", load_runtime_state(state)["issues"][str(i1["number"])])

    def test_cleanup_removes_previous_workspaces_and_deliveries_and_atomic_sync_failure_preserves_candidate(self):
        from issue_workspace import sync_worktree_to_target

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))

            # 1. Closed merged issue with rotated previous_workspaces + previous_deliveries cleans BOTH old and new worktrees/branches!
            i1 = gh.create_issue(title="otw:[bug] rotated regression item", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws_prev = ensure_issue_worktree(repo, cfg, i1["number"], i1["title"])
            wt_prev = Path(ws_prev["path"])
            (wt_prev / "v1.txt").write_text("v1\n", encoding="utf-8")
            run_git(wt_prev, "add", "v1.txt")
            run_git(wt_prev, "commit", "-m", "fix v1")
            sha_v1 = run_git(wt_prev, "rev-parse", "HEAD")
            run_git(wt_prev, "push", "origin", f"HEAD:refs/heads/{ws_prev['remote']}")
            run_git(wt_prev, "push", "origin", "HEAD:refs/heads/main")

            ws_cur = ensure_issue_worktree(repo, cfg, i1["number"], i1["title"], base_sha=sha_v1, after_pr=100)
            wt_cur = Path(ws_cur["path"])
            (wt_cur / "v2.txt").write_text("v2\n", encoding="utf-8")
            run_git(wt_cur, "add", "v2.txt")
            run_git(wt_cur, "commit", "-m", "fix v2")
            sha_v2 = run_git(wt_cur, "rev-parse", "HEAD")
            run_git(wt_cur, "push", "origin", f"HEAD:refs/heads/{ws_cur['remote']}")
            run_git(wt_cur, "push", "origin", "HEAD:refs/heads/main")
            run_git(repo, "fetch", "origin", "main")
            gh.close_issue(i1["number"])

            rt = load_runtime_state(state)
            rt["issues"][str(i1["number"])] = {
                "issue_number": i1["number"],
                "workspace": ws_cur,
                "published": {"pr_number": 101, "head_sha": sha_v2, "remote_branch": ws_cur["remote"]},
                "merged": {"pr_number": 101, "merge_sha": sha_v2},
                "previous_workspaces": [ws_prev],
                "previous_deliveries": [{
                    "published": {"pr_number": 100, "head_sha": sha_v1, "remote_branch": ws_prev["remote"]},
                    "merged": {"pr_number": 100, "merge_sha": sha_v1},
                }],
            }
            save_runtime_state(state, rt)

            res = cleanup(state, issues=(i1["number"],), apply=True, gh=gh, orca=orca)
            self.assertEqual(res["failed"], [])
            self.assertEqual(len(res["removed"]), 2)
            self.assertFalse(wt_prev.exists())
            self.assertFalse(wt_cur.exists())
            self.assertIsNone(local_tip(repo, ws_prev["branch"]))
            self.assertIsNone(local_tip(repo, ws_cur["branch"]))
            self.assertEqual(run_git(bare, "for-each-ref", f"refs/heads/{ws_prev['remote']}"), "")
            self.assertEqual(run_git(bare, "for-each-ref", f"refs/heads/{ws_cur['remote']}"), "")
            saved_item = load_runtime_state(state)["issues"][str(i1["number"])]
            self.assertEqual(saved_item["workspace"]["state"], "cleaned")
            self.assertEqual(saved_item["previous_workspaces"][0]["state"], "cleaned")
            self.assertEqual(saved_item["previous_deliveries"][0]["state"], "cleaned")

            # 2. Atomic git apply --3way failure (file vs directory collision leaving 0 unmerged entries) restores candidate without advancing base_sha!
            run_git(repo, "reset", "--hard", "origin/main")
            (repo / "clash").write_text("file-v0\n", encoding="utf-8")
            run_git(repo, "add", "clash")
            run_git(repo, "commit", "-m", "add clash file")
            run_git(repo, "push", "origin", "main")
            old_base = run_git(repo, "rev-parse", "HEAD")

            i2 = gh.create_issue(title="otw:[bug] atomic apply clash", body="d", labels=[TYPE_BUG, STAGE_TODO])
            ws2 = ensure_issue_worktree(repo, cfg, i2["number"], i2["title"], base_sha=old_base)
            wt2 = Path(ws2["path"])
            (wt2 / "clash").write_text("candidate-edit-preserved\n", encoding="utf-8")
            run_git(wt2, "add", "clash")
            rt = load_runtime_state(state)
            rt["issues"][str(i2["number"])] = {"issue_number": i2["number"], "workspace": ws2}
            save_runtime_state(state, rt)

            # Upstream replaces file `clash` with directory `clash/nested.txt`!
            run_git(repo, "rm", "clash")
            (repo / "clash").mkdir()
            (repo / "clash" / "nested.txt").write_text("dir-now\n", encoding="utf-8")
            run_git(repo, "add", "clash/nested.txt")
            run_git(repo, "commit", "-m", "replace file with dir")
            run_git(repo, "push", "origin", "main")

            import subprocess
            import issue_workspace
            real_run = subprocess.run

            def atomic_fail_apply(cmd, *a, **kw):
                if isinstance(cmd, list) and "apply" in cmd and "--3way" in cmd:
                    return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"error: clash: cannot overwrite directory with file")
                return real_run(cmd, *a, **kw)

            with unittest.mock.patch.object(issue_workspace.subprocess, "run", side_effect=atomic_fail_apply):
                sync_res = sync_worktree_to_target(state, i2["number"])
            self.assertFalse(sync_res["ok"])
            self.assertFalse(sync_res["conflicts_staged"])
            self.assertEqual(sync_res["conflicted_files"], [])
            # Worktree still has candidate's file content AND base_sha was NOT advanced onto an empty worktree!
            self.assertEqual((wt2 / "clash").read_text(encoding="utf-8"), "candidate-edit-preserved\n")
            self.assertEqual(load_runtime_state(state)["issues"][str(i2["number"])]["workspace"]["base_sha"], old_base)

    def _merged_closed_issue(self, root, *, repository="acme/demo", branch="main", setup=None):
        bare, repo, state = create_test_repo(root, repository=repository, branch=branch)
        if setup:
            setup(repo)
            run_git(repo, "push", "origin", branch)
        cfg = seed_installation(state, repo, repository=repository, branch=branch)
        gh = FakeGitHubClient(repository, bare_remote=bare)
        orca = FakeOrcaClient(repo_path=str(repo), repository=repository)
        issue = gh.create_issue(title="otw:[bug] merged item", body="d", labels=[TYPE_BUG, STAGE_TODO])
        ws = ensure_issue_worktree(repo, cfg, issue["number"], issue["title"])
        wt = Path(ws["path"])
        (wt / "fix.txt").write_text("fix\n", encoding="utf-8")
        run_git(wt, "add", "fix.txt")
        run_git(wt, "commit", "-m", "fix")
        run_git(wt, "push", "origin", f"HEAD:refs/heads/{ws['remote']}")
        run_git(wt, "push", "origin", f"HEAD:refs/heads/{branch}")
        run_git(repo, "fetch", "origin", branch)
        gh.close_issue(issue["number"])
        rt = load_runtime_state(state)
        rt["issues"][str(issue["number"])] = {"issue_number": issue["number"], "workspace": ws}
        save_runtime_state(state, rt)
        return bare, repo, state, cfg, gh, orca, issue, ws, wt

    def test_doki_generated_outputs_and_only_test_databases_are_cleanable(self):
        def setup(repo):
            (repo / ".gitignore").write_text("backend/data/\nbackend/.venv/\nfrontend/.next/\n", encoding="utf-8")
            gen = repo / "frontend/src/i18n/gameplay-slice.generated.json"
            gen.parent.mkdir(parents=True)
            gen.write_text("{}\n", encoding="utf-8")
            run_git(repo, "add", ".gitignore", "frontend")
            run_git(repo, "commit", "-m", "doki layout")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state, cfg, gh, orca, issue, ws, wt = self._merged_closed_issue(
                root, repository="raptoravis/dokiworlds", branch="dev", setup=setup)
            num = issue["number"]
            (wt / "frontend/src/i18n/gameplay-slice.generated.json").write_text('{"x":1}\n', encoding="utf-8")
            for rel in (f"backend/data/bmtx{num}-e2e-6.db-shm", "backend/data/pytest-import.db",
                        "backend/.venv/pyvenv.cfg", "frontend/.next/build"):
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                (wt / rel).write_text("x", encoding="utf-8")
            # An unrelated ignored data file must block cleanup.
            (wt / "backend/data/app.db").write_text("real", encoding="utf-8")
            prev = cleanup(state, apply=False, gh=gh, orca=orca)
            self.assertEqual(prev["eligible"], [])
            self.assertIn("backend/data", prev["kept"][0]["reason"])
            (wt / "backend/data/app.db").unlink()

            prev = cleanup(state, apply=False, gh=gh, orca=orca)
            self.assertEqual([r["issue"] for r in prev["eligible"]], [num])
            self.assertEqual(prev["eligible"][0]["generated"], ["frontend/src/i18n/gameplay-slice.generated.json"])
            self.assertTrue((wt / "frontend/.next/build").exists())  # preview is read-only

            applied = cleanup(state, issues=(num,), apply=True, gh=gh, orca=orca)
            self.assertEqual(applied["failed"], [])
            self.assertIn("generated", applied["removed"][0]["completed"])
            self.assertFalse(wt.exists())

    def test_non_doki_repository_keeps_ignored_outputs_and_generated_edits(self):
        def setup(repo):
            (repo / ".gitignore").write_text("backend/data/\n", encoding="utf-8")
            run_git(repo, "add", ".gitignore")
            run_git(repo, "commit", "-m", "ignore data")

        with tempfile.TemporaryDirectory() as td:
            bare, repo, state, cfg, gh, orca, issue, ws, wt = self._merged_closed_issue(
                Path(td).resolve(), setup=setup)
            (wt / "backend/data").mkdir(parents=True)
            (wt / "backend/data/pytest-import.db").write_text("x", encoding="utf-8")
            prev = cleanup(state, apply=False, gh=gh, orca=orca)
            self.assertEqual(prev["eligible"], [])
            self.assertIn("Git 忽略", prev["kept"][0]["reason"])

    def test_assume_unchanged_and_skip_worktree_block_cleanup(self):
        for flag in ("--assume-unchanged", "--skip-worktree"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as td:
                bare, repo, state, cfg, gh, orca, issue, ws, wt = self._merged_closed_issue(Path(td).resolve())
                run_git(wt, "update-index", flag, "README.md")
                (wt / "README.md").write_text("hidden edit\n", encoding="utf-8")
                prev = cleanup(state, apply=False, gh=gh, orca=orca)
                self.assertEqual(prev["eligible"], [])
                self.assertIn("assume-unchanged", prev["kept"][0]["reason"])
                self.assertTrue(wt.exists())

    def test_remote_heads_batch_chunks_candidate_refs(self):
        import cleanup_worktrees as sweep

        with tempfile.TemporaryDirectory() as td:
            bare, repo, state = create_test_repo(Path(td).resolve())
            names = [f"fix/b{i}" for i in range(5)]
            for name in names:
                run_git(repo, "push", "origin", f"HEAD:refs/heads/{name}")
            calls = []
            real_git = sweep.git

            def spy(path, *args, **kw):
                if args and args[0] == "ls-remote":
                    calls.append(args)
                return real_git(path, *args, **kw)

            with unittest.mock.patch.object(sweep, "REMOTE_CHUNK", 2), unittest.mock.patch.object(sweep, "git", spy):
                default, target_sha, remote_map = sweep.remote_heads_batch(repo, "main", names + ["missing"])
            self.assertEqual(default, "main")
            self.assertEqual(sorted(remote_map), sorted(names))
            self.assertEqual(len(calls), 3)

    def test_gh_fallback_treats_only_missing_reference_as_already_deleted(self):
        import cleanup_worktrees as sweep

        for message, already in (("gh: Reference does not exist (HTTP 422)", True), ("HTTP 404: Not Found", True),
                                 ("HTTP 422: Protected branch", False)):
            with self.subTest(message=message), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                bare, repo, state = create_test_repo(root)
                cfg = seed_installation(state, repo)
                run_git(repo, "checkout", "-b", "fix/x")
                (repo / "x.txt").write_text("x\n", encoding="utf-8")
                run_git(repo, "add", "x.txt")
                run_git(repo, "commit", "-m", "x")
                run_git(repo, "push", "origin", "HEAD:refs/heads/fix/x")
                run_git(repo, "push", "origin", "HEAD:refs/heads/main")
                run_git(repo, "fetch", "origin", "main")

                class Gh(FakeGitHubClient):
                    def api(self, endpoint, *, method="GET", expect_json=True, timeout=45):
                        if method == "DELETE":
                            raise RuntimeError(message)
                        return super().api(endpoint, method=method, expect_json=expect_json, timeout=timeout)

                real_git = sweep.git

                def fail_push(path, *args, **kw):
                    if args and "push" in args:
                        raise RuntimeError("push rejected")
                    return real_git(path, *args, **kw)

                with unittest.mock.patch.object(sweep, "git", fail_push):
                    if already:
                        res = sweep.delete_merged_remote_branch(repo, cfg, {}, "fix/x", gh=Gh(bare_remote=bare))
                        self.assertTrue(res.get("already_deleted"))
                        self.assertFalse(res["deleted"])
                    else:
                        with self.assertRaises(RuntimeError):
                            sweep.delete_merged_remote_branch(repo, cfg, {}, "fix/x", gh=Gh(bare_remote=bare))


if __name__ == "__main__":
    unittest.main()
