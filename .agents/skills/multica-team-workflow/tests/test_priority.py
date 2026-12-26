"""Contract tests for ticket priority support across intake, handoff, dispatch, and instructions."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import baseline_regression as baseline
import dispatch_runtime
import finding_intake
import generalbot
import instructions
import intake_handoff
import issue_intake
import native_contract as contract
import native_dispatch as nd
import worker_context
import test_native_dispatch as nd_fx
import test_native_verify as verify_fx
import test_unified_intake as ui_fx


class PriorityContractTests(unittest.TestCase):
    def test_defaults_and_normalization_by_kind(self):
        self.assertEqual(contract.default_issue_priority("feature"), "high")
        self.assertEqual(contract.default_issue_priority("mtw:type:feature"), "high")
        self.assertEqual(contract.default_issue_priority("bug"), "medium")
        self.assertEqual(contract.default_issue_priority("opt"), "low")
        self.assertEqual(contract.default_issue_priority("refactor"), "low")
        self.assertEqual(contract.default_issue_priority("mtw:type:optimization"), "low")
        self.assertEqual(contract.default_issue_priority("ci"), "urgent")
        self.assertEqual(contract.default_issue_priority("ci-repair"), "urgent")
        self.assertEqual(contract.default_issue_priority("catalog"), "high")
        self.assertEqual(contract.default_issue_priority("testcase"), "medium")
        self.assertEqual(contract.default_issue_priority("explore"), "medium")

        # Native values (case-insensitive)
        for val in ("urgent", "HIGH", "Medium", "low", "none"):
            self.assertEqual(contract.normalize_issue_priority(val, kind="bug"), val.lower())

        # P0-P3 shorthand: incident severity for bug/feature vs module importance for testcase/catalog/explore/opt
        self.assertEqual(contract.normalize_issue_priority("P0", kind="bug"), "urgent")
        self.assertEqual(contract.normalize_issue_priority("P1", kind="bug"), "high")
        self.assertEqual(contract.normalize_issue_priority("P2", kind="bug"), "medium")
        self.assertEqual(contract.normalize_issue_priority("P3", kind="bug"), "low")
        self.assertEqual(contract.normalize_issue_priority("P0", kind="feature"), "urgent")
        self.assertEqual(contract.normalize_issue_priority("P0", kind="testcase"), "high")
        self.assertEqual(contract.normalize_issue_priority("P1", kind="testcase"), "medium")
        self.assertEqual(contract.normalize_issue_priority("P2", kind="testcase"), "low")
        self.assertEqual(contract.normalize_issue_priority("P0", kind="catalog"), "high")
        self.assertEqual(contract.normalize_issue_priority("P0", kind="explore"), "high")
        self.assertEqual(contract.normalize_issue_priority("P0", kind="opt"), "high")
        self.assertEqual(contract.normalize_issue_priority("P1", kind="opt"), "medium")
        self.assertEqual(contract.normalize_issue_priority("P2", kind="opt"), "low")

        # Resolve falls back to kind defaults when omitted
        self.assertEqual(contract.resolve_issue_priority(None, kind="feature"), "high")
        self.assertEqual(contract.resolve_issue_priority("", kind="bug"), "medium")
        self.assertEqual(contract.resolve_issue_priority(None, kind="opt"), "low")
        self.assertEqual(contract.resolve_issue_priority("urgent", kind="opt"), "urgent")

        for bad in ("P9", "critical", "highest", 1):
            with self.assertRaises(ValueError):
                contract.normalize_issue_priority(bad, kind="bug")
        with self.assertRaises(ValueError):
            contract.normalize_issue_priority("none", kind="bug", allow_none=False)

    def test_effective_priority_rank_and_dispatch_ordering(self):
        def make(label, prio=None, *, stage=None, extra_labels=(), title="mtw:[bug] test"):
            labs = [{"name": label}, *({"name": x} for x in extra_labels)]
            if stage:
                labs.append({"name": stage})
            row = {"labels": labs, "title": title}
            if prio is not None:
                row["priority"] = prio
            return row

        # Default (unprioritized) ranking: feature > ordinary bug > opt; regression bug > ordinary bug
        self.assertLess(
            dispatch_runtime.priority(make("mtw:type:feature")),
            dispatch_runtime.priority(make("mtw:type:bug")),
        )
        self.assertLess(
            dispatch_runtime.priority(make("mtw:type:bug", extra_labels=("mtw:regression",))),
            dispatch_runtime.priority(make("mtw:type:bug")),
        )
        self.assertLess(
            dispatch_runtime.priority(make("mtw:type:bug")),
            dispatch_runtime.priority(make("mtw:type:optimization")),
        )
        # Legacy testcase title [P0] tag fallback when native priority is unset
        self.assertLess(
            dispatch_runtime.priority(make("mtw:type:testcase", title="mtw:[testcase] [P0] auth")),
            dispatch_runtime.priority(make("mtw:type:testcase", title="mtw:[testcase] [P2] telemetry")),
        )

        # Explicit priority strictly drives cross-type ordering
        ordered = [
            make("mtw:type:bug", "urgent"),
            make("mtw:type:feature", "high"),
            make("mtw:type:bug", "high"),
            make("mtw:type:optimization", "high"),
            make("mtw:type:feature", "medium"),
            make("mtw:type:bug", "medium"),
            make("mtw:type:optimization", "medium"),
            make("mtw:type:feature", "low"),
            make("mtw:type:bug", "low"),
            make("mtw:type:optimization", "low"),
        ]
        ranks = [dispatch_runtime.priority(item) for item in ordered]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(len(set(ranks)), len(ranks))

        # In-flight stage items still drain ahead of new todo items, ordered by priority within each stage
        rev_urgent = make("mtw:type:bug", "urgent", stage="mtw:review:pending")
        rev_low = make("mtw:type:feature", "low", stage="mtw:review:pending")
        todo_urgent = make("mtw:type:bug", "urgent")
        self.assertLess(dispatch_runtime.priority(rev_urgent), dispatch_runtime.priority(rev_low))
        self.assertLess(dispatch_runtime.priority(rev_low), dispatch_runtime.priority(todo_urgent))


class IntakePriorityTests(unittest.TestCase):
    def test_issue_intake_defaults_explicit_and_cli_priority(self):
        calls = []

        def cli(*args, stdin=None):
            if args[:2] == ("issue", "create"):
                calls.append(args)
                return {
                    "id": f"i-{len(calls)}",
                    "title": args[args.index("--title") + 1],
                    "priority": args[args.index("--priority") + 1],
                }
            raise AssertionError(args)

        with patch.object(issue_intake, "reserve_intake") as reserve:
            reserve.return_value.__enter__.return_value = "nonce1"
            reserve.return_value.__exit__.return_value = False

            feat = issue_intake.create(cli, "proj", "scope", "mtw:[feature] 导出 CSV", "验收条件")
            bug_default = issue_intake.create(cli, "proj", "scope", "mtw:[bug] 按钮错位", "复现步骤")
            bug_urgent = issue_intake.create(cli, "proj", "scope", "mtw:[bug] 登录崩溃", "复现步骤", priority="urgent")
            opt_default = issue_intake.create(cli, "proj", "scope", "mtw:[opt] 删除死代码", "详情")
            opt_high = issue_intake.create(cli, "proj", "scope", "mtw:[opt] 解决首页 OOM", "详情", priority="high")
            refactor_default = issue_intake.create(cli, "proj", "scope", "mtw:[refactor] 精简逻辑", "详情")

            self.assertEqual(feat["priority"], "high")
            self.assertEqual(bug_default["priority"], "medium")
            self.assertEqual(bug_urgent["priority"], "urgent")
            self.assertEqual(opt_default["priority"], "low")
            self.assertEqual(opt_high["priority"], "high")
            self.assertEqual(refactor_default["priority"], "low")

            # Invalid priority fails fast BEFORE reserving CONTROL metadata
            reserve.reset_mock()
            with self.assertRaises(ValueError):
                issue_intake.create(cli, "proj", "scope", "mtw:[bug] x", "body", priority="invalid")
            reserve.assert_not_called()

        # CLI --priority flag passes through cleanly
        out = io.StringIO()
        with patch.object(issue_intake.multica_api, "cli", side_effect=cli), \
                patch.object(issue_intake, "reserve_intake") as reserve, \
                patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO("详细验收".encode("utf-8")))), \
                contextlib.redirect_stdout(out):
            reserve.return_value.__enter__.return_value = "nonce2"
            reserve.return_value.__exit__.return_value = False
            issue_intake.main([
                "--workspace-id", "ws-1", "--project", "proj", "--scope", "scope",
                "--title", "mtw:[opt] 核心查询提速 100x", "--priority", "high", "--description-stdin",
            ])
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["priority"], "high")

    def test_intake_handoff_preserves_and_overrides_priority_end_to_end(self):
        cfg = {"workspace": "ws-1", "project": "proj-1", "repository": "github.com/org/repo", "branch": "main"}
        scope = contract.scope_digest(cfg)
        cli = ui_fx.FakeCLI(scope=scope)
        cli.add_issue(
            "ctrl-1", title="mtw:[control] state", status="cancelled",
            labels=[contract.CONTROL_LABEL], desc=contract.control_description(scope),
            meta={"mtw_native_scope": scope, "mtw_dispatcher_id": "dispatch-1"},
        )
        qa_ticket = "100.abc.qa.qa-1"
        cli.add_issue(
            "qa-1", title="mtw:[explore] auth-login", status="in_progress", assignee="qa-1",
            labels=[contract.EXPLORE_LABEL],
            meta={
                "mtw_native_scope": scope,
                "mtw_ticket": qa_ticket,
                "mtw_native_claim": json.dumps({
                    "ticket": qa_ticket, "role": "qa", "agent": "qa-1",
                    "control_issue": "ctrl-1", "state": "assigned", "run_id": "run-qa-1",
                }),
            },
        )
        cli.runs["qa-1"].append({"id": "run-qa-1", "issue_id": "qa-1", "agent_id": "qa-1", "status": "running"})

        s_bug = intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="qa-1", ticket=qa_ticket, agent="qa-1",
            kind="bug", title="登录提交 500 崩溃", description="点击登录直接 500", priority="urgent",
        )
        s_opt = intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="qa-1", ticket=qa_ticket, agent="qa-1",
            kind="opt", title="消除登录重复请求", description="登录页重复拉取配置", priority="medium",
        )
        s_tc = intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="qa-1", ticket=qa_ticket, agent="qa-1",
            kind="testcase", title="补齐登录回归用例", description="补 E2E", priority="P0",
        )
        self.assertEqual(s_bug["item"]["priority"], "urgent")
        self.assertEqual(s_opt["item"]["priority"], "medium")
        self.assertEqual(s_tc["item"]["priority"], "high")

        intake_handoff.handoff_to_issuebot(
            cli, project="proj-1", scope=scope, issue_id="qa-1", ticket=qa_ticket, agent="qa-1", wake=False,
        )
        cli.runs["qa-1"][-1]["status"] = "completed"
        issue_ticket = "200.def.issue.issue-1"
        sess = cli.issues["qa-1"]
        sess["status"] = "in_review"
        sess["assignee_id"] = "issue-1"
        sess["labels"].append({"id": cli.labels[contract.INTAKE_STAGE], "name": contract.INTAKE_STAGE})
        sess["metadata"]["mtw_ticket"] = issue_ticket
        sess["metadata"]["mtw_consumed"] = qa_ticket
        sess["metadata"]["mtw_native_claim"] = json.dumps({
            "ticket": issue_ticket, "role": "issue", "stage": contract.INTAKE_STAGE,
            "agent": "issue-1", "control_issue": "ctrl-1", "state": "assigned", "run_id": "run-iss-1",
        })
        cli.runs["qa-1"].append({"id": "run-iss-1", "issue_id": "qa-1", "agent_id": "issue-1", "status": "running"})

        inspected = intake_handoff.inspect_handoff(
            cli, project="proj-1", scope=scope, issue_id="qa-1", ticket=issue_ticket, agent="issue-1",
        )
        self.assertEqual([i["issue_priority"] for i in inspected["items"]], ["urgent", "medium", "high"])

        cli.caller_id = "issue-1"
        # 1) Omitting priority inherits staged draft priority automatically from --source-issue
        c_bug = intake_handoff.submit_as_issuebot(
            cli, project="proj-1", scope=scope, kind="bug",
            title=inspected["items"][0]["title"], body=inspected["items"][0]["body"],
            agent="issue-1", source_issue="qa-1", source_ticket=issue_ticket,
        )
        self.assertEqual(c_bug["priority"], "urgent")
        self.assertEqual(cli.issues[c_bug["id"]]["priority"], "urgent")

        # 2) Explicit priority overrides staged draft priority
        c_opt = intake_handoff.submit_as_issuebot(
            cli, project="proj-1", scope=scope, kind="opt",
            title=inspected["items"][1]["title"], body=inspected["items"][1]["body"],
            agent="issue-1", source_issue="qa-1", source_ticket=issue_ticket, priority="high",
        )
        self.assertEqual(c_opt["priority"], "high")
        self.assertEqual(cli.issues[c_opt["id"]]["priority"], "high")

        # 3) P0 testcase draft inherits high
        c_tc = intake_handoff.submit_as_issuebot(
            cli, project="proj-1", scope=scope, kind="testcase",
            title=inspected["items"][2]["title"], body=inspected["items"][2]["body"],
            agent="issue-1", source_issue="qa-1", source_ticket=issue_ticket,
        )
        self.assertEqual(c_tc["priority"], "high")
        self.assertEqual(cli.issues[c_tc["id"]]["priority"], "high")

    def test_finding_intake_and_baseline_regression_set_native_priority(self):
        # finding_intake: explicit & defaults
        import test_finding_intake as fi_fx
        server = fi_fx.Server()
        token = finding_intake.scan(server.client("qa"), "p")["snapshot"]
        res = finding_intake.submit(
            server.client("qa"), "p", "s", "ctrl", "qa", token,
            "支付失败", "steps", kind="bug", priority="urgent",
        )
        self.assertEqual(res["status"], "created")
        create_cmd = next(c for c in server.calls if c[:2] == ("issue", "create"))
        self.assertEqual(create_cmd[create_cmd.index("--priority") + 1], "urgent")

        server2 = fi_fx.Server()
        token2 = finding_intake.scan(server2.client("qa"), "p")["snapshot"]
        res2 = finding_intake.submit(
            server2.client("qa"), "p", "s", "ctrl", "qa", token2,
            "删死代码", "steps", kind="opt",
        )
        self.assertEqual(res2["status"], "created")
        create_cmd2 = next(c for c in server2.calls if c[:2] == ("issue", "create"))
        self.assertEqual(create_cmd2[create_cmd2.index("--priority") + 1], "low")

        # baseline_regression: auto-created [基线回归] bug gets high priority
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "work"
            work.mkdir()
            io_v = verify_fx.FakeVerifyIO(work)
            seed = verify_fx.NativeVerifyTests()
            ticket = "500.n5.verify." + verify_fx.VER_ID
            _, meta = seed._seed_issue(io_v, stage="mtw:verify:stage-1", ticket=ticket)
            meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id="run"))
            io_v.runs[verify_fx.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify_fx.VER_ID))
            worker = seed._make_verifier(io_v)
            worker.runtime_home = root
            spec = root / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            self.assertEqual(worker.preflight(auto_report=True)["outcome"], "ready")
            self.assertTrue(worker.run_checks(checks_file=spec, evidence_dir=root / "logs")["ok"])

            import test_baseline_regression as br_fx
            helper = br_fx.BaselineRegression()
            helper.io = io_v
            tracking, _ = helper._wire_live_intake_cli()
            with patch.object(baseline, "reserve_intake", return_value=contextlib.nullcontext("a" * 32)):
                row = baseline.tracking_issue(
                    worker, worker._load_context(), verify_fx.SHA_BASE,
                    {"tests/test_x.py::test_a": "AssertionError"},
                )
            self.assertEqual(row["priority"], "high")
            self.assertEqual(tracking[0]["priority"], "high")


class DispatchPriorityExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()

    def _run_dev(self, io):
        runner = nd.NativeDispatcher(io.config, mode="dev", io=io)
        runner.runtime_home = self.home
        return runner.run()

    def test_issue_list_fields_always_include_priority(self):
        self.assertIn("priority", nd.ISSUE_LIST_FIELDS.split(","))

    def _limit_role(self, cfg, io, role, limit=1):
        for entry in cfg["pools"][role]:
            entry["max_concurrent_tasks"] = limit
        for agent in io.agents:
            if agent["id"] == f"agent-{role}":
                agent["max_concurrent_tasks"] = limit
                agent["instructions"] = agent["instructions"].replace(
                    "MTW_NATIVE_CONCURRENCY 3", f"MTW_NATIVE_CONCURRENCY {limit}"
                )

    def test_dev_queue_strictly_dispatches_highest_priority_first(self):
        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        self._limit_role(cfg, io, "dev", 1)
        scope = io.scope

        # Add in REVERSE priority order (oldest = lowest priority, newest = highest priority)
        specs = [
            ("opt-low", "low", "mtw:type:optimization", "2026-12-18T01:00:00Z"),
            ("bug-low", "low", "mtw:type:bug", "2026-12-18T02:00:00Z"),
            ("opt-med", "medium", "mtw:type:optimization", "2026-12-18T03:00:00Z"),
            ("bug-med", "medium", "mtw:type:bug", "2026-12-18T04:00:00Z"),
            ("opt-high", "high", "mtw:type:optimization", "2026-12-18T05:00:00Z"),
            ("bug-high", "high", "mtw:type:bug", "2026-12-18T06:00:00Z"),
            ("feat-high", "high", "mtw:type:feature", "2026-12-18T07:00:00Z"),
            ("bug-urgent", "urgent", "mtw:type:bug", "2026-12-18T08:00:00Z"),
        ]
        for iid, prio, tlabel, ts in specs:
            row = io.add_issue(
                iid, status="backlog", priority=prio, creator_id="agent-issue",
                labels=(tlabel, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                metadata={"mtw_native_scope": scope},
                title=f"mtw:[{tlabel.split(':')[-1]}] {iid}",
            )
            row["created_at"] = ts

        dispatched_order = []
        for _ in specs:
            report = self._run_dev(io)
            self.assertEqual(report["dispatched"], 1)
            picked = next(
                iid for iid, _, _, _ in specs
                if io.issues[iid]["assignee_id"] == "agent-dev"
            )
            dispatched_order.append(picked)
            # Mark done so the next pass picks the next highest-priority ticket
            io.issues[picked]["status"] = "done"
            io.issues[picked]["assignee_id"] = None
            for run in io.runs[picked]:
                run["status"] = "completed"

        self.assertEqual(
            dispatched_order,
            ["bug-urgent", "feat-high", "bug-high", "opt-high", "bug-med", "opt-med", "bug-low", "opt-low"],
        )

    def _dev_bug(self, io, iid, priority, hour):
        item = io.add_issue(
            iid, status="backlog", priority=priority, creator_id="agent-issue",
            labels=("mtw:type:bug", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"),
            metadata={"mtw_native_scope": io.scope},
        )
        item["created_at"] = f"2026-12-18T{hour:02d}:00:00Z"
        return item

    def _dispatch_one_dev(self, io):
        self.assertEqual(self._run_dev(io)["dispatched"], 1)
        picked, = [i for i in io.issues.values() if i["assignee_id"] == "agent-dev"]
        picked.update(status="done", assignee_id=None)
        for run in io.runs[picked["id"]]:
            run["status"] = "completed"
        return picked["id"]

    def test_ineligible_old_dev_does_not_give_new_low_a_fair_turn(self):
        for blocker in ("absent", "backoff", "no_matching_worker"):
            with self.subTest(blocker=blocker):
                cfg = nd_fx.make_config()
                io = nd_fx.FakeIO(cfg)
                self._limit_role(cfg, io, "dev")
                control = io.issues[cfg["control_issue"]]["metadata"]
                if blocker != "absent":
                    meta = self._dev_bug(io, "old-low", "low", 0)["metadata"]
                    if blocker == "backoff":
                        meta["mtw_native_retry_until"] = str(int(io.now().timestamp()) + 600)
                    else:
                        meta["mtw_issue_workspace"] = json.dumps({"root": "unavailable-root"})

                counts = []
                for hour in range(1, 9):
                    self._dev_bug(io, f"urgent-{hour}", "urgent", hour)
                    self.assertEqual(self._dispatch_one_dev(io), f"urgent-{hour}")
                    counts.append(json.loads(control["mtw_native_health"])["dev_bypasses"])
                self._dev_bug(io, "fresh-low", "low", 9)
                self._dev_bug(io, "urgent-9", "urgent", 10)
                self.assertEqual(self._dispatch_one_dev(io), "urgent-9")
                self.assertEqual(counts, [0] * 8)
                self.assertEqual(json.loads(control["mtw_native_health"])["dev_bypasses"], 1)

    def test_dev_single_slot_bounds_wait_under_continuous_urgent_arrivals(self):
        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        self._limit_role(cfg, io, "dev")
        self._dev_bug(io, "old-low", "low", 0)
        order = []
        for hour in range(1, 14):
            if hour <= 12:
                self._dev_bug(io, f"urgent-{hour}", "urgent", hour)
            order.append(self._dispatch_one_dev(io))

        expected = [f"urgent-{hour}" for hour in range(1, 13)]
        expected.insert(8, "old-low")
        self.assertEqual(order, expected)

    def test_dev_fair_turn_keeps_review_first_skips_backoff_and_resumes_priority(self):
        cfg, io, template = nd_fx.NativeDispatchTests()._finished_dev()
        candidate = template["metadata"]["mtw_candidate"]
        del io.issues["feature"]
        self._limit_role(cfg, io, "dev", 2)
        control = io.issues[cfg["control_issue"]]["metadata"]
        control["mtw_native_health"] = json.dumps({"dev_bypasses": 8})
        retry = self._dev_bug(io, "retry", "low", 0)
        retry["metadata"]["mtw_native_retry_until"] = str(int(io.now().timestamp()) + 600)
        self._dev_bug(io, "b", "low", 1)
        self._dev_bug(io, "a", "low", 1)
        self._dev_bug(io, "urgent", "urgent", 2)
        io.add_issue(
            "review", status="in_review", priority="low", creator_id="agent-issue",
            labels=("mtw:type:bug", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:review:pending"),
            metadata={"mtw_native_scope": io.scope, "mtw_candidate": candidate},
        )

        report = self._run_dev(io)
        claims = [a["issue"] for a in report["actions"] if a["kind"] == "dispatched"]
        self.assertEqual(claims, ["REVIEW", "A", "URGENT"])
        self.assertEqual(json.loads(control["mtw_native_health"])["dev_bypasses"], 1)

    def test_dev_idle_pass_does_not_spend_a_turn_or_transfer_it_to_a_new_queue(self):
        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        control = io.issues[cfg["control_issue"]]["metadata"]
        control["mtw_native_health"] = json.dumps({"dev_bypasses": 8})
        waiting = self._dev_bug(io, "waiting", "low", 0)
        waiting["metadata"]["mtw_native_retry_until"] = str(int(io.now().timestamp()) + 600)
        self.assertEqual(self._run_dev(io)["dispatched"], 0)
        self.assertEqual(json.loads(control["mtw_native_health"])["dev_bypasses"], 8)

        waiting["status"] = "cancelled"
        self.assertEqual(self._run_dev(io)["dispatched"], 0)
        self.assertEqual(json.loads(control["mtw_native_health"])["dev_bypasses"], 0)

    def test_unprioritized_feature_beats_ordinary_bug_and_opt(self):
        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        self._limit_role(cfg, io, "dev", 1)
        scope = io.scope
        # All have priority="none" (legacy / unspecified); opt is oldest, feature is newest
        for iid, tlabel, ts in (
            ("opt-1", "mtw:type:optimization", "2026-12-18T01:00:00Z"),
            ("bug-1", "mtw:type:bug", "2026-12-18T02:00:00Z"),
            ("feat-1", "mtw:type:feature", "2026-12-18T03:00:00Z"),
        ):
            row = io.add_issue(
                iid, status="backlog", priority="none", creator_id="agent-issue",
                labels=(tlabel, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                metadata={"mtw_native_scope": scope},
            )
            row["created_at"] = ts

        self._run_dev(io)
        self.assertEqual(io.issues["feat-1"]["assignee_id"], "agent-dev")
        self.assertIsNone(io.issues["bug-1"]["assignee_id"])
        self.assertIsNone(io.issues["opt-1"]["assignee_id"])

    def test_review_stage_and_overlap_map_prioritize_urgent_over_older_low(self):
        cfg, io, template_issue = nd_fx.NativeDispatchTests()._finished_dev()
        cand = template_issue["metadata"]["mtw_candidate"]
        del io.issues["feature"]
        self._limit_role(cfg, io, "review", 1)
        # Older low-priority item and newer urgent item touching the SAME file
        low_item = io.add_issue(
            "rev-low", status="in_review", priority="low", creator_id="agent-issue",
            labels=("mtw:type:opt", "mtw:type:optimization", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:review:pending"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_candidate": cand,
                "mtw_candidate_files": json.dumps({"candidate": cand, "files": ["app/core.py"]}),
            },
        )
        low_item["labels"] = [
            {"id": f"lbl-{n}", "name": n}
            for n in ("mtw:type:optimization", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:review:pending")
        ]
        low_item["created_at"] = "2026-12-18T01:00:00Z"
        low_item["updated_at"] = io.now().isoformat()

        urgent_item = io.add_issue(
            "rev-urgent", status="in_review", priority="urgent", creator_id="agent-issue",
            labels=("mtw:type:bug", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:review:pending"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_candidate": cand,
                "mtw_candidate_files": json.dumps({"candidate": cand, "files": ["app/core.py"]}),
            },
        )
        urgent_item["created_at"] = "2026-12-18T09:00:00Z"
        urgent_item["updated_at"] = io.now().isoformat()

        # overlap_map lets unassigned urgent item own the file ahead of older unassigned low item
        blocked = dispatch_runtime.overlap_map([low_item, urgent_item], io.now())
        self.assertIn("rev-low", blocked)
        self.assertNotIn("rev-urgent", blocked)

        # If low item is ALREADY actively assigned, urgent item still waits rather than racing it
        low_item["assignee_id"] = "agent-review"
        blocked_active = dispatch_runtime.overlap_map([low_item, urgent_item], io.now())
        self.assertIn("rev-urgent", blocked_active)
        self.assertNotIn("rev-low", blocked_active)

        # Reset unassigned and verify dispatcher sends urgent_item to Reviewbot first
        low_item["assignee_id"] = None
        report = self._run_dev(io)
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(io.issues["rev-urgent"]["assignee_id"], "agent-review")
        self.assertIsNone(io.issues["rev-low"]["assignee_id"])

    def test_issuebot_last_slot_compares_testcase_and_qa_drafts(self):
        for tc_priority, qa_priority, winner in (
            ("low", "urgent", "qa"), ("urgent", "low", "tc"), ("medium", "medium", "tc"),
        ):
            with self.subTest(tc=tc_priority, qa=qa_priority):
                disp, cli, cfg = ui_fx.UnifiedTwoStepDispatchAndVerifyTest()._make_dispatcher("dev")
                disp._pool_status["issue"][0]["limit"] = 1
                for source, prio, labels in (
                    ("tc", tc_priority, [contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"]),
                    ("qa", qa_priority, [contract.EXPLORE_LABEL]),
                ):
                    reqs = {"version": 1, "ticket": "t1", "source": "testcasebot" if source == "tc" else "qabot",
                            "items": [{"id": "d1", "kind": "bug", "title": "mtw:[bug] crash",
                                       "priority": prio, "body": "details"}]}
                    cli.add_issue(source, title="mtw:[testcase] suite" if source == "tc" else "mtw:[explore] session",
                                  status="in_review", priority="low", creator_id="issue-1",
                                  labels=[*labels, contract.INTAKE_STAGE],
                                  meta={"mtw_native_scope": cfg["native_scope"], "mtw_intake_requests": json.dumps(reqs)})
                disp._run_dev_lane(list(cli.issues.values()))
                self.assertEqual([i for i in ("qa", "tc") if cli.issues[i]["assignee_id"] == "issue-1"], [winner])
                self.assertEqual(disp.report["dispatched"], 1)

    def test_explore_pending_intake_and_qa_sessions_respect_native_priority(self):
        helper = ui_fx.UnifiedTwoStepDispatchAndVerifyTest()
        disp, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]
        disp._pool_status["issue"][0]["limit"] = 1
        disp._pool_status["qa"][0]["limit"] = 1

        # 1) pending_intake: older low carrier vs newer session staging an urgent bug
        c_low = cli.add_issue(
            "intake-low", title="mtw:[explore] intake:low", status="in_review", priority="low",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            meta={
                "mtw_native_scope": scope,
                "mtw_intake_requests": json.dumps({
                    "version": 1, "ticket": "t1", "source": "qabot",
                    "items": [{"id": "d1", "kind": "opt", "title": "mtw:[opt] cleanup", "priority": "low", "body": "x"}],
                }),
            },
        )
        c_low["created_at"] = "2026-12-24T01:00:00Z"
        c_urgent = cli.add_issue(
            "intake-urgent", title="mtw:[explore] auth", status="in_review", priority="medium",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            meta={
                "mtw_native_scope": scope,
                "mtw_intake_requests": json.dumps({
                    "version": 1, "ticket": "t2", "source": "qabot",
                    "items": [{"id": "d2", "kind": "bug", "title": "mtw:[bug] crash", "priority": "urgent", "body": "x"}],
                }),
            },
        )
        c_urgent["created_at"] = "2026-12-24T09:00:00Z"

        # 2) QA unassigned_todo: older P0 high session vs newer native urgent session
        q_high = cli.add_issue(
            "qa-high", title="mtw:[explore] checkout", status="todo", priority="high",
            labels=[contract.EXPLORE_LABEL],
            desc=f"MTW_QA_SESSION {scope} n1\n- **模块优先级**：P0（核心重要模块）",
            meta={"mtw_native_scope": scope},
        )
        q_high["created_at"] = "2026-12-24T01:00:00Z"
        q_urgent = cli.add_issue(
            "qa-urgent", title="mtw:[explore] hotfix-verify", status="todo", priority="urgent",
            labels=[contract.EXPLORE_LABEL],
            desc=f"MTW_QA_SESSION {scope} n2\n- **模块优先级**：P2（次要边缘模块）",
            meta={"mtw_native_scope": scope},
        )
        q_urgent["created_at"] = "2026-12-24T09:00:00Z"

        items = [c_low, c_urgent, q_high, q_urgent]
        disp._settle_and_dispatch_explore_items(items, items, creation_clear=True, pending=None)
        self.assertEqual(cli.issues["intake-urgent"]["assignee_id"], "issue-1")
        self.assertIsNone(cli.issues["intake-low"]["assignee_id"])
        self.assertEqual(cli.issues["qa-urgent"]["assignee_id"], "qa-1")
        self.assertIsNone(cli.issues["qa-high"]["assignee_id"])

    def test_ci_repair_and_explore_carrier_create_with_priority(self):
        # Explorebot carrier priority inherits highest draft priority (P0 -> high)
        helper = ui_fx.UnifiedTwoStepDispatchAndVerifyTest()
        exp, cli, _ = helper._make_dispatcher("qa")
        tip = "a" * 40
        exp._gh_branch_tip = lambda: tip
        exp._probe_catalog_summary = lambda _tip: {"status": "behind", "head": "b" * 40, "path": ".mtw/features/index.json"}
        exp._probe_testcase_targets = lambda _tip, _sum: []
        exp._select_next_qa_target = lambda _tip, _all: None
        exp._run_qa_lane(list(cli.issues.values()))
        carrier = next(i for i in cli.issues.values() if i["metadata"].get("mtw_intake_origin") == "explorebot")
        self.assertEqual(carrier["priority"], "high")

        # CI repair issue created with priority=urgent
        cfg, io = nd_fx.NativeDispatchTests()._failed_branch_ci()
        d = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1")
        d.runtime_home = self.home
        report = d.run()
        ci_issue = io.issues[report["ci"]["created_issue"]]
        self.assertEqual(ci_issue["priority"], "urgent")

    def test_worker_context_generalbot_and_instructions_surface_priority(self):
        # 1) worker_context exposes priority
        cfg = nd_fx.make_config()
        io = nd_fx.FakeIO(cfg)
        item = io.add_issue(
            "feat-p", status="todo", priority="high", creator_id="agent-issue",
            labels=("mtw:type:feature", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"),
            metadata={"mtw_native_scope": io.scope},
            title="mtw:[feature] Support CSV export",
        )
        self._run_dev(io)
        item["workspace_id"] = cfg["workspace"]
        ctx = worker_context.context(
            io.cli,
            SimpleNamespace(
                issue="feat-p", project=cfg["project"], workspace=cfg["workspace"],
                scope=io.scope, agent="agent-dev", role="dev",
            ),
        )
        self.assertEqual(ctx["priority"], "high")

        # 2) generalbot FIELDS includes priority
        self.assertIn("priority", generalbot.FIELDS.split(","))

        # 3) Instructions include priority rules for Issuebot, QAbot, Testcasebot
        issue_inst = instructions.template("multica-issuebot-intake")
        for token in ("--priority", "feature", "默认 `high`", "bug", "urgent", "opt"):
            self.assertIn(token, issue_inst)
        qa_inst = instructions.template("multica-qabot-runner")
        for token in ("--priority urgent|high|medium|low", "`bug`", "`opt`"):
            self.assertIn(token, qa_inst)
        tc_inst = instructions.template("multica-testbot-suite")
        self.assertIn("--priority urgent|high|medium|low", tc_inst)


if __name__ == "__main__":
    unittest.main()
