"""Project-scoped read models for Generalbot. No ticket or workflow writes."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from feishu_notify import _reason_hint
import general_delivery as delivery
import general_followup as followup
import general_quality as quality
import general_metrics
import run_metrics
import run_activity
from general_project import project_report
from installation_lock import installation_lock
from multica_api import QA_TITLE_PREFIX, check_scope, cli, hydrate_descriptions, hydrate_instructions, load, parallel_reads
from native_autopilots import (GENERAL_RULES, execution_history, general_rule_assignee, general_rule_matches,
                               rule_specs, schedule_overdue, scheduled_status, validate_schedule)
from native_contract import CONTROL_LABEL, matches_control, parse_candidate, scope_digest
from setup_workflow import matches_scope
from workflow_admin import project_issues as _project_issues

CST = timezone(timedelta(hours=8))
FIELDS = ("id,identifier,project_id,workspace_id,title,status,status_category,priority,labels,metadata,"
          "assignee_id,assignee_type,creator_id,creator_type,requester_id,revision,duplicate_of,"
          "created_at,updated_at,last_activity_at,due_date,blocked_count")
PAGE = 30
GENERAL_FEISHU_CONFIG = "general-feishu-notify.json"
PATROL_INTERVENTION_STAGES = {
    "waiting_human": "待人工",
    "awaiting_run": "待重启",
    "resumed": "已恢复执行",
    "run_completed": "Run 完成待结单",
    "run_failed": "恢复后异常",
    "done": "已完成",
    "closed": "已关闭",
}


def patrol_card(result):
    """Build structured sections with bold headings and indented items for Feishu patrol cards."""
    sections = []
    checks = result.get("health") or {}
    nodes = checks.get("nodes") or {}
    rules = checks.get("rules") or {}
    faults = list(checks.get("faults") or [])
    awaiting = list(checks.get("awaiting_schedule") or [])

    if checks.get("rules_delegated_to") == "watchdog":
        node_title = "节点巡检"
        node_overview = f"当前巡检 {len(nodes)} 个节点（规则与心跳由 Watchdog 巡检），节点异常 {len(faults)} 项"
    else:
        node_title = "节点与规则巡检"
        node_overview = f"当前巡检 {len(nodes)} 个节点、{len(rules)} 条规则，异常 {len(faults)} 项"
    fault_children = list(faults[:8])
    if len(faults) > 8:
        fault_children.append(f"另有 {len(faults) - 8} 项异常，请查看完整巡检输出")
    node_items = [dict(text=node_overview, children=fault_children)]
    if awaiting:
        node_items.append(dict(text="已排期，尚无定时执行记录：" + "、".join(awaiting), children=[]))
    sections.append(dict(title=node_title, items=node_items))

    risks = result.get("risks") or {}
    risk_items = []
    zero_risks = []
    for reason, raw_keys in risks.items():
        keys = sorted(raw_keys)
        if keys:
            listed = "、".join(keys[:8]) + (" 等" if len(keys) > 8 else "")
            children = (
                ["请先核对原单交接记录与最近 Run，确认缺口后由负责人处理"]
                if reason == "人工介入" else []
            )
            risk_items.append(dict(text=f"{reason}：{len(keys)} 项（{listed}）", children=children))
        else:
            zero_risks.append(f"{reason}：0 项")
    if zero_risks:
        risk_items.append(dict(text=" ｜ ".join(zero_risks), children=[]))
    if risk_items:
        sections.append(dict(title="工单风险", items=risk_items))

    diag = result.get("diagnostics")
    if isinstance(diag, dict):
        alerts = list(diag.get("alerts") or [])
        unchecked = diag.get("unchecked", 0)
        alert_children = [f"{a['target']} · {a['action']}" for a in alerts[:4]]
        if len(alerts) > 4:
            alert_children.append(f"另有 {len(alerts) - 4} 项线索，请查看完整巡检输出")
        sections.append(dict(
            title="流程异常线索",
            items=[dict(text=f"异常线索 {len(alerts)} 项，未核查运行记录 {unchecked} 项", children=alert_children)],
        ))

        ongoing = Counter(r["stage"] for r in (diag.get("interventions") or {}).values())
        transitions = list(diag.get("transitions") or [])
        handoff_items = []
        if ongoing:
            ongoing_text = "、".join(
                f"{PATROL_INTERVENTION_STAGES.get(k, k)} {v}" for k, v in sorted(ongoing.items())
            )
            if transitions:
                handoff_items.append(dict(text=f"当前跟踪：{ongoing_text}", children=[]))
            else:
                handoff_items.append(dict(text=f"当前跟踪：{ongoing_text}（本轮无新变化）", children=[]))
        if transitions:
            trans_children = [
                f"{e['id']} · {PATROL_INTERVENTION_STAGES.get(e['stage'], e['stage'])}"
                for e in transitions[:6]
            ]
            if len(transitions) > 6:
                trans_children.append(f"另有 {len(transitions) - 6} 项变化，请查看完整巡检输出")
            handoff_items.append(dict(text=f"本轮变化（{len(transitions)} 项）", children=trans_children))
        if handoff_items:
            sections.append(dict(title="人工交接", items=handoff_items))

    return dict(sections=sections)


def period(mode, now):
    now = now.astimezone(CST)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if mode == "efficiency":
        return now - timedelta(days=7), now
    if mode == "weekly":
        end = today - timedelta(days=today.weekday())
        return end - timedelta(days=7), end
    if mode == "daily":
        return today - timedelta(days=1), today
    return today, now


def stamp(value):
    if value:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo:
            return dt.astimezone(CST)
    raise ValueError("缺少带时区的工单时间")


def _created_sort_key(row):
    value = row.get("created_at")
    if value:
        try:
            return (0, stamp(value))
        except ValueError:
            pass
    return (1, datetime.min.replace(tzinfo=CST))


def project_issues(state, api):
    rows = list(_project_issues(state, api, fields=FIELDS))
    for row in rows:
        if row.get("workspace_id") != state["workspace"]:
            raise ValueError("工单范围或分页重复")
    rows.sort(key=_created_sort_key)
    return rows


def _is_patrol_spec(spec):
    """Only the General Patrol rule may still carry a legacy cron when read."""
    return spec.get("state_key") == "general_patrol_autopilot_id"


def scheduled_run(api, rule, spec):
    """Read the scheduled execution separately from the latest (possibly manual) Run."""
    try:
        rid = rule["id"]
        detail = api("autopilot", "get", rid)
        if any(detail["autopilot"].get(k) != rule.get(k) for k in
               ("id", "workspace_id", "project_id", "assignee_id", "description", "status")):
            raise ValueError("Rule changed during inspection")
        validate_schedule(detail["triggers"], spec, allow_legacy=_is_patrol_spec(spec))
        trigger, = detail["triggers"]
        if trigger.get("autopilot_id") != rid or not trigger.get("id"):
            raise ValueError("Schedule identity mismatch")
        fired = trigger.get("last_fired_at")
        result = dict(next_run_at=trigger.get("next_run_at"), last_fired_at=fired, status=None)
        if fired:
            page = api("autopilot", "runs", rid, "--limit", "20")
            rows = page["runs"]
            result["status"] = scheduled_status(trigger, rows)
            # Manual runs can push the last schedule receipt past the first page.
            if result["status"] == "unknown" and page.get("total", len(rows)) > len(rows):
                result["status"] = scheduled_status(trigger, execution_history(api, rid))
        return result
    except (OSError, RuntimeError, KeyError, TypeError, AttributeError, ValueError, subprocess.SubprocessError):
        return {"status": "unknown"}


def _watchdog_autopilot_id(home, state):
    """Return the pinned Watchdog autopilot ID when a matching local binding exists."""
    if not home:
        return None
    path = Path(home) / "watchdog-binding.json"
    if not path.is_file() or path.is_symlink() or path.resolve() != path:
        return None
    try:
        binding = load(path)
    except (OSError, ValueError):
        return None
    if (not isinstance(binding, dict)
            or binding.get("scope") != scope_digest(state)
            or binding.get("workspace") != state.get("workspace")
            or binding.get("project") != state.get("project")
            or not isinstance(binding.get("autopilot"), str) or not binding["autopilot"]):
        return None
    return binding["autopilot"]


def _watchdog_is_active(home, state, rules):
    wd_id = _watchdog_autopilot_id(home, state)
    if not wd_id:
        return False
    rule = next((r for r in rules if r.get("id") == wd_id), None)
    return bool(
        rule and rule.get("status") == "active"
        and rule.get("workspace_id") == state.get("workspace")
        and rule.get("project_id") == state.get("project")
    )


WATCHDOG_FRESH_SECONDS = 20 * 60  # Watchdog runs every five minutes; allow a few missed ticks.


def _run_stamp(row):
    value = row.get("completed_at") or row.get("created_at")
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


def _watchdog_delegation_live(api, rule, now=None):
    """Delegate rule/heartbeat checks only while Watchdog's own schedule is demonstrably succeeding.

    An "active" rule alone proves nothing: its Runtime may be offline or its schedule
    stalled, in which case nobody else would notice rule or heartbeat faults.
    """
    now = now or datetime.now(timezone.utc)
    try:
        runs = api("autopilot", "runs", rule["id"], "--limit", "20")["runs"]
        scheduled = [(_run_stamp(r), r) for r in runs
                     if isinstance(r, dict) and r.get("source") == "schedule"
                     and r.get("status") in ("completed", "failed")]
        scheduled = [(stamp, r) for stamp, r in scheduled if stamp]
        if not scheduled:
            return False
        stamp, latest = max(scheduled, key=lambda item: item[0])
        return latest["status"] == "completed" and 0 <= (now - stamp).total_seconds() <= WATCHDOG_FRESH_SECONDS
    except (OSError, RuntimeError, KeyError, TypeError, AttributeError, ValueError, subprocess.SubprocessError):
        return False


def snapshot(state, api, *, skip_schedules_for_watchdog=None, now=None):
    jobs = {
        "issues": lambda: project_issues(state, api),
        "control": lambda: api("issue", "get", state["control_issue"]),
        "agents": lambda: api("agent", "list"),
        "runtimes": lambda: api("runtime", "list"),
        "rules": lambda: api("autopilot", "list"),
    }
    data = parallel_reads(jobs)
    roster_ids = {
        aid for r in ("dev", "review", "verify", "qa") for aid in state.get(r, ())
    } | {n["agent_id"] for n in state.get("agents", ()) if n.get("agent_id")}
    hydrate_instructions(data["agents"], api, predicate=lambda a: a.get("id") in roster_ids)
    control = data["control"]
    if not matches_control(control, state["control_issue"], state["project"], scope_digest(state)):
        raise ValueError("CONTROL 与当前套件不符")
    rules = {r["id"]: r for r in data["rules"]["autopilots"]}
    wd_rule = rules.get(skip_schedules_for_watchdog) if skip_schedules_for_watchdog else None
    wd_live = bool(
        wd_rule and wd_rule.get("status") == "active"
        and wd_rule.get("workspace_id") == state["workspace"]
        and wd_rule.get("project_id") == state["project"]
    )
    wd_live = wd_live and _watchdog_delegation_live(api, wd_rule, now)
    data["watchdog_delegated"] = wd_live
    schedules = {}
    if not wd_live:
        for lane, spec in rule_specs(state).items():
            rule = rules.get(state.get(spec["state_key"]))
            if (rule and rule.get("status") == "active" and spec.get("cron")
                    and rule.get("workspace_id") == state["workspace"] and rule.get("project_id") == state["project"]):
                schedules[lane] = lambda r=rule, s=spec: scheduled_run(api, r, s)
    data["schedules"] = parallel_reads(schedules) if schedules else {}
    return data


def _first_patrol_pending(state, rid, schedule, now):
    """A resumed patrol has no missing run before its first scheduled tick."""
    from native_health import _waiting_after_resume
    if not schedule or schedule.get("status") != "completed" or not _waiting_after_resume(
            state, "general_patrol", rid, now, 4 * 3600):
        return False
    try:
        resumed = stamp(state["activation"]["window_resumed_at"])
        due = stamp(schedule["next_run_at"])
        return (stamp(schedule["last_fired_at"]) < resumed <= now < due <= resumed + timedelta(hours=4))
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
        return False


def health(state, data, now, *, check_rules=True):
    agents = {a["id"]: a for a in data["agents"]}
    runtimes = {r["id"]: r for r in data["runtimes"]}
    admins = {n["role"][:-3].lower(): n["agent_id"] for n in state["agents"]}
    roster = {aid: role for role in ("dev", "review", "verify", "qa") for aid in state[role]}
    roster.update({aid: role for role, aid in admins.items()})
    faults = []
    nodes = {}
    scope_aliases = {"feature": ("feature", "scan"), "testcase": ("testcase", "test")}
    for aid, role in roster.items():
        a = agents.get(aid)
        if not a or not any(matches_scope(state, a, sr) for sr in scope_aliases.get(role, (role,))):
            faults.append(f"{role} 节点不可见或范围不符")
            continue
        rt = runtimes.get(a.get("runtime_id"), {})
        nodes[a["name"]] = [a["status"], rt.get("status", "unknown")]
        if rt.get("status") != "online" or a["status"] in ("error", "failed", "offline"):
            faults.append(f"{a['name']} 节点或 Runtime 异常")
    patrol_aid = state.get("general_patrol_agent_id")
    if patrol_aid and patrol_aid not in roster:
        pa = agents.get(patrol_aid)
        if not pa or pa.get("workspace_id") != state["workspace"] or pa.get("archived_at"):
            faults.append("general_patrol 节点不可见或已归档")
        else:
            rt = runtimes.get(pa.get("runtime_id"), {})
            nodes[pa["name"]] = [pa["status"], rt.get("status", "unknown")]
            if rt.get("status") != "online" or pa["status"] in ("error", "failed", "offline"):
                faults.append(f"{pa['name']} 节点或 Runtime 异常")
    rules = {r["id"]: r for r in data["rules"]["autopilots"]}
    summary = {}
    awaiting = []
    for lane, spec in rule_specs(state).items():
        rid = state.get(spec["state_key"])
        if not rid and lane == "test" and "test" not in admins:
            continue
        r = rules.get(rid)
        if not check_rules:
            if r:
                summary[lane] = [r["status"], r.get("last_run_status"), r.get("last_run_at")]
            continue
        if lane == "qa":
            expected_assignee = admins["explore"] if "explore" in admins else admins.get("dispatch")
        elif lane in GENERAL_RULES:
            expected_assignee = general_rule_assignee(state, lane)
        elif lane in ("scan", "test"):
            expected_assignee = admins.get("feature" if lane == "scan" else "testcase") or admins.get(lane)
        else:
            expected_assignee = admins.get("dispatch")
        if (not r or r.get("workspace_id") != state["workspace"] or r.get("project_id") != state["project"]
                or (lane in GENERAL_RULES and not general_rule_matches(state, lane, r))
                or not expected_assignee or r["assignee_id"] != expected_assignee or r["description"] != spec["prompt"]):
            faults.append(spec["title"] + " 缺失或身份不符")
            continue
        schedule = data.get("schedules", {}).get(lane)
        status = schedule.get("status") if schedule else r.get("last_run_status")
        last = schedule.get("last_fired_at") if schedule else r.get("last_run_at")
        summary[lane] = [r["status"], status, last]
        if r["status"] == "paused":
            continue
        if "filters" not in spec:
            try:
                if schedule_overdue(schedule if schedule is not None else r, now):
                    faults.append(spec["title"] + " 定时触发已逾期")
                    continue
            except ValueError:
                if schedule is not None or r.get("next_run_at"):
                    faults.append(spec["title"] + " 无法核实定时触发时间")
                    continue
            if schedule is not None:
                if status == "unknown":
                    faults.append(spec["title"] + " 最近定时运行结果未核实")
                    continue
                if not last:
                    awaiting.append(spec["title"])
                    continue
        limit = {"dev": 15, "qa_handoff": 15, "general_patrol": 300, "general_quality": 1500, "general_daily": 1500,
                 "general_weekly": 10140}.get(lane, 90)
        if status in ("failed", "timed_out", "canceled", "cancelled"):
            faults.append(spec["title"] + " 最近运行异常")
        elif "filters" in spec:
            continue
        elif lane == "general_patrol" and _first_patrol_pending(state, rid, schedule, now):
            awaiting.append(spec["title"])
        elif last and now - stamp(last) > timedelta(minutes=limit):
            faults.append(spec["title"] + " 长时间未运行")
    result = dict(nodes=nodes, rules=summary, faults=sorted(faults), awaiting_schedule=awaiting)
    if not check_rules:
        result["rules_delegated_to"] = "watchdog"
    return result


def recent_blocks(control):
    # Only use structured reasons from the latest Dispatch snapshots. Never
    # publish raw error messages or arbitrary ticket payloads.
    reasons = {}
    for lane in ("", "qa_", "qa_handoff_", "ci_"):
        raw = control.get(f"mtw_native_{lane}health")
        if not raw:
            continue
        try:
            info = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if not isinstance(info, dict):
            continue
        for block in info.get("blocked", []):
            if isinstance(block, dict) and isinstance(block.get("reason"), str):
                code = block["reason"].split(":")[0]
                if re.fullmatch(r"[a-z_]{1,80}", code):
                    reasons[block.get("id")] = dict(code=code, observed=info.get("utc"), action=_reason_hint(code))
    return reasons


def report(state, data, mode, now, issue=None, offset=0, *, check_rules=True):
    start, end = period(mode, now)
    today = now.astimezone(CST).date()
    counts = Counter(dict.fromkeys(("新增业务单", "新增缺陷", "qabot", "testbot", "已完成业务单",
                                    "新增QA会话", "已完成QA会话", "有关联PR", "有合并记录"), 0))
    commits = set()
    statuses = Counter()
    risks = {"人工介入": [], "阻塞": [], "已过截止日": [], "48小时无进展": []}
    records = []
    features = set()
    control = data["control"].get("metadata") or {}
    blocks = recent_blocks(control)
    snapshots = []
    for key in ("mtw_native_qa_health", "mtw_native_qa_handoff_health"):
        raw = control.get(key)
        try:
            entry = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        if isinstance(entry, dict):
            snapshots.append(entry)
    qa = max(snapshots, key=lambda s: str(s.get("utc") or ""), default=None)
    for row in data["issues"]:
        labels = {label["name"] for label in row.get("labels") or []}
        if row["id"] == state["control_issue"] or CONTROL_LABEL in labels:
            continue
        ident = row["identifier"]
        meta = row.get("metadata") or {}
        carrier = quality.is_explore_intake_carrier(row)
        session = bool(labels & {"mtw:type:explore", "mtw:type:qa-session"}) and not carrier
        created = stamp(row["created_at"])
        active = stamp(row.get("last_activity_at") or row["updated_at"])
        new = start <= created < end
        touched = start <= active < end
        status = row["status"]
        category = row.get("status_category") or status
        done = category == "done"
        opened = category not in ("done", "closed", "cancelled", "canceled")
        reasons = []
        if opened:
            if "mtw:need-human" in labels:
                reasons.append("人工介入")
            if status == "blocked" or row.get("blocked_count"):
                reasons.append("阻塞")
            if row.get("due_date") and row["due_date"][:10] < today.isoformat():
                reasons.append("已过截止日")
            if now - active >= timedelta(hours=48):
                reasons.append("48小时无进展")
            for reason in reasons:
                risks[reason].append(ident)
        if carrier:
            if (issue and ident == issue) or (not issue and reasons):
                records.append(dict(id=ident, title=row["title"][:140], status=status,
                                    priority=row.get("priority") or "none", risks=reasons,
                                    last_activity=active.isoformat(), due=row.get("due_date"), pr="", merged=False,
                                    recent_block=blocks.get(row["id"]) if reasons else None,
                                    candidate=None, merge_sha=None))
            continue
        if not session:
            statuses[status] += 1
            counts["新增业务单"] += new
            counts["新增缺陷"] += new and "mtw:type:bug" in labels
            for source in ("qabot", "testbot", "verifybot"):
                counts[source] += new and "mtw:type:bug" in labels and f"mtw:source:{source}" in labels
            counts["已完成业务单"] += touched and done
        else:
            counts["新增QA会话"] += new
            counts["已完成QA会话"] += touched and done
            if touched and done:
                match = re.search(QA_TITLE_PREFIX + r"([a-z0-9][a-z0-9._-]{1,80})", row["title"])
                if match and " refactor:" not in row["title"] and " sweep:" not in row["title"]:
                    features.add(match[1])
        pr = str(meta.get("mtw_pr") or "")
        pr = pr if re.fullmatch(r"[1-9]\d*", pr) else ""
        merged = bool(pr and re.fullmatch(pr + r":[0-9a-f]{40}", str(meta.get("mtw_merged"))))
        candidate = parse_candidate(meta.get("mtw_candidate"), allow_legacy=True)
        if not session and touched:
            if candidate:
                commits.add(candidate["head"])
            counts["有关联PR"] += bool(pr)
            counts["有合并记录"] += merged
        if (issue and ident == issue) or (not issue and (reasons or (mode != "patrol" and (
                touched or new or (mode == "overview" and opened))))):
            records.append(dict(id=ident, title=row["title"][:140], status=status,
                                priority=row.get("priority") or "none", risks=reasons,
                                last_activity=active.isoformat(), due=row.get("due_date"), pr=pr, merged=merged,
                                recent_block=blocks.get(row["id"]) if reasons else None,
                                candidate=candidate["head"] if candidate else None,
                                merge_sha=meta["mtw_merged"].split(":")[1] if merged else None))
    records.sort(key=lambda r: (bool(r["risks"]), r["last_activity"], r["id"]), reverse=True)
    counts["QA功能数"] = len(features)
    counts["候选提交"] = len(commits)
    checks = health(state, data, now, check_rules=check_rules)
    interval = f"{start:%Y-%m-%d} 至 {end:%Y-%m-%d %H:%M}（北京时间，右端不含）"
    source_parts = [f"QA {counts['qabot']}", f"Testbot {counts['testbot']}"]
    if counts["verifybot"]:
        source_parts.append(f"Verify {counts['verifybot']}")
    lines = [interval, f"新增业务单 {counts['新增业务单']}，其中缺陷 {counts['新增缺陷']} "
             f"（{'，'.join(source_parts)}）",
             f"期内最后活跃的业务单中，候选提交去重 {len(commits)} 个，当前完成 {counts['已完成业务单']}，有关联 PR {counts['有关联PR']}，"
             f"有合并记录 {counts['有合并记录']}。不代表部署或上线",
             f"新增 QA 会话 {counts['新增QA会话']}，期内最后活跃且当前完成 {counts['已完成QA会话']}，可辨识功能 {len(features)} 项。会话数不等于覆盖率",
             f"最近 QA 调度 {qa.get('utc')}，能力缺口 {qa.get('qa_gap_count', '未知')}" if qa else "缺少 QA 调度快照"]
    if mode == "patrol":
        lines = []
    else:
        lines.append("当前业务单状态 " + ("、".join(f"{k} {v}" for k, v in sorted(statuses.items())) or "无"))
    if checks.get("rules_delegated_to") == "watchdog":
        lines.append(f"当前巡检 {len(checks['nodes'])} 个节点（规则与心跳由 Watchdog 巡检），节点异常 {len(checks['faults'])} 项")
    else:
        lines.append(f"当前巡检 {len(checks['nodes'])} 个节点、{len(checks['rules'])} 条规则，异常 {len(checks['faults'])} 项")
    lines.extend(checks["faults"][:8])
    if checks["awaiting_schedule"]:
        lines.append("已排期，尚无定时执行记录：" + "、".join(checks["awaiting_schedule"]))
    for reason, keys in risks.items():
        keys.sort()
        lines.append(" ".join([reason, str(len(keys)), *keys[:8]]))
    if risks["人工介入"]:
        lines.append("人工介入请先核对原单交接记录与最近 Run，确认缺口后由负责人处理")
    out = dict(mode=mode, as_of=now.isoformat(), summary=lines, counts=dict(counts), status_now=dict(statuses),
               health=checks, risks=risks, qa_features=sorted(features), qa_snapshot={k: qa.get(k) for k in ("utc", "qa_gap_count", "qa_gaps", "qa_waits")} if qa else None,
               matched=len(records), offset=offset, records=records[offset:offset+PAGE])
    if mode == "patrol":
        out["card"] = patrol_card(out)
    return out


def _scheduled_task(state, agent, run, api):
    """Recover a missing task ID only in the daemon workdir of the exact live task."""
    directory = Path(os.environ.get("MULTICA_TASK_WORK_DIR") or Path.cwd())
    marker = directory / ".multica" / "daemon_task_context.json"
    if (not directory.is_absolute() or marker.resolve() != marker or not marker.is_file()
            or os.environ.get("MULTICA_WORKSPACE_ID", state["workspace"]) != state["workspace"]
            or os.environ.get("MULTICA_AGENT_ID", agent) != agent):
        return False
    context = load(marker)
    if (not isinstance(context, dict) or context.get("managed_by") != "multica-daemon-task"
            or context.get("agent_id") != agent):
        return False
    nodes = [n for n in state.get("agents", []) if n.get("role") == "Generalbot"]
    if len(nodes) != 1 or nodes[0].get("agent_id") != agent:
        return False
    runtime = state.get("bindings", {}).get(nodes[0].get("agent_name"))
    active = [t for t in api("agent", "tasks", agent, "--limit", "20") if t.get("status") == "running"]
    if not runtime or len(active) != 1:
        return False
    task = active[0]
    return (task.get("workspace_id") == state["workspace"] and task.get("agent_id") == agent
            and task.get("runtime_id") == runtime and task.get("kind") == "autopilot"
            and task.get("work_dir") and Path(task["work_dir"]) == directory
            and run.get("id") and task.get("autopilot_run_id") == run["id"]
            and task.get("id") == run["task_id"])


def authorize(state, mode, api, *, allow_manual=False):
    lane = "general_" + mode
    spec = rule_specs(state).get(lane)
    if lane not in GENERAL_RULES or not spec:
        raise ValueError("未安装对应的 Generalbot 规则")
    source = "webhook" if "filters" in spec else "schedule"
    rid = state[spec["state_key"]]
    detail = api("autopilot", "get", rid)
    rule = detail["autopilot"]
    if source == "webhook" or detail.get("triggers") is not None:
        validate_schedule(detail.get("triggers"), spec, allow_legacy=_is_patrol_spec(spec))
    runs = api("autopilot", "runs", rid, "--limit", "50")["runs"]
    live = [r for r in runs if r.get("status") == "running"]
    sources = {source}
    if allow_manual and state.get("general_notify"):
        sources.add("manual")
    if (not general_rule_matches(state, lane, rule) or rule["status"] != "active" or len(live) != 1
            or live[0].get("autopilot_id") != rid or live[0].get("source") not in sources
            or (live[0]["source"] == "manual" and not live[0].get("id"))
            or not live[0].get("task_id")):
        raise ValueError("未核实 Generalbot 自动化运行身份")
    task_id = os.getenv("MULTICA_TASK_ID")
    if task_id:
        if live[0]["task_id"] != task_id:
            raise ValueError("Generalbot 任务 ID 不匹配")
    elif not _scheduled_task(state, rule["assignee_id"], live[0], api):
        raise ValueError("Generalbot 任务目录或在途记录未核实")
    return live[0]


def general_feishu_config(home, *, raise_on_decrypt_error=False):
    """Require a dedicated app and group. Never inherit Issuebot's environment or webhook."""
    from feishu_notify import load_general_config
    return load_general_config(home, raise_on_decrypt_error=raise_on_decrypt_error)


