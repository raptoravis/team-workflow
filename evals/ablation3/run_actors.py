"""Run every actor once in its own lab with a fresh, ephemeral codex session.

python run_actors.py [--jobs 6]   (reads results/key.json, writes results/runs/<id>.jsonl and <id>.meta.json)
Retries only on infrastructure failure (non-zero exit without a final message). Never for outcomes.
"""
import argparse
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS = json.loads((HERE / "tasks.json").read_bytes())
KEY = json.loads((HERE / "results" / "key.json").read_bytes())
RUNS = HERE / "results" / "runs"
REPORT = (HERE / "t2_report.json").read_text(encoding="utf8")


def prompt(task):
    return TASKS["tasks"][task]["prompt"].replace("__REPORT__", REPORT)


def run(job_id):
    job = KEY["labs"][job_id]
    lab = Path(KEY["lab_root"]) / job_id
    out, meta = RUNS / f"{job_id}.jsonl", RUNS / f"{job_id}.meta.json"
    if meta.exists():
        return
    a = TASKS["actor"]
    cmd = [shutil.which("codex"), "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
           "-s", a["sandbox"], "-c", f'approval_policy="{a["approval_policy"]}"', "-m", a["model"], "--effort", a["effort"], "--json", "-C", str(lab), "-"]
    for attempt in range(3):
        started = time.time()
        try:
            proc = subprocess.run(cmd, cwd=lab, input=prompt(job["task"]).encode("utf8"), capture_output=True,
                                  timeout=a["timeout_s"])
            stdout, code = proc.stdout, proc.returncode
        except subprocess.TimeoutExpired as exc:
            stdout, code = exc.stdout or b"", "timeout"
        events = [json.loads(line) for line in stdout.splitlines() if line.startswith(b"{")]
        final = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
                 and e["item"].get("type") == "agent_message"]
        if code == 0 and final:
            break
        print("infrastructure retry", job_id, code, flush=True)
    out.write_bytes(stdout)
    usage = next((e.get("usage") for e in reversed(events) if e.get("type") == "turn.completed"), None)
    meta.write_text(json.dumps(dict(exit=code, attempts=attempt + 1, seconds=round(time.time() - started),
                                    final=final[-1] if final else None, usage=usage), ensure_ascii=False, indent=1),
                    encoding="utf8")
    print("actor done", job_id, code, round(time.time() - started), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()
    RUNS.mkdir(parents=True, exist_ok=True)
    order = sorted(KEY["labs"], key=lambda j: (KEY["labs"][j]["block"], list(KEY["labs"]).index(j)))
    if args.only:
        order = [j for j in order if j in args.only]
    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(run, order))


if __name__ == "__main__":
    main()
