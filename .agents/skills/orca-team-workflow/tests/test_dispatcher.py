"""End-to-end dispatcher tests: precheck, worker launch, reconciliation, unverifiable guard, failure budget, and CI patrol."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from contracts import (
    LABEL_NEED_HUMAN,
    STAGE_CI,
    STAGE_IN_PROGRESS,
    STAGE_REVIEW,
    STAGE_TODO,
    STAGE_VERIFY_1,
    STAGE_VERIFY_2,
    TYPE_BUG,
    TYPE_CI_REPAIR,
    TYPE_QA_SESSION,
    encode_meta_comment,
)
from dispatcher import run_pass, run_precheck
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, seed_installation
from state_store import load_runtime_state, save_runtime_state
from work_window import configure_work_window


class DispatcherTests(unittest.TestCase):
    def test_precheck_idle_vs_active_and_full_dev_to_review_transition(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)  # 10:00 Shanghai (in window)

            self.assertFalse(run_precheck(state, gh=gh, orca=orca, now=t)["should_run"])

            issue = gh.create_issue(title="otw:[bug] fix login", body="desc", labels=[TYPE_BUG, STAGE_TODO, "otw:attempt:0"])
            self.assertTrue(run_precheck(state, gh=gh, orca=orca, now=t)["should_run"])

            # Pass 1: dispatches Dev worker in a newly created dedicated worktree
            res1 = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertEqual(len(res1["dispatched"]), 1)
            self.assertEqual(res1["dispatched"][0]["role"], "dev")
            self.assertIn(STAGE_IN_PROGRESS, gh.get_issue(issue["number"])["label_names"])

            rt = load_runtime_state(state)
            aw = rt["issues"][str(issue["number"])]["active_worker"]
            disp_id = aw["dispatch_id"]
            ticket = aw["ticket"]

            # Simulate Dev worker finishing with valid OTW_WORKER_RESULT (even when session teardown leaves liveness=unverifiable!)
            orca.workers[disp_id]["state"] = "succeeded"
            orca.workers[disp_id]["liveness"] = "unverifiable"
            orca.workers[disp_id]["terminalState"] = "reclaimable"
            orca.worker_outputs[disp_id] = (
                "Done\nOTW_WORKER_RESULT "
                + json.dumps({"ticket": ticket, "outcome": "review", "candidate": {"tree_sha": "a" * 40, "base_sha": "b" * 40}, "summary": "fixed"})
            )

            # Pass 2: reconciles Dev -> moves to otw:stage:review, releases terminal, and dispatches Review worker
            res2 = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertTrue(any(e["action"] == "transition" and e["to"] == STAGE_REVIEW for e in res2["reconciled"]))
            self.assertIn(disp_id, orca.released_workers)
            self.assertTrue(any(d["role"] == "review" for d in res2["dispatched"]))

    def test_unverifiable_worker_escalates_to_human_without_retry(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            issue = gh.create_issue(title="otw:[bug] crash", body="d", labels=[TYPE_BUG, STAGE_TODO, "otw:attempt:0"])
            run_pass(state, gh=gh, orca=orca, now=t)
            disp_id = load_runtime_state(state)["issues"][str(issue["number"])]["active_worker"]["dispatch_id"]
            # While state=='running', subsequent pass MUST NOT prematurely clear or escalate the worker!
            mid = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=5))
            self.assertEqual(mid["reconciled"], [])
            self.assertIsNotNone(load_runtime_state(state)["issues"][str(issue["number"])]["active_worker"])

            orca.workers[disp_id]["state"] = "failed"
            orca.workers[disp_id]["stopReason"] = "lost"
            orca.workers[disp_id]["liveness"] = "unverifiable"

            res = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=10))
            self.assertEqual(res["reconciled"][0]["action"], "escalate_unverifiable")
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(issue["number"])["label_names"])
            self.assertEqual(res["dispatched"], [])

    def test_requires_precondition_qa_awaiting_deploy_manual_merge_and_drain_settle_in_run_pass(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo, merge_policy="manual")
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
            from state_store import load_ledger, save_ledger
            ledger = load_ledger(state)
            ledger["automations"] = {"dispatch": a_disp["id"]}
            save_ledger(state, ledger)
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Foreign-scope issue must be ignored
            gh.create_issue(
                title="otw:[bug] foreign branch",
                body="x\n" + encode_meta_comment({"scope": "other-branch-scope"}),
                labels=[TYPE_BUG, STAGE_TODO],
            )

            # 2. Verify worker in STAGE_VERIFY_1 attempting illegal `verify:passed` must be blocked by `requires`
            i_bad = gh.create_issue(title="otw:[bug] skip stages", body="d", labels=[TYPE_BUG, STAGE_VERIFY_1])
            run_pass(state, gh=gh, orca=orca, now=t)
            aw_bad = load_runtime_state(state)["issues"][str(i_bad["number"])]["active_worker"]
            orca.workers[aw_bad["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw_bad["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw_bad["ticket"], "outcome": "passed", "summary": "illegal close"}
            )
            r_bad = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertEqual(r_bad["reconciled"][0]["action"], "precondition_mismatch")
            self.assertEqual(gh.get_issue(i_bad["number"])["state"], "OPEN")
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(i_bad["number"])["label_names"])

            # 3. QA worker returning awaiting_deploy reverts to STAGE_TODO with cooldown instead of stranding in STAGE_IN_PROGRESS
            i_qa = gh.create_issue(title="otw:[qa] auth / login", body="qa", labels=[TYPE_QA_SESSION, STAGE_TODO])
            run_pass(state, gh=gh, orca=orca, now=t)
            aw_qa = load_runtime_state(state)["issues"][str(i_qa["number"])]["active_worker"]
            orca.workers[aw_qa["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw_qa["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw_qa["ticket"], "outcome": "awaiting_deploy", "summary": "waiting"}
            )
            r_qa = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertIn(STAGE_TODO, gh.get_issue(i_qa["number"])["label_names"])
            # Cooldown prevents immediate re-dispatch in same pass!
            self.assertEqual(r_qa["dispatched"], [])
            # After cooldown expires, QA is dispatchable again
            r_qa2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=10))
            self.assertEqual(len(r_qa2["dispatched"]), 1)
            aw_qa2 = load_runtime_state(state)["issues"][str(i_qa["number"])]["active_worker"]
            orca.workers[aw_qa2["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw_qa2["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw_qa2["ticket"], "outcome": "done", "summary": "verified"}
            )

            # 4. Manual merge polling + drain settle inside run_pass (must NOT self-deadlock or lose paused_automations!)
            i_mm = gh.create_issue(title="otw:[bug] manual pr", body="d", labels=[TYPE_BUG, STAGE_CI])
            pr = gh.create_pr(head="fix/otw-4-manual", base="main", title="fix", body="Refs #4")
            gh.prs[pr["number"]]["headRefOid"] = "1" * 40
            rt = load_runtime_state(state)
            rt["issues"][str(i_mm["number"])] = {
                "issue_number": i_mm["number"],
                "stage": STAGE_CI,
                "wait_reason": "merge_manual",
                "published": {"pr_number": pr["number"], "head_sha": "1" * 40},
            }
            save_runtime_state(state, rt)

            # Human merges PR with a non-FF merge commit -> run_precheck wakes up & run_pass transitions to STAGE_VERIFY_2!
            gh.prs[pr["number"]]["state"] = "MERGED"
            gh.prs[pr["number"]]["mergeCommit"] = {"oid": "2" * 40}
            self.assertTrue(run_precheck(state, gh=gh, orca=orca, now=t + timedelta(minutes=15))["should_run"])
            r_mm = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=15))
            self.assertIn(STAGE_VERIFY_2, gh.get_issue(i_mm["number"])["label_names"])

            # Arm drain, finish stage-2 worker -> run_pass settles drain & pauses dispatch without deadlock!
            configure_work_window(state, drain=True, apply=True, now=t + timedelta(minutes=16), gh=gh, orca=orca)
            aw_s2 = load_runtime_state(state)["issues"][str(i_mm["number"])]["active_worker"]
            orca.workers[aw_s2["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw_s2["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw_s2["ticket"], "outcome": "passed", "summary": "stage2 ok"}
            )
            r_settle = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=20))
            self.assertEqual(r_settle["status"], "paused")
            self.assertFalse(orca.automations[a_disp["id"]]["enabled"])
            self.assertIn(a_disp["id"], load_runtime_state(state)["paused_automations"])

    def test_branch_ci_patrol_creates_single_deduplicated_ci_repair_issue(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            gh.workflow_runs.append({
                "databaseId": 9991,
                "name": "CI",
                "headBranch": "main",
                "headSha": "c" * 40,
                "event": "push",
                "status": "completed",
                "conclusion": "failure",
                "url": "https://github.com/acme/demo/actions/runs/9991",
            })
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            res = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertIsNotNone(res["ci_patrol"])
            ci_issues = [i for i in gh.list_issues(state="open") if TYPE_CI_REPAIR in i["label_names"]]
            self.assertEqual(len(ci_issues), 1)
            # Second pass must not duplicate
            res2 = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertIsNone(res2["ci_patrol"])

    def test_zero_token_fast_track_chains_stage1_through_deliver_ci_merge_and_identical_tree_close(self):
        """After stage-1 passes, a single run_pass delivers PR, merges, verifies identical tree, and closes with 0 extra LLM workers."""
        from dev_checks import run_dev_checks
        from fixture_env import run_git
        from issue_workspace import ensure_issue_worktree
        from verify_gate import verify_stage1

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(
                state, repo,
                merge_policy="auto",
                ci_mode="verify-only",
                ci_checks=[],
                verify_commit="allow",
                verify_push="allow",
                verify_merge="allow",
            )
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            issue = gh.create_issue(title="otw:[bug] fast track fix", body="login crash", labels=[TYPE_BUG, STAGE_VERIFY_1, "otw:attempt:0"])
            ws = ensure_issue_worktree(repo, cfg, issue["number"], issue["title"])
            wt = Path(ws["path"])
            (wt / "fast.txt").write_text("fast-fix\n", encoding="utf-8")
            run_git(wt, "add", "fast.txt")
            dev_res = run_dev_checks(wt, repository="acme/demo", branch="main", issue_number=issue["number"], ticket="t-dev", base_sha=ws["base_sha"])
            self.assertTrue(dev_res["ok"])

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_VERIFY_1,
                "workspace": ws,
                "candidate": dev_res["candidate"],
            }
            save_runtime_state(state, rt)

            # Pass 1 dispatches stage-1 Verify worker
            r1 = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertEqual(len(r1["dispatched"]), 1)
            aw = load_runtime_state(state)["issues"][str(issue["number"])]["active_worker"]
            s1 = verify_stage1(state, issue["number"], commands=['python -c "print(1)"'], require_checks=True)
            self.assertTrue(s1["ok"])
            orca.workers[aw["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw["ticket"], "outcome": "tested", "summary": "stage1 ok"}
            )

            # Pass 2 reconciles stage1 -> fast-tracks deliver -> fast-tracks ci & non-FF squash/merge -> closes issue with ZERO new workers!
            workers_before = len(orca.workers)
            r2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=10))
            self.assertEqual(len(orca.workers), workers_before)
            self.assertEqual(r2["dispatched"], [])
            self.assertEqual(gh.get_issue(issue["number"])["state"], "CLOSED")
            actions = [e["action"] for e in r2["reconciled"]]
            self.assertIn("fast_deliver", actions)
            self.assertIn("fast_ci_merged_closed", actions)
            self.assertIn("post_merge_cleanup", actions)
            # Local worktree, local branch, and remote delivery branch must all be automatically deleted!
            from cleanup_worktrees import local_tip
            self.assertFalse(wt.exists())
            self.assertIsNone(local_tip(repo, ws["branch"]))
            self.assertEqual(run_git(bare, "for-each-ref", f"refs/heads/{ws['remote']}"), "")
            self.assertEqual(load_runtime_state(state)["issues"][str(issue["number"])]["workspace"]["state"], "cleaned")

    def test_post_merge_cleanup_stage2_keeps_worktree_until_passed_and_cleans_remote_workspaces(self):
        from cleanup_worktrees import local_tip
        from fixture_env import run_git
        from issue_workspace import ensure_issue_worktree

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, merge_policy="manual")
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            issue = gh.create_issue(title="otw:[bug] stage2 cleanup flow", body="d", labels=[TYPE_BUG, STAGE_CI])
            ws = ensure_issue_worktree(repo, cfg, issue["number"], issue["title"])
            wt = Path(ws["path"])
            (wt / "s2.txt").write_text("fix\n", encoding="utf-8")
            run_git(wt, "add", "s2.txt")
            run_git(wt, "commit", "-m", "fix s2")
            head_sha = run_git(wt, "rev-parse", "HEAD")
            run_git(wt, "push", "origin", f"HEAD:refs/heads/{ws['remote']}")

            # Advance origin/main with an unrelated parallel change so merge creates a distinct non-FF merge commit.
            (repo / "parallel.txt").write_text("parallel\n", encoding="utf-8")
            run_git(repo, "add", "parallel.txt")
            run_git(repo, "commit", "-m", "parallel upstream")
            run_git(repo, "push", "origin", "main")
            parallel_main = run_git(repo, "rev-parse", "HEAD")

            # Simulate GitHub merge commit combining parallel_main and head_sha.
            pr = gh.create_pr(head=ws["remote"], base="main", title="fix s2", body="Refs #1")
            gh.prs[pr["number"]]["headRefOid"] = head_sha
            gh.prs[pr["number"]]["state"] = "MERGED"
            merge_tree = run_git(bare, "rev-parse", f"{parallel_main}^{{tree}}")
            merge_sha = run_git(
                bare,
                "-c", "user.name=GitHub", "-c", "user.email=noreply@github.com",
                "commit-tree", merge_tree, "-p", parallel_main, "-p", head_sha, "-m", "Merge s2",
            )
            run_git(bare, "update-ref", "refs/heads/main", merge_sha)
            gh.prs[pr["number"]]["mergeCommit"] = {"oid": merge_sha}

            rt = load_runtime_state(state)
            rt["issues"][str(issue["number"])] = {
                "issue_number": issue["number"],
                "stage": STAGE_CI,
                "wait_reason": "merge_manual",
                "workspace": ws,
                "remote_workspaces": {"pair-host": "id:remote-s2-1"},
                "tested": {"tree_sha": "0" * 39 + "1"},
                "published": {"pr_number": pr["number"], "head_sha": head_sha, "remote_branch": ws["remote"]},
            }
            save_runtime_state(state, rt)

            # Pass 1: manual merge detected -> enters STAGE_VERIFY_2; remote branch deleted immediately,
            # while local worktree & local branch stay intact for stage-2 worker!
            r1 = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertIn(STAGE_VERIFY_2, gh.get_issue(issue["number"])["label_names"])
            self.assertEqual(run_git(bare, "for-each-ref", f"refs/heads/{ws['remote']}"), "")
            self.assertTrue(wt.exists())
            self.assertIsNotNone(local_tip(repo, ws["branch"]))

            # Stage-2 worker completes with outcome="passed"
            aw = load_runtime_state(state)["issues"][str(issue["number"])]["active_worker"]
            orca.workers[aw["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw["ticket"], "outcome": "passed", "summary": "stage2 green"}
            )

            # Pass 2: closes issue and automatically deletes local worktree, local branch, and remote Orca worktree!
            r2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=2))
            self.assertEqual(gh.get_issue(issue["number"])["state"], "CLOSED")
            self.assertFalse(wt.exists())
            self.assertIsNone(local_tip(repo, ws["branch"]))
            self.assertTrue(
                any(
                    r["removed"] == "id:remote-s2-1"
                    and r["delete_branch"] is True
                    and r["environment"] == "pair-host"
                    for r in orca.removed_worktrees
                )
            )
            rt_done = load_runtime_state(state)["issues"][str(issue["number"])]
            self.assertEqual(rt_done["workspace"]["state"], "cleaned")
            self.assertNotIn("remote_workspaces", rt_done)
            self.assertTrue(any(e["action"] == "post_merge_cleanup" for e in r2["reconciled"]))

    def test_quota_and_transient_crash_self_heal_prompt_deny_and_orphaned_stage_recovery(self):
        from contracts import LABEL_QUOTA_RETRY
        from dispatcher import wake_dispatch
        from state_store import load_ledger, save_ledger

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            a_disp = orca.automations_create(name="otw:demo:default:dispatch", prompt="d")
            ledger = load_ledger(state)
            ledger["automations"] = {"dispatch": a_disp["id"]}
            save_ledger(state, ledger)
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. Unstaged managed issue (`otw:type:bug` with no stage label) self-heals to STAGE_TODO and dispatches!
            issue = gh.create_issue(title="otw:[bug] unstaged bug", body="token=supersecret123\nreal bug details", labels=[TYPE_BUG])
            self.assertTrue(run_precheck(state, gh=gh, orca=orca, now=t)["should_run"])
            r1 = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertEqual(len(r1["dispatched"]), 1)
            aw1 = load_runtime_state(state)["issues"][str(issue["number"])]["active_worker"]
            # Redacted untrusted context injected into spec without leaking raw token
            self.assertNotIn("supersecret123", orca.workers[aw1["dispatch_id"]]["spec"])
            self.assertIn("real bug details", orca.workers[aw1["dispatch_id"]]["spec"])

            # 2. Active worker parked on interactive permission prompt is auto-denied so it does not hang!
            orca.workers[aw1["dispatch_id"]]["observation"] = {"agentWait": {"approvalId": "apr-77"}}
            r_wait = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=20))
            self.assertEqual(len(orca.denied_prompts), 1)
            self.assertEqual(orca.denied_prompts[0]["promptId"], "apr-77")
            self.assertTrue(any(e["action"] == "denied_interactive_prompt" for e in r_wait["reconciled"]))

            # 3. Provider quota failure auto-schedules quota_retry without burning attempt budget or escalating to human!
            orca.workers[aw1["dispatch_id"]]["state"] = "failed"
            orca.worker_outputs[aw1["dispatch_id"]] = "Error: HTTP 429 rate_limit_exceeded: usage limit reached"
            r_quota = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=1))
            self.assertEqual(r_quota["reconciled"][0]["action"], "quota_retry")
            lbls_after_quota = gh.get_issue(issue["number"])["label_names"]
            self.assertNotIn(LABEL_NEED_HUMAN, lbls_after_quota)
            self.assertIn(LABEL_QUOTA_RETRY, lbls_after_quota)
            self.assertIn(STAGE_TODO, lbls_after_quota)
            self.assertIn("otw:attempt:0", lbls_after_quota)

            # After quota cooldown expires, dispatches again; transient empty crash retries once via infra_retry!
            r_re1 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=20))
            self.assertEqual(len(r_re1["dispatched"]), 1)
            aw2 = load_runtime_state(state)["issues"][str(issue["number"])]["active_worker"]
            orca.workers[aw2["dispatch_id"]]["state"] = "failed"
            orca.worker_outputs[aw2["dispatch_id"]] = "Subprocess exited unexpectedly"
            r_infra = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=21))
            self.assertEqual(r_infra["reconciled"][0]["action"], "infra_retry")
            self.assertNotIn(LABEL_NEED_HUMAN, gh.get_issue(issue["number"])["label_names"])

            # 4. Coalesced wake_dispatch triggers automation once and skips while active
            w1 = wake_dispatch(state, orca=orca, background=False)
            self.assertTrue(w1["woken"])
            orca.automation_run_history = {a_disp["id"]: [{"id": "r-live", "status": "running"}]}
            w2 = wake_dispatch(state, orca=orca, background=False)
            self.assertFalse(w2["woken"])
            self.assertEqual(w2["reason"], "already_running")

    def test_select_dispatchable_issues_prioritizes_core_qa_sessions(self):
        from contracts import TYPE_QA_SESSION
        from dispatcher import select_dispatchable_issues

        cfg = {"scope": "s1", "excluded_labels": ["ai-fix"]}
        state = {"issues": {}}
        open_issues = [
            {"number": 10, "title": "otw:[qa] [P2] posthog-telemetry", "body": "模块优先级：P2", "label_names": [TYPE_QA_SESSION, STAGE_TODO]},
            {"number": 11, "title": "otw:[qa] [P1] profile-bio", "body": "模块优先级：P1", "label_names": [TYPE_QA_SESSION, STAGE_TODO]},
            {"number": 12, "title": "otw:[qa] [P0] billing-checkout", "body": "模块优先级：P0", "label_names": [TYPE_QA_SESSION, STAGE_TODO]},
        ]
        ordered = select_dispatchable_issues(open_issues, state, cfg)
        self.assertEqual([row[2]["number"] for row in ordered], [12, 11, 10])

    def test_remote_cleanup_event_reports_deleted_and_failed(self):
        from dispatcher import _remote_cleanup_event

        self.assertIsNone(_remote_cleanup_event(1, None))
        self.assertIsNone(_remote_cleanup_event(1, {"deleted": False, "skipped": "not_merged"}))
        self.assertEqual(
            _remote_cleanup_event(1, {"deleted": True, "remote": "fix/x"}),
            {"issue": 1, "action": "post_merge_remote_branch_deleted", "remote": "fix/x"},
        )
        failed = _remote_cleanup_event(2, {"deleted": False, "remote": "fix/y", "error": "RuntimeError: nope"})
        self.assertEqual(failed["action"], "post_merge_remote_branch_delete_failed")
        self.assertEqual(failed["error"], "RuntimeError: nope")

    def test_best_effort_remote_cleanup_returns_error_instead_of_swallowing(self):
        from unittest import mock

        import dispatcher

        entry = {"published": {"remote_branch": "fix/z", "head_sha": "a" * 40}}
        config = {"repo_dir": str(Path(".").resolve())}
        with mock.patch.object(dispatcher, "delete_merged_remote_branch", side_effect=RuntimeError("git down")):
            res = dispatcher._cleanup_merged_remote_branch_best_effort(config, entry)
        self.assertFalse(res["deleted"])
        self.assertIn("git down", res["error"])
        self.assertEqual(res["remote"], "fix/z")

    def test_transient_kept_cleanup_reasons_are_retried_then_given_up(self):
        from unittest import mock

        import dispatcher

        now = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
        transient = "无法确认工作树、本地分支和远端分支均已合入 origin 目标分支"
        permanent = "禁止删除目标分支"
        state = {
            "issues": {
                "1": {"cleanup_pending": True},
                "2": {"cleanup_pending": True},
            }
        }
        fake = lambda *a, **k: {
            "removed": [],
            "failed": [],
            "kept": [{"issue": 1, "reason": transient}, {"issue": 2, "reason": permanent}],
        }
        with mock.patch.object(dispatcher, "_persist_runtime_state"), mock.patch.object(
            dispatcher, "cleanup_worktrees_run", side_effect=fake
        ):
            dispatcher.reconcile_merged_worktree_cleanups(Path("."), {"scope": "s"}, state, None, None, now)
            # Transient: still pending with a cooldown; permanent: stops immediately.
            self.assertTrue(state["issues"]["1"]["cleanup_pending"])
            self.assertEqual(state["issues"]["1"]["cleanup_attempts"], 1)
            self.assertIn("cleanup_cooldown_until", state["issues"]["1"])
            self.assertNotIn("cleanup_pending", state["issues"]["2"])
            self.assertEqual(state["issues"]["2"]["cleanup_skipped_reason"], permanent)

            later = now
            for _ in range(2):
                later = later + timedelta(seconds=dispatcher._POST_MERGE_CLEANUP_COOLDOWN_SECONDS + 1)
                dispatcher.reconcile_merged_worktree_cleanups(Path("."), {"scope": "s"}, state, None, None, later)
            self.assertNotIn("cleanup_pending", state["issues"]["1"])
            self.assertEqual(state["issues"]["1"]["cleanup_skipped_reason"], transient)


if __name__ == "__main__":
    unittest.main()
