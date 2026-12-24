"""Tests for cleanup_worktrees.py: closed+merged safety checks, cache gating, and remote+local removal."""

from __future__ import annotations

import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
