"""Install native dispatch and feature scan schedules. Never run a scheduler here."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import threading

import multica_api
from multica_api import current_session, hydrate_instructions, load, parallel_calls, parallel_reads
from native_contract import LEGACY_CI_TRIGGER, DISPATCH_TRIGGERS, scope_digest
from resources import SCOPE, admin_owned, check_trigger_owners, save
from setup_workflow import matches_scope
from force_update import active_checkpoint


DEV_INTERVAL_MINUTES = 5
SCHEDULE_GRACE = timedelta(minutes=5)
HISTORY_RETRIES = 3
TERMINAL = {"completed", "failed", "skipped", "cancelled", "canceled", "timed_out"}


def execution_history(api, rule_id):
    """Restart a read-only snapshot if a new Run shifts page offsets."""
    for _ in range(1 + HISTORY_RETRIES):
        rows = _history_snapshot(api, rule_id)
        if rows is not None:
            return rows
    raise ValueError("Incomplete or inconsistent native execution history after 3 retries")


def dispatch_history(api, rule_id, home, now):
    """Use a confirmed terminal suffix only for dispatch. Audits always read all pages."""
    from check_runtime import digest, _atomic
    from native_health import run_time

    cache = home / ("dispatch-history-" + digest(rule_id) + ".json")
    if cache.resolve() != cache:
        return execution_history(api, rule_id)
    try:
        saved = load(cache)
        if (saved["rule"] != rule_id or saved["version"] != 1
                or not 0 <= now.timestamp() - saved["at"] < 3600
                or type(saved["tail"]) is not int or saved["tail"] <= 0
                or len(saved["boundary"]) != 8):
            saved = None
    except (KeyError, TypeError, ValueError, OSError):
        saved = None
    if saved:
        def reached(rows, total):
            # Offset changes must agree with the anchor and the known suffix length.
            end = total - saved["tail"]
            return (8 <= end <= len(rows)
                    and [[r["id"], r.get("status"), r.get("created_at")] for r in rows[end-8:end]]
                    == saved["boundary"])
        rows = _history_snapshot(api, rule_id, reached)
        if rows is not None:
            return rows
        for _ in range(HISTORY_RETRIES):
            rows = _history_snapshot(api, rule_id)
            if rows is not None:
                return rows
        raise ValueError("Incomplete or inconsistent native execution history after 3 retries")

    rows = execution_history(api, rule_id)
    if len(rows) <= 100:
        return rows
    times = [run_time(r) for r in rows]
    if times != sorted(times, reverse=True):
        return rows
    # Always reread every outstanding Run, and at least one success strictly newer
    # than all skipped failures. Ties must remain visible to quota protection.
    start = max((i + 1 for i, r in enumerate(rows) if r.get("status") not in TERMINAL), default=0)
    success = next((i for i, r in enumerate(rows) if r.get("status") == "completed"), None)
    if success is None:
        return rows
    end = max(start + 8, success + 8)
    while end < len(rows) and times[end] >= times[success]:
        end += 1
    if end < len(rows):
        boundary = [[r["id"], r["status"], r["created_at"]] for r in rows[end-8:end]]
        try:
            _atomic(cache, dict(rule=rule_id, version=1, at=now.timestamp(), boundary=boundary,
                                tail=len(rows)-end))
        except OSError:
            pass  # Optional acceleration only.
    return rows


def _history_snapshot(api, rule_id, reached=None):
    rows = []
    seen = set()
    total = None
    while total is None or len(rows) < total:
        page = api("autopilot", "runs", rule_id, "--limit", "100", "--offset", str(len(rows)))
        if not isinstance(page, dict) or not isinstance(page.get("runs"), list) or type(page.get("total")) is not int or page["total"] < 0:
            raise ValueError("Incomplete native execution history")
        if total is None:
            total = page["total"]
        batch = page["runs"]
        if page["total"] != total:
            return None
        if len(rows) + len(batch) > total or (not batch and len(rows) < total):
            raise ValueError("Incomplete or inconsistent native execution history")
        for row in batch:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
                    or row.get("autopilot_id") != rule_id):
                raise ValueError("Incomplete or mismatched native execution history")
            if row["id"] in seen:
                # A moving offset may overlap an earlier page even at the same total.
                return None
            seen.add(row["id"])
            rows.append(row)
        if reached and reached(rows, total):
            break
    return rows


def add_trigger(api, ap_id, spec):
    if "filters" not in spec:
        api("autopilot", "trigger-add", ap_id, "--kind", "schedule", "--cron", spec["cron"], "--timezone", "Asia/Shanghai")
        return
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "filters.json"
        path.write_text(json.dumps(spec["filters"]), encoding="utf8")
        # Creating a receiver does not configure GitHub's sender. Credentials can
        # be retrieved later through the official get --show-secrets interface.
        api("autopilot", "trigger-add", ap_id, "--kind", "webhook", "--event-filters-file", str(path))
        print("Generalbot Webhook receiver created; inspect GitHub ingress with general_webhooks.py --state-dir <installation>; "
              "--connect explicitly adds missing hooks without rotating existing triggers")


def validate_schedule(triggers, spec, *, allow_legacy=False):
    if "filters" in spec:
        if (not isinstance(triggers, list) or len(triggers) != 1 or not isinstance(triggers[0], dict)
                or triggers[0].get("kind") != "webhook" or triggers[0].get("enabled") is not True
                or triggers[0].get("event_filters") != spec["filters"]):
            raise ValueError("Generalbot Webhook 触发条件发生变化")
        return
    allowed_crons = {spec["cron"]}
    if allow_legacy:
        allowed_crons.update(spec.get("legacy_crons") or ())
        if spec.get("legacy_cron"):
            allowed_crons.add(spec["legacy_cron"])
    if (not isinstance(triggers, list) or len(triggers) != 1 or not isinstance(triggers[0], dict)
            or triggers[0].get("enabled") is not True or triggers[0].get("kind", "schedule") != "schedule"
            or triggers[0].get("cron_expression") not in allowed_crons or triggers[0].get("timezone") != "Asia/Shanghai"):
        raise ValueError("Native dispatch trigger changed; preserve it for review")


def schedule_overdue(trigger, now, *, grace=SCHEDULE_GRACE):
    """A manual Run changes last_run_at but never advances the schedule."""
    value = trigger.get("next_run_at")
    if not isinstance(value, str):
        raise ValueError("Missing next scheduled time")
    due = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not due.tzinfo:
        raise ValueError("Ambiguous next scheduled time")
    return now - due >= grace


def scheduled_status(trigger, rows):
    """Match the trigger receipt, never a manual run of the same automation."""
    if not trigger.get("last_fired_at"):
        return None
    fired = datetime.fromisoformat(trigger["last_fired_at"].replace("Z", "+00:00"))
    if not fired.tzinfo:
        raise ValueError("Ambiguous last scheduled time")
    # The Run and trigger receipt can be persisted on opposite sides of a second.
    matches = []
    for row in rows:
        if (row.get("source") == "schedule" and row.get("trigger_id") == trigger["id"]
                and row.get("autopilot_id") == trigger["autopilot_id"]):
            started = datetime.fromisoformat(row["triggered_at"].replace("Z", "+00:00"))
            if started.tzinfo and abs(fired - started) <= timedelta(seconds=1):
                matches.append(row.get("status") or "unknown")
    return matches[0] if len(matches) == 1 else "unknown"


def parse_protection_receipt(raw, expected_scope, *, kind=None):
    """Parse a verified paused CONTROL protection receipt for this installation scope."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    if (not isinstance(record, dict) or record.get("scope") != expected_scope
            or record.get("phase") != "paused"
            or not isinstance(record.get("id"), str) or not record["id"].strip()
            or record.get("kind") not in ("quota", "backlog")
            or (kind is not None and record.get("kind") != kind)):
        return None
    paused = record.get("paused")
    if (not isinstance(paused, list) or not paused
            or not all(isinstance(x, str) and x for x in paused)
            or len(set(paused)) != len(paused)):
        return None
    return record


