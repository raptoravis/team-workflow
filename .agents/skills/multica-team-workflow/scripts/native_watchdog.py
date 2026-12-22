"""Independent administrator health checks. No worker dispatch or Git writes."""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
import subprocess
from pathlib import Path
import time

from feishu_notify import FeishuNotifier
from installation_lock import installation_lock
from multica_api import cli, load
from native import native_state
from native_contract import MERGE_SLOT_KEY, WORK_WINDOW_KEY, scope_digest
from native_health import inspect
from native_autopilots import TITLES
from queue_drain import inventory, closed
from resources import save

CATALOG_LAG_GRACE_SECONDS = 2 * 60 * 60


def describe_blocker(blocker):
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
    explanation = guidance.get(code, "未识别的健康检查阻塞。请查看巡检输出和对应自动化的最近 Run，保留此代码供排查。")
    return f"{subject}{explanation}（诊断代码：{blocker}）"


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


def check(home, *, apply=False, recover=False, retire_quota_receipts=False, scheduled=False):
    if not scheduled and any(os.getenv(k) for k in ("MULTICA_TASK_ID", "MULTICA_AGENT_ID", "MULTICA_RUN_ID")):
        raise ValueError("Run from the installation administrator's account outside Multica tasks")
    with installation_lock(home, "watchdog") if apply else nullcontext():
        state = native_state(home)
        health = inspect(home, apply=apply, recover_backlog=recover and apply,
                         retire_quota_receipts=retire_quota_receipts and apply,
                         recover_work_window=recover and apply, scheduled=scheduled)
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
        alert_blockers = [b for b in health["blockers"] if b != "scan_catalog:behind"
                          or now - catalog_since >= CATALOG_LAG_GRACE_SECONDS]
        result = dict(status=health["status"], hold=health.get("operator_hold"),
                      resumed=health.get("resumed_here", []), notices={}, pending=0, acknowledged=0)
        if health.get("work_window_resumed"):
            result["work_window_resumed"] = health["work_window_resumed"]
        if "quota_receipt_retired" in health:
            result["quota_receipt_retired"] = health["quota_receipt_retired"]
        if health.get("waiting_after_resume"):
            result["waiting_after_resume"] = health["waiting_after_resume"]

        def send(reason, *, issue=None, details=None, recovered=False, key=None, route="admin", hint=None):
            key = key or f"watch:{scope}:{reason}"
            response = notifier.notify(
                event_type="recovered" if recovered else "system_block",
                repository=state["repository"], branch=state["branch"], reason=reason,
                target_user_ids=[state["owner"], state["tech_lead"]], route=route, action_hint=hint,
                details=details, issue=issue, dedupe_key=key) if notifier else {"status": "unconfigured"}
            status = response["status"]
            result["notices"][status] = result["notices"].get(status, 0) + 1
            return status in ("sent", "skipped_dedupe")

        quota = sorted(b.split(":", 1)[1] for b in health["blockers"] if b.startswith("provider_quota:"))
        result["blockers"] = health["blockers"][:20]
        if quota and health.get("operator_hold") in (None, "protection"):
            # An older heartbeat warning must never suppress a new provider outage.
            # Avoid raw failure text, which may include credentials or account details.
            send("provider_quota", route="quota",
                 details=["受影响的自动化：" + "、".join(quota), "已复查调度历史。未发现受影响规则后续成功的 Run。"],
                 hint="请安装管理员核对 Multica Runtime 实际使用的 Codex 账号和可用额度。待额度恢复后核实保护状态，按原工作窗口恢复派单并检查新心跳。请勿重跑旧票。")
        elif health.get("operator_hold") == "protection":
            send("protection_paused", key=f"system_block:{scope}:{state['control_issue']}:protection_paused")
        elif result["resumed"]:
            send("protection_recovered", recovered=True)
        elif not health.get("operator_hold") and alert_blockers:
            fingerprint = ",".join(sorted(set(alert_blockers)))
            details = [describe_blocker(b) for b in alert_blockers[:10]]
            if len(alert_blockers) > 10:
                details.append(f"另有 {len(alert_blockers) - 10} 项阻塞，请查看管理员巡检输出。")
            send("dispatch_stalled", details=details,
                 key=f"watch:{scope}:dispatch_stalled:{fingerprint}")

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
                            catalog_behind_since=catalog_since))
        result["pending"] = len(current)
        if scheduled:
            result.update(run=health["watchdog_run"], observed_at=now, scope=scope,
                          task=health["watchdog_task"], lanes=len(health["lanes"]),
                          release=Path(__file__).resolve().parents[1].name)
            result["catalog"] = health["lanes"].get("scan", {}).get("catalog")
            save(home / "watchdog-run.json", result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--apply", action="store_true", help="Enable notifications and local tracking")
    parser.add_argument("--recover-backlog", action="store_true")
    parser.add_argument("--retire-quota-receipts", action="store_true",
                        help="Remove verified stale quota receipts without enabling any rules")
    parser.add_argument("--watch", action="store_true", help="Repeat every five minutes in this process")
    args = parser.parse_args()
    if args.recover_backlog and not args.apply:
        parser.error("--recover-backlog requires --apply")
    if args.retire_quota_receipts and not args.apply:
        parser.error("--retire-quota-receipts requires --apply")
    while True:
        try:
            report = check(args.state_dir.expanduser().resolve(), apply=args.apply, recover=args.recover_backlog,
                           retire_quota_receipts=args.retire_quota_receipts)
        except Exception as exc:
            report = {"status": "failed", "error": type(exc).__name__}
        print(json.dumps(report), flush=True)
        if not args.watch:
            return int(report["status"] == "failed")
        time.sleep(300)


if __name__ == "__main__":
    raise SystemExit(main())
