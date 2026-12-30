"""Member-side entry point. Rebuild the exact verified release in an immutable cache."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.request import Request, urlopen


def require(ok):
    if not ok:
        raise ValueError("Unverified member installation or package")


def load(path):
    require(path.resolve() == path and path.is_file())
    return json.loads(path.read_text(encoding="utf-8-sig"))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def installation(workspace, project, owner, roles):
    return digest(json.dumps([workspace, project, owner, sorted(roles)], sort_keys=True).encode())


def verify_home(home, manifest):
    require(home.resolve() == home and home.is_relative_to(Path.home().resolve()))
    require((home / "releases").resolve() == home / "releases" and (home / "releases").is_dir())
    config = load(home / "set.json")
    (node,) = home.glob("local-node-*.json")
    data = load(node)
    require(
        config.get("installation_mode") == data.get("installation_mode") == "member"
        and not config.get("provisioning")
        and all(config.get(k) == data[k] for k in ("workspace", "project", "owner", "set_id"))
        and all(data[k] == manifest[k] for k in ("repository", "branch"))
    )
    roles = [(a["role"].lower().removesuffix("bot"), a["agent_id"]) for a in data["agents"]]
    require(installation(data["workspace"], data["project"], data["owner"], roles) == manifest["installation"])
    require(
        os.environ.get("MULTICA_AGENT_ID") in {aid for _, aid in roles}
        and os.environ.get("MULTICA_WORKSPACE_ID", data["workspace"]) == data["workspace"]
    )


def unpack(root, manifest, version):
    require(re.fullmatch("[0-9a-f]{24}", version) and manifest["version"] == version)
    require(re.fullmatch("[0-9a-f]{40}", manifest["commit"]))
    hashes, files = {}, {}
    for i, expected in enumerate(manifest["parts"]):
        path = root / f"source-{i}.json"
        require(path.resolve() == path and path.is_file())
        body = path.read_bytes()
        require(digest(body) == expected)
        # JSON preserves the original CRLF/LF bytes across text-only skill transports.
        for name, text in json.loads(body).items():
            require(
                re.fullmatch(r"(scripts/[\w.-]+\.(py|mjs)|templates/[\w.-]+\.tmpl)", name)
                and name not in files
                and isinstance(text, str)
            )
            files[name] = text.encode("utf8")
            hashes[name] = digest(files[name])
    for name, record in manifest["assets"].items():
        require(
            re.fullmatch(r"avatars/[a-z0-9-]+\.png", name)
            and re.fullmatch(r"[a-f0-9]{64}", record["sha256"])
            and type(record["size"]) is int
            and 0 < record["size"] <= 4 * 1024 * 1024
        )
        hashes[name] = record["sha256"]
    require(digest(json.dumps(hashes, sort_keys=True).encode())[:24] == version)
    return files


def asset(home, previous, commit, name, record):
    size = record["size"]
    for version in previous:
        cached = home / "releases" / version / name
        if cached.resolve() == cached and cached.is_file() and cached.stat().st_size == size:
            body = cached.read_bytes()
            if digest(body) == record["sha256"]:
                return body
    url = (
        f"https://raw.githubusercontent.com/raptoravis/team-workflow/{commit}"
        f"/.agents/skills/multica-team-workflow/{name}"
    )
    with urlopen(Request(url, headers={"User-Agent": "MTW-verified-member-runtime"}), timeout=40) as response:
        require(response.geturl() == url)
        body = response.read(size + 1)
    require(len(body) == size and digest(body) == record["sha256"])
    return body


def report_cleanup(home):
    """Expose only bounded numeric counters, even if worker JSON is filtered downstream."""
    try:
        path = home / "dispatch-recovery.json"
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 4096:
            return
        data = load(path)
        summary = {key: data[key] for key in ("worktrees", "queue", "removed", "cache_only", "database_preserved",
                                              "free_bytes", "delta_bytes")
                   if type(data.get(key)) is int and abs(data[key]) < 2**63}
        if not summary:
            return
        summary["age_s"] = max(0, int(time.time() - path.stat().st_mtime))
        last = data.get("last")
        if isinstance(last, dict):
            for key in ("pending", "dirty", "ignored", "checkout", "history", "ref", "ValueError", "RuntimeError"):
                if type(last.get(key)) is int and 0 < last[key] < 1000:
                    summary["last_" + key] = last[key]
        print("MTW_LOCAL_CLEANUP " + json.dumps(summary, separators=(",", ":")), file=sys.stderr)
    except (AttributeError, OSError, ValueError, RecursionError):
        pass  # A damaged or missing counter file must never stop a verified worker.


def prepare(home, version, root):
    manifest = load(root / "runtime.json")
    verify_home(home, manifest)
    files = unpack(root, manifest, version)
    target = home / "releases" / version
    require(target.resolve() == target)
    with tempfile.TemporaryDirectory(prefix="mtw-verified-runtime-", dir=home) as tmp:
        source = Path(tmp).resolve() / "runtime"
        require(source.is_relative_to(home))
        for name, body in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        # Only import code after validating the complete manifest against the requested pin.
        sys.path.insert(0, str(source / "scripts"))
        try:
            from runtime_bundle import _release_files, _version, runtime_scripts

            if not target.exists() and manifest["assets"]:
                previous = [
                    p.name
                    for p in (home / "releases").iterdir()
                    if re.fullmatch("[0-9a-f]{24}", p.name) and (p / "avatars").is_dir()
                ]

                def fetch(name):
                    return asset(home, previous, manifest["commit"], name, manifest["assets"][name])

                (source / "avatars").mkdir()
                with ThreadPoolExecutor(max_workers=4) as pool:
                    for name, body in zip(manifest["assets"], pool.map(fetch, manifest["assets"])):
                        (source / name).write_bytes(body)
            if not target.exists():
                runtime_scripts(home, apply=True, source=source, expected_version=version)
            require(
                _version(_release_files(target)) == version
                and (target / ".mtw-release").read_text(encoding="ascii") == version
            )
        finally:
            sys.path.remove(str(source / "scripts"))
    report_cleanup(home)
    print("MTW_WORKER_READY " + version)


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 3)
        prepare(Path(sys.argv[1]), sys.argv[2], Path(__file__).resolve().parent)
    except Exception as exc:
        sys.exit("MTW_WORKER_NOT_READY " + type(exc).__name__)
