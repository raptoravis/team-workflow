"""Bind the project's check plan to an immutable Git tree and the host's approved commands."""
import json
import os
from pathlib import Path
import re
import subprocess

import project_policy

from checks import _relative_path, _validate_commands, _validate_scoped_commands
from qa_setup import _unique

PATH = ".mtw/checks.json"


def _git(root, *args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=root,
                                   stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=20)


def at_revision(host, root, revision, *, repository=None, branch=None):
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
    if isinstance(doc, dict) and "project" in doc:
        if (doc["project"] != project_policy.PROJECT or not project_policy.enabled(
                root, revision, repository, branch, "checks")):
            raise ValueError("Project checks are not enabled for this repository and branch")
    return bind(host, doc, platform="windows" if os.name == "nt" else "posix")


def _approved(cmd, approved):
    if cmd in approved or cmd == ["git", "diff", "--cached", "--check"]:
        return True
    # Allow file selection within an already approved test invocation. Never
    # append untrusted options to a shell, build, install or release command.
    for base in approved:
        if cmd[:len(base)] != base:
            continue
        rest = cmd[len(base):]
        if (base[0] in ("npm", "npm.cmd") and base[-1] == "test"
                and (len(base) == 2 or (len(base) == 4 and base[1] == "--prefix")) and rest[:1] == ["--"]):
            rest = rest[1:]
            suffix = r"[\w-]+(?:\.(?:spec|test))?\.[cm]?[jt]sx?"
        elif base[-2:] == ["-m", "pytest"] and base[0] in ("python", "python3", "uv"):
            suffix = r"test_[\w-]+\.py(?:::\w+)*"
        else:
            continue
        if 1 <= len(rest) <= 32 and all(re.fullmatch(r"tests/(?:[\w-]+/)*" + suffix, p) for p in rest):
            return True
    return False


def _merge_plan(host, commands, groups):
    """Combine required checks with the project selection and optional local grants."""
    base = host["commands"]
    mandatory = host.get("scoped_commands", [])
    approved = [*base, *(cmd for g in mandatory for cmd in g["commands"]), *host.get("allowed_commands", [])]
    proposed = [*commands, *(cmd for g in groups for cmd in g["commands"])]
    if len(proposed) > 256 or not all(_approved(cmd, approved) for cmd in proposed):
        raise ValueError("Project checks differ from approved host commands")
    # Keep the original order and multiplicity of every required host step.
    # For an exact match use the declared plan, including widened path filters.
    if commands == base and len(groups) == len(mandatory) and all(
            group["commands"] == old["commands"] for group, old in zip(groups, mandatory)):
        for group, old in zip(groups, mandatory):
            group["paths"] = list(dict.fromkeys(group["paths"] + old["paths"]))
        return commands, groups
    # Preserve mandatory groups even if a project omits or regroups their
    # commands. A single matching step may safely widen the original group.
    merged = [dict(paths=list(g["paths"]), commands=g["commands"]) for g in mandatory]
    additions = []
    for cmd in commands:
        if cmd in base or cmd in additions:
            continue
        # A promoted scoped command retains its prerequisite steps, in order.
        prior = next((g for g in mandatory if cmd in g["commands"]), None)
        for step in (prior["commands"] if prior else [cmd]):
            if step not in base and step not in additions:
                additions.append(step)
    merged = [g for g in merged if not all(c in additions for c in g["commands"])]
    for group in groups:
        extra = []
        for cmd in group["commands"]:
            if cmd in base or cmd in additions:
                continue
            matches = [g for g in merged if cmd in g["commands"]]
            if matches:
                for prior in matches:
                    prior["paths"] = list(dict.fromkeys(prior["paths"] + group["paths"]))
            else:
                extra.append(cmd)
        if extra:
            merged.append(dict(paths=group["paths"], commands=extra))
    return [*base, *additions], merged


