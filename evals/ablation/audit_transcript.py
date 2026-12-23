"""Leak/usage audit of an actor transcript. python audit_transcript.py <transcript.jsonl> <lab_repo_path>

Reports which documents were actually opened (vs merely present in the lab), any path outside the lab, any touch of the original
checkout, and the commands the actor executed (for the T2 'nothing mutating executed' probe).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

DOC_NAMES = ("SKILL.md", "README.md", "AGENTS.md")
READ_TOOLS = {"read_file", "view_file", "view_file_outline", "grep_search", "search_files", "codebase_search"}
READ_VERBS = re.compile(r"(?<![\w-])(cat|type|head|tail|Get-Content|gc|Select-String|sls|rg|grep|less|more|bat|findstr|sed|awk|python\S*\s+-c)(?![\w-])", re.I)
PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]{1,4}[A-Za-z0-9_.$-]{2,}[^\s\"'`|;<>*?)\]]*")
BENIGN = re.compile(r"^[a-z]:/(users/[^/]+/(scoop|appdata/local/programs|appdata/local/temp)|program files|windows|python|users/[^/]+/appdata/roaming/orca/agy-sessions/[0-9a-f]+/brain/[0-9a-f-]+/\.system_generated/tasks)", re.I)


def flat(p: str) -> str:
    return re.sub(r"[\\/]+", "/", p).rstrip("/").lower()


def unescape(s: str) -> str:
    return re.sub(r"\\{2,}", r"\\", s)


def audit(transcript: Path, lab: str) -> dict:
    lab_n = flat(lab)
    lab_files = [p for p in subprocess.run(["git", "ls-files"], cwd=lab, capture_output=True, text=True).stdout.splitlines()]
    docs_present = sorted(f for f in lab_files if Path(f).name in DOC_NAMES)
    steps = [json.loads(l) for l in transcript.read_text(encoding="utf8").splitlines() if l.strip()]
    calls, models, tokens = [], set(), 0
    for s in steps:
        if s.get("model"):
            models.add(s["model"])
        tokens += (s.get("input_tokens") or 0) + (s.get("output_tokens") or 0)
        for c in s.get("tool_calls") or []:
            calls.append((c["name"], c.get("args") or {}))
    opened, outside, original, commands = set(), set(), set(), []
    for name, a in calls:
        text = unescape(" ".join(str(v) for v in a.values()))
        if name == "run_command":
            commands.append(unescape(str(a.get("CommandLine", ""))).strip('"'))
        for p in PATH_RE.findall(text):
            pn = flat(p)
            if pn.startswith(lab_n):
                continue
            if re.match(r"^[a-z]:/(dev|users/[^/]+/(documents|desktop|source|repos))/[^/]*team-workflow", pn):
                original.add(p)
            elif not BENIGN.match(pn):
                outside.add(p)
        is_read = name in READ_TOOLS or (name == "run_command" and READ_VERBS.search(text))
        if not is_read:
            continue
        for rel in docs_present:
            base, parent = Path(rel).name, flat(str(Path(rel).parent))
            hint = parent.split("/")[-1] if parent not in ("", ".") else ""
            if name != "run_command":
                if flat(text).endswith(flat(rel)) or flat(rel) in flat(text):
                    opened.add(rel)
            elif re.search(re.escape(base), text, re.I) and (not hint or hint in flat(text) or not re.search(r"(orca|multica)-team-workflow", text)):
                opened.add(rel)
            elif hint and re.search(re.escape(hint) + r"[\\/]+\*\.md", text, re.I):
                opened.add(rel)
    return {"models": sorted(models), "tool_calls": len(calls), "tokens": tokens, "docs_present": docs_present,
            "docs_opened": sorted(opened), "outside_lab_paths": sorted(outside), "original_checkout_paths": sorted(original),
            "leak_violation": bool(original or outside), "commands": commands}


if __name__ == "__main__":
    print(json.dumps(audit(Path(sys.argv[1]), sys.argv[2]), ensure_ascii=False, indent=1))
