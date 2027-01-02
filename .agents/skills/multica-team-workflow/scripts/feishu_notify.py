"""Feishu (Lark) human-intervention notifications with smart @mentions (Webhook & Self-built App)."""

import argparse
import base64
import copy
import getpass
import hashlib
import hmac
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import multica_api
from native_contract import FEISHU_NOTIFY_MARKER
from native_autopilots import TITLES as AUTOPILOT_TITLES
from native_health import PY_DISPATCH_MARKER as PY_DISPATCH_MARKER, check_admin_cache_locks, dispatch_instruction_support
from resources import save


FEISHU_CONFIG_FILENAME = "feishu-notify.json"
FEISHU_STATE_FILENAME = "feishu-notify-state.json"
GENERAL_FEISHU_CONFIG_FILENAME = "general-feishu-notify.json"
EVENT_TYPES = ("need_human", "manual_merge", "system_block", "worker_alert", "work_window", "issue_completed")
MODES = ("auto", "webhook", "app")
RECEIVE_ID_TYPES = ("chat_id", "open_id", "user_id")
DEFAULT_RECEIVE_ID_TYPE = "chat_id"
DEFAULT_BASE_URL = "https://open.feishu.cn"
DEFAULT_DEDUPE_SECONDS = 21600  # 6 hours
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

EVENT_STYLE = {
    "issue_completed": ("green", "✅ [MTW] 您提交的工单已完成"),
    "recovered": ("green", "[MTW] 阻塞已解除"),

    "general_quality": ("blue", AUTOPILOT_TITLES["general_quality"]),
    "general_commits": ("blue", AUTOPILOT_TITLES["general_commits"]),
    "general_release": ("blue", AUTOPILOT_TITLES["general_release"]),
    "general_test": ("blue", "[MTW] General 通知验证"),
    "general_daily": ("blue", AUTOPILOT_TITLES["general_daily"]),
    "general_weekly": ("blue", AUTOPILOT_TITLES["general_weekly"]),
    "general_patrol": ("orange", AUTOPILOT_TITLES["general_patrol"]),
    "need_human": ("red", "[MTW] 工单待处理"),
    "manual_merge": ("blue", "🔀 [MTW] PR 已通过 CI，等待人工合并"),
    "system_block": ("red", "⛔ [MTW] 调度/系统异常需要人工处理"),
    "worker_alert": ("orange", "⚠️ [MTW] 请恢复可用的执行节点"),
    "work_window": ("blue", "⏰ [MTW] 工作时间窗口通知"),
}

WORK_WINDOW_STYLE = {
    "work_window_expired_draining": ("orange", "⏰ [MTW] 工作时间窗口已到期，正在收尾剩余工单"),
    "work_window_expired_paused": ("blue", "⏸️ [MTW] 工作时间窗口已到期，托管自动化已暂停"),
    "work_window_drain_paused": ("green", "✅ [MTW] 工作窗口收尾完成，托管自动化已暂停"),
}

SYSTEM_BLOCK_STYLE = {
    "auxiliary_stalled": ("orange", "⚠️ [MTW] 辅助自动化巡检提醒（主派单正常）"),
}

SILENT_RUN_STYLE = ("orange", "⚠️ [MTW] 执行节点长耗时提醒（流程未中断）")

REASON_HINTS = {
    "manual_issue_completed": "请查看原单中的处理结果、验收和交付记录。",
    "intervention_recovered": "该工单已解除人工介入或进入终态，请以原单最新进度为准。",
    "intervention_pending": "该工单仍等待处理。请技术负责人核对原单处理记录、明确接手人，并在满足恢复条件后解阻。",
    "protection_recovered": "调度积压已消退，原暂停的受管规则已恢复。请以新心跳为准。",
    "ci_approval_required": "请仓库审批人在 GitHub Actions 或 PR 的 Checks 中核实并批准所需任务。通过后自动继续，不要修改代码绕过审批。",
    "ci_infrastructure": "请 CI 管理员检查 Runner、额度和任务取消原因，在原提交上恢复失败检查。巡检会重新读取结果。",
    "incomplete_ci_snapshot": "请管理员核对目标分支 Actions 历史读取权限与分页结果，恢复完整记录后巡检会继续。",
    "no_available_ci_workers": "请管理员核对同机 Dev、Review、Verify 节点和 CI 授权，恢复后自动建修复单。",
    "mergeability_pending": "目标分支与 PR 均未变化，GitHub 却长时间无法给出可合并状态；请仓库管理员检查 PR 的合并条件和分支保护，状态明确后自动复查。",
    "workspace_not_ready": "请节点负责人检查工作树初始化、磁盘和权限，保留未提交改动，恢复 ready 后自动重查。",
    "qa_precheck_timeout": "请部署负责人对照目标提交检查测试站部署和版本接口，恢复后会自动派测。",
    "qa_exhausted_wait_fixture": "请测试负责人按原单【QA 暂缓】补齐测试数据，记录复验入口后解阻。",
    "qa_exhausted_wait_guard": "请环境负责人检查测试请求保护及合法调用频率，确认恢复条件后解阻。",
    "qa_exhausted_wait_account": "请账号管理员核对测试账号锁和活动 Run，确认有可用专用账号后解阻。",
    "qa_exhausted_wait_benefit": "请计费负责人核实免费权益刷新和结算，确认可零扣费复验后解阻。",
    "issue_data_invalid": "请管理员核对原单票据和提示字段，按原 Run 修复损坏的数据。修复后自动复查。",
    "issue_io_unavailable": "请管理员核对工单访问权限和最近一次写入，恢复后调度器会复查，不要重放写入。",
    "merge_slot_uncertain": "请技术负责人核对该 PR、合并票据、Verify Run 和目标分支。结果确认前请勿重发合并请求或清锁。",
    "intake_uncertain": "请管理员按 CONTROL 保留键及工单标记核对提单 Run 和唯一原单，避免重复创建。核对完成后复查来源与类型。",
    "issue_metadata_capacity": "请管理员核对原单的交接记录，归档过期元数据。保留当前票据、提单请求和回执，勿重复建单或重跑旧票。",
    "dispatch_access_denied": "请管理员核对调度节点的登录状态和访问权限。恢复权限后等待下一轮调度。",
    "dispatch_binding_mismatch": "请管理员核对 CONTROL、工作区和自动化的归属与安装配置，确认绑定正确后再恢复调度。",
    "dispatch_stalled": "请按下方各项现象逐一核查；恢复后等待巡检复查。不要仅凭告警重跑旧任务。",
    "auxiliary_stalled": "主开发/派单链路未受影响；请按下方各项现象逐一核查，恢复后等待巡检复查。不要仅凭告警重跑旧任务。",
    "dispatch_recovered": "此前巡检告警的异常项已恢复正常，无需再人工介入。",
    "handoff_incomplete": "请技术负责人对照负责人、票据及最后一次 Run 核对中断的交接，勿重跑旧票。",
    "uncertain_assignment": "请管理员核对原单负责人、票据与 Run 历史。确认没有重复执行后恢复原阶段。",
    "claim_assignee_mismatch": "请管理员核实原 Run 和现负责人，确认是否已人工接手，勿重复派单。",

    "unrecognized_worker_result": "节点返回了未识别的结果。请节点负责人核实最后一次 Run 和票据，确认实际完成的步骤。",
    "terminal_claim_mismatch": "已结束 Run 与票据归属不一致。请技术负责人核对节点、票据和最后一次运行结果。",
    "claim_ticket_mismatch": "当前派单记录与票据不匹配。请管理员核对最近一次有效派单，不要手工重跑。",
    "unfinished_qa_session_creation": "QA 建单结果无法安全恢复。请管理员对照 CONTROL 查找原单，核实创建者、标签和运行记录，避免重复建单。",
    "duplicate_qa_session_creation": "同一次 QA 派测匹配到多张工单。请管理员确认唯一原单和在途 Run，保留原始证据。",
    "creation_unknown": "QA 建单结果不明。请管理员按 CONTROL 中的标记核查全部工单和运行记录，不要重复建单。",
    "github_read_unavailable": "GitHub 读取重试后仍不可用。请管理员检查调度机的网络和仓库读取权限，恢复后由巡检继续。",
    "github_checks_unavailable": "GitHub 未返回可核实的检查结果。请仓库管理员核对检查读取权限和目标提交的检查记录。",
    "github_check_pending": "PR 检查长时间未完成。请仓库管理员查看对应提交的检查是否仍在排队或缺少结果。",
    "merge_file_evidence_pending": "合并后的文件证据不完整。请仓库管理员核实合并提交、父提交和文件树是否可以读取。",
    "handoff_state_mismatch": "交接中工单发生变化。请技术负责人核对负责人、阶段和最后一次已消费票据，保留现场。",
    "handoff_ticket_mismatch": "交接记录与当前票据不一致。请技术负责人核对最近 Run 和票据归属，禁止手工重跑。",
    "handoff_evidence_mismatch": "交接证据与目标阶段不匹配。请技术负责人核对候选版本和审查、验收记录。",
    "completion_unknown": "关单结果不明。请技术负责人确认是否有人重开工单，核对实际交付结果后处理原单。",
    "invalid_qa_path": "QA 路径标记不完整。请测试负责人对照功能清单修复原单路径，保留原票据。",
    "invalid_qa_retry": "QA 暂缓记录损坏。请测试负责人核对原单的等待原因、票据和重试时间。",
    "required_worker_unavailable": "当前阶段找不到满足路由、同机、工作树或授权要求的节点。请管理员核对该角色及配套节点的 Runtime、并发登记、工作树和交付授权。",
    "uncertain_claim_budget_exceeded": "派单确认连续超时，已达最大重试次数，请核查工单负责人与在途 Run。",
    "ci_reject_budget_exhausted": "CI 失败修复已达最大重试次数，请人工排查失败用例或环境问题。",
    "ci_origin_now_green": "目标分支对应失败工作流已转绿，已暂停自动派发。若原 CI 问题已修复请直接关闭本单；若因 diff 范围检查未覆盖原文件等假绿情况仍需落地修复，请恢复 Todo、清空负责人，最后移除 mtw:need-human 恢复派发。",
    "ci_origin_superseded": "原失败提交的 CI Run 已被新的运行或重试记录取代，已暂停自动派发，请人工核对最新 GitHub Actions 状态后决定关闭或恢复。",
    "ci_origin_unverified": "暂无法从 GitHub Actions 核实原始失败提交记录，巡检将保持只读等待并在恢复后自动重查。",
    "invalid_ci_repair_origin": "CI 修复单的原始失败元数据（mtw_ci_origin）缺失或与当前仓库/分支不匹配，已阻止自动派发，请人工核查。",
    "ci_check_policy_human": "PR 的 CI 检查策略无法自动放行（可能缺少预期检查、被跳过或存在未识别检查），请人工核查。",
    "base_drift_human": "目标分支历史发生改写或基线异常漂移，无法安全自动推进，请人工核查 Git 历史。",
    "conflicting_stage_labels": "工单同时存在多个冲突的阶段标签，请清理至唯一有效阶段后再恢复。",
    "post_merge_verification_failed": "PR 合并后的版本校验未通过，请核查目标分支提交与合并状态。",
    "pr_identity_mismatch": "工单记录的 PR 身份或仓库/分支与远端不一致，请人工核对。",
    "published_commit_tree_mismatch": "请仓库管理员核对 PR 实际提交和已验收的文件树，确认可交付的版本。核实前不要合并。",
    "catalog_publish_denied": "请仓库管理员决定是否授权发布功能清单，并在原单记录授权范围或拒绝理由。",
    "testcase_publish_denied": "请仓库管理员决定是否授权发布测试用例，并在原单记录授权范围或拒绝理由。",
    "incomplete_ci_published_chain": "工单缺少完整的发布与验收链证据，已停止自动流转。",
    "invalid_base_or_commit_sha": "工单记录的基线或提交 SHA 无效，请人工核对。",
    "invalid_pr_request": "人工 PR 合并请求格式或前置校验未通过，请核对工单描述与权限。",
    "pr_request_identity_mismatch": "请提单人核对 PR 所属仓库和目标分支，确认要合并的 PR。",
    "pr_request_merged_verification_failed": "请仓库管理员核对已合并的 PR 与目标分支实际提交，勿重复合并。",
    "pr_request_outdated_or_closed": "PR 已关闭或基线过期。请提单人决定撤销请求还是更新 PR 后重新提交。",
    "pr_request_conflicting_or_behind": "请 PR 作者处理冲突或同步目标分支，再请求合并。",
    "pr_request_unmergeable": "GitHub 返回该 PR 当前不可合并，请人工处理。",
    "qa_deploy_wait_exceeded": "QA 等待测试站部署同步超时，请检查发布流水线。",
    "qa_reported_human": "QAbot 主动上报需要人工介入，请查看工单评论详情。",
    "deploy_workflow_failed": "目标分支部署工作流失败，请排查部署流水线后重试。",
    "merge_policy_manual": "项目当前配置为人工合并策略（manual），请在 GitHub 审查并合并该 PR。",
    "no_authorized_auto_merge_verify": "当前项目虽为自动合并模式，但没有获授权且可用的 Verify 节点可执行合并，请人工合并或补齐 Verify 合并授权。",
    "auto_merge_verify_unavailable": "具备自动合并授权的 Verify 节点当前离线、冷却或配置不匹配，请人工合并或恢复对应节点。",
    "invalid_work_window": "CONTROL 工单中的工作窗口配置格式异常，调度已停止写入，请人工修复。",
    "invalid_work_schedule": "CONTROL 工单中的循环工作时间排班配置格式异常，调度已停止写入，请人工修复。",
    "work_window_expired_draining": "已停止探索新问题和创建新工单；截止前已有的未结工单将继续正常派发、开发、审查、验收与按授权合并，全部收尾后自动暂停并再次通知。",
    "work_window_expired_paused": "托管自动化已暂停（项目日报/周报保持独立排期）；如需恢复请运行 work_window.py --resume。",
    "work_window_drain_paused": "托管自动化已暂停（项目日报/周报保持独立排期）；如需恢复请运行 work_window.py --resume。",
    "protection_paused": "检测到额度耗尽或派单队列积压，自动化已触发保护暂停，请核查并在确认恢复后人工解冻。",
    "native_health_protection_pause": "健康检查保护已暂停全部受管自动化，请确认额度与运行队列恢复后再手动恢复。",
    "all_workers_cooling": "该角色的可用节点都处于冷却期。到期后自动恢复派发，如需提前处理请管理员核对备用节点和额度。",
    "all_workers_unavailable": "没有在线且配置有效的执行节点。请节点负责人核对下列 Runtime、并发登记和授权，恢复后巡检会自动派发。",
}


def default_config():
    return {
        "version": 1,
        "enabled": True,
        "mode": "auto",
        "webhook": {
            "url": "",
            "secret": "",
        },
        "app": {
            "app_id": "",
            "app_secret": "",
            "chat_id": "",
            "receive_id_type": DEFAULT_RECEIVE_ID_TYPE,
            "base_url": DEFAULT_BASE_URL,
        },
        "members": {},
        "default_mentions": [],
        "fallback_mention_all": False,
        "dedupe_seconds": DEFAULT_DEDUPE_SECONDS,
        "events": {name: name != "work_window" for name in EVENT_TYPES},
        "multica_app_url": "",
    }


def _check_safe_file(path):
    path = Path(path)
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        raise ValueError(f"Refusing symlinked Feishu file: {path}")
    if path.exists() and path.resolve() != path.absolute():
        raise ValueError(f"Redirected Feishu file: {path}")
    return path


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


