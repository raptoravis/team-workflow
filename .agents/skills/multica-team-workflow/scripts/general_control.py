"""Administrator-only one-action plans. Never invoked by Generalbot or a schedule."""
import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
import sys
from pathlib import Path

import qa_paths
from general_capacity import MARKER, PREFIX
from general_quality import labels, time_of
from installation_lock import installation_lock
from multica_api import check_scope, cli, load
from native import native_agents, native_state
from native_autopilots import TERMINAL, legacy_specs, rule_specs, validate_schedule
from native_contract import (ATTEMPT_GRANT_KEY, ATTEMPT_GRANT_MAX, valid_sha, parse_candidate, POLICY, PR_MERGE_STAGE, pr_merge_request_valid, BOT_PAUSE_PREFIX, CONTROL_HOLDS, MERGE_SLOT_KEY, RUN_TERMINAL, WORK_SCHEDULE_KEY, WORK_WINDOW_KEY,
                             CREATOR_ROUTE_LABEL, issue_creator_owner,
                             parse_ticket, scope_digest, work_schedule_summary, work_window_summary, work_item_source_valid)
from native_health import check_admin_cache_locks, load_admin_control_context, quota_failure
from resources import save
from setup_workflow import matches_scope


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def guard(state, api, now):
    ctx = load_admin_control_context(
        state, api=api, require_member_admin=True, verify_aux_publishers=False,
        check_archived=True, check_workspace=True,
        dispatch_check=lambda a: require(a["id"] == state["embedded"]["dispatcher_agent"], "Dispatch 身份变化"),
        owner_error="仅原安装管理员可操作", dispatch_error="Dispatch 身份变化", control_error="CONTROL 身份变化",
    )
    dispatch, meta = ctx["dispatch"], ctx["metadata"]
    window = work_window_summary(meta.get(WORK_WINDOW_KEY), now=now)
    schedule = work_schedule_summary(meta.get(WORK_SCHEDULE_KEY), now=now)
    schedule_closed = (not window and bool(schedule) and (
        schedule.get("state") == "invalid" or (schedule.get("enabled") and not schedule.get("in_window"))
    ))
    require(not any(meta.get(k) for k in CONTROL_HOLDS) and not state.get("operator_hold")
            and not state.get("pending_registration") and not state.get("paused_for_update_ids")
            and state.get("activation", {}).get("status") != "quota_blocked"
            and meta.get("mtw_native_activation") not in ("paused", "quota_blocked")
            and (not schedule or schedule.get("state") != "invalid")
            and not schedule_closed
            and (not window or (window["state"] == "armed" and not window.get("expired"))),
            "维护、暂停、额度保护或工作窗口不允许执行")
    return dispatch, meta


def worker_plan(state, api, meta, dispatch, args):
    require(MARKER in dispatch["instructions"].splitlines(), "请先更新管理员套件以支持临时限额")
    target = args.limit or args.restore
    workers = [(role, w) for role, pool in state["embedded"]["pools"].items()
               if role in ("dev", "qa", "review", "verify") for w in pool if target in (w["name"], w["id"])]
    require(len(workers) == 1, "需指定本套唯一执行节点名或 ID")
    role, entry = workers[0]
    aid = entry["id"]
    worker = api("agent", "get", aid)
    maximum = entry["max_concurrent_tasks"]
    require(worker["id"] == aid and aid in state[role] and worker["name"] == entry["name"]
            and worker["runtime_id"] == entry["runtime_id"] and not worker.get("archived_at")
            and worker["max_concurrent_tasks"] == maximum and matches_scope(state, worker, role)
            and "MTW_NATIVE_WORKER 1" in worker["instructions"].splitlines(), "执行节点身份或并发上限已变化")
    previous = meta.get(PREFIX + aid)
    if args.restore:
        require(previous is not None, "该节点没有临时限额")
    else:
        require(type(args.slots) is int and 0 <= args.slots <= maximum and 1 <= args.minutes <= 1440,
                "并发需在 0 至登记上限之间，有效期为 1 至 1440 分钟")
    return dict(action="restore" if args.restore else "limit", target=aid, name=entry["name"],
                maximum=maximum, slots=maximum if args.restore else args.slots,
                minutes=None if args.restore else args.minutes, previous=digest(previous),
                paused=BOT_PAUSE_PREFIX + aid in meta, runtime=entry["runtime_id"])


