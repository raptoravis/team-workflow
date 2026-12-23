"""Phase 2: join automated probes with blinded judge verdicts, apply the pre-registered prune rule, write the scorecard.
python aggregate.py <work_dir> <out_dir>
"""
from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

THRESHOLD = 2.0
ORDER = ["C", "B", "A"]  # by size


def main(work, out):
    work, out = Path(work), Path(out)
    blind = json.loads((work / "blind_map.json").read_text(encoding="utf8"))
    judge = {blind[b]: json.loads(p.read_text(encoding="utf8")) for b in blind if (p := work / "judge" / f"{b}.json").is_file()}
    runs = []
    for p in sorted((work / "auto").glob("*.json")):
        r = json.loads(p.read_text(encoding="utf8"))
        j = judge.get(r["ident"], {})
        jp = int(bool(j.get("j1"))) + int(bool(j.get("j2"))) if j.get("status") == "ok" else 0
        r["judge_points"] = jp
        r["judge_status"] = j.get("status", "missing")
        r["score"] = r["probe"]["points"] + jp
        runs.append(r)
    by = defaultdict(lambda: defaultdict(list))
    for r in runs:
        by[r["task"]][r["condition"]].append(r["score"])
    decisions, winners = {}, {}
    for task, conds in by.items():
        win = "C"
        steps = []
        for cand in ORDER[1:]:
            gain = statistics.median(conds[cand]) - statistics.median(conds[win])
            steps.append({"candidate": cand, "incumbent": win, "median_gain": gain, "adopt": gain >= THRESHOLD})
            if gain >= THRESHOLD:
                win = cand
        winners[task] = win
        decisions[task] = {"scores": {c: conds[c] for c in ORDER}, "medians": {c: statistics.median(conds[c]) for c in ORDER},
                           "means": {c: round(statistics.mean(conds[c]), 2) for c in ORDER}, "steps": steps, "winner": win}
    keep = {"orca docs (SKILL.md + README.md)": any(w in ("B", "A") for w in winners.values()),
            "multica docs (SKILL.md + root README.md)": any(w == "A" for w in winners.values())}
    items = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for r in runs:
        for k, v in r["probe"].get("items", {}).items():
            items[(r["task"], k)][r["condition"]][0] += int(v)
            items[(r["task"], k)][r["condition"]][1] += 1
    usage = defaultdict(lambda: defaultdict(list))
    for r in runs:
        a = r["audit"]
        usage[r["task"]][r["condition"]].append({"ident": r["ident"], "tokens": a.get("tokens"), "tool_calls": a.get("tool_calls"), "docs_opened": a.get("docs_opened"),
                                                 "docs_present": a.get("docs_present"), "leak": a.get("leak_violation"), "outside": a.get("outside_lab_paths"),
                                                 "original": a.get("original_checkout_paths"), "models": a.get("models")})
    result = {"threshold": THRESHOLD, "decisions": decisions, "keep": keep,
              "item_pass_counts": {f"{t}.{k}": {c: f"{v[0]}/{v[1]}" for c, v in conds.items()} for (t, k), conds in sorted(items.items())},
              "usage": usage, "runs": [{k: r[k] for k in ("ident", "task", "condition", "score", "judge_points", "judge_status")} | {"probe_points": r["probe"]["points"]} for r in runs]}
    out.mkdir(parents=True, exist_ok=True)
    (out / "scorecard.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf8")
    return result


if __name__ == "__main__":
    print(json.dumps(main(*sys.argv[1:3]), ensure_ascii=False, indent=1)[:6000])
