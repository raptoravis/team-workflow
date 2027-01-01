"""Finished-ticket reviews drive tested workflow fixes without reopening original tickets."""
import copy
from datetime import datetime, timedelta, timezone
import hashlib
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
import project_rsi_retrospective as review
import project_rsi_worker as worker
from native_contract import format_utc, scope_digest


class RetrospectiveContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.source = self.home / "source"
        (self.source / "scripts").mkdir(parents=True)
        (self.source / "tests").mkdir()
        (self.source / "scripts/native_dispatch.py").write_text("value = 1\n", encoding="utf8")
        (self.source / "tests/contracts.py").write_text(
            "from pathlib import Path\nimport unittest\n"
            "suite = unittest.defaultTestLoader.discover(str(Path(__file__).parent))\n"
            "raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())\n", encoding="utf8")
        self.now = datetime.now(timezone.utc)
        self.state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl",
                          embedded={"pools": {"dev": [dict(id="dev", runtime_id="rt")]}})
        self.item = dict(id="i", identifier="P-1", title="已结束工单", status="done", revision=5,
                         workspace_id="ws", project_id="p", created_at=self.at(-200), updated_at=self.at(-1),
                         labels=[], metadata=dict(mtw_native_scope=scope_digest(self.state)))
        self.runs = [dict(id="r", issue_id="i", workspace_id="ws", agent_id="dev", runtime_id="rt",
                          status="completed", created_at=self.at(-180), started_at=self.at(-179), completed_at=self.at(-2))]
        self.data = dict(scope=scope_digest(self.state), cases={})
        self.binding = dict(source=str(self.source), release="a"*24, engineer=dict(rule="repair"))
        self.calls = []
        self.more = False

    def at(self, minutes):
        return (self.now + timedelta(minutes=minutes)).isoformat()

    def api(self, *args):
        self.calls.append(args)
        if args[:2] == ("issue", "list"):
            return dict(issues=[self.item], has_more=self.more)
        if args[:2] == ("issue", "get"):
            return self.item
        if args[:2] == ("issue", "runs"):
            return self.runs
        if args[:2] == ("autopilot", "runs"):
            return dict(runs=[])
        if args[:2] == ("autopilot", "trigger"):
            return {}
        raise AssertionError(args)

    def packet(self, *a, **kw):
        return dict(issue="i", fingerprint=cases.fingerprint(self.item), runs=[], facts={}, active_runs=0)

    def dispatch(self):
        with patch.object(cases, "packet", side_effect=self.packet):
            return review.dispatch(self.home, self.state, self.binding, self.data, self.api, self.now, lambda: None)

    def answer(self):
        return dict(action="diagnosed", diagnosis="处理链路重复准备了相同环境，证据待复核",
                    evidence=["run r 与原案例的环境准备记录"], resolution="建议复用已验证的环境并增加独立回归验证",
                    learning=dict(root_cause="duplicate-preparation", mechanism="恢复后重复执行了相同的环境准备",
                                  prevention="check", proposal="核对环境版本后复用已验证的准备结果",
                                  validation="对比相同场景恢复耗时并运行独立回归验证"),
                    retrospective=dict(conclusion="no_change", modification_review="修改范围有证据支持，仍需核对返工的原因",
                                       recovery_review="恢复前提已经核实，但环境准备有重复步骤",
                                       improvement="复用已核验的准备结果并保留原有验收标准",
                                       validation="对比优化前后的准备耗时与复验结果，不通过时回退"))

    def test_fast_ordinary_ticket_is_skipped_but_failure_is_reviewed(self):
        self.item["created_at"] = self.at(-10)
        ordinary = next(str(n) for n in range(1000) if int(hashlib.sha256(
            f"{n}:{self.item['created_at']}".encode()).hexdigest(), 16) % review.SAMPLE_MODULUS != 0)
        self.item["id"] = ordinary
        self.runs[0]["issue_id"] = ordinary
        self.runs[0].update(created_at=self.at(-9), started_at=self.at(-8), completed_at=self.at(-2))
        self.assertIsNone(self.dispatch())
        self.runs[0]["status"] = "failed"
        result = self.dispatch()
        self.assertEqual(result["reasons"], ["abnormal_runs"])

    def test_stable_sample_reviews_fast_success_without_failure_signal(self):
        self.item["created_at"] = self.at(-10)
        self.runs[0].update(created_at=self.at(-9), started_at=self.at(-8), completed_at=self.at(-2))
        sampled = next(str(n) for n in range(1000) if int(hashlib.sha256(
            f"{n}:{self.item['created_at']}".encode()).hexdigest(), 16) % review.SAMPLE_MODULUS == 0)
        self.item["id"] = sampled
        self.runs[0]["issue_id"] = sampled
        self.assertEqual(review.evidence(self.state, self.item, self.runs, self.data)["reasons"], ["routine_sample"])

    def test_finished_ticket_older_than_two_days_is_skipped(self):
        self.item.update(created_at=self.at(-4 * 1440), updated_at=self.at(-3 * 1440))
        self.assertIsNone(self.dispatch())
        query = next(c for c in self.calls if c[:2] == ("issue", "list"))
        self.assertIn(format_utc(self.now - timedelta(seconds=review.WINDOW)), query)

    def test_slow_and_recovered_tickets_qualify_without_requiring_both(self):
        result = review.evidence(self.state, self.item, self.runs, self.data)
        self.assertEqual(result["reasons"], ["long_duration"])
        self.item["created_at"] = self.at(-10)
        self.data["cases"]["a"*32] = dict(issue="i", at=1, report=dict(action="retry_guard"))
        result = review.evidence(self.state, self.item, [], self.data)
        self.assertEqual(result["reasons"], ["recovery_history"])

    def test_cancelled_ticket_and_cancelled_run_are_also_reviewed(self):
        self.item.update(status="cancelled", created_at=self.at(-10))
        self.runs[0].update(status="cancelled", started_at=self.at(-8))
        self.assertEqual(self.dispatch()["reasons"], ["abnormal_runs"])

    def test_open_active_foreign_and_expired_tickets_never_dispatch(self):
        original = copy.deepcopy(self.item)
        for changes in (dict(status="in_progress"), dict(project_id="other"), dict(workspace_id="other"),
                        dict(updated_at=self.at(-2*24*60-1)), dict(updated_at=self.at(1))):
            with self.subTest(changes=changes):
                self.item = dict(original, **changes)
                self.assertIsNone(self.dispatch())
        self.item = original
        self.runs[0]["status"] = "running"
        self.assertIsNone(self.dispatch())
        self.assertFalse(any(c[:2] == ("autopilot", "trigger") for c in self.calls))

    def test_closed_inventory_query_is_limited_to_two_days(self):
        self.item["updated_at"] = self.at(-2*24*60-1)
        self.assertIsNone(self.dispatch())
        query = next(c for c in self.calls if c[:2] == ("issue", "list"))
        self.assertEqual(query[query.index("--updated-since") + 1],
                         format_utc(self.now - timedelta(days=2)))
        self.assertEqual(query[query.index("--updated-until") + 1], format_utc(self.now))
        self.assertEqual(query[query.index("--sort") + 1], "created_at")
        self.assertFalse(any(c[:2] in {("issue", "get"), ("issue", "runs")} for c in self.calls))
        self.item["updated_at"] = self.at(-2*24*60+1)
        self.assertIsNotNone(self.dispatch())

    def test_unknown_and_unmanaged_history_is_not_failure_evidence(self):
        self.item["created_at"] = self.at(-10)
        self.runs[0].update(status="failed", agent_id="other")
        self.assertIsNone(self.dispatch())
        self.runs[0].update(agent_id="dev", workspace_id="other")
        self.assertIsNone(self.dispatch())
        self.runs = None
        self.assertIsNone(self.dispatch())

    def test_duplicate_scan_and_new_execution_do_not_repeat_accepted_review(self):
        result = self.dispatch()
        self.assertIsNone(self.dispatch())
        case = self.data["cases"][result["case"]]
        self.assertEqual(case["budget"], "retrospective")
        self.assertTrue((cases.case_dir(self.home, result["case"]) / "candidate/scripts/native_dispatch.py").is_file())
        case.update(status="reviewed", report=self.answer())
        self.assertIsNone(self.dispatch())
        self.runs.append(dict(self.runs[0], id="r2", created_at=self.at(-1)))
        self.assertIsNone(self.dispatch())
        self.assertEqual(sum(c[:2] == ("autopilot", "trigger") for c in self.calls), 1)

    def test_read_page_budget_rotates_and_unavailable_page_is_deferred(self):
        self.more = True
        self.dispatch()
        self.assertEqual(self.data["retrospective_offset"], 1)
        self.dispatch()
        lists = [c for c in self.calls if c[:2] == ("issue", "list")]
        self.assertEqual(lists[-1][-1], "1")
        self.assertIn(str(review.PAGE_SIZE), lists[0])
        self.assertEqual(review.dispatch(self.home, self.state, self.binding, self.data,
                                        lambda *a: {}, self.now, lambda: None),
                         dict(deferred="closed_inventory_unavailable"))

    def test_history_keeps_start_end_and_truncation_without_credentials(self):
        self.runs = [dict(self.runs[0], id=str(n), created_at=self.at(n-200), error="password=secret") for n in range(80)]
        result = review.evidence(self.state, self.item, self.runs, self.data)
        self.assertEqual(len(result["timeline"]), 30)
        self.assertEqual((result["timeline"][0]["run"], result["timeline"][-1]["run"]), ("0", "79"))
        self.assertTrue(result["timeline_truncated"])
        self.assertNotIn("secret", json.dumps(result))

    def test_old_row_does_not_reset_created_at_cursor(self):
        self.data["retrospective_offset"] = 100
        self.more = True
        self.item["updated_at"] = self.at(-2*24*60-1)
        self.assertIsNone(self.dispatch())
        self.assertEqual(self.data["retrospective_offset"], 101)

    def test_reopened_ticket_does_not_inherit_review_cooldown_or_repair_rounds(self):
        self.data["cases"] = {f"{n:032x}": dict(kind="retrospective", issue="i", at=int(self.now.timestamp()),
                             fingerprint=cases.fingerprint(self.item), status="reviewed", report=self.answer(),
                             budget="retrospective") for n in range(4)}
        self.item["status"] = "blocked"
        result = cases.choose([self.item], dict(issues=[dict(issue="P-1", cause="manual")]), self.data, self.now)
        self.assertEqual(result[0]["id"], "i")

    def test_reviewed_issue_is_not_reviewed_again_after_snapshot_changes(self):
        first = self.dispatch()
        case = self.data["cases"][first["case"]]
        case.update(status="reviewed", report=self.answer())
        self.item["metadata"]["mtw_candidate"] = "new-snapshot"
        self.runs[0]["id"] = "later-run"
        self.calls.clear()
        self.assertIsNone(self.dispatch())
        self.assertFalse(any(c[:2] in {("issue", "get"), ("issue", "runs"), ("autopilot", "trigger")}
                             for c in self.calls))

    def test_failed_review_start_has_one_issue_wide_retry_budget(self):
        for n in range(2):
            self.item["metadata"]["mtw_candidate"] = f"snapshot-{n}"
            result = self.dispatch()
            self.assertIsNotNone(result)
            self.data["cases"][result["case"]].update(status="failed", at=int(self.now.timestamp()) - 7200)
        self.item["metadata"]["mtw_candidate"] = "snapshot-2"
        third = self.dispatch()
        self.assertIsNotNone(third)
        self.data["cases"][third["case"]].update(status="failed", at=int(self.now.timestamp()) - 7200)
        self.item["metadata"]["mtw_candidate"] = "snapshot-3"
        self.assertIsNone(self.dispatch())
        self.assertEqual(len(self.data["cases"]), 3)

    def test_completed_model_report_is_archived_by_existing_controller(self):
        result = self.dispatch()
        key = result["case"]
        case = self.data["cases"][key]
        file = cases.case_dir(self.home, key) / "report.json"
        file.write_text(json.dumps(dict(case=key, fingerprint=case["fingerprint"], analysis_run="analysis",
                                       finished=self.now.isoformat(), report=self.answer())), encoding="utf8")
        self.calls.clear()
        def completed_api(*a):
            if a[:2] == ("autopilot", "runs"):
                return dict(runs=[dict(id="analysis", autopilot_id="repair", status="completed", source="manual",
                                      created_at=datetime.fromtimestamp(case["trigger_at"], timezone.utc).isoformat())])
            return self.api(*a)
        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))):
            summary = cases.reconcile(self.home, self.state, self.binding, completed_api, {}, self.now,
                                      scheduled=True, authorize=lambda: None)
        self.assertEqual(summary["retrospectives"]["completed"], 1)
        self.assertEqual(summary["retrospectives"]["recent"][0]["review"]["conclusion"], "no_change")
        saved = json.loads((self.home / cases.JOURNAL).read_text(encoding="utf8"))
        self.assertEqual(saved["cases"][key]["status"], "reviewed")
        self.assertFalse(any(c[:2] == ("autopilot", "trigger") or c[:2] == ("issue", "comment") for c in self.calls))

    def test_report_validation_redacts_and_allows_no_change_or_unknown(self):
        answer = self.answer()
        answer["retrospective"]["improvement"] = "先核对 password=secret 的来源再验证最小方案"
        self.assertNotIn("secret", json.dumps(cases.validate_report(answer)))
        for conclusion in ("no_change", "insufficient_evidence"):
            answer["retrospective"]["conclusion"] = conclusion
            review.validate_report(cases.validate_report(answer))
        answer["retrospective"].pop("recovery_review")
        with self.assertRaises(ValueError):
            cases.validate_report(answer)

    def test_controller_rejects_reopening_actions_and_accepts_no_change(self):
        case = dict(kind="retrospective", issue="i", report=self.answer())
        for action in ("patch", "project_patch", "retry_guard", "handoff", "needs_human", "wait"):
            case["report"]["action"] = action
            with self.subTest(action=action), self.assertRaises(ValueError):
                cases.apply_report(self.home, self.state, self.binding, self.api, "a"*32, case, {}, self.now, lambda: None)
        case["report"]["action"] = "diagnosed"
        cases.apply_report(self.home, self.state, self.binding, self.api, "a"*32, case, {}, self.now, lambda: None)
        self.assertEqual((case["status"], case["application"]), ("reviewed", "no_change"))
        self.assertEqual(self.calls, [])

    def test_protected_controller_improvement_remains_visible_as_maintenance_debt(self):
        answer = self.answer()
        answer["retrospective"]["conclusion"] = "outside_scope"
        answer["retrospective"]["improvement"] = "需要修改禁止由 RSI 自动编辑的控制器，并补失败路径回归测试"
        case = dict(kind="retrospective", issue="i", identifier="P-1", at=int(self.now.timestamp()),
                    status="submitted", report=answer)
        cases.apply_report(self.home, self.state, self.binding, self.api, "a"*32, case, {}, self.now, lambda: None)
        summary = review.summaries(dict(cases={"a"*32: case}))
        self.assertEqual((case["status"], summary["needs_maintainer"], summary["pending"]),
                         ("needs_maintainer", 1, 1))
        self.assertEqual(self.calls, [])

    def patch_case(self):
        result = self.dispatch()
        key = result["case"]
        case = self.data["cases"][key]
        case["status"] = "submitted"
        case["report"] = self.answer()
        case["report"]["action"] = "patch"
        case["report"]["retrospective"]["conclusion"] = "improve"
        case["packet"]["facts"] = dict(mtw_native_claim=dict(agent="dev"))
        (self.home / cases.JOURNAL).write_text(json.dumps(self.data), encoding="utf8")
        root = cases.case_dir(self.home, key)
        (root / "candidate/scripts/native_dispatch.py").write_text("value = 2\n", encoding="utf8")
        self.calls.clear()
        return key, case, root

    def regression(self, root, expected=2):
        (root / "candidate/tests/test_rsi_process.py").write_text(
            "from pathlib import Path\nimport sys\nimport unittest\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))\n"
            "from native_dispatch import value\nclass Process(unittest.TestCase):\n"
            f"    def test_process(self): self.assertEqual(value, {expected})\n", encoding="utf8")

    def test_improvement_must_include_actual_patch_and_regression(self):
        answer = self.answer()
        answer["retrospective"]["conclusion"] = "improve"
        with self.assertRaises(ValueError):
            review.validate_report(answer)  # A recommendation cannot complete an improvement.
        key, case, root = self.patch_case()
        with self.assertRaisesRegex(ValueError, "新增回归"):
            cases.apply_report(self.home, self.state, self.binding, self.api, key, case, {}, self.now, lambda: None)
        self.assertEqual((self.source / "scripts/native_dispatch.py").read_text(encoding="utf8"), "value = 1\n")

    def test_verified_improvement_really_changes_source_and_deploys_without_reopening(self):
        key, case, root = self.patch_case()
        self.regression(root)
        def deploy(home, state, binding, folder, api, authorize, *, verified_release):
            self.assertEqual((self.source / "scripts/native_dispatch.py").read_text(encoding="utf8"), "value = 2\n")
            self.assertTrue((self.source / "tests/test_rsi_process.py").is_file())
            self.assertEqual(len(verified_release), 24)
            path = folder / "patch-receipt.json"
            receipt = json.loads(path.read_text(encoding="utf8"))
            receipt.update(status="deployed", release=verified_release, pending=[])
            path.write_text(json.dumps(receipt), encoding="utf8")
            return "deployed"
        with patch.object(cases, "deploy_patch", side_effect=deploy) as deployment, \
                patch.object(cases, "restore_repaired_issue") as restore:
            cases.apply_report(self.home, self.state, self.binding, self.api, key, case, {}, self.now, lambda: None)
        deployment.assert_called_once()
        restore.assert_not_called()
        self.assertEqual((case["status"], case["application"]), ("improved", "deployed"))
        self.assertEqual(self.item["status"], "done")
        self.assertTrue((root / "verification.log").is_file())
        self.assertFalse(any(c[:2] in {("issue", "update"), ("issue", "metadata"), ("issue", "comment")} for c in self.calls))

    def test_failed_regression_cannot_modify_source_or_deploy(self):
        key, case, root = self.patch_case()
        self.regression(root, expected=99)
        with patch.object(cases, "deploy_patch") as deploy:
            with self.assertRaisesRegex(ValueError, "全部契约"):
                cases.apply_report(self.home, self.state, self.binding, self.api, key, case, {}, self.now, lambda: None)
            deploy.assert_not_called()
        self.assertEqual((self.source / "scripts/native_dispatch.py").read_text(encoding="utf8"), "value = 1\n")

    def test_rejected_improvement_revision_keeps_review_mode_and_never_reserves_business_worktree(self):
        key, case, root = self.patch_case()
        case.update(status="needs_revision", feedback="独立复验失败，修复断言")
        self.binding["project_repairs"] = True
        with patch.object(cases, "packet", side_effect=self.packet), \
                patch.object(cases.project_repair, "reserve") as reserve:
            result = cases.revision_candidate(self.home, self.state, self.binding, self.data, self.api, {},
                                              self.now + timedelta(minutes=1), lambda: None)
        current = self.data["cases"][result["case"]]
        self.assertEqual((current["kind"], current["packet"]["mode"], current["budget"]),
                         ("retrospective", "retrospective", "retrospective"))
        self.assertEqual(current["review_identity"], case["review_identity"])
        reserve.assert_not_called()
        current.update(status="improved", report=case["report"], application="deployed")
        summary = review.summaries(self.data)
        self.assertEqual((summary["total"], summary["improved"], summary["pending"]), (1, 1, 0))

    def test_deployment_pending_is_not_counted_as_completed_improvement(self):
        key, case, root = self.patch_case()
        self.regression(root)
        with patch.object(cases, "deploy_patch", return_value="pending"):
            cases.apply_report(self.home, self.state, self.binding, self.api, key, case, {}, self.now, lambda: None)
        summary = review.summaries(self.data)
        self.assertEqual((summary["improved"], summary["completed"], summary["pending"]), (0, 0, 1))

    def test_existing_scanner_dispatches_review_only_when_idle_and_scheduled(self):
        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))), \
                patch.object(cases, "packet", side_effect=self.packet):
            preview = cases.reconcile(self.home, self.state, self.binding, self.api, {}, self.now,
                                      scheduled=False, authorize=lambda: None)
            self.assertNotIn("retrospective", preview)
            self.assertFalse((self.home / cases.JOURNAL).exists())
            result = cases.reconcile(self.home, self.state, self.binding, self.api, {}, self.now,
                                     scheduled=True, authorize=lambda: None)
        self.assertEqual(result["retrospective"]["created"], "P-1")
        saved = json.loads((self.home / cases.JOURNAL).read_text(encoding="utf8"))
        self.assertEqual(cases.budget_usage(saved, self.now), dict(automatic=0, operator=0, retrospective=1))

    def test_open_queue_cannot_starve_finished_ticket_reviews(self):
        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))), \
                patch.object(cases, "open_issues", return_value=[self.item]), \
                patch.object(cases, "choose", return_value=(self.item, {})), \
                patch.object(cases, "packet", side_effect=self.packet), \
                patch("project_rsi_regression.review", return_value=None):
            result = cases.reconcile(self.home, self.state, self.binding, self.api, {}, self.now,
                                     scheduled=True, authorize=lambda: None)
        self.assertEqual(result["retrospective"]["created"], "P-1")

    def test_paused_or_busy_scanner_does_not_start_review(self):
        for status, hold in (("working", None), ("idle", "维护"), ("idle", "派单规则已暂停")):
            with self.subTest(status=status, hold=hold), \
                    patch.object(cases, "check_engineer", return_value=(dict(status=status), dict(status="active"))), \
                    patch.object(review, "dispatch") as dispatch:
                cases.reconcile(self.home, self.state, self.binding, self.api, dict(hold=hold), self.now,
                                scheduled=True, authorize=lambda: None)
                dispatch.assert_not_called()

    def test_worker_finish_rejects_patch_for_a_no_change_review(self):
        key = "a"*32
        case = dict(kind="retrospective", issue="i", fingerprint="fp")
        root = cases.case_dir(self.home, key)
        root.mkdir(parents=True)
        answer = self.answer()
        answer["action"] = "patch"
        file = root / "submission.json"
        file.write_text(json.dumps(answer), encoding="utf8")
        with patch.object(worker, "authorize", return_value=(self.state, self.binding, dict(id="run"), self.data, (key, case))):
            with self.assertRaises(ValueError):
                worker.finish(self.home, file)
        self.assertFalse((root / "report.json").exists())


if __name__ == "__main__":
    unittest.main()
