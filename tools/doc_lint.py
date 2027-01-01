"""Mechanical checks for workflow instructions and human documentation.

Run: python tools/doc_lint.py [repo_root]   (exit 1 on any finding)

Checks
  flags    every ``--flag`` named in a package doc (or AGENTS.md) is defined by a script in scripts/ (or __main__.py)
  scripts  every ``*.py`` file named in a package doc (or AGENTS.md) exists in that package (or tools/)
  skill    SKILL.md front matter is well formed and the body stays inside SKILL_BODY_BUDGET
  root     AGENTS.md (if present) stays inside ROOT_BUDGET and references valid flags/scripts
  secrets  no script accepts a password as a command-line value
  creds    tracked UTF-8 text is checked for credential patterns and long mixed secret assignments
  prose    agent instructions outside the evidence folders are registered in PROSE_BUDGETS and stay inside their budget
  human    README.md and docs/ are human guides without a context budget; local script and flag references are checked
  keep     the human entry points remain present and contain more than a stub
"""
from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT_BUDGET = 350
SKILL_BODY_BUDGET = 600
DESCRIPTION_LIMIT = 1024
# Flags that belong to other tools, not to this package's scripts.
EXTERNAL_FLAGS = {"--workflow-access", "--help", "--with-deps", "--server-url", "--app-url"}
# --with-deps belongs to Playwright; --server-url/--app-url belong to Multica CLI setup.

# Agent instructions outside SKILL.md registrations, with an LF-normalised byte budget.
# Human guides are not injected into agent context and have no instruction budget.
PROSE_BUDGETS = {
    "AGENTS.md": ROOT_BUDGET,
    ".mtw/verify/SKILL.md": 480,  # parsed verification protocol (verify_skill.py), not narrative
}
# These are product documentation, not agent instructions. The lower bounds catch
# accidental deletion and the short placeholder READMEs used in earlier pruning.
# Replacing a guide requires a deliberate edit to this list and a review of its links.
REQUIRED_HUMAN_DOCS = {
    "README.md": 1000,
    "docs/README.md": 500,
    "docs/setup.md": 1000,
    "docs/workflow.md": 1000,
    "docs/operations.md": 1000,
    "docs/rsi-guide.md": 1000,
    "docs/yunxing-onboarding.md": 1000,
}
PROSE = re.compile(r"(?i)\.(mdx?|mdc|rst|adoc|cursorrules)$|(^|/)\.cursor/rules/")
MARKDOWN_LINK = re.compile(r"(?<!!)\[[^\]]+\]\(([^)]+)\)")
EVIDENCE = ("evals/", "audit/")  # immutable experiment records, never loaded as instructions


def human_doc(rel: str) -> bool:
    if rel == "README.md":
        return True
    if not rel.startswith("docs/") or not rel.lower().endswith((".md", ".mdx")):
        return False
    path = Path(rel.lower())
    if set(path.parts) & {".agents", ".cursor", "spec", "specs", "architecture"}:
        return False
    return not re.match(r"^(agents|claude|gemini|skill|specs?|architecture)[._-]|.*\.instructions\.", path.name)

CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-[A-Za-z0-9_-]{32,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}"
    r"|(?i:app_secret|client_secret|api_key|access_token|secret)[\"']?\s*[:=]\s*[\"'](?=[A-Za-z0-9]*[0-9])(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{24,}[\"']")
# Exact synthetic fixture, scoped to the test that exercises token redaction.
CREDENTIAL_FIXTURES = {(".agents/skills/multica-team-workflow/tests/test_verify_skill.py",
                        "gh" + "p_1234567890abcdefghij1234567890")}
BINARY = (".png", ".zip", ".jpg", ".jpeg", ".gif", ".webp", ".ico")

FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
SCRIPT = re.compile(r"(?<![\w/.-])(?:scripts/)?([a-z][a-z0-9_]*\.(?:py|mjs))\b")


def packages(root: Path) -> list[Path]:
    return sorted(p for p in (root / ".agents" / "skills").glob("*") if (p / "scripts").is_dir())


def package_docs(root: Path, pkg: Path) -> list[Path]:
    docs = [pkg / "SKILL.md", pkg / "README.md"]
    return [d for d in docs if d.is_file()]


