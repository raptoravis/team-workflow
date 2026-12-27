"""Resolve CLI QA against a live branch without writing to the shared bootstrap."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from native_contract import valid_sha
from publisher_check import check_origin


def _git(repo, *args, check=True, origin=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if origin is not None:
        env["MTW_QA_ORIGIN"] = origin
    result = subprocess.run(
        ["git", "--no-lazy-fetch", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
        timeout=120, capture_output=True, encoding="utf8", errors="replace",
        env=env,
    )
    if check and result.returncode:
        raise RuntimeError(f"git {args[0]} failed ({result.returncode})")
    return result.returncode, result.stdout.strip(), ""


def snapshot(bootstrap, repository, branch, *, tested=None, parent=None):
    if any(os.environ.get(k) for k in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                                       "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")):
        raise ValueError("unexpected_git_override")
    bootstrap = Path(bootstrap).resolve(strict=True)
    if Path(_git(bootstrap, "rev-parse", "--show-toplevel")[1]).resolve() != bootstrap:
        raise ValueError("invalid_bootstrap")
    check_origin(bootstrap, repository, git=_git)
    ref = f"refs/heads/{branch}"
    _git(bootstrap, "check-ref-format", ref)
    answer = _git(bootstrap, "ls-remote", "--exit-code", "origin", ref)[1]
    sha, _, name = answer.partition("\t")
    if not valid_sha(sha) or name != ref:
        raise ValueError("invalid_remote_tip")
    if tested == sha:
        return dict(status="unchanged", sha=sha)

    # Never copy config, untracked files or the bootstrap's checkout. Only import
    # the requested commit and its history into the new repository.
    base = Path(parent or tempfile.gettempdir()).resolve(strict=True)
    common = Path(_git(bootstrap, "rev-parse", "--path-format=absolute", "--git-common-dir")[1]).resolve()
    if base.is_relative_to(bootstrap) or base.is_relative_to(common.parent):
        raise ValueError("snapshot_inside_repository")
    cached = _git(bootstrap, "cat-file", "-t", sha, check=False)[1] == "commit"
    directory = tempfile.TemporaryDirectory(prefix="mtw-qa-", dir=base, delete=False)
    dest = Path(directory.name)
    try:
        _checkout(dest, bootstrap, repository, ref, sha, cached)
    except BaseException:
        if dest.resolve() == dest and dest.parent == base:
            directory.cleanup()
        raise
    return dict(status="ready", sha=sha, path=str(dest), source="local" if cached else "remote")


def _checkout(dest, bootstrap, repository, ref, sha, cached):
    _git(dest, "init", "--quiet", "--template=")
    if cached:
        _git(dest, "fetch", "--no-tags", "--refmap=", str(bootstrap), sha)
    else:
        # Do not put an origin URL (potentially authenticated) on the command line
        # or persist it in the snapshot. Use Git's own credential handling.
        url = _git(bootstrap, "remote", "get-url", "origin")[1]
        if repository.startswith("local-") and not url.startswith("file://"):
            url = str((bootstrap / url).resolve())
        _git(dest, "--config-env=remote.origin.url=MTW_QA_ORIGIN", "fetch", "--no-tags",
             "--refmap=", "origin", ref, origin=url)
    if _git(dest, "rev-parse", "FETCH_HEAD")[1] != sha:
        raise RuntimeError("remote_tip_changed")
    _git(dest, "checkout", "--quiet", "--detach", sha)
    if _git(dest, "rev-parse", "HEAD")[1] != sha:
        raise RuntimeError("snapshot_head_mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--tested", help="Already tested SHA. Only prepare a new snapshot on drift.")
    parser.add_argument("--parent", help="Existing temporary directory outside the repository.")
    args = parser.parse_args()
    try:
        result = snapshot(**vars(args))
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        parser.exit(1, (str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "snapshot_unavailable") + "\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
