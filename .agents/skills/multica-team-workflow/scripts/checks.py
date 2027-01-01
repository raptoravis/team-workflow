"""Run trusted checks on a disposable revision, locally or in Docker."""

import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path

from multica_api import load


def docker(*args, timeout=60, capture=False, check=True):
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ}
    # Do not load user proxy settings or a remote Docker context.
    with tempfile.TemporaryDirectory() as config:
        return subprocess.run(
            ["docker", "--config", config, *args],
            env=env,
            timeout=timeout,
            check=check,
            capture_output=capture,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
        )


def _validate_commands(commands, path):
    if (
        not isinstance(commands, list)
        or not commands
        or not all(
            isinstance(cmd, list)
            and cmd
            and all(isinstance(arg, str) and arg.strip() and "\0" not in arg for arg in cmd)
            and not cmd[0].startswith("-")
            for cmd in commands
        )
    ):
        raise ValueError(f"Expected non-empty argument arrays in {path}")
    if any(cmd[0] in {"true", "echo", ":", "exit"} for cmd in commands):
        raise ValueError(f"Replace placeholder checks in {path}")


def _relative_path(value):
    if not isinstance(value, str) or not value or any(c in value for c in ("\0", "\n", "\r")):
        return None
    value = value.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if (not value or value.startswith("/") or re.match("^[A-Za-z]:", value)
            or any(part in ("", ".", "..") for part in value.removesuffix("/").split("/"))):
        return None
    return value


def _validate_scoped_commands(scoped, path):
    if scoped is None:
        return []
    if not isinstance(scoped, list):
        raise ValueError(f"Expected scoped_commands list in {path}")
    cleaned = []
    for idx, entry in enumerate(scoped):
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid scoped_commands[{idx}] in {path}")
        paths = entry.get("paths")
        cmds = entry.get("commands")
        if (
            not isinstance(paths, list)
            or not paths
            or not all(isinstance(p, str) and p.strip() and "\0" not in p for p in paths)
        ):
            raise ValueError(f"Invalid scoped_commands[{idx}].paths in {path}")
        _validate_commands(cmds, path)
        normalized = [_relative_path(p) for p in paths]
        if not all(normalized):
            raise ValueError(f"Invalid scoped_commands[{idx}].paths in {path}")
        cleaned.append({"paths": normalized, "commands": cmds})
    return cleaned


def load_checks_spec(path_or_manifest):
    """Load full trusted checks spec (executor, commands, optional scoped_commands & diff_whitespace_check)."""
    raw = Path(path_or_manifest)
    if raw.is_symlink():
        raise ValueError(
            f"Missing or redirected trusted checks configuration: {raw}. "
            'Create host checks JSON, e.g. {"executor":"host","commands":[["python","-m","unittest"]]} '
            "from the target repository's verified test/CI commands."
        )
    if raw.name == "checks.json":
        path = raw.parent.resolve() / raw.name
    else:
        path = raw.parent.resolve() / "checks.json"
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ValueError(
            f"Missing or redirected trusted checks configuration: {path}. "
            'Create host checks JSON, e.g. {"executor":"host","commands":[["python","-m","unittest"]]} '
            "from the target repository's verified test/CI commands."
        )
    data = load(path)
    image = data.get("image") if isinstance(data, dict) else os.getenv("MTW_CHECK_IMAGE")
    commands = data.get("commands") if isinstance(data, dict) else data
    _validate_commands(commands, path)
    scoped = _validate_scoped_commands(data.get("scoped_commands") if isinstance(data, dict) else None, path)
    diff_ws = bool(data.get("diff_whitespace_check", False)) if isinstance(data, dict) else False
    executor = data.get("executor", "docker" if image else "host") if isinstance(data, dict) else "docker"
    if executor == "docker" and not image:
        image = os.getenv("MTW_CHECK_IMAGE")
    if executor == "host":
        extra = data.get("allowed_commands", []) if isinstance(data, dict) else []
        if extra != []:
            _validate_commands(extra, path)
        if image:
            raise ValueError("Host checks must not specify a Docker image")
        return {
            "executor": "host",
            **({"allowed_commands": extra} if extra else {}),
            "image": None,
            "commands": commands,
            "scoped_commands": scoped,
            "diff_whitespace_check": diff_ws,
            "path": str(path),
        }
    if executor != "docker":
        raise ValueError(f"Unknown checks executor: {executor}")
    if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]*", image):
        raise ValueError("Configure a trusted local Linux image in checks.json or MTW_CHECK_IMAGE")
    result = docker(
        "image", "inspect", "--format", "{{.Os}} {{.Id}}", image, capture=True, check=False
    )
    match = re.fullmatch(r"linux (sha256:[a-f0-9]{64})", result.stdout.strip())
    if result.returncode or not match:
        raise ValueError(f"Local Docker Linux image unavailable: {image}. {result.stderr.strip()}")
    return {
        "executor": "docker",
        "image": match[1],
        "commands": commands,
        "scoped_commands": scoped,
        "diff_whitespace_check": diff_ws,
        "path": str(path),
    }


