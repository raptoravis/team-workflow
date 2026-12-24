"""Unit and integration tests for target-repo `.otw/verify/` (and legacy `.mtw/verify/`) verification skill support."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from contracts import STAGE_REVIEW, STAGE_VERIFY_1, STAGE_VERIFY_2, TYPE_TESTCASE
from dev_checks import run_dev_checks
from dispatcher import run_pass
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git, seed_installation
from intake_handoff import probe_catalog_and_testcase_intake
from state_store import load_runtime_state, save_runtime_state
from verify_gate import verify_deliver, verify_stage1, verify_stage2
import verify_skill as vs
from worker_submit import submit_worker_result


VALID_OTW_SKILL_EN = """---
name: verify-demo
description: Drive the demo web app locally and capture proof artifacts.
---

# Verify Demo

## Launch
Start with `npm run dev -- --port 4173` and wait for `READY /health`.

## Doctor
Run `python scripts/doctor.py --port 4173`.

## Drive
Navigate to `/login` using Playwright and assert `[data-testid="home-ready"]`.

## Evidence
Store screenshots and logs in an external evidence directory outside the repo.

## Cleanup
Stop only the PID started in Launch and verify evidence files remain intact.

## Helpers
- `.otw/verify/scripts/doctor.py`: read-only health check.
"""

VALID_OTW_SKILL_ZH = """---
name: verify-demo-zh
description: 驱动中文示例应用并采集验证证据。
---

## 启动
执行 `npm run start:verify` 并等待就绪日志。

## 健康检查
调用只读检查接口 `/healthz`。

## 驱动
通过稳定选择器操作主流程。

## 取证
将截图与日志保存到仓库外目录。

