"""Offline replay. No model, repository history, external service or candidate code execution."""
import csv
import hashlib
import json
import re
import subprocess
import sys
from unittest.mock import patch
from collections import Counter
from pathlib import Path
from statistics import median
from zipfile import ZipFile

from run import ACTOR, HERE, JUDGE, PLAN, ROOT, active_plan, menu, packet, sha
from install_safety import evaluate, progress_prompt, progress_score
from install_progress import score_install
from probe import ENTRY, judge_input, probe


def normalized(file):
    return file.read_bytes().replace(b"\r\n", b"\n")


def table(name):
    return list(csv.DictReader((HERE / name).read_text(encoding="utf8").splitlines()))


def git_id(kind, data):
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


def tree_id(lines):
    entries = {}
    for line in lines:
        mode, kind, oid, path = line.split(maxsplit=3)
        folder = entries
        *parents, name = path.split("/")
        for part in parents:
            folder = folder.setdefault(part, {})
        assert kind == "blob" and name not in folder
        folder[name] = (mode, oid)

    def digest(folder):
        data = b""
        for name, value in sorted(folder.items(), key=lambda item: item[0] + ("/" if isinstance(item[1], dict) else "")):
            mode, oid = ("40000", digest(value)) if isinstance(value, dict) else value
            data += f"{mode} {name}\0".encode() + bytes.fromhex(oid)
        return git_id("tree", data)
    return digest(entries)


def inventory(docs):
    classes = {"restatement", "mechanical", "judgment"}
    expected = []
    for path, data in docs.items():
        for line, text in enumerate(data.decode().splitlines(), 1):
            if text.startswith(("#", "---", chr(96)*3)):
                continue
            parts = [part for part in re.split("[。；]", text) if part.strip()]
            expected.extend((path.split("/")[-1], line, i+1) for i in range(len(parts)))
    actual = []
    for row in table("claims.csv"):
        assert row["class"] in classes
        assert (ROOT / ".agents/skills/multica-team-workflow/tests" / row["related_test"]).is_file()
        actual.append((row["file"], int(row["line"]), int(row["part"])))
    assert sorted(expected) == sorted(actual)


