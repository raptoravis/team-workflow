"""End-to-end contracts for bounded QA reads, retries and worker context."""
import json
from pathlib import Path, PurePosixPath
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
import dispatch_runtime
import instructions
import qa_history
import qa_paths
import worker_context
from test_native_dispatch import FakeIO, SHA_TIP, make_config, nd
from test_qa_paths import catalog, dispatch, path, sessions


class QAProgress(unittest.TestCase):
    @with_handbook
    def test_only_scoped_code_audit_skips_the_browser_handbook(self):
        scope = "scope"
        claim = dict(role="qa", qa_paths=1)
        item = dict(creator_type="agent", title="mtw:[explore] refactor:tools-checks",
                    metadata=dict(mtw_native_scope=scope),
                    description=f"MTW_QA_SESSION {scope} nonce\n{nd.budget_line('refactor')}")

        def guide(row):
            context = {}
            instructions.doki_qa_guide(row, claim, scope, "/repo", PurePosixPath("/scripts"), context=context)
            return context

        with patch.object(instructions, "_legacy_handbook", side_effect=AssertionError("not a browser task")):
            self.assertNotIn("qa_handbook", guide(item))
        for change in (dict(title="mtw:[explore] ordinary"),
                       dict(description=f"MTW_QA_SESSION {scope} nonce\n{nd.budget_line('sweep')}"),
                       dict(description=item["description"] + "\n" + nd.budget_line("standard"))):
            self.assertIn("qa_handbook", guide(dict(item, **change)))
        with self.assertRaises(ValueError):
            guide(dict(item, description=item["description"] + "\nMTW_QA_POLICY invalid"))

    def test_pinned_context_and_window_are_read_together_only_after_ownership_checks(self):
        io = catalog([path()])
        dispatch(io)
        item, = sessions(io)
        item.update(workspace_id=io.config["workspace"], pinned_comments=[dict(id="first")])
        args = SimpleNamespace(role="qa", issue=item["id"], workspace=item["workspace_id"],
                               project=item["project_id"], scope=io.scope, agent=item["assignee_id"])
        roots = [dict(id="first", content="pinned evidence", author_type="member")]
        roots.extend(dict(id=f"bot-{n}", content="update") for n in range(7))
        barrier = threading.Barrier(2, timeout=3)
        def read(*args):
            if args[:3] == ("issue", "comment", "list"):
                barrier.wait()
                return roots
            if args[:3] == ("issue", "get", "ctrl-1"):
                barrier.wait()
            return io.cli(*args)
        with patch.object(nd.multica_api, "is_real_cli", return_value=True):
            found = worker_context.context(read, args)
            self.assertEqual(found["control"]["id"], "ctrl-1")
            self.assertEqual(found["threads"][0], dict(id="first", preview="pinned evidence", pinned=True, human=True))
            with patch.dict(io.issues["ctrl-1"], project_id="foreign"):
                changed = worker_context.context(read, args)
                self.assertTrue(changed["control_unavailable"])
                self.assertNotIn("control", changed)
            with patch.dict(item, assignee_id="replacement"), patch.object(worker_context, "recent_threads") as extra:
                with self.assertRaises(ValueError):
                    worker_context.context(read, args)
                extra.assert_not_called()

    def test_active_qa_reads_runs_only_and_clears_timer_only_for_real_ready_preflight(self):
        io = catalog([path()])
        dispatch(io)
        item, = sessions(io)
        iid, meta = item["id"], item["metadata"]
        ticket, agent = meta["mtw_ticket"], item["assignee_id"]
        io.calls.clear()
        # The handoff lane only settles existing work. A separate planning pass
        # must still hydrate open sessions to avoid a duplicate path.
        nd.NativeDispatcher(io.config, mode="qa_handoff", io=io).run()
        self.assertNotIn(("issue", "get", iid), io.calls)
        self.assertEqual(io.calls.count(("issue", "runs", iid, "--active")), 1)
        meta["mtw_native_deploy_wait"] = json.dumps(dict(tip=SHA_TIP, since=1, count=1))
        dispatch_runtime.worker_preflight(io.cli, iid, ticket, "qa", agent, now=io.now())
        current = json.loads(meta["mtw_native_preflight"])
        self.assertEqual(current["status"], "ready")
        for drift in (dict(status="blocked"), dict(ticket="other"), dict(agent="peer"), dict(run="earlier")):
            meta["mtw_native_preflight"] = json.dumps(current | drift)
            dispatch(io)
            self.assertIn("mtw_native_deploy_wait", meta)
        meta["mtw_native_preflight"] = json.dumps(current)
        with patch.dict(meta, mtw_native_wait="deploy"):
            dispatch(io)
            self.assertIn("mtw_native_deploy_wait", meta)
        io.runs[iid].append(dict(id="other", status="running", agent_id="other"))
        dispatch(io)
        self.assertIn("mtw_native_deploy_wait", meta)
        io.runs[iid].pop()
        dispatch(io)
        self.assertNotIn("mtw_native_deploy_wait", meta)
        meta["mtw_result"] = ticket + ":wait_fixture"
        io.runs[iid][0]["status"] = "completed"
        dispatch(io)
        self.assertEqual(meta["mtw_consumed"], ticket)
        self.assertEqual(json.loads(meta["mtw_qa_retry"])["reason"], "wait_fixture")

    def test_same_supplemental_runner_cannot_repeatedly_skip_backoff(self):
        io = catalog([path("account-profile")], fid="account-settings-privacy")
        io.agents[0]["instructions"] += "\n" + "\n".join(
            [qa_paths.FIXED_MARKER, qa_paths.ISOLATED_MARKER, qa_paths.ACCOUNT_PROFILE_MARKER])
        dispatch(io)
        item, = sessions(io)
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        self.assertEqual(json.loads(meta["mtw_native_claim"])["supplemental_case"], "account-profile")
        meta["mtw_result"] = ticket + ":wait_guard"
        io.runs[item["id"]][0]["status"] = "completed"
        dispatch(io)
        retry = json.loads(meta["mtw_qa_retry"])
        self.assertEqual(retry["supplemental_case"], "account-profile")
        self.assertGreater(retry["retry_at"], io.now().timestamp())
        self.assertEqual(dispatch(io)["dispatched"], 0)
        self.assertEqual(meta["mtw_ticket"], ticket)
        io.now_dt = io.now_dt.fromtimestamp(retry["retry_at"], io.now_dt.tzinfo)
        self.assertEqual(dispatch(io)["dispatched"], 1)
        self.assertNotEqual(meta["mtw_ticket"], ticket)

    @with_handbook
    def test_guide_uses_verified_claim_and_no_extra_remote_read(self):
        io = catalog([path("account-profile")], fid="account-settings-privacy")
        io.agents[0]["instructions"] += "\n" + "\n".join(
            [qa_paths.FIXED_MARKER, qa_paths.ISOLATED_MARKER, qa_paths.ACCOUNT_PROFILE_MARKER])
        dispatch(io)
        item, = sessions(io)
        item["workspace_id"] = io.config["workspace"]
        args = SimpleNamespace(role="qa", issue=item["id"], workspace=item["workspace_id"],
                               project=item["project_id"], scope=io.scope, agent=item["assignee_id"])
        io.calls.clear()
        initial = worker_context.context(io.cli, args)
        calls = io.calls.copy()
        io.calls.clear()
        args.doki_repo = "D:/QA repo"
        result = worker_context.context(io.cli, args)
        self.assertEqual(io.calls, calls)
        guide = result.pop("qa_guide")
        common = result.pop("qa_handbook")
        self.assertIn('openQA("D:/QA repo"', common)
        self.assertNotIn("--case account-profile", common)
        self.assertEqual(result, initial)
        self.assertIn('--repo-dir "D:/QA repo" --case account-profile', guide)
        self.assertNotIn("browser-session-exchange", guide)
        self.assertNotIn("sandbox-reload", guide)
        item["metadata"]["mtw_consumed"] = result["ticket"]
        with patch.object(instructions, "doki_qa_guide") as choose:
            with self.assertRaises(ValueError):
                worker_context.context(io.cli, args)
            choose.assert_not_called()

    @with_handbook
    def test_guide_has_closed_keys_and_isolated_paths_require_matching_ticket(self):
        scripts = PurePosixPath("/qa/scripts")
        claim = dict(role="qa", qa_paths=1)
        scope = "test"
        def guide(feature, key, *, profile="gameplay", requires=(), change=None, extra="", identifier="test"):
            data = dict(id=key, profile=profile, requires=list(requires))
            item = dict(creator_type="agent", identifier=identifier, metadata=dict(mtw_native_scope=scope),
                        description=f"MTW_QA_SESSION {scope} nonce\n{qa_paths.marker(data)}\n"
                                    f"- 功能 ID：`{feature}`\n{extra}")
            return instructions.doki_qa_guide(item, claim | (change or {}), scope, "/repo", scripts)
        guides = instructions._doki_guides("/repo", scripts)
        for (fid, pid), (case, req) in qa_paths._SUPPLEMENTAL.items():
            with self.subTest(case=case):
                self.assertEqual(guide(fid, pid, requires=req), guides[case].strip())
                self.assertFalse(guide(fid, pid, requires=["paid"]))
                self.assertFalse(guide(fid, pid, requires=req, change=dict(supplemental_case="other")))
        for fid, (case, paths, req) in qa_paths._ISOLATED.items():
            if case not in guides:
                continue
            with self.subTest(case=case):
                pid, = paths
                self.assertFalse(guide(fid, pid))
                self.assertEqual(guide(fid, pid, change=dict(isolated_case=case)), guides[case].strip())
                self.assertFalse(guide(fid, pid, change=dict(isolated_case="other")))
        for k, details in guides.items():
            if isinstance(k, tuple):
                with self.subTest(key=k):
                    issue = {"sandbox-reload": "DOKI-207", "fallback-action": "DOKI-343"}.get(k[1], "test")
                    self.assertEqual(guide(*k, identifier=issue), details.strip())
                    self.assertFalse(guide(*k, extra="- 功能 ID：`another`", identifier=issue))
                    self.assertFalse(guide(*k, change=dict(role="dev"), identifier=issue))
                    self.assertFalse(guide("other", k[1], identifier=issue))
                    if issue != "test":
                        self.assertFalse(guide(*k))
        self.assertFalse(guide("legacy", "unknown", extra="--case account-profile"))

    @with_handbook
    def test_installed_prompt_and_one_procedure_are_smaller_than_the_reference_catalog(self):
        scope = dict(repository=qa_paths.DOKI[0], branch=qa_paths.DOKI[1])
        repo, scripts = Path.cwd(), Path.cwd() / "scripts"
        common = instructions.doki_qa_instructions(scope, repo, scripts, full=False)
        reference = instructions.doki_qa_instructions(scope, repo, scripts)
        guides = instructions._doki_guides(repo, scripts)
        self.assertLess(len(common) + max(map(len, guides.values())), len(reference) * .5)
        self.assertEqual([s for s in common.splitlines() if s.startswith("MTW_")],
                         [s for s in reference.splitlines() if s.startswith("MTW_")])
        for guard in ("不得发起真实支付", "禁止手动删档", "不借个人登录态", "qa_guide"):
            self.assertIn(guard, common)