def dpapi_encrypt(plaintext):
    """Encrypt a secret string using Windows current-user DPAPI, returning 'dpapi:<base64>'."""
    if sys.platform != "win32":
        raise ValueError("DPAPI secret encryption requires Windows")
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("Cannot DPAPI-encrypt an empty secret")
    ctypes, wintypes, DATA_BLOB, crypt32, kernel32 = _dpapi_binding()
    raw = plaintext.encode("utf-8")
    buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "mtw-feishu", None, None, None, 0x1, ctypes.byref(out_blob)):
        raise ValueError("Windows DPAPI encryption failed")
    try:
        encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))
    return "dpapi:" + base64.b64encode(encrypted).decode("ascii")


def dpapi_decrypt(token):
    """Decrypt a base64 Windows current-user DPAPI payload."""
    if sys.platform != "win32":
        raise ValueError("DPAPI secrets require Windows")
    payload = (token or "").strip()
    if payload.startswith("dpapi:"):
        payload = payload[6:].strip()
    if not payload:
        return ""
    try:
        encrypted = base64.b64decode(payload, validate=True)
    except Exception as exc:
        raise ValueError("Malformed DPAPI secret payload") from exc
    if not encrypted:
        return ""
    ctypes, wintypes, DATA_BLOB, crypt32, kernel32 = _dpapi_binding()
    buf = ctypes.create_string_buffer(encrypted, len(encrypted))
    in_blob = DATA_BLOB(len(encrypted), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)):
        raise ValueError("Windows DPAPI decryption failed for current user")
    try:
        decrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))
    return decrypted.decode("utf-8").strip()


def _resolve_secret_value(raw, env_fallback=None):
    val = (raw or "").strip() if isinstance(raw, str) else ""
    if val.startswith("env:"):
        var_name = val[4:].strip()
        if not var_name:
            return ""
        return os.environ.get(var_name, "").strip()
    if val.startswith("dpapi:"):
        return dpapi_decrypt(val)
    if val:
        return val
    if env_fallback:
        return os.environ.get(env_fallback, "").strip()
    return ""


def _validate_url(url, label):
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError(f"Invalid {label}: must be an https:// URL")


