"""Recurrence is bounded diagnostic context and cannot authorize recovery."""
from datetime import datetime, timezone
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi_cases as cases
import project_rsi_learning as learning
import project_rsi_worker as worker
from native_contract import scope_digest


class LearningContracts(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl", autopilot_id="dispatch")

    def report(self, **changes):
        value = dict(root_cause="missing-config-schema", mechanism="新增配置没有统一通过 schema 校验",
                     prevention="check", proposal="在固定配置入口拒绝未登记的配置项",
                     validation="新增未知键失败和合法键通过的回归测试")
        value.update(changes)
        return dict(action="diagnosed", diagnosis="已核对配置入口缺少 schema 校验",
                    evidence=["scripts/config.py:20 缺少配置键校验"], resolution="先在入口补充验证再进行独立回归测试", learning=value)

    def case(self, issue, **changes):
        value = dict(issue=issue, identifier="P-" + issue, fingerprint="snapshot-" + issue,
                     at=self.now.timestamp()-60, status="archived", report=self.report(),
                     packet=dict(cause="manual", facts=dict(mtw_native_claim=dict(role="dev", stage=None))))
        value.update(changes)
        return value

    def data(self, *rows):
        return dict(scope=scope_digest(self.state), cases={f"{i:032x}": row for i, row in enumerate(rows)})

    def test_report_validates_and_redacts_learning_but_preserves_legacy_reports(self):
        legacy = self.report()
        legacy.pop("learning")
        self.assertNotIn("learning", cases.validate_report(legacy))
        report = self.report(proposal="先检查 password=test-secret 再补充回归测试")
        self.assertNotIn("test-secret", json.dumps(cases.validate_report(report)))
        for change in (dict(root_cause="../../other"), dict(prevention="execute"), dict(command="run"),
                       dict(validation=""), dict(mechanism=123)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cases.validate_report(self.report(**change))

    def test_revisions_and_same_snapshot_do_not_inflate_recurrence(self):
        first = self.case("1")
        duplicate = self.case("1", previous="0"*32, at=self.now.timestamp()-30)
        other = self.case("2", verified_release="a"*24, applied_at=self.now.isoformat(),
                          outcome=dict(status="advanced", attributed=True, version=2,
                                       succeeded=1, evidence="managed_run"))
        other["report"]["action"] = "patch"
        data = self.data(first, duplicate, other)
        result = learning.summarize(data, self.now)
        group, = result["groups"]
        self.assertTrue(result["advisory_only"])
        self.assertEqual((group["occurrences"], group["distinct_issues"], group["verified_repairs"], group["advanced"]),
                         (2, 2, 1, 1))
        other["report"]["learning"]["root_cause"] = "different-failure-mechanism"
        self.assertEqual(learning.summarize(data, self.now)["groups"], [])

    def test_current_context_matches_trigger_role_stage_and_excludes_own_snapshot(self):
        current = self.case("current", report={})
        first = self.case("other")
        wrong_role = self.case("qa", packet=dict(cause="manual", facts=dict(mtw_native_claim=dict(role="qa", stage=None))))
        same = self.case("current")
        wrong_stage = self.case("verify", packet=dict(cause="manual", facts=dict(mtw_native_claim=dict(role="dev", stage="review"))))
        wrong_trigger = self.case("retry", packet=dict(cause="wait_guard", facts=dict(mtw_native_claim=dict(role="dev", stage=None))))
        result = learning.summarize(self.data(first, same, wrong_role, wrong_stage, wrong_trigger), self.now, current=current)
        group, = result["groups"]
        self.assertEqual(group["occurrences"], 1)
        self.assertEqual(group["match"], "same_trigger_role_stage")
        self.assertEqual(group["examples"][0]["identifier"], "P-other")
        current["packet"]["cause"] = "verifier_rejected_patch"
        self.assertEqual(learning.summarize(self.data(first), self.now, current=current)["groups"], [])

    def test_future_expired_rejected_and_unaccepted_reports_are_ignored(self):
        data = self.data(self.case("old", at=self.now.timestamp()-31*86400),
                         self.case("future", at=self.now.timestamp()+60),
                         self.case("rejected", report_rejected=True),
                         self.case("unaccepted", report={}))
        data["cases"]["f"*32] = self.case("unknown", report=self.report(root_cause="unconfirmed"))
        data["cases"]["invalid-key"] = self.case("invalid")
        self.assertEqual(learning.summarize(data, self.now)["sampled_cases"], 0)

    def test_new_snapshot_counts_as_recurrence_and_sampling_is_bounded(self):
        rows = [self.case("same", fingerprint=f"snapshot-{i}") for i in range(201)]
        result = learning.summarize(self.data(*rows), self.now)
        self.assertEqual(result["sampled_cases"], 200)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["groups"][0]["occurrences"], 200)
        self.assertEqual(result["groups"][0]["distinct_issues"], 1)

    def test_summaries_are_read_only_and_exposed_by_real_scanner(self):
        data = self.data(self.case("1"), self.case("2"))
        before = copy.deepcopy(data)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            path = home / cases.JOURNAL
            path.write_text(json.dumps(data), encoding="utf8")
            original = path.read_bytes()
            with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="paused"))):
                result = cases.reconcile(home, self.state, dict(engineer=dict(rule="r")),
                                         lambda *a: dict(runs=[]), {}, self.now,
                                         scheduled=False, authorize=lambda: self.fail("unexpected write"))
            self.assertEqual(result["recurring_roots"]["groups"][0]["occurrences"], 2)
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(data, before)

    def test_old_candidate_gets_new_controller_module_only_from_installed_source(self):
        for mode in ("signed", "source-drift", "model-file"):
            self._check_controller_refresh(mode, "scripts/project_rsi_learning.py")
            self._check_controller_refresh(mode, "scripts/run_metrics.py")
            self._check_controller_refresh(mode, "scripts/run_activity.py")
            self._check_controller_refresh(mode, "scripts/solution_library.py")
            self._check_controller_refresh(mode, "scripts/dispatch_feedback.py")

    def _check_controller_refresh(self, mode, rel):
        with self.subTest(rel=rel):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                source = home / "source"
                signed = home / "releases" / ("a"*24)
                root = home / "case"
                candidate = root / "candidate"
                for directory in (source, signed, candidate):
                    (directory / "scripts").mkdir(parents=True)
                (signed / rel).write_text("VALUE = 1\n", encoding="utf8")
                (source / rel).write_text("VALUE = 2\n" if mode == "source-drift" else "VALUE = 1\n", encoding="utf8")
                if mode == "model-file":
                    (candidate / rel).write_text("VALUE = 3\n", encoding="utf8")
                case = dict(base={})
                changed = cases.refresh_controller_baseline(home, dict(source=str(source), release="a"*24), case, root)
                self.assertEqual(changed, mode == "signed")
                self.assertEqual(rel in case["base"], mode == "signed")
                if mode == "signed":
                    self.assertEqual((candidate / rel).read_bytes(), (signed / rel).read_bytes())
                elif mode == "model-file":
                    self.assertEqual((candidate / rel).read_text(encoding="utf8"), "VALUE = 3\n")

    def test_real_worker_context_receives_only_bounded_history(self):
        current = self.case("current", report={})
        data = self.data(current, self.case("1"), self.case("2"))
        selected = ("0"*32, current)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with patch.object(worker, "installed_home", return_value=home), \
                    patch.object(worker, "authorize", return_value=(self.state, {}, {}, data, selected)), \
                    patch.object(worker.api, "cli", return_value=dict(autopilot=dict(status="active"))), \
                    patch("builtins.print") as output:
                self.assertEqual(worker.main(["context"]), 0)
            result = json.loads(output.call_args.args[0])
            self.assertEqual(result["root_cause_history"]["groups"][0]["occurrences"], 2)
            self.assertEqual(list(home.iterdir()), [])

    def test_retrospective_worker_receives_project_wide_recurring_roots(self):
        current = self.case("current", kind="retrospective", report={},
                            packet=dict(cause="finished_ticket_review", facts={}))
        data = self.data(current, self.case("1"), self.case("2"))
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with patch.object(worker, "installed_home", return_value=home), \
                    patch.object(worker, "authorize", return_value=(self.state, {}, {}, data, ("0"*32, current))), \
                    patch.object(worker.api, "cli", return_value=dict(autopilot=dict(status="active"))), \
                    patch("builtins.print") as output:
                self.assertEqual(worker.main(["context"]), 0)
            result = json.loads(output.call_args.args[0])
            self.assertEqual(result["root_cause_history"]["groups"][0]["occurrences"], 2)


if __name__ == "__main__":
    unittest.main()
