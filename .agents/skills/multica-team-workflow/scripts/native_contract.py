"""Compile the native Agent's policy. This module is installation/test code, never a scheduler."""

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
}
DELIVERY_MARKER = "MTW_NATIVE_PRECOMMIT 2"
CI_MARKER = "MTW_NATIVE_CI_POLICY 1"
VERIFY_PY_MARKER = "MTW_NATIVE_PY_VERIFY 1"
MTW_METADATA_PREFIX = ".mtw/"
VERIFY_MERGE = "MTW_VERIFY_MERGE "
CI_MODES = ("configured", "strict", "verify-only")
LABEL_PREFIX = "mtw:"
QA_BUG_SOURCE_LABEL = "mtw:source:qabot"
ISSUE_BUG_SOURCE_LABEL = "mtw:source:issuebot"
TEST_BUG_SOURCE_LABEL = "mtw:source:testbot"
FEATURE_LABEL = "mtw:type:feature"
QA_OPTIMIZATION_LABEL = "mtw:type:optimization"
QA_FINDING_TYPES = frozenset({"mtw:type:bug", QA_OPTIMIZATION_LABEL})
ISSUEBOT_TYPES = frozenset({"mtw:type:bug", FEATURE_LABEL, QA_OPTIMIZATION_LABEL})
TESTBOT_FINDING_TYPES = frozenset({"mtw:type:bug"})
SOURCE_LABELS = frozenset({QA_BUG_SOURCE_LABEL, ISSUE_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL})
SOURCE_TYPES = {
    QA_BUG_SOURCE_LABEL: QA_FINDING_TYPES,
    ISSUE_BUG_SOURCE_LABEL: ISSUEBOT_TYPES,
    TEST_BUG_SOURCE_LABEL: TESTBOT_FINDING_TYPES,
}
OPTIMIZATION_GRANT = "MTW_VERIFY_OPTIMIZATION "
CI_REPAIR_LABEL = "mtw:type:ci-repair"
BRANCH_CI_MARKER = "MTW_NATIVE_BRANCH_CI 1"
BRANCH_CI_GRANT = "MTW_VERIFY_BRANCH_CI "
CI_DELIVERY = ("deny", "manual", "auto")
CONTROL_LABEL = "mtw:type:dispatch-control"
PR_MERGE_LABEL = "mtw:type:pr"
PR_MERGE_MARKER = "MTW_PR_REQUEST "
PR_MERGE_STAGE = "mtw:merge:pending"
PR_MERGE_INPUT = "mtw_pr_request"
PR_TYPE_LABELS = frozenset({
    "mtw:type:bug", FEATURE_LABEL, QA_OPTIMIZATION_LABEL, CI_REPAIR_LABEL,
    PR_MERGE_LABEL, "mtw:type:qa-session", CONTROL_LABEL,
})
# Pure orchestration records, shared by installation views and their tests.
# Bugs and CI repair issues carry real work and must remain on business boards.
INTERNAL_ISSUE_LABELS = ("mtw:type:qa-session", CONTROL_LABEL)
CONTROL_HOLDS = ("mtw_native_operator_hold", "mtw_admin_transfer", "mtw_native_maintenance")
CATALOG_FORMAT = {"allow": "mtw-features-v1", "split": "mtw-features-v2"}
CONTROL_STATUS = "cancelled"
CONTROL_ALLOWED_STATUSES = frozenset({CONTROL_STATUS, "blocked"})
WORKFLOW_LABELS = frozenset({
    QA_BUG_SOURCE_LABEL, ISSUE_BUG_SOURCE_LABEL, TEST_BUG_SOURCE_LABEL, FEATURE_LABEL, QA_OPTIMIZATION_LABEL, CONTROL_LABEL, CI_REPAIR_LABEL, "mtw:type:bug", "mtw:type:qa-session", PR_MERGE_LABEL,
    "mtw:regression", "mtw:need-human", "mtw:quota-retry", "mtw:review:pending",
    "mtw:verify:stage-1", "mtw:verify:deliver", "mtw:verify:ci", "mtw:verify:stage-2", PR_MERGE_STAGE,
    *(f"mtw:attempt:{n}" for n in range(4)),
})
BOT_PAUSE_MARKER = "MTW_NATIVE_BOT_PAUSE 1"
BOT_PAUSE_PREFIX = "mtw_dispatch_pause."
WORK_WINDOW_KEY = "mtw_native_work_window"
WORK_WINDOW_MARKER = "MTW_NATIVE_WORK_WINDOW 1"
DRAIN_MARKER = "MTW_NATIVE_DRAIN 4"
WORK_WINDOW_HOLD_VALUE = "scheduled_pause"
FEISHU_NOTIFY_MARKER = "MTW_NATIVE_FEISHU_NOTIFY 1"
WORK_WINDOW_DEFAULT_TIMEZONE = "Asia/Shanghai"
WORK_WINDOW_MIN_SECONDS = 60
WORK_WINDOW_MAX_SECONDS = 30 * 86400
DEV_FOLLOWERS = ("review", "verify")
PARALLEL_ROLES = ("qa", "dev", *DEV_FOLLOWERS)
MERGE_SLOT_KEY = "mtw_native_merge_slot"
MERGE_SLOT_MARKER = "MTW_NATIVE_MERGE_SLOT 1"
DEFAULT_CONCURRENCY = 3
DEFAULT_ISSUE_CONCURRENCY = 3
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
}


