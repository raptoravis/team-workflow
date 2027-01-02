"""Exercise fixture handoff and selection through the worker entry points."""

import unittest

import env_isolation  # noqa: F401
import instructions
import verify_recipes


class PublicImageFixtureHandoffTests(unittest.TestCase):
    def setUp(self):
        self.issue = {
            "title": "匿名进入 Fourteenth Floor 时外部图片加载触发 CORS 错误",
            "description": "DOKI-800，路径 public-catalog。全新匿名 Chromium 进场时立绘加载被 CORS 拒绝。",
        }
        self.candidate = {"base": "a" * 40, "tree": "b" * 40}
        self.paths = [
            "frontend/src/app/ui/playtest-media/route.ts",
            "frontend/src/lib/playtest-media.ts",
            "frontend/src/free-roam/ui/image-cache.ts",
            "frontend/src/free-roam/ui/image-delivery.tsx",
        ]

    def select(self, *, issue=None, paths=None, stage="mtw:verify:stage-1", branch="dev"):
        return verify_recipes.select(
            "github.com/raptoravis/dokiworlds", branch,
            self.issue if issue is None else issue, stage, self.candidate,
            paths=self.paths if paths is None else paths,
        )

    def test_stage_one_prepares_the_release_before_the_browser_run(self):
        recipe, = self.select()
        self.assertEqual(recipe["name"], "doki-public-image-fixture")
        for fragment in (
            "临时 SQLite", "PackVersion", "contentHash", "公开素材映射",
            "Doctor", "浏览器", "原失败图片解码", "清理",
        ):
            self.assertIn(fragment, recipe["instructions"])

    def test_recipe_stays_with_public_guest_image_changes(self):
        for override in (
            {"stage": "mtw:verify:stage-2"},
            {"branch": "master"},
            {"paths": self.paths[:2]},
            {"issue": {"description": "私有草稿图片 CORS 错误"}},
            {"issue": {"description": "匿名 public-catalog 动作目录顺序错误"}},
        ):
            with self.subTest(override=override):
                self.assertEqual(self.select(**override), [])

    def test_dev_handoff_records_replayable_setup_before_review(self):
        worker = instructions.worker_template("multica-devbot-fixer", "dev")
        self.assertIn("发行登记或公开素材映射", worker)
        self.assertIn("零 dotenv 的复建步骤", worker)
        self.assertIn("提审评论", worker)
