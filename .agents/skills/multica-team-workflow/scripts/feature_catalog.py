"""Read-only checks on Scanbot's committed catalog for native health reports."""

import argparse
import copy
import json
import re
import subprocess
from pathlib import Path

from exploration_policy import policy_from_catalog, preserve_archives
from multica_api import current_session
from native_contract import CATALOG_FORMAT, catalog_peer_branch, scope_digest
from qa_paths import DOKI, case_rules, profile_rules, validate_paths
from setup_workflow import git, repository_id


PART_KEY = re.compile(r"(?:(?P<area>[a-z][a-z0-9-]{0,47})/)?(?P<part>part-[a-z0-9][a-z0-9-]{0,47})")
RESERVED_AREA = re.compile(r"con|prn|aux|nul|com[1-9]|lpt[1-9]")
FEATURE_PRIORITIES = ("P0", "P1", "P2")
PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
PRIORITY_LABELS = {0: "P0", 1: "P1", 2: "P2"}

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
    r"workflow|dispatch|scheduler|transfer"
    r")(?:$|[\s/._·\-:])|"
    r"(?:核心|主链路|主流程|鉴权|登录|账号|"
    r"支付|计费|结账|账本|订单|会员|引擎|调度|工作流)",
    re.I,
)
_CORE_MODULE_EXTRA_RE = re.compile(
    r"(?:^|[/._\-])(?:api|gateway|server|backend|service|services|database|db|store|storage|sync)(?:$|[/._\-])",
    re.I,
)
_TESTCASE_COMMIT_SUBJECT_RE = re.compile(
    r"^fix(?:\([a-z0-9_-]+\))?:\s+(?:resolve\s+#\d+\s+)?(?:mtw|otw):\[testcase\](?:\s|$)",
    re.I,
)


def is_testcase_commit_subject(subject, scope):
    text = (subject or "").strip()
    if text in (
        "test(mtw): update automated test suite " + scope,
        "test(otw): update automated test suite " + scope,
    ):
        return True
    return bool(_TESTCASE_COMMIT_SUBJECT_RE.match(text))


def priority_keywords(data):
    """Compile project vocabulary as literals, never as repository-supplied regex."""
    raw = data.get("priority_keywords", {})
    if not isinstance(raw, dict) or set(raw) - {"core", "core_modules"}:
        raise ValueError("Invalid priority keywords")
    patterns = {}
    for kind, words in raw.items():
        if (not isinstance(words, list) or len(words) > 64
                or not all(isinstance(word, str) and re.fullmatch(r"[\w-]{1,40}", word) for word in words)):
            raise ValueError("Invalid priority keywords")
        atoms = [re.escape(w) if not w.isascii() else r"(?:^|[\s/._·\-:])" + re.escape(w) + r"(?=$|[\s/._·\-:])"
                 for w in words]
        if atoms:
            patterns[kind] = re.compile("|".join(atoms), re.I)
    return patterns


def _project_match(keywords, kind, text):
    return keywords and kind in keywords and keywords[kind].search(text)


def feature_priority_rank(category, feature, part_path=None, *, keywords=None):
    """Return (rank, label) with P0 (0) core > P1 (1) important > P2 (2) secondary."""
    if isinstance(feature, dict):
        explicit = feature.get("priority")
        if isinstance(explicit, str) and explicit.strip().upper() in PRIORITY_RANK:
            label = explicit.strip().upper()
            return PRIORITY_RANK[label], label
        reg = feature.get("regression")
        if isinstance(reg, dict):
            reg_prio = reg.get("priority")
            if isinstance(reg_prio, str) and reg_prio.strip().upper() in PRIORITY_RANK:
                label = reg_prio.strip().upper()
                return PRIORITY_RANK[label], label
        elif isinstance(reg, list):
            best_rank = None
            best_label = "P1"
            for case in reg:
                if isinstance(case, dict):
                    reg_prio = case.get("priority")
                    if isinstance(reg_prio, str) and reg_prio.strip().upper() in PRIORITY_RANK:
                        lbl = reg_prio.strip().upper()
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
    # Core signals win ties (e.g. `admin login`, `audit ledger`, 账号管理, 订单管理); secondary keywords only demote
    # features that carry no core signal.
    if _CORE_FEATURE_RE.search(text) or _project_match(keywords, "core", text):
        return 0, "P0"
    if _SECONDARY_FEATURE_RE.search(text):
        return 2, "P2"
    return 1, "P1"


