"""Tests for dev_checks.py and verify_gate.py (stage1, deliver, CI modes, merge authorization, and stage2)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from contracts import STAGE_CI, STAGE_DELIVER, STAGE_VERIFY_1, STAGE_VERIFY_2, TYPE_BUG, TYPE_OPTIMIZATION
from dev_checks import run_dev_checks
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git, seed_installation
from issue_workspace import ensure_issue_worktree, sync_worktree_to_target
from state_store import load_config, load_runtime_state, save_runtime_state
from verify_gate import evaluate_ci_checks, main as verify_main, verify_ci, verify_deliver, verify_stage1, verify_stage2


class VerifyGateTests(unittest.TestCase):
    def test_ci_policy_evaluation_modes(self):
        # GitHub Actions CheckRun payload where workflowName="CI" and name="test" must match "CI / test"
        pr_actions = {
            "statusCheckRollup": [{"__typename": "CheckRun", "workflowName": "CI", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
            "mergeStateStatus": "CLEAN",
        }
        self.assertEqual(evaluate_ci_checks(pr_actions, {"ci_mode": "configured", "ci_checks": ["CI / test"]})["decision"], "pass")
        self.assertEqual(evaluate_ci_checks(pr_actions, {"ci_mode": "configured", "ci_checks": ["Missing"]})["decision"], "human")

        # StatusContext with state="EXPECTED" must be treated as pending, NEVER passing!
        pr_status_expected = {
            "statusCheckRollup": [{"__typename": "StatusContext", "context": "CI / test", "state": "EXPECTED"}],
        }
        self.assertEqual(evaluate_ci_checks(pr_status_expected, {"ci_mode": "configured", "ci_checks": ["CI / test"]})["decision"], "pending")

        pr_pending = {"statusCheckRollup": [{"name": "CI / test", "status": "IN_PROGRESS", "conclusion": ""}]}
        self.assertEqual(evaluate_ci_checks(pr_pending, {"ci_mode": "configured", "ci_checks": ["CI / test"]})["decision"], "pending")

        pr_fail = {"statusCheckRollup": [{"name": "CI / test", "status": "COMPLETED", "conclusion": "FAILURE"}]}
        self.assertEqual(evaluate_ci_checks(pr_fail, {"ci_mode": "configured", "ci_checks": ["CI / test"]})["decision"], "fail")

        self.assertEqual(evaluate_ci_checks({"statusCheckRollup": []}, {"ci_mode": "verify-only"})["decision"], "pass")
        self.assertEqual(evaluate_ci_checks({"statusCheckRollup": []}, {"ci_mode": "strict"})["decision"], "human")

    def test_full_dev_check_to_stage1_deliver_ci_merge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, merge_policy="auto", verify_commit="allow", verify_push="allow", verify_merge="allow")
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            issue = gh.create_issue(title="otw:[bug] fix calc", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])

            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt_path = Path(ws["path"])
            (wt_path / "fix.txt").write_text("fixed\n", encoding="utf-8")
            run_git(wt_path, "add", "fix.txt")

            ev_dir = root / "evidence"
            dev_res = run_dev_checks(
                wt_path, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=ws["base_sha"], evidence_dir=ev_dir,
            )
            self.assertTrue(dev_res["ok"], dev_res)

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dev_res["candidate"],
            }
            save_runtime_state(state, rt)

            # Stage 1
            s1 = verify_stage1(state, issue["number"], gh=gh)
            self.assertTrue(s1["ok"])
            self.assertEqual(s1["outcome"], "tested")

            # Advance to deliver & run deliver (commits, pushes fix/otw-*, opens PR)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_DELIVER
            save_runtime_state(state, rt)
            d_res = verify_deliver(state, issue["number"], gh=gh, orca=orca)
            self.assertTrue(d_res["ok"], d_res)
            pr_num = d_res["pr_number"]
            self.assertIn(pr_num, gh.prs)

            # Advance to CI with green check -> auto merges!
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_CI
            save_runtime_state(state, rt)
            gh.prs[pr_num]["statusCheckRollup"] = [{"name": "CI / test", "status": "COMPLETED", "conclusion": "SUCCESS"}]
            ci_res = verify_ci(state, issue["number"], gh=gh)
            self.assertTrue(ci_res["ok"], ci_res)
            self.assertEqual(ci_res["outcome"], "passed")  # fast-forward merge

    def test_optimization_issue_respects_independent_authorization(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, verify_commit="allow", verify_push="allow", verify_merge="allow")
            gh = FakeGitHubClient(bare_remote=bare)
            issue = gh.create_issue(title="otw:[opt] speed up", body="d", labels=[TYPE_OPTIMIZATION, STAGE_DELIVER])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {"issue_number": issue["number"], "stage": STAGE_DELIVER, "workspace": ws}
            save_runtime_state(state, rt)

            # Optimization commit/push defaults to deny -> must stop with human
            d_res = verify_deliver(state, issue["number"], gh=gh)
            self.assertFalse(d_res["ok"])
            self.assertEqual(d_res["outcome"], "human")
            self.assertEqual(d_res["reason"], "delivery_git_authorization_missing")

    def test_cli_requires_checks_and_outdated_sync_rework_delivery(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, merge_policy="manual", verify_commit="allow", verify_push="allow", verify_merge="deny")
            gh = FakeGitHubClient(bare_remote=bare)
            issue = gh.create_issue(title="otw:[bug] rebase rework", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])

            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt_path = Path(ws["path"])
            (wt_path / "fix.txt").write_text("v1\n", encoding="utf-8")
            run_git(wt_path, "add", "fix.txt")
            dev1 = run_dev_checks(wt_path, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t1", base_sha=ws["base_sha"])

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dev1["candidate"],
            }
            save_runtime_state(state, rt)

            # CLI without --check must refuse empty checks!
            rc_missing = verify_main(["--state-dir", str(state), "--issue", str(issue["number"]), "--action", "stage1"])
            self.assertEqual(rc_missing, 1)

            # First delivery commits and pushes v1
            s1 = verify_stage1(state, issue["number"], commands=["python -c \"print('ok')\""], require_checks=True)
            self.assertTrue(s1["ok"])
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_DELIVER
            save_runtime_state(state, rt)
            d1 = verify_deliver(state, issue["number"], gh=gh)
            self.assertTrue(d1["ok"])
            self.assertIn("Refs #", gh.prs[d1["pr_number"]]["body"])

            # Advance origin/main with an upstream commit -> sync_worktree_to_target rebases & keeps candidate staged!
            (repo / "upstream.txt").write_text("upstream\n", encoding="utf-8")
            run_git(repo, "add", "upstream.txt")
            run_git(repo, "commit", "-m", "upstream move")
            run_git(repo, "push", "origin", "main")

            sync_res = sync_worktree_to_target(state, issue["number"])
            self.assertTrue(sync_res["ok"], sync_res)
            dev2 = run_dev_checks(wt_path, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t2", base_sha=sync_res["base_sha"])
            self.assertTrue(dev2["ok"], dev2)

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["candidate"] = dev2["candidate"]
            rt["issues"][str(issue["number"])]["stage"] = STAGE_VERIFY_1
            save_runtime_state(state, rt)
            verify_stage1(state, issue["number"], commands=["python -c \"print('ok')\""], require_checks=True)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_DELIVER
            save_runtime_state(state, rt)
            # Re-delivery after rebase pushes safely via --force-with-lease to fix/otw-*!
            d2 = verify_deliver(state, issue["number"], gh=gh)
            self.assertTrue(d2["ok"], d2)

    def test_conflict_returns_outdated_transient_ci_reruns_and_3way_conflict_staging(self):
        # 1. Merge conflicts and strict BEHIND return 'outdated' (auto-rebase) instead of 'human', while ACTION_REQUIRED returns 'human'
        pr_conflict = {
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "statusCheckRollup": [{"name": "CI / test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        self.assertEqual(evaluate_ci_checks(pr_conflict, {"ci_mode": "configured", "ci_checks": ["CI / test"]})["decision"], "outdated")
        pr_behind_strict = {
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "BEHIND",
            "statusCheckRollup": [{"name": "CI / test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        self.assertEqual(evaluate_ci_checks(pr_behind_strict, {"ci_mode": "strict", "ci_checks": []})["decision"], "outdated")
        pr_action_req = {
            "statusCheckRollup": [{"name": "CI / test", "status": "COMPLETED", "conclusion": "ACTION_REQUIRED"}],
        }
        self.assertEqual(evaluate_ci_checks(pr_action_req, {"ci_mode": "configured", "ci_checks": ["CI / test"]})["decision"], "human")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, merge_policy="auto", verify_commit="allow", verify_push="allow", verify_merge="allow")
            gh = FakeGitHubClient(bare_remote=bare)

            # 2. Transient TIMED_OUT check triggers one automatic workflow rerun before rejecting
            issue = gh.create_issue(title="otw:[bug] flaky ci", body="d", labels=[TYPE_BUG, STAGE_CI])
            pr = gh.create_pr(head="main", base="main", title="pr", body="Refs #1")
            gh.prs[pr["number"]]["headRefOid"] = "a" * 40
            gh.prs[pr["number"]]["statusCheckRollup"] = [{
                "name": "CI / test",
                "status": "COMPLETED",
                "conclusion": "TIMED_OUT",
                "detailsUrl": "https://github.com/acme/demo/actions/runs/54321/job/99",
            }]
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_CI,
                "published": {"pr_number": pr["number"], "head_sha": "a" * 40, "remote_branch": "fix/otw-1"},
            }
            save_runtime_state(state, rt)

            rerun_res = verify_ci(state, issue["number"], gh=gh)
            self.assertEqual(rerun_res["outcome"], "awaiting_ci")
            self.assertEqual(rerun_res["reason"], "transient_ci_auto_rerun")
            self.assertEqual(gh.reran_workflows, [54321])
            # Second timeout on same head_sha is not endlessly re-triggered -> rejects to Dev
            second_res = verify_ci(state, issue["number"], gh=gh)
            self.assertEqual(second_res["outcome"], "reject")

            # 3. 3-way conflict staging in sync_worktree_to_target advances base_sha and stages conflict markers without losing work
            (repo / "shared.txt").write_text("line1\norig\nline3\n", encoding="utf-8")
            run_git(repo, "add", "shared.txt")
            run_git(repo, "commit", "-m", "add shared")
            run_git(repo, "push", "origin", "main")

            i2 = gh.create_issue(title="otw:[bug] conflict sync", body="d", labels=[TYPE_BUG])
            ws2 = ensure_issue_worktree(repo, config, i2["number"], i2["title"])
            wt2 = Path(ws2["path"])
            (wt2 / "shared.txt").write_text("line1\ncandidate-side\nline3\n", encoding="utf-8")
            run_git(wt2, "add", "shared.txt")
            rt = load_runtime_state(state)
            rt["issues"][str(i2["number"])] = {"issue_number": i2["number"], "workspace": ws2}
            save_runtime_state(state, rt)

            # Upstream modifies the same line on origin/main
            (repo / "shared.txt").write_text("line1\nupstream-side\nline3\n", encoding="utf-8")
            run_git(repo, "add", "shared.txt")
            run_git(repo, "commit", "-m", "upstream edit")
            run_git(repo, "push", "origin", "main")
            latest_main = run_git(repo, "rev-parse", "HEAD")

            sync_conflict = sync_worktree_to_target(state, i2["number"])
            self.assertFalse(sync_conflict["ok"])
            self.assertTrue(sync_conflict["conflicts_staged"])
            self.assertEqual(sync_conflict["base_sha"], latest_main)
            self.assertIn("shared.txt", sync_conflict["conflicted_files"])
            # Dev resolves markers directly in worktree without needing `git commit`!
            (wt2 / "shared.txt").write_text("line1\nresolved-both\nline3\n", encoding="utf-8")
            run_git(wt2, "add", "shared.txt")
            dev_resolved = run_dev_checks(
                wt2, repository="acme/demo", branch="main", issue_number=i2["number"],
                ticket="t-res", base_sha=latest_main,
            )
            self.assertTrue(dev_resolved["ok"], dev_resolved)

    def test_parallel_tree_cache_and_stage2_baseline_failure_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)

            # Commit a pre-existing broken test file on base main
            (repo / "check_suite.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
            run_git(repo, "add", "check_suite.py")
            run_git(repo, "commit", "-m", "baseline with pre-existing failure")
            run_git(repo, "push", "origin", "main")
            base_sha = run_git(repo, "rev-parse", "HEAD")

            issue = gh.create_issue(title="otw:[bug] unrelated fix", body="d", labels=[TYPE_BUG, STAGE_VERIFY_2])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt = Path(ws["path"])
            (wt / "feature.py").write_text("X = 42\n", encoding="utf-8")
            run_git(wt, "add", "feature.py")

            # Parallel dev_checks + tree cache reuse on second run
            cache_dir = state / "dev-check-cache"
            cmds = ['python -c "import feature; assert feature.X == 42"', 'python -c "print(123)"']
            first_check = run_dev_checks(
                wt, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=base_sha, commands=cmds, cache_dir=cache_dir,
            )
            self.assertTrue(first_check["ok"])
            self.assertTrue(all(not c["reused"] for c in first_check["commands"]))
            second_check = run_dev_checks(
                wt, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=base_sha, commands=cmds, cache_dir=cache_dir,
            )
            self.assertTrue(second_check["ok"])
            self.assertTrue(all(c["reused"] for c in second_check["commands"]))

            # Merge feature onto origin/main, then run stage2 including the pre-existing failing check_suite.py
            run_git(wt, "commit", "-m", "merge feature")
            run_git(wt, "push", "origin", "HEAD:refs/heads/main")
            merge_sha = run_git(wt, "rev-parse", "HEAD")

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_2,
                "candidate": {"base_sha": base_sha, "tree_sha": first_check["candidate"]["tree_sha"], "staged_files": ["feature.py"]},
                "merged": {"pr_number": 101, "merge_sha": merge_sha, "fast_forward": False},
            }
            save_runtime_state(state, rt)

            s2 = verify_stage2(
                state,
                issue["number"],
                commands=['python -c "import feature; assert feature.X == 42"', "python check_suite.py"],
                require_checks=True,
                gh=gh,
            )
            self.assertTrue(s2["ok"], s2)
            self.assertEqual(s2["outcome"], "passed")
            self.assertEqual(s2["baseline_excused_commands"], ["python check_suite.py"])
            self.assertTrue(s2["baseline_followup"]["created"])


if __name__ == "__main__":
    unittest.main()
