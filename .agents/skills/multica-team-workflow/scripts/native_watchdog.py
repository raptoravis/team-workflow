"""Independent administrator health checks. No worker dispatch or Git writes."""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
import re
import subprocess
from pathlib import Path
import time

from feishu_notify import FeishuNotifier, SHANGHAI_TZ
from installation_lock import installation_lock
from multica_api import cli, load
from native import native_state
from native_contract import MERGE_SLOT_KEY, WORK_WINDOW_KEY, scope_digest
from native_health import inspect
from native_autopilots import TITLES
from queue_drain import inventory, closed
from resources import save

CATALOG_LAG_GRACE_SECONDS = 6 * 60 * 60
AUX_HEARTBEAT_GRACE_SECONDS = 6 * 60 * 60
AUX_RECENT_COMPLETED_MAX_AGE_SECONDS = 5400
RUN_FAILURE_ALERT_THRESHOLD = 2
# Network-class failures (EOF/timeout/5xx) on high-frequency lanes usually self-heal; only alert when they persist.
TRANSIENT_NETWORK_GRACE_SECONDS = 30 * 60
_TRANSIENT_NETWORK_CODES = frozenset({"latest_run_failed", "missing_or_stale_heartbeat"})
HIGH_FREQ_LANES = frozenset({"dev", "qa_handoff", "qa", "scan", "test", "ci", "general_patrol"})

_COMPLETED_NO_HEARTBEAT_GUIDANCE = {
    "wait_deployment": "线上环境尚未部署到目标提交（wait_deployment），按规则跳过发布与心跳；请检查目标分支部署流水线是否延迟或失败，部署对齐后下轮会自动恢复",
    "tip_changed": "运行期间目标分支有新提交（tip_changed）而主动退出，等待下轮基于最新提交重跑",
    "env_dependency_missing": "本机工作树依赖未同步（如 .venv / node_modules 缺包）导致测试校验未通过，未写入心跳；请打开该 Run 查看缺失依赖，在对应工作树同步后等待下轮",
    "preflight_failed": "工作树预检（publisher_check）未通过，未写入心跳；请检查该节点工作树的 git status、分支状态及 Git 身份配置",
    "test_gate_failed": "测试门禁阶段（check/final）未通过，按规则停止发布与心跳；请打开该 Run 查看具体失败用例或环境阻塞项",
    "window_stopped": "命中工作窗口收口或非排班时段而未写入心跳；若已进入有效工作时段，请等待下一周期或核对最近运行记录",
}
_RECENT_BLOCKER_LABELS = {
    "env_dependency_missing": "本机工作树依赖未同步（如 .venv / node_modules 缺包）",
    "preflight_failed": "工作树预检（publisher_check）失败",
    "test_gate_failed": "测试门禁（check/final）未通过",
}


def _is_auxiliary_blocker(blocker):
    code, _, lane = blocker.partition(":")
    return code == "scan_catalog" or lane in ("test", "scan") or lane.startswith("general_")


def _format_duration(seconds):
    total = max(int(seconds), 0)
    if total < 60:
        return f"{total} 秒"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rem = divmod(minutes, 60)
    return f"{hours} 小时 {rem} 分钟" if rem else f"{hours} 小时"


def _format_local_time(iso_str):
    if not isinstance(iso_str, str) or not iso_str.strip():
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return None
        return dt.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M %Z")
    except (ValueError, TypeError, OverflowError):
        return None


def _short_run_id(run_id):
    if not isinstance(run_id, str) or not run_id.strip():
        return ""
    return run_id.strip()[:8]


