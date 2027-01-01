"""Read QA setup from the target's extracted, SHA-pinned tree.

Each profiles entry in .mtw/qa/setup.json is a list of {argv, timeout} steps
(seconds). The adapter chooses the profile, working directory and safety limits.
Install profiles are ordered attempts, asset generators all run in order.
"""

import json
import os
import shutil
import sys
import re


PATH = ".mtw/qa/setup.json"
FORMAT = "mtw-qa-setup-v1"


class SetupError(ValueError):
    """A diagnostic safe to print without disclosing repository-supplied values."""


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate key")
        result[name] = value
    return result


def _validate(argv, kind):
    # These are execution boundaries, not defaults. Never pass arbitrary arguments
    # to a shell, an installer, or a Python interpreter selected by the repository.
    if kind == "assets":
        return (len(argv) == 2 and argv[0] == "node"
                and re.fullmatch(r"scripts/[A-Za-z0-9_-]+\.mjs", argv[1]))
    if kind in ("frontend", "isolated-frontend"):
        if argv[:2] == ["pnpm", "install"]:
            flags = argv[2:]
            return (len(flags) == len(set(flags)) and "--frozen-lockfile" in flags
                    and set(flags) <= {"--frozen-lockfile", "--offline", "--prefer-offline", "--ignore-scripts"}
                    and (kind == "frontend" or "--ignore-scripts" in flags))
        kind = "npm" if kind == "frontend" else "isolated-npm"
    if kind in ("backend", "isolated-backend"):
        if argv[:2] == ["pip", "install"]:
            return (len(argv) == 7 and argv[2:6] == ["--require-hashes", "--no-deps", "--only-binary=:all:", "-r"]
                    and re.fullmatch(r"requirements[\w.-]*\.txt", argv[6]))
        kind = "uv" if kind == "backend" else "isolated-uv"
    if kind in ("npm", "isolated-npm"):
        flags = argv[2:]
        return (argv[:2] == ["npm", "ci"] and len(set(flags)) == len(flags)
                and set(flags) <= {"--offline", "--prefer-offline", "--no-audit", "--no-fund", "--ignore-scripts"}
                and (kind == "npm" or "--ignore-scripts" in flags))
    if kind in ("uv", "isolated-uv"):
        flags = argv[2:]
        if "--python" in flags:
            i = flags.index("--python")
            if i + 1 >= len(flags) or not re.fullmatch(r"3\.[0-9]{1,2}", flags[i + 1]):
                return False
            del flags[i:i + 2]
        elif kind == "isolated-uv":
            return False
        return (argv[:2] == ["uv", "sync"] and len(set(flags)) == len(flags)
                and set(flags) <= {"--offline", "--frozen", "--locked", "--link-mode=copy"}
                and not {"--frozen", "--locked"} <= set(flags)
                and (kind == "uv" or "--frozen" in flags))
    return False


def commands(snapshot, profile, kind, *, limit=1, max_timeout=240):
    """Resolve only the requested profile. No host, bootstrap or other SHA fallback."""
    path = snapshot / PATH
    try:
        if (path.resolve() != snapshot.resolve() / PATH or not path.is_file()
                or path.stat().st_size > 32768):
            raise ValueError("missing or unsafe file")
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        if (not isinstance(data, dict) or set(data) != {"format", "profiles"}
                or data["format"] != FORMAT or not isinstance(data["profiles"], dict)):
            raise ValueError("invalid format")
        steps = data["profiles"].get(profile)
        if not isinstance(steps, list) or not (0 if kind == "assets" else 1) <= len(steps) <= limit:
            raise ValueError("missing or invalid profile")
        result = []
        for step in steps:
            if not isinstance(step, dict) or set(step) != {"argv", "timeout"}:
                raise ValueError("invalid command")
            argv, timeout = step["argv"], step["timeout"]
            if (type(timeout) is not int or not 1 <= timeout <= max_timeout
                    or not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv)
                    or not _validate(argv, kind)):
                raise ValueError("unsupported command or timeout")
            result.append((argv, timeout))
        if len({argv[0] for argv, _ in result}) > 1:
            raise ValueError("mixed installers")
        return result
    except (OSError, ValueError, RuntimeError) as exc:
        raise SetupError(f"Missing or invalid {PATH} profile {profile}") from exc


def backend_install(argv, backend, lock, venv, env, run, timeout):
    """Both installers write only to a private environment. The caller checks its interpreter."""
    if argv[0] == "uv":
        uv = shutil.which("uv")
        if not uv:
            raise SetupError("uv unavailable for QA setup")
        return run([uv, *argv[1:]], backend, env, timeout=timeout)
    if (not _validate(argv, "backend") or argv[-1] != lock.name or not lock.is_file()
            or lock.resolve() != lock.absolute() or venv.resolve() != venv.absolute()):
        raise SetupError("Invalid locked requirements")
    # Only a complete, hashed wheel list. Reject nested requirements, indexes,
    # VCS URLs, editable installs, local paths and embedded pip options.
    lines = lock.read_text(encoding="utf8").replace("\\\n", " ").splitlines()
    rows = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not rows or not all(re.fullmatch(r"[\w.-]+==[\w.+!-]+(?:\s+--hash=sha256:[a-f0-9]{64})+", row)
                           for row in rows):
        raise SetupError("QA requirements must contain only pinned hashes")
    create = run([sys.executable, "-I", "-m", "venv", str(venv)], backend, env, timeout=min(60, timeout))
    if create.returncode:
        return create
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return run([str(python), "-I", "-m", "pip", "--isolated", *argv[1:]], backend, env, timeout=timeout)


def frontend_install(argv, npm):
    if argv[0] == "npm":
        return npm(argv[1:])
    if not _validate(argv, "frontend"):
        raise SetupError("Invalid frontend installer")
    exe = shutil.which("pnpm.cmd" if os.name == "nt" else "pnpm")
    if not exe:
        raise SetupError("pnpm unavailable for QA setup")
    return [exe, *argv[1:]]