def module_priority_rank(module_path, *, keywords=None):
    """Return (rank) for code modules during refactor audits: 0 core > 1 standard > 2 secondary."""
    text = (module_path or "").strip().strip("/")
    if not text or text == ".":
        return 1
    if _CORE_FEATURE_RE.search(text) or _project_match(keywords, "core", text):
        return 0
    if _SECONDARY_FEATURE_RE.search(text):
        return 2
    if _CORE_MODULE_EXTRA_RE.search(text) or _project_match(keywords, "core_modules", text):
        return 0
    return 1


def catalog_path(config):
    return ".mtw/features/index.json"


def legacy_catalog_path(config):
    return ".mtw/features/" + scope_digest(config) + ".json"


def catalog_read_identity(config, path, data, *, allow_scope_migration=False):
    """Classify a catalog for reading only. Publication and test evidence stay branch-bound."""
    if (not isinstance(data, dict) or data.get("format") not in CATALOG_FORMAT.values()
            or data.get("repository") != config["repository"]):
        return None
    branch, scope = data.get("branch"), data.get("scope")
    expected = scope_digest(config)
    if branch == config["branch"] and scope == expected:
        return "local"
    if path != catalog_path(config) or not isinstance(scope, str) or not scope.strip():
        return None

    # Past merges relabelled the index as main but kept rsi's scope on every
    # shard. Check both fields against this installation's pair, independently.
    peer = catalog_peer_branch(config)
    if (peer and data["format"] == CATALOG_FORMAT["split"]
            and branch in (config["branch"], peer)
            and scope in (expected, scope_digest(dict(config, branch=peer)))):
        return "shared"
    if allow_scope_migration and branch == config["branch"]:
        return "scope_mismatch"
    return None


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
    excludes = (":(exclude).mtw/features/**", ":(exclude).mtw/verify/**")

    def changed_since(base):
        raw = subprocess.check_output(
            ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
             base, rev, "--", ".", *excludes], cwd=repo, timeout=15)
        return set(raw.decode("utf8").split("\0")) - {""}

    paths = changed_since(head)
    if not paths:
        return "none"
    grant = (config.get("test_git_authorization") or {}).get("scope") or {}
    pw_root = grant.get("playwright_root", "")
    pw_dir = grant.get("playwright_test_dir", "tests/e2e")
    if TEST_MANIFEST_PATH not in paths or not all(
            is_testbot_allowed_path(path, playwright_root=pw_root, playwright_test_dir=pw_dir)
            for path in paths):
        return "behind"
    try:
        scope = scope_digest(config)
        cursor = rev
        for _ in range(32):
            parent = git(repo, "rev-list", "--parents", "-1", cursor).split()
            if len(parent) not in (2, 3):
                break
            subject = git(repo, "show", "-s", "--format=%s", cursor)
            if len(parent) == 2:
                subject_ok = is_testcase_commit_subject(subject, scope)
                allowed_verified_bases = {parent[1]}
            else:
                pr_subject = git(repo, "show", "-s", "--format=%s", parent[2])
                subject_ok = is_testcase_commit_subject(pr_subject, scope) or is_testcase_commit_subject(subject, scope)
                pr_parents = git(repo, "rev-list", "--parents", "-1", parent[2]).split()
                allowed_verified_bases = {parent[1]}
                if len(pr_parents) >= 2:
                    allowed_verified_bases.add(pr_parents[1])

            step_raw = subprocess.check_output(
                ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
                 parent[1], cursor, "--", ".", *excludes], cwd=repo, timeout=15)
            step_paths = set(step_raw.decode("utf8").split("\0")) - {""}
            if not step_paths:
                # Pure .mtw/features/** or .mtw/verify/** commit along first-parent.
                cursor = parent[1]
                if cursor == head or not changed_since(cursor):
                    return "test_assets_only"
                continue

            manifest = read_catalog_file(repo, cursor, TEST_MANIFEST_PATH)
            if (not subject_ok
                    or not isinstance(manifest, dict)
                    or manifest.get("format") != "mtw-tests-manifest-v1"
                    or manifest.get("scope") != scope
                    or not isinstance(manifest.get("items"), dict)
                    or manifest.get("last_verified_sha") not in allowed_verified_bases):
                break
            if not all(
                is_testbot_allowed_path(p, playwright_root=pw_root, playwright_test_dir=pw_dir)
                for p in step_paths
            ):
                break
            cursor = parent[1]
            if cursor == head or paths == changed_since(cursor):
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


