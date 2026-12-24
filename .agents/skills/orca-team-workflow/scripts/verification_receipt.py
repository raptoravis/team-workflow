"""Tamper-evident verification receipts binding candidate tree, commands digest, log hashes, and upstream baseline allowance."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from checks import file_sha256, stable_digest
from contracts import format_utc, valid_sha
from state_store import ensure_safe_path, read_json, write_json


def _receipt_file(home: Path, issue_number: int, stage: str) -> Path:
    slug = stage.replace(":", "-").replace("/", "-")
    return ensure_safe_path(Path(home) / "verify-receipts" / f"issue-{issue_number}-{slug}.json")


def record_verification_receipt(
    home: Path,
    *,
    issue_number: int,
    stage: str,
    tree_sha: str,
    base_sha: str | None,
    commands: list[str],
    results: list[dict[str, Any]],
    ticket: str | None = None,
    upstream_failed: list[str] | None = None,
) -> dict[str, Any]:
    """Validate check results and persist an immutable cryptographic verification receipt outside the worktree."""
    if not valid_sha(tree_sha):
        raise ValueError(f"Invalid tree_sha for verification receipt: {tree_sha!r}")
    if len(results) != len(commands):
        raise ValueError(f"Verification receipt results count ({len(results)}) must match commands count ({len(commands)})")
    if upstream_failed:
        allowed = set(upstream_failed)
        bad = [r for r in results if not r.get("ok")]
        if any(r.get("command") not in allowed for r in bad):
            raise ValueError("Unexcused failed commands cannot be recorded in verification receipt")
    elif any(not r.get("ok") for r in results):
        raise ValueError("Failed check results cannot produce a green verification receipt")

    logs: list[list[str]] = []
    for row in results:
        lf = row.get("log_file")
        if isinstance(lf, str) and lf and Path(lf).is_file():
            p = ensure_safe_path(Path(lf), must_exist=True)
            logs.append([str(p), file_sha256(p)])

    commands_digest = stable_digest(list(commands))
    payload: dict[str, Any] = {
        "version": 1,
        "issue_number": int(issue_number),
        "stage": stage,
        "ticket": ticket or "",
        "tree_sha": tree_sha,
        "base_sha": base_sha or "",
        "commands_digest": commands_digest,
        "commands": list(commands),
        "logs": logs,
        "recorded_at": format_utc(datetime.now(timezone.utc)),
    }
    if upstream_failed:
        payload["upstream_failed"] = list(upstream_failed)
    payload["receipt_digest"] = stable_digest({k: v for k, v in payload.items() if k != "receipt_digest"})

    target = _receipt_file(home, issue_number, stage)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json(target, payload)
    return payload


def verify_stored_receipt(
    home: Path,
    *,
    issue_number: int,
    stage: str,
    expected_tree_sha: str | None = None,
    expected_commands: list[str] | None = None,
) -> tuple[bool, dict[str, Any] | None, str | None]:
    """Verify an on-disk receipt matches expected_tree_sha and its own integrity digest & log hashes."""
    path = _receipt_file(home, issue_number, stage)
    if not path.is_file():
        return False, None, "missing_receipt"
    doc = read_json(path)
    if not isinstance(doc, dict):
        return False, None, "corrupt_receipt"
    expected_digest = stable_digest({k: v for k, v in doc.items() if k != "receipt_digest"})
    if doc.get("receipt_digest") != expected_digest:
        return False, doc, "receipt_digest_mismatch"
    if expected_tree_sha is not None and doc.get("tree_sha") != expected_tree_sha:
        return False, doc, "receipt_tree_mismatch"
    if expected_commands is not None and doc.get("commands_digest") != stable_digest(list(expected_commands)):
        return False, doc, "receipt_commands_mismatch"
    for entry in doc.get("logs") or ():
        if not isinstance(entry, list) or len(entry) != 2:
            return False, doc, "invalid_receipt_log_entry"
        lp = Path(entry[0])
        if not lp.is_file() or file_sha256(lp) != entry[1]:
            return False, doc, "receipt_log_hash_mismatch"
    return True, doc, None