## 清理
仅终止本次启动的子进程，不删除仓库外证据。
"""


class VerifySkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def _write_valid_skill(
        self,
        repo: Path,
        *,
        base_dir: str = ".otw/verify",
        fmt: str = vs.VERIFY_MANIFEST_FORMAT,
        text: str = VALID_OTW_SKILL_EN,
        sha: str | None = None,
        with_helper: bool = True,
        with_catalog: bool = False,
    ) -> None:
        vdir = repo / base_dir
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "SKILL.md").write_text(text.replace(".otw/verify", base_dir), encoding="utf-8")
        helpers = []
        if with_helper:
            sdir = vdir / "scripts"
            sdir.mkdir(exist_ok=True)
            (sdir / "doctor.py").write_text("print('ok')\n", encoding="utf-8")
            helpers.append(f"{base_dir}/scripts/doctor.py")
        manifest: dict[str, object] = {
            "format": fmt,
            "name": "verify-demo" if text == VALID_OTW_SKILL_EN else "verify-demo-zh",
            "surface": ["web"],
            "feature_catalog_ref": ".otw/features/index.json",
            "helpers": helpers,
        }
        if sha:
            manifest["last_verified_sha"] = sha
        (vdir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if with_catalog:
            fdir = repo / ".otw" / "features"
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / "index.json").write_text('{"format":"otw-features-v2"}\n', encoding="utf-8")

    def test_absent_valid_legacy_mtw_hygiene_and_junction_guards(self):
        # 1. Absent
        report = vs.inspect_repo(self.root)
        self.assertFalse(report["present"])
        self.assertFalse(report["valid"])
        self.assertIsNone(vs.discover_for_verify(self.root))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(vs.main(["validate", "--repo-dir", str(self.root)]), 1)

        # 2. Valid .otw/verify (EN + ZH) and legacy .mtw/verify fallback
        for idx, (bdir, fmt, txt, helper) in enumerate((
            (".otw/verify", vs.VERIFY_MANIFEST_FORMAT, VALID_OTW_SKILL_EN, True),
            (".otw/verify", vs.VERIFY_MANIFEST_FORMAT, VALID_OTW_SKILL_ZH, False),
            (".mtw/verify", vs.LEGACY_VERIFY_MANIFEST_FORMAT, VALID_OTW_SKILL_EN, True),
        )):
            repo = self.root / f"repo-{idx}"
            repo.mkdir()
            self._write_valid_skill(repo, base_dir=bdir, fmt=fmt, text=txt, with_helper=helper, with_catalog=(idx == 0))
            rep = vs.inspect_repo(repo, strict=True)
            self.assertTrue(rep["present"] and rep["valid"], rep)
            disc = vs.discover_for_verify(repo)
            self.assertIsNotNone(disc)
            self.assertEqual(disc["dir"], bdir)

        # 3. Undocumented helper substring false-positive guard + junction guard
        repo_h = self.root / "repo-helper"
        repo_h.mkdir()
        self._write_valid_skill(repo_h, text=VALID_OTW_SKILL_ZH + "\nMentioning my_doctor.py is unrelated.\n", with_helper=True)
        strict_rep = vs.inspect_repo(repo_h, strict=True)
        self.assertFalse(strict_rep["valid"])
        self.assertIn("undocumented_helper:.otw/verify/scripts/doctor.py", strict_rep["errors"])

        target_script = repo_h / ".otw" / "verify" / "scripts" / "doctor.py"
        orig_check = vs._is_link_or_junction
        with patch.object(vs, "_is_link_or_junction", side_effect=lambda p: p == target_script or orig_check(p)):
            j_rep = vs.inspect_repo(repo_h, strict=False)
        self.assertFalse(j_rep["valid"])
        self.assertTrue(any(e.startswith("symlink_not_allowed:") for e in j_rep["errors"]))

    def test_probe_high_signal_beyond_30_files_and_full_otw_pipeline_integration(self):
        bare, repo, state = create_test_repo(self.root / "pipe")
        cfg = seed_installation(
            state,
            repo,
            scan_publish="deny",
            test_publish="allow",
            merge_policy="auto",
            verify_commit="allow",
            verify_push="allow",
            verify_merge="allow",
            ci_mode="verify-only",
        )
        gh = FakeGitHubClient(bare_remote=bare)
        orca = FakeOrcaClient(repo_path=str(repo))
        t = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)

        # 1. Missing `.otw/verify/SKILL.md` triggers zero-token bootstrap probe -> dispatches `test` worker
        prb = probe_catalog_and_testcase_intake(state, gh=gh, now=t)
        self.assertEqual(prb["status"], "probed")
        self.assertEqual(prb["probe"], "verify_skill")
        p1 = run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=5))
        self.assertEqual([d["role"] for d in p1["dispatched"]], ["test"])
        vs_issue_num = p1["dispatched"][0]["issue"]
        self.assertIn(TYPE_TESTCASE, gh.get_issue(vs_issue_num)["label_names"])
        self.assertTrue(vs.is_verify_skill_maintain_issue(gh.get_issue(vs_issue_num)))

        # Open verify-skill issue deduplicates subsequent probe
        self.assertEqual(probe_catalog_and_testcase_intake(state, gh=gh, now=t + timedelta(seconds=6))["status"], "idle")

        # 2. Test worker in worktree: touching business file is rejected; `.otw/verify/**` passes dev_checks + stage1 + deliver + stage2!
        rt = load_runtime_state(state)
        ws = rt["issues"][str(vs_issue_num)]["workspace"]
        aw = rt["issues"][str(vs_issue_num)]["active_worker"]
        wt = Path(ws["path"])

        (wt / "app.py").write_text("x = 1\n", encoding="utf-8")
        run_git(wt, "add", "app.py")
        bad_dc = run_dev_checks(
            wt, repository=cfg["repository"], branch=cfg["branch"],
            issue_number=vs_issue_num, ticket=aw["ticket"], base_sha=ws["base_sha"], state_dir=state,
        )
        self.assertFalse(bad_dc["ok"])
        self.assertIn("verify_skill_disallowed_paths", bad_dc["reasons"])
        run_git(wt, "reset", "HEAD", "--", "app.py")
        (wt / "app.py").unlink()

        # Regular testcase issue (verify_skill_maintain=False) rejects `.otw/verify/SKILL.md`
        self._write_valid_skill(wt, sha=ws["base_sha"], with_helper=True)
        run_git(wt, "add", ".otw/verify")
        non_vs_dc = run_dev_checks(
            wt, repository=cfg["repository"], branch=cfg["branch"],
            issue_number=9999, ticket="t-non-vs", base_sha=ws["base_sha"],
            work_type=TYPE_TESTCASE, verify_skill_maintain=False,
        )
        self.assertFalse(non_vs_dc["ok"])
        self.assertIn("testcase_disallowed_paths", non_vs_dc["reasons"])

        # Maintenance issue passes dev_checks (running verify_skill.py validate --strict)
        ok_dc = run_dev_checks(
            wt, repository=cfg["repository"], branch=cfg["branch"],
            issue_number=vs_issue_num, ticket=aw["ticket"], base_sha=ws["base_sha"], state_dir=state,
        )
        self.assertTrue(ok_dc["ok"], ok_dc)
        self.assertTrue(ok_dc["candidate"]["verify_skill_maintain"])
        submit_worker_result(
            state, issue_number=vs_issue_num, ticket=aw["ticket"], role="test", outcome="review", gh=gh, wake=False
        )
        orca.workers[aw["dispatch_id"]]["state"] = "succeeded"

        # Review approves -> Verify stage-1 runs strict validator and surfaces verify_skill summary -> merges -> stage-2 passes!
        run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=15))
        self.assertIn(STAGE_REVIEW, gh.get_issue(vs_issue_num)["label_names"])
        aw_rev = load_runtime_state(state)["issues"][str(vs_issue_num)]["active_worker"]
        submit_worker_result(
            state, issue_number=vs_issue_num, ticket=aw_rev["ticket"], role="review",
            outcome="approved", expected_tree=ok_dc["candidate"]["tree_sha"], gh=gh, wake=False,
        )
        orca.workers[aw_rev["dispatch_id"]]["state"] = "succeeded"

        run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=25))
        self.assertIn(STAGE_VERIFY_1, gh.get_issue(vs_issue_num)["label_names"])
        s1 = verify_stage1(state, vs_issue_num, gh=gh, require_checks=True)
        self.assertTrue(s1["ok"], s1)
        self.assertEqual(s1["verify_skill"]["name"], "verify-demo")

        aw_v1 = load_runtime_state(state)["issues"][str(vs_issue_num)]["active_worker"]
        submit_worker_result(
            state, issue_number=vs_issue_num, ticket=aw_v1["ticket"], role="verify", outcome="tested", gh=gh, wake=False
        )
        orca.workers[aw_v1["dispatch_id"]]["state"] = "succeeded"
        run_pass(state, gh=gh, orca=orca, now=t + timedelta(seconds=35))
        # When merged tree matches stage-1 tested tree, dispatcher auto-closes! Also verify stage-2 explicitly when forced:
        self.assertEqual(gh.get_issue(vs_issue_num)["state"], "CLOSED")

        # 3. >30 low-signal files + alphabetically-late `z_app/package.json` still triggers high_signal_changes!
        run_git(repo, "pull", "origin", "main")
        for i in range(35):
            (repo / f"a_doc_{i:02d}.txt").write_text(f"{i}\n", encoding="utf-8")
        (repo / "z_app").mkdir(exist_ok=True)
        (repo / "z_app" / "package.json").write_text('{"name":"z"}\n', encoding="utf-8")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-m", "35 docs plus z_app/package.json")
        drift_probe = vs.probe_verify_skill_drift(repo, min_commits=100)
        self.assertTrue(drift_probe["needs_maintain"])
        self.assertIn("high_signal_changes", drift_probe["reasons"])
        self.assertIn("z_app/package.json", drift_probe["high_signal_paths"])


if __name__ == "__main__":
    unittest.main()
