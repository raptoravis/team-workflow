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
GENERAL_FEISHU_CONFIG_FILENAME = "general-feishu-notify.json"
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
    "failure_budget_exhausted": "连续失败或被驳回已达上限，请结合最新评论核查根因或环境问题，修复后用 `general_control.py --unblock` 恢复。",
    "worker_liveness_unverifiable": "Worker 失联且运行存活态无法核实，为防止并发写冲突已停止自动重试；请确认无残留进程后再用 `general_control.py --unblock` 恢复。",
    "unrecognized_worker_result": "Worker 已结束但未提交匹配的完成回执，请检查该 Dispatch 输出日志或模型上下文耗尽情况后解阻重派。",
    "pr_closed_without_merge": "PR 在未合并状态下被关闭，请确认工单是否仍需推进或直接关闭工单。",
    "merge_slot_uncertain": "合并请求结果暂无法确认，请核对 GitHub PR 实际合并状态后由调度器自动对账或用 `general_control.py --unblock` 解阻。",
    "delivery_git_authorization_missing": "当前工单类型缺少 commit/push 交付授权，请管理员检查安装授权（如 `--verify-commit` / `--verify-opt-commit` / `--verify-ci-branch`）。",
    "git_identity_mismatch": "工作树 Git 作者身份与本机全局个人身份不一致，请核对本机 `git config --global user.name/user.email` 及仓库局部配置。",
    "missing_verification_commands": "缺少验证命令，请配置 `checks.json` / `--verify-check` 或在工单与仓库清单中明确测试命令。",
    "ci_origin_now_green": "目标分支对应失败工作流已转绿，已暂停自动派发。若原 CI 问题已修复请直接关闭本单；若因假绿仍需落地修复，请移除 `otw:need-human`（或用 `general_control.py --unblock`）恢复派发。",
    "ci_origin_superseded": "原失败提交的 CI Run 已被新的运行或重试记录取代，已暂停自动派发，请人工核对最新 GitHub Actions 状态后决定关闭或恢复。",
    "ci_origin_unverified": "暂无法从 GitHub Actions 核实原始失败提交记录，巡检将保持只读等待并在恢复后自动重查。",
    "invalid_ci_repair_origin": "CI 修复单的原始失败元数据缺失或与当前仓库/分支不匹配，已阻止自动派发，请人工核查。",
    "ci_check_policy_human": "PR 的 CI 检查策略无法自动放行（可能缺少预期检查、被跳过或存在未识别状态），请人工核查。",
    "ci_missing_expected_checks": "PR 缺少 `configured` 策略要求的预期 CI 检查项，请核对 `--ci-check` 名称或 GitHub Actions 触发条件。",
    "ci_action_required": "GitHub Actions 处于 `ACTION_REQUIRED` 等待审批状态，请在 GitHub 页面审核放行。",
    "base_drift_human": "目标分支历史发生改写（非快进祖先）或基线异常漂移，无法安全自动推进，请人工核查 Git 历史。",
    "conflicting_stage_labels": "工单同时存在多个冲突的阶段标签，请清理至唯一有效阶段后再恢复。",
    "invalid_pr_request": "委托合并单缺少合法的 `OTW_PR_REQUEST` 格式或目标 PR 与分支不匹配，请人工核对。",
    "qa_deploy_wait_budget_exhausted": "QA 等待测试站部署对齐已超过最大次数，请检查目标分支部署流水线是否失败或停滞。",
    "qa_exhausted_wait_account": "QA 专用测试账号槽位长时间繁忙，请核查本机是否有残留浏览器进程占用锁。",
    "qa_exhausted_wait_fixture": "QA 连续缺少测试剧本或前置数据，请测试负责人准备测试数据后解阻恢复。",
    "qa_exhausted_wait_guard": "QA 请求连续命中环境/写保护拦截，请核对路径 `requires` 声明与环境能力配置。",
    "qa_exhausted_wait_benefit": "QA 测试账号免费试用/生成额度不足，请补充测试环境免费额度后解阻恢复。",
    "human_action:access": "需要外部权限、密钥或交付授权；请管理员补齐相应权限后用 `general_control.py --unblock` 恢复。",
    "human_action:decision": "存在代码无法单方裁决的产品策略或需求冲突；请负责人在原单评论明确方案后恢复。",
    "human_action:workspace": "工作树或 Git 历史状态异常；请在本机核查对应 worktree 后恢复。",
    "human_action:environment": "运行或测试环境依赖/外部服务不可用；请恢复环境后解阻。",
    "qa_action:model": "请测试环境负责人仅对测试账号核对可用模型顺序与零扣费只读查询入口，勿改共享配置。",
    "qa_action:art": "请创作测试负责人准备独立可编辑测试草稿并确认缺图恢复入口，勿改基准草稿。",
    "qa_action:identity": "请账号管理员核对测试账号归属与非管理员权限，不要提供个人凭据。",
    "qa_action:billing": "请计费负责人核对测试预留与零扣费结算状态，确认无未结费用后明确能否安全重试。",
    "qa_action:decision": "请产品负责人在原单确认争议场景的预期结果和验收标准。",
    "qa_action:access": "请环境负责人确认置顶评论所列操作的测试环境授权范围或明确拒绝。",
    "qa_action:scope": "请派单负责人按已测证据缩小剩余验收范围，明确下次只测哪条路径。",
}

