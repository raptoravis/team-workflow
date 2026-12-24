"""Unified exploration -> Issuebot intake handoff bridge for Orca Team Workflow.

Step 1 of the unified two-step architecture:
  - Exploration workers (QA workers / zero-token probes) stage structured findings
    (bug, opt, testcase, catalog) onto their exploration session (`otw:type:qa-session`)
    and hand off to `otw:stage:intake` without creating business issues directly.
  - Issuebot (or deterministic intake reconciliation) inspects staged drafts,
    deduplicates against open issues, creates deduplicated business issues via
    `finding_intake.create_finding_issue` under `otw:source:issuebot`, and records a
    ticket-bound `intake_receipt` + `done` to close the exploration session.
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import (
    SOURCE_QABOT,
    STAGE_INTAKE,
    TYPE_CATALOG,
    TYPE_QA_SESSION,
    TYPE_TESTCASE,
    encode_meta_comment,
    format_issue_title,
    format_utc,
    issue_matches_scope,
    normalize_issue_kind,
    valid_sha,
)
from finding_intake import create_finding_issue, intake_allowed
from github_api import GitHubClient
from installation_lock import request_recheck
from publisher_check import fetch_branch, git
from publisher_plan import inspect_catalog_at_tip, recommended_targets
from state_store import (
    ensure_safe_path,
    load_config,
    load_runtime_state,
    save_runtime_state,
    state_lock,
    write_json,
)
from verify_skill import (
    VERIFY_SKILL_MAINTAIN_MARKER,
    is_verify_skill_maintain_issue,
    probe_verify_skill_drift,
)
from worker_submit import result_file_path

DRAFT_MARKER_PREFIX = "OTW_INTAKE_DRAFT "
ALLOWED_STAGED_KINDS = ("bug", "opt", "testcase", "catalog")
VALID_PRIORITIES = ("P0", "P1", "P2")
VALID_TEST_LAYERS = ("unit", "integration", "e2e")


def normalize_staged_kind(kind: str) -> str:
    norm = normalize_issue_kind(kind)
    if norm not in ALLOWED_STAGED_KINDS:
        raise ValueError(f"Unsupported staged intake kind: {kind!r}; expected one of {ALLOWED_STAGED_KINDS}")
    return norm


def parse_intake_requests(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
    else:
        data = raw
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return None
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            return None
        did = entry.get("id")
        kind = entry.get("kind")
        title = entry.get("title")
        if (
            not isinstance(did, str)
            or not did.strip()
            or did in seen
            or kind not in ALLOWED_STAGED_KINDS
            or not isinstance(title, str)
            or not title.strip()
        ):
            return None
        if not (isinstance(entry.get("body"), str) and entry["body"].strip()):
            return None
        seen.add(did)
    return data


def parse_intake_receipt(
    raw: Any,
    *,
    expected_ticket: str | None = None,
    expected_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
    else:
        data = raw
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    ticket = data.get("ticket")
    if not isinstance(ticket, str) or not ticket.strip():
        return None
    if expected_ticket is not None and ticket != expected_ticket:
        return None
    results = data.get("results")
    if not isinstance(results, list):
        return None
    seen: set[str] = set()
    for row in results:
        if not isinstance(row, dict):
            return None
        did = row.get("draft_id")
        status = row.get("status")
        if not isinstance(did, str) or not did.strip() or did in seen:
            return None
        if status not in ("created", "duplicate", "draining", "skipped"):
            return None
        if status in ("created", "duplicate") and not row.get("issue_number"):
            return None
        seen.add(did)
    if expected_ids is not None and not expected_ids.issubset(seen):
        return None
    return data


def stage_finding(
    home: Path,
    *,
    issue_number: int,
    ticket: str,
    kind: str,
    title: str,
    description: str,
    priority: str | None = None,
    feature_id: str | None = None,
    test_layers: list[str] | None = None,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Stage one structured finding draft onto an active QA exploration session."""
    norm_kind = normalize_staged_kind(kind)
    formatted_title = format_issue_title(norm_kind, title)
    body = (description or "").strip()
    if not body:
        raise ValueError("Finding description cannot be empty")
    if priority is not None:
        priority = priority.strip().upper()
        if priority not in VALID_PRIORITIES:
            raise ValueError(f"Invalid priority: {priority!r}")
    layers: list[str] = []
    if test_layers:
        for layer in test_layers:
            val = layer.strip().lower()
            if val not in VALID_TEST_LAYERS:
                raise ValueError(f"Invalid test layer: {layer!r}")
            if val not in layers:
                layers.append(val)

    config = load_config(home)
    with state_lock(home):
        pre_state = load_runtime_state(home, config["scope"])
        pre_rec = (pre_state.get("issues") or {}).get(str(issue_number)) or {}
        aw = pre_rec.get("active_worker")
        if not isinstance(aw, dict) or aw.get("ticket") != ticket:
            raise ValueError(
                f"QA exploration ticket mismatch or inactive: active={(aw or {}).get('ticket') if isinstance(aw, dict) else None!r}, got={ticket!r}"
            )
        active_role = str(aw.get("role") or "").strip().lower()

    client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    issue = client.get_issue(issue_number)
    issue_labels = set(issue.get("label_names") or ())
    if TYPE_QA_SESSION not in issue_labels and TYPE_TESTCASE not in issue_labels:
        raise ValueError(
            f"Issue #{issue_number} is neither a QA exploration session ({TYPE_QA_SESSION}) nor a testcase work issue ({TYPE_TESTCASE})"
        )
    if TYPE_QA_SESSION in issue_labels:
        if active_role and active_role != "qa":
            raise ValueError(f"Role {active_role!r} may not stage exploration findings on #{issue_number}")
        staged_source = "qabot"
    else:
        if active_role and active_role not in ("test", "testcase"):
            raise ValueError(f"Role {active_role!r} may not stage testcase findings on #{issue_number}")
        if norm_kind != "bug":
            raise ValueError(f"Testcase worker may only stage 'bug' findings, got {norm_kind!r}")
        staged_source = "testbot"

    allowed, block_reason = intake_allowed(home, now=now)
    if not allowed and not (
        block_reason == "work_window_draining"
        and TYPE_TESTCASE in issue_labels
        and norm_kind == "bug"
    ):
        return {"status": "draining", "reason": block_reason}

    draft_id = uuid.uuid4().hex[:12]
    comment_header = f"{DRAFT_MARKER_PREFIX}{draft_id} {norm_kind} {formatted_title}"
    client.comment_issue(
        issue_number,
        f"{comment_header}\n\n{body}",
        meta={"scope": config["scope"], "event": "intake_draft", "draft_id": draft_id, "ticket": ticket, "kind": norm_kind},
    )

    with state_lock(home):
        state = load_runtime_state(home, config["scope"])
        rec = state.setdefault("issues", {}).setdefault(str(issue_number), {"issue_number": issue_number})
        aw = rec.get("active_worker")
        if not isinstance(aw, dict) or aw.get("ticket") != ticket:
            raise ValueError(
                f"QA exploration ticket mismatch or inactive: active={(aw or {}).get('ticket') if isinstance(aw, dict) else None!r}, got={ticket!r}"
            )

        existing = parse_intake_requests(rec.get("intake_requests"))
        items = list(existing["items"]) if existing and existing.get("ticket") == ticket else []
        item: dict[str, Any] = {
            "id": draft_id,
            "kind": norm_kind,
            "title": formatted_title,
            "body": body,
        }
        if priority:
            item["priority"] = priority
        if feature_id and feature_id.strip():
            item["feature_id"] = feature_id.strip()
        if layers:
            item["test_layers"] = layers
        items.append(item)
        payload = {
            "version": 1,
            "ticket": ticket,
            "source": staged_source,
            "items": items,
        }
        rec["intake_requests"] = payload
        save_runtime_state(home, state)
    return {"status": "staged", "draft_id": draft_id, "count": len(items), "item": item}


