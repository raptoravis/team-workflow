"""Verify an exact GitHub PR revision, then verify the published result."""

import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

from checks import run_checks
from evidence import STAGES, reviewed_revision, valid_ticket, verification_stage
from multica_api import cli, labels, meta, put, tags
from setup_workflow import git, parse_repo_url


def clean(repo):
    if git(repo, "status", "--porcelain"):
        raise ValueError("Dirty worktree. Preserve changes and resolve manually.")


def sync(repo, branch, remote=None):
    clean(repo)
    git(repo, "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    if remote:
        if git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{remote}"):
            git(repo, "fetch", "origin", f"+refs/heads/{remote}:refs/remotes/origin/{remote}")
        elif git(repo, "for-each-ref", "--format=%(refname)", f"refs/remotes/origin/{remote}"):
            git(repo, "update-ref", "-d", f"refs/remotes/origin/{remote}")
    return git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{branch}")


def prepare(repo, branch, remote=None, name=None):
    base = sync(repo, branch, remote)
    if not remote:
        git(repo, "checkout", "--detach", base)
        return
    local = f"mtw/{name}/{remote}"
    upstream = f"refs/remotes/origin/{remote}"
    refs = git(
        repo, "for-each-ref", "--format=%(refname)", upstream, "refs/heads/" + local
    ).splitlines()
    if "refs/heads/" + local in refs:
        git(repo, "switch", local)
        if upstream in refs:
            git(repo, "merge", "--ff-only", upstream)
    else:
        git(repo, "switch", "--no-track", "-c", local, upstream if upstream in refs else base)
    print("Remote PR branch:", remote)


def github(repo, *args):
    return subprocess.check_output(
        ["gh", *args], cwd=repo, encoding="utf-8", timeout=120, stdin=subprocess.DEVNULL
    )


def verify_github_origin(repo):
    origin = parse_repo_url(git(repo, "remote", "get-url", "origin"))
    gh_repo = json.loads(github(repo, "repo", "view", "--json", "url"))
    if parse_repo_url(gh_repo["url"]) != origin:
        raise ValueError("gh target repository does not match git origin")


def required_checks(repo, pr):
    pr_str = str(pr)
    if not re.fullmatch(r"[1-9][0-9]*", pr_str):
        raise ValueError("Invalid PR number")
    # gh may return non-zero with structured results for failed or pending checks.
    try:
        raw = github(repo, "pr", "checks", pr_str, "--required", "--json", "bucket")
    except subprocess.CalledProcessError as error:
        if error.returncode not in (1, 8) or not error.output:
            raise
        try:
            checks = json.loads(error.output)
        except json.JSONDecodeError:
            raise error from None
        if any(c.get("bucket") in ("fail", "cancel") for c in checks):
            return False
        raise
    checks = json.loads(raw)
    if any(c.get("bucket") in ("fail", "cancel") for c in checks):
        return False
    if (not checks or any(c.get("bucket") not in ("pass", "skipping") for c in checks)
            or not any(c.get("bucket") == "pass" for c in checks)):
        raise ValueError("Required CI is missing or not green")
    return True


def view(repo, pr, branch, remote):
    pr_str = str(pr)
    if not re.fullmatch(r"[1-9][0-9]*", pr_str):
        raise ValueError("Invalid PR number")
    verify_github_origin(repo)
    item = json.loads(
        github(
            repo,
            "pr",
            "view",
            pr_str,
            "--json",
            "baseRefName,headRefName,headRefOid,isCrossRepository,state,mergeCommit,isDraft",
        )
    )
    if (
        item["baseRefName"] != branch
        or item["headRefName"] != remote
        or item["isCrossRepository"]
        or item["isDraft"]
    ):
        raise ValueError("Expected a ready same-repository issue PR targeting the configured base")
    return item


def test_revision(repo, sha, commands, check_owner):
    clean(repo)
    tree = git(repo, "rev-parse", sha + "^{tree}")
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp).resolve()
        git(snapshot, "init", "--quiet")
        git(snapshot, "fetch", "--no-tags", "--depth=1", str(Path(repo).resolve()), sha)
        # Docker materializes on Linux; host execution uses the host's Git capabilities.
        options = (("autocrlf", "false"),)
        if commands[0] is not None:
            options += (("symlinks", "true"), ("filemode", "true"))
        for option, value in options:
            git(snapshot, "config", "core." + option, value)
        if git(snapshot, "rev-parse", "FETCH_HEAD") != sha:
            raise ValueError("Unexpected snapshot revision")
        if not run_checks(snapshot / ".git", sha, commands, check_owner):
            return None
    return tree