def bound_rule(state, api, lane, dispatcher):
    spec = rule_specs(state).get(lane) or legacy_specs(state).get(lane)
    require(spec is not None, "未知调度规则")
    if lane == "qa_handoff" and not state.get(spec["state_key"]):
        raise ValueError("qa_handoff 规则已退役，统一模式请用 --recover dev 或 --recover qa")
    rid = state[spec["state_key"]]
    detail = api("autopilot", "get", rid)
    rule = detail["autopilot"]
    expected_assignee = dispatcher
    if lane == "qa":
        explore_node = next(
            (n for n in native_agents(state) if n.get("role") == "Explorebot" and n.get("agent_id")),
            None,
        )
        explore_id = (explore_node or {}).get("agent_id") or (state.get("embedded") or {}).get("explore_agent")
        if explore_id:
            expected_assignee = explore_id
    expected = dict(id=rid, workspace_id=state["workspace"], project_id=state["project"],
                    created_by_type="member", created_by_id=state["owner"], assignee_type="agent",
                    assignee_id=expected_assignee, status="active", execution_mode="run_only", title=spec["title"],
                    description=spec["prompt"])
    require(all(rule.get(k) == v for k, v in expected.items()), "规则身份变化或已暂停")
    validate_schedule(detail["triggers"], spec, allow_legacy=(lane == "general_patrol"))
    trigger = detail["triggers"][0]
    require(trigger.get("autopilot_id", rid) == rid, "触发器与规则不匹配")
    return rule, trigger


def recovery_plan(state, api, dispatch, lane, now):
    require(lane in {"dev", "qa", "qa_handoff"}, "调度节点忙或恢复范围不符")
    if lane == "qa_handoff" and not state.get("qa_handoff_autopilot_id"):
        raise ValueError("qa_handoff 规则已退役，统一模式请用 --recover dev 或 --recover qa")
    target_agent = dispatch
    if lane == "qa":
        explore_node = next(
            (n for n in native_agents(state) if n.get("role") == "Explorebot" and n.get("agent_id")),
            None,
        )
        if explore_node and explore_node["agent_id"] != dispatch["id"]:
            target_agent = api("agent", "get", explore_node["agent_id"])
            require(
                target_agent["id"] == explore_node["agent_id"]
                and target_agent["name"] == explore_node["agent_name"]
                and target_agent["owner_id"] == state["owner"]
                and target_agent["runtime_id"] == state["bindings"][explore_node["agent_name"]]
                and matches_scope(state, target_agent, "explore")
                and not target_agent.get("archived_at"),
                "Explore 身份变化",
            )
    require(target_agent["status"] == "idle", "调度节点忙或恢复范围不符")
    require(any(rt["id"] == target_agent["runtime_id"] and rt["status"] == "online"
                for rt in api("runtime", "list")), "调度 Runtime 离线")
    rule, schedule = bound_rule(state, api, lane, target_agent["id"])
    trigger = schedule["id"]
    next_run = schedule.get("next_run_at")
    remaining = (time_of(next_run) - now).total_seconds() if next_run else 0
    require(remaining > 75, "定时巡检即将开始或时间不明，等待原规则")
    page = api("autopilot", "runs", rule["id"], "--limit", "20")
    rows = page["runs"]
    require(rows and len(rows) == min(page["total"], 20)
            and all(r["autopilot_id"] == rule["id"] and r["status"] in TERMINAL for r in rows),
            "调度仍在运行或历史不完整")
    last = max(rows, key=lambda r: time_of(r["triggered_at"]))
    require(last["status"] in ("failed", "timed_out") and last["source"] == "schedule"
            and last["trigger_id"] == trigger and not quota_failure(last.get("failure_reason")),
            "只允许恢复最近一次定时失败或超时，不能重试额度错误或手动 Run")
    return dict(action="recover", lane=lane, target=rule["id"], failed_run=last["id"],
                next_run_at=next_run, trigger=trigger)


