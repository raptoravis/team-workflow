"""Local Git fixtures for CLI QA. No network or platform credentials."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import qa_snapshot
import repo_fixture
from setup_workflow import git, repository_id


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "seed"
        repo_fixture.clone_fixture(self.repo)
        self.branch = git(self.repo, "branch", "--show-current")
        self.tip = git(self.repo, "rev-parse", "HEAD")
        self.bootstrap = self.root / "qa"
        git(self.repo, "worktree", "add", "--detach", str(self.bootstrap), "HEAD~1")
        self.original = git(self.bootstrap, "rev-parse", "HEAD")
        self.config = dict(bootstrap=self.bootstrap, repository=repository_id(self.bootstrap),
                           branch=self.branch, parent=self.root)

    def test_lagging_bootstrap_uses_exact_local_commit_without_writing_shared_refs(self):
        (self.bootstrap / "local-only").write_text("private")
        refs = git(self.repo, "show-ref")
        result = qa_snapshot.snapshot(**self.config)
        self.assertEqual(result["source"], "local")
        self.assertEqual(result["sha"], self.tip)
        dest = Path(result["path"])
        self.assertEqual(git(dest, "rev-parse", "HEAD"), self.tip)
        self.assertEqual(git(dest, "branch", "--show-current"), "")
        self.assertFalse((dest / "local-only").exists())
        self.assertEqual(git(self.repo, "show-ref"), refs)
        self.assertEqual(git(self.bootstrap, "rev-parse", "HEAD"), self.original)
        self.assertEqual(qa_snapshot.snapshot(**self.config, tested=self.tip),
                         dict(status="unchanged", sha=self.tip))

    def test_remote_advance_missing_object_is_fetched_only_in_new_repository(self):
        upstream = self.root / "upstream"
        git(self.repo, "clone", "--no-hardlinks", str(self.repo), str(upstream))
        git(upstream, "-c", "user.name=Fixture", "-c", "user.email=test@localhost",
            "commit", "--allow-empty", "-m", "new tip")
        new_tip = git(upstream, "rev-parse", "HEAD")
        git(self.repo, "remote", "set-url", "origin", str(upstream))
        self.config["repository"] = repository_id(self.bootstrap)
        result = qa_snapshot.snapshot(**self.config, tested=self.tip)
        self.assertEqual(result["source"], "remote")
        self.assertEqual(result["sha"], new_tip)
        self.assertEqual(git(result["path"], "rev-parse", "HEAD"), new_tip)
        self.assertEqual(git(result["path"], "remote"), "")
        self.assertNotEqual(qa_snapshot._git(self.bootstrap, "cat-file", "-t", new_tip, check=False)[0], 0)
        self.assertEqual(git(self.bootstrap, "rev-parse", "HEAD"), self.original)

    def test_moving_target_cannot_publish_an_unverified_snapshot(self):
        real = qa_snapshot._git

        def changed(path, *args, **kwargs):
            if args == ("rev-parse", "FETCH_HEAD"):
                return 0, self.original, ""
            return real(path, *args, **kwargs)

        with patch.object(qa_snapshot, "_git", changed), self.assertRaisesRegex(RuntimeError, "remote_tip_changed"):
            qa_snapshot.snapshot(**self.config)
        self.assertEqual(list(self.root.glob("mtw-qa-*")), [])

    def test_refuses_wrong_origin_and_in_tree_snapshots(self):
        with self.assertRaisesRegex(ValueError, "origin_repository_mismatch"):
            qa_snapshot.snapshot(**dict(self.config, repository="local-wrong"))
        for parent in (self.repo, self.bootstrap):
            with self.assertRaisesRegex(ValueError, "snapshot_inside_repository"):
                qa_snapshot.snapshot(**dict(self.config, parent=parent))
        with patch.dict("os.environ", GIT_WORK_TREE=str(self.repo)):
            with self.assertRaisesRegex(ValueError, "unexpected_git_override"):
                qa_snapshot.snapshot(**self.config)
