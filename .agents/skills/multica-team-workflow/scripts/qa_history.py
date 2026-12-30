"""Revision-bound hints for ranking previously tested paths. Never cache an open issue."""

import hashlib
import json
import re
from pathlib import Path

import qa_paths
from native_contract import issue_meta
from resources import save

MAX_ENTRIES = 4096
MAX_BYTES = 1024 * 1024
_DIGEST = re.compile("[0-9a-f]{32}")
_CATEGORY = re.compile(r"^- \*\*功能分类\*\*：([^（\r\n]+)（`[^`\r\n]+`）\r?$", re.M)


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()[:32]


def _key(item, project, scope):
    # Retain only finished, scoped, versioned agent sessions. Reopened, manually
    # edited, cross-project and legacy items always take the regular read path.
    if (item.get("status") != "done" or item.get("creator_type") != "agent"
            or item.get("project_id") != project or issue_meta(item).get("mtw_native_scope") != scope
            or type(item.get("revision")) is not int or item["revision"] < 1
            or not item.get("updated_at") or not item.get("id")):
        return None
    return digest(item["id"], item["revision"], item["updated_at"], item.get("title"), item.get("creator_id"))


def _summary(row, scope):
    # Only canonical feature sessions can be represented by two hashes.
    # Legacy category matching and sweep/refactor ranking still need the text.
    text = row.get("description") or ""
    if ("qa_mode=refactor" in text or "qa_mode=sweep" in text or " refactor:" in (row.get("title") or "")
            or " sweep:" in (row.get("title") or "") or text.count("- **功能分类**：") != 1):
        return None
    category = _CATEGORY.search(text)
    if not category:
        return None
    try:
        target = qa_paths.session_target(row, scope)
    except (TypeError, ValueError, KeyError):
        return None
    if target:
        feature, path, _ = target
        return [digest(feature, path["id"] if path else None), digest(category[1])]


def _read(path):
    try:
        if path.is_symlink() or path.resolve() != path or path.stat().st_size > MAX_BYTES:
            return {}
        value = json.loads(path.read_bytes())
        if isinstance(value, dict) and len(value) <= MAX_ENTRIES:
            return {k: v for k, v in value.items() if _DIGEST.fullmatch(k)
                    and isinstance(v, list) and len(v) == 2
                    and all(isinstance(s, str) and _DIGEST.fullmatch(s) for s in v)}
    except (OSError, ValueError, RuntimeError, RecursionError):
        pass
    return {}


def prepare(dispatcher, items):
    """Return per-issue ranking hints. On a miss, hydrate exactly as before."""
    if not dispatcher.runtime_home or dispatcher.dry_run or not dispatcher.require_live_trigger:
        dispatcher._ensure_descriptions(items)
        return {}
    project, scope = dispatcher.project, dispatcher.scope
    identity = digest("qa-v1", dispatcher.workspace, project, scope, dispatcher.control_id)
    path = Path(dispatcher.runtime_home) / f"dispatch-qa-history-{identity}.json"
    cached = _read(path)
    hints, retained = {}, {}

    def needs_read(item):
        key = _key(item, project, scope)
        if key not in cached:
            return True
        hints[item["id"]] = retained[key] = cached[key]
        return False

    def remember(item, detail):
        key = _key(item, project, scope)
        if key and key == _key(detail, project, scope):
            summary = _summary(detail, scope)
            if summary:
                retained[key] = summary

    dispatcher._ensure_descriptions(items, predicate=needs_read, on_detail=remember)
    if len(retained) > MAX_ENTRIES:
        retained = {k: retained[k] for k in sorted(retained)[:MAX_ENTRIES]}
    if retained != cached:
        try:
            save(path, retained)
        except (OSError, ValueError, RuntimeError):
            pass  # Ranking hints must never delay a ticket or grant permission.
    return hints
