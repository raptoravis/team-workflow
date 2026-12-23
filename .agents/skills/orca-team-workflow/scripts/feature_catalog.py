"""Validate OTW Scanbot feature catalog (v1 single-file and v2 split-part formats)."""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path, PurePosixPath
from typing import Any

from contracts import (
    CATALOG_FORMAT_V1,
    CATALOG_FORMAT_V2,
    CATALOG_INDEX_PATH,
    CATALOG_PART_FORMAT,
    CATALOG_PARTS_ROOT,
    canonical_repo,
    valid_sha,
)
from publisher_check import git
from session_cache import current_session
from state_store import ensure_safe_path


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
    regression = item.get("regression")
    if regression is not None:
        if not isinstance(regression, list):
            errors.append(f"{loc}({fid}): regression must be a list")
        else:
            for idx, case in enumerate(regression):
                if not isinstance(case, dict):
                    errors.append(f"{loc}({fid}).regression[{idx}]: must be object")
                    continue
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate OTW Scanbot feature catalog.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--path", default=CATALOG_INDEX_PATH)
    parser.add_argument("--mode", choices=("allow", "split"), default="split")
    parser.add_argument("--base")
    args = parser.parse_args(argv)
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
