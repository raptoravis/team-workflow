import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import instructions
import publisher_check
import feature_catalog
from native_contract import scope_digest

SCRIPTS = Path(publisher_check.__file__).parent


class PublisherChecks(unittest.TestCase):
    def test_origin_checks_single_fetch_and_push_without_exposing_urls(self):
        repo = "github.com/org/project"
        url = "https://github.com/org/project.git"

        def check(config=url, fetch=url, push="git@github.com:org/project.git", names="origin"):
            answers = iter([names, config, fetch, push])
            publisher_check.check_origin(".", repo, lambda *_: (0, next(answers), ""))

        check()
        for field in ("config", "fetch", "push"):
            for bad in ("", url + "\n" + url, "https://private@example.org/org/project.git",
                        "file://github.com/org/project", "https://github.com/org/else.git"):
                with self.subTest(field=field, bad=bad), self.assertRaisesRegex(
                        ValueError, "^(expected_single_origin_url|origin_repository_mismatch)$"):
                    check(**{field: bad})
        with self.assertRaisesRegex(ValueError, "^expected_single_origin$"):
            check(names="origin\nother")

    def test_only_verified_test_asset_delta_does_not_stale_product_catalog(self):
        config = dict(repo_dir=".", workspace="w", project="p", repository="org/repo", branch="dev",
                      test_git_authorization={"scope": {"playwright_root": "frontend"}})
        head, parent, tip = "1"*40, "2"*40, "3"*40
        manifest = dict(format="mtw-tests-manifest-v1", scope=scope_digest(config),
                        last_verified_sha=parent, items={})
        assets = b".mtw/tests/manifest.json\0frontend/tests/unit/resume.test.ts\0frontend/specs/resume.md\0"
        subject = "test(mtw): update automated test suite " + scope_digest(config)

        def classify(paths=assets, msg=subject, **fields):
            with patch.object(feature_catalog.subprocess, "check_output", return_value=paths), \
                    patch.object(feature_catalog, "read_catalog_file", return_value=dict(manifest, **fields)), \
                    patch.object(feature_catalog, "git", side_effect=[tip+" "+parent, msg]):
                return feature_catalog.catalog_delta(config, head, tip)

        self.assertEqual(classify(), "test_assets_only")
        self.assertEqual(classify(b""), "none")
        self.assertEqual(classify(assets+b"frontend/src/game.ts\0"), "behind")
        self.assertEqual(classify(scope="different"), "behind")
        self.assertEqual(classify(last_verified_sha=head), "behind")
        self.assertEqual(classify(msg="unrelated commit"), "behind")
        self.assertEqual(classify(b"frontend/tests/unit/resume.test.ts\0"), "behind")

    def test_both_roles_check_before_publication(self):
        for name in ("multica-testbot-suite", "multica-scanbot-catalog"):
            body = instructions.template(name)
            self.assertIn("dev_checks.py", body)
            self.assertIn("MTW_NATIVE_ISSUE_WORKTREE 1", body)
            self.assertIn("MTW_NATIVE_PRECOMMIT 2", body)
            self.assertIn("禁直推目标", body)
            self.assertEqual("推进索引 head" in body, name == "multica-scanbot-catalog")
            self.assertLess(body.index("git add"), body.index("dev_checks.py"))
        self.assertIn("mtw:type:testcase", instructions.template("multica-testbot-suite"))

    def test_identity_and_worktree_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            base, root = parent / "repo", parent / "registered"
            from repo_fixture import clone_fixture
            clone_fixture(base)
            config = parent / "global"
            config.write_text("[user]\n name = Test fixture\n email = private@example.org\n", encoding="utf8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
            subprocess.run(["git", "-C", str(base), "worktree", "add", "--detach", str(root), "HEAD"],
                           env=env, check=True, capture_output=True)

            def check(target, **overrides):
                result = subprocess.run([sys.executable, str(SCRIPTS / "publisher_check.py"), "--repo", str(target)],
                                        cwd=base, env=dict(env, **overrides), capture_output=True, text=True)
                self.assertNotIn("@", result.stderr + result.stdout)
                return result

            first = check(root)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertTrue(json.loads(first.stdout)["ok"])
            self.assertIn("unregistered_worktree_root", check(base).stderr)
            for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
                self.assertIn("global_git_identity_mismatch", check(root, **{key: "other@example.net"}).stderr)
            draft = root / "untracked-draft"
            draft.write_text("must keep")
            self.assertIn("worktree_not_clean", check(root).stderr)
            with patch.dict(os.environ, env, clear=True):
                publisher_check.check_local(root)
            self.assertEqual(draft.read_text(), "must keep")
            config.write_text("")
            self.assertIn("global_git_identity_unavailable", check(root).stderr)

    def test_pr_merge_testcase_commit_and_validate_head_catalog(self):
        config = dict(
            repo_dir=".", workspace="w", project="p", repository="org/repo", branch="dev",
            test_git_authorization={"scope": {"playwright_root": "frontend"}},
        )
        head, first_parent, pr_head, tip = "1" * 40, "2" * 40, "4" * 40, "3" * 40
        manifest = dict(
            format="mtw-tests-manifest-v1",
            scope=scope_digest(config),
            last_verified_sha=first_parent,
            items={},
        )
        assets = b".mtw/tests/manifest.json\0frontend/tests/unit/resume.test.ts\0"
        git_answers = [
            f"{tip} {first_parent} {pr_head}",
            "Merge pull request #88 from org/fix/mtw-88",
            "fix: mtw:[testcase] [P0] auth-login 补充自动化测试用例 (#88)",
            "",  # git diff first_parent tip excluding tests/features/verify -> empty
            first_parent,
        ]
        with patch.object(feature_catalog.subprocess, "check_output", return_value=assets), \
                patch.object(feature_catalog, "read_catalog_file", return_value=manifest), \
                patch.object(feature_catalog, "git", side_effect=git_answers):
            self.assertEqual(feature_catalog.catalog_delta(config, head, tip), "test_assets_only")

        # validate_head_catalog validates committed catalog on merged HEAD without failing on merged parent diff
        cat_doc = {
            "format": "mtw-features-v1",
            "scope": scope_digest(config),
            "repository": "org/repo",
            "branch": "dev",
            "head": first_parent,
            "categories": {"Auth": [{"id": "auth-login", "name": "Login", "commit": first_parent, "change": "init", "focus": "login"}]},
        }
        with patch.object(feature_catalog, "repository_id", return_value="org/repo"), \
                patch.object(feature_catalog, "git", side_effect=[tip, ""]), \
                patch.object(feature_catalog, "catalog_tree_paths", return_value={".mtw/features/index.json"}), \
                patch.object(feature_catalog, "read_catalog_file", return_value=cat_doc):
            res = feature_catalog.validate_head_catalog(".", config, ".mtw/features/index.json", "allow")
        self.assertEqual(res, {"revision": tip, "features": 1})


if __name__ == "__main__":
    unittest.main()
