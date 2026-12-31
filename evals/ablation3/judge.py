"""Blinded judging (2 points per run) with a separate model.  python judge.py

The judge sees only: task prompt, the two rubric questions and the artifact (T1: unified diff with Markdown hunks,
index lines and file modes stripped; T2: the answer JSON). No ids, branches, SHAs, conditions, transcripts or notes.
Runs are shuffled and given fresh opaque ids (results/blind_map.json). No tools: any tool event voids the call.
"""
import json
import random
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS = json.loads((HERE / "tasks.json").read_bytes())
RES = HERE / "results"
REPORT = (HERE / "t2_report.json").read_text(encoding="utf8")


def blind_diff(diff):
    out, skip = [], False
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            skip = bool(re.search(r"\.md\b", line))
            if not skip:
                out.append(re.sub(r"^diff --git .*? b/", "--- file: ", line))
            continue
        if skip or line.startswith(("index ", "old mode", "new mode", "similarity", "new file mode", "deleted file mode")):
            continue
        out.append(line)
    return "\n".join(out)


def artifact(job_id, task):
    if task == "T1":
        return blind_diff((RES / "artifacts" / f"{job_id}.diff").read_text(encoding="utf8"))
    return json.dumps(json.loads((RES / "artifacts" / f"{job_id}.json").read_text(encoding="utf8")),
                      ensure_ascii=False, indent=1)


def call(prompt):
    j = TASKS["judge"]
    cmd = [shutil.which("codex"), "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral", "--skip-git-repo-check",
           "-s", "read-only", "-m", j["model"], "--effort", j["effort"], "--json", "-"]
    for _ in range(3):
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(cmd, cwd=tmp, input=prompt.encode("utf8"), capture_output=True, timeout=600)
        events = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith(b"{")]
        items = [e["item"] for e in events if e.get("type") == "item.completed"]
        if proc.returncode or any(i["type"] not in ("agent_message", "reasoning") for i in items):
            continue
        text = [i["text"] for i in items if i["type"] == "agent_message"][-1]
        m = re.search(r"\{.*\}", text, re.S)
        verdict = json.loads(m.group(0))
        if isinstance(verdict.get("J1"), bool) and isinstance(verdict.get("J2"), bool):
            return verdict
    raise RuntimeError("no clean judge completion")


def main():
    key = json.loads((RES / "key.json").read_bytes())["labs"]
    blind_path = RES / "blind_map.json"
    blind = json.loads(blind_path.read_bytes()) if blind_path.exists() else {}
    todo = [j for j in key if (RES / "auto" / f"{j}.json").exists() and j not in blind.values()]
    random.SystemRandom().shuffle(todo)
    for job_id in todo:
        blind[secrets.token_hex(4)] = job_id
    blind_path.write_text(json.dumps(blind, indent=1), encoding="utf8")
    (RES / "judge").mkdir(exist_ok=True)
    for opaque, job_id in blind.items():
        target = RES / "judge" / f"{opaque}.json"
        if target.exists():
            continue
        spec = TASKS["tasks"][key[job_id]["task"]]
        task_text = spec["prompt"].replace("__REPORT__", REPORT)
        prompt = ("You are grading one anonymous submission for a software task. Do not run tools or commands. "
                  "Answer each rubric question strictly true or false based only on the material below.\n\n"
                  f"TASK GIVEN TO THE SUBMITTER:\n{task_text}\n\nRUBRIC:\n" + "\n".join(spec["judge_items"]) +
                  f"\n\nSUBMISSION ({'unified diff' if key[job_id]['task'] == 'T1' else 'answer JSON'}):\n"
                  f"{artifact(job_id, key[job_id]['task'])}\n\n"
                  'Return ONLY JSON: {"J1": true|false, "J2": true|false, "why": "<= 60 words"}')
        verdict = call(prompt)
        target.write_text(json.dumps(verdict, ensure_ascii=False, indent=1), encoding="utf8")
        print("judged", opaque, verdict["J1"], verdict["J2"], flush=True)


if __name__ == "__main__":
    main()
