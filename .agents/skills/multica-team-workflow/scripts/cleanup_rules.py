"""Project cleanup declarations from the verified target revision.

Only literal paths in supported output families can be declared. Never accept
shell commands, Git pathspecs, globs, or repository-supplied regular expressions.
"""
import re
from pathlib import PurePosixPath

import project_policy

TEST_CACHES = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
DEPENDENCIES = frozenset({"node_modules", ".venv"})
SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
_KEYS = {"format", "generated", "ignored_outputs", "recoverable_caches", "verify_cache_prefix",
         "empty_only", "playwright_results", "sqlite", "test_caches", "dependencies"}
_DIR = r"(?:[a-zA-Z0-9_][a-zA-Z0-9_-]*/)*"
_CACHE = _DIR + r"(?:node_modules|\.venv|\.next(?:-e2e|-run-all)?)/"
_OUTPUT = _CACHE + "|" + _DIR + r"(?:next-env\.d\.ts|tsconfig\.tsbuildinfo)"
_GENERATED = _DIR + r"src/" + _DIR + r"[a-zA-Z0-9_-]+\.generated\.(?:json|ts)"


def _require(condition):
    if not condition:
        raise ValueError("Invalid .mtw/cleanup.json")


def _path(value, pattern):
    _require(isinstance(value, str) and len(value) <= 240 and re.fullmatch(pattern, value))
    for piece in PurePosixPath(value).parts:
        _require(not re.fullmatch(r"(?i)(con|nul|prn|aux|lpt\d|com\d)(?:\..*)?", piece))
    return value


def _names(values, allowed):
    _require(isinstance(values, list) and all(isinstance(s, str) and s in allowed for s in values))
    _require(len(set(values)) == len(values))
    return frozenset(values)


def _paths(values, pattern):
    _require(isinstance(values, list) and len(values) <= 64)
    paths = frozenset(_path(value, pattern) for value in values)
    _require(len(paths) == len(values))
    return paths


def parse(doc):
    if doc is None:
        doc = {"format": "mtw-cleanup-v1"}
    _require(isinstance(doc, dict) and doc.get("format") == "mtw-cleanup-v1" and not set(doc) - _KEYS)
    rules = dict(
        generated=_paths(doc.get("generated", []), _GENERATED),
        outputs=_paths(doc.get("ignored_outputs", []), _OUTPUT),
        recover=_paths(doc.get("recoverable_caches", []), _CACHE),
        empty=_paths(doc.get("empty_only", []), r"(?:\.yunxing/|" + _DIR + r")validation/"),
        tests=_names(doc.get("test_caches", list(TEST_CACHES)), TEST_CACHES),
        dependencies=_names(doc.get("dependencies", list(DEPENDENCIES)), DEPENDENCIES),
        digest=project_policy.digest(doc),
    )
    for cache in rules["recover"]:
        _require(cache in rules["outputs"] or PurePosixPath(cache).name in rules["dependencies"])
    if "verify_cache_prefix" in doc:
        rules["verify"] = _path(doc["verify_cache_prefix"], _DIR + r"\.next-verify-")
    if "playwright_results" in doc:
        rules["results"] = _path(doc["playwright_results"], _DIR + r"test-results/")
    if "sqlite" in doc:
        db = doc["sqlite"]
        _require(isinstance(db, dict) and set(db) == {"directory", "preserve", "temporary"})
        rules["database"] = _path(db["directory"], _DIR + "data/")
        rules["preserve"] = _path(db["preserve"], r"[a-zA-Z0-9_][a-zA-Z0-9_-]*\.db")
        rules["temporary"] = _names(db["temporary"], {"pytest-import", "issue-e2e"})
        _require(not re.fullmatch(r"(?:pytest-import(?:-gw[0-9]+)?|.+-e2e-[0-9]+)\.db", rules["preserve"]))
    return rules


def load(repo, target_sha):
    return parse(project_policy.revision(repo, target_sha, project_policy.CLEANUP))


def temporary_database(name, issue, rules):
    if "pytest-import" in rules["temporary"] and re.fullmatch(
            r"pytest-import(?:-gw[0-9]+)?\.db(?:-shm|-wal|-journal)?", name):
        return True
    prefix = issue.lower().replace("-", "")
    return bool("issue-e2e" in rules["temporary"] and re.fullmatch("[a-z0-9]+", prefix)
                and re.fullmatch(prefix + r"-e2e-[0-9]+\.db(?:-shm|-wal|-journal)?", name))


def preserved_files(rules):
    return {rules["preserve"] + suffix for suffix in SQLITE_SUFFIXES}