def refresh_overdue_schedule(api, detail, spec, now, *, allow_legacy=False):
    """Recalculate an expired cursor in place, without triggering a catch-up Run."""
    rule = detail["autopilot"]
    if "filters" in spec or rule["status"] != "active":
        return detail
    validate_schedule(detail["triggers"], spec, allow_legacy=allow_legacy)
    trigger, = detail["triggers"]
    if not trigger.get("next_run_at") or not schedule_overdue(trigger, now):
        return detail
    rid, tid = rule["id"], trigger.get("id")
    cron = trigger.get("cron_expression") if allow_legacy else spec["cron"]
    if not tid or trigger.get("autopilot_id") != rid or not cron:
        raise ValueError("Unverified schedule identity")
    api("autopilot", "trigger-update", rid, tid, "--cron", cron, "--timezone", "Asia/Shanghai")
    fresh = api("autopilot", "get", rid)
    validate_schedule(fresh["triggers"], spec, allow_legacy=allow_legacy)
    updated, = fresh["triggers"]
    if (any(fresh["autopilot"].get(k) != rule.get(k) for k in
            ("id", "workspace_id", "project_id", "status", "created_by_id", "assignee_id", "description", "title"))
            or updated.get("id") != tid or updated.get("autopilot_id") != rid
            or updated.get("cron_expression") != cron
            or schedule_overdue(updated, now, grace=timedelta(0))):
        raise ValueError("Could not confirm new schedule for " + spec["title"])
    return fresh


# Project reports have their own lifecycle, including during a work-window hold.
PROJECT_REPORTS = frozenset({"general_daily", "general_weekly"})


GENERAL_PATROL_LEGACY_CRONS = ("0,30 * * * *", "0 * * * *")

GENERAL_RULES = {
    "general_patrol": ("项目巡检", "0 */4 * * *"),
    "general_daily": ("项目日报", "0 10 * * *"),
    "general_weekly": ("项目周报", "10 10 * * 1"),
    "general_quality": ("质量审计", "15 9 * * *"),
    "general_commits": ("提交监听", None),
    "general_release": ("发版追踪", None),
}

TITLES = {
    **{lane: "mtw:General" + title for lane, (title, _) in GENERAL_RULES.items()},
    "dev": "mtw:Dispatchbot统一派发工单",
    "qa": "mtw:Explorebot探索与提单",
    "qa_handoff": "mtw:Explorebot推进探索会话",
    "scan": "mtw:Scanbot功能扫描",
    "test": "mtw:Testbot生成测试用例",
    "ci": "mtw:Dispatchbot派发Dev修复CI失败",
}


def known_titles(lane, project):
    """Recognize pre-prefix and older project-specific titles only in the target project."""
    title = TITLES[lane]
    names = {title, "mtw-" + title.removeprefix("mtw:")}
    if lane not in ("ci", "test"):
        names.add(title.removeprefix("mtw:"))
    if lane in GENERAL_RULES:
        legacy = "mtw:Generalbot" + GENERAL_RULES[lane][0]
        names.update((legacy, "mtw-" + legacy.removeprefix("mtw:"), legacy.removeprefix("mtw:")))
    if lane == "dev":
        names.update(("Dispatchbot派发Dev处理工单", "mtw-Dispatchbot派发Dev处理工单", "mtw:Dispatchbot派发Dev处理工单"))
        names.update(("Dispatchbot派发Dev开发", "mtw-Dispatchbot派发Dev开发", "mtw:Dispatchbot派发Dev开发"))
        names.update(("Dispatchbot派发Dev", "mtw-Dispatchbot派发Dev", "mtw:Dispatchbot派发Dev"))
        names.update(("派发Devbot自动化", "mtw-派发Devbot自动化", "mtw:派发Devbot自动化"))
        names.update(("Native dispatch " + project, "Dev dispatch " + project))
    elif lane == "qa":
        names.update(("mtw:Dispatchbot派发QA探索提单", "mtw-Dispatchbot派发QA探索提单", "Dispatchbot派发QA探索提单"))
        names.update(("Dispatchbot派发QA提单", "mtw-Dispatchbot派发QA提单", "mtw:Dispatchbot派发QA提单"))
        names.update(("Dispatchbot派发QA", "mtw-Dispatchbot派发QA", "mtw:Dispatchbot派发QA"))
        names.update(("派发QAbot自动化", "mtw-派发QAbot自动化", "mtw:派发QAbot自动化"))
        names.update(("QA intake " + project, "QA dispatch " + project))
    elif lane == "qa_handoff":
        names.update(("mtw:Dispatchbot推进QA会话", "mtw-Dispatchbot推进QA会话", "Dispatchbot推进QA会话"))
    elif lane == "scan":
        names.update(("Scanbot功能扫描自动化", "mtw-Scanbot功能扫描自动化", "mtw:Scanbot功能扫描自动化"))
    elif lane == "test":
        names.update(("mtw-Testbot测试", "mtw:Testbot测试", "mtw-Testbot测试自动化", "mtw:Testbot测试自动化"))
    elif lane == "ci":
        names.update(("mtw-CI失败Dev修复", "mtw:CI失败Dev修复"))
        names.update(("mtw-CI失败修复自动化", "mtw:CI失败修复自动化"))
    return names


def dev_prompt(scope: str) -> str:
    return DISPATCH_TRIGGERS["dev"] + " " + scope + " Execute one bounded native pass using your installed instructions."


def qa_prompt(scope):
    return DISPATCH_TRIGGERS["qa"] + " " + scope + " Dispatch QAbot exploration sessions for bug and optimization (performance, memory, and code quality/simplification) findings and follow their reports using your installed instructions. Business issue delivery runs separately."


def qa_handoff_prompt(scope):
    return DISPATCH_TRIGGERS["qa_handoff"] + " " + scope + " Advance existing QA sessions and recover their handoffs; do not create exploration sessions."


def dispatch_specs(config):
    scope = scope_digest(config)
    return {
        "dev": dict(title=TITLES["dev"],
                    prompt=dev_prompt(scope),
                    cron=f"*/{DEV_INTERVAL_MINUTES} * * * *", legacy_crons=("* * * * *", "*/10 * * * *"), state_key="autopilot_id"),
        "qa": dict(title=TITLES["qa"],
                   prompt=qa_prompt(scope),
                   cron="7,37 * * * *", legacy_crons=("0 */2 * * *", "*/30 * * * *"), state_key="qa_autopilot_id"),
    }


def legacy_qa_handoff_spec(config):
    """Only for validating and retiring legacy qa_handoff schedules (now unified in Dispatchbot)."""
    scope = scope_digest(config)
    return dict(title=TITLES["qa_handoff"], prompt=qa_handoff_prompt(scope),
                cron="*/5 * * * *", state_key="qa_handoff_autopilot_id")


def legacy_ci_spec(config):
    """Only for validating and retiring previously installed CI schedules."""
    return dict(title=TITLES["ci"], cron="5,25,45 * * * *",
              legacy_crons=("2,12,22,32,42,52 * * * *",),
              prompt=LEGACY_CI_TRIGGER + " " + scope_digest(config) +
                     " Inspect only failed push workflows at the target branch tip. Never intake pull request failures.",
              state_key="ci_autopilot_id")