DISPLAY_REASONS = {
    "dispatch_stalled": "健康检查发现待核实的问题",
    "auxiliary_stalled": "辅助自动化健康检查发现待核实的问题（主派单正常）",
    "dispatch_recovered": "健康检查告警项已恢复正常",
    "ci_origin_now_green": "目标分支原失败 CI 工作流已转绿",
    "ci_origin_superseded": "原失败提交的 CI Run 已被新记录取代",
    "base_drift_human": "目标分支历史改写或基线异常漂移",
    "failure_budget_exhausted": "工单连续失败/驳回达到预算上限",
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


def _validate_cli_secret_ref(raw: str, flag_name: str, stdin_flag: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val.startswith("env:") and val[4:].strip():
        return val
    if val.startswith("dpapi:") and val[6:].strip():
        return val
    raise ValueError(
        f"Refusing plaintext secret on {flag_name}; use env:VAR_NAME, dpapi:..., or {stdin_flag} (or '' to clear)"
    )


def _encode_stdin_secret(raw_stdin: str, stdin_flag: str) -> str:
    secret_val = raw_stdin.rstrip("\r\n")
    if not secret_val:
        raise ValueError(f"Secret read from stdin for {stdin_flag} cannot be empty")
    if secret_val.startswith(("env:", "dpapi:")):
        return secret_val
    if sys.platform == "win32":
        return dpapi_encrypt(secret_val)
    return secret_val


def load_feishu_config(
    home: Path,
    *,
    filename: str = FEISHU_CONFIG_FILENAME,
    fallback_to_primary: bool = True,
) -> dict[str, Any]:
    cfg = default_config()
    path = ensure_safe_path(Path(home) / filename)
    if fallback_to_primary and filename != FEISHU_CONFIG_FILENAME and not path.exists():
        path = ensure_safe_path(Path(home) / FEISHU_CONFIG_FILENAME)
    stored = read_json(path)
    if isinstance(stored, dict):
        cfg.update({k: v for k, v in stored.items() if k in cfg and not isinstance(cfg[k], dict)})
        for section in ("webhook", "app", "orca_bot", "events", "members"):
            if isinstance(stored.get(section), dict):
                cfg[section] = {**cfg[section], **stored[section]}
    return cfg


def save_feishu_config(home: Path, cfg: dict[str, Any], *, filename: str = FEISHU_CONFIG_FILENAME) -> Path:
    return write_json(Path(home) / filename, cfg)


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
    config_filename: str = FEISHU_CONFIG_FILENAME,
) -> dict[str, Any]:
    cfg = load_feishu_config(home, filename=config_filename)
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
    state_dedupe_key = (
        (dedupe_key if config_filename == FEISHU_CONFIG_FILENAME else f"{config_filename}:{dedupe_key}")
        if dedupe_key
        else None
    )
    if state_dedupe_key:
        last_sent = (state.get("sent") or {}).get(state_dedupe_key)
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

    if state_dedupe_key:
        # Re-read under a lock so concurrent senders (watchdog / patrol / dispatch) cannot lose each other's updates.
        with state_lock(Path(home), "feishu-notify.lock"):
            fresh = read_json(state_path, default={"sent": {}}) or {"sent": {}}
            fresh.setdefault("sent", {})[state_dedupe_key] = now_epoch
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
    parser.add_argument("--webhook-secret", help="env:VAR, dpapi:..., or '' to clear (use --webhook-secret-stdin for raw secrets)")
    parser.add_argument("--webhook-secret-stdin", action="store_true", help="Read webhook signing secret from stdin")
    parser.add_argument("--app-id")
    parser.add_argument("--app-secret", help="env:VAR, dpapi:..., or '' to clear (use --app-secret-stdin for raw secrets)")
    parser.add_argument("--app-secret-stdin", action="store_true", help="Read Feishu app secret from stdin")
    parser.add_argument("--chat-id")
    parser.add_argument("--orca-bot")
    parser.add_argument("--general", action="store_true", help="Configure independent general-feishu-notify.json channel for General reports")
    parser.add_argument("--event", action="append", default=[], help="name=on|off (e.g. work_window=off)")
    parser.add_argument("--test", action="store_true", help="Send a test notification")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)

    home = Path(args.state_dir).expanduser().resolve()
    target_filename = GENERAL_FEISHU_CONFIG_FILENAME if args.general else FEISHU_CONFIG_FILENAME
    cfg = load_feishu_config(home, filename=target_filename, fallback_to_primary=not args.general)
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
    if args.webhook_secret_stdin and args.app_secret_stdin:
        raise ValueError("Cannot combine --webhook-secret-stdin and --app-secret-stdin in a single invocation")
    if args.webhook_secret is not None and args.webhook_secret_stdin:
        raise ValueError("Cannot combine --webhook-secret and --webhook-secret-stdin")
    if args.app_secret is not None and args.app_secret_stdin:
        raise ValueError("Cannot combine --app-secret and --app-secret-stdin")

    if args.webhook_url is not None:
        raw_url = args.webhook_url.strip()
        if raw_url and not raw_url.startswith(("env:", "dpapi:")):
            validate_url(raw_url, "webhook url")
        cfg["webhook"]["url"] = raw_url
        changed = True
    if args.webhook_secret is not None:
        cfg["webhook"]["secret"] = _validate_cli_secret_ref(
            args.webhook_secret, "--webhook-secret", "--webhook-secret-stdin"
        )
        changed = True
    elif args.webhook_secret_stdin:
        cfg["webhook"]["secret"] = _encode_stdin_secret(sys.stdin.read(), "--webhook-secret-stdin")
        changed = True
    if args.app_id is not None:
        cfg["app"]["app_id"] = args.app_id
        changed = True
    if args.app_secret is not None:
        cfg["app"]["app_secret"] = _validate_cli_secret_ref(
            args.app_secret, "--app-secret", "--app-secret-stdin"
        )
        changed = True
    elif args.app_secret_stdin:
        cfg["app"]["app_secret"] = _encode_stdin_secret(sys.stdin.read(), "--app-secret-stdin")
        changed = True
    if args.chat_id is not None:
        cfg["app"]["chat_id"] = args.chat_id
        changed = True
    if args.orca_bot is not None:
        cfg["orca_bot"]["bot_name"] = args.orca_bot
        if (
            not args.mode
            and args.orca_bot.strip()
            and not args.webhook_url
            and not args.app_id
            and not resolve_secret((cfg.get("webhook") or {}).get("url"))
            and not ((cfg.get("app") or {}).get("app_id") and (cfg.get("app") or {}).get("chat_id"))
        ):
            cfg["mode"] = "orca_bot"
        changed = True
    for spec in args.event:
        name, sep, flag = spec.partition("=")
        if not sep or name not in EVENT_TYPES or flag.lower() not in ("on", "off"):
            raise ValueError(f"Invalid --event {spec!r}; use <event>=on|off")
        cfg["events"][name] = flag.lower() == "on"
        changed = True

    if changed and args.apply:
        save_feishu_config(home, cfg, filename=target_filename)

    out: dict[str, Any] = {"applied": bool(changed and args.apply), "channel": target_filename, "config": masked_config_view(cfg)}
    if args.test:
        if not args.apply:
            out["test"] = {"preview_only": True}
        else:
            out["test"] = send_notification(
                home,
                event="work_window",
                title="[OTW] 飞书通知连通性测试",
                lines=[f"测试时间：{format_utc(datetime.now(timezone.utc))}"],
                config_filename=target_filename,
            )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