def verify_general_sender(sender, state):
    app = sender.config["app"]
    token = sender._get_tenant_access_token(app)
    _, info = sender._http_get(app["base_url"] + "/open-apis/bot/v3/info",
                               headers={"Authorization": f"Bearer {token}"})
    name = (info.get("bot") or {}).get("app_name", "")
    expected = next(n["agent_name"] for n in state["agents"] if n["role"] == "Generalbot")
    # Feishu truncates long application names to 32 characters (which may cut inside " - <suffix>").
    sep_prefix = (expected + " - ")[:32]
    matched = bool(expected) and (
        name == expected[:32]
        or name.startswith(expected + " - ")
        or (len(expected) + 3 >= 32 and name in (sep_prefix, sep_prefix.rstrip()))
    )
    if info.get("code") != 0 or not name or not matched:
        raise ValueError("飞书应用与本套 Generalbot 身份不符，已停止推送")


def notify(home, state, result, api, now, *, live=None):
    from feishu_notify import FeishuNotifier, load_state
    lane = "general_" + result["mode"]
    if not state.get("general_notify"):
        raise ValueError("未开启该推送")
    if live is None:
        live = authorize(state, result["mode"], api, allow_manual=True)
    if result["mode"] in ("patrol", "commits", "release"):
        # Scheduled runs still record transitions. Manual previews never post either.
        return "quiet"
    manual = live["source"] == "manual"
    if manual:
        key = f"manual:{live['id']}"
        ttl = 8 * 86400
    elif result["mode"] in ("commits", "release"):
        if not result.get("event_key"):
            return "quiet"
        key = result["event_key"]
        ttl = 86400
    else:
        key = period(result["mode"], now)[0].date().isoformat()
        ttl = 8 * 86400
    with installation_lock(home / "general-notify"):
        try:
            config = general_feishu_config(home, raise_on_decrypt_error=True)
        except ValueError:
            return "failed"
        if not config:
            return "unconfigured"
        config.update(default_mentions=[], fallback_mention_all=False, routes={}, dedupe_seconds=ttl)
        path = followup.history_file(home).with_name("general-notify-state.json")
        path.parent.mkdir(exist_ok=True)
        if not path.exists() and (home / path.name).exists():
            from resources import save
            save(path, load_state(home / path.name))
        sender = FeishuNotifier(config, state_path=path, cli_fn=api)
        verify_general_sender(sender, state)
        destination = hashlib.sha256(f"{config['app']['app_id']}:{config['app']['chat_id']}".encode()).hexdigest()[:16]
        return sender.notify(event_type=lane, repository=state["repository"], branch=state["branch"],
                             agent_name="Generalbot", reason="手动运行" if manual else "项目汇总",
                             action_hint="请在 Multica 核对原单和运行记录",
                             details=result.get("card", result["summary"]),
                             dedupe_key=f"{scope_digest(state)}:{lane}:{destination}:{key}")["status"]


