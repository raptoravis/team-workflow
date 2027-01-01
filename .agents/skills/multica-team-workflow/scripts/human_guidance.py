"""Issue-local handoffs. Never interpolate worker output, raw reason codes or ticket contents."""

import re

import qa_paths
from native_contract import POLICY, parse_candidate, parse_json_str


_ROLES = {"qa": "QA", "dev": "开发", "review": "审查", "verify": "验收",
          "scan": "功能清单", "testcase": "测试用例", "issue": "提单"}
_WORKER = {
    "environment": ("执行环境不满足本轮要求。", "请节点负责人核对运行包版本、依赖和服务状态，在原节点验证失败步骤并回填结果。"),
    "workspace": ("本单工作树无法继续使用。", "请节点负责人核对工作树归属、分支、磁盘和权限，保留未提交改动，确认工作树可用。"),
    "access": ("当前授权不足。", "请权限负责人核对本轮申请的操作和作用范围，在原单明确授权或拒绝。"),
    "decision": ("需求或验收条件存在分歧。", "请需求负责人在本单选定预期行为，写出可复现的验收条件。"),
    "delivery": ("提交结果不明。", "请节点负责人对照工作树 HEAD、暂存树和远端分支，确认提交是否已完成，勿重复提交。"),
    "git_identity": ("Git 提交身份校验失败。", "请节点负责人修复本机和工作树的 Git 提交身份，复核通过后回填结果，勿公开邮箱。"),
    "pr": ("无法确定唯一的交付 PR。", "请技术负责人按来源分支、目标分支和提交确认唯一 PR，回填链接，勿重复创建。"),
    "merge": ("无法确认合并结果。", "请仓库管理员核对 GitHub PR 的实际状态与目标分支上的合并提交，回填核对结果，切勿重复合并或清锁。"),
}
_QA_CAUSES = {
    "environment": "原测试节点的运行环境不可用。", "model": "缺少可验证的测试模型配置。",
    "art": "缺少符合条件的美术测试数据。", "identity": "测试账号身份或权限待确认。",
    "billing": "费用或结算状态待确认。", "decision": "验收标准存在分歧。",
    "access": "测试操作超出当前授权。", "scope": "本轮验收范围需要人工确认。",
}
_STOPS = {
    "uncertain_assignment": ("派单或交接结果无法核实。", "请调度管理员核对本轮负责人、运行历史及审查验收证据，确认实际完成的阶段并排除重复执行。"),
    "failure_budget_exhausted": ("自动返工次数已达上限。", "请技术负责人对照失败用例核实修复方案，确认负责人和下一次复验范围。"),
    "uncertain_claim_budget_exceeded": ("派单多次未获确认。", "请调度管理员核对负责人和运行历史，查明哪次派单生效，排除重复执行。"),
    "infrastructure_retry_exhausted": ("执行重试达到上限，仍未取得可用结果。", "请节点负责人检查最近一次运行的退出原因、网络、依赖和额度，验证失败步骤已恢复并核实是否已有提交。"),
    "quota_exhausted": ("当前角色的可用节点均处于额度冷却期。", "请节点负责人核对额度恢复时间，确认至少一个已授权节点可接单。"),
    "conflicting_stage_labels": ("工单存在多个冲突阶段。", "请调度管理员按最后一份有效交接记录确认应继续的阶段，只保留对应阶段标签。"),
    "missing_wait_marker": ("上报的等待状态缺少对应记录。", "请调度管理员核对本轮等待的是部署、CI 还是合并，确认实际进度并修复交接记录。"),
    "issue_workspace_not_ready": _WORKER["workspace"],
    "issuebot_reported_human": ("提单节点无法完成本轮登记。", "请提单负责人对照草案和建单回执，逐项确认应新建、复用或撤销的工单，记录已有单号。"),
    "testcase_product_bug_filed": ("编写用例时发现产品缺陷，无法确认依赖已解决。", "请测试负责人按提单回执核对缺陷单号和修复版本，确认原用例能继续执行。"),
    "testcase_intake_disallowed_type": ("本轮工单类型不允许从测试用例提单。", "请调度管理员核对工单类型和来源，确认应走的提单流程。"),
    "scan_verify_disallowed_type": ("当前工单类型不允许直接提交清单验收。", "请调度管理员核对来源与工单类型，确认应审查的候选版本及阶段。"),
    "catalog_publish_denied": ("当前策略未授权发布功能清单。", "请仓库管理员决定是否发布，记录授权范围或拒绝理由，同意时核实发布配置已生效。"),
    "testcase_publish_denied": ("当前策略未授权发布测试用例。", "请仓库管理员决定是否发布，记录授权范围或拒绝理由，同意时核实发布配置已生效。"),
    "qa_deploy_wait_exceeded": ("测试站部署同步超时。", "请部署负责人核对发布流水线和版本接口，确认测试站已运行目标分支的最新提交。"),
    "deploy_workflow_failed": ("目标分支部署失败。", "请部署负责人修复失败的流水线步骤，确认部署成功且测试站版本与目标提交一致。"),
    "ci_reject_budget_exhausted": ("CI 修复次数达到上限。", "请开发负责人核对失败检查和最近的修复，区分代码与运行环境问题，记录可通过的复验命令和版本。"),
    "ci_origin_now_green": ("原失败工作流已转绿。", "请开发负责人确认最新检查覆盖了原失败文件和用例。已修复可关单，漏测则记录仍需修复的范围。"),
    "ci_origin_superseded": ("原 CI 运行已被更新的记录取代。", "请开发负责人核对最新提交的 Actions 结果，记录是否仍需修复及对应失败项。"),
    "invalid_ci_repair_origin": ("CI 失败来源缺失或与目标分支不符。", "请调度管理员核实原始 Actions 运行、仓库和分支并修复来源记录。"),
    "ci_check_policy_human": ("PR 的检查结果无法按现有策略判定。", "请仓库管理员对照分支保护与 PR Checks，核实缺失、跳过或未知的检查并补齐必需结果。"),
    "base_drift_human": ("目标分支历史与原基线不一致。", "请仓库管理员核对分支历史和共同祖先，确认可用基线与需要重新验证的提交。"),
    "pr_request_ci_reject": ("合并请求的 CI 未通过。", "请 PR 作者修复失败检查，确认最新提交的必需检查全部通过。"),
    "pr_request_identity_mismatch": ("请求的 PR 与远端身份不符。", "请提单人确认仓库、PR 编号、目标分支和提交，修正请求或撤销。"),
    "pr_request_outdated_or_closed": ("请求的 PR 已关闭或版本已过期。", "请提单人决定撤销请求，或更新 PR 并确认最新提交。"),
    "pr_request_conflicting_or_behind": ("PR 存在冲突或落后于目标分支。", "请 PR 作者同步目标分支并解决冲突，确认最新提交的检查通过。"),
    "pr_request_unmergeable": ("GitHub 显示该 PR 当前无法合并。", "请 PR 作者核对合并条件、分支保护和审批状态，处理阻塞项并确认可合并。"),
    "unexpected_pr_state": ("远端 PR 的状态与交付阶段不符。", "请仓库管理员核对 PR 历史和目标分支，确认是继续交付、复验已合并版本还是关闭。"),
    "pr_merged_ci_failed": ("合并后的 CI 校验失败。", "请开发负责人核对合并提交的失败检查，记录修复版本及复验结果。"),
}
_EVIDENCE = {
    "stage_input_mismatch": "当前阶段输入与上游交接记录", "stage1_verify_agent_mismatch": "一阶段验收人与当前节点",
    "invalid_candidate_evidence": "候选代码和工作树", "invalid_review_evidence": "审查结论与候选版本",
    "invalid_tested_evidence": "验收结果与已审查版本", "invalid_verified_evidence": "最终验收结果与目标版本",
    "invalid_intake_requests": "提单草案与来源", "missing_intake_requests": "提单草案",
    "invalid_intake_receipt": "提单回执与草案编号", "invalid_published_evidence": "发布回执与验收版本",
    "delivery_record_mismatch": "交付记录与实际提交", "published_pr_mismatch": "已发布 PR 与提交",
    "published_commit_tree_mismatch": "发布提交与已验收文件树", "invalid_pr_request": "合并请求的格式和授权",
    "invalid_pr_merged_evidence": "PR 合并回执", "pr_merged_verification_failed": "合并提交与目标分支",
    "pr_request_merged_verification_failed": "合并请求与已合并提交", "invalid_merged_or_sha": "合并记录与提交版本",
    "incomplete_stage2_shas": "二阶段应验收的提交清单", "incomplete_ci_published_chain": "发布和验收记录",
    "invalid_base_or_commit_sha": "基线或提交版本", "pr_identity_mismatch": "PR 所属仓库和分支",
    "post_merge_verification_failed": "合并后的目标版本",
}
_PREFLIGHT = {
    "worktree_snapshot_mismatch": ("工作树快照与候选版本不一致。",
                                   "请节点负责人保留现场，核对本单工作树的 HEAD、合并状态和暂存树，确认应重新送审的版本。"),
    "missing_worktree": _WORKER["workspace"],
    "missing_delivery_authorization": ("验收节点缺少交付授权。", "请仓库管理员核对目标仓库和分支的交付权限，确认获授权的节点或明确拒绝。"),
    "candidate_chain_mismatch": ("候选代码与当前交接记录不一致。", "请开发负责人核实候选版本、基线和暂存树，确认应送审的版本。"),
    "review_chain_mismatch": ("审查记录与本轮候选版本不一致。", "请审查负责人核对批准的候选版本，版本有变化时重新送审。"),
    "tested_chain_mismatch": ("验收记录与待交付版本不一致。", "请验收负责人核对审查结果、已测版本和待交付提交，版本不一致时重新验收。"),
}


