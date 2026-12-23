"""Workflow script (run with run_workflow). Args: {"key": <key.json>, "out": <dir>, "tasks": <tasks.json>, "agents_md": <AGENTS.md>, "blocks": [[ident,...],...], "model": "inherit"}
Runs each lab's actor in a fresh agent, blocks sequentially, labs inside a block concurrently. Writes <out>/<ident>.json.
"""
import json
from pathlib import Path

cfg = args
key = json.loads(Path(cfg["key"]).read_text(encoding="utf8"))["labs"]
tasks = json.loads(Path(cfg["tasks"]).read_text(encoding="utf8"))
agents_md = Path(cfg["agents_md"]).read_text(encoding="utf8").strip()
out = Path(cfg["out"])
out.mkdir(parents=True, exist_ok=True)


def prompt(ident):
    lab = key[ident]
    head = tasks["preamble"].replace("{REPO}", lab["path"]).replace("{AGENTS}", agents_md)
    return head + tasks[lab["task"]].replace("{REPO}", lab["path"])


async def run(ident):
    a = agent(prompt(ident), schema={"type": "string"}, role=f"Run {ident}", model=cfg.get("model", "inherit"))
    record = {"ident": ident}
    try:
        record["answer"] = await a
        record["status"] = "ok"
    except Exception as exc:  # infrastructure failure is recorded, never silently retried
        record["status"] = "error"
        record["error"] = repr(exc)
    record["conversation_id"] = a.conversation_id
    (out / f"{ident}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf8")
    return record["status"]


for number, block in enumerate(cfg["blocks"], 1):
    phase(f"block {number}")
    statuses = await parallel(block, lambda ident: run(ident))
    log(f"block {number}: {dict(zip(block, statuses))}")
