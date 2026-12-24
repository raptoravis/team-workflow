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

    def test_stage1_dirty_worktree_upstream_baseline_structured_failures_and_receipt_guards(self):
        import json
        from verification_receipt import record_verification_receipt, verify_stored_receipt

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, merge_policy="auto", verify_commit="allow", verify_push="allow", verify_merge="allow")
            gh = FakeGitHubClient(bare_remote=bare)

            # Commit a runner that emits pytest-style FAILED lines based on failures.txt
            (repo / "failures.txt").write_text("tests/test_legacy.py::test_old\n", encoding="utf-8")
            (repo / "run_suite.py").write_text(
                "import pathlib, sys\n"
                "items = [l.strip() for l in pathlib.Path('failures.txt').read_text(encoding='utf-8').splitlines() if l.strip()]\n"
                "for item in items:\n"
                "    print(f'FAILED {item} - AssertionError')\n"
                "sys.exit(1 if items else 0)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "failures.txt", "run_suite.py")
            run_git(repo, "commit", "-m", "seed baseline suite")
            run_git(repo, "push", "origin", "main")
            base_sha = run_git(repo, "rev-parse", "HEAD")

            issue = gh.create_issue(title="otw:[bug] feature work", body="Fix feature", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt = Path(ws["path"])
            (wt / "ok.py").write_text("OK = True\n", encoding="utf-8")
            run_git(wt, "add", "ok.py")
            dc = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t1", base_sha=base_sha)
            self.assertTrue(dc["ok"])

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dc["candidate"],
                "active_worker": {"ticket": "tk-v1", "role": "verify"},
            }
            save_runtime_state(state, rt)

            # 1. Dirty worktree (untracked file or unstaged edit) is rejected with dirty_worktree_since_review
            (wt / "sneaky.py").write_text("SNEAKY = 1\n", encoding="utf-8")
            dirty_res = verify_stage1(state, issue["number"], commands=['python -c "print(1)"'], gh=gh)
            self.assertFalse(dirty_res["ok"])
            self.assertEqual(dirty_res["reason"], "dirty_worktree_since_review")
            (wt / "sneaky.py").unlink()

            # 2. Required OTW_TEST case failing in output is NEVER excused as baseline
            gh.issues[issue["number"]]["body"] = "Fix\nOTW_TEST: tests/test_legacy.py::test_old\n"
            req_res = verify_stage1(state, issue["number"], commands=["python run_suite.py"], gh=gh, allow_upstream_baseline=True)
            self.assertFalse(req_res["ok"])
            self.assertEqual(req_res["reason"], "required_case_excused_as_baseline")
            gh.issues[issue["number"]]["body"] = "Fix feature"

            # 3. 1 old failure + 1 new failure in candidate MUST NOT be excused by the 1 old baseline failure!
            (wt / "failures.txt").write_text("tests/test_legacy.py::test_old\ntests/test_new.py::test_regression\n", encoding="utf-8")
            run_git(wt, "add", "failures.txt")
            dc_bad = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t2", base_sha=base_sha)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["candidate"] = dc_bad["candidate"]
            save_runtime_state(state, rt)
            mixed_res = verify_stage1(state, issue["number"], commands=["python run_suite.py"], gh=gh, allow_upstream_baseline=True)
            self.assertFalse(mixed_res["ok"])
            self.assertIn("check_failed:python run_suite.py", mixed_res["reason"])

            # Restore failures.txt so only the pre-existing failure remains
            run_git(wt, "checkout", base_sha, "--", "failures.txt")
            dc_clean = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t3", base_sha=base_sha)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["candidate"] = dc_clean["candidate"]
            save_runtime_state(state, rt)

            # 4. baseline_report rejects wrong ticket AND rejects unrelated failing linter command
            rep_file = root / "baseline-rep.json"
            rep_file.write_text(
                json.dumps({
                    "ticket": "wrong-ticket",
                    "base": base_sha,
                    "base_failures": {"tests/test_legacy.py::test_old": "AssertionError"},
                    "targets": {dc_clean["candidate"]["tree_sha"]: {"tests/test_legacy.py::test_old": "AssertionError"}},
                }),
                encoding="utf-8",
            )
            bad_tk = verify_stage1(state, issue["number"], commands=["python run_suite.py"], gh=gh, baseline_report=rep_file)
            self.assertFalse(bad_tk["ok"])
            self.assertEqual(bad_tk["reason"], "baseline_report_ticket_mismatch")

            rep_file.write_text(
                json.dumps({
                    "ticket": "tk-v1",
                    "base": base_sha,
                    "base_failures": {"tests/test_legacy.py::test_old": "AssertionError"},
                    "targets": {dc_clean["candidate"]["tree_sha"]: {"tests/test_legacy.py::test_old": "AssertionError"}},
                }),
                encoding="utf-8",
            )
            unrel_fail = verify_stage1(
                state,
                issue["number"],
                commands=["python run_suite.py", 'python -c "import sys; print(\'lint E999\'); sys.exit(1)"'],
                gh=gh,
                baseline_report=rep_file,
            )
            self.assertFalse(unrel_fail["ok"])
            self.assertIn("check_failed:", unrel_fail["reason"])

            # 5. Stage-1 allow_upstream_baseline=True excuses identical baseline failure and files tracking issue
            s1_ok = verify_stage1(state, issue["number"], commands=["python run_suite.py"], gh=gh, allow_upstream_baseline=True)
            self.assertTrue(s1_ok["ok"], s1_ok)
            self.assertEqual(s1_ok["baseline_excused_commands"], ["python run_suite.py"])
            self.assertTrue(s1_ok["baseline_followup"]["created"])

            # 6. Receipt length & commands_digest verification + verify_deliver tampered receipt rejection
            with self.assertRaises(ValueError):
                record_verification_receipt(
                    state, issue_number=99, stage=STAGE_VERIFY_1, tree_sha=dc_clean["candidate"]["tree_sha"],
                    base_sha=base_sha, commands=["c1", "c2"], results=[{"command": "c1", "ok": True}],
                )
            ok_cmd, _, cmd_err = verify_stored_receipt(
                state,
                issue_number=issue["number"],
                stage=STAGE_VERIFY_1,
                expected_tree_sha=dc_clean["candidate"]["tree_sha"],
                expected_commands=["tampered-cmd"],
            )
            self.assertFalse(ok_cmd)
            self.assertEqual(cmd_err, "receipt_commands_mismatch")

            rcpt_path = next((state / "verify-receipts").glob(f"issue-{issue['number']}-*.json"))
            rcpt_path.unlink()
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_DELIVER
            save_runtime_state(state, rt)
            d_tampered = verify_deliver(state, issue["number"], gh=gh)
            self.assertFalse(d_tampered["ok"])
            self.assertEqual(d_tampered["reason"], "invalid_verification_receipt")

            # 7. verify_ci rejects wrong baseRefName and invalid head_sha
            pr_bad_base = gh.create_pr(head="main", base="other", title="bad", body="x")
            gh.prs[pr_bad_base["number"]]["headRefOid"] = base_sha
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_CI
            rt["issues"][str(issue["number"])]["published"] = {"pr_number": pr_bad_base["number"], "head_sha": base_sha}
            save_runtime_state(state, rt)
            self.assertEqual(verify_ci(state, issue["number"], gh=gh)["reason"], "invalid_pr_request")

            pr_no_sha = gh.create_pr(head="main", base="main", title="no sha", body="x")
            gh.prs[pr_no_sha["number"]]["statusCheckRollup"] = [{"name": "CI / test", "status": "COMPLETED", "conclusion": "SUCCESS"}]
            rt["issues"][str(issue["number"])]["published"] = {"pr_number": pr_no_sha["number"], "head_sha": ""}
            save_runtime_state(state, rt)
            self.assertEqual(verify_ci(state, issue["number"], gh=gh)["reason"], "pr_identity_mismatch")

    def test_docker_checks_worktree_tree_sha_and_no_host_shell_fallback(self):
        import json
        import subprocess
        from unittest.mock import patch
        import checks
        import verify_gate

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)

            (state / "checks.json").write_text(
                json.dumps({
                    "executor": "docker",
                    "image": "otw-verify:local",
                    "commands": [["pytest", "-q"]],
                    "scoped_commands": [{"paths": ["src/ui/"], "commands": ["npm test"]}],
                }),
                encoding="utf-8",
            )

            issue = gh.create_issue(title="otw:[bug] docker stage1+2", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt = Path(ws["path"])
            self.assertTrue((wt / ".git").is_file())  # Git worktree pointer file!
            (wt / "src" / "ui").mkdir(parents=True, exist_ok=True)
            (wt / "src" / "ui" / "widget.ts").write_text("export const W = 7;\n", encoding="utf-8")
            run_git(wt, "add", "src/ui/widget.ts")
            # Uncommitted staged tree SHA != HEAD^{tree}!
            staged_tree = run_git(wt, "write-tree")
            self.assertNotEqual(staged_tree, run_git(wt, "rev-parse", "HEAD^{tree}"))

            real_sub_run = subprocess.run
            docker_exec_cmds: list[tuple[str, ...]] = []
            mounted_snapshots_had_widget: list[bool] = []

            def fake_docker_Aware_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "docker":
                    # cmd: ["docker", "--config", cfg, subcmd, ...]
                    sub = cmd[3:]
                    if sub[:2] == ["image", "inspect"]:
                        return subprocess.CompletedProcess(cmd, 0, stdout=f"linux sha256:{'a' * 64}\n", stderr="")
                    if sub and sub[0] == "run":
                        for arg in sub:
                            if arg.startswith("type=bind,src="):
                                src_str = arg.split("src=", 1)[1].split(",dst=", 1)[0]
                                mounted_snapshots_had_widget.append((Path(src_str) / "src" / "ui" / "widget.ts").is_file())
                        return subprocess.CompletedProcess(cmd, 0, stdout="cid\n", stderr="")
                    if sub and sub[0] == "exec":
                        docker_exec_cmds.append(tuple(sub))
                        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return real_sub_run(cmd, *args, **kwargs)

            with (
                patch.object(checks.subprocess, "run", side_effect=fake_docker_Aware_run),
                patch.object(verify_gate, "execute_check_commands", side_effect=AssertionError("host shell fallback forbidden")),
            ):
                dc = run_dev_checks(
                    wt, repository="acme/demo", branch="main", issue_number=issue["number"],
                    ticket="t-dk", base_sha=ws["base_sha"], state_dir=state,
                )
                self.assertTrue(dc["ok"], dc)
                rt = load_runtime_state(state)
                rt["issues"][str(issue["number"])] = {
                    "issue_number": issue["number"],
                    "stage": STAGE_VERIFY_1,
                    "workspace": ws,
                    "candidate": dc["candidate"],
                }
                save_runtime_state(state, rt)

                s1 = verify_stage1(state, issue["number"], gh=gh, require_checks=True)
                self.assertTrue(s1["ok"], s1)
                self.assertEqual([c["command"] for c in s1["commands"]], ["pytest -q", "npm test"])

                # Commit & push to origin/main to test verify_stage2 with non-matching tree (forcing stage2 check run in Docker)
                run_git(wt, "commit", "-m", "ship widget")
                (wt / "extra.txt").write_text("drift\n", encoding="utf-8")
                run_git(wt, "add", "extra.txt")
                run_git(wt, "commit", "-m", "merge commit")
                run_git(wt, "push", "origin", "HEAD:refs/heads/main")
                merge_sha = run_git(wt, "rev-parse", "HEAD")

                rt = load_runtime_state(state)
                rt["issues"][str(issue["number"])]["stage"] = STAGE_VERIFY_2
                rt["issues"][str(issue["number"])]["merged"] = {"pr_number": 7, "merge_sha": merge_sha, "fast_forward": False}
                save_runtime_state(state, rt)

                s2 = verify_stage2(state, issue["number"], gh=gh, require_checks=True)
                self.assertTrue(s2["ok"], s2)

            self.assertTrue(all(mounted_snapshots_had_widget) and len(mounted_snapshots_had_widget) >= 2)
            # Verify list[str] command ["pytest", "-q"] ran directly without sh -lc, while str command "npm test" ran via sh -lc
            self.assertTrue(any(c[-2:] == ("pytest", "-q") for c in docker_exec_cmds))
            self.assertTrue(any(c[-3:] == ("sh", "-lc", "npm test") for c in docker_exec_cmds))


class WorkTypeBoundaryTests(unittest.TestCase):
    """Catalog/testcase candidates: scan_publish=deny and path-boundary re-assertion (MTW native_verify parity)."""

    def test_catalog_scan_publish_deny_blocks_dev_checks_and_delivery(self):
        from contracts import TYPE_CATALOG

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, scan_publish="deny", verify_commit="allow", verify_push="allow")
            gh = FakeGitHubClient(bare_remote=bare)
            issue = gh.create_issue(title="otw:[catalog] 更新功能清单", body="d", labels=[TYPE_CATALOG, STAGE_DELIVER])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt_path = Path(ws["path"])
            (wt_path / ".otw" / "features").mkdir(parents=True)
            (wt_path / ".otw" / "features" / "index.json").write_text("{}\n", encoding="utf-8")
            run_git(wt_path, "add", ".otw/features/index.json")

            dev_res = run_dev_checks(
                wt_path, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=ws["base_sha"], state_dir=state, work_type=TYPE_CATALOG,
            )
            self.assertFalse(dev_res["ok"])
            self.assertIn("catalog_publish_denied", dev_res["reasons"])

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {"issue_number": issue["number"], "stage": STAGE_DELIVER, "workspace": ws}
            save_runtime_state(state, rt)
            d_res = verify_deliver(state, issue["number"], gh=gh)
            self.assertFalse(d_res["ok"])
            self.assertEqual(d_res["reason"], "delivery_git_authorization_missing")

    def test_catalog_dev_checks_validate_catalog_when_scan_publish_allows(self):
        from contracts import TYPE_CATALOG

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, scan_publish="split")
            gh = FakeGitHubClient(bare_remote=bare)
            issue = gh.create_issue(title="otw:[catalog] 更新功能清单", body="d", labels=[TYPE_CATALOG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt_path = Path(ws["path"])
            (wt_path / ".otw" / "features").mkdir(parents=True)
            (wt_path / ".otw" / "features" / "index.json").write_text("{\"not\": \"a catalog\"}\n", encoding="utf-8")
            run_git(wt_path, "add", ".otw/features/index.json")

            dev_res = run_dev_checks(
                wt_path, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=ws["base_sha"], state_dir=state, work_type=TYPE_CATALOG,
            )
            self.assertFalse(dev_res["ok"])
            self.assertTrue(any(r.startswith("invalid_feature_catalog:") for r in dev_res["reasons"]), dev_res["reasons"])

    def test_testcase_explicit_test_publish_deny_blocks_dev_checks_and_delivery(self):
        from contracts import TYPE_TESTCASE

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, test_publish="deny", verify_commit="allow", verify_push="allow")
            gh = FakeGitHubClient(bare_remote=bare)
            issue = gh.create_issue(title="otw:[testcase] 补测", body="d", labels=[TYPE_TESTCASE, STAGE_DELIVER])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt_path = Path(ws["path"])
            (wt_path / "tests" / "e2e").mkdir(parents=True)
            (wt_path / "tests" / "e2e" / "a.spec.ts").write_text("test('x', () => {})\n", encoding="utf-8")
            run_git(wt_path, "add", "tests/e2e/a.spec.ts")
            dev_res = run_dev_checks(
                wt_path, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=ws["base_sha"], state_dir=state, work_type=TYPE_TESTCASE,
            )
            self.assertIn("testcase_publish_denied", dev_res["reasons"])

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {"issue_number": issue["number"], "stage": STAGE_DELIVER, "workspace": ws}
            save_runtime_state(state, rt)
            d_res = verify_deliver(state, issue["number"], gh=gh)
            self.assertEqual(d_res["reason"], "delivery_git_authorization_missing")

    def test_feature_catalog_cli_issue_worktree_preflight_rejects_non_worktree(self):
        import feature_catalog

        with tempfile.TemporaryDirectory() as td:
            plain = Path(td).resolve()  # not a git worktree
            with self.assertRaises(SystemExit) as ctx:
                feature_catalog.main([
                    "--repo", str(plain), "--repository", "acme/demo", "--branch", "main",
                    "--scope", "s", "--issue-worktree",
                ])
            self.assertEqual(str(ctx.exception), "unregistered_worktree_root")

    def test_deliver_reasserts_testcase_path_boundary_before_commit(self):
        from contracts import TYPE_TESTCASE

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo, verify_commit="allow", verify_push="allow", verify_merge="allow", test_publish="allow")
            gh = FakeGitHubClient(bare_remote=bare)
            issue = gh.create_issue(title="otw:[bug] fix calc", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt_path = Path(ws["path"])
            (wt_path / "fix.txt").write_text("fixed\n", encoding="utf-8")
            run_git(wt_path, "add", "fix.txt")
            dev_res = run_dev_checks(
                wt_path, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t1", base_sha=ws["base_sha"],
            )
            self.assertTrue(dev_res["ok"], dev_res)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"], "stage": STAGE_VERIFY_1, "workspace": ws, "candidate": dev_res["candidate"],
            }
            save_runtime_state(state, rt)
            self.assertTrue(verify_stage1(state, issue["number"], gh=gh)["ok"])

            # The issue is relabelled as a testcase after stage 1: a non-test path must not be committed/pushed.
            gh.issues[issue["number"]]["label_names"].append(TYPE_TESTCASE)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])]["stage"] = STAGE_DELIVER
            save_runtime_state(state, rt)
            d_res = verify_deliver(state, issue["number"], gh=gh)
            self.assertFalse(d_res["ok"], d_res)
            self.assertEqual(d_res["outcome"], "human")
            self.assertEqual(d_res["reason"], "testcase_disallowed_paths")
            self.assertEqual(gh.prs, {})


