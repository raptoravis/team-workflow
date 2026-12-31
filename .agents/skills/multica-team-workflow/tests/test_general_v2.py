import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generalbot as gb
import general_delivery as delivery
import general_quality as quality
import general_followup as followup
from native_autopilots import rule_specs
from test_generalbot import NOW, issue

A, B, C = ("a"*40, "b"*40, "c"*40)


def state():
    return dict(project="p", workspace="w", repository="github.com/org/demo", branch="dev", owner="owner",
                agents=[dict(role="Generalbot", agent_id="g")], dev=["d"], qa=[], review=[], verify=[],
                general_version=2, general_enabled=True, control_issue="ctrl")


def session(cfg, pid):
    key = gb.scope_digest(cfg)
    row = issue(1, "mtw:type:qa-session", metadata=dict(mtw_native_scope=key, mtw_ticket="t", mtw_result="t:done"))
    mark = json.dumps(dict(id=pid, requires=[], profile="guest"))
    path = f"MTW_QA_PATH {mark}" if pid else ""
    row["description"] = (f"MTW_QA_SESSION {key} abc\n{path}\n功能 ID：\x60login\x60\n派单时 HEAD：\x60{B}\x60")
    return row


class Quality(unittest.TestCase):
    def test_exact_path_and_version_evidence(self):
        cfg = state()
        paths = [dict(id=pid, profile="guest", requires=[], focus="check", expected="ok") for pid in ("ok", "deny")]
        source = dict(tip=C, baseline=B, groups={"accounts": [dict(id="login", paths=paths, commit=A)]},
                      manifest={"login": dict(status="covered", feature_commit=A, last_passed_sha=B, unit=["check"])},
                      includes=lambda x, y: x <= y)
        rows = [session(cfg, "ok"), session(cfg, None)]
        result = quality.coverage(cfg, rows, source, NOW)
        self.assertEqual(result["totals"]["covered_paths"], 1)
        self.assertEqual(result["totals"]["full_qa"], 0)
        self.assertEqual(result["gaps"][0]["qa"], "feature_only")
        self.assertEqual(result["totals"]["automated"], 1)
        source["groups"]["accounts"][0]["commit"] = C
        result = quality.coverage(cfg, rows, source, NOW)
        gap = next(g for g in result["gaps"] if g["path"] == "ok")
        self.assertEqual(gap["qa"], "version_unconfirmed")
        self.assertEqual(gap["automation"], "stale")

    def test_no_credit_for_foreign_scope_or_failed_result(self):
        cfg = state()
        bad = session(cfg, "ok")
        bad["metadata"]["mtw_result"] = "t:human"
        other = session(dict(cfg, branch="other"), "ok")
        self.assertFalse(quality.sessions(cfg, [bad, other]))

    def test_pattern_link_is_only_a_candidate(self):
        meta = dict(mtw_candidate="x", mtw_candidate_files=json.dumps(dict(candidate="x", files=["a.py"])))
        past = issue(1, "mtw:type:bug", metadata=meta, updated_at="2026-12-19T18:00:00Z")
        current = issue(2, "mtw:type:bug", status="todo", when=NOW.isoformat(), metadata=meta)
        findings = quality.patterns([past, current])
        self.assertEqual(findings["similar"][0]["kind"], "possible_recurrence")
        self.assertEqual(findings["common_files"], [dict(file="a.py", issues=["T-1","T-2"])])
        meta["mtw_candidate"] = "y"
        self.assertFalse(quality.patterns([past, current])["common_files"])


