import json
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import test_native_dispatch as fixtures
import test_native_verify as verify
import test_qa_paths as qa
from native_autopilots import dispatch_history
from native_dispatch import NativeDispatcher
from native_contract import DISPATCH_TRIGGERS
import dispatch_entry
import worker_context
import publisher_plan


class DispatchRegression(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.io = fixtures.FakeIO(fixtures.make_config())

    def bug(self):
        self.io.add_issue("bug", labels=("mtw:type:bug", fixtures.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                          metadata={"mtw_native_scope": self.io.scope})

    def dispatch(self, mode="dev", task=None, limit=None):
        runner = NativeDispatcher(self.io.config, mode=mode, io=self.io, task_id=task)
        runner.runtime_home = self.home
        if limit:
            runner.write_limit = limit
        return runner.run()

    def test_invalid_trigger_never_writes(self):
        self.bug()
        row = self.io.ap_runs["ap-dev"][0]
        row.update(task_id="task", created_at=self.io.now().isoformat())
        for task in ("wrong", "task"):
            self.assertEqual(self.dispatch(task=task)["exit_reason"], "invalid_trigger")
        row["status"] = "running"
        self.io.ap_runs["ap-dev"].append(dict(row, id="duplicate"))
        self.assertEqual(self.dispatch(task="task")["exit_reason"], "invalid_trigger")
        self.assertFalse(any(c[:2] in (("issue", "metadata"), ("issue", "assign")) for c in self.io.calls))

    def test_direct_route_matches_only_the_current_task(self):
        state = dict(self.io.config, embedded=self.io.config, autopilot_id="ap-dev", qa_autopilot_id="ap-qa", qa_handoff_autopilot_id="ap-qa_handoff",
                     agents=[dict(agent_id="dispatch", agent_name="test", role="Dispatchbot")],
                     bindings=dict(test="rt"))
        self.io.config["dispatcher_agent"] = "dispatch"
        env = dict(MULTICA_TASK_ID="task", MULTICA_AGENT_ID="dispatch", MULTICA_WORKSPACE_ID=state["workspace"])
        self.io.ap_runs["ap-dev"][0].update(status="running", task_id="task", source="manual")
        def cli(*args):
            if args[:2] == ("agent", "tasks"):
                return [dict(id="task", status="running", runtime_id="rt", agent_id="dispatch",
                             kind="autopilot", workspace_id=state["workspace"], autopilot_run_id="aprun-dev-1")]
            return self.io.cli(*args)
        self.assertEqual(dispatch_entry.route(state, env, cli), [DISPATCH_TRIGGERS["dev"], self.io.scope])
        self.io.ap_runs["ap-dev"][0]["status"] = "completed"
        with self.assertRaises(ValueError):
            dispatch_entry.route(state, env, cli)

    def test_idle_pass_does_not_read_worker_histories(self):
        self.dispatch()
        self.assertFalse(any(c[0] in ("agent", "runtime") for c in self.io.calls))

    def interrupt(self, mode):
        real = self.io.cli
        def fail(*args, **kwargs):
            if args[:2] == ("issue", "assign"):
                raise TimeoutError
            return real(*args, **kwargs)
        with patch.object(self.io, "cli", side_effect=fail), self.assertRaises(TimeoutError):
            self.dispatch(mode)
        self.io.now_dt += timedelta(minutes=4)

    def test_orphan_claim_recovered_without_replaying_ticket(self):
        for mode in ("dev", "qa"):
            with self.subTest(mode=mode):
                if mode == "dev":
                    self.bug()
                else:
                    self.io = qa.catalog([qa.path()])
                self.interrupt(mode)
                item = self.io.issues["bug"] if mode == "dev" else qa.sessions(self.io)[0]
                ticket = item["metadata"]["mtw_ticket"]
                for _ in range(3):
                    self.assertEqual(self.dispatch(mode)["dispatched"], 0)
                self.assertEqual(item["status"], "todo")
                self.assertEqual(self.dispatch(mode)["dispatched"], 1)
                self.assertNotEqual(item["metadata"]["mtw_ticket"], ticket)
                self.assertEqual(len(self.io.runs[item["id"]]), 1)
                if mode == "qa":
                    self.assertEqual(len(qa.sessions(self.io)), 1)
                    self.assertNotIn("mtw_native_qa_session", self.io.issues["ctrl-1"]["metadata"])

    def test_unknown_run_never_reassigned(self):
        self.bug()
        self.interrupt("dev")
        self.io.runs["bug"].append(dict(id="late", status="completed", agent_id="agent-dev"))
        for _ in range(4):
            self.assertEqual(self.dispatch()["dispatched"], 0)
        self.assertEqual(self.io.issues["bug"]["status"], "in_progress")

    def test_budget_protects_existing_qa(self):
        self.io = qa.catalog([qa.path()])
        item = self.io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": self.io.scope})
        self.assertEqual(self.dispatch("qa", limit=4)["exit_reason"], "write_budget_reached")
        self.assertNotIn("mtw_ticket", item["metadata"])
        self.assertEqual(item["status"], "todo")

    def test_deploy_probe_gates_new_and_existing_qa(self):
        self.io = qa.catalog([qa.path()])
        self.io.config["qa_deploy_precheck"] = True
        item = self.io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": self.io.scope})
        self.io.gh_responses[f"compare/{qa.SHA_BASE}...{qa.SHA_TIP}"] = dict(
            status="ahead", merge_base_commit=dict(sha=qa.SHA_BASE),
            files=[dict(status="modified", filename=".mtw/features/index.json"),
                   dict(status="modified", filename="backend/app.py")])
        with patch("testbot_deploy.deployment", return_value=dict(branch="dev", commit=qa.SHA_BASE)) as probe:
            self.assertEqual(self.dispatch("qa")["dispatched"], 0)
            probe.assert_called_once()
            self.assertFalse(qa.sessions(self.io))
        with patch("testbot_deploy.deployment", return_value=dict(branch="dev", commit=qa.SHA_TIP)):
            self.dispatch("qa")
            self.assertEqual(item["assignee_id"], "agent-qa")

    def test_catalog_only_tip_dispatches_new_todo_and_deployment_wait_without_deploy_run(self):
        for kind in ("new", "todo", "waiting"):
            with self.subTest(kind=kind):
                self.io = qa.catalog([qa.path()])
                self.io.config["qa_deploy_precheck"] = True
                if kind != "new":
                    meta = dict(mtw_native_scope=self.io.scope)
                    if kind == "waiting":
                        meta["mtw_native_wait"] = "deploy"
                    item = self.io.add_issue("qa", labels=("mtw:type:qa-session",), metadata=meta)
                self.io.gh_responses["commits/" + qa.SHA_BASE[:12]] = {"sha": qa.SHA_BASE}
                self.io.gh_responses[f"compare/{qa.SHA_BASE}...{qa.SHA_TIP}"] = dict(
                    status="ahead", merge_base_commit=dict(sha=qa.SHA_BASE),
                    files=[dict(status="modified", filename=".mtw/features/creator/part-generation.json")])
                with patch("testbot_deploy.deployment", return_value=dict(branch="dev", commit=qa.SHA_BASE[:12])):
                    report = self.dispatch("qa")
                self.assertFalse(report.get("deployment_wait"))
                self.assertFalse(any("actions/runs" in str(call) for call in self.io.gh_calls))
                if kind == "new":
                    item, = qa.sessions(self.io)
                    self.assertIn(qa.SHA_TIP, item["description"])
                self.assertEqual(item["assignee_id"], "agent-qa")
                self.assertNotIn("mtw_native_wait", item["metadata"])

    def test_history_skips_only_a_confirmed_terminal_suffix(self):
        now = self.io.now()
        rows = [dict(id=str(i), autopilot_id="ap", status="completed",
                     created_at=(now-timedelta(seconds=i)).isoformat()) for i in range(500)]
        rows[121]["status"] = "running"
        calls = []
        def api(*args):
            calls.append(int(args[-1]))
            return dict(total=len(rows), runs=rows[calls[-1]:calls[-1]+100])
        def read(at=now):
            calls.clear()
            return dispatch_history(api, "ap", self.home, at)
        self.assertEqual(len(read()), 500)
        rows.insert(0, dict(rows[0], id="new", status="failed", failure_reason="quota"))
        current = read()
        self.assertEqual(len(calls), 2)
        self.assertIn(rows[122], current)
        self.assertEqual(current[0]["failure_reason"], "quota")
        rows[124]["id"] = "different"
        self.assertEqual(len(read()), 501)
        self.assertEqual(len(read(now + timedelta(hours=2))), 501)

    def test_context_omits_unrelated_metadata(self):
        self.bug()
        self.dispatch()
        item = self.io.issues["bug"]
        item.update(workspace_id=self.io.config["workspace"], description="a"*3000,
                    identifier="BMTX-79", title="mtw:[bug] 登录页 / CORS")
        item["metadata"]["unrelated"] = "do not print"
        args = SimpleNamespace(issue="bug", project=item["project_id"], workspace=item["workspace_id"],
                               scope=self.io.scope, agent="agent-dev", role="dev")
        result = worker_context.context(self.io.cli, args)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["workspace_names"]["directory"], "bmtx-79-cors")
        self.assertTrue(result["needs_english_slug"])
        self.assertNotIn("do not print", json.dumps(result))
        item["title"] = "mtw:[bug] Fix login / CORS"
        english_result = worker_context.context(self.io.cli, args)
        self.assertEqual(english_result["workspace_names"]["directory"], "bmtx-79-fix-login-cors")
        self.assertNotIn("needs_english_slug", english_result)
        item["title"] = "mtw:[bug] Fix auth token=ghp_supersecret99"
        redacted_result = worker_context.context(self.io.cli, args)
        self.assertNotIn("ghp_supersecret99", json.dumps(redacted_result))
        item["assignee_id"] = "someone_else"
        with self.assertRaises(ValueError):
            worker_context.context(self.io.cli, args)

    def test_dev_checks_plan_handles_diff_check_prefix_and_single_command_cache(self):
        import check_runtime
        import dev_checks
        spec = dict(executor="host", commands=[check_runtime.DIFF_CHECK, *check_runtime.BATCH])
        selected = dev_checks.plan(
            spec,
            "github.com/raptoravis/dokiworlds",
            ["backend/app/a.py", "backend/tests/test_a.py", "frontend/src/a.ts", "frontend/tests/unit/a.test.ts"],
            ordinary=True,
            existing={"backend/app/a.py", "backend/tests/test_a.py", "frontend/src/a.ts", "frontend/tests/unit/a.test.ts"},
        )
        self.assertEqual(selected["mode"], "focused")
        cmds = [cmd for _, cmd in selected["steps"]]
        self.assertIn(check_runtime.BATCH[0], cmds)
        self.assertIn(check_runtime.BATCH[1], cmds)
        self.assertIn(check_runtime.BATCH[3], cmds)
        self.assertNotIn(check_runtime.BATCH[4], cmds)
        # Single-command CheckCache must not raise IndexError.
        cache = check_runtime.CheckCache(self.home, self.home / "repo", ["a", "b", "c"], [["pytest"]], "t1", None)
        self.assertFalse(cache.ready)

    def test_recent_rework_and_redacted_comment_previews(self):
        import dispatch_runtime
        cfg, io, issue = fixtures.NativeDispatchTests()._finished_dev()
        work = self.home / "feature"
        work.mkdir()
        issue["workspace_id"] = cfg["workspace"]
        meta = issue["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        claim["input"] = meta["mtw_candidate"].replace(fixtures.SHA_TREE, fixtures.SHA_TIP)
        meta["mtw_native_claim"] = json.dumps(claim)
        meta["mtw_issue_workspace"] = json.dumps(dict(issue="feature", state="ready", path=str(work),
                                                       branch="mtw/issue-feature", scope=io.scope))
        io.runs["feature"][0]["status"] = "running"
        with patch.object(Path, "cwd", return_value=work), patch(
                "dispatch_runtime.subprocess.check_output", side_effect=[b"full\0small\0", b"small\0"]):
            dispatch_runtime.worker_done(io.cli, "feature", meta["mtw_ticket"])
        def cli(*args):
            if args[:2] == ("issue", "comment"):
                return [dict(id=str(i), content="token=private") for i in range(8)]
            return io.cli(*args)
        result = worker_context.context(cli, SimpleNamespace(issue="feature", project=cfg["project"],
            workspace=cfg["workspace"], scope=io.scope, role="dev", agent="agent-dev"))
        self.assertEqual(result["rework_paths"], ["small"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["older_threads"], 4)

    def test_publisher_idle_requires_current_coverage_and_recent_green(self):
        state = dict(self.io.config, repo_dir=self.home)
        tip = fixtures.SHA_TIP
        with patch.object(publisher_plan, "git", return_value=tip), patch.object(
                publisher_plan.catalog, "catalog_summary", return_value=dict(tip=tip, status="valid", features=1)
        ), patch.object(publisher_plan, "recent_green", return_value=False) as recent, patch.object(
                publisher_plan, "covered", return_value=False) as covered:
            self.assertEqual(publisher_plan.plan(state, "scan", tip), "idle")
            self.assertEqual(publisher_plan.plan(state, "test", tip), "run")
            recent.return_value = True
            self.assertEqual(publisher_plan.plan(state, "test", tip), "run")
            covered.return_value = True
            self.assertEqual(publisher_plan.plan(state, "test", tip), "idle")

    def test_testbot_recommended_targets_prioritize_core_modules_and_stale_changes(self):
        state = dict(self.io.config, repo_dir=self.home)
        tip = fixtures.SHA_TIP
        old_sha = fixtures.SHA_BASE
        scope = publisher_plan.scope_digest(state)
        catalog_doc = {
            "format": "mtw-features-v1",
            "scope": scope,
            "repository": state["repository"],
            "branch": state["branch"],
            "head": tip,
            "categories": {
                "埋点遥测": [
                    {"id": "telemetry-sync", "name": "埋点", "priority": "P2", "commit": tip, "change": "c", "focus": "f"},
                ],
                "个人资料": [
                    {"id": "profile-bio", "name": "简介", "priority": "P1", "commit": tip, "change": "c", "focus": "f"},
                ],
                "核心主链路": [
                    {"id": "auth-login", "name": "登录鉴权", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                    {"id": "billing-checkout", "name": "计费结账", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                    {"id": "core-done", "name": "已覆盖核心", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                    {"id": "story-qa-only", "name": "长剧情", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                ],
            },
        }
        manifest_doc = {
            "format": "mtw-tests-manifest-v1",
            "scope": scope,
            "last_verified_sha": tip,
            "items": {
                "billing-checkout": {"status": "covered", "feature_commit": old_sha, "unit": ["t.py"], "last_passed_sha": old_sha},
                "core-done": {"status": "covered", "feature_commit": tip, "unit": ["t.py"], "last_passed_sha": tip},
                "story-qa-only": {"status": "qa_only", "feature_commit": tip, "reason": "subjective"},
            },
        }
        files = {
            ".mtw/features/index.json": catalog_doc,
            ".mtw/tests/manifest.json": manifest_doc,
        }
        summary = dict(tip=tip, status="valid", features=6, path=".mtw/features/index.json", delta="none")
        with patch.object(publisher_plan.catalog, "read_catalog_file", side_effect=lambda _r, _t, p: files[p]), \
                patch.object(publisher_plan, "ancestry", return_value=lambda _a, _b: True), \
                patch.object(publisher_plan, "git", return_value=tip), \
                patch.object(publisher_plan.catalog, "catalog_summary", return_value=summary), \
                patch.object(publisher_plan, "recent_green", return_value=False):
            details = publisher_plan.plan_details(state, "test", tip)
        self.assertEqual(details["action"], "run")
        recs = details["recommended_targets"]
        self.assertEqual(
            [(r["id"], r["priority"], r["status"]) for r in recs],
            [
                ("billing-checkout", "P0", "stale"),
                ("auth-login", "P0", "missing"),
                ("profile-bio", "P1", "missing"),
                ("telemetry-sync", "P2", "missing"),
            ],
        )


class VerificationRegression(unittest.TestCase):
    def test_both_stage2_targets_must_have_independent_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-2", ticket="800.n8.verify."+verify.VER_ID)
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
            io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            spec = home / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            merged, tip = verify.SHA_MERGED, verify.SHA_TIP
            io.gh_state["pr_view"]["910"] = dict(state="MERGED", baseRefName=verify.BRANCH,
                headRefOid=verify.SHA_COMMIT, mergeCommit=dict(oid=merged), isCrossRepository=False)
            io.git_state.update(fetch_head=tip, branch="")
            io.git_state["diff_names"][merged+".."+tip] = ["src/app.py"]
            self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip])
            for sha, tree in [(merged, verify.SHA_MERGED_TREE), (tip, verify.SHA_TREE)]:
                io.git_state.update(head=sha, tree=tree, head_tree=tree)
                self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "human")
                self.assertTrue(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "passed")
            self.assertEqual(len(list((home / "logs").glob("*/*.log"))), 2)

    def test_stage2_target2_failure_preserves_target1_receipt_but_invalidates_prior_target2_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-2", ticket="801.n8.verify."+verify.VER_ID)
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
            io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            spec = home / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            merged, tip = verify.SHA_MERGED, verify.SHA_TIP
            io.gh_state["pr_view"]["910"] = dict(state="MERGED", baseRefName=verify.BRANCH,
                headRefOid=verify.SHA_COMMIT, mergeCommit=dict(oid=merged), isCrossRepository=False)
            io.git_state.update(fetch_head=tip, branch="")
            io.git_state["diff_names"][merged+".."+tip] = ["src/app.py"]
            self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip])

            # Target 1 passes
            io.git_state.update(head=merged, tree=verify.SHA_MERGED_TREE, head_tree=verify.SHA_MERGED_TREE)
            self.assertTrue(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])

            # Target 2 fails transiently: finalize must still reject, but Target 1 receipt is preserved
            io.git_state.update(head=tip, tree=verify.SHA_TREE, head_tree=verify.SHA_TREE)
            io.cmd_results[("pytest",)] = 1
            failed = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")
            self.assertFalse(failed["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "human")

            # Retrying Target 2 directly succeeds without unexpected_stage2_target
            io.cmd_results[("pytest",)] = 0
            retried = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")
            self.assertTrue(retried["ok"])
            self.assertNotIn("unexpected_stage2_target", retried.get("reasons", []))

            # Re-running Target 2 after it passed and failing invalidates the old Target 2 pass
            io.cmd_results[("pytest",)] = 1
            self.assertFalse(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "human")

            # Changing checks.json invalidates Target 1's receipt and blocks jumping straight to Target 2
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest", "-q"]])))
            bad = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")
            self.assertFalse(bad["ok"])
            self.assertIn("unexpected_stage2_target", bad["reasons"])

            # Restoring checks.json and passing Target 2 again allows finalize to succeed
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            io.cmd_results[("pytest",)] = 0
            self.assertTrue(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "passed")

    def test_finalize_requires_current_green_receipt(self):
        for change in ("missing", "failed", "tampered", "config", "rerun", "ok"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                work = home / "work"
                work.mkdir()
                io = verify.FakeVerifyIO(work)
                fixture = verify.NativeVerifyTests()
                claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket="500.n5.verify."+verify.VER_ID)
                meta.pop("mtw_tested")
                meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
                io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
                verifier = fixture._make_verifier(io)
                verifier.runtime_home = home
                spec = home / "checks.json"
                spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
                self.assertEqual(verifier.preflight(auto_report=True)["outcome"], "ready")
                def run():
                    return verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"]
                if change == "failed":
                    io.cmd_results[("pytest",)] = 1
                    self.assertFalse(run())
                elif change != "missing":
                    self.assertTrue(run())
                if change == "tampered":
                    (home / "logs/01-check.log").write_text("changed")
                if change == "config":
                    spec.write_text("{}")
                if change == "rerun":
                    io.cmd_results[("pytest",)] = 1
                    self.assertFalse(run())
                result = verifier.finalize()
                self.assertEqual(result["outcome"], "tested" if change == "ok" else "human")
                self.assertEqual("mtw_tested" in meta, change == "ok")
