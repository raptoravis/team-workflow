"""Validate OTW Scanbot feature catalog (v1 single-file and v2 split-part formats)."""

from __future__ import annotations

import argparse
import copy
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from contracts import (
    CATALOG_FORMAT_V1,
    CATALOG_FORMAT_V2,
    CATALOG_INDEX_PATH,
    CATALOG_PART_FORMAT,
    CATALOG_PARTS_ROOT,
    TEST_MANIFEST_FORMAT,
    TEST_MANIFEST_PATH,
    canonical_repo,
    valid_sha,
)
from publisher_check import git
from qa_paths import is_doki_target, marker as qa_path_marker, paths_for, read_marker, validate_paths
from session_cache import current_session
from state_store import ensure_safe_path

FEATURE_PRIORITIES = ("P0", "P1", "P2")
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
_TEST_STATUS_ORDER = {"stale": 0, "missing": 1, "unverified": 2, "partial": 3, "blocked": 4}

_SECONDARY_FEATURE_RE = re.compile(
    r"(?:^|[\s/._·\-:])(?:"
    r"telemetry|analytics|posthog|metrics|tracking|promo|campaign|ad-landing|landing|banner|"
    r"marketing|seo|admin|ops|rbac|moderation|appeals?|audit|docs?|documentation|"
    r"theme|styles?|i18n|locales?|localization|settings?|preferences?|misc|other|"
    r"scripts?|tools?|utils?|helpers?|examples?|demos?|sandbox|fixtures?|mocks?|benchmarks?"
    r")(?:$|[\s/._·\-:])|"
    r"(?:埋点|统计|遥测|运营|后台|(?:后台|运营|内容|系统|站点)管理|审核|申诉|推广|活动|落地页|营销|主题|样式|多语言|本地化|设置|文案|杂项|辅助|脚本|工具|示例)",
    re.I,
)
_CORE_FEATURE_RE = re.compile(
    r"(?:^|[\s/._·\-:])(?:"
    r"core|engine|kernel|runtime|domain|auth|login|oauth|session|account|"
    r"billing|payment|checkout|order|ledger|subscription|wallet|credit|quota|"
    r"gameplay|dialogue|story|play|playtest|chat|combat|quest|quests|character|"
    r"creator|editor|draft|publish|workflow|dispatch|scheduler|save|transfer"
    r")(?:$|[\s/._·\-:])|"
    r"(?:核心|主链路|主流程|玩法|对话|剧情|剧本|创作|编辑|发布|鉴权|登录|账号|"
    r"支付|计费|结账|账本|订单|会员|存档|引擎|调度|工作流)",
    re.I,
)


def feature_priority_rank(category: str, feature: Any, part_path: str | None = None) -> tuple[int, str]:
    """Return (rank, label) with P0 (0) core > P1 (1) important > P2 (2) secondary."""
    if isinstance(feature, dict):
        explicit = feature.get("priority")
        if isinstance(explicit, str) and explicit.strip().upper() in PRIORITY_RANK:
            label = explicit.strip().upper()
            return PRIORITY_RANK[label], label
        reg = feature.get("regression")
        if isinstance(reg, dict):
            rp = reg.get("priority")
            if isinstance(rp, str) and rp.strip().upper() in PRIORITY_RANK:
                label = rp.strip().upper()
                return PRIORITY_RANK[label], label
        elif isinstance(reg, list):
            best_rank: int | None = None
            best_label = "P1"
            for case in reg:
                if isinstance(case, dict):
                    rp = case.get("priority")
                    if isinstance(rp, str) and rp.strip().upper() in PRIORITY_RANK:
                        lbl = rp.strip().upper()
                        rk = PRIORITY_RANK[lbl]
                        if best_rank is None or rk < best_rank:
                            best_rank, best_label = rk, lbl
            if best_rank is not None:
                return best_rank, best_label
        text = " ".join(
            str(x) for x in (category or "", part_path or "", feature.get("id") or "", feature.get("name") or "") if x
        )
    else:
        text = " ".join(str(x) for x in (category or "", part_path or "", feature or "") if x)
    # CORE wins ties (e.g. `admin login`, `audit ledger`, 账号管理, 订单管理): secondary keywords only demote
    # features that carry no core signal at all.
    if _CORE_FEATURE_RE.search(text):
        return 0, "P0"
    if _SECONDARY_FEATURE_RE.search(text):
        return 2, "P2"
    return 1, "P1"