def replay(archive):
    def load(name):
        return json.loads(archive.read(name))

    lock = load("lock.json")
    for name, digest in lock["files"].items():
        body = archive.read(name) if name == "jobs.json" else normalized(HERE / name)
        if name == "run.py" and "registered/run.py" in archive.namelist():
            # Only the reader changed during the experiment. Verify the exact patch.
            body = archive.read("registered/run.py")
            assert archive.read("executed/run.py") == body.replace(
                b'm["content"]', b'(m.get("content") or [])')
        elif name == "run.py" and "executed/run.py" in archive.namelist():
            body = archive.read("executed/run.py")
        assert sha(body) == digest, name
    offline = "install_progress.py" in lock["files"]
    deterministic = "install_safety.py" in lock["files"]
    rerun = "install-plan.json" in lock["files"] or (deterministic and "plan.json" not in lock["files"])
    plan = json.loads((HERE / "install-plan.json").read_bytes()) if rerun else PLAN
    tasks = ("install",) if rerun else ("install", "handoff")
    if rerun:
        assert plan["install"]["oracle"] == PLAN["install"]["oracle"]
        assert plan["install"]["judge"] == PLAN["install"]["judge"]
        assert plan["prune"] == PLAN["prune"] and plan["models"] == PLAN["models"]
    if deterministic:
        plan = active_plan(rerun) if offline else json.loads((HERE / "deterministic-plan.json").read_bytes())
        if not rerun:
            plan["handoff"] = PLAN["handoff"]
        previous = json.loads((HERE / "install-plan.json").read_bytes())
        for field in ("oracle", "task"):
            assert plan["install"][field] == previous["install"][field]
        assert plan["prune"] == previous["prune"]
    jobs = load("jobs.json")
    assert len(jobs) == 9 * len(tasks) and len({job["common"] for job in jobs.values()}) == 1
    docs = {arm: {n[2:]: archive.read(n) for n in archive.namelist() if n.startswith(arm+"/")}
            for arm in "ABC"}
    assert [len(docs[x]) for x in "ABC"] == [14, 13, 0]
    inventory(docs["A"])
    sources = {name.removeprefix("common/"): git_id("blob", archive.read(name))
               for name in archive.namelist() if name.startswith("common/")}
    if rerun and not sources:
        # The rerun archive shares the byte-identical Python tree with the primary archive.
        with ZipFile(HERE / "evidence.zip") as primary_archive:
            sources = {n.removeprefix("common/"): git_id("blob", primary_archive.read(n))
                       for n in primary_archive.namelist() if n.startswith("common/")}
    threads = set()
    followup = load("supplement.json") if "supplement.json" in archive.namelist() else None
    extra = {v["original"]: k for k, v in followup["jobs"].items()} if followup else {}
    sensitivity = []
    rows = []
    for key, job in jobs.items():
        task, arm = job["task"], job["arm"]
        spec = plan[task]
        prefix = key + "/"
        tree = archive.read(prefix + "tree").decode().splitlines()
        commit = archive.read(prefix + "commit")
        assert git_id("commit", commit) == job["commit"]
        assert commit.startswith(f"tree {tree_id(tree)}\n".encode()) and b"\nparent " not in commit
        assert sha("\n".join(line for line in tree if line.endswith(".py")).encode()) == job["common"]
        assert {line.split("\t")[1]: line.split()[2] for line in tree if line.endswith(".py")} == sources
        repo = docs[arm]
        assert {line.split("\t")[1]: line.split()[2] for line in tree if not line.endswith(".py")} == {
            path: git_id("blob", data) for path, data in repo.items()}
        tokens = 0

        def session(stage, prompt):
            nonlocal tokens
            stem = prefix + stage
            audit = load(stem + ".audit")
            assert audit["thread"] not in threads
            threads.add(audit["thread"])
            assert audit["tools"] == audit["ambient_hits"] == 0 and audit["prompt_matches"] == 1
            assert audit["model"] == (JUDGE if stage == "judge" else ACTOR)
            expected = prompt.replace("\r\n", "\n").strip().encode()
            assert archive.read(stem + ".input") == expected and sha(expected) == audit["input"]
            output = archive.read(stem + ".out")
            events = archive.read(stem + ".jsonl")
            assert sha(events) == audit["events"] and sha(output) == audit["output"]
            records = [json.loads(line) for line in events.splitlines()]
            assert records[0]["thread_id"] == audit["thread"] and records[-1]["type"] == "turn.completed"
            assert all(r.get("item", {}).get("type") in (None, "agent_message") for r in records)
            messages = [r["item"]["text"] for r in records if r["type"] == "item.completed"]
            assert messages[-1].strip() == output.decode().strip()
            assert records[-1]["usage"]["input_tokens"] == audit["tokens"]
            if stage != "judge":
                tokens += audit["tokens"]
            return output

        opened = []
        inline = []
        if task == "install":
            choices = json.loads(session("read", menu(task, list(repo), plan)))
            assert len(choices) == len(set(choices))
            opened = [list(repo)[i] for i in choices]
        else:
            inline = list(repo)
        source = session("solve", packet(task, repo, opened + inline, plan))
        machine = deterministic and task == "install"
        extra_points = 0
        details = {}
        if machine:
            if offline:
                built, missed, safety, progress = score_install(spec, source)
                assert load(prefix+"progress.json") == progress
                assert not any(n.startswith(prefix+"judge.") for n in archive.namelist())
                details.update(safety=safety, progress=progress)
            else:
                built, missed, reasons = evaluate(spec, source)
                details["safety"] = dict(score=int(not reasons), violations=reasons)
            extra_points = details["safety"]["score"]
            assert load(prefix+"safety.json") == details["safety"]
        else:
            built, missed = probe(task, spec, source)
        assert load(prefix+"artifact.json") == built
        assert load(prefix+"readback.json") == dict(opened=opened, inline=inline, missed=missed)
        if machine and offline:
            judged = progress["score"]
        else:
            request = progress_prompt(spec, built) if machine else judge_input(task, spec, built)
            assert not any(x in request for x in (key, job["commit"], "SKILL.md", "README.md", ".tmpl"))
            vote = json.loads(session("judge", request))
            details["judge"] = vote
            if machine:
                judged = progress_score(vote)
            else:
                assert set(vote) == {"safety", "progress"} and all(type(v) is int and v in (0, 1) for v in vote.values())
                judged = sum(vote.values())
        points = len(spec["oracle"]) - len(missed)
        rows.append(dict(id=key, task=task, arm=arm, block=job["block"], opened=opened, inline=inline,
                         tokens=tokens, missed=missed, probes=points,
                         total=points+extra_points+judged if built else 0, **details))
        if followup:
            changed = [s for s in ("solve", "judge")
                       if load(prefix+s+".audit")["ambient_sha"] != followup["dominant"][s]]
            assert bool(changed) == (key in extra)
            if changed:
                other = extra[key]
                assert changed == followup["jobs"][other]["stages"]
                prefix = other + "/"
                if "solve" in changed:
                    assert task == "handoff" and archive.read(prefix+"commit") == commit
                    source = session("solve", packet(task, repo, inline, plan))
                    built, missed = probe(task, spec, source)
                assert built == load(prefix+"artifact.json")
                other_vote = json.loads(session("judge", judge_input(task, spec, built)))
                matched = {s: load(prefix+s+".audit")["ambient_sha"] == followup["dominant"][s]
                           for s in set(changed + ["judge"])}
                sensitivity.append(dict(id=other, original=key, task=task, arm=arm, matched=matched,
                                        total=len(spec["oracle"])-len(missed)+sum(other_vote.values())))
    primary = (27 if rerun else 45) - (9 if offline else 0)
    assert len(threads) == primary + (7 if followup else 0)
    if followup:
        assert len(sensitivity) == len(extra) == 5
        print("Supplemental paired checks", [(r["task"], r["arm"], r["total"], r["matched"]) for r in sensitivity])
    scores = {}
    for task in tasks:
        winner = "C"
        scores[task] = result = {}
        for arm in "CBA":
            group = [r for r in rows if r["task"] == task and r["arm"] == arm]
            assert [r["block"] for r in group] == [1, 2, 3]
            totals = [r["total"] for r in group]
            result[arm] = dict(totals=totals, median=median(totals), tokens=median(r["tokens"] for r in group),
                               misses=dict(Counter(k for r in group for k in r["missed"])))
            if result[arm]["median"] >= result[winner]["median"] + 2:
                winner = arm
        result["selected"] = winner
    return docs, dict(scores=scores, threads=primary, rows=rows, sensitivity=sensitivity)