def _mask_secret(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    s = value.strip()
    if s.startswith("env:"):
        return s
    if s.startswith("dpapi:"):
        return "dpapi:****"
    if s.startswith("http://") or s.startswith("https://"):
        parsed = urllib.parse.urlparse(s)
        parts = parsed.path.rstrip("/").split("/")
        if parts and parts[-1]:
            tail = parts[-1]
            masked_tail = ("****" + tail[-4:]) if len(tail) > 4 else "****"
            parts[-1] = masked_tail
        return parsed._replace(path="/".join(parts), query="", fragment="").geturl()
    if len(s) <= 12:
        return "****"
    return s[:2] + "****" + s[-4:]


def redact_config(config):
    out = copy.deepcopy(config)
    if isinstance(out.get("webhook"), dict):
        out["webhook"]["url"] = _mask_secret(out["webhook"].get("url", ""))
        out["webhook"]["secret"] = _mask_secret(out["webhook"].get("secret", ""))
    if isinstance(out.get("app"), dict):
        out["app"]["app_id"] = _mask_secret(out["app"].get("app_id", ""))
        out["app"]["app_secret"] = _mask_secret(out["app"].get("app_secret", ""))
    if isinstance(out.get("members"), dict):
        for entry in out["members"].values():
            if isinstance(entry, dict):
                entry.pop("open_ids", None)
                if entry.get("open_id_app_id"):
                    entry["open_id_app_id"] = _mask_secret(entry["open_id_app_id"])
    for ref in out.get("default_mentions", []):
        if isinstance(ref, dict) and ref.get("open_id_app_id"):
            ref["open_id_app_id"] = _mask_secret(ref["open_id_app_id"])
    return out


def normalize_config(raw):
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg
    if "enabled" in raw:
        cfg["enabled"] = bool(raw["enabled"])
    mode = raw.get("mode", "auto")
    if mode not in MODES:
        raise ValueError(f"Unsupported Feishu notify mode: {mode!r}; expected one of {', '.join(MODES)}")
    cfg["mode"] = mode

    if isinstance(raw.get("webhook"), dict):
        cfg["webhook"]["url"] = str(raw["webhook"].get("url") or "").strip()
        cfg["webhook"]["secret"] = str(raw["webhook"].get("secret") or "").strip()
    if isinstance(raw.get("app"), dict):
        cfg["app"]["app_id"] = str(raw["app"].get("app_id") or "").strip()
        cfg["app"]["app_secret"] = str(raw["app"].get("app_secret") or "").strip()
        cfg["app"]["chat_id"] = str(raw["app"].get("chat_id") or "").strip()
        rid_type = str(raw["app"].get("receive_id_type") or DEFAULT_RECEIVE_ID_TYPE).strip()
        if rid_type not in RECEIVE_ID_TYPES:
            raise ValueError(f"Unsupported receive_id_type: {rid_type!r}")
        cfg["app"]["receive_id_type"] = rid_type
        cfg["app"]["base_url"] = str(raw["app"].get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")

    routes = raw.get("routes", {})
    if not isinstance(routes, dict) or not all(
            isinstance(ids, list) and all(isinstance(uid, str) and uid.strip() and uid != "all" for uid in ids)
            for ids in routes.values()):
        raise ValueError("Invalid Feishu routes")
    cfg["routes"] = routes
    if isinstance(raw.get("members"), dict):
        cleaned_members = {}
        for uid, entry in raw["members"].items():
            if not isinstance(uid, str) or not uid.strip():
                continue
            if isinstance(entry, str):
                e = entry.strip()
                if e.startswith("ou_"):
                    cleaned_members[uid] = {"name": "", "open_id": e, "user_id": "", "email": "", "mobile": ""}
                else:
                    cleaned_members[uid] = {"name": "", "open_id": "", "user_id": e, "email": "", "mobile": ""}
            elif isinstance(entry, dict):
                cleaned = {
                    "name": str(entry.get("name") or "").strip(),
                    "open_id": str(entry.get("open_id") or "").strip(),
                    "user_id": str(entry.get("user_id") or "").strip(),
                    "email": str(entry.get("email") or "").strip(),
                    "mobile": str(entry.get("mobile") or "").strip(),
                }
                oid_app = str(entry.get("open_id_app_id") or "").strip()
                if oid_app:
                    cleaned["open_id_app_id"] = oid_app
                if entry.get("contact_field") in ("email", "mobile"):
                    cleaned["contact_field"] = entry["contact_field"]
                if isinstance(entry.get("open_ids"), dict):
                    cleaned["open_ids"] = {
                        key.strip(): oid.strip() for key, oid in entry["open_ids"].items()
                        if isinstance(key, str) and key.strip() and isinstance(oid, str) and oid.strip()
                    }
                cleaned_members[uid] = cleaned
        cfg["members"] = cleaned_members

    if isinstance(raw.get("default_mentions"), list):
        cfg["default_mentions"] = [x for x in raw["default_mentions"] if isinstance(x, (str, dict)) and x]
    cfg["fallback_mention_all"] = bool(raw.get("fallback_mention_all", False))
    dedupe = raw.get("dedupe_seconds", DEFAULT_DEDUPE_SECONDS)
    if not isinstance(dedupe, int) or isinstance(dedupe, bool) or dedupe < 0:
        raise ValueError("dedupe_seconds must be a non-negative integer")
    cfg["dedupe_seconds"] = dedupe

    if isinstance(raw.get("events"), dict):
        for name in EVENT_TYPES:
            if name in raw["events"]:
                cfg["events"][name] = bool(raw["events"][name])

    app_url = str(raw.get("multica_app_url") or "").strip().rstrip("/")
    cfg["multica_app_url"] = _validate_url(app_url, "multica_app_url") if app_url else ""
    return cfg


def load_config(path):
    p = _check_safe_file(path)
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    return normalize_config(data)


def load_general_config(home, *, raise_on_decrypt_error=False):
    """Load Generalbot's dedicated Feishu app config. Never inherit Issuebot's environment or webhook."""
    try:
        config = load_config(Path(home) / GENERAL_FEISHU_CONFIG_FILENAME)
    except (OSError, ValueError):
        if raise_on_decrypt_error:
            raise
        # Do not print parser errors, which can contain values from the config.
        print("General 飞书配置读取失败，已忽略该配置，请检查 general-feishu-notify.json。", file=sys.stderr)
        return None
    if not config or not config["enabled"]:
        return None
    app = config["app"]
    if (config["mode"] != "app" or app["receive_id_type"] != "chat_id"
            or app["base_url"] not in ("https://open.feishu.cn", "https://open.larksuite.com")
            or not all(app[k] for k in ("app_id", "app_secret", "chat_id"))
            or any(str(app[k]).strip().lower().startswith("env:") for k in ("app_id", "app_secret", "chat_id"))):
        return None
    raw_secret = app["app_secret"]
    if raw_secret.startswith("dpapi:"):
        try:
            decrypted_secret = dpapi_decrypt(raw_secret[6:]).strip()
        except ValueError:
            if raise_on_decrypt_error:
                raise
            return None
        if not decrypted_secret:
            if raise_on_decrypt_error:
                raise ValueError("Empty decrypted DPAPI app_secret")
            return None
    else:
        decrypted_secret = raw_secret.strip()
    try:
        base_url = _validate_url(app["base_url"], "app.base_url")
    except ValueError:
        if raise_on_decrypt_error:
            raise
        return None
    app_id = str(app["app_id"]).strip()
    chat_id = str(app["chat_id"]).strip()
    if not (app_id and decrypted_secret and chat_id):
        return None
    config["app"] = {
        "app_id": app_id,
        "app_secret": decrypted_secret,
        "chat_id": chat_id,
        "receive_id_type": app["receive_id_type"],
        "base_url": base_url,
    }
    return config


def _resolve_app_id_safe(config):
    if not isinstance(config, dict):
        return ""
    app = config.get("app")
    if not isinstance(app, dict):
        return ""
    try:
        return _resolve_secret_value(app.get("app_id"), "MTW_FEISHU_APP_ID")
    except ValueError:
        return ""


def _member_open_id(entry, config_app_id, active_app_id):
    if active_app_id and active_app_id in entry.get("open_ids", {}):
        return entry["open_ids"][active_app_id]
    owner = entry.get("open_id_app_id") or config_app_id
    return entry.get("open_id", "") if owner == active_app_id else ""


def _set_member_open_id(entry, oid, config_app_id, active_app_id):
    # Keep the original channel's binding available for fallback and legacy routes.
    if active_app_id and active_app_id != config_app_id:
        entry.setdefault("open_ids", {})[active_app_id] = oid
    else:
        entry["open_id"] = oid
        entry.pop("open_id_app_id", None)
        if active_app_id:
            entry["open_id_app_id"] = active_app_id
            entry.get("open_ids", {}).pop(active_app_id, None)


def _operational_context(home):
    """Only a current native installation can opt into the General transport."""
    try:
        path = _check_safe_file(home / "native.json")
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _merge_operational_with_general(base_cfg, gen_cfg):
    """Combine operational notification settings with Generalbot's Feishu app transport."""
    merged = copy.deepcopy(base_cfg) if base_cfg is not None else default_config()
    base_app_id = _resolve_app_id_safe(base_cfg) if base_cfg is not None else ""
    gen_app_id = gen_cfg["app"]["app_id"]
    old_oid_to_uid = {}
    for uid, entry in merged["members"].items():
        original = _member_open_id(entry, base_app_id, base_app_id)
        if original:
            old_oid_to_uid.setdefault(original, uid)
        entry["open_id"] = _member_open_id(entry, base_app_id, gen_app_id)
        entry.pop("open_ids", None)
        entry.pop("open_id_app_id", None)
        if entry["open_id"]:
            entry["open_id_app_id"] = gen_app_id

    merged["enabled"] = True
    merged["mode"] = "app"
    merged["app"] = copy.deepcopy(gen_cfg["app"])

    if base_app_id != gen_app_id:
        def remap(ref):
            if isinstance(ref, str):
                return old_oid_to_uid.get(ref) if ref.startswith("ou_") else ref
            oid = ref.get("open_id") or ref.get("feishu_id") or ""
            owner = ref.get("open_id_app_id") or base_app_id
            if not str(oid).startswith("ou_") or owner == gen_app_id:
                return ref
            # A foreign app's ID can identify a workspace member, but cannot be sent as-is.
            clean = {k: v for k, v in ref.items() if k not in ("open_id", "feishu_id", "open_id_app_id")}
            if owner == base_app_id and oid in old_oid_to_uid:
                clean.setdefault("id", old_oid_to_uid[oid])
            return clean

        merged["default_mentions"] = list(filter(None, map(remap, merged["default_mentions"])))
        merged["routes"] = {
            name: list(dict.fromkeys(filter(None, map(remap, ids))))
            for name, ids in merged.get("routes", {}).items()
        }

    return merged


def resolve_operational_config(cache_dir, *, base_cfg=None, native_ctx=None):
    """Resolve effective operational Feishu config, preferring Generalbot's app when configured."""
    if not cache_dir:
        return (copy.deepcopy(base_cfg), "feishu") if base_cfg is not None else (None, None)
    base = Path(cache_dir)
    if base_cfg is None:
        base_cfg = load_config(base / FEISHU_CONFIG_FILENAME)
    if base_cfg is not None and not base_cfg.get("enabled"):
        return copy.deepcopy(base_cfg), "feishu"
    if native_ctx is None:
        native_ctx = _operational_context(base)
    gen_cfg = load_general_config(base) if _native_generalbot_name(native_ctx) else None
    if gen_cfg is not None:
        return _merge_operational_with_general(base_cfg, gen_cfg), "general"
    if base_cfg is not None:
        return copy.deepcopy(base_cfg), "feishu"
    return None, None


def load_state(path):
    p = _check_safe_file(path)
    if not p.exists():
        return {"version": 1, "sent": {}, "open_id_cache": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        return {"version": 1, "sent": {}, "open_id_cache": {}}
    if not isinstance(data, dict):
        return {"version": 1, "sent": {}, "open_id_cache": {}}
    sent = data.get("sent") if isinstance(data.get("sent"), dict) else {}
    cache = data.get("open_id_cache") if isinstance(data.get("open_id_cache"), dict) else {}
    return {"version": 1, "sent": dict(sent), "open_id_cache": dict(cache)}


def _invalidate_member_cache(path, changed):
    """Drop stale aliases for edited bindings without resetting notification dedupe."""
    if not changed or not path.exists():
        return
    from installation_lock import installation_lock
    suffixes = set()
    for uid, entry in changed:
        suffixes.add(f":uid:{uid}")
        for field in ("name", "email", "mobile"):
            if entry.get(field):
                suffixes.add(f":{field}:{entry[field].strip().lower()}")
    suffixes = tuple(suffixes)
    with installation_lock(path.parent / "feishu-state", "feishu notify state"):
        state = load_state(path)
        cache = state["open_id_cache"]
        for key in list(cache):
            if (":" + key).endswith(suffixes):
                del cache[key]
        save(path, state)


def resolve_app_credentials(config):
    """Return resolved app credentials (without requiring chat_id) when app_id & app_secret are set."""
    app_id = _resolve_secret_value(config["app"].get("app_id"), "MTW_FEISHU_APP_ID")
    app_secret = _resolve_secret_value(config["app"].get("app_secret"), "MTW_FEISHU_APP_SECRET")
    if not (app_id and app_secret):
        return None
    base_url = (config["app"].get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    return {
        "app_id": app_id,
        "app_secret": app_secret,
        "chat_id": _resolve_secret_value(config["app"].get("chat_id"), "MTW_FEISHU_CHAT_ID"),
        "receive_id_type": config["app"].get("receive_id_type") or DEFAULT_RECEIVE_ID_TYPE,
        "base_url": _validate_url(base_url, "app.base_url"),
    }


def resolve_effective_mode(config):
    """Return ('webhook'|'app'|None, resolved_credentials_dict)."""
    wh_url = _resolve_secret_value(config["webhook"].get("url"), "MTW_FEISHU_WEBHOOK_URL")
    wh_secret = _resolve_secret_value(config["webhook"].get("secret"), "MTW_FEISHU_WEBHOOK_SECRET")
    app_id = _resolve_secret_value(config["app"].get("app_id"), "MTW_FEISHU_APP_ID")
    app_secret = _resolve_secret_value(config["app"].get("app_secret"), "MTW_FEISHU_APP_SECRET")
    chat_id = _resolve_secret_value(config["app"].get("chat_id"), "MTW_FEISHU_CHAT_ID")
    base_url = (config["app"].get("base_url") or DEFAULT_BASE_URL).rstrip("/")
    receive_id_type = config["app"].get("receive_id_type") or DEFAULT_RECEIVE_ID_TYPE

    mode = config.get("mode", "auto")
    if mode == "webhook":
        if not wh_url:
            return None, {}
        return "webhook", {"url": _validate_url(wh_url, "webhook.url"), "secret": wh_secret}
    if mode == "app":
        if not (app_id and app_secret and chat_id):
            return None, {}
        return "app", {
            "app_id": app_id,
            "app_secret": app_secret,
            "chat_id": chat_id,
            "receive_id_type": receive_id_type,
            "base_url": _validate_url(base_url, "app.base_url"),
        }
    # mode == "auto": prefer app when fully configured, else webhook
    if app_id and app_secret and chat_id:
        return "app", {
            "app_id": app_id,
            "app_secret": app_secret,
            "chat_id": chat_id,
            "receive_id_type": receive_id_type,
            "base_url": _validate_url(base_url, "app.base_url"),
        }
    if wh_url:
        return "webhook", {"url": _validate_url(wh_url, "webhook.url"), "secret": wh_secret}
    return None, {}


def generate_webhook_sign(timestamp, secret):
    """Feishu Custom Bot Webhook HMAC-SHA256 signature."""
    string_to_sign = f"{int(timestamp)}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _default_http_post(url, payload, headers=None, timeout=15):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
        except OSError:
            pass
        finally:
            exc.close()
        raise RuntimeError(f"Feishu HTTP {exc.code}: {err_body or exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Feishu network error: {exc.reason}") from None


def _default_http_get(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
        except OSError:
            pass
        finally:
            exc.close()
        raise RuntimeError(f"Feishu HTTP {exc.code}: {err_body or exc.reason}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Feishu network error: {exc.reason}") from None


HUMAN_ACTIONS = {
    "delivery": "已有交付准备记录，但提交结果不明。请节点负责人核对本单工作树的 HEAD、暂存树和远端分支，确认是否已经提交，勿重复提交。",
    "git_identity": "Git 提交身份未通过检查。请节点负责人核对本机全局个人身份与工作树实际身份，在原单确认已修复，勿公开邮箱。",
    "pr": "无法唯一确认交付 PR。请技术负责人按目标分支、来源分支和提交版本查明唯一 PR，在原单记录链接，不要重复创建。",
    "merge": "无法确认合并结果。请技术负责人核对 GitHub PR、目标分支及合并票据，确认实际合并状态后回填原单，禁止重复合并。",
    "access": "缺少必要授权。请节点负责人核对原单列出的权限，按最小范围授权或明确拒绝，再由技术负责人确认是否继续。",
    "decision": "需求或验收条件有冲突。请需求负责人在原单选定预期行为，并给出可验证的验收条件。",
}


# A stop in the workflow does not by itself establish a task for a person.
# Keep the allowed actions separate from the larger vocabulary of diagnostic hints.
ACTION_TITLES = {
    "access": "请确认授权范围",
    "decision": "请决定验收标准",
    "scope": "请确定验收范围",
    "identity": "请核实测试账号权限",
    "billing": "请核实扣费与结算",
    "git_identity": "请修复 Git 提交身份",
    "delivery": "请确认提交是否完成",
    "pr": "请确认交付 PR",
    "merge": "请核实合并结果",
}
ISSUE_ACTION_TITLES = {
    "catalog_publish_denied": "请决定是否授权发布功能清单",
    "testcase_publish_denied": "请决定是否授权发布测试用例",
    "ci_origin_now_green": "请决定是否关闭 CI 修复单",
    "ci_origin_superseded": "请决定是否继续修复 CI",
    "ci_check_policy_human": "请核实 PR 检查策略",
    "pr_request_ci_human": "请核实 PR 检查结果",
    "base_drift_human": "请核对目标分支历史",
    "published_commit_tree_mismatch": "请核对交付版本",
    "post_merge_verification_failed": "请核实合并结果",
    "pr_identity_mismatch": "请核实交付 PR",
    "pr_request_identity_mismatch": "请确认合并目标",
    "pr_request_merged_verification_failed": "请核实合并结果",
    "pr_request_outdated_or_closed": "请决定是否撤销合并请求",
    "pr_request_conflicting_or_behind": "请更新 PR 分支",
    "pr_request_unmergeable": "请处理 PR 合并阻塞",
}


# Waiting for another poll is not a request for an operator. Only admit known
# cases where someone must approve, restore service or reconcile uncertain writes.
ACTIONABLE_SYSTEM_BLOCKS = frozenset({
    "ci_approval_required", "merge_slot_uncertain", "intake_uncertain",
    "provider_quota", "protection_paused", "native_health_protection_pause",
    "dispatch_access_denied", "dispatch_binding_mismatch", "dispatch_stalled", "required_worker_unavailable",
    "invalid_work_schedule", "invalid_work_window", "invalid_ci_repair_origin",
    "issue_data_invalid", "issue_metadata_capacity", "invalid_qa_path", "invalid_qa_retry",
    "invalid_qa_session_creation_record", "duplicate_qa_session_creation",
    "unfinished_qa_session_creation", "creation_unknown", "invalid_ci_intake_record",
    "duplicate_ci_intake_creation", "ci_intake_creation_unknown", "completion_unknown",
    "handoff_incomplete", "handoff_ticket_mismatch", "handoff_state_mismatch",
    "handoff_evidence_mismatch", "uncertain_assignment", "invalid_superseded_history",
    "claim_assignee_mismatch", "claim_ticket_mismatch", "terminal_claim_mismatch",
    "ambiguous_retry_run", "ci_origin_now_green", "ci_origin_superseded",
})


def actionable_system_block(reason):
    return (reason in ACTIONABLE_SYSTEM_BLOCKS
            or reason.startswith(("missing_claimed_run:", "pause_not_confirmed:"))
            or reason.endswith("_disallowed_type"))


def intervention_action(reason, metadata, ticket, *, qa_handoff, merge_pending):
    """Return a route and a fixed instruction, or None for a local-only handoff."""
    if merge_pending or reason.startswith("merge_request_outcome_unknown:"):
        return "merge", HUMAN_ACTIONS["merge"]
    if reason in ISSUE_ACTION_TITLES:
        return None, _reason_hint(reason)
    if not isinstance(ticket, str) or not ticket or ticket != metadata.get("mtw_ticket"):
        return None
    if reason == "qa_reported_human" and qa_handoff:
        import qa_paths
        raw = metadata.get("mtw_qa_action")
        hints = qa_paths.HUMAN_ACTIONS
    elif reason in {"worker_reported_human:" + role for role in ("dev", "review", "verify", "scan", "testcase")}:
        raw = metadata.get("mtw_human_action")
        hints = HUMAN_ACTIONS
    else:
        return None
    if isinstance(raw, str) and raw.startswith(ticket + ":"):
        code = raw[len(ticket) + 1:]
        if code in ACTION_TITLES and code in hints:
            return code, hints[code]
    return None


def _reason_hint(reason):
    if not reason:
        return ""
    if reason in REASON_HINTS:
        return REASON_HINTS[reason]
    prefix = reason.split(":", 1)[0]
    if prefix == "worker_reported_human":
        return "执行节点主动上报需要人工介入，请查看工单最新评论。"
    if prefix == "transition_human":
        return "工单已达到失败上限或状态机判定需人工接手，请排查工单历史评论与尝试记录。"
    if prefix == "infrastructure_retry_exhausted":
        return "执行节点基础设施重试次数耗尽，请检查对应机器环境、网络或额度。"
    if prefix == "merge_request_outcome_unknown":
        return "自动合并请求结果不明，为防止冲突已暂停合并槽位，请立即核实 GitHub PR 实际状态。"
    if prefix == "missing_stage_input":
        return "工单缺少当前阶段必需的交接输入元数据，请人工核查。"
    if prefix == "unexpected_pr_state":
        return "远端 PR 状态不符合预期，请前往 GitHub 核实。"
    if prefix == "pr_request_ci_reject" or prefix == "pr_request_ci_human":
        return "PR 合并请求的 CI 未通过或无法自动判定，请人工核实。"
    if prefix == "worker_cooldown":
        sub = reason.split(":", 1)[1] if ":" in reason else ""
        if sub == "quota":
            return "该节点触发了模型额度限制，已自动冷却至次日 00:05（上海时间），期间将由其他可用节点接替。"
        return "该节点因执行失败/超时进入冷却，请检查对应机器的运行环境与日志。"
    if prefix == "silent_run":
        if reason == "silent_run:batch":
            return "这些 Run 仍在运行中，调度器未中断且会继续等待；仅当确认节点卡死或长时间无进展时再人工排查。"
        return "该 Run 仍在运行中，调度器未中断且会继续等待；仅当确认节点卡死或长时间无进展时再人工排查。"
    if prefix == "missing_claimed_run":
        return "工单声明的 Run 无法在平台查到，请人工核查负责人与运行记录。"
    if prefix == "pause_not_confirmed":
        return "自动暂停规则后回读未确认生效，请人工在 Multica 确认自动化状态。"
    return "自动化无法确认安全的下一步。请技术负责人核对原单的当前阶段、票据和最近 Run，记录阻塞原因与恢复条件。"


def _escape_md(text):
    return str(text or "").replace("\r\n", "\n").replace("<", "＜").replace(">", "＞").strip()


def _project_card(title, color, report, reason, time_str):
    def markdown(text):
        return {"tag": "markdown", "content": _escape_md(text)}

    elements = [markdown(report["heading"]), markdown("\n\n".join(report["product"])),
                {"tag": "hr"}, markdown("\n".join(report["metrics"]))]
    for section in report["sections"]:
        elements.append({
            "tag": "collapsible_panel", "expanded": False,
            "header": {"title": {"tag": "plain_text", "content": section["title"]},
                       "icon": {"tag": "standard_icon", "token": "down_outlined", "size": "16px 16px"},
                       "icon_position": "right", "icon_expanded_angle": 180},
            "border": {"color": "grey", "corner_radius": "6px"},
            "elements": [markdown("\n\n".join("• " + s for s in section["items"]))],
        })
    source = "手动运行" if reason == "手动运行" else "定时汇报"
    elements.append(markdown(f"_{source} · {time_str}_"))
    return {"config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "elements": elements}


def _patrol_item_text(value):
    text = re.sub(r"\s*\n\s*", " ", _escape_md(value))
    if len(text) > 800:
        text = text[:797] + "..."
    return text


def _render_patrol_items(items, level=0):
    indent = "    " * level
    lines = []
    for item in items or ():
        if isinstance(item, dict):
            text = _patrol_item_text(item.get("text"))
            children = item.get("children") or ()
        else:
            text = _patrol_item_text(item)
            children = ()
        if not text:
            continue
        lines.append(f"{indent}- {text}")
        if children:
            lines.extend(_render_patrol_items(children, level=level + 1))
    return lines


def _patrol_card(title, color, *, repository, branch, agent_name, reason, action_hint, report, time_str):
    header_lines = [
        f"**仓库 / 分支**：{_escape_md(repository)}（{_escape_md(branch)}）",
    ]
    if agent_name:
        header_lines.append(f"**关联节点**：{_escape_md(agent_name)}")
    if reason:
        header_lines.append(f"**触发原因**：{_escape_md(reason)}")
    if action_hint:
        header_lines.append(f"**下一步**：{_escape_md(action_hint)}")

    elements = [{"tag": "markdown", "content": "\n".join(header_lines)}]
    truncation_note = "…（内容过长已截断，请查看原单或巡检输出）"
    budget = 18000 - len(elements[0]["content"])
    section_blocks = []
    for section in report.get("sections") or ():
        if not isinstance(section, dict):
            continue
        sec_title = _patrol_item_text(section.get("title"))
        item_lines = _render_patrol_items(section.get("items"))
        if not sec_title and not item_lines:
            continue
        block_lines = ([f"**{sec_title}**"] if sec_title else []) + item_lines
        content = "\n".join(block_lines)
        if len(content) > budget:
            if budget > len(truncation_note) + 40:
                content = content[:budget - len(truncation_note) - 1].rstrip() + "\n" + truncation_note
                section_blocks.append({"tag": "markdown", "content": content})
            else:
                section_blocks.append({"tag": "markdown", "content": truncation_note})
            break
        section_blocks.append({"tag": "markdown", "content": content})
        budget -= len(content) + 1
    if section_blocks:
        elements.append({"tag": "hr"})
        elements.extend(section_blocks)
    elements.append({"tag": "markdown", "content": f"_触发时间：{time_str}_"})
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": elements,
    }


def build_card(*, event_type, repository, branch, reason, mentions, unmapped_names,
               issue=None, pr_number=None, pr_url=None, commit_sha=None,
               agent_name=None, details=None, action_hint=None, route=None,
               multica_app_url="", now_utc=None):
    color, title = EVENT_STYLE.get(event_type, ("orange", "⚠️ [MTW] 需要人工干预"))
    if event_type == "need_human":
        action = ACTION_TITLES.get(route) or ISSUE_ACTION_TITLES.get(reason)
        if action:
            title = f"[MTW] {action}"
    elif event_type == "work_window" and reason in WORK_WINDOW_STYLE:
        color, title = WORK_WINDOW_STYLE[reason]
    elif event_type in ("worker_alert", "system_block") and isinstance(reason, str) and reason.startswith("silent_run:"):
        color, title = SILENT_RUN_STYLE
    elif event_type == "system_block" and reason in SYSTEM_BLOCK_STYLE:
        color, title = SYSTEM_BLOCK_STYLE[reason]
    now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(SHANGHAI_TZ)
    time_str = now_dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    if event_type in ("general_daily", "general_weekly") and isinstance(details, dict):
        return _project_card(title, color, details, reason, time_str)
    if event_type == "general_patrol" and isinstance(details, dict) and isinstance(details.get("sections"), list):
        return _patrol_card(
            title,
            color,
            repository=repository,
            branch=branch,
            agent_name=agent_name,
            reason=reason,
            action_hint=action_hint or _reason_hint(reason),
            report=details,
            time_str=time_str,
        )

    mention_tokens = []
    for m in mentions:
        fid = m.get("feishu_id")
        if fid == "all":
            mention_tokens.append('<at id="all"></at>')
        elif fid:
            mention_tokens.append(f'<at id="{fid}"></at>')
    for name in unmapped_names:
        mention_tokens.append(f"@{name}（未绑定飞书ID）")
    mention_line = " ".join(mention_tokens) if mention_tokens else "（未配置相关人员飞书映射）"

    lines = [
        f"**相关人员**：{mention_line}",
        f"**仓库 / 分支**：`{_escape_md(repository)}` (`{_escape_md(branch)}`)",
    ]
    if event_type.startswith("general_") or (event_type == "work_window" and not mentions and not unmapped_names):
        lines = lines[1:]
    if issue:
        ident = issue.get("identifier") or issue.get("id") or ""
        ititle = _escape_md(issue.get("title") or "")
        label_str = f"`{ident}` {ititle}".strip() if ident else ititle
        if label_str:
            lines.append(f"**关联工单**：{label_str}")
    if pr_number:
        pr_text = f"#{pr_number}"
        if pr_url:
            pr_text = f"[#{pr_number}]({pr_url})"
        if commit_sha:
            pr_text += f" (`{commit_sha[:10]}`)"
        lines.append(f"**关联 PR**：{pr_text}")
    if agent_name:
        lines.append(f"**关联节点**：`{_escape_md(agent_name)}`")
    if reason and event_type != "need_human":
        if reason == "silent_run:batch":
            display_reason = "多个执行节点 Run 持续运行时间较长（调度正常等待中）"
        elif isinstance(reason, str) and reason.startswith("silent_run:"):
            display_reason = "执行节点单次 Run 持续运行时间较长（调度正常等待中）"
        else:
            display_reason = {
                "issue_metadata_capacity": "工单元数据持续超出 Multica 的 8 KB 上限，自动恢复未成功",
                "dispatch_access_denied": "调度节点认证失败或访问被拒绝",
                "dispatch_binding_mismatch": "调度资源与安装记录不匹配",
                "dispatch_stalled": "健康检查发现待核实的问题",
                "auxiliary_stalled": "辅助自动化健康检查发现待核实的问题（主派单正常）",
                "dispatch_recovered": "健康检查告警项已恢复正常",
                "intervention_recovered": "工单已解除人工介入或进入终态",
                "protection_recovered": "调度积压已消退，受管自动化已恢复",
                "intervention_pending": "工单仍待人工处理，提醒跟进",
                "work_window_expired_draining": "工作时间窗口已到期，已停止探索新问题与创建新工单，正在收尾已有工单",
                "work_window_expired_paused": "工作时间窗口已到期且无可推进工单，托管自动化已自动暂停",
                "work_window_drain_paused": "工作窗口收尾已完成，托管自动化已自动暂停",
                "manual_issue_completed": "手工提交的工单已完成",
            }.get(reason, f"`{_escape_md(reason)}`")
        lines.append(f"**触发原因**：{display_reason}")
    hint = action_hint or _reason_hint(reason)
    if hint:
        lines.append(f"**下一步**：{_escape_md(hint)}")
    if event_type in ("general_daily", "general_weekly"):
        lines = ["**手动运行**" if reason == "手动运行" else "**定时汇报**"]
    for item in (details or []):
        if item:
            text_item = _escape_md(item)
            if len(text_item) > 800:
                text_item = text_item[:797] + "..."
            lines.append(f"- {text_item}")
    footer = f"\n_触发时间：{time_str}_"
    body_md = "\n".join(lines)
    if len(body_md) > 18000:
        body_md = body_md[:17940].rstrip() + "\n…（内容过长已截断，请查看原单或巡检输出）"
    elements = [{"tag": "markdown", "content": body_md + "\n" + footer}]

    actions = []
    if pr_url:
        actions.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": f"查看 PR #{pr_number}" if pr_number else "查看 PR"},
            "type": "primary",
            "url": pr_url,
        })
    if issue and multica_app_url:
        issue_ref = issue.get("identifier") or issue.get("id")
        if issue_ref:
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": f"查看工单 {issue_ref}"},
                "type": "default",
                "url": f"{multica_app_url.rstrip('/')}/issues/{issue_ref}",
            })
    if actions:
        elements.append({"tag": "action", "actions": actions})

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": color,
        },
        "elements": elements,
    }


