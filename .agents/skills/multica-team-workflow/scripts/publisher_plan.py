"""Read-only, same-tip scan and regression planning before expensive work."""
import argparse
import json
from pathlib import Path
import subprocess
import time

import feature_catalog as catalog
from exploration_policy import archive_reason, exploration_score, feature_counts, feature_weights, origin_commit, policy_from_catalog
from general_quality import ancestry
from native_contract import scope_digest, valid_sha
from publisher_check import require_local
from qa_paths import DOKI
from setup_workflow import git
from testbot_deploy import deploy_spec, local_mode, require_version


def recent_green(repo, tip):
    # Never use a past receipt to authorize a publication. Only skip a redundant
    # no-change patrol if the most recent gate on this worktree is still green.
    folder = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    if not folder.is_absolute() or folder.resolve() != folder:
        return False
    latest = max(folder.glob("mtw-testbot-*.json"), key=lambda p: p.stat().st_mtime, default=None)
    if (not latest or latest.resolve() != latest or not 0 <= time.time() - latest.stat().st_mtime < 21600):
        return False
    row = json.loads(latest.read_text(encoding="utf8"))
    if row.get("task") != latest.stem or row.get("baseline") is not True or row.get("status") != "passed":
        return False
    if row.get("base") == tip and row.get("checks", 0) >= 1:
        return True
    parents = git(repo, "rev-list", "--parents", "-1", tip).split()
    return (
        len(parents) in (2, 3)
        and row.get("base") == parents[1]
        and row.get("checks", 0) >= 2
        and bool(row.get("tree"))
        and git(repo, "rev-parse", f"{tip}^{{tree}}") == row.get("tree")
    )


def _reaches_verified_base(repo, scope, tip, base):
    if base == tip:
        return True
    cursor = tip
    excludes = (":(exclude).mtw/features/**", ":(exclude).mtw/verify/**")
    for _ in range(32):
        parents = git(repo, "rev-list", "--parents", "-1", cursor).split()
        if len(parents) not in (2, 3):
            return False
        step_raw = subprocess.check_output(
            ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
             parents[1], cursor, "--", ".", *excludes],
            cwd=repo, timeout=15,
        )
        step_paths = set(step_raw.decode("utf8").split("\0")) - {""}
        if not step_paths:
            if parents[1] == base:
                return True
            cursor = parents[1]
            continue
        subject = git(repo, "show", "-s", "--format=%s", cursor)
        allowed_bases = {parents[1], base}
        if len(parents) == 2:
            if not catalog.is_testcase_commit_subject(subject, scope):
                return False
        else:
            pr_subject = git(repo, "show", "-s", "--format=%s", parents[2])
            if not (catalog.is_testcase_commit_subject(pr_subject, scope)
                    or catalog.is_testcase_commit_subject(subject, scope)):
                return False
            pr_parents = git(repo, "rev-list", "--parents", "-1", parents[2]).split()
            if len(pr_parents) >= 2:
                allowed_bases.add(pr_parents[1])
        doc = catalog.read_catalog_file(repo, cursor, ".mtw/tests/manifest.json")
        if (not isinstance(doc, dict) or doc.get("format") != "mtw-tests-manifest-v1"
                or doc.get("scope") != scope or doc.get("last_verified_sha") not in allowed_bases):
            return False
        if parents[1] == base or doc.get("last_verified_sha") == base:
            return True
        cursor = parents[1]
    return False


def covered(state, summary):
    repo, tip, path = state["repo_dir"], summary["tip"], summary["path"]
    scope = scope_digest(state)
    manifest = catalog.read_catalog_file(repo, tip, ".mtw/tests/manifest.json")
    if (manifest.get("format") != "mtw-tests-manifest-v1" or manifest.get("scope") != scope
            or not isinstance(manifest.get("items"), dict)):
        return False
    base = manifest.get("last_verified_sha")
    if base != tip and (summary["delta"] != "test_assets_only"
                        or not _reaches_verified_base(repo, scope, tip, base)):
        return False
    doc = catalog.read_catalog_file(repo, tip, path)
    policy = policy_from_catalog(doc)
    groups = (catalog.split_categories(repo, tip, path, doc) if doc["format"] == "mtw-features-v2"
              else doc["categories"])
    includes = ancestry(repo)
    for category, features in groups.items():
        for feature in features:
            if archive_reason(policy, category, feature):
                continue
            entry = manifest["items"].get(feature["id"])
            if not isinstance(entry, dict) or entry.get("feature_commit") != feature["commit"]:
                return False
            if entry.get("status") == "qa_only" and entry.get("reason"):
                continue
            if (entry.get("status") != "covered" or not includes(feature["commit"], entry.get("last_passed_sha"))
                    or not includes(entry.get("last_passed_sha"), tip)
                    or not any(entry.get(k) for k in ("unit", "integration", "e2e"))):
                return False
    return True