_CI_STALE_REASONS = frozenset({"ci_origin_now_green", "ci_origin_superseded"})


def _action(meta, ticket, key):
    raw = meta.get(key)
    if ticket and ticket == meta.get("mtw_ticket") and isinstance(raw, str) and raw.startswith(ticket + ":"):
        return raw[len(ticket) + 1:]


def _guidance(meta, ticket, reason):
    kind, _, detail = reason.partition(":")
    if kind == "qa_resume_exhausted":
        observation, action = qa_paths.RETRY_ACTIONS.get(_action(meta, ticket, "mtw_qa_retry_reason"), (
            "原测试路径仍未完成。", "请测试负责人按本轮【QA 续测】在原节点、原账号位复现卡住的步骤，确认该步骤可继续，回填可测版本与入口。"))
        return f"{observation}QA 连续 {qa_paths.RESUME_LIMIT} 轮请求续测，已达上限。", action
    if kind.startswith("qa_exhausted_"):
        wait = kind.removeprefix("qa_exhausted_")
        if wait in qa_paths.WAIT_LABELS:
            from feishu_notify import REASON_HINTS
            return f"QA 因{qa_paths.WAIT_LABELS[wait]}反复暂缓，已达等待上限。", REASON_HINTS[kind]
    if kind == "qa_reported_human":
        code = _action(meta, ticket, "mtw_qa_action")
        if code in _QA_CAUSES:
            return _QA_CAUSES[code], qa_paths.HUMAN_ACTIONS[code]
        return "QA 上报测试前提未满足。", "请测试负责人对照本轮【QA 阻塞】逐项落实数据、授权或验收决定，回填复验入口和可验证的结果。"
    if kind == "worker_reported_human":
        role = _ROLES.get(detail, "执行")
        action = _WORKER.get(_action(meta, ticket, "mtw_human_action"))
        if action:
            return action
        # Verify can report human from preflight without writing an action code.
        check = parse_json_str(meta.get("mtw_native_preflight"))
        claim = parse_json_str(meta.get("mtw_native_claim"))
        if (ticket and isinstance(check, dict) and isinstance(claim, dict) and check.get("status") == "blocked"
                and check.get("ticket") == claim.get("ticket") == meta.get("mtw_ticket") == ticket
                and check.get("agent") and check["agent"] == claim.get("agent") and claim.get("role") == detail
                and isinstance(check.get("reasons"), list)):
            for code in check["reasons"]:
                if isinstance(code, str) and code in _PREFLIGHT:
                    return _PREFLIGHT[code]
                if isinstance(code, str) and code in _EVIDENCE:
                    return _evidence_gap(code)
        return (f"{role}节点请求人工处理，未指定处理类别。",
                f"请{role}负责人核对本轮执行记录中未完成的步骤，补齐所缺输入或确认验收决定，写明可继续的阶段和复验方法。")
    if kind == "merge_request_outcome_unknown":
        return _WORKER["merge"]
    if kind == "transition_human":
        role, _, result = detail.partition(":")
        failure = {"reject": "被退回", "fail": "失败", "regression": "发现回归"}.get(result)
        if failure:
            return (f"{_ROLES.get(role, '执行')}阶段{failure}，自动返工无法继续。",
                    "请技术负责人对照最近一次失败用例和验收标准，确认修复方案、负责人和可复验的版本。")
        return ("本轮结果与当前阶段或 PR 状态不符。",
                "请调度管理员核对最后一次有效审查、验收和 PR 记录，确认应恢复的阶段，避免重复发布。")
    if kind == "missing_stage_input" and detail in POLICY["stage_inputs"].values():
        return f"缺少当前阶段的交接字段 `{detail}`。", "请调度管理员核对上游运行是否完成，按原始交付记录恢复缺失输入。"
    if kind in _EVIDENCE:
        return _evidence_gap(kind)
    return _STOPS.get("ci_check_policy_human" if kind == "pr_request_ci_human" else kind, (
        "调度器无法确认本轮结果能否继续流转。",
        "请调度管理员核对当前阶段、负责人和最后一次运行结果，确定已完成的步骤及下一步负责人，排除重复执行。"))


