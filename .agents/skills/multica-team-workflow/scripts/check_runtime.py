"""Installed host checks: explicit independent lanes and conservative same-machine reuse."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import sys
import tempfile
import time


# Only these reviewed commands can overlap. All remaining commands form a serial
# barrier, including the CLI, SDKs and contract generation. No arbitrary shell parsing.
FRONTEND = ["npm.cmd", "--prefix", "frontend"]
BATCH = [
    ["uv", "sync", "--project", "backend", "--python", "3.12", "--locked"],
    [*FRONTEND, "ci"],
    ["powershell", "-NoProfile", "-Command",
     "Set-Location backend; uv run --python 3.12 --locked python scripts/check_release_safety.py; exit $LASTEXITCODE"],
    [*FRONTEND, "run", "typecheck"],
    [*FRONTEND, "run", "build"],
]
TTL = 6 * 3600


DIFF_CHECK = ["git", "diff", "--cached", "--check"]


def batch_offset(repo, commands):
    if repo != "raptoravis/dokiworlds":
        return None
    if commands[:5] == BATCH:
        return 0
    if commands[:1] == [DIFF_CHECK] and commands[1:6] == BATCH:
        return 1
    return None


def supported(repo, commands):
    return batch_offset(repo, commands) is not None


def execute(commands, execute_one):
    """Keep command indices, log files and report order identical to the serial runner."""
    offset = 1 if commands[:1] == [DIFF_CHECK] else 0

    def lane(indices):
        return [execute_one(i, commands[i - 1]) for i in indices]

    prefix = lane((1,)) if offset else []
    if prefix and not prefix[0].get("passed", prefix[0].get("exit_code") == 0):
        return prefix + lane(range(2, len(commands) + 1))
    with ThreadPoolExecutor(max_workers=2) as pool:
        backend = pool.submit(copy_context().run, lane, (1 + offset, 3 + offset))
        frontend = lane((2 + offset, 4 + offset, 5 + offset))
        first = backend.result() + frontend
    return prefix + sorted(first, key=lambda row: row["index"]) + lane(range(6 + offset, len(commands) + 1))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _plain(path):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("Redirected cache input")


def _dependencies(path):
    """Fingerprint the generated install inventory, not reusable build outputs.

    DirEntry.stat avoids opening every individual file on Windows. Hash the lock,
    metadata and executable shims as well. Only the lockfile's in-tree SDK link is valid.
    """
    _plain(path)
    if not path.is_dir():
        raise ValueError("Missing dependency directory")
    inventory = []
    def scan(directory, prefix):
        with os.scandir(directory) as entries:
            for entry in entries:
                name = prefix + entry.name
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    target = path.parents[1] / "packages" / "dokiworlds-ext-sdk"
                    if (name != "dokiworlds-ext-sdk" or path.name != "node_modules"
                            or not target.is_dir() or target.resolve() != target
                            or Path(entry.path).resolve() != target):
                        raise ValueError("Unexpected dependency link")
                    lock = json.loads((path.parent / "package-lock.json").read_text(encoding="utf8"))
                    link = lock["packages"]["node_modules/dokiworlds-ext-sdk"]
                    if link.get("link") is not True or link.get("resolved") != "../packages/dokiworlds-ext-sdk":
                        raise ValueError("SDK link not declared by lockfile")
                    inventory.append((name, str(target), _file_hash(target / "package.json")))
                elif stat.S_ISDIR(info.st_mode):
                    if name not in (".cache",) and entry.name != "__pycache__":
                        scan(entry.path, name + "/")
                elif stat.S_ISREG(info.st_mode):
                    strong = name.startswith((".bin/", "Scripts/")) or name in (".package-lock.json", "pyvenv.cfg")
                    inventory.append((name, info.st_size, info.st_mode, info.st_mtime_ns, info.st_ctime_ns,
                                      _file_hash(Path(entry.path)) if strong else None))
                else:
                    raise ValueError("Unsupported dependency file")
    scan(path, "")
    if not inventory:
        raise ValueError("Empty dependency directory")
    return digest(sorted(inventory))


def _environment(root):
    tools = {}
    for candidates in (("node",), ("npm.cmd", "npm"), ("uv",), ("powershell", "pwsh"), ("python", "python3")):
        binary = next((shutil.which(name) for name in candidates if shutil.which(name)), None)
        if not binary:
            if candidates[0] == "powershell" and os.name != "nt":
                continue
            raise ValueError("Missing tool")
        tools[candidates[0]] = (binary, _file_hash(Path(binary)))
    files = {}
    for folder in (root, root / "frontend", root / "backend"):
        for p in (*folder.glob(".env*"), folder / ".npmrc", folder / ".python-version"):
            _plain(p)
            if p.is_file():
                files[str(p)] = _file_hash(p)
    for p in (Path.home() / ".npmrc", root / "frontend/package-lock.json", root / "frontend/package.json",
              root / "packages/dokiworlds-ext-sdk/package.json"):
        _plain(p)
        if p.is_file():
            files[str(p)] = _file_hash(p)
        elif p.name != ".npmrc":
            raise ValueError("Missing npm manifest")
        if p.name == "package.json":
            scripts = json.loads(p.read_text(encoding="utf8")).get("scripts", {})
            if set(scripts).intersection({"preinstall", "install", "postinstall", "prepare", "prepublish",
                                          "preprepare", "postprepare"}):
                raise ValueError("Install lifecycle requires npm ci")
    # Exclude only run-local transport identifiers. No environment values go to disk.
    env = {k: v for k, v in os.environ.items() if k not in {
        "MULTICA_TASK_ID", "MULTICA_RUN_ID", "CODEX_THREAD_ID", "MULTICA_AGENT_ID",
        "MULTICA_SESSION_ID", "MULTICA_TASK_WORK_DIR", "MULTICA_TASK_ENV_FILE", "PWD", "OLDPWD",
    }}
    return digest([platform.node(), sys.version, tools, files, env])


def _atomic(path, data):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as f:
        tmp = Path(f.name)
        json.dump(data, f)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class CheckCache:
    """Cache only validated Stage 1 runs in the install state, never in the candidate."""

    def __init__(self, home, root, identity, commands, ticket, resume_from):
        self.root = Path(root)
        # Different candidates in one issue may reuse the installed dependencies,
        # never the previous candidate's acceptance results.
        self.path = Path(home) / "verify-cache" / digest(identity[:3])
        self.commands = commands
        self.ticket = ticket
        self.resume = resume_from
        self.npm = None
        self.ready = False
        try:
            if (self.path.resolve() != self.path or self.path.is_relative_to(self.root.resolve())
                    or self.root.resolve() != self.root):
                return
            self.path.mkdir(parents=True, exist_ok=True)
            npm_cmd = next((cmd for cmd in commands if cmd == [*FRONTEND, "ci"]), None)
            if npm_cmd is None:
                npm_idx = 2 if commands[:1] == [DIFF_CHECK] else 1
                if npm_idx >= len(commands):
                    return
                npm_cmd = commands[npm_idx]
            self.npm_key = digest([identity[:3], str(root), npm_cmd, _environment(self.root)])
            self.key = digest([identity, commands, self.npm_key])
            self.ready = True
        except (OSError, ValueError, AttributeError, TypeError, IndexError):
            pass

    def _key(self, name):
        return self.npm_key if name == "npm.json" else self.key

    def _read(self, name):
        if not self.ready:
            return {}
        try:
            path = self.path / name
            _plain(path)
            obj = json.loads(path.read_text(encoding="utf8"))
            if (isinstance(obj, dict) and obj.get("key") == self._key(name)
                    and 0 <= time.time() - obj["time"] < TTL):
                return obj
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {}

    def _write(self, name, **fields):
        if self.ready:
            try:
                _atomic(self.path / name, dict(key=self._key(name), time=time.time(), **fields))
            except OSError:
                self.ready = False

    def invalidate(self, name):
        if self.ready:
            try:
                (self.path / name).unlink(missing_ok=True)
            except OSError:
                self.ready = False

    def npm_ready(self):
        rec = self._read("npm.json")
        if not rec:
            return False
        try:
            self.npm = _dependencies(self.root / "frontend/node_modules")
            return self.npm == rec.get("npm")
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            return False

    def remember_npm(self):
        if self.ready:
            try:
                self.npm = _dependencies(self.root / "frontend/node_modules")
                self._write("npm.json", npm=self.npm)
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                self.npm = None

    def record(self, rows):
        if not self.ready or not self.npm or len(rows) != len(self.commands):
            return
        try:
            if not all(row["passed"] and row["exit_code"] == 0 for row in rows):
                return
            logs = [(row["log_file"], _file_hash(Path(row["log_file"]))) for row in rows]
            self._write("checks.json", ticket=self.ticket, npm=self.npm,
                        backend=_dependencies(self.root / "backend/.venv"), logs=logs)
        except (OSError, ValueError):
            return

    def restore(self):
        if not self.resume or self.resume == self.ticket:
            return None
        obj = self._read("checks.json")
        try:
            if (not obj or obj["ticket"] != self.resume or len(obj["logs"]) != len(self.commands)
                    or not self.npm_ready() or obj["npm"] != self.npm
                    or obj["backend"] != _dependencies(self.root / "backend/.venv")):
                return None
            rows = []
            for i, (path, expected) in enumerate(obj["logs"], 1):
                if not Path(path).is_file() or _file_hash(Path(path)) != expected:
                    return None
                rows.append(dict(index=i, command=self.commands[i - 1], passed=True, exit_code=0,
                                 duration_seconds=0, log_file=path, tail=[], reused="quota_resume"))
            return rows
        except (OSError, ValueError, TypeError, KeyError):
            return None


def stage_one_cache(verifier, ctx, before, spec, commands):
    from native_verify import parse_candidate, parse_json_str
    if (ctx["stage"] != "mtw:verify:stage-1" or not before
            or Path(spec["path"]) != verifier.runtime_home / "checks.json"):
        return None
    meta, claim = ctx["meta"], ctx["claim"]
    candidate = parse_candidate(meta.get("mtw_candidate"))
    preflight = parse_json_str(meta.get("mtw_native_preflight"))
    if (not candidate or not isinstance(preflight, dict) or preflight.get("status") != "ready"
            or preflight.get("ticket") != ctx["ticket"] or preflight.get("agent") != verifier.agent_id
            or not claim.get("input") or claim["input"] != meta.get("mtw_reviewed")
            or claim["input"] != meta.get("mtw_review_input") or not claim["input"].endswith(":" + candidate["raw"])
            or any(before[key] != candidate[key] for key in ("head", "tree", "merge"))):
        return None
    resume = claim.get("resume_from")
    if not (resume and resume == meta.get("mtw_consumed") == meta.get("mtw_quota_ticket")):
        resume = None
    identity = [verifier.scope, verifier.issue_id, Path(__file__).resolve().parents[1].name,
                before["branch"], before["head"], before["tree"], claim["input"], digest(spec)]
    return CheckCache(verifier.runtime_home, ctx["worktree"], identity, commands, ctx["ticket"], resume)