def _check_feature_item(item: Any, seen_feature_ids: set[str], seen_case_ids: set[str], errors: list[str], loc: str) -> None:
    if not isinstance(item, dict):
        errors.append(f"{loc}: feature entry must be an object")
        return
    fid = item.get("id")
    if not isinstance(fid, str) or not fid.strip():
        errors.append(f"{loc}: missing feature id")
    elif fid in seen_feature_ids:
        errors.append(f"{loc}: duplicate feature id {fid!r}")
    else:
        seen_feature_ids.add(fid)
    for req in ("name", "commit", "change", "focus"):
        if not isinstance(item.get(req), str) or not item[req].strip():
            errors.append(f"{loc}({fid}): missing {req}")
    if isinstance(item.get("commit"), str) and not valid_sha(item["commit"]):
        errors.append(f"{loc}({fid}): invalid commit sha")
    if "priority" in item and item["priority"] not in FEATURE_PRIORITIES:
        errors.append(f"{loc}({fid}): invalid priority {item['priority']!r} (expected one of {FEATURE_PRIORITIES})")
    if "paths" in item:
        try:
            validate_paths(item)
        except ValueError as exc:
            errors.append(f"{loc}({fid}): {exc}")
    regression = item.get("regression")
    if regression is not None:
        if not isinstance(regression, list):
            errors.append(f"{loc}({fid}): regression must be a list")
        else:
            for idx, case in enumerate(regression):
                if not isinstance(case, dict):
                    errors.append(f"{loc}({fid}).regression[{idx}]: must be object")
                    continue
                if "priority" in case and case["priority"] not in FEATURE_PRIORITIES:
                    errors.append(f"{loc}({fid}).regression[{idx}]: invalid priority {case['priority']!r}")
                cid = case.get("id")
                if not isinstance(cid, str) or not cid.strip():
                    errors.append(f"{loc}({fid}).regression[{idx}]: missing case id")
                elif cid in seen_case_ids:
                    errors.append(f"{loc}({fid}): duplicate regression case id {cid!r}")
                else:
                    seen_case_ids.add(cid)


def _safe_relative_part(repo: Path, rel_path: str) -> Path:
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"Part path escapes repository: {rel_path!r}")
    if not rel_path.startswith(CATALOG_PARTS_ROOT + "/"):
        raise ValueError(f"Part path outside {CATALOG_PARTS_ROOT}/: {rel_path!r}")
    full = (repo / posix).resolve()
    if not full.is_relative_to(repo.resolve()):
        raise ValueError(f"Part path symlink escapes repo: {rel_path!r}")
    ensure_safe_path(full, must_exist=True)
    return full


def validate_catalog(
    repo_dir: str | Path,
    *,
    repository: str,
    branch: str,
    scope: str,
    index_path: str = CATALOG_INDEX_PATH,
    mode: str = "split",
    expected_base: str | None = None,
) -> dict[str, Any]:
    session = current_session()
    cache_key = None
    if session is not None:
        cache_key = (
            str(Path(repo_dir).expanduser().resolve()),
            canonical_repo(repository),
            branch,
            scope,
            index_path,
            mode,
            expected_base,
        )
        with session.lock:
            cached = session.catalog_summaries.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
    result = _compute_validate_catalog(
        repo_dir,
        repository=repository,
        branch=branch,
        scope=scope,
        index_path=index_path,
        mode=mode,
        expected_base=expected_base,
    )
    if session is not None and cache_key is not None:
        with session.lock:
            session.catalog_summaries[cache_key] = copy.deepcopy(result)
    return result


