"""Mechanical checks that replace prose rules about the agent-facing docs.

Run: python tools/doc_lint.py [repo_root]   (exit 1 on any finding)

Checks
  flags    every ``--flag`` named in a package doc (or AGENTS.md) is defined by a script in scripts/ (or __main__.py)
  scripts  every ``*.py`` file named in a package doc (or AGENTS.md) exists in that package (or tools/)
  skill    SKILL.md front matter is well formed and the body stays inside SKILL_BODY_BUDGET
  root     AGENTS.md (if present) stays inside ROOT_BUDGET and references valid flags/scripts
  secrets  no script accepts a password as a command-line value
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT_BUDGET = 350
SKILL_BODY_BUDGET = 600
DESCRIPTION_LIMIT = 1024
# Flags that belong to other tools, not to this package's scripts.
EXTERNAL_FLAGS = {"--workflow-access", "--help", "--with-deps"}  # Playwright browser installation

FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
SCRIPT = re.compile(r"(?<![\w/.-])(?:scripts/)?([a-z][a-z0-9_]*\.(?:py|mjs))\b")


def packages(root: Path) -> list[Path]:
    return sorted(p for p in (root / ".agents" / "skills").glob("*") if (p / "scripts").is_dir())


def package_docs(root: Path, pkg: Path) -> list[Path]:
    docs = [pkg / "SKILL.md", pkg / "README.md"]
    if pkg.name == "multica-team-workflow":  # its manual lives in the repository README
        docs.append(root / "README.md")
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
    if pkg.name == "multica-team-workflow" and len(lines[2].encode()) > 180:
        errors.append(f"{rel}: description exceeds 180 bytes")
    return errors


def lint_root(root: Path) -> list[str]:
    agents = root / "AGENTS.md"
    if not agents.is_file():
        return []
    errors: list[str] = []
    raw = agents.read_bytes().replace(b"\r\n", b"\n")
    if len(raw) > ROOT_BUDGET:
        errors.append(f"AGENTS.md: {len(raw)} bytes, budget {ROOT_BUDGET}")
    text = raw.decode("utf8")
    all_exact: set[str] = set(EXTERNAL_FLAGS)
    all_patterns: list[re.Pattern[str]] = []
    all_files: set[str] = {p.name for p in (root / "tools").glob("*") if p.is_file()} if (root / "tools").is_dir() else set()
    for pkg in packages(root):
        exact, patterns = defined_flags(pkg)
        all_exact |= exact
        all_patterns.extend(patterns)
        contracts = pkg / "tests" / "contracts.py"
        if contracts.is_file():
            _collect_flags(ast.parse(contracts.read_text(encoding="utf8"), str(contracts)), {}, all_exact, all_patterns)
        all_files |= package_files(pkg)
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


def lint(root: Path) -> list[str]:
    errors = lint_root(root)
    verify = root / ".mtw/verify/SKILL.md"
    if verify.is_file() and len(verify.read_text(encoding="utf8").encode()) > 480:
        errors.append(".mtw/verify/SKILL.md: budget 480 bytes")
    for pkg in packages(root):
        errors += lint_docs(root, pkg) + lint_skill(root, pkg) + lint_secrets(root, pkg)
    return errors


if __name__ == "__main__":
    problems = lint(Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve())
    print("\n".join(problems) or "doc_lint: ok")
    raise SystemExit(1 if problems else 0)
