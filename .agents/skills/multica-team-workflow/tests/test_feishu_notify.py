import base64
import copy
import hashlib
import hmac
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cleanup
import feishu_notify as fn
from general_followup import history_file
import native_dispatch as nd
import native_health
from native_contract import FEISHU_NOTIFY_MARKER, WORK_WINDOW_KEY, scope_digest
from test_native_dispatch import FakeIO, SHA_BASE, SHA_COMMIT, SHA_TREE, make_config


class FakeFeishuServer:
    def __init__(self, *, fail=False, email_to_open_id=None, mobile_to_open_id=None, chats=None, chat_members=None):
        self.fail = fail
        self.email_to_open_id = dict(email_to_open_id or {})
        self.mobile_to_open_id = dict(mobile_to_open_id or {})
        self.chats = list(chats or [])
        self.chat_members = dict(chat_members or {})
        self.requests = []

    def get(self, url, headers=None, timeout=15):
        self.requests.append({"method": "GET", "url": url, "headers": dict(headers or {})})
        if self.fail:
            raise RuntimeError("Feishu network error: simulated outage")
        if "/open-apis/im/v1/chats/" in url and "/members" in url:
            chat_id = url.split("/open-apis/im/v1/chats/", 1)[1].split("/members", 1)[0]
            items = [{"name": m["name"], "member_id": m["open_id"]} for m in self.chat_members.get(chat_id, [])]
            return 200, {"code": 0, "data": {"items": items, "has_more": False}}
        if "/open-apis/im/v1/chats" in url:
            return 200, {"code": 0, "data": {"items": self.chats, "has_more": False}}
        raise AssertionError(f"Unexpected Feishu GET URL: {url}")

    def post(self, url, payload, headers=None, timeout=15):
        self.requests.append({"url": url, "payload": copy.deepcopy(payload), "headers": dict(headers or {})})
        if self.fail:
            raise RuntimeError("Feishu network error: simulated outage")
        if url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
            return 200, {"code": 0, "tenant_access_token": "t-fake-token", "expire": 7200}
        if "/open-apis/contact/v3/users/batch_get_id" in url:
            user_list = []
            for email in payload.get("emails") or []:
                oid = self.email_to_open_id.get(email.lower())
                if oid:
                    user_list.append({"email": email, "user_id": oid})
            for mobile in payload.get("mobiles") or []:
                oid = self.mobile_to_open_id.get(mobile)
                if oid:
                    user_list.append({"mobile": mobile, "user_id": oid})
            return 200, {"code": 0, "data": {"user_list": user_list}}
        if "/open-apis/im/v1/messages" in url:
            return 200, {"code": 0, "data": {"message_id": "om_test_1"}}
        if "/open-apis/bot/v2/hook/" in url:
            return 200, {"code": 0, "msg": "success"}
        raise AssertionError(f"Unexpected Feishu URL: {url}")


class OperationalFeishuTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.native = self.home / "native.json"
        self.general = self.home / fn.GENERAL_FEISHU_CONFIG_FILENAME
        self.base = self.home / fn.FEISHU_CONFIG_FILENAME
        self.state = self.home / fn.FEISHU_STATE_FILENAME
        self.bot_name = "mtw:General-team"
        self.context = dict(owner="owner", workspace="ws", profile="test-profile",
                            agents=[dict(role="Generalbot", agent_name=self.bot_name)])
        self.native.write_text(json.dumps(self.context), encoding="utf8")
        self.app = dict(app_id="general-app", chat_id="oc_team", app_secret="fixture")
        self.general.write_text(json.dumps(dict(enabled=True, mode="app", app=self.app)), encoding="utf8")
        self.server = FakeFeishuServer(chats=[dict(name="Team", chat_id="oc_team")],
                                       email_to_open_id={"old@example.org": "ou_old", "new@example.org": "ou_new"},
                                       mobile_to_open_id={"12345": "ou_mobile"})
        self.identity_calls = 0
        self.account = "owner"
        self.io = dict(cli_fn=self.cli, http_get=self.get, http_post=self.server.post)

    def cli(self, *args):
        if args == ("user", "profile", "get"):
            self.assertEqual(fn.multica_api.workspace_id.get(), "ws")
            self.assertEqual(fn.multica_api.profile.get(), "test-profile")
            return {"id": self.account}
        self.assertEqual(args, ("workspace", "member", "list"))
        return [dict(user_id="owner", role="admin"),
                dict(user_id="alice", name="Alice", email="old@example.org")]

    def get(self, url, **kwargs):
        if url.endswith("/bot/v3/info"):
            self.identity_calls += 1
            return 200, dict(code=0, bot=dict(app_name=self.bot_name))
        return self.server.get(url, **kwargs)

    def sender(self, **kwargs):
        return fn.FeishuNotifier.from_cache_dir(self.home, **self.io, **kwargs)

    def notify(self, sender, **kwargs):
        return sender.notify(event_type="need_human", reason="ci_check_policy_human", repository="r", branch="dev", **kwargs)

    def test_unauthorized_guide_and_direct_mutations_leave_files_unchanged(self):
        self.account = "someone-else"
        original = self.general.read_bytes()
        before = (fn.multica_api.workspace_id.get(), fn.multica_api.profile.get())
        answers = iter(["1", "another-app", "1", "y"])
        with self.assertRaisesRegex(ValueError, "原安装管理员"):
            fn.run_setup_guide(self.home, input_fn=lambda _: next(answers), secret_fn=lambda _: "fixture",
                               output_fn=lambda _: None, **self.io)
        for changes in (dict(disable=True), dict(chat_id="oc_other")):
            with self.assertRaisesRegex(ValueError, "原安装管理员"):
                fn.configure_general(self.home, apply=True, **changes, **self.io)
        self.assertEqual(before, (fn.multica_api.workspace_id.get(), fn.multica_api.profile.get()))
        self.assertEqual(self.general.read_bytes(), original)
        self.assertFalse(self.base.exists())
        self.assertFalse(self.state.exists())

    def _prepare_general_test(self):
        self.context.update(repository="github.com/org/repo", branch="dev")
        self.native.write_text(json.dumps(self.context), encoding="utf8")
        return history_file(self.home).with_name("general-notify-state.json")

    def test_general_preview_has_no_send_or_state_write(self):
        state = self._prepare_general_test()
        original = self.general.read_bytes()
        result = fn.configure_general(self.home, test=True, **self.io)
        self.assertEqual(result["test"]["status"], "dry_run")
        self.assertIn("验证", json.dumps(result["test"]["card"], ensure_ascii=False))
        self.assertEqual(result["test"]["mentions"], [])
        self.assertFalse(any("/im/v1/messages" in r["url"] for r in self.server.requests))
        self.assertFalse(state.exists())
        self.assertEqual(self.general.read_bytes(), original)

    def test_general_test_sends_marked_card_and_preserves_weekly_ledger(self):
        state = self._prepare_general_test()
        state.parent.mkdir()
        moment = datetime(2026, 12, 31, 6, tzinfo=timezone.utc)
        previous = {"at": int(moment.timestamp()), "event_type": "general_weekly", "reason": "项目汇总"}
        state.write_text(json.dumps({"version": 1, "sent": {"prior-week": previous}, "open_id_cache": {}}),
                         encoding="utf8")
        original = self.general.read_bytes()
        result = fn.configure_general(self.home, test=True, apply=True, now_fn=lambda: moment, **self.io)
        self.assertEqual(result["test"]["status"], "sent")
        self.assertTrue(result["test"]["state_saved"])
        self.assertEqual(result["test"]["mentions"], [])
        sent = [r for r in self.server.requests if "/im/v1/messages" in r["url"]]
        self.assertEqual(len(sent), 1)
        self.assertIn("【验证消息】", sent[0]["payload"]["content"])
        self.assertNotIn('<at ', sent[0]["payload"]["content"])
        ledger = fn.load_state(state)["sent"]
        self.assertEqual(ledger["prior-week"], previous)
        self.assertEqual(ledger[result["test"]["dedupe_key"]]["event_type"], "general_test")
        self.assertEqual(self.general.read_bytes(), original)
        self.assertNotIn("fixture", json.dumps(result))

    def test_general_test_requires_operator_before_sending(self):
        state = self._prepare_general_test()
        self.account = "someone-else"
        with self.assertRaisesRegex(ValueError, "原安装管理员"):
            fn.configure_general(self.home, test=True, apply=True, **self.io)
        self.assertFalse(any("/im/v1/messages" in r["url"] for r in self.server.requests))
        self.assertFalse(state.exists())

    def test_general_test_checks_persistence_before_sending(self):
        self._prepare_general_test()
        with mock.patch.object(fn, "save", side_effect=PermissionError("state denied")):
            with self.assertRaisesRegex(PermissionError, "state denied"):
                fn.configure_general(self.home, test=True, apply=True, **self.io)
        self.assertFalse(any("/im/v1/messages" in r["url"] for r in self.server.requests))

    def test_general_test_reports_sent_but_unconfirmed_receipt_without_retry(self):
        state = self._prepare_general_test()
        with mock.patch.object(fn.FeishuNotifier, "_record_sent", side_effect=PermissionError("receipt denied")):
            result = fn.configure_general(self.home, test=True, apply=True, **self.io)
        self.assertEqual(result["test"]["status"], "sent_state_unconfirmed")
        self.assertFalse(result["test"]["state_saved"])
        self.assertIn("请勿直接重发", result["test"]["error"])
        self.assertEqual(len([r for r in self.server.requests if "/im/v1/messages" in r["url"]]), 1)
        self.assertEqual(fn.load_state(state)["sent"], {})

    def test_general_test_cli_uses_the_dedicated_app_without_mutating_settings(self):
        import io
        state = self._prepare_general_test()
        original = self.general.read_bytes()
        output = io.StringIO()
        with (mock.patch.object(fn.multica_api, "cli", self.cli),
              mock.patch.object(fn, "_default_http_post", self.server.post),
              mock.patch.object(fn, "_default_http_get", self.get), mock.patch("sys.stdout", output)):
            self.assertEqual(fn.main(["--state-dir", str(self.home), "--general", "--test", "--apply"]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["test"]["status"], "sent")
        self.assertTrue(result["test"]["state_saved"])
        self.assertTrue(state.is_file())
        self.assertEqual(self.general.read_bytes(), original)

    def test_untrusted_native_context_cannot_select_general(self):
        (self.home / "team.json").write_text(json.dumps(self.context), encoding="utf8")
        self.native.unlink()
        self.assertIsNone(self.sender())
        for data in ("{", "{}", '{"agents":[]}', '{"agents":[{"role":"Generalbot"}]}'):
            self.native.write_text(data, encoding="utf8")
            self.assertIsNone(self.sender())
        self.assertFalse(self.server.requests)

    def test_identity_checked_before_contact_lookup_or_message_and_retried(self):
        sender = self.sender()
        self.bot_name = "mtw:General-other"
        self.assertEqual(self.notify(self.sender(dry_run=True))["status"], "dry_run")
        self.assertFalse(self.server.requests)
        self.assertEqual(self.identity_calls, 0)
        kwargs = dict(target_user_ids=["alice"], dedupe_key="a")
        self.assertEqual(self.notify(sender, **kwargs)["status"], "failed")
        with self.assertRaisesRegex(ValueError, "身份不符"):
            fn.configure(self.home, sync_members=True, apply=True, **self.io)
        self.assertTrue(all(r["url"].endswith("/internal") for r in self.server.requests))
        self.assertFalse(self.base.exists())
        self.assertFalse(self.state.exists())
        self.bot_name = "mtw:General-team"
        self.assertEqual(self.notify(sender, **kwargs)["status"], "sent")
        self.assertEqual(self.notify(sender, **kwargs)["status"], "skipped_dedupe")
        self.assertEqual(self.identity_calls, 3)

    def test_general_defaults_are_scoped_and_legacy_dict_ids_never_cross_apps(self):
        result = fn.configure(self.home, default_mentions=["ou_direct"], test=True, apply=True, **self.io)
        self.assertEqual(result["test"]["mentions"], ["ou_direct"])
        self.assertNotIn(self.app["app_id"], json.dumps(result))
        cfg = json.loads(self.base.read_text(encoding="utf8"))
        cfg["app"] = dict(self.app, app_id="issue-app")
        cfg["members"] = {"alice": {"open_id": "ou_issue", "open_ids": {"general-app": "ou_general"}}}
        cfg["default_mentions"].extend([{"open_id": "ou_issue"}, {"feishu_id": "ou_foreign"}])
        self.base.write_text(json.dumps(cfg), encoding="utf8")
        self.assertEqual(self.notify(self.sender())["mentions"], ["ou_direct", "ou_general"])
        self.general.unlink()
        self.assertEqual(self.notify(self.sender())["mentions"], ["ou_issue", "ou_foreign"])

    def test_unbind_invalidates_aliases_without_erasing_other_members_or_dedupe(self):
        self.notify(self.sender(), target_user_ids=["alice"], dedupe_key="keep")
        state = fn.load_state(self.state)
        state["open_id_cache"].update({"app:general-app:chat:oc_team:name:alice": "ou_old",
                                      "app:other:uid:alice": "ou_other", "app:general-app:uid:bob": "ou_bob"})
        self.state.write_text(json.dumps(state), encoding="utf8")
        previous = self.sender()
        fn.configure(self.home, unbind_members=["alice"], apply=True, **self.io)
        after = fn.load_state(self.state)
        self.assertEqual(after["sent"], state["sent"])
        self.assertEqual(after["open_id_cache"], {"app:general-app:uid:bob": "ou_bob"})
        self.notify(previous, target_user_ids=["bob"], dedupe_key="unrelated")
        self.assertEqual(fn.load_state(self.state)["open_id_cache"], after["open_id_cache"])
        self.assertEqual(self.notify(self.sender(dry_run=True), target_user_ids=["alice"])["mentions"], [])

    def test_rebind_uses_updated_contact_even_after_auto_resolution(self):
        self.assertEqual(self.notify(self.sender(), target_user_ids=["alice"])["mentions"], ["ou_old"])
        for spec, expected in (("email:new@example.org", "ou_new"), ("mobile:12345", "ou_mobile")):
            result = fn.configure(self.home, bind_members=["alice=" + spec], test_member="alice",
                                  test=True, apply=True, **self.io)
            self.assertEqual(result["test"]["mentions"], [expected])
        self.server.chat_members["oc_team"] = [dict(name="Alice", open_id="ou_old")]
        synced = fn.configure(self.home, sync_members=True, test=True, test_member="alice", apply=True, **self.io)
        self.assertEqual(synced["test"]["mentions"], ["ou_mobile"])


class FeishuNotifyUnitTests(unittest.TestCase):
    def test_non_actionable_legacy_posts_are_filtered_before_contact_lookup(self):
        server = FakeFeishuServer()
        sender = fn.FeishuNotifier({"enabled": True, "mode": "app"}, http_post=server.post)
        for kind, reason in (("need_human", "qa_reported_human"), ("need_human", "worker_reported_human:dev"),
                             ("need_human", "transition_human:dev:fail"), ("recovered", "intervention_recovered"),
                             ("system_block", "intervention_pending"), ("worker_alert", "worker_cooldown:quota"),
                             ("system_block", "silent_run:run"), ("general_patrol", "项目汇总"),
                             ("system_block", "auxiliary_stalled"), ("system_block", "qa_precheck_timeout"),
                             ("system_block", "github_check_pending"), ("system_block", "github_read_unavailable"),
                             ("system_block", "github_checks_unavailable"), ("system_block", "ci_infrastructure"),
                             ("system_block", "dispatch_failure"),
                             ("system_block", "mergeability_pending"), ("system_block", "unknown")):
            with self.subTest(reason=reason):
                result = sender.notify(event_type=kind, repository="r", branch="dev", reason=reason)
                self.assertEqual(result["status"], "suppressed")
        self.assertFalse(server.requests)

    def test_webhook_signature_and_card_mentions(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / fn.FEISHU_STATE_FILENAME
            server = FakeFeishuServer()
            now_dt = datetime(2026, 12, 19, 2, 0, 0, tzinfo=timezone.utc)
            cfg = {
                "enabled": True,
                "mode": "webhook",
                "webhook": {
                    "url": "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-1234",
                    "secret": "my-signing-secret",
                },
                "members": {
                    "lead-1": {"name": "TechLead", "open_id": "ou_lead_001"},
                    "dev-owner": {"name": "Alice", "open_id": "ou_alice_002"},
                },
                "multica_app_url": "https://app.multica.ai/ws",
            }
            notifier = fn.FeishuNotifier(cfg, state_path=state_path, http_post=server.post, now_fn=lambda: now_dt)
            res = notifier.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["lead-1", "dev-owner", "lead-1"],
                dedupe_key="need_human:scope:iss-1:ci_check_policy_human",
                issue={"id": "iss-1", "identifier": "DOK-42", "title": "Double click saves twice"},
                pr_number=99,
                pr_url="https://github.com/org/repo/pull/99",
                commit_sha=SHA_COMMIT,
                agent_name="mtw:Dev-alice",
            )
            self.assertEqual(res["status"], "sent")
            self.assertEqual(res["mode"], "webhook")
            self.assertEqual(res["mentions"], ["ou_lead_001", "ou_alice_002"])
            self.assertEqual(len(server.requests), 1)
            req = server.requests[0]["payload"]
            self.assertEqual(req["msg_type"], "interactive")
            ts = int(now_dt.timestamp())
            expected_sign = base64.b64encode(
                hmac.new(f"{ts}\nmy-signing-secret".encode("utf-8"), digestmod=hashlib.sha256).digest()
            ).decode("utf-8")
            self.assertEqual(req["timestamp"], str(ts))
            self.assertEqual(req["sign"], expected_sign)
            md = req["card"]["elements"][0]["content"]
            self.assertIn('<at id="ou_lead_001"></at>', md)
            self.assertIn('<at id="ou_alice_002"></at>', md)
            self.assertIn("DOK-42", md)
            self.assertIn("#99", md)
            # Action buttons for PR and Multica issue
            actions = req["card"]["elements"][1]["actions"]
            self.assertEqual(len(actions), 2)
            self.assertEqual(actions[0]["url"], "https://github.com/org/repo/pull/99")
            self.assertEqual(actions[1]["url"], "https://app.multica.ai/ws/issues/DOK-42")

            # Dedupe within window
            res2 = notifier.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["lead-1"],
                dedupe_key="need_human:scope:iss-1:ci_check_policy_human",
            )
            self.assertEqual(res2["status"], "skipped_dedupe")
            self.assertEqual(len(server.requests), 1)

            # After dedupe window expires, sends again
            later = now_dt + timedelta(seconds=fn.DEFAULT_DEDUPE_SECONDS + 10)
            notifier._now = lambda: later
            res3 = notifier.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["lead-1"],
                dedupe_key="need_human:scope:iss-1:ci_check_policy_human",
            )
            self.assertEqual(res3["status"], "sent")
            self.assertEqual(len(server.requests), 2)

    def test_app_mode_auto_resolves_open_id_from_workspace_member_email_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / fn.FEISHU_STATE_FILENAME
            server = FakeFeishuServer(email_to_open_id={"bob@example.com": "ou_bob_resolved"})

            def fake_cli(*args, **kwargs):
                if args[:3] == ("workspace", "member", "list"):
                    return [{"user_id": "uid-bob", "name": "Bob", "email": "bob@example.com"}]
                raise AssertionError(f"Unexpected CLI call: {args}")

            cfg = {
                "enabled": True,
                "mode": "auto",
                "app": {
                    "app_id": "cli_test_app",
                    "app_secret": "sec_test_app",
                    "chat_id": "oc_group_123",
                },
            }
            notifier = fn.FeishuNotifier(cfg, state_path=state_path, cli_fn=fake_cli, http_post=server.post)
            res = notifier.notify(
                event_type="manual_merge",
                repository="github.com/org/repo",
                branch="dev",
                reason="merge_policy_manual",
                target_user_ids=["uid-bob"],
                dedupe_key="manual_merge:k1",
            )
            self.assertEqual(res["status"], "sent")
            self.assertEqual(res["mode"], "app")
            self.assertEqual(res["mentions"], ["ou_bob_resolved"])
            # Token + batch_get_id + im/v1/messages
            self.assertEqual(len(server.requests), 3)
            send_req = server.requests[2]
            self.assertIn("receive_id_type=chat_id", send_req["url"])
            self.assertEqual(send_req["headers"]["Authorization"], "Bearer t-fake-token")
            self.assertEqual(send_req["payload"]["receive_id"], "oc_group_123")
            card = json.loads(send_req["payload"]["content"])
            self.assertIn('<at id="ou_bob_resolved"></at>', card["elements"][0]["content"])

            # Verify open_id was persisted in state cache; next instance skips batch_get_id
            notifier2 = fn.FeishuNotifier(cfg, state_path=state_path, cli_fn=fake_cli, http_post=server.post)
            res2 = notifier2.notify(
                event_type="manual_merge",
                repository="github.com/org/repo",
                branch="dev",
                reason="merge_policy_manual",
                target_user_ids=["uid-bob"],
                dedupe_key="manual_merge:k2",
            )
            self.assertEqual(res2["status"], "sent")
            self.assertEqual(res2["mentions"], ["ou_bob_resolved"])
            # Only token + im/v1/messages (no second batch_get_id call)
            self.assertEqual(len(server.requests), 5)
            self.assertNotIn("batch_get_id", server.requests[4]["url"])

    def test_fallback_to_tech_lead_and_optional_mention_all_and_env_redaction(self):
        server = FakeFeishuServer()
        with mock.patch.dict(os.environ, {"TEST_FEISHU_WH": "https://open.feishu.cn/open-apis/bot/v2/hook/abc12345"}):
            cfg = {
                "enabled": True,
                "mode": "webhook",
                "webhook": {"url": "env:TEST_FEISHU_WH", "secret": "rawsecret999"},
                "members": {"lead-1": {"name": "Lead", "open_id": "ou_lead"}},
                "fallback_mention_all": False,
            }
            redacted = fn.redact_config(cfg)
            self.assertEqual(redacted["webhook"]["url"], "env:TEST_FEISHU_WH")
            self.assertNotIn("rawsecret999", redacted["webhook"]["secret"])

            # Target unmapped -> falls back to tech_lead Feishu ID
            notifier = fn.FeishuNotifier(cfg, http_post=server.post)
            res = notifier.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["unknown-user"],
                fallback_user_ids=["lead-1"],
            )
            self.assertEqual(res["mentions"], ["ou_lead"])
            self.assertEqual(res["unmapped_mentions"], ["unknown-user"])

            # Neither target nor fallback mapped + fallback_mention_all=True -> @all
            cfg2 = copy.deepcopy(cfg)
            cfg2["members"] = {}
            cfg2["fallback_mention_all"] = True
            notifier2 = fn.FeishuNotifier(cfg2, http_post=server.post)
            res2 = notifier2.notify(
                event_type="system_block",
                repository="github.com/org/repo",
                branch="dev",
                reason="protection_paused",
                target_user_ids=["unknown-user"],
                fallback_user_ids=["lead-1"],
            )
            self.assertEqual(res2["mentions"], ["all"])
            card_md = server.requests[-1]["payload"]["card"]["elements"][0]["content"]
            self.assertIn('<at id="all"></at>', card_md)

    def test_rejects_plain_http_external_webhook(self):
        cfg = fn.normalize_config({"mode": "webhook", "webhook": {"url": "http://evil.example.com/hook"}})
        with self.assertRaisesRegex(ValueError, "https://"):
            fn.resolve_effective_mode(cfg)


