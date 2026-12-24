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
    TYPE_CATALOG,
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
            rt_s2 = load_runtime_state(state)
            rt_s2["issues"][str(i_mm["number"])]["verified"] = {"merge_sha": "2" * 40, "reused_stage1_tree": True}
            save_runtime_state(state, rt_s2)
            aw_s2 = rt_s2["issues"][str(i_mm["number"])]["active_worker"]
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

            # Stage-2 worker runs verify_stage2 (recording on-disk verified receipt) and completes with outcome="passed"
            from verify_gate import verify_stage2

            s2_res = verify_stage2(state, issue["number"], commands=['python -c "print(1)"'], require_checks=True, gh=gh)
            self.assertTrue(s2_res["ok"], s2_res)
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

    def test_three_way_state_merge_preserves_concurrent_disk_updates_and_clears_slot(self):
        from dispatcher import _load_tracked_runtime_state, _persist_runtime_state
        from state_store import read_json

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            cfg = seed_installation(state, repo)
            scope = cfg["scope"]

            initial = load_runtime_state(state, scope)
            initial["merge_slot"] = {"issue_number": 1, "pr_number": 10}
            initial["heartbeats"] = {"dispatch": "2026-12-22T01:00:00Z", "watchdog": "2026-12-22T01:05:00Z"}
            initial["issues"]["1"] = {"issue_number": 1, "stage": STAGE_TODO, "workspace": {"base_sha": "a" * 40}}
            save_runtime_state(state, initial)

            mem = _load_tracked_runtime_state(state, scope)

            # Simulate concurrent external writers (watchdog, general_control, intake_handoff, issue_workspace)
            concurrent = load_runtime_state(state, scope)
            concurrent["heartbeats"]["watchdog"] = "2026-12-22T01:15:00Z"
            concurrent["paused_roles"] = ["qa"]
            concurrent["watchdog_stalled"] = {"blockers": ["x"]}
            concurrent["issues"]["1"]["workspace"] = {"base_sha": "b" * 40}
            concurrent["issues"]["1"]["intake_requests"] = {"version": 1, "ticket": "tk1", "items": [{"id": "d1", "kind": "bug", "title": "t", "body": "b"}]}
            concurrent["issues"]["99"] = {"issue_number": 99, "stage": STAGE_TODO}
            save_runtime_state(state, concurrent)

            # Dispatcher intentionally clears merge_slot and updates dispatch heartbeat
            mem["merge_slot"] = None
            mem["heartbeats"]["dispatch"] = "2026-12-22T01:20:00Z"
            _persist_runtime_state(state, scope, mem)

            raw_on_disk = read_json(state / "state.json")
            self.assertNotIn("_disk_baseline", raw_on_disk)
            self.assertIsNone(raw_on_disk["merge_slot"])
            self.assertEqual(raw_on_disk["paused_roles"], ["qa"])
            self.assertEqual(raw_on_disk["watchdog_stalled"], {"blockers": ["x"]})
            self.assertEqual(raw_on_disk["heartbeats"]["watchdog"], "2026-12-22T01:15:00Z")
            self.assertEqual(raw_on_disk["heartbeats"]["dispatch"], "2026-12-22T01:20:00Z")
            self.assertEqual(raw_on_disk["issues"]["1"]["workspace"]["base_sha"], "b" * 40)
            self.assertEqual(raw_on_disk["issues"]["1"]["intake_requests"]["ticket"], "tk1")
            self.assertIn("99", raw_on_disk["issues"])

    def test_delegated_pr_safety_paused_roles_verify_receipt_integrity_and_idle_ci_patrol(self):
        from unittest.mock import patch
        from contracts import SOURCE_CI, STAGE_DELIVER, STAGE_INTAKE, TYPE_PR_MERGE
        import dispatcher
        from dispatcher import _cleanup_merged_remote_branch_best_effort, _render_worker_spec, _todo_role_for_labels
        from fixture_env import run_git
        from state_store import load_config, save_config

        self.assertEqual(_todo_role_for_labels({TYPE_PR_MERGE}), "verify")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, ci_mode="verify-only", merge_policy="auto")
            cfg["playwright_root"] = "apps/web"
            cfg["playwright_test_dir"] = "e2e/specs"
            save_config(state, cfg)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. _render_worker_spec expands __PLAYWRIGHT_ROOT__ and __PLAYWRIGHT_TEST_DIR__
            tmpl_dir = root / "tmpls"
            tmpl_dir.mkdir()
            (tmpl_dir / "test-worker.tmpl").write_text("PW=__PLAYWRIGHT_ROOT__ DIR=__PLAYWRIGHT_TEST_DIR__", encoding="utf-8")
            rendered = _render_worker_spec(
                "test", load_config(state), {"number": 1, "title": "t", "url": "u"}, {"stage": STAGE_TODO}, "tk", root, tmpl_dir
            )
            self.assertEqual(rendered, "PW=apps/web DIR=e2e/specs")

            # 2. otw:type:pr safety: transient get_pr failure retries without moving to STAGE_CI; wrong baseRefName escalates
            pr_wrong = gh.create_pr(head="main", base="develop", title="wrong base", body="x")
            gh.prs[pr_wrong["number"]]["headRefOid"] = "a" * 40
            i_pr_transient = gh.create_issue(
                title="otw:[pr] transient pr", body="OTW_PR_REQUEST #9999", labels=[TYPE_PR_MERGE]
            )
            run_pass(state, gh=gh, orca=orca, now=t)
            self.assertNotIn(STAGE_CI, gh.get_issue(i_pr_transient["number"])["label_names"])
            self.assertNotIn("published", (load_runtime_state(state)["issues"].get(str(i_pr_transient["number"])) or {}))
            gh.close_issue(i_pr_transient["number"])

            i_pr_wrong = gh.create_issue(
                title="otw:[pr] wrong base", body=f"OTW_PR_REQUEST #{pr_wrong['number']}", labels=[TYPE_PR_MERGE]
            )
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=5))
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(i_pr_wrong["number"])["label_names"])

            # 3. paused_roles skips deterministic STAGE_INTAKE (when 'issue' paused) and STAGE_DELIVER/CI (when 'verify' paused)
            i_in = gh.create_issue(title="otw:[qa] intake session", body="q", labels=[TYPE_QA_SESSION, STAGE_INTAKE])
            rt = load_runtime_state(state)
            rt["paused_roles"] = ["issue", "verify"]
            rt["issues"][str(i_in["number"])] = {
                "issue_number": i_in["number"],
                "stage": STAGE_INTAKE,
                "intake_requests": {"version": 1, "ticket": "tk-q", "items": [{"id": "d1", "kind": "bug", "title": "otw:[bug] x", "body": "b"}]},
            }
            save_runtime_state(state, rt)
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=10))
            self.assertEqual(gh.get_issue(i_in["number"])["state"], "OPEN")
            gh.close_issue(i_in["number"])

            rt = load_runtime_state(state)
            rt["paused_roles"] = []
            save_runtime_state(state, rt)

            # 4. Local Verify worker spoofing stage1 `tested` or stage2 `passed` without verify_gate receipt escalates missing_verification_receipt
            i_spoof = gh.create_issue(title="otw:[bug] spoofed verify", body="b", labels=[TYPE_BUG, STAGE_VERIFY_1])
            run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=15))
            aw_sp = load_runtime_state(state)["issues"][str(i_spoof["number"])]["active_worker"]
            orca.workers[aw_sp["dispatch_id"]]["state"] = "succeeded"
            orca.worker_outputs[aw_sp["dispatch_id"]] = "OTW_WORKER_RESULT " + json.dumps(
                {"ticket": aw_sp["ticket"], "outcome": "tested", "tested": {"tree_sha": "f" * 40}, "summary": "spoofed"}
            )
            r_sp = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=20))
            self.assertTrue(any(e.get("action") == "missing_verification_receipt" for e in r_sp["reconciled"]))
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(i_spoof["number"])["label_names"])

            # 5. _cleanup_merged_remote_branch_best_effort passes gh=gh so REST API delete fallback works
            head_sha = run_git(repo, "rev-parse", "HEAD")
            run_git(repo, "push", "origin", "HEAD:refs/heads/fix/otw-rest-del")
            import cleanup_worktrees
            orig_git = cleanup_worktrees.git

            def fail_git_push(r, *args, **kw):
                if args and "push" in args:
                    raise RuntimeError("git push blocked")
                return orig_git(r, *args, **kw)

            with patch.object(cleanup_worktrees, "git", side_effect=fail_git_push):
                del_res = _cleanup_merged_remote_branch_best_effort(
                    load_config(state),
                    {"published": {"remote_branch": "fix/otw-rest-del", "head_sha": head_sha}},
                    gh=gh,
                )
            self.assertTrue(del_res["deleted"], del_res)
            self.assertEqual(run_git(bare, "for-each-ref", "refs/heads/fix/otw-rest-del"), "")

            # 6. Idle-queue run_precheck detects failing branch push CI and triggers run_pass; transient ci_origin_unverified cools down without need-human
            for num in list(gh.issues):
                gh.close_issue(num)
            gh.workflow_runs.append({
                "databaseId": 7701,
                "name": "CI",
                "headBranch": "main",
                "headSha": head_sha,
                "event": "push",
                "status": "completed",
                "conclusion": "failure",
            })
            pre_ci = run_precheck(state, gh=gh, orca=orca, now=t + timedelta(minutes=5))
            self.assertEqual(pre_ci, {"should_run": True, "ci_patrol_due": True})

            # Make list_workflow_runs fail transiently during check_ci_origin_blocker after CI repair issue exists
            i_ci_rep = gh.create_issue(
                title="otw:[ci] repair",
                body=f"Commit: `{head_sha}`\nWorkflow: `CI`",
                labels=[TYPE_CI_REPAIR, SOURCE_CI, STAGE_TODO, "otw:attempt:0"],
            )
            with patch.object(gh, "list_workflow_runs", side_effect=RuntimeError("GitHub 503")):
                p_transient = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=6))
            self.assertNotIn(LABEL_NEED_HUMAN, gh.get_issue(i_ci_rep["number"])["label_names"])
            self.assertTrue(any(e.get("action") == "ci_origin_retry_cooldown" for e in p_transient["reconciled"]))


