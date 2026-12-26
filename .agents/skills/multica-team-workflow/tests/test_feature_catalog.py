"""Use a disposable bare origin and two independent clones. Never publish outside the fixture."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cleanup import local_paths
from feature_catalog import check_publication, catalog_needs_bootstrap, catalog_path, catalog_summary, part_path, parts_root
from native_contract import scope_digest
from setup_workflow import common, git, repository_id, worktree


class CatalogPaths(unittest.TestCase):
    def test_unattended_git_failure_requires_exact_github_ref_and_commit(self):
        from unittest.mock import patch
        from feature_catalog import remote_tip
        config = dict(repository="github.com/team/app", branch="dev", repo_dir="repo")
        response = dict(ref="refs/heads/dev", object=dict(type="commit", sha="a" * 40))
        with patch("feature_catalog.git", side_effect=RuntimeError), patch("feature_catalog.subprocess.run") as gh:
            with self.assertRaises(RuntimeError):
                remote_tip(config)
            gh.assert_not_called()
            gh.return_value.stdout = json.dumps(response)
            self.assertEqual(remote_tip(config, github_fallback=True), "a" * 40)
            for change in (dict(ref="refs/heads/other"), dict(object=dict(type="tree", sha="b" * 40))):
                gh.return_value.stdout = json.dumps(dict(response, **change))
                with self.assertRaises(ValueError):
                    remote_tip(config, github_fallback=True)

    def test_only_one_optional_feature_directory(self):
        index = ".mtw/features/index.json"
        for key in ("part-login", "gameplay/part-dialogue", "gameplay/part-combat", "creator-2/part-editor"):
            self.assertEqual(part_path(index, key), ".mtw/features/" + key + ".json")
        self.assertEqual(part_path(".mtw/features/abc.json", "gameplay/part-dialogue"),
                         ".mtw/features/abc/gameplay/part-dialogue.json")
        for key in ("", ".", "../part-login", "./part-login", "a/../part-login", "/part-login",
                    "gameplay//part-b", "gameplay/story/part-b", "gameplay/part-b.json",
                    "play\\part-b", "play:ads/part-b", "a%2fb/part-b", "play/part-x\n",
                    "Play/part-login", "con/part-b", "lpt1/part-b", "aux/part-login",
                    "a" * 49 + "/part-b", "play/part-" + "a" * 49):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "part key"):
                part_path(index, key)


class FeatureCatalog(unittest.TestCase):
    def setUp(self):
        import hashlib
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.origin = root / "origin.git"
        self.repo = root / "admin"
        git(root, "init", "--bare", "-b", "main", str(self.origin))
        git(root, "clone", str(self.origin), str(self.repo))
        git(self.repo, "config", "user.name", "Scanbot fixture")
        git(self.repo, "config", "user.email", "scan@example.invalid")
        git(self.repo, "config", "commit.gpgsign", "false")
        git(self.repo, "config", "core.hooksPath", str(root / "no-hooks"))
        (self.repo / "login.txt").write_text("Sign in", encoding="utf-8")
        git(self.repo, "add", "login.txt")
        git(self.repo, "commit", "-m", "feat: sign in")
        git(self.repo, "push", "origin", "HEAD:refs/heads/main")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.config = dict(repo_dir=str(self.repo), repository=repository_id(self.repo),
                           branch="main", project="p", workspace="w")
        key = hashlib.sha256(f"{common(self.repo)}|w|p".encode()).hexdigest()[:12]
        self.scan = root / f"wt-{key}-Scan-fixture"
        worktree(self.repo, self.scan, "refs/remotes/origin/main")
        self.path = catalog_path(self.config)
        self.feature = dict(id="login", name="登录", change="新增密码登录", commit=self.base, focus="错误密码应拒绝登录")
        self.data = dict(format="mtw-features-v1", scope=scope_digest(self.config), head=self.base,
                         repository=self.config["repository"], branch="main", categories={"账号":[self.feature]})

    def commit_catalog(self):
        target = self.scan / self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        git(self.scan, "add", "--", self.path)
        self.assertEqual(git(self.scan, "diff", "--cached", "--name-only"), self.path)
        git(self.scan, "commit", "-m", "docs(mtw): update feature catalog", "--", self.path)
        return git(self.scan, "rev-parse", "HEAD")

    def test_publication_rechecks_staged_and_committed_scope(self):
        target = self.scan / self.path
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(self.data))
        git(self.scan, "add", "--", self.path)

        def check(mode="allow", committed=False):
            return check_publication(self.scan, self.config, self.path, mode, self.base, committed=committed)

        self.assertEqual(check()["features"], 1)
        for mode in ("deny", "split"):
            with self.assertRaises(ValueError):
                check(mode)
        (self.scan / "login.txt").write_text("unexpected")
        git(self.scan, "add", "login.txt")
        with self.assertRaisesRegex(ValueError, "Outside"):
            check()
        git(self.scan, "commit", "-m", "scope violation")
        with self.assertRaisesRegex(ValueError, "Outside"):
            check(committed=True)

    def test_legacy_catalog_only_used_if_new_index_is_absent(self):
        new = self.path
        self.path = ".mtw/features/" + scope_digest(self.config) + ".json"
        git(self.scan, "push", "origin", self.commit_catalog() + ":refs/heads/main")
        self.assertEqual(catalog_summary(self.config)["path"], self.path)
        self.path = new
        self.data["scope"] = "different"
        git(self.scan, "push", "origin", self.commit_catalog() + ":refs/heads/main")
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            catalog_summary(self.config)

    def test_publication_reaches_other_qa_without_contaminating_history(self):
        (self.repo / "login.txt").write_text("unrelated local edits", encoding="utf-8")
        published = self.commit_catalog()
        checked = check_publication(self.scan, self.config, self.path, "allow", self.base, committed=True)
        self.assertEqual(checked["revision"], published)
        self.assertEqual(catalog_summary(self.config)["status"], "missing")
        node = dict(agent_name="Scan-fixture", role="Scanbot", working_directory=str(self.scan))
        with self.assertRaisesRegex(ValueError, "Unpublished Scanbot"):
            local_paths(self.config, [node])
        git(self.scan, "-c", "push.followTags=false", "push", "origin", published + ":refs/heads/main")
        qa = self.repo.parent / "qa"
        git(self.repo.parent, "clone", str(self.origin), str(qa))
        self.assertEqual(json.loads(git(qa, "show", f"{published}:{self.path}")), self.data)
        self.assertEqual(git(qa, "log", "--format=%H", self.base + "..HEAD", "--", ".", ":(exclude).mtw/features/**"), "")
        self.assertEqual(catalog_summary(dict(self.config, repo_dir=str(qa)))["status"], "valid")
        self.assertEqual(local_paths(self.config, [node])[0], [self.scan])
        self.assertEqual((self.repo / "login.txt").read_text(encoding="utf-8"), "unrelated local edits")
        (self.scan / "login.txt").write_text("Sign out", encoding="utf-8")
        git(self.scan, "commit", "-m", "feat: sign out", "--", "login.txt")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        self.assertEqual(catalog_summary(self.config)["status"], "behind")

    def test_split_catalog_checks_the_complete_published_tree(self):
        self.data.pop("categories")
        self.data.update(format="mtw-features-v2", parts={"part-login": "账号", "part-pay": "支付"})
        folder = self.scan / parts_root(self.path)
        folder.mkdir(parents=True, exist_ok=True)
        def publish():
            for path, content in files.items():
                path.write_text(json.dumps(content), encoding="utf-8")
            git(self.scan, "add", "--", self.path, parts_root(self.path))
            git(self.scan, "commit", "-m", "fixture catalog")
            git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        login = dict(format="mtw-features-part-v1", scope=self.data["scope"],
                     category="账号", features=[self.feature])
        pay = dict(login, category="支付", features=[dict(self.feature, id="pay")])
        files = {self.scan / self.path: self.data, folder / "part-login.json": login}
        publish()
        with self.assertRaisesRegex(ValueError, "Missing"):
            catalog_summary(self.config)
        files[folder / "part-pay.json"] = pay
        publish()
        result = catalog_summary(self.config)
        self.assertEqual((result["status"], result["categories"], result["features"]), ("valid", 2, 2))
        pay["features"] = [self.feature]
        publish()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            catalog_summary(self.config)
        pay["scope"] = "other"
        publish()
        with self.assertRaisesRegex(ValueError, "identity"):
            catalog_summary(self.config)
        self.data["parts"] = {"../part-pay": "支付"}
        publish()
        with self.assertRaisesRegex(ValueError, "part key"):
            catalog_summary(self.config)

    def test_mixed_layout_reads_only_indexed_parts_at_the_same_tip(self):
        self.data.pop("categories")
        parts = {"part-login": "账号", "gameplay/part-dialogue": "玩法·对话", "gameplay/part-combat": "玩法·战斗"}
        self.data.update(format="mtw-features-v2", parts=parts)
        directory = self.scan / parts_root(self.path)
        (directory / "gameplay").mkdir(parents=True, exist_ok=True)
        for key, category in parts.items():
            part = dict(format="mtw-features-part-v1", scope=self.data["scope"], category=category,
                        features=[dict(self.feature, id=key.split("-")[-1])])
            (directory / (key + ".json")).write_text(json.dumps(part), encoding="utf-8")
        (directory / "gameplay/part-unused.json").write_text("unrelated", encoding="utf-8")
        (self.scan / self.path).write_text(json.dumps(self.data), encoding="utf-8")
        git(self.scan, "add", "--", self.path, parts_root(self.path))
        git(self.scan, "commit", "-m", "mixed layout")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        result = catalog_summary(self.config)
        self.assertEqual((result["status"], result["categories"], result["features"]), ("valid", 3, 3))
        combat = directory / "gameplay/part-combat.json"
        payload = json.loads(combat.read_text(encoding="utf-8"))
        payload["features"][0]["id"] = "login"
        combat.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(catalog_summary(self.config)["status"], "valid")
        git(self.scan, "commit", "-am", "duplicate across directories")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            catalog_summary(self.config)

    def test_regression_is_part_of_one_feature_across_categories(self):
        case = dict(id="case-login", priority="P0", precondition="Signed out",
                    expected="Invalid password rejected", evidence="Sign-in error")
        self.feature["regression"] = case
        other = dict(id="pay", name="Pay", commit=self.base, change="Checkout", focus="Retry")
        self.data["categories"]["Payments"] = [other]
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        self.assertEqual(catalog_summary(self.config)["features"], 2)
        for invalid in (case, dict(case, id="bad", evidence=""), None):
            with self.subTest(regression=invalid):
                other["regression"] = invalid
                self.commit_catalog()
                git(self.scan, "push", "origin", "HEAD:refs/heads/main")
                with self.assertRaisesRegex(ValueError, "duplicate Scanbot regression"):
                    catalog_summary(self.config)

    def test_reject_duplicate_features_and_wrong_scope(self):
        self.data["categories"]["重复"] = [dict(self.feature, id=" " + self.feature["id"] + " ")]
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            catalog_summary(self.config)
        self.data["scope"] = "other"
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        with self.assertRaisesRegex(ValueError, "identity"):
            catalog_summary(self.config)

    def test_missing_and_empty_catalogs_request_bootstrap_scan(self):
        needs, summary = catalog_needs_bootstrap(self.config)
        self.assertTrue(needs)
        self.assertEqual(summary["status"], "missing")

        # Directory with unrelated placeholder file is still missing the catalog.
        placeholder = self.scan / ".mtw" / "features" / ".gitkeep"
        placeholder.parent.mkdir(parents=True, exist_ok=True)
        placeholder.write_text("", encoding="utf-8")
        git(self.scan, "add", "--", ".mtw/features/.gitkeep")
        git(self.scan, "commit", "-m", "empty features dir")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        needs, summary = catalog_needs_bootstrap(self.config)
        self.assertTrue(needs)
        self.assertEqual(summary["status"], "missing")

        # Empty file, empty JSON object, empty v1 categories, and empty v2 parts all report empty.
        empty_v1 = dict(self.data, categories={})
        empty_v2 = dict(format="mtw-features-v2", scope=self.data["scope"], head=self.base,
                        repository=self.config["repository"], branch="main", parts={})
        for payload in ("", "   \n", "{}", json.dumps(empty_v1), json.dumps(empty_v2)):
            with self.subTest(payload=payload):
                target = self.scan / self.path
                target.write_text(payload, encoding="utf-8")
                git(self.scan, "add", "--", self.path)
                git(self.scan, "commit", "-m", "empty catalog fixture", "--", self.path)
                git(self.scan, "push", "origin", "HEAD:refs/heads/main")
                needs, summary = catalog_needs_bootstrap(self.config)
                self.assertTrue(needs)
                self.assertEqual(summary["status"], "empty")

        # A clone that predates catalog publication must report unverified rather than false missing.
        qa_before = self.repo.parent / "qa-before-catalog"
        git(self.repo.parent, "clone", str(self.origin), str(qa_before))

        # Valid published catalog does not request bootstrap, even when behind newer commits.
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        needs, summary = catalog_needs_bootstrap(self.config)
        self.assertFalse(needs)
        self.assertEqual(summary["status"], "valid")

        needs_stale, summary_stale = catalog_needs_bootstrap(dict(self.config, repo_dir=str(qa_before)), allow_local_ref=True)
        self.assertFalse(needs_stale)
        self.assertEqual(summary_stale["status"], "unverified")

        # Another clone that hasn't fetched the latest push can still inspect via allow_local_ref=True.
        qa = self.repo.parent / "qa-stale"
        git(self.repo.parent, "clone", str(self.origin), str(qa))
        (self.scan / "login.txt").write_text("Sign out", encoding="utf-8")
        git(self.scan, "commit", "-m", "feat: sign out", "--", "login.txt")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        needs, summary = catalog_needs_bootstrap(self.config)
        self.assertFalse(needs)
        self.assertEqual(summary["status"], "behind")
        needs_local, summary_local = catalog_needs_bootstrap(dict(self.config, repo_dir=str(qa)), allow_local_ref=True)
        self.assertFalse(needs_local)
        self.assertEqual(summary_local["status"], "behind")

        # Wrong scope / corrupted file reports unverified and does not blindly trigger bootstrap.
        self.data["scope"] = "other"
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        needs, summary = catalog_needs_bootstrap(self.config)
        self.assertFalse(needs)
        self.assertEqual(summary["status"], "unverified")

    def test_feature_priority_validation_and_core_module_ranking(self):
        from feature_catalog import feature_priority_rank, module_priority_rank

        self.feature["priority"] = "P0"
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        self.assertEqual(catalog_summary(self.config)["status"], "valid")

        self.feature["priority"] = "P9"
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        with self.assertRaisesRegex(ValueError, "priority"):
            catalog_summary(self.config)

        self.assertEqual(feature_priority_rank("后台", {"id": "ops-console", "priority": "P0"}), (0, "P0"))
        self.assertEqual(
            feature_priority_rank("常规", {"id": "custom", "regression": {"priority": "P0"}}),
            (0, "P0"),
        )
        self.assertEqual(feature_priority_rank("遥测", {"id": "posthog-batch-telemetry-issue-sync"}), (2, "P2"))
        self.assertEqual(feature_priority_rank("玩法·对话", {"id": "dialogue-loop"}), (0, "P0"))
        self.assertEqual(feature_priority_rank("个人资料", {"id": "profile-bio"}), (1, "P1"))
        # Core keywords win ties over secondary keywords, and CJK 管理 alone is not secondary.
        self.assertEqual(feature_priority_rank("", {"id": "账号管理", "name": "账号管理"}), (0, "P0"))
        self.assertEqual(feature_priority_rank("", {"id": "订单管理", "name": "订单管理"}), (0, "P0"))
        self.assertEqual(feature_priority_rank("", {"id": "audit ledger", "name": "audit ledger"}), (0, "P0"))
        self.assertEqual(feature_priority_rank("", {"id": "admin login", "name": "admin login"}), (0, "P0"))
        self.assertEqual(feature_priority_rank("", {"id": "好友列表管理", "name": "好友列表管理"}), (1, "P1"))
        self.assertEqual(feature_priority_rank("", {"id": "后台管理", "name": "后台管理"}), (2, "P2"))
        self.assertLess(module_priority_rank("packages/core"), module_priority_rank("frontend"))
        self.assertLess(module_priority_rank("frontend"), module_priority_rank("apps/admin"))
        self.assertLess(module_priority_rank("src/auth"), module_priority_rank("scripts"))
        self.assertEqual(module_priority_rank("services/auth_utils"), 0)
        self.assertEqual(module_priority_rank("backend/admin"), 2)

    def test_post_commit_rework_allows_ancestor_base_and_rejects_dirty_worktree(self):
        # Simulate an issue branch where Verifybot committed C1 on base_1, and later target advanced to base_2 (merged)
        rework_wt = self.repo.parent / "wt-cat-rework"
        git(self.repo, "worktree", "add", "-b", "mtw/cat-rework", str(rework_wt), self.base)
        git(rework_wt, "config", "user.name", "Featurebot")
        git(rework_wt, "config", "user.email", "feat@example.invalid")
        git(rework_wt, "config", "commit.gpgsign", "false")

        cat_file = rework_wt / self.path
        cat_file.parent.mkdir(parents=True, exist_ok=True)
        cat_file.write_text(json.dumps(self.data), encoding="utf-8")
        git(rework_wt, "add", "--", self.path)
        git(rework_wt, "commit", "-m", "docs(mtw): first catalog attempt")

        # Same-base rework (HEAD is already a child of self.base): committed=False succeeds!
        self.data["categories"]["账号"][0]["focus"] = "更新后的回归焦点"
        cat_file.write_text(json.dumps(self.data), encoding="utf-8")
        git(rework_wt, "add", "--", self.path)
        res = check_publication(rework_wt, self.config, self.path, "allow", self.base, committed=False)
        self.assertEqual(res["features"], 1)

        # Unstaged or untracked file is rejected when committed=False
        (rework_wt / "untracked.tmp").write_text("dirty", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unstaged, untracked or unmerged"):
            check_publication(rework_wt, self.config, self.path, "allow", self.base, committed=False)
        (rework_wt / "untracked.tmp").unlink()

        # Advance target branch to base_2 and merge --no-ff --no-commit base_2 into mtw/cat-rework
        (self.repo / "login.txt").write_text("Sign in v2", encoding="utf-8")
        git(self.repo, "add", "login.txt")
        git(self.repo, "commit", "-m", "feat: sign in v2")
        base_2 = git(self.repo, "rev-parse", "HEAD")

        # Before merging base_2, checking against base_2 fails with Unexpected catalog parent
        self.data["head"] = base_2
        cat_file.write_text(json.dumps(self.data), encoding="utf-8")
        git(rework_wt, "add", "--", self.path)
        with self.assertRaisesRegex(ValueError, "Unexpected catalog parent"):
            check_publication(rework_wt, self.config, self.path, "allow", base_2, committed=False)

        # Reset staged work, merge base_2 (--no-commit), and stage updated catalog -> check_publication succeeds!
        git(rework_wt, "reset", "--hard", "HEAD")
        git(rework_wt, "merge", "--no-ff", "--no-commit", base_2)
        cat_file.write_text(json.dumps(self.data), encoding="utf-8")
        git(rework_wt, "add", "--", self.path)
        res2 = check_publication(rework_wt, self.config, self.path, "allow", base_2, committed=False)
        self.assertEqual(res2["features"], 1)

    def test_scope_migration_mode_reports_migrated_catalog_while_default_stays_strict(self):
        self.data["scope"] = "old-scope-1234"
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")

        # Default strict mode still rejects a mismatched scope.
        with self.assertRaisesRegex(ValueError, "identity"):
            catalog_summary(self.config)

        # Scope migration mode reports scope_mismatch for the same repository + branch.
        migrated = catalog_summary(self.config, allow_scope_migration=True)
        self.assertEqual(migrated["status"], "scope_mismatch")
        self.assertEqual(migrated["delta"], "scope_mismatch")
        self.assertEqual(migrated["previous_scope"], "old-scope-1234")
        self.assertEqual(migrated["features"], 1)
        self.assertEqual(migrated["head"], self.base)

        # Wrong branch or repository is STILL rejected even with allow_scope_migration=True.
        self.data["branch"] = "other-branch"
        self.commit_catalog()
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        with self.assertRaisesRegex(ValueError, "identity"):
            catalog_summary(self.config, allow_scope_migration=True)
