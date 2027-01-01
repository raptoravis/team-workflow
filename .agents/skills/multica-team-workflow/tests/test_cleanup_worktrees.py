import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup_worktrees as sweep
import worktree_recovery as recovery
from repo_fixture import clone_fixture
from setup_workflow import git, install


class WorktreeCleanup(unittest.TestCase):
    def setUp(self):
        from repo_fixture import use_host_capabilities, use_runtime_fixture
        use_host_capabilities(self)
        use_runtime_fixture(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "my repo"
        clone_fixture(self.repo)
        # Every remote mutation stays inside this test's private bare repository.
        self.origin = root / "origin.git"
        git(root, "clone", "--bare", str(self.repo), str(self.origin))
        git(self.repo, "remote", "set-url", "origin", str(self.origin))
        self.home = root / ".multica" / "cache" / "demo"
        self.home.mkdir(parents=True)
        config = install(argparse.Namespace(
            repo_dir=self.repo, state_dir=self.home, workspace="ws", project="project",
            branch=git(self.repo, "branch", "--show-current"), member="me", tech_lead="lead",
            dev_engines="codex", qa_engines="", review_engines="", verify_engines=""), preview=True)
        self.repository = config["repository"]
        node, = config["agents"]
        node.update(agent_id="dev")
        config.update(owner="me", bindings={node["agent_name"]: "runtime"})
        self.manifest = self.home / "local-node-me.json"
        self.manifest.write_text(json.dumps(config), encoding="utf8")
        self.policy = node["issue_workspace_policy"]
        self.root = Path(self.policy["root"])
        self.root.mkdir()
        self.items = {}
        self.active = []
        self.fresh = {}
        self.path = self.create(79)
        self.item = next(iter(self.items.values()))
        for name, fn in (("check_scope", lambda config: "ws"), ("cli", self.cli)):
            mock = patch.object(sweep.api, name, fn)
            mock.start()
            self.addCleanup(mock.stop)

    def publish_cleanup(self, doc=None):
        # Only the remote target owns cleanup rules. The issue checkout stays on
        # its previous revision, exactly like an old checkout after rollout.
        writer = self.repo.parent / "policy-writer"
        if not writer.exists():
            git(self.repo, "clone", "--no-hardlinks", str(self.origin), str(writer))
        path = writer / ".mtw/cleanup.json"
        path.parent.mkdir(exist_ok=True)
        if doc is None:
            doc = json.loads((Path(__file__).parent / "fixtures/target/.mtw/cleanup.json").read_text(encoding="utf8"))
        path.write_text(json.dumps(doc), encoding="utf8")
        git(writer, "add", ".mtw/cleanup.json")
        git(writer, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "cleanup rules")
        git(writer, "push", "origin", "HEAD")

    def create(self, num, legacy=False):
        iid = f"11111111-1111-4111-8111-{num:012d}"
        name = iid if legacy else f"bmtx-{num}-登录"
        branch = "mtw/issue-" + iid if legacy else "mtw/" + name
        path = self.root / name
        git(self.repo, "worktree", "add", "-b", branch, str(path), "HEAD")
        remote = branch.replace("mtw/", "fix/")
        git(self.origin, "update-ref", "refs/heads/" + remote, "HEAD")
        record = dict(version=1, scope=self.policy["scope"], issue=iid, path=str(path),
                      common_dir=self.policy["common_dir"], daemon_id="machine", dev_runtime_id="runtime",
                      branch=branch, base_sha=git(path, "rev-parse", "HEAD"), state="ready")
        self.items[iid] = dict(id=iid, identifier=f"BMTX-{num}", project_id="project", workspace_id="ws",
                               status="done", metadata=dict(mtw_issue_workspace=json.dumps(record),
                               mtw_native_scope=record["scope"], mtw_ticket="t", mtw_consumed="t", mtw_remote=remote))
        return path

    def cli(self, *args):
        if args == ("user", "profile", "get"):
            return dict(id="me")
        if args == ("runtime", "list"):
            return [dict(id="runtime", owner_id="me", workspace_id="ws", daemon_id="machine")]
        if args[:2] == ("issue", "list"):
            self.assertIn("--include-closed", args)
            return dict(issues=list(self.items.values()), has_more=False)
        if args[:2] == ("issue", "get"):
            return dict(self.items[args[2]], **self.fresh)
        if args[:2] == ("issue", "runs") and args[3] == "--active":
            return self.active
        self.fail(args)

    def run_cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            sweep.main(["--state-dir", str(self.home), *args])
        return json.loads(out.getvalue())

    def test_preview_selective_apply_detached_legacy_and_repeat(self):
        old = self.create(80, legacy=True)
        git(old, "switch", "--detach", "HEAD")
        unknown = self.root / "private"
        unknown.mkdir()
        preview = self.run_cli()
        self.assertEqual(len(preview["eligible"]), 2)
        self.assertEqual(len(preview["kept"]), 1)
        self.assertTrue(self.path.exists() and old.exists())
        self.assertEqual(git(self.origin, "rev-parse", "fix/bmtx-79-登录"), git(self.repo, "rev-parse", "HEAD"))
        result = self.run_cli("--issue", "bmtx-79", "--apply")
        self.assertEqual([row["issue"] for row in result["removed"]], ["BMTX-79"])
        self.assertFalse(self.path.exists())
        self.assertTrue(old.exists())
        self.assertEqual(result["removed"][0]["completed"], ["remote", "worktree", "local"])
        self.assertFalse(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))
        self.assertFalse(git(self.origin, "branch", "--list", "fix/bmtx-79-登录"))
        self.assertTrue(git(self.origin, "branch", "--list", "fix/issue-*"))
        self.assertEqual(len(self.run_cli("--apply")["removed"]), 1)
        self.assertFalse(old.exists())
        self.assertFalse(git(self.origin, "branch", "--list", "fix/issue-*"))
        self.assertFalse(git(self.repo, "branch", "--list", "mtw/issue-*"))
        self.assertEqual(self.run_cli("--apply")["removed"], [])
        self.assertTrue(unknown.exists() and self.manifest.exists() and self.repo.exists())

    def test_blocks_live_changed_or_foreign_issues(self):
        def kept():
            self.assertEqual(len(self.run_cli("--apply")["kept"]), 1)
            self.assertTrue(self.path.exists())
        self.fresh = dict(status="in_progress")
        kept()
        self.fresh = {}
        self.active = [dict(id="running")]
        kept()
        self.active = []
        meta = self.item["metadata"]
        for change in (dict(mtw_native_handoff="pending"), dict(mtw_consumed="old"), dict(mtw_native_scope="other")):
            with patch.dict(meta, change):
                kept()
        record = json.loads(meta["mtw_issue_workspace"])
        for change in (dict(state="prepared"), dict(branch="mtw/wrong"), dict(daemon_id="other"),
                       dict(dev_runtime_id="foreign"), dict(common_dir="elsewhere")):
            with patch.dict(meta, mtw_issue_workspace=json.dumps(dict(record, **change))):
                kept()

    def test_missing_branches_are_already_clean(self):
        git(self.path, "switch", "--detach", "HEAD")
        git(self.repo, "branch", "-d", "mtw/bmtx-79-登录")
        git(self.origin, "branch", "-d", "fix/bmtx-79-登录")
        result = self.run_cli("--apply")
        self.assertEqual(result["removed"][0]["completed"], ["worktree"])
        self.assertFalse(self.path.exists())

    def test_unmerged_detached_branch_or_mismatched_delivery_blocks_group(self):
        def preserved():
            self.assertEqual(len(self.run_cli("--apply")["kept"]), 1)
            self.assertTrue(self.path.exists())
            self.assertTrue(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))
            self.assertTrue(git(self.origin, "branch", "--list", "fix/bmtx-79-登录"))
        with patch.dict(self.item["metadata"], mtw_remote="fix/other"):
            preserved()
        git(self.path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
            "commit", "--allow-empty", "-m", "unmerged")
        git(self.path, "switch", "--detach", "HEAD~1")
        preserved()
        git(self.repo, "branch", "-f", "mtw/bmtx-79-登录", "HEAD")
        self.change_remote()
        preserved()

    def change_remote(self):
        new = git(self.origin, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                  "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "new remote work")
        git(self.origin, "update-ref", "refs/heads/fix/bmtx-79-登录", new)
        return new

    def test_remote_changes_during_push_preserve_checkout_and_new_commit(self):
        updated = []
        def race(repo, *args, **kwargs):
            if "push" in args:
                updated.append(self.change_remote())
            return git(repo, *args, **kwargs)
        with patch.object(sweep, "git", race):
            result = sweep.cleanup(self.home, apply=True)
        self.assertEqual(result["failed"][0]["completed"], [])
        self.assertEqual(updated, [git(self.origin, "rev-parse", "fix/bmtx-79-登录")])
        self.assertTrue(self.path.exists())
        self.assertTrue(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))

    def test_protect_default_branch_and_other_checkout(self):
        git(self.origin, "symbolic-ref", "HEAD", "refs/heads/fix/bmtx-79-登录")
        self.assertIn("默认分支", self.run_cli("--apply")["kept"][0]["reason"])
        git(self.path, "switch", "--detach", "HEAD")
        git(self.repo, "worktree", "add", str(self.repo.parent / "other"), "mtw/bmtx-79-登录")
        self.assertIn("另一工作树", self.run_cli("--apply")["kept"][0]["reason"])
        self.assertTrue(self.path.exists())

    def test_preserve_locked_dirty_and_unmerged(self):
        def kept():
            self.assertEqual(len(self.run_cli("--include-caches", "--apply")["kept"]), 1)
            self.assertTrue(self.path.exists())
        git(self.repo, "worktree", "lock", str(self.path))
        kept()
        git(self.repo, "worktree", "unlock", str(self.path))
        git(self.path, "update-index", "--assume-unchanged", "README.md")
        kept()
        git(self.path, "update-index", "--no-assume-unchanged", "README.md")
        draft = self.path / "draft"
        draft.write_text("private")
        kept()
        git(self.path, "add", "draft")
        kept()
        git(self.path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "unmerged")
        kept()
        git(self.path, "switch", "--detach", "HEAD")
        kept()

    def test_cache_opt_in_does_not_include_ignored_secrets(self):
        exclude = Path(self.policy["common_dir"]) / "info" / "exclude"
        with exclude.open("a", encoding="utf8") as stream:
            stream.write("\n.env\nnode_modules/\n")
        cache = self.path / "node_modules"
        cache.mkdir()
        (cache / "package").write_text("generated")
        self.assertEqual(len(self.run_cli("--apply")["kept"]), 1)
        secret = self.path / ".env"
        secret.write_text("local")
        self.assertEqual(len(self.run_cli("--apply", "--include-caches")["kept"]), 1)
        self.assertTrue(secret.exists())
        secret.unlink()
        self.assertEqual(len(self.run_cli("--apply", "--include-caches")["removed"]), 1)

    def test_cleanup_rejects_arbitrary_paths_wildcards_and_database_overlaps(self):
        for change in (dict(generated=["src/normal.ts"]), dict(generated=["../src/a.generated.ts"]),
                       dict(ignored_outputs=[".git/"]), dict(ignored_outputs=[".env"]),
                       dict(ignored_outputs=["frontend/.next-*/"]), dict(recoverable_caches=["secrets/"]),
                       dict(verify_cache_prefix="frontend/"), dict(empty_only=["/validation/"]),
                       dict(playwright_results="..\\test-results/"), dict(test_caches=["private"]),
                       dict(sqlite=dict(directory="backend/data/", preserve="pytest-import.db", temporary=[])),
                       dict(sqlite=dict(directory="../data/", preserve="game.db", temporary=["all"]))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                sweep.cleanup_rules.parse(dict(format="mtw-cleanup-v1", **change))

    def test_untrusted_cleanup_files_and_unsafe_targets_never_remove_a_checkout(self):
        private = self.path / ".env"
        private.write_text("private")
        with (Path(self.policy["common_dir"]) / "info/exclude").open("a") as f:
            f.write("\n.env\n")
        self.publish_cleanup(dict(format="mtw-cleanup-v1", ignored_outputs=[".env"]))
        result = self.run_cli("--apply", "--include-caches")
        self.assertIn(".mtw/cleanup.json", result["kept"][0]["reason"])
        self.assertEqual(private.read_text(), "private")
        self.assertTrue(git(self.origin, "branch", "--list", self.item["metadata"]["mtw_remote"]))

    def test_uncommitted_policy_does_not_authorize_cleanup(self):
        local = self.repo / ".mtw/cleanup.json"
        local.parent.mkdir(exist_ok=True)
        local.write_text(json.dumps(dict(format="mtw-cleanup-v1", ignored_outputs=["web/.next/"])))
        with (Path(self.policy["common_dir"]) / "info/exclude").open("a") as f:
            f.write("\nweb/.next/\n")
        cache = self.path / "web/.next"
        cache.mkdir(parents=True)
        (cache / "test").touch()
        self.assertTrue(self.run_cli("--apply")["kept"])
        self.publish_cleanup(dict(format="mtw-cleanup-v1", ignored_outputs=["web/.next/"]))
        self.assertEqual(self.run_cli()["eligible"][0]["outputs"], ["web/.next/"])
        local.write_text("invalid checkout")
        self.assertEqual(len(self.run_cli("--apply")["removed"]), 1)

    def test_target_policy_change_after_preview_stops_removal(self):
        self.publish_cleanup()
        row, = self.run_cli()["eligible"]
        row["completed"] = []
        self.publish_cleanup(dict(format="mtw-cleanup-v1"))
        with self.assertRaises(ValueError):
            sweep.remove_group(self.repo, json.loads(self.manifest.read_text()), self.path, row, False)
        self.assertEqual(row["completed"], [])
        self.assertTrue(self.path.exists())

    def test_doki_ignored_outputs_and_only_test_data(self):
        exclude = Path(self.policy["common_dir"]) / "info" / "exclude"
        with exclude.open("a", encoding="utf8") as stream:
            stream.write("\nbackend/data/\nbackend/.venv/\nfrontend/.next/\nfrontend/node_modules/\n"
                         "frontend/tsconfig.tsbuildinfo\nfrontend/next-env.d.ts\n.yunxing/validation/\n")
        for name in ("backend/data/pytest-import.db", "backend/data/pytest-import.db-wal",
                     "backend/data/pytest-import-gw0.db", "backend/data/pytest-import-gw27.db-wal",
                     "backend/data/pytest-import-gw27.db-shm", "backend/data/pytest-import-gw6.db-journal",
                     "backend/data/bmtx79-e2e-6.db-shm", "backend/.venv/pyvenv.cfg", "frontend/.next/build",
                     "frontend/node_modules/pkg", "frontend/tsconfig.tsbuildinfo", "frontend/next-env.d.ts",
                     "backend/.pytest_cache/.gitignore", "backend/.pytest_cache/v/cache/nodeids"):
            file = self.path / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text("*" if name.endswith(".gitignore") else "generated")
        self.assertTrue(self.run_cli()["kept"])
        self.publish_cleanup()
        for name in ("backend/data/app.db", "backend/data/bmtx80-e2e-6.db", ".yunxing/validation/notes",
                     "backend/data/pytest-import-gw.db", "backend/data/pytest-import-gw1.db.backup"):
            other = self.path / name
            other.parent.mkdir(exist_ok=True, parents=True)
            other.write_text("keep")
            self.assertTrue(self.run_cli("--apply", "--include-caches")["kept"])
            self.assertTrue(other.exists())
            other.unlink()
        (self.path / ".yunxing/validation").rmdir()
        preview = self.run_cli()
        self.assertFalse(preview["kept"])
        self.assertIn("backend/data/", preview["eligible"][0]["outputs"])
        self.assertTrue(file.exists())
        self.assertEqual(len(self.run_cli("--apply")["removed"]), 1)

    def test_temporary_verify_outputs_do_not_allow_unrelated_evidence(self):
        with (Path(self.policy["common_dir"]) / "info" / "exclude").open("a", encoding="utf8") as stream:
            stream.write("\nfrontend/.next-*/\nfrontend/test-results/\n.yunxing/validation/\n")
        for name in ("frontend/.next-verify-ab12345678/dev/output", "frontend/test-results/.last-run.json"):
            file = self.path / name
            file.parent.mkdir(exist_ok=True, parents=True)
            file.write_text("generated")
        (self.path / ".yunxing/validation").mkdir(parents=True)
        self.publish_cleanup()
        for name in ("frontend/.next-verify-personal/file", "frontend/test-results/report",
                     ".yunxing/validation/notes"):
            private = self.path / name
            private.parent.mkdir(parents=True, exist_ok=True)
            private.write_text("keep")
            self.assertTrue(self.run_cli("--apply")["kept"])
            self.assertTrue(private.exists())
            private.unlink()
            if "personal" in name:
                private.parent.rmdir()
        self.assertEqual(len(self.run_cli()["eligible"]), 1)
        self.assertTrue(self.path.exists())

    def publication(self):
        sha = git(self.path, "rev-parse", "HEAD")
        tree = git(self.path, "rev-parse", "HEAD^{tree}")
        candidate = f"1.a.dev.dev:{sha}:{sha}:-:-:{tree}"
        self.item["metadata"].update(
            mtw_pr="79", mtw_merged="79:" + sha,
            mtw_published=f"4.d.verify.verify:79:{sha}:3.c.verify.verify:2.b.review.review:{candidate}",
        )
        return self.item["metadata"]

    def retry_local(self, **kwargs):
        return recovery.sweep(self.home, self.cli, self.policy["scope"], **kwargs)

    def bind_member(self):
        config = json.loads(self.manifest.read_bytes())
        (self.home / "set.json").write_text(json.dumps({k: config[k] for k in
            ("workspace", "project", "owner", "installation_mode", "repo_dir", "set_id")}), encoding="utf8")

    def test_bound_member_rediscovers_only_unique_closed_checkout_and_reports_totals(self):
        self.bind_member()
        self.publication()
        other = self.create(80)
        self.items["duplicate"] = dict(self.item, id="duplicate", status="in_progress")
        self.assertEqual(self.retry_local()["discovered"], 0)
        del self.items["duplicate"]
        self.assertEqual(self.retry_local(), {})  # throttled even without receipts
        with patch.object(recovery, "SCAN_INTERVAL", 0):
            self.assertEqual(self.retry_local(exclude=self.item["id"])["discovered"], 0)
            result = self.retry_local()
        self.assertEqual(result["discovered"], 1)
        self.assertEqual(result["removed_total"], 1)
        self.assertEqual(result["queue"], 0)
        self.assertEqual(result["worktrees"], 1)
        self.assertIn("free_mib", result)
        self.assertTrue(other.exists())
        self.assertFalse(self.path.exists())
        self.assertTrue(git(self.origin, "branch", "--list", self.item["metadata"]["mtw_remote"]))

    def test_mismatched_installation_and_failed_scan_keep_receipt_safe(self):
        self.bind_member()
        self.publication()
        recovery.register(self.home, self.item)
        with patch.object(recovery, "_bound", return_value=False):
            self.assertEqual(self.retry_local(), {"installation_mismatch": 1})
        self.assertTrue(self.path.exists())
        (self.home / recovery.STATE).write_text("{")
        with patch.object(sweep, "project_issues", side_effect=RuntimeError):
            result = self.retry_local()
        self.assertEqual(result["scan_RuntimeError"], 1)
        self.assertEqual(result["removed"], 1)

    def test_retained_assignee_must_be_the_verified_final_agent_without_an_active_run(self):
        meta = self.publication()
        ticket = "2.b.verify.agent"
        self.item.update(assignee_id="agent", assignee_type="agent")
        meta.update(mtw_ticket=ticket, mtw_consumed=ticket, mtw_result=ticket + ":passed",
                    mtw_native_claim=json.dumps(dict(agent="agent", ticket=ticket, role="verify",
                                                     stage="mtw:verify:stage-2")))
        recovery.register(self.home, self.item)
        self.assertEqual(self.retry_local(), {"pending": 1})
        meta["mtw_verified"] = ticket + ":" + meta["mtw_merged"] + ":tip"
        for changes in (dict(assignee_id="other"), dict(assignee_type="user")):
            with patch.dict(self.item, changes):
                self.assertEqual(self.retry_local(), {"pending": 1})
        self.active = [dict(id="still-active")]
        self.assertEqual(self.retry_local(), {"ValueError": 1})
        self.active = []
        self.assertTrue(self.path.exists())
        self.assertEqual(self.retry_local(), {"removed": 1})

    def test_member_idle_follow_rechecks_after_close_and_stops(self):
        self.bind_member()
        self.publication()
        self.item["status"] = "in_review"
        recovery.register(self.home, self.item)
        with patch("runtime_bundle.installed_home", return_value=self.home), \
                patch.object(recovery, "time", wraps=recovery.time) as clock, \
                patch.object(sweep.api, "workspace_id"), patch.object(sweep.api, "profile"):
            clock.sleep.side_effect = lambda _: self.item.update(status="done")
            recovery.follow(self.policy["scope"])
        clock.sleep.assert_called_once_with(90)
        self.assertFalse(self.path.exists())
        self.assertFalse(recovery._files(self.home))

    def test_doki_preserves_sqlite_and_wal_outside_checkout_and_checks_identity(self):
        self.publication()
        with (Path(self.policy["common_dir"]) / "info" / "exclude").open("a") as stream:
            stream.write("\nbackend/data/\n")
        db = self.path / "backend/data"
        db.mkdir(parents=True)
        files = {"game.db": b"SQLite format 3\0test", "game.db-shm": b"index", "game.db-wal": b"rows"}
        for name, body in files.items():
            (db / name).write_bytes(body)
        (db / "pytest-import.db").write_bytes(b"test cache")
        self.publish_cleanup()
        self.assertTrue(self.run_cli()["kept"])
        args = ("--local-only", "--issue", "BMTX-79", "--include-caches")
        self.assertEqual(self.run_cli(*args)["eligible"][0]["retain"], sorted(files))
        self.assertFalse(list(self.root.parent.glob("mtw-preserved-*")))
        with patch.object(sweep.os, "link", side_effect=OSError):
            self.assertTrue(sweep.cleanup(self.home, issues=["BMTX-79"], local_only=True,
                                          include_caches=True, apply=True)["failed"])
        self.assertTrue(db.is_dir())
        row = self.run_cli(*args, "--apply")["removed"][0]
        self.assertFalse(self.path.exists())
        target = Path(row["preserved_at"])
        self.assertFalse(target.is_relative_to(self.root))
        self.assertEqual({p.name: p.read_bytes() for p in target.iterdir()}, files)

    def test_private_ignored_file_allows_only_explicit_cache_eviction_after_close(self):
        self.bind_member()
        self.publication()
        with (Path(self.policy["common_dir"]) / "info" / "exclude").open("a") as stream:
            stream.write("\n.env\nfrontend/node_modules/\nbackend/.venv/\nfrontend/.next/\n")
        private = self.path / ".env"
        private.write_text("keep")
        caches = [self.path / name for name in ("frontend/node_modules", "frontend/.next", "backend/.venv")]
        for directory in caches:
            directory.mkdir(parents=True)
            (directory / "build").write_text("cache")
        draft = self.path / "draft"
        draft.write_text("work")
        self.publish_cleanup()
        self.assertEqual(self.retry_local()["dirty"], 1)
        self.assertTrue(all(p.exists() for p in caches))
        draft.unlink()
        self.active = [{"id": "active"}]
        self.assertEqual(self.retry_local()["ValueError"], 1)
        self.assertTrue(all(p.exists() for p in caches))
        self.active = []
        result = self.retry_local()
        self.assertEqual(result["cache_only"], 1)
        self.assertEqual(result["removed_total"], 0)
        self.assertEqual(self.retry_local()["ignored"], 1)
        self.assertTrue(all(not p.exists() for p in caches))
        self.assertEqual(private.read_text(), "keep")
        for repo, name in ((self.repo, "mtw/bmtx-79-登录"), (self.origin, "fix/bmtx-79-登录")):
            self.assertTrue(git(repo, "branch", "--list", name))
        self.assertEqual(len(recovery._files(self.home)), 1)

    def test_local_only_requires_selected_merged_issues_and_leaves_origin(self):
        other = self.create(80)
        args = ("--local-only", "--include-caches")
        self.assertEqual(self.run_cli(*args)["eligible"], [])
        self.assertTrue(self.path.exists())
        meta = self.publication()
        self.assertEqual([r["issue"] for r in self.run_cli(*args)["eligible"]], ["BMTX-79"])
        for selection in ([], [" "], ["BMTX-79", ""]):
            with self.assertRaisesRegex(ValueError, "--issue"):
                sweep.cleanup(self.home, local_only=True, apply=True, issues=selection)
        with patch.dict(meta, mtw_merged={"unexpected": True}):
            self.assertFalse(self.run_cli(*args, "--apply", "--issue", "BMTX-79")["removed"])
        with patch.dict(meta, mtw_merged="80:" + meta["mtw_merged"].split(":")[1]):
            self.assertFalse(self.run_cli(*args, "--apply", "--issue", "BMTX-79")["removed"])
        with patch.dict(meta, mtw_merged="79:" + "f" * 40):
            self.assertFalse(self.run_cli(*args, "--apply", "--issue", "BMTX-79")["removed"])
        remote = meta["mtw_remote"]
        head = git(self.origin, "rev-parse", remote)
        self.active = [dict(id="busy")]
        self.assertFalse(self.run_cli(*args, "--apply", "--issue", "BMTX-79")["removed"])
        self.active = []
        with patch("cleanup_worktrees.shutil.disk_usage") as usage:
            usage.side_effect = [SimpleNamespace(free=123), SimpleNamespace(free=987)]
            result = self.run_cli(*args, "--apply", "--issue", "BMTX-79")
        self.assertEqual(result["disk"], dict(free_before=123, free_after=987, delta_bytes=864))
        self.assertEqual(result["removed"][0]["completed"], ["worktree", "local"])
        self.assertEqual(git(self.origin, "rev-parse", remote), head)
        self.assertFalse(self.path.exists())
        self.assertTrue(other.is_dir())
        self.assertEqual(self.run_cli(*args, "--apply", "--issue", "BMTX-79")["removed"], [])

    def test_member_retry_only_registered_and_never_pushes(self):
        old = self.create(80)
        meta = self.publication()
        self.assertEqual(self.retry_local(), {})
        self.assertTrue(self.path.exists())
        self.item["status"] = "in_review"
        self.assertEqual(recovery.register(self.home, self.item), "pending")
        self.assertEqual(recovery.register(self.home, self.item), "pending")
        self.assertEqual(self.retry_local(), {"pending": 1})
        self.item["status"] = "done"
        self.assertEqual(self.retry_local(exclude=self.item["id"]), {"current": 1})
        self.assertTrue(self.path.exists())
        self.assertEqual(self.retry_local(), {"removed": 1})
        self.assertFalse(self.path.exists())
        self.assertTrue(old.exists())
        self.assertFalse(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))
        self.assertTrue(git(self.origin, "branch", "--list", meta["mtw_remote"]))
        self.assertEqual(self.retry_local(), {})

    def test_member_queue_protects_foreign_busy_dirty_reopened_and_recovers(self):
        meta = self.publication()
        recovery.register(self.home, self.item)
        self.assertEqual(recovery.sweep(self.home, self.cli, "other"), {"scope_mismatch": 1})
        for keys in (dict(mtw_native_handoff="pending"), dict(mtw_consumed="other"),
                     dict(mtw_merged=""), dict(mtw_merged="80:" + "a" * 40)):
            with patch.dict(meta, keys):
                self.assertEqual(self.retry_local(), {"pending": 1})
        git(self.repo, "worktree", "lock", str(self.path))
        self.assertEqual(self.retry_local(), {"protected": 1})
        git(self.repo, "worktree", "unlock", str(self.path))
        private = self.path / "not-managed"
        private.write_text("keep")
        self.assertEqual(self.retry_local(), {"protected": 1})
        private.unlink()
        self.active = [{"id": "active"}]
        self.assertEqual(self.retry_local(), {"ValueError": 1})
        self.active = []
        original = sweep.plan_branches

        def reopen(*args, **kwargs):
            result = original(*args, **kwargs)
            self.item["status"] = "in_progress"
            return result

        with patch.object(sweep, "plan_branches", side_effect=reopen):
            self.assertEqual(self.retry_local(), {"ValueError": 1})
        self.assertTrue(self.path.exists())
        self.item["status"] = "done"
        self.assertEqual(self.retry_local(), {"removed": 1})

    def test_changed_publication_or_machine_cannot_inherit_registration(self):
        meta = self.publication()
        recovery.register(self.home, self.item)
        prior = meta["mtw_issue_workspace"]
        meta["mtw_issue_workspace"] = json.dumps(dict(json.loads(prior), daemon_id="foreign"))
        self.assertEqual(self.retry_local(), {"superseded": 1})
        self.assertTrue(self.path.exists())
        recovery.register(self.home, self.item)
        self.assertEqual(self.retry_local(), {"pending": 1})
        self.assertTrue(self.path.exists())
        meta["mtw_issue_workspace"] = prior
        self.assertEqual(self.retry_local(), {"superseded": 1})
        self.assertTrue(self.path.exists())

    def test_remote_fallback_is_not_local_cleanup_success(self):
        self.publication()
        result = sweep.cleanup_merged_issue(self.home, self.item, runtimes_by_id={}, cli_fn=self.cli)
        self.assertTrue(result["remote_ok"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["local"], "deferred")
        self.assertTrue(self.path.is_dir())
        recovery.register(self.home, self.item)
        self.assertEqual(self.retry_local(), {"removed": 1})

    def test_partial_cleanup_branch_only_and_no_missing_installation_mutation(self):
        self.publication()
        self.assertIsNone(recovery.register(None, self.item))
        self.assertEqual(recovery.sweep(None, self.cli, self.policy["scope"]), {})
        recovery.register(self.home, self.item)
        git(self.repo, "worktree", "remove", "--", str(self.path))
        self.assertEqual(self.retry_local(), {"removed": 1})
        self.assertFalse(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))
        recovery.register(self.home, self.item)
        self.assertEqual(self.retry_local(), {"already_clean": 1})

    def test_matching_local_history_does_not_allow_a_moved_delivery_ref(self):
        meta = self.publication()
        recovery.register(self.home, self.item)
        branch = "refs/heads/" + meta["mtw_remote"]
        old = git(self.origin, "rev-parse", branch)
        changed = git(self.origin, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                      "commit-tree", old + "^{tree}", "-p", old, "-m", "newer delivery")
        git(self.origin, "update-ref", branch, changed)
        git(self.origin, "update-ref", "HEAD", changed)
        self.assertEqual(self.retry_local(), {"protected": 1})
        self.assertTrue(self.path.exists())
        self.assertEqual(git(self.origin, "rev-parse", branch), changed)

    def test_unrelated_receipt_does_not_block_the_next_local_checkout(self):
        self.publication()
        recovery.register(self.home, self.item)
        self.fresh = {"status": "in_review"}
        self.assertEqual(self.retry_local(), {"pending": 1})
        second = self.create(80)
        self.item, self.path = list(self.items.values())[-1], second
        self.publication()
        recovery.register(self.home, self.item)
        self.fresh = {}
        with patch.object(recovery, "BATCH", 1):
            first = next(iter(self.items))
            self.assertEqual(self.retry_local(exclude=first), {"current": 1})
            self.assertEqual(self.retry_local(exclude=first), {"removed": 1})
        self.assertFalse(second.exists())

    def test_doki_generated_worktree_edits_only_and_preview_is_read_only(self):
        name = "frontend/src/i18n/gameplay-slice.generated.json"
        file = self.path / name
        file.parent.mkdir(parents=True)
        file.write_text("original")
        git(self.path, "add", name)
        git(self.path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "fixture")
        target = git(self.repo, "branch", "--show-current")
        git(self.origin, "fetch", str(self.path), "HEAD:refs/heads/" + target)
        file.write_text("regenerated")
        self.assertTrue(self.run_cli()["kept"])
        self.publish_cleanup()
        self.assertEqual(self.run_cli()["eligible"][0]["generated"], [name])
        self.assertEqual(file.read_text(), "regenerated")
        git(self.path, "add", name)
        self.assertTrue(self.run_cli("--apply")["kept"])
        git(self.path, "restore", "--staged", "--", name)
        unknown = self.path / "other.generated.json"
        unknown.write_text("draft")
        self.assertTrue(self.run_cli("--apply")["kept"])
        unknown.unlink()
        result = self.run_cli("--apply")
        self.assertIn("generated", result["removed"][0]["completed"])
        self.assertFalse(self.path.exists())

    def test_foreign_checkout_and_duplicate_registration_are_preserved(self):
        git(self.path, "switch", "-c", "personal")
        self.assertEqual(len(self.run_cli("--apply")["kept"]), 1)
        git(self.path, "switch", "mtw/bmtx-79-登录")
        self.items["another"] = dict(self.item, id="another", identifier="BMTX-80", status="in_progress")
        self.assertEqual(len(self.run_cli("--issue", "BMTX-79", "--apply")["kept"]), 1)
        self.assertTrue(self.path.exists())

    def test_doki_tracked_gitkeep_with_file_glob_test_databases(self):
        keep = self.path / "backend/data/.gitkeep"
        keep.parent.mkdir(parents=True)
        keep.write_text("")
        git(self.path, "add", "backend/data/.gitkeep")
        git(self.path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "gitkeep")
        target = git(self.repo, "branch", "--show-current")
        git(self.origin, "fetch", str(self.path), "HEAD:refs/heads/" + target)
        git(self.origin, "fetch", str(self.path), "HEAD:refs/heads/fix/bmtx-79-登录")
        exclude = Path(self.policy["common_dir"]) / "info" / "exclude"
        with exclude.open("a", encoding="utf8") as stream:
            stream.write("\nbackend/data/*.db*\n")
        (self.path / "backend/data/pytest-import.db").write_text("temp")
        (self.path / "backend/data/bmtx79-e2e-1.db-wal").write_text("temp")
        self.publish_cleanup()
        other = self.path / "backend/data/app.db"
        other.write_text("keep")
        self.assertEqual(len(self.run_cli("--apply")["kept"]), 1)
        other.unlink()
        preview = self.run_cli()
        self.assertIn("backend/data/", preview["eligible"][0]["outputs"])
        self.assertEqual(len(self.run_cli("--apply")["removed"]), 1)
        self.assertFalse(self.path.exists())

    def test_squash_merge_fallback_requires_matching_pr_and_published_commit(self):
        # Commit an unmerged follow-up change on the issue branch.
        extra = self.path / "unmerged.txt"
        extra.write_text("rework\n", encoding="utf-8")
        git(self.path, "add", "unmerged.txt")
        git(self.path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "rework")
        unmerged_sha = git(self.path, "rev-parse", "HEAD")
        git(self.origin, "fetch", str(self.path), "HEAD:refs/heads/fix/bmtx-79-登录")
        target_sha = git(self.repo, "rev-parse", "HEAD")

        # PR #10 was squash-merged, but mtw_candidate / PR #11 contains an unmerged commit.
        self.item["status"] = "done"
        self.item["metadata"]["mtw_merged"] = f"10:{target_sha}"
        self.item["metadata"]["mtw_candidate"] = f"t1:{target_sha}:{unmerged_sha}:-:{unmerged_sha}:{'a' * 40}"
        self.item["metadata"]["mtw_published"] = f"t2:11:{unmerged_sha}:v1"
        preview = self.run_cli()
        self.assertEqual(preview["eligible"], [])
        self.assertEqual(len(preview["kept"]), 1)

        # When mtw_published matches PR #10 and the exact commit SHA, squash-merge fallback allows cleanup.
        self.item["metadata"]["mtw_published"] = f"t2:10:{unmerged_sha}:v1"
        preview_ok = self.run_cli()
        self.assertEqual(len(preview_ok["eligible"]), 1)

    def test_cleanup_merged_issue_autofetches_target_and_cleans_local_and_remote(self):
        # Commit fix in worktree, push to origin delivery branch, and create merge commit directly
        # in bare origin WITHOUT fetching origin target into local repo first.
        (self.path / "fix.txt").write_text("merged fix\n", encoding="utf-8")
        git(self.path, "add", "fix.txt")
        git(self.path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "fix 79")
        head_sha = git(self.path, "rev-parse", "HEAD")
        remote = self.item["metadata"]["mtw_remote"]
        git(self.path, "push", "origin", f"HEAD:refs/heads/{remote}")
        target = git(self.repo, "branch", "--show-current")
        base_main = git(self.origin, "rev-parse", f"refs/heads/{target}")
        tree = git(self.origin, "rev-parse", f"{head_sha}^{{tree}}")
        merge_sha = git(
            self.origin, "-c", "user.name=GitHub", "-c", "user.email=noreply@github.com",
            "commit-tree", tree, "-p", base_main, "-p", head_sha, "-m", "Merge PR #79",
        )
        git(self.origin, "update-ref", f"refs/heads/{target}", merge_sha)
        self.item["metadata"]["mtw_merged"] = f"79:{merge_sha}"
        self.item["metadata"]["mtw_published"] = f"p1:79:{head_sha}:v1"

        runtimes = {"runtime": dict(id="runtime", owner_id="me", workspace_id="ws", daemon_id="machine")}
        res = sweep.cleanup_merged_issue(
            self.home,
            self.item,
            runtimes_by_id=runtimes,
            cli_fn=self.cli,
            include_caches=True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["mode"], "local_and_remote")
        self.assertEqual(res["completed"], ["remote", "worktree", "local"])
        self.assertFalse(self.path.exists())
        self.assertFalse(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))
        self.assertFalse(git(self.origin, "branch", "--list", remote))

    def test_cleanup_merged_issue_remote_only_and_gh_fallback(self):
        remote = self.item["metadata"]["mtw_remote"]
        head_sha = git(self.path, "rev-parse", "HEAD")

        # remote_only=True deletes only the merged remote branch while keeping local worktree & branch (for stage-2).
        res_rem = sweep.cleanup_merged_issue(
            self.home,
            self.item,
            pr_head_branch=remote,
            pr_head_sha=head_sha,
            remote_only=True,
        )
        self.assertTrue(res_rem["ok"], res_rem)
        self.assertEqual(res_rem["completed"], ["remote"])
        self.assertFalse(git(self.origin, "branch", "--list", remote))
        self.assertTrue(self.path.exists())
        self.assertTrue(git(self.repo, "branch", "--list", "mtw/bmtx-79-登录"))

        # GitHub API fallback safely deletes remote branch when exact SHA matches and refuses when moved/default.
        deleted_refs = []
        ref_sha = {"sha": head_sha}

        def fake_gh(*args, parse_json=True):
            if args == ("api", "repos/org/repo"):
                return {"default_branch": "main"}
            if args[:2] == ("api", "repos/org/repo/git/ref/heads/fix%2Fbmtx-79"):
                return {"object": {"sha": ref_sha["sha"]}}
            if args[:3] == ("api", "-X", "DELETE"):
                deleted_refs.append(args[3])
                return ""
            raise AssertionError(args)

        moved = sweep.delete_merged_remote_branch_gh(
            fake_gh, "org/repo", "dev", "fix/bmtx-79", expected_sha="f" * 40
        )
        self.assertFalse(moved["deleted"])
        self.assertEqual(moved["skipped"], "remote_branch_moved")
        self.assertEqual(deleted_refs, [])

        default_skip = sweep.delete_merged_remote_branch_gh(
            fake_gh, "org/repo", "dev", "main", expected_sha=head_sha
        )
        self.assertFalse(default_skip["deleted"])
        self.assertEqual(default_skip["skipped"], "default_branch")

        ok = sweep.delete_merged_remote_branch_gh(
            fake_gh, "org/repo", "dev", "fix/bmtx-79", expected_sha=head_sha
        )
        self.assertTrue(ok["deleted"])
        self.assertEqual(deleted_refs, ["repos/org/repo/git/refs/heads/fix%2Fbmtx-79"])

    def test_cleanup_supports_featurebot_and_testcasebot_independent_runtimes(self):
        # Register Testcasebot on a separate local runtime ("rt-claude") in native.json alongside Devbot ("runtime")
        native_doc = dict(
            workspace="ws",
            project="project",
            repository=self.repository,
            repo_dir=str(self.repo),
            branch=git(self.repo, "branch", "--show-current"),
            owner="me",
            agents=[
                dict(
                    agent_id="dispatch-1",
                    agent_name="mtw:Dispatch-me",
                    role="Dispatchbot",
                    engine="codex",
                    working_directory=str(self.root / "wt-disp"),
                ),
                dict(
                    agent_id="feat-1",
                    agent_name="mtw:Feature-me",
                    role="Featurebot",
                    engine="codex",
                    working_directory=str(self.root / "wt-feat"),
                    workspace_mode="issue-shared",
                    issue_workspace_policy=self.policy,
                ),
                dict(
                    agent_id="tc-1",
                    agent_name="mtw:Testcase-me-cc",
                    role="Testcasebot",
                    engine="claude",
                    working_directory=str(self.root / "wt-tc"),
                    workspace_mode="issue-shared",
                    issue_workspace_policy=self.policy,
                ),
            ],
            bindings={
                "mtw:Dispatch-me": "runtime",
                "mtw:Feature-me": "runtime",
                "mtw:Testcase-me-cc": "rt-claude",
            },
        )
        (self.home / "native.json").write_text(json.dumps(native_doc), encoding="utf-8")
        # Mark BMTX-79 worktree as created by Testcasebot's independent runtime ("rt-claude")
        rec = json.loads(self.item["metadata"]["mtw_issue_workspace"])
        rec["dev_runtime_id"] = "rt-claude"
        self.item["metadata"]["mtw_issue_workspace"] = json.dumps(rec)

        def cli_with_claude(*args):
            if args == ("runtime", "list"):
                return [
                    dict(id="runtime", owner_id="me", workspace_id="ws", daemon_id="machine"),
                    dict(id="rt-claude", owner_id="me", workspace_id="ws", daemon_id="machine"),
                ]
            return self.cli(*args)

        with patch.object(sweep.api, "cli", cli_with_claude):
            preview = self.run_cli()
            self.assertEqual(len(preview["eligible"]), 1)
            removed = self.run_cli("--apply")
            self.assertEqual(len(removed["removed"]), 1)
            self.assertFalse(self.path.exists())

    def test_gh_delete_only_treats_missing_reference_as_already_deleted(self):
        head_sha = git(self.path, "rev-parse", "HEAD")

        def make_gh(message):
            def fake_gh(*args, parse_json=True):
                if args == ("api", "repos/org/repo"):
                    return {"default_branch": "main"}
                if args[:2] == ("api", "repos/org/repo/git/ref/heads/fix%2Fbmtx-79"):
                    return {"object": {"sha": head_sha}}
                if args[:3] == ("api", "-X", "DELETE"):
                    raise RuntimeError(message)
                raise AssertionError(args)
            return fake_gh

        gone = sweep.delete_merged_remote_branch_gh(
            make_gh("HTTP 422: Reference does not exist"), "org/repo", "dev", "fix/bmtx-79", expected_sha=head_sha
        )
        self.assertTrue(gone["already_deleted"])
        with self.assertRaises(RuntimeError):
            sweep.delete_merged_remote_branch_gh(
                make_gh("HTTP 422: Cannot delete protected branch"), "org/repo", "dev", "fix/bmtx-79", expected_sha=head_sha
            )