def unblock_plan(state, api, item, dispatcher, evidence, *, rsi=False, rework=None, reviewed_qa=False):
    """A completed, consumed handoff stays guarded by need-human until the last write."""
    meta, names = item["metadata"], labels(item)
    scope, tech = scope_digest(state), state["tech_lead"]
    creator = None
    if CREATOR_ROUTE_LABEL in names:
        def agent_owner(aid):
            agent = api("agent", "get", aid)
            return agent.get("owner_id") or next((rt.get("owner_id") for rt in api("runtime", "list")
                                                 if rt["id"] == agent.get("runtime_id")), None)
        creator = issue_creator_owner(item, scope, agent_owner)
    require(item["workspace_id"] == state["workspace"] and item["project_id"] == state["project"]
            and meta.get("mtw_native_scope") == scope and item["status"] in ("in_progress", "in_review", "todo", "blocked")
            and item.get("blocked_count") == 0 and not item.get("duplicate_of")
            and not names.intersection(state.get("excluded_labels", ["ai-fix"]))
            and "mtw_native_handoff" not in meta
            and (not item.get("assignee_id") or (item["assignee_type"] == "member"
                                                and item["assignee_id"] in {tech, creator})),
            "非当前可解阻工单，或仍有依赖、交接、PR、他人认领")
    flags = [lab["id"] for lab in item["labels"] if lab["name"] == "mtw:need-human"]
    claim = json.loads(meta.get("mtw_native_claim") or "{}")
    from rsi_queue import PENDING, PROTECTED, pending
    queued = pending(item) if rsi and (not evidence or reviewed_qa) else None
    if not queued and evidence and not flags and claim.get("role") == "qa":
        # A reported-human QA handoff can be owned by RSI instead of need-human.
        # Use the same administrator/evidence checks and release its exact queue record last.
        candidate = pending(item)
        if candidate and candidate["reason"] == "qa_reported_human" and not PROTECTED.intersection(meta):
            queued = candidate
    if not queued:
        require(len(flags) == 1 and flags[0], "需要唯一的人工介入标签")
    ticket = meta.get("mtw_ticket")
    parts = parse_ticket(ticket)
    require(parts and ticket == meta.get("mtw_consumed") == claim.get("ticket")
            and claim.get("run_id")
            and parts["role"] == claim.get("role") and parts["agent"] == claim.get("agent"),
            "需要已消费且与原 Run 匹配的票据")
    lane = claim["role"]
    deploy = (lane == "qa" and meta.get("mtw_result") == ticket + ":awaiting_deploy"
              and meta.get("mtw_native_wait") == "deploy")
    raw_stage = claim.get("stage")
    stages = names.intersection(POLICY["stage_roles"])
    testcase_post_intake = (
        lane == "issue"
        and raw_stage == "mtw:intake:pending"
        and "mtw:type:testcase" in names
        and not stages
        and meta.get("mtw_result") == ticket + ":done"
        and "mtw_intake_requests" not in meta
        and "mtw_intake_after" not in meta
    )
    stage = None if testcase_post_intake else raw_stage
    require(stages == ({stage} if stage else set()) and
            (not stage or POLICY["stage_roles"].get(stage) == lane), "交接阶段不匹配")
    exhausted = (meta.get("mtw_native_retry_run") == claim["run_id"] and
                 int(meta.get("mtw_native_retries", 0)) >= POLICY["infrastructure_retry_budget"])
    resume = qa_paths.resume_record(item) if lane == "qa" else None
    continuation_exhausted = (resume and meta.get("mtw_result") == ticket + ":retry" and resume["ticket"] == ticket
                              and resume["run"] == claim["run_id"] and resume["count"] == qa_paths.RESUME_LIMIT)
    diagnostic_comment = None
    if reviewed_qa:
        require(rsi and evidence and queued and queued["reason"] == "qa_resume_exhausted"
                and continuation_exhausted and not stage and not rework
                and not any(meta.get(k) for k in ("mtw_qa_repair", "mtw_rsi_project_repair",
                                                  "mtw_native_handoff", "mtw_pending_human_notice")),
                "仅限已耗尽的原 QA 续测及经管理员复核的诊断")
    wait = lane == "qa" and meta.get("mtw_result") in {
        ticket + ":" + code for code in ("wait_account", "wait_fixture", "wait_guard", "wait_benefit")}
    # An administrator rework sends a rejected review or verify stage back to the Dev that owns the
    # registered worktree instead of re-running the same unfixed candidate.
    rework_on = rework is not None
    rework_candidate = None
    if rework_on:
        require(evidence and lane in ("review", "verify") and stage in ("mtw:review:pending", "mtw:verify:stage-1")
                and POLICY["stage_roles"].get(stage) == lane
                and meta.get("mtw_result") == ticket + ":reject",
                "返工仅适用于已消费的审查或一阶段验收退回，且需要处理记录")
        rework_candidate = parse_candidate(meta.get("mtw_candidate"))
        require(rework_candidate and rework_candidate["tree"] and item["status"] in ("in_review", "blocked", "todo")
                and not any(meta.get(k) for k in ("mtw_published", "mtw_delivery", "mtw_pr", "mtw_remote",
                                                  "mtw_merged", "mtw_merge_request")),
                "返工需要未交付的原候选")
    # A final reject is escalated without incrementing the last attempt label.
    reverify = (not rework_on and stage == "mtw:verify:stage-1" and lane == "verify"
                and meta.get("mtw_result") == ticket + ":reject"
                and {s for s in names if s.startswith("mtw:attempt:")} == {f"mtw:attempt:{POLICY['failure_budget'] - 1}"})
    if reverify:
        candidate = parse_candidate(meta.get("mtw_candidate"))
        require(candidate and candidate["tree"] and item["status"] in ("in_review", "blocked")
                and meta.get("mtw_reviewed") == meta.get("mtw_review_input") == claim.get("input")
                and str(claim.get("input")).endswith(":" + candidate["raw"])
                and not meta.get("mtw_published") and not meta.get("mtw_delivery"),
                "复验需要未交付且审查通过的同一候选")
    require(deploy or wait or exhausted or continuation_exhausted or reverify or rework_on or testcase_post_intake
            or meta.get("mtw_result") == ticket + ":human",
            "需要人工交接、重试耗尽或已转人工的 QA 等待")
    if stage == "mtw:verify:stage-2":
        pr, _, merged = str(meta.get("mtw_merged", "")).partition(":")
        require(pr.isdigit() and meta.get("mtw_pr") == pr and valid_sha(merged)
                and not str(meta.get("mtw_merge_request", "")).startswith(ticket + "|"),
                "合并记录与二阶段复验不匹配")
    else:
        require("mtw_merge_request" not in meta and "mtw_merged" not in meta,
                "存在未核实的合并记录")
        require(stage or "mtw_pr" not in meta, "非复验阶段存在 PR，请核查原单")
    if stage:
        require(stage == PR_MERGE_STAGE or (claim.get("input") and
                claim["input"] == meta.get(POLICY["stage_inputs"][stage])), "阶段输入已变化")
    origin = state["embedded"]
    issue_origin_ids = set(origin.get("issue_origin_agent_ids", []))
    allowed_qa_creators = ({dispatcher, origin.get("explore_agent")} | issue_origin_ids) - {None}
    if lane == "qa":
        has_qa_header = (item.get("description") or "").startswith(f"MTW_QA_SESSION {scope} ")
        is_issuebot_explore = (
            "mtw:type:explore" in names
            and "mtw:source:issuebot" in names
            and item.get("creator_id") in issue_origin_ids
        )
        require(item["creator_type"] == "agent" and item["creator_id"] in allowed_qa_creators
                and bool(names & {"mtw:type:explore", "mtw:type:qa-session"})
                and (has_qa_header or is_issuebot_explore),
                "QA 会话来源不符")
    else:
        verify_origins = (
            set(origin.get("verify_origin_agent_ids", []))
            | {w["id"] for w in origin.get("pools", {}).get("verify", []) if isinstance(w, dict) and w.get("id")}
        )
        normal = work_item_source_valid(item, origin["qa_origin_agent_ids"], origin["issue_origin_agent_ids"],
                                        scope, state["project"], origin.get("test_origin_agent_ids", []),
                                        verify_origins)
        if "mtw_external_intake" in meta:
            from external_intake import signed_by
            normal = bool(signed_by(api, item, scope, state["project"], issue_origin_ids))
        ci = ("mtw:type:ci-repair" in names and item.get("creator_type") == "agent"
              and item.get("creator_id") == dispatcher and bool(meta.get("mtw_ci_origin")))
        explore_intake = (
            stage == "mtw:intake:pending"
            and bool(names & {"mtw:type:explore", "mtw:type:qa-session"})
            and item.get("creator_type") == "agent"
            and item.get("creator_id") in allowed_qa_creators
        )
        if stage == PR_MERGE_STAGE:
            released = dict(item, labels=[lab for lab in item["labels"] if lab["name"] != "mtw:need-human"])
            require(claim.get("input") in (item.get("description") or "").splitlines()
                    and pr_merge_request_valid(released, tech_lead_id=tech, scope=scope, project=state["project"],
                                           repository=state["repository"], branch=state["branch"]), "PR 来源不符")
        else:
            require((normal or ci or explore_intake) and (stage or lane in ("dev", "scan", "testcase") or testcase_post_intake),
                    "工单来源或阶段不符")
    in_pool = (
        claim["agent"] in state.get(lane, [])
        or any(w["id"] == claim["agent"] for w in origin.get("pools", {}).get(lane, []))
        or (lane == "issue" and (
            claim["agent"] == (origin.get("issuebot_agent") or {}).get("id")
            or claim["agent"] in issue_origin_ids
        ))
    )
    require(in_pool, "执行节点已移出本套")
    rule_lane = ("qa_handoff" if state.get("qa_handoff_autopilot_id") else "dev") if lane == "qa" else "dev"
    bound_rule(state, api, rule_lane, dispatcher)
    runs = api("issue", "runs", item["id"])
    require(isinstance(runs, list) and runs and all(r["issue_id"] == item["id"] and r["status"] in RUN_TERMINAL for r in runs),
            "原单仍有活动或未知 Run")
    if reviewed_qa:
        from diagnostic_review import reviewed
        comments = api("issue", "comment", "list", item["id"], "--thread", evidence, "--tail", "0")
        matches = [c for c in comments if c["id"] == evidence and c["issue_id"] == item["id"]]
        require(len(matches) == 1, "未找到指定的原单处理记录")
        last, questions = reviewed(api, item, claim, runs, state["owner"], matches[0])
        diagnostic_comment = matches[0]
    else:
        from engineering_runs import handoff_run
        from technical_handoff import decision_target
        allow_questions = (stage in {"mtw:review:pending", "mtw:verify:stage-1"}
                           and meta.get("mtw_result") == ticket + ":human")
        if evidence and stage is None and decision_target(meta, claim):
            allow_questions = True
        try:
            last, questions = handoff_run(api, item, claim, runs, allow_questions=allow_questions)
        except ValueError:
            if not (rsi and not evidence and queued and queued["reason"] == "qa_resume_exhausted"
                    and continuation_exhausted and not stage
                    and not any(meta.get(k) for k in ("mtw_qa_repair", "mtw_rsi_project_repair",
                                                      "mtw_native_handoff", "mtw_pending_human_notice"))):
                raise
            from diagnostic_review import latest_owner_review
            last, questions, diagnostic_comment = latest_owner_review(api, item, claim, runs, state["owner"])
    require(last["id"] == claim["run_id"] and last["agent_id"] == claim["agent"] and (last["status"] == "completed" or exhausted),
            "最近 Run 与原人工交接不符")
    plan = dict(action="unblock", target=item["id"], identifier=item["identifier"], revision=item["revision"],
                label=flags[0] if not queued else None, run=last["id"], lane=lane, status=item["status"], owner=item.get("assignee_id"),
                ticket=digest(ticket), evidence=evidence,
                resume_status="todo" if rework_on else "in_review" if stage else "todo", stage=stage)
    if questions:
        plan["reviewed_diagnostic_runs" if diagnostic_comment else "readonly_question_runs"] = questions
    if diagnostic_comment:
        plan["diagnostic_review"] = dict(id=diagnostic_comment["id"],
                                         revision=digest([diagnostic_comment["revision"], diagnostic_comment["content"]]))
    if rework_on:
        stage_labels = [lab["id"] for lab in item["labels"] if lab["name"] == stage]
        require(len(stage_labels) == 1 and stage_labels[0], "返工需要唯一的阶段标签")
        grant = int(rework.get("grant") or 0)
        require(0 <= grant <= ATTEMPT_GRANT_MAX, "追加返工次数超出上限")
        plan["rework"] = dict(tree=rework_candidate["tree"], grant=grant, stage_label=stage_labels[0],
                              next_key=ticket + "||" + rework_candidate["raw"])
    if queued:
        plan["rsi_pending"] = meta[PENDING]
    if reverify:
        plan["reverify_tree"] = candidate["tree"]
    if lane == "qa":
        plan["awaiting_deploy"] = deploy
        if "mtw_native_deploy_wait" in meta:
            plan["deploy_record"] = digest(meta["mtw_native_deploy_wait"])
    if evidence:
        comments = api("issue", "comment", "list", item["id"], "--thread", evidence, "--tail", "0")
        matches = [c for c in comments if c["id"] == evidence and c["issue_id"] == item["id"]]
        require(len(matches) == 1, "未找到指定的原单处理记录")
        comment = matches[0]
        finished_at = last.get("completed_at") or last["created_at"]
        require(comment["author_type"] in ("member", "user") and comment["author_id"] in {state["owner"], tech, creator}
                and not comment.get("parent_id")
                and not comment.get("source_task_id") and time_of(comment["created_at"]) >= time_of(finished_at)
                and comment["content"].strip(), "需要管理员、技术负责人或原始提单人在原 Run 结束后记录处理结果")
        if reverify:
            require(comment["author_id"] in {state["owner"], tech}
                    and f"MTW_REVERIFY {candidate['tree']}" in comment["content"].splitlines(),
                    "需要管理员明确确认原候选树的复验范围")
        if rework_on:
            require(comment["author_id"] in {state["owner"], tech}
                    and f"MTW_REWORK {rework_candidate['tree']}" in comment["content"].splitlines(),
                    "需要管理员明确确认返工的原候选树")
        plan["evidence_revision"] = digest([comment["revision"], comment["content"]])
    return plan


