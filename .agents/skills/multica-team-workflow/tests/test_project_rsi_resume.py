"""Ticket continuity, technical queue, privacy and cross-machine restart contracts."""

from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi_resume as recovery
import project_rsi_cases as cases
import qa_read_health as health
import qa_paths
import rsi_queue
import test_project_rsi as fixtures


class ReadHealth(unittest.TestCase):
    def test_multi_session_counts_and_private_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            run, sha = "1"*36, "a"*40
            (root/"logs").mkdir()
            path = root/"logs"/("backend-" + sha[:12] + ".log")
            path.write_bytes(b"TimeoutError\n" + b"x"*70000 + b"TimeoutError Cookie=private\nETIMEDOUT /?token=private")
            counts = dict.fromkeys(health.COUNTERS, 0)
            for i in range(2):
                health.collect(root, run, sha, dict(counts, slots_failed=1))
            report = health.report(run, root=root)
            self.assertTrue(health.read_failure(report))
            self.assertEqual(report["logs"]["backend"], dict(TimeoutError=1, ETIMEDOUT=1))
            self.assertNotIn("private", json.dumps(report))
            health.collect(root, run, sha, dict(counts, writes=1))
            self.assertFalse(health.read_failure(health.report(run, root=root)))
            for extra in (dict(query="private"), dict(writes=False), dict(pack_ok=-1)):
                with self.assertRaises(ValueError):
                    health.collect(root, run, sha, {**counts, **extra})
            self.assertIsNone(health.report("../outside", root=root))
            self.assertIsNone(health.report("3"*36, root=root))


