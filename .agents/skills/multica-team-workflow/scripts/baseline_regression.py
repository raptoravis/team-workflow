"""Regression evidence and follow-ups. Never replaces required check receipts."""

import json
from pathlib import Path
import subprocess

import differential
from check_runtime import digest
from multica_api import hydrate_descriptions, issue_title, uncached_reads
from native_contract import VERIFY_BUG_SOURCE_LABEL, parse_candidate
from queue_drain import closed, marked_body, reserve_intake
from workflow_admin import project_issues


FOLLOWUP_LABELS = ("mtw:type:bug", "mtw:attempt:0", VERIFY_BUG_SOURCE_LABEL)

POLICY = (
    "MTW_BASELINE_REGRESSION 1 先核最新验收记录并复跑原失败。differential_required=true 必交独立 rounds 全量记录。"
    "额外回归仅稳定、无关的既有失败按 baseline_report_format 跟踪。新增或恶化报 reject/regression。"
    "缺证据先补查，波动按 acceptance_retry 排障，不得跳过失败项。"
)

REPORT_FORMAT = (
    "额外回归用相同命令、依赖、数据、环境对照 BASE 和本轮各目标，核对未削弱测试，记录命令、环境和日志位置。"
    "finalize --baseline-report 树外 JSON 含 ticket、base（完整 BASE）、command、environment、baseline、targets。"
    "baseline 为 {用例ID:脱敏失败特征}，targets 为 {完整TREE:{用例ID:脱敏失败特征}}，"
    "包含每个已验目标树。pytest 用 tests/文件.py::函数[参数]，特征保留断言、期望和实际值，"
    "仅消除行号、临时路径等无关差异。用例ID和特征均须单行且不超过 500 字符，"
    "超长特征保留异常类型、断言、期望和实际值并按同一规则截短。失败特征须逐项完全相同。"
    "脚本复用或创建 mtw:[bug] 跟踪单，成功后回读 mtw_baseline_regression.identifier 并在原单注明单号。"
    "reported=false 按 outcome 处理，禁止去掉报告重试。"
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


def _required_failure(issue, failures):
    # An explicitly required pytest file or unparameterized case also covers its children.
    def normalized(name):
        return name.replace("\\", "/").removeprefix("./")

    required = {normalized(name) for name in _required_test_cases(issue)}
    return any(normalized(name) == key or normalized(name).startswith((key + "::", key + "["))
               for key in required for name in failures)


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

    desc_cache = {}

    def _hydrate_open(open_rows, expected_nonce=None):
        to_fetch = []
        for row in open_rows:
            if isinstance(row.get("description"), str):
                continue
            cache_key = (row["id"], row.get("updated_at"), row.get("revision"))
            if row.get("updated_at") is not None and cache_key in desc_cache:
                row["description"] = desc_cache[cache_key]
                continue
            if not expected_nonce:
                lbls = _issue_label_names(row)
                kinds = {n for n in lbls if n.startswith("mtw:type:")}
                if kinds and "mtw:type:bug" not in kinds:
                    row["description"] = ""
                    continue
            to_fetch.append(row)
        if to_fetch:
            with uncached_reads():
                hydrate_descriptions(to_fetch, api)
            for row in to_fetch:
                if isinstance(row.get("description"), str) and row.get("updated_at") is not None:
                    desc_cache[(row["id"], row.get("updated_at"), row.get("revision"))] = row["description"]

    def find(expected_nonce=None):
        nonlocal has_partial
        matches = []
        cross_matches = []
        fields = "id,project_id,identifier,title,status,status_category,creator_type,creator_id,created_at,updated_at,revision,labels,metadata"
        open_rows = [
            row for row in project_issues({"project": worker.project}, api, fields=fields)
            if row["id"] != worker.issue_id and not closed(row)
        ]
        _hydrate_open(open_rows, expected_nonce=expected_nonce)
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
            with uncached_reads():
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
            with uncached_reads():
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
    rechecked_existing = None

    def _before_create_gate():
        nonlocal has_partial, rechecked_existing
        has_partial = False
        rechecked_existing = find()
        if rechecked_existing is None and not worker._current_assignment(ctx, require_active=True):
            raise ValueError("ownership changed")

    with reserve_intake(
        api,
        worker.project,
        worker.scope,
        owner="followup:" + worker.agent_id,
        followup_issue=worker.issue_id,
        before_create=_before_create_gate,
        **ctrl_kw,
    ) as nonce:
        if rechecked_existing:
            return rechecked_existing
        marker = scoped_marker if has_partial else base_marker
        ref = ctx["issue"].get("identifier") or worker.issue_id
        title = issue_title(f"[基线回归] 修复 {ref} 验收发现的既有测试失败", "bug")
        sections = [
            f"来源 [{ref}](mention://issue/{worker.issue_id})，基线 {base}。"
            "核实以下回归用例的预期，修复原有失败并在相同环境复测，对照日志见原单验收记录。",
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
        row = None
        if created_id:
            direct = api("issue", "get", created_id)
            if isinstance(direct, dict) and direct.get("id") == created_id and not closed(direct):
                d_lines = (direct.get("description") or "").splitlines()
                if (direct.get("project_id") == worker.project
                        and direct.get("workspace_id") == worker.workspace
                        and (base_marker in d_lines or scoped_marker in d_lines)
                        and all("MTW_TEST " + name in d_lines for name in failures)
                        and f"MTW_FOLLOWUP {nonce}" in d_lines):
                    row = direct
        if row is None:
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


def load_report(path, worktree):
    try:
        source = Path(path).resolve(strict=True)
    except OSError as err:
        raise BaselineReportError("missing_baseline_report", "missing report") from err
    if (source.is_relative_to(Path(worktree).resolve()) or not source.is_file()
            or source.stat().st_size > 4 * 1024 * 1024):
        raise BaselineReportError("unsafe_baseline_report", "unsafe report")
    try:
        report = json.loads(source.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError) as err:
        raise BaselineReportError("invalid_baseline_report_json", "invalid report json") from err
    if not isinstance(report, dict) or ("rounds" not in report and source.stat().st_size > 131072):
        raise BaselineReportError("unsafe_baseline_report", "unsafe report")
    return report


def dev_evidence(path, issue, ticket, candidate, worktree):
    report = load_report(path, worktree)
    if "baseline" in report or "targets" in report:
        raise ValueError("Use rounds only for the Dev comparison")
    stamp, failures = differential.compare(report, issue, ticket, candidate, [candidate["tree"]])
    if not failures or _required_failure(issue, failures):
        raise ValueError("Dev differential requires non-mandatory baseline failures")
    return json.dumps(stamp, separators=(",", ":"))


def record(worker, ctx, proof, path, *, merge=None, comment=None):
    try:
        is_stage2 = (ctx["stage"] == "mtw:verify:stage-2")
        candidate = parse_candidate(ctx["meta"].get("mtw_candidate"), allow_legacy=is_stage2)
        if not candidate and is_stage2:
            from native_verify import parse_published
            pub = parse_published(ctx["meta"].get("mtw_published", ""), allow_legacy=True)
            candidate = pub["tested"]["candidate"] if pub else None
        expected = differential.marker(ctx["meta"], candidate)
        if path is None and not expected:
            return None
        report = load_report(path, ctx["worktree"]) if path is not None else {}
        if expected and "rounds" not in report:
            raise differential.EvidenceError("missing_differential_report")
        trees = [r["tree"] for r in proof]
        parent = None
        allowed_bases = None
        if is_stage2:
            from native_verify import parse_json_str
            pf = parse_json_str(ctx["meta"].get("mtw_native_preflight")) or {}
            parent = pf.get("parent") if isinstance(pf, dict) else None
            if isinstance(parent, str) and parent:
                allowed_bases = {parent}
        if "rounds" in report:
            if not comment:
                raise differential.EvidenceError("missing_differential_comment")
            if is_stage2 and not parent:
                raise differential.EvidenceError("missing_differential_parent")
            _, failures = differential.compare(
                report, ctx["issue"], ctx["ticket"], candidate, trees, parent=parent, expected=expected,
            )
            # Upstream check receipts and supplemental failures retain their own evidence.
            if "targets" in report or "baseline" in report or any(r.get("upstream_failed") for r in proof):
                extra = compare(report, ctx["ticket"], candidate, trees, allowed_bases=allowed_bases)
                if extra is None or failures.keys() & extra.keys():
                    raise differential.EvidenceError("new_or_changed_failure", regression=True)
                failures.update(extra)
            if not failures:
                return None
        else:
            failures = compare(report, ctx["ticket"], candidate, trees, allowed_bases=allowed_bases)
        if failures is None:
            outcome = "reject" if ctx["stage"] == "mtw:verify:stage-1" else "regression"
            return dict(action="finalize", outcome=outcome, reasons=["new_or_changed_failure"], reported=False)
        if _required_failure(ctx.get("issue"), failures):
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
        worker._set_meta(worker.issue_id, "mtw_baseline_regression", json.dumps(summary, separators=(",", ":")),
                         ticket=ctx["ticket"])
        if not worker._current_assignment(ctx, require_active=True):
            raise ValueError("ownership changed")
    except differential.EvidenceError as exc:
        outcome = ("regression" if merge else "reject") if exc.regression else "human"
        return dict(action="finalize", outcome=outcome, reasons=[exc.reason], reported=False)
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