def plan(state, api, args, now):
    dispatch, meta = guard(state, api, now)
    if args.limit or args.restore:
        change = worker_plan(state, api, meta, dispatch, args)
    else:
        require(MERGE_SLOT_KEY not in meta, "在途合并票据未结清")
        if args.recover:
            change = recovery_plan(state, api, dispatch, args.recover, now)
        else:
            item = api("issue", "get", args.unblock)
            require(args.unblock in (item["id"], item["identifier"]), "工单身份不符")
            rework = dict(grant=getattr(args, "grant_attempts", 0) or 0) if getattr(args, "rework", False) else None
            reviewed_qa = getattr(args, "reviewed_qa_diagnostics", False)
            change = unblock_plan(state, api, item, dispatch["id"], args.evidence, rework=rework,
                                  rsi=reviewed_qa, reviewed_qa=reviewed_qa)
    return dict(change, scope=scope_digest(state), dispatcher=dispatch["id"], control=state["control_issue"])


def execute(state, api, args, approved, now):
    require(plan(state, api, args, now) == approved, "预览后状态发生变化，未执行")
    target = approved["target"]
    action = approved["action"]
    if action in ("limit", "restore"):
        key = PREFIX + target
        value = None
        if action == "limit":
            start = int(now.timestamp())
            value = json.dumps(dict(scope=approved["scope"], dispatcher=approved["dispatcher"], worker=target,
                                    start=start, until=start + args.minutes * 60, slots=args.slots), separators=(",", ":"))
            api("issue", "metadata", "set", approved["control"], "--key", key, "--type", "string", "--value", value)
        else:
            api("issue", "metadata", "delete", approved["control"], "--key", key)
        require(guard(state, api, now)[1].get(key) == value, "临时限额回读不符")
        return "confirmed"
    if action == "recover":
        api("autopilot", "trigger", target)
        runs = api("autopilot", "runs", target, "--limit", "5")["runs"]
        require(any(r["autopilot_id"] == target and r["source"] == "manual"
                    and r.get("id") != approved.get("failed_run")
                    and time_of(r["triggered_at"]).timestamp() >= int(now.timestamp()) - 5 for r in runs),
                "未确认新 Run，请核对运行历史，勿重复触发")
        return "triggered"
    require(approved["evidence"], "解阻前需提供原单处理记录")
    current = approved
    target_status = approved["resume_status"]
    for field in ("status", "owner"):
        if field == "status" and current[field] != target_status:
            api("issue", "status", target, target_status, "--no-start")
        elif field == "owner" and current[field]:
            api("issue", "assign", target, "--unassign")
        else:
            continue
        fresh = plan(state, api, args, datetime.now(timezone.utc))
        expected = dict(current, revision=fresh["revision"])
        expected[field] = target_status if field == "status" else None
        require(fresh == expected, "工单发生变化，保留人工介入标签")
        current = fresh
    if "deploy_record" in current:
        # Reset only the timer. Dispatch still checks the workflow before issuing a fresh ticket.
        api("issue", "metadata", "delete", target, "--key", "mtw_native_deploy_wait")
        fresh = plan(state, api, args, datetime.now(timezone.utc))
        expected = dict(current, revision=fresh["revision"])
        del expected["deploy_record"]
        require(fresh == expected, "等待记录变化，保留人工介入标签")
        current = fresh
    require(plan(state, api, args, datetime.now(timezone.utc)) == current, "工单发生变化，保留人工介入标签")
    rework = approved.get("rework")
    if rework:
        # The need-human label is released last, so an interruption leaves the issue parked for a new plan.
        if rework["grant"]:
            api("issue", "metadata", "set", target, "--key", ATTEMPT_GRANT_KEY, "--type", "string",
                "--value", str(rework["grant"]))
        api("issue", "metadata", "set", target, "--key", "mtw_next", "--type", "string", "--value", rework["next_key"])
        api("issue", "label", "remove", target, rework["stage_label"])
        done = api("issue", "get", target)
        require(done["id"] == target and approved["stage"] not in labels(done)
                and done["metadata"].get("mtw_next") == rework["next_key"]
                and (not rework["grant"] or done["metadata"].get(ATTEMPT_GRANT_KEY) == str(rework["grant"])),
                "返工写入回读不符，保留人工介入标签")
    if current.get("rsi_pending"):
        from rsi_queue import PENDING
        api("issue", "metadata", "delete", target, "--key", PENDING)
    else:
        api("issue", "label", "remove", target, approved["label"])
    final = api("issue", "get", target)
    require(final["id"] == target and "mtw:need-human" not in labels(final)
            and not final.get("assignee_id") and final["status"] == target_status
            and (not current.get("rsi_pending") or "mtw_rsi_pending" not in final["metadata"])
            and (not current.get("ticket") or digest(final["metadata"].get("mtw_ticket")) == current["ticket"])
            and (not rework or approved["stage"] not in labels(final)),
            "移除标签后状态变化，请核对原单与新 Run")
    return "awaiting_dispatch"


