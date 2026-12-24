"""Contract tests for MTW -> OTW synced installation, lock, multi-set, model tier, and A/B trial capabilities."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from contracts import STAGE_TODO, TYPE_BUG, TYPE_FEATURE
from fixture_env import FakeGitHubClient, FakeOrcaClient, create_test_repo, run_git
from installation_lock import consume_recheck, installation_lock, lock_root, request_recheck
from installation_sets import discover_sets, resolve_installation_set, write_set_descriptor
from local_tools import check_local_tools
from model_settings import apply_engine_switches, parse_engine_switches, resolve_antigravity_model, resolve_tiered_role_models
from model_trial import (
    choose_trial_model,
    load_trial_policy,
    record_downstream_trial_outcome,
    record_trial_observation,
    summarize_trial,
)
from state_store import SKILL_ROOT, load_config, load_runtime_state, save_runtime_state
from wizard import build_parser, run_wizard


class SyncedInstallTests(unittest.TestCase):
    def test_external_installation_lock_and_recheck_marker(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            lock_dir = root / "ext-locks"
            home = root / "state"
            with patch.dict(os.environ, {"OTW_LOCK_ROOT": str(lock_dir)}):
                self.assertEqual(lock_root(), lock_dir)
                # Re-entrant in same thread; blocks non-blocking contend when simulated dead PID vs live PID
                with installation_lock(home, "unit test") as lpath:
                    self.assertTrue(lpath.is_relative_to(lock_dir))
                    self.assertFalse(lpath.is_relative_to(home))
                    with installation_lock(home, "nested"):
                        pass
                self.assertFalse(lpath.exists())

                # Recheck marker lifecycle
                t0 = 1000.0
                self.assertTrue(request_recheck(home, now_ts=1005.0, issue_number=7, ticket="tk-7"))
                self.assertTrue(consume_recheck(home, since_ts=t0, since_wall=0.0))
                self.assertFalse(consume_recheck(home, since_ts=t0, since_wall=0.0))

    def test_installation_sets_allocation_and_hostname_guard(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve() / "demo"
            h1, sid1, b1 = resolve_installation_set(base, set_id="default", new_set=False, apply=True)
            self.assertEqual((h1, sid1, b1), (base, "default", base))
            write_set_descriptor(
                h1,
                set_id=sid1,
                base_dir=b1,
                config={"repository": "acme/demo", "branch": "main", "repo_dir": "/repo/demo"},
            )
            self.assertTrue((base / "set.json").is_file())

            # --new-set allocates sibling <base>--<set_id>
            h2, sid2, b2 = resolve_installation_set(base, set_id="hotfix", new_set=True, apply=True)
            self.assertEqual(h2, base.parent / "demo--hotfix")
            write_set_descriptor(
                h2,
                set_id=sid2,
                base_dir=b2,
                config={"repository": "acme/demo", "branch": "release", "repo_dir": "/repo/demo-rel"},
            )
            self.assertEqual(len(discover_sets(base)), 2)

            # Foreign hostname set.json refuses overwrite when apply=True
            foreign = json.loads((base / "set.json").read_text(encoding="utf-8"))
            foreign["hostname"] = "other-workstation-999"
            (base / "set.json").write_text(json.dumps(foreign), encoding="utf-8")
            with self.assertRaises(ValueError):
                resolve_installation_set(base, set_id="default", apply=True)

    def test_model_tiers_antigravity_encoding_engine_switch_and_ab_trial(self):
        # Antigravity slug effort encoding & agy alias
        agy_m, encoded = resolve_antigravity_model("dev", "quality", "gemini-4-neon", "xhigh", ["gemini-4-neon-xhigh"])
        self.assertEqual(agy_m, "gemini-4-neon-xhigh")
        self.assertTrue(encoded)

        # Tiered role models differentiate scan/qa/dev/review
        fast_models = resolve_tiered_role_models("codex", {}, model_tier="fast", probe_catalogs=False)
        qual_models = resolve_tiered_role_models("codex", {}, model_tier="quality", probe_catalogs=False)
        self.assertNotEqual(fast_models["dev"], qual_models["dev"])

        # Engine switch clears stale previous engine's model/effort on switched roles
        _, switched = apply_engine_switches(
            "codex",
            {"dev": {"agent": "codex", "model": "gpt-5.4", "effort": "high"}, "review": {"agent": "codex", "model": "gpt-5.4", "effort": "high"}},
            parse_engine_switches(["dev.codex=claude"]),
        )
        self.assertEqual(switched["dev"]["agent"], "claude")
        self.assertIsNone(switched["dev"].get("model"))
        self.assertEqual(switched["review"]["model"], "gpt-5.4")

        # Load shipped examples/dev-effort.json policy and run full A/B trial lifecycle
        example_path = SKILL_ROOT / "examples" / "dev-effort.json"
        policy = load_trial_policy(example_path)
        self.assertEqual(policy["role"], "dev")

        # Protected security/auth issue is routed to "protected" control arm
        prot_issue = {"number": 1, "title": "otw:[bug] fix auth token leak", "label_names": [TYPE_BUG, "otw:attempt:0"]}
        m_p, e_p, info_p = choose_trial_model(policy, "sc1", prot_issue, {}, "dev", "gpt-5.4", "high")
        self.assertEqual(info_p["arm"], "protected")
        self.assertEqual((m_p, e_p), (policy["control"]["model"], policy["control"]["effort"]))

        # Feature issue is also non-ordinary -> protected
        feat_issue = {"number": 2, "title": "otw:[feature] add button", "label_names": [TYPE_FEATURE, "otw:attempt:0"]}
        _, _, info_f = choose_trial_model(policy, "sc1", feat_issue, {}, "dev", "gpt-5.4", "high")
        self.assertEqual(info_f["arm"], "protected")

        # Ordinary bugs deterministically split across control and variant
        arms_seen: set[str] = set()
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            for num in range(10, 40):
                iss = {"number": num, "title": f"otw:[bug] fix typo {num}", "label_names": [TYPE_BUG, "otw:attempt:0"]}
                m, e, t_info = choose_trial_model(policy, "sc1", iss, {}, "dev", "gpt-5.4", "high")
                arms_seen.add(t_info["arm"])
                aw = {
                    "ticket": f"tk-{num}",
                    "role": "dev",
                    "model": m,
                    "effort": e,
                    "trial": t_info,
                    "started_at": "2026-12-22T02:00:00Z",
                }
                record_trial_observation(
                    home, policy, issue_number=num, active_worker=aw, outcome="review", completed_at_utc="2026-12-22T02:01:30Z"
                )
                record_downstream_trial_outcome(
                    home, policy, issue_number=num, upstream_ticket=f"tk-{num}", downstream_role="review", downstream_outcome="approved"
                )
            self.assertEqual(arms_seen, {"control", "variant"})
            rows = [json.loads(p.read_text(encoding="utf-8")) for p in (home / "trial-results").glob("*.json")]
            summary = summarize_trial(policy, rows)
            self.assertEqual(summary["total"], 30)
            self.assertGreater(summary["control"]["runs"], 0)
            self.assertGreater(summary["variant"]["runs"], 0)
            self.assertEqual(
                summary["control"]["downstream_checked"] + summary["variant"]["downstream_checked"],
                30,
            )

    def test_local_tools_probe_and_wizard_new_flags_and_cleanup_safety(self):
        tools_report = check_local_tools()
        self.assertIn("tools", tools_report)
        self.assertIn("ego-browser", [t["name"] for t in tools_report["tools"]])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, repo, state = create_test_repo(root)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo))
            trial_file = SKILL_ROOT / "examples" / "dev-effort.json"

            base_argv = [
                "--non-interactive",
                "--repo-dir", str(repo),
                "--state-dir", str(state),
                "--tech-lead", "Alice",
                "--ci-mode", "verify-only",
                "--verify-ci-branch", "auto",
                "--merge-policy", "manual",
                "--verify-commit", "allow",
                "--verify-push", "allow",
                "--verify-merge", "deny",
                "--scan-publish", "split",
                "--test-publish", "allow",
                "--model-tier", "quality",
                "--model-trial", str(trial_file),
                "--playwright-root", "frontend",
                "--playwright-test-dir", "e2e",
                "--apply",
            ]
            res = run_wizard(build_parser().parse_args(base_argv), orca=orca, gh=gh)
            self.assertEqual(res["mode"], "apply")
            cfg = load_config(state)
            self.assertEqual(cfg["model_tier"], "quality")
            self.assertEqual(cfg["model_trial"]["name"], "dev-effort-v1")
            self.assertEqual(cfg["playwright_root"], "frontend")
            self.assertEqual(cfg["playwright_test_dir"], "e2e")
            # Scan and Test automations must use publisher_plan.py --precheck
            auto_by_name = {a["name"]: a for a in orca.automations.values()}
            self.assertIn("publisher_plan.py", auto_by_name["otw:demo:default:scan"]["precheck"])
            self.assertIn("publisher_plan.py", auto_by_name["otw:demo:default:test"]["precheck"])

            # --refresh-nodes rejects mixing global policy flags
            with self.assertRaises(ValueError):
                run_wizard(
                    build_parser().parse_args([
                        "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state),
                        "--refresh-nodes", "dev", "--merge-policy", "auto",
                    ]),
                    orca=orca,
                    gh=gh,
                )

            # --switch-engine works cleanly on reuse update
            cur_rev_eng = cfg["role_models"]["review"]["agent"]
            run_wizard(
                build_parser().parse_args([
                    "--non-interactive", "--reuse", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--switch-engine", f"review.{cur_rev_eng}=claude", "--apply",
                ]),
                orca=orca,
                gh=gh,
            )
            self.assertEqual(load_config(state)["role_models"]["review"]["agent"], "claude")

            # --mode cleanup refuses uninstall while an active worker is in flight!
            rt = load_runtime_state(state)
            rt["issues"]["1"] = {"issue_number": 1, "stage": STAGE_TODO, "active_worker": {"dispatch_id": "d-live", "role": "dev"}}
            save_runtime_state(state, rt)
            with self.assertRaises(ValueError):
                run_wizard(
                    build_parser().parse_args([
                        "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--mode", "cleanup", "--apply"
                    ]),
                    orca=orca,
                    gh=gh,
                )

    def test_scheduled_prompts_have_no_unexpanded_placeholders_and_switch_engine_tiers_and_uninstall_guard(self):
        import re
        from model_trial import normalize_policy

        # 1. model_trial restricts ROLES to dev/review/verify, supports optional agent, and marks mismatched agent_id unavailable
        for disallowed_role in ("deliver", "merge"):
            with self.assertRaises(ValueError):
                normalize_policy({
                    "name": "bad-role",
                    "role": disallowed_role,
                    "percent": 50,
                    "control": {"model": "gpt-5.4", "effort": "medium"},
                    "variant": {"model": "gpt-5.4", "effort": "high"},
                })
        pol_with_agent = normalize_policy({
            "name": "codex-only-v1",
            "role": "dev",
            "agent": "codex",
            "percent": 50,
            "control": {"model": "gpt-5.4", "effort": "medium"},
            "variant": {"model": "gpt-5.4", "effort": "high"},
        })
        self.assertEqual(pol_with_agent["agent"], "codex")
        iss = {"number": 12, "title": "otw:[bug] fix typo", "label_names": [TYPE_BUG, "otw:attempt:0"]}
        m_cl, e_cl, info_cl = choose_trial_model(
            pol_with_agent, "sc1", iss, {}, "dev", "claude-opus-4-6", "high", agent_id="claude"
        )
        self.assertEqual((m_cl, e_cl), ("claude-opus-4-6", "high"))
        self.assertEqual(info_cl["arm"], "unavailable")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, repo, state = create_test_repo(root)
            gh = FakeGitHubClient()
            orca = FakeOrcaClient(repo_path=str(repo), bots=["空明"])

            argv = [
                "--non-interactive",
                "--repo-dir", str(repo),
                "--state-dir", str(state),
                "--bot", "空明",
                "--ci-mode", "verify-only",
                "--merge-policy", "manual",
                "--verify-commit", "allow",
                "--verify-push", "allow",
                "--verify-merge", "deny",
                "--scan-publish", "split",
                "--test-publish", "allow",
                "--generalbot",
                "--model-tier", "quality",
                "--apply",
            ]
            run_wizard(build_parser().parse_args(argv), orca=orca, gh=gh)

            # 2. Zero unexpanded __PLACEHOLDER__ tokens across all scheduled automations
            placeholder_re = re.compile(r"__[A-Z0-9_]+__")
            by_name = {a["name"]: a for a in orca.automations.values()}
            for name, auto in by_name.items():
                self.assertEqual(placeholder_re.findall(auto["prompt"]), [], f"Unexpanded placeholder in {name}")
            self.assertIn('--repo "', by_name["otw:demo:default:scan"]["prompt"])
            self.assertIn('--repo "', by_name["otw:demo:default:test"]["prompt"])
            self.assertIn('playwright_agents.py --state-dir "', by_name["otw:demo:default:test"]["prompt"])

            # 3. Switching codex -> antigravity without --model-tier preserves quality tier and clears stale effort on bot automations!
            run_wizard(
                build_parser().parse_args([
                    "--non-interactive", "--reuse", "--repo-dir", str(repo), "--state-dir", str(state),
                    "--switch-engine", "codex=antigravity", "--apply",
                ]),
                orca=orca,
                gh=gh,
            )
            cfg_sw = load_config(state)
            self.assertEqual(cfg_sw["role_models"]["dev"]["agent"], "antigravity")
            self.assertTrue(cfg_sw["role_models"]["dev"].get("model"))
            disp_after = next(a for a in orca.automations.values() if a["name"] == "otw:demo:default:dispatch")
            self.assertEqual(disp_after["agent"], "antigravity")
            self.assertIsNone(disp_after["effort"])

            # 4. Uninstall (--mode cleanup) checks previous_workspaces too!
            prev_wt = root / "uncleaned-prev-wt"
            prev_wt.mkdir()
            rt = load_runtime_state(state)
            rt["issues"]["7"] = {
                "issue_number": 7,
                "stage": "done",
                "workspace": {"path": str(root / "cleaned-cur"), "state": "cleaned"},
                "previous_workspaces": [{"path": str(prev_wt), "state": "ready"}],
            }
            save_runtime_state(state, rt)
            with self.assertRaisesRegex(ValueError, "未清理的工单工作树"):
                run_wizard(
                    build_parser().parse_args([
                        "--non-interactive", "--repo-dir", str(repo), "--state-dir", str(state), "--mode", "cleanup", "--apply"
                    ]),
                    orca=orca,
                    gh=gh,
                )


class TemplateContractTests(unittest.TestCase):
    """Worker/coordinator templates may only reference scripts and CLI flags that really exist."""

    TEMPLATES = sorted((SKILL_ROOT / "templates").glob("*.tmpl"))

    def test_templates_exist_for_every_role(self):
        names = {p.stem for p in self.TEMPLATES}
        for role in ("dev", "review", "verify", "qa", "scan", "test"):
            self.assertIn(f"{role}-worker", names)
        for name in ("coordinator-issue", "coordinator-dispatch", "coordinator-general"):
            self.assertIn(name, names)

    def test_template_script_calls_use_existing_scripts_and_flags(self):
        import re

        scripts = SKILL_ROOT / "scripts"
        for tmpl in self.TEMPLATES:
            text = tmpl.read_text(encoding="utf-8")
            for part in text.split("__SCRIPTS__/")[1:]:
                m = re.match(r"([A-Za-z0-9_]+\.py)", part)
                self.assertIsNotNone(m, f"{tmpl.name}: malformed script reference {part[:30]!r}")
                script = scripts / m.group(1)
                self.assertTrue(script.is_file(), f"{tmpl.name}: missing script {m.group(1)}")
                source = script.read_text(encoding="utf-8")
                command = re.split(r"[`\r\n]", part, maxsplit=1)[0]
                for flag in re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", command):
                    self.assertIn(f'"{flag}"', source, f"{tmpl.name}: {m.group(1)} has no flag {flag}")

    def test_template_guidance_ported_from_mtw(self):
        def read(name):
            return (SKILL_ROOT / "templates" / f"{name}.tmpl").read_text(encoding="utf-8")

        issue = read("coordinator-issue")
        for needle in ("OTW_QA_SESSION", "OTW_QA_PATH", "finalize", "--receipt-file", "未结 open"):
            self.assertIn(needle, issue)
        scan = read("scan-worker")
        for needle in ("--topo-order", "OLD..BASE", ":(exclude).otw/features/**", "--outcome verify"):
            self.assertIn(needle, scan)
        test = read("test-worker")
        for needle in ("otw-tests-manifest-v1", "qa_only", "last_passed_sha", "vitest", "--outcome review"):
            self.assertIn(needle, test)
        self.assertIn("otw:need-human", read("scan-worker"))
        self.assertIn("otw:need-human", test)
        self.assertIn("deferred", read("coordinator-dispatch"))
        self.assertIn("--baseline-report", read("verify-worker"))
        self.assertIn("-n auto", read("dev-worker"))
        self.assertIn("60 秒", read("review-worker"))


if __name__ == "__main__":
    unittest.main()
