"""Stateless, deterministic Verify runner invoked by the thin Verify / Deliver Agent shell.

Workflow state lives on Multica Issues, Git, and GitHub. Check receipts stay on the verifying machine.
No local mutable database or background scheduler is created.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import multica_api
import baseline_regression
import differential
import execution_environment
import execution_registry
import stage2_acceptance as stage2
from check_runtime import check_environment, log_tail, transient_install
from issue_workspace import regression_pr, workspace_names
from verification_receipt import Receipt, _file_hash
from native_admission import (GitHubReadUnavailable, comparison_is_ancestor, negative_checks,
                              source_type_blocker, stage_one_blocker)
import project_checks
from check_runtime import gate_policy
from checks import load_checks_spec, select_commands_for_paths
from native_contract import (
    CATALOG_LABEL,
    CI_MARKER,
    CI_REPAIR_LABEL,
    DELIVERY_MARKER,
    FEATURE_LABEL,
    HUMAN_ACTION_CODES,
    ISSUE_BUG_SOURCE_LABEL,
    MERGE_SLOT_KEY,
    MERGE_SLOT_MARKER,
    PR_MERGE_LABEL,
    PR_MERGE_STAGE,
    QA_BUG_SOURCE_LABEL,
    QA_OPTIMIZATION_LABEL,
    RUN_TERMINAL,
    SOURCE_LABELS,
    TEST_BUG_SOURCE_LABEL,
    TESTCASE_LABEL,
    VERIFY_BUG_SOURCE_LABEL,
    SOURCE_TYPES,
    active_claim_run,
    base_drift_action,
    branch_ci_grant,
    ci_decision,
    incomplete_check_registration,
    ci_settings,
    is_disjoint_drift_paths,
    is_metadata_only_paths,
    matches_control,
    needs_claim_history,
    optimization_grant,
    parse_candidate,
    parse_tested,
    parse_published,
    parse_ticket,
    run_retry_parent,
    valid_sha,
    parse_pr_request,
    pr_merge_request_valid,
    scope_digest,
    ticket_actions,
    verify_merge_grant,
)
from setup_workflow import WORKFLOW_VERSION, matches_scope
from publisher_check import personal_identity_error
from verify_skill import discover_for_verify, is_verify_skill_maintain_issue, validate_verify_skill_paths

VERIFY_STAGES = frozenset({
    "mtw:verify:stage-1",
    "mtw:verify:deliver",
    "mtw:verify:ci",
    "mtw:verify:stage-2",
    PR_MERGE_STAGE,
})
WORK_TYPES = frozenset({
    "mtw:type:bug", FEATURE_LABEL, QA_OPTIMIZATION_LABEL, TESTCASE_LABEL, CATALOG_LABEL,
    CI_REPAIR_LABEL, PR_MERGE_LABEL,
})
AUTOCLOSE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+\b",
    re.I,
)
_TRANSIENT_NETWORK_MARKERS = (
    "schannel",
    "ssl/tls",
    "tls handshake",
    "tls:",
    "unexpected eof",
    ": eof",
    "eof\n",
    "connection reset",
    "connection refused",
    "timed out",
    "i/o timeout",
    "could not resolve host",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "http 502",
    "http 503",
    "http 504",
    "remote end hung up unexpectedly",
    "unable to access",
    "could not reach",
    "stream error",
)


def _is_transient_network_error(text):
    if isinstance(text, (GitHubReadUnavailable, TimeoutError, subprocess.TimeoutExpired)):
        return True
    lower = str(text or "").strip().lower()
    if not lower:
        return False
    if lower.endswith(" eof") or lower == "eof":
        return True
    return any(marker in lower for marker in _TRANSIENT_NETWORK_MARKERS)


def _is_dependency_setup(command):
    if len(command) < 2:
        return False
    tool = Path(command[0]).stem.lower()
    if tool == "uv":
        return command[1] == "sync"
    if tool not in ("npm", "pnpm", "yarn"):
        return False
    args = command[1:]
    if args[0] in ("--prefix", "--dir", "--cwd", "-C"):
        args = args[2:]
    return bool(args) and args[0] in ("ci", "install")


def _is_readonly_gh(args):
    if not args:
        return False
    if args[:2] in (("pr", "view"), ("pr", "list"), ("pr", "checks")):
        return True
    if args[0] != "api":
        return False
    it = iter(args[1:])
    for tok in it:
        if tok in ("-f", "-F", "--field", "--raw-field", "--input"):
            return False
        if tok in ("-X", "--method"):
            method = next(it, "").upper()
            if method != "GET":
                return False
        elif tok.startswith(("-X", "--method=")):
            method = tok.split("=", 1)[-1].removeprefix("-X").upper()
            if method != "GET":
                return False
    return True


_STALE_OWNERSHIP_REASONS = frozenset({
    "assignee_mismatch",
    "pending_human_request",
    "ticket_already_consumed",
    "ticket_already_reported",
    "claim_mismatch",
    "stage_mismatch",
    "other_agent_run_active",
    "stale_manual_rerun",
})

_READONLY_NET_BACKOFFS = (0.0, 1.0, 2.0, 4.0)


def _stale_ownership_extra(reasons):
    if any(
        r in _STALE_OWNERSHIP_REASONS or str(r).startswith("unexpected_status:")
        for r in (reasons or ())
    ):
        return dict(
            stale_ownership=True,
            stop_immediately=True,
            hint="工单所有权或票据已变更/失效（常见于过期重跑或冷却期人工 rerun），脚本未做任何写入；请立即结束，禁止读取脚本源码、复查工单或重复发评论。",
        )
    return {}


def _is_readonly_network_git(args):
    return bool(args and args[0] in ("fetch", "ls-remote"))


def parse_json_str(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def resolve_evidence_dir(evidence_dir, worktree):
    """Resolve evidence_dir and ensure it cannot target worktree (including via symlinks/junctions)."""
    if evidence_dir is None or not str(evidence_dir).strip():
        raise ValueError("invalid_evidence_dir")
    wt_raw = Path(os.path.normpath(os.path.abspath(os.path.expanduser(str(worktree)))))
    try:
        wt_resolved = Path(worktree).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        wt_resolved = wt_raw
    ev_abs = Path(evidence_dir).expanduser().absolute()
    ev_norm = Path(os.path.normpath(str(ev_abs)))
    if ev_norm.is_relative_to(wt_resolved) or ev_norm.is_relative_to(wt_raw):
        raise ValueError("evidence_inside_worktree")
    try:
        resolved_ev = ev_abs.resolve()
    except (OSError, RuntimeError):
        resolved_ev = None
    if resolved_ev is not None and (
        resolved_ev.is_relative_to(wt_resolved) or resolved_ev.is_relative_to(wt_raw)
    ):
        raise ValueError("evidence_inside_worktree")
    for candidate in ev_norm.parents:
        try:
            anc = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        if anc.is_relative_to(wt_resolved) or anc.is_relative_to(wt_raw):
            raise ValueError("evidence_inside_worktree")
    if resolved_ev is None:
        raise ValueError("invalid_evidence_dir")
    return resolved_ev


def compact_json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def repo_slug(repository):
    return repository.removeprefix("github.com/").strip("/")


def issue_labels(item):
    return {label["name"] for label in (item.get("labels") or []) if isinstance(label, dict) and isinstance(label.get("name"), str)}


def issue_meta(item):
    meta = item.get("metadata")
    return meta if isinstance(meta, dict) else {}


def published_branch_matches(item, branch, sha):
    """An existing ref belongs to this issue only at its recorded publication."""
    meta = issue_meta(item)
    pub = parse_published(meta.get("mtw_published"), allow_skip_review=CATALOG_LABEL in issue_labels(item))
    return bool(pub and meta.get("mtw_remote") == branch and meta.get("mtw_pr") == str(pub["pr"])
                and pub["commit"] == sha)


# Delivered only after acceptance gates, without changing the selected role text.
PYTEST_SUPPLEMENT_GUIDANCE = (
    "标准门禁保留 stderr。认证类 pytest 独立补测在各自隔离 BASE/候选目录用锁定解释器运行 "
    f'python "{Path(__file__).resolve().with_name("verify_recipes.py").as_posix()}" '
    "pytest-supplement TEST_FILE [TEST_FILE ...]，"
    "仅留结构化回执和退出码，失败按原规则处理，禁直接运行 pytest 补测或另导原始诊断。"
)


# Delivered with the stage-1 preflight rather than the role text, which has no size headroom.
FAILURE_PROTOCOL = (
    "独立补测验收项失败时先跑完其余必测与实玩项，并对失败写法做邻近变异探测（换赋值或拼接、同类 API、各入口），"
    "全部失败合并成一份报告，列类别、最小复现和统一修法；仅环境或权限受阻才可提前结束并写明未验项。"
    "移动端依已批准范围分别记录合入前隔离验证和部署后真机终验；已批准后置的部署、APK、真机项不反向阻塞合入前验证。"
    "未获批准不得自行缩减验收范围。Discover 工具返回 host_overloaded/退出码75 时按 retry 冷却，保留原断言和超时完整重验。"
)


ACCEPTANCE_RETRY = (
    "补测避开 run-checks 和依赖安装、构建。"
    "共享宿主机负载引起无关的瞬时定时/并发峰值/超时波动（单跑原用例通过或跨轮失败项漂移，无确定性失败及候选独有失败），"
    "保持原阈值不删改或跳过门禁，换新 --evidence-dir 干净重跑一次。仍波动留证报 --outcome retry 交调度冷却自动复验，勿直接报 human。"
    "多文件合跑若遇超时或结果波动，保留原超时阈值（禁放宽超时或削弱断言），改为逐文件隔离复跑并定向复跑超时用例（候选与 BASE 同口径）。"
    "隔离后稳定通过或与 BASE 同特征失败则按规 finalize（既有稳定失败走 --baseline-report）。"
    "若仅因共享宿主机短暂高负载在隔离后仍双向超时波动且无断言失败或候选独有失败，优先报 retry 待低负载自动复测，勿直接报 human。"
    "候选回归报 reject/regression，确定性环境故障查证后报 human --human-action environment。重试次数由调度器核验。"
)


class VerifyIO:
    """Thin boundary over multica CLI, gh CLI, git CLI, host commands, and wall-clock time."""

    def __init__(self, *, workspace_id, profile=None, cli_fn=None, gh_fn=None, git_fn=None, run_cmd_fn=None, now_fn=None):
        self.workspace_id = workspace_id
        self.profile = profile
        self._cli = cli_fn
        self._gh = gh_fn or self._default_gh
        self._git = git_fn or self._default_git
        self._run_cmd = run_cmd_fn or self._default_run_cmd
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    def now(self):
        return self._now()

    def cli(self, *args, stdin=None, json_output=True):
        if self._cli is not None:
            return self._cli(*args, stdin=stdin, json_output=json_output)
        ws_tok = multica_api.workspace_id.set(self.workspace_id)
        prof_tok = multica_api.profile.set(self.profile or None)
        try:
            return multica_api.cli(*args, stdin=stdin, json_output=json_output)
        finally:
            multica_api.workspace_id.reset(ws_tok)
            multica_api.profile.reset(prof_tok)

    def _default_gh(self, *args, parse_json=True):
        backoffs = _READONLY_NET_BACKOFFS if _is_readonly_gh(args) else (0.0,)
        result = None
        for attempt, delay in enumerate(backoffs):
            if delay > 0:
                time.sleep(delay)
            result = subprocess.run(
                ["gh", *args],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                stdin=subprocess.DEVNULL,
            )
            if not result.returncode:
                break
            err_text = result.stderr.strip() or result.stdout.strip()
            if attempt + 1 >= len(backoffs) or not _is_transient_network_error(err_text):
                break
        if result.returncode:
            checks = negative_checks(args, result) if parse_json else None
            if checks is not None:
                return checks
            raise RuntimeError(f"gh {' '.join(args[:3])}: {result.stderr.strip() or result.stdout.strip()}")
        if not parse_json:
            return result.stdout.strip()
        return json.loads(result.stdout) if result.stdout.strip() else None

    def gh(self, *args, parse_json=True):
        try:
            return self._gh(*args, parse_json=parse_json)
        except (subprocess.TimeoutExpired, TimeoutError, json.JSONDecodeError) as exc:
            if not _is_readonly_gh(args):
                raise
            raise GitHubReadUnavailable("GitHub read unavailable") from exc

    def _default_git(self, cwd, *args, check=True, timeout=120):
        backoffs = _READONLY_NET_BACKOFFS if _is_readonly_network_git(args) else (0.0,)
        result = None
        for attempt, delay in enumerate(backoffs):
            if delay > 0:
                time.sleep(delay)
            result = subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
            if not result.returncode:
                break
            err_text = result.stderr.strip() or result.stdout.strip()
            if attempt + 1 >= len(backoffs) or not _is_transient_network_error(err_text):
                break
        if check and result.returncode:
            raise RuntimeError(f"git {' '.join(args[:3])} (exit {result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
        stdout = result.stdout if "-z" in args else result.stdout.strip()
        return result.returncode, stdout, result.stderr.strip()

    def git(self, cwd, *args, check=True, timeout=120):
        try:
            return self._git(cwd, *args, check=check, timeout=timeout)
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            if not _is_readonly_network_git(args):
                raise
            raise RuntimeError("Git read timed out") from exc

    def _default_run_cmd(self, cwd, command, log_file, timeout=3600):
        start = time.monotonic()
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w", encoding="utf-8", errors="replace") as fh:
            proc = subprocess.run(
                command,
                cwd=cwd,
                env=check_environment(command, cwd),
                stdout=fh,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        elapsed = round(time.monotonic() - start, 2)
        from worker_context import preview
        return proc.returncode, elapsed, preview(log_tail(log_path), 131072)[-8192:]

    def run_cmd(self, cwd, command, log_file, timeout=3600):
        return self._run_cmd(cwd, command, log_file, timeout=timeout)


def offline_supplement(repository, branch, claim, meta, *, repo=None, base=None):
    """A bounded hint for a supplemental check, never a substitute for the verified gate."""
    from qa_paths import DOKI
    rid = meta.get("mtw_native_retry_run")
    if ((repository, branch) != DOKI or not rid or rid not in (claim.get("prior_run_ids") or [])
            or claim.get("stage") != "mtw:verify:stage-1" or claim.get("role") != "verify"):
        return {}
    import project_policy as policy
    if not repo or not base:
        return {}
    recipes = policy.revision(repo, base, policy.RECIPES)
    if recipes is None or "offline_supplement" not in recipes:
        return {}
    return {"offline_supplement": policy.guidance(recipes["offline_supplement"])}


class NativeVerifier:
    """Deterministic implementation of Verify/Deliver protocol actions."""

    def __init__(self, *, workspace, project, repository, branch, agent_id, tech_lead, issue_id, profile=None, io=None):
        self.workspace = workspace
        self.project = project
        self.repository = repository
        self.repo = repo_slug(repository)
        self.branch = branch
        self.agent_id = agent_id
        self.tech_lead = tech_lead
        self.issue_id = issue_id
        self.profile = profile
        self.scope_cfg = dict(
            workspace=workspace,
            project=project,
            repository=repository,
            branch=branch,
            workflow_version=WORKFLOW_VERSION,
        )
        self.scope = scope_digest(self.scope_cfg)
        self.io = io or VerifyIO(workspace_id=workspace, profile=profile)
        self.runtime_home = None
        self._report_binding = None
        self._dispatch_wake = None

    # ------------------------------------------------------------------
    # Metadata & Auth helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _is_transient_multica_error(exc):
        msg = str(exc or "").lower()
        return (
            isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            or multica_api.is_transient_transport_error(msg)
            or "i/o timeout" in msg
        )

    def _read_issue_retry(self, issue_id, *, delay_base=0.0):
        for read_attempt in range(2):
            if delay_base > 0 or read_attempt > 0:
                time.sleep(min(delay_base + read_attempt, 3.0))
            try:
                return self.io.cli("issue", "get", issue_id)
            except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
                if not self._is_transient_multica_error(exc):
                    raise
        return None

    def _set_meta(self, issue_id, key, value, *, ticket=None, max_retries=2):
        target = str(value)
        last_exc = None
        for attempt in range(max_retries + 1):
            if attempt > 0:
                refreshed = self._read_issue_retry(issue_id, delay_base=float(attempt))
                if refreshed is None:
                    continue
                if issue_meta(refreshed).get(key) == target:
                    return refreshed
                if ticket is None:
                    raise last_exc
                # Only retry an idempotent ticket-scoped metadata write while ownership still holds.
                self._report_metadata(refreshed, ticket)
            try:
                self.io.cli("issue", "metadata", "set", issue_id, "--key", key, "--type", "string", "--value", target)
            except json.JSONDecodeError:
                # Successful CLI exit with an incomplete response. Never replay
                # the write solely because its acknowledgement did not parse.
                with multica_api.uncached_reads():
                    fresh = self.io.cli("issue", "get", issue_id)
                if fresh.get("id") != issue_id or issue_meta(fresh).get(key) != target:
                    raise
                return fresh
            except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
                if not self._is_transient_multica_error(exc):
                    raise
                last_exc = exc
                if attempt >= max_retries:
                    # One final read-back in case the last write actually landed before the transport dropped.
                    refreshed = self._read_issue_retry(issue_id, delay_base=float(attempt + 1))
                    if refreshed is not None and issue_meta(refreshed).get(key) == target:
                        return refreshed
                    raise last_exc
                continue
            refreshed = self._read_issue_retry(issue_id, delay_base=0.0)
            if refreshed is None:
                raise RuntimeError(f"Failed to read back metadata {key} on {issue_id}")
            actual = issue_meta(refreshed).get(key)
            if actual != target:
                raise RuntimeError(f"Metadata readback mismatch for {key}")
            return refreshed
        raise last_exc

    def _report_result(self, ticket, outcome, *, action=None):
        """Recheck ticket ownership after each read-back, before the next write."""
        reads = dict(issue=lambda: self.io.cli("issue", "get", self.issue_id))
        if self._report_binding:
            reads["active"] = lambda: self.io.cli("issue", "runs", self.issue_id, "--active")
        with multica_api.uncached_reads():
            snapshot = self._reads(**reads)
        meta = self._report_metadata(snapshot["issue"], ticket)
        if self._report_binding:
            active = snapshot["active"]
            if (not isinstance(active, list) or len(active) != 1 or not isinstance(active[0], dict)
                    or active[0].get("id") != self._report_binding[0]
                    or active[0].get("agent_id") != self.agent_id or active[0].get("status") in RUN_TERMINAL):
                raise RuntimeError("Ticket ownership changed before reporting mtw_result")
        if ticket_actions(meta, ticket):
            raise RuntimeError("Human request appeared before reporting mtw_result")
        if outcome == "human" and action:
            fresh = self._set_meta(self.issue_id, "mtw_human_action", f"{ticket}:{action}", ticket=ticket)
            meta = self._report_metadata(fresh, ticket)
            if ticket_actions(meta, ticket) != {"mtw_human_action": f"{ticket}:{action}"}:
                raise RuntimeError("Human request changed before reporting mtw_result")
        return self._publish_result(ticket, outcome, meta)

    def _report_metadata(self, fresh, ticket):
        meta = issue_meta(fresh)
        claim = parse_json_str(meta.get("mtw_native_claim"))
        labels = issue_labels(fresh)
        if (
            fresh.get("id") != self.issue_id or fresh.get("project_id") != self.project
            or fresh.get("workspace_id", self.workspace) != self.workspace
            or fresh.get("assignee_id") != self.agent_id or fresh.get("assignee_type") == "member"
            or fresh.get("status") != "in_review" or fresh.get("blocked_count")
            or labels & {"mtw:need-human", "ai-fix"} or meta.get("mtw_native_scope") != self.scope
            or not isinstance(claim, dict) or claim.get("agent") != self.agent_id or claim.get("role") != "verify"
            or claim.get("ticket") != ticket or {claim.get("stage")} != labels & VERIFY_STAGES
            or (self._report_binding and self._report_binding[1:] != (ticket, claim.get("stage"), claim.get("input")))
            or meta.get("mtw_ticket") != ticket
            or meta.get("mtw_consumed") == ticket
            or str(meta.get("mtw_result", "")).startswith(ticket + ":")
        ):
            raise RuntimeError("Ticket ownership changed before reporting mtw_result")
        return meta

    def _publish_result(self, ticket, outcome, meta):
        reported = self._set_meta(self.issue_id, "mtw_result", f"{ticket}:{outcome}", ticket=ticket)
        if self.runtime_home:
            from dispatch_runtime import wake_dispatch
            claim = parse_json_str(meta.get("mtw_native_claim"))
            if isinstance(claim, dict):
                self._dispatch_wake = wake_dispatch(self.io.cli, reported, claim, self.io.now(),
                                                    home=self.runtime_home)
        return outcome

    def _parse_grants(self, agent):
        lines = (agent.get("instructions") or "").splitlines()
        delivery_markers = [line for line in lines if line.startswith("MTW_VERIFY_DELIVERY ")]
        delivery = delivery_markers == ["MTW_VERIFY_DELIVERY allow"]
        if len(delivery_markers) > 1 or (delivery_markers and delivery_markers[0] not in ("MTW_VERIFY_DELIVERY allow", "MTW_VERIFY_DELIVERY deny")):
            raise ValueError("Conflicting or invalid MTW_VERIFY_DELIVERY marker")
        merge_allow = verify_merge_grant(lines)
        opt = optimization_grant(lines)
        ci_branch = branch_ci_grant(lines)
        has_merge_slot = lines.count(MERGE_SLOT_MARKER) == 1
        has_ci_marker = lines.count(CI_MARKER) == 1
        has_precommit = [line for line in lines if line.startswith("MTW_NATIVE_PRECOMMIT ")] == [DELIVERY_MARKER]
        is_deliver = matches_scope(self.scope_cfg, agent, "deliver")
        is_verify = matches_scope(self.scope_cfg, agent, "verify")
        scope_ok = is_verify or is_deliver
        return dict(
            delivery=delivery,
            merge=merge_allow,
            optimization=opt,
            ci_branch=ci_branch,
            merge_slot=has_merge_slot,
            ci_marker=has_ci_marker,
            precommit=has_precommit,
            scope_ok=scope_ok,
            is_deliver_agent=is_deliver and not is_verify,
        )

    def _load_native_state(self):
        if not self.runtime_home:
            return None
        native_file = Path(self.runtime_home) / "native.json"
        if not native_file.is_file():
            return None
        try:
            data = json.loads(native_file.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _can_commit_push(self, work_type, grants):
        if work_type == CI_REPAIR_LABEL:
            return grants["ci_branch"] in ("manual", "auto")
        if work_type == QA_OPTIMIZATION_LABEL:
            return grants["optimization"].get("commit") == "allow" and grants["optimization"].get("push") == "allow"
        if work_type == CATALOG_LABEL:
            nstate = self._load_native_state()
            if nstate is not None:
                configured_scan = (nstate.get("scan_git_authorization") or {}).get("publish")
                if configured_scan == "deny":
                    return False
            return grants["delivery"] is True
        if work_type == TESTCASE_LABEL:
            nstate = self._load_native_state()
            if nstate is not None:
                configured_test = (nstate.get("test_git_authorization") or {}).get("publish")
                if configured_test == "deny":
                    return False
            return grants["delivery"] is True
        if work_type in ("mtw:type:bug", FEATURE_LABEL):
            return grants["delivery"] is True
        return False

    def _can_merge(self, work_type, grants):
        if work_type == CI_REPAIR_LABEL:
            return grants["ci_branch"] == "auto"
        if work_type == QA_OPTIMIZATION_LABEL:
            return grants["optimization"].get("merge") == "allow"
        if work_type == CATALOG_LABEL:
            nstate = self._load_native_state()
            if nstate is not None:
                configured_scan = (nstate.get("scan_git_authorization") or {}).get("publish")
                if configured_scan == "deny":
                    return False
            return grants["merge"] is True
        if work_type == TESTCASE_LABEL:
            nstate = self._load_native_state()
            if nstate is not None:
                configured_test = (nstate.get("test_git_authorization") or {}).get("publish")
                if configured_test == "deny":
                    return False
            return grants["merge"] is True
        if work_type in ("mtw:type:bug", FEATURE_LABEL, PR_MERGE_LABEL):
            return grants["merge"] is True
        return False

    def _validate_work_type_paths(self, worktree, work_type, base, *, issue=None):
        """Enforce strict path and Git index mode/status boundaries for catalog and testcase issues."""
        if work_type not in (CATALOG_LABEL, TESTCASE_LABEL):
            return []
        import playwright_agents as pw
        _, raw_diff, _ = self.io.git(
            worktree, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--raw", "--no-renames", "-z", base, "--"
        )
        try:
            entries = pw.parse_raw_diff(raw_diff)
        except ValueError:
            if work_type == CATALOG_LABEL:
                return ["catalog_disallowed_paths"]
            if is_verify_skill_maintain_issue(issue):
                return ["verify_skill_disallowed_paths"]
            return ["testcase_disallowed_paths"]
        if not entries:
            return ["empty_staged_diff"]
        if work_type == CATALOG_LABEL:
            try:
                paths = pw.validate_raw_diff_entries(
                    entries, allow_delete=True, allow_mode_change=False, label="Featurebot catalog"
                )
            except ValueError:
                return ["catalog_disallowed_paths"]
            bad = [p for p in paths if not (p.startswith(".mtw/features/") and p.endswith(".json"))]
            return ["catalog_disallowed_paths"] if bad else []
        if work_type == TESTCASE_LABEL and is_verify_skill_maintain_issue(issue):
            try:
                paths = pw.validate_raw_diff_entries(
                    entries, allow_delete=True, allow_mode_change=True, label="Verify skill"
                )
                validate_verify_skill_paths(paths)
            except ValueError:
                return ["verify_skill_disallowed_paths"]
            return []
        pw_root, pw_dir = "", pw.DEFAULT_TEST_DIR
        nstate = self._load_native_state()
        if nstate is not None:
            tgrant = nstate.get("test_git_authorization") or {}
            tscope = (tgrant.get("scope") or {}) if isinstance(tgrant, dict) else {}
            pw_root = (
                (tscope.get("playwright_root") if isinstance(tscope, dict) else None)
                or (tgrant.get("playwright_root") if isinstance(tgrant, dict) else None)
                or ""
            )
            pw_dir = (
                (tscope.get("playwright_test_dir") if isinstance(tscope, dict) else None)
                or (tgrant.get("playwright_test_dir") if isinstance(tgrant, dict) else None)
                or pw.DEFAULT_TEST_DIR
            )
        try:
            paths = pw.validate_raw_diff_entries(
                entries, allow_delete=False, allow_mode_change=False, label="Testbot"
            )
            pw.validate_testbot_paths(paths, playwright_root=pw_root, playwright_test_dir=pw_dir)
        except ValueError:
            return ["testcase_disallowed_paths"]
        return []

    def _validate_source(self, issue, labels_set):
        work_types = {name for name in labels_set if name.startswith("mtw:type:")}
        if len(work_types) != 1 or not work_types <= WORK_TYPES:
            return None, "invalid_work_type_labels"
        wtype = next(iter(work_types))
        sources = {name for name in labels_set if name.startswith("mtw:source:")}
        if not sources <= SOURCE_TYPES.keys():
            return None, "unknown_source_label"
        if wtype == PR_MERGE_LABEL:
            ok = pr_merge_request_valid(
                issue,
                tech_lead_id=self.tech_lead,
                scope=self.scope,
                project=self.project,
                repository=self.repository,
                branch=self.branch,
            )
            return (wtype, None) if ok else (None, "invalid_pr_merge_request")
        if wtype == CI_REPAIR_LABEL:
            if labels_set & SOURCE_LABELS:
                return None, "ci_repair_has_source_label"
            if issue.get("creator_type") != "agent" or not parse_json_str(issue_meta(issue).get("mtw_ci_origin")):
                return None, "invalid_ci_repair_origin"
            return wtype, None

        # Business work items: QAbot, Issuebot, Testbot, or Verifybot strictly paired
        has_qa = QA_BUG_SOURCE_LABEL in labels_set
        has_ib = ISSUE_BUG_SOURCE_LABEL in labels_set
        has_test = TEST_BUG_SOURCE_LABEL in labels_set
        has_ver = VERIFY_BUG_SOURCE_LABEL in labels_set
        if sum((has_qa, has_ib, has_test, has_ver)) != 1:
            return None, "missing_or_conflicting_source_label"
        import external_intake
        origin_id = issue.get("creator_id")
        external = external_intake.KEY in issue_meta(issue)
        if external:
            state = self._load_native_state() or {}
            allowed = (state.get("embedded") or {}).get("issue_origin_agent_ids")
            origin_id = external_intake.signed_by(self.io.cli, issue, self.scope, self.project, allowed)
            if not has_ib or not origin_id:
                return None, "invalid_external_intake"
        elif issue.get("creator_type") != "agent" or not origin_id:
            return None, "invalid_creator_type"
        reason = source_type_blocker(next(iter(sources)), wtype)
        if reason:
            return None, reason
        try:
            creator = self.io.cli("agent", "get", origin_id)
        except RuntimeError as exc:
            err = str(exc).lower()
            is_perm = any(tok in err for tok in ("403", "forbidden", "permission", "unauthorized", "access denied"))
            meta = issue_meta(issue)
            claim = parse_json_str(meta.get("mtw_native_claim"))
            ticket = meta.get("mtw_ticket")
            ctrl_id = claim.get("control_issue") if isinstance(claim, dict) else None
            dispatcher_id = claim.get("dispatcher_agent") if isinstance(claim, dict) else None
            if (is_perm and (not external or allowed) and meta.get("mtw_native_scope") == self.scope
                    and isinstance(ticket, str) and ticket
                    and isinstance(claim, dict)
                    and claim.get("agent") == self.agent_id
                    and claim.get("role") == "verify"
                    and claim.get("ticket") == ticket
                    and isinstance(ctrl_id, str) and ctrl_id
                    and isinstance(dispatcher_id, str) and dispatcher_id):
                try:
                    ctrl = self.io.cli("issue", "get", ctrl_id)
                except (RuntimeError, OSError, subprocess.SubprocessError):
                    return None, "creator_lookup_unavailable"
                cmeta = issue_meta(ctrl)
                if (matches_control(ctrl, ctrl_id, self.project, self.scope)
                        and cmeta.get("mtw_native_scope") == self.scope
                        and cmeta.get("mtw_dispatcher_id") == dispatcher_id):
                    return wtype, None
            return None, "creator_lookup_unavailable"
        except (OSError, subprocess.SubprocessError):
            return None, "creator_lookup_unavailable"
        clines = (creator.get("instructions") or "").splitlines() if isinstance(creator, dict) else []
        if has_qa:
            if "MTW_NATIVE_WORKER 1" not in clines or not matches_scope(self.scope_cfg, creator, "qa"):
                return None, "qabot_creator_scope_mismatch"
        elif has_ib:
            if "MTW_NATIVE_ISSUEBOT 1" not in clines or not matches_scope(self.scope_cfg, creator, "issue"):
                return None, "issuebot_creator_scope_mismatch"
        elif has_test:
            if ("MTW_NATIVE_TESTCASEBOT 1" not in clines and "MTW_NATIVE_TESTBOT 1" not in clines) or not (
                matches_scope(self.scope_cfg, creator, "testcase") or matches_scope(self.scope_cfg, creator, "test")
            ):
                return None, "testbot_creator_scope_mismatch"
        else:
            if "MTW_NATIVE_WORKER 1" not in clines or not matches_scope(self.scope_cfg, creator, "verify"):
                return None, "verifybot_creator_scope_mismatch"
        return wtype, None

    def _reads(self, **jobs):
        """Overlap independent live CLI reads, keeping custom transports ordered."""
        if self.runtime_home and isinstance(self.io, VerifyIO) and self.io._cli is None:
            return multica_api.parallel_reads(jobs)
        return {key: read() for key, read in jobs.items()}

    def _contended(self, claim, runs, history=None):
        if not isinstance(runs, list):
            return "other_agent_run_active"
        if not runs:
            return None
        if len(runs) > 1 or not isinstance(runs[0], dict):
            return "other_agent_run_active"
        run = runs[0]
        if run.get("agent_id") != self.agent_id:
            return "other_agent_run_active"
        if claim.get("run_id") and run.get("id") != claim["run_id"]:
            attr = run.get("attribution")
            if isinstance(attr, dict) and attr.get("rerun_of_task_id"):
                return "stale_manual_rerun"
            if not run_retry_parent(run):
                return "other_agent_run_active"
            if history is None:
                history = self.io.cli("issue", "runs", self.issue_id) or []
            return None if active_claim_run(claim, runs, history) else "other_agent_run_active"
        return None

    def _load_context(self):
        snapshot = self._reads(
            issue=lambda: self.io.cli("issue", "get", self.issue_id),
            active=lambda: self.io.cli("issue", "runs", self.issue_id, "--active"),
            agent=lambda: self.io.cli("agent", "get", self.agent_id),
        )
        issue, active = snapshot["issue"], snapshot["active"]
        meta = issue_meta(issue)
        labels_set = issue_labels(issue)
        reasons = []

        if issue.get("project_id") != self.project:
            reasons.append("project_mismatch")
        if issue.get("assignee_id") != self.agent_id:
            reasons.append("assignee_mismatch")
        if issue.get("status") != "in_review":
            reasons.append(f"unexpected_status:{issue.get('status')}")
        if issue.get("blocked_count") or "mtw:need-human" in labels_set or "ai-fix" in labels_set:
            reasons.append("blocked_or_excluded")
        if meta.get("mtw_native_scope") != self.scope:
            reasons.append("scope_mismatch")

        ticket = meta.get("mtw_ticket", "")
        parsed_ticket = parse_ticket(ticket)
        if not parsed_ticket or parsed_ticket["agent"] != self.agent_id or parsed_ticket["role"] != "verify":
            reasons.append("invalid_ticket_owner")
        if ticket and ticket == meta.get("mtw_consumed"):
            reasons.append("ticket_already_consumed")
        if ticket and str(meta.get("mtw_result", "")).startswith(ticket + ":"):
            reasons.append("ticket_already_reported")
        if ticket_actions(meta, ticket):
            reasons.append("pending_human_request")

        claim = parse_json_str(meta.get("mtw_native_claim"))
        if (
            not isinstance(claim, dict)
            or claim.get("ticket") != ticket
            or claim.get("agent") != self.agent_id
            or claim.get("role") != "verify"
        ):
            reasons.append("claim_mismatch")
            claim = {}

        stages = labels_set & VERIFY_STAGES
        stage = next(iter(stages), None) if len(stages) == 1 else None
        if not stage or claim.get("stage") != stage:
            reasons.append("stage_mismatch")

        # Reuse one history for the auto-retry chain and all prior IDs.
        prior_ids = claim.get("prior_run_ids") or []
        checks = dict(source=lambda: self._validate_source(issue, labels_set))
        if prior_ids or (active and needs_claim_history(claim, active)):
            checks["history"] = lambda: self.io.cli("issue", "runs", self.issue_id)
        detail = self._reads(**checks)
        history = detail.get("history")
        contend_reason = self._contended(claim, active, history)
        if contend_reason:
            reasons.append(contend_reason)
        if prior_ids:
            runs_by_id = {r.get("id"): r for r in history or [] if isinstance(r, dict) and r.get("id")}
            for prior_id in prior_ids:
                prun = runs_by_id.get(prior_id)
                if prun and prun.get("status") not in RUN_TERMINAL:
                    reasons.append(f"prior_run_not_terminal:{prior_id}")
                    break

        work_type, src_err = detail["source"]
        if src_err:
            reasons.append(src_err)

        agent = snapshot["agent"]
        try:
            grants = self._parse_grants(agent)
            if not grants["scope_ok"]:
                reasons.append("verify_agent_scope_mismatch")
        except ValueError as exc:
            grants = {}
            reasons.append(f"invalid_grants:{exc}")

        ws_meta = parse_json_str(meta.get("mtw_issue_workspace"))
        worktree = ws_meta.get("path") if isinstance(ws_meta, dict) else None
        if stage == "mtw:verify:stage-1" and not reasons:
            blocker = stage_one_blocker(
                self.scope_cfg, labels_set, ws_meta, parse_json_str(meta.get("mtw_ci_origin")), self.io.gh,
            )
            if blocker:
                reasons.append(blocker)

        active_run = active[0].get("id") if active and not contend_reason else None
        self._report_binding = (active_run, ticket, stage, claim.get("input")) if active_run else None
        return dict(
            issue=issue,
            active_run=active_run,
            meta=meta,
            labels=labels_set,
            ticket=ticket,
            claim=claim,
            stage=stage,
            work_type=work_type,
            grants=grants,
            ws_meta=ws_meta,
            worktree=worktree,
            reasons=reasons,
        )

    def _inspect_worktree(self, worktree, *, expect_branch=None, expect_clean_unstaged=True):
        if not worktree or not Path(worktree).is_dir():
            return None, ["missing_worktree"]
        errs = []
        _, head, _ = self.io.git(worktree, "rev-parse", "HEAD")
        _, tree, _ = self.io.git(worktree, "write-tree")
        # write-tree may refresh the index. Overlap only the subsequent read-only probes.
        reads = self._reads(
            branch=lambda: self.io.git(worktree, "branch", "--show-current"),
            merge=lambda: self.io.git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False),
            diff=lambda: self.io.git(worktree, "diff", "--exit-code", "--quiet", check=False),
            unmerged=lambda: self.io.git(worktree, "ls-files", "-u"),
            untracked=lambda: self.io.git(worktree, "ls-files", "--others", "--exclude-standard"),
        )
        _, branch, _ = reads["branch"]
        rc_merge, merge_sha, _ = reads["merge"]
        merge_val = merge_sha if rc_merge == 0 and valid_sha(merge_sha) else "-"
        rc_diff, _, _ = reads["diff"]
        _, unmerged, _ = reads["unmerged"]
        _, untracked, _ = reads["untracked"]
        if expect_branch and branch != expect_branch:
            errs.append(f"branch_mismatch:{branch}!={expect_branch}")
        if expect_clean_unstaged and rc_diff != 0:
            errs.append("unstaged_changes_present")
        if unmerged:
            errs.append("unmerged_index_entries")
        if untracked:
            errs.append("untracked_files_present")
        return dict(
            path=worktree,
            branch=branch,
            head=head,
            merge=merge_val,
            tree=tree,
            unstaged_clean=(rc_diff == 0),
            unmerged_empty=(not unmerged),
            untracked_empty=(not untracked),
        ), errs

    def _fetch_branch(self, worktree, branch):
        # FETCH_HEAD is worktree-local. Never race other workers updating origin/*.
        self.io.git(worktree, "fetch", "--no-tags", "--refmap=", "origin", f"refs/heads/{branch}")

    def _check_target_drift_local(self, worktree, *, ci_mode, base, tree_or_commit, is_commit=False,
                                  is_ci_repair=False, origin_sha=None, skip_fetch=False):
        """Read-only fetch + ancestor + merge-tree preflight."""
        if not skip_fetch:
            self._fetch_branch(worktree, self.branch)
        _, fetch_head, _ = self.io.git(worktree, "rev-parse", "FETCH_HEAD")
        rc_anc, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", base, fetch_head, check=False)
        base_is_anc = (rc_anc == 0) if rc_anc in (0, 1) else None
        if base_is_anc and is_ci_repair and origin_sha and origin_sha != base:
            rc_orig, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", origin_sha, base, check=False)
            if rc_orig != 0:
                base_is_anc = False if rc_orig == 1 else None
        same_base = (fetch_head == base)
        clean_merge = None
        if base_is_anc and not same_base and ci_mode in ("configured", "verify-only"):
            if is_commit:
                rc_mt, _, _ = self.io.git(worktree, "merge-tree", "--write-tree", fetch_head, tree_or_commit, check=False)
            else:
                rc_mt, _, _ = self.io.git(
                    worktree, "merge-tree", "--write-tree", "--merge-base", base, fetch_head, tree_or_commit, check=False
                )
            if rc_mt == 0:
                clean_merge = True
            elif rc_mt == 1:
                clean_merge = False
            else:
                clean_merge = None
        action = base_drift_action(
            ci_mode,
            same_base=same_base,
            base_is_ancestor=base_is_anc,
            clean_merge=clean_merge,
            is_ci_repair=is_ci_repair,
        )
        if (base_is_anc is None or not valid_sha(fetch_head) or
                (base_is_anc and not same_base and ci_mode in ("configured", "verify-only") and clean_merge is None)):
            # A Git command error is neither a conflict nor a proven history rewrite.
            action = "retry"
        return dict(
            action=action,
            fetch_head=fetch_head,
            base=base,
            same_base=same_base,
            base_is_ancestor=base_is_anc,
            clean_merge=clean_merge,
        )

    def _current_assignment(self, ctx, *, require_active=False):
        """Recheck the original assignment after slow Git or CI reads, before writing."""
        claim, ticket, meta = ctx["claim"], ctx["ticket"], ctx["meta"]
        with multica_api.uncached_reads():
            snapshot = self._reads(
                active=lambda: self.io.cli("issue", "runs", self.issue_id, "--active"),
                issue=lambda: self.io.cli("issue", "get", self.issue_id),
            )
        runs, fresh = snapshot["active"], snapshot["issue"]
        if ctx.get("active_run") and (not isinstance(runs, list) or len(runs) != 1
                or not isinstance(runs[0], dict) or runs[0].get("id") != ctx["active_run"]):
            return None
        if require_active or claim.get("run_id") or claim.get("state") == "prepared":
            history = self.io.cli("issue", "runs", self.issue_id) if needs_claim_history(claim, runs) else None
            if not active_claim_run(claim, runs, history):
                return None
        elif self._contended(claim, runs):
            return None
        current = issue_meta(fresh)
        fields = ("mtw_native_claim", "mtw_issue_workspace", "mtw_ci_origin", "mtw_candidate",
                  "mtw_reviewed", "mtw_review_input", "mtw_tested", "mtw_published", "mtw_pr", "mtw_remote",
                  "mtw_delivery_predecessor", "mtw_delivery_resumed", "mtw_differential")
        if ctx["stage"] == stage2.STAGE:
            fields += ("mtw_merged", "mtw_native_preflight", "mtw_human_action", "mtw_native_handoff")
        if (fresh.get("id") != self.issue_id or fresh.get("assignee_id") != self.agent_id
                or fresh.get("project_id") != self.project or fresh.get("status") != "in_review"
                or fresh.get("blocked_count") or issue_labels(fresh) != ctx["labels"]
                or current.get("mtw_native_scope") != self.scope or current.get("mtw_ticket") != ticket
                or ticket_actions(current, ticket)
                or current.get("mtw_consumed") == ticket
                or str(current.get("mtw_result", "")).startswith(ticket + ":")
                or (require_active and current.get("mtw_native_preflight") != meta.get("mtw_native_preflight"))
                or any(current.get(k) != meta.get(k) for k in fields)):
            return None
        return fresh

    def _write_preflight(self, ctx, status, reasons, **details):
        if not self._current_assignment(ctx):
            return False
        payload = compact_json(dict(
            ticket=ctx["ticket"],
            agent=self.agent_id,
            run=ctx.get("active_run"),
            checked_at=self.io.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            status=status,
            reasons=list(reasons), **details,
        ))
        self._set_meta(self.issue_id, "mtw_native_preflight", payload, ticket=ctx["ticket"])
        return True

    # ------------------------------------------------------------------
    # Action: preflight
    # ------------------------------------------------------------------
    def _task_recipes(self, ctx, candidate, target):
        from verify_recipes import select
        import project_policy
        if not candidate:
            return []
        if ((self.repository, self.branch) != project_policy.LIVE_DOKI and not project_policy.enabled(
                ctx["worktree"], candidate["base"], self.repository, self.branch, "verify_recipes")):
            return []
        paths = self._stage2_paths(ctx["worktree"], candidate["base"], candidate["tree"]) if ctx["stage"] == "mtw:verify:stage-1" else ()
        return [dict(recipe, ticket=ctx["ticket"], candidate=candidate["raw"],
                     target=target["head"], tree=target["tree"])
                for recipe in select(self.repository, self.branch, ctx["issue"], ctx["stage"], candidate, paths=paths,
                                     repo=ctx["worktree"])]

    def preflight(self, *, auto_report=False):
        ctx = self._load_context()
        reasons = list(ctx["reasons"])
        meta = ctx["meta"]
        claim = ctx["claim"]
        stage = ctx["stage"]
        snapshot = None
        drift = None
        outcome = "ready"
        transient_error = None
        observed = execution_registry.preflight(ctx["issue"]) if not reasons else None
        if not reasons and execution_registry.can_observe(claim):
            capabilities = observed["capabilities"] if observed else execution_environment.local_capabilities()
            execution_registry.observe(self.io.cli, ctx["issue"], claim, capabilities, reads=self._reads)
        if observed and observed["missing"]:
            reasons.extend("execution_environment:" + gap for gap in observed["missing"])

        if not reasons and stage in ("mtw:verify:stage-1", "mtw:verify:deliver"):
            if not self._can_commit_push(ctx["work_type"], ctx["grants"]):
                reasons.append("missing_delivery_authorization")
            expected_branch = (ctx["ws_meta"] or {}).get("branch")
            snapshot, wt_errs = self._inspect_worktree(ctx["worktree"], expect_branch=expected_branch)
            reasons.extend(wt_errs)
            if stage == "mtw:verify:stage-1":
                reviewed = meta.get("mtw_reviewed", "")
                cand = parse_candidate(meta.get("mtw_candidate", ""))
                allow_skip = ctx["work_type"] == CATALOG_LABEL
                review_prefix = reviewed.split(":", 1)[0] if reviewed else ""
                review_ticket_ok = bool(parse_ticket(review_prefix)) or (allow_skip and review_prefix == "skip-review")
                if not reviewed or reviewed != meta.get("mtw_review_input") or reviewed != claim.get("input") or not review_ticket_ok:
                    reasons.append("review_chain_mismatch")
                if not cand or not reviewed.endswith(":" + cand["raw"]):
                    reasons.append("candidate_chain_mismatch")
                elif snapshot and (
                    snapshot["head"] != cand["head"]
                    or snapshot["merge"] != cand["merge"]
                    or snapshot["tree"] != cand["tree"]
                ):
                    reasons.append("worktree_snapshot_mismatch")
                elif snapshot and not reasons:
                    reasons.extend(self._validate_work_type_paths(ctx["worktree"], ctx["work_type"], cand["base"], issue=ctx["issue"]))
                if snapshot and not reasons:
                    try:
                        origin_sha = (parse_json_str(meta.get("mtw_ci_origin")) or {}).get("sha") if ctx["work_type"] == CI_REPAIR_LABEL else None
                        drift = self._check_target_drift_local(
                            ctx["worktree"],
                            ci_mode=claim.get("ci_mode"),
                            base=cand["base"],
                            tree_or_commit=cand["tree"],
                            is_commit=False,
                            is_ci_repair=(ctx["work_type"] == CI_REPAIR_LABEL),
                            origin_sha=origin_sha,
                        )
                    except RuntimeError as exc:
                        if not _is_transient_network_error(exc):
                            raise
                        transient_error = "transient_network_error"
                        outcome = "retry"
                    else:
                        if drift["action"] != "ok":
                            outcome = drift["action"]
            else:
                tested = parse_tested(meta.get("mtw_tested", ""), allow_skip_review=(ctx["work_type"] == CATALOG_LABEL))
                if (
                    not tested
                    or tested["raw"] != claim.get("input")
                    or meta.get("mtw_reviewed") != tested["review_chain"]
                    or meta.get("mtw_review_input") != tested["review_chain"]
                ):
                    reasons.append("tested_chain_mismatch")
                elif not ctx["grants"].get("is_deliver_agent") and parse_ticket(tested["verify_ticket"])["agent"] != self.agent_id:
                    reasons.append("stage1_verify_agent_mismatch")
                elif snapshot and not reasons:
                    cand = tested["candidate"]
                    existing_deliv = meta.get("mtw_delivery", "")
                    dparts = existing_deliv.split(":") if existing_deliv else []
                    reusable_deliv = (
                        len(dparts) == 3
                        and dparts[1] == tested["verify_ticket"]
                        and valid_sha(dparts[2])
                        and snapshot["head"] == dparts[2]
                        and snapshot["merge"] == "-"
                        and snapshot["tree"] == cand["tree"]
                    )
                    if not reusable_deliv and (
                        snapshot["head"] != cand["head"]
                        or snapshot["merge"] != cand["merge"]
                        or snapshot["tree"] != cand["tree"]
                    ):
                        reasons.append("worktree_snapshot_mismatch")
                    else:
                        try:
                            origin_sha = (parse_json_str(meta.get("mtw_ci_origin")) or {}).get("sha") if ctx["work_type"] == CI_REPAIR_LABEL else None
                            drift = self._check_target_drift_local(
                                ctx["worktree"],
                                ci_mode=claim.get("ci_mode"),
                                base=cand["base"],
                                tree_or_commit=dparts[2] if reusable_deliv else cand["tree"],
                                is_commit=reusable_deliv,
                                is_ci_repair=(ctx["work_type"] == CI_REPAIR_LABEL),
                                origin_sha=origin_sha,
                            )
                        except RuntimeError as exc:
                            if not _is_transient_network_error(exc):
                                raise
                            transient_error = "transient_network_error"
                            outcome = "retry"
                        else:
                            if drift["action"] != "ok":
                                outcome = drift["action"]

        if self._is_retryable_reasons(reasons):
            outcome = "retry"
        elif reasons:
            outcome = "human"
        pf_status = "blocked" if (reasons or transient_error or outcome == "retry") else "ready"
        pf_reasons = [*reasons, "transient_network_error"] if transient_error else list(reasons)
        if outcome == "retry" and not pf_reasons:
            pf_reasons.append("git_comparison_unavailable")
        unsafe_mutation_reasons = {
            "project_mismatch",
            "assignee_mismatch",
            "invalid_ticket_owner",
            "ticket_already_consumed",
            "ticket_already_reported",
            "pending_human_request",
            "scope_mismatch",
            "other_agent_run_active",
            "stale_manual_rerun",
            "blocked_or_excluded",
            "claim_mismatch",
            "stage_mismatch",
            "verify_agent_scope_mismatch",
        }
        can_mutate = bool(ctx["ticket"]) and not any(
            r in unsafe_mutation_reasons or r.startswith("prior_run_not_terminal:")
            for r in reasons
        )
        if can_mutate:
            if not self._write_preflight(ctx, pf_status, pf_reasons,
                                         **({"execution_environment": observed} if observed else {})):
                return dict(action="preflight", status="blocked", outcome="human",
                            reasons=[*pf_reasons, "ownership_changed"])
            if auto_report and (reasons or transient_error or outcome in ("outdated", "human", "retry")):
                action = "access" if "missing_delivery_authorization" in reasons else None
                self._report_result(ctx["ticket"], outcome, action=action)

        discussion = {}
        verify_skill = None
        task_recipes = None
        failure_protocol = None
        if stage == "mtw:verify:stage-1" and pf_status == "ready" and outcome == "ready":
            failure_protocol = FAILURE_PROTOCOL
            task_recipes = self._task_recipes(ctx, parse_candidate(meta.get("mtw_candidate")), snapshot)
            verify_skill = discover_for_verify(ctx["worktree"]) if ctx.get("worktree") else None
            from worker_context import worker_discussion, recovery_hint
            discussion = worker_discussion(self.io.cli, ctx["issue"], claim, reads=self._reads)
            discussion.update(recovery_hint(claim, meta))
            candidate = parse_candidate(meta.get("mtw_candidate"))
            discussion.update(offline_supplement(self.repository, self.branch, claim, meta,
                                                  repo=ctx.get("worktree"), base=(candidate or {}).get("base")))
            import work_handoff
            discussion.update(work_handoff.context(ctx["issue"]))
            discussion.update(work_handoff.guidance("verify"))

        return dict(
            action="preflight",
            status=pf_status,
            outcome=outcome,
            stage=stage,
            ticket=ctx["ticket"],
            work_type=ctx["work_type"],
            worktree=ctx["worktree"],
            snapshot=snapshot,
            drift=drift,
            grants=ctx["grants"],
            reasons=pf_reasons,
            **(differential.hint(ctx, parse_candidate(meta.get("mtw_candidate")))
               if stage == "mtw:verify:stage-1" and pf_status == "ready" else {}),
            **(dict(task_recipes=task_recipes) if task_recipes is not None else {}),
            **(dict(pytest_supplement_guidance=PYTEST_SUPPLEMENT_GUIDANCE) if task_recipes is not None else {}),
            **(dict(failure_protocol=failure_protocol, acceptance_retry=ACCEPTANCE_RETRY,
                    baseline_report_format=baseline_regression.REPORT_FORMAT) if failure_protocol else {}),
            **discussion,
            **(dict(verify_skill=verify_skill) if verify_skill is not None else {}),
            **(dict(error=transient_error) if transient_error else {}),
            **(_stale_ownership_extra(pf_reasons) if not can_mutate else {}),
        )

    # ------------------------------------------------------------------
    # Action: run-checks
    # ------------------------------------------------------------------
    def _verify_parent_failures(self, worktree, ev_dir, parent_sha, failed_rows, *, setup_rows=()):
        """Run failed stage-2 commands (after any required dependency setup) on merged^1 in an isolated worktree."""
        try:
            if resolve_evidence_dir(ev_dir, worktree) != ev_dir:
                return False, []
            # Never adopt or remove an existing worktree under the evidence directory.
            parent_wt = Path(tempfile.mkdtemp(prefix="_parent_baseline-", dir=ev_dir))
            original = parent_wt.stat()
        except (OSError, ValueError):
            return False, []

        def still_owned():
            try:
                current = parent_wt.stat()
                return (parent_wt.resolve() == parent_wt
                        and (original.st_dev, original.st_ino) == (current.st_dev, current.st_ino))
            except (OSError, RuntimeError):
                return False

        added = False
        logs = []
        try:
            if not still_owned():
                return False, []
            rc_add, _, _ = self.io.git(worktree, "worktree", "add", "--detach", str(parent_wt), parent_sha, check=False)
            added = rc_add == 0
            if not added:
                return False, []
            # A later lane may install its dependencies after an earlier failure.
            setup_indices = {row["index"] for row in setup_rows}
            for row in sorted([*setup_rows, *failed_rows], key=lambda r: r["index"]):
                if not still_owned():
                    return False, logs
                setup = row["index"] in setup_indices
                kind = "setup" if setup else "check"
                plog = ev_dir / f"{row['index']:02d}-parent-{kind}.log"
                if not setup:
                    logs.append(str(plog))
                try:
                    rc, _, _ = self.io.run_cmd(str(parent_wt), row["command"], str(plog), timeout=3600)
                except (OSError, subprocess.TimeoutExpired):
                    return False, logs
                if setup:
                    if rc != 0:
                        return False, logs
                elif rc <= 0 or rc in (124, 126, 127) or rc != row.get("exit_code", rc):
                    return False, logs
            return still_owned(), logs
        finally:
            if still_owned():
                if added:
                    rc_rm, _, _ = self.io.git(worktree, "worktree", "remove", "--force", str(parent_wt), check=False)
                    if rc_rm != 0 and still_owned():
                        time.sleep(0.15)
                        if still_owned():
                            self.io.git(worktree, "worktree", "remove", "--force", str(parent_wt), check=False)
                else:
                    try:
                        parent_wt.rmdir()
                    except OSError:
                        pass  # Preserve a partial checkout for inspection.

    def run_checks(self, *, checks_file, evidence_dir, base_sha=None, scope_by_diff=False,
                   allow_upstream_baseline=False, auto_report=False):
        ctx = self._load_context()
        if ctx["reasons"]:
            return dict(action="run-checks", ok=False, reasons=ctx["reasons"])
        worktree = ctx["worktree"]
        if not worktree or not Path(worktree).is_dir():
            return dict(action="run-checks", ok=False, reasons=["missing_worktree"])

        stage_one = ctx["stage"] == "mtw:verify:stage-1"
        if not stage_one and (ctx["stage"] != "mtw:verify:stage-2" or scope_by_diff or base_sha):
            return dict(action="run-checks", ok=False, reasons=["invalid_check_scope"])
        try:
            ev_base = resolve_evidence_dir(evidence_dir, worktree)
        except ValueError as exc:
            return dict(action="run-checks", ok=False, reasons=[str(exc)])
        path = Path(checks_file).absolute()
        if self.runtime_home and (path != Path(self.runtime_home) / "checks.json" or path.resolve() != path):
            return dict(action="run-checks", ok=False, reasons=["untrusted_checks_file"])
        fingerprint = _file_hash(path)
        spec = load_checks_spec(path)
        if spec["executor"] != "host":
            return dict(action="run-checks", ok=False, reasons=["non_host_executor_unsupported"])

        stage_one_cand = parse_candidate(ctx["meta"].get("mtw_candidate", "")) if stage_one else None
        changed_paths = None
        if scope_by_diff and spec.get("scoped_commands"):
            cand = stage_one_cand
            if not cand or (base_sha is not None and base_sha != cand["base"]):
                return dict(action="run-checks", ok=False, reasons=["invalid_check_base"])
            _, diff_out, _ = self.io.git(worktree, "diff", "--cached", "--name-only", "-z", "--no-renames",
                                         cand["base"], "--")
            changed_paths = [path for path in diff_out.split("\0") if path]

        nstate = self._load_native_state()
        if ctx["work_type"] == CATALOG_LABEL:
            configured_scan = ((nstate.get("scan_git_authorization") or {}).get("publish")) if nstate is not None else None
            if configured_scan == "deny":
                return dict(action="run-checks", ok=False, reasons=["catalog_publish_denied"])
            cat_path = ".mtw/features/index.json"
            if stage_one:
                cand = stage_one_cand
                if not cand:
                    return dict(action="run-checks", ok=False, reasons=["invalid_check_base"])
                path_errs = self._validate_work_type_paths(worktree, CATALOG_LABEL, cand["base"])
                if path_errs:
                    return dict(action="run-checks", ok=False, reasons=path_errs)
                if changed_paths is None:
                    _, diff_out, _ = self.io.git(worktree, "diff", "--cached", "--name-only", "-z", "--no-renames",
                                                 cand["base"], "--")
                    changed_paths = [p for p in diff_out.split("\0") if p]
                if cat_path not in changed_paths and f".mtw/features/{self.scope}.json" in changed_paths:
                    cat_path = f".mtw/features/{self.scope}.json"
                cat_file = Path(worktree) / cat_path
                try:
                    raw_cat = json.loads(cat_file.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    return dict(action="run-checks", ok=False, reasons=["invalid_catalog_json"])
                if configured_scan in ("allow", "split"):
                    cat_mode = configured_scan
                else:
                    cat_mode = "split" if raw_cat.get("format") == "mtw-features-v2" else "allow"
                commands = [
                    ["git", "diff", "--cached", "--check"],
                    [
                        sys.executable,
                        str(Path(__file__).resolve().parent / "feature_catalog.py"),
                        "--repo", str(worktree),
                        "--workspace", self.workspace,
                        "--project", self.project,
                        "--repository", self.repository,
                        "--branch", self.branch,
                        "--path", cat_path,
                        "--mode", cat_mode,
                        "--base", cand["base"],
                        "--issue-worktree",
                    ],
                ]
            else:
                if not (Path(worktree) / cat_path).is_file() and (Path(worktree) / f".mtw/features/{self.scope}.json").is_file():
                    cat_path = f".mtw/features/{self.scope}.json"
                cat_file = Path(worktree) / cat_path
                try:
                    raw_cat = json.loads(cat_file.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError):
                    return dict(action="run-checks", ok=False, reasons=["invalid_catalog_json"])
                cat_mode = "split" if raw_cat.get("format") == "mtw-features-v2" else "allow"
                if configured_scan == "allow" and cat_mode != "allow":
                    return dict(action="run-checks", ok=False, reasons=["invalid_catalog_json"])
                cat_head = str(raw_cat.get("head") or "")
                commands = [
                    [
                        sys.executable,
                        str(Path(__file__).resolve().parent / "feature_catalog.py"),
                        "--repo", str(worktree),
                        "--workspace", self.workspace,
                        "--project", self.project,
                        "--repository", self.repository,
                        "--branch", self.branch,
                        "--path", cat_path,
                        "--mode", cat_mode,
                        "--base", cat_head or "0" * 40,
                        "--validate-head",
                    ],
                ]
        elif ctx["work_type"] == TESTCASE_LABEL and is_verify_skill_maintain_issue(ctx["issue"]):
            if stage_one:
                if nstate is not None:
                    configured_test = (nstate.get("test_git_authorization") or {}).get("publish")
                    if configured_test == "deny":
                        return dict(action="run-checks", ok=False, reasons=["testcase_publish_denied"])
                cand = parse_candidate(ctx["meta"].get("mtw_candidate", ""))
                if not cand:
                    return dict(action="run-checks", ok=False, reasons=["invalid_check_base"])
                path_errs = self._validate_work_type_paths(worktree, TESTCASE_LABEL, cand["base"], issue=ctx["issue"])
                if path_errs:
                    return dict(action="run-checks", ok=False, reasons=path_errs)
                commands = [
                    ["git", "diff", "--cached", "--check"],
                    [
                        sys.executable,
                        str(Path(__file__).resolve().parent / "verify_skill.py"),
                        "validate",
                        "--repo-dir", str(worktree),
                        "--strict",
                    ],
                ]
            else:
                commands = [
                    [
                        sys.executable,
                        str(Path(__file__).resolve().parent / "verify_skill.py"),
                        "validate",
                        "--repo-dir", str(worktree),
                        "--strict",
                    ],
                ]
        else:
            if stage_one and ctx["work_type"] == TESTCASE_LABEL:
                if nstate is not None:
                    configured_test = (nstate.get("test_git_authorization") or {}).get("publish")
                    if configured_test == "deny":
                        return dict(action="run-checks", ok=False, reasons=["testcase_publish_denied"])
                cand = stage_one_cand
                if not cand:
                    return dict(action="run-checks", ok=False, reasons=["invalid_check_base"])
                path_errs = self._validate_work_type_paths(worktree, TESTCASE_LABEL, cand["base"], issue=ctx["issue"])
                if path_errs:
                    return dict(action="run-checks", ok=False, reasons=path_errs)
            if self.runtime_home:
                revision = (stage_one_cand or {}).get("base") if stage_one else self.io.git(worktree, "rev-parse", "HEAD")[1].strip()
                if revision:
                    try:
                        spec = project_checks.at_revision(spec, worktree, revision,
                                                          repository=self.repository, branch=self.branch)
                    except (OSError, ValueError, subprocess.SubprocessError):
                        return dict(action="run-checks", ok=False, reasons=["invalid_or_unapproved_project_checks"])
            commands = select_commands_for_paths(spec, changed_paths)
            if spec.get("diff_whitespace_check") and ctx["stage"] == "mtw:verify:stage-1":
                ws_cmd = ["git", "diff", "--cached", "--check"]
                if ws_cmd not in commands:
                    commands = [ws_cmd, *commands]

        receipt = Receipt(self, ctx)
        previous = []
        if stage_one:
            receipt.reset()  # A failed or interrupted fresh attempt invalidates earlier success.
        before, before_errors = self._inspect_worktree(worktree, expect_clean_unstaged=bool(self.runtime_home))
        if stage_one:
            ev_dir = ev_base
            if before_errors:
                return dict(action="run-checks", ok=False, reasons=before_errors)
            if (
                not stage_one_cand
                or not before
                or before["head"] != stage_one_cand["head"]
                or before["merge"] != stage_one_cand["merge"]
                or before["tree"] != stage_one_cand["tree"]
            ):
                return dict(action="run-checks", ok=False, reasons=["worktree_snapshot_mismatch"])
            targets = []
        else:
            preflight = self._checked_stage2_plan(ctx, stage2.publication(ctx))
            targets = preflight["targets"] if preflight else []
            if before and len(targets) == 2 and before["head"] == targets[1]:
                previous = receipt.read(expected_spec=path, expected_hash=fingerprint)
            if before_errors:
                if (before and len(targets) == 2 and before["head"] == targets[1]
                        and previous and previous[0]["head"] == targets[0]):
                    # Keep Target 1's validated proof; drop any older Target 2 pass.
                    receipt.retain(path, fingerprint, previous[:1])
                else:
                    receipt.reset()
                return dict(action="run-checks", ok=False, reasons=before_errors)
            if (not targets or not stage2.clean_target(
                    before, targets, self.io.git(worktree, "rev-parse", "HEAD^{tree}")[1])):
                return dict(action="run-checks", ok=False, reasons=["invalid_stage2_checkout"])
            try:
                ev_dir = resolve_evidence_dir(ev_base / before["head"], worktree)
            except ValueError as exc:
                return dict(action="run-checks", ok=False, reasons=[str(exc)])
            if before["head"] == targets[0]:
                previous = []
                receipt.reset()  # Re-running Target 1 invalidates all prior target receipts for this ticket.
            else:
                if len(targets) == 2 and before["head"] == targets[1] and previous and previous[0]["head"] == targets[0]:
                    # Keep Target 1's validated proof when running or retrying Target 2; drop any prior Target 2 pass.
                    previous = previous[:1]
                if [r["head"] for r in previous] + [before["head"]] != targets[:len(previous)+1]:
                    return dict(action="run-checks", ok=False, reasons=["unexpected_stage2_target"])
                if not stage2.replays_complete(self, previous):
                    return dict(action="run-checks", ok=False, reasons=["missing_stage2_replay"])
                receipt.retain(path, fingerprint, previous)
        try:
            ev_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return dict(action="run-checks", ok=False, reasons=["invalid_evidence_dir"])
        cache = None
        parallel = False
        plan = None
        npm_idx = None
        if self.runtime_home:
            from check_runtime import NPM_CI, execute, stage_one_cache, stage_two_cache, supported
            plan = project_checks.parallel_indices(commands, spec.get("lanes"))
            parallel = bool(plan) if spec.get("project") else supported(self.repo, commands)
            installer = spec["lanes"]["frontend"][0] if spec.get("cache") else NPM_CI
            npm_idx = next((idx for idx, cmd in enumerate(commands, 1) if cmd == installer), None)
            if stage_one:
                cache = stage_one_cache(self, ctx, before, spec, commands)
            else:
                cache = stage_two_cache(
                    self, ctx, before, spec, commands,
                    is_merged_target=(before["head"] == targets[0]),
                )

        def run_one(idx, cmd):
            log_file = ev_dir / f"{idx:02d}-check.log"
            if npm_idx is not None and idx == npm_idx and cache and cache.npm_ready():
                log_file.write_text("Reused dependencies after integrity check\n", encoding="utf8")
                return dict(index=idx, command=cmd, exit_code=0, passed=True, duration_seconds=0,
                            log_file=str(log_file), tail=[], reused="npm")
            if npm_idx is not None and idx == npm_idx and cache:
                cache.invalidate("npm.json")
            try:
                with gate_policy(spec if self.runtime_home else None):
                    rc, elapsed, tail = self.io.run_cmd(worktree, cmd, str(log_file), timeout=3600)
            except subprocess.TimeoutExpired:
                return dict(index=idx, command=cmd, exit_code=124, passed=False, duration_seconds=3600,
                            log_file=str(log_file), tail=[], timed_out=True)
            passed = (rc == 0)
            if passed and cache and npm_idx is not None and idx == npm_idx:
                cache.remember_npm()
            return dict(
                index=idx,
                command=cmd,
                exit_code=rc,
                passed=passed,
                duration_seconds=elapsed,
                log_file=str(log_file),
                **({"retryable_setup": True} if not passed and transient_install(cmd, log_file) else {}),
                tail=tail if not passed else tail.splitlines()[-3:] if tail else [],
            )

        results = cache.restore() if cache else None
        resumed = bool(results)
        if not results:
            if cache:
                cache.invalidate("checks.json")
            if parallel:
                results = execute(commands, run_one, plan=plan)
            else:
                results = []
                for idx, cmd in enumerate(commands, 1):
                    results.append(run_one(idx, cmd))
                    if results[-1].get("retryable_setup"):
                        break
        failures = [row for row in results if not row["passed"]]
        all_passed = bool(results) and not failures and len(results) == len(commands)
        after, after_errs = self._inspect_worktree(worktree, expect_clean_unstaged=True)
        tree_unchanged = bool(before and after and before["tree"] == after["tree"] and before["head"] == after["head"])
        if (self.runtime_home or not stage_one) and (not after or not before or before["branch"] != after["branch"]
                                  or before["merge"] != after["merge"]):
            tree_unchanged = False
        upstream_failed = None
        upstream_baseline_matched = None
        parent_check_logs = []
        retry = {}
        if failures and tree_unchanged and not after_errs and all(r.get("retryable_setup") for r in failures):
            retry = dict(outcome="retry", reasons=["dependency_download_unavailable"], reported=False)
            if (auto_report and self.runtime_home and _file_hash(path) == fingerprint
                    and self._current_assignment(ctx, require_active=True)):
                retry["reported"] = bool(self.report_failure(ctx["ticket"], "retry").get("ok"))
        if (not stage_one and allow_upstream_baseline and failures and tree_unchanged and not after_errs
                and len(results) == len(commands) and not any(r.get("retryable_setup") or r.get("timed_out") for r in failures)):
            pf_doc = parse_json_str(ctx["meta"].get("mtw_native_preflight")) or {}
            parent_sha = pf_doc.get("parent") if isinstance(pf_doc, dict) else None
            if valid_sha(parent_sha):
                last_failed_idx = max(r["index"] for r in failures)
                setup_rows = [
                    r for r in results
                    if r["passed"] and r["index"] < last_failed_idx
                    and (r["index"] == npm_idx or _is_dependency_setup(r["command"]))
                ]
                with gate_policy(spec if self.runtime_home else None):
                    matched, parent_check_logs = self._verify_parent_failures(
                        worktree, ev_dir, parent_sha, failures, setup_rows=setup_rows,
                    )
                upstream_baseline_matched = matched
                if matched:
                    upstream_failed = [r["command"] for r in failures]
        checks_accepted = all_passed or bool(upstream_failed)
        if checks_accepted and tree_unchanged and not after_errs:
            fresh = self._current_assignment(ctx)
            if not fresh or issue_meta(fresh).get("mtw_native_preflight") != ctx["meta"].get("mtw_native_preflight"):
                after_errs.append("ownership_changed")
            elif len(results) != len(commands) or [r["command"] for r in results] != commands:
                after_errs.append("incomplete_checks")
            else:
                logs = receipt.record(path, fingerprint, previous, after, results, upstream_failed=upstream_failed,
                                      expected_logs=cache.restored_logs if resumed else None)
                if all_passed and cache and (not resumed or cache.mode == "stage2_merged"):
                    cache.record(results, receipt_logs=logs)
        return dict(
            action="run-checks",
            **retry,
            ok=checks_accepted and tree_unchanged and not after_errs,
            all_passed=all_passed,
            passed_count=sum(1 for r in results if r["passed"]),
            failed_count=sum(1 for r in results if not r["passed"]),
            changed_paths=changed_paths,
            **(dict(parallel=parallel, resumed=resumed) if self.runtime_home else {}),
            **(dict(upstream_baseline_matched=upstream_baseline_matched,
                    upstream_failed_commands=upstream_failed,
                    parent_check_logs=parent_check_logs) if upstream_baseline_matched is not None else {}),
            tree_unchanged=tree_unchanged,
            workspace_errors=after_errs,
            results=results,
        )

    def _load_comment_file(self, comment_file, worktree):
        if comment_file is None:
            return None
        raw = Path(comment_file)
        if raw.is_symlink():
            raise ValueError("unsafe_comment_file")
        source = raw.resolve(strict=True)
        if worktree and source.is_relative_to(Path(worktree).resolve()):
            raise ValueError("unsafe_comment_file")
        if not source.is_file() or source.stat().st_size > 65536:
            raise ValueError("unsafe_comment_file")
        body = source.read_text(encoding="utf-8-sig").strip()
        if not body:
            raise ValueError("empty_comment_file")
        return body

    def _baseline_for_ticket(self, ticket):
        refreshed = self.io.cli("issue", "get", self.issue_id)
        row = parse_json_str(issue_meta(refreshed).get("mtw_baseline_regression"))
        return row if isinstance(row, dict) and row.get("ticket") == ticket else None

    def _post_comment(self, body, baseline_meta=None, *, claim):
        if not body:
            return False
        if isinstance(baseline_meta, dict) and baseline_meta.get("identifier") and baseline_meta.get("issue"):
            mention = f"[{baseline_meta['identifier']}](mention://issue/{baseline_meta['issue']})"
            if "{{MTW_BASELINE_ISSUE}}" in body:
                body = body.replace("{{MTW_BASELINE_ISSUE}}", mention)
            elif baseline_meta["identifier"] not in body:
                body = body + f"\n\n- 基线回归跟踪单：{mention}"
        from dispatch_runtime import post_worker_comment
        post_worker_comment(self.io.cli, self.issue_id, body, claim)
        return True

    def report_failure(self, ticket, outcome, *, comment_file=None, checklist_file=None, human_action=None):
        """Report a classified acceptance failure, including independent manual checks."""
        if human_action is not None and (outcome != "human" or human_action not in HUMAN_ACTION_CODES):
            return dict(action="report-failure", ok=False, reasons=["invalid_human_action"])
        ctx = self._load_context()
        from work_handoff import VERIFY_FAILURES
        allowed = VERIFY_FAILURES
        stage, meta = ctx["stage"], ctx["meta"]
        reasons = list(ctx["reasons"])
        comment_body = None
        checklist_value = None
        if outcome in allowed.values():
            try:
                from work_handoff import LIMIT, update
                if not checklist_file:
                    raise ValueError("missing checklist")
                body = self._load_comment_file(checklist_file, ctx.get("worktree"))
                if len(body.encode("utf-8")) > LIMIT:
                    raise ValueError("oversized checklist")
                checklist_value = update(ctx["issue"], json.loads(body), ticket, meta.get("mtw_candidate"))
            except (OSError, ValueError, TypeError, KeyError):
                reasons.append("missing_or_invalid_rework_checklist")
        elif checklist_file is not None:
            reasons.append("unexpected_rework_checklist")
        if comment_file is not None:
            try:
                comment_body = self._load_comment_file(comment_file, ctx.get("worktree"))
            except (OSError, ValueError):
                reasons.append("invalid_comment_file")
        if not ticket or ticket != ctx["ticket"]:
            reasons.append("ticket_mismatch")
        deliver_safe_retry = (
            stage == "mtw:verify:deliver"
            and outcome == "retry"
            and not str(meta.get("mtw_published", "")).startswith(f"{ticket}:")
            and not str(meta.get("mtw_delivery", "")).endswith(":prepared")
        )
        ci_safe_retry = (
            stage in ("mtw:verify:ci", PR_MERGE_STAGE)
            and outcome == "retry"
            and not str(meta.get("mtw_merge_request", "")).startswith(f"{ticket}|")
        )
        human_any_verify_stage = stage in VERIFY_STAGES and outcome == "human"
        if not (
            human_any_verify_stage
            or deliver_safe_retry
            or ci_safe_retry
            or (stage in allowed and outcome in ("human", "retry", allowed.get(stage)))
        ):
            reasons.append("invalid_failure_outcome")
        if outcome != "human":
            pf = parse_json_str(meta.get("mtw_native_preflight"))
            pf_match = (
                isinstance(pf, dict)
                and pf.get("ticket") == ticket
                and pf.get("agent") == self.agent_id
            )
            pf_ok = pf_match and (
                pf.get("status") == "ready"
                or (
                    outcome == "retry"
                    and pf.get("status") == "blocked"
                    and pf.get("reasons") == ["transient_network_error"]
                )
            )
            if not pf_ok and not deliver_safe_retry and not ci_safe_retry:
                reasons.append("missing_ready_preflight")
            field = {
                "mtw:verify:stage-1": "mtw_reviewed",
                "mtw:verify:stage-2": "mtw_published",
                "mtw:verify:deliver": "mtw_tested",
                "mtw:verify:ci": "mtw_published",
            }.get(stage)
            if field and (not meta.get(field) or meta[field] != ctx["claim"].get("input")):
                reasons.append("stage_input_mismatch")
        if not reasons:
            fresh = self._current_assignment(ctx, require_active=True)
            if not fresh:
                reasons.append("ownership_changed")
        if reasons:
            return dict(action="report-failure", ok=False, reasons=reasons)
        if checklist_value is not None:
            from work_handoff import CHECKLIST
            self._set_meta(self.issue_id, CHECKLIST, checklist_value, ticket=ticket)
            if not self._current_assignment(ctx, require_active=True):
                return dict(action="report-failure", ok=False, reasons=["ownership_changed"], stop_immediately=True)
        comment_posted = self._post_comment(comment_body, claim=ctx["claim"]) if comment_body else False
        if comment_posted and not self._current_assignment(ctx, require_active=True):
            return dict(action="report-failure", ok=False, reasons=["ownership_changed"],
                        comment_posted=True, stop_immediately=True)
        if human_action:
            self._report_result(ticket, outcome, action=human_action)
        else:
            self._publish_result(ticket, outcome, meta)
        res = dict(action="report-failure", ok=True, ticket=ticket, outcome=outcome)
        if comment_file is not None:
            res["comment_posted"] = comment_posted
        return res

    # ------------------------------------------------------------------
    # Action: deliver (100% deterministic mtw:verify:deliver)
    # ------------------------------------------------------------------
    def _personal_identity_error(self, worktree):
        return personal_identity_error(worktree, self.io.git)

    @staticmethod
    def _is_retryable_reasons(reasons):
        return bool(reasons) and all(
            r in ("ci_origin_unverified", "creator_lookup_unavailable")
            or r.startswith("execution_environment:")
            for r in reasons
        )

    def deliver(self, *, commit_message=None, pr_title=None, pr_body_file=None, pr_attribution=None, auto_comment=False):
        ctx = self._load_context()
        if ctx["reasons"] or ctx["stage"] != "mtw:verify:deliver":
            reasons = list(ctx["reasons"])
            if ctx["stage"] != "mtw:verify:deliver":
                reasons.append(f"wrong_stage:{ctx['stage']}")
            outcome = "retry" if self._is_retryable_reasons(reasons) else "human"
            if outcome == "retry" and ctx["ticket"]:
                self._report_result(ctx["ticket"], "retry")
            return dict(action="deliver", outcome=outcome, reasons=reasons, **_stale_ownership_extra(reasons))

        meta = ctx["meta"]
        claim = ctx["claim"]
        ticket = ctx["ticket"]
        worktree = ctx["worktree"]
        work_type = ctx["work_type"]

        if not self._can_commit_push(work_type, ctx["grants"]):
            if not self._write_preflight(ctx, "blocked", ["missing_delivery_authorization"]):
                return dict(action="deliver", outcome="human", reasons=["ownership_changed"])
            self._report_result(ticket, "human", action="access")
            return dict(action="deliver", outcome="human", reasons=["missing_delivery_authorization"])

        tested = parse_tested(meta.get("mtw_tested", ""), allow_skip_review=(work_type == CATALOG_LABEL))
        if (
            not tested
            or tested["raw"] != claim.get("input")
            or meta.get("mtw_reviewed") != tested["review_chain"]
            or meta.get("mtw_review_input") != tested["review_chain"]
        ):
            self._report_result(ticket, "human")
            return dict(action="deliver", outcome="human", reasons=["delivery_chain_mismatch"])

        cand = tested["candidate"]
        v_ticket = tested["verify_ticket"]
        if not ctx["grants"].get("is_deliver_agent") and parse_ticket(v_ticket)["agent"] != self.agent_id:
            self._report_result(ticket, "human")
            return dict(action="deliver", outcome="human", reasons=["stage1_verify_agent_mismatch"])

        try:
            if not isinstance(ctx["ws_meta"], dict):
                raise ValueError("Missing Issue workspace")
            expected_branch = ctx["ws_meta"]["branch"]
            names = workspace_names(ctx["issue"], ctx["ws_meta"],
                                    after_pr=regression_pr(ctx["labels"], meta, ctx["ws_meta"]))
            if expected_branch != names["branch"] or names["remote"] == self.branch:
                raise ValueError("Invalid delivery branch")
        except (KeyError, ValueError):
            self._report_result(ticket, "human")
            return dict(action="deliver", outcome="human", reasons=["invalid_issue_branch"])
        snapshot, wt_errs = self._inspect_worktree(worktree, expect_branch=expected_branch)
        if wt_errs:
            if not self._write_preflight(ctx, "blocked", wt_errs):
                return dict(action="deliver", outcome="human", reasons=["ownership_changed"])
            self._report_result(ticket, "human")
            return dict(action="deliver", outcome="human", reasons=wt_errs)

        def _commit_matches_candidate(commit_sha_val):
            _, c_tree, _ = self.io.git(worktree, "rev-parse", f"{commit_sha_val}^{{tree}}")
            if c_tree != cand["tree"]:
                return False
            if cand["merge"] == "-" and commit_sha_val == cand["head"]:
                # Pure reuse of existing HEAD commit when its tree already matches cand['tree'].
                return True
            _, p_raw, _ = self.io.git(worktree, "show", "-s", "--format=%P", commit_sha_val)
            expected_p = [cand["head"]] if cand["merge"] == "-" else [cand["head"], cand["merge"]]
            return p_raw.split() == expected_p

        # Recovery check on existing mtw_delivery
        existing_deliv = meta.get("mtw_delivery", "")
        reused_commit = None
        if existing_deliv:
            dparts = existing_deliv.split(":")
            if len(dparts) == 3 and dparts[1] == v_ticket and valid_sha(dparts[2]):
                candidate_commit = dparts[2]
                if snapshot["head"] == candidate_commit and _commit_matches_candidate(candidate_commit):
                    reused_commit = candidate_commit
                else:
                    self._report_result(ticket, "human")
                    return dict(action="deliver", outcome="human", reasons=["existing_delivery_mismatch"])
            elif len(dparts) == 3 and dparts[1] == v_ticket and dparts[2] == "prepared":
                # Local pre-push marker: recover deterministically if local commit either completed or had not run yet.
                if snapshot["merge"] == "-" and _commit_matches_candidate(snapshot["head"]) and snapshot["head"] != cand["head"]:
                    reused_commit = snapshot["head"]
                elif (
                    snapshot["head"] == cand["head"]
                    and snapshot["merge"] == cand["merge"]
                    and snapshot["tree"] == cand["tree"]
                ):
                    reused_commit = None
                else:
                    self._report_result(ticket, "human", action="delivery")
                    return dict(action="deliver", outcome="human", reasons=["ambiguous_prepared_delivery"])

        # Pre-commit target drift check
        ci_origin_sha = (parse_json_str(meta.get("mtw_ci_origin")) or {}).get("sha") if work_type == CI_REPAIR_LABEL else None
        try:
            drift = self._check_target_drift_local(
                worktree,
                ci_mode=claim.get("ci_mode"),
                base=cand["base"],
                tree_or_commit=reused_commit or cand["tree"],
                is_commit=bool(reused_commit),
                is_ci_repair=(work_type == CI_REPAIR_LABEL),
                origin_sha=ci_origin_sha,
            )
            pre_drift_at = time.monotonic()
        except RuntimeError as exc:
            if not _is_transient_network_error(exc):
                raise
            self._report_result(ticket, "retry")
            return dict(action="deliver", outcome="retry", reasons=["transient_network_error"])
        if not self._write_preflight(ctx, "ready", []):
            return dict(action="deliver", outcome="human", reasons=["ownership_changed"])
        if drift["action"] != "ok":
            self._report_result(ticket, drift["action"])
            return dict(action="deliver", outcome=drift["action"], drift=drift)

        # Commit step (or safe reuse)
        if reused_commit:
            commit_sha = reused_commit
            self._set_meta(self.issue_id, "mtw_delivery", f"{ticket}:{v_ticket}:{commit_sha}", ticket=ticket)
        else:
            if (
                snapshot["head"] != cand["head"]
                or snapshot["merge"] != cand["merge"]
                or snapshot["tree"] != cand["tree"]
            ):
                self._report_result(ticket, "human", action="workspace")
                return dict(action="deliver", outcome="human", reasons=["worktree_candidate_mismatch"])
            _, head_tree, _ = self.io.git(worktree, "rev-parse", "HEAD^{tree}")
            needs_commit = cand["merge"] != "-" or head_tree != cand["tree"]
            if needs_commit:
                error = self._personal_identity_error(worktree)
                if error:
                    if not self._write_preflight(ctx, "blocked", [error]):
                        return dict(action="deliver", outcome="human", reasons=["ownership_changed"])
                    self._report_result(ticket, "human", action="git_identity")
                    return dict(action="deliver", outcome="human", reasons=[error])
            self._set_meta(self.issue_id, "mtw_delivery", f"{ticket}:{v_ticket}:prepared", ticket=ticket)
            if not needs_commit:
                commit_sha = snapshot["head"]
            else:
                ident = ctx["issue"].get("identifier") or self.issue_id
                title = (ctx["issue"].get("title") or "fix issue").strip()
                msg = commit_message or f"fix: {title} ({ident})"
                if AUTOCLOSE_RE.search(msg):
                    msg = AUTOCLOSE_RE.sub("[ref]", msg)
                self.io.git(worktree, "commit", "-m", msg)
                _, commit_sha, _ = self.io.git(worktree, "rev-parse", "HEAD")
            _, post_errs = self._inspect_worktree(worktree, expect_branch=expected_branch)
            if not _commit_matches_candidate(commit_sha) or post_errs:
                self._report_result(ticket, "human")
                return dict(
                    action="deliver",
                    outcome="human",
                    reasons=["post_commit_verification_failed", *post_errs],
                    commit=commit_sha,
                )
            self._set_meta(self.issue_id, "mtw_delivery", f"{ticket}:{v_ticket}:{commit_sha}", ticket=ticket)

        # Pre-push re-fetch & remote branch check (retryable on transient network errors since local commit is recorded)
        try:
            post_drift = self._check_target_drift_local(
                worktree,
                ci_mode=claim.get("ci_mode"),
                base=cand["base"],
                tree_or_commit=commit_sha,
                is_commit=True,
                is_ci_repair=(work_type == CI_REPAIR_LABEL),
                origin_sha=ci_origin_sha,
                skip_fetch=(time.monotonic() - pre_drift_at < 5.0),
            )
            if post_drift["action"] != "ok":
                self._report_result(ticket, post_drift["action"])
                return dict(action="deliver", outcome=post_drift["action"], commit=commit_sha, drift=post_drift)

            rc_base_in, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", cand["base"], commit_sha, check=False)
            if rc_base_in != 0:
                self._report_result(ticket, "human")
                return dict(action="deliver", outcome="human", reasons=["base_not_in_commit"])

            remote_branch = names["remote"]
            remote_ref = f"refs/heads/{remote_branch}"
            if meta.get("mtw_delivery_predecessor") and not meta.get("mtw_published"):
                # A PR could have appeared after RSI checked the timed-out create.
                old = "fix/" + expected_branch.removeprefix("mtw/")
                old_ref = "refs/heads/" + old
                _, prior, _ = self.io.git(worktree, "ls-remote", "--heads", "origin", old_ref)
                previous = self.io.gh("pr", "list", "--repo", self.repo, "--head", old,
                                      "--state", "all", "--json", "number")
                if prior.split() != [meta["mtw_delivery_predecessor"], old_ref] or previous != []:
                    self._report_result(ticket, "human", action="pr")
                    return dict(action="deliver", outcome="human", reasons=["predecessor_changed"])
            _, ls_out, _ = self.io.git(worktree, "ls-remote", "--heads", "origin", remote_ref)
            remote_sha = ls_out.split()[0] if ls_out.strip() else "-"
            if ls_out.strip() and (not valid_sha(remote_sha) or ls_out.split() != [remote_sha, remote_ref]):
                self._report_result(ticket, "human")
                return dict(action="deliver", outcome="human", reasons=["invalid_remote_sha"])

            if remote_sha == commit_sha and not reused_commit and cand["remote"] != commit_sha:
                self._report_result(ticket, "human", action="pr")
                return dict(action="deliver", outcome="human", reasons=["unowned_remote_branch"], commit=commit_sha)
            if remote_sha != commit_sha:
                if remote_sha != cand["remote"]:
                    if remote_sha != "-" and cand["remote"] != "-":
                        self._fetch_branch(worktree, remote_branch)
                        rc_hist, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", cand["remote"], remote_sha, check=False)
                        if rc_hist != 0:
                            self._report_result(ticket, "human")
                            return dict(action="deliver", outcome="human", reasons=["remote_branch_rewritten"], commit=commit_sha)
                    self._report_result(ticket, "outdated")
                    return dict(action="deliver", outcome="outdated", reasons=["remote_branch_changed"], commit=commit_sha)
                if remote_sha != "-":
                    if not published_branch_matches(ctx["issue"], remote_branch, remote_sha):
                        self._report_result(ticket, "human", action="pr")
                        return dict(action="deliver", outcome="human", reasons=["unowned_remote_branch"], commit=commit_sha)
                    prior_pr = self.io.gh(
                        "pr", "view", meta["mtw_pr"], "--repo", self.repo,
                        "--json", "number,state,isDraft,baseRefName,headRefName,headRefOid,isCrossRepository",
                    )
                    if (not isinstance(prior_pr, dict) or str(prior_pr.get("number")) != meta["mtw_pr"]
                            or prior_pr.get("state") != "OPEN" or prior_pr.get("isCrossRepository") is not False
                            or prior_pr.get("isDraft") is not False or prior_pr.get("baseRefName") != self.branch
                            or prior_pr.get("headRefName") != remote_branch or prior_pr.get("headRefOid") != remote_sha):
                        self._report_result(ticket, "human", action="pr")
                        return dict(action="deliver", outcome="human", reasons=["rework_pr_mismatch"], commit=commit_sha)
                    self._fetch_branch(worktree, remote_branch)
                    rc_rem, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", remote_sha, commit_sha, check=False)
                    if rc_rem != 0:
                        self._report_result(ticket, "outdated")
                        return dict(action="deliver", outcome="outdated", reasons=["remote_branch_diverged"], commit=commit_sha)
                # Create only an absent ref, or fast-forward only from the ancestor checked above.
                lease = f"--force-with-lease={remote_ref}:" + ("" if remote_sha == "-" else remote_sha)
                for push_attempt in range(2):
                    if not self._current_assignment(ctx):
                        return dict(action="deliver", outcome="human", reasons=["ownership_changed"], commit=commit_sha)
                    try:
                        self.io.git(worktree, "push", lease, "origin", f"{commit_sha}:{remote_ref}")
                        break
                    except RuntimeError as push_exc:
                        if "stale info" in str(push_exc).lower():
                            self._report_result(ticket, "outdated")
                            return dict(action="deliver", outcome="outdated", reasons=["remote_branch_changed"], commit=commit_sha)
                        if push_attempt > 0 or not _is_transient_network_error(push_exc):
                            raise
                        time.sleep(2.0)
                        _, ls_after, _ = self.io.git(worktree, "ls-remote", "--heads", "origin", f"refs/heads/{remote_branch}")
                        after_sha = ls_after.split()[0] if ls_after.strip() else "-"
                        if after_sha == commit_sha:
                            break
                        if after_sha != remote_sha:
                            self._report_result(ticket, "outdated")
                            return dict(action="deliver", outcome="outdated", reasons=["remote_branch_changed"], commit=commit_sha)

            existing_prs = self.io.gh(
                "pr", "list", "--repo", self.repo, "--base", self.branch, "--head", remote_branch, "--state", "all",
                "--json", "number,state,isDraft,baseRefName,headRefName,headRefOid,isCrossRepository,url,mergeCommit",
            ) or []
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, RuntimeError) and not _is_transient_network_error(exc):
                raise
            self._report_result(ticket, "retry")
            return dict(action="deliver", outcome="retry", commit=commit_sha, reasons=["transient_network_error"])
        open_or_merged = [p for p in existing_prs if p.get("state") in ("OPEN", "MERGED")]
        if len(open_or_merged) > 1:
            self._report_result(ticket, "human", action="pr")
            return dict(action="deliver", outcome="human", reasons=["multiple_prs_for_branch"])

        ident = ctx["issue"].get("identifier") or self.issue_id
        title = pr_title or f"fix: {(ctx['issue'].get('title') or '').strip()} ({ident})"
        if AUTOCLOSE_RE.search(title):
            title = AUTOCLOSE_RE.sub("[ref]", title)
        if ident not in title:
            title = f"{title} ({ident})"
        if pr_body_file and Path(pr_body_file).is_file():
            body = Path(pr_body_file).read_text(encoding="utf-8")
        else:
            body = (
                f"## Issue\n- {ident} (`{self.issue_id}`)\n\n"
                f"## Verification Chain\n- Commit: `{commit_sha}`\n- Tree: `{cand['tree']}`\n"
                f"- Base: `{cand['base']}`\n- Review Ticket: `{tested['review_ticket']}`\n- Stage-1 Ticket: `{v_ticket}`\n"
            )
        if pr_attribution and pr_attribution not in body.splitlines():
            body = f"{body.rstrip()}\n\n{pr_attribution}\n"
        if AUTOCLOSE_RE.search(body):
            body = AUTOCLOSE_RE.sub("[ref]", body)

        try:
            if not open_or_merged:
                created_list = None
                for create_attempt in range(2):
                    try:
                        self.io.gh(
                            "pr", "create", "--repo", self.repo, "--base", self.branch, "--head", remote_branch,
                            "--title", title, "--body", body, parse_json=False,
                        )
                        break
                    except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as create_exc:
                        if create_attempt > 0 or (isinstance(create_exc, RuntimeError) and not _is_transient_network_error(create_exc)):
                            raise
                        time.sleep(2.0)
                        probe_list = self.io.gh(
                            "pr", "list", "--repo", self.repo, "--base", self.branch, "--head", remote_branch, "--state", "all",
                            "--json", "number,state",
                        ) or []
                        if any(p.get("state", "OPEN") in ("OPEN", "MERGED") for p in probe_list):
                            created_list = probe_list
                            break
                if created_list is None:
                    created_list = self.io.gh(
                        "pr", "list", "--repo", self.repo, "--base", self.branch, "--head", remote_branch, "--state", "all",
                        "--json", "number,state",
                    ) or []
                active_created = [p for p in created_list if p.get("state", "OPEN") in ("OPEN", "MERGED")]
                if len(active_created) != 1:
                    self._report_result(ticket, "human", action="pr")
                    return dict(action="deliver", outcome="human", reasons=["pr_create_readback_ambiguous"])
                pr_num = active_created[0]["number"]
            else:
                pr_num = open_or_merged[0]["number"]
                if open_or_merged[0].get("state") == "OPEN":
                    for edit_attempt in range(2):
                        try:
                            self.io.gh(
                                "pr", "edit", str(pr_num), "--repo", self.repo, "--title", title, "--body", body, parse_json=False
                            )
                            break
                        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as edit_exc:
                            if edit_attempt > 0 or (isinstance(edit_exc, RuntimeError) and not _is_transient_network_error(edit_exc)):
                                raise
                            time.sleep(2.0)

            pr = self.io.gh(
                "pr", "view", str(pr_num), "--repo", self.repo,
                "--json", "number,baseRefName,headRefName,headRefOid,isCrossRepository,state,isDraft,mergeCommit,url",
            )
            if (
                not isinstance(pr, dict)
                or pr.get("isCrossRepository")
                or pr.get("isDraft")
                or pr.get("baseRefName") != self.branch
                or pr.get("headRefName") != remote_branch
                or pr.get("headRefOid") != commit_sha
                or pr.get("state") not in ("OPEN", "MERGED")
            ):
                self._report_result(ticket, "human")
                return dict(action="deliver", outcome="human", reasons=["pr_readback_mismatch"], pr=pr)

            if pr.get("state") == "MERGED":
                merged_oid = (pr.get("mergeCommit") or {}).get("oid")
                self._fetch_branch(worktree, self.branch)
                _, tip_sha, _ = self.io.git(worktree, "rev-parse", "FETCH_HEAD")
                rc_in, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", merged_oid or "", tip_sha, check=False)
                if not valid_sha(merged_oid) or rc_in != 0:
                    self._report_result(ticket, "human")
                    return dict(action="deliver", outcome="human", reasons=["early_merge_commit_not_in_target"])
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, RuntimeError) and not _is_transient_network_error(exc):
                raise
            self._report_result(ticket, "retry")
            return dict(action="deliver", outcome="retry", commit=commit_sha, reasons=["transient_network_error"])

        published_val = f"{ticket}:{pr_num}:{commit_sha}:{tested['raw']}"
        self._set_meta(self.issue_id, "mtw_pr", str(pr_num), ticket=ticket)
        self._set_meta(self.issue_id, "mtw_remote", remote_branch, ticket=ticket)
        published_item = self._set_meta(self.issue_id, "mtw_published", published_val, ticket=ticket)
        # Only this installation can access a member's checkout. Record the exact
        # publication before waking Dispatch, never delete on an open PR.
        cleanup_status = None
        if self.runtime_home:
            from worktree_recovery import register
            cleanup_status = register(self.runtime_home, published_item)
        comment_posted = False
        if auto_comment:
            pr_ref = f"[#{pr_num}]({pr.get('url')})" if pr.get("url") else f"`#{pr_num}`"
            summary_md = (
                f"已完成 `mtw:verify:deliver` 交付（`outcome=published`）：\n\n"
                f"- **PR**：{pr_ref}（状态：`{pr.get('state')}`）\n"
                f"- **远端分支**：`{remote_branch}` → `{self.branch}`\n"
                f"- **提交 SHA**：`{commit_sha}`\n"
                f"- **票据**：`{ticket}`"
            )
            comment_posted = self._post_comment(summary_md, claim=ctx["claim"])
        self._report_result(ticket, "published")
        return dict(
            action="deliver",
            outcome="published",
            pr=pr_num,
            url=pr.get("url", ""),
            pr_state=pr.get("state"),
            commit=commit_sha,
            remote=remote_branch,
            published=published_val,
            **(dict(local_cleanup=cleanup_status) if cleanup_status else {}),
            **(dict(comment_posted=comment_posted) if auto_comment else {}),
        )

    # ------------------------------------------------------------------
    # Action: ci (100% deterministic mtw:verify:ci & mtw:merge:pending)
    # ------------------------------------------------------------------
    def _verify_control_and_slot(self, claim, pr_num, commit_sha, base_sha, ticket):
        ctrl_id = claim.get("control_issue")
        if not ctrl_id:
            return ["missing_control_issue"]
        ctrl = self.io.cli("issue", "get", ctrl_id)
        if not matches_control(ctrl, ctrl_id, self.project, self.scope):
            return ["control_identity_mismatch"]
        cmeta = issue_meta(ctrl)
        if cmeta.get("mtw_native_scope") != self.scope or cmeta.get("mtw_dispatcher_id") != claim.get("dispatcher_agent"):
            return ["control_dispatcher_mismatch"]
        if cmeta.get("mtw_native_operator_hold") or cmeta.get("mtw_native_maintenance") or cmeta.get("mtw_admin_transfer"):
            return ["control_paused_or_maintenance"]
        policy = parse_json_str(cmeta.get("mtw_native_merge_policy"))
        expected_policy = dict(
            merge_policy="auto",
            merge_role="verify",
            ci_mode=claim.get("ci_mode"),
            ci_checks=claim.get("ci_checks"),
            merge_slot=MERGE_SLOT_KEY,
            max_concurrent_merges=1,
        )
        if not isinstance(policy, dict) or any(policy.get(k) != v for k, v in expected_policy.items()):
            return ["control_merge_policy_mismatch"]
        slot = parse_json_str(cmeta.get(MERGE_SLOT_KEY))
        expected_slot = dict(
            scope=self.scope,
            issue=self.issue_id,
            pr=pr_num,
            commit=commit_sha,
            base=base_sha,
            ticket=ticket,
            verify=self.agent_id,
        )
        if slot != expected_slot:
            return ["control_merge_slot_mismatch"]
        ap_id = claim.get("autopilot_id")
        if not ap_id:
            return ["missing_autopilot_id"]
        ap_resp = self.io.cli("autopilot", "get", ap_id)
        ap = ap_resp.get("autopilot") if isinstance(ap_resp, dict) else None
        if (
            not isinstance(ap, dict)
            or ap.get("id") != ap_id
            or ap.get("execution_mode") != "run_only"
            or ap.get("assignee_id") != claim.get("dispatcher_agent")
        ):
            return ["dev_autopilot_inactive_or_mismatch"]
        if ap.get("status") == "paused":
            # Forced updates pause matching rules briefly. Stop merging without
            # turning that pause into a durable human handoff or resuming the rule.
            return ["dev_autopilot_paused"]
        if ap.get("status") != "active":
            return ["dev_autopilot_inactive_or_mismatch"]
        return []

    def _gh_strict_branch_protected(self):
        prot = None
        for attempt in range(2):
            try:
                prot = self.io.gh("api", f"repos/{self.repo}/branches/{quote(self.branch, safe='')}/protection")
                break
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) or _is_transient_network_error(exc):
                    # VerifyIO already retries reads. An outage says nothing about protection.
                    raise GitHubReadUnavailable("Branch protection read unavailable") from exc
                if attempt == 1 or "404" in str(exc):
                    return False
                time.sleep(0.5)
        if not isinstance(prot, dict):
            return False
        rsc = prot.get("required_status_checks")
        if not isinstance(rsc, dict) or rsc.get("strict") is not True:
            return False
        return bool(rsc.get("contexts") or rsc.get("checks"))

    MERGEABILITY_POLL_DELAYS = (1.0, 4.0, 6.0, 7.0)

    def _ci_auto_comment(self, *, enabled, stage, outcome, pr_num, claim, url="", pr_state="", merged="", reason=""):
        if not enabled:
            return False
        pr_ref = f"[#{pr_num}]({url})" if url else f"`#{pr_num}`"
        lines = [f"已完成 `{stage}` 核验（`outcome={outcome}`）：", "", f"- **PR**：{pr_ref}" + (f"（状态：`{pr_state}`）" if pr_state else "")]
        if merged:
            lines.append(f"- **合并提交 SHA**：`{merged}`")
        if reason:
            lines.append(f"- **说明**：`{reason}`")
        lines.append(f"- **票据**：`{claim['ticket']}`")
        return self._post_comment("\n".join(lines), claim=claim)

    def ci(self, *, auto_comment=False):
        ctx = self._load_context()
        stage = ctx["stage"]
        if ctx["reasons"] or stage not in ("mtw:verify:ci", PR_MERGE_STAGE):
            reasons = list(ctx["reasons"])
            if stage not in ("mtw:verify:ci", PR_MERGE_STAGE):
                reasons.append(f"wrong_stage:{stage}")
            outcome = "retry" if self._is_retryable_reasons(reasons) else "human"
            if outcome == "retry" and ctx["ticket"]:
                self._report_result(ctx["ticket"], "retry")
            return dict(action="ci", outcome=outcome, reasons=reasons, **_stale_ownership_extra(reasons))

        meta = ctx["meta"]
        claim = ctx["claim"]
        ticket = ctx["ticket"]
        work_type = ctx["work_type"]
        is_pr_ticket = (stage == PR_MERGE_STAGE)

        if is_pr_ticket:
            req = parse_pr_request(ctx["issue"].get("description") or "")
            if not req or req["repo"].lower() != self.repo.lower() or req["base"] != self.branch:
                self._report_result(ticket, "human")
                return dict(action="ci", outcome="human", reasons=["invalid_pr_request"])
            pr_num = int(req["number"])
            commit_sha = req["head"]
            base_sha = claim.get("base") or ""
        else:
            pub = parse_published(meta.get("mtw_published", ""), allow_skip_review=(ctx["work_type"] == CATALOG_LABEL))
            if not pub or pub["raw"] != claim.get("input") or str(pub["pr"]) != str(meta.get("mtw_pr", "")):
                self._report_result(ticket, "human")
                return dict(action="ci", outcome="human", reasons=["published_chain_mismatch"])
            pr_num = pub["pr"]
            commit_sha = pub["commit"]
            base_sha = pub["tested"]["candidate"]["base"]

        ci_policy = ci_settings(claim.get("ci_mode"), claim.get("ci_checks") or [])

        def gh_is_ancestor(anc, desc):
            if anc == desc:
                return True
            cmp_data = self.io.gh("api", f"repos/{self.repo}/compare/{anc}...{desc}")
            return comparison_is_ancestor(cmp_data)

        def fetch_checks():
            if ci_policy["ci_mode"] == "verify-only":
                return []
            args = ["pr", "checks", str(pr_num), "--repo", self.repo, "--json", "name,state,workflow,event,link"]
            if ci_policy["ci_mode"] == "strict":
                args.append("--required")
            try:
                return self.io.gh(*args)
            except (RuntimeError, TimeoutError, subprocess.TimeoutExpired):
                return None

        def read_pr():
            return self.io.gh(
                "pr", "view", str(pr_num), "--repo", self.repo,
                "--json", "number,state,isDraft,baseRefName,headRefName,headRefOid,isCrossRepository,mergeable,mergeStateStatus,mergedAt,mergeCommit,url",
            )

        def identity_error(doc):
            if (not isinstance(doc, dict) or doc.get("number") != pr_num or doc.get("isCrossRepository")
                    or doc.get("isDraft") or doc.get("baseRefName") != self.branch):
                return "pr_identity_invalid"
            if not is_pr_ticket and meta.get("mtw_remote") and doc.get("headRefName") != meta["mtw_remote"]:
                return "pr_head_branch_mismatch"

        def read_policy():
            if self.runtime_home and ci_policy["ci_mode"] != "verify-only":
                jobs = {
                    "ref": lambda: self.io.gh("api", f"repos/{self.repo}/git/ref/heads/{quote(self.branch, safe='')}"),
                    "checks": fetch_checks,
                }
                if ci_policy["ci_mode"] == "strict":
                    jobs["protected"] = self._gh_strict_branch_protected
                fetched = multica_api.parallel_reads(jobs)
                ref = fetched["ref"]
                rows = fetched["checks"]
                is_protected = fetched.get("protected", False)
            else:
                ref = self.io.gh("api", f"repos/{self.repo}/git/ref/heads/{quote(self.branch, safe='')}")
                rows = fetch_checks()
                is_protected = self._gh_strict_branch_protected() if ci_policy["ci_mode"] == "strict" else False

            tip = (ref.get("object") or {}).get("sha") if isinstance(ref, dict) else ""
            if not valid_sha(tip):
                raise GitHubReadUnavailable("Missing branch tip")
            verdict = ci_decision(ci_policy, rows, current=True, protected=is_protected)
            if verdict == "human" and incomplete_check_registration(ci_policy, rows, protected=is_protected):
                # Dispatch owns the bounded, head-scoped registration timer.
                verdict = "awaiting_ci"
            return tip, verdict

        try:
            pr = read_pr()
            invalid = identity_error(pr)
            if invalid:
                self._report_result(ticket, "human")
                return dict(action="ci", outcome="human", reasons=[invalid])
            if pr.get("headRefOid") != commit_sha:
                self._report_result(ticket, "outdated")
                return dict(action="ci", outcome="outdated", reasons=["pr_head_changed"])
            tip_sha, ci_res = read_policy()
            base_is_anc = gh_is_ancestor(base_sha, tip_sha) if valid_sha(base_sha) else True
        except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
            if not _is_transient_network_error(exc):
                raise
            self._report_result(ticket, "retry")
            return dict(action="ci", outcome="retry", pr=pr_num, reasons=["transient_network_error"])

        if not self._write_preflight(ctx, "ready", []):
            return dict(action="ci", outcome="human", reasons=["ownership_changed"])

        pr_state = pr.get("state")
        if pr_state == "MERGED":
            merged_oid = (pr.get("mergeCommit") or {}).get("oid") or ""
            if ci_res in ("retry", "awaiting_ci") and valid_sha(merged_oid):
                self._set_meta(self.issue_id, "mtw_native_wait", "merge", ticket=ticket)
                posted = self._ci_auto_comment(
                    enabled=auto_comment, stage=stage, outcome="awaiting_merge", pr_num=pr_num,
                    url=pr.get("url", ""), pr_state="MERGED", merged=merged_oid, claim=claim,
                )
                self._report_result(ticket, "awaiting_merge")
                return dict(action="ci", outcome="awaiting_merge", pr=pr_num, pr_state="MERGED",
                            **(dict(comment_posted=posted) if auto_comment else {}))
            try:
                merged_in_tip = valid_sha(merged_oid) and gh_is_ancestor(merged_oid, tip_sha)
            except RuntimeError as exc:
                if not _is_transient_network_error(exc):
                    raise
                self._report_result(ticket, "retry")
                return dict(action="ci", outcome="retry", pr=pr_num, reasons=["transient_network_error"])
            if not merged_in_tip or ci_res not in ("pass", "not_requested"):
                self._report_result(ticket, "human")
                return dict(action="ci", outcome="human", reasons=["merged_pr_verification_failed", f"ci={ci_res}"])
            if is_pr_ticket:
                self._set_meta(self.issue_id, "mtw_merged", f"{pr_num}:{merged_oid}", ticket=ticket)
                posted = self._ci_auto_comment(
                    enabled=auto_comment, stage=stage, outcome="merged", pr_num=pr_num,
                    url=pr.get("url", ""), pr_state="MERGED", merged=merged_oid, claim=claim,
                )
                self._report_result(ticket, "merged")
                return dict(action="ci", outcome="merged", pr=pr_num, merged=merged_oid,
                            **(dict(comment_posted=posted) if auto_comment else {}))
            self._set_meta(self.issue_id, "mtw_native_wait", "merge", ticket=ticket)
            posted = self._ci_auto_comment(
                enabled=auto_comment, stage=stage, outcome="awaiting_merge", pr_num=pr_num,
                url=pr.get("url", ""), pr_state="MERGED", merged=merged_oid, claim=claim,
            )
            self._report_result(ticket, "awaiting_merge")
            return dict(action="ci", outcome="awaiting_merge", pr=pr_num, pr_state="MERGED", merged=merged_oid,
                        **(dict(comment_posted=posted) if auto_comment else {}))

        if pr_state != "OPEN":
            self._report_result(ticket, "human")
            return dict(action="ci", outcome="human", reasons=[f"unexpected_pr_state:{pr_state}"])

        def _compute_drift(pr_doc):
            m_val = pr_doc.get("mergeable")
            ms_val = pr_doc.get("mergeStateStatus")
            if is_pr_ticket:
                if m_val == "UNKNOWN" or ms_val == "UNKNOWN":
                    return "wait"
                if m_val == "CONFLICTING" or ms_val in ("DIRTY", "BEHIND"):
                    return "outdated"
                if m_val not in (None, "MERGEABLE"):
                    return "human"
                return "ok"
            return base_drift_action(
                ci_policy["ci_mode"],
                same_base=(tip_sha == base_sha) if valid_sha(base_sha) else False,
                base_is_ancestor=base_is_anc,
                mergeable=m_val,
                merge_state=ms_val,
                is_ci_repair=False,
            )

        drift_action = _compute_drift(pr)
        if drift_action == "wait" and ci_res in ("pass", "not_requested"):
            for delay in self.MERGEABILITY_POLL_DELAYS:
                time.sleep(delay)
                try:
                    refreshed_pr = read_pr()
                    if identity_error(refreshed_pr) or refreshed_pr.get("headRefOid") != commit_sha:
                        break
                    pr = refreshed_pr
                    if pr.get("state") != "OPEN":
                        break
                    if _compute_drift(pr) == "wait":
                        continue
                    # CI and the target can change independently while GitHub computes mergeability.
                    tip_sha, ci_res = read_policy()
                    base_is_anc = gh_is_ancestor(base_sha, tip_sha) if valid_sha(base_sha) else True
                    drift_action = _compute_drift(pr)
                    break
                except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
                    if not _is_transient_network_error(exc):
                        raise
                    self._report_result(ticket, "retry")
                    return dict(action="ci", outcome="retry", pr=pr_num, reasons=["transient_network_error"])
        if drift_action == "wait":
            self._set_meta(self.issue_id, "mtw_native_wait", "ci", ticket=ticket)
            posted = self._ci_auto_comment(
                enabled=auto_comment, stage=stage, outcome="awaiting_ci", pr_num=pr_num,
                url=pr.get("url", ""), pr_state=pr.get("state", ""), reason="mergeability_unknown", claim=claim,
            )
            self._report_result(ticket, "awaiting_ci")
            return dict(action="ci", outcome="awaiting_ci", pr=pr_num, reasons=["mergeability_unknown"],
                        **(dict(comment_posted=posted) if auto_comment else {}))
        if drift_action != "ok":
            self._report_result(ticket, drift_action)
            return dict(action="ci", outcome=drift_action, pr=pr_num, reasons=[f"drift:{drift_action}"])

        if ci_res == "awaiting_ci":
            self._set_meta(self.issue_id, "mtw_native_wait", "ci", ticket=ticket)
            posted = self._ci_auto_comment(
                enabled=auto_comment, stage=stage, outcome="awaiting_ci", pr_num=pr_num,
                url=pr.get("url", ""), pr_state=pr.get("state", ""), reason="ci_running", claim=claim,
            )
            self._report_result(ticket, "awaiting_ci")
            return dict(action="ci", outcome="awaiting_ci", pr=pr_num,
                        **(dict(comment_posted=posted) if auto_comment else {}))
        if ci_res in ("reject", "human", "retry", "outdated"):
            self._report_result(ticket, ci_res)
            return dict(action="ci", outcome=ci_res, pr=pr_num, reasons=[f"ci:{ci_res}"])

        # CI passed (or verify-only): decide auto-merge vs manual wait
        auto_requested = (
            claim.get("merge_policy") == "auto"
            and claim.get("merge_agent") == self.agent_id
            and claim.get("merge_role") == "verify"
        )
        if not auto_requested:
            self._set_meta(self.issue_id, "mtw_native_wait", "merge", ticket=ticket)
            posted = self._ci_auto_comment(
                enabled=auto_comment, stage=stage, outcome="awaiting_merge", pr_num=pr_num,
                url=pr.get("url", ""), pr_state="OPEN", reason="manual_merge", claim=claim,
            )
            self._report_result(ticket, "awaiting_merge")
            return dict(action="ci", outcome="awaiting_merge", pr=pr_num, pr_state="OPEN", mode="manual",
                        **(dict(comment_posted=posted) if auto_comment else {}))

        if not self._can_merge(work_type, ctx["grants"]) or not ctx["grants"].get("merge_slot"):
            self._report_result(ticket, "human", action="access")
            return dict(action="ci", outcome="human", reasons=["missing_merge_authorization"])

        # Idempotent mtw_merge_request guard
        req_val = f"{ticket}|{pr_num}|{commit_sha}|{base_sha}"
        prior_req = meta.get("mtw_merge_request", "")
        if prior_req:
            pp = prior_req.split("|")
            if len(pp) == 4 and pp[1] == str(pr_num) and pp[2] == commit_sha:
                # Never re-send merge request for the same PR+COMMIT
                self._report_result(ticket, "human", action="merge")
                return dict(action="ci", outcome="human", reasons=["duplicate_merge_request_same_commit"])

        # Check after all slow reads, then again after recording the request.
        with multica_api.uncached_reads():
            owned = self._current_assignment(ctx)
            if not owned or issue_meta(owned).get("mtw_merge_request", "") != prior_req:
                return dict(action="ci", outcome="human", stop_immediately=True, reasons=["ownership_changed"])
            slot_errs = self._verify_control_and_slot(claim, pr_num, commit_sha, base_sha, ticket)
        if slot_errs:
            if slot_errs == ["dev_autopilot_paused"]:
                self._set_meta(self.issue_id, "mtw_native_wait", "ci", ticket=ticket)
                posted = self._ci_auto_comment(
                    enabled=auto_comment, stage=stage, outcome="awaiting_ci", pr_num=pr_num,
                    url=pr.get("url", ""), pr_state="OPEN", reason=slot_errs[0], claim=claim,
                )
                self._report_result(ticket, "awaiting_ci")
                return dict(action="ci", outcome="awaiting_ci", pr=pr_num, reasons=slot_errs,
                            **(dict(comment_posted=posted) if auto_comment else {}))
            self._report_result(ticket, "human")
            return dict(action="ci", outcome="human", reasons=slot_errs)
        self._set_meta(self.issue_id, "mtw_merge_request", req_val, ticket=ticket)

        # Execute single merge (with one safe retry if a transient transport error left the PR cleanly OPEN)
        merge_err = None
        for merge_attempt in range(2):
            merge_err = None
            with multica_api.uncached_reads():
                owned = self._current_assignment(ctx)
                if (not owned or issue_meta(owned).get("mtw_merge_request") != req_val
                        or self._verify_control_and_slot(claim, pr_num, commit_sha, base_sha, ticket)):
                    # Leave the request fenced for Dispatch to observe. No stale result or replay.
                    return dict(action="ci", outcome="human", stop_immediately=True, reasons=["ownership_changed"])
            try:
                self.io.gh(
                    "pr", "merge", str(pr_num), "--repo", self.repo, "--merge", "--match-head-commit", commit_sha,
                    parse_json=False,
                )
            except (subprocess.TimeoutExpired, TimeoutError):
                # Only observe a timed-out mutation. The in-flight marker stays authoritative.
                merge_err = "merge_response_unknown"
            except RuntimeError as exc:
                merge_err = str(exc)  # Always read back live PR state regardless of exit code

            may_retry = merge_attempt == 0 and _is_transient_network_error(merge_err)
            if may_retry:
                time.sleep(2.0)
            try:
                pr_after = read_pr()
            except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
                pr_after = None
            # An uncertain write needs an identifiable PR before retry or drift classification.
            if (
                not isinstance(pr_after, dict)
                or pr_after.get("number") != pr_num
                or pr_after.get("state") not in ("OPEN", "CLOSED", "MERGED")
                or not valid_sha(pr_after.get("headRefOid"))
            ):
                self._report_result(ticket, "human", action="merge")
                return dict(action="ci", outcome="human", pr=pr_num, reasons=["post_merge_readback_invalid"])
            if (
                may_retry and not identity_error(pr_after)
                and pr_after.get("isDraft") is False and pr_after.get("isCrossRepository") is False
                and pr_after.get("state") == "OPEN"
                and pr_after.get("headRefOid") == commit_sha
                and pr_after.get("mergeable") == "MERGEABLE"
                and pr_after.get("mergeStateStatus") == "CLEAN"
            ):
                try:
                    retry_tip, retry_verdict = read_policy()
                    if retry_tip == tip_sha and retry_verdict in ("pass", "not_requested"):
                        continue
                except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
                    pass  # Ambiguous write. Never resubmit without positive current evidence.
            break
        if pr_after.get("state") == "MERGED":
            merge_commit = pr_after.get("mergeCommit")
            merged_oid = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
            try:
                ref_after = self.io.gh("api", f"repos/{self.repo}/git/ref/heads/{quote(self.branch, safe='')}")
                tip_after = (ref_after.get("object") or {}).get("sha") if isinstance(ref_after, dict) else ""
                is_anc = valid_sha(merged_oid) and valid_sha(tip_after) and gh_is_ancestor(merged_oid, tip_after)
            except (RuntimeError, TimeoutError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, RuntimeError) and not _is_transient_network_error(exc):
                    raise
                self._report_result(ticket, "retry")
                return dict(action="ci", outcome="retry", pr=pr_num, reasons=["transient_network_error"])
            if pr_after.get("headRefOid") != commit_sha or not is_anc:
                self._report_result(ticket, "human")
                return dict(action="ci", outcome="human", reasons=["post_merge_readback_invalid"])
            if is_pr_ticket:
                self._set_meta(self.issue_id, "mtw_merged", f"{pr_num}:{merged_oid}", ticket=ticket)
                posted = self._ci_auto_comment(
                    enabled=auto_comment, stage=stage, outcome="merged", pr_num=pr_num,
                    url=pr_after.get("url", ""), pr_state="MERGED", merged=merged_oid, claim=claim,
                )
                self._report_result(ticket, "merged")
                return dict(action="ci", outcome="merged", pr=pr_num, merged=merged_oid,
                            **(dict(comment_posted=posted) if auto_comment else {}))
            self._set_meta(self.issue_id, "mtw_native_wait", "merge", ticket=ticket)
            posted = self._ci_auto_comment(
                enabled=auto_comment, stage=stage, outcome="awaiting_merge", pr_num=pr_num,
                url=pr_after.get("url", ""), pr_state="MERGED", merged=merged_oid, claim=claim,
            )
            self._report_result(ticket, "awaiting_merge")
            return dict(action="ci", outcome="awaiting_merge", pr=pr_num, pr_state="MERGED", merged=merged_oid,
                        **(dict(comment_posted=posted) if auto_comment else {}))

        # Still OPEN after merge attempt
        if pr_after.get("headRefOid") != commit_sha or pr_after.get("mergeable") == "CONFLICTING" or pr_after.get("mergeStateStatus") in ("DIRTY", "BEHIND"):
            self._report_result(ticket, "outdated")
            return dict(action="ci", outcome="outdated", pr=pr_num, reasons=["merge_rejected_outdated"])
        fail_reasons = ["merge_failed_still_open"]
        if merge_err:
            fail_reasons.append("merge_transport_error" if _is_transient_network_error(merge_err) else "merge_unconfirmed")
        self._report_result(ticket, "human", action="merge")
        return dict(action="ci", outcome="human", pr=pr_num, reasons=fail_reasons)

    # ------------------------------------------------------------------
    # Action: stage2-plan (avoids double-running when TIP drift is .mtw/-only or disjoint)
    # ------------------------------------------------------------------
    def _stage2_paths(self, worktree, start, end):
        # Treat both sides of a rename as changes. Preserve newlines and whitespace in paths.
        _, output, _ = self.io.git(worktree, "diff", "--name-only", f"{start}..{end}", "--no-renames", "-z", "--")
        return [name for name in output.split("\0") if name]

    def _stage2_drift(self, worktree, pub, start, end):
        if start == end:
            return "same"
        changed = self._stage2_paths(worktree, start, end)
        if is_metadata_only_paths(changed):
            return "metadata"
        try:
            paths = self._stage2_paths(worktree, pub["tested"]["candidate"]["base"], pub["commit"])
        except RuntimeError:
            return "overlap"  # Cannot prove independence, so test both commits.
        return "disjoint" if is_disjoint_drift_paths(paths, changed) else "overlap"

    def _checked_stage2_plan(self, ctx, pub):
        pf = stage2.plan(ctx, pub)
        if not pf or not ctx["worktree"]:
            return None
        merged, tip = pub["merged"], pf["tip"]
        rc, _, _ = self.io.git(ctx["worktree"], "merge-base", "--is-ancestor", merged, tip, check=False)
        if rc:
            return None
        drift = self._stage2_drift(ctx["worktree"], pub, merged, tip)
        expected = [merged, tip] if drift == "overlap" else [merged]
        return pf if pf["targets"] == expected else None

    def _stage2_pr(self, pub, meta):
        pr = self.io.gh("pr", "view", str(pub["pr"]), "--repo", self.repo, "--json", stage2.PR_FIELDS)
        return stage2.matching_pr(pub, meta, self.branch, pr)

    def _stage2_proof(self, ctx, pf):
        """Check the current detached target and its complete, ordered receipt prefix."""
        worktree = ctx["worktree"]
        if not pf or not worktree:
            return None
        before, errors = self._inspect_worktree(worktree)
        if errors or not stage2.clean_target(before, pf["targets"], self.io.git(worktree, "rev-parse", "HEAD^{tree}")[1]):
            return None
        receipt = Receipt(self, ctx)
        rows = receipt.read()
        index = pf["targets"].index(before["head"])
        if (not rows or [r["head"] for r in rows] != pf["targets"][:index+1]
                or rows[-1]["tree"] != before["tree"] or not stage2.replays_complete(self, rows[:-1])
                or not self._current_assignment(ctx, require_active=True)):
            return None
        return rows

    def stage2_target(self):
        """Read-only handoff for an installed acceptance adapter after run-checks."""
        return self._stage2_target(self._load_context())

    def _stage2_target(self, ctx):
        def stop(reason):
            return dict(action="stage2-target", outcome="human", reasons=[reason])
        if ctx["reasons"]:
            if self._is_retryable_reasons(ctx["reasons"]):
                return dict(action="stage2-target", outcome="retry", reasons=list(ctx["reasons"]))
            return stop(ctx["reasons"][0])
        pub = stage2.publication(ctx)
        pf = self._checked_stage2_plan(ctx, pub)
        if not pf:
            return stop("invalid_stage2_plan")
        try:
            if not self._stage2_pr(pub, ctx["meta"]):
                return stop("stage2_pr_mismatch")
        except RuntimeError as exc:
            if not _is_transient_network_error(exc):
                raise
            return dict(action="stage2-target", outcome="retry", reasons=["transient_network_error"])
        rows = self._stage2_proof(ctx, pf)
        if not rows:
            return stop("missing_or_stale_check_receipt")
        target = rows[-1]
        skill = discover_for_verify(ctx["worktree"], rev=target["head"])
        return dict(action="stage2-target", outcome="ready", pr=pub["pr"], commit=pub["commit"],
                    base=pub["tested"]["candidate"]["base"],
                    reviewed_tree=pub["tested"]["candidate"]["tree"], merged=pub["merged"],
                    tip=pf["tip"], targets=pf["targets"], target=target["head"], tree=target["tree"],
                    index=len(rows), replay=stage2.replay_key(self, target),
                    task_recipes=self._task_recipes(ctx, pub["tested"]["candidate"], target),
                    pytest_supplement_guidance=PYTEST_SUPPLEMENT_GUIDANCE,
                    **(dict(verify_skill=skill) if skill is not None else {}))

    def stage2_plan(self):
        ctx = self._load_context()
        if ctx["reasons"] or ctx["stage"] != "mtw:verify:stage-2":
            reasons = list(ctx["reasons"])
            if ctx["stage"] != "mtw:verify:stage-2":
                reasons.append(f"stage={ctx['stage']}")
            outcome = "retry" if self._is_retryable_reasons(reasons) else "human"
            if outcome == "retry" and ctx["ticket"]:
                self._report_result(ctx["ticket"], "retry")
            return dict(action="stage2-plan", outcome=outcome, reasons=reasons, **_stale_ownership_extra(reasons))
        meta = ctx["meta"]
        pub = stage2.publication(ctx)
        if not pub:
            return dict(action="stage2-plan", outcome="human", reasons=["published_chain_mismatch"])
        pr_num, commit_sha, merged_oid = pub["pr"], pub["commit"], pub["merged"]
        try:
            matches = self._stage2_pr(pub, meta)
        except RuntimeError as exc:
            if not _is_transient_network_error(exc):
                raise
            self._report_result(ctx["ticket"], "retry")
            return dict(action="stage2-plan", outcome="retry", reasons=["transient_network_error"])
        if not matches:
            return dict(action="stage2-plan", outcome="human", reasons=["stage2_pr_not_merged"])
        worktree = ctx["worktree"]
        if not worktree or not Path(worktree).is_dir():
            return dict(action="stage2-plan", outcome="human", reasons=["missing_worktree"])
        try:
            self._fetch_branch(worktree, self.branch)
        except RuntimeError as exc:
            if not _is_transient_network_error(exc):
                raise
            self._report_result(ctx["ticket"], "retry")
            return dict(action="stage2-plan", outcome="retry", reasons=["transient_network_error"])
        _, tip_sha, _ = self.io.git(worktree, "rev-parse", "FETCH_HEAD")
        _, merged_tree, _ = self.io.git(worktree, "rev-parse", f"{merged_oid}^{{tree}}")
        rc_parent, parent_raw, _ = self.io.git(worktree, "rev-parse", f"{merged_oid}^1", check=False)
        parent_sha = parent_raw.strip() if rc_parent == 0 and valid_sha(parent_raw.strip()) else None
        rc_anc, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", merged_oid, tip_sha, check=False)
        if rc_anc != 0:
            return dict(action="stage2-plan", outcome="human", reasons=["merged_not_ancestor_of_tip"])

        reviewed = pub["tested"]["candidate"]["tree"]
        if (not valid_sha(tip_sha) or not valid_sha(merged_tree)
                or (reviewed and self.io.git(worktree, "rev-parse", f"{commit_sha}^{{tree}}")[1] != reviewed)):
            return dict(action="stage2-plan", outcome="human", reasons=["published_tree_mismatch"])
        drift = self._stage2_drift(worktree, pub, merged_oid, tip_sha)
        targets = [merged_oid, tip_sha] if drift == "overlap" else [merged_oid]
        pf_extra = dict(targets=targets, tip=tip_sha, commit=commit_sha)
        if parent_sha:
            pf_extra["parent"] = parent_sha
        if not self._write_preflight(ctx, "ready", [], **pf_extra):
            return dict(action="stage2-plan", outcome="human", reasons=["ownership_changed"])
        verify_skill = discover_for_verify(worktree, rev=targets[-1]) if targets else None
        from worker_context import worker_discussion
        discussion = worker_discussion(self.io.cli, ctx["issue"], ctx["claim"], reads=self._reads)
        import work_handoff
        discussion.update(work_handoff.context(ctx["issue"]))
        discussion.update(work_handoff.guidance("verify"))
        return dict(
            action="stage2-plan",
            ticket=ctx["ticket"],
            outcome="ready",
            acceptance_retry=ACCEPTANCE_RETRY,
            baseline_report_format=baseline_regression.REPORT_FORMAT,
            pr=pr_num,
            commit=commit_sha,
            merged=merged_oid,
            tip=tip_sha,
            merged_tree=merged_tree,
            **differential.hint(ctx, pub["tested"]["candidate"]),
            **(dict(parent=parent_sha) if parent_sha else {}),
            **(dict(verify_skill=verify_skill) if verify_skill is not None else {}),
            metadata_only_drift=drift == "metadata",
            disjoint_drift=drift == "disjoint",
            targets=targets,
            **discussion,
        )

    # ------------------------------------------------------------------
    # Action: finalize (stage-1 tested or stage-2 passed)
    # ------------------------------------------------------------------
    def finalize(self, *, tested_shas=None, baseline_report=None, comment_file=None):
        ctx = self._load_context()
        if ctx["reasons"]:
            outcome = "retry" if self._is_retryable_reasons(ctx["reasons"]) else "human"
            return dict(action="finalize", outcome=outcome, reasons=ctx["reasons"])
        meta = ctx["meta"]
        claim = ctx["claim"]
        ticket = ctx["ticket"]
        stage = ctx["stage"]
        worktree = ctx["worktree"]
        comment_body = None
        if comment_file is not None:
            try:
                comment_body = self._load_comment_file(comment_file, worktree)
            except (OSError, ValueError):
                return dict(action="finalize", outcome="human", reasons=["invalid_comment_file"], reported=False)

        if stage == "mtw:verify:stage-1":
            import work_handoff
            try:
                work_handoff.require_resolved(ctx["issue"])
            except ValueError:
                return dict(action="finalize", outcome="human", reasons=["unresolved_rework_checklist"], reported=False)
            expected_branch = (ctx["ws_meta"] or {}).get("branch")
            snapshot, errs = self._inspect_worktree(worktree, expect_branch=expected_branch)
            cand = parse_candidate(meta.get("mtw_candidate", ""))
            reviewed = meta.get("mtw_reviewed", "")
            allow_skip = ctx["work_type"] == CATALOG_LABEL
            review_prefix = reviewed.split(":", 1)[0] if reviewed else ""
            review_ticket_ok = bool(parse_ticket(review_prefix)) or (allow_skip and review_prefix == "skip-review")
            path_errs = self._validate_work_type_paths(worktree, ctx["work_type"], cand["base"], issue=ctx["issue"]) if cand else []
            if (
                errs
                or path_errs
                or not cand
                or not review_ticket_ok
                or reviewed != meta.get("mtw_review_input")
                or reviewed != claim.get("input")
                or snapshot["head"] != cand["head"]
                or snapshot["merge"] != cand["merge"]
                or snapshot["tree"] != cand["tree"]
            ):
                self._report_result(ticket, "human")
                return dict(action="finalize", outcome="human", reasons=["stage1_finalize_mismatch", *errs, *path_errs])
            proof = Receipt(self, ctx).read()
            pf = parse_json_str(meta.get("mtw_native_preflight")) or {}
            if (not isinstance(pf, dict) or len(proof) != 1 or proof[0]["head"] != snapshot["head"] or proof[0]["tree"] != snapshot["tree"]
                    or pf.get("status") != "ready" or pf.get("ticket") != ticket or pf.get("agent") != self.agent_id
                    or not reviewed or not reviewed.endswith(":" + cand["raw"])
                    or not self._current_assignment(ctx, require_active=True)):
                return dict(action="finalize", outcome="human", reasons=["missing_or_stale_check_receipt"], reported=False)
            if any(r.get("upstream_failed") for r in proof) and baseline_report is None:
                return dict(action="finalize", outcome="human", reasons=["missing_upstream_baseline_report"], reported=False)
            blocked = baseline_regression.record(self, ctx, proof, baseline_report, comment=comment_body)
            if blocked:
                return blocked
            tested_val = f"{ticket}:{reviewed}"
            if meta.get("mtw_tested") != tested_val:
                self._set_meta(self.issue_id, "mtw_tested", tested_val, ticket=ticket)
            baseline_meta = self._baseline_for_ticket(ticket) if baseline_report is not None else None
            comment_posted = self._post_comment(comment_body, baseline_meta, claim=ctx["claim"]) if comment_body else False
            self._report_result(ticket, "tested")
            res = dict(action="finalize", outcome="tested", mtw_tested=tested_val)
            if baseline_meta and baseline_meta.get("identifier"):
                res["baseline_issue"] = baseline_meta["identifier"]
            if comment_file is not None:
                res["comment_posted"] = comment_posted
            return res

        if stage == "mtw:verify:stage-2":
            pub = stage2.publication(ctx)
            if not pub:
                self._report_result(ticket, "human")
                return dict(action="finalize", outcome="human", reasons=["published_chain_mismatch"])
            pr_num, merged_oid = pub["pr"], pub["merged"]
            try:
                if not self._stage2_pr(pub, meta):
                    self._report_result(ticket, "human")
                    return dict(action="finalize", outcome="human", reasons=["stage2_pr_mismatch"])
                self._fetch_branch(worktree, self.branch)
            except RuntimeError as exc:
                if not _is_transient_network_error(exc):
                    raise
                self._report_result(ticket, "retry")
                return dict(action="finalize", outcome="retry", reasons=["transient_network_error"])
            _, live_tip, _ = self.io.git(worktree, "rev-parse", "FETCH_HEAD")
            _, merged_tree, _ = self.io.git(worktree, "rev-parse", f"{merged_oid}^{{tree}}")
            shas_list = [s.strip() for s in (tested_shas or "").split(",") if s.strip()]
            if not shas_list or not all(valid_sha(s) for s in shas_list) or shas_list[0] != merged_oid:
                return dict(action="finalize", outcome="human", reasons=["invalid_tested_shas"])

            rc_m_anc, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", merged_oid, live_tip, check=False)
            rc_t_anc, _, _ = self.io.git(worktree, "merge-base", "--is-ancestor", shas_list[-1], live_tip, check=False)
            if rc_m_anc != 0 or rc_t_anc != 0:
                self._report_result(ticket, "human")
                return dict(action="finalize", outcome="human", reasons=["target_history_rewritten"])

            pf = self._checked_stage2_plan(ctx, pub)
            proof = self._stage2_proof(ctx, pf)
            if (not proof or shas_list != pf["targets"] or len(proof) != len(shas_list)
                    or proof[0]["tree"] != merged_tree):
                return dict(action="finalize", outcome="human", reasons=["missing_or_stale_check_receipt"], reported=False)
            if not stage2.replays_complete(self, proof):
                return dict(action="finalize", outcome="human", reasons=["missing_stage2_replay"], reported=False)
            if self._stage2_drift(worktree, pub, shas_list[-1], live_tip) == "overlap":
                self._report_result(ticket, "reverify")
                return dict(action="finalize", outcome="reverify", live_tip=live_tip, tested_shas=shas_list)

            if any(r.get("upstream_failed") for r in proof) and baseline_report is None:
                return dict(action="finalize", outcome="human", reasons=["missing_upstream_baseline_report"], reported=False)
            blocked = baseline_regression.record(
                self, ctx, proof, baseline_report, merge=(pr_num, merged_oid), comment=comment_body,
            )
            if blocked:
                return blocked
            dedup = list(dict.fromkeys(shas_list))
            verified_val = f"{ticket}:{pr_num}:{merged_oid}:{live_tip}:{merged_tree}:2:{','.join(dedup)}"
            if not self._current_assignment(ctx, require_active=True):
                return dict(action="finalize", outcome="human", reasons=["ownership_changed"])
            if meta.get("mtw_verified") != verified_val:
                self._set_meta(self.issue_id, "mtw_verified", verified_val, ticket=ticket)
            baseline_meta = self._baseline_for_ticket(ticket) if baseline_report is not None else None
            comment_posted = self._post_comment(comment_body, baseline_meta, claim=ctx["claim"]) if comment_body else False
            self._report_result(ticket, "passed")
            res = dict(action="finalize", outcome="passed", mtw_verified=verified_val)
            if baseline_meta and baseline_meta.get("identifier"):
                res["baseline_issue"] = baseline_meta["identifier"]
            if comment_file is not None:
                res["comment_posted"] = comment_posted
            return res

        return dict(action="finalize", outcome="human", reasons=[f"unsupported_finalize_stage:{stage}"])


def main(argv=None):
    if sys.platform == "win32":
        os.environ.setdefault("GODEBUG", "tlsmlkem=0")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", required=True, choices=("preflight", "run-checks", "report-failure",
                                                           "deliver", "ci", "stage2-plan", "stage2-target", "finalize"))
    parser.add_argument("--ticket")
    parser.add_argument("--outcome", choices=("reject", "regression", "retry", "human"))
    parser.add_argument("--human-action", choices=HUMAN_ACTION_CODES,
                        help="Classify a human report without treating a request for access as a technical retry")
    parser.add_argument("--checklist-file", help="Shared rework findings JSON for reject/regression")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--tech-lead", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--checks-file")
    parser.add_argument("--evidence-dir")
    parser.add_argument("--base-sha")
    parser.add_argument("--scope-by-diff", action="store_true")
    parser.add_argument("--commit-message")
    parser.add_argument("--pr-title")
    parser.add_argument("--pr-body-file")
    parser.add_argument("--pr-attribution", help="Attribution line supplied by Multica for this run")
    parser.add_argument("--tested-shas")
    parser.add_argument("--baseline-report", help="Supplemental or repeated differential comparison JSON for finalize")
    parser.add_argument("--comment-file", help="UTF-8 markdown comment file outside worktree to post before waking Dispatch")
    parser.add_argument("--auto-report", action="store_true")
    parser.add_argument("--auto-comment", action="store_true",
                        help="Post a concise deterministic summary comment before waking Dispatch (deliver/ci)")
    parser.add_argument("--allow-upstream-baseline", action="store_true",
                        help="Stage-2 only: verify failed commands against merged^1 before failing run-checks")
    args = parser.parse_args(argv)
    if args.human_action and (args.action != "report-failure" or args.outcome != "human"):
        parser.error("--human-action requires report-failure --outcome human")
    if args.baseline_report is not None and args.action != "finalize":
        parser.error("--baseline-report is only valid for finalize")
    if args.checklist_file is not None and args.action != "report-failure":
        parser.error("--checklist-file is only valid for report-failure")
    if args.comment_file is not None and args.action not in ("finalize", "report-failure"):
        parser.error("--comment-file is only valid for finalize and report-failure")
    if args.auto_comment and args.action not in ("deliver", "ci"):
        parser.error("--auto-comment is only valid for deliver and ci")
    if args.allow_upstream_baseline and args.action != "run-checks":
        parser.error("--allow-upstream-baseline is only valid for run-checks")
    if args.action == "report-failure":
        from work_handoff import VERIFY_FAILURES
        if not args.ticket or not args.outcome:
            parser.error("--ticket and --outcome are required for report-failure")
        if args.outcome in VERIFY_FAILURES.values():
            if not args.checklist_file:
                parser.error(f"{args.outcome} requires --checklist-file")
        elif args.checklist_file is not None:
            parser.error("--checklist-file is only valid for reject and regression")
    elif args.ticket is not None or args.outcome is not None:
        parser.error("--ticket and --outcome are only valid for report-failure")

    verifier = NativeVerifier(
        workspace=args.workspace,
        project=args.project,
        repository=args.repository,
        branch=args.branch,
        agent_id=args.agent,
        tech_lead=args.tech_lead,
        issue_id=args.issue,
        profile=args.profile,
    )
    if Path(__file__).resolve().parents[2].name == "releases":
        from runtime_bundle import installed_home
        verifier.runtime_home = installed_home(__file__)
    if args.action == "preflight":
        result = verifier.preflight(auto_report=args.auto_report)
    elif args.action == "run-checks":
        if not args.checks_file or not args.evidence_dir:
            parser.error("--checks-file and --evidence-dir are required for run-checks")
        result = verifier.run_checks(
            checks_file=args.checks_file,
            evidence_dir=args.evidence_dir,
            base_sha=args.base_sha,
            scope_by_diff=args.scope_by_diff,
            allow_upstream_baseline=args.allow_upstream_baseline,
            auto_report=args.auto_report,
        )
    elif args.action == "report-failure":
        result = verifier.report_failure(args.ticket, args.outcome, comment_file=args.comment_file,
                                         checklist_file=args.checklist_file, human_action=args.human_action)
    elif args.action == "deliver":
        result = verifier.deliver(
            commit_message=args.commit_message,
            pr_title=args.pr_title,
            pr_body_file=args.pr_body_file,
            pr_attribution=args.pr_attribution,
            auto_comment=args.auto_comment,
        )
    elif args.action == "ci":
        result = verifier.ci(auto_comment=args.auto_comment)
    elif args.action == "stage2-plan":
        result = verifier.stage2_plan()
    elif args.action == "stage2-target":
        result = verifier.stage2_target()
    else:
        result = verifier.finalize(
            tested_shas=args.tested_shas,
            baseline_report=args.baseline_report,
            comment_file=args.comment_file,
        )
    if verifier.runtime_home and result.get("outcome") in ("published", "passed"):
        from worktree_recovery import schedule
        schedule(verifier.runtime_home, verifier.scope)
    if (verifier.runtime_home and args.action in ("preflight", "stage2-plan")
            and result.get("outcome") == "ready"):
        from worktree_recovery import sweep
        recovered = sweep(verifier.runtime_home, verifier.io.cli, verifier.scope, exclude=args.issue)
        if recovered:
            result["local_cleanup"] = recovered
    if args.action == "run-checks" and "results" in result:
        rows = result.pop("results")
        result.pop("changed_paths", None)
        result["reused"] = [r["index"] for r in rows if r.get("reused")]
        result["failed_logs"] = [r["log_file"] for r in rows if not r["passed"]]
        result["evidence_dir"] = str(Path(rows[0]["log_file"]).parent) if rows else None
    if verifier._dispatch_wake is not None:
        result["wake"] = verifier._dispatch_wake
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    with multica_api.api_session():
        raise SystemExit(main())
