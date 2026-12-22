"""Read-only checks on Scanbot's committed catalog for native health reports."""

import argparse
import copy
import json
import re
import subprocess
from pathlib import Path

from multica_api import current_session
from native_contract import CATALOG_FORMAT, scope_digest
from qa_paths import validate_paths
from setup_workflow import git, repository_id


PART_KEY = re.compile(r"(?:(?P<area>[a-z][a-z0-9-]{0,47})/)?(?P<part>part-[a-z0-9][a-z0-9-]{0,47})")
RESERVED_AREA = re.compile(r"con|prn|aux|nul|com[1-9]|lpt[1-9]")


def catalog_path(config):
    return ".mtw/features/index.json"


def legacy_catalog_path(config):
    return ".mtw/features/" + scope_digest(config) + ".json"


def parts_root(index_path):
    if index_path.endswith("/index.json"):
        return index_path.removesuffix("/index.json")
    return index_path.removesuffix(".json")


def part_path(index_path, key):
    """Rebuild a literal Git path from validated components, never an arbitrary path."""
    match = PART_KEY.fullmatch(key)
    if not match or RESERVED_AREA.fullmatch(match["area"] or ""):
        raise ValueError("Invalid Scanbot part key")
    directory = parts_root(index_path)
    if match["area"]:
        directory += "/" + match["area"]
    return f"{directory}/{match['part']}.json"


def part_patterns(index_path):
    return parts_root(index_path) + "/[<area>/]part-<slug>.json"


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate catalog key")
        result[key] = value
    return result


def read_catalog_file(repo, tip, path):
    if not git(repo, "ls-tree", tip, "--", path).startswith("100644 blob "):
        raise ValueError("Missing or unexpected Scanbot catalog file mode")
    return json.loads(git(repo, "show", f"{tip}:{path}"), object_pairs_hook=unique_keys)


def split_categories(repo, tip, path, data):
    parts = data.get("parts")
    if not isinstance(parts, dict) or not parts or "categories" in data:
        raise ValueError("Invalid Scanbot index")
    groups = {}
    for key, category in parts.items():
        if not isinstance(category, str) or not category.strip() or category in groups:
            raise ValueError("Invalid Scanbot category")
        part = read_catalog_file(repo, tip, part_path(path, key))
        if (not isinstance(part, dict) or part.get("format") != "mtw-features-part-v1"
                or part.get("scope") != data["scope"] or part.get("category") != category):
            raise ValueError("Scanbot part identity mismatch")
        groups[category] = part.get("features")
    return groups


def catalog_delta(config, head, rev):
    """Classify a terminal Testbot publication separately from product drift."""
    from playwright_agents import TEST_MANIFEST_PATH, is_testbot_allowed_path

    repo = config["repo_dir"]
    def changed_since(base):
        raw = subprocess.check_output(
            ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
             base, rev, "--", ".", ":(exclude).mtw/features/**"], cwd=repo, timeout=15)
        return set(raw.decode("utf8").split("\0")) - {""}

    paths = changed_since(head)
    if not paths:
        return "none"
    grant = (config.get("test_git_authorization") or {}).get("scope") or {}
    if TEST_MANIFEST_PATH not in paths or not all(
            is_testbot_allowed_path(path, playwright_root=grant.get("playwright_root", ""),
                                    playwright_test_dir=grant.get("playwright_test_dir", "tests/e2e"))
            for path in paths):
        return "behind"
    try:
        scope = scope_digest(config)
        expected_subject = "test(mtw): update automated test suite " + scope
        cursor = rev
        walked = 0
        for _ in range(32):
            manifest = read_catalog_file(repo, cursor, TEST_MANIFEST_PATH)
            parent = git(repo, "rev-list", "--parents", "-1", cursor).split()
            if (not isinstance(manifest, dict) or manifest.get("format") != "mtw-tests-manifest-v1"
                    or manifest.get("scope") != scope or not isinstance(manifest.get("items"), dict)
                    or len(parent) != 2 or parent[1] != manifest.get("last_verified_sha")
                    or git(repo, "show", "-s", "--format=%s", cursor) != expected_subject):
                break
            walked += 1
            step_raw = subprocess.check_output(
                ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                 parent[1], cursor, "--", ".", ":(exclude).mtw/features/**"], cwd=repo, timeout=15)
            step_paths = set(step_raw.decode("utf8").split("\0")) - {""}
            if not step_paths or not all(
                is_testbot_allowed_path(p, playwright_root=grant.get("playwright_root", ""),
                                        playwright_test_dir=grant.get("playwright_test_dir", "tests/e2e"))
                for p in step_paths
            ):
                walked = 0
                break
            cursor = parent[1]
            if paths == changed_since(cursor):
                return "test_assets_only"
    except (ValueError, RuntimeError, subprocess.SubprocessError):
        pass
    return "behind"