def quality_section(state, data, result, now, offset, api=None):
    findings = quality.patterns(data["issues"])
    pairs, files = findings["similar"], findings["common_files"]
    result["patterns"] = dict(similar=pairs[offset:offset+PAGE], common_files=files[offset:offset+PAGE],
                              pair_count=len(pairs), file_count=len(files))
    result["summary"].append(f"历史缺陷相似 {len(pairs)} 对，涉及多单的文件 {len(files)} 个，需核实根因")
    if api is not None:
        scope = scope_digest(state)
        hydrate_descriptions(
            data["issues"],
            api,
            predicate=lambda row: (
                bool(quality.labels(row) & {"mtw:type:explore", "mtw:type:qa-session"})
                and not quality.is_explore_intake_carrier(row)
                and row.get("status") == "done"
                and (row.get("metadata") or {}).get("mtw_native_scope") == scope
                and bool((row.get("metadata") or {}).get("mtw_ticket"))
                and (row.get("metadata") or {}).get("mtw_result") == f"{(row.get('metadata') or {})['mtw_ticket']}:done"
            ),
        )
    try:
        audit = quality.coverage(state, data["issues"], quality.read_quality(state), now)
    except delivery.READ_ERRORS:
        result["summary"].append("功能目录或本地分支不可核实，覆盖率未知")
        return
    totals = Counter(audit["totals"])
    audit["gap_count"] = len(audit["gaps"])
    audit["gaps"] = audit["gaps"][offset:offset+PAGE]
    result["quality"] = audit
    if audit["catalog_behind"]:
        result["summary"].append("清单基线后仍有变更，覆盖统计仅针对已登记功能")
    auto = str(totals["automated"]) if audit["manifest"] else "未知"
    result["summary"].append(f"本地快照 {audit['tip'][:10]}，有版本证据的 QA 路径 "
                             f"{totals['covered_paths']}/{totals['paths']}，全路径功能 {totals['full_qa']}/"
                             f"{totals['features']}，自动化覆盖功能 {auto}，另有 {totals['feature_only']} 个功能存在未分路径的旧记录")