def _evidence_gap(kind):
    return (f"{_EVIDENCE[kind]}未通过核验。",
            f"请技术负责人对照原始运行和交付记录核实{_EVIDENCE[kind]}，补齐缺失证据或退回对应阶段重新验证。")


# A consumed review or stage-1 verify rejection can be sent back to the Dev that owns the worktree.
REWORK_REASONS = frozenset({"transition_human:review:reject", "transition_human:verify:reject"})
REWORK_RESUME = (
    "请管理员或技术负责人在本单新建根评论记录处理结果，并单独写一行 `MTW_REWORK 候选树`（树哈希取自候选记录）。"
    "确认无活动运行后，由管理员用 `general_control.py --unblock 单号 --evidence 评论ID --rework` 预览并执行，"
    "工单回到原 Dev 返工，不会原样复验同一候选；需要再多一次失败机会时加 `--grant-attempts 1`。勿重跑旧任务。"
)


def _resume_marker(meta, ticket):
    """Offer the in-thread release only for a stage a person can clear, bound to its exact candidate tree."""
    from technical_handoff import decision_allowed
    claim, candidate = parse_json_str(meta.get("mtw_native_claim")), parse_candidate(meta.get("mtw_candidate"))
    if (not isinstance(claim, dict) or claim.get("ticket") != ticket or not candidate or not candidate["tree"]
            or claim.get("stage") not in ("mtw:review:pending", "mtw:verify:stage-1")
            or meta.get("mtw_result") != ticket + ":human" or not decision_allowed(meta, ticket)):
        return ""
    return (f" 管理员、技术负责人或有权的提单人也可在原单新建根评论说明决定，单独一行写 "
            f"`MTW_RESUME {claim['stage']} {candidate['tree']}`，Dispatch 核验后自动解阻，重新执行本阶段检查。")


