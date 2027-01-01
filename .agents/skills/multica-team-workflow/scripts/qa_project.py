"""Read project-owned layout and launch settings without granting shell or environment access."""
import json
import re
from pathlib import Path

from qa_setup import SetupError, _unique

LAYOUT = ".mtw/qa/layout.json"
SERVER = ".mtw/qa/server.json"

# Old immutable QA snapshots and recovery fixtures predate layout.json.
LEGACY = dict(backend="backend", frontend="frontend", packages="packages", scripts="scripts",
              mobile="mobile/src/lib", messages="messages", backend_lock="uv.lock",
              backend_manifest="pyproject.toml", frontend_lock="package-lock.json",
              frontend_manifest="package.json", workspace_sdk="dokiworlds-ext-sdk",
              cli="doki-app-cli", legacy_cli="doki-cli")


def read(snapshot, name):
    path = Path(snapshot) / name
    try:
        if (path.resolve() != Path(snapshot).resolve() / name or not path.is_file()
                or path.stat().st_size > 16384):
            raise ValueError
        data = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=_unique)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (OSError, RuntimeError, ValueError) as exc:
        raise SetupError(f"Missing or invalid {name}") from exc


def layout(snapshot):
    path = Path(snapshot) / LAYOUT
    if not path.exists() and not path.is_symlink():
        return LEGACY.copy()
    return validate_layout(read(snapshot, LAYOUT))


def validate_layout(data):
    if not isinstance(data, dict):
        raise SetupError(f"Invalid {LAYOUT}")
    data = data.copy()
    if data.pop("format", None) != "mtw-qa-layout-v1" or data.keys() != LEGACY.keys():
        raise SetupError(f"Invalid {LAYOUT}")
    for key, value in data.items():
        if (not isinstance(value, str) or (key != "mobile" and "/" in value)
                or not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}", part)
                           and not part.endswith(".") and not re.fullmatch(r"(?i)(?:con|aux|prn|nul|com\d|lpt\d)(?:\..*)?", part)
                           for part in value.split("/"))):
            raise SetupError(f"Unsafe {LAYOUT} path")
    roots = [data[k].lower() for k in ("backend", "frontend", "packages", "scripts")]
    roots.append(data["mobile"].split("/")[0].lower())
    if len(set(roots)) != len(roots):
        raise SetupError(f"Overlapping {LAYOUT} roots")
    return data


def server(snapshot):
    spec = read(snapshot, SERVER)
    try:
        if (spec["format"] != "mtw-qa-server-v1" or set(spec) != {
                "format", "backend", "frontend", "health", "deploy", "fixture_start_ports",
                "backend_ports", "frontend_ports", "mobile_backend_ports", "mobile_frontend_ports",
                "isolated_frontend_flags", "environment", "backend_environment"}):
            raise ValueError
        for name in ("frontend_ports", "backend_ports", "mobile_frontend_ports", "mobile_backend_ports"):
            ports = spec[name]
            if not isinstance(ports, list) or len(ports) != 2 or not all(type(p) is int for p in ports):
                raise ValueError
            lo, hi = ports
            if not 1024 <= lo <= hi <= 65535 or hi - lo >= 1024:
                raise ValueError
            spec[name] = range(lo, hi + 1)
        starts = spec["fixture_start_ports"]
        if (not isinstance(starts, list) or len(starts) != 3
                or not all(type(p) is int and 1024 <= p <= 64535 for p in starts)
                or spec["isolated_frontend_flags"] not in ([], ["--webpack"])):
            raise ValueError
        for key in ("deploy", "health"):
            if not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", spec[key]):
                raise ValueError
        back, front = spec["backend"], spec["frontend"]
        if (not isinstance(back, list) or len(back) != 9 or back[:2] != ["-m", "uvicorn"]
                or not re.fullmatch(r"[a-zA-Z_]\w*(?:\.\w+)*:\w+", back[2])
                or back[3:8] != ["--host", "127.0.0.1", "--port", "{port}", "--timeout-graceful-shutdown"]
                or not re.fullmatch("[1-9][0-9]?", back[8])
                or not isinstance(front, list) or len(front) != 7 or front[0] != "node"
                or not re.fullmatch(r"node_modules/(?:[\w@-]+/)+[\w-]+(?:\.js)?", front[1])
                or front[2:] != ["dev", "--hostname", "127.0.0.1", "--port", "{port}"]):
            raise ValueError
        # The managed server can only run against the approved dev environment.
        if (spec["backend_environment"] != dict(APP_ENV="dev", BRANCH="dev", DOKI_DEPLOYED_SERVICE="0",
                                                H5_PRIVATE_DRAFTS_TARGET="dev")
                or not isinstance(spec["environment"], dict)
                or not all(k in ("DOKI_RUN_ALL_NEXT_DEV", "AUTH_LOCAL_CODE_ECHO") and v in ("0", "1")
                           for k, v in spec["environment"].items())):
            raise ValueError
        return spec
    except (KeyError, TypeError, ValueError) as exc:
        raise SetupError(f"Invalid or unsafe {SERVER}") from exc


def frontend_binary(snapshot):
    if not (snapshot / SERVER).exists():
        return Path("next/dist/bin/next")  # legacy dependency cache
    return Path(server(snapshot)["frontend"][1]).relative_to("node_modules")


def command(argv, port):
    return [str(port) if arg == "{port}" else arg for arg in argv]
