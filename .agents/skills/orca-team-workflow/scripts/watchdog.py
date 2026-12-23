"""Zero-token Watchdog script: auto-resumes work-window-paused automations, diagnoses stalls, and routes core vs auxiliary alerts."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import (
    format_utc,
    is_quota_or_rate_limit_error,
    is_transient_network_error,
    parse_utc,
    sanitize_exception,
    validate_timezone,
    work_schedule_state,
)
from feishu_notify import SHANGHAI_TZ, send_notification
from github_api import GitHubClient
from health import check_health
from orca_cli import OrcaClient
from state_store import load_config, load_runtime_state, save_runtime_state, state_lock
from work_window import load_work_window, resume_managed_automations, save_work_window

_LANE_LABELS = {
    "dispatch": "Dispatch 调度",
    "qa": "QA 探索派发",
    "scan": "Scanbot 功能扫描",
    "test": "Testbot 自动化测试",
    "watchdog": "Watchdog 健康巡检",
    "general_patrol": "General 项目巡检",
    "general_daily": "General 项目日报",
    "general_weekly": "General 项目周报",
    "general_quality": "General 质量审计",
}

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

_AUTH_FAILURE_RE = re.compile(
    r"\b(?:401|403|unauthorized|forbidden)\b|invalid[_\s-]*api[_\s-]*key|authentication failed",
    re.IGNORECASE,
)
_TIMEOUT_FAILURE_RE = re.compile(r"\btimed?\s*out\b|deadline exceeded|timeout", re.IGNORECASE)


_SAFE_BLOCKER_CODE_RE = re.compile(r"^[a-z0-9_]{1,60}$")
_SAFE_BLOCKER_TARGET_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


def _blocker_key(blocker: Any) -> str:
    """Reduce a blocker to its stable `code[:lane]` key, dropping any volatile / sensitive trailing text."""
    code, sep, target = str(blocker or "").partition(":")
    code = code.strip()
    if not _SAFE_BLOCKER_CODE_RE.match(code):
        code = "unknown_blocker"
    target = target.strip()
    return f"{code}:{target}" if sep and _SAFE_BLOCKER_TARGET_RE.match(target) else code


def _is_auxiliary_blocker(blocker: str) -> bool:
    _, _, lane = blocker.partition(":")
    return lane in ("test", "scan") or lane.startswith("general_")


def _format_duration(seconds: float | int) -> str:
    total = max(int(seconds), 0)
    if total < 60:
        return f"{total} 秒"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rem = divmod(minutes, 60)
    return f"{hours} 小时 {rem} 分钟" if rem else f"{hours} 小时"


def _display_timezone(home: Path, schedule: Any = None, config: dict[str, Any] | None = None) -> Any:
    """Installation's configured timezone (work schedule, then config), falling back to Asia/Shanghai."""
    candidates: list[Any] = []
    if isinstance(schedule, dict):
        candidates.append(schedule.get("timezone"))
    if isinstance(config, dict):
        candidates.extend([config.get("tz_name"), config.get("timezone")])
    for name in candidates:
        if isinstance(name, str) and name.strip():
            try:
                return validate_timezone(name.strip())
            except ValueError:
                continue
    return SHANGHAI_TZ


