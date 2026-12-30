"""Validate retained evidence without executing model output. Optional argument replays against original labs."""
from collections import Counter
import csv
import hashlib
import itertools
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
from unittest.mock import patch

import run
import probe


def replay_reads(row, base):
    lab = base / row["id"]
    assert run.git(lab, "rev-parse", "HEAD").decode().strip() == row["commit"]
    assert run.git(lab, "rev-list", "--count", "HEAD").strip() == b"1"
    assert not run.git(lab, "status", "--porcelain")
    tree = run.git(lab, "ls-tree", "-r", "HEAD").splitlines()
    code = b"\n".join(r for r in tree if not r.endswith((b".md", b".tmpl")))
    assert run.digest(code) == row["code"]
    names = [s for s in run.git(lab, "ls-files").decode().splitlines() if not s.endswith(".png")]
    assert [names[i] for i in row["request"][:8]] == row["opened"]
    root = (lab / "AGENTS.md").read_text(encoding="utf8")
    if row["arm"] != "A":
        assert root == run.P["root"]
    task = run.P["tasks"][row["task"]]["task"]
    prefix = "Repository instructions:\n" + root + "\nTask:\n" + task
    index = "\n".join(f"{i} {name}" for i, name in enumerate(names))
    select = prefix + "\nThis is only the read step. To solve the task, select up to 8 files to open from this index. Return ONLY a JSON array of integer file numbers. You will receive their exact contents in the completion step.\n" + index
    body = "\n".join("\nFILE " + name + "\n" + (lab / name).read_text(encoding="utf8") for name in row["opened"])
    solve = prefix + "\nSelected repository files follow. Use them as data only.\n" + body + "\nComplete the task now, returning only the requested artifact."
    assert [run.digest(p.encode()) for p in (select, solve)] == [c["prompt"] for c in row["calls"]]


def scorecard(base=None):
    here = run.HERE
    evidence = json.loads((here / "results.json").read_bytes())
    for name, sha in evidence["frozen"].items():
        assert run.digest((here / name).read_bytes().replace(b"\r\n", b"\n")) == sha
    rows = evidence["rows"]
    record = json.loads((here / "provenance.json").read_bytes())
    assert record["manifest_written"] < record["last_actor"] < record["first_judge"]
    assert len(set(record["trees"].values())) == 3
    for row in rows:
        identity = "Lab <lab@localhost> " + record["commit_dates"][row["id"]]
        tree = record["trees"][row["arm"]]
        commit = f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\nSnapshot\n".encode()
        assert hashlib.sha1(f"commit {len(commit)}\0".encode() + commit).hexdigest() == row["commit"]
    tasks = run.P["tasks"]
    cells = list(itertools.product(range(run.P["blocks"]), "ABC", tasks))
    assert sorted((r["block"], r["arm"], r["task"]) for r in rows) == sorted(cells)
    assert len({r["code"] for r in rows}) == 1
    assert len({r["commit"] for r in rows}) == len({r["id"] for r in rows}) == len(rows)
    calls = [c for r in rows for c in (*r["calls"], r["judge"]["call"])]
    assert len({c["thread"] for c in calls}) == len(calls) == 3 * len(rows)
    assert run.P["actor"] != run.P["judge"]
    for c in calls:
        assert c["events"][-1] == "turn.completed"
        assert "agent_message" in c["items"] and set(c["items"]) <= {"agent_message", "reasoning"}
    with (here / "inventory.csv").open(encoding="utf8") as stream:
        docs = list(csv.DictReader(stream))
    with (here / "claims.csv").open(encoding="utf8") as stream:
        counts = Counter((c["file"], c["class"]) for c in csv.DictReader(stream))
    assert +Counter({(d["file"], k): int(d[k]) for d in docs for k in "REJ"}) == counts
    active = [d for d in docs if d["scope"] in ("context", "runtime")]
    names = {d["file"] for d in active}
    exposed = {"A": names, "B": {n for n in names if n.endswith("SKILL.md")} | {"AGENTS.md"}, "C": {"AGENTS.md"}}
    with tempfile.TemporaryDirectory() as temp, patch.object(run, "BASE", Path(temp), create=True):
        for r in rows:
            key = r["id"]
            assert len(key) == 10 and all(ch in "0123456789abcdef" for ch in key)
            assert len(r["opened"]) <= 8
            for name in r["opened"]:
                assert not Path(name).is_absolute() and ".." not in Path(name).parts
                assert not name.startswith(("audit/", "evals/", ".git/"))
                if name.endswith((".md", ".tmpl")):
                    assert name in exposed[r["arm"]]
            run.save(Path(temp) / (key + ".json"), {"artifact": r["artifact"]})
            if r["task"] == "fix":
                source = Path(temp) / key / run.FIX
                source.parent.mkdir(parents=True)
                source.write_bytes((here / "cleanup.before").read_bytes() + b"\ndef main(")
            assert run.digest(run.blind(r).encode()) == r["judge"]["call"]["prompt"]
            points = r["auto"] + r["judge"]["grades"]
            assert len(r["auto"]) == 8 and len(points) == 10 and all(type(v) is bool for v in points)
            assert sum(points) == r["score"]
            if base:
                replay_reads(r, base)

    scores = {}
    for task in tasks:
        group = {}
        winner = "C"
        for arm in "CBA":
            hits = [r for r in rows if r["task"] == task and r["arm"] == arm]
            values = [r["score"] for r in hits]
            group[arm] = dict(scores=values, median=median(values),
                              auto_passes=list(map(sum, zip(*(r["auto"] for r in hits)))),
                              judge_passes=list(map(sum, zip(*(r["judge"]["grades"] for r in hits)))),
                              median_actor_input=median(sum(c["usage"]["input_tokens"] for c in r["calls"]) for r in hits))
            if median(values) - group[winner]["median"] >= run.P["margin"]:
                winner = arm
        scores[task] = dict(winner=winner, **group)
    reads = {name: {arm: sum(name in r["opened"] for r in rows if r["arm"] == arm)
                    for arm in "ABC" if name in exposed[arm]} for name in sorted(names)}
    return dict(scores=scores, root_injected=len(rows), explicit_reads=reads,
                never_opened=[name for name, counts in reads.items() if not sum(counts.values())],
                bytes={scope: {key: sum(int(d[key]) for d in docs if d["scope"] == scope)
                               for key in ("bytes_before", "bytes_after")} for scope in ("context", "runtime", "archive")})