def delivery_section(home, state, data, result, history, now, issue, offset):
    info = delivery.release(state, data["issues"], home, now, issue)
    items = info["issues"]
    counts = Counter(r["target"] for r in items if r["merged"])
    info["target_counts"] = dict(counts)
    failed = [r["id"] for r in items if r.get("github", {}).get("checks") == "failed"]
    if failed:
        result["summary"].append("PR 检查失败 " + " ".join(failed))
    info["issues"] = [r for r in items if not issue or r["id"] == issue][offset:offset+PAGE]
    info["total"] = len(items)
    result["delivery"] = info
    versions = {k: v["commit"] for k, v in info["environments"].items()}
    deploys = {k: [v["id"], v["status"]] for k, v in info["workflows"].items() if k.endswith(":deploy")}
    previous = history.get("release", {})
    info["updated_versions"] = [k for k, v in versions.items() if previous.get("versions", {}).get(k) != v]
    if versions or deploys:
        current = dict(versions={**previous.get("versions", {}), **versions},
                       workflows={**previous.get("workflows", {}), **deploys})
        if current != previous:
            result["event_key"] = hashlib.sha256(json.dumps(current, sort_keys=True).encode()).hexdigest()
        history["release"] = current
    lines = result["summary"]
    lines.extend(f"{env} 版本 {sha[:12]}" for env, sha in versions.items())
    lines.extend(f"{key} Run {rid} · {status}" for key, (rid, status) in deploys.items())
    lines.append(f"目标分支合并记录 {sum(counts.values())}，待复验 {counts['awaiting_retest']}，"
                 f"复验失败 {counts['retest_fail']}，部署未核实 {counts['unknown']}")
    for env in info["updated_versions"]:
        affected = [r["id"] for r in items if r["environments"][env] in ("awaiting_retest", "retest_fail")]
        if affected:
            lines.append(f"{env} 待复核 " + " ".join(affected[:8]))
    if deploys:
        lines.append("部署流程结果与环境实测版本分别核对")
    lines.extend(info["warnings"])