class FeishuNotifier:
    """Handles Feishu Webhook / Self-built App notifications with dedupe and @mention resolution."""

    def __init__(self, config, *, state_path=None, cli_fn=None, http_post=None, http_get=None, now_fn=None,
                 dry_run=False, sender_source=None, native_ctx=None):
        self.config = normalize_config(config) if config is not None else None
        self.state_path = Path(state_path) if state_path else None
        self._cli = cli_fn
        self._http_post = http_post or _default_http_post
        self._http_get = http_get or _default_http_get
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.dry_run = dry_run
        self.sender_source = sender_source
        self._general_context = native_ctx if sender_source == "general" else None
        self._general_verified = False
        self._state = load_state(self.state_path) if self.state_path else {"version": 1, "sent": {}, "open_id_cache": {}}
        self._original_cache = self._state["open_id_cache"].copy()
        self._state_dirty = False
        self._tenant_token = None
        self._members_index = None
        self._chat_members_cache = {}

    @classmethod
    def from_cache_dir(cls, cache_dir, *, config_path=None, cli_fn=None, http_post=None, http_get=None, now_fn=None, dry_run=False):
        if config_path:
            cfg_path = Path(config_path)
            st_path = cfg_path.parent / FEISHU_STATE_FILENAME
            cfg = load_config(cfg_path)
            if cfg is None:
                return None
            return cls(cfg, state_path=st_path, cli_fn=cli_fn, http_post=http_post, http_get=http_get, now_fn=now_fn, dry_run=dry_run, sender_source="feishu")
        if cache_dir:
            base = Path(cache_dir)
            st_path = base / FEISHU_STATE_FILENAME
            native_ctx = _operational_context(base)
            cfg, sender_source = resolve_operational_config(base, native_ctx=native_ctx)
            if cfg is None:
                return None
            return cls(cfg, state_path=st_path, cli_fn=cli_fn, http_post=http_post, http_get=http_get,
                       now_fn=now_fn, dry_run=dry_run, sender_source=sender_source, native_ctx=native_ctx)
        return None

    def _verify_operational_sender(self):
        if self.sender_source != "general" or self.dry_run or self._general_verified:
            return
        if not _native_generalbot_name(self._general_context):
            raise ValueError("未核实本套 Generalbot 身份，已停止推送")
        from generalbot import verify_general_sender
        verify_general_sender(self, self._general_context)
        self._general_verified = True

    def _load_workspace_members(self):
        if self._members_index is not None:
            return self._members_index
        self._members_index = {}
        if not self._cli:
            return self._members_index
        try:
            rows = self._cli("workspace", "member", "list")
        except Exception:
            return self._members_index
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                uid = row.get("user_id") or row.get("id")
                if uid:
                    self._members_index[uid] = {
                        "id": uid,
                        "name": str(row.get("name") or row.get("display_name") or row.get("email") or uid).strip(),
                        "email": str(row.get("email") or "").strip(),
                    }
        return self._members_index

    def _get_tenant_access_token(self, creds):
        now_ts = int(self._now().timestamp())
        if isinstance(self._tenant_token, tuple) and len(self._tenant_token) == 3:
            cached_app_id, cached_tok, expires_at = self._tenant_token
            if cached_app_id == creds["app_id"] and cached_tok and now_ts < expires_at - 120:
                return cached_tok
        url = f"{creds['base_url']}/open-apis/auth/v3/tenant_access_token/internal"
        _, data = self._http_post(url, {"app_id": creds["app_id"], "app_secret": creds["app_secret"]})
        if data.get("code") != 0 or not data.get("tenant_access_token"):
            raise RuntimeError(f"Feishu tenant_access_token failed: code={data.get('code')} msg={data.get('msg')}")
        try:
            expire_sec = max(int(data.get("expire") or 7200), 0)
        except (TypeError, ValueError):
            expire_sec = 7200
        tok = data["tenant_access_token"]
        self._tenant_token = (creds["app_id"], tok, now_ts + expire_sec)
        return tok

    def list_chats(self, creds):
        """Return all Feishu groups the app/bot belongs to: [{chat_id, name, description}]."""
        token = self._get_tenant_access_token(creds)
        chats = []
        page_token = ""
        for _ in range(20):
            params = {"page_size": "50", "user_id_type": "open_id"}
            if page_token:
                params["page_token"] = page_token
            url = f"{creds['base_url']}/open-apis/im/v1/chats?{urllib.parse.urlencode(params)}"
            _, data = self._http_get(url, headers={"Authorization": f"Bearer {token}"})
            if data.get("code") != 0:
                raise RuntimeError(f"Feishu list chats failed: code={data.get('code')} msg={data.get('msg')}")
            page = data.get("data") or {}
            for row in page.get("items") or []:
                if row.get("chat_id"):
                    chats.append({
                        "chat_id": row["chat_id"],
                        "name": str(row.get("name") or "").strip(),
                        "description": str(row.get("description") or "").strip(),
                    })
            if not page.get("has_more") or not page.get("page_token"):
                break
            page_token = page["page_token"]
        return chats

    def list_chat_members(self, creds, chat_id):
        """Return group members with open_ids: [{name, open_id}]."""
        token = self._get_tenant_access_token(creds)
        members = []
        page_token = ""
        for _ in range(20):
            params = {"member_id_type": "open_id", "page_size": "100"}
            if page_token:
                params["page_token"] = page_token
            url = f"{creds['base_url']}/open-apis/im/v1/chats/{urllib.parse.quote(chat_id, safe='')}/members?{urllib.parse.urlencode(params)}"
            _, data = self._http_get(url, headers={"Authorization": f"Bearer {token}"})
            if data.get("code") != 0:
                raise RuntimeError(f"Feishu list chat members failed: code={data.get('code')} msg={data.get('msg')}")
            page = data.get("data") or {}
            for row in page.get("items") or []:
                mid = row.get("member_id")
                if mid:
                    members.append({"name": str(row.get("name") or "").strip(), "open_id": str(mid).strip()})
            if not page.get("has_more") or not page.get("page_token"):
                break
            page_token = page["page_token"]
        return members

    def _cached_open_id(self, app_id="", chat_id="", *, uid="", name="", email="", mobile=""):
        cache = self._state.get("open_id_cache", {})
        if app_id:
            if uid:
                hit = cache.get(f"app:{app_id}:uid:{uid}", "")
                if hit:
                    return hit
            if email:
                hit = cache.get(f"app:{app_id}:email:{email.lower()}", "")
                if hit:
                    return hit
            if mobile:
                hit = cache.get(f"app:{app_id}:mobile:{mobile}", "")
                if hit:
                    return hit
            if chat_id and name:
                hit = cache.get(f"app:{app_id}:chat:{chat_id}:name:{name.strip().lower()}", "")
                if hit:
                    return hit
            return ""
        if email:
            hit = cache.get(f"email:{email.lower()}", "")
            if hit:
                return hit
        if mobile:
            hit = cache.get(f"mobile:{mobile}", "")
            if hit:
                return hit
        return ""

    def _resolve_open_ids_via_app(self, creds, emails=(), mobiles=()):
        """Resolve open_id from email/mobile via Feishu Contact API and cache locally."""
        clean_emails = sorted({e.strip() for e in emails if e and e.strip()})
        clean_mobiles = sorted({m.strip() for m in mobiles if m and m.strip()})
        if not clean_emails and not clean_mobiles:
            return {}
        token = self._get_tenant_access_token(creds)
        url = f"{creds['base_url']}/open-apis/contact/v3/users/batch_get_id?user_id_type=open_id"
        payload = {}
        if clean_emails:
            payload["emails"] = clean_emails
        if clean_mobiles:
            payload["mobiles"] = clean_mobiles
        _, data = self._http_post(url, payload, headers={"Authorization": f"Bearer {token}"})
        if data.get("code") != 0:
            raise RuntimeError(f"Feishu batch_get_id failed: code={data.get('code')} msg={data.get('msg')}")
        app_id = (creds or {}).get("app_id") or ""
        resolved = {}
        for row in (data.get("data") or {}).get("user_list") or []:
            oid = row.get("user_id")
            if not oid:
                continue
            if row.get("email"):
                em = row["email"].strip().lower()
                key = f"email:{em}"
                cache_key = f"app:{app_id}:{key}" if app_id else key
                resolved[key] = oid
                self._state["open_id_cache"][cache_key] = oid
                self._state_dirty = True
            if row.get("mobile"):
                mob = row["mobile"].strip()
                key = f"mobile:{mob}"
                cache_key = f"app:{app_id}:{key}" if app_id else key
                resolved[key] = oid
                self._state["open_id_cache"][cache_key] = oid
                self._state_dirty = True
        return resolved

    def _resolve_records_remote(self, creds, records):
        self._verify_operational_sender()
        app_id = (creds or {}).get("app_id") or ""
        chat_id = (creds or {}).get("chat_id") or ""
        receive_id_type = (creds or {}).get("receive_id_type") or DEFAULT_RECEIVE_ID_TYPE

        need_emails = [r["email"] for r in records if not r["feishu_id"] and r["email"]]
        need_mobiles = [r["mobile"] for r in records if not r["feishu_id"] and r["mobile"]]
        if need_emails or need_mobiles:
            try:
                self._resolve_open_ids_via_app(creds, emails=need_emails, mobiles=need_mobiles)
            except Exception:
                pass
            for r in records:
                if not r["feishu_id"]:
                    r["feishu_id"] = self._cached_open_id(
                        app_id,
                        chat_id,
                        uid=r["multica_id"],
                        name=r["name"],
                        email=r["email"],
                        mobile=r["mobile"],
                    )
                    if r["feishu_id"] and app_id and r["multica_id"]:
                        self._state["open_id_cache"][f"app:{app_id}:uid:{r['multica_id']}"] = r["feishu_id"]
                        self._state_dirty = True

        unresolved_named = [
            r for r in records if not r["feishu_id"] and r["name"]
            and not self.config["members"].get(r["multica_id"], {}).get("contact_field")
        ]
        if unresolved_named and receive_id_type == "chat_id" and chat_id:
            cache_slot = (app_id, chat_id)
            if cache_slot not in self._chat_members_cache:
                try:
                    self._chat_members_cache[cache_slot] = self.list_chat_members(creds, chat_id)
                except Exception:
                    self._chat_members_cache[cache_slot] = []
            group_members = self._chat_members_cache[cache_slot]
            if group_members:
                by_name = {}
                for gm in group_members:
                    key = (gm.get("name") or "").strip().lower()
                    if key and gm.get("open_id"):
                        by_name.setdefault(key, []).append(gm)
                for r in unresolved_named:
                    nkey = r["name"].strip().lower()
                    hits = by_name.get(nkey) or []
                    if len(hits) == 1:
                        oid = hits[0]["open_id"]
                        r["feishu_id"] = oid
                        if app_id:
                            self._state["open_id_cache"][f"app:{app_id}:chat:{chat_id}:name:{nkey}"] = oid
                            if r["multica_id"]:
                                self._state["open_id_cache"][f"app:{app_id}:uid:{r['multica_id']}"] = oid
                            self._state_dirty = True

    def _lookup_member(self, ref, ws_members, *, app_id="", chat_id=""):
        """Return dict(multica_id, name, feishu_id, email, mobile)."""
        if isinstance(ref, dict):
            uid = str(ref.get("user_id") or ref.get("id") or "").strip()
            explicit_oid = str(ref.get("open_id") or "").strip()
            explicit_fid = str(ref.get("feishu_id") or "").strip()
            name = str(ref.get("name") or "").strip()
            email = str(ref.get("email") or "").strip()
            mobile = str(ref.get("mobile") or "").strip()
        else:
            raw = str(ref or "").strip()
            if raw == "all":
                return {"multica_id": "", "name": "所有人", "feishu_id": "all", "email": "", "mobile": ""}
            if raw.startswith("ou_"):
                return {"multica_id": "", "name": raw, "feishu_id": raw, "email": "", "mobile": ""}
            uid, explicit_oid, explicit_fid, name, email, mobile = raw, "", "", "", "", ""

        cfg_entry = (self.config.get("members") or {}).get(uid) if uid else None
        ws_entry = ws_members.get(uid) if uid else None

        final_name = (
            name
            or (cfg_entry or {}).get("name")
            or (ws_entry or {}).get("name")
            or uid
        )
        contact_field = (cfg_entry or {}).get("contact_field")
        final_email = email or (cfg_entry or {}).get("email") or (
            (ws_entry or {}).get("email") if contact_field != "mobile" else ""
        ) or ""
        final_mobile = mobile or (cfg_entry or {}).get("mobile") or ""
        cfg_open_id = _member_open_id(cfg_entry or {}, app_id, app_id)
        feishu_id = (
            explicit_fid
            or explicit_oid
            or cfg_open_id
            or (cfg_entry or {}).get("user_id")
            or ""
        )
        if not feishu_id:
            feishu_id = self._cached_open_id(
                app_id,
                chat_id,
                uid=uid,
                name="" if contact_field else final_name,
                email=final_email,
                mobile=final_mobile,
            )
        return {
            "multica_id": uid,
            "name": final_name,
            "feishu_id": feishu_id,
            "email": final_email,
            "mobile": final_mobile,
        }

    def resolve_mentions(self, target_user_ids, *, fallback_user_ids=(), mode=None, creds=None, allow_remote_lookup=True, include_defaults=True):
        """Resolve ordered, deduplicated Feishu mentions and unmapped display names."""
        ws_members = self._load_workspace_members()
        app_id = (creds or {}).get("app_id") or "" if mode == "app" else ""
        chat_id = (creds or {}).get("chat_id") or "" if mode == "app" else ""
        ordered_refs = []
        seen_keys = set()

        def add_ref(ref):
            if not ref:
                return
            key = ref if isinstance(ref, str) else (ref.get("user_id") or ref.get("id") or ref.get("open_id") or json.dumps(ref, sort_keys=True))
            if key and key not in seen_keys:
                seen_keys.add(key)
                ordered_refs.append(ref)

        for r in target_user_ids or ():
            add_ref(r)
        if include_defaults:
            for r in self.config.get("default_mentions") or ():
                if isinstance(r, dict) and r.get("open_id_app_id") and r["open_id_app_id"] != app_id:
                    continue
                add_ref(r)

        records = [self._lookup_member(r, ws_members, app_id=app_id, chat_id=chat_id) for r in ordered_refs]

        # In app mode, attempt remote open_id lookup for unresolved members via contact API or group members.
        if allow_remote_lookup and mode == "app" and creds and not self.dry_run:
            self._resolve_records_remote(creds, records)

        def split_records(recs):
            mapped, unmapped = [], []
            seen_fids, seen_names = set(), set()
            for r in recs:
                if r["feishu_id"]:
                    if r["feishu_id"] not in seen_fids:
                        seen_fids.add(r["feishu_id"])
                        mapped.append(r)
                elif r["name"] and r["name"] not in seen_names:
                    seen_names.add(r["name"])
                    unmapped.append(r["name"])
            return mapped, unmapped

        mapped, unmapped = split_records(records)

        # Fallback to tech_lead / fallback_user_ids if no target could be mapped to a Feishu ID.
        if fallback_user_ids and not any(
                r["multica_id"] in target_user_ids or r["feishu_id"] in target_user_ids for r in mapped):
            fb_records = []
            for fb in fallback_user_ids:
                if fb and fb not in seen_keys:
                    seen_keys.add(fb)
                    fb_records.append(self._lookup_member(fb, ws_members, app_id=app_id, chat_id=chat_id))
            if allow_remote_lookup and mode == "app" and creds and not self.dry_run and fb_records:
                self._resolve_records_remote(creds, fb_records)
            fb_mapped, fb_unmapped = split_records(fb_records)
            mapped.extend(fb_mapped)
            for name in fb_unmapped:
                if name not in unmapped:
                    unmapped.append(name)

        if include_defaults and not mapped and self.config.get("fallback_mention_all"):
            mapped.append({"multica_id": "", "name": "所有人", "feishu_id": "all", "email": "", "mobile": ""})

        return mapped, unmapped

    def _is_deduped(self, dedupe_key, now_ts):
        dedupe_seconds = self.config.get("dedupe_seconds", DEFAULT_DEDUPE_SECONDS)
        if not dedupe_key or dedupe_seconds <= 0:
            return False
        prev = self._state.get("sent", {}).get(dedupe_key)
        if not isinstance(prev, dict):
            return False
        prev_ts = prev.get("at")
        return isinstance(prev_ts, (int, float)) and (now_ts - prev_ts) < dedupe_seconds

    def _record_sent(self, dedupe_key, now_dt, event_type, reason):
        now_ts = int(now_dt.timestamp())
        if dedupe_key:
            self._state["sent"][dedupe_key] = {
                "at": now_ts,
                "at_utc": now_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "event_type": event_type,
                "reason": reason,
            }
            self._state_dirty = True
        # Prune stale dedupe entries so state stays bounded.
        retention = max(self.config.get("dedupe_seconds", DEFAULT_DEDUPE_SECONDS) * 4, 7 * 86400)
        stale = [
            k for k, v in self._state["sent"].items()
            if not isinstance(v, dict)
            or not isinstance(v.get("at"), (int, float))
            or (now_ts - v["at"]) > retention
        ]
        for k in stale:
            del self._state["sent"][k]
            self._state_dirty = True
        self.flush_state()

    def flush_state(self):
        if self.dry_run or not self._state_dirty or not self.state_path:
            return
        from contextlib import nullcontext
        from installation_lock import installation_lock
        _check_safe_file(self.state_path)

        def _entry_ts(entry):
            if isinstance(entry, dict) and isinstance(entry.get("at"), (int, float)):
                return entry["at"]
            return None

        def _write_merged():
            disk = load_state(self.state_path)
            merged_sent = dict(disk.get("sent") or {})
            for k, v in (self._state.get("sent") or {}).items():
                new_ts = _entry_ts(v)
                old_ts = _entry_ts(merged_sent.get(k))
                if new_ts is not None and (old_ts is None or new_ts >= old_ts):
                    merged_sent[k] = v
            retention = max((self.config or {}).get("dedupe_seconds", DEFAULT_DEDUPE_SECONDS) * 4, 7 * 86400)
            now_ts = int(self._now().timestamp())
            for k in [
                k for k, v in merged_sent.items()
                if _entry_ts(v) is None or (now_ts - _entry_ts(v)) > retention
            ]:
                merged_sent.pop(k, None)
            # An older notifier must not resurrect aliases removed by --unbind-member.
            merged_cache = disk["open_id_cache"]
            for key, oid in self._state["open_id_cache"].items():
                original = self._original_cache.get(key)
                if oid != original and merged_cache.get(key) == original:
                    merged_cache[key] = oid
            self._state = {"version": 1, "sent": merged_sent, "open_id_cache": merged_cache}
            save(self.state_path, self._state)
            self._original_cache = merged_cache.copy()
            self._state_dirty = False

        if not self.state_path.parent.exists():
            with nullcontext():
                _write_merged()
            return
        for attempt in range(8):
            try:
                with installation_lock(self.state_path.parent / "feishu-state", "feishu notify state"):
                    _write_merged()
                return
            except ValueError as exc:
                if (attempt < 7 and isinstance(exc.__cause__, OSError)
                        and "Another administrator operation owns" in str(exc)):
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise

    def _send_webhook(self, creds, card, now_ts):
        payload = {"msg_type": "interactive", "card": card}
        if creds.get("secret"):
            payload["timestamp"] = str(int(now_ts))
            payload["sign"] = generate_webhook_sign(int(now_ts), creds["secret"])
        _, data = self._http_post(creds["url"], payload)
        ok = (data.get("code") == 0) or (data.get("StatusCode") == 0)
        if not ok:
            raise RuntimeError(f"Feishu webhook rejected: code={data.get('code', data.get('StatusCode'))} msg={data.get('msg', data.get('StatusMessage'))}")
        return data

    def _send_app(self, creds, card):
        token = self._get_tenant_access_token(creds)
        q = urllib.parse.urlencode({"receive_id_type": creds["receive_id_type"]})
        url = f"{creds['base_url']}/open-apis/im/v1/messages?{q}"
        payload = {
            "receive_id": creds["chat_id"],
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }
        _, data = self._http_post(url, payload, headers={"Authorization": f"Bearer {token}"})
        if data.get("code") != 0:
            raise RuntimeError(f"Feishu app send rejected: code={data.get('code')} msg={data.get('msg')}")
        return data

    def is_deduped(self, dedupe_key):
        if not dedupe_key or not self.config or not self.config.get("enabled"):
            return False
        now_ts = int(self._now().astimezone(timezone.utc).timestamp())
        return self._is_deduped(dedupe_key, now_ts)

    def notify(self, *, event_type, repository, branch, reason, target_user_ids=(),
               fallback_user_ids=(), dedupe_key=None, also_dedupe_keys=(), issue=None, pr_number=None,
               pr_url=None, commit_sha=None, agent_name=None, details=None,
               action_hint=None, force=False, route=None):
        if not self.config or not self.config.get("enabled"):
            return {"status": "disabled", "event_type": event_type, "reason": reason}
        if event_type in EVENT_TYPES and not self.config["events"].get(event_type, True) and not force:
            return {"status": "event_disabled", "event_type": event_type, "reason": reason}
        # Legacy producers must not turn a bare label, retry, or recovery into a group post.
        if not force and (
            event_type in ("recovered", "general_patrol") or reason == "intervention_pending"
            or (event_type == "worker_alert" and reason != "all_workers_unavailable")
            or (event_type == "system_block" and not actionable_system_block(reason))
            or (event_type == "need_human" and reason not in ISSUE_ACTION_TITLES
                and not (route in ACTION_TITLES and action_hint))
        ):
            return {"status": "suppressed", "event_type": event_type, "reason": reason}

        try:
            mode, creds = resolve_effective_mode(self.config)
        except ValueError as exc:
            return {"status": "failed", "event_type": event_type, "reason": reason, "error": str(exc)}
        if not mode:
            return {"status": "unconfigured", "event_type": event_type, "reason": reason}
        # Verify before sending workspace contacts to the selected app as well as before posting.
        try:
            self._verify_operational_sender()
        except Exception:
            return {"status": "failed", "event_type": event_type, "reason": reason,
                    "error": "General 飞书机器人身份校验失败，已停止推送"}

        now_dt = self._now().astimezone(timezone.utc)
        now_ts = int(now_dt.timestamp())
        routes = self.config.get("routes", {})
        targets = [t.strip() for t in (routes.get(route, []) or routes.get(reason, [])) if isinstance(t, str) and t.strip()]
        clean_targets = [
            (r.strip() if isinstance(r, str) else r)
            for r in (target_user_ids or ())
            if (isinstance(r, str) and r.strip()) or (isinstance(r, dict) and r)
        ]
        if event_type == "issue_completed":
            # Only a Multica requester may be resolved. Never treat intake data
            # as a literal Feishu open_id, @all or an intervention route.
            targets, fallback_user_ids = [], ()
            if (len(clean_targets) != 1 or not isinstance(clean_targets[0], str)
                    or clean_targets[0] == "all" or clean_targets[0].startswith("ou_")):
                return {"status": "unmapped", "event_type": event_type, "reason": reason}
        recipients = [*targets, *clean_targets]
        if event_type == "work_window" and not recipients:
            mentions, unmapped = [], []
        else:
            mentions, unmapped = self.resolve_mentions(
                recipients,
                fallback_user_ids=fallback_user_ids,
                mode=mode,
                creds=creds,
                include_defaults=(event_type not in ("work_window", "issue_completed")),
            )
        def reached(ids):
            wanted_ids = {
                (x.strip() if isinstance(x, str) else (x.get("user_id") or x.get("id") or x.get("open_id") or ""))
                for x in ids if x
            } - {""}
            if not wanted_ids:
                return True
            return any(
                (bool(m.get("multica_id")) and m["multica_id"] in wanted_ids)
                or (bool(m.get("feishu_id")) and m["feishu_id"] in wanted_ids)
                for m in mentions
            )

        # A group post or a fallback @ is useful, but must not suppress delivery
        # to the responsible party when its mapping is repaired.
        incomplete = bool(event_type in EVENT_TYPES and event_type != "work_window"
                          and recipients and not reached(targets or recipients))
        if event_type == "issue_completed" and (incomplete or any(m["feishu_id"] == "all" for m in mentions)):
            return {"status": "unmapped", "event_type": event_type, "reason": reason}
        key = (dedupe_key + ":unmapped") if incomplete and dedupe_key else dedupe_key
        if not force and self._is_deduped(key, now_ts):
            return {"status": "unmapped" if incomplete else "skipped_dedupe",
                    "event_type": event_type, "reason": reason, "dedupe_key": key}
        if incomplete:
            details = [*(details or []), "责任人飞书 ID 尚未绑定，请管理员补齐成员映射。"]
        card = build_card(
            event_type=event_type,
            repository=repository,
            branch=branch,
            reason=reason,
            mentions=mentions,
            unmapped_names=unmapped,
            issue=issue,
            pr_number=pr_number,
            pr_url=pr_url,
            commit_sha=commit_sha,
            agent_name=agent_name,
            details=details,
            action_hint=action_hint,
            route=route,
            multica_app_url=self.config.get("multica_app_url", ""),
            now_utc=now_dt,
        )

        result = {
            "status": "dry_run" if self.dry_run else "sent",
            "mode": mode,
            "event_type": event_type,
            "reason": reason,
            "dedupe_key": dedupe_key,
            "mentions": [m["feishu_id"] for m in mentions],
            "unmapped_mentions": unmapped,
        }
        if self.dry_run:
            result["card"] = card
            return result

        try:
            if mode == "webhook":
                self._send_webhook(creds, card, now_ts)
            else:
                self._send_app(creds, card)
        except Exception as exc:
            try:
                self.flush_state()
            except Exception:
                pass
            result["status"] = "failed"
            result["error"] = str(exc)
            return result

        try:
            self._record_sent(key, now_dt, event_type, reason)
            for extra_key in (also_dedupe_keys or ()):
                if extra_key:
                    ek = (extra_key + ":unmapped") if incomplete else extra_key
                    self._record_sent(ek, now_dt, event_type, reason)
        except Exception:
            pass
        if incomplete:
            result["status"] = "unmapped"
        return result