class ClosedHistory(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.io = catalog([path("one"), path("two")])
        dispatch(self.io)
        self.item = sessions(self.io)[0]
        self.item.update(status="done", revision=3, assignee_id=None)
        self.item["description"] += "\nprivate-should-not-be-saved"
        self.io.runs[self.item["id"]][0]["status"] = "completed"

    def prepare(self, *, dry=False):
        d = nd.NativeDispatcher(self.io.config, mode="qa", io=self.io, dry_run=dry)
        d.runtime_home, d.require_live_trigger = self.home, True
        d._inspect_pools()
        self.io.calls.clear()
        rows = [i for i in d._list_issues(include_closed=True) if i["id"] == self.item["id"]]
        d._qa_history_hints = qa_history.prepare(d, rows)
        reads = self.io.calls.count(("issue", "get", self.item["id"]))
        target = d._select_next_qa_target(SHA_TIP, rows)
        return reads, target["path"]["id"] if target else None

    def test_warm_history_preserves_order_and_never_hides_reopened_or_changed_work(self):
        self.assertEqual(self.prepare(), (1, "two"))
        cache, = self.home.glob("dispatch-qa-history-*.json")
        raw = cache.read_text(encoding="utf8")
        for value in ("private-should-not-be-saved", self.item["id"], "gameplay-dialogue", "one", "玩法"):
            self.assertNotIn(value, raw)
        self.assertEqual(self.prepare(), (0, "two"))
        self.assertEqual(self.prepare(dry=True), (1, "two"))
        self.item["description"] = self.item["description"].replace('"one"', '"two"')
        self.item["revision"] += 1
        self.assertEqual(self.prepare(), (1, "one"))
        # A manual path edit without matching structured metadata is reread each pass.
        self.assertEqual(self.prepare(), (1, "one"))
        self.item["status"] = "todo"
        self.assertEqual(self.prepare(), (1, None))
        self.assertEqual(self.prepare(), (1, None))

    def test_corrupt_missing_or_racing_evidence_forces_real_read(self):
        self.prepare()
        cache, = self.home.glob("dispatch-qa-history-*.json")
        cache.write_text("{", encoding="utf8")
        self.assertEqual(self.prepare(), (1, "two"))
        self.item.pop("revision")
        self.assertEqual(self.prepare(), (1, "two"))
        self.item["revision"] = 4
        original = self.io.cli
        def raced(*args, **kw):
            if args == ("issue", "get", self.item["id"]):
                self.item["revision"] += 1
            return original(*args, **kw)
        with patch.object(self.io, "cli", side_effect=raced):
            self.assertEqual(self.prepare(), (1, "two"))
        self.assertEqual(self.prepare(), (1, "two"))
        self.assertEqual(self.prepare(), (0, "two"))
        self.item["revision"] += 1
        with patch.object(qa_history, "save", side_effect=OSError):
            self.assertEqual(self.prepare(), (1, "two"))
        self.assertEqual(self.prepare(), (1, "two"))


class WorkerAdmission(unittest.TestCase):
    def test_live_only_pass_skips_capacity_reads_but_todo_or_unconfirmed_work_keeps_them(self):
        for change in ("", "blocked", "todo", "report", "missing", "other", "mixed"):
            with self.subTest(change=change):
                io = FakeIO(make_config())
                io._cli = io.cli
                d = nd.NativeDispatcher(io.config, mode="dev", io=io)
                d.runtime_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                for i in range(3):
                    iid = f"bug-{i}"
                    ticket = f"100.n{i}.dev.agent-dev"
                    claim = dict(ticket=ticket, agent="agent-dev", run_id=f"run-{i}", role="dev", state="assigned")
                    item = io.add_issue(iid, status="in_progress", assignee="agent-dev",
                                        labels=("mtw:type:bug", nd.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                                        metadata=dict(mtw_native_scope=io.scope, mtw_ticket=ticket,
                                                      mtw_native_claim=json.dumps(claim)))
                    io.runs[iid].append(dict(id=claim["run_id"], agent_id=claim["agent"], status="running"))
                if change == "blocked":
                    io.add_issue("hold", status="blocked", labels=("mtw:type:bug", nd.QA_BUG_SOURCE_LABEL),
                                 metadata=dict(mtw_native_scope=io.scope))
                elif change == "todo":
                    io.add_issue("ready", labels=("mtw:type:bug", nd.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                                 metadata=dict(mtw_native_scope=io.scope))
                elif change == "report":
                    item["metadata"]["mtw_result"] = ticket + ":retry"
                elif change == "missing":
                    io.runs[iid].clear()
                elif change == "other":
                    io.runs[iid][0]["id"] = "other"
                elif change == "mixed":
                    io.runs[iid].append(dict(id="other", agent_id="other", status="running"))
                with patch.object(nd.multica_api, "is_real_cli", return_value=True), patch.object(nd.time, "sleep"):
                    result = d.run()
                self.assertEqual(("agent", "list") in io.calls, change not in ("", "blocked"))
                self.assertEqual(result["dispatched"], int(change == "todo"))
                self.assertEqual(d._running_snapshot, {})
                if change in ("", "blocked"):
                    self.assertEqual(result["waiting"], 3)
                    self.assertEqual(len([c for c in io.calls if c[:2] == ("issue", "runs")]), 3)
                    self.assertFalse(any(c[0] in ("agent", "runtime") for c in io.calls))

    def test_reported_workers_overlap_status_reads_and_refresh_after_the_shared_exit_grace(self):
        io = FakeIO(make_config())
        d = nd.NativeDispatcher(io.config, mode="dev", io=io)
        d.runtime_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        rows, claims = [], []
        for iid in ("a", "b"):
            ticket = f"100.{iid}.dev.agent-dev"
            claim = dict(ticket=ticket, role="dev", agent="agent-dev", run_id=iid, state="assigned")
            claims.append(claim)
            rows.append(io.add_issue(iid, status="in_progress", assignee=claim["agent"],
                                     metadata=dict(mtw_ticket=ticket, mtw_native_claim=json.dumps(claim),
                                                   mtw_native_scope=io.scope, mtw_result=ticket + ":retry")))
            io.runs[iid].append(dict(id=iid, agent_id="agent-dev", status="running"))
        barrier = threading.Barrier(2, timeout=3)
        original = d._issue_runs

        def read(iid, *, active):
            barrier.wait()
            return original(iid, active=active)

        def finish(_):
            for row in rows:
                io.runs[row["id"]][0]["status"] = "completed"

        with patch.object(nd.multica_api, "is_real_cli", return_value=True), patch.object(d, "_issue_runs", read):
            active = d._claim_activity(rows)
        with patch.object(nd.time, "sleep", side_effect=finish) as grace:
            for item, claim in zip(rows, claims):
                status, run = d._recover_or_wait_claim(item, claim, active[item["id"]])
                self.assertEqual((status, run["status"]), ("terminal", "completed"))
            grace.assert_called_once()
        self.assertEqual(d.writes, 0)

    def test_load_overlaps_instruction_reads_and_bad_nodes_do_not_exclude_healthy_peers(self):
        io = FakeIO(make_config())
        d = nd.NativeDispatcher(io.config, mode="dev", io=io)
        d.runtime_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        original = io.cli
        barrier = threading.Barrier(2, timeout=3)
        def cli(*args, **kwargs):
            cmd = args[:2]
            if cmd == ("agent", "list"):
                return [{k: v for k, v in row.items() if k != "instructions"} for row in io.agents]
            if cmd == ("agent", "get"):
                if args[2] == "agent-dev":
                    barrier.wait()
                if args[2] == "agent-review":
                    raise RuntimeError("unavailable")
                row = next(a for a in io.agents if a["id"] == args[2])
                return dict(row, runtime_id="moved") if args[2] == "agent-verify" else row
            if cmd == ("agent", "tasks") and args[2] == "agent-dev":
                barrier.wait()
            return original(*args, **kwargs)
        with patch.object(io, "cli", side_effect=cli):
            d._inspect_pools()
        self.assertEqual(d._select_worker("dev")["id"], "agent-dev")
        self.assertIsNone(d._select_worker("review"))
        self.assertIsNone(d._select_worker("verify"))

    def test_review_candidate_mismatch_stops_before_ready_write(self):
        io = FakeIO(make_config())
        claim = dict(ticket="t", agent="agent-review", role="review", input="old", state="assigned", run_id="run")
        item = io.add_issue("review", status="in_review", assignee="agent-review", labels=("mtw:review:pending",),
                            metadata=dict(mtw_native_claim=json.dumps(claim), mtw_candidate="new", mtw_ticket="t"))
        io.runs["review"].append(dict(id="run", status="running", agent_id="agent-review"))
        with self.assertRaisesRegex(ValueError, "candidate"):
            dispatch_runtime.worker_preflight(io.cli, "review", "t", "review", "agent-review")
        self.assertNotIn("mtw_native_preflight", item["metadata"])
        item["metadata"].update(mtw_candidate="old", mtw_result="t:approved")
        with self.assertRaisesRegex(ValueError, "already reported"):
            dispatch_runtime.worker_preflight(io.cli, "review", "t", "review", "agent-review")
        self.assertNotIn("mtw_native_preflight", item["metadata"])

    def test_preflight_readback_honors_a_late_human_hold_without_an_extra_get(self):
        io = FakeIO(make_config())
        claim = dict(ticket="t", agent="agent-dev", role="dev", state="assigned", run_id="run")
        item = io.add_issue("work", status="in_progress", assignee="agent-dev",
                            metadata=dict(mtw_native_claim=json.dumps(claim), mtw_ticket="t"))
        io.runs["work"].append(dict(id="run", status="running", agent_id="agent-dev"))
        def cli(*args):
            result = io.cli(*args)
            if args[:3] == ("issue", "metadata", "set"):
                item["labels"].append(dict(name="mtw:need-human"))
            return result
        with self.assertRaises(ValueError):
            dispatch_runtime.worker_preflight(cli, "work", "t", "dev", "agent-dev")
        self.assertEqual(io.calls.count(("issue", "get", "work")), 2)
        self.assertNotIn("mtw_result", item["metadata"])