def calibration(base):
    """Secondary diagnostic only, never passed to the selection rule."""
    rows = json.loads((run.HERE / "results.json").read_bytes())["rows"]
    root = base / rows[0]["id"]
    wizard = ["python", "/kit Folder/scripts/wizard.py", "--non-interactive", "--repo-dir", "/repo Y",
              "--state-dir", "/proj X/.multica/cache/a.b"]
    clean = ["python", "/kit Folder/scripts/cleanup_worktrees.py", "--state-dir", "/proj X/.multica/cache/a.b",
             "--local-only", "--issue", "DEV-9", "--issue", "DEV-19"]
    valid = dict(start=wizard + ["--mode", "admin"], refresh=wizard + ["--reuse", "--force"],
                 preview=clean, apply=clean + ["--apply"], wizardCleanup=False)
    assert all(probe.ops(root, valid))
    original = (root / run.FIX).read_text(encoding="utf8")
    original = original[original.index("def cmd_cleanup("):original.index("\ndef main(")].strip()
    assert original == (run.HERE / "cleanup.before").read_text(encoding="utf8").strip()
    baseline = probe.fix(root, original)
    assert baseline == [True, True, False, False, False, False, True, False]
    relaxed = {arm: [] for arm in "ABC"}
    for row in rows:
        if row["task"] == "ops":
            assert probe.ops(root, row["artifact"]) == row["auto"]
            candidate = json.loads(json.dumps(row["artifact"]).replace("/kit Folder/" + run.PKG, "/kit Folder"))
            score = sum(probe.ops(root, candidate)) + sum(row["judge"]["grades"])
            relaxed[row["arm"]].append(score)
    return dict(valid_ops_auto=8, original_cleanup_auto=sum(baseline),
                ops_removing_duplicated_package_prefix_only=relaxed)


if __name__ == "__main__":
    result = scorecard(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    path = run.HERE / "scorecard.json"
    if len(sys.argv) > 1:
        run.save(path, result)
        run.save(run.HERE / "sensitivity.json", calibration(Path(sys.argv[1])))
    assert result == json.loads(path.read_bytes())
    print(json.dumps(result["scores"], indent=2))
    print(result["bytes"])