# ------------------------------------------------------------------
# CLI helpers & management commands (preview by default, --apply to execute)
# ------------------------------------------------------------------
def _parse_bind_spec(spec):
    if "=" not in spec:
        raise ValueError(f"Invalid --bind-member value {spec!r}; expected '<member>=<feishu_open_id_or_id>'")
    member_ref, target = spec.split("=", 1)
    member_ref = member_ref.strip()
    target = target.strip()
    if not member_ref or not target:
        raise ValueError(f"Invalid --bind-member value {spec!r}; both member and Feishu ID are required")
    if target.startswith("open_id:"):
        return member_ref, {"open_id": target[8:].strip()}
    if target.startswith("user_id:"):
        return member_ref, {"user_id": target[8:].strip()}
    if target.startswith("email:"):
        return member_ref, {"email": target[6:].strip()}
    if target.startswith("mobile:"):
        return member_ref, {"mobile": target[7:].strip()}
    if target.startswith("ou_"):
        return member_ref, {"open_id": target}
    if "@" in target:
        return member_ref, {"email": target}
    return member_ref, {"user_id": target}


def _resolve_multica_member(ref, ws_members):
    ref_s = ref.strip()
    if ref_s in ws_members:
        return ws_members[ref_s]
    low = ref_s.lower()
    exact = [m for m in ws_members.values() if m["name"].lower() == low or m["email"].lower() == low]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise ValueError(f"Ambiguous workspace member {ref!r}; pass exact user UUID")
    # Allow direct UUID even if offline or not listed
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", ref_s):
        return {"id": ref_s, "name": ref_s, "email": ""}
    raise ValueError(f"Workspace member not found: {ref!r}")


def _load_native_context(home):
    for name in ("native.json", "team.json"):
        p = home / name
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
    return {}


def _dispatch_support_status(native_ctx, cli_fn):
    dispatch_id = native_ctx.get("dispatch") or native_ctx.get("dispatcher_agent")
    if not dispatch_id:
        for a in native_ctx.get("agents") or []:
            if a.get("role") == "Dispatchbot" and a.get("agent_id"):
                dispatch_id = a["agent_id"]
                break
    if not dispatch_id or not cli_fn:
        return "unknown"
    try:
        agent = cli_fn("agent", "get", dispatch_id)
    except Exception:
        return "unknown"
    return dispatch_instruction_support(agent.get("instructions"), FEISHU_NOTIFY_MARKER, "feishu_notify_marker")