class NativeDispatchFeishuIntegrationTests(unittest.TestCase):
    def _make_notifier(self, tmp, server, members=None, *, dry_run=False):
        cfg = {
            "enabled": True,
            "mode": "webhook",
            "webhook": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-9999"},
            "members": members or {
                "lead-1": {"name": "TechLead", "open_id": "ou_lead"},
                "owner-dev": {"name": "DevOwner", "open_id": "ou_dev_owner"},
                "owner-verify": {"name": "VerifyOwner", "open_id": "ou_verify_owner"},
                "admin-1": {"name": "Admin", "open_id": "ou_admin"},
                "human-creator": {"name": "PM", "open_id": "ou_pm"},
            },
        }
        return fn.FeishuNotifier(
            cfg,
            state_path=Path(tmp) / fn.FEISHU_STATE_FILENAME,
            http_post=server.post,
            dry_run=dry_run,
        )

    def _wire_agent_owners(self, io):
        owner_map = {
            "agent-qa": "owner-dev",
            "agent-dev": "owner-dev",
            "agent-review": "owner-dev",
            "agent-verify": "owner-verify",
        }
        for a in io.agents:
            a["owner_id"] = owner_map.get(a["id"], "admin-1")

    def test_only_current_explicit_actions_or_specific_decisions_trigger_issue_alerts(self):
        def action(reason, *, human=None, qa=None, pending=False, ticket="current"):
            meta = dict(mtw_ticket="current", mtw_human_action=human, mtw_qa_action=qa)
            return fn.intervention_action(reason, meta, ticket, qa_handoff=reason == "qa_reported_human",
                                          merge_pending=pending)

        dev, qa = "worker_reported_human:dev", "qa_reported_human"
        for raw in (None, "old:decision", "current:unknown", "current:access\nprivate", "current:workspace",
                    "current:environment", "current:art", "current:model", 42):
            self.assertIsNone(action(dev, human=raw, qa="current:decision"))
            self.assertIsNone(action(qa, qa=raw, human="current:decision"))
        self.assertIsNone(action(dev, human="old:decision", ticket="old"))
        self.assertIsNone(action(dev, human="current:billing"))
        self.assertIsNone(action(qa, qa="current:delivery"))
        for reason in ("transition_human:dev:fail", "unrecognized_worker_result", "unknown",
                       "infrastructure_retry_exhausted:run", "qa_exhausted_wait_fixture",
                       "qa_deploy_wait_exceeded", "deploy_workflow_failed", "ci_reject_budget_exhausted"):
            self.assertIsNone(action(reason, human="current:access", qa="current:billing"))
        for code in ("access", "decision", "git_identity", "delivery", "pr", "merge"):
            self.assertEqual(action("worker_reported_human:verify", human="current:" + code)[0], code)
        for code in ("identity", "billing", "access", "scope", "decision"):
            self.assertEqual(action(qa, qa="current:" + code)[0], code)
        self.assertEqual(action("worker_reported_human:verify", pending=True)[0], "merge")
        self.assertEqual(action("merge_request_outcome_unknown:run")[0], "merge")
        self.assertIn("关闭", action("ci_origin_now_green")[1])
        self.assertIn("授权", action("catalog_publish_denied")[1])

    def test_intervention_changed_before_delivery_does_not_send_or_change_issue(self):
        for change in ("done", "closed", "ticket", "notice", "label", "action", "unconsumed"):
            with self.subTest(change=change):
                cfg = make_config()
                io = FakeIO(cfg)
                ticket = "1700000000.abcdef.qa.agent-qa"
                notice = dict(id="a" * 32, reason="qa_reported_human", ticket=ticket, consume=True)
                item = io.add_issue(
                    "stale", status="in_progress", assignee="lead-1",
                    labels=[nd.EXPLORE_LABEL, nd.NEED_HUMAN_LABEL],
                    metadata=dict(mtw_native_scope=cfg["native_scope"], mtw_ticket=ticket,
                                  mtw_consumed=ticket, mtw_qa_action=ticket + ":access",
                                  **{nd.NOTICE_KEY: nd.compact_json(notice)}),
                )
                stale = copy.deepcopy(item)
                if change in ("done", "closed"):
                    item["status"] = change
                elif change == "ticket":
                    item["metadata"]["mtw_ticket"] = "new-ticket"
                elif change == "notice":
                    item["metadata"][nd.NOTICE_KEY] = nd.compact_json(dict(notice, id="b" * 32))
                elif change == "label":
                    item["labels"] = [lab for lab in item["labels"] if lab["name"] != nd.NEED_HUMAN_LABEL]
                elif change == "action":
                    item["metadata"]["mtw_qa_action"] = ticket + ":environment"
                else:
                    item["metadata"].pop("mtw_consumed")
                before = copy.deepcopy(item)
                notifier = mock.Mock()
                dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier)
                dispatcher._send_intervention(stale, notice)
                notifier.notify.assert_not_called()
                self.assertEqual(item, before)
                self.assertEqual(dispatcher.writes, 0)

    def test_need_human_mentions_tech_lead_and_worker_owner_and_is_fault_tolerant(self):
        cfg = make_config()
        io = FakeIO(cfg)
        self._wire_agent_owners(io)
        ticket = "1700000000.abcdef.dev.agent-dev"
        io.add_issue(
            "iss-1",
            status="in_progress",
            assignee="agent-dev",
            creator_id="agent-qa",
            labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:human",
                "mtw_human_action": f"{ticket}:access",
                "mtw_native_claim": json.dumps({"ticket": ticket, "agent": "agent-dev", "role": "dev", "run_id": "run-1", "state": "assigned"}),
            },
        )
        io.runs["iss-1"] = [{"id": "run-1", "agent_id": "agent-dev", "status": "completed"}]
        # Conflicting stage labels alone must not alert, even with a PR link.
        io.add_issue(
            "iss-conflict",
            status="in_review",
            creator_id="agent-qa",
            labels=["mtw:type:bug", "mtw:source:qabot", "mtw:review:pending", "mtw:verify:stage-1", "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_published": f"100.n1.verify.agent-verify:77:{SHA_COMMIT}:90.n0.verify.agent-verify",
            },
        )

        with tempfile.TemporaryDirectory() as tmp:
            server = FakeFeishuServer()
            notifier = self._make_notifier(tmp, server)
            report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual(report["exit_reason"], "completed")
            self.assertEqual(report["notifications"]["sent"], 1)
            self.assertEqual(len(server.requests), 1)
            self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(io.issues["iss-conflict"]))
            self.assertNotIn(nd.NOTICE_KEY, io.issues["iss-conflict"]["metadata"])
            md_bug = server.requests[0]["payload"]["card"]["elements"][0]["content"]
            self.assertIn('<at id="ou_lead"></at>', md_bug)
            self.assertIn('<at id="ou_dev_owner"></at>', md_bug)
            self.assertIn("缺少必要授权", md_bug)
            self.assertNotIn("worker_reported_human", md_bug)
            self.assertEqual(server.requests[0]["payload"]["card"]["header"]["title"]["content"], "[MTW] 请确认授权范围")
            dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier)
            notice = dict(reason="pr_identity_mismatch", ticket=None, id="b" * 32)
            io.issues["iss-conflict"]["metadata"][nd.NOTICE_KEY] = nd.compact_json(notice)
            dispatcher._send_intervention(io.issues["iss-conflict"], notice)
            card_conflict = server.requests[1]["payload"]["card"]
            md_conflict = card_conflict["elements"][0]["content"]
            self.assertIn('<at id="ou_lead"></at>', md_conflict)
            self.assertIn("请核实交付 PR", card_conflict["header"]["title"]["content"])
            self.assertIn("#77", md_conflict)
            self.assertEqual(card_conflict["elements"][1]["actions"][0]["url"], "https://github.com/org/repo/pull/77")

            # Verify Feishu outage NEVER breaks escalation or dispatch heartbeat
            io2 = FakeIO(cfg)
            self._wire_agent_owners(io2)
            io2.add_issue(
                "iss-2",
                status="in_progress",
                assignee="agent-dev",
                labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
                metadata={
                    "mtw_native_scope": cfg["native_scope"],
                    "mtw_ticket": ticket,
                    "mtw_result": f"{ticket}:human",
                    "mtw_human_action": f"{ticket}:decision",
                    "mtw_native_claim": json.dumps({"ticket": ticket, "agent": "agent-dev", "role": "dev", "run_id": "run-2", "state": "assigned"}),
                },
            )
            io2.runs["iss-2"] = [{"id": "run-2", "agent_id": "agent-dev", "status": "completed"}]
            failing_server = FakeFeishuServer(fail=True)
            notifier_fail = self._make_notifier(tmp, failing_server)
            report2 = nd.NativeDispatcher(cfg, mode="dev", io=io2, notifier=notifier_fail).run()
            self.assertEqual(report2["exit_reason"], "completed")
            self.assertEqual(report2["notifications"]["failed"], 1)
            self.assertIn("mtw:need-human", {lbl["name"] for lbl in io2.issues["iss-2"]["labels"]})
            self.assertEqual(io2.issues["iss-2"]["assignee_id"], "lead-1")
            self.assertIn("mtw_native_heartbeat", io2.issues["ctrl-1"]["metadata"])

    def test_manual_merge_notifies_on_manual_policy_and_missing_auto_grant_not_when_busy(self):
        cfg = make_config()
        cfg["merge_policy"] = "manual"
        io = FakeIO(cfg)
        self._wire_agent_owners(io)
        pub = f"100.n1.verify.agent-verify:42:{SHA_COMMIT}:90.n0.verify.agent-verify:80.n0.review.agent-review:70.n0.dev.agent-dev"
        io.add_issue(
            "iss-mm",
            status="in_review",
            labels=["mtw:type:bug", "mtw:source:qabot", "mtw:verify:ci", "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_pr": "42",
                "mtw_published": pub,
                "mtw_candidate": f"70.n0.dev.agent-dev:{SHA_BASE}:{SHA_COMMIT}:-:-:{SHA_TREE}",
                "mtw_native_wait": "ci",
                "mtw_ticket": "100.n1.verify.agent-verify",
                "mtw_consumed": "100.n1.verify.agent-verify",
            },
        )
        pr_view = {
            "number": 42,
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": SHA_COMMIT,
            "headRefName": "fix/issue-iss-mm",
            "baseRefName": "dev",
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "mergeCommit": None,
        }
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_BASE}},
            ("pr", "view"): pr_view,
            ("pr", "checks"): [{"name": "Skill validation", "state": "SUCCESS"}],
        }

        with tempfile.TemporaryDirectory() as tmp:
            server = FakeFeishuServer()
            notifier = self._make_notifier(tmp, server)
            r1 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual(r1["notifications"]["sent"], 1)
            md = server.requests[0]["payload"]["card"]["elements"][0]["content"]
            self.assertIn('<at id="ou_lead"></at>', md)
            self.assertIn("#42", md)
            self.assertIn("merge_policy_manual", md)

            # Second pass for same PR & commit SHA is deduped
            r2 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual(r2["notifications"]["skipped_dedupe"], 1)
            self.assertEqual(len(server.requests), 1)

            # Auto merge mode with busy authorized Verify -> must NOT spam manual_merge
            cfg_auto = make_config()
            cfg_auto["merge_policy"] = "auto"
            io_busy = FakeIO(cfg_auto)
            self._wire_agent_owners(io_busy)
            pub43 = f"100.n1.verify.agent-verify:43:{SHA_COMMIT}:90.n0.verify.agent-verify:80.n0.review.agent-review:70.n0.dev.agent-dev"
            io_busy.add_issue(
                "iss-mm",
                status="in_review",
                labels=["mtw:type:bug", "mtw:source:qabot", "mtw:verify:ci", "mtw:attempt:0"],
                metadata={
                    "mtw_native_scope": cfg_auto["native_scope"],
                    "mtw_pr": "43",
                    "mtw_published": pub43,
                    "mtw_candidate": f"70.n0.dev.agent-dev:{SHA_BASE}:{SHA_COMMIT}:-:-:{SHA_TREE}",
                    "mtw_native_wait": "ci",
                    "mtw_ticket": "100.n1.verify.agent-verify",
                    "mtw_consumed": "100.n1.verify.agent-verify",
                },
            )
            io_busy.gh_responses = {
                "git/ref/heads/dev": {"object": {"sha": SHA_BASE}},
                ("pr", "view"): dict(pr_view, number=43),
                ("pr", "checks"): [{"name": "Skill validation", "state": "SUCCESS"}],
            }
            io_busy.agent_tasks["agent-verify"] = [
                {"id": f"t-{i}", "issue_id": f"other-{i}", "status": "running"} for i in range(3)
            ]
            r_busy = nd.NativeDispatcher(cfg_auto, mode="dev", io=io_busy, notifier=notifier).run()
            self.assertEqual(r_busy["notifications"]["sent"], 0)

            # Auto merge mode with NO merge-authorized Verify -> MUST notify manual_merge with deliverer owner
            io_noauth = FakeIO(cfg_auto)
            self._wire_agent_owners(io_noauth)
            for a in io_noauth.agents:
                if a["id"] == "agent-verify":
                    a["instructions"] = a["instructions"].replace("MTW_VERIFY_MERGE allow", "MTW_VERIFY_MERGE deny")
            pub44 = f"100.n1.verify.agent-verify:44:{SHA_COMMIT}:90.n0.verify.agent-verify:80.n0.review.agent-review:70.n0.dev.agent-dev"
            io_noauth.add_issue(
                "iss-mm",
                status="in_review",
                labels=["mtw:type:bug", "mtw:source:qabot", "mtw:verify:ci", "mtw:attempt:0"],
                metadata={
                    "mtw_native_scope": cfg_auto["native_scope"],
                    "mtw_pr": "44",
                    "mtw_published": pub44,
                    "mtw_candidate": f"70.n0.dev.agent-dev:{SHA_BASE}:{SHA_COMMIT}:-:-:{SHA_TREE}",
                    "mtw_native_wait": "ci",
                    "mtw_ticket": "100.n1.verify.agent-verify",
                    "mtw_consumed": "100.n1.verify.agent-verify",
                },
            )
            io_noauth.gh_responses = {
                "git/ref/heads/dev": {"object": {"sha": SHA_BASE}},
                ("pr", "view"): dict(pr_view, number=44),
                ("pr", "checks"): [{"name": "Skill validation", "state": "SUCCESS"}],
            }
            r_noauth = nd.NativeDispatcher(cfg_auto, mode="dev", io=io_noauth, notifier=notifier).run()
            self.assertEqual(r_noauth["notifications"]["sent"], 1)
            md_noauth = server.requests[-1]["payload"]["card"]["elements"][0]["content"]
            self.assertIn("no_authorized_auto_merge_verify", md_noauth)
            self.assertIn('<at id="ou_lead"></at>', md_noauth)
            self.assertIn('<at id="ou_verify_owner"></at>', md_noauth)

    def test_system_block_protection_pause_and_invalid_work_window(self):
        cfg = make_config()
        cfg["owner"] = "admin-1"
        io = FakeIO(cfg)
        io.ap_runs["ap-dev"] = [{"id": "r-q", "autopilot_id": "ap-dev", "status": "failed", "failure_reason": "provider usage limit exceeded", "created_at": "2026-12-18T11:50:00Z"}]

        with tempfile.TemporaryDirectory() as tmp:
            server = FakeFeishuServer()
            notifier = self._make_notifier(tmp, server)
            report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual(report["exit_reason"], "protection_paused")
            self.assertEqual(report["notifications"]["sent"], 1)
            md = server.requests[0]["payload"]["card"]["elements"][0]["content"]
            self.assertIn('<at id="ou_admin"></at>', md)
            self.assertIn('<at id="ou_lead"></at>', md)
            self.assertIn("protection_paused", md)

            # Invalid work window on CONTROL
            io2 = FakeIO(cfg)
            io2.issues["ctrl-1"]["metadata"][WORK_WINDOW_KEY] = "{broken json"
            report2 = nd.NativeDispatcher(cfg, mode="dev", io=io2, notifier=notifier).run()
            self.assertEqual(report2["exit_reason"], "invalid_work_window")
            self.assertEqual(report2["notifications"]["sent"], 1)
            self.assertIn("invalid_work_window", server.requests[-1]["payload"]["card"]["elements"][0]["content"])

    def test_worker_cooldown_is_quiet_but_offline_pool_alerts(self):
        cfg = make_config()
        io = FakeIO(cfg)
        self._wire_agent_owners(io)
        # The waiting issue can resume after the Dev worker's automatic cooldown.
        ticket = "1700000000.abcdef.dev.agent-dev"
        io.add_issue(
            "iss-q",
            status="in_progress",
            assignee="agent-dev",
            labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:quota",
                "mtw_native_claim": json.dumps({"ticket": ticket, "agent": "agent-dev", "role": "dev", "run_id": "run-q", "state": "assigned"}),
            },
        )
        io.runs["iss-q"] = [{"id": "run-q", "agent_id": "agent-dev", "status": "completed"}]
        io.add_issue(
            "iss-wait",
            status="todo",
            labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )

        with tempfile.TemporaryDirectory() as tmp:
            server = FakeFeishuServer()
            notifier = self._make_notifier(tmp, server)
            report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual(report["exit_reason"], "completed")
            self.assertEqual(server.requests, [])
            self.assertIn("mtw_cooldown.agent-dev", io.issues["ctrl-1"]["metadata"])

            # Runtime offline with waiting Todo -> triggers all_workers_unavailable
            io_off = FakeIO(cfg)
            self._wire_agent_owners(io_off)
            io_off.runtimes[0]["status"] = "offline"
            io_off.add_issue(
                "iss-wait2",
                status="todo",
                labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
                metadata={"mtw_native_scope": cfg["native_scope"]},
            )
            r_off = nd.NativeDispatcher(cfg, mode="dev", io=io_off, notifier=notifier).run()
            reasons_off = [ev["reason"] for ev in r_off["notifications"]["events"]]
            self.assertIn("all_workers_unavailable", reasons_off)
            md = server.requests[0]["payload"]["card"]["elements"][0]["content"]
            self.assertIn('<at id="ou_dev_owner"></at>', md)
            self.assertIn('<at id="ou_lead"></at>', md)

    def test_silent_run_threshold_is_recorded_without_alerting(self):
        cfg = make_config()
        ticket = "1700000000.abcdef.dev.agent-dev"

        def run_with_age(age_seconds):
            io = FakeIO(cfg)
            self._wire_agent_owners(io)
            started_iso = (io.now() - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
            io.add_issue(
                "iss-long",
                status="in_progress",
                assignee="agent-dev",
                labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
                metadata={
                    "mtw_native_scope": cfg["native_scope"],
                    "mtw_ticket": ticket,
                    "mtw_native_claim": json.dumps({
                        "ticket": ticket, "agent": "agent-dev", "role": "dev",
                        "run_id": "run-long-1", "state": "assigned",
                    }),
                },
            )
            io.runs["iss-long"] = [{
                "id": "run-long-1", "agent_id": "agent-dev", "status": "running", "started_at": started_iso,
            }]
            with tempfile.TemporaryDirectory() as tmp:
                server = FakeFeishuServer()
                notifier = self._make_notifier(tmp, server)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
                return report, server.requests

        # 45 minutes, 2 hours and 239 minutes must NOT fire silent_run alert (threshold is 14400s / 4h)
        for quiet_age in (2701, 7320, 14340):
            report, reqs = run_with_age(quiet_age)
            self.assertEqual(report["blocked"], [])
            self.assertEqual(reqs, [])

        # Past 4 hours the running task remains visible in the local report.
        report, reqs = run_with_age(14520)
        self.assertEqual(report["blocked"], [{"id": "iss-long", "reason": "silent_run:run-long-1"}])
        self.assertEqual(reqs, [])
        self.assertEqual(report["notifications"]["events"], [])

        # Fallback: even legacy event_type="system_block" with silent_run reason renders soft orange card
        legacy_card = fn.build_card(
            event_type="system_block",
            repository="github.com/org/repo",
            branch="dev",
            reason="silent_run:run-legacy",
            mentions=[],
            unmapped_names=[],
        )
        self.assertEqual(legacy_card["header"]["template"], "orange")
        self.assertIn("长耗时提醒", legacy_card["header"]["title"]["content"])

    def test_patrol_card_formatting_truncation_and_legacy_list_fallback(self):
        # Structured sections: bold title, indented list, 4-space nested list, escapes angle brackets & newlines
        card = fn.build_card(
            event_type="general_patrol",
            repository="github.com/org/repo",
            branch="dev",
            reason="项目汇总",
            mentions=[],
            unmapped_names=[],
            agent_name="Generalbot",
            action_hint="请在 Multica 核对原单和运行记录",
            details={
                "sections": [
                    {
                        "title": "工单风险",
                        "items": [
                            {
                                "text": "人工介入：1 项\n（DOKI-1）",
                                "children": ["<at id=\"all\"> 不可注入"],
                            },
                        ],
                    },
                ],
            },
        )
        self.assertEqual(card["elements"][1], {"tag": "hr"})
        sec_md = card["elements"][2]["content"]
        self.assertEqual(
            sec_md,
            "**工单风险**\n- 人工介入：1 项 （DOKI-1）\n    - ＜at id=\"all\"＞ 不可注入",
        )

        # Oversized structured patrol card truncates cleanly within Feishu budget
        huge_sections = [
            {"title": f"段落 {i}", "items": ["x" * 700 for _ in range(5)]}
            for i in range(10)
        ]
        trunc_card = fn.build_card(
            event_type="general_patrol",
            repository="github.com/org/repo",
            branch="dev",
            reason="项目汇总",
            mentions=[],
            unmapped_names=[],
            details={"sections": huge_sections},
        )
        total_len = sum(len(e.get("content", "")) for e in trunc_card["elements"])
        self.assertLessEqual(total_len, 18500)
        self.assertIn("内容过长已截断", str(trunc_card["elements"]))

        # Legacy flat list details still render without error
        legacy_patrol = fn.build_card(
            event_type="general_patrol",
            repository="github.com/org/repo",
            branch="dev",
            reason="项目汇总",
            mentions=[],
            unmapped_names=[],
            details=["当前巡检 1 个节点"],
        )
        self.assertIn("- 当前巡检 1 个节点", legacy_patrol["elements"][0]["content"])

    def test_simultaneous_silent_runs_remain_quiet(self):
        cfg = make_config()
        io = FakeIO(cfg)
        self._wire_agent_owners(io)
        started_iso = (io.now() - timedelta(seconds=14520)).isoformat().replace("+00:00", "Z")
        for n in (1, 2):
            ticket = f"170000000{n}.abcdef.dev.agent-dev"
            io.add_issue(
                f"iss-long-{n}",
                status="in_progress",
                assignee="agent-dev",
                labels=["mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"],
                metadata={
                    "mtw_native_scope": cfg["native_scope"],
                    "mtw_ticket": ticket,
                    "mtw_native_claim": json.dumps({
                        "ticket": ticket, "agent": "agent-dev", "role": "dev",
                        "run_id": f"run-long-{n}", "state": "assigned",
                    }),
                },
            )
            io.runs[f"iss-long-{n}"] = [{
                "id": f"run-long-{n}", "agent_id": "agent-dev", "status": "running", "started_at": started_iso,
            }]
        with tempfile.TemporaryDirectory() as tmp:
            server = FakeFeishuServer()
            notifier = self._make_notifier(tmp, server)
            report = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual({b["reason"] for b in report["blocked"]}, {"silent_run:run-long-1", "silent_run:run-long-2"})
            self.assertEqual(server.requests, [])
            health = json.loads(io.issues[cfg["control_issue"]]["metadata"]["mtw_native_health"])
            self.assertEqual(health["notifications"]["sent"], 0)

            # When run-long-1 finishes and only run-long-2 remains stalled, run-long-2 must NOT re-alert.
            io.issues["iss-long-1"]["status"] = "done"
            report2 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=notifier).run()
            self.assertEqual(server.requests, [])
            self.assertEqual(report2["notifications"]["events"], [])


