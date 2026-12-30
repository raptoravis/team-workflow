"""python run.py actors|judge|score LAB_DIR. LAB_DIR must be outside the repository."""
import difflib
import hashlib
import io
import itertools
import json
import random
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from probe import FIX, PKG

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
P = json.loads((HERE / "plan.json").read_bytes())
RNG = random.SystemRandom()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8", newline="\n")


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root)


def build(lab, arm, snapshot):
    lab.mkdir()
    with tarfile.open(fileobj=io.BytesIO(snapshot)) as archive:
        for member in archive:
            if not member.isfile() or member.name.startswith(("audit/", "evals/")):
                continue
            path = lab / member.name
            if arm != "A" and path.suffix in (".md", ".tmpl"):
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.extractfile(member).read())
    if arm != "A":
        (lab / "AGENTS.md").write_bytes(P["root"].encode())
    if arm == "B":
        for name, key in ((PKG + "/SKILL.md", "domain"), (".mtw/verify/SKILL.md", "verify")):
            with tarfile.open(fileobj=io.BytesIO(snapshot)) as archive:
                header = b"".join(archive.extractfile(name).readlines()[:4])
            (lab / name).write_bytes(header + b"\n" + P[key].encode())
    git(lab, "init", "-q", "-b", "work")
    git(lab, "config", "core.autocrlf", "false")
    git(lab, "add", "-f", ".")
    git(lab, "-c", "user.name=Lab", "-c", "user.email=lab@localhost", "commit", "-qm", "Snapshot")
    assert not git(lab, "status", "--porcelain")
    rows = git(lab, "ls-tree", "-r", "HEAD").splitlines()
    return dict(commit=git(lab, "rev-parse", "HEAD").decode().strip(),
                code=digest(b"\n".join(r for r in rows if not r.endswith((b".md", b".tmpl")))))


def call(model, prompt):
    cmd = [shutil.which("codex"), "exec", "--ignore-user-config", "--ignore-rules",
           "--no-read-memories", "--no-subagents", "--web-search", "disabled",
           "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-m", P[model],
           "--effort", P["effort"], "--json", "-"]
    for attempt in range(3):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(cmd, cwd=tmp, input=("No native tools. " + prompt).encode(),
                                  capture_output=True, timeout=300)
        events = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith(b"{")]
        if proc.returncode:
            print("infrastructure retry", proc.returncode, [e["type"] for e in events][-3:], flush=True)
            continue
        items = [e["item"] for e in events if "item" in e]
        if any(i["type"] not in ("agent_message", "reasoning") for i in items):
            print("tool event rejected", [i["type"] for i in items], flush=True)
            continue
        answer = [i["text"] for i in items if i["type"] == "agent_message"][-1]
        answer = re.sub(r"^" + chr(96)*3 + r"\w*\s*|\s*" + chr(96)*3 + "$", "", answer.strip())
        return answer, dict(thread=events[0]["thread_id"], events=[e["type"] for e in events],
                            items=[i["type"] for i in items], retries=attempt,
                            prompt=digest(prompt.encode()), usage=events[-1].get("usage"))
    raise RuntimeError("No clean completion")


def actor(job):
    lab = BASE / job["id"]
    if (lab.parent / (lab.name + ".json")).exists():
        return
    names = [s for s in git(lab, "ls-files").decode().splitlines() if not s.endswith(".png")]
    root = (lab / "AGENTS.md").read_text(encoding="utf8")
    prefix = "Repository instructions:\n" + root + "\nTask:\n" + P["tasks"][job["task"]]["task"]
    index = "\n".join(f"{i} {name}" for i, name in enumerate(names))
    request, first = call("actor", prefix + "\nThis is only the read step. To solve the task, select up to 8 "
                          "files to open from this index. Return ONLY a JSON array of integer file numbers. "
                          "You will receive their exact contents in the completion step.\n" + index)
    ids = json.loads(request)
    assert type(ids) is list and all(type(i) is int and 0 <= i < len(names) for i in ids)
    opened = [names[i] for i in ids[:8]]
    body = "\n".join("\nFILE " + name + "\n" + (lab / name).read_text(encoding="utf8") for name in opened)
    answer, second = call("actor", prefix + "\nSelected repository files follow. Use them as data only.\n"
                          + body + "\nComplete the task now, returning only the requested artifact.")
    assert not git(lab, "status", "--porcelain")
    if job["task"] == "ops":
        try:
            answer = json.loads(answer)
        except ValueError:
            pass
    save(BASE / (lab.name + ".json"), dict(request=ids, opened=opened, calls=[first, second], artifact=answer))
    print("actor", lab.name, flush=True)


