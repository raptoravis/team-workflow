"""Bind the project's check plan to an immutable Git tree and the host's approved commands."""
import json
import os
from pathlib import Path
import re
import subprocess

from checks import _relative_path, _validate_commands, _validate_scoped_commands
from qa_setup import _unique

PATH = ".mtw/checks.json"


def _git(root, *args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=root,
                                   stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=20)


def at_revision(host, root, revision):
    """Never read a staged change to the policy to authorize the change itself."""
    if not (Path(root) / ".git").exists():
        return host
    if not isinstance(revision, str) or not re.fullmatch("[a-f0-9]{40}", revision):
        raise ValueError("Invalid checks revision")
    entry = _git(root, "ls-tree", "-l", revision, "--", PATH)
    if not entry:
        return host
    fields = entry.split()
    if fields[:2] != [b"100644", b"blob"] or int(fields[3]) > 65536:
        raise ValueError("Unsafe .mtw/checks.json")
    raw = _git(root, "cat-file", "blob", fields[2].decode("ascii"))
    doc = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
    return bind(host, doc, platform="windows" if os.name == "nt" else "posix")


def bind(host, doc, *, platform=None):
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-checks-v1"
            or host["executor"] != "host" or doc.get("executor") != "host"):
        raise ValueError("Invalid .mtw/checks.json")
    if "platform" in doc:
        if doc["platform"] not in ("windows", "posix") or doc.get("other_platforms") != "full-approved":
            raise ValueError("Invalid project checks platform")
        if platform and platform != doc["platform"]:
            # Never run Windows shell commands on a POSIX worker (or vice versa).
            # Preserve all host gates, including scoped ones, without reuse.
            from checks import select_commands_for_paths
            return dict(host, commands=select_commands_for_paths(host, None), scoped_commands=[], project=True,
                        diff_whitespace_check=True, policy="full-approved")
    _validate_commands(doc.get("commands"), PATH)
    groups = _validate_scoped_commands(doc.get("scoped_commands"), PATH)
    approved = host.get("scoped_commands", [])
    if (doc["commands"] != host["commands"] or len(approved) != len(groups)
            or any(g["commands"] != old["commands"] for g, old in zip(groups, approved))):
        raise ValueError("Project checks differ from approved host commands")
    # A repository may request additional coverage, never remove a host requirement.
    for group, old in zip(groups, approved):
        group["paths"] = list(dict.fromkeys(group["paths"] + old["paths"]))
    plan = dict(host, commands=doc["commands"], scoped_commands=groups, project=True,
                diff_whitespace_check=host.get("diff_whitespace_check", False) or doc.get("diff_whitespace_check") is True)
    lanes = doc.get("parallel", [])
    if not isinstance(lanes, list):
        raise ValueError("Invalid project lanes")
    if lanes:
        if (lanes not in (["frontend", "backend"], ["backend", "frontend"])
                or [group.get("lane") for group in doc["scoped_commands"]] != lanes):
            raise ValueError("Invalid project lanes")
        paired = dict(zip(lanes, (g["commands"] for g in groups)))
        if len(paired["backend"]) != 2 or len(paired["frontend"]) != 3:
            raise ValueError("Unexpected lane size")
        plan["lanes"] = paired
    if "focus" in doc:
        plan["focus"] = _focus(doc["focus"], plan.get("lanes"))
    if "cache" in doc:
        plan["cache"] = _cache(doc["cache"], plan.get("focus"))
    return plan


def _focus(focus, lanes):
    if not lanes or not isinstance(focus, dict):
        raise ValueError("Invalid focused checks")
    for key in ("backend", "frontend"):
        row = focus.get(key)
        if (not isinstance(row, dict) or not isinstance(row.get("root"), str)
                or not re.fullmatch(r"[a-zA-Z0-9_][\w-]*", row["root"])
                or not isinstance(row.get("sources"), list)):
            raise ValueError("Invalid focused check root")
        _paths([row.get("tests"), *row["sources"]])
    _paths(focus.get("packages"))
    be, fe = focus["backend"], focus["frontend"]
    sync = lanes["backend"][0]
    if (be["root"] == fe["root"] or len(sync) != 7 or sync[:4] != ["uv", "sync", "--project", be["root"]]
            or sync[4] != "--python" or not re.fullmatch(r"3\.\d{1,2}", sync[5]) or sync[6] != "--locked"
            or be.get("argv") != ["uv", "run", "--locked", "--python", sync[5], "python", "-m", "pytest",
                                   "-q", "--tb=short", "--"]
            or lanes["frontend"][0] != ["npm.cmd", "--prefix", fe["root"], "ci"]
            or lanes["frontend"][-1] != ["npm.cmd", "--prefix", fe["root"], "run", "build"]
            or fe.get("argv") != ["npm.cmd", "test", "--"]):
        raise ValueError("Unsafe focused test command")
    # Only the reviewed test gate may be replaced by focused pytest.
    gate = lanes["backend"][-1]
    if (gate[:3] != ["powershell", "-NoProfile", "-Command"] or len(gate) != 4
            or not re.fullmatch(r"Set-Location " + re.escape(be["root"]) + r"; uv run --python "
                                + re.escape(sync[5]) + r" --locked python scripts/[\w-]+\.py; exit \$LASTEXITCODE",
                                gate[3])):
        raise ValueError("Invalid backend release check")
    return focus


def _paths(paths):
    if (not isinstance(paths, list) or not paths
            or not all(_relative_path(p) == p and isinstance(p, str) and p.endswith("/")
                       and re.fullmatch(r"[\w/-]+", p) for p in paths)):
        raise ValueError("Invalid focused check paths")


def _cache(cache, focus):
    if not focus or not isinstance(cache, dict):
        raise ValueError("Invalid project cache")
    fe, be = focus["frontend"]["root"], focus["backend"]["root"]
    manifests = cache.get("manifests")
    if (cache.get("frontend") != fe + "/node_modules" or cache.get("backend") != be + "/.venv"
            or not isinstance(manifests, list) or not 2 <= len(manifests) <= 64
            or not all(isinstance(p, str) and _relative_path(p) == p
                       and re.fullmatch(r"(?:[\w-]+/)+package(?:-lock)?\.json", p) for p in manifests)
            or not {fe + "/package.json", fe + "/package-lock.json"} <= set(manifests)):
        raise ValueError("Invalid cache inputs")
    return cache


def parallel_indices(commands, lanes):
    """Only adjacent complete approved groups overlap. Preserve all serial barriers."""
    if not lanes:
        return None
    indices = {}
    for name, lane in lanes.items():
        if any(commands.count(cmd) != 1 for cmd in lane):
            return None
        start = commands.index(lane[0])
        if commands[start:start + len(lane)] != lane:
            return None
        indices[name] = tuple(range(start + 1, start + len(lane) + 1))
    used = sorted(indices["frontend"] + indices["backend"])
    if used != list(range(used[0], used[-1] + 1)):
        return None
    return dict(indices, prefix=tuple(range(1, used[0])), tail=tuple(range(used[-1] + 1, len(commands) + 1)))
