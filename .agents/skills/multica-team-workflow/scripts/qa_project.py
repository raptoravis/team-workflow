"""Read project-owned layout and launch settings without granting shell or environment access."""
import json
import re
import project_policy as policy
from pathlib import Path

from qa_setup import SetupError, _unique

LAYOUT = policy.LAYOUT
SERVER = policy.SERVER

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
        app = r"[a-zA-Z_]\w*(?:\.\w+)*:\w+"
        if not all(isinstance(cmd, list) and all(isinstance(a, str) for a in cmd) for cmd in (back, front)):
            raise ValueError
        uvicorn = (len(back) == 9 and back[:2] == ["-m", "uvicorn"] and re.fullmatch(app, back[2])
                   and back[3:8] == ["--host", "127.0.0.1", "--port", "{port}", "--timeout-graceful-shutdown"]
                   and re.fullmatch("[1-9][0-9]?", back[8]))
        gunicorn = (len(back) == 5 and back[:2] == ["-m", "gunicorn"] and re.fullmatch(app, back[2])
                    and back[3:] == ["--bind", "127.0.0.1:{port}"])
        next_dev = (len(front) == 7 and front[0] == "node"
                    and re.fullmatch(r"node_modules/(?:[\w@-]+/)+[\w-]+(?:\.js)?", front[1])
                    and front[2:] == ["dev", "--hostname", "127.0.0.1", "--port", "{port}"])
        vite = (front == ["node", "node_modules/vite/bin/vite.js", "--host", "127.0.0.1",
                          "--port", "{port}", "--strictPort"] and not spec["isolated_frontend_flags"])
        if not (uvicorn or gunicorn) or not (next_dev or vite):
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
    if type(port) is not int or not 1 <= port <= 65535:
        raise SetupError("Invalid loopback port")
    return [arg.replace("{port}", str(port)) for arg in argv]


def frontend_command(spec, port, *, isolated=False):
    cmd = command(spec["frontend"], port)
    if isolated:
        cmd[3:3] = spec["isolated_frontend_flags"]
    return cmd


def resources(doc=None):
    if doc is None:
        return dict(evidence=".yunxing/validation/evaluate-scenario", venv=".venv", frontend_cache=".next-run-all",
                    cli_manifest="package.json", cli_lock="package-lock.json", cli_entry="doki-app.mjs",
                    cli_test="entry.test.mjs")
    patterns = dict(evidence=r"(?:\.yunxing/validation|\.mtw-evidence)/[\w-]+",
                    venv=r"\.venv(?:-[\w-]+)?", frontend_cache=r"\.next-[a-z0-9_-]+",
                    cli_manifest=r"package\.json", cli_lock=r"package-lock\.json",
                    cli_entry=r"[\w-]+\.mjs", cli_test=r"[\w-]+\.test\.mjs")
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-qa-resources-v1"
            or set(doc) != {"format", *patterns}
            or any(not isinstance(doc[k], str) or not re.fullmatch(pattern, doc[k]) for k, pattern in patterns.items())):
        raise SetupError("Invalid project QA resources")
    return doc


def snapshot_resources(snapshot):
    path = snapshot / policy.RESOURCES
    return resources(read(snapshot, policy.RESOURCES) if path.exists() or path.is_symlink() else None)


def accounts(doc):
    # A project may narrow the approved pool, never create new identities or
    # choose arbitrary secret keys. Only key names travel to the browser runner.
    if doc is None:
        return None
    try:
        slots = doc["slots"]
        if (doc["format"] != "mtw-qa-accounts-v1" or not isinstance(slots, list) or not slots
                or not all(type(v) is int and 1 <= v <= 3 for v in slots) or len(set(slots)) != len(slots)
                or doc["email"] != "qa-mtw-dev-{machine}-{slot}@e2e.dokiworlds.local"
                or any(doc[k] not in ("en", "zh-CN", "zh-TW") for k in ("locale", "guest_locale"))
                or not all(type(doc[k]) is int and 100 <= doc[k] <= limit for k, limit in
                           (("wait_ms", 180000), ("review_wait_ms", 180000), ("poll_ms", 10000)))):
            raise ValueError
        login, values = doc["login"], doc["resources"]
        if (set(login) != {"code_env", "dotenv_key", "gate_env", "cookie"}
                or login["code_env"] not in ("E2E_AUTH_CODE", "MTW_QA_AUTH_CODE")
                or login["dotenv_key"] not in ("AUTH_E2E_FIXED_CODE", None)
                or login["gate_env"] not in ("E2E_GATE_PASSWORD", "MTW_QA_GATE_PASSWORD")
                or login["cookie"] != "dokiworlds_pass"
                or set(values) != {"entry", "guest_entry", "story_locales"}
                or values["entry"] not in ("/", "/create/h5") or values["guest_entry"] != "/"
                or not isinstance(values["story_locales"], list) or not values["story_locales"]
                or not set(values["story_locales"]) <= {"en", "zh-TW"}
                or set(doc) != {"format", "slots", "email", "locale", "guest_locale", "wait_ms",
                                "review_wait_ms", "poll_ms", "login", "resources"}):
            raise ValueError
        return doc
    except (KeyError, TypeError, ValueError) as exc:
        raise SetupError("Invalid .mtw/qa/accounts.json") from exc


def revision_layout(repo, sha, *, remote=None):
    tree = policy.revision(repo, sha, LAYOUT, remote=remote)
    return validate_layout(tree) if tree is not None else LEGACY.copy()


def story_sources(doc):
    if (not isinstance(doc, dict) or set(doc) != {"format", "gameplay", "review"}
            or doc["format"] != "mtw-qa-stories-v1"):
        raise SetupError("Invalid QA story catalog")
    ids, titles = set(), set()
    for group in ("gameplay", "review"):
        rows = doc[group]
        if not isinstance(rows, dict) or set(rows) != {"en", "zh"}:
            raise SetupError("Invalid QA story languages")
        for pair in rows.values():
            if (not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(s, str) for s in pair)
                    or not re.fullmatch(r"[a-z][a-z0-9_-]{1,99}", pair[0])
                    or not 1 <= len(pair[1]) <= 100 or not pair[1].isprintable() or pair[1].strip() != pair[1]
                    or pair[0] in ids or pair[1] in titles):
                raise SetupError("Invalid QA story source")
            ids.add(pair[0])
            titles.add(pair[1])
    return doc


def browser_settings(repo, sha, *, remote=None):
    def load(name):
        return policy.revision(repo, sha, name, remote=remote)
    adapter = policy.adapter(repo, sha, *policy.LIVE_DOKI, remote=remote)
    stories = story_sources(load(adapter["stories"])) if "stories" in adapter else None
    profile = accounts(load(policy.ACCOUNTS))
    if not adapter.get("legacy") and not profile:
        raise SetupError("Missing QA account profile")
    deploy = policy.deployment(load(policy.DEPLOY))
    endpoint = policy.environment(deploy)
    layout_spec = revision_layout(repo, sha, remote=remote)
    return dict(branch=deploy["target"], origin="https://" + endpoint["host"], path=endpoint["path"],
                accounts=profile, stories=stories, backend=layout_spec["backend"],
                frontend=layout_spec["frontend"], manifest=layout_spec["frontend_manifest"])
