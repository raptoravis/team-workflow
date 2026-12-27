"""Additional regression evidence. This never replaces a required check receipt."""

import json
from pathlib import Path
import subprocess

from check_runtime import digest
from multica_api import hydrate_descriptions, issue_title
from native_contract import VERIFY_BUG_SOURCE_LABEL, parse_candidate
from queue_drain import closed, marked_body, reserve_intake
from workflow_admin import project_issues


FOLLOWUP_LABELS = ("mtw:type:bug", "mtw:attempt:0", VERIFY_BUG_SOURCE_LABEL)

POLICY = (
    "MTW_BASELINE_REGRESSION 1 仅限额外扩展回归。标准 run-checks、原单验收、原单要求修复的失败项、CI、安全及数据完整性必过。"
    "先读原单最新验收和处理记录，复跑先前失败项。扩展失败在树外隔离导出候选 BASE，"
    "用相同命令、依赖、数据和环境对照本轮各目标，核对测试未被削弱。"
    "新增或恶化按阶段报 reject/regression。缺证据、波动或无法判断报 human。"
    "仅原有且不影响本单验收的稳定失败，在原单记录对照、命令、环境和日志位置，"
    "用 --action finalize --baseline-report 树外JSON，脚本会复用或创建带 mtw:[bug] 前缀的 todo 跟踪单。"
    "JSON 包含 ticket、base（完整 BASE）、command、environment、baseline 和 targets。"
    "baseline 为 {用例ID:脱敏失败特征}，targets 为 {完整TREE:{用例ID:脱敏失败特征}}，"
    "包含每个已验目标树。pytest 用 tests/文件.py::函数[参数]，特征保留断言、期望和实际值，"
    "仅消除行号、临时路径等无关差异。用例ID和特征均须单行且不超过 500 字符，"
    "超长特征保留异常类型、断言、期望和实际值并按同一规则截短。失败特征须逐项完全相同。"
    "成功后回读 mtw_baseline_regression.identifier 并在原单注明跟踪单号。"
    "reported=false 按 outcome 调用 report-failure，禁止去掉报告重试或跳过失败项。"
)


MAX_FIELD = 500


