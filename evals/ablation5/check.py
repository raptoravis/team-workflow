"""Reconstruct clean trees, prompts and grading arithmetic without executing archived code."""
import contextlib
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sys
from statistics import median
from collections import Counter
from zipfile import ZipFile

import experiment as exp
import probes

HERE = Path(__file__).resolve().parent
LOCK = "c7c4b46e568fb2f7f06dded2eb3089e6e65ff9ee9a9d66793e67ce29ad95fe80"
ARCHIVE = "999b2d16c3a4ec25145c81906d488b31e4049447d48ee26a3ac1bda7d274bc94"


def oid(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).digest()


def tree(files):
    rows, folders = {}, {}
    for path, data in files.items():
        head, slash, tail = path.partition("/")
        if slash:
            folders.setdefault(head, {})[tail] = data
        else:
            rows[head] = f"100644 {head}\0".encode() + oid("blob", data)
    for name, group in folders.items():
        rows[name+"/"] = f"40000 {name}\0".encode() + tree(group)
    return oid("tree", b"".join(rows[k] for k in sorted(rows)))


def replay(z):
    def read(name):
        return json.loads(z.read(name))

    assert exp.sha(z.read("lock.json")) == LOCK
    lock = read("lock.json")
    assert lock["inputs"] == exp.inputs() and exp.P["actor"] != exp.P["judge"]
    jobs = lock["jobs"]
    assert sorted(lock["blind"].values()) == sorted(jobs)
    assert len({j["commit"] for j in jobs.values()}) == 18
    assert len({j["code"] for j in jobs.values()}) == 1
    assert len({j["tree"] for j in jobs.values()}) == 3
    assert len(z.namelist()) == len(set(z.namelist()))
    def times(stage):
        return [z.getinfo(name).date_time for name in z.namelist() if name.endswith("/"+stage+".jsonl")]

    assert z.getinfo("lock.json").date_time < min(times("read")+times("solve"))
    assert max(times("solve")) < min(times("judge"))
    assert list(map(sum, lock["calibration"])) == [3, 8]
    calls, commits = set(), {}
    files = {}
    code = z.read(exp.CODE)
    assert exp.sha(code) == lock["code"]
    for arm, texts in lock["texts"].items():
        data = {name: z.read(arm+"/"+name) for name in texts}
        assert all(path.endswith((".md", ".tmpl")) or path.startswith("roles/") for path in data)
        assert {k: exp.sha(v) for k, v in data.items()} == texts
        files[arm] = data
        commits[arm] = tree({**data, exp.CODE: code}).hex()
    assert len(files["A"]) == 30 and len(files["B"]) == 22 and not files["C"]
    assert set(files["B"]) < set(files["A"])

    def call(prefix, stage, prompt):
        name = prefix + "/" + stage
        audit = read(name+".audit")
        assert audit["thread"] not in calls
        calls.add(audit["thread"])
        assert audit["model"] == exp.P["judge" if stage == "judge" else "actor"]
        assert audit["tools"] == audit["ambient_hits"] == 0 and audit["prompt_matches"] == 1
        assert exp.sha(prompt.strip().encode()) == audit["input"]
        stream, answer = z.read(name+".jsonl"), z.read(name+".out")
        assert exp.sha(stream) == audit["events"] and exp.sha(answer) == audit["output"]
        events = [json.loads(line) for line in stream.splitlines()]
        assert events[0]["thread_id"] == audit["thread"]
        assert events[-1]["type"] == "turn.completed"
        assert events[-1]["usage"]["input_tokens"] == audit["tokens"]
        assert all(e.get("item", {}).get("type") in (None, "agent_message") for e in events)
        messages = [e["item"]["text"] for e in events if e.get("item", {}).get("type") == "agent_message"]
        assert messages[-1].strip() == answer.decode().strip()
        return answer, audit["tokens"]

    rows = []
    channels = {k: {arm: dict(opened=0, inline=0, auto=0) for arm in files if k in files[arm]}
                for k in sorted(files["A"])}
    mapping = {key: opaque for opaque, key in lock["blind"].items()}
    for key, job in jobs.items():
        arm, task, block = job["arm"], job["task"], job["block"]
        assert job["tree"] == commits[arm]
        ident = "Trial <trial@localhost> " + job["stamp"]
        commit = f"tree {job['tree']}\nauthor {ident}\ncommitter {ident}\n\nsnapshot\n"
        assert oid("commit", commit.encode()).hex() == job["commit"]

        def get(path):
            return (code if path == exp.CODE else files[arm][path]).decode()

        optional = sorted(k for k in files[arm] if not k.startswith("roles/"))
        roles = sorted(set(files[arm])-set(optional))
        tokens, opened, inline, auto = 0, [], [], []
        if task == "schedule":
            reply, tokens = call(key, "read", exp.menu(optional, get))
            opened = exp.request(optional, reply)
            if exp.SKILL in optional:
                auto = [exp.SKILL]
        else:
            inline = roles
        access = read(key+"/access.json")
        assert access == dict(opened=opened, inline=inline, auto=auto)
        for mode, names in access.items():
            for path in names:
                channels[path][arm][mode] += 1
        reply, cost = call(key, "solve", exp.prompt(task, optional, get, opened+inline))
        spec = exp.P[task]
        record, marks = read(key+"/artifact.json"), read(key+"/marks.json")
        assert all(type(m) is bool for m in marks)
        assert len(marks) == len(spec.get("items") or spec["oracle"])
        if task == "handoff":
            assert probes.artifact(task, "", spec, reply) == (record, marks)
        elif record["built"] is not None:
            current = probes.build(code.decode(), json.loads(reply))
            def clean(s):
                return probes.ast.unparse(probes.ast.parse(s)) + "\n"

            assert record["diff"] == probes.diff(clean(probes.region(code.decode())), clean(current))
            reference = [[2, "explore", "explore"]]*3 + [
                {"mon07:00": "explore", "mon11:00": "existing-only", "tue07:00": "explore"},
                [["existing-only", True]]*2, ["Asia/Singapore", ["mon", "wed"], "explore"],
                4, [False, True, "existing-only"],
            ]
            assert marks == [v == e for v, e in zip(record["built"], reference)]
        else:
            assert not any(marks)
        judge_input = probes.judge(spec, record)
        assert not any(i in judge_input for i in [*jobs, *mapping.values(), "SKILL.md", ".tmpl", "branch ", "index "])
        assert not re.search(r"\b[0-9a-f]{7,64}\b", judge_input)
        verdict, _ = call(mapping[key], "judge", judge_input)
        ratings = json.loads(verdict)
        assert set(ratings) == {"J1", "J2"} and all(type(v) is int and v in (0, 1) for v in ratings.values())
        score = sum(marks)+sum(ratings.values()) if record["built"] is not None else 0
        rows.append(dict(id=key, block=block, task=task, arm=arm, total=score, input_tokens=tokens+cost,
                         probes=sum(marks), missed=[n for n, ok in zip(spec.get("items") or spec["oracle"], marks)
                                                    if not ok], **ratings))
    assert len(calls) == 45
    summary = {}
    for task in ("schedule", "handoff"):
        winner = "C"
        group = {}
        for arm in "CBA":
            trials = [r for r in rows if r["task"] == task and r["arm"] == arm]
            assert [r["block"] for r in trials] == [1, 2, 3]
            scores = [r["total"] for r in trials]
            group[arm] = dict(scores=scores, median=median(scores), median_tokens=median(r["input_tokens"] for r in trials))
            if group[arm]["median"]-group[winner]["median"] >= exp.P["margin"]:
                winner = arm
        summary[task] = dict(cells=group, winner=winner)
    return dict(summary=summary, sessions=len(calls), rows=rows, channels=channels,
                never_opened=[k for k, by_arm in channels.items() if not k.startswith("roles/")
                              and not any(r["opened"] for r in by_arm.values())])