def review_revision(repo, branch, item, remote):
    info = view(repo, meta(item, "pr"), branch, remote)
    if info["state"] != "OPEN":
        raise ValueError("Review requires an open PR")
    base = sync(repo, branch, remote)
    head = info["headRefOid"]
    if git(repo, "rev-parse", f"refs/remotes/origin/{remote}") != head:
        raise ValueError("PR moved during review fetch")
    if view(repo, meta(item, "pr"), branch, remote) != info:
        raise ValueError("PR changed during review")
    return f"{meta(item, 'ticket')}:{meta(item, 'pr')}:{base}:{head}", head


def verify(repo, branch, item, remote, commands, check_owner, merge):
    key, pr = item["id"], meta(item, "pr")
    if not verification_stage(item):
        raise ValueError("Expected exactly one verification stage")
    if not pr.isdigit():
        raise ValueError("Missing PR number")
    ticket = meta(item, "ticket")
    if (
        not valid_ticket(ticket, "verify", item.get("assignee_id"))
        or ticket == meta(item, "reviewed").partition(":")[0]
    ):
        raise ValueError("Expected a separate verification ticket")
    info = view(repo, pr, branch, remote)
    base = sync(repo, branch, remote if info["state"] == "OPEN" else None)
    head = info["headRefOid"]
    reviewed = reviewed_revision(item)
    if not reviewed or reviewed[1] != head:
        if info["state"] == "OPEN":
            return "outdated"
        raise ValueError("Missing Reviewbot approval for merged PR revision")
    if info["state"] == "OPEN" and reviewed[0] != base:
        return "outdated"
    tested = None
    if info["state"] == "OPEN":
        if "mtw:verify:stage-2" in tags(item):
            raise ValueError("Unexpected open PR during post-merge recovery")
        if git(repo, "rev-parse", f"refs/remotes/origin/{remote}") != head:
            raise ValueError("PR moved during fetch")
        if git(repo, "merge-base", head, base) != base:
            print("Update PR with current base before review")
            return "outdated"
        tested = test_revision(repo, head, commands, check_owner)
        passed = bool(tested) and required_checks(repo, pr)
        current_base = sync(repo, branch, remote)
        current = view(repo, pr, branch, remote)
        if current["state"] != "OPEN":
            raise ValueError("PR no longer open. Revalidate.")
        if current_base != base or current != info:
            return "outdated"
        if not passed:
            return "reject"
        check_owner()
        put(key, "tested", f"{pr}:{base}:{head}:{tested}")
        if not merge:
            print("Stage 1 passed. Explicit --merge required to publish.")
            return None
        check_owner()
        merge_error = None
        try:
            github(repo, "pr", "merge", pr, "--merge", "--match-head-commit", head)
        except subprocess.CalledProcessError as exc:
            merge_error = exc
        for delay in (0, 1, 2):
            if delay:
                time.sleep(delay)
            info = view(repo, pr, branch, remote)
            if info["state"] == "MERGED" and info.get("mergeCommit"):
                merge_error = None
                break
        if merge_error is not None and (info["state"] != "MERGED" or not info.get("mergeCommit")):
            raise merge_error
    if info["state"] != "MERGED" or not info.get("mergeCommit"):
        raise ValueError("Merge not confirmed. Leave issue open.")
    if info["headRefOid"] != head:
        print("Merged head differs from the reviewed revision. Manual review required.")
        return "human"
    merged = info["mergeCommit"]["oid"]
    tip = sync(repo, branch)
    if git(repo, "merge-base", merged, tip) != merged:
        raise ValueError("Merge is not on target branch")
    check_owner()
    put(key, "merged", f"{pr}:{merged}")
    published = git(repo, "rev-parse", merged + "^{tree}")
    stage, revisions = "1", [head]
    if not tested or published != tested or tip != merged:
        catalog = labels()
        check_owner()
        if "mtw:verify:stage-2" not in tags(item):
            cli("issue", "label", "add", key, catalog["mtw:verify:stage-2"])
        if "mtw:verify:stage-1" in tags(item):
            cli("issue", "label", "remove", key, catalog["mtw:verify:stage-1"])
        # Advance the local expectation only after our own label writes. The
        # ownership callback reads the issue again, including before each test.
        item["labels"] = [x for x in item["labels"] if x["name"] not in STAGES] + [
            {"name": "mtw:verify:stage-2"}
        ]
        check_owner()
        stage, revisions = "2", []
        # Test both the actual merge and the newest integration if main advanced.
        for sha in dict.fromkeys([merged, tip]):
            if not test_revision(repo, sha, commands, check_owner):
                if sync(repo, branch) != tip:
                    raise ValueError("Base moved during post-merge tests. Re-run verification.")
                return "regression"
            revisions.append(sha)
    if sync(repo, branch) != tip:
        raise ValueError("Base moved during post-merge tests. Re-run verification.")
    check_owner()
    put(key, "verified", f"{ticket}:{pr}:{merged}:{tip}:{published}:{stage}:{','.join(revisions)}")
    return "passed"