def _describe_heartbeat_blocker(lane_info):
    """Build actionable, secret-free guidance for missing_or_stale_heartbeat when lane evidence is available."""
    hb = lane_info.get("heartbeat")
    age = lane_info.get("heartbeat_age_seconds")
    stale_after = lane_info.get("stale_after_seconds")
    hb_state = lane_info.get("heartbeat_state")
    if not hb_state:
        if hb is None and age is None:
            hb_state = "missing"
        elif isinstance(age, (int, float)):
            hb_state = "stale"

    threshold_text = _format_duration(stale_after) if isinstance(stale_after, (int, float)) and stale_after > 0 else None
    if hb_state == "missing":
        lead = "CONTROL 尚无心跳记录（心跳缺失）。"
    elif hb_state == "invalid":
        lead = "CONTROL 中的心跳时间格式无效。"
    elif hb_state == "future":
        lead = "CONTROL 中的心跳时间晚于当前巡检时间（疑似时钟偏移）。"
    elif hb_state == "unmatched":
        lead = "CONTROL 中的心跳无法与当前规则的已完成 Run 对应（可能为历史规则遗留）。"
    elif hb_state == "stale" and isinstance(age, (int, float)):
        hb_local = _format_local_time(hb)
        parts = []
        if hb_local:
            parts.append(f"上次心跳 {hb_local}")
        parts.append(f"已滞后 {_format_duration(age)}")
        if threshold_text:
            parts.append(f"阈值 {threshold_text}")
        lead = f"心跳已过期（{'，'.join(parts)}）。"
    else:
        return "心跳缺失、过期或无法与该规则的已完成 Run 对应。请检查最近 Run 的结果、Runtime 和 CONTROL 心跳更新时间。"

    pending = lane_info.get("pending_or_running")
    latest_status = lane_info.get("latest_status")
    latest_short = _short_run_id(lane_info.get("latest_run_id"))
    run_ref = f"（Run `{latest_short}`）" if latest_short else ""
    comp_at = lane_info.get("latest_completed_at")
    comp_local = _format_local_time(comp_at)
    comp_age = lane_info.get("latest_completed_age_seconds")
    comp_short = _short_run_id(lane_info.get("latest_completed_run_id") or lane_info.get("latest_run_id"))
    comp_ref = f"Run `{comp_short}`" if comp_short else "最近 Run"

    if isinstance(pending, int) and pending > 0:
        status_note = f"（状态：{latest_status}）" if latest_status else ""
        body = f"当前有 {pending} 个未结束 Run{run_ref}{status_note}，请检查该 Run 是否卡住或 Runtime 排队拥堵。"
    elif latest_status == "failed":
        cat = classify_failure_reason(lane_info.get("latest_error"))
        cat_note = f"（错误归类：{cat}）" if cat else ""
        body = f"最近 Run{run_ref} 执行失败{cat_note}，请打开该 Run 查看错误详情并检查 Runtime。"
    elif (comp_local is not None and isinstance(comp_age, (int, float))
          and isinstance(stale_after, (int, float)) and 0 <= comp_age <= stale_after):
        hint = lane_info.get("latest_completed_hint")
        guidance = _COMPLETED_NO_HEARTBEAT_GUIDANCE.get(hint)
        if guidance:
            body = f"调度与 Runtime 正常，{comp_ref} 已于 {comp_local} 完成，未写心跳原因：{guidance}。"
            rb = lane_info.get("recent_blocker_hint")
            if isinstance(rb, dict) and rb.get("hint") in _RECENT_BLOCKER_LABELS:
                rb_short = _short_run_id(rb.get("run_id"))
                rb_ref = f"Run `{rb_short}`" if rb_short else "近期 Run"
                body += f"另：{rb_ref} 曾因{_RECENT_BLOCKER_LABELS[rb['hint']]}未通过，建议一并查看并处理。"
        else:
            body = f"调度与 Runtime 正常，{comp_ref} 已于 {comp_local} 完成但未更新心跳；请打开该 Run 输出确认未写心跳原因（如等待前置条件、校验未通过或未执行心跳写入）。"
    elif comp_local is not None:
        thresh_note = f"（已超过阈值 {threshold_text}）" if threshold_text else "（已超过阈值）"
        body = f"最近已完成 {comp_ref} 停留在 {comp_local}{thresh_note}，请检查定时触发记录、最近 Run 及 Runtime 在线状态。"
    else:
        body = "尚无已完成的 Run，请检查定时触发记录及 Runtime 在线状态。"

    return lead + body

_NETWORK_FAILURE_RE = re.compile(
    r"\b(?:eof|econnreset|etimedout|econnrefused|ehostunreach)\b"
    r"|timed?\s*out|deadline exceeded|connection reset|connection refused"
    r"|broken pipe|tls handshake|dial tcp|no such host|network is unreachable"
    r"|bad gateway|service unavailable|gateway timeout"
    r"|\b(?:http|status(?:\s+code)?)\s*[:=]?\s*(?:502|503|504)\b"
)
_RATE_LIMIT_FAILURE_RE = re.compile(
    r"rate[\s_-]*limit|too many requests|\b(?:http|status(?:\s+code)?)\s*[:=]?\s*429\b"
)
_AUTH_FAILURE_RE = re.compile(
    r"eligibility check|unauthorized|unauthenticated|forbidden|invalid_grant"
    r"|oauth|token expired|auth(?:entication)?\s+failed"
    r"|\b(?:http|status(?:\s+code)?)\s*[:=]?\s*(?:401|403)\b"
)
_RUNTIME_FAILURE_RE = re.compile(
    r"runtime offline|agent offline|daemon|executable file not found"
    r"|command not found|process exited|exit status|sigkill|sigterm"
)
_SCRIPT_FAILURE_RE = re.compile(r"mtw_dispatch_error|mtw_watchdog_error|traceback|runtimeerror")


