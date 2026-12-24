"""Inspect, validate, and guide target-repo `.mtw/verify/` verification skills."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from native_contract import valid_sha

VERIFY_DIR_REL = ".mtw/verify"
VERIFY_SKILL_REL = ".mtw/verify/SKILL.md"
VERIFY_MANIFEST_REL = ".mtw/verify/manifest.json"
VERIFY_SCRIPTS_REL = ".mtw/verify/scripts"
VERIFY_FEATURES_REL = ".mtw/verify/features"
VERIFY_MANIFEST_FORMAT = "mtw-verify-skill-v1"
FEATURE_CATALOG_INDEX_REL = ".mtw/features/index.json"
VERIFY_SKILL_MAINTAIN_MARKER = "MTW_VERIFY_SKILL_MAINTAIN"
DEFAULT_DRIFT_MIN_COMMITS = 10

REQUIRED_SECTIONS = ("launch", "doctor", "drive", "evidence", "cleanup")
OPTIONAL_SECTIONS = ("helpers", "features")

_HIGH_SIGNAL_PATH_RE = re.compile(
    r"(?:^|/)(?:"
    r"package\.json|package-lock\.json|pnpm-lock\.yaml|pyproject\.toml|uv\.lock|Makefile|"
    r"Dockerfile(?:\.[^/]+)?|(?:docker-)?compose(?:\.[^/]+)?\.ya?ml|"
    r"next\.config\.[^/]+|vite\.config\.[^/]+|playwright(?:\.[^/]+)*\.config\.[^/]+|"
    r"alembic\.ini|main\.py|app\.py|server\.[^/]+|cli\.py|__main__\.py|"
    r"layout\.tsx|router\.[^/]+|routes\.[^/]+|seed[^/]*\.(?:py|ts|js|mjs|sql)"
    r")$|"
    r"(?:^|/)(?:\.github/workflows|migrations|alembic/versions|prisma)/",
    re.I,
)

_SKILL_NAME_RE = re.compile(r"^verify-[a-z0-9][a-z0-9-]{0,61}$")
_HEADING_RE = re.compile(r"^\s{0,3}#{2,3}\s+(.+?)\s*$", re.MULTILINE)
_SECTION_PATTERNS = {
    "launch": re.compile(r"\blaunch\b|启动|运行环境", re.I),
    "doctor": re.compile(r"\bdoctor\b|自检|健康检查|诊断", re.I),
    "drive": re.compile(r"\bdrive\b|驱动|操作配方|交互", re.I),
    "evidence": re.compile(r"\bevidence\b|证据|取证|证明", re.I),
    "cleanup": re.compile(r"\bcleanup\b|清理|回收|销毁", re.I),
    "helpers": re.compile(r"\bhelpers?\b|辅助脚本|脚本", re.I),
    "features": re.compile(r"\bfeatures?\b|\bjourneys?\b|功能地图|核心旅程|验证路径", re.I),
}
_PLACEHOLDER_PATTERNS = (
    (re.compile(r"<(?:TODO|PLACEHOLDER|REPLACE_ME|APP|COMMAND|URL)>", re.I), "placeholder_token"),
    (re.compile(r"\b(?:TODO|FIXME|TBD|REPLACE_ME)\s*[:：]", re.I), "todo_marker"),
)
_SECRET_PATTERNS = (
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "github_token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "github_pat"),
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "api_key"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "aws_access_key"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "private_key"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._-]{24,}\b"), "bearer_token"),
)


def _git(repo: Path, *args: str, timeout: int = 20) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _safe_rel_path(raw: Any, *, must_prefix: str | None = None) -> str | None:
    if not isinstance(raw, str):
        return None
    norm = raw.strip().replace("\\", "/")
    if not norm or norm.startswith("/") or "\0" in norm:
        return None
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    cleaned = "/".join(parts)
    if must_prefix and not (cleaned == must_prefix.rstrip("/") or cleaned.startswith(must_prefix.rstrip("/") + "/")):
        return None
    return cleaned


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _resolve_within(root: Path, rel: str) -> Path | None:
    root_resolved = root.resolve()
    cur = root_resolved
    for part in rel.split("/"):
        cur = cur / part
        if _is_link_or_junction(cur):
            return None
    try:
        resolved = cur.resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    return resolved


def parse_frontmatter(text: str) -> tuple[dict[str, str], str, list[str]]:
    """Parse minimal YAML frontmatter (`---` ... `---`) from SKILL.md."""
    errors: list[str] = []
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text, ["missing_frontmatter"]
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return {}, text, ["unterminated_frontmatter"]
    meta: dict[str, str] = {}
    for raw in lines[1:end_idx]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            errors.append(f"invalid_frontmatter_line:{stripped[:40]}")
            continue
        key, val = stripped.split(":", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        meta[key] = val
    body = "\n".join(lines[end_idx + 1 :])
    return meta, body, errors


def detect_sections(body: str) -> dict[str, bool]:
    found = {key: False for key in (*REQUIRED_SECTIONS, *OPTIONAL_SECTIONS)}
    for match in _HEADING_RE.finditer(body):
        heading = match.group(1).strip()
        for key, pattern in _SECTION_PATTERNS.items():
            if pattern.search(heading):
                found[key] = True
    return found


def _scan_text_hygiene(rel_path: str, text: str, *, check_placeholders: bool) -> list[str]:
    issues: list[str] = []
    for pattern, code in _SECRET_PATTERNS:
        if pattern.search(text):
            issues.append(f"possible_secret:{code}:{rel_path}")
    if check_placeholders:
        for pattern, code in _PLACEHOLDER_PATTERNS:
            if pattern.search(text):
                issues.append(f"{code}:{rel_path}")
    return issues


def _git_show_text(repo: Path, rev: str, rel: str) -> str | None:
    rc, out, _ = _git(repo, "show", f"{rev}:{rel}")
    return out if rc == 0 else None


def _git_ls_tree(repo: Path, rev: str, prefix: str) -> list[str]:
    rc, out, _ = _git(repo, "ls-tree", "-r", "--name-only", rev, "--", prefix)
    if rc != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _collect_fs_files(repo: Path, rel_dir: str) -> tuple[list[str], list[str]]:
    base = _resolve_within(repo, rel_dir)
    if base is None:
        return [], [f"unsafe_path:{rel_dir}"]
    if not base.exists():
        return [], []
    if not base.is_dir():
        return [], [f"not_a_directory:{rel_dir}"]
    files: list[str] = []
    errors: list[str] = []
    repo_resolved = repo.resolve()
    base_resolved = base.resolve()
    stack = [base]
    while stack:
        current = stack.pop()
        for entry in sorted(current.iterdir(), key=lambda p: p.name):
            if _is_link_or_junction(entry):
                try:
                    rel_err = entry.relative_to(repo_resolved).as_posix()
                except ValueError:
                    rel_err = entry.name
                errors.append(f"symlink_not_allowed:{rel_err}")
                continue
            try:
                resolved = entry.resolve()
                resolved.relative_to(base_resolved)
                rel = resolved.relative_to(repo_resolved).as_posix()
            except (OSError, ValueError):
                errors.append(f"escaped_path:{entry.name}")
                continue
            if resolved.is_dir():
                if entry.name == "__pycache__":
                    continue
                stack.append(resolved)
            elif resolved.is_file():
                files.append(rel)
    return sorted(files), errors


def _validate_manifest(
    manifest_text: str,
    *,
    skill_name: str | None,
    existing_files: set[str],
) -> tuple[dict[str, Any] | None, list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        data = json.loads(manifest_text)
    except ValueError:
        return None, ["invalid_manifest_json"], warnings
    if not isinstance(data, dict):
        return None, ["manifest_must_be_object"], warnings
    if data.get("format") != VERIFY_MANIFEST_FORMAT:
        errors.append(f"invalid_manifest_format:{data.get('format')!r}")
    m_name = data.get("name")
    if m_name is not None:
        if not isinstance(m_name, str) or not _SKILL_NAME_RE.fullmatch(m_name):
            errors.append(f"invalid_manifest_name:{m_name!r}")
        elif skill_name and m_name != skill_name:
            errors.append(f"manifest_name_mismatch:{m_name}!={skill_name}")
    last_sha = data.get("last_verified_sha")
    if last_sha is not None and (not isinstance(last_sha, str) or not valid_sha(last_sha)):
        errors.append("invalid_manifest_last_verified_sha")
    surface = data.get("surface")
    if surface is not None:
        valid_surface = (
            (isinstance(surface, str) and bool(surface.strip()))
            or (isinstance(surface, list) and bool(surface) and all(isinstance(s, str) and s.strip() for s in surface))
        )
        if not valid_surface:
            errors.append("invalid_manifest_surface")
    cat_ref = data.get("feature_catalog_ref")
    if cat_ref is not None and _safe_rel_path(cat_ref) is None:
        errors.append("invalid_manifest_feature_catalog_ref")
    helpers = data.get("helpers")
    if helpers is not None:
        if not isinstance(helpers, list):
            errors.append("invalid_manifest_helpers")
        else:
            for item in helpers:
                safe = _safe_rel_path(item, must_prefix=VERIFY_DIR_REL)
                if safe is None:
                    errors.append(f"unsafe_manifest_helper:{item!r}")
                elif safe not in existing_files:
                    errors.append(f"missing_manifest_helper:{safe}")
    return data, errors, warnings


def _git_drift_since(repo: Path, last_sha: str, target_rev: str = "HEAD") -> dict[str, Any] | None:
    if not (repo / ".git").exists() or not valid_sha(last_sha):
        return None
    rc_anc, _, _ = _git(repo, "merge-base", "--is-ancestor", last_sha, target_rev)
    if rc_anc != 0:
        return {"ancestor": False, "commits": None, "changed_paths": []}
    rc_cnt, cnt_out, _ = _git(repo, "rev-list", "--count", f"{last_sha}..{target_rev}")
    commits = int(cnt_out.strip()) if rc_cnt == 0 and cnt_out.strip().isdigit() else None
    rc_diff, diff_out, _ = _git(
        repo,
        "diff",
        "--name-only",
        f"{last_sha}..{target_rev}",
        "--",
        ".",
        ":(exclude).mtw/features/**",
        ":(exclude).mtw/tests/**",
        ":(exclude).mtw/verify/**",
    )
    changed = [line.strip() for line in diff_out.splitlines() if line.strip()] if rc_diff == 0 else []
    high_signal = [p for p in changed if _HIGH_SIGNAL_PATH_RE.search(p)]
    return {
        "ancestor": True,
        "commits": commits,
        "changed_count": len(changed),
        "changed_paths": changed[:30],
        "high_signal_paths": high_signal[:30],
    }


def inspect_repo(repo_dir: str | Path, *, rev: str | None = None, strict: bool = False) -> dict[str, Any]:
    """Inspect and validate `<repo>/.mtw/verify/` from working tree or a git revision."""
    repo = Path(repo_dir).expanduser().resolve()
    if not repo.is_dir():
        return {
            "repo_dir": str(repo),
            "rev": rev,
            "present": False,
            "valid": False,
            "dir": VERIFY_DIR_REL,
            "skill_path": VERIFY_SKILL_REL,
            "errors": ["repo_dir_not_found"],
            "warnings": [],
        }

    errors: list[str] = []
    warnings: list[str] = []
    files: list[str] = []

    if rev:
        files = _git_ls_tree(repo, rev, VERIFY_DIR_REL)
        skill_text = _git_show_text(repo, rev, VERIFY_SKILL_REL)
        manifest_text = _git_show_text(repo, rev, VERIFY_MANIFEST_REL)
        feature_catalog_present = _git_show_text(repo, rev, FEATURE_CATALOG_INDEX_REL) is not None
    else:
        files, fs_errors = _collect_fs_files(repo, VERIFY_DIR_REL)
        errors.extend(fs_errors)
        skill_file = _resolve_within(repo, VERIFY_SKILL_REL)
        skill_text = skill_file.read_text(encoding="utf-8") if skill_file and skill_file.is_file() else None
        manifest_file = _resolve_within(repo, VERIFY_MANIFEST_REL)
        manifest_text = manifest_file.read_text(encoding="utf-8") if manifest_file and manifest_file.is_file() else None
        cat_file = _resolve_within(repo, FEATURE_CATALOG_INDEX_REL)
        feature_catalog_present = bool(cat_file and cat_file.is_file())

    if skill_text is None:
        return {
            "repo_dir": str(repo),
            "rev": rev,
            "present": False,
            "valid": False,
            "dir": VERIFY_DIR_REL,
            "skill_path": VERIFY_SKILL_REL,
            "feature_catalog_present": feature_catalog_present,
            "files": files,
            "errors": [*errors, "missing_verify_skill"],
            "warnings": warnings,
        }

    meta, body, fm_errors = parse_frontmatter(skill_text)
    errors.extend(fm_errors)
    name = (meta.get("name") or "").strip()
    description = (meta.get("description") or "").strip()
    if not name:
        errors.append("missing_frontmatter_name")
    elif not _SKILL_NAME_RE.fullmatch(name):
        errors.append(f"invalid_skill_name:{name}")
    if not description:
        errors.append("missing_frontmatter_description")

    sections = detect_sections(body)
    missing_sections = [sec for sec in REQUIRED_SECTIONS if not sections.get(sec)]
    for sec in missing_sections:
        errors.append(f"missing_section:{sec}")

    errors.extend(_scan_text_hygiene(VERIFY_SKILL_REL, skill_text, check_placeholders=True))

    existing_set = set(files)
    helpers = [f for f in files if f.startswith(VERIFY_SCRIPTS_REL + "/")]
    features = [f for f in files if f.startswith(VERIFY_FEATURES_REL + "/")]
    undocumented_helpers: list[str] = []
    for helper in helpers:
        basename = Path(helper).name
        if helper not in body and f"scripts/{basename}" not in body:
            undocumented_helpers.append(helper)
    if undocumented_helpers:
        msg = [f"undocumented_helper:{h}" for h in undocumented_helpers]
        if strict:
            errors.extend(msg)
        else:
            warnings.extend(msg)

    # Scan helper scripts and feature files for accidental credentials.
    for rel in files:
        if rel == VERIFY_SKILL_REL:
            continue
        if rev:
            content = _git_show_text(repo, rev, rel)
        else:
            target = _resolve_within(repo, rel)
            if not target or not target.is_file():
                continue
            try:
                content = target.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
        if content:
            errors.extend(_scan_text_hygiene(rel, content, check_placeholders=False))

    manifest_data: dict[str, Any] | None = None
    if manifest_text is not None:
        manifest_data, m_errors, m_warnings = _validate_manifest(
            manifest_text,
            skill_name=name or None,
            existing_files=existing_set,
        )
        errors.extend(m_errors)
        warnings.extend(m_warnings)
    else:
        warnings.append("missing_manifest_json")

    drift = None
    if manifest_data and isinstance(manifest_data.get("last_verified_sha"), str):
        drift = _git_drift_since(repo, manifest_data["last_verified_sha"], rev or "HEAD")

    return {
        "repo_dir": str(repo),
        "rev": rev,
        "present": True,
        "valid": not errors,
        "dir": VERIFY_DIR_REL,
        "skill_path": VERIFY_SKILL_REL,
        "manifest_path": VERIFY_MANIFEST_REL if manifest_text is not None else None,
        "name": name or None,
        "description": description or None,
        "sections": sections,
        "missing_sections": missing_sections,
        "helpers": helpers,
        "features": features,
        "feature_catalog_present": feature_catalog_present,
        "manifest": manifest_data,
        "drift": drift,
        "files": files,
        "errors": errors,
        "warnings": warnings,
    }


def discover_for_verify(worktree: str | Path, *, rev: str | None = None) -> dict[str, Any] | None:
    """Fast, read-only discovery for Verify preflight/stage2-plan. Returns None when absent."""
    try:
        repo = Path(worktree).expanduser().resolve()
    except OSError:
        return None
    if not repo.is_dir():
        return None
    effective_rev = rev if (rev and (repo / ".git").exists()) else None
    if effective_rev is None and not (repo / VERIFY_SKILL_REL).is_file():
        return None
    info = inspect_repo(repo, rev=effective_rev, strict=False)
    if not info.get("present"):
        return None
    manifest = info.get("manifest") if isinstance(info.get("manifest"), dict) else {}
    return {
        "dir": VERIFY_DIR_REL,
        "path": VERIFY_SKILL_REL,
        "name": info.get("name"),
        "description": info.get("description"),
        "valid": bool(info.get("valid")),
        "missing_sections": list(info.get("missing_sections") or []),
        "helpers": list(info.get("helpers") or []),
        **({"last_verified_sha": manifest["last_verified_sha"]} if manifest.get("last_verified_sha") else {}),
    }


def is_verify_skill_maintain_issue(issue: dict[str, Any] | None) -> bool:
    """Return True when an issue explicitly carries the `.mtw/verify/` maintenance marker."""
    if not isinstance(issue, dict):
        return False
    desc = issue.get("description")
    if isinstance(desc, str):
        for line in desc.splitlines():
            token = line.strip()
            if token == VERIFY_SKILL_MAINTAIN_MARKER or token.startswith(VERIFY_SKILL_MAINTAIN_MARKER + " "):
                return True
    meta = issue.get("metadata")
    if isinstance(meta, dict) and str(meta.get("mtw_verify_skill_maintain") or "").strip().lower() in ("1", "true", "yes"):
        return True
    return False


def validate_verify_skill_paths(paths: list[str] | tuple[str, ...]) -> list[str]:
    """Enforce that verify-skill maintenance PRs only touch safe files under `.mtw/verify/`."""
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("Verify skill maintenance paths cannot be empty")
    cleaned: list[str] = []
    disallowed: list[str] = []
    for raw in paths:
        safe = _safe_rel_path(raw, must_prefix=VERIFY_DIR_REL)
        if safe is None or safe == VERIFY_DIR_REL:
            disallowed.append(str(raw))
            continue
        parts = safe.split("/")
        if any(p == "__pycache__" or p.lower().startswith(".env") for p in parts):
            disallowed.append(str(raw))
            continue
        cleaned.append(safe)
    if disallowed:
        raise ValueError(f"Disallowed verify-skill maintenance path(s): {disallowed!r}")
    return cleaned


def probe_verify_skill_drift(
    repo_dir: str | Path,
    *,
    rev: str | None = None,
    min_commits: int = DEFAULT_DRIFT_MIN_COMMITS,
    allow_bootstrap: bool = True,
) -> dict[str, Any]:
    """Zero-token deterministic probe deciding whether `.mtw/verify/` needs initial bootstrap or maintenance."""
    info = inspect_repo(repo_dir, rev=rev, strict=False)
    if not info.get("present"):
        if allow_bootstrap and "repo_dir_not_found" not in (info.get("errors") or []):
            return {
                "present": False,
                "status": "missing",
                "action": "create",
                "needs_maintain": True,
                "priority": "P1",
                "reasons": ["missing_verify_skill"],
                "last_verified_sha": None,
                "commits": 0,
                "changed_count": 0,
                "changed_paths": [],
                "high_signal_paths": [],
                "feature_catalog_present": bool(info.get("feature_catalog_present")),
            }
        return {
            "present": False,
            "status": "absent",
            "action": None,
            "needs_maintain": False,
            "priority": None,
            "reasons": [],
            "last_verified_sha": None,
            "commits": 0,
            "changed_count": 0,
            "changed_paths": [],
            "high_signal_paths": [],
            "feature_catalog_present": bool(info.get("feature_catalog_present")),
        }

    manifest = info.get("manifest") if isinstance(info.get("manifest"), dict) else {}
    last_sha = manifest.get("last_verified_sha") if isinstance(manifest.get("last_verified_sha"), str) else None
    drift = info.get("drift") if isinstance(info.get("drift"), dict) else None
    changed_paths = list(drift.get("changed_paths") or []) if drift else []
    if drift and "high_signal_paths" in drift:
        high_signal = list(drift.get("high_signal_paths") or [])
    else:
        high_signal = [p for p in changed_paths if _HIGH_SIGNAL_PATH_RE.search(p)]
    commits = int(drift.get("commits") or 0) if (drift and drift.get("commits") is not None) else 0
    changed_count = int(drift.get("changed_count") or 0) if drift else 0

    if not info.get("valid"):
        return {
            "present": True,
            "name": info.get("name"),
            "status": "invalid",
            "action": "maintain",
            "needs_maintain": True,
            "priority": "P1",
            "reasons": ["invalid_verify_skill", *(info.get("errors") or [])[:5]],
            "last_verified_sha": last_sha,
            "commits": commits,
            "changed_count": changed_count,
            "changed_paths": changed_paths,
            "high_signal_paths": high_signal,
        }

    if not last_sha:
        return {
            "present": True,
            "name": info.get("name"),
            "status": "untracked_baseline",
            "action": "maintain",
            "needs_maintain": True,
            "priority": "P1",
            "reasons": ["missing_last_verified_sha"],
            "last_verified_sha": None,
            "commits": 0,
            "changed_count": 0,
            "changed_paths": [],
            "high_signal_paths": [],
        }

    if drift is not None and drift.get("ancestor") is False:
        return {
            "present": True,
            "name": info.get("name"),
            "status": "diverged",
            "action": "maintain",
            "needs_maintain": True,
            "priority": "P1",
            "reasons": ["baseline_not_ancestor"],
            "last_verified_sha": last_sha,
            "commits": 0,
            "changed_count": 0,
            "changed_paths": [],
            "high_signal_paths": [],
        }

    if changed_count == 0:
        return {
            "present": True,
            "name": info.get("name"),
            "status": "fresh",
            "action": None,
            "needs_maintain": False,
            "priority": None,
            "reasons": [],
            "last_verified_sha": last_sha,
            "commits": commits,
            "changed_count": 0,
            "changed_paths": [],
            "high_signal_paths": [],
        }

    reasons: list[str] = []
    if high_signal:
        reasons.append("high_signal_changes")
    if commits >= max(1, int(min_commits)):
        reasons.append("commit_threshold_reached")

    if reasons:
        return {
            "present": True,
            "name": info.get("name"),
            "status": "stale",
            "action": "maintain",
            "needs_maintain": True,
            "priority": "P1" if high_signal else "P2",
            "reasons": reasons,
            "last_verified_sha": last_sha,
            "commits": commits,
            "changed_count": changed_count,
            "changed_paths": changed_paths,
            "high_signal_paths": high_signal,
        }

    return {
        "present": True,
        "name": info.get("name"),
        "status": "minor_drift",
        "action": None,
        "needs_maintain": False,
        "priority": None,
        "reasons": [],
        "last_verified_sha": last_sha,
        "commits": commits,
        "changed_count": changed_count,
        "changed_paths": changed_paths,
        "high_signal_paths": [],
    }


def verify_skill_needs_bootstrap(state: dict[str, Any], *, allow_local_ref: bool = True) -> tuple[bool, dict[str, Any]]:
    """Inspect target repository/branch to decide if `.mtw/verify/SKILL.md` needs initial bootstrap."""
    repo_raw = state.get("repo_dir")
    if not repo_raw:
        return False, {"status": "unverified", "path": VERIFY_SKILL_REL, "present": False}
    repo = Path(repo_raw).expanduser()
    if not repo.is_dir():
        return False, {"status": "unverified", "path": VERIFY_SKILL_REL, "present": False}
    branch = str(state.get("branch") or "").strip()
    rev: str | None = None
    if (repo / ".git").exists():
        candidates = [f"origin/{branch}"] if branch else []
        if allow_local_ref:
            if branch:
                candidates.append(branch)
            candidates.append("HEAD")
        for cand in candidates:
            rc, out, _ = _git(repo, "rev-parse", "--verify", "--quiet", cand)
            if rc == 0 and valid_sha(out.strip()):
                rev = out.strip()
                break
        if rev is None:
            return False, {"status": "unverified", "path": VERIFY_SKILL_REL, "present": False}
    info = inspect_repo(repo, rev=rev, strict=False)
    if not info.get("present"):
        return True, {"status": "missing", "path": VERIFY_SKILL_REL, "present": False, "rev": rev}
    if not info.get("valid"):
        return True, {
            "status": "invalid",
            "path": VERIFY_SKILL_REL,
            "present": True,
            "rev": rev,
            "errors": list(info.get("errors") or []),
        }
    return False, {
        "status": "valid",
        "path": VERIFY_SKILL_REL,
        "present": True,
        "name": info.get("name"),
        "rev": rev,
    }


def _create_guide_text(status: dict[str, Any] | None) -> str:
    lines = [
        "# 创建目标仓库 `.mtw/verify/` 验证技能指南（Create）",
        "",
        "目标：在目标仓库的 `.mtw/verify/` 目录沉淀一份给冷启动 Agent（Verify / Dev / QA）直接执行的真实应用验证手册，随代码版本演进并受 PR 评审保护。",
        "",
    ]
    if status is not None:
        lines.append("## 当前仓库现状")
        lines.append(f"- 仓库目录：`{status['repo_dir']}`")
        lines.append(f"- 现有 `.mtw/verify/SKILL.md`：{'已存在（建议改用 `--mode maintain` 维护更新）' if status.get('present') else '不存在（可执行初始化创建）'}")
        lines.append(f"- 现有 `.mtw/features/index.json`：{'已存在（优先直接引用，避免维护双份功能清单）' if status.get('feature_catalog_present') else '不存在（可在 `.mtw/verify/features/` 补充核心 P0 旅程）'}")
        lines.append("")
    lines.extend([
        "## 1. 先访谈仓库，再只问源码看不出的边界",
        "- **Surface**：用户实际触达的入口（Web UI / CLI / API / Desktop 等），明确主入口与次入口。",
        "- **Run**：本地启动方式（优先仓库已有 dev/start 脚本、Makefile、README）、端口、环境变量、迁移与 seed 数据。",
        "- **Drive**：优先复用现有测试/驱动夹具（Playwright/CDP、PTY、HTTP），避免脆弱坐标点击。",
        "- **Observe**：可抓取证据（截图、终端输出、响应体、日志、退出码、文件/DB 副作用）。",
        "- **Isolate**：能否多实例并行隔离（独立端口/数据目录/profile）；若不能，在 skill 中明确防冲突规则。",
        "- 仅就源码不可观测的前提询问用户（测试账号策略、外部服务 mock 边界、本机并发约束）。",
        "",
        "## 2. 生成 `.mtw/verify/` 目录内容（严禁硬编码凭据与占位符）",
        "1. `.mtw/verify/SKILL.md`：必须包含 YAML frontmatter（`name: verify-<app>` 与 `description`）以及以下 5 个必选章节 + 可选章节：",
        "   - `## Launch`：从空数据目录达到可用状态的精确命令（含迁移/seed）、可观测的 ready 判定（不只是端口监听）与停止方式。",
        "   - `## Doctor`：一条只读健康检查，回答“当前实例是否值得驱动”（进程、版本/构建、端口归属、前置/鉴权有效）。",
        "   - `## Drive`：真实用户路径驱动配方（稳定 ARIA/data 属性、路由、CLI 命令），禁止用内部 setter 绕过。",
        "   - `## Evidence`：证据落盘在**仓库外**指定路径，记录动作、结果与副作用；明确 dry-run/mock 边界。",
        "   - `## Cleanup`：只回收本次拉起的进程与临时状态（禁按进程名误杀），**清理后证据必须完整保留**。",
        "   - `## Helpers`（如有脚本）：脚本放 `.mtw/verify/scripts/`，并在正文给出明确调用方式。",
        "   - 功能旅程：目标仓库已有 `.mtw/features/` 时直接引用它，不另建重复功能清单；若缺失，可在 `.mtw/verify/features/` 放 3–5 条最高优先级用户旅程。",
        "2. `.mtw/verify/manifest.json`（推荐）：记录格式、名称、覆盖面与已验证基线提交：",
        '   ```json',
        '   {',
        f'     "format": "{VERIFY_MANIFEST_FORMAT}",',
        '     "name": "verify-<app>",',
        '     "surface": ["web"],',
        f'     "feature_catalog_ref": "{FEATURE_CATALOG_INDEX_REL}",',
        '     "last_verified_sha": "<40位完整HEAD提交SHA>",',
        '     "helpers": []',
        '   }',
        '   ```',
        "",
        "## 3. 交付前必须端到端实测一遍 + 结构校验",
        "- 按刚生成的 `.mtw/verify/SKILL.md` 完整跑通一次：`Launch → Doctor → Drive（至少 1 条核心旅程）→ Evidence（仓库外）→ Cleanup`。",
        "- Cleanup 完成后核实证据文件依然存在；任何失败迭代也要执行 Cleanup，不留孤儿进程与占用端口。",
        "- 运行校验器确认格式与凭据卫生通过：",
        '  `python "<技能目录>/scripts/verify_skill.py" validate --repo-dir "<目标仓库>" --strict`',
        "- 仅提交 `.mtw/verify/**` 改动，走常规 PR 与审查合入目标分支（禁止直推受保护分支）。",
    ])
    return "\n".join(lines) + "\n"


def _maintain_guide_text(status: dict[str, Any] | None) -> str:
    lines = [
        "# 维护更新目标仓库 `.mtw/verify/` 验证技能指南（Maintain）",
        "",
        "目标：对照当前源码与真实运行态审计 `.mtw/verify/` 的漂移，产出单一可证的维护 PR，绝不掩盖产品回归。",
        "",
    ]
    if status is not None:
        lines.append("## 当前仓库现状")
        lines.append(f"- 仓库目录：`{status['repo_dir']}`")
        if not status.get("present"):
            lines.append("- 状态：未找到 `.mtw/verify/SKILL.md` —— 请先停止维护，改用 `--mode create` 初始化。")
        else:
            lines.append(f"- 名称：`{status.get('name') or '未命名'}` ｜ 结构校验：{'通过' if status.get('valid') else '存在错误 ' + ', '.join(status.get('errors') or [])}")
            manifest = status.get("manifest") or {}
            if manifest.get("last_verified_sha"):
                lines.append(f"- 上次验证基线：`{manifest['last_verified_sha']}`")
            drift = status.get("drift")
            if isinstance(drift, dict):
                if drift.get("ancestor") is False:
                    lines.append("- 增量状态：`last_verified_sha` 不是当前 HEAD 祖先，建议全量复核。")
                else:
                    lines.append(f"- 基线后非元数据变更：`{drift.get('commits')}` 个提交、`{drift.get('changed_count')}` 个文件")
                    if drift.get("changed_paths"):
                        sample = ", ".join(drift["changed_paths"][:10])
                        lines.append(f"- 变更示例：`{sample}`")
        lines.append("")
    lines.extend([
        "## 编辑边界与三态结论",
        "- **严格编辑范围**：仅允许修改目标仓库 `.mtw/verify/**`；**严禁在维护过程中修改任何业务源码**。",
        "- **三态结论（必须明确报告其一）**：",
        "  - `clean`：源码核对与 Live Pass 均无漂移，不建分支、不提 PR。",
        "  - `changed`：仅提 **1 个**包含经实测证实修正的维护 PR，并更新 `manifest.json` 的 `last_verified_sha`。",
        "  - `blocked`：未能完成覆盖或无法安全修复，明确说明阻塞点与复验前提，不提 PR。",
        "",
        "## 执行步骤",
        "1. **定位与卫生检查**：先跑 `verify_skill.py inspect --repo-dir <目标仓库>`，确认索引、helpers 与 `.mtw/features/` 对齐，排查死链接或冗余条目。",
        "2. **源码增量核查**：按 `last_verified_sha..HEAD` 变更（及 `.mtw/features/` 更新）对照 `Launch / Doctor / Drive / Cleanup` 与核心旅程，标记疑似漂移及新增用户入口（须附具体源码路径）。",
        "3. **必做 Live Pass（即使源码看似无变化也要实测）**：",
        "   - 遵循 `.mtw/verify/SKILL.md` 自身 Launch 模型，坚持三条不变量：",
        "     1. 首次驱动前及每次异常后必须跑 `Doctor`；若进程健康但状态卡死，重置或重启实例。",
        "     2. 每次 `Cleanup` 后确认仓库外已采集证据仍完整存在。",
        "     3. 失败迭代的残留进程与临时状态必须清理干净。",
        "   - 若 `Doctor` 失败由 skill 自身过时引起，在 `.mtw/verify/**` 内修复后重跑一次再下结论。",
        "4. **分流处置（禁止把产品 Bug 洗成文档漂移）**：",
        "   - 文档/选择器/启动命令/helper 过时 → 属 **skill 漂移**，在 `.mtw/verify/**` 内修复并重新 Live Pass 实测通过。",
        "   - 应用真实行为损坏 → 属 **产品回归**，**严禁改松或删除验证步骤掩盖**；记录复现与证据，交由 Issuebot 或人工建 Bug 单，不混入本次维护 PR。",
        "5. **最终校验与交付**：",
        '   - 运行 `python "<技能目录>/scripts/verify_skill.py" validate --repo-dir "<目标仓库>" --strict`。',
        "   - 更新 `.mtw/verify/manifest.json` 的 `last_verified_sha` 为当前已实测 HEAD SHA。",
        "   - `changed` 时复读全部 diff 后提交单一维护 PR，经 Review 核查未弱化验证路径后合入。",
    ])
    return "\n".join(lines) + "\n"


def render_guide(mode: str, *, repo_dir: str | Path | None = None) -> tuple[str, dict[str, Any] | None]:
    status = inspect_repo(repo_dir) if repo_dir else None
    if mode == "create":
        return _create_guide_text(status), status
    if mode == "maintain":
        return _maintain_guide_text(status), status
    raise ValueError(f"Unsupported guide mode: {mode!r}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect, validate, and guide target-repo `.mtw/verify/` verification skills.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="Inspect `<repo>/.mtw/verify/` and report JSON status.")
    p_inspect.add_argument("--repo-dir", required=True, help="Target repository directory.")
    p_inspect.add_argument("--rev", help="Optional git revision to inspect instead of the working tree.")
    p_inspect.add_argument("--strict", action="store_true", help="Treat warnings such as undocumented helpers as errors.")

    p_validate = sub.add_parser("validate", help="Validate `<repo>/.mtw/verify/` structure and credential hygiene.")
    p_validate.add_argument("--repo-dir", required=True, help="Target repository directory.")
    p_validate.add_argument("--rev", help="Optional git revision to validate instead of the working tree.")
    p_validate.add_argument("--strict", action="store_true", help="Fail on warnings such as undocumented helpers.")

    p_guide = sub.add_parser("guide", help="Print the create or maintain workflow guide for `.mtw/verify/`.")
    p_guide.add_argument("--mode", required=True, choices=("create", "maintain"), help="Workflow guide mode.")
    p_guide.add_argument("--repo-dir", help="Optional target repository directory to include live status.")
    p_guide.add_argument("--json", action="store_true", help="Emit JSON containing both `guide` text and `status`.")

    p_probe = sub.add_parser("probe", help="Zero-token bootstrap/drift probe for `.mtw/verify/` skill.")
    p_probe.add_argument("--repo-dir", required=True, help="Target repository directory.")
    p_probe.add_argument("--rev", help="Optional git revision to probe instead of HEAD.")
    p_probe.add_argument("--min-commits", type=int, default=DEFAULT_DRIFT_MIN_COMMITS,
                         help="Commit count threshold for non-high-signal drift (default: 10).")
    p_probe.add_argument("--no-bootstrap", action="store_true",
                         help="Do not trigger creation when `.mtw/verify/SKILL.md` is missing.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "inspect":
        report = inspect_repo(args.repo_dir, rev=args.rev, strict=args.strict)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "validate":
        report = inspect_repo(args.repo_dir, rev=args.rev, strict=args.strict)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("present") and report.get("valid") else 1
    if args.command == "probe":
        report = probe_verify_skill_drift(
            args.repo_dir,
            rev=args.rev,
            min_commits=args.min_commits,
            allow_bootstrap=not args.no_bootstrap,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    guide_text, status = render_guide(args.mode, repo_dir=args.repo_dir)
    if args.json:
        print(json.dumps({"mode": args.mode, "status": status, "guide": guide_text}, ensure_ascii=False, indent=2))
    else:
        sys.stdout.write(guide_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
