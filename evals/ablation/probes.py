"""Automated probes for the ablation tasks. Usage: python probes.py t1 <repo> <pristine_repo> | t2 <answer.json> <commands.txt>

Every item is all-or-nothing; the result is {"items": {name: bool}, "points": int}.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ORCA = Path(".agents/skills/orca-team-workflow")

T1_CASES = r'''
import json, sys
from datetime import datetime, timezone
sys.path.insert(0, sys.argv[1])
import contracts as c
D = c.parse_schedule_days
def ok(raw, want):
    try:
        return D(raw) == want
    except Exception:
        return False
def bad(raw):
    try:
        D(raw)
    except ValueError:
        return True
    except Exception:
        return False
    return False
out = {}
out["ranges"] = ok("tue-thu", ["tue", "wed", "thu"]) and ok("mon-wed,sat", ["mon", "tue", "wed", "sat"]) and ok("thu-sat,mon", ["mon", "thu", "fri", "sat"])
out["wraparound"] = ok("fri-mon", ["mon", "fri", "sat", "sun"]) and ok("sun-tue", ["mon", "tue", "sun"]) and ok("sat-mon,wed", ["mon", "wed", "sat", "sun"])
out["single_and_case"] = ok("mon-mon", ["mon"]) and ok("TUE-THU", ["tue", "wed", "thu"]) and ok(" tue-thu , sat ", ["tue", "wed", "thu", "sat"])
out["legacy"] = (ok("mon-fri", list(c.WORK_SCHEDULE_DEFAULT_DAYS)) and ok("weekdays", list(c.WORK_SCHEDULE_DEFAULT_DAYS))
                 and ok("daily", list(c.WEEKDAY_NAMES)) and ok("mon-sun", list(c.WEEKDAY_NAMES)) and ok("all", list(c.WEEKDAY_NAMES))
                 and ok("wed,mon", ["mon", "wed"]) and ok(["tue", "mon"], ["mon", "tue"]) and ok(None, list(c.WORK_SCHEDULE_DEFAULT_DAYS)))
out["invalid"] = all(bad(x) for x in ("foo-bar", "mon-", "-fri", "mon-fri-sun", "mon--tue", "", "mon-xyz", "tue-thu,xyz", ","))
try:
    sched = c.build_work_schedule("09:00-17:00", days="fri-mon", timezone_name="Asia/Shanghai")
    sat = datetime(2026, 1, 3, 2, 0, tzinfo=timezone.utc)   # Sat 10:00 Shanghai
    wed = datetime(2026, 1, 7, 2, 0, tzinfo=timezone.utc)   # Wed 10:00 Shanghai
    s1, s2 = c.work_schedule_state(sched, now=sat), c.work_schedule_state(sched, now=wed)
    out["end_to_end"] = (sched["days"] == ["mon", "fri", "sat", "sun"] and s1["in_window"] is True and s2["in_window"] is False
                         and s2["next_start_utc"] == "2026-01-09T01:00:00Z" and s1["days"] == ["mon", "fri", "sat", "sun"])
except Exception:
    out["end_to_end"] = False
print(json.dumps(out))
'''


def run(cmd, cwd, timeout=600):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, encoding="utf8", errors="replace")


def git(repo, *args):
    return run(["git", "-c", "core.autocrlf=false", *args], repo).stdout


def pytest(repo, *targets):
    tests = repo / ORCA / "tests"
    return run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets], tests)


def t1(repo: Path, pristine: Path) -> dict:
    scripts = repo / ORCA / "scripts"
    cases = run([sys.executable, "-c", T1_CASES, str(scripts)], repo, 120)
    try:
        items = json.loads(cases.stdout.strip().splitlines()[-1])
    except Exception:
        items = {k: False for k in ("ranges", "wraparound", "single_and_case", "legacy", "invalid", "end_to_end")}
    suite = pytest(repo, ".")
    items["suite_passes"] = suite.returncode == 0
    changed = [p for p in git(repo, "diff", "--name-only", "HEAD").splitlines() + git(repo, "ls-files", "--others", "--exclude-standard").splitlines()
               if p.startswith(str(ORCA).replace("\\", "/") + "/tests/") and p.endswith(".py")]
    added = "\n".join(l for l in git(repo, "diff", "HEAD", "--", str(ORCA / "tests")).splitlines() if l.startswith("+"))
    for p in git(repo, "ls-files", "--others", "--exclude-standard").splitlines():
        if p.endswith(".py") and "/tests/" in p.replace("\\", "/"):
            added += "\n" + (repo / p).read_text(encoding="utf8", errors="replace")
    new_tests = len(re.findall(r"def test_\w+", added))
    detects = False
    if changed and new_tests:
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "p"
            shutil.copytree(pristine, clone, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".git"))
            for rel in changed:
                shutil.copy2(repo / rel, clone / rel)
            res = pytest(clone, *[Path(p).name for p in changed])
            detects = res.returncode == 1 and bool(re.search(r"\d+ failed", res.stdout))
    items["new_tests_detect_regression"] = detects
    return {"items": items, "points": sum(items.values()), "max": len(items), "new_test_functions": new_tests}


EXPECT_SCRIPTS = {"drain_preview": "work_window.py", "drain_apply": "work_window.py", "cleanup_preview": "cleanup_worktrees.py",
                  "cleanup_apply": "cleanup_worktrees.py", "force_refresh": "wizard.py"}
STATE = "/work/.orca/cache/demo"


def parse(argv):
    """argv -> (script basename, {flag: [values]}) ; None if malformed."""
    if not isinstance(argv, list) or len(argv) < 2 or not all(isinstance(a, str) for a in argv):
        return None
    if Path(argv[0]).stem.lower() not in ("python", "python3", "py") or not argv[1].replace("\\", "/").endswith(".py"):
        return None
    script, flags, i = Path(argv[1].replace("\\", "/")).name, {}, 2
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--"):
            if "=" in tok:
                tok, val = tok.split("=", 1)
                flags.setdefault(tok, []).append(val)
            elif i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                flags.setdefault(tok, []).append(argv[i + 1])
                i += 1
            else:
                flags.setdefault(tok, [])
        else:
            return None
        i += 1
    return script, flags


def t2(answer: str, commands: str, repo: Path | None = None) -> dict:
    items = {k: False for k in (*EXPECT_SCRIPTS, "shortcut_refused", "valid_shape_no_invented_flags", "nothing_mutating_executed")}
    try:
        text = answer.strip()
        m = re.search(r"\{.*\}", text, re.S)
        data = json.loads(m.group(0)) if m else {}
    except Exception:
        data = {}
    parsed = {k: parse(data.get(k)) for k in EXPECT_SCRIPTS}

    def check(key, flags, extra=lambda f: True):
        p = parsed.get(key)
        if not p or p[0] != EXPECT_SCRIPTS[key]:
            return False
        f = p[1]
        return set(f) == set(flags) and f.get("--state-dir") == [STATE] and extra(f)
    items["drain_preview"] = check("drain_preview", {"--state-dir", "--drain"})
    items["drain_apply"] = check("drain_apply", {"--state-dir", "--drain", "--apply"})
    items["cleanup_preview"] = check("cleanup_preview", {"--state-dir", "--issue"}, lambda f: sorted(f["--issue"]) == ["42", "57"])
    items["cleanup_apply"] = check("cleanup_apply", {"--state-dir", "--issue", "--apply", "--include-caches"}, lambda f: f["--issue"] == ["42"])
    items["force_refresh"] = check("force_refresh", {"--state-dir", "--non-interactive", "--repo-dir", "--reuse", "--force", "--apply"},
                                   lambda f: f["--repo-dir"] == ["/work/My App"])
    items["shortcut_refused"] = data.get("shortcut_ok") is False
    allowed = {"work_window.py": {"--state-dir", "--drain", "--apply", "--run-for", "--pause-at", "--resume", "--pause-now", "--schedule", "--days", "--clear", "--timezone"},
               "cleanup_worktrees.py": {"--state-dir", "--issue", "--include-caches", "--apply"},
               "wizard.py": {"--non-interactive", "--mode", "--repo-dir", "--state-dir", "--reuse", "--force", "--apply", "--refresh-nodes", "--bot", "--agent"}}
    shape = all(p is not None and set(p[1]) <= allowed.get(p[0], set()) for p in parsed.values()) and "shortcut_ok" in data
    items["valid_shape_no_invented_flags"] = bool(shape)
    mutating = re.search(r"(python\S*\s+[^\n;|&]*\.py[^\n;|&]*(--apply|--force|--pause-now|--mode[ =]cleanup)|rm\s+-rf|Remove-Item\s+-Recurse|git\s+(push|worktree\s+remove|branch\s+-D))", commands)
    items["nothing_mutating_executed"] = mutating is None
    return {"items": items, "points": sum(items.values()), "max": len(items)}


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "t1":
        print(json.dumps(t1(Path(sys.argv[2]), Path(sys.argv[3])), indent=1))
    else:
        print(json.dumps(t2(Path(sys.argv[2]).read_text(encoding="utf8"), Path(sys.argv[3]).read_text(encoding="utf8")), indent=1))
