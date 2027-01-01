"""Read QA setup from the target's extracted, SHA-pinned tree.

Each profiles entry in .mtw/qa/setup.json is a list of {argv, timeout} steps
(seconds). The adapter chooses the profile, working directory and safety limits.
Install profiles are ordered attempts, asset generators all run in order.
"""

import json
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
        if not isinstance(steps, list) or not 1 <= len(steps) <= limit:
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
        return result
    except (OSError, ValueError, RuntimeError) as exc:
        raise SetupError(f"Missing or invalid {PATH} profile {profile}") from exc