class Tracking(unittest.TestCase):
    def test_scheduled_wait_is_not_a_stall_and_releases_the_detail_budget(self):
        cfg = state()
        ticket = "100.n.qa.qa"
        until = int(NOW.timestamp()) + 300

        def waiting(i):
            return issue(i, "mtw:type:qa-session", status="todo", metadata=dict(
                mtw_native_scope=gb.scope_digest(cfg), mtw_ticket=ticket, mtw_consumed=ticket,
                mtw_result=ticket + ":wait_account",
                mtw_qa_retry=json.dumps(dict(ticket=ticket, reason="wait_account", count=1, retry_at=until))))

        rows = [waiting(i) for i in range(21)]
        rows.append(issue(22, "mtw:type:bug", status="in_progress"))
        data = dict(issues=rows, agents=[], runtimes=[], rules={"autopilots": []}, control={})
        calls = []

        def read(*args):
            calls.append(args)
            return []

        data["runs"], unchecked = followup.collect_runs(cfg, data, {}, read, NOW)
        self.assertEqual(calls, [("issue", "runs", "22")])
        self.assertEqual(unchecked, 0)
        report = followup.diagnose(cfg, data, {}, NOW)
        self.assertEqual(report["automatic_waits"], {"wait_account": 21})
        self.assertIn("T-22", {a["target"] for a in report["alerts"]})
        self.assertIsNone(followup.scheduled_wait(rows[0], gb.scope_digest(cfg), NOW + timedelta(seconds=300)))
        rows[0]["metadata"]["mtw_consumed"] = "other"
        self.assertIsNone(followup.scheduled_wait(rows[0], gb.scope_digest(cfg), NOW))

    def test_registered_intake_and_test_workers_are_active_for_patrol(self):
        cfg = dict(state(), embedded=dict(issuebot_agent=dict(id="ib"), pools=dict(testcase=[dict(id="tc")])))
        data = dict(issues=[issue(1, status="in_review"), issue(2, status="in_progress")],
                    agents=[], runtimes=[], rules={"autopilots": []}, control={}, runs={})
        for i, aid in (("1", "ib"), ("2", "tc")):
            data["runs"][i] = [dict(id="run-" + i, issue_id=i, agent_id=aid, workspace_id="w",
                                    status="running", created_at=NOW.isoformat())]
        diag = followup.diagnose(cfg, data, {}, NOW)
        self.assertNotIn("no_active_run", {a["code"] for a in diag["alerts"]})

    def test_reported_unmarked_resumed_done_and_recurrence(self):
        cfg = state()
        row = issue(1, "mtw:need-human", status="in_progress")
        data = dict(issues=[row], agents=[], runtimes=[], rules={"autopilots":[]}, control={}, runs={})
        history = {}
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)

            def observe():
                diag = followup.diagnose(cfg, data, history, NOW + timedelta(hours=1))
                history.update(interventions=diag["interventions"])
                followup.store_history(home, cfg, history)
                self.assertEqual(followup.read_history(home, cfg)["interventions"], diag["interventions"])
                return [e["stage"] for e in diag["transitions"]]

            self.assertEqual(observe(), ["waiting_human"])
            self.assertEqual(observe(), [])
            row["labels"] = []
            run = dict(issue_id="1", agent_id="d", workspace_id="w", status="running", created_at=NOW.isoformat())
            data["runs"]["1"] = [run]
            self.assertEqual(observe(), ["awaiting_run"])
            run["created_at"] = (NOW + timedelta(hours=2)).isoformat()
            self.assertEqual(observe(), ["resumed"])
            run["status"] = "failed"
            self.assertEqual(observe(), ["run_failed"])
            row["status"] = row["status_category"] = "done"
            self.assertEqual(observe(), ["done"])
            self.assertFalse(history["interventions"])
            with self.assertRaises(ValueError):
                followup.read_history(home, dict(cfg, branch="other"))

    def test_diagnose_checks_runs_and_heartbeat(self):
        cfg = dict(state(), autopilot_id="ap")
        row = issue(1, "mtw:attempt:2", status="in_review")
        data = dict(issues=[row], agents=[], runtimes=[],
                    rules={"autopilots":[dict(id="ap", status="active")]},
                    control={"metadata": {"mtw_native_heartbeat":row["created_at"]}},
                    runs={"1":[], "ap":[{"status":"failed"}]*3})
        codes = {a["code"] for a in followup.diagnose(cfg, data, {}, NOW)["alerts"]}
        self.assertEqual(codes, {"no_active_run","rework","no_capacity","heartbeat_stale","repeated_failures"})

    def test_signed_in_run_guard_rejects_wrong_source(self):
        cfg = dict(state(), general_commits_autopilot_id="wh")
        spec = rule_specs(cfg)["general_commits"]
        rule = dict(id="wh", assignee_type="agent", assignee_id="g", status="active", created_by_id="owner",
                    execution_mode="run_only", created_by_type="member", workspace_id="w", project_id="p",
                    description=spec["prompt"], title=spec["title"])
        trigger = dict(kind="webhook", enabled=True, event_filters=spec["filters"])
        run = dict(task_id="task", autopilot_id="wh", source="schedule", status="running")

        def api(*args):
            if args[1] == "get":
                return dict(autopilot=rule, triggers=[trigger])
            return dict(runs=[run])

        with patch.dict(os.environ, MULTICA_TASK_ID="task"):
            with self.assertRaises(ValueError):
                gb.authorize(cfg, "commits", api)
            run["source"] = "webhook"
            gb.authorize(cfg, "commits", api)
            cfg["general_notify"] = True
            run.update(source="manual", id="manual-run")
            gb.authorize(cfg, "commits", api, allow_manual=True)
            with self.assertRaises(ValueError):
                gb.authorize(cfg, "commits", api)
            trigger["event_filters"] = []
            with self.assertRaises(ValueError):
                gb.authorize(cfg, "commits", api, allow_manual=True)


