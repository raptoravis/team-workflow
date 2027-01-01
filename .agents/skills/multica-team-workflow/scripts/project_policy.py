"""Bounded, read-only policy inputs from immutable project trees."""
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess

from qa_setup import _unique


CLEANUP = ".mtw/cleanup.json"
REPORT = ".mtw/report.json"
DEPLOY = ".mtw/deploy.json"
GATES = ".mtw/tests/gates.json"
CASES = ".mtw/qa/cases.json"
RECIPES = ".mtw/verify/recipes.json"
LIMIT = 131072
# The project's environment list cannot authorize new network destinations.
APPROVED_HOSTS = {"dev": "dev.aimeng.ai", "test": "test.aimeng.ai", "master": "aimeng.ai"}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _decode(raw, path):
    if len(raw) > LIMIT:
        raise ValueError("Oversize " + path)
    doc = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
    if not isinstance(doc, dict):
        raise ValueError("Invalid " + path)
    return doc


def revision(repo, sha, path, *, remote=None):
    """None denotes a pre-policy tree. A bad file or read error is never a fallback."""
    if not repo or not (Path(repo) / ".git").exists():
        return None
    if path not in (CLEANUP, REPORT, DEPLOY, GATES, CASES, RECIPES) or not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha):
        raise ValueError("Invalid project policy reference")

    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", "--no-lazy-fetch", *args],
                                       cwd=repo, timeout=20, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)

    try:
        entry = git("ls-tree", "-l", sha, "--", path)
        if not entry:
            return None
        fields = entry.split()
        if fields[:2] != [b"100644", b"blob"] or int(fields[3]) > LIMIT:
            raise ValueError("Unsafe " + path)
        body = git("cat-file", "blob", fields[2].decode("ascii"))
    except subprocess.CalledProcessError as exc:
        if not remote:
            raise ValueError("Unavailable " + path) from exc
        row = remote(f"contents/{path}?ref={sha}")
        if (not isinstance(row, dict) or row.get("type") != "file" or row.get("path") != path
                or row.get("encoding") != "base64" or not isinstance(row.get("content"), str)
                or len(row["content"]) > 2 * LIMIT):
            raise ValueError("Invalid remote " + path)
        body = base64.b64decode(row["content"].replace("\n", ""), validate=True)
    return _decode(body, path)


def deployment(doc=None):
    if doc is None:
        return dict(format="mtw-deploy-v1", target="dev", default_mode="local", environments={
            k: dict(host=v, path="/api/deploy-info") for k, v in APPROVED_HOSTS.items()})
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-deploy-v1"
            or doc.get("target") != "dev" or doc.get("default_mode") not in ("local", "remote")
            or not isinstance(doc.get("environments"), dict) or doc["target"] not in doc["environments"]):
        raise ValueError("Invalid " + DEPLOY)
    for branch, row in doc["environments"].items():
        if (branch not in APPROVED_HOSTS or not isinstance(row, dict) or set(row) != {"host", "path"}
                or row["host"] != APPROVED_HOSTS[branch] or not isinstance(row["path"], str)
                or not re.fullmatch(r"/api/(?:[a-z0-9_-]+/)*deploy-info", row["path"])):
            raise ValueError("Unapproved deployment endpoint")
    return doc


def environment(spec):
    return spec["environments"][spec["target"]]


def for_summary(state):
    from general_quality import local_tip
    if not state.get("repo_dir") or not (Path(state["repo_dir"]) / ".git").exists():
        return deployment()
    return deployment(revision(state["repo_dir"], local_tip(state), DEPLOY))


def component(name):
    return isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_][\w-]{0,80}", name)


def spec_name(name):
    return isinstance(name, str) and re.fullmatch(r"[\w-]+\.spec\.ts", name)


def playwright_config(path):
    return isinstance(path, str) and re.fullmatch(r"tests/playwright/playwright(?:\.[\w-]+)+\.ts", path)


def titles(values):
    return (isinstance(values, list) and 1 <= len(values) <= 128
            and all(isinstance(v, str) and 0 < len(v) <= 250 and v.isprintable() for v in values)
            and len(set(values)) == len(values))


def directory(repo, relative):
    root = Path(repo).resolve()
    target = root / relative
    if not target.is_relative_to(root) or target.resolve() != target:
        raise ValueError("Unsafe project directory")
    return Path(repo) / relative
