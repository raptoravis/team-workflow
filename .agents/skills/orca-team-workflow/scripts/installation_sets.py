"""Multi-set installation cache discovery, hostname ownership protection, and set.json descriptors for OTW."""

from __future__ import annotations

import re
import socket
from pathlib import Path, PureWindowsPath
from typing import Any

from state_store import ensure_safe_path, read_json, write_json

SET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")


def host_name() -> str:
    return socket.gethostname().split(".")[0].lower()


def valid_set_id(value: str) -> str:
    cleaned = (value or "").strip()
    if not SET_ID_RE.fullmatch(cleaned):
        raise ValueError("Set ID must contain 1-48 ASCII letters, digits, hyphens, or underscores")
    return cleaned.lower()


def descriptor(home: Path) -> dict[str, Any]:
    safe_home = ensure_safe_path(Path(home))
    file = safe_home / "set.json"
    if file.exists():
        ensure_safe_path(file)
        data = read_json(file, default={})
        return data if isinstance(data, dict) else {}
    return {}


def is_populated(home: Path) -> bool:
    return (
        (home / "config.json").exists()
        or (home / "set.json").exists()
        or (home / "ledger.json").exists()
        or (home / "state.json").exists()
    )


def family_name(meta: dict[str, Any], fallback: Path) -> str:
    if isinstance(meta.get("base_name"), str) and meta["base_name"].strip():
        return meta["base_name"].strip()
    val = str(meta.get("base_dir") or fallback)
    return PureWindowsPath(val).name if "\\" in val else Path(val).name


def discover_sets(base_dir: Path) -> list[dict[str, Any]]:
    """List populated installation sets belonging to the same `<base>[--<set_id>]` cache family."""
    safe_base = ensure_safe_path(base_dir)
    rows: list[dict[str, Any]] = []
    candidates = [safe_base]
    if safe_base.parent.is_dir():
        candidates.extend(sorted(safe_base.parent.glob(f"{safe_base.name}--*")))
    for cand in candidates:
        if not cand.is_dir():
            continue
        try:
            safe_cand = ensure_safe_path(cand)
        except ValueError:
            continue
        if not is_populated(safe_cand):
            continue
        meta = descriptor(safe_cand)
        if meta and family_name(meta, safe_cand) != safe_base.name:
            continue
        cfg = read_json(safe_cand / "config.json", default={}) or {}
        if safe_cand == safe_base:
            sid = str(meta.get("set_id") or cfg.get("set_id") or "default").lower()
        else:
            suffix = safe_cand.name[len(safe_base.name) + 2 :]
            sid = str(meta.get("set_id") or cfg.get("set_id") or suffix).lower()
            if sid != suffix.lower():
                raise ValueError(f"Cached set ID {sid!r} does not match directory {safe_cand.name!r}")
        if any(r["id"] == sid for r in rows):
            raise ValueError(f"Duplicate cached set ID {sid!r} in {safe_base.parent}")
        rows.append({
            "id": sid,
            "home": str(safe_cand),
            "hostname": meta.get("hostname") or "",
            "repository": cfg.get("repository") or meta.get("repository") or "",
            "branch": cfg.get("branch") or meta.get("branch") or "",
            "repo_dir": cfg.get("repo_dir") or meta.get("repo_dir") or "",
        })
    return rows


