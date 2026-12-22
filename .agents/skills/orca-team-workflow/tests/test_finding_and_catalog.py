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


if __name__ == "__main__":
    unittest.main()
