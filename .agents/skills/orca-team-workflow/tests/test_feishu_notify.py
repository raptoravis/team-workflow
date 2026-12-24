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

    def test_system_block_auxiliary_stalled_uses_orange_card_and_hint(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            cfg = default_config()
            cfg["enabled"] = True
            cfg["mode"] = "webhook"
            cfg["webhook"]["url"] = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-token-9999"
            save_feishu_config(home, cfg)

            posted = []
            def fake_post(url, payload, headers=None, timeout=15):
                posted.append(payload)
                return {"code": 0}

            res_aux = send_notification(
                home,
                event="system_block",
                reason="auxiliary_stalled",
                lines=["- `missing_or_stale_heartbeat:test`：详情"],
                dedupe_key="aux:1",
                http_post=fake_post,
                now_ts=1000.0,
            )
            self.assertTrue(res_aux["sent"])
            card_aux = posted[0]["card"]
            self.assertEqual(card_aux["header"]["template"], "orange")
            self.assertIn("主派单正常", card_aux["header"]["title"]["content"])
            self.assertIn("主开发/派单链路未受影响", card_aux["elements"][0]["content"])

            res_core = send_notification(
                home,
                event="system_block",
                reason="dispatch_stalled",
                lines=["- `missing_or_stale_heartbeat:dispatch`：详情"],
                dedupe_key="core:1",
                http_post=fake_post,
                now_ts=1000.0,
            )
            self.assertTrue(res_core["sent"])
            card_core = posted[1]["card"]
            self.assertEqual(card_core["header"]["template"], "red")
            self.assertNotIn("主派单正常", card_core["header"]["title"]["content"])

    def test_general_channel_starts_clean_without_copying_primary_secrets_and_selects_orca_bot(self):
        from feishu_notify import GENERAL_FEISHU_CONFIG_FILENAME, load_feishu_config

        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            primary = default_config()
            primary["enabled"] = True
            primary["mode"] = "webhook"
            primary["webhook"]["url"] = "https://open.feishu.cn/open-apis/bot/v2/hook/primary-secret-hook"
            primary["webhook"]["secret"] = "primary-signing-secret"
            save_feishu_config(home, primary)

            # Before general-feishu-notify.json exists, send_notification falls back to primary feishu-notify.json
            posted_urls: list[str] = []
            send_notification(
                home,
                event="general_daily",
                lines=["daily fallback"],
                config_filename=GENERAL_FEISHU_CONFIG_FILENAME,
                http_post=lambda url, payload, headers=None, timeout=15: (posted_urls.append(url) or {"code": 0}),
            )
            self.assertEqual(len(posted_urls), 1)

            # Configuring --general with --orca-bot starts clean from default_config() without copying primary secrets!
            feishu_main([
                "--state-dir", str(home),
                "--general",
                "--enable",
                "--orca-bot", "巡检专员",
                "--apply",
            ])
            gen_cfg = load_feishu_config(home, filename=GENERAL_FEISHU_CONFIG_FILENAME, fallback_to_primary=False)
            self.assertEqual(gen_cfg["webhook"]["url"], "")
            self.assertEqual(gen_cfg["webhook"]["secret"], "")
            self.assertEqual(gen_cfg["mode"], "orca_bot")
            self.assertEqual(gen_cfg["orca_bot"]["bot_name"], "巡检专员")

            orca = FakeOrcaClient()
            res = send_notification(
                home,
                event="general_quality",
                lines=["quality digest"],
                config_filename=GENERAL_FEISHU_CONFIG_FILENAME,
                orca=orca,
            )
            self.assertTrue(res["sent"])
            self.assertEqual(res["transport"], "orca_bot")
            self.assertEqual(orca.bot_posts[-1]["bot"], "巡检专员")

    def test_cli_rejects_plaintext_secrets_and_encrypts_stdin_secrets(self):
        import io
        import sys
        from unittest.mock import patch
        from feishu_notify import load_feishu_config, resolve_secret

        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()

            # 1. Raw plaintext on --webhook-secret or --app-secret MUST be rejected
            with self.assertRaisesRegex(ValueError, "--webhook-secret-stdin"):
                feishu_main(["--state-dir", str(home), "--webhook-secret", "raw-secret-123", "--apply"])
            with self.assertRaisesRegex(ValueError, "--app-secret-stdin"):
                feishu_main(["--state-dir", str(home), "--app-secret", "raw-app-secret-456", "--apply"])

            # 2. env:VAR and empty "" are allowed on CLI flags
            with patch("sys.stdout", io.StringIO()):
                feishu_main(["--state-dir", str(home), "--webhook-secret", "env:OTW_TEST_WH_SEC", "--apply"])
            self.assertEqual(load_feishu_config(home)["webhook"]["secret"], "env:OTW_TEST_WH_SEC")
            with patch("sys.stdout", io.StringIO()):
                feishu_main(["--state-dir", str(home), "--webhook-secret", "", "--apply"])
            self.assertEqual(load_feishu_config(home)["webhook"]["secret"], "")

            # 3. --webhook-secret-stdin & --app-secret-stdin strip trailing CRLF and DPAPI-encrypt on Windows
            with patch("sys.stdin", io.StringIO("stdin-wh-secret-val\r\n")), patch("sys.stdout", io.StringIO()):
                feishu_main(["--state-dir", str(home), "--webhook-secret-stdin", "--apply"])
            stored_wh = load_feishu_config(home)["webhook"]["secret"]
            if sys.platform == "win32":
                self.assertTrue(stored_wh.startswith("dpapi:"), stored_wh)
            self.assertEqual(resolve_secret(stored_wh), "stdin-wh-secret-val")

            with patch("sys.stdin", io.StringIO("stdin-app-secret-val\n")), patch("sys.stdout", io.StringIO()):
                feishu_main(["--state-dir", str(home), "--app-secret-stdin", "--apply"])
            stored_app = load_feishu_config(home)["app"]["app_secret"]
            if sys.platform == "win32":
                self.assertTrue(stored_app.startswith("dpapi:"), stored_app)
            self.assertEqual(resolve_secret(stored_app), "stdin-app-secret-val")

            # Combining both *-stdin flags or empty stdin raises ValueError
            with self.assertRaises(ValueError):
                feishu_main(["--state-dir", str(home), "--webhook-secret-stdin", "--app-secret-stdin", "--apply"])
            with patch("sys.stdin", io.StringIO("\r\n")):
                with self.assertRaises(ValueError):
                    feishu_main(["--state-dir", str(home), "--webhook-secret-stdin", "--apply"])


if __name__ == "__main__":
    unittest.main()
