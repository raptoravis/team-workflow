"""Read-only, same-tip Scanbot and Testbot precheck & priority planner before spending tokens."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from contracts import (
    CATALOG_FORMAT_V1,
    CATALOG_FORMAT_V2,
    CATALOG_INDEX_PATH,
    CATALOG_PART_FORMAT,
    TEST_MANIFEST_FORMAT,
    TEST_MANIFEST_PATH,
    canonical_repo,
    valid_sha,
)
from feature_catalog import feature_priority_rank, read_catalog_json_at_rev
from finding_intake import intake_allowed
from playwright_agents import is_testbot_allowed_path
from publisher_check import fetch_branch, git
from qa_paths import is_doki_target
from state_store import load_config
from testbot_deploy import local_mode, require_version

_TEST_STATUS_ORDER = {"stale": 0, "missing": 1, "unverified": 2, "partial": 3, "blocked": 4}


def _is_ancestor(repo: Path, anc: str | None, desc: str | None) -> bool:
    if not valid_sha(anc) or not valid_sha(desc):
        return False
    if anc == desc:
        return True
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", str(anc), str(desc)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return proc.returncode == 0


def recent_green(repo: Path, tip: str) -> bool:
    """Skip a redundant no-change Testbot patrol if the latest gate receipt on this worktree is fresh and green."""
    try:
        git_dir_raw = git(repo, "rev-parse", "--git-dir")
    except RuntimeError:
        return False
    folder = Path(git_dir_raw)
    if not folder.is_absolute():
        folder = (repo / folder).resolve()
    candidates = [*folder.glob("otw-testbot-*.json"), *folder.glob("mtw-testbot-*.json")]
    latest = max(candidates, key=lambda p: p.stat().st_mtime, default=None)
    if not latest or latest.is_symlink() or not (0 <= time.time() - latest.stat().st_mtime < 21600):
        return False
    try:
        row = json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if row.get("task") != latest.stem or row.get("baseline") is not True or row.get("status") != "passed":
        return False
    if row.get("base") == tip and int(row.get("checks") or 0) >= 1:
        return True
    parents = git(repo, "rev-list", "--parents", "-1", tip, check=False).split()
    return (
        len(parents) in (2, 3)
        and row.get("base") == parents[1]
        and int(row.get("checks") or 0) >= 2
        and bool(row.get("tree"))
        and git(repo, "rev-parse", f"{tip}^{{tree}}", check=False) == row.get("tree")
    )


def inspect_catalog_at_tip(
    repo: Path,
    *,
    repository: str,
    branch: str,
    scope: str,
    tip: str,
    playwright_root: str = "",
    playwright_test_dir: str = "tests/e2e",
    index_path: str = CATALOG_INDEX_PATH,
) -> dict[str, Any]:
    """Read catalog state directly from Git revision `tip` and classify the delta from catalog.head."""
    try:
        doc = read_catalog_json_at_rev(repo, tip, index_path)
    except (RuntimeError, ValueError, json.JSONDecodeError):
        return {"status": "missing", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}

    fmt = doc.get("format")
    head = doc.get("head")
    if (
        fmt not in (CATALOG_FORMAT_V1, CATALOG_FORMAT_V2)
        or doc.get("scope") != scope
        or canonical_repo(str(doc.get("repository") or "")) != canonical_repo(repository)
        or doc.get("branch") != branch
        or not valid_sha(head)
    ):
        return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}

    groups: dict[str, list[dict[str, Any]]] = {}
    part_paths: dict[str, str] = {}
    if fmt == CATALOG_FORMAT_V1:
        cats = doc.get("categories")
        if not isinstance(cats, dict):
            return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}
        for k, items in cats.items():
            if not isinstance(items, list):
                return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}
            groups[str(k)] = [x for x in items if isinstance(x, dict) and isinstance(x.get("id"), str)]
    else:
        parts = doc.get("parts")
        if not isinstance(parts, dict) or not parts:
            return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}
        for key, rel in parts.items():
            if not isinstance(rel, str):
                return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}
            try:
                part_doc = read_catalog_json_at_rev(repo, tip, rel)
            except (RuntimeError, ValueError, json.JSONDecodeError):
                return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}
            if part_doc.get("format") != CATALOG_PART_FORMAT or part_doc.get("scope") != scope or not isinstance(part_doc.get("features"), list):
                return {"status": "invalid", "tip": tip, "path": index_path, "features": 0, "delta": "code_changed"}
            cname = str(part_doc.get("category") or key)
            groups[cname] = [x for x in part_doc["features"] if isinstance(x, dict) and isinstance(x.get("id"), str)]
            part_paths[cname] = rel

    feat_count = sum(len(v) for v in groups.values())
    if head == tip:
        return {
            "status": "valid",
            "tip": tip,
            "head": head,
            "path": index_path,
            "features": feat_count,
            "delta": "none",
            "groups": groups,
            "part_paths": part_paths,
        }
    if not _is_ancestor(repo, head, tip):
        return {"status": "behind", "tip": tip, "head": head, "path": index_path, "features": feat_count, "delta": "code_changed", "groups": groups, "part_paths": part_paths}

    changed_raw = git(repo, "diff", "--name-only", head, tip, "--", check=False)
    non_catalog_changed = [
        line.strip()
        for line in changed_raw.splitlines()
        if line.strip()
        and not (
            (line.strip().startswith(".otw/features/") or line.strip().startswith(".mtw/features/"))
            and line.strip().endswith(".json")
        )
        and not line.strip().startswith((".otw/verify/", ".mtw/verify/"))
    ]
    if not non_catalog_changed:
        return {
            "status": "valid",
            "tip": tip,
            "head": head,
            "path": index_path,
            "features": feat_count,
            "delta": "none",
            "groups": groups,
            "part_paths": part_paths,
        }
    if all(
        is_testbot_allowed_path(p, playwright_root=playwright_root, playwright_test_dir=playwright_test_dir)
        for p in non_catalog_changed
    ):
        # Catalog is current when only Testbot automated test assets moved after catalog.head.
        return {
            "status": "valid",
            "tip": tip,
            "head": head,
            "path": index_path,
            "features": feat_count,
            "delta": "test_assets_only",
            "groups": groups,
            "part_paths": part_paths,
        }
    return {
        "status": "behind",
        "tip": tip,
        "head": head,
        "path": index_path,
        "features": feat_count,
        "delta": "code_changed",
        "groups": groups,
        "part_paths": part_paths,
    }


_TESTCASE_COMMIT_SUBJECT_RE = re.compile(
    r"^fix(?:\([a-z0-9_-]+\))?:\s+(?:resolve\s+#\d+\s+)?(?:otw|mtw):\[testcase\](?:\s|$)",
    re.IGNORECASE,
)


def _is_testcase_subject(subject: str, scope: str) -> bool:
    cleaned = (subject or "").strip()
    if cleaned in (
        f"test(otw): update automated test suite {scope}",
        f"test(mtw): update automated test suite {scope}",
    ):
        return True
    return bool(_TESTCASE_COMMIT_SUBJECT_RE.match(cleaned))


def _reaches_verified_base(repo: Path, scope: str, tip: str, base: str | None) -> bool:
    if not valid_sha(base):
        return False
    if base == tip:
        return True
    import re as _re  # ensure bound

    _ = _re
    cursor = tip
    for _ in range(32):
        parents = git(repo, "rev-list", "--parents", "-1", cursor, check=False).split()
        if len(parents) not in (2, 3):
            return False
        changed_step = [
            line.strip()
            for line in git(repo, "diff", "--name-only", parents[1], cursor, "--", check=False).splitlines()
            if line.strip()
            and not (
                line.strip().startswith((".otw/features/", ".mtw/features/", ".otw/verify/", ".mtw/verify/"))
            )
        ]
        if not changed_step:
            if parents[1] == base:
                return True
            cursor = parents[1]
            continue
        subject = git(repo, "show", "-s", "--format=%s", cursor, check=False)
        allowed_bases = {parents[1], base}
        if len(parents) == 2:
            if not _is_testcase_subject(subject, scope):
                return False
        else:
            pr_subject = git(repo, "show", "-s", "--format=%s", parents[2], check=False)
            if not (_is_testcase_subject(pr_subject, scope) or _is_testcase_subject(subject, scope)):
                return False
            pr_parents = git(repo, "rev-list", "--parents", "-1", parents[2], check=False).split()
            if len(pr_parents) >= 2:
                allowed_bases.add(pr_parents[1])
        try:
            doc = read_catalog_json_at_rev(repo, cursor, TEST_MANIFEST_PATH)
        except (RuntimeError, ValueError, json.JSONDecodeError):
            return False
        if (
            doc.get("format") != TEST_MANIFEST_FORMAT
            or doc.get("scope") != scope
            or doc.get("last_verified_sha") not in allowed_bases
        ):
            return False
        if parents[1] == base or doc.get("last_verified_sha") == base:
            return True
        cursor = parents[1]
    return False


def covered(repo: Path, scope: str, summary: dict[str, Any]) -> bool:
    tip = summary["tip"]
    try:
        manifest = read_catalog_json_at_rev(repo, tip, TEST_MANIFEST_PATH)
    except (RuntimeError, ValueError, json.JSONDecodeError):
        return False
    if (
        manifest.get("format") != TEST_MANIFEST_FORMAT
        or manifest.get("scope") != scope
        or not isinstance(manifest.get("items"), dict)
    ):
        return False
    base = manifest.get("last_verified_sha")
    if base != tip and (
        summary.get("delta") != "test_assets_only" or not _reaches_verified_base(repo, scope, tip, base)
    ):
        return False
    groups: dict[str, list[dict[str, Any]]] = summary.get("groups") or {}
    for features in groups.values():
        for feature in features:
            entry = manifest["items"].get(feature["id"])
            feat_commit = feature.get("commit")
            if not isinstance(entry, dict) or entry.get("feature_commit") != feat_commit:
                return False
            if entry.get("status") == "qa_only" and entry.get("reason"):
                continue
            passed_sha = entry.get("last_passed_sha")
            if (
                entry.get("status") != "covered"
                or not _is_ancestor(repo, feat_commit, passed_sha)
                or not _is_ancestor(repo, passed_sha, tip)
                or not any(entry.get(k) for k in ("unit", "integration", "e2e"))
            ):
                return False
    return True


def recommended_targets(repo: Path, scope: str, summary: dict[str, Any], *, limit: int = 5) -> list[dict[str, Any]]:
    if summary.get("status") not in ("valid", "behind") or not summary.get("features"):
        return []
    tip = summary["tip"]
    groups: dict[str, list[dict[str, Any]]] = summary.get("groups") or {}
    part_paths: dict[str, str] = summary.get("part_paths") or {}
    items: dict[str, Any] = {}
    try:
        manifest = read_catalog_json_at_rev(repo, tip, TEST_MANIFEST_PATH)
        if (
            manifest.get("format") == TEST_MANIFEST_FORMAT
            and manifest.get("scope") == scope
            and isinstance(manifest.get("items"), dict)
        ):
            items = manifest["items"]
    except (RuntimeError, ValueError, json.JSONDecodeError):
        items = {}

    candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for category, features in groups.items():
        p_path = part_paths.get(category)
        for feature in features:
            fid = feature["id"]
            commit = str(feature.get("commit") or "")
            entry = items.get(fid)
            status = "missing"
            if isinstance(entry, dict):
                raw_status = str(entry.get("status") or "missing")
                if entry.get("feature_commit") != commit:
                    status = "stale"
                elif raw_status == "qa_only" and entry.get("reason"):
                    continue
                elif raw_status == "covered":
                    passed_sha = entry.get("last_passed_sha")
                    if (
                        _is_ancestor(repo, commit, passed_sha)
                        and _is_ancestor(repo, passed_sha, tip)
                        and any(entry.get(k) for k in ("unit", "integration", "e2e"))
                    ):
                        continue
                    status = "unverified"
                else:
                    status = raw_status if raw_status in _TEST_STATUS_ORDER else "partial"
            prio_rank, prio_label = feature_priority_rank(category, feature, p_path)
            candidates.append((
                (prio_rank, _TEST_STATUS_ORDER.get(status, 5), category, fid),
                {
                    "id": fid,
                    "name": feature.get("name") or fid,
                    "category": category,
                    "priority": prio_label,
                    "status": status,
                    "commit": commit,
                },
            ))
    candidates.sort(key=lambda row: row[0])
    return [row[1] for row in candidates[:limit]]


def plan_for_config(
    config: dict[str, Any],
    role: str,
    *,
    repo_override: Path | None = None,
    tip_override: str | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    pub_wt = (config.get("publisher_worktrees") or {}).get(role)
    repo_candidate = repo_override
    if repo_candidate is None:
        if isinstance(pub_wt, str) and Path(pub_wt).is_dir():
            repo_candidate = Path(pub_wt)
        else:
            repo_candidate = Path(config["repo_dir"])
    repo = repo_candidate.expanduser().resolve()
    if not repo.is_dir():
        return {"action": "run", "tip": tip_override or ""}

    repository = config["repository"]
    branch = config["branch"]
    scope = config["scope"]

    head = git(repo, "rev-parse", "HEAD", check=False)
    if repo_override is not None:
        tip = tip_override or head
        if not valid_sha(tip) or (tip_override and head != tip):
            return {"action": "tip_changed" if tip_override else "run", "tip": tip}
    else:
        if tip_override:
            tip = tip_override
            if not valid_sha(tip):
                return {"action": "tip_changed", "tip": tip}
            if git(repo, "cat-file", "-t", tip, check=False) != "commit":
                try:
                    fetch_branch(repo, branch, timeout=30)
                except Exception:
                    pass
        else:
            tip = ""
            try:
                fetched = fetch_branch(repo, branch, timeout=30)
                if valid_sha(fetched):
                    tip = fetched
            except Exception:
                tip = ""
            if not valid_sha(tip):
                remote_ref = git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}", check=False)
                tip = remote_ref if valid_sha(remote_ref) else head
            if not valid_sha(tip):
                return {"action": "run", "tip": tip}

    if role == "test" and is_doki_target(repository, branch) and not local_mode():
        try:
            require_version(repo, tip, git)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return {"action": "wait_deployment", "tip": tip}

    summary = inspect_catalog_at_tip(
        repo,
        repository=repository,
        branch=branch,
        scope=scope,
        tip=tip,
        playwright_root=str(config.get("playwright_root") or ""),
        playwright_test_dir=str(config.get("playwright_test_dir") or "tests/e2e"),
    )

    if role == "scan":
        if summary["status"] == "valid" and summary["features"] > 0:
            return {"action": "idle", "tip": tip, "features": summary["features"]}
        return {"action": "run", "tip": tip, "catalog_status": summary["status"]}

    # role == "test"
    if not recent_green(repo, tip):
        targets = recommended_targets(repo, scope, summary, limit=limit)
        return {"action": "run", "tip": tip, "recommended_targets": targets}
    if summary["status"] != "valid" or not summary["features"]:
        return {"action": "run", "tip": tip, "recommended_targets": []}
    if covered(repo, scope, summary):
        return {"action": "idle", "tip": tip, "features": summary["features"]}
    return {
        "action": "run",
        "tip": tip,
        "recommended_targets": recommended_targets(repo, scope, summary, limit=limit),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, help="OTW installation state directory")
    parser.add_argument("--repo", type=Path, default=None, help="Optional explicit repository/worktree directory")
    parser.add_argument("--repository", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--scope", default=None)
    parser.add_argument("--tip", default=None)
    parser.add_argument("--role", required=True, choices=("scan", "test"))
    parser.add_argument("--precheck", action="store_true", help="Exit 0 strictly when action == 'run', else 1")
    args = parser.parse_args(argv)

    if args.state_dir is not None:
        home = args.state_dir.expanduser().resolve()
        if args.precheck:
            allowed, reason = intake_allowed(home)
            if not allowed:
                payload = {"action": "window_stopped", "allowed": False, "reason": reason}
                print(json.dumps(payload, ensure_ascii=False))
                return 1
        try:
            config = load_config(home)
        except Exception:
            payload = {"action": "run", "tip": args.tip or ""}
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        if args.precheck and args.role == "test" and config.get("test_publish") != "allow":
            payload = {"action": "publish_denied", "allowed": False}
            print(json.dumps(payload, ensure_ascii=False))
            return 1
    else:
        if not (args.repo and args.repository and args.branch and args.scope):
            parser.error("Either --state-dir or (--repo, --repository, --branch, --scope) is required")
        config = {
            "repo_dir": str(args.repo.expanduser().resolve()),
            "repository": args.repository,
            "branch": args.branch,
            "scope": args.scope,
        }

    try:
        result = plan_for_config(
            config,
            args.role,
            repo_override=args.repo,
            tip_override=args.tip,
        )
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        result = {"action": "run", "tip": args.tip or ""}
    print(json.dumps(result, ensure_ascii=False))
    if args.precheck:
        return 0 if result.get("action") == "run" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