def legacy_scan_spec(config):
    """Only for validating and retiring legacy direct-push Scanbot schedules."""
    return dict(title=TITLES["scan"], cron="20,50 * * * *",
                prompt="MTW_NATIVE_SCAN " + scope_digest(config) +
                       " Scan target branch commit history and refresh .mtw/features for QA.",
                state_key="scan_autopilot_id")


def legacy_test_spec(config):
    """Only for validating and retiring legacy direct-push Testbot schedules."""
    return dict(title=TITLES["test"], cron="13,43 * * * *",
                prompt="MTW_NATIVE_TEST " + scope_digest(config) +
                       " Maintain unit, integration, and Playwright E2E test suites (Planner/Generator/Healer) for the target branch, update .mtw/tests/manifest.json, and file verified bugs.",
                state_key="test_autopilot_id")


GENERAL_EVENT_LANES = ("general_commits", "general_release")
LEGACY_RETIRE_LANES = ("ci", "scan", "test", "qa_handoff", *GENERAL_EVENT_LANES)


def legacy_general_event_spec(config, lane):
    repo = dict(path="repository.full_name", op="equals", value=config["repository"].split("/", 1)[-1])
    if lane == "general_commits":
        event = dict(event="push", conditions=[repo,
                     dict(path="ref", op="equals", value="refs/heads/" + config["branch"]),
                     dict(path="deleted", op="equals", value=False)])
    else:
        event = dict(event="workflow_run", actions=["completed"], conditions=[repo,
                     dict(path="workflow_run.head_branch", op="equals", value=config["branch"])])
    return dict(title=TITLES[lane], cron=None, state_key=lane + "_autopilot_id", filters=[event],
                prompt=f"MTW_NATIVE_{lane.upper()} {scope_digest(config)} {TITLES[lane]}")


def legacy_specs(config):
    return {
        "ci": legacy_ci_spec(config),
        "scan": legacy_scan_spec(config),
        "test": legacy_test_spec(config),
        "qa_handoff": legacy_qa_handoff_spec(config),
        **{lane: legacy_general_event_spec(config, lane) for lane in GENERAL_EVENT_LANES},
    }


def retired_autopilot_ids(state):
    return {
        state[k]
        for k in (f"retired_{lane}_autopilot_id" for lane in LEGACY_RETIRE_LANES)
        if state.get(k)
    }


def rule_specs(config):
    # Unified two-step workflow: all work (including catalog & testcase) flows through
    # Exploration -> Issuebot intake -> Dispatchbot execution (Featurebot / Testcasebot / Devbot).
    specs = dict(dispatch_specs(config))
    if config.get("general_enabled"):
        for lane, (_, cron) in GENERAL_RULES.items():
            if lane in GENERAL_EVENT_LANES:
                continue
            if config.get("general_version", 1) < 2 and lane in ("general_quality", "general_commits", "general_release"):
                continue
            if not cron and not config["repository"].startswith("github.com/"):
                continue
            specs[lane] = dict(title=TITLES[lane], cron=cron, state_key=lane + "_autopilot_id",
                               prompt=f"MTW_NATIVE_{lane.upper()} {scope_digest(config)} {TITLES[lane]}")
            if lane == "general_patrol":
                specs[lane]["legacy_crons"] = GENERAL_PATROL_LEGACY_CRONS
    return specs


def general_rule_assignee(state, lane):
    """Return the pinned agent ID for a Generalbot rule (zero-token patrol runner when configured)."""
    if lane == "general_patrol" and state.get("general_patrol_agent_id"):
        return state["general_patrol_agent_id"]
    return next((n.get("agent_id") for n in state.get("agents", []) if n.get("role") == "Generalbot"), None)


def general_rule_matches(state, lane, rule):
    """Read-only reports and lifecycle operations share the same pinned identity."""
    spec = rule_specs(state).get(lane) or legacy_specs(state).get(lane)
    agent = general_rule_assignee(state, lane)
    rid = (state.get(spec["state_key"]) or state.get("retired_" + spec["state_key"])) if spec else None
    if not spec or not agent or not rid:
        return False
    expected = dict(id=rid, workspace_id=state["workspace"], project_id=state["project"],
                    execution_mode="run_only", assignee_type="agent", assignee_id=agent, created_by_type="member",
                    created_by_id=state["owner"], description=spec["prompt"], title=spec["title"])
    return all(rule.get(k) == v for k, v in expected.items())


def discover_dispatcher(config, members, agents, api):
    """Pin both schedules to a visible Dispatch and an independently trusted member."""
    listing = api("autopilot", "list")
    rules = listing["autopilots"]
    if listing.get("total", len(rules)) != len(rules):
        raise ValueError("派单规则列表不完整，无法自动授权")
    schedules = {}
    schedules_agents = {}
    principals = set()
    specs = dispatch_specs(config)
    for lane, spec in specs.items():
        names = known_titles(lane, config["project"])
        prefix = spec["prompt"].split(" ", 1)[0] + " "
        matches = [a for a in rules if a.get("project_id") == config["project"]
                   and (a.get("title") in names or (a.get("description") or "").startswith(prefix))]
        if len(matches) > 1:
            raise ValueError("项目有重复派单入口，无法自动授权")
        if not matches:
            continue
        rule = matches[0]
        # A name alone (e.g. an old installation) never confers access.
        if not rule.get("description") and rule.get("title") != spec["title"]:
            continue
        if (rule.get("workspace_id") != config["workspace"] or rule.get("description") != spec["prompt"]
                or rule.get("execution_mode") != "run_only" or rule.get("status") not in {"active", "paused"}
                or rule.get("assignee_type") != "agent" or not rule.get("assignee_id")
                or rule.get("created_by_type") != "member" or not rule.get("created_by_id") or not rule.get("id")):
            raise ValueError("派单规则身份或仓库、分支范围不匹配，无法自动授权")
        detail = api("autopilot", "get", rule["id"])
        keys = ("id", "workspace_id", "project_id", "description", "execution_mode", "assignee_type",
                "assignee_id", "created_by_type", "created_by_id")
        if any(detail["autopilot"].get(k) != rule[k] for k in keys):
            raise ValueError("派单规则身份已变化，无法自动授权")
        triggers = detail["triggers"]
        if len(triggers) != 1 or triggers[0].get("kind") != "schedule" or not triggers[0].get("id"):
            raise ValueError("无法唯一确认派单定时触发器，无法自动授权")
        trigger = triggers[0]
        # CLI 0.16 omits trigger creator fields. The installer creates the rule
        # and its schedule under one account. Reject contrary evidence.
        creator = rule["created_by_id"]
        if (trigger.get("created_by_type", "member") != "member"
                or trigger.get("created_by_id", creator) != creator):
            raise ValueError("派单规则与触发器创建者不一致，无法自动授权")
        schedules[lane] = [rule["id"], trigger["id"]]
        schedules_agents[lane] = (rule["assignee_id"], creator)
        principals.add((rule["assignee_id"], creator))
    if not schedules:
        return None
    accounts = {acct for _, acct in principals}
    if set(schedules) != set(specs) or len(accounts) != 1:
        raise ValueError("QA 和 Dev 派单入口不完整或身份不一致，无法自动授权")
    account = accounts.pop()
    dev_agent_id = next((aid for lane_key, (aid, _) in schedules_agents.items() if lane_key == "dev"), None)
    qa_agents = {aid for lane_key, (aid, _) in schedules_agents.items() if lane_key in ("qa", "qa_handoff")}
    if len(qa_agents) != 1 or not dev_agent_id:
        raise ValueError("QA 和 Dev 派单入口不完整或身份不一致，无法自动授权")
    explore_agent_id = qa_agents.pop()
    member = next((m for m in members if m["id"] == account), None)
    if not member or member.get("role") == "guest":
        raise ValueError("派发账号不是有效的工作区成员，无法自动授权")
    visible = next((a for a in agents if a["id"] == dev_agent_id), None)
    if not visible:
        print("无法核实私有 Dispatch 的归属和范围。核实账号后可用 --allow-dispatcher 明确授权。")
        return None
    hydrate_instructions([visible], api)
    if visible.get("owner_id") != account or not matches_scope(config, visible, "dispatch"):
        raise ValueError("Dispatch 归属或项目范围不匹配，无法自动授权")
    if explore_agent_id != dev_agent_id:
        exp_visible = next((a for a in agents if a["id"] == explore_agent_id), None)
        if not exp_visible:
            print("无法核实私有 Explore 的归属和范围。核实账号后可用 --allow-dispatcher 明确授权。")
            return None
        if exp_visible.get("owner_id") != account or not matches_scope(config, exp_visible, "explore"):
            raise ValueError("Explore 归属或项目范围不匹配，无法自动授权")
    if member.get("role") not in {"admin", "owner"}:
        print("派单账号不是工作区管理员或所有者，不自动授权。")
        return None
    return dict(account=account, agent_id=dev_agent_id, explore_agent_id=explore_agent_id, schedules=schedules)