class TestbotDeployLocalModeTests(unittest.TestCase):
    """DokiWorlds QA/E2E defaults to the SHA-shared local server; `remote` keeps the dev-host proof (MTW parity)."""

    @staticmethod
    def _report():
        import testbot_deploy as deploy

        suites = []
        for file, titles in deploy.CASES.items():
            specs = [
                {
                    "file": file, "title": title, "ok": True,
                    "tests": [{
                        "projectName": "chromium", "expectedStatus": "passed", "status": "expected",
                        "results": [{"status": "passed", "retry": 0}],
                    }],
                }
                for title in titles
            ]
            suites.append({"specs": specs})
        return {
            "errors": [], "suites": suites,
            "stats": {"expected": len(deploy.REQUIRED), "unexpected": 0, "flaky": 0, "skipped": 0},
        }

    def test_local_mode_default_skips_remote_probe_and_uses_lease(self):
        import json
        import os
        import subprocess
        from unittest.mock import patch

        import doki_local_server
        import testbot_deploy as deploy

        tip = "a" * 40
        ref = "\trefs/heads/dev"
        env = {"OTW_DOKI_DEPLOY_TARGET": "local"}
        with patch.dict(os.environ, env), \
                patch.object(deploy, "repo_origin", return_value=deploy.DOKI_REPO), \
                patch.object(deploy, "run_git", side_effect=[tip + ref, tip + ref]), \
                patch.object(deploy, "deployment", side_effect=AssertionError("must not probe remote")):
            self.assertTrue(deploy.local_mode())
            self.assertEqual(deploy.qa_versions("."), {"catalog_sha": tip, "deployed_sha": tip, "mode": "local"})

        def git(_repo, cmd, *_args, **_kw):
            self.assertEqual(cmd, "ls-remote")
            return tip + ref

        server = {
            "sha": tip, "origin": "http://127.0.0.1:35178", "host": "127.0.0.1", "frontend_port": 35178,
            "backend_port": 18875, "backend_url": "http://127.0.0.1:18875", "lease_id": "lease-1", "reused": True,
        }
        released: list[str] = []

        def run(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["PLAYWRIGHT_BASE_URL"], "http://127.0.0.1:35178")
            self.assertEqual(kwargs["env"]["E2E_BASE_URL"], "http://127.0.0.1:35178")
            self.assertEqual(kwargs["env"]["E2E_EXPECTED_COMMIT"], tip)
            self.assertIn("127.0.0.1", kwargs["env"]["NO_PROXY"])
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(self._report()), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0)

        with patch.dict(os.environ, env), \
                patch.object(deploy, "deployment", side_effect=AssertionError("must not probe remote")), \
                patch.object(doki_local_server, "ensure", return_value=server) as ensure_mock, \
                patch.object(doki_local_server, "probe_deploy_info", return_value={"branch": "dev", "commit": tip, "available": True}), \
                patch.object(doki_local_server, "release", side_effect=released.append), \
                patch.object(deploy.subprocess, "run", side_effect=run):
            self.assertEqual(deploy.require_version(".", tip, git), tip)
            result = deploy.online(Path("."), tip, git)
            ensure_mock.assert_called_once()
            self.assertEqual(released, ["lease-1"])
            expected = {"host": deploy.LOCAL_HOST, "base": tip, "version": tip, "suite": deploy.SUITE_ID, "passed": len(deploy.REQUIRED)}
            self.assertEqual(result, expected)
            deploy.verify_receipt(".", tip, expected, git)
            # A receipt produced against the remote host is not accepted in local mode.
            with self.assertRaisesRegex(ValueError, "Missing mandatory online E2E evidence"):
                deploy.verify_receipt(".", tip, dict(expected, host=deploy.HOST), git)

    def test_local_server_is_released_when_e2e_fails_and_remote_mode_expects_dev_host(self):
        import os
        import subprocess
        from unittest.mock import patch

        import doki_local_server
        import testbot_deploy as deploy

        tip = "b" * 40
        server = {"origin": "http://127.0.0.1:35178", "frontend_port": 35178, "lease_id": "lease-2"}
        released: list[str] = []
        with patch.dict(os.environ, {"OTW_DOKI_DEPLOY_TARGET": "local"}), \
                patch.object(deploy, "require_version", return_value=tip), \
                patch.object(doki_local_server, "ensure", return_value=server), \
                patch.object(doki_local_server, "probe_deploy_info", return_value=None), \
                patch.object(doki_local_server, "release", side_effect=released.append):
            with self.assertRaisesRegex(ValueError, "version mismatch before E2E"):
                deploy.online(Path("."), tip, None)
        self.assertEqual(released, ["lease-2"])

        with patch.dict(os.environ, {"OTW_DOKI_DEPLOY_TARGET": "remote"}):
            self.assertFalse(deploy.local_mode())
            proof = {"host": deploy.HOST, "base": tip, "version": tip[:12], "suite": deploy.SUITE_ID, "passed": len(deploy.REQUIRED)}
            with patch.object(deploy, "require_version", return_value=tip[:12]):
                deploy.verify_receipt(".", tip, proof, None)
                with self.assertRaises(ValueError):
                    deploy.verify_receipt(".", tip, dict(proof, host=deploy.LOCAL_HOST), None)
        self.assertTrue(subprocess is not None)


