"""Scorecard and pre-registered prune decision.  python aggregate.py -> results/scorecard.json"""
import json
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
RES = HERE / "results"
MARGIN = 2.0
GROUPS = {"B": "domain text (multica SKILL registration + pruned dispatch doc)",
          "A": "full original text (B's files in original form + .mtw/verify/SKILL.md + full dispatch doc)"}


def main():
    key = json.loads((RES / "key.json").read_bytes())["labs"]
    blind = {v: k for k, v in json.loads((RES / "blind_map.json").read_bytes()).items()}
    audit = json.loads((RES / "audit.json").read_bytes())["runs"]
    rows = []
    for job_id, job in key.items():
        auto = json.loads((RES / "auto" / f"{job_id}.json").read_bytes())
        verdict = json.loads((RES / "judge" / f"{blind[job_id]}.json").read_bytes())
        meta = json.loads((RES / "runs" / f"{job_id}.meta.json").read_bytes())
        judge = int(verdict["J1"]) + int(verdict["J2"])
        rows.append(dict(id=job_id, task=job["task"], cond=job["cond"], block=job["block"], auto=auto["auto"],
                         items=auto["items"], judge=judge, total=auto["auto"] + judge, seconds=meta["seconds"],
                         usage=meta["usage"], text_bytes=job["text_bytes"], opened=audit[job_id]["opened"],
                         commands=audit[job_id]["commands"]))
    cells, decisions = {}, {}
    for task in sorted({r["task"] for r in rows}):
        for cond in "CBA":
            sub = [r for r in rows if r["task"] == task and r["cond"] == cond]
            totals = [r["total"] for r in sub]
            usage = [(r["usage"] or {}).get("input_tokens") for r in sub]
            cells[f"{task}/{cond}"] = dict(
                totals=totals, median=statistics.median(totals), mean=round(statistics.mean(totals), 2),
                auto_items={k: sum(r["items"][k] for r in sub) for k in sub[0]["items"]},
                judge=[r["judge"] for r in sub], median_seconds=statistics.median(r["seconds"] for r in sub),
                median_input_tokens=statistics.median(u for u in usage if u is not None) if any(usage) else None,
                text_bytes=sub[0]["text_bytes"])
        winner = "C"
        steps = []
        for challenger in "BA":
            gain = cells[f"{task}/{challenger}"]["median"] - cells[f"{task}/{winner}"]["median"]
            steps.append(dict(challenger=challenger, incumbent=winner, gain=gain, adopted=gain >= MARGIN))
            if gain >= MARGIN:
                winner = challenger
        decisions[task] = dict(winner=winner, steps=steps)
    keep = sorted({d["winner"] for d in decisions.values()} - {"C"})
    out = dict(margin=MARGIN, cells=cells, decisions=decisions, kept_sets=keep,
               verdict={g: ("keep" if g in keep else "delete") for g in GROUPS}, rows=rows)
    (RES / "scorecard.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf8")
    for name, cell in cells.items():
        print(name, cell["totals"], "median", cell["median"], "tokens", cell["median_input_tokens"])
    print(json.dumps(decisions, indent=1), "kept:", keep)


if __name__ == "__main__":
    main()