def known_prompts(lane, config):
    """Recognize exact prompts plus legacy Generalbot titles in General prompts."""
    if lane in LEGACY_RETIRE_LANES and lane not in GENERAL_EVENT_LANES:
        return {legacy_specs(config)[lane]["prompt"]}
    spec = rule_specs(config).get(lane) or legacy_specs(config).get(lane)
    if not spec:
        return set()
    prompts = {spec["prompt"]}
    if lane in GENERAL_RULES:
        prompts.add(f"MTW_NATIVE_{lane.upper()} {scope_digest(config)} mtw:Generalbot{GENERAL_RULES[lane][0]}")
    return prompts


def reconcile_triggers(api, ap_id, spec, triggers, *, force=False, checkpoint=None, expected_rule=None):
    def begin_change(expected):
        if checkpoint is not None:
            checkpoint.record_mutation(ap_id, expected=expected)

    def add_expectation():
        if "filters" in spec:
            return {"trigger_add": {"kind": "webhook", "event_filters": spec["filters"], "enabled": True}}
        return {"trigger_add": {"kind": "schedule", "cron_expression": spec["cron"],
                                "timezone": "Asia/Shanghai", "enabled": True}}

    def confirm_change(*, removed=None, updated=None, values=None, added=False):
        if checkpoint is None:
            return
        with multica_api.uncached_reads():
            detail = api("autopilot", "get", ap_id)
        current, rows = detail["autopilot"], detail["triggers"]
        if expected_rule is not None and any(current.get(key) != expected_rule.get(key) for key in (
                "id", "workspace_id", "project_id", "title", "description", "execution_mode",
                "assignee_id", "assignee_type", "created_by_type", "created_by_id")):
            raise ValueError("Native Autopilot identity changed during trigger update")
        if removed is not None and any(row.get("id") == removed for row in rows):
            raise ValueError("Native trigger deletion was not confirmed")
        if updated is not None:
            found = [row for row in rows if row.get("id") == updated]
            if len(found) != 1 or any(found[0].get(key) != value for key, value in values.items()):
                raise ValueError("Native trigger update was not confirmed")
        if added:
            validate_schedule(rows, spec)
        if current.get("status") == "paused":
            checkpoint.record_pause(ap_id, detail)

    if not force:
        if not triggers:
            begin_change(add_expectation())
            add_trigger(api, ap_id, spec)
            confirm_change(added=True)
            triggers = api("autopilot", "get", ap_id)["triggers"]
        elif ("filters" not in spec and len(triggers) == 1 and triggers[0]["enabled"]
              and triggers[0]["timezone"] == "Asia/Shanghai"
              and triggers[0]["cron_expression"] in (
                  spec.get("legacy_crons") or ((spec["legacy_cron"],) if "legacy_cron" in spec else ())
              )):
            begin_change({"trigger_update": {"id": triggers[0]["id"], "cron_expression": spec["cron"]}})
            api("autopilot", "trigger-update", ap_id, triggers[0]["id"], "--cron", spec["cron"])
            confirm_change(updated=triggers[0]["id"], values={"cron_expression": spec["cron"]})
            triggers = api("autopilot", "get", ap_id)["triggers"]
        validate_schedule(triggers, spec)
        return triggers
    kind = "webhook" if "filters" in spec else "schedule"
    matching = [t for t in (triggers or []) if isinstance(t, dict) and t.get("kind", "schedule") == kind]
    keep = matching[0] if matching else None
    mutated = False
    for t in triggers or []:
        if not keep or t.get("id") != keep.get("id"):
            begin_change({"trigger_delete": t["id"]})
            api("autopilot", "trigger-delete", ap_id, t["id"])
            confirm_change(removed=t["id"])
            mutated = True
    if not keep:
        begin_change(add_expectation())
        add_trigger(api, ap_id, spec)
        confirm_change(added=True)
        mutated = True
    elif kind == "webhook":
        if keep.get("event_filters") != spec["filters"] or keep.get("enabled") is not True:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "filters.json"
                path.write_text(json.dumps(spec["filters"]), encoding="utf8")
                begin_change({"trigger_update": {"id": keep["id"], "event_filters": spec["filters"], "enabled": True}})
                api("autopilot", "trigger-update", ap_id, keep["id"], "--event-filters-file", str(path), "--enabled")
            confirm_change(updated=keep["id"], values={"event_filters": spec["filters"], "enabled": True})
            mutated = True
    else:
        if (keep.get("cron_expression") != spec["cron"]
                or keep.get("timezone") != "Asia/Shanghai"
                or keep.get("enabled") is not True):
            begin_change({"trigger_update": {"id": keep["id"], "cron_expression": spec["cron"],
                                              "timezone": "Asia/Shanghai", "enabled": True}})
            api("autopilot", "trigger-update", ap_id, keep["id"],
                "--cron", spec["cron"], "--timezone", "Asia/Shanghai", "--enabled")
            confirm_change(updated=keep["id"], values={"cron_expression": spec["cron"], "timezone": "Asia/Shanghai", "enabled": True})
            mutated = True
    fresh = api("autopilot", "get", ap_id)["triggers"] if mutated else list(triggers or [])
    validate_schedule(fresh, spec)
    return fresh


def _load_rsi_binding(home, filename, config, old, *, label, require_self_hosting=False, expected_dev_ap=None):
    """Load and scope-validate an optional RSI binding file under home."""
    path = Path(home) / filename
    if not (path.is_symlink() or path.exists()):
        return None
    if path.resolve() != path or not path.is_file():
        raise ValueError(f"{label}路径异常")
    binding = load(path)
    if (
        (require_self_hosting and (
            config.get("repository") != "github.com/raptoravis/team-workflow" or config.get("branch") != "rsi"
        ))
        or binding.get("scope") != scope_digest(config)
        or any(binding.get(k) != config.get(k) for k in ("workspace", "project", "owner", "repository", "branch", "set_id"))
        or binding.get("control_issue") != old.get("control_issue")
        or (expected_dev_ap is not None and binding.get("autopilot_id") != expected_dev_ap)
    ):
        raise ValueError(f"{label}与当前套件不一致")
    return binding


