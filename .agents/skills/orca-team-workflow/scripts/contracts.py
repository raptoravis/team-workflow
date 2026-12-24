"""Core protocol constants, state machine transitions, labels, and work-window parsing for Orca Team Workflow."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, time as dt_time, timedelta, timezone
from typing import Any, NamedTuple
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WORKFLOW_VERSION = 1
PREFIX = "otw:"

# --- Labels ---
TYPE_BUG = "otw:type:bug"
TYPE_FEATURE = "otw:type:feature"
TYPE_OPTIMIZATION = "otw:type:optimization"
TYPE_TESTCASE = "otw:type:testcase"
TYPE_CATALOG = "otw:type:catalog"
TYPE_QA_SESSION = "otw:type:qa-session"
TYPE_CI_REPAIR = "otw:type:ci-repair"
TYPE_PR_MERGE = "otw:type:pr"

SOURCE_ISSUEBOT = "otw:source:issuebot"
SOURCE_QABOT = "otw:source:qabot"
SOURCE_TESTBOT = "otw:source:testbot"
SOURCE_VERIFYBOT = "otw:source:verifybot"
SOURCE_CI = "otw:source:ci"

STAGE_TODO = "otw:stage:todo"
STAGE_IN_PROGRESS = "otw:stage:in-progress"
STAGE_INTAKE = "otw:stage:intake"
STAGE_REVIEW = "otw:stage:review"
STAGE_VERIFY_1 = "otw:stage:verify-1"
STAGE_DELIVER = "otw:stage:deliver"
STAGE_CI = "otw:stage:ci"
STAGE_VERIFY_2 = "otw:stage:verify-2"

LABEL_NEED_HUMAN = "otw:need-human"
LABEL_REGRESSION = "otw:regression"
LABEL_QUOTA_RETRY = "otw:quota-retry"
ATTEMPT_LABELS = tuple(f"otw:attempt:{n}" for n in range(4))

STAGE_LABELS = (
    STAGE_TODO,
    STAGE_IN_PROGRESS,
    STAGE_INTAKE,
    STAGE_REVIEW,
    STAGE_VERIFY_1,
    STAGE_DELIVER,
    STAGE_CI,
    STAGE_VERIFY_2,
)

TYPE_LABELS = (
    TYPE_BUG,
    TYPE_FEATURE,
    TYPE_OPTIMIZATION,
    TYPE_TESTCASE,
    TYPE_CATALOG,
    TYPE_QA_SESSION,
    TYPE_CI_REPAIR,
    TYPE_PR_MERGE,
)

SOURCE_LABELS = (
    SOURCE_ISSUEBOT,
    SOURCE_QABOT,
    SOURCE_TESTBOT,
    SOURCE_VERIFYBOT,
    SOURCE_CI,
)

MANAGED_LABELS: dict[str, tuple[str, str]] = {
    TYPE_BUG: ("d73a4a", "Orca Team Workflow: defect / bug"),
    TYPE_FEATURE: ("0075ca", "Orca Team Workflow: feature request"),
    TYPE_OPTIMIZATION: ("a2eeef", "Orca Team Workflow: performance, memory, or code-quality optimization"),
    TYPE_TESTCASE: ("bfdadc", "Orca Team Workflow: automated testcase supplement"),
    TYPE_CATALOG: ("c5def5", "Orca Team Workflow: feature catalog update"),
    TYPE_QA_SESSION: ("7057ff", "Orca Team Workflow: QA exploration session"),
    TYPE_CI_REPAIR: ("e99695", "Orca Team Workflow: target branch CI failure repair"),
    TYPE_PR_MERGE: ("0e8a16", "Orca Team Workflow: delegated PR CI watch and merge"),
    SOURCE_ISSUEBOT: ("c5def5", "Created by OTW Issue intake"),
    SOURCE_QABOT: ("d4c5f9", "Created by OTW QA worker"),
    SOURCE_TESTBOT: ("bfdadc", "Created by OTW Test worker"),
    SOURCE_VERIFYBOT: ("f9d0c4", "Created by OTW Verify worker"),
    SOURCE_CI: ("fbca04", "Created by OTW branch CI patrol"),
    STAGE_TODO: ("ededed", "OTW stage: queued for Dev or QA"),
    STAGE_IN_PROGRESS: ("0e8a16", "OTW stage: active worker running"),
    STAGE_INTAKE: ("d4c5f9", "OTW stage: pending unified Issuebot intake"),
    STAGE_REVIEW: ("1d76db", "OTW stage: pending independent Review"),
    STAGE_VERIFY_1: ("5319e7", "OTW stage: pending Verify stage-1 checks"),
    STAGE_DELIVER: ("006b75", "OTW stage: pending commit, push and PR"),
    STAGE_CI: ("fbca04", "OTW stage: waiting for PR CI and authorized merge"),
    STAGE_VERIFY_2: ("c2e0c6", "OTW stage: post-merge target verification"),
    LABEL_NEED_HUMAN: ("b60205", "OTW: requires human intervention"),
    LABEL_REGRESSION: ("d93f0b", "OTW: post-merge regression detected"),
    LABEL_QUOTA_RETRY: ("fef2c0", "OTW: waiting for provider quota reset"),
    "otw:attempt:0": ("ededed", "OTW retry counter 0"),
    "otw:attempt:1": ("fef2c0", "OTW retry counter 1"),
    "otw:attempt:2": ("f9d0c4", "OTW retry counter 2"),
    "otw:attempt:3": ("e99695", "OTW retry counter 3 (budget limit)"),
}

# `refactor` -> `opt` and `test` -> `testcase` are normalized aliases.
ISSUE_TITLE_PREFIX_RE = re.compile(r"^otw:\[(bug|feature|opt|refactor|testcase|test|catalog|qa|ci|pr)\]\s+.+$")
DEPRECATED_KIND_ALIASES = {"refactor": "opt", "test": "testcase"}
KIND_TO_TYPE_LABEL = {
    "bug": TYPE_BUG,
    "feature": TYPE_FEATURE,
    "opt": TYPE_OPTIMIZATION,
    "refactor": TYPE_OPTIMIZATION,
    "testcase": TYPE_TESTCASE,
    "test": TYPE_TESTCASE,
    "catalog": TYPE_CATALOG,
    "qa": TYPE_QA_SESSION,
    "ci": TYPE_CI_REPAIR,
    "pr": TYPE_PR_MERGE,
}

HUMAN_ACTION_CODES = ("access", "decision", "workspace", "environment")
QA_ACTION_CODES = ("model", "art", "identity", "billing", "decision", "access", "scope")
QA_WAIT_OUTCOMES = ("wait_account", "wait_fixture", "wait_guard", "wait_benefit")

# --- Roles & Lanes ---
WORKER_ROLES = ("dev", "review", "verify", "qa", "scan", "test")
PARALLEL_ROLES = ("dev", "review", "verify", "qa")
ALL_ROLES = ("dispatch", "issue", "general", *WORKER_ROLES)

STAGE_TO_ROLE = {
    STAGE_TODO: "dev",
    STAGE_INTAKE: "issue",
    STAGE_REVIEW: "review",
    STAGE_VERIFY_1: "verify",
    STAGE_DELIVER: "verify",
    STAGE_CI: "verify",
    STAGE_VERIFY_2: "verify",
}

AUTOMATION_LANES = (
    "dispatch",
    "qa",
    "scan",
    "test",
    "watchdog",
    "general_patrol",
    "general_daily",
    "general_weekly",
    "general_quality",
)

PROJECT_REPORT_LANES = frozenset({"general_daily", "general_weekly"})
PAUSE_EXEMPT_LANES = frozenset({"general_daily", "general_weekly", "watchdog"})

# --- Policies ---
CI_MODES = ("configured", "strict", "verify-only")
CI_DELIVERY_POLICIES = ("deny", "manual", "auto")
MERGE_POLICIES = ("auto", "manual")
SCAN_PUBLISH_MODES = ("split", "allow", "deny")
TEST_PUBLISH_MODES = ("allow", "deny", "skip")

DEFAULT_CONCURRENCY = 3
MAX_CONCURRENCY = 20
FAILURE_BUDGET = 3
RETRY_COOLDOWN_SECONDS = 2700
REJECTION_COOLDOWN_SECONDS = 15
CI_POLL_COOLDOWN_SECONDS = 45
CI_PATROL_MIN_INTERVAL_SECONDS = 180
INTAKE_PROBE_MIN_INTERVAL_SECONDS = 1800
DEPLOY_WAIT_COOLDOWN_SECONDS = 300
STALE_WORKER_SECONDS = 2700
QA_DEPLOY_WAIT_SECONDS = 5400
QA_DEPLOY_WAIT_BUDGET = 3
INFRA_RETRY_COOLDOWN_SECONDS = 30
# A freshly created probe/QA carrier may carry `otw:stage:intake` before its `intake_requests` land in state.json.
INTAKE_CARRIER_GRACE_SECONDS = 180
INFRA_RETRY_BUDGET = 2
QUOTA_RETRY_COOLDOWN_SECONDS = 900
QUOTA_RETRY_BUDGET = 4
MERGE_SLOT_STALE_SECONDS = 120

# --- Work Window Defaults ---
WORK_WINDOW_DEFAULT_TIMEZONE = "Asia/Shanghai"
WORK_SCHEDULE_DEFAULT_START = "09:00"
WORK_SCHEDULE_DEFAULT_END = "17:00"
WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WORK_SCHEDULE_DEFAULT_DAYS = ("mon", "tue", "wed", "thu", "fri")
WORK_WINDOW_MIN_SECONDS = 60
WORK_WINDOW_MAX_SECONDS = 30 * 86400

# --- Catalog & Metadata Paths ---
OTW_METADATA_PREFIX = ".otw/"
CATALOG_INDEX_PATH = ".otw/features/index.json"
CATALOG_PARTS_ROOT = ".otw/features"
TEST_MANIFEST_PATH = ".otw/tests/manifest.json"
CATALOG_FORMAT_V1 = "otw-features-v1"
CATALOG_FORMAT_V2 = "otw-features-v2"
CATALOG_PART_FORMAT = "otw-features-part-v1"
TEST_MANIFEST_FORMAT = "otw-tests-manifest-v1"

# --- QA Exploration Budgets ---
class ExplorationBudget(NamedTuple):
    title: str
    minutes: int
    calls: int
    screenshots: int
    stop_minutes: int
    stop_calls: int


QA_BUDGETS = {
    "standard": ExplorationBudget("常规探索", 60, 80, 8, 55, 68),
    "story": ExplorationBudget("长路径/剧本测试", 120, 160, 10, 110, 140),
    "refactor": ExplorationBudget("代码质量与重构只读审计", 60, 80, 4, 55, 68),
}

# --- State Machine Transitions ---
TRANSITIONS: dict[str, dict[str, Any]] = {
    "qa:done": {"close": True, "stage": None, "failure": False},
    "qa:intake": {"stage": STAGE_INTAKE, "failure": False, "evidence": "intake_requests"},
    "qa:awaiting_deploy": {"wait": "deploy", "failure": False},
    "qa:wait_account": {"wait": "wait_account", "failure": False},
    "qa:wait_fixture": {"wait": "wait_fixture", "failure": False},
    "qa:wait_guard": {"wait": "wait_guard", "failure": False},
    "qa:wait_benefit": {"wait": "wait_benefit", "failure": False},
    "qa:human": {"human": True, "failure": False},
    "issue:done": {"close": True, "stage": None, "failure": False, "requires": (STAGE_INTAKE,), "evidence": "intake_receipt"},
    "issue:human": {"human": True, "failure": False},
    "dev:review": {"stage": STAGE_REVIEW, "failure": False, "evidence": "candidate"},
    "dev:fail": {"stage": STAGE_TODO, "failure": True},
    "dev:human": {"human": True, "failure": False},
    "test:review": {"stage": STAGE_REVIEW, "failure": False, "evidence": "candidate"},
    "test:done": {"close": True, "stage": None, "failure": False},
    "test:awaiting_deploy": {"wait": "deploy", "failure": False},
    "test:fail": {"stage": STAGE_TODO, "failure": True},
    "test:human": {"human": True, "failure": False},
    "testcase:review": {"stage": STAGE_REVIEW, "failure": False, "evidence": "candidate"},
    "testcase:done": {"close": True, "stage": None, "failure": False},
    "testcase:awaiting_deploy": {"wait": "deploy", "failure": False},
    "testcase:fail": {"stage": STAGE_TODO, "failure": True},
    "testcase:human": {"human": True, "failure": False},
    "scan:verify": {"stage": STAGE_VERIFY_1, "failure": False, "evidence": "candidate", "skip_review": True},
    "scan:done": {"close": True, "stage": None, "failure": False},
    "scan:fail": {"stage": STAGE_TODO, "failure": True},
    "scan:human": {"human": True, "failure": False},
    "feature:verify": {"stage": STAGE_VERIFY_1, "failure": False, "evidence": "candidate", "skip_review": True},
    "feature:done": {"close": True, "stage": None, "failure": False},
    "feature:fail": {"stage": STAGE_TODO, "failure": True},
    "feature:human": {"human": True, "failure": False},
    "review:approved": {"stage": STAGE_VERIFY_1, "failure": False, "evidence": "review"},
    "review:reject": {"stage": STAGE_TODO, "failure": True},
    "review:outdated": {"stage": STAGE_TODO, "failure": False},
    "review:human": {"human": True, "failure": False},
    "verify:tested": {"stage": STAGE_DELIVER, "failure": False, "requires": (STAGE_VERIFY_1,), "evidence": "tested"},
    "verify:published": {"stage": STAGE_CI, "failure": False, "requires": (STAGE_DELIVER,), "evidence": "published"},
    "verify:passed": {"close": True, "stage": None, "failure": False, "requires": (STAGE_VERIFY_2, STAGE_CI)},
    "verify:merged": {"close": True, "stage": None, "failure": False, "requires": (STAGE_CI,)},
    "verify:stage2": {"stage": STAGE_VERIFY_2, "failure": False, "requires": (STAGE_CI,), "evidence": "merged"},
    "verify:reject": {"stage": STAGE_TODO, "failure": True, "requires": (STAGE_VERIFY_1, STAGE_CI)},
    "verify:regression": {
        "stage": STAGE_TODO,
        "failure": True,
        "requires": (STAGE_VERIFY_2,),
        "add_label": LABEL_REGRESSION,
    },
    "verify:outdated": {"stage": STAGE_TODO, "failure": False, "requires": (STAGE_VERIFY_1, STAGE_DELIVER, STAGE_CI)},
    "verify:awaiting_ci": {"wait": "ci", "failure": False, "requires": (STAGE_CI,)},
    "verify:awaiting_merge": {"wait": "merge", "failure": False, "requires": (STAGE_CI,)},
    "verify:human": {"human": True, "failure": False},
}

SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
DURATION_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", re.IGNORECASE)
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
SCHEDULE_RANGE_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
WORKER_RESULT_PREFIX = "OTW_WORKER_RESULT "
META_COMMENT_RE = re.compile(r"<!--\s*otw:meta\s+(\{.*?\})\s*-->", re.DOTALL)


def valid_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA_RE.fullmatch(value)) and bool(value.strip("0"))


def scope_digest(repository: str, branch: str, set_id: str = "default") -> str:
    payload = [repository.strip().lower(), branch.strip(), set_id.strip().lower()]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def canonical_repo(url_or_slug: str) -> str:
    """Normalize a GitHub remote URL or slug to 'owner/repo'."""
    raw = (url_or_slug or "").strip()
    if not raw:
        raise ValueError("Empty repository identifier")
    raw = re.sub(r"\.git$", "", raw)
    ssh_match = re.match(r"^(?:ssh://)?git@github\.com[:/]([^/]+/[^/]+)$", raw, re.IGNORECASE)
    if ssh_match:
        return ssh_match.group(1)
    https_match = re.match(r"^https?://(?:[^@/]+@)?github\.com/([^/]+/[^/]+?)/?$", raw, re.IGNORECASE)
    if https_match:
        return https_match.group(1)
    prefix_match = re.match(r"^github\.com/([^/]+/[^/]+)$", raw, re.IGNORECASE)
    if prefix_match:
        return prefix_match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw):
        return raw
    raise ValueError(f"Unsupported GitHub repository identifier: {url_or_slug!r}")


_URL_IN_TEXT_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_WIN_PATH_IN_TEXT_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"<>|]*")
_POSIX_PATH_IN_TEXT_RE = re.compile(r"(?<![\w:/])/(?:[\w.~-]+/)+[\w.~-]*")


def sanitize_error_text(raw: Any, *, max_len: int = 160) -> str:
    """Redact URLs / filesystem paths, collapse whitespace and truncate arbitrary error text for display."""
    text = " ".join(str(raw if raw is not None else "").split())
    text = _URL_IN_TEXT_RE.sub("<url>", text)
    text = _WIN_PATH_IN_TEXT_RE.sub("<path>", text)
    text = _POSIX_PATH_IN_TEXT_RE.sub("<path>", text)
    if len(text) > max_len:
        text = text[: max(max_len - 1, 0)] + "…"
    return text


def sanitize_exception(exc: BaseException, *, max_len: int = 160) -> str:
    """`ExceptionName: redacted, truncated message` suitable for status output and chat cards."""
    detail = sanitize_error_text(exc, max_len=max_len)
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def normalize_issue_kind(kind: str) -> str:
    """Lower-case the kind and map deprecated aliases (e.g. refactor) to their canonical kind."""
    k = (kind or "").strip().lower()
    return DEPRECATED_KIND_ALIASES.get(k, k)


def format_issue_title(kind: str, title: str) -> str:
    kind = normalize_issue_kind(kind)
    if kind not in KIND_TO_TYPE_LABEL:
        raise ValueError(f"Unsupported issue kind: {kind!r}")
    clean = re.sub(r"^(?:otw:\[[a-z]+\]\s*)+", "", (title or "").strip(), flags=re.IGNORECASE).strip()
    if not clean:
        raise ValueError("Issue title cannot be empty")
    return f"otw:[{kind}] {clean}"


def valid_concurrency(role: str, value: Any) -> bool:
    limit = MAX_CONCURRENCY if role in PARALLEL_ROLES else 1
    return type(value) is int and 1 <= value <= limit


def ci_settings(mode: str, checks: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    if mode not in CI_MODES:
        raise ValueError(f"Invalid CI mode: {mode!r}; expected one of {CI_MODES}")
    cleaned = []
    for item in checks or ():
        name = str(item).strip()
        if name and name not in cleaned:
            cleaned.append(name)
    if mode == "configured" and not cleaned:
        raise ValueError("CI mode 'configured' requires at least one --ci-check name")
    return {"ci_mode": mode, "ci_checks": cleaned}


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("Empty timestamp")
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone offset: {raw!r}")
    return dt.astimezone(timezone.utc).replace(microsecond=0)


def validate_timezone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid timezone: {tz_name!r}") from exc


def parse_duration_seconds(raw: str) -> int:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Duration cannot be empty")
    if text.isdigit():
        seconds = int(text) * 60
    else:
        match = DURATION_RE.fullmatch(text)
        if not match or not any(match.groups()):
            raise ValueError(f"Invalid duration {raw!r}; use forms like 30m, 2h, 1h30m")
        days, hours, minutes, secs = (int(g or 0) for g in match.groups())
        seconds = days * 86400 + hours * 3600 + minutes * 60 + secs
    if seconds < WORK_WINDOW_MIN_SECONDS or seconds > WORK_WINDOW_MAX_SECONDS:
        raise ValueError(
            f"Duration must be between {WORK_WINDOW_MIN_SECONDS}s and {WORK_WINDOW_MAX_SECONDS}s"
        )
    return seconds


def parse_pause_at(
    raw: str,
    *,
    now: datetime | None = None,
    timezone_name: str = WORK_WINDOW_DEFAULT_TIMEZONE,
) -> tuple[datetime, str, bool]:
    tz = validate_timezone(timezone_name)
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    text = (raw or "").strip()
    if HHMM_RE.fullmatch(text):
        hour, minute = (int(part) for part in text.split(":"))
        local_now = now_utc.astimezone(tz)
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        rolled = False
        if candidate <= local_now:
            candidate = candidate + timedelta(days=1)
            rolled = True
        return candidate.astimezone(timezone.utc), timezone_name, rolled
    target = parse_utc(text)
    if target <= now_utc:
        raise ValueError(f"pause_at must be in the future: {raw!r}")
    return target, timezone_name, False


def parse_schedule_days(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if raw is None:
        return list(WORK_SCHEDULE_DEFAULT_DAYS)
    if isinstance(raw, (list, tuple)):
        tokens = [str(x).strip().lower() for x in raw if str(x).strip()]
    else:
        text = str(raw).strip().lower()
        if text in ("mon-fri", "weekdays", "workdays"):
            return list(WORK_SCHEDULE_DEFAULT_DAYS)
        if text in ("daily", "all", "everyday", "mon-sun"):
            return list(WEEKDAY_NAMES)
        tokens = [part.strip().lower() for part in text.split(",") if part.strip()]
    if not tokens:
        raise ValueError("Schedule days cannot be empty")
    ordered = []
    for tok in tokens:
        if tok not in WEEKDAY_NAMES:
            raise ValueError(f"Invalid weekday {tok!r}; expected mon..sun, mon-fri, or daily")
        if tok not in ordered:
            ordered.append(tok)
    return sorted(ordered, key=WEEKDAY_NAMES.index)


def build_work_schedule(
    spec: str | None,
    *,
    days: str | list[str] | None = None,
    timezone_name: str | None = None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    prev = previous if isinstance(previous, dict) else {}
    tz_name = timezone_name or prev.get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE
    validate_timezone(tz_name)
    if spec is not None and spec.strip().lower() == "off":
        return {
            "version": 1,
            "enabled": False,
            "start": prev.get("start") or WORK_SCHEDULE_DEFAULT_START,
            "end": prev.get("end") or WORK_SCHEDULE_DEFAULT_END,
            "days": prev.get("days") or list(WORK_SCHEDULE_DEFAULT_DAYS),
            "timezone": tz_name,
        }
    if spec is None or spec.strip().lower() == "default":
        start = prev.get("start", WORK_SCHEDULE_DEFAULT_START) if spec is None else WORK_SCHEDULE_DEFAULT_START
        end = prev.get("end", WORK_SCHEDULE_DEFAULT_END) if spec is None else WORK_SCHEDULE_DEFAULT_END
        enabled = prev.get("enabled", True) if spec is None else True
    else:
        match = SCHEDULE_RANGE_RE.fullmatch(spec.strip())
        if not match:
            raise ValueError(f"Invalid schedule {spec!r}; expected HH:MM-HH:MM, default, or off")
        start = f"{match.group(1)}:{match.group(2)}"
        end = f"{match.group(3)}:{match.group(4)}"
        if start >= end:
            raise ValueError(f"Schedule start {start} must be earlier than end {end}")
        enabled = True
    resolved_days = parse_schedule_days(days if days is not None else prev.get("days"))
    return {
        "version": 1,
        "enabled": enabled,
        "start": start,
        "end": end,
        "days": resolved_days,
        "timezone": tz_name,
    }


def work_schedule_state(schedule: dict[str, Any] | None, *, now: datetime | None = None) -> dict[str, Any]:
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    if not schedule or not schedule.get("enabled"):
        return {
            "enabled": False,
            "in_window": True,
            "current_end_utc": None,
            "next_start_utc": None,
        }
    tz = validate_timezone(schedule.get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE)
    local_now = now_utc.astimezone(tz)
    days = set(parse_schedule_days(schedule.get("days")))
    sh, sm = (int(x) for x in schedule["start"].split(":"))
    eh, em = (int(x) for x in schedule["end"].split(":"))
    today_name = WEEKDAY_NAMES[local_now.weekday()]
    start_today = local_now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_today = local_now.replace(hour=eh, minute=em, second=0, microsecond=0)
    in_window = today_name in days and start_today <= local_now < end_today
    current_end = end_today.astimezone(timezone.utc) if in_window else None

    next_start = None
    for offset in range(0, 8):
        cand_date = (local_now + timedelta(days=offset)).date()
        if WEEKDAY_NAMES[cand_date.weekday()] not in days:
            continue
        cand_dt = datetime.combine(cand_date, dt_time(sh, sm), tzinfo=tz)
        if cand_dt > local_now:
            next_start = cand_dt.astimezone(timezone.utc)
            break
    return {
        "enabled": True,
        "in_window": in_window,
        "current_end_utc": format_utc(current_end) if current_end else None,
        "next_start_utc": format_utc(next_start) if next_start else None,
        "timezone": schedule.get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE,
        "start": schedule["start"],
        "end": schedule["end"],
        "days": sorted(days, key=WEEKDAY_NAMES.index),
    }


def render_template(template: str, replacements: dict[str, Any]) -> str:
    """Single-pass placeholder substitution preventing secondary expansion of untrusted values."""
    if not template or not replacements:
        return template
    str_map = {k: str(v) for k, v in replacements.items()}
    pattern = re.compile("|".join(re.escape(k) for k in sorted(str_map, key=len, reverse=True)))
    return pattern.sub(lambda m: str_map[m.group(0)], template)


def extract_worker_output_text(payload: Any) -> str:
    """Extract chronological text from live `orca orchestration worker-read --json` or flat test dicts."""
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return str(payload)

    chunks: list[str] = []
    for top_key in ("output", "text"):
        val = payload.get(top_key)
        if isinstance(val, str) and val:
            chunks.append(val)
    if isinstance(payload.get("lines"), list):
        chunks.extend(str(item) for item in payload["lines"] if item is not None)

    term = payload.get("terminal")
    if isinstance(term, dict):
        for tk in ("output", "text"):
            tval = term.get(tk)
            if isinstance(tval, str) and tval:
                chunks.append(tval)
        if isinstance(term.get("lines"), list):
            chunks.extend(str(item) for item in term["lines"] if item is not None)

    transcript = payload.get("transcript")
    if isinstance(transcript, dict) and isinstance(transcript.get("messages"), list):
        for msg in transcript["messages"]:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role") or "").lower()
            # Skip user/system prompt turns so echoed spec examples cannot spoof worker output.
            if role in ("user", "system"):
                continue
            blocks = msg.get("blocks")
            if isinstance(blocks, list):
                for blk in blocks:
                    if not isinstance(blk, dict):
                        continue
                    btype = str(blk.get("type") or "").lower()
                    if btype == "text" and isinstance(blk.get("text"), str):
                        chunks.append(blk["text"])
                    elif btype == "tool-result":
                        out = blk.get("output") if isinstance(blk.get("output"), str) else blk.get("text")
                        if isinstance(out, str):
                            chunks.append(out)
            else:
                for mk in ("text", "content"):
                    mval = msg.get(mk)
                    if isinstance(mval, str) and mval:
                        chunks.append(mval)

    return "\n".join(chunks)


def _is_placeholder_result(parsed: dict[str, Any]) -> bool:
    outcome = str(parsed.get("outcome") or "").strip()
    if not outcome or "<" in outcome or ">" in outcome or "|" in outcome:
        return True
    ticket = parsed.get("ticket")
    if isinstance(ticket, str) and (ticket in ("__TICKET__", "<TICKET>") or (ticket.startswith("<") and ticket.endswith(">"))):
        return True
    summary = parsed.get("summary")
    if isinstance(summary, str):
        s = summary.strip()
        if s.startswith("<") and s.endswith(">"):
            return True
    return False


def parse_worker_result(text: str) -> dict[str, Any] | None:
    """Extract the last non-placeholder OTW_WORKER_RESULT JSON line from worker output."""
    if not text:
        return None
    found = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(WORKER_RESULT_PREFIX):
            raw_json = stripped[len(WORKER_RESULT_PREFIX) :].strip()
            try:
                parsed = json.loads(raw_json)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and parsed.get("outcome") and not _is_placeholder_result(parsed):
                found = parsed
    return found


def encode_meta_comment(payload: dict[str, Any]) -> str:
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return f"<!-- otw:meta {compact} -->"


def parse_meta_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = []
    for comment in comments:
        body = comment.get("body") or ""
        for match in META_COMMENT_RE.finditer(body):
            try:
                parsed = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                results.append(parsed)
    return results


def extract_issue_scope(issue: dict[str, Any]) -> str | None:
    sources: list[dict[str, Any]] = []
    if issue.get("body"):
        sources.append({"body": issue["body"]})
    if isinstance(issue.get("comments"), list):
        sources.extend(c for c in issue["comments"] if isinstance(c, dict))
    for meta in parse_meta_comments(sources):
        scope = meta.get("scope")
        if isinstance(scope, str) and scope.strip():
            return scope.strip()
    return None


def issue_matches_scope(issue: dict[str, Any], expected_scope: str | None) -> bool:
    if not expected_scope:
        return True
    found = extract_issue_scope(issue)
    return found is None or found == expected_scope


_TRANSIENT_NETWORK_MARKERS = (
    "schannel",
    "ssl/tls",
    "tls handshake",
    "tls handshake timed out",
    "tls handshake timeout",
    "tls:",
    "unexpected eof",
    ": eof",
    "eof\n",
    "connection reset",
    "connection refused",
    "timed out",
    "i/o timeout",
    "could not resolve host",
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "http 500",
    "http 502",
    "http 503",
    "http 504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "429 too many requests",
    "too many requests",
    "rate limit",
    "remote end hung up",
    "remote end hung up unexpectedly",
    "unable to access",
    "could not reach",
    "stream error",
    "temporary failure in name resolution",
)

_QUOTA_OR_RATE_LIMIT_MARKERS = (
    "insufficient_quota",
    "quota exceeded",
    "quota_exceeded",
    "usage limit",
    "usage_limit",
    "rate limit exceeded",
    "rate_limit_exceeded",
    "too many requests",
    "http 429",
    "status 429",
    "credit balance is too low",
    "billing hard limit",
    "overloaded_error",
)

_CREDENTIAL_SPAN_RE = re.compile(
    r"(?i)(authorization\s*:\s*\S+|bearer\s+[A-Za-z0-9._\-]{8,}|cookie\s*:\s*[^\r\n;]+|"
    r"(?:password|passwd|pwd|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|secret|token)\s*[:=]\s*\S+|"
    r"://[^/\s:@]+:[^/\s@]+@)"
)
_CREDENTIAL_LINE_RE = _CREDENTIAL_SPAN_RE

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
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
})
SHARED_DRIFT_PREFIXES = (".github/", "deploy/")


def is_transient_network_error(text: Any) -> bool:
    lower = str(text or "").strip().lower()
    if not lower:
        return False
    if lower.endswith(" eof") or lower == "eof":
        return True
    return any(marker in lower for marker in _TRANSIENT_NETWORK_MARKERS)


def is_quota_or_rate_limit_error(text: Any) -> bool:
    lower = str(text or "").strip().lower()
    if not lower:
        return False
    return any(marker in lower for marker in _QUOTA_OR_RATE_LIMIT_MARKERS)


def is_metadata_only_paths(paths: list[str] | tuple[str, ...] | set[str]) -> bool:
    items = list(paths or ())
    if not items:
        return False
    for raw in items:
        if not isinstance(raw, str) or not raw.strip():
            return False
        norm = raw.replace("\\", "/").lstrip("./")
        if not norm.startswith(OTW_METADATA_PREFIX):
            return False
    return True


def is_disjoint_drift_paths(
    pr_paths: list[str] | tuple[str, ...] | set[str],
    drift_paths: list[str] | tuple[str, ...] | set[str],
) -> bool:
    """Return True when target drift touches only .otw/ metadata or files completely disjoint from PR paths & shared configs."""
    if not pr_paths or not drift_paths:
        return False
    drift_list = list(drift_paths)
    if is_metadata_only_paths(drift_list):
        return True
    norm_pr: set[str] = set()
    for raw in pr_paths:
        if not isinstance(raw, str) or not raw.strip():
            return False
        norm_pr.add(raw.replace("\\", "/").lstrip("./"))
    for raw in drift_list:
        if not isinstance(raw, str) or not raw.strip():
            return False
        norm = raw.replace("\\", "/").lstrip("./")
        if norm in norm_pr:
            return False
        base = norm.rsplit("/", 1)[-1]
        if base in SHARED_DRIFT_BASENAMES or base.startswith("next.config."):
            return False
        if any(norm.startswith(pref) for pref in SHARED_DRIFT_PREFIXES):
            return False
    return True


def base_drift_action(
    ci_mode: str | None,
    *,
    same_base: bool,
    base_is_ancestor: bool,
    clean_merge: bool | None = None,
    mergeable: str | None = None,
    merge_state: str | None = None,
    is_ci_repair: bool = False,
    origin_is_ancestor: bool = True,
) -> str:
    """Decide whether a target-branch advance invalidates a candidate or PR (matching MTW 8cb5ceb policy)."""
    if base_is_ancestor is not True or (is_ci_repair and origin_is_ancestor is not True):
        return "human"
    if same_base is True:
        return "ok"
    if ci_mode == "strict":
        return "outdated"
    if ci_mode not in ("configured", "verify-only"):
        return "outdated"
    m_val = (mergeable or "").upper()
    ms_val = (merge_state or "").upper()
    if m_val == "UNKNOWN" or ms_val == "UNKNOWN":
        return "wait"
    if m_val == "CONFLICTING" or ms_val in ("DIRTY", "BEHIND"):
        return "outdated"
    if m_val and m_val != "MERGEABLE":
        return "human"
    if clean_merge is False:
        return "outdated"
    return "ok"


_PR_REQUEST_LINE_RE = re.compile(
    r"^\s*(?:OTW_PR_REQUEST|MTW_PR_REQUEST)\s+#?(\d+)(?:\s+head=([0-9a-f]{40}))?(?:\s+base=(\S+))?\s*$",
    re.MULTILINE,
)


def parse_pr_request(text: str | None) -> dict[str, Any] | None:
    """Parse a structured `OTW_PR_REQUEST #<number> [head=<sha>] [base=<branch>]` line from an issue body."""
    if not text:
        return None
    match = _PR_REQUEST_LINE_RE.search(str(text))
    if not match:
        return None
    out: dict[str, Any] = {"number": int(match.group(1))}
    if match.group(2):
        out["head"] = match.group(2)
    if match.group(3):
        out["base"] = match.group(3)
    return out


def redact_untrusted_text(text: str | None, *, limit: int = 2400) -> str:
    """Sanitize full lines BEFORE truncating so boundary slicing never leaks partial credentials."""
    if not text:
        return ""
    cleaned = META_COMMENT_RE.sub("", str(text)).strip()
    redacted_lines = [_CREDENTIAL_SPAN_RE.sub("[redacted]", line) for line in cleaned.splitlines()]
    redacted = "\n".join(redacted_lines).strip()
    if len(redacted) <= limit:
        return redacted
    return redacted[:limit] + "\n...[truncated]"


def discover_project_checks(worktree: str | Path) -> list[str]:
    """Infer fast, non-destructive verification commands from repository manifests."""
    root = Path(worktree)
    if not root.is_dir():
        return []
    commands: list[str] = []
    if (
        (root / "pyproject.toml").is_file()
        or (root / "pytest.ini").is_file()
        or (root / "tests").is_dir()
    ):
        if (root / "uv.lock").is_file():
            commands.append("uv run pytest -q")
        else:
            commands.append("python -m pytest -q")
    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
            if isinstance(scripts, dict):
                for key in ("typecheck", "lint", "test"):
                    val = str(scripts.get(key) or "").strip()
                    if val and "no test specified" not in val.lower():
                        commands.append(f"npm run {key}" if key != "test" else "npm test")
        except (OSError, json.JSONDecodeError):
            pass
    if (root / "Cargo.toml").is_file():
        commands.append("cargo test")
    if (root / "go.mod").is_file():
        commands.append("go test ./...")
    return commands