def manage(home, args, api=cli):
    home = Path(home).expanduser().resolve()
    require(not any(os.getenv(k) for k in ("MULTICA_TASK_ID", "MULTICA_AGENT_ID", "MULTICA_RUN_ID")),
            "仅限安装管理员本机终端，禁止从 Agent 或自动化调用")
    with installation_lock(home, "Generalbot admin") if args.apply else nullcontext():
        check_admin_cache_locks(home, block_admin_switch=True,
                                admin_switch_error="安装清理或管理员切换中", cleanup_error="安装清理或管理员切换中")
        state = native_state(home)
        require((args.unblock or state.get("general_enabled")) and state.get("control_issue"), "请先安装 Generalbot")
        check_scope(state)
        now = datetime.now(timezone.utc)
        approved = plan(state, api, args, now)
        if not args.apply:
            issued = str(int(now.timestamp()))
            token = issued + "." + digest([issued, approved])
            return dict(plan=approved, confirm=token if not args.unblock or args.evidence else None)
        issued, _, proof = (args.confirm or "").partition(".")
        require(issued.isdecimal() and 0 <= now.timestamp() - int(issued) < 600
                and proof == digest([issued, approved]), "预览已过期或状态变化，请重新预览")
        path = home / "general-operations.json"
        require(not path.is_symlink(), "操作记录路径异常")
        ledger = load(path) if path.exists() else {}
        key = approved.get("failed_run", args.confirm)
        require(key not in ledger, "已尝试过该操作，请核对实际状态与 Run")
        record = dict(plan=approved, time=now.isoformat(), result="unconfirmed")
        ledger[key] = record
        save(path, ledger)
        record["result"] = execute(state, api, args, approved, datetime.now(timezone.utc))
        save(path, ledger)
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True)
    actions = parser.add_mutually_exclusive_group(required=True)
    for option in ("unblock", "limit", "restore"):
        actions.add_argument("--" + option, help=(
            "恢复原单交接；含已转 RSI 的 qa_reported_human QA，须配合 --evidence" if option == "unblock" else None))
    actions.add_argument("--recover", choices=("dev", "qa", "qa_handoff"))
    parser.add_argument("--slots", type=int)
    parser.add_argument("--minutes", type=int, default=60)
    parser.add_argument("--evidence", help="原单管理员或技术负责人处理记录的根评论 UUID")
    parser.add_argument("--reviewed-qa-diagnostics", action="store_true",
                        help="原管理员复核全部一次性诊断运行后，恢复已耗尽的原 QA 续测")
    parser.add_argument("--rework", action="store_true",
                        help="把已消费的审查或一阶段验收退回交回原 Dev 返工（处理记录须含 MTW_REWORK 候选树行），而非原样复验")
    parser.add_argument("--grant-attempts", type=int, default=0, choices=range(ATTEMPT_GRANT_MAX + 1),
                        help="返工时额外授予的失败次数（上限 %d），写入 mtw_attempt_grant 并保留 attempt 标签" % ATTEMPT_GRANT_MAX)
    parser.add_argument("--confirm", help="本次预览校验码")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if (args.evidence and not args.unblock) or (args.slots is not None and not args.limit):
        parser.error("参数与动作不匹配")
    if (args.rework and not (args.unblock and args.evidence)) or (args.grant_attempts and not args.rework):
        parser.error("--rework 需要 --unblock 与 --evidence，--grant-attempts 仅用于 --rework")
    if args.reviewed_qa_diagnostics and not (args.unblock and args.evidence and not args.rework):
        parser.error("--reviewed-qa-diagnostics 需要 --unblock 与 --evidence，不能与 --rework 同用")
    try:
        if args.apply:
            from password_gate import require_update_authorization
            require_update_authorization(args.state_dir, interactive=sys.stdin.isatty(), purpose="general-control")
        print(json.dumps(manage(args.state_dir, args), ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, IndexError, KeyError, TypeError, OSError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
