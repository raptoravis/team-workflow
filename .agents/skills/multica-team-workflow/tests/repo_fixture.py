"""Read-only seed for a contract run. Each test owns its checkout, index and refs."""
import atexit
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from setup_workflow import ROOT, git, repository_id


_template = None


@lru_cache(maxsize=1)
def _host_capabilities():
    from execution_environment import local_capabilities
    return local_capabilities()


def use_host_capabilities(case):
    """Installation fixtures share one real host probe, with independent results.

    Tool discovery and host changes are exercised by test_execution_environment
    and WorkerEnvironmentRendering. Installation scenarios keep a stable host;
    repeatedly searching PATH for every rendered worker only repeats that setup.
    """
    import setup_workflow
    observed = _host_capabilities()
    case.enterContext(patch.object(setup_workflow, "local_capabilities",
                                  side_effect=lambda: deepcopy(observed)))


def create_seed(root, source=ROOT):
    try:
        branch = git(source, "branch", "--show-current") or "main"
    except RuntimeError:
        # Snapshot-based test runs do not include the source repository's .git.
        branch = "main"
    bare = root / "seed.git"
    work = root / "work"
    template = root / "template"
    git(root, "init", "--template=", f"--initial-branch={branch}", str(work))
    git(work, "config", "user.name", "Workflow Fixture")
    git(work, "config", "user.email", "fixture@localhost")
    (work / ".gitignore").write_text(".multica\n", encoding="utf-8")
    (work / "README.md").write_text("# Fixture\n", encoding="utf-8")
    git(work, "add", ".gitignore", "README.md")
    git(work, "commit", "-m", "initial")
    (work / "README.md").write_text("# Fixture\nReady.\n", encoding="utf-8")
    git(work, "commit", "-am", "second")
    git(root, "clone", "--template=", "--bare", str(work), str(bare))
    # These tiny disposable checkouts never need automatic maintenance on fetch.
    git(root, "clone", "--template=", "-c", "maintenance.auto=false", str(bare), str(template))
    # --template= omits sample hooks and also the directory used by local excludes.
    (template / ".git" / "info").mkdir(exist_ok=True)
    return template


def use_seed(template):
    global _template
    _template = Path(template)
    seed_identity.cache_clear()
    _seed_probe.cache_clear()


def seed():
    if _template is None:  # Direct unittest runs outside contracts.py.
        tmp = tempfile.TemporaryDirectory()
        atexit.register(tmp.cleanup)
        use_seed(create_seed(Path(tmp.name)))
    return _template


def clone_fixture(target):
    shutil.copytree(seed(), target, copy_function=shutil.copyfile)


@lru_cache(maxsize=1)
def seed_identity():
    """For setup only, before a checkout changes branch or replaces its origin."""
    return repository_id(seed()), git(seed(), "branch", "--show-current")


@lru_cache(maxsize=16)
def _seed_probe(probe, workspace, project, allow_local_ref):
    repository, branch = seed_identity()
    state = dict(workspace=workspace, project=project, repo_dir=str(seed()),
                 repository=repository, branch=branch)
    return probe(state, allow_local_ref=allow_local_ref)


def use_seed_probes(case, repo):
    """Reuse the two real branch probes in Multica fixtures with an immutable origin.

    Only these fixtures keep the template's origin and branch throughout provisioning.
    A scenario pointing at a different checkout, repository or branch reads it normally.
    """
    import native

    repository, branch = seed_identity()
    git_dir = repo / ".git"
    config = (git_dir / "config").read_bytes()
    packed_path = git_dir / "packed-refs"
    packed = packed_path.read_bytes() if packed_path.is_file() else None
    tracking_ref = git_dir / "refs" / "remotes" / "origin" / branch

    def cached(probe):
        def read(state, *, allow_local_ref):
            if (state.get("repo_dir") == str(repo)
                    and state.get("repository") == repository and state.get("branch") == branch
                    and packed is not None and not tracking_ref.exists()
                    and (git_dir / "config").is_file() and (git_dir / "config").read_bytes() == config
                    and packed_path.is_file() and packed_path.read_bytes() == packed):
                return deepcopy(_seed_probe(probe, state["workspace"], state["project"], allow_local_ref))
            return probe(state, allow_local_ref=allow_local_ref)
        return read

    for name in ("catalog_needs_bootstrap", "verify_skill_needs_bootstrap"):
        case.enterContext(patch.object(native, name, cached(getattr(native, name))))
