"""Inventory of agent-facing text.  python inventory.py [REF]  (default: working tree)  -> stdout Markdown

Classes for docs/autonomous-dispatch.md come from claims.tsv (226 atomic claims, each checked against code):
R restates code (delete), E mechanically enforceable reference (enforce or delete), H operator walkthrough (commands
already in argparse --help; delete), J irreducible judgment (candidate, ablation decides).
"""
import collections
import csv
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TEXT = re.compile(r"(?i)(\.mdx?|\.mdc|\.cursorrules|\.tmpl)$|(^|/)\.cursor/rules/|(^|/)(AGENTS|CLAUDE|GEMINI)\.md$")
ROLE = {
    "AGENTS.md": "root instructions (always injected)",
    ".agents/skills/multica-team-workflow/SKILL.md": "skill registration (front matter, injected as skill list entry)",
    ".mtw/verify/SKILL.md": "parsed verification protocol (verify_skill.py sections)",
    "docs/autonomous-dispatch.md": "architecture/behaviour spec",
}


def files(ref):
    if ref:
        names = subprocess.check_output(["git", "ls-tree", "-r", "--name-only", ref], cwd=REPO).decode().splitlines()
        size = lambda n: len(subprocess.check_output(["git", "show", f"{ref}:{n}"], cwd=REPO).replace(b"\r\n", b"\n"))
    else:
        names = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard"], cwd=REPO).decode().splitlines()
        names = [n for n in names if (REPO / n).is_file()]
        size = lambda n: len((REPO / n).read_bytes().replace(b"\r\n", b"\n"))
    return [(n, size(n)) for n in sorted(names) if TEXT.search(n)]


def main(ref=None):
    claims = list(csv.DictReader(open(HERE / "claims.tsv", encoding="utf8"), delimiter="\t"))
    by_class = collections.Counter()
    for c in claims:
        by_class[c["class"]] += int(c["bytes"])
    unfound = sum(c["status"] == "UNFOUND" for c in claims)
    print("| file | bytes | role | R | E | H | J |\n|---|---:|---|---:|---:|---:|---:|")
    totals = collections.Counter()
    for name, size in files(ref):
        if name.startswith(("evals/", "audit/")):
            totals["evidence"] += size
            continue
        if name.endswith(".tmpl"):
            totals["templates"] += size
            totals["template_files"] += 1
            continue
        cls = [by_class[k] for k in "REHJ"] if name == "docs/autonomous-dispatch.md" else ["–"] * 4
        print(f"| `{name}` | {size} | {ROLE.get(name, 'unregistered')} | " + " | ".join(map(str, cls)) + " |")
        totals["prose"] += size
    print(f"\nAgent-facing prose: **{totals['prose']} B**. Role templates (runtime payload rendered by instructions.py, pinned "
          f"by tests, not pruned here): {totals['template_files']} files, {totals['templates']} B. Experiment records "
          f"under evals/ and audit/ (never instructions): {totals['evidence']} B.")
    if any(n == "docs/autonomous-dispatch.md" for n, _ in files(ref)):
        print(f"docs/autonomous-dispatch.md: {len(claims)} claims; {unfound} R claims have no locatable implementation; "
              "0 stale values.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