def _release_gate(doc):
    gate = doc.get("release_gate")
    if "release_gate" not in doc:
        return {}
    if (not isinstance(gate, dict) or set(gate) != {"script", "worker_env", "manifest_name", "busy_workers"}
            or not isinstance(gate["script"], str)
            or not re.fullmatch(r"[a-zA-Z0-9_][\w-]*/scripts/[\w-]+\.py", gate["script"])
            or not project_policy.component(gate["manifest_name"])
            or gate["worker_env"] not in ("DOKI_GATE_WORKERS", "MTW_GATE_WORKERS")
            or type(gate["busy_workers"]) is not int or not 1 <= gate["busy_workers"] <= 4):
        raise ValueError("Invalid release gate settings")
    return dict(release_gate=gate)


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
                        diff_whitespace_check=True, policy="full-approved", **_release_gate(doc))
    _validate_commands(doc.get("commands"), PATH)
    groups = _validate_scoped_commands(doc.get("scoped_commands"), PATH)
    if doc.get("project") == project_policy.PROJECT:
        commands, groups = _merge_plan(host, doc["commands"], groups)
    else:
        # Preserve the exact-command contract of pre-manifest installations.
        approved = host.get("scoped_commands", [])
        if (doc["commands"] != host["commands"] or len(approved) != len(groups)
                or any(g["commands"] != old["commands"] for g, old in zip(groups, approved))):
            raise ValueError("Project checks differ from approved host commands")
        for group, old in zip(groups, approved):
            group["paths"] = list(dict.fromkeys(group["paths"] + old["paths"]))
        commands = doc["commands"]
    plan = dict(host, commands=commands, scoped_commands=groups, project=True, **_release_gate(doc),
                diff_whitespace_check=host.get("diff_whitespace_check", False) or doc.get("diff_whitespace_check") is True)
    lanes = doc.get("parallel", [])
    if not isinstance(lanes, list):
        raise ValueError("Invalid project lanes")
    if lanes:
        if (lanes not in (["frontend", "backend"], ["backend", "frontend"])
                or [group.get("lane") for group in doc["scoped_commands"]] != lanes):
            raise ValueError("Invalid project lanes")
        if len(groups) != len(lanes) or any(
                g["commands"] != original["commands"] for g, original in zip(groups, doc["scoped_commands"])):
            # A plan merged with additional host gates is serial by default.
            return plan
        paired = dict(zip(lanes, (g["commands"] for g in groups)))
        if not all(1 <= len(commands) <= 32 for commands in paired.values()):
            raise ValueError("Unexpected lane size")
        plan["lanes"] = paired
    if "focus" in doc:
        plan["focus"] = _focus(doc["focus"], plan.get("lanes"), host.get("allowed_commands", []))
    if "cache" in doc:
        cache = _cache(doc["cache"], plan.get("focus"))
        # The existing dependency fingerprint only proves an npm ci install.
        if plan["lanes"]["frontend"][0] in ([tool, "--prefix", plan["focus"]["frontend"]["root"], "ci"]
                                          for tool in ("npm", "npm.cmd")):
            plan["cache"] = cache
    return plan


def _focus(focus, lanes, approved=()):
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
    if be["root"] == fe["root"]:
        raise ValueError("Overlapping focused roots")
    # Lane commands were checked against the host before reaching this point.
    # A focused command may replace only a matching gate, never a setup or unrelated check.
    sync, gate = lanes["backend"][0], lanes["backend"][-1]
    backend = be.get("argv")
    legacy = (len(sync) == 7 and sync[:4] == ["uv", "sync", "--project", be["root"]]
              and sync[4] == "--python" and re.fullmatch(r"3\.\d{1,2}", sync[5]) and sync[6] == "--locked"
              and backend == ["uv", "run", "--locked", "--python", sync[5], "python", "-m", "pytest",
                              "-q", "--tb=short", "--"]
              and gate[:3] == ["powershell", "-NoProfile", "-Command"] and len(gate) == 4
              and re.fullmatch(r"Set-Location " + re.escape(be["root"]) + r"; uv run --python "
                               + re.escape(sync[5]) + r" --locked python scripts/[\w-]+\.py; exit \$LASTEXITCODE",
                               gate[3]))
    direct = (backend in approved and backend in
              ([exe, "-m", "pytest", "-q", "--"] for exe in ("python", "python3"))
              and gate == [*backend[:-1], be["root"]])
    node_backend = (be.get("runner") == "node" and backend == ["node", "--test"] and backend in approved
                    and gate == [*backend, be["root"] + "/" + be["tests"].rstrip("/")])
    if not node_backend and (be.get("runner", "pytest") != "pytest" or not (legacy or direct)):
        raise ValueError("Unsafe focused test command")
    runner, argv = fe.get("runner", "npm"), fe.get("argv")
    last = lanes["frontend"][-1]
    if runner in ("npm", "pnpm") and argv in ([tool, "test", "--"] for tool in (runner, runner + ".cmd")):
        tools = ("npm", "npm.cmd", "pnpm", "pnpm.cmd")
        prefixes = [[tool, "--prefix" if tool.startswith("npm") else "--dir", fe["root"]] for tool in tools]
        if (last in [prefix + ["run", "build"] for prefix in prefixes]
                and (argv[0] == last[0] or argv in approved)):
            return focus
    elif (runner == "node" and argv == ["node", "--test"] and argv in approved
          and last == ["node", "--test", fe["root"] + "/" + fe["tests"].rstrip("/")]):
        return focus
    raise ValueError("Unsafe focused test command")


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
    links = cache.get("workspace_links", {})
    if (not isinstance(links, dict) or len(links) > 32
            or any(not re.fullmatch(r"[a-z0-9_][a-z0-9_.-]*", name)
                   or not isinstance(target, str) or not re.fullmatch(r"[\w-]+/[\w.-]+", target)
                   or target.split("/")[-1] != name or target.split("/")[0] in (fe, be)
                   or target + "/package.json" not in manifests for name, target in links.items())):
        raise ValueError("Invalid cache workspace link")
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