def _native_issuebot_name(native_ctx):
    for a in native_ctx.get("agents") or []:
        if a.get("role") == "Issuebot" and a.get("agent_name"):
            return a["agent_name"]
    return "mtw:Issue-*"


def _native_generalbot_name(native_ctx):
    agents = native_ctx.get("agents") if isinstance(native_ctx, dict) else None
    if not isinstance(agents, list) or not all(isinstance(a, dict) for a in agents):
        return ""
    names = [a.get("agent_name") for a in agents if a.get("role") == "Generalbot"]
    return names[0].strip() if len(names) == 1 and isinstance(names[0], str) else ""


def setup_guidance(home, *, issuebot_name=None, generalbot_name=None):
    """Return read-only Feishu group-chat notification status and guided setup command."""
    home = Path(home).expanduser().resolve()
    native_ctx = _load_native_context(home)
    issue_name = issuebot_name or _native_issuebot_name(native_ctx)
    general_name = generalbot_name or _native_generalbot_name(native_ctx)
    preferred_bot = general_name or issue_name
    script_path = Path(__file__).resolve()
    guide_cmd = f'python "{script_path}" --state-dir "{home}" --setup-guide'
    cfg_path = home / FEISHU_CONFIG_FILENAME
    try:
        cfg = load_config(cfg_path)
    except Exception as exc:
        return {
            "configured": False,
            "effective_mode": None,
            "sender_source": None,
            "chat_id": "",
            "bound_members": 0,
            "issuebot_name": issue_name,
            "generalbot_name": general_name,
            "preferred_bot_name": preferred_bot,
            "guide_command": guide_cmd,
            "error": str(exc),
            "summary_line": f"飞书人工干预群聊提醒 配置异常（{exc}）；请运行 {guide_cmd} 重新配置",
        }
    try:
        eff_cfg, sender_source = resolve_operational_config(home, base_cfg=cfg)
    except Exception as exc:
        return {
            "configured": False,
            "effective_mode": None,
            "sender_source": None,
            "chat_id": "",
            "bound_members": 0,
            "issuebot_name": issue_name,
            "generalbot_name": general_name,
            "preferred_bot_name": preferred_bot,
            "guide_command": guide_cmd,
            "error": str(exc),
            "summary_line": f"飞书人工干预群聊提醒 配置异常（{exc}）；请运行 {guide_cmd} 重新配置",
        }
    if eff_cfg is None:
        if general_name:
            summary = (
                f"飞书人工干预群聊提醒 未配置：在 Multica 为 {general_name} 扫码绑定飞书并拉入目标群聊后，"
                f"运行 {guide_cmd} 引导完成群聊与成员 @ 映射（人工处理请求将优先由 {general_name} 发出）"
            )
        else:
            summary = (
                f"飞书人工干预群聊提醒 未配置：在 Multica 为 {issue_name} 扫码绑定飞书并仅将该机器人拉入目标群聊后，"
                f"运行 {guide_cmd} 引导完成群聊与成员 @ 映射"
            )
        return {
            "configured": False,
            "effective_mode": None,
            "sender_source": None,
            "chat_id": "",
            "bound_members": 0,
            "issuebot_name": issue_name,
            "generalbot_name": general_name,
            "preferred_bot_name": preferred_bot,
            "guide_command": guide_cmd,
            "summary_line": summary,
        }
    try:
        eff_mode, creds = resolve_effective_mode(eff_cfg)
    except ValueError:
        eff_mode, creds = None, {}
    eff_app_id = creds.get("app_id", "") if eff_mode == "app" else ""
    state_cache = load_state(home / FEISHU_STATE_FILENAME).get("open_id_cache") or {}
    bound = sum(
        1 for uid, m in (eff_cfg.get("members") or {}).items()
        if m.get("open_id") or m.get("user_id") or (eff_app_id and state_cache.get(f"app:{eff_app_id}:uid:{uid}"))
    )
    chat_id = creds.get("chat_id", "") if eff_mode == "app" else ""
    if not eff_cfg.get("enabled") or not eff_mode:
        return {
            "configured": False,
            "effective_mode": eff_mode,
            "sender_source": sender_source,
            "chat_id": chat_id,
            "bound_members": bound,
            "issuebot_name": issue_name,
            "generalbot_name": general_name,
            "preferred_bot_name": preferred_bot,
            "guide_command": guide_cmd,
            "summary_line": f"飞书人工干预群聊提醒 未启用或缺少通道凭据；运行 {guide_cmd} 完成群聊配置",
        }
    if sender_source == "general":
        sender_label = general_name or "Generalbot"
        member_note = f"已绑定 {bound} 位成员" if bound else "发送时按群成员/邮箱自动解析 @"
        summary = (
            f"飞书人工干预群聊提醒 已配置（优先使用 General 机器人 {sender_label}，群 {chat_id}，{member_note}；"
            f"调整可运行 {guide_cmd}）"
        )
    else:
        target_desc = f"群 {chat_id}" if chat_id else "Webhook"
        fallback_note = f"；配置 {general_name} 专用飞书推送后将自动优先改由其发出" if general_name else ""
        summary = (
            f"飞书人工干预群聊提醒 已配置（模式 {eff_mode}，{target_desc}，已绑定 {bound} 位成员{fallback_note}；"
            f"调整可运行 {guide_cmd}）"
        )
    return {
        "configured": True,
        "effective_mode": eff_mode,
        "sender_source": sender_source,
        "chat_id": chat_id,
        "bound_members": bound,
        "issuebot_name": issue_name,
        "generalbot_name": general_name,
        "preferred_bot_name": preferred_bot,
        "guide_command": guide_cmd,
        "summary_line": summary,
    }


def _select_chat_by_name(chats, chat_name):
    target = chat_name.strip()
    exact = [c for c in chats if c["name"] == target]
    if len(exact) == 1:
        return exact[0]
    ci = [c for c in chats if c["name"].lower() == target.lower()]
    if len(ci) == 1:
        return ci[0]
    if len(exact) > 1 or len(ci) > 1:
        choices = ", ".join(f"{c['name']}({c['chat_id']})" for c in (exact or ci))
        raise ValueError(f"发现多个同名飞书群 {chat_name!r}：{choices}；请改用 --chat-id 精确指定")
    available = ", ".join(f"{c['name']}({c['chat_id']})" for c in chats) or "无（请先将机器人拉入目标飞书群）"
    raise ValueError(f"未找到飞书群 {chat_name!r}；当前机器人所在群：{available}")


def configure(
    home,
    *,
    enable=False,
    disable=False,
    mode=None,
    webhook_url=None,
    webhook_secret=None,
    app_id=None,
    app_secret=None,
    chat_id=None,
    chat_name=None,
    receive_id_type=None,
    base_url=None,
    bind_members=(),
    unbind_members=(),
    sync_members=False,
    discover_chats=False,
    default_mentions=(),
    clear_default_mentions=False,
    fallback_mention_all=None,
    events=(),
    dedupe_seconds=None,
    multica_app_url=None,
    clear_state=False,
    test=False,
    test_member=None,
    apply=False,
    cli_fn=None,
    http_post=None,
    http_get=None,
    now_fn=None,
):
    if enable and disable:
        raise ValueError("Cannot combine --enable and --disable")
    if chat_id is not None and chat_name is not None:
        raise ValueError("Specify at most one of --chat-id or --chat-name")
    home = Path(home).expanduser().resolve()
    if not home.exists():
        raise ValueError(f"State directory does not exist: {home}")
    check_admin_cache_locks(home)

    cfg_path = _check_safe_file(home / FEISHU_CONFIG_FILENAME)
    state_path = _check_safe_file(home / FEISHU_STATE_FILENAME)
    existing = load_config(cfg_path)
    cfg = copy.deepcopy(existing) if existing is not None else default_config()

    native_ctx = _load_native_context(home)
    ws_token = None
    prof_token = None
    use_cli = cli_fn or multica_api.cli
    if native_ctx.get("workspace"):
        ws_token = multica_api.workspace_id.set(native_ctx["workspace"])
    if "profile" in native_ctx:
        prof_token = multica_api.profile.set(native_ctx.get("profile") or None)

    try:
        has_transport_mutations = any([
            mode is not None,
            webhook_url is not None,
            webhook_secret is not None,
            app_id is not None,
            app_secret is not None,
            chat_id is not None,
            chat_name is not None,
            receive_id_type is not None,
            base_url is not None,
        ])
        has_mutations = any([
            enable,
            disable,
            has_transport_mutations,
            bool(bind_members),
            bool(unbind_members),
            sync_members,
            bool(default_mentions),
            clear_default_mentions,
            fallback_mention_all is not None,
            bool(events),
            dedupe_seconds is not None,
            multica_app_url is not None,
        ])

        if apply and native_ctx and (has_mutations or test or clear_state):
            from workflow_admin import require_operator
            require_operator(use_cli, native_ctx.get("owner"))
        if enable:
            cfg["enabled"] = True
        if disable:
            cfg["enabled"] = False
        if mode is not None:
            cfg["mode"] = mode
        if webhook_url is not None:
            cfg["webhook"]["url"] = webhook_url.strip()
        if webhook_secret is not None:
            cfg["webhook"]["secret"] = webhook_secret.strip()
        if app_id is not None:
            cfg["app"]["app_id"] = app_id.strip()
        if app_secret is not None:
            cfg["app"]["app_secret"] = app_secret.strip()
        if chat_id is not None:
            cfg["app"]["chat_id"] = chat_id.strip()
        if receive_id_type is not None:
            cfg["app"]["receive_id_type"] = receive_id_type.strip()
        if base_url is not None:
            cfg["app"]["base_url"] = base_url.strip().rstrip("/")
        if dedupe_seconds is not None:
            cfg["dedupe_seconds"] = dedupe_seconds
        if multica_app_url is not None:
            cfg["multica_app_url"] = multica_app_url.strip().rstrip("/")
        if fallback_mention_all is not None:
            cfg["fallback_mention_all"] = fallback_mention_all == "on"

        for spec in events:
            if "=" not in spec:
                raise ValueError(f"Invalid --event {spec!r}; expected '<event>=on|off'")
            ev_name, ev_val = (x.strip() for x in spec.split("=", 1))
            if ev_name not in EVENT_TYPES:
                raise ValueError(f"Unknown event {ev_name!r}; expected one of {', '.join(EVENT_TYPES)}")
            if ev_val not in ("on", "off"):
                raise ValueError(f"Invalid toggle for {ev_name}: {ev_val!r}; expected on|off")
            cfg["events"][ev_name] = (ev_val == "on")

        # Validate normalized config early
        cfg = normalize_config(cfg)

        discovered_chats = None
        selected_chat = None
        if discover_chats or chat_name is not None:
            app_creds = resolve_app_credentials(cfg)
            if not app_creds:
                raise ValueError("--discover-chats / --chat-name 需要先提供 --app-id 与 --app-secret（或已保存的自建应用凭据）")
            probe = FeishuNotifier(cfg, state_path=state_path, cli_fn=use_cli, http_post=http_post, http_get=http_get, now_fn=now_fn, dry_run=True)
            chats = probe.list_chats(app_creds)
            if chat_name is not None:
                selected_chat = _select_chat_by_name(chats, chat_name)
                cfg["app"]["chat_id"] = selected_chat["chat_id"]
                if not cfg["app"].get("receive_id_type"):
                    cfg["app"]["receive_id_type"] = "chat_id"
            if discover_chats:
                discovered_chats = []
                for c in chats:
                    entry = dict(c)
                    try:
                        entry["members"] = probe.list_chat_members(app_creds, c["chat_id"])
                    except Exception as exc:
                        entry["members"] = []
                        entry["members_error"] = str(exc)
                    discovered_chats.append(entry)

        need_ws_members = bool(bind_members or unbind_members or sync_members or default_mentions or test_member)
        ws_members = {}
        if need_ws_members or (not has_mutations and not test and not clear_state and not discover_chats):
            try:
                rows = use_cli("workspace", "member", "list")
                if isinstance(rows, list):
                    for row in rows:
                        uid = row.get("user_id") or row.get("id")
                        if uid:
                            ws_members[uid] = {
                                "id": uid,
                                "name": str(row.get("name") or row.get("display_name") or row.get("email") or uid).strip(),
                                "email": str(row.get("email") or "").strip(),
                            }
            except Exception:
                if bind_members or unbind_members or sync_members or test_member:
                    ws_members = {}

        operational_ctx = _operational_context(home)
        eff_cfg_pre, sender_source_pre = resolve_operational_config(home, base_cfg=cfg, native_ctx=operational_ctx)
        cfg_app_id = _resolve_app_id_safe(cfg)
        bind_app_id = (
            eff_cfg_pre["app"]["app_id"]
            if not has_transport_mutations and sender_source_pre == "general" and eff_cfg_pre
            else cfg_app_id
        )
        changed_bindings = []
        for spec in bind_members:
            member_ref, fields = _parse_bind_spec(spec)
            member = _resolve_multica_member(member_ref, ws_members)
            uid = member["id"]
            entry = dict(cfg["members"].get(uid) or {"name": "", "open_id": "", "user_id": "", "email": "", "mobile": ""})
            if not entry["name"] and member.get("name"):
                entry["name"] = member["name"]
            if not entry["email"] and member.get("email") and not entry.get("contact_field"):
                entry["email"] = member["email"]
            changed_bindings.append((uid, dict(entry)))
            if "open_id" in fields:
                _set_member_open_id(entry, fields["open_id"], cfg_app_id, bind_app_id)
            else:
                # An explicit change of contact must supersede a previously synced ID.
                entry["open_id"] = ""
                entry.pop("open_id_app_id", None)
                entry.pop("open_ids", None)
                if "email" in fields or "mobile" in fields:
                    entry["user_id"] = ""
                    entry["email"] = entry["mobile"] = ""
                    entry["contact_field"] = "email" if "email" in fields else "mobile"
                entry.update(fields)
            cfg["members"][uid] = entry

        for ref in unbind_members:
            try:
                member = _resolve_multica_member(ref, ws_members)
                uid = member["id"]
            except ValueError:
                uid = ref.strip()
            changed_bindings.append((uid, cfg["members"].pop(uid, ws_members.get(uid, {}))))

        if clear_default_mentions:
            cfg["default_mentions"] = []
        for ref in default_mentions:
            r = ref.strip()
            if r == "all" or r.startswith("ou_"):
                ref = {"open_id": r, "open_id_app_id": bind_app_id} if r != "all" and bind_app_id else r
                if ref not in cfg["default_mentions"]:
                    cfg["default_mentions"].append(ref)
            else:
                member = _resolve_multica_member(r, ws_members)
                if member["id"] not in cfg["default_mentions"]:
                    cfg["default_mentions"].append(member["id"])

        sync_summary = None
        if sync_members:
            resolved_count = 0
            unresolved = []
            unmatched_group_members = []
            for uid, info in ws_members.items():
                entry = dict(cfg["members"].get(uid) or {"name": "", "open_id": "", "user_id": "", "email": "", "mobile": ""})
                if info.get("name"):
                    entry["name"] = info["name"]
                if info.get("email") and not entry.get("contact_field"):
                    entry["email"] = info["email"]
                cfg["members"][uid] = entry
            sync_cfg = cfg if has_transport_mutations else (eff_cfg_pre or cfg)
            sync_mode, creds = resolve_effective_mode(sync_cfg)
            sync_app_id = creds.get("app_id", "") if sync_mode == "app" else ""
            if sync_mode == "app" and apply:
                tmp_notifier = FeishuNotifier(
                    sync_cfg, state_path=state_path, cli_fn=use_cli, http_post=http_post, http_get=http_get,
                    now_fn=now_fn, sender_source="feishu" if has_transport_mutations else sender_source_pre,
                    native_ctx=operational_ctx,
                )
                tmp_notifier._verify_operational_sender()
                # 1. Prefer matching group members by name when chat_id is a group chat
                if creds.get("receive_id_type", "chat_id") == "chat_id" and creds.get("chat_id"):
                    try:
                        group_members = tmp_notifier.list_chat_members(creds, creds["chat_id"])
                    except Exception:
                        group_members = []
                    by_name = {}
                    for gm in group_members:
                        key = gm["name"].strip().lower()
                        if key:
                            by_name.setdefault(key, []).append(gm)
                    matched_oids = set()
                    for uid, entry in cfg["members"].items():
                        existing_oid = _member_open_id(entry, cfg_app_id, sync_app_id)
                        if existing_oid:
                            matched_oids.add(existing_oid)
                            continue
                        if entry.get("contact_field"):
                            continue
                        nkey = (entry.get("name") or "").strip().lower()
                        hits = by_name.get(nkey) or []
                        if len(hits) == 1:
                            oid = hits[0]["open_id"]
                            _set_member_open_id(entry, oid, cfg_app_id, sync_app_id)
                            matched_oids.add(oid)
                            resolved_count += 1
                    unmatched_group_members = [gm for gm in group_members if gm["open_id"] not in matched_oids]
                # 2. Fallback to email/mobile contact lookup for remaining unresolved workspace members
                emails = [
                    e["email"] for e in cfg["members"].values()
                    if not _member_open_id(e, cfg_app_id, sync_app_id) and e.get("email")
                ]
                mobiles = [
                    e["mobile"] for e in cfg["members"].values()
                    if not _member_open_id(e, cfg_app_id, sync_app_id) and e.get("mobile")
                ]
                if emails or mobiles:
                    try:
                        res = tmp_notifier._resolve_open_ids_via_app(creds, emails=emails, mobiles=mobiles)
                    except Exception:
                        res = {}
                    for uid, entry in cfg["members"].items():
                        if not _member_open_id(entry, cfg_app_id, sync_app_id):
                            oid = (
                                res.get(f"email:{entry['email'].lower()}") if entry.get("email") else None
                            ) or (
                                res.get(f"mobile:{entry['mobile']}") if entry.get("mobile") else None
                            )
                            if oid:
                                _set_member_open_id(entry, oid, cfg_app_id, sync_app_id)
                                resolved_count += 1
                tmp_notifier.flush_state()
            for uid, entry in cfg["members"].items():
                has_oid = _member_open_id(entry, cfg_app_id, sync_app_id)
                if not has_oid and not entry.get("user_id"):
                    unresolved.append({"id": uid, "name": entry.get("name") or uid, "email": entry.get("email", "")})
            sync_summary = {
                "workspace_members": len(ws_members),
                "resolved_open_ids": resolved_count,
                "unresolved": unresolved,
                "unmatched_group_members": unmatched_group_members,
            }

        eff_cfg, sender_source = resolve_operational_config(home, base_cfg=cfg, native_ctx=operational_ctx)
        eff_mode, creds = resolve_effective_mode(eff_cfg) if eff_cfg is not None else (None, {})
        if apply and has_mutations:
            _invalidate_member_cache(state_path, changed_bindings)
            save(cfg_path, cfg)
            ignore = home / ".gitignore"
            if ignore.exists() and not ignore.is_symlink() and ignore.resolve() == ignore:
                existing_lines = ignore.read_text(encoding="utf-8-sig").splitlines()
                missing_ignore = [n for n in (FEISHU_CONFIG_FILENAME, FEISHU_STATE_FILENAME) if n not in existing_lines]
                if missing_ignore:
                    suffix = ("\n" if existing_lines and not ignore.read_text(encoding="utf-8-sig").endswith("\n") else "") + "\n".join(missing_ignore) + "\n"
                    with ignore.open("a", encoding="utf-8") as stream:
                        stream.write(suffix)
        if apply and clear_state and state_path.exists():
            state_path.unlink()

        test_result = None
        if test:
            target_ids = []
            if test_member:
                m = _resolve_multica_member(test_member, ws_members)
                target_ids.append(m["id"])
            elif native_ctx.get("tech_lead"):
                target_ids.append(native_ctx["tech_lead"])
            test_cfg = cfg if has_transport_mutations else (eff_cfg or cfg)
            test_source = "feishu" if has_transport_mutations else sender_source
            notifier = FeishuNotifier(
                test_cfg,
                state_path=state_path,
                cli_fn=use_cli,
                http_post=http_post,
                http_get=http_get,
                now_fn=now_fn,
                dry_run=(not apply),
                sender_source=test_source,
                native_ctx=operational_ctx,
            )
            test_result = notifier.notify(
                event_type="need_human",
                repository=native_ctx.get("repository", "unknown-repo"),
                branch=native_ctx.get("branch", "main"),
                reason="manual_test_notification",
                target_user_ids=target_ids,
                fallback_user_ids=[native_ctx["tech_lead"]] if native_ctx.get("tech_lead") else (),
                dedupe_key=None,
                action_hint="这是一条人工触发的飞书提醒测试消息，用于确认通道与 @ 提醒正常工作。",
                force=True,
            )

        state_data = load_state(state_path)
        display_config = cfg
        if sender_source == "general" and not has_transport_mutations:
            display_config = dict(cfg, members=eff_cfg["members"])
        return {
            "apply": apply,
            "configured": existing is not None or (apply and has_mutations) or sender_source == "general",
            "config_path": str(cfg_path),
            "effective_mode": eff_mode,
            "sender_source": sender_source,
            "dispatch_support": _dispatch_support_status(native_ctx, use_cli),
            "config": redact_config(display_config),
            "dedupe_entries": len(state_data.get("sent", {})),
            "cached_open_ids": len(state_data.get("open_id_cache", {})),
            "selected_chat": selected_chat,
            "discovered_chats": discovered_chats,
            "sync": sync_summary,
            "clear_state": clear_state,
            "test": test_result,
        }
    finally:
        if ws_token is not None:
            multica_api.workspace_id.reset(ws_token)
        if prof_token is not None:
            multica_api.profile.reset(prof_token)


