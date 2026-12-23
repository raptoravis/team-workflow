"""Tests for wizard.py: exit-2 choice prompts, install, partial refresh, --reuse --force reconcile, and cleanup uninstall."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo
from state_store import load_config, load_ledger
from wizard import ChoiceRequired, build_parser, run_wizard


class WizardTests(unittest.TestCase):
    def _parse(self, *argv: str):
        return build_parser().parse_args(list(argv))

    def test_missing_explicit_authorizations_raises_choice_required(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            args = self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state))
            with self.assertRaises(ChoiceRequired):
                run_wizard(args, orca=orca, gh=gh)

    def test_install_preview_apply_force_reconcile_and_uninstall(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])

            base_args = [
                "--non-interactive",
                "--repo-dir", str(repo),
                "--state-dir", str(state),
                "--bot", "空明",
                "--verify-commit", "allow",
                "--verify-push", "allow",
                "--verify-merge", "deny",
                "--scan-publish", "split",
                "--test-publish", "deny",
                "--ci-mode", "configured",
                "--ci-check", "CI / test",
                "--merge-policy", "manual",
                "--generalbot",
            ]

            # 1. Preview makes zero writes
            prev = run_wizard(self._parse(*base_args), orca=orca, gh=gh)
            self.assertEqual(prev["mode"], "preview")
            self.assertEqual(len(orca.automations), 0)
            self.assertFalse((state / "config.json").exists())

            # 2. Apply installs labels, automations, immutable release, and default Mon-Fri 09:00-17:00 schedule
            app = run_wizard(self._parse(*base_args, "--apply"), orca=orca, gh=gh)
            self.assertEqual(app["mode"], "apply")
            self.assertTrue(app["automations"]["verified"])
            self.assertGreater(len(gh.labels), 15)
            self.assertIn("dispatch", load_ledger(state)["automations"])
            self.assertIn("general_daily", load_ledger(state)["automations"])
            patrol_auto = orca.automations[load_ledger(state)["automations"]["general_patrol"]]
            self.assertEqual(patrol_auto["trigger"], "0 * * * *")
            qa_auto = orca.automations[load_ledger(state)["automations"]["qa"]]
            self.assertIn("code-quality/simplification", qa_auto["prompt"])
            self.assertEqual(app["work_schedule"]["start"], "09:00")
            self.assertEqual(app["work_schedule"]["end"], "17:00")
            self.assertTrue(Path(load_config(state)["release_scripts_dir"]).is_dir())

            # 3. Partial refresh (--reuse --refresh-nodes dispatch) skips unrelated lanes
            part = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--refresh-nodes", "dispatch", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertEqual(part["refresh_nodes"], ["dispatch"])
            self.assertTrue(part["labels"].get("skipped"))
            # Verify templates were rendered and timezone propagated
            disp_auto = orca.automations[load_ledger(state)["automations"]["dispatch"]]
            self.assertIn("OTW_COORDINATOR_DISPATCH 1", disp_auto["prompt"])
            self.assertEqual(disp_auto["timezone"], "Asia/Shanghai")
            self.assertTrue(Path(load_config(state)["coordinator_issue_prompt_file"]).is_file())

            # 3b. Disabling QA via --no-qa removes the recorded qa automation and persists across subsequent --reuse!
            no_qa = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--no-qa", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertNotIn("qa", load_ledger(state)["automations"])
            self.assertFalse(load_config(state)["enable_qa"])
            run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertFalse(load_config(state)["enable_qa"])

            # Effort without model in --role-model must be rejected
            with self.assertRaises(ValueError):
                run_wizard(
                    self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--role-model", "dev=codex::high"),
                    orca=orca, gh=gh,
                )

            # 4. Inject an extra stray managed automation -> --reuse --force removes it and syncs everything!
            stray = orca.automations_create(name="otw:demo:default:stale-lane", prompt="old")
            forced = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--force", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertEqual(len(forced["automations"]["remove_extra"]), 1)
            self.assertNotIn(stray["id"], orca.automations)

            # 5. Uninstall (--mode cleanup) previews then removes managed automations while preserving issues/repo
            c_prev = run_wizard(
                self._parse("--non-interactive", "--mode", "cleanup", "--repo-dir", str(repo), "--state-dir", str(state)),
                orca=orca, gh=gh,
            )
            self.assertGreater(len(c_prev["automations_to_remove"]), 0)
            self.assertGreater(len(orca.automations), 0)

            run_wizard(
                self._parse("--non-interactive", "--mode", "cleanup", "--repo-dir", str(repo), "--state-dir", str(state), "--apply"),
                orca=orca, gh=gh,
            )
            self.assertEqual(len(orca.automations), 0)

    def test_force_needs_neither_reuse_nor_non_interactive(self):
        """Ablation finding: agents omit these flags; the bare force form must behave identically."""
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])
            install = ["--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--bot", "空明",
                       "--verify-commit", "allow", "--verify-push", "allow", "--verify-merge", "deny",
                       "--scan-publish", "split", "--test-publish", "deny", "--ci-mode", "configured",
                       "--ci-check", "CI / test", "--merge-policy", "manual", "--generalbot", "--apply"]
            run_wizard(self._parse(*install), orca=orca, gh=gh)
            stray = orca.automations_create(name="otw:demo:default:stale-lane", prompt="old")
            explicit_preview = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--force"),
                orca=orca,
                gh=gh,
            )
            bare_preview = run_wizard(
                self._parse("--repo-dir", str(repo), "--state-dir", str(state), "--force"),
                orca=orca,
                gh=gh,
            )
            self.assertEqual(bare_preview, explicit_preview)
            bare = run_wizard(self._parse("--repo-dir", str(repo), "--state-dir", str(state), "--force", "--apply"), orca=orca, gh=gh)
            self.assertEqual(len(bare["automations"]["remove_extra"]), 1)
            self.assertNotIn(stray["id"], orca.automations)

    def test_wizard_skips_redundant_readback_when_unchanged_and_parallelizes_writes(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])

            list_calls = 0
            active_creates = 0
            max_concurrent_creates = 0
            spy_lock = threading.Lock()
            orig_list = orca.automations_list
            orig_create = orca.automations_create

            def counted_list():
                nonlocal list_calls
                with spy_lock:
                    list_calls += 1
                return orig_list()

            def timed_create(**kwargs):
                nonlocal active_creates, max_concurrent_creates
                with spy_lock:
                    active_creates += 1
                    max_concurrent_creates = max(max_concurrent_creates, active_creates)
                time.sleep(0.04)
                try:
                    return orig_create(**kwargs)
                finally:
                    with spy_lock:
                        active_creates -= 1

            orca.automations_list = counted_list
            orca.automations_create = timed_create

            base_args = [
                "--non-interactive",
                "--repo-dir", str(repo),
                "--state-dir", str(state),
                "--bot", "空明",
                "--verify-commit", "allow",
                "--verify-push", "allow",
                "--verify-merge", "deny",
                "--scan-publish", "split",
                "--test-publish", "deny",
                "--ci-mode", "configured",
                "--ci-check", "CI / test",
                "--merge-policy", "manual",
                "--generalbot",
            ]

            # Initial install creates all automations in parallel and performs 1 prefetch + 1 post-write read-back.
            app = run_wizard(self._parse(*base_args, "--apply"), orca=orca, gh=gh)
            self.assertTrue(app["automations"]["verified"])
            self.assertGreater(max_concurrent_creates, 1)
            self.assertEqual(list_calls, 2)

            # Re-running with zero drift skips the redundant read-back automations_list().
            list_calls = 0
            noop = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertTrue(noop["automations"]["verified"])
            self.assertEqual(noop["automations"]["create"], [])
            self.assertEqual(noop["automations"]["update"], [])
            self.assertEqual(list_calls, 1)


if __name__ == "__main__":
    unittest.main()
