"""Playwright Test Agents (Planner / Generator / Healer) path validation, loop mapping, and setup helpers."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

MIN_PLAYWRIGHT_VERSION = (1, 56, 0)
DEFAULT_TEST_DIR = "tests/e2e"
TEST_MANIFEST_PATH = ".mtw/tests/manifest.json"
SUPPORTED_LOOPS = {
    "claude": "claude",
    "codex": "codex",
    "vscode": "vscode",
    "opencode": "opencode",
}
CONFIG_FILENAME_RE = re.compile(
    r"^playwright(?:\.[A-Za-z0-9_-]+)*\.config(?:\.[A-Za-z0-9_-]+)*\.(?:ts|js|mjs|cjs|mts)$"
)
COLOCATED_TEST_FILE_RE = re.compile(
    r"^(?:"
    r".+\.(?:test|spec)\.(?:ts|tsx|js|jsx|mjs|cjs|mts|cts)"
    r"|test_[A-Za-z0-9_-]+\.py"
    r"|[A-Za-z0-9_-]+_test\.(?:py|go|rs)"
    r"|conftest\.py"
    r")$"
)
TEST_DIR_SEGMENTS = frozenset({"tests", "test", "__tests__"})
SEED_FILENAMES = frozenset({
    "seed.spec.ts",
    "seed.spec.js",
    "seed.spec.mts",
    "seed.spec.mjs",
})
SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED_WINDOWS = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
FORBIDDEN_TOP_SEGMENTS = frozenset({
    ".git", ".github", ".claude", ".codex", ".vscode", ".opencode", ".mtw",
    "node_modules", "__pycache__", ".next", "dist", "build",
    "playwright-report", "test-results", "blob-report",
})
PROTECTED_NAMES = frozenset({"package.json", "pyproject.toml", ".mcp.json"})


def protected_segment(name: str) -> bool:
    folded = name.casefold()
    return (
        not name or name.endswith((".", " "))
        or any(ord(c) < 32 or c in '<>:"\\|?*' for c in name)
        or folded.split(".", 1)[0].rstrip(" ") in RESERVED_WINDOWS
        or folded in FORBIDDEN_TOP_SEGMENTS
        or folded in PROTECTED_NAMES
        or folded.startswith(".env")
    )


def playwright_loop_for_engine(engine):
    """Map an mtw runtime engine name to Playwright's `init-agents --loop` flag, or None."""
    if not isinstance(engine, str):
        return None
    return SUPPORTED_LOOPS.get(engine.strip().lower())