def run_setup_guide(
    home,
    *,
    issuebot_name=None,
    generalbot_name=None,
    input_fn=input,
    secret_fn=None,
    cli_fn=None,
    http_post=None,
    http_get=None,
    now_fn=None,
    output_fn=print,
):
    """Interactive guided wizard to connect Feishu group chat alerts after install or cleanup."""
    home = Path(home).expanduser().resolve()
    info = setup_guidance(home, issuebot_name=issuebot_name, generalbot_name=generalbot_name)
    general_name = info.get("generalbot_name") or ""
    bot_name = general_name or info["issuebot_name"]
    ask_secret = secret_fn or (getpass.getpass if sys.stdin.isatty() else input_fn)

    output_fn("=== MTW 飞书人工干预群聊提醒配置向导 ===")
    output_fn(info["summary_line"])
    output_fn("选择接入方式：")
    if general_name:
        output_fn(f"  1) 使用 General 机器人 {general_name}（推荐由 General 发送人工处理请求，Issue 机器人专注收单）")
    else:
        output_fn(f"  1) 复用 Multica 扫码创建的 {bot_name} 机器人（推荐：无需额外建机器人，自动发现群聊与全群成员 open_id）")
    output_fn("  2) 飞书群自定义机器人 Webhook（粘贴 Webhook 地址，可选加签与 @所有人 兜底）")
    output_fn("  3) 暂不配置，稍后再设")
    choice = input_fn("请选择 [1/2/3]（默认 1）: ").strip() or "1"
    if choice == "3":
        output_fn(f"已跳过。后续随时运行：{info['guide_command']}")
        return {"skipped": True, "guide_command": info["guide_command"]}

    if choice == "1" and general_name:
        output_fn(f"请确认已在 Multica 的 {general_name} → 消息渠道 → 飞书 完成扫码，并将 {general_name} 拉入目标飞书群。")
        output_fn("在飞书开放平台（open.feishu.cn/app）打开该机器人应用，复制 App ID 与 App Secret（Windows 下将自动使用 DPAPI 加密保存）。")
        app_id = input_fn("App ID (cli_...): ").strip()
        app_secret = ask_secret("App Secret (留空取消): ").strip()
        if not app_id or not app_secret:
            output_fn("未填写完整 App ID / App Secret，已取消。")
            return {"cancelled": True}
        probe = configure_general(
            home,
            app_id=app_id,
            app_secret=app_secret,
            discover_chats=True,
            apply=False,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        chats = probe.get("discovered_chats") or []
        chosen_chat_id = ""
        if chats:
            output_fn("检测到该机器人已加入以下飞书群：")
            for idx, c in enumerate(chats, 1):
                m_cnt = len(c.get("members") or [])
                output_fn(f"  {idx}) {c['name'] or '(未命名群)'} ({c['chat_id']}，成员 {m_cnt} 人)")
            pick = input_fn(f"选择目标群聊 [1-{len(chats)}]（默认 1，或直接输入 oc_...）: ").strip() or "1"
            if pick.isdigit() and 1 <= int(pick) <= len(chats):
                chosen_chat_id = chats[int(pick) - 1]["chat_id"]
            else:
                chosen_chat_id = pick
        else:
            output_fn(f"未检测到 {general_name} 所在的飞书群（请先将该机器人拉入目标群，并确认具备 im:chat:read 权限）。")
            chosen_chat_id = input_fn("也可手动输入目标群 chat_id (oc_...，留空取消): ").strip()
            if not chosen_chat_id:
                return {"cancelled": True}

        preview = configure_general(
            home,
            enable=True,
            app_id=app_id,
            app_secret=app_secret,
            chat_id=chosen_chat_id,
            apply=False,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        output_fn("预览 General 飞书配置（凭据已脱敏，已校验机器人身份）：")
        output_fn(json.dumps(preview["config"], ensure_ascii=False, indent=2))
        if input_fn("确认保存并同步群成员 open_id？[y/N] ").strip().lower() != "y":
            output_fn("已取消，未写入配置。")
            return {"cancelled": True, "preview": preview}
        saved_general = configure_general(
            home,
            enable=True,
            app_id=app_id,
            app_secret=app_secret,
            chat_id=chosen_chat_id,
            apply=True,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        saved = configure(
            home,
            enable=True,
            sync_members=True,
            fallback_mention_all="off",
            clear_state=True,
            apply=True,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        saved["general_config_path"] = saved_general["config_path"]
        saved["verified_general_sender"] = saved_general.get("verified_general_sender")
        unmatched = (saved.get("sync") or {}).get("unmatched_group_members") or []
        output_fn(f"General 飞书配置已保存到 {saved_general['config_path']}，成员映射已同步到 {saved['config_path']}（已自动忽略于 .gitignore）。")
        if unmatched:
            names = ", ".join(f"{m['name']}({m['open_id']})" for m in unmatched)
            output_fn(f"群内尚未加入 Multica 工作区的成员：{names}（后续加入后重跑 --sync-members --apply 即可自动绑定）。")
        return saved

    if choice == "1":
        output_fn(f"请确认已在 Multica 的 {bot_name} → 消息渠道 → 飞书 完成扫码，并仅将该 {bot_name} 机器人拉入目标飞书群。")
        output_fn("在飞书开放平台（open.feishu.cn/app）打开该机器人应用，复制 App ID 与 App Secret（也支持填 env:VAR_NAME）。")
        app_id = input_fn("App ID (cli_... 或 env:MTW_FEISHU_APP_ID): ").strip()
        app_secret = ask_secret("App Secret (留空取消，或填 env:MTW_FEISHU_APP_SECRET): ").strip()
        if not app_id or not app_secret:
            output_fn("未填写完整 App ID / App Secret，已取消。")
            return {"cancelled": True}
        probe = configure(
            home,
            mode="app",
            app_id=app_id,
            app_secret=app_secret,
            discover_chats=True,
            apply=False,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        chats = probe.get("discovered_chats") or []
        chosen_chat_id = ""
        if chats:
            output_fn("检测到该机器人已加入以下飞书群：")
            for idx, c in enumerate(chats, 1):
                m_cnt = len(c.get("members") or [])
                output_fn(f"  {idx}) {c['name'] or '(未命名群)'} ({c['chat_id']}，成员 {m_cnt} 人)")
            pick = input_fn(f"选择目标群聊 [1-{len(chats)}]（默认 1，或直接输入 oc_...）: ").strip() or "1"
            if pick.isdigit() and 1 <= int(pick) <= len(chats):
                chosen_chat_id = chats[int(pick) - 1]["chat_id"]
            else:
                chosen_chat_id = pick
        else:
            output_fn(f"未检测到 {bot_name} 所在的飞书群（请先将该机器人拉入目标群，并确认具备 im:chat:read 权限）。")
            chosen_chat_id = input_fn("也可手动输入目标群 chat_id (oc_...，留空取消): ").strip()
            if not chosen_chat_id:
                return {"cancelled": True}

        preview = configure(
            home,
            enable=True,
            mode="app",
            app_id=app_id,
            app_secret=app_secret,
            chat_id=chosen_chat_id,
            receive_id_type="chat_id",
            sync_members=True,
            fallback_mention_all="off",
            apply=False,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        output_fn("预览配置（凭据已脱敏）：")
        output_fn(json.dumps(preview["config"], ensure_ascii=False, indent=2))
        if input_fn("确认保存并同步群成员 open_id？[y/N] ").strip().lower() != "y":
            output_fn("已取消，未写入配置。")
            return {"cancelled": True, "preview": preview}
        saved = configure(
            home,
            enable=True,
            mode="app",
            app_id=app_id,
            app_secret=app_secret,
            chat_id=chosen_chat_id,
            receive_id_type="chat_id",
            sync_members=True,
            fallback_mention_all="off",
            clear_state=True,
            apply=True,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        unmatched = (saved.get("sync") or {}).get("unmatched_group_members") or []
        output_fn(f"配置已保存到 {saved['config_path']}（已自动忽略于 .gitignore）。")
        if unmatched:
            names = ", ".join(f"{m['name']}({m['open_id']})" for m in unmatched)
            output_fn(f"群内尚未加入 Multica 工作区的成员：{names}（后续加入后重跑 --sync-members --apply 即可自动绑定）。")
        return saved

    if choice == "2":
        wh_url = input_fn("飞书自定义机器人 Webhook URL (https://... 或 env:MTW_FEISHU_WEBHOOK_URL): ").strip()
        if not wh_url:
            output_fn("未填写 Webhook URL，已取消。")
            return {"cancelled": True}
        wh_secret = ask_secret("加签密钥 Secret（未开启加签直接回车，支持 env:MTW_FEISHU_WEBHOOK_SECRET）: ").strip()
        fb_all = "on" if input_fn("未绑定成员 ID 时是否兜底 @所有人？[y/N] ").strip().lower() == "y" else "off"
        preview = configure(
            home,
            enable=True,
            mode="webhook",
            webhook_url=wh_url,
            webhook_secret=wh_secret,
            fallback_mention_all=fb_all,
            apply=False,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        output_fn("预览配置（凭据已脱敏）：")
        output_fn(json.dumps(preview["config"], ensure_ascii=False, indent=2))
        if input_fn("确认保存？[y/N] ").strip().lower() != "y":
            output_fn("已取消，未写入配置。")
            return {"cancelled": True, "preview": preview}
        saved = configure(
            home,
            enable=True,
            mode="webhook",
            webhook_url=wh_url,
            webhook_secret=wh_secret,
            fallback_mention_all=fb_all,
            clear_state=True,
            apply=True,
            cli_fn=cli_fn,
            http_post=http_post,
            http_get=http_get,
            now_fn=now_fn,
        )
        output_fn(f"配置已保存到 {saved['config_path']}（已自动忽略于 .gitignore）。")
        return saved

    raise ValueError(f"无效选择：{choice!r}")


@multica_api.restore_api_context
def configure_general(
    home,
    *,
    enable=False,
    disable=False,
    app_id=None,
    app_secret=None,
    chat_id=None,
    chat_name=None,
    base_url=None,
    discover_chats=False,
    test=False,
    apply=False,
    cli_fn=None,
    http_post=None,
    http_get=None,
    now_fn=None,
):
    """Configure or verify the dedicated Generalbot Feishu transport."""
    if enable and disable:
        raise ValueError("Cannot pass both --enable and --disable")
    home = Path(home).expanduser().resolve()
    cfg_path = home / GENERAL_FEISHU_CONFIG_FILENAME
    loaded = load_config(cfg_path)
    cfg = {
        "enabled": bool(loaded.get("enabled")) if loaded else False,
        "mode": "app",
        "app": {
            "app_id": str(((loaded or {}).get("app") or {}).get("app_id") or "").strip(),
            "app_secret": str(((loaded or {}).get("app") or {}).get("app_secret") or "").strip(),
            "receive_id_type": "chat_id",
            "base_url": str(((loaded or {}).get("app") or {}).get("base_url") or DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL,
            "chat_id": str(((loaded or {}).get("app") or {}).get("chat_id") or "").strip(),
        },
    }
    if enable:
        cfg["enabled"] = True
    if disable:
        cfg["enabled"] = False
    if app_id is not None:
        val = app_id.strip()
        if val.lower().startswith("env:"):
            raise ValueError("General 专用飞书推送不支持 env: 凭据引用")
        cfg["app"]["app_id"] = val
    if app_secret is not None:
        val = app_secret.strip()
        if val.lower().startswith("env:"):
            raise ValueError("General 专用飞书推送不支持 env: 凭据引用")
        if val and not val.startswith("dpapi:") and sys.platform == "win32":
            val = dpapi_encrypt(val)
        cfg["app"]["app_secret"] = val
    if base_url is not None:
        val = base_url.strip().rstrip("/") or DEFAULT_BASE_URL
        if val not in ("https://open.feishu.cn", "https://open.larksuite.com"):
            raise ValueError("General 专用飞书推送仅支持 https://open.feishu.cn 或 https://open.larksuite.com")
        cfg["app"]["base_url"] = val
    if chat_id is not None:
        val = chat_id.strip()
        if val.lower().startswith("env:"):
            raise ValueError("General 专用飞书推送不支持 env: 凭据引用")
        cfg["app"]["chat_id"] = val

    if any(str(cfg["app"].get(k) or "").strip().lower().startswith("env:") for k in ("app_id", "app_secret", "chat_id")):
        raise ValueError("General 专用飞书推送不支持 env: 凭据引用")
    if cfg["app"]["base_url"] not in ("https://open.feishu.cn", "https://open.larksuite.com"):
        raise ValueError("General 专用飞书推送仅支持 https://open.feishu.cn 或 https://open.larksuite.com")

    has_mutations = any((
        enable,
        disable,
        app_id is not None,
        app_secret is not None,
        chat_id is not None,
        chat_name is not None,
        base_url is not None,
    ))

    native_ctx = _operational_context(home)
    if apply and (has_mutations or test):
        check_admin_cache_locks(home)
        from workflow_admin import require_operator
        if native_ctx.get("workspace"):
            multica_api.workspace_id.set(native_ctx["workspace"])
        if "profile" in native_ctx:
            multica_api.profile.set(native_ctx["profile"] or None)
        require_operator(cli_fn or multica_api.cli, native_ctx.get("owner"))
        if cfg["enabled"] and not _native_generalbot_name(native_ctx):
            raise ValueError("请先在本套工作流安装 Generalbot")

    probe_cfg = default_config()
    probe_cfg["enabled"] = cfg["enabled"]
    probe_cfg["mode"] = "app"
    probe_cfg["app"].update(cfg["app"])

    discovered_chats = None
    selected_chat = None
    if discover_chats or chat_name is not None:
        if not (cfg["app"].get("app_id") and cfg["app"].get("app_secret")):
            raise ValueError("--discover-chats / --chat-name 需要先提供 --app-id 与 --app-secret（或已保存的专用应用凭据）")
        creds = resolve_app_credentials(probe_cfg)
        if not creds:
            raise ValueError("--discover-chats / --chat-name 需要先提供 --app-id 与 --app-secret（或已保存的专用应用凭据）")
        probe = FeishuNotifier(probe_cfg, cli_fn=cli_fn, http_post=http_post, http_get=http_get, now_fn=now_fn, dry_run=True)
        chats = probe.list_chats(creds)
        if chat_name is not None:
            matched = _select_chat_by_name(chats, chat_name)
            cfg["app"]["chat_id"] = matched["chat_id"]
            probe_cfg["app"]["chat_id"] = matched["chat_id"]
            selected_chat = {"chat_id": matched["chat_id"], "name": matched["name"]}
        if discover_chats:
            discovered_chats = []
            for c in chats:
                entry = dict(c)
                try:
                    entry["members"] = probe.list_chat_members(creds, c["chat_id"])
                except Exception as exc:
                    entry["members"] = []
                    entry["members_error"] = str(exc)
                discovered_chats.append(entry)

    test_path = None
    if test:
        if not cfg["enabled"]:
            raise ValueError("General 专用飞书推送未启用，不能发送验证消息")
        if (not _native_generalbot_name(native_ctx) or not native_ctx.get("repository")
                or not native_ctx.get("branch")):
            raise ValueError("需要本套有效的 Generalbot 安装才能验证推送")
        from general_followup import history_file
        test_path = history_file(home).with_name("general-notify-state.json")

    verified_bot = None
    if cfg["enabled"]:
        if not all(cfg["app"].get(k) for k in ("app_id", "app_secret", "chat_id")):
            raise ValueError("启用 General 专用飞书推送需要提供 --app-id、--app-secret（或 --app-secret-stdin）与 --chat-id / --chat-name")
        if any(str(cfg["app"].get(k) or "").strip().lower().startswith("env:") for k in ("app_id", "app_secret", "chat_id")):
            raise ValueError("General 专用飞书推送不支持 env: 凭据引用")
        if _native_generalbot_name(native_ctx):
            from generalbot import verify_general_sender
            resolved = resolve_app_credentials(probe_cfg)
            if not resolved:
                raise ValueError("General 专用飞书应用凭据解析失败")
            verify_cfg = copy.deepcopy(probe_cfg)
            verify_cfg["app"] = resolved
            verify_cfg.update(default_mentions=[], fallback_mention_all=False, routes={})
            sender = FeishuNotifier(verify_cfg, state_path=test_path, cli_fn=cli_fn,
                                   http_post=http_post, http_get=http_get, now_fn=now_fn,
                                   dry_run=not (test and apply))
            verify_general_sender(sender, native_ctx)
            verified_bot = True

    if apply and has_mutations:
        save(cfg_path, cfg)
        ignore = home / ".gitignore"
        if ignore.exists() and not ignore.is_symlink() and ignore.resolve() == ignore:
            raw_ignore = ignore.read_text(encoding="utf-8-sig")
            existing_lines = raw_ignore.splitlines()
            if "general-feishu-notify.json" not in existing_lines:
                suffix = ("\n" if raw_ignore and not raw_ignore.endswith("\n") else "") + "general-feishu-notify.json\n"
                with ignore.open("a", encoding="utf-8") as stream:
                    stream.write(suffix)

    test_result = None
    if test:
        from contextlib import nullcontext
        from installation_lock import installation_lock
        with installation_lock(home / "general-notify", "general notification test") if apply else nullcontext():
            if apply:
                test_path.parent.mkdir(exist_ok=True)
                # Verify persistence before posting; never resend a card because its receipt was lost.
                with installation_lock(test_path.parent / "feishu-state", "feishu notify state"):
                    save(test_path, load_state(test_path))
            key = f"general-test:{time.time_ns()}"
            test_result = sender.notify(
                event_type="general_test", repository=native_ctx["repository"], branch=native_ctx["branch"],
                agent_name=_native_generalbot_name(native_ctx), reason="管理员通知链路验证",
                details=["【验证消息】仅验证消息发送与通知状态保存，不是正式周报，无需处理。"],
                dedupe_key=key,
            )
            if apply and test_result["status"] == "sent":
                test_result["state_saved"] = key in load_state(test_path)["sent"]
                if not test_result["state_saved"]:
                    test_result.update(status="sent_state_unconfirmed",
                                       error="验证消息已发送，但通知状态保存未确认；请勿直接重发")

    redacted = redact_config(probe_cfg)
    return {
        "apply": bool(apply),
        "general": True,
        "test": test_result,
        "configured": bool(cfg["enabled"] and all(cfg["app"].get(k) for k in ("app_id", "app_secret", "chat_id"))),
        "config_path": str(cfg_path),
        "verified_general_sender": verified_bot,
        "selected_chat": selected_chat,
        "discovered_chats": discovered_chats,
        "config": {
            "enabled": cfg["enabled"],
            "mode": "app",
            "app": redacted["app"],
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, help="Local MTW cache directory containing native.json")
    parser.add_argument("--general", action="store_true", help="Configure dedicated Generalbot Feishu push (general-feishu-notify.json)")
    parser.add_argument("--setup-guide", action="store_true", help="Run interactive guided setup to bind Feishu group chat alerts")
    parser.add_argument("--discover-chats", action="store_true", help="List Feishu groups and members visible to the configured app (read-only)")
    parser.add_argument("--enable", action="store_true", help="Enable Feishu notifications")
    parser.add_argument("--disable", action="store_true", help="Disable Feishu notifications")
    parser.add_argument("--mode", choices=MODES, help="Delivery mode: webhook, app, or auto")
    parser.add_argument("--webhook-url", help="Feishu custom bot webhook URL or env:VAR_NAME")
    parser.add_argument("--webhook-secret", help="Optional Feishu webhook signing secret or env:VAR_NAME (pass '' to clear)")
    parser.add_argument("--app-id", help="Feishu self-built app_id or env:VAR_NAME")
    parser.add_argument("--app-secret", help="Feishu self-built app_secret or env:VAR_NAME")
    parser.add_argument("--app-secret-stdin", action="store_true", help="Read Feishu app_secret from stdin so it never appears on the command line")
    parser.add_argument("--chat-id", help="Target Feishu chat_id (or open_id/user_id) for app mode")
    parser.add_argument("--chat-name", help="Resolve target Feishu chat_id automatically by group name in app mode")
    parser.add_argument("--receive-id-type", choices=RECEIVE_ID_TYPES, help="Target ID type for app mode (default: chat_id)")
    parser.add_argument("--base-url", help="Feishu/Lark Open API base URL (default: https://open.feishu.cn)")
    parser.add_argument("--bind-member", action="append", default=[], help="Bind Multica member to Feishu ID: '<member>=<ou_xxx|user_id|email:...|mobile:...>'")
    parser.add_argument("--unbind-member", action="append", default=[], help="Remove a member's Feishu binding")
    parser.add_argument("--sync-members", action="store_true", help="Sync Multica workspace members (matches group member names and/or email/mobile in app mode with --apply)")
    parser.add_argument("--default-mention", action="append", default=[], help="Always @mention this member/open_id/all")
    parser.add_argument("--clear-default-mentions", action="store_true", help="Clear default_mentions list")
    parser.add_argument("--fallback-mention-all", choices=("on", "off"), help="Fallback to @all when no target has a Feishu ID")
    parser.add_argument("--event", action="append", default=[],
                        help="Toggle event category: '<" + "|".join(EVENT_TYPES) + ">=on|off'. "
                             "issue_completed 默认开启，手工工单完成后只 @ 原提单人，缺少映射或发送失败时由调度补发。")
    parser.add_argument("--dedupe-seconds", type=int, help="Deduplication window in seconds (0 disables dedupe)")
    parser.add_argument("--multica-app-url", help="Optional Multica web app base URL for issue link buttons")
    parser.add_argument("--clear-state", action="store_true", help="Clear local dedupe and open_id cache state")
    parser.add_argument("--test", action="store_true", help="Preview (or with --apply, send) a test Feishu card")
    parser.add_argument("--test-member", help="Optional member to @mention in --test")
    parser.add_argument("--apply", action="store_true", help="Persist configuration changes or send the --test message")
    args = parser.parse_args(argv)
    try:
        from contextlib import nullcontext
        from installation_lock import installation_lock

        if args.app_secret is not None and args.app_secret_stdin:
            raise ValueError("Cannot pass both --app-secret and --app-secret-stdin")

        if args.setup_guide:
            if args.general:
                raise ValueError("--setup-guide cannot be combined with --general")
            if args.app_secret_stdin:
                raise ValueError("--setup-guide cannot be combined with --app-secret-stdin")
            with installation_lock(args.state_dir, "feishu notify setup guide"):
                run_setup_guide(args.state_dir)
            return 0

        if args.app_secret_stdin:
            app_secret = sys.stdin.read().strip()
            if not app_secret:
                raise ValueError("--app-secret-stdin received empty input")
        else:
            app_secret = args.app_secret

        if args.general:
            if args.mode not in (None, "app"):
                raise ValueError("--general only supports --mode app")
            if args.receive_id_type not in (None, "chat_id"):
                raise ValueError("--general only supports --receive-id-type chat_id")
            unsupported = [
                flag for flag, active in (
                    ("--webhook-url", args.webhook_url is not None),
                    ("--webhook-secret", args.webhook_secret is not None),
                    ("--bind-member", bool(args.bind_member)),
                    ("--unbind-member", bool(args.unbind_member)),
                    ("--sync-members", bool(args.sync_members)),
                    ("--default-mention", bool(args.default_mention)),
                    ("--clear-default-mentions", bool(args.clear_default_mentions)),
                    ("--fallback-mention-all", args.fallback_mention_all is not None),
                    ("--event", bool(args.event)),
                    ("--dedupe-seconds", args.dedupe_seconds is not None),
                    ("--multica-app-url", args.multica_app_url is not None),
                    ("--clear-state", bool(args.clear_state)),
                    ("--test-member", args.test_member is not None),
                )
                if active
            ]
            if unsupported:
                raise ValueError(f"--general does not support: {', '.join(unsupported)}")
            with installation_lock(args.state_dir, "general feishu notify apply") if args.apply else nullcontext():
                result = configure_general(
                    args.state_dir,
                    enable=args.enable,
                    disable=args.disable,
                    app_id=args.app_id,
                    app_secret=app_secret,
                    chat_id=args.chat_id,
                    chat_name=args.chat_name,
                    base_url=args.base_url,
                    discover_chats=args.discover_chats,
                    test=args.test,
                    apply=args.apply,
                )
                print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        with installation_lock(args.state_dir, "feishu notify apply") if args.apply else nullcontext():
            result = configure(
                args.state_dir,
                enable=args.enable,
                disable=args.disable,
                mode=args.mode,
                webhook_url=args.webhook_url,
                webhook_secret=args.webhook_secret,
                app_id=args.app_id,
                app_secret=app_secret,
                chat_id=args.chat_id,
                chat_name=args.chat_name,
                receive_id_type=args.receive_id_type,
                base_url=args.base_url,
                bind_members=args.bind_member,
                unbind_members=args.unbind_member,
                sync_members=args.sync_members,
                discover_chats=args.discover_chats,
                default_mentions=args.default_mention,
                clear_default_mentions=args.clear_default_mentions,
                fallback_mention_all=args.fallback_mention_all,
                events=args.event,
                dedupe_seconds=args.dedupe_seconds,
                multica_app_url=args.multica_app_url,
                clear_state=args.clear_state,
                test=args.test,
                test_member=args.test_member,
                apply=args.apply,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
