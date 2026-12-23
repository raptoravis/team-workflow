"""Feishu (Lark) card notifications (Webhook, Self-built App, and Orca Bot Feishu relay) with DPAPI and deduplication."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from contracts import format_utc
from orca_cli import OrcaClient
from state_store import ensure_safe_path, read_json, state_lock, write_json

FEISHU_CONFIG_FILENAME = "feishu-notify.json"
FEISHU_STATE_FILENAME = "feishu-notify-state.json"
EVENT_TYPES = (
    "need_human",
    "manual_merge",
    "system_block",
    "worker_alert",
    "work_window",
    "general_patrol",
    "general_daily",
    "general_weekly",
    "general_quality",
)
MODES = ("auto", "webhook", "app", "orca_bot")
DEFAULT_BASE_URL = "https://open.feishu.cn"
DEFAULT_DEDUPE_SECONDS = 21600
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

EVENT_STYLE = {
    "need_human": ("red", "🚨 [OTW] 工单需要人工介入"),
    "manual_merge": ("blue", "🔀 [OTW] PR 已通过 CI，等待人工合并"),
    "system_block": ("red", "⛔ [OTW] 调度/系统异常需要人工处理"),
    "worker_alert": ("orange", "⚠️ [OTW] Worker 异常/额度冷却提醒"),
    "work_window": ("blue", "⏰ [OTW] 工作时间窗口通知"),
    "general_patrol": ("orange", "[OTW] 项目巡检"),
    "general_daily": ("blue", "[OTW] 项目日报"),
    "general_weekly": ("blue", "[OTW] 项目周报"),
    "general_quality": ("blue", "[OTW] 质量审计"),
    "recovered": ("green", "✅ [OTW] 阻塞已解除"),
}

WORK_WINDOW_STYLE = {
    "work_window_expired_draining": ("orange", "⏰ [OTW] 工作时间窗口已到期，正在收尾剩余工单"),
    "work_window_expired_paused": ("blue", "⏸️ [OTW] 工作时间窗口已到期，托管自动化已暂停"),
    "work_window_drain_paused": ("green", "✅ [OTW] 工作窗口收尾完成，托管自动化已暂停"),
}

SYSTEM_BLOCK_STYLE = {
    "auxiliary_stalled": ("orange", "⚠️ [OTW] 辅助自动化巡检提醒（主派单正常）"),
}

REASON_HINTS = {
    "dispatch_stalled": "请按下方各项现象逐一核查；恢复后等待巡检复查。不要仅凭告警重跑旧任务。",
    "auxiliary_stalled": "主开发/派单链路未受影响；请按下方各项现象逐一核查，恢复后等待巡检复查。不要仅凭告警重跑旧任务。",
    "dispatch_recovered": "此前巡检告警的异常项已恢复正常，无需再人工介入。",
}

DISPLAY_REASONS = {
    "dispatch_stalled": "健康检查发现待核实的问题",
    "auxiliary_stalled": "辅助自动化健康检查发现待核实的问题（主派单正常）",
    "dispatch_recovered": "健康检查告警项已恢复正常",
}


def default_config() -> dict[str, Any]:
    return {
        "version": 1,
        "enabled": False,
        "mode": "auto",
        "webhook": {"url": "", "secret": ""},
        "app": {
            "app_id": "",
            "app_secret": "",
            "chat_id": "",
            "receive_id_type": "chat_id",
            "base_url": DEFAULT_BASE_URL,
        },
        "orca_bot": {"bot_name": ""},
        "members": {},
        "default_mentions": [],
        "dedupe_seconds": DEFAULT_DEDUPE_SECONDS,
        "events": {name: True for name in EVENT_TYPES},
    }


_DPAPI_LOCK = threading.Lock()
_DPAPI_BINDING = None


def _dpapi_binding():
    global _DPAPI_BINDING
    with _DPAPI_LOCK:
        if _DPAPI_BINDING is None:
            import ctypes
            from ctypes import wintypes

            class _DATA_BLOB(ctypes.Structure):
                _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

            crypt32 = ctypes.WinDLL("crypt32")
            kernel32 = ctypes.WinDLL("kernel32")
            crypt32.CryptProtectData.argtypes = [
                ctypes.POINTER(_DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
                ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
            ]
            crypt32.CryptProtectData.restype = wintypes.BOOL
            crypt32.CryptUnprotectData.argtypes = [
                ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.POINTER(_DATA_BLOB),
                ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DATA_BLOB),
            ]
            crypt32.CryptUnprotectData.restype = wintypes.BOOL
            kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
            kernel32.LocalFree.restype = wintypes.HLOCAL
            _DPAPI_BINDING = (ctypes, wintypes, _DATA_BLOB, crypt32, kernel32)
        return _DPAPI_BINDING


def dpapi_encrypt(plaintext: str) -> str:
    if sys.platform != "win32":
        raise ValueError("DPAPI encryption requires Windows")
    if not plaintext:
        raise ValueError("Cannot encrypt an empty secret")
    ctypes, wintypes, DATA_BLOB, crypt32, kernel32 = _dpapi_binding()
    raw = plaintext.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "otw-feishu", None, None, None, 0x1, ctypes.byref(out_blob)):
        raise ValueError("Windows DPAPI encryption failed")
    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))
    return "dpapi:" + base64.b64encode(encrypted).decode("ascii")


def dpapi_decrypt(token: str) -> str:
    if sys.platform != "win32":
        raise ValueError("DPAPI decryption requires Windows")
    payload = (token or "").strip()
    if payload.startswith("dpapi:"):
        payload = payload[6:].strip()
    if not payload:
        return ""
    encrypted = base64.b64decode(payload, validate=True)
    ctypes, wintypes, DATA_BLOB, crypt32, kernel32 = _dpapi_binding()
    buf = ctypes.create_string_buffer(encrypted, len(encrypted))
    in_blob = DATA_BLOB(len(encrypted), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)):
        raise ValueError("Windows DPAPI decryption failed")
    try:
        decrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))
    return decrypted.decode("utf-8").strip()


def resolve_secret(raw: str | None) -> str:
    val = (raw or "").strip()
    if val.startswith("env:"):
        return os.environ.get(val[4:].strip(), "").strip()
    if val.startswith("dpapi:"):
        return dpapi_decrypt(val)
    return val


def mask_secret(value: str | None) -> str:
    s = (value or "").strip()
    if not s:
        return ""
    if s.startswith("env:"):
        return s
    if s.startswith("dpapi:"):
        return "dpapi:****"
    if s.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(s)
        parts = parsed.path.rstrip("/").split("/")
        if parts and parts[-1]:
            parts[-1] = "****" + parts[-1][-4:] if len(parts[-1]) > 4 else "****"
        return parsed._replace(path="/".join(parts), query="", fragment="").geturl()
    return s[:2] + "****" + s[-4:] if len(s) > 8 else "****"


def validate_url(url: str, label: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError(f"Invalid {label}: must be https:// (or localhost for testing)")


def load_feishu_config(home: Path) -> dict[str, Any]:
    cfg = default_config()
    path = ensure_safe_path(Path(home) / FEISHU_CONFIG_FILENAME)
    stored = read_json(path)
    if isinstance(stored, dict):
        cfg.update({k: v for k, v in stored.items() if k in cfg and not isinstance(cfg[k], dict)})
        for section in ("webhook", "app", "orca_bot", "events", "members"):
            if isinstance(stored.get(section), dict):
                cfg[section] = {**cfg[section], **stored[section]}
    return cfg


def save_feishu_config(home: Path, cfg: dict[str, Any]) -> Path:
    return write_json(Path(home) / FEISHU_CONFIG_FILENAME, cfg)


def masked_config_view(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "enabled": bool(cfg.get("enabled")),
        "mode": cfg.get("mode", "auto"),
        "webhook": {
            "url": mask_secret((cfg.get("webhook") or {}).get("url")),
            "secret": mask_secret((cfg.get("webhook") or {}).get("secret")),
        },
        "app": {
            "app_id": (cfg.get("app") or {}).get("app_id", ""),
            "app_secret": mask_secret((cfg.get("app") or {}).get("app_secret")),
            "chat_id": (cfg.get("app") or {}).get("chat_id", ""),
            "base_url": (cfg.get("app") or {}).get("base_url", DEFAULT_BASE_URL),
        },
        "orca_bot": cfg.get("orca_bot") or {"bot_name": ""},
        "dedupe_seconds": cfg.get("dedupe_seconds", DEFAULT_DEDUPE_SECONDS),
        "events": dict(cfg.get("events") or {}),
    }


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = 15) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8", **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        return json.loads(text) if text.strip() else {"code": 0}


def build_card(title: str, color: str, lines: list[str], *, mentions: list[str] | None = None) -> dict[str, Any]:
    md_lines = list(lines)
    if mentions:
        tags = " ".join(f"<at id={uid}></at>" for uid in mentions)
        md_lines.append(tags)
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": color,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {"tag": "markdown", "content": "\n".join(md_lines)},
        ],
    }


def _select_transport(cfg: dict[str, Any]) -> str | None:
    mode = cfg.get("mode", "auto")
    app = cfg.get("app") or {}
    wh = cfg.get("webhook") or {}
    ob = cfg.get("orca_bot") or {}
    has_app = bool(app.get("app_id") and resolve_secret(app.get("app_secret")) and app.get("chat_id"))
    has_wh = bool(resolve_secret(wh.get("url")))
    has_bot = bool(ob.get("bot_name"))
    if mode == "app":
        return "app" if has_app else None
    if mode == "webhook":
        return "webhook" if has_wh else None
    if mode == "orca_bot":
        return "orca_bot" if has_bot else None
    if has_app:
        return "app"
    if has_wh:
        return "webhook"
    if has_bot:
        return "orca_bot"
    return None


def _is_reason_line(line: str) -> bool:
    """True when a card line is itself the reason line (label prefix), not merely a line that mentions 原因."""
    stripped = str(line).lstrip("-> \t")
    return stripped.startswith(("**原因**", "原因：", "原因:"))


def send_notification(
    home: Path,
    *,
    event: str,
    title: str | None = None,
    lines: list[str],
    dedupe_key: str | None = None,
    color: str | None = None,
    reason: str | None = None,
    mentions: list[str] | None = None,
    orca: OrcaClient | None = None,
    http_post=_http_post_json,
    now_ts: float | None = None,
) -> dict[str, Any]:
    cfg = load_feishu_config(home)
    if not cfg.get("enabled"):
        return {"sent": False, "skipped": True, "reason": "feishu_disabled"}
    events_cfg = cfg.get("events") or {}
    if event in events_cfg and not events_cfg[event]:
        return {"sent": False, "skipped": True, "reason": f"event_disabled:{event}"}

    transport = _select_transport(cfg)
    if not transport:
        return {"sent": False, "skipped": True, "reason": "no_feishu_transport_configured"}

    now_epoch = now_ts if now_ts is not None else time.time()
    state_path = Path(home) / FEISHU_STATE_FILENAME
    state = read_json(state_path, default={"sent": {}}) or {"sent": {}}
    dedupe_seconds = int(cfg.get("dedupe_seconds") or DEFAULT_DEDUPE_SECONDS)
    if dedupe_key:
        last_sent = (state.get("sent") or {}).get(dedupe_key)
        if isinstance(last_sent, (int, float)) and (now_epoch - last_sent) < dedupe_seconds:
            return {"sent": False, "skipped": True, "reason": "deduplicated", "dedupe_key": dedupe_key}

    default_color, default_title = EVENT_STYLE.get(event, ("blue", f"[OTW] {event}"))
    if event == "work_window" and reason in WORK_WINDOW_STYLE:
        default_color, default_title = WORK_WINDOW_STYLE[reason]
    elif event == "system_block" and reason in SYSTEM_BLOCK_STYLE:
        default_color, default_title = SYSTEM_BLOCK_STYLE[reason]
    final_title = title or default_title
    final_color = color or default_color
    final_lines = list(lines)
    if reason in DISPLAY_REASONS and not any(_is_reason_line(ln) or DISPLAY_REASONS[reason] in ln for ln in final_lines):
        final_lines.insert(0, f"**原因**：{DISPLAY_REASONS[reason]}")
    if reason in REASON_HINTS and not any(REASON_HINTS[reason] in ln for ln in final_lines):
        final_lines.append(f"**建议**：{REASON_HINTS[reason]}")
    resolved_mentions = list(mentions or cfg.get("default_mentions") or [])

    if transport == "webhook":
        url = validate_url(resolve_secret(cfg["webhook"]["url"]), "webhook url")
        secret = resolve_secret(cfg["webhook"].get("secret"))
        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": build_card(final_title, final_color, final_lines, mentions=resolved_mentions),
        }
        if secret:
            ts_str = str(int(now_epoch))
            string_to_sign = f"{ts_str}\n{secret}".encode("utf-8")
            sign = base64.b64encode(hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()).decode("ascii")
            payload["timestamp"] = ts_str
            payload["sign"] = sign
        resp = http_post(url, payload)
        if resp.get("code", 0) not in (0, None) and resp.get("StatusCode", 0) != 0:
            raise RuntimeError(f"Feishu webhook error: {resp}")
    elif transport == "app":
        app = cfg["app"]
        base_url = validate_url(app.get("base_url") or DEFAULT_BASE_URL, "feishu base_url").rstrip("/")
        token_resp = http_post(
            f"{base_url}/open-apis/auth/v3/tenant_access_token/internal",
            {"app_id": app["app_id"], "app_secret": resolve_secret(app["app_secret"])},
        )
        token = token_resp.get("tenant_access_token")
        if not token:
            raise RuntimeError(f"Failed to acquire Feishu tenant_access_token: {token_resp}")
        card = build_card(final_title, final_color, final_lines, mentions=resolved_mentions)
        receive_type = app.get("receive_id_type") or "chat_id"
        msg_resp = http_post(
            f"{base_url}/open-apis/im/v1/messages?receive_id_type={urllib.parse.quote(receive_type)}",
            {
                "receive_id": app["chat_id"],
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        if msg_resp.get("code", 0) != 0:
            raise RuntimeError(f"Feishu app send error: {msg_resp}")
    else:
        bot_name = (cfg.get("orca_bot") or {}).get("bot_name")
        client = orca or OrcaClient()
        plain_text = "\n".join([final_title, "", *final_lines])
        client.bot_post(plain_text, bot=bot_name)

    if dedupe_key:
        # Re-read under a lock so concurrent senders (watchdog / patrol / dispatch) cannot lose each other's updates.
        with state_lock(Path(home), "feishu-notify.lock"):
            fresh = read_json(state_path, default={"sent": {}}) or {"sent": {}}
            fresh.setdefault("sent", {})[dedupe_key] = now_epoch
            # Prune entries older than 7 days.
            fresh["sent"] = {k: v for k, v in fresh["sent"].items() if isinstance(v, (int, float)) and now_epoch - v < 7 * 86400}
            write_json(state_path, fresh)

    return {"sent": True, "transport": transport, "event": event, "reason": reason, "title": final_title, "color": final_color}


def send_work_window_alert(
    home: Path,
    *,
    kind: str,
    repository: str,
    branch: str,
    runtime_summary: str,
    processed_count: int,
    pending_issues: list[str],
    deferred_issues: list[dict[str, Any]],
    next_resume_text: str,
    dedupe_key: str | None = None,
    orca: OrcaClient | None = None,
    http_post=_http_post_json,
) -> dict[str, Any]:
    color, title = WORK_WINDOW_STYLE.get(kind, ("blue", "⏰ [OTW] 工作时间窗口通知"))
    lines = [
        f"**仓库**：`{repository}` (`{branch}`)",
        f"**本轮运行**：{runtime_summary}",
        f"**窗口内已处理工单**：{processed_count}",
        f"**等待收尾工单**：{', '.join(pending_issues) if pending_issues else '无'}",
    ]
    if deferred_issues:
        deferred_lines = [f"- #{item['issue']}: {item['reason']}" for item in deferred_issues[:15]]
        lines.append("**暂缓未完成工单**：\n" + "\n".join(deferred_lines))
    else:
        lines.append("**暂缓未完成工单**：无")
    lines.append(f"**下次恢复**：{next_resume_text}")
    return send_notification(
        home,
        event="work_window",
        title=title,
        color=color,
        lines=lines,
        dedupe_key=dedupe_key,
        orca=orca,
        http_post=http_post,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure or test OTW Feishu notifications.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--enable", action="store_true")
    parser.add_argument("--disable", action="store_true")
    parser.add_argument("--mode", choices=MODES)
    parser.add_argument("--webhook-url")
    parser.add_argument("--webhook-secret")
    parser.add_argument("--app-id")
    parser.add_argument("--app-secret")
    parser.add_argument("--chat-id")
    parser.add_argument("--orca-bot")
    parser.add_argument("--event", action="append", default=[], help="name=on|off (e.g. work_window=off)")
    parser.add_argument("--test", action="store_true", help="Send a test notification")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    home = Path(args.state_dir).expanduser().resolve()
    cfg = load_feishu_config(home)
    changed = False
    if args.enable:
        cfg["enabled"] = True
        changed = True
    if args.disable:
        cfg["enabled"] = False
        changed = True
    if args.mode:
        cfg["mode"] = args.mode
        changed = True
    if args.webhook_url is not None:
        raw_url = args.webhook_url.strip()
        if raw_url and not raw_url.startswith(("env:", "dpapi:")):
            validate_url(raw_url, "webhook url")
        cfg["webhook"]["url"] = raw_url
        changed = True
    if args.webhook_secret is not None:
        cfg["webhook"]["secret"] = args.webhook_secret
        changed = True
    if args.app_id is not None:
        cfg["app"]["app_id"] = args.app_id
        changed = True
    if args.app_secret is not None:
        cfg["app"]["app_secret"] = args.app_secret
        changed = True
    if args.chat_id is not None:
        cfg["app"]["chat_id"] = args.chat_id
        changed = True
    if args.orca_bot is not None:
        cfg["orca_bot"]["bot_name"] = args.orca_bot
        changed = True
    for spec in args.event:
        name, sep, flag = spec.partition("=")
        if not sep or name not in EVENT_TYPES or flag.lower() not in ("on", "off"):
            raise ValueError(f"Invalid --event {spec!r}; use <event>=on|off")
        cfg["events"][name] = flag.lower() == "on"
        changed = True

    if changed and args.apply:
        save_feishu_config(home, cfg)

    out: dict[str, Any] = {"applied": bool(changed and args.apply), "config": masked_config_view(cfg)}
    if args.test:
        if not args.apply:
            out["test"] = {"preview_only": True}
        else:
            out["test"] = send_notification(
                home,
                event="work_window",
                title="[OTW] 飞书通知连通性测试",
                lines=[f"测试时间：{format_utc(datetime.now(timezone.utc))}"],
            )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
