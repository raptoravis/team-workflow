"""Portable copy of an unpublished Dev candidate.

Dev nodes never commit or push, so a candidate only exists as a staged tree inside one machine's
registered worktree. When that node is the only one that can continue the work, any stop (retry budget,
RSI diagnosis, offline node) leaves every other worker and the administrator without the code. This module
exports the exact BASE..TREE difference as a size-bounded patch that can be attached to the issue.

An export is best effort: it refuses anything that looks like a credential, an environment file or an
oversized change, and a refusal never blocks the Dev handoff.
"""

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path

MAX_PATCH_BYTES = 2 * 1024 * 1024
MAX_FILES = 400
OFF_VALUES = {"0", "off", "false", "no"}
_SECRET_PATTERNS = (
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(rb"(?im)^\+.*\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)\b"
               rb"\s*[:=]\s*['\"][^'\"\s]{8,}['\"]"),
)
_ENV_FILE = re.compile(r"(^|/)\.env(\.|$)", re.I)
_SHA = re.compile(r"[0-9a-f]{40}")


class Skipped(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=60, check=False)


def looks_secret(patch_bytes):
    """True when the added lines contain a pattern that is almost always a credential."""
    return any(p.search(patch_bytes) for p in _SECRET_PATTERNS)


def export(base, tree, cwd, dest_dir=None, *, max_bytes=MAX_PATCH_BYTES):
    """Write BASE..TREE as a binary-safe patch and return its description.

    Raises Skipped(reason) with a stable code: invalid_ref, git_error, empty, too_many_files, env_file,
    too_large or secret_like.
    """
    if not (_SHA.fullmatch(str(base or "")) and _SHA.fullmatch(str(tree or ""))):
        raise Skipped("invalid_ref")
    names = _git(["diff", "--name-only", "-z", "--no-renames", base, tree], cwd)
    if names.returncode:
        raise Skipped("git_error")
    files = [n.decode("utf-8", "replace") for n in names.stdout.split(b"\0") if n]
    if not files:
        raise Skipped("empty")
    if len(files) > MAX_FILES:
        raise Skipped("too_many_files")
    if any(_ENV_FILE.search(name) for name in files):
        raise Skipped("env_file")
    diff = _git(["diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color", base, tree], cwd)
    if diff.returncode:
        raise Skipped("git_error")
    if len(diff.stdout) > max_bytes:
        raise Skipped("too_large")
    if looks_secret(diff.stdout):
        raise Skipped("secret_like")
    folder = Path(dest_dir) if dest_dir else Path(tempfile.mkdtemp(prefix="candidate-patch-"))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"candidate-{tree[:12]}.patch"
    path.write_bytes(diff.stdout)
    digest = hashlib.sha256(diff.stdout).hexdigest()
    return dict(path=str(path), sha256=digest, size=len(diff.stdout), files=len(files), base=base, tree=tree)


def describe(info):
    """Short, stable comment footer telling the next worker how to restore the candidate."""
    return "\n".join((
        "",
        f"候选补丁已作为附件上传：`{Path(info['path']).name}`（{info['files']} 个文件，{info['size']} 字节）。",
        f"- BASE `{info['base']}`，TREE `{info['tree']}`，sha256 `{info['sha256']}`",
        "- 恢复：在干净的 BASE 检出上 `git apply --index --binary 补丁文件`，核对 `git write-tree` 等于上述 TREE 后再继续。",
    ))


def best_effort(base, tree, cwd, *, env=None, dest_dir=None):
    """Return (info, None) on success or (None, reason). Never raises."""
    import os
    flag = (env if env is not None else os.environ).get("MTW_CANDIDATE_PATCH", "1")
    if str(flag).strip().lower() in OFF_VALUES:
        return None, "disabled"
    try:
        return export(base, tree, cwd, dest_dir), None
    except Skipped as skip:
        return None, skip.reason
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return None, type(error).__name__


def manifest(info):
    return json.dumps({k: info[k] for k in ("sha256", "size", "files", "base", "tree")}, sort_keys=True)