def commit_section(state, data, result, history, now, offset):
    cursor = history.get("commit_tip")
    try:
        feed = delivery.changes(state, data["issues"], cursor, now - timedelta(days=1))
    except delivery.READ_ERRORS:
        result["summary"].append("无法核对远程提交，保留上次游标")
        return
    # Keep the verified cursor when history has a gap, but do not announce the
    # overlapping part of that bounded window again on every new branch tip.
    # Seed older installations from their last report until the new field exists.
    observed = set(history.get("commit_observed_shas", [
        c["sha"] for c in history.get("recent_changes", {}).get("changes", [])
    ]))
    candidates = feed["external_candidates"]
    changes = [c for c in candidates if c["sha"] not in observed]
    history["commit_observed_shas"] = [c["sha"] for c in candidates] if feed["incomplete"] else []
    related = sorted({r["id"] for c in changes for r in c["related"]})
    feed["total"] = len(changes)
    feed["external_candidates"] = changes[offset:offset+PAGE]
    result["changes"] = feed
    if changes:
        result["event_key"] = feed["tip"]
        history["recent_changes"] = dict(observed=now.isoformat(), tip=feed["tip"],
                                         changes=changes[:20], total=len(changes))
    elif history.get("recent_changes"):
        result["previous_changes"] = history["recent_changes"]
    if not feed["incomplete"]:
        history["commit_tip"] = feed["tip"]
    else:
        result["summary"].append("提交窗口不完整，未推进游标，请核查分支历史")
    result["summary"].append(f"疑似外部提交 {len(changes)} 个，关联工单 {len(related)} 个 " + " ".join(related[:10]))
    for change in changes[:5]:
        if change["related"]:
            result["summary"].append(change["sha"][:10] + " " + change["related"][0]["action"])


