"""One immutable lightweight seed per test process. Each test owns its checkout and refs."""
import atexit
from functools import lru_cache
from pathlib import Path
import shutil
import tempfile

from setup_workflow import ROOT, git


@lru_cache(maxsize=1)
def seed():
    tmp = tempfile.TemporaryDirectory()
    atexit.register(tmp.cleanup)
    branch = git(ROOT, "branch", "--show-current") or "main"
    bare = Path(tmp.name) / "seed.git"
    work = Path(tmp.name) / "work"
    template = Path(tmp.name) / "template"
    git(ROOT, "init", "--bare", f"--initial-branch={branch}", str(bare))
    git(ROOT, "init", f"--initial-branch={branch}", str(work))
    git(work, "config", "user.name", "Workflow Fixture")
    git(work, "config", "user.email", "fixture@localhost")
    (work / ".gitignore").write_text(".multica\n", encoding="utf-8")
    (work / "README.md").write_text("# Fixture\n", encoding="utf-8")
    git(work, "add", ".gitignore", "README.md")
    git(work, "commit", "-m", "initial")
    (work / "README.md").write_text("# Fixture\nReady.\n", encoding="utf-8")
    git(work, "add", "README.md")
    git(work, "commit", "-m", "second")
    git(work, "push", str(bare), f"HEAD:refs/heads/{branch}")
    git(ROOT, "clone", str(bare), str(template))
    return template


def clone_fixture(target):
    shutil.copytree(seed(), target)