def classify_failure_reason(reason):
    """Map raw failure text to a safe category without leaking credentials or account details."""
    if not isinstance(reason, str) or not reason.strip():
        return None
    lower = reason.lower()
    is_network = bool(_NETWORK_FAILURE_RE.search(lower))
    if "eligibility check" in lower and is_network:
        return "Runtime 资格校验时网络中断（EOF/超时）"
    if is_network:
        return "网络或上游连接中断（EOF/超时/5xx）"
    if _RATE_LIMIT_FAILURE_RE.search(lower):
        return "上游频率限制（429）"
    if _AUTH_FAILURE_RE.search(lower):
        return "Runtime 认证或权限校验失败"
    if _RUNTIME_FAILURE_RE.search(lower):
        return "Runtime 不可用或进程异常退出"
    if _SCRIPT_FAILURE_RE.search(lower):
        return "调度脚本执行异常"
    return None


def should_suppress_run_failure(blocker, health):
    """Debounce single transient Run failures on high-frequency repeating lanes."""
    code, _, lane = blocker.partition(":")
    if code not in ("latest_run_failed", "scheduled_run_failed") or lane not in HIGH_FREQ_LANES:
        return False
    lanes = health.get("lanes")
    if not isinstance(lanes, dict):
        return False
    info = lanes.get(lane)
    if not isinstance(info, dict):
        return False
    key = "consecutive_failures" if code == "latest_run_failed" else "consecutive_scheduled_failures"
    count = info.get(key)
    return type(count) is int and 0 < count < RUN_FAILURE_ALERT_THRESHOLD


def is_transient_network_blocker(blocker, health):
    """True when the lane's latest failure is network-class (EOF/timeout/5xx), not auth/quota/runtime/script."""
    code, _, lane = blocker.partition(":")
    if code not in _TRANSIENT_NETWORK_CODES or lane not in HIGH_FREQ_LANES:
        return False
    lanes = health.get("lanes")
    info = lanes.get(lane) if isinstance(lanes, dict) else None
    error = info.get("latest_error") if isinstance(info, dict) else None
    return isinstance(error, str) and bool(_NETWORK_FAILURE_RE.search(error.lower()))


def _is_healthy_aux_unmatched_heartbeat(blocker, health):
    """True when scan/test lacks a rule-scoped heartbeat yet recent Runs are completing cleanly."""
    code, _, lane = blocker.partition(":")
    if code != "missing_or_stale_heartbeat" or lane not in ("scan", "test"):
        return False
    lanes = health.get("lanes")
    if not isinstance(lanes, dict):
        return False
    info = lanes.get(lane)
    if not isinstance(info, dict):
        return False
    if info.get("heartbeat_state") not in ("missing", "unmatched"):
        return False
    if info.get("latest_terminal_status") != "completed":
        return False
    pending = info.get("pending_or_running", 0)
    if type(pending) is not int or pending > 1:
        return False
    comp_age = info.get("latest_completed_age_seconds")
    return isinstance(comp_age, (int, float)) and 0 <= comp_age <= AUX_RECENT_COMPLETED_MAX_AGE_SECONDS


def describe_recovered_blocker(blocker):
    """Format a concise recovery item for a previously alerted blocker."""
    code, _, lane = blocker.partition(":")
    rule = TITLES.get(lane, lane) if lane else ""
    prefix = f"自动化「{rule}」" if rule and code != "scan_catalog" else "系统巡检"
    return f"{prefix}已恢复正常（原诊断代码：{blocker}）"