_TEST_STATUS_ORDER = {"stale": 0, "missing": 1, "unverified": 2, "partial": 3, "blocked": 4}


def recommended_targets(state, summary, *, limit=5, history=()):
    """Balance uncovered features by continuous freshness and past turns, then P0/P1/P2."""
    if not isinstance(summary, dict) or summary.get("status") not in ("valid", "behind") or not summary.get("features"):
        return []
    repo, tip, path = state["repo_dir"], summary["tip"], summary["path"]
    scope = scope_digest(state)
    doc = catalog.read_catalog_file(repo, tip, path)
    policy = policy_from_catalog(doc)
    keywords = catalog.priority_keywords(doc)
    weights = feature_weights(repo, tip, policy)
    groups = (
        catalog.split_categories(repo, tip, path, doc)
        if doc.get("format") == "mtw-features-v2"
        else (doc.get("categories") or {})
    )
    part_paths = {}
    if doc.get("format") == "mtw-features-v2":
        for key, cat in (doc.get("parts") or {}).items():
            part_paths[cat] = catalog.part_path(path, key)
    items = {}
    try:
        manifest = catalog.read_catalog_file(repo, tip, ".mtw/tests/manifest.json")
        if (isinstance(manifest, dict) and manifest.get("format") == "mtw-tests-manifest-v1"
                and manifest.get("scope") == scope and isinstance(manifest.get("items"), dict)):
            items = manifest["items"]
    except (ValueError, RuntimeError, subprocess.SubprocessError):
        items = {}
    includes = ancestry(repo)
    candidates = []
    feature_ids = {feature["id"] for features in groups.values() for feature in features}
    counts = feature_counts(history, feature_ids, policy)
    for category, features in groups.items():
        p_path = part_paths.get(category)
        for feature in features:
            if archive_reason(policy, category, feature):
                continue
            fid = feature["id"]
            commit = feature["commit"]
            entry = items.get(fid)
            status = "missing"
            if isinstance(entry, dict):
                raw_status = entry.get("status") or "missing"
                if entry.get("feature_commit") != commit:
                    status = "stale"
                elif raw_status == "qa_only" and entry.get("reason"):
                    continue
                elif raw_status == "covered":
                    if (includes(commit, entry.get("last_passed_sha"))
                            and includes(entry.get("last_passed_sha"), tip)
                            and any(entry.get(k) for k in ("unit", "integration", "e2e"))):
                        continue
                    status = "unverified"
                else:
                    status = raw_status if raw_status in _TEST_STATUS_ORDER else "partial"
            prio_rank, prio_label = catalog.feature_priority_rank(category, feature, p_path, keywords=keywords)
            candidates.append((
                (exploration_score(feature, weights, counts), prio_rank, _TEST_STATUS_ORDER.get(status, 5), category, fid),
                dict(
                    id=fid,
                    name=feature.get("name") or fid,
                    category=category,
                    priority=prio_label,
                    status=status,
                    commit=commit,
                    introduced_commit=origin_commit(feature),
                    exploration_weight=round(weights.get(origin_commit(feature), 1), 4),
                    excluded_paths=[key.split("/", 1)[1] for key in policy["archived_paths"] if key.startswith(fid + "/")],
                ),
            ))
    candidates.sort(key=lambda row: row[0])
    return [row[1] for row in candidates[:limit]]


def plan(state, role, tip):
    repo = state["repo_dir"]
    if not valid_sha(tip) or git(repo, "rev-parse", "HEAD") != tip:
        raise ValueError("HEAD changed")
    if role == "test" and (state["repository"], state["branch"]) == DOKI and not local_mode(deploy_spec(repo, tip)):
        try:
            require_version(repo, tip, git)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return "wait_deployment"
    if role == "test" and not recent_green(repo, tip):
        return "run"
    summary = catalog.catalog_summary(state)
    if summary["tip"] != tip:
        return "tip_changed"
    if summary["status"] != "valid" or not summary["features"]:
        return "run"
    return "idle" if role == "scan" or covered(state, summary) else "run"


def plan_details(state, role, tip, *, limit=5):
    action = plan(state, role, tip)
    payload = dict(action=action, tip=tip)
    if role == "test" and action == "run":
        try:
            summary = catalog.catalog_summary(state)
            if summary.get("tip") == tip:
                payload["recommended_targets"] = recommended_targets(state, summary, limit=limit)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
            payload["recommended_targets"] = []
    return payload


def main():
    parser = argparse.ArgumentParser()
    for field in ("workspace", "project", "repository", "branch", "repo", "tip"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--role", required=True, choices=("scan", "test"))
    args = vars(parser.parse_args())
    repo = Path(args.pop("repo")).resolve(strict=True)
    require_local(repo, clean=True, repository=args["repository"])
    args["repo_dir"] = repo
    role, tip = args.pop("role"), args.pop("tip")
    try:
        result = plan_details(args, role, tip)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        result = dict(action="run", tip=tip)  # Missing evidence cannot suppress normal checks.
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
