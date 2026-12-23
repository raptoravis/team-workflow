"""Workflow script. Args: {"work": <dir with packets/ and judge_order.json>, "model": "pro"}.
One fresh judge per packet; judges see only the packet (task, questions, diff/answer)."""
import json
from pathlib import Path

work = Path(args["work"])
order = json.loads((work / "judge_order.json").read_text(encoding="utf8"))
(work / "judge").mkdir(exist_ok=True)
SCHEMA = {"type": "object", "properties": {"j1": {"type": "boolean"}, "j2": {"type": "boolean"}, "reason": {"type": "string"}},
          "required": ["j1", "j2", "reason"]}


async def judge(bid):
    packet = json.loads((work / "packets" / f"{bid}.json").read_text(encoding="utf8"))
    prompt = ("You are a strict, impartial reviewer. Do not use tools. Below is a task given to a developer, two yes/no questions about the result, "
              "and the result itself (" + packet["material"]["kind"] + "). Answer each question true/false on the evidence shown only; "
              "give a one-sentence reason. Be strict: answer true only if clearly satisfied.\n\n=== TASK ===\n" + packet["task"]
              + "\n\n=== QUESTIONS ===\n" + "\n".join(packet["questions"]) + "\n\n=== RESULT ===\n" + packet["material"]["content"])
    try:
        verdict = await agent(prompt, schema=SCHEMA, role=f"Judge {bid}", model=args.get("model", "pro"))
        out = {"blind_id": bid, "status": "ok", **verdict}
    except Exception as exc:
        out = {"blind_id": bid, "status": "error", "error": repr(exc)}
    (work / "judge" / f"{bid}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf8")
    return out["status"]


for i in range(0, len(order), 6):
    chunk = order[i:i + 6]
    statuses = await parallel(chunk, lambda b: judge(b))
    log(dict(zip(chunk, statuses)))