class EngineSwitchRoleAliasTests(unittest.TestCase):
    def test_feature_and_testcase_switches_apply_to_scan_and_test_roles(self):
        from model_settings import apply_engine_switches, parse_engine_switches

        roles = {
            "scan": {"agent": "codex", "model": "gpt-5.4"},
            "test": {"agent": "codex", "model": "gpt-5.4"},
            "dev": {"agent": "codex", "model": "gpt-5.4"},
        }
        _, switched = apply_engine_switches(
            "codex", roles, parse_engine_switches(["feature.codex=claude", "testcase.codex=antigravity"])
        )
        self.assertEqual(switched["scan"]["agent"], "claude")
        self.assertEqual(switched["test"]["agent"], "antigravity")
        self.assertEqual(switched["dev"]["agent"], "codex")
        self.assertEqual(switched["scan"]["engine_switch_source"], "codex")
        self.assertNotIn("model", switched["scan"])

        # Legacy spellings keep working and a later alias-based switch follows the recorded source engine.
        _, legacy = apply_engine_switches("codex", roles, parse_engine_switches(["scan.codex=claude"]))
        self.assertEqual(legacy["scan"]["agent"], "claude")
        _, again = apply_engine_switches("codex", switched, parse_engine_switches(["feature.codex=antigravity"]))
        self.assertEqual(again["scan"]["agent"], "antigravity")


