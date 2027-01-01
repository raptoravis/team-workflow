import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import general_control
import test_native_dispatch as fx
import native_dispatch as nd
import technical_handoff as th


class TechnicalHandoff(unittest.TestCase):
    def setUp(self):
        self.cfg = fx.make_config()
        self.cfg["test_publish"] = "allow"
        self.cfg["repo_dir"] = "repo"
        self.io = fx.FakeIO(self.cfg)
        self.d = nd.NativeDispatcher(self.cfg, mode="dev", io=self.io)
        self.ticket = "300.t.verify.agent-verify"
        self.cand = f"100.c.testcase.agent-tc:{fx.SHA_BASE}:{fx.SHA_BASE}:-:-:{fx.SHA_TREE}"
        self.review = "150.r.review.agent-review:" + self.cand
        self.tested = "200.v.verify.agent-verify:" + self.review
        self.claim = dict(role="verify", agent="agent-verify", stage=th.DELIVER, ticket=self.ticket,
                          state="assigned", run_id="final", prior_run_ids=[], input=self.tested)
        self.item = self.io.add_issue(
            "bug-1", status="in_review", creator_id="agent-issue", assignee="agent-verify",
            labels=[th.DELIVER, "mtw:type:testcase", "mtw:source:issuebot", "mtw:attempt:0"],
            metadata=dict(mtw_native_scope=self.d.scope, mtw_ticket=self.ticket,
                          mtw_native_claim=json.dumps(self.claim), mtw_native_retries="2",
                          mtw_result=self.ticket + ":retry", mtw_candidate=self.cand,
                          mtw_reviewed=self.review, mtw_review_input=self.review, mtw_tested=self.tested,
                          mtw_delivery=self.ticket + ":200.v.verify.agent-verify:" + fx.SHA_COMMIT,
                          mtw_issue_workspace=json.dumps(dict(state="ready", scope=self.d.scope, issue="bug-1",
                                                              path="/repo/bug-1", branch="mtw/issue-bug-1"))))
        self.meta = self.item["metadata"]
        self.run = dict(id="final", status="completed", agent_id="agent-verify",
                        workspace_id=self.d.workspace, issue_id=self.item["id"],
                        created_at="2026-12-18T11:01:00Z", completed_at="2026-12-18T11:30:00Z")
        self.io.runs[self.item["id"]] = [self.run]
        self.ref = dict(ref="refs/heads/fix/issue-bug-1", object=dict(sha=fx.SHA_COMMIT))
        self.commit = dict(sha=fx.SHA_COMMIT, tree=dict(sha=fx.SHA_TREE), parents=[dict(sha=fx.SHA_BASE)])
        self.pr = dict(state="OPEN", headRefName="fix/issue-bug-1", headRefOid=fx.SHA_COMMIT,
                       baseRefName="dev", isCrossRepository=False)
        self.prs = []
        self.enterContext(patch.object(self.d, "_read_github", side_effect=self.gh))

    def gh(self, *args):
        if args[:2] == ("pr", "list"):
            return self.prs
        if args[0] == "api" and "/git/ref/heads/" in args[1]:
            return self.ref
        if args[0] == "api" and "/git/commits/" in args[1]:
            return self.commit
        self.fail("Unexpected GitHub operation")

    def test_exhaustion_resumes_verified_pushed_commit_once(self):
        self.d._handle_terminal_without_result(self.item, self.claim, self.run)
        self.assertEqual(self.meta[th.RESUMED], fx.SHA_COMMIT)
        self.assertEqual(self.meta["mtw_consumed"], self.ticket)
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(self.item))
        self.assertIsNone(self.item["assignee_id"])
        self.assertEqual(self.item["status"], "in_review")
        self.assertIsNone(th.delivery_resume(self.d, self.item, self.claim))
        self.assertFalse(any(c[:2] == ("issue", "comment") for c in self.io.calls))

    def test_delivery_ref_tree_parent_and_pr_must_agree(self):
        def probe():
            return th.delivery_resume(self.d, self.item, self.claim)
        self.assertEqual(probe(), fx.SHA_COMMIT)
        for target, change in ((self.ref, dict(object=dict(sha=fx.SHA_BASE))),
                               (self.commit, dict(tree=dict(sha=fx.SHA_BASE))),
                               (self.commit, dict(parents=[])),
                               (self.meta, dict(mtw_human_action=self.ticket + ":access")),
                               (self.meta, dict(mtw_merge_request="ambiguous")),
                               (self.meta, dict(mtw_delivery="prepared")),
                               (self.meta, dict(mtw_reviewed="other"))):
            with patch.dict(target, change):
                self.assertIsNone(probe())
        self.prs = [self.pr]
        self.assertEqual(probe(), fx.SHA_COMMIT)
        for change in (dict(headRefOid=fx.SHA_BASE), dict(state="CLOSED"), dict(isCrossRepository=True)):
            with patch.dict(self.pr, change):
                self.assertIsNone(probe())
        self.prs = [self.pr, self.pr]
        self.assertIsNone(probe())
        with patch.object(self.d, "_read_github", side_effect=RuntimeError("offline")):
            self.assertIsNone(probe())

    def test_all_dependencies_must_be_real_completed_bugs_in_scope(self):
        bugs = [self.io.add_issue("case-" + n, creator_id="agent-issue", status="done",
                                  labels=["mtw:type:bug", "mtw:source:issuebot"],
                                  metadata=dict(mtw_native_scope=self.d.scope)) for n in ("1", "2")]
        req = dict(version=1, source="testcasebot", ticket="prior", items=[
            dict(id=b["id"], title="product bug", kind="bug", comment_id="c") for b in bugs])
        receipt = dict(version=1, ticket=self.ticket, results=[
            dict(draft_id=b["id"], status="created", issue_id=b["id"]) for b in bugs])
        def record():
            return th.dependencies(self.d, self.item, req, receipt, self.ticket)
        self.meta[th.WAIT] = record()
        self.meta["mtw_consumed"] = self.ticket
        self.assertTrue(th.ready(self.d, self.item))
        for status in ("todo", "in_progress", "in_review", "cancelled"):
            with patch.dict(bugs[1], status=status):
                self.assertFalse(th.ready(self.d, self.item))
        with patch.dict(bugs[1], project_id="other"):
            self.assertIsNone(record())
            self.assertFalse(th.ready(self.d, self.item))
        with patch.dict(receipt, ticket="old"):
            self.assertIsNone(record())
        with patch.dict(receipt["results"][1], status="skipped"):
            self.assertIsNone(record())

    def test_protected_or_unknown_handoffs_are_never_released(self):
        self.item.update(assignee_id=self.d.tech_lead, assignee_type="member")
        self.item["labels"].append(dict(id="human", name=nd.NEED_HUMAN_LABEL))
        self.meta.update(mtw_consumed=self.ticket, mtw_native_retry_run="final", mtw_native_retries="3",
                         mtw_human_recovery=json.dumps(dict(ticket=self.ticket, consume=True,
                                                           reason="infrastructure_retry_exhausted:final")))
        self.assertEqual(th._kind(self.d, self.item), th.RESUMED)
        for key in th.PROTECTED:
            with patch.dict(self.meta, {key: "hold"}):
                self.assertIsNone(th._kind(self.d, self.item))
        for change in (dict(assignee_id="someone"), dict(blocked_count=1), dict(status="done")):
            with patch.dict(self.item, change):
                self.assertIsNone(th._kind(self.d, self.item))
        with patch.dict(self.meta, mtw_result=self.ticket + ":human"):
            self.assertIsNone(th._kind(self.d, self.item))

    def test_old_receipt_matches_only_its_own_issuebot_run_and_exact_drafts(self):
        bug = self.io.add_issue("case-1", creator_id="agent-issue",
                                labels=["mtw:type:bug", "mtw:source:issuebot"],
                                metadata=dict(mtw_native_scope=self.d.scope))
        previous = "100.p.testcase.tc"
        req = json.dumps(dict(version=1, source="testcasebot", ticket=previous,
                              items=[dict(id="123456789abc", title="bug", kind="bug", comment_id="draft")]))
        claim = dict(ticket="200.t.issue.agent-issue", agent="agent-issue", run_id="run", input=req,
                     previous_ticket=previous)
        self.meta["mtw_next"] = f"{previous}|{th.INTAKE_STAGE}|{req}"
        c = dict(author_type="agent", author_id=claim["agent"], source_task_id="run", issue_id=self.item["id"],
                 content="【Issuebot 统一提单回执】\r\n- `123456789abc`: created → `CASE-1`")
        with patch.object(self.d, "_get_issue", return_value=bug):
            result = th._legacy_dependencies(self.d, self.item, claim, [c])
            self.assertEqual(json.loads(result)["bugs"], ["case-1"])
            for change in (dict(source_task_id="old"), dict(author_type="member"), dict(author_id="other"),
                           dict(content=c["content"].replace("123456789abc", "a123456789ab")),
                           dict(content=c["content"] + "\nextra"), dict(parent_id="reply")):
                self.assertIsNone(th._legacy_dependencies(self.d, self.item, claim, [dict(c, **change)]))
            self.assertIsNone(th._legacy_dependencies(self.d, self.item, claim, [c, c]))

    def test_human_verification_and_environment_stops_are_not_auto_released(self):
        self.item.update(assignee_id=self.d.tech_lead, assignee_type="member")
        self.item["labels"] = [dict(name=n) for n in ("mtw:verify:stage-1", "mtw:need-human", "mtw:type:bug")]
        self.meta.update(mtw_consumed=self.ticket, mtw_result=self.ticket + ":human")
        self.assertIsNone(th.automatic_plan(self.d, {}, self.item))

    def test_resume_intent_must_match_fresh_evidence_and_no_person_has_taken_over(self):
        self.item.update(assignee_id=self.d.tech_lead, assignee_type="member")
        self.item["labels"].append(dict(id="human", name=nd.NEED_HUMAN_LABEL))
        self.meta.update(mtw_consumed=self.ticket, mtw_native_retry_run="final", mtw_native_retries="3",
                         mtw_next="200.v.verify.agent-verify|" + th.DELIVER + "|" + self.tested,
                         mtw_human_recovery=json.dumps(dict(ticket=self.ticket, consume=True,
                                                           reason="infrastructure_retry_exhausted:final")))
        comments = []
        links = dict(pull_requests=[])
        original = self.io.cli

        def cli(*args, **kwargs):
            if args[:3] == ("issue", "comment", "list"):
                return comments
            if args[:2] == ("issue", "pull-requests"):
                return links
            return original(*args, **kwargs)

        def plan():
            return th.automatic_plan(self.d, {}, self.item)

        with patch.object(self.io, "cli", side_effect=cli), patch("general_control.unblock_plan", return_value={"run": "final"}):
            self.assertEqual(plan(), (th.RESUMED, fx.SHA_COMMIT))
            self.item["assignee_id"] = None
            self.assertIsNone(plan())
            self.meta.update({th.INTENT: self.ticket, th.RESUMED: fx.SHA_COMMIT})
            self.assertEqual(plan(), (th.RESUMED, fx.SHA_COMMIT))
            with patch.dict(self.meta, {th.INTENT: "previous"}):
                self.assertIsNone(plan())
            with patch.dict(self.meta, {th.RESUMED: fx.SHA_BASE}):
                self.assertIsNone(plan())
            with patch.dict(links, pull_requests=[{"number": 7}]):
                self.assertIsNone(plan())
            comments.append(dict(author_type="member", created_at=self.run["completed_at"]))
            self.assertIsNone(plan())

    def test_blocked_release_requires_live_pass_and_restores_review_before_label_removal(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.d.runtime_home = Path(tmp)
        (Path(tmp) / "native.json").write_text(json.dumps(dict(
            embedded=self.cfg, control_issue=self.d.control_id, workflow_version=self.d.config["workflow_version"])))
        self.item.update(status="blocked", assignee_id=self.d.tech_lead, assignee_type="member", revision=1)
        self.item["labels"].append(dict(id="lbl-mtw:need-human", name=nd.NEED_HUMAN_LABEL))
        self.meta.update(mtw_consumed=self.ticket, mtw_native_retry_run="final", mtw_native_retries="3",
                         mtw_human_recovery=json.dumps(dict(ticket=self.ticket, consume=True,
                                                           reason="infrastructure_retry_exhausted:final")))
        with (patch.object(th, "automatic_plan", return_value=(th.RESUMED, fx.SHA_COMMIT)),
              patch("project_rsi.control", return_value=({}, None)) as guard):
            def reconcile():
                th.reconcile(self.d, [copy.deepcopy(self.item)])
            reconcile()
            self.assertFalse(self.d.writes)
            self.d.require_live_trigger = True
            with patch.object(self.d, "_issue_runs", return_value=[{"status": "running"}]):
                reconcile()
            self.assertFalse(self.d.writes)
            guard.return_value = ({}, "paused")
            reconcile()
            self.assertFalse(self.d.writes)
            guard.return_value = ({}, None)
            reconcile()
            self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(self.item))
            self.assertIsNone(self.item["assignee_id"])
            self.assertEqual(self.item["status"], "in_review")
            self.assertEqual(self.meta[th.RESUMED], fx.SHA_COMMIT)
            reconcile()
            self.assertEqual(self.d.writes, 6)
            self.assertNotIn(th.INTENT, self.meta)
            self.assertFalse(any(c[:2] == ("issue", "comment") for c in self.io.calls))

    def test_blocked_testcase_dependency_handoff_returns_to_todo_before_release(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.d.runtime_home = tmp
        self.d.require_live_trigger = True
        (tmp / "native.json").write_text(json.dumps(dict(
            embedded=self.cfg, control_issue=self.d.control_id, workflow_version=self.d.config["workflow_version"])))
        self.item.update(status="blocked", assignee_id=self.d.tech_lead, assignee_type="member", revision=1)
        self.item["labels"] = [dict(id="lbl-" + name, name=name) for name in
                               ("mtw:type:testcase", "mtw:source:issuebot", nd.NEED_HUMAN_LABEL)]
        for key in ("mtw_tested", "mtw_delivery", "mtw_candidate"):
            self.meta.pop(key)
        self.meta["mtw_consumed"] = self.ticket
        record = th.compact(dict(ticket=self.ticket, bugs=["case-1"]))
        self.assertEqual(th._kind(self.d, self.item), th.WAIT)
        original = self.io.cli

        def cli(*args, **kwargs):
            if args[:3] == ("issue", "label", "remove"):
                self.assertEqual(self.item["status"], "todo")
                self.assertIsNone(self.item["assignee_id"])
            return original(*args, **kwargs)

        with (patch.object(th, "automatic_plan", return_value=(th.WAIT, record)),
              patch("project_rsi.control", return_value=({}, None)),
              patch.object(self.io, "cli", side_effect=cli)):
            th.reconcile(self.d, [copy.deepcopy(self.item)])
        self.assertEqual(self.item["status"], "todo")
        self.assertIsNone(self.item["assignee_id"])
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(self.item))
        self.assertEqual(self.meta[th.WAIT], record)