def parse_semver(text):
    """Extract (major, minor, patch) from a Playwright version string like 'Version 1.57.0'."""
    if not isinstance(text, str):
        return None
    match = re.search(r"\b([0-9]+)\.([0-9]+)(?:\.([0-9]+))?\b", text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def version_supported(version_text):
    parsed = parse_semver(version_text)
    return parsed is not None and parsed >= MIN_PLAYWRIGHT_VERSION


def normalize_rel_dir(raw, *, allow_empty=True, field="path"):
    """Validate a safe POSIX relative directory path (no traversal, symlinks, or drive letters)."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ValueError(f"Invalid {field}: must be a string")
    value = raw.strip()
    if value in ("", "."):
        if allow_empty:
            return ""
        raise ValueError(f"Invalid {field}: cannot be empty")
    if "\\" in value or value.startswith("/") or (len(value) >= 2 and value[1] == ":"):
        raise ValueError(f"Invalid {field}: use clean relative POSIX path without backslashes or leading slash")
    parts = value.strip("/").split("/")
    for seg in parts:
        if not seg or seg in (".", "..") or not SEGMENT_RE.fullmatch(seg):
            raise ValueError(f"Invalid {field} segment: {seg!r}")
        if protected_segment(seg):
            raise ValueError(f"Disallowed {field} segment: {seg!r}")
    return "/".join(parts)


def allowlist_patterns(*, playwright_root="", playwright_test_dir=DEFAULT_TEST_DIR):
    """Human-readable patterns for Testbot direct-commit allowlist (unit + integration + E2E)."""
    root = normalize_rel_dir(playwright_root, allow_empty=True, field="playwright_root")
    tdir = normalize_rel_dir(playwright_test_dir or DEFAULT_TEST_DIR, allow_empty=False, field="playwright_test_dir")
    prefix = f"{root}/" if root else ""
    return [
        TEST_MANIFEST_PATH,
        f"{prefix}specs/**",
        f"{prefix}{tdir}/**",
        f"{prefix}tests/seed.spec.*",
        f"{prefix}playwright*.config.*",
        f"{prefix}tests/playwright/playwright*.config.*",
        "**/tests/**",
        "**/__tests__/**",
        "**/*.test.*",
        "**/test_*.py",
        "**/*_test.*",
    ]


def is_testbot_allowed_path(rel_path, *, playwright_root="", playwright_test_dir=DEFAULT_TEST_DIR):
    """Return True strictly when rel_path is inside the allowed automated test asset boundary (unit/integration/E2E)."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        return False
    if "\\" in rel_path or rel_path.startswith("/") or (len(rel_path) >= 2 and rel_path[1] == ":"):
        return False
    if rel_path == TEST_MANIFEST_PATH:
        return True
    parts = rel_path.split("/")
    if any(protected_segment(p) for p in parts):
        return False
    filename = parts[-1]

    # Unit & integration tests inside dedicated test directories (excluding playwright config dir's non-config files if needed)
    dir_parts = parts[:-1]
    if any(seg.lower() in TEST_DIR_SEGMENTS for seg in dir_parts):
        # Keep tests/playwright/ strictly scoped to playwright configs, specs, or test files
        if "playwright" in [seg.lower() for seg in dir_parts]:
            return bool(
                CONFIG_FILENAME_RE.fullmatch(filename)
                or COLOCATED_TEST_FILE_RE.fullmatch(filename)
                or filename in SEED_FILENAMES
            )
        return True

    # Colocated unit / integration / spec test files anywhere in the repo (never production code)
    if COLOCATED_TEST_FILE_RE.fullmatch(filename):
        return True

    root = normalize_rel_dir(playwright_root, allow_empty=True, field="playwright_root")
    tdir = normalize_rel_dir(playwright_test_dir or DEFAULT_TEST_DIR, allow_empty=False, field="playwright_test_dir")
    root_parts = root.split("/") if root else []
    if len(parts) <= len(root_parts) or parts[:len(root_parts)] != root_parts:
        return False
    sub = parts[len(root_parts):]

    if len(sub) == 1 and CONFIG_FILENAME_RE.fullmatch(sub[0]):
        return True
    if len(sub) == 3 and sub[0] == "tests" and sub[1] == "playwright" and CONFIG_FILENAME_RE.fullmatch(sub[2]):
        return True
    if len(sub) >= 2 and sub[0] == "specs":
        return sub[-1].endswith(".md")
    tdir_parts = tdir.split("/")
    if len(sub) > len(tdir_parts) and sub[:len(tdir_parts)] == tdir_parts:
        return True
    if len(sub) == 2 and sub[0] == "tests" and sub[1] in SEED_FILENAMES:
        return True
    return False


def validate_testbot_paths(paths, *, playwright_root="", playwright_test_dir=DEFAULT_TEST_DIR):
    """Raise ValueError if any path falls outside the Testbot commit/push allowlist."""
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("Testbot commit paths cannot be empty")
    disallowed = [
        p for p in paths
        if not is_testbot_allowed_path(p, playwright_root=playwright_root, playwright_test_dir=playwright_test_dir)
    ]
    if disallowed:
        raise ValueError(f"Disallowed Testbot commit path(s): {disallowed!r}")
    return list(paths)


REGULAR_FILE_MODES = frozenset({"100644", "100755"})


def parse_raw_diff(raw: str) -> list[dict[str, str]]:
    """Parse `git diff --raw --no-renames -z` output into structured change records."""
    if not isinstance(raw, str):
        raise ValueError("Incomplete Git diff")
    if not raw:
        return []
    fields = raw.split("\0")
    if fields.pop() or len(fields) % 2:
        raise ValueError("Incomplete Git diff")
    entries = []
    for header, name in zip(fields[::2], fields[1::2]):
        parts = header.split()
        if len(parts) != 5 or not parts[0].startswith(":"):
            raise ValueError(f"Incomplete Git diff header: {header!r}")
        old_raw, new_mode, old_sha, new_sha, status = parts
        old_mode = old_raw[1:]
        if not name:
            raise ValueError(f"Incomplete Git diff path for {header!r}")
        entries.append({
            "old_mode": old_mode,
            "new_mode": new_mode,
            "old_sha": old_sha,
            "new_sha": new_sha,
            "status": status,
            "path": name,
            "header": header,
        })
    return entries


def validate_raw_diff_entries(
    entries,
    *,
    allow_delete: bool = False,
    allow_mode_change: bool = False,
    label: str = "Testbot",
) -> list[str]:
    """Validate Git index change statuses and file modes from `parse_raw_diff`."""
    if not isinstance(entries, (list, tuple)) or not entries:
        raise ValueError(f"{label} diff cannot be empty")
    paths = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid {label} diff entry")
        old_mode = entry.get("old_mode", "")
        new_mode = entry.get("new_mode", "")
        status = entry.get("status", "")
        name = entry.get("path", "")
        header = entry.get("header") or f":{old_mode} {new_mode} - - {status}"
        if status == "A":
            ok = old_mode == "000000" and new_mode in REGULAR_FILE_MODES
        elif status == "M":
            if allow_mode_change:
                ok = old_mode in REGULAR_FILE_MODES and new_mode in REGULAR_FILE_MODES
            else:
                ok = new_mode in REGULAR_FILE_MODES and old_mode == new_mode
        elif status == "D" and allow_delete:
            ok = old_mode in REGULAR_FILE_MODES and new_mode == "000000"
        else:
            ok = False
        if not ok:
            raise ValueError(f"Unexpected {label} change: {header} {name!r}")
        paths.append(name)
    return paths


def publication_paths(repo: Path, base: str, *, committed: bool, **options) -> list[str]:
    """Check the actual index or the single child commit of the approved base."""
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("Expected a full base SHA")

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-replace-objects", *args], cwd=repo, timeout=60
        ).decode("utf-8")

    head = git("rev-list", "--parents", "-1", "HEAD").split()
    expected = head[1:] if committed else head[:1]
    if expected != [base]:
        raise ValueError("Unexpected Testbot publication base")
    revisions = [base, head[0]] if committed else ["--cached", base]
    raw = git("diff", "--raw", "--no-renames", "-z", *revisions, "--")
    entries = parse_raw_diff(raw)
    paths = validate_raw_diff_entries(entries, allow_delete=False, allow_mode_change=False, label="Testbot")
    validate_testbot_paths(paths, **options)
    git("diff", "--check", *revisions, "--")
    return paths