def render(meta, ticket, reason, *, merge_pending=False, legacy=False):
    """Use only allowlisted explanations and a run identifier bound to the same ticket."""
    cause, action = _WORKER["merge"] if merge_pending else _guidance(meta, ticket, reason)
    if not legacy and meta.get("mtw_auto_merge_ticket") == ticket and ticket and merge_pending:
        resume = "核实后在本单记录合并提交，等待巡检确认并恢复复验。不要重发合并请求。"
    elif not legacy and ticket and meta.get("mtw_auto_deploy_ticket") == ticket:
        resume = "在本单记录测试站版本，等待巡检确认部署后恢复派测。"
    elif not legacy and reason.startswith("qa_"):
        resume = "在本单记录复验结果。确认无活动运行及其他阻塞后，设为 Todo、清空负责人，最后移除 `mtw:need-human`，等待重新派测。"
    elif not legacy and ticket and meta.get("mtw_consumed") == ticket and reason in REWORK_REASONS:
        resume = REWORK_RESUME
    elif not legacy and reason.partition(":")[0] in _CI_STALE_REASONS:
        # The dispatcher parks these without a human-handoff result, so `general_control.py --unblock`
        # always rejects them. Point to the resume path the dispatcher actually honours.
        resume = ("原 CI 问题已修复请直接关闭本单。仍需落地修复（如 diff 范围检查漏检的假绿）时，在本单评论记录需修复的范围，"
                  "设为 Todo、清空负责人，最后移除 `mtw:need-human` 恢复派发。勿重跑旧任务或重复发布。")
    elif not legacy and ticket and meta.get("mtw_consumed") == ticket:
        resume = ("请管理员或技术负责人在本单新建评论记录处理结果。确认无活动运行和其他阻塞后，由管理员用 `general_control.py --unblock` 核对阶段并解阻。勿重跑旧任务。"
                  + _resume_marker(meta, ticket))
    else:
        resume = "在本单记录处理结果。仍需继续时，由管理员核对阶段、确认无活动运行和其他阻塞后解阻。勿重跑旧任务或重复发布。"
    lines = ["【需要人工】自动派发已暂停", "", f"**阻塞原因**　{cause}", "", f"**人工操作**　{action}", "", f"**如何恢复**　{resume}"]
    claim = parse_json_str(meta.get("mtw_native_claim"))
    if (ticket and ticket == meta.get("mtw_ticket") and isinstance(claim, dict) and claim.get("ticket") == ticket
            and isinstance(claim.get("run_id"), str)
            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", claim["run_id"], re.I)):
        lines.extend(["", f"本轮运行 `{claim['run_id']}`"])
    return "\n".join(lines)


def post(cli, iid, event_id, body):
    reply = cli("issue", "comment", "add", iid, "--content-stdin", "--idempotency-key",
                "mtw-human-" + event_id, stdin=body)
    if not isinstance(reply, dict) or not reply.get("id") or reply.get("issue_id", iid) != iid:
        raise RuntimeError("Human handoff comment not confirmed")
