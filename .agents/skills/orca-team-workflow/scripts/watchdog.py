"""Zero-token Watchdog script: auto-resumes work-window-paused automations on next workday and alerts on stalls."""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import format_utc, parse_utc, work_schedule_state
from feishu_notify import send_notification
from orca_cli import OrcaClient
from state_store import load_config, load_runtime_state, save_runtime_state, state_lock
from work_window import load_work_window, resume_managed_automations, save_work_window


def run_watchdog(
    home: Path,
    *,
    orca: OrcaClient | None = None,
    now: datetime | None = None,
    stale_seconds: int = 2400,
) -> dict[str, Any]:
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    config = load_config(home)
    orca = orca or OrcaClient(cwd=config["repo_dir"])
    doc = load_work_window(home)
    schedule = doc.get("schedule")
    window = doc.get("window")
    sched_state = work_schedule_state(schedule, now=now_utc)
    actions: list[str] = []

    # 1. Auto-resume if paused by work window (NOT explicit operator --pause-now) and now back inside work schedule.
    if (
        isinstance(window, dict)
        and window.get("state") == "paused"
        and window.get("mode") != "pause_now"
        and sched_state["enabled"]
        and sched_state["in_window"]
    ):
        resumed = resume_managed_automations(home, orca, resume_all=False)
        doc["window"] = None
        save_work_window(home, doc)
        actions.append(f"auto_resumed:{','.join(resumed['resumed'])}")
        send_notification(
            home,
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
            orca=orca,
        )

    # 2. Check dispatch heartbeat staleness when active.
    state = load_runtime_state(home, config["scope"])
    cur_window = load_work_window(home).get("window")
    is_paused = isinstance(cur_window, dict) and cur_window.get("state") == "paused"
    hb = (state.get("heartbeats") or {}).get("dispatch")
    if hb and not is_paused:
        try:
            age = (now_utc - parse_utc(hb)).total_seconds()
            if age > stale_seconds:
                actions.append(f"dispatch_stalled:{int(age)}s")
                send_notification(
                    home,
                    event="system_block",
                    lines=[
                        f"**仓库**：`{config['repository']}` (`{config['branch']}`)",
                        f"**异常**：Dispatch 心跳已超过 {int(age)} 秒未更新（上次：`{hb}`）",
                        "**建议**：检查 Orca 运行态与 `health.py` 输出，必要时用 `general_control.py --recover dispatch` 补触发。",
                    ],
                    dedupe_key=f"watchdog:stalled:{format_utc(now_utc)[:13]}",
                    orca=orca,
                )
        except ValueError:
            pass

    with state_lock(home):
        live = load_runtime_state(home, config["scope"])
        live.setdefault("heartbeats", {})["watchdog"] = format_utc(now_utc)
        save_runtime_state(home, live)

    return {
        "ok": True,
        "checked_at": format_utc(now_utc),
        "schedule": sched_state,
        "actions": actions,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OTW zero-token Watchdog for schedule auto-resume and stall alerts.")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument(
        "--precheck",
        action="store_true",
        help="Run watchdog duties in precheck mode: exit 1 (skip LLM turn) unless a stall anomaly needs agent diagnosis",
    )
    args = parser.parse_args(argv)
    res = run_watchdog(Path(args.state_dir).expanduser().resolve())
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if args.precheck:
        needs_agent = any(a.startswith("dispatch_stalled:") for a in (res.get("actions") or ()))
        return 0 if needs_agent else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