class FeishuCliHealthAndCleanupTests(unittest.TestCase):
    def test_cli_preview_apply_bind_sync_test_and_gitignore_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            home = root / ".multica" / "cache" / "proj"
            home.mkdir(parents=True)
            (home / ".gitignore").write_text("native.json\n", encoding="utf-8")
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "tech_lead": "uid-lead",
                "owner": "uid-lead",
                "repository": "github.com/org/repo",
                "branch": "dev",
                "dispatch": "agent-disp",
            }), encoding="utf-8")

            ws_members = [
                {"user_id": "uid-lead", "name": "张三", "email": "zhangsan@example.com", "role": "admin"},
                {"user_id": "uid-dev", "name": "李四", "email": "lisi@example.com"},
            ]

            def fake_cli(*args, **kwargs):
                if args[:3] == ("user", "profile", "get"):
                    return {"id": ws_members[0]["user_id"]}
                if args[:3] == ("workspace", "member", "list"):
                    return ws_members
                if args[:2] == ("agent", "get"):
                    return {"id": "agent-disp", "instructions": f"MTW_NATIVE_DISPATCHER 1\n{FEISHU_NOTIFY_MARKER}"}
                raise AssertionError(f"Unexpected cli: {args}")

            server = FakeFeishuServer(email_to_open_id={"zhangsan@example.com": "ou_zs", "lisi@example.com": "ou_ls"})

            # Preview mode does NOT write file and masks secrets
            preview = fn.configure(
                home,
                mode="webhook",
                webhook_url="https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-9999",
                webhook_secret="topsecret123",
                bind_members=["张三=ou_zs"],
                apply=False,
                cli_fn=fake_cli,
                http_post=server.post,
            )
            self.assertFalse((home / fn.FEISHU_CONFIG_FILENAME).exists())
            self.assertEqual(preview["dispatch_support"], "feishu_notify_marker")
            self.assertNotIn("secret-token-9999", preview["config"]["webhook"]["url"])
            self.assertNotIn("topsecret123", preview["config"]["webhook"]["secret"])

            # Apply in app mode with --sync-members resolves open_ids and updates .gitignore
            applied = fn.configure(
                home,
                mode="app",
                app_id="cli_app_1",
                app_secret="cli_secret_9876",
                chat_id="oc_chat_1",
                sync_members=True,
                apply=True,
                cli_fn=fake_cli,
                http_post=server.post,
                http_get=server.get,
            )
            self.assertTrue((home / fn.FEISHU_CONFIG_FILENAME).exists())
            self.assertEqual(applied["sync"]["resolved_open_ids"], 2)
            self.assertEqual(applied["config"]["members"]["uid-lead"]["open_id"], "ou_zs")
            self.assertEqual(applied["config"]["members"]["uid-dev"]["open_id"], "ou_ls")
            gitignore_text = (home / ".gitignore").read_text(encoding="utf-8")
            self.assertIn(fn.FEISHU_CONFIG_FILENAME, gitignore_text)
            self.assertIn(fn.FEISHU_STATE_FILENAME, gitignore_text)

            # --test without --apply is dry_run (no message sent)
            req_before = len(server.requests)
            dry_test = fn.configure(home, test=True, apply=False, cli_fn=fake_cli, http_post=server.post)
            self.assertEqual(dry_test["test"]["status"], "dry_run")
            self.assertEqual(len(server.requests), req_before)

            # --test with --apply sends real Feishu card
            real_test = fn.configure(home, test=True, apply=True, cli_fn=fake_cli, http_post=server.post)
            self.assertEqual(real_test["test"]["status"], "sent")
            self.assertEqual(real_test["test"]["mentions"], ["ou_zs"])

            # cleanup.safe_home permits feishu-notify.json and feishu-notify-state.json
            self.assertEqual(cleanup.safe_home(home, repo), home.resolve())

    def test_native_health_protect_apply_sends_feishu_system_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            state = {
                "workspace": "ws-1",
                "project": "proj-1",
                "tech_lead": "uid-lead",
                "owner": "uid-admin",
                "repository": "github.com/org/repo",
                "branch": "dev",
                "workflow_version": 3,
                "control_issue": "ctrl-1",
                "autopilot_id": "ap-dev",
                "qa_autopilot_id": "ap-qa",
                "ci_autopilot_id": "ap-ci",
                "agents": [{
                    "agent_id": "ag-disp",
                    "agent_name": "mtw:Dispatch-u",
                    "role": "Dispatchbot",
                }],
                "bindings": {"mtw:Dispatch-u": "rt-1"},
            }
            (home / "native.json").write_text(json.dumps(state), encoding="utf-8")
            server = FakeFeishuServer()
            notifier = fn.FeishuNotifier(
                {
                    "enabled": True,
                    "mode": "webhook",
                    "webhook": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/health-hook"},
                    "members": {
                        "uid-admin": {"name": "Admin", "open_id": "ou_admin"},
                        "uid-lead": {"name": "Lead", "open_id": "ou_lead"},
                    },
                },
                state_path=home / fn.FEISHU_STATE_FILENAME,
                http_post=server.post,
            )
            sc = scope_digest(state)
            ap_status = {"ap-dev": "active", "ap-qa": "active", "ap-ci": "active"}
            ctrl_meta = {"mtw_native_scope": sc, "mtw_dispatcher_id": "ag-disp"}

            def fake_cli(*args, **kwargs):
                if args[:3] == ("workspace", "member", "list"):
                    return [{"user_id":"uid-admin", "role":"admin"}]
                if args[:3] == ("user", "profile", "get"):
                    return {"id": "uid-admin"}
                if args[:2] == ("agent", "get"):
                    return {
                        "id": "ag-disp",
                        "name": "mtw:Dispatch-u",
                        "owner_id": "uid-admin",
                        "runtime_id": "rt-1",
                        "instructions": "MTW_NATIVE_DISPATCH_GUARDS 1",
                    }
                if args[:2] == ("issue", "get"):
                    return {"id": "ctrl-1", "project_id": "proj-1", "status": "cancelled",
                            "description": f"MTW_NATIVE_CONTROL {sc}", "metadata": dict(ctrl_meta)}
                if args[:3] == ("issue", "metadata", "set"):
                    k = args[args.index("--key") + 1]
                    v = args[args.index("--value") + 1]
                    ctrl_meta[k] = v
                    return {"ok": True}
                if args[:2] == ("autopilot", "update"):
                    ap_status[args[2]] = args[args.index("--status") + 1]
                    return {"ok": True}
                if args[:2] == ("autopilot", "get"):
                    return {"autopilot": {"id": args[2], "status": ap_status[args[2]]}}
                raise AssertionError(f"Unexpected cli: {args}")

            with (
                mock.patch.object(native_health, "check_scope"),
                mock.patch.object(native_health, "cli", side_effect=fake_cli),
                mock.patch.object(native_health, "matches_scope", return_value=True),
                mock.patch.object(native_health, "matches_control", return_value=True),
                mock.patch.object(native_health, "plan_rules", side_effect=lambda *a, **k: {
                    **{
                        lane: {"id": f"ap-{lane}", "data": {"autopilot": {"id": f"ap-{lane}", "status": ap_status[f"ap-{lane}"]}}}
                        for lane in ("dev", "qa", "ci")
                    },
                    "scan": {"id": None, "data": None},
                }),
                mock.patch.object(native_health, "execution_history", side_effect=lambda c, ap_id: (
                    [{"id": "r-1", "status": "failed", "failure_reason": "quota exhausted", "created_at": "2026-12-18T11:00:00Z"}]
                    if ap_id == "ap-dev" else []
                )),
            ):
                summary = native_health.inspect(home, protect=True, apply=True, notifier=notifier)
                self.assertEqual(summary["status"], "paused")
                self.assertEqual(summary["feishu_notification"]["status"], "sent")
                self.assertEqual(len(server.requests), 1)
                md = server.requests[0]["payload"]["card"]["elements"][0]["content"]
                self.assertIn('<at id="ou_admin"></at>', md)
                self.assertIn('<at id="ou_lead"></at>', md)
                self.assertIn("native_health_protection_pause", md)

    def test_dispatch_template_declares_feishu_notify_marker(self):
        tpl = instructions.template("multica-dispatchbot-coordinator")
        self.assertIn(FEISHU_NOTIFY_MARKER, tpl.splitlines())

    def test_discover_chats_chat_name_group_member_sync_and_setup_guide(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".multica" / "cache" / "proj"
            home.mkdir(parents=True)
            (home / ".gitignore").write_text("native.json\n", encoding="utf-8")
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "tech_lead": "uid-li",
                "owner": "uid-li",
                "repository": "github.com/org/repo",
                "branch": "dev",
                "agents": [
                    {"role": "Dispatchbot", "agent_name": "mtw:Dispatch-u", "agent_id": "ag-d"},
                    {"role": "Issuebot", "agent_name": "mtw:Issue-u", "agent_id": "ag-i"},
                ],
            }), encoding="utf-8")

            # Unconfigured guidance points specifically to mtw:Issue-u and --setup-guide
            g0 = fn.setup_guidance(home)
            self.assertFalse(g0["configured"])
            self.assertEqual(g0["issuebot_name"], "mtw:Issue-u")
            self.assertIn("mtw:Issue-u", g0["summary_line"])
            self.assertIn("--setup-guide", g0["summary_line"])

            ws_members = [{"user_id": "uid-li", "name": "李勇刚", "email": "personal@gmail.com", "role": "admin"}]

            def fake_cli(*args, **kwargs):
                if args[:3] == ("user", "profile", "get"):
                    return {"id": ws_members[0]["user_id"]}
                if args[:3] == ("workspace", "member", "list"):
                    return ws_members
                if args[:2] == ("agent", "get"):
                    return {"id": "ag-d", "instructions": f"MTW_NATIVE_DISPATCHER 1\n{FEISHU_NOTIFY_MARKER}"}
                raise AssertionError(f"Unexpected cli: {args}")

            server = FakeFeishuServer(
                chats=[{"chat_id": "oc_mtw_1", "name": "mtw", "description": ""}],
                chat_members={
                    "oc_mtw_1": [
                        {"name": "李勇刚", "open_id": "ou_li_issuebot"},
                        {"name": "唐金山", "open_id": "ou_tang_issuebot"},
                    ]
                },
            )

            # --discover-chats + --chat-name + --sync-members matches group member by name even when email differs
            res = fn.configure(
                home,
                mode="app",
                app_id="cli_issuebot",
                app_secret="sec_issuebot",
                chat_name="mtw",
                discover_chats=True,
                sync_members=True,
                apply=True,
                cli_fn=fake_cli,
                http_post=server.post,
                http_get=server.get,
            )
            self.assertEqual(res["selected_chat"]["chat_id"], "oc_mtw_1")
            self.assertEqual(res["config"]["app"]["chat_id"], "oc_mtw_1")
            self.assertEqual(res["config"]["members"]["uid-li"]["open_id"], "ou_li_issuebot")
            self.assertEqual(res["sync"]["resolved_open_ids"], 1)
            self.assertEqual(res["sync"]["unmatched_group_members"], [{"name": "唐金山", "open_id": "ou_tang_issuebot"}])

            # Configured guidance now reports configured=True
            g1 = fn.setup_guidance(home)
            self.assertTrue(g1["configured"])
            self.assertEqual(g1["effective_mode"], "app")
            self.assertEqual(g1["chat_id"], "oc_mtw_1")
            self.assertEqual(g1["bound_members"], 1)

            # Interactive --setup-guide walks through app mode selection and group picker
            (home / fn.FEISHU_CONFIG_FILENAME).unlink()
            answers = iter(["1", "cli_issuebot", "1", "y"])
            secrets = iter(["sec_issuebot"])
            out_lines = []
            guided = fn.run_setup_guide(
                home,
                input_fn=lambda prompt="": next(answers),
                secret_fn=lambda prompt="": next(secrets),
                cli_fn=fake_cli,
                http_post=server.post,
                http_get=server.get,
                output_fn=out_lines.append,
            )
            self.assertTrue(guided["configured"])
            self.assertEqual(guided["config"]["app"]["chat_id"], "oc_mtw_1")
            self.assertEqual(guided["config"]["members"]["uid-li"]["open_id"], "ou_li_issuebot")
            self.assertTrue(any("mtw:Issue-u" in line for line in out_lines))
            self.assertTrue(any("唐金山" in line for line in out_lines))

            # Unknown --chat-name raises clear error listing available groups
            with self.assertRaisesRegex(ValueError, "未找到飞书群"):
                fn.configure(
                    home,
                    mode="app",
                    app_id="cli_issuebot",
                    app_secret="sec_issuebot",
                    chat_name="nonexistent",
                    cli_fn=fake_cli,
                    http_post=server.post,
                    http_get=server.get,
                )

    def test_work_window_event_toggle_and_announcement_mentions(self):
        server = FakeFeishuServer()
        cfg = {
            "enabled": True,
            "mode": "webhook",
            "webhook": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/ww-hook"},
            "default_mentions": ["ou_default"],
            "fallback_mention_all": True,
            "members": {"u1": {"name": "Alice", "open_id": "ou_alice"}},
        }
        default_sender = fn.FeishuNotifier(cfg, http_post=server.post)
        self.assertEqual(default_sender.notify(event_type="work_window", repository="r", branch="dev",
                                               reason="work_window_expired_draining")["status"], "event_disabled")
        self.assertEqual(server.requests, [])
        cfg["events"] = {"work_window": True}
        notifier = fn.FeishuNotifier(cfg, http_post=server.post)
        res = notifier.notify(
            event_type="work_window",
            repository="github.com/org/repo",
            branch="dev",
            reason="work_window_expired_draining",
            details=["**窗口运行**：10 小时"],
        )
        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["mentions"], [])
        card = server.requests[-1]["payload"]["card"]
        self.assertEqual(card["header"]["template"], "orange")
        self.assertNotIn("相关人员", card["elements"][0]["content"])

        # Explicit route still allows opting into @mentions for work_window
        cfg_routed = copy.deepcopy(cfg)
        cfg_routed["routes"] = {"work_window": ["u1"]}
        notifier_routed = fn.FeishuNotifier(cfg_routed, http_post=server.post)
        res2 = notifier_routed.notify(
            event_type="work_window",
            repository="github.com/org/repo",
            branch="dev",
            reason="work_window_drain_paused",
            route="work_window",
        )
        self.assertEqual(res2["status"], "sent")
        self.assertEqual(res2["mentions"], ["ou_alice"])
        self.assertIn('<at id="ou_alice"></at>', server.requests[-1]["payload"]["card"]["elements"][0]["content"])

    def test_flush_state_prunes_malformed_timestamps_and_token_expire_respects_short_ttl(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "feishu-notify-state.json"
            state_path.write_text(json.dumps({
                "version": 1,
                "sent": {"corrupt": {"at": None, "event_type": "need_human"}},
                "open_id_cache": {},
            }), encoding="utf-8")
            server = FakeFeishuServer()
            cfg = {
                "enabled": True,
                "mode": "webhook",
                "webhook": {"url": "https://open.feishu.cn/open-apis/bot/v2/hook/prune-hook"},
            }
            notifier = fn.FeishuNotifier(cfg, state_path=state_path, http_post=server.post)
            res = notifier.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                dedupe_key="valid-key",
            )
            self.assertEqual(res["status"], "sent")
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn("corrupt", saved["sent"])
            self.assertIn("valid-key", saved["sent"])

        # Short expire (30s) must not be clamped up to 180s and reused past expiry.
        calls = []

        def post_short_token(url, payload, headers=None, timeout=15):
            calls.append(url)
            return 200, {"code": 0, "tenant_access_token": f"tok-{len(calls)}", "expire": 30}

        notifier2 = fn.FeishuNotifier({"enabled": True, "mode": "app"}, http_post=post_short_token)
        creds = {"base_url": "https://open.feishu.cn", "app_id": "cli_x", "app_secret": "sec_x"}
        t1 = notifier2._get_tenant_access_token(creds)
        t2 = notifier2._get_tenant_access_token(creds)
        self.assertEqual((t1, t2), ("tok-1", "tok-2"))

    def test_dpapi_encrypt_decrypt_roundtrip_on_windows(self):
        if sys.platform != "win32":
            self.skipTest("Windows DPAPI only")
        enc = fn.dpapi_encrypt("super-secret-app-token")
        self.assertTrue(enc.startswith("dpapi:"))
        self.assertEqual(fn.dpapi_decrypt(enc), "super-secret-app-token")

    def test_configure_general_validates_sender_rejects_env_and_redacts_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "owner": "operator",
                "agents": [{"role": "Generalbot", "agent_name": "mtw:General-alice-pc"}],
            }), encoding="utf-8")

            def operator(*args):
                if args == ("user", "profile", "get"):
                    return {"id": "operator"}
                self.assertEqual(args, ("workspace", "member", "list"))
                return [{"user_id": "operator", "role": "admin"}]

            def fake_post(url, payload, headers=None, timeout=15):
                return 200, {"code": 0, "tenant_access_token": "tok-gen", "expire": 7200}

            def fake_get_ok(url, headers=None, timeout=15):
                return 200, {"code": 0, "bot": {"app_name": "mtw:General-alice-pc"}}

            def fake_get_wrong(url, headers=None, timeout=15):
                return 200, {"code": 0, "bot": {"app_name": "mtw:Issue-alice-pc"}}

            with self.assertRaises(ValueError):
                fn.configure_general(home, enable=True, app_id="cli_gen", app_secret="env:SECRET", chat_id="oc_1", apply=True)

            with self.assertRaises(ValueError):
                fn.configure_general(
                    home, enable=True, app_id="cli_gen", app_secret="raw-secret", chat_id="oc_1",
                    apply=True, cli_fn=operator, http_post=fake_post, http_get=fake_get_wrong,
                )
            self.assertFalse((home / "general-feishu-notify.json").exists())

            preview = fn.configure_general(
                home, enable=True, app_id="cli_gen1234", app_secret="raw-secret", chat_id="oc_1",
                apply=False, http_post=fake_post, http_get=fake_get_ok,
            )
            self.assertTrue(preview["verified_general_sender"])
            self.assertFalse((home / "general-feishu-notify.json").exists())
            self.assertNotIn("raw-secret", json.dumps(preview))

            applied = fn.configure_general(
                home, enable=True, app_id="cli_gen1234", app_secret="raw-secret", chat_id="oc_1",
                apply=True, cli_fn=operator, http_post=fake_post, http_get=fake_get_ok,
            )
            self.assertTrue(applied["configured"])
            self.assertTrue(applied["verified_general_sender"])
            saved = json.loads((home / "general-feishu-notify.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["app"]["chat_id"], "oc_1")
            if sys.platform == "win32":
                self.assertTrue(saved["app"]["app_secret"].startswith("dpapi:"))
                self.assertEqual(fn.dpapi_decrypt(saved["app"]["app_secret"]), "raw-secret")

            # Also accept Feishu's 32-char truncation inside " - <suffix>" (e.g. 30-char agent_name + " -").
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "agents": [{"role": "Generalbot", "agent_name": "mtw:General-raptoravis-pc-work"}],
            }), encoding="utf-8")

            def fake_get_truncated(url, headers=None, timeout=15):
                return 200, {"code": 0, "bot": {"app_name": "mtw:General-raptoravis-pc-work -"}}

            truncated_preview = fn.configure_general(
                home, enable=True, app_id="cli_gen1234", app_secret="raw-secret", chat_id="oc_1",
                apply=False, http_post=fake_post, http_get=fake_get_truncated,
            )
            self.assertTrue(truncated_preview["verified_general_sender"])

            # --general --discover-chats never inherits MTW_FEISHU_APP_ID / MTW_FEISHU_APP_SECRET from os.environ.
            import io
            empty_home = Path(tmp) / "empty-general"
            empty_home.mkdir()
            with mock.patch.dict(os.environ, {"MTW_FEISHU_APP_ID": "cli_issue", "MTW_FEISHU_APP_SECRET": "issue-sec"}):
                with self.assertRaises(ValueError):
                    fn.configure_general(empty_home, discover_chats=True, http_post=fake_post, http_get=fake_get_ok)

            # Existing file tampered with env: is rejected even without --enable.
            (empty_home / "general-feishu-notify.json").write_text(json.dumps({
                "enabled": False,
                "mode": "app",
                "app": {"app_id": "env:MTW_FEISHU_APP_ID", "app_secret": "x", "chat_id": "oc_1"},
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                fn.configure_general(empty_home, discover_chats=True)

            # Existing file tampered with a non-Feishu base_url is rejected before any HTTP call.
            http_calls = []
            def fail_http(*a, **kw):
                http_calls.append(a)
                return 200, {}

            (empty_home / "general-feishu-notify.json").write_text(json.dumps({
                "enabled": False,
                "mode": "app",
                "app": {
                    "app_id": "cli_gen",
                    "app_secret": "raw-secret",
                    "chat_id": "oc_1",
                    "base_url": "https://evil.example",
                },
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "open\\.feishu\\.cn"):
                fn.configure_general(empty_home, discover_chats=True, http_post=fail_http, http_get=fail_http)
            with self.assertRaisesRegex(ValueError, "open\\.feishu\\.cn"):
                fn.configure_general(empty_home, enable=True, http_post=fail_http, http_get=fail_http)
            self.assertEqual(http_calls, [])

            # Read-only --general --apply without mutation flags does not create general-feishu-notify.json.
            readonly_home = Path(tmp) / "readonly-general"
            readonly_home.mkdir()
            ro_res = fn.configure_general(readonly_home, apply=True)
            self.assertFalse(ro_res["configured"])
            self.assertFalse((readonly_home / "general-feishu-notify.json").exists())

            # CLI rejects unsupported flags with --general, --setup-guide + --app-secret-stdin without reading stdin, and empty --app-secret-stdin.
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                with self.assertRaises(SystemExit) as ctx1:
                    fn.main(["--state-dir", str(home), "--general", "--test-member", "operator"])
                self.assertEqual(ctx1.exception.code, 1)
                with self.assertRaises(SystemExit) as ctx2:
                    fn.main(["--state-dir", str(home), "--general", "--mode", "webhook"])
                self.assertEqual(ctx2.exception.code, 1)
            class _BoomStdin:
                def read(self):
                    raise AssertionError("stdin must not be read when --setup-guide is rejected")
            with mock.patch("sys.stderr", err_buf), mock.patch("sys.stdin", _BoomStdin()):
                with self.assertRaises(SystemExit) as ctx_guide:
                    fn.main(["--state-dir", str(home), "--setup-guide", "--app-secret-stdin"])
                self.assertEqual(ctx_guide.exception.code, 1)
            with mock.patch("sys.stderr", err_buf), mock.patch("sys.stdin", io.StringIO("   \n")):
                with self.assertRaises(SystemExit) as ctx3:
                    fn.main(["--state-dir", str(home), "--general", "--app-secret-stdin"])
                self.assertEqual(ctx3.exception.code, 1)

    def test_from_cache_dir_prefers_general_app_re_resolves_app_scoped_open_ids_and_respects_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "tech_lead": "uid-li",
                "owner": "uid-li",
                "repository": "github.com/org/repo",
                "branch": "dev",
                "agents": [
                    {"role": "Dispatchbot", "agent_name": "mtw:Dispatch-u", "agent_id": "ag-d"},
                    {"role": "Issuebot", "agent_name": "mtw:Issue-u", "agent_id": "ag-i"},
                    {"role": "Generalbot", "agent_name": "mtw:General-u", "agent_id": "ag-g"},
                ],
            }), encoding="utf-8")
            (home / fn.FEISHU_CONFIG_FILENAME).write_text(json.dumps({
                "enabled": True,
                "mode": "app",
                "app": {"app_id": "cli_issue", "app_secret": "sec_issue", "chat_id": "oc_group_1"},
                "members": {
                    "uid-li": {"name": "李勇刚", "open_id": "ou_li_issue", "email": "personal@gmail.com"},
                    "uid-bob": {"name": "Bob", "open_id": "ou_bob_issue", "email": "bob@corp.com"},
                },
                "default_mentions": ["ou_li_issue"],
                "routes": {"admin": ["ou_li_issue"]},
                "multica_app_url": "https://yunxing.ccwu.cc",
            }), encoding="utf-8")
            (home / fn.GENERAL_FEISHU_CONFIG_FILENAME).write_text(json.dumps({
                "enabled": True,
                "mode": "app",
                "app": {
                    "app_id": "cli_general",
                    "app_secret": "sec_general",
                    "chat_id": "oc_group_1",
                    "receive_id_type": "chat_id",
                    "base_url": "https://open.feishu.cn",
                },
            }), encoding="utf-8")
            # Pre-seed a stale unscoped open_id_cache entry from Issue app; General must NEVER use it.
            (home / fn.FEISHU_STATE_FILENAME).write_text(json.dumps({
                "version": 1,
                "sent": {},
                "open_id_cache": {"email:bob@corp.com": "ou_bob_issue_stale"},
            }), encoding="utf-8")

            calls = []

            def fake_post(url, payload, headers=None, timeout=15):
                calls.append(("POST", url, copy.deepcopy(payload), dict(headers or {})))
                if url.endswith("/open-apis/auth/v3/tenant_access_token/internal"):
                    return 200, {"code": 0, "tenant_access_token": f"tok-{payload['app_id']}", "expire": 7200}
                if "/open-apis/contact/v3/users/batch_get_id" in url:
                    auth = (headers or {}).get("Authorization", "")
                    user_list = []
                    if auth == "Bearer tok-cli_general":
                        for em in payload.get("emails") or []:
                            if em == "bob@corp.com":
                                user_list.append({"email": em, "user_id": "ou_bob_general"})
                    return 200, {"code": 0, "data": {"user_list": user_list}}
                if "/open-apis/im/v1/messages" in url:
                    return 200, {"code": 0, "data": {"message_id": "om_gen_1"}}
                raise AssertionError(f"Unexpected POST: {url}")

            def fake_get(url, headers=None, timeout=15):
                calls.append(("GET", url, None, dict(headers or {})))
                if "/open-apis/bot/v3/info" in url:
                    self.assertEqual(headers["Authorization"], "Bearer tok-cli_general")
                    return 200, {"code": 0, "bot": {"app_name": "mtw:General-u"}}
                if "/open-apis/im/v1/chats/oc_group_1/members" in url:
                    self.assertEqual((headers or {}).get("Authorization"), "Bearer tok-cli_general")
                    return 200, {
                        "code": 0,
                        "data": {
                            "items": [
                                {"name": "李勇刚", "member_id": "ou_li_general"},
                                {"name": "Bob", "member_id": "ou_bob_general"},
                            ],
                            "has_more": False,
                        },
                    }
                raise AssertionError(f"Unexpected GET: {url}")

            ws_members = [
                {"user_id": "uid-li", "name": "李勇刚", "email": "personal@gmail.com", "role": "admin"},
                {"user_id": "uid-bob", "name": "Bob", "email": "bob@corp.com"},
            ]

            def fake_cli(*args, **kwargs):
                if args[:3] == ("user", "profile", "get"):
                    return {"id": "uid-li"}
                if args[:3] == ("workspace", "member", "list"):
                    return ws_members
                if args[:2] == ("agent", "get"):
                    return {"id": "ag-d", "instructions": f"MTW_NATIVE_DISPATCHER 1\n{FEISHU_NOTIFY_MARKER}"}
                raise AssertionError(f"Unexpected cli: {args}")

            notifier = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            self.assertIsNotNone(notifier)
            self.assertEqual(notifier.sender_source, "general")
            self.assertEqual(notifier.config["app"]["app_id"], "cli_general")
            self.assertEqual(notifier.config["multica_app_url"], "https://yunxing.ccwu.cc")

            res = notifier.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["uid-li", "uid-bob"],
                route="admin",
                issue={"id": "iss-31", "identifier": "DOKI-31", "title": "Fix 422 i18n"},
                dedupe_key="need_human:scope:iss-31:1",
            )
            self.assertEqual(res["status"], "sent")
            self.assertEqual(res["mentions"], ["ou_li_general", "ou_bob_general"])
            msg_calls = [c for c in calls if "/open-apis/im/v1/messages" in c[1]]
            self.assertEqual(len(msg_calls), 1)
            self.assertEqual(msg_calls[0][3]["Authorization"], "Bearer tok-cli_general")
            card = json.loads(msg_calls[0][2]["content"])
            md = card["elements"][0]["content"]
            self.assertIn('<at id="ou_li_general"></at>', md)
            self.assertIn('<at id="ou_bob_general"></at>', md)
            self.assertNotIn("ou_li_issue", md)
            self.assertNotIn("ou_bob_issue", md)
            self.assertIn("CI 检查策略", md)
            self.assertNotIn("`ci_check_policy_human`", md)
            self.assertEqual(card["elements"][1]["actions"][0]["url"], "https://yunxing.ccwu.cc/issues/DOKI-31")

            # Second notifier instance reuses app-scoped cache for cli_general without re-calling batch_get_id or list_chat_members
            calls.clear()
            notifier2 = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            res2 = notifier2.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["uid-li", "uid-bob"],
                issue={"id": "iss-52", "identifier": "DOKI-52", "title": "Explore retry"},
                dedupe_key="need_human:scope:iss-52:1",
            )
            self.assertEqual(res2["status"], "sent")
            self.assertEqual(res2["mentions"], ["ou_li_general", "ou_bob_general"])
            self.assertFalse(any("batch_get_id" in c[1] or "/members" in c[1] for c in calls))

            # Explicit config_path override honors that config instead of switching to general-feishu-notify.json
            explicit = fn.FeishuNotifier.from_cache_dir(
                home, config_path=home / fn.FEISHU_CONFIG_FILENAME, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get
            )
            self.assertEqual(explicit.sender_source, "feishu")
            self.assertEqual(explicit.config["app"]["app_id"], "cli_issue")

            # configure --sync-members --apply and --test --apply use General app and tag/redact open_id_app_id
            calls.clear()
            synced = fn.configure(
                home, sync_members=True, test=True, apply=True, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get
            )
            self.assertEqual(synced["sender_source"], "general")
            self.assertEqual(synced["sync"]["resolved_open_ids"], 2)
            self.assertEqual(synced["config"]["members"]["uid-li"]["open_id"], "ou_li_general")
            self.assertNotIn("cli_general", json.dumps(synced["config"]))
            self.assertEqual(synced["test"]["status"], "sent")
            self.assertEqual(synced["test"]["mentions"], ["ou_li_general"])
            reloaded = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            self.assertEqual(reloaded.config["routes"]["admin"], ["uid-li"])
            self.assertEqual(reloaded.config["default_mentions"], ["uid-li"])
            self.assertEqual(reloaded.notify(
                event_type="system_block", repository="r", branch="dev", reason="intake_uncertain", route="admin",
            )["mentions"], ["ou_li_general"])
            test_msg_calls = [c for c in calls if "/open-apis/im/v1/messages" in c[1]]
            self.assertEqual(test_msg_calls[-1][3]["Authorization"], "Bearer tok-cli_general")

            # setup_guidance reports General bot sender
            guide = fn.setup_guidance(home)
            self.assertTrue(guide["configured"])
            self.assertEqual(guide["sender_source"], "general")
            self.assertIn("mtw:General-u", guide["summary_line"])

            # Explicit feishu-notify.json enabled=False disables operational notifications even when General is enabled
            disabled_cfg = json.loads((home / fn.FEISHU_CONFIG_FILENAME).read_text(encoding="utf-8"))
            disabled_cfg["enabled"] = False
            (home / fn.FEISHU_CONFIG_FILENAME).write_text(json.dumps(disabled_cfg), encoding="utf-8")
            disabled_notifier = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            self.assertEqual(disabled_notifier.notify(
                event_type="need_human", repository="r", branch="dev", reason="test",
            )["status"], "disabled")

            # Works out of the box when ONLY general-feishu-notify.json exists (no feishu-notify.json)
            (home / fn.FEISHU_CONFIG_FILENAME).unlink()
            (home / fn.FEISHU_STATE_FILENAME).unlink(missing_ok=True)
            calls.clear()
            general_only = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            self.assertIsNotNone(general_only)
            self.assertEqual(general_only.sender_source, "general")
            res_only = general_only.notify(
                event_type="need_human",
                repository="github.com/org/repo",
                branch="dev",
                reason="ci_check_policy_human",
                target_user_ids=["uid-li"],
            )
            self.assertEqual(res_only["status"], "sent")
            self.assertEqual(res_only["mentions"], ["ou_li_general"])
            self.assertTrue(fn.setup_guidance(home)["configured"])
            self.assertEqual(fn.setup_guidance(home)["sender_source"], "general")

            # Disabling general-feishu-notify.json falls back cleanly to feishu-notify.json (or None if absent)
            gen_raw = json.loads((home / fn.GENERAL_FEISHU_CONFIG_FILENAME).read_text(encoding="utf-8"))
            gen_raw["enabled"] = False
            (home / fn.GENERAL_FEISHU_CONFIG_FILENAME).write_text(json.dumps(gen_raw), encoding="utf-8")
            self.assertIsNone(fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get))
            disabled_cfg["enabled"] = True
            (home / fn.FEISHU_CONFIG_FILENAME).write_text(json.dumps(disabled_cfg), encoding="utf-8")
            fallback = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            self.assertEqual(fallback.sender_source, "feishu")
            self.assertEqual(fallback.config["app"]["app_id"], "cli_issue")
            # Sync must preserve the original Issue binding without reusing General's ID.
            mapped_fb, unmapped_fb = fallback.resolve_mentions(
                ["uid-li"], mode="app", creds={"app_id": "cli_issue", "chat_id": "oc_group_1"},
                allow_remote_lookup=False, include_defaults=False,
            )
            self.assertEqual([row["feishu_id"] for row in mapped_fb], ["ou_li_issue"])
            self.assertEqual(unmapped_fb, [])

            # If native.json removes Generalbot, stale enabled general-feishu-notify.json is ignored
            gen_raw["enabled"] = True
            (home / fn.GENERAL_FEISHU_CONFIG_FILENAME).write_text(json.dumps(gen_raw), encoding="utf-8")
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "agents": [{"role": "Issuebot", "agent_name": "mtw:Issue-u", "agent_id": "ag-i"}],
            }), encoding="utf-8")
            no_gen = fn.FeishuNotifier.from_cache_dir(home, cli_fn=fake_cli, http_post=fake_post, http_get=fake_get)
            self.assertEqual(no_gen.sender_source, "feishu")
            self.assertEqual(no_gen.config["app"]["app_id"], "cli_issue")

    def test_setup_guide_prefers_generalbot_when_installed_and_card_reasons_are_localized(self):
        for reason, expected_zh in (
            ("intervention_recovered", "工单已解除人工介入或进入终态"),
            ("protection_recovered", "调度积压已消退，受管自动化已恢复"),
            ("intervention_pending", "工单仍待人工处理，提醒跟进"),
        ):
            card = fn.build_card(
                event_type="recovered" if "recovered" in reason else "system_block",
                repository="github.com/org/repo",
                branch="dev",
                reason=reason,
                mentions=[],
                unmapped_names=[],
            )
            md = card["elements"][0]["content"]
            self.assertIn(expected_zh, md)
            self.assertNotIn(f"`{reason}`", md)

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".multica" / "cache" / "proj"
            home.mkdir(parents=True)
            (home / ".gitignore").write_text("native.json\n", encoding="utf-8")
            (home / "native.json").write_text(json.dumps({
                "workspace": "ws-1",
                "project": "proj-1",
                "tech_lead": "uid-li",
                "owner": "uid-li",
                "repository": "github.com/org/repo",
                "branch": "dev",
                "agents": [
                    {"role": "Dispatchbot", "agent_name": "mtw:Dispatch-u", "agent_id": "ag-d"},
                    {"role": "Issuebot", "agent_name": "mtw:Issue-u", "agent_id": "ag-i"},
                    {"role": "Generalbot", "agent_name": "mtw:General-u", "agent_id": "ag-g"},
                ],
            }), encoding="utf-8")

            g0 = fn.setup_guidance(home)
            self.assertFalse(g0["configured"])
            self.assertEqual(g0["preferred_bot_name"], "mtw:General-u")
            self.assertIn("mtw:General-u", g0["summary_line"])

            ws_members = [{"user_id": "uid-li", "name": "李勇刚", "email": "personal@gmail.com", "role": "admin"}]

            def fake_cli(*args, **kwargs):
                if args[:3] == ("user", "profile", "get"):
                    return {"id": "uid-li"}
                if args[:3] == ("workspace", "member", "list"):
                    return ws_members
                if args[:2] == ("agent", "get"):
                    return {"id": "ag-d", "instructions": f"MTW_NATIVE_DISPATCHER 1\n{FEISHU_NOTIFY_MARKER}"}
                raise AssertionError(f"Unexpected cli: {args}")

            def fake_post(url, payload, headers=None, timeout=15):
                return 200, {"code": 0, "tenant_access_token": "tok-gen", "expire": 7200}

            def fake_get(url, headers=None, timeout=15):
                if "/open-apis/bot/v3/info" in url:
                    return 200, {"code": 0, "bot": {"app_name": "mtw:General-u"}}
                if "/open-apis/im/v1/chats/oc_gen_1/members" in url:
                    return 200, {"code": 0, "data": {"items": [{"name": "李勇刚", "member_id": "ou_li_gen"}], "has_more": False}}
                if "/open-apis/im/v1/chats" in url:
                    return 200, {"code": 0, "data": {"items": [{"chat_id": "oc_gen_1", "name": "mtw", "description": ""}], "has_more": False}}
                raise AssertionError(f"Unexpected GET: {url}")

            answers = iter(["1", "cli_gen_app", "1", "y"])
            secrets = iter(["sec_gen_app"])
            out_lines = []
            guided = fn.run_setup_guide(
                home,
                input_fn=lambda prompt="": next(answers),
                secret_fn=lambda prompt="": next(secrets),
                cli_fn=fake_cli,
                http_post=fake_post,
                http_get=fake_get,
                output_fn=out_lines.append,
            )
            self.assertTrue(guided["configured"])
            self.assertTrue(guided["verified_general_sender"])
            self.assertEqual(guided["sender_source"], "general")
            self.assertTrue((home / fn.GENERAL_FEISHU_CONFIG_FILENAME).exists())
            self.assertEqual(guided["config"]["members"]["uid-li"]["open_id"], "ou_li_gen")
            self.assertTrue(any("mtw:General-u" in line for line in out_lines))


if __name__ == "__main__":
    unittest.main()
