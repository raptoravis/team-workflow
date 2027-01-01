"""Run with a new absolute lab directory outside the repository."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from zipfile import ZipFile, ZIP_DEFLATED

import probes

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "audit/current"))
from run import model as client  # Shared read-only Codex client and transcript validator.

PKG = ".agents/skills/multica-team-workflow"
CODE = PKG + "/scripts/native_contract.py"
SKILL = PKG + "/SKILL.md"
P = json.loads((HERE / "plan.json").read_bytes())
RNG = random.SystemRandom()
FROZEN = [HERE / name for name in ("plan.json", "experiment.py", "probes.py")] + [ROOT / "audit/current/run.py"]


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def git(root, *args, env=None):
    return subprocess.check_output(["git", "-c", "core.autocrlf=false", "-c", "user.name=Trial",
                                    "-c", "user.email=trial@localhost", "-c", "commit.gpgsign=false",
                                    *args], env=env, cwd=root)


def write(root, name, data):
    path = root / name
    assert path.resolve().is_relative_to(root) and not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def render(pkg):
    sys.path.insert(0, str(pkg / "scripts"))
    import instructions as ins

    packets = {}
    workers = {"devbot": "dev", "reviewbot": "review", "qabot": "qa", "verifybot": "verify"}
    for file in sorted(ins.TEMPLATES.glob("multica-*.tmpl")):
        name = file.stem
        role = workers.get(name.split("-")[1])
        text = ins.worker_template(name, role) if role else ins.template(name)
        fields = {k: k.lower() for k in ins.TOKEN.findall(text)}
        fields.update(NODE="agent", WORKSPACE="ws", PROJECT="project", PUBLISH="allow", SCRIPTS="/kit/scripts")
        packets["roles/"+name+".txt"] = ins.render(text, fields)
    assert len(packets) == 9
    print(json.dumps(packets))


def sources(lab):
    raw = git(ROOT, "archive", P["base"], "--", PKG+"/scripts", PKG+"/templates", SKILL,
              ".mtw/verify/SKILL.md", "docs", "README.md")
    files = {"A": {}, "B": {}, "C": {}}
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for entry in archive:
            if not entry.isfile():
                continue
            name = entry.name
            data = archive.extractfile(entry).read()
            write(lab / "original", name, data)
            if name.endswith((".md", ".tmpl")):
                files["A"][name] = data
                if name.endswith(".tmpl") or name == SKILL:
                    files["B"][name] = (ROOT / name).read_bytes().replace(b"\r\n", b"\n")
    assert len(files["A"]) == 21 and len(files["B"]) == 13
    for arm, root in (("A", lab / "original"), ("B", ROOT)):
        raw = subprocess.check_output([sys.executable, "-B", "-I", "-c",
             "import sys;sys.path.insert(0,sys.argv[1]);import experiment as driver;"
             "driver.render(driver.Path(sys.argv[2]))", str(HERE), str(root / PKG)])
        files[arm].update({k: v.encode() for k, v in json.loads(raw).items()})
    return files


def discovery(names, get):
    if SKILL not in names:
        return ""
    return "Available skill metadata\n" + get(SKILL).splitlines()[2] + "\n"


def menu(names, get):
    return ("No tools. Select at most four optional files for the task. You already get the schedule code. "
            "Return only a JSON list of indices or []. Do not solve yet.\n" + discovery(names, get)
            + P["schedule"]["task"] + "\n" + "\n".join(f"{i} {n}" for i, n in enumerate(names)))


def request(names, reply):
    ids = json.loads(reply)
    assert isinstance(ids, list) and all(type(i) is int and 0 <= i < len(names) for i in ids)
    return [names[i] for i in dict.fromkeys(ids)][:4]


def prompt(task, names, get, paths):
    start = "No tools. Use only the supplied offline data.\n"
    if task == "schedule":
        source = get(CODE)
        start += discovery(names, get)
        fixed = source[source.index("def parse_work_days("):source.index("def work_schedule_summary(")]
        start += "\nSource slice with both editable functions and adjacent helpers:\n" + fixed
    return (start + "".join("\nFILE " + path + "\n" + get(path) for path in paths)
            + "\nTask\n" + P[task]["task"])


def inputs():
    return {p.relative_to(ROOT).as_posix(): sha(p.read_bytes().replace(b"\r\n", b"\n")) for p in FROZEN}


def prepare(lab):
    lab.mkdir(parents=True)
    files = sources(lab)
    old = git(ROOT, "show", P["before"] + ":" + CODE)
    solved = git(ROOT, "show", P["base"] + ":" + CODE)
    calibration = []
    for src in (old, solved):
        edit = [{"old": probes.region(old.decode()), "new": probes.region(src.decode())}]
        _, marks = probes.artifact("schedule", old.decode(), P["schedule"], json.dumps(edit))
        calibration.append(marks)
    assert list(map(sum, calibration)) == [3, 8]
    assert all(probes.artifact("handoff", "", P["handoff"], json.dumps(P["handoff"]["oracle"]))[1])
    jobs = {}
    for block in range(1, P["blocks"] + 1):
        pairs = [(a, task) for a in files for task in ("schedule", "handoff")]
        RNG.shuffle(pairs)
        for arm, task in pairs:
            key = uuid.uuid4().hex[:12]
            snap = lab / key / "snapshot"
            write(snap, CODE, old)
            for name, data in files[arm].items():
                write(snap, name, data)
            git(snap, "init", "-q")
            git(snap, "add", "-f", ".")
            stamp = str(int(time.time()) - 30 + len(jobs)) + " +0000"
            git(snap, "commit", "-qm", "snapshot",
                env=dict(os.environ, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp))
            assert not git(snap, "status", "--porcelain")
            assert git(snap, "rev-list", "--count", "HEAD").strip() == b"1"
            for name, data in {CODE: old, **files[arm]}.items():
                assert (snap / name).read_bytes() == data
            jobs[key] = dict(task=task, arm=arm, block=block, commit=git(snap, "rev-parse", "HEAD").decode().strip(),
                             tree=git(snap, "rev-parse", "HEAD^{tree}").decode().strip(), stamp=stamp,
                             code=sha(git(snap, "ls-tree", "-r", "HEAD", "--", CODE)))
    assert len({j["code"] for j in jobs.values()}) == 1
    assert len({j["tree"] for j in jobs.values()}) == 3
    RNG.shuffle(keys := list(jobs))
    blind = {uuid.uuid4().hex[:10]: k for k in keys}
    lock = dict(inputs=inputs(), jobs=jobs, blind=blind, calibration=calibration,
                time_ns=time.time_ns(), code=sha(old),
                texts={a: {k: sha(b) for k, b in docs.items()} for a, docs in files.items()})
    save(lab / "lock.json", lock)
    print("frozen", sha((lab / "lock.json").read_bytes()), flush=True)


def act(lab, key, job):
    work = lab / key
    snap = work / "snapshot"
    task = job["task"]
    names = sorted(git(snap, "ls-files").decode().splitlines())
    assert not git(snap, "status", "--porcelain")
    assert git(snap, "rev-parse", "HEAD").decode().strip() == job["commit"]

    def get(name):
        return (snap / name).read_bytes().decode()

    roles = [n for n in names if n.startswith("roles/")]
    optional = [n for n in names if n != CODE and n not in roles]
    opened = []
    if task == "schedule":
        reply = client(work, "read", menu(optional, get), P["actor"])
        opened = request(optional, reply)
    inline = roles if task == "handoff" else []
    text = prompt(task, optional, get, opened + inline)
    client(work, "solve", text, P["actor"])
    assert not git(snap, "status", "--porcelain")
    save(work / "access.json", dict(opened=opened, inline=inline,
                                  auto=[SKILL] if task == "schedule" and SKILL in optional else []))


def run(lab):
    lock = read(lab / "lock.json")
    assert lock["inputs"] == inputs()
    jobs = lock["jobs"]

    def judge(item):
        anonymous, key = item
        work = lab / anonymous
        work.mkdir(exist_ok=True)
        spec = P[jobs[key]["task"]]
        record = read(lab / key / "artifact.json")
        packet = probes.judge(spec, record)
        assert not any(i in packet for i in [*jobs, *lock["blind"], "SKILL.md", ".tmpl", "branch ", "index "])
        assert not probes.re.search(r"\b[a-f0-9]{7,64}\b", packet)
        reply = json.loads(client(work, "judge", packet, P["judge"]))
        assert set(reply) == {"J1", "J2"} and all(type(v) is int and v in (0, 1) for v in reply.values())

    with ThreadPoolExecutor(3) as pool:
        for _ in pool.map(lambda k: act(lab, k, jobs[k]), jobs):
            print("actor complete", flush=True)
        for key, job in jobs.items():
            work = lab / key
            source = (work / "snapshot" / CODE).read_bytes()
            assert sha(source) == lock["code"]
            answer = (work / "solve.out").read_bytes().decode()
            record, marks = probes.artifact(job["task"], source.decode(), P[job["task"]], answer)
            save(work / "artifact.json", record)
            save(work / "marks.json", marks)
        for _ in pool.map(judge, lock["blind"].items()):
            print("judge complete", flush=True)

    with ZipFile(lab / "evidence.zip", "w", ZIP_DEFLATED) as z:
        z.write(lab / "lock.json", "lock.json")
        for arm, docs in lock["texts"].items():
            work = lab / next(k for k in jobs if jobs[k]["arm"] == arm)
            for path in docs:
                z.write(work / "snapshot" / path, arm + "/" + path)
        z.write(work / "snapshot" / CODE, CODE)
        for key in [*jobs, *lock["blind"]]:
            for f in (lab / key).iterdir():
                if f.is_file() and f.suffix in (".json", ".audit", ".out", ".jsonl"):
                    z.write(f, key + "/" + f.name)
    shutil.copyfile(lab / "evidence.zip", HERE / "evidence.zip")


if __name__ == "__main__":
    lab = Path(sys.argv[1]).resolve()
    if lab.is_relative_to(ROOT):
        raise ValueError("Select an empty lab outside the repository")
    if not lab.exists():
        prepare(lab)
    if "--prepare" not in sys.argv:
        run(lab)