def _collect_flags(node: ast.AST, loops: dict[str, list[str]], exact: set[str], patterns: list[re.Pattern[str]]) -> None:
    if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and isinstance(node.iter, (ast.Tuple, ast.List)):
        values = [str(e.value) for e in node.iter.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        scoped = dict(loops)
        scoped[node.target.id] = values
        for child in ast.iter_child_nodes(node):
            _collect_flags(child, scoped, exact, patterns)
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"--[a-z][a-z0-9-]*", node.value):
        exact.add(node.value)
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument":
        optional = any(k.arg == "action" and "BooleanOptionalAction" in ast.dump(k.value) for k in node.keywords)
        for arg in node.args:
            names: list[str] = []
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                names = [arg.value]
            elif isinstance(arg, ast.BinOp) and isinstance(arg.left, ast.Constant) and isinstance(arg.right, ast.Name):
                names = [str(arg.left.value) + v for v in loops.get(arg.right.id, [])]
            elif isinstance(arg, ast.JoinedStr):  # f"--{role}-concurrency"
                parts = [re.escape(v.value) if isinstance(v, ast.Constant) else "[a-z0-9-]+" for v in arg.values]
                patterns.append(re.compile("".join(parts)))
            for name in names:
                if name.startswith("--"):
                    exact.add(name)
                    if optional:
                        exact.add("--no-" + name[2:])
    for child in ast.iter_child_nodes(node):
        _collect_flags(child, loops, exact, patterns)


def defined_flags(pkg: Path) -> tuple[set[str], list[re.Pattern[str]]]:
    """Flags a package's runtime scripts know: add_argument names (incl. scoped loop-built and ``--no-`` variants)
    and ``--word`` string literals in scripts/ and __main__.py (never tests/)."""
    exact: set[str] = set()
    patterns: list[re.Pattern[str]] = []
    sources = list((pkg / "scripts").glob("*.py"))
    if (pkg / "__main__.py").is_file():
        sources.append(pkg / "__main__.py")
    for path in sources:
        tree = ast.parse(path.read_text(encoding="utf8"), str(path))
        _collect_flags(tree, {}, exact, patterns)
    return exact, patterns


def package_files(pkg: Path) -> set[str]:
    known = {p.name for sub in ("scripts", "tests", "templates") for p in (pkg / sub).glob("*") if p.is_file()}
    known.add("SKILL.md")
    return known


def lint_docs(root: Path, pkg: Path) -> list[str]:
    errors: list[str] = []
    exact, patterns = defined_flags(pkg)
    known_files = package_files(pkg)
    for doc in package_docs(root, pkg):
        text = doc.read_text(encoding="utf8")
        rel = doc.relative_to(root).as_posix()
        for flag in sorted(set(FLAG.findall(text))):
            if flag in exact or flag in EXTERNAL_FLAGS or any(p.fullmatch(flag) for p in patterns):
                continue
            errors.append(f"{rel}: flag {flag} is not defined by any script in {pkg.name}")
        for name in sorted(set(SCRIPT.findall(text))):
            if name not in known_files:
                errors.append(f"{rel}: script {name} does not exist in {pkg.name}")
    return errors


def lint_skill(root: Path, pkg: Path) -> list[str]:
    skill = pkg / "SKILL.md"
    rel = skill.relative_to(root).as_posix()
    if not skill.is_file():
        return [f"{rel}: missing"]
    lines = skill.read_text(encoding="utf8").splitlines()
    if len(lines) < 4 or lines[0] != "---" or lines[1] != f"name: {pkg.name}" or not lines[2].startswith("description: ") or lines[3] != "---":
        return [f"{rel}: front matter must be exactly ---/name: {pkg.name}/description: .../---"]
    errors = []
    if not lines[2].removeprefix("description: ").strip():
        errors.append(f"{rel}: empty description")
    if len(lines[2]) - len("description: ") > DESCRIPTION_LIMIT:
        errors.append(f"{rel}: description exceeds {DESCRIPTION_LIMIT} characters")
    body = len("\n".join(lines[4:]).strip().encode("utf8"))
    budget = 0 if pkg.name == "multica-team-workflow" else SKILL_BODY_BUDGET
    if body > budget:
        errors.append(f"{rel}: body is {body} bytes, budget {budget}")
    if pkg.name == "multica-team-workflow":
        if len(lines[2].encode()) > 64:
            errors.append(f"{rel}: description exceeds 64 bytes")
        if FLAG.search(lines[2]) or SCRIPT.search(lines[2]):
            errors.append(f"{rel}: command in skill discovery metadata")
    return errors