class BaselineReportError(ValueError):
    """A rejected report; ``reason`` is the specific code surfaced to the handoff."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate fields")
    return obj


def _issue_label_names(row):
    return {
        label["name"]
        for label in (row.get("labels") or [])
        if isinstance(label, dict) and isinstance(label.get("name"), str)
    }


def _is_managed_followup(row, scope):
    meta = row.get("metadata")
    if not isinstance(meta, dict) or meta.get("mtw_native_scope") != scope:
        return False
    labels = _issue_label_names(row)
    sources = {name for name in labels if name.startswith("mtw:source:")}
    kinds = {name for name in labels if name.startswith("mtw:type:")}
    return (
        row.get("creator_type") == "agent"
        and bool(row.get("creator_id"))
        and sources == {VERIFY_BUG_SOURCE_LABEL}
        and kinds == {"mtw:type:bug"}
    )


def _followup_label_ids(api):
    raw = api("label", "list")
    if not isinstance(raw, list):
        raise ValueError("invalid label catalog")
    ids = {}
    duplicates = set()
    for row in raw:
        if not isinstance(row, dict) or row.get("resource_type", "issue") != "issue":
            continue
        name, lid = row.get("name"), row.get("id")
        if not isinstance(name, str) or not isinstance(lid, str) or not lid:
            continue
        if name in ids:
            duplicates.add(name)
        ids[name] = lid
    missing = [name for name in FOLLOWUP_LABELS if name not in ids or name in duplicates]
    if missing:
        raise ValueError("missing or duplicate workflow labels: " + ", ".join(missing))
    return {name: ids[name] for name in FOLLOWUP_LABELS}


def _format_retest_command(command, failures):
    """Keep short commands verbatim; avoid mid-nodeid truncation on large failure lists."""
    cmd = " ".join(command.split())
    if len(cmd) <= 500:
        return cmd
    tokens = cmd.split(" ")
    failure_set = set(failures)
    matched = [tok for tok in tokens if tok in failure_set]
    if len(matched) >= 2:
        base = " ".join(tok for tok in tokens if tok not in failure_set).strip()
        if base:
            summary = f"{base} <下方全部 {len(failures)} 条 MTW_TEST 用例>"
            if len(summary) <= 500:
                return summary
    if len(cmd) <= 1500:
        return cmd
    clipped = cmd[:1500].rsplit(" ", 1)[0].rstrip()
    return (clipped or cmd[:1500]) + " ..."


def _required_test_cases(issue):
    body = (issue or {}).get("description") or ""
    return {
        line.removeprefix("MTW_TEST ").strip()
        for line in body.splitlines()
        if line.startswith("MTW_TEST ") and line.removeprefix("MTW_TEST ").strip()
    }


def compare(report, ticket, candidate, trees, *, allowed_bases=None):
    """Only an exact subset of known failures may remain on each tested tree."""
    valid_bases = {candidate["base"]} if candidate and candidate.get("base") else set()
    if allowed_bases:
        valid_bases.update(b for b in allowed_bases if isinstance(b, str) and b.strip())
    if (not isinstance(report, dict) or not candidate or report.get("ticket") != ticket
            or report.get("base") not in valid_bases or not trees
            or not isinstance(report.get("targets"), dict) or set(report["targets"]) != set(trees)
            or not all(isinstance(report.get(k), str) and report[k].strip() for k in ("command", "environment"))):
        raise BaselineReportError("stale_baseline_report", "missing or stale baseline evidence")
    baseline = report.get("baseline")
    failures = {}
    for cases in [baseline, *report["targets"].values()]:
        if not isinstance(cases, dict) or not all(
                isinstance(s, str) and s.strip() and len(s) <= MAX_FIELD
                and s.splitlines() == [s] and not s.lstrip().startswith("MTW_")
                for pair in cases.items() for s in pair):
            raise BaselineReportError("invalid_baseline_failure_map", "invalid failure map")
    for cases in report["targets"].values():
        for name, signature in cases.items():
            if baseline.get(name) != signature:
                return None
            failures[name] = signature
    if not failures:
        raise BaselineReportError("empty_baseline_failures", "no supplemental failures")
    return failures


def tracking_issue(worker, ctx, base, failures, *, command=None, environment=None, merge=None):
    """Reuse an open follow-up, or create a managed todo follow-up (including during an active drain)."""
    api = worker.io.cli
    base_marker = f"MTW_BASELINE {worker.issue_id} {base}"
    scoped_marker = f"{base_marker} {digest(sorted(failures))[:12]}"
    has_partial = False

    def find(expected_nonce=None):
        nonlocal has_partial
        matches = []
        cross_matches = []
        fields = "id,project_id,identifier,title,status,status_category,creator_type,creator_id,created_at,labels,metadata"
        open_rows = [
            row for row in project_issues({"project": worker.project}, api, fields=fields)
            if row["id"] != worker.issue_id and not closed(row)
        ]
        hydrate_descriptions(open_rows, api)
        for row in open_rows:
            body = row.get("description") or ""
            lines = body.splitlines()
            if expected_nonce and f"MTW_FOLLOWUP {expected_nonce}" in lines:
                matches.append(row)
            elif not expected_nonce and (base_marker in lines or scoped_marker in lines):
                if all("MTW_TEST " + name in lines for name in failures):
                    matches.append(row)
                else:
                    has_partial = True
            elif not expected_nonce and any(line.startswith(base_marker + " ") for line in lines):
                has_partial = True
            elif (not expected_nonce and _is_managed_followup(row, worker.scope)
                    and any(line.startswith("MTW_BASELINE ") for line in lines)
                    and all("MTW_TEST " + name in lines for name in failures)):
                cross_matches.append(row)
        if len(matches) > 1:
            raise ValueError("ambiguous follow-up")
        if matches:
            row = api("issue", "get", matches[0]["id"])
            lines = (row.get("description") or "").splitlines()
            if (row["id"] != matches[0]["id"] or row.get("project_id") != worker.project
                    or row.get("workspace_id") != worker.workspace or closed(row)
                    or not (base_marker in lines or scoped_marker in lines)
                    or not all("MTW_TEST " + name in lines for name in failures)
                    or (expected_nonce and f"MTW_FOLLOWUP {expected_nonce}" not in lines)):
                raise ValueError("follow-up mismatch")
            return row
        if not expected_nonce and cross_matches:
            candidate_row = min(cross_matches, key=lambda r: (r.get("created_at") or "", r["id"]))
            row = api("issue", "get", candidate_row["id"])
            lines = (row.get("description") or "").splitlines()
            if (row["id"] != candidate_row["id"] or row.get("project_id") != worker.project
                    or row.get("workspace_id") != worker.workspace or closed(row)
                    or not _is_managed_followup(row, worker.scope)
                    or not any(line.startswith("MTW_BASELINE ") for line in lines)
                    or not all("MTW_TEST " + name in lines for name in failures)):
                raise ValueError("follow-up mismatch")
            return row
        return None

    existing = find()
    if existing:
        return existing
    label_ids = _followup_label_ids(api)
    ctrl_kw = (
        {"control_id": ctx["claim"]["control_issue"]}
        if isinstance(ctx.get("claim"), dict) and ctx["claim"].get("control_issue")
        else {}
    )
    with reserve_intake(
        api,
        worker.project,
        worker.scope,
        owner="followup:" + worker.agent_id,
        followup_issue=worker.issue_id,
        **ctrl_kw,
    ) as nonce:
        has_partial = False
        existing = find()
        if existing:
            return existing
        if not worker._current_assignment(ctx, require_active=True):
            raise ValueError("ownership changed")
        marker = scoped_marker if has_partial else base_marker
        ref = ctx["issue"].get("identifier") or worker.issue_id
        title = issue_title(f"[基线回归] 修复 {ref} 验收发现的既有测试失败", "bug")
        sections = [
            f"来源 [{ref}](mention://issue/{worker.issue_id})，基线 {base}。"
            "核实以下扩展用例的预期，修复原有失败并在相同环境复测，对照日志见原单验收记录。",
        ]
        details = []
        if merge is not None:
            pr, merged = merge
            details.append(f"- 合并来源：[PR #{pr}](https://{worker.repository}/pull/{pr})，合并 SHA `{merged}`")
        if isinstance(command, str) and command.strip():
            details.append(f"- 复测命令：`{_format_retest_command(command, failures)}`")
        if isinstance(environment, str) and environment.strip():
            details.append(f"- 复测环境：`{' '.join(environment.split())[:500]}`")
        if details:
            sections.append("\n".join(details))
        sections.append("\n".join(f"MTW_TEST {name}\n  {failures[name]}" for name in sorted(failures)))
        sections.append(marker)
        body = marked_body("\n\n".join(sections), f"MTW_FOLLOWUP {nonce}", worker.scope, title)
        created_id = None
        try:
            created = api("issue", "create", "--project", worker.project, "--status", "todo",
                          "--title", title, "--priority", "high",
                          "--description-stdin", "--pr-auto-complete", "off", stdin=body)
            if isinstance(created, dict):
                created_id = created.get("id")
        except (RuntimeError, OSError, subprocess.SubprocessError, ValueError):
            pass
        row = find(nonce)
        if (not row or (created_id and row["id"] != created_id)
                or row.get("status") != "todo"
                or (row.get("title") and row.get("title") != title)
                or (row.get("creator_id") and (row.get("creator_type") != "agent"
                                               or row.get("creator_id") != worker.agent_id))):
            raise RuntimeError("follow-up not confirmed")
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if meta.get("mtw_native_scope") != worker.scope:
            api("issue", "metadata", "set", row["id"], "--key", "mtw_native_scope",
                "--type", "string", "--value", worker.scope)
        existing_labels = _issue_label_names(row)
        for name in FOLLOWUP_LABELS:
            if name not in existing_labels:
                api("issue", "label", "add", row["id"], label_ids[name])
        confirmed = api("issue", "get", row["id"])
        confirmed_labels = _issue_label_names(confirmed)
        confirmed_sources = {name for name in confirmed_labels if name.startswith("mtw:source:")}
        confirmed_types = {name for name in confirmed_labels if name.startswith("mtw:type:")}
        confirmed_meta = confirmed.get("metadata") if isinstance(confirmed.get("metadata"), dict) else {}
        if (confirmed["id"] != row["id"] or confirmed.get("project_id") != worker.project
                or confirmed.get("workspace_id") != worker.workspace
                or confirmed.get("status") != "todo"
                or (confirmed.get("title") and confirmed.get("title") != title)
                or (confirmed.get("creator_id") and (confirmed.get("creator_type") != "agent"
                                                     or confirmed.get("creator_id") != worker.agent_id))
                or confirmed_meta.get("mtw_native_scope") != worker.scope
                or confirmed_sources != {VERIFY_BUG_SOURCE_LABEL}
                or confirmed_types != {"mtw:type:bug"}
                or "mtw:attempt:0" not in confirmed_labels):
            raise RuntimeError("follow-up labels or scope not confirmed")
        return confirmed


def record(worker, ctx, proof, path, *, merge=None):
    if path is None:
        return None
    try:
        try:
            source = Path(path).resolve(strict=True)
        except OSError as err:
            raise BaselineReportError("missing_baseline_report", "missing report") from err
        if source.is_relative_to(Path(ctx["worktree"]).resolve()) or source.stat().st_size > 131072:
            raise BaselineReportError("unsafe_baseline_report", "unsafe report")
        try:
            report = json.loads(source.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
        except ValueError as err:
            raise BaselineReportError("invalid_baseline_report_json", "invalid report json") from err
        is_stage2 = (ctx["stage"] == "mtw:verify:stage-2")
        candidate = parse_candidate(ctx["meta"].get("mtw_candidate"), allow_legacy=is_stage2)
        if not candidate and is_stage2:
            from native_verify import parse_published
            pub = parse_published(ctx["meta"].get("mtw_published", ""), allow_legacy=True)
            candidate = pub["tested"]["candidate"] if pub else None
        trees = [r["tree"] for r in proof]
        allowed_bases = None
        if is_stage2:
            from native_verify import parse_json_str
            pf = parse_json_str(ctx["meta"].get("mtw_native_preflight")) or {}
            parent = pf.get("parent") if isinstance(pf, dict) else None
            if isinstance(parent, str) and parent:
                allowed_bases = {parent}
        failures = compare(report, ctx["ticket"], candidate, trees, allowed_bases=allowed_bases)
        if failures is None:
            outcome = "reject" if ctx["stage"] == "mtw:verify:stage-1" else "regression"
            return dict(action="finalize", outcome=outcome, reasons=["new_or_changed_failure"], reported=False)
        required_cases = _required_test_cases(ctx.get("issue"))
        if required_cases and any(name in required_cases for name in failures):
            outcome = "reject" if ctx["stage"] == "mtw:verify:stage-1" else "regression"
            return dict(action="finalize", outcome=outcome, reasons=["required_case_excused_as_baseline"], reported=False)
        baseline_sha = report["base"]
        tracking = tracking_issue(
            worker, ctx, baseline_sha, failures,
            command=report.get("command"), environment=report.get("environment"), merge=merge,
        )
        if not worker._current_assignment(ctx, require_active=True):
            raise ValueError("ownership changed")
        summary = dict(ticket=ctx["ticket"], base=baseline_sha, trees=trees, issue=tracking["id"],
                       identifier=tracking["identifier"], count=len(failures), evidence=digest(report))
        worker._set_meta(worker.issue_id, "mtw_baseline_regression", json.dumps(summary, separators=(",", ":")))
        if not worker._current_assignment(ctx, require_active=True):
            raise ValueError("ownership changed")
    except Exception as exc:
        from queue_drain import IntakeClosed
        from multica_api import is_transient_transport_error

        if isinstance(exc, IntakeClosed) and "Closing intake snapshot" in str(exc):
            return dict(action="finalize", outcome="retry", reasons=["intake_closing_retry"], reported=False)
        if isinstance(exc, RuntimeError) and is_transient_transport_error(str(exc)):
            return dict(action="finalize", outcome="retry", reasons=["transient_transport_retry"], reported=False)
        if isinstance(exc, BaselineReportError):
            return dict(action="finalize", outcome="human", reasons=[exc.reason], reported=False)
        if isinstance(exc, (ValueError, KeyError, TypeError, OSError, RuntimeError)):
            return dict(action="finalize", outcome="human", reasons=["invalid_baseline_or_unconfirmed_followup"], reported=False)
        raise
    return None