class Delivery(unittest.TestCase):
    def test_bootstrap_paginates_until_time_boundary_and_pins_tip(self):
        entries = [dict(sha=f"{i:040x}", commit=dict(message="change", committer={"date": NOW.isoformat()}))
                   for i in range(1, 103)]
        entries[-1]["commit"]["committer"]["date"] = (NOW - timedelta(days=2)).isoformat()
        calls = []

        def api(cfg, path):
            calls.append(path)
            return entries[:100] if len(calls) == 1 else entries[100:]

        window = delivery.commit_window(state(), None, NOW - timedelta(days=1), api)
        self.assertFalse(window["incomplete"])
        self.assertEqual(len(window["commits"]), 101)
        self.assertEqual(calls, ["commits?sha=dev&per_page=100",
                                 f"commits?sha={entries[0]['sha']}&per_page=100&page=2"])

    def test_bootstrap_remains_incomplete_at_bounded_page_limit(self):
        calls = []

        def api(cfg, path):
            start = len(calls) * 100 + 1
            calls.append(path)
            return [dict(sha=f"{i:040x}", commit=dict(message="change", committer={"date": NOW.isoformat()}))
                    for i in range(start, start + 100)]

        window = delivery.commit_window(state(), None, NOW - timedelta(days=1), api)
        self.assertTrue(window["incomplete"])
        self.assertEqual(len(window["commits"]), 300)
        self.assertEqual(len(calls), 3)

    def test_partial_window_only_reports_new_commits_and_retains_verified_cursor(self):
        cfg = state()
        data = dict(issues=[], agents=[], runtimes=[], control={}, rules={"autopilots": []})
        window = dict(tip=B, incomplete=True, external_candidates=[dict(sha=B, related=[]), dict(sha=A, related=[])])
        with tempfile.TemporaryDirectory() as folder, patch.object(gb, "snapshot", return_value=data), \
                patch.object(delivery, "changes", side_effect=lambda *a: copy.deepcopy(window)), \
                patch.object(gb, "authorize"):
            home = Path(folder)
            first = gb.run(home, cfg, None, "commits", NOW, record=True)
            self.assertEqual(first["changes"]["total"], 2)
            self.assertNotIn("commit_tip", followup.read_history(home, cfg))
            repeated = gb.run(home, cfg, None, "commits", NOW, record=True)
            self.assertEqual(repeated["changes"]["total"], 0)
            self.assertNotIn("event_key", repeated)
            self.assertEqual(followup.read_history(home, cfg)["commit_observed_shas"], [B, A])
            window.update(tip=C, external_candidates=[dict(sha=C, related=[]), dict(sha=B, related=[]), dict(sha=A, related=[])])
            changed = gb.run(home, cfg, None, "commits", NOW, record=True)
            self.assertEqual([c["sha"] for c in changed["changes"]["external_candidates"]], [C])
            window["incomplete"] = False
            completed = gb.run(home, cfg, None, "commits", NOW, record=True)
            self.assertNotIn("event_key", completed)
            history = followup.read_history(home, cfg)
            self.assertEqual(history["commit_tip"], C)
            self.assertEqual(history["commit_observed_shas"], [])

    def test_partial_window_seeds_deduplication_from_legacy_report(self):
        history = dict(recent_changes=dict(changes=[dict(sha=A, related=[])]), commit_tip=A)
        feed = dict(tip=C, incomplete=True, external_candidates=[dict(sha=C, related=[]), dict(sha=B, related=[])])
        # A prior partial report can contain commits newer than the verified cursor.
        history["recent_changes"]["changes"] = [dict(sha=B, related=[])]
        result = dict(summary=[])
        with patch.object(delivery, "changes", return_value=feed):
            gb.commit_section(state(), dict(issues=[]), result, history, NOW, 0)
        self.assertEqual([c["sha"] for c in result["changes"]["external_candidates"]], [C])
        self.assertEqual(history["commit_tip"], A)
        self.assertEqual(history["commit_observed_shas"], [C, B])

    def test_partial_window_failed_notification_and_manual_run_remain_retryable(self):
        cfg = dict(state(), general_notify=True)
        data = dict(issues=[], agents=[], runtimes=[], control={}, rules={"autopilots": []})
        window = dict(tip=B, incomplete=True, external_candidates=[dict(sha=B, related=[])])
        with tempfile.TemporaryDirectory() as folder, patch.object(gb, "snapshot", return_value=data), \
                patch.object(delivery, "changes", return_value=window), \
                patch.object(gb, "notify", return_value="failed") as notify:
            home = Path(folder)
            automatic = dict(source="webhook")
            gb.run(home, cfg, None, "commits", NOW, record=True, push=True, live_run=automatic)
            self.assertEqual(followup.read_history(home, cfg), {})
            notify.return_value = "sent"
            manual = gb.run(home, cfg, None, "commits", NOW, record=True, push=True,
                            live_run=dict(source="manual"))
            self.assertFalse(manual["recorded"])
            self.assertEqual(followup.read_history(home, cfg), {})
            retried = gb.run(home, cfg, None, "commits", NOW, record=True, push=True, live_run=automatic)
            self.assertEqual(retried["changes"]["total"], 1)
            self.assertTrue(retried["recorded"])
            self.assertEqual(followup.read_history(home, cfg)["commit_observed_shas"], [B])

    def test_ignore_known_commits_and_require_exact_references(self):
        row = issue(1, "mtw:need-human", status="in_progress",
                    metadata=dict(mtw_pr="11", mtw_merged="11:"+A))
        commits = [dict(sha=A, title="T-1"), dict(sha=B, title="T-10"), dict(sha=C, title="fix T-1")]
        result = delivery.correlate([row], dict(commits=commits, tip=C, incomplete=False), {})
        changes = result["external_candidates"]
        self.assertEqual(len(changes), 2)
        self.assertFalse(changes[0]["related"])
        self.assertIn("解阻", changes[1]["related"][0]["action"])

    def test_record_only_in_verified_automation_and_retain_previous_changes(self):
        cfg = state()
        data = dict(issues=[], agents=[], runtimes=[], control={}, rules={"autopilots":[]})
        window = dict(tip=C, incomplete=False, external_candidates=[dict(sha=C, related=[])])
        with tempfile.TemporaryDirectory() as folder, patch.object(gb, "snapshot", return_value=data), \
                patch.object(delivery, "changes", return_value=window) as read:
            home = Path(folder)
            gb.run(home, cfg, None, "commits", NOW)
            self.assertFalse((home / "general-history.json").exists())
            with patch.object(gb, "authorize", side_effect=ValueError), self.assertRaises(ValueError):
                gb.run(home, cfg, None, "commits", NOW, record=True)
            self.assertFalse((home / "general-history.json").exists())
            with patch.object(gb, "authorize"):
                gb.run(home, cfg, None, "commits", NOW, record=True)
            read.return_value = dict(tip=C, incomplete=False, external_candidates=[])
            result = gb.run(home, cfg, None, "commits", NOW)
            self.assertEqual(read.call_args.args[2], C)
            self.assertEqual(result["previous_changes"]["tip"], C)
            self.assertNotIn("event_key", result)
            read.return_value = dict(tip=B, incomplete=True, external_candidates=[])
            with patch.object(gb, "authorize"):
                gb.run(home, cfg, None, "commits", NOW, record=True)
            self.assertEqual(followup.read_history(home, cfg)["commit_tip"], C)

    def test_incomplete_history_is_explicit(self):
        def api(cfg, path):
            return [dict(sha=A, commit=dict(message="change", committer={"date":NOW.isoformat()}))]
        self.assertTrue(delivery.commit_window(state(), B, NOW, api)["incomplete"])
        self.assertFalse(delivery.commit_window(state(), A, NOW, api)["commits"])

    def test_deploy_workflow_does_not_establish_live_version_or_retest(self):
        row = issue(1, metadata=dict(mtw_pr="11", mtw_merged="11:"+A, other="secret"), updated_at=NOW.isoformat())
        env = {}

        def stage():
            return delivery.delivery([row], env, {"dev:deploy":{"status":"success"}}, lambda a,b: True,
                                     NOW, "dev")["issues"][0]["target"]
        self.assertEqual(stage(), "unknown")
        env["dev"] = dict(commit=B, retests={"T-1":dict(commit=A, result="pass")})
        self.assertEqual(stage(), "awaiting_retest")
        env["dev"]["retests"]["T-1"]["commit"] = B
        self.assertEqual(stage(), "retest_pass")
        env["dev"]["retests"]["T-1"]["result"] = "fail"
        self.assertEqual(stage(), "retest_fail")

    def test_expired_receipt_and_wrong_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = state()
            env = dict(dev={"commit":A, "observed_at":(NOW-timedelta(days=2)).isoformat()})
            (home / "general-receipts.json").write_text(json.dumps(dict(scope=gb.scope_digest(cfg), environments=env)))
            self.assertEqual(delivery.receipts(home, cfg, NOW), {})
            with self.assertRaises(ValueError):
                delivery.receipts(home, dict(cfg, branch="other"), NOW)

    def test_check_runs_match_pr_head(self):
        def api(cfg, path):
            if path.startswith("pulls"):
                return dict(number=11, state="open", merged=False, head=dict(sha=A),
                            base=dict(ref="dev", repo=dict(full_name="org/demo")))
            return dict(total_count=1, check_runs=[dict(head_sha=B, conclusion="success")])
        self.assertEqual(delivery.pr_status(state(), 11, api)["checks"], "unknown")

    def test_ancestry_returns_none_for_unfetched_commit_on_small_repo(self):
        import general_quality as gq
        from repo_fixture import clone_fixture
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            clone_fixture(repo)
            head = gb.subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            parent = gb.subprocess.check_output(["git", "rev-parse", "HEAD~1"], cwd=repo, text=True).strip()
            includes = gq.ancestry(repo)
            self.assertIs(includes(parent, head), True)
            self.assertIs(includes(head, parent), False)
            # Unfetched commit SHA must return None (unknown), never False.
            self.assertIsNone(includes("f" * 40, head))

    def test_general_notify_dpapi_failure_returns_failed_without_advancing_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = dict(state(), general_notify=True)
            (home / gb.GENERAL_FEISHU_CONFIG).write_text(json.dumps({
                "enabled": True,
                "mode": "app",
                "app": {
                    "app_id": "cli_test",
                    "app_secret": "dpapi:not-valid-base64!!!",
                    "chat_id": "oc_chat",
                    "receive_id_type": "chat_id",
                    "base_url": "https://open.feishu.cn",
                },
            }), encoding="utf-8")
            result = dict(mode="commits", event_key="ev-1", summary=["change"])
            status = gb.notify(home, cfg, result, lambda *a: None, NOW, live=dict(id="run-1", source="schedule"))
            self.assertEqual(status, "failed")

