"""Offline checks for scoped Dev execution and opt-in model allocation."""

import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import check_runtime
import dev_checks as dev
import model_trial as trial
import native_dispatch as nd
import test_native_dispatch as fx
from setup_workflow import WORKFLOW_VERSION, scope_marker


ROOT = Path(__file__).resolve().parents[1]
REPO = "github.com/raptoravis/dokiworlds"
CLI = ["npm.cmd", "--prefix", "packages/doki-cli", "test"]
SPEC = dict(executor="host", commands=check_runtime.BATCH + [CLI], scoped_commands=[])
BACK = ["backend/app/etc.py", "backend/tests/test_etc.py"]
FRONT = ["frontend/src/menu.ts", "frontend/tests/unit/ui/menu.test.tsx"]


class DevChecks(unittest.TestCase):
    def test_front_and_back_select_separate_tests_keep_custom_checks(self):
        for paths, expected, omitted in ((BACK, "pytest", "typecheck"), (FRONT, "typecheck", "pytest")):
            with self.subTest(paths=paths):
                selected = dev.plan(SPEC, REPO, paths, ordinary=True)
                self.assertEqual(selected["mode"], "focused")
                args = [arg for _, cmd in selected["steps"] for arg in cmd]
                self.assertIn(expected, args)
                self.assertNotIn(omitted, args)
                self.assertIn(paths[-1].split("/", 1)[1], args)
                self.assertEqual(selected["steps"][-1][1], CLI)
                self.assertEqual(selected["steps"][0][1], dev.DIFF)

    def test_multiple_areas_require_focused_tests_in_both(self):
        self.assertEqual(dev.plan(SPEC, REPO, BACK + FRONT, ordinary=True)["mode"], "focused")
        self.assertEqual(dev.plan(SPEC, REPO, BACK + FRONT[:1], ordinary=True)["mode"], "full")

    def test_full_plan_for_unsafe_unknown_or_published_changes(self):
        for path in (".github/workflows/deploy-dev.yml", "backend/app/auth/api.py", "backend/app/schema.py",
                     "frontend/package-lock.json", "backend/app/../secret.py", "frontend/src/$cmd",
                     "frontend/src/middleware.ts", "backend/tests/conftest.py", "README.md"):
            with self.subTest(path=path):
                data = dev.plan(SPEC, REPO, FRONT + BACK + [path], ordinary=True)
                self.assertEqual(data["mode"], "full")
                self.assertEqual([cmd for _, cmd in data["steps"]], [dev.DIFF, *SPEC["commands"]])
        self.assertEqual(dev.plan(SPEC, REPO, FRONT, ordinary=False)["mode"], "full")
        self.assertEqual(dev.plan(SPEC, REPO, FRONT, ordinary=True, existing={FRONT[0]})["mode"], "full")
        self.assertEqual(dev.plan(SPEC, "another/project", FRONT, ordinary=True)["mode"], "full")
        extra = dict(SPEC, scoped_commands=[dict(paths=["tools/"], commands=[["custom"]])])
        self.assertIn((".", ["custom"]), dev.plan(extra, REPO, FRONT, ordinary=True)["steps"])

    def test_logs_are_separate_and_stdout_compact_on_failure_or_timeout(self):
        for error in ("timeout", "exit", "changed", "ok"):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                def run(cwd, cmd, path):
                    path.write_text("private output " * 10000, encoding="utf8")
                    if error == "timeout":
                        raise subprocess.TimeoutExpired(["test"], 10)
                    return 1 if error == "exit" else 0
                result = dev.execute(dev.plan(SPEC, REPO, BACK, ordinary=True), {}, tmp,
                                     lambda: error != "changed", run=run)
                self.assertEqual(result["ok"], error == "ok")
                self.assertNotIn("private output", json.dumps(result))
                report = json.loads(Path(result["summary"]).read_text(encoding="utf8"))
                self.assertEqual(report["ok"], result["ok"])
                self.assertNotIn("private output", json.dumps(report))
                if error in ("timeout", "exit"):
                    self.assertEqual(len(report["results"]), 1)
                    self.assertTrue(Path(result["failed_log"]).exists())
                else:
                    self.assertEqual(result["passed"], result["planned"])

    def test_requires_active_ticket_workspace_and_correct_base(self):
        cfg, io, item = fx.NativeDispatchTests()._finished_dev()
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        item["workspace_id"] = cfg["workspace"]
        item["labels"] = [dict(name="mtw:type:bug")]
        io.runs["feature"][0]["status"] = "running"
        args = SimpleNamespace(workspace=cfg["workspace"], project=cfg["project"], issue="feature",
                               scope=cfg["native_scope"], ticket=ticket, base="a" * 40)
        with tempfile.TemporaryDirectory() as tmp:
            item["identifier"] = "BMTX-79"
            work = Path(tmp).resolve() / "bmtx-79-login"
            meta["mtw_issue_workspace"] = json.dumps(dict(
                scope=args.scope, issue=args.issue, path=str(work), state="ready", branch="mtw/bmtx-79-login",
                common_dir=str(work.parent), base_sha=args.base))
            with patch.object(Path, "cwd", return_value=work), patch.object(
                    dev, "git", side_effect=lambda *a: "mtw/bmtx-79-login" if a[0] == "branch" else str(work.parent)):
                self.assertTrue(dev.authorize(io.cli, args)[0])
                claim = json.loads(meta["mtw_native_claim"])
                claim.update(run_id=None, state="prepared", prior_run_ids=[])
                meta["mtw_native_claim"] = json.dumps(claim)
                self.assertTrue(dev.authorize(io.cli, args)[0])
                run = io.runs["feature"][0]
                run["id"] = "replacement"
                with self.assertRaises(ValueError):
                    dev.authorize(io.cli, args)
                run["id"] = "dev-run"
                meta["mtw_native_claim"] = json.dumps(dict(claim, prior_run_ids=["dev-run"]))
                with self.assertRaises(ValueError):
                    dev.authorize(io.cli, args)
                meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="dev-run", state="assigned"))
                args.base = "c" * 40
                self.assertFalse(dev.authorize(io.cli, args)[0])
                meta["mtw_consumed"] = ticket
                with self.assertRaises(ValueError):
                    dev.authorize(io.cli, args)
                del meta["mtw_consumed"]
                args.base = "a" * 40
                import os
                import multica_api
                with patch.dict(os.environ, {"MULTICA_AGENT_ID": "agent-dev"}):
                    self.assertTrue(dev.authorize(io.cli, args)[0])
                with patch.dict(os.environ, {"MULTICA_AGENT_ID": "other-agent"}), \
                        self.assertRaisesRegex(ValueError, "environment mismatch"):
                    dev.authorize(io.cli, args)
                with patch.object(multica_api, "cli", side_effect=io.cli):
                    self.assertTrue(dev.authorize(multica_api.cli, args)[0])

    def test_rejects_untrusted_revision(self):
        with self.assertRaises(ValueError):
            dev.snapshot("--output=other")

    def _make_dir_link(self, link, target):
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
            self.addCleanup(lambda p=link: p.unlink(missing_ok=True))
            return
        except OSError:
            if sys.platform != "win32":
                raise
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
        self.addCleanup(lambda p=link: os.rmdir(p) if p.exists() else None)

    def test_execute_rejects_in_tree_evidence_dir_variants_without_running_steps(self):
        selected = dev.plan(SPEC, REPO, BACK, ordinary=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "work"
            outside = root / "outside"
            work.mkdir()
            outside.mkdir()
            (work / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            (work / "__pycache__").mkdir()
            (work / ".git").write_text("gitdir: ../repo/.git/worktrees/work\n", encoding="utf-8")
            link_to_work = root / "link_to_work"
            self._make_dir_link(link_to_work, work)
            link_to_outside = work / "link_to_outside"
            self._make_dir_link(link_to_outside, outside)

            calls = []
            def spy_run(cwd, cmd, path):
                calls.append((cwd, cmd, path))
                return 0

            bad_cases = [
                ("worktree_root", work, None),
                ("plain_subdir", work / "in_tree_ev", work / "in_tree_ev"),
                ("relative_subdir", "in_tree_rel", work / "in_tree_rel"),
                ("gitignored_subdir", work / "__pycache__" / "in_tree_ev", work / "__pycache__" / "in_tree_ev"),
                ("dot_git_file_subpath", work / ".git" / "in_tree_ev", None),
                ("symlink_into_worktree", link_to_work / "in_tree_ev", work / "in_tree_ev"),
                ("symlink_inside_worktree", link_to_outside / "ev", outside / "ev"),
            ]
            with contextlib.chdir(work):
                for label, ev_path, must_not_exist in bad_cases:
                    with self.subTest(case=label):
                        with self.assertRaisesRegex(ValueError, "Evidence must be outside the worktree"):
                            dev.execute(selected, {}, ev_path, lambda: True, run=spy_run)
                        self.assertEqual(calls, [])
                        if must_not_exist is not None:
                            self.assertFalse(must_not_exist.exists())

                # Relative path outside worktree succeeds.
                ok_res = dev.execute(selected, {}, "../outside_rel_ev", lambda: True, run=spy_run)
                self.assertTrue(ok_res["ok"])
                self.assertTrue(calls)

            # Main checkout where `.git` is a directory also rejects `.git/...`.
            work_dir_git = root / "work_dir_git"
            (work_dir_git / ".git").mkdir(parents=True)
            calls.clear()
            with contextlib.chdir(work_dir_git):
                with self.assertRaisesRegex(ValueError, "Evidence must be outside the worktree"):
                    dev.execute(selected, {}, work_dir_git / ".git" / "in_tree_ev", lambda: True, run=spy_run)
                self.assertEqual(calls, [])
                self.assertFalse((work_dir_git / ".git" / "in_tree_ev").exists())

    def test_dev_dependency_reuse_does_not_replace_type_or_unit_checks(self):
        selected = dev.plan(SPEC, REPO, FRONT, ordinary=True)
        cache = SimpleNamespace(npm_ready=lambda: True)
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            def run(cwd, command, path):
                calls.append(command)
                return 0
            summary = dev.execute(selected, {}, tmp, lambda: True, run=run, cache=cache)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["reused"], 1)
        self.assertNotIn(check_runtime.BATCH[1], calls)
        self.assertIn(check_runtime.BATCH[3], calls)
        self.assertTrue(any("tests/unit/ui/menu.test.tsx" in cmd for cmd in calls))

    def test_failed_revalidation_cannot_pass_with_successful_commands(self):
        def lost():
            raise ValueError("ticket changed")
        with tempfile.TemporaryDirectory() as tmp:
            result = dev.execute(dev.plan(SPEC, REPO, FRONT, ordinary=True), {}, tmp, lost,
                                 run=lambda *args: 0)
            self.assertFalse(result["ok"])
            self.assertFalse(result["unchanged"])

    def test_scoped_backend_layout_runs_focused_and_skips_unrelated_frontend_build(self):
        scoped_spec = dict(
            executor="host",
            commands=[check_runtime.BATCH[1], check_runtime.BATCH[3], check_runtime.BATCH[4], CLI],
            scoped_commands=[dict(paths=["backend/"], commands=check_runtime.BACKEND_LANE)],
        )
        back_scripts = ["backend/scripts/export_catalog.py", "backend/tests/test_export_catalog.py"]
        selected_back = dev.plan(scoped_spec, REPO, back_scripts, ordinary=True)
        self.assertEqual(selected_back["mode"], "focused")
        back_cmds = [cmd for _, cmd in selected_back["steps"]]
        self.assertIn(check_runtime.BATCH[0], back_cmds)
        self.assertNotIn(check_runtime.BATCH[1], back_cmds)
        self.assertNotIn(check_runtime.BATCH[4], back_cmds)

        selected_front = dev.plan(scoped_spec, REPO, FRONT, ordinary=True)
        self.assertEqual(selected_front["mode"], "focused")
        front_cmds = [cmd for _, cmd in selected_front["steps"]]
        self.assertIn(check_runtime.BATCH[1], front_cmds)
        self.assertIn(check_runtime.BATCH[3], front_cmds)
        self.assertNotIn(check_runtime.BATCH[0], front_cmds)
        self.assertNotIn(check_runtime.BATCH[4], front_cmds)

    def test_full_mode_executes_backend_and_frontend_lanes_in_parallel(self):
        import threading
        barrier = threading.Barrier(2, timeout=5)
        full_spec = dict(
            executor="host",
            commands=[check_runtime.BATCH[1], check_runtime.BATCH[3], check_runtime.BATCH[4], CLI],
            scoped_commands=[dict(paths=["backend/"], commands=check_runtime.BACKEND_LANE)],
        )
        selected = dev.plan(full_spec, REPO, FRONT, ordinary=False)
        self.assertEqual(selected["mode"], "full")

        def run(cwd, cmd, path):
            if cmd in (check_runtime.BATCH[0], check_runtime.BATCH[1]):
                barrier.wait()
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            summary = dev.execute(selected, {}, tmp, lambda: True, run=run)
        self.assertTrue(summary["ok"])
        self.assertTrue(summary["parallel"])
        self.assertEqual(summary["passed"], summary["planned"])

    def test_scoped_frontend_and_backend_lanes_skip_frontend_on_pure_backend_full_plan(self):
        both_scoped = dict(
            executor="host",
            commands=[CLI],
            scoped_commands=[
                dict(paths=["frontend/", "packages/", ".yunxing/", "deploy/"], commands=check_runtime.FRONTEND_LANE),
                dict(paths=["backend/", "deploy/", ".yunxing/", "packages/"], commands=check_runtime.BACKEND_LANE),
            ],
        )
        # Sensitive backend change (conftest.py) falls back to mode="full",
        # but ordinary pure-backend work still omits unrelated frontend build/ci/typecheck.
        be_sensitive = ["backend/tests/conftest.py", "backend/tests/test_a.py"]
        selected = dev.plan(both_scoped, REPO, be_sensitive, ordinary=True)
        self.assertEqual(selected["mode"], "full")
        cmds = [cmd for _, cmd in selected["steps"]]
        self.assertIn(check_runtime.BATCH[0], cmds)
        self.assertIn(check_runtime.BATCH[2], cmds)
        self.assertIn(CLI, cmds)
        self.assertNotIn(check_runtime.BATCH[1], cmds)
        self.assertNotIn(check_runtime.BATCH[3], cmds)
        self.assertNotIn(check_runtime.BATCH[4], cmds)

        # Focused mode still works for ordinary backend or frontend changes.
        focused_be = dev.plan(both_scoped, REPO, BACK, ordinary=True)
        self.assertEqual(focused_be["mode"], "focused")
        focused_fe = dev.plan(both_scoped, REPO, FRONT, ordinary=True)
        self.assertEqual(focused_fe["mode"], "focused")

    def test_dev_rework_narrowing_uses_focused_plan_only_after_recorded_dev_full(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            work = Path(tmp).resolve() / "work"
            home.mkdir()
            work.mkdir()
            both_scoped = dict(
                executor="host",
                commands=[CLI],
                scoped_commands=[
                    dict(paths=["frontend/"], commands=check_runtime.FRONTEND_LANE),
                    dict(paths=["backend/"], commands=check_runtime.BACKEND_LANE),
                ],
            )
            spec_digest = check_runtime.digest(both_scoped)
            prev_tree = "b" * 40
            cache = check_runtime.CheckCache(
                home, work, ["dev-scope", "issue-1", "rel-1"],
                dev.select_commands_for_paths(both_scoped, None), "t1", None, mode="dev",
            )
            self.assertTrue(cache.ready)
            self.assertFalse(cache.has_dev_full(prev_tree, spec_digest))
            cache.record_dev_full(prev_tree, spec_digest)
            self.assertTrue(cache.has_dev_full(prev_tree, spec_digest))
            self.assertFalse(cache.has_dev_full("c" * 40, spec_digest))
            rework_plan = dev.plan(
                both_scoped, REPO, ["backend/tests/test_dynamic_parity.py"],
                ordinary=True, existing={"backend/tests/test_dynamic_parity.py"},
            )
            self.assertEqual(rework_plan["mode"], "focused")
            self.assertNotIn(check_runtime.BATCH[2], [cmd for _, cmd in rework_plan["steps"]])
            unsafe_rework = dev.plan(
                both_scoped, REPO, ["backend/tests/conftest.py"],
                ordinary=True, existing={"backend/tests/conftest.py"},
            )
            self.assertEqual(unsafe_rework["mode"], "full")

    def test_dev_rework_narrowing_skips_untouched_scoped_lanes_for_non_sensitive_full_rework(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            work = Path(tmp).resolve() / "work"
            (home / "releases" / "rel1" / "scripts").mkdir(parents=True)
            (home / "releases" / "rel1" / ".mtw-release").write_text("rel1", encoding="ascii")
            work.mkdir()
            (work / "deploy").mkdir()
            (work / "frontend" / "internal-worlds").mkdir(parents=True)
            (work / "deploy" / "deploy-branch.sh").write_text("#!/bin/sh\n", encoding="utf8")
            (work / "frontend" / "internal-worlds" / "worlds.py").write_text("x = 1\n", encoding="utf8")
            (work / "frontend" / "internal-worlds" / "test_worlds.py").write_text("x = 1\n", encoding="utf8")

            both_scoped = dict(
                executor="host",
                commands=[CLI],
                scoped_commands=[
                    dict(paths=["frontend/", "deploy/"], commands=check_runtime.FRONTEND_LANE),
                    dict(paths=["backend/", "deploy/"], commands=check_runtime.BACKEND_LANE),
                ],
            )
            (home / "checks.json").write_text(json.dumps(both_scoped), encoding="utf8")
            spec = dev.load_checks_spec(home / "checks.json")
            spec_digest = check_runtime.digest(spec)
            prev_tree = "a" * 40
            new_tree = "b" * 40
            scope = dev.scope_digest(dict(workspace="ws", project="p", repository=REPO, branch="dev",
                                          workflow_version=dev.WORKFLOW_VERSION))
            cache = check_runtime.CheckCache(
                home, work, ["dev-" + scope, "issue-1", "rel1"],
                dev.select_commands_for_paths(spec, None), "t1", None, mode="dev",
            )
            cache.record_dev_full(prev_tree, spec_digest)

            # Rework only edits frontend/internal-worlds/{worlds.py,test_worlds.py} (non-sensitive),
            # while the full candidate also touched deploy/deploy-branch.sh.
            full_paths = ["deploy/deploy-branch.sh", "frontend/internal-worlds/worlds.py", "frontend/internal-worlds/test_worlds.py"]
            rework_paths = ["frontend/internal-worlds/worlds.py", "frontend/internal-worlds/test_worlds.py"]
            captured = {}
            def fake_execute(selected, before, evidence, validate, *, run=None, cache=None):
                captured["selected"] = selected
                return dict(ok=True, mode=selected["mode"], planned=len(selected["steps"]),
                            reused=0, passed=len(selected["steps"]), parallel=False,
                            failed_log=None, unchanged=True, summary=str(home / "summary.json"))

            argv = [
                "dev_checks.py", "--workspace", "ws", "--project", "p", "--repository", REPO,
                "--branch", "dev", "--issue", "issue-1", "--ticket", "t1", "--base", "0" * 40,
                "--evidence-dir", str(home / "ev"),
            ]
            import contextlib
            with contextlib.chdir(work), \
                    patch.object(sys, "argv", argv), \
                    patch.object(dev, "installed_home", return_value=home), \
                    patch.object(dev, "__file__", str(home / "releases" / "rel1" / "scripts" / "dev_checks.py")), \
                    patch.object(dev, "authorize", return_value=(True, dict(tree=prev_tree))), \
                    patch.object(dev, "snapshot", return_value=dict(base="0" * 40, head="0" * 40, tree=new_tree, paths=full_paths)), \
                    patch.object(dev, "git", return_value="\0".join(rework_paths) + "\0"), \
                    patch.object(dev, "execute", side_effect=fake_execute), \
                    patch("builtins.print") as printed:
                rc = dev.main()
            self.assertEqual(rc, 0)
            out = json.loads(printed.call_args.args[0])
            self.assertTrue(out["rework_scoped"])
            cmds = [cmd for _, cmd in captured["selected"]["steps"]]
            self.assertIn(check_runtime.BATCH[1], cmds)  # frontend lane kept
            self.assertNotIn(check_runtime.BATCH[2], cmds)  # backend lane skipped
            self.assertFalse(cache.has_dev_full(new_tree, spec_digest))

    def test_dev_checks_blocks_disallowed_paths_deletes_and_special_modes_for_scoped_roles(self):
        import contextlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            work = root / "work"
            (home / "releases" / "rel1" / "scripts").mkdir(parents=True)
            (home / "releases" / "rel1" / ".mtw-release").write_text("rel1", encoding="ascii")
            (home / "checks.json").write_text(
                json.dumps({"executor": "host", "commands": [[sys.executable, "-c", "print('ok')"]]}),
                encoding="utf8",
            )
            work.mkdir()

            def git(*args):
                return subprocess.check_output(
                    ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args],
                    cwd=work,
                ).decode("utf8").strip()

            git("init", "-q", "-b", "main")
            (work / "tests").mkdir()
            (work / "tests" / "test_existing.py").write_text("def test_ok(): pass\n", encoding="utf8")
            (work / ".mtw" / "verify").mkdir(parents=True)
            (work / ".mtw" / "verify" / "SKILL.md").write_text("base\n", encoding="utf8")
            (work / ".mtw" / "features").mkdir(parents=True)
            (work / ".mtw" / "features" / "index.json").write_text('{"format":"mtw-features-v2"}\n', encoding="utf8")
            (work / ".mtw" / "features" / "part-old.json").write_text("{}\n", encoding="utf8")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            blob = git("rev-parse", ":tests/test_existing.py")

            def run_main(*, role, verify_skill_maintain=False):
                executed = []

                def fake_auth(cli_fn, args):
                    args.role = role
                    args.verify_skill_maintain = verify_skill_maintain
                    args.run_id = "run-1"
                    return True, None

                def fake_execute(selected, before, evidence, validate, *, run=None, cache=None):
                    self.assertIsInstance(before.get("entries"), list)
                    self.assertTrue(validate())
                    executed.append(selected)
                    return dict(
                        ok=True, mode=selected["mode"], planned=len(selected["steps"]),
                        reused=0, passed=len(selected["steps"]), parallel=False,
                        failed_log=None, unchanged=True, summary=str(root / "summary.json"),
                    )

                argv = [
                    "dev_checks.py", "--workspace", "ws", "--project", "p", "--repository", REPO,
                    "--branch", "dev", "--issue", "issue-1", "--ticket", "t1", "--base", base,
                    "--evidence-dir", str(root / "ev"),
                ]
                with contextlib.chdir(work), \
                        patch.object(sys, "argv", argv), \
                        patch.object(dev, "installed_home", return_value=home), \
                        patch.object(dev, "__file__", str(home / "releases" / "rel1" / "scripts" / "dev_checks.py")), \
                        patch.object(dev, "authorize", side_effect=fake_auth), \
                        patch.object(dev, "execute", side_effect=fake_execute), \
                        patch("builtins.print"):
                    return dev.main(), executed

            # Regular testcase: disallow production code, deleting tests, 120000 symlink, 160000 gitlink
            git("config", "core.symlinks", "false")
            (work / "src").mkdir()
            (work / "src" / "app.py").write_text("x = 1\n", encoding="utf8")
            git("add", "src/app.py")
            with self.assertRaisesRegex(ValueError, "Disallowed Testbot commit path"):
                run_main(role="testcase")

            git("reset", "--hard", "-q", base)
            git("rm", "-q", "tests/test_existing.py")
            with self.assertRaisesRegex(ValueError, "Unexpected Testbot change"):
                run_main(role="testcase")

            for mode, obj, path in (("120000", blob, "tests/test_symlink.py"), ("160000", base, "tests/submod")):
                git("reset", "--hard", "-q", base)
                git("clean", "-fdq")
                git("update-index", "--add", "--cacheinfo", f"{mode},{obj},{path}")
                if mode == "120000":
                    git("checkout", "--", path)
                else:
                    (work / path).mkdir(parents=True, exist_ok=True)
                with self.assertRaisesRegex(ValueError, "Unexpected Testbot change"):
                    run_main(role="testcase")

            git("reset", "--hard", "-q", base)
            git("clean", "-fdq")
            (work / "tests" / "test_new.py").write_text("def test_new(): pass\n", encoding="utf8")
            git("add", "tests/test_new.py")
            rc, executed = run_main(role="testcase")
            self.assertEqual(rc, 0)
            self.assertEqual(len(executed), 1)

            # Verify-skill maintain: disallow outside .mtw/verify/, 120000 symlink, 160000 gitlink
            git("reset", "--hard", "-q", base)
            git("clean", "-fdq")
            (work / "tests" / "test_new.py").write_text("def test_new(): pass\n", encoding="utf8")
            git("add", "tests/test_new.py")
            with self.assertRaisesRegex(ValueError, "Disallowed verify-skill maintenance path"):
                run_main(role="testcase", verify_skill_maintain=True)

            for mode, obj, path in (("120000", blob, ".mtw/verify/link.md"), ("160000", base, ".mtw/verify/sub")):
                git("reset", "--hard", "-q", base)
                git("clean", "-fdq")
                git("update-index", "--add", "--cacheinfo", f"{mode},{obj},{path}")
                if mode == "120000":
                    git("checkout", "--", path)
                else:
                    (work / path).mkdir(parents=True, exist_ok=True)
                with self.assertRaisesRegex(ValueError, "Unexpected Verify skill change"):
                    run_main(role="testcase", verify_skill_maintain=True)

            git("reset", "--hard", "-q", base)
            git("clean", "-fdq")
            (work / ".mtw" / "verify" / "SKILL.md").write_text("updated\n", encoding="utf8")
            git("add", ".mtw/verify/SKILL.md")
            rc, executed = run_main(role="testcase", verify_skill_maintain=True)
            self.assertEqual(rc, 0)
            self.assertEqual(executed[0]["mode"], "verify_skill")

            # Scan/catalog: disallow outside .mtw/features/*.json, 120000 symlink, 160000 gitlink; allow part delete
            git("reset", "--hard", "-q", base)
            git("clean", "-fdq")
            (work / "src").mkdir(exist_ok=True)
            (work / "src" / "app.py").write_text("x = 1\n", encoding="utf8")
            git("add", "src/app.py")
            with self.assertRaisesRegex(ValueError, "Disallowed Featurebot catalog path"):
                run_main(role="scan")

            for mode, obj, path in (("120000", blob, ".mtw/features/link.json"), ("160000", base, ".mtw/features/sub.json")):
                git("reset", "--hard", "-q", base)
                git("clean", "-fdq")
                git("update-index", "--add", "--cacheinfo", f"{mode},{obj},{path}")
                if mode == "120000":
                    git("checkout", "--", path)
                else:
                    (work / path).mkdir(parents=True, exist_ok=True)
                with self.assertRaisesRegex(ValueError, "Unexpected Featurebot catalog change"):
                    run_main(role="scan")

            git("reset", "--hard", "-q", base)
            git("clean", "-fdq")
            git("rm", "-q", ".mtw/features/part-old.json")
            (work / ".mtw" / "features" / "index.json").write_text('{"format":"mtw-features-v2","parts":{}}\n', encoding="utf8")
            git("add", ".mtw/features/index.json")
            rc, executed = run_main(role="scan")
            self.assertEqual(rc, 0)
            self.assertEqual(executed[0]["mode"], "catalog")


class ModelTrial(unittest.TestCase):
    def setUp(self):
        self.policy = trial.load_policy(ROOT / "examples/dev-effort.json")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.item = dict(id="bug", title="typo", labels=[{"name": "mtw:type:bug"}])
        self.arms = [dict(agent=self.policy[label], id=label) for label in ("control", "variant")]

    def test_config_rejects_invalid_target_and_same_arms(self):
        for change in (dict(percent=True), dict(percent=100), dict(role="verify"),
                       dict(variant=self.policy["control"]), dict(extra="token")):
            with self.assertRaises(ValueError):
                trial.validate(dict(self.policy, **change))

    def test_stable_issue_allocation_excludes_missing_variants(self):
        answers = [trial.choose(self.policy, "scope", self.item, order)[1]["arm"]
                   for order in (self.arms, list(reversed(self.arms)))]
        self.assertEqual(answers[0], answers[1])
        w, info = trial.choose(self.policy, "scope", self.item, self.arms[:1])
        self.assertEqual(info["arm"], "unavailable")
        self.assertIs(w, self.arms[0])
        self.assertEqual({trial.choose(self.policy, "scope", dict(self.item, id=str(i)), self.arms)[1]["arm"]
                          for i in range(100)}, {"control", "variant"})

    def test_delivery_and_merge_use_only_authorized_idle_workers(self):
        cfg = fx.make_config()
        io = fx.FakeIO(cfg)
        item = dict(self.item, description="", metadata=dict(mtw_candidate="c",
                    mtw_candidate_files=json.dumps(dict(candidate="c", files=FRONT))))
        for role in ("deliver", "merge"):
            cfg["model_trial"] = dict(self.policy, role=role)
            d = nd.NativeDispatcher(cfg, mode="dev", io=io)
            d.runtime_home = self.home
            d._inspect_pools()
            first = d._pool_status["verify"][0]
            first["agent"].update(self.policy["control"])
            spare = dict(first, id="other", agent=dict(self.policy["variant"]))
            d._pool_status["verify"].append(spare)
            for condition in (dict(paused=True), dict(occupied=3), dict(merge_allow=False)):
                second = dict(spare, **condition)
                d._pool_status["verify"][1] = second
                chosen = d._select_delivery_worker(trial_item=item, trial_role=role,
                                                   predicate=lambda w: w["merge_allow"])
                self.assertIs(chosen, first)
                self.assertEqual(d._trial_assignments[item["id"]]["arm"], "unavailable")

    def test_complex_rework_and_unverified_paths_stay_out(self):
        for change in (dict(priority="high"), dict(title="权限错误"),
                       dict(labels=self.item["labels"] + [dict(name="mtw:attempt:1")])):
            worker, info = trial.choose(self.policy, "scope", dict(self.item, **change), self.arms)
            self.assertEqual((worker["id"], info["arm"]), ("control", "protected"))
        for role in ("review", "deliver", "merge"):
            self.assertFalse(trial.ordinary(self.item, role))
            item = dict(self.item, metadata=dict(mtw_candidate="C",
                        mtw_candidate_files=json.dumps(dict(candidate="C", files=FRONT))))
            self.assertTrue(trial.ordinary(item, role))

    def test_delivery_trial_cannot_replace_verifier_even_when_busy(self):
        cfg = fx.make_config()
        policy = cfg["model_trial"] = dict(self.policy, role="deliver")
        io = fx.FakeIO(cfg)
        worker = next(a for a in io.agents if a["id"] == "agent-verify")
        worker.update(policy["control"])
        spare = dict(worker, id="spare", name="mtw:Verify-spare", **policy["variant"])
        spare["instructions"] = "\n".join(
            scope_marker(dict(cfg, workflow_version=WORKFLOW_VERSION), spare["name"], "verify")
            if line.startswith("MTW_SCOPE ") else line for line in worker["instructions"].splitlines())
        io.agents.append(spare)
        cfg["pools"]["verify"].append(dict(cfg["pools"]["verify"][0], id="spare", name=spare["name"]))
        iid = next(str(i) for i in range(100) if trial.bucket(policy, cfg["native_scope"], str(i)) < 50)
        item = io.add_issue(iid, status="in_review",
                            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:verify:deliver"),
                            metadata=dict(mtw_native_scope=cfg["native_scope"], mtw_candidate="c",
                                          mtw_candidate_files=json.dumps(dict(candidate="c", files=FRONT)),
                                          mtw_tested="300.n3.verify.agent-verify:review:c"))
        for paused in (True, False):
            control = io.issues["ctrl-1"]["metadata"]
            key = nd.BOT_PAUSE_PREFIX + "agent-verify"
            if paused:
                control[key] = "paused"
            else:
                del control[key]
            d = nd.NativeDispatcher(cfg, mode="dev", io=io)
            d.runtime_home = self.home
            self.assertEqual(d.run()["dispatched"], int(not paused))
            self.assertEqual(item["assignee_id"], None if paused else "agent-verify")
        self.assertEqual(json.loads(item["metadata"]["mtw_native_claim"])["trial"]["arm"], "unavailable")

    def test_merge_trial_counts_only_verified_merge_of_matching_ticket(self):
        cfg, io = fx.NativeDispatchTests()._merged_issue()
        policy = cfg["model_trial"] = dict(self.policy, role="merge")
        item = io.issues["bug-same-tree"]
        meta = item["metadata"]
        meta["mtw_candidate_files"] = json.dumps(dict(candidate=meta["mtw_candidate"], files=FRONT))
        info = trial.choose(policy, cfg["native_scope"], item, self.arms)[1]
        ticket = meta["mtw_ticket"]
        claim = dict(ticket=ticket, trial=info, stage="mtw:verify:ci", role="verify",
                     merge_role="verify", input=meta["mtw_published"])
        meta.update(mtw_native_claim=json.dumps(claim), mtw_consumed=ticket, mtw_result=ticket + ":awaiting_merge")
        trial.record(self.home, policy, item, claim, {}, "awaiting_merge")

        def count():
            rows = [json.loads(p.read_text()) for p in (self.home / "trial-results").glob("*.json")]
            self.assertEqual(len(rows), 1)
            return trial.summarize(policy, rows)[info["arm"]]["success"]

        self.assertEqual(count(), 0)
        trial.confirm_merge(self.home, policy, dict(item, metadata=dict(meta, mtw_consumed="other")))
        self.assertEqual(count(), 0)
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.runtime_home = self.home
        self.assertEqual(d.run()["closed"], 1)
        self.assertEqual(count(), 1)
        trial.record(self.home, policy, item, claim, {}, "awaiting_merge")
        self.assertEqual(count(), 1)

    def test_no_pool_change_and_no_experiment_in_old_install(self):
        cfg = fx.make_config()
        cfg["model_trial"] = self.policy
        for installed in (False, True):
            io = fx.FakeIO(cfg)
            old = next(a for a in io.agents if a["id"] == "agent-dev")
            old.update(self.policy["control"])
            spare = dict(old, id="dev-spare", name="mtw:Dev-spare", **self.policy["variant"])
            spare["instructions"] = "\n".join(
                scope_marker(dict(cfg, workflow_version=WORKFLOW_VERSION), spare["name"], "dev")
                if line.startswith("MTW_SCOPE ") else line for line in old["instructions"].splitlines())
            io.agents.append(spare)
            if installed:
                cfg["pools"]["dev"].append(dict(cfg["pools"]["dev"][0], id=spare["id"], name=spare["name"]))
            key = next(str(i) for i in range(100) if trial.bucket(self.policy, cfg["native_scope"], str(i)) < 50)
            issue = io.add_issue(key, labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                                 metadata=dict(mtw_native_scope=cfg["native_scope"]))
            d = nd.NativeDispatcher(cfg, mode="dev", io=io)
            if installed:
                d.runtime_home = self.home
            report = d.run()
            self.assertEqual(report["dispatched"], 1)
            claim = json.loads(issue["metadata"]["mtw_native_claim"])
            self.assertEqual("trial" in claim, installed)
            self.assertEqual(claim["agent"], "dev-spare" if installed else "agent-dev")
            self.assertEqual(sum(w["reserved"] for w in d._pool_status["dev"]), 1)
            self.assertFalse(any(c[:2] == ("agent", "update") for c in io.calls))

    def test_outcome_join_deduplicates_and_keeps_missing_usage_unknown(self):
        arm = trial.choose(self.policy, "scope", self.item, self.arms)[1]
        claim = dict(ticket="abc", trial=arm)
        run = dict(started_at="2026-01-01T00:00:00Z", completed_at="2026-01-01T00:00:09Z")
        for _ in range(2):
            trial.record(self.home, self.policy, self.item, claim, run, "review")
        follow = dict(role="review", stage="mtw:review:pending", input="abc:base:tree")
        for outcome in ("reject", "approved"):
            trial.record(self.home, self.policy, self.item, follow, run, outcome)
        rows = [json.loads(p.read_text()) for p in (self.home / "trial-results").glob("*.json")]
        self.assertEqual(len(rows), 1)
        report = trial.summarize(self.policy, rows)[arm["arm"]]
        self.assertEqual(report["downstream_rejected"], 1)
        self.assertEqual(report["median_seconds"], 9)
        self.assertIsNone(report["medians"])
        run["usage"] = [dict(model=arm["model"], input_tokens=5, output_tokens=3, cache_read_tokens=7)]
        self.assertEqual(trial.observation(claim, run, "review")["usage"]["input_tokens"], 5)
        run["usage"][0]["model"] = "other"
        self.assertTrue(trial.observation(claim, run, "review")["model_mismatch"])
