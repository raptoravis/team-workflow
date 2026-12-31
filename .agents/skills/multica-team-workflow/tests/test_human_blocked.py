"""Human handoffs block the board and remain resumable across interrupted writes."""
import copy
import json
import unittest
from unittest.mock import Mock, patch

import env_isolation  # noqa: F401
import dispatch_recovery
import human_guidance
import native_dispatch as nd
import test_native_dispatch as fx
from native_contract import MERGE_SLOT_KEY


class HumanBlocked(unittest.TestCase):
    def fixture(self, status="in_progress"):
        cfg, io, item = fx.NativeDispatchTests()._finished_dev()
        item["status"] = status
        ticket = item["metadata"]["mtw_ticket"]
        item["metadata"].update(mtw_result=ticket + ":human", mtw_human_action=ticket + ":decision")
        notifier = Mock()
        notifier.notify.return_value = dict(status="unconfigured")
        d = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier)
        return d, io, item, ticket, notifier

    def escalate(self, d, item, ticket):
        d._escalate_human(copy.deepcopy(item), "worker_reported_human:dev", ticket=ticket, consume=True)

    def test_issue_guidance_survives_group_suppression_and_uses_only_current_action(self):
        for action, expected in (("workspace", "工作树"), ("environment", "依赖"),
                                 ("stale", "未指定处理类别"), ("unknown", "未指定处理类别")):
            with self.subTest(action=action):
                d, io, item, ticket, notifier = self.fixture()
                item["metadata"]["mtw_human_action"] = {
                    "stale": "old:decision", "unknown": ticket + ":sensitive-value",
                }.get(action, ticket + ":" + action)
                item["description"] = "sensitive-value"
                self.escalate(d, item, ticket)
                row, = io.comments[item["id"]].values()
                for part in ("【需要人工】", "阻塞原因", "人工操作", "如何恢复", expected):
                    self.assertIn(part, row["content"])
                for bad in ("sensitive-value", "验收条件存在分歧", ticket):
                    self.assertNotIn(bad, row["content"])
                self.assertNotIn(nd.NOTICE_KEY, item["metadata"])
                notifier.notify.assert_not_called()

    def test_interrupted_comment_resumes_without_duplicate_or_replaying_handoff(self):
        for applied in (False, True):
            with self.subTest(applied=applied):
                d, io, item, ticket, notifier = self.fixture()
                original = io.cli

                def interrupted(*args, **kwargs):
                    if args[:3] == ("issue", "comment", "add"):
                        if applied:
                            original(*args, **kwargs)
                        raise RuntimeError("lost response")
                    return original(*args, **kwargs)

                with patch.object(io, "cli", side_effect=interrupted):
                    self.escalate(d, item, ticket)
                notifier.notify.assert_called_once()
                self.assertEqual(notifier.notify.call_args.kwargs["event_type"], "need_human")
                self.assertEqual(item["status"], "blocked")
                self.assertEqual(item["assignee_id"], d.tech_lead)
                self.assertTrue(json.loads(item["metadata"][nd.NOTICE_KEY])["explain"])
                retry = nd.NativeDispatcher(io.config, mode="dev", io=io, notifier=notifier)
                retry._retry_interventions([copy.deepcopy(item)])
                self.assertNotIn("explain", json.loads(item["metadata"][nd.NOTICE_KEY]))
                row, = io.comments[item["id"]].values()
                self.assertIn("需求负责人", row["content"])
                notifier.notify.return_value = dict(status="sent")
                retry._retry_interventions([copy.deepcopy(item)])
                self.assertNotIn(nd.NOTICE_KEY, item["metadata"])
                self.assertEqual(sum(c[:3] == ("issue", "comment", "add") for c in io.calls), 1 + int(applied))
                self.assertEqual(sum(c[:2] == ("issue", "assign") for c in io.calls), 1)
                self.assertEqual(len(io.runs[item["id"]]), 1)

    def test_dry_run_old_handoff_and_released_ticket_never_post(self):
        d, io, item, ticket, _ = self.fixture()
        d.dry_run = True
        self.escalate(d, item, ticket)
        self.assertFalse(io.comments)
        d.dry_run = False
        with patch.object(d, "_send_intervention"):
            self.escalate(d, item, ticket)
        notice = json.loads(item["metadata"][nd.NOTICE_KEY])
        for change in (dict(status="done"), dict(assignee_id="another-user"), dict(labels=[]),
                       dict(metadata=dict(item["metadata"], mtw_ticket="new"))):
            io.issues[item["id"]] = dict(item, **change)
            d._send_intervention(item, notice)
        io.issues[item["id"]] = item
        del notice["explain"]
        item["metadata"][nd.NOTICE_KEY] = nd.compact_json(notice)
        d._retry_interventions([copy.deepcopy(item)])
        self.assertFalse(io.comments)

    def test_reason_and_recovery_match_the_stop(self):
        meta = dict(mtw_ticket="t", mtw_qa_action="t:billing", mtw_qa_retry_reason="stale:save_read")
        for reason, expected in (("qa_reported_human", "结算"), ("missing_stage_input:mtw_tested", "mtw_tested"),
                                 ("qa_exhausted_wait_account", "账号管理员"), ("pr_request_ci_reject", "检查"),
                                 ("qa_resume_exhausted", "原账号位"), ("invalid_review_evidence", "审查结论"),
                                 ("infrastructure_retry_exhausted:private", "节点负责人"),
                                 ("transition_human:verify:regression", "回归"), ("untrusted:private", "调度管理员")):
            with self.subTest(reason=reason):
                body = human_guidance.render(meta, "t", reason)
                self.assertIn(expected, body)
                self.assertNotIn("存档列表", body)
                self.assertNotIn("private", body)
        meta.update(mtw_auto_merge_ticket="t")
        body = human_guidance.render(meta, "t", "worker_reported_human:verify", merge_pending=True)
        self.assertIn("等待巡检", body)
        self.assertNotIn("移除", body)

    def test_stale_ci_origin_points_to_close_or_manual_restore_not_unblock(self):
        meta = dict(mtw_ticket="t", mtw_consumed="t")
        for reason in ("ci_origin_now_green", "ci_origin_superseded"):
            with self.subTest(reason=reason):
                body = human_guidance.render(meta, "t", reason)
                self.assertIn("直接关闭本单", body)
                self.assertIn("移除 `mtw:need-human`", body)
                self.assertNotIn("--unblock", body)
        # Other consumed handoffs keep the administrator unblock path.
        self.assertIn("--unblock", human_guidance.render(meta, "t", "failure_budget_exhausted"))

    def test_blocked_preflight_requires_matching_ticket_role_and_agent(self):
        run = "00000000-0000-0000-0000-000000000001"
        meta = dict(mtw_ticket="t", mtw_native_claim=json.dumps(dict(ticket="t", role="verify", agent="a", run_id=run)))
        check = dict(agent="a", ticket="t", status="blocked", reasons=["private", "worktree_snapshot_mismatch"])
        for change in ({}, dict(ticket="old"), dict(agent="b"), dict(status="ready"), dict(reasons=[{}, "private"])):
            with self.subTest(change=change):
                meta["mtw_native_preflight"] = json.dumps(dict(check, **change))
                body = human_guidance.render(meta, "t", "worker_reported_human:verify")
                self.assertEqual("工作树快照" in body, not change)
                self.assertIn(run, body)
                self.assertNotIn("private", body)
                self.assertNotIn("工作树快照", human_guidance.render(meta, "t", "worker_reported_human:dev"))

    def test_open_handoffs_block_without_starting_a_run_and_retain_original_stage(self):
        for status in nd.OPEN_STATUSES.split(","):
            with self.subTest(status=status):
                d, io, item, ticket, _ = self.fixture(status)
                item["labels"].append(dict(name="mtw:review:pending"))
                before = copy.deepcopy(item["metadata"])
                self.escalate(d, item, ticket)
                self.assertEqual(item["status"], "blocked")
                self.assertEqual(item["assignee_id"], d.tech_lead)
                self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                self.assertIn("mtw:review:pending", nd.issue_labels(item))
                self.assertEqual(json.loads(item["metadata"][nd.NOTICE_KEY])["status"], status)
                self.assertEqual(item["metadata"]["mtw_consumed"], ticket)
                for key, value in before.items():
                    self.assertEqual(item["metadata"][key], value)
                self.assertEqual(len(io.runs[item["id"]]), 1)
                for call in io.calls:
                    if call[:2] in (("issue", "status"), ("issue", "assign")):
                        self.assertIn("--no-start", call)

    def test_closed_issues_are_not_reopened(self):
        for status in ("done", "cancelled"):
            with self.subTest(status=status):
                d, _, item, ticket, notifier = self.fixture(status)
                before = copy.deepcopy(item)
                self.escalate(d, item, ticket)
                self.assertEqual(item, before)
                self.assertEqual(d.writes, 0)
                notifier.notify.assert_not_called()

    def test_write_budget_includes_status_before_any_handoff_write(self):
        d, _, item, ticket, notifier = self.fixture()
        before = copy.deepcopy(item)
        d.write_limit = d.writes + 6  # One short of a complete handoff including the comment.
        with self.assertRaises(nd.WriteBudgetExhausted):
            self.escalate(d, item, ticket)
        self.assertEqual(item, before)
        notifier.notify.assert_not_called()

    def test_interrupted_status_and_assignment_finish_without_replaying_the_run(self):
        for boundary in ("status", "assign"):
            for applied in (False, True):
                with self.subTest(boundary=boundary, applied=applied):
                    d, io, item, ticket, notifier = self.fixture()
                    original = io.cli

                    def interrupted(*args, **kwargs):
                        if args[:2] == ("issue", boundary):
                            if applied:
                                original(*args, **kwargs)
                            raise RuntimeError("lost handoff response")
                        return original(*args, **kwargs)

                    with patch.object(io, "cli", side_effect=interrupted), self.assertRaises(RuntimeError):
                        self.escalate(d, item, ticket)
                    notifier.notify.assert_not_called()
                    self.assertIn(nd.NOTICE_KEY, item["metadata"])
                    notifier.notify.return_value = dict(status="sent")
                    retry = nd.NativeDispatcher(io.config, mode="dev", io=io, notifier=notifier)
                    retry._retry_interventions([copy.deepcopy(item)])
                    self.assertEqual(item["status"], "blocked")
                    self.assertEqual(item["assignee_id"], d.tech_lead)
                    self.assertNotIn(nd.NOTICE_KEY, item["metadata"])
                    self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                    self.assertEqual(len(io.runs[item["id"]]), 1)
                    notifier.notify.assert_called_once()

    def test_partial_handoff_does_not_take_over_a_new_owner_or_terminal_status(self):
        for fields in (dict(assignee_id="other-member"), dict(status="done"), dict(status="cancelled")):
            with self.subTest(fields=fields):
                d, io, item, ticket, notifier = self.fixture()
                with patch.object(d, "_assign", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
                    self.escalate(d, item, ticket)
                item.update(fields)
                before = copy.deepcopy(item)
                retry = nd.NativeDispatcher(io.config, mode="dev", io=io, notifier=notifier)
                retry._retry_interventions([copy.deepcopy(item)])
                self.assertEqual(item, before)
                self.assertEqual(retry.writes, 0)
                self.assertFalse(any(c.kwargs.get("event_type") == "need_human"
                                     for c in notifier.notify.call_args_list))

    def test_human_flag_and_blocked_status_both_guard_dispatch(self):
        d, io, item, ticket, _ = self.fixture()
        self.escalate(d, item, ticket)
        self.assertEqual(nd.NativeDispatcher(io.config, mode="dev", io=io).run()["dispatched"], 0)
        item["labels"] = [lab for lab in item["labels"] if lab["name"] != nd.NEED_HUMAN_LABEL]
        self.assertEqual(nd.NativeDispatcher(io.config, mode="dev", io=io).run()["dispatched"], 0)
        item.update(status="todo", assignee_id=None)
        self.assertEqual(nd.NativeDispatcher(io.config, mode="dev", io=io).run()["dispatched"], 1)
        self.assertNotEqual(item["metadata"]["mtw_ticket"], ticket)
        self.assertEqual(len(io.runs[item["id"]]), 2)

    def test_confirmed_merge_restores_review_before_removing_human_flag(self):
        cfg, io = fx.NativeDispatchTests()._merge_ready()
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        item = io.issues["bug-ci"]
        ticket = "200.n2.verify.agent-verify"
        slot = dict(scope=d.scope, issue=item["id"], pr=909, commit=fx.SHA_COMMIT,
                    base=fx.SHA_BASE, ticket=ticket, verify="agent-verify")
        raw = json.dumps(slot)
        io.issues[d.control_id]["metadata"][MERGE_SLOT_KEY] = raw
        d._control_meta.update(io.issues[d.control_id]["metadata"])
        item.update(status="blocked", assignee_id=d.tech_lead)
        item["labels"].append(dict(id="lbl-mtw:need-human", name=nd.NEED_HUMAN_LABEL))
        item["metadata"].update(
            mtw_ticket=ticket, mtw_consumed=ticket, mtw_auto_merge_ticket=ticket,
            mtw_merge_request=f"{ticket}|909|{fx.SHA_COMMIT}|{fx.SHA_BASE}",
            mtw_native_claim=json.dumps(dict(ticket=ticket, role="verify", agent="agent-verify",
                                              run_id="merge-run", prior_run_ids=[], stage="mtw:verify:ci")))
        io.runs[item["id"]] = [dict(id="merge-run", agent_id="agent-verify", status="completed")]
        pr = dict(number=909, headRefOid=fx.SHA_COMMIT, baseRefName=d.branch, isCrossRepository=False,
                  state="OPEN", mergeCommit=dict(oid=fx.SHA_TIP))
        with (patch.object(d, "_gh_pr_view", return_value=pr),
              patch.object(d, "_gh_branch_tip", return_value=fx.SHA_TIP),
              patch.object(d, "_gh_is_ancestor", return_value=True)):
            dispatch_recovery.reconcile_merge(d, [copy.deepcopy(item)])
            self.assertEqual(item["status"], "blocked")
            pr["state"] = "MERGED"
            dispatch_recovery.reconcile_merge(d, [copy.deepcopy(item)])
        self.assertEqual(item["status"], "in_review")
        self.assertIsNone(item["assignee_id"])
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertIn("mtw:verify:ci", nd.issue_labels(item))
        writes = [call[1] for call in io.calls if call[:2] in
                  (("issue", "status"), ("issue", "assign"), ("issue", "label"))]
        self.assertEqual(writes, ["status", "assign", "label"])
        self.assertEqual(len(io.runs[item["id"]]), 1)