def _finished_account_check(rule, config, native, api):
    """Recognize the legacy, projectless Codex connectivity check on a pinned MTW agent."""
    if ("project_id" not in rule or rule["project_id"] is not None or not rule.get("id")
            or not re.fullmatch(r"Codex account verification [0-9]{4}-[0-9]{2}-[0-9]{2}", rule.get("title") or "")
            or rule.get("status") != "paused" or rule.get("execution_mode") != "run_only"
            or rule.get("workspace_id") != config["workspace"] or rule.get("created_by_type") != "member"
            or rule.get("created_by_id") != config["owner"] or rule.get("assignee_type") != "agent"
            or any(native.get(k) != config[k] for k in ("workspace", "project", "owner"))
            or not rule.get("updated_at")):
        return False
    description = rule.get("description") or ""
    if not all(marker in description for marker in ("账户连通性测试", "只需文本回答", "不要使用任何工具")):
        return False
    aid = rule.get("assignee_id")
    if not aid or not any(n.get("agent_id") == aid and n.get("engine") == "codex"
                          for n in native.get("agents", [])):
        return False
    agent = api("agent", "get", aid)
    if (agent.get("id") != aid or agent.get("workspace_id") != config["workspace"]
            or agent.get("owner_id") != config["owner"] or agent.get("archived_at")):
        return False
    detail = api("autopilot", "get", rule["id"])
    live = detail["autopilot"]
    fields = ("id", "workspace_id", "project_id", "created_by_type", "created_by_id", "title", "description",
              "assignee_type", "assignee_id", "execution_mode", "status", "updated_at", "last_run_at")
    if (not admin_owned(live, config["owner"]) or any(k not in live or live[k] != rule.get(k) for k in fields)
            or detail.get("triggers") != [] or detail.get("collaborators") != [] or live.get("subscribers") != []):
        return False
    runs = execution_history(api, rule["id"])
    return bool(runs) and all(r.get("source") == "manual" and not r.get("trigger_id")
                              and r.get("status") in TERMINAL for r in runs)


def _delete_extra_autopilot(extra, state, api):
    with multica_api.uncached_reads():
        if extra.get("project_id") != state["project"]:
            if not _finished_account_check(extra, state, state, api):
                raise ValueError("账户验证自动化已变化，取消删除：" + extra["id"])
        else:
            detail = api("autopilot", "get", extra["id"])
            live = detail["autopilot"]
            if (not admin_owned(live, state["owner"]) or live.get("created_by_type") != "member"
                    or live.get("created_by_id") != state["owner"] or live.get("project_id") != state["project"]
                    or live.get("workspace_id") != state["workspace"] or detail.get("collaborators")
                    or live.get("subscribers") or any(live.get(k) != extra.get(k)
                        for k in ("id", "title", "description", "assignee_id", "updated_at"))):
                raise ValueError("自动化归属或共享设置已变化，取消删除")
            check_trigger_owners(detail.get("triggers") or [], state["owner"], extra["id"])
            if execution_history(api, extra["id"]):
                print("Keep extra autopilot with execution history", extra["id"])
                return False
    api("autopilot", "delete", extra["id"], json_output=False)
    return True


def extra_autopilots(home, config, old, plans, api, *, watchdog_id=None):
    """Find this installation's extra project rules and retired workspace account checks."""
    path = Path(home) / "resources.json"
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected resource ledger")
    ledger = load(path) if path.is_file() else {}
    if ledger and (ledger.get("pending") or any(ledger.get(k) != config.get(k) for k in SCOPE)):
        raise ValueError("自动化创建记录与本套管理员不符，取消清理")
    recorded_ids = {e["id"] for e in ledger.get("created", []) if e.get("kind") == "autopilot" and e.get("id")}
    for k in (f"retired_{lane}_autopilot_id" for lane in LEGACY_RETIRE_LANES):
        if old.get(k):
            recorded_ids.add(old[k])
    keep_ids = {plan["id"] for plan in plans.values() if plan.get("id")}
    if watchdog_id:
        keep_ids.add(watchdog_id)
    # The RSI controllers own separate rules, including while grants are paused.
    promote_binding = _load_rsi_binding(
        home, "rsi-promote-binding.json", config, old,
        label="RSI 自动晋升绑定", require_self_hosting=True,
    )
    if promote_binding and promote_binding.get("autopilot"):
        keep_ids.add(promote_binding["autopilot"])
    expected_dev_ap = (plans.get("dev") or {}).get("id") or old.get("autopilot_id")
    project_rsi = _load_rsi_binding(
        home, "project-rsi-binding.json", config, old,
        label="项目 RSI 绑定", expected_dev_ap=expected_dev_ap,
    )
    if project_rsi:
        if project_rsi.get("autopilot"):
            keep_ids.add(project_rsi["autopilot"])
        engineer = project_rsi.get("engineer")
        if isinstance(engineer, dict) and engineer.get("rule"):
            keep_ids.add(engineer["rule"])
    listing = api("autopilot", "list")
    listed = listing["autopilots"]
    if listing.get("total", len(listed)) != len(listed):
        raise ValueError("Incomplete Autopilot inventory")
    extras = []
    from project_rsi_cases import TITLE as repair_title
    from project_rsi_runtime import TITLE as rsi_title
    for ap in listed:
        aid = ap.get("id")
        if not aid or aid in keep_ids:
            continue
        if ap.get("workspace_id") != config["workspace"]:
            continue
        if (ap.get("created_by_type") != "member" or ap.get("created_by_id") != config["owner"]
                or not admin_owned(ap, config["owner"])):
            continue
        if ap.get("project_id") != config["project"]:
            if _finished_account_check(ap, config, old, api):
                extras.append(ap)
            continue
        title = ap.get("title") or ""
        desc = ap.get("description") or ""
        if title in (rsi_title, repair_title) or desc.startswith(("MTW_PROJECT_RSI ", "MTW_PROJECT_RSI_REPAIR ")):
            raise ValueError("存在未绑定的 RSI 规则，请先核对本项目的管理员缓存")
        if aid in recorded_ids and not ap.get("subscribers") and not ap.get("collaborators"):
            with multica_api.uncached_reads():
                history = execution_history(api, aid)
            if history:
                print("Keep extra autopilot with execution history", aid,
                      "unfinished=" + str(sum(row.get("status") not in TERMINAL for row in history)))
            else:
                extras.append(ap)
    return sorted(extras, key=lambda a: (a.get("title") or "", a["id"]))


