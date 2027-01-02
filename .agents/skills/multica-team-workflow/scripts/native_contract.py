"""Compile the native Agent's policy. This module is installation/test code, never a scheduler."""

from collections import Counter
import hashlib
import json
import re
from typing import NamedTuple, TypedDict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

PROTOCOL = 1
LEGACY_CI_TRIGGER = "MTW_NATIVE_CI_REPAIR"
DISPATCH_TRIGGERS = {
    "dev": "MTW_NATIVE_DISPATCH",
    "qa": "MTW_NATIVE_QA_DISPATCH",
    "qa_handoff": "MTW_NATIVE_QA_HANDOFF",
    "audit": "MTW_NATIVE_AUDIT",
}


def dispatch_mode(trigger: str, scope: str, expected_scope: str) -> str:
    if scope and scope == expected_scope:
        for mode, name in DISPATCH_TRIGGERS.items():
            if trigger == name:
                return mode
    raise ValueError("Unknown trigger or mismatched dispatch scope")


RUN_TERMINAL = frozenset({"completed", "failed", "cancelled", "canceled", "timed_out"})
PROVIDER_RESULTS = {
    "usage_limit": "quota",
    "resource_exhausted": "quota",
    "quota_exceeded": "quota",
    "quota_exhausted": "quota",
    "insufficient_quota": "quota",
    "insufficient_balance": "quota",
}
QA_BUDGET_LINE = "MTW_NATIVE_QA_BUDGET 3"
QA_FINDINGS_LINE = "MTW_NATIVE_QA_FINDINGS 1"
QA_REFACTOR_LINE = "MTW_NATIVE_QA_REFACTOR 1"
QA_SWEEP_LINE = "MTW_NATIVE_QA_SWEEP 1"
PY_DISPATCH_MARKER = "MTW_NATIVE_PY_DISPATCH 1"
DELIVERY_MARKER = "MTW_NATIVE_PRECOMMIT 2"
CI_MARKER = "MTW_NATIVE_CI_POLICY 1"
VERIFY_PY_MARKER = "MTW_NATIVE_PY_VERIFY 1"
MTW_METADATA_PREFIX = ".mtw/"
VERIFY_MERGE = "MTW_VERIFY_MERGE "
CI_MODES = ("configured", "strict", "verify-only")
QA_SURFACES = ("web", "cli")
QA_SURFACE_CLI_MARKER = "MTW_NATIVE_QA_SURFACE cli"
_AUDIT_MODULE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]{0,127}$")
_AUDIT_MODULE_FORBIDDEN_ROOTS = frozenset({".git", ".multica", ".mtw", "node_modules", "__pycache__", ".venv", "venv"})


def normalize_qa_surface(value, *, default: str = "web") -> str:
    if value is None or value == "":
        return default
    if not isinstance(value, str) or value.strip().lower() not in QA_SURFACES:
        raise ValueError(f"Invalid QA surface: {value!r}; expected one of {', '.join(QA_SURFACES)}")
    return value.strip().lower()


def normalize_audit_modules(modules) -> list[str]:
    if modules is None:
        return []
    if not isinstance(modules, (list, tuple)):
        raise ValueError("audit_modules must be a sequence of relative module paths")
    cleaned: list[str] = []
    for raw in modules:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"Invalid audit module path: {raw!r}")
        norm = raw.strip()
        if norm == ".":
            if "." not in cleaned:
                cleaned.append(".")
            continue
        if "\\" in norm or norm.startswith("/") or "\0" in norm or (len(norm) >= 2 and norm[1] == ":"):
            raise ValueError(f"Audit module must be a relative POSIX directory path: {raw!r}")
        parts = [p for p in norm.strip("/").split("/") if p]
        if not parts or any(p in (".", "..") or not _AUDIT_MODULE_SEGMENT_RE.fullmatch(p) for p in parts):
            raise ValueError(f"Invalid audit module segment in {raw!r}")
        if parts[0].lower() in _AUDIT_MODULE_FORBIDDEN_ROOTS or any(p.lower() in ("__pycache__", "node_modules") for p in parts):
            raise ValueError(f"Disallowed audit module path: {raw!r}")
        rel = "/".join(parts)
        if rel not in cleaned:
            cleaned.append(rel)
    if len(cleaned) > 32:
        raise ValueError("Too many audit modules (maximum 32)")
    return cleaned
LABEL_PREFIX = "mtw:"
ISSUE_PRIORITIES = ("urgent", "high", "medium", "low", "none")
EXPLICIT_ISSUE_PRIORITIES = ("urgent", "high", "medium", "low")
ISSUE_PRIORITY_RANK = {"urgent": 0, "high": 1, "medium": 2, "low": 3}
ISSUE_PRIORITY_CLI_CHOICES = (
    "urgent", "high", "medium", "low", "none",
    "P0", "P1", "P2", "P3", "p0", "p1", "p2", "p3",
)
DEFAULT_KIND_PRIORITY = {
    "ci": "urgent",
    "ci-repair": "urgent",
    "feature": "high",
    "catalog": "high",
    "bug": "medium",
    "testcase": "medium",
    "explore": "medium",
    "qa": "medium",
    "opt": "low",
    "optimization": "low",
    "refactor": "low",
}
_MODULE_PRIORITY_KINDS = frozenset({
    "catalog", "testcase", "test", "explore", "qa", "qa-session", "opt", "optimization", "refactor",
})
_TITLE_P_LEVEL_RE = re.compile(r"(?<![A-Za-z0-9])\[(P[0123])\](?![A-Za-z0-9])", re.I)


def _canonical_priority_kind(kind) -> str | None:
    if not isinstance(kind, str) or not kind.strip():
        return None
    norm = kind.strip().lower()
    if norm.startswith("mtw:type:"):
        norm = norm[len("mtw:type:"):]
    return {
        "refactor": "opt",
        "optimization": "opt",
        "test": "testcase",
        "qa-session": "explore",
        "qa": "explore",
        "ci-repair": "ci",
    }.get(norm, norm)


def normalize_issue_priority(value, *, kind: str | None = None, allow_none: bool = True) -> str | None:
    """Normalize Multica issue priority (`urgent`/`high`/`medium`/`low`/`none`) or P0-P3 shorthand."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid priority: {value!r}")
    raw = value.strip()
    if not raw:
        return None
    lower = raw.lower()
    if lower in ISSUE_PRIORITY_RANK:
        return lower
    if lower == "none":
        if allow_none:
            return "none"
        raise ValueError(f"Invalid priority: {value!r}")
    upper = raw.upper()
    if upper in ("P0", "P1", "P2", "P3"):
        norm_kind = _canonical_priority_kind(kind)
        if norm_kind in _MODULE_PRIORITY_KINDS:
            return {"P0": "high", "P1": "medium", "P2": "low", "P3": "low"}[upper]
        return {"P0": "urgent", "P1": "high", "P2": "medium", "P3": "low"}[upper]
    raise ValueError(f"Invalid priority: {value!r}; expected urgent, high, medium, low, none (or P0-P3)")


def default_issue_priority(kind: str | None = None) -> str:
    """Default Multica priority for a work kind when no explicit priority is provided."""
    norm = _canonical_priority_kind(kind)
    return DEFAULT_KIND_PRIORITY.get(norm or "", "medium")


def resolve_issue_priority(value=None, *, kind: str | None = None) -> str:
    """Resolve explicit priority (or P0-P3 shorthand), falling back to kind default when omitted."""
    normalized = normalize_issue_priority(value, kind=kind, allow_none=True)
    if normalized is None:
        return default_issue_priority(kind)
    return normalized


def parse_json_str(value):
    """Parse a non-empty JSON string, returning None on non-string or invalid JSON."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def issue_labels(issue) -> set[str]:
    """Return normalized label name set from an issue payload."""
    if not isinstance(issue, dict):
        return set()
    return {
        row["name"]
        for row in (issue.get("labels") or [])
        if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"]
    }


def issue_meta(issue) -> dict:
    """Return issue metadata dictionary, defaulting to an empty dict."""
    raw = issue.get("metadata") if isinstance(issue, dict) else None
    return raw if isinstance(raw, dict) else {}


HUMAN_ACTION_CODES = ("access", "decision", "workspace", "environment")


def ticket_actions(meta, ticket):
    """Return only explicit requests belonging to this exact ticket, including partial reports."""
    return {key: meta[key] for key in ("mtw_human_action", "mtw_qa_action")
            if ticket and isinstance(meta.get(key), str) and meta[key].startswith(ticket + ":")}


def stage_one_environment_stop(meta, claim):
    """An explicit local failure after a successful preflight, before testing or delivery."""
    ticket = meta.get("mtw_ticket")
    pf = parse_json_str(meta.get("mtw_native_preflight"))
    reviewed = meta.get("mtw_reviewed")
    if (not isinstance(ticket, str) or not isinstance(pf, dict) or not isinstance(reviewed, str)
            or claim.get("ticket") != ticket or claim.get("state") != "assigned" or claim.get("role") != "verify"
            or claim.get("stage") != "mtw:verify:stage-1" or not claim.get("run_id") or not claim.get("agent")
            or meta.get("mtw_human_action") != ticket + ":environment" or meta.get("mtw_result") != ticket + ":human"
            or "mtw_qa_action" in meta or "mtw_tested" in meta or "mtw_issue_workspace" not in meta
            or pf.get("status") != "ready" or pf.get("reasons")
            or (pf.get("ticket"), pf.get("run"), pf.get("agent")) != (ticket, claim["run_id"], claim["agent"])):
        return False
    reviewer, _, candidate = reviewed.partition(":")
    return bool((parse_ticket(reviewer) or {}).get("role") == "review"
                and reviewed == claim.get("input") == meta.get("mtw_review_input")
                and candidate == meta.get("mtw_candidate") and parse_candidate(candidate))


