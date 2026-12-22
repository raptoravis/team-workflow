"""Tests for feishu_notify.py: webhook signing, Orca Bot relay, event switches, secret masking, and deduplication."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from feishu_notify import (
    default_config,
    main as feishu_main,
    masked_config_view,
    save_feishu_config,
    send_notification,
)
from fixture_env import FakeOrcaClient


class FeishuNotifyTests(unittest.TestCase):
    def test_webhook_signing_dedupe_and_event_switch(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            cfg = default_config()
            cfg["enabled"] = True
            cfg["mode"] = "webhook"
            cfg["webhook"]["url"] = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-1234"
            cfg["webhook"]["secret"] = "my-signing-secret"
            save_feishu_config(home, cfg)

            masked = masked_config_view(cfg)
            self.assertNotIn("secret-token-1234", masked["webhook"]["url"])
            self.assertNotIn("my-signing-secret", masked["webhook"]["secret"])

            posted = []
            def fake_post(url, payload, headers=None, timeout=15):
                posted.append((url, payload))
                return {"code": 0}

            r1 = send_notification(
                home, event="need_human", lines=["test"], dedupe_key="nh:1",
                http_post=fake_post, now_ts=1000.0,
            )
            self.assertTrue(r1["sent"])
            self.assertEqual(len(posted), 1)
            self.assertIn("sign", posted[0][1])

            # Same dedupe key within window is skipped
            r2 = send_notification(
                home, event="need_human", lines=["test"], dedupe_key="nh:1",
                http_post=fake_post, now_ts=1200.0,
            )
            self.assertFalse(r2["sent"])
            self.assertEqual(r2["reason"], "deduplicated")

            # Turning work_window event off suppresses alert, and general_* events can also be toggled via CLI
            cfg["events"]["work_window"] = False
            save_feishu_config(home, cfg)
            r3 = send_notification(home, event="work_window", lines=["ww"], http_post=fake_post)
            self.assertFalse(r3["sent"])
            self.assertEqual(r3["reason"], "event_disabled:work_window")

            feishu_main(["--state-dir", str(home), "--event", "general_patrol=off", "--apply"])
            r4 = send_notification(home, event="general_patrol", lines=["patrol"], http_post=fake_post)
            self.assertEqual(r4["reason"], "event_disabled:general_patrol")

            with self.assertRaises(ValueError):
                feishu_main(["--state-dir", str(home), "--webhook-url", "http://evil.example.com/hook", "--apply"])

    def test_orca_bot_relay_transport(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            cfg = default_config()
            cfg["enabled"] = True
            cfg["mode"] = "orca_bot"
            cfg["orca_bot"]["bot_name"] = "空明"
            save_feishu_config(home, cfg)

            orca = FakeOrcaClient()
            res = send_notification(home, event="manual_merge", lines=["PR #9 ready"], orca=orca)
            self.assertTrue(res["sent"])
            self.assertEqual(res["transport"], "orca_bot")
            self.assertEqual(len(orca.bot_posts), 1)
            self.assertEqual(orca.bot_posts[0]["bot"], "空明")


if __name__ == "__main__":
    unittest.main()
