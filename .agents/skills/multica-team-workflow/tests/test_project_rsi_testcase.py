"""Offline contracts for returning a failed stage-one testcase to the original queue."""
import copy
import json
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import test_project_rsi
import project_rsi as rsi
import project_rsi_cases as cases
import project_rsi_setup as setup
import project_rsi_testcase as tc
import rsi_queue
from native_dispatch import _todo_role
from resources import save


class TestcaseReturn(unittest.TestCase):
    def setUp(self):
        fx = self.fx = test_project_rsi.ProjectRSI()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        fx.state["embedded"].update(issue_origin_agent_ids=["issuer"], qa_origin_agent_ids=[])
        for role in ("review", "testcase", "verify"):
            fx.state["embedded"]["pools"][role] = [dict(id=role, runtime_id="rt")]
        fx.state.update(test_git_authorization=dict(publish="allow"), repo_dir=str(fx.home))
        self.key = "d" * 32
        self.base = "a" * 40
        self.tree = "b" * 40
        self.name = "frontend/tests/e2e/mobile.spec.ts"
        candidate = ":".join(["1.a.testcase.testcase", self.base, self.base, "-", "-", self.tree])
        reviewed = "2.b.review.review:" + candidate
        self.ticket = "3.c.verify.verify"
        self.failure = "Playwright 11/12，手机等待桌面控件超时"
        self.proof = dict(path=self.name, line=2, code="await open(page)", failure=self.failure)
        self.report = dict(action="testcase_rework", diagnosis="手机测试选择器使用了桌面定位", resolution="切换为正确的手机控件并复验两个端",
                           evidence=["原验收运行中的唯一失败"], rework=self.proof)
        self.claim = dict(ticket=self.ticket, role="verify", agent="verify", state="assigned",
                          stage=tc.STAGE, input=reviewed, run_id="run")
        self.names = ["mtw:type:testcase", "mtw:source:issuebot", "mtw:attempt:1", tc.STAGE, rsi.HUMAN]
        fx.issue.update(status="blocked", creator_id="issuer", description="补充测试",
                        labels=[dict(name=n, id=n + "-id") for n in self.names],
                        metadata=dict(mtw_native_scope=fx.scope, mtw_ticket=self.ticket, mtw_consumed=self.ticket,
                                      mtw_result=self.ticket + ":human", mtw_native_claim=json.dumps(self.claim),
                                      mtw_candidate=candidate, mtw_reviewed=reviewed, mtw_review_input=reviewed,
                                      mtw_candidate_files=json.dumps(dict(candidate=candidate, files=[self.name])),
                                      mtw_issue_workspace=json.dumps(dict(state="ready", base_sha=self.base, branch="test"))))
        fx.run.update(status="completed", agent_id="verify", result=dict(output=self.failure))
        self.comments, self.prs = [], []
        self.case = dict(issue="i", packet=cases.packet(fx.state, fx.issue, self.api), status="submitted",
                         fingerprint=cases.fingerprint(fx.issue), report=cases.validate_report(self.report))
        self.data = dict(scope=fx.scope, cases={self.key: self.case})
        save(fx.home / cases.JOURNAL, self.data)
        self.pass_report = dict(actions=[])
        self.real_check = tc.check_tree
        self.check = self.enterContext(patch.object(tc, "check_tree"))
        self.after = lambda args: None

    def api(self, *args):
        fx = self.fx
        if args[:3] == ("issue", "metadata", "delete"):
            self.assertEqual(args[5], rsi_queue.PENDING)
            fx.writes.append(args)
            del fx.issue["metadata"][args[5]]
            fx.issue["revision"] += 1
            return
        if args[:3] == ("issue", "comment", "list"):
            return self.comments
        if args[:2] == ("issue", "pull-requests"):
            return dict(pull_requests=self.prs)
        if args == ("label", "list"):
            return [dict(name="mtw:attempt:2", id="second")]
        if args[:2] == ("issue", "label"):
            fx.writes.append(args)
            if args[2] == "add":
                fx.issue["labels"].append(dict(name="mtw:attempt:2", id=args[-1]))
            else:
                fx.issue["labels"] = [l for l in fx.issue["labels"] if l["id"] != args[-1]]
            fx.issue["revision"] += 1
            self.after(args)
            return
        if args[:3] == ("issue", "comment", "add"):
            fx.writes.append(args)
            return {"id": "msg"}
        return fx.api(*args)

    def apply(self):
        fx = self.fx
        cases.apply_report(fx.home, fx.state, {}, self.api, self.key, self.case, self.pass_report,
                           fx.now, lambda: None)

    def test_handoff_spends_reject_and_keeps_original_review_evidence(self):
        fx = self.fx
        before = copy.deepcopy(fx.issue["metadata"])
        self.assertEqual(self.case["packet"]["runs"][0]["verify_summary"], self.failure)
        self.apply()
        self.assertEqual(self.case["application"], "testcase_requeued")
        self.assertEqual(self.case["resume_intent"]["original_run"], "run")
        self.assertTrue(self.case["resumed"])
        self.assertEqual(fx.issue["metadata"], before)
        self.assertFalse(fx.issue["assignee_id"])
        self.assertEqual(_todo_role(fx.issue["status"], rsi.labels(fx.issue)), "testcase")
        self.assertEqual(rsi.labels(fx.issue), {"mtw:type:testcase", "mtw:source:issuebot", "mtw:attempt:2"})
        self.assertEqual([a[1] for a in fx.writes], ["status", "assign", "label", "label", "label", "label", "comment"])
        self.assertEqual([a[-1] for a in fx.writes[2:6]], ["second", "mtw:attempt:1-id", tc.STAGE+"-id", rsi.HUMAN+"-id"])
        self.assertEqual(self.check.call_count, 2)
        self.assertEqual(len(self.pass_report["actions"]), 1)
        self.assertEqual(self.case["comment"], "msg")

    def test_pending_testcase_returns_without_human_handoff_or_comment(self):
        fx = self.fx
        fx.issue.update(status="in_review", assignee_id=None, assignee_type=None)
        fx.issue["labels"] = [lab for lab in fx.issue["labels"] if lab["name"] != rsi.HUMAN]
        before = dict(fx.issue["metadata"])
        fx.issue["metadata"][rsi_queue.PENDING] = json.dumps(dict(
            issue="i", scope=fx.scope, ticket=self.ticket, owner="verify", run="run", consume=True,
            reason="worker_reported_human:verify", id="c" * 32))
        def unavailable(*args):
            if args[:2] == ("issue", "usage"):
                raise RuntimeError("no metering")
            return self.api(*args)
        packet = cases.packet(fx.state, fx.issue, unavailable)
        self.assertEqual(packet["runs"][0]["verify_summary"], self.failure)
        self.assertTrue(packet["usage"]["unavailable"])
        self.case.update(packet=packet, fingerprint=cases.fingerprint(fx.issue))
        save(fx.home / cases.JOURNAL, self.data)
        self.apply()
        self.assertEqual(self.case["application"], "testcase_requeued")
        self.assertEqual(fx.issue["metadata"], before)
        self.assertEqual(rsi.labels(fx.issue), {"mtw:type:testcase", "mtw:source:issuebot", "mtw:attempt:2"})
        self.assertEqual([a[1] for a in fx.writes], ["status", "label", "label", "label", "metadata"])
        self.assertEqual(self.check.call_count, 2)

    def test_report_needs_test_location_and_literal_failure(self):
        for bad in (None, {}, dict(self.proof, code=""), dict(self.proof, path=tc.TEST_MANIFEST_PATH),
                    dict(self.proof, line=True), dict(self.proof, failure="Playwright 12/12 通过")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cases.validate_report(dict(self.report, rework=bad))
        with self.assertRaises(ValueError):
            cases.validate_report(dict(self.report, action="needs_human"))

    def test_protected_work_never_returns(self):
        fx = self.fx
        for key in tc.PROTECTED | {"mtw_reviewed", "mtw_review_input", "mtw_result", "mtw_consumed"}:
            with self.subTest(key=key), patch.dict(fx.issue["metadata"], {key: "changed"}):
                with self.assertRaises(ValueError):
                    tc.handoff(fx.state, {}, self.api, fx.issue, self.case, fx.now, lambda: None, lambda: None)
        for data, changes in [(fx.run, dict(status="running")), (fx.run, dict(result={"output": "other"})),
                              (fx.run, dict(result={"output": self.failure + " 需要授权"})),
                              (fx.issue, dict(assignee_id="other")), (fx.issue, dict(blocked_count=1)),
                              (fx.issue, dict(revision=2)), (fx.state, dict(operator_hold=True))]:
            with self.subTest(changes=changes), patch.dict(data, changes), self.assertRaises(ValueError):
                tc.handoff(fx.state, {}, self.api, fx.issue, self.case, fx.now, lambda: None, lambda: None)
        self.prs.append({"number": 1})
        with self.assertRaises(ValueError):
            self.apply()
        self.assertFalse(fx.writes)

    def test_stop_before_removing_human_if_member_steps_in(self):
        self.after = lambda args: self.comments.append(dict(author_type="member")) if args[-1] == tc.STAGE+"-id" else None
        with self.assertRaisesRegex(ValueError, "人工接手"):
            self.apply()
        self.assertIn(rsi.HUMAN, rsi.labels(self.fx.issue))
        self.assertTrue(cases.journal(self.fx.home, self.fx.state)["cases"][self.key]["resume_intent"])
        self.assertFalse(self.case.get("resumed"))

    def test_tree_drift_keeps_guard(self):
        self.check.side_effect = [None, ValueError("tree drift")]
        with self.assertRaisesRegex(ValueError, "tree drift"):
            self.apply()
        self.assertIn(rsi.HUMAN, rsi.labels(self.fx.issue))

    def test_machine_recheck_of_test_file_line_and_path_whitelist(self):
        fx = self.fx
        cand = tc.candidate(fx.state, fx.issue)
        common = str(fx.home)
        def git(_, *args):
            return {"rev-parse": common, "branch": "test", "diff": "", "ls-files": "",
                    "cat-file": "tree" if args[1] == "-t" else "100"}[args[0]]
        with patch.object(tc, "validate_record", return_value=fx.home), patch.object(tc, "git", git), \
                patch.object(tc, "repository_id", return_value=fx.state["repository"]), \
                patch.object(tc, "publication_paths", return_value=[self.name]) as paths, \
                patch.object(tc.subprocess, "check_output", return_value=b"\n await open(page)\n"):
            self.real_check(fx.state, dict(daemon="d"), fx.issue, cand, self.proof)
            with self.assertRaises(ValueError):
                self.real_check(fx.state, dict(daemon="d"), fx.issue, cand, dict(self.proof, line=1))
            paths.return_value = [self.name, "app.py"]
            with self.assertRaises(ValueError):
                self.real_check(fx.state, dict(daemon="d"), fx.issue, cand, self.proof)

    def test_pause_dedup_and_budget(self):
        fx = self.fx
        self.pass_report["hold"] = "暂停"
        self.apply()
        self.assertEqual(self.case["status"], "waiting")
        self.pass_report["hold"] = None
        self.data["cases"]["e"*32] = dict(issue="i", resume_intent=dict(tree=self.tree))
        save(fx.home / cases.JOURNAL, self.data)
        with self.assertRaisesRegex(ValueError, "同一候选"):
            self.apply()
        fx.issue["labels"][2]["name"] = "mtw:attempt:2"
        self.case["fingerprint"] = cases.fingerprint(fx.issue)
        with self.assertRaisesRegex(ValueError, "上限"):
            tc.handoff(fx.state, {}, self.api, fx.issue, self.case, fx.now, lambda: None, lambda: None)
        self.assertFalse(fx.writes)

    def test_prior_model_decision_requires_focused_review(self):
        fx = self.fx
        self.data["cases"]["e"*32] = dict(issue="i", fingerprint=self.case["fingerprint"],
                                          report=dict(action="needs_human"))
        save(fx.home / cases.JOURNAL, self.data)
        with self.assertRaisesRegex(ValueError, "已有待确认"):
            self.apply()
        self.assertFalse(fx.writes)
        self.data["focus"] = dict(case=self.key, issue="i", until=fx.now.timestamp()+90)
        self.case["packet"]["objective"] = "管理员指定复查"
        save(fx.home / cases.JOURNAL, self.data)
        self.apply()
        self.assertTrue(self.case["resumed"])

    def test_admin_can_queue_one_focus_without_interrupting_another_case(self):
        fx = self.fx
        target = fx.home / "objective.txt"
        target.write_text("Inspect the original failed mobile test, then return for full review.", encoding="utf8")
        binding = {"scope": fx.scope}
        save(fx.home / setup.BINDING, binding)
        self.data["cases"] = {"e"*32: dict(issue="other", status="running")}
        save(fx.home / cases.JOURNAL, self.data)
        for name, result in (("native_state", fx.state), ("check_project", None), ("check_grant", None),
                             ("load_runner_binding", binding), ("rule_info", (dict(status="active"), None))):
            self.enterContext(patch.object(setup, name, return_value=result))
        self.enterContext(patch.object(setup.api, "check_scope"))
        password = self.enterContext(patch("password_gate.require_update_authorization"))
        scan = self.enterContext(patch.object(setup, "scan"))

        def request(queue=True):
            return setup.configure(fx.home, "run", True, self.api, issue="i", objective_file=target, queue=queue)

        with self.assertRaisesRegex(ValueError, "活动分析"):
            request(False)
        self.assertEqual(request()["queued"], fx.issue["identifier"])
        queued = cases.journal(fx.home, fx.state)
        self.assertEqual(queued["cases"], self.data["cases"])
        self.assertEqual(queued["focus"]["issue"], "i")
        self.assertEqual(cases.choose([fx.issue], {}, queued, fx.now)[0]["id"], "i")
        with self.assertRaisesRegex(ValueError, "指定目标"):
            request()
        self.assertEqual(cases.journal(fx.home, fx.state), queued)
        self.assertEqual(password.call_count, 3)
        scan.assert_not_called()
        self.assertFalse(fx.writes)

    def test_queue_requires_target_and_refuses_unattended_budget(self):
        fx = self.fx
        self.enterContext(patch("sys.stderr"))
        with self.assertRaises(SystemExit):
            setup.main(["run", "--state-dir", str(fx.home), "--queue", "--apply"])
        with self.assertRaises(SystemExit):
            setup.main(["run", "--state-dir", str(fx.home), "--queue", "--apply", "--issue", "i",
                        "--objective-file", "target", "--unattended-validation"])