def effective_issue_priority_rank(item) -> int:
    """Return numeric dispatch priority rank (0=urgent, 1=high, 2=medium, 3=low) for an issue."""
    raw = item.get("priority") if isinstance(item, dict) else None
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in ISSUE_PRIORITY_RANK:
            return ISSUE_PRIORITY_RANK[key]
    labels = issue_labels(item)
    if CI_REPAIR_LABEL in labels:
        return ISSUE_PRIORITY_RANK["urgent"]
    if CATALOG_LABEL in labels or FEATURE_LABEL in labels:
        return ISSUE_PRIORITY_RANK["high"]
    if "mtw:type:bug" in labels:
        return ISSUE_PRIORITY_RANK["high"] if "mtw:regression" in labels else ISSUE_PRIORITY_RANK["medium"]
    if TESTCASE_LABEL in labels:
        title = item.get("title") if isinstance(item, dict) else ""
        match = _TITLE_P_LEVEL_RE.search(title or "")
        if match:
            mapped = normalize_issue_priority(match.group(1), kind="testcase")
            if mapped in ISSUE_PRIORITY_RANK:
                return ISSUE_PRIORITY_RANK[mapped]
        return ISSUE_PRIORITY_RANK["medium"]
    if labels & EXPLORE_LABELS:
        return ISSUE_PRIORITY_RANK["medium"]
    if QA_OPTIMIZATION_LABEL in labels:
        return ISSUE_PRIORITY_RANK["low"]
    return ISSUE_PRIORITY_RANK["low"]


QA_BUG_SOURCE_LABEL = "mtw:source:qabot"
ISSUE_BUG_SOURCE_LABEL = "mtw:source:issuebot"
TEST_BUG_SOURCE_LABEL = "mtw:source:testbot"
VERIFY_BUG_SOURCE_LABEL = "mtw:source:verifybot"
FEATURE_LABEL = "mtw:type:feature"
QA_OPTIMIZATION_LABEL = "mtw:type:optimization"
PERFORMANCE_PROMPT = "make this 100x faster"
PERFORMANCE_HINT = f"“{PERFORMANCE_PROMPT}”（提速 100 倍）仅为优化方向，不作为硬性验收指标。"
PERFORMANCE_INTAKE = (
    "性能或内存优化单写明可验证的收益、代表性负载和测量方法。"
    f"在验收条件之外，单末只附一次完整提示「{PERFORMANCE_HINT}」"
)
TESTCASE_LABEL = "mtw:type:testcase"
CATALOG_LABEL = "mtw:type:catalog"
EXPLORE_LABEL = "mtw:type:explore"
LEGACY_EXPLORE_LABEL = "mtw:type:qa-session"
EXPLORE_LABELS = frozenset({EXPLORE_LABEL, LEGACY_EXPLORE_LABEL})
INTAKE_STAGE = "mtw:intake:pending"
UNIFIED_INTAKE_MARKER = "MTW_NATIVE_UNIFIED_INTAKE 1"


def clarify_performance_hint(kind: str, body: str) -> str:
    """Qualify the standalone footer from older drafts before adding intake markers."""
    if kind == "opt":
        prefix, newline, last = body.rstrip().rpartition("\n")
        if last.strip().casefold() == PERFORMANCE_PROMPT:
            return prefix + newline + PERFORMANCE_HINT
    return body


def is_explore_labels(labels):
    return bool(set(labels) & EXPLORE_LABELS)
QA_FINDING_TYPES = frozenset({"mtw:type:bug", QA_OPTIMIZATION_LABEL, TESTCASE_LABEL, CATALOG_LABEL})
ISSUEBOT_TYPES = frozenset({"mtw:type:bug", FEATURE_LABEL, QA_OPTIMIZATION_LABEL, TESTCASE_LABEL, CATALOG_LABEL})
TESTBOT_FINDING_TYPES = frozenset({"mtw:type:bug"})
VERIFY_FOLLOWUP_TYPES = frozenset({"mtw:type:bug"})
SOURCE_LABELS = frozenset({QA_BUG_SOURCE_LABEL, ISSUE_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL, VERIFY_BUG_SOURCE_LABEL})
SOURCE_TYPES = {
    QA_BUG_SOURCE_LABEL: QA_FINDING_TYPES,
    ISSUE_BUG_SOURCE_LABEL: ISSUEBOT_TYPES,
    TEST_BUG_SOURCE_LABEL: TESTBOT_FINDING_TYPES,
    VERIFY_BUG_SOURCE_LABEL: VERIFY_FOLLOWUP_TYPES,
}
OPTIMIZATION_GRANT = "MTW_VERIFY_OPTIMIZATION "
CI_REPAIR_LABEL = "mtw:type:ci-repair"
BRANCH_CI_MARKER = "MTW_NATIVE_BRANCH_CI 1"
BRANCH_CI_GRANT = "MTW_VERIFY_BRANCH_CI "
CI_DELIVERY = ("deny", "manual", "auto")
CONTROL_LABEL = "mtw:type:dispatch-control"
CREATOR_ROUTE_LABEL = "mtw:route:creator"
MANUAL_INTAKE_KEY = "mtw_manual_intake"


def issue_creator_owner(item, scope, agent_owner):
    """Resolve the original human intake owner, never the current assignee."""
    creator, meta = item.get("creator_id"), issue_meta(item)
    if MANUAL_INTAKE_KEY in meta:
        origin = parse_json_str(meta[MANUAL_INTAKE_KEY])
        if (not isinstance(origin, dict) or origin.get("version") != 1
                or origin.get("scope") != scope or origin.get("agent") != creator
                or item.get("creator_type") != "agent" or not origin.get("run")):
            return None
        owner = origin.get("owner")
    elif item.get("creator_type") == "member":
        owner = creator
    elif item.get("creator_type") == "agent":
        requester = item.get("requester_id") if "mtw_external_intake" in meta else None
        owner = requester if requester is not None else agent_owner(creator)
    else:
        owner = None
    return owner if isinstance(owner, str) and owner.strip() else None


PR_MERGE_LABEL = "mtw:type:pr"
PR_MERGE_MARKER = "MTW_PR_REQUEST "
PR_MERGE_STAGE = "mtw:merge:pending"
PR_MERGE_INPUT = "mtw_pr_request"
PR_TYPE_LABELS = frozenset({
    "mtw:type:bug", FEATURE_LABEL, QA_OPTIMIZATION_LABEL, TESTCASE_LABEL, CATALOG_LABEL, CI_REPAIR_LABEL,
    PR_MERGE_LABEL, EXPLORE_LABEL, LEGACY_EXPLORE_LABEL, CONTROL_LABEL,
})
# Pure orchestration records, shared by installation views and their tests.
# Bugs and CI repair issues carry real work and must remain on business boards.
INTERNAL_ISSUE_LABELS = (EXPLORE_LABEL, CONTROL_LABEL)
CONTROL_HOLDS = ("mtw_native_operator_hold", "mtw_admin_transfer", "mtw_native_maintenance")
CATALOG_FORMAT = {"allow": "mtw-features-v1", "split": "mtw-features-v2"}
CONTROL_STATUS = "cancelled"
CONTROL_ALLOWED_STATUSES = frozenset({CONTROL_STATUS, "blocked"})
WORKFLOW_LABELS = frozenset({
    CREATOR_ROUTE_LABEL,
    QA_BUG_SOURCE_LABEL, ISSUE_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL, VERIFY_BUG_SOURCE_LABEL, FEATURE_LABEL, QA_OPTIMIZATION_LABEL, TESTCASE_LABEL, CATALOG_LABEL, CONTROL_LABEL, CI_REPAIR_LABEL, "mtw:type:bug", EXPLORE_LABEL, PR_MERGE_LABEL,
    "mtw:regression", "mtw:need-human", "mtw:quota-retry", INTAKE_STAGE, "mtw:review:pending",
    "mtw:verify:stage-1", "mtw:verify:deliver", "mtw:verify:ci", "mtw:verify:stage-2", PR_MERGE_STAGE,
    *(f"mtw:attempt:{n}" for n in range(4)),
})
BOT_PAUSE_MARKER = "MTW_NATIVE_BOT_PAUSE 1"
BOT_PAUSE_PREFIX = "mtw_dispatch_pause."
WORK_WINDOW_KEY = "mtw_native_work_window"
EXPLORE_PAUSE_KEY = "mtw_native_explore_paused"
EXPLORE_RESUMED_AT_KEY = "mtw_native_qa_resumed_at"
HUMAN_RECOVERY_KEY = "mtw_human_recovery"
WORK_MODE_KEY = "mtw_native_work_mode"
WORK_MODES = ("explore", "existing-only")
WORK_MODE_MARKER = "MTW_NATIVE_WORK_MODE 1"
WORK_SCHEDULE_WINDOWS_MARKER = "MTW_NATIVE_WORK_SCHEDULE 2"
EXPLORE_PERCENT_KEY = "mtw_native_explore_percent"
EXPLORE_PERCENT_MARKER = "MTW_NATIVE_EXPLORE_PERCENT 1"
EXPLORE_BATCH_LIMIT = 3


def parse_explore_percent(raw):
    if raw is None:
        return 100
    if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,3}", raw):
        raw = int(raw)
    if type(raw) is not int or not 0 <= raw <= 100:
        raise ValueError("Expected an exploration percentage from 0 to 100")
    return raw


def parse_work_mode(raw):
    if raw is None or raw == "":
        return "explore"
    if raw not in WORK_MODES:
        raise ValueError("Invalid mtw_native_work_mode; expected explore or existing-only")
    return raw


WORK_SCHEDULE_KEY = "mtw_native_work_schedule"
# Local native.json key: the encoded CONTROL schedule this machine last wrote or confirmed.
WORK_SCHEDULE_SYNCED = "work_schedule_synced"
# Local native.json key: the Generalbot workspace-access flag this machine last wrote or confirmed.
GENERAL_WORKSPACE_SYNCED = "general_workspace_synced"
TEST_BASELINE_BLOCKED_KEY = "mtw_native_test_baseline_blocked"
WORK_WINDOW_MARKER = "MTW_NATIVE_WORK_WINDOW 1"
DRAIN_MARKER = "MTW_NATIVE_DRAIN 4"
WORK_WINDOW_HOLD_VALUE = "scheduled_pause"
FEISHU_NOTIFY_MARKER = "MTW_NATIVE_FEISHU_NOTIFY 1"
WORK_WINDOW_DEFAULT_TIMEZONE = "Asia/Shanghai"
WORK_SCHEDULE_DEFAULT_START = "09:00"
WORK_SCHEDULE_DEFAULT_END = "18:00"
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WORK_SCHEDULE_DEFAULT_DAYS = ("mon", "tue", "wed", "thu", "fri")
WORK_WINDOW_MIN_SECONDS = 60
WORK_WINDOW_MAX_SECONDS = 30 * 86400
DEV_FOLLOWERS = ("review", "verify")
PARALLEL_ROLES = ("qa", "dev", *DEV_FOLLOWERS)
MERGE_SLOT_KEY = "mtw_native_merge_slot"
MERGE_SLOT_MARKER = "MTW_NATIVE_MERGE_SLOT 1"
DEFAULT_CONCURRENCY = 3
ADMIN_CONCURRENCY = 1
DEFAULT_ISSUE_CONCURRENCY = 2
MAX_CONCURRENCY = 50
CONCURRENCY_MARKER = "MTW_NATIVE_CONCURRENCY "