VALID_AFTER = ("done", "review", "human")


def handoff_to_issuebot(
    home: Path,
    *,
    issue_number: int,
    ticket: str,
    summary: str = "",
    wake: bool = True,
    after: str | None = None,
    base_sha: str | None = None,
    expected_tree: str | None = None,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Hand staged findings to Issuebot.

    - QA exploration session (default, `--after done`): `qa:intake` -> `otw:stage:intake` -> deterministic intake closes the session.
    - Testcase work issue (`--after review|human`): the staged defect drafts are deduplicated and created
      immediately by the deterministic Issuebot path, then the testcase worker result (`test:review` /
      `test:human`) is submitted so the issue continues through Review/Verify (or escalates to a human).
    """
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    rec = (state.get("issues") or {}).get(str(issue_number)) or {}
    reqs = parse_intake_requests(rec.get("intake_requests"))
    if not reqs or reqs.get("ticket") != ticket:
        raise ValueError("No staged intake requests found for this QA ticket")
    if after is not None and after not in VALID_AFTER:
        raise ValueError(f"Invalid --after {after!r}; choose from {VALID_AFTER}")
    if reqs.get("source") == "testbot":
        resolved_after = after or "human"
        if resolved_after not in ("review", "human"):
            raise ValueError("Testcase intake handoff requires --after review or human")
        ws = rec.get("workspace") if isinstance(rec.get("workspace"), dict) else {}
        eff_base = base_sha or ws.get("base_sha")
        if resolved_after == "review" and not valid_sha(eff_base):
            raise ValueError("Testcase --after review requires --base or a registered worktree base SHA")
        active = rec.get("active_worker") if isinstance(rec.get("active_worker"), dict) else {}
        if active.get("ticket") != ticket:
            raise ValueError("Testcase intake handoff ticket mismatch or inactive")
        role = str(active.get("role") or "test")
        from dev_checks import run_dev_checks
        from worker_submit import preflight_worker, submit_worker_result

        # Validate ticket/role and worktree snapshot checks BEFORE creating live GitHub bug issues.
        pre = preflight_worker(
            home,
            issue_number=issue_number,
            ticket=ticket,
            role=role,
            base_sha=eff_base if resolved_after == "review" else None,
            expected_tree=expected_tree if resolved_after == "review" else None,
        )
        if resolved_after == "review":
            wt_path = (pre.get("workspace") or {}).get("path")
            if not wt_path or not Path(wt_path).is_dir():
                raise ValueError("Testcase --after review requires a valid registered worktree")
            live_tree = git(wt_path, "write-tree")
            cur_cand = pre.get("candidate")
            if not (
                isinstance(cur_cand, dict)
                and cur_cand.get("ticket") == ticket
                and cur_cand.get("tree_sha") == live_tree
                and cur_cand.get("base_sha") == eff_base
            ):
                chk = run_dev_checks(
                    wt_path,
                    repository=config["repository"],
                    branch=config["branch"],
                    issue_number=issue_number,
                    ticket=ticket,
                    base_sha=str(eff_base),
                    state_dir=home,
                    auto_check=True,
                )
                if not chk.get("ok"):
                    raise ValueError(f"{role} worktree failed handoff snapshot checks: {chk.get('reasons')}")
        intake = process_pending_intake(home, issue_number=issue_number, gh=gh, now=now, bypass_window=True)
        receipt = intake["receipt"]
        submitted = submit_worker_result(
            home,
            issue_number=issue_number,
            ticket=ticket,
            role=role,
            outcome=resolved_after,
            summary=summary or f"已通过 Issuebot 统一提单处理 {len(reqs['items'])} 项缺陷草案。",
            human_action="decision" if resolved_after == "human" else None,
            base_sha=eff_base if resolved_after == "review" else None,
            expected_tree=expected_tree,
            gh=gh,
            wake=wake,
        )
        return {
            "status": "handoff",
            "ticket": ticket,
            "role": role,
            "outcome": resolved_after,
            "after": resolved_after,
            "count": len(reqs["items"]),
            "receipt": receipt,
            "envelope": submitted,
            "result": {k: submitted.get(k) for k in ("role", "outcome", "reason")},
        }
    if after not in (None, "done"):
        raise ValueError("QA exploration handoff only supports --after done")
    envelope = {
        "ticket": ticket,
        "issue": issue_number,
        "role": "qa",
        "outcome": "intake",
        "intake_requests": reqs,
        "summary": summary or f"已暂存 {len(reqs['items'])} 项发现草案，移交 Issuebot 统一查重提单。",
        "submitted_at": format_utc(datetime.now(timezone.utc)),
    }
    write_json(result_file_path(home, ticket), envelope)
    request_recheck(home, issue_number=issue_number, ticket=ticket)
    if wake:
        try:
            from dispatcher import wake_dispatch

            wake_dispatch(home, delay_seconds=1.0, background=True)
        except Exception:
            pass
    return {"status": "handoff", "ticket": ticket, "role": "qa", "outcome": "intake", "count": len(reqs["items"]), "envelope": envelope}


def inspect_handoff(home: Path, *, issue_number: int, ticket: str | None = None) -> dict[str, Any]:
    """Read staged findings for an exploration session in `otw:stage:intake`."""
    config = load_config(home)
    state = load_runtime_state(home, config["scope"])
    rec = (state.get("issues") or {}).get(str(issue_number)) or {}
    if ticket and isinstance(rec.get("active_worker"), dict) and rec["active_worker"].get("ticket") != ticket:
        raise ValueError("Issuebot intake handoff ticket mismatch")
    reqs = parse_intake_requests(rec.get("intake_requests"))
    if not reqs:
        raise ValueError(f"Missing or malformed intake_requests on issue #{issue_number}")
    return {
        "issue_number": issue_number,
        "source": reqs.get("source") or "qabot",
        "items": list(reqs["items"]),
    }


def submit_as_issuebot(
    home: Path,
    *,
    kind: str,
    title: str,
    body: str,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
    bypass_window: bool = False,
    source_issue: int | None = None,
    source_ticket: str | None = None,
) -> dict[str, Any]:
    """Create one deduplicated business issue under Issuebot identity (`otw:source:issuebot`)."""
    eff_bypass = bypass_window
    if source_issue is not None:
        inspected = inspect_handoff(home, issue_number=int(source_issue), ticket=source_ticket)
        if not str(inspected.get("source") or "").startswith("probe:"):
            eff_bypass = True
    res = create_finding_issue(
        home,
        kind=kind,
        title=title,
        body=body,
        source="issuebot",
        gh=gh,
        now=now,
        bypass_window_for_followup=eff_bypass,
    )
    if res.get("blocked"):
        return {"status": "draining", "reason": res.get("reason")}
    if res.get("duplicate"):
        return {
            "status": "duplicate",
            "issue_number": res["issue_number"],
            "title": res["title"],
            "url": res.get("url"),
        }
    return {
        "status": "created",
        "issue_number": res["issue_number"],
        "kind": normalize_issue_kind(kind),
        "title": res["title"],
        "labels": res.get("labels", []),
        "url": res.get("url"),
    }


def finalize_handoff(
    home: Path,
    *,
    issue_number: int,
    ticket: str,
    results: list[dict[str, Any]],
    gh: GitHubClient | None = None,
    wake: bool = True,
    write_result_envelope: bool = True,
) -> dict[str, Any]:
    """Validate receipt, post summary comment, and record `intake_receipt` + `issue:done`."""
    config = load_config(home)
    client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    with state_lock(home):
        state = load_runtime_state(home, config["scope"])
        rec = state.setdefault("issues", {}).setdefault(str(issue_number), {"issue_number": issue_number})
        reqs = parse_intake_requests(rec.get("intake_requests"))
        if not reqs:
            raise ValueError("Missing or malformed intake_requests")
        expected_ids = {item["id"] for item in reqs["items"]}
        receipt = {"version": 1, "ticket": ticket, "results": results}
        if not parse_intake_receipt(receipt, expected_ticket=ticket, expected_ids=expected_ids):
            raise ValueError("Incomplete or invalid intake receipt; every staged draft_id must be accounted for")
        rec["intake_receipt"] = receipt
        save_runtime_state(home, state)

    lines = ["**[OTW Issuebot 统一提单回执]**"]
    for row in results:
        num = row.get("issue_number")
        ident = f"#{num}" if num else "-"
        note = f"（{row['note']}）" if row.get("note") else ""
        lines.append(f"- `{row['draft_id']}`: `{row['status']}` → {ident}{note}")
    client.comment_issue(
        issue_number,
        "\n".join(lines),
        meta={"scope": config["scope"], "event": "intake_receipt", "ticket": ticket},
    )
    if write_result_envelope:
        envelope = {
            "ticket": ticket,
            "issue": issue_number,
            "role": "issue",
            "outcome": "done",
            "intake_receipt": receipt,
            "summary": f"统一查重处理 {len(results)} 项草案完成。",
            "submitted_at": format_utc(datetime.now(timezone.utc)),
        }
        write_json(result_file_path(home, ticket), envelope)
        request_recheck(home, issue_number=issue_number, ticket=ticket)
    if wake:
        try:
            from dispatcher import wake_dispatch

            wake_dispatch(home, delay_seconds=1.0, background=True)
        except Exception:
            pass
    return {"status": "done", "ticket": ticket, "receipt": receipt}


def process_pending_intake(
    home: Path,
    *,
    issue_number: int,
    gh: GitHubClient | None = None,
    now: datetime | None = None,
    bypass_window: bool | None = None,
) -> dict[str, Any]:
    """Deterministically execute Issuebot deduplication & creation for a session in STAGE_INTAKE with zero LLM tokens."""
    config = load_config(home)
    client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    inspected = inspect_handoff(home, issue_number=issue_number)
    eff_bypass = (
        not str(inspected.get("source") or "").startswith("probe:")
        if bypass_window is None
        else bool(bypass_window)
    )
    ticket = f"det-intake-{issue_number}-{uuid.uuid4().hex[:8]}"
    results: list[dict[str, Any]] = []
    for item in inspected["items"]:
        extra_lines: list[str] = []
        if item.get("priority"):
            extra_lines.append(f"- 模块优先级：`{item['priority']}`")
        if item.get("feature_id"):
            extra_lines.append(f"- 目标功能：`{item['feature_id']}`")
        if item.get("test_layers"):
            extra_lines.append(f"- 测试层级：`{', '.join(item['test_layers'])}`")
        full_body = item["body"]
        if extra_lines:
            full_body = "\n".join(extra_lines) + "\n\n" + full_body
        sub = submit_as_issuebot(
            home,
            kind=item["kind"],
            title=item["title"],
            body=full_body,
            gh=client,
            now=now,
            bypass_window=eff_bypass,
        )
        row: dict[str, Any] = {"draft_id": item["id"], "status": sub["status"]}
        if sub.get("issue_number"):
            row["issue_number"] = sub["issue_number"]
        results.append(row)
    return finalize_handoff(
        home,
        issue_number=issue_number,
        ticket=ticket,
        results=results,
        gh=client,
        wake=False,
        write_result_envelope=False,
    )


def _create_probe_intake_session(
    home: Path,
    config: dict[str, Any],
    client: GitHubClient,
    *,
    probe_mode: str,
    title: str,
    draft_item: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    if dry_run:
        return {
            "status": "would_probe",
            "probe": probe_mode,
            "draft_kind": draft_item["kind"],
            "draft_title": draft_item["title"],
        }
    nonce = uuid.uuid4().hex[:12]
    scope = config["scope"]
    req_payload = {
        "version": 1,
        "ticket": f"probe.{nonce}",
        "source": f"probe:{probe_mode}",
        "items": [draft_item],
    }
    meta = encode_meta_comment({"scope": scope, "source": "probe", "probe": probe_mode})
    body = "\n".join([
        f"OTW_QA_SESSION {scope} {nonce}",
        f"- 仓库：`{config['repository']}`（目标分支 `{config['branch']}`）",
        f"- 探索模式：`qa_mode=probe_{probe_mode}`（零 Token 确定性探针，移交 Issuebot 统一查重提单）",
        f"- 草案类型：`{draft_item['kind']}`",
        f"- 草案标题：`{draft_item['title']}`",
        "",
        draft_item["body"],
        "",
        meta,
    ])
    created = client.create_issue(
        title=title,
        body=body,
        labels=[TYPE_QA_SESSION, SOURCE_QABOT, STAGE_INTAKE],
    )
    inum = int(created["number"])
    with state_lock(home):
        state = load_runtime_state(home, scope)
        rec = state.setdefault("issues", {}).setdefault(str(inum), {"issue_number": inum})
        rec["stage"] = STAGE_INTAKE
        rec["work_type"] = TYPE_QA_SESSION
        rec["intake_requests"] = req_payload
        save_runtime_state(home, state)
    request_recheck(home, issue_number=inum, ticket=req_payload["ticket"])
    return {
        "status": "probed",
        "probe": probe_mode,
        "session_issue": inum,
        "draft_kind": draft_item["kind"],
        "draft_title": draft_item["title"],
    }


def probe_catalog_and_testcase_intake(
    home: Path,
    *,
    gh: GitHubClient | None = None,
    tip_override: str | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Zero-token deterministic probe for incremental catalog updates and uncovered/stale testcase gaps."""
    allowed, block_reason = intake_allowed(home, now=now)
    if not allowed:
        return {"status": "draining", "reason": block_reason}
    config = load_config(home)
    repo = Path(config["repo_dir"]).expanduser().resolve()
    if not repo.is_dir():
        return {"status": "idle", "reason": "repo_missing"}
    tip = tip_override or ""
    if not valid_sha(tip):
        try:
            fetched = fetch_branch(repo, config["branch"], timeout=30)
            if valid_sha(fetched):
                tip = fetched
        except Exception:
            pass
    if not valid_sha(tip):
        tip = git(repo, "rev-parse", "HEAD", check=False)
    if not valid_sha(tip):
        return {"status": "idle", "reason": "invalid_tip"}

    summary = inspect_catalog_at_tip(
        repo,
        repository=config["repository"],
        branch=config["branch"],
        scope=config["scope"],
        tip=tip,
        playwright_root=str(config.get("playwright_root") or ""),
        playwright_test_dir=str(config.get("playwright_test_dir") or "tests/e2e"),
    )
    client = gh or GitHubClient(config["repository"], cwd=config["repo_dir"])
    open_issues = [
        i for i in client.list_issues(state="open", limit=500)
        if issue_matches_scope(i, config.get("scope"))
    ]

    # 1. Incremental Feature Catalog update (at most 1 open catalog issue / probe per scope).
    scan_publish = config.get("scan_publish", "split")
    needs_catalog = summary.get("status") in ("missing", "behind", "invalid") or (
        summary.get("status") == "valid" and not summary.get("features")
    )
    if scan_publish in ("split", "allow") and needs_catalog:
        has_open_catalog = any(TYPE_CATALOG in (i.get("label_names") or ()) for i in open_issues)
        has_open_probe = any("qa_mode=probe_catalog" in str(i.get("body") or "") for i in open_issues)
        if not has_open_catalog and not has_open_probe:
            short_tip = tip[:8]
            old_head = summary.get("head") or "none"
            draft_title = format_issue_title("catalog", f"更新功能清单 ({short_tip})")
            body = "\n".join([
                "### 目标与范围",
                f"- 目标分支：`{config['branch']}`",
                f"- 目标提交：`{tip}`（上一清单基线：`{old_head}`，当前状态：`{summary.get('status')}`）",
                f"- 清单路径：`{summary.get('path') or '.otw/features/index.json'}`",
                f"- 发布模式：`{scan_publish}`",
                "",
                "### 验收标准",
                "- 仅修改 `.otw/features/**`（严禁改动业务源码或测试代码），排除 `.otw/features/**` 与 `.otw/tests/**` 自身提交。",
                "- 标注每个功能的 `priority`（P0/P1/P2）及稳定 feature ID，通过 `feature_catalog.py` 确定性校验。",
                "- 通过后直接进入 Verify 确定性校验与 PR/合并交付（跳过代码 Review）。",
            ])
            return _create_probe_intake_session(
                home,
                config,
                client,
                probe_mode="catalog",
                title=format_issue_title("qa", f"probe:catalog:{short_tip}"),
                draft_item={"id": f"cat-{short_tip}", "kind": "catalog", "title": draft_title, "priority": "P0", "body": body},
                dry_run=dry_run,
            )

    # 2. Uncovered / stale Testcase gaps (P0 > P1 > P2, capped at 3 open testcase issues).
    #    Testcase issues publish test commits, so draft them only when the installation authorizes publication.
    test_publish = config.get("test_publish", "deny")
    open_testcases_all = [i for i in open_issues if TYPE_TESTCASE in (i.get("label_names") or ())]
    open_verify_skill = [i for i in open_testcases_all if is_verify_skill_maintain_issue(i)]
    open_testcases = [i for i in open_testcases_all if not is_verify_skill_maintain_issue(i)]
    if test_publish == "allow" and summary.get("status") in ("valid", "behind"):
        has_open_probe = any("qa_mode=probe_testcase" in str(i.get("body") or "") for i in open_issues)
        if len(open_testcases) < 3 and not has_open_probe:
            targets = recommended_targets(repo, config["scope"], summary, limit=5)
            open_text = "\n".join(f"{i.get('title', '')} {i.get('body', '')}" for i in open_testcases)
            selected = next(
                (
                    t
                    for t in targets
                    if t.get("id")
                    and not re.search(
                        rf"(?<![A-Za-z0-9._-]){re.escape(str(t['id']).strip())}(?![A-Za-z0-9._-])",
                        open_text,
                    )
                ),
                None,
            )
            if selected is not None:
                fid = str(selected["id"]).strip()
                prio = str(selected.get("priority") or "P1")
                status_tag = str(selected.get("status") or "missing")
                layers = ["unit", "integration", "e2e"]
                draft_title = format_issue_title("testcase", f"[{prio}] {fid} 补充自动化测试用例")
                body = "\n".join([
                    "### 目标与范围",
                    f"- 功能 ID：`{fid}`（{selected.get('name') or fid}）",
                    f"- 重要度：`{prio}` ｜ 当前覆盖状态：`{status_tag}`",
                    f"- 分类：`{selected.get('category') or '-'}` ｜ 目标提交：`{tip}`",
                    f"- 建议测试层级：{', '.join(layers)}（按功能特性补齐单测、集成测试和/或 E2E，并更新 `.otw/tests/manifest.json`）",
                    "",
                    "### 验收标准",
                    "- 严禁修改业务源码；仅允许在测试白名单路径与 `.otw/tests/manifest.json` 内新增/修复用例。",
                    "- 全部受影响与新增测试在干净工作树全绿通过，不得跳过或削弱断言。",
                    "- 若实测发现真实产品缺陷，不越权修改业务代码，记录复现证据另提 bug 单。",
                    "- 通过 Review 代码审查与 Verify PR/CI 门禁后合并。",
                ])
                return _create_probe_intake_session(
                    home,
                    config,
                    client,
                    probe_mode="testcase",
                    title=format_issue_title("qa", f"probe:testcase:{fid}"),
                    draft_item={
                        "id": f"tc-{fid[:24]}",
                        "kind": "testcase",
                        "title": draft_title,
                        "priority": prio,
                        "feature_id": fid,
                        "test_layers": layers,
                        "body": body,
                    },
                    dry_run=dry_run,
                )

    # 3. Automatic `.otw/verify/` skill bootstrap or drift maintenance (at most 1 open verify-skill issue).
    has_open_vs_probe = any("qa_mode=probe_verify_skill" in str(i.get("body") or "") for i in open_issues)
    if test_publish == "allow" and not open_verify_skill and not has_open_vs_probe:
        vs_probe = probe_verify_skill_drift(repo, rev=tip)
        if isinstance(vs_probe, dict) and vs_probe.get("needs_maintain"):
            short_tip = tip[:8]
            prio = str(vs_probe.get("priority") or "P1")
            v_dir = str(vs_probe.get("dir") or ".otw/verify")
            is_create = vs_probe.get("action") == "create" or vs_probe.get("status") == "missing"
            if is_create:
                draft_title = format_issue_title("testcase", f"[{prio}] 初始化验证技能 {v_dir} ({short_tip})")
                body_lines = [
                    f"{VERIFY_SKILL_MAINTAIN_MARKER} create",
                    "",
                    "### 目标与范围",
                    f"- 目标分支：`{config['branch']}` ｜ 目标提交：`{tip}`",
                    f"- 当前状态：`missing`（目标仓库尚无 `{v_dir}/SKILL.md`，执行首次初始化创建）",
                    f"- 功能清单 `.otw/features/index.json`：{'已存在（优先引用，勿另建重复功能清单）' if vs_probe.get('feature_catalog_present') else f'不存在（可在 `{v_dir}/features/` 补充核心 P0 旅程）'}",
                    "",
                    "### 验收标准",
                    f"- 仅允许新增/修改目标仓库 `{v_dir}/**`（严禁改动业务源码或单元/集成/E2E 测试代码）。",
                    f"- 先运行 `verify_skill.py guide --mode create --repo-dir <工作树>`，生成 `{v_dir}/SKILL.md` 与 `{v_dir}/manifest.json`（`last_verified_sha` 填入当前已实测基线提交，严禁硬编码凭据或占位符）。",
                    f"- 交付前必须按新生成的 `{v_dir}/SKILL.md` 端到端实测一遍（Launch → Doctor → Drive → 仓库外 Evidence → Cleanup，并确认清理后证据完整留存）。",
                    "- 通过 `dev_checks.py`（自动执行 `verify_skill.py validate --strict`）并经 Review 代码审查与 Verify PR/CI 门禁合入。",
                ]
            else:
                old_sha = vs_probe.get("last_verified_sha") or "none"
                reasons_str = ", ".join(vs_probe.get("reasons") or [str(vs_probe.get("status") or "stale")])
                changed_sample = list(vs_probe.get("high_signal_paths") or vs_probe.get("changed_paths") or [])[:12]
                draft_title = format_issue_title("testcase", f"[{prio}] 维护验证技能 {v_dir} ({short_tip})")
                body_lines = [
                    f"{VERIFY_SKILL_MAINTAIN_MARKER} maintain",
                    "",
                    "### 目标与范围",
                    f"- 目标分支：`{config['branch']}` ｜ 目标提交：`{tip}`",
                    f"- 上次验证基线：`{old_sha}` ｜ 漂移状态：`{vs_probe.get('status')}`（触发原因：`{reasons_str}`）",
                    f"- 累计提交：`{vs_probe.get('commits', 0)}` ｜ 变更文件数：`{vs_probe.get('changed_count', 0)}`",
                ]
                if changed_sample:
                    body_lines.append(f"- 重点变更路径：`{', '.join(changed_sample)}`")
                body_lines.extend([
                    "",
                    "### 验收标准",
                    f"- 仅允许修改目标仓库 `{v_dir}/**`（严禁改动业务源码或单元/集成/E2E 测试代码）。",
                    "- 先运行 `verify_skill.py guide --mode maintain --repo-dir <工作树>`，完成源码增量核查与必做的 Live Pass（异常后必跑 Doctor、Cleanup 后核实树外证据仍保留、失败残留必清理）。",
                    f"- 修复过时的启动命令、健康检查、驱动配方或 helpers 后重新 Live Pass 验证；即使源码与实测均无漂移，也须推进 `{v_dir}/manifest.json` 的 `last_verified_sha` 至当前已实测基线提交。",
                    "- 若 Live Pass 发现真实产品回归，严禁弱化或删除验证路径，须通过 `intake_handoff.py` 交 Issuebot 另提 `bug` 单。",
                    "- 通过 `dev_checks.py`（自动执行 `verify_skill.py validate --strict`）并经 Review 代码审查与 Verify PR/CI 门禁合入。",
                ])
            return _create_probe_intake_session(
                home,
                config,
                client,
                probe_mode="verify_skill",
                title=format_issue_title("qa", f"probe:verify-skill:{short_tip}"),
                draft_item={
                    "id": f"vs-{short_tip}",
                    "kind": "testcase",
                    "title": draft_title,
                    "priority": prio,
                    "body": "\n".join(body_lines),
                },
                dry_run=dry_run,
            )
    return {"status": "idle", "tip": tip, "catalog_status": summary.get("status")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)

    p_stage = sub.add_parser("stage", help="Stage a finding draft on the active QA exploration session")
    p_stage.add_argument("--issue", required=True, type=int)
    p_stage.add_argument("--ticket", required=True)
    p_stage.add_argument("--kind", choices=("bug", "opt", "refactor", "testcase", "test", "catalog"), required=True)
    p_stage.add_argument("--title", required=True)
    p_stage.add_argument("--description-file", required=True, type=Path)
    p_stage.add_argument("--priority", choices=VALID_PRIORITIES)
    p_stage.add_argument("--feature-id")
    p_stage.add_argument("--test-layers", help="Comma-separated layers: unit,integration,e2e")

    p_handoff = sub.add_parser("handoff", help="Complete QA exploration and hand off staged drafts to Issuebot")
    p_handoff.add_argument("--issue", required=True, type=int)
    p_handoff.add_argument("--ticket", required=True)
    p_handoff.add_argument("--after", choices=VALID_AFTER, help="Post-intake transition: done (QA session), review or human (testcase worker)")
    p_handoff.add_argument("--base", help="Registered worktree base SHA, required for testcase --after review")
    p_handoff.add_argument("--expected-tree", help="Optional expected git write-tree SHA for testcase --after review")
    p_handoff.add_argument("--no-wake", action="store_true")

    p_inspect = sub.add_parser("inspect", help="Inspect staged finding drafts on an otw:stage:intake session")
    p_inspect.add_argument("--issue", required=True, type=int)
    p_inspect.add_argument("--ticket", default=None)

    p_submit = sub.add_parser("submit", help="Create one deduplicated business issue as Issuebot")
    p_submit.add_argument("--kind", choices=("bug", "feature", "opt", "refactor", "testcase", "test", "catalog"), required=True)
    p_submit.add_argument("--title", required=True)
    p_submit.add_argument("--description-file", required=True, type=Path)
    p_submit.add_argument("--source-issue", type=int, default=None, help="Active otw:stage:intake carrier issue number")
    p_submit.add_argument("--source-ticket", default=None, help="Active Issuebot ticket on --source-issue")

    p_fin = sub.add_parser("finalize", help="Record Issuebot intake receipt and complete the exploration session")
    p_fin.add_argument("--issue", required=True, type=int)
    p_fin.add_argument("--ticket", required=True)
    p_fin.add_argument("--receipt-file", required=True, type=Path)
    p_fin.add_argument("--no-wake", action="store_true")

    p_probe = sub.add_parser("probe", help="Zero-token probe for incremental catalog updates and testcase gaps")
    p_probe.add_argument("--tip", default=None)

    args = parser.parse_args(argv)
    home = ensure_safe_path(args.state_dir.expanduser())

    if args.action == "stage":
        layers = [x for x in (args.test_layers or "").split(",") if x.strip()]
        desc_path = ensure_safe_path(args.description_file.expanduser(), must_exist=True)
        res = stage_finding(
            home,
            issue_number=args.issue,
            ticket=args.ticket,
            kind=args.kind,
            title=args.title,
            description=desc_path.read_text(encoding="utf-8-sig"),
            priority=args.priority,
            feature_id=args.feature_id,
            test_layers=layers,
        )
    elif args.action == "handoff":
        res = handoff_to_issuebot(
            home,
            issue_number=args.issue,
            ticket=args.ticket,
            wake=not args.no_wake,
            after=args.after,
            base_sha=args.base,
            expected_tree=args.expected_tree,
        )
        envelope = res.get("envelope") or {
            "ticket": args.ticket,
            "outcome": res["outcome"],
            "summary": f"staged {res['count']} items",
        }
        print("OTW_WORKER_RESULT " + json.dumps(envelope, ensure_ascii=False, separators=(",", ":")))
        return 0
    elif args.action == "inspect":
        res = inspect_handoff(home, issue_number=args.issue, ticket=args.ticket)
    elif args.action == "submit":
        desc_path = ensure_safe_path(args.description_file.expanduser(), must_exist=True)
        res = submit_as_issuebot(
            home,
            kind=args.kind,
            title=args.title,
            body=desc_path.read_text(encoding="utf-8-sig"),
            source_issue=args.source_issue,
            source_ticket=args.source_ticket,
        )
    elif args.action == "probe":
        res = probe_catalog_and_testcase_intake(home, tip_override=args.tip)
    else:
        rcpt_path = ensure_safe_path(args.receipt_file.expanduser(), must_exist=True)
        raw_receipt = json.loads(rcpt_path.read_text(encoding="utf-8-sig"))
        results = raw_receipt["results"] if isinstance(raw_receipt, dict) and "results" in raw_receipt else raw_receipt
        res = finalize_handoff(
            home,
            issue_number=args.issue,
            ticket=args.ticket,
            results=results,
            wake=not args.no_wake,
        )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