def plan_rules(home, config, old, api, *, force=False):
    """Resolve exact IDs, rejecting unknown names and repurposed recorded resources."""
    path = Path(home) / "resources.json"
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected resource ledger")
    ledger = load(path) if path.exists() else {}
    if ledger and any(ledger.get(k) != config[k] for k in SCOPE):
        raise ValueError("Resource ledger belongs to another installation")
    listing = api("autopilot", "list")
    listed = listing["autopilots"]
    if listing.get("total", len(listed)) != len(listed):
        raise ValueError("Incomplete Autopilot inventory")
    dispatcher = next((a.get("agent_id") for a in old.get("agents", [])), None)
    explorer = next((a.get("agent_id") for a in old.get("agents", []) if a.get("role") == "Explorebot"), None)
    scanner = next((a.get("agent_id") for a in old.get("agents", []) if a.get("role") in ("Featurebot", "Scanbot")), None)
    test_agent = next((a.get("agent_id") for a in old.get("agents", []) if a.get("role") in ("Testcasebot", "Testbot")), None)
    general_agent = next((a.get("agent_id") for a in old.get("agents", []) if a.get("role") == "Generalbot"), None)
    patrol_agent = old.get("general_patrol_agent_id") or config.get("general_patrol_agent_id")
    plans = {}
    for lane, spec in dict(rule_specs(config), **legacy_specs(config)).items():
        names = known_titles(lane, config["project"])
        records = [e for e in ledger.get("created", [])
                   if e["kind"] == "autopilot" and e["name"] in names]
        ids = {e["id"] for e in records}
        if old.get(spec["state_key"]):
            ids.add(old[spec["state_key"]])
        retired_key = f"retired_{lane}_autopilot_id"
        retired = old.get(retired_key) if lane in LEGACY_RETIRE_LANES else None
        if retired:
            ids.add(retired)
        if len(ids) > 1:
            raise ValueError("Multiple recorded native rules; review exact IDs")
        pinned = next(iter(ids), None)
        prefix = spec["prompt"].split(" ", 1)[0] + " "
        if any(a.get("project_id") == config["project"] and a["id"] != pinned
               and (a.get("title") in names or (a.get("description") or "").startswith(prefix))
               and not (force and pinned and a.get("created_by_type") == "member" and a.get("created_by_id") == config["owner"])
               for a in listed):
            raise ValueError("A native dispatcher already owns this project; reuse its recorded identity")
        if lane in LEGACY_RETIRE_LANES and not pinned:
            continue
        record = next((e for e in records if e["id"] == pinned), None)
        plans[lane] = dict(spec=spec, id=pinned, record=record, data=None)

    details = parallel_reads({
        lane: lambda rid=plan["id"]: api("autopilot", "get", rid)
        for lane, plan in plans.items() if plan["id"]
    })
    for lane, data in details.items():
        plan = plans[lane]
        spec, pinned, record = plan["spec"], plan["id"], plan["record"]
        names = known_titles(lane, config["project"])
        assignee = (general_agent if lane in GENERAL_RULES
                    else (explorer or dispatcher) if lane in ("qa", "qa_handoff")
                    else scanner if lane == "scan"
                    else test_agent if lane == "test" else dispatcher)
        accepted_assignees = {
            a for a in (
                (patrol_agent, general_agent) if lane == "general_patrol"
                else (explorer, dispatcher) if lane in ("qa", "qa_handoff")
                else (assignee,)
            ) if a
        }
        if not data:
            raise ValueError("Missing recorded native Autopilot: " + lane)
        ap = data["autopilot"]
        if (ap.get("id") != pinned or ap.get("project_id") != config["project"]
                or ap.get("execution_mode") != "run_only" or ap.get("status") not in {"active", "paused"}):
            raise ValueError("Native Autopilot identity changed")
        if (ap.get("created_by_type") != "member" or ap.get("created_by_id") != config["owner"]
                or not admin_owned(ap, config["owner"])):
            raise ValueError("Native Autopilot owner changed; only the original administrator may update")
        check_trigger_owners(data.get("triggers") or [], config["owner"], pinned)
        prompts = known_prompts(lane, config)
        same_target = (ap.get("description") in prompts and bool(accepted_assignees)
                       and ap.get("assignee_id") in accepted_assignees and ap.get("assignee_type", "agent") == "agent")
        desired = ap.get("title") == spec["title"] and same_target
        if not force:
            if lane in GENERAL_RULES and data["triggers"]:
                validate_schedule(data["triggers"], spec, allow_legacy=True)
            if lane in GENERAL_RULES and (not same_target or ap.get("title") not in names):
                raise ValueError("Native Generalbot Autopilot identity changed")
            if lane == "scan" and (not same_target or ap.get("title") not in names):
                raise ValueError("Native Scanbot Autopilot identity changed")
            if lane == "test" and (not same_target or ap.get("title") not in names):
                raise ValueError("Native Testbot Autopilot identity changed")
            if lane == "ci" and (not same_target or ap.get("title") not in names):
                raise ValueError("Native CI repair Autopilot identity changed")
        recorded = (record and ap.get("title") == record["name"]
                    and all(ap.get(k) == v for k, v in record["details"].items()))
        # Exact referenced IDs can retain known older display names; they
        # must still match this lane's scope prompt and Dispatcher identity.
        retired_key = f"retired_{lane}_autopilot_id"
        pinned_identity = (
            (old.get(spec["state_key"]) == pinned or (lane in LEGACY_RETIRE_LANES and old.get(retired_key) == pinned))
            and (force or (ap.get("title") in names and same_target))
        )
        if not (desired or recorded or pinned_identity):
            raise ValueError("Native Autopilot identity changed; do not adopt a repurposed rule")
        plan["data"] = data
    for retired_lane in LEGACY_RETIRE_LANES:
        rkey = f"retired_{retired_lane}_autopilot_id"
        if old.get(rkey) and retired_lane in plans:
            if not force:
                if plans[retired_lane]["data"]["autopilot"]["status"] != "paused":
                    raise ValueError(f"Retired {retired_lane} automation is active; pause it before continuing")
                del plans[retired_lane]
            else:
                plans.pop(retired_lane, None)
    return plans


def revise_record(ledger, prior, name, details):
    """Checkpoint an owned rule only after its exact new identity was read back."""
    if prior is None:
        return  # Referenced resources are not retroactively claimed as created.
    data = load(ledger.path)
    if any(data.get(k) != v for k, v in ledger.scope.items()):
        raise ValueError("Resource ledger identity changed")
    current = next((e for e in data["created"] if e["kind"] == "autopilot" and e["id"] == prior["id"]), None)
    if current != prior:
        raise ValueError("Recorded Autopilot identity changed")
    current.update(name=name, details=details)
    save(ledger.path, data)


def prepare_legacy_run_fence(home, state, plans, api):
    """Fence only old schedulers without shared locking; never wait for their Runs."""
    saved = state.get("legacy_run_fence", (state.get("embedded") or {}).get("legacy_run_fence", []))
    if (not isinstance(saved, list) or any(
            not isinstance(row, dict) or set(row) != {"autopilot_id", "run_ids"}
            or not isinstance(row["autopilot_id"], str) or not row["autopilot_id"]
            or not isinstance(row["run_ids"], list) or not row["run_ids"]
            or any(not isinstance(rid, str) or not rid for rid in row["run_ids"])
            for row in saved)):
        raise ValueError("Invalid legacy Run migration fence")
    fence = {}
    for row in saved:
        fence.setdefault(row["autopilot_id"], set()).update(row["run_ids"])
    has_shared_lock = bool(state.get("qa_handoff_autopilot_id")
                           or state.get("retired_qa_handoff_autopilot_id")
                           or (state.get("embedded") or {}).get("unified_intake"))
    lanes = set(LEGACY_RETIRE_LANES)
    if not has_shared_lock:
        lanes.update(("dev", "qa"))
    record = active_checkpoint(home)
    for lane in sorted(lanes):
        plan = plans.get(lane)
        if not plan or not plan.get("data"):
            continue
        rid = plan["id"]
        with multica_api.uncached_reads():
            detail = api("autopilot", "get", rid)
            ap = detail["autopilot"]
            expected = plan["data"]["autopilot"]
            if any(ap.get(k) != expected.get(k) for k in (
                    "id", "workspace_id", "project_id", "title", "description", "execution_mode",
                    "assignee_id", "assignee_type", "created_by_type", "created_by_id")):
                raise ValueError("Legacy Autopilot identity changed before migration")
            if ap.get("status") == "active":
                state["paused_for_update_ids"] = sorted(set(state.get("paused_for_update_ids", [])) | {rid})
                save(Path(home) / "native.json", state)
                if record is not None:
                    record.record_pause(rid, detail)
                api("autopilot", "update", rid, "--status", "paused")
                detail = api("autopilot", "get", rid)
                if record is not None:
                    record.record_pause(rid, detail)
            if detail["autopilot"].get("status") != "paused":
                raise ValueError("Legacy Autopilot pause was not confirmed")
            rows = execution_history(api, rid)
        active = {row["id"] for row in rows if row.get("status") not in TERMINAL}
        if active:
            fence.setdefault(rid, set()).update(active)
    if fence:
        state["legacy_run_fence"] = [dict(autopilot_id=rid, run_ids=sorted(ids))
                                     for rid, ids in sorted(fence.items())]
        save(Path(home) / "native.json", state)