def run(home, state, api, mode, now, issue=None, offset=0, *, record=False, push=False, suggestions=None, live_run=None):
    if record or push:
        if push and not state.get("general_notify"):
            raise ValueError("未开启该推送")
        if live_run is None:
            live_run = authorize(state, mode, api, allow_manual=push)
    if mode in ("daily", "weekly"):
        # These reports never advance intervention, commit or deployment cursors.
        result = project_report(state, api, project_issues(state, api), *period(mode, now), mode, now,
                                issue, offset, PAGE, suggestions)
        if push:
            result["notification"] = notify(home, state, result, api, now, live=live_run)
        if record:
            result["recorded"] = False
        return result
    wd_id = _watchdog_autopilot_id(home, state) if mode == "patrol" else None
    data = snapshot(state, api, skip_schedules_for_watchdog=wd_id, now=now) if wd_id else snapshot(state, api)
    # Watchdog only takes over when it is active AND its own schedule recently succeeded.
    check_rules = not (mode == "patrol" and data.get("watchdog_delegated")
                       and _watchdog_is_active(home, state, data["rules"]["autopilots"]))
    history = followup.read_history(home, state)
    result = report(state, data, mode, now, issue, offset, check_rules=check_rules)
    if mode in ("quality", "commits", "release"):
        result["summary"] = []
    if mode in ("overview", "patrol"):
        from deferred_intake import pending_waits, planned_waits
        pending = pending_waits(home, state, data, now)
        data["pending_intakes"] = set(pending)
        data["run_activity"] = run_activity.load(home, scope_digest(state), now.timestamp())
        data["runs"], data["unchecked"] = (
            followup.collect_runs(state, data, history, api, now, issue, check_rules=check_rules)
            if not check_rules else followup.collect_runs(state, data, history, api, now, issue)
        )
        data["deferred_intake"] = planned_waits(home, state, data, now, pending=pending)
        diag = (
            followup.diagnose(state, data, history, now, check_rules=check_rules)
            if not check_rules else followup.diagnose(state, data, history, now)
        )
        history["interventions"] = diag["interventions"]
        result["diagnostics"] = diag
        result["summary"].append(f"流程异常线索 {len(diag['alerts'])} 项，未核查运行记录 {diag['unchecked']} 项")
        if diag.get("automatic_waits"):
            result["summary"].append(f"按计划自动重试 {sum(diag['automatic_waits'].values())} 张，等待期内无需人工重启")
        for alert in diag["alerts"][:4]:
            result["summary"].append(f"{alert['target']} · {alert['action']}")
        ongoing = Counter(r["stage"] for r in diag["interventions"].values())
        if ongoing:
            result["summary"].append("人工交接 " + "、".join(
                f"{PATROL_INTERVENTION_STAGES[k]} {v}" for k, v in sorted(ongoing.items())
            ))
        for event in diag["transitions"][:6]:
            result["summary"].append(f"{event['id']} · {PATROL_INTERVENTION_STAGES[event['stage']]}")
        if mode == "patrol":
            result["card"] = patrol_card(result)
    if mode == "efficiency":
        start, end = period(mode, now)
        stats = general_metrics.metrics(home, state, data, api, start, end, now)
        result["efficiency"] = stats
        lines = result["summary"] = [f"最近 7 天 {start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}"]
        lines.extend(general_metrics.progress_summary(stats))
        lines.extend(run_metrics.summary(stats.get("bottlenecks") or {}))
        for row in stats["workers"]:
            if row.get("unavailable"):
                lines.append(f"{row['name']} 数据不可用")
                continue
            mark = "（样本不完整）" if row["partial"] else ""
            lines.append(f"{row['name']} 并发利用率 {row['utilization_pct']}%{mark}，"
                         f"当前上限 {row['slots']}/{row['maximum']}，运行 {row['running_now']}，排队 {row['queued_now']}")
        for row in stats["models"][:12]:
            lines.append(f"{row['role']} · {row['model']} 终态 {row['runs']}，失败 {row['failures']}，额度中断 {row['quota_interruptions']}")
        lines.extend(f"{s['node']} · {s['advice']}" for s in stats["suggestions"][:5])
        lines.extend(f"{s['role']} · {s['advice']}" for s in stats["comparisons"])
    if mode == "quality":
        quality_section(state, data, result, now, offset, api=api)
    if mode == "release" or (issue and mode == "overview"):
        delivery_section(home, state, data, result, history, now, issue, offset)
    if mode == "commits":
        commit_section(state, data, result, history, now, offset)
    if push:
        result["notification"] = notify(home, state, result, api, now, live=live_run)
    if record and result.get("notification") in (None, "unconfigured", "quiet", "sent", "skipped_dedupe"):
        if live_run and live_run["source"] == "manual":
            result["recorded"] = False
            return result
        owned_keys = ()
        if mode in ("overview", "patrol"):
            owned_keys += ("interventions",)
        if mode == "release" or (issue and mode == "overview"):
            owned_keys += ("release",)
        if mode == "commits":
            owned_keys += ("commit_tip", "recent_changes", "commit_observed_shas")
        saved = False
        try:
            for attempt in range(5):
                try:
                    with installation_lock(home / "general-history", "general history"):
                        latest = followup.read_history(home, state)
                        for key in owned_keys:
                            if key in history:
                                latest[key] = history[key]
                        followup.store_history(home, state, latest)
                    saved = True
                    break
                except ValueError as exc:
                    if (attempt < 4 and isinstance(exc.__cause__, OSError)
                            and "Another administrator operation owns" in str(exc)):
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    if isinstance(exc.__cause__, OSError) and "Another administrator operation owns" in str(exc):
                        break
                    raise
            result["recorded"] = saved
        except PermissionError:
            result["recorded"] = False
            result["summary"].append("巡检历史未保存，请检查 Generalbot 专用记录目录的写入权限")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--mode", choices=("overview", "patrol", "daily", "weekly", "quality", "commits", "release", "efficiency"), default="overview")
    parser.add_argument("--scope")
    parser.add_argument("--issue")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--notify", action="store_true", help="推送独立汇报。项目巡检始终静默")
    parser.add_argument("--brief", action="store_true", help="只读提取日报或周报的已完成功能素材")
    parser.add_argument("--product-stdin", action="store_true", help="从标准输入读取带佐证的产品总结 JSON")
    parser.add_argument("--record", action="store_true", help="仅当前托管 Run 可更新本地跟踪记录")
    args = parser.parse_args()
    if args.brief or args.product_stdin:
        if args.mode not in ("daily", "weekly") or args.issue or args.offset:
            parser.error("仅完整日报和周报支持产品总结")
        if args.brief and (args.record or args.notify or args.product_stdin):
            parser.error("提取素材不能写入记录或推送")
    state = load(args.state_dir / "native.json")
    if (args.scope and args.scope != scope_digest(state)) or args.offset < 0:
        parser.error("套件范围或分页无效")
    if args.issue and not re.fullmatch(r"[A-Z][A-Z0-9]*-\d+", args.issue):
        parser.error("工单编号无效")
    check_scope(state)
    now = datetime.now(CST)
    if (args.record or args.notify) and (args.issue or args.offset):
        parser.error("自动化只接受完整报告")
    suggestions = None
    if args.product_stdin:
        try:
            suggestions = json.loads(sys.stdin.buffer.read(16384).decode("utf-8-sig"))
        except (ValueError, RecursionError):
            pass  # The report can still ship with its evidence-based fallback.
    result = run(args.state_dir, state, cli, args.mode, now, args.issue, args.offset,
                 record=args.record, push=args.notify, suggestions=suggestions)
    if args.brief:
        result = dict(period=result["card"]["heading"], completed=result["evidence"])
    elif args.product_stdin:
        result = dict(summary=result["summary"], notification=result.get("notification"),
                      product=result["card"]["product"])
    elif args.mode == "patrol":
        result.pop("card", None)  # Feishu-only rendering of the summary; keep stdout lean.
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