class ChecksSandboxPrecedenceAndBaselineFixTests(unittest.TestCase):
    def test_docker_executor_never_falls_back_to_host_shell_even_when_cli_check_passed(self):
        import json
        import subprocess
        from unittest.mock import patch
        import checks
        import dev_checks
        import verify_gate
        from state_store import save_config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo)
            config["verify_commands"] = ["cfg-should-not-override-spec"]
            save_config(state, config)
            gh = FakeGitHubClient(bare_remote=bare)

            (state / "checks.json").write_text(
                json.dumps({
                    "executor": "docker",
                    "image": "otw-verify:local",
                    "commands": [["pytest", "-q"]],
                    "scoped_commands": [{"paths": ["src/"], "commands": ["npm test"]}],
                }),
                encoding="utf-8",
            )

            issue = gh.create_issue(title="otw:[bug] docker cli check guard", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt = Path(ws["path"])
            (wt / "src").mkdir(parents=True, exist_ok=True)
            (wt / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
            run_git(wt, "add", "src/a.py")

            real_sub_run = subprocess.run
            docker_exec_cmds: list[tuple[str, ...]] = []

            def fake_docker_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and cmd and cmd[0] == "docker":
                    sub = cmd[3:]
                    if sub[:2] == ["image", "inspect"]:
                        return subprocess.CompletedProcess(cmd, 0, stdout=f"linux sha256:{'b' * 64}\n", stderr="")
                    if sub and sub[0] == "exec":
                        docker_exec_cmds.append(tuple(sub))
                    return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
                return real_sub_run(cmd, *args, **kwargs)

            with (
                patch.object(checks.subprocess, "run", side_effect=fake_docker_run),
                patch.object(dev_checks, "execute_check_commands", side_effect=AssertionError("dev_checks host shell forbidden")),
                patch.object(verify_gate, "execute_check_commands", side_effect=AssertionError("verify_gate host shell forbidden")),
            ):
                dc = run_dev_checks(
                    wt,
                    repository="acme/demo",
                    branch="main",
                    issue_number=issue["number"],
                    ticket="t-dk-cli",
                    base_sha=ws["base_sha"],
                    state_dir=state,
                    commands=["python -c 'host_bypass_attempt'"],
                )
                self.assertTrue(dc["ok"], dc)
                self.assertEqual([c["command"] for c in dc["commands"]], ["pytest -q", "npm test"])

                rt = load_runtime_state(state)
                rt["issues"][str(issue["number"])] = {
                    "issue_number": issue["number"],
                    "stage": STAGE_VERIFY_1,
                    "workspace": ws,
                    "candidate": dc["candidate"],
                }
                save_runtime_state(state, rt)

                s1 = verify_stage1(
                    state,
                    issue["number"],
                    commands=["python -c 'host_bypass_stage1'"],
                    gh=gh,
                    require_checks=True,
                )
                self.assertTrue(s1["ok"], s1)
                self.assertEqual([c["command"] for c in s1["commands"]], ["pytest -q", "npm test"])

                # Force stage2 non-fastpath check execution with explicit --check
                run_git(wt, "commit", "-m", "ship a")
                (wt / "drift.txt").write_text("d\n", encoding="utf-8")
                run_git(wt, "add", "drift.txt")
                run_git(wt, "commit", "-m", "merge drift")
                run_git(wt, "push", "origin", "HEAD:refs/heads/main")
                merge_sha = run_git(wt, "rev-parse", "HEAD")

                rt = load_runtime_state(state)
                rt["issues"][str(issue["number"])]["stage"] = STAGE_VERIFY_2
                rt["issues"][str(issue["number"])]["merged"] = {"pr_number": 8, "merge_sha": merge_sha, "fast_forward": False}
                save_runtime_state(state, rt)

                docker_exec_cmds.clear()
                s2 = verify_stage2(
                    state,
                    issue["number"],
                    commands=["python -c 'host_bypass_stage2'"],
                    gh=gh,
                    require_checks=True,
                )
                self.assertTrue(s2["ok"], s2)

            self.assertTrue(any(c[-2:] == ("pytest", "-q") for c in docker_exec_cmds), docker_exec_cmds)
            self.assertTrue(any(c[-3:] == ("sh", "-lc", "npm test") for c in docker_exec_cmds), docker_exec_cmds)
            self.assertFalse(any("host_bypass" in " ".join(c) for c in docker_exec_cmds))

    def test_host_checks_precedence_alignment_and_template_checks_reference(self):
        import json
        from dispatcher import _build_issue_context_block
        from state_store import SKILL_ROOT, save_config

        # Templates must reference <state_dir>/checks.json rather than repo .otw/checks.json
        for tname in ("verify-worker.tmpl", "dev-worker.tmpl"):
            content = (SKILL_ROOT / "templates" / tname).read_text(encoding="utf-8")
            self.assertIn("<state_dir>/checks.json", content)
            self.assertNotIn(".otw/checks.json", content)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo)
            config["verify_commands"] = ['python -c "print(\'from-cfg\')"']
            save_config(state, config)
            gh = FakeGitHubClient(bare_remote=bare)

            (state / "checks.json").write_text(
                json.dumps({"commands": ['python -c "print(\'from-spec\')"']}),
                encoding="utf-8",
            )
            issue = gh.create_issue(title="otw:[bug] precedence", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt = Path(ws["path"])
            (wt / "p.txt").write_text("1\n", encoding="utf-8")
            run_git(wt, "add", "p.txt")

            # 1. With <state_dir>/checks.json present: checks.json beats cli_commands and config["verify_commands"]
            dc1 = run_dev_checks(
                wt, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t-p1", base_sha=ws["base_sha"], state_dir=state,
                commands=['python -c "print(\'from-cli\')"'],
            )
            self.assertTrue(dc1["ok"])
            self.assertEqual([c["command"] for c in dc1["commands"]], ['python -c "print(\'from-spec\')"'])

            _, auto_checks = _build_issue_context_block(load_config(state), issue, {"candidate": dc1["candidate"]}, str(wt))
            self.assertIn("from-spec", auto_checks)

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dc1["candidate"],
            }
            save_runtime_state(state, rt)
            s1 = verify_stage1(state, issue["number"], commands=['python -c "print(\'from-cli\')"'], gh=gh, require_checks=True)
            self.assertTrue(s1["ok"])
            self.assertEqual([c["command"] for c in s1["commands"]], ['python -c "print(\'from-spec\')"'])

            # 2. Without <state_dir>/checks.json: cli_commands beats config["verify_commands"]
            (state / "checks.json").unlink()
            dc2 = run_dev_checks(
                wt, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t-p2", base_sha=ws["base_sha"], state_dir=state,
                commands=['python -c "print(\'from-cli\')"'],
            )
            self.assertEqual([c["command"] for c in dc2["commands"]], ['python -c "print(\'from-cli\')"'])
            s1_cli = verify_stage1(state, issue["number"], commands=['python -c "print(\'from-cli\')"'], gh=gh, require_checks=True)
            self.assertEqual([c["command"] for c in s1_cli["commands"]], ['python -c "print(\'from-cli\')"'])

            # 3. Without <state_dir>/checks.json and without cli_commands: config["verify_commands"] is used
            dc3 = run_dev_checks(
                wt, repository="acme/demo", branch="main", issue_number=issue["number"],
                ticket="t-p3", base_sha=ws["base_sha"], state_dir=state,
            )
            self.assertEqual([c["command"] for c in dc3["commands"]], ['python -c "print(\'from-cfg\')"'])
            s1_cfg = verify_stage1(state, issue["number"], gh=gh, require_checks=True)
            self.assertEqual([c["command"] for c in s1_cfg["commands"]], ['python -c "print(\'from-cfg\')"'])

    def test_stage2_respects_no_upstream_baseline_and_full_output_required_case_guard(self):
        from baseline_regression import compare_baseline_report

        # 1. Bidirectional required_case containment in compare_baseline_report
        base_sha_dummy = "a" * 40
        ok_bi, _, err_bi = compare_baseline_report(
            {
                "base": base_sha_dummy,
                "base_failures": {"test_login": "AssertionError"},
                "targets": {"pytest": {"test_login": "AssertionError"}},
            },
            allowed_bases={base_sha_dummy},
            target_keys=["pytest"],
            required_cases={"tests/test_auth.py::test_login"},
        )
        self.assertFalse(ok_bi)
        self.assertEqual(err_bi, "required_case_excused_as_baseline")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)

            # Commit pre-existing failing script that prints FAILED line followed by >3000 chars of trailing noise
            (repo / "long_fail.py").write_text(
                "import sys\n"
                "print('FAILED tests/test_auth.py::test_must_pass - AssertionError')\n"
                "print('x' * 3500)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "long_fail.py")
            run_git(repo, "commit", "-m", "seed pre-existing long failure")
            run_git(repo, "push", "origin", "main")
            base_sha = run_git(repo, "rev-parse", "HEAD")

            # 2. Full-output failure_ids catches OTW_TEST case even when scrolled out of 2000-char stdout_tail!
            issue1 = gh.create_issue(
                title="otw:[bug] auth fix",
                body="Fix auth\nOTW_TEST: tests/test_auth.py::test_must_pass\n",
                labels=[TYPE_BUG, STAGE_VERIFY_1],
            )
            ws1 = ensure_issue_worktree(repo, config, issue1["number"], issue1["title"])
            wt1 = Path(ws1["path"])
            (wt1 / "c.py").write_text("C = 1\n", encoding="utf-8")
            run_git(wt1, "add", "c.py")
            dc1 = run_dev_checks(wt1, repository="acme/demo", branch="main", issue_number=issue1["number"], ticket="t1", base_sha=base_sha)
            rt = load_runtime_state(state)
            rt["issues"][str(issue1["number"])] = {
                "issue_number": issue1["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws1,
                "candidate": dc1["candidate"],
            }
            save_runtime_state(state, rt)
            s1_req = verify_stage1(state, issue1["number"], commands=["python long_fail.py"], gh=gh, allow_upstream_baseline=True)
            self.assertFalse(s1_req["ok"])
            self.assertEqual(s1_req["reason"], "required_case_excused_as_baseline")
            self.assertNotIn("test_must_pass", s1_req["commands"][0]["stdout_tail"])
            self.assertIn("tests/test_auth.py::test_must_pass", s1_req["commands"][0]["failure_ids"])

            # 3. verify_stage2 with allow_upstream_baseline=False (--no-upstream-baseline) flags regression instead of excusing base_sha!
            issue2 = gh.create_issue(title="otw:[bug] strict stage2", body="d", labels=[TYPE_BUG, STAGE_VERIFY_2])
            run_git(wt1, "commit", "-m", "merge c")
            run_git(wt1, "push", "origin", "HEAD:refs/heads/main")
            merge_sha = run_git(wt1, "rev-parse", "HEAD")

            rt = load_runtime_state(state)
            rt["issues"][str(issue2["number"])] = {
                "issue_number": issue2["number"],
                "stage": STAGE_VERIFY_2,
                "candidate": {"base_sha": base_sha, "tree_sha": dc1["candidate"]["tree_sha"], "staged_files": ["c.py"]},
                "merged": {"pr_number": 109, "merge_sha": merge_sha, "fast_forward": False},
            }
            save_runtime_state(state, rt)

            s2_no_base = verify_stage2(
                state,
                issue2["number"],
                commands=["python long_fail.py"],
                require_checks=True,
                allow_upstream_baseline=False,
                gh=gh,
            )
            self.assertFalse(s2_no_base["ok"])
            self.assertEqual(s2_no_base["outcome"], "regression")
            self.assertEqual(s2_no_base["reason"], "stage2_failed:python long_fail.py")

    def test_baseline_guardrails_setup_cmd_non_structured_diag_file_prefix_and_otw_test_marker(self):
        import json
        from baseline_regression import extract_required_test_cases

        # 1. Multi-word Jest/Vitest case names after OTW_TEST: stay intact
        parsed_req = extract_required_test_cases({"body": "- OTW_TEST: `Auth login > submits valid credentials`\n"})
        self.assertIn("Auth login > submits valid credentials", parsed_req)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            config = seed_installation(state, repo)
            gh = FakeGitHubClient(bare_remote=bare)

            (repo / "lint_check.py").write_text(
                "import sys\nprint('ERROR src/legacy.py:10 E999 old lint error')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            run_git(repo, "add", "lint_check.py")
            run_git(repo, "commit", "-m", "seed lint error")
            run_git(repo, "push", "origin", "main")
            base_sha = run_git(repo, "rev-parse", "HEAD")

            issue = gh.create_issue(title="otw:[bug] fix feature", body="desc", labels=[TYPE_BUG, STAGE_VERIFY_1])
            ws = ensure_issue_worktree(repo, config, issue["number"], issue["title"])
            wt = Path(ws["path"])

            # 2. Candidate introduces a DIFFERENT non-structured lint error -> NOT excused by baseline!
            (wt / "lint_check.py").write_text(
                "import sys\nprint('ERROR src/new_file.py:42 F821 undefined name foo')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            run_git(wt, "add", "lint_check.py")
            dc_diff = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t-diff", base_sha=base_sha)
            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dc_diff["candidate"],
            }
            save_runtime_state(state, rt)
            s1_diff = verify_stage1(state, issue["number"], commands=["python lint_check.py"], gh=gh, allow_upstream_baseline=True)
            self.assertFalse(s1_diff["ok"])
            self.assertEqual(s1_diff["outcome"], "reject")

            # 3. Candidate keeps only the pre-existing lint error -> excused AND tracking issue carries `OTW_TEST:`!
            run_git(wt, "checkout", base_sha, "--", "lint_check.py")
            (wt / "ok_feature.py").write_text("X = 1\n", encoding="utf-8")
            run_git(wt, "add", "lint_check.py", "ok_feature.py")
            dc_same = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t-same", base_sha=base_sha)
            rt["issues"][str(issue["number"])]["candidate"] = dc_same["candidate"]
            save_runtime_state(state, rt)
            s1_same = verify_stage1(state, issue["number"], commands=["python lint_check.py"], gh=gh, allow_upstream_baseline=True)
            self.assertTrue(s1_same["ok"], s1_same)
            followup_num = s1_same["baseline_followup"]["issue_number"]
            self.assertIn("OTW_TEST:", gh.get_issue(followup_num)["body"])

            # 4. --baseline-report with file-only key `tests/test_auth.py` does NOT blanket-excuse `tests/test_auth.py::test_new_reg`!
            (wt / "fail_two.py").write_text(
                "import sys\n"
                "print('FAILED tests/test_auth.py::test_old - AssertionError')\n"
                "print('FAILED tests/test_auth.py::test_new_reg - AssertionError')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            run_git(wt, "add", "fail_two.py")
            dc_two = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t-two", base_sha=base_sha)
            rt["issues"][str(issue["number"])]["candidate"] = dc_two["candidate"]
            save_runtime_state(state, rt)
            rep_file = root / "base-rep.json"
            rep_file.write_text(
                json.dumps({
                    "base": base_sha,
                    "base_failures": {"tests/test_auth.py": "AssertionError"},
                    "targets": {"python fail_two.py": {"tests/test_auth.py": "AssertionError"}},
                }),
                encoding="utf-8",
            )
            s1_file_prefix = verify_stage1(
                state, issue["number"], commands=["python fail_two.py"], gh=gh, baseline_report=rep_file
            )
            self.assertFalse(s1_file_prefix["ok"])
            self.assertEqual(s1_file_prefix["outcome"], "reject")


if __name__ == "__main__":
    unittest.main()