def describe_blocker(blocker, lane_info=None):
    """Explain observed evidence and the next check without guessing a root cause."""
    code, _, lane = blocker.partition(":")
    rule = TITLES.get(lane, lane) if lane else ""
    subject = f"自动化「{rule}」：" if rule and code != "scan_catalog" else ""
    guidance = {
        "scheduled_run_unverified": "最近一次定时触发无法匹配到有状态的 Run。请在该自动化的触发记录和 Run 历史中核对触发时间、触发来源及状态；若持续不匹配，保留触发时间和 Run ID 排查记录同步或关联问题。手动 Run 不能证明定时触发正常。",
        "schedule_overdue": "下一次定时触发时间已逾期。请检查规则的定时触发配置和最近定时 Run，确认调度服务及 Runtime 状态。",
        "schedule_unverified": "定时触发配置或时间无法核实。请检查规则是否启用、定时表达式、时区和下次触发时间。",
        "latest_run_failed": "最近一次已结束的有效 Run 失败。请打开该 Run 查看错误详情，按实际错误检查 Runtime、权限和连接。",
        "scheduled_run_failed": "最近一次定时 Run 失败、超时或被取消。请打开对应 Run 查看状态和原因，并检查 Runtime。",
        "awaiting_completed_run": "尚无已完成的 Run。请检查规则是否刚启用，以及最近 Run 是否排队、运行中或失败。",
        "missing_or_stale_heartbeat": "心跳缺失、过期或无法与该规则的已完成 Run 对应。请检查最近 Run 的结果、Runtime 和 CONTROL 心跳更新时间。",
        "stale_completed_run": "收尾期间最近完成的 Run 已超时。请检查 Testbot 最近 Run 的状态及 Runtime。",
        "provider_quota": "检测到额度相关失败且没有更新的成功 Run。请核对 Runtime 使用的账号和额度，恢复后检查保护状态。",
        "dispatch_backlog": "派单相关自动化存在超过 6 个未结束 Run。请检查排队和运行中的 Run、Runtime 容量及是否有卡住的任务。",
        "invalid_work_window": "CONTROL 的工作窗口配置无法解析。请核对原安装配置和 CONTROL 中的工作窗口记录，确认后修复。",
        "invalid_work_schedule": "CONTROL 的循环工作时间排班配置无法解析。请核对原安装配置和 CONTROL 中的工作时间排班记录，确认后修复。",
        "scan_catalog": "Scanbot 功能清单状态异常。请检查 Scanbot 最近 Run 和功能清单的发布、读取状态。",
    }
    if code == "missing_or_stale_heartbeat" and isinstance(lane_info, dict):
        explanation = _describe_heartbeat_blocker(lane_info)
    else:
        explanation = guidance.get(code, "未识别的健康检查阻塞。请查看巡检输出和对应自动化的最近 Run，保留此代码供排查。")
    extra = []
    if code in ("latest_run_failed", "scheduled_run_failed") and isinstance(lane_info, dict):
        count_key = "consecutive_failures" if code == "latest_run_failed" else "consecutive_scheduled_failures"
        count = lane_info.get(count_key)
        if type(count) is int and count >= RUN_FAILURE_ALERT_THRESHOLD:
            extra.append(f"已连续失败 {count} 次")
        category = classify_failure_reason(lane_info.get("latest_error"))
        if category:
            extra.append(f"错误归类：{category}")
    suffix = f"{'；'.join(extra)}。" if extra else ""
    return f"{subject}{explanation}{suffix}（诊断代码：{blocker}）"


def backlog_ids(home, state, plans, health, meta):
    """Accept only a locally witnessed, fully acknowledged, drained backlog pause."""
    path = home / "backlog-pause.json"
    if (not path.is_file() or path.resolve() != path or meta.get("mtw_native_operator_hold") != "protection"
            or any(k in meta for k in (WORK_WINDOW_KEY, MERGE_SLOT_KEY, "mtw_admin_transfer", "mtw_native_maintenance"))
            or any(state.get(k) for k in ("operator_hold", "pause_protection", "paused_for_update",
                                          "paused_for_update_ids", "pending_registration"))
            or state.get("activation", {}).get("status") in ("paused", "quota_blocked")
            or health["pending_or_running"] or health["blockers"]):
        return []
    record = load(path)
    if (not isinstance(record, dict) or record != json.loads(meta.get("mtw_native_protection") or "null")
            or record.get("scope") != scope_digest(state) or record.get("kind") != "backlog"
            or record.get("phase") != "paused"):
        return []
    ids = record.get("paused")
    if (not record.get("id") or not isinstance(ids, list) or not all(isinstance(x, str) and x for x in ids)
            or len(ids) != len(set(ids))):
        return []
    paused = {plan["id"] for plan in plans.values() if plan["data"]["autopilot"]["status"] == "paused"}
    if not ids or not set(ids) <= paused or plans["dev"]["id"] not in ids:
        return []
    return ids


