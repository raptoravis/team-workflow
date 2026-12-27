"""Unit and integration tests for target-repo `.mtw/verify/` verification skill support."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))

import test_native_verify as tnv
import verify_skill as vs


VALID_SKILL_EN = """---
name: verify-demo
description: Drive the demo web app locally and capture proof artifacts.
---

# Verify Demo

## Launch
Start with `npm run dev -- --port 4173` and wait for `READY /health`.

## Doctor
Run `python .mtw/verify/scripts/doctor.py --port 4173`.

## Drive
Navigate to `/login` using Playwright and assert `[data-testid="home-ready"]`.

## Evidence
Store screenshots and logs in an external evidence directory outside the repo.

## Cleanup
Stop only the PID started in Launch and verify evidence files remain intact.

## Helpers
- `.mtw/verify/scripts/doctor.py`: read-only health check.
"""

VALID_SKILL_ZH = """---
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


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=str(repo),
        text=True,
        encoding="utf-8",
        stderr=subprocess.STDOUT,
    ).strip()


class VerifySkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def _write_valid_skill(self, repo: Path, *, text: str = VALID_SKILL_EN, sha: str | None = None,
                           with_helper: bool = True, with_catalog: bool = False):
        vdir = repo / ".mtw" / "verify"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "SKILL.md").write_text(text, encoding="utf-8")
        helpers = []
        if with_helper:
            sdir = vdir / "scripts"
            sdir.mkdir(exist_ok=True)
            (sdir / "doctor.py").write_text("print('ok')\n", encoding="utf-8")
            helpers.append(".mtw/verify/scripts/doctor.py")
        manifest = {
            "format": vs.VERIFY_MANIFEST_FORMAT,
            "name": "verify-demo" if text == VALID_SKILL_EN else "verify-demo-zh",
            "surface": ["web"],
            "feature_catalog_ref": ".mtw/features/index.json",
            "helpers": helpers,
        }
        if sha:
            manifest["last_verified_sha"] = sha
        (vdir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        if with_catalog:
            fdir = repo / ".mtw" / "features"
            fdir.mkdir(parents=True, exist_ok=True)
            (fdir / "index.json").write_text('{"format":"mtw-features-v2"}\n', encoding="utf-8")

    def test_absent_skill_reports_missing_and_discover_returns_none(self):
        report = vs.inspect_repo(self.root)
        self.assertFalse(report["present"])
        self.assertFalse(report["valid"])
        self.assertIn("missing_verify_skill", report["errors"])
        self.assertIsNone(vs.discover_for_verify(self.root))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = vs.main(["validate", "--repo-dir", str(self.root)])
        self.assertEqual(rc, 1)

    def test_valid_english_and_chinese_skills_pass_strict_validation(self):
        for idx, (text, helper) in enumerate(((VALID_SKILL_EN, True), (VALID_SKILL_ZH, False))):
            repo = self.root / f"repo-{idx}"
            repo.mkdir()
            self._write_valid_skill(repo, text=text, with_helper=helper, with_catalog=(idx == 0))
            report = vs.inspect_repo(repo, strict=True)
            self.assertTrue(report["present"], report)
            self.assertTrue(report["valid"], report)
            self.assertEqual(report["missing_sections"], [])
            self.assertEqual(report["feature_catalog_present"], idx == 0)
            discovered = vs.discover_for_verify(repo)
            self.assertIsNotNone(discovered)
            self.assertEqual(discovered["path"], ".mtw/verify/SKILL.md")
            self.assertTrue(discovered["valid"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = vs.main(["validate", "--repo-dir", str(repo), "--strict"])
            self.assertEqual(rc, 0)

    def test_validation_rejects_bad_frontmatter_placeholders_and_secrets(self):
        repo = self.root / "bad"
        vdir = repo / ".mtw" / "verify"
        vdir.mkdir(parents=True)
        (vdir / "SKILL.md").write_text(
            "---\nname: badname\ndescription: test\n---\n\n## Launch\nTODO: fill <COMMAND>\n"
            "token ghp_1234567890abcdefghij1234567890\n",
            encoding="utf-8",
        )
        report = vs.inspect_repo(repo)
        self.assertTrue(report["present"])
        self.assertFalse(report["valid"])
        errs = "\n".join(report["errors"])
        self.assertIn("invalid_skill_name:badname", errs)
        self.assertIn("missing_section:doctor", errs)
        self.assertIn("placeholder_token", errs)
        self.assertIn("todo_marker", errs)
        self.assertIn("possible_secret:github_token", errs)

    def test_undocumented_helper_warns_by_default_and_fails_in_strict_mode(self):
        repo = self.root / "helpers"
        repo.mkdir()
        self._write_valid_skill(repo, with_helper=True)
        (repo / ".mtw/verify/scripts/orphan.py").write_text("print('orphan')\n", encoding="utf-8")
        normal = vs.inspect_repo(repo, strict=False)
        self.assertTrue(normal["valid"])
        self.assertIn("undocumented_helper:.mtw/verify/scripts/orphan.py", normal["warnings"])
        strict = vs.inspect_repo(repo, strict=True)
        self.assertFalse(strict["valid"])
        self.assertIn("undocumented_helper:.mtw/verify/scripts/orphan.py", strict["errors"])

    def test_manifest_errors_are_detected(self):
        repo = self.root / "bad-manifest"
        repo.mkdir()
        self._write_valid_skill(repo, with_helper=True)
        (repo / ".mtw/verify/manifest.json").write_text(
            json.dumps({
                "format": "wrong-v0",
                "name": "verify-other",
                "last_verified_sha": "not-a-sha",
                "helpers": ["../outside.py", ".mtw/verify/scripts/missing.py"],
            }),
            encoding="utf-8",
        )
        report = vs.inspect_repo(repo)
        self.assertFalse(report["valid"])
        errs = "\n".join(report["errors"])
        self.assertIn("invalid_manifest_format", errs)
        self.assertIn("manifest_name_mismatch", errs)
        self.assertIn("invalid_manifest_last_verified_sha", errs)
        self.assertIn("unsafe_manifest_helper", errs)
        self.assertIn("missing_manifest_helper", errs)

    def test_git_rev_inspection_and_drift_tracking_exclude_mtw_metadata(self):
        repo = self.root / "git-repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        self._write_valid_skill(repo, sha=base_sha, with_helper=True, with_catalog=True)
        _git(repo, "add", ".mtw")
        _git(repo, "commit", "-m", "add verify skill")
        rev_with_skill = _git(repo, "rev-parse", "HEAD")

        (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "update app")

        report = vs.inspect_repo(repo)
        self.assertTrue(report["valid"], report)
        self.assertIsNotNone(report["drift"])
        self.assertTrue(report["drift"]["ancestor"])
        self.assertEqual(report["drift"]["changed_paths"], ["app.py"])

        rev_report = vs.inspect_repo(repo, rev=rev_with_skill)
        self.assertTrue(rev_report["present"])
        self.assertTrue(rev_report["valid"])
        self.assertEqual(rev_report["drift"]["changed_paths"], [])

        discovered_rev = vs.discover_for_verify(repo, rev=rev_with_skill)
        self.assertIsNotNone(discovered_rev)
        self.assertEqual(discovered_rev["last_verified_sha"], base_sha)

    def test_guide_cli_supports_create_and_maintain_with_live_status(self):
        repo = self.root / "guide-repo"
        repo.mkdir()
        out_create = io.StringIO()
        with contextlib.redirect_stdout(out_create):
            rc = vs.main(["guide", "--mode", "create", "--repo-dir", str(repo), "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(out_create.getvalue())
        self.assertEqual(payload["mode"], "create")
        self.assertFalse(payload["status"]["present"])
        self.assertIn(".mtw/verify/SKILL.md", payload["guide"])
        self.assertIn("Launch", payload["guide"])

        self._write_valid_skill(repo, with_helper=True)
        out_maint = io.StringIO()
        with contextlib.redirect_stdout(out_maint):
            rc = vs.main(["guide", "--mode", "maintain", "--repo-dir", str(repo)])
        self.assertEqual(rc, 0)
        text = out_maint.getvalue()
        self.assertIn("verify-demo", text)
        self.assertIn("严禁在维护过程中修改任何业务源码", text)
        self.assertIn("Live Pass", text)

    def test_native_verify_preflight_and_stage2_plan_surface_verify_skill_only_when_present(self):
        helper = tnv.NativeVerifyTests()

        # 1) Absent: preflight omits verify_skill key.
        absent_wt = self.root / "absent-wt"
        absent_wt.mkdir(parents=True)
        io_absent = tnv.FakeVerifyIO(absent_wt)
        helper._seed_issue(io_absent, stage="mtw:verify:stage-1", ticket=f"300.n3.verify.{tnv.VER_ID}")
        res_absent = helper._make_verifier(io_absent).preflight()
        self.assertEqual(res_absent["outcome"], "ready")
        self.assertNotIn("verify_skill", res_absent)

        # 2) Present: stage-1 preflight and stage-2 plan surface compact verify_skill summary.
        wt = self.root / "present-wt"
        wt.mkdir(parents=True)
        self._write_valid_skill(wt, with_helper=True)
        io_present = tnv.FakeVerifyIO(wt)
        helper._seed_issue(io_present, stage="mtw:verify:stage-1", ticket=f"301.n3.verify.{tnv.VER_ID}")
        res_present = helper._make_verifier(io_present).preflight()
        self.assertEqual(res_present["outcome"], "ready")
        self.assertEqual(res_present["verify_skill"]["path"], ".mtw/verify/SKILL.md")
        self.assertEqual(res_present["verify_skill"]["name"], "verify-demo")
        self.assertTrue(res_present["verify_skill"]["valid"])

        # Seed stage-2 on the same worktree and check stage2_plan.
        io_s2 = tnv.FakeVerifyIO(wt)
        helper._seed_issue(io_s2, stage="mtw:verify:stage-2", ticket=f"800.n8.verify.{tnv.VER_ID}")
        io_s2.gh_state["pr_view"]["910"] = {
            "number": 910,
            "state": "MERGED",
            "headRefOid": tnv.SHA_COMMIT,
            "mergeCommit": {"oid": tnv.SHA_MERGED},
            "baseRefName": tnv.BRANCH,
            "isCrossRepository": False,
        }
        io_s2.git_state["fetch_head"] = tnv.SHA_MERGED
        res_s2 = helper._make_verifier(io_s2).stage2_plan()
        self.assertEqual(res_s2["outcome"], "ready")
        self.assertEqual(res_s2["verify_skill"]["path"], ".mtw/verify/SKILL.md")
        self.assertTrue(res_s2["verify_skill"]["valid"])

    def test_validate_verify_skill_paths_and_issue_marker_detection(self):
        self.assertEqual(
            vs.validate_verify_skill_paths([
                ".mtw/verify/SKILL.md",
                ".mtw/verify/manifest.json",
                ".mtw/verify/scripts/doctor.py",
                ".mtw/verify/features/login.md",
            ]),
            [
                ".mtw/verify/SKILL.md",
                ".mtw/verify/manifest.json",
                ".mtw/verify/scripts/doctor.py",
                ".mtw/verify/features/login.md",
            ],
        )
        for bad in (
            [],
            ["backend/app.py"],
            ["tests/test_demo.py"],
            [".mtw/tests/manifest.json"],
            [".mtw/features/index.json"],
            [".mtw/verify/.env"],
            [".mtw/verify/__pycache__/x.pyc"],
            [".mtw/verify/../secret.txt"],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                vs.validate_verify_skill_paths(bad)

        self.assertTrue(vs.is_verify_skill_maintain_issue({"description": "MTW_VERIFY_SKILL_MAINTAIN\n\n### 目标"}))
        self.assertTrue(vs.is_verify_skill_maintain_issue({"metadata": {"mtw_verify_skill_maintain": "1"}}))
        self.assertFalse(vs.is_verify_skill_maintain_issue({"description": "普通测试用例工单"}))
        self.assertFalse(vs.is_verify_skill_maintain_issue(None))

    def test_probe_verify_skill_drift_handles_absent_fresh_minor_high_signal_and_threshold(self):
        repo = self.root / "probe-repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")

        # 1) Missing `.mtw/verify/SKILL.md` -> defaults to bootstrap create (allow_bootstrap=True)
        p0 = vs.probe_verify_skill_drift(repo)
        self.assertTrue(p0["needs_maintain"])
        self.assertEqual(p0["status"], "missing")
        self.assertEqual(p0["action"], "create")
        self.assertEqual(p0["priority"], "P1")
        self.assertEqual(p0["reasons"], ["missing_verify_skill"])

        # Explicit allow_bootstrap=False suppresses bootstrap creation
        p0_no_boot = vs.probe_verify_skill_drift(repo, allow_bootstrap=False)
        self.assertFalse(p0_no_boot["needs_maintain"])
        self.assertEqual(p0_no_boot["status"], "absent")
        self.assertIsNone(p0_no_boot["action"])

        # 2) Valid without last_verified_sha -> untracked_baseline
        self._write_valid_skill(repo, sha=None, with_helper=True)
        _git(repo, "add", ".mtw")
        _git(repo, "commit", "-m", "add verify skill without baseline")
        p1 = vs.probe_verify_skill_drift(repo)
        self.assertTrue(p1["needs_maintain"])
        self.assertEqual(p1["status"], "untracked_baseline")
        self.assertEqual(p1["priority"], "P1")

        # 3) Record baseline SHA -> fresh
        base_sha = _git(repo, "rev-parse", "HEAD")
        self._write_valid_skill(repo, sha=base_sha, with_helper=True)
        _git(repo, "add", ".mtw")
        _git(repo, "commit", "-m", "record baseline")
        p2 = vs.probe_verify_skill_drift(repo)
        self.assertFalse(p2["needs_maintain"])
        self.assertEqual(p2["status"], "fresh")

        # 4) Minor non-high-signal drift below threshold -> minor_drift (no trigger)
        (repo / "docs.txt").write_text("note 1\n", encoding="utf-8")
        _git(repo, "add", "docs.txt")
        _git(repo, "commit", "-m", "minor note")
        p3 = vs.probe_verify_skill_drift(repo, min_commits=3)
        self.assertFalse(p3["needs_maintain"])
        self.assertEqual(p3["status"], "minor_drift")

        # 5) Commit threshold reached (non-high-signal) -> stale P2
        for i in range(2, 4):
            (repo / "docs.txt").write_text(f"note {i}\n", encoding="utf-8")
            _git(repo, "add", "docs.txt")
            _git(repo, "commit", "-m", f"minor note {i}")
        p4 = vs.probe_verify_skill_drift(repo, min_commits=3)
        self.assertTrue(p4["needs_maintain"])
        self.assertEqual(p4["status"], "stale")
        self.assertEqual(p4["priority"], "P2")
        self.assertIn("commit_threshold_reached", p4["reasons"])

        # 6) High-signal file change -> stale P1 immediately (even with huge min_commits)
        (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
        _git(repo, "add", "package.json")
        _git(repo, "commit", "-m", "update package.json")
        p5 = vs.probe_verify_skill_drift(repo, min_commits=100)
        self.assertTrue(p5["needs_maintain"])
        self.assertEqual(p5["status"], "stale")
        self.assertEqual(p5["priority"], "P1")
        self.assertIn("high_signal_changes", p5["reasons"])
        self.assertIn("package.json", p5["high_signal_paths"])

        # CLI `probe` subcommand works
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = vs.main(["probe", "--repo-dir", str(repo), "--min-commits", "100"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out.getvalue())["needs_maintain"])

    def test_explorebot_probe_queues_verify_skill_maintain_draft_and_deduplicates(self):
        import native_dispatch as nd

        repo = self.root / "disp-repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        self._write_valid_skill(repo, sha=base_sha, with_helper=True)
        _git(repo, "add", ".mtw")
        _git(repo, "commit", "-m", "add verify skill")
        (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
        _git(repo, "add", "package.json")
        _git(repo, "commit", "-m", "touch package.json")
        tip = _git(repo, "rev-parse", "HEAD")

        disp = object.__new__(nd.NativeDispatcher)
        disp.config = {"repo_dir": str(repo)}
        disp.workspace = tnv.WS
        disp.project = tnv.PROJ
        disp.repository = tnv.REPO
        disp.branch = tnv.BRANCH
        disp.scan_publish = "deny"
        disp.test_publish = "allow"
        disp._ensure_descriptions = lambda items, ignore_errors=True: None

        # Even without `.mtw/features/`, drift on `.mtw/verify/` produces one maintain draft
        drafts = disp._collect_probe_drafts(tip, open_issues=[], qa_items=[])
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["kind"], "testcase")
        self.assertIn(vs.VERIFY_SKILL_MAINTAIN_MARKER, drafts[0]["body"])
        self.assertIn("package.json", drafts[0]["body"])

        # Open verify-skill maintain issue deduplicates
        existing = {
            "id": "open-vs-1",
            "labels": [{"name": "mtw:type:testcase"}],
            "title": drafts[0]["title"],
            "description": drafts[0]["body"],
        }
        self.assertEqual(disp._collect_probe_drafts(tip, open_issues=[existing], qa_items=[]), [])

        # Disabled when test_publish != allow
        disp.test_publish = "deny"
        self.assertEqual(disp._collect_probe_drafts(tip, open_issues=[], qa_items=[]), [])

    def test_bootstrap_defaults_to_creating_verify_skill_when_missing(self):
        import native
        import native_dispatch as nd

        repo = self.root / "boot-repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("fresh repo\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        tip = _git(repo, "rev-parse", "HEAD")

        # 1) verify_skill_needs_bootstrap + native.bootstrap_verify_skill_if_needed report missing -> deferred_unified_intake
        needs, report = vs.verify_skill_needs_bootstrap({"repo_dir": str(repo), "branch": "main"}, allow_local_ref=True)
        self.assertTrue(needs)
        self.assertEqual(report["status"], "missing")

        boot_allow = native.bootstrap_verify_skill_if_needed({
            "repo_dir": str(repo),
            "branch": "main",
            "test_git_authorization": {"publish": "allow"},
        })
        self.assertEqual(boot_allow["action"], "deferred_unified_intake")

        boot_deny = native.bootstrap_verify_skill_if_needed({
            "repo_dir": str(repo),
            "branch": "main",
            "test_git_authorization": {"publish": "deny"},
        })
        self.assertEqual(boot_deny["action"], "skipped_readonly")

        # 2) Explorebot zero-token probe defaults to queueing `MTW_VERIFY_SKILL_MAINTAIN create`
        disp = object.__new__(nd.NativeDispatcher)
        disp.config = {"repo_dir": str(repo)}
        disp.workspace = tnv.WS
        disp.project = tnv.PROJ
        disp.repository = tnv.REPO
        disp.branch = "main"
        disp.scan_publish = "deny"
        disp.test_publish = "allow"
        disp._ensure_descriptions = lambda items, ignore_errors=True: None

        drafts = disp._collect_probe_drafts(tip, open_issues=[], qa_items=[])
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["kind"], "testcase")
        self.assertIn("初始化验证技能 .mtw/verify", drafts[0]["title"])
        self.assertIn(f"{vs.VERIFY_SKILL_MAINTAIN_MARKER} create", drafts[0]["body"])
        self.assertIn("guide --mode create", drafts[0]["body"])

        # 3) Once `.mtw/verify/` is created and valid on HEAD, bootstrap reports ready
        self._write_valid_skill(repo, sha=tip, with_helper=True)
        _git(repo, "add", ".mtw")
        _git(repo, "commit", "-m", "bootstrap verify skill")
        needs_after, report_after = vs.verify_skill_needs_bootstrap({"repo_dir": str(repo), "branch": "main"}, allow_local_ref=True)
        self.assertFalse(needs_after)
        self.assertEqual(report_after["status"], "valid")
        boot_ready = native.bootstrap_verify_skill_if_needed({
            "repo_dir": str(repo),
            "branch": "main",
            "test_git_authorization": {"publish": "allow"},
        })
        self.assertEqual(boot_ready["action"], "ready")

    def test_verify_gate_enforces_verify_skill_paths_and_runs_strict_validator(self):
        helper = tnv.NativeVerifyTests()
        wt = self.root / "vs-gate-wt"
        wt.mkdir(parents=True)
        self._write_valid_skill(wt, with_helper=True)
        checks_file = self.root / "checks.json"
        checks_file.write_text(json.dumps({"commands": [["pytest", "-q"]]}), encoding="utf-8")

        io_vs = tnv.FakeVerifyIO(wt)
        helper._seed_issue(
            io_vs,
            stage="mtw:verify:stage-1",
            ticket=f"310.n3.verify.{tnv.VER_ID}",
            labels=["mtw:type:testcase", "mtw:source:issuebot", "mtw:verify:stage-1"],
            creator_id=tnv.DISP_ID,
            description=f"{vs.VERIFY_SKILL_MAINTAIN_MARKER}\n\n维护 .mtw/verify/",
        )
        # Override creator to match issuebot source matrix
        io_vs.issues[tnv.ISSUE_ID]["creator_id"] = "agent-issue"
        io_vs.agents["agent-issue"] = {
            "id": "agent-issue",
            "name": "mtw:Issue-a",
            "instructions": f"MTW_NATIVE_ISSUEBOT 1\n{tnv.scope_marker(tnv.make_scope_cfg(), 'mtw:Issue-a', 'issue')}\n",
        }
        verifier = helper._make_verifier(io_vs)

        # 1) Allowed paths under `.mtw/verify/**` pass
        io_vs.git_state["diff_names"]["staged"] = [".mtw/verify/SKILL.md", ".mtw/verify/manifest.json"]
        self.assertEqual(
            verifier._validate_work_type_paths(
                str(wt), "mtw:type:testcase", tnv.SHA_BASE, issue=io_vs.issues[tnv.ISSUE_ID]
            ),
            [],
        )

        # 2) Business code or regular test files are rejected on verify-skill maintain issue
        for bad_paths in (["backend/app.py"], ["tests/test_x.py"], [".mtw/verify/SKILL.md", ".mtw/tests/manifest.json"]):
            io_vs.git_state["diff_names"]["staged"] = bad_paths
            self.assertEqual(
                verifier._validate_work_type_paths(
                    str(wt), "mtw:type:testcase", tnv.SHA_BASE, issue=io_vs.issues[tnv.ISSUE_ID]
                ),
                ["verify_skill_disallowed_paths"],
            )

        # 3) Normal testcase issue (without marker) still rejects `.mtw/verify/SKILL.md`
        normal_issue = {"description": "常规测试工单", "metadata": {}}
        io_vs.git_state["diff_names"]["staged"] = [".mtw/verify/SKILL.md"]
        self.assertEqual(
            verifier._validate_work_type_paths(str(wt), "mtw:type:testcase", tnv.SHA_BASE, issue=normal_issue),
            ["testcase_disallowed_paths"],
        )

        # 4) Stage-1 run_checks executes verify_skill.py validate --strict instead of checks.json
        io_vs.git_state["diff_names"]["staged"] = [".mtw/verify/SKILL.md", ".mtw/verify/manifest.json"]
        seen_cmds = []

        def fake_run_cmd(cwd, command, log_file, timeout=3600):
            seen_cmds.append(list(command))
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            Path(log_file).write_text("ok\n", encoding="utf-8")
            return 0, 0.1, "ok"

        io_vs.run_cmd = fake_run_cmd
        ev_dir = self.root / "ev"
        res = verifier.run_checks(checks_file=str(checks_file), evidence_dir=str(ev_dir))
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen_cmds), 2)
        self.assertEqual(seen_cmds[0], ["git", "diff", "--cached", "--check"])
        self.assertIn("verify_skill.py", " ".join(seen_cmds[1]))
        self.assertIn("validate", seen_cmds[1])
        self.assertIn("--strict", seen_cmds[1])

        # 5) Stage-2 run_checks validates the merged `.mtw/verify/` commit strictly
        io_s2 = tnv.FakeVerifyIO(wt)
        helper._seed_issue(
            io_s2,
            stage="mtw:verify:stage-2",
            ticket=f"810.n8.verify.{tnv.VER_ID}",
            labels=["mtw:type:testcase", "mtw:source:issuebot", "mtw:verify:stage-2"],
            creator_id="agent-issue",
            description=f"{vs.VERIFY_SKILL_MAINTAIN_MARKER}\n\n维护 .mtw/verify/",
        )
        io_s2.agents["agent-issue"] = io_vs.agents["agent-issue"]
        io_s2.gh_state["pr_view"]["910"] = {
            "number": 910,
            "state": "MERGED",
            "headRefOid": tnv.SHA_COMMIT,
            "mergeCommit": {"oid": tnv.SHA_MERGED},
            "baseRefName": tnv.BRANCH,
            "isCrossRepository": False,
        }
        io_s2.git_state["fetch_head"] = tnv.SHA_MERGED
        io_s2.git_state["branch"] = ""
        io_s2.git_state["head"] = tnv.SHA_MERGED
        io_s2.git_state["head_tree"] = tnv.SHA_MERGED_TREE
        io_s2.git_state["tree"] = tnv.SHA_MERGED_TREE
        s2_cmds = []

        def fake_s2_cmd(cwd, command, log_file, timeout=3600):
            s2_cmds.append(list(command))
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            Path(log_file).write_text("ok\n", encoding="utf-8")
            return 0, 0.1, "ok"

        io_s2.run_cmd = fake_s2_cmd
        v2 = helper._make_verifier(io_s2)
        plan = v2.stage2_plan()
        self.assertEqual(plan["outcome"], "ready")
        res2 = v2.run_checks(checks_file=str(checks_file), evidence_dir=str(self.root / "ev2"))
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(len(s2_cmds), 1)
        self.assertIn("verify_skill.py", " ".join(s2_cmds[0]))
        self.assertIn("--strict", s2_cmds[0])

    def test_high_signal_drift_beyond_30_files_junction_rejection_and_exact_helper_doc_check(self):
        from unittest.mock import patch

        repo = self.root / "many-files-repo"
        repo.mkdir()
        _git(repo, "init")
        _git(repo, "config", "user.name", "Test User")
        _git(repo, "config", "user.email", "test@example.com")
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "init")
        base_sha = _git(repo, "rev-parse", "HEAD")

        self._write_valid_skill(repo, sha=base_sha, with_helper=True)
        _git(repo, "add", ".mtw")
        _git(repo, "commit", "-m", "add verify skill")

        for i in range(35):
            (repo / f"a_note_{i:02d}.txt").write_text(f"{i}\n", encoding="utf-8")
        (repo / "z_web").mkdir()
        (repo / "z_web" / "package.json").write_text('{"name":"z"}\n', encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "35 low-signal files before z_web/package.json")

        probe = vs.probe_verify_skill_drift(repo, min_commits=100)
        self.assertTrue(probe["needs_maintain"])
        self.assertEqual(probe["priority"], "P1")
        self.assertIn("high_signal_changes", probe["reasons"])
        self.assertIn("z_web/package.json", probe["high_signal_paths"])

        # Substring `my_doctor.py` does not satisfy documenting `scripts/doctor.py`
        repo_doc = self.root / "doc-check"
        repo_doc.mkdir()
        self._write_valid_skill(repo_doc, text=VALID_SKILL_ZH + "\nNote: my_doctor.py is unrelated.\n", with_helper=True)
        self.assertFalse(vs.inspect_repo(repo_doc, strict=True)["valid"])

        # Simulated junction inside `.mtw/verify/scripts/` is rejected
        target_helper = repo_doc / ".mtw" / "verify" / "scripts" / "doctor.py"
        orig_link_fn = vs._is_link_or_junction
        with patch.object(vs, "_is_link_or_junction", side_effect=lambda p: p == target_helper or orig_link_fn(p)):
            j_rep = vs.inspect_repo(repo_doc, strict=False)
        self.assertFalse(j_rep["valid"])
        self.assertTrue(any(e.startswith("symlink_not_allowed:") for e in j_rep["errors"]))


if __name__ == "__main__":
    unittest.main()
