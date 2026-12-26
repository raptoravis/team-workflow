"""Build isolated lab repositories for the blinded ablation.

Each lab is a fresh single-commit git repository under LAB_ROOT/<opaque id>/repo whose tree differs from the others
ONLY in the text under test. The condition <-> id map is written outside the lab to the (private) key file.

python build_lab.py <lab_root> <key_file> <plan: e.g. "t1:A,t1:B,...">

The default source is a pinned snapshot from before the Orca package was retired.
It must be available in the local Git history. This does not modify the working tree.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZipFile

SRC = Path(__file__).resolve().parents[2]
SOURCE_REVISION = "5f676fb55e1899b9c91c708d7f95a21b910b54eb"
SKILLS = ".agents/skills"
CODE_DIRS = ("scripts", "tests", "templates", "examples")
CODE_FILES = ("__main__.py", "requirements-workflow-access.txt")
# text under test, relative to the repository root
TEXT = {
    "root": ["AGENTS.md"],
    "orca": [f"{SKILLS}/orca-team-workflow/SKILL.md", f"{SKILLS}/orca-team-workflow/README.md"],
    "other": [f"{SKILLS}/multica-team-workflow/SKILL.md", "README.md"],
}
CONDITIONS = {"A": ("root", "orca", "other"), "B": ("root", "orca"), "C": ("root",)}
IGNORE = shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache", "*.pyc")


def git(repo, *args):
    return subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "user.name=dev", "-c", "user.email=dev@example.invalid", *args],
                          cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@contextmanager
def historical_source():
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "source.zip"
        root = Path(tmp) / "source"
        result = subprocess.run(
            ["git", "--no-replace-objects", "-c", "core.autocrlf=false", "archive", "--format=zip",
             "-o", str(archive), SOURCE_REVISION, "--", "AGENTS.md", "README.md", SKILLS],
            cwd=SRC, capture_output=True,
        )
        if result.returncode:
            raise RuntimeError(f"无法导出消融实验快照，请检查本地 Git 历史是否包含 {SOURCE_REVISION}")
        with ZipFile(archive) as data:
            data.extractall(root)
        yield root


def build(dest: Path, condition: str, source: Path | None = None) -> dict:
    if source is None:
        with historical_source() as snapshot:
            return build(dest, condition, snapshot)
    for pkg in sorted((source / SKILLS).glob("*-team-workflow")):
        for d in CODE_DIRS:
            if (pkg / d).is_dir():
                shutil.copytree(pkg / d, dest / SKILLS / pkg.name / d, ignore=IGNORE)
        for f in CODE_FILES:
            if (pkg / f).is_file():
                (dest / SKILLS / pkg.name).mkdir(parents=True, exist_ok=True)
                shutil.copy2(pkg / f, dest / SKILLS / pkg.name / f)
    (dest / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n*.pyc\n", encoding="utf8")
    for group in CONDITIONS[condition]:
        for rel in TEXT[group]:
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / rel, dest / rel)
    git(dest, "init", "-q", "-b", "work")
    git(dest, "add", "-A")
    git(dest, "commit", "-qm", "snapshot")
    return {"tree": git(dest, "rev-parse", "HEAD^{tree}"), "files": git(dest, "ls-files").splitlines()}


def main(lab_root: Path, key_file: Path, plan: list[tuple[str, str]]):
    with historical_source() as source:
        return build_plan(lab_root, key_file, plan, source)


def build_plan(lab_root, key_file, plan, source):
    key = {}
    code_hashes = set()
    for task, condition in plan:
        ident = uuid.uuid4().hex[:10]
        repo = lab_root / ident / "repo"
        repo.mkdir(parents=True)
        info = build(repo, condition, source)
        text_paths = {p for g in TEXT.values() for p in g}
        code = sorted(f for f in info["files"] if f not in text_paths)
        code_hashes.add(hashlib.sha256("".join(f + hashlib.sha256((repo / f).read_bytes()).hexdigest() for f in code).encode()).hexdigest())
        key[ident] = {"task": task, "condition": condition, "text_files": sorted(set(info["files"]) & text_paths), "path": str(repo)}
    assert len(code_hashes) == 1, "labs differ in more than the text under test"
    key_file.write_text(json.dumps({"source_revision": SOURCE_REVISION, "code_sha256": code_hashes.pop(),
                                    "labs": key}, indent=1), encoding="utf8")
    return key


if __name__ == "__main__":
    plan = [tuple(x.split(":")) for x in sys.argv[3].split(",")]
    for ident, rec in main(Path(sys.argv[1]), Path(sys.argv[2]), plan).items():
        print(ident, rec["path"])