class ExplorationBudget(NamedTuple):
    title: str
    minutes: int
    calls: int
    screenshots: int
    stop_minutes: int
    stop_calls: int


QA_BUDGETS = {
    "standard": ExplorationBudget("常规探索", 60, 80, 8, 55, 68),
    "story": ExplorationBudget("剧本试玩", 120, 160, 10, 110, 140),
    "refactor": ExplorationBudget("重构机会只读审计", 60, 80, 4, 55, 68),
    "sweep": ExplorationBudget("大模块定期维护重构只读审计", 120, 160, 6, 110, 140),
}


def budget_line(mode: str) -> str:
    b = QA_BUDGETS[mode]
    activity = "审计" if mode in ("refactor", "sweep") else "探索"
    return (f"- `qa_mode={mode}` {b.title}最多 {b.minutes} 分钟、{b.calls} 次工具调用、"
            f"{b.screenshots} 张截图读取。到 {b.stop_minutes} 分钟或 {b.stop_calls} 次调用即停止{activity}。")


def valid_concurrency(role, value):
    maximum = MAX_CONCURRENCY if role in (*PARALLEL_ROLES, "issue") else 1
    return type(value) is int and 1 <= value <= maximum


def worker_concurrency_matches(role, agent):
    """Older workers are safe only at one task. Reject stale limits before dispatch."""
    limit = agent.get("max_concurrent_tasks")
    markers = [line for line in (agent.get("instructions") or "").splitlines()
               if line.startswith(CONCURRENCY_MARKER)]
    return valid_concurrency(role, limit) and (
        markers == [CONCURRENCY_MARKER + str(limit)] or (not markers and limit == 1))


POLICY = {
    "delivery_marker": DELIVERY_MARKER,
    "ci_marker": CI_MARKER,
    "merge_role": "verify",
    "merge_stage": "mtw:verify:ci",
    "merge_slot": {"key": MERGE_SLOT_KEY, "limit": 1, "writer": "dispatch", "marker": MERGE_SLOT_MARKER},
    "stage_roles": {
        INTAKE_STAGE: "issue",
        "mtw:review:pending": "review", "mtw:verify:stage-1": "verify",
        "mtw:verify:deliver": "verify", "mtw:verify:ci": "verify", "mtw:verify:stage-2": "verify",
        PR_MERGE_STAGE: "verify",
    },
    "stage_inputs": {
        INTAKE_STAGE: "mtw_intake_requests",
        "mtw:review:pending": "mtw_candidate", "mtw:verify:stage-1": "mtw_reviewed",
        "mtw:verify:deliver": "mtw_tested", "mtw:verify:ci": "mtw_published",
        "mtw:verify:stage-2": "mtw_published", PR_MERGE_STAGE: PR_MERGE_INPUT,
    },
    "managed_labels": sorted(WORKFLOW_LABELS),
    "qa_bug_source_label": QA_BUG_SOURCE_LABEL,
    "issue_bug_source_label": ISSUE_BUG_SOURCE_LABEL,
    "test_bug_source_label": TEST_BUG_SOURCE_LABEL,
    "verify_bug_source_label": VERIFY_BUG_SOURCE_LABEL,
    "failure_budget": 3, "infrastructure_retry_budget": 3,
    "claim_grace_seconds": 120, "claim_absence_reads": 3,
    "uncertain_claim_budget": 3,
    "silent_run_seconds": 14400, "missing_report_grace_seconds": 60,
    "retry_cooldown_seconds": 2700, "rejection_cooldown_seconds": 60,
    "qa_deploy_wait_seconds": 5400, "qa_deploy_wait_budget": 3,
    "quota_reset_timezone": "Asia/Shanghai", "quota_reset_time": "00:05",
    "max_writes_per_pass": 20,
    "dev_parallel_max_writes_per_pass": 48,
    "qa_parallel_max_writes_per_pass": 42,
    "ci_repair": {"label": CI_REPAIR_LABEL, "event": "push", "status": "completed",
                  "conclusion": "failure", "origin": "mtw_ci_origin", "intake": "mtw_native_ci_intake"},
    "post_merge": {
        "fast_forward": {"status": "done", "stage": None, "evidence": "mtw_fast_forward"},
        "new_commit": {"status": "in_review", "stage": "mtw:verify:stage-2", "evidence": "mtw_merged"},
    },
    "transitions": {
        "qa:done": {"status": "done", "stage": None, "failure": False},
        "qa:intake": {"status": "in_review", "stage": INTAKE_STAGE, "failure": False, "evidence": "intake_requests"},
        "qa:awaiting_deploy": {"wait": "deploy", "failure": False},
        "issue:done": {"status": "done", "stage": None, "failure": False,
                       "requires": [INTAKE_STAGE], "evidence": "intake_receipt"},
        "dev:review": {"status": "in_review", "stage": "mtw:review:pending", "failure": False, "evidence": "candidate"},
        "dev:fail": {"status": "todo", "stage": None, "failure": True},
        "testcase:review": {"status": "in_review", "stage": "mtw:review:pending", "failure": False, "evidence": "candidate"},
        "testcase:intake": {"status": "in_review", "stage": INTAKE_STAGE, "failure": False, "evidence": "intake_requests"},
        "testcase:fail": {"status": "todo", "stage": None, "failure": True},
        "scan:verify": {"status": "in_review", "stage": "mtw:verify:stage-1", "failure": False, "evidence": "candidate"},
        "scan:fail": {"status": "todo", "stage": None, "failure": True},
        "review:approved": {"status": "in_review", "stage": "mtw:verify:stage-1", "failure": False, "evidence": "review"},
        "review:reject": {"status": "todo", "stage": None, "failure": True},
        "review:outdated": {"status": "todo", "stage": None, "failure": False},
        "verify:tested": {"status": "in_review", "stage": "mtw:verify:deliver", "failure": False,
                          "requires": ["mtw:verify:stage-1"], "evidence": "tested"},
        "verify:published": {"status": "in_review", "stage": "mtw:verify:ci", "failure": False,
                             "requires": ["mtw:verify:deliver"], "evidence": "published", "pr_states": ["OPEN", "MERGED"]},
        "verify:passed": {"status": "done", "stage": None, "failure": False,
                          "requires": ["mtw:verify:stage-2"], "evidence": "verified", "pr_states": ["MERGED"]},
        "verify:reject": {"status": "todo", "stage": None, "failure": True,
                          "requires": ["mtw:verify:stage-1", "mtw:verify:ci"]},
        "verify:regression": {"status": "todo", "stage": None, "failure": True,
                              "requires": ["mtw:verify:stage-2"], "add": "mtw:regression"},
        "verify:outdated": {"status": "todo", "stage": None, "failure": False,
                            "requires": ["mtw:verify:stage-1", "mtw:verify:deliver", "mtw:verify:ci"]},
        "verify:reverify": {"status": "in_review", "stage": "mtw:verify:stage-2", "failure": False,
                            "requires": ["mtw:verify:stage-2"]},
        "verify:awaiting_ci": {"wait": "ci", "failure": False,
                               "requires": ["mtw:verify:ci"], "evidence": "published", "pr_states": ["OPEN"]},
        "verify:awaiting_merge": {"wait": "merge", "failure": False,
                                  "requires": ["mtw:verify:ci"], "evidence": "published", "pr_states": ["OPEN", "MERGED"]},
    },
}


def run_retry_parent(run):
    """Return the retried task ID for a platform auto-retry run, or None."""
    if not isinstance(run, dict):
        return None
    attempt = run.get("attempt")
    if attempt is not None and (isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 2):
        return None
    attr = run.get("attribution")
    retry_of = attr.get("retry_of_task_id") if isinstance(attr, dict) else None
    parent = run.get("parent_task_id")
    if isinstance(retry_of, str) and retry_of:
        if parent is not None and parent != retry_of:
            return None
        return retry_of
    return None


def needs_claim_history(claim, active):
    """Fetch full run history only for unbound claims or platform auto-retries."""
    if not isinstance(claim, dict) or not claim.get("run_id"):
        return True
    return (isinstance(active, list) and len(active) == 1
            and isinstance(active[0], dict)
            and active[0].get("id") != claim["run_id"]
            and bool(run_retry_parent(active[0])))


def resolve_claim_run_chain(root_id, agent_id, history):
    """Follow a unique linear platform auto-retry chain starting from root_id."""
    if (not isinstance(root_id, str) or not root_id or not isinstance(agent_id, str) or not agent_id
            or not isinstance(history, list)
            or any(not isinstance(row, dict) or not row.get("id") for row in history)):
        return None, []
    by_id = {row["id"]: row for row in history}
    if len(by_id) != len(history):
        return None, []
    cur = by_id.get(root_id)
    if not cur or cur.get("agent_id") != agent_id:
        return None, []
    children = {}
    for row in history:
        parent = run_retry_parent(row)
        if parent:
            children.setdefault(parent, []).append(row)
    seen = {root_id}
    earlier = []
    while True:
        nxt = children.get(cur["id"], [])
        if not nxt:
            return cur, earlier
        if len(nxt) != 1 or cur.get("status") not in RUN_TERMINAL:
            return None, []
        child = nxt[0]
        cid = child.get("id")
        if not cid or cid in seen or child.get("agent_id") != agent_id:
            return None, []
        earlier.append(cur["id"])
        seen.add(cid)
        cur = child


def resolve_prepared_run_chain(prior_ids, agent_id, history):
    """Identify a single new run (or unique linear auto-retry chain) after prior_ids."""
    if (not isinstance(agent_id, str) or not agent_id or not isinstance(history, list)
            or any(not isinstance(row, dict) or not row.get("id") for row in history)):
        return None, []
    if len({row["id"] for row in history}) != len(history):
        return None, []
    new = [row for row in history if row["id"] not in prior_ids]
    if not new or any(row.get("agent_id") != agent_id
                      or (isinstance(row.get("attribution"), dict) and row["attribution"].get("rerun_of_task_id"))
                      for row in new):
        return None, []
    if len(new) == 1:
        if run_retry_parent(new[0]) is not None:
            return None, []
        return new[0], []
    new_ids = {row["id"] for row in new}
    roots = [row for row in new if run_retry_parent(row) not in new_ids]
    if len(roots) != 1 or run_retry_parent(roots[0]) is not None:
        return None, []
    tip, earlier = resolve_claim_run_chain(roots[0]["id"], agent_id, new)
    if not tip or len(earlier) + 1 != len(new):
        return None, []
    return tip, earlier