class Resume(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.ProjectRSI()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.state.update(repository=qa_paths.DOKI[0])
        scope = cases.scope_digest(f.state)
        item = self.item = f.issue
        item.update(status="in_progress", assignee_id=None, labels=item["labels"][:-1])
        item["description"] = ('MTW_QA_SESSION ' + scope + ' x\nMTW_QA_PATH '
                               '{"id":"save-recover","profile":"gameplay","requires":[]}\n- 功能 ID：\x60save-resume\x60')
        m = item["metadata"]
        m.pop("mtw_pending_human_notice")
        f.run.update(status="completed")
        f.state["embedded"]["pools"]["qa"].append(dict(id="other", runtime_id="rt2"))
        self.runs = [dict(f.run, id=rid, created_at=f.at(t)) for rid, t in [("a",-51),("b",-50),("run",-49)]]
        self.notice = dict(ticket=f.ticket, run="run", scope=scope, issue=item["id"], owner="qa", consume=True,
                           reason="qa_resume_exhausted", id="1"*32, status="in_progress")
        claim = dict(ticket=f.ticket, run_id="run", agent="qa", role="qa", state="assigned", qa_paths=1)
        resume = dict(issue=item["id"], ticket=f.ticket, run="run", daemon="mac", count=3, read_only=["a","b","run"])
        reads = dict(ticket=f.ticket, run="run", safe=True, release="old",
                     counts=dict(dict.fromkeys(health.COUNTERS, 0), slots_failed=3))
        m.update(mtw_native_scope=scope, mtw_result=f.ticket+":retry", mtw_submit_comment=f.ticket+":retry",
                 mtw_native_claim=json.dumps(claim), mtw_qa_resume=json.dumps(resume), mtw_rsi_pending=json.dumps(self.notice),
                 mtw_qa_retry_reason=f.ticket+":save_read", mtw_qa_reads=json.dumps(reads))
        self.case = dict(issue="i", status="diagnosed", at=1, fingerprint=cases.fingerprint(item), analysis_run="analysis",
                         packet=dict(facts=dict(m), description_digest=cases.digest(item["description"])),
                         application="diagnosis_recorded", report=dict(action="wait"))
        self.data = dict(scope=scope, cases={"c":self.case})
        self.enterContext(patch.object(recovery, "control", return_value=({}, None)))
        self.enterContext(patch.object(recovery, "recovery_worker", return_value=True))
        self.enterContext(patch.object(recovery, "healthy_save", return_value="healthy"))
        self.enterContext(patch.object(recovery, "_live_releases", return_value=dict(qa="b"*24, dispatch="b"*24)))

    def api(self, *args):
        if args[:2] == ("runtime","list"):
            return [dict(id="rt", daemon_id="mac"), dict(id="rt2", daemon_id="pc")]
        if args[:2] == ("issue","runs"):
            return deepcopy(self.runs)
        if args[:3] == ("issue","metadata","delete"):
            self.f.writes.append(args)
            del self.item["metadata"][args[-1]]
            return
        return self.f.api(*args)

    def recover(self):
        return recovery.recover(self.f.home, self.f.state, {"release":"b"*24}, self.data, "c", self.api, lambda: None)

    def test_queue_admission_checks_origin_run_and_decisions(self):
        d = SimpleNamespace(pools=self.f.state["embedded"]["pools"], scope=self.data["scope"],
                            project="p", excluded_labels=set())
        item = deepcopy(self.item)
        item["assignee_id"] = "qa"
        meta = item["metadata"]
        del meta[rsi_queue.PENDING]
        self.assertTrue(rsi_queue.eligible(d, item, self.notice))
        for changes in (dict(mtw_qa_action=self.f.ticket+":billing"), dict(mtw_qa_resume="bad"),
                        dict(mtw_result=self.f.ticket+":human"), dict(mtw_submit_comment="other"),
                        dict(mtw_qa_resume=json.dumps(dict(json.loads(meta["mtw_qa_resume"]), run="changed")))):
            self.assertFalse(rsi_queue.eligible(d, dict(item, metadata={**meta, **changes}), self.notice))

    def prepared_restart(self):
        import test_qa_paths as qa
        io = qa.catalog([qa.path("slot-selection")], fid="save-resume")
        qa.dispatch(io)
        item, = qa.sessions(io)
        m = item["metadata"]
        io.runtimes.append(dict(io.runtimes[0], id="rt-2", daemon_id="daemon-2"))
        io.agents.append(dict(io.agents[0], id="spare", runtime_id="rt-2"))
        pool = io.config["pools"]["qa"]
        pool.insert(0, dict(pool[0], id="spare", runtime_id="rt-2"))
        for i in range(3):
            if i:
                qa.dispatch(io)
            ticket = m["mtw_ticket"]
            run = io.runs[item["id"]][-1]
            run.update(status="completed", runtime_id="rt-1", issue_id=item["id"],
                       workspace_id=io.config["workspace"], created_at=f"2026-12-18T12:00:0{i}Z")
            m["mtw_result"] = m["mtw_submit_comment"] = ticket + ":retry"
            m["mtw_qa_retry_reason"] = ticket + ":save_read"
            m["mtw_qa_reads"] = json.dumps(dict(ticket=ticket, run=run["id"], safe=True,
                                               counts=dict(dict.fromkeys(health.COUNTERS, 0), slots_failed=3)))
            with patch.object(rsi_queue, "available", return_value=True):
                qa.dispatch(io)
        self.assertTrue(rsi_queue.pending(item))
        self.assertEqual(len(qa_paths.exhausted_resume(item)["read_only"]), 3)
        intent = dict(ticket=ticket, original_run=run["id"], description=cases.digest(item["description"]),
                      restart=dict(agent="spare", daemon="daemon-2"))
        cases.save(self.f.home / cases.JOURNAL, dict(scope=io.scope, cases={"c":dict(issue=item["id"], resume_intent=intent)}))
        item.update(status="todo", assignee_id=None)
        del m[rsi_queue.PENDING]
        original = qa.nd.NativeDispatcher._qa_restart

        def lookup(dispatcher, current, resume):
            with patch.object(dispatcher, "runtime_home", self.f.home):
                return original(dispatcher, current, resume)

        return qa, io, item, lookup

    def test_dispatch_routes_three_read_failures_then_pins_new_machine(self):
        qa, io, item, lookup = self.prepared_restart()
        m = item["metadata"]
        with patch.object(qa.nd.NativeDispatcher, "_qa_restart", lookup):
            qa.dispatch(io)
            self.assertTrue(json.loads(m["mtw_native_claim"])["qa_restart"])
            self.assertEqual(item["assignee_id"], "spare")
            m["mtw_result"] = m["mtw_submit_comment"] = m["mtw_ticket"] + ":retry"
            io.runs[item["id"]][-1].update(status="completed", runtime_id="rt-2")
            qa.dispatch(io)
            self.assertEqual(qa_paths.resume_record(item)["agent"], "spare")
            qa.dispatch(io)
            self.assertEqual(item["assignee_id"], "spare")
            self.assertNotIn("qa_restart", json.loads(m["mtw_native_claim"]))

    def test_restart_never_overrides_a_late_change_of_scope_evidence_or_destination(self):
        for change in ("description", "intent", "reads", "reason", "decision"):
            with self.subTest(change=change):
                qa, io, item, lookup = self.prepared_restart()
                original = qa.nd.NativeDispatcher._assign_worker
                before = len(io.runs[item["id"]])
                seen = []

                def intervene(dispatcher, fresh, worker, claim):
                    seen.append(claim.get("qa_restart"))
                    if change == "description":
                        item["description"] += " changed"
                    elif change == "intent":
                        cases.save(self.f.home / cases.JOURNAL, dict(scope=io.scope, cases={}))
                    elif change == "reads":
                        item["metadata"]["mtw_qa_reads"] = "{}"
                    elif change == "reason":
                        item["metadata"]["mtw_qa_retry_reason"] = "changed"
                    else:
                        item["metadata"]["mtw_qa_action"] = claim["previous_ticket"] + ":billing"
                    return original(dispatcher, fresh, worker, claim)

                with patch.object(qa.nd.NativeDispatcher, "_qa_restart", lookup), \
                        patch.object(qa.nd.NativeDispatcher, "_assign_worker", intervene):
                    report = qa.dispatch(io)
                self.assertEqual(seen, [True])
                self.assertEqual(report["dispatched"], 0)
                self.assertEqual(len(io.runs[item["id"]]), before)
                self.assertIsNone(item["assignee_id"])
                self.assertEqual(json.loads(item["metadata"]["mtw_native_claim"])["state"], "prepared")
                io.now_dt += timedelta(minutes=3)
                with patch.object(qa.nd.NativeDispatcher, "_qa_restart", lookup):
                    for _ in range(4):
                        self.assertEqual(qa.dispatch(io)["dispatched"], 0)
                self.assertEqual(len(io.runs[item["id"]]), before)
                self.assertIsNone(item["assignee_id"])

    def test_interrupted_restart_can_resume_if_the_same_evidence_is_restored(self):
        qa, io, item, lookup = self.prepared_restart()
        old_reads = item["metadata"]["mtw_qa_reads"]
        original = qa.nd.NativeDispatcher._assign_worker

        def interrupt(dispatcher, current, worker, claim):
            item["metadata"]["mtw_qa_reads"] = "{}"
            return original(dispatcher, current, worker, claim)

        with patch.object(qa.nd.NativeDispatcher, "_qa_restart", lookup):
            with patch.object(qa.nd.NativeDispatcher, "_assign_worker", interrupt):
                self.assertEqual(qa.dispatch(io)["dispatched"], 0)
            item["metadata"]["mtw_qa_reads"] = old_reads
            io.now_dt += timedelta(minutes=3)
            dispatched = sum(qa.dispatch(io)["dispatched"] for _ in range(5))
        self.assertEqual(dispatched, 1)
        self.assertEqual(item["assignee_id"], "spare")
        self.assertTrue(json.loads(item["metadata"]["mtw_native_claim"])["qa_restart"])

    def test_verified_restart_is_one_shot_and_preserves_origin(self):
        self.assertTrue(self.recover()["restart"])
        self.assertIsNone(self.recover())
        self.assertEqual(self.item["status"], "todo")
        self.assertNotIn(rsi_queue.PENDING, self.item["metadata"])
        resume = qa_paths.resume_record(self.item)
        dest = recovery.destination(self.f.home, self.data["scope"], self.item, resume)
        self.assertEqual((resume["agent"], dest["agent"], dest["daemon"]), ("qa","other","pc"))
        self.assertIsNone(recovery.destination(self.f.home, self.data["scope"], self.item, dict(resume, run="later")))
        with self.assertRaises(ValueError):
            recovery.destination(self.f.home, self.data["scope"], dict(self.item, description="changed"), resume)

    def test_no_transfer_when_ambiguous_or_unhealthy(self):
        with patch.object(recovery, "healthy_save", return_value=None):
            self.assertIsNone(self.recover())
        with patch.object(recovery, "_live_releases", return_value=dict(qa="b"*24,dispatch="a"*24)), self.assertRaises(ValueError):
            self.recover()
        with patch.dict(self.case["report"], action="needs_human"):
            self.assertIsNone(self.recover())
        self.runs[-1]["status"] = "running"
        self.assertIsNone(self.recover())
        self.runs[-1]["status"] = "completed"
        m = self.item["metadata"]
        for changes in (dict(mtw_qa_reads="{}"), dict(mtw_qa_action="decision"), dict(mtw_intake_requests="request")):
            with patch.dict(m, changes):
                self.assertIsNone(self.recover())
        self.assertEqual(self.f.writes, [])

    def test_exact_deployed_patch_unlocks_only_the_original_snapshot(self):
        key = "b"*32
        self.case.update(report=dict(action="patch"), verified_release="b"*24,
                         applied_at=self.f.now.isoformat(), status="patch_pending")
        root = cases.case_dir(self.f.home, key)
        root.mkdir(parents=True)
        (root / "patch-receipt.json").write_text(json.dumps(dict(status="deployed", release="b"*24, pending=[])))
        cases.save(self.f.home/cases.JOURNAL, dict(scope=self.data["scope"], cases={key:self.case}))
        def restore():
            cases.restore_repaired_issue(self.f.home, self.f.state, self.api, key, self.case, self.f.now, lambda: None)
        with patch.object(cases, "_live_releases", return_value=dict(qa="b"*24, dispatch="b"*24)):
            with patch.dict(self.item["metadata"], mtw_qa_resume="invalid"):
                restore()
                self.assertFalse(self.f.writes)
            with patch("project_rsi.control", return_value=({}, None)):
                restore()
                self.assertTrue(self.case["resumed"])
                self.assertEqual(self.item["status"], "todo")
                self.assertNotIn(rsi_queue.PENDING, self.item["metadata"])

    def test_same_cause_needs_deployed_proof_and_fresh_node(self):
        self.item["description"] = self.item["description"].replace("save-recover","npc-inventory")
        self.case["packet"]["description_digest"] = cases.digest(self.item["description"])
        m = self.item["metadata"]
        reads = json.loads(m["mtw_qa_reads"])
        reads["counts"]["summary_failed"] = 2
        m.update(mtw_qa_reads=json.dumps(reads), mtw_qa_retry_reason=self.f.ticket+":story_load")
        self.case["packet"]["facts"] = dict(m)
        self.case["report"].update(learning=dict(root_cause="qa-summary-sync-cover-timeout"))
        key = "a"*32
        peer = dict(issue="peer", status="applied", verified_release="b"*24,
                    push=dict(status="ci_passed", run_id=1, pushed="sha", commit="sha"),
                    report=dict(action="patch", learning=dict(root_cause="qa-summary-sync-oss-cover-timeout")),
                    packet=dict(facts=dict(mtw_native_claim=dict(role="qa"))))
        self.data["cases"][key] = peer
        path = cases.case_dir(self.f.home,key) / "patch-receipt.json"
        path.parent.mkdir(parents=True)
        receipt = dict(git_commit="sha", status="deployed", release="b"*24, verified_release="b"*24)
        path.write_text(json.dumps(dict(receipt, pending=["qa"])))
        self.assertIsNone(self.recover())
        path.write_text(json.dumps(receipt))
        self.assertFalse(self.recover()["restart"])
        self.assertEqual(qa_paths.resume_record(self.item)["daemon"], "mac")
