"""Correlate scoped QA evidence, the committed catalog and historical defects."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from functools import lru_cache
import re
import subprocess

from dispatch_runtime import _paths
import feature_catalog as catalog
from exploration_policy import archive_reason, path_archive_reason, policy_from_catalog
from native_contract import scope_digest, valid_sha
import qa_paths
from setup_workflow import git, repository_id


def labels(row):
    return {x["name"] for x in row.get("labels") or []}


def closed(row):
    return (row.get("status_category") or row["status"]) in {"done", "closed", "cancelled", "canceled"}


def time_of(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("缺少时区")
    return result


def local_tip(state):
    repo = state["repo_dir"]
    if repository_id(repo) != state["repository"]:
        raise ValueError("仓库身份不符")
    return git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{state['branch']}^{{commit}}")


def ancestry(repo):
    reachable_cache = {}
    commit_exists_cache = {}
    shallow_res = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=repo, capture_output=True, encoding="utf-8", errors="replace",
        timeout=10, stdin=subprocess.DEVNULL,
    )
    is_shallow = shallow_res.returncode != 0 or shallow_res.stdout.strip() == "true"

    def _commit_exists(sha):
        if sha not in commit_exists_cache:
            res = subprocess.run(
                ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
                cwd=repo, capture_output=True, timeout=10, stdin=subprocess.DEVNULL,
            )
            commit_exists_cache[sha] = (res.returncode == 0)
        return commit_exists_cache[sha]

    def _reachable(tip):
        if tip not in reachable_cache:
            res = subprocess.run(
                ["git", "rev-list", "--max-count=5000", tip],
                cwd=repo, capture_output=True, encoding="utf-8", errors="replace",
                timeout=10, stdin=subprocess.DEVNULL,
            )
            if res.returncode == 0:
                shas = res.stdout.splitlines()
                # Only treat a rev-list window as authoritative for False when full history reached roots (< 5000).
                reachable_cache[tip] = (set(shas), (not is_shallow) and len(shas) < 5000)
            else:
                reachable_cache[tip] = None
        return reachable_cache[tip]

    @lru_cache(maxsize=4096)
    def includes(base, tip):
        if not valid_sha(base) or not valid_sha(tip):
            return None
        if base == tip:
            return True
        cached = _reachable(tip)
        if cached is not None:
            ancestors, complete = cached
            if base in ancestors:
                return True
            if complete:
                return False if _commit_exists(base) else None
        status = subprocess.run(["git", "merge-base", "--is-ancestor", base, tip], cwd=repo,
                                capture_output=True, timeout=10, stdin=subprocess.DEVNULL).returncode
        return {0: True, 1: False}.get(status)
    return includes


def read_quality(state):
    repo = state["repo_dir"]
    rev = local_tip(state)
    path = catalog.catalog_path(state)
    if not git(repo, "ls-tree", rev, "--", path):
        path = catalog.legacy_catalog_path(state)
    index = catalog.read_catalog_file(repo, rev, path)
    if catalog.catalog_read_identity(state, path, index) is None:
        raise ValueError("清单范围不符")
    catalog.validate_features(repo, rev, path, index)
    groups = (catalog.split_categories(repo, rev, path, index) if index["format"] == "mtw-features-v2"
              else index["categories"])
    includes = ancestry(repo)
    if not includes(index["head"], rev):
        raise ValueError("无法确认功能目录基线")
    manifest = None
    try:
        doc = catalog.read_catalog_file(repo, rev, ".mtw/tests/manifest.json")
        if (isinstance(doc, dict) and doc.get("format") == "mtw-tests-manifest-v1"
                and doc.get("scope") == scope_digest(state) and isinstance(doc.get("items"), dict)
                and includes(doc.get("last_verified_sha"), rev)):
            manifest = doc["items"]
    except (ValueError, RuntimeError):
        pass  # No usable ledger is different from zero coverage.
    delta = catalog.catalog_delta(state, index["head"], rev)
    rules = qa_paths.profile_rules(index, lambda name: catalog.read_catalog_file(repo, rev, name))
    bindings = qa_paths.case_rules(index, lambda name: catalog.read_catalog_file(repo, rev, name))
    return dict(qa_profiles=rules, qa_cases=bindings, priority_keywords=catalog.priority_keywords(index), tip=rev, baseline=index["head"], groups=groups, manifest=manifest, includes=includes,
                catalog_behind=delta == "behind", catalog_delta=delta, exploration=policy_from_catalog(index))


def is_explore_intake_carrier(row):
    meta = row.get("metadata") or {}
    if meta.get("mtw_intake_origin") == "explorebot":
        return True
    desc = row.get("description") or ""
    return "qa_mode=unified_intake" in desc


def sessions(state, rows):
    result = defaultdict(list)
    scope = scope_digest(state)
    for row in rows:
        if is_explore_intake_carrier(row):
            continue
        meta = row.get("metadata") or {}
        body = row.get("description") or ""
        ticket = meta.get("mtw_ticket")
        if (not (labels(row) & {"mtw:type:explore", "mtw:type:qa-session"}) or row["status"] != "done"
                or not body.startswith(f"MTW_QA_SESSION {scope} ") or meta.get("mtw_native_scope") != scope
                or not ticket or meta.get("mtw_result") != f"{ticket}:done" or "qa_mode=refactor" in body or "qa_mode=sweep" in body):
            continue
        fid = re.search(r"功能\s*ID[：:]\s*\x60([^\x60]+)\x60", body)
        head = re.search(r"派单时 HEAD[：:]\s*\x60([a-f0-9]{40})\x60", body)
        try:
            path = qa_paths.read_marker(row)
        except ValueError:
            continue
        if fid and head:
            key = fid[1], path["id"] if path else None
            result[key].append((time_of(row["created_at"]), head[1], row["identifier"]))
    return result


def coverage(state, rows, source, now):
    evidence = sessions(state, rows)
    manifest, includes = source["manifest"], source["includes"]
    doki = (state["repository"], state["branch"]) == qa_paths.DOKI
    totals, areas, gaps = Counter(), {}, []
    policy = source.get("exploration") or policy_from_catalog({})
    for category, features in source["groups"].items():
        area = Counter()
        for feature in features:
            if archive_reason(policy, category, feature):
                area["archived"] += 1
                continue
            fid, change = feature["id"], feature["commit"]
            entry = (manifest or {}).get(fid)
            auto = "unknown" if manifest is None else "missing"
            if isinstance(entry, dict):
                auto = entry.get("status", "unknown")
                if entry.get("feature_commit") != change:
                    auto = "stale"
                elif auto == "covered" and not (
                        includes(change, entry.get("last_passed_sha"))
                        and includes(entry.get("last_passed_sha"), source["tip"])
                        and any(entry.get(k) for k in ("unit", "integration", "e2e"))):
                    auto = "unverified"
            area["features"] += 1
            area["automated"] += auto == "covered"
            paths = [path for path in qa_paths.paths_for(feature, doki, source.get("qa_profiles"), source.get("qa_cases"))
                     if not path_archive_reason(policy, fid, path)]
            if paths and paths[0] and evidence.get((fid, None)):
                area["feature_only"] += 1
            tested = 0
            prio_rank, prio_label = catalog.feature_priority_rank(category, feature, keywords=source.get("priority_keywords"))
            for path in paths:
                pid = path["id"] if path else None
                history = evidence[fid, pid]
                current = [item for item in history if includes(change, item[1]) and includes(item[1], source["tip"])]
                if current:
                    tested += 1
                    reason = "older_30d" if max(current)[0] < now - timedelta(days=30) else "current"
                else:
                    reason = ("version_unconfirmed" if history else "feature_only"
                              if pid and evidence.get((fid, None)) else "no_session")
                area["paths"] += 1
                area["covered_paths"] += bool(current)
                if reason != "current" or auto != "covered":
                    gaps.append(dict(feature=fid, path=pid, category=category, priority=prio_label,
                                     qa=reason, automation=auto,
                                     last_session=max(current or history)[2] if history else None,
                                     legacy_session=(max(evidence[fid, None])[2] if reason == "feature_only" else None),
                                     regression=bool(feature.get("regression"))))
            area["full_qa"] += tested == len(paths) and bool(paths)
        areas[category] = dict(area)
        totals.update(area)
    gaps.sort(key=lambda g: (
        catalog.PRIORITY_RANK.get(g.get("priority"), 1),
        0 if g.get("qa") != "current" else 1,
        0 if g.get("automation") != "covered" else 1,
        g.get("feature") or "",
        g.get("path") or "",
    ))
    return dict(tip=source["tip"], baseline=source["baseline"], catalog_behind=source.get("catalog_behind"),
                catalog_delta=source.get("catalog_delta"), manifest=manifest is not None,
                totals=dict(totals), areas=areas, gaps=gaps)


def patterns(rows):
    """Only identify candidates. A shared file alone cannot prove a shared cause."""
    files, words, seen, pairs = defaultdict(list), defaultdict(list), {}, []
    bugs = [r for r in rows if "mtw:type:bug" in labels(r) and r["status"] not in ("canceled", "cancelled")]
    for row in sorted(bugs, key=lambda x: x["created_at"]):
        ident = row["identifier"]
        paths = _paths(row)
        for path in paths:
            files[path].append(ident)
        raw_title = re.sub(r"^(?:mtw:(?:\[[a-z-]+\]\s*)?|mtw-)", "", row["title"].strip(), flags=re.I)
        text = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", raw_title.lower())[:180]
        tokens = {text[i:i+2] for i in range(len(text)-1)}
        candidates = Counter(i for t in tokens for i in words[t][-100:])
        for old, hits in candidates.most_common(12):
            previous, other = seen[old]
            score = hits / len(tokens | other)
            if hits < 4 or score < .55:
                continue
            reopened = (previous["status"] == "done" and time_of(previous["updated_at"]) < time_of(row["created_at"]))
            pairs.append(dict(issues=[old, ident], similarity=round(score, 2),
                              kind="possible_recurrence" if reopened else "similar_title"))
        seen[ident] = row, tokens
        for token in tokens:
            words[token].append(ident)
    shared = [dict(file=p, issues=ids) for p, ids in sorted(files.items()) if len(ids) >= 2]
    return dict(similar=pairs, common_files=shared)