def active_claim_run(claim, active, history=None):
    """Allow a delayed Run or platform auto-retry only when views identify one unique Run."""
    if not isinstance(active, list) or len(active) != 1 or not isinstance(active[0], dict):
        return None
    run = active[0]
    rid = run.get("id")
    if (not isinstance(rid, str) or not rid or not claim.get("agent")
            or run.get("agent_id") != claim["agent"] or run.get("status") in RUN_TERMINAL):
        return None
    if claim.get("run_id"):
        if rid == claim["run_id"]:
            return rid
        parent = run_retry_parent(run)
        prior_ids = set(claim.get("prior_run_ids") or [])
        if not parent or rid in prior_ids:
            return None
        if history is None:
            return rid if parent == claim["run_id"] else None
        latest, _ = resolve_claim_run_chain(claim["run_id"], claim["agent"], history)
        if latest and latest["id"] == rid and latest.get("status") not in RUN_TERMINAL:
            return rid
        return None
    prior = claim.get("prior_run_ids")
    if (claim.get("state") != "prepared" or not isinstance(prior, list)
            or any(not isinstance(rid_before, str) or not rid_before for rid_before in prior)
            or rid in prior or not isinstance(history, list)
            or any(not isinstance(row, dict) or not row.get("id") for row in history)):
        return None
    tip, _ = resolve_prepared_run_chain(set(prior), claim["agent"], history)
    if tip and tip["id"] == rid and tip.get("status") not in RUN_TERMINAL:
        return rid
    return None


SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def valid_sha(value):
    return isinstance(value, str) and bool(SHA_RE.fullmatch(value)) and bool(value.strip("0"))


def parse_ticket(ticket):
    if not isinstance(ticket, str):
        return None
    parts = ticket.split(".")
    if len(parts) != 4:
        return None
    ts, nonce, role, agent_id = parts
    if not ts.isdigit() or not nonce or not role or not agent_id:
        return None
    return dict(since=int(ts), nonce=nonce, role=role, agent=agent_id, raw=ticket)


class Candidate(TypedDict):
    raw: str
    dev_ticket: str
    base: str
    head: str
    merge: str
    remote: str
    tree: str | None


def parse_candidate(raw: object, *, allow_legacy: bool = False) -> Candidate | None:
    """Parse mtw_candidate: DEV_TICKET:BASE:HEAD:MERGE:REMOTE:TREE."""
    if not isinstance(raw, str):
        return None
    parts = raw.split(":")
    # Only post-merge verification can use a candidate predating TREE.
    if len(parts) != 6 and not (allow_legacy and len(parts) == 5):
        return None
    dev_ticket, base, head, merge, remote = parts[:5]
    tree = parts[5] if len(parts) == 6 else None
    if not parse_ticket(dev_ticket) or not valid_sha(base) or not valid_sha(head):
        return None
    if tree is not None and not valid_sha(tree):
        return None
    if merge != "-" and not valid_sha(merge):
        return None
    if remote != "-" and not valid_sha(remote):
        return None
    return Candidate(
        raw=raw,
        dev_ticket=dev_ticket,
        base=base,
        head=head,
        merge=merge,
        remote=remote,
        tree=tree,
    )


def parse_tested(raw, *, allow_legacy=False, allow_skip_review=False):
    """Parse mtw_tested: V_TICKET:R_TICKET:C using the stage's candidate format."""
    if not isinstance(raw, str):
        return None
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return None
    v_ticket, r_ticket, cand_raw = parts
    review_ok = bool(parse_ticket(r_ticket)) or (allow_skip_review and r_ticket == "skip-review")
    if not parse_ticket(v_ticket) or not review_ok:
        return None
    cand = parse_candidate(cand_raw, allow_legacy=allow_legacy)
    if not cand:
        return None
    return dict(raw=raw, verify_ticket=v_ticket, review_ticket=r_ticket, review_chain=f"{r_ticket}:{cand_raw}", candidate=cand)


def parse_published(raw, *, allow_legacy=False, allow_skip_review=False):
    """Parse mtw_published: P:PR:COMMIT:V:R:C."""
    if not isinstance(raw, str):
        return None
    parts = raw.split(":", 3)
    if len(parts) != 4:
        return None
    p_ticket, pr_str, commit, tested_raw = parts
    if not parse_ticket(p_ticket) or not pr_str.isdigit() or int(pr_str) < 1 or not valid_sha(commit):
        return None
    tested = parse_tested(tested_raw, allow_legacy=allow_legacy, allow_skip_review=allow_skip_review)
    if not tested:
        return None
    return dict(
        raw=raw,
        deliver_ticket=p_ticket,
        pr=int(pr_str),
        commit=commit,
        tested_raw=tested_raw,
        tested=tested,
    )


def scope_digest(config):
    values = [config[k] for k in ("workspace", "project", "repository", "branch")]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:16]


def catalog_peer_branch(config):
    """Only the MTW self-hosting branches share read access to the split catalog."""
    if config["repository"] == "github.com/raptoravis/team-workflow":
        return {"main": "rsi", "rsi": "main"}.get(config["branch"])
    return None


def canonical_text(value):
    """Windows CLI stdin may store CRLF; that is not an ownership or content change."""
    return value.replace("\r\n", "\n") if isinstance(value, str) else value


def control_description(scope):
    return f"MTW_NATIVE_CONTROL {scope}\nMultica native dispatch state; not a business Bug. Managed by this installation."


def matches_control(item, control, project, scope):
    return (item.get("id") == control and item.get("project_id") == project
            and canonical_text(item.get("description")) == control_description(scope)
            and item.get("status") in CONTROL_ALLOWED_STATUSES and not item.get("assignee_id"))


def _label_names(issue):
    labels = issue.get("labels") or []
    metadata = issue.get("metadata") or {}
    if not isinstance(labels, list) or not isinstance(metadata, dict):
        return None, None
    if any(not isinstance(label, dict) or not isinstance(label.get("name"), str) for label in labels):
        return None, None
    return {label["name"] for label in labels}, metadata


def _source_valid(issue, source, agent_ids, scope, project, *, bug_only=False):
    names, metadata = _label_names(issue)
    if names is None:
        return False
    sources = {name for name in names if name.startswith("mtw:source:")}
    kinds = {name for name in names if name.startswith("mtw:type:")}
    return (sources == {source} and len(kinds) == 1 and kinds <= SOURCE_TYPES[source]
            and (not bug_only or kinds == {"mtw:type:bug"})
            and issue.get("project_id") == project
            and issue.get("creator_type") == "agent"
            and issue.get("creator_id") in agent_ids
            and metadata.get("mtw_native_scope") == scope)


def qa_bug_source_valid(issue, qa_ids, scope, project):
    return _source_valid(issue, QA_BUG_SOURCE_LABEL, qa_ids, scope, project, bug_only=True)


def branch_ci_grant(lines):
    markers = [line.removeprefix(BRANCH_CI_GRANT) for line in lines if line.startswith(BRANCH_CI_GRANT)]
    if not markers:
        return "deny"
    if len(markers) != 1 or markers[0] not in CI_DELIVERY:
        raise ValueError("Invalid Verify branch CI authorization")
    return markers[0]


def optimization_grant(lines):
    values = [line.removeprefix(OPTIMIZATION_GRANT) for line in lines if line.startswith(OPTIMIZATION_GRANT)]
    deny = dict(commit="deny", push="deny", merge="deny")
    if not values:
        return deny
    if len(values) != 1:
        raise ValueError("Conflicting optimization authorization")
    value = json.loads(values[0])
    if not isinstance(value, dict) or set(value) != set(deny) or any(v not in ("allow", "deny") for v in value.values()):
        raise ValueError("Invalid optimization authorization")
    return value


def qa_finding_source_valid(issue, qa_ids, scope, project):
    return _source_valid(issue, QA_BUG_SOURCE_LABEL, qa_ids, scope, project)


def issuebot_source_valid(issue, issue_ids, scope, project):
    return _source_valid(issue, ISSUE_BUG_SOURCE_LABEL, issue_ids, scope, project)


def testbot_source_valid(issue, test_ids, scope, project):
    return _source_valid(issue, TEST_BUG_SOURCE_LABEL, test_ids, scope, project)


def verifybot_source_valid(issue, verify_ids, scope, project):
    return _source_valid(issue, VERIFY_BUG_SOURCE_LABEL, verify_ids, scope, project)


def work_item_source_valid(issue, qa_ids, issue_ids, scope, project, test_ids=(), verify_ids=()):
    """Accept strictly paired QAbot, Issuebot, Testbot, or Verifybot origins for automated Dev->Review->Verify intake."""
    return (qa_finding_source_valid(issue, qa_ids, scope, project)
            or issuebot_source_valid(issue, issue_ids, scope, project)
            or testbot_source_valid(issue, test_ids, scope, project)
            or verifybot_source_valid(issue, verify_ids, scope, project))


def latest_branch_runs(config, tip, runs, *, complete):
    """Read-only specification for a fully paginated GitHub snapshot, before job triage."""
    if not complete or not isinstance(runs, list) or not isinstance(tip, str) or not re.fullmatch(r"[0-9a-f]{40}", tip):
        raise ValueError("Incomplete branch CI snapshot")
    repo = config["repository"].removeprefix("github.com/").lower()
    rule = POLICY["ci_repair"]
    latest = {}
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("Invalid branch CI run")
        if (run.get("event") != rule["event"] or run.get("head_branch") != config["branch"]
                or run.get("head_sha") != tip):
            continue
        for key in ("repository", "head_repository"):
            source = run.get(key)
            if not isinstance(source, dict) or not isinstance(source.get("full_name"), str):
                raise ValueError("Missing branch CI repository")
        if any(run[k]["full_name"].lower() != repo for k in ("repository", "head_repository")):
            continue
        if not all(type(run.get(k)) is int and run[k] > 0 for k in ("workflow_id","id","run_number","run_attempt")):
            raise ValueError("Invalid branch CI identity")
        key = run["workflow_id"]
        order = (run["run_number"], run["run_attempt"])
        prior = latest.get(key)
        if prior and prior[0] == order and prior[1] != run:
            raise ValueError("Conflicting branch CI attempt")
        if not prior or order > prior[0]:
            latest[key] = (order, run)
    return {workflow: run for workflow, (_, run) in latest.items()}


