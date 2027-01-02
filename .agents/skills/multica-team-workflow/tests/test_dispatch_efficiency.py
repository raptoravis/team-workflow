import json
from contextlib import chdir
import subprocess
from datetime import timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fixtures
import test_native_verify as verify
import test_qa_paths as qa
from native_autopilots import dispatch_history
from native_dispatch import NativeDispatcher
from native_contract import DISPATCH_TRIGGERS
import dispatch_entry
import worker_context
import publisher_plan


class DispatchRegression(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.io = fixtures.FakeIO(fixtures.make_config())

    def bug(self):
        self.io.add_issue("bug", labels=("mtw:type:bug", fixtures.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                          metadata={"mtw_native_scope": self.io.scope})

    def dispatch(self, mode="dev", task=None, limit=None):
        runner = NativeDispatcher(self.io.config, mode=mode, io=self.io, task_id=task)
        runner.runtime_home = self.home
        if limit:
            runner.write_limit = limit
        return runner.run()

    def test_invalid_trigger_never_writes(self):
        self.bug()
        row = self.io.ap_runs["ap-dev"][0]
        row.update(task_id="task", created_at=self.io.now().isoformat())
        for task in ("wrong", "task"):
            self.assertEqual(self.dispatch(task=task)["exit_reason"], "invalid_trigger")
        row["status"] = "running"
        self.io.ap_runs["ap-dev"].append(dict(row, id="duplicate"))
        self.assertEqual(self.dispatch(task="task")["exit_reason"], "invalid_trigger")
        self.assertFalse(any(c[:2] in (("issue", "metadata"), ("issue", "assign")) for c in self.io.calls))

    def test_direct_route_matches_only_the_current_task(self):
        state = dict(self.io.config, embedded=self.io.config, autopilot_id="ap-dev", qa_autopilot_id="ap-qa", qa_handoff_autopilot_id="ap-qa_handoff",
                     agents=[dict(agent_id="dispatch", agent_name="test", role="Dispatchbot")],
                     bindings=dict(test="rt"))
        self.io.config["dispatcher_agent"] = "dispatch"
        env = dict(MULTICA_TASK_ID="task", MULTICA_AGENT_ID="dispatch", MULTICA_WORKSPACE_ID=state["workspace"])
        self.io.ap_runs["ap-dev"][0].update(status="running", task_id="task", source="manual")
        def cli(*args):
            if args[:2] == ("agent", "tasks"):
                return [dict(id="task", status="running", runtime_id="rt", agent_id="dispatch",
                             kind="autopilot", workspace_id=state["workspace"], autopilot_run_id="aprun-dev-1")]
            return self.io.cli(*args)
        self.assertEqual(dispatch_entry.route(state, env, cli), [DISPATCH_TRIGGERS["dev"], self.io.scope])
        self.io.ap_runs["ap-dev"][0]["status"] = "completed"
        with self.assertRaises(ValueError):
            dispatch_entry.route(state, env, cli)

    def test_idle_pass_does_not_read_worker_histories(self):
        self.dispatch()
        self.assertFalse(any(c[0] in ("agent", "runtime") for c in self.io.calls))

    def test_worker_occupancy_respects_page_cursor_and_rejects_cycles(self):
        runner = NativeDispatcher(self.io.config, mode="dev", io=self.io)
        active = {"id": "live", "status": "running"}
        first = {"tasks": [{"id": "old", "status": "completed", "created_at": "2020-01-01T00:00:00Z"}],
                 "next_cursor": "next", "has_more": True}
        with patch.object(self.io, "cli", side_effect=[first, {"tasks": [active], "has_more": False}]) as cli:
            self.assertEqual(runner._agent_active_tasks("agent"), [active])
            self.assertEqual(cli.call_args.args[-2:], ("--before", "next"))
        with patch.object(self.io, "cli", side_effect=[first, first]):
            with self.assertRaisesRegex(RuntimeError, "cursor"):
                runner._agent_active_tasks("agent")
        with patch.object(self.io, "cli", return_value=dict(first, tasks=[active])) as cli:
            self.assertFalse(runner._agent_idle("agent"))
            self.assertEqual(cli.call_count, 1)
        with patch.object(self.io, "cli", return_value=first):
            self.assertFalse(runner._agent_idle("agent"))
        page = [dict(id=str(i), status="completed", created_at="date") for i in range(200)]
        with patch.object(self.io, "cli", side_effect=[page, [active]]) as cli:
            self.assertEqual(runner._agent_active_tasks("agent"), [active])
            self.assertEqual(cli.call_args.args[-2:], ("--before", "date|199"))

    def interrupt(self, mode):
        real = self.io.cli
        def fail(*args, **kwargs):
            if args[:2] == ("issue", "assign"):
                raise TimeoutError
            return real(*args, **kwargs)
        with patch.object(self.io, "cli", side_effect=fail), self.assertRaises(TimeoutError):
            self.dispatch(mode)
        self.io.now_dt += timedelta(minutes=4)

    def test_orphan_claim_recovered_without_replaying_ticket(self):
        for mode in ("dev", "qa"):
            with self.subTest(mode=mode):
                if mode == "dev":
                    self.bug()
                else:
                    self.io = qa.catalog([qa.path()])
                self.interrupt(mode)
                item = self.io.issues["bug"] if mode == "dev" else qa.sessions(self.io)[0]
                ticket = item["metadata"]["mtw_ticket"]
                if mode == "dev":
                    for _ in range(2):
                        self.assertEqual(self.dispatch(mode)["dispatched"], 0)
                    # Third absence read recovers the orphaned claim and immediately re-dispatches in the same pass.
                    self.assertEqual(self.dispatch(mode)["dispatched"], 1)
                    self.assertIn(ticket, item["metadata"]["mtw_native_superseded"])
                else:
                    for _ in range(3):
                        self.assertEqual(self.dispatch(mode)["dispatched"], 0)
                    self.assertEqual(item["status"], "todo")
                    self.assertEqual(self.dispatch(mode)["dispatched"], 1)
                self.assertNotEqual(item["metadata"]["mtw_ticket"], ticket)
                self.assertEqual(len(self.io.runs[item["id"]]), 1)
                if mode == "qa":
                    self.assertEqual(len(qa.sessions(self.io)), 1)
                    self.assertNotIn("mtw_native_qa_session", self.io.issues["ctrl-1"]["metadata"])

    def test_live_activity_queries_overlap_and_isolate_failures_before_dispatch(self):
        import threading
        import native_dispatch as nd

        self.bug()
        d = NativeDispatcher(self.io.config, mode="dev", io=self.io)
        d.runtime_home = self.home
        d._autopilots = {"dev": self.io.autopilots["ap-dev"]}
        d._inspect_pools()
        for iid in ("active", "outage"):
            ticket = f"100.{iid}.dev.agent-dev"
            claim = dict(ticket=ticket, role="dev", agent="agent-dev", run_id=iid, state="assigned")
            self.io.add_issue(iid, status="in_progress", assignee="agent-dev",
                              labels=("mtw:type:bug", fixtures.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                              metadata=dict(mtw_native_scope=self.io.scope, mtw_ticket=ticket,
                                            mtw_native_claim=json.dumps(claim)))
            self.io.runs[iid].append(dict(id=iid, agent_id="agent-dev", status="running"))
        barrier = threading.Barrier(2, timeout=5)
        reads = []
        original = d._issue_runs

        def read(iid, *, active=False):
            if iid != "bug":
                reads.append((iid, active))
                barrier.wait()
                if iid == "outage":
                    raise nd.IssueReadError("unavailable")
            return original(iid, active=active)

        with patch.object(nd.multica_api, "is_real_cli", return_value=True), \
                patch.object(d, "_issue_runs", side_effect=read):
            d._run_dev_lane(list(self.io.issues.values()))
        self.assertCountEqual(reads, [("active", True), ("outage", True)])
        self.assertEqual(d.report["dispatched"], 1)
        self.assertEqual(self.io.issues["bug"]["assignee_id"], "agent-dev")
        self.assertIn(dict(id="outage", reason="issue_io_unavailable"), d.report["blocked"])

    def test_claim_reads_overlap_but_history_and_ownership_are_checked_again_after_writes(self):
        import threading
        import native_dispatch as nd

        self.bug()
        d = NativeDispatcher(self.io.config, mode="dev", io=self.io)
        d.runtime_home = self.home
        d._autopilots = {"dev": self.io.autopilots["ap-dev"]}
        d._inspect_pools()
        item = self.io.cli("issue", "get", "bug")
        worker = d._pool_status["dev"][0]
        original = self.io.cli
        barrier = threading.Barrier(3, timeout=5)
        reads = []
        phase = "start"

        def trace(*args, **kwargs):
            nonlocal phase
            reply = original(*args, **kwargs)
            if args[:2] == ("issue", "update"):
                phase = "write"
            elif args[:2] == ("issue", "status"):
                phase = "prepared"
            elif args[:2] == ("issue", "assign"):
                phase = "assigned"
            elif phase in ("start", "prepared"):
                reads.append((phase, args))
                barrier.wait()
            return reply

        with patch.object(nd.multica_api, "is_real_cli", return_value=True), \
                patch.object(self.io, "cli", side_effect=trace):
            self.assertTrue(d._claim_and_assign(item, "dev", worker, target_status="in_progress"))
        self.assertCountEqual(reads, [(phase_name, args) for phase_name in ("start", "prepared") for args in (
            ("issue", "get", "ctrl-1"), ("issue", "get", "bug"), ("issue", "runs", "bug"))])
        self.assertEqual(len(self.io.runs["bug"]), 1)

    def test_untrusted_or_live_history_never_reserves_a_merge_slot(self):
        for change in ("running", "foreign_issue", "foreign_workspace", "duplicate", "missing_id"):
            with self.subTest(change=change):
                cfg, io = fixtures.NativeDispatchTests()._merge_ready()
                history = io.runs["bug-ci"]
                record = dict(id="older", agent_id="agent-verify", status="completed")
                history.append(record)
                if change == "running":
                    record["status"] = "running"
                elif change == "foreign_issue":
                    record["issue_id"] = "other"
                elif change == "foreign_workspace":
                    record["workspace_id"] = "other"
                elif change == "duplicate":
                    history.append(dict(record))
                else:
                    record.pop("id")
                dispatcher = NativeDispatcher(cfg, mode="dev", io=io)
                dispatcher.runtime_home = self.home
                self.assertEqual(dispatcher.run()["dispatched"], 0)
                self.assertNotIn(fixtures.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
                self.assertNotIn("mtw_native_claim", io.issues["bug-ci"]["metadata"])

    def test_unknown_run_never_reassigned(self):
        self.bug()
        self.interrupt("dev")
        self.io.runs["bug"].append(dict(id="late", status="completed", agent_id="agent-dev"))
        for _ in range(4):
            self.assertEqual(self.dispatch()["dispatched"], 0)
        self.assertEqual(self.io.issues["bug"]["status"], "in_progress")

    def test_budget_protects_existing_qa(self):
        self.io = qa.catalog([qa.path()])
        item = self.io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": self.io.scope})
        self.assertEqual(self.dispatch("qa", limit=4)["exit_reason"], "write_budget_reached")
        self.assertNotIn("mtw_ticket", item["metadata"])
        self.assertEqual(item["status"], "todo")

    def test_deploy_probe_gates_new_and_existing_qa(self):
        self.io = qa.catalog([qa.path()])
        self.io.config["qa_deploy_precheck"] = True
        item = self.io.add_issue("qa", labels=("mtw:type:qa-session",), metadata={"mtw_native_scope": self.io.scope})
        self.io.gh_responses[f"compare/{qa.SHA_BASE}...{qa.SHA_TIP}"] = dict(
            status="ahead", merge_base_commit=dict(sha=qa.SHA_BASE),
            files=[dict(status="modified", filename=".mtw/features/index.json"),
                   dict(status="modified", filename="backend/app.py")])
        with patch("testbot_deploy.deployment", return_value=dict(branch="dev", commit=qa.SHA_BASE)) as probe:
            self.assertEqual(self.dispatch("qa")["dispatched"], 0)
            probe.assert_called_once()
            self.assertFalse(qa.sessions(self.io))
        with patch("testbot_deploy.deployment", return_value=dict(branch="dev", commit=qa.SHA_TIP)):
            self.dispatch("qa")
            self.assertEqual(item["assignee_id"], "agent-qa")

    def test_catalog_only_tip_dispatches_new_todo_and_deployment_wait_without_deploy_run(self):
        for kind in ("new", "todo", "waiting"):
            with self.subTest(kind=kind):
                self.io = qa.catalog([qa.path()])
                self.io.config["qa_deploy_precheck"] = True
                if kind != "new":
                    meta = dict(mtw_native_scope=self.io.scope)
                    if kind == "waiting":
                        meta["mtw_native_wait"] = "deploy"
                    item = self.io.add_issue("qa", labels=("mtw:type:qa-session",), metadata=meta)
                self.io.gh_responses["commits/" + qa.SHA_BASE[:12]] = {"sha": qa.SHA_BASE}
                self.io.gh_responses[f"compare/{qa.SHA_BASE}...{qa.SHA_TIP}"] = dict(
                    status="ahead", merge_base_commit=dict(sha=qa.SHA_BASE),
                    files=[dict(status="modified", filename=".mtw/features/creator/part-generation.json")])
                with patch("testbot_deploy.deployment", return_value=dict(branch="dev", commit=qa.SHA_BASE[:12])):
                    report = self.dispatch("qa")
                self.assertFalse(report.get("deployment_wait"))
                self.assertFalse(any("actions/runs" in str(call) for call in self.io.gh_calls))
                if kind == "new":
                    item, = qa.sessions(self.io)
                    self.assertIn(qa.SHA_TIP, item["description"])
                self.assertEqual(item["assignee_id"], "agent-qa")
                self.assertNotIn("mtw_native_wait", item["metadata"])

    def test_history_skips_only_a_confirmed_terminal_suffix(self):
        now = self.io.now()
        rows = [dict(id=str(i), autopilot_id="ap", status="completed",
                     created_at=(now-timedelta(seconds=i)).isoformat()) for i in range(500)]
        rows[121]["status"] = "running"
        calls = []
        def api(*args):
            calls.append(int(args[-1]))
            return dict(total=len(rows), runs=rows[calls[-1]:calls[-1]+100])
        def read(at=now):
            calls.clear()
            return dispatch_history(api, "ap", self.home, at)
        self.assertEqual(len(read()), 500)
        rows.insert(0, dict(rows[0], id="new", status="failed", failure_reason="quota"))
        current = read()
        self.assertEqual(len(calls), 2)
        self.assertIn(rows[122], current)
        self.assertEqual(current[0]["failure_reason"], "quota")
        rows[124]["id"] = "different"
        self.assertEqual(len(read()), 501)
        self.assertEqual(len(read(now + timedelta(hours=2))), 501)

    def test_context_preview_redacts_complete_spans_at_truncation_boundary(self):
        sample = "fixture-" + "value" * 30
        spans = {
            "scheme": ("Bearer " + sample, "[redacted]"),
            "cookie": ("Cookie: first=test; session=" + sample, "[redacted]"),
            "basic": ("Authorization: Basic " + sample, "[redacted]"),
            "url": ("https://fixture:" + sample + "@example.invalid/path", "https[redacted]example.invalid/path"),
        }
        for kind, (span, redacted) in spans.items():
            with self.subTest(kind=kind):
                self.assertEqual(worker_context.preview("Start " + span, 240), "Start " + redacted)
                self.assertEqual(worker_context.preview("Start " + span, 13), ("Start " + redacted)[:13])

    def test_context_only_reads_recent_root_previews_for_a_bound_run(self):
        self.bug()
        self.dispatch()
        item = self.io.issues["bug"]
        item["workspace_id"] = self.io.config["workspace"]
        item["title"] = "Repair context display " + "t" * 300
        item["description"] = "Description " + "d" * 2500
        meta = item["metadata"]
        run_id = self.io.runs["bug"][0]["id"]
        meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id=run_id))
        args = SimpleNamespace(issue="bug", project=item["project_id"], workspace=item["workspace_id"],
                               scope=self.io.scope, agent="agent-dev", role="dev")
        sample = "fixture-" + "value" * 30
        rows = [
            dict(id=str(i), content="Bearer " + sample + "\n" + str(i) * 1500,
                 last_activity_at=f"2026-12-26T00:00:0{i}Z")
            for i in range(6)
        ]
        self.io.calls.clear()
        result = worker_context.context(self.io.cli, args)
        self.assertNotIn("threads", result)
        self.assertEqual(self.io.calls, [("issue", "get", "bug"), ("issue", "runs", "bug", "--active")])

        with patch("runtime_bundle.installed_home", return_value=self.home), \
                patch("worktree_recovery.sweep", return_value={"removed": 1}) as sweep:
            deployed = worker_context.context(self.io.cli, args)
            self.assertEqual(deployed["local_cleanup"], {"removed": 1})
            sweep.assert_called_once_with(self.home, self.io.cli, args.scope, exclude=args.issue)

        meta["mtw_result"] = meta["mtw_ticket"] + ":retry"
        self.io.calls.clear()

        def cli(*command):
            if command[:3] == ("issue", "comment", "list"):
                self.io.calls.append(command)
                return {"comments": list(reversed(rows))}
            return self.io.cli(*command)

        result = worker_context.context(cli, args)
        self.assertEqual(self.io.calls, [
            ("issue", "get", "bug"), ("issue", "runs", "bug", "--active"),
            ("issue", "comment", "list", "bug", "--roots-only", "--summary", "--compact"),
        ])
        self.assertEqual(result["run"], run_id)
        self.assertEqual(result["ticket"], meta["mtw_ticket"])
        self.assertEqual(len(result["title"]), 240)
        self.assertEqual(len(result["description"]), 2400)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["older_threads"], 2)
        self.assertEqual(result["threads"], [
            dict(id=str(i), preview=("[redacted]\n" + str(i) * 1500)[:limit], truncated=True)
            for i, limit in ((2, 300), (3, 300), (4, 1200), (5, 1200))
        ])

    def test_context_reads_only_latest_active_replies_and_marks_gaps(self):
        for fault in ("", "missing", "outage", "roots"):
            with self.subTest(fault=fault):
                calls = []

                def cli(*args):
                    calls.append(args)
                    if "--roots-only" in args:
                        if fault == "roots":
                            raise RuntimeError("secret outage")
                        return dict(comments=[dict(id="new", created_at="2", reply_count=1),
                                              dict(id="old", created_at="1", last_activity_at="3",
                                                   reply_count=8, content_truncated=True)])
                    if fault == "outage":
                        raise RuntimeError("secret outage")
                    return [dict(id="old" if not fault else "wrong"),
                            dict(id="a", parent_id="old", content="验收条件\nCookie: one=a; sid=secret"),
                            dict(id="b", parent_id="a", content="b"*701),
                            dict(id="c", parent_id="a", issue_id="other", content="secret")]

                result = worker_context.recent_threads(cli, "bug")
                self.assertNotIn("secret", json.dumps(result))
                if fault == "roots":
                    self.assertTrue(result["threads_unavailable"])
                    continue
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[-1][4:], ("--thread", "old", "--tail", "2", "--summary"))
                earlier, latest = result["threads"]
                self.assertNotIn("replies", earlier)
                self.assertTrue(latest["truncated"])
                self.assertEqual(latest["reply_count"], 8)
                if fault:
                    self.assertTrue(latest["replies_unavailable"])
                else:
                    self.assertIn("验收条件", latest["replies"][0]["preview"])
                    self.assertEqual(len(latest["replies"][1]["preview"]), 600)
                    self.assertTrue(latest["replies"][1]["truncated"])

    def test_context_omits_unrelated_metadata(self):
        self.bug()
        self.dispatch()
        item = self.io.issues["bug"]
        item.update(workspace_id=self.io.config["workspace"], description="a"*3000,
                    identifier="BMTX-79", title="mtw:[bug] 登录页 / CORS")
        item["metadata"]["unrelated"] = "do not print"
        args = SimpleNamespace(issue="bug", project=item["project_id"], workspace=item["workspace_id"],
                               scope=self.io.scope, agent="agent-dev", role="dev")
        result = worker_context.context(self.io.cli, args)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["workspace_names"]["directory"], "bmtx-79-cors")
        self.assertTrue(result["needs_english_slug"])
        self.assertNotIn("do not print", json.dumps(result))
        item["title"] = "mtw:[bug] Fix login / CORS"
        english_result = worker_context.context(self.io.cli, args)
        self.assertEqual(english_result["workspace_names"]["directory"], "bmtx-79-fix-login-cors")
        self.assertNotIn("needs_english_slug", english_result)
        item["title"] = "mtw:[bug] Fix auth token=ghp_supersecret99"
        redacted_result = worker_context.context(self.io.cli, args)
        self.assertNotIn("ghp_supersecret99", json.dumps(redacted_result))
        item["assignee_id"] = "someone_else"
        with self.assertRaises(ValueError):
            worker_context.context(self.io.cli, args)

    def test_dev_checks_plan_handles_diff_check_prefix_and_single_command_cache(self):
        import check_runtime
        import dev_checks
        spec = dict(executor="host", commands=[check_runtime.DIFF_CHECK, *check_runtime.BATCH])
        selected = dev_checks.plan(
            spec,
            "github.com/raptoravis/dokiworlds",
            ["backend/app/a.py", "backend/tests/test_a.py", "frontend/src/a.ts", "frontend/tests/unit/a.test.ts"],
            ordinary=True,
            existing={"backend/app/a.py", "backend/tests/test_a.py", "frontend/src/a.ts", "frontend/tests/unit/a.test.ts"},
        )
        self.assertEqual(selected["mode"], "focused")
        cmds = [cmd for _, cmd in selected["steps"]]
        self.assertIn(check_runtime.BATCH[0], cmds)
        self.assertIn(check_runtime.BATCH[1], cmds)
        self.assertIn(check_runtime.BATCH[3], cmds)
        self.assertNotIn(check_runtime.BATCH[4], cmds)
        # Single-command CheckCache must not raise IndexError.
        cache = check_runtime.CheckCache(self.home, self.home / "repo", ["a", "b", "c"], [["pytest"]], "t1", None)
        self.assertFalse(cache.ready)

    def test_preview_redacts_bearer_header_before_truncation(self):
        prefix = "before "
        header = "Authorization: " + "Bearer "
        value = "X" * 48
        suffix = " after" * 6
        text = prefix + header + value + suffix
        expected = prefix + "[redacted]" + suffix
        for limit in (len(text), len(prefix + header) + 4):
            with self.subTest(limit=limit):
                result = worker_context.preview(text, limit)
                self.assertLessEqual(len(result), limit)
                self.assertEqual(result, expected[:limit])

    def test_first_human_request_and_interrupted_run_include_clarifications(self):
        self.bug()
        self.dispatch()
        item = self.io.issues["bug"]
        item["workspace_id"] = self.io.config["workspace"]
        args = SimpleNamespace(issue="bug", project=item["project_id"], workspace=item["workspace_id"],
                               scope=self.io.scope, agent="agent-dev", role="dev")
        def cli(*command):
            if command[:3] == ("issue", "comment", "list"):
                return [dict(id="latest", content="Acceptance details\ntoken=private")]
            return self.io.cli(*command)
        for key in ("mtw_manual_intake", "mtw_external_intake", "mtw_native_retry_run"):
            with self.subTest(key=key), patch.dict(item["metadata"], {key: "marker"}):
                result = worker_context.context(cli, args)
                self.assertIn("Acceptance details", result["threads"][0]["preview"])
                self.assertNotIn("private", json.dumps(result))
                self.assertNotIn(key, result["metadata"])

    def test_resumed_worker_reads_the_exact_answer_before_asking_again(self):
        self.bug()
        self.dispatch()
        item = self.io.issues["bug"]
        item["workspace_id"] = self.io.config["workspace"]
        meta = item["metadata"]
        previous = "100.a.dev.agent-dev"
        meta.update(mtw_consumed=previous, mtw_decision_resumed=previous + "|answer", mtw_result=previous + ":human",
                    mtw_native_claim=json.dumps(dict(json.loads(meta["mtw_native_claim"]), previous_ticket=previous)))
        args = SimpleNamespace(issue="bug", project=item["project_id"], workspace=item["workspace_id"],
                               scope=self.io.scope, agent="agent-dev", role="dev")
        answer = dict(id="answer", issue_id="bug", author_type="member", created_at="1",
                      content="采用已有接口，保留原格式。\ntoken=private")
        recent = [dict(id=str(n), author_type="agent", content="更新") for n in range(6)]
        recent.append(dict(id="later", author_type="user", content="补充说明"))
        calls = []

        def cli(*command):
            if command[:3] != ("issue", "comment", "list"):
                return self.io.cli(*command)
            calls.append(command)
            if "--roots-only" in command:
                return [*summary, *recent]
            self.assertEqual(command[4:], ("--thread", "answer", "--tail", "0"))
            return [answer]

        for summary, reads in (([answer], 1), ([], 2), ([dict(answer, content_truncated=True)], 2)):
            calls.clear()
            result = worker_context.context(cli, args)
            self.assertEqual(len(calls), reads)
            self.assertEqual(len(result["threads"]), 4)
            decision, = [r for r in result["threads"] if r.get("decision")]
            self.assertIn("保留原格式", decision["preview"])
            self.assertNotIn("private", json.dumps(result))
            self.assertIn("later", [r["id"] for r in result["threads"]])

        summary = []
        with patch.dict(answer, issue_id="other"):
            result = worker_context.context(cli, args)
            self.assertEqual(result["decision_unavailable"], "answer")
            self.assertNotIn("保留原格式", json.dumps(result, ensure_ascii=False))
        with patch.dict(meta, mtw_decision_resumed="another-ticket|answer"):
            calls.clear()
            result = worker_context.context(cli, args)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("decision_unavailable", result)

    def test_recent_rework_and_redacted_comment_previews(self):
        import dispatch_runtime
        cfg, io, issue = fixtures.NativeDispatchTests()._finished_dev()
        work = self.home / "feature"
        work.mkdir()
        issue["workspace_id"] = cfg["workspace"]
        meta = issue["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        claim["input"] = meta["mtw_candidate"].replace(fixtures.SHA_TREE, fixtures.SHA_TIP)
        meta["mtw_native_claim"] = json.dumps(claim)
        meta["mtw_issue_workspace"] = json.dumps(dict(issue="feature", state="ready", path=str(work),
                                                       branch="mtw/issue-feature", scope=io.scope))
        io.runs["feature"][0]["status"] = "running"
        with patch.object(Path, "cwd", return_value=work), patch.object(
                dispatch_runtime, "_text_merge_spans", return_value={}), patch(
                "dispatch_runtime.subprocess.check_output", side_effect=[b"full\0small\0", b"small\0"]):
            dispatch_runtime.worker_done(io.cli, "feature", meta["mtw_ticket"])
        def cli(*args):
            if args[:2] == ("issue", "comment"):
                return [dict(id=str(i), content="token=private") for i in range(8)]
            return io.cli(*args)
        result = worker_context.context(cli, SimpleNamespace(issue="feature", project=cfg["project"],
            workspace=cfg["workspace"], scope=io.scope, role="dev", agent="agent-dev"))
        self.assertEqual(result["rework_paths"], ["small"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["older_threads"], 4)

    def test_publisher_idle_requires_current_coverage_and_recent_green(self):
        state = dict(self.io.config, repo_dir=self.home)
        tip = fixtures.SHA_TIP
        with patch.object(publisher_plan, "git", return_value=tip), patch.object(
                publisher_plan.catalog, "catalog_summary", return_value=dict(tip=tip, status="valid", features=1)
        ), patch.object(publisher_plan, "recent_green", return_value=False) as recent, patch.object(
                publisher_plan, "covered", return_value=False) as covered:
            self.assertEqual(publisher_plan.plan(state, "scan", tip), "idle")
            self.assertEqual(publisher_plan.plan(state, "test", tip), "run")
            recent.return_value = True
            self.assertEqual(publisher_plan.plan(state, "test", tip), "run")
            covered.return_value = True
            self.assertEqual(publisher_plan.plan(state, "test", tip), "idle")

    def test_testbot_recommended_targets_prioritize_core_modules_and_stale_changes(self):
        state = dict(self.io.config, repo_dir=self.home)
        tip = fixtures.SHA_TIP
        old_sha = fixtures.SHA_BASE
        scope = publisher_plan.scope_digest(state)
        catalog_doc = {
            "format": "mtw-features-v1",
            "scope": scope,
            "repository": state["repository"],
            "branch": state["branch"],
            "head": tip,
            "categories": {
                "埋点遥测": [
                    {"id": "telemetry-sync", "name": "埋点", "priority": "P2", "commit": tip, "change": "c", "focus": "f"},
                ],
                "个人资料": [
                    {"id": "profile-bio", "name": "简介", "priority": "P1", "commit": tip, "change": "c", "focus": "f"},
                ],
                "核心主链路": [
                    {"id": "auth-login", "name": "登录鉴权", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                    {"id": "billing-checkout", "name": "计费结账", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                    {"id": "core-done", "name": "已覆盖核心", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                    {"id": "story-qa-only", "name": "长剧情", "priority": "P0", "commit": tip, "change": "c", "focus": "f"},
                ],
            },
        }
        manifest_doc = {
            "format": "mtw-tests-manifest-v1",
            "scope": scope,
            "last_verified_sha": tip,
            "items": {
                "billing-checkout": {"status": "covered", "feature_commit": old_sha, "unit": ["t.py"], "last_passed_sha": old_sha},
                "core-done": {"status": "covered", "feature_commit": tip, "unit": ["t.py"], "last_passed_sha": tip},
                "story-qa-only": {"status": "qa_only", "feature_commit": tip, "reason": "subjective"},
            },
        }
        files = {
            ".mtw/features/index.json": catalog_doc,
            ".mtw/tests/manifest.json": manifest_doc,
        }
        summary = dict(tip=tip, status="valid", features=6, path=".mtw/features/index.json", delta="none")
        with patch.object(publisher_plan.catalog, "read_catalog_file", side_effect=lambda _r, _t, p: files[p]), \
                patch.object(publisher_plan, "ancestry", return_value=lambda _a, _b: True), \
                patch.object(publisher_plan, "git", return_value=tip), \
                patch.object(publisher_plan.catalog, "catalog_summary", return_value=summary), \
                patch.object(publisher_plan, "recent_green", return_value=False):
            details = publisher_plan.plan_details(state, "test", tip)
        self.assertEqual(details["action"], "run")
        recs = details["recommended_targets"]
        self.assertEqual(
            [(r["id"], r["priority"], r["status"]) for r in recs],
            [
                ("billing-checkout", "P0", "stale"),
                ("auth-login", "P0", "missing"),
                ("profile-bio", "P1", "missing"),
                ("telemetry-sync", "P2", "missing"),
            ],
        )


class VerificationRegression(unittest.TestCase):
    def test_both_stage2_targets_must_have_independent_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-2", ticket="800.n8.verify."+verify.VER_ID)
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
            io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            spec = home / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            merged, tip = verify.SHA_MERGED, verify.SHA_TIP
            io.gh_state["pr_view"]["910"] = dict(state="MERGED", baseRefName=verify.BRANCH,
                headRefOid=verify.SHA_COMMIT, mergeCommit=dict(oid=merged), isCrossRepository=False)
            io.git_state.update(fetch_head=tip, branch="")
            io.git_state["diff_names"][merged+".."+tip] = ["src/app.py"]
            self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip])
            for sha, tree in [(merged, verify.SHA_MERGED_TREE), (tip, verify.SHA_TREE)]:
                io.git_state.update(head=sha, tree=tree, head_tree=tree)
                self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "human")
                self.assertTrue(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "passed")
            self.assertEqual(len(list((home / "logs").glob("*/*.log"))), 2)

    def test_stage2_target2_failure_preserves_target1_receipt_but_invalidates_prior_target2_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-2", ticket="801.n8.verify."+verify.VER_ID)
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
            io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            spec = home / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            merged, tip = verify.SHA_MERGED, verify.SHA_TIP
            io.gh_state["pr_view"]["910"] = dict(state="MERGED", baseRefName=verify.BRANCH,
                headRefOid=verify.SHA_COMMIT, mergeCommit=dict(oid=merged), isCrossRepository=False)
            io.git_state.update(fetch_head=tip, branch="")
            io.git_state["diff_names"][merged+".."+tip] = ["src/app.py"]
            self.assertEqual(verifier.stage2_plan()["targets"], [merged, tip])

            # Target 1 passes
            io.git_state.update(head=merged, tree=verify.SHA_MERGED_TREE, head_tree=verify.SHA_MERGED_TREE)
            self.assertTrue(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])

            # Target 2 fails transiently: finalize must still reject, but Target 1 receipt is preserved
            io.git_state.update(head=tip, tree=verify.SHA_TREE, head_tree=verify.SHA_TREE)
            io.cmd_results[("pytest",)] = 1
            failed = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")
            self.assertFalse(failed["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "human")

            # Retrying Target 2 directly succeeds without unexpected_stage2_target
            io.cmd_results[("pytest",)] = 0
            retried = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")
            self.assertTrue(retried["ok"])
            self.assertNotIn("unexpected_stage2_target", retried.get("reasons", []))

            # Re-running Target 2 after it passed and failing invalidates the old Target 2 pass
            io.cmd_results[("pytest",)] = 1
            self.assertFalse(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "human")

            # Changing checks.json invalidates Target 1's receipt and blocks jumping straight to Target 2
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest", "-q"]])))
            bad = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")
            self.assertFalse(bad["ok"])
            self.assertIn("unexpected_stage2_target", bad["reasons"])

            # Restoring checks.json and passing Target 2 again allows finalize to succeed
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
            io.cmd_results[("pytest",)] = 0
            self.assertTrue(verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"])
            self.assertEqual(verifier.finalize(tested_shas=merged+","+tip)["outcome"], "passed")

    def test_finalize_requires_current_green_receipt(self):
        for change in ("missing", "failed", "tampered", "config", "rerun", "ok"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                work = home / "work"
                work.mkdir()
                io = verify.FakeVerifyIO(work)
                fixture = verify.NativeVerifyTests()
                claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket="500.n5.verify."+verify.VER_ID)
                meta.pop("mtw_tested")
                meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run"))
                io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
                verifier = fixture._make_verifier(io)
                verifier.runtime_home = home
                spec = home / "checks.json"
                spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
                self.assertEqual(verifier.preflight(auto_report=True)["outcome"], "ready")
                def run():
                    return verifier.run_checks(checks_file=spec, evidence_dir=home / "logs")["ok"]
                if change == "failed":
                    io.cmd_results[("pytest",)] = 1
                    self.assertFalse(run())
                elif change != "missing":
                    self.assertTrue(run())
                if change == "tampered":
                    (home / "logs/01-check.log").write_text("changed")
                if change == "config":
                    spec.write_text("{}")
                if change == "rerun":
                    io.cmd_results[("pytest",)] = 1
                    self.assertFalse(run())
                result = verifier.finalize()
                self.assertEqual(result["outcome"], "tested" if change == "ok" else "human")
                self.assertEqual("mtw_tested" in meta, change == "ok")

    def test_stage1_preflight_includes_redacted_comment_threads(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket="501.n5.verify." + verify.VER_ID)
            meta.pop("mtw_tested")
            meta.update(mtw_consumed="500.n.verify." + verify.VER_ID, mtw_native_retry_run="run-prev")
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run", retry_kind="network",
                                                        previous_ticket=meta["mtw_consumed"]))
            io.runs[verify.ISSUE_ID].append(dict(id="run", status="running", agent_id=verify.VER_ID))
            orig_cli = io.cli
            def cli_with_comments(*args, **kwargs):
                if args[:3] == ("issue", "comment", "list"):
                    return [dict(id=f"c{i}", content=f"msg {i} token=secret{i}", created_at=f"2026-12-23T0{i}:00:00Z") for i in range(6)]
                return orig_cli(*args, **kwargs)
            io.cli = cli_with_comments
            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            res = verifier.preflight(auto_report=True)
            self.assertEqual(res["outcome"], "ready")
            self.assertEqual(len(res["threads"]), 4)
            self.assertEqual(res["older_threads"], 2)
            self.assertEqual(res["retry_guidance"]["category"], "network")
            self.assertNotIn("secret", json.dumps(res["threads"]))


class HandoffAndDiagnosticsRegression(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def test_multica_api_transient_retries_and_dispatch_diagnostics(self):
        import io as pyio
        import subprocess
        import multica_api
        import native_dispatch as nd

        for msg in ("500 Internal Server Error", "429 Too Many Requests", "TLS handshake timeout"):
            self.assertTrue(multica_api.is_transient_transport_error(msg), msg)

        attempts = {"n": 0}
        def fake_run(cmd, **kwargs):
            attempts["n"] += 1
            if attempts["n"] < 3:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="503 Service Unavailable")
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

        with patch.object(multica_api.subprocess, "run", side_effect=fake_run), patch("time.sleep"):
            self.assertEqual(multica_api.cli("issue", "get", "id-1"), {"ok": True})
        self.assertEqual(attempts["n"], 3)

        # Writes must never be replayed even on transient transport errors.
        write_attempts = {"n": 0}
        def fake_write(cmd, **kwargs):
            write_attempts["n"] += 1
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="503 Service Unavailable")
        with patch.object(multica_api.subprocess, "run", side_effect=fake_write), patch("time.sleep"):
            with self.assertRaises(RuntimeError):
                multica_api.cli("issue", "update", "id-1", "--status", "done")
        self.assertEqual(write_attempts["n"], 1)

        # Sanitized error reason + CLI verb in MTW_DISPATCH_ERROR (never raw stderr).
        self.assertEqual(nd._failure_reason(RuntimeError("('issue', 'list'): 502 Bad Gateway")), "upstream_server_error")
        self.assertEqual(nd._failure_reason(RuntimeError("('issue', 'list'): 429 Too Many Requests")), "rate_limited")
        self.assertEqual(nd._failure_reason(RuntimeError("('issue', 'list'): could not reach the multica server")), "server_unreachable")
        self.assertEqual(nd._failure_reason(RuntimeError("('issue', 'list'): unexpected EOF")), "connection_eof")
        self.assertEqual(nd._failure_command(RuntimeError("('issue', 'list'): secret=abc")), "issue.list")
        self.assertIsNone(nd._failure_command(RuntimeError("('BAD!', 'cmd'): secret=abc")))

        buf = pyio.StringIO()
        args = SimpleNamespace(task_id=None, mode="dev", dry_run=True)
        with patch("sys.stderr", buf):
            nd._report_failure(args, RuntimeError("('issue', 'list'): 503 Service Unavailable token=leak"))
        out = buf.getvalue()
        self.assertIn("cmd=issue.list", out)
        self.assertIn("reason=upstream_server_error", out)
        self.assertNotIn("leak", out)

    def test_coalesced_wake_triggers_followup_recheck_pass_under_lock(self):
        import dispatch_runtime
        from native_autopilots import dev_prompt

        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        item["workspace_id"] = cfg["workspace"]
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        claim["dispatch_wake"] = dict(control=cfg["control_issue"], rule="ap-dev", agent=cfg["dispatcher_agent"])
        item["metadata"]["mtw_native_claim"] = json.dumps(claim)
        io.autopilots["ap-dev"]["description"] = dev_prompt(cfg["native_scope"])
        io.ap_runs["ap-dev"][0]["triggered_at"] = io.ap_runs["ap-dev"][0]["created_at"]
        io.ap_runs["ap-dev"][0]["status"] = "running"

        # Simulate worker finishing while pass #1 is running under run_exclusive.
        calls = []
        class FakeRunner:
            def __init__(self, n):
                self.n = n
                self.config = cfg
                self.mode = "dev"
                self.io = io
                self.task_id = "t1"
                self.dry_run = False
                self.notifier = None
                self.runtime_home = None
                self.report = {"notifications": {"sent": 0, "skipped_dedupe": 0, "failed": 0, "dry_run": 0, "events": []}}

            def run(self):
                calls.append(self.n)
                if self.n == 1:
                    wake = dispatch_runtime.wake_dispatch(io.cli, item, claim, io.now(), home=self.runtime_home)
                    assert wake == "coalesced"
                    return dict(exit_reason="completed", scanned=2, dispatched=0, handoffs=0, waiting=1, closed=0, writes=0,
                                blocked=[], notifications={"sent": 0, "skipped_dedupe": 0, "failed": 0, "dry_run": 0, "events": []})
                return dict(exit_reason="completed", scanned=2, dispatched=1, handoffs=1, waiting=0, closed=0, writes=3,
                            blocked=[], notifications={"sent": 1, "skipped_dedupe": 0, "failed": 0, "dry_run": 0, "events": ["ev1"]})

        first = FakeRunner(1)
        first.runtime_home = self.home
        second = FakeRunner(2)
        second.runtime_home = self.home
        merged = dispatch_runtime.run_exclusive(first, rerun_factory=lambda: second)
        self.assertEqual(calls, [1, 2])
        self.assertTrue(merged["rechecked"])
        self.assertEqual(merged["dispatched"], 1)
        self.assertEqual(merged["handoffs"], 1)
        self.assertEqual(merged["writes"], 3)
        self.assertEqual(merged["notifications"]["sent"], 1)
        self.assertEqual(first.report["notifications"]["sent"], 1)

    def test_overlapping_triggers_request_only_one_recheck_and_keep_trigger_identity(self):
        import dispatch_runtime

        io = fixtures.FakeIO(fixtures.make_config())
        first = NativeDispatcher(io.config, mode="dev", io=io, task_id="t", claimed_run_id="run")
        first.runtime_home = self.home
        first.require_live_trigger = True
        passes = []

        def run(current):
            passes.append((current.task_id, current.claimed_run_id, current.require_live_trigger))
            if current is first:
                for _ in range(2):
                    other = NativeDispatcher(io.config, mode="dev", io=io, task_id="other")
                    other.runtime_home = self.home
                    self.assertEqual(dispatch_runtime.run_exclusive(other)["exit_reason"], "pass_already_running")
            return current.report

        with patch.object(NativeDispatcher, "run", run):
            self.assertTrue(dispatch_runtime.run_exclusive(first)["rechecked"])
        self.assertEqual(passes, [("t", "run", True)] * 2)

    def test_candidate_remote_requires_exact_ref_and_verified_ancestor(self):
        import dispatch_runtime

        ws = {"issue": "feature", "path": str(self.home / "feature"), "branch": "mtw/issue-feature-after-12"}
        ref = "refs/heads/fix/issue-feature-after-12"
        remote, head = "a" * 40, "b" * 40
        published = f"4.n.verify.v:23:{remote}:3.n.verify.v:2.n.review.r:1.n.dev.d:{head}:{head}:-:-:{head}"
        meta = dict(mtw_remote="fix/issue-feature-after-12", mtw_pr="23", mtw_published=published)
        item = {"id": "feature", "metadata": meta}
        row = f"{remote}\t{ref}\n"
        with patch.object(dispatch_runtime, "_git_output", return_value=""):
            self.assertEqual(dispatch_runtime._delivery_remote(dict(id="feature"), ws, head), "-")
            with self.assertRaisesRegex(ValueError, "missing"):
                dispatch_runtime._delivery_remote(item, ws, head)
        for wrong in ({}, dict(meta, mtw_remote="fix/issue-feature"), dict(meta, mtw_pr="12"),
                      dict(meta, mtw_published="malformed"), dict(meta, mtw_published=published.replace(remote, head))):
            with self.subTest(wrong=wrong), patch.object(dispatch_runtime, "_git_output", return_value=row) as git:
                with self.assertRaisesRegex(ValueError, "publication"):
                    dispatch_runtime._delivery_remote(dict(item, metadata=wrong), ws, head)
                self.assertEqual(git.call_count, 1)
        with patch.object(dispatch_runtime, "_git_output", side_effect=[row, ""]) as git:
            self.assertEqual(dispatch_runtime._delivery_remote(item, ws, head), remote)
            self.assertEqual([call.args for call in git.call_args_list], [
                ("ls-remote", "--heads", "origin", ref),
                ("merge-base", "--is-ancestor", remote, head),
            ])
        for response in (row + row, row.replace(ref, ref + "-other"), f"bad\t{ref}\n"):
            with patch.object(dispatch_runtime, "_git_output", return_value=response), self.assertRaises(ValueError):
                dispatch_runtime._delivery_remote(item, ws, head)
        with patch.object(dispatch_runtime, "_git_output", side_effect=[row, subprocess.CalledProcessError(1, "git")]):
            with self.assertRaisesRegex(ValueError, "candidate HEAD"):
                dispatch_runtime._delivery_remote(item, ws, head)
        with patch.object(dispatch_runtime, "_git_output", side_effect=subprocess.CalledProcessError(128, "git")):
            with self.assertRaises(subprocess.CalledProcessError):
                dispatch_runtime._delivery_remote(item, ws, head)

    def test_testcase_and_scan_submit_require_the_checked_staged_tree(self):
        import dispatch_runtime
        import work_handoff
        from test_work_handoff import finding, resolution
        from native_contract import CATALOG_LABEL, TESTCASE_LABEL

        origin = self.home / "origin.git"
        subprocess.run(["git", "init", "--quiet", "--bare", str(origin)], check=True)
        for role, outcome, label in (("testcase", "review", TESTCASE_LABEL), ("scan", "verify", CATALOG_LABEL)):
            with self.subTest(role=role):
                ticket = f"701.test.{role}.agent-worker"
                io = fixtures.FakeIO(fixtures.make_config())
                item = io.add_issue("feature", status="in_progress", assignee="agent-worker", labels=(label,))
                io.runs["feature"] = [dict(id="worker-run", agent_id="agent-worker", status="running")]
                item["identifier"] = "BMTX-79"
                directory = f"bmtx-79-{role}"
                work = self.home / directory
                work.mkdir()
                branch = f"mtw/{directory}"

                def git(*args):
                    return subprocess.check_output(["git", *args], cwd=work, text=True).strip()

                git("init", "--quiet")
                git("checkout", "--quiet", "-b", branch)
                git("remote", "add", "origin", str(origin))
                git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "--allow-empty", "--quiet", "-m", "Base")
                base = git("rev-parse", "HEAD")
                changed = work / "test_candidate.py"
                changed.write_text("version = 1\n", encoding="utf-8")
                git("add", "--", changed.name)
                checked_tree = git("write-tree")

                meta = item["metadata"]
                meta.update(
                    mtw_native_scope=io.scope, mtw_ticket=ticket,
                    mtw_native_claim=json.dumps(dict(ticket=ticket, role=role, agent="agent-worker",
                                                    run_id="worker-run", state="assigned")),
                    mtw_issue_workspace=json.dumps(dict(
                        issue="feature", state="ready", scope=io.scope, path=str(work), branch=branch,
                        common_dir=str(work / ".git"),
                    )),
                )
                preflight = dispatch_runtime.worker_preflight(io.cli, "feature", ticket, role, "agent-worker")
                self.assertEqual(preflight["run"], "worker-run")
                self.assertEqual(json.loads(meta["mtw_native_preflight"])["ticket"], ticket)

                changed.write_text("version = 2\n", encoding="utf-8")
                git("add", "--", changed.name)
                self.assertNotEqual(git("write-tree"), checked_tree)
                before = dict(meta)

                with chdir(work):
                    with self.assertRaisesRegex(ValueError, "does not match expected TREE"):
                        dispatch_runtime.worker_submit(
                            io.cli, "feature", ticket, role, "agent-worker", outcome,
                            base=base, expected_tree=checked_tree,
                        )
                    self.assertEqual(meta, before)

                    changed.write_text("version = 1\n", encoding="utf-8")
                    git("add", "--", changed.name)
                    meta[work_handoff.CHECKLIST] = work_handoff.update(item, finding(), "review-1", "prior")
                    evidence = self.home / "resolved.json"
                    self.assertIn("rework_resolution", work_handoff.worker_evidence(role, item))
                    for payload in (None, resolution("different")):
                        evidence.write_text(json.dumps(payload), encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "Open findings|every recorded case"):
                            dispatch_runtime.worker_submit(
                                io.cli, "feature", ticket, role, "agent-worker", outcome,
                                base=base, expected_tree=checked_tree, checklist_file=evidence if payload else None)
                        self.assertNotIn("mtw_candidate", meta)
                        self.assertNotIn("mtw_result", meta)
                    evidence.write_text(json.dumps(resolution()), encoding="utf-8")
                    result = dispatch_runtime.worker_submit(
                        io.cli, "feature", ticket, role, "agent-worker", outcome,
                        base=base, expected_tree=checked_tree, checklist_file=evidence,
                    )
                work_handoff.require_resolved(item)
                self.assertEqual(work_handoff.checklist(item)["items"][0]["resolution"]["candidate"], result["candidate"])
                self.assertEqual(result["candidate"], f"{ticket}:{base}:{base}:-:-:{checked_tree}")
                self.assertEqual(meta["mtw_candidate"], result["candidate"])
                self.assertEqual(meta["mtw_result"], f"{ticket}:{outcome}")
                if role == "testcase":
                    self.assertEqual(json.loads(meta["mtw_candidate_files"])["files"], [changed.name])

    def test_issuebot_submit_requires_the_current_intake_stage(self):
        import dispatch_runtime
        from native_contract import INTAKE_STAGE, TESTCASE_LABEL

        io = fixtures.FakeIO(fixtures.make_config())
        ticket = "701.test.issue.agent-issue"
        item = io.add_issue("intake", status="in_review", assignee="agent-issue",
                            labels=(TESTCASE_LABEL, INTAKE_STAGE))
        io.runs["intake"] = [dict(id="intake-run", agent_id="agent-issue", status="running")]
        meta = item["metadata"]
        meta.update(mtw_native_scope=io.scope, mtw_ticket=ticket,
                    mtw_native_claim=json.dumps(dict(ticket=ticket, role="issue", agent="agent-issue",
                                                    run_id="intake-run", stage=INTAKE_STAGE)))
        preflight = dispatch_runtime.worker_preflight(io.cli, "intake", ticket, "issue", "agent-issue")
        self.assertEqual(preflight["run"], "intake-run")
        self.assertEqual(preflight["status"], "ready")

        stage_label = item["labels"].pop()
        with self.assertRaisesRegex(ValueError, "intake handoff stage label missing"):
            dispatch_runtime.worker_submit(io.cli, "intake", ticket, "issue", "agent-issue", "done")
        self.assertNotIn("mtw_result", meta)

        item["labels"].append(stage_label)
        result = dispatch_runtime.worker_submit(io.cli, "intake", ticket, "issue", "agent-issue", "done")
        self.assertEqual(result["run"], "intake-run")
        self.assertEqual(result["outcome"], "done")
        self.assertEqual(meta["mtw_result"], f"{ticket}:done")

    def test_worker_preflight_and_submit_for_dev_and_review(self):
        import dispatch_runtime
        from native_autopilots import dev_prompt

        # Dev preflight + submit
        cfg, io, item = fixtures.NativeDispatchTests()._finished_dev()
        item["workspace_id"] = cfg["workspace"]
        item["status"] = "in_progress"
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        dev_claim = json.loads(meta["mtw_native_claim"])
        dev_claim["dispatch_wake"] = dict(control=cfg["control_issue"], rule="ap-dev", agent=cfg["dispatcher_agent"])
        meta["mtw_native_claim"] = json.dumps(dev_claim)
        meta.pop("mtw_result", None)
        meta.pop("mtw_candidate", None)
        io.autopilots["ap-dev"]["description"] = dev_prompt(cfg["native_scope"])
        io.ap_runs["ap-dev"][0]["triggered_at"] = io.ap_runs["ap-dev"][0]["created_at"]
        io.runs["feature"][0]["status"] = "running"

        work = self.home / "feature"
        work.mkdir()
        meta["mtw_issue_workspace"] = json.dumps(dict(
            version=1, scope=cfg["native_scope"], issue="feature", path=str(work),
            common_dir=str(self.home), branch="mtw/issue-feature", state="ready",
        ))
        comments = []
        triggers = []
        orig_cli = io.cli
        def cli(*args, stdin=None, **kwargs):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                            owner_id="owner", permission_mode="private")
            if args[:3] == ("issue", "comment", "add"):
                comments.append(stdin)
                return {"id": "c-new"}
            if args[:2] == ("autopilot", "trigger"):
                triggers.append(args)
                return {}
            return orig_cli(*args)

        from test_work_handoff import plan as acceptance_plan
        acceptance_file = self.home / "acceptance.json"
        acceptance_file.write_text(json.dumps(acceptance_plan()), encoding="utf-8")
        pf = dispatch_runtime.worker_preflight(cli, "feature", ticket, "dev", "agent-dev", now=io.now(),
                                               acceptance_file=acceptance_file)
        self.assertEqual(pf["status"], "ready")
        self.assertEqual(json.loads(meta["mtw_native_preflight"])["ticket"], ticket)

        # Reject comment file inside worktree.
        inside = work / "reply.md"
        inside.write_text("bad", encoding="utf-8")
        with self.assertRaises(ValueError):
            dispatch_runtime.worker_submit(cli, "feature", ticket, "dev", "agent-dev", "review",
                                           base="a" * 40, comment_file=str(inside), now=io.now())
        inside.unlink()

        outside = self.home / "reply.md"
        outside.write_text("Dev summary body", encoding="utf-8")
        def fake_git(*args):
            if args[0] == "branch":
                return "mtw/issue-feature\n"
            if args[0] == "rev-parse" and args[1] == "--git-common-dir":
                return str(self.home) + "\n"
            if args[0] == "rev-parse" and args[1] == "HEAD":
                return "b" * 40 + "\n"
            if args[0] == "write-tree":
                return "c" * 40 + "\n"
            return ""

        with patch.object(Path, "cwd", return_value=work), \
                patch.object(dispatch_runtime, "_git_output", side_effect=fake_git), \
                patch.object(dispatch_runtime.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="")), \
                patch.object(dispatch_runtime.subprocess, "check_output", return_value=b"frontend/a.py\0"):
            res = dispatch_runtime.worker_submit(
                cli, "feature", ticket, "dev", "agent-dev", "review",
                base="a" * 40, expected_tree="c" * 40, comment_file=str(outside), now=io.now(),
            )
        self.assertTrue(res["comment_posted"])
        self.assertEqual(comments, ["Dev summary body"])
        self.assertEqual(meta["mtw_candidate"], f"{ticket}:{'a'*40}:{'b'*40}:-:-:{'c'*40}")
        self.assertEqual(meta["mtw_result"], f"{ticket}:review")
        self.assertEqual(res["files"], 1)
        self.assertEqual(res["wake"], "requested")

        # Review preflight + submit approved
        rev_ticket = "600.n6.review.agent-review"
        cand = meta["mtw_candidate"]
        item["status"] = "in_review"
        item["assignee_id"] = "agent-review"
        item["labels"] = [{"name": "mtw:review:pending"}]
        meta["mtw_ticket"] = rev_ticket
        meta.pop("mtw_result", None)
        meta["mtw_native_claim"] = json.dumps(dict(
            json.loads(meta["mtw_native_claim"]),
            role="review", agent="agent-review", stage="mtw:review:pending",
            ticket=rev_ticket, input=cand, run_id="rev-run-1",
        ))
        io.runs["feature"] = [dict(id="rev-run-1", status="running", agent_id="agent-review")]

        rpf = dispatch_runtime.worker_preflight(cli, "feature", rev_ticket, "review", "agent-review", now=io.now())
        self.assertEqual(rpf["review_input"], f"{rev_ticket}:{cand}")
        self.assertEqual(meta["mtw_review_input"], f"{rev_ticket}:{cand}")

        rev_reply = self.home / "rev.md"
        rev_reply.write_text("Approved!", encoding="utf-8")
        rsub = dispatch_runtime.worker_submit(
            cli, "feature", rev_ticket, "review", "agent-review", "approved",
            comment_file=str(rev_reply), now=io.now(),
        )
        self.assertEqual(rsub["reviewed"], f"{rev_ticket}:{cand}")
        self.assertEqual(meta["mtw_reviewed"], f"{rev_ticket}:{cand}")
        self.assertEqual(meta["mtw_result"], f"{rev_ticket}:approved")
        self.assertTrue(rsub["comment_posted"])
        self.assertEqual(rsub["wake"], "requested")

    def submit_event(self, args):
        if args[0] != "issue":
            return ".".join(args[:2])
        if args[1] == "comment":
            self.assertEqual(args[2], "add")
        if args[1] == "metadata":
            self.assertEqual(args[2], "set")
            return args[args.index("--key") + 1]
        if args[1] == "runs":
            self.assertIn("--active", args)
        return args[1]

    def test_worker_submit_retry_does_not_repost_comment(self):
        import dispatch_runtime
        from native_autopilots import qa_handoff_prompt

        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        io.autopilots["ap-qa_handoff"]["description"] = qa_handoff_prompt(cfg["native_scope"])
        io.ap_runs["ap-qa_handoff"][0]["triggered_at"] = io.ap_runs["ap-qa_handoff"][0]["created_at"]
        qa_ticket = "701.n7.qa.agent-qa"
        claim = dict(
            agent="agent-qa", role="qa", ticket=qa_ticket, run_id="qa-run-1", qa_paths=1,
            dispatch_wake=dict(control=cfg["control_issue"], rule="ap-qa_handoff", agent=cfg["dispatcher_agent"]),
        )
        item = io.add_issue(
            "qa-1", status="in_progress", assignee="agent-qa", labels=("mtw:type:qa-session",),
            metadata=dict(mtw_native_scope=cfg["native_scope"], mtw_ticket=qa_ticket, mtw_native_claim=json.dumps(claim)),
        )
        item["workspace_id"] = cfg["workspace"]
        io.runs["qa-1"] = [dict(id="qa-run-1", status="running", agent_id="agent-qa")]
        comments = []
        events = []
        orig_cli = io.cli
        def cli(*args, stdin=None, **kwargs):
            op = self.submit_event(args)
            events.append(op)
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                            owner_id="owner", permission_mode="private")
            if op == "comment":
                comments.append(stdin)
                return {"id": "c"}
            if op == "autopilot.trigger":
                return {}
            if op == "mtw_result" and events.count(op) == 1:
                raise RuntimeError("('issue', 'metadata'): 503 service unavailable")
            return orig_cli(*args)

        reply = self.home / "retry.md"
        reply.write_text("deploying", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            dispatch_runtime.worker_submit(cli, "qa-1", qa_ticket, "qa", "agent-qa", "awaiting_deploy",
                                           comment_file=str(reply), now=io.now())
        self.assertEqual(comments, ["deploying"])
        self.assertNotIn("mtw_result", item["metadata"])
        start = ["get", "runs", "mtw_native_wait", "get"]
        self.assertEqual(events, start + ["comment", "mtw_submit_comment", "get", "runs", "mtw_result", "get"])
        res = dispatch_runtime.worker_submit(cli, "qa-1", qa_ticket, "qa", "agent-qa", "awaiting_deploy",
                                             comment_file=str(reply), now=io.now())
        self.assertEqual(res["wake"], "requested")
        self.assertEqual(comments, ["deploying"])
        self.assertTrue(res["comment_posted"])
        self.assertEqual(item["metadata"]["mtw_result"], f"{qa_ticket}:awaiting_deploy")

    def qa_assignment(self, ticket):
        io = fixtures.FakeIO(fixtures.make_config())
        claim = dict(agent="agent-qa", role="qa", ticket=ticket, run_id="r", state="assigned")
        item = io.add_issue(
            "qa", status="in_progress", assignee="agent-qa", labels=("mtw:type:qa-session",),
            metadata=dict(mtw_ticket=ticket, mtw_native_claim=json.dumps(claim)),
        )
        io.runs["qa"] = [dict(id="r", status="running", agent_id="agent-qa")]
        reply = self.home / "report.md"
        reply.write_text("all passed", encoding="utf-8")
        return io, item, reply

    def test_worker_submit_reuses_only_new_comment_readback(self):
        import dispatch_runtime

        for mode in ("new", "absent", "marked"):
            with self.subTest(mode=mode):
                io, item, reply = self.qa_assignment("t")
                if mode == "marked":
                    item["metadata"]["mtw_submit_comment"] = "t:wait_guard"
                events = []

                def cli(*args, stdin=None):
                    op = self.submit_event(args)
                    events.append(op)
                    if op == "comment":
                        self.assertEqual(stdin, "all passed")
                        return {"id": "report"}
                    return io.cli(*args)

                dispatch_runtime.worker_submit(cli, "qa", "t", "qa", "agent-qa", "wait_guard",
                                               comment_file=None if mode == "absent" else reply)
                comment = ["comment", "mtw_submit_comment"] if mode == "new" else []
                self.assertEqual(events, ["get", "runs"] + comment + [
                    "get", "runs", "mtw_result", "get", "runs",
                ])
                self.assertEqual(item["metadata"]["mtw_result"], "t:wait_guard")

    def test_worker_submit_confirms_lost_ack_without_repeating_writes(self):
        import dispatch_runtime

        io, item, reply = self.qa_assignment("t")
        events = []

        def cli(*args, stdin=None):
            op = self.submit_event(args)
            events.append(op)
            if op == "comment":
                return {"id": "c"}
            result = io.cli(*args)
            if op in ("mtw_submit_comment", "mtw_result"):
                raise RuntimeError("503 service unavailable")
            return result

        done = dispatch_runtime.worker_submit(cli, "qa", "t", "qa", "agent-qa", "retry", comment_file=reply)
        self.assertEqual(done["run"], "r")
        self.assertEqual(item["metadata"]["mtw_result"], "t:retry")
        self.assertEqual(events, ["get", "runs", "comment", "mtw_submit_comment", "get", "runs",
                                  "mtw_result", "get", "runs"])

    def test_worker_submit_never_overwrites_a_result_or_follows_a_replacement_run(self):
        import dispatch_runtime

        for fault in ("result", "retry", "late_retry"):
            with self.subTest(fault=fault):
                io, item, reply = self.qa_assignment("t")

                def cli(*args, stdin=None):
                    op = self.submit_event(args)
                    if op == "comment":
                        return {"id": "c"}
                    if op == ("mtw_result" if fault == "late_retry" else "mtw_submit_comment"):
                        if fault == "result":
                            item["metadata"]["mtw_result"] = "t:human"
                        else:
                            io.runs["qa"][0]["status"] = "failed"
                            io.runs["qa"].append(dict(id="retry", agent_id="agent-qa", status="running",
                                                     parent_task_id="r", attribution={"retry_of_task_id": "r"}))
                    return io.cli(*args)

                with patch.object(dispatch_runtime, "wake_dispatch") as wake, self.assertRaises(ValueError):
                    dispatch_runtime.worker_submit(cli, "qa", "t", "qa", "agent-qa", "retry", comment_file=reply)
                wake.assert_not_called()
                self.assertEqual(item["metadata"].get("mtw_result"),
                                 {"result": "t:human", "late_retry": "t:retry"}.get(fault))

    def test_worker_submit_rejects_invalid_comment_readback_or_run(self):
        import dispatch_runtime

        for fault, value in (
            ("mtw_submit_comment", "other"), ("mtw_ticket", "other"), ("mtw_consumed", "t"),
            ("id", "other"), ("assignee_id", "other"), ("status", "done"),
            ("labels", []), ("blocked_count", 1), ("run", []),
        ):
            with self.subTest(fault=fault):
                io, item, reply = self.qa_assignment("t")

                events = []

                def cli(*args, stdin=None):
                    op = self.submit_event(args)
                    events.append(op)
                    if op == "comment":
                        return {"id": "report"}
                    result = io.cli(*args)
                    if events[-2:] == ["mtw_submit_comment", "get"]:
                        # Only the marker read-back is stale. Another get would hide the conflict.
                        if fault == "run":
                            io.runs["qa"] = value
                        elif fault.startswith("mtw_"):
                            result["metadata"][fault] = value
                        else:
                            result[fault] = value
                    return result

                with self.assertRaises(ValueError):
                    dispatch_runtime.worker_submit(cli, "qa", "t", "qa", "agent-qa", "wait_guard", comment_file=reply)
                self.assertNotIn("mtw_result", events)
                self.assertNotIn("mtw_result", item["metadata"])

    def qa_closure(self, ticket, fault):
        import dispatch_runtime

        io, item, reply = self.qa_assignment(ticket)
        events = []

        def cli(*args, stdin=None):
            op = self.submit_event(args)
            events.append(op)
            if op == "comment":
                self.assertEqual(stdin, "all passed")
                return {"id": "report"}
            if op == "status":
                self.assertEqual(args[2:], ("qa", "done", "--no-start"))
            if op == "status" and fault == "failed" and events.count(op) == 1:
                raise RuntimeError("close failed")
            if op == "status" and fault == "ignored":
                return {"status": "done"}
            result = io.cli(*args)
            if fault == op and events.count(op) == 1:
                raise RuntimeError("response lost")
            if op == "mtw_submit_comment" and fault == "run_changed":
                io.runs["qa"][0]["id"] = "different"
            if op == "mtw_result" and fault == "reassigned":
                item["metadata"]["mtw_ticket"] = "next"
            if op == "status" and fault == "draft":
                item["metadata"]["mtw_intake_requests"] = json.dumps(dict(
                    version=1, ticket=ticket, items=[dict(id="d", kind="bug", title="bug", body="details")],
                ))
            return result

        def submit():
            return dispatch_runtime.worker_submit(cli, "qa", ticket, "qa", "agent-qa", "done", comment_file=reply)

        return item, events, submit

    def test_qa_done_resumes_only_missing_writes_after_partial_failure(self):
        ticket = "700.n7.qa.agent-qa"
        for fault in ("failed", "mtw_submit_comment", "mtw_result", "status"):
            with self.subTest(fault=fault):
                item, events, submit = self.qa_closure(ticket, fault)
                meta = item["metadata"]
                with self.assertRaises(RuntimeError):
                    submit()
                self.assertNotIn("mtw_consumed", meta)
                self.assertEqual(item["status"], "done" if fault == "status" else "in_progress")
                self.assertTrue(submit()["closed"])
                self.assertEqual(meta["mtw_result"], ticket + ":done")
                self.assertEqual(meta["mtw_consumed"], ticket)
                self.assertEqual(item["status"], "done")
                writes = [op for op in events if op not in ("get", "runs")]
                self.assertEqual(writes, ["comment", "mtw_submit_comment", "mtw_result"]
                                 + ["status"] * (2 if fault == "failed" else 1) + ["mtw_consumed"])
                for index, op in enumerate(events):
                    if op in ("mtw_submit_comment", "mtw_result", "status", "mtw_consumed"):
                        self.assertEqual(events[index + 1], "get")
                with self.assertRaises(ValueError):
                    submit()

    def test_qa_done_stops_on_stale_or_conflicting_readback(self):
        for fault in ("ignored", "reassigned", "draft", "run_changed", "prepared", "unrelated_done", "human", "unmarked"):
            with self.subTest(fault=fault):
                item, events, submit = self.qa_closure("t", fault)
                if fault == "prepared":
                    meta = item["metadata"]
                    meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), state="prepared"))
                if fault == "unrelated_done":
                    item["status"] = "done"
                if fault in ("human", "unmarked"):
                    item["metadata"]["mtw_result"] = "t:human" if fault == "human" else "t:done"
                with self.assertRaises(ValueError):
                    submit()
                self.assertNotIn("mtw_consumed", events)
                if fault not in ("ignored", "draft"):
                    self.assertNotIn("status", events)
                if fault == "run_changed":
                    self.assertNotIn("mtw_result", events)
                if fault in ("prepared", "unrelated_done", "human", "unmarked"):
                    self.assertNotIn("comment", events)

    def test_qa_preflight_submit_and_wait_guard_release_backoff(self):
        import dispatch_runtime
        import qa_paths
        from native_autopilots import qa_handoff_prompt

        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        io.autopilots["ap-qa_handoff"]["description"] = qa_handoff_prompt(cfg["native_scope"])
        io.ap_runs["ap-qa_handoff"][0]["triggered_at"] = io.ap_runs["ap-qa_handoff"][0]["created_at"]
        qa_ticket = "700.n7.qa.agent-qa"
        claim = dict(
            agent="agent-qa", role="qa", ticket=qa_ticket, run_id="qa-run-1", qa_paths=1,
            dispatch_wake=dict(control=cfg["control_issue"], rule="ap-qa_handoff", agent=cfg["dispatcher_agent"]),
        )
        item = io.add_issue(
            "qa-1", status="in_progress", assignee="agent-qa",
            labels=("mtw:type:qa-session",),
            metadata=dict(
                mtw_native_scope=cfg["native_scope"],
                mtw_ticket=qa_ticket,
                mtw_native_claim=json.dumps(claim),
            ),
        )
        item["workspace_id"] = cfg["workspace"]
        io.runs["qa-1"] = [dict(id="qa-run-1", status="running", agent_id="agent-qa")]
        comments = []
        statuses = []
        orig_cli = io.cli
        def cli(*args, stdin=None, **kwargs):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                            owner_id="owner", permission_mode="private")
            if args[:3] == ("issue", "comment", "add"):
                comments.append(stdin)
                return {"id": "c-qa"}
            if args[:2] == ("issue", "status"):
                statuses.append(args[3])
                item["status"] = args[3]
                return {}
            if args[:2] == ("autopilot", "trigger"):
                return {}
            return orig_cli(*args)

        pf = dispatch_runtime.worker_preflight(cli, "qa-1", qa_ticket, "qa", "agent-qa", now=io.now())
        self.assertEqual(pf["status"], "ready")
        for outcome, code in (("human", "save_read"), ("retry", "arbitrary")):
            with self.assertRaises(ValueError):
                dispatch_runtime.worker_submit(cli, "qa-1", qa_ticket, "qa", "agent-qa", outcome,
                                               qa_retry_reason=code, now=io.now())
        dispatch_runtime.worker_submit(cli, "qa-1", qa_ticket, "qa", "agent-qa", "retry",
                                       qa_retry_reason="save_read", now=io.now())
        self.assertEqual(item["metadata"].pop("mtw_qa_retry_reason"), qa_ticket + ":save_read")
        self.assertNotIn("mtw_qa_action", item["metadata"])
        item["metadata"].pop("mtw_result")
        reply = self.home / "qa-wait.md"
        reply.write_text("deploying", encoding="utf-8")
        res_wait = dispatch_runtime.worker_submit(
            cli, "qa-1", qa_ticket, "qa", "agent-qa", "awaiting_deploy",
            comment_file=str(reply), now=io.now(),
        )
        self.assertEqual(item["metadata"]["mtw_native_wait"], "deploy")
        self.assertEqual(item["metadata"]["mtw_result"], f"{qa_ticket}:awaiting_deploy")
        self.assertEqual(res_wait["wake"], "requested")

        # Reset for done closure
        item["metadata"].pop("mtw_result")
        item["metadata"]["mtw_native_claim"] = json.dumps(dict(claim, state="assigned"))
        done_reply = self.home / "qa-done.md"
        done_reply.write_text("all passed", encoding="utf-8")
        res_done = dispatch_runtime.worker_submit(
            cli, "qa-1", qa_ticket, "qa", "agent-qa", "done",
            comment_file=str(done_reply), now=io.now(),
        )
        self.assertTrue(res_done["closed"])
        self.assertEqual(item["metadata"]["mtw_consumed"], qa_ticket)
        self.assertEqual(statuses, ["done"])
        self.assertNotIn("mtw_native_wait", item["metadata"])

        # wait_guard exponential backoff on unchanged release vs normal backoff on changed release
        r1 = qa_paths.retry_record(None, "wait_guard", "t1", 1000, release="rel-a")
        self.assertEqual(r1["retry_at"] - 1000, 3600)
        r2_same = qa_paths.retry_record(r1, "wait_guard", "t2", 5000, release="rel-a")
        self.assertEqual(r2_same["retry_at"] - 5000, 14400)  # 3600 * 2^2 (extra step for unchanged static guard)
        r2_new = qa_paths.retry_record(r1, "wait_guard", "t2", 5000, release="rel-b")
        self.assertEqual(r2_new["retry_at"] - 5000, 7200)

    def test_verify_deliver_and_ci_auto_comment_and_mergeability_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            # 1. deliver --auto-comment posts comment before reporting published
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:deliver", ticket="710.n7.verify." + verify.VER_ID)
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-d"))
            io.runs[verify.ISSUE_ID].append(dict(id="run-d", status="running", agent_id=verify.VER_ID))
            comments = []
            orig_cli = io.cli
            def cli_rec(*args, stdin=None, **kwargs):
                if args[:3] == ("issue", "comment", "add"):
                    comments.append(stdin)
                    return {"id": "c1"}
                return orig_cli(*args)
            io.cli = cli_rec
            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            res_del = verifier.deliver(auto_comment=True)
            self.assertEqual(res_del["outcome"], "published")
            self.assertTrue(res_del["comment_posted"])
            self.assertEqual(len(comments), 1)
            self.assertIn("mtw:verify:deliver", comments[0])

            # 2. ci --auto-comment polls through transient mergeability_unknown -> MERGEABLE -> merges & comments
            claim2, meta2 = fixture._seed_issue(io, stage="mtw:verify:ci", ticket="711.n7.verify." + verify.VER_ID)
            meta2["mtw_native_claim"] = json.dumps(dict(claim2, run_id="run-c"))
            io.runs[verify.ISSUE_ID] = [dict(id="run-c", status="running", agent_id=verify.VER_ID)]
            io.issues[verify.CTRL_ID]["metadata"][verify.MERGE_SLOT_KEY] = json.dumps(dict(
                scope=io.scope, issue=verify.ISSUE_ID, pr=910,
                commit=verify.SHA_COMMIT, base=verify.SHA_BASE,
                ticket="711.n7.verify." + verify.VER_ID, verify=verify.VER_ID,
            ))
            io.gh_state["pr_checks"] = [dict(name="Skill validation", state="SUCCESS")]
            views = [
                dict(number=910, state="OPEN", isDraft=False, baseRefName=verify.BRANCH,
                     headRefName=f"fix/issue-{verify.ISSUE_ID}", headRefOid=verify.SHA_COMMIT, isCrossRepository=False,
                     mergeable="UNKNOWN", mergeStateStatus="UNKNOWN", url="https://example/pull/910"),
                dict(number=910, state="OPEN", isDraft=False, baseRefName=verify.BRANCH,
                     headRefName=f"fix/issue-{verify.ISSUE_ID}", headRefOid=verify.SHA_COMMIT, isCrossRepository=False,
                     mergeable="MERGEABLE", mergeStateStatus="CLEAN", url="https://example/pull/910"),
                dict(number=910, state="MERGED", isDraft=False, baseRefName=verify.BRANCH,
                     headRefName=f"fix/issue-{verify.ISSUE_ID}", headRefOid=verify.SHA_COMMIT, isCrossRepository=False,
                     mergeCommit=dict(oid=verify.SHA_MERGED), url="https://example/pull/910"),
            ]
            orig_gh = io.gh
            io.gh_state["ref_sha"] = verify.SHA_TIP
            io.gh_state["compare"][f"{verify.SHA_BASE}...{verify.SHA_TIP}"] = {"status": "ahead"}
            io.gh_state["pr_view"]["910"] = dict(views[1])
            def gh_poll(*args, **kwargs):
                if args[:2] == ("pr", "view"):
                    return views.pop(0) if len(views) > 1 else views[0]
                return orig_gh(*args, **kwargs)
            io.gh = gh_poll
            io.git_state["ancestors"].add((verify.SHA_MERGED, verify.SHA_TIP))
            with patch("native_verify.time.sleep") as mock_sleep:
                res_ci = verifier.ci(auto_comment=True)
            self.assertEqual(mock_sleep.call_count, 1)
            self.assertEqual(res_ci["outcome"], "awaiting_merge")
            self.assertTrue(res_ci["comment_posted"])
            self.assertEqual(len(comments), 2)
            self.assertIn("MERGED", comments[1])

    def test_stage2_upstream_parent_baseline_avoids_false_human_and_requires_baseline_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            work = home / "work"
            work.mkdir()
            io = verify.FakeVerifyIO(work)
            fixture = verify.NativeVerifyTests()
            ticket = "810.n8.verify." + verify.VER_ID
            claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-2", ticket=ticket)
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-s2"))
            io.runs[verify.ISSUE_ID].append(dict(id="run-s2", status="running", agent_id=verify.VER_ID))
            parent_sha = "d" * 40
            merged = verify.SHA_MERGED
            io.gh_state["pr_view"]["910"] = dict(
                state="MERGED", baseRefName=verify.BRANCH,
                headRefOid=verify.SHA_COMMIT, mergeCommit=dict(oid=merged), isCrossRepository=False,
            )
            io.git_state.update(fetch_head=merged, branch="", head=merged, tree=verify.SHA_MERGED_TREE, head_tree=verify.SHA_MERGED_TREE)
            orig_git = io.git
            def git_with_parent(cwd, *args, check=True):
                if args == ("rev-parse", f"{merged}^1"):
                    return 0, parent_sha, ""
                if args[:2] == ("worktree", "add"):
                    Path(args[3]).mkdir(parents=True, exist_ok=True)
                    return 0, "", ""
                if args[:2] == ("worktree", "remove"):
                    return 0, "", ""
                return orig_git(cwd, *args, check=check)
            io.git = git_with_parent

            verifier = fixture._make_verifier(io)
            verifier.runtime_home = home
            spec = home / "checks.json"
            spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))

            plan = verifier.stage2_plan()
            self.assertEqual(plan["outcome"], "ready")
            self.assertEqual(plan["parent"], parent_sha)

            # Case 1: command fails on merged, PASSES on parent -> real regression -> ok=False, no receipt
            def run_cmd_reg(cwd, cmd, log_file, timeout=3600):
                Path(log_file).write_text("output\n", encoding="utf-8")
                is_parent = "_parent_baseline" in str(cwd)
                return (0 if is_parent else 1), 0.1, "fail"
            io.run_cmd = run_cmd_reg
            reg = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs1", allow_upstream_baseline=True)
            self.assertFalse(reg["ok"])
            self.assertFalse(reg["upstream_baseline_matched"])

            # Case 2: command fails on BOTH merged and parent -> receipt recorded with upstream_failed
            def run_cmd_up(cwd, cmd, log_file, timeout=3600):
                Path(log_file).write_text("same upstream error\n", encoding="utf-8")
                return 1, 0.1, "same upstream error"
            io.run_cmd = run_cmd_up
            up = verifier.run_checks(checks_file=spec, evidence_dir=home / "logs2", allow_upstream_baseline=True)
            self.assertTrue(up["ok"])
            self.assertTrue(up["upstream_baseline_matched"])

            # Finalize WITHOUT baseline_report must be rejected!
            no_rep = verifier.finalize(tested_shas=merged)
            self.assertEqual(no_rep["outcome"], "human")
            self.assertIn("missing_upstream_baseline_report", no_rep["reasons"])

            # Finalize WITH baseline_report against parent_sha succeeds and files [基线回归]
            rep_file = home / "baseline.json"
            rep_file.write_text(json.dumps(dict(
                ticket=ticket,
                base=parent_sha,
                command="pytest",
                environment="windows",
                baseline={"tests/test_up.py::test_symlink": "PermissionError: WinError 5"},
                targets={verify.SHA_MERGED_TREE: {"tests/test_up.py::test_symlink": "PermissionError: WinError 5"}},
            )), encoding="utf-8")
            with patch("baseline_regression.tracking_issue", return_value=dict(id="b-track", identifier="BMTX-999")):
                fin = verifier.finalize(tested_shas=merged, baseline_report=str(rep_file))
            self.assertEqual(fin["outcome"], "passed")
            self.assertEqual(fin["baseline_issue"], "BMTX-999")