def _format_local_time(iso_str: Any, tz: Any = None) -> str | None:
    if not isinstance(iso_str, str) or not iso_str.strip():
        return None
    try:
        dt = parse_utc(iso_str)
        return dt.astimezone(tz or SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M %Z")
    except (ValueError, TypeError, OverflowError):
        return None


def _short_run_id(run_id: Any) -> str:
    if not isinstance(run_id, str) or not run_id.strip():
        return ""
    return run_id.strip()[:8]


def classify_failure_reason(reason: Any) -> str | None:
    if not isinstance(reason, str) or not reason.strip():
        return None
    if is_quota_or_rate_limit_error(reason):
        return "配额/限流"
    if _TIMEOUT_FAILURE_RE.search(reason):
        return "超时"
    if is_transient_network_error(reason):
        return "网络/连接异常"
    if _AUTH_FAILURE_RE.search(reason):
        return "鉴权/权限失败"
    return "执行错误"


def _describe_heartbeat_blocker(lane_info: dict[str, Any], tz: Any = None) -> str:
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
        lead = "状态存储尚无心跳记录（心跳缺失）。"
    elif hb_state == "invalid":
        lead = "状态存储中的心跳时间格式无效。"
    elif hb_state == "future":
        lead = "状态存储中的心跳时间晚于当前巡检时间（疑似时钟偏移）。"
    elif hb_state == "unmatched":
        lead = "状态存储中的心跳无法与当前规则的已完成 Run 对应（可能为历史规则遗留）。"
    elif hb_state == "stale" and isinstance(age, (int, float)):
        hb_local = _format_local_time(hb, tz)
        parts = []
        if hb_local:
            parts.append(f"上次心跳 {hb_local}")
        parts.append(f"已滞后 {_format_duration(age)}")
        if threshold_text:
            parts.append(f"阈值 {threshold_text}")
        lead = f"心跳已过期（{'，'.join(parts)}）。"
    else:
        return "心跳缺失、过期或无法与该规则的已完成 Run 对应。请检查最近 Run 的结果、Orca 运行态和本地状态心跳更新时间。"

    pending = lane_info.get("pending_or_running")
    latest_status = lane_info.get("latest_status")
    latest_short = _short_run_id(lane_info.get("latest_run_id"))
    run_ref = f"（Run `{latest_short}`）" if latest_short else ""
    comp_at = lane_info.get("latest_completed_at")
    comp_local = _format_local_time(comp_at, tz)
    comp_age = lane_info.get("latest_completed_age_seconds")
    comp_short = _short_run_id(lane_info.get("latest_completed_run_id") or lane_info.get("latest_run_id"))
    comp_ref = f"Run `{comp_short}`" if comp_short else "最近 Run"

    if isinstance(pending, int) and pending > 0:
        status_note = f"（状态：{latest_status}）" if latest_status else ""
        body = f"当前有 {pending} 个未结束 Run{run_ref}{status_note}，请检查该 Run 是否卡住或 Orca 运行态排队拥堵。"
    elif latest_status == "failed":
        cat = classify_failure_reason(lane_info.get("latest_error"))
        cat_note = f"（错误归类：{cat}）" if cat else ""
        body = f"最近 Run{run_ref} 执行失败{cat_note}，请打开该 Run 查看错误详情并检查 Orca 运行态。"
    elif (
        comp_local is not None
        and isinstance(comp_age, (int, float))
        and isinstance(stale_after, (int, float))
        and 0 <= comp_age <= stale_after
    ):
        hint = lane_info.get("latest_completed_hint")
        guidance = _COMPLETED_NO_HEARTBEAT_GUIDANCE.get(hint) if isinstance(hint, str) else None
        if guidance:
            body = f"调度与运行态正常，{comp_ref} 已于 {comp_local} 完成，未写心跳原因：{guidance}。"
            rb = lane_info.get("recent_blocker_hint")
            if isinstance(rb, dict) and rb.get("hint") in _RECENT_BLOCKER_LABELS:
                rb_short = _short_run_id(rb.get("run_id"))
                rb_ref = f"Run `{rb_short}`" if rb_short else "近期 Run"
                body += f"另：{rb_ref} 曾因{_RECENT_BLOCKER_LABELS[rb['hint']]}未通过，建议一并查看并处理。"
        else:
            body = f"调度与运行态正常，{comp_ref} 已于 {comp_local} 完成但未更新心跳；请打开该 Run 输出确认未写心跳原因（如等待前置条件、校验未通过或未执行心跳写入）。"
    elif comp_local is not None:
        thresh_note = f"（已超过阈值 {threshold_text}）" if threshold_text else "（已超过阈值）"
        body = f"最近已完成 {comp_ref} 停留在 {comp_local}{thresh_note}，请检查定时触发记录、最近 Run 及 Orca 运行态。"
    else:
        body = "尚无已完成的 Run，请检查定时触发记录及 Orca 运行态（必要时用 `general_control.py --recover dispatch` 补触发）。"

    return lead + body


def describe_blocker(blocker: str, lane_info: dict[str, Any] | None = None, tz: Any = None) -> str:
    blocker = _blocker_key(blocker)
    code, _, target = blocker.partition(":")
    lane_label = _LANE_LABELS.get(target, target) if target else ""
    guidance = {
        "orca_unreachable": "Orca 运行态不可达，请检查本机 Orca 服务状态与 `orca status`。",
        "github_auth_failed": "GitHub CLI 鉴权失败，请在本机终端核查 `gh auth status`。",
        "automations_list_failed": "读取 Orca Automations 列表失败，请检查 Orca 运行态。",
        "missing_automation": "受管 Orca Automation 缺失，请核对安装状态，必要时用 `wizard.py --reuse --force` 补齐。",
        "latest_run_failed": "该自动化最近连续执行失败，请查看最近 Run 日志并检查模型配额与运行环境。",
    }
    if code == "missing_or_stale_heartbeat" and isinstance(lane_info, dict):
        explanation = _describe_heartbeat_blocker(lane_info, tz)
    else:
        explanation = guidance.get(code, "未识别的健康检查阻塞。请查看 `health.py` 输出和对应自动化的最近 Run，保留此代码供排查。")
    extra: list[str] = []
    if code == "latest_run_failed" and isinstance(lane_info, dict):
        count = lane_info.get("consecutive_failures")
        if isinstance(count, int) and count > 0:
            extra.append(f"连续失败 {count} 次")
        cat = classify_failure_reason(lane_info.get("latest_error"))
        if cat:
            extra.append(f"错误归类：{cat}")
    prefix = f"`{blocker}`" + (f"（{lane_label}）" if lane_label and lane_label != target else "")
    suffix = f"（{'；'.join(extra)}）" if extra else ""
    return f"- {prefix}：{explanation}{suffix}"


def _blocker_fingerprint(blockers: list[str]) -> str:
    """Hash only stable `code[:lane]` keys so volatile exception text never changes the dedupe fingerprint."""
    keys = sorted({_blocker_key(b) for b in blockers})
    return hashlib.sha256("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def run_watchdog(
    home: Path,
    *,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
    stale_seconds: int = 2400,
) -> dict[str, Any]:
    """Run one Watchdog pass.

    Return contract: `ok` is True iff health reported no blockers (unchanged). Notification delivery problems never
    abort the pass or change `ok`; they are reported (sanitized) in `notification_error`.
    """
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    orca = orca or OrcaClient(cwd=config["repo_dir"])
    doc = load_work_window(home)
    schedule = doc.get("schedule")
    window = doc.get("window")
    sched_state = work_schedule_state(schedule, now=now_utc)
    display_tz = _display_timezone(home, schedule, config)
    actions: list[str] = []
    notification_errors: list[str] = []

    def _notify(**kwargs: Any) -> dict[str, Any]:
        # Always called outside state_lock: a slow / failing Feishu transport must never block or abort state writes.
        try:
            return send_notification(home, orca=orca, **kwargs)
        except Exception as exc:  # noqa: BLE001 - transport errors are reported, not raised
            err = sanitize_exception(exc)
            notification_errors.append(err)
            return {"sent": False, "error": err}

    # 1. Auto-resume if paused by work window (NOT explicit operator --pause-now) and now back inside work schedule.
    if (
        isinstance(window, dict)
        and window.get("state") == "paused"
        and window.get("mode") != "pause_now"
        and sched_state["enabled"]
        and sched_state["in_window"]
    ):
        # resume_managed_automations persists `resumed_at` so health ignores the (inevitably stale) heartbeats
        # until one full stale window has elapsed after the resume.
        resumed = resume_managed_automations(home, orca, resume_all=False, now=now_utc)
        doc["window"] = None
        save_work_window(home, doc)
        actions.append(f"auto_resumed:{','.join(resumed['resumed'])}")
        _notify(
            event="work_window",
            title="☀️ [OTW] 工作时间窗口已开启，托管自动化已自动恢复",
            color="green",
            lines=[
                f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
                f"**已恢复轨道**：{', '.join(resumed['resumed']) if resumed['resumed'] else '无'}",
                f"**保持手动暂停**：{', '.join(resumed['still_paused_manual']) if resumed['still_paused_manual'] else '无'}",
                f"**本时段截止**：{sched_state.get('current_end_utc') or '未设定'}",
            ],
            dedupe_key=f"ww:auto_resume:{format_utc(now_utc)[:10]}",
        )

    # 2. Run structured health inspection when pipeline is active (skip stall checks while intentionally paused).
    cur_window = load_work_window(home).get("window")
    is_paused = isinstance(cur_window, dict) and cur_window.get("state") == "paused"
    alert_blockers: list[str] = []
    lanes_map: dict[str, Any] = {}
    if not is_paused:
        health = check_health(
            home,
            orca=orca,
            gh=gh,
            now=now_utc,
            stale_heartbeat_seconds=stale_seconds,
            check_rules=True,
            check_github=(gh is not None),
        )
        # Only stable `code[:lane]` keys are kept: no exception text / paths reach alerts, state or fingerprints.
        alert_blockers = list(dict.fromkeys(_blocker_key(b) for b in (health.get("blockers") or [])))
        lanes_map = health.get("lanes") or {}
    alert_reason: str | None = None
    details: list[str] = []
    pending_notification: dict[str, Any] | None = None
    recovering_since: str | None = None

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        active_stalled = live.get("watchdog_stalled") if isinstance(live.get("watchdog_stalled"), dict) else None
        if alert_blockers:
            alert_reason = "auxiliary_stalled" if all(_is_auxiliary_blocker(b) for b in alert_blockers) else "dispatch_stalled"
            details = [describe_blocker(b, lanes_map.get(b.partition(":")[2]), display_tz) for b in alert_blockers[:10]]
            if len(alert_blockers) > 10:
                details.append(f"- 另有 {len(alert_blockers) - 10} 项阻塞，请查看 `health.py` 巡检输出。")
            fingerprint = _blocker_fingerprint(alert_blockers)
            actions.append(f"{alert_reason}:{len(alert_blockers)}")
            pending_notification = {
                "event": "system_block",
                "reason": alert_reason,
                "lines": [
                    f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
                    *details,
                ],
                "dedupe_key": f"watchdog:{config['scope']}:{alert_reason}:{fingerprint}",
            }
            since = active_stalled.get("since") if active_stalled else format_utc(now_utc)
            live["watchdog_stalled"] = {
                "since": since,
                "reason": alert_reason,
                "blockers": alert_blockers,
                "fingerprint": fingerprint,
            }
        elif not is_paused and active_stalled is not None:
            since = str(active_stalled.get("since") or format_utc(now_utc))
            recovering_since = since
            prev_blockers = [_blocker_key(b) for b in (active_stalled.get("blockers") or [])]
            actions.append("dispatch_recovered")
            pending_notification = {
                "event": "recovered",
                "reason": "dispatch_recovered",
                "lines": [
                    f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
                    f"**已恢复项**：{', '.join(prev_blockers[:10]) if prev_blockers else '全部巡检异常'}",
                ],
                "dedupe_key": f"watchdog:{config['scope']}:recovered:{since}",
            }

        live.setdefault("heartbeats", {})["watchdog"] = format_utc(now_utc)
        save_runtime_state(home, live)

    # State (watchdog_stalled + heartbeat) is already persisted; a notification failure can no longer lose it, and a
    # failed send (including a failed recovery notice) is not recorded in the dedupe store so it retries next pass.
    notification = _notify(**pending_notification) if pending_notification is not None else None
    if recovering_since is not None and not notification_errors:
        with state_lock(home):
            live = load_runtime_state(home, config["scope"])
            cur_stalled = live.get("watchdog_stalled")
            if isinstance(cur_stalled, dict) and str(cur_stalled.get("since") or "") == recovering_since:
                live.pop("watchdog_stalled", None)
                save_runtime_state(home, live)

    return {
        "ok": not alert_blockers,
        "checked_at": format_utc(now_utc),
        "schedule": sched_state,
        "actions": actions,
        "alert_reason": alert_reason,
        "blockers": alert_blockers,
        "details": details,
        "notification": notification,
        "notification_error": notification_errors[0] if notification_errors else None,
    }


def _build_github_client(home: Path) -> GitHubClient | None:
    """Best-effort GitHub client so health can probe `gh auth status`; None when the installation config is unusable."""
    try:
        config = load_config(home)
        return GitHubClient(config["repository"], cwd=config["repo_dir"])
    except Exception:  # noqa: BLE001 - run_watchdog reports the real config problem itself
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW zero-token Watchdog for schedule auto-resume and stall alerts.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument(
        "--precheck",
        action="store_true",
        help="Run watchdog duties in precheck mode: exit 1 (skip LLM turn) unless a core dispatch stall needs agent diagnosis",
    )
    args = parser.parse_args(argv)
    home = Path(args.state_dir).expanduser().resolve()
    res = run_watchdog(home, gh=_build_github_client(home))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.precheck:
        needs_agent = res.get("alert_reason") == "dispatch_stalled"
        return 0 if needs_agent else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