def budget_line(mode: str) -> str:
    b = QA_BUDGETS[mode]
    activity = "审计" if mode == "refactor" else "探索"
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
        "mtw:review:pending": "review", "mtw:verify:stage-1": "verify",
        "mtw:verify:deliver": "verify", "mtw:verify:ci": "verify", "mtw:verify:stage-2": "verify",
        PR_MERGE_STAGE: "verify",
    },
    "stage_inputs": {
        "mtw:review:pending": "mtw_candidate", "mtw:verify:stage-1": "mtw_reviewed",
        "mtw:verify:deliver": "mtw_tested", "mtw:verify:ci": "mtw_published",
        "mtw:verify:stage-2": "mtw_published", PR_MERGE_STAGE: PR_MERGE_INPUT,
    },
    "managed_labels": sorted(WORKFLOW_LABELS),
    "qa_bug_source_label": QA_BUG_SOURCE_LABEL,
    "issue_bug_source_label": ISSUE_BUG_SOURCE_LABEL,
    "test_bug_source_label": TEST_BUG_SOURCE_LABEL,
    "failure_budget": 3, "infrastructure_retry_budget": 3,
    "claim_grace_seconds": 120, "claim_absence_reads": 3,
    "uncertain_claim_budget": 3,
    "silent_run_seconds": 2700, "missing_report_grace_seconds": 60,
    "retry_cooldown_seconds": 2700, "rejection_cooldown_seconds": 60,
    "qa_deploy_wait_seconds": 5400, "qa_deploy_wait_budget": 3,
    "quota_reset_timezone": "Asia/Shanghai", "quota_reset_time": "00:05",
    "max_writes_per_pass": 20,
    "dev_parallel_max_writes_per_pass": 48,
    "qa_parallel_max_writes_per_pass": 36,
    "ci_repair": {"label": CI_REPAIR_LABEL, "event": "push", "status": "completed",
                  "conclusion": "failure", "origin": "mtw_ci_origin", "intake": "mtw_native_ci_intake"},
    "post_merge": {
        "fast_forward": {"status": "done", "stage": None, "evidence": "mtw_fast_forward"},
        "new_commit": {"status": "in_review", "stage": "mtw:verify:stage-2", "evidence": "mtw_merged"},
    },
    "transitions": {
        "qa:done": {"status": "done", "stage": None, "failure": False},
        "qa:awaiting_deploy": {"wait": "deploy", "failure": False},
        "dev:review": {"status": "in_review", "stage": "mtw:review:pending", "failure": False, "evidence": "candidate"},
        "dev:fail": {"status": "todo", "stage": None, "failure": True},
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


def active_claim_run(claim, active, history=None):
    """Allow a delayed Run only when both views identify the same unique new Run."""
    if not isinstance(active, list) or len(active) != 1 or not isinstance(active[0], dict):
        return None
    run = active[0]
    rid = run.get("id")
    if (not isinstance(rid, str) or not rid or not claim.get("agent")
            or run.get("agent_id") != claim["agent"] or run.get("status") in RUN_TERMINAL):
        return None
    if claim.get("run_id"):
        return rid if rid == claim["run_id"] else None
    prior = claim.get("prior_run_ids")
    if (claim.get("state") != "prepared" or not isinstance(prior, list)
            or any(not isinstance(rid_before, str) or not rid_before for rid_before in prior)
            or rid in prior or not isinstance(history, list)
            or any(not isinstance(row, dict) or not row.get("id") for row in history)):
        return None
    prior_ids = set(prior)
    new = [r for r in history if r["id"] not in prior_ids]
    if (len(new) == 1 and new[0]["id"] == rid and new[0].get("agent_id") == claim["agent"]
            and new[0].get("status") not in RUN_TERMINAL):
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


def scope_digest(config):
    values = [config[k] for k in ("workspace", "project", "repository", "branch")]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()[:16]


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


def work_item_source_valid(issue, qa_ids, issue_ids, scope, project, test_ids=()):
    """Accept strictly paired QAbot, Issuebot, or Testbot origins for automated Dev->Review->Verify intake."""
    return (qa_finding_source_valid(issue, qa_ids, scope, project)
            or issuebot_source_valid(issue, issue_ids, scope, project)
            or testbot_source_valid(issue, test_ids, scope, project))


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
    - ci-repair before first publish pins exact failing SHA -> human on advance.
    - strict mode requires target TIP == BASE -> outdated on advance.
    - configured / verify-only allow clean fast-forward advance when no merge conflict
      or GitHub BEHIND/DIRTY block exists; post-merge stage-2 verifies MERGED and TIP.
    """
    if base_is_ancestor is not True:
        return "human"
    if same_base is True:
        return "ok"
    if is_ci_repair is True:
        return "human"
    if ci_mode == "strict":
        return "outdated"
    if ci_mode not in ("configured", "verify-only"):
        return "human"
    if mergeable is not None or merge_state is not None:
        if mergeable == "UNKNOWN" or merge_state == "UNKNOWN":
            return "wait"
        if mergeable == "CONFLICTING" or merge_state in ("DIRTY", "BEHIND"):
            return "outdated"
        if mergeable != "MERGEABLE":
            return "human"
        return "outdated" if clean_merge is False else "ok"
    if clean_merge is True:
        return "ok"
    if clean_merge is False:
        return "outdated"
    return "human"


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
    names = [row["name"] for row in rows]
    if any(names.count(name) != 1 for name in expected):
        return "human"
    states = {row.get("state") for row in rows}
    if "FAILURE" in states:
        return "reject"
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
    """Return True when paths is a non-empty list of repo-relative paths strictly inside .mtw/."""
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
        if len(parts) < 2 or parts[0] != ".mtw" or ".." in parts:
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
    if names & (SOURCE_LABELS | {CONTROL_LABEL, "mtw:type:qa-session"}):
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


def transition(role, result, attempts=0, *, stage=None, pr_state=None):
    """Executable specification of the policy embedded in the coordinator instructions."""
    if result in {"human", "quota", "retry"}:
        return dict(action=result, attempts=attempts)
    table = MERGE_TRANSITIONS if stage == PR_MERGE_STAGE else POLICY["transitions"]
    rule = table.get(role + ":" + result)
    expected_role = POLICY["stage_roles"].get(stage) if stage is not None else role
    if (rule is None or expected_role != role or (stage is None and role in ("review", "verify"))
            or ("requires" in rule and stage not in rule["requires"])
            or (pr_state is not None and "pr_states" in rule and pr_state not in rule["pr_states"])):
        return dict(action="human", attempts=attempts)
    count = attempts + int(rule["failure"])
    if count >= POLICY["failure_budget"]:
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
        candidate = local_now.replace(hour=hour, minute=minute, second=second, microsecond=0)
        if candidate.astimezone(timezone.utc) <= now_utc:
            candidate = candidate + timedelta(days=1)
            rolled = True
        pause_utc = candidate.astimezone(timezone.utc)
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
