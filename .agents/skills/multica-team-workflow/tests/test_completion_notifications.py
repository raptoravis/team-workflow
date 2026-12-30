"""Manual Issuebot requests notify their requester after closing, with durable retries."""
import copy
import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import feishu_notify as fn
import native_dispatch as nd
from native_contract import MANUAL_INTAKE_KEY
from test_feishu_notify import FakeFeishuServer
from test_native_dispatch import FakeIO, SHA_COMMIT, make_config


class CompletionNotificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / fn.FEISHU_STATE_FILENAME
        self.cfg = make_config()
        self.io = FakeIO(self.cfg)
        self.server = FakeFeishuServer()
        self.config = dict(enabled=True, mode="webhook",
                           webhook=dict(url="https://open.feishu.cn/open-apis/bot/v2/hook/test-completion"),
                           members={"requester": dict(name="提单人", open_id="ou_requester"),
                                    "lead-1": dict(name="负责人", open_id="ou_lead")},
                           default_mentions=["lead-1"], fallback_mention_all=True,
                           routes={"manual_issue_completed": ["lead-1"]},
                           multica_app_url="https://multica.example")
        self.item = self.manual()

    def manual(self, iid="manual", **kwargs):
        origin = dict(version=1, scope=self.io.scope, agent="agent-issue", run="chat-1", owner="requester")
        fields = dict(status="done", creator_id="agent-issue", title="mtw:[feature] 支持导出",
                      labels=["mtw:type:feature", "mtw:source:issuebot"],
                      metadata={"mtw_native_scope": self.io.scope, MANUAL_INTAKE_KEY: json.dumps(origin),
                                "mtw_ticket": "123.nonce.verify.agent-verify",
                                "mtw_consumed": "123.nonce.verify.agent-verify",
                                "mtw_merged": f"42:{SHA_COMMIT}"})
        fields.update(kwargs)
        item = self.io.add_issue(iid, **fields)
        item["updated_at"] = nd.format_utc(self.io.now() - timedelta(minutes=1))
        return item

    def sender(self, **kwargs):
        return fn.FeishuNotifier(self.config, state_path=self.state, http_post=self.server.post,
                                 cli_fn=lambda *args: [], now_fn=self.io.now, **kwargs)

    def dispatcher(self, **kwargs):
        return nd.NativeDispatcher(self.cfg, mode="dev", io=self.io, notifier=self.sender(), **kwargs)

    def advance(self, delta):
        self.io.now_dt += delta
        control = self.io.issues[self.cfg["control_issue"]]
        control["metadata"]["mtw_native_ci_heartbeat"] = nd.format_utc(self.io.now())

    def card(self):
        return self.server.requests[-1]["payload"]["card"]

    def test_close_sends_immediately_to_frozen_requester_with_pr_and_issue(self):
        self.item.update(status="in_review", assignee_id="agent-verify")
        dispatcher = self.dispatcher()
        dispatcher._finish_handoff(self.item, dict(ticket=self.item["metadata"]["mtw_ticket"],
                                  next_status="done", add_labels=[], remove_labels=[]), unassign=False)
        self.assertEqual(self.io.issues["manual"]["status"], "done")
        self.assertIn("mtw_completion_notified", self.item["metadata"])
        self.assertEqual(dispatcher.report["notifications"]["sent"], 1)
        card = self.card()
        self.assertIn("工单已完成", card["header"]["title"]["content"])
        md = card["elements"][0]["content"]
        self.assertIn('<at id="ou_requester"></at>', md)
        self.assertNotIn("ou_lead", md)
        self.assertNotIn('id="all"', md)
        self.assertIn("支持导出", md)
        self.assertIn("https://github.com/org/repo/pull/42", md)
        self.assertIn("合并", md)
        self.assertIn("查看工单", json.dumps(card, ensure_ascii=False))

        # A new process and expired local dedupe must still respect the issue receipt.
        self.io.now_dt += timedelta(days=8)
        self.dispatcher()._retry_completion_notifications()
        self.assertEqual(len(self.server.requests), 1)

    def test_failed_send_is_retried_by_next_dispatch_even_though_issue_is_closed(self):
        self.server.fail = True
        self.dispatcher()._notify_completion(self.item)
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])
        self.server.fail = False
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 2)
        self.assertIn("mtw_completion_notified", self.item["metadata"])

    def test_unmapped_requester_is_not_replaced_by_default_route_or_mention_all(self):
        del self.config["members"]["requester"]["open_id"]
        dispatcher = self.dispatcher()
        dispatcher._notify_completion(self.item)
        self.assertEqual(dispatcher.report["notifications"]["unmapped"], 1)
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])
        self.assertFalse(self.server.requests)
        self.assertFalse(dispatcher._failed_alerts)
        self.config["members"]["requester"]["open_id"] = "ou_repaired"
        self.dispatcher().run()
        self.assertIn('<at id="ou_repaired"></at>', self.card()["elements"][0]["content"])
        self.assertIn("mtw_completion_notified", self.item["metadata"])

    def test_automatic_cancelled_open_and_invalid_origin_do_not_notify(self):
        baseline = copy.deepcopy(self.item)
        variants = [dict(status="cancelled"), dict(status="in_review"), dict(project_id="other")]
        for changes in variants:
            with self.subTest(changes=changes), patch.dict(self.item, changes):
                self.dispatcher()._notify_completion(self.item)
        for origin in (None, "{", json.dumps(dict(version=1, scope="other", agent="agent-issue",
                                                 run="chat", owner="requester")),
                       json.dumps(dict(version=1, scope=self.io.scope, agent="agent-issue",
                                       run="chat", owner="agent-verify"))):
            with self.subTest(origin=origin):
                self.item["metadata"] = copy.deepcopy(baseline["metadata"])
                if origin is None:
                    del self.item["metadata"][MANUAL_INTAKE_KEY]
                else:
                    self.item["metadata"][MANUAL_INTAKE_KEY] = origin
                self.dispatcher()._notify_completion(self.item)
        self.assertFalse(self.server.requests)

    def test_no_literal_mentions_or_ambiguous_intake(self):
        meta = self.item["metadata"]
        origin = json.loads(meta[MANUAL_INTAKE_KEY])
        for raw in ("all", "ou_untrusted", "  all  "):
            with self.subTest(raw=raw), patch.dict(meta, {MANUAL_INTAKE_KEY: json.dumps(dict(origin, owner=raw))}):
                self.dispatcher()._notify_completion(self.item)
        with patch.dict(meta, {nd.external_intake.KEY: "proof"}):
            self.dispatcher()._notify_completion(self.item)
        with patch.dict(self.config["members"]["requester"], open_id="all"):
            self.dispatcher()._notify_completion(self.item)
        self.assertFalse(self.server.requests)
        self.assertNotIn("mtw_completion_notified", meta)

    def test_first_scan_skips_historical_done_and_retries_failure_after_downtime(self):
        old = self.manual("historical")
        old["updated_at"] = nd.format_utc(self.io.now() - timedelta(days=10))
        self.server.fail = True
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 1)
        self.server.fail = False
        self.advance(timedelta(days=2))
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 2)
        self.assertIn("mtw_completion_notified", self.item["metadata"])
        self.assertNotIn("mtw_completion_notified", old["metadata"])
        self.assertFalse(any(call[:3] == ("issue", "get", "historical") for call in self.io.calls))

    def test_scan_boundary_includes_manual_close_between_dispatches(self):
        self.item["updated_at"] = nd.format_utc(self.io.now())
        self.dispatcher().run()
        self.assertFalse(self.server.requests)
        self.advance(timedelta(hours=1))
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 1)
        self.assertIn("mtw_completion_notified", self.item["metadata"])
        calls = [c for c in self.io.calls if "--updated-since" in c]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][calls[0].index("--updated-until") + 1],
                         calls[1][calls[1].index("--updated-since") + 1])
        self.assertEqual(calls[1][calls[1].index("--status") + 1], "done")

    def test_reopened_issue_in_readback_does_not_send(self):
        snapshot = copy.deepcopy(self.item)
        self.item["status"] = "todo"
        self.dispatcher()._notify_completion(snapshot)
        self.assertFalse(self.server.requests)

    def test_event_can_be_disabled_and_enabled_for_later_retry(self):
        self.config["events"] = {"issue_completed": False}
        self.dispatcher().run()
        self.assertFalse(self.server.requests)
        self.assertFalse(any("--updated-since" in call for call in self.io.calls))
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])
        self.config["events"]["issue_completed"] = True
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 1)

    def test_receipt_write_failure_does_not_block_close_or_duplicate_on_retry(self):
        self.item["status"] = "in_review"
        dispatcher = self.dispatcher()
        original = dispatcher._set_meta

        def fail_receipt(iid, key, value, **kwargs):
            if key == "mtw_completion_notified":
                raise RuntimeError("simulated metadata outage")
            return original(iid, key, value, **kwargs)

        with patch.object(dispatcher, "_set_meta", side_effect=fail_receipt):
            dispatcher._finish_handoff(self.item, dict(ticket=self.item["metadata"]["mtw_ticket"],
                                      next_status="done", add_labels=[], remove_labels=[]), unassign=False)
        self.assertEqual(self.item["status"], "done")
        self.assertEqual(dispatcher.report["closed"], 1)
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 1)
        self.assertIn("mtw_completion_notified", self.item["metadata"])

    def test_dry_run_audit_and_missing_channel_do_not_send_or_ack(self):
        for mode, dry_run in (("dev", True), ("audit", False)):
            with self.subTest(mode=mode):
                nd.NativeDispatcher(self.cfg, mode=mode, dry_run=dry_run, io=self.io,
                                    notifier=self.sender())._notify_completion(self.item)
        nd.NativeDispatcher(self.cfg, mode="dev", io=self.io)._notify_completion(self.item)
        self.assertFalse(self.server.requests)
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])

    def test_manual_close_without_workflow_ticket_still_notifies_without_claiming_merge(self):
        for key in ("mtw_ticket", "mtw_consumed", "mtw_merged"):
            del self.item["metadata"][key]
        self.dispatcher().run()
        self.assertEqual(len(self.server.requests), 1)
        self.assertNotIn("关联 PR", self.card()["elements"][0]["content"])

    def test_external_intake_uses_human_creator_or_delegated_requester(self):
        del self.item["metadata"][MANUAL_INTAKE_KEY]
        self.item["metadata"][nd.external_intake.KEY] = "proof"
        cases = [("member", "requester", None), ("agent", "outside-bot", "requester")]
        for creator_type, creator, requester in cases:
            with self.subTest(creator_type=creator_type):
                self.item.update(creator_type=creator_type, creator_id=creator, requester_id=requester)
                self.item["metadata"].pop("mtw_completion_notified", None)
                with patch.object(nd.external_intake, "signed_by", return_value="agent-issue"):
                    dispatcher = self.dispatcher()
                    dispatcher._notify_completion(self.item)
                self.assertIn("mtw_completion_notified", self.item["metadata"])
                self.assertEqual(dispatcher.report["notifications"]["events"][0]["event_type"], "issue_completed")
        self.item["metadata"].pop("mtw_completion_notified", None)
        with patch.object(nd.external_intake, "signed_by", return_value=None):
            self.dispatcher()._notify_completion(self.item)
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])

    def test_external_bot_owner_is_resolved_even_when_there_are_no_open_issues(self):
        del self.item["metadata"][MANUAL_INTAKE_KEY]
        self.item["metadata"][nd.external_intake.KEY] = "proof"
        self.item.update(creator_type="agent", creator_id="outside-bot")
        self.io.agents.append(dict(id="outside-bot", owner_id="requester", runtime_id="rt-1"))
        self.io.runtimes[0]["owner_id"] = "requester"
        for owner in ("requester", None):
            with self.subTest(owner=owner):
                self.io.agents[-1]["owner_id"] = owner
                self.item["metadata"].pop("mtw_completion_notified", None)
                self.item["updated_at"] = nd.format_utc(self.io.now())
                self.advance(timedelta(minutes=1))
                with patch.object(nd.external_intake, "signed_by", return_value="agent-issue"):
                    self.dispatcher().run()
                self.assertIn("mtw_completion_notified", self.item["metadata"])
        self.assertEqual(len(self.server.requests), 1)

    def test_new_completion_ticket_notifies_again(self):
        self.dispatcher()._notify_completion(self.item)
        self.item["metadata"]["mtw_ticket"] = "124.next.verify.agent-verify"
        self.item["metadata"]["mtw_consumed"] = self.item["metadata"]["mtw_ticket"]
        self.dispatcher()._retry_completion_notifications()
        self.assertEqual(len(self.server.requests), 2)

    def test_write_budget_exhaustion_does_not_interrupt_completion(self):
        dispatcher = self.dispatcher()
        dispatcher.writes = dispatcher.write_limit
        dispatcher._notify_completion(self.item)
        self.assertNotIn("mtw_completion_notified", self.item["metadata"])
        self.assertEqual(dispatcher.report["actions"][-1]["kind"], "completion_notice_retry_pending")
        self.dispatcher()._retry_completion_notifications()
        self.assertEqual(len(self.server.requests), 1)
        self.assertIn("mtw_completion_notified", self.item["metadata"])


if __name__ == "__main__":
    unittest.main()