class DecisionResume(unittest.TestCase):
    """A person's recorded decision, bound to stage and tree, lets Dispatch resume a stage the node escalated."""

    STAGE = "mtw:verify:stage-1"
    gh = TechnicalHandoff.gh

    def setUp(self):
        TechnicalHandoff.setUp(self)
        self.claim.update(stage=self.STAGE)
        self.item.update(status="blocked", assignee_id=self.d.tech_lead, assignee_type="member", revision=1)
        self.item["labels"] = [dict(id="lbl-" + n, name=n) for n in
                               (self.STAGE, nd.NEED_HUMAN_LABEL, "mtw:type:feature", "mtw:source:issuebot")]
        for key in ("mtw_tested", "mtw_delivery", "mtw_native_retries"):
            self.meta.pop(key, None)
        self.meta.update(mtw_consumed=self.ticket, mtw_result=self.ticket + ":human",
                         mtw_native_claim=json.dumps(self.claim))
        self.decision = dict(id="c1", issue_id=self.item["id"], author_type="member", author_id=self.d.tech_lead,
                             created_at="2026-12-18T12:00:00Z",
                             content=f"同意方案 A。\n{th.RESUME_MARKER}{self.STAGE} {fx.SHA_TREE}")
        self.comments = [self.decision]
        self.links = dict(pull_requests=[])
        original = self.io.cli

        def cli(*args, **kwargs):
            if args[:3] == ("issue", "comment", "list"):
                return copy.deepcopy(self.comments)
            if args[:2] == ("issue", "pull-requests"):
                return self.links
            return original(*args, **kwargs)

        self.plan_proof = dict(run="final", stage=self.STAGE)
        self.enterContext(patch.object(self.io, "cli", side_effect=cli))
        self.real_unblock = general_control.unblock_plan
        self.unblock = self.enterContext(patch("general_control.unblock_plan", return_value=self.plan_proof))

    def plan(self):
        return th.automatic_plan(self.d, {}, self.item)

    def test_recorded_decision_names_this_stage_and_tree(self):
        self.assertEqual(th._kind(self.d, self.item), th.DECISION)
        self.assertEqual(self.plan(), (th.DECISION, f"{self.ticket}|c1"))
        self.assertEqual(self.unblock.call_args.args[-1], "c1")  # the admin proof is checked against this comment

    def test_explicit_business_decision_resumes_only_the_matching_ticket(self):
        import human_guidance
        self.meta.update(mtw_human_action=self.ticket + ":decision")
        self.assertEqual(self.plan(), (th.DECISION, self.ticket + "|c1"))
        self.assertIn(th.RESUME_MARKER, human_guidance.render(self.meta, self.ticket, "worker_reported_human:verify"))
        for change in (dict(mtw_human_action=self.ticket + ":access"), dict(mtw_human_action="earlier:decision"),
                       dict(mtw_human_action=self.ticket + ":workspace"), dict(mtw_delivery="prepared"),
                       dict(mtw_qa_action=self.ticket + ":decision"), dict(mtw_rsi_pending="repair")):
            with self.subTest(change=change), patch.dict(self.meta, change):
                self.assertIsNone(self.plan())
                self.assertNotIn(th.RESUME_MARKER, human_guidance.render(self.meta, self.ticket, "worker_reported_human:verify"))

    def test_sole_blocked_review_reenters_normal_admission_in_one_live_pass(self):
        from native_autopilots import rule_specs

        self.d.runtime_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.d.require_live_trigger = True
        stage, ticket = "mtw:review:pending", "301.q.review.agent-review"
        self.claim.update(stage=stage, role="review", agent="agent-review", ticket=ticket, input=self.cand)
        self.run.update(agent_id="agent-review")
        self.item.update(workspace_id=self.d.workspace)
        self.item["labels"] = [dict(id="lbl-" + n, name=n) for n in
                               (stage, nd.NEED_HUMAN_LABEL, "mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0")]
        self.meta.update(mtw_ticket=ticket, mtw_consumed=ticket, mtw_result=ticket + ":human",
                         mtw_native_claim=json.dumps(self.claim), mtw_human_action=ticket + ":decision")
        self.meta.pop("mtw_reviewed")
        self.decision.update(revision=1, content=f"采用方案 A\n{th.RESUME_MARKER}{stage} {fx.SHA_TREE}")
        state = dict(self.cfg, embedded=self.cfg, owner="owner", workflow_version=self.d.config["workflow_version"],
                     autopilot_id="ap-dev")
        (self.d.runtime_home / "native.json").write_text(json.dumps(state))
        stamp = self.io.now().isoformat()
        self.io.ap_runs["ap-dev"][0].update(status="running", created_at=stamp, triggered_at=stamp)
        self.io.autopilots["ap-dev"].update(created_by_type="member", created_by_id="owner", assignee_type="agent")
        self.unblock.side_effect = self.real_unblock
        ctrl = self.io.issues[self.d.control_id]
        ctrl.update(workspace_id=state["workspace"])
        ctrl["metadata"]["mtw_native_activation"] = "active"
        original = self.io.cli

        def cli(*args, **kwargs):
            data = original(*args, **kwargs)
            if args[:2] == ("issue", "assign"):
                self.item.update(assignee_type="agent" if self.item["assignee_id"] else None)
            if args[:3] == ("autopilot", "get", "ap-dev"):
                data["triggers"] = [dict(id="t", kind="schedule", enabled=True, timezone="Asia/Shanghai",
                                         cron_expression=rule_specs(state)["dev"]["cron"], autopilot_id=args[2])]
            return data

        with patch.object(self.io, "cli", side_effect=cli):
            report = self.d.run()
        self.assertEqual(report["dispatched"], 1, report)
        self.assertEqual(self.item["assignee_id"], "agent-review")
        self.assertEqual(self.meta[th.DECISION], ticket + "|c1")
        self.assertNotEqual(self.meta["mtw_ticket"], ticket)
        self.assertEqual(json.loads(self.meta["mtw_native_claim"])["input"], self.cand)
        self.assertNotIn("mtw_reviewed", self.meta)

    def test_unassigned_resume_requires_both_durable_proofs(self):
        self.item.update(assignee_id=None, status="in_review")
        self.assertIsNone(self.plan())
        self.meta[th.INTENT] = self.ticket
        self.assertIsNone(self.plan())
        self.meta[th.DECISION] = self.ticket + "|c1"
        self.assertEqual(self.plan(), (th.DECISION, self.ticket + "|c1"))

    def test_marker_for_another_stage_tree_or_a_reply_is_ignored(self):
        for content in (f"{th.RESUME_MARKER}mtw:review:pending {fx.SHA_TREE}",
                        f"{th.RESUME_MARKER}{self.STAGE} {fx.SHA_BASE}",
                        f"{th.RESUME_MARKER}{self.STAGE} {fx.SHA_TREE} 并且还要",
                        f"请不要 {th.RESUME_MARKER}{self.STAGE} {fx.SHA_TREE}",
                        "同意"):
            self.comments[:] = [dict(self.decision, content=content)]
            self.assertIsNone(self.plan(), content)

    def test_only_a_fresh_root_comment_by_a_person_counts(self):
        for change in (dict(parent_id="root"), dict(author_type="agent"), dict(source_task_id="run"),
                       dict(deleted_at="deleted"), dict(content_truncated=True),
                       dict(created_at="2026-12-18T11:29:59Z")):
            self.comments[:] = [dict(self.decision, **change)]
            self.assertIsNone(self.plan(), change)
        self.comments[:] = [self.decision, dict(self.decision, id="c2", created_at="2026-12-18T12:05:00Z",
                                                content="先别恢复，我再确认一下")]
        self.assertIsNone(self.plan())  # a later word from a person withdraws the earlier approval
        self.comments.append(dict(self.decision, id="c3", created_at="2026-12-18T12:10:00Z"))
        self.assertEqual(self.plan(), (th.DECISION, f"{self.ticket}|c3"))

    def test_the_admin_authority_checks_still_apply(self):
        self.unblock.side_effect = ValueError("需要管理员、技术负责人或原始提单人在原 Run 结束后记录处理结果")
        self.assertIsNone(self.plan())
        self.unblock.side_effect = None
        self.unblock.return_value = dict(run="other", stage=self.STAGE)
        self.assertIsNone(self.plan())
        self.unblock.return_value = dict(run="final", stage="mtw:review:pending")
        self.assertIsNone(self.plan())

    def test_text_only_comment_run_does_not_replace_the_original_engineering_handoff(self):
        self.item["workspace_id"] = self.d.workspace
        question = dict(self.run, id="question", trigger_comment_id="question-comment",
                        created_at="2026-12-18T11:40:00Z", completed_at="2026-12-18T11:41:00Z")
        self.io.runs[self.item["id"]].append(question)
        original = self.io.cli
        message = dict(task_id="question", issue_id=self.item["id"], seq=1, type="assistant", content="等待恢复复验。")
        def cli(*args, **kwargs):
            if args[:2] == ("issue", "run-messages"):
                return [message]
            return original(*args, **kwargs)
        with patch.object(self.io, "cli", side_effect=cli):
            self.assertEqual(self.plan(), (th.DECISION, f"{self.ticket}|c1"))
            message["type"] = "tool_use"
            self.assertIsNone(self.plan())

    def test_other_holds_and_changed_state_stop_the_resume(self):
        for target, change in ((self.item, dict(assignee_id="someone")), (self.item, dict(blocked_count=1)),
                               (self.item, dict(status="done")),
                               (self.meta, dict(mtw_result=self.ticket + ":reject")),
                               (self.meta, dict(mtw_human_action=self.ticket + ":access")),
                               (self.meta, dict(mtw_candidate="broken")),
                               (self.links, dict(pull_requests=[{"number": 7}])),
                               (self.run, dict(status="running")),
                               (self.run, dict(id="older"))):
            with patch.dict(target, change):
                self.assertIsNone(self.plan(), change)
        self.assertIsNotNone(self.plan())

    def test_a_used_decision_is_not_replayed_but_an_interrupted_one_continues(self):
        value = f"{self.ticket}|c1"
        self.meta[th.DECISION] = value
        self.assertIsNone(self.plan())
        self.meta[th.INTENT] = self.ticket
        self.assertEqual(self.plan(), (th.DECISION, value))
        self.meta[th.INTENT] = "previous"
        self.assertIsNone(self.plan())

    def test_dispatch_restores_review_state_before_dropping_the_human_flag(self):
        self.meta.update(mtw_human_action=self.ticket + ":decision", mtw_decision_resumed="prior|old")
        rows = [copy.deepcopy(self.item)]
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.d.runtime_home = tmp
        self.d.require_live_trigger = True
        (tmp / "native.json").write_text(json.dumps(dict(
            embedded=self.cfg, control_issue=self.d.control_id, workflow_version=self.d.config["workflow_version"])))
        original = self.io.cli

        def check_order(*args, **kwargs):
            if args[:3] == ("issue", "label", "remove"):
                self.assertEqual(self.item["status"], "in_review")
                self.assertIsNone(self.item["assignee_id"])
            return original(*args, **kwargs)

        with (patch("project_rsi.control", return_value=({}, None)),
              patch.object(self.io, "cli", side_effect=check_order)):
            th.reconcile(self.d, rows)
        self.assertEqual(rows[0], self.item)
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(self.item))
        self.assertEqual(self.item["status"], "in_review")
        self.assertEqual(self.meta[th.DECISION], f"{self.ticket}|c1")
        self.assertNotIn(th.INTENT, self.meta)
        self.assertFalse(any(c[:3] == ("issue", "comment", "add") for c in self.io.calls))

    def test_withdrawal_during_resume_keeps_the_human_flag(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.d.runtime_home = tmp
        self.d.require_live_trigger = True
        (tmp / "native.json").write_text(json.dumps(dict(
            embedded=self.cfg, control_issue=self.d.control_id, workflow_version=self.d.config["workflow_version"])))
        original = self.io.cli
        rows = [copy.deepcopy(self.item)]

        def withdraw(*args, **kwargs):
            if args[:2] == ("issue", "status"):
                self.comments.append(dict(self.decision, id="c2", created_at="2026-12-18T12:05:00Z", content="暂停"))
            return original(*args, **kwargs)

        with patch("project_rsi.control", return_value=({}, None)), patch.object(self.io, "cli", side_effect=withdraw):
            th.reconcile(self.d, rows)
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(self.item))
        self.assertEqual(self.item["assignee_id"], self.d.tech_lead)
        self.assertEqual(rows[0]["status"], "blocked")
        self.assertIsNone(self.plan())
        self.comments.append(dict(self.decision, id="c3", created_at="2026-12-18T12:06:00Z"))
        self.assertEqual(self.plan(), (th.DECISION, self.ticket + "|c3"))

    def test_human_notice_offers_the_in_thread_release_only_for_a_clearable_stage(self):
        import human_guidance
        marker = f"{th.RESUME_MARKER}{self.STAGE} {fx.SHA_TREE}"
        text = human_guidance.render(self.meta, self.ticket, "worker_reported_human:verify")
        self.assertIn(marker, text)
        self.assertIn("general_control.py --unblock", text)
        for change in (dict(mtw_result=self.ticket + ":retry"), dict(mtw_candidate="broken"),
                       dict(mtw_native_claim=json.dumps(dict(self.claim, stage=th.DELIVER)))):
            with patch.dict(self.meta, change):
                self.assertNotIn(th.RESUME_MARKER, human_guidance.render(self.meta, self.ticket, "worker_reported_human:verify"))