def _compute_validate_catalog(
    repo_dir: str | Path,
    *,
    repository: str,
    branch: str,
    scope: str,
    index_path: str = CATALOG_INDEX_PATH,
    mode: str = "split",
    expected_base: str | None = None,
) -> dict[str, Any]:
    repo = Path(repo_dir).expanduser().resolve()
    full_index = ensure_safe_path((repo / index_path).resolve(), must_exist=True)
    data = json.loads(full_index.read_text(encoding="utf-8"))
    errors: list[str] = []
    if not isinstance(data, dict):
        return {"ok": False, "errors": ["Catalog index must be a JSON object"]}

    fmt = data.get("format")
    if mode == "allow" and fmt != CATALOG_FORMAT_V1:
        errors.append(f"Mode 'allow' requires format {CATALOG_FORMAT_V1}, got {fmt!r}")
    elif mode == "split" and fmt not in (CATALOG_FORMAT_V1, CATALOG_FORMAT_V2):
        errors.append(f"Unsupported catalog format {fmt!r}")

    if data.get("scope") != scope:
        errors.append(f"scope mismatch: expected {scope!r}, got {data.get('scope')!r}")
    if canonical_repo(data.get("repository", "")) != canonical_repo(repository):
        errors.append("repository mismatch")
    if data.get("branch") != branch:
        errors.append("branch mismatch")
    head = data.get("head")
    if not valid_sha(head):
        errors.append("invalid head sha")
    elif expected_base and head != expected_base:
        errors.append(f"head sha {head} does not match expected base {expected_base}")

    seen_features: set[str] = set()
    seen_cases: set[str] = set()
    categories_count = 0

    if fmt == CATALOG_FORMAT_V1:
        cats = data.get("categories")
        if not isinstance(cats, dict):
            errors.append("v1 catalog requires categories object")
        else:
            categories_count = len(cats)
            for cname, items in cats.items():
                if not isinstance(items, list):
                    errors.append(f"category {cname!r} must be a list")
                    continue
                for idx, entry in enumerate(items):
                    _check_feature_item(entry, seen_features, seen_cases, errors, f"{cname}[{idx}]")
    elif fmt == CATALOG_FORMAT_V2:
        parts = data.get("parts")
        if not isinstance(parts, dict) or not parts:
            errors.append("v2 catalog requires non-empty parts mapping")
        else:
            categories_count = len(parts)
            for key, rel in parts.items():
                if not isinstance(rel, str):
                    errors.append(f"parts[{key!r}] must be a relative path string")
                    continue
                try:
                    part_file = _safe_relative_part(repo, rel)
                    part_data = json.loads(part_file.read_text(encoding="utf-8"))
                except Exception as exc:
                    errors.append(f"parts[{key!r}]: {exc}")
                    continue
                if not isinstance(part_data, dict):
                    errors.append(f"parts[{key!r}]: must be JSON object")
                    continue
                if part_data.get("format") != CATALOG_PART_FORMAT:
                    errors.append(f"parts[{key!r}]: invalid format {part_data.get('format')!r}")
                if part_data.get("scope") != scope:
                    errors.append(f"parts[{key!r}]: scope mismatch")
                feats = part_data.get("features")
                if not isinstance(feats, list):
                    errors.append(f"parts[{key!r}]: features must be a list")
                    continue
                for idx, entry in enumerate(feats):
                    _check_feature_item(entry, seen_features, seen_cases, errors, f"{key}[{idx}]")

    # Verify head is a real commit in this repo when present.
    if valid_sha(head):
        try:
            git(repo, "cat-file", "-e", f"{head}^{{commit}}")
        except RuntimeError:
            errors.append(f"head commit {head} not found in local git history")

    return {
        "ok": not errors,
        "format": fmt,
        "categories": categories_count,
        "features": len(seen_features),
        "regression_cases": len(seen_cases),
        "head": head,
        "errors": errors,
    }