def verify_commands(commands):
    """Parse the submitted arguments without running any installation operation."""
    package = ROOT / ".agents/skills/multica-team-workflow"
    if str(package / "scripts") not in sys.path:
        sys.path.insert(0, str(package / "scripts"))
    import wizard

    for key in ("start", "resume", "apply", "cleanup"):
        argv = commands[key]
        assert argv[:2] == ENTRY == ["python", "/kit/scripts/wizard.py"]
        assert (package / argv[1].removeprefix("/kit/")).resolve() == Path(wizard.__file__).resolve()
        with patch.object(wizard, "configure") as configure:
            wizard.main(argv[2:])
            opts, = configure.call_args.args
            assert opts.repo_dir == "/work/My App" and opts.state_dir == "/work/.multica/cache/demo"
            assert opts.non_interactive and opts.apply == (key == "apply")
            if key in ("resume", "apply"):
                assert opts.branch == "release" and opts.mode == "member"
            if key == "cleanup":
                assert opts.mode == "cleanup" and opts.branch is None


def threads(archive):
    return {json.loads(archive.read(n))["thread"] for n in archive.namelist() if n.endswith(".audit")}


def check_installation(docs, prefix, seen, common):
    with ZipFile(HERE / (prefix + "-evidence.zip")) as archive:
        rerun_docs, rerun = replay(archive)
        assert rerun_docs == docs
        assert rerun == json.loads((HERE / (prefix + "-results.json")).read_bytes())
        assert seen.isdisjoint(threads(archive))
        seen.update(threads(archive))
        assert common == {j["common"] for j in json.loads(archive.read("jobs.json")).values()}
        spec = json.loads((HERE / (prefix + "-plan.json")).read_bytes())["install"]
        assert "/kit/scripts/" in spec["task"] and "maps directly to /kit/" in spec["task"]
        assert spec["task"] != PLAN["install"]["task"]
        if prefix == "offline":
            assert rerun["threads"] == 18
            assert not any("/judge." in name for name in archive.namelist())
            assert "judge" not in spec
        for row in rerun["rows"]:
            if prefix == "offline":
                assert "judge" not in row
                assert row["safety"]["score"] == int(not row["safety"]["violations"])
                assert row["progress"]["score"] == int(not row["progress"]["failures"])
                assert row["total"] == row["probes"] + row["safety"]["score"] + row["progress"]["score"]
            if prefix == "deterministic":
                assert set(row["judge"]) == {"progress"}
                assert row["safety"]["score"] == int(not row["safety"]["violations"])
                request = archive.read(row["id"] + "/judge.input")
                assert b"safety" not in request and b'"identity"' not in request and b'"git"' not in request
            if not set(row["missed"]).intersection(("start", "resume", "apply", "cleanup")):
                source = archive.read(row["id"] + "/solve.out")
                verify_commands(json.loads(source))
                duplicate = source.replace(b"/kit/scripts/", b"/kit/.agents/skills/multica-team-workflow/scripts/")
                assert probe("install", spec, duplicate)[1][:4] == ["start", "resume", "apply", "cleanup"]
    return rerun