def catalog_summary(config, *, allow_local_ref=False, github_fallback=False, allow_scope_migration=False):
    session = current_session() if allow_local_ref and not github_fallback else None
    cache_key = None
    if session is not None:
        cache_key = (
            str(Path(config["repo_dir"]).resolve()),
            config["repository"],
            config["branch"],
            scope_digest(config),
            bool(allow_scope_migration),
        )
        with session.lock:
            cached = session.catalog_summaries.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)
    summary = _compute_catalog_summary(
        config,
        allow_local_ref=allow_local_ref,
        github_fallback=github_fallback,
        allow_scope_migration=allow_scope_migration,
    )
    if session is not None and cache_key is not None:
        with session.lock:
            session.catalog_summaries[cache_key] = copy.deepcopy(summary)
    return summary


def _compute_catalog_summary(config, *, allow_local_ref=False, github_fallback=False, allow_scope_migration=False):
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
    identity = catalog_read_identity(config, path, data, allow_scope_migration=allow_scope_migration)
    if identity is None:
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
    if identity == "scope_mismatch":
        return dict(
            status="scope_mismatch",
            delta="scope_mismatch",
            path=path,
            tip=tip,
            head=data["head"],
            previous_scope=data["scope"],
            categories=categories,
            features=features,
        )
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
    policy_from_catalog(data)
    priority_keywords(data)
    def sha(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value)

    groups = (split_categories(repo, rev, path, data)
              if data["format"] == "mtw-features-v2" else data.get("categories"))
    if not sha(data.get("head")) or not isinstance(groups, dict):
        raise ValueError("Invalid Scanbot catalog header")
    rules = profile_rules(data, lambda name: read_catalog_file(repo, rev, name))
    case_rules(data, lambda name: read_catalog_file(repo, rev, name))
    doki = (data.get("repository"), data.get("branch")) == DOKI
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
            if "priority" in item and item["priority"] not in FEATURE_PRIORITIES:
                raise ValueError("Invalid Scanbot feature priority")
            if "introduced_commit" in item and not sha(item["introduced_commit"]):
                raise ValueError("Invalid Scanbot feature introduced_commit")
            ids.add(item["id"].strip())
            validate_paths(item, doki=doki, rules=rules)
            if "regression" in item:
                case = item["regression"]
                fields = ("id", "precondition", "expected", "evidence")
                if (not isinstance(case, dict) or case.get("priority") not in ("P0", "P1")
                        or not all(isinstance(case.get(k), str) and case[k].strip() for k in fields)
                        or case["id"].strip() in case_ids):
                    raise ValueError("Invalid or duplicate Scanbot regression")
                case_ids.add(case["id"].strip())
    return len(groups), len(ids)


def catalog_tree_paths(repo, revision):
    raw = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "-z", revision, "--", ".mtw/features"],
        cwd=repo, timeout=15,
    ).decode("utf-8")
    return set(raw.split("\0")) - {""}


def validate_publication_layout(repo, revision, path, data):
    """Publication owns one complete catalog, not just the files changed this round."""
    expected = {path}
    if data["format"] == CATALOG_FORMAT["split"]:
        expected.update(part_path(path, key) for key in data["parts"])
    extra = catalog_tree_paths(repo, revision) - expected
    if extra:
        raise ValueError("Unreferenced catalog files: " + ", ".join(sorted(extra)))