def _known(root: Path) -> tuple[set[str], list[re.Pattern[str]], set[str]]:
    all_exact: set[str] = set(EXTERNAL_FLAGS)
    all_patterns: list[re.Pattern[str]] = []
    all_files: set[str] = {p.name for p in (root / "tools").glob("*") if p.is_file()} if (root / "tools").is_dir() else set()
    for script in sorted((root / "tools").glob("*.py")):
        if not script.name.startswith("test_"):
            _collect_flags(ast.parse(script.read_text(encoding="utf8"), str(script)), {}, all_exact, all_patterns)
    for pkg in packages(root):
        exact, patterns = defined_flags(pkg)
        all_exact |= exact
        all_patterns.extend(patterns)
        # Runnable helpers in tests/ (contracts.py, benchmark_*.py) are documented entry points; test modules are not.
        for helper in sorted((pkg / "tests").glob("*.py")):
            if not helper.name.startswith("test_"):
                _collect_flags(ast.parse(helper.read_text(encoding="utf8"), str(helper)), {}, all_exact, all_patterns)
        all_files |= package_files(pkg)
    for script in sorted((root / ".mtw").glob("*/scripts/*.py")):  # repository verification recipes
        _collect_flags(ast.parse(script.read_text(encoding="utf8"), str(script)), {}, all_exact, all_patterns)
        all_files.add(script.name)
    return all_exact, all_patterns, all_files


def lint_root(root: Path) -> list[str]:
    agents = root / "AGENTS.md"
    if not agents.is_file():
        return []
    errors: list[str] = []
    raw = agents.read_bytes().replace(b"\r\n", b"\n")
    if len(raw) > ROOT_BUDGET:
        errors.append(f"AGENTS.md: {len(raw)} bytes, budget {ROOT_BUDGET}")
    text = raw.decode("utf8")
    all_exact, all_patterns, all_files = _known(root)
    for flag in sorted(set(FLAG.findall(text))):
        if flag not in all_exact and not any(p.fullmatch(flag) for p in all_patterns):
            errors.append(f"AGENTS.md: flag {flag} is not defined by any script")
    for name in sorted(set(SCRIPT.findall(text))):
        if name not in all_files:
            errors.append(f"AGENTS.md: script {name} does not exist")
    return errors


def lint_secrets(root: Path, pkg: Path) -> list[str]:
    errors = []
    for path in [*(pkg / "scripts").glob("*.py"), *pkg.glob("__main__.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf8"), str(path))):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "add_argument"):
                continue
            names = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            action = next((k.value.value for k in node.keywords if k.arg == "action" and isinstance(k.value, ast.Constant)), None)
            if any("password" in n.lower() for n in names) and action not in ("store_true", "store_false"):
                errors.append(f"{path.relative_to(root).as_posix()}:{node.lineno}: {names} takes a password as an argument; read it from a prompt")
    return errors


