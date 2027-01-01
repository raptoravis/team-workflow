"""Use a disposable bare origin and two independent clones. Never publish outside the fixture."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cleanup import local_paths
from feature_catalog import (
    catalog_needs_bootstrap,
    catalog_path,
    catalog_read_identity,
    catalog_summary,
    check_publication,
    feature_priority_rank,
    module_priority_rank,
    part_path,
    parts_root,
    validate_head_catalog,
)
from native_contract import scope_digest
from setup_workflow import common, git, repository_id, worktree


class CatalogPaths(unittest.TestCase):
    def test_split_catalog_sharing_is_limited_to_the_mtw_installation_and_branch_pair(self):
        main = dict(workspace="w", project="p", repository="github.com/raptoravis/team-workflow", branch="main")
        rsi = dict(main, branch="rsi")
        path = catalog_path(main)
        data = dict(repository=main["repository"], format="mtw-features-v2", branch="main", scope=scope_digest(main))
        self.assertEqual(catalog_read_identity(rsi, path, data), "shared")
        self.assertIsNone(catalog_read_identity(rsi, path, dict(data, format="mtw-features-v1")))
        self.assertIsNone(catalog_read_identity(rsi, ".mtw/features/old.json", data))
        for cfg, index in (
            (dict(rsi, project="other"), data),
            (dict(rsi, workspace="other"), data),
            (dict(rsi, branch="staging"), data),
            (rsi, dict(data, branch="staging", scope=scope_digest(rsi))),
            (rsi, dict(data, repository="github.com/other/repo", scope=scope_digest(rsi))),
            (rsi, dict(data, scope="foreign")),
        ):
            with self.subTest(config=cfg, index=index):
                self.assertIsNone(catalog_read_identity(cfg, path, index, allow_scope_migration=True))
        other = dict(main, repository="github.com/other/repo")
        foreign = dict(data, repository=other["repository"], scope=scope_digest(other))
        self.assertIsNone(catalog_read_identity(dict(other, branch="rsi"), path, foreign))

    def test_unattended_git_failure_requires_exact_github_ref_and_commit(self):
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


    def test_priority_precedence_across_regressions_and_part_paths(self):
        feature = dict(id="profile-bio", regression=[{"priority": "P1"}, {"priority": " p0 "}])
        for cases in (feature["regression"], list(reversed(feature["regression"]))):
            candidate = dict(feature, regression=cases)
            self.assertEqual(feature_priority_rank("Profile", candidate), (0, "P0"))
            self.assertEqual(
                feature_priority_rank("Auth", dict(candidate, priority="P2")), (2, "P2")
            )

        self.assertEqual(feature_priority_rank("Profile", {}, "ops/part-auth"), (0, "P0"))
        self.assertEqual(feature_priority_rank("Profile", {}, "ops/part-metrics"), (2, "P2"))
        self.assertEqual(feature_priority_rank("Profile", {}, "people/part-bio"), (1, "P1"))
        for path, rank in (("services/admin-auth", 0), ("services/metrics", 2), ("apps/profile", 1)):
            with self.subTest(path=path):
                self.assertEqual(module_priority_rank(path), rank)


class FeatureCatalog(unittest.TestCase):
    def test_catalog_refresh_cannot_refresh_the_introduction_date(self):
        self.feature["introduced_commit"] = self.base
        previous = self.commit_catalog()
        self.data["head"] = previous
        self.feature["introduced_commit"] = previous
        target = self.scan / self.path
        target.write_text(json.dumps(self.data), encoding="utf8")
        git(self.scan, "add", "--", self.path)
        with self.assertRaisesRegex(ValueError, "introduced_commit"):
            check_publication(self.scan, self.config, self.path, "allow", previous)

    def test_catalog_refresh_preserves_archive_rules_in_staged_and_committed_publications(self):
        self.data["exploration"] = dict(archived_features={"login": "user paused this feature"})
        archived = self.commit_catalog()
        self.data["head"] = archived
        target = self.scan / self.path
        target.write_text(json.dumps(self.data), encoding="utf8")
        git(self.scan, "add", "--", self.path)
        self.assertEqual(check_publication(self.scan, self.config, self.path, "allow", archived)["features"], 1)
        self.data.pop("exploration")
        target.write_text(json.dumps(self.data), encoding="utf8")
        git(self.scan, "add", "--", self.path)
        with self.assertRaisesRegex(ValueError, "archive rules"):
            check_publication(self.scan, self.config, self.path, "allow", archived)
        git(self.scan, "commit", "-m", "invalid automatic reactivation")
        with self.assertRaisesRegex(ValueError, "archive rules"):
            check_publication(self.scan, self.config, self.path, "allow", archived, committed=True)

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

    def test_legacy_catalog_is_read_only_even_with_an_old_publication_grant(self):
        legacy = ".mtw/features/" + scope_digest(self.config) + ".json"
        self.path = legacy
        for mode in ("allow", "split"):
            with self.subTest(mode=mode):
                if mode == "split":
                    self.stage_split_catalog(self.split_parts())
                else:
                    target = self.scan / legacy
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(json.dumps(self.data), encoding="utf-8")
                    git(self.scan, "add", "--", legacy)
                with self.assertRaisesRegex(ValueError, "publication grant"):
                    check_publication(self.scan, self.config, legacy, mode, self.base)
                git(self.scan, "commit", "-m", "legacy publication fixture")
                with self.assertRaisesRegex(ValueError, "publication grant"):
                    check_publication(self.scan, self.config, legacy, mode, self.base, committed=True)
                with self.assertRaisesRegex(ValueError, "publication grant"):
                    validate_head_catalog(self.scan, self.config, legacy, mode)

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

    def stage_split_catalog(self, parts):
        index = {key: part["category"] for key, part in parts.items()}
        data = {key: value for key, value in self.data.items() if key != "categories"}
        data.update(format="mtw-features-v2", parts=index)
        files = {self.path: data}
        files.update({part_path(self.path, key): part for key, part in parts.items()})
        for path, document in files.items():
            target = self.scan / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(document), encoding="utf-8")
        git(self.scan, "add", "--", *files)

    def split_parts(self):
        part = dict(format="mtw-features-part-v1", scope=self.data["scope"],
                    category="Account", features=[dict(self.feature)])
        return {
            "accounts/part-login": part,
            "billing/part-pay": dict(part, category="Billing",
                                     features=[dict(self.feature, id="pay")]),
        }

    def test_bidirectional_catalog_reads_preserve_publication_and_coverage_boundaries(self):
        import general_quality
        import publisher_plan

        # Keep all Git operations on the disposable bare repository.
        main = dict(self.config, repository="github.com/raptoravis/team-workflow")
        rsi = dict(main, branch="rsi")
        for module in ("feature_catalog", "general_quality"):
            self.enterContext(patch(module + ".repository_id", return_value=main["repository"]))
        manifest = self.scan / ".mtw/tests/manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps(dict(
            format="mtw-tests-manifest-v1", scope=scope_digest(rsi), last_verified_sha=self.base,
            items={"login": dict(feature_commit=self.base, status="qa_only", reason="manual")},
        )), encoding="utf-8")
        git(self.scan, "add", ".mtw/tests/manifest.json")
        git(self.scan, "commit", "-m", "record rsi-only QA evidence")

        for owner, peer in ((rsi, main), (main, rsi)):
            base = git(self.scan, "rev-parse", "HEAD")
            self.data.update(repository=owner["repository"], branch=owner["branch"],
                             scope=scope_digest(owner), head=base)
            self.stage_split_catalog(self.split_parts())
            self.assertEqual(check_publication(self.scan, owner, self.path, "split", base)["features"], 2)
            with self.assertRaisesRegex(ValueError, "identity"):
                check_publication(self.scan, peer, self.path, "split", base)
            git(self.scan, "commit", "-m", "publish on " + owner["branch"])
            self.assertEqual(validate_head_catalog(self.scan, owner, self.path, "split")["features"], 2)
            with self.assertRaisesRegex(ValueError, "identity"):
                validate_head_catalog(self.scan, peer, self.path, "split")
            git(self.scan, "push", "origin", "HEAD:refs/heads/main", "HEAD:refs/heads/rsi")
            summary = catalog_summary(peer, allow_scope_migration=True)
            self.assertEqual((summary["status"], summary["features"]), ("valid", 2))
            self.assertEqual(catalog_summary(peer), summary)
            for cfg in (main, rsi):
                report = general_quality.read_quality(cfg)
                self.assertEqual(len(report["groups"]), 2)
                self.assertEqual(report["manifest"] is not None, cfg == rsi)
                targets = publisher_plan.recommended_targets(cfg, summary)
                self.assertEqual({row["id"] for row in targets}, {"pay"} if cfg == rsi else {"login", "pay"})

    def test_merged_main_index_with_rsi_shards_checks_actual_scope_and_freshness(self):
        main = dict(self.config, repository="github.com/raptoravis/team-workflow")
        rsi = dict(main, branch="rsi")
        self.enterContext(patch("feature_catalog.repository_id", return_value=main["repository"]))
        self.data.update(repository=main["repository"], scope=scope_digest(rsi))
        parts = self.split_parts()
        self.stage_split_catalog(parts)
        (self.scan / "login.txt").write_text("new product behavior", encoding="utf-8")
        git(self.scan, "commit", "-am", "merge rsi catalog and product changes")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main", "HEAD:refs/heads/rsi")
        for cfg in (main, rsi):
            self.assertEqual(catalog_summary(cfg)["status"], "behind")
            self.assertEqual(catalog_summary(cfg, allow_scope_migration=True)["status"], "behind")
        parts["billing/part-pay"]["scope"] = scope_digest(main)
        self.stage_split_catalog(parts)
        git(self.scan, "commit", "-m", "inconsistent shard")
        git(self.scan, "push", "origin", "HEAD:refs/heads/main")
        with self.assertRaisesRegex(ValueError, "part identity mismatch"):
            catalog_summary(main)

    def test_staged_split_catalog_rejects_duplicate_keys_and_regression_ids(self):
        parts = self.split_parts()
        login, pay = parts.values()
        regression = dict(id="case-login", priority="P0", precondition="Signed out",
                          expected="Login works", evidence="Home page reached")
        login["features"][0]["regression"] = regression
        pay["features"][0]["regression"] = dict(regression, id="case-pay")
        self.stage_split_catalog(parts)

        def check():
            return check_publication(self.scan, self.config, self.path, "split", self.base)

        self.assertEqual(check()["features"], 2)
        pay["features"][0]["regression"]["id"] = " case-login "
        self.stage_split_catalog(parts)
        with self.assertRaisesRegex(ValueError, "duplicate Scanbot regression"):
            check()

        pay["features"][0]["regression"]["id"] = "case-pay"
        self.stage_split_catalog(parts)
        for path, duplicate in (
            (self.path, '"parts": {}, "parts":'),
            (part_path(self.path, "billing/part-pay"), '"features": [], "features":'),
        ):
            with self.subTest(path=path):
                file = self.scan / path
                original = file.read_text(encoding="utf-8")
                key = duplicate.rsplit(", ", 1)[1]
                self.assertIn(key, original)
                file.write_text(original.replace(key, duplicate, 1), encoding="utf-8")
                git(self.scan, "add", "--", path)
                with self.assertRaisesRegex(ValueError, "Duplicate catalog key"):
                    check()
                file.write_text(original, encoding="utf-8")
                git(self.scan, "add", "--", path)

    def test_split_publication_allows_replacing_a_shard_and_rejects_unindexed_additions(self):
        parts = self.split_parts()
        self.stage_split_catalog(parts)
        git(self.scan, "commit", "-m", "publish initial split catalog")
        base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = base
        old_key = "billing/part-pay"
        old_path = part_path(self.path, old_key)
        parts["billing/part-checkout"] = parts.pop(old_key)
        git(self.scan, "rm", "--", old_path)
        self.stage_split_catalog(parts)

        def check():
            return check_publication(self.scan, self.config, self.path, "split", base)

        self.assertEqual(check(), {"revision": git(self.scan, "write-tree"), "features": 2})
        orphan = part_path(self.path, "billing/part-orphan")
        (self.scan / orphan).write_text(json.dumps(parts["billing/part-checkout"]), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unstaged, untracked or unmerged"):
            check()
        git(self.scan, "add", "--", orphan)
        with self.assertRaisesRegex(ValueError, "Outside Scanbot publication scope"):
            check()

    def test_inherited_orphans_are_rejected_before_and_after_publication(self):
        parts = self.split_parts()
        self.stage_split_catalog(parts)
        orphan = self.scan / part_path(self.path, "billing/part-orphan")
        orphan.write_text(json.dumps(parts["billing/part-pay"]), encoding="utf-8")
        git(self.scan, "add", "--", str(orphan))
        git(self.scan, "commit", "-m", "existing unindexed shard")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        self.stage_split_catalog(parts)
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog"):
            check_publication(self.scan, self.config, self.path, "split", self.base)
        git(self.scan, "commit", "-m", "index update retaining orphan")
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog"):
            check_publication(self.scan, self.config, self.path, "split", self.base, committed=True)
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog"):
            validate_head_catalog(self.scan, self.config, self.path, "split")

    def test_removing_category_requires_removing_its_previous_shard(self):
        parts = self.split_parts()
        self.stage_split_catalog(parts)
        git(self.scan, "commit", "-m", "two categories")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        parts.pop("billing/part-pay")
        self.stage_split_catalog(parts)
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog"):
            check_publication(self.scan, self.config, self.path, "split", self.base)
        git(self.scan, "rm", "--", part_path(self.path, "billing/part-pay"))
        self.assertEqual(check_publication(self.scan, self.config, self.path, "split", self.base)["features"], 1)

    def test_inherited_non_catalog_files_cannot_hide_in_the_publication_tree(self):
        extra = self.scan / ".mtw/features/scan-report.md"
        extra.parent.mkdir(parents=True)
        extra.write_text("Old scan report", encoding="utf-8")
        git(self.scan, "add", "--", str(extra))
        git(self.scan, "commit", "-m", "old report")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        (self.scan / self.path).write_text(json.dumps(self.data), encoding="utf-8")
        git(self.scan, "add", "--", self.path)
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog.*scan-report"):
            check_publication(self.scan, self.config, self.path, "allow", self.base)

    def test_first_publication_can_remove_an_empty_placeholder(self):
        placeholder = self.scan / ".mtw/features/.gitkeep"
        placeholder.parent.mkdir(parents=True)
        placeholder.write_text("", encoding="utf-8")
        git(self.scan, "add", "--", str(placeholder))
        git(self.scan, "commit", "-m", "empty catalog directory")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        (self.scan / self.path).write_text(json.dumps(self.data), encoding="utf-8")
        git(self.scan, "add", "--", self.path)
        git(self.scan, "rm", "--", str(placeholder))
        self.assertEqual(check_publication(self.scan, self.config, self.path, "allow", self.base)["features"], 1)

    def test_single_file_publication_requires_removing_old_parts(self):
        parts = self.split_parts()
        self.stage_split_catalog(parts)
        git(self.scan, "commit", "-m", "split catalog")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        (self.scan / self.path).write_text(json.dumps(self.data), encoding="utf-8")
        git(self.scan, "add", "--", self.path)
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog"):
            check_publication(self.scan, self.config, self.path, "allow", self.base)
        git(self.scan, "rm", "--", *(part_path(self.path, key) for key in parts))
        self.assertEqual(check_publication(self.scan, self.config, self.path, "allow", self.base)["features"], 1)

    def test_legacy_split_migration_can_delete_only_matching_legacy_files(self):
        canonical = self.path
        self.path = ".mtw/features/" + scope_digest(self.config) + ".json"
        legacy = self.path
        parts = self.split_parts()
        self.stage_split_catalog(parts)
        git(self.scan, "commit", "-m", "legacy split catalog")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        self.path = canonical
        self.stage_split_catalog(parts)
        with self.assertRaisesRegex(ValueError, "Unreferenced catalog"):
            check_publication(self.scan, self.config, self.path, "split", self.base)
        git(self.scan, "rm", "--", legacy, *(part_path(legacy, key) for key in parts))
        self.assertEqual(check_publication(self.scan, self.config, self.path, "split", self.base)["features"], 2)

    def test_legacy_cleanup_does_not_authorize_deleting_another_branch_catalog(self):
        legacy = ".mtw/features/" + scope_digest(self.config) + ".json"
        document = dict(self.data, branch="another-branch")
        target = self.scan / legacy
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(document), encoding="utf-8")
        git(self.scan, "add", "--", legacy)
        git(self.scan, "commit", "-m", "another installation catalog")
        self.base = git(self.scan, "rev-parse", "HEAD")
        self.data["head"] = self.base
        (self.scan / self.path).write_text(json.dumps(self.data), encoding="utf-8")
        git(self.scan, "add", "--", self.path)
        git(self.scan, "rm", "--", legacy)
        with self.assertRaisesRegex(ValueError, "Outside Scanbot publication scope"):
            check_publication(self.scan, self.config, self.path, "allow", self.base)

    def test_split_scope_migration_requires_all_shards_to_match_index_scope(self):
        parts = self.split_parts()
        current_scope = self.data["scope"]
        self.data["scope"] = "previous-scope"
        for part in parts.values():
            part["scope"] = self.data["scope"]

        def publish():
            self.stage_split_catalog(parts)
            git(self.scan, "commit", "-m", "publish migration fixture")
            git(self.scan, "push", "origin", "HEAD:refs/heads/main")
            return git(self.scan, "rev-parse", "HEAD")

        tip = publish()
        with self.assertRaisesRegex(ValueError, "catalog identity mismatch"):
            catalog_summary(self.config)
        self.assertEqual(catalog_summary(self.config, allow_scope_migration=True), {
            "status": "scope_mismatch", "delta": "scope_mismatch", "previous_scope": "previous-scope",
            "path": self.path, "tip": tip, "head": self.base, "categories": 2, "features": 2,
        })

        parts["billing/part-pay"]["scope"] = current_scope
        publish()
        with self.assertRaisesRegex(ValueError, "part identity mismatch"):
            catalog_summary(self.config, allow_scope_migration=True)

    def test_published_testcase_assets_keep_split_catalog_current(self):
        self.stage_split_catalog(self.split_parts())
        git(self.scan, "commit", "-m", "publish split catalog")
        catalog_commit = git(self.scan, "rev-parse", "HEAD")

        manifest_path = ".mtw/tests/manifest.json"
        manifest = self.scan / manifest_path
        manifest.parent.mkdir(parents=True)
        test_path = "tests/test_login.py"
        test = self.scan / test_path
        test.parent.mkdir()
        test.write_text('"""Fixture test asset."""\n', encoding="utf-8")
        subject = "test(mtw): update automated test suite " + self.data["scope"]

        def publish(verified_sha):
            manifest.write_text(json.dumps(dict(
                format="mtw-tests-manifest-v1", scope=self.data["scope"],
                last_verified_sha=verified_sha, items={},
            )), encoding="utf-8")
            git(self.scan, "add", "--", manifest_path, test_path)
            git(self.scan, "commit", "-m", subject)
            git(self.scan, "push", "origin", "HEAD:refs/heads/main")
            return catalog_summary(self.config)

        current = publish(catalog_commit)
        self.assertEqual((current["status"], current["delta"], current["head"], current["features"]),
                         ("valid", "test_assets_only", self.base, 2))
        stale = publish(self.base)
        self.assertEqual((stale["status"], stale["delta"], stale["head"], stale["features"]),
                         ("behind", "behind", self.base, 2))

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
        from feature_catalog import priority_keywords
        rules = priority_keywords({"priority_keywords": {"core": ["玩法", "dialogue", "story"], "core_modules": ["game"]}})
        self.assertEqual(feature_priority_rank("玩法·对话", {"id": "dialogue-loop"}, keywords=rules), (0, "P0"))
        self.assertEqual(feature_priority_rank("", {"id": "inventory-story"}), (1, "P1"))
        self.assertEqual(feature_priority_rank("", {"id": "inventory-story"}, keywords=rules), (0, "P0"))
        self.assertEqual(feature_priority_rank("", {"id": "inventory-history"}, keywords=rules), (1, "P1"))
        self.assertEqual(feature_priority_rank("", {"id": "story", "priority": "P2"}, keywords=rules), (2, "P2"))
        self.assertEqual(module_priority_rank("src/game"), 1)
        self.assertEqual(module_priority_rank("src/game", keywords=rules), 0)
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