def load_catalog_features(
    repo_dir: str | Path,
    *,
    index_path: str = CATALOG_INDEX_PATH,
) -> list[dict[str, Any]]:
    """Read v1 or v2 catalog entries from the local repo with resolved core-module priority."""
    repo = Path(repo_dir).expanduser().resolve()
    full_index = ensure_safe_path((repo / index_path).resolve(), must_exist=True)
    data = json.loads(full_index.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Catalog index must be a JSON object")
    fmt = data.get("format")
    entries: list[dict[str, Any]] = []
    if fmt == CATALOG_FORMAT_V1:
        cats = data.get("categories") or {}
        if not isinstance(cats, dict):
            raise ValueError("v1 catalog requires categories object")
        for cname, items in cats.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                    continue
                prio_rank, prio_label = feature_priority_rank(cname, item, index_path)
                row_v1: dict[str, Any] = {
                    "id": item["id"].strip(),
                    "name": (item.get("name") or item["id"]).strip(),
                    "category": cname,
                    "part_path": index_path,
                    "commit": item.get("commit") or "",
                    "focus": item.get("focus") or "",
                    "priority": prio_label,
                    "priority_rank": prio_rank,
                }
                if "paths" in item:
                    row_v1["paths"] = item["paths"]
                if "regression" in item:
                    row_v1["regression"] = item["regression"]
                entries.append(row_v1)
    elif fmt == CATALOG_FORMAT_V2:
        parts = data.get("parts") or {}
        if not isinstance(parts, dict):
            raise ValueError("v2 catalog requires parts mapping")
        for key, rel in parts.items():
            if not isinstance(rel, str):
                continue
            part_file = _safe_relative_part(repo, rel)
            part_data = json.loads(part_file.read_text(encoding="utf-8"))
            if not isinstance(part_data, dict):
                continue
            cname = str(part_data.get("category") or key)
            for item in part_data.get("features") or ():
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                    continue
                prio_rank, prio_label = feature_priority_rank(cname, item, rel)
                row_v2: dict[str, Any] = {
                    "id": item["id"].strip(),
                    "name": (item.get("name") or item["id"]).strip(),
                    "category": cname,
                    "part_path": rel,
                    "commit": item.get("commit") or "",
                    "focus": item.get("focus") or "",
                    "priority": prio_label,
                    "priority_rank": prio_rank,
                }
                if "paths" in item:
                    row_v2["paths"] = item["paths"]
                if "regression" in item:
                    row_v2["regression"] = item["regression"]
                entries.append(row_v2)
    else:
        raise ValueError(f"Unsupported catalog format {fmt!r}")
    return entries


# Structured feature references in QA issue bodies, e.g. `feature: auth-login` / `功能：auth-login`.
_STRUCTURED_FEATURE_LINE_RE = re.compile(
    r"^[ \t>*`-]*(?:target[ _-]?)?(?:features?|feature[ _-]?ids?|功能|目标功能)[ \t*`]*[:：][ \t*`]*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)
_QA_TEXT_MAX_CHARS = 8000


def _qa_issue_feature_texts(issue: dict[str, Any]) -> tuple[str, str]:
    """Return (focused, full) text: title + structured `feature:` lines vs. title + bounded free body."""
    title = str(issue.get("title") or "")
    body = str(issue.get("body") or "")[:_QA_TEXT_MAX_CHARS]
    structured = "\n".join(m.group(1).strip() for m in _STRUCTURED_FEATURE_LINE_RE.finditer(body))
    return f"{title}\n{structured}", f"{title}\n{body}"


def read_catalog_json_at_rev(repo_dir: str | Path, rev: str, rel_path: str) -> dict[str, Any]:
    """Read a JSON document directly from a Git revision without modifying the working tree."""
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"Catalog path escapes repository: {rel_path!r}")
    raw = git(repo_dir, "show", f"{rev}:{posix.as_posix()}")
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError(f"{rel_path} at {rev} is not a JSON object")
    return doc


def recommend_priority_targets(
    repo_dir: str | Path,
    *,
    qa_sessions: list[dict[str, Any]] | None = None,
    scope: str | None = None,
    repository: str | None = None,
    branch: str | None = None,
    index_path: str = CATALOG_INDEX_PATH,
    manifest_path: str = TEST_MANIFEST_PATH,
    limit: int = 5,
) -> dict[str, Any]:
    """Compute core-module-first QA and Testbot priority queues from the local catalog and test manifest."""
    repo = Path(repo_dir).expanduser().resolve()
    features = load_catalog_features(repo, index_path=index_path)
    doki = is_doki_target(repository, branch)

    # Determine already-covered or currently open QA session feature IDs (and optional path IDs).
    qa_open_ids: set[str] = set()
    qa_closed_ids: set[str] = set()
    qa_open_paths: set[tuple[str, str]] = set()
    qa_closed_paths: set[tuple[str, str]] = set()
    # Compile each feature-id matcher once (not per feature x issue); prefilter with a cheap substring test.
    fid_patterns = {
        feat["id"]: re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(feat['id'])}(?![A-Za-z0-9._-])")
        for feat in features
    }

    def _matched_ids(text: str) -> set[str]:
        return {fid for fid, pat in fid_patterns.items() if fid in text and pat.search(text)}

    for issue in qa_sessions or ():
        focused, full = _qa_issue_feature_texts(issue)
        # Prefer title / structured `feature:` lines; only fall back to free body text when they name nothing.
        matched = _matched_ids(focused) or _matched_ids(full)
        try:
            path_meta = read_marker(issue)
        except ValueError:
            path_meta = None
        is_closed = str(issue.get("state") or "").upper() == "CLOSED"
        if path_meta and isinstance(path_meta.get("id"), str):
            target_set = qa_closed_paths if is_closed else qa_open_paths
            for m_fid in matched:
                target_set.add((m_fid, path_meta["id"]))
        else:
            (qa_closed_ids if is_closed else qa_open_ids).update(matched)

    # Read optional Testbot manifest.
    manifest_items: dict[str, Any] = {}
    full_manifest = (repo / manifest_path).resolve()
    if full_manifest.is_file() and full_manifest.is_relative_to(repo):
        try:
            doc = json.loads(full_manifest.read_text(encoding="utf-8"))
            if (isinstance(doc, dict) and doc.get("format") == TEST_MANIFEST_FORMAT
                    and (not scope or doc.get("scope") == scope) and isinstance(doc.get("items"), dict)):
                manifest_items = doc["items"]
        except (OSError, json.JSONDecodeError):
            manifest_items = {}

    qa_candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    test_candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    summary = {p: {"total": 0, "qa_uncovered": 0, "test_uncovered": 0} for p in FEATURE_PRIORITIES}

    for feat in features:
        fid = feat["id"]
        prio = feat["priority"]
        prio_rank = feat["priority_rank"]
        summary[prio]["total"] += 1

        try:
            resolved_paths = paths_for(feat, doki=doki)
        except ValueError:
            resolved_paths = [None]

        if resolved_paths == [None]:
            # Single-scope feature (classic behavior).
            if fid not in qa_open_ids:
                tested = fid in qa_closed_ids
                if not tested:
                    summary[prio]["qa_uncovered"] += 1
                qa_candidates.append((
                    (1 if tested else 0, prio_rank, feat["category"], fid, ""),
                    {
                        "id": fid,
                        "name": feat["name"],
                        "category": feat["category"],
                        "priority": prio,
                        "qa_status": "revisit" if tested else "uncovered",
                        "commit": feat["commit"],
                    },
                ))
        else:
            feature_has_uncovered_path = False
            for path_obj in resolved_paths:
                if not isinstance(path_obj, dict):
                    continue
                pid = path_obj["id"]
                if fid in qa_open_ids or (fid, pid) in qa_open_paths:
                    continue
                tested = (fid in qa_closed_ids) or ((fid, pid) in qa_closed_paths)
                if not tested:
                    feature_has_uncovered_path = True
                qa_candidates.append((
                    (1 if tested else 0, prio_rank, feat["category"], fid, pid),
                    {
                        "id": fid,
                        "path_id": pid,
                        "profile": path_obj["profile"],
                        "requires": list(path_obj["requires"]),
                        "marker": qa_path_marker(path_obj).strip(),
                        "name": feat["name"],
                        "category": feat["category"],
                        "priority": prio,
                        "qa_status": "revisit" if tested else "uncovered",
                        "commit": feat["commit"],
                    },
                ))
            if feature_has_uncovered_path:
                summary[prio]["qa_uncovered"] += 1

        # Testbot recommendation: P0 > P1 > P2; stale > missing > unverified > partial > blocked.
        entry = manifest_items.get(fid)
        test_status: str | None = "missing"
        if isinstance(entry, dict):
            raw_status = str(entry.get("status") or "missing")
            recorded_commit = entry.get("feature_commit")
            commit_unconfirmed = not (isinstance(recorded_commit, str) and recorded_commit.strip())
            if feat["commit"] and not commit_unconfirmed and recorded_commit != feat["commit"]:
                test_status = "stale"
            elif raw_status == "qa_only" and entry.get("reason"):
                test_status = None
            elif raw_status == "covered":
                if not any(entry.get(k) for k in ("unit", "integration", "e2e")):
                    test_status = "unverified"
                elif feat["commit"] and commit_unconfirmed:
                    # Legacy/hand-written manifest entry without feature_commit: cannot confirm it matches the
                    # current feature commit, so surface it as unverified instead of claiming stale or covered.
                    test_status = "unverified"
                else:
                    test_status = None
            else:
                test_status = raw_status if raw_status in _TEST_STATUS_ORDER else "partial"
        if test_status is not None:
            summary[prio]["test_uncovered"] += 1
            test_candidates.append((
                (prio_rank, _TEST_STATUS_ORDER.get(test_status, 5), feat["category"], fid),
                {
                    "id": fid,
                    "name": feat["name"],
                    "category": feat["category"],
                    "priority": prio,
                    "status": test_status,
                    "commit": feat["commit"],
                },
            ))

    qa_candidates.sort(key=lambda row: row[0])
    test_candidates.sort(key=lambda row: row[0])
    return {
        "priority_summary": summary,
        "qa_recommended_targets": [row[1] for row in qa_candidates[:limit]],
        "test_recommended_targets": [row[1] for row in test_candidates[:limit]],
    }


