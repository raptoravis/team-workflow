"""Fault injection uses the real scheduler and fake service boundaries only."""
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fixtures
import test_qa_paths as qa
import test_feishu_notify as feishu
import native_dispatch as nd
import native_watchdog as watch
import queue_drain


class Resilience(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.fixture = fixtures.NativeDispatchTests()
        self.alerts = Mock()
        self.alerts.notify.return_value = {"status": "sent"}

    def runner(self, io, mode="dev"):
        d = nd.NativeDispatcher(io.config, mode=mode, io=io, notifier=self.alerts)
        d.runtime_home = self.home
        return d

    def advance(self, io, minutes=30):
        io.now_dt += timedelta(minutes=minutes)
        io.issues["ctrl-1"]["metadata"]["mtw_native_ci_heartbeat"] = io.now().isoformat()

    def test_trigger_failure_logs_safely_and_only_pages_for_operator_actions(self):
        from contextlib import redirect_stderr
        from io import StringIO
        cfg = fixtures.make_config()
        for message, code, notice in (
                ("metadata exceeds the 8KB size limit", "issue_metadata_capacity", None),
                ("could not reach the Multica server", "server_unreachable", None),
                ("502 Bad Gateway", "upstream_server_error", None),
                ("unexpected failure", "unclassified", None),
                ("permission denied", "permission_denied", "dispatch_access_denied"),
                ("Autopilot dev identity mismatch", "identity_mismatch", "dispatch_binding_mismatch")):
            with self.subTest(code=code):
                self.alerts.reset_mock()
                def fail(dispatcher):
                    dispatcher._control_meta = {"mtw_native_scope": cfg["native_scope"]}
                    raise RuntimeError("('issue', 'metadata'): " + message + "\nsecret-canary")
                err = StringIO()
                with (patch.object(nd, "load_dispatch_config", return_value=cfg),
                      patch.object(nd.FeishuNotifier, "from_cache_dir", return_value=self.alerts),
                      patch.object(nd.NativeDispatcher, "run", fail),
                      patch("runtime_bundle.installed_home", return_value=self.home), redirect_stderr(err)):
                    self.assertEqual(nd.main(["--trigger", "MTW_NATIVE_DISPATCH", cfg["native_scope"]]), 1)
                self.assertIn("reason=" + code, err.getvalue())
                self.assertNotIn("secret-canary", err.getvalue())
                if notice:
                    self.alerts.notify.assert_called_once()
                    data = self.alerts.notify.call_args.kwargs
                    self.assertEqual(data["reason"], notice)
                    self.assertIn(code, str(data["details"]))
                    self.assertNotIn("secret-canary", str(data))
                else:
                    self.alerts.notify.assert_not_called()

    def test_interrupted_merge_retires_only_unstarted_ticket(self):
        for step in (nd.MERGE_SLOT_KEY, "mtw_native_claim", "mtw_ticket"):
            with self.subTest(step=step):
                _, io = self.fixture._merge_ready()
                d = self.runner(io)
                original = d._set_meta
                def interrupt(iid, key, value, **kw):
                    result = original(iid, key, value, **kw)
                    if key == step:
                        raise RuntimeError("lost acknowledgement")
                    return result
                with patch.object(d, "_set_meta", side_effect=interrupt), self.assertRaises(RuntimeError):
                    d.run()
                control = io.issues["ctrl-1"]["metadata"]
                first = json.loads(control[nd.MERGE_SLOT_KEY])["ticket"]
                self.advance(io)
                for _ in range(2):
                    self.runner(io).run()
                self.assertEqual(len(io.runs["bug-ci"]), 1)
                self.assertNotEqual(json.loads(control[nd.MERGE_SLOT_KEY])["ticket"], first)
                self.assertEqual(io.issues["bug-ci"]["assignee_id"], "agent-verify")

    def test_ambiguous_merge_never_reissued(self):
        for danger in ("request", "run", "changed"):
            _, io = self.fixture._merge_ready()
            d = self.runner(io)
            with patch.object(d, "_assign", side_effect=RuntimeError("lost")), self.assertRaises(RuntimeError):
                d.run()
            control = io.issues["ctrl-1"]["metadata"]
            slot = control[nd.MERGE_SLOT_KEY]
            if danger == "request":
                io.issues["bug-ci"]["metadata"]["mtw_merge_request"] = json.loads(slot)["ticket"] + "|909"
            if danger == "run":
                io.runs["bug-ci"].append(dict(id="new", status="completed"))
            if danger == "changed":
                io.gh_responses["pr", "view"]["headRefOid"] = fixtures.SHA_TREE
            self.advance(io)
            self.assertEqual(self.runner(io).run()["dispatched"], 0)
            self.assertEqual(control[nd.MERGE_SLOT_KEY], slot)
            self.assertTrue(self.alerts.notify.called)

    def test_verify_only_never_depends_on_github_checks(self):
        for merged in (False, True):
            with self.subTest(merged=merged):
                cfg, io = self.fixture._merged_issue() if merged else self.fixture._merge_ready()
                cfg.update(ci_mode="verify-only", ci_checks=[])
                result = self.runner(io).run()
                self.assertEqual(result["closed" if merged else "dispatched"], 1)
                self.assertTrue(any(call[:2] == ("pr", "view") for call in io.gh_calls))
                self.assertFalse(any(call[:2] == ("pr", "checks") for call in io.gh_calls))

    def test_check_registration_grace_starts_at_first_empty_read_and_expires(self):
        # A slow delivery may have started long before the PR was opened.
        for recovered in (False, True):
            with self.subTest(recovered=recovered):
                _, io = self.fixture._merge_ready()
                item = io.issues["bug-ci"]
                checks = io.gh_responses["pr", "checks"]
                io.gh_responses["pr", "checks"] = []
                for _ in range(2):
                    self.assertEqual(self.runner(io).run()["dispatched"], 0)
                    self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                    self.advance(io, minutes=1)
                if recovered:
                    io.gh_responses["pr", "checks"] = checks
                report = self.runner(io).run()
                self.assertEqual(report["dispatched"], int(recovered))
                self.assertEqual(nd.NEED_HUMAN_LABEL in nd.issue_labels(item), not recovered)

    def test_one_corrupt_item_does_not_starve_queue(self):
        _, io = self.fixture._merge_ready()
        io.issues["bug-ci"]["metadata"]["mtw_native_retry_until"] = "bad"
        other = io.add_issue("other", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                             metadata=dict(mtw_native_scope=io.scope))
        report = self.runner(io).run()
        self.assertEqual(other["assignee_id"], "agent-dev")
        self.assertEqual(report["blocked"], [dict(id="bug-ci", reason="issue_data_invalid")])
        self.assertNotIn("bad", str(self.alerts.notify.call_args))

    def test_rejected_handoff_marker_is_isolated_without_consuming_ticket(self):
        _, io, item = self.fixture._finished_dev()
        dispatcher = self.runner(io)
        original = dispatcher._set_meta
        ticket = item["metadata"]["mtw_ticket"]

        def reject_marker(iid, key, value, **kwargs):
            if key == "mtw_native_handoff":
                raise RuntimeError("Invalid request: metadata exceeds the 8KB size limit")
            return original(iid, key, value, **kwargs)

        with patch.object(dispatcher, "_set_meta", side_effect=reject_marker):
            with dispatcher._isolate_issue(item):
                dispatcher._complete_handoff(item, ticket=ticket, next_status="in_review", unassign=True)
        self.assertNotEqual(item["metadata"].get("mtw_consumed"), ticket)
        self.assertNotIn("mtw_native_handoff", item["metadata"])
        self.assertEqual(dispatcher.report["blocked"], [{"id": item["id"], "reason": "issue_metadata_capacity"}])
        self.alerts.notify.assert_not_called()

    def test_full_intake_closes_without_replaying_drafts_or_losing_receipt(self):
        cfg = dict(fixtures.make_config(), unified_intake=True)
        io = fixtures.FakeIO(cfg)
        previous, ticket = "100.n.qa.agent-qa", "200.n.issue.agent-issue"
        drafts = nd.compact_json(dict(version=1, ticket=previous, source="qabot", items=[
            dict(id=str(i), comment_id=str(i), kind="opt", title="批量提单" * 10) for i in range(7)]))
        receipt = nd.compact_json(dict(version=1, ticket=ticket, results=[
            dict(draft_id=str(i), status="created", issue_id=f"bug-{i}") for i in range(7)]))
        claim = nd.compact_json(dict(ticket=ticket, previous_ticket=previous, role="issue", agent="agent-issue",
                                     run_id="issue-run", stage=nd.INTAKE_STAGE, input=drafts, state="assigned"))
        item = io.add_issue("batch", status="in_review", assignee="agent-issue",
                            labels=("mtw:type:explore", "mtw:source:issuebot", "mtw:attempt:0", nd.INTAKE_STAGE),
                            metadata=dict(mtw_ticket=ticket, mtw_result=ticket + ":done", mtw_consumed=previous,
                                          mtw_native_scope=io.scope, mtw_native_claim=claim,
                                          mtw_intake_requests=drafts, mtw_intake_receipt=receipt,
                                          mtw_next=f"{previous}|{nd.INTAKE_STAGE}|{drafts}", mtw_native_retries="0"))
        io.runs["batch"].append(dict(id="issue-run", agent_id="agent-issue", status="completed"))
        meta = item["metadata"]
        meta["other"] = ""
        meta["other"] = "x" * (8150 - len(nd.compact_json(meta).encode()))
        self.assertEqual(len(nd.compact_json(meta).encode()), 8150)
        original = io.cli

        def limited(*args, **kwargs):
            if args[:4] == ("issue", "metadata", "set", "batch"):
                trial = dict(meta, **{args[5]: args[-1]})
                if len(nd.compact_json(trial).encode()) > 8192:
                    raise RuntimeError("Invalid request: metadata exceeds the 8KB size limit")
            return original(*args, **kwargs)

        io.cli = limited
        report = self.runner(io).run()
        self.assertEqual(report["blocked"], [])
        self.assertEqual(item["status"], "done")
        self.assertEqual(meta["mtw_consumed"], ticket)
        self.assertEqual(meta["mtw_intake_requests"], drafts)
        self.assertEqual(meta["mtw_intake_receipt"], receipt)
        self.assertEqual(meta["mtw_native_claim"], claim)
        self.assertNotIn("mtw_native_handoff", meta)
        self.assertEqual(len(io.runs["batch"]), 1)
        self.alerts.notify.assert_not_called()

    def test_late_capacity_error_is_local_and_a_recovered_handoff_is_silent(self):
        _, io, item = self.fixture._finished_dev()
        ticket = item["metadata"]["mtw_ticket"]
        original = io.cli

        def reject_consumption(*args, **kwargs):
            if args[:6] == ("issue", "metadata", "set", "feature", "--key", "mtw_consumed"):
                raise RuntimeError("('issue', 'metadata'): metadata exceeds the 8KB size limit")
            return original(*args, **kwargs)

        with patch.object(io, "cli", side_effect=reject_consumption):
            report = self.runner(io).run()
        self.assertEqual(report["blocked"], [dict(id="feature", reason="issue_metadata_capacity")])
        self.assertNotEqual(item["metadata"].get("mtw_consumed"), ticket)
        self.assertIn("mtw_native_handoff", item["metadata"])
        self.advance(io)
        self.runner(io).run()
        self.assertEqual(item["metadata"]["mtw_consumed"], ticket)
        self.assertNotIn("mtw_native_handoff", item["metadata"])
        self.alerts.notify.assert_not_called()

    def review_with_old_recovery(self):
        cfg, io, item = self.fixture._finished_dev()
        meta = item["metadata"]
        previous = meta["mtw_ticket"]
        ticket = "200.r.review.agent-review"
        reviewed = ticket + ":" + meta["mtw_candidate"]
        item.update(status="in_review", assignee_id="agent-review")
        item["labels"].append(dict(id="lbl-mtw:review:pending", name="mtw:review:pending"))
        meta.update(mtw_ticket=ticket, mtw_result=ticket + ":approved", mtw_consumed=previous, mtw_native_retries="0",
                    mtw_reviewed=reviewed, mtw_review_input=reviewed,
                    mtw_next=f"{previous}|mtw:review:pending|{meta['mtw_candidate']}",
                    mtw_native_claim=nd.compact_json(dict(ticket=ticket, agent="agent-review", role="review",
                        input=meta["mtw_candidate"], stage="mtw:review:pending", run_id="review-run", state="assigned")))
        meta[nd.HUMAN_RECOVERY_KEY] = nd.compact_json(dict(ticket="50.old.review.agent-review",
            consume=True, reason="worker_reported_human:review", detail="旧工作树阻塞已处理" * 70))
        io.runs[item["id"]].append(dict(id="review-run", agent_id="agent-review", status="completed"))
        return cfg, io, item

    def test_review_capacity_archives_old_recovery_and_starts_verify_once(self):
        for failing_step in ("mtw_native_handoff", "mtw_next", "mtw_consumed"):
            with self.subTest(step=failing_step):
                cfg, io, item = self.review_with_old_recovery()
                meta = item["metadata"]
                preserved = {k: meta[k] for k in ("mtw_candidate", "mtw_reviewed", "mtw_review_input")}
                old = meta[nd.HUMAN_RECOVERY_KEY]
                # Model an 8 KB rejection at each write boundary, including after
                # prepared + labels have already committed. Reclaiming the record
                # makes the service accept exactly the same write, without replay.
                original = io.cli
                def limited(*args, **kwargs):
                    if (args[:4] == ("issue", "metadata", "set", item["id"])
                            and args[5] == failing_step and nd.HUMAN_RECOVERY_KEY in meta):
                        raise RuntimeError("metadata exceeds the 8KB size limit")
                    if args[:4] == ("issue", "metadata", "delete", item["id"]) and args[5] == nd.HUMAN_RECOVERY_KEY:
                        archives = list((self.home / "metadata-archive").glob("*.json"))
                        self.assertTrue(any(json.loads(p.read_text(encoding="utf-8"))["value"] == old for p in archives))
                    return original(*args, **kwargs)
                io.cli = limited
                report = self.runner(io).run()
                self.assertEqual(report["blocked"], [])
                self.assertEqual(report["handoffs"], 1)
                self.assertEqual(report["dispatched"], 1)
                self.assertNotIn(nd.HUMAN_RECOVERY_KEY, meta)
                self.assertNotIn("mtw_native_handoff", meta)
                self.assertEqual({k: meta[k] for k in preserved}, preserved)
                self.assertEqual(item["assignee_id"], "agent-verify")
                self.assertEqual(json.loads(meta["mtw_native_claim"])["stage"], "mtw:verify:stage-1")
                self.runner(io).run()
                self.assertEqual(sum(r["agent_id"] == "agent-verify" for r in io.runs[item["id"]]), 1)

    def test_full_review_index_survives_a_tight_handoff_without_reclaim_or_extra_reads(self):
        from metadata_budget import encoded_size
        cfg, io, item = self.review_with_old_recovery()
        meta = item["metadata"]
        meta.pop(nd.HUMAN_RECOVERY_KEY)
        meta["other"] = ""
        meta["other"] = "x" * (7620 - encoded_size(meta))
        preserved = {k: meta[k] for k in ("other", "mtw_candidate", "mtw_reviewed", "mtw_review_input")}
        next_index = f"{meta['mtw_ticket']}|mtw:verify:stage-1|{meta['mtw_reviewed']}"
        forecast = nd.NativeDispatcher(cfg, mode="dev", io=io, dry_run=True).run()["metadata_forecast"][item["id"]]
        original, sizes, reads = io.cli, [], []

        def limited(*args, **kwargs):
            if args[:3] == ("issue", "get", item["id"]) and "mtw_native_handoff" in meta and (
                    meta["mtw_consumed"] != meta["mtw_ticket"]):
                reads.append(args)
            if args[:4] == ("issue", "metadata", "set", item["id"]):
                sizes.append((args[5], encoded_size(dict(meta, **{args[5]: args[-1]}))))
                if sizes[-1][1] > 8192:
                    raise RuntimeError("metadata exceeds the 8KB size limit")
                original(*args, **kwargs)
                return dict(meta)  # Multica acknowledges the committed metadata map.
            return original(*args, **kwargs)

        io.cli = limited
        report = self.runner(io).run()
        self.assertEqual((report["blocked"], report["handoffs"], report["dispatched"]), ([], 1, 1))
        handoff = {"mtw_native_handoff", "mtw_next", "mtw_consumed"}
        self.assertEqual(max(n for key, n in sizes if key in handoff), forecast["peak_bytes"])
        self.assertLessEqual(max(n for _, n in sizes), 8192)
        self.assertEqual(reads, [])
        self.assertEqual(meta["mtw_next"], next_index)
        self.assertEqual({k: meta[k] for k in preserved}, preserved)
        self.assertEqual(json.loads(meta["mtw_native_claim"])["input"], preserved["mtw_reviewed"])
        self.assertNotIn("mtw_native_handoff", meta)

    def test_interrupted_handoff_rejects_coordinated_changes_to_index_and_evidence(self):
        cfg, io, item = self.fixture._finished_dev()
        self.fixture._interrupt_handoff(cfg, io, ("issue", "status", item["id"]))
        meta = item["metadata"]
        original = meta["mtw_candidate"]
        replacement = original[:-40] + "7" * 40
        meta["mtw_candidate"] = replacement
        meta["mtw_next"] = meta["mtw_next"].replace(original, replacement)
        before = dict(meta)
        report = self.runner(io).run()
        self.assertEqual((report["handoffs"], report["dispatched"]), (0, 0))
        self.assertIn(dict(id=item["id"], reason="handoff_evidence_mismatch"), report["blocked"])
        self.assertEqual(meta, before)

    def test_real_8kb_overflow_after_prepared_recovers_without_dropping_rework(self):
        cfg, io, item = self.review_with_old_recovery()
        meta = item["metadata"]
        checklist = meta["mtw_rework_checklist"] = nd.compact_json(dict(items=[dict(
            id="windows-path", status="resolved", rule="保留上传和审核断言", resolution=dict(cases={"default path": "passed"}))]))
        probe = nd.NativeDispatcher(cfg, mode="dev", io=io, dry_run=True)
        planned = probe.run()
        marker = next(a["value"] for a in planned["actions"]
                      if a["kind"] == "dry_set_meta" and a.get("key") == "mtw_native_handoff")
        meta["other"] = ""
        # The marker fits, but the longer next-stage index does not.
        meta["other"] = "x" * (8191 - len(nd.compact_json(dict(meta, mtw_native_handoff=marker)).encode("utf-8")))
        original = io.cli
        rejected = []
        def limited(*args, **kwargs):
            if args[:4] == ("issue", "metadata", "set", item["id"]):
                if len(nd.compact_json(dict(meta, **{args[5]: args[-1]})).encode("utf-8")) > 8192:
                    rejected.append(args[5])
                    raise RuntimeError("metadata exceeds the 8KB size limit")
            return original(*args, **kwargs)
        io.cli = limited
        report = self.runner(io).run()
        self.assertIn("mtw_next", rejected)
        self.assertEqual(report["blocked"], [])
        self.assertEqual(meta["mtw_rework_checklist"], checklist)
        self.assertNotIn("mtw_native_handoff", meta)
        self.assertEqual(item["assignee_id"], "agent-verify")

    def test_capacity_preserves_live_uncertain_or_unarchivable_recovery(self):
        for danger in ("current", "future", "malformed", "pending", "rsi", "human", "active", "archive", "corrupt", "changed", "late-active"):
            with self.subTest(danger=danger):
                _, io, item = self.review_with_old_recovery()
                meta = item["metadata"]
                if danger in ("current", "future"):
                    notice = json.loads(meta[nd.HUMAN_RECOVERY_KEY])
                    notice["ticket"] = meta["mtw_ticket"] if danger == "current" else "300.future.review.agent-review"
                    meta[nd.HUMAN_RECOVERY_KEY] = nd.compact_json(notice)
                if danger == "malformed":
                    meta[nd.HUMAN_RECOVERY_KEY] = "not-json"
                if danger == "pending":
                    meta[nd.NOTICE_KEY] = "{}"
                if danger == "rsi":
                    meta["mtw_rsi_pending"] = "{}"
                if danger == "human":
                    item["labels"].append(dict(id="human", name=nd.NEED_HUMAN_LABEL))
                if danger == "active":
                    io.runs[item["id"]].append(dict(id="active", agent_id="agent-review", status="running"))
                if danger == "changed":
                    meta["mtw_native_preflight"] = "preserve-on-concurrent-change"
                old = meta[nd.HUMAN_RECOVERY_KEY]
                dispatcher = self.runner(io)
                original = io.cli
                def limited(*args, **kwargs):
                    if args[:4] == ("issue", "metadata", "set", item["id"]):
                        raise RuntimeError("metadata exceeds the 8KB size limit")
                    return original(*args, **kwargs)
                io.cli = limited
                from resources import save
                def archive(path, record):
                    if danger == "archive":
                        raise OSError("disk unavailable")
                    save(path, record)
                    if danger == "corrupt":
                        path.write_text("{}", encoding="utf-8")
                    if danger == "changed":
                        meta["mtw_ticket"] = "300.new.review.agent-review"
                    if danger == "late-active":
                        io.runs[item["id"]].append(dict(id="late", agent_id="agent-review", status="running"))
                with patch("resources.save", side_effect=archive), dispatcher._isolate_issue(item):
                    dispatcher._set_issue_meta_resilient(item, "mtw_next", "next")
                self.assertEqual(meta[nd.HUMAN_RECOVERY_KEY], old)
                if danger == "changed":
                    self.assertEqual(meta["mtw_native_preflight"], "preserve-on-concurrent-change")
                self.assertFalse(any(c[:4] == ("issue", "metadata", "delete", item["id"])
                                     and c[5] == nd.HUMAN_RECOVERY_KEY for c in io.calls))

    def test_tested_verify_handoff_fits_8kb_with_complete_rework_evidence(self):
        import work_handoff
        _, io, item = self.review_with_old_recovery()
        meta = item["metadata"]
        meta.pop(nd.HUMAN_RECOVERY_KEY)
        previous = meta["mtw_ticket"]
        ticket = "300.verified.verify.agent-verify"
        item["assignee_id"] = "agent-verify"
        item["labels"] = [x for x in item["labels"] if x["name"] != "mtw:review:pending"]
        item["labels"].append(dict(id="lbl-mtw:verify:stage-1", name="mtw:verify:stage-1"))
        meta.update(mtw_ticket=ticket, mtw_consumed=previous, mtw_result=ticket + ":tested",
                    mtw_tested=ticket + ":" + meta["mtw_reviewed"],
                    mtw_native_claim=nd.compact_json(dict(ticket=ticket, previous_ticket=previous,
                        agent="agent-verify", role="verify", stage="mtw:verify:stage-1", input=meta["mtw_reviewed"],
                        run_id="verify-run", state="assigned", prior_run_ids=[str(i) for i in range(7)])))
        io.runs[item["id"]].append(dict(id="verify-run", agent_id="agent-verify", status="completed"))
        ledger = dict(version=1, issue=item["id"], scope=io.scope, items=[dict(
            id="windows-path", status="resolved", rule="全部原始断言继续执行" * 40,
            resolution=dict(ticket="dev-ticket", candidate=meta["mtw_candidate"],
                            cases={f"case-{i}": "同一解释器、默认路径、保留完整结果及日志位置" * 20 for i in range(3)}))])
        meta[work_handoff.CHECKLIST] = work_handoff.encode(ledger)
        meta["other"] = ""
        meta["other"] = "x" * (7871 - len(nd.compact_json(meta).encode("utf-8")))
        original = io.cli
        rejected = []
        def limited(*args, **kwargs):
            if args[:4] == ("issue", "metadata", "set", item["id"]):
                if len(nd.compact_json(dict(meta, **{args[5]: args[-1]})).encode("utf-8")) > 8192:
                    rejected.append(args[5])
                    raise RuntimeError("metadata exceeds the 8KB size limit")
            return original(*args, **kwargs)
        io.cli = limited
        report = self.runner(io).run()
        self.assertIn("mtw_native_handoff", rejected)
        self.assertEqual(report["blocked"], [])
        self.assertEqual(report["handoffs"], 1)
        self.assertEqual(report["dispatched"], 1)
        self.assertNotIn("mtw_native_handoff", meta)
        self.assertEqual(work_handoff.checklist(item), ledger)
        self.assertEqual(json.loads(meta["mtw_native_claim"])["stage"], "mtw:verify:deliver")

    def test_persistent_capacity_requires_same_ticket_and_a_full_interval(self):
        _, io, item = self.fixture._finished_dev()
        original = io.cli

        def reject(*args, **kwargs):
            if args[:6] == ("issue", "metadata", "set", "feature", "--key", "mtw_native_handoff"):
                raise RuntimeError("metadata exceeds the 8KB size limit secret-canary")
            return original(*args, **kwargs)

        with patch.object(io, "cli", side_effect=reject):
            self.runner(io).run()
            self.advance(io, 1)
            self.runner(io).run()
            self.alerts.notify.assert_not_called()
            self.advance(io, 4)
            self.runner(io).run()
        self.alerts.notify.assert_called_once()
        notice = self.alerts.notify.call_args.kwargs
        self.assertEqual(notice["issue"]["id"], item["id"])
        self.assertEqual(notice["reason"], "issue_metadata_capacity")
        self.assertNotIn("secret-canary", str(notice))
        card = feishu.fn.build_card(event_type="system_block", repository="r", branch="dev",
                                    reason=notice["reason"], issue=notice["issue"], mentions=[], unmapped_names=[])
        self.assertIn("8 KB", str(card))
        self.assertIn("FEATURE", str(card))
        self.assertIn("勿重复建单", str(card))

    def test_capacity_never_alerts_for_a_changed_ticket_or_a_closed_issue(self):
        _, io, item = self.fixture._finished_dev()
        dispatcher = self.runner(io)
        dispatcher._record_capacity_block(item, "mtw_consumed")
        dispatcher._write_health()
        self.advance(io)
        snapshot = dict(item, metadata=dict(item["metadata"]))
        for change in (dict(status="done"), dict(metadata=dict(item["metadata"], mtw_ticket="new"))):
            runner = self.runner(io)
            runner._verify_control()
            with patch.object(runner, "_get_issue", return_value=dict(item, **change)):
                runner._record_capacity_block(snapshot, "mtw_consumed")
        self.alerts.notify.assert_not_called()

    def test_control_capacity_during_issue_processing_still_aborts(self):
        _, io, item = self.fixture._finished_dev()
        d = self.runner(io)
        with patch.object(io, "cli", side_effect=RuntimeError("metadata exceeds the 8KB size limit")):
            with self.assertRaises(nd.IssueMetadataCapacityError) as ctx:
                with d._isolate_issue(item):
                    d._set_meta(d.control_id, "mtw_native_health", "{}")
        self.assertEqual(nd._failure_command(ctx.exception), "issue.metadata")
        self.assertEqual(nd._failure_reason(ctx.exception), "issue_metadata_capacity")
        self.assertFalse(d.report["blocked"])
        self.alerts.notify.assert_not_called()

    def test_unrelated_handoff_write_failure_still_aborts(self):
        _, io, item = self.fixture._finished_dev()
        dispatcher = self.runner(io)
        with patch.object(dispatcher, "_set_meta", side_effect=RuntimeError("network unavailable")):
            with self.assertRaisesRegex(RuntimeError, "network unavailable"):
                with dispatcher._isolate_issue(item):
                    dispatcher._complete_handoff(item, ticket=item["metadata"]["mtw_ticket"],
                                                 next_status="in_review", unassign=True)

    def test_partial_handoff_repairs_assignment_and_consumption(self):
        _, io, item = self.fixture._finished_dev()
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
        d = self.runner(io)
        original = d._set_meta
        def lost(iid, key, value, **kw):
            if key == "mtw_consumed":
                raise RuntimeError("unavailable")
            return original(iid, key, value, **kw)
        with patch.object(d, "_set_meta", side_effect=lost), self.assertRaises(RuntimeError):
            d.run()
        self.runner(io).run()
        self.assertEqual(item["assignee_id"], "lead-1")
        self.assertEqual(meta["mtw_ticket"], meta["mtw_consumed"])
        self.assertNotIn(nd.NOTICE_KEY, meta)
        self.assertEqual(len(io.runs[item["id"]]), 1)

    def test_technical_handoff_evidence_outlives_notification_acknowledgement(self):
        for reason in ("infrastructure_retry_exhausted:run", "qa_exhausted_wait_guard", "qa_exhausted_wait_fixture",
                       "worker_reported_human:dev", "qa_reported_human"):
            _, io, item = self.fixture._finished_dev()
            d = self.runner(io)
            meta = item["metadata"]
            notice = dict(id="a"*32, reason=reason, ticket=meta["mtw_ticket"], owner=item["assignee_id"], consume=True)
            meta[nd.NOTICE_KEY] = nd.compact_json(notice)
            d._send_intervention(item, notice)
            self.alerts.notify.assert_not_called()
            self.assertNotIn(nd.NOTICE_KEY, meta)
            self.assertEqual(json.loads(meta[nd.HUMAN_RECOVERY_KEY]), notice)

    def test_silent_ack_preserves_replaced_notice_and_retries_with_write_budget(self):
        _, io, item = self.fixture._finished_dev()
        d = self.runner(io)
        meta = item["metadata"]
        notice = dict(id="a"*32, reason="worker_reported_human:dev", ticket=meta["mtw_ticket"])
        meta[nd.NOTICE_KEY] = nd.compact_json(notice)
        d.write_limit = d.writes + 1
        d._send_intervention(item, notice)
        self.assertIn(nd.NOTICE_KEY, meta)
        self.assertNotIn(nd.HUMAN_RECOVERY_KEY, meta)
        d.write_limit += 2
        replaced = nd.compact_json(dict(notice, id="b"*32))
        meta[nd.NOTICE_KEY] = replaced
        d._send_intervention(item, notice)
        self.assertEqual(meta[nd.NOTICE_KEY], replaced)
        self.assertNotIn(nd.HUMAN_RECOVERY_KEY, meta)
        d._send_intervention(item, json.loads(replaced))
        self.assertNotIn(nd.NOTICE_KEY, meta)
        self.assertEqual(meta[nd.HUMAN_RECOVERY_KEY], replaced)
        self.alerts.notify.assert_not_called()

    def test_unmapped_then_routed_without_dedupe_loss(self):
        _, io, item = self.fixture._finished_dev()
        meta = item["metadata"]
        meta.update(mtw_result=meta["mtw_ticket"] + ":human",
                    mtw_human_action=meta["mtw_ticket"] + ":decision")
        server = feishu.FakeFeishuServer()
        helper = feishu.NativeDispatchFeishuIntegrationTests()
        self.alerts = helper._make_notifier(self.home, server, members={"other": "ou_other"})
        self.runner(io).run()
        self.assertIn(nd.NOTICE_KEY, meta)
        self.runner(io).run()
        self.assertEqual(len(server.requests), 1)
        self.alerts = helper._make_notifier(self.home, server)
        self.alerts.config["routes"] = {"decision": ["human-creator"]}
        self.runner(io).run()
        self.assertIn("ou_pm", str(server.requests[-1]))
        self.assertNotIn(nd.NOTICE_KEY, meta)
        self.assertEqual(len(server.requests), 2)

    def test_drain_does_not_lose_manual_merge_alert(self):
        cfg, io = self.fixture._merge_ready()
        cfg["merge_policy"] = "manual"
        control = io.issues["ctrl-1"]["metadata"]
        control[nd.WORK_WINDOW_KEY] = nd.encode_work_window(dict(
            state="armed", mode="drain", timezone="UTC", issue_ids=["bug-ci"]))
        self.alerts.notify.return_value = {"status": "failed"}
        self.assertFalse(self.runner(io).run()["drain"]["ready"])
        self.assertFalse(self.runner(io, "qa").run()["drain"]["ready"])
        self.alerts.notify.return_value = {"status": "sent"}
        self.assertEqual(self.runner(io).run()["exit_reason"], "work_window_paused")

    def test_awaiting_ci_never_burns_attempt_and_recovers(self):
        for state in ("PENDING", "CANCELLED", "ACTION_REQUIRED", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"):
            with self.subTest(state=state):
                _, io = self.fixture._merge_ready()
                self.alerts.reset_mock()
                check = io.gh_responses["pr", "checks"][0]
                check["state"] = state
                self.runner(io).run()
                self.assertEqual(self.alerts.notify.called, state == "ACTION_REQUIRED")
                self.advance(io)
                self.runner(io).run()
                self.assertEqual(self.alerts.notify.called, state == "ACTION_REQUIRED")
                if self.alerts.notify.called:
                    self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "ci_approval_required")
                self.assertIn("mtw:attempt:0", nd.issue_labels(io.issues["bug-ci"]))
                self.assertFalse(io.runs["bug-ci"])
                check["state"] = "SUCCESS"
                self.assertEqual(self.runner(io).run()["dispatched"], 1)
                self.assertEqual(io.issues["bug-ci"]["assignee_id"], "agent-verify")

    def test_repeated_branch_ci_waits_are_silent_but_approval_still_alerts(self):
        for conclusion, expected in (("timed_out", "ci_infrastructure"), ("cancelled", "ci_infrastructure"),
                                     (None, "github_check_pending"), ("action_required", "ci_approval_required")):
            with self.subTest(conclusion=conclusion):
                _, io = self.fixture._failed_branch_ci()
                run = io.gh_responses["actions/runs"]["workflow_runs"][0]
                run.update(status="completed" if conclusion else "in_progress", conclusion=conclusion)
                self.alerts.reset_mock()
                for _ in range(2):
                    io.ap_runs["ap-dev"][0]["created_at"] = io.now().isoformat()
                    report = self.runner(io).run()
                    self.assertEqual(report["ci"]["waiting_reason"], expected)
                    io.now_dt += timedelta(minutes=30)
                if conclusion == "action_required":
                    self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "ci_approval_required")
                else:
                    self.alerts.notify.assert_not_called()

    def test_only_uncertain_merge_requires_confirmation_after_waiting(self):
        _, io = self.fixture._merge_ready()
        item = io.issues["bug-ci"]
        for reason in ("merge_file_evidence_pending", "github_checks_unavailable", "workspace_not_ready",
                       "merge_slot_uncertain"):
            self.alerts.reset_mock()
            self.runner(io)._wait_for_evidence(item, reason)
            self.alerts.notify.assert_not_called()
            self.advance(io, 180)
            self.runner(io)._wait_for_evidence(item, reason)
            self.assertEqual(self.alerts.notify.called, reason == "merge_slot_uncertain")

    def test_branch_mixed_code_and_infra_failures(self):
        _, io = self.fixture._failed_branch_ci()
        io.gh_responses["run", "view", "55"]["jobs"].insert(0, dict(
            databaseId=43, name="deploy", conclusion="failure"))
        self.assertTrue(self.runner(io).run()["ci"]["created_issue"])

    def test_initial_precheck_tracks_wait_without_alerting(self):
        io = qa.catalog([qa.path()])
        io.config["qa_deploy_precheck"] = True
        with patch.object(nd.NativeDispatcher, "_verified_deployment", return_value=None):
            starts = set()
            for minutes in (0, 89, 1, 120):
                self.advance(io, minutes)
                self.runner(io, "qa").run()
                starts.add(json.loads(io.issues["ctrl-1"]["metadata"]["mtw_native_qa_health"])["deployment_since"])
                self.alerts.notify.assert_not_called()
            self.assertEqual(len(starts), 1)
        self.assertFalse(qa.sessions(io))

    def test_deployment_only_latest_per_workflow(self):
        io = qa.catalog([qa.path()])
        runs = [dict(id=i, name="Deploy", workflow_id=1, status="completed",
                     conclusion="failure" if i == 1 else "success") for i in (2, 1)]
        io.gh_responses["actions/runs"] = {"workflow_runs": runs}
        self.assertEqual(self.runner(io, "qa")._qa_deploy_runs(fixtures.SHA_TIP), runs[:1])
        runs[1]["workflow_id"] = 2
        self.assertEqual(len(self.runner(io, "qa")._qa_deploy_runs(fixtures.SHA_TIP)), 2)

    def test_failed_deployment_recovers_without_replaying_worker(self):
        io = qa.catalog([qa.path()])
        qa.dispatch(io)
        issue, = qa.sessions(io)
        meta = issue["metadata"]
        old = meta["mtw_ticket"]
        meta.update(mtw_native_wait="deploy", mtw_result=old + ":awaiting_deploy")
        io.runs[issue["id"]][0]["status"] = "completed"
        qa.dispatch(io)
        run = dict(name="Deploy", status="completed", conclusion="failure")
        io.gh_responses["actions/runs"] = {"workflow_runs": [run]}
        self.runner(io, "qa").run()
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(issue))
        self.assertEqual(issue["status"], "blocked")
        run["conclusion"] = "success"
        self.runner(io, "qa").run()
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(issue))
        self.assertEqual(issue["status"], "todo")
        self.runner(io, "qa").run()
        self.assertNotEqual(meta["mtw_ticket"], old)

    def test_repeated_fixture_wait_escalates_only_after_retry(self):
        io = qa.catalog([qa.path()])
        qa.dispatch(io)
        issue, = qa.sessions(io)
        for attempt in range(2):
            meta = issue["metadata"]
            meta["mtw_result"] = meta["mtw_ticket"] + ":wait_fixture"
            io.runs[issue["id"]][-1]["status"] = "completed"
            self.runner(io, "qa").run()
            self.assertEqual(nd.NEED_HUMAN_LABEL in nd.issue_labels(issue), bool(attempt))
            if not attempt:
                self.advance(io, 31)
                self.runner(io, "qa").run()
        self.alerts.notify.assert_not_called()
        self.assertNotIn(nd.NOTICE_KEY, issue["metadata"])

    def test_exact_intake_repaired_but_edited_issue_not_adopted(self):
        for issuer, changed in ((True, False), (False, False), (True, True)):
            io = fixtures.FakeIO(fixtures.make_config())
            nonce = "a"*32
            marker = ("MTW_ISSUE " if issuer else "MTW_FINDING ") + nonce
            key = ("mtw_intake." if issuer else "mtw_finding.") + nonce
            ctrl = io.issues["ctrl-1"]["metadata"]
            ctrl[key] = io.scope if issuer else "agent-qa"
            title = "mtw:[bug] example"
            body = queue_drain.marked_body("steps", marker, io.scope, title)
            row = io.add_issue("found", creator_id="agent-issue" if issuer else "agent-qa",
                               title=title, status="backlog" if issuer else "todo",
                               description=body.replace("steps", "edited") if changed else body)
            self.runner(io).run()
            self.assertEqual(row["assignee_id"], None if changed else "agent-dev")
            self.assertNotIn(key, ctrl)
            self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_active_intake_does_not_fetch_all_historical_descriptions(self):
        io = fixtures.FakeIO(fixtures.make_config())
        ctrl = io.issues["ctrl-1"]["metadata"]
        for i in range(25):
            io.add_issue(f"past-{i}", status="done", description="historical")
        io.agent_tasks["agent-issue"] = [dict(id="active", status="running")]
        key = "mtw_intake." + "1" * 32
        ctrl[key] = io.scope
        io.add_issue("other", labels=("mtw:type:bug", "mtw:source:qabot", "mtw:attempt:0"),
                     metadata=dict(mtw_native_scope=io.scope))
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        self.assertIn(key, ctrl)
        self.assertFalse(any(c[:2] == ("issue", "list") and "--include-closed" in c for c in io.calls))
        self.assertFalse(any(c[:2] == ("issue", "get") and c[2].startswith("past-") for c in io.calls))
        self.alerts.notify.assert_not_called()

    def test_protection_retry_and_strict_backlog_release(self):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        for i in range(7):
            io.ap_runs["ap-dev"].append(dict(id=str(i), autopilot_id="ap-dev",
                                             status="running", created_at=io.now().isoformat()))
        self.alerts.notify.return_value = {"status": "failed"}
        self.assertEqual(self.runner(io).run()["exit_reason"], "protection_paused")
        self.alerts.notify.return_value = {"status": "sent"}
        self.assertEqual(self.runner(io).run()["notifications"]["sent"], 1)
        ctrl = io.issues["ctrl-1"]["metadata"]
        plans = {k[3:]: dict(id=k, data=dict(autopilot=r)) for k, r in io.autopilots.items()}
        health = dict(pending_or_running=0, blockers=[])
        def eligible():
            return watch.backlog_ids(self.home, cfg, plans, health, ctrl)
        self.assertEqual(set(eligible()), {"ap-dev", "ap-qa", "ap-qa_handoff"})
        for key in ("mtw_admin_transfer", "mtw_native_maintenance", nd.MERGE_SLOT_KEY, nd.WORK_WINDOW_KEY):
            ctrl[key] = "held"
            self.assertFalse(eligible())
            del ctrl[key]
        health["pending_or_running"] = 1
        self.assertFalse(eligible())
        health["pending_or_running"] = 0
        ctrl["mtw_native_operator_hold"] = "optimization"
        self.assertFalse(eligible())

    def _interrupted_merge(self):
        _, io = self.fixture._merged_issue()
        item = io.issues["bug-same-tree"]
        iid, meta = item["id"], item["metadata"]
        ticket = meta["mtw_ticket"]
        item["assignee_id"] = "agent-verify"
        meta.update(mtw_merge_request=f"{ticket}|905|{fixtures.SHA_COMMIT}|{fixtures.SHA_BASE}",
                    mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-verify", role="verify",
                        stage="mtw:verify:ci", state="assigned", run_id="r", prior_run_ids=[],
                        input=meta["mtw_published"])))
        io.runs[iid].append(dict(id="r", agent_id="agent-verify", status="failed"))
        control = io.issues["ctrl-1"]["metadata"]
        control[nd.MERGE_SLOT_KEY] = json.dumps(dict(scope=io.scope, issue=iid, pr=905,
            commit=fixtures.SHA_COMMIT, base=fixtures.SHA_BASE, ticket=ticket, verify="agent-verify"))
        pr = io.gh_responses["pr", "view", "905"]
        return io, item, control, pr

    def test_confirmed_merge_without_worker_success_goes_directly_to_verification(self):
        for outcome in (None, "human", "quota", "retry"):
            with self.subTest(outcome=outcome):
                io, item, control, _ = self._interrupted_merge()
                meta = item["metadata"]
                if outcome:
                    meta["mtw_result"] = meta["mtw_ticket"] + ":" + outcome
                if outcome == "human":
                    meta["mtw_human_action"] = meta["mtw_ticket"] + ":merge"
                report = self.runner(io).run()
                self.assertEqual(item["status"], "done")
                self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                self.assertNotIn(nd.MERGE_SLOT_KEY, control)
                self.assertEqual(len(io.runs[item["id"]]), 1)
                self.assertEqual("mtw_cooldown.agent-verify" in control, outcome == "quota")
                self.assertFalse(any(args[:2] == ("pr", "merge") for args in io.gh_calls))
                self.assertNotIn("escalate_human", [a["kind"] for a in report["actions"]])
                self.alerts.notify.assert_not_called()

    def test_interrupted_merge_still_requires_ci_and_current_ownership(self):
        for change in ("ci", "control", "head", "input", "run", "access"):
            with self.subTest(change=change):
                io, item, control, pr = self._interrupted_merge()
                d = self.runner(io)
                meta = item["metadata"]
                if change == "ci":
                    io.gh_responses["pr", "checks", "905"][0]["state"] = "PENDING"
                elif change == "head":
                    pr["headRefOid"] = fixtures.SHA_TREE
                elif change == "input":
                    meta["mtw_pr"] = "906"
                elif change == "run":
                    io.runs[item["id"]].append(dict(id="other", agent_id="agent-verify", status="completed"))
                elif change == "access":
                    meta["mtw_result"] = meta["mtw_ticket"] + ":human"
                    meta["mtw_human_action"] = meta["mtw_ticket"] + ":access"
                else:
                    def hold(*args):
                        control["mtw_native_operator_hold"] = "manual"
                        return pr
                    d._gh_pr_view = hold
                d.run()
                self.assertNotEqual(item["status"], "done")
                self.assertIn(nd.MERGE_SLOT_KEY, control)
                self.assertFalse(any(args[:2] == ("pr", "merge") for args in io.gh_calls))
                if change in ("ci", "control"):
                    self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                    if change == "control":
                        self.assertNotIn("mtw_consumed", meta)
                    else:
                        self.assertIsNone(item["assignee_id"])
                        self.assertEqual(meta["mtw_consumed"], meta["mtw_ticket"])
                else:
                    self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
                    self.runner(io).run()
                    self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))

    def test_lost_merge_readback_observes_with_a_bound_and_respects_the_requester(self):
        io, item, control, _ = self._interrupted_merge()
        item["labels"].append(dict(id="lbl-" + nd.CREATOR_ROUTE_LABEL, name=nd.CREATOR_ROUTE_LABEL))
        item["metadata"]["mtw_manual_intake"] = json.dumps(dict(
            version=1, agent=item["creator_id"], owner="requester", scope=io.scope, run="created"))
        with patch.object(nd.NativeDispatcher, "_gh_pr_view", side_effect=nd.GitHubReadUnavailable()):
            self.runner(io).run()
            self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
            self.assertIn(nd.MERGE_SLOT_KEY, control)
            self.advance(io, minutes=15)
            self.runner(io).run()
            self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
            self.assertEqual(item["assignee_id"], "requester")
        item["assignee_id"] = "someone-else"
        self.runner(io).run()
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        item["assignee_id"] = "requester"
        self.runner(io).run()
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.runner(io).run()
        self.assertEqual(item["status"], "done")
        self.assertEqual(len(io.runs[item["id"]]), 1)

    def test_merge_result_lost_before_run_binding_recovers_without_escalating(self):
        io, item, _, _ = self._interrupted_merge()
        meta = item["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        meta["mtw_native_claim"] = json.dumps(dict(claim, state="prepared", run_id=None))
        report = self.runner(io).run()
        self.assertEqual(report["closed"], 1)
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.alerts.notify.assert_not_called()

    def test_post_request_failure_rechecks_merged_head_without_second_merge(self):
        io, item, control, pr = self._interrupted_merge()
        iid = item["id"]
        pr["state"] = "OPEN"
        self.runner(io).run()
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertIn(nd.MERGE_SLOT_KEY, control)
        self.advance(io, minutes=16)
        self.runner(io).run()
        self.assertIn(nd.MERGE_SLOT_KEY, control)
        self.assertIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        pr["state"] = "MERGED"
        self.runner(io).run()
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.runner(io).run()
        self.assertEqual(item["status"], "done")
        self.assertNotIn(nd.MERGE_SLOT_KEY, control)
        self.assertEqual(len(io.runs[iid]), 1)
        self.assertFalse(any(args[:2] == ("pr", "merge") for args in io.gh_calls))

    def test_pr_ticket_lost_merge_result_requires_original_request_and_ci(self):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        iid = "pr-request"
        item = io.add_issue(iid, creator_type="member", creator_id=cfg["tech_lead"],
                            labels=("mtw:type:pr",), metadata={"mtw_native_scope": io.scope},
                            description=f"MTW_PR_REQUEST org/repo#950 dev {fixtures.SHA_COMMIT} nonce-pr1")
        pr = dict(number=950, state="OPEN", isDraft=False, isCrossRepository=False, baseRefName="dev",
                  headRefOid=fixtures.SHA_COMMIT, mergeable="MERGEABLE", mergeStateStatus="CLEAN")
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": fixtures.SHA_BASE}},
            ("pr", "view", "950"): pr,
            ("pr", "checks", "950"): [{"name": "Skill validation", "state": "SUCCESS"}],
        }
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        meta = item["metadata"]
        meta["mtw_merge_request"] = f"{meta['mtw_ticket']}|950|{fixtures.SHA_COMMIT}|dev"
        io.runs[iid][-1]["status"] = "failed"
        pr.update(state="MERGED", mergeCommit=dict(oid=fixtures.SHA_MERGED))
        io.gh_responses["git/ref/heads/dev"]["object"]["sha"] = fixtures.SHA_MERGED
        self.assertEqual(self.runner(io).run()["closed"], 1)
        self.assertEqual(item["status"], "done")
        self.assertEqual(len(io.runs[iid]), 1)
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertFalse(any(args[:2] == ("pr", "merge") for args in io.gh_calls))

    def test_intake_without_proof_is_never_unlocked(self):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        ctrl = io.issues["ctrl-1"]["metadata"]
        key = "mtw_finding." + "b"*32
        ctrl[key] = "agent-qa"
        self.runner(io).run()
        self.assertIn(key, ctrl)
        self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "intake_uncertain")
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_watchdog_does_not_send_or_dedupe_until_resume_wait_expires(self):
        import os
        from datetime import datetime, timezone
        from native_health import health_summary

        now = datetime(2026, 12, 21, 7, 47, tzinfo=timezone.utc)
        state = dict(fixtures.make_config(), owner="admin-1",
                     activation=dict(status="awaiting_run", window_resumed_at=now.isoformat(),
                                     window_resumed_rules={"dev": "dev-ap"}))
        plans = {"dev": dict(id="dev-ap", data=dict(autopilot=dict(status="active")))}
        rows = {"dev": [dict(id="held", status="completed", created_at="2026-12-21T07:44:48Z")]}
        checks = [health_summary(state, plans, rows, {}, now + timedelta(minutes=i)) for i in (2, 15)]
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", side_effect=checks),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            waiting = watch.check(self.home, apply=True)
            self.assertEqual(waiting["waiting_after_resume"], ["dev"])
            self.alerts.notify.assert_not_called()
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "dispatch_stalled")
            detail, = self.alerts.notify.call_args.kwargs["details"]
            self.assertIn("mtw:Dispatchbot统一派发工单", detail)
            self.assertIn("心跳缺失", detail)
            self.assertIn("missing_or_stale_heartbeat:dev", detail)

    def test_scheduled_run_alert_explains_evidence_and_action(self):
        detail = watch.describe_blocker("scheduled_run_unverified:dev")
        self.assertIn("mtw:Dispatchbot统一派发工单", detail)
        self.assertIn("无法匹配到有状态的 Run", detail)
        self.assertIn("触发时间", detail)
        self.assertIn("手动 Run 不能证明", detail)
        self.assertIn("scheduled_run_unverified:dev", detail)
        self.assertIn("未识别", watch.describe_blocker("new_blocker:dev"))

    def test_quota_not_deduplicated_by_heartbeat_warning(self):
        import os
        state = dict(fixtures.make_config(), owner="admin-1")
        server = feishu.FakeFeishuServer()
        notifier = feishu.NativeDispatchFeishuIntegrationTests()._make_notifier(self.home, server)
        health = dict(status="degraded", operator_hold=None, blockers=["missing_or_stale_heartbeat:dev"])
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=notifier)):
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            health["blockers"].append("provider_quota:qa")
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"sent": 1})
            self.assertIn("provider_quota", str(server.requests[-1]))
            self.assertIn("ou_admin", str(server.requests[-1]))
            health["blockers"].append("provider_quota:dev")
            self.assertEqual(watch.check(self.home, apply=True)["notices"], {"skipped_dedupe": 1})
            self.assertEqual(len(server.requests), 2)

    def test_catalog_lag_stays_local_without_hiding_core_failures(self):
        import os
        import time
        state = dict(fixtures.make_config(), owner="admin-1")
        health = dict(status="degraded", operator_hold=None, blockers=["scan_catalog:behind"])
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={}),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()
            health["blockers"].append("missing_or_stale_heartbeat:dev")
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["details"], [watch.describe_blocker("missing_or_stale_heartbeat:dev")])
            health["blockers"] = ["scan_catalog:behind"]
            path = self.home / "watchdog.json"
            record = json.loads(path.read_text(encoding="utf8"))
            record["catalog_behind_since"] = int(time.time()) - 86400
            path.write_text(json.dumps(record), encoding="utf8")
            self.alerts.notify.reset_mock()
            report = watch.check(self.home, apply=True)
            self.assertEqual(report["suppressed_blockers"], ["scan_catalog:behind"])
            self.alerts.notify.assert_not_called()
            health["blockers"] = []
            watch.check(self.home, apply=True)
            self.assertIsNone(json.loads(path.read_text(encoding="utf8"))["catalog_behind_since"])
            self.alerts.notify.reset_mock()
            health["blockers"] = ["scan_catalog:behind"]
            watch.check(self.home, apply=True)
            self.alerts.notify.assert_not_called()

    def test_watchdog_tracks_labels_without_reminders_or_resolution_posts(self):
        import os
        state = dict(fixtures.make_config(), owner="admin")
        row = dict(id="bug", identifier="P-1", status="todo",
                   metadata=dict(mtw_native_scope=watch.scope_digest(state), mtw_ticket="ticket"),
                   labels=[{"name": nd.NEED_HUMAN_LABEL}])
        health = dict(status="paused", operator_hold="protection", blockers=[])
        path = self.home / "watchdog.json"
        with (patch.dict(os.environ, MULTICA_TASK_ID="", MULTICA_AGENT_ID="", MULTICA_RUN_ID=""),
              patch.object(watch, "native_state", return_value=state),
              patch.object(watch, "inspect", return_value=health),
              patch.object(watch, "inventory", return_value={"bug": row}),
              patch.object(watch, "cli", return_value=[]),
              patch.object(watch.FeishuNotifier, "from_cache_dir", return_value=self.alerts)):
            watch.check(self.home)
            self.assertFalse(path.exists())
            watch.check(self.home, apply=True)
            self.assertEqual(self.alerts.notify.call_args.kwargs["reason"], "protection_paused")
            self.alerts.notify.reset_mock()
            saved = json.loads(path.read_text())
            saved["pending"]["bug"]["since"] -= 86401
            path.write_text(json.dumps(saved))
            row["metadata"][nd.NOTICE_KEY] = json.dumps(dict(ticket="ticket", reason="qa_reported_human"))
            for hold in ("manual", None):
                health.update(status="active", operator_hold=hold)
                self.assertEqual(watch.check(self.home, apply=True)["pending"], 1)
                self.alerts.notify.assert_not_called()
            row["labels"] = []
            self.assertEqual(watch.check(self.home, apply=True)["pending"], 0)
            self.alerts.notify.assert_not_called()
            self.assertFalse(json.loads(path.read_text())["pending"])

    def test_deployment_history_paginates_and_fails_closed_on_overlap(self):
        io = qa.catalog([qa.path()])
        rows = [dict(id=i, name="deploy", workflow_id=1, run_number=i, status="completed",
                     conclusion="success") for i in (1, 2)]
        for second in (rows[0], rows[1]):
            with patch.object(io, "gh", side_effect=[dict(total_count=2, workflow_runs=[r])
                                                     for r in (rows[0], second)]):
                d = self.runner(io, "qa")
                if second is rows[0]:
                    with self.assertRaises(nd.GitHubReadUnavailable):
                        d._qa_deploy_runs(fixtures.SHA_TIP)
                else:
                    self.assertEqual(d._qa_deploy_runs(fixtures.SHA_TIP), [rows[1]])

    def test_ack_requires_current_issue_time_identity_and_human_comment(self):
        state = dict(owner="admin", tech_lead="lead")
        row = dict(author_type="member", author_id="lead", issue_id="i", content="/mtw ack",
                   created_at="1970-01-01T00:01:45Z")
        for diff in ({}, dict(author_id="other"), dict(issue_id="other"), dict(source_task_id="agent"),
                     dict(created_at="1970-01-01T00:00:01Z"), dict(content="ok")):
            with patch.object(watch, "cli", return_value=[dict(row, **diff)]):
                self.assertEqual(watch.acknowledged(state, "i", 100, 110), not diff)

    def test_assigned_merge_without_run_preserves_fence_until_reconciled(self):
        cfg, io = self.fixture._merge_ready()
        d = self.runner(io)
        def no_run(iid, agent, **kw):
            io.issues[iid]["assignee_id"] = agent
        with patch.object(d, "_assign", side_effect=no_run):
            d.run()
        control = io.issues["ctrl-1"]["metadata"]
        first = control[nd.MERGE_SLOT_KEY]
        self.advance(io)
        for _ in range(3):
            self.runner(io).run()
            self.assertEqual(control[nd.MERGE_SLOT_KEY], first)
            self.assertFalse(io.runs["bug-ci"])
        self.assertIsNone(io.issues["bug-ci"]["assignee_id"])
        self.runner(io).run()
        self.assertNotIn(nd.MERGE_SLOT_KEY, control)
        self.assertEqual(self.runner(io).run()["dispatched"], 1)

    def test_handoff_pre_clears_stale_keys_under_8kb_limit_on_merged_ci(self):
        cfg, io = self.fixture._merge_ready()
        issue = io.issues["bug-ci"]
        meta = issue["metadata"]
        # Dispatch merge first so a live mtw:verify:ci ticket + merge slot exist.
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        ticket = meta["mtw_ticket"]
        io.runs["bug-ci"][-1]["status"] = "completed"
        io.gh_responses["pr", "view"].update(state="MERGED", mergeCommit={"oid": fixtures.SHA_COMMIT})
        io.gh_responses["compare"] = {"status": "identical"}
        # Pack realistic BMTX-109-style bloat (~7.5 KB) with stale/obsolete keys + candidate files.
        files = [f"frontend/src/components/creator/file_{i:02d}_long_component_name.tsx" for i in range(22)]
        meta.update(
            mtw_result=ticket + ":awaiting_merge",
            mtw_native_wait="merge",
            mtw_observation_wait=json.dumps({"reason": "mergeability_pending", "since": 1, "ticket": "old"}),
            mtw_native_preflight=json.dumps({"ticket": ticket, "agent": "agent-verify", "status": "ready", "reasons": []}),
            mtw_human_action="100.old.dev.agent-dev:decision",
            mtw_native_retry_run="old-run-id-0000-0000-0000-000000000001",
            mtw_native_retry_until="0",
            mtw_review_input="200.r.review.agent-review:" + meta["mtw_candidate"],
            mtw_reviewed="200.r.review.agent-review:" + meta["mtw_candidate"],
            mtw_tested="300.v.verify.agent-verify:200.r.review.agent-review:" + meta["mtw_candidate"],
            mtw_delivery=f"400.d.verify.agent-verify:300.v.verify.agent-verify:{fixtures.SHA_COMMIT}",
            mtw_candidate_files=json.dumps({"candidate": meta["mtw_candidate"], "files": files}),
            mtw_extra_pad="x" * 3400,
        )
        # Ensure current metadata is close to 8 KB so naive handoff marker write would overflow.
        cur_bytes = len(json.dumps(meta, separators=(",", ":")).encode("utf-8"))
        self.assertGreater(cur_bytes, 7300)
        self.assertLess(cur_bytes, 8192)

        d = self.runner(io)
        original_set = d._set_meta

        def enforce_8kb(iid, key, value, **kwargs):
            if iid == "bug-ci":
                trial = dict(issue["metadata"], **{key: value})
                if len(json.dumps(trial, separators=(",", ":")).encode("utf-8")) > 8192:
                    raise RuntimeError("Invalid request: metadata exceeds the 8KB size limit")
            return original_set(iid, key, value, **kwargs)

        with patch.object(d, "_set_meta", side_effect=enforce_8kb):
            report = d.run()
        self.assertEqual(report["blocked"], [])
        self.assertEqual(meta["mtw_consumed"], ticket)
        for stale in ("mtw_observation_wait", "mtw_native_preflight", "mtw_human_action",
                      "mtw_native_retry_run", "mtw_native_retry_until", "mtw_candidate_files",
                      "mtw_review_input", "mtw_delivery", "mtw_tested", "mtw_reviewed"):
            self.assertNotIn(stale, meta)
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_emergency_reclaim_drops_candidate_files_on_8kb_handoff_overflow(self):
        _, io, item = self.fixture._finished_dev()
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        files = [f"backend/app/module_{i:02d}_extra_long_path.py" for i in range(25)]
        meta["mtw_candidate_files"] = json.dumps({"candidate": meta["mtw_candidate"], "files": files})
        meta["mtw_extra_pad"] = "p" * 6200
        self.assertGreater(len(json.dumps(meta, separators=(",", ":")).encode("utf-8")), 7900)
        self.assertLess(len(json.dumps(meta, separators=(",", ":")).encode("utf-8")), 8192)
        d = self.runner(io)
        original_set = d._set_meta

        def enforce_8kb(iid, key, value, **kwargs):
            if iid == item["id"]:
                trial = dict(meta, **{key: value})
                if len(json.dumps(trial, separators=(",", ":")).encode("utf-8")) > 8192:
                    raise RuntimeError("Invalid request: metadata exceeds the 8KB size limit")
            return original_set(iid, key, value, **kwargs)

        with patch.object(d, "_set_meta", side_effect=enforce_8kb):
            with d._isolate_issue(item):
                d._complete_handoff(item, ticket=ticket, next_status="in_review",
                                    add_labels=["mtw:review:pending"], unassign=True)
        self.assertEqual(d.report["blocked"], [])
        self.assertEqual(meta["mtw_consumed"], ticket)
        self.assertNotIn("mtw_candidate_files", meta)

    def test_merge_claim_releases_slot_on_unrecoverable_8kb_error(self):
        _, io = self.fixture._merge_ready()
        d = self.runner(io)
        original_set = d._set_meta

        def reject_claim(iid, key, value, **kwargs):
            if iid == "bug-ci" and key == "mtw_native_claim":
                raise RuntimeError("Invalid request: metadata exceeds the 8KB size limit")
            return original_set(iid, key, value, **kwargs)

        with patch.object(d, "_set_meta", side_effect=reject_claim):
            report = d.run()
        self.assertEqual(report["blocked"], [{"id": "bug-ci", "reason": "issue_metadata_capacity"}])
        self.assertNotIn(nd.MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_platform_auto_retry_run_accepted_by_workers_and_dispatch(self):
        import dispatch_runtime as dr
        import native_contract as nc
        import worker_context as wc

        cfg, io, item = self.fixture._finished_dev()
        item["workspace_id"] = "ws-1"
        meta = item["metadata"]
        ticket = meta["mtw_ticket"]
        claim = json.loads(meta["mtw_native_claim"])
        r1 = io.runs[item["id"]][0]
        r1["status"] = "failed"
        r1["attempt"] = 1
        r2 = {
            "id": "dev-run-retry-2",
            "agent_id": claim["agent"],
            "status": "running",
            "attempt": 2,
            "parent_task_id": r1["id"],
            "attribution": {"retry_of_task_id": r1["id"]},
        }
        io.runs[item["id"]].append(r2)

        # Active auto-retry is accepted by active_claim_run, worker_context and worker_done.
        self.assertEqual(nc.active_claim_run(claim, [r2], [r1, r2]), "dev-run-retry-2")
        ctx_args = type("Args", (), dict(
            workspace="ws-1", project="proj-1", scope=cfg["native_scope"],
            agent=claim["agent"], issue=item["id"], role="dev",
        ))()
        ctx_cli = lambda *a, **kw: [] if a[:3] == ("issue", "comment", "list") else io.cli(*a, **kw)
        ctx = wc.context(ctx_cli, ctx_args)
        self.assertEqual(ctx["run"], "dev-run-retry-2")
        meta["mtw_result"] = ticket + ":fail"
        self.assertEqual(dr.worker_done(io.cli, item["id"], ticket)["files"], 0)

        # Unrelated run without retry_of_task_id is still rejected.
        stray = {"id": "stray-run", "agent_id": claim["agent"], "status": "running", "attempt": 1}
        self.assertIsNone(nc.active_claim_run(claim, [stray], [r1, stray]))

        # Dispatch advances claim.run_id to retry run while active, keeping r1 in prior_run_ids.
        d = self.runner(io)
        d.run()
        synced = json.loads(meta["mtw_native_claim"])
        self.assertEqual(synced["run_id"], "dev-run-retry-2")
        self.assertIn(r1["id"], synced["prior_run_ids"])

        # Chained attempt 3 completes and Dispatch processes its terminal result cleanly.
        r2["status"] = "failed"
        r3 = {
            "id": "dev-run-retry-3",
            "agent_id": claim["agent"],
            "status": "completed",
            "attempt": 3,
            "parent_task_id": r2["id"],
            "attribution": {"retry_of_task_id": r2["id"]},
        }
        io.runs[item["id"]].append(r3)
        meta["mtw_result"] = ticket + ":review"
        report = self.runner(io).run()
        self.assertEqual(report["handoffs"], 1)
        self.assertEqual(meta["mtw_consumed"], ticket)
        self.assertEqual(item["status"], "in_review")

    def test_prepared_claim_rejects_ambiguous_retry_history(self):
        from native_contract import active_claim_run

        claim = dict(agent="agent-dev", state="prepared", prior_run_ids=["prior"])
        prior = dict(id="prior", agent_id=claim["agent"], status="failed")
        root = dict(id="root", agent_id=claim["agent"], status="failed")
        retry = dict(id="retry", agent_id=claim["agent"], status="failed",
                     attribution={"retry_of_task_id": root["id"]})
        tip = dict(id="tip", agent_id=claim["agent"], status="running",
                   attribution={"retry_of_task_id": retry["id"]})

        self.assertEqual(active_claim_run(claim, [tip], [tip, prior, retry, root]), tip["id"])
        invalid_histories = {
            "fork": [prior, root, retry, tip, dict(retry, id="sibling")],
            "foreign owner": [prior, root, dict(retry, agent_id="another-agent"), tip],
            "nonterminal parent": [prior, dict(root, status="running"), retry, tip],
            "missing parent": [prior, root, tip],
            "retry from prior ticket": [prior, dict(tip, attribution={"retry_of_task_id": prior["id"]})],
        }
        for case, history in invalid_histories.items():
            with self.subTest(case=case):
                active = [row for row in history if row["id"] == tip["id"]]
                self.assertIsNone(active_claim_run(claim, active, history))

    def test_candidate_file_budget_counts_utf8_and_preserves_complete_list(self):
        import dispatch_runtime as dr

        cfg, io, issue = self.fixture._finished_dev()
        issue["identifier"] = "BMTX-109"
        work = self.home / "bmtx-109-opt"
        work.mkdir()
        meta = issue["metadata"]
        meta["mtw_issue_workspace"] = json.dumps(dict(
            issue=issue["id"], state="ready", path=str(work), branch="mtw/bmtx-109-opt",
            scope=cfg["native_scope"],
        ))
        ticket = meta["mtw_ticket"]
        claim = json.loads(meta["mtw_native_claim"])
        files = [f"src/{i:02d}-" + "测" * 21 + ".py" for i in range(8)]
        payload = dict(candidate=meta["mtw_candidate"], files=files)
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        payload_bytes = len(encoded.encode("utf-8"))
        overhead = len(json.dumps(dict(meta, padding=""), ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
        remaining = 5200 - overhead - payload_bytes
        self.assertGreater(remaining, 0)

        with patch.object(Path, "cwd", return_value=work), patch.object(
                dr, "git_changed_paths", return_value=[*reversed(files), files[0]]):
            meta["padding"] = "x" * (remaining + 1)
            self.assertEqual(dr.record_candidate_files(io.cli, issue, meta, claim, ticket), 0)
            self.assertNotIn("mtw_candidate_files", meta)
            self.assertFalse(io.calls)

            meta["padding"] = "x" * remaining
            self.assertEqual(dr.record_candidate_files(io.cli, issue, meta, claim, ticket), len(files))
            self.assertEqual(json.loads(meta["mtw_candidate_files"]), payload)

    def test_worker_done_skips_candidate_files_when_metadata_near_capacity(self):
        import dispatch_runtime as dr

        cfg, io, issue = self.fixture._finished_dev()
        issue["identifier"] = "BMTX-109"
        work = self.home / "bmtx-109-opt"
        work.mkdir()
        meta = issue["metadata"]
        meta["mtw_issue_workspace"] = json.dumps(dict(
            issue="feature", state="ready", path=str(work), branch="mtw/bmtx-109-opt", scope=cfg["native_scope"],
        ))
        meta["mtw_big_pad"] = "z" * 4900
        io.runs["feature"][0]["status"] = "running"
        files = b"\0".join(f"frontend/src/file_{i:02d}.ts".encode() for i in range(20)) + b"\0"
        with patch.object(Path, "cwd", return_value=work), patch(
                "dispatch_runtime.subprocess.check_output", return_value=files):
            result = dr.worker_done(io.cli, "feature", meta["mtw_ticket"])
        self.assertEqual(result["files"], 0)
        self.assertNotIn("mtw_candidate_files", meta)

    def test_prewrite_deliver_infra_retry_uses_short_cooldown_not_45m_freeze(self):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        ticket = "940.n1.verify.agent-verify"
        cand = f"100.d1.dev.agent-dev:{fixtures.SHA_BASE}:{fixtures.SHA_BASE}:-:-:{fixtures.SHA_TREE}"
        tested = f"300.v1.verify.agent-verify:200.r1.review.agent-review:{cand}"
        claim = dict(ticket=ticket, agent="agent-verify", role="verify", stage="mtw:verify:deliver",
                     run_id="run-deliv-1", state="assigned", input=tested)
        item = io.add_issue(
            "bug-deliver",
            status="in_review",
            assignee="agent-verify",
            labels=("mtw:type:bug", fixtures.QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:deliver"),
            metadata=dict(
                mtw_native_scope=cfg["native_scope"],
                mtw_ticket=ticket,
                mtw_candidate=cand,
                mtw_tested=tested,
                mtw_native_claim=json.dumps(claim),
                mtw_result=f"{ticket}:retry",
            ),
        )
        io.runs["bug-deliver"] = [{"id": "run-deliv-1", "agent_id": "agent-verify", "status": "completed"}]
        runner = self.runner(io)
        runner.run()
        meta = item["metadata"]
        self.assertEqual(meta["mtw_native_retry_until"], "0")
        cd = json.loads(io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-verify"])
        self.assertLessEqual(cd["until"] - int(io.now().timestamp()), 600)

        # If mtw_delivery already started under this ticket, preserve the conservative 45m cooldown.
        ticket2 = "941.n2.verify.agent-verify"
        claim2 = dict(claim, ticket=ticket2, run_id="run-deliv-2")
        item["assignee_id"] = "agent-verify"
        meta.update(
            mtw_ticket=ticket2,
            mtw_native_claim=json.dumps(claim2),
            mtw_delivery=f"{ticket2}:300.v1.verify.agent-verify:prepared",
            mtw_result=f"{ticket2}:retry",
        )
        meta.pop("mtw_consumed", None)
        io.runs["bug-deliver"].append({"id": "run-deliv-2", "agent_id": "agent-verify", "status": "completed"})
        self.runner(io).run()
        self.assertGreater(int(meta["mtw_native_retry_until"]) - int(io.now().timestamp()), 2000)

    def test_dispatch_accepts_stage2_passed_with_disjoint_tip_drift(self):
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        ticket = "950.n1.verify.agent-verify"
        cand = f"100.d1.dev.agent-dev:{fixtures.SHA_BASE}:{fixtures.SHA_BASE}:-:-:{fixtures.SHA_TREE}"
        pub = f"400.p1.verify.agent-verify:910:{fixtures.SHA_COMMIT}:300.v1.verify.agent-verify:200.r1.review.agent-review:{cand}"
        merged = "d" * 40
        tip1 = "e" * 40
        tip2 = "f" * 40
        claim = dict(ticket=ticket, agent="agent-verify", role="verify", stage="mtw:verify:stage-2",
                     run_id="run-s2", state="assigned", input=pub)
        item = io.add_issue(
            "bug-s2",
            status="in_review",
            assignee="agent-verify",
            labels=("mtw:type:bug", fixtures.QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:stage-2"),
            metadata=dict(
                mtw_native_scope=cfg["native_scope"],
                mtw_ticket=ticket,
                mtw_pr="910",
                mtw_candidate=cand,
                mtw_published=pub,
                mtw_merged=f"910:{merged}",
                mtw_verified=f"{ticket}:910:{merged}:{tip1}:{fixtures.SHA_TREE}:2:{merged}",
                mtw_native_claim=json.dumps(claim),
                mtw_result=f"{ticket}:passed",
            ),
        )
        io.runs["bug-s2"] = [{"id": "run-s2", "agent_id": "agent-verify", "status": "completed"}]
        io.gh_responses[("pr", "view")] = dict(
            number=910, state="MERGED", isDraft=False, baseRefName=cfg["branch"],
            headRefName="fix/s2", headRefOid=fixtures.SHA_COMMIT, mergeCommit=dict(oid=merged), isCrossRepository=False,
        )
        io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": tip2}}
        io.gh_responses[f"compare/{fixtures.SHA_BASE}...{fixtures.SHA_COMMIT}"] = dict(
            status="ahead", files=[dict(filename="backend/scripts/export_pipeline_catalog.py")]
        )
        io.gh_responses[f"compare/{merged}...{tip1}"] = dict(
            status="ahead", files=[dict(filename="backend/app/dsh/skills.py")]
        )
        io.gh_responses[f"compare/{tip1}...{tip2}"] = dict(
            status="ahead", files=[dict(filename="frontend/src/other.ts")]
        )
        self.runner(io).run()
        self.assertEqual(item["status"], "done")

    def test_verify_report_failure_covers_deliver_and_ci_and_recovers_committed_delivery_fast(self):
        import test_native_verify as vf

        helper = vf.NativeVerifyTests()
        io_v = vf.FakeVerifyIO(self.home)
        for stage in ("mtw:verify:deliver", "mtw:verify:ci", "mtw:merge:pending"):
            ticket = f"600.n6.verify.{vf.VER_ID}"
            claim, meta = helper._seed_issue(io_v, stage=stage, ticket=ticket)
            io_v.runs[vf.ISSUE_ID] = [dict(id="run-v", status="running", agent_id=vf.VER_ID)]
            meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-v"))
            verifier = helper._make_verifier(io_v)
            self.assertTrue(verifier.report_failure(ticket, "human")["ok"], stage)

            # Safe pre-publish / pre-merge retry is also accepted
            ticket_r = f"601.n7.verify.{vf.VER_ID}"
            claim_r, meta_r = helper._seed_issue(io_v, stage=stage, ticket=ticket_r)
            io_v.runs[vf.ISSUE_ID] = [dict(id="run-vr", status="running", agent_id=vf.VER_ID)]
            meta_r["mtw_native_claim"] = json.dumps(dict(claim_r, run_id="run-vr"))
            verifier_r = helper._make_verifier(io_v)
            self.assertTrue(verifier_r.report_failure(ticket_r, "retry")["ok"], stage)

        # In NativeDispatcher, a recorded valid commit SHA in mtw_delivery without mtw_published uses fast 5m retry!
        cfg = fixtures.make_config()
        io = fixtures.FakeIO(cfg)
        ticket_d = "700.d1.verify.agent-verify"
        cand = f"100.c1.dev.agent-dev:{fixtures.SHA_BASE}:{fixtures.SHA_BASE}:-:-:{fixtures.SHA_TREE}"
        tested = f"300.v1.verify.agent-verify:200.r1.review.agent-review:{cand}"
        claim_d = dict(ticket=ticket_d, agent="agent-verify", role="verify", stage="mtw:verify:deliver",
                       run_id="run-d1", state="assigned", input=tested)
        item = io.add_issue(
            "bug-deliv-fast",
            status="in_review",
            assignee="agent-verify",
            labels=("mtw:type:bug", fixtures.QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:deliver"),
            metadata=dict(
                mtw_native_scope=cfg["native_scope"],
                mtw_ticket=ticket_d,
                mtw_candidate=cand,
                mtw_tested=tested,
                mtw_delivery=f"{ticket_d}:300.v1.verify.agent-verify:{fixtures.SHA_COMMIT}",
                mtw_native_claim=json.dumps(claim_d),
                mtw_result=f"{ticket_d}:retry",
            ),
        )
        io.runs["bug-deliv-fast"] = [{"id": "run-d1", "agent_id": "agent-verify", "status": "completed"}]
        self.runner(io).run()
        self.assertLessEqual(int(item["metadata"]["mtw_native_retry_until"]) - int(io.now().timestamp()), 300)

    def test_mergeability_wait_keeps_observing_without_alerting_even_on_unchanged_refs(self):
        _, io = self.fixture._merge_ready()
        item = io.issues["bug-ci"]
        io.gh_responses[("pr", "view")].update(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN")

        def alerts():
            return [c for c in self.alerts.notify.call_args_list if c.kwargs.get("reason") == "mergeability_pending"]

        def run():
            self.runner(io).run()
            return json.loads(item["metadata"]["mtw_observation_wait"])

        mark = run()
        self.assertEqual((mark["reason"], mark["scope"]), ("mergeability_pending", f"{fixtures.SHA_TIP}:{fixtures.SHA_COMMIT}"))
        # Other tickets keep merging into the target branch; every advance restarts GitHub's
        # mergeability computation, so a cumulative wait is not a stuck PR.
        for tip in ("ad" * 20, "be" * 20):
            self.advance(io, minutes=20)
            io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": tip}}
            io.gh_responses[f"compare/{fixtures.SHA_BASE}...{tip}"] = {"status": "ahead"}
            self.assertEqual(run()["scope"], f"{tip}:{fixtures.SHA_COMMIT}")
        self.assertEqual(alerts(), [])
        self.advance(io, minutes=29)
        unchanged = run()
        self.assertEqual(alerts(), [])
        self.advance(io, minutes=120)
        self.assertEqual(run(), unchanged)
        self.assertEqual(alerts(), [])
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))

    def test_fresh_pr_empty_checks_waits_gracefully_and_wake_does_not_coalesce_completed_run(self):
        import check_runtime
        import dispatch_runtime
        import worker_context

        # 1. Brand-new PR (<120s since mtw_published) with rows == [] waits for GitHub Actions check registration instead of need-human
        cfg, io = self.fixture._merge_ready()
        item = io.issues["bug-ci"]
        now_ts = int(io.now().timestamp())
        fresh_pub_ticket = f"{now_ts - 15}.p1.verify.agent-verify"
        old_pub = item["metadata"]["mtw_published"]
        item["metadata"]["mtw_published"] = fresh_pub_ticket + ":" + old_pub.split(":", 1)[1]
        io.gh_responses["pr", "checks"] = []
        self.runner(io).run()
        self.assertNotIn(nd.NEED_HUMAN_LABEL, nd.issue_labels(item))
        self.assertEqual(json.loads(item["metadata"]["mtw_observation_wait"])["reason"], "github_check_pending")

        # 2. wake_dispatch triggers immediately even if an already-completed autopilot run started <30s ago
        row = io.ap_runs["ap-dev"][0]
        row["status"] = "completed"
        row["triggered_at"] = (io.now() - timedelta(seconds=5)).isoformat()
        _, io_dev, dev_item = self.fixture._finished_dev()
        dev_item["workspace_id"] = io_dev.config["workspace"]
        io_dev.ap_runs["ap-dev"][0]["status"] = "completed"
        io_dev.ap_runs["ap-dev"][0]["triggered_at"] = (io_dev.now() - timedelta(seconds=5)).isoformat()
        dev_claim = json.loads(dev_item["metadata"]["mtw_native_claim"])
        dev_claim["dispatch_wake"] = dict(rule="ap-dev", agent=cfg["dispatcher_agent"], control="ctrl-1")
        dev_item["metadata"]["mtw_native_claim"] = json.dumps(dev_claim)
        triggered = []
        def wake_cli(*args):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], workspace_id=cfg["workspace"],
                            owner_id="owner", permission_mode="private")
            if args[:2] == ("autopilot", "trigger"):
                triggered.append(args[-1])
                return {}
            return io_dev.cli(*args)
        # Ensure we test outside the 75s schedule_due window
        wake_now = io_dev.now().replace(minute=1, second=10)
        self.assertEqual(dispatch_runtime.wake_dispatch(wake_cli, dev_item, dev_claim, wake_now), "requested")
        self.assertEqual(triggered, ["ap-dev"])

        # 3. check_runtime.execute(..., stop_on_failure=True) short-circuits immediately when prefix fails
        executed = []
        cmds = [check_runtime.DIFF_CHECK, *check_runtime.BATCH]
        def fail_prefix(idx, cmd):
            executed.append(idx)
            return {"index": idx, "exit_code": 1 if idx == 1 else 0}
        res_short = check_runtime.execute(cmds, fail_prefix, stop_on_failure=True)
        self.assertEqual([r["index"] for r in res_short], [1])
        self.assertEqual(executed, [1])

        # 4. worker_context.preview redacts URL credentials BEFORE boundary slicing without wiping whole titles
        url_line = "prefix-" + ("x" * 20) + " https://admin:superSecretPass@internal.example.com/api"
        clipped = worker_context.preview(url_line, 42)
        self.assertNotIn("superSecret", clipped)
        self.assertNotIn("admin:", clipped)
        title_line = worker_context.preview("mtw:[bug] Fix auth refresh token=ghp_abc123", 120)
        self.assertIn("Fix auth refresh", title_line)
        self.assertNotIn("ghp_abc123", title_line)

    def test_fast_retry_avoids_cron_phase_slip_and_pre_start_failure_uses_short_backoff(self):
        # 1. Standard fast infrastructure retry uses 180s (retry 1) and 480s (retry 2) so */5 cron never slips a full tick.
        cfg, io, item = self.fixture._finished_dev()
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":retry"
        io.runs["feature"][-1]["status"] = "completed"
        self.runner(io).run()
        cd1 = json.loads(io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])
        self.assertEqual(cd1["until"] - int(io.now().timestamp()), 180)

        io.now_dt += timedelta(seconds=181)
        self.assertEqual(self.runner(io).run()["dispatched"], 1)
        meta["mtw_result"] = meta["mtw_ticket"] + ":retry"
        io.runs["feature"][-1]["status"] = "completed"
        self.runner(io).run()
        cd2 = json.loads(io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])
        self.assertEqual(cd2["until"] - int(io.now().timestamp()), 480)

        # 2. Pre-start failure (started_at=None, environment_prepare_failed) uses 60s on retry 1 and 180s on retry 2.
        cfg2, io2, item2 = self.fixture._finished_dev()
        meta2 = item2["metadata"]
        meta2.pop("mtw_result", None)
        io2.runs["feature"][-1].update(
            status="failed",
            started_at=None,
            failure_reason="environment_prepare_failed",
            error="prepare task temp dir: file not found",
        )
        self.runner(io2).run()
        p1 = json.loads(io2.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])
        self.assertEqual(p1["until"] - int(io2.now().timestamp()), 60)

        io2.now_dt += timedelta(seconds=61)
        self.assertEqual(self.runner(io2).run()["dispatched"], 1)
        io2.runs["feature"][-1].update(
            status="failed",
            started_at=None,
            failure_reason="environment_prepare_failed",
        )
        self.runner(io2).run()
        p2 = json.loads(io2.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])
        self.assertEqual(p2["until"] - int(io2.now().timestamp()), 180)

    def test_dispatch_trigger_resolves_schedule_autopilot_id_and_allows_matching_run_id(self):
        cfg = fixtures.make_config()
        cfg_file = self.home / "dispatch-config.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        native_file = self.home / "native.json"
        native_file.write_text(json.dumps(dict(
            workspace=cfg["workspace"],
            project=cfg["project"],
            autopilot_id="ap-dev",
            qa_autopilot_id="ap-qa",
            embedded=cfg,
        )), encoding="utf-8")

        self.assertEqual(
            nd._resolve_trigger_mode(["schedule", "ap-dev"], cfg, config_file=str(cfg_file)),
            "dev",
        )
        self.assertEqual(
            nd._resolve_trigger_mode(["manual", "ap-qa"], cfg, config_file=str(cfg_file)),
            "qa",
        )
        with self.assertRaises(ValueError):
            nd._resolve_trigger_mode(["schedule", "ap-foreign"], cfg, config_file=str(cfg_file))
        with self.assertRaises(ValueError):
            nd._resolve_trigger_mode(["MTW_NATIVE_DISPATCH", "ap-dev"], cfg, config_file=str(cfg_file))

        # Matching autopilot_run_id passed via --task-id alongside MULTICA_TASK_ID is accepted; foreign ID is rejected.
        io = fixtures.FakeIO(cfg)
        io.ap_runs["ap-dev"][0].update(
            id="ap-run-1",
            task_id="task-1",
            status="running",
            created_at=io.now().isoformat(),
            triggered_at=io.now().isoformat(),
        )
        ok_runner = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="task-1", claimed_run_id="ap-run-1")
        ok_runner.require_live_trigger = True
        self.assertIsNone(ok_runner._check_autopilot_protection_and_staleness())

        bad_runner = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="task-1", claimed_run_id="other-run")
        bad_runner.require_live_trigger = True
        with self.assertRaises(ValueError) as ctx:
            bad_runner._check_autopilot_protection_and_staleness()
        self.assertEqual(nd._failure_reason(ctx.exception), "task_identity_mismatch")
