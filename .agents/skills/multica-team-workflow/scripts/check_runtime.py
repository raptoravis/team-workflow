"""Installed host checks: explicit independent lanes and conservative same-machine reuse."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import sys
import tempfile
import time

from project_policy import LIVE_DOKI


# Only reviewed commands can overlap in legacy installations without a manifest.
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
NPM_CI = [*FRONTEND, "ci"]
BACKEND_LANE = [BATCH[0], BATCH[2]]
FRONTEND_LANE = [BATCH[1], BATCH[3], BATCH[4]]


_GATE = ContextVar("release_gate", default=None)


@contextmanager
def gate_policy(spec):
    """Keep the approved base policy local to one check, including parallel lanes."""
    token = _GATE.set(spec.get("release_gate") if spec else None)
    try:
        yield
    finally:
        _GATE.reset(token)


def _release_gate_command(command, relative):
    if not command:
        return False
    folder, script = relative.split("/", 1)
    folder, script = re.escape(folder), re.escape(script)
    match = r"(?:\./)?(?:" + folder + "/)?" + script
    exe = Path(command[0]).name
    if exe in {"python", "python3", "python3.12", "uv"}:
        return len(command) > 1 and bool(re.fullmatch(match, command[-1]))
    if exe in {"sh", "bash", "zsh"} and len(command) == 3 and command[1] in ("-c", "-lc"):
        return bool(re.fullmatch(
            r"(?:cd " + folder + r" && )?(?:uv run (?:[a-z0-9./-]+ )*)?(?:\.venv/bin/)?python(?:3(?:\.12)?)? " + match,
            command[2]))
    return (command[:3] == ["powershell", "-NoProfile", "-Command"] and len(command) == 4
            and bool(re.fullmatch(r"Set-Location " + folder + r"; uv run --python 3\.\d+ --locked python "
                                  + script + r"; exit \$LASTEXITCODE", command[3])))


def check_environment(command, root=None):
    # Legacy host plans predate release_gate. Never infer worker settings from a ticket.
    gate = _GATE.get() or dict(manifest_name="verify-dokiworlds", script="backend/scripts/check_release_safety.py",
                               worker_env="DOKI_GATE_WORKERS", busy_workers=2)
    if not _release_gate_command(command, gate["script"]):
        return None
    key = gate["worker_env"]
    default = dict(os.environ, PYTHONUTF8="1") if command[0] == "powershell" else None
    if not root or key in os.environ or not hasattr(os, "getloadavg"):
        return default
    try:
        cores = os.cpu_count()
        if not cores or cores < 4 or os.getloadavg()[0] < 2 * cores:
            return default
        repo = Path(root).resolve()
        if repo.name == gate["script"].split("/")[0]:
            repo = repo.parent
        manifest = repo / ".mtw/verify/manifest.json"
        script = repo / gate["script"]
        if not all(p.is_file() and p.resolve() == p and p.stat().st_size < 65536 for p in (script, manifest)):
            return default
        spec = json.loads(manifest.read_bytes())
        if (isinstance(spec, dict) and spec.get("name") == gate["manifest_name"]
                and spec.get("format") == "mtw-verify-skill-v1" and key.encode() in script.read_bytes()):
            return dict(os.environ, PYTHONUTF8="1", **{key: str(gate["busy_workers"])})
    except (AttributeError, ValueError, OSError, RuntimeError):
        pass
    return default


def parallel_plan(repo, commands):
    if repo != LIVE_DOKI[0].removeprefix("github.com/"):
        return None
    prefix = (1,) if commands[:1] == [DIFF_CHECK] else ()
    start = len(prefix) + 1
    indices = {}
    for target in (*BACKEND_LANE, *FRONTEND_LANE):
        matches = [i for i in range(start, len(commands) + 1) if commands[i - 1] == target]
        if len(matches) != 1:
            return None
        indices[tuple(target)] = matches[0]
    backend = tuple(indices[tuple(cmd)] for cmd in BACKEND_LANE)
    frontend = tuple(indices[tuple(cmd)] for cmd in FRONTEND_LANE)
    if not (backend[0] < backend[1] and frontend[0] < frontend[1] < frontend[2]):
        return None
    used = set(prefix) | set(backend) | set(frontend)
    tail = tuple(i for i in range(1, len(commands) + 1) if i not in used)
    # Only the known package tests can move behind both lanes. An unknown
    # command in the middle may be a mandatory setup step for a later check.
    for idx in tail:
        cmd = commands[idx - 1]
        if idx < max(used) and cmd not in (["npm.cmd", "--prefix", "packages/doki-cli", "test"],
                                           ["npm.cmd", "--prefix", "packages/dokiworlds-app-sdk", "test"]):
            return None
    return dict(prefix=prefix, backend=backend, frontend=frontend, tail=tail)


def supported(repo, commands):
    return parallel_plan(repo, commands) is not None


def execute(commands, execute_one, *, stop_on_failure=False, plan=None):
    """Keep command indices, log files and report order identical to the serial runner."""
    if plan is None:
        plan = parallel_plan(LIVE_DOKI[0].removeprefix("github.com/"), commands)
    if not plan:
        rows = []
        for i, cmd in enumerate(commands, 1):
            row = execute_one(i, cmd)
            rows.append(row)
            if row.get("retryable_setup") or (stop_on_failure and not row.get("passed", row.get("exit_code") == 0)):
                break
        return rows

    def _ok(row):
        return bool(row.get("passed", row.get("exit_code") == 0))

    def lane(indices):
        out = []
        for i in indices:
            row = execute_one(i, commands[i - 1])
            out.append(row)
            if row.get("retryable_setup") or (stop_on_failure and not _ok(row)):
                break
        return out

    prefix = lane(plan["prefix"]) if plan["prefix"] else []
    if any(not _ok(row) for row in prefix):
        if stop_on_failure or any(row.get("retryable_setup") for row in prefix):
            return prefix
        return prefix + lane(range(len(prefix) + 1, len(commands) + 1))
    with ThreadPoolExecutor(max_workers=2) as pool:
        backend = pool.submit(copy_context().run, lane, plan["backend"])
        frontend = lane(plan["frontend"])
        first = backend.result() + frontend
    if any(r.get("retryable_setup") for r in first) or (stop_on_failure and not all(_ok(r) for r in first)):
        return sorted(prefix + first, key=lambda row: row["index"])
    tail = lane(plan["tail"])
    return sorted(prefix + first + tail, key=lambda row: row["index"])


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def log_tail(path, *, lines=20, limit=65536):
    """Read a bounded suffix, dropping a clipped first line even if it contains a credential."""
    with Path(path).open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - limit))
        raw = stream.read(limit)
    if size > limit:
        raw = raw.partition(b"\n")[2]
    return "\n".join(raw.decode("utf-8", errors="replace").splitlines()[-lines:])


def transient_install(command, log):
    """Only classify the two known installers. A test failure is never an install outage."""
    if command not in (NPM_CI, BATCH[0]):
        return False
    try:
        path = Path(log)
        if not path.is_file() or path.resolve() != path.absolute():
            return False
        detail = log_tail(path, lines=100)
    except (OSError, ValueError, RuntimeError):
        return False
    if re.search(r"(?i)\b(?:401|403|404|EACCES|EPERM|EINTEGRITY|EUSAGE|ERESOLVE|ELOCKVERIFY|ELIFECYCLE|"
                 r"ENOSPC|certificate|checksum|unauthorized|forbidden)\b|lockfile needs to be updated|"
                 r"permission denied|hash mismatch|integrity check failed", detail):
        return False
    if command == NPM_CI:
        return bool(re.search(r"(?im)^npm (?:err!|error) code (?:EAI_AGAIN|ECONNRESET|ETIMEDOUT|"
                              r"ECONNREFUSED|ERR_SOCKET_TIMEOUT|E(?:429|502|503|504))\s*$", detail))
    return bool(re.search(r"(?i)failed to (?:download|fetch)|request failed after \d+ retries", detail)
                and re.search(r"(?i)timed out|connection reset|temporary failure in name resolution|"
                              r"unexpected eof|(?:http|status)[^ \r\n]* (?:429|502|503|504)\b|"
                              r"\b(?:502 bad gateway|503 service unavailable|504 gateway timeout)\b", detail))


# Process-local lookups; entries are revalidated (path exists / same mtime and size) on use.
_WHICH_CACHE = {}
_TOOL_HASH_CACHE = {}


def clear_caches():
    _WHICH_CACHE.clear()
    _TOOL_HASH_CACHE.clear()


def _which_cached(name):
    key = (os.environ.get("PATH", ""), os.environ.get("PATHEXT", ""), name)
    cached = _WHICH_CACHE.get(key)
    if cached and os.path.exists(cached):
        return cached
    found = shutil.which(name)
    if found:
        if len(_WHICH_CACHE) >= 256:
            _WHICH_CACHE.clear()
        _WHICH_CACHE[key] = found
    return found


def _tool_hash_cached(path):
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _TOOL_HASH_CACHE.get(key)
    if cached is not None:
        return cached
    digest_hex = _file_hash(path)
    if len(_TOOL_HASH_CACHE) >= 256:
        _TOOL_HASH_CACHE.clear()
    _TOOL_HASH_CACHE[key] = digest_hex
    return digest_hex


def _plain(path):
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("Redirected cache input")


def _dependencies(path, links=None):
    """Fingerprint the generated install inventory, not reusable build outputs.

    DirEntry.stat avoids opening every individual file on Windows. Hash the lock,
    metadata and executable shims as well. Only declared in-tree links are valid.
    """
    _plain(path)
    if not path.is_dir():
        raise ValueError("Missing dependency directory")
    declared = links or {}
    lock = None

    def scan(directory, prefix):
        nonlocal lock
        # Sort a directory at a time. Including the trailing slash in directory
        # keys yields the same ordering as sorting all complete paths.
        inventory = []
        with os.scandir(directory) as entries:
            for entry in entries:
                name = prefix + entry.name
                info = entry.stat(follow_symlinks=False)
                if entry.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    relative = declared.get(name)
                    if not relative or path.name != "node_modules":
                        raise ValueError("Unexpected dependency link")
                    target = path.parents[1] / relative
                    if (path.parents[1] not in target.parents
                            or not target.is_dir() or target.resolve() != target
                            or Path(entry.path).resolve() != target):
                        raise ValueError("Unexpected dependency link")
                    _plain(target / "package.json")
                    if lock is None:
                        lockfile = path.parent / "package-lock.json"
                        _plain(lockfile)
                        lock = json.loads(lockfile.read_text(encoding="utf8"))
                    link = lock["packages"]["node_modules/" + name]
                    if link.get("link") is not True or link.get("resolved") != "../" + relative:
                        raise ValueError("SDK link not declared by lockfile")
                    inventory.append((name, str(target), _file_hash(target / "package.json")))
                elif stat.S_ISDIR(info.st_mode):
                    if name not in (".cache",) and entry.name != "__pycache__":
                        inventory.append((name + "/", entry.path))
                elif stat.S_ISREG(info.st_mode):
                    strong = name.startswith((".bin/", "Scripts/")) or name in (".package-lock.json", "pyvenv.cfg")
                    inventory.append((name, info.st_size, info.st_mode, info.st_mtime_ns, info.st_ctime_ns,
                                      _file_hash(Path(entry.path)) if strong else None))
                else:
                    raise ValueError("Unsupported dependency file")
        for row in sorted(inventory):
            if len(row) == 2:
                yield from scan(row[1], row[0])
            else:
                yield row

    # Stream the canonical JSON array into the same digest as the original
    # full inventory. Never keep every package's files and JSON in memory.
    rows = scan(path, "")
    result = hashlib.sha256(b"[")
    first = True
    while batch := list(islice(rows, 512)):
        if not first:
            result.update(b",")
        first = False
        result.update(json.dumps(batch, separators=(",", ":")).encode()[1:-1])
    if first:
        raise ValueError("Empty dependency directory")
    result.update(b"]")
    return result.hexdigest()


def _environment(root, *, require_npm=True, policy=None):
    tools = {}
    for candidates in (("node",), ("npm.cmd", "npm"), ("uv",), ("powershell", "pwsh"), ("python", "python3")):
        binary = next((found for name in candidates if (found := _which_cached(name))), None)
        if not binary:
            if not require_npm or (candidates[0] == "powershell" and os.name != "nt"):
                continue
            raise ValueError("Missing tool")
        tools[candidates[0]] = (binary, _tool_hash_cached(Path(binary)))
    files = {}
    folders = ((root / policy["frontend"]).parent, (root / policy["backend"]).parent) if policy else (
        root / "frontend", root / "backend")
    for folder in (root, *folders):
        for p in (*folder.glob(".env*"), folder / ".npmrc", folder / ".python-version"):
            _plain(p)
            if p.is_file():
                files[str(p)] = _file_hash(p)
    if require_npm:
        manifests = policy["manifests"] if policy else (
            "frontend/package-lock.json", "frontend/package.json", "packages/dokiworlds-ext-sdk/package.json")
        for p in (Path.home() / ".npmrc", *(root / name for name in manifests)):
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
    # Exclude run-local transport, shell prompt, session, and ephemeral temp identifiers
    # so CheckCache npm reuse survives across runs and new PowerShell/Starship sessions.
    _EPHEMERAL_ENV_EXACT = {
        "PWD", "OLDPWD", "SHLVL", "_", "TEMP", "TMP", "TMPDIR",
        "WT_SESSION", "WT_PROFILE_ID", "TERM_SESSION_ID",
        "TERM", "COLORTERM", "SESSIONNAME", "TRACEPARENT", "TRACESTATE",
    }
    _EPHEMERAL_ENV_PREFIXES = (
        "MULTICA_", "CODEX_", "CLAUDE_", "ORCA_", "ANTIGRAVITY_", "VSCODE_",
        "STARSHIP_", "AGY_", "GEMINI_", "OTEL_", "WT_",
    )
    env = {
        k: v for k, v in os.environ.items()
        if k not in _EPHEMERAL_ENV_EXACT and not k.startswith(_EPHEMERAL_ENV_PREFIXES)
    }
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
    """Cache validated Verify runs and npm installs in the install state, never in the candidate."""

    def __init__(self, home, root, identity, commands, ticket, resume_from, *, mode="stage1", spec=None):
        self.root = Path(root)
        # Different candidates in one issue may reuse the installed dependencies,
        # never the previous candidate's acceptance results.
        self.path = Path(home) / "verify-cache" / digest(identity[:3])
        self.npm_path = None
        self.commands = commands
        self.ticket = ticket
        self.resume = resume_from
        self.mode = mode
        self.npm = None
        self.npm_key = None
        self.key = None
        self.ready = False
        self.restored_logs = None
        self._restored_record = None
        spec = spec or {}
        policy = spec.get("cache")
        lanes = spec.get("lanes", {})
        self.links = policy.get("workspace_links", {}) if policy else {"dokiworlds-ext-sdk": "packages/dokiworlds-ext-sdk"}
        self.backend_lane = lanes.get("backend", BACKEND_LANE)
        self.backend_dir = self.root / (policy["backend"] if policy else "backend/.venv")
        self.frontend_dir = self.root / (policy["frontend"] if policy else "frontend/node_modules")
        if spec.get("project") and not policy:
            return
        options = {"policy": policy} if policy else {}
        try:
            if (self.path.resolve() != self.path or self.path.is_relative_to(self.root.resolve())
                    or self.root.resolve() != self.root):
                return
            self.path.mkdir(parents=True, exist_ok=True)
            installer = lanes["frontend"][0] if policy else NPM_CI
            npm_cmd = next((cmd for cmd in commands if cmd == installer), None)
            npm_scope = identity[0].removeprefix("dev-") if identity and isinstance(identity[0], str) else ""
            if policy:
                npm_scope = digest([npm_scope, policy, lanes])
            if mode == "stage1":
                if npm_cmd is None:
                    if not self.root.is_dir():
                        return
                    env_digest = _environment(self.root, **options, require_npm=False)
                    self.key = digest([identity, commands, env_digest])
                else:
                    env_digest = _environment(self.root, **options)
                    self.npm_path = Path(home) / "verify-cache" / digest(["npm", npm_scope, str(root), npm_cmd])
                    if self.npm_path.resolve() != self.npm_path or self.npm_path.is_relative_to(self.root.resolve()):
                        return
                    self.npm_path.mkdir(parents=True, exist_ok=True)
                    self.npm_key = digest(["npm", npm_scope, str(root), npm_cmd, env_digest])
                    self.key = digest([identity, commands, self.npm_key])
            elif mode == "dev":
                env_base = _environment(self.root, **options, require_npm=False)
                if npm_cmd is not None:
                    try:
                        env_npm = _environment(self.root, **options, require_npm=True)
                        self.npm_path = Path(home) / "verify-cache" / digest(["npm", npm_scope, str(root), npm_cmd])
                        if self.npm_path.resolve() == self.npm_path and not self.npm_path.is_relative_to(self.root.resolve()):
                            self.npm_path.mkdir(parents=True, exist_ok=True)
                            self.npm_key = digest(["npm", npm_scope, str(root), npm_cmd, env_npm])
                        else:
                            self.npm_path = None
                    except (OSError, ValueError, AttributeError, TypeError):
                        self.npm_path = None
                        self.npm_key = None
                self.key = digest(["dev", identity, str(root), env_base])
            else:
                env_digest = _environment(self.root, **options) if npm_cmd is not None else _environment(self.root, **options, require_npm=False)
                if npm_cmd is not None:
                    self.npm_path = Path(home) / "verify-cache" / digest(["npm", npm_scope, str(root), npm_cmd])
                    if self.npm_path.resolve() != self.npm_path or self.npm_path.is_relative_to(self.root.resolve()):
                        return
                    self.npm_path.mkdir(parents=True, exist_ok=True)
                    self.npm_key = digest(["npm", npm_scope, str(root), npm_cmd, env_digest])
                self.key = digest([mode, identity, commands, env_digest])
            self.ready = True
        except (OSError, ValueError, AttributeError, TypeError, IndexError):
            pass

    def _dir(self, name):
        return self.npm_path if name == "npm.json" else self.path

    def _key(self, name):
        return self.npm_key if name == "npm.json" else self.key

    def _read(self, name):
        folder = self._dir(name)
        if not self.ready or not folder or not self._key(name):
            return {}
        try:
            path = folder / name
            _plain(path)
            obj = json.loads(path.read_text(encoding="utf8"))
            if (isinstance(obj, dict) and obj.get("key") == self._key(name)
                    and 0 <= time.time() - obj["time"] < TTL):
                return obj
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {}

    def _write(self, name, *, recorded_at=None, **fields):
        folder = self._dir(name)
        if self.ready and folder and self._key(name):
            try:
                stamp = time.time() if recorded_at is None else recorded_at
                _atomic(folder / name, dict(key=self._key(name), time=stamp, **fields))
            except OSError:
                self.ready = False

    def invalidate(self, name):
        if self.mode == "stage2_tip" and name == "checks.json":
            return
        folder = self._dir(name)
        if self.ready and folder and self._key(name):
            try:
                (folder / name).unlink(missing_ok=True)
            except OSError:
                self.ready = False

    def record_dev_full(self, tree, spec_digest):
        if self.mode == "dev" and self.ready and tree and spec_digest:
            self._write("checks.json", mode="dev_full", tree=tree, spec=spec_digest)

    def has_dev_full(self, tree, spec_digest):
        if self.mode != "dev" or not self.ready or not tree or not spec_digest:
            return False
        obj = self._read("checks.json")
        return obj.get("mode") == "dev_full" and obj.get("tree") == tree and obj.get("spec") == spec_digest

    def npm_ready(self):
        rec = self._read("npm.json")
        if not rec:
            return False
        try:
            self.npm = _dependencies(self.frontend_dir, self.links)
            return self.npm == rec.get("npm")
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            return False

    def remember_npm(self):
        if self.ready and self.npm_key:
            try:
                self.npm = _dependencies(self.frontend_dir, self.links)
                self._write("npm.json", npm=self.npm)
            except (ValueError, OSError, KeyError, TypeError, AttributeError):
                self.npm = None

    def _uses_backend_venv(self):
        return any(cmd in self.backend_lane for cmd in self.commands)

    def record(self, rows, *, receipt_logs=None):
        if self.mode == "stage2_tip" or not self.ready or len(rows) != len(self.commands):
            return
        try:
            if not all(row["passed"] and row["exit_code"] == 0 for row in rows):
                return
            if receipt_logs is None:
                logs = [[row["log_file"], _file_hash(Path(row["log_file"]))] for row in rows]
            else:
                logs = receipt_logs
                if [p for p, _ in logs] != [str(Path(r["log_file"]).absolute()) for r in rows]:
                    return
            if self.npm_key is not None and not self.npm:
                return
            if self.mode == "stage2_merged" and self.restored_logs is not None:
                # Transfer the receipt to the new ticket without renewing its TTL
                # or certifying dependencies that changed after the original run.
                prior = self._read("checks.json")
                if prior == self._restored_record and logs == self.restored_logs:
                    self._write("checks.json", recorded_at=prior["time"], mode=self.mode, ticket=self.ticket,
                                npm=prior.get("npm"), backend=prior.get("backend"), logs=logs)
                return
            backend = _dependencies(self.backend_dir) if self._uses_backend_venv() else None
            self._write("checks.json", mode=self.mode, ticket=self.ticket, npm=self.npm, backend=backend, logs=logs)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return

    def restore(self):
        self.restored_logs = None
        self._restored_record = None
        if self.mode not in ("stage1", "stage2_merged"):
            return None
        merged = self.mode == "stage2_merged"
        if not merged and (not self.resume or self.resume == self.ticket):
            return None
        obj = self._read("checks.json")
        try:
            # Do not walk large dependency trees for a miss, a different
            # ticket or an incomplete record. Test logs before installations.
            if (not obj or obj.get("mode", "stage1") != self.mode
                    or not obj.get("ticket") or obj["ticket"] == self.ticket
                    or (not merged and obj["ticket"] != self.resume)
                    or len(obj["logs"]) != len(self.commands)):
                return None
            rows = []
            for i, (path, expected) in enumerate(obj["logs"], 1):
                log_path = Path(path)
                _plain(log_path)
                if not log_path.is_file() or _file_hash(log_path) != expected:
                    return None
                rows.append(dict(index=i, command=self.commands[i - 1], passed=True, exit_code=0,
                                 duration_seconds=0, log_file=path, tail=[],
                                 reused="stage2_merged_reuse" if merged else "quota_resume"))
            backend = self._uses_backend_venv()
            frontend = self.npm_key is not None
            if (backend and not obj.get("backend")) or (frontend and not obj.get("npm")):
                return None
            if backend and frontend:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    check = pool.submit(_dependencies, self.backend_dir)
                    if not self.npm_ready() or obj["npm"] != self.npm or obj["backend"] != check.result():
                        return None
            elif backend and obj["backend"] != _dependencies(self.backend_dir):
                return None
            elif frontend and (not self.npm_ready() or obj["npm"] != self.npm):
                return None
            self.restored_logs = obj["logs"]
            self._restored_record = obj
            return rows
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None


class DevProgress:
    """Resumable self-checks for one directly linked Dev or Testcase retry, never a Verify receipt."""

    FILE = "dev-progress.json"
    MAX_AGE = 30 * 60
    ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, OverflowError)

    def __init__(self, cache, plan, snapshot, spec, run_id, previous=None, *, inputs_current):
        self.cache = cache
        self.source = digest([cache.ticket, run_id])
        self.identity = digest([cache.key, cache.npm_key, plan, snapshot, spec])
        self.saved = {}
        self.reused = {}
        self.total = len(plan["steps"])
        self.inputs_current = inputs_current
        self.changed = False
        self.lanes = plan.get("resume_lanes") or {}
        if cache.mode != "dev" or not cache.ready or not run_id:
            self.lanes = {}
            return
        # Claim once, even when the previous attempt was interrupted by process exit.
        old = cache._read(self.FILE) if previous and previous[0] != cache.ticket else {}
        cache.invalidate(self.FILE)
        if (not cache.ready or not old or old.get("source") != digest(previous)
                or old.get("identity") != self.identity or not isinstance(old.get("lanes"), dict)):
            return
        for name, indices in self.lanes.items():
            proof = old["lanes"].get(name)
            if self._valid(name, indices, proof):
                self.reused[name] = proof

    def _dependencies(self, name):
        if name == "frontend":
            if not self.cache.npm_key or not self.cache.npm_ready():
                return None
            return self.cache.npm
        if name == "backend":
            return _dependencies(self.cache.backend_dir)
        return None

    def _logs(self, logs):
        results = []
        for path in logs:
            file = Path(path)
            if (file.resolve() != file or file.is_symlink() or not file.is_file()
                    or file.is_relative_to(self.cache.root) or not re.fullmatch(r"\d{2,}\.log", file.name)):
                raise ValueError("Invalid Dev log")
            results.append([str(file), _file_hash(file)])
        return results

    def _valid(self, name, indices, proof):
        try:
            if (not isinstance(proof, dict) or not proof.get("dependencies")
                    or not 0 <= time.time() - proof["time"] < self.MAX_AGE
                    or len(proof["logs"]) != len(indices)):
                return False
            if self._logs([path for path, _ in proof["logs"]]) != proof["logs"]:
                return False
            return self._dependencies(name) == proof["dependencies"]
        except self.ERRORS:
            return False

    def restored(self, index):
        return next((name for name in self.reused if index in self.lanes[name]), None)

    def record(self, index, folder, results):
        """The caller serializes final lane snapshots. A stopped process leaves only fully green lanes."""
        if self.changed:
            return
        if any(r["exit_code"] and not (r.get("timed_out") or r.get("retryable_setup")) for r in results):
            self.cache.invalidate(self.FILE)
            return
        if len(results) == self.total and not any(r["exit_code"] for r in results):
            return
        for name, indices in self.lanes.items():
            if index != indices[-1] or name in self.reused or not self.cache.ready:
                continue
            by_index = {r["index"]: r for r in results}
            if not all(i in by_index and by_index[i]["exit_code"] == 0 for i in indices):
                continue
            try:
                deps = self.cache.npm if name == "frontend" else self._dependencies(name)
                if not deps:
                    continue
                paths = [folder / by_index[i]["log"] for i in indices]
                logs = self._logs(paths)
                if not self.inputs_current():
                    self.cache.invalidate(self.FILE)
                    self.changed = True
                    return
                self.saved[name] = dict(time=time.time(), dependencies=deps, logs=logs)
                self.cache._write(self.FILE, source=self.source, identity=self.identity, lanes=self.saved)
            except self.ERRORS:
                continue  # No proof means a fresh run, never an incomplete pass.

    def finish(self, *, interrupted):
        if not interrupted:
            self.cache.invalidate(self.FILE)
        return not self.changed and all(self._valid(name, self.lanes[name], proof) for name, proof in self.reused.items())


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
    return CheckCache(verifier.runtime_home, ctx["worktree"], identity, commands, ctx["ticket"], resume, spec=spec)


def stage_two_cache(verifier, ctx, before, spec, commands, *, is_merged_target):
    from native_verify import parse_json_str, parse_published
    if (ctx["stage"] != "mtw:verify:stage-2" or not before
            or Path(spec["path"]) != verifier.runtime_home / "checks.json"):
        return None
    meta, claim = ctx["meta"], ctx["claim"]
    pub = parse_published(meta.get("mtw_published", ""), allow_legacy=True)
    preflight = parse_json_str(meta.get("mtw_native_preflight"))
    targets = preflight.get("targets") if isinstance(preflight, dict) else None
    if (not pub or not isinstance(preflight, dict) or preflight.get("status") != "ready"
            or preflight.get("ticket") != ctx["ticket"] or preflight.get("agent") != verifier.agent_id
            or not claim.get("input") or claim["input"] != pub["raw"]
            or not isinstance(targets, list) or not 1 <= len(targets) <= 2
            or before["branch"] or before["merge"] != "-"):
        return None
    if is_merged_target and before["head"] != targets[0]:
        return None
    if not is_merged_target and (len(targets) < 2 or before["head"] != targets[1]):
        return None
    mode = "stage2_merged" if is_merged_target else "stage2_tip"
    identity = [verifier.scope, verifier.issue_id, Path(__file__).resolve().parents[1].name,
                verifier.agent_id, "mtw:verify:stage-2", pub["raw"], before["head"], before["tree"], digest(spec)]
    return CheckCache(verifier.runtime_home, ctx["worktree"], identity, commands, ctx["ticket"], None, mode=mode, spec=spec)