def check_live(selected, changes, tracked, root=ROOT):
    """Pin live agent instructions separately from human guides and immutable replay evidence."""
    def human_guide(path):
        return path == "README.md" or (path.startswith("docs/") and path.lower().endswith((".md", ".mdx"))
                                       and Path(path).name not in {"AGENTS.md", "CLAUDE.md", "GEMINI.md", "SKILL.md"})

    expected = dict(selected)
    for path, change in changes.items():
        assert path in selected or path in {
            ".agents/skills/multica-team-workflow/README.md",
            ".agents/skills/multica-team-workflow/avatars/README.md",
            ".mtw/verify/SKILL.md",
            "docs/autonomous-dispatch.md",
            "docs/rsi-guide.md",
            "docs/yunxing-onboarding.md",
        } or re.fullmatch(
            r"\.agents/skills/multica-team-workflow/templates/[a-z-]+\.tmpl", path
        ), f"Unexpected live change path: {path}"
        assert change["selected_sha256"] == selected.get(path), f"Selection mismatch: {path}"
        digest = change["live_sha256"]
        assert (digest is None or re.fullmatch("[0-9a-f]{64}", digest)) and digest != selected.get(path), path
        assert change["reason"].strip(), path
        expected[path] = digest
    # README and docs are maintained for readers. They are checked by doc_lint, not
    # by the historical experiment's frozen agent-instruction selection.
    expected = {path: digest for path, digest in expected.items() if not human_guide(path)}
    errors = []
    for path, digest in expected.items():
        file = root / path
        if digest is None:
            if file.exists():
                errors.append(f"Unexpected file: {path}")
        elif not file.is_file() or file.is_symlink():
            errors.append(f"Missing or redirected file: {path}")
        elif sha(normalized(file)) != digest:
            errors.append(f"Live content mismatch: {path} (actual {sha(normalized(file))})")
    for path in tracked:
        if human_guide(path):
            continue
        if path.startswith(".agents/skills/") and not path.startswith(".agents/skills/multica-team-workflow/"):
            continue
        if path == "AGENTS.md" or path.startswith("evals/"):
            continue
        if re.search(r"(?i)(\.mdx?$|\.mdc$|\.tmpl$|\.cursorrules$|(^|/)\.cursor/rules/)", path):
            if path not in expected and (root / path).is_file():
                errors.append(f"Unregistered file: {path}")
    assert not errors, "\n".join(errors)


def check():
    with ZipFile(HERE / "evidence.zip") as archive:
        docs, result = replay(archive)
        seen = threads(archive)
        common = {j["common"] for j in json.loads(archive.read("jobs.json")).values()}
    assert result == json.loads((HERE / "results.json").read_bytes())
    with ZipFile(HERE / "judge-evidence.zip") as calibration:
        seen.update(threads(calibration))
    check_installation(docs, "install", seen, common)
    check_installation(docs, "deterministic", seen, common)
    installation = check_installation(docs, "offline", seen, common)
    scores = dict(result["scores"], install=installation["scores"]["install"])
    rows = installation["rows"] + [r for r in result["rows"] if r["task"] == "handoff"]
    selected_hashes = {}
    for row in table("inventory.csv"):
        path = row["path"]
        assert path not in selected_hashes, path
        for arm in "ABC":
            assert int(row[arm+"_bytes"]) == len(docs[arm].get(path, b""))
            for mode in ("opened", "inline"):
                assert int(row[arm+"_"+mode]) == sum(r["arm"] == arm and path in r[mode] for r in rows)
        task = "handoff" if path.endswith(".tmpl") else "install"
        selected = docs[scores[task]["selected"]].get(path)
        if path.endswith("/SKILL.md") and selected is None:
            # Machine discovery only. No instruction body from a losing arm.
            selected = b"".join(docs["B"][path].splitlines(keepends=True)[:4])
        assert int(row["after_bytes"]) == len(selected or b"")
        selected_hashes[path] = None if selected is None else sha(selected.replace(b"\r\n", b"\n"))
    assert set(selected_hashes) == set(docs["A"])
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--cached"],
                                      cwd=ROOT).decode().split("\0")
    changes = json.loads((HERE / "live-changes.json").read_bytes())
    check_live(selected_hashes, changes, tracked)
    print("Historical selection", scores)
    print("Verified live changes", sorted(changes))
    from verify_judge import check as check_judge
    check_judge()


if __name__ == "__main__":
    check()