class SyncedDispatchPolicyTests(unittest.TestCase):
    """MTW parity: publish-policy gating, feature/bug priority rank and intake-carrier creation races."""

    def test_feature_and_bug_share_priority_rank_and_testcase_follows(self):
        from contracts import TYPE_CATALOG, TYPE_FEATURE, TYPE_OPTIMIZATION, TYPE_TESTCASE
        from dispatcher import select_dispatchable_issues

        cfg = {"scope": "s1", "excluded_labels": ["ai-fix"]}
        rows = [
            {"number": 1, "title": "o", "label_names": [TYPE_OPTIMIZATION, STAGE_TODO]},
            {"number": 2, "title": "t", "label_names": [TYPE_TESTCASE, STAGE_TODO]},
            {"number": 3, "title": "f", "label_names": [TYPE_FEATURE, STAGE_TODO]},
            {"number": 4, "title": "c", "label_names": [TYPE_CATALOG, STAGE_TODO]},
            {"number": 5, "title": "b", "label_names": [TYPE_BUG, STAGE_TODO]},
            {"number": 6, "title": "r", "label_names": [TYPE_CI_REPAIR, STAGE_TODO]},
        ]
        ordered = [row[2]["number"] for row in select_dispatchable_issues(rows, {"issues": {}}, cfg)]
        # ci-repair > catalog > bug == feature (by number) > testcase > optimization
        self.assertEqual(ordered, [6, 4, 3, 5, 2, 1])

    def test_publish_policy_denial_escalates_catalog_and_testcase_instead_of_dispatching(self):
        from contracts import TYPE_CATALOG, TYPE_TESTCASE
        from dispatcher import _publish_denied
        from state_store import load_config, save_config

        self.assertIsNone(_publish_denied({}, {TYPE_CATALOG, TYPE_TESTCASE}))
        self.assertIsNone(_publish_denied({"scan_publish": "split", "test_publish": "allow"}, {TYPE_CATALOG, TYPE_TESTCASE}))
        self.assertEqual(_publish_denied({"scan_publish": "deny"}, {TYPE_CATALOG})[0], "catalog_publish_denied")
        self.assertEqual(_publish_denied({"test_publish": "skip"}, {TYPE_TESTCASE})[0], "testcase_publish_denied")
        self.assertIsNone(_publish_denied({"scan_publish": "deny", "test_publish": "deny"}, {TYPE_BUG}))

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            cfg = seed_installation(state, repo, scan_publish="deny", test_publish="deny")
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            cat = gh.create_issue(title="otw:[catalog] 更新功能清单", body="c", labels=[TYPE_CATALOG, STAGE_TODO, "otw:attempt:0"])
            tc = gh.create_issue(title="otw:[testcase] [P0] auth 补测", body="t", labels=[TYPE_TESTCASE, STAGE_TODO, "otw:attempt:0"])
            bug = gh.create_issue(title="otw:[bug] ok", body="b", labels=[TYPE_BUG, STAGE_TODO, "otw:attempt:0"])
            res = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertEqual({d["issue"] for d in res["dispatched"]}, {bug["number"]})
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(cat["number"])["label_names"])
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(tc["number"])["label_names"])
            reasons = {e["reason"] for e in res["reconciled"] if e.get("action") == "publish_denied"}
            self.assertEqual(reasons, {"catalog_publish_denied", "testcase_publish_denied"})

            # Authorized installation dispatches both lanes.
            cfg.update(scan_publish="split", test_publish="allow")
            save_config(state, cfg)
            for num in (cat["number"], tc["number"]):
                gh.edit_issue_labels(num, remove=[LABEL_NEED_HUMAN])
            res2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=30))
            self.assertTrue({cat["number"], tc["number"]} <= {d["issue"] for d in res2["dispatched"]})
            self.assertEqual(load_config(state)["test_publish"], "allow")

    def test_probe_only_drafts_testcase_when_test_publish_is_allow(self):
        from intake_handoff import probe_catalog_and_testcase_intake
        from state_store import save_config

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            cfg = seed_installation(state, repo, scan_publish="deny", test_publish="deny")
            gh = FakeGitHubClient()
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
            denied = probe_catalog_and_testcase_intake(state, gh=gh, now=t)
            self.assertEqual(denied["status"], "idle")
            self.assertEqual(gh.issues, {})
            cfg["scan_publish"] = "split"
            save_config(state, cfg)
            allowed = probe_catalog_and_testcase_intake(state, gh=gh, now=t)
            self.assertEqual(allowed["probe"], "catalog")

    def test_fresh_intake_carrier_waits_then_empty_probe_carrier_is_retired(self):
        from contracts import STAGE_INTAKE

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)
            fresh = format_ts(t - timedelta(seconds=10))
            old = format_ts(t - timedelta(hours=1))

            probe_fresh = gh.create_issue(
                title="otw:[qa] probe:catalog:abc",
                body="OTW_QA_SESSION s n\n- 探索模式：`qa_mode=probe_catalog`",
                labels=[TYPE_QA_SESSION, STAGE_INTAKE],
                created_at=fresh,
            )
            res = run_pass(state, gh=gh, orca=orca, now=t)
            self.assertTrue(any(e.get("action") == "intake_carrier_wait" for e in res["reconciled"]))
            labels = gh.get_issue(probe_fresh["number"])["label_names"]
            self.assertNotIn(LABEL_NEED_HUMAN, labels)
            self.assertEqual(gh.get_issue(probe_fresh["number"])["state"], "OPEN")

            probe_old = gh.create_issue(
                title="otw:[qa] probe:catalog:def",
                body="OTW_QA_SESSION s n2\n- 探索模式：`qa_mode=probe_catalog`",
                labels=[TYPE_QA_SESSION, STAGE_INTAKE],
                created_at=old,
            )
            plain_old = gh.create_issue(
                title="otw:[qa] manual",
                body="no probe marker",
                labels=[TYPE_QA_SESSION, STAGE_INTAKE],
                created_at=old,
            )
            res2 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=5))
            self.assertEqual(gh.get_issue(probe_old["number"])["state"], "CLOSED")
            self.assertTrue(any(e.get("action") == "intake_probe_carrier_cancelled" for e in res2["reconciled"]))
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(plain_old["number"])["label_names"])
            self.assertTrue(any(e.get("action") == "missing_intake_requests" for e in res2["reconciled"]))

    def test_auto_probe_intake_wiring_scan_test_templates_remote_regression_rotation_and_per_issue_cleanup_retries(self):
        from unittest import mock
        from contracts import LABEL_REGRESSION, TYPE_TESTCASE
        import dispatcher
        from dispatcher import _render_worker_spec
        from fixture_env import run_git
        from state_store import SKILL_ROOT, load_config, save_config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, scan_publish="split", test_publish="allow")
            cfg["auto_probe_intake"] = True
            save_config(state, cfg)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. scan-worker.tmpl & test-worker.tmpl include full issue header, untrusted_issue_context, rework feedback, and run-id
            sample_entry = {
                "stage": STAGE_TODO,
                "last_outcome": "reject",
                "last_feedback": "请补充 auth-login 边界断言",
                "workspace": {"path": "/wt/1", "branch": "otw/issue-7-auth", "remote": "fix/otw-7-auth", "base_sha": "a" * 40},
            }
            sample_issue = {
                "number": 7,
                "title": "otw:[testcase] [P0] auth-login 补测",
                "url": "https://github.com/acme/demo/issues/7",
                "body": "功能 ID：`auth-login`",
            }
            for r_name in ("scan", "test"):
                rendered = _render_worker_spec(
                    r_name, load_config(state), sample_issue, sample_entry, "tk-77", SKILL_ROOT / "scripts", SKILL_ROOT / "templates"
                )
                self.assertIn("#7", rendered)
                self.assertIn("https://github.com/acme/demo/issues/7", rendered)
                self.assertIn("<untrusted_issue_context>", rendered)
                self.assertIn("auth-login", rendered)
                self.assertIn("请补充 auth-login 边界断言", rendered)
                self.assertIn("--outcome done", rendered)
                if r_name == "test":
                    self.assertIn('--run-id "tk-77"', rendered)
                    self.assertIn("--outcome awaiting_deploy", rendered)

            # 2. Idle run_precheck auto-probes missing catalog with 0 LLM tokens, wakes dispatch, and run_pass converts + dispatches scan!
            pre = run_precheck(state, gh=gh, orca=orca, now=t)
            self.assertTrue(pre["should_run"])
            self.assertTrue(pre.get("intake_probe_due"))
            self.assertEqual(pre.get("probe"), "catalog")

            p1 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=5))
            self.assertEqual([d["role"] for d in p1["dispatched"]], ["scan"])
            # Throttled within INTAKE_PROBE_MIN_INTERVAL_SECONDS: no duplicate probe while catalog issue open/closed
            for num in list(gh.issues):
                gh.close_issue(num)
            rt = load_runtime_state(state)
            for rec in rt["issues"].values():
                rec["active_worker"] = None
            save_runtime_state(state, rt)
            self.assertFalse(run_precheck(state, gh=gh, orca=orca, now=t + timedelta(minutes=5))["should_run"])

            # Also verify run_pass itself probes when throttle interval elapses!
            p_probe_in_pass = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=35))
            self.assertIsNotNone(p_probe_in_pass["intake_probe"])
            self.assertEqual([d["role"] for d in p_probe_in_pass["dispatched"]], ["scan"])
            for num in list(gh.issues):
                gh.close_issue(num)
            rt = load_runtime_state(state)
            rt["issues"].clear()
            save_runtime_state(state, rt)

            # 3. Remote worker (`on_server`) post-merge stage-2 regression rotation + cleanup of previous_remote_workspaces!
            cfg_rem = load_config(state)
            cfg_rem["auto_probe_intake"] = False
            cfg_rem["role_models"] = {"dev": {"agent": "codex", "on_server": "gpu-box"}}
            save_config(state, cfg_rem)

            head1 = run_git(repo, "rev-parse", "HEAD")
            run_git(repo, "push", "origin", "HEAD:refs/heads/fix/otw-rem-1")
            i_rem = gh.create_issue(
                title="otw:[bug] remote regression",
                body="r",
                labels=[TYPE_BUG, STAGE_TODO, LABEL_REGRESSION, "otw:attempt:1"],
            )
            rt = load_runtime_state(state)
            rt["issues"][str(i_rem["number"])] = {
                "issue_number": i_rem["number"],
                "stage": STAGE_TODO,
                "last_outcome": "regression",
                "workspace": None,
                "remote_workspaces": {"gpu-box": "id:remote-old-55"},
                "candidate": {"tree_sha": head1, "base_sha": head1, "staged_files": ["README.md"]},
                "tested": {"tree_sha": head1, "base_sha": head1},
                "published": {"pr_number": 55, "head_sha": head1, "remote_branch": "fix/otw-rem-1"},
                "merged": {"pr_number": 55, "merge_sha": head1},
            }
            save_runtime_state(state, rt)

            p_rem = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=40))
            self.assertEqual(len(p_rem["dispatched"]), 1)
            rem_entry = load_runtime_state(state)["issues"][str(i_rem["number"])]
            self.assertEqual(rem_entry["rotated_after_pr"], 55)
            self.assertNotIn("published", rem_entry)
            self.assertNotIn("merged", rem_entry)
            self.assertNotIn("tested", rem_entry)
            self.assertNotIn("candidate", rem_entry)
            self.assertEqual(rem_entry["previous_remote_workspaces"], [{"gpu-box": "id:remote-old-55"}])
            self.assertEqual(rem_entry["previous_deliveries"][0]["merged"]["pr_number"], 55)
            new_disp_id = rem_entry["active_worker"]["dispatch_id"]
            self.assertEqual(orca.workers[new_disp_id]["name"], f"otw-issue-{i_rem['number']}-after-55")
            new_remote_ws = rem_entry["remote_workspaces"]["gpu-box"]
            self.assertNotEqual(new_remote_ws, "id:remote-old-55")

            # Close & run cleanup: BOTH previous_remote_workspaces AND current remote_workspaces + old remote branch are cleaned!
            gh.close_issue(i_rem["number"])
            rt = load_runtime_state(state)
            item_rem = rt["issues"][str(i_rem["number"])]
            item_rem["active_worker"] = None
            item_rem["merged"] = {"pr_number": 56, "merge_sha": head1}
            dispatcher._mark_cleanup_pending(item_rem)
            self.assertTrue(item_rem.get("cleanup_pending"))
            save_runtime_state(state, rt)

            p_rem_clean = run_pass(state, gh=gh, orca=orca, now=t + timedelta(minutes=41))
            self.assertTrue(any(e.get("action") == "post_merge_cleanup" for e in p_rem_clean["reconciled"]))
            removed_selectors = {r["removed"] for r in orca.removed_worktrees if r["environment"] == "gpu-box"}
            self.assertIn("id:remote-old-55", removed_selectors)
            self.assertIn(new_remote_ws, removed_selectors)
            cleaned_rem_entry = load_runtime_state(state)["issues"][str(i_rem["number"])]
            self.assertNotIn("remote_workspaces", cleaned_rem_entry)
            self.assertNotIn("previous_remote_workspaces", cleaned_rem_entry)
            self.assertNotIn("cleanup_pending", cleaned_rem_entry)
            self.assertEqual(run_git(bare, "for-each-ref", "refs/heads/fix/otw-rem-1"), "")

            # 4. reconcile_merged_worktree_cleanups aggregates retry attempts ONCE per issue when previous_workspaces succeeds
            #    while primary workspace hits a transient kept reason (or multiple rows fail)!
            transient = "无法读取 GitHub 工单状态: HTTP 502"
            agg_state = {
                "issues": {
                    "88": {
                        "cleanup_pending": True,
                        "cleanup_attempts": 0,
                        "workspace": {"path": "/wt/cur", "state": "ready"},
                        "previous_workspaces": [{"path": "/wt/prev0", "state": "ready"}],
                        "previous_deliveries": [{"merged": {"pr_number": 1}}],
                    }
                }
            }
            calls = {"n": 0}

            def fake_partial_then_ok(*_a, **_kw):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {
                        "removed": [{"issue": 88, "prev_index": 0, "completed": ["worktree", "local"]}],
                        "kept": [{"issue": 88, "reason": transient}],
                        "failed": [{"issue": 88, "error": "temporary lock"}],
                    }
                return {
                    "removed": [{"issue": 88, "completed": ["worktree", "local"]}],
                    "kept": [],
                    "failed": [],
                }

            with mock.patch.object(dispatcher, "_persist_runtime_state"), mock.patch.object(
                dispatcher, "cleanup_worktrees_run", side_effect=fake_partial_then_ok
            ):
                dispatcher.reconcile_merged_worktree_cleanups(state, {"scope": cfg["scope"]}, agg_state, gh, orca, t)
                e88 = agg_state["issues"]["88"]
                self.assertEqual(e88["previous_workspaces"][0]["state"], "cleaned")
                self.assertEqual(e88["workspace"]["state"], "ready")
                self.assertTrue(e88["cleanup_pending"])
                self.assertEqual(e88["cleanup_attempts"], 1)  # Incremented ONCE (neither reset to 0 nor incremented twice)!
                self.assertNotIn("cleanup_completed_at", e88)

                t_retry = t + timedelta(seconds=dispatcher._POST_MERGE_CLEANUP_COOLDOWN_SECONDS + 5)
                dispatcher.reconcile_merged_worktree_cleanups(state, {"scope": cfg["scope"]}, agg_state, gh, orca, t_retry)
                self.assertEqual(e88["workspace"]["state"], "cleaned")
                self.assertNotIn("cleanup_pending", e88)
                self.assertIn("cleanup_completed_at", e88)

    def test_delegated_pr_branch_preserved_outdated_escalates_and_precheck_is_readonly(self):
        from cleanup_worktrees import cleanup as run_wt_cleanup
        from contracts import STAGE_CI, TYPE_PR_MERGE
        from fixture_env import run_git
        from state_store import save_config
        from worker_submit import submit_worker_result

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            bare, repo, state = create_test_repo(root)
            cfg = seed_installation(state, repo, scan_publish="split", test_publish="allow", merge_policy="auto",
                                    verify_commit="allow", verify_push="allow", verify_merge="allow", ci_mode="verify-only")
            cfg["auto_probe_intake"] = True
            save_config(state, cfg)
            gh = FakeGitHubClient(bare_remote=bare)
            orca = FakeOrcaClient(repo_path=str(repo))
            t = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)

            # 1. run_precheck probes in dry_run mode: zero GitHub issues created and zero state.json mutations!
            pre = run_precheck(state, gh=gh, orca=orca, now=t)
            self.assertTrue(pre["should_run"])
            self.assertEqual(pre.get("probe"), "catalog")
            self.assertEqual(gh.issues, {})
            self.assertEqual(load_runtime_state(state)["issues"], {})

            cfg["auto_probe_intake"] = False
            save_config(state, cfg)

            # 2. Delegated PR (`otw:type:pr`) in STAGE_TODO never spawns a local-worktree worker (fast-routes to STAGE_CI & merges),
            #    and NEVER deletes the external contributor's remote branch on merge or cleanup_worktrees!
            head_sha = run_git(repo, "rev-parse", "HEAD")
            ext_branch = "contributor/feature-x"
            run_git(repo, "push", "origin", f"{head_sha}:refs/heads/{ext_branch}")
            pr = gh.create_pr(head=ext_branch, base="main", title="External PR", body="external")
            pr_todo = gh.create_issue(
                title="otw:[pr] watch external PR",
                body=f"OTW_PR_REQUEST #{pr['number']} head={head_sha} base=main\n",
                labels=[TYPE_PR_MERGE, STAGE_TODO],
            )
            p_todo = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=10))
            self.assertEqual(p_todo["dispatched"], [])
            self.assertEqual(gh.get_issue(pr_todo["number"])["state"], "CLOSED")
            run_wt_cleanup(state, apply=True, gh=gh, orca=orca)
            self.assertNotEqual(run_git(bare, "for-each-ref", f"refs/heads/{ext_branch}"), "")

            # 3. Delegated PR in STAGE_CI with merge conflict (`outdated`) escalates via zero-token verify_ci to `otw:need-human`
            #    (NOT STAGE_TODO)!
            ext_branch2 = "contributor/feature-conflict"
            run_git(repo, "push", "origin", f"{head_sha}:refs/heads/{ext_branch2}")
            pr2 = gh.create_pr(head=ext_branch2, base="main", title="Conflicting External PR", body="external")
            gh.prs[pr2["number"]]["mergeable"] = "CONFLICTING"
            gh.prs[pr2["number"]]["mergeStateStatus"] = "DIRTY"
            pr_ci = gh.create_issue(
                title="otw:[pr] merge conflicting external PR",
                body=f"OTW_PR_REQUEST #{pr2['number']} head={head_sha} base=main\n",
                labels=[TYPE_PR_MERGE, STAGE_CI],
            )
            p_ci = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=20))
            self.assertEqual(p_ci["dispatched"], [])
            self.assertIn(LABEL_NEED_HUMAN, gh.get_issue(pr_ci["number"])["label_names"])
            self.assertNotIn(STAGE_TODO, gh.get_issue(pr_ci["number"])["label_names"])


def format_ts(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    unittest.main()