def acknowledged(state, iid, since, now):
    """A scoped, human-authored root comment delays reminders only."""
    try:
        rows = cli("issue", "comment", "list", iid, "--roots-only")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return False
    for row in rows if isinstance(rows, list) else []:
        if (not isinstance(row, dict) or row.get("issue_id") != iid or row.get("source_task_id")
                or row.get("author_type") not in ("member", "user") or row.get("parent_id")
                or row.get("author_id") not in (state["owner"], state["tech_lead"])
                or str(row.get("content", "")).strip() != "/mtw ack"):
            continue
        try:
            created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            if created.tzinfo and since <= created.timestamp() <= now:
                return True
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def check(home, *, apply=False, recover=False, recover_work_window=False, retire_quota_receipts=False, scheduled=False):
    if not scheduled and any(os.getenv(k) for k in ("MULTICA_TASK_ID", "MULTICA_AGENT_ID", "MULTICA_RUN_ID")):
        raise ValueError("Run from the installation administrator's account outside Multica tasks")
    with installation_lock(home, "watchdog") if apply else nullcontext():
        state = native_state(home)
        health = inspect(home, apply=apply, recover_backlog=recover and apply,
                         retire_quota_receipts=retire_quota_receipts and apply,
                         recover_work_window=(recover or recover_work_window) and apply, scheduled=scheduled)
        scope = scope_digest(state)
        notifier = FeishuNotifier.from_cache_dir(home, cli_fn=cli, dry_run=not apply)
        path = home / "watchdog.json"
        if path.resolve() != path:
            raise ValueError("Redirected watchdog state")
        previous = load(path) if path.exists() else {}
        tracked = previous.get("pending", {}) if previous.get("scope") == scope else {}
        now = int(datetime.now(timezone.utc).timestamp())
        catalog_behind = "scan_catalog:behind" in health["blockers"]
        catalog_since = previous.get("catalog_behind_since") if previous.get("scope") == scope else None
        if catalog_behind:
            if type(catalog_since) is not int or not 0 < catalog_since <= now:
                catalog_since = now
        else:
            catalog_since = None
        raw_aux_hb = previous.get("aux_heartbeat_since") if previous.get("scope") == scope else None
        prev_aux_hb = raw_aux_hb if isinstance(raw_aux_hb, dict) else {}
        aux_hb_since = {}
        raw_net = previous.get("transient_network_since") if previous.get("scope") == scope else None
        prev_net = raw_net if isinstance(raw_net, dict) else {}
        net_since = {}
        raw_stalled = previous.get("active_stalled") if previous.get("scope") == scope else None
        if (isinstance(raw_stalled, dict)
                and type(raw_stalled.get("since")) is int and 0 < raw_stalled["since"] <= now
                and isinstance(raw_stalled.get("blockers"), list) and raw_stalled["blockers"]
                and all(isinstance(x, str) and x for x in raw_stalled["blockers"])):
            active_stalled = dict(since=raw_stalled["since"], blockers=list(raw_stalled["blockers"]))
        else:
            active_stalled = None
        stalled_lanes = {
            b.partition(":")[2] for b in (active_stalled["blockers"] if active_stalled else ()) if ":" in b
        }

        def _lane_net_since(lane):
            if lane in net_since:
                return net_since[lane]
            candidates = []
            direct = prev_net.get(lane)
            if type(direct) is int and 0 < direct <= now:
                candidates.append(direct)
            # Backwards compatibility with older blocker-keyed watchdog.json entries.
            for k, v in prev_net.items():
                if isinstance(k, str) and k.endswith(f":{lane}") and type(v) is int and 0 < v <= now:
                    candidates.append(v)
            since = min(candidates) if candidates else now
            net_since[lane] = since
            return since

        alert_blockers = []
        suppressed_blockers = []
        for blocker in health["blockers"]:
            lane = blocker.partition(":")[2]
            if blocker == "scan_catalog:behind" and now - catalog_since < CATALOG_LAG_GRACE_SECONDS:
                suppressed_blockers.append(blocker)
            elif should_suppress_run_failure(blocker, health):
                if is_transient_network_blocker(blocker, health) and lane not in stalled_lanes:
                    _lane_net_since(lane)
                suppressed_blockers.append(blocker)
            elif is_transient_network_blocker(blocker, health) and lane not in stalled_lanes:
                since = _lane_net_since(lane)
                if now - since < TRANSIENT_NETWORK_GRACE_SECONDS:
                    suppressed_blockers.append(blocker)
                else:
                    alert_blockers.append(blocker)
            elif _is_healthy_aux_unmatched_heartbeat(blocker, health):
                since = prev_aux_hb.get(blocker)
                if type(since) is not int or not 0 < since <= now:
                    since = now
                aux_hb_since[blocker] = since
                if now - since < AUX_HEARTBEAT_GRACE_SECONDS:
                    suppressed_blockers.append(blocker)
                else:
                    alert_blockers.append(blocker)
            else:
                alert_blockers.append(blocker)
        result = dict(status=health["status"], hold=health.get("operator_hold"),
                      resumed=health.get("resumed_here", []), notices={}, pending=0, acknowledged=0)
        if health.get("work_window_resumed"):
            result["work_window_resumed"] = health["work_window_resumed"]
        if "quota_receipt_retired" in health:
            result["quota_receipt_retired"] = health["quota_receipt_retired"]
        if health.get("waiting_after_resume"):
            result["waiting_after_resume"] = health["waiting_after_resume"]
        if suppressed_blockers:
            result["suppressed_blockers"] = suppressed_blockers[:20]

        def send_status(reason, *, issue=None, details=None, recovered=False, key=None, route="admin", hint=None):
            key = key or f"watch:{scope}:{reason}"
            response = notifier.notify(
                event_type="recovered" if recovered else "system_block",
                repository=state["repository"], branch=state["branch"], reason=reason,
                target_user_ids=[state["owner"], state["tech_lead"]], route=route, action_hint=hint,
                details=details, issue=issue, dedupe_key=key) if notifier else {"status": "unconfigured"}
            status = response["status"]
            result["notices"][status] = result["notices"].get(status, 0) + 1
            return status

        def send(reason, *, issue=None, details=None, recovered=False, key=None, route="admin", hint=None):
            return send_status(reason, issue=issue, details=details, recovered=recovered,
                               key=key, route=route, hint=hint) != "failed"

        quota = sorted(b.split(":", 1)[1] for b in health["blockers"] if b.startswith("provider_quota:"))
        result["blockers"] = health["blockers"][:20]
        if quota and health.get("operator_hold") in (None, "protection"):
            # An older heartbeat warning must never suppress a new provider outage.
            # Avoid raw failure text, which may include credentials or account details.
            send("provider_quota", route="quota",
                 details=["受影响的自动化：" + "、".join(quota), "已复查调度历史。未发现受影响规则后续成功的 Run。"],
                 hint="请安装管理员核对 Multica Runtime 实际使用的 Codex 账号和可用额度。待额度恢复后核实保护状态，按原工作窗口恢复派单并检查新心跳。请勿重跑旧票。")
            active_stalled = None
        elif health.get("operator_hold") == "protection":
            send("protection_paused", key=f"system_block:{scope}:{state['control_issue']}:protection_paused")
            active_stalled = None
        elif result["resumed"]:
            send("protection_recovered", recovered=True)
            active_stalled = None
        elif not health.get("operator_hold") and alert_blockers:
            fingerprint = ",".join(sorted(set(alert_blockers)))
            lanes_map = health.get("lanes") if isinstance(health.get("lanes"), dict) else {}
            details = [describe_blocker(b, lanes_map.get(b.partition(":")[2])) for b in alert_blockers[:10]]
            if len(alert_blockers) > 10:
                details.append(f"另有 {len(alert_blockers) - 10} 项阻塞，请查看管理员巡检输出。")
            alert_reason = "auxiliary_stalled" if alert_blockers and all(_is_auxiliary_blocker(b) for b in alert_blockers) else "dispatch_stalled"
            status = send_status(alert_reason, details=details,
                                 key=f"watch:{scope}:dispatch_stalled:{fingerprint}")
            if status in ("sent", "skipped_dedupe") or active_stalled is not None:
                since = active_stalled["since"] if active_stalled else now
                seen = set(active_stalled["blockers"]) if active_stalled else set()
                active_stalled = dict(since=since, blockers=sorted(seen | set(alert_blockers))[:20])
        elif not health.get("operator_hold") and not alert_blockers and active_stalled:
            still_failing = any(
                b in active_stalled["blockers"] or (":" in b and b.partition(":")[2] in stalled_lanes)
                for b in suppressed_blockers
            )
            if not still_failing:
                recovered_details = [describe_recovered_blocker(b) for b in active_stalled["blockers"][:10]]
                if len(active_stalled["blockers"]) > 10:
                    recovered_details.append(f"另有 {len(active_stalled['blockers']) - 10} 项阻塞已解除。")
                if send("dispatch_recovered", recovered=True, details=recovered_details,
                        key=f"watch:{scope}:dispatch_recovered:{active_stalled['since']}"):
                    active_stalled = None

        rows = inventory(state["project"], cli)
        current = {}
        for iid, row in rows.items():
            meta = row.get("metadata") or {}
            if meta.get("mtw_native_scope") != scope or iid == state["control_issue"]:
                continue
            prior = tracked.get(iid)
            if closed(row) or not any(l["name"] == "mtw:need-human" for l in row.get("labels") or []):
                if prior and not send("intervention_recovered", issue=row, recovered=True,
                                      key=f"resolved:{scope}:{iid}:{prior['since']}"):
                    current[iid] = prior
                continue
            if not prior or prior["ticket"] != meta.get("mtw_ticket"):
                from dispatch_recovery import parse_json_str
                notice = parse_json_str(meta.get("mtw_pending_human_notice"))
                start = notice.get("at") if isinstance(notice, dict) and notice.get("ticket") == meta.get("mtw_ticket") else None
                prior = dict(ticket=meta.get("mtw_ticket"), since=start if type(start) is int and 0 < start <= now else now)
            current[iid] = prior
            elapsed = now - prior["since"]
            if elapsed >= 21600 and not prior.get("ack") and acknowledged(state, iid, prior["since"], now):
                prior["ack"] = True
            if prior.get("ack"):
                result["acknowledged"] += 1
            deadline = 86400 if prior.get("ack") else 21600
            if elapsed >= deadline or (meta.get("mtw_pending_human_notice") and health.get("operator_hold")):
                send("intervention_pending", issue=row, key=f"pending:{scope}:{iid}:{prior['since']}",
                     details=[f"已观察到人工介入 {elapsed // 60} 分钟，请核实原单最近 Run 和阻塞评论。"])
        if apply:
            save(path, dict(scope=scope, pending=current, observed_at=now,
                            catalog_behind_since=catalog_since, aux_heartbeat_since=aux_hb_since,
                            transient_network_since=net_since,
                            active_stalled=active_stalled))
        result["pending"] = len(current)
        if scheduled:
            result.update(run=health["watchdog_run"], observed_at=now, scope=scope,
                          task=health["watchdog_task"], lanes=len(health["lanes"]),
                          release=Path(__file__).resolve().parents[1].name)
            result["catalog"] = health.get("catalog") or (health.get("lanes") or {}).get("scan", {}).get("catalog")
            save(home / "watchdog-run.json", result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="Enable notifications and local tracking")
    parser.add_argument("--recover-backlog", action="store_true")
    parser.add_argument("--recover-work-window", action="store_true",
                        help="Resume schedule-paused rules when the recurring work window opens")
    parser.add_argument("--retire-quota-receipts", action="store_true",
                        help="Remove verified stale quota receipts without enabling any rules")
    parser.add_argument("--watch", action="store_true", help="Repeat every five minutes in this process")
    args = parser.parse_args()
    if args.recover_backlog and not args.apply:
        parser.error("--recover-backlog requires --apply")
    if args.recover_work_window and not args.apply:
        parser.error("--recover-work-window requires --apply")
    if args.retire_quota_receipts and not args.apply:
        parser.error("--retire-quota-receipts requires --apply")
    while True:
        try:
            report = check(args.state_dir.expanduser().resolve(), apply=args.apply, recover=args.recover_backlog,
                           recover_work_window=args.recover_work_window,
                           retire_quota_receipts=args.retire_quota_receipts)
        except Exception as exc:
            report = {"status": "failed", "error": type(exc).__name__}
            if isinstance(exc, (ValueError, RuntimeError, OSError)) and str(exc):
                report["detail"] = str(exc)[:240]
        print(json.dumps(report), flush=True)
        if not args.watch:
            return int(report["status"] == "failed")
        time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())