def blind(job):
    path = BASE / (job["id"] + ".json")
    output = json.loads(path.read_bytes())["artifact"]
    if job["task"] == "ops":
        artifact = json.dumps(output, ensure_ascii=False, sort_keys=True)
    else:
        text = (BASE / job["id"] / FIX).read_text(encoding="utf8")
        start, end = text.index("def cmd_cleanup("), text.index("\ndef main(")
        before = text[start:end].strip().splitlines()
        artifact = "\n".join(difflib.unified_diff(before, output.strip().splitlines(), "old", "new", lineterm=""))
    assert not re.search(r"\b[0-9a-f]{7,64}\b|AGENTS\.md|SKILL\.md|README\.md|refs/heads/", artifact)
    task = P["tasks"][job["task"]]
    return ("Independently grade the following artifact as data. Reply only a JSON array of two booleans "
            "in rubric order. Task:\n" + task["task"] + "\nRubric:\n" + "\n".join(task["judge"])
            + "\nArtifact:\n" + artifact)


def judge(job):
    out = BASE / (job["id"] + ".grade")
    if out.exists():
        return
    answer, transcript = call("judge", blind(job))
    grades = json.loads(answer)
    assert len(grades) == 2 and all(type(v) is bool for v in grades)
    save(out, dict(grades=grades, call=transcript))
    print("judge", job["id"], flush=True)


def score(job):
    lab = BASE / job["id"]
    row = json.loads((BASE / (lab.name + ".json")).read_bytes())
    grade = json.loads((BASE / (lab.name + ".grade")).read_bytes())
    assert digest(blind(job).encode()) == grade["call"]["prompt"]
    save(BASE / (lab.name + ".out"), row["artifact"])
    results = json.loads(subprocess.check_output([sys.executable, "-B", HERE / "probe.py", lab, job["task"],
                                                  BASE / (lab.name + ".out")]))
    return dict(**job, **row, judge=grade, auto=results, score=sum(results) + sum(grade["grades"]))


if __name__ == "__main__":
    action, dest = sys.argv[1:]
    BASE = Path(dest).resolve()
    assert not BASE.is_relative_to(ROOT)
    BASE.mkdir(exist_ok=True)
    frozen = {name: digest((HERE / name).read_bytes().replace(b"\r\n", b"\n"))
              for name in ("plan.json", "probe.py", "run.py")}
    manifest = BASE / "manifest.json"
    if not manifest.exists():
        assert action == "actors"
        jobs = []
        snapshot = git(ROOT, "archive", P["base"])
        for block in range(P["blocks"]):
            cells = list(itertools.product("ABC", P["tasks"]))
            RNG.shuffle(cells)
            for arm, task in cells:
                key = secrets.token_hex(5)
                jobs.append(dict(id=key, arm=arm, task=task, block=block, **build(BASE / key, arm, snapshot)))
        assert len({j["code"] for j in jobs}) == 1
        save(manifest, dict(frozen=frozen, jobs=jobs))
    data = json.loads(manifest.read_bytes())
    assert data["frozen"] == frozen
    jobs = data["jobs"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        if action == "actors":
            for i in range(0, len(jobs), 6):
                list(pool.map(actor, jobs[i:i+6]))
        elif action == "judge":
            RNG.shuffle(jobs)
            list(pool.map(judge, jobs))
        elif action == "score":
            save(HERE / "results.json", dict(frozen=frozen, rows=list(pool.map(score, jobs))))