def _has_symlink_or_junction_component(path: Path) -> bool:
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or getattr(candidate, "is_junction", lambda: False)():
            return True
    return False


def _require_issue_worktree(repo: str, repository: str) -> None:
    """Preflight for running the catalog check inside an Orca issue worktree (not the main checkout).

    Mirrors MTW `feature_catalog._require_issue_worktree`: the path must be a real (non-symlink) git toplevel whose
    origin matches the configured repository and whose effective git identity is the user's personal identity.
    """
    from publisher_check import check_git_identity, check_origin

    try:
        raw = Path(repo)
        if _has_symlink_or_junction_component(raw):
            raise ValueError("unregistered_worktree_root")
        root = raw.resolve(strict=True)
        dot_git = root / ".git"
        if not dot_git.exists() or dot_git.is_symlink() or getattr(dot_git, "is_junction", lambda: False)():
            raise ValueError("unregistered_worktree_root")
        top = git(root, "rev-parse", "--show-toplevel", check=False)
        if not top or Path(top).resolve() != root:
            raise ValueError("unregistered_worktree_root")
        check_origin(root, repository)
        identity = check_git_identity(root)
        if not identity["ok"]:
            raise ValueError(",".join(identity["reasons"]))
    except (OSError, RuntimeError, UnicodeError):
        raise SystemExit("publisher_preflight_unavailable") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate OTW Scanbot feature catalog.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--path", default=CATALOG_INDEX_PATH)
    parser.add_argument("--mode", choices=("allow", "split"), default="split")
    parser.add_argument("--base")
    parser.add_argument("--issue-worktree", action="store_true", help="Require --repo to be an issue worktree with matching origin and personal git identity")
    args = parser.parse_args(argv)
    if args.issue_worktree:
        _require_issue_worktree(args.repo, args.repository)
    result = validate_catalog(
        args.repo,
        repository=args.repository,
        branch=args.branch,
        scope=args.scope,
        index_path=args.path,
        mode=args.mode,
        expected_base=args.base,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