def find_playwright_package_dir(repo_dir, *, playwright_root=""):
    """Locate the package directory declaring @playwright/test in package.json, if any."""
    if not repo_dir:
        return None
    base = Path(repo_dir)
    if not base.is_dir():
        return None
    candidates = []
    if playwright_root:
        norm = normalize_rel_dir(playwright_root, allow_empty=True, field="playwright_root")
        if norm:
            candidates.append(base / norm)
    candidates.extend([
        base,
        base / "frontend",
        base / "e2e",
        base / "web",
        base / "apps" / "web",
    ])
    seen = set()
    for directory in candidates:
        resolved = directory.resolve()
        if resolved in seen or not directory.is_dir():
            continue
        seen.add(resolved)
        pkg = directory / "package.json"
        if not pkg.is_file():
            continue
        try:
            data = json.loads(pkg.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        deps = {}
        for section in ("devDependencies", "dependencies"):
            block = data.get(section)
            if isinstance(block, dict):
                deps.update(block)
        if "@playwright/test" in deps or "playwright" in deps:
            return str(resolved)
    return None


def has_existing_loop_agents(target_dir, loop):
    """Return True when the target directory already contains Playwright agent definitions for this loop."""
    target = Path(target_dir)
    if loop == "codex":
        agents_dir = target / ".codex" / "agents"
        return agents_dir.is_dir() and any(agents_dir.glob("playwright_test_*.toml"))
    if loop == "claude":
        agents_dir = target / ".claude" / "agents"
        return agents_dir.is_dir() and any(agents_dir.glob("playwright-test-*.md"))
    if loop == "opencode":
        for folder in (target / ".opencode" / "agents", target / ".opencode" / "agent"):
            if folder.is_dir() and any(folder.glob("*playwright*")):
                return True
        return False
    if loop == "vscode":
        for folder in (target / ".github" / "chatmodes", target / ".github" / "agents"):
            if folder.is_dir() and any(folder.glob("*playwright*")):
                return True
        return False
    return False


def playwright_loop_guide(engine, *, playwright_root="", playwright_test_dir=DEFAULT_TEST_DIR, qa_surface="web"):
    """Render engine-specific instructions for operating Playwright Test Agents."""
    if qa_surface == "cli":
        return "纯 CLI/库形态：仅编写与运行仓库原生单元测试与集成测试（勿初始化或调用 Playwright 浏览器代理）。"
    loop = playwright_loop_for_engine(engine)
    root = normalize_rel_dir(playwright_root, allow_empty=True, field="playwright_root") or "."
    tdir = normalize_rel_dir(playwright_test_dir or DEFAULT_TEST_DIR, allow_empty=False, field="playwright_test_dir")
    runner = (f"本机 Playwright --loop={loop}" if loop else
              "已挂载的 Playwright MCP (npx playwright run-test-mcp-server)，缺失时用 npx playwright test")
    return (f"在 {root} 使用{runner}。沿用项目配置，不覆盖、不提交、不派生 Multica 节点。"
            f"Planner 写 specs/*.md，Generator 写 {tdir}/*.spec.ts，Healer 仅按确认的 UI 改版修正定位和等待。")


def _playwright_command(repo_dir, root, *, worktree_dir=None):
    """Use the preflight package's launcher, including hoisted workspace installs."""
    launcher = "playwright.cmd" if os.name == "nt" else "playwright"
    for candidate_root in (worktree_dir, repo_dir):
        if not candidate_root:
            continue
        repo = Path(candidate_root).resolve()
        package = Path(find_playwright_package_dir(repo, playwright_root=root) or repo)
        while package.is_relative_to(repo):
            executable = package / "node_modules" / ".bin" / launcher
            if executable.is_file():
                return [str(executable)]
            if package == repo:
                break
            package = package.parent
    return ["npx.cmd" if os.name == "nt" else "npx", "--no-install", "playwright"]


def init_playwright_agents(worktree_dir, *, engine, playwright_root="", repo_dir=None, apply=False, runner=None):
    """Run Playwright inside the Testbot worktree without overwriting existing configs."""
    loop = playwright_loop_for_engine(engine)
    root = normalize_rel_dir(playwright_root, allow_empty=True, field="playwright_root")
    base = Path(worktree_dir).resolve()
    target = (base / root).resolve() if root else base
    if root and not target.is_relative_to(base):
        raise ValueError("Redirected Testbot Playwright root directory")
    if not loop:
        return dict(mode="mcp_embedded", loop=None, target=str(target), status="ready_embedded")
    if has_existing_loop_agents(target, loop):
        return dict(mode="init_agents", loop=loop, target=str(target), status="preserved_existing")
    # Claude init-agents replaces .mcp.json, including unrelated MCP servers.
    if loop == "claude" and ((target / ".mcp.json").exists() or (target / ".mcp.json").is_symlink()):
        return dict(mode="init_agents", loop=loop, target=str(target), status="skipped_existing_mcp")
    if not apply:
        return dict(mode="init_agents", loop=loop, target=str(target), status="preview")
    if not target.is_dir():
        return dict(mode="init_agents", loop=loop, target=str(target), status="skipped_missing_dir")
    command = _playwright_command(repo_dir, root, worktree_dir=worktree_dir)
    run_fn = subprocess.run if runner is None else runner
    probe = run_fn(
        [*command, "--version"],
        cwd=str(target),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    if probe.returncode != 0 or not version_supported(probe.stdout):
        return dict(
            mode="init_agents",
            loop=loop,
            target=str(target),
            status="skipped_uninstalled",
            detail=(probe.stderr or probe.stdout or "").strip()[:240],
        )
    init_res = run_fn(
        [*command, "init-agents", f"--loop={loop}"],
        cwd=str(target),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if init_res.returncode != 0:
        detail = (init_res.stderr or init_res.stdout or "").strip()[:240]
        raise RuntimeError(f"`playwright init-agents --loop={loop}` failed (exit {init_res.returncode}): {detail}")
    return dict(
        mode="init_agents",
        loop=loop,
        target=str(target),
        status="initialized",
        version=(probe.stdout or "").strip(),
    )


if __name__ == "__main__":
    from publisher_check import require_local
    from testbot_gate import require_green
    parser = argparse.ArgumentParser(description=publication_paths.__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--committed", action="store_true")
    parser.add_argument("--playwright-root", default="")
    parser.add_argument("--playwright-test-dir", default=DEFAULT_TEST_DIR)
    args = parser.parse_args()
    require_local(args.repo)
    paths = publication_paths(**vars(args))
    require_green(args.repo, args.base, args.committed)
    print(json.dumps(paths))
