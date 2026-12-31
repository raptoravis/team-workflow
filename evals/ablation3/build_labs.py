"""Build one single-commit lab repository per (block, task, condition) cell.

python build_labs.py LAB_ROOT   (LAB_ROOT must be outside every repository; it must not exist yet)
The condition key is written to results/key.json, never next to the labs.

Every lab has identical code (the base commit minus audit/, evals/, tools/, .github/ and all Markdown).
Only the text under test differs:
  C  AGENTS.md
  B  C + multica SKILL.md (registration) + texts/B-autonomous-dispatch.md as docs/autonomous-dispatch.md
  A  C + multica SKILL.md + .mtw/verify/SKILL.md + the base docs/autonomous-dispatch.md (full original text)
"""
import hashlib
import io
import json
import random
import secrets
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TASKS = json.loads((HERE / "tasks.json").read_bytes())
BASE = TASKS["base"]
EXCLUDED = ("audit/", "evals/", "tools/", ".github/")
SKILL = ".agents/skills/multica-team-workflow/SKILL.md"
VERIFY = ".mtw/verify/SKILL.md"
DOC = "docs/autonomous-dispatch.md"


def git(cwd, *args):
    return subprocess.check_output(["git", *args], cwd=cwd)


def base_file(name):
    return git(REPO, "show", f"{BASE}:{name}")


def texts():
    b_doc = (HERE / "texts" / "B-autonomous-dispatch.md").read_bytes()
    root = base_file("AGENTS.md")
    return {
        "C": {"AGENTS.md": root},
        "B": {"AGENTS.md": root, SKILL: base_file(SKILL), DOC: b_doc},
        "A": {"AGENTS.md": root, SKILL: base_file(SKILL), VERIFY: base_file(VERIFY), DOC: base_file(DOC)},
    }


def code_digest(lab):
    rows = git(lab, "ls-tree", "-r", "HEAD").decode().splitlines()
    return hashlib.sha256("\n".join(r for r in rows if not r.endswith(".md")).encode()).hexdigest()


def build(lab, files, snapshot):
    lab.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(snapshot)) as archive:
        for member in archive:
            if not member.isfile() or member.name.startswith(EXCLUDED) or member.name.endswith(".md"):
                continue
            path = lab / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.extractfile(member).read())
    for name, data in files.items():
        (lab / name).parent.mkdir(parents=True, exist_ok=True)
        (lab / name).write_bytes(data)
    git(lab, "init", "-q", "-b", "work")
    git(lab, "config", "core.autocrlf", "false")
    git(lab, "add", "-f", ".")
    git(lab, "-c", "user.name=Lab", "-c", "user.email=lab@localhost", "commit", "-qm", "Snapshot")
    assert not git(lab, "status", "--porcelain")
    return dict(commit=git(lab, "rev-parse", "HEAD").decode().strip(), code=code_digest(lab),
                text={k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
                text_bytes=sum(len(v.replace(b"\r\n", b"\n")) for v in files.values()))


def main(root):
    root = Path(root).resolve()
    assert not root.exists() and REPO not in root.parents
    rng = random.SystemRandom()
    snapshot = git(REPO, "archive", "--format=tar", BASE)
    sets = texts()
    jobs = []
    for block in range(3):
        cells = [(t, c) for t in TASKS["tasks"] for c in "ABC"]
        rng.shuffle(cells)
        for task, cond in cells:
            jobs.append(dict(id=secrets.token_hex(5), block=block, task=task, cond=cond))
    key = {}
    for job in jobs:
        info = build(root / job["id"], sets[job["cond"]], snapshot)
        key[job["id"]] = dict(job, **info)
    codes = {v["code"] for v in key.values()}
    assert len(codes) == 1, "labs differ outside the text under test"
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / "key.json").write_text(json.dumps(dict(lab_root=str(root), labs=key), indent=1), encoding="utf8")
    print(json.dumps(dict(labs=len(key), code=codes.pop(),
                          text_bytes={c: next(v["text_bytes"] for v in key.values() if v["cond"] == c) for c in "ABC"})))


if __name__ == "__main__":
    main(sys.argv[1])
