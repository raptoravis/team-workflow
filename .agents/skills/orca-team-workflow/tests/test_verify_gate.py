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


if __name__ == "__main__":
    unittest.main()