def check_live_roles(selected, bodies, changes):
    """Pin later role edits separately. The frozen experiment still grades its original bytes."""
    expected = {k: v for k, v in selected.items() if k.startswith("roles/")}
    assert set(bodies) == set(expected), "Rendered role inventory changed"
    for name, change in changes.items():
        assert name in expected, f"Unknown role revision: {name}"
        assert change["selected_sha256"] == expected[name], f"Stale selection: {name}"
        live = change["live_sha256"]
        assert re.fullmatch("[0-9a-f]{64}", live) and live != expected[name], name
        assert change["reason"].strip(), name
        expected[name] = live
    for name, digest in expected.items():
        assert exp.sha(bodies[name].encode()) == digest, f"Changed selected instruction: {name}"


def check_selection(z, summary):
    assert summary["schedule"]["winner"] == "C" and summary["handoff"]["winner"] == "B"
    assert not (exp.ROOT/"AGENTS.md").exists()
    with contextlib.redirect_stdout(io.StringIO()) as rendered:
        exp.render(exp.ROOT/exp.PKG)
    bodies = json.loads(rendered.getvalue())
    selected = read_lock(z)["texts"]["B"]
    check_live_roles(selected, bodies, exp.read(HERE / "live-roles.json"))
    for name, digest in selected.items():
        if not name.startswith("roles/"):
            data = (exp.ROOT/name).read_bytes().replace(b"\r\n", b"\n")
            assert exp.sha(data) == digest, f"Changed selected instruction: {name}"


def read_lock(z):
    return json.loads(z.read("lock.json"))


def check_inventory(z):
    with (HERE/"inventory.csv").open(encoding="utf8") as f:
        inventory = {r["file"]: r for r in csv.DictReader(f)}
    with (HERE/"claims.csv").open(encoding="utf8") as f:
        counts = Counter((r["file"], r["class"]) for r in csv.DictReader(f))
    assert counts == Counter({(k, c): int(r[c]) for k, r in inventory.items() for c in "REJ"})
    for name, digest in read_lock(z)["texts"]["A"].items():
        if name.startswith("roles/"):
            continue
        row = inventory[name]
        assert row["before_sha256"] == digest and int(row["before_bytes"]) == len(z.read("A/"+name))
        if row["scope"] != "human":
            current = (exp.ROOT/name).read_bytes().replace(b"\r\n", b"\n")
            assert len(current) == int(row["after_bytes"])
    with (HERE/"skill-files.csv").open(encoding="utf8") as f:
        skills = {r["file"]: r for r in csv.DictReader(f)}
    for name in inventory.keys() & skills.keys():
        for key in ("before_bytes", "after_bytes"):
            assert skills[name][key] == inventory[name][key]


if __name__ == "__main__":
    path = HERE / "scorecard.json"
    archive = HERE / "evidence.zip"
    assert exp.sha(archive.read_bytes()) == ARCHIVE
    with ZipFile(archive) as z:
        result = replay(z)
        check_selection(z, result["summary"])
        check_inventory(z)
    if "--write" in sys.argv:
        exp.save(path, result)
    assert exp.read(path) == result
    print(json.dumps(result["summary"], indent=2))