def legacy_cleanup_paths(repo, config, base):
    """Allow removing existing, same-repository/branch legacy catalogs during migration."""
    allowed = set()
    existing = catalog_tree_paths(repo, base)
    placeholder = ".mtw/features/.gitkeep"
    if (placeholder in existing and git(repo, "ls-tree", base, "--", placeholder).startswith("100644 blob ")
            and not git(repo, "show", f"{base}:{placeholder}").strip()):
        allowed.add(placeholder)
    for name in existing:
        match = re.fullmatch(r"\.mtw/features/([0-9a-f]{16})\.json", name)
        if not match:
            continue
        try:
            data = read_catalog_file(repo, base, name)
            if (not isinstance(data, dict) or data.get("format") not in CATALOG_FORMAT.values()
                    or data.get("repository") != config["repository"] or data.get("branch") != config["branch"]
                    or data.get("scope") != match[1]):
                continue
            paths = {name}
            if data["format"] == CATALOG_FORMAT["split"]:
                split_categories(repo, base, name, data)
                paths.update(part_path(name, key) for key in data["parts"])
            allowed.update(paths)
        except (ValueError, RuntimeError):
            continue
    return allowed


def check_publication(repo, config, path, mode, base, *, committed=False):
    """Validate the staged tree or the single child commit before publishing a catalog."""
    if mode not in CATALOG_FORMAT or path != catalog_path(config):
        raise ValueError("Invalid catalog publication grant")
    if not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base) or repository_id(repo) != config["repository"]:
        raise ValueError("Invalid catalog base or repository")
    head = git(repo, "rev-list", "--parents", "-1", "HEAD").split()
    if committed:
        if head[1:] != [base]:
            raise ValueError("Unexpected catalog parent")
    else:
        if not head:
            raise ValueError("Unexpected catalog parent")
        ancestor_ok = False
        try:
            git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", base, head[0])
            ancestor_ok = True
        except (subprocess.CalledProcessError, RuntimeError):
            try:
                ancestor_ok = git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD") == base
            except (subprocess.CalledProcessError, RuntimeError):
                ancestor_ok = False
        if not ancestor_ok:
            raise ValueError("Unexpected catalog parent")
        if (git(repo, "diff", "--name-only", "-z") or git(repo, "ls-files", "-u")
                or git(repo, "ls-files", "--others", "--exclude-standard", "-z")):
            raise ValueError("Unstaged, untracked or unmerged paths in catalog worktree")
    revision = head[0] if committed else git(repo, "write-tree")
    data = read_catalog_file(repo, revision, path)
    version = CATALOG_FORMAT[mode]
    if (not isinstance(data, dict) or data.get("format") != version
            or data.get("scope") != scope_digest(config) or data.get("head") != base
            or any(data.get(k) != config[k] for k in ("repository", "branch"))):
        raise ValueError("Catalog identity does not match the selected grant and base")
    _, count = validate_features(repo, revision, path, data)
    previous_path = path if git(repo, "ls-tree", base, "--", path) else legacy_catalog_path(config)
    if git(repo, "ls-tree", base, "--", previous_path):
        previous = read_catalog_file(repo, base, previous_path)
        if any(previous.get(k) != data.get(k) for k in ("project", "qa_profiles", "qa_cases", "priority_keywords")):
            raise ValueError("Catalog refresh cannot change QA profile binding or priority keywords")
        preserve_archives(policy_from_catalog(previous), policy_from_catalog(data))
        def feature_map(doc, ref, doc_path):
            groups = (split_categories(repo, ref, doc_path, doc) if doc.get("format") == "mtw-features-v2" and doc.get("parts")
                      else doc.get("categories") or {})
            return {feature["id"]: feature for features in groups.values() for feature in features}
        current_features = feature_map(data, revision, path)
        for fid, feature in feature_map(previous, base, previous_path).items():
            if (fid in current_features and "introduced_commit" in feature
                    and current_features[fid].get("introduced_commit") != feature["introduced_commit"]):
                raise ValueError("Catalog refresh cannot rewrite feature introduced_commit")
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
    cleanup = legacy_cleanup_paths(repo, config, base)
    for status, name in zip(diff[::2], diff[1::2]):
        if status in ("A", "M") and name in allowed:
            continue
        if status == "D" and name in cleanup:
            continue
        if (status == "D" and name not in allowed
                and name.startswith(part_prefix) and name.endswith(".json")):
            rel_key = name[len(part_prefix):-5]
            match = PART_KEY.fullmatch(rel_key)
            if match and not RESERVED_AREA.fullmatch(match["area"] or ""):
                continue
        raise ValueError(f"Outside Scanbot publication scope: {name!r}")
    validate_publication_layout(repo, revision, path, data)
    return {"revision": revision, "features": count}


