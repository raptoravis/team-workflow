"""Tests for cleanup_worktrees.py: closed+merged safety checks, cache gating, and remote+local removal."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contracts import STAGE_TODO, TYPE_BUG
from cleanup_worktrees import cleanup, local_tip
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


if __name__ == "__main__":
    unittest.main()
