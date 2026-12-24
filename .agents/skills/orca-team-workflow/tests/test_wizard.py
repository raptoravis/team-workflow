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
            self.assertEqual(patrol_auto["trigger"], "0 */4 * * *")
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

    def test_test_lane_gating_base_branch_and_safe_bot_override_reset(self):
        from state_store import save_config

        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td), branch="main")
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])

            # 1. Non-bot installation: --test-publish deny omits `test` lane; `scan` gets base_branch="main"
            run_wizard(
                self._parse(
                    "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--verify-commit", "allow", "--verify-push", "allow", "--verify-merge", "deny",
                    "--scan-publish", "split", "--test-publish", "deny",
                    "--ci-mode", "verify-only", "--merge-policy", "manual", "--apply",
                ),
                orca=orca, gh=gh,
            )
            self.assertTrue(load_config(state)["auto_probe_intake"])
            ledger_autos = load_ledger(state)["automations"]
            self.assertIn("scan", ledger_autos)
            self.assertNotIn("test", ledger_autos)
            self.assertEqual(orca.automations[ledger_autos["scan"]]["base_branch"], "main")
            self.assertIsNone(orca.automations[ledger_autos["dispatch"]]["base_branch"])

            # Enabling --test-publish allow adds `test` lane with base_branch="main"; switching back to deny removes it
            run_wizard(
                self._parse(
                    "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--reuse", "--test-publish", "allow", "--apply",
                ),
                orca=orca, gh=gh,
            )
            self.assertIn("test", load_ledger(state)["automations"])
            test_aid = load_ledger(state)["automations"]["test"]
            self.assertEqual(orca.automations[test_aid]["base_branch"], "main")

            run_wizard(
                self._parse(
                    "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--reuse", "--test-publish", "deny", "--apply",
                ),
                orca=orca, gh=gh,
            )
            self.assertNotIn("test", load_ledger(state)["automations"])
            self.assertNotIn(test_aid, orca.automations)

        # 2. Bot installation: clearing effort (or model+agent) resets via --agent bot without ever passing model="" or effort=""!
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td))
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])
            edit_calls: list[dict] = []
            orig_edit = orca.automations_edit

            def spy_edit(aid, **kw):
                edit_calls.append({"id": aid, **kw})
                return orig_edit(aid, **kw)

            orca.automations_edit = spy_edit

            run_wizard(
                self._parse(
                    "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--bot", "空明",
                    "--role-model", "dispatch=codex:gpt-5.4:high",
                    "--verify-commit", "allow", "--verify-push", "allow", "--verify-merge", "deny",
                    "--scan-publish", "deny", "--test-publish", "deny",
                    "--ci-mode", "verify-only", "--merge-policy", "manual", "--apply",
                ),
                orca=orca, gh=gh,
            )
            disp_id = load_ledger(state)["automations"]["dispatch"]
            self.assertEqual(orca.automations[disp_id]["model"], "gpt-5.4")
            self.assertEqual(orca.automations[disp_id]["effort"], "high")

            # 2a. Clear effort only (keep agent=codex, model=gpt-5.4, effort=None) -> resets via agent="bot" then applies agent+model
            cfg = load_config(state)
            cfg["role_models"]["dispatch"] = {"agent": "codex", "model": "gpt-5.4"}
            save_config(state, cfg)
            edit_calls.clear()
            run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--apply"),
                orca=orca, gh=gh,
            )
            disp_calls = [c for c in edit_calls if c["id"] == disp_id]
            self.assertTrue(any(c.get("agent") == "bot" for c in disp_calls))
            self.assertFalse(any(c.get("model") == "" or c.get("effort") == "" for c in disp_calls))
            self.assertEqual(orca.automations[disp_id]["agent"], "codex")
            self.assertEqual(orca.automations[disp_id]["model"], "gpt-5.4")
            self.assertIsNone(orca.automations[disp_id]["effort"])

            # 2b. Clear all overrides on dispatch -> single agent="bot" reset leaves agent/model/effort all None
            cfg = load_config(state)
            cfg["role_models"].pop("dispatch", None)
            save_config(state, cfg)
            edit_calls.clear()
            run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--apply"),
                orca=orca, gh=gh,
            )
            disp_calls2 = [c for c in edit_calls if c["id"] == disp_id]
            self.assertEqual(len(disp_calls2), 1)
            self.assertEqual(disp_calls2[0]["agent"], "bot")
            self.assertIsNone(orca.automations[disp_id]["agent"])
            self.assertIsNone(orca.automations[disp_id]["model"])
            self.assertIsNone(orca.automations[disp_id]["effort"])

    def test_camelcase_live_automations_agy_engine_alias_and_ephemeral_worktree_prompts(self):
        with tempfile.TemporaryDirectory() as td:
            _, repo, state = create_test_repo(Path(td), branch="main")
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])

            # 1. Non-bot install with `--agent agy` canonicalizes to `antigravity` and renders `--repo "."` on scan/test
            res = run_wizard(
                self._parse(
                    "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--agent", "agy", "--role-model", "dev=agy:gemini-4-neon-high",
                    "--verify-commit", "allow", "--verify-push", "allow", "--verify-merge", "deny",
                    "--scan-publish", "split", "--test-publish", "allow",
                    "--ci-mode", "verify-only", "--merge-policy", "manual", "--apply",
                ),
                orca=orca, gh=gh,
            )
            self.assertEqual(res["default_agent"], "antigravity")
            self.assertEqual(load_config(state)["role_models"]["dev"]["agent"], "antigravity")
            autos = load_ledger(state)["automations"]
            self.assertIn('--repo "."', orca.automations[autos["scan"]]["prompt"])
            self.assertIn('--repo "."', orca.automations[autos["test"]]["prompt"])

            # Simulate real `orca automations list --json` camelCase output (no snake_case base_branch/provider/trigger)!
            orig_list = orca.automations_list

            def camel_only_list():
                out = []
                for row in orig_list():
                    c = {
                        "id": row["id"],
                        "name": row["name"],
                        "prompt": row["prompt"],
                        "precheck": row["precheck"] or "",
                        "baseBranch": row.get("baseBranch"),
                        "agentId": row.get("agentId"),
                        "timezone": row.get("timezone"),
                        "time": row.get("time"),
                        "day": row.get("day"),
                    }
                    out.append(c)
                return out

            orca.automations_list = camel_only_list
            noop = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertEqual(noop["automations"]["update"], [])

            # Switching `--agent codex` detects `agentId` drift via camelCase field and updates all lanes!
            switched = run_wizard(
                self._parse("--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--reuse", "--agent", "codex", "--apply"),
                orca=orca, gh=gh,
            )
            self.assertIn("dispatch", switched["automations"]["update"])


if __name__ == "__main__":
    unittest.main()