def tracked_files(root: Path, *, include_untracked: bool = False) -> list[str]:
    """Tracked files, optionally including new non-ignored files, or all files outside Git."""
    try:
        args = ["git", "ls-files", "--cached"]
        if include_untracked:
            args += ["--others", "--exclude-standard"]
        out = subprocess.run([*args, "-z"],
                             cwd=root, capture_output=True, check=True).stdout
        names = [n for n in out.decode("utf8").split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        names = [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]
    return sorted(n for n in names if (root / n).is_file())


def prose_files(root: Path) -> list[str]:
    return [n for n in tracked_files(root, include_untracked=True)
            if PROSE.search(n) and not n.startswith(EVIDENCE)]


def lint_credentials(root: Path) -> list[str]:
    """Check tracked UTF-8 text without echoing the matched secret into logs."""
    errors: list[str] = []
    for rel in tracked_files(root):
        if rel.lower().endswith(BINARY):
            continue
        try:
            text = (root / rel).read_text(encoding="utf8")
        except UnicodeDecodeError:
            continue
        for match in CREDENTIAL.finditer(text):
            if (rel, match.group(0)) not in CREDENTIAL_FIXTURES:
                line = text.count("\n", 0, match.start()) + 1
                errors.append(f"{rel}:{line}: looks like a committed credential; keep secrets in the system credential store")
    return errors


def lint_prose(root: Path, budgets: dict[str, int]) -> list[str]:
    errors: list[str] = []
    registrations = {(pkg / "SKILL.md").relative_to(root).as_posix() for pkg in packages(root)}
    for rel in prose_files(root):
        if rel in registrations or human_doc(rel):
            continue  # lint_skill
        budget = budgets.get(rel)
        if budget is None:
            errors.append(f"{rel}: unregistered agent-facing prose; encode the rule as code/test/lint or register it "
                          "in PROSE_BUDGETS with ablation evidence")
            continue
        size = len((root / rel).read_bytes().replace(b"\r\n", b"\n"))
        if size > budget:
            errors.append(f"{rel}: {size} bytes, budget {budget}")
    return errors


def lint_references(root: Path) -> list[str]:
    """Registered prose outside packages (e.g. docs/) may only name scripts and flags that exist somewhere."""
    errors: list[str] = []
    package_dirs = {pkg.relative_to(root).as_posix() + "/" for pkg in packages(root)}
    docs = [rel for rel in prose_files(root) if rel != "AGENTS.md" and not rel.startswith(tuple(package_dirs))]
    if not docs:
        return errors
    all_exact, all_patterns, all_files = _known(root)
    for rel in docs:
        text = (root / rel).read_text(encoding="utf8")
        for flag in sorted(set(FLAG.findall(text))):
            if flag not in all_exact and not any(p.fullmatch(flag) for p in all_patterns):
                errors.append(f"{rel}: flag {flag} is not defined by any script")
        for name in sorted(set(SCRIPT.findall(text))):
            if name not in all_files:
                errors.append(f"{rel}: script {name} does not exist")
    return errors


def lint_human_links(root: Path) -> list[str]:
    """Keep local links in the human entry points navigable."""
    errors: list[str] = []
    for rel in prose_files(root):
        if not human_doc(rel):
            continue
        source = root / rel
        for target in MARKDOWN_LINK.findall(source.read_text(encoding="utf8")):
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc or not parsed.path:
                continue
            destination = (source.parent / unquote(parsed.path)).resolve()
            if not destination.is_relative_to(root.resolve()) or not destination.exists():
                errors.append(f"{rel}: local link {target} does not exist")
    return errors


def lint_required_human_docs(root: Path, required: dict[str, int] = REQUIRED_HUMAN_DOCS) -> list[str]:
    """Reject missing, redirected, empty, or stubbed human entry points."""
    errors: list[str] = []
    for rel, minimum in required.items():
        path = root / rel
        if not path.is_file() or path.is_symlink():
            errors.append(f"{rel}: required human guide is missing or redirected")
            continue
        raw = path.read_bytes().replace(b"\r\n", b"\n")
        if len(raw) < minimum or not raw.startswith(b"# "):
            errors.append(f"{rel}: required human guide was reduced to a stub")
    return errors


def lint(root: Path, budgets: dict[str, int] | None = None, *, protect_human_docs: bool = False) -> list[str]:
    errors = (lint_root(root) + lint_prose(root, PROSE_BUDGETS if budgets is None else budgets)
              + lint_references(root) + lint_human_links(root)
              + lint_credentials(root))
    if protect_human_docs:
        errors += lint_required_human_docs(root)
    for pkg in packages(root):
        errors += lint_docs(root, pkg) + lint_skill(root, pkg) + lint_secrets(root, pkg)
    return errors


if __name__ == "__main__":
    problems = lint(Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve(), protect_human_docs=True)
    print("\n".join(problems) or "doc_lint: ok")
    raise SystemExit(1 if problems else 0)
