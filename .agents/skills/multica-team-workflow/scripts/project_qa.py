"""Isolated, explicitly approved QA for projects without a live account adapter."""
import json
from pathlib import Path
import re
import tempfile

from checks import load_checks_spec
import project_policy as policy
from runtime_bundle import installed_home
from setup_workflow import git, repository_id


def installation(repo):
    home = installed_home(__file__)
    if home is None:
        raise ValueError("Project QA needs an installed worker")
    candidates = [home / "native.json", home / "team.json", *home.glob("local-node-*.json")]
    matches = set()
    for file in candidates:
        if not file.is_file() or file.resolve() != file:
            continue
        data = json.loads(file.read_text(encoding="utf-8-sig"))
        if data.get("repo_dir") and Path(data["repo_dir"]).resolve() == repo:
            matches.add((data.get("repository"), data.get("branch")))
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous QA installation")
    repository, branch = matches.pop()
    if not repository or not branch or repository_id(repo) != repository or repository == policy.LIVE_DOKI[0]:
        raise ValueError("Unapproved project identity")
    return home, repository, branch


def status(repo):
    repo = Path(repo).resolve()
    _, _, branch = installation(repo)
    ref = "refs/heads/" + branch
    git(repo, "check-ref-format", ref)
    sha, name = git(repo, "ls-remote", "--exit-code", "origin", ref, timeout=20).split()
    if not re.fullmatch("[0-9a-f]{40}", sha) or name != ref:
        raise ValueError("Invalid QA branch head")
    return dict(catalog_sha=sha, deployed_sha=sha, mode="project", branch=branch)


def plan(repo, sha, repository, branch, cases, host):
    enabled = policy.capabilities(policy.revision(repo, sha, policy.PROJECT), repository, branch)
    if not {"qa_cases", "checks"} <= enabled or host.get("executor") != "host":
        raise ValueError("Missing project QA grants")
    spec = policy.adapter(repo, sha, repository, branch)
    if spec["adapter"] != "project" or not cases or len(set(cases)) != len(cases) or len(cases) > 32:
        raise ValueError("Invalid project QA selection")
    approved = host.get("allowed_commands", [])
    selected = []
    for case in cases:
        steps = spec["cases"].get(case)
        if not policy.component(case) or not isinstance(steps, list) or not 1 <= len(steps) <= 12:
            raise ValueError("Unregistered QA case")
        for step in steps:
            if (not isinstance(step, dict) or set(step) != {"argv", "timeout"}
                    or type(step["timeout"]) is not int or not 1 <= step["timeout"] <= 1200
                    or step["argv"] not in approved):
                raise ValueError("QA command not explicitly approved")
            selected.append((case, step["argv"], step["timeout"]))
    return selected


def execute(repo, cases, expected_sha, before):
    from isolated_qa import clean_env, extract_paths, run
    from qa_snapshot import _checkout
    repo = Path(repo).resolve()
    home, repository, branch = installation(repo)
    if not expected_sha or before["deployed_sha"] != expected_sha or before != status(repo):
        raise ValueError("QA target changed")
    host = load_checks_spec(home / "checks.json")
    with tempfile.TemporaryDirectory(prefix="mtw-project-qa-") as temp:
        root = Path(temp).resolve()
        if root.is_relative_to(repo) or root.is_relative_to(home):
            raise ValueError("QA temporary root inside checkout")
        source = repo
        try:
            git(repo, "--no-replace-objects", "--no-lazy-fetch", "cat-file", "-e", expected_sha + "^{commit}")
        except RuntimeError:
            source = root / "mirror"
            source.mkdir()
            _checkout(source, repo, repository, "refs/heads/" + branch, expected_sha, False)
        steps = plan(source, expected_sha, repository, branch, cases, host)
        src = root / "source"
        extract_paths(source, src, expected_sha, ["."])
        env = clean_env(root)
        for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA"):
            env[name] = str(root)
        rows = {case: dict(steps=0) for case in cases}
        for case, argv, timeout in steps:
            if host != load_checks_spec(home / "checks.json"):
                raise ValueError("QA authorization changed")
            if run(argv, src, env, timeout=timeout).returncode:
                raise ValueError("Project QA check failed")
            rows[case]["steps"] += 1
        if before != status(repo) or host != load_checks_spec(home / "checks.json"):
            raise ValueError("QA version or authorization changed")
    return dict(suite="mtw-project-qa-v1", version=before, cases=rows, passed=True,
                environment="disposable_checkout")