def branch_ci_failures(config, tip, runs, *, complete, known_heads=()):
    latest = latest_branch_runs(config, tip, runs, complete=complete)
    rule = POLICY["ci_repair"]
    if tip in known_heads or any(run.get("status") != rule["status"] for run in latest.values()):
        return []
    return [run for run in latest.values() if run.get("conclusion") == rule["conclusion"]]


def verify_merge_grant(lines):
    markers = [line for line in lines if line.startswith(VERIFY_MERGE)]
    if markers not in ([VERIFY_MERGE + "allow"], [VERIFY_MERGE + "deny"]):
        raise ValueError("Upgrade/authorize Verify merge policy before dispatch")
    return markers[0] == VERIFY_MERGE + "allow"


def ci_settings(mode, checks):
    """Validate the administrator's exact check names before embedding the policy."""
    if mode not in CI_MODES or not isinstance(checks, list):
        raise ValueError("Invalid --ci-mode or --ci-check list")
    if (mode == "configured") != bool(checks):
        raise ValueError("仅 configured 模式需要至少一个 --ci-check 检查名")
    if any(not isinstance(name, str) or not name or not name.isprintable() or name != name.strip()
           for name in checks) or len(set(checks)) != len(checks):
        raise ValueError("--ci-check 须为不重复的完整检查名，不能含控制字符或首尾空格")
    return dict(ci_mode=mode, ci_checks=sorted(checks))


def base_drift_action(ci_mode, *, same_base, base_is_ancestor, clean_merge=None,
                      mergeable=None, merge_state=None, is_ci_repair=False):
    """Spec for deciding whether a target-branch advance invalidates a candidate or PR.

    - Any non-ancestor base means history rewrite -> human.
    - strict mode requires target TIP == BASE -> outdated on advance.
    - configured / verify-only allow clean fast-forward advance (including ci-repair,
      whose origin validity is gated independently by native_admission) when no merge
      conflict or GitHub BEHIND/DIRTY block exists; post-merge stage-2 verifies MERGED and TIP.
    """
    if base_is_ancestor is not True:
        return "human"
    if same_base is True:
        # Equality proves ancestry, not that the actual remote PR can merge.
        if mergeable == "UNKNOWN" or merge_state == "UNKNOWN":
            return "wait"
        if mergeable == "CONFLICTING" or merge_state in ("DIRTY", "BEHIND"):
            return "outdated"
        if mergeable not in (None, "MERGEABLE"):
            return "human"
        return "ok"
    if ci_mode == "strict":
        return "outdated"
    if ci_mode not in ("configured", "verify-only"):
        return "human"
    if mergeable is not None or merge_state is not None:
        if mergeable == "CONFLICTING" or merge_state in ("DIRTY", "BEHIND"):
            return "outdated"
        if mergeable is None or mergeable == "UNKNOWN" or merge_state == "UNKNOWN":
            return "wait"
        if mergeable != "MERGEABLE":
            return "human"
        return "outdated" if clean_merge is False else "ok"
    if clean_merge is True:
        return "ok"
    if clean_merge is False:
        return "outdated"
    return "human"


def incomplete_check_registration(settings, rows, *, protected):
    """An empty or still growing check list can wait, but can never pass CI."""
    mode = settings["ci_mode"]
    if mode == "strict":
        return protected is True and rows == []
    if mode != "configured" or not isinstance(rows, list):
        return False
    if not all(isinstance(r, dict) and isinstance(r.get("name"), str) and r["name"].strip()
               and r.get("state") == "SUCCESS" for r in rows):
        return False
    names = {r["name"] for r in rows}
    return len(names) == len(rows) and bool(set(settings["ci_checks"]) - names)


def ci_decision(settings, rows, *, current, protected=False):
    """Spec for a complete, current PR check snapshot. Strict rows are required checks only."""
    mode = settings["ci_mode"]
    expected = ci_settings(mode, settings["ci_checks"])["ci_checks"]
    if current is not True:
        return "outdated"
    if mode == "verify-only":
        return "not_requested"
    if mode == "strict" and protected is not True:
        return "human"
    if rows is None:
        return "retry"
    if not isinstance(rows, list) or not rows or any(
            not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"]
            or not isinstance(row.get("state"), str) for row in rows):
        return "human"
    names = Counter(row["name"] for row in rows)
    if any(names[name] > 1 for name in expected):
        return "human"
    states = {row.get("state") for row in rows}
    if "FAILURE" in states:
        return "reject"
    if any(names[name] != 1 for name in expected):
        if states & {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}:
            return "awaiting_ci"
        return "human"
    # A replacement run can supersede a cancelled build. Keep polling the
    # exact head without spending a code attempt or authorizing a rerun.
    if states & {"CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}:
        return "awaiting_ci"
    if states & {"PENDING", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}:
        return "awaiting_ci"
    return "pass" if states == {"SUCCESS"} else "human"


def merge_slot_action(metadata, candidate, *, ready=False, terminal=False, settled=False):
    """Specification for Dispatch's single-writer CONTROL protocol, not a runtime scheduler.

    ready includes all CI, approval, policy and live version checks. settled means
    the exact merge is confirmed or the ticket was consumed without a request.
    """
    fields = {"scope", "issue", "pr", "commit", "base", "ticket", "verify"}
    if (not isinstance(metadata, dict) or not isinstance(candidate, dict) or set(candidate) != fields
            or type(candidate["pr"]) is not int or candidate["pr"] < 1
            or any(not isinstance(candidate[k], str) or not candidate[k].strip() for k in fields - {"pr"})
            or candidate["scope"] != metadata.get("mtw_native_scope")):
        return "hold"
    if MERGE_SLOT_KEY not in metadata:
        return "reserve" if ready is True and not terminal and not settled else "wait"
    raw = metadata[MERGE_SLOT_KEY]
    try:
        current = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return "hold"
    if current != candidate or type(current["pr"]) is not int:
        return "hold"
    if terminal is True and settled is True:
        return "release"
    return "resume" if ready is True and not terminal and not settled else "hold"


def qa_deploy_action(*, available, matched, deploy_state="unknown", wait_count=0, elapsed_seconds=0):
    """Spec for QA/Dispatch deploy-sync gating before or during a QA session."""
    if available is not True:
        return "human"
    if matched is True:
        return "ready"
    if (deploy_state in {"pending", "queued", "in_progress", "waiting", "requested", "rolling"}
            and type(wait_count) is int and 0 <= wait_count < POLICY["qa_deploy_wait_budget"]
            and isinstance(elapsed_seconds, (int, float)) and type(elapsed_seconds) is not bool
            and 0 <= elapsed_seconds < POLICY["qa_deploy_wait_seconds"]):
        return "awaiting_deploy"
    return "human"


def is_metadata_only_paths(paths):
    """Only catalog JSON and the test ledger are passive metadata. Unknown files need revalidation."""
    if not isinstance(paths, (list, tuple)) or not paths:
        return False
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            return False
        norm = raw.replace("\\", "/")
        if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":"):
            return False
        while norm.startswith("./"):
            norm = norm[2:]
        parts = [p for p in norm.split("/") if p]
        if (parts not in ([".mtw", "catalog.json"], [".mtw", "tests", "manifest.json"])
                and not (len(parts) >= 3 and parts[:2] == [".mtw", "features"]
                         and not {"..", "."}.intersection(parts) and parts[-1].endswith(".json"))):
            return False
    return True


SHARED_DRIFT_BASENAMES = frozenset({
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "requirements.txt",
    "tsconfig.json",
    "checks.json",
})
SHARED_DRIFT_PREFIXES = (".github/", "deploy/")


def is_disjoint_drift_paths(pr_paths, drift_paths):
    """Return True when drift_paths is completely disjoint from pr_paths and has no shared config/lockfile changes."""
    if not isinstance(pr_paths, (list, tuple, set)) or not pr_paths:
        return False
    if not isinstance(drift_paths, (list, tuple, set)) or not drift_paths:
        return False
    drift_list = list(drift_paths)
    if is_metadata_only_paths(drift_list):
        return True
    norm_pr = set()
    for raw in pr_paths:
        if not isinstance(raw, str) or not raw.strip():
            return False
        norm = raw.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        norm_pr.add(norm.casefold())
    for raw in drift_list:
        if not isinstance(raw, str) or not raw.strip():
            return False
        norm = raw.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        folded = norm.casefold()
        if (folded in norm_pr or (folded.startswith(".mtw/") and not is_metadata_only_paths([norm]))
                or norm.startswith("/") or ".." in norm.split("/")):
            return False
        base = folded.rsplit("/", 1)[-1]
        if base in SHARED_DRIFT_BASENAMES or base.startswith("next.config."):
            return False
        if any(folded.startswith(pref) for pref in SHARED_DRIFT_PREFIXES):
            return False
    return True


def post_merge_plan(*, pr_state, base, commit, head, merged, base_is_ancestor, in_target,
                    published_verified, ci_passed, commit_tree=None, merged_tree=None, file_overlap=None):
    """Overlap or unexpected merge contents need stage-2. Missing evidence stays pending."""
    if pr_state == "OPEN":
        return {"action": "wait"}
    shas = (base, commit, head, merged)
    if (pr_state != "MERGED" or any(value is not True for value in
                                    (base_is_ancestor, in_target, published_verified, ci_passed))
            or not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha)
                       and sha.strip("0") for sha in shas)
            or len({len(sha) for sha in shas}) != 1 or head != commit or base in (commit, merged)):
        return {"action": "human"}
    same_tree = False
    if commit_tree is not None or merged_tree is not None:
        trees = (commit_tree, merged_tree)
        if (not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}([0-9a-f]{24})?", sha)
                    and sha.strip("0") for sha in trees)
                or len({len(sha) for sha in (*shas, *trees)}) != 1):
            return {"action": "human"}
        same_tree = merged_tree == commit_tree
    if merged != commit and not same_tree:
        if commit_tree is None or type(file_overlap) is not bool:
            return {"action": "wait"}
        if file_overlap:
            return dict(POLICY["post_merge"]["new_commit"], action="new_commit")
    result = dict(POLICY["post_merge"]["fast_forward"], action="fast_forward")
    if merged != commit:
        result["same_tree" if same_tree else "disjoint_files"] = True
    return result


