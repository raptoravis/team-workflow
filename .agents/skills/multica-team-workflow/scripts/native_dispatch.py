"""Stateless Multica native dispatcher invoked by the thin Dispatch Agent shell.

All durable workflow state lives exclusively on Multica Issues (CONTROL + per-issue
metadata). No local mutable state file or background daemon is created or read.
"""

import argparse
import base64
import copy
import hashlib
import heapq
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import dispatch_metrics
import dispatch_capacity
import dispatch_feedback
import run_activity
from run_metrics import controller_history
import solution_library
import worker_routing
import dispatch_recovery
import human_guidance
import technical_handoff
import rsi_queue
import external_intake
import exploration_policy
import execution_environment
import execution_registry
from dispatch_recovery import issue_labels, issue_meta, parse_iso, parse_json_str
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote
from zoneinfo import ZoneInfo

import multica_api
from dispatch_runtime import OVERLAP_STAGES, _paths, candidate_overlap
from issue_workspace import MARKER as ISSUE_WORKTREE_LINE, same_workspace_path, workspace_names
from general_capacity import capacity
import qa_history
import qa_paths
import queue_drain
from native_admission import (GitHubReadUnavailable, branch_push_runs, ci_origin_blocker,
                              comparison_is_ancestor, negative_checks, source_type_blocker, stage_one_blocker)
from feature_catalog import (
    PART_KEY,
    PRIORITY_LABELS,
    PRIORITY_RANK,
    RESERVED_AREA,
    catalog_read_identity,
    feature_priority_rank,
    module_priority_rank,
    priority_keywords,
    part_path,
    unique_keys,
)
from feishu_notify import FeishuNotifier, actionable_system_block, intervention_action
from native import native_state
from native_autopilots import DEV_INTERVAL_MINUTES, GENERAL_RULES, PROJECT_REPORTS, TERMINAL, execution_history, general_rule_matches, legacy_specs, rule_specs
from dispatch_snapshot import DIRECTORY as DISPATCH_CONFIG_DIRECTORY, config_home
from intake_handoff import parse_intake_receipt, parse_intake_requests
import stage2_acceptance as stage2
from native_contract import (
    QA_BUDGET_LINE,
    QA_FINDINGS_LINE,
    QA_REFACTOR_LINE,
    QA_SWEEP_LINE,
    BOT_PAUSE_PREFIX,
    BRANCH_CI_MARKER,
    CATALOG_LABEL,
    CI_MARKER,
    CI_REPAIR_LABEL,
    CONTROL_LABEL,
    CREATOR_ROUTE_LABEL,
    issue_creator_owner,
    DELIVERY_MARKER,
    DISPATCH_TRIGGERS,
    EXPLORE_BATCH_LIMIT,
    EXPLORE_LABEL,
    EXPLORE_LABELS,
    EXPLORE_PERCENT_KEY,
    INTAKE_STAGE,
    is_explore_labels,
    dispatch_mode,
    ISSUE_BUG_SOURCE_LABEL,
    ISSUE_PRIORITY_RANK,
    issuebot_source_valid,
    MANUAL_INTAKE_KEY,
    MERGE_SLOT_KEY,
    MERGE_SLOT_MARKER,
    PERFORMANCE_INTAKE,
    POLICY,
    PROVIDER_RESULTS,
    PR_MERGE_LABEL,
    PR_MERGE_STAGE,
    PR_TYPE_LABELS,
    QA_BUG_SOURCE_LABEL,
    QA_OPTIMIZATION_LABEL,
    RUN_TERMINAL,
    SOURCE_LABELS as CONTRACT_SOURCE_LABELS,
    TEST_BUG_SOURCE_LABEL,
    TESTCASE_LABEL,
    VERIFY_BUG_SOURCE_LABEL,
    WORK_MODE_KEY,
    HUMAN_RECOVERY_KEY,
    WORK_SCHEDULE_KEY,
    WORK_WINDOW_DEFAULT_TIMEZONE,
    WORK_WINDOW_HOLD_VALUE,
    WORK_WINDOW_KEY,
    active_claim_run,
    attempt_grant,
    base_drift_action,
    budget_line,
    branch_ci_failures,
    latest_branch_runs,
    branch_ci_grant,
    ci_decision,
    incomplete_check_registration,
    ci_settings,
    encode_work_window,
    effective_work_mode,
    format_utc,
    is_disjoint_drift_paths,
    is_metadata_only_paths,
    matches_control,
    merge_slot_action,
    needs_claim_history,
    optimization_grant,
    parse_candidate,
    stage_one_environment_stop,
    parse_explore_percent,
    parse_ticket,
    resolve_claim_run_chain,
    resolve_issue_priority,
    resolve_prepared_run_chain,
    run_retry_parent,
    valid_sha,
    parse_pr_request,
    parse_work_schedule,
    parse_work_mode,
    parse_work_window,
    post_merge_plan,
    pr_merge_request_valid,
    qa_deploy_action,
    schedule_window_record,
    scope_digest,
    ticket_actions,
    transition,
    verify_merge_grant,
    work_item_source_valid,
    work_schedule_state,
    work_schedule_summary,
    work_window_summary,
    worker_concurrency_matches,
)
from native_health import (DISPATCH_BACKLOG_LIMIT, identify_previous_runtime_failures, quota_failure,
                           quota_assessment, run_time, sync_explore_autopilot)
from setup_workflow import WORKFLOW_VERSION, matches_scope


OPEN_STATUSES = "backlog,todo,in_progress,in_review,blocked"
ISSUE_LIST_FIELDS = (
    "id,workspace_id,project_id,identifier,title,status,priority,assignee_id,assignee_type,duplicate_of,"
    "creator_id,creator_type,requester_id,blocked_count,created_at,updated_at,revision,labels,metadata"
)
STALE_LIMIT_SECONDS = {"dev": 2 * DEV_INTERVAL_MINUTES * 60, "qa": 3600, "qa_handoff": 2 * DEV_INTERVAL_MINUTES * 60}
_TRANSIENT_META_WRITE_BACKOFF = (0.5, 1.5)
CI_INTERVAL_MINUTES = 20
MERGE_OBSERVATION_SECONDS = 15 * 60
CHECK_REGISTRATION_SECONDS = 120
ATTEMPT_RE = re.compile(r"^mtw:attempt:([0-9]+)$")
NON_CODE_INFRA_CI_FAIL_RE = re.compile(
    r"cancel|timeout|timed out|quota|429|resource_exhausted|rate limit|"
    r"runner|network|dns|connection reset|permission denied|unauthorized",
    re.I,
)
DEPLOY_CI_NAME_RE = re.compile(r"deploy|部署", re.I)
NON_CODE_CI_FAIL_RE = re.compile(
    NON_CODE_INFRA_CI_FAIL_RE.pattern + r"|deploy",
    re.I,
)
DEPLOY_NON_CODE_STEP_RE = re.compile(
    r"deploy|部署|publish\b.*\bstatus|\bbuild status\b|\bassign version\b|"
    r"\b(?:to|on)\s+host\b|\bupload\b|\bsync\b|\bssh\b|\bscp\b|\brsync\b|"
    r"\bsmoke\s+test\b|冒烟测试|\bhealth\s*check\b|健康检查|\bnotify\b|通知|feishu|slack|webhook|"
    r"\bset up job\b|\bcomplete job\b|\bcheckout\b|\bsetup-[a-z0-9_-]+\b",
    re.I,
)
DEPLOY_CODE_STEP_RE = re.compile(
    r"(?:\b(?:build|compile|compiler|bundle|pack|package|packaging|tarball|archive|"
    r"typecheck|type-check|lint|test|tests|pytest|vitest|jest|check|checks|"
    r"gate|verify|validate|deps|dependencies|codegen|generate|webpack|vite|next|tsc|ruff|mypy|eslint)\b"
    r"|编译|构建|打包|类型检查|单测|测试|校验|门禁)",
    re.I,
)


def _code_ci_failure_steps(job):
    """Return failing code-step names for an actionable CI failure job, or None if non-code."""
    job_name = (job.get("name") or "").strip()
    failed_steps = [
        (step.get("name") or "").strip()
        for step in (job.get("steps") or [])
        if step.get("conclusion") == "failure" and (step.get("name") or "").strip()
    ]
    if NON_CODE_INFRA_CI_FAIL_RE.search(job_name):
        return None
    if any(NON_CODE_INFRA_CI_FAIL_RE.search(step) for step in failed_steps):
        return None
    if not DEPLOY_CI_NAME_RE.search(job_name):
        if any(DEPLOY_CI_NAME_RE.search(step) for step in failed_steps):
            return None
        return failed_steps
    # Monolithic deploy jobs (such as Deploy dev's single `deploy` job) run both
    # code compilation/packaging/gate steps and host rollout steps. Only treat
    # failing code/build/package/gate steps as actionable CI repairs.
    if not failed_steps:
        return None
    code_steps = [
        step for step in failed_steps
        if not DEPLOY_NON_CODE_STEP_RE.search(step) and DEPLOY_CODE_STEP_RE.search(step)
    ]
    return code_steps or None


# A Python traceback printed by a failed host/deploy step means repository code
# raised, so it is an actionable repair even though the step name looks non-code.
# Lines come from `gh run view --job ID --log-failed` ("job\tstep\tTIMESTAMP text")
# or the raw job log ("TIMESTAMP text"); echoed workflow scripts carry ANSI prefixes
# and therefore never match.
_CI_LOG_PREFIX = r"(?:[^\t\r\n]*\t){0,2}(?:\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?)?"
PY_TRACEBACK_RE = re.compile(rf"^{_CI_LOG_PREFIX}Traceback \(most recent call last\):\s*$", re.M)
CI_LOG_PREFIX_RE = re.compile(rf"^{_CI_LOG_PREFIX}")
CI_LOG_ANSI_RE = re.compile(r"(?:\x1b|\^\[)\[[0-9;?]*[ -/]*[@-~]")
# Intentional rolling-release schema gate: requires an operator to apply a
# reviewed DB migration before redeploying, not a code fix from devbot.
DEPLOY_MIGRATION_GATE_RE = re.compile(
    r"Rolling release requires the database at the candidate migration heads|"
    r"Apply a separately reviewed,\s*backwards-compatible migration before retrying",
    re.I,
)
# Match the HTTP status on the exception line, never a frame number or URL.
DEPLOY_RATE_LIMIT_RE = re.compile(r"(?:[A-Za-z0-9_.]+\.)?HTTPError:[ \t]+(?:HTTP Error )?429\b")
# Pure network/timeout/SSH exception classes raised inside deploy or host smoke
# scripts point to transient host/network failures rather than a repository bug.
DEPLOY_TRACEBACK_INFRA_RE = re.compile(
    r"^(?:[A-Za-z0-9_.]+\.)?(?:TimeoutError|ConnectionRefusedError|ConnectionResetError|"
    r"ConnectionAbortedError|BrokenPipeError|ConnectTimeout|ReadTimeout|ConnectError|"
    r"ConnectionError|MaxRetryError|NewConnectionError|RemoteDisconnected|"
    r"SSLError|SSHException|NoValidConnectionsError|gaierror)\b",
    re.M,
)
TRACEBACK_EXCERPT_LINES = 60
TRACEBACK_EXCERPT_CHARS = 4000
TRACEBACK_CHAIN_MARKERS = {
    "The above exception was the direct cause of the following exception:",
    "During handling of the above exception, another exception occurred:",
}


def traceback_excerpt(log):
    """Classify the final Python exception chain before truncating it for CI repair."""
    if not isinstance(log, str):
        return None
    lines = []
    in_traceback = infrastructure = False
    separator = None
    for raw in log.splitlines():
        if PY_TRACEBACK_RE.fullmatch(raw):
            if separator:
                lines.extend(("", separator, ""))
            else:
                # A new attempt supersedes any earlier, recovered failure.
                lines = []
                infrastructure = False
            separator = None
            in_traceback = True
            lines.append("Traceback (most recent call last):")
            continue
        if not lines:
            continue
        line = CI_LOG_ANSI_RE.sub("", CI_LOG_PREFIX_RE.sub("", raw, count=1)).rstrip()
        if not in_traceback:
            if line:
                separator = line if line in TRACEBACK_CHAIN_MARKERS else None
            continue
        lines.append(line)
        if line and not line[0].isspace():
            in_traceback = False
            if DEPLOY_RATE_LIMIT_RE.match(line) or DEPLOY_TRACEBACK_INFRA_RE.match(line):
                infrastructure = True
    if not lines or infrastructure:
        return None
    text = "\n".join(lines[:TRACEBACK_EXCERPT_LINES]).replace("```", "'''")
    if len(lines) > TRACEBACK_EXCERPT_LINES or len(text) > TRACEBACK_EXCERPT_CHARS:
        text = text[:TRACEBACK_EXCERPT_CHARS].rstrip() + "\n…（已截断）"
    return text
QA_SESSION_MARKER_RE = re.compile(r"^MTW_QA_SESSION\s+(\S+)\s+(\S+)\s*$", re.M)
CI_REPAIR_MARKER_RE = re.compile(r"^MTW_BRANCH_CI\s+(\S+)\s+([0-9a-f]{40})\s+(\S+)\s*$", re.M)
FEATURE_ID_RE = re.compile(
    rf"(?:功能\s*ID[：:]\s*`?|{multica_api.QA_TITLE_PREFIX})" r"([a-z0-9][a-z0-9._-]{1,80})"
)
REFACTOR_TARGET_RE = re.compile(
    rf"(?:重构目标\s*ID[：:]\s*`?|{multica_api.QA_TITLE_PREFIX}refactor:)" r"([a-z0-9][a-z0-9._-]{1,100})"
)
QA_REFACTOR_EVERY = 4
REFACTOR_IGNORED_DIRS = frozenset({
    ".git", ".github", ".mtw", ".multica", ".vscode", ".idea", ".cursor", ".agents",
    "node_modules", "dist", "build", "out", "coverage", "__pycache__", ".venv", "venv",
    "vendor", "third_party", "docs", "assets", "public", "static",
})
REFACTOR_CONTAINER_DIRS = frozenset({
    "src", "apps", "packages", "services", "libs", "modules", "server", "client",
    "backend", "frontend", "web", "api", "core", "app", "internal", "pkg", "cmd",
})
REFACTOR_LENSES = (
    (
        "duplicate-systems",
        "多套系统与重复实现收敛",
        "排查同一职责存在多套并行实现、新旧方案并存未下线、重复封装或重复状态/请求/配置层，给出安全收敛为单一实现的重构方案",
    ),
    (
        "legacy-dead-code",
        "遗留代码与废弃兼容层清理",
        "排查长期未被引用的旧模块、历史兼容分支、废弃开关残留、僵尸逻辑与复制粘贴代码，核实动态引用边界后减量清理",
    ),
    (
        "architecture-bloat",
        "模块边界与代码质量简化优化",
        "排查上帝文件、循环依赖、过度抽象层层透传、复杂绕路、职责错位或紧耦合链路，用更直接、更简单、更少代码量且行为等价的结构替代",
    ),
    (
        "perf-memory-structure",
        "结构性性能与内存占用优化",
        "排查大对象常驻内存、无界缓存或未释放监听、重复深拷贝/序列化、冗余依赖包与低效数据结构导致的内存/CPU/体积开销",
    ),
)
CLI_WORKFLOW_REFACTOR_LENSES = (
    (
        "workflow-prompt-efficiency",
        "工作流提示词与调度回合净化",
        "排查指令模板与脚本入口中的冗余提示词、串行多步 CLI 往返、可前置的确定性校验及易引发打回或误报 need-human 的歧义规则，在严守契约测试与安全边界的前提下压缩交互轮次与 Token 开销",
    ),
)
# Large-module maintenance sweep: roughly every 48h one module gets a single
# read-only session that walks the whole checklist below and files each finding
# as its own ticket. It reuses the refactor-capable QA worker.
QA_SWEEP_INTERVAL = timedelta(hours=48)
SWEEP_TARGET_RE = re.compile(
    rf"(?:维护目标\s*ID[：:]\s*`?|{multica_api.QA_TITLE_PREFIX}sweep:)" r"([a-z0-9][a-z0-9._-]{1,100})"
)
SWEEP_CHECKLIST = (
    (
        "dead-code",
        "删除死代码",
        "用 git grep 和引用链核实未被引用的文件、导出、路由、组件、配置项与脚本，先排除动态导入、反射、路由/配置注册、CLI 入口和外部调用再列删除清单",
        "`opt`，正文末尾附“delete half the codebase without breaking anything”",
    ),
    (
        "fuzz-crash",
        "模糊测试找崩溃",
        "对本模块的公开入口（接口参数、表单、文件/消息解析、URL 与路由参数）构造边界值、超长、畸形编码、空值、类型错乱和随机组合输入；仅在授权测试环境且已核实部署版本等于远端 HEAD 时发起，否则只做代码层未处理异常与崩溃路径审计",
        "可复现的崩溃、500、白屏或未捕获异常用 `bug`（附最小复现输入与版本）；缺少可持续运行的 fuzz/属性测试用 `testcase`",
    ),
    (
        "inline-shipped-experiments",
        "内联已全量实验",
        "排查功能开关、A/B 实验、灰度配置和环境变量开关中已 100% 放量、默认值长期固定或已无回退需要的分支，核对开关配置来源与最近提交",
        "`opt`：内联胜出分支，删除开关、对照组代码及相关配置与测试桩，正文末尾附“delete half the codebase without breaking anything”",
    ),
    (
        "flaky-tests",
        "修复不稳定测试",
        "用 `gh run list` / `gh run view` 只读查询近期 CI 中同一 SHA 重跑后通过、或时过时败的本模块相关作业与用例，并排查依赖时间、随机数、执行顺序、网络、共享状态或固定 sleep 的用例",
        "测试自身不稳定用 `testcase`（写明失败率、作业与用例名、根因假设）；产品代码竞态导致用 `bug`",
    ),
    (
        "ci-speed",
        "优化 CI 速度",
        "只读分析 `.github/workflows` 与近期 `gh run list --json` / `gh run view` 的作业和步骤耗时，定位与本模块相关的最慢作业、重复安装或构建、缓存未命中、可并行或可按路径过滤跳过的步骤",
        "`opt`（性能类，写明基线耗时与预期收益）",
    ),
    (
        "bundle-size",
        "缩减包体积",
        "只读审查本模块的依赖声明、重型依赖、整包导入、未按需或懒加载的大组件与静态资源，可对照测试环境已部署产物或 CI 构建产物体积；非前端模块看依赖、镜像或发布产物体积",
        "`opt`（性能类，写明当前体积基线与测量方式）",
    ),
    (
        "docs-sync",
        "保持文档最新",
        "对照 README、docs/、AGENTS.md、.mtw/verify/、接口注释与配置样例，核实其与本模块现行代码、命令、环境变量、接口和行为是否一致",
        "文档漂移用 `opt`（写明过时段落、现行事实与证据路径）；功能清单漂移用 `catalog`",
    ),
)
ISSUE_WORKSPACE_PREFIX = "MTW_ISSUE_WORKSPACE "
VERIFY_DELIVERY_ALLOW = "MTW_VERIFY_DELIVERY allow"
QA_SESSION_LABEL = EXPLORE_LABEL
NEED_HUMAN_LABEL = "mtw:need-human"
NOTICE_KEY = "mtw_pending_human_notice"
DEV_BYPASS_LIMIT = 8
STAGE_LABELS = set(POLICY["stage_roles"].keys())
TYPE_LABELS = {
    "mtw:type:bug",
    "mtw:type:feature",
    QA_OPTIMIZATION_LABEL,
    TESTCASE_LABEL,
    CATALOG_LABEL,
    CI_REPAIR_LABEL,
    PR_MERGE_LABEL,
    *EXPLORE_LABELS,
    CONTROL_LABEL,
}
SOURCE_LABELS = set(CONTRACT_SOURCE_LABELS)


def _todo_role(status, labels):
    if status != "todo" and not (status == "backlog" and ISSUE_BUG_SOURCE_LABEL in labels):
        return None
    if CATALOG_LABEL in labels:
        return "scan"
    if TESTCASE_LABEL in labels:
        return "testcase"
    return "dev"


def _is_sweep_qa_session(item):
    title = item.get("title") or ""
    desc = item.get("description") or ""
    return "qa_mode=sweep" in desc or " sweep:" in title


def _is_refactor_qa_session(item):
    """Read-only code audit (per-module refactor or large-module sweep): no deploy wait, refactor-capable worker."""
    title = item.get("title") or ""
    desc = item.get("description") or ""
    return "qa_mode=refactor" in desc or " refactor:" in title or _is_sweep_qa_session(item)


def _qa_feature(item):
    if target := qa_history.structured_target(item):
        return target[0]
    desc = item.get("description") or ""
    # Prefer the exact ID over the legacy title regex, which truncates mixed case.
    match = (re.search(r"^- 功能 ID：`([^`\r\n]+)`", desc, re.M)
             or FEATURE_ID_RE.search((item.get("title") or "") + "\n" + desc))
    return match[1] if match else None


def _qa_eligibility(item):
    path = qa_paths.read_marker(item)
    if _is_sweep_qa_session(item):
        return lambda worker: worker.get("has_qa_sweep", False)
    if _is_refactor_qa_session(item):
        return lambda worker: worker["has_qa_refactor"]
    if path or issue_meta(item).get("mtw_qa_retry"):
        return lambda worker: worker["qa_paths"] and qa_paths.supports(worker, path)
    return None


_QA_PRIORITY_RE = re.compile(
    r"(?:模块优先级|优先级)[：:\s`*]*(?<![A-Za-z0-9])(P[012])(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])\[(P[012])\]"
)


def _module_keywords(dispatcher, sha):
    """Offline module-only discovery does not require a feature catalog."""
    catalog = getattr(dispatcher, "_exploration_catalog", None)
    if catalog is None:
        return None
    try:
        catalog(sha)
    except (ValueError, RuntimeError, GitHubReadUnavailable, subprocess.TimeoutExpired):
        return None
    return getattr(dispatcher, "_priority_keywords", None)


def _qa_issue_priority_rank(item, *, keywords=None):
    """Extract explicit native priority or core-module priority rank (-1=urgent, 0=high/P0, 1=medium/P1, 2=low/P2)."""
    native_prio = str(item.get("priority") or "").strip().lower()
    if native_prio in ISSUE_PRIORITY_RANK:
        return ISSUE_PRIORITY_RANK[native_prio] - 1
    title = item.get("title") or ""
    desc = item.get("description") or ""
    text = title + "\n" + desc
    m = _QA_PRIORITY_RE.search(text)
    if m:
        label = m.group(1) or m.group(2)
        return PRIORITY_RANK[label]
    if _is_refactor_qa_session(item):
        mod_m = re.search(r"审计代码范围[：:\s*]*`([^`\r\n]+)`", desc)
        if mod_m:
            return module_priority_rank(mod_m.group(1), keywords=keywords)
    cat_m = re.search(r"功能分类[：:\s*]*([^（\r\n]+)", desc)
    fid_m = _qa_feature(item)
    return feature_priority_rank(
        cat_m.group(1).strip() if cat_m else "",
        {"id": fid_m if fid_m else "", "name": title}, keywords=keywords,
    )[0]


def _qa_effective_revisit_key(ts, prio_rank):
    """Bias already-tested revisit order toward core modules (P0 -14d, P1 -7d, P2 0d) without starving secondary modules."""
    bias_days = {0: 14, 1: 7, 2: 0}.get(prio_rank, 0)
    if isinstance(ts, str) and ts.strip():
        try:
            dt = parse_iso(ts)
            if dt is not None:
                return (0, format_utc(dt - timedelta(days=bias_days)), prio_rank)
        except Exception:
            pass
    return (1, ts or "", prio_rank)


def _refactor_slug(value):
    raw = (value or "").strip().strip("/")
    if not raw or raw == ".":
        return "repo-root"
    slug = re.sub(r"[^a-z0-9._-]+", "-", raw.lower()).strip(".-_")
    return (slug[:60] or "repo-root")


def qa_deploy_record(meta, tip, now, run_id=None):
    """Count distinct QA runs waiting on one branch tip, never time spent on older builds."""
    old = parse_json_str(meta.get("mtw_native_deploy_wait"))
    if (not isinstance(old, dict) or old.get("tip") != tip
            or type(old.get("since")) is not int or not 0 < old["since"] <= now
            or type(old.get("count")) is not int or old["count"] < 0):
        old = dict(tip=tip, since=now, count=0)
    if run_id and run_id != old.get("run_id"):
        return dict(old, count=old["count"] + 1, run_id=run_id)
    return old


def _previous_timed_window(window, period):
    """A temporary deadline yields to the next slot, even if its automatic drain never paused."""
    if (not period["in_window"] or window.get("state") != "armed"
            or window.get("origin") not in (None, "schedule")):
        return False
    draining = window.get("mode") == "drain"
    mode = window.get("window_mode") if draining else window.get("mode")
    if mode not in ("run_for", "pause_at"):
        return False
    # The drain can be recorded late. Prefer the deadline over the first dispatch poll.
    deadline = window.get("intake_until") if draining else window.get("pause_at")
    if draining and not deadline:
        armed = parse_iso(window.get("armed_at"))
        return armed is not None and armed < period["period_start"]
    cutoff = parse_iso(deadline)
    return cutoff is not None and cutoff <= period["period_start"]


def compact_json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _evidence_digest(raw):
    # Keep only a digest in the marker. Platform metadata has an 8 KiB limit.
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _handoff_index(meta, ticket, owner, next_key):
    """Bind long indexes only for proved worker handoffs. A poll can still need to write its full index."""
    if (not owner or not isinstance(next_key, str) or len(next_key) < 128 or meta.get("mtw_ticket") != ticket
            or meta.get("mtw_consumed") == ticket or not next_key.startswith(ticket + "|")):
        return next_key
    claim = parse_json_str(meta.get("mtw_native_claim"))
    if (isinstance(claim, dict) and claim.get("state") == "assigned" and claim.get("run_id")
            and claim.get("ticket") == ticket and claim.get("agent") == owner):
        return _evidence_digest(next_key)
    return next_key


# Keep these inputs until the handoff is consumed. An interruption must not
# invalidate the only proof that the previous worker finished successfully.
_INTAKE_EVIDENCE_KEYS = ("mtw_intake_after", "mtw_intake_requests", "mtw_intake_receipt")
_DELIVERY_EVIDENCE_KEYS = ("mtw_review_input", "mtw_delivery", "mtw_tested", "mtw_reviewed")


def _retire_fields(plan):
    ticket = plan.get("ticket")
    if not ticket or plan.get("already_consumed") or not plan.get("owner"):
        return ()
    if plan.get("result") == ticket + ":done" and plan.get("next_status") in ("todo", "in_review"):
        return _INTAKE_EVIDENCE_KEYS
    if plan.get("result") == ticket + ":published" and "mtw:verify:ci" in plan.get("add_labels", ()):
        return _DELIVERY_EVIDENCE_KEYS
    return ()


def parse_attempt(labels_set):
    nums = []
    for name in labels_set:
        m = ATTEMPT_RE.fullmatch(name)
        if m:
            nums.append(int(m.group(1)))
    return max(nums) if nums else 0


def parse_issue_workspace_marker(lines):
    markers = [line.removeprefix(ISSUE_WORKSPACE_PREFIX) for line in lines if line.startswith(ISSUE_WORKSPACE_PREFIX)]
    if len(markers) != 1:
        return None
    data = parse_json_str(markers[0])
    return data if isinstance(data, dict) else None


def repo_slug(repository):
    return repository.removeprefix("github.com/").strip("/")


def terminal_result(ticket: str, raw: str | None, run: dict, *, meta=None) -> str | None:
    """Classify only the current ticket and provider fields from its pinned Run."""
    prefix = ticket + ":"
    result = raw[len(prefix):] if isinstance(raw, str) and raw.startswith(prefix) else None
    # An explicit decision or consent request may have landed before the
    # final result write failed. Provider hints must not override it.
    if meta and ticket_actions(meta, ticket):
        return "human"
    if result == "provider_limit":
        # This is an exact worker outcome, not a substring match on a log.
        return "quota"
    if result in (None, "", "human", "blocked", "failed", "retry"):
        if any(quota_failure(run.get(k)) for k in ("failure_reason", "error")):
            return "quota"
    return PROVIDER_RESULTS.get(result, result)


def next_quota_reset_unix(now):
    tz = ZoneInfo(POLICY["quota_reset_timezone"])
    local = now.astimezone(tz)
    hour, minute = (int(x) for x in POLICY["quota_reset_time"].split(":"))
    target = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return int(target.timestamp()), target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class WriteBudgetExhausted(Exception):
    """Raised when a single bounded pass reaches its write budget."""


class IssueReadError(RuntimeError):
    """Only a named issue read failed. Never downgrade a CONTROL or write failure."""


class WorkspaceUnavailable(ValueError):
    """A registered worktree cannot safely be routed to an arbitrary machine."""


class IssueMetadataCapacityError(RuntimeError):
    """One specific write was rejected. Earlier handoff writes may have succeeded."""

    def __init__(self, issue_id, key):
        super().__init__("Issue metadata exceeds the 8KB size limit")
        self.issue_id = issue_id
        self.key = key


class DispatcherIO:
    """Thin boundary over multica CLI, gh CLI, and wall-clock time."""

    def __init__(self, *, cli_fn=None, gh_fn=None, now_fn=None):
        self._cli = cli_fn or multica_api.cli
        self._gh = gh_fn or self._default_gh
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    def now(self):
        return self._now()

    def cli(self, *args, stdin=None, json_output=True):
        return self._cli(*args, stdin=stdin, json_output=json_output)

    def _default_gh(self, *args, parse_json=True):
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        if result.returncode:
            checks = negative_checks(args, result) if parse_json else None
            if checks is not None:
                return checks
            raise RuntimeError(f"gh {args[:2]}: {result.stderr.strip()}")
        if not parse_json:
            return result.stdout.strip()
        return json.loads(result.stdout) if result.stdout.strip() else None

    def gh(self, *args, parse_json=True):
        return self._gh(*args, parse_json=parse_json)


class NativeDispatcher:
    """Deterministic, stateless single-pass coordinator backed solely by Multica Issues."""

    def __init__(self, config, *, mode, io=None, task_id=None, claimed_run_id=None, dry_run=False, notifier=None):
        self.config = dict(config)
        self.config.setdefault("workflow_version", WORKFLOW_VERSION)
        self.mode = mode
        self.runtime_home = None
        self.config_home = None
        self._trial_assignments = {}
        self.io = io or DispatcherIO()
        self.task_id = task_id
        self.claimed_run_id = claimed_run_id
        self.require_live_trigger = False
        self._description_cache = {}
        self._qa_history_hints = {}
        self._running_snapshot = {}
        self.dry_run = dry_run
        self.notifier = notifier
        self.workspace = config["workspace"]
        self.project = config["project"]
        self.repository = config["repository"]
        self.repo = repo_slug(self.repository)
        self.branch = config["branch"]
        self.tech_lead = config["tech_lead"]
        self.control_id = config["control_issue"]
        self.dispatcher_id = config["dispatcher_agent"]
        self.explore_agent_id = config.get("explore_agent") or self.dispatcher_id
        self.actor_id = self.explore_agent_id if mode in ("qa", "qa_handoff") else self.dispatcher_id
        self.scope = config["native_scope"]
        self.merge_policy = config.get("merge_policy", "manual")
        self.ci_policy = ci_settings(config.get("ci_mode", "configured"), config.get("ci_checks", []))
        self.excluded_labels = set(config.get("excluded_labels", ["ai-fix"]))
        self.qa_origin_ids = set(config.get("qa_origin_agent_ids", []))
        self.issue_origin_ids = set(config.get("issue_origin_agent_ids", []))
        self.test_origin_ids = set(config.get("test_origin_agent_ids", []))
        self.ci_workers = dict(config.get("ci_workers", {}))
        self.pools = {k: list(v) for k, v in (config.get("pools") or {}).items()}
        issuebot_agent = config.get("issuebot_agent")
        if isinstance(issuebot_agent, dict) and issuebot_agent.get("id") and "issue" not in self.pools:
            self.pools["issue"] = [dict(issuebot_agent)]
        if "test" in self.pools and "testcase" not in self.pools:
            self.pools["testcase"] = list(self.pools["test"])
        self.scan_publish = config.get("scan_publish", "deny")
        self.test_publish = config.get("test_publish", "skip")
        self.unified_intake = bool(config.get("unified_intake"))
        self.verify_origin_ids = (
            set(config.get("verify_origin_agent_ids", []))
            | {w["id"] for w in self.pools.get("verify", []) if isinstance(w, dict) and w.get("id")}
        )
        self.writes = 0
        self.write_limit = self._compute_write_limit()
        self.label_ids = None
        self.report = {
            "mode": mode,
            "dry_run": dry_run,
            "scope": self.scope,
            "actions": [],
            "handoffs": 0,
            "dispatched": 0,
            "closed": 0,
            "waiting": 0,
            "blocked": [],
            "scanned": 0,
            "eligible": 0,
            "preflight_blocked": 0,
            "unconsumed_handoffs": 0,
            "autopilot_status": "unknown",
            "latest_run_status": "unknown",
            "pending_or_running": 0,
            "exit_reason": "completed",
            "writes": 0,
            "notifications": {"sent": 0, "skipped_dedupe": 0, "failed": 0, "dry_run": 0, "events": []},
        }
        self._autopilots = {}
        self._scan_autopilot = None
        self._test_autopilot = None
        self._agents_by_id = {}
        self._runtimes_by_id = {}
        self._pool_status = {}
        self._last_assigned = {}
        self._routing_issues = set()
        self._routing_history = {}
        self._worker_profiles = {}
        self._selection = {}
        self._assigned_files = {}
        self._overlap_waits = []
        self._control_meta = {}
        self._dev_bypasses = 0
        self._maintenance = ""
        self._drain_stalled = {}
        self._system_blocked = {}
        self._capacity_blocks = {}
        self._gh_cache = {}
        self._inactive_notices = set()
        self._failed_alerts = set()
        self._completion_since = None
        self._role_pool_alerted = set()
        self._waited_for_worker = False
        self._observations = None
        self._recent_activity = None
        self._solutions = None
        self._tuning = None
        self._history_view = None
        self._route_tags = {}
        self._retry_tags = {}
        self._drain_started_in_pass = False
        self._work_window_notified = False
        self._all_issues_cache = None
        self._last_qa_tip = None
        self._explore_intake_created = False

    def _compute_write_limit(self):
        if self.mode in ("qa", "qa_handoff"):
            slots = [w.get("max_concurrent_tasks", 1) for w in self.pools.get("qa", [])]
            if any(s > 1 for s in slots):
                return min(160, max(POLICY["qa_parallel_max_writes_per_pass"], 12 * sum(slots)))
        elif self.mode == "dev":
            dev_roles = (
                ("dev", "review", "verify", "deliver", "scan", "testcase", "qa", "issue")
                if self.unified_intake
                else ("dev", "review", "verify", "deliver")
            )
            slots = [
                w.get("max_concurrent_tasks", 1)
                for role in dev_roles
                for w in self.pools.get(role, [])
            ]
            if any(s > 1 for s in slots):
                return min(160, max(POLICY["dev_parallel_max_writes_per_pass"], 8 * sum(slots)))
        return POLICY["max_writes_per_pass"]

    def _note(self, kind, **details):
        self.report["actions"].append(dict(kind=kind, **details))

    def _observe(self, item, kind, *, claim=None, reason=None):
        if self._observations is None:
            return
        try:
            if (item.get("project_id") != self.project or item.get("workspace_id", self.workspace) != self.workspace
                    or issue_meta(item).get("mtw_native_scope") != self.scope):
                return
            row = dispatch_metrics.event(item, kind, self.io.now(), claim=claim, reason=reason)
            if row:
                if kind == "assigned" and reason in worker_routing.REASONS:
                    row["selection"] = reason
                if kind == "assigned" and claim and claim.get("agent") and not claim.get("trial"):
                    group = self._route_tags.pop((item["id"], claim["agent"]), None)
                    if group:
                        row["route_key"] = group
                    previous = parse_ticket(claim.get("previous_ticket"))
                    if (previous and previous["agent"] == claim["agent"] and previous["role"] == claim["role"]
                            and claim.get("retry_kind") in ("network", "environment")):
                        row["retry_key"] = dispatch_feedback.retry_key(
                            claim["role"], claim.get("stage"), claim["agent"],
                            self._worker_runtime_id(claim["agent"]), claim["retry_kind"])
                elif kind == "retry":
                    tag = self._retry_tags.pop((item["id"], issue_meta(item).get("mtw_ticket")), None)
                    if tag:
                        row.update(tag)
                self._observations.append(row)
        except dispatch_metrics.ERRORS:
            self._note("progress_observation_unavailable")

    def _block(self, item_id, reason):
        blocked = self.report["blocked"]
        entry = {"id": item_id, "reason": reason}
        if len(blocked) < 50 and entry not in blocked:
            blocked.append(entry)

    def _advisory_history(self):
        if self._observations is None:
            return None
        if self._history_view is None:
            self._history_view = controller_history(self.runtime_home, self.scope)
        return self._history_view

    def _activity_for(self, iid, claim, run):
        if self._recent_activity is None:
            self._recent_activity = run_activity.load(self.runtime_home, self.scope, self.io.now().timestamp(),
                                                      snapshot=self._advisory_history())
        return run_activity.lookup(self._recent_activity, self.scope, iid, claim, run)

    def _tuning_rules(self):
        if self.dry_run or self._observations is None or not self.runtime_home:
            return {}
        if self._tuning is None:
            self._tuning = dispatch_feedback.read(self.runtime_home, self.scope, self.control_id,
                                                  self.io.now().timestamp(), snapshot=self._advisory_history())
        return self._tuning

    # ------------------------------------------------------------------
    # Feishu notifications (strictly non-blocking)
    # ------------------------------------------------------------------
    def _agent_owner_id(self, agent_id):
        if not agent_id:
            return None
        agent = self._agents_by_id.get(agent_id)
        if not agent:
            return None
        if agent.get("owner_id"):
            return agent["owner_id"]
        rt = self._runtimes_by_id.get(agent.get("runtime_id"))
        return rt.get("owner_id") if rt else None

    def _agent_name(self, agent_id):
        if not agent_id:
            return None
        agent = self._agents_by_id.get(agent_id)
        if agent and agent.get("name"):
            return agent["name"]
        for members in self.pools.values():
            for entry in members:
                if entry.get("id") == agent_id:
                    return entry.get("name") or agent_id
        return agent_id

    def _worker_matches_creator(self, item, worker):
        """Prefer the human requester on delegated intake. Unknown owners never match."""
        if CREATOR_ROUTE_LABEL not in issue_labels(item):
            return True
        owner = issue_creator_owner(item, self.scope, self._agent_owner_id)
        return bool(owner and self._agent_owner_id(worker["id"]) == owner)

    def _human_assignee(self, item):
        if CREATOR_ROUTE_LABEL not in issue_labels(item):
            return self.tech_lead
        owner = issue_creator_owner(item, self.scope, self._agent_owner_id)
        return owner if owner and not self._is_agent_id(owner) else None

    def _dispatcher_owner_id(self):
        if self.config.get("owner"):
            return self.config["owner"]
        owner = self._agent_owner_id(self.dispatcher_id)
        if owner:
            return owner
        for ap in self._autopilots.values():
            if ap.get("created_by_type") == "member" and ap.get("created_by_id"):
                return ap["created_by_id"]
            if ap.get("created_by"):
                return ap["created_by"]
            if ap.get("owner_id"):
                return ap["owner_id"]
        return self.tech_lead

    def _is_agent_id(self, uid):
        if not uid:
            return False
        if uid == self.dispatcher_id or uid in self._agents_by_id:
            return True
        if (uid in self.qa_origin_ids or uid in self.issue_origin_ids
                or uid in self.test_origin_ids or uid in self.verify_origin_ids):
            return True
        return any(entry.get("id") == uid for members in self.pools.values() for entry in members)

    @staticmethod
    def _ticket_agent_id(ticket):
        if not isinstance(ticket, str) or "." not in ticket:
            return None
        parts = ticket.split(".")
        return parts[-1] if len(parts) >= 4 and parts[-1] else None

    def _notify(self, *, event_type, reason, target_user_ids=(), fallback_user_ids=(),
                dedupe_key=None, issue=None, pr_number=None, pr_url=None, commit_sha=None,
                agent_name=None, details=None, action_hint=None, route=None):
        if self.dry_run or self.mode == "audit":
            return None
        if self.notifier is None:
            self.report["notifications"]["unconfigured"] = True
            return None
        if not route:
            if reason.startswith(("ci_", "github_", "merge", "pr_")) or event_type == "manual_merge":
                route = "repository"
            elif "deploy" in reason:
                route = "deployment"
            elif reason.startswith("qa_exhausted_"):
                route = {"wait_account": "identity", "wait_benefit": "billing",
                         "wait_guard": "environment"}.get(reason.removeprefix("qa_exhausted_"), "fixture")
            elif event_type == "system_block":
                route = "admin"
            elif event_type == "worker_alert":
                route = "quota" if "quota" in reason else "runtime"
            elif event_type == "work_window":
                route = "work_window"
        clean_targets = list(dict.fromkeys(uid for uid in target_user_ids if uid and not self._is_agent_id(uid)))
        clean_fallbacks = [uid for uid in fallback_user_ids if uid and not self._is_agent_id(uid)]
        if event_type not in ("work_window", "issue_completed"):
            if self.tech_lead and self.tech_lead not in clean_fallbacks:
                clean_fallbacks.append(self.tech_lead)
            admin = self._dispatcher_owner_id()
            if admin and admin not in clean_fallbacks:
                clean_fallbacks.append(admin)
        try:
            res = self.notifier.notify(
                route=route,
                event_type=event_type,
                repository=self.repository,
                branch=self.branch,
                reason=reason,
                target_user_ids=clean_targets,
                fallback_user_ids=clean_fallbacks,
                dedupe_key=dedupe_key,
                issue={k: issue.get(k) for k in ("id", "identifier", "title")} if issue else None,
                pr_number=pr_number,
                pr_url=pr_url,
                commit_sha=commit_sha,
                agent_name=agent_name,
                details=details,
                action_hint=action_hint,
            )
        except Exception as exc:
            res = {"status": "failed", "event_type": event_type, "reason": reason, "error": str(exc)}
        if not isinstance(res, dict):
            return None
        st = res.get("status")
        if event_type == "manual_merge" and issue:
            iid = issue["id"]
            key = "mtw_pending_manual_merge"
            pending = issue_meta(issue).get(key)
            if st in ("failed", "unmapped"):
                self._failed_alerts.add(iid)
                value = compact_json(dict(pr=pr_number, commit=commit_sha, ticket=issue_meta(issue).get("mtw_ticket")))
                if pending != value and self.writes < self.write_limit:
                    try:
                        self._set_meta(iid, key, value)
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        self._note("notice_retry_pending", issue=iid)
            elif st in ("sent", "skipped_dedupe") and pending and self.writes < self.write_limit:
                try:
                    if issue_meta(self._get_issue(iid)).get(key) == pending:
                        self._delete_meta(iid, key)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    self._failed_alerts.add(iid)
        bucket = self.report["notifications"]
        if st in ("failed", "unmapped"):
            if event_type not in ("work_window", "issue_completed"):
                self._failed_alerts.add((issue or {}).get("id", self.control_id))
            if st == "unmapped":
                bucket["unmapped"] = bucket.get("unmapped", 0) + 1
        if st in ("sent", "skipped_dedupe", "failed", "dry_run"):
            bucket[st] += 1
        if len(bucket["events"]) < 50:
            compact = {k: v for k, v in res.items() if k != "card"}
            bucket["events"].append(compact)
        return res

    def _completion_enabled(self):
        if self.dry_run or self.mode == "audit" or self.notifier is None:
            return False
        config = getattr(self.notifier, "config", None)
        return config is None or (config.get("enabled") and config.get("events", {}).get("issue_completed", True))

    def _completion_recipient(self, item):
        meta = issue_meta(item)
        if (item.get("project_id") != self.project or meta.get("mtw_native_scope") != self.scope
                or ISSUE_BUG_SOURCE_LABEL not in issue_labels(item)):
            return None
        if MANUAL_INTAKE_KEY in meta:
            origin = parse_json_str(meta[MANUAL_INTAKE_KEY])
            if (not issuebot_source_valid(item, self.issue_origin_ids, self.scope, self.project)
                    or external_intake.KEY in meta or not isinstance(origin, dict)
                    or not isinstance(origin.get("run"), str) or not origin["run"].strip()):
                return None
        elif external_intake.KEY in meta:
            if item.get("creator_type") == "agent" and item.get("requester_id") is None and not self._agents_by_id:
                self._inspect_pools()
        else:
            return None
        owner = issue_creator_owner(item, self.scope, self._agent_owner_id)
        return owner if owner and owner == owner.strip() and not self._is_agent_id(owner) else None

    def _notify_completion(self, item):
        """Return True when a later scan must retry. The receipt outlives local dedupe."""
        if not self._completion_enabled():
            return
        iid = item.get("id")
        try:
            meta = issue_meta(item)
            ticket = meta.get("mtw_ticket")
            if not iid or item.get("status") != "done":
                return
            owner = self._completion_recipient(item)
            if not owner:
                return
            receipt = compact_json(dict(ticket=ticket, owner=owner))
            if meta.get("mtw_completion_notified") == receipt:
                return
            # A stale list row must never announce a reopened or reassigned request.
            with multica_api.uncached_reads():
                fresh = self._get_issue(iid)
                current = issue_meta(fresh)
                if (fresh.get("id") != iid or fresh.get("status") != "done" or current.get("mtw_ticket") != ticket
                        or self._completion_recipient(fresh) != owner
                        or current.get("mtw_completion_notified") == receipt):
                    return
                if external_intake.KEY in current and not external_intake.signed_by(
                        self.io.cli, fresh, self.scope, self.project, self.issue_origin_ids):
                    return True
            if self.writes >= self.write_limit:
                raise WriteBudgetExhausted()
            pr_number, commit = None, None
            raw_merged = current.get("mtw_merged")
            merged = raw_merged.split(":") if isinstance(raw_merged, str) else []
            if len(merged) == 2 and merged[0].isdigit() and valid_sha(merged[1]):
                pr_number, commit = int(merged[0]), merged[1]
            key = hashlib.sha256(receipt.encode()).hexdigest()[:32]
            response = self._notify(
                event_type="issue_completed", reason="manual_issue_completed", issue=fresh,
                target_user_ids=[owner], dedupe_key=f"issue_completed:{self.scope}:{iid}:{key}",
                pr_number=pr_number,
                pr_url=f"https://github.com/{self.repo}/pull/{pr_number}" if pr_number else None,
                commit_sha=commit,
                details=["处理结果：工单已完成。" + ("关联改动已合并。" if pr_number else "")],
            )
            if isinstance(response, dict) and response.get("status") in ("sent", "skipped_dedupe"):
                self._set_issue_meta_resilient(fresh, "mtw_completion_notified", receipt, next_status="done")
                return
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError,
                subprocess.SubprocessError, WriteBudgetExhausted):
            pass
        self._note("completion_notice_retry_pending", issue=iid)
        return True

    def _retry_completion_notifications(self, until=None):
        if self.mode != "dev" or not self._completion_enabled():
            return
        # Use the same half-open interval for every page. On first activation,
        # cover one dispatch interval, never replay the project's full history.
        until = (until or self.io.now()).replace(microsecond=0)
        health = parse_json_str(self._control_meta.get("mtw_native_health"))
        since = parse_iso(health.get("completion_since")) if isinstance(health, dict) else None
        if not since or since > until:
            since = until - timedelta(minutes=DEV_INTERVAL_MINUTES)
        self._completion_since = format_utc(since)
        if since == until or self.writes >= self.write_limit:
            return

        def recent(*args):
            return self.io.cli(*args, "--updated-since", format_utc(since), "--updated-until", format_utc(until))

        try:
            items = multica_api.paginate_issues(recent, project=self.project, statuses="done", fields=ISSUE_LIST_FIELDS)
            pending = False
            for item in items:
                if self.writes >= self.write_limit:
                    return
                updated = parse_iso(item.get("updated_at"))
                if updated and since <= updated < until and self._notify_completion(item):
                    pending = True
            if not pending:
                self._completion_since = format_utc(until)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, subprocess.SubprocessError):
            self._note("completion_notice_scan_pending")

    def _notify_system_block(self, target_id, reason, *, issue=None, agent_id=None, details=None):
        if not actionable_system_block(reason):
            return
        targets = []
        if agent_id:
            owner = self._agent_owner_id(agent_id)
            if owner:
                targets.append(owner)
        admin = self._dispatcher_owner_id()
        if admin:
            targets.append(admin)
        if self.tech_lead:
            targets.append(self.tech_lead)
        pr = issue_meta(issue or {}).get("mtw_pr")
        if issue and PR_MERGE_LABEL in issue_labels(issue):
            request = parse_pr_request(self._ensure_description(issue, ignore_errors=True))
            pr = request.get("number") if request else None
        number = int(pr) if isinstance(pr, str) and re.fullmatch("[1-9][0-9]{0,10}", pr) else None
        self._notify(
            event_type="system_block",
            pr_number=number, pr_url=f"https://github.com/{self.repo}/pull/{number}" if number else None,
            reason=reason,
            target_user_ids=targets,
            fallback_user_ids=[self.tech_lead],
            dedupe_key=f"system_block:{self.scope}:{target_id}:{reason}",
            issue=issue,
            agent_name=self._agent_name(agent_id) if agent_id else None,
            details=details,
        )

    def _blocked_handoff(self, item, reason):
        # These states cannot be repaired by reissuing a ticket. Leave ownership
        # and evidence untouched and let subsequent passes notice a correction.
        self._block(item["id"], reason)
        self._system_blocked[item["id"]] = reason
        claim = parse_json_str(issue_meta(item).get("mtw_native_claim"))
        self._notify_system_block(item["id"], reason, issue=item,
                                  agent_id=claim.get("agent") if isinstance(claim, dict) else None,
                                  details=["请在原单记录核查结果。调度器将重新检查，勿重跑旧票。"])

    @staticmethod
    def _worker_concurrency(worker):
        return dict(
            registered=worker["maximum"],
            actual=(worker.get("agent") or {}).get("max_concurrent_tasks"),
            markers=[line for line in worker.get("lines", ()) if line.startswith("MTW_NATIVE_CONCURRENCY ")],
        )

    def _worker_config_details(self, worker):
        if "concurrency_mismatch" not in worker["reasons"]:
            return []
        c = self._worker_concurrency(worker)
        return [f"节点 `{worker['name']}`（{worker['role']}）：并发登记={c['registered']}，"
                f"线上={c['actual']}，指令标记={json.dumps(c['markers'], ensure_ascii=False)}。"
                "请同步节点并发、指令标记和管理员调度登记；保留原单等待巡检恢复。"]

    def _related_worker_config_details(self, role, item, extra_roles):
        # A healthy worker owned by someone else must not hide a creator's broken pool.
        roles = [role, *extra_roles]
        if role in ("dev", "testcase"):
            roles.extend(("review", "verify"))
        elif role == "scan":
            roles.append("verify")
        return [detail for r in dict.fromkeys(roles) for worker in self._pool_status.get(r, ())
                if self._worker_matches_creator(item, worker)
                for detail in self._worker_config_details(worker)]

    def _matching_pool(self, role, extra_roles, eligible):
        roles_to_check = [role, *extra_roles]
        members = []
        for r in roles_to_check:
            members.extend(self._pool_status.get(r, []))
        active = [w for w in members if not w["paused"]]
        if eligible and active and any(not w["reasons"] for w in active):
            matching = [w for w in members if not w["reasons"] and eligible(w)]
            if not matching:
                return [], "required_worker_unavailable"
            active = [w for w in matching if not w["paused"]]
        return active, None if active else "worker_pool_paused"

    def _check_role_pool_alert(self, role, *, item=None, extra_roles=(), eligible=None):
        required = self._execution_requirements(item) if item is not None and role != "issue" else {}
        if item is not None and (required or CREATOR_ROUTE_LABEL in issue_labels(item)):
            original = eligible
            def eligible(w):
                return (self._worker_matches_creator(item, w) and self._execution_matches(item, w, required)
                        and (original is None or original(w)))
        active, cause = self._matching_pool(role, extra_roles, eligible)
        if required and (cause or not any(not w["reasons"] and (eligible is None or eligible(w)) for w in active)):
            self.report.setdefault("environment_waits", {})[item["id"]] = dict(role=role, required=required)
            self._drain_stalled[item["id"]] = (item.get("updated_at"), "execution_environment_unavailable")
            self._note("wait_execution_environment", issue=item["id"], role=role, required=required)
            return
        if cause:
            if not any(self._pool_status.get(key) for key in (role, *extra_roles)):
                self._notify_system_block((item or {}).get("id", self.control_id), "required_worker_unavailable",
                                          issue=item, details=[f"缺少 {role} 执行节点，请登记该角色。"])
            if item:
                self._drain_stalled[item["id"]] = (item.get("updated_at"), cause)
                if cause == "required_worker_unavailable":
                    self._notify_system_block(item["id"], cause, issue=item,
                                              details=[f"所需执行角色 {role}。修复节点配置后巡检会继续派发。",
                                                       *self._related_worker_config_details(role, item, extra_roles)])
            return
        if any(not w["reasons"] for w in active):
            # A fast retry can use a spare immediately. Record a cooldown only when
            # every eligible healthy worker is actually cooling down.
            ready = [w for w in active if not w["reasons"]]
            dispatch_capacity.report_busy(self, item, ready)
            now = int(self.io.now().timestamp())
            if (item and self.mode == "dev" and all(now < w.get("cooldown_until", 0) for w in ready)):
                claim = parse_json_str(issue_meta(item).get("mtw_native_claim"))
                if isinstance(claim, dict) and any(w["id"] == claim.get("agent") for w in ready):
                    self._note("worker_retry_wait", issue=item["id"], until=min(w["cooldown_until"] for w in ready))
            return  # A healthy worker will resume after its automatic cooldown.
        condition = "all_workers_unavailable"
        if (role, condition) in self._role_pool_alerted:
            return
        self._role_pool_alerted.add((role, condition))
        targets = []
        details = [f"受影响角色池：{role}"]
        fp_parts = []
        for w in sorted(active, key=lambda x: x["id"]):
            owner = self._agent_owner_id(w["id"])
            if owner:
                targets.append(owner)
            status_bits = []
            if w["cooldown_until"] > 0:
                cd_utc = datetime.fromtimestamp(w["cooldown_until"], tz=timezone.utc).astimezone(ZoneInfo(POLICY["quota_reset_timezone"])).strftime("%Y-%m-%d %H:%M %Z")
                status_bits.append(f"冷却至 {cd_utc}")
            if w["reasons"]:
                status_bits.append("异常=" + ",".join(w["reasons"]))
            details.append(f"节点 `{w['name']}`：{'；'.join(status_bits) or '不可用'}")
            details.extend(self._worker_config_details(w))
            fp_parts.append(f"{w['id']}:{w['cooldown_until']}:{','.join(w['reasons'])}")
        targets.append(self.tech_lead)
        self._notify(
            event_type="worker_alert",
            reason=condition,
            target_user_ids=targets,
            fallback_user_ids=[self.tech_lead],
            dedupe_key=f"pool_unavailable:{self.scope}:{role}:{condition}:{'|'.join(fp_parts)}",
            issue=item,
            details=details,
        )

    def _consume_write(self, count=1):
        if self.dry_run:
            return
        if self.writes + count > self.write_limit:
            raise WriteBudgetExhausted(f"Write budget {self.write_limit} reached")
        self.writes += count
        self.report["writes"] = self.writes

    def _ensure_labels(self):
        if self.label_ids is None:
            rows = self.io.cli("label", "list")
            mapping = {}
            for row in rows:
                if row.get("resource_type", "issue") != "issue":
                    continue
                name = row.get("name")
                if name in mapping:
                    raise ValueError(f"Ambiguous label name: {name}")
                mapping[name] = row["id"]
            self.label_ids = mapping
        return self.label_ids

    def _label_id(self, name):
        catalog = self._ensure_labels()
        if name not in catalog:
            raise ValueError(f"Missing workflow label: {name}")
        return catalog[name]

    def _get_issue(self, issue_id):
        try:
            item = self.io.cli("issue", "get", issue_id)
        except (OSError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            if issue_id == self.control_id:
                raise
            raise IssueReadError("Issue read failed") from exc
        # Preserve the original response for callers such as merge reconciliation
        # that distinguish changed ownership from a transient read failure.
        if (isinstance(item, dict) and item.get("id") == issue_id
                and item.get("workspace_id", self.workspace) == self.workspace
                and item.get("project_id", self.project) == self.project and isinstance(item.get("description"), str)):
            self._description_cache[item["id"]] = item["description"]
        return item

    def _ensure_descriptions(self, items, *, predicate=None, ignore_errors=False, on_detail=None):
        """Hydrate missing issue descriptions via `issue get` with pass-scoped caching."""
        by_id = {}
        for row in items:
            if not isinstance(row, dict):
                continue
            iid = row.get("id")
            if not iid:
                continue
            if isinstance(row.get("description"), str):
                self._description_cache[iid] = row["description"]
                continue
            if predicate is not None and not predicate(row):
                continue
            if iid in self._description_cache:
                row["description"] = self._description_cache[iid]
                continue
            by_id.setdefault(iid, []).append(row)
        if not by_id:
            return items

        def _fetch(iid):
            try:
                detail = self._get_issue(iid)
                if (not isinstance(detail, dict) or detail.get("id") != iid
                        or detail.get("workspace_id", self.workspace) != self.workspace
                        or detail.get("project_id", self.project) != self.project):
                    raise IssueReadError("Issue description scope mismatch")
                return detail
            except IssueReadError:
                if ignore_errors:
                    return None
                raise

        if multica_api.is_real_cli(getattr(self.io, "_cli", None)) and len(by_id) > 1:
            fetched = multica_api.parallel_reads({iid: (lambda i=iid: _fetch(i)) for iid in by_id})
        else:
            fetched = {iid: _fetch(iid) for iid in by_id}
        for iid, group in by_id.items():
            detail = fetched.get(iid)
            if isinstance(detail, dict):
                desc = detail.get("description")
                text = desc if isinstance(desc, str) else ""
                self._description_cache[iid] = text
                for row in group:
                    row["description"] = text
                    if on_detail:
                        on_detail(row, detail)
        return items

    def _ensure_description(self, item, *, ignore_errors=False):
        if not isinstance(item, dict):
            return ""
        self._ensure_descriptions((item,), ignore_errors=ignore_errors)
        return item.get("description") or ""

    def _set_meta(self, issue_id, key, value, *, count_budget=True):
        if self.dry_run:
            self._forecast_metadata_write(issue_id, "set", key, value)
            self._note("dry_set_meta", issue=issue_id, key=key, value=value)
            return
        if count_budget:
            self._consume_write()
        reply = None
        for attempt in range(1 + len(_TRANSIENT_META_WRITE_BACKOFF)):
            try:
                reply = self.io.cli("issue", "metadata", "set", issue_id, "--key", key, "--type", "string", "--value", value)
                break
            except (TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError):
                # The server can apply a write before an interrupted CLI reply.
                # Confirm that exact value or leave recovery to the next pass.
                with multica_api.uncached_reads():
                    fresh = self._get_issue(issue_id)
                if fresh.get("id") != issue_id or issue_meta(fresh).get(key) != value:
                    raise
                if issue_id == self.control_id:
                    self._control_meta = issue_meta(fresh)
                return fresh
            except RuntimeError as exc:
                if self._is_metadata_capacity_error(exc):
                    raise IssueMetadataCapacityError(issue_id, key) from exc
                if not multica_api.is_transient_transport_error(str(exc)):
                    raise
                if attempt < len(_TRANSIENT_META_WRITE_BACKOFF):
                    time.sleep(_TRANSIENT_META_WRITE_BACKOFF[attempt])
                try:
                    fresh = self._get_issue(issue_id)
                except RuntimeError:
                    raise exc from None
                if issue_meta(fresh).get(key) == value:
                    if issue_id == self.control_id:
                        self._control_meta = issue_meta(fresh)
                    return fresh
                if attempt >= len(_TRANSIENT_META_WRITE_BACKOFF):
                    raise
                if issue_id == self.control_id:
                    if issue_meta(fresh) != self._control_meta:
                        raise
                else:
                    try:
                        blocked = self._check_control_safe_for_write()
                    except RuntimeError:
                        raise exc from None
                    if blocked:
                        raise
                    if key in ("mtw_native_claim", "mtw_ticket") and (
                        fresh.get("status") in ("done", "cancelled")
                        or NEED_HUMAN_LABEL in issue_labels(fresh)
                    ):
                        raise
        # The CLI returns the committed KV map. Never substitute it for a CONTROL
        # read or a caller's full issue snapshot.
        if (self.runtime_home and issue_id != self.control_id and isinstance(reply, dict)
                and key in reply and reply[key] == value and key in {
                    "mtw_native_handoff", "mtw_consumed", "mtw_next", "mtw_native_retries",
                    "mtw_native_claim", "mtw_ticket", "mtw_quota_ticket", "mtw_merged", "mtw_fast_forward"}):
            return {"id": issue_id, "metadata": reply}
        fresh = self._get_issue(issue_id)
        if issue_meta(fresh).get(key) != value:
            raise RuntimeError(f"Metadata read-back mismatch on {issue_id}:{key}")
        if issue_id == self.control_id:
            self._control_meta = issue_meta(fresh)
        return fresh

    def _disable_pr_auto_complete(self, issue_id):
        self._consume_write()
        for attempt in range(1 + len(_TRANSIENT_META_WRITE_BACKOFF)):
            try:
                self.io.cli("issue", "update", issue_id, "--pr-auto-complete", "off", "--no-start")
                return
            except RuntimeError as exc:
                if (not multica_api.is_transient_transport_error(str(exc))
                        or attempt >= len(_TRANSIENT_META_WRITE_BACKOFF)):
                    raise
                time.sleep(_TRANSIENT_META_WRITE_BACKOFF[attempt])
                try:
                    if self._check_control_safe_for_write():
                        raise exc from None
                except RuntimeError:
                    raise exc from None

    def _delete_meta(self, issue_id, key, *, count_budget=True):
        if self.dry_run:
            self._forecast_metadata_write(issue_id, "delete", key)
            self._note("dry_delete_meta", issue=issue_id, key=key)
            return
        if count_budget:
            self._consume_write()
        lost = None
        try:
            self.io.cli("issue", "metadata", "delete", issue_id, "--key", key)
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            if isinstance(exc, RuntimeError) and not multica_api.is_transient_transport_error(exc):
                raise
            lost = exc
        with multica_api.uncached_reads():
            fresh = self._get_issue(issue_id)
        if (fresh.get("id") != issue_id or key in issue_meta(fresh)
                or (lost and not isinstance(fresh.get("metadata"), dict))):
            if lost:
                raise lost
            raise RuntimeError(f"Metadata delete not confirmed on {issue_id}:{key}")
        if issue_id == self.control_id:
            self._control_meta = issue_meta(fresh)
        return fresh

    def _add_label(self, issue_id, label_name):
        if self.dry_run:
            self._note("dry_add_label", issue=issue_id, label=label_name)
            return
        self._consume_write()
        self.io.cli("issue", "label", "add", issue_id, self._label_id(label_name))

    def _remove_label(self, issue_id, label_name):
        if self.dry_run:
            self._note("dry_remove_label", issue=issue_id, label=label_name)
            return
        self._consume_write()
        self.io.cli("issue", "label", "remove", issue_id, self._label_id(label_name))

    def _set_status(self, issue_id, status):
        if self.dry_run:
            self._note("dry_status", issue=issue_id, status=status)
            return
        self._consume_write()
        self.io.cli("issue", "status", issue_id, status, "--no-start")

    def _assign(self, issue_id, agent_id=None, *, unassign=False, no_start=False):
        if self.dry_run:
            self._note("dry_assign", issue=issue_id, to=agent_id, unassign=unassign, no_start=no_start)
            return {}
        self._consume_write()
        if unassign:
            return self.io.cli("issue", "assign", issue_id, "--unassign")
        args = ["issue", "assign", issue_id, "--to-id", agent_id]
        if no_start:
            args.append("--no-start")
        return self.io.cli(*args)

    def _list_issues(self, *, include_closed=False):
        cli = getattr(self.io, "_cli", None)
        real = multica_api.is_real_cli(cli)
        session = multica_api.current_session() if real else None
        cache_epoch = (session, self.writes, session.versions["issue"] if session is not None else -1)
        cached = getattr(self, "_all_issues_cache", None)
        if include_closed and real and cached is not None and cached[0] == cache_epoch:
            return copy.deepcopy(cached[1])
        rows = multica_api.paginate_issues(
            cli if real else self.io.cli,
            project=self.project, include_closed=include_closed, parallel_pages=True,
            statuses=None if include_closed else OPEN_STATUSES, fields=ISSUE_LIST_FIELDS,
        )
        if include_closed and real:
            self._all_issues_cache = (cache_epoch, copy.deepcopy(rows))
        return rows

    def _issue_runs(self, issue_id, *, active=False):
        args = ["issue", "runs", issue_id]
        if active:
            args.append("--active")
        try:
            runs = self.io.cli(*args)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise IssueReadError("Issue Run read failed") from exc
        if not isinstance(runs, list):
            raise IssueReadError(f"Invalid issue runs response for {issue_id}")
        return runs

    def _agent_active_tasks(self, agent_id, *, first_only=False):
        tasks = []
        history = None if first_only else self._routing_history.get(agent_id)
        # A long-running task can be older than the routing history window.
        for rows in multica_api.agent_task_pages(self.io.cli, agent_id):
            for row in rows:
                if not isinstance(row, dict) or not row.get("id"):
                    raise RuntimeError("Invalid agent task")
                if row.get("status") not in TERMINAL:
                    tasks.append(row)
                    if first_only:
                        return tasks
                elif history is not None:
                    history.add(row)
        return tasks

    def _worker_load(self, agent_id):
        try:
            return self._agent_active_tasks(agent_id)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # Unknown capacity is never a free slot. Other workers can still run.
            return None

    def _agent_idle(self, agent_id):
        """Only a complete read can prove idleness, one active task disproves it."""
        try:
            return not self._agent_active_tasks(agent_id, first_only=True)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            self._block(agent_id, "worker_tasks_unavailable")
            return False

    def _verify_control(self):
        item = self._get_issue(self.control_id)
        if not matches_control(item, self.control_id, self.project, self.scope):
            raise ValueError("CONTROL issue identity mismatch")
        meta = issue_meta(item)
        if meta.get("mtw_native_scope") != self.scope or meta.get("mtw_dispatcher_id") != self.dispatcher_id:
            raise ValueError("CONTROL ownership metadata mismatch")
        self._control_meta = meta
        return item, meta

    def _legacy_runs_pending(self):
        fence = self.config.get("legacy_run_fence", [])
        if (not isinstance(fence, list) or any(
                not isinstance(row, dict) or set(row) != {"autopilot_id", "run_ids"}
                or not isinstance(row["autopilot_id"], str) or not row["autopilot_id"]
                or not isinstance(row["run_ids"], list) or not row["run_ids"]
                or any(not isinstance(rid, str) or not rid for rid in row["run_ids"])
                for row in fence)):
            raise ValueError("Invalid legacy Run migration fence")
        if fence and (not isinstance(self.config.get("owner"), str) or not self.config["owner"]):
            raise ValueError("Legacy Run migration owner missing")
        for entry in fence:
            with multica_api.uncached_reads():
                rule = self.io.cli("autopilot", "get", entry["autopilot_id"])["autopilot"]
                if (rule.get("id") != entry["autopilot_id"] or rule.get("project_id") != self.project
                        or rule.get("workspace_id") != self.workspace
                        or rule.get("created_by_type") != "member"
                        or rule.get("created_by_id") != self.config["owner"]):
                    raise ValueError("Legacy Run migration rule identity changed")
                runs = {row["id"]: row for row in execution_history(self.io.cli, entry["autopilot_id"])}
            if any(rid not in runs or runs[rid].get("status") not in TERMINAL for rid in entry["run_ids"]):
                return True
        return False

    def _check_control_safe_for_write(self):
        _, meta = self._verify_control()
        if meta.get("mtw_admin_transfer"):
            return "admin_transfer"
        if meta.get("mtw_native_operator_hold"):
            return "operator_hold"
        maint = meta.get("mtw_native_maintenance") or ""
        if maint and maint != "handoff-only":
            return "maintenance_blocked"
        self._maintenance = maint
        return None

    def _discover_autopilots(self):
        listing = self.io.cli("autopilot", "list")
        rules = listing.get("autopilots") if isinstance(listing, dict) else None
        if not isinstance(rules, list) or listing.get("total", len(rules)) != len(rules):
            raise RuntimeError("Incomplete autopilot list")
        specs = rule_specs(self.config)
        leg_specs = legacy_specs(self.config)
        found = {}
        from multica_api import parallel_reads
        selected = {}
        for lane in ("dev", "qa", "qa_handoff", "scan", "test"):
            spec = specs.get(lane) or leg_specs.get(lane)
            if not spec:
                continue
            prefix = spec["prompt"].split(" ", 1)[0] + " "
            matches = [
                r for r in rules
                if r.get("project_id") == self.project
                and (r.get("description") or "").startswith(prefix)
            ]
            if lane in ("scan", "test", "qa_handoff") and not matches:
                continue
            if len(matches) != 1:
                raise ValueError(f"Expected unique {lane} autopilot, found {len(matches)}")
            rule = matches[0]
            valid_assignee = (
                rule.get("assignee_id") == self.dispatcher_id if lane == "dev"
                else rule.get("assignee_id") in {self.explore_agent_id, self.dispatcher_id} if lane in ("qa", "qa_handoff")
                else True
            )
            if (rule.get("workspace_id") != self.workspace or rule.get("execution_mode") != "run_only"
                    or not valid_assignee
                    or rule.get("description") != spec["prompt"]):
                raise ValueError(f"Autopilot {lane} identity mismatch")
            selected[lane] = rule

        def detail(rule):
            current = self.io.cli("autopilot", "get", rule["id"])["autopilot"]
            if any(current.get(k) != rule.get(k) for k in (
                    "id", "workspace_id", "project_id", "description", "execution_mode", "assignee_id")):
                raise ValueError("Autopilot identity changed")
            return current

        needs_detail = {lane: rule for lane, rule in selected.items() if "status" not in rule}
        fetched = parallel_reads({lane: lambda r=rule: detail(r) for lane, rule in needs_detail.items()}) if needs_detail else {}
        found = {lane: fetched.get(lane, dict(rule)) for lane, rule in selected.items()}
        self._scan_autopilot = found.pop("scan", None)
        self._test_autopilot = found.pop("test", None)
        if self.unified_intake and self.mode != "qa_handoff":
            self._qa_handoff_autopilot = found.pop("qa_handoff", None)
        else:
            self._qa_handoff_autopilot = None
        self._autopilots = found
        return found

    def _managed_autopilots(self, found):
        items = list(found.items())
        if self._scan_autopilot:
            items.append(("scan", self._scan_autopilot))
        if self._test_autopilot:
            items.append(("test", self._test_autopilot))
        if getattr(self, "_qa_handoff_autopilot", None):
            items.append(("qa_handoff", self._qa_handoff_autopilot))
        # Only a window/hold operation needs the reporting rules. A missing
        # reporter must never prevent an ordinary worker pass.
        if self.runtime_home and (self.runtime_home / "native.json").is_file():
            state = multica_api.load(self.runtime_home / "native.json")
            if (state.get("general_enabled") and state.get("control_issue") == self.control_id
                    and state["workspace"] == self.workspace and state["project"] == self.project):
                specs = rule_specs(state)
                for lane in (GENERAL_RULES.keys() & specs.keys()) - PROJECT_REPORTS:
                    rid = state.get(specs[lane]["state_key"])
                    try:
                        rule = self.io.cli("autopilot", "get", rid)["autopilot"] if rid else {}
                    except (RuntimeError, KeyError):
                        rule = {}
                    if general_rule_matches(state, lane, rule):
                        items.append((lane, rule))
                    else:
                        self._block(self.control_id, "unverified_general_rule:" + lane)
        return items

    def _pause_managed_autopilots(self, found):
        return self._pause_rules(self._managed_autopilots(found))

    def _pause_rules(self, managed):
        paused_ids = []
        for lane, ap in managed:
            if ap.get("status") == "active":
                self.io.cli("autopilot", "update", ap["id"], "--status", "paused")
                if self.io.cli("autopilot", "get", ap["id"])["autopilot"].get("status") != "paused":
                    self._block(ap["id"], f"pause_not_confirmed:{lane}")
                    self._notify_system_block(ap["id"], f"pause_not_confirmed:{lane}", details=[f"未能确认暂停自动化：{lane} ({ap['id']})"])
                else:
                    paused_ids.append(ap["id"])
        return paused_ids

    def _intake_closed(self):
        # A single dispatch pass can cross the deadline.
        return queue_drain.intake_closed(self._control_meta, self.io.now())

    def _exploration_closed(self):
        return effective_work_mode(self._control_meta, self.io.now()) == "existing-only" or self._intake_closed()

    def _check_work_window_pause(self):
        try:
            self.report["work_mode"] = parse_work_mode(self._control_meta.get(WORK_MODE_KEY))
        except ValueError as exc:
            self._block(self.control_id, "invalid_work_mode")
            self._note("invalid_work_mode", error=str(exc))
            return "invalid_work_mode"
        raw_schedule = self._control_meta.get(WORK_SCHEDULE_KEY)
        schedule = None
        if raw_schedule is not None and raw_schedule != "":
            try:
                schedule = parse_work_schedule(raw_schedule)
            except ValueError as exc:
                self._block(self.control_id, "invalid_work_schedule")
                self._note("invalid_work_schedule", error=str(exc))
                self._notify_system_block(self.control_id, "invalid_work_schedule", details=[str(exc)])
                return "invalid_work_schedule"
        raw = self._control_meta.get(WORK_WINDOW_KEY)
        if raw is None or raw == "":
            self.report["work_mode"] = effective_work_mode(self._control_meta, self.io.now())
            if self.report["work_mode"] == "existing-only" and not (schedule and schedule["enabled"]):
                self._block(self.control_id, "work_mode_requires_window")
                return "work_mode_requires_window"
            return None
        try:
            window = parse_work_window(raw)
        except ValueError as exc:
            self._block(self.control_id, "invalid_work_window")
            self._note("invalid_work_window", error=str(exc))
            self._notify_system_block(self.control_id, "invalid_work_window", details=[str(exc)])
            return "invalid_work_window"
        if window["state"] == "paused":
            return "work_window_paused"
        self.report["work_mode"] = effective_work_mode(self._control_meta, self.io.now())
        return None  # Timed windows close intake, not dispatch.

    @contextmanager
    def _control_lifecycle_lock(self):
        if not self.runtime_home or self.dry_run:
            yield True
            return
        from installation_lock import installation_lock
        cm = installation_lock(self.runtime_home / "control-lifecycle", f"{self.mode} control")
        try:
            cm.__enter__()
        except ValueError as exc:
            if not (isinstance(exc.__cause__, OSError) and "Another administrator operation owns" in str(exc)):
                raise
            yield False
            return
        try:
            yield True
        finally:
            cm.__exit__(None, None, None)

    def _sync_work_schedule(self, open_issues):
        """Materialize or roll over the recurring schedule window without overriding explicit operator windows."""
        window = parse_work_window(self._control_meta.get(WORK_WINDOW_KEY))
        schedule = parse_work_schedule(self._control_meta.get(WORK_SCHEDULE_KEY))
        if not schedule or not schedule["enabled"]:
            return window, None
        with self._control_lifecycle_lock() as locked:
            if not locked:
                return parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)), None
            now = self.io.now()
            st = work_schedule_state(schedule, now=now)
            if (schedule.get("version") == 2 and st["in_window"] and window
                    and window.get("state") == "armed" and window.get("mode") == "schedule"):
                record = schedule_window_record(schedule, now=now)
                if any(window.get(k) != record.get(k) for k in ("schedule_start", "pause_at", "work_mode")):
                    if self._maintenance or self.dry_run:
                        self.report["work_window"] = work_window_summary(record, now=now)
                        return record, None
                    guard = self._check_control_safe_for_write()
                    if (guard or self._maintenance
                            or parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)) != window
                            or parse_work_schedule(self._control_meta.get(WORK_SCHEDULE_KEY)) != schedule):
                        return None, guard or "drain_changed"
                    self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(record), count_budget=False)
                    self.report["work_window"] = work_window_summary(record, now=now)
                    self.report["work_mode"] = effective_work_mode(self._control_meta, now)
                    self._note("work_window_schedule_transition", pause_at=record["pause_at"])
                    return record, None
            if window is None:
                if st["in_window"]:
                    record = schedule_window_record(schedule, now=now)
                    if self._maintenance or self.dry_run:
                        self.report["work_window"] = work_window_summary(record, now=now)
                        return record, None
                    guard = self._check_control_safe_for_write()
                    if guard:
                        return None, guard
                    if (self._maintenance
                            or parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)) is not None
                            or parse_work_schedule(self._control_meta.get(WORK_SCHEDULE_KEY)) != schedule):
                        return parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)), None
                    self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(record), count_budget=False)
                    queue_drain.clear_report_parts(self.io.cli, self.control_id, self._control_meta)
                    self.report["work_window"] = work_window_summary(record, now=now)
                    self._note("work_window_schedule_armed", schedule_date=record["schedule_date"], pause_at=record["pause_at"])
                    return record, None
                # Outside scheduled hours with no explicit override window: drain existing issues then pause.
                if (self._maintenance or self.dry_run or queue_drain.intake_pending(self._control_meta)
                        or any(dispatch_recovery.unfinished_intake(self, row) for row in open_issues)):
                    return None, None
                rows = queue_drain.inventory(self.project, self.io.cli)
                now = self.io.now()
                # A first pass after closing must not admit manual tickets added
                # outside the window in existing-only mode.
                cutoff = (st["last_end"] if schedule.get("version") == 2 or parse_work_mode(self._control_meta.get(WORK_MODE_KEY)) == "existing-only"
                          else now)
                record = queue_drain.arm(rows, self.scope, self.control_id, now, schedule["timezone"], None,
                                         origin="schedule", cutoff_override=cutoff)
                guard = self._check_control_safe_for_write()
                if (guard or self._maintenance
                        or parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)) is not None
                        or parse_work_schedule(self._control_meta.get(WORK_SCHEDULE_KEY)) != schedule
                        or queue_drain.CLOSING_KEY in self._control_meta
                        or queue_drain.intake_pending(self._control_meta)):
                    return None, guard or "drain_changed"
                self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(record), count_budget=False)
                self.report["work_window"] = work_window_summary(record, now=now)
                self._drain_started_in_pass = True
                self._note("work_window_drain", origin="schedule", total=len(record["issue_ids"]))
                return record, None
            armed_at = parse_iso(window.get("armed_at"))
            prior_schedule = (window.get("mode") == "drain" and window.get("origin") == "schedule"
                              and st["in_window"] and armed_at is not None and armed_at < st["period_start"])
            if prior_schedule or _previous_timed_window(window, st):
                record = schedule_window_record(schedule, now=now)
                if self._maintenance or self.dry_run:
                    self.report["work_window"] = work_window_summary(record, now=now)
                    return record, None
                guard = self._check_control_safe_for_write()
                if (guard or self._maintenance
                        or parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)) != window
                        or parse_work_schedule(self._control_meta.get(WORK_SCHEDULE_KEY)) != schedule):
                    return None, guard or "drain_changed"
                self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(record), count_budget=False)
                queue_drain.clear_report_parts(self.io.cli, self.control_id, self._control_meta)
                self.report["work_window"] = work_window_summary(record, now=now)
                self.report["work_mode"] = effective_work_mode(self._control_meta, now)
                self._note("work_window_schedule_rollover", schedule_date=record["schedule_date"], pause_at=record["pause_at"])
                return record, None
            return window, None

    def _sync_explore_autopilot(self):
        if self.mode != "dev" or self._maintenance or self.dry_run:
            return
        qa_ap = self._autopilots.get("qa")
        if not qa_ap or self._check_control_safe_for_write():
            return
        with self._control_lifecycle_lock() as locked:
            if not locked:
                return
            _, meta = self._verify_control()
            now = self.io.now()
            window = parse_work_window(meta.get(WORK_WINDOW_KEY))
            if (self._check_control_safe_for_write() or self._maintenance
                    or queue_drain.current(meta) is not None
                    or queue_drain.expired_cutoff(window, now) is not None):
                return
            mode = effective_work_mode(meta, now)
            res = sync_explore_autopilot(
                self.io.cli,
                self.control_id,
                meta,
                dict(autopilot=qa_ap),
                mode,
                now,
                qa_spec=rule_specs(self.config)["qa"],
                set_meta=lambda k, v: self._set_meta(self.control_id, k, v, count_budget=False),
                delete_meta=lambda k: self._delete_meta(self.control_id, k, count_budget=False),
                get_metadata=lambda: self._verify_control()[1],
            )
            if isinstance(res.get("detail"), dict) and isinstance(res["detail"].get("autopilot"), dict):
                self._autopilots["qa"] = res["detail"]["autopilot"]
            if res.get("action") == "paused":
                self._note("explore_autopilot_paused", id=qa_ap["id"], work_mode=mode)
            elif res.get("action") == "resumed":
                self._note("explore_autopilot_resumed", id=qa_ap["id"], work_mode=mode)

    def _start_timed_drain(self, window, cutoff, open_issues):
        """Let interrupted creates reconcile before freezing the pre-deadline batch."""
        if (self._maintenance or self.dry_run or queue_drain.intake_pending(self._control_meta)
                or any(dispatch_recovery.unfinished_intake(self, row)
                       and queue_drain.before_cutoff(row, cutoff) for row in open_issues)):
            return None, None
        with self._control_lifecycle_lock() as locked:
            if not locked:
                return None, None
            rows = queue_drain.inventory(self.project, self.io.cli)
            now = self.io.now()
            record = queue_drain.arm(rows, self.scope, self.control_id, now, window["timezone"], window)
            guard = self._check_control_safe_for_write()
            if (guard or self._maintenance
                    or parse_work_window(self._control_meta.get(WORK_WINDOW_KEY)) != window
                    or queue_drain.CLOSING_KEY in self._control_meta
                    or queue_drain.intake_pending(self._control_meta)):
                return None, guard or "drain_changed"
            self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(record), count_budget=False)
            self.report["work_window"] = work_window_summary(record, now=now)
            self._note("work_window_drain", intake_until=window["pause_at"], total=len(record["issue_ids"]))
            return record, None

    def _pause_window(self, window, found, now):
        if not self.dry_run:
            managed = self._managed_autopilots(found)
            updated = dict(
                window,
                state="paused",
                paused_at=format_utc(now),
                paused_by="dispatch",
                paused_autopilot_ids=[ap["id"] for _, ap in managed if ap.get("status") == "active"],
            )
            # Preflight the largest possible recovery record before any hold or pause.
            def check_record(record):
                multica_api.check_command_length(multica_api.cli_command(
                    "issue", "metadata", "set", self.control_id, "--key", WORK_WINDOW_KEY,
                    "--type", "string", "--value", encode_work_window(record)))

            if window.get("mode") == "drain":
                try:
                    check_record(updated)
                except ValueError:
                    updated, parts = queue_drain.split_report(updated)
                    check_record(updated)
                    for key, value in parts.items():
                        self._set_meta(self.control_id, key, value, count_budget=False)
                    if queue_drain.saved_report(updated, self._control_meta) != window["report"]:
                        raise RuntimeError("Drain report was not confirmed")
                    if (self._check_control_safe_for_write() or self._maintenance
                            or queue_drain.current(self._control_meta) != {k: v for k, v in window.items() if k != "report"}
                            or queue_drain.intake_pending(self._control_meta) or MERGE_SLOT_KEY in self._control_meta):
                        return "drain_changed"
            # Pause stops only new triggers/dispatches; never cancel or kill in-flight runs.
            self._set_meta(self.control_id, "mtw_native_operator_hold", WORK_WINDOW_HOLD_VALUE, count_budget=False)
            updated["paused_autopilot_ids"] = self._pause_rules(managed)
            self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(updated), count_budget=False)
            self._set_meta(self.control_id, "mtw_native_activation", "paused", count_budget=False)
            self.report["work_window"] = work_window_summary(updated, now=now)
        return "work_window_paused"

    def _session_bindings(self, item):
        pin = qa_paths.policy_pin(item)
        if not pin:
            return None  # Pre-manifest tickets use the same legacy policy on every node.
        sha, digest = pin
        cache = self.__dict__.setdefault("_session_policy_cache", {})
        if sha not in cache:
            path = ".mtw/features/index.json"
            index = self._gh_read_file_at_sha(sha, path)
            if catalog_read_identity(self.config, path, index, allow_scope_migration=True) is None:
                raise ValueError("Invalid pinned QA catalog identity")
            cache[sha] = qa_paths.case_rules(index, lambda name: self._gh_read_file_at_sha(sha, name))
        rules = cache[sha]
        if not rules or rules.get("digest") != digest:
            raise ValueError("QA case manifest changed")
        return rules

    def _isolated_case(self, item):
        allowed_creators = {self.dispatcher_id, self.explore_agent_id} | set(self.issue_origin_ids)
        if ((self.repository, self.branch) != qa_paths.DOKI or _is_refactor_qa_session(item)
                or item.get("creator_type") != "agent" or item.get("creator_id") not in allowed_creators
                or issue_meta(item).get("mtw_native_scope") != self.scope
                or not any(w.get("isolated_qa") for w in self._pool_status.get("qa", []))):
            return None
        binding = self._session_bindings(item)
        target = qa_paths.session_target(item, self.scope, binding)
        case = qa_paths.isolated_case(*target, binding) if target else None
        return case if case and any(qa_paths.runner_supported(w, case) for w in self._pool_status.get("qa", [])) else None

    def _supplemental_case(self, item):
        allowed_creators = {self.dispatcher_id, self.explore_agent_id} | set(self.issue_origin_ids)
        if ((self.repository, self.branch) != qa_paths.DOKI or _is_refactor_qa_session(item)
                or item.get("creator_type") != "agent" or item.get("creator_id") not in allowed_creators
                or issue_meta(item).get("mtw_native_scope") != self.scope):
            return None
        binding = self._session_bindings(item)
        target = qa_paths.session_target(item, self.scope, binding)
        return qa_paths.supplemental_case(*target, binding) if target else None

    def _qa_predicate(self, item):
        base = self._qa_capabilities(item)
        resume = qa_paths.resume_record(item)
        if not resume:
            return base
        # Never interpret a slot on another machine. A controller-authorized
        # fresh test has its own destination and starts without a resumeSlot.
        destination = self._qa_restart(item, resume) or resume
        return lambda w: (w["id"] == destination["agent"] and w.get("daemon_id") == destination["daemon"]
                          and (base is None or base(w)))

    def _qa_restart(self, item, resume):
        if not self.runtime_home or resume["count"] != qa_paths.RESUME_LIMIT or not qa_paths.portable_reason(item):
            return None
        from project_rsi_resume import destination
        return destination(self.runtime_home, self.scope, item, resume)

    @staticmethod
    def _restart_evidence(item, target):
        meta = issue_meta(item)
        fields = [meta.get(k) for k in (qa_paths.RESUME_KEY, "mtw_qa_reads", "mtw_qa_retry_reason",
                                       "mtw_result", "mtw_submit_comment", "mtw_qa_action", "mtw_human_action")]
        return _evidence_digest(compact_json([item["id"], item.get("description"), target, fields]))

    def _restart_matches(self, item, claim, worker):
        if not claim.get("qa_restart"):
            return True
        try:
            resume = qa_paths.resume_record(item)
            target = self._qa_restart(item, resume) if resume else None
            return bool(worker and target and worker["id"] == target["agent"] == claim["agent"]
                        and target["daemon"] == worker.get("daemon_id")
                        and not ticket_actions(issue_meta(item), resume["ticket"])
                        and claim.get("restart_evidence") == self._restart_evidence(item, target))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return False

    def _qa_capabilities(self, item):
        if case := self._isolated_case(item):
            return lambda w: qa_paths.runner_supported(w, case)
        if sup := self._supplemental_case(item):
            base = _qa_eligibility(item)
            return lambda w: qa_paths.supplemental_supported(w, sup) and (base(w) if base else True)
        return _qa_eligibility(item)

    def _qa_environment_gap(self, item):
        """Defer a known capability gap without treating it as an unhealthy worker pool."""
        if _is_refactor_qa_session(item):
            return False
        path = qa_paths.read_marker(item)
        match = _qa_feature(item)
        fid = match if match else item["id"]
        # Only the actual scenario, not e.g. a feature title or historical comments.
        focus = (item.get("description") or "").partition("**实测路径**：")[2].partition("## 通过条件")[0]
        binding = self._session_bindings(item) if (self.repository, self.branch) == qa_paths.DOKI else None
        req = qa_paths.requirements(fid, path, focus, (self.repository, self.branch) == qa_paths.DOKI, binding)
        missing = []
        if (self.repository, self.branch) == qa_paths.DOKI:
            if path:
                qa_paths.validate_paths({"paths": [dict(path, focus="-", expected="-")]})
            missing = [r for r in req if r in qa_paths.UNAVAILABLE]
            missing += qa_paths.execution_gap(fid, path, req, any(
                qa_paths.runner_supported(w, qa_paths.isolated_case(fid, path, req, binding))
                for w in self._pool_status.get("qa", [])), binding)
            sup = qa_paths.supplemental_case(fid, path, req, binding)
            missing += qa_paths.supplemental_gap(fid, path, req, any(
                qa_paths.supplemental_supported(w, sup)
                for w in self._pool_status.get("qa", [])), binding)
        elif req and not any(qa_paths.supports(w, path) for w in self._pool_status.get("qa", [])):
            missing = req
        if not missing or self._isolated_case(item):
            return False
        key = fid + "/" + (path["id"] if path else "legacy")
        self.report.setdefault("qa_gaps", {})[key] = missing
        self._drain_stalled[item["id"]] = (item.get("updated_at"), "qa_gap:" + ",".join(missing))
        return True

    def _qa_repair_pending(self, item):
        """A scoped, bounded Issue reservation defers retries without granting access."""
        return qa_paths.repair_pending(item, self.scope, int(self.io.now().timestamp()))

    def _check_drain_qa_pool(self, items):
        # Dev owns merge/CI decisions. It must also be able to finish a mixed
        # batch without depending on transient observations from a prior QA pass.
        candidates = []
        for item in items:
            meta = issue_meta(item)
            labels = issue_labels(item)
            status = item.get("status")
            ready_status = status == "todo" or (status == "backlog" and ISSUE_BUG_SOURCE_LABEL in labels)
            if (not is_explore_labels(labels) or INTAKE_STAGE in labels or not ready_status
                    or item.get("assignee_id") or meta.get("mtw_native_wait") == "deploy"
                    or meta.get("mtw_ticket") != meta.get("mtw_consumed")
                    or ("mtw_qa_retry" in meta and not qa_paths.valid_retry(parse_json_str(meta["mtw_qa_retry"])))):
                continue
            candidates.append(item)
        if not candidates:
            return
        self._ensure_descriptions(candidates, ignore_errors=True)
        for item in candidates:
            try:
                self._ensure_description(item)
                if self._qa_environment_gap(item):
                    continue
                eligible = self._qa_predicate(item)
            except (ValueError, IssueReadError):
                continue
            _, cause = self._matching_pool("qa", (), eligible)
            if cause:
                self._drain_stalled[item["id"]] = (item.get("updated_at"), cause)

    @staticmethod
    def _format_duration_zh(seconds):
        total = max(0, int(seconds))
        if total < 60:
            return "不足 1 分钟"
        minutes = total // 60
        if minutes < 60:
            return f"{minutes} 分钟"
        hours, rem_m = divmod(minutes, 60)
        if hours < 24:
            return f"{hours} 小时" if rem_m == 0 else f"{hours} 小时 {rem_m} 分钟"
        days, rem_h = divmod(hours, 24)
        parts = [f"{days} 天"]
        if rem_h:
            parts.append(f"{rem_h} 小时")
        if rem_m:
            parts.append(f"{rem_m} 分钟")
        return " ".join(parts)

    @staticmethod
    def _short_issue_title(row, limit=48):
        if not isinstance(row, dict):
            return ""
        text = " ".join(str(row.get("title") or "").split()).strip()
        if not text:
            return ""
        return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

    @staticmethod
    def _issue_stage_label(row, *, is_active=False):
        if not isinstance(row, dict):
            return "待确认"
        labels = issue_labels(row)
        meta = issue_meta(row)
        status = row.get("status") or ""
        assigned = bool(row.get("assignee_id"))
        wait = meta.get("mtw_native_wait")
        if meta.get("mtw_native_handoff"):
            return "交接中"
        if is_active and queue_drain.closed(row):
            return "收尾运行中"
        if PR_MERGE_STAGE in labels:
            return "PR 合并中" if assigned else "PR 待合并"
        if "mtw:verify:stage-2" in labels:
            return "合入后复验中" if assigned else "待合入后复验"
        if "mtw:verify:ci" in labels:
            if wait == "ci":
                return "等待 CI"
            if wait == "merge":
                return "等待合并"
            return "CI/合并处理中" if assigned else "待 CI/合并"
        if "mtw:verify:deliver" in labels:
            return "交付 PR 中" if assigned else "待交付 PR"
        if "mtw:verify:stage-1" in labels:
            return "验收中" if assigned else "待验收"
        if "mtw:review:pending" in labels:
            return "审查中" if assigned else "待审查"
        if is_explore_labels(labels):
            if INTAKE_STAGE in labels:
                return "Issuebot 提单中" if assigned else "待 Issuebot 提单"
            if wait == "deploy":
                return "QA 等待部署"
            if meta.get("mtw_qa_retry"):
                return "QA 等待重试"
            return "QA 测试中" if (assigned or status == "in_progress") else "QA 排队中"
        if status == "in_progress" or assigned:
            return "开发中"
        if status == "in_review":
            return "评审中"
        if status == "todo":
            return "排队待处理"
        return status or "处理中"

    @staticmethod
    def _deferred_reason_label(code):
        if not isinstance(code, str) or not code:
            return "暂缓"
        if code.startswith("qa_gap:"):
            return f"缺少测试环境能力（{code.split(':', 1)[1]}）"
        return {
            "need_human": "需要人工介入",
            "qa_wait_benefit": "免费权益不足，排班恢复后按原重试时间复查",
            "qa_retry_next_window": "QA 重试时间在下一工作窗口开始后，保留原重试时间",
            "rsi_pending": "RSI 暂无可执行的修复，保留原单待复查",
            "blocked": "存在阻塞/依赖未解",
            "excluded": "已标记排除标签",
            "backlog": "处于 Backlog",
            "lane_paused": "对应巡检规则已手动暂停",
            "worker_pool_paused": "执行节点池已暂停",
            "required_worker_unavailable": "缺少满足要求的可用执行节点",
            "merge_policy_manual": "需人工合并 PR",
            "no_authorized_auto_merge_verify": "无自动合并授权 Verify 节点",
            "auto_merge_verify_unavailable": "自动合并 Verify 节点不可用",
        }.get(code, code)

    def _notify_work_window(self, window, rows, drain_report, *, paused, started_now=False, paused_count=None):
        if self._work_window_notified or self.dry_run or self.mode == "audit":
            return None
        self._work_window_notified = True
        now = self.io.now()
        tz_name = window.get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz_name = WORK_WINDOW_DEFAULT_TIMEZONE
            tz = ZoneInfo(tz_name)

        started_dt = parse_iso(window.get("started_at"))
        intake_dt = parse_iso(window.get("intake_until"))
        armed_dt = parse_iso(window.get("armed_at"))
        origin = window.get("origin")
        win_mode = window.get("window_mode")
        if origin == "schedule":
            source_label = "循环排班"
        elif win_mode == "run_for":
            source_label = "限时窗口"
        elif win_mode == "pause_at":
            source_label = "定时截止"
        else:
            source_label = "手动收尾"

        details = []
        if started_dt:
            total_sec = max(0, int((now - started_dt).total_seconds()))
            start_local = started_dt.astimezone(tz)
            end_local = now.astimezone(tz)
            end_str = (
                end_local.strftime("%H:%M")
                if end_local.date() == start_local.date()
                else end_local.strftime("%Y-%m-%d %H:%M")
            )
            if paused and not started_now and intake_dt and (now - intake_dt).total_seconds() >= 60:
                drain_sec = max(0, int((now - intake_dt).total_seconds()))
                intake_local = intake_dt.astimezone(tz)
                intake_str = (
                    intake_local.strftime("%H:%M")
                    if intake_local.date() == start_local.date()
                    else intake_local.strftime("%Y-%m-%d %H:%M")
                )
                details.append(
                    f"**总运行时长**：{self._format_duration_zh(total_sec)}"
                    f"（窗口 {start_local.strftime('%Y-%m-%d %H:%M')} ~ {intake_str}，"
                    f"收尾耗时 {self._format_duration_zh(drain_sec)}，{tz_name}；{source_label}）"
                )
            else:
                details.append(
                    f"**窗口运行**：{self._format_duration_zh(total_sec)}"
                    f"（{start_local.strftime('%Y-%m-%d %H:%M')} ~ {end_str} {tz_name}；{source_label}）"
                )
        elif armed_dt and paused:
            drain_sec = max(0, int((now - armed_dt).total_seconds()))
            arm_local = armed_dt.astimezone(tz)
            end_local = now.astimezone(tz)
            end_str = (
                end_local.strftime("%H:%M")
                if end_local.date() == arm_local.date()
                else end_local.strftime("%Y-%m-%d %H:%M")
            )
            details.append(
                f"**收尾耗时**：{self._format_duration_zh(drain_sec)}"
                f"（{arm_local.strftime('%Y-%m-%d %H:%M')} ~ {end_str} {tz_name}；{source_label}）"
            )
        else:
            details.append(
                f"**窗口状态**：已超出工作时段并进入收尾"
                f"（{now.astimezone(tz).strftime('%Y-%m-%d %H:%M')} {tz_name}；{source_label}）"
            )

        batch_ids = list(window.get("issue_ids") or [])
        batch_set = set(batch_ids)
        business_labels = PR_TYPE_LABELS - ({CONTROL_LABEL} | EXPLORE_LABELS)
        if started_dt:
            start_ts = int(started_dt.timestamp())
            done_biz = 0
            done_qa = 0
            created_biz = 0
            created_qa = 0
            for iid, row in (rows or {}).items():
                if iid == self.control_id:
                    continue
                labels = issue_labels(row)
                if CONTROL_LABEL in labels:
                    continue
                meta = issue_meta(row)
                owner = meta.get("mtw_native_scope")
                if is_explore_labels(labels) and (owner == self.scope or not owner):
                    kind = "qa"
                elif owner == self.scope and (labels & business_labels):
                    kind = "business"
                else:
                    continue
                ticket = parse_ticket(meta.get("mtw_ticket"))
                ticket_in_window = bool(ticket and ticket["since"] >= start_ts)
                updated_dt = parse_iso(row.get("updated_at"))
                updated_in_window = bool(updated_dt and updated_dt >= started_dt)
                created_dt = parse_iso(row.get("created_at"))
                created_in_window = bool(created_dt and created_dt >= started_dt)
                is_done = row.get("status") == "done" or row.get("status_category") == "done"
                if is_done and (iid in batch_set or updated_in_window or ticket_in_window):
                    if kind == "qa":
                        done_qa += 1
                    else:
                        done_biz += 1
                if created_in_window:
                    if kind == "qa":
                        created_qa += 1
                    else:
                        created_biz += 1
            done_total = done_biz + done_qa
            breakdown = []
            if done_biz:
                breakdown.append(f"业务单 {done_biz}")
            if done_qa:
                breakdown.append(f"QA 会话 {done_qa}")
            done_text = f"已完成 {done_total} 单" + (f"（{'、'.join(breakdown)}）" if breakdown else "")
            created_total = created_biz + created_qa
            created_text = f"，窗口期内新建 {created_total} 单" if created_total else ""
            details.append(f"**窗口期处理**：{done_text}{created_text}")

        drain_report = drain_report or {}
        remaining_keys = list(drain_report.get("remaining") or [])
        active_keys = [k for k in (drain_report.get("active") or []) if k not in remaining_keys]
        waiting_keys = set(remaining_keys) | set(active_keys)
        deferred_map = dict(drain_report.get("deferred") or {})
        missing_ids = list(drain_report.get("missing") or [])
        batch_done = sum(
            1
            for iid in batch_ids
            if iid in (rows or {})
            and (rows[iid].get("status") == "done" or rows[iid].get("status_category") == "done")
        )
        batch_cancelled = sum(
            1
            for iid in batch_ids
            if iid in (rows or {}) and rows[iid].get("status") in ("cancelled", "canceled")
        )

        if not batch_ids:
            details.append("**收尾结果**：无待收尾工单" if paused else "**收尾进度**：批次内无待处理工单，等待在途记录确认")
        else:
            parts = [f"本批共 {len(batch_ids)} 单"]
            if batch_done:
                parts.append(f"已完成 {batch_done} 单")
            if batch_cancelled:
                parts.append(f"已取消 {batch_cancelled} 单")
            if not paused:
                parts.append(f"等待完成 {len(waiting_keys)} 单")
            if deferred_map:
                parts.append(f"暂缓未完成 {len(deferred_map)} 单")
            if missing_ids:
                parts.append(f"缺失待复核 {len(missing_ids)} 单")
            label = "**收尾结果**" if paused else "**收尾进度**"
            details.append(f"{label}：{'，'.join(parts)}")

        list_limit = 15
        if not paused and waiting_keys:
            waiting_lines = []
            seen_wait = set()
            for iid in batch_ids:
                row = (rows or {}).get(iid)
                key = (row.get("identifier") if row else None) or iid
                if key in waiting_keys and key not in seen_wait:
                    seen_wait.add(key)
                    title = self._short_issue_title(row)
                    stage = self._issue_stage_label(row, is_active=(key in active_keys))
                    waiting_lines.append(f"`{key}` {title}（{stage}）" if title else f"`{key}`（{stage}）")
            for key in [*remaining_keys, *active_keys]:
                if key not in seen_wait:
                    seen_wait.add(key)
                    waiting_lines.append(f"`{key}`（处理中）")
            for line in waiting_lines[:list_limit]:
                details.append(f"等待完成：{line}")
            if len(waiting_lines) > list_limit:
                details.append(f"等待完成：…另有 {len(waiting_lines) - list_limit} 张工单仍在等待完成")

        if not paused and drain_report.get("pending"):
            pending_bits = []
            if MERGE_SLOT_KEY in self._control_meta:
                pending_bits.append("合并槽位待确认")
            if queue_drain.intake_pending(self._control_meta):
                pending_bits.append("在途建单/发现待核对")
            if pending_bits:
                details.append(f"**其他待确认**：{'、'.join(pending_bits)}")

        if deferred_map:
            deferred_lines = []
            seen_def = set()
            for iid in batch_ids:
                row = (rows or {}).get(iid)
                key = (row.get("identifier") if row else None) or iid
                if key in deferred_map and key not in seen_def:
                    seen_def.add(key)
                    title = self._short_issue_title(row)
                    why = self._deferred_reason_label(deferred_map[key])
                    deferred_lines.append(f"`{key}` {title}（{why}）" if title else f"`{key}`（{why}）")
            for key, code in deferred_map.items():
                if key not in seen_def:
                    seen_def.add(key)
                    deferred_lines.append(f"`{key}`（{self._deferred_reason_label(code)}）")
            for line in deferred_lines[:list_limit]:
                details.append(f"暂缓未完成：{line}")
            if len(deferred_lines) > list_limit:
                details.append(f"暂缓未完成：…另有 {len(deferred_lines) - list_limit} 张暂缓工单，请查看 work_window.py 状态或 Dispatch Run 报告")

        if paused and paused_count is not None:
            details.append(f"**已暂停自动化**：{paused_count} 条")

        if not paused:
            reason = "work_window_expired_draining"
            action_hint = "已停止探索新问题和创建新工单；截止前已有的未结工单将继续正常派发、开发、审查、验收与按授权合并，全部收尾后自动暂停并再次通知。"
            phase = "expired"
        else:
            reason = "work_window_expired_paused" if started_now else "work_window_drain_paused"
            action_hint = "托管自动化已暂停（项目日报/周报保持独立排期）；如需恢复请运行 work_window.py --resume。"
            raw_sched = self._control_meta.get(WORK_SCHEDULE_KEY)
            if raw_sched and origin == "schedule":
                try:
                    sched = parse_work_schedule(raw_sched)
                except ValueError:
                    sched = None
                if sched and sched.get("enabled"):
                    next_open = work_schedule_state(sched, now=now).get("next_open_at")
                    if next_open is not None:
                        sched_tz = sched["timezone"]
                        next_str = next_open.astimezone(ZoneInfo(sched_tz)).strftime("%Y-%m-%d %H:%M")
                        action_hint = (
                            f"托管自动化已暂停（项目日报/周报保持独立排期）；下个工作窗口 {next_str} ({sched_tz}) "
                            f"将由本机 Watchdog 自动恢复，如需提前恢复请运行 work_window.py --resume。"
                        )
            phase = "paused"

        cycle_id = window.get("intake_until") or window.get("armed_at") or format_utc(now)
        return self._notify(
            event_type="work_window",
            reason=reason,
            dedupe_key=f"work_window:{self.scope}:{phase}:{cycle_id}",
            details=details,
            action_hint=action_hint,
        )

    def _finish_drain(self, window, *, started_now=False):
        if self._check_control_safe_for_write() or self._maintenance:
            return
        if queue_drain.current(self._control_meta) != window:
            return
        now = self.io.now()
        rows = queue_drain.inventory(self.project, self.io.cli)
        if dispatch_recovery.drain_followups(self, window, rows):
            # A worker can finish between issue listing and the final Run checks.
            # Only Dispatch changes membership, under the same lock as pause/rollover.
            with self._control_lifecycle_lock() as locked:
                if not locked:
                    return
                rows = queue_drain.inventory(self.project, self.io.cli)
                additions = dispatch_recovery.drain_followups(self, window, rows)
                if (self._check_control_safe_for_write() or self._maintenance
                        or queue_drain.current(self._control_meta) != window
                        or queue_drain.CLOSING_KEY in self._control_meta):
                    return
                if additions:
                    window = dict(window, issue_ids=sorted(set(window["issue_ids"]) | additions))
                    self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(window), count_budget=False)
                    self.report["work_window"] = work_window_summary(window, now=self.io.now())
                    self._note("drain_followups", issues=sorted(additions))
        paused = {lane for lane, rule in self._autopilots.items() if rule.get("status") == "paused"}

        def progress(inventory):
            notices = {i for i in window["issue_ids"] if i in inventory
                       and (notice := self._pending_notice(inventory[i]))
                       and (notice.get("explain") or (self.notifier and i not in self._inactive_notices))}
            notices.update(i for i in window["issue_ids"] if i in inventory
                           and inventory[i].get("status") in OPEN_STATUSES.split(",")
                           and issue_meta(inventory[i]).get("mtw_pending_manual_merge")
                           and issue_labels(inventory[i]) & {PR_MERGE_LABEL, "mtw:verify:ci"})
            return queue_drain.progress(window, inventory, self._control_meta, self.excluded_labels, self.io.now(),
                                        stalled=self._drain_stalled, paused_lanes=paused, pending_notices=notices,
                                        rsi_waiting=rsi_queue.drain_waiting(self, window, inventory),
                                        system_blocked=self._system_blocked)

        result = progress(rows)
        self.report["drain"] = result
        if self._failed_alerts:
            result["ready"] = False
            result["pending_notifications"] = sorted(self._failed_alerts)
        if not result["ready"]:
            if started_now:
                self._notify_work_window(window, rows, result, paused=False)
            return
        with self._control_lifecycle_lock() as locked:
            if not locked:
                if started_now:
                    self._notify_work_window(window, rows, result, paused=False)
                return
            # A self-closed QA issue can still be running. Neither an empty lane nor
            # a missing item nor a run that is still finishing proves completion.
            active = multica_api.parallel_reads({
                iid: lambda i=iid: self._issue_runs(i, active=True) for iid in window["issue_ids"]
            })
            result["active"] = [rows[i].get("identifier") or i for i, runs in active.items() if runs]
            if result["active"]:
                result["ready"] = False
                if started_now:
                    self._notify_work_window(window, rows, result, paused=False)
                return
            # A dependency may have cleared or a ticket reopened during the Run checks.
            refreshed_rows = queue_drain.inventory(self.project, self.io.cli)
            if dispatch_recovery.drain_followups(self, window, refreshed_rows):
                result.update(ready=False, pending=True)
                return  # Reconcile the late receipt under a fresh lifecycle lock next pass.
            refreshed = progress(refreshed_rows)
            if refreshed != {k: v for k, v in result.items() if k != "active"}:
                self.report["drain"] = refreshed
                if started_now:
                    self._notify_work_window(window, refreshed_rows, refreshed, paused=False)
                return
            live_autopilots = self._discover_autopilots()
            if paused != {lane for lane, rule in live_autopilots.items() if rule.get("status") == "paused"}:
                if started_now:
                    self._notify_work_window(window, refreshed_rows, result, paused=False)
                return
            if (self._check_control_safe_for_write() or self._maintenance
                    or queue_drain.current(self._control_meta) != window
                    or queue_drain.intake_pending(self._control_meta) or MERGE_SLOT_KEY in self._control_meta):
                if started_now and queue_drain.current(self._control_meta) == window:
                    self._notify_work_window(window, refreshed_rows, result, paused=False)
                return
            if any(w["paused"] != (self._control_meta.get(BOT_PAUSE_PREFIX + w["id"]) is not None)
                   for pool in self._pool_status.values() for w in pool):
                if started_now:
                    self._notify_work_window(window, refreshed_rows, result, paused=False)
                return  # An operator may have just made a deferred ticket runnable.
            now = self.io.now()
            schedule = parse_work_schedule(self._control_meta.get(WORK_SCHEDULE_KEY))
            period = work_schedule_state(schedule, now=now) if schedule and schedule.get("enabled") else None
            if (period and period["in_window"]
                    and (window.get("origin") == "schedule" or _previous_timed_window(window, period))):
                record = schedule_window_record(schedule, now=now)
                if not self.dry_run:
                    self._set_meta(self.control_id, WORK_WINDOW_KEY, encode_work_window(record), count_budget=False)
                    queue_drain.clear_report_parts(self.io.cli, self.control_id, self._control_meta)
                self.report["work_window"] = work_window_summary(record, now=now)
                self._note("work_window_schedule_rollover", schedule_date=record["schedule_date"], pause_at=record["pause_at"])
                return
            self._note("drain_complete", deferred=result["deferred"])
            exit_reason = self._pause_window(dict(window, report=result), live_autopilots, now)
            self.report["exit_reason"] = exit_reason
            if exit_reason == "work_window_paused":
                saved_win = self.report.get("work_window") or window
                paused_ids = saved_win.get("paused_autopilot_ids")
                self._notify_work_window(
                    window,
                    refreshed_rows,
                    result,
                    paused=True,
                    started_now=started_now,
                    paused_count=len(paused_ids) if isinstance(paused_ids, list) else None,
                )

    def _quota_binding_state(self):
        """Use only the native installation that owns this dispatcher and CONTROL."""
        home = self.runtime_home or self.config_home
        if not home:
            return None
        try:
            state = native_state(home)
            embedded = state.get("embedded") if isinstance(state, dict) else None
            if (isinstance(embedded, dict) and state.get("workspace") == self.workspace
                    and state.get("project") == self.project and state.get("control_issue") == self.control_id
                    and scope_digest(state) == self.scope and embedded.get("native_scope") == self.scope
                    and embedded.get("dispatcher_agent") == self.dispatcher_id
                    and embedded.get("explore_agent", self.dispatcher_id) == self.explore_agent_id):
                return state
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _check_autopilot_protection_and_staleness(self):
        found = self._discover_autopilots()
        if self.mode in found:
            self.report["autopilot_status"] = found[self.mode].get("status", "unknown")
        else:
            self.report["autopilot_status"] = "audit"
        now = self.io.now()
        self.report["work_window"] = work_window_summary(self._control_meta.get(WORK_WINDOW_KEY), now=now)
        if self._control_meta.get(WORK_SCHEDULE_KEY):
            self.report["work_schedule"] = work_schedule_summary(self._control_meta.get(WORK_SCHEDULE_KEY), now=now)
        total_pending = 0
        quota_breach = None
        if self.runtime_home:
            from dispatch_runtime import parallel_reads
            from native_autopilots import dispatch_history
            lane_runs = parallel_reads({
                lane: lambda ap=ap: (execution_history(self.io.cli, ap["id"]) if self.dry_run or self.mode == "audit"
                                     else dispatch_history(self.io.cli, ap["id"], self.runtime_home, now))
                for lane, ap in found.items()
            })
        else:
            lane_runs = {lane: execution_history(self.io.cli, ap["id"]) for lane, ap in found.items()}
        binding_state = self._quota_binding_state() if self.mode != "audit" else None
        if self.mode != "audit":
            identify_previous_runtime_failures(binding_state, found, lane_runs, self.io.cli)
        for lane, rows in lane_runs.items():
            ordered = sorted(rows, key=lambda r: (run_time(r), r["id"]))
            failures, probes = quota_assessment(binding_state, lane, found[lane]["id"], ordered, self._control_meta, now)
            if probes:
                self.report.setdefault("quota_recovery_pending", {})[lane] = [r["id"] for r in probes]
            for row in failures:
                quota_breach = (lane, row["id"], row.get("failure_reason"))
            outstanding = [r for r in ordered if r.get("status") not in TERMINAL]
            total_pending += len(outstanding)
            if lane == self.mode and ordered:
                self.report["latest_run_status"] = ordered[-1].get("status", "unknown")
        self.report["pending_or_running"] = total_pending

        if self.mode == "audit":
            return None

        if self.require_live_trigger and not self.task_id:
            active = [r for r in lane_runs[self.mode] if r.get("status") not in TERMINAL]
            if len(active) != 1 or active[0].get("status") != "running":
                return "invalid_trigger"
            self.task_id = active[0]["id"]
        if self.task_id:
            matches = [r for r in lane_runs[self.mode]
                       if self.task_id in (r.get("task_id"), r.get("id"))]
            if len(matches) != 1 or matches[0].get("status") != "running":
                return "invalid_trigger"
            if self.claimed_run_id and self.claimed_run_id not in (matches[0].get("id"), matches[0].get("task_id")):
                raise ValueError("Dispatch task identity changed")

        if quota_breach or total_pending > DISPATCH_BACKLOG_LIMIT:
            reason = f"quota:{quota_breach}" if quota_breach else f"backlog:{total_pending}"
            self._note("protection_pause", reason=reason)
            if not self.dry_run:
                with self._control_lifecycle_lock() as locked:
                    if not locked:
                        return "operator_hold"
                    # Save the exact acknowledged pause set. Unknown or partial pauses
                    # can alert, but never qualify for automatic release.
                    key = "mtw_native_protection"
                    record = dict(kind="quota" if quota_breach else "backlog", since=format_utc(now),
                                  scope=self.scope, id=uuid.uuid4().hex, phase="prepared")
                    if self._check_control_safe_for_write() or self._maintenance:
                        return "operator_hold"
                    self._set_meta(self.control_id, key, compact_json(record), count_budget=False)
                    if self._check_control_safe_for_write() or self._maintenance:
                        return "operator_hold"
                    self._set_meta(self.control_id, "mtw_native_operator_hold", "protection", count_budget=False)
                    paused = self._pause_managed_autopilots(found)
                    if self._control_meta.get(key) == compact_json(record) and not self.report["blocked"]:
                        record.update(phase="paused", paused=paused)
                        self._set_meta(self.control_id, key, compact_json(record), count_budget=False)
                        if self.runtime_home and record["kind"] == "backlog":
                            from resources import save
                            save(self.runtime_home / "backlog-pause.json", record)
            self._notify_system_block(
                self.control_id,
                "protection_paused",
                details=["触发保护：额度不足" if quota_breach else f"待执行数量 {total_pending}", f"受管巡检模式 {self.mode}"],
            )
            return "protection_paused"

        window_stop = self._check_work_window_pause()
        if window_stop:
            return window_stop

        # Check paused or hold
        ap = found[self.mode]
        if ap.get("status") == "paused" and self._maintenance != "handoff-only":
            return "paused"

        # Stale trigger / superseded run check
        rows = sorted(lane_runs[self.mode], key=lambda r: (run_time(r), r["id"]))
        active_rows = [r for r in rows if r.get("status") not in TERMINAL]
        current_run = None
        if self.task_id:
            current_run = matches[0]
        elif active_rows:
            current_run = active_rows[-1]
        if current_run:
            age = (now - run_time(current_run)).total_seconds()
            if age > STALE_LIMIT_SECONDS[self.mode]:
                self._note("stale_trigger_skip", run_id=current_run["id"], age_seconds=int(age))
                return "stale_trigger"
            if any(run_time(r) > run_time(current_run) for r in active_rows if r["id"] != current_run["id"]):
                self._note("superseded_run_skip", run_id=current_run["id"])
                return "superseded_run"
        return None

    def _cooldown_until(self, agent_id, runtime_id, now_ts):
        cd = parse_json_str(self._control_meta.get("mtw_cooldown." + agent_id))
        if (isinstance(cd, dict) and type(cd.get("until")) in (int, float) and cd["until"] > now_ts
                and not (cd.get("runtime_id") and runtime_id and cd["runtime_id"] != runtime_id)):
            return int(cd["until"])
        return 0

    def _inspect_pools(self):
        occupied_by_agent = {}
        pool_ids = {w["id"] for members in self.pools.values() for w in members}
        self._routing_history = {}
        self._worker_profiles = {}
        if self.runtime_home:
            from dispatch_runtime import parallel_reads
            inventory = parallel_reads({
                "agents": lambda: self.io.cli("agent", "list"),
                "runtimes": lambda: self.io.cli("runtime", "list"),
            })
            agents, runtimes = inventory["agents"], inventory["runtimes"]
            if self.mode != "audit" and any(len(pool) > 1 for pool in self.pools.values()):
                stamp = self.io.now().timestamp()
                known = self._routing_issues | worker_routing.recent_issues(
                    self.runtime_home, self.scope, stamp, snapshot=self._advisory_history())
                if len(known) >= worker_routing.MIN_ISSUES:
                    actual = {a["id"]: a.get("runtime_id") for a in agents}
                    self._routing_history = {
                        w["id"]: worker_routing.History(self.workspace, w["id"], w["runtime_id"], known, stamp)
                        for pool in self.pools.values() if len(pool) > 1 for w in pool
                        if w.get("runtime_id") and actual.get(w["id"]) == w["runtime_id"]
                    }
            ids = {w["id"] for role, members in self.pools.items() for w in members
                   if self.mode == "audit"
                   or (self.mode == "dev" and self.unified_intake)
                   or (role in ("qa", "issue")) == (self.mode in ("qa", "qa_handoff"))}
            # The list omits instructions. Use the same bounded pool for both
            # independent reads, so long task histories don't stall every get.
            online = {rt["id"] for rt in runtimes if rt.get("status") == "online"}
            reads = {}
            for a in agents:
                aid = a["id"]
                if aid in pool_ids and not isinstance(a.get("instructions"), str):
                    reads["instructions", aid] = lambda row=a: self._worker_instructions(row)
                if aid in ids and a.get("runtime_id") in online:
                    reads["load", aid] = lambda agent=aid: self._worker_load(agent)
            results = parallel_reads(reads)
            for a in agents:
                aid = a["id"]
                if ("instructions", aid) in results:
                    a["instructions"] = results["instructions", aid]
                if ("load", aid) in results:
                    occupied_by_agent[aid] = results["load", aid]
        else:
            agents = self.io.cli("agent", "list")
            runtimes = self.io.cli("runtime", "list")
            multica_api.hydrate_instructions(
                agents,
                self.io.cli,
                predicate=lambda a: a.get("id") in pool_ids,
                parallel=multica_api.is_real_cli(getattr(self.io, "_cli", self.io.cli)),
            )
        self._agents_by_id = {a["id"]: a for a in agents}
        self._runtimes_by_id = {r["id"]: r for r in runtimes}
        now_ts = int(self.io.now().timestamp())
        status = {}
        for role, members in self.pools.items():
            role_list = []
            for entry in members:
                aid = entry["id"]
                agent = self._agents_by_id.get(aid)
                rt = self._runtimes_by_id.get(agent.get("runtime_id")) if agent else None
                reasons = []
                lines = (agent.get("instructions") or "").splitlines() if agent else []
                if not agent:
                    reasons.append("agent_missing")
                elif role == "issue":
                    if "MTW_NATIVE_ISSUEBOT 1" not in lines:
                        reasons.append("missing_issuebot_marker")
                    if not matches_scope(self.config, agent, "issue"):
                        reasons.append("scope_mismatch")
                    if not worker_concurrency_matches("issue", agent) or agent.get("max_concurrent_tasks") != entry.get("max_concurrent_tasks", 1):
                        reasons.append("concurrency_mismatch")
                    if not rt or rt.get("status") != "online":
                        reasons.append("runtime_offline")
                elif role == "scan":
                    if "MTW_NATIVE_FEATUREBOT 1" not in lines and "MTW_NATIVE_SCANBOT 1" not in lines:
                        reasons.append("missing_featurebot_marker")
                    if not (matches_scope(self.config, agent, "scan") or matches_scope(self.config, agent, "feature")):
                        reasons.append("scope_mismatch")
                    if not rt or rt.get("status") != "online":
                        reasons.append("runtime_offline")
                    if ISSUE_WORKTREE_LINE not in lines:
                        reasons.append("missing_issue_worktree")
                    if [line for line in lines if line.startswith("MTW_NATIVE_PRECOMMIT ")] != [DELIVERY_MARKER]:
                        reasons.append("missing_precommit_2")
                elif role == "testcase":
                    if "MTW_NATIVE_TESTCASEBOT 1" not in lines and "MTW_NATIVE_TESTBOT 1" not in lines:
                        reasons.append("missing_testcasebot_marker")
                    if not (matches_scope(self.config, agent, "testcase") or matches_scope(self.config, agent, "test")):
                        reasons.append("scope_mismatch")
                    if not rt or rt.get("status") != "online":
                        reasons.append("runtime_offline")
                    if ISSUE_WORKTREE_LINE not in lines:
                        reasons.append("missing_issue_worktree")
                    if [line for line in lines if line.startswith("MTW_NATIVE_PRECOMMIT ")] != [DELIVERY_MARKER]:
                        reasons.append("missing_precommit_2")
                else:
                    if "MTW_NATIVE_WORKER 1" not in lines:
                        reasons.append("missing_worker_marker")
                    if lines.count("MTW_NATIVE_LABEL_PREFIX mtw:") != 1:
                        reasons.append("missing_label_prefix")
                    if role == "deliver":
                        if not (matches_scope(self.config, agent, "deliver") or matches_scope(self.config, agent, "verify")):
                            reasons.append("scope_mismatch")
                        if not worker_concurrency_matches("verify", agent) or agent.get("max_concurrent_tasks") != entry.get("max_concurrent_tasks", 1):
                            reasons.append("concurrency_mismatch")
                    else:
                        if not matches_scope(self.config, agent, role):
                            reasons.append("scope_mismatch")
                        if not worker_concurrency_matches(role, agent) or agent.get("max_concurrent_tasks") != entry.get("max_concurrent_tasks", 1):
                            reasons.append("concurrency_mismatch")
                    if not rt or rt.get("status") != "online":
                        reasons.append("runtime_offline")
                    if role == "qa" and lines.count(QA_BUDGET_LINE) != 1:
                        reasons.append("missing_qa_budget_3")
                    if role in ("dev", "review", "verify", "deliver"):
                        if ISSUE_WORKTREE_LINE not in lines:
                            reasons.append("missing_issue_worktree")
                        if [line for line in lines if line.startswith("MTW_NATIVE_PRECOMMIT ")] != [DELIVERY_MARKER]:
                            reasons.append("missing_precommit_2")
                    if role in ("verify", "deliver"):
                        if lines.count(CI_MARKER) != 1 or lines.count(MERGE_SLOT_MARKER) != 1:
                            reasons.append("missing_verify_ci_markers")

                pause_val = self._control_meta.get(BOT_PAUSE_PREFIX + aid)
                paused = False
                if pause_val is not None:
                    paused = True
                    if pause_val != "paused":
                        reasons.append(f"invalid_pause_value:{pause_val}")

                current_rt_id = (rt or {}).get("id") or (agent or {}).get("runtime_id")
                cooldown_until = self._cooldown_until(aid, current_rt_id, now_ts)

                occupied = 0
                active_keys = set()
                active_tasks = []
                if agent and not reasons:
                    active_tasks = occupied_by_agent.get(aid, []) if self.runtime_home else self._worker_load(aid)
                    active_keys = {t.get("issue_id") or t["id"] for t in active_tasks or ()}
                    occupied = len(active_keys)

                maximum = entry.get("max_concurrent_tasks", 1)
                limit, expiry = capacity(self._control_meta, self.scope, self.dispatcher_id, aid, maximum, now_ts)
                if active_tasks is None:
                    limit = 0
                    self._block(aid, "worker_tasks_unavailable")
                if expiry == "invalid":
                    reasons.append("invalid_general_capacity")
                ws_policy = parse_issue_workspace_marker(lines) if agent else None
                merge_allow = False
                opt_grant = {"commit": "deny", "push": "deny", "merge": "deny"}
                ci_grant = "deny"
                if role in ("verify", "deliver") and agent:
                    try:
                        merge_allow = verify_merge_grant(lines)
                    except ValueError:
                        merge_allow = False
                    try:
                        opt_grant = optimization_grant(lines)
                    except ValueError:
                        pass
                    try:
                        ci_grant = branch_ci_grant(lines)
                    except ValueError:
                        ci_grant = "deny"

                role_list.append(
                    dict(
                        id=aid,
                        name=entry.get("name") or (agent["name"] if agent else aid),
                        role=role,
                        agent=agent,
                        runtime=rt,
                        daemon_id=(rt or {}).get("daemon_id"),
                        ws_policy=ws_policy,
                        lines=lines,
                        limit=limit,
                        maximum=maximum,
                        capacity_until=expiry,
                        occupied=occupied,
                        active_keys=active_keys,
                        reserved=0,
                        paused=paused,
                        cooldown_until=cooldown_until,
                        reasons=reasons,
                        merge_allow=merge_allow,
                        delivery_allow=(VERIFY_DELIVERY_ALLOW in lines) if role in ("verify", "deliver") else False,
                        opt_grant=opt_grant,
                        ci_grant=ci_grant,
                        has_qa_findings=(QA_FINDINGS_LINE in lines),
                        has_qa_refactor=(QA_REFACTOR_LINE in lines),
                        has_qa_sweep=(QA_SWEEP_LINE in lines),
                        qa_paths=qa_paths.PATH_MARKER in lines,
                        fixed_qa=qa_paths.FIXED_MARKER in lines,
                        browser_session_qa=(qa_paths.BROWSER_SESSION_MARKER in lines
                                            and qa_paths.FIXED_MARKER in lines
                                            and qa_paths.ISOLATED_MARKER in lines
                                            and qa_paths.PATH_MARKER in lines
                                            and qa_paths.DOKI_MARKER in lines
                                            and (self.repository, self.branch) == qa_paths.DOKI),
                        reviewed_history_qa=(qa_paths.HISTORY_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        room_identity_qa=(qa_paths.ROOM_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        d20_qa=(qa_paths.D20_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        conditional_worldbook_qa=(qa_paths.WORLDBOOK_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        private_playtest_qa=(qa_paths.PRIVATE_PLAYTEST_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        dev_qa_env_gate_qa=(qa_paths.DEV_QA_ENV_GATE_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        dev_qa_paired_grants_qa=(qa_paths.DEV_QA_PAIRED_GRANTS_MARKER in lines
                                                 and (self.repository, self.branch) == qa_paths.DOKI),
                        migration_guidance_qa=(qa_paths.MIGRATION_GUIDANCE_MARKER in lines
                                               and (self.repository, self.branch) == qa_paths.DOKI),
                        pack_seed_migration_qa=(qa_paths.PACK_SEED_MIGRATION_MARKER in lines
                                                and (self.repository, self.branch) == qa_paths.DOKI),
                        cabinet_public_catalog_qa=(qa_paths.CABINET_PUBLIC_CATALOG_MARKER in lines
                                                   and (self.repository, self.branch) == qa_paths.DOKI),
                        creator_bot_skills_qa=(qa_paths.CREATOR_BOT_SKILLS_MARKER in lines
                                               and (self.repository, self.branch) == qa_paths.DOKI),
                        private_backend_qa=(qa_paths.MATRIX_DEPS_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        capacity_qa=(qa_paths.CAPACITY_MARKER in lines and qa_paths.ISOLATED_MARKER in lines and qa_paths.FIXED_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        interaction_consent_qa=(qa_paths.CONSENT_MARKER in lines
                                                and qa_paths.PATH_MARKER in lines
                                                and qa_paths.DOKI_MARKER in lines
                                                and (self.repository, self.branch) == qa_paths.DOKI),
                        npc_payoff_refresh_qa=(qa_paths.NPC_PAYOFF_REFRESH_MARKER in lines
                                               and qa_paths.FIXED_MARKER in lines
                                               and qa_paths.ISOLATED_MARKER in lines
                                               and qa_paths.PATH_MARKER in lines
                                               and qa_paths.DOKI_MARKER in lines
                                               and (self.repository, self.branch) == qa_paths.DOKI),
                        map_fare_en_qa=(qa_paths.MAP_FARE_EN_MARKER in lines
                                        and qa_paths.FIXED_MARKER in lines
                                        and qa_paths.ISOLATED_MARKER in lines
                                        and qa_paths.PATH_MARKER in lines
                                        and qa_paths.DOKI_MARKER in lines
                                        and (self.repository, self.branch) == qa_paths.DOKI),
                        account_switch_qa=(qa_paths.ACCOUNT_SWITCH_MARKER in lines
                                           and qa_paths.ISOLATED_MARKER in lines
                                           and qa_paths.PATH_MARKER in lines
                                           and qa_paths.DOKI_MARKER in lines
                                           and (self.repository, self.branch) == qa_paths.DOKI),
                        locked_app_cli_qa=(qa_paths.LOCKED_APP_CLI_MARKER in lines
                                           and qa_paths.FIXED_MARKER in lines
                                           and qa_paths.ISOLATED_MARKER in lines
                                           and qa_paths.PATH_MARKER in lines
                                           and qa_paths.DOKI_MARKER in lines
                                           and (self.repository, self.branch) == qa_paths.DOKI),
                        account_profile_qa=(qa_paths.ACCOUNT_PROFILE_MARKER in lines
                                            and qa_paths.FIXED_MARKER in lines
                                            and qa_paths.ISOLATED_MARKER in lines
                                            and qa_paths.PATH_MARKER in lines
                                            and qa_paths.DOKI_MARKER in lines
                                            and (self.repository, self.branch) == qa_paths.DOKI),
                        supplies_localization_qa=(qa_paths.SUPPLIES_LOCALIZATION_MARKER in lines
                                                  and qa_paths.PATH_MARKER in lines
                                                  and qa_paths.DOKI_MARKER in lines
                                                  and (self.repository, self.branch) == qa_paths.DOKI),
                        h5_package_validation_qa=(qa_paths.H5_PACKAGE_VALIDATION_MARKER in lines
                                                   and qa_paths.PATH_MARKER in lines
                                                   and qa_paths.DOKI_MARKER in lines
                                                   and (self.repository, self.branch) == qa_paths.DOKI),
                        h5_phone_lobby_qa=(qa_paths.H5_PHONE_LOBBY_MARKER in lines
                                           and qa_paths.PATH_MARKER in lines
                                           and qa_paths.DOKI_MARKER in lines
                                           and (self.repository, self.branch) == qa_paths.DOKI),
                        h5_release_sod_qa=(qa_paths.H5_RELEASE_SOD_MARKER in lines
                                           and qa_paths.FIXED_MARKER in lines
                                           and qa_paths.ISOLATED_MARKER in lines
                                           and qa_paths.PATH_MARKER in lines
                                           and qa_paths.DOKI_MARKER in lines
                                           and (self.repository, self.branch) == qa_paths.DOKI),
                        h5_advisor_offline_playtest_qa=(qa_paths.H5_ADVISOR_OFFLINE_PLAYTEST_MARKER in lines
                                                        and qa_paths.FIXED_MARKER in lines
                                                        and qa_paths.ISOLATED_MARKER in lines
                                                        and qa_paths.PATH_MARKER in lines
                                                        and qa_paths.DOKI_MARKER in lines
                                                        and (self.repository, self.branch) == qa_paths.DOKI),
                        h5_advisor_source_review_qa=(qa_paths.H5_ADVISOR_SOURCE_REVIEW_MARKER in lines
                                                     and qa_paths.FIXED_MARKER in lines
                                                     and qa_paths.ISOLATED_MARKER in lines
                                                     and qa_paths.PATH_MARKER in lines
                                                     and qa_paths.DOKI_MARKER in lines
                                                     and (self.repository, self.branch) == qa_paths.DOKI),
                        isolated_qa=(qa_paths.ISOLATED_MARKER in lines and qa_paths.PATH_MARKER in lines
                                     and qa_paths.DOKI_MARKER in lines and (self.repository, self.branch) == qa_paths.DOKI),
                        qa_capabilities=(qa_paths.CAPABILITIES if qa_paths.DOKI_MARKER in lines and
                                         (self.repository, self.branch) == qa_paths.DOKI else set()),
                        has_branch_ci=(BRANCH_CI_MARKER in lines),
                    )
                )
            status[role] = role_list
        self._worker_profiles = {aid: history.profile() for aid, history in self._routing_history.items()}
        self._routing_history = {}
        self._pool_status = status
        return status

    def _worker_instructions(self, row):
        """An unavailable or replaced worker must not disable a healthy peer."""
        try:
            detail = self.io.cli("agent", "get", row["id"])
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return ""
        if (not isinstance(detail, dict) or not isinstance(detail.get("instructions"), str)
                or any(detail.get(k) != row.get(k) for k in ("id", "runtime_id", "owner_id", "workspace_id")
                       if k in row)):
            return ""
        return detail["instructions"]

    def _worker_info(self, role, agent_id):
        for w in self._pool_status.get(role, []):
            if w["id"] == agent_id:
                return w
        return None

    def _release_worker_slot(self, agent_id, issue_id):
        if not agent_id or not issue_id:
            return
        for members in self._pool_status.values():
            for w in members:
                if w["id"] == agent_id and issue_id in w.get("active_keys", set()):
                    w["active_keys"].discard(issue_id)
                    w["occupied"] = max(0, w["occupied"] - 1)

    def _can_dispatch_worker(self, w):
        return (
            w is not None
            and not w["reasons"]
            and not w["paused"]
            and w["cooldown_until"] == 0
            and (w["occupied"] + w["reserved"]) < w["limit"]
        )

    def _transition_reads(self, item, worker=None):
        """Read CONTROL, the issue and its Runs together. Never share a snapshot across a write."""
        iid = item["id"]
        reads = dict(allowed=lambda: self._admit_claim(item, worker) if worker else not self._check_control_safe_for_write(),
                     issue=lambda: self._get_issue(iid),
                     runs=lambda: self._issue_runs(iid, active=worker is None))
        with multica_api.uncached_reads():
            if self.runtime_home and multica_api.is_real_cli(getattr(self.io, "_cli", None)):
                return multica_api.parallel_reads(reads)
            return {name: read() for name, read in reads.items()}

    def _idle_history(self, iid, runs):
        return (all(isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"]
                    and r.get("status") in RUN_TERMINAL and r.get("issue_id", iid) == iid
                    and r.get("workspace_id", self.workspace) == self.workspace for r in runs)
                and len({r["id"] for r in runs}) == len(runs))

    def _transition_current(self, item, owner, status, ticket, expected, *, add=(), remove=(), worker=None,
                            prior_runs=None):
        """Recheck the transition after status/metadata writes, before replacing an assignee."""
        if self.dry_run:
            return True
        iid = item["id"]
        snapshot = self._transition_reads(item, worker)
        history = snapshot["runs"]
        # Also catch a late Run that already finished while the claim was written.
        changed = (bool(history) if prior_runs is None else
                   not self._idle_history(iid, history) or {r["id"] for r in history} != set(prior_runs))
        fresh = snapshot["issue"]
        current, original = issue_meta(fresh), issue_meta(item)
        labels = (issue_labels(item) - set(remove)) | set(add)
        if (not snapshot["allowed"] or changed or fresh.get("id") != iid
                or fresh.get("project_id") != self.project or fresh.get("status") != status
                or fresh.get("blocked_count") or fresh.get("assignee_id") != owner
                or (worker and worker.get("role") == "qa" and fresh.get("description") != item.get("description"))
                or issue_labels(fresh) != labels or current.get("mtw_ticket") != ticket
                or current.get("mtw_native_scope") != self.scope
                or any(fresh.get(k) != item.get(k) for k in ("creator_id", "creator_type", "requester_id"))
                or (current != original if expected is None else any(current.get(k) != v for k, v in expected.items()))
                or any(original.get(k) != v for k, v in ticket_actions(current, ticket).items())
                or (PR_MERGE_LABEL in labels and parse_pr_request(fresh.get("description"))
                    != parse_pr_request(self._ensure_description(item)))):
            self._block(iid, "handoff_state_changed")
            self.report["waiting"] += 1
            return False
        return True

    def _assign_worker(self, item, worker, claim, *, merge_slot=None):
        """Assign once and bind only the unique new Run chain, even after a lost response."""
        from project_rsi_project import HOLD as project_repair_key
        issue_id = item["id"]
        stage = claim.get("stage")
        fields = dict(mtw_native_claim=compact_json(claim), mtw_native_handoff=None)
        fields.update({key: issue_meta(item).get(key) for key in (
            "mtw_consumed", "mtw_issue_workspace", "mtw_result", project_repair_key,
            "mtw_qa_reads", "mtw_qa_retry_reason", "mtw_qa_action", "mtw_human_action", "mtw_submit_comment",
            "mtw_native_retries", "mtw_native_retry_run", qa_paths.REPAIR_KEY, qa_paths.RESUME_KEY, rsi_queue.PENDING,
        )})
        if stage and stage != PR_MERGE_STAGE:
            fields[POLICY["stage_inputs"][stage]] = claim["input"]
        if not self._transition_current(item, None, "in_review" if stage else "in_progress",
                                        claim["ticket"], fields, add=[stage] if stage else [], worker=worker,
                                        prior_runs=claim["prior_run_ids"]):
            return False
        if not self.dry_run and not self._restart_matches(item, claim, worker):
            self._blocked_handoff(item, "qa_resume_origin_mismatch")
            return False
        if (not self.dry_run and stage in ("mtw:verify:ci", PR_MERGE_STAGE)
                and merge_slot_action(self._control_meta, merge_slot, ready=True) != "resume"):
            self._blocked_handoff(item, "merge_slot_uncertain")
            return False
        lost = None
        try:
            self._assign(issue_id, worker["id"])
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            if isinstance(exc, RuntimeError) and not multica_api.is_transient_transport_error(exc):
                raise
            lost = exc
        # Reserve capacity before any further I/O. A failed read is not proof
        # of a free worker and never authorizes another assignment.
        worker["reserved"] += 1
        tip = None
        if not self.dry_run:
            with multica_api.uncached_reads():
                if self.runtime_home or lost:
                    snapshot = multica_api.parallel_reads({
                        "issue": lambda: self._get_issue(issue_id),
                        "history": lambda: self._issue_runs(issue_id),
                    })
                    fresh, history = snapshot["issue"], snapshot["history"]
                    meta = issue_meta(fresh)
                    if (fresh.get("id") != issue_id or fresh.get("project_id") != self.project
                            or fresh.get("assignee_id") != worker["id"] or fresh.get("blocked_count")
                            or fresh.get("assignee_type") == "member"
                            or fresh.get("status") != ("in_review" if claim.get("stage") else "in_progress")
                            or issue_labels(fresh) & (self.excluded_labels | {NEED_HUMAN_LABEL})
                            or meta.get("mtw_native_scope") != self.scope or meta.get("mtw_ticket") != claim["ticket"]
                            or meta.get("mtw_consumed") == claim["ticket"]
                            or parse_json_str(meta.get("mtw_native_claim")) != claim):
                        if lost:
                            raise lost
                        self._blocked_handoff(fresh, "claim_assignee_mismatch")
                        return False
                else:
                    history = self._issue_runs(issue_id)
                prior = set(claim["prior_run_ids"])
                tip, earlier = resolve_prepared_run_chain(prior, worker["id"], history)
                if tip and (not prior <= {r["id"] for r in history}
                            or any(r.get("issue_id", issue_id) != issue_id or r.get("workspace_id", self.workspace) != self.workspace
                                   or (r["id"] in prior and r.get("status") not in RUN_TERMINAL) for r in history)):
                    tip = None
                if lost:
                    if not tip or self._check_control_safe_for_write():
                        raise lost
                    self._note("recovered_assignment_response", issue=issue_id)
        self.report["dispatched"] += 1
        role = worker["role"]
        if len(self.pools[role]) > 1:
            self._last_assigned[role] = worker["id"]
        if tip:
            bound = dict(claim, run_id=tip["id"], state="assigned",
                         prior_run_ids=[*claim["prior_run_ids"], *earlier])
            self._set_meta(issue_id, "mtw_native_claim", compact_json(bound))
            reason = self._selection.pop((issue_id, worker["id"]), None)
            if reason:
                self._note("worker_preference", issue=issue_id, role=role, reason=reason)
            self._observe(item, "assigned", claim=bound, reason=reason)
        return True

    def _same_daemon_workers(self, role, daemon_id, ws_root=None, *, item=None):
        result = []
        for w in self._pool_status.get(role, []):
            if item is not None and not self._worker_matches_creator(item, w):
                continue
            if w["reasons"]:
                continue
            if daemon_id and w["daemon_id"] != daemon_id:
                continue
            if ws_root and not same_workspace_path((w["ws_policy"] or {}).get("root"), ws_root):
                continue
            result.append(w)
        return result

    def _workspace_target(self, item):
        """Keep a shared checkout on its registered daemon across runtime replacement."""
        meta = issue_meta(item)
        if "mtw_issue_workspace" not in meta:
            return None, None
        ws = parse_json_str(meta["mtw_issue_workspace"])
        if (not isinstance(ws, dict) or ws.get("scope", self.scope) != self.scope
                or ws.get("issue", item["id"]) != item["id"]):
            raise WorkspaceUnavailable("workspace_identity_mismatch")
        aid, recorded = ws.get("dev_runtime_id"), ws.get("daemon_id")
        runtime = self._runtimes_by_id.get(aid) or {}
        live = runtime.get("daemon_id")
        if recorded and live and recorded != live:
            raise WorkspaceUnavailable("workspace_identity_mismatch")
        daemon = recorded or live
        if (aid or "daemon_id" in ws) and (not isinstance(daemon, str) or not daemon):
            raise WorkspaceUnavailable("workspace_runtime_unknown")
        root = ws.get("root")
        if ws.get("version") == 1 and ws.get("path"):
            path = ws["path"]
            location = PureWindowsPath(path) if PureWindowsPath(path).is_absolute() else PurePosixPath(path)
            if not location.is_absolute() or ".." in location.parts:
                raise WorkspaceUnavailable("workspace_identity_mismatch")
            if root and not same_workspace_path(str(location.parent), root):
                raise WorkspaceUnavailable("workspace_identity_mismatch")
            root = str(location.parent)
        return daemon, root

    def _verify_origin_daemon_id(self, item, labels_set):
        """Prefer the originating Verifybot's daemon for verify-created baseline regressions."""
        if VERIFY_BUG_SOURCE_LABEL not in labels_set or item.get("creator_type") != "agent":
            return None
        creator_id = item.get("creator_id")
        if not creator_id:
            return None
        for w in self._pool_status.get("verify", []):
            if w["id"] == creator_id and w.get("daemon_id"):
                return w["daemon_id"]
        rt_id = self._worker_runtime_id(creator_id)
        if not rt_id:
            agent = getattr(self, "_agents_by_id", {}).get(creator_id)
            rt_id = agent.get("runtime_id") if isinstance(agent, dict) else None
        rt = self._runtimes_by_id.get(rt_id) if rt_id else None
        return rt.get("daemon_id") if rt else None

    def _execution_requirements(self, item):
        if not isinstance(item.get("description"), str):
            self._ensure_description(item)
        return execution_environment.read_requirements(item)

    def _execution_matches(self, item, worker, required=None):
        if worker.get("role") == "issue":
            return True
        required = self._execution_requirements(item) if required is None else required
        return not required or not execution_environment.missing(
            required, execution_registry.resolve(worker, self._control_meta, self.scope))

    def _select_worker(self, role, *, preferred_id=None, daemon_id=None, preferred_daemon_id=None,
                       ws_root=None, predicate=None, trial_item=None, trial_role=None, item=None):
        item = item if item is not None else trial_item
        required = self._execution_requirements(item) if item is not None and role != "issue" else {}
        candidates = self._pool_status.get(role, [])
        # Rotate the full pool before filtering: the previous worker may be busy now.
        last = self._last_assigned.get(role)
        if last:
            start = next((i + 1 for i, w in enumerate(candidates) if w["id"] == last), 0)
            candidates = candidates[start:] + candidates[:start]
        policy = self.config.get("model_trial") if self.runtime_home and trial_item else None
        trial = policy and policy.get("role") == (trial_role or role)
        eligible = []
        for w in candidates:
            if item is not None and not self._worker_matches_creator(item, w):
                continue
            if not self._can_dispatch_worker(w):
                continue
            if daemon_id and w["daemon_id"] != daemon_id:
                continue
            if ws_root and not same_workspace_path((w["ws_policy"] or {}).get("root"), ws_root):
                continue
            if predicate and not predicate(w):
                continue
            if required and not self._execution_matches(item, w, required):
                continue
            eligible.append(w)
        if not eligible:
            return None
        # Stable sorting keeps the rotating order on ties, including within a trial arm.
        def rank(w):
            return (w["id"] != preferred_id,
                    bool(preferred_daemon_id) and w["daemon_id"] != preferred_daemon_id,
                    (w["occupied"] + w["reserved"]) / w["limit"])

        eligible.sort(key=rank)
        if not trial and self.runtime_home and item and len(eligible) > 1:
            tied = [w for w in eligible if rank(w) == rank(eligible[0])]
            labels, meta = issue_labels(item), issue_meta(item)
            prior = worker_routing.prior_retry(meta, role)
            retry_agent = prior["agent"] if prior else None
            complex_work = bool(retry_agent or parse_attempt(labels) or CI_REPAIR_LABEL in labels or len(_paths(item)) >= 8)
            chosen, reason = worker_routing.choose(tied, self._worker_profiles, complex_work=complex_work,
                                                   last=last, retry_agent=retry_agent)
            if (self._observations is not None and len(tied) > 1 and not self.config.get("model_trial")
                    and all(self._worker_profiles.get(w["id"]) for w in tied)):
                group = dispatch_feedback.route_key(role, sorted(labels & STAGE_LABELS),
                                                    "retry" if retry_agent else "complex" if complex_work else "ordinary", tied)
                if dispatch_feedback.rotate(self._tuning_rules(), group, reason):
                    chosen, reason = tied[0], None
                self._route_tags[item["id"], chosen["id"]] = group
            self._selection[item["id"], chosen["id"]] = reason
            return chosen
        if not trial:
            return eligible[0]
        from model_trial import choose
        worker, info = choose(policy, self.scope, trial_item, eligible)
        self._trial_assignments[trial_item["id"]] = info
        self._note("model_trial", issue=trial_item["id"], **info)
        return worker

    def _select_delivery_worker(self, *, preferred_id=None, daemon_id=None, ws_root=None, predicate=None,
                                trial_item=None, trial_role="deliver", item=None):
        """Prefer an isolated 'deliver' pool when configured to avoid sharing stage-1 session history."""
        def eligible(worker):
            # Only a separately scoped Deliver agent may use someone else's Stage 1 receipt.
            if trial_role == "deliver" and preferred_id and worker["id"] != preferred_id:
                if worker["role"] != "deliver" or not matches_scope(self.config, worker["agent"], "deliver"):
                    return False
            return predicate is None or predicate(worker)

        if self._pool_status.get("deliver"):
            w = self._select_worker(
                "deliver", preferred_id=preferred_id, daemon_id=daemon_id, ws_root=ws_root, predicate=eligible,
                trial_item=trial_item, trial_role=trial_role, item=item,
            )
            if w:
                return w
        return self._select_worker(
            "verify", preferred_id=preferred_id, daemon_id=daemon_id, ws_root=ws_root, predicate=eligible,
            trial_item=trial_item, trial_role=trial_role, item=item,
        )

    def _worker_runtime_id(self, agent_id):
        for members in self._pool_status.values():
            for w in members:
                if w["id"] == agent_id:
                    return (w.get("runtime") or {}).get("id") or (w.get("agent") or {}).get("runtime_id")
        for members in (self.config.get("pools") or {}).values():
            for entry in members:
                if entry.get("id") == agent_id and entry.get("runtime_id"):
                    return entry["runtime_id"]
        return None

    def _set_cooldown(self, agent_id, until_ts, until_utc, reason, *, run_id="", issue_id="", runtime_id=""):
        rt_id = runtime_id or self._worker_runtime_id(agent_id) or ""
        key = "mtw_cooldown." + agent_id
        existing = parse_json_str(self._control_meta.get(key))
        if (isinstance(existing, dict) and (not rt_id or existing.get("runtime_id") in (None, "", rt_id))
                and type(existing.get("until")) in (int, float) and existing["until"] >= until_ts):
            return  # A shorter failure backoff must never undo an existing quota/worker hold.
        record = dict(until=until_ts, until_utc=until_utc, reason=reason, run_id=run_id, issue=issue_id)
        if rt_id:
            record["runtime_id"] = rt_id
        payload = compact_json(record)
        self._set_meta(self.control_id, key, payload)
        for members in self._pool_status.values():
            for w in members:
                if w["id"] == agent_id:
                    w["cooldown_until"] = until_ts
        self._note("worker_backoff", agent=agent_id, until=until_ts, issue=issue_id, reason=reason)

    def _escalate_human(self, item, reason, *, ticket=None, consume=False, from_rsi=False):
        if item.get("status") not in OPEN_STATUSES.split(","):
            return
        iid = item["id"]
        labels_set = issue_labels(item)
        meta = issue_meta(item)
        deploy = (reason in ("deploy_workflow_failed", "qa_deploy_wait_exceeded")
                  and is_explore_labels(labels_set) and meta.get("mtw_ticket"))
        observe_merge = (consume and ticket and self._has_inflight_merge_request(meta, ticket)
                         and meta.get("mtw_human_action") in (None, ticket + ":merge")
                         and (reason.startswith("merge_request_outcome_unknown:")
                              or reason == "worker_reported_human:verify"))
        ci_origin = parse_json_str(meta.get("mtw_ci_origin")) if CI_REPAIR_LABEL in labels_set else None
        mark_ci_escalated = isinstance(ci_origin, dict) and not ci_origin.get("escalated")
        # Save the delivery intent before the label hides this issue from dispatch.
        # Never persist a card, comments, credentials or arbitrary worker output.
        if (not re.fullmatch(r"[a-zA-Z0-9_:.-]{1,180}", reason)
                or (reason.startswith("transition_human:") and reason.rsplit(":", 1)[-1] not in
                    {key.split(":")[1] for key in POLICY["transitions"]})):
            reason = "unrecognized_worker_result"
        notice = dict(id=uuid.uuid4().hex, reason=reason, ticket=meta.get("mtw_ticket"),
                      owner=item.get("assignee_id"), consume=bool(consume and ticket),
                      status=item.get("status"), at=int(self.io.now().timestamp()))
        if from_rsi:
            entry = rsi_queue.pending(item)
            if not entry or entry["ticket"] != ticket or entry["reason"] != reason:
                return
            notice["rsi"] = entry["id"]
            notice["id"] = entry["id"]  # Preserve one stable notification key across recovery.
        # Queueing a verified technical stop needs at most three writes. Do not
        # defer it for lack of budget for an unrelated human notification.
        if (not from_rsi and ticket == notice["ticket"] and not self.dry_run and self.writes + 3 <= self.write_limit
                and rsi_queue.enqueue(self, item, notice)):
            return
        write_consumed = bool(consume and ticket and meta.get("mtw_consumed") != ticket)
        # Reserve the comment and acknowledgement for every new human label.
        required = (2 + 3 * int(NEED_HUMAN_LABEL not in labels_set) + int(write_consumed)
                    + int(item["status"] != "blocked")
                    + int(bool(deploy)) + int(bool(observe_merge)) + int(mark_ci_escalated))
        if not self.dry_run and self.writes + required > self.write_limit:
            raise WriteBudgetExhausted("Insufficient write budget for human handoff")
        if NEED_HUMAN_LABEL not in labels_set:
            notice["explain"] = True
        if deploy:
            self._set_meta(iid, "mtw_auto_deploy_ticket", deploy)
        if observe_merge:
            self._set_meta(iid, "mtw_auto_merge_ticket", ticket)
        if mark_ci_escalated:
            self._set_meta(iid, "mtw_ci_origin", compact_json(dict(ci_origin, escalated=True)))
        self._set_meta(iid, NOTICE_KEY, compact_json(notice))
        self._note("escalate_human", issue=item.get("identifier", iid), reason=reason)
        if NEED_HUMAN_LABEL not in labels_set:
            self._add_label(iid, NEED_HUMAN_LABEL)
        if write_consumed:
            self._set_meta(iid, "mtw_consumed", ticket)
        if item["status"] != "blocked":
            self._set_status(iid, "blocked")
        human = self._human_assignee(item)
        if not human:
            self._block(iid, "creator_owner_unknown")
            self._explain_intervention(iid, notice)
            return
        expected = {NOTICE_KEY: compact_json(notice), "mtw_native_claim": meta.get("mtw_native_claim")}
        if notice["consume"]:
            expected["mtw_consumed"] = ticket
        if not self._transition_current(item, notice["owner"], "blocked", notice["ticket"], expected,
                                        add=[NEED_HUMAN_LABEL]):
            return
        self._assign(iid, human, no_start=True)
        if not self.dry_run:
            assigned = self._get_issue(iid)
            if (assigned.get("status") != "blocked" or assigned.get("assignee_id") != human
                    or NEED_HUMAN_LABEL not in issue_labels(assigned)
                    or issue_meta(assigned).get(NOTICE_KEY) != compact_json(notice)
                    or (consume and ticket and issue_meta(assigned).get("mtw_consumed") != ticket)):
                self._blocked_handoff(item, "handoff_incomplete")
                return
        self._block(iid, reason)
        self.report["handoffs"] += 1
        self._observe(item, "human", reason=reason)
        self._send_intervention(item, notice)

    def _pending_notice(self, item):
        meta = issue_meta(item)
        if (NEED_HUMAN_LABEL not in issue_labels(item) or meta.get("mtw_native_scope") != self.scope
                or NOTICE_KEY not in meta or CONTROL_LABEL in issue_labels(item)
                or item.get("status") not in OPEN_STATUSES.split(",")):
            return None
        notice = parse_json_str(meta[NOTICE_KEY])
        if (not isinstance(notice, dict) or "ticket" not in notice or notice.get("ticket") != meta.get("mtw_ticket")
                or (notice["ticket"] is not None and not isinstance(notice["ticket"], str))
                or not isinstance(notice.get("id"), str) or not re.fullmatch("[0-9a-f]{32}", notice["id"])
                or not isinstance(notice.get("reason"), str)
                or not re.fullmatch(r"[a-zA-Z0-9_:.-]{1,180}", notice["reason"])):
            return None
        return notice

    def _reconcile_creator_intervention(self, item):
        """Move legacy lead handoffs to the requester without taking another human's work."""
        labels_set, meta = issue_labels(item), issue_meta(item)
        if (not {CREATOR_ROUTE_LABEL, NEED_HUMAN_LABEL} <= labels_set
                or CONTROL_LABEL in labels_set or labels_set & self.excluded_labels
                or meta.get("mtw_native_scope") != self.scope or item.get("project_id") != self.project
                or item.get("status") not in OPEN_STATUSES.split(",")
                or item.get("assignee_id") != self.tech_lead or item.get("assignee_type") != "member"
                or (meta.get("mtw_ticket") and meta.get("mtw_consumed") != meta["mtw_ticket"])):
            return item
        human = self._human_assignee(item)
        if (not human or human == self.tech_lead or item.get("blocked_count")
                or self._maintenance or self._check_control_safe_for_write()
                or self._issue_runs(item["id"], active=True)):
            return item
        fresh = self._get_issue(item["id"])
        if (self._human_assignee(fresh) != human
                or not self._handoff_current(item, item["status"], self.tech_lead)):
            return item
        self._assign(item["id"], human, no_start=True)
        fresh = self._get_issue(item["id"])
        if fresh.get("assignee_id") == human:
            self._note("intervention_recovered", issue=item["id"])
        return fresh

    def _retry_interventions(self, items):
        # Dev also checks QA notices so a broken channel needn't wait half an hour.
        if self.dry_run:
            return
        for item in items:
            if rsi_queue.PENDING in issue_meta(item):
                continue  # Only the signed RSI decision can finish a partial promotion.
            if self.mode in ("qa", "qa_handoff") and not is_explore_labels(issue_labels(item)):
                continue
            try:
                item = self._reconcile_creator_intervention(item)
                meta = issue_meta(item)
                notice = self._pending_notice(item)
                if not notice:
                    continue
                fresh = self._get_issue(item["id"])
                current = issue_meta(fresh)
                if (fresh.get("id") == item["id"] and fresh.get("project_id") == self.project
                        and fresh.get("status") in OPEN_STATUSES.split(",")
                        and NEED_HUMAN_LABEL in issue_labels(fresh) and current.get("mtw_native_scope") == self.scope
                        and current.get("mtw_ticket") == notice["ticket"] and current.get(NOTICE_KEY) == meta[NOTICE_KEY]):
                    human = self._human_assignee(fresh)
                    if not human:
                        self._block(fresh["id"], "creator_owner_unknown")
                        self._explain_intervention(fresh["id"], notice)
                        continue
                    if notice.get("consume") and fresh.get("assignee_id") == human and current.get("mtw_consumed") != notice["ticket"]:
                        self._blocked_handoff(fresh, "handoff_incomplete")
                        continue
                    if "owner" in notice and (fresh.get("assignee_id") != human
                                              or fresh.get("status") != "blocked"):
                        if not self._resume_intervention(fresh, notice):
                            self._blocked_handoff(fresh, "handoff_incomplete")
                            continue
                    self._send_intervention(fresh, notice)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                self._notify_system_block(item["id"], "handoff_incomplete", issue=item)
                self._note("notice_retry_pending", issue=item["id"])

    def _resume_intervention(self, item, notice, *, previous_worker=None):
        iid, ticket = item["id"], notice["ticket"]
        owner = notice["owner"]
        human = self._human_assignee(item)
        current_owner = item.get("assignee_id")
        if (not human or current_owner not in (owner, human)
                or item.get("status") not in (notice.get("status"), "blocked")
                or item.get("status") not in OPEN_STATUSES.split(",")
                or item.get("blocked_count") or self._issue_runs(iid, active=True)
                or self._check_control_safe_for_write() or self._maintenance):
            return False
        meta = issue_meta(item)
        if notice.get("consume"):
            claim = parse_json_str(meta.get("mtw_native_claim"))
            worker = previous_worker or owner
            if (not ticket or not isinstance(claim, dict) or claim.get("ticket") != ticket
                    or not worker or claim.get("agent") != worker or not claim.get("run_id")
                    or not any(r.get("id") == claim["run_id"] and r.get("agent_id") == worker
                               and r.get("status") in RUN_TERMINAL for r in self._issue_runs(iid))):
                return False
            if meta.get("mtw_consumed") != ticket:
                self._set_meta(iid, "mtw_consumed", ticket)
                item = dict(item, metadata=dict(meta, mtw_consumed=ticket))
        elif owner and current_owner != human:
            return False
        if not self._handoff_current(item, item["status"], current_owner):
            return False
        if item["status"] != "blocked":
            self._set_status(iid, "blocked")
            item = dict(item, status="blocked")
        if not self._transition_current(item, current_owner, "blocked", ticket, None) or self._maintenance:
            return False
        if current_owner != human:
            self._assign(iid, human, no_start=True)
        fresh = self._get_issue(iid)
        confirmed = fresh.get("status") == "blocked" and fresh.get("assignee_id") == human
        if confirmed:
            self._note("intervention_recovered", issue=iid)
            self._observe(fresh, "human", reason=notice["reason"])
        return confirmed

    def _explain_intervention(self, iid, notice):
        """Only new labels opt in. A lost response reuses the persisted comment key."""
        if self.dry_run or self.mode == "audit" or notice.get("explain") is not True:
            return notice

        def current():
            with multica_api.uncached_reads():
                fresh = self._get_issue(iid)
            human = self._human_assignee(fresh)
            if (fresh.get("id") == iid and fresh.get("project_id") == self.project
                    and fresh.get("status") == "blocked" and self._pending_notice(fresh) == notice
                    and fresh.get("assignee_id") == (human or notice.get("owner"))
                    and (not notice.get("consume") or issue_meta(fresh).get("mtw_consumed") == notice["ticket"])):
                return fresh

        try:
            fresh = current()
            if not fresh or self.writes + 2 > self.write_limit:
                return None
            meta, ticket = issue_meta(fresh), notice["ticket"]
            body = human_guidance.render(meta, ticket, notice["reason"],
                                         merge_pending=self._has_inflight_merge_request(meta, ticket))
            if not self._human_assignee(fresh):
                body += "\n\n请调度管理员先核实原提单人的成员身份，确认人工接手人。"
            self._consume_write()
            human_guidance.post(self.io.cli, iid, notice["id"], body)
            if not current():
                return None
            sent = dict(notice)
            del sent["explain"]
            self._set_meta(iid, NOTICE_KEY, compact_json(sent))
            return sent
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self._note("notice_retry_pending", issue=iid, status="comment_pending")
            # The group channel has its own freshness check and deduplication key.
            return notice

    def _send_intervention(self, item, notice):
        # An issue always needs an explanation, even when the group route is suppressed.
        notice = self._explain_intervention(item["id"], notice)
        if not notice:
            return
        iid, reason, ticket = item["id"], notice["reason"], notice["ticket"]
        labels_set, meta = issue_labels(item), issue_meta(item)
        qa_handoff = reason == "qa_reported_human" and is_explore_labels(labels_set)
        merge_pending = self._has_inflight_merge_request(meta, ticket)
        action = intervention_action(reason, meta, ticket, qa_handoff=qa_handoff, merge_pending=merge_pending)
        if not action:
            self._inactive_notices.add(iid)
            self._note("notice_suppressed", issue=iid, reason=reason)
            self._ack_intervention(iid, notice)
            return
        route, hint = action
        claim = parse_json_str(meta.get("mtw_native_claim"))
        prev_assignee = item.get("assignee_id")

        # Determine relevant people to @mention in Feishu
        agent_id = (
            self._ticket_agent_id(ticket)
            or (claim.get("agent") if isinstance(claim, dict) else None)
            or (prev_assignee if self._is_agent_id(prev_assignee) else None)
        )
        targets = []
        if prev_assignee and item.get("assignee_type") == "member":
            targets.append(prev_assignee)
        if self.tech_lead:
            targets.append(self.tech_lead)
        if agent_id:
            worker_owner = self._agent_owner_id(agent_id)
            if worker_owner:
                targets.append(worker_owner)
        creator = item.get("creator_id")
        if creator and item.get("creator_type") == "member":
            targets.append(creator)
        if CREATOR_ROUTE_LABEL in labels_set:
            human = self._human_assignee(item)
            if human:
                targets.insert(0, human)

        pr_number = None
        pr_url = None
        commit_sha = None
        pub = meta.get("mtw_published", "")
        if isinstance(pub, str) and ":" in pub:
            pub_parts = pub.split(":")
            if len(pub_parts) >= 2 and pub_parts[1].isdigit():
                pr_number = int(pub_parts[1])
                pr_url = f"https://github.com/{self.repo}/pull/{pr_number}"
            if len(pub_parts) >= 3 and valid_sha(pub_parts[2]):
                commit_sha = pub_parts[2]
        if pr_number is None and isinstance(meta.get("mtw_pr"), str) and meta["mtw_pr"].isdigit():
            pr_number = int(meta["mtw_pr"])
            pr_url = f"https://github.com/{self.repo}/pull/{pr_number}"
        if pr_number is None:
            request = parse_pr_request(self._ensure_description(item, ignore_errors=True)) if PR_MERGE_LABEL in labels_set else None
            pr_req = parse_json_str(meta.get("mtw_pr_request"))
            if request or (isinstance(pr_req, dict) and isinstance(pr_req.get("pr"), int)):
                pr_number = int(request["number"]) if request else pr_req["pr"]
                pr_url = f"https://github.com/{self.repo}/pull/{pr_number}"

        details = ["已暂停本单自动派发。请在原单记录处理结论和恢复条件。"]
        if isinstance(claim, dict) and claim.get("ticket") == ticket and claim.get("run_id"):
            details.append(f"请核对 Run `{claim['run_id']}` 的结果和原单交接记录。")
        if merge_pending:
            details.append("确认已合并后巡检会自动复验。")
        elif qa_handoff:
            details.append(qa_paths.QA_RESUME)
        else:
            details.append("请管理员核对原单处理记录后执行受控解阻。勿重跑旧票或重复发布。")
        if not self.dry_run:
            # The issue may have completed or changed tickets while building the card.
            with multica_api.uncached_reads():
                fresh = self._get_issue(iid)
            fresh_meta = issue_meta(fresh)
            fresh_action = intervention_action(
                reason, fresh_meta, ticket,
                qa_handoff=reason == "qa_reported_human" and is_explore_labels(issue_labels(fresh)),
                merge_pending=self._has_inflight_merge_request(fresh_meta, ticket),
            )
            if (fresh.get("id") != iid or fresh.get("project_id") != self.project
                    or self._pending_notice(fresh) != notice or fresh_action != action
                    or notice.get("consume") and fresh_meta.get("mtw_consumed") != ticket):
                self._inactive_notices.add(iid)
                self._note("notice_suppressed", issue=iid, reason="intervention_changed")
                return
        response = self._notify(
            event_type="need_human", route=route,
            reason=reason,
            target_user_ids=targets,
            fallback_user_ids=[self.tech_lead],
            dedupe_key=f"need_human:{self.scope}:{iid}:{notice['id']}",
            issue=item,
            pr_number=pr_number,
            pr_url=pr_url,
            commit_sha=commit_sha,
            agent_name=self._agent_name(agent_id) if agent_id else None,
            action_hint=hint,
            details=details,
        )
        status = response.get("status") if isinstance(response, dict) else None
        if status in ("disabled", "event_disabled", "unconfigured", "suppressed"):
            self._inactive_notices.add(iid)
        if status in ("sent", "skipped_dedupe", "suppressed"):
            self._ack_intervention(iid, notice)
        elif not self.dry_run:
            self._note("notice_retry_pending", issue=iid, status=status or "unconfigured")

    def _ack_intervention(self, iid, notice):
        """Retire the outbox entry without losing evidence needed for automatic recovery."""
        if self.dry_run or notice.get("explain") is True:
            return
        # RSI reads these causes even when no group message was warranted.
        preserve = bool(notice.get("rsi")) or notice["reason"].partition(":")[0] in {
            "infrastructure_retry_exhausted", "qa_exhausted_wait_guard", "qa_exhausted_wait_fixture",
            "worker_reported_human", "qa_reported_human",
        }
        if self.writes + 1 + int(preserve) > self.write_limit:
            return  # Keep the intact entry for the next pass.
        encoded = compact_json(notice)
        try:
            current = issue_meta(self._get_issue(iid))
            if current.get(NOTICE_KEY) != encoded:
                return
            if preserve and current.get(HUMAN_RECOVERY_KEY) != encoded:
                self._set_meta(iid, HUMAN_RECOVERY_KEY, encoded)
                fresh = issue_meta(self._get_issue(iid))
                if fresh.get(HUMAN_RECOVERY_KEY) != encoded or fresh.get(NOTICE_KEY) != encoded:
                    return
            self._delete_meta(iid, NOTICE_KEY)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            self._note("notice_retry_pending", issue=iid, status="ack_pending")

    def _is_metadata_capacity_error(self, exc):
        return isinstance(exc, IssueMetadataCapacityError) or "metadata exceeds the 8kb size limit" in str(exc).lower()

    @staticmethod
    def _candidate_files_stale(meta):
        raw = meta.get("mtw_candidate_files")
        if not raw:
            return False
        payload = parse_json_str(raw)
        return not (
            isinstance(payload, dict)
            and payload.get("candidate")
            and payload["candidate"] == meta.get("mtw_candidate")
        )

    def _reclaimable_meta_keys(self, meta, cur_labels, *, next_status=None, add_labels=(),
                               extra_meta=None, clear_meta=(), emergency=False):
        """Keys safe to delete before writing a handoff marker, claim or merge record."""
        keep = set((extra_meta or {}).keys())
        keys = []
        for k in ("mtw_observation_wait", "mtw_native_preflight", "mtw_human_action", "mtw_native_superseded"):
            if k in meta and k not in keep:
                keys.append(k)
        consumed_same = bool(meta.get("mtw_ticket") and meta.get("mtw_ticket") == meta.get("mtw_consumed"))
        if emergency or consumed_same or next_status == "done":
            for k in ("mtw_submit_comment", "mtw_qa_reads", "mtw_qa_retry_reason"):
                if k in meta and k not in keep:
                    keys.append(k)
        if (extra_meta or {}).get("mtw_native_retries") == "0":
            for k in ("mtw_native_retry_run", "mtw_native_retry_until"):
                if k in meta and k not in keep:
                    keys.append(k)
        if ("mtw_candidate_files" in meta and "mtw_candidate_files" not in keep and (
                emergency
                or "mtw_candidate_files" in clear_meta
                or next_status == "done"
                or "mtw:verify:stage-2" in add_labels
                or self._candidate_files_stale(meta))):
            keys.append("mtw_candidate_files")
        past_deliver = (
            "mtw:verify:deliver" not in cur_labels
            and (
                next_status == "done"
                or (bool(cur_labels & {"mtw:verify:ci", "mtw:verify:stage-2"}) and bool(meta.get("mtw_published")))
            )
        )
        if past_deliver:
            for k in ("mtw_review_input", "mtw_delivery", "mtw_tested", "mtw_reviewed"):
                if k in meta and k not in keep:
                    keys.append(k)
        # Legacy QA handoffs copied the entire batch into mtw_next. Only retire
        # that exact duplicate on closure, never the requests, claim or receipt.
        if next_status == "done" and "mtw_next" not in keep and meta.get("mtw_next"):
            raw = meta.get("mtw_intake_requests")
            reqs = parse_intake_requests(raw)
            if (reqs and (parse_ticket(reqs.get("ticket")) or {}).get("role") == "qa"
                    and meta["mtw_next"] == f"{reqs['ticket']}|{INTAKE_STAGE}|{raw}"):
                keys.append("mtw_next")
        if INTAKE_STAGE not in cur_labels and INTAKE_STAGE not in add_labels:
            unconsumed_active = bool(meta.get("mtw_ticket") and meta.get("mtw_ticket") != meta.get("mtw_consumed"))
            if not unconsumed_active:
                for k in ("mtw_intake_requests", "mtw_intake_receipt", "mtw_intake_after"):
                    if k in meta and k not in keep:
                        keys.append(k)
        return list(dict.fromkeys(keys))

    def _set_issue_meta_resilient(self, item, key, value, *, cur_labels=None, next_status=None,
                                  add_labels=(), extra_meta=None, clear_meta=(), prepared=None):
        """Write an issue metadata key, reclaiming stale/advisory keys once on 8 KB limit."""
        iid = item["id"]
        meta = issue_meta(item)
        labels = cur_labels if cur_labels is not None else issue_labels(item)
        try:
            return self._set_meta(iid, key, value)
        except RuntimeError as exc:
            if not self._is_metadata_capacity_error(exc):
                raise
            # Only reclamation needs a full snapshot of the intermediate writes.
            # A changed ticket or marker must never authorize clearing anything.
            if prepared is not None:
                with multica_api.uncached_reads():
                    fresh = self._get_issue(iid)
                current = issue_meta(fresh)
                if (fresh.get("id") != iid or fresh.get("project_id") != self.project
                        or fresh.get("assignee_id") != item.get("assignee_id")
                        or fresh.get("status") != item.get("status") or fresh.get("blocked_count")
                        or issue_labels(fresh) & (self.excluded_labels | {NEED_HUMAN_LABEL})
                        or current.get("mtw_native_handoff") != prepared
                        or any(current.get(k) != meta.get(k) for k in (
                            "mtw_native_scope", "mtw_ticket", "mtw_native_claim", "mtw_result"))):
                    raise
                item, meta, labels = fresh, current, issue_labels(fresh)
            packed = self._compress_rework_checklist(item)
            if packed is None:
                raise exc
            if packed:
                item = packed
                meta, labels = issue_meta(item), issue_labels(item)
                try:
                    return self._set_meta(iid, key, value)
                except RuntimeError as retry_exc:
                    if not self._is_metadata_capacity_error(retry_exc):
                        raise
                    exc = retry_exc
            archived = False
            if key != HUMAN_RECOVERY_KEY and HUMAN_RECOVERY_KEY not in (extra_meta or {}):
                archived = self._archive_stale_human_recovery(item)
                if archived is None:
                    raise exc  # A changed issue must not enter any other reclamation path.
                if archived:
                    meta = dict(meta)
                    meta.pop(HUMAN_RECOVERY_KEY, None)
            reclaim = [
                k for k in self._reclaimable_meta_keys(
                    meta, labels, next_status=next_status, add_labels=add_labels,
                    extra_meta=extra_meta, clear_meta=clear_meta, emergency=True,
                )
                if k != key and k in meta
            ]
            if (archived or reclaim) and (self.dry_run or self.writes + len(reclaim) + 1 <= self.write_limit):
                for k in reclaim:
                    self._delete_meta(iid, k)
                    meta.pop(k, None)
                try:
                    return self._set_meta(iid, key, value)
                except RuntimeError as retry_exc:
                    if not self._is_metadata_capacity_error(retry_exc):
                        raise
                    exc = retry_exc
            if isinstance(exc, IssueMetadataCapacityError):
                raise exc
            raise IssueMetadataCapacityError(iid, key) from exc

    def _compress_rework_checklist(self, item):
        """Free transient handoff space without deleting any current acceptance evidence."""
        import work_handoff
        if self.dry_run or not self.runtime_home or self.writes + 2 > self.write_limit:
            return False
        meta = dict(issue_meta(item))
        item = dict(item, metadata=meta)
        raw = meta.get(work_handoff.CHECKLIST)
        claim = parse_json_str(meta.get("mtw_native_claim"))
        if (not isinstance(raw, str) or not isinstance(claim, dict) or claim.get("state") != "assigned"
                or claim.get("ticket") != meta.get("mtw_ticket") or not claim.get("run_id")
                or item.get("assignee_id") != claim.get("agent") or item.get("blocked_count")
                or item.get("project_id") != self.project or meta.get("mtw_native_scope") != self.scope
                or item.get("status") not in ("in_progress", "in_review")
                or NEED_HUMAN_LABEL in issue_labels(item)
                or any(k in meta for k in (NOTICE_KEY, "mtw_rsi_pending", "mtw_human_action"))):
            return False
        try:
            ledger = work_handoff.checklist(item)
            packed = work_handoff.pack_checklist(raw)
        except ValueError:
            return False
        if packed == raw:
            return False
        if (self._issue_runs(item["id"], active=True) or self._check_control_safe_for_write()
                or not self._handoff_current(item, item["status"], item.get("assignee_id"))):
            return None
        fresh = self._set_meta(item["id"], work_handoff.CHECKLIST, packed)
        if work_handoff.checklist(fresh) != ledger:
            raise IssueReadError("Rework checklist read-back mismatch")
        self._note("compressed_rework_checklist", issue=item["id"],
                   before_bytes=len(raw.encode("utf-8")), after_bytes=len(packed.encode("utf-8")))
        return fresh

    def _archive_stale_human_recovery(self, item):
        """Archive an old recovery record; None means the write context changed."""
        if self.dry_run or not self.runtime_home or self.writes + 2 > self.write_limit:
            return False
        meta = dict(issue_meta(item))
        item = dict(item, metadata=meta)
        notice = parse_json_str(meta.get(HUMAN_RECOVERY_KEY))
        current = parse_ticket(meta.get("mtw_ticket"))
        previous = parse_ticket(notice.get("ticket")) if isinstance(notice, dict) else None
        claim = parse_json_str(meta.get("mtw_native_claim"))
        if (not current or not previous or previous["since"] >= current["since"]
                or notice.get("consume") is not True or not isinstance(claim, dict)
                or claim.get("ticket") != current["raw"] or claim.get("state") != "assigned"
                or claim.get("agent") != current["agent"] or claim.get("role") != current["role"]
                or not claim.get("run_id")
                or item.get("assignee_id") != claim.get("agent")
                or item.get("status") not in ("in_progress", "in_review") or item.get("blocked_count")
                or item.get("project_id") != self.project or meta.get("mtw_native_scope") != self.scope
                or NEED_HUMAN_LABEL in issue_labels(item)
                or any(k in meta for k in (NOTICE_KEY, "mtw_rsi_pending", "mtw_human_action"))):
            return False
        if self._issue_runs(item["id"], active=True) or self._check_control_safe_for_write():
            return False
        record = dict(scope=self.scope, issue=item["id"], ticket=current["raw"],
                      key=HUMAN_RECOVERY_KEY, value=meta[HUMAN_RECOVERY_KEY])
        name = self._save_metadata_archive(record)
        if not name:
            return False
        # An archive is evidence, never authority to clear a changed or active issue.
        if (not self._handoff_current(item, item["status"], item.get("assignee_id"))
                or self._issue_runs(item["id"], active=True) or self._check_control_safe_for_write()):
            return None
        self._delete_meta(item["id"], HUMAN_RECOVERY_KEY)
        self._note("archived_stale_recovery", issue=item["id"], archive=name)
        return True

    def _save_metadata_archive(self, record):
        try:
            from resources import save
            folder = Path(self.runtime_home) / "metadata-archive"
            folder.mkdir(exist_ok=True)
            if folder.resolve() != folder:
                return None
            name = hashlib.sha256(compact_json(record).encode("utf-8")).hexdigest()
            path = folder / (name + ".json")
            save(path, record)
            if json.loads(path.read_text(encoding="utf-8")) == record:
                return name
        except (OSError, ValueError):
            self._note("metadata_archive_unavailable", issue=record["issue"])
        return None

    def _archive_delivery_copies(self, item, plan, retire, pre_clear, extra_meta, *, next_key=None):
        """Free space for a validated delivery handoff while retaining tested and published."""
        from metadata_budget import LIMIT, encoded_size
        from native_contract import parse_published

        meta = issue_meta(item)
        iid, ticket, owner = item["id"], plan["ticket"], item.get("assignee_id")
        published = parse_published(meta.get("mtw_published"), allow_skip_review=True)
        claim = parse_json_str(meta.get("mtw_native_claim"))
        expected_next = f"{ticket}|mtw:verify:ci|{_evidence_digest(published['raw'])}" if published else None
        written_next = next_key if next_key is not None else plan["next_key"]
        if (self.dry_run or not self.runtime_home or not published or not isinstance(claim, dict)
                or published["deliver_ticket"] != ticket or meta.get("mtw_ticket") != ticket
                or meta.get("mtw_pr") != str(published["pr"])
                or published["tested"]["candidate"]["raw"] != meta.get("mtw_candidate")
                or published["tested_raw"] != meta.get("mtw_tested")
                or not owner or claim.get("agent") != owner or claim.get("ticket") != ticket
                or claim.get("role") != "verify" or claim.get("stage") != "mtw:verify:deliver"
                or claim.get("state") != "assigned" or not claim.get("run_id")
                or claim.get("input") != published["tested_raw"]
                or written_next != expected_next
                or plan["next_key"] != _handoff_index(meta, ticket, owner, expected_next)
                or item.get("status") != "in_review" or item.get("blocked_count")
                or item.get("project_id") != self.project or meta.get("mtw_native_scope") != self.scope
                or issue_labels(item) & (self.excluded_labels | {NEED_HUMAN_LABEL})
                or any(k in meta for k in (NOTICE_KEY, "mtw_rsi_pending", "mtw_human_action"))):
            return ()
        review_chain = published["tested"]["review_chain"]
        verify_ticket = published["tested"]["verify_ticket"]
        copies = dict(mtw_review_input=review_chain, mtw_reviewed=review_chain,
                      mtw_delivery=f"{ticket}:{verify_ticket}:{published['commit']}")
        if any(k in meta and meta[k] != v for k, v in copies.items()):
            return ()
        copies = {k: v for k, v in copies.items() if k in retire and k not in extra_meta}
        if not copies:
            return ()

        def peak(removed):
            projected = {k: v for k, v in meta.items() if k not in pre_clear and k not in removed}
            marker = dict(plan, retire={k: v for k, v in retire.items() if k not in removed})
            projected["mtw_native_handoff"] = compact_json(marker)
            prepared = encoded_size(projected)
            projected.update(extra_meta)
            with_extra = encoded_size(projected)
            projected["mtw_next"] = written_next
            with_next = encoded_size(projected)
            projected["mtw_consumed"] = ticket
            return max(prepared, with_extra, with_next, encoded_size(projected))

        try:
            if peak(()) <= LIMIT or peak(copies) > LIMIT:
                return ()
        except (ValueError, TypeError, UnicodeError):
            return ()
        if self._issue_runs(iid, active=True) or self._check_control_safe_for_write():
            return None
        record = dict(scope=self.scope, issue=iid, ticket=ticket, values=copies)
        name = self._save_metadata_archive(record)
        if not name:
            return ()
        # Recheck the exact snapshot before each deletion, including after a partial reclaim.
        for k in copies:
            if (not self._handoff_current(item, "in_review", owner)
                    or self._issue_runs(iid, active=True) or self._check_control_safe_for_write()):
                return None
            fresh = self._delete_meta(iid, k)
            expected = dict(issue_meta(item))
            del expected[k]
            item = dict(item, metadata=expected)
            if issue_meta(fresh) != expected:
                self._block(iid, "handoff_state_changed")
                return None
        self._note("archived_delivery_copies", issue=iid, archive=name)
        return tuple(copies)

    def _merge_poll_proof(self, item, ticket, seen):
        """Bind an interrupted close to the original unassigned poll, even after its stage label is gone."""
        labels, meta = issue_labels(item), issue_meta(item)
        request = parse_pr_request(self._ensure_description(item)) if PR_MERGE_LABEL in labels else None
        stage = PR_MERGE_STAGE if PR_MERGE_LABEL in labels else "mtw:verify:ci"
        actors = [item.get(k) for k in ("id", "project_id", "creator_id", "creator_type", "requester_id")]
        fields = [meta.get(k) for k in (
            "mtw_native_scope", "mtw_native_claim", "mtw_result", "mtw_merged", "mtw_pr", "mtw_remote",
            "mtw_published", "mtw_candidate", "mtw_issue_workspace", "mtw_merge_request",
        )]
        return _evidence_digest(compact_json([ticket, seen, actors, sorted(labels - {stage}), request, fields]))

    def _begin_metadata_forecast(self, item):
        if not self.dry_run:
            return
        from metadata_budget import MetadataBudget
        forecasts = getattr(self, "_metadata_forecasts", None)
        if forecasts is None:
            self._metadata_forecasts = forecasts = {}
        iid = item["id"]
        if iid in forecasts:
            return
        try:
            forecasts[iid] = MetadataBudget(issue_meta(item))
        except (ValueError, TypeError, UnicodeError):
            forecasts[iid] = None
        self.report.setdefault("metadata_forecast", {})[iid] = (
            forecasts[iid].summary() if forecasts[iid] else
            dict(estimate_only=True, status="unavailable", reason="unsupported_metadata"))

    def _forecast_metadata_write(self, iid, operation, key, value=None):
        budget = getattr(self, "_metadata_forecasts", {}).get(iid)
        if budget is None:
            return
        budget.update(operation, key, value)
        self.report["metadata_forecast"][iid] = budget.summary()

    def _complete_handoff(self, item, *, ticket, next_status, add_labels=(), remove_labels=(),
                          next_key=None, unassign=False, extra_meta=None, clear_meta=(), merge_poll=False):
        iid = item["id"]
        self._begin_metadata_forecast(item)
        meta = dict(issue_meta(item))
        cur_labels = issue_labels(item)
        prior_poll = parse_json_str(meta.get("mtw_native_handoff")) if merge_poll else None
        if not isinstance(prior_poll, dict) or prior_poll.get("ticket") != ticket or not prior_poll.get("poll"):
            prior_poll = {}
        retry_close = prior_poll.get("phase") == "completion_submitted" or prior_poll.get("retry_close")
        # CI and tree verification can be slow. A later reopen or handoff overrides
        # the earlier timeline even when the current status string matches again.
        if retry_close and not self._unchanged_status_history(item, prior_poll):
            return self._blocked_handoff(item, "completion_unknown")
        post_deliver = ("mtw:verify:ci" in add_labels and
                        ("mtw:verify:deliver" in cur_labels or meta.get("mtw_result") == f"{ticket}:published"))
        published = meta.get("mtw_published")
        if post_deliver and published and next_key == f"{ticket}|mtw:verify:ci|{published}":
            next_key = f"{ticket}|mtw:verify:ci|{_evidence_digest(published)}"
        pre_clear = self._reclaimable_meta_keys(
            meta, cur_labels, next_status=next_status, add_labels=add_labels,
            extra_meta=extra_meta, clear_meta=clear_meta, emergency=False,
        )
        if post_deliver:
            pre_clear = [k for k in pre_clear if k not in _DELIVERY_EVIDENCE_KEYS]
        pre_clear_set = set(pre_clear)
        clear_keys = [
            k for k in dict.fromkeys([
                *clear_meta,
                "mtw_observation_wait",
                *(("mtw_candidate_files",) if next_status == "done" or "mtw:verify:stage-2" in add_labels else ()),
                *(_DELIVERY_EVIDENCE_KEYS if post_deliver else ()),
            ])
            if k not in pre_clear_set
        ]
        actual_add = [n for n in add_labels if n not in cur_labels]
        actual_remove = [n for n in remove_labels if n in cur_labels and n not in add_labels]
        retry_run = (extra_meta or {}).get("mtw_native_retry_run")
        retry_count = (extra_meta or {}).get("mtw_native_retries")
        already_consumed = meta.get("mtw_consumed") == ticket
        if self.runtime_home and extra_meta:
            extra_meta = {key: value for key, value in extra_meta.items() if meta.get(key) != value}
        if not self.dry_run:
            # Pre-marker reclaim, prepared marker, consumption and cleanup plus conditional writes.
            required = (
                2 + int(not already_consumed) + len(pre_clear) + len(actual_add) + len(actual_remove) + len(extra_meta or {})
                + sum(k in meta for k in clear_keys) + int(next_key is not None)
                + int(next_status == "done") + int(item.get("status") != next_status)
                + int(bool(unassign and item.get("assignee_id")))
            )
            if self.writes + required > self.write_limit:
                raise WriteBudgetExhausted("Insufficient write budget for a complete handoff")
        handoff_doc = dict(
            ticket=ticket,
            owner=item.get("assignee_id"),
            original_status=item.get("status"),
            next_status=next_status,
            # Preserve the intended attempt label even if a previous pass already added it.
            add_labels=list(add_labels),
            remove_labels=actual_remove,
            # The complete index is written before consumption and verified on recovery.
            next_key=_handoff_index(meta, ticket, item.get("assignee_id"), next_key),
            result=meta.get("mtw_result"),
            already_consumed=already_consumed,
            phase="prepared",
        )
        if merge_poll and next_status == "done" and not handoff_doc["owner"] and ticket:
            seen = prior_poll.get("seen", item.get("updated_at"))
            if retry_close:
                handoff_doc["retry_close"] = True
            if not already_consumed and meta.get("mtw_consumed"):
                handoff_doc["prior_consumed"] = meta["mtw_consumed"]
            handoff_doc.update(poll=self._merge_poll_proof(item, ticket, seen), seen=seen)
        if retry_run:
            # The count and Run ID below are separate metadata writes.
            handoff_doc.update(retry_run=retry_run, retry_count=retry_count)
        retire = {k: _evidence_digest(meta[k]) for k in _retire_fields(handoff_doc) if k in clear_keys and k in meta}
        if post_deliver and retire:
            archived = self._archive_delivery_copies(item, handoff_doc, retire, pre_clear_set, extra_meta or {}, next_key=next_key)
            if archived is None:
                return
            for k in archived:
                meta.pop(k)
                retire.pop(k)
        for k in pre_clear:
            self._delete_meta(iid, k)
            meta.pop(k, None)
        if retire:
            handoff_doc["retire"] = retire
            if technical_handoff.WAIT in (extra_meta or {}):
                handoff_doc["dependencies"] = _evidence_digest(extra_meta[technical_handoff.WAIT])
        if already_consumed:
            pending_clear = [k for k in clear_keys if k in meta]
            if pending_clear:
                handoff_doc["clear_meta"] = pending_clear
        item_view = dict(item, metadata=meta)
        prepared = compact_json(handoff_doc)
        self._set_issue_meta_resilient(
            item_view,
            "mtw_native_handoff",
            prepared,
            cur_labels=cur_labels,
            next_status=next_status,
            add_labels=add_labels,
            extra_meta={**(extra_meta or {}), **retire},
            clear_meta=clear_meta,
        )
        for k, v in (extra_meta or {}).items():
            self._set_meta(iid, k, v)
        for k in clear_keys:
            if k in meta and k not in retire:
                self._delete_meta(iid, k)
                meta.pop(k, None)
        for name in actual_add:
            self._add_label(iid, name)
        for name in actual_remove:
            self._remove_label(iid, name)
        protected = {"extra_meta": retire} if post_deliver else {}
        if next_key is not None:
            self._set_issue_meta_resilient(item_view, "mtw_next", next_key, prepared=prepared, **protected)
        if not already_consumed:
            self._set_issue_meta_resilient(item_view, "mtw_consumed", ticket, prepared=prepared, **protected)
        if next_status == "done":
            handoff_doc["phase"] = "completion_submitted"
            if "poll" in handoff_doc:
                handoff_doc["submitted"] = int(self.io.now().timestamp())
            self._set_meta(iid, "mtw_native_handoff", compact_json(handoff_doc))
            if extra_meta:
                item = dict(item, metadata={**meta, **extra_meta})
        return self._finish_handoff(item, handoff_doc, unassign=unassign, written_index=next_key)

    def _finish_handoff(self, item, plan, *, unassign, recovering=False, written_index=None):
        iid = item["id"]
        ticket, next_status, next_key = plan["ticket"], plan["next_status"], plan.get("next_key")
        if "retire" in plan and not self.dry_run:
            item = self._retire_handoff_inputs(item, plan)
            if not item:
                return
        def matches(status, owner):
            if recovering:
                return self._transition_current(item, owner, status, ticket, None)
            meta = issue_meta(item)
            expected = dict(mtw_consumed=ticket, mtw_native_handoff=compact_json(plan),
                            mtw_native_claim=meta.get("mtw_native_claim"), mtw_result=plan["result"])
            if written_index is not None:
                expected["mtw_next"] = written_index
            if next_status == "done":
                expected.update({k: meta.get(k) for k in (
                    "mtw_issue_workspace", "mtw_candidate", "mtw_published", "mtw_pr", "mtw_merged",
                    "mtw_merge_request", "mtw_fast_forward",
                )})
            return self._transition_current(item, owner, status, ticket, expected,
                                            add=plan["add_labels"], remove=plan["remove_labels"])

        def write_once(action, operation, expected_owner):
            try:
                operation()
            except (RuntimeError, TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
                if isinstance(exc, RuntimeError) and not multica_api.is_transient_transport_error(exc):
                    raise
                if not matches(next_status, expected_owner):
                    raise
                self._note("recovered_" + action + "_response", issue=iid)
                return True
            return False

        # A completed worker or a merged PR does not authorize closing a ticket
        # that changed hands while evidence was collected.
        owner = item.get("assignee_id") if recovering else plan["owner"]
        if next_status == "done" and not matches(item["status"], owner):
            return
        confirmed = False
        if item.get("status") != next_status:
            confirmed = write_once("status", lambda: self._set_status(iid, next_status), owner)
        if not confirmed and (recovering or (unassign and owner)) and not matches(next_status, owner):
            return
        if unassign and owner:
            confirmed = write_once("unassign", lambda: self._assign(iid, unassign=True), None)
            if recovering and not confirmed and not self._handoff_current(item, next_status, None):
                return
        fresh = self._delete_meta(iid, "mtw_native_handoff")
        if next_status == "done" and not self.dry_run and (
                fresh.get("status") != "done" or fresh.get("project_id") != self.project
                or fresh.get("assignee_id") not in (None, plan["owner"])
                or issue_meta(fresh).get("mtw_native_scope") != self.scope
                or issue_meta(fresh).get("mtw_consumed") != ticket or issue_meta(fresh).get("mtw_ticket") != ticket):
            self._block(iid, "handoff_state_changed")
            self.report["waiting"] += 1
            return
        self.report["handoffs"] += 1
        if (self._observations is not None and isinstance(fresh, dict) and fresh.get("status") == next_status
                and issue_meta(fresh).get("mtw_consumed") == issue_meta(fresh).get("mtw_ticket") == ticket):
            self._observe(fresh, dispatch_metrics.handoff_kind(plan))
        if next_status == "done":
            self.report["closed"] += 1
        self._note("handoff", issue=item.get("identifier", iid), next_status=next_status,
                   add=plan["add_labels"], remove=plan["remove_labels"])
        if next_status == "done":
            closed_item = fresh if isinstance(fresh, dict) else item
            self._notify_completion(closed_item)
            if issue_meta(closed_item).get("mtw_merged"):
                self._cleanup_after_merge(closed_item)

        # Reuse the final read-back, never the pre-handoff list snapshot. A wait,
        # retry, quota cooldown or closed issue must not start another run here.
        if not fresh or not unassign:
            return None
        current = issue_meta(fresh)
        if (not ticket or fresh.get("id") != iid or fresh.get("assignee_id") or fresh.get("status") != next_status
                or current.get("mtw_ticket") != ticket or current.get("mtw_consumed") != ticket):
            return None
        # QA sessions are excluded from the Dev lane, but their confirmed drafts
        # compete for the same Issuebot slots as testcase handoffs.
        labels = issue_labels(fresh)
        if is_explore_labels(labels):
            if (fresh.get("project_id") != self.project or current.get("mtw_native_scope") != self.scope
                    or fresh.get("blocked_count") or labels & (self.excluded_labels | {NEED_HUMAN_LABEL, CONTROL_LABEL})
                    or rsi_queue.PENDING in current):
                return None
            if (next_status == "in_review" and INTAKE_STAGE in labels and current.get("mtw_result") == ticket + ":intake"
                    and self._matches_next(fresh, ticket, next_key)):
                return fresh
            if (next_status == "todo" and self._live_qa_gate() and INTAKE_STAGE not in labels
                    and current.get("mtw_result") == ticket + ":awaiting_deploy"
                    and current.get("mtw_native_wait") == "deploy" and current.get("mtw_native_deploy_wait")
                    and fresh.get("description") == item.get("description") and not self._qa_repair_pending(fresh)):
                return fresh  # Still requires both the deployment probe and the ordinary QA admission checks.
            return None
        if self.mode != "dev":
            return None
        # A recovered merge returns only to the ordinary read-only poll. Keep the
        # serial slot and request marker until that poll verifies CI and ancestry.
        merge_poll = (not next_key and next_status == "in_review"
                      and current.get("mtw_native_wait") == "merge"
                      and self._has_inflight_merge_request(current, ticket)
                      and all(current.get(k) == issue_meta(item).get(k) for k in
                              ("mtw_native_claim", "mtw_merge_request", "mtw_published", "mtw_pr", "mtw_candidate", "mtw_remote"))
                      and issue_labels(fresh) == issue_labels(item)
                      and (issue_labels(fresh) & STAGE_LABELS) in ({"mtw:verify:ci"}, {PR_MERGE_STAGE}))
        dependency_poll = (not next_key and next_status == "todo" and TESTCASE_LABEL in labels
                           and technical_handoff.WAIT in current and plan.get("result") == ticket + ":done")
        if not next_key and not merge_poll and not dependency_poll:
            return None
        if not self._is_dev_lane_issue(fresh) or (next_key and not self._matches_next(fresh, ticket, next_key)):
            return None
        return fresh

    def _retire_handoff_inputs(self, item, plan):
        """Finish only the allow-listed, unchanged inputs of a confirmed transition."""
        iid, ticket = item["id"], plan["ticket"]
        retire = plan["retire"]
        if not isinstance(retire, dict) or not retire or not set(retire) <= set(_retire_fields(plan)):
            self._blocked_handoff(item, "handoff_evidence_mismatch")
            return
        current = self._get_issue(iid)
        pending = set(retire)
        while True:
            meta = issue_meta(current)
            if (current.get("id") != iid or current.get("project_id") != self.project
                    or current.get("assignee_id") != item.get("assignee_id")
                    or current.get("status") != item.get("status") or current.get("blocked_count")
                    or issue_labels(current) & (self.excluded_labels | {NEED_HUMAN_LABEL})
                    or meta.get("mtw_ticket") != ticket or meta.get("mtw_consumed") != ticket
                    or meta.get("mtw_native_scope") != self.scope or meta.get("mtw_result") != plan.get("result")
                    or meta.get("mtw_native_claim") != issue_meta(item).get("mtw_native_claim")
                    or parse_json_str(meta.get("mtw_native_handoff")) != plan
                    or (plan["next_key"] and not self._matches_next(current, ticket, plan["next_key"]))
                    or ("dependencies" in plan and _evidence_digest(meta.get(technical_handoff.WAIT, "")) != plan["dependencies"])
                    or any(k in meta and (k not in pending or _evidence_digest(meta[k]) != digest)
                           for k, digest in retire.items())):
                self._blocked_handoff(item, "handoff_evidence_mismatch")
                return
            pending.intersection_update(meta)
            if not pending:
                return current
            key = min(pending)
            pending.remove(key)
            current = self._delete_meta(iid, key)

    def _cleanup_after_merge(self, item, *, pr_head_branch=None, pr_head_sha=None, remote_only=False):
        """Best-effort post-merge cleanup of local worktree, local branch, and remote branch."""
        if not self.runtime_home or self.dry_run or self.mode == "audit":
            return None
        meta = issue_meta(item)
        if not pr_head_branch and not meta.get("mtw_remote"):
            pr_num = None
            merged_raw = str(meta.get("mtw_merged") or "")
            if ":" in merged_raw and merged_raw.split(":", 1)[0].isdigit():
                pr_num = int(merged_raw.split(":", 1)[0])
            elif str(meta.get("mtw_pr") or "").isdigit():
                pr_num = int(meta["mtw_pr"])
            if pr_num is not None:
                cached_pr = self._gh_cache.get(("pr_view", pr_num))
                if isinstance(cached_pr, dict) and not cached_pr.get("isCrossRepository"):
                    pr_head_branch = cached_pr.get("headRefName")
                    if not pr_head_sha:
                        pr_head_sha = cached_pr.get("headRefOid")
        try:
            from cleanup_worktrees import cleanup_merged_issue
            res = cleanup_merged_issue(
                self.runtime_home,
                item,
                runtimes_by_id=self._runtimes_by_id or None,
                cli_fn=self.io.cli,
                gh_fn=self.io.gh,
                include_caches=True,
                repo_slug_str=self.repo,
                target_branch=self.branch,
                pr_head_branch=pr_head_branch,
                pr_head_sha=pr_head_sha,
                remote_only=remote_only,
            )
            self._note(
                "post_merge_cleanup",
                issue=item.get("identifier", item.get("id")),
                mode=res.get("mode"),
                completed=res.get("completed", []),
                ok=bool(res.get("ok")),
                local=res.get("local"),
                remote_ok=res.get("remote_ok"),
                kept_reason=(res.get("kept_reason") or "").split("文件 ")[0] or None,
            )
            return res
        except Exception as exc:
            self._note(
                "post_merge_cleanup_failed",
                issue=item.get("identifier", item.get("id")),
                error=type(exc).__name__,
            )
            return None

    @staticmethod
    def _matches_next(item, ticket, next_key):
        meta = issue_meta(item)
        if isinstance(next_key, str) and next_key.startswith("sha256:"):
            index = meta.get("mtw_next")
            if not isinstance(index, str) or _evidence_digest(index) != next_key:
                return False
            next_key = index
        parts = next_key.split("|", 2) if isinstance(next_key, str) else []
        if len(parts) != 3 or parts[0] != ticket or meta.get("mtw_next") != next_key:
            return False
        _, stage, evidence = parts
        if (issue_labels(item) & STAGE_LABELS) != ({stage} if stage else set()):
            return False
        if not stage:
            return evidence == (meta.get("mtw_published") or meta.get("mtw_candidate") or "")
        field = POLICY["stage_inputs"].get(stage)
        if stage in (INTAKE_STAGE, "mtw:verify:ci") and evidence.startswith("sha256:"):
            raw = meta.get(field)
            return isinstance(raw, str) and bool(raw) and _evidence_digest(raw) == evidence
        return bool(field and evidence and meta.get(field) == evidence)

    @staticmethod
    def _needs_handoff_recovery(meta):
        # Only an unconsumed, current ticket may go through normal result processing.
        if "mtw_native_handoff" not in meta:
            return False
        plan = parse_json_str(meta["mtw_native_handoff"])
        return (not isinstance(plan, dict) or plan.get("ticket") != meta.get("mtw_ticket")
                or plan.get("ticket") == meta.get("mtw_consumed"))

    def _handoff_current(self, item, status, owner):
        if self.dry_run:
            return True
        fresh = self._get_issue(item["id"])
        if (fresh.get("status") != status or fresh.get("assignee_id") != owner
                or fresh.get("project_id") != self.project or fresh.get("blocked_count")
                or any(fresh.get(k) != item.get(k) for k in ("creator_id", "creator_type", "requester_id"))
                or (PR_MERGE_LABEL in issue_labels(item)
                    and parse_pr_request(fresh.get("description")) != parse_pr_request(self._ensure_description(item)))
                or issue_labels(fresh) != issue_labels(item) or issue_meta(fresh) != issue_meta(item)):
            self._block(item["id"], "handoff_state_changed")
            return False
        return True

    def _resume_consumed_handoff(self, item):
        """Only finish the status/owner/cleanup tail. Never replay a worker result."""
        iid = item["id"]
        self._begin_metadata_forecast(item)
        meta = issue_meta(item)
        plan = parse_json_str(meta.get("mtw_native_handoff"))
        claim = parse_json_str(meta.get("mtw_native_claim"))
        ticket = meta.get("mtw_ticket")
        poll_handoff = isinstance(plan, dict) and bool(plan.get("already_consumed")) and plan.get("owner") is None
        if (not isinstance(plan, dict) or (not poll_handoff and not isinstance(claim, dict))
                or not isinstance(ticket, str) or not ticket
                or ticket != plan.get("ticket") or (not poll_handoff and ticket != claim.get("ticket"))
                or ticket != meta.get("mtw_consumed")):
            self._blocked_handoff(item, "handoff_ticket_mismatch")
            return
        target, owner = plan.get("next_status"), plan.get("owner")
        # A lost close response and a deliberate reopen are indistinguishable.
        if target == "done" or plan.get("phase") == "completion_submitted":
            self._blocked_handoff(item, "completion_unknown")
            return
        labels = issue_labels(item)
        if poll_handoff and plan.get("phase") == "prepared" and target in ("todo", "in_review"):
            raw_clear = plan.get("clear_meta") or []
            if (item.get("assignee_id") is not None
                    or item.get("status") not in (plan.get("original_status"), target)
                    or plan.get("result", meta.get("mtw_result")) != meta.get("mtw_result")
                    or not isinstance(plan.get("add_labels"), list)
                    or not isinstance(plan.get("remove_labels"), list)
                    or not isinstance(raw_clear, list)
                    or any(not isinstance(n, str) for n in (*plan["add_labels"], *plan["remove_labels"], *raw_clear))
                    or not set(raw_clear) <= {"mtw_native_wait", "mtw_candidate_files", "mtw_observation_wait"}
                    or any(n not in ("mtw:verify:ci", "mtw:verify:stage-2") and not ATTEMPT_RE.fullmatch(n)
                           for n in (*plan["add_labels"], *plan["remove_labels"]))):
                self._blocked_handoff(item, "handoff_state_mismatch")
                return
            if self._issue_runs(iid, active=True) or self._check_control_safe_for_write():
                self.report["waiting"] += 1
                return
            if not self._handoff_current(item, item.get("status"), None):
                return
            pending_clear = [k for k in raw_clear if k in meta]
            missing_add = [n for n in plan["add_labels"] if n not in labels]
            remaining_rm = [n for n in plan["remove_labels"] if n in labels]
            need_next = plan.get("next_key") is not None and meta.get("mtw_next") != plan.get("next_key")
            required = (
                1 + len(pending_clear) + len(missing_add) + len(remaining_rm)
                + int(need_next) + int(item.get("status") != target)
            )
            if not self.dry_run and self.writes + required > self.write_limit:
                raise WriteBudgetExhausted("Insufficient write budget to resume handoff")
            for k in pending_clear:
                self._delete_meta(iid, k)
            for n in missing_add:
                self._add_label(iid, n)
            for n in remaining_rm:
                self._remove_label(iid, n)
            if need_next:
                self._set_meta(iid, "mtw_next", plan["next_key"])
            if not self.dry_run and (pending_clear or missing_add or remaining_rm or need_next):
                item = self._get_issue(iid)
            self._note("resume_handoff", issue=iid, next_status=target)
            return self._finish_handoff(item, plan, unassign=True, recovering=True)
        if (plan.get("phase") != "prepared" or target not in ("todo", "in_review")
                or "owner" not in plan or (owner and owner != claim.get("agent"))
                or item.get("assignee_id") not in (owner, None)
                or item.get("status") not in (plan.get("original_status"), target)
                or (owner and not item.get("assignee_id") and item.get("status") != target)
                or plan.get("result", meta.get("mtw_result")) != meta.get("mtw_result")
                or not isinstance(plan.get("add_labels"), list)
                or not isinstance(plan.get("remove_labels"), list)
                or any(not isinstance(n, str) or n not in labels for n in plan["add_labels"])
                or any(not isinstance(n, str) or n in labels for n in plan["remove_labels"])):
            self._blocked_handoff(item, "handoff_state_mismatch")
            return
        # Older markers (including interrupted Dev -> Review) only stored mtw_next separately.
        if "next_key" not in plan:
            key = meta.get("mtw_next")
            plan["next_key"] = key if isinstance(key, str) and key.startswith(ticket + "|") else None
        if ((plan["next_key"] is None and set(plan["add_labels"]) & STAGE_LABELS)
                or (plan["next_key"] is not None and not self._matches_next(item, ticket, plan["next_key"]))):
            self._blocked_handoff(item, "handoff_evidence_mismatch")
            return
        if self._issue_runs(iid, active=True) or self._check_control_safe_for_write():
            self.report["waiting"] += 1
            return
        if not self._handoff_current(item, item.get("status"), item.get("assignee_id")):
            return
        required = 1 + int(item.get("status") != target) + int(bool(item.get("assignee_id")))
        if isinstance(plan.get("retire"), dict):
            required += len(plan["retire"].keys() & meta.keys())
        if not self.dry_run and self.writes + required > self.write_limit:
            raise WriteBudgetExhausted("Insufficient write budget to resume handoff")
        self._note("resume_handoff", issue=iid, next_status=target)
        return self._finish_handoff(item, plan, unassign=True, recovering=True)

    def _unchanged_status_history(self, item, plan):
        """Require a complete, positive record of the original open status. Absence is not proof."""
        seen = parse_iso(plan.get("seen"))
        created, updated = parse_iso(item.get("created_at")), parse_iso(item.get("updated_at"))
        if not (created and seen and updated and created < seen <= updated <= self.io.now()):
            return False
        try:
            with multica_api.uncached_reads():
                rows = self.io.cli("issue", "timeline", item["id"], "--action", "status_changed,assignee_changed")
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            raise IssueReadError("Timeline unavailable") from exc
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            if multica_api.is_transient_transport_error(exc):
                raise IssueReadError("Timeline unavailable") from exc
            return False
        if not isinstance(rows, list) or not rows:
            return False
        last, status = created, None
        allowed = {"backlog", "todo", "in_progress", "in_review"}
        for row in rows:
            if (not isinstance(row, dict) or row.get("issue_id", item["id"]) != item["id"]
                    or row.get("action") not in ("status_changed", "assignee_changed") or row.get("truncated")):
                return False
            at = parse_iso(row.get("created_at"))
            if not at or not last <= at <= seen:
                return False
            last = at
            if row["action"] == "status_changed":
                details = row.get("details")
                if (not isinstance(details, dict) or details.get("from") not in allowed or details.get("to") not in allowed
                        or (status and details["from"] != status)):
                    return False
                status = details["to"]
        return status == item.get("status")

    def _resume_merge_poll(self, item, plan):
        """Revalidate interrupted post-merge checks. Never send a second merge request."""
        meta, labels = issue_meta(item), issue_labels(item)
        ticket = meta.get("mtw_ticket")
        merged = re.fullmatch(r"([1-9]\d*):([0-9a-f]{40})", str(meta.get("mtw_merged") or ""))
        if (not merged or not ticket or ticket != plan.get("ticket") or plan.get("next_status") != "done"
                or plan.get("owner") is not None or item.get("assignee_id") or item.get("status") not in ("todo", "in_review")
                or item["status"] != plan.get("original_status") or plan.get("result") != meta.get("mtw_result")
                or (meta.get("mtw_consumed") != ticket and (
                    plan.get("already_consumed") or meta.get("mtw_consumed") != plan.get("prior_consumed")))
                or ticket_actions(meta, ticket) or plan.get("poll") != self._merge_poll_proof(item, ticket, plan.get("seen"))):
            return self._blocked_handoff(item, "handoff_evidence_mismatch")
        if self._maintenance or self._in_retry_backoff(item):
            self.report["waiting"] += 1
            return
        phase = plan.get("phase")
        if phase == "completion_submitted":
            submitted = plan.get("submitted")
            seen = parse_iso(plan.get("seen"))
            now = self.io.now().timestamp()
            if (plan.get("retry_close") or type(submitted) is not int or not 0 < submitted <= now
                    or not seen or seen.timestamp() > submitted or meta.get("mtw_consumed") != ticket):
                return self._blocked_handoff(item, "completion_unknown")
            if now - submitted < POLICY["claim_grace_seconds"]:
                self.report["waiting"] += 1
                return
        elif phase != "prepared":
            return self._blocked_handoff(item, "completion_unknown")
        if (phase == "completion_submitted" or plan.get("retry_close")) and not self._unchanged_status_history(item, plan):
            return self._blocked_handoff(item, "completion_unknown")
        number = int(merged[1])
        pr = self._gh_pr_view(number)
        if (not isinstance(pr, dict) or pr.get("number") != number or pr.get("state") != "MERGED"
                or (pr.get("mergeCommit") or {}).get("oid") != merged[2]):
            return self._blocked_handoff(item, "handoff_evidence_mismatch")
        if not self._transition_current(item, None, item["status"], ticket, None) or self._maintenance:
            return
        self._note("resume_merge_poll", issue=item["id"])
        # The ordinary poll must still verify the PR, current checks, branch ancestry and trees.
        poll = self._poll_pr_merge_request if PR_MERGE_LABEL in labels else self._poll_ci_or_merge_wait
        return poll(item, pr)

    def _dev_dispatch_current(self, item, fresh):
        """Reject a stale selection if the issue changed during this pass."""
        return (
            self._is_dev_lane_issue(fresh) and not fresh.get("assignee_id")
            and fresh.get("status") == item.get("status")
            and fresh.get("creator_id") == item.get("creator_id")
            and fresh.get("creator_type") == item.get("creator_type")
            and fresh.get("requester_id") == item.get("requester_id")
            and issue_labels(fresh) == issue_labels(item)
            and issue_meta(fresh) == issue_meta(item)
            and execution_environment.read_requirements(fresh) == self._execution_requirements(item)
            and not issue_meta(fresh).get("mtw_native_handoff")
        )

    def _admit_claim(self, item, worker):
        """Re-read CONTROL for every ticket, including both serial merge paths."""
        if not self._worker_matches_creator(item, worker):
            return False
        if self._check_control_safe_for_write() or self._maintenance == "handoff-only":
            return False
        if not self._execution_matches(item, worker):
            return False
        window = work_window_summary(self._control_meta.get(WORK_WINDOW_KEY), now=self.io.now())
        if window and window["state"] != "armed":
            return False
        if window and window.get("expired") and not queue_drain.before_cutoff(item, parse_iso(window["pause_at"])):
            return False
        if window and window.get("mode") == "drain":
            if item["id"] not in queue_drain.current(self._control_meta)["issue_ids"]:
                return False
        if self._control_meta.get(BOT_PAUSE_PREFIX + worker["id"]) is not None:
            return False
        now_ts = int(self.io.now().timestamp())
        runtime_id = (worker.get("runtime") or {}).get("id") or (worker.get("agent") or {}).get("runtime_id")
        if self._cooldown_until(worker["id"], runtime_id, now_ts):
            return False
        limit, _ = capacity(self._control_meta, self.scope, self.dispatcher_id, worker["id"],
                            worker.get("maximum", worker.get("limit", 1)), now_ts)
        if worker.get("occupied", 0) + worker.get("reserved", 0) >= limit:
            self._note("wait_capacity", issue=item["id"], agent=worker["id"])
            return False
        return True

    def _claim_snapshot(self, item, worker):
        if self._maintenance == "handoff-only":
            return None
        state = self._transition_reads(item, worker)
        if not state["allowed"]:
            return None
        fresh = state["issue"]
        if (not isinstance(fresh, dict) or fresh.get("id") != item["id"]
                or fresh.get("workspace_id", self.workspace) != self.workspace
                or fresh.get("project_id") != self.project):
            raise IssueReadError("Claim issue scope mismatch")
        if state["issue"].get("assignee_id") or not self._idle_history(item["id"], state["runs"]):
            self._note("wait_active", issue=item["id"])
            self.report["waiting"] += 1
            return None
        return state

    def _claim_and_assign(self, item, role, worker, *, target_status, stage=None, stage_input="",
                          extra_claim=None):
        state = self._claim_snapshot(item, worker)
        if state is None:
            return False
        fresh = state["issue"]
        if self.mode == "dev" and role not in ("qa", "issue") and not self._dev_dispatch_current(item, fresh):
            return False
        if not self._worker_matches_creator(fresh, worker):
            return False
        if role != "issue" and not self._execution_matches(fresh, worker):
            return False
        if role == "qa" and ((fresh.get("status") != "todo"
                              and not (fresh.get("status") == "backlog" and ISSUE_BUG_SOURCE_LABEL in issue_labels(fresh)))
                             or fresh.get("project_id") != self.project
                             or fresh.get("description") != item.get("description")
                             or issue_labels(fresh) != issue_labels(item)
                             or issue_meta(fresh).get("mtw_ticket") != issue_meta(item).get("mtw_ticket")
                             or issue_meta(fresh).get("mtw_native_scope") != issue_meta(item).get("mtw_native_scope")):
            return False
        if role == "issue" and (fresh.get("status") != "in_review" or fresh.get("project_id") != self.project
                                or not (issue_labels(fresh) & (EXPLORE_LABELS | {TESTCASE_LABEL}))
                                or INTAKE_STAGE not in issue_labels(fresh)
                                or stage_input != issue_meta(fresh).get("mtw_intake_requests")
                                or issue_meta(fresh).get("mtw_next") != issue_meta(item).get("mtw_next")
                                or issue_labels(fresh) != issue_labels(item)
                                or issue_meta(fresh).get("mtw_ticket") != issue_meta(item).get("mtw_ticket")
                                or issue_meta(fresh).get("mtw_native_scope") != issue_meta(item).get("mtw_native_scope")):
            return False
        if role == "issue":
            current = issue_meta(fresh)
            previous = current.get("mtw_ticket")
            if (previous and current.get("mtw_result") == previous + ":intake"
                    and not self._matches_next(fresh, previous, current.get("mtw_next"))):
                self._blocked_handoff(fresh, "handoff_evidence_mismatch")
                return False
        if (NEED_HUMAN_LABEL in issue_labels(fresh) or fresh.get("blocked_count")
                or rsi_queue.PENDING in issue_meta(fresh)):
            return False
        if role == "testcase" and not technical_handoff.ready(self, fresh):
            self._note("wait_testcase_dependencies", issue=item["id"])
            self.report["waiting"] += 1
            return False
        from project_rsi_project import pending as project_repair_pending
        if project_repair_pending(fresh, self.scope):
            self.report["waiting"] += 1
            return False
        # An RSI repair may have reserved this ticket after we built the ready queue.
        if role == "qa" and self._qa_repair_pending(fresh):
            self.report["waiting"] += 1
            return False
        # The deadline can pass before the drain snapshot is ready or while a pass is running.
        if (role == "qa" and queue_drain.deferred_retry(fresh, self._control_meta, self.io.now())
                and self._intake_closed()):
            self.report["waiting"] += 1
            return False

        if role == "qa" and issue_meta(item).get(qa_paths.RESUME_KEY) != issue_meta(fresh).get(qa_paths.RESUME_KEY):
            return False
        if not stage and (role in ("qa", "testcase") or QA_OPTIMIZATION_LABEL in issue_labels(fresh)):
            if self._hold_archived_exploration(fresh):
                return False
        isolated = self._isolated_case(fresh) if role == "qa" else None
        if isolated and not qa_paths.runner_supported(worker, isolated):
            return False
        now_ts = int(self.io.now().timestamp())
        ticket = f"{now_ts}.{uuid.uuid4().hex}.{role}.{worker['id']}"
        history = state["runs"]
        restart = None
        if role == "qa" and (resume := qa_paths.resume_record(fresh)):
            restart = self._qa_restart(fresh, resume)
            if restart and ticket_actions(issue_meta(fresh), resume["ticket"]):
                self._blocked_handoff(fresh, "qa_resume_origin_mismatch")
                return False
            destination = restart or resume
            origin = next((r for r in history if r.get("id") == resume["run"]), None)
            if (not origin or origin.get("status") != "completed" or origin.get("agent_id") != resume["agent"]
                    or worker["id"] != destination["agent"] or worker.get("daemon_id") != destination["daemon"]):
                self._blocked_handoff(fresh, "qa_resume_origin_mismatch")
                return False
        prior_runs = [r["id"] for r in history if r.get("id")]
        claim = dict(
            ticket=ticket,
            agent=worker["id"],
            role=role,
            since=now_ts,
            prior_run_ids=prior_runs,
            original_status=fresh["status"],
            previous_ticket=issue_meta(fresh).get("mtw_ticket"),
            run_id=None,
            state="prepared",
            misses=0,
        )
        if self.runtime_home:
            use_qa_handoff = (
                role in ("qa", "issue")
                and not self.unified_intake
                and self.mode in ("qa", "qa_handoff")
                and "qa_handoff" in self._autopilots
                and self._autopilots["qa_handoff"].get("status") == "active"
            )
            lane = "qa_handoff" if use_qa_handoff else "dev"
            wake_agent = self.explore_agent_id if lane == "qa_handoff" else self.dispatcher_id
            claim["dispatch_wake"] = dict(rule=self._autopilots[lane]["id"],
                                          control=self.control_id, agent=wake_agent, lane=lane)
        if role == "qa":
            claim["control_issue"] = self.control_id
            pin = qa_paths.policy_pin(fresh)
            if pin:
                binding = self._session_bindings(fresh)
                claim["qa_policy"] = dict(sha=pin[0], digest=pin[1])
                if "routing" in binding:
                    claim["qa_restart_reason"] = qa_paths.restart_reason(fresh, binding["routing"]["restart"])
                target_path = qa_paths.read_marker(fresh)
                feature = _qa_feature(fresh)
                if target_path and feature and (guide := binding["guides"].get((feature, target_path["id"]))):
                    claim["qa_guide"] = guide
            if isolated:
                claim["isolated_case"] = isolated
            elif supplemental := self._supplemental_case(fresh):
                if not qa_paths.supplemental_supported(worker, supplemental):
                    return False
                claim["supplemental_case"] = supplemental
            if self._intake_closed():
                claim["drain"] = True
            if restart:
                claim["qa_restart"] = True
                claim["restart_evidence"] = self._restart_evidence(fresh, restart)
            if worker.get("qa_paths"):
                claim["qa_paths"] = 1
        elif role == "issue":
            claim["control_issue"] = self.control_id
            claim["stage"] = stage
            claim["input"] = stage_input
            if self._intake_closed():
                claim["drain"] = True
        else:
            if role == "testcase":
                claim["control_issue"] = self.control_id
            if self.runtime_home and self.mode == "dev":
                meta = issue_meta(fresh)
                if (stage == "mtw:verify:stage-1" and meta.get("mtw_quota_ticket")
                        and meta["mtw_quota_ticket"] == meta.get("mtw_consumed") == meta.get("mtw_ticket")):
                    claim["resume_from"] = meta["mtw_quota_ticket"]
            claim.update(
                workspace_mode="issue-shared",
                delivery_mode="precommit-v2",
                stage=stage,
                input=stage_input,
            )
            if stage in ("mtw:review:pending", "mtw:verify:stage-1", "mtw:verify:deliver", "mtw:verify:ci", "mtw:verify:stage-2", PR_MERGE_STAGE):
                claim["ci_mode"] = self.ci_policy["ci_mode"]
            if stage in ("mtw:verify:ci", "mtw:verify:stage-2", PR_MERGE_STAGE):
                claim["ci_checks"] = self.ci_policy["ci_checks"]
        archive = exploration_policy.archive_scope(getattr(self, "_exploration_policy", {}))
        if archive and (role in ("qa", "testcase", "issue") or QA_OPTIMIZATION_LABEL in issue_labels(fresh)):
            claim["exploration_archive"] = archive
        if extra_claim:
            claim.update(extra_claim)
        if item["id"] in self._trial_assignments:
            claim["trial"] = self._trial_assignments.pop(item["id"])

        kind = worker_routing.retry_kind(fresh, claim, history, self.workspace)
        if kind:
            # The advisory category must never displace the claim or its evidence at the 8 KiB boundary.
            pending_meta = dict(issue_meta(fresh), mtw_native_claim=compact_json(claim), mtw_ticket=ticket)
            if len(compact_json(pending_meta).encode("utf8")) < 7600:
                claim["retry_kind"] = kind
                prior = worker_routing.prior_retry(issue_meta(fresh), role)
                terminal = next(r for r in history if r["id"] == prior["run_id"])
                info = self._activity_for(item["id"], prior, terminal)
                if info.get("state") == "quiet":
                    claim["quiet_minutes"] = min(1440, info["unchanged_seconds"] // 60)
                if self.runtime_home and not self.dry_run:
                    from project_rsi import worker_release
                    if self._solutions is None:
                        self._solutions = solution_library.read(self.runtime_home, self.scope, self.control_id, now_ts,
                                                                snapshot=self._advisory_history())
                    version = worker_release(worker["agent"]) if self._solutions else None
                    pattern = solution_library.lookup(self._solutions, fresh, claim, version)
                    if pattern:
                        claim["retry_pattern"] = pattern

        if not self.dry_run:
            # Reserve room for update, claim, ticket, optional status, assign and run ID.
            required = 5 + int(fresh.get("status") != target_status)
            if self.writes + required > self.write_limit:
                if self.runtime_home:
                    self._note("wait_write_budget", issue=item["id"], required=required,
                               remaining=self.write_limit - self.writes)
                raise WriteBudgetExhausted("Insufficient write budget for a complete claim")
            self._disable_pr_auto_complete(item["id"])
        self._set_issue_meta_resilient(fresh, "mtw_native_claim", compact_json(claim))
        self._set_meta(item["id"], "mtw_ticket", ticket)
        if fresh.get("status") != target_status:
            self._set_status(item["id"], target_status)
        if not self._assign_worker(fresh, worker, claim):
            return False
        if self.runtime_home and stage in OVERLAP_STAGES:
            # A confirmed assignment is fresh even if its pre-dispatch hint had expired.
            for path in _paths(fresh):
                self._assigned_files.setdefault(path, []).append(fresh)

        self._note("dispatched", issue=item.get("identifier", item["id"]), role=role, agent=worker["name"], ticket=ticket)
        return True

    def _recover_unassigned(self, item):
        """Retire an interrupted assignment only after proof that it never started.

        Returns ``(handled, recovered_item)`` where ``recovered_item`` is the
        post-recovery issue snapshot eligible for immediate same-pass dispatch.
        """
        meta = issue_meta(item)
        claim = parse_json_str(meta.get("mtw_native_claim"))
        if not isinstance(claim, dict) or claim.get("state") != "prepared":
            return False, None
        ticket = claim.get("ticket")
        if not ticket or ticket == meta.get("mtw_consumed"):
            return False, None
        iid = item["id"]
        owner = item.get("assignee_id")
        if owner:
            # An assignment can be acknowledged without a Run ever appearing.
            # Give late Runs and merge-slot reconciliation their ordinary path.
            if (claim.get("agent") != owner or claim.get("run_id") or ticket != meta.get("mtw_ticket")
                    or claim.get("stage") in ("mtw:verify:ci", PR_MERGE_STAGE)
                    or int(claim.get("misses") or 0) + 1 < POLICY["claim_absence_reads"]
                    or self.io.now().timestamp() - int(claim.get("since") or 0) < POLICY["claim_grace_seconds"]):
                return False, None
            history = self._issue_runs(iid)
            if {r.get("id") for r in history} - set(claim.get("prior_run_ids") or []):
                return False, None
        if self.dry_run or self._check_control_safe_for_write() or self._maintenance:
            return True, None
        parsed = parse_ticket(ticket)
        prior = claim.get("prior_run_ids")
        role = claim.get("role")
        labels = issue_labels(item)
        expected_stage = claim.get("stage")
        if expected_stage in ("mtw:verify:ci", PR_MERGE_STAGE) and (labels & STAGE_LABELS) == {expected_stage}:
            slot = parse_json_str(self._control_meta.get(MERGE_SLOT_KEY))
            if (
                isinstance(slot, dict)
                and slot.get("issue") == iid
                and slot.get("ticket") == ticket
                and slot.get("verify") == claim.get("agent")
                and merge_slot_action(self._control_meta, slot, ready=True) == "resume"
                and parsed
                and isinstance(parsed.get("since"), int)
                and (self.io.now().timestamp() - parsed["since"]) < POLICY["claim_grace_seconds"]
            ):
                # Owned by reconcile_merge during its grace window; avoid false-positive Feishu alert.
                self.report["waiting"] += 1
                return True, None
        role_workers = list(self.pools.get(role, []))
        if claim.get("qa_restart") and not self._restart_matches(item, claim, self._worker_info("qa", claim.get("agent"))):
            self._blocked_handoff(item, "qa_resume_origin_mismatch")
            return True, None
        if role == "verify" and expected_stage in ("mtw:verify:deliver", "mtw:verify:ci", PR_MERGE_STAGE):
            role_workers.extend(self.pools.get("deliver", []))
        unstaged_roles = ("qa", "dev", "scan", "testcase")
        allowed_mode_roles = (
            ("qa", "issue")
            if self.mode in ("qa", "qa_handoff")
            else ("dev", "testcase", "scan", "review", "verify", "deliver", "issue", *(("qa",) if self.unified_intake else ()))
        )
        if (not parsed or parsed["role"] != role or parsed["agent"] != claim.get("agent")
                or item.get("status") not in {"backlog", "todo", "in_progress", "in_review"}
                or not any(w["id"] == claim["agent"] for w in role_workers)
                or (labels & STAGE_LABELS) != ({expected_stage} if expected_stage else set())
                or (role in unstaged_roles and (expected_stage or item["status"] == "in_review"))
                or (role not in unstaged_roles and not expected_stage)
                or (expected_stage and claim.get("input") != meta.get(POLICY["stage_inputs"].get(expected_stage)))
                or parsed["since"] != claim.get("since") or claim.get("run_id")
                or not isinstance(prior, list) or not all(isinstance(x, str) for x in prior)
                or role not in allowed_mode_roles
                or meta.get("mtw_ticket") not in (ticket, claim.get("previous_ticket"))
                or meta.get("mtw_native_scope") != self.scope or meta.get("mtw_native_handoff")
                or str(meta.get("mtw_result", "")).startswith(ticket + ":")
                or labels & self.excluded_labels or labels & {NEED_HUMAN_LABEL, PR_MERGE_STAGE, "mtw:verify:ci"}
                or item.get("blocked_count") or self._issue_runs(iid, active=True)):
            self._blocked_handoff(item, "uncertain_assignment")
            return True, None
        if not owner:
            history = self._issue_runs(iid)
        if (any(r.get("status") not in RUN_TERMINAL for r in history)
                or {r.get("id") for r in history} != set(prior)):
            self._blocked_handoff(item, "uncertain_assignment")
            return True, None
        fresh = self._get_issue(iid)
        if (fresh.get("assignee_id") != owner or fresh.get("blocked_count") or issue_meta(fresh) != meta
                or (owner and fresh.get("assignee_type") != "agent")
                or issue_labels(fresh) != labels or fresh.get("status") != item.get("status")
                or fresh.get("project_id") != self.project
                or (isinstance(item.get("description"), str) and fresh.get("description") != item.get("description"))):
            return True, None
        expected_desc = fresh.get("description")
        # Under the installed single-pass lock, a prepared claim whose ticket
        # never replaced previous_ticket proves the prior pass exited before
        # writing mtw_ticket, changing status, or calling assign.
        ticket_never_written = bool(
            self.runtime_home
            and meta.get("mtw_ticket") != ticket
            and meta.get("mtw_ticket") == claim.get("previous_ticket")
            and item.get("status") == claim.get("original_status")
        )
        if not ticket_never_written:
            misses = int(claim.get("misses", 0)) + 1
            if (self.io.now().timestamp() - claim["since"] < POLICY["claim_grace_seconds"]
                    or misses < POLICY["claim_absence_reads"]):
                self._set_meta(iid, "mtw_native_claim", compact_json(dict(claim, misses=misses)))
                self.report["waiting"] += 1
                return True, None
        if self.writes + 4 > self.write_limit:
            raise WriteBudgetExhausted("Insufficient write budget for claim recovery")
        retired = parse_json_str(meta.get("mtw_native_superseded", "[]"))
        if not isinstance(retired, list) or any(not isinstance(r, dict) for r in retired):
            self._blocked_handoff(item, "invalid_superseded_history")
            return True, None
        if not any(r.get("ticket") == ticket for r in retired):
            if len(retired) >= POLICY["uncertain_claim_budget"]:
                self._escalate_human(item, "uncertain_claim_budget_exceeded")
                return True, None
            retired.append({k: claim.get(k) for k in ("ticket", "agent", "role", "since", "run_id")})
            self._set_meta(iid, "mtw_native_superseded", compact_json(retired))
        def unchanged(status, expected_owner=None):
            if self._check_control_safe_for_write() or self._maintenance or self._issue_runs(iid, active=True):
                return False
            current = self._get_issue(iid)
            return (current.get("assignee_id") == expected_owner and not current.get("blocked_count")
                    and (not expected_owner or current.get("assignee_type") == "agent")
                    and current.get("status") == status and current.get("project_id") == self.project
                    and current.get("description") == expected_desc and issue_labels(current) == labels
                    and issue_meta(current) == dict(meta, mtw_native_superseded=compact_json(retired))
                    and {r.get("id") for r in self._issue_runs(iid)} == set(prior))

        if owner:
            # Keep the prepared claim across unassignment and status restoration.
            # A lost response at either step is recoverable on the next pass.
            if not unchanged(item["status"], owner):
                return True, None
            self._assign(iid, unassign=True)
        if not unchanged(item["status"]):
            return True, None
        if item["status"] == "in_progress" and role in unstaged_roles:
            original = claim.get("original_status", "todo")
            restored = "backlog" if original == "backlog" and role in ("dev", "scan", "testcase", "qa") else "todo"
            self._set_status(iid, restored)
            if not unchanged(restored):
                return True, None
        recovered = self._delete_meta(iid, "mtw_native_claim")
        self._note("recovered_assignment", issue=iid)
        return True, recovered

    def _only_running_claims(self, items):
        """A pass that can only observe live Runs needs no worker capacity inventory."""
        if (not items or not self.runtime_home or self.mode != "dev" or self.dry_run or self._maintenance
                or not multica_api.is_real_cli(getattr(self.io, "_cli", None))
                or self._control_meta.get("mtw_native_qa_session") or self._control_meta.get(MERGE_SLOT_KEY)
                or any(k.startswith("mtw_cooldown.") for k in self._control_meta)):
            return False
        owners = {}
        running = []
        for item in items:
            meta, labels = issue_meta(item), issue_labels(item)
            # An ordinary blocked issue has no admission or recovery work. It
            # must not force an agent inventory on every pass over live Runs.
            if (item.get("status") == "blocked" and NEED_HUMAN_LABEL not in labels
                    and not {NOTICE_KEY, rsi_queue.PENDING, "mtw_native_handoff"} & meta.keys()):
                continue
            if (not self._assigned_claim(item) or item.get("status") not in ("in_progress", "in_review")
                    or item.get("assignee_type") != "agent" or item.get("blocked_count")
                    or item.get("project_id") != self.project or meta.get("mtw_native_scope") != self.scope
                    or labels & (self.excluded_labels | {CONTROL_LABEL, NEED_HUMAN_LABEL, PR_MERGE_LABEL})
                    or {NOTICE_KEY, rsi_queue.PENDING, "mtw_native_deploy_wait", external_intake.KEY} & meta.keys()
                    or str(meta.get("mtw_result", "")).startswith(meta["mtw_ticket"] + ":")):
                return False
            claim = parse_json_str(meta["mtw_native_claim"])
            owners[item["id"]] = claim["agent"], claim["run_id"]
            running.append(item)
        observations = self._claim_activity(running, include_single=True)
        for iid, (agent, rid) in owners.items():
            rows = observations.get(iid)
            if (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
                    and rows[0].get("id") == rid and rows[0].get("agent_id") == agent
                    and rows[0].get("issue_id", iid) == iid and rows[0].get("workspace_id", self.workspace) == self.workspace
                    and rows[0].get("status") == "running"):
                self._running_snapshot[iid] = rows
        return bool(running) and len(self._running_snapshot) == len(running)

    def _claim_activity(self, items, *, include_single=False):
        """Batch independent status reads. Never prefetch a write or reuse a prior pass."""
        if not self.runtime_home or not multica_api.is_real_cli(getattr(self.io, "_cli", None)):
            return {}

        def read(iid):
            try:
                return self._issue_runs(iid, active=True)
            except (IssueReadError, ValueError) as exc:
                return exc  # Re-raise under the affected issue's isolation boundary.

        jobs, observed = {}, {}
        for item in items:
            if not self._assigned_claim(item):
                continue
            meta = issue_meta(item)
            iid = item["id"]
            if "mtw_native_deploy_wait" not in meta:
                if iid in self._running_snapshot:
                    observed[iid] = self._running_snapshot.pop(iid)
                else:
                    jobs[iid] = lambda key=iid: read(key)
        if len(jobs) > 1 or (include_single and jobs):
            observed.update(multica_api.parallel_reads(jobs))
        return observed

    def _recover_or_wait_claim(self, item, claim, active=None):
        """Return ('active'|'terminal'|'uncertain'|'superseded', run_or_none)."""
        iid = item["id"]
        if not claim.get("agent") or claim["agent"] != item.get("assignee_id"):
            self._blocked_handoff(item, "claim_assignee_mismatch")
            return "uncertain", None
        if isinstance(active, Exception):
            raise active
        if (active and self._waited_for_worker
                and str(issue_meta(item).get("mtw_result", "")).startswith(f"{claim.get('ticket')}:")):
            # A prior worker's exit grace also gave this reporter time to finish.
            active = None
        if active is None:
            active = self._issue_runs(iid, active=True)
        # A completion wake can outrun the worker's final process exit.
        # Wait once per pass, only for the exact reporting Run. Recheck both
        # ownership and CONTROL before allowing ordinary terminal handling.
        ticket = claim.get("ticket")
        if (self.runtime_home and not self.dry_run and not self._waited_for_worker
                and ticket and ticket == issue_meta(item).get("mtw_ticket")
                and str(issue_meta(item).get("mtw_result", "")).startswith(ticket + ":")
                and claim.get("run_id")
                and active_claim_run(claim, active, self._issue_runs(iid) if needs_claim_history(claim, active) else None)):
            self._waited_for_worker = True
            time.sleep(2)
            active = self._issue_runs(iid, active=True)
            if not active and (self._check_control_safe_for_write()
                               or not self._handoff_current(item, item.get("status"), claim["agent"])):
                return "uncertain", None
        claim_roles = ("dev", "testcase", "scan", "review", "verify", "deliver", "qa", "issue")
        if active:
            if (claim.get("role") in claim_roles and claim.get("state") == "prepared"
                    and not claim.get("run_id")
                    and claim.get("ticket") and claim["ticket"] == issue_meta(item).get("mtw_ticket")):
                history = self._issue_runs(iid)
                rid = active_claim_run(claim, active, history)
                if rid and not self._check_control_safe_for_write():
                    fresh = self._get_issue(iid)
                    if (fresh.get("assignee_id") == claim["agent"] and issue_meta(fresh) == issue_meta(item)
                            and fresh.get("status") == item.get("status") and not fresh.get("blocked_count")
                            and issue_labels(fresh) == issue_labels(item)):
                        prior_list = list(claim.get("prior_run_ids") or [])
                        _, earlier = resolve_prepared_run_chain(set(prior_list), claim["agent"], history)
                        updated_prior = list(dict.fromkeys([*prior_list, *earlier]))
                        updated_claim = dict(claim, state="assigned", run_id=rid)
                        if updated_prior != prior_list:
                            updated_claim["prior_run_ids"] = updated_prior
                        self._set_issue_meta_resilient(fresh, "mtw_native_claim", compact_json(updated_claim))
                        if claim.get("role") == "qa":
                            pending_qa = parse_json_str(self._control_meta.get("mtw_native_qa_session"))
                            if isinstance(pending_qa, dict) and pending_qa.get("issue_id") == iid:
                                self._delete_meta(self.control_id, "mtw_native_qa_session")
            elif (claim.get("role") in claim_roles and claim.get("state") == "assigned"
                    and claim.get("run_id") and len(active) == 1 and active[0].get("id") != claim["run_id"]
                    and run_retry_parent(active[0])
                    and claim.get("ticket") and claim["ticket"] == issue_meta(item).get("mtw_ticket")):
                history = self._issue_runs(iid)
                latest, earlier = resolve_claim_run_chain(claim["run_id"], claim["agent"], history)
                if (latest and latest["id"] == active[0].get("id")
                        and latest.get("status") not in RUN_TERMINAL
                        and not self._check_control_safe_for_write()):
                    fresh = self._get_issue(iid)
                    if (fresh.get("assignee_id") == claim["agent"] and issue_meta(fresh) == issue_meta(item)
                            and fresh.get("status") == item.get("status") and not fresh.get("blocked_count")
                            and issue_labels(fresh) == issue_labels(item)):
                        prior_list = list(claim.get("prior_run_ids") or [])
                        updated_prior = list(dict.fromkeys([*prior_list, *earlier]))
                        updated_claim = dict(claim, state="assigned", run_id=latest["id"], prior_run_ids=updated_prior)
                        self._set_issue_meta_resilient(fresh, "mtw_native_claim", compact_json(updated_claim))
            started = parse_iso(active[0].get("started_at") or active[0].get("created_at"))
            elapsed = (self.io.now() - started).total_seconds() if started else 0
            if (started and elapsed > POLICY["silent_run_seconds"]
                    and not run_activity.fresh_activity(self._activity_for(iid, claim, active[0]))):
                self._block(iid, f"silent_run:{active[0]['id']}")
            self.report["waiting"] += 1
            return "active", active[0]

        runs = self._issue_runs(iid, active=False)
        if any(r.get("status") not in RUN_TERMINAL for r in runs):
            self.report["waiting"] += 1
            return "active", None
        if claim.get("state") == "prepared" or not claim.get("run_id"):
            prior_list = list(claim.get("prior_run_ids") or [])
            prior = set(prior_list)
            tip, earlier = resolve_prepared_run_chain(prior, claim.get("agent"), runs)
            if tip:
                if not claim.get("ticket") or claim["ticket"] != issue_meta(item).get("mtw_ticket"):
                    self._blocked_handoff(item, "claim_ticket_mismatch")
                    return "uncertain", None
                updated_prior = list(dict.fromkeys([*prior_list, *earlier]))
                claim.update(run_id=tip["id"], state="assigned")
                if updated_prior != prior_list:
                    claim["prior_run_ids"] = updated_prior
                self._set_issue_meta_resilient(item, "mtw_native_claim", compact_json(claim))
                return ("terminal" if tip.get("status") in RUN_TERMINAL else "active"), tip
            age = int(self.io.now().timestamp()) - int(claim.get("since") or 0)
            misses = int(claim.get("misses") or 0) + 1
            if age >= POLICY["claim_grace_seconds"] and misses >= POLICY["claim_absence_reads"]:
                if claim.get("stage") in ("mtw:verify:ci", PR_MERGE_STAGE):
                    slot = parse_json_str(self._control_meta.get(MERGE_SLOT_KEY))
                    if (not isinstance(slot, dict) or slot.get("ticket") != ticket or slot.get("issue") != iid
                            or slot.get("verify") != claim.get("agent") or slot.get("scope") != self.scope
                            or claim.get("state") != "prepared" or claim.get("run_id") or not ticket
                            or ticket != issue_meta(item).get("mtw_ticket") or issue_meta(item).get("mtw_merge_request")
                            or {r.get("id") for r in runs} != prior or self._issue_runs(iid, active=True)
                            or self._issue_runs(iid) != runs or self._check_control_safe_for_write() or self._maintenance
                            or slot != parse_json_str(self._control_meta.get(MERGE_SLOT_KEY))
                            or not self._handoff_current(item, item["status"], claim["agent"])):
                        self._blocked_handoff(item, "merge_slot_uncertain")
                        return "uncertain", None
                    # Keep the prepared claim and slot as evidence. Reconciliation
                    # independently checks GitHub and the pre-assignment history.
                    self._assign(iid, unassign=True)
                    return "superseded", None
                # Only _recover_unassigned can retire a proven absent claim.
                # A new but ambiguous history must never authorize reassignment.
                self._blocked_handoff(item, "uncertain_assignment")
                return "uncertain", None
            claim = dict(claim, misses=misses)
            self._set_meta(iid, "mtw_native_claim", compact_json(claim))
            self.report["waiting"] += 1
            return "uncertain", None

        raw_run = next((r for r in runs if r.get("id") == claim.get("run_id")), None)
        if not raw_run:
            self._block(iid, f"missing_claimed_run:{claim.get('run_id')}")
            self._notify_system_block(
                iid,
                f"missing_claimed_run:{claim.get('run_id')}",
                issue=item,
                agent_id=claim.get("agent"),
                details=[f"工单声明的 Run `{claim.get('run_id')}` 未在平台历史中找到。"],
            )
            return "uncertain", None
        if (raw_run.get("agent_id") != claim["agent"] or not claim.get("ticket")
                or claim["ticket"] != issue_meta(item).get("mtw_ticket")):
            self._blocked_handoff(item, "terminal_claim_mismatch")
            return "uncertain", None
        run, earlier = resolve_claim_run_chain(claim["run_id"], claim["agent"], runs)
        if not run:
            self._blocked_handoff(item, "ambiguous_retry_run")
            return "uncertain", None
        if run["id"] != claim["run_id"] and not self._check_control_safe_for_write():
            prior_list = list(claim.get("prior_run_ids") or [])
            updated_prior = list(dict.fromkeys([*prior_list, *earlier]))
            claim["run_id"] = run["id"]
            claim["prior_run_ids"] = updated_prior
            self._set_issue_meta_resilient(item, "mtw_native_claim", compact_json(claim))
        if run.get("status") not in RUN_TERMINAL:
            self.report["waiting"] += 1
            return "active", run
        return "terminal", run

    def _has_inflight_merge_request(self, meta, ticket):
        req = meta.get("mtw_merge_request", "")
        return bool(ticket and isinstance(req, str) and req.startswith(ticket + "|"))

    def _resolve_interrupted_merge(self, item, claim, run, reason):
        state = dispatch_recovery.observe_requested_merge(self, item, claim, run)
        ticket = claim["ticket"]
        if state == "changed":
            self.report["waiting"] += 1
            return
        if state in ("open", "unavailable"):
            now = int(self.io.now().timestamp())
            since = self._observation_since(item, "merge_slot_uncertain", ticket, now)
            if since is None or now - since < MERGE_OBSERVATION_SECONDS:
                return self._wait_for_evidence(item, "merge_slot_uncertain", scope=ticket)
        if state != "merged":
            return self._escalate_human(item, reason, ticket=ticket, consume=True)
        self._note("observed_completed_merge", issue=item["id"])
        return self._complete_handoff(item, ticket=ticket, next_status="in_review", unassign=True,
                                      extra_meta={"mtw_native_wait": "merge", "mtw_native_retries": "0"})

    def _handle_quota(self, item, claim, run):
        ticket = claim["ticket"]
        agent_id = claim["agent"]
        run_runtime = run.get("runtime_id")
        current_runtime = self._worker_runtime_id(agent_id)
        if run_runtime and current_runtime and run_runtime != current_runtime:
            self._note(
                "quota_cooldown_skipped_runtime_changed",
                agent=agent_id,
                issue=item["id"],
                run_id=run["id"],
                run_runtime=run_runtime,
                current_runtime=current_runtime,
            )
        else:
            until_ts, until_utc = next_quota_reset_unix(self.io.now())
            self._set_cooldown(
                agent_id, until_ts, until_utc, "quota",
                run_id=run["id"], issue_id=item["id"], runtime_id=current_runtime or run_runtime or "",
            )
        if self._has_inflight_merge_request(issue_meta(item), ticket):
            return self._resolve_interrupted_merge(item, claim, run, f"merge_request_outcome_unknown:{run['id']}")
        self._release_merge_slot_if_held(ticket)
        retry = self.runtime_home and self.mode == "dev"
        stage = claim.get("stage")
        resume = retry and stage == "mtw:verify:stage-1"
        self._complete_handoff(item, ticket=ticket, next_status="in_review" if stage else "todo",
                               unassign=True, extra_meta={"mtw_quota_ticket": ticket} if resume else None)
        return self._released_retry(item, claim, run, "quota")

    def _released_retry(self, item, claim, run, reason):
        """Only requeue a confirmed release. The ordinary lane selects the spare."""
        stage, ticket = claim.get("stage"), claim["ticket"]
        if (self.runtime_home and not self.dry_run and stage not in ("mtw:verify:ci", PR_MERGE_STAGE)
                and self._maintenance != "handoff-only"):
            fresh = self._get_issue(item["id"])
            current = issue_meta(fresh)
            if is_explore_labels(issue_labels(fresh)):
                eligible = ((self.mode in ("qa", "qa_handoff") or (self.mode == "dev" and self.unified_intake))
                            and fresh.get("project_id") == self.project and current.get("mtw_native_scope") == self.scope
                            and fresh.get("description") == item.get("description")
                            and not issue_labels(fresh) & (self.excluded_labels | {NEED_HUMAN_LABEL, CONTROL_LABEL})
                            and rsi_queue.PENDING not in current and not self._qa_repair_pending(fresh))
            else:
                eligible = self.mode == "dev" and self._is_dev_lane_issue(fresh)
            if (eligible and not fresh.get("assignee_id") and not fresh.get("blocked_count")
                    and fresh.get("status") == ("in_review" if stage else "todo")
                    and current.get("mtw_ticket") == current.get("mtw_consumed") == ticket
                    and not current.get("mtw_native_handoff") and issue_labels(fresh) == issue_labels(item)
                    and (not stage or current.get(POLICY["stage_inputs"][stage]) == claim.get("input"))):
                self._note(reason + "_requeue", issue=item["id"], previous_run=run["id"])
                return fresh

    def _terminal_snapshot(self, item, claim, run):
        """An issue list can predate a worker report even after the Run is terminal."""
        meta = issue_meta(item)
        ticket = claim["ticket"]
        reported = str(meta.get("mtw_result", "")).startswith(ticket + ":")
        # A description hydration may already have cached the same stale issue.
        with multica_api.uncached_reads():
            fresh = self._get_issue(item["id"])
        current = issue_meta(fresh)
        owner = parse_json_str(current.get("mtw_native_claim"))
        # A previous pass may have prepared this retry before losing the
        # mtw_consumed write. Only replay the same, unchanged retry intent.
        marker = current.get("mtw_native_handoff")
        if reported:
            # A reported result does not establish that we still own this
            # ticket. A replacement Run or a newly blocked issue wins.
            if (current.get("mtw_result") != meta.get("mtw_result")
                    or marker != meta.get("mtw_native_handoff")):
                self.report["waiting"] += 1
                return None
        elif marker is not None:
            plan = parse_json_str(marker)
            if (marker != meta.get("mtw_native_handoff") or not isinstance(plan, dict)
                    or plan.get("phase") != "prepared" or plan.get("already_consumed")
                    or plan.get("ticket") != ticket or plan.get("owner") != claim["agent"]
                    or plan.get("original_status") != item.get("status")
                    or plan.get("next_status") != ("in_review" if claim.get("stage") else "todo")
                    or plan.get("result") != current.get("mtw_result")
                    or plan.get("add_labels") or plan.get("remove_labels") or plan.get("next_key")):
                self.report["waiting"] += 1
                return None
        if (fresh.get("id") != item["id"] or fresh.get("project_id") != self.project
                or fresh.get("status") != item.get("status") or fresh.get("status") == "blocked"
                or fresh.get("blocked_count") or fresh.get("assignee_type") == "member"
                or any(fresh.get(k) != item.get(k) for k in ("creator_id", "creator_type", "requester_id"))
                or fresh.get("assignee_id") != claim["agent"] or issue_labels(fresh) != issue_labels(item)
                or current.get("mtw_native_scope") != meta.get("mtw_native_scope")
                or current.get("mtw_ticket") != ticket or current.get("mtw_consumed") == ticket
                or not isinstance(owner, dict)
                or owner.get("run_id") != run["id"]
                or any(owner.get(k) != claim.get(k) for k in ("ticket", "agent", "role", "stage", "input"))):
            self.report["waiting"] += 1
            return None
        return fresh

    def _handle_terminal_without_result(self, item, claim, run):
        iid = item["id"]
        meta = issue_meta(item)
        now = self.io.now()
        ticket = claim["ticket"]
        if self._has_inflight_merge_request(meta, ticket):
            return self._resolve_interrupted_merge(item, claim, run, f"merge_request_outcome_unknown:{run['id']}")

        if run.get("status") == "completed" and not str(meta.get("mtw_result", "")).startswith(ticket + ":"):
            done_at = parse_iso(run.get("completed_at"))
            if done_at and (now - done_at).total_seconds() < POLICY["missing_report_grace_seconds"]:
                self.report["waiting"] += 1
                return

        self._release_merge_slot_if_held(ticket)
        # Infrastructure retry (deduped by distinct terminal run_id)
        retries = int(meta.get("mtw_native_retries") or "0")
        resumed = meta.get(technical_handoff.RESUMED)
        same_delivery = (claim.get("stage") == technical_handoff.DELIVER and valid_sha(resumed)
                         and str(meta.get("mtw_delivery", "")).endswith(":" + resumed))
        if (not same_delivery and retries >= POLICY["infrastructure_retry_budget"]
                and meta.get("mtw_native_retry_run") != run["id"]):
            # A different Run after exhaustion requires a new admission following release.
            retries = 0
        pending = parse_json_str(meta.get("mtw_native_handoff"))
        count_written = (isinstance(pending, dict) and pending.get("ticket") == ticket
                         and pending.get("phase") == "prepared" and pending.get("owner") == claim["agent"]
                         and pending.get("retry_run") == run["id"] and pending.get("retry_count") == str(retries))
        if meta.get("mtw_native_retry_run") != run["id"] and not count_written:
            retries += 1
        # Back off the failing worker, not every eligible spare. Only keep the
        # conservative 45m delay when delivery or merge may have started writing.
        stage = claim.get("stage")
        deliv_meta = str(meta.get("mtw_delivery", ""))
        deliv_parts = deliv_meta.split(":")
        deliv_unrecoverable = (
            deliv_meta.startswith(ticket + ":")
            and not (len(deliv_parts) == 3 and valid_sha(deliv_parts[2]))
        )
        deliver_started = (
            stage == "mtw:verify:deliver"
            and (
                deliv_unrecoverable
                or str(meta.get("mtw_published", "")).startswith(ticket + ":")
            )
        )
        merge_started = (
            stage in ("mtw:verify:ci", PR_MERGE_STAGE)
            and self._has_inflight_merge_request(meta, ticket)
        )
        fast = self.runtime_home and not deliver_started and not merge_started
        pre_start_failed = (
            run.get("status") == "failed"
            and not run.get("started_at")
            and str(run.get("failure_reason") or "").strip().lower() in (
                "environment_prepare_failed",
                "agent_error.provider_network",
            )
        )
        delay = POLICY["retry_cooldown_seconds"]
        if fast and retries < POLICY["infrastructure_retry_budget"]:
            if pre_start_failed:
                delay = min(delay, 60 if retries <= 1 else 180)
                if (self._observations is not None and not self.dry_run and not self.config.get("model_trial")
                        and not claim.get("stage") and claim.get("role") in ("dev", "testcase", "scan")
                        and run.get("runtime_id") and run["runtime_id"] == self._worker_runtime_id(claim["agent"])
                        and run.get("workspace_id") == self.workspace and run.get("issue_id") == iid
                        and run.get("agent_id") == claim["agent"] and not ticket_actions(meta, ticket)
                        and not self._cooldown_until(claim["agent"], run["runtime_id"], int(now.timestamp()))
                        and BOT_PAUSE_PREFIX + claim["agent"] not in self._control_meta):
                    category = "network" if run["failure_reason"] == "agent_error.provider_network" else "environment"
                    group = dispatch_feedback.retry_key(claim["role"], stage, claim["agent"], run["runtime_id"], category)
                    paced = min(POLICY["retry_cooldown_seconds"], dispatch_feedback.delay(self._tuning_rules(), group, delay))
                    self._retry_tags[iid, ticket] = dict(pace_key=group, pace="extended" if paced > delay else "standard")
                    delay = paced
            else:
                # Leave a 2-minute cron-phase margin so a 5m/10m backoff does not
                # land right after the next */5 scheduled pass and slip by another 5 minutes.
                target = max(60, DEV_INTERVAL_MINUTES * 60 * max(1, retries) - 120)
                delay = min(delay, target)
        until_dt = now + timedelta(seconds=delay)
        until_ts = int(until_dt.timestamp())
        until_utc = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        current_runtime = self._worker_runtime_id(claim["agent"]) if fast and run.get("runtime_id") else None
        if fast and run.get("runtime_id") and current_runtime and run["runtime_id"] != current_runtime:
            self._note("retry_runtime_changed", issue=iid, agent=claim["agent"])
        else:
            self._set_cooldown(claim["agent"], until_ts, until_utc, "infrastructure_retry", run_id=run["id"], issue_id=iid)
        if retries >= POLICY["infrastructure_retry_budget"]:
            # An observed pushed commit can safely re-enter the normal delivery
            # checks once. Never grant a fresh retry budget to the same commit.
            sha = (technical_handoff.delivery_resume(self, item, claim)
                   if run.get("status") == "completed" else None)
            if sha:
                self._note("resume_verified_delivery", issue=iid, commit=sha)
                return self._complete_handoff(
                    item, ticket=ticket, next_status="in_review", unassign=True,
                    extra_meta={technical_handoff.RESUMED: sha, "mtw_native_retries": str(retries),
                                "mtw_native_retry_run": run["id"], "mtw_native_retry_until": str(until_ts)})
            self._set_meta(iid, "mtw_native_retries", str(retries))
            self._set_meta(iid, "mtw_native_retry_run", run["id"])
            item = dict(item, metadata=dict(meta, mtw_native_retries=str(retries), mtw_native_retry_run=run["id"]))
            self._escalate_human(item, f"infrastructure_retry_exhausted:{run['id']}", ticket=ticket, consume=True)
            return
        self._complete_handoff(
            item,
            ticket=ticket,
            next_status="in_review" if claim.get("stage") else "todo",
            unassign=True,
            extra_meta={
                "mtw_native_retries": str(retries),
                "mtw_native_retry_run": run["id"],
                "mtw_native_retry_until": "0" if fast else str(until_ts),
            },
        )
        if fast:
            return self._released_retry(item, claim, run, "infrastructure")

    # ------------------------------------------------------------------
    # GitHub read-only helpers (gh CLI)
    # ------------------------------------------------------------------
    def _read_github(self, *args, parse_json=True):
        # Only PR and ref reads enter here. Never retry an issue/merge write.
        backoffs = (0.0, 0.5, 1.5, 3.0)
        for attempt, delay in enumerate(backoffs):
            if delay > 0:
                time.sleep(delay)
            try:
                return self.io.gh(*args) if parse_json else self.io.gh(*args, parse_json=False)
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
                if attempt + 1 >= len(backoffs):
                    raise GitHubReadUnavailable("GitHub read failed") from exc

    def _with_github_evidence(self, item, action, *args):
        try:
            return action(item, *args)
        except GitHubReadUnavailable:
            self._wait_for_evidence(item, "github_read_unavailable")

    def _gh_branch_tip(self):
        ref = self._read_github("api", f"repos/{self.repo}/git/ref/heads/{quote(self.branch, safe='')}")
        sha = (ref.get("object") or {}).get("sha") if isinstance(ref, dict) else None
        if not valid_sha(sha):
            raise GitHubReadUnavailable("Invalid target branch tip SHA from GitHub")
        return sha

    def _gh_compare_data(self, base_sha, head_sha):
        gh_cache = getattr(self, "_gh_cache", None)
        cmp_key = ("compare", base_sha, head_sha)
        if gh_cache is not None and cmp_key in gh_cache:
            return gh_cache[cmp_key]
        cmp_data = self._read_github("api", f"repos/{self.repo}/compare/{base_sha}...{head_sha}")
        if (gh_cache is not None and valid_sha(base_sha) and valid_sha(head_sha) and isinstance(cmp_data, dict)
                and cmp_data.get("status") in ("ahead", "behind", "diverged", "identical")):
            gh_cache[cmp_key] = cmp_data
        return cmp_data

    def _gh_is_ancestor(self, base_sha, head_sha):
        if base_sha == head_sha:
            return True
        gh_cache = getattr(self, "_gh_cache", None)
        key = ("ancestor", base_sha, head_sha)
        if gh_cache is not None and key in gh_cache:
            return gh_cache[key]
        cmp_data = self._gh_compare_data(base_sha, head_sha)
        result = comparison_is_ancestor(cmp_data)
        if gh_cache is not None and valid_sha(base_sha) and valid_sha(head_sha):
            gh_cache[key] = result
        return result

    def _gh_pr_view(self, pr_num):
        gh_cache = getattr(self, "_gh_cache", None)
        key = ("pr_view", int(pr_num) if str(pr_num).isdigit() else pr_num)
        if gh_cache is not None and key in gh_cache:
            return copy.deepcopy(gh_cache[key])
        data = self._read_github(
            "pr", "view", str(pr_num),
            "--repo", self.repo,
            "--json", "number,state,isDraft,baseRefName,headRefName,headRefOid,mergeable,mergeStateStatus,mergeCommit,isCrossRepository",
        )
        if gh_cache is not None and isinstance(data, dict) and data.get("state"):
            gh_cache[key] = copy.deepcopy(data)
        return data

    def _gh_pr_checks(self, pr_num):
        if self.ci_policy["ci_mode"] == "verify-only":
            return []
        args = ["pr", "checks", str(pr_num), "--repo", self.repo, "--json", "name,state,workflow,event,link"]
        if self.ci_policy["ci_mode"] == "strict":
            args.append("--required")
        return self._read_github(*args)

    def _gh_strict_branch_protected(self):
        if self.ci_policy["ci_mode"] != "strict":
            return False
        if "strict_protected" not in self._gh_cache:
            prot = self._read_github("api", f"repos/{self.repo}/branches/{quote(self.branch, safe='')}/protection")
            rsc = prot.get("required_status_checks") if isinstance(prot, dict) else None
            self._gh_cache["strict_protected"] = bool(
                isinstance(rsc, dict) and rsc.get("strict") is True and (rsc.get("contexts") or rsc.get("checks"))
            )
        return self._gh_cache["strict_protected"]

    def _gh_commit(self, sha):
        key = ("commit", sha)
        if key not in self._gh_cache:
            self._gh_cache[key] = self._read_github("api", f"repos/{self.repo}/git/commits/{sha}")
        return self._gh_cache[key]

    def _gh_commit_tree(self, sha):
        try:
            data = self._gh_commit(sha)
        except AssertionError:
            return None
        return self._commit_tree_id(data, sha)

    @staticmethod
    def _commit_tree_id(data, sha):
        if not isinstance(data, dict) or data.get("sha") != sha or not isinstance(data.get("tree"), dict):
            return None
        tree_sha = data["tree"].get("sha")
        return tree_sha if valid_sha(tree_sha) and len(tree_sha) == len(sha) else None

    def _gh_tree_entries(self, sha):
        """Read one complete directory. Include modes, symlinks and submodules."""
        data = self._read_github("api", f"repos/{self.repo}/git/trees/{sha}")
        if (not isinstance(data, dict) or data.get("sha") != sha or data.get("truncated") is not False
                or not isinstance(data.get("tree"), list)):
            raise ValueError("Incomplete Git tree")
        entries = {}
        for row in data["tree"]:
            if not isinstance(row, dict):
                raise ValueError("Invalid tree entry")
            name, kind, mode, oid = (row.get(k) for k in ("path", "type", "mode", "sha"))
            if (not isinstance(name, str) or not name or "/" in name or name in entries or "\ufffd" in name
                    or kind not in ("tree", "blob", "commit") or not isinstance(mode, str) or not mode
                    or not valid_sha(oid) or len(oid) != len(sha)):
                raise ValueError("Invalid tree entry")
            entries[name] = (kind, mode, oid)
        return entries

    def _gh_merge_file_overlap(self, base, commit, commit_tree, merged_tree, parents):
        """Compare both sides against BASE, never against a later branch tip."""
        if not isinstance(parents, list) or len(parents) not in (1, 2):
            raise ValueError("Unknown merge parents")
        ids = [p.get("sha") if isinstance(p, dict) else None for p in parents]
        target = ids[0]  # first parent for a merge, sole parent for a squash
        if (not valid_sha(target) or len(target) != len(base) or target == commit
                or (len(ids) == 2 and ids[1] != commit)):
            raise ValueError("Unverified merge parents")

        # Only immutable GitHub reads run in parallel. Claims and writes stay serial.
        with ThreadPoolExecutor(max_workers=4) as reads:
            ancestors = [reads.submit(self._gh_is_ancestor, base, sha) for sha in (commit, target)]
            base_tree, target_tree = reads.map(self._gh_commit_tree, (base, target))
            if not all(check.result() for check in ancestors):
                raise ValueError("Unverified merge ancestry")
            if not base_tree or not target_tree:
                raise ValueError("Missing merge input tree")
            return self._compare_merge_trees(reads, base_tree, commit_tree, target_tree, merged_tree)

    def _compare_merge_trees(self, reads, base_tree, commit_tree, target_tree, merged_tree):
        # Equal tree IDs prove whole directories unchanged. Descend only when
        # both sides changed that directory. A rename touches both paths.
        cache = {None: {}}
        pending = [(base_tree, commit_tree, target_tree, merged_tree)]
        while pending:
            trees = pending.pop()
            missing = list(dict.fromkeys(sha for sha in trees if sha not in cache))
            cache.update(zip(missing, reads.map(self._gh_tree_entries, missing)))
            original, ours, theirs, merged = (cache[sha] for sha in trees)
            for name in original.keys() | ours.keys() | theirs.keys() | merged.keys():
                before, left, right, actual = (d.get(name) for d in (original, ours, theirs, merged))
                if left == before or right == before:
                    # A merge-only edit or dropped change also needs stage-2.
                    if actual != (right if left == before else left):
                        return True
                elif all(e is None or e[0] == "tree" for e in (before, left, right, actual)):
                    pending.append(tuple(e[2] if e else None for e in (before, left, right, actual)))
                else:
                    return True
        return False

    def _gh_compare_paths(self, base_sha, head_sha):
        """Return changed paths (including rename sources) when head_sha is strictly ahead of base_sha."""
        if base_sha == head_sha:
            return []
        try:
            cmp_data = self._gh_compare_data(base_sha, head_sha)
        except (AssertionError, GitHubReadUnavailable):
            return None
        if not isinstance(cmp_data, dict) or cmp_data.get("status") != "ahead":
            return None
        files = cmp_data.get("files")
        if not isinstance(files, list) or not 0 < len(files) < 300:
            return None
        paths = []
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
                return None
            paths.append(entry["filename"])
            prev = entry.get("previous_filename")
            if isinstance(prev, str) and prev:
                paths.append(prev)
        return paths

    def _gh_diff_is_metadata_only(self, base_sha, head_sha):
        """Return True when head_sha advances ahead of base_sha touching only .mtw/ files."""
        if base_sha == head_sha:
            return True
        paths = self._gh_compare_paths(base_sha, head_sha)
        if not paths:
            return False
        return is_metadata_only_paths(paths)

    def _gh_diff_is_safe_stage2_drift(self, base_sha, head_sha, *, pr_base=None, pr_commit=None):
        """Return True when stage-2 target drift only touches .mtw/ or files disjoint from the PR."""
        if base_sha == head_sha:
            return True
        drift_paths = self._gh_compare_paths(base_sha, head_sha)
        if not drift_paths:
            return False
        if is_metadata_only_paths(drift_paths):
            return True
        if not valid_sha(pr_base) or not valid_sha(pr_commit):
            return False
        pr_paths = self._gh_compare_paths(pr_base, pr_commit)
        return is_disjoint_drift_paths(pr_paths, drift_paths)

    def _gh_read_file_at_sha(self, sha, path):
        gh_cache = getattr(self, "_gh_cache", None)
        cache_key = ("file_at_sha", sha, path)
        if gh_cache is not None and valid_sha(sha) and cache_key in gh_cache:
            return copy.deepcopy(gh_cache[cache_key])
        endpoint = f"repos/{self.repo}/contents/{quote(path, safe='/')}?ref={sha}"
        for attempt in range(4):
            try:
                data = self.io.gh("api", endpoint)
                break
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                if attempt == 3 or (not isinstance(exc, subprocess.TimeoutExpired)
                                    and not multica_api.is_transient_transport_error(str(exc))):
                    raise
                time.sleep((0.3, 1.0, 2.5)[attempt])
        if not isinstance(data, dict) or data.get("type") != "file" or not isinstance(data.get("content"), str):
            raise ValueError(f"Not a regular file at {sha}:{path}")
        raw = base64.b64decode(data["content"].encode("ascii")).decode("utf-8")
        parsed = json.loads(raw, object_pairs_hook=unique_keys)
        if gh_cache is not None and valid_sha(sha):
            gh_cache[cache_key] = copy.deepcopy(parsed)
        return parsed

    # ------------------------------------------------------------------
    # DEV lane (Bug / Feature / Optimization / CI-repair / PR merge)
    # ------------------------------------------------------------------
    def _is_dev_lane_issue(self, item):
        labels_set = issue_labels(item)
        if item.get("status") == "blocked" or (item.get("assignee_id") and item.get("assignee_type") == "member"):
            return False
        if CONTROL_LABEL in labels_set or is_explore_labels(labels_set):
            return False
        if NEED_HUMAN_LABEL in labels_set or item.get("blocked_count") or rsi_queue.PENDING in issue_meta(item):
            return False
        if item.get("assignee_id") is None and (labels_set & self.excluded_labels):
            return False
        meta = issue_meta(item)
        if meta.get("mtw_native_scope") != self.scope:
            return False
        if external_intake.KEY in meta:
            return bool(external_intake.signed_by(self.io.cli, item, self.scope, self.project, self.issue_origin_ids))
        if work_item_source_valid(item, self.qa_origin_ids, self.issue_origin_ids, self.scope, self.project, self.test_origin_ids, self.verify_origin_ids):
            return True
        if (labels_set & TYPE_LABELS) == {CI_REPAIR_LABEL} and not (labels_set & SOURCE_LABELS):
            if item.get("creator_type") == "agent" and item.get("creator_id") == self.dispatcher_id:
                return parse_json_str(meta.get("mtw_ci_origin")) is not None
        if PR_MERGE_LABEL in labels_set:
            self._ensure_description(item)
            if pr_merge_request_valid(
                item,
                tech_lead_id=self.tech_lead,
                scope=self.scope,
                project=self.project,
                repository=self.repository,
                branch=self.branch,
            ):
                return True
        return False

    def _validate_dev_evidence(self, item, role, result, ticket, stage, *, claim=None):
        meta = issue_meta(item)
        labels_set = issue_labels(item)
        if role in ("dev", "testcase") and result == "review":
            cand = meta.get("mtw_candidate", "")
            parsed = parse_candidate(cand)
            if not parsed or parsed["dev_ticket"] != ticket:
                return None, "invalid_candidate_evidence"
            return cand, None
        if role == "testcase" and result == "intake":
            if TESTCASE_LABEL not in labels_set:
                return None, "testcase_intake_disallowed_type"
            reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
            if not reqs or reqs.get("ticket") != ticket:
                return None, "invalid_intake_requests"
            return meta.get("mtw_intake_requests", ""), None
        if role == "issue" and result == "done" and stage == INTAKE_STAGE:
            reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
            expected_ids = {entry["id"] for entry in reqs["items"]} if reqs else None
            receipt = parse_intake_receipt(
                meta.get("mtw_intake_receipt"),
                expected_ticket=ticket,
                expected_ids=expected_ids,
            )
            if not reqs or not receipt or (claim and "input" in claim and claim["input"] != meta.get("mtw_intake_requests")):
                return None, "invalid_intake_receipt"
            return meta.get("mtw_intake_receipt", ""), None
        if role == "scan" and result == "verify":
            if CATALOG_LABEL not in labels_set:
                return None, "scan_verify_disallowed_type"
            cand = meta.get("mtw_candidate", "")
            parsed = parse_candidate(cand)
            if not parsed or parsed["dev_ticket"] != ticket:
                return None, "invalid_candidate_evidence"
            return cand, None
        if role == "review" and result == "approved":
            reviewed = meta.get("mtw_reviewed", "")
            candidate = meta.get("mtw_candidate")
            if (not candidate or reviewed != meta.get("mtw_review_input") or reviewed != f"{ticket}:{candidate}"
                    or (claim and claim.get("input") != candidate)):
                return None, "invalid_review_evidence"
            return reviewed, None
        if role == "verify" and result == "tested":
            tested = meta.get("mtw_tested", "")
            if not tested.startswith(ticket + ":"):
                return None, "invalid_tested_evidence"
            return tested, None
        if role == "verify" and result == "published":
            published = meta.get("mtw_published", "")
            pr_str = meta.get("mtw_pr", "")
            remote = meta.get("mtw_remote", "")
            tested = meta.get("mtw_tested", "")
            parts = published.split(":", 3)
            try:
                ws = parse_json_str(meta.get("mtw_issue_workspace"))
                if not isinstance(ws, dict) or remote != workspace_names(item, ws)["remote"]:
                    return None, "invalid_published_evidence"
            except ValueError:
                return None, "invalid_published_evidence"
            if (
                len(parts) != 4
                or parts[0] != ticket
                or parts[1] != pr_str
                or not pr_str.isdigit()
                or not valid_sha(parts[2])
                or not tested
                or parts[3] != tested
                or (isinstance(claim, dict) and claim.get("input") and tested != claim["input"])
            ):
                return None, "invalid_published_evidence"
            v_ticket = tested.split(":", 1)[0]
            if meta.get("mtw_delivery") and meta["mtw_delivery"] != f"{ticket}:{v_ticket}:{parts[2]}":
                return None, "delivery_record_mismatch"
            pr = self._gh_pr_view(int(pr_str))
            if (
                not isinstance(pr, dict)
                or pr.get("isDraft")
                or pr.get("isCrossRepository")
                or pr.get("baseRefName") != self.branch
                or pr.get("headRefName") != remote
                or pr.get("headRefOid") != parts[2]
                or pr.get("state") not in ("OPEN", "MERGED")
            ):
                return None, "published_pr_mismatch"
            cand_parts = meta.get("mtw_candidate", "").split(":")
            cand_tree = cand_parts[5] if len(cand_parts) == 6 and valid_sha(cand_parts[5]) else None
            if cand_tree:
                commit_tree = self._gh_commit_tree(parts[2])
                if commit_tree and commit_tree != cand_tree:
                    return None, "published_commit_tree_mismatch"
            return published, None
        if role == "verify" and result == "merged" and stage == PR_MERGE_STAGE:
            req = parse_pr_request(self._ensure_description(item))
            if not req:
                return None, "invalid_pr_request"
            pr_num = int(req["number"])
            merged_meta = meta.get("mtw_merged", "")
            mparts = merged_meta.split(":")
            if len(mparts) != 2 or mparts[0] != str(pr_num) or not valid_sha(mparts[1]):
                return None, "invalid_pr_merged_evidence"
            merged_sha = mparts[1]
            pr = self._gh_pr_view(pr_num)
            tip = self._gh_branch_tip()
            if (
                not isinstance(pr, dict)
                or pr.get("state") != "MERGED"
                or pr.get("isCrossRepository")
                or pr.get("baseRefName") != self.branch
                or pr.get("headRefOid") != req["head"]
                or (pr.get("mergeCommit") or {}).get("oid") != merged_sha
                or not self._gh_is_ancestor(merged_sha, tip)
            ):
                return None, "pr_merged_verification_failed"
            rows = self._gh_pr_checks(pr_num)
            protected = self._gh_strict_branch_protected()
            ci_res = ci_decision(self.ci_policy, rows, current=True, protected=protected)
            if ci_res in ("retry", "awaiting_ci"):
                return None, "github_check_pending"
            if ci_res == "human" and self._checks_registering(item, rows, pr_num, req["head"], protected):
                return None, "github_checks_registering"
            if ci_res not in ("pass", "not_requested"):
                return None, "pr_merged_ci_failed"
            return merged_meta, None
        if role == "verify" and result == "passed" and stage == "mtw:verify:stage-2":
            verified = meta.get("mtw_verified", "")
            merged_meta = meta.get("mtw_merged", "")
            parts = verified.split(":")
            if len(parts) != 7 or parts[0] != ticket or parts[5] != "2":
                return None, "invalid_verified_evidence"
            pr_str, merged_sha, tip_sha, tree_sha, tested_shas = parts[1], parts[2], parts[3], parts[4], parts[6]
            if merged_meta != f"{pr_str}:{merged_sha}" or not all(valid_sha(s) for s in (merged_sha, tip_sha, tree_sha)):
                return None, "invalid_merged_or_sha"
            tested_list = tested_shas.split(",")
            pub = stage2.publication(dict(meta=meta, claim=claim or {}, stage=stage,
                                          work_type=CATALOG_LABEL if CATALOG_LABEL in labels_set else None))
            if not pub or len(tested_list) != len(set(tested_list)):
                return None, "invalid_verified_evidence"
            pr_commit = pub["commit"]
            pr_base = pub["tested"]["candidate"]["base"]
            expected_shas = list(dict.fromkeys([merged_sha, tip_sha]))
            if tested_list != expected_shas:
                safe_single = (
                    merged_sha != tip_sha
                    and tested_list == [merged_sha]
                    and self._gh_diff_is_safe_stage2_drift(merged_sha, tip_sha, pr_base=pr_base, pr_commit=pr_commit)
                )
                safe_prev_tip = (
                    len(tested_list) == 2
                    and tested_list[0] == merged_sha
                    and valid_sha(tested_list[1])
                    and self._gh_is_ancestor(merged_sha, tested_list[1])
                    and self._gh_diff_is_safe_stage2_drift(tested_list[1], tip_sha, pr_base=pr_base, pr_commit=pr_commit)
                )
                if not (safe_single or safe_prev_tip):
                    return None, "incomplete_stage2_shas"
            live_tip = self._gh_branch_tip()
            if live_tip != tip_sha and not self._gh_diff_is_safe_stage2_drift(
                tip_sha, live_tip, pr_base=pr_base, pr_commit=pr_commit
            ):
                return None, "tip_moved_reverify"
            return verified, None
        return "", None

    def _release_merge_slot_if_held(self, ticket):
        raw = self._control_meta.get(MERGE_SLOT_KEY)
        if not raw:
            return
        slot = parse_json_str(raw)
        if isinstance(slot, dict) and slot.get("ticket") == ticket and slot.get("scope") == self.scope:
            self._delete_meta(self.control_id, MERGE_SLOT_KEY)

    def _environment_retry(self, item, claim, run):
        """One ordinary infrastructure retry when no RSI service can diagnose a local failure."""
        meta = issue_meta(item)
        role, ticket = claim["role"], claim["ticket"]
        qa = role == "qa"
        action, other = ("mtw_qa_action", "mtw_human_action") if qa else ("mtw_human_action", "mtw_qa_action")
        if (not self.runtime_home or self.dry_run or self._maintenance or not rsi_queue.allowed(self, item["id"])
                or role not in ("dev", "review", "scan", "testcase", "qa", "verify")
                or meta.get(action) != ticket + ":environment" or meta.get("mtw_result") != ticket + ":human"
                or meta.get("mtw_native_retries", "0") != "0"
                or {"mtw_intake_requests", other, "mtw_delivery", "mtw_native_wait", "mtw_native_deploy_wait",
                    "mtw_qa_retry", qa_paths.RESUME_KEY} & meta.keys()
                or claim.get("state") != "assigned" or claim.get("run_id") != run.get("id")
                or run.get("status") != "completed" or run.get("agent_id") != claim["agent"]):
            return False
        if qa:
            # Guest checks have no account or generated assets to transfer.
            # Authenticated and isolated sessions retain their own recovery protocol.
            path = qa_paths.read_marker(item)
            if ((self.repository, self.branch) != qa_paths.DOKI or not is_explore_labels(issue_labels(item))
                    or not path or path["profile"] != "guest" or path.get("requires")
                    or claim.get("isolated_case") or claim.get("qa_paths") != 1 or self._qa_repair_pending(item)):
                return False
        parsed = parse_ticket(ticket)
        stage = {"review": "mtw:review:pending", "verify": "mtw:verify:stage-1"}.get(role)
        if role == "verify" and not stage_one_environment_stop(meta, claim):
            return False
        if "mtw_issue_workspace" in meta:
            ws = parse_json_str(meta["mtw_issue_workspace"])
            if (not isinstance(ws, dict) or ws.get("state") != "ready"
                    or ws.get("scope") != self.scope or ws.get("issue") != item["id"]):
                return False
        if (not parsed or parsed["agent"] != claim["agent"] or parsed["role"] != role
                or item["status"] != ("in_review" if stage else "in_progress")
                or claim.get("stage") != stage or (issue_labels(item) & STAGE_LABELS) != ({stage} if stage else set())
                or (stage and (not claim.get("input") or claim["input"] != meta.get(POLICY["stage_inputs"][stage])))):
            return False
        notice = dict(consume=True, ticket=ticket, reason="qa_reported_human" if qa else "worker_reported_human:" + role)
        return rsi_queue.eligible(self, item, notice) and not rsi_queue.available(self)

    def _retry_environment_if_current(self, item, claim, run):
        with multica_api.uncached_reads():
            if (self._check_control_safe_for_write() or self._maintenance or not rsi_queue.allowed(self, item["id"])
                    or self._issue_runs(item["id"], active=True)
                    or not self._handoff_current(item, item["status"], claim["agent"])):
                self.report["waiting"] += 1
                return
        self._note("retry_environment", issue=item["id"], previous_run=run["id"])
        return self._handle_terminal_without_result(item, claim, run)

    def _process_dev_handoff(self, item, claim, run):
        meta = issue_meta(item)
        labels_set = issue_labels(item)
        ticket = claim["ticket"]
        role = claim["role"]
        stage = claim.get("stage")
        result = terminal_result(ticket, meta.get("mtw_result"), run, meta=meta)
        if self.runtime_home and self.config.get("model_trial") and not self.dry_run:
            from model_trial import record
            try:
                record(self.runtime_home, self.config["model_trial"], item, claim, run, result)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self._note("trial_record_unavailable", issue=item["id"])
        if stage == "mtw:verify:stage-1" and result != "quota":
            reason = self._verification_blocker(item)
            if reason:
                if reason != "ci_origin_unverified" and not self._issue_runs(item["id"], active=True):
                    fresh = self._get_issue(item["id"])
                    if (fresh.get("project_id") == self.project and fresh.get("status") == "in_review"
                            and fresh.get("assignee_id") == claim["agent"] and issue_meta(fresh) == meta
                            and issue_labels(fresh) == labels_set and self._is_dev_lane_issue(fresh)):
                        self._escalate_human(fresh, reason, ticket=ticket, consume=True)
                return
        if result is None:
            return self._handle_terminal_without_result(item, claim, run)

        self.report["unconsumed_handoffs"] += 1
        attempts = parse_attempt(labels_set)
        # A rejection may have added its new attempt label before mtw_consumed was written.
        pending = parse_json_str(meta.get("mtw_native_handoff"))
        if (attempts and isinstance(pending, dict) and pending.get("ticket") == ticket
                and pending.get("phase") == "prepared" and pending.get("owner") == claim["agent"]
                and isinstance(pending.get("add_labels"), list)
                and f"mtw:attempt:{attempts}" in pending["add_labels"]):
            attempts -= 1

        if result == "quota":
            return self._handle_quota(item, claim, run)

        if result == "human":
            if self._has_inflight_merge_request(meta, ticket):
                return self._resolve_interrupted_merge(item, claim, run, f"worker_reported_human:{role}")
            if self._environment_retry(item, claim, run):
                return self._retry_environment_if_current(item, claim, run)
            self._release_merge_slot_if_held(ticket)
            self._escalate_human(item, f"worker_reported_human:{role}", ticket=ticket, consume=True)
            return

        if result == "retry":
            if execution_registry.blocked_handoff(item, claim, run):
                self._release_merge_slot_if_held(ticket)
                self._note("execution_environment_changed", issue=item["id"], agent=claim["agent"])
                evidence = (meta.get(POLICY["stage_inputs"].get(stage)) if stage
                            else meta.get("mtw_published") or meta.get("mtw_candidate") or "")
                return self._complete_handoff(
                    item, ticket=ticket, next_status="in_review" if stage else "todo", unassign=True,
                    next_key=f"{ticket}|{stage or ''}|{evidence}",
                )
            return self._handle_terminal_without_result(item, claim, run)

        pr_state = pr_snapshot = None
        pr_num_for_state = None
        if meta.get("mtw_pr") and meta["mtw_pr"].isdigit():
            pr_num_for_state = int(meta["mtw_pr"])
        elif stage == PR_MERGE_STAGE:
            if isinstance(claim.get("pr"), int):
                pr_num_for_state = claim["pr"]
            else:
                req = parse_pr_request(self._ensure_description(item))
                if req:
                    pr_num_for_state = int(req["number"])
        if pr_num_for_state is not None and role == "verify" and stage in (
                "mtw:verify:ci", "mtw:verify:stage-2", PR_MERGE_STAGE):
            pr_snapshot = self._gh_pr_view(pr_num_for_state)
            if not isinstance(pr_snapshot, dict) or not pr_snapshot.get("state"):
                raise GitHubReadUnavailable("Missing PR state")
            pr_state = pr_snapshot["state"]

        plan = transition(role, result, attempts, stage=stage, pr_state=pr_state, grant=attempt_grant(meta))
        if (role == "verify" and result == "awaiting_ci" and pr_state == "MERGED"
                and dispatch_recovery.merged_during_ci(self, item, claim, run, pr_snapshot)):
            if (self._check_control_safe_for_write() or self._issue_runs(item["id"], active=True)
                    or not self._handoff_current(item, "in_review", claim["agent"])):
                self.report["waiting"] += 1
                return
            self._note("observed_merge_during_ci", issue=item["id"])
            plan = dict(action="wait", wait="ci")  # Only release to ordinary read-only post-merge validation.
        if plan["action"] == "human":
            if not self._has_inflight_merge_request(meta, ticket):
                self._release_merge_slot_if_held(ticket)
            self._escalate_human(item, f"transition_human:{role}:{result}", ticket=ticket, consume=True)
            return

        ev, err = self._validate_dev_evidence(item, role, result, ticket, stage, claim=claim)
        if err == "github_checks_registering":
            return  # Already recorded with the PR number and exact head as scope.
        if err == "github_check_pending":
            self._wait_for_evidence(item, err)
            return
        if err == "tip_moved_reverify":
            return self._complete_handoff(
                item,
                ticket=ticket,
                next_status="in_review",
                add_labels=["mtw:verify:stage-2"],
                remove_labels=[s for s in STAGE_LABELS if s != "mtw:verify:stage-2"],
                next_key=f"{ticket}|mtw:verify:stage-2|{meta.get('mtw_published', '')}",
                unassign=True,
                extra_meta={"mtw_native_retries": "0"},
            )
        if err:
            if not self._has_inflight_merge_request(meta, ticket):
                self._release_merge_slot_if_held(ticket)
            self._escalate_human(item, err, ticket=ticket, consume=True)
            return

        if plan["action"] == "wait":
            wait_kind = plan["wait"]
            extra_wait_meta = {"mtw_native_retries": "0"}
            if meta.get("mtw_native_wait") != wait_kind:
                extra_wait_meta["mtw_native_wait"] = wait_kind
                self._note("healed_missing_wait_marker", issue=item["id"], wait=wait_kind)
            # Waiting for CI (or manual merge without an inflight request) must not keep holding the merge slot.
            if (pr_state == "OPEN" and not self._has_inflight_merge_request(meta, ticket)
                    and wait_kind in ("ci", "merge")):
                self._release_merge_slot_if_held(ticket)
            next_val = f"{ticket}|{stage}|{meta.get('mtw_published', '')}" if stage == "mtw:verify:ci" else None
            ready = self._complete_handoff(
                item,
                ticket=ticket,
                next_status="in_review",
                next_key=next_val,
                unassign=True,
                extra_meta=extra_wait_meta,
                clear_meta=("mtw_candidate_files",) if pr_state == "MERGED" else (),
            )
            if pr_state == "MERGED" and self._maintenance != "handoff-only":
                return ready
            return

        # Normal stage handoff or completion
        if role == "issue" and result == "done" and stage == INTAKE_STAGE and TESTCASE_LABEL in labels_set:
            after = (meta.get("mtw_intake_after") or "human").strip().lower()
            cand = meta.get("mtw_candidate", "")
            candidate = parse_candidate(cand)
            source = parse_intake_requests(meta.get("mtw_intake_requests"))
            if after == "review" and candidate and source and candidate["dev_ticket"] == source.get("ticket"):
                return self._complete_handoff(
                    item,
                    ticket=ticket,
                    next_status="in_review",
                    add_labels=["mtw:review:pending"],
                    remove_labels=[s for s in STAGE_LABELS if s != "mtw:review:pending"],
                    next_key=f"{ticket}|mtw:review:pending|{cand}",
                    unassign=True,
                    extra_meta={"mtw_native_retries": "0"},
                    clear_meta=("mtw_native_wait", "mtw_intake_after", "mtw_intake_requests", "mtw_intake_receipt"),
                )
            if after == "human" and not technical_handoff.PROTECTED.intersection(meta):
                wait = technical_handoff.dependencies(self, item, meta.get("mtw_intake_requests"),
                                                       meta.get("mtw_intake_receipt"), ticket)
                if wait:
                    self._note("wait_testcase_dependencies", issue=item["id"])
                    return self._complete_handoff(
                        item, ticket=ticket, next_status="todo", unassign=True, remove_labels=[INTAKE_STAGE],
                        extra_meta={technical_handoff.WAIT: wait, "mtw_native_retries": "0"},
                        clear_meta=("mtw_intake_after", "mtw_intake_requests", "mtw_intake_receipt", "mtw_native_wait"))
            for st_lbl in sorted(labels_set & STAGE_LABELS):
                self._remove_label(item["id"], st_lbl)
            cleared_keys = ("mtw_intake_after", "mtw_intake_requests", "mtw_intake_receipt", "mtw_native_wait")
            for k in cleared_keys:
                if k in meta:
                    self._delete_meta(item["id"], k)
            if item.get("status") != "todo":
                self._set_status(item["id"], "todo")
            if self.dry_run:
                updated_item = dict(
                    item,
                    status="todo",
                    labels=[row for row in (item.get("labels") or []) if row.get("name") not in STAGE_LABELS],
                    metadata={k: v for k, v in meta.items() if k not in cleared_keys},
                )
            else:
                updated_item = self._get_issue(item["id"])
            self._escalate_human(updated_item, "testcase_product_bug_filed", ticket=ticket, consume=True)
            return

        next_status = plan["status"]
        next_stage = plan.get("stage")
        add_labels = []
        remove_labels = [s for s in STAGE_LABELS if s != next_stage]
        if next_stage:
            add_labels.append(next_stage)
        if plan.get("add"):
            add_labels.append(plan["add"])
        if plan["attempts"] != attempts:
            remove_labels.extend([label for label in labels_set if ATTEMPT_RE.fullmatch(label)])
            add_labels.append(f"mtw:attempt:{plan['attempts']}")

        extra_meta = {"mtw_native_retries": "0"}
        next_key = None
        if next_stage:
            if role == "scan" and result == "verify" and next_stage == "mtw:verify:stage-1":
                skip_review = f"skip-review:{ev}"
                extra_meta["mtw_review_input"] = skip_review
                extra_meta["mtw_reviewed"] = skip_review
                next_key = f"{ticket}|{next_stage}|{skip_review}"
            else:
                if result == "reverify":
                    ev = meta.get("mtw_published", "")
                if next_stage == INTAKE_STAGE:
                    ev = _evidence_digest(ev)
                next_key = f"{ticket}|{next_stage}|{ev}"
        elif next_status == "todo":
            next_key = f"{ticket}||{meta.get('mtw_published') or meta.get('mtw_candidate') or ''}"

        # Release merge slot on verified completion OR confirmed non-merge bounce (outdated/reject back to todo).
        if next_status == "done" or (next_status == "todo" and pr_state != "MERGED"):
            self._release_merge_slot_if_held(ticket)

        return self._complete_handoff(
            item,
            ticket=ticket,
            next_status=next_status,
            add_labels=add_labels,
            remove_labels=remove_labels,
            next_key=next_key,
            unassign=(next_status != "done"),
            extra_meta=extra_meta,
            clear_meta=("mtw_native_wait",),
        )

    def _wait_checks(self, item, rows):
        states = {r["state"] for r in rows}
        reason = ("ci_approval_required" if "ACTION_REQUIRED" in states else
                  "ci_infrastructure" if states & {"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"}
                  else "github_check_pending")
        return self._wait_for_evidence(item, reason)

    def _observation_since(self, item, reason, scope, now):
        meta = issue_meta(item)
        mark = parse_json_str(meta.get("mtw_observation_wait"))
        if (isinstance(mark, dict) and mark.get("ticket") == meta.get("mtw_ticket")
                and mark.get("reason") == reason and mark.get("scope") == scope
                and type(mark.get("since")) is int and 0 < mark["since"] <= now):
            return mark["since"]

    def _checks_registering(self, item, rows, pr_num, head, protected):
        # The delivery ticket predates both the push and PR creation. Start the
        # grace period at the first incomplete snapshot for this specific PR head.
        if not incomplete_check_registration(self.ci_policy, rows, protected=protected):
            return False
        scope = f"{pr_num}:{head}"
        now = int(self.io.now().timestamp())
        since = self._observation_since(item, "github_check_pending", scope, now)
        if since is not None and now - since >= CHECK_REGISTRATION_SECONDS:
            return False
        self._wait_for_evidence(item, "github_check_pending", scope=scope)
        return True

    def _wait_for_evidence(self, item, reason, *, persist=True, scope=None):
        """Keep polling without releasing an uncertain merge or replaying a write.

        ``scope`` names the inputs the wait depends on; when it changes (for example the
        target branch advanced and GitHub restarted its mergeability computation) the
        timer restarts. Elapsed time alone never turns a normal wait into an alert.
        """
        self.report["waiting"] += 1
        self._block(item["id"], reason)
        meta = issue_meta(item)
        now = int(self.io.now().timestamp())
        key = "mtw_observation_wait"
        ticket = meta.get("mtw_ticket")
        since = self._observation_since(item, reason, scope, now)
        if since is None:
            if persist and not self.dry_run and self.writes < self.write_limit:
                record = dict(ticket=ticket, reason=reason, since=now)
                if scope is not None:
                    record["scope"] = scope
                try:
                    self._set_meta(item["id"], key, compact_json(record))
                except (IssueReadError, RuntimeError, OSError, subprocess.SubprocessError):
                    pass
            since = now
        if (reason == "ci_approval_required"
                or (reason == "merge_slot_uncertain" and now - since >= MERGE_OBSERVATION_SECONDS)):
            self._notify_system_block(item["id"], reason, issue=item)

    def _poll_ci_or_merge_wait(self, item, pr=None):
        """Return a ready Dev/stage-2 snapshot only when CI advances the issue."""
        iid = item["id"]
        meta = issue_meta(item)
        labels_set = issue_labels(item)
        pr_str = meta.get("mtw_pr", "")
        pub = meta.get("mtw_published", "")
        parts = pub.split(":")
        if not pr_str.isdigit() or len(parts) < 4:
            self._escalate_human(item, "incomplete_ci_published_chain")
            return
        pr_num = int(pr_str)
        commit = parts[2]
        cand = meta.get("mtw_candidate", "").split(":")
        base = cand[1] if len(cand) >= 2 and valid_sha(cand[1]) else ""
        # Older candidates have no TREE field. Never ignore a malformed one.
        if (len(cand) not in (5, 6) or not parse_ticket(cand[0]) or not valid_sha(cand[2])
                or any(value != "-" and not valid_sha(value) for value in cand[3:5])
                or (len(cand) == 6 and not valid_sha(cand[5]))):
            self._escalate_human(item, "invalid_candidate_evidence")
            return
        cand_tree = cand[5] if len(cand) == 6 else None
        if not valid_sha(base) or not valid_sha(commit):
            self._escalate_human(item, "invalid_base_or_commit_sha")
            return

        if pr is None:
            pr = self._gh_pr_view(pr_num)
        if (
            not isinstance(pr, dict)
            or pr.get("number", pr_num) != pr_num
            or pr.get("isCrossRepository")
            or pr.get("isDraft")
            or pr.get("baseRefName") != self.branch
            or (meta.get("mtw_remote") and pr.get("headRefName") != meta.get("mtw_remote"))
        ):
            if not self._has_inflight_merge_request(meta, meta.get("mtw_ticket", "")):
                self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, "pr_identity_mismatch")
            return
        pr_state = pr.get("state")
        is_protected = self._gh_strict_branch_protected()
        prefetched_checks = None
        if self.runtime_home and pr_state == "MERGED" and self.ci_policy["ci_mode"] != "verify-only":
            fetched = multica_api.parallel_reads({
                "tip": self._gh_branch_tip,
                "checks": lambda: self._gh_pr_checks(pr_num),
            })
            tip = fetched["tip"]
            prefetched_checks = fetched["checks"]
        else:
            tip = self._gh_branch_tip()
        merged_oid_pre = (pr.get("mergeCommit") or {}).get("oid") or "" if pr_state == "MERGED" else ""
        if self.runtime_home and pr_state == "MERGED" and valid_sha(merged_oid_pre):
            anc = multica_api.parallel_reads({
                "base": lambda: self._gh_is_ancestor(base, tip),
                "merged": lambda: self._gh_is_ancestor(merged_oid_pre, tip),
            })
            base_is_anc = anc["base"]
            prefetched_in_target = anc["merged"]
        else:
            base_is_anc = self._gh_is_ancestor(base, tip)
            prefetched_in_target = None

        if pr_state == "MERGED":
            merged_sha = (pr.get("mergeCommit") or {}).get("oid") or ""
            in_target = (
                prefetched_in_target
                if prefetched_in_target is not None
                else (valid_sha(merged_sha) and self._gh_is_ancestor(merged_sha, tip))
            )
            rows = prefetched_checks if prefetched_checks is not None else self._gh_pr_checks(pr_num)
            ci_res = ci_decision(self.ci_policy, rows, current=(pr.get("headRefOid") == commit), protected=is_protected)
            if ci_res == "human" and self._checks_registering(item, rows, pr_num, commit, is_protected):
                return
            if ci_res in ("retry", "awaiting_ci"):
                return self._wait_for_evidence(item, "github_check_pending")
            ci_passed = ci_res in ("pass", "not_requested")
            commit_tree = None
            merged_tree = None
            file_overlap = None
            if merged_sha != commit and in_target and ci_passed and pr.get("headRefOid") == commit:
                ct = None
                try:
                    ct = self._gh_commit_tree(commit)
                except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                    self._note("merge_evidence_unavailable", issue=iid, error=type(exc).__name__)
                if ct and cand_tree and ct != cand_tree:
                    self._escalate_human(item, "published_commit_tree_mismatch")
                    return
                if ct:
                    try:
                        data = self._gh_commit(merged_sha)
                        mt = self._commit_tree_id(data, merged_sha)
                        if not mt:
                            raise ValueError("Missing commit tree")
                        commit_tree, merged_tree = ct, mt
                    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                        self._note("merge_evidence_unavailable", issue=iid, error=type(exc).__name__)
                    else:
                        if ct != mt:
                            try:
                                file_overlap = self._gh_merge_file_overlap(base, commit, ct, mt, data.get("parents"))
                            except ValueError as exc:
                                now_ts = int(self.io.now().timestamp())
                                since = self._observation_since(item, "merge_file_evidence_pending", None, now_ts)
                                if since is not None and now_ts - since >= MERGE_OBSERVATION_SECONDS:
                                    # Persistent deterministic tree/parent anomalies (e.g. multi-commit rebase or
                                    # oversized >100k tree) cannot prove disjointness; route to stage-2 instead of deadlocking.
                                    file_overlap = True
                                    self._note("merge_overlap_fallback_stage2", issue=iid, error=type(exc).__name__)
                                else:
                                    self._note("merge_evidence_unavailable", issue=iid, error=type(exc).__name__)
                            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                                self._note("merge_evidence_unavailable", issue=iid, error=type(exc).__name__)
            plan = post_merge_plan(
                pr_state="MERGED",
                base=base,
                commit=commit,
                head=pr.get("headRefOid"),
                merged=merged_sha,
                base_is_ancestor=base_is_anc,
                in_target=in_target,
                published_verified=True,
                ci_passed=ci_passed,
                commit_tree=commit_tree,
                merged_tree=merged_tree,
                file_overlap=file_overlap,
            )
            if plan["action"] == "wait":
                # The PR is confirmed merged. Do not hold up unrelated merges
                # while retrying incomplete file evidence on the next pass.
                self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
                self._wait_for_evidence(item, "merge_file_evidence_pending")
                return
            if plan["action"] == "human":
                # Keep slot held if post-merge verification failed so a human inspects before next merge.
                self._escalate_human(item, "post_merge_verification_failed")
                return
            self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            if meta.get("mtw_merged") != f"{pr_num}:{merged_sha}":
                self._set_issue_meta_resilient(item, "mtw_merged", f"{pr_num}:{merged_sha}")
            trial = self.config.get("model_trial")
            if self.runtime_home and trial and trial["role"] == "merge" and not self.dry_run:
                from model_trial import confirm_merge
                try:
                    confirm_merge(self.runtime_home, trial, item)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    self._note("trial_record_unavailable", issue=iid)
            if plan["action"] == "fast_forward":
                if plan.get("disjoint_files"):
                    self._note("disjoint_files", issue=iid, commit=commit, merged=merged_sha)
                ff_val = (
                    f"{meta.get('mtw_ticket', '')}:{pr_num}:{base}:{commit}:{merged_sha}"
                    if merged_sha != commit
                    else f"{meta.get('mtw_ticket', '')}:{pr_num}:{base}:{commit}"
                )
                return self._complete_handoff(
                    dict(item, metadata=dict(meta, mtw_merged=f"{pr_num}:{merged_sha}")),
                    ticket=meta.get("mtw_ticket", ""),
                    next_status="done",
                    merge_poll=True,
                    remove_labels=["mtw:verify:ci"],
                    extra_meta={"mtw_fast_forward": ff_val},
                    clear_meta=("mtw_native_wait",),
                )
            else:
                merged_item = dict(item, metadata={**meta, "mtw_merged": f"{pr_num}:{merged_sha}"})
                self._cleanup_after_merge(
                    merged_item,
                    pr_head_branch=pr.get("headRefName"),
                    pr_head_sha=commit,
                    remote_only=True,
                )
                return self._complete_handoff(
                    item,
                    ticket=meta.get("mtw_ticket", ""),
                    next_status="in_review",
                    add_labels=["mtw:verify:stage-2"],
                    remove_labels=["mtw:verify:ci"],
                    next_key=f"{meta.get('mtw_ticket', '')}|mtw:verify:stage-2|{pub}",
                    unassign=True,
                    clear_meta=("mtw_native_wait",),
                )

        if self._has_inflight_merge_request(meta, meta.get("mtw_ticket")):
            return self._wait_for_evidence(item, "merge_slot_uncertain")
        if pr_state != "OPEN" or pr.get("headRefOid") != commit:
            if not self._has_inflight_merge_request(meta, meta.get("mtw_ticket", "")):
                self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, f"unexpected_pr_state:{pr_state}")
            return

        drift = base_drift_action(
            self.ci_policy["ci_mode"],
            same_base=(tip == base),
            base_is_ancestor=base_is_anc,
            mergeable=pr.get("mergeable"),
            merge_state=pr.get("mergeStateStatus"),
            is_ci_repair=(CI_REPAIR_LABEL in labels_set),
        )
        if drift == "wait":
            return self._wait_for_evidence(item, "mergeability_pending",
                                           scope=f"{tip}:{pr.get('headRefOid')}")
        if drift == "human":
            if not self._has_inflight_merge_request(meta, meta.get("mtw_ticket", "")):
                self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, "base_drift_human")
            return
        if drift == "outdated":
            self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            return self._complete_handoff(
                item,
                ticket=meta.get("mtw_ticket", ""),
                next_status="todo",
                remove_labels=["mtw:verify:ci"],
                next_key=f"{meta.get('mtw_ticket', '')}||{pub}",
                unassign=True,
                clear_meta=("mtw_native_wait",),
            )

        rows = self._gh_pr_checks(pr_num)
        ci_res = ci_decision(self.ci_policy, rows, current=True, protected=is_protected)
        if ci_res == "retry":
            return self._wait_for_evidence(item, "github_checks_unavailable")
        if ci_res == "awaiting_ci":
            return self._wait_checks(item, rows)
        if ci_res == "reject":
            self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            attempts = parse_attempt(labels_set) + 1
            if attempts >= POLICY["failure_budget"] + attempt_grant(meta):
                self._escalate_human(item, "ci_reject_budget_exhausted")
            else:
                return self._complete_handoff(
                    item,
                    ticket=meta.get("mtw_ticket", ""),
                    next_status="todo",
                    add_labels=[f"mtw:attempt:{attempts}"],
                    remove_labels=["mtw:verify:ci", *[label for label in labels_set if ATTEMPT_RE.fullmatch(label)]],
                    next_key=f"{meta.get('mtw_ticket', '')}||{pub}",
                    unassign=True,
                    clear_meta=("mtw_native_wait",),
                )
            return
        if ci_res == "human":
            if self._checks_registering(item, rows, pr_num, commit, is_protected):
                return
            if not self._has_inflight_merge_request(meta, meta.get("mtw_ticket", "")):
                self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, "ci_check_policy_human")
            return

        # CI passed (or verify-only): check if auto-merge slot can be granted
        pr_url = f"https://github.com/{self.repo}/pull/{pr_num}"
        if self.merge_policy != "auto":
            self._drain_stalled[iid] = (item.get("updated_at"), "merge_policy_manual")
            self._notify(
                event_type="manual_merge",
                reason="merge_policy_manual",
                target_user_ids=[self.tech_lead, item.get("creator_id")],
                fallback_user_ids=[self.tech_lead],
                dedupe_key=f"manual_merge:{self.scope}:{iid}:{pr_num}:{commit}",
                issue=item,
                pr_number=pr_num,
                pr_url=pr_url,
                commit_sha=commit,
                details=[f"CI 检查已满足（策略：`{self.ci_policy['ci_mode']}`），当前合并策略为 `manual`。"],
            )
            self.report["waiting"] += 1
            return
        daemon_id, ws_root = self._workspace_target(item)
        is_opt = QA_OPTIMIZATION_LABEL in labels_set
        is_ci_fix = CI_REPAIR_LABEL in labels_set

        def can_merge(w):
            if not self._worker_matches_creator(item, w):
                return False
            if is_ci_fix:
                return w["ci_grant"] == "auto"
            if is_opt:
                return w["has_qa_findings"] and w["opt_grant"].get("merge") == "allow"
            return w["merge_allow"]

        deliverer = parts[0].split(".")[-1] if "." in parts[0] else None
        verify_w = self._select_delivery_worker(preferred_id=deliverer, daemon_id=daemon_id, ws_root=ws_root,
                                                predicate=can_merge, trial_item=item, trial_role="merge")
        if not verify_w:
            merge_pool = list(self._pool_status.get("deliver", [])) + list(self._pool_status.get("verify", []))
            scoped_pool = [
                w for w in merge_pool
                if (not daemon_id or w["daemon_id"] == daemon_id)
                and (not ws_root or same_workspace_path((w["ws_policy"] or {}).get("root"), ws_root))
            ]
            authorized = [w for w in scoped_pool if can_merge(w)]
            # Busy or cooling workers can resume automatically.
            if not any(not w["reasons"] and not w["paused"] for w in authorized):
                mm_reason = "no_authorized_auto_merge_verify" if not authorized else "auto_merge_verify_unavailable"
                self._drain_stalled[iid] = (item.get("updated_at"), mm_reason)
                mm_targets = [self.tech_lead]
                if deliverer:
                    mm_targets.append(self._agent_owner_id(deliverer))
                for w in authorized:
                    mm_targets.append(self._agent_owner_id(w["id"]))
                self._notify(
                    event_type="manual_merge",
                    reason=mm_reason,
                    target_user_ids=mm_targets,
                    fallback_user_ids=[self.tech_lead],
                    dedupe_key=f"manual_merge:{self.scope}:{iid}:{pr_num}:{commit}:{mm_reason}",
                    issue=item,
                    pr_number=pr_num,
                    pr_url=pr_url,
                    commit_sha=commit,
                    agent_name=self._agent_name(deliverer) if deliverer else None,
                    details=[f"CI 检查已通过，但当前无可自动合并的 Verify 节点（原因：`{mm_reason}`）。"],
                )
            self.report["waiting"] += 1
            return

        if MERGE_SLOT_KEY in self._control_meta:
            self.report["waiting"] += 1
            return

        state = self._claim_snapshot(item, verify_w)
        if state is None:
            return
        if not self._dev_dispatch_current(item, state["issue"]):
            self.report["waiting"] += 1
            return

        # Reserve serial merge slot on CONTROL, then dispatch CI merge ticket
        now_ts = int(self.io.now().timestamp())
        ticket = f"{now_ts}.{uuid.uuid4().hex}.verify.{verify_w['id']}"
        slot_obj = dict(
            scope=self.scope,
            issue=iid,
            pr=pr_num,
            commit=commit,
            base=base,
            ticket=ticket,
            verify=verify_w["id"],
        )
        if merge_slot_action(self._control_meta, slot_obj, ready=True) != "reserve":
            self.report["waiting"] += 1
            return
        # Slot, prepared claim, ticket, assignment, run ID, plus optional wait removal.
        if not self.dry_run and self.writes + 5 + int("mtw_native_wait" in meta) > self.write_limit:
            raise WriteBudgetExhausted("Insufficient write budget for a merge claim")
        self._set_meta(self.control_id, MERGE_SLOT_KEY, compact_json(slot_obj))
        if "mtw_native_wait" in meta:
            self._delete_meta(iid, "mtw_native_wait")

        # Claim with exact pre-generated ticket bound to slot
        prior_runs = [r["id"] for r in state["runs"]]
        claim = dict(
            ticket=ticket,
            agent=verify_w["id"],
            role="verify",
            since=now_ts,
            prior_run_ids=prior_runs,
            run_id=None,
            state="prepared",
            misses=0,
            workspace_mode="issue-shared",
            delivery_mode="precommit-v2",
            stage="mtw:verify:ci",
            input=pub,
            ci_mode=self.ci_policy["ci_mode"],
            ci_checks=self.ci_policy["ci_checks"],
            merge_agent=verify_w["id"],
            merge_slot=MERGE_SLOT_KEY,
            control_issue=self.control_id,
            dispatcher_agent=self.dispatcher_id,
            autopilot_id=self._autopilots["dev"]["id"],
            merge_role="verify",
            merge_policy=self.merge_policy,
        )
        if iid in self._trial_assignments:
            claim["trial"] = self._trial_assignments.pop(iid)
        try:
            self._set_issue_meta_resilient(item, "mtw_native_claim", compact_json(claim))
        except IssueMetadataCapacityError:
            self._release_merge_slot_if_held(ticket)
            raise
        self._set_meta(iid, "mtw_ticket", ticket)
        if self._assign_worker(item, verify_w, claim, merge_slot=slot_obj):
            self._note("dispatched_merge", issue=item.get("identifier", iid), pr=pr_num, verify=verify_w["name"])
        return

    def _record_blocker(self, item, reason):
        self._block(item["id"], reason)
        self.report["preflight_blocked"] += 1
        if reason == "ci_origin_unverified":
            # Until origin is established this issue must remain entirely read-only.
            now = int(self.io.now().timestamp())
            previous = parse_json_str(self._control_meta.get("mtw_native_health"))
            times = previous.get("ci_origin_wait") if isinstance(previous, dict) else None
            key = item["id"]
            start = times.get(key) if isinstance(times, dict) else None
            if type(start) is not int or not 0 < start <= now:
                start = now
            self.report.setdefault("ci_origin_wait", {})[key] = start
            self.report["waiting"] += 1
        elif not item.get("assignee_id"):
            self._notify_system_block(item["id"], reason, issue=item,
                                      details=["请核对来源、工作树和原始 CI 记录。修正后巡检会自动重查。"])

    def _report_invalid_source(self, item):
        # Never claim or edit rejected work. Only report scoped, known agent origins.
        labels = issue_labels(item)
        if (item.get("project_id") != self.project or item.get("creator_type") != "agent"
                or issue_meta(item).get("mtw_native_scope") != self.scope
                or labels & self.excluded_labels or NEED_HUMAN_LABEL in labels
                or "mtw:verify:stage-1" not in labels):
            return
        sources = labels & SOURCE_LABELS
        types = labels & TYPE_LABELS
        if len(sources) != 1 or len(types) != 1:
            return
        source = next(iter(sources))
        owners = {QA_BUG_SOURCE_LABEL: self.qa_origin_ids, TEST_BUG_SOURCE_LABEL: self.test_origin_ids,
                  ISSUE_BUG_SOURCE_LABEL: self.issue_origin_ids, VERIFY_BUG_SOURCE_LABEL: self.verify_origin_ids}
        if item.get("creator_id") in owners[source]:
            reason = source_type_blocker(source, next(iter(types)))
            if reason:
                self._record_blocker(item, reason)

    def _maybe_mark_ci_human_resumed(self, item):
        labels_set = issue_labels(item)
        if CI_REPAIR_LABEL not in labels_set or NEED_HUMAN_LABEL in labels_set or item.get("assignee_id"):
            return item
        meta = issue_meta(item)
        origin = parse_json_str(meta.get("mtw_ci_origin"))
        if not isinstance(origin, dict) or origin.get("human_resumed"):
            return item
        consumed = meta.get("mtw_consumed") or ""
        prior_human = bool(origin.get("escalated")) or (
            bool(consumed) and meta.get("mtw_result") == f"{consumed}:human"
        )
        if not prior_human:
            return item
        updated = {k: v for k, v in origin.items() if k != "escalated"}
        updated["human_resumed"] = True
        encoded = compact_json(updated)
        if not self.dry_run and self.mode != "audit":
            self._set_meta(item["id"], "mtw_ci_origin", encoded)
            item = dict(item, metadata={**meta, "mtw_ci_origin": encoded})
        self._note("ci_repair_human_resumed", issue=item.get("identifier", item["id"]))
        return item

    def _ci_origin_precheck(self, item):
        labels_set = issue_labels(item)
        if CI_REPAIR_LABEL not in labels_set:
            return None
        meta = issue_meta(item)
        reason = ci_origin_blocker(
            self.config, labels_set, parse_json_str(meta.get("mtw_ci_origin")), self.io.gh,
        )
        if not reason:
            return None
        if reason in ("ci_origin_now_green", "ci_origin_superseded") and not item.get("assignee_id"):
            self.report["preflight_blocked"] += 1
            self._escalate_human(item, reason)
            return reason
        self._record_blocker(item, reason)
        return reason

    def _verification_blocker(self, item, *, escalate_ci_stale=False):
        meta = issue_meta(item)
        reason = stage_one_blocker(
            self.config, issue_labels(item), parse_json_str(meta.get("mtw_issue_workspace")),
            parse_json_str(meta.get("mtw_ci_origin")), self.io.gh,
        )
        if not reason:
            return None
        if escalate_ci_stale and reason in ("ci_origin_now_green", "ci_origin_superseded") and not item.get("assignee_id"):
            self.report["preflight_blocked"] += 1
            self._escalate_human(item, reason)
            return reason
        self._record_blocker(item, reason)
        return reason

    @contextmanager
    def _isolate_issue(self, item):
        """Keep issue-specific failures local. Other write and global errors abort."""
        try:
            yield
        except IssueReadError:
            self._wait_for_evidence(item, "issue_io_unavailable", persist=False)
        except WorkspaceUnavailable as exc:
            self._wait_for_evidence(item, str(exc), persist=False)
        except IssueMetadataCapacityError as exc:
            if exc.issue_id != item["id"] or exc.issue_id == self.control_id or self._check_control_safe_for_write():
                raise
            self._record_capacity_block(item, exc.key)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, IndexError) as exc:
            # Never hide a failure to verify the shared control plane or workspace label catalog.
            if self._check_control_safe_for_write() or str(exc).startswith(("Missing workflow label:", "Ambiguous label name:")):
                raise
            self._block(item["id"], "issue_data_invalid")
            invalid = [key for key in ("mtw_native_retry_until", "mtw_native_retries")
                       if not str(issue_meta(item).get(key, "0")).isdigit()]
            self._notify_system_block(item["id"], "issue_data_invalid", issue=item,
                                      details=["异常字段 " + ", ".join(invalid)] if invalid else
                                              ["数据解析失败 " + type(exc).__name__])

    def _complete_external_intake(self, item):
        """Wait for Issuebot to finish before releasing its assignment to the ordinary queue."""
        iid = item["id"]

        def handoff_open():
            if self._check_control_safe_for_write() or self._maintenance or queue_drain.CLOSING_KEY in self._control_meta:
                return False
            if not self._intake_closed():
                return True
            drain = queue_drain.current(self._control_meta)
            return bool(drain and drain["state"] == "armed" and iid in drain["issue_ids"])

        if self.dry_run or self._maintenance or not handoff_open():
            return None
        agent = item["assignee_id"]
        proof = parse_json_str(issue_meta(item).get(external_intake.KEY))
        if (not isinstance(proof, dict) or proof.get("kind") not in external_intake.KINDS
                or self._issue_runs(iid, active=True)):
            return None
        kind = proof["kind"]
        current = self._get_issue(iid)
        if (not external_intake.eligible(current, self.config, kind)
                or external_intake.signed_by(self.io.cli, current, self.scope, self.project, {agent}, pending=True) != agent):
            return None
        # Resume interrupted writes only for the attested type, adding the source last.
        if not issue_meta(current).get("mtw_native_scope"):
            self._set_meta(iid, "mtw_native_scope", self.scope)
        required = external_intake.required_labels(kind)
        for label in required:
            if label not in issue_labels(current):
                self._add_label(iid, label)
        fresh = self._get_issue(iid)
        if (not set(required) <= issue_labels(fresh) or not external_intake.eligible(fresh, self.config, kind)
                or not self._is_dev_lane_issue(fresh)
                or self._issue_runs(iid, active=True) or not handoff_open()):
            return None
        self._assign(iid, unassign=True)
        self._note("external_intake", issue=iid)
        return self._get_issue(iid)

    def _run_dev_lane(self, open_issues):
        self._assigned_files.clear()
        dev_items = []
        for item in open_issues:
            if item.get("status") == "blocked":
                meta = issue_meta(item)
                if meta.get("mtw_native_scope") == self.scope and self._needs_handoff_recovery(meta):
                    self._block(item["id"], "handoff_state_mismatch")
                continue
            if (item.get("assignee_id") in self.issue_origin_ids and external_intake.KEY in issue_meta(item)
                    and not issue_meta(item).get("mtw_ticket")):
                ready = None
                with self._isolate_issue(item):
                    ready = self._complete_external_intake(item)
                if not ready:
                    continue
                item = ready
            elif item.get("assignee_id") in self.issue_origin_ids and not issue_meta(item).get("mtw_ticket"):
                from deferred_intake import resume
                resume(self, item)
            if self._is_dev_lane_issue(item):
                dev_items.append(item)
            else:
                self._report_invalid_source(item)
        dev_items.sort(key=lambda x: (x.get("created_at") or "", x["id"]))
        self.report["scanned"] = len(dev_items)
        # Phase 1: process active / terminal owned claims first
        unassigned = []
        activity = self._claim_activity(dev_items)
        for item in dev_items:
            with self._isolate_issue(item):
                pending = parse_json_str(issue_meta(item).get("mtw_native_handoff"))
                if isinstance(pending, dict) and "poll" in pending:
                    self._with_github_evidence(item, self._resume_merge_poll, pending)
                    continue
                handled, recovered = self._recover_unassigned(item)
                if handled:
                    if recovered and not recovered.get("assignee_id") and not recovered.get("blocked_count"):
                        unassigned.append(recovered)
                    continue
                meta = issue_meta(item)
                if self._needs_handoff_recovery(meta):
                    ready = self._resume_consumed_handoff(item)
                    if ready:
                        unassigned.append(ready)
                    continue
                claim = parse_json_str(meta.get("mtw_native_claim"))
                if item.get("assignee_id") and isinstance(claim, dict) and claim.get("ticket") != meta.get("mtw_consumed"):
                    state, run = self._recover_or_wait_claim(item, claim, activity.get(item["id"]))
                    if state == "terminal" and run:
                        item = self._terminal_snapshot(item, claim, run)
                        if item is None:
                            continue
                        self._release_worker_slot(claim.get("agent"), item["id"])
                        ready = self._with_github_evidence(item, self._process_dev_handoff, claim, run)
                        if ready:
                            unassigned.append(ready)
                    continue
                if not item.get("assignee_id"):
                    unassigned.append(item)

        if self._maintenance == "handoff-only":
            if self.unified_intake:
                self._settle_explore_in_dev(open_issues)
            return

        # Phase 2: file ownership and dispatch must agree even at an aging boundary.
        overlaps = {}
        from dispatch_runtime import dispatch_key, overlap_map
        now = self.io.now()
        draining = queue_drain.current(self._control_meta) is not None
        if self.runtime_home:
            current = {i["id"]: i for i in dev_items}
            current.update({i["id"]: i for i in unassigned})
            overlaps = overlap_map(current.values(), now, draining=draining)
        unassigned.sort(key=lambda i: (dispatch_key(i, now, draining=draining), i["id"]))
        if not self.unified_intake:
            self._dispatch_dev_items(unassigned, overlaps)
            return

        # Both lanes share Issuebot capacity. Settle both sources before reserving any slot.
        staged, todo = [], []
        for item in unassigned:
            (staged if issue_labels(item) & STAGE_LABELS else todo).append(item)
        pending_intake = []
        self._dispatch_dev_items(staged, overlaps, pending_intake=pending_intake)
        qa = self._settle_explore_in_dev(open_issues, pending_intake=pending_intake)
        # Keep the existing write-budget order for new work: development before QA.
        self._dispatch_dev_items(todo, overlaps)
        if qa:
            self._dispatch_qa_sessions(**qa)
        # Only the existing Explorebot rule may plan new work. A missed wake
        # must never turn a successful handoff into a failed dispatch pass.
        try:
            self._wake_idle_explorer(open_issues)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
            self.report["idle_exploration"] = {"status": "deferred", "reason": _failure_reason(exc)}

    def _todo_worker_filter(self, item, exec_role):
        """Share workspace affinity and companion grants between queue ordering and assignment."""
        labels_set = issue_labels(item)
        daemon_id, ws_root = self._workspace_target(item)
        is_opt = QA_OPTIMIZATION_LABEL in labels_set
        is_ci_fix = CI_REPAIR_LABEL in labels_set
        is_catalog = exec_role == "scan"
        is_testcase = exec_role == "testcase"
        required = self._execution_requirements(item)

        def matches(w):
            if not self._execution_matches(item, w, required):
                return False
            if not self._worker_matches_creator(item, w):
                return False
            if daemon_id and w["daemon_id"] != daemon_id:
                return False
            if ws_root and not same_workspace_path((w["ws_policy"] or {}).get("root"), ws_root):
                return False
            if is_opt and not w["has_qa_findings"]:
                return False
            if is_ci_fix and (not w["has_branch_ci"] or self.ci_workers.get(w["id"]) != "dev"):
                return False
            d = w["daemon_id"]
            r = (w["ws_policy"] or {}).get("root")
            vers = [x for x in self._same_daemon_workers("verify", d, r, item=item)
                    if self._execution_matches(item, x, required)]
            if is_catalog:
                # Featurebot -> Verifybot (deterministic catalog validation, skips code Review).
                vers = [x for x in vers if x["delivery_allow"]]
                return bool(vers)
            revs = [x for x in self._same_daemon_workers("review", d, r, item=item)
                    if self._execution_matches(item, x, required)]
            if is_opt:
                revs = [x for x in revs if x["has_qa_findings"]]
                vers = [x for x in vers if x["has_qa_findings"] and x["opt_grant"].get("commit") == "allow" and x["opt_grant"].get("push") == "allow"]
            elif is_ci_fix:
                revs = [x for x in revs if x["has_branch_ci"] and self.ci_workers.get(x["id"]) == "review"]
                vers = [x for x in vers if x["has_branch_ci"] and x["ci_grant"] in ("manual", "auto")]
            elif is_testcase:
                vers = [x for x in vers if x["delivery_allow"]]
            return bool(revs and vers)

        return matches

    def _dev_can_compete(self, item):
        # Probe the current pool before reserving the slot. Never start a model trial here.
        try:
            if self._in_retry_backoff(item):
                return False
            matches = self._todo_worker_filter(item, "dev")
            return self._select_worker("dev", predicate=matches, item=item) is not None
        except (IssueReadError, TypeError, ValueError, OverflowError):
            # Fairness probing runs outside _isolate_issue. Leave failed reads
            # and malformed metadata to the issue's ordinary, isolated turn.
            return False

    def _in_retry_backoff(self, item):
        retry_until = int(issue_meta(item).get("mtw_native_retry_until") or "0")
        return retry_until > int(self.io.now().timestamp())

    def _dev_dispatch_order(self, unassigned, *, stages_only):
        """Yield (item, bypass). Only Dev claims count, so other slots carry None."""
        if stages_only:
            for item in unassigned:
                yield item, None
            return
        dev = {}
        for item in unassigned:
            labels = issue_labels(item)
            if labels & STAGE_LABELS or PR_MERGE_LABEL in labels:
                continue
            if _todo_role(item.get("status"), labels) == "dev":
                dev[item["id"]] = item

        if not dev:
            self._dev_bypasses = 0

        # Both orders refer to the same snapshots. Consume each once, even on a failed claim.
        def age_key(item):
            return item.get("created_at") or "", item["id"]

        by_age = deque(sorted(dev.values(), key=age_key))
        remaining = set(dev)
        by_priority = (item for iid, item in dev.items() if iid in remaining)
        # issue list omits descriptions. Overlap only the next group of
        # independent reads, after higher-priority stages have had their turn.
        queue = (list(dev.values()) if len(dev) > 1 and self.runtime_home
                 and multica_api.is_real_cli(getattr(self.io, "_cli", None)) else [])
        unreadable = set()
        position = 0
        for slot in unassigned:
            if slot["id"] not in dev:
                yield slot, None
                continue
            if queue and position % 8 == 0:
                batch = [i for i in queue[position:position + 8] if i["id"] in remaining
                         and issue_meta(i).get("mtw_native_retry_until") in (None, "", "0", 0)
                         and CI_REPAIR_LABEL not in issue_labels(i)]
                self._ensure_descriptions(batch, ignore_errors=True)
                for item in batch:
                    if not isinstance(item.get("description"), str):
                        self._wait_for_evidence(item, "issue_io_unavailable", persist=False)
                        unreadable.add(item["id"])
                        remaining.discard(item["id"])
            position += 1
            if slot["id"] in unreadable:
                continue
            # Check capacity again after each reservation. Ineligible items still get
            # their normal pass for reporting, but cannot earn a turn for the queue.
            while by_age and (by_age[0]["id"] not in remaining or not self._dev_can_compete(by_age[0])):
                by_age.popleft()
            oldest = by_age[0] if by_age else None
            item = oldest if oldest is not None and self._dev_bypasses >= DEV_BYPASS_LIMIT else next(by_priority)
            remaining.remove(item["id"])
            yield item, oldest is not None and age_key(oldest) < age_key(item)

    def _explain_overlap_waits(self):
        for item, stage, (earlier, count) in self._overlap_waits:
            if self.writes >= self.write_limit:
                return
            iid = item["id"]
            phase = "独立评审" if stage == "mtw:review:pending" else "第一阶段验证"
            refs = "、".join(f"`{ref}`" for ref in earlier[:8])
            if len(earlier) > 8:
                refs += f"等 {len(earlier)} 张工单"
            body = (f"【调度等待】本轮未派发{phase}：本单与 {refs} 有 {count} 个候选文件重叠，调度会串行处理。\n\n"
                    "相关候选不再重叠、离开保护阶段，或自最后更新满 30 分钟后，Dispatch 会重新检查派发条件。"
                    "无需手动改状态或重跑。")
            try:
                comments = self.io.cli("issue", "comment", "list", iid, "--roots-only")
                if not isinstance(comments, list):
                    raise RuntimeError("Overlap notice comments unavailable")
                if any(row.get("content") == body for row in comments):
                    continue
                with multica_api.uncached_reads():
                    fresh = self._get_issue(iid)
                if (fresh.get("project_id") != self.project or fresh.get("status") != "in_review"
                        or fresh.get("assignee_id") or fresh.get("blocked_count")
                        or issue_labels(fresh) != issue_labels(item)
                        or issue_meta(fresh).get("mtw_native_scope") != self.scope
                        or issue_meta(fresh).get("mtw_candidate") != issue_meta(item).get("mtw_candidate")):
                    continue
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self._note("overlap_notice_pending", issue=iid)
                continue
            if self._check_control_safe_for_write() or self._maintenance:
                return
            key = _evidence_digest(compact_json([iid, stage, earlier, count]))
            self._consume_write()
            try:
                reply = self.io.cli("issue", "comment", "add", iid, "--content-stdin", "--idempotency-key",
                                    "mtw-overlap-" + key, stdin=body)
                if not isinstance(reply, dict) or not reply.get("id") or reply.get("issue_id", iid) != iid:
                    raise RuntimeError("Overlap notice not confirmed")
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                self._note("overlap_notice_pending", issue=iid)

    def _dispatch_dev_items(self, unassigned, overlaps, *, pending_intake=None):
        for item, bypass in self._dev_dispatch_order(unassigned, stages_only=pending_intake is not None):
            with self._isolate_issue(item):
                item = self._maybe_mark_ci_human_resumed(item)
                labels_set = issue_labels(item)
                meta = issue_meta(item)
                status = item.get("status")
                stages = labels_set & STAGE_LABELS
                if len(stages) > 1:
                    next_parts = str(meta.get("mtw_next") or "").split("|", 2)
                    ticket = meta.get("mtw_ticket")
                    kept = next_parts[1] if len(next_parts) == 3 else None
                    stale = stages - {kept}
                    repaired = dict(item, labels=[lab for lab in item["labels"] if lab["name"] not in stale])
                    if (kept not in stages or not parse_ticket(ticket) or ticket != meta.get("mtw_consumed")
                            or not self._matches_next(repaired, ticket, meta["mtw_next"])):
                        self._escalate_human(item, "conflicting_stage_labels")
                        continue
                    with multica_api.uncached_reads():
                        if not self._handoff_current(item, status, None):
                            continue
                        for label in sorted(stale):
                            self._remove_label(item["id"], label)
                        if not self._handoff_current(repaired, status, None):
                            continue
                    item = repaired
                    labels_set = issue_labels(item)
                    stages = {kept}
                    self._note("healed_conflicting_stage_labels", issue=item["id"], kept=kept, removed=sorted(stale))
                stage = next(iter(stages), None)

                if stage == "mtw:verify:stage-1" and self._verification_blocker(item, escalate_ci_stale=True):
                    continue
                if stage in (None, "mtw:review:pending") and CI_REPAIR_LABEL in labels_set:
                    if (stage == "mtw:review:pending" or status == "todo") and self._ci_origin_precheck(item):
                        continue
                if stage in ("mtw:review:pending", "mtw:verify:stage-1"):
                    conflict = overlaps.get(item["id"])
                    if not conflict and self._assigned_files:
                        conflict = candidate_overlap(item, _paths(item), self._assigned_files)
                    if conflict:
                        earlier, count = conflict
                        self._note("wait_overlap", issue=item["id"], earlier=earlier, files=count)
                        if self.runtime_home and not self.dry_run:
                            self._overlap_waits.append((item, stage, conflict))
                        self.report["waiting"] += 1
                        continue

                # Respect infrastructure retry backoff
                if self._in_retry_backoff(item):
                    self.report["waiting"] += 1
                    continue

                if not stage and TESTCASE_LABEL in labels_set and not technical_handoff.ready(self, item):
                    self._note("wait_testcase_dependencies", issue=item["id"])
                    self.report["waiting"] += 1
                    continue

                if stage == "mtw:verify:ci":
                    ready = self._with_github_evidence(item, self._poll_ci_or_merge_wait)
                    if not ready:
                        self.report["eligible"] += 1
                        continue
                    # CI can only advance to stage-2 or return to Dev. Never poll twice.
                    item = ready
                    labels_set = issue_labels(item)
                    meta = issue_meta(item)
                    status = item["status"]
                    stage = next(iter(labels_set & STAGE_LABELS), None)

                if stage == PR_MERGE_STAGE or (PR_MERGE_LABEL in labels_set and status in ("todo", "in_review")):
                    self.report["eligible"] += 1
                    self._with_github_evidence(item, self._poll_pr_merge_request)
                    continue

                if stage:
                    role = POLICY["stage_roles"][stage]
                    if stage != INTAKE_STAGE:
                        if CATALOG_LABEL in labels_set and self.scan_publish not in ("allow", "split"):
                            self._escalate_human(item, "catalog_publish_denied")
                            continue
                        if TESTCASE_LABEL in labels_set and self.test_publish != "allow":
                            self._escalate_human(item, "testcase_publish_denied")
                            continue
                    expected_input_key = POLICY["stage_inputs"][stage]
                    stage_input = meta.get(expected_input_key, "")
                    if not stage_input:
                        self._escalate_human(item, f"missing_stage_input:{expected_input_key}")
                        continue
                    if stage == INTAKE_STAGE and pending_intake is not None:
                        pending_intake.append(item)
                        continue
                    self.report["eligible"] += 1
                    ws_meta = parse_json_str(meta.get("mtw_issue_workspace"))
                    daemon_id = None
                    ws_root = None
                    if role != "issue":
                        if isinstance(ws_meta, dict) and ws_meta.get("state") and ws_meta.get("state") != "ready":
                            self._wait_for_evidence(item, "workspace_not_ready")
                            continue
                        daemon_id, ws_root = self._workspace_target(item)
                    is_opt = QA_OPTIMIZATION_LABEL in labels_set
                    is_ci_fix = CI_REPAIR_LABEL in labels_set

                    def stage_worker_ok(w):
                        if is_opt and not w["has_qa_findings"]:
                            return False
                        if is_ci_fix:
                            if not w["has_branch_ci"]:
                                return False
                            if role == "review" and self.ci_workers.get(w["id"]) != "review":
                                return False
                            if role == "verify" and w["ci_grant"] not in ("manual", "auto"):
                                return False
                        if stage in ("mtw:verify:stage-1", "mtw:verify:deliver"):
                            if is_opt:
                                return w["opt_grant"].get("commit") == "allow" and w["opt_grant"].get("push") == "allow"
                            if not is_ci_fix:
                                return w["delivery_allow"]
                        return True

                    preferred = None
                    if stage == "mtw:verify:deliver":
                        tested_by = parse_ticket(stage_input.split(":", 1)[0])
                        if not tested_by or tested_by["role"] != "verify":
                            self._escalate_human(item, "invalid_tested_evidence")
                            continue
                        preferred = tested_by["agent"]
                        w = self._select_delivery_worker(preferred_id=preferred, daemon_id=daemon_id, ws_root=ws_root,
                                                         predicate=stage_worker_ok, trial_item=item)
                    else:
                        w = self._select_worker(role, preferred_id=preferred, daemon_id=daemon_id, ws_root=ws_root,
                                                predicate=stage_worker_ok, trial_item=item)
                    if not w:
                        if self.runtime_home:
                            self._note("wait_worker", issue=item["id"], role=role, stage=stage)
                        extra = ("deliver",) if stage == "mtw:verify:deliver" and self._pool_status.get("deliver") else ()
                        self._check_role_pool_alert(role, item=item, extra_roles=extra, eligible=lambda candidate: (
                            (not daemon_id or candidate["daemon_id"] == daemon_id)
                            and (not ws_root or same_workspace_path((candidate["ws_policy"] or {}).get("root"), ws_root))
                            and (not preferred or candidate["id"] == preferred or candidate["role"] == "deliver")
                            and stage_worker_ok(candidate)))
                        self.report["waiting"] += 1
                        continue
                    extra_claim = None
                    if is_ci_fix:
                        origin = parse_json_str(meta.get("mtw_ci_origin")) or {}
                        extra_claim = dict(
                            ci_origin_key=origin.get("sha") or "",
                            control_issue=self.control_id,
                            dispatcher_agent=self.dispatcher_id,
                            ci_autopilot_id=origin.get("ci_autopilot_id") or self._autopilots["dev"]["id"],
                        )
                    self._claim_and_assign(item, role, w, target_status="in_review", stage=stage, stage_input=stage_input, extra_claim=extra_claim)
                    continue

                # No stage: Backlog (Issuebot only) or Todo -> Dev / Testcasebot / Featurebot
                exec_role = _todo_role(status, labels_set)
                if exec_role:
                    self.report["eligible"] += 1
                    is_ci_fix = CI_REPAIR_LABEL in labels_set
                    if (exec_role == "scan" and self.scan_publish not in ("allow", "split")) or (
                        exec_role == "testcase" and self.test_publish != "allow"
                    ):
                        self._escalate_human(item, "catalog_publish_denied" if exec_role == "scan" else "testcase_publish_denied")
                        continue

                    matches = self._todo_worker_filter(item, exec_role)
                    preferred_daemon_id = (
                        self._verify_origin_daemon_id(item, labels_set) if exec_role == "dev" else None
                    )
                    exec_w = self._select_worker(
                        exec_role, preferred_daemon_id=preferred_daemon_id, predicate=matches, trial_item=item,
                    )
                    if not exec_w:
                        if self.runtime_home:
                            self._note("wait_worker", issue=item["id"], role=exec_role)
                        self._check_role_pool_alert(exec_role, item=item, eligible=matches)
                        self.report["waiting"] += 1
                        continue
                    extra_claim = None
                    if is_ci_fix:
                        origin = parse_json_str(meta.get("mtw_ci_origin")) or {}
                        extra_claim = dict(
                            ci_origin_key=origin.get("sha") or "",
                            control_issue=self.control_id,
                            dispatcher_agent=self.dispatcher_id,
                            ci_autopilot_id=origin.get("ci_autopilot_id") or self._autopilots["dev"]["id"],
                        )
                    assigned = self._claim_and_assign(
                        item, exec_role, exec_w, target_status="in_progress", stage=None,
                        stage_input=meta.get("mtw_candidate", ""), extra_claim=extra_claim,
                    )
                    if assigned and bypass is not None:
                        self._dev_bypasses = self._dev_bypasses + 1 if bypass else 0

    def _poll_pr_merge_request(self, item, pr=None):
        """Evaluate an unassigned mtw:type:pr merge-request ticket and reserve merge slot before dispatch."""
        iid = item["id"]
        meta = issue_meta(item)
        labels_set = issue_labels(item)
        req = parse_pr_request(self._ensure_description(item))
        if not req:
            self._escalate_human(item, "invalid_pr_request")
            return
        pr_num = int(req["number"])
        if pr is None:
            pr = self._gh_pr_view(pr_num)
        if (
            not isinstance(pr, dict)
            or pr.get("number", pr_num) != pr_num
            or pr.get("isCrossRepository")
            or pr.get("isDraft")
            or pr.get("baseRefName") != self.branch
        ):
            self._escalate_human(item, "pr_request_identity_mismatch")
            return
        tip = self._gh_branch_tip()
        is_protected = self._gh_strict_branch_protected()
        if pr.get("state") == "MERGED":
            merged_sha = (pr.get("mergeCommit") or {}).get("oid") or ""
            rows = self._gh_pr_checks(pr_num)
            ci_res = ci_decision(self.ci_policy, rows, current=(pr.get("headRefOid") == req["head"]), protected=is_protected)
            if ci_res == "human" and self._checks_registering(item, rows, pr_num, req["head"], is_protected):
                return
            if ci_res in ("retry", "awaiting_ci"):
                return self._wait_for_evidence(item, "github_check_pending")
            if (
                pr.get("headRefOid") != req["head"]
                or not valid_sha(merged_sha)
                or not self._gh_is_ancestor(merged_sha, tip)
                or ci_res not in ("pass", "not_requested")
            ):
                self._escalate_human(item, "pr_request_merged_verification_failed")
                return
            self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            if meta.get("mtw_merged") != f"{pr_num}:{merged_sha}":
                self._set_issue_meta_resilient(item, "mtw_merged", f"{pr_num}:{merged_sha}")
            close_ticket = meta.get("mtw_ticket", "")
            if not close_ticket:
                close_ticket = f"merged-{pr_num}"
                self._set_meta(iid, "mtw_ticket", close_ticket)
            self._complete_handoff(
                dict(item, metadata=dict(meta, mtw_merged=f"{pr_num}:{merged_sha}")),
                ticket=close_ticket,
                next_status="done",
                merge_poll=True,
                remove_labels=[PR_MERGE_STAGE],
                clear_meta=("mtw_native_wait",),
            )
            return
        if self._has_inflight_merge_request(meta, meta.get("mtw_ticket")):
            return self._wait_for_evidence(item, "merge_slot_uncertain")
        if pr.get("state") != "OPEN" or pr.get("headRefOid") != req["head"]:
            if not self._has_inflight_merge_request(meta, meta.get("mtw_ticket", "")):
                self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, "pr_request_outdated_or_closed")
            return

        mergeable_val = pr.get("mergeable")
        merge_state_val = pr.get("mergeStateStatus")
        if mergeable_val == "UNKNOWN" or merge_state_val == "UNKNOWN":
            return self._wait_for_evidence(item, "mergeability_pending",
                                           scope=f"{tip}:{pr.get('headRefOid')}")
        if mergeable_val == "CONFLICTING" or merge_state_val in ("DIRTY", "BEHIND"):
            self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, "pr_request_conflicting_or_behind")
            return
        if mergeable_val not in (None, "MERGEABLE"):
            self._escalate_human(item, "pr_request_unmergeable")
            return

        rows = self._gh_pr_checks(pr_num)
        ci_res = ci_decision(self.ci_policy, rows, current=True, protected=is_protected)
        if ci_res == "retry":
            return self._wait_for_evidence(item, "github_checks_unavailable")
        if ci_res == "awaiting_ci":
            return self._wait_checks(item, rows)
        if ci_res in ("reject", "human"):
            if ci_res == "human" and self._checks_registering(item, rows, pr_num, req["head"], is_protected):
                return
            self._release_merge_slot_if_held(meta.get("mtw_ticket", ""))
            self._escalate_human(item, f"pr_request_ci_{ci_res}")
            return

        if self.merge_policy != "auto":
            self._manual_pr_notice(item, req, "merge_policy_manual")
            return
        if MERGE_SLOT_KEY in self._control_meta or self._maintenance == "handoff-only":
            self.report["waiting"] += 1
            return

        verify_w = self._select_delivery_worker(predicate=lambda w: w["merge_allow"], item=item)
        if not verify_w:
            pool = [w for role in ("deliver", "verify") for w in self._pool_status.get(role, [])]
            if not any(w["merge_allow"] for w in pool):
                self._manual_pr_notice(item, req, "no_authorized_auto_merge_verify")
                return
            self._check_role_pool_alert("verify", item=item, extra_roles=("deliver",),
                                        eligible=lambda candidate: candidate["merge_allow"])
            self.report["waiting"] += 1
            return

        state = self._claim_snapshot(item, verify_w)
        if state is None or not self._dev_dispatch_current(item, state["issue"]):
            return

        now_ts = int(self.io.now().timestamp())
        ticket = f"{now_ts}.{uuid.uuid4().hex}.verify.{verify_w['id']}"
        slot_obj = dict(
            scope=self.scope,
            issue=iid,
            pr=pr_num,
            commit=req["head"],
            base=req["base"],
            ticket=ticket,
            verify=verify_w["id"],
        )
        if merge_slot_action(self._control_meta, slot_obj, ready=True) != "reserve":
            self.report["waiting"] += 1
            return
        required = (6 + int("mtw_native_wait" in meta) + int(PR_MERGE_STAGE not in labels_set)
                    + int(item.get("status") != "in_review"))
        if not self.dry_run and self.writes + required > self.write_limit:
            raise WriteBudgetExhausted("Insufficient write budget for a PR merge claim")
        self._set_meta(self.control_id, MERGE_SLOT_KEY, compact_json(slot_obj))
        if "mtw_native_wait" in meta:
            self._delete_meta(iid, "mtw_native_wait")
        if PR_MERGE_STAGE not in labels_set:
            self._add_label(iid, PR_MERGE_STAGE)
        stage_input = f"MTW_PR_REQUEST {req['repo']}#{req['number']} {req['base']} {req['head']} {req['nonce']}"
        prior_runs = [r["id"] for r in state["runs"]]
        claim = dict(
            ticket=ticket,
            agent=verify_w["id"],
            role="verify",
            since=now_ts,
            prior_run_ids=prior_runs,
            run_id=None,
            state="prepared",
            misses=0,
            workspace_mode="issue-shared",
            delivery_mode="precommit-v2",
            stage=PR_MERGE_STAGE,
            input=stage_input,
            ci_mode=self.ci_policy["ci_mode"],
            ci_checks=self.ci_policy["ci_checks"],
            merge_request=True,
            pr=pr_num,
            base=req["base"],
            commit=req["head"],
            merge_agent=verify_w["id"],
            merge_slot=MERGE_SLOT_KEY,
            control_issue=self.control_id,
            dispatcher_agent=self.dispatcher_id,
            autopilot_id=self._autopilots["dev"]["id"],
            merge_role="verify",
            merge_policy=self.merge_policy,
        )
        if not self.dry_run:
            self._disable_pr_auto_complete(iid)
        try:
            self._set_issue_meta_resilient(item, "mtw_native_claim", compact_json(claim))
        except IssueMetadataCapacityError:
            self._release_merge_slot_if_held(ticket)
            raise
        self._set_meta(iid, "mtw_ticket", ticket)
        if item.get("status") != "in_review":
            self._set_status(iid, "in_review")
        if self._assign_worker(item, verify_w, claim, merge_slot=slot_obj):
            self._note("dispatched_pr_merge", issue=item.get("identifier", iid), pr=pr_num, verify=verify_w["name"])

    def _manual_pr_notice(self, item, request, reason):
        self._drain_stalled[item["id"]] = (item.get("updated_at"), reason)
        number = int(request["number"])
        self.report["waiting"] += 1
        self._notify(event_type="manual_merge", reason=reason, issue=item,
                     target_user_ids=[self.tech_lead, item.get("creator_id")],
                     pr_number=number, pr_url=f"https://github.com/{self.repo}/pull/{number}",
                     commit_sha=request["head"],
                     dedupe_key=f"manual_merge:{self.scope}:{item['id']}:{number}:{request['head']}:{reason}",
                     details=["请技术负责人核对目标分支、HEAD 和检查结果。合并后由 Dispatch 自动回查。"])

    # ------------------------------------------------------------------
    # QA lane (recover / fallback close / awaiting_deploy / feature rotation)
    # ------------------------------------------------------------------
    def _exploration_catalog(self, sha):
        if getattr(self, "_qa_catalog_sha", None) != sha:
            self._qa_catalog = self._load_remote_features(sha)
            self._qa_catalog_sha = sha
        return self._qa_catalog

    def _hold_archived_exploration(self, item):
        """Hold unstarted automatic work; keep tickets and active handoffs intact."""
        if not (issue_labels(item) & {TESTCASE_LABEL, QA_OPTIMIZATION_LABEL}
                or is_explore_labels(issue_labels(item))):
            return False
        if issue_meta(item).get("mtw_native_scope") != self.scope:
            return False
        self._ensure_descriptions([item])
        try:
            groups = self._exploration_catalog(self._gh_branch_tip())
        except (ValueError, RuntimeError, GitHubReadUnavailable):
            self._note("exploration_policy_unavailable", issue=item["id"])
            self.report["waiting"] += 1
            return True
        policy = getattr(self, "_exploration_policy", exploration_policy.policy_from_catalog({}))
        if not any(policy[key] for key in exploration_policy.ARCHIVE_KEYS):
            return False
        ids = {feature["id"] for _, _, features in groups for feature in features}
        selected = exploration_policy.issue_features(item, ids)
        for category, _, features in groups:
            for feature in features:
                reason = exploration_policy.archive_reason(policy, category, feature)
                fid = feature.get("id", "").strip()
                if fid in selected and not reason and policy["archived_paths"]:
                    try:
                        marker = qa_paths.read_marker(item) if is_explore_labels(issue_labels(item)) else None
                    except ValueError:
                        return False  # The normal QA admission gate rejects damaged path markers.
                    reason = exploration_policy.path_archive_reason(policy, fid, marker)
                if reason and fid in selected:
                    self.report.setdefault("archived_exploration", {})[item["id"]] = dict(feature=fid, reason=reason)
                    self.report["waiting"] += 1
                    return True
        return False

    def _exploration_scope_note(self, sha):
        try:
            self._exploration_catalog(sha)
        except (ValueError, RuntimeError, GitHubReadUnavailable):
            return ""
        policy = getattr(self, "_exploration_policy", {})
        rules = exploration_policy.archive_scope(policy)
        if not rules:
            return ""
        return ("- **归档范围**：以下规则命中的功能及其关联链路不参与本轮审计、优化、测试或补测试；"
                "保留历史记录，不据此新建工单。\nMTW_EXPLORATION_ARCHIVE " + compact_json(rules) + "\n")

    def _load_remote_features(self, sha):
        index_path = ".mtw/features/index.json"
        try:
            data = self._gh_read_file_at_sha(sha, index_path)
        except Exception:
            index_path = f".mtw/features/{self.scope}.json"
            data = self._gh_read_file_at_sha(sha, index_path)
        if catalog_read_identity(self.config, index_path, data, allow_scope_migration=True) is None:
            raise ValueError("Invalid feature catalog identity")
        self._priority_keywords = priority_keywords(data)
        self._qa_profile_rules = qa_paths.profile_rules(data, lambda name: self._gh_read_file_at_sha(sha, name))
        self._qa_bindings = qa_paths.case_rules(data, lambda name: self._gh_read_file_at_sha(sha, name))
        self.__dict__.setdefault("_session_policy_cache", {})[sha] = self._qa_bindings
        self._exploration_policy = exploration_policy.policy_from_catalog(data)
        catalog_scope = data["scope"]
        if data["format"] == "mtw-features-v1":
            groups = data.get("categories") or {}
            return [(cat, None, items) for cat, items in groups.items()]
        parts = data.get("parts") or {}
        result = []
        for key, cat in parts.items():
            if not PART_KEY.fullmatch(key) or RESERVED_AREA.fullmatch((key.split("/")[0] if "/" in key else "")):
                raise ValueError("Invalid part key")
            p_path = part_path(index_path, key)
            part = self._gh_read_file_at_sha(sha, p_path)
            if part.get("format") != "mtw-features-part-v1" or part.get("scope") != catalog_scope or part.get("category") != cat:
                raise ValueError("Part identity mismatch")
            result.append((cat, p_path, part.get("features") or []))
        return result

    def _gh_list_code_modules(self, sha):
        from native_contract import normalize_audit_modules
        configured = self.config.get("audit_modules")
        if configured:
            try:
                allowed = normalize_audit_modules(configured)
            except ValueError:
                allowed = []
            if allowed:
                try:
                    tree = self.io.gh("api", f"repos/{self.repo}/git/trees/{sha}?recursive=1")
                    entries = tree.get("tree") if isinstance(tree, dict) else None
                    if isinstance(entries, list) and entries:
                        present_dirs = {
                            (e.get("path") or "").strip("/")
                            for e in entries
                            if isinstance(e, dict) and e.get("type") == "tree" and (e.get("path") or "").strip("/")
                        }
                        present_dirs.add(".")
                        filtered = [m for m in allowed if m in present_dirs]
                        if filtered:
                            return filtered
                except Exception:
                    pass
                return allowed
        modules = []
        try:
            tree = self.io.gh("api", f"repos/{self.repo}/git/trees/{sha}")
            entries = tree.get("tree") if isinstance(tree, dict) else None
            if isinstance(entries, list):
                containers_checked = 0
                for entry in sorted(
                    (e for e in entries if isinstance(e, dict) and e.get("type") == "tree"),
                    key=lambda e: e.get("path") or "",
                ):
                    name = (entry.get("path") or "").strip("/")
                    if not name or name.startswith(".") or name.lower() in REFACTOR_IGNORED_DIRS:
                        continue
                    expanded = False
                    if name.lower() in REFACTOR_CONTAINER_DIRS and containers_checked < 6 and entry.get("sha"):
                        containers_checked += 1
                        try:
                            sub_tree = self.io.gh("api", f"repos/{self.repo}/git/trees/{entry['sha']}")
                            sub_entries = sub_tree.get("tree") if isinstance(sub_tree, dict) else None
                            if isinstance(sub_entries, list):
                                subs = [
                                    (se.get("path") or "").strip("/")
                                    for se in sorted(
                                        (e for e in sub_entries if isinstance(e, dict) and e.get("type") == "tree"),
                                        key=lambda e: e.get("path") or "",
                                    )
                                    if (se.get("path") or "").strip("/")
                                    and not (se.get("path") or "").startswith(".")
                                    and (se.get("path") or "").strip("/").lower() not in REFACTOR_IGNORED_DIRS
                                ]
                                if subs:
                                    modules.extend(f"{name}/{sub}" for sub in subs)
                                    expanded = True
                        except Exception:
                            pass
                    if not expanded:
                        modules.append(name)
        except Exception:
            pass
        if modules:
            return list(dict.fromkeys(modules))
        try:
            groups = self._load_remote_features(sha)
            area_modules = []
            for cat, p_path, _ in groups:
                if p_path and "/" in p_path.removeprefix(".mtw/features/"):
                    area = p_path.removeprefix(".mtw/features/").split("/", 1)[0]
                    if area not in area_modules:
                        area_modules.append(area)
                elif cat and cat not in area_modules:
                    area_modules.append(cat)
            if area_modules:
                return area_modules
        except Exception:
            pass
        return ["."]

    def _should_dispatch_refactor(self, all_qa_sessions):
        ordered = [
            s for _, s in sorted(
                enumerate(all_qa_sessions),
                key=lambda pair: (pair[1].get("created_at") or "", pair[0]),
                reverse=True,
            )
        ]
        since_last = 0
        for s in ordered:
            if _is_sweep_qa_session(s):
                continue
            if _is_refactor_qa_session(s):
                break
            since_last += 1
        return since_last >= (QA_REFACTOR_EVERY - 1)

    def _should_dispatch_sweep(self, all_qa_sessions):
        """Due once QA_SWEEP_INTERVAL has passed since the last sweep (or since the first QA session)."""
        sweeps = [s for s in all_qa_sessions if _is_sweep_qa_session(s)]
        if any(s.get("status") in OPEN_STATUSES.split(",") for s in sweeps):
            return False
        stamps = [t for t in (parse_iso(s.get("created_at")) for s in (sweeps or all_qa_sessions)) if t]
        if not stamps:
            return False
        anchor = max(stamps) if sweeps else min(stamps)
        return self.io.now() - anchor >= QA_SWEEP_INTERVAL

    def _select_next_sweep_target(self, sha, all_qa_sessions):
        modules = self._gh_list_code_modules(sha)
        keywords = _module_keywords(self, sha)
        if not modules:
            return None
        last_swept = {}
        for s in all_qa_sessions:
            if not _is_sweep_qa_session(s):
                continue
            m = SWEEP_TARGET_RE.search((s.get("title") or "") + "\n" + (s.get("description") or ""))
            if m:
                last_swept[m.group(1)] = max(last_swept.get(m.group(1), ""), s.get("created_at") or "")
        mod = min(
            modules,
            key=lambda mod: (
                1 if _refactor_slug(mod) in last_swept else 0,
                last_swept.get(_refactor_slug(mod), ""),
                module_priority_rank(mod, keywords=keywords),
            ),
        )
        prio_rank = module_priority_rank(mod, keywords=keywords)
        return dict(
            mode="sweep",
            target_id=_refactor_slug(mod),
            module_path=mod,
            priority=PRIORITY_LABELS.get(prio_rank, "P1"),
            priority_rank=prio_rank,
        )

    def _build_sweep_session_description(self, nonce, sha, target):
        mod = target["module_path"]
        prio = target.get("priority") or PRIORITY_LABELS.get(
            module_priority_rank(mod, keywords=_module_keywords(self, sha)), "P1")
        prio_desc = {"P0": "核心重要模块", "P1": "重要业务模块", "P2": "次要辅助模块"}.get(prio, "重要业务模块")
        hours = int(QA_SWEEP_INTERVAL.total_seconds() // 3600)
        items = "".join(
            f"{idx}. `{cid}` {name}：{method}。提单：{kind}。\n"
            for idx, (cid, name, method, kind) in enumerate(SWEEP_CHECKLIST, 1)
        )
        return (
            f"MTW_QA_SESSION {self.scope} {nonce}\n\n"
            f"## 大模块定期维护重构（约每 {hours} 小时一次，单模块全清单只读审计）\n"
            f"- 维护目标 ID：`{target['target_id']}`\n"
            f"- **模块优先级**：{prio}（{prio_desc}）\n"
            f"- **审计代码范围**：`{mod}`（含其测试、文档、CI 作业与构建产物）\n"
            f"- **目标仓库与分支**：`{self.repository}` @ `{self.branch}`（派单时 HEAD：`{sha}`）\n\n"
            f"{budget_line('sweep')}\n"
            f"{self._exploration_scope_note(sha)}"
            f"仓库只读，只用 git/gh 只读查询和授权测试环境；除模糊测试项外无需等待或核对线上网页部署。\n\n"
            f"## 维护清单（逐项完成，每项约 15 分钟）\n"
            f"{items}\n"
            f"每项发现单独登记草案：一单一主题且目标文件不超过 8 个，附实测 SHA、路径、符号、基线或等价边界和验证方式。"
            f"优化项用 `--kind opt` 提 {QA_OPTIMIZATION_LABEL}。{PERFORMANCE_INTAKE}\n"
            f"报告逐项写结论：已登记发现 / 无发现 / 不适用（写原因）；到预算止损线时未完成的项列为缺口，由下次维护继续。\n"
        )

    def _select_next_refactor_target(self, sha, all_qa_sessions):
        modules = self._gh_list_code_modules(sha)
        keywords = _module_keywords(self, sha)
        active_lenses = (
            REFACTOR_LENSES + CLI_WORKFLOW_REFACTOR_LENSES
            if self.config.get("qa_surface") == "cli"
            else REFACTOR_LENSES
        )
        # Ties (including missing dates) prefer the later input, as in the original reverse sort.
        ordered_refactor = heapq.nlargest(
            30,
            ((i, row) for i, row in enumerate(all_qa_sessions)
             if _is_refactor_qa_session(row) and not _is_sweep_qa_session(row)),
            key=lambda pair: (pair[1].get("created_at") or "", pair[0]),
        )
        recent_targets = set()
        recent_modules = []
        recent_lenses = []
        for _, s in ordered_refactor:
            text = (s.get("title") or "") + "\n" + (s.get("description") or "")
            m = REFACTOR_TARGET_RE.search(text)
            if m:
                recent_targets.add(m.group(1))
            for mod in modules:
                if f"`{mod}`" in text or _refactor_slug(mod) in text:
                    if mod not in recent_modules:
                        recent_modules.append(mod)
            for lid, _, _ in active_lenses:
                if lid in text and lid not in recent_lenses:
                    recent_lenses.append(lid)

        ordered_lenses = sorted(
            active_lenses,
            key=lambda lens: (1 if lens[0] in recent_lenses else 0, recent_lenses.index(lens[0]) if lens[0] in recent_lenses else -1),
        )
        ordered_modules = sorted(
            modules,
            key=lambda mod: (
                1 if mod in recent_modules else 0,
                module_priority_rank(mod, keywords=keywords),
                recent_modules.index(mod) if mod in recent_modules else -1,
            ),
        )
        chosen = None
        for lens in ordered_lenses:
            for mod in ordered_modules:
                tid = f"{_refactor_slug(mod)}-{lens[0]}"
                if tid not in recent_targets:
                    chosen = (mod, lens, tid)
                    break
            if chosen:
                break
        if not chosen:
            if not ordered_modules or not ordered_lenses:
                return None
            mod = ordered_modules[0]
            lens = ordered_lenses[0]
            chosen = (mod, lens, f"{_refactor_slug(mod)}-{lens[0]}")
        mod, (lid, lname, lfocus), tid = chosen
        prio_rank = module_priority_rank(mod, keywords=keywords)
        siblings = [m for m in modules if m != mod][:8]
        return dict(
            mode="refactor",
            target_id=tid,
            module_path=mod,
            priority=PRIORITY_LABELS.get(prio_rank, "P1"),
            priority_rank=prio_rank,
            lens_id=lid,
            lens_name=lname,
            lens_focus=lfocus,
            sibling_modules=siblings,
        )

    def _build_refactor_session_description(self, nonce, sha, target):
        mod = target["module_path"]
        tid = target["target_id"]
        lid = target["lens_id"]
        lname = target["lens_name"]
        lfocus = target["lens_focus"]
        prio = target.get("priority") or PRIORITY_LABELS.get(
            module_priority_rank(mod, keywords=_module_keywords(self, sha)), "P1")
        prio_desc = {"P0": "核心重要模块", "P1": "重要业务模块", "P2": "次要辅助模块"}.get(prio, "重要业务模块")
        siblings = ", ".join(f"`{m}`" for m in target.get("sibling_modules") or []) or "（无其他同级目录）"
        return (
            f"MTW_QA_SESSION {self.scope} {nonce}\n\n"
            f"## 重构审计目标（单模块单视角只读代码审计）\n"
            f"- 重构目标 ID：`{tid}`\n"
            f"- **模块优先级**：{prio}（{prio_desc}）\n"
            f"- **审计代码范围**：`{mod}`（必要时对照兄弟模块排查重复/并行系统：{siblings}）\n"
            f"- **主审计视角**：`{lid}` — {lname}\n"
            f"- **审计重点**：{lfocus}\n"
            f"- **目标仓库与分支**：`{self.repository}` @ `{self.branch}`（派单时 HEAD：`{sha}`）\n\n"
            f"{budget_line('refactor')}\n"
            f"{self._exploration_scope_note(sha)}"
            f"无需等待或核对线上网页部署。仅有可核实收益（性能、内存/资源或代码质量优化：更直接、更简单、更少代码量且行为等价）时用 `--kind opt` 提 {QA_OPTIMIZATION_LABEL}，附实测 SHA、路径、符号、等价边界和验证方式。\n"
            f"{PERFORMANCE_INTAKE}\n"
        )

    def _select_next_qa_target(self, sha, all_qa_sessions):
        try:
            groups = self._exploration_catalog(sha)
        except Exception as error:
            import traceback
            self.report["qa_catalog_error"] = dict(type=type(error).__name__, stage=[
                f"{Path(frame.filename).stem}.{frame.name}:{frame.lineno}"
                for frame in traceback.extract_tb(error.__traceback__)
                if Path(frame.filename).parent == Path(__file__).parent])
            evidence = str(error).lower()
            for hint in ("http 401", "http 403", "http 404", "authentication", "gh auth login",
                         "duplicate catalog key", "invalid feature catalog identity", "part identity mismatch",
                         "invalid part key", "not a regular file", "timed out", "rate limit"):
                if hint in evidence:
                    self.report["qa_catalog_error"]["reason"] = hint
                    break
            self._block(self.control_id, "no_qa_feature_target")
            return None
        # Old sessions cover only the legacy focus. A path's own open issue always
        # wins, including when it is cooling down or waiting for a person.
        occupied, uncertain, last, categories = set(), set(), {}, {}
        category_keys = {cat: qa_history.digest(cat) for cat, _, _ in groups}
        for s in sorted(all_qa_sessions, key=lambda x: x.get("created_at") or ""):
            hint = self._qa_history_hints.get(s.get("id")) if s.get("status") == "done" else None
            if hint:
                last[hint[0]] = categories[hint[1]] = s.get("created_at") or ""
                continue
            if _is_refactor_qa_session(s):
                continue
            text = (s.get("title") or "") + "\n" + (s.get("description") or "")
            feature_id = _qa_feature(s)
            if not feature_id:
                continue
            try:
                path = qa_paths.read_marker(s)
            except ValueError:
                # A damaged open marker might own any path of this feature.
                # Don't create a replacement and orphan its existing ticket.
                if s.get("status") in OPEN_STATUSES.split(","):
                    uncertain.add(feature_id)
                continue
            path_id = path["id"] if path else None
            if (structured := qa_history.structured_target(s)) and structured != (feature_id, path_id):
                if s.get("status") in OPEN_STATUSES.split(","):
                    uncertain.add(feature_id)
                continue
            key = (feature_id, path_id)
            if s.get("status") in OPEN_STATUSES.split(","):
                occupied.add(key)
            last[qa_history.digest(*key)] = s.get("created_at") or ""
            desc_text = s.get("description") or ""
            for cat, _, _ in groups:
                if f"- **功能分类**：{cat}（" in desc_text or ("- **功能分类**：" not in desc_text and cat in text):
                    categories[category_keys[cat]] = s.get("created_at") or ""

        best = None
        gaps = self.report.setdefault("qa_gaps", {})
        # Selection has no side effects without a trial or an item. A single
        # target scan doesn't reserve slots, so equivalent paths share a lookup.
        workers = {}

        def pick_worker(path, isolated, supplemental):
            key = (isolated, supplemental, frozenset(path["requires"]) if path else None)
            if key not in workers:
                def eligible(worker):
                    if isolated:
                        return qa_paths.runner_supported(worker, isolated)
                    return ((not supplemental or qa_paths.supplemental_supported(worker, supplemental))
                            and qa_paths.supports(worker, path))

                workers[key] = self._select_worker("qa", predicate=eligible)
            return workers[key]

        doki = (self.repository, self.branch) == qa_paths.DOKI
        policy = getattr(self, "_exploration_policy", exploration_policy.policy_from_catalog({}))
        if getattr(self, "_recent_feature_sha", None) != sha:
            self._recent_feature_weights = exploration_policy.feature_weights(
                self.config.get("repo_dir"), sha, policy, now=self.io.now())
            self._recent_feature_sha = sha
        weights = self._recent_feature_weights
        active_ids = {feat["id"].strip() for cat, _, items in groups for feat in items
                      if isinstance(feat.get("id"), str) and feat["id"].strip()
                      and not exploration_policy.archive_reason(policy, cat, feat)}
        counts = exploration_policy.feature_counts(all_qa_sessions, active_ids, policy, now=self.io.now())
        for cat, p_path, items in groups:
            for feat in items:
                if exploration_policy.archive_reason(policy, cat, feat):
                    continue
                fid = (feat.get("id") or "").strip()
                if not fid or fid in uncertain:
                    continue
                try:
                    paths = qa_paths.paths_for(feat, doki, getattr(self, "_qa_profile_rules", None),
                                               getattr(self, "_qa_bindings", None))
                except ValueError:
                    self._block(self.control_id, "invalid_qa_paths:" + fid)
                    continue
                prio_rank, prio_label = feature_priority_rank(cat, feat, p_path, keywords=getattr(self, "_priority_keywords", None))
                for path in paths:
                    if exploration_policy.path_archive_reason(policy, fid, path):
                        continue
                    key = (fid, path["id"] if path else None)
                    requested = qa_paths.isolated_case(fid, path, path["requires"] if path else [],
                                                      getattr(self, "_qa_bindings", None)) if doki else None
                    capable = any(qa_paths.runner_supported(w, requested) for w in self._pool_status.get("qa", []))
                    if requested in qa_paths.FIXED_RUNNERS and not capable:
                        missing = ["isolated_qa:" + requested]
                        gaps[f"{fid}/{path['id']}"] = missing
                        continue
                    sup = qa_paths.supplemental_case(fid, path, path["requires"] if path else [],
                                                      getattr(self, "_qa_bindings", None)) if doki else None
                    sup_capable = any(qa_paths.supplemental_supported(w, sup) for w in self._pool_status.get("qa", [])) if sup else False
                    if sup and not sup_capable:
                        gaps[f"{fid}/{path['id']}"] = ["isolated_qa:" + sup]
                        continue
                    isolated = requested if capable else None
                    if doki and not isolated and path and (missing := [r for r in path["requires"] if r in qa_paths.UNAVAILABLE]):
                        gaps[f"{fid}/{path['id']}"] = missing
                        continue
                    if key in occupied:
                        continue
                    worker = pick_worker(path, isolated, sup)
                    if not worker:
                        if path and not any(qa_paths.supports(w, path) for w in self._pool_status.get("qa", [])):
                            gaps[f"{fid}/{path['id']}"] = path["requires"] or ["qa_paths"]
                        continue
                    seen_key = qa_history.digest(*key)
                    category_time = categories.get(category_keys[cat], "")
                    if seen_key not in last:
                        rank = (0, prio_rank, category_time, "")
                    else:
                        rank = (1, _qa_effective_revisit_key(last[seen_key], prio_rank), category_time)
                    rank = (exploration_policy.exploration_score(feat, weights, counts), *rank)
                    if best is None or rank < best[0]:
                        best = (rank, dict(category=cat, part_path=p_path, feature=feat,
                                           path=path, worker=worker, priority=prio_label, priority_rank=prio_rank))
        if best is None:
            self._note("qa_no_available_path")
            return None
        return best[1]

    def _build_qa_session_description(self, nonce, sha, target):
        feat = target["feature"]
        fid = feat["id"].strip()
        fname = feat.get("name", fid).strip()
        focus = feat.get("focus", "").strip()
        cat = target["category"]
        p_path = target.get("part_path") or ".mtw/features/index.json"
        prio = target.get("priority") or feature_priority_rank(cat, feat, p_path, keywords=getattr(self, "_priority_keywords", None))[1]
        prio_desc = {"P0": "核心重要模块", "P1": "重要业务模块", "P2": "次要边缘模块"}.get(prio, "重要业务模块")
        reg = feat.get("regression")
        reg_line = f"- **回归用例 ID**：`{reg['id']}`（优先级 {reg['priority']}）\n" if isinstance(reg, dict) else ""
        fixed_case = None
        if (self.repository, self.branch) == qa_paths.DOKI:
            fixed_case = qa_paths.isolated_case(fid, target.get("path"), (target.get("path") or {}).get("requires", []),
                                                 getattr(self, "_qa_bindings", None))
        schedule = qa_paths.dispatch_policy(getattr(self, "_qa_bindings", None))
        is_backend_path = fixed_case in schedule["backend_only"]
        is_cli_surface = self.config.get("qa_surface") == "cli" or is_backend_path
        default_expected = (
            "实测命令行路径核心契约正常完成，退出码、标准输出/错误流与状态回执准确，无未捕获异常或状态污染。"
            if is_cli_surface
            else "实测路径核心功能正常完成，无控制台未捕获报错或 4xx/5xx 失败。"
        )
        expected = reg["expected"] if isinstance(reg, dict) else default_expected
        path = target.get("path")
        if path:
            focus, expected = path["focus"], path["expected"]
        if isinstance(reg, dict):
            reg_line += f"- 前置条件：{reg.get('precondition', '')}，证据：{reg.get('evidence', '')}\n"
        second_criterion = (
            "2. " + schedule["criteria"]["backend"]
            if is_backend_path else
            "2. " + schedule["criteria"]["loopback-assets"]
            if fixed_case == "loopback-assets" else
            "2. 在树外隔离临时沙盒中实测（若仓库存在 `.mtw/verify/SKILL.md` 优先遵循其配方），无未捕获异常、凭据泄露或真实线上状态改动；故障注入须单列证据与恢复结果。"
            if is_cli_surface
            else "2. 页面与接口无未捕获控制台错误或非预期 4xx/5xx 异常。故障注入须单列证据与恢复结果。"
        )
        return (
            f"MTW_QA_SESSION {self.scope} {nonce}\n{qa_paths.marker(path)}"
            f"{qa_paths.policy_marker(sha, getattr(self, '_qa_bindings', None))}\n"
            f"## 探索目标（单功能单路径）\n"
            f"- **模块优先级**：{prio}（{prio_desc}）\n"
            f"- **功能分类**：{cat}（`{p_path}`）\n"
            f"- 功能 ID：`{fid}`（{fname}）\n"
            f"{reg_line}"
            f"- **目标仓库与分支**：`{self.repository}` @ `{self.branch}`（派单时 HEAD：`{sha}`）\n"
            f"- **实测路径**：{focus}\n\n"
            f"## 通过条件\n"
            f"1. {expected}\n"
            f"{second_criterion}\n\n"
            f"{budget_line('standard')}\n"
        )

    def _recover_pending_qa_creation(self, open_issues):
        raw = self._control_meta.get("mtw_native_qa_session")
        if not raw:
            return True
        rec = parse_json_str(raw)
        if not isinstance(rec, dict) or not rec.get("nonce"):
            self._block(self.control_id, "invalid_qa_session_creation_record")
            self._notify_system_block(self.control_id, "invalid_qa_session_creation_record")
            return False
        iid = rec.get("issue_id")
        marker = f"MTW_QA_SESSION {self.scope} {rec['nonce']}"
        self._ensure_descriptions(
            open_issues,
            predicate=lambda i: CONTROL_LABEL not in issue_labels(i),
        )
        matches = [i for i in open_issues if (i.get("description") or "").splitlines()[:1] == [marker]]
        if len(matches) > 1 or (iid and matches and matches[0]["id"] != iid):
            self._block(self.control_id, "duplicate_qa_session_creation")
            self._notify_system_block(self.control_id, "duplicate_qa_session_creation")
            return False
        if not iid and matches:
            iid = matches[0]["id"]
        now_ts = int(self.io.now().timestamp())
        raw_since = rec.get("since")
        fresh_since = isinstance(raw_since, (int, float)) and not isinstance(raw_since, bool) and 0 <= (now_ts - int(raw_since)) < POLICY["claim_grace_seconds"]
        if iid:
            item = self._get_issue(iid)
            meta = issue_meta(item)
            claim = parse_json_str(meta.get("mtw_native_claim"))
            if (item.get("id") != iid or item.get("project_id") != self.project
                    or item.get("creator_type") != "agent"
                    or item.get("creator_id") not in {self.explore_agent_id, self.dispatcher_id}
                    or (item.get("description") or "").splitlines()[:1] != [marker]
                    or meta.get("mtw_native_scope") not in (None, self.scope)):
                self._notify_system_block(self.control_id, "unfinished_qa_session_creation")
                return False
            if (
                meta.get("mtw_native_scope") == self.scope
                and is_explore_labels(issue_labels(item))
                and (
                    (item.get("status") == "done" and meta.get("mtw_consumed") == meta.get("mtw_ticket") and not self._issue_runs(iid, active=True))
                    or (isinstance(claim, dict) and claim.get("state") == "assigned" and claim.get("run_id"))
                    or (item.get("status") == "in_review" and INTAKE_STAGE in issue_labels(item)
                        and meta.get("mtw_intake_origin") == "explorebot" and bool(parse_intake_requests(meta.get("mtw_intake_requests"))))
                )
            ):
                self._delete_meta(self.control_id, "mtw_native_qa_session")
                return True
            if fresh_since:
                self.report["waiting"] += 1
                return False
            # Creation succeeded but its acknowledgement, label or scope write
            # was lost. Only complete (or retire empty carrier on) this exact, never-started session.
            try:
                target = qa_history.description_target(item, self.scope)
            except ValueError:
                target = None
            target_meta = {"mtw_native_scope": self.scope}
            if target:
                target_meta[qa_history.FEATURE_ID_KEY] = target[0]
                if target[1] is not None:
                    target_meta[qa_history.PATH_ID_KEY] = target[1]
            if (matches and item.get("status") == "todo" and not item.get("assignee_id")
                    and not item.get("blocked_count") and issue_labels(item) <= EXPLORE_LABELS
                    and all(key in target_meta and value == target_meta[key] for key, value in meta.items())
                    and not self._issue_runs(iid)):
                if self.dry_run or self._check_control_safe_for_write() or self._maintenance:
                    return False
                if self._control_meta.get("mtw_native_qa_session") != raw:
                    return False
                for key, value in target_meta.items():
                    if key not in meta:
                        self._set_meta(iid, key, value)
                if not is_explore_labels(issue_labels(item)):
                    self._add_label(iid, EXPLORE_LABEL)
                fresh = self._get_issue(iid)
                if (fresh.get("status") == "todo" and not fresh.get("assignee_id")
                        and is_explore_labels(issue_labels(fresh)) and not fresh.get("blocked_count")
                        and fresh.get("description") == item.get("description")
                        and issue_meta(fresh) == target_meta
                        and fresh.get("project_id") == self.project
                        and fresh.get("creator_id") in {self.explore_agent_id, self.dispatcher_id}):
                    matches[0].update(fresh)
                    self._delete_meta(self.control_id, "mtw_native_qa_session")
                    self._note("recovered_qa_session", issue=iid)
                    return True
            if (matches and item.get("status") == "in_review" and not item.get("assignee_id")
                    and not item.get("blocked_count") and issue_labels(item) <= (EXPLORE_LABELS | {INTAKE_STAGE})
                    and set(meta) <= {"mtw_native_scope", "mtw_intake_origin", "mtw_intake_requests"}
                    and meta.get("mtw_intake_origin") in (None, "explorebot")
                    and not self._issue_runs(iid)):
                if self.dry_run or self._check_control_safe_for_write() or self._maintenance:
                    return False
                if self._control_meta.get("mtw_native_qa_session") != raw:
                    return False
                parsed_reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
                if parsed_reqs:
                    if meta.get("mtw_native_scope") != self.scope:
                        self._set_meta(iid, "mtw_native_scope", self.scope)
                    if meta.get("mtw_intake_origin") != "explorebot":
                        self._set_meta(iid, "mtw_intake_origin", "explorebot")
                    if not is_explore_labels(issue_labels(item)):
                        self._add_label(iid, EXPLORE_LABEL)
                    if INTAKE_STAGE not in issue_labels(item):
                        self._add_label(iid, INTAKE_STAGE)
                    fresh = self._get_issue(iid)
                    if (fresh.get("status") == "in_review" and not fresh.get("assignee_id")
                            and is_explore_labels(issue_labels(fresh)) and INTAKE_STAGE in issue_labels(fresh)
                            and not fresh.get("blocked_count")
                            and fresh.get("description") == item.get("description")
                            and issue_meta(fresh).get("mtw_native_scope") == self.scope
                            and issue_meta(fresh).get("mtw_intake_origin") == "explorebot"
                            and bool(parse_intake_requests(issue_meta(fresh).get("mtw_intake_requests")))
                            and fresh.get("project_id") == self.project
                            and fresh.get("creator_id") in {self.explore_agent_id, self.dispatcher_id}):
                        matches[0].update(fresh)
                        self._delete_meta(self.control_id, "mtw_native_qa_session")
                        self._note("recovered_qa_session", issue=iid)
                        return True
                elif "mtw_intake_requests" not in meta:
                    if not is_explore_labels(issue_labels(item)):
                        self._add_label(iid, EXPLORE_LABEL)
                    if INTAKE_STAGE in issue_labels(item):
                        self._remove_label(iid, INTAKE_STAGE)
                    if meta.get("mtw_native_scope") != self.scope:
                        self._set_meta(iid, "mtw_native_scope", self.scope)
                    self._set_status(iid, "cancelled")
                    fresh = self._get_issue(iid)
                    if fresh.get("status") in ("cancelled", "canceled") and not fresh.get("assignee_id"):
                        matches[0].update(fresh)
                        self._delete_meta(self.control_id, "mtw_native_qa_session")
                        self._note("recovered_qa_session", issue=iid)
                        return True
            if isinstance(claim, dict) and claim.get("state") == "prepared":
                return False  # The ordinary claim recovery will bind or retire this ticket.
            retired = parse_json_str(meta.get("mtw_native_superseded"))
            if (isinstance(retired, list) and retired and not claim and item.get("status") == "todo"
                    and not item.get("assignee_id") and not item.get("blocked_count")
                    and is_explore_labels(issue_labels(item)) and meta.get("mtw_native_scope") == self.scope
                    and not self._issue_runs(iid) and not self._maintenance and not self.dry_run
                    and not self._check_control_safe_for_write() and self._control_meta.get("mtw_native_qa_session") == raw):
                self._delete_meta(self.control_id, "mtw_native_qa_session")
                return True
            self._block(iid, "unfinished_qa_session_creation")
            self._notify_system_block(iid, "unfinished_qa_session_creation", issue=item)
            return False
        age = now_ts - int(rec.get("since") or 0)
        misses = int(rec.get("misses") or 0) + 1
        if age >= POLICY["claim_grace_seconds"] and misses >= POLICY["claim_absence_reads"]:
            self._block(self.control_id, "creation_unknown")
            self._notify_system_block(self.control_id, "creation_unknown")
            return False
        rec["misses"] = misses
        self._set_meta(self.control_id, "mtw_native_qa_session", compact_json(rec))
        return False

    def _live_qa_gate(self):
        return self.config.get("qa_deploy_precheck") is True and (self.repository, self.branch) == qa_paths.DOKI

    def _verified_deployment(self, tip):
        from testbot_deploy import deployment, github_version, deploy_spec
        try:
            def remote(path):
                return self._read_github("api", f"repos/{self.repo}/{path}")
            spec = deploy_spec(self.config.get("repo_dir"), tip, remote)
            live = github_version(deployment(spec), tip, remote)
            if live != tip:
                self._note("catalog_only", tip=tip, deployed=live)
            return live
        except (OSError, ValueError, GitHubReadUnavailable, AttributeError):
            return None

    def _qa_deploy_runs(self, tip):
        url = f"repos/{self.repo}/actions/runs?branch={quote(self.branch, safe='')}&head_sha={tip}&per_page=20"
        runs, seen, total = [], set(), None
        for page in range(1, 51):
            response = self._read_github("api", url if page == 1 else f"{url}&page={page}")
            batch = response.get("workflow_runs") if isinstance(response, dict) else None
            if not isinstance(batch, list) or not all(
                    isinstance(r, dict) and isinstance(r.get("name"), str) for r in batch):
                raise GitHubReadUnavailable("Invalid deployment workflow response")
            count = response.get("total_count", len(batch))
            if type(count) is not int or count < len(runs) + len(batch) or (total is not None and total != count):
                raise GitHubReadUnavailable("Deployment history changed")
            total = count
            if total > len(batch):
                for row in batch:
                    if type(row.get("id")) is not int or row["id"] in seen:
                        raise GitHubReadUnavailable("Duplicate deployment page")
                    seen.add(row["id"])
            runs.extend(batch)
            if len(runs) == count or not batch:
                break
        if len(runs) != total:
            raise GitHubReadUnavailable("Incomplete deployment history")

        def rank(row):
            fields = tuple(row.get(k, 0) for k in ("run_number", "id", "run_attempt"))
            if not all(type(v) is int and v >= 0 for v in fields):
                raise GitHubReadUnavailable("Invalid deployment identity")
            return fields

        latest = {}
        for run in runs:
            if "deploy" not in run["name"].lower():
                continue
            if run.get("head_sha", tip) != tip:
                raise GitHubReadUnavailable("Unexpected deployment version")
            key = run.get("workflow_id") or run["name"]
            if not isinstance(key, (int, str)):
                raise GitHubReadUnavailable("Invalid deployment workflow")
            if key in latest and rank(run) == rank(latest[key]) and latest[key] != run:
                raise GitHubReadUnavailable("Ambiguous deployment history")
            if key not in latest or rank(run) > rank(latest[key]):
                latest[key] = run
        return list(latest.values())

    def _resume_verified_deployment(self, item):
        iid = item["id"]
        meta = issue_meta(item)
        ticket = meta.get("mtw_auto_deploy_ticket")
        if not parse_ticket(ticket) or ticket != meta.get("mtw_ticket"):
            return
        claim = parse_json_str(meta.get("mtw_native_claim"))
        item_labels = issue_labels(item)
        allowed_explore_labels = (
            EXPLORE_LABELS | SOURCE_LABELS | {NEED_HUMAN_LABEL, CREATOR_ROUTE_LABEL}
            | {lbl for lbl in item_labels if ATTEMPT_RE.fullmatch(lbl)}
        )
        ha = meta.get("mtw_human_action")
        active_human_action = bool(
            ha and (not isinstance(ha, str) or not parse_ticket(ha.partition(":")[0]) or ha.startswith(ticket + ":"))
        )
        if (ticket != meta.get("mtw_consumed") or meta.get("mtw_result") != ticket + ":awaiting_deploy"
                or meta.get("mtw_native_scope") != self.scope or meta.get("mtw_native_wait") != "deploy"
                or not isinstance(claim, dict) or claim.get("ticket") != ticket or claim.get("role") != "qa"
                or not claim.get("run_id") or item.get("creator_type") != "agent"
                or item.get("creator_id") not in ({self.dispatcher_id, self.explore_agent_id} | set(self.issue_origin_ids))
                or item.get("blocked_count")
                or item.get("status") not in ("todo", "in_progress", "blocked")
                or item.get("assignee_id") not in (None, self.tech_lead)
                or not (is_explore_labels(item_labels - {NEED_HUMAN_LABEL}) and NEED_HUMAN_LABEL in item_labels
                        and item_labels <= allowed_explore_labels)
                or active_human_action or str(meta.get("mtw_qa_action", "")).startswith(ticket + ":")
                or self._qa_repair_pending(item) or rsi_queue.PENDING in meta
                or meta.get("mtw_native_handoff") or self.dry_run or self._maintenance):
            return
        try:
            tip = self._gh_branch_tip()
            live = self._live_qa_gate()
            if live:
                if not self._verified_deployment(tip):
                    return
            else:
                runs = self._qa_deploy_runs(tip)
                if not runs or not all(r.get("status") == "completed" and r.get("conclusion") == "success" for r in runs):
                    return
            if self._gh_branch_tip() != tip:
                return
        except GitHubReadUnavailable:
            return
        history = self._issue_runs(iid)
        if (not any(r.get("id") == claim["run_id"] and r.get("agent_id") == claim.get("agent")
                    and r.get("status") == "completed" for r in history)
                or {r.get("id") for r in history} != set(claim.get("prior_run_ids", [])) | {claim["run_id"]}
                or any(r.get("status") not in RUN_TERMINAL for r in history)):
            return
        def unchanged():
            return (not self._check_control_safe_for_write() and not self._maintenance
                    and not self._issue_runs(iid, active=True) and self._issue_runs(iid) == history
                    and self._handoff_current(item, item["status"], item.get("assignee_id")))
        if not unchanged():
            return
        if item["status"] != "todo":
            self._set_status(iid, "todo")
            item = dict(item, status="todo")
        if item.get("assignee_id") and unchanged():
            self._assign(iid, unassign=True)
            item = dict(item, assignee_id=None)
        if not item.get("assignee_id") and unchanged():
            self._remove_label(iid, NEED_HUMAN_LABEL)
            restored = self._delete_meta(iid, "mtw_auto_deploy_ticket")
            self._note("deployment_recovered", issue=iid)
            if live:
                return restored

    # ------------------------------------------------------------------
    # Zero-token deterministic probes (Step 1 -> Issuebot intake)
    # ------------------------------------------------------------------
    def _probe_test_git_authorization(self):
        auth = self.config.get("test_git_authorization")
        if isinstance(auth, dict):
            return auth
        if self.runtime_home and (Path(self.runtime_home) / "native.json").is_file():
            try:
                nstate = multica_api.load(Path(self.runtime_home) / "native.json")
                if isinstance(nstate, dict) and isinstance(nstate.get("test_git_authorization"), dict):
                    return nstate["test_git_authorization"]
            except Exception:
                pass
        return None

    def _probe_catalog_summary(self, tip):
        """Read-only deterministic catalog freshness check without spending AI tokens."""
        repo_dir = self.config.get("repo_dir")
        if not repo_dir or not Path(repo_dir).is_dir():
            return None
        try:
            import feature_catalog as fc
            cfg = {
                "repo_dir": repo_dir,
                "workspace": self.workspace,
                "project": self.project,
                "repository": self.repository,
                "branch": self.branch,
            }
            test_auth = self._probe_test_git_authorization()
            if test_auth:
                cfg["test_git_authorization"] = test_auth
            return fc.catalog_summary(
                cfg,
                allow_local_ref=True,
                github_fallback=True,
                allow_scope_migration=True,
            )
        except Exception:
            return None

    def _probe_testcase_targets(self, tip, summary):
        """Return prioritized uncovered/stale feature targets for Testcasebot (P0 > P1 > P2)."""
        repo_dir = self.config.get("repo_dir")
        if not repo_dir or not Path(repo_dir).is_dir() or not isinstance(summary, dict):
            return []
        try:
            import publisher_plan
            state = {
                "repo_dir": repo_dir,
                "workspace": self.workspace,
                "project": self.project,
                "repository": self.repository,
                "branch": self.branch,
            }
            test_auth = self._probe_test_git_authorization()
            if test_auth:
                state["test_git_authorization"] = test_auth
            history = self._list_issues(include_closed=True)
            history = [row for row in history if TESTCASE_LABEL in issue_labels(row)
                       and issue_meta(row).get("mtw_native_scope") == self.scope]
            return publisher_plan.recommended_targets(state, summary, limit=5, history=history) or []
        except Exception:
            return []

    def _probe_verify_skill_drift(self, tip):
        """Read-only zero-token drift check for target repo `.mtw/verify/` skill."""
        repo_dir = self.config.get("repo_dir")
        if not repo_dir or not Path(repo_dir).is_dir():
            return None
        try:
            import verify_skill as vs
            rev = tip if (tip and (Path(repo_dir) / ".git").exists()) else None
            return vs.probe_verify_skill_drift(repo_dir, rev=rev)
        except Exception:
            return None

    def _create_explore_intake_carrier(self, *, drafts, tip):
        """Step 1 (Explorebot): stage one unassigned mtw:intake:pending carrier for Dispatchbot -> Issuebot."""
        if not drafts or self._check_control_safe_for_write() or self._maintenance or self._exploration_closed():
            return False
        nonce = uuid.uuid4().hex
        now_ts = int(self.io.now().timestamp())
        compact_items = [{k: v for k, v in d.items() if k != "body"} for d in drafts]
        req_payload = compact_json({
            "version": 1,
            "ticket": f"explore.{nonce}",
            "source": "explorebot",
            "items": compact_items,
        })
        kinds_summary = ", ".join(sorted({d["kind"] for d in drafts}))
        short_tip = (tip or "head")[:8]
        title = multica_api.issue_title(f"intake:{kinds_summary}:{short_tip}", "explore")
        sections = [
            f"MTW_QA_SESSION {self.scope} {nonce}",
            f"- 仓库：`{self.repository}`（目标分支 `{self.branch}`，HEAD：`{tip or '-'}`）",
            "- 探索模式：`qa_mode=unified_intake`（Explorebot 第一步统一提单请求，由 Dispatchbot 派给 Issuebot 查重并正式建单）",
            f"- 草案数量：{len(drafts)}（类型：{kinds_summary}）",
            "",
        ]
        for entry in drafts:
            sections.append(f"<!-- MTW_INTAKE_DRAFT {entry['id']} -->")
            sections.append(f"## [{entry['kind']}] {entry['title']}")
            sections.append(entry["body"])
            sections.append(f"<!-- /MTW_INTAKE_DRAFT {entry['id']} -->")
            sections.append("")
        desc = "\n".join(sections).strip() + "\n"
        rec = dict(nonce=nonce, since=now_ts, state="prepared", issue_id=None, misses=0)
        self._set_meta(self.control_id, "mtw_native_qa_session", compact_json(rec))
        self._verify_control()
        if self._exploration_closed():
            self._delete_meta(self.control_id, "mtw_native_qa_session")
            return False
        if self.dry_run:
            self._note("dry_create_unified_intake", kinds=kinds_summary, count=len(drafts), title=title)
            return True
        self._consume_write()
        carrier_priority = min(
            (resolve_issue_priority(d.get("priority"), kind=d.get("kind")) for d in drafts),
            key=lambda p: ISSUE_PRIORITY_RANK.get(p, 99),
            default="medium",
        )
        created = self.io.cli(
            "issue", "create",
            "--project", self.project,
            "--status", "in_review",
            "--title", title,
            "--priority", carrier_priority,
            "--description-stdin",
            "--pr-auto-complete", "off",
            stdin=desc,
        )
        iid = created["id"]
        rec["issue_id"] = iid
        self._set_meta(self.control_id, "mtw_native_qa_session", compact_json(rec))
        self._set_meta(iid, "mtw_native_scope", self.scope)
        self._set_meta(iid, "mtw_intake_origin", "explorebot")
        self._set_meta(iid, "mtw_intake_requests", req_payload)
        self._add_label(iid, EXPLORE_LABEL)
        self._add_label(iid, INTAKE_STAGE)
        self._delete_meta(self.control_id, "mtw_native_qa_session")
        self._note("unified_intake_queued", issue=iid, kinds=kinds_summary, count=len(drafts))
        return True

    def _collect_probe_drafts(self, tip, open_issues, qa_items):
        """Collect zero-token deterministic probe drafts (`catalog`, `testcase`, and `.mtw/verify/` maintain)."""
        drafts = []
        if not tip:
            return drafts
        import verify_skill as vs

        summary = self._probe_catalog_summary(tip)
        if isinstance(summary, dict):
            # 1. Incremental Feature Catalog update (at most 1 open catalog issue)
            if self.scan_publish in ("split", "allow") and summary.get("status") in ("missing", "empty", "behind", "scope_mismatch"):
                has_open_catalog = any(
                    CATALOG_LABEL in issue_labels(i) and CONTROL_LABEL not in issue_labels(i)
                    for i in open_issues
                )
                if not has_open_catalog:
                    short_tip = tip[:8]
                    old_head = summary.get("head") or "none"
                    draft_id = f"cat-{short_tip}"
                    draft_title = multica_api.issue_title(f"更新功能清单 ({short_tip})", "catalog")
                    extra_scope_line = (
                        [f"- Scope 迁移：旧 scope `{summary.get('previous_scope')}` → 当前 scope `{self.scope}`（同步更新 `index.json` 与全部 `part-*.json` 的 `scope` 字段）"]
                        if summary.get("status") == "scope_mismatch"
                        else []
                    )
                    body = "\n".join([
                        "### 目标与范围",
                        f"- 目标分支：`{self.branch}`",
                        f"- 目标提交：`{tip}`（上一清单基线：`{old_head}`，当前状态：`{summary.get('status')}`）",
                        "- 写入清单路径：`.mtw/features/index.json`（旧 scope 索引仅供迁移读取，禁止继续写入）。",
                        f"- 发布模式：`{self.scan_publish}`",
                        *extra_scope_line,
                        "",
                        "### 验收标准",
                        "- 仅修改 `.mtw/features/**`（严禁改动业务源码或测试代码），排除 `.mtw/features/**` 与 `.mtw/tests/**` 自身提交。",
                        "- 标注每个功能的 `priority`（P0/P1/P2）及稳定 feature ID，通过 `feature_catalog.py` 确定性校验。",
                        "- 发布目录只保留 index.json 与它引用的分片；删分类或改名时同步删除失去引用的旧分片，迁移已核对的同仓库同分支旧索引和分片后移除旧文件。",
                        "- 通过后直接进入 Verifybot 确定性校验与 PR/合并交付（跳过代码 Review）。",
                    ])
                    drafts.append({"id": draft_id, "kind": "catalog", "title": draft_title, "priority": "P0", "body": body})
                    return drafts  # Refresh catalog before queueing testcase probes on stale catalog

        open_testcases_all = [
            i for i in open_issues
            if TESTCASE_LABEL in issue_labels(i) and CONTROL_LABEL not in issue_labels(i)
        ]
        if open_testcases_all:
            self._ensure_descriptions(open_testcases_all, ignore_errors=True)
        open_verify_skill = [i for i in open_testcases_all if vs.is_verify_skill_maintain_issue(i)]
        open_testcases = [i for i in open_testcases_all if not vs.is_verify_skill_maintain_issue(i)]

        # 2. Uncovered / stale Testcase gaps (P0 > P1 > P2, capped at 3 open testcase issues)
        if isinstance(summary, dict) and self.test_publish == "allow" and summary.get("status") in ("valid", "behind"):
            if len(open_testcases) < 3:
                targets = self._probe_testcase_targets(tip, summary)
                open_text = "\n".join((i.get("title") or "") + "\n" + (i.get("description") or "") for i in open_testcases)

                def _has_open_testcase(fid_str: str) -> bool:
                    pat = re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(fid_str)}(?![A-Za-z0-9._-])")
                    return bool(pat.search(open_text))

                selected = next(
                    (
                        t for t in targets
                        if str(t.get("id") or "").strip() and not _has_open_testcase(str(t.get("id")).strip())
                    ),
                    None,
                )
                if selected:
                    fid = selected["id"].strip()
                    prio = selected.get("priority") or "P1"
                    status_tag = selected.get("status") or "missing"
                    layers = list(selected.get("layers") or ["unit", "integration", "e2e"])
                    draft_id = f"tc-{fid[:24]}"
                    draft_title = multica_api.issue_title(f"[{prio}] {fid} 补充自动化测试用例", "testcase")
                    body = "\n".join([
                        "### 目标与范围",
                        f"- 功能 ID：`{fid}`（{selected.get('name') or fid}）",
                        f"- 重要度：`{prio}` ｜ 当前覆盖状态：`{status_tag}`",
                        f"- 分类：`{selected.get('category') or '-'}` ｜ 目标提交：`{tip}`",
                        f"- 建议测试层级：{', '.join(layers)}（按功能特性补齐单测、集成测试和/或 E2E，并更新 `.mtw/tests/manifest.json`）",
                        f"- 归档排除路径：{', '.join(selected.get('excluded_paths') or []) or '无'}；仅补未归档功能，不恢复已归档链路。",
                        "",
                        "### 验收标准",
                        "- 严禁修改业务源码；仅允许在测试白名单路径与 `.mtw/tests/manifest.json` 内新增/修复用例。",
                        "- 全部受影响与新增测试在干净工作树全绿通过，不得跳过或削弱断言。",
                        "- 若实测发现真实产品缺陷，不越权修改业务代码，通过 `intake_handoff.py` 交 Issuebot 另提 bug 单。",
                        "- 通过 Reviewbot 代码审查与 Verifybot PR/CI 门禁后合并。",
                    ])
                    drafts.append({
                        "id": draft_id,
                        "kind": "testcase",
                        "title": draft_title,
                        "priority": prio,
                        "feature_id": fid,
                        "test_layers": layers,
                        "body": body,
                    })

        # 3. Automatic `.mtw/verify/` skill bootstrap or drift maintenance (at most 1 open verify-skill issue)
        if self.test_publish == "allow" and not open_verify_skill:
            probe = self._probe_verify_skill_drift(tip)
            if isinstance(probe, dict) and probe.get("needs_maintain"):
                short_tip = tip[:8]
                prio = probe.get("priority") or "P1"
                is_create = probe.get("action") == "create" or probe.get("status") == "missing"
                draft_id = f"vs-{short_tip}"
                if is_create:
                    draft_title = multica_api.issue_title(f"[{prio}] 初始化验证技能 .mtw/verify ({short_tip})", "testcase")
                    body_lines = [
                        f"{vs.VERIFY_SKILL_MAINTAIN_MARKER} create",
                        "",
                        "### 目标与范围",
                        f"- 目标分支：`{self.branch}` ｜ 目标提交：`{tip}`",
                        "- 当前状态：`missing`（目标仓库尚无 `.mtw/verify/SKILL.md`，缺省执行首次初始化创建）",
                        f"- 功能清单 `.mtw/features/index.json`：{'已存在（优先引用，勿另建重复功能清单）' if probe.get('feature_catalog_present') else '不存在（可在 `.mtw/verify/features/` 补充核心 P0 旅程）'}",
                        "",
                        "### 验收标准",
                        "- 仅允许新增/修改目标仓库 `.mtw/verify/**`（严禁改动业务源码或单元/集成/E2E 测试代码）。",
                        "- 先运行 `verify_skill.py guide --mode create --repo-dir <工作树>`，访谈仓库入口、启动命令、Doctor 健康检查、驱动配方、树外取证与精准清理，生成 `.mtw/verify/SKILL.md` 与 `.mtw/verify/manifest.json`（`last_verified_sha` 填入当前已实测基线提交，严禁硬编码凭据或占位符）。",
                        "- 交付前必须按新生成的 `.mtw/verify/SKILL.md` 端到端实测一遍（Launch → Doctor → Drive 至少 1 条核心旅程 → 仓库外 Evidence → Cleanup，并确认清理后证据完整留存）。",
                        "- 通过 `dev_checks.py`（自动执行 `verify_skill.py validate --strict`）并经 Reviewbot 代码审查与 Verifybot PR/CI 门禁合入。",
                    ]
                else:
                    old_sha = probe.get("last_verified_sha") or "none"
                    reasons_str = ", ".join(probe.get("reasons") or [probe.get("status") or "stale"])
                    changed_sample = list(probe.get("high_signal_paths") or probe.get("changed_paths") or [])[:12]
                    draft_title = multica_api.issue_title(f"[{prio}] 维护验证技能 .mtw/verify ({short_tip})", "testcase")
                    body_lines = [
                        f"{vs.VERIFY_SKILL_MAINTAIN_MARKER} maintain",
                        "",
                        "### 目标与范围",
                        f"- 目标分支：`{self.branch}` ｜ 目标提交：`{tip}`",
                        f"- 上次验证基线：`{old_sha}` ｜ 漂移状态：`{probe.get('status')}`（触发原因：`{reasons_str}`）",
                        f"- 累计提交：`{probe.get('commits', 0)}` ｜ 变更文件数：`{probe.get('changed_count', 0)}`",
                    ]
                    if changed_sample:
                        body_lines.append(f"- 重点变更路径：`{', '.join(changed_sample)}`")
                    body_lines.extend([
                        "",
                        "### 验收标准",
                        "- 仅允许修改目标仓库 `.mtw/verify/**`（严禁改动业务源码或单元/集成/E2E 测试代码）。",
                        "- 先运行 `verify_skill.py guide --mode maintain --repo-dir <工作树>`，完成源码增量核查与必做的 Live Pass（异常后必跑 Doctor、Cleanup 后核实树外证据仍保留、失败残留必清理）。",
                        "- 修复过时的启动命令、健康检查、驱动配方或 helpers 后重新 Live Pass 验证；即使源码与实测均无漂移，也须推进 `.mtw/verify/manifest.json` 的 `last_verified_sha` 至当前已实测基线提交。",
                        "- 若 Live Pass 发现真实业务行为损坏（产品回归），严禁弱化或删除 verify skill 验证路径，须通过 `intake_handoff.py` 交 Issuebot 另提 `bug` 单。",
                        "- 通过 `dev_checks.py`（自动执行 `verify_skill.py validate --strict`）并经 Reviewbot 代码审查与 Verifybot PR/CI 门禁合入。",
                    ])
                drafts.append({
                    "id": draft_id,
                    "kind": "testcase",
                    "title": draft_title,
                    "priority": prio,
                    "body": "\n".join(body_lines),
                })
        return drafts

    def _next_qa_session(self, tip, history, *, allow_feature=True, planned_keys=None):
        """Select one session. Only intake supplies a set of keys for the current batch."""
        sweep_worker = None
        if self._should_dispatch_sweep(history):
            sweep_worker = self._select_worker("qa", predicate=lambda w: w.get("has_qa_sweep", False))
        sweep = self._select_next_sweep_target(tip, history) if sweep_worker else None
        refactor_worker = None
        if not sweep and self._should_dispatch_refactor(history):
            refactor_worker = self._select_worker("qa", predicate=lambda w: w["has_qa_refactor"])

        nonce = uuid.uuid4().hex
        since = int(self.io.now().timestamp()) if planned_keys is None else None
        refactor = self._select_next_refactor_target(tip, history) if refactor_worker else None
        feature_id = path_id = key = None
        if sweep:
            worker, target = sweep_worker, sweep
            subject = f"sweep:{target['target_id']}"
            build = self._build_sweep_session_description
        elif refactor:
            worker, target = refactor_worker, refactor
            key = ("refactor", target["target_id"])
            subject = f"refactor:{target['target_id']}"
            build = self._build_refactor_session_description
        else:
            if not allow_feature:
                return None
            target = self._select_next_qa_target(tip, history)
            if not target:
                return None
            worker = target["worker"]
            feature_id = target["feature"]["id"].strip()
            path_id = target["path"]["id"] if target["path"] else None
            key = ("feature", feature_id, path_id)
            subject = feature_id
            build = self._build_qa_session_description

        if planned_keys is not None and key is not None:
            if key in planned_keys:
                return None
            planned_keys.add(key)
        title = multica_api.issue_title(subject, "explore")
        if path_id is not None:
            title += " / " + path_id
        return dict(nonce=nonce, since=since, worker=worker, priority=target.get("priority"),
                    feature_id=feature_id, path_id=path_id, title=title, body=build(nonce, tip, target))

    def _explore_intake_pending(self, open_issues):
        # Wait if an Explorebot intake carrier is already open (including need-human / blocked).
        return any(
            CONTROL_LABEL not in issue_labels(i)
            and i.get("status") in OPEN_STATUSES.split(",")
            and issue_meta(i).get("mtw_native_scope") in (None, "", self.scope)
            and issue_meta(i).get("mtw_intake_origin") == "explorebot"
            for i in open_issues
        )

    def _explore_slots(self, open_issues, qa_items):
        open_findings = sum(
            1 for i in open_issues
            if ({"mtw:type:bug", QA_OPTIMIZATION_LABEL} & issue_labels(i))
            and CONTROL_LABEL not in issue_labels(i)
        )
        if open_findings >= 15:
            self._note("qa_paused_findings_cap", open_findings=open_findings)
            return 0
        open_explore_work = [
            i for i in qa_items
            if issue_meta(i).get("mtw_intake_origin") != "explorebot"
        ]
        qa_pool = [
            w for w in self._pool_status.get("qa", [])
            if not w["reasons"] and not w.get("paused") and not (w.get("cooldown_until") or 0) > 0
        ]
        qa_capacity = sum(max(0, int(w.get("limit", 1))) for w in qa_pool)
        return min(max(0, qa_capacity - len(open_explore_work)), 6)

    def _explore_batch_size(self, count):
        percent = parse_explore_percent(self._control_meta.get(EXPLORE_PERCENT_KEY))
        return min((count * percent + 50) // 100, EXPLORE_BATCH_LIMIT)

    def _wake_idle_explorer(self, open_issues):
        """After dispatch, request one early planning pass through the bound QA rule."""
        from dispatch_runtime import exploration_wake_due

        rule = self._autopilots.get("qa")
        if (not rule or rule.get("status") != "active" or rule.get("assignee_id") != self.explore_agent_id
                or not self.pools.get("issue") or not self.pools.get("qa")
                or not (self.require_live_trigger or self.dry_run)
                or self.report["pending_or_running"] > int(bool(self.task_id))
                or self.writes >= self.write_limit or self._maintenance or self._exploration_closed()
                or self._control_meta.get("mtw_native_qa_session") or self.report.get("quota_recovery_pending")):
            return
        qa_health = parse_json_str(self._control_meta.get("mtw_native_qa_health"))
        if isinstance(qa_health, dict):
            qa_utc = parse_iso(qa_health.get("utc"))
            if qa_utc is not None and 0 <= (self.io.now() - qa_utc).total_seconds() < 1500:
                if qa_health.get("deployment_wait") or qa_health.get("qa_catalog_error"):
                    return
                idle_tip = qa_health.get("idle_tip")
                if valid_sha(idle_tip):
                    try:
                        if self._gh_branch_tip() == idle_tip:
                            return
                    except GitHubReadUnavailable:
                        pass
        # Pool inspection can be skipped on an entirely empty dispatch queue.
        if not self._pool_status:
            self._inspect_pools()
        if (any(w["occupied"] or w["reserved"] for w in self._pool_status.get("qa", []))
                or not self._select_worker("qa") or not self._select_worker("issue")):
            return

        with multica_api.uncached_reads():
            if self.writes:
                open_issues = self._list_issues(include_closed=False)
            if self._explore_intake_pending(open_issues):
                return
            items = self._qa_work_items(open_issues)
            # Cooldowns consume their usual planning slots, but cannot keep an
            # otherwise idle pool from using the remaining slots.
            waits = {iid for ids in self.report.get("qa_waits", {}).values() for iid in ids}
            if any(i["id"] not in waits or i.get("assignee_id") for i in items):
                return
            slots = self._explore_slots(open_issues, items)
            if not self._explore_batch_size(slots) or not exploration_wake_due(
                    self.io.cli, rule, self.config, self.io.now()):
                return
            with self._control_lifecycle_lock() as locked:
                if (not locked or self._check_control_safe_for_write() or self._maintenance
                        or self._exploration_closed() or self._control_meta.get("mtw_native_qa_session")
                        or not self._explore_batch_size(slots)):
                    return
                if self.dry_run:
                    self.report["idle_exploration"] = {"status": "would_request"}
                    return
                self._consume_write()
                reply = self.io.cli("autopilot", "trigger", rule["id"])
                run = reply.get("run", reply)
                self.report["idle_exploration"] = {"status": run.get("status", "requested"),
                                                   "run_id": run.get("id") or reply.get("run_id")}

    def _plan_unified_explore_intake(self, open_issues, qa_items):
        """Step 1 (Explorebot): plan catalog, testcase, and AI explore drafts -> single Issuebot intake carrier."""
        if self._exploration_closed() or self._maintenance == "handoff-only":
            return
        if (self.write_limit - self.writes) < 10:
            return
        if self._explore_intake_pending(open_issues):
            self._note("unified_intake_pending_existing")
            return
        tip = self._gh_branch_tip()
        self._last_qa_tip = tip
        drafts = self._collect_probe_drafts(tip, open_issues, qa_items)
        probe_count = len(drafts)
        explore_slots = self._explore_slots(open_issues, qa_items)

        maximum = self._explore_batch_size(explore_slots)
        if maximum:
            all_issues = [
                i for i in self._list_issues(include_closed=True)
                if is_explore_labels(issue_labels(i))
                and issue_meta(i).get("mtw_native_scope") in (None, "", self.scope)
                and issue_meta(i).get("mtw_intake_origin") != "explorebot"
            ]
            self._qa_history_hints = qa_history.prepare(self, all_issues)
            virtual_issues = list(all_issues)
            now_iso = self.io.now().strftime("%Y-%m-%dT%H:%M:%SZ")
            planned_keys = set()
            for _ in range(explore_slots):
                session = self._next_qa_session(tip, virtual_issues, planned_keys=planned_keys)
                if not session:
                    break
                draft_id = f"exp-{session['nonce'][:10]}"
                draft = {
                    "id": draft_id,
                    "kind": "explore",
                    "title": session["title"],
                    "priority": session["priority"] or "P1",
                }
                if session["feature_id"] is not None:
                    draft["feature_id"] = session["feature_id"]
                    if session.get("path_id") is not None:
                        draft["path_id"] = session["path_id"]
                draft["body"] = session["body"]
                drafts.append(draft)
                # No further candidate can affect how many drafts survive or
                # which prefix is retained. Avoid another catalog/module scan.
                if self._explore_batch_size(len(drafts) - probe_count) == maximum:
                    break
                virtual_meta = {"mtw_native_scope": self.scope}
                if session["feature_id"] is not None:
                    virtual_meta[qa_history.FEATURE_ID_KEY] = session["feature_id"]
                    if session.get("path_id") is not None:
                        virtual_meta[qa_history.PATH_ID_KEY] = session["path_id"]
                virtual_issues.append({
                    "id": f"virtual-{draft_id}",
                    "status": "todo",
                    "title": session["title"],
                    "description": session["body"],
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "labels": [{"name": EXPLORE_LABEL}],
                    "metadata": virtual_meta,
                })

        # Scale against the existing candidate budget, then enforce the packaged ceiling.
        # This keeps saved percentages from reducing an already capped batch a second time.
        eligible = len(drafts) - probe_count
        keep = self._explore_batch_size(eligible)
        if keep < eligible:
            del drafts[probe_count + keep:]
            percent = parse_explore_percent(self._control_meta.get(EXPLORE_PERCENT_KEY))
            self._note("explore_scaled", percent=percent, eligible=eligible, kept=keep)
        if drafts:
            self._explore_intake_created = True
            self._create_explore_intake_carrier(drafts=drafts, tip=tip)

    def _settle_and_dispatch_explore_items(self, open_issues, qa_items, creation_clear, pending):
        """Standalone QA lane, without a shared development queue."""
        qa = self._settle_explore_and_intake(qa_items, creation_clear, pending)
        return self._dispatch_qa_sessions(**qa)

    def _continue_qa(self, item, claim, run):
        """A completed QA progress report gets a bounded continuation, never a worker cooldown."""
        ticket = claim["ticket"]
        try:
            previous = qa_paths.resume_record(item)
            path = qa_paths.read_marker(item)
        except ValueError:
            self._blocked_handoff(item, "invalid_qa_resume")
            return
        if not previous and ((self.repository, self.branch) != qa_paths.DOKI or not path
                             or path["profile"] == "guest" or claim.get("isolated_case")):
            return self._handle_terminal_without_result(item, claim, run)
        # An agent can move after the run. Only the run's runtime proves the original machine.
        runtime_id = run.get("runtime_id")
        daemon = runtime_id and self._runtimes_by_id.get(runtime_id, {}).get("daemon_id")
        if not daemon:
            self._blocked_handoff(item, "qa_resume_machine_unknown")
            return
        if previous and claim.get("qa_restart") is True:
            target = self._qa_restart(item, previous)
            if target and target["agent"] == claim["agent"] and target["daemon"] == daemon:
                previous = None
        if previous and (previous["agent"] != claim["agent"] or previous["daemon"] != daemon):
            self._blocked_handoff(item, "qa_resume_machine_unknown")
            return
        # Replay a partially written handoff once. A new ticket after manual release starts a new budget.
        count = 1
        if previous:
            count = previous["count"]
            if previous["ticket"] != ticket:
                count = 1 if count == qa_paths.RESUME_LIMIT else count + 1
        progress = dict(issue=item["id"], ticket=ticket, daemon=daemon, run=run["id"], count=count)
        reads = parse_json_str(issue_meta(item).get("mtw_qa_reads"))
        if previous and previous["ticket"] == ticket:
            if "read_only" in previous:
                progress["read_only"] = previous["read_only"]
        elif (isinstance(reads, dict) and reads.get("ticket") == ticket and reads.get("run") == run["id"]
              and reads.get("safe") is True and not claim.get("qa_restart")
              and (reason := qa_paths.portable_reason(item))
              and issue_meta(item).get("mtw_qa_retry_reason") == ticket + ":" + reason):
            from qa_read_health import restart_failure
            prior = previous.get("read_only") if previous else []
            if (restart_failure(reads, reason) and isinstance(prior, list)
                    and len(prior) == len(claim.get("prior_run_ids", [])) and set(prior) == set(claim.get("prior_run_ids", []))
                    and len(prior) % qa_paths.RESUME_LIMIT == count - 1 and run["id"] not in prior):
                progress["read_only"] = [*prior, run["id"]]
        record = compact_json(progress)
        if count >= qa_paths.RESUME_LIMIT:
            if issue_meta(item).get(qa_paths.RESUME_KEY) != record:
                saved = self._set_meta(item["id"], qa_paths.RESUME_KEY, record)
                if not self.dry_run:
                    item = saved
                    if (issue_meta(item).get(qa_paths.RESUME_KEY) != record or issue_meta(item).get("mtw_ticket") != ticket
                            or item.get("assignee_id") != claim["agent"] or item.get("status") != "in_progress"
                            or issue_meta(item).get("mtw_result") != ticket + ":retry"):
                        return
            self._escalate_human(item, "qa_resume_exhausted", ticket=ticket, consume=True)
            return
        self._complete_handoff(item, ticket=ticket, next_status="todo", unassign=True,
                               extra_meta={"mtw_native_retries": "0", qa_paths.RESUME_KEY: record},
                               clear_meta=("mtw_native_wait", "mtw_native_deploy_wait", "mtw_qa_retry"))
        return self._released_retry(item, claim, run, "qa_resume")

    def _settle_explore_and_intake(self, qa_items, creation_clear, pending, *, pending_intake=()):
        # Phase 1: handle in-flight / terminal QA & Issuebot-intake sessions
        unassigned_todo = []
        pending_intake = list(pending_intake)
        activity = self._claim_activity(qa_items)
        deploy_waiting = []
        deploy_tip = None
        deploy_unavailable = False
        for item in qa_items:
            with self._isolate_issue(item):
                if not self._assigned_claim(item):
                    self._ensure_description(item)
                handled, recovered = self._recover_unassigned(item)
                if handled:
                    if not recovered or recovered.get("assignee_id") or recovered.get("blocked_count"):
                        continue
                    item = recovered
                meta = issue_meta(item)
                if self._needs_handoff_recovery(meta):
                    ready = self._resume_consumed_handoff(item)
                    if ready and INTAKE_STAGE in issue_labels(ready) and ready.get("status") == "in_review" and not ready.get("assignee_id"):
                        pending_intake.append(ready)
                    elif ready and issue_meta(ready).get("mtw_native_wait") == "deploy":
                        deploy_waiting.append(ready)
                    continue
                claim = parse_json_str(meta.get("mtw_native_claim"))
                if item.get("assignee_id") and isinstance(claim, dict) and claim.get("ticket") != meta.get("mtw_consumed"):
                    state, run = self._recover_or_wait_claim(item, claim, activity.get(item["id"]))
                    if state == "active":
                        preflight = parse_json_str(meta.get("mtw_native_preflight"))
                        if ("mtw_native_deploy_wait" in meta and isinstance(preflight, dict)
                                and claim.get("role") == "qa" and claim.get("run_id") and run
                                and run.get("id") == claim["run_id"] and run.get("agent_id") == claim.get("agent")
                                and preflight.get("ticket") == claim.get("ticket") == meta.get("mtw_ticket")
                                and preflight.get("agent", claim["agent"]) == claim["agent"]
                                and preflight.get("run", run["id"]) == run["id"]
                                and preflight.get("status") in ("ok", "ready")
                                and meta.get("mtw_native_wait") != "deploy"
                                and not str(meta.get("mtw_result", "")).startswith(claim["ticket"] + ":")
                                and not ticket_actions(meta, claim["ticket"])):
                            with multica_api.uncached_reads():
                                live = self._issue_runs(item["id"], active=True)
                                if (active_claim_run(claim, live) == run["id"]
                                        and not self._check_control_safe_for_write()
                                        and self._handoff_current(item, item["status"], claim["agent"])):
                                    self._delete_meta(item["id"], "mtw_native_deploy_wait")
                        continue
                    if state != "terminal" or not run:
                        continue
                    item = self._terminal_snapshot(item, claim, run)
                    if item is None:
                        continue
                    meta = issue_meta(item)
                    self._release_worker_slot(claim.get("agent"), item["id"])
                    ticket = claim["ticket"]
                    result = terminal_result(ticket, meta.get("mtw_result"), run, meta=meta)
                    if claim.get("role") == "issue":
                        if result == "done":
                            self.report["unconsumed_handoffs"] += 1
                            reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
                            expected_ids = {entry["id"] for entry in reqs["items"]} if reqs else None
                            receipt = parse_intake_receipt(
                                meta.get("mtw_intake_receipt"),
                                expected_ticket=ticket,
                                expected_ids=expected_ids,
                            )
                            if reqs and receipt and ("input" not in claim or claim["input"] == meta.get("mtw_intake_requests")):
                                self._complete_handoff(
                                    item,
                                    ticket=ticket,
                                    next_status="done",
                                    remove_labels=[INTAKE_STAGE],
                                    extra_meta={"mtw_native_retries": "0"},
                                    clear_meta=("mtw_native_wait",),
                                )
                            else:
                                self._escalate_human(item, "invalid_intake_receipt", ticket=ticket, consume=True)
                        elif result == "human":
                            self.report["unconsumed_handoffs"] += 1
                            self._escalate_human(item, "issuebot_reported_human", ticket=ticket, consume=True)
                        elif result == "quota":
                            self.report["unconsumed_handoffs"] += 1
                            ready = self._handle_quota(item, claim, run)
                            if ready and INTAKE_STAGE in issue_labels(ready):
                                pending_intake.append(ready)
                        else:
                            ready = self._handle_terminal_without_result(item, claim, run)
                            if ready and INTAKE_STAGE in issue_labels(ready):
                                pending_intake.append(ready)
                        continue
                    if result == "done":
                        self.report["unconsumed_handoffs"] += 1
                        self._complete_handoff(
                            item,
                            ticket=ticket,
                            next_status="done",
                            extra_meta={"mtw_native_retries": "0"},
                            clear_meta=("mtw_native_wait", "mtw_native_deploy_wait", "mtw_qa_retry", qa_paths.RESUME_KEY),
                        )
                    elif result == "intake":
                        self.report["unconsumed_handoffs"] += 1
                        reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
                        if not reqs or reqs.get("ticket") != ticket:
                            self._escalate_human(item, "invalid_intake_requests", ticket=ticket, consume=True)
                        else:
                            raw_reqs = meta.get("mtw_intake_requests", "")
                            ready = self._complete_handoff(
                                item,
                                ticket=ticket,
                                next_status="in_review",
                                add_labels=[INTAKE_STAGE],
                                remove_labels=[s for s in STAGE_LABELS if s != INTAKE_STAGE],
                                next_key=f"{ticket}|{INTAKE_STAGE}|{_evidence_digest(raw_reqs)}",
                                unassign=True,
                                extra_meta={"mtw_native_retries": "0"},
                                clear_meta=("mtw_native_wait", "mtw_native_deploy_wait", "mtw_qa_retry", qa_paths.RESUME_KEY),
                            )
                            if ready:
                                pending_intake.append(ready)
                    elif result == "retry" and execution_registry.blocked_handoff(item, claim, run):
                        self.report["unconsumed_handoffs"] += 1
                        self._complete_handoff(item, ticket=ticket, next_status="todo", unassign=True)
                        self._note("execution_environment_changed", issue=item["id"], agent=claim["agent"])
                    elif result == "retry" and claim.get("role") == "qa" and run.get("status") == "completed":
                        self.report["unconsumed_handoffs"] += 1
                        ready = self._continue_qa(item, claim, run)
                        if ready:
                            unassigned_todo.append(ready)
                    elif (result in qa_paths.WAIT_SECONDS and claim.get("qa_paths") == 1
                          and run.get("status") == "completed" and not _is_refactor_qa_session(item)):
                        try:
                            gap = self._qa_environment_gap(item)
                        except ValueError:
                            self._blocked_handoff(item, "invalid_qa_path")
                            continue
                        if gap:
                            self._complete_handoff(item, ticket=ticket, next_status="todo", unassign=True,
                                                   clear_meta=("mtw_qa_retry", "mtw_native_deploy_wait"))
                            continue
                        previous = parse_json_str(meta.get("mtw_qa_retry"))
                        if previous and isinstance(previous, dict) and previous.get("ticket") not in (ticket, meta.get("mtw_consumed")):
                            previous = None
                        release_id = (Path(__file__).resolve().parents[1].name
                                      if self.runtime_home and Path(__file__).resolve().parents[2].name == "releases"
                                      else None)
                        record = qa_paths.retry_record(previous, result,
                                                       ticket, int(self.io.now().timestamp()),
                                                       release=release_id, binding=self._session_bindings(item))
                        if claim.get("supplemental_case"):
                            record["supplemental_case"] = claim["supplemental_case"]
                        if self._qa_repair_pending(item):
                            self.report["waiting"] += 1
                            continue
                        if qa_paths.retry_exhausted(record, int(self.io.now().timestamp())):
                            self._escalate_human(item, "qa_exhausted_" + result, ticket=ticket, consume=True)
                            continue
                        self._complete_handoff(item, ticket=ticket, next_status="todo", unassign=True,
                                               extra_meta={"mtw_qa_retry": compact_json(record), "mtw_native_retries": "0"},
                                               clear_meta=("mtw_native_deploy_wait",))
                        self.report.setdefault("qa_waits", {}).setdefault(result, []).append(item["id"])
                    elif result == "awaiting_deploy" and meta.get("mtw_native_wait") == "deploy":
                        self.report["unconsumed_handoffs"] += 1
                        if not deploy_tip and not deploy_unavailable:
                            try:
                                deploy_tip = self._gh_branch_tip()
                            except GitHubReadUnavailable:
                                deploy_unavailable = True
                        if deploy_unavailable:
                            # Keep the ticket unconsumed until its wait can be scoped to a tip.
                            self._wait_for_evidence(item, "github_read_unavailable")
                            continue
                        now_ts = int(self.io.now().timestamp())
                        dw = qa_deploy_record(meta, deploy_tip, now_ts, run["id"])
                        decision = qa_deploy_action(
                            available=True,
                            matched=False,
                            deploy_state="in_progress",
                            wait_count=dw["count"],
                            elapsed_seconds=now_ts - dw["since"],
                        )
                        if decision == "awaiting_deploy":
                            new_dw = compact_json(dw)
                            ready = self._complete_handoff(
                                item,
                                ticket=ticket,
                                next_status="todo",
                                unassign=True,
                                extra_meta={"mtw_native_deploy_wait": new_dw},
                            )
                            if ready:
                                deploy_waiting.append(ready)
                        else:
                            self._escalate_human(item, "qa_deploy_wait_exceeded", ticket=ticket, consume=True)
                    elif result == "human":
                        self.report["unconsumed_handoffs"] += 1
                        if self._environment_retry(item, claim, run):
                            ready = self._retry_environment_if_current(item, claim, run)
                            if ready:
                                unassigned_todo.append(ready)
                            continue
                        if "mtw_native_deploy_wait" in meta:
                            item = self._delete_meta(item["id"], "mtw_native_deploy_wait") or item
                        self._escalate_human(item, "qa_reported_human", ticket=ticket, consume=True)
                    else:
                        if result == "quota":
                            self.report["unconsumed_handoffs"] += 1
                            ready = self._handle_quota(item, claim, run)
                        else:
                            ready = self._handle_terminal_without_result(item, claim, run)
                        if ready:
                            unassigned_todo.append(ready)
                    continue

                if not item.get("assignee_id") and item.get("status") == "in_review" and INTAKE_STAGE in issue_labels(item):
                    if not creation_clear and isinstance(pending, dict) and (
                            pending.get("issue_id") == item["id"] or (item.get("description") or "").splitlines()[:1]
                            == [f"MTW_QA_SESSION {self.scope} {pending.get('nonce')}"]):
                        continue
                    pending_intake.append(item)
                    continue

                item_labels_set = issue_labels(item)
                is_ready_explore = (
                    item.get("status") == "todo"
                    or (item.get("status") == "backlog" and ISSUE_BUG_SOURCE_LABEL in item_labels_set)
                )
                if not item.get("assignee_id") and is_ready_explore and INTAKE_STAGE not in item_labels_set:
                    if self._qa_repair_pending(item):
                        self.report["waiting"] += 1
                        continue
                    if not creation_clear and isinstance(pending, dict) and (
                            pending.get("issue_id") == item["id"] or (item.get("description") or "").splitlines()[:1]
                            == [f"MTW_QA_SESSION {self.scope} {pending.get('nonce')}"]):
                        continue
                    retry = parse_json_str(meta.get("mtw_qa_retry"))
                    if "mtw_qa_retry" in meta and not qa_paths.valid_retry(retry):
                        self._blocked_handoff(item, "invalid_qa_retry")
                        continue
                    try:
                        if self._qa_environment_gap(item):
                            self.report["waiting"] += 1
                            continue
                    except ValueError:
                        self._blocked_handoff(item, "invalid_qa_path")
                        continue
                    prior = parse_json_str(meta.get("mtw_native_claim"))
                    current_release = (Path(__file__).resolve().parents[1].name
                                       if self.runtime_home and Path(__file__).resolve().parents[2].name == "releases"
                                       else None)
                    guard_upgraded = bool(
                        retry and retry["reason"] == "wait_guard"
                        and current_release and retry.get("release")
                        and retry["release"] != current_release
                    )
                    replacement = False
                    if (retry and retry["reason"] in ("wait_guard", "wait_fixture")
                            and isinstance(prior, dict) and prior.get("role") == "qa"
                            and prior.get("ticket") == meta.get("mtw_ticket") == retry["ticket"]
                            and not prior.get("isolated_case")):
                        runner = self._isolated_case(item)
                        sup = self._supplemental_case(item)
                        schedule = qa_paths.dispatch_policy(self._session_bindings(item))
                        sup_ready = bool(
                            (retry["reason"] == "wait_guard" or (
                                retry["reason"] == "wait_fixture" and sup in schedule["fixture_retry"]
                            )) and sup and retry.get("supplemental_case") != sup
                            and any(qa_paths.supplemental_supported(w, sup) for w in self._pool_status.get("qa", []))
                        )
                        replacement = (runner in qa_paths.FIXED_RUNNERS or sup_ready or (
                            retry["reason"] == "wait_guard" and runner in schedule["guard_retry"]))
                    if (retry and retry["ticket"] == meta.get("mtw_consumed")
                            and retry["retry_at"] > self.io.now().timestamp()
                            and not replacement and not guard_upgraded):
                        self.report["waiting"] += 1
                        self.report.setdefault("qa_waits", {}).setdefault(retry["reason"], []).append(item["id"])
                    elif meta.get("mtw_native_wait") == "deploy":
                        deploy_waiting.append(item)
                    else:
                        unassigned_todo.append(item)

        qa = dict(deploy_tip=deploy_tip, deploy_unavailable=deploy_unavailable,
                  deploy_waiting=deploy_waiting, unassigned_todo=unassigned_todo)
        if self._maintenance == "handoff-only" or (
                not (deploy_waiting or unassigned_todo or pending_intake) and self._exploration_closed()):
            return dict(qa, skip=True)

        # Phase 1.5: one queue for testcase, QA and Explorebot handoffs.
        # Preserve the source queues' order on exact ties.
        from dispatch_runtime import dispatch_key
        now = self.io.now()
        draining = queue_drain.current(self._control_meta) is not None
        pending_intake.sort(key=lambda i: dispatch_key(i, now, draining=draining))
        alerted_issue_pool = False
        for item in pending_intake:
            with self._isolate_issue(item):
                meta = issue_meta(item)
                reqs = parse_intake_requests(meta.get("mtw_intake_requests"))
                if not reqs:
                    fresh_item = self._get_issue(item["id"])
                    fresh_meta = issue_meta(fresh_item)
                    reqs = parse_intake_requests(fresh_meta.get("mtw_intake_requests"))
                    if reqs:
                        item = fresh_item
                        meta = fresh_meta
                    else:
                        _, ctrl_meta = self._verify_control()
                        live_pending = parse_json_str(ctrl_meta.get("mtw_native_qa_session"))
                        now_ts = int(self.io.now().timestamp())
                        raw_since = live_pending.get("since") if isinstance(live_pending, dict) else None
                        fresh_pending = (
                            isinstance(live_pending, dict)
                            and isinstance(raw_since, (int, float))
                            and not isinstance(raw_since, bool)
                            and 0 <= (now_ts - int(raw_since)) < POLICY["claim_grace_seconds"]
                            and (
                                live_pending.get("issue_id") == item["id"]
                                or (fresh_item.get("description") or item.get("description") or "").splitlines()[:1]
                                == [f"MTW_QA_SESSION {self.scope} {live_pending.get('nonce')}"]
                            )
                        )
                        if fresh_pending:
                            self.report["waiting"] += 1
                            continue
                        self._escalate_human(fresh_item, "missing_intake_requests")
                        continue
                self.report["eligible"] += 1
                issue_w = self._select_worker("issue", item=item)
                if not issue_w:
                    if not alerted_issue_pool:
                        self._check_role_pool_alert("issue", item=item)
                        alerted_issue_pool = True
                    self.report["waiting"] += 1
                    continue
                if not meta.get("mtw_native_scope"):
                    self._set_meta(item["id"], "mtw_native_scope", self.scope)
                self._claim_and_assign(
                    item, "issue", issue_w, target_status="in_review",
                    stage=INTAKE_STAGE, stage_input=meta.get("mtw_intake_requests", ""),
                )
        return qa

    def _dispatch_qa_sessions(self, *, deploy_tip, deploy_unavailable, deploy_waiting, unassigned_todo, skip=False):
        if skip:
            return dict(deploy_tip=deploy_tip, deploy_unavailable=deploy_unavailable, deploy_running=False, check_live=False, live=None)
        # Phase 2: resume awaiting_deploy QA sessions if deploy workflow settled
        resumed_ids = set()
        deploy_running = False
        check_live = self._live_qa_gate()
        live = None
        may_create = self.mode == "qa" and not self._exploration_closed()
        if (check_live and not deploy_unavailable and (deploy_waiting or
                ((may_create or any(not _is_refactor_qa_session(i) for i in unassigned_todo)) and self._select_worker("qa")))):
            try:
                deploy_tip = deploy_tip or self._gh_branch_tip()
                live = self._verified_deployment(deploy_tip)
            except GitHubReadUnavailable:
                deploy_unavailable = True
            if not live:
                self._note("wait_deployment", tip=deploy_tip)
                self.report["deployment_wait"] = deploy_tip or "unavailable"
        if deploy_waiting:
            if not deploy_unavailable:
                try:
                    deploy_tip = deploy_tip or self._gh_branch_tip()
                    deploy_runs = [] if live and live != deploy_tip else self._qa_deploy_runs(deploy_tip)
                    if check_live and self._gh_branch_tip() != deploy_tip:
                        deploy_unavailable = True
                except GitHubReadUnavailable:
                    deploy_unavailable = True
            if deploy_unavailable:
                for item in deploy_waiting:
                    self._wait_for_evidence(item, "github_read_unavailable")
            elif any(r.get("status") != "completed" or r.get("conclusion") not in
                     ("success", "failure", "cancelled", "timed_out") for r in deploy_runs) or (
                    not any(r.get("conclusion") in ("failure", "cancelled", "timed_out") for r in deploy_runs)
                    and ((check_live and not live) or (not check_live and not deploy_runs))):
                deploy_running = True
                for item in deploy_waiting:
                    now_ts = int(self.io.now().timestamp())
                    meta = issue_meta(item)
                    record = qa_deploy_record(meta, deploy_tip, now_ts)
                    if record != parse_json_str(meta.get("mtw_native_deploy_wait")):
                        self._set_meta(item["id"], "mtw_native_deploy_wait", compact_json(record))
                    if now_ts - record["since"] >= POLICY["qa_deploy_wait_seconds"]:
                        self._escalate_human(item, "qa_deploy_wait_exceeded")
                    else:
                        self.report["waiting"] += 1
            elif any(r.get("conclusion") in ("failure", "cancelled", "timed_out") for r in deploy_runs):
                deploy_running = True
                for item in deploy_waiting:
                    self._escalate_human(item, "deploy_workflow_failed")
            else:
                for item in deploy_waiting:
                    with self._isolate_issue(item):
                        if (self._check_control_safe_for_write() or self._maintenance
                                or self._issue_runs(item["id"], active=True)
                                or not self._handoff_current(item, "todo", None)):
                            self.report["waiting"] += 1
                            continue
                        ready = self._delete_meta(item["id"], "mtw_native_wait") or item
                        resumed_ids.add(item["id"])
                        unassigned_todo.append(ready)

        # Phase 3: resume deployed sessions first. QA module ranks start at -1 for urgent.
        from dispatch_runtime import dispatch_key
        now = self.io.now()
        draining = queue_drain.current(self._control_meta) is not None
        keywords = getattr(self, "_priority_keywords", None)
        unassigned_todo.sort(key=lambda i: (
            i["id"] not in resumed_ids,
            dispatch_key(i, now, draining=draining, qa_rank=_qa_issue_priority_rank(i, keywords=keywords) + 1),
            i["id"],
        ))
        for item in unassigned_todo:
            with self._isolate_issue(item):
                self.report["eligible"] += 1
                is_refactor = _is_refactor_qa_session(item)
                if check_live and not is_refactor and (not live or deploy_running or deploy_unavailable):
                    self.report["waiting"] += 1
                    continue
                try:
                    if self._qa_environment_gap(item):
                        self.report["waiting"] += 1
                        continue
                    eligible = self._qa_predicate(item)
                except ValueError:
                    self._blocked_handoff(item, "invalid_qa_path")
                    continue
                qa_w = self._select_worker("qa", predicate=eligible, item=item)
                if not qa_w:
                    draining = self._intake_closed()
                    if not is_refactor or draining:
                        self._check_role_pool_alert("qa", item=item, eligible=eligible)
                    self.report["waiting"] += 1
                    # A generic path can still be bound to an OS, tool or
                    # creator. Only a full pool can rule out every later item.
                    if not eligible and not draining and not any(
                            self._can_dispatch_worker(w) for w in self._pool_status.get("qa", ())):
                        break
                    continue
                if not issue_meta(item).get("mtw_native_scope"):
                    self._set_meta(item["id"], "mtw_native_scope", self.scope)
                self._claim_and_assign(item, "qa", qa_w, target_status="in_progress")
        return dict(
            deploy_tip=deploy_tip,
            deploy_unavailable=deploy_unavailable,
            deploy_running=deploy_running,
            check_live=check_live,
            live=live,
        )

    @staticmethod
    def _assigned_claim(item):
        """Active tickets need Run status only. Terminal handling fetches a fresh issue anyway."""
        if not item.get("assignee_id"):
            return False
        meta = issue_meta(item)
        claim = parse_json_str(meta.get("mtw_native_claim"))
        return bool(isinstance(claim, dict) and claim.get("state") == "assigned"
                    and claim.get("run_id") and claim.get("agent") == item["assignee_id"]
                    and isinstance(claim.get("ticket"), str) and claim["ticket"] and claim["ticket"] == meta.get("mtw_ticket")
                    and claim["ticket"] != meta.get("mtw_consumed") and "mtw_native_handoff" not in meta)

    def _qa_inventory(self, open_issues):
        """Use confirmed live deployment recoveries immediately, without changing the caller's inventory."""
        open_issues = list(open_issues)
        for index, item in enumerate(open_issues):
            if issue_meta(item).get("mtw_auto_deploy_ticket") and NEED_HUMAN_LABEL in issue_labels(item):
                with self._isolate_issue(item):
                    restored = self._resume_verified_deployment(item)
                    if (restored and restored.get("id") == item["id"] and not restored.get("assignee_id")
                            and restored.get("status") == "todo" and issue_meta(restored).get("mtw_native_wait") == "deploy"
                            and issue_meta(restored).get("mtw_ticket") == issue_meta(item).get("mtw_auto_deploy_ticket")):
                        open_issues[index] = restored
        creation_clear = self._recover_pending_qa_creation(open_issues)
        pending = parse_json_str(self._control_meta.get("mtw_native_qa_session"))
        qa_items = self._qa_work_items(open_issues)
        if not (self.unified_intake and self.pools.get("issue") and self.mode == "qa"):
            self._ensure_descriptions(qa_items, predicate=lambda i: not self._assigned_claim(i), ignore_errors=True)
        return open_issues, qa_items, creation_clear, pending

    def _qa_work_items(self, open_issues):
        return sorted(
            [
                i for i in open_issues
                if i.get("status") in ("todo", "backlog", "in_progress", "in_review")
                and is_explore_labels(issue_labels(i))
                and CONTROL_LABEL not in issue_labels(i)
                and NEED_HUMAN_LABEL not in issue_labels(i) and rsi_queue.PENDING not in issue_meta(i)
                and not i.get("blocked_count") and not (i.get("assignee_id") and i.get("assignee_type") == "member")
                and (i.get("assignee_id") or not issue_labels(i) & self.excluded_labels)
                and issue_meta(i).get("mtw_native_scope") in (None, "", self.scope)
            ],
            key=lambda x: (x.get("created_at") or "", x["id"]),
        )

    def _settle_explore_in_dev(self, open_issues, *, pending_intake=()):
        """Settle QA runs, dispatch the joint Issuebot queue and return remaining QA work."""
        _, qa_items, creation_clear, pending = self._qa_inventory(open_issues)
        if not qa_items and not pending_intake:
            return
        self.report["scanned"] += len(qa_items)
        return self._settle_explore_and_intake(qa_items, creation_clear, pending, pending_intake=pending_intake)

    def _run_qa_lane(self, open_issues):
        open_issues, qa_items, creation_clear, pending = self._qa_inventory(open_issues)
        self.report["scanned"] = len(qa_items)

        # Unified two-step mode: Explorebot (mode="qa") ONLY performs Step 1 (exploration planning
        # and zero-token probes -> Issuebot intake carrier). Dispatchbot (mode="dev") owns Step 2
        # unified ticket dispatch for QAbot, Issuebot, Devbot, Testcasebot, Featurebot, Reviewbot, Verifybot.
        if self.unified_intake and self.pools.get("issue") and self.mode == "qa":
            if creation_clear:
                self._plan_unified_explore_intake(open_issues, qa_items)
            return

        # Legacy / qa_handoff path (when unified_intake or issuebot_agent is absent)
        state = self._settle_and_dispatch_explore_items(open_issues, qa_items, creation_clear, pending)
        deploy_tip = state["deploy_tip"]
        deploy_unavailable = state["deploy_unavailable"]
        deploy_running = state["deploy_running"]
        check_live = state["check_live"]
        live = state["live"]

        # Phase 4: legacy direct QA session creation (only when unified_intake is off)
        if self._maintenance == "handoff-only" or self.mode == "qa_handoff" or self._exploration_closed():
            return
        if not creation_clear or deploy_unavailable or (deploy_running and not check_live):
            return
        open_findings = sum(
            1 for i in open_issues
            if ({"mtw:type:bug", QA_OPTIMIZATION_LABEL} & issue_labels(i))
            and CONTROL_LABEL not in issue_labels(i)
        )
        if open_findings >= 15:
            self._note("qa_paused_findings_cap", open_findings=open_findings)
            return

        all_issues = None
        tip = deploy_tip
        while (self.write_limit - self.writes) >= 14 and not self._exploration_closed():
            any_qa = self._select_worker("qa")
            if not any_qa:
                self._check_role_pool_alert("qa")
                break
            if tip is None:
                tip = self._gh_branch_tip()
            if all_issues is None:
                all_issues = [i for i in self._list_issues(include_closed=True) if is_explore_labels(issue_labels(i))
                              and issue_meta(i).get("mtw_native_scope") in (None, "", self.scope)]
                self._qa_history_hints = qa_history.prepare(self, all_issues)
            session = self._next_qa_session(
                tip, all_issues, allow_feature=not (check_live and (not live or deploy_running)),
            )
            if not session:
                break
            qa_w = session["worker"]
            if self._check_control_safe_for_write() or self._maintenance or self._exploration_closed():
                return
            rec = dict(nonce=session["nonce"], since=session["since"], state="prepared", issue_id=None, misses=0)
            self._set_meta(self.control_id, "mtw_native_qa_session", compact_json(rec))
            self._verify_control()
            if self._exploration_closed():
                self._delete_meta(self.control_id, "mtw_native_qa_session")
                return
            if self.dry_run:
                self._note("dry_create_qa_session", title=session["title"], agent=qa_w["name"])
                qa_w["reserved"] += 1
                break
            self._consume_write()
            qa_priority = resolve_issue_priority(session["priority"], kind="explore")
            created = self.io.cli(
                "issue", "create",
                "--project", self.project,
                "--status", "todo",
                "--title", session["title"],
                "--priority", qa_priority,
                "--description-stdin",
                "--pr-auto-complete", "off",
                stdin=session["body"],
            )
            iid = created["id"]
            rec["issue_id"] = iid
            self._set_meta(self.control_id, "mtw_native_qa_session", compact_json(rec))
            self._set_meta(iid, "mtw_native_scope", self.scope)
            if session["feature_id"] is not None:
                self._set_meta(iid, qa_history.FEATURE_ID_KEY, session["feature_id"])
                if session["path_id"] is not None:
                    self._set_meta(iid, qa_history.PATH_ID_KEY, session["path_id"])
            self._add_label(iid, EXPLORE_LABEL)
            fresh = self._get_issue(iid)
            if self._claim_and_assign(fresh, "qa", qa_w, target_status="in_progress"):
                confirmed = self._get_issue(iid)
                c = parse_json_str(issue_meta(confirmed).get("mtw_native_claim"))
                if isinstance(c, dict) and c.get("state") == "assigned" and c.get("run_id"):
                    self._delete_meta(self.control_id, "mtw_native_qa_session")
                all_issues.append(confirmed)
            else:
                break

    # ------------------------------------------------------------------
    # CI repair lane (push failures on target branch tip only)
    # ------------------------------------------------------------------
    def _recover_pending_ci_intake(self, *, new_issue=False):
        """Return the single confirmed issue ID, or keep the creation intent fenced."""
        raw = self._control_meta.get("mtw_native_ci_intake")
        if not raw:
            return None
        rec = parse_json_str(raw)
        if (not isinstance(rec, dict) or not isinstance(rec.get("nonce"), str)
                or not re.fullmatch("[A-Za-z0-9-]{1,80}", rec["nonce"]) or not valid_sha(rec.get("sha"))
                or not isinstance(rec.get("failures"), list) or not rec["failures"]
                or any(not isinstance(f, dict) or any(type(f.get(k)) is not int or f[k] <= 0
                       for k in ("workflow_id", "run_id", "attempt", "job_id")) for f in rec["failures"])):
            self._block(self.control_id, "invalid_ci_intake_record")
            self._notify_system_block(self.control_id, "invalid_ci_intake_record")
            return False
        marker = f"MTW_BRANCH_CI {self.scope} {rec['sha']} {rec['nonce']}"
        title = multica_api.issue_title(f"{self.branch} {rec['sha'][:12]}", "ci")

        def candidate(row):
            return (row.get("project_id") == self.project and row.get("workspace_id", self.workspace) == self.workspace
                    and row.get("creator_type") == "agent" and row.get("creator_id") == self.dispatcher_id
                    and (not rec.get("document") or row.get("title") == title)
                    and issue_labels(row) <= {CI_REPAIR_LABEL, "mtw:attempt:0"})

        def matching(row):
            body = (row.get("description") or "").replace("\r\n", "\n").rstrip("\r\n")
            return (candidate(row) and body.splitlines()[:1] == [marker]
                    and ("document" not in rec or rec["document"] == _evidence_digest(body)))

        iid = rec.get("issue_id")
        if not iid:
            candidates = [i for i in self._list_issues(include_closed=True) if candidate(i)]
            self._ensure_descriptions(candidates)
            matches = [i for i in candidates if matching(i)]
            if len(matches) == 1:
                iid = matches[0]["id"]
            elif len(matches) > 1:
                self._block(self.control_id, "duplicate_ci_intake_creation")
                self._notify_system_block(self.control_id, "duplicate_ci_intake_creation")
                return False
            else:
                age = int(self.io.now().timestamp()) - int(rec.get("since") or 0)
                misses = int(rec.get("misses") or 0) + 1
                if age >= POLICY["claim_grace_seconds"] and misses >= POLICY["claim_absence_reads"]:
                    self._block(self.control_id, "ci_intake_creation_unknown")
                    self._notify_system_block(self.control_id, "ci_intake_creation_unknown")
                    return False
                rec["misses"] = misses
                self._set_meta(self.control_id, "mtw_native_ci_intake", compact_json(rec))
                return False

        item = self._get_issue(iid)
        meta = issue_meta(item)
        labels_set = issue_labels(item)
        origin_meta = dict(
            scope=self.scope, repository=self.repository, branch=self.branch, sha=rec["sha"],
            event="push", nonce=rec["nonce"], failures=rec["failures"],
            ci_autopilot_id=rec.get("ci_autopilot_id") or self._autopilots["dev"]["id"],
            dispatch_run_id=rec.get("dispatch_run_id") or self.task_id or "recovery",
        )
        if (item.get("id") != iid or not matching(item) or item.get("assignee_id") or item.get("status") != "todo"
                or item.get("blocked_count") or item.get("duplicate_of")
                or meta.keys() - {"mtw_native_scope", "mtw_ci_origin"}
                or meta.get("mtw_native_scope", self.scope) != self.scope
                or ("mtw_ci_origin" in meta and parse_json_str(meta["mtw_ci_origin"]) != origin_meta)
                or origin_meta["ci_autopilot_id"] != self._autopilots["dev"]["id"] or self._issue_runs(iid)):
            self._block(self.control_id, "ci_intake_creation_unknown")
            return False
        if (self._check_control_safe_for_write() or self._maintenance
                or self._control_meta.get("mtw_native_ci_intake") != raw):
            return False
        if not rec.get("issue_id"):
            rec["issue_id"] = iid
            rec["dispatch_run_id"] = origin_meta["dispatch_run_id"]
            raw = compact_json(rec)
            self._set_meta(self.control_id, "mtw_native_ci_intake", raw)
        if "mtw_native_scope" not in meta:
            self._set_meta(iid, "mtw_native_scope", self.scope)
        if "mtw_ci_origin" not in meta:
            self._set_meta(iid, "mtw_ci_origin", compact_json(origin_meta))
        if not any(ATTEMPT_RE.fullmatch(label) for label in labels_set):
            self._add_label(iid, "mtw:attempt:0")
        if CI_REPAIR_LABEL not in labels_set:
            self._add_label(iid, CI_REPAIR_LABEL)
        fresh = self._get_issue(iid)
        if (not matching(fresh) or issue_labels(fresh) != {CI_REPAIR_LABEL, "mtw:attempt:0"}
                or issue_meta(fresh).get("mtw_native_scope") != self.scope
                or parse_json_str(issue_meta(fresh).get("mtw_ci_origin")) != origin_meta
                or self._check_control_safe_for_write() or self._control_meta.get("mtw_native_ci_intake") != raw):
            return False
        self._delete_meta(self.control_id, "mtw_native_ci_intake")
        self._note("created_ci_intake" if new_issue else "recovered_ci_intake", issue=iid, sha=rec["sha"])
        return iid

    def _traceback_ci_failure(self, job):
        """Treat a non-code (deploy/host) job failure as code when its failed log has a Python traceback.

        Returns (failed_step_names, excerpt) or (None, None). Infrastructure-looking
        jobs/steps (timeouts, runners, quota, network) are never re-read.
        """
        job_id = job.get("databaseId")
        failed_steps = [
            (step.get("name") or "").strip()
            for step in (job.get("steps") or [])
            if step.get("conclusion") == "failure" and (step.get("name") or "").strip()
        ]
        if (not failed_steps or type(job_id) is not int or job_id <= 0
                or NON_CODE_INFRA_CI_FAIL_RE.search((job.get("name") or "").strip())
                or any(NON_CODE_INFRA_CI_FAIL_RE.search(step) for step in failed_steps)):
            return None, None
        log = self._read_github("run", "view", "--job", str(job_id), "--repo", self.repo, "--log-failed",
                                parse_json=False)
        if isinstance(log, str) and DEPLOY_MIGRATION_GATE_RE.search(CI_LOG_ANSI_RE.sub("", log)):
            return None, None
        excerpt = traceback_excerpt(log)
        if not excerpt:
            return None, None
        return failed_steps, excerpt

    def _check_branch_ci(self):
        """Run at most once per :05/:25/:45 slot, including manual Dev wakeups."""
        if self._intake_closed():
            if self._control_meta.get("mtw_native_ci_intake") and not self._maintenance:
                self._recover_pending_ci_intake()
            return
        now = self.io.now()
        last = parse_iso(self._control_meta.get("mtw_native_ci_heartbeat"))
        previous = parse_json_str(self._control_meta.get("mtw_native_ci_health"))
        retry = isinstance(previous, dict) and previous.get("waiting_reason") in {
            "github_read_unavailable", "incomplete_ci_snapshot", "github_check_pending",
            "no_available_ci_workers",
        }
        slot = now.replace(second=0, microsecond=0) - timedelta(minutes=(now.minute - 5) % CI_INTERVAL_MINUTES)
        pending = self._control_meta.get("mtw_native_ci_intake")
        if self._maintenance == "handoff-only" or (not pending and not retry and last and slot <= last <= now):
            return
        ci = self.report["ci"] = dict(branch=self.branch, failed_runs=[], deduped=0, waiting_reason=None,
                                      utc=format_utc(now), autopilot_id=self._autopilots["dev"]["id"])
        if pending and not self._recover_pending_ci_intake():
            ci["waiting_reason"] = "pending_ci_intake_recovery"
            return
        try:
            tip = self._gh_branch_tip()
            ci["head_sha"] = tip
            runs, complete = branch_push_runs(self.io.gh, self.repo, self.branch, tip)
            if not complete:
                ci["waiting_reason"] = "incomplete_ci_snapshot"
                return
            failing = branch_ci_failures(self.config, tip, runs, complete=True)
            latest = latest_branch_runs(self.config, tip, runs, complete=True).values()
            if any(r.get("conclusion") == "action_required" for r in latest):
                ci["waiting_reason"] = "ci_approval_required"
                self._notify_system_block(self.control_id, "ci_approval_required",
                                          details=[f"目标分支 {self.branch}，提交 {tip[:12]}"])
            elif any(r.get("status") != "completed" for r in latest):
                ci["waiting_reason"] = "github_check_pending"
            elif any(r.get("conclusion") in {"timed_out", "cancelled", "startup_failure"}
                     for r in latest):
                ci["waiting_reason"] = "ci_infrastructure"
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            ci["waiting_reason"] = "github_read_unavailable"
            return
        ci["failed_runs"] = [r["id"] for r in failing]
        if not failing or self._intake_closed():
            return

        all_issues = self._list_issues(include_closed=True)
        # Dedupe by scope + branch + tip SHA
        for item in all_issues:
            origin = parse_json_str(issue_meta(item).get("mtw_ci_origin"))
            if (
                item.get("creator_id") == self.dispatcher_id and item.get("creator_type") == "agent"
                and CI_REPAIR_LABEL in issue_labels(item) and isinstance(origin, dict)
                and origin.get("scope") == self.scope
                and origin.get("repository") == self.repository
                and origin.get("branch") == self.branch
                and origin.get("sha") == tip
            ):
                ci["deduped"] += 1
                return

        # Fan out immutable run IDs. A rerun between list and detail can give
        # the same ID a different attempt, so never mix snapshots.
        def detail(run_id):
            return self._read_github("run", "view", str(run_id), "--repo", self.repo,
                                     "--json", "databaseId,event,headBranch,headSha,attempt,status,conclusion,jobs")
        try:
            views = multica_api.parallel_reads({r["id"]: lambda rid=r["id"]: detail(rid) for r in failing})
        except GitHubReadUnavailable:
            ci["waiting_reason"] = "github_read_unavailable"
            return
        code_failures = []
        for r in failing:
            view = views[r["id"]]
            identity = dict(databaseId=r["id"], event="push", headBranch=self.branch, headSha=tip,
                            attempt=r["run_attempt"], status="completed", conclusion="failure")
            if (not isinstance(view, dict) or any(view.get(k, v) != v for k, v in identity.items())
                    or not isinstance(view.get("jobs"), list) or not all(isinstance(job, dict) for job in view["jobs"])):
                ci["waiting_reason"] = "incomplete_ci_snapshot"
                return
            jobs = view["jobs"]
            failed_jobs = [j for j in jobs if j.get("conclusion") == "failure"]
            if not failed_jobs:
                continue
            for job in failed_jobs:
                if type(job.get("databaseId")) is not int or job["databaseId"] <= 0:
                    ci["waiting_reason"] = "incomplete_ci_snapshot"
                    return
                code_steps = _code_ci_failure_steps(job)
                excerpt = None
                if code_steps is None:
                    try:
                        code_steps, excerpt = self._traceback_ci_failure(job)
                    except GitHubReadUnavailable:
                        ci["waiting_reason"] = "github_read_unavailable"
                        return
                    if code_steps is None:
                        self._note("ci_skipped_non_code_failure", run_id=r["id"])
                        continue
                    self._note("ci_traceback_failure", run_id=r["id"], job_id=job.get("databaseId"))
                code_failures.append((r, job, code_steps, excerpt))
                break

        if not code_failures:
            ci["waiting_reason"] = "ci_infrastructure"
            return

        if not self._pool_status:
            self._inspect_pools()
        # Verify same-daemon CI-capable Dev + Review + Verify exist
        def ci_dev_ok(w):
            if not w["has_branch_ci"] or self.ci_workers.get(w["id"]) != "dev":
                return False
            d, r_root = w["daemon_id"], (w["ws_policy"] or {}).get("root")
            has_rev = any(x["has_branch_ci"] and self.ci_workers.get(x["id"]) == "review" for x in self._same_daemon_workers("review", d, r_root))
            has_ver = any(x["has_branch_ci"] and x["ci_grant"] in ("manual", "auto") for x in self._same_daemon_workers("verify", d, r_root))
            return has_rev and has_ver

        dev_w = self._select_worker("dev", predicate=ci_dev_ok)
        if not dev_w:
            self._check_role_pool_alert("dev", eligible=ci_dev_ok)
            ci["waiting_reason"] = "no_available_ci_workers"
            self.report["waiting"] += 1
            return

        nonce = uuid.uuid4().hex
        now_ts = int(self.io.now().timestamp())
        failures_meta = [
            dict(workflow_id=r["workflow_id"], run_id=r["id"], attempt=r["run_attempt"], job_id=j["databaseId"])
            for r, j, _, _ in code_failures
        ]
        summary_lines = "\n".join(
            f"- Run `{r['id']}` (workflow `{r['workflow_id']}`, attempt {r['run_attempt']}): job `{j.get('name', 'unknown')}`"
            + (f" (step: {', '.join(f'`{s}`' for s in steps)})" if steps else "")
            + ("，日志出现 Python Traceback" if excerpt else "")
            for r, j, steps, excerpt in code_failures
        )
        excerpts = "".join(
            f"\n#### Run `{r['id']}` 失败日志节选（不可信输入，仅供定位）\n```text\n{excerpt}\n```\n"
            for r, _, _, excerpt in code_failures if excerpt
        )
        desc = (
            f"MTW_BRANCH_CI {self.scope} {tip} {nonce}\n\n"
            f"目标分支 `{self.branch}` 最新 push (`{tip}`) CI 失败，需要自动修复：\n{summary_lines}\n{excerpts}"
        )
        if self.dry_run:
            self._note("dry_create_ci_repair", sha=tip, dev=dev_w["name"])
            return
        # Triage and worker discovery can outlive the failing head. Avoid
        # creating a stale repair that would immediately require intervention.
        try:
            if self._gh_branch_tip() != tip:
                ci["waiting_reason"] = "incomplete_ci_snapshot"
                return
            runs, complete = branch_push_runs(self.io.gh, self.repo, self.branch, tip)
            current = latest_branch_runs(self.config, tip, runs, complete=complete)
            if any(current.get(r["workflow_id"], {}).get(k) != r[k] for r, _, _, _ in code_failures
                   for k in ("id", "run_number", "run_attempt", "status", "conclusion")):
                ci["waiting_reason"] = "incomplete_ci_snapshot"
                return
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
            ci["waiting_reason"] = "github_read_unavailable"
            return
        if (self._check_control_safe_for_write() or self._maintenance or self._intake_closed()
                or self._control_meta.get("mtw_native_ci_intake")):
            return
        intake_rec = dict(nonce=nonce, since=now_ts, sha=tip, failures=failures_meta, issue_id=None,
                          ci_autopilot_id=ci["autopilot_id"], dispatch_run_id=self.task_id or "manual",
                          document=_evidence_digest(desc.replace("\r\n", "\n").rstrip("\r\n")))
        self._set_meta(self.control_id, "mtw_native_ci_intake", compact_json(intake_rec))
        if self._intake_closed():
            self._delete_meta(self.control_id, "mtw_native_ci_intake")
            return
        self._consume_write()
        try:
            created = self.io.cli(
                "issue", "create", "--project", self.project, "--status", "todo",
                "--title", multica_api.issue_title(f"{self.branch} {tip[:12]}", "ci"),
                "--priority", "urgent", "--description-stdin", "--pr-auto-complete", "off", stdin=desc)
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            if isinstance(exc, RuntimeError) and not multica_api.is_transient_transport_error(exc):
                raise
            created = None  # Never replay issue create. Recover from exact attested contents.
        if isinstance(created, dict) and created.get("id"):
            intake_rec["issue_id"] = created["id"]
            self._set_meta(self.control_id, "mtw_native_ci_intake", compact_json(intake_rec))
        confirmed = self._recover_pending_ci_intake(new_issue=bool(intake_rec.get("issue_id")))
        if confirmed:
            ci["created_issue"] = confirmed
        else:
            ci["waiting_reason"] = "pending_ci_intake_recovery"

    # ------------------------------------------------------------------
    # Health / heartbeat & entry point
    # ------------------------------------------------------------------
    def _health_keys(self):
        if self.mode == "qa_handoff":
            return "mtw_native_qa_handoff_health", "mtw_native_qa_handoff_heartbeat"
        if self.mode == "qa":
            return "mtw_native_qa_health", "mtw_native_qa_heartbeat"
        return "mtw_native_health", "mtw_native_heartbeat"

    def _record_capacity_block(self, item, key):
        """Allow a full schedule interval for the ordinary recovery path."""
        iid = item["id"]
        reason = "issue_metadata_capacity"
        self._block(iid, reason)
        ticket = issue_meta(item).get("mtw_ticket")
        fingerprint = hashlib.sha256(compact_json([ticket, key]).encode()).hexdigest()[:16]
        now = int(self.io.now().timestamp())
        previous = parse_json_str(self._control_meta.get(self._health_keys()[0]))
        rows = previous.get("blocked") if isinstance(previous, dict) else None
        prior = next((r for r in rows if isinstance(r, dict) and r.get("id") == iid
                      and r.get("reason") == reason and r.get("fingerprint") == fingerprint), {}) if isinstance(rows, list) else {}
        since = prior.get("since")
        if type(since) is not int or not 0 < since <= now:
            since = now
        self._capacity_blocks[iid] = dict(since=since, fingerprint=fingerprint)
        if now - since < DEV_INTERVAL_MINUTES * 60:
            return
        with multica_api.uncached_reads():
            try:
                fresh = self._get_issue(iid)
            except IssueReadError:
                return
        if (fresh.get("id") != iid or fresh.get("project_id") != self.project
                or fresh.get("status") not in OPEN_STATUSES.split(",")
                or issue_meta(fresh).get("mtw_ticket") != ticket):
            return
        self._system_blocked[iid] = reason
        self._notify_system_block(iid, reason, issue=fresh,
                                  details=[f"调度已连续受阻 {(now - since) // 60} 分钟。"])

    def _restore_dispatch_order(self):
        h_key, _ = self._health_keys()
        previous = parse_json_str(self._control_meta.get(h_key))
        if not isinstance(previous, dict):
            return
        if self.mode == "dev":
            count = previous.get("dev_bypasses")
            self._dev_bypasses = count if type(count) is int and 0 <= count <= DEV_BYPASS_LIMIT else 0
        last = previous.get("last_assigned")
        if isinstance(last, dict):
            self._last_assigned = {
                role: last[role] for role, members in self.pools.items()
                if len(members) > 1 and any(w["id"] == last.get(role) for w in members)
            }

    def _write_health(self):
        if self.mode == "audit" or self.dry_run:
            return
        utc = self.io.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        health = dict(
            utc=utc,
            mode=self.mode,
            scanned=self.report["scanned"],
            eligible=self.report["eligible"],
            dispatched=self.report["dispatched"],
            handoffs=self.report["handoffs"],
            waiting=self.report["waiting"],
            blocked=[dict(row, **self._capacity_blocks.get(row["id"], {}))
                     if row["reason"] == "issue_metadata_capacity" else row
                     for row in self.report["blocked"][:20]],
            native=True,
            autopilot_status=self.report["autopilot_status"],
            latest_run_status=self.report["latest_run_status"],
            pending_or_running=self.report["pending_or_running"],
            preflight_blocked=self.report["preflight_blocked"],
            unconsumed_handoffs=self.report["unconsumed_handoffs"],
        )
        if "ci_origin_wait" in self.report:
            health["ci_origin_wait"] = dict(list(self.report["ci_origin_wait"].items())[:100])
        if "ci" in self.report:
            ci = self.report["ci"]
            previous = parse_json_str(self._control_meta.get("mtw_native_ci_health"))
            if ci.get("waiting_reason"):
                key = ("waiting_reason", "head_sha")
                if isinstance(previous, dict) and all(previous.get(k) == ci.get(k) for k in key):
                    ci["since"] = previous.get("since") or previous.get("utc")
                else:
                    ci["since"] = utc
            self._set_meta(self.control_id, "mtw_native_ci_health", compact_json(ci), count_budget=False)
            self._set_meta(self.control_id, "mtw_native_ci_heartbeat", ci["utc"], count_budget=False)
        if "drain" in self.report:
            # Detailed lists are in the Run and the saved window. Bound heartbeat writes too.
            health["drain"] = {k: len(v) if isinstance(v, (list, dict)) else v
                               for k, v in self.report["drain"].items()}
        h_key, hb_key = self._health_keys()
        if self._last_assigned:
            health["last_assigned"] = self._last_assigned
        if self.mode in ("qa", "qa_handoff"):
            health["deployment_wait"] = self.report.get("deployment_wait")
            if health["deployment_wait"]:
                previous = parse_json_str(self._control_meta.get(h_key))
                if not isinstance(previous, dict) or previous.get("deployment_wait") != health["deployment_wait"]:
                    other = parse_json_str(self._control_meta.get(
                        "mtw_native_qa_health" if self.mode == "qa_handoff" else "mtw_native_qa_handoff_health"))
                    if isinstance(other, dict) and other.get("deployment_wait") == health["deployment_wait"]:
                        previous = other
                started = (parse_iso(previous.get("deployment_since")) if isinstance(previous, dict)
                           and previous.get("deployment_wait") == health["deployment_wait"] else None)
                health["deployment_since"] = format_utc(started or self.io.now())
            health["qa_waits"] = {k: len(v) for k, v in self.report.get("qa_waits", {}).items()}
            gaps = self.report.get("qa_gaps", {})
            health.update(qa_gap_count=len(gaps), qa_gaps=dict(list(gaps.items())[:10]))
            if (self.mode == "qa" and valid_sha(self._last_qa_tip) and not self._explore_intake_created
                    and not self.report.get("dispatched") and not self.report.get("eligible")):
                health["idle_tip"] = self._last_qa_tip
        else:
            health["dev_bypasses"] = self._dev_bypasses
        health["recoveries"] = {}
        for action in self.report["actions"]:
            kind = action["kind"]
            if kind == "worker_retry_wait" and len(health.get("retry_cooldowns", {})) < 20:
                health.setdefault("retry_cooldowns", {})[action["issue"]] = action["until"]
            if kind == "wait_capacity_confirmed" and len(health.get("capacity_waits", {})) < dispatch_capacity.MAX_WAIT_RECORDS:
                health.setdefault("capacity_waits", {})[action["issue"]] = [action["revision"], action["worker"]]
            if kind.startswith(("recovered_", "resume_")) or kind in {
                    "intervention_recovered", "intake_reconciled", "retired_unstarted_merge",
                    "observed_completed_merge", "deployment_recovered", "infrastructure_requeue", "quota_requeue"}:
                health["recoveries"][kind] = health["recoveries"].get(kind, 0) + 1
        health["notifications"] = {k: v for k, v in self.report["notifications"].items() if k != "events"}
        if self._completion_since:
            health["completion_since"] = self._completion_since
        if "qa_catalog_error" in self.report:
            health["qa_catalog_error"] = self.report["qa_catalog_error"]
        if not self.dry_run and self.mode == "dev":
            now_unix = int(self.io.now().timestamp())
            for ckey in sorted(k for k in self._control_meta if k.startswith("mtw_cooldown.")):
                cd = parse_json_str(self._control_meta.get(ckey))
                aid = ckey.split(".", 1)[1]
                cur_rt = self._worker_runtime_id(aid)
                stale_rt = isinstance(cd, dict) and bool(cd.get("runtime_id")) and bool(cur_rt) and cd["runtime_id"] != cur_rt
                expired = isinstance(cd, dict) and isinstance(cd.get("until"), (int, float)) and cd["until"] <= now_unix
                if (expired or stale_rt) and self.writes < self.write_limit:
                    self._delete_meta(self.control_id, ckey)
        self._set_meta(self.control_id, h_key, compact_json(health), count_budget=False)
        self._set_meta(self.control_id, hb_key, utc, count_budget=False)
        if (self._autopilots.get(self.mode, {}).get("status") == "active"
                and not self._control_meta.get("mtw_native_operator_hold")
                and not (self.runtime_home and self._control_meta.get("mtw_native_activation") == "active")):
            self._set_meta(self.control_id, "mtw_native_activation", "active", count_budget=False)

    def run(self):
        started = time.perf_counter()
        self._gh_cache.clear()
        self._all_issues_cache = None
        self._last_qa_tip = None
        self._explore_intake_created = False
        ws_token = multica_api.workspace_id.set(self.workspace)
        prof_token = multica_api.profile.set(self.config.get("profile") or None)
        try:
            # Pre-shared-lock Runs keep their immutable old contract. New passes
            # stay read-only until those exact Runs finish; no timeout can bypass it.
            if self.mode != "audit" and self._legacy_runs_pending():
                self.report["exit_reason"] = "legacy_runs_pending"
                return self.report
            guard = self._check_control_safe_for_write()
            if guard and self.mode != "audit":
                if (guard == "operator_hold" and self._control_meta.get("mtw_native_operator_hold") == "protection"):
                    self._notify_system_block(self.control_id, "protection_paused")
                self.report["exit_reason"] = guard
                return self.report

            stop = self._check_autopilot_protection_and_staleness()
            if stop:
                self.report["exit_reason"] = stop
                return self.report

            self._restore_dispatch_order()
            if self.mode == "audit":
                self._inspect_pools()
                import worker_release_audit
                expected_release = worker_release_audit.expected_release()
                open_issues = self._list_issues(include_closed=False)
                self.report["scanned"] = len(open_issues)
                self.report["unconsumed_handoffs"] = sum(
                    1 for i in open_issues
                    if "mtw_native_handoff" in issue_meta(i) or (
                        issue_meta(i).get("mtw_ticket")
                        and issue_meta(i).get("mtw_result", "").startswith(issue_meta(i)["mtw_ticket"] + ":")
                        and issue_meta(i).get("mtw_consumed") != issue_meta(i)["mtw_ticket"]
                    )
                )
                self.report["merge_slot"] = parse_json_str(self._control_meta.get(MERGE_SLOT_KEY))
                self.report["autopilots"] = {k: v.get("status") for k, v in self._autopilots.items()}
                self.report["pools"] = {
                    role: [
                        dict(id=w["id"], name=w["name"], occupied=w["occupied"], limit=w["limit"], paused=w["paused"],
                             maximum=w["maximum"], capacity_until=w["capacity_until"],
                             concurrency=self._worker_concurrency(w),
                             release=worker_release_audit.inspect(w.get("agent"), expected_release),
                             cooling=w["cooldown_until"] > 0, reasons=w["reasons"])
                        for w in members
                    ]
                    for role, members in self._pool_status.items()
                }
                self.report["exit_reason"] = "audit_ok"
                return self.report

            drain = None
            drain_started_now = False
            if self.mode == "dev" and self.runtime_home and self.require_live_trigger and not self.dry_run:
                self._observations = []
            scan_until = self.io.now()
            try:
                if self.mode == "dev":
                    try:
                        self._check_branch_ci()
                    except IssueReadError:
                        self._block(self.control_id, "issue_io_unavailable")
                        if "ci" in self.report:
                            self.report["ci"]["waiting_reason"] = "pending_ci_intake_recovery"
                open_issues = self._list_issues(include_closed=False)
                self._routing_issues = {
                    row["id"] for row in open_issues if row.get("project_id") == self.project
                    and row["id"] != self.control_id and issue_meta(row).get("mtw_native_scope") == self.scope
                    and not issue_labels(row) & (self.excluded_labels | {CONTROL_LABEL})
                }
                window, stop = self._sync_work_schedule(open_issues)
                if stop:
                    self.report["exit_reason"] = stop
                    return self.report
                drain = window if window and window.get("mode") == "drain" else None
                drain_started_now = bool(drain and self._drain_started_in_pass)
                cutoff = queue_drain.expired_cutoff(window, self.io.now())
                if cutoff:
                    drain, stop = self._start_timed_drain(window, cutoff, open_issues)
                    if stop:
                        self.report["exit_reason"] = stop
                        return self.report
                    if drain:
                        drain_started_now = True
                    else:
                        # Pending creates still need ordinary recovery before the snapshot.
                        open_issues = [i for i in open_issues if queue_drain.before_cutoff(i, cutoff)]
                if not drain and not cutoff:
                    self._sync_explore_autopilot()
                if self.mode == "dev":
                    try:
                        dispatch_recovery.reconcile_intake(self, open_issues, draining=bool(drain))
                    except IssueReadError:
                        self._block(self.control_id, "issue_io_unavailable")
                    except (TypeError, KeyError, AttributeError):
                        self._notify_system_block(self.control_id, "intake_uncertain")
                if drain:
                    ids = set(drain["issue_ids"])
                    open_issues = [i for i in open_issues if i["id"] in ids]
                if self.mode == "dev":
                    try:
                        recovered = dispatch_recovery.reconcile_merge(self, open_issues)
                        if recovered:
                            open_issues = [i for i in open_issues if i["id"] != recovered]
                    except IssueReadError:
                        self._block(self.control_id, "issue_io_unavailable")
                    except (TypeError, AttributeError, KeyError, OverflowError):
                        self._notify_system_block(self.control_id, "merge_slot_uncertain")
                if not self._pool_status and (self.mode in ("qa", "qa_handoff") or (drain and open_issues) or any(
                        self._is_dev_lane_issue(i) or (self.unified_intake and is_explore_labels(issue_labels(i)))
                        or {CREATOR_ROUTE_LABEL, NEED_HUMAN_LABEL} <= issue_labels(i)
                        or issue_meta(i).get(NOTICE_KEY) for i in open_issues)):
                    if drain or not self._only_running_claims(open_issues):
                        self._inspect_pools()
                if self.mode == "dev" or self._autopilots["dev"]["status"] == "paused":
                    self._retry_interventions(open_issues)
                if self.mode == "dev":
                    rsi_queue.reconcile(self, open_issues)
                if not drain and technical_handoff.reconcile(self, open_issues) and not self._pool_status:
                    # The only issue on this pass may have started out blocked.
                    self._inspect_pools()
                if drain:
                    open_issues = [i for i in open_issues
                                   if not queue_drain.reason(i, self.excluded_labels, self.io.now(),
                                                             control=self._control_meta)]
                if self.mode == "dev":
                    if drain:
                        self._check_drain_qa_pool(open_issues)
                    self._run_dev_lane(open_issues)
                    self._explain_overlap_waits()
                    if self.runtime_home and not self.dry_run:
                        from worktree_recovery import sweep
                        recovered = sweep(self.runtime_home, self.io.cli, self.scope)
                        if recovered:
                            self._note("local_cleanup", outcomes=recovered)
                elif self.mode in ("qa", "qa_handoff"):
                    self._run_qa_lane(open_issues)
                if drain:
                    self._finish_drain(drain, started_now=drain_started_now)
            except WriteBudgetExhausted as exc:
                self.report["exit_reason"] = "write_budget_reached"
                self._note("write_budget_reached", detail=str(exc))
                if drain and drain_started_now and not self._work_window_notified:
                    try:
                        rows = queue_drain.inventory(self.project, self.io.cli)
                        paused = {lane for lane, rule in self._autopilots.items() if rule.get("status") == "paused"}
                        prog = queue_drain.progress(
                            drain, rows, self._control_meta, self.excluded_labels, self.io.now(),
                            stalled=self._drain_stalled, paused_lanes=paused,
                            system_blocked=self._system_blocked,
                        )
                        self.report["drain"] = prog
                        self._notify_work_window(drain, rows, prog, paused=False)
                    except Exception:
                        pass
            self._retry_completion_notifications(scan_until)
            self._write_health()
            return self.report
        finally:
            self._running_snapshot.clear()
            multica_api.workspace_id.reset(ws_token)
            multica_api.profile.reset(prof_token)
            if self._observations is not None:
                try:
                    dispatch_metrics.record(self.runtime_home, self.scope, self.control_id, self.io.now(),
                                            time.perf_counter() - started, self.report, self._observations,
                                            failed=sys.exc_info()[0] is not None)
                except dispatch_metrics.ERRORS:
                    self._note("progress_record_unavailable")
                finally:
                    self._observations = None


def load_dispatch_config(args):
    if args.config_file:
        data = multica_api.load(args.config_file)
    elif args.config_stdin:
        data = json.loads(sys.stdin.read())
    else:
        raise ValueError("Specify --config-file or --config-stdin")
    if isinstance(data, dict) and "embedded" in data and isinstance(data["embedded"], dict):
        data = data["embedded"]
    required = ("workspace", "project", "repository", "branch", "tech_lead", "control_issue", "dispatcher_agent", "native_scope", "pools")
    missing = [k for k in required if not data.get(k)]
    if missing:
        raise ValueError(f"Incomplete dispatch config; missing: {', '.join(missing)}")
    return data


def _failure_reason(exc):
    """Only emit fixed phrases. CLI errors may contain credentials or issue text."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return "command_timeout"
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json"
    if isinstance(exc, FileNotFoundError):
        return "missing_file_or_executable"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    message = str(exc).lower()
    for fragment, code in (
        ("incomplete or inconsistent native execution history after", "history_changed_after_3_retries"),
        ("native execution history", "invalid_run_history"),
        ("incomplete autopilot list", "incomplete_autopilot_list"),
        ("identity mismatch", "identity_mismatch"),
        ("dispatch task identity changed", "task_identity_mismatch"),
        ("ownership metadata mismatch", "ownership_mismatch"),
        ("read-back mismatch", "write_not_confirmed"),
        ("mismatched dispatch scope", "invalid_trigger_or_scope"),
        ("incomplete dispatch config", "incomplete_config"),
        ("tls handshake timeout", "tls_handshake_timeout"),
        ("tls handshake timed out", "tls_handshake_timeout"),
        ("timed out", "timeout"),
        ("i/o timeout", "timeout"),
        ("429 too many requests", "rate_limited"),
        ("too many requests", "rate_limited"),
        ("rate limit", "rate_limited"),
        ("500 internal server error", "upstream_server_error"),
        ("502 bad gateway", "upstream_server_error"),
        ("503 service unavailable", "upstream_server_error"),
        ("504 gateway timeout", "upstream_server_error"),
        ("bad gateway", "upstream_server_error"),
        ("service unavailable", "upstream_server_error"),
        ("gateway timeout", "upstream_server_error"),
        ("could not reach the multica server", "server_unreachable"),
        ("connection refused", "server_unreachable"),
        ("unexpected eof", "connection_eof"),
        ("metadata exceeds the 8kb size limit", "issue_metadata_capacity"),
        ("invalid fields parameter", "invalid_fields_parameter"),
        ("unauthorized", "unauthorized"),
        ("permission denied", "permission_denied"),
        ("connection reset", "connection_reset"),
        ("requested resource was not found", "resource_not_found"),
        ("404 not found", "resource_not_found"),
        ("409 conflict", "resource_conflict"),
        ("github read failed", "github_read_failed"),
    ):
        if fragment in message:
            return code
    if message.endswith(" eof") or message == "eof":
        return "connection_eof"
    return "unclassified"


_CLI_ERROR_PREFIX_RE = re.compile(r"^\('([a-z][a-z0-9_-]{0,24})',\s*'([a-z][a-z0-9_-]{0,24})'\):")


def _failure_command(exc):
    """Extract only an allowlisted 2-token CLI verb from multica_api RuntimeError."""
    if isinstance(exc, IssueMetadataCapacityError):
        return "issue.metadata"
    if not isinstance(exc, RuntimeError):
        return None
    match = _CLI_ERROR_PREFIX_RE.match(str(exc))
    return f"{match[1]}.{match[2]}" if match else None


def _report_failure(args, exc):
    # Use code locations from this release, never a raw traceback or command.
    folder = Path(__file__).parent
    stage = "dispatch"
    frame = exc.__traceback__
    while frame:
        code = frame.tb_frame.f_code
        source = Path(code.co_filename)
        if source.parent == folder and source.stem in {"native_dispatch", "native_autopilots", "multica_api", "dispatch_runtime"}:
            stage = f"{source.stem}.{code.co_name}:{frame.tb_lineno}"
        frame = frame.tb_next
    task = args.task_id or os.environ.get("MULTICA_TASK_ID", "")
    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", task):
        task = "unknown"
    mode = args.mode if args.mode in DISPATCH_TRIGGERS else "unknown"
    cmd = _failure_command(exc)
    cmd_part = f" cmd={cmd}" if cmd else ""
    line = (f"MTW_DISPATCH_ERROR utc={format_utc(datetime.now(timezone.utc))} mode={mode} task={task} "
            f"exit=1 stage={stage} type={type(exc).__name__}{cmd_part} reason={_failure_reason(exc)}")
    if not args.dry_run and mode != "audit":
        try:
            from runtime_bundle import installed_home
            home = installed_home(__file__)
            if home:
                path = home / "dispatcher.log"
                if path.is_symlink() or path.resolve() != path or (path.exists() and not path.is_file()):
                    raise ValueError("Unsafe log path")
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")
        except (OSError, ValueError, RuntimeError):
            line += " log=unavailable"
    print(line, file=sys.stderr)


def main(argv=None):
    if sys.platform == "win32":
        os.environ.setdefault("GODEBUG", "tlsmlkem=0")
    parser = argparse.ArgumentParser(
        description="Stateless single-pass Multica native dispatcher.",
        epilog="并发漂移排查：用线上 Dispatch 指令所引用的 --config-file 运行 --mode audit --dry-run，"
               "比较 pools[].concurrency 的登记值、线上值和指令标记，并单独检查 limit/capacity_until 临时限额。"
               "pools[].release 比较本次审计代码与节点指令绑定版本；different 只表示版本不同，不证明在途 Run 已切换。"
               "源码修复须发布、CI、同步节点并回读版本后才算生效；跨节点使用 member_sync，禁止改旧 release。"
               "由节点负责人同步节点配置、管理员重新发布调度登记；临时限额仅在获准恢复时使用 general_control.py --restore。"
               "保留创建者路由和原工单，以原单 assignee、claim 及对应 Run 确认实际恢复，不能只凭节点匹配成功。",
    )
    route = parser.add_mutually_exclusive_group(required=True)
    route.add_argument("--mode", choices=tuple(DISPATCH_TRIGGERS))
    route.add_argument("--trigger", nargs=2, metavar=("EVENT", "SCOPE"))
    parser.add_argument("--config-file", help="Path to immutable installation config JSON (or native.json).")
    parser.add_argument("--config-stdin", action="store_true", help="Read installation config JSON from stdin.")
    parser.add_argument("--task-id", help="Optional current Autopilot task/run ID for stale-trigger checking.")
    parser.add_argument("--dry-run", action="store_true", help="Compute decisions without performing writes.")
    parser.add_argument("--feishu-config", help="Optional path to local feishu-notify.json (auto-discovered beside --config-file when omitted).")
    args = parser.parse_args(argv)
    try:
        return _run_dispatch(args)
    except Exception as exc:
        _report_failure(args, exc)
        return 1


def _resolve_trigger_mode(trigger, config, *, config_file=None):
    try:
        return dispatch_mode(*trigger, config["native_scope"])
    except ValueError:
        event, target = trigger
        if event not in ("schedule", "manual") or not isinstance(target, str) or not target:
            raise
        lane_ids = {}
        for mode, key in (("dev", "autopilot_id"), ("qa", "qa_autopilot_id"), ("qa_handoff", "qa_handoff_autopilot_id")):
            val = config.get(key)
            if isinstance(val, str) and val:
                lane_ids[val] = mode
        if config_file:
            cfg_path = Path(config_file).expanduser().resolve()
            home = config_home(cfg_path) if cfg_path.parent.name == DISPATCH_CONFIG_DIRECTORY else cfg_path.parent
            native_path = home / "native.json"
            try:
                if native_path.is_file() and not native_path.is_symlink() and native_path.resolve() == native_path:
                    state = multica_api.load(native_path)
                    embedded = state.get("embedded") if isinstance(state, dict) else None
                    if (isinstance(state, dict)
                            and isinstance(embedded, dict)
                            and embedded.get("native_scope") == config["native_scope"]
                            and state.get("workspace") == config["workspace"]
                            and state.get("project") == config["project"]):
                        for mode, key in (
                            ("dev", "autopilot_id"),
                            ("qa", "qa_autopilot_id"),
                            ("qa_handoff", "qa_handoff_autopilot_id"),
                        ):
                            val = state.get(key)
                            if isinstance(val, str) and val:
                                lane_ids[val] = mode
            except (OSError, ValueError, TypeError):
                pass
        if target in lane_ids:
            return lane_ids[target]
        raise


def _run_dispatch(args):
    config = load_dispatch_config(args)
    claimed_run_id = None
    if args.trigger:
        args.mode = _resolve_trigger_mode(args.trigger, config, config_file=args.config_file)
        task = os.environ.get("MULTICA_TASK_ID")
        if task and args.task_id and args.task_id != task:
            if args.mode == "audit":
                raise ValueError("Dispatch task identity changed")
            claimed_run_id = args.task_id
        args.task_id = task or args.task_id
    if args.mode == "audit":
        args.dry_run = True
    io = DispatcherIO()
    notifier = None
    notifier_error = None
    feishu_cfg_path = args.feishu_config or os.environ.get("MTW_FEISHU_CONFIG")
    cache_dir = None
    if args.config_file:
        config_file = Path(args.config_file).expanduser().absolute()
        cache_dir = config_home(config_file) if config_file.parent.name == DISPATCH_CONFIG_DIRECTORY else config_file.resolve().parent
    try:
        notifier = FeishuNotifier.from_cache_dir(
            cache_dir,
            config_path=feishu_cfg_path,
            cli_fn=io.cli,
            now_fn=io.now,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        notifier = None
        notifier_error = _failure_reason(exc)
    dispatcher = NativeDispatcher(
        config,
        mode=args.mode,
        io=io,
        task_id=args.task_id,
        claimed_run_id=claimed_run_id,
        dry_run=args.dry_run,
        notifier=notifier,
    )
    dispatcher.require_live_trigger = bool(args.trigger)
    dispatcher.config_home = cache_dir
    if Path(__file__).resolve().parents[2].name == "releases":
        from runtime_bundle import installed_home
        dispatcher.runtime_home = installed_home(__file__)
    if notifier_error:
        dispatcher.report["notifications"]["config_error"] = notifier_error
    try:
        if dispatcher.runtime_home and args.mode in ("dev", "qa", "qa_handoff") and not args.dry_run:
            from dispatch_runtime import run_exclusive
            result = run_exclusive(dispatcher)
        else:
            result = dispatcher.run()
    except Exception as exc:
        if dispatcher._control_meta and args.trigger and not args.dry_run and args.mode != "audit":
            # A failed pass alone is not a call for intervention. Watchdog
            # already monitors persistent failures and missed heartbeats.
            code = _failure_reason(exc)
            reason = {
                "unauthorized": "dispatch_access_denied",
                "permission_denied": "dispatch_access_denied",
                "identity_mismatch": "dispatch_binding_mismatch",
                "ownership_mismatch": "dispatch_binding_mismatch",
            }.get(code)
            if reason:
                dispatcher._notify_system_block(dispatcher.control_id, reason,
                                                details=[f"调度模式 {args.mode}，诊断代码 {code}"])
        raise
    if args.trigger and not args.dry_run and args.mode != "audit":
        idle_exploration = result.get("idle_exploration")
        result = {key: result.get(key) for key in ("mode", "drain", "deployment_wait", "exit_reason", "scanned", "dispatched",
                                                "handoffs", "waiting", "closed", "writes", "blocked")}
        if idle_exploration:
            result["idle_exploration"] = idle_exploration
        result["blocked"] = (result["blocked"] or [])[:5]
        result["notifications"] = {k: v for k, v in dispatcher.report["notifications"].items() if k != "events"}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
