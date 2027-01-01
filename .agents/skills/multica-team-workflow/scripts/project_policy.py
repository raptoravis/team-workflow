"""Bounded, read-only policy inputs from immutable project trees."""
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess

from qa_setup import _unique


PROJECT = ".mtw/project.json"
ACCOUNTS = ".mtw/qa/accounts.json"
RESOURCES = ".mtw/qa/resources.json"
LAYOUT = ".mtw/qa/layout.json"
SERVER = ".mtw/qa/server.json"
RSI_GUIDE = ".mtw/roles/rsi.md"
CAPABILITIES = frozenset({"qa_cases", "verify_recipes", "rsi_guidance", "checks", "test_gates", "deployment"})
# The registered live adapter remains a separate host authorization, never a project setting.
LIVE_DOKI = ("github.com/raptoravis/dokiworlds", "dev")
CLEANUP = ".mtw/cleanup.json"
REPORT = ".mtw/report.json"
DEPLOY = ".mtw/deploy.json"
GATES = ".mtw/tests/gates.json"
REGRESSION = ".mtw/tests/regression.json"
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
    if path not in (ACCOUNTS, RESOURCES, LAYOUT, SERVER, PROJECT, RSI_GUIDE, CLEANUP, REPORT, DEPLOY, GATES, REGRESSION, CASES, RECIPES) or not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha):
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
    if path == RSI_GUIDE:
        if not 0 < len(body) <= 8192 or b"\0" in body:
            raise ValueError("Invalid RSI guidance")
        return body.decode("utf8").strip()
    return _decode(body, path)


def guidance(value):
    """Bounded descriptive text. Never parsed as argv, grants or worker settings."""
    if (not isinstance(value, str) or not value.strip() or len(value) > 8192
            or any(not c.isprintable() and c not in "\n\r\t" for c in value)):
        raise ValueError("Invalid project guidance")
    return value


def capabilities(doc, repository, branch):
    if doc is None:
        return frozenset()
    if (not isinstance(doc, dict) or set(doc) != {"format", "repository", "branch", "capabilities"}
            or doc["format"] != "mtw-project-v1" or not repository or not branch
            or (doc["repository"], doc["branch"]) != (repository, branch)):
        raise ValueError("Project manifest identity mismatch")
    names = doc["capabilities"]
    if (not isinstance(names, list) or not all(isinstance(x, str) and x in CAPABILITIES for x in names)
            or len(set(names)) != len(names)):
        raise ValueError("Invalid project capabilities")
    return frozenset(names)


def enabled(repo, sha, repository, branch, capability):
    return capability in capabilities(revision(repo, sha, PROJECT), repository, branch)


def catalog_capabilities(index, read):
    if "project" not in index:
        return frozenset()
    if index["project"] != PROJECT:
        raise ValueError("Unexpected project manifest reference")
    return capabilities(read(PROJECT), index.get("repository"), index.get("branch"))



def deployment(doc=None):
    if doc is None:
        return dict(format="mtw-deploy-v1", target=LIVE_DOKI[1], default_mode="local", environments={
            k: dict(host=v, path="/api/deploy-info") for k, v in APPROVED_HOSTS.items()})
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-deploy-v1"
            or doc.get("target") != LIVE_DOKI[1] or doc.get("default_mode") not in ("local", "remote")
            or not isinstance(doc.get("environments"), dict) or doc["target"] not in doc["environments"]):
        raise ValueError("Invalid " + DEPLOY)
    for branch, row in doc["environments"].items():
        if (branch not in APPROVED_HOSTS or not isinstance(row, dict) or set(row) != {"host", "path"}
                or row["host"] != APPROVED_HOSTS[branch] or not isinstance(row["path"], str)
                or not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", row["path"])):
            raise ValueError("Unapproved deployment endpoint")
    origin = "https://" + doc["environments"][doc["target"]]["host"]
    if doc.get("qa_origin", origin) != origin:
        raise ValueError("Unapproved QA origin")
    return doc


def environment(spec):
    return spec["environments"][spec["target"]]


def summary_enabled(state):
    if (state["repository"], state["branch"]) == LIVE_DOKI:
        return True
    from general_quality import local_tip
    repo = state.get("repo_dir")
    if not repo or not (Path(repo) / ".git").exists():
        return False
    return enabled(repo, local_tip(state), state["repository"], state["branch"], "deployment")


def for_summary(state):
    from general_quality import local_tip
    if not state.get("repo_dir") or not (Path(state["repo_dir"]) / ".git").exists():
        return deployment()
    tip = local_tip(state)
    doc = revision(state["repo_dir"], tip, DEPLOY)
    if (state["repository"], state["branch"]) != LIVE_DOKI:
        if not doc or not enabled(state["repo_dir"], tip, state["repository"], state["branch"], "deployment"):
            raise ValueError("Missing project deployment policy")
        return portable_deployment(doc, state)
    return deployment(doc)


def portable_deployment(doc, state):
    # Egress is host-owned. A repository cannot add its own network destinations.
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-deploy-v1" or doc.get("target") != state["branch"]
            or not isinstance(doc.get("environments"), dict) or state["branch"] not in doc["environments"]):
        raise ValueError("Invalid deployment policy")
    approved = state.get("approved_deployment_hosts", [])
    if not isinstance(approved, list) or not all(isinstance(host, str) for host in approved):
        raise ValueError("Invalid host deployment grants")
    for name, endpoint in doc["environments"].items():
        if (not isinstance(endpoint, dict) or not component(name)
                or not isinstance(endpoint.get("host"), str)
                or not re.fullmatch(r"[a-zA-Z0-9.-]+", endpoint["host"])
                or endpoint["host"] not in approved
                or not isinstance(endpoint.get("path"), str)
                or not re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)+", endpoint["path"])):
            raise ValueError("Unauthorized project deployment endpoint")
    return doc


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