def validate_head_catalog(repo, config, path, mode):
    """Validate the committed catalog tree at HEAD (used in post-merge stage-2 verification)."""
    if mode not in CATALOG_FORMAT or path != catalog_path(config):
        raise ValueError("Invalid catalog publication grant")
    if repository_id(repo) != config["repository"]:
        raise ValueError("Invalid catalog base or repository")
    revision = git(repo, "rev-parse", "HEAD")
    data = read_catalog_file(repo, revision, path)
    version = CATALOG_FORMAT[mode]
    cat_head = data.get("head") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("format") != version
            or data.get("scope") != scope_digest(config)
            or not isinstance(cat_head, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", cat_head)
            or any(data.get(k) != config[k] for k in ("repository", "branch"))):
        raise ValueError("Catalog identity does not match the selected grant and base")
    try:
        git(repo, "--no-replace-objects", "merge-base", "--is-ancestor", cat_head, revision)
    except (subprocess.CalledProcessError, RuntimeError) as exc:
        raise ValueError("Catalog head is not an ancestor of merged HEAD") from exc
    _, count = validate_features(repo, revision, path, data)
    if not count:
        raise ValueError("Empty or incomplete catalog publication")
    validate_publication_layout(repo, revision, path, data)
    return {"revision": revision, "features": count}


def _has_symlink_or_junction_component(path: Path) -> bool:
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or getattr(candidate, "is_junction", lambda: False)():
            return True
    return False


def _require_issue_worktree(repo, repository=None):
    from publisher_check import _git as pub_git, check_origin, personal_identity_error

    try:
        raw = Path(repo)
        if _has_symlink_or_junction_component(raw):
            raise ValueError("unregistered_worktree_root")
        root = raw.resolve(strict=True)
        dot_git = root / ".git"
        if not dot_git.exists() or dot_git.is_symlink() or getattr(dot_git, "is_junction", lambda: False)():
            raise ValueError("unregistered_worktree_root")
        rc, top, _ = pub_git(root, "rev-parse", "--show-toplevel")
        if rc or Path(top).resolve() != root:
            raise ValueError("unregistered_worktree_root")
        if repository is not None:
            check_origin(root, repository)
        error = personal_identity_error(root)
        if error:
            raise ValueError(error)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise SystemExit("publisher_preflight_unavailable") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    from publisher_check import require_local
    parser = argparse.ArgumentParser(description=check_publication.__doc__)
    for option in ("repo", "workspace", "project", "repository", "branch", "path", "base"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--mode", choices=("allow", "split"), required=True)
    parser.add_argument("--committed", action="store_true")
    parser.add_argument("--validate-head", action="store_true")
    parser.add_argument("--issue-worktree", action="store_true")
    args = parser.parse_args()
    if args.issue_worktree:
        _require_issue_worktree(args.repo, repository=args.repository)
    elif not args.validate_head:
        require_local(args.repo)
    if args.validate_head:
        print(json.dumps(validate_head_catalog(args.repo, vars(args), args.path, args.mode)))
    else:
        print(json.dumps(check_publication(args.repo, vars(args), args.path, args.mode, args.base,
                                           committed=args.committed)))
