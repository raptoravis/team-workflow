import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from contextlib import nullcontext

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_verify as fx
import baseline_regression as baseline


LABEL_CATALOG = [
    dict(id="lbl-bug", name="mtw:type:bug", resource_type="issue"),
    dict(id="lbl-att0", name="mtw:attempt:0", resource_type="issue"),
    dict(id="lbl-ver", name="mtw:source:verifybot", resource_type="issue"),
]
LABEL_NAMES = {row["id"]: row["name"] for row in LABEL_CATALOG}


class BaselineRegression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.work = root / "work"
        self.work.mkdir()
        self.io = fx.FakeVerifyIO(self.work)
        seed = fx.NativeVerifyTests()
        self.ticket = "500.n5.verify." + fx.VER_ID
        _, self.meta = seed._seed_issue(self.io, stage="mtw:verify:stage-1", ticket=self.ticket)
        self.meta["mtw_native_claim"] = json.dumps(dict(json.loads(self.meta["mtw_native_claim"]), run_id="run"))
        self.io.runs[fx.ISSUE_ID].append(dict(id="run", status="running", agent_id=fx.VER_ID))
        self.worker = seed._make_verifier(self.io)
        self.worker.runtime_home = root
        self.spec = root / "checks.json"
        self.spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
        self.report = root / "report.json"
        self.cases = {"tests/test_old.py::test_case[1]": "AssertionError: 93 != 79"}
        self.data = dict(ticket=self.ticket, base=fx.SHA_BASE, command="pytest tests/test_old.py",
                         environment="sqlite", baseline=self.cases, targets={fx.SHA_TREE: self.cases})
        self.report.write_text(json.dumps(self.data))
        self.assertEqual(self.worker.preflight(auto_report=True)["outcome"], "ready")

    def checks(self):
        return self.worker.run_checks(checks_file=self.spec, evidence_dir=self.spec.parent / "logs")

    def _wire_live_intake_cli(self, *, label_catalog=None):
        tracking = []
        label_ops = []
        original = self.io.cli
        catalog = list(LABEL_CATALOG if label_catalog is None else label_catalog)
        by_id = {row["id"]: row["name"] for row in catalog}

        def cli(*args, **kw):
            if args == ("label", "list"):
                return list(catalog)
            if args[:2] == ("issue", "list"):
                items = [self.io.issues[fx.CTRL_ID], *tracking]
                return dict(issues=items, has_more=False)
            if args[:2] == ("issue", "create"):
                status = args[args.index("--status") + 1]
                title = args[args.index("--title") + 1]
                prio = args[args.index("--priority") + 1] if "--priority" in args else "none"
                item = dict(
                    id=f"track-{len(tracking) + 1}",
                    status=status,
                    priority=prio,
                    title=title,
                    project_id=fx.PROJ,
                    workspace_id=fx.WS,
                    creator_type="agent",
                    creator_id=fx.VER_ID,
                    identifier=f"TRACK-{len(tracking) + 1}",
                    description=kw["stdin"],
                    created_at=f"2026-12-22T05:20:{len(tracking):02d}Z",
                    labels=[],
                    metadata={},
                )
                self.io.issues[item["id"]] = item
                tracking.append(item)
                return item
            if args[:3] == ("issue", "label", "add"):
                iid, lid = args[3], args[4]
                name = by_id[lid]
                label_ops.append((iid, name))
                labels = self.io.issues[iid].setdefault("labels", [])
                if not any(lab["name"] == name for lab in labels):
                    labels.append(dict(id=lid, name=name))
                return {}
            if args[:3] == ("issue", "metadata", "delete"):
                iid = args[3]
                key = args[args.index("--key") + 1]
                self.io.issues[iid]["metadata"].pop(key, None)
                return {}
            return original(*args, **kw)

        self.io.cli = cli
        return tracking, label_ops

    def test_required_check_failure_cannot_be_excused(self):
        self.io.cmd_results[("pytest",)] = 1
        self.assertFalse(self.checks()["ok"])
        res = self.worker.finalize(baseline_report=self.report)
        self.assertIn("missing_or_stale_check_receipt", res["reasons"])
        self.assertNotIn("mtw_result", self.meta)

    def test_unknown_and_new_failures_do_not_finalize(self):
        self.assertTrue(self.checks()["ok"])
        long_sig = "Error: " + "x" * 500
        for fields, outcome, reason in [
            (dict(base=fx.SHA_TIP), "human", "stale_baseline_report"),
            (dict(ticket="stale"), "human", "stale_baseline_report"),
            (dict(targets={}), "human", "stale_baseline_report"),
            (dict(environment=""), "human", "stale_baseline_report"),
            (dict(baseline=dict.fromkeys(self.cases, long_sig),
                  targets={fx.SHA_TREE: dict.fromkeys(self.cases, long_sig)}), "human", "invalid_baseline_failure_map"),
            (dict(targets={fx.SHA_TREE: {}}), "human", "empty_baseline_failures"),
            (dict(baseline={}), "reject", "new_or_changed_failure"),
            (dict(targets={fx.SHA_TREE: {"new": "error"}}), "reject", "new_or_changed_failure"),
            (dict(baseline=dict.fromkeys(self.cases, "different failure")), "reject", "new_or_changed_failure"),
        ]:
            self.report.write_text(json.dumps(dict(self.data, **fields)))
            res = self.worker.finalize(baseline_report=self.report)
            self.assertEqual(res["outcome"], outcome)
            self.assertEqual(res["reasons"], [reason])
            self.assertFalse(res["reported"])
            self.assertNotIn("mtw_result", self.meta)

    def test_unreadable_or_unsafe_report_has_specific_reason(self):
        self.assertTrue(self.checks()["ok"])
        missing = self.report.with_name("absent.json")
        self.assertEqual(self.worker.finalize(baseline_report=missing)["reasons"], ["missing_baseline_report"])
        self.report.write_text('{"ticket": 1, "ticket": 2}')
        self.assertEqual(self.worker.finalize(baseline_report=self.report)["reasons"], ["invalid_baseline_report_json"])
        inside = Path(self.worker._load_context()["worktree"]) / "report.json"
        inside.write_text(json.dumps(self.data))
        self.assertEqual(self.worker.finalize(baseline_report=inside)["reasons"], ["unsafe_baseline_report"])
        self.assertNotIn("mtw_result", self.meta)

    def test_policy_states_field_limit(self):
        self.assertIn(f"不超过 {baseline.MAX_FIELD} 字符", baseline.POLICY)

    def test_required_mtw_test_case_on_current_issue_cannot_be_excused(self):
        self.assertTrue(self.checks()["ok"])
        self.io.issues[fx.ISSUE_ID]["description"] = (
            "来源 BMTX-100。\n\nMTW_TEST tests/test_old.py::test_case[1]\n  AssertionError: 93 != 79\n"
        )
        tracking, _ = self._wire_live_intake_cli()
        res = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(res["outcome"], "reject")
        self.assertEqual(res["reasons"], ["required_case_excused_as_baseline"])
        self.assertFalse(res["reported"])
        self.assertEqual(tracking, [])
        self.assertNotIn("mtw_result", self.meta)

    def test_missing_verifybot_label_fails_closed_before_creating_issue(self):
        self.assertTrue(self.checks()["ok"])
        partial_catalog = [row for row in LABEL_CATALOG if row["name"] != "mtw:source:verifybot"]
        tracking, _ = self._wire_live_intake_cli(label_catalog=partial_catalog)
        res = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(res["outcome"], "human")
        self.assertEqual(res["reasons"], ["invalid_baseline_or_unconfirmed_followup"])
        self.assertEqual(tracking, [])
        self.assertNotIn("mtw_result", self.meta)

    def test_followup_is_created_as_managed_mtw_todo_bug_once_and_reused(self):
        self.meta.pop("mtw_pr", None)
        self.meta.pop("mtw_published", None)
        self.assertTrue(self.checks()["ok"])
        tracking, label_ops = self._wire_live_intake_cli()
        with patch.object(baseline, "reserve_intake", return_value=nullcontext("a" * 32)) as reserve:
            row = baseline.tracking_issue(
                self.worker, self.worker._load_context(), fx.SHA_BASE, self.cases,
                command="pytest tests/test_old.py", environment="sqlite",
            )
            self.assertEqual(row["id"], "track-1")
            result = self.worker.finalize(baseline_report=self.report)
            reserve.assert_called_once()
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        created = tracking[0]
        self.assertEqual(created["status"], "todo")
        self.assertTrue(created["title"].startswith("mtw:[bug] [基线回归] "))
        self.assertEqual(created["metadata"].get("mtw_native_scope"), self.worker.scope)
        self.assertEqual([name for _, name in label_ops], ["mtw:type:bug", "mtw:attempt:0", "mtw:source:verifybot"])
        self.assertIn("- 复测命令：`pytest tests/test_old.py`", created["description"])
        self.assertIn("- 复测环境：`sqlite`", created["description"])
        self.assertNotIn("PR #", created["description"])
        self.assertNotIn("合并 SHA", created["description"])
        self.assertIn(f"MTW_INTAKE {self.worker.scope} ", created["description"])
        self.assertEqual(json.loads(self.meta["mtw_baseline_regression"])["identifier"], "TRACK-1")

    def test_stage2_followup_names_verified_pr_and_merge_commit(self):
        claim, meta = fx.NativeVerifyTests()._seed_issue(
            self.io, stage="mtw:verify:stage-2", ticket=self.ticket,
        )
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
        self.io.runs[fx.ISSUE_ID].append(dict(id="run", status="running", agent_id=fx.VER_ID))
        self.io.gh_state["pr_view"]["910"] = dict(
            number=910, state="MERGED", headRefOid=fx.SHA_COMMIT,
            mergeCommit=dict(oid=fx.SHA_MERGED), baseRefName=fx.BRANCH, isCrossRepository=False,
        )
        parent = "d" * 40
        self.io.git_state["commits"][fx.SHA_MERGED]["parents"] = [parent, fx.SHA_COMMIT]
        self.io.git_state["diff_names"][f"{fx.SHA_MERGED}..{fx.SHA_TIP}"] = [".mtw/features/index.json"]
        self.io.git_state.update(fetch_head=fx.SHA_TIP, branch="", head=fx.SHA_MERGED,
                                 tree=fx.SHA_MERGED_TREE, head_tree=fx.SHA_MERGED_TREE)
        plan = self.worker.stage2_plan()
        self.assertEqual(plan["outcome"], "ready")
        self.assertEqual(plan["parent"], parent)
        self.assertTrue(self.checks()["ok"])
        self.report.write_text(json.dumps(dict(self.data, base=parent, targets={fx.SHA_MERGED_TREE: self.cases})))
        tracking, _ = self._wire_live_intake_cli()
        result = self.worker.finalize(tested_shas=fx.SHA_MERGED, baseline_report=self.report)
        self.assertEqual(result["outcome"], "passed")
        self.assertEqual(result["baseline_issue"], "TRACK-1")
        self.worker.finalize(tested_shas=fx.SHA_MERGED, baseline_report=self.report)
        self.assertEqual(len(tracking), 1)
        created = tracking[0]
        self.assertEqual((created["status"], created["priority"]), ("todo", "high"))
        self.assertEqual(created["metadata"]["mtw_native_scope"], self.worker.scope)
        self.assertEqual({label["name"] for label in created["labels"]}, set(LABEL_NAMES.values()))
        body = created["description"]
        self.assertIn(f"[BMTX-99](mention://issue/{fx.ISSUE_ID})", body)
        self.assertIn(f"基线 {parent}", body)
        self.assertIn(f"[PR #910](https://{fx.REPO}/pull/910)", body)
        self.assertIn(f"合并 SHA `{fx.SHA_MERGED}`", body)
        self.assertNotIn(fx.SHA_COMMIT, body)

    def test_cross_issue_dedup_reuses_open_managed_verifybot_followup(self):
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        existing = dict(
            id="track-existing",
            status="todo",
            title="mtw:[bug] [基线回归] 修复 OTHER-1 验收发现的既有测试失败",
            project_id=fx.PROJ,
            workspace_id=fx.WS,
            creator_type="agent",
            creator_id=fx.VER_ID,
            identifier="TRACK-99",
            created_at="2026-12-22T04:00:00Z",
            labels=[
                dict(id="lbl-bug", name="mtw:type:bug"),
                dict(id="lbl-att0", name="mtw:attempt:0"),
                dict(id="lbl-ver", name="mtw:source:verifybot"),
            ],
            metadata={"mtw_native_scope": self.worker.scope},
            description=(
                "MTW_TEST tests/test_old.py::test_case[1]\n  AssertionError: 93 != 79\n\n"
                f"MTW_BASELINE other-issue {fx.SHA_BASE}"
            ),
        )
        tracking.append(existing)
        self.io.issues[existing["id"]] = existing
        result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        self.assertEqual(json.loads(self.meta["mtw_baseline_regression"])["identifier"], "TRACK-99")

    def test_missing_tracking_is_not_silently_accepted(self):
        self.assertTrue(self.checks()["ok"])
        with patch.object(baseline, "tracking_issue", side_effect=ValueError("not confirmed")):
            result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "human")
        self.assertNotIn("mtw_result", self.meta)

    def test_live_followup_reservation_reconciles_legacy_and_managed_with_dispatcher(self):
        import test_native_dispatch as nd_fx
        import native_dispatch as nd
        import queue_drain

        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        ctrl_meta = io.issues["ctrl-1"]["metadata"]
        nonce = "c" * 32
        key = "mtw_intake." + nonce
        ctrl_meta[key] = "followup:agent-verify"
        io.agent_tasks["agent-verify"] = [dict(id="t-ver", agent_id="agent-verify", status="running")]

        alerts = unittest.mock.Mock()
        alerts.notify.return_value = {"status": "sent"}
        d1 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts)
        report1 = d1.run()
        self.assertEqual(report1["blocked"], [])
        alerts.notify.assert_not_called()
        self.assertEqual(ctrl_meta.get(key), "followup:agent-verify")

        # Legacy backlog follow-up without MTW_INTAKE reconciles reservation without modifying issue.
        io.agent_tasks["agent-verify"] = []
        track = io.add_issue(
            "track-base",
            status="backlog",
            creator_id="agent-verify",
            creator_type="agent",
            title="[基线回归] 修复 BMTX-1 验收发现的既有测试失败",
            description=f"MTW_TEST tests/test_old.py::test_case[1]\nAssertionError\n\nMTW_BASELINE bug-1 {fx.SHA_BASE}\nMTW_FOLLOWUP {nonce}",
        )
        d2 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts)
        report2 = d2.run()
        self.assertEqual(report2["blocked"], [])
        alerts.notify.assert_not_called()
        self.assertNotIn(key, ctrl_meta)
        self.assertIsNone(track["assignee_id"])
        self.assertNotIn("mtw_native_scope", track["metadata"])

        # New-format todo follow-up interrupted before label writes is repaired and dispatched!
        nonce2 = "d" * 32
        key2 = "mtw_intake." + nonce2
        ctrl_meta[key2] = "followup:agent-verify"
        title2 = "mtw:[bug] [基线回归] 修复 BMTX-2 验收发现的既有测试失败"
        body2 = queue_drain.marked_body(
            f"MTW_TEST tests/test_old.py::test_case[2]\n  AssertionError\n\nMTW_BASELINE bug-2 {fx.SHA_BASE}",
            f"MTW_FOLLOWUP {nonce2}",
            cfg["native_scope"],
            title2,
        )
        track2 = io.add_issue(
            "track-managed",
            status="todo",
            creator_id="agent-verify",
            creator_type="agent",
            title=title2,
            description=body2,
        )
        d3 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts)
        report3 = d3.run()
        self.assertEqual(report3["blocked"], [])
        alerts.notify.assert_not_called()
        self.assertNotIn(key2, ctrl_meta)
        self.assertEqual(track2["metadata"].get("mtw_native_scope"), cfg["native_scope"])
        labels2 = {lab["name"] for lab in track2["labels"]}
        self.assertTrue({"mtw:type:bug", "mtw:attempt:0", "mtw:source:verifybot"} <= labels2)
        d4 = nd.NativeDispatcher(cfg, mode="dev", io=io, notifier=alerts)
        report4 = d4.run()
        self.assertEqual(report4["blocked"], [])
        self.assertEqual(track2["status"], "in_progress")
        self.assertEqual(track2["assignee_id"], "agent-dev")

    def test_verifybot_source_admission_in_dispatcher_and_verifier(self):
        import test_native_dispatch as nd_fx
        import native_dispatch as nd
        import native_contract as contract

        self.assertIn(contract.VERIFY_BUG_SOURCE_LABEL, contract.WORKFLOW_LABELS)
        self.assertIn(contract.VERIFY_BUG_SOURCE_LABEL, contract.SOURCE_LABELS)
        self.assertEqual(contract.SOURCE_TYPES[contract.VERIFY_BUG_SOURCE_LABEL], frozenset({"mtw:type:bug"}))

        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        bug = io.add_issue(
            "ver-bug",
            status="todo",
            creator_id="agent-verify",
            creator_type="agent",
            title="mtw:[bug] [基线回归] 修复 BMTX-116 验收发现的既有测试失败",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:verifybot"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        spoofed = io.add_issue(
            "ver-spoofed",
            status="todo",
            creator_id="agent-qa",
            creator_type="agent",
            title="mtw:[bug] spoofed verify source",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:verifybot"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        self.assertTrue(d._is_dev_lane_issue(bug))
        self.assertFalse(d._is_dev_lane_issue(spoofed))
        report = d.run()
        self.assertEqual(report["blocked"], [])
        self.assertEqual(bug["status"], "in_progress")
        self.assertEqual(bug["assignee_id"], "agent-dev")
        self.assertEqual(spoofed["status"], "todo")
        self.assertIsNone(spoofed["assignee_id"])

        # Verifier _validate_source accepts verify-created mtw:source:verifybot bug and rejects non-bug/non-verify.
        ver_bug = dict(
            id="vb-1",
            project_id=fx.PROJ,
            creator_type="agent",
            creator_id=fx.VER_ID,
            labels=[{"name": "mtw:type:bug"}, {"name": "mtw:source:verifybot"}, {"name": "mtw:attempt:0"}],
            metadata={"mtw_native_scope": self.worker.scope},
        )
        wtype, err = self.worker._validate_source(ver_bug, {"mtw:type:bug", "mtw:source:verifybot", "mtw:attempt:0"})
        self.assertEqual((wtype, err), ("mtw:type:bug", None))

        bad_feat = dict(ver_bug, labels=[{"name": "mtw:type:feature"}, {"name": "mtw:source:verifybot"}])
        self.assertEqual(
            self.worker._validate_source(bad_feat, {"mtw:type:feature", "mtw:source:verifybot"}),
            (None, "verifybot_disallowed_type"),
        )

        bad_creator = dict(ver_bug, creator_id=fx.QA_ID)
        self.assertEqual(
            self.worker._validate_source(bad_creator, {"mtw:type:bug", "mtw:source:verifybot", "mtw:attempt:0"}),
            (None, "verifybot_creator_scope_mismatch"),
        )

    def test_followup_is_created_for_issue_in_active_drain_and_excluded_from_drain_dispatch(self):
        import queue_drain
        import test_native_dispatch as nd_fx
        import native_dispatch as nd

        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]
        ctrl_meta["mtw_native_work_window"] = json.dumps(dict(
            version=1,
            state="armed",
            mode="drain",
            timezone="Asia/Shanghai",
            armed_at="2026-12-22T05:15:26Z",
            issue_ids=[fx.ISSUE_ID],
        ))
        self.assertTrue(queue_drain.intake_closed(ctrl_meta))

        result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        self.assertEqual(tracking[0]["status"], "todo")
        self.assertEqual(json.loads(self.meta["mtw_baseline_regression"])["identifier"], "TRACK-1")
        self.assertFalse(any(k.startswith(queue_drain.RESERVATION_PREFIX) for k in ctrl_meta))

        # Dispatcher in active drain does NOT pick up the newly created todo follow-up until next window.
        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        io.issues["ctrl-1"]["metadata"]["mtw_native_work_window"] = json.dumps(dict(
            version=1,
            state="armed",
            mode="drain",
            timezone="Asia/Shanghai",
            armed_at="2026-12-22T05:15:26Z",
            issue_ids=["existing-issue"],
        ))
        io.add_issue(
            "existing-issue",
            status="in_progress",
            assignee="agent-dev",
            creator_id="agent-qa",
            creator_type="agent",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        followup_during_drain = io.add_issue(
            "drain-followup",
            status="todo",
            creator_id="agent-verify",
            creator_type="agent",
            title="mtw:[bug] [基线回归] 修复 BMTX-116 验收发现的既有测试失败",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:verifybot"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.run()
        self.assertEqual(followup_during_drain["status"], "todo")
        self.assertIsNone(followup_during_drain["assignee_id"])

    def test_followup_is_blocked_outside_drain_batch_or_when_paused_or_closing(self):
        import queue_drain
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]

        for label, expected_outcome, expected_reason, setup in [
            (
                "not_in_drain_batch",
                "human",
                "invalid_baseline_or_unconfirmed_followup",
                dict(mtw_native_work_window=json.dumps(dict(
                    version=1, state="armed", mode="drain", timezone="Asia/Shanghai",
                    armed_at="2026-12-22T05:15:26Z", issue_ids=["other-issue"],
                ))),
            ),
            (
                "paused_window",
                "human",
                "invalid_baseline_or_unconfirmed_followup",
                dict(mtw_native_work_window=json.dumps(dict(
                    version=1, state="paused", mode="drain", timezone="Asia/Shanghai",
                    armed_at="2026-12-22T05:15:26Z", issue_ids=[fx.ISSUE_ID],
                ))),
            ),
            (
                "closing_snapshot",
                "retry",
                "intake_closing_retry",
                {
                    queue_drain.CLOSING_KEY: "token",
                    "mtw_native_work_window": json.dumps(dict(
                        version=1, state="armed", mode="drain", timezone="Asia/Shanghai",
                        armed_at="2026-12-22T05:15:26Z", issue_ids=[fx.ISSUE_ID],
                    )),
                },
            ),
        ]:
            with self.subTest(label):
                ctrl_meta.pop(queue_drain.CLOSING_KEY, None)
                ctrl_meta.pop("mtw_native_work_window", None)
                ctrl_meta.update(setup)
                res = self.worker.finalize(baseline_report=self.report)
                self.assertEqual(res["outcome"], expected_outcome)
                self.assertIn(expected_reason, res["reasons"])
                self.assertFalse(res["reported"])
                self.assertEqual(tracking, [])
                self.assertNotIn("mtw_result", self.meta)

    def test_followup_allowed_when_schedule_closed_before_drain_arms(self):
        import queue_drain
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]
        ctrl_meta["mtw_native_work_schedule"] = json.dumps(dict(
            version=1, enabled=True, start="09:00", end="19:00",
            days=["mon", "tue", "wed", "thu", "fri"], timezone="Asia/Shanghai",
        ))
        ctrl_meta["mtw_native_work_window"] = json.dumps(dict(
            version=1, state="armed", mode="schedule", timezone="Asia/Shanghai",
            pause_at="2020-01-01T11:00:00Z", schedule_date="2020-01-01",
        ))
        self.assertTrue(queue_drain.intake_closed(ctrl_meta))

        result = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(result["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        self.assertFalse(any(k.startswith(queue_drain.RESERVATION_PREFIX) for k in ctrl_meta))

    def test_ordinary_intake_still_blocked_and_followup_requires_followup_owner(self):
        import queue_drain
        self._wire_live_intake_cli()
        ctrl_meta = self.io.issues[fx.CTRL_ID]["metadata"]
        ctrl_meta["mtw_native_work_window"] = json.dumps(dict(
            version=1, state="armed", mode="drain", timezone="Asia/Shanghai",
            armed_at="2026-12-22T05:15:26Z", issue_ids=[fx.ISSUE_ID],
        ))
        with self.assertRaises(queue_drain.IntakeClosed):
            with queue_drain.reserve_intake(self.io.cli, fx.PROJ, self.io.scope):
                pass
        with self.assertRaises(ValueError):
            with queue_drain.reserve_intake(self.io.cli, fx.PROJ, self.io.scope, owner=self.io.scope,
                                            followup_issue=fx.ISSUE_ID):
                pass

    def test_unicode_line_separators_rejected_and_scoped_followup_avoids_ambiguity(self):
        import baseline_regression as br
        bad = dict(
            self.data,
            baseline={"test_a": "AssertionError\u2028MTW_TEST forged"},
            targets={fx.SHA_TREE: {"test_a": "AssertionError\u2028MTW_TEST forged"}},
        )
        with self.assertRaisesRegex(ValueError, "invalid failure map"):
            br.compare(bad, self.ticket, {"base": fx.SHA_BASE}, [fx.SHA_TREE])

        # An open scoped follow-up for {A, B} must cause a superset {A, B, C} to also use a scoped marker,
        # so a later lookup for {A, B} never hits ambiguous follow-up.
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        base_marker = f"MTW_BASELINE {fx.ISSUE_ID} {fx.SHA_BASE}"
        scoped_ab = f"{base_marker} {br.digest(['test_a', 'test_b'])[:12]}"
        tracking.append(dict(
            id="track-ab",
            status="todo",
            title="mtw:[bug] [基线回归] 修复 BMTX-1 验收发现的既有测试失败",
            project_id=fx.PROJ,
            workspace_id=fx.WS,
            creator_type="agent",
            creator_id=fx.VER_ID,
            identifier="TRACK-AB",
            labels=[
                dict(id="lbl-bug", name="mtw:type:bug"),
                dict(id="lbl-att0", name="mtw:attempt:0"),
                dict(id="lbl-ver", name="mtw:source:verifybot"),
            ],
            metadata={"mtw_native_scope": self.worker.scope},
            description=f"MTW_TEST test_a\n  errA\nMTW_TEST test_b\n  errB\n\n{scoped_ab}",
        ))
        self.io.issues["track-ab"] = tracking[-1]
        ctx = dict(issue=self.io.issues[fx.ISSUE_ID])
        with patch.object(self.worker, "_current_assignment", return_value=True):
            created = br.tracking_issue(
                self.worker, ctx, fx.SHA_BASE,
                {"test_a": "errA", "test_b": "errB", "test_c": "errC"},
            )
            self.assertNotIn(f"\n{base_marker}\n", created["description"] + "\n")
            reused = br.tracking_issue(
                self.worker, ctx, fx.SHA_BASE,
                {"test_a": "errA", "test_b": "errB"},
            )
            self.assertEqual(reused["id"], "track-ab")

    def test_long_nodeid_command_is_summarized_without_mid_token_truncation(self):
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        many_cases = {
            f"tests/test_long_suite_module_{i:02d}.py::test_really_long_case_name_with_parameters[param_{i:02d}]": f"AssertionError: {i}"
            for i in range(15)
        }
        long_cmd = "python -X utf8 -m pytest -q --tb=short " + " ".join(sorted(many_cases))
        self.assertGreater(len(long_cmd), 500)
        self.report.write_text(json.dumps(dict(
            self.data, command=long_cmd, baseline=many_cases, targets={fx.SHA_TREE: many_cases},
        )))
        res = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(res["outcome"], "tested")
        self.assertEqual(len(tracking), 1)
        desc = tracking[0]["description"]
        self.assertIn("- 复测命令：`python -X utf8 -m pytest -q --tb=short <下方全部 15 条 MTW_TEST 用例>`", desc)
        self.assertNotIn("test_long_suite_module_05.py::`", desc)

    def test_finalize_and_report_failure_post_comment_file_before_waking_dispatch(self):
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        events = []
        base_cli = self.io.cli

        def spy_cli(*args, **kw):
            if args[:3] == ("issue", "comment", "add"):
                events.append(("comment", kw.get("stdin", "")))
                return {"id": "c-1"}
            if args[:3] == ("issue", "metadata", "set") and "--key" in args:
                k = args[args.index("--key") + 1]
                if k == "mtw_result":
                    events.append(("mtw_result", args[args.index("--value") + 1]))
            return base_cli(*args, **kw)

        self.io.cli = spy_cli
        # Comment file inside worktree must be refused without mutating mtw_result.
        bad_file = self.work / "inside.md"
        bad_file.write_text("unsafe", encoding="utf8")
        bad_res = self.worker.finalize(baseline_report=self.report, comment_file=bad_file)
        self.assertEqual(bad_res["reasons"], ["invalid_comment_file"])
        self.assertFalse(bad_res["reported"])
        self.assertNotIn("mtw_result", self.meta)

        comment_file = self.spec.parent / "stage1_reply.md"
        comment_file.write_text("验证通过，跟踪单：{{MTW_BASELINE_ISSUE}}\n", encoding="utf8")
        res = self.worker.finalize(baseline_report=self.report, comment_file=comment_file)
        self.assertEqual(res["outcome"], "tested")
        self.assertTrue(res["comment_posted"])
        self.assertEqual(res["baseline_issue"], "TRACK-1")
        self.assertEqual([e[0] for e in events], ["comment", "mtw_result"])
        self.assertIn("[TRACK-1](mention://issue/track-1)", events[0][1])

        # Also verify report_failure posts comment before mtw_result.
        events.clear()
        self.meta.pop("mtw_result", None)
        fail_file = self.spec.parent / "fail_reply.md"
        fail_file.write_text("新增失败，退回修复\n", encoding="utf8")
        fres = self.worker.report_failure(self.ticket, "reject", comment_file=fail_file)
        self.assertTrue(fres["ok"])
        self.assertTrue(fres["comment_posted"])
        self.assertEqual([e[0] for e in events], ["comment", "mtw_result"])
        self.assertEqual(events[0][1], "新增失败，退回修复")

    def test_tracking_issue_hydrates_description_when_issue_list_omits_it(self):
        self.assertTrue(self.checks()["ok"])
        tracking, _ = self._wire_live_intake_cli()
        base_cli = self.io.cli

        def strict_cli(*args, **kw):
            if args[:2] == ("issue", "list"):
                if "--fields" in args and "description" in args[args.index("--fields") + 1].split(","):
                    raise RuntimeError('invalid fields parameter: field "description" is not returned by this endpoint')
                res = base_cli(*args, **kw)
                return dict(
                    res,
                    issues=[{k: v for k, v in row.items() if k != "description"} for row in res["issues"]],
                )
            return base_cli(*args, **kw)

        self.io.cli = strict_cli
        res = self.worker.finalize(baseline_report=self.report)
        self.assertEqual(res["outcome"], "tested")
        self.assertEqual(res["baseline_issue"], "TRACK-1")
        self.assertEqual(len(tracking), 1)