def resolve_installation_set(
    requested_state_dir: Path,
    *,
    set_id: str | None = None,
    new_set: bool = False,
    cleanup: bool = False,
    apply: bool = False,
) -> tuple[Path, str, Path]:
    """Resolve `(resolved_home, resolved_set_id, family_base_dir)` with cross-machine protection."""
    requested = ensure_safe_path(Path(requested_state_dir).expanduser())
    meta = descriptor(requested)
    if "--" in requested.name and not meta.get("base_name"):
        inferred_base_name = requested.name.split("--", 1)[0]
    else:
        inferred_base_name = family_name(meta, requested)
    base = ensure_safe_path(requested.parent / inferred_base_name)

    if cleanup and new_set:
        raise ValueError("--mode cleanup cannot be combined with --new-set")

    rows = discover_sets(base)
    explicit = valid_set_id(set_id) if set_id else None
    if requested != base and not new_set and not explicit:
        explicit = valid_set_id(meta.get("set_id") or requested.name[len(base.name) + 2 :])

    if new_set:
        if explicit:
            sid = explicit
        else:
            seed = valid_set_id(re.sub(r"[^a-z0-9_-]+", "-", host_name())[:36].strip("-_") or "set")
            sid = seed
            counter = 2
            while any(r["id"] == sid for r in rows) or (base.parent / f"{base.name}--{sid}").exists():
                sid = f"{seed}-{counter}"
                counter += 1
        existing = next((r for r in rows if r["id"] == sid), None)
        if existing:
            home = ensure_safe_path(Path(existing["home"]))
            d = descriptor(home)
            if d.get("hostname") and d["hostname"] != host_name():
                raise ValueError(
                    f"Set {sid!r} belongs to host {d['hostname']!r}; choose another --set ID with --new-set"
                )
        elif sid == "default" and not is_populated(base) and not (base.parent / f"{base.name}--{sid}").exists():
            home = base
        else:
            home = ensure_safe_path(base.parent / f"{base.name}--{sid}")
            if home.exists() and any(home.iterdir()) and not is_populated(home):
                raise ValueError(f"New set cache directory is not empty: {home}")
    elif explicit:
        sid = explicit
        existing = next((r for r in rows if r["id"] == sid), None)
        if existing:
            home = ensure_safe_path(Path(existing["home"]))
        elif requested != base and requested.name.lower() == f"{base.name}--{sid}".lower():
            home = requested
        elif sid == "default" or not rows:
            home = base if sid == "default" else ensure_safe_path(base.parent / f"{base.name}--{sid}")
        else:
            raise ValueError(f"Unknown cached set {sid!r}; pass --new-set to create a new installation set")
    else:
        existing_cfg = read_json(requested / "config.json", default={}) or {}
        sid = valid_set_id(str(meta.get("set_id") or existing_cfg.get("set_id") or "default"))
        home = requested

    stored = descriptor(home)
    if apply and stored.get("hostname") and stored["hostname"] != host_name():
        raise ValueError(
            f"Cached installation set {sid!r} belongs to computer {stored['hostname']!r}; use --new-set --set <id>"
        )
    return home, sid, base


def write_set_descriptor(
    home: Path,
    *,
    set_id: str,
    base_dir: Path,
    config: dict[str, Any],
    provisioning: bool = False,
) -> Path:
    safe_home = ensure_safe_path(home)
    safe_home.mkdir(parents=True, exist_ok=True)
    existing = descriptor(safe_home)
    if existing.get("hostname") and existing["hostname"] != host_name():
        raise ValueError(
            f"Refusing to overwrite installation set owned by {existing['hostname']!r} from {host_name()!r}"
        )
    if existing.get("repo_dir") and str(existing["repo_dir"]) != str(config["repo_dir"]):
        raise ValueError("Installation-set repo_dir identity changed; use a separate cache or --new-set")
    from contracts import canonical_repo

    if existing.get("repository") and canonical_repo(str(existing["repository"])) != canonical_repo(str(config["repository"])):
        raise ValueError("Installation-set repository identity changed; use a separate cache or --new-set")
    if existing.get("branch") and str(existing["branch"]) != str(config["branch"]):
        raise ValueError("Installation-set branch identity changed; use a separate cache or --new-set")

    gitignore = ensure_safe_path(safe_home / ".gitignore")
    cur_ignore = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if "set.json" not in cur_ignore.splitlines():
        prefix = "\n" if cur_ignore and not cur_ignore.endswith("\n") else ""
        gitignore.write_text(f"{cur_ignore}{prefix}set.json\n", encoding="utf-8")

    payload = {
        "version": 1,
        "set_id": valid_set_id(set_id),
        "base_dir": str(base_dir),
        "base_name": base_dir.name,
        "hostname": host_name(),
        "repository": config["repository"],
        "branch": config["branch"],
        "repo_dir": str(config["repo_dir"]),
        "tech_lead": config.get("tech_lead") or "",
        "bot_name": config.get("bot_name") or "",
        "provisioning": bool(provisioning),
    }
    return write_json(safe_home / "set.json", payload)