MERGE_TRANSITIONS = {
    "verify:merged": {"status": "done", "stage": None, "failure": False,
                      "requires": [PR_MERGE_STAGE], "evidence": "merged", "pr_states": ["MERGED"]},
    "verify:outdated": {"status": "todo", "stage": None, "failure": False,
                       "requires": [PR_MERGE_STAGE]},
    "verify:awaiting_ci": {"wait": "ci", "failure": False, "requires": [PR_MERGE_STAGE],
                          "evidence": "pr_request", "pr_states": ["OPEN"]},
    "verify:awaiting_merge": {"wait": "merge", "failure": False, "requires": [PR_MERGE_STAGE],
                             "evidence": "pr_request", "pr_states": ["OPEN", "MERGED"]},
    "verify:reject": {"status": "todo", "stage": None, "failure": True,
                     "requires": [PR_MERGE_STAGE]},
}


PR_REQUEST_RE = re.compile(
    r"^MTW_PR_REQUEST\s+(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<number>[1-9][0-9]*)\s+"
    r"(?P<base>\S+)\s+(?P<head>[0-9a-f]{40})\s+(?P<nonce>\S+)\s*$",
    re.MULTILINE,
)


def parse_pr_request(description):
    """Parse the unique machine-readable MTW_PR_REQUEST line, or return None."""
    if not isinstance(description, str):
        return None
    matches = list(PR_REQUEST_RE.finditer(description))
    return matches[0].groupdict() if len(matches) == 1 else None


def pr_merge_request_valid(issue, *, tech_lead_id, scope, project, repository, branch):
    """Specification for a human tech-lead merge-request ticket; not a scheduler."""
    names, metadata = _label_names(issue)
    if names is None or issue.get("project_id") != project:
        return False
    if names & (SOURCE_LABELS | {CONTROL_LABEL} | EXPLORE_LABELS):
        return False
    if (names & PR_TYPE_LABELS) != {PR_MERGE_LABEL}:
        return False
    if issue.get("creator_type") != "member" or issue.get("creator_id") != tech_lead_id:
        return False
    if metadata.get("mtw_native_scope") != scope:
        return False
    if issue.get("blocked_count") or "mtw:need-human" in names:
        return False
    request = parse_pr_request(issue.get("description") or "")
    if not request or not isinstance(repository, str):
        return False
    expected_repo = repository.removeprefix("github.com/").lower()
    return bool(request["repo"].lower() == expected_repo
                and request["base"] == branch
                and re.fullmatch(r"[0-9a-f]{40}", request["head"]) is not None
                and request["head"].strip("0"))


ATTEMPT_GRANT_KEY = "mtw_attempt_grant"
# attempt labels stop at mtw:attempt:3, so one administrator-granted extra failure is the ceiling.
ATTEMPT_GRANT_MAX = 1


def attempt_grant(meta):
    """Extra failure attempts an administrator granted to one issue; never negative or above the cap."""
    try:
        value = int((meta or {}).get(ATTEMPT_GRANT_KEY) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, min(ATTEMPT_GRANT_MAX, value))


def transition(role, result, attempts=0, *, stage=None, pr_state=None, grant=0):
    """Executable specification of the policy embedded in the coordinator instructions."""
    if result in {"human", "quota", "retry"}:
        return dict(action=result, attempts=attempts)
    table = MERGE_TRANSITIONS if stage == PR_MERGE_STAGE else POLICY["transitions"]
    rule = table.get(role + ":" + result)
    expected_role = POLICY["stage_roles"].get(stage) if stage is not None else role
    if (rule is None or expected_role != role or (stage is None and role in ("review", "verify", "issue"))
            or ("requires" in rule and stage not in rule["requires"])
            or (pr_state is not None and "pr_states" in rule and pr_state not in rule["pr_states"])):
        return dict(action="human", attempts=attempts)
    count = attempts + int(rule["failure"])
    if count >= POLICY["failure_budget"] + max(0, min(int(grant or 0), ATTEMPT_GRANT_MAX)):
        return dict(action="human", attempts=count)
    return dict(rule, action="wait" if "wait" in rule else "handoff", attempts=count)


_DURATION_DECIMAL_RE = re.compile(r"^(?P<value>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>d|days?|h|hrs?|hours?|m|mins?|minutes?)$", re.I)
_DURATION_TOKEN_RE = re.compile(r"(?P<value>[0-9]+)\s*(?P<unit>d|days?|h|hrs?|hours?|m|mins?|minutes?)", re.I)
_TIME_ONLY_RE = re.compile(r"^(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2}))?$")
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60}


def _unit_key(unit):
    low = unit.lower()
    if low.startswith("d"):
        return "d"
    if low.startswith("h"):
        return "h"
    if low.startswith("m"):
        return "m"
    raise ValueError(f"Unsupported duration unit: {unit}")