def remote_tip(config, *, github_fallback=False):
    ref = "refs/heads/" + config["branch"]
    try:
        remote = git(config["repo_dir"], "ls-remote", "--exit-code", "origin", ref, timeout=30).split()
    except (RuntimeError, subprocess.TimeoutExpired):
        # Some unattended sessions cannot use Git Credential Manager. Require
        # independent evidence for the exact branch, never a cached tracking ref.
        repo = config["repository"]
        if not github_fallback or not re.fullmatch(r"github\.com/[\w.-]+/[\w.-]+", repo):
            raise
        from urllib.parse import quote
        endpoint = "repos/" + repo.removeprefix("github.com/") + "/git/ref/heads/" + quote(config["branch"], safe="")
        response = subprocess.run(["gh", "api", "--hostname", "github.com", endpoint],
                                  cwd=config["repo_dir"], capture_output=True, timeout=30, check=True)
        data = json.loads(response.stdout)
        target = data.get("object") if isinstance(data, dict) else None
        if not isinstance(target, dict) or target.get("type") != "commit":
            raise ValueError("Missing GitHub branch evidence")
        remote = [target.get("sha") or "", data.get("ref")]
    if (len(remote) != 2 or remote[1] != ref or not isinstance(remote[0], str)
            or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", remote[0])):
        raise ValueError("Cannot verify Scanbot target ref")
    return remote[0]


def catalog_summary(config, *, allow_local_ref=False, github_fallback=False):
    session = current_session() if allow_local_ref and not github_fallback else None
    cache_key = None
    if session is not None:
        cache_key = (
            str(Path(config["repo_dir"]).resolve()),
            config["repository"],
            config["branch"],
            scope_digest(config),
        )
        with session.lock:
            cached = session.catalog_summaries.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
    summary = _compute_catalog_summary(config, allow_local_ref=allow_local_ref, github_fallback=github_fallback)
    if session is not None and cache_key is not None:
        with session.lock:
            session.catalog_summaries[cache_key] = copy.deepcopy(summary)
    return summary


def _compute_catalog_summary(config, *, allow_local_ref=False, github_fallback=False):
    repo = config["repo_dir"]
    if repository_id(repo) != config["repository"]:
        raise ValueError("Scanbot repository identity changed")
    path = catalog_path(config)
    # A dirty checkout or an unpushed local commit is never publication evidence.
    tip = remote_tip(config, github_fallback=github_fallback)
    rev = tip
    if allow_local_ref:
        try:
            git(repo, "cat-file", "-e", f"{tip}^{{commit}}")
        except RuntimeError:
            rev = git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{config['branch']}^{{commit}}")
    entry = git(repo, "ls-tree", rev, "--", path)
    if not entry:
        legacy = legacy_catalog_path(config)
        if git(repo, "ls-tree", rev, "--", legacy):
            path = legacy
        else:
            if rev != tip:
                raise ValueError("Cannot verify missing Scanbot catalog at stale local ref")
            return dict(status="missing", path=path, tip=tip)
    if not git(repo, "ls-tree", rev, "--", path).startswith("100644 blob "):
        raise ValueError("Missing or unexpected Scanbot catalog file mode")
    raw = git(repo, "show", f"{rev}:{path}")
    if not raw.strip():
        if rev != tip:
            raise ValueError("Cannot verify empty Scanbot catalog at stale local ref")
        return dict(status="empty", path=path, tip=tip, categories=0, features=0)
    data = json.loads(raw, object_pairs_hook=unique_keys)
    if data == {}:
        if rev != tip:
            raise ValueError("Cannot verify empty Scanbot catalog at stale local ref")
        return dict(status="empty", path=path, tip=tip, categories=0, features=0)
    if (not isinstance(data, dict) or data.get("format") not in ("mtw-features-v1", "mtw-features-v2")
            or data.get("scope") != scope_digest(config)
            or any(data.get(k) != config[k] for k in ("repository", "branch"))):
        raise ValueError("Scanbot catalog identity mismatch")

    if data["format"] == "mtw-features-v2" and "categories" not in data and data.get("parts") == {}:
        if rev != tip:
            raise ValueError("Cannot verify empty Scanbot catalog at stale local ref")
        return dict(status="empty", path=path, tip=tip, categories=0, features=0)
    if data["format"] == "mtw-features-v1" and data.get("categories") == {}:
        if rev != tip:
            raise ValueError("Cannot verify empty Scanbot catalog at stale local ref")
        return dict(status="empty", path=path, tip=tip, categories=0, features=0)
    categories, features = validate_features(repo, rev, path, data)
    git(repo, "merge-base", "--is-ancestor", data["head"], rev)
    delta = catalog_delta(config, data["head"], rev)
    return dict(status="behind" if delta == "behind" or rev != tip else "valid", delta=delta, path=path, tip=tip,
                head=data["head"], categories=categories, features=features)


def catalog_needs_bootstrap(config, *, allow_local_ref=False):
    """Return (needs_initial_scan, summary) for .mtw/features on the target branch."""
    try:
        summary = catalog_summary(config, allow_local_ref=allow_local_ref)
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
        return False, dict(status="unverified", path=catalog_path(config))
    return summary["status"] in ("missing", "empty"), summary


def validate_features(repo, rev, path, data):
    def sha(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value)

    groups = (split_categories(repo, rev, path, data)
              if data["format"] == "mtw-features-v2" else data.get("categories"))
    if not sha(data.get("head")) or not isinstance(groups, dict):
        raise ValueError("Invalid Scanbot catalog header")
    ids = set()
    case_ids = set()
    for category, items in groups.items():
        if not category.strip() or not isinstance(items, list) or not items:
            raise ValueError("Invalid Scanbot category")
        for item in items:
            if (not isinstance(item, dict) or not sha(item.get("commit"))
                    or not all(isinstance(item.get(k), str) and item[k].strip() for k in ("id", "name", "change", "focus"))
                    or item["id"].strip() in ids):
                raise ValueError("Invalid or duplicate Scanbot feature")
            ids.add(item["id"].strip())
            validate_paths(item)
            if "regression" in item:
                case = item["regression"]
                fields = ("id", "precondition", "expected", "evidence")
                if (not isinstance(case, dict) or case.get("priority") not in ("P0", "P1")
                        or not all(isinstance(case.get(k), str) and case[k].strip() for k in fields)
                        or case["id"].strip() in case_ids):
                    raise ValueError("Invalid or duplicate Scanbot regression")
                case_ids.add(case["id"].strip())
    return len(groups), len(ids)


def check_publication(repo, config, path, mode, base, *, committed=False):
    """Validate the staged tree or the single child commit before publishing a catalog."""
    if mode not in CATALOG_FORMAT or path not in (catalog_path(config), legacy_catalog_path(config)):
        raise ValueError("Invalid catalog publication grant")
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base) or repository_id(repo) != config["repository"]:
        raise ValueError("Invalid catalog base or repository")
    head = git(repo, "rev-list", "--parents", "-1", "HEAD").split()
    if (head[1:] if committed else head[:1]) != [base]:
        raise ValueError("Unexpected catalog parent")
    revision = head[0] if committed else git(repo, "write-tree")
    data = read_catalog_file(repo, revision, path)
    version = CATALOG_FORMAT[mode]
    if (not isinstance(data, dict) or data.get("format") != version
            or data.get("scope") != scope_digest(config) or data.get("head") != base
            or any(data.get(k) != config[k] for k in ("repository", "branch"))):
        raise ValueError("Catalog identity does not match the selected grant and base")
    _, count = validate_features(repo, revision, path, data)
    allowed = {path}
    if mode == "split":
        allowed.update(part_path(path, key) for key in data["parts"])
    diff = subprocess.check_output(
        ["git", "diff", "--no-ext-diff", "--no-renames", "--name-status", "-z", base, revision, "--"],
        cwd=repo, timeout=60,
    ).decode("utf-8").split("\0")
    if not count or diff.pop() or not diff or len(diff) % 2:
        raise ValueError("Empty or incomplete catalog publication")
    part_prefix = parts_root(path) + "/"
    for status, name in zip(diff[::2], diff[1::2]):
        if status in ("A", "M") and name in allowed:
            continue
        if (mode == "split" and status == "D" and name not in allowed
                and name.startswith(part_prefix) and name.endswith(".json")):
            rel_key = name[len(part_prefix):-5]
            match = PART_KEY.fullmatch(rel_key)
            if match and not RESERVED_AREA.fullmatch(match["area"] or ""):
                continue
        raise ValueError(f"Outside Scanbot publication scope: {name!r}")
    return {"revision": revision, "features": count}


if __name__ == "__main__":
    from publisher_check import require_local
    parser = argparse.ArgumentParser(description=check_publication.__doc__)
    for option in ("repo", "workspace", "project", "repository", "branch", "path", "base"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--mode", choices=("allow", "split"), required=True)
    parser.add_argument("--committed", action="store_true")
    args = parser.parse_args()
    require_local(args.repo)
    print(json.dumps(check_publication(args.repo, vars(args), args.path, args.mode, args.base,
                                       committed=args.committed)))
