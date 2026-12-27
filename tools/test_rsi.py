"""Unit tests for tools/rsi.py isolation, MTW-only scope, canary promotion, and rollback ledger."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import rsi

SKILL = TOOLS_DIR.parent / rsi.MTW_REL
sys.path[:0] = [str(SKILL / "scripts"), str(SKILL / "tests")]
import repo_fixture


class RsiToolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.fake_checkout = self.base / "working-checkout"
        self.fake_checkout.mkdir()
        self.rsi_root = self.base / "mtw-rsi"
        self.paths = rsi.layout(self.rsi_root)

    def args(self, command, *extra):
        return rsi.build_parser().parse_args([
            command, "--root", str(self.rsi_root), "--source-repo", str(self.fake_checkout), *extra,
        ])

    def install_node(self, name, release):
        skill = self.paths["state"] / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True, exist_ok=True)
        skill.write_text(f"python releases/{release}/scripts/worker.py", encoding="utf-8")

    def test_dispatch_reads_checked_in_split_catalog_before_same_branch_scope_migration(self):
        from native_contract import scope_digest
        from native_dispatch import NativeDispatcher

        def read_file(_sha, path):
            return json.loads((TOOLS_DIR.parent / path).read_text(encoding="utf-8"))

        index = read_file(None, ".mtw/features/index.json")
        self.assertIn(index["branch"], ("main", "rsi"))
        cfg = dict(workspace="w", project="p", repository=rsi.DEFAULT_REPO_URL.removeprefix("https://").removesuffix(".git"),
                   branch=index["branch"], tech_lead="owner", control_issue="ctrl", dispatcher_agent="dispatch",
                   ci_checks=["contracts"], scan_publish="split")
        cfg["native_scope"] = scope_digest(cfg)
        runner = NativeDispatcher(cfg, mode="qa", dry_run=True)
        with patch.object(runner, "_gh_read_file_at_sha", side_effect=read_file):
            groups = runner._load_remote_features(index["head"])
        self.assertEqual(len(groups), len(index["parts"]))
        self.assertTrue(groups and all(features for _, _, features in groups))

    def test_rejects_rsi_root_inside_working_checkout(self):
        inside = self.fake_checkout / "nested-rsi"
        buf_err = io.StringIO()
        with contextlib.redirect_stderr(buf_err):
            rc = rsi.main([
                "bootstrap",
                "--source-repo", str(self.fake_checkout),
                "--root", str(inside),
            ])
        self.assertEqual(rc, 1)
        self.assertIn("outside your working checkout", buf_err.getvalue())

    def test_checks_and_wizard_args_target_only_mtw_never_orca(self):
        spec = rsi.build_mtw_checks_spec()
        self.assertEqual(spec["executor"], "host")
        flat = json.dumps(spec)
        self.assertIn("multica-team-workflow/tests/contracts.py", flat)
        self.assertIn("tools/doc_lint.py", flat)
        self.assertIn("verify_skill.py", flat)
        self.assertNotIn("orca-team-workflow", flat)

        paths = rsi.layout(self.rsi_root)
        argv = rsi.build_wizard_bootstrap_args(
            paths,
            workspace_id="ws-1",
            project_id="proj-1",
            branch="rsi",
            profile="yunxing",
            ci_mode="configured",
            ci_checks=["contracts"],
            merge_policy="auto",
            work_window="09:00-17:00",
            roles="qa=codex dev=codex review=codex verify=codex",
            dispatch_engine="codex",
            model_tier="balanced",
            reuse=False,
            apply=False,
        )
        joined = " ".join(argv)
        self.assertIn("--qa-surface cli", joined)
        for key in rsi.GIT_CHOICES:
            flag = "--" + key.replace("_", "-")
            self.assertEqual(argv[argv.index(flag) + 1], "deny")
        self.assertIn("--audit-module .agents/skills/multica-team-workflow/scripts", joined)
        self.assertNotIn("orca-team-workflow", joined)
        self.assertIn("--non-interactive", joined)
        self.assertNotIn("--apply", joined)

    def test_bootstrap_checks_actual_clone_target_before_creating_resources(self):
        url = "https://github.com/example/other.git"
        args = self.args("bootstrap", "--apply", "--repo-url", url, "--create-workspace-slug", "new")
        for rc, output in ((0, ""), (1, ""), (0, "a" * 40 + "\trefs/heads/other")):
            with self.subTest(rc=rc, output=output), contextlib.redirect_stderr(io.StringIO()):
                calls = []

                def runner(cmd, **kwargs):
                    self.assertEqual(cmd[:2], ["git", "ls-remote"])
                    self.assertEqual(cmd[-2:], [url, "refs/heads/rsi"])
                    calls.append(cmd)
                    return subprocess.CompletedProcess(cmd, rc, output, "")

                if output or rc:
                    with self.assertRaises((RuntimeError, ValueError)):
                        rsi.cmd_bootstrap(args, runner=runner)
                else:
                    self.assertEqual(rsi.cmd_bootstrap(args, runner=runner), 2)
                self.assertEqual(len(calls), 1)
                self.assertFalse(self.rsi_root.exists())

    def test_reuse_keeps_authorizations_and_replaces_checks_only_after_wizard_success(self):
        paths = self.paths
        (paths["repo"] / ".git").mkdir(parents=True)
        paths["state"].mkdir()
        (paths["state"] / "native.json").write_text("{}", encoding="utf-8")
        paths["checks"].write_bytes(b'{"custom":true}')
        self.install_node("qa", "a" * 24)
        args = self.args("bootstrap", "--apply", "--workspace", "ws", "--overwrite-checks",
                         "--verify-push", "deny", "--verify-optimization-commit", "allow")

        def runner(cmd, **kw):
            if cmd[0] == "git":
                output = {"remote": rsi.DEFAULT_REPO_URL, "ls-remote": "1" * 40 + "\trefs/heads/rsi",
                          "rev-parse": "1" * 40}.get(cmd[1], "")
            elif cmd[0] == "multica":
                self.assertIn("list", cmd)
                output = ('[{"id":"ws"}]' if "workspace" in cmd
                          else json.dumps([dict(id="project", title=rsi.DEFAULT_PROJECT_TITLE)]))
            else:
                self.assertIn("--reuse", cmd)
                self.assertNotIn("--merge-policy", cmd)
                for key in rsi.GIT_CHOICES:
                    flag = "--" + key.replace("_", "-")
                    if getattr(args, key) is not None:
                        self.assertEqual(cmd[cmd.index(flag) + 1], getattr(args, key))
                    else:
                        self.assertNotIn(flag, cmd)
                self.assertEqual(paths["checks"].read_bytes(), b'{"custom":true}')
                return subprocess.CompletedProcess(cmd, wizard_rc)
            return subprocess.CompletedProcess(cmd, 0, output, "")

        with patch.object(rsi, "compute_mtw_release_hash", return_value="a" * 24), contextlib.redirect_stdout(io.StringIO()):
            wizard_rc = 1
            self.assertEqual(rsi.cmd_bootstrap(args, runner=runner), 1)
            self.assertEqual(paths["checks"].read_bytes(), b'{"custom":true}')
            self.assertFalse(paths["ledger"].exists())
            wizard_rc = 0
            self.assertEqual(rsi.cmd_bootstrap(args, runner=runner), 0)
            self.assertEqual(json.loads(paths["checks"].read_text(encoding="utf-8")), rsi.build_mtw_checks_spec())

    def test_failed_atomic_write_preserves_previous_file(self):
        self.paths["state"].mkdir(parents=True)
        checks = self.paths["checks"]
        checks.write_bytes(b"original")
        with patch.object(rsi.os, "replace", side_effect=OSError("unavailable")), self.assertRaises(OSError):
            rsi._atomic_json(checks, rsi.build_mtw_checks_spec())
        self.assertEqual(checks.read_bytes(), b"original")
        self.assertEqual(list(checks.parent.iterdir()), [checks])

    def test_contracts_receipt_requires_successful_full_suite(self):
        # Run the real CLI and workers on a tiny suite, without recursively running all contracts.
        tests = self.base / "tests"
        tests.mkdir()
        for name in ("contracts.py", "env_isolation.py"):
            (tests / name).write_bytes((SKILL / "tests" / name).read_bytes())
        (tests / "repo_fixture.py").write_text(
            "def create_seed(root, source): return root\ndef use_seed(template): pass\n", encoding="utf-8")
        (tests / "runtime_bundle.py").write_text(
            "def runtime_scripts(home, *, apply):\n"
            "    assert apply\n"
            "    return home / ('a' * 24) / 'scripts'\n"
            "def mark_verified(version): pass\n", encoding="utf-8")
        probe = tests / "test_probe.py"
        for jobs in ("1", "2"):
            for success in (True, False):
                with self.subTest(jobs=jobs, success=success):
                    probe.write_text("import unittest\nclass Probe(unittest.TestCase):\n"
                                     f"    def test_probe(self): self.assertTrue({success})\n", encoding="utf-8")
                    receipt = self.base / f"receipt-{jobs}-{success}"
                    proc = rsi._run([sys.executable, "-I", "-B", str(tests / "contracts.py"), "all",
                                     "-j", jobs, "--runtime-receipt", str(receipt)], check=False)
                    self.assertEqual(proc.returncode, 0 if success else 1, proc.stderr)
                    if success:
                        self.assertEqual(receipt.read_bytes(), b"a" * 24)
                    else:
                        self.assertIn("test_probe", proc.stderr)
                        self.assertFalse(receipt.exists())

    def canary_candidate(self, *, legacy=False):
        kit = self.fake_checkout / rsi.MTW_REL
        (kit / "tests").mkdir(parents=True)
        (kit / "scripts").mkdir()
        (self.fake_checkout / "tools").mkdir()
        verify = self.fake_checkout / ".mtw/verify/SKILL.md"
        verify.parent.mkdir(parents=True)
        verify.touch()
        (kit / "tests/contracts.py").write_bytes(b"" if legacy else (SKILL / "tests/contracts.py").read_bytes())
        (kit / "scripts/runtime_bundle.py").write_bytes((SKILL / "scripts/runtime_bundle.py").read_bytes())
        return rsi.compute_mtw_release_hash(self.fake_checkout)

    def test_canary_reuses_only_current_receipt_before_wizard(self):
        release = self.canary_candidate()
        receipts = set()
        for body, fallback in ((release, False), (release, True), (None, False), ("b" * 24, False), ("invalid", False)):
            with self.subTest(body=body, fallback=fallback):
                calls = []

                def runner(cmd, **kwargs):
                    calls.append(cmd)
                    if len(calls) == 1:
                        self.assertEqual(cmd[1:3], ["-I", "-B"])
                        path = Path(cmd[cmd.index("--runtime-receipt") + 1])
                        self.assertFalse(path.exists())
                        self.assertNotIn(path, receipts)
                        receipts.add(path)
                        if body is not None:
                            path.write_text(body, encoding="ascii")
                    self.assertNotIn("-c", cmd)
                    self.assertNotIn("--apply", cmd)
                    return subprocess.CompletedProcess(cmd, int(fallback and "--refresh-nodes" in cmd), release, "")

                report = rsi.run_canary_checks(self.fake_checkout, self.paths["state"], runner=runner)
                runtime = report["results"][4]
                self.assertEqual(runtime["check"], "runtime_bundle_isolated_import")
                self.assertEqual(runtime["ok"], body == release)
                self.assertEqual(report["ok"], body == release)
                if body == release:
                    self.assertEqual(runtime["release"], release)
                    self.assertEqual(len(calls), 6 if fallback else 5)
                    self.assertEqual(report["refresh_strategy"], "full-reuse" if fallback else "refresh-nodes")
                else:
                    self.assertFalse(any("--reuse" in cmd for cmd in calls))
                    self.assertIsNone(report["refresh_strategy"])

    def test_scheduled_preview_requires_a_verified_receipt_for_the_expected_release(self):
        release = self.canary_candidate()
        preview = Mock()

        def runner(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["GIT_ALLOW_PROTOCOL"], "file")
            self.assertNotIn("-c", cmd)
            self.assertNotIn("--reuse", cmd)
            if "--runtime-receipt" in cmd:
                Path(cmd[-1]).write_text(release, encoding="ascii")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def check(expected):
            return rsi.run_canary_checks(self.fake_checkout, self.paths["state"], runner=runner,
                                         refresh=preview, expected_release=expected)

        with patch.object(rsi, "compute_mtw_release_hash", side_effect=subprocess.CalledProcessError(1, "python")):
            self.assertFalse(check(release)["ok"])
        with self.assertRaisesRegex(ValueError, "隔离构建"):
            check("b" * 24)
        preview.assert_not_called()
        self.assertTrue(check(release)["ok"])
        preview.assert_called_once_with(self.fake_checkout, apply=False, expected_release=release)

    def test_canary_blocks_failed_suite_and_candidate_drift_even_with_receipt(self):
        release = self.canary_candidate()
        for suite_rc in (1, 0):
            with self.subTest(suite_rc=suite_rc):
                def runner(cmd, **kwargs):
                    self.assertNotIn("--reuse", cmd)
                    self.assertNotIn("-c", cmd)
                    if "--runtime-receipt" in cmd:
                        Path(cmd[-1]).write_text(release, encoding="ascii")
                        return subprocess.CompletedProcess(cmd, suite_rc, "", "")
                    self.assertEqual(suite_rc, 0)
                    if "--strict" in cmd:
                        (self.fake_checkout / rsi.MTW_REL / "scripts/changed.py").touch()
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                report = rsi.run_canary_checks(self.fake_checkout, self.paths["state"], runner=runner)
                self.assertFalse(report["ok"])
                self.assertEqual(report["results"][-1]["check"],
                                 "mtw_contracts_all" if suite_rc else "runtime_bundle_isolated_import")

    def test_canary_legacy_isolated_check_and_failure_stop(self):
        release = self.canary_candidate(legacy=True)
        for failed in (None, "contracts", "runtime"):
            with self.subTest(failed=failed):
                calls = []

                def runner(cmd, **kwargs):
                    calls.append(cmd)
                    self.assertNotIn("--runtime-receipt", cmd)
                    if "-c" in cmd:
                        self.assertEqual(cmd[1:4], ["-I", "-B", "-c"])
                        self.assertIn("apply=True", cmd[4])
                    rc = int((failed == "contracts" and len(calls) == 1) or (failed == "runtime" and "-c" in cmd))
                    return subprocess.CompletedProcess(cmd, rc, release, "")

                report = rsi.run_canary_checks(self.fake_checkout, self.paths["state"], runner=runner)
                self.assertEqual(report["ok"], failed is None)
                self.assertEqual(len(calls), {None: 6, "contracts": 1, "runtime": 5}[failed])
                self.assertEqual(any("--reuse" in cmd for cmd in calls), failed is None)

    def test_preview_apply_rollback_uses_published_pair_and_isolated_candidate(self):
        paths = self.paths
        paths["root"].mkdir()
        repo_fixture.clone_fixture(paths["repo"])

        def git(repo, *args):
            return rsi._run(["git", *args], cwd=repo).stdout.strip()

        repo = paths["repo"]
        branch = git(repo, "branch", "--show-current")
        updated = git(repo, "rev-parse", "HEAD")
        original = git(repo, "rev-parse", "HEAD^")
        git(repo, "checkout", "--detach", original)
        releases = {original: "a" * 24, updated: "b" * 24}
        self.install_node("dispatch", releases[original])
        (paths["state"] / "native.json").write_text("{}", encoding="utf-8")
        rsi._record_ledger_promotion(paths["ledger"], previous_release=None, previous_sha=None,
                                     current_release=releases[original], current_sha=original, branch=branch, note="bootstrap")
        before = paths["ledger"].read_bytes()

        def release(directory):
            return releases[git(directory, "rev-parse", "HEAD")]

        def canary(directory, state, *, live_repo, runner, refresh, expected_release):
            self.assertIsNone(refresh)
            self.assertEqual(expected_release, releases[updated])
            self.assertNotEqual(directory, repo)
            self.assertEqual(live_repo, repo)
            self.assertEqual(state, paths["state"])
            self.assertEqual(git(directory, "rev-parse", "HEAD"), updated)
            return {"ok": allow, "refresh_strategy": "refresh-nodes", "results": []}

        def runner(cmd, **kw):
            if cmd[0] == "git":
                return rsi._run(cmd, **kw)
            self.assertIn("--apply", cmd)
            self.install_node("dispatch", release(repo))
            return subprocess.CompletedProcess(cmd, 0)

        with (patch.object(rsi, "compute_mtw_release_hash", side_effect=release),
              patch.object(rsi, "run_canary_checks", side_effect=canary),
              contextlib.redirect_stdout(io.StringIO())):
            promote = self.args("promote", "--branch", branch)
            for allow in (False, True):
                self.assertEqual(rsi.cmd_promote(promote, runner=runner), 0 if allow else 1)
                self.assertEqual(git(repo, "rev-parse", "HEAD"), original)
                self.assertEqual(paths["ledger"].read_bytes(), before)
                self.assertEqual(git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)
            # Even an independently advanced checkout must not change the rollback pair.
            git(repo, "checkout", branch)
            promote.apply = True
            self.assertEqual(rsi.cmd_promote(promote, runner=runner), 0)
            ledger = json.loads(paths["ledger"].read_text(encoding="utf-8"))
            self.assertEqual(ledger["last_known_good"], {"sha": original, "release": releases[original]})
            self.assertEqual(rsi.cmd_rollback(self.args("rollback", "--apply", "--branch", branch), runner=runner), 0)
            self.assertEqual(release(repo), releases[original])
            self.assertEqual(rsi.detect_active_release(paths["state"]), releases[original])

    def _register_rsi(self, branch="rsi"):
        self.install_node("qa", "a" * 24)
        config = {"qa_surface": "cli", "installation_mode": "admin", "repo_dir": str(self.paths["repo"]),
                  "branch": branch, "repository": "github.com/raptoravis/team-workflow"}
        (self.paths["state"] / "native.json").write_text(json.dumps(config), encoding="utf-8")

    def test_schedule_preview_and_target_guards(self):
        (self.paths["repo"] / ".git").mkdir(parents=True)
        self._register_rsi()
        import rsi_autopilot as ap

        def runner(cmd, **kw):
            self.assertEqual(cmd[1:], ["remote", "get-url", "origin"])
            return subprocess.CompletedProcess(cmd, 0, origin, "")

        origin = rsi.DEFAULT_REPO_URL
        with patch.object(ap.api, "check_scope"), contextlib.redirect_stdout(io.StringIO()) as result:
            self.assertEqual(rsi.cmd_schedule(self.args("schedule", "enable"), runner=runner), 0)
            self.assertTrue(json.loads(result.getvalue())["preview"])
            self.assertFalse((self.paths["state"] / ap.FILE).exists())
        with self.assertRaises(ValueError):
            ap.check_installation(self.paths, "main")
        origin = "https://github.com/other/repo.git"
        with self.assertRaisesRegex(ValueError, "origin"):
            rsi.cmd_schedule(self.args("schedule", "enable", "--apply"), runner=runner)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.args("promote", "--scheduled", "--apply")

    def test_scheduled_promote_retries_without_forcing_and_respects_rollback(self):
        repo = self.paths["repo"]
        repo_fixture.clone_fixture(repo)

        def git(*args):
            return rsi._run(["git", *args], cwd=repo).stdout.strip()

        branch = git("branch", "--show-current")
        tip, old = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^")
        git("branch", "-m", "fixture-tip")
        git("checkout", "-b", branch, old)
        self._register_rsi(branch)
        self.enterContext(patch.object(rsi, "DEFAULT_BRANCH", branch))
        releases = {old: "a" * 24, tip: "b" * 24}
        wizard_calls = []

        def release(directory):
            return releases[rsi._run(["git", "rev-parse", "HEAD"], cwd=directory).stdout.strip()]

        def runner(cmd, **kw):
            self.assertEqual(kw["env"]["MTW_PASSWORD_POPUP"], "0")
            self.assertEqual(kw["env"]["GIT_TERMINAL_PROMPT"], "0")
            if cmd[:2] == ["git", "remote"]:
                return subprocess.CompletedProcess(cmd, 0, rsi.DEFAULT_REPO_URL, "")
            if cmd[0] == "git":
                return rsi._run(cmd, **kw)
            self.assertFalse(cmd[1].endswith("wizard.py"))
            return subprocess.CompletedProcess(cmd, 0, releases[tip], "")

        def refresh(candidate, *, apply, expected_release):
            self.assertEqual(expected_release, releases[tip])
            self.assertEqual(release(candidate), releases[tip])
            wizard_calls.append(apply)
            if outcome == "control_blocked":
                raise ValueError("CONTROL changed, merging or under maintenance")
            if outcome == "busy":
                raise ValueError("节点仍有未完成的派单或交接 private-task")
            if apply:
                if outcome == "failed":
                    raise ValueError("private-task")
                self.install_node("qa", releases[tip])

        pauses = []

        @contextlib.contextmanager
        def pause(summary):
            pauses.append(("stop", outcome))
            try:
                yield
            finally:
                pauses.append(("resume", outcome))

        with patch.object(rsi, "compute_mtw_release_hash", side_effect=release):
            for outcome in ("control_blocked", "busy", "failed", "promoted", "up_to_date", "paused_detached"):
                if outcome == "paused_detached":
                    git("checkout", "--detach", old)
                with self.subTest(outcome=outcome):
                    result = rsi.run_scheduled(self.paths, "run", refresh, pause, runner=runner)
                    log = (self.paths["state"] / rsi.AUTO_RESULT).read_text(encoding="utf-8")
                    self.assertNotIn("private-task", log)
                    self.assertEqual(result["status"], outcome)
                    self.assertEqual(result, json.loads(log))
                    self.assertEqual(result["exit_code"], int(outcome in ("control_blocked", "failed")))
                    if outcome not in ("promoted", "up_to_date", "paused_detached"):
                        self.assertFalse(self.paths["ledger"].exists())
                    self.assertEqual(git("rev-parse", "HEAD"), tip if outcome in ("promoted", "up_to_date") else old)
        self.assertEqual(wizard_calls, [False, False, False, True, False, True])
        self.assertEqual(pauses, [(phase, outcome) for outcome in ("control_blocked", "busy", "failed", "promoted")
                                  for phase in ("stop", "resume")])
        ledger = json.loads(self.paths["ledger"].read_text(encoding="utf-8"))
        self.assertEqual(ledger["last_known_good"]["sha"], old)
        self.assertEqual(len(ledger["history"]), 1)

    def test_rsi_write_lock_covers_manual_rollback_and_scheduled_promotion(self):
        from installation_lock import installation_lock
        with (installation_lock(self.rsi_root), patch.object(rsi, "cmd_promote") as promote,
              patch.object(rsi, "cmd_rollback") as rollback, contextlib.redirect_stderr(io.StringIO())):
            for cmd in (["promote"], ["rollback"], ["schedule", "disable"]):
                self.assertEqual(rsi.main([*cmd, "--root", str(self.rsi_root), "--apply"]), 1)
            promote.assert_not_called()
            rollback.assert_not_called()

    def test_tip_changed_during_drain_runs_new_canary_inside_same_pause(self):
        (self.paths["repo"] / ".git").mkdir(parents=True)
        self._register_rsi()
        events = []

        def runner(cmd, **kw):
            value = rsi.DEFAULT_REPO_URL if cmd[1] == "remote" else "rsi"
            return subprocess.CompletedProcess(cmd, 0, value, "")

        @contextlib.contextmanager
        def pause(summary):
            events.append("pause")
            try:
                yield
            finally:
                events.append("resume")

        def check(args, paths, summary, *, runner, refresh):
            events.append("canary")
            refresh(paths["repo"], apply=False, expected_release="b" * 24)
            if not summary.get("rechecked_tip"):
                raise rsi.TargetMoved("moved")
            if fail_twice:
                raise rsi.TargetMoved("moved again")
            refresh(paths["repo"], apply=True, expected_release="b" * 24)
            summary["status"] = "promoted"
            return 0

        def publish(candidate, *, apply, expected_release):
            self.assertEqual(expected_release, "b" * 24)
            events.append("apply" if apply else "preview")

        with patch.object(rsi, "_promote", side_effect=check):
            for fail_twice in (False, True):
                events.clear()
                result = rsi.run_scheduled(self.paths, "run", publish, pause, runner=runner)
                self.assertEqual(result["exit_code"], int(fail_twice))
                self.assertEqual(events, ["canary", "pause", "preview", "canary", "preview",
                                          *([] if fail_twice else ["apply"]), "resume"])

    def test_promote_keeps_seed_and_ledger_until_all_nodes_are_synced(self):
        self._exercise_promote_retry("partial")

    def test_promote_rejects_conflicting_seed_changes_before_wizard(self):
        self._exercise_promote_retry("dirty")

    def test_promote_rejects_clean_divergent_seed_before_wizard_then_retries(self):
        self._exercise_promote_retry("divergent")

    def test_promote_repairs_ledger_after_transient_fast_forward_failure(self):
        self._exercise_promote_retry("merge")

    def _exercise_promote_retry(self, failure):
        paths = self.paths
        paths["root"].mkdir()
        repo = paths["repo"]
        repo_fixture.clone_fixture(repo)

        def git(*args):
            return rsi._run(["git", *args], cwd=repo).stdout.strip()

        branch = git("branch", "--show-current")
        updated = git("rev-parse", "HEAD")
        original = git("rev-parse", "HEAD^")
        git("branch", "-m", "fixture-tip")
        git("checkout", "-b", branch, original)
        old, new = "a" * 24, "b" * 24
        self.install_node("dispatch", old)
        self.install_node("qa", old)
        (paths["state"] / "native.json").write_text("{}", encoding="utf-8")
        rsi._record_ledger_promotion(paths["ledger"], previous_release=None, previous_sha=None,
                                     current_release=old, current_sha=original, branch=branch, note="bootstrap")
        before = paths["ledger"].read_bytes()
        promote = rsi.cmd_promote
        applied = []
        ancestor_failures = []
        seed_head = original
        if failure == "dirty":
            readme = repo / "README.md"
            clean = readme.read_bytes()
            readme.write_bytes(b"local edit")
        if failure == "divergent":
            (repo / "README.md").write_text("# Local publication note\n", encoding="utf-8")
            git("-c", "user.name=Workflow Fixture", "-c", "user.email=fixture@localhost",
                "commit", "-am", "Local publication note")
            seed_head = git("rev-parse", "HEAD")
            self.assertEqual(git("status", "--porcelain"), "")
            self.assertEqual(git("merge-base", seed_head, updated), original)
            self.assertNotIn(original, (seed_head, updated))
        worktrees = git("worktree", "list", "--porcelain")

        def runner(cmd, **kw):
            if cmd[0] == "git":
                if failure == "merge" and cmd[:3] == ["git", "merge", "--ff-only"]:
                    raise subprocess.CalledProcessError(1, cmd)
                try:
                    return rsi._run(cmd, **kw)
                except subprocess.CalledProcessError as exc:
                    if cmd == ["git", "merge-base", "--is-ancestor", f"refs/heads/{branch}", updated]:
                        ancestor_failures.append(exc.returncode)
                    raise
            self.assertIn("--apply", cmd)
            self.assertEqual(cmd[cmd.index("--repo-dir") + 1], str(repo))
            candidate = canary.call_args.args[0]
            self.assertEqual(Path(cmd[1]), candidate / rsi.MTW_REL / "scripts" / "wizard.py")
            applied.append(candidate)
            self.install_node("qa", release(candidate))
            if failure != "partial":
                self.install_node("dispatch", new)
            return subprocess.CompletedProcess(cmd, wizard_rc)

        def release(directory):
            head = rsi._run(["git", "rev-parse", "HEAD"], cwd=directory).stdout.strip()
            return {original: old, updated: new}[head]

        checks = dict(ok=True, refresh_strategy="refresh-nodes", results=[])
        with (patch.object(rsi, "compute_mtw_release_hash", side_effect=release),
              patch.object(rsi, "run_canary_checks", return_value=checks) as canary,
              patch.object(rsi, "cmd_promote", side_effect=lambda args: promote(args, runner=runner)),
              contextlib.redirect_stdout(io.StringIO())):
            argv = ["promote", "--root", str(self.rsi_root), "--branch", branch, "--apply"]
            for wizard_rc in ((0, 7) if failure == "partial" else (0,)):
                with self.subTest(wizard_rc=wizard_rc), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(rsi.main(argv), wizard_rc or 1)
                    if failure == "partial" and not wizard_rc:
                        self.assertIn("节点版本未统一", err.getvalue())
                    self.assertEqual(git("rev-parse", "HEAD"), seed_head)
                    self.assertEqual(paths["ledger"].read_bytes(), before)
                    self.assertEqual(git("worktree", "list", "--porcelain"), worktrees)
            if failure == "dirty":
                self.assertEqual(readme.read_bytes(), b"local edit")
                self.assertEqual(rsi.detect_active_release(paths["state"]), old)
                self.assertFalse(applied)
                readme.write_bytes(clean)
            if failure == "divergent":
                self.assertEqual(ancestor_failures, [1])
                self.assertFalse(applied)
                self.assertFalse(canary.call_args.args[0].exists())
                self.assertEqual(rsi.node_releases(paths["state"]), {"dispatch": [old], "qa": [old]})
                self.assertEqual(git("status", "--porcelain"), "")
                git("branch", "saved-local-publication", seed_head)
                git("reset", "--keep", original)
                self.assertEqual(git("rev-parse", f"refs/heads/{branch}"), original)
            if failure == "merge":
                self.assertEqual(rsi.detect_active_release(paths["state"]), new)
                self.assertEqual(rsi.main(argv[:-1]), 0)
                self.assertEqual(paths["ledger"].read_bytes(), before)
            expected_calls = 3 if failure == "partial" else 1
            was_divergent = failure == "divergent"
            wizard_rc, failure = 0, None
            self.assertEqual(rsi.main(argv), 0)
            self.assertEqual(git("rev-parse", "HEAD"), updated)
            if was_divergent:
                self.assertEqual(len(applied), 1)
                self.assertFalse(applied[0].exists())
                self.assertEqual(rsi.node_releases(paths["state"]), {"dispatch": [new], "qa": [new]})
                self.assertEqual(git("rev-parse", "saved-local-publication"), seed_head)
                self.assertEqual(git("rev-parse", f"refs/heads/{branch}"), updated)
            published = paths["ledger"].read_bytes()
            ledger = json.loads(published)
            self.assertEqual(ledger["current"]["sha"], updated)
            self.assertEqual(ledger["current"]["release"], new)
            self.assertEqual(ledger["last_known_good"], {"sha": original, "release": old})
            self.assertEqual(len(ledger["history"]), 2)
            self.assertEqual(rsi.main(argv), 0)
            self.assertEqual(len(applied), expected_calls)
            self.assertEqual(paths["ledger"].read_bytes(), published)
            with contextlib.redirect_stdout(io.StringIO()) as preview:
                self.assertEqual(rsi.cmd_rollback(self.args("rollback", "--branch", branch), runner=runner), 0)
            plan, _ = json.JSONDecoder().raw_decode(preview.getvalue())
            self.assertEqual((plan["current_sha"], plan["current_release"]), (updated, new))
            self.assertEqual((plan["rollback_to_sha"], plan["rollback_to_release"]), (original, old))
            self.assertEqual(paths["ledger"].read_bytes(), published)

    def test_mixed_versions_require_refresh_and_post_apply_verification(self):
        paths = self.paths
        (paths["repo"] / ".git").mkdir(parents=True)
        self.install_node("qa", "a" * 24)
        self.install_node("dev", "f" * 24)
        (paths["state"] / "native.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(rsi.detect_active_release(paths["state"]))
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            out = "1" * 40 if cmd[:2] == ["git", "rev-parse"] else ""
            return subprocess.CompletedProcess(cmd, 0, out, "")

        with (patch.object(rsi, "compute_mtw_release_hash", return_value="f" * 24),
              patch.object(rsi, "run_canary_checks", return_value=dict(ok=True, refresh_strategy="refresh-nodes", results=[])),
              contextlib.redirect_stdout(io.StringIO()) as buf):
            rsi.cmd_status(self.args("status"), runner=runner)
            status = json.loads(buf.getvalue())
            self.assertTrue(status["mixed_releases"])
            self.assertTrue(status["needs_promotion"])
            self.assertEqual(set(status["node_releases"]), {"qa", "dev"})
            with self.assertRaisesRegex(ValueError, "节点版本未统一"):
                rsi.cmd_promote(self.args("promote", "--no-fetch", "--apply"), runner=runner)
            self.assertTrue(any("--refresh-nodes" in c and "--apply" in c for c in calls))
            self.assertFalse(paths["ledger"].exists())

    def test_inventory_checks_active_workers_and_bindings_but_ignores_retired_nodes(self):
        state = self.paths["state"]
        self.install_node("dev", "a" * 24)
        self.install_node("retired", "b" * 24)
        skill = state / "skills/dev/SKILL.md"
        (state / "local-node-test.json").write_text(
            json.dumps({"agents": [{"instructions": str(skill)}]}), encoding="utf-8")
        self.assertEqual(rsi.detect_active_release(state), "a" * 24)
        (state / "watchdog-binding.json").write_text(json.dumps({"release": "b" * 24}), encoding="utf-8")
        self.assertIsNone(rsi.detect_active_release(state))
        skill.write_text("no version", encoding="utf-8")
        self.assertIsNone(rsi.detect_active_release(state))
        with self.assertRaises(ValueError):
            rsi._verify_installed(state, "b" * 24)

    def test_bootstrap_preview_plans_workspace_and_project_without_mutations(self):
        calls = []

        def fake_runner(cmd, *, cwd=None, check=True, capture=True, timeout=300):
            calls.append(cmd)
            if cmd[:3] == ["git", "ls-remote", "--heads"]:
                return subprocess.CompletedProcess(cmd, 0, "a" * 40 + "\trefs/heads/rsi\n", "")
            if "workspace" in cmd and "list" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "[]", "")
            raise AssertionError(f"Unexpected mutation or call during preview: {cmd}")

        args = rsi.build_parser().parse_args([
            "bootstrap",
            "--source-repo", str(self.fake_checkout),
            "--root", str(self.rsi_root),
            "--create-workspace-slug", "mtw-rsi",
            "--create-workspace-name", "MTW RSI",
        ])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = rsi.cmd_bootstrap(args, runner=fake_runner)
        self.assertEqual(rc, 0)
        self.assertFalse(self.rsi_root.exists())
        text = out.getvalue()
        self.assertIn('"workspace_action": "planned_create"', text)
        self.assertIn('"project_action": "planned_create"', text)
        self.assertIn('"orca_excluded": true', text)

    def test_detect_active_release_and_ledger_rollback_tracking(self):
        paths = rsi.layout(self.rsi_root)
        skill_dir = paths["state"] / "skills" / "mtw-dispatch"
        skill_dir.mkdir(parents=True)
        rel_v1 = "11223344556677889900aabb"
        rel_v2 = "ffeeddccbbaa009988776655"
        (skill_dir / "SKILL.md").write_text(
            f'python "{paths["state"] / "releases" / rel_v1 / "scripts" / "native_dispatch.py"}"\n',
            encoding="utf-8",
        )
        self.assertEqual(rsi.detect_active_release(paths["state"]), rel_v1)

        doc1 = rsi._record_ledger_promotion(
            paths["ledger"],
            previous_release=None,
            previous_sha=None,
            current_release=rel_v1,
            current_sha="1" * 40,
            branch="rsi",
            note="bootstrap",
        )
        self.assertIsNone(doc1["last_known_good"])

        doc2 = rsi._record_ledger_promotion(
            paths["ledger"],
            previous_release=rel_v1,
            previous_sha="1" * 40,
            current_release=rel_v2,
            current_sha="2" * 40,
            branch="rsi",
            note="promote",
        )
        self.assertEqual(doc2["current"]["release"], rel_v2)
        self.assertEqual(doc2["last_known_good"], {"release": rel_v1, "sha": "1" * 40})


if __name__ == "__main__":
    unittest.main()
