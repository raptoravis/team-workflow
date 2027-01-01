"""Catalog-owned retirement rules and bounded recent-feature scheduling."""

from datetime import datetime, timedelta, timezone
import re
import subprocess

import qa_history


ARCHIVE_KEYS = ("archived_features", "archived_prefixes", "archived_categories", "archived_paths")


def policy_from_catalog(data):
    raw = data.get("exploration", {})
    if not isinstance(raw, dict) or set(raw) - {*ARCHIVE_KEYS, "freshness_half_life_days", "freshness_max_weight", "history_days"}:
        raise ValueError("Invalid exploration policy")
    result = dict(freshness_half_life_days=7, freshness_max_weight=8, history_days=30)
    for key in ARCHIVE_KEYS:
        rules = raw.get(key, {})
        if (not isinstance(rules, dict) or any(
                not isinstance(k, str) or not k.strip() or k != k.strip()
                or not isinstance(v, str) or not v.strip() for k, v in rules.items())):
            raise ValueError("Invalid exploration archive rules")
        result[key] = dict(rules)
    for key, low, high in (("freshness_half_life_days", 1, 365), ("freshness_max_weight", 1, 100), ("history_days", 1, 365)):
        value = raw.get(key, result[key])
        if type(value) is not int or not low <= value <= high:
            raise ValueError("Invalid exploration " + key)
        result[key] = value
    return result


def archive_reason(policy, category, feature):
    fid = feature.get("id", "").strip()
    return (policy.get("archived_features", {}).get(fid)
            or policy.get("archived_categories", {}).get(category)
            or next((reason for prefix, reason in policy.get("archived_prefixes", {}).items()
                     if fid.startswith(prefix)), None))


def path_archive_reason(policy, feature_id, path):
    return policy.get("archived_paths", {}).get(feature_id + "/" + path["id"]) if path else None


def archive_scope(policy):
    return {key: list(policy[key]) for key in ARCHIVE_KEYS if policy.get(key)}


def preserve_archives(previous, current):
    """Automated catalog refresh may add retirements, but cannot reactivate them."""
    for key in ARCHIVE_KEYS:
        if any(current[key].get(name) != reason for name, reason in previous[key].items()):
            raise ValueError("Catalog refresh cannot remove or rewrite exploration archive rules")


def feature_weights(repo, tip, policy, *, now=None):
    """Missing history affects ranking only; it never suppresses an active feature."""
    if not repo or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", tip or ""):
        return {}
    now = now or datetime.now(timezone.utc)
    try:
        result = subprocess.run(
            ["git", "log", "--format=%H%x09%ct", "--max-count=5000",
             "--until=" + now.isoformat(), tip, "--", ".", ":(exclude).mtw/features/**",
             ":(exclude).mtw/tests/**", ":(exclude).mtw/verify/**"],
            cwd=repo, capture_output=True, encoding="utf8", timeout=15,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode:
            return {}
        weights = {}
        for line in result.stdout.splitlines():
            sha, stamp = line.split("\t")
            age = max(0, (now.timestamp() - int(stamp)) / 86400)
            weights[sha] = 1 + (policy["freshness_max_weight"] - 1) * 2 ** (-age / policy["freshness_half_life_days"])
        return weights
    except (OSError, subprocess.SubprocessError):
        return {}


def feature_counts(rows, feature_ids, policy, *, now=None):
    """Count feature turns, including queued reservations; ignore retired/cancelled work."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=policy["history_days"])
    counts = {}
    for row in rows:
        if row.get("status") in ("cancelled", "canceled"):
            continue
        try:
            created = datetime.fromisoformat((row.get("created_at") or "").replace("Z", "+00:00"))
            if created < cutoff or created > now:
                continue
        except (TypeError, ValueError):
            continue
        for fid in issue_features(row, feature_ids):
            counts[fid] = counts.get(fid, 0) + 1
    return counts


def issue_features(row, feature_ids):
    if target := qa_history.structured_target(row):
        return {target[0]} & feature_ids
    match = re.search(r"功能\s*ID(?:\*\*)?\s*[：:]\s*`([^`\r\n]+)`", row.get("description") or "")
    if match:
        return {match[1]} & feature_ids
    title = row.get("title") or ""
    return {fid for fid in feature_ids
            if re.search(rf"(?<![A-Za-z0-9._-]){re.escape(fid)}(?![A-Za-z0-9._-])", title)}


def exploration_score(feature, weights, counts):
    return (counts.get(feature["id"], 0) + 1) / weights.get(origin_commit(feature), 1)


def origin_commit(feature):
    return feature.get("introduced_commit") or feature.get("commit")