def retire_ci_rule(plan, api, *, allow_running=False):
    """Preserve execution history. Never resume this rule with Dev or a work window."""
    rid = plan["id"]
    expected = plan["data"]["autopilot"]

    def status():
        current = api("autopilot", "get", rid)["autopilot"]
        if any(current.get(k) != expected.get(k) for k in (
            "id", "workspace_id", "project_id", "title", "description", "execution_mode",
            "assignee_id", "assignee_type", "created_by_type", "created_by_id"
        )):
            raise ValueError("CI repair Autopilot identity changed after preview")
        return current["status"]

    if status() == "active":
        api("autopilot", "update", rid, "--status", "paused")
    if status() != "paused" or (not allow_running and any(r["status"] not in TERMINAL for r in execution_history(api, rid))):
        raise ValueError("CI repair Autopilot is still active or has unfinished runs")
    return rid


def install_rules(home, state, old, plans, dispatcher, scanner, ledger, api, *, quota_blocked=False, resume=False,
                  transfer=None, explore_agent=None, test_agent=None, general_agent=None, force=False, extras=(),
                  protection_receipt=None, resumed_rules=None):
    """Migrate in place, preserve each pause, and enable only after all rules validate."""
    if transfer is not None:
        raise ValueError("禁止通过移交记录接管自动化")
    if resume:
        allowed = {plans["qa"]["id"]}
        if set(old.get("activation", {}).get("paused_qa_autopilot_ids", [])) - allowed:
            raise ValueError("Quota-paused QA rule identity changed; do not resume it")
    quota_receipt = parse_protection_receipt(protection_receipt, scope_digest(state), kind="quota")
    activation = old.get("activation", {})
    resume_ids = set(activation.get("paused_qa_autopilot_ids", [])) if activation.get("status") == "quota_blocked" else set()
    if resume and quota_receipt:
        known_plan_ids = {p["id"] for p in plans.values() if p.get("id")}
        retired_ids = retired_autopilot_ids(old) | {
            plans[lane]["id"] for lane in LEGACY_RETIRE_LANES if lane in plans and plans[lane].get("id")
        }
        receipt_ids = {rid for rid in quota_receipt["paused"] if rid not in retired_ids}
        if receipt_ids - known_plan_ids:
            raise ValueError("Quota-paused rule identity changed; do not resume it")
        report_plan_ids = {p["id"] for lane, p in plans.items() if lane in PROJECT_REPORTS and p.get("id")}
        resume_ids.update(receipt_ids - report_plan_ids)
    if activation.get("status") == "quota_blocked":
        # Legacy quota records implicitly paused Dev. Explicit None means a manual pause.
        dev_id = activation.get("paused_dispatch_autopilot_id", old.get("autopilot_id"))
        if dev_id:
            if dev_id != plans["dev"]["id"]:
                raise ValueError("Quota-paused Dev rule identity changed")
            resume_ids.add(dev_id)
        for lane in ("qa_handoff", "scan", "test", *GENERAL_RULES):
            paused_id = activation.get(f"paused_{lane}_autopilot_id")
            if paused_id:
                if lane in LEGACY_RETIRE_LANES:
                    continue
                if lane not in plans or paused_id != plans[lane]["id"]:
                    raise ValueError(f"Quota-paused {lane} rule identity changed")
                resume_ids.add(paused_id)
    effective_hold = (
        None if (resume and quota_receipt is not None and old.get("operator_hold") == "protection")
        else old.get("operator_hold")
    )
    for retired_lane in LEGACY_RETIRE_LANES:
        if retired_lane in plans:
            state[f"retired_{retired_lane}_autopilot_id"] = retire_ci_rule(plans[retired_lane], api, allow_running=force)
            state.pop(plans[retired_lane]["spec"]["state_key"], None)
            plans = {lane: plan for lane, plan in plans.items() if lane != retired_lane}
            save(Path(home) / "native.json", state)
    state_lock = threading.Lock()
    refreshed_existing = parallel_reads({
        lane: lambda rid=plan["id"]: api("autopilot", "get", rid)
        for lane, plan in plans.items() if plan["data"]
    })
    for lane, fresh in refreshed_existing.items():
        data = plans[lane]["data"]
        if any(fresh["autopilot"].get(k) != data["autopilot"].get(k)
               for k in ("id", "project_id", "title", "description", "assignee_id", "execution_mode",
                         "created_by_type", "created_by_id")):
            raise ValueError("Native Autopilot identity changed after preview")

    prepared = {}
    specs = {}
    update_pauses = set(old.get("paused_for_update_ids", []))
    if old.get("paused_for_update"):
        update_pauses.add(old.get("autopilot_id"))

    def _prepare_one(lane, plan, data):
        spec = plan["spec"]
        initial = data["autopilot"]["status"] if data else None
        assignee = (general_rule_assignee(state, lane) if lane in GENERAL_RULES
                    else (explore_agent or dispatcher) if lane in ("qa", "qa_handoff")
                    else scanner if lane == "scan"
                    else test_agent if lane == "test" else dispatcher)
        if not assignee:
            raise ValueError("Missing Autopilot agent for " + lane)
        desired = dict(assignee_id=assignee, description=spec["prompt"], execution_mode="run_only")
        if data is None:
            with state_lock:
                ledger.begin("autopilot", spec["title"], **desired)
            result = api("autopilot", "create", "--title", spec["title"], "--description", spec["prompt"],
                         "--project", state["project"], "--mode", "run_only", "--agent", assignee)
            ap_id = result.get("autopilot", result)["id"]
            with state_lock:
                ledger.record("autopilot", ap_id, spec["title"], **desired)
            data = api("autopilot", "get", ap_id)
        else:
            ap_id = plan["id"]
        ap = data["autopilot"]
        if (ap.get("id") != ap_id or ap.get("project_id") != state["project"]
                or ap.get("created_by_type") != "member" or ap.get("created_by_id") != state["owner"]
                or not admin_owned(ap, state["owner"], workspace=state["workspace"])):
            raise ValueError("Native Autopilot owner changed")
        check_trigger_owners(data["triggers"], state["owner"], ap_id)
        target_changed = any(ap.get(k) != v for k, v in desired.items())
        changed = ap.get("title") != spec["title"] or target_changed
        triggers = data["triggers"]
        with state_lock:
            state[spec["state_key"]] = ap_id
            if initial in (None, "active") and (not quota_blocked or lane in PROJECT_REPORTS):
                state["paused_for_update_ids"] = sorted(set(state.get("paused_for_update_ids", [])) | {ap_id})
            save(Path(home) / "native.json", state)
        if plan["data"] is None or changed or not triggers or force:
            record = active_checkpoint(home)
            if ap["status"] == "active":
                if record is not None:
                    record.record_pause(ap_id, data)
                api("autopilot", "update", ap_id, "--status", "paused")
                if record is not None:
                    with multica_api.uncached_reads():
                        record.record_pause(ap_id, api("autopilot", "get", ap_id))
            if target_changed:
                if record is not None:
                    record.record_mutation(ap_id, expected={"rule": dict(desired, title=spec["title"])})
                api("autopilot", "update", ap_id, "--title", spec["title"], "--description", spec["prompt"],
                    "--agent", assignee, "--mode", "run_only")
            elif changed:
                if record is not None:
                    record.record_mutation(ap_id, expected={"rule": {"title": spec["title"]}})
                api("autopilot", "update", ap_id, "--title", spec["title"])
            data = api("autopilot", "get", ap_id)
            ap, triggers = data["autopilot"], data["triggers"]
        if ap.get("created_by_id") != state["owner"] or ap.get("created_by_type") != "member":
            raise ValueError("Native Autopilot owner changed")
        if (ap.get("id") != ap_id or ap.get("project_id") != state["project"]
                or ap.get("title") != spec["title"] or any(ap.get(k) != v for k, v in desired.items())):
            raise ValueError("Native Autopilot update was not confirmed")
        record = active_checkpoint(home)
        if record is not None and ap.get("status") == "paused":
            record.record_pause(ap_id, data)
        if plan["record"] and (plan["record"]["name"] != spec["title"] or plan["record"]["details"] != desired):
            with state_lock:
                revise_record(ledger, plan["record"], spec["title"], desired)
        if not triggers:
            if ap.get("status") != "paused":
                raise ValueError("Autopilot pause was not confirmed before scheduling")
        check_trigger_owners(triggers, state["owner"], ap_id)
        triggers = reconcile_triggers(api, ap_id, spec, triggers, force=force,
                                      checkpoint=active_checkpoint(home), expected_rule=ap)
        enable = initial in (None, "active") or ap_id in update_pauses
        if lane not in PROJECT_REPORTS:
            enable = not quota_blocked and not effective_hold and (enable or (resume and ap_id in resume_ids))
        resumed_from_pause = bool(resume and lane not in PROJECT_REPORTS and ap_id in resume_ids and initial == "paused")
        return (lane, ap_id, enable, resumed_from_pause, dict(desired, title=spec["title"], project_id=state["project"]), spec)

    existing_jobs = {}
    for lane, plan in plans.items():
        if plan["data"]:
            fresh = refreshed_existing[lane]
            existing_jobs[lane] = lambda _l=lane, _p=plan, _f=fresh: _prepare_one(_l, _p, _f)
        else:
            res = _prepare_one(lane, plan, None)
            prepared[lane] = res[:5]
            specs[res[1]] = res[5]
    if existing_jobs:
        for lane, res in parallel_calls(existing_jobs).items():
            prepared[lane] = res[:5]
            specs[res[1]] = res[5]
    save(Path(home) / "native.json", state)
    prepared_list = [prepared[lane] for lane in plans]

    def matches(ap_id, current, expected):
        return current.get("id") == ap_id and all(current.get(k) == v for k, v in expected.items())
    try:
        # Validate the whole set before activating any entry, then activate in parallel.
        confirmed_details = parallel_reads({
            ap_id: lambda rid=ap_id: api("autopilot", "get", rid)
            for _, ap_id, _, _, _ in prepared_list
        })
        for _, ap_id, _, _, expected in prepared_list:
            current = confirmed_details[ap_id]["autopilot"]
            if not matches(ap_id, current, expected):
                raise ValueError("Native Autopilot identity changed before activation")

        def _activate_one(lane, ap_id, enable, resumed_from_pause, expected, *, recheck=False):
            detail = api("autopilot", "get", ap_id) if recheck else confirmed_details[ap_id]
            current = detail["autopilot"]
            if recheck and not matches(ap_id, current, expected):
                raise ValueError("Native Autopilot identity changed before activation")
            status = "active" if enable else "paused"
            if current["status"] != status:
                api("autopilot", "update", ap_id, "--status", status)
                detail = api("autopilot", "get", ap_id)
                saved = detail["autopilot"]
                if not matches(ap_id, saved, expected) or saved.get("status") != status:
                    raise ValueError("Native Autopilot activation not confirmed")
            if enable:
                refresh_overdue_schedule(api, detail, specs[ap_id], datetime.now(timezone.utc))
                if resumed_rules is not None and resumed_from_pause:
                    with state_lock:
                        resumed_rules[lane] = ap_id

        if multica_api.is_real_cli(api) and current_session() is not None:
            parallel_calls({
                lane: (lambda _l=lane, _id=ap_id, _en=enable, _res=resumed_from_pause, _exp=expected:
                       _activate_one(_l, _id, _en, _res, _exp))
                for lane, ap_id, enable, resumed_from_pause, expected in prepared_list
            })
        else:
            for lane, ap_id, enable, resumed_from_pause, expected in prepared_list:
                _activate_one(lane, ap_id, enable, resumed_from_pause, expected, recheck=True)
    except Exception as error:
        def _rollback_one(ap_id, expected):
            try:
                current = api("autopilot", "get", ap_id)["autopilot"]
                if current["status"] == "active":
                    if not matches(ap_id, current, expected):
                        return ap_id  # Never modify a repurposed rule.
                    api("autopilot", "update", ap_id, "--status", "paused")
                    detail = api("autopilot", "get", ap_id)
                    if detail["autopilot"]["status"] != "paused":
                        return ap_id
                    record = active_checkpoint(home)
                    if record is not None:
                        record.record_pause(ap_id, detail)
            except Exception:
                return ap_id
            return None

        rb = parallel_calls({
            ap_id: lambda _id=ap_id, _exp=expected: _rollback_one(_id, _exp)
            for _, ap_id, _, _, expected in prepared_list
        })
        pending = [ap_id for _, ap_id, _, _, _ in prepared_list if rb.get(ap_id)]
        state["activation_rollback_pending"] = pending
        save(Path(home) / "native.json", state)
        if pending:
            raise RuntimeError("Native activation failed; could not confirm pause for: " + ", ".join(pending)) from error
        raise
    state.pop("activation_rollback_pending", None)
    state.pop("paused_for_update_ids", None)
    state.pop("paused_for_update", None)
    if force and extras:
        from force_reconcile import prune_ledger
        deleted = []
        del_jobs = {}
        for extra in extras:
            eid = extra["id"]
            print("Delete extra autopilot", extra.get("title", ""), eid)
            del_jobs[eid] = lambda row=extra: _delete_extra_autopilot(row, state, api)
        deleted = [eid for eid, removed in parallel_calls(del_jobs).items() if removed]
        remaining = {a["id"] for a in api("autopilot", "list")["autopilots"]}
        if any(eid in remaining for eid in deleted):
            raise ValueError("Extra autopilot deletion not confirmed")
        prune_ledger(home, "autopilot", deleted)
        for rk in (f"retired_{lane}_autopilot_id" for lane in LEGACY_RETIRE_LANES):
            if state.get(rk) in deleted:
                state.pop(rk, None)
        save(Path(home) / "native.json", state)
    reports = {plan["spec"]["title"] for lane, plan in plans.items() if lane in PROJECT_REPORTS}
    running = any(on and expected["title"] not in reports for _, _, on, _, expected in prepared_list)
    return "quota_blocked" if quota_blocked else "awaiting_run" if running else "paused"
