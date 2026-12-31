"""Technical handoff recovery tests. No live services or project credentials."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import test_project_rsi
import doki_story
from native_contract import scope_digest
import project_rsi as rsi
import project_rsi_cases as cases
import project_rsi_retest as retest
import qa_paths


class RepairClock(unittest.TestCase):
    def test_trigger_persists_fresh_clock_after_preparation(self):
        with tempfile.TemporaryDirectory() as root:
            now = datetime.now(timezone.utc)
            case = dict(at=int(now.timestamp()) - 122)
            def dispatch(*args):
                saved = json.loads((Path(root) / cases.JOURNAL).read_text())["cases"]["k"]
                self.assertGreaterEqual(saved["trigger_at"] - saved["at"], 122)
                self.assertEqual(args, ("autopilot", "trigger", "rule"))
            cases.trigger_analysis(Path(root), dict(cases={"k": case}), case, dispatch, "rule")

    def test_failed_start_cooldown_and_bounded_retry(self):
        now = datetime.now(timezone.utc)
        item = dict(id="i", identifier="X-1", created_at=now.isoformat(), status="in_progress",
                    metadata={}, labels=[dict(name=rsi.HUMAN)])
        report = dict(issues=[dict(issue="X-1", cause="manual")])
        old = dict(issue="i", at=int(now.timestamp()) - 1000, fingerprint="old", resumed=True)
        lost = dict(old, status="failed", fingerprint=cases.fingerprint(item), application="start_mismatch")
        data = dict(cases={"a": old, "b": old, "c": lost})
        self.assertIsNotNone(cases.choose([item], report, data, now))
        self.assertEqual(cases.budget_usage(data, now)["automatic"], 2)
        self.assertIsNone(cases.choose([item], report, data, now - timedelta(minutes=5)))
        data["cases"].update(d=lost, e=lost)
        self.assertIsNone(cases.choose([item], report, data, now))
        for change in (dict(report_rejected=True), dict(report={"action": "needs_human"}), dict(application="other")):
            self.assertFalse(cases.missed_start(dict(lost, **change)))

    def test_delayed_final_rollout_does_not_hide_reblocked_run(self):
        now = datetime.now(timezone.utc)
        case = dict(status="applied", issue="i", applied_at=now.isoformat(), packet=dict(runs=[]),
                    resume_intent=dict(at=(now-timedelta(minutes=10)).isoformat()))
        def api(*args):
            if args[1] == "get":
                return dict(id="i", status="in_progress", workspace_id="ws", project_id="p", labels=[dict(name=rsi.HUMAN)])
            return [dict(id="new", created_at=(now-timedelta(minutes=4)).isoformat(), status="completed")]
        cases.followup(None, dict(workspace="ws", project="p"), api, {"cases": {"one": case}}, now)
        self.assertEqual(case["outcome"]["status"], "reblocked")


class TechnicalHandoff(unittest.TestCase):
    def setUp(self):
        self.fx = fx = test_project_rsi.ProjectRSI()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.state.update(repository=qa_paths.DOKI[0], repo_dir=str(fx.home))
        scope = scope_digest(fx.state)
        fx.control["description"] = test_project_rsi.control_description(scope)
        fx.control["metadata"]["mtw_native_scope"] = scope
        self.scope = scope
        self.configure("rule-review")
        root = fx.home / "releases" / ("b"*24)
        (root / "scripts").mkdir(parents=True)
        (fx.home / retest.BINDING).write_text(json.dumps(dict(release=root.name, scope=scope)))
        fx.agent["instructions"] += "\n" + qa_paths.RETEST_MARKER
        original = fx.api
        def api(*args):
            if args[:3] == ("issue", "comment", "list"):
                return []
            if args == ("agent", "get", "dispatch"):
                return dict(fx.agent, id="dispatch")
            return original(*args)
        fx.api = api
        self.enterContext(patch.object(retest, "_release_files", return_value={}))
        self.enterContext(patch.object(retest, "_version", return_value=root.name))
        self.enterContext(patch.object(retest.isolated_qa, "HERE", root / "scripts"))
        self.versions = self.enterContext(patch.object(retest.isolated_qa, "versions",
                                                      return_value=dict(mode="local", deployed_sha="a"*40)))

    def configure(self, case):
        fx = self.fx
        (fid, pid, profile), (_, result, suite, symptoms) = next(
            (k, v) for k, v in retest._PATHS.items() if v[0] == case)
        req = ["free_story"] if case == "story-reconcile" else []
        marker = qa_paths.marker(dict(id=pid, profile=profile, requires=req)) if pid else ""
        fx.issue["description"] = (f"MTW_QA_SESSION {self.scope} session\n{marker}\n- 功能 ID：`{fid}`\n"
                                   "**实测路径**：test\n## 通过条件\nqa_mode=standard")
        claim = dict(role="qa", state="assigned", qa_paths=1, control_issue="ctrl", agent="qa",
                     ticket=fx.ticket, run_id="run", isolated_case=suite)
        fx.issue["metadata"] = dict(mtw_native_scope=self.scope, mtw_ticket=fx.ticket, mtw_consumed=fx.ticket,
                                    mtw_native_claim=json.dumps(claim), mtw_result=fx.ticket + ":" + result,
                                    mtw_qa_retry=json.dumps(dict(reason="wait_fixture")))
        if case == "private-playtest":
            prev = "1.prior.qa.qa"
            fx.issue["metadata"].update(
                mtw_submit_comment=fx.ticket+":wait_fixture",
                mtw_human_recovery=json.dumps(dict(ticket=fx.ticket, reason="qa_exhausted_wait_fixture")),
                mtw_native_claim=json.dumps(dict(claim,previous_ticket=prev,prior_run_ids=["prior"])),
                mtw_qa_retry=json.dumps(dict(ticket=prev,reason="wait_fixture",count=1,retry_at=20,release="a"*24)))
        fx.run.update(status="completed", result={"output": "T-1 " + " ".join(symptoms)})

    def test_classification_requires_exact_path_claim_and_terminal_source(self):
        fx = self.fx
        for case, *_ in retest._PATHS.values():
            self.configure(case)
            self.assertEqual(retest.classify(fx.state, fx.issue, fx.run), case)
            self.assertIsNone(retest.classify(fx.state, fx.issue, dict(fx.run, status="failed")))
            self.assertIsNone(retest.classify(fx.state, fx.issue, dict(fx.run, result={})))
            for key in ("mtw_human_action", "mtw_qa_action", "mtw_delivery", "mtw_candidate", "mtw_qa_repair"):
                with patch.dict(fx.issue["metadata"], {key: "protected"}):
                    self.assertIsNone(retest.classify(fx.state, fx.issue, fx.run))

    def test_requeue_original_lane_once_no_completion(self):
        fx = self.fx
        fx.scan(False)
        self.assertFalse(fx.writes)
        result = fx.scan()
        self.assertEqual(result["fixed_qa"]["status"], "requeued", result)
        self.assertEqual([w[1] for w in fx.writes], ["status", "assign", "label"])
        self.assertEqual(fx.issue["metadata"]["mtw_consumed"], fx.ticket)
        self.assertFalse(fx.scan()["actions"])

    def test_private_playtest_continues_only_after_new_proof_and_never_accepts(self):
        self.configure("private-playtest")
        fx = self.fx
        m = fx.issue["metadata"]
        before = dict(m)
        for change in (dict(mtw_submit_comment="old"),dict(mtw_qa_resume="prior"),dict(mtw_human_recovery="{}"),
                       dict(mtw_native_claim=json.dumps(dict(json.loads(m["mtw_native_claim"]),
                                                            supplemental_case="private-playtest")))):
            with patch.dict(m,change):
                self.assertIsNone(retest.classify(fx.state,fx.issue,fx.run))
        with patch.object(retest, "verified_fixture_upgrade", return_value=fx.agent), \
                patch.object(retest,"prerequisite",return_value=11):
            result = fx.scan()
        self.assertEqual(result["fixed_qa"]["status"],"requeued")
        self.assertEqual(fx.issue["metadata"],before)
        self.assertEqual(fx.issue["status"],"todo")
        self.assertIsNone(fx.issue["assignee_id"])
        self.assertEqual([w[1] for w in fx.writes],["status","assign","label"])
        self.assertFalse(fx.scan()["actions"])

    def test_private_playtest_does_not_requeue_broken_or_live_test_evidence(self):
        self.configure("private-playtest")
        qa = retest.isolated_qa
        good = dict(supplemental_only=True,browser_verified=False,playtest_proof={"scope":True},
                    pytest=len(qa.PRIVATE_PLAYTEST_CASES),network="denied",subprocess="denied",sqlite="sandbox_only")
        with patch.object(qa,"extract"),patch.object(qa,"prepare_matrix_python"),patch.object(qa,"run_backend") as run:
            for field,value in (("pytest",1),("network","allowed"),("subprocess","other"),("browser_verified",True),
                                ("playtest_proof",None),("sqlite","shared")):
                run.return_value = {**good,field:value}
                with self.assertRaises(ValueError):
                    retest.prerequisite(self.fx.home,"private-playtest","a"*40)
            run.return_value=good
            self.assertEqual(retest.prerequisite(self.fx.home,"private-playtest","a"*40),len(qa.PRIVATE_PLAYTEST_CASES))
        with patch.object(retest,"verified_fixture_upgrade",side_effect=ValueError("not deployed")):
            self.assertFalse(self.fx.scan()["actions"])
        self.assertFalse(self.fx.writes)

    def test_member_fixture_recovery_binds_old_ticket_upgrade_receipt_and_live_role(self):
        from hashlib import sha256
        import member_sync
        self.configure("private-playtest")
        f=self.fx
        f.agent.update(owner_id="member",name="QA member")
        f.agent["instructions"] += "\n" + qa_paths.PRIVATE_PLAYTEST_MARKER
        peer=dict(role="qa",owner="member",runtime=f.agent["runtime_id"],name=f.agent["name"])
        binding=dict(release="b"*24,member_sync={"qa":peer})
        old = f.home/"releases"/("a"*24)/"scripts"
        old.mkdir(parents=True)
        (old/"qa_paths.py").write_text("# older release")
        self.enterContext(patch.object(retest,"_version",return_value="a"*24))
        self.enterContext(patch.object(retest,"recovery_worker",return_value=True))
        self.enterContext(patch.object(member_sync,"attachments",return_value={"skill"}))
        key="2"*32
        status=cases.case_dir(f.home,key)/"patch-receipt.json"
        status.parent.mkdir(parents=True)
        receipt=dict(status="deployed",pending=[],git_commit="d"*40,release="e"*24,verified_release="e"*24)
        cases.save(status,receipt)
        prior=json.loads(f.issue["metadata"]["mtw_qa_retry"])
        facts=dict(mtw_qa_retry=prior,mtw_result=prior["ticket"]+":wait_fixture",
                   mtw_native_claim=dict(ticket=prior["ticket"],agent="qa",role="qa",run_id="prior"))
        case=dict(issue="i",status="applied",application="deployed",applied_at=f.at(-10),report=dict(action="patch"),
                  verified_release="e"*24,push=dict(status="ci_passed",pushed="d"*40),
                  push_files=dict.fromkeys(["scripts/qa_paths.py","scripts/isolated_qa.py","scripts/native_dispatch.py"]),
                  packet=dict(facts=facts,description_digest=cases.digest(f.issue["description"])))
        data=dict(scope=self.scope,cases={key:case})
        cases.save(f.home/cases.JOURNAL,data)
        member=f.home/"member-sync"/(sha256(b"qa").hexdigest()+".json")
        member.parent.mkdir()
        peer_receipt=dict(binding=peer,instructions=member_sync.digest(f.agent["instructions"]),release="b"*24,skill="skill")
        cases.save(member,peer_receipt)
        def verify():
            return retest.verified_fixture_upgrade(f.home,f.state,f.issue,f.run,rsi.pool(f.state)["qa"],binding,f.api)
        self.assertEqual(verify()["id"],"qa")
        for change in (dict(status="pending"), dict(pending=["qa"]),dict(git_commit="e"*40)):
            cases.save(status,{**receipt,**change})
            with self.assertRaises(ValueError):
                verify()
        cases.save(status,receipt)
        with patch.dict(f.issue,description="different"),self.assertRaises(ValueError):
            verify()
        with patch.dict(f.run,runtime_id="changed"),self.assertRaises(ValueError):
            verify()
        with patch.dict(f.run,created_at=f.at(-2)),self.assertRaises(ValueError):
            verify()
        for change in (dict(release="old"),dict(skill="other"),dict(binding={}),dict(instructions="changed")):
            cases.save(member,{**peer_receipt,**change})
            with self.assertRaises(ValueError):
                verify()
        self.assertFalse(f.writes)

    def test_drift_only_shortens_cooldown_for_a_new_build_after_valid_tests(self):
        previous = dict(status="unverified", at=10, tests=2, sha="a"*40)
        updated = dict(deployed_sha="b"*40)
        self.assertTrue(retest.retry_after_drift(previous, updated, 310))
        self.assertFalse(retest.retry_after_drift(previous, updated, 309))
        self.assertFalse(retest.retry_after_drift(previous, dict(deployed_sha="a"*40), 310))
        self.assertFalse(retest.retry_after_drift(dict(previous, tests=None), updated, 310))
        self.assertFalse(retest.retry_after_drift(dict(previous, status="requeued"), updated, 310))

    def test_lost_dispatch_window_rechecks_after_short_delay_and_yields_to_untouched_tickets(self):
        old = dict(status="unverified", at=10, tests=2, sha="a"*40, phase="handoff")
        self.assertTrue(retest.retry_after_drift(old, dict(deployed_sha=old["sha"]), 310))
        attempts = {"i": old}
        self.assertLess(rsi.retest_order(dict(self.fx.issue, id="new"), attempts),
                        rsi.retest_order(self.fx.issue, attempts))

    def test_interrupted_retest_only_finishes_outstanding_writes(self):
        fx = self.fx
        with patch.object(retest, "reopen", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                fx.scan()
        fx.issue.update(status="todo", assignee_id=None, revision=3)
        result = fx.scan()
        self.assertEqual(result["fixed_qa"]["status"], "requeued")
        self.assertEqual([w[1] for w in fx.writes], ["label"])

    def test_candidate_base_allows_unrelated_dev_changes_only(self):
        import doki_candidate
        info = dict(repo="repo", sha="a"*40)
        with patch.object(doki_candidate, "git", side_effect=[info["sha"], "", info["sha"], "media.ts"]):
            doki_candidate.check_tip(info, "b"*40, ["media.ts"])
            with self.assertRaises(ValueError):
                doki_candidate.check_tip(info, "c"*40, ["media.ts"])

    def test_late_decision_or_deployment_change_keeps_label(self):
        self.configure("offered-quests")
        fx = self.fx
        def change(*args):
            fx.issue["metadata"]["mtw_human_action"] = "decision"
            return 2
        with patch.object(retest, "save_probe", side_effect=change):
            result = fx.scan()
        self.assertEqual(result["fixed_qa"]["status"], "unverified")
        self.assertFalse(fx.writes)

    def test_new_candidate_transport_does_not_loop_or_switch_trees(self):
        item = self.fx.issue
        tree = "b" * 40
        item["metadata"].update(mtw_candidate=":".join(["1.n.dev.worker", "a"*40, "a"*40, "-", "-", tree]),
                                mtw_native_claim=json.dumps(dict(role="verify", stage="mtw:verify:stage-1", run_id="new")))
        previous = dict(case="candidate-media", status="requeued", tree=tree, run="old")
        self.assertTrue(retest.changed_transport(previous, item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-direct"), item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-play"), item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-editor"), item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-opening"), item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-toolbar"), item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-navigation"), item))
        self.assertTrue(retest.changed_transport(dict(previous, case="candidate-editor-load"), item))
        for change in (dict(run="new"), dict(tree="c"*40), dict(case="candidate-journal-guard"), dict(status="verified")):
            self.assertFalse(retest.changed_transport(dict(previous, **change), item))

    def test_journal_guard_needs_the_exact_failed_browser_run_and_clean_media(self):
        fx = self.fx
        tree = "b"*40
        fx.issue.update(status="blocked", description="CORS 390×844 1440×900")
        fx.issue["labels"][0]["name"] = "mtw:type:bug"
        fx.issue["labels"].append(dict(name="mtw:verify:stage-1"))
        fx.issue["metadata"].update(
            mtw_candidate=":".join(["1.n.dev.worker", "a"*40, "a"*40, "-", "-", tree]),
            mtw_native_claim=json.dumps(dict(role="verify", state="assigned", stage="mtw:verify:stage-1",
                                            ticket=fx.ticket, agent="qa", run_id="run")))
        layout = dict(playingVideoCount=1, failedImageCount=0, proxyDecodedImageCount=2)
        media = dict(images=12, videos=2, tree=tree, cors=0, failed=0)
        proof = dict(ok=False, failedStage="returnToEditor", pageErrorCount=0,
                     error=dict(message="Candidate return failed: editor-activation"), portrait=layout,
                     desktop=dict(layout, servicePauseVisible=True, inertCount=1),
                     failurePageState=dict(servicePauseVisible=True), checkBeforeReturn=media)
        row = dict(type="tool_result", tool="run_command", task_id="run", issue_id="i", output_truncated=False)
        def classify(data=proof, **change):
            def messages(*args):
                self.assertEqual(args, ("issue", "run-messages", "run"))
                output = "=== [3/4] CANDIDATE QA ===\n" + json.dumps(data) + "\n=== [4/4] CLEANUP ==="
                return [dict(row, output=output, **change)]
            return retest.classify(fx.state, fx.issue, fx.run, pause_api=messages)
        self.assertEqual(classify(), "candidate-journal-guard")
        for change in (dict(issue_id="other"), dict(task_id="older"), dict(output_truncated=True), dict(type="text")):
            self.assertIsNone(classify(**change))
        for bad in (dict(proof, ok=True), dict(proof, desktop=layout), dict(proof, checkBeforeReturn=None),
                    dict(proof, checkBeforeReturn=dict(media, tree="d"*40)), dict(proof, pageErrorCount=1),
                    dict(proof, checkBeforeReturn=dict(media, cors=1))):
            self.assertIsNone(classify(bad))
        with patch.dict(fx.issue["metadata"], mtw_human_action="decision"):
            self.assertIsNone(classify())

    def test_verify_runtime_switch_is_confined_to_the_same_signed_worker_and_machine(self):
        state = dict(workspace="ws", owner="owner")
        worker = dict(id="v", runtime_id="now", role="verify")
        binding = dict(daemon="machine", workers={"verify": [dict(worker)]})
        run = dict(status="completed", agent_id="v", workspace_id="ws", completed_at="done", runtime_id="old")
        old = dict(id="old", daemon_id="machine", workspace_id="ws", owner_id="owner",
                   runtime_mode="local", status="offline")
        current = dict(old, id="now", status="online")
        def allowed(rows, who=worker, source=run, case="candidate-editor-load", grant=binding):
            def api(*args):
                self.assertEqual(args, ("runtime", "list"))
                return rows
            return retest.same_verify_installation(state, grant, api, who, source, case)
        self.assertTrue(allowed([old, current]))
        for row in (dict(old, daemon_id="elsewhere"), dict(old, owner_id="other"),
                    dict(old, workspace_id="another"), dict(old, runtime_mode="remote")):
            self.assertFalse(allowed([row, current]))
        for rows in ([current], [old, old], [old, current, current], [old, dict(current, status="offline")],
                     [old, dict(current, daemon_id="other")]):
            self.assertFalse(allowed(rows))
        for change in (dict(who=dict(worker, id="other")), dict(who=dict(worker, role="qa")),
                       dict(source=dict(run, status="failed")), dict(source=dict(run, agent_id="other")),
                       dict(source=dict(run, runtime_id="")), dict(grant=dict(binding, workers={})),
                       dict(case="story-reconcile")):
            self.assertFalse(allowed([old, current], **change))

    def test_slow_editor_requires_a_new_ticket_after_confirmed_navigation_and_a_new_release(self):
        fx = self.fx
        tree = "b"*40
        old = int(fx.now.timestamp()) - 3600
        fx.issue.update(status="in_review", description="CORS 390×844 1440×900")
        fx.issue["labels"][0]["name"] = "mtw:type:bug"
        fx.issue["labels"].append(dict(name="mtw:verify:stage-1"))
        fx.issue["metadata"].update(
            mtw_candidate=":".join(["1.n.dev.worker", "a"*40, "a"*40, "-", "-", tree]),
            mtw_native_claim=json.dumps(dict(role="verify", state="assigned", stage="mtw:verify:stage-1",
                                            ticket=fx.ticket, agent="qa", run_id="run")))
        summary = "T-1 的双布局素材复验通过。素材加载失败和 CORS 错误均为 0。新版脚本仍在返回原稿编辑器的导航阶段失败。"
        fx.run.update(created_at=(fx.now-timedelta(minutes=15)).isoformat(), result={"output": summary})
        prior = dict(issue="T-1", case="candidate-navigation", run="old", status="requeued",
                     release="a"*24, tree=tree, at=old)
        event = dict(status="confirmed", at=old, case="candidate-navigation", run="old", tree=tree)
        worker = dict(id="qa", runtime_id="rt", role="verify")
        plan = dict(target="i", run="run", lane="verify", stage="mtw:verify:stage-1")
        self.enterContext(patch.object(retest.general_control, "unblock_plan", return_value=plan))
        self.enterContext(patch("doki_candidate.candidate", return_value={"tree": tree}))
        reopen = self.enterContext(patch.object(retest, "reopen"))

        def attempt(log):
            report = dict(actions=[])
            retest.recover_technical(fx.home, fx.state, fx.api, fx.issue, worker, [fx.run], log, report, {},
                                     fx.now, scheduled=True, fresh_control=lambda: {})
            return report["actions"]

        def history(entry=event, **updates):
            return dict(events={"retest/i": entry} if entry else {}, fixed_qa={"i": dict(prior, **updates)})

        self.assertEqual(retest.classify(fx.state, fx.issue, fx.run), "candidate-editor-load")
        for wrong in (None, dict(event, run="other"), dict(event, status="pending"), dict(event, tree="d"*40)):
            self.assertFalse(attempt(history(wrong)))
        for changes in (dict(release="b"*24), dict(tree="e"*40), dict(run="run"), dict(case="candidate-toolbar")):
            self.assertFalse(attempt(history(**changes)))
        with patch.dict(fx.run["result"], output=summary.replace("错误均为 0", "错误均为 1")):
            self.assertFalse(attempt(history()))
        with patch.dict(fx.issue["metadata"], mtw_human_action="decision"):
            self.assertFalse(attempt(history()))
        reopen.assert_not_called()
        log = history()
        self.assertEqual(attempt(log)[0]["reason"], "candidate-editor-load")
        self.assertFalse(attempt(log))
        reopen.assert_called_once()

    def test_previous_step_event_does_not_starve_a_retry_after_merge_hold(self):
        fx = self.fx
        tree = "b" * 40
        old = int(fx.now.timestamp()) - 3600
        fx.issue.update(status="in_review", description="CORS 390×844 1440×900")
        fx.issue["labels"][0]["name"] = "mtw:type:bug"
        fx.issue["labels"].append(dict(name="mtw:verify:stage-1"))
        fx.issue["metadata"].update(
            mtw_candidate=":".join(["1.n.dev.worker", "a"*40, "a"*40, "-", "-", tree]),
            mtw_native_claim=json.dumps(dict(role="verify", state="assigned", stage="mtw:verify:stage-1",
                                            ticket=fx.ticket, agent="qa", run_id="run")))
        fx.run.update(result={"output": "T-1 新版返回编辑器入口仍超时，素材加载失败和 CORS 错误均为 0"})
        prior = dict(issue="T-1", case="candidate-editor", run="old", status="requeued",
                     release="a"*24, tree=tree, at=old)
        event = dict(status="confirmed", at=old)
        log = dict(events={"retest/i": event}, fixed_qa={"i": prior},
                   history=[dict(at=old, actions=[dict(kind="reopen", issue="T-1", reason="candidate-editor")])])
        worker = dict(id="qa", runtime_id="rt", role="verify")
        plan = dict(target="i", run="run", lane="verify", stage="mtw:verify:stage-1")
        self.enterContext(patch.object(retest.general_control, "unblock_plan", return_value=plan))
        self.enterContext(patch("doki_candidate.candidate", return_value={"tree": tree}))
        reopen = self.enterContext(patch.object(retest, "reopen"))

        def attempt(seconds, control):
            report = dict(actions=[])
            retest.recover_technical(fx.home, fx.state, fx.api, fx.issue, worker, [fx.run], log, report, {},
                                     fx.now + timedelta(seconds=seconds), scheduled=True, fresh_control=control)
            return report

        calls = iter([{}, None])
        def interrupted():
            if next(calls) is None:
                raise ValueError("merge in flight")
            return {}

        self.assertEqual(attempt(0, interrupted)["fixed_qa"]["status"], "unverified")
        self.assertEqual(log["events"]["retest/i"], event)
        proof = log["fixed_qa"]["i"]
        self.assertEqual(proof["phase"], "handoff")
        for bad_event in (dict(event, status="pending"), dict(event, at=proof["at"]),
                          dict(event, case="candidate-opening", run="old", tree=tree),
                          dict(event, case="candidate-editor", run="run", tree=tree),
                          dict(event, case="candidate-editor", run="old", tree="e"*40)):
            self.assertFalse(retest.previous_step_confirmed(log, bad_event, proof, fx.issue, fx.run, proof["case"]))
        self.assertFalse(retest.previous_step_confirmed({}, event, proof, fx.issue, fx.run, proof["case"]))
        self.assertTrue(retest.previous_step_confirmed({}, dict(event, case="candidate-editor", run="old", tree=tree),
                                                       proof, fx.issue, fx.run, proof["case"]))
        self.assertFalse(attempt(299, lambda: {})["actions"])
        with patch.dict(fx.issue["metadata"], mtw_human_action="decision"):
            self.assertFalse(attempt(300, lambda: {})["actions"])
        reopen.assert_not_called()
        self.assertEqual(attempt(301, lambda: {})["fixed_qa"]["status"], "requeued")
        self.assertEqual(log["events"]["retest/i"]["case"], "candidate-opening")
        self.assertFalse(attempt(2000, lambda: {})["actions"])
        reopen.assert_called_once()

    def test_other_ticket_backoff_allows_queue_only_and_is_never_modified(self):
        worker = dict(id="qa", runtime_id="runtime")
        backoff = dict(reason="infrastructure_retry", issue="other", runtime_id="runtime", run_id="r", until=60)
        def allowed(**change):
            meta = {"mtw_cooldown.qa": json.dumps(dict(backoff, **change))}
            before = dict(meta)
            ok = retest.queue_allowed(meta, worker, "i", 30)
            self.assertEqual(meta, before)
            return ok
        self.assertTrue(allowed())
        self.assertFalse(allowed(issue="i"))
        self.assertFalse(allowed(reason="quota"))
        self.assertFalse(allowed(runtime_id="different"))
        self.assertFalse(allowed(run_id=None))
        self.assertFalse(retest.queue_allowed({retest.BOT_PAUSE_PREFIX + "qa": "1"}, worker, "i", 30))

    def test_verify_preserves_stage(self):
        fx = self.fx
        fx.issue.update(status="blocked")
        plan = dict(target="i", label="human", owner="lead", revision=1, status="blocked",
                    resume_status="in_review", stage="mtw:verify:stage-1")
        def probe():
            return dict(plan, owner=fx.issue["assignee_id"], status=fx.issue["status"], revision=fx.issue["revision"])
        rsi.reopen(fx.state, fx.api, plan, probe)
        self.assertEqual([w[1] for w in fx.writes], ["status", "assign", "label"])
        self.assertEqual(fx.issue["status"], "in_review")

    def test_ambiguous_or_charged_story_never_renews(self):
        available = dict(status="available")
        pack = "creator_playtest_" + "a"*32
        check = doki_story.reconcile_story
        self.assertEqual(check(available, [], [], False)["status"], "clear")
        for drafts, charges, busy in (([], [(1,"settled")], False), ([], [], True), ([pack], [], False),
                                      ([], [(0,"reserved")], False), ([], [(0,"settled")], False)):
            self.assertEqual(check(available, drafts, charges, busy)["status"], "pending")
        state = dict(status="used", packId=pack)
        self.assertEqual(check(state, [pack], [(0, "settled")], False), dict(status="resume", packId=pack))
        self.assertEqual(check(state, [pack, pack], [], False)["status"], "pending")