def parse_duration_seconds(spec):
    """Parse a positive working duration like '2h', '90m', '1.5h', or '2h30m' into integer seconds."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Duration must be a non-empty string such as 90m, 2h, or 2h30m")
    text = spec.strip()
    m = _DURATION_DECIMAL_RE.fullmatch(text)
    if m:
        seconds = int(round(float(m.group("value")) * _UNIT_SECONDS[_unit_key(m.group("unit"))]))
    else:
        pos = 0
        seen = set()
        seconds = 0
        for tok in _DURATION_TOKEN_RE.finditer(text):
            if text[pos:tok.start()].strip():
                raise ValueError(f"Invalid duration {spec!r}; use units such as 90m, 2h, 1.5h, or 2h30m")
            key = _unit_key(tok.group("unit"))
            if key in seen:
                raise ValueError(f"Duplicate duration unit in {spec!r}")
            seen.add(key)
            seconds += int(tok.group("value")) * _UNIT_SECONDS[key]
            pos = tok.end()
        if not seen or text[pos:].strip():
            raise ValueError(f"Invalid duration {spec!r}; use units such as 90m, 2h, 1.5h, or 2h30m")
    if seconds < WORK_WINDOW_MIN_SECONDS:
        raise ValueError(f"Duration must be at least {WORK_WINDOW_MIN_SECONDS // 60} minute(s)")
    if seconds > WORK_WINDOW_MAX_SECONDS:
        raise ValueError(f"Duration cannot exceed {WORK_WINDOW_MAX_SECONDS // 86400} days")
    return seconds


def parse_pause_at(spec, *, now=None, timezone_name=WORK_WINDOW_DEFAULT_TIMEZONE):
    """Parse an explicit pause timestamp (HH:MM, YYYY-MM-DD HH:MM, or ISO-8601) into UTC."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Pause time must be a non-empty timestamp such as '18:00' or '2026-12-19 18:00'")
    try:
        tz = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid timezone: {timezone_name!r}") from exc
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    text = spec.strip()
    rolled = False
    tm = _TIME_ONLY_RE.fullmatch(text)
    if tm:
        hour, minute, second = int(tm.group("hour")), int(tm.group("minute")), int(tm.group("second") or 0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            raise ValueError(f"Invalid time of day: {spec!r}")
        local_now = now_utc.astimezone(tz)
        cand0 = local_now.replace(hour=hour, minute=minute, second=second, microsecond=0, fold=0)
        cand1 = local_now.replace(hour=hour, minute=minute, second=second, microsecond=0, fold=1)
        if cand0.astimezone(timezone.utc) > now_utc:
            candidate = cand0
        elif cand1.astimezone(timezone.utc) > now_utc and cand1.astimezone(timezone.utc) != cand0.astimezone(timezone.utc):
            candidate = cand1
        else:
            candidate = (cand0 + timedelta(days=1)).replace(fold=0)
            rolled = True
        pause_utc = candidate.astimezone(timezone.utc)
        roundtrip = pause_utc.astimezone(tz)
        if (roundtrip.hour, roundtrip.minute, roundtrip.second) != (hour, minute, second):
            raise ValueError(f"Nonexistent wall-clock time during DST transition: {spec!r}")
    else:
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(
                f"Invalid pause time {spec!r}; use 'HH:MM', 'YYYY-MM-DD HH:MM', or ISO-8601 with offset"
            ) from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
            pause_utc = parsed.astimezone(timezone.utc).replace(microsecond=0)
            roundtrip = pause_utc.astimezone(tz)
            if (roundtrip.year, roundtrip.month, roundtrip.day, roundtrip.hour, roundtrip.minute, roundtrip.second) != (
                parsed.year, parsed.month, parsed.day, parsed.hour, parsed.minute, parsed.second
            ):
                raise ValueError(f"Nonexistent wall-clock time during DST transition: {spec!r}")
        else:
            pause_utc = parsed.astimezone(timezone.utc).replace(microsecond=0)
        if pause_utc <= now_utc:
            raise ValueError(f"Pause time must be in the future: {spec!r}")
    delta = int((pause_utc - now_utc).total_seconds())
    if delta < WORK_WINDOW_MIN_SECONDS:
        raise ValueError(f"Pause time must be at least {WORK_WINDOW_MIN_SECONDS // 60} minute(s) in the future")
    if delta > WORK_WINDOW_MAX_SECONDS:
        raise ValueError(f"Pause time cannot be more than {WORK_WINDOW_MAX_SECONDS // 86400} days in the future")
    return pause_utc, timezone_name, rolled


def format_utc(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_work_window(raw):
    """Validate and parse CONTROL mtw_native_work_window metadata. Returns None if unset."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError("Malformed mtw_native_work_window JSON") from exc
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        raise ValueError("Malformed mtw_native_work_window value")
    if not isinstance(data, dict):
        raise ValueError("Malformed mtw_native_work_window object")
    state = data.get("state")
    if state not in ("armed", "paused"):
        raise ValueError(f"Invalid work window state: {state!r}")
    tz_name = data.get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid work window timezone: {tz_name!r}") from exc
    pause_at_raw = data.get("pause_at")
    if data.get("mode") == "drain":
        issues = data.get("issue_ids")
        if (pause_at_raw is not None or not isinstance(issues, list)
                or any(not isinstance(i, str) or not i.strip() for i in issues)
                or len(set(issues)) != len(issues)):
            raise ValueError("Invalid drain snapshot")
    elif state == "armed" or pause_at_raw is not None:
        if not isinstance(pause_at_raw, str) or not pause_at_raw:
            raise ValueError("Missing or invalid work window pause_at")
        try:
            dt = datetime.fromisoformat(pause_at_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("Invalid work window pause_at timestamp") from exc
        if dt.tzinfo is None:
            raise ValueError("Work window pause_at must include timezone offset")
    ids = data.get("paused_autopilot_ids")
    if ids is not None:
        if not isinstance(ids, list) or any(not isinstance(x, str) or not x for x in ids):
            raise ValueError("Invalid work window paused_autopilot_ids")
    return dict(data, timezone=tz_name)


def work_window_summary(raw, now=None):
    """Return a JSON-safe summary of mtw_native_work_window, or None if absent."""
    if raw is None or raw == "":
        return None
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        data = parse_work_window(raw)
    except ValueError as exc:
        return dict(state="invalid", error=str(exc))
    tz = ZoneInfo(data["timezone"])
    out = dict(
        state=data["state"],
        timezone=data["timezone"],
        mode=data.get("mode"),
        pause_at=data.get("pause_at"),
        armed_at=data.get("armed_at"),
        paused_at=data.get("paused_at"),
        paused_by=data.get("paused_by"),
        paused_autopilot_ids=list(data.get("paused_autopilot_ids") or []),
    )
    if data.get("mode") == "drain":
        out["issue_count"] = len(data["issue_ids"])
        if data.get("intake_until"):
            out["intake_until"] = data["intake_until"]
    if data.get("origin"):
        out["origin"] = data["origin"]
    if data.get("window_mode"):
        out["window_mode"] = data["window_mode"]
    if data.get("started_at"):
        out["started_at"] = data["started_at"]
    if data.get("schedule_date"):
        out["schedule_date"] = data["schedule_date"]
    for key in ("schedule_start", "work_mode"):
        if key in data:
            out[key] = data[key]
    if data.get("duration_seconds") is not None:
        out["duration_seconds"] = data["duration_seconds"]
    if data.get("pause_at"):
        dt = datetime.fromisoformat(data["pause_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
        out["pause_at_local"] = dt.astimezone(tz).isoformat()
        if data["state"] == "armed":
            remaining = int((dt - now_utc).total_seconds())
            out["remaining_seconds"] = max(0, remaining)
            out["expired"] = now_utc >= dt
    return out


def encode_work_window(record):
    parsed = parse_work_window(record)
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def parse_explore_pause(raw):
    """Parse mtw_native_explore_paused record if valid, else return None."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            return None
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        return None
    if not isinstance(data, dict):
        return None
    ap_id = data.get("id")
    if not isinstance(ap_id, str) or not ap_id.strip():
        return None
    paused_at = data.get("paused_at")
    if paused_at is not None:
        if not isinstance(paused_at, str) or not paused_at:
            return None
        try:
            stamp = datetime.fromisoformat(paused_at.replace("Z", "+00:00"))
        except ValueError:
            return None
        if stamp.tzinfo is None:
            return None
    out = dict(id=ap_id)
    if paused_at is not None:
        out["paused_at"] = paused_at
    if isinstance(data.get("reason"), str) and data["reason"]:
        out["reason"] = data["reason"]
    return out


def encode_explore_pause(ap_id, *, paused_at=None, reason="existing-only"):
    if not isinstance(ap_id, str) or not ap_id.strip():
        raise ValueError("Explore pause requires a valid autopilot ID")
    record = dict(id=ap_id)
    if paused_at is not None:
        record["paused_at"] = paused_at if isinstance(paused_at, str) else format_utc(paused_at)
    if reason:
        record["reason"] = reason
    parsed = parse_explore_pause(record)
    if parsed is None:
        raise ValueError("Invalid explore pause record")
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def parse_explore_resumed_at(raw):
    """Parse mtw_native_qa_resumed_at record if valid, else return None."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            return None
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        return None
    if not isinstance(data, dict):
        return None
    ap_id = data.get("id")
    at_raw = data.get("at")
    if not isinstance(ap_id, str) or not ap_id.strip() or not isinstance(at_raw, str) or not at_raw:
        return None
    try:
        stamp = datetime.fromisoformat(at_raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return dict(id=ap_id, at=at_raw, dt=stamp.astimezone(timezone.utc))


def encode_explore_resumed_at(ap_id, at):
    if not isinstance(ap_id, str) or not ap_id.strip():
        raise ValueError("Explore resume timestamp requires a valid autopilot ID")
    at_raw = at if isinstance(at, str) else format_utc(at)
    parsed = parse_explore_resumed_at(dict(id=ap_id, at=at_raw))
    if parsed is None:
        raise ValueError("Invalid explore resume timestamp")
    return json.dumps({"id": parsed["id"], "at": parsed["at"]}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


_HHMM_RE = re.compile(r"^(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})$")
_RANGE_SEP_RE = re.compile(r"\s*(?:-|–|~|to)\s*", re.I)
_DAY_ALIASES = {
    "weekdays": list(WORK_SCHEDULE_DEFAULT_DAYS),
    "weekday": list(WORK_SCHEDULE_DEFAULT_DAYS),
    "workdays": list(WORK_SCHEDULE_DEFAULT_DAYS),
    "daily": list(WEEKDAY_NAMES),
    "everyday": list(WEEKDAY_NAMES),
    "all": list(WEEKDAY_NAMES),
    "weekend": ["sat", "sun"],
    "weekends": ["sat", "sun"],
}


def _parse_hhmm(spec, *, label="time", allow_24=False):
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError(f"Invalid {label}: {spec!r}; use HH:MM")
    m = _HHMM_RE.fullmatch(spec.strip())
    if not m:
        raise ValueError(f"Invalid {label}: {spec!r}; use HH:MM")
    hour, minute = int(m.group("hour")), int(m.group("minute"))
    if allow_24 and hour == 24 and minute == 0:
        return 24, 0, "24:00"
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid {label}: {spec!r}; hour must be 00-23 and minute 00-59")
    return hour, minute, f"{hour:02d}:{minute:02d}"


def parse_work_days(spec):
    """Parse weekday selection like 'mon-fri', 'weekdays', 'daily', or 'mon,wed,fri'."""
    if isinstance(spec, (list, tuple)):
        if not spec or any(not isinstance(d, str) or d.lower() not in WEEKDAY_NAMES for d in spec):
            raise ValueError(f"Invalid work days: {spec!r}")
        chosen = {d.lower() for d in spec}
        if len(chosen) != len(spec):
            raise ValueError(f"Duplicate work days: {spec!r}")
        return [d for d in WEEKDAY_NAMES if d in chosen]
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Work days must be non-empty (e.g. mon-fri, weekdays, daily, or mon,tue,wed,thu,fri)")
    low = spec.strip().lower()
    if low in _DAY_ALIASES:
        return list(_DAY_ALIASES[low])
    chosen = set()
    for part in low.split(","):
        token = part.strip()
        if not token:
            raise ValueError(f"Invalid work days: {spec!r}")
        if token in _DAY_ALIASES:
            chosen.update(_DAY_ALIASES[token])
            continue
        if "-" in token:
            pieces = [p.strip() for p in token.split("-")]
            if len(pieces) != 2 or any(p not in WEEKDAY_NAMES for p in pieces):
                raise ValueError(f"Invalid work day range: {token!r}")
            start_idx, end_idx = WEEKDAY_NAMES.index(pieces[0]), WEEKDAY_NAMES.index(pieces[1])
            if start_idx > end_idx:
                raise ValueError(f"Invalid work day range: {token!r}")
            chosen.update(WEEKDAY_NAMES[start_idx : end_idx + 1])
        elif token in WEEKDAY_NAMES:
            chosen.add(token)
        else:
            raise ValueError(f"Invalid work day: {token!r}")
    if not chosen:
        raise ValueError(f"Invalid work days: {spec!r}")
    return [d for d in WEEKDAY_NAMES if d in chosen]


def parse_work_window_range(spec):
    """Parse a daily working hours range like '09:00-17:00' into normalized ('09:00', '17:00')."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Work window range must be like '09:00-17:00'")
    parts = _RANGE_SEP_RE.split(spec.strip())
    if len(parts) != 2:
        raise ValueError(f"Invalid work window range {spec!r}; use 'HH:MM-HH:MM' such as '09:00-17:00'")
    sh, sm, start_norm = _parse_hhmm(parts[0], label="start time")
    eh, em, end_norm = _parse_hhmm(parts[1], label="end time", allow_24=True)
    if (sh, sm) >= (eh, em):
        raise ValueError(f"Work window start must be earlier than end: {spec!r}")
    return start_norm, end_norm


def default_work_schedule(timezone_name=WORK_WINDOW_DEFAULT_TIMEZONE, *, days=None):
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid work schedule timezone: {timezone_name!r}") from exc
    explore_days = parse_work_days(days) if days is not None else list(WORK_SCHEDULE_DEFAULT_DAYS)
    other_days = [day for day in WEEKDAY_NAMES if day not in explore_days]
    windows = [
        dict(days=explore_days, start="00:00", end=WORK_SCHEDULE_DEFAULT_START, mode="existing-only"),
        dict(days=explore_days, start=WORK_SCHEDULE_DEFAULT_START, end=WORK_SCHEDULE_DEFAULT_END, mode="explore"),
        dict(days=explore_days, start=WORK_SCHEDULE_DEFAULT_END, end="24:00", mode="existing-only"),
    ]
    if other_days:
        windows.append(dict(days=other_days, start="00:00", end="24:00", mode="existing-only"))
    return parse_work_schedule(dict(version=2, enabled=True, windows=windows, timezone=timezone_name))


def build_work_schedule(spec=None, *, days=None, timezone_name=None, previous=None):
    """Build a normalized recurring work schedule from CLI options and optional prior state."""
    prior = parse_work_schedule(previous) if previous else None
    tz_name = timezone_name or (prior["timezone"] if prior else WORK_WINDOW_DEFAULT_TIMEZONE)
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid work schedule timezone: {tz_name!r}") from exc
    if isinstance(spec, (list, tuple)):
        if not spec:
            raise ValueError("至少指定一个工作时间窗口")
        if len(spec) == 1:
            spec = spec[0]
        else:
            return _build_schedule_windows(spec, days, tz_name, prior)
    if isinstance(spec, str) and ("@" in spec or "=" in spec):
        return _build_schedule_windows([spec], days, tz_name, prior)
    if spec is None and prior and prior.get("version") == 2:
        windows = [dict(w, days=parse_work_days(days)) if days is not None else dict(w)
                   for w in prior["windows"]]
        return parse_work_schedule(dict(prior, windows=windows, timezone=tz_name))
    low = spec.strip().lower() if isinstance(spec, str) else None
    if low in ("off", "none", "disable", "disabled"):
        if days is not None:
            raise ValueError("--days cannot be combined with disabling the work schedule")
        return dict(version=1, enabled=False, timezone=tz_name)
    if low == "default":
        return default_work_schedule(tz_name, days=days)
    if spec is not None:
        start, end = parse_work_window_range(spec)
        if days is not None:
            resolved_days = parse_work_days(days)
        elif prior and prior.get("enabled") and prior.get("version") == 1:
            resolved_days = list(prior["days"])
        else:
            resolved_days = list(WORK_SCHEDULE_DEFAULT_DAYS)
        # New single-window schedules carry their mode explicitly. Legacy v1
        # schedules remain readable and keep their original fallback behavior.
        return parse_work_schedule(dict(
            version=2, enabled=True, timezone=tz_name,
            windows=[dict(start=start, end=end, days=resolved_days, mode="explore")],
        ))
    if prior and not prior.get("enabled") and days is None:
        return dict(version=1, enabled=False, timezone=tz_name)
    if not prior or not prior.get("enabled"):
        return default_work_schedule(tz_name, days=days)
    base = prior
    resolved_days = parse_work_days(days) if days is not None else list(base["days"])
    return dict(
        version=1,
        enabled=True,
        start=base["start"],
        end=base["end"],
        days=resolved_days,
        timezone=tz_name,
    )


def _build_schedule_windows(specs, days, timezone_name, prior):
    default_days = (parse_work_days(days) if days is not None else
                    list(prior["days"]) if prior and prior.get("enabled") and prior.get("version") == 1 else
                    list(WORK_SCHEDULE_DEFAULT_DAYS))
    windows = []
    for spec in specs:
        if not isinstance(spec, str):
            raise ValueError("工作窗口须使用 [DAYS@]HH:MM-HH:MM[=MODE]")
        left, sep, mode = spec.strip().partition("=")
        entry = {}
        if sep:
            if mode not in WORK_MODES:
                raise ValueError("工作窗口模式须为 explore 或 existing-only")
            entry["mode"] = mode
        else:
            entry["mode"] = "explore"
        day_spec, at, hours = left.partition("@")
        entry["days"] = parse_work_days(day_spec) if at else default_days
        entry["start"], entry["end"] = parse_work_window_range(hours if at else left)
        windows.append(entry)
    return parse_work_schedule(dict(version=2, enabled=True, timezone=timezone_name, windows=windows))


def parse_work_schedule(raw):
    """Validate and parse CONTROL mtw_native_work_schedule metadata. Returns None if unset."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise ValueError("Malformed mtw_native_work_schedule JSON") from exc
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        raise ValueError("Malformed mtw_native_work_schedule value")
    if not isinstance(data, dict):
        raise ValueError("Malformed mtw_native_work_schedule object")
    version = data.get("version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError(f"Unsupported work schedule version: {data.get('version')!r}")
    enabled = data.get("enabled")
    if type(enabled) is not bool:
        raise ValueError("Work schedule enabled must be boolean")
    tz_name = data.get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid work schedule timezone: {tz_name!r}") from exc
    if not enabled:
        return dict(version=1, enabled=False, timezone=tz_name)
    if version == 2:
        raw_windows = data.get("windows")
        if not isinstance(raw_windows, list) or not 1 <= len(raw_windows) <= 32:
            raise ValueError("多窗口排班须包含 1 到 32 个工作窗口")
        windows, intervals = [], {day: [] for day in WEEKDAY_NAMES}
        for raw_window in raw_windows:
            if not isinstance(raw_window, dict):
                raise ValueError("工作窗口格式无效")
            start, end = parse_work_window_range(f"{raw_window.get('start')}-{raw_window.get('end')}")
            window = dict(start=start, end=end, days=parse_work_days(raw_window.get("days")))
            if "mode" in raw_window:
                if raw_window["mode"] not in WORK_MODES:
                    raise ValueError("工作窗口模式须为 explore 或 existing-only")
                window["mode"] = raw_window["mode"]
            for day in window["days"]:
                if any(start < stop and begin < end for begin, stop in intervals[day]):
                    raise ValueError(f"工作时间窗口重叠：{day} {start}-{end}")
                intervals[day].append((start, end))
            windows.append(window)
        windows.sort(key=lambda w: (w["start"], w["end"], w["days"], w.get("mode", "")))
        return dict(version=2, enabled=True, windows=windows, timezone=tz_name)
    sh, sm, start_norm = _parse_hhmm(data.get("start"), label="work schedule start")
    eh, em, end_norm = _parse_hhmm(data.get("end"), label="work schedule end", allow_24=True)
    if (sh, sm) >= (eh, em):
        raise ValueError("Work schedule start must be earlier than end")
    days = parse_work_days(data.get("days"))
    return dict(version=1, enabled=True, start=start_norm, end=end_norm, days=days, timezone=tz_name)


def encode_work_schedule(record):
    parsed = parse_work_schedule(record)
    if parsed is None:
        raise ValueError("Work schedule cannot be empty")
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def work_schedule_state(schedule, now=None):
    """Evaluate a validated recurring work schedule at `now`."""
    parsed = parse_work_schedule(schedule)
    if not parsed or not parsed["enabled"]:
        return dict(
            enabled=False,
            in_window=True,
            period_date=None,
            period_start=None,
            period_end=None,
            last_end=None,
            next_open_at=None,
        )
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    tz = ZoneInfo(parsed["timezone"])
    local_now = now_utc.astimezone(tz)
    if parsed.get("version") == 2:
        periods = []
        for offset in range(-7, 8):
            day = local_now.date() + timedelta(days=offset)
            for window in parsed["windows"]:
                if WEEKDAY_NAMES[day.weekday()] not in window["days"]:
                    continue
                start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
                sh, sm, _ = _parse_hhmm(window["start"], label="start")
                eh, em, _ = _parse_hhmm(window["end"], label="end", allow_24=True)
                begin = (start + timedelta(hours=sh, minutes=sm)).astimezone(timezone.utc)
                end = (start + timedelta(hours=eh, minutes=em)).astimezone(timezone.utc)
                periods.append((begin, end, window, day.isoformat()))
        active = next((p for p in periods if p[0] <= now_utc < p[1]), None)
        return dict(enabled=True, in_window=active is not None,
                    period_date=active[3] if active else None,
                    period_start=active[0] if active else None,
                    period_end=active[1] if active else None,
                    work_mode=active[2].get("mode") if active else None,
                    active_window=dict(active[2]) if active else None,
                    last_end=max((p[1] for p in periods if p[1] <= now_utc), default=None),
                    next_open_at=min((p[0] for p in periods if p[0] > now_utc), default=None))
    sh, sm, _ = _parse_hhmm(parsed["start"], label="work schedule start")
    eh, em, _ = _parse_hhmm(parsed["end"], label="work schedule end", allow_24=True)
    allowed = {WEEKDAY_NAMES.index(d) for d in parsed["days"]}
    today = local_now.date()

    def local_dt(day, hour, minute):
        if hour == 24:
            day = day + timedelta(days=1)
            hour = 0
        return datetime(day.year, day.month, day.day, hour, minute, 0, tzinfo=tz)

    today_start = local_dt(today, sh, sm)
    today_end = local_dt(today, eh, em)
    in_window = today.weekday() in allowed and today_start <= local_now < today_end

    next_open = None
    for offset in range(8):
        day = today + timedelta(days=offset)
        if day.weekday() in allowed:
            candidate = local_dt(day, sh, sm)
            if candidate > local_now:
                next_open = candidate.astimezone(timezone.utc)
                break

    last_end = None
    for offset in range(8):
        day = today - timedelta(days=offset)
        if day.weekday() in allowed:
            candidate = local_dt(day, eh, em)
            if candidate <= local_now:
                last_end = candidate.astimezone(timezone.utc)
                break

    return dict(
        enabled=True,
        in_window=in_window,
        period_date=today.isoformat() if in_window else None,
        period_start=today_start.astimezone(timezone.utc) if in_window else None,
        period_end=today_end.astimezone(timezone.utc) if in_window else None,
        last_end=last_end,
        next_open_at=next_open,
    )


def schedule_window_record(schedule, now=None):
    """Build today's armed mtw_native_work_window record for an active schedule period."""
    parsed = parse_work_schedule(schedule)
    if not parsed or not parsed["enabled"]:
        raise ValueError("Recurring work schedule is not enabled")
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    st = work_schedule_state(parsed, now=now_utc)
    if not st["in_window"]:
        raise ValueError("Current time is outside the recurring work schedule")
    record = dict(
        version=1,
        state="armed",
        mode="schedule",
        origin="schedule",
        schedule_date=st["period_date"],
        pause_at=format_utc(st["period_end"]),
        timezone=parsed["timezone"],
        armed_at=format_utc(now_utc),
    )
    if parsed.get("version") == 2:
        record["schedule_start"] = format_utc(st["period_start"])
        if st["work_mode"] is not None:
            record["work_mode"] = st["work_mode"]
    return record


def effective_work_mode(metadata, now=None):
    """Explicit slot policies override the default mode; temporary windows use the default."""
    default = parse_work_mode(metadata.get(WORK_MODE_KEY))
    window = parse_work_window(metadata.get(WORK_WINDOW_KEY))
    if window and window.get("mode") != "schedule" and not (
            window.get("mode") == "drain" and window.get("origin") == "schedule"):
        return default
    schedule = parse_work_schedule(metadata.get(WORK_SCHEDULE_KEY))
    if schedule and schedule.get("version") == 2:
        return work_schedule_state(schedule, now).get("work_mode") or default
    return default


def work_schedule_summary(raw, now=None):
    """Return a JSON-safe summary of mtw_native_work_schedule, or None if absent."""
    if raw is None or raw == "":
        return None
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    try:
        parsed = parse_work_schedule(raw)
    except ValueError as exc:
        return dict(state="invalid", error=str(exc))
    if not parsed["enabled"]:
        return dict(enabled=False, timezone=parsed["timezone"], in_window=True)
    tz = ZoneInfo(parsed["timezone"])
    st = work_schedule_state(parsed, now=now_utc)
    out = dict(
        enabled=True,
        timezone=parsed["timezone"],
        in_window=st["in_window"],
        period_date=st["period_date"],
    )
    if parsed.get("version") == 2:
        out.update(version=2, windows=parsed["windows"], active_window=st["active_window"], work_mode=st["work_mode"])
    else:
        out.update(start=parsed["start"], end=parsed["end"], days=list(parsed["days"]))
    if st["period_end"] is not None:
        out["current_close_at"] = format_utc(st["period_end"])
        out["current_close_at_local"] = st["period_end"].astimezone(tz).isoformat()
    if st["next_open_at"] is not None:
        out["next_open_at"] = format_utc(st["next_open_at"])
        out["next_open_at_local"] = st["next_open_at"].astimezone(tz).isoformat()
    return out