def select_commands_for_paths(spec, changed_paths=None):
    """Return commands to execute given changed repo-relative paths.

    Always includes spec['commands']. When spec['scoped_commands'] is configured:
    - If changed_paths is None (unknown/unfiltered), run all scoped commands defensively.
    - Otherwise include a scoped group iff any changed path matches one of its prefixes/exact paths.
    """
    selected = list(spec.get("commands") or [])
    scoped = spec.get("scoped_commands") or []
    if not scoped:
        return selected
    if changed_paths is None:
        for group in scoped:
            selected.extend(group["commands"])
        return selected
    norm_changed = [_relative_path(p) for p in changed_paths]
    if not all(norm_changed):
        return select_commands_for_paths(spec, None)
    for group in scoped:
        prefixes = [_relative_path(p) for p in group["paths"]]
        if not prefixes or not all(prefixes):
            return select_commands_for_paths(spec, None)
        matched = False
        for cp in norm_changed:
            for pref in prefixes:
                if pref.endswith("/") and cp.startswith(pref):
                    matched = True
                    break
                if cp == pref or cp.startswith(pref.rstrip("/") + "/"):
                    matched = True
                    break
            if matched:
                break
        if matched:
            selected.extend(group["commands"])
    return selected


def load_checks(manifest):
    spec = load_checks_spec(manifest)
    return spec["image"], spec["commands"]


def run_checks(snapshot, sha, checks, check_owner):
    image, commands = checks
    if image is None:
        return run_host_checks(snapshot, sha, commands, check_owner)
    name = "mtw-" + uuid.uuid4().hex
    if "," in str(snapshot):
        raise ValueError("Docker snapshot path cannot contain commas")
    check_owner()
    try:
        docker(
            "run",
            "--detach",
            "--rm",
            "--pull=never",
            "--name",
            name,
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--mount",
            f"type=bind,src={snapshot},dst=/snapshot,readonly",
            "--entrypoint",
            "sleep",
            image,
            str(3600 * len(commands) + 300),
        )
        # Only Git objects for this revision cross the boundary. Nothing is mounted writable.
        docker(
            "exec",
            name,
            "sh",
            "-ec",
            'mkdir /tmp/mtw && cd /tmp/mtw && cp -R /snapshot .git && git checkout --detach "$1"',
            "checkout",
            sha,
            timeout=300,
        )
        prefix = ("exec", "--workdir", "/tmp/mtw", name)
        for cmd in commands:
            check_owner()
            result = docker(*prefix, *cmd, timeout=3600, check=False)
            if result.returncode in (125, 126, 127):
                raise RuntimeError(f"Cannot run check {cmd[0]} in verification image")
            if result.returncode:
                return False
        docker(
            *prefix,
            "sh",
            "-ec",
            "head=$(git rev-parse HEAD) && branch=$(git branch --show-current) && "
            'status=$(git status --porcelain) && test "$head" = "$1" && '
            'test -z "$branch" && test -z "$status"',
            "verify",
            sha,
        )
        return True
    finally:
        docker("rm", "--force", name, check=False, capture=True)


def run_host_checks(snapshot, sha, commands, check_owner):
    """Materialize only the tested commit; never reset the user's working tree."""
    repo = snapshot.parent
    check_owner()
    subprocess.run(["git", "checkout", "--detach", sha], cwd=repo, check=True, timeout=120, stdin=subprocess.DEVNULL)
    for command in commands:
        check_owner()
        result = subprocess.run(command, cwd=repo, timeout=3600, check=False, stdin=subprocess.DEVNULL)
        if result.returncode:
            return False
    check_owner()
    for args, expected in ((["rev-parse", "HEAD"], sha), (["branch", "--show-current"], ""),
                           (["status", "--porcelain"], "")):
        actual = subprocess.check_output(
            ["git", *args], cwd=repo, encoding="utf-8", errors="replace", timeout=120, stdin=subprocess.DEVNULL
        ).strip()
        if actual != expected:
            raise ValueError("Checks changed the tested revision or left uncommitted files")
    return True
