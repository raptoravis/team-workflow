"""Tests for finding_intake.py (dedupe + drain gate) and feature_catalog.py (v1/v2 validation)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from contracts import CATALOG_FORMAT_V1, CATALOG_FORMAT_V2, CATALOG_INDEX_PATH, CATALOG_PART_FORMAT
from feature_catalog import validate_catalog
from finding_intake import create_finding_issue
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git, seed_installation
from work_window import configure_work_window


class FindingAndCatalogTests(unittest.TestCase):
    def test_finding_intake_dedupes_and_blocks_during_drain(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            seed_installation(state, repo)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            in_win = datetime(2026, 12, 22, 2, 0, 0, tzinfo=timezone.utc)  # 10:00 Shanghai

            first = create_finding_issue(state, kind="bug", title="登录超时", body="repro", source="qabot", gh=gh, now=in_win)
            self.assertTrue(first["created"])
            self.assertEqual(first["title"], "otw:[bug] 登录超时")

            dup = create_finding_issue(state, kind="bug", title="登录超时!", body="repro2", source="issuebot", gh=gh, now=in_win)
            self.assertFalse(dup["created"])
            self.assertTrue(dup["duplicate"])
            self.assertEqual(dup["issue_number"], first["issue_number"])

            # QA session intake (--kind qa) must also be supported
            qa_sess = create_finding_issue(state, kind="qa", title="login / mobile", body="budget: standard", source="qabot", gh=gh, now=in_win)
            self.assertTrue(qa_sess["created"])
            self.assertEqual(qa_sess["title"], "otw:[qa] login / mobile")

            # Arm drain -> new issues MUST be blocked!
            configure_work_window(state, drain=True, apply=True, now=in_win, gh=gh, orca=orca)
            blocked = create_finding_issue(state, kind="bug", title="新缺陷", body="repro", source="qabot", gh=gh, now=in_win)
            self.assertFalse(blocked["created"])
            self.assertTrue(blocked["blocked"])
            self.assertEqual(blocked["reason"], "work_window_draining")

    def test_feature_catalog_v1_and_v2_validation(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            cfg = seed_installation(state, repo)
            head = run_git(repo, "rev-parse", "HEAD")

            idx_path = repo / CATALOG_INDEX_PATH
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            v1 = {
                "format": CATALOG_FORMAT_V1,
                "scope": cfg["scope"],
                "repository": "acme/demo",
                "branch": "main",
                "head": head,
                "categories": {
                    "auth": [{"id": "login", "name": "Login", "commit": head, "change": "init", "focus": "form"}]
                },
            }
            idx_path.write_text(json.dumps(v1), encoding="utf-8")
            res1 = validate_catalog(repo, repository="acme/demo", branch="main", scope=cfg["scope"], mode="allow", expected_base=head)
            self.assertTrue(res1["ok"], res1)

            # v2 split catalog with duplicate feature ID detection
            part_path = repo / ".otw/features/auth/part-login.json"
            part_path.parent.mkdir(parents=True, exist_ok=True)
            part_path.write_text(json.dumps({
                "format": CATALOG_PART_FORMAT,
                "scope": cfg["scope"],
                "category": "auth",
                "features": [
                    {"id": "login", "name": "Login", "commit": head, "change": "init", "focus": "form"},
                    {"id": "login", "name": "Dup", "commit": head, "change": "dup", "focus": "form"},
                ],
            }), encoding="utf-8")
            v2 = {
                "format": CATALOG_FORMAT_V2,
                "scope": cfg["scope"],
                "repository": "acme/demo",
                "branch": "main",
                "head": head,
                "parts": {"auth/part-login": ".otw/features/auth/part-login.json"},
            }
            idx_path.write_text(json.dumps(v2), encoding="utf-8")
            res2 = validate_catalog(repo, repository="acme/demo", branch="main", scope=cfg["scope"], mode="split", expected_base=head)
            self.assertFalse(res2["ok"])
            self.assertTrue(any("duplicate feature id" in e for e in res2["errors"]))

    def test_quality_mode_prioritizes_core_modules_for_qa_and_testbot(self):
        from contracts import TEST_MANIFEST_FORMAT, TEST_MANIFEST_PATH, TYPE_QA_SESSION
        from general import run_general

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            cfg = seed_installation(state, repo)
            head = run_git(repo, "rev-parse", "HEAD")
            old_sha = "1" * 40
            gh = FakeGitHubClient()

            idx_path = repo / CATALOG_INDEX_PATH
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            v1 = {
                "format": CATALOG_FORMAT_V1,
                "scope": cfg["scope"],
                "repository": "acme/demo",
                "branch": "main",
                "head": head,
                "categories": {
                    "遥测后台": [
                        {"id": "telemetry-sync", "name": "遥测", "priority": "P2", "commit": head, "change": "c", "focus": "f"},
                    ],
                    "常规模块": [
                        {"id": "profile-bio", "name": "个人简介", "priority": "P1", "commit": head, "change": "c", "focus": "f"},
                    ],
                    "核心链路": [
                        {"id": "auth-login", "name": "登录鉴权", "priority": "P0", "commit": head, "change": "c", "focus": "f"},
                        {"id": "billing-checkout", "name": "支付结账", "priority": "P0", "commit": head, "change": "c", "focus": "f"},
                        {"id": "core-active-qa", "name": "进行中核心", "priority": "P0", "commit": head, "change": "c", "focus": "f"},
                    ],
                },
            }
            idx_path.write_text(json.dumps(v1), encoding="utf-8")
            res_ok = validate_catalog(repo, repository="acme/demo", branch="main", scope=cfg["scope"], mode="allow", expected_base=head)
            self.assertTrue(res_ok["ok"], res_ok)

            manifest = repo / TEST_MANIFEST_PATH
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text(json.dumps({
                "format": TEST_MANIFEST_FORMAT,
                "scope": cfg["scope"],
                "last_verified_sha": head,
                "items": {
                    "billing-checkout": {"status": "covered", "feature_commit": old_sha, "unit": ["t.py"]},
                    "core-active-qa": {"status": "covered", "feature_commit": head, "unit": ["t.py"]},
                },
            }), encoding="utf-8")

            # core-active-qa already has an open QA session -> excluded from qa_recommended_targets.
            gh.create_issue(title="otw:[qa] core-active-qa", body="testing core-active-qa", labels=[TYPE_QA_SESSION])

            q = run_general(state, mode="quality", gh=gh)
            self.assertEqual(
                [(t["id"], t["priority"]) for t in q["qa_recommended_targets"]],
                [
                    ("auth-login", "P0"),
                    ("billing-checkout", "P0"),
                    ("profile-bio", "P1"),
                    ("telemetry-sync", "P2"),
                ],
            )
            self.assertEqual(
                [(t["id"], t["priority"], t["status"]) for t in q["test_recommended_targets"]],
                [
                    ("billing-checkout", "P0", "stale"),
                    ("auth-login", "P0", "missing"),
                    ("profile-bio", "P1", "missing"),
                    ("telemetry-sync", "P2", "missing"),
                ],
            )

            # Invalid priority must fail catalog validation.
            v1["categories"]["遥测后台"][0]["priority"] = "P9"
            idx_path.write_text(json.dumps(v1), encoding="utf-8")
            res_bad = validate_catalog(repo, repository="acme/demo", branch="main", scope=cfg["scope"], mode="allow", expected_base=head)
            self.assertFalse(res_bad["ok"])
            self.assertTrue(any("invalid priority" in e for e in res_bad["errors"]))


if __name__ == "__main__":
    unittest.main()
