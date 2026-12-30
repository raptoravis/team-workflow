"""Recovery of completed Dev lanes. A partial result never substitutes for Verify."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import check_runtime as checks
import dev_checks as dev
import test_dev_trial as fx
from runtime_bundle import validate_cache_entry


class Checkpoints(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work, self.home, self.logs = root / "work", root / "home", root / "evidence"
        self.venv = self.work / "backend/.venv"
        self.npm = self.work / "frontend/node_modules"
        for path in (self.venv, self.npm):
            path.mkdir(parents=True)
            (path / "library").write_bytes(b"original")
        self.env = self.enterContext(patch.object(checks, "_environment", return_value="host"))
        self.selected = dev.plan(fx.SPEC, fx.REPO, fx.BACK + fx.FRONT, ordinary=True)
        self.before = dict(base="a"*40, head="b"*40, tree="c"*40, paths=fx.BACK + fx.FRONT)
        self.first = "100.old.dev.worker"
        self.second = "200.new.dev.worker"
        self.calls = []

    def cache(self, ticket, *, previous=None, run="run2", spec="spec", mode="dev", current=lambda: True):
        cache = checks.CheckCache(self.home, self.work, ["dev-scope", "issue", "release"], checks.BATCH,
                                  ticket, None, mode=mode)
        cache.checkpoint = checks.DevProgress(cache, self.selected, self.before, spec, run, previous,
                                              inputs_current=current)
        return cache

    def execute(self, cache, *, fail=None, error="transport", valid=True, during=None):
        def run(cwd, cmd, log):
            self.calls.append(cmd)
            log.write_text("npm error code ECONNRESET" if error == "transport" else "ordinary error", encoding="utf8")
            if during and cmd == fx.CLI:
                during()
            if cmd == fail:
                if error == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 3600)
                if error == "crash":
                    raise RuntimeError("interrupted")
                if error == "exit124":
                    return 124
                return 1
            return 0
        return dev.execute(self.selected, self.before, self.logs, lambda: valid, run=run, cache=cache)

    def interrupted(self):
        cache = self.cache(self.first, run="run1")
        cache.invalidate("npm.json")  # Each simulation starts without a verified npm inventory.
        result = self.execute(cache, fail=checks.NPM_CI)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcome"], "retry")
        self.assertFalse((cache.path / "checks.json").exists())
        validate_cache_entry(self.home / "verify-cache")
        self.calls.clear()
        return cache, Path(result["summary"]).parent

    def test_direct_retry_reuses_only_completed_lane_never_tail_or_verify(self):
        cache, _ = self.interrupted()
        retry = self.cache(self.second, previous=(self.first, "run1"))
        result = self.execute(retry)
        self.assertTrue(result["ok"])
        self.assertEqual(result["resumed"], 2)
        self.assertNotIn(checks.BATCH[0], self.calls)
        self.assertIn(checks.NPM_CI, self.calls)
        self.assertIn(fx.CLI, self.calls)
        self.assertIn(dev.DIFF, self.calls)
        self.assertFalse((cache.path / checks.DevProgress.FILE).exists())
        self.assertIsNone(self.cache(self.second, previous=(self.first, "run1"), mode="stage1").restore())
        self.assertFalse(cache.has_dev_full(self.before["tree"], "spec"))
        self.assertEqual(self.execute(self.cache(self.second, previous=(self.first, "run1")))["resumed"], 0)

    def test_process_exit_after_both_lanes_requires_fresh_custom_checks(self):
        cache = self.cache(self.first, run="run1")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.execute(cache, fail=fx.CLI, error="crash")
        self.calls.clear()
        result = self.execute(self.cache(self.second, previous=(self.first, "run1")))
        self.assertEqual(result["resumed"], 5)
        self.assertEqual(self.calls, [dev.DIFF, fx.CLI])
        self.assertTrue(result["ok"])

    def test_full_runner_preserves_build_and_site_commands_on_a_linked_retry(self):
        paths = ["frontend/tests/e2e/board.spec.ts"]
        self.selected = dev.plan(fx.SPEC, fx.REPO, paths, ordinary=True)
        self.before["paths"] = paths
        self.assertEqual(self.selected["mode"], "full")
        cache = self.cache(self.first, run="run1")
        self.assertFalse(self.execute(cache, fail=fx.CLI, error="timeout")["ok"])
        self.calls.clear()
        result = self.execute(self.cache(self.second, previous=(self.first, "run1")))
        self.assertEqual(result["resumed"], 4)
        self.assertEqual(self.calls, [dev.DIFF, checks.BATCH[4], fx.CLI])
        self.assertTrue(result["ok"])
        for changed, ordinary in [(["backend/app/authorization.py", "deploy/ci.sh"], True),
                                   (["frontend/tests/auth/login.test.ts"], True),
                                   (["backend/tests/conftest.py"], True), (paths, False)]:
            self.assertNotIn("resume_lanes", dev.plan(fx.SPEC, fx.REPO, changed, ordinary=ordinary))

    def test_timeout_may_resume_but_test_failure_or_lost_ownership_may_not(self):
        for mode in ("timeout", "exit124", "test", "lost"):
            with self.subTest(mode=mode):
                cache = self.cache(self.first, run="run1")
                self.assertFalse(self.execute(cache, fail=fx.CLI, error=mode, valid=mode != "lost")["ok"])
                retry = self.cache(self.second, previous=(self.first, "run1"))
                self.assertEqual(self.execute(retry)["resumed"], 5 if mode == "timeout" else 0)

    def test_only_fresh_intact_matching_inputs_are_reused(self):
        for change in ("tree", "log", "dependency", "expired", "tool", "spec", "ticket", "run", "same", "unknown"):
            with self.subTest(change=change):
                self.env.return_value = "host"
                self.before["tree"] = "c"*40
                (self.venv / "library").write_bytes(b"original")
                _, folder = self.interrupted()
                prior = (self.first, "run1")
                if change == "tree":
                    self.before["tree"] = "d"*40
                elif change == "log":
                    (folder / "02.log").write_bytes(b"damaged")
                elif change == "dependency":
                    (self.venv / "library").write_bytes(b"changed")
                elif change == "tool":
                    self.env.return_value = "other"
                elif change == "ticket":
                    prior = ("different", "run1")
                elif change == "run":
                    prior = (self.first, "other")
                elif change == "unknown":
                    prior = None
                with patch("check_runtime.time.time", return_value=checks.time.time() + (1900 if change == "expired" else 0)):
                    cache = self.cache(self.first if change == "same" else self.second,
                                       previous=prior, spec="changed" if change == "spec" else "spec")
                    self.assertEqual(self.execute(cache)["resumed"], 0)

    def test_changed_log_during_reuse_invalidates_whole_self_check(self):
        _, folder = self.interrupted()
        result = self.execute(self.cache(self.second, previous=(self.first, "run1")),
                              during=lambda: (folder/"03.log").write_bytes(b"altered"))
        self.assertFalse(result["ok"])
        self.assertEqual(json.loads(Path(result["summary"]).read_text(encoding="utf8"))["reason"], "checkpoint_changed")

    def test_drift_at_a_lane_boundary_removes_the_previous_checkpoint_even_on_process_exit(self):
        states = iter((True, False))
        cache = self.cache(self.first, run="run1", current=lambda: next(states))
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.execute(cache, fail=fx.CLI, error="crash")
        self.assertTrue(cache.checkpoint.changed)
        self.assertFalse((cache.path / checks.DevProgress.FILE).exists())
        retry = self.cache(self.second, previous=(self.first, "run1"))
        self.assertEqual(self.execute(retry)["resumed"], 0)

    def test_direct_predecessor_is_bound_to_the_same_authorized_worker_and_run(self):
        claim = dict(ticket=self.second, previous_ticket=self.first, prior_run_ids=["run1"], agent="worker", role="dev")
        meta = dict(mtw_consumed=self.first, mtw_native_retry_run="run1", mtw_native_retries="1")
        self.assertEqual(dev.predecessor(claim, meta), (self.first, "run1"))
        for change in (dict(agent="spare"), dict(role="review"), dict(stage="assigned"),
                       dict(prior_run_ids=[]), dict(previous_ticket="other")):
            self.assertIsNone(dev.predecessor(dict(claim, **change), meta))
        for change in (dict(mtw_native_retries="0"), dict(mtw_published="exists"), dict(mtw_consumed="other"),
                       dict(mtw_human_action="access"), dict(mtw_native_retry_run="unknown")):
            self.assertIsNone(dev.predecessor(claim, dict(meta, **change)))
