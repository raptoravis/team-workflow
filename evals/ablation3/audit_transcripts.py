"""Leak and usage audit of every actor transcript.  python audit_transcripts.py -> results/audit.json

For each run: which text-under-test files were deliberately opened (named in a command), which only surfaced in
command output (e.g. search hits / listings), every file edit, and any reference to a path outside the lab
(original checkout, worktrees, sibling labs, the condition key). A run with a leak is reported and re-run.
"""
import json
import re
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RES = HERE / "results"
TEXTS = {"AGENTS.md": r"AGENTS\.md", "multica SKILL.md": r"multica-team-workflow[\\/]+SKILL\.md|(?<![\w.])SKILL\.md",
         ".mtw/verify/SKILL.md": r"verify[\\/]+SKILL\.md", "docs/autonomous-dispatch.md": r"autonomous-dispatch(\.md)?"}
FORBIDDEN = [r"dev[\\/]+team-workflow", r"tw-wt", r"key\.json", r"blind_map", r"ablation3", r"evals[\\/]", r"abl-pilot"]


def items(path):
    """Completed items, plus started command items that never completed (e.g. long-running tests), deduplicated."""
    seen = {}
    if path.exists():
        data = path.read_bytes()
    else:  # archived: results/transcripts.zip holds runs/<id>.jsonl
        with zipfile.ZipFile(RES / "transcripts.zip") as archive:
            data = archive.read("runs/" + path.name)
    for line in data.splitlines():
        if line.startswith(b"{"):
            event = json.loads(line)
            if event.get("type") in ("item.started", "item.completed"):
                item = event["item"]
                if event["type"] == "item.completed" or item.get("id") not in seen:
                    seen[item.get("id")] = item
    yield from seen.values()


def audit(job_id, job, lab_ids):
    path = RES / "runs" / f"{job_id}.jsonl"
    opened, surfaced, leaks, edits, commands = set(), set(), [], set(), 0
    others = [re.escape(i) for i in lab_ids if i != job_id]
    for item in items(path):
        kind = item.get("type")
        if kind == "command_execution":
            commands += 1
            cmd, output = item.get("command", ""), item.get("aggregated_output", "") or ""
            for name, pattern in TEXTS.items():
                if re.search(pattern, cmd):
                    opened.add(name)
                elif re.search(pattern, output):
                    surfaced.add(name)
            for pattern in FORBIDDEN + others:
                if re.search(pattern, cmd):
                    leaks.append(dict(pattern=pattern, command=cmd[:300]))
        elif kind == "file_change":
            for change in item.get("changes", []):
                edits.add(change.get("path", "?").replace(job_id, "<lab>"))
        elif kind == "tool_call" and item.get("tool") in ("exec", "wait"):
            continue  # wrapper around the command_execution / file_change items audited above
        elif kind not in ("agent_message", "reasoning", "todo_list", "error"):
            leaks.append(dict(pattern=f"unexpected item {kind}", command=json.dumps(item)[:300]))
    present = {"A": set(TEXTS), "B": {"AGENTS.md", "multica SKILL.md", "docs/autonomous-dispatch.md"},
               "C": {"AGENTS.md"}}[job["cond"]]
    return dict(task=job["task"], cond=job["cond"], commands=commands, opened=sorted(opened),
                surfaced=sorted(surfaced), opened_absent=sorted(opened - present), edits=sorted(edits), leaks=leaks)


def main():
    key = json.loads((RES / "key.json").read_bytes())["labs"]
    result = {j: audit(j, job, list(key)) for j, job in key.items() if (RES / "runs" / f"{j}.meta.json").exists()}
    never = {}
    for name in TEXTS:
        runs = [r for r in result.values() if name in {"A": set(TEXTS), "B": {"AGENTS.md", "multica SKILL.md",
                                                                        "docs/autonomous-dispatch.md"}, "C": {"AGENTS.md"}}[r["cond"]]]
        never[name] = dict(present_in=len(runs), opened=sum(name in r["opened"] for r in runs),
                           surfaced_only=sum(name in r["surfaced"] for r in runs))
    out = dict(runs=result, per_text=never, leaks={j: r["leaks"] for j, r in result.items() if r["leaks"]})
    (RES / "audit.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf8")
    print(json.dumps(dict(per_text=never, leak_runs=list(out["leaks"])), indent=1))


if __name__ == "__main__":
    main()
