import base64
import json
import unittest
from unittest.mock import patch
from datetime import timedelta

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
from test_native_dispatch import FakeIO, SHA_BASE, SHA_TIP, make_config, nd, scope_digest

import feature_catalog
import instructions
import qa_paths


def path(key="opening", requirements=None):
    return dict(id=key, profile="gameplay", requires=requirements or [], focus="开档", expected="开场完整")


def catalog(paths, version=1, fid="gameplay-dialogue"):
    cfg = make_config()
    cfg["repository"] = qa_paths.DOKI[0]
    cfg["native_scope"] = scope_digest(cfg)
    io = FakeIO(cfg)
    io.agents[0]["instructions"] += "\n" + qa_paths.PATH_MARKER + "\n" + qa_paths.DOKI_MARKER
    feature = dict(id=fid, name="对话", focus="整个旧路径", change="fix", commit=SHA_BASE)
    if paths is not None:
        feature["paths"] = paths
    index = dict(format=f"mtw-features-v{version}", scope=io.scope, repository=cfg["repository"],
                 branch="dev", head=SHA_BASE)

    def content(doc):
        return {"type": "file", "content": base64.b64encode(json.dumps(doc).encode()).decode()}

    if version == 1:
        index["categories"] = {"玩法": [feature]}
    else:
        index["parts"] = {"gameplay/part-dialogue": "玩法"}
        part = dict(format="mtw-features-part-v1", scope=io.scope, category="玩法", features=[feature])
        io.gh_responses["contents/.mtw/features/gameplay/part-dialogue.json"] = content(part)
    io.gh_responses["contents/.mtw/features/index.json"] = content(index)
    io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": SHA_TIP}}
    return io


def dispatch(io):
    return nd.NativeDispatcher(io.config, mode="qa", io=io).run()


def sessions(io):
    return [item for item in io.issues.values() if item["id"].startswith("issue-")]


class QAPathTests(unittest.TestCase):
    def test_interaction_consent_routes_only_the_gameplay_path_to_equipped_qa(self):
        import isolated_qa
        feature, key = isolated_qa.SCOPE["interaction-consent"]
        selected = path(key, ["story_zh"])
        self.assertEqual(qa_paths.isolated_case(feature, selected, ["story_zh"]), key)
        for other in (dict(selected, profile="guest"), dict(selected, id="another")):
            self.assertIsNone(qa_paths.isolated_case(feature, other, ["story_zh"]))
        self.assertIsNone(qa_paths.isolated_case(feature, selected, ["story_zh", "paid"]))
        self.assertEqual(len(isolated_qa.FIXED_CASES[key]), 5)
        for equipped in (False, True):
            io = catalog([selected], fid=feature)
            io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER + "\n" + qa_paths.FIXED_MARKER
            if equipped:
                io.agents[0]["instructions"] += "\n" + qa_paths.CONSENT_MARKER
            result = dispatch(io)
            self.assertEqual(result["dispatched"], int(equipped), result)
            if equipped:
                item, = sessions(io)
                self.assertEqual(json.loads(item["metadata"]["mtw_native_claim"])["isolated_case"], key)
            else:
                self.assertEqual(result["qa_gaps"][feature + "/" + key], ["isolated_qa:" + key])

    def test_doki_dsh_disabled_checks_still_run_and_remote_checks_are_gaps(self):
        fid = "dsh-advanced-mode-authoring"
        for version in (1, 2):
            checks = [path("session-read-coalescing"), path("session-skill-read-isolation"), path("disabled-api")]
            io = catalog(checks, version, fid)
            report = dispatch(io)
            issue, = sessions(io)
            self.assertEqual(qa_paths.read_marker(issue)["id"], "disabled-api")
            self.assertEqual(report["qa_gaps"], {
                fid + "/" + p["id"]: ["advanced_mode", "remote_read_cache"] for p in checks[:2]})
            self.assertFalse(report["blocked"])
            self.assertEqual(qa_paths.paths_for(dict(id=fid, paths=checks), False), checks)
            self.assertTrue(all(not p["requires"] for p in checks))

    def test_doki_environment_preserves_explicit_restrictions_and_splits_empty_state(self):
        source = dict(id="dsh-advanced-mode-authoring", paths=[
            dict(path("disabled-creator"), profile="creator", focus="用新账号直访 /create/dsh?embedded=assistant。",
                 expected="普通草稿空态可用。"),
            path("session-read-coalescing", ["ops_write"]),
            dict(path("future"), focus="在已启用高级模式的 QA 环境中测试。")])
        paths = qa_paths.paths_for(source, True)
        self.assertEqual({p["id"]: p["requires"] for p in paths}, {
            "disabled-entry": [], "disabled-creator": ["fresh_account"], "future": ["advanced_mode"],
            "session-read-coalescing": ["ops_write", "advanced_mode", "remote_read_cache"]})
        self.assertEqual(qa_paths.paths_for(dict(source, paths=paths), True), paths)
        self.assertNotIn("新账号", paths[1]["focus"])
        deck = dict(id="creator-deck-editor-draft-recovery", paths=[path("embedded-playtest"), path("mobile-playtest")])
        self.assertEqual([p["requires"] for p in qa_paths.paths_for(deck, True)], [["advanced_mode"], []])

    def test_legacy_guarded_paths_keep_independent_checks(self):
        for fid, focus, expected in [
            ("billing-membership-checkout-ledger", "1) /settings/billing；2) 结账", [[], ["paid"]]),
            ("rbac-permissions-admin", "1) 管理员；2) 普通玩家", [["admin"], []]),
            ("creator-model-routing-charge-tracking", "1) 报价；2) 禁用。 3) 清除阶段完成标记",
             [[], ["ops_write", "free_story"], ["ops_write"]]),
        ]:
            source = dict(id=fid, focus=focus)
            self.assertEqual([p["requires"] for p in qa_paths.paths_for(source, True)], expected)
            self.assertEqual(qa_paths.paths_for(source, False), [None])

    def test_old_qa_todo_does_not_alert_retry_or_use_a_worker(self):
        for pid, fid, missing in [
            ("session-read-coalescing", "dsh-advanced-mode-authoring", ["advanced_mode", "remote_read_cache"]),
            (None, "billing-membership-checkout-ledger", ["paid"]),
            (None, "guest-trial-save-transfer", ["login_flow"]),
        ]:
            io = catalog([path(pid)] if pid else None)
            dispatch(io)
            item, = sessions(io)
            item.update(status="todo", assignee_id=None)
            for key in ("description", "title"):
                item[key] = item[key].replace("gameplay-dialogue", fid)
            meta = item["metadata"]
            meta["mtw_qa_feature_id"] = fid
            meta["mtw_consumed"] = meta["mtw_ticket"]
            io.runs[item["id"]][0]["status"] = "completed"
            report = dispatch(io)
            self.assertEqual(report["qa_gaps"][fid + "/" + (pid or "legacy")], missing)
            self.assertFalse(report["blocked"])
            self.assertIsNone(item["assignee_id"])
            self.assertEqual(meta["mtw_ticket"], meta["mtw_consumed"])
            self.assertNotIn("mtw:need-human", nd.issue_labels(item))
            self.assertEqual(len(sessions(io)), 2)  # Another path still used the free worker.

    def test_existing_guard_wait_becomes_gap_without_exhaustion(self):
        io = catalog([path("embedded-playtest")])
        dispatch(io)
        item, = sessions(io)
        item["description"] = item["description"].replace("gameplay-dialogue", "creator-deck-editor-draft-recovery")
        meta = item["metadata"]
        meta["mtw_qa_feature_id"] = "creator-deck-editor-draft-recovery"
        ticket = meta["mtw_ticket"]
        meta["mtw_result"] = ticket + ":wait_fixture"
        meta["mtw_qa_retry"] = json.dumps(dict(ticket="prior", reason="wait_fixture", retry_at=1, count=1))
        meta["mtw_consumed"] = "prior"
        io.runs[item["id"]][0]["status"] = "completed"
        report = dispatch(io)
        self.assertEqual(meta["mtw_consumed"], ticket, report)
        self.assertNotIn("mtw_qa_retry", meta)
        self.assertNotIn("mtw:need-human", nd.issue_labels(item))
        self.assertIsNone(item["assignee_id"])
        self.assertEqual(item["status"], "todo")

    def test_session_title_starts_with_feature_and_preserves_path(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        self.assertEqual(issue["title"], "mtw:[explore] gameplay-dialogue / opening")
        self.assertEqual(nd.FEATURE_ID_RE.search(issue["title"])[1], "gameplay-dialogue")
        self.assertEqual(issue["metadata"]["mtw_qa_feature_id"], "gameplay-dialogue")
        self.assertEqual(issue["metadata"]["mtw_qa_path_id"], "opening")

    def test_tip_outage_defers_only_deployment_handoffs(self):
        for maintenance in ("", "handoff-only"):
            with self.subTest(maintenance=maintenance):
                io = catalog([path()])
                io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = maintenance
                for iid, result in (("a", "awaiting_deploy"), ("b", "done")):
                    ticket = f"100.{iid}.qa.agent-qa"
                    meta = dict(mtw_ticket=ticket, mtw_native_scope=io.scope, mtw_result=ticket + ":" + result,
                                mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-qa", role="qa",
                                                                 run_id=iid, state="assigned")))
                    if result == "awaiting_deploy":
                        meta["mtw_native_wait"] = "deploy"
                    io.add_issue(iid, status="in_progress", assignee="agent-qa",
                                 labels=("mtw:type:qa-session",), metadata=meta)
                    io.runs[iid].append(dict(id=iid, agent_id="agent-qa", status="completed"))
                with patch.object(io, "gh", side_effect=RuntimeError("offline")), patch.object(nd.time, "sleep"):
                    report = dispatch(io)
                self.assertIn(dict(id="a", reason="github_read_unavailable"), report["blocked"])
                waiting = io.issues["a"]["metadata"]
                self.assertNotIn("mtw_consumed", waiting)
                self.assertNotIn("mtw_native_deploy_wait", waiting)
                self.assertEqual(io.issues["b"]["status"], "done")
                self.assertEqual(report["dispatched"], 0)
                dispatch(io)
                self.assertEqual(waiting["mtw_consumed"], waiting["mtw_ticket"])
                self.assertEqual(json.loads(waiting["mtw_native_deploy_wait"])["count"], 1)

    def test_deployment_workflow_outage_preserves_wait_and_dispatches_other_todo(self):
        io = catalog([path()])
        waiting = io.add_issue("waiting", labels=("mtw:type:qa-session",),
                               metadata=dict(mtw_native_scope=io.scope, mtw_native_wait="deploy"))
        other = io.add_issue("other", labels=("mtw:type:qa-session",), metadata=dict(mtw_native_scope=io.scope))
        original = io.gh

        def offline(*args, **kwargs):
            if "actions/runs" in args[1]:
                raise RuntimeError("offline")
            return original(*args, **kwargs)

        with patch.object(io, "gh", side_effect=offline), patch.object(nd.time, "sleep"):
            report = dispatch(io)
        self.assertIn(dict(id="waiting", reason="github_read_unavailable"), report["blocked"])
        self.assertEqual(waiting["metadata"]["mtw_native_wait"], "deploy")
        self.assertIsNone(waiting["assignee_id"])
        self.assertEqual(other["assignee_id"], "agent-qa")

    def test_deploy_wait_is_scoped_to_target_and_current_wait(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        now = int(io.now().timestamp())
        meta.update(mtw_native_deploy_wait=json.dumps(dict(since=now-43000, count=1, run_id="old")),
                    mtw_native_wait="deploy", mtw_result=meta["mtw_ticket"] + ":awaiting_deploy")
        io.runs[issue["id"]][0]["status"] = "completed"
        dispatch(io)
        self.assertEqual(issue["status"], "todo")
        record = json.loads(meta["mtw_native_deploy_wait"])
        self.assertEqual((record["tip"], record["since"], record["count"]), (SHA_TIP, now, 1))
        self.assertEqual(nd.qa_deploy_record(meta, SHA_TIP, now+5, record["run_id"]), record)
        self.assertEqual(nd.qa_deploy_record(meta, SHA_TIP, now+5, "second")["count"], 2)
        io.gh_responses["actions/runs"] = {"workflow_runs": [dict(name="Deploy dev", status="in_progress")]}
        io.now_dt += timedelta(hours=2)
        io.gh_responses["git/ref/heads/dev"]["object"]["sha"] = SHA_BASE
        dispatch(io)
        current = json.loads(meta["mtw_native_deploy_wait"])
        self.assertEqual((current["tip"], current["since"], current["count"]), (SHA_BASE, now+7200, 0))
        self.assertNotIn("mtw:need-human", nd.issue_labels(issue))
        io.now_dt += timedelta(minutes=90)
        dispatch(io)
        self.assertIn("mtw:need-human", nd.issue_labels(issue))

    def test_only_current_preflight_can_end_active_wait(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        meta["mtw_native_deploy_wait"] = json.dumps(dict(tip=SHA_TIP, since=1, count=1))
        meta["mtw_native_preflight"] = json.dumps(dict(ticket="old", status="ok"))
        dispatch(io)
        self.assertIn("mtw_native_deploy_wait", meta)
        meta["mtw_native_preflight"] = json.dumps(dict(ticket=meta["mtw_ticket"], status="ok"))
        dispatch(io)
        self.assertNotIn("mtw_native_deploy_wait", meta)

    def test_same_build_wait_stays_bounded_and_keeps_gate_on_failure(self):
        for outcome in ("third_wait", "failure"):
            with self.subTest(outcome=outcome):
                io = catalog([path()])
                dispatch(io)
                issue, = sessions(io)
                meta = issue["metadata"]
                meta.update(mtw_native_wait="deploy", mtw_result=meta["mtw_ticket"] + ":awaiting_deploy")
                if outcome == "third_wait":
                    meta["mtw_native_deploy_wait"] = json.dumps(dict(
                        tip=SHA_TIP, since=int(io.now().timestamp())-60, count=2, run_id="another"))
                io.runs[issue["id"]][0]["status"] = "completed"
                dispatch(io)
                if outcome == "failure":
                    io.gh_responses["actions/runs"] = {"workflow_runs": [
                        dict(name="Deploy dev", status="completed", conclusion="failure")]}
                    dispatch(io)
                self.assertIn("mtw:need-human", nd.issue_labels(issue))
                self.assertEqual(meta["mtw_consumed"], meta["mtw_ticket"])
                self.assertEqual(meta["mtw_native_wait"], "deploy")

    def test_successful_deploy_rechecks_before_fresh_qa_and_drops_stale_timer(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        ticket = meta["mtw_ticket"]
        meta.update(mtw_native_wait="deploy", mtw_result=ticket + ":awaiting_deploy")
        io.runs[issue["id"]][0]["status"] = "completed"
        dispatch(io)
        io.gh_responses["actions/runs"] = {"workflow_runs": [
            dict(name="Deploy dev", status="completed", conclusion="success")]}
        dispatch(io)
        self.assertNotEqual(meta["mtw_ticket"], ticket)
        self.assertNotIn("mtw_native_wait", meta)
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
        for run in io.runs[issue["id"]]:
            run["status"] = "completed"
        dispatch(io)
        self.assertNotIn("mtw_native_deploy_wait", meta)
        self.assertIn("mtw:need-human", nd.issue_labels(issue))

    def test_catalog_rejects_malformed_paths(self):
        item = dict(id="test", name="test", focus="focus", change="change", commit=SHA_BASE)
        data = dict(format="mtw-features-v1", head=SHA_BASE, categories={"cat": [item]})
        for bad in ([], [path(), path()], [path("bad\nid")], [path(requirements=["arbitrary"])],
                    [path(requirements=["free_story"])], [path(requirements=["story_en", "story_zh"])],
                    [dict(path(), runner="testbot")], [dict(path(), focus="")]):
            item["paths"] = bad
            with self.assertRaises(ValueError):
                feature_catalog.validate_features(None, None, None, data)
        item["paths"] = [path()]
        self.assertEqual(feature_catalog.validate_features(None, None, None, data), (1, 1))

    def test_new_and_old_formats_and_mixed_nodes(self):
        for version in (1, 2):
            io = catalog([path(requirements=["story_en"]), path("restricted", ["ops_write"])], version)
            report = dispatch(io)
            self.assertEqual(len(sessions(io)), 1, report)
            issue = sessions(io)[0]
            self.assertEqual(qa_paths.read_marker(issue)["requires"], ["story_en"])
            self.assertNotIn("整个旧路径", issue["description"])
            self.assertIn("gameplay-dialogue/restricted", report["qa_gaps"])
            self.assertEqual(json.loads(issue["metadata"]["mtw_native_claim"])["qa_paths"], 1)
            dispatch(io)
            self.assertEqual(len(sessions(io)), 1)
        for paths in ([path()], None):
            io = catalog(paths)
            io.agents[0]["instructions"] = io.agents[0]["instructions"].split(qa_paths.PATH_MARKER)[0]
            dispatch(io)
            self.assertEqual(len(sessions(io)), int(paths is None))

    def test_paths_rotate_independently(self):
        io = catalog([path("en", ["story_en"]), path("zh", ["story_zh"])])
        dispatch(io)
        dispatch(io)
        self.assertEqual({qa_paths.read_marker(row)["id"] for row in sessions(io)}, {"zh", "en"})

    def _two_machine_retry(self, profile="creator", status="completed"):
        io = catalog([dict(path(), profile=profile)])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        meta["mtw_result"] = meta["mtw_submit_comment"] = meta["mtw_ticket"] + ":retry"
        meta["mtw_native_retries"] = "2"
        io.runs[issue["id"]][0].update(status=status, runtime_id="rt-1")
        io.runtimes.append(dict(io.runtimes[0], id="rt-2", daemon_id="daemon-2"))
        io.agents.append(dict(io.agents[0], id="spare", runtime_id="rt-2"))
        pool = io.config["pools"]["qa"]
        pool.insert(0, dict(pool[0], id="spare", runtime_id="rt-2"))
        return io, issue

    def test_account_retry_never_substitutes_current_machine_for_unknown_run_runtime(self):
        io, issue = self._two_machine_retry()
        io.runs[issue["id"]][0]["runtime_id"] = "retired-runtime"
        dispatch(io)
        self.assertNotIn("mtw_qa_resume", issue["metadata"])

    def test_missing_run_runtime_blocks_account_continuation_after_agent_migration(self):
        io, issue = self._two_machine_retry()
        run = io.runs[issue["id"]][0]
        del run["runtime_id"]
        for agents in (io.agents, io.config["pools"]["qa"]):
            next(a for a in agents if a["id"] == "agent-qa")["runtime_id"] = "rt-2"
        ticket = issue["metadata"]["mtw_ticket"]
        for _ in range(2):
            report = dispatch(io)
            self.assertIn(dict(id=issue["id"], reason="qa_resume_machine_unknown"), report["blocked"])
            self.assertNotIn("mtw_qa_resume", issue["metadata"])
            self.assertNotEqual(issue["metadata"].get("mtw_consumed"), ticket)
            self.assertEqual(len(io.runs[issue["id"]]), 1)
        run["runtime_id"] = "rt-1"
        dispatch(io)
        self.assertEqual(qa_paths.resume_record(issue)["daemon"], "daemon-1")

    def test_account_retry_waits_for_original_machine_then_issues_new_ticket(self):
        for profile in ("creator", "gameplay"):
            with self.subTest(profile=profile):
                io, issue = self._two_machine_retry(profile)
                meta = issue["metadata"]
                old = meta["mtw_ticket"]
                dispatch(io)
                self.assertEqual(issue["status"], "todo")
                self.assertEqual(meta["mtw_consumed"], old)
                self.assertEqual(meta["mtw_native_retries"], "0")
                self.assertNotIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])
                io.runtimes[0]["status"] = "offline"
                dispatch(io)
                self.assertIsNone(issue["assignee_id"])
                io.runtimes[0].update(status="online", daemon_id="replacement")
                dispatch(io)
                self.assertIsNone(issue["assignee_id"])
                io.runtimes[0]["daemon_id"] = "daemon-1"
                dispatch(io)
                self.assertEqual(issue["assignee_id"], "agent-qa")
                self.assertNotEqual(meta["mtw_ticket"], old)
                self.assertEqual(len(io.runs[issue["id"]]), 2)
                meta["mtw_result"] = meta["mtw_ticket"] + ":done"
                io.runs[issue["id"]][-1]["status"] = "completed"
                dispatch(io)
                self.assertNotIn("mtw_qa_resume", meta)

    def test_same_account_continuation_surfaces_original_progress_in_the_existing_context_read(self):
        from types import SimpleNamespace
        import worker_context
        io, issue = self._two_machine_retry()
        meta = issue["metadata"]
        old = meta["mtw_ticket"]
        meta["mtw_qa_retry_reason"] = old + ":service_timeout"
        dispatch(io)
        dispatch(io)
        issue["workspace_id"] = io.config["workspace"]
        args = SimpleNamespace(issue=issue["id"], project=issue["project_id"], workspace=issue["workspace_id"],
                               scope=io.scope, agent=issue["assignee_id"], role="qa")
        prior = io.runs[issue["id"]][0]["id"]
        rows = [dict(id="progress", source_task_id=prior, author_type="agent",
                     content="【QA 续测】已核实入口，等待读取\ntoken=secret")]
        rows += [dict(id=f"bot-{i}", content="更新", author_type="agent") for i in range(6)]
        reads = []
        def cli(*command):
            if command[:3] == ("issue", "comment", "list"):
                reads.append(command)
                return rows
            return io.cli(*command)
        result = worker_context.context(cli, args)
        self.assertEqual(len(reads), 1)
        self.assertEqual(result["retry_guidance"]["category"], "service_timeout")
        self.assertEqual(result["retry_guidance"]["prior_reports"], 1)
        self.assertTrue(result["retry_guidance"]["advisory_only"])
        self.assertEqual(len(result["threads"]), 4)
        self.assertTrue(result["threads"][0]["prior_run"])
        self.assertIn("已核实入口", result["threads"][0]["preview"])
        self.assertNotIn("secret", json.dumps(result))
        with patch.dict(meta, mtw_qa_retry_reason=old + ":run_secret_command"):
            clean = worker_context.context(cli, args)
            self.assertNotIn("run_secret_command", json.dumps(clean))
        stale = dict(json.loads(meta[qa_paths.RESUME_KEY]), run="wrong")
        with patch.dict(meta, {qa_paths.RESUME_KEY: json.dumps(stale)}):
            self.assertNotIn("retry_guidance", worker_context.context(cli, args))

    def test_failed_run_does_not_pin_an_account(self):
        io, issue = self._two_machine_retry(status="failed")
        issue["metadata"]["mtw_native_retries"] = "0"
        dispatch(io)
        self.assertIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])
        self.assertNotIn("mtw_qa_resume", issue["metadata"])
        dispatch(io)
        self.assertEqual(issue["assignee_id"], "spare")

    def test_account_resume_survives_busy_slot_and_rejects_wrong_origin(self):
        io, issue = self._two_machine_retry()
        meta = issue["metadata"]
        dispatch(io)
        original = meta["mtw_qa_resume"]
        dispatch(io)
        meta["mtw_result"] = meta["mtw_ticket"] + ":wait_account"
        io.runs[issue["id"]][-1].update(status="completed", runtime_id="rt-1")
        dispatch(io)
        self.assertEqual(meta["mtw_qa_resume"], original)
        io.now_dt += timedelta(minutes=6)
        for record in ("{", json.dumps(dict(json.loads(original), issue="another")),
                       json.dumps(dict(json.loads(original), run="missing"))):
            meta["mtw_qa_resume"] = record
            dispatch(io)
            self.assertIsNone(issue["assignee_id"])
        meta["mtw_qa_resume"] = original
        dispatch(io)
        self.assertEqual(issue["assignee_id"], "agent-qa")

    def test_account_retry_is_bounded_and_interrupted_handoff_is_idempotent(self):
        io, issue = self._two_machine_retry()
        meta = issue["metadata"]
        original_cli = io.cli

        def interrupt(*args, **kwargs):
            if args[:3] == ("issue", "metadata", "set") and "mtw_consumed" in args:
                raise RuntimeError("interrupted before consumption")
            return original_cli(*args, **kwargs)

        with patch.object(io, "cli", interrupt), self.assertRaisesRegex(RuntimeError, "interrupted"):
            dispatch(io)
        for n in range(1, qa_paths.RESUME_LIMIT + 1):
            if n > 1:
                dispatch(io)
                self.assertEqual(issue["assignee_id"], "agent-qa")
                meta["mtw_result"] = meta["mtw_ticket"] + ":retry"
                meta["mtw_qa_retry_reason"] = meta["mtw_ticket"] + ":save_read"
                io.runs[issue["id"]][-1].update(status="completed", runtime_id="rt-1")
            self.assertFalse(io.comments)
            dispatch(io)
            self.assertEqual(qa_paths.resume_record(issue)["count"], n)
        self.assertIn("mtw:need-human", nd.issue_labels(issue))
        comment, = io.comments[issue["id"]].values()
        for part in ("存档列表读取失败", "3 轮", "原节点", "有效列表或明确空态", "清空负责人", "最后移除"):
            self.assertIn(part, comment["content"])
        self.assertEqual(meta["mtw_consumed"], meta["mtw_ticket"])
        self.assertNotIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])

    def test_defer_then_reassign_without_replaying_ticket(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        old = meta["mtw_ticket"]
        meta["mtw_result"] = old + ":wait_fixture"
        io.runs[issue["id"]][0]["status"] = "completed"
        report = dispatch(io)
        self.assertEqual(issue["status"], "todo", report)
        self.assertIsNone(issue["assignee_id"])
        self.assertEqual(meta["mtw_consumed"], old)
        self.assertNotIn("mtw:need-human", nd.issue_labels(issue))
        self.assertEqual(dispatch(io)["qa_waits"]["wait_fixture"], [issue["id"]])
        self.assertEqual(len(sessions(io)), 1)
        self.assertEqual(meta["mtw_ticket"], old)
        io.now_dt += timedelta(minutes=31)
        dispatch(io)
        self.assertEqual(issue["assignee_id"], "agent-qa")
        self.assertNotEqual(meta["mtw_ticket"], old)
        self.assertEqual(len(sessions(io)), 1)

    def test_legacy_doki_bridge_requires_matching_steps(self):
        feature = dict(id="creator-model-routing-charge-tracking", focus="1) 报价；2) 禁用默认模型")
        self.assertEqual(qa_paths.paths_for(feature, False), [None])
        quote, disabled = qa_paths.paths_for(feature, True)
        self.assertEqual(quote["requires"], [])
        self.assertIn("ops_write", disabled["requires"])
        self.assertEqual(qa_paths.paths_for(dict(feature, focus="新的场景"), True), [None])

    def test_doki_dialogue_splits_legacy_and_combined_paths_without_granting_ops(self):
        combined = "触发流式台词重试，并在含多张 V3 遭遇提案卡的场景逐张选择验证。"
        feature = dict(id="v3-post-action-npc-reaction-english-opening",
                       focus=f"1) NPC；2) 草稿；3) {combined}；4) 英文")
        retry = dict(path("retry", ["story_zh"]), focus=combined)
        explicit = dict(feature, paths=[retry])
        for source in (feature, explicit):
            paths = qa_paths.paths_for(source, True)
            by_id = {p["id"]: p for p in paths}
            self.assertIn("speech_retry_wait", by_id["retry"]["focus"])
            self.assertIn("proposalToken", by_id["encounter"]["expected"])
            self.assertEqual(by_id["stream-fault"]["requires"], ["story_zh", "ops_write"])
            worker = dict(qa_paths=True, qa_capabilities=qa_paths.CAPABILITIES)
            self.assertEqual([p["id"] for p in paths if not qa_paths.supports(worker, p)], ["stream-fault"])
            self.assertEqual(qa_paths.paths_for(dict(source, paths=paths), True), paths)
        self.assertEqual(qa_paths.paths_for(explicit, False), [retry])
        self.assertEqual(qa_paths.paths_for(dict(explicit, id="other"), True), [retry])
        restricted = dict(explicit, paths=[dict(retry, requires=["story_zh", "ops_write"])])
        self.assertEqual(qa_paths.paths_for(restricted, True), restricted["paths"])

    def test_human_and_paused_work_do_not_spawn_duplicates(self):
        for held in ("human", "dependency"):
            io = catalog([path()])
            dispatch(io)
            item, = sessions(io)
            if held == "human":
                item["labels"].append({"name": "mtw:need-human"})
                item["assignee_id"] = "lead-1"
            else:
                item["blocked_count"] = 1
            before = item["metadata"]["mtw_ticket"]
            dispatch(io)
            self.assertEqual(len(sessions(io)), 1)
            self.assertEqual(item["metadata"]["mtw_ticket"], before)

    def test_old_human_result_stays_human_and_does_not_park(self):
        io = catalog(None)
        io.agents[0]["instructions"] = io.agents[0]["instructions"].split(qa_paths.PATH_MARKER)[0]
        dispatch(io)
        item, = sessions(io)
        meta = item["metadata"]
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
        io.runs[item["id"]][0]["status"] = "completed"
        dispatch(io)
        self.assertIn("mtw:need-human", nd.issue_labels(item))
        self.assertEqual(item["assignee_id"], io.config["tech_lead"])
        self.assertNotIn("mtw_qa_retry", meta)

    def test_malformed_retry_and_marker_cannot_be_dispatched(self):
        for change in ("wait", "path"):
            io = catalog([path()])
            dispatch(io)
            item, = sessions(io)
            item.update(status="todo", assignee_id=None)
            meta = item["metadata"]
            meta["mtw_consumed"] = meta["mtw_ticket"]
            io.runs[item["id"]][0]["status"] = "completed"
            if change == "wait":
                meta["mtw_qa_retry"] = '{"retry_at":0}'
            else:
                item["description"] = item["description"].replace("MTW_QA_PATH ", "MTW_QA_PATH bad")
            report = dispatch(io)
            self.assertIsNone(item["assignee_id"])
            self.assertTrue(any(row["reason"].startswith("invalid_qa_") for row in report["blocked"]))
            self.assertEqual(len(sessions(io)), 1)

    def test_backoff_bounded_and_idempotent(self):
        rec = qa_paths.retry_record(None, "wait_guard", "t", 1000)
        self.assertEqual(qa_paths.retry_record(rec, "wait_guard", "t", 2000), rec)
        for n in range(20):
            rec = qa_paths.retry_record(rec, "wait_guard", str(n), 2000)
        self.assertEqual(rec["retry_at"], 2000 + 86400)
        self.assertEqual(qa_paths.retry_record(rec, "wait_account", "other", 3000)["count"], 1)

    @with_handbook
    def test_policy_and_runtime_agree(self):
        worker = instructions.worker_template("multica-qabot-runner", "qa", doki=True)
        import dispatch_runtime
        self.assertEqual(set(dispatch_runtime._QA_ACTION_CODES), set(qa_paths.HUMAN_ACTIONS))
        self.assertIn("--qa-retry-reason", worker)
        for code in qa_paths.RETRY_ACTIONS:
            self.assertIn(code, worker)
        self.assertIn("受管运行包未同步", worker)
        self.assertIn("access 仅用于确实需要新增授权", worker)
        for prompt in ("请谁做什么", "完成标准", "如何恢复", "mtw_qa_action=TICKET:CODE", qa_paths.QA_RESUME):
            self.assertIn(prompt, worker)
        for result in qa_paths.WAIT_SECONDS:
            self.assertIn(result, worker)
        self.assertIn(qa_paths.PATH_MARKER, worker.splitlines())
        scan = instructions.template("multica-scanbot-catalog")
        self.assertIn(".mtw/qa/profiles.json", scan)
        self.assertNotIn("story_en", scan)
        login = instructions.doki_qa_instructions(dict(repository=qa_paths.DOKI[0], branch="dev"), ".", ".")
        self.assertIn("qa.story('zh')", login)
        self.assertIn(qa_paths.DOKI_MARKER, login.splitlines())

    def test_notification_uses_only_current_ticket_and_known_actions(self):
        def hint(raw):
            return qa_paths.human_hint({"mtw_qa_action": raw}, "current")
        self.assertIn("免费恢复原图", hint("current:art"))
        self.assertIn("不要更改共享配置", hint("current:model"))
        for raw in ("stale:art", "current:unknown", "current:art\nprivate", None):
            self.assertEqual(hint(raw), hint(None))

    def test_recover_only_after_release_and_label_removal(self):
        io = catalog([path()])
        dispatch(io)
        issue, = sessions(io)
        meta = issue["metadata"]
        ticket = meta["mtw_ticket"]
        meta.update(mtw_result=ticket + ":human", mtw_qa_action=ticket + ":billing")
        io.runs[issue["id"]][0]["status"] = "completed"
        from unittest.mock import Mock
        dispatcher = nd.NativeDispatcher(io.config, mode="qa", io=io)
        dispatcher._notify = Mock()
        dispatcher.run()
        call, = [c for c in dispatcher._notify.call_args_list if c.kwargs["event_type"] == "need_human"]
        self.assertIn("重复扣款", call.kwargs["action_hint"])
        self.assertEqual(call.kwargs["route"], "billing")
        self.assertIn(qa_paths.QA_RESUME, call.kwargs["details"])
        issue.update(status="todo", assignee_id=None)
        dispatch(io)
        self.assertEqual(ticket, meta["mtw_ticket"])
        issue["labels"] = [label for label in issue["labels"] if label["name"] != "mtw:need-human"]
        dispatch(io)
        self.assertNotEqual(ticket, meta["mtw_ticket"])
        self.assertEqual(issue["assignee_id"], "agent-qa")
        self.assertEqual(len(sessions(io)), 1)

    def test_doki_unconfirmed_checkpoint_and_rewind_paths_require_creator_or_paid(self):
        conflict = dict(
            id="chapter-confirm-room-conflict-i18n",
            profile="creator",
            requires=[],
            focus="进入待确认的章节检查点并验证冲突校验，另验证一个新剧本。",
            expected="422 文案在三语下正确且保留草稿。",
        )
        io = catalog([conflict], version=2, fid="creator-chapter-room-npc-placement")
        report = dispatch(io)
        self.assertEqual(sessions(io), [])
        self.assertEqual(
            report["qa_gaps"],
            {"creator-chapter-room-npc-placement/chapter-confirm-room-conflict-i18n": ["paid"]},
        )
        self.assertFalse(report["blocked"])
        self.assertEqual(
            qa_paths.paths_for(dict(id="creator-chapter-room-npc-placement", paths=[conflict]), False),
            [conflict],
        )

        tool_paths = [
            dict(
                id="tool-copy-checkpoint",
                profile="creator",
                requires=[],
                focus="在待确认的英文检查点核对工具文案，另用中文剧本对照。",
                expected="英文标点与中文文案无乱码。",
            ),
            dict(
                id="tool-copy-readonly",
                profile="creator",
                requires=[],
                focus="打开已完成且仅供查看的 V3 故事检查点。",
                expected="只读检查点展示完整。",
            ),
        ]
        io_copy = catalog(tool_paths, version=2, fid="creator-english-copy-punctuation-closure")
        report_copy = dispatch(io_copy)
        self.assertEqual(
            report_copy["qa_gaps"],
            {"creator-english-copy-punctuation-closure/tool-copy-checkpoint": ["paid"]},
        )
        issue, = sessions(io_copy)
        self.assertEqual(qa_paths.read_marker(issue)["id"], "tool-copy-readonly")
        self.assertEqual(qa_paths.read_marker(issue)["requires"], [])

        generic = dict(
            id="creator-checkpoint-generic",
            paths=[
                dict(id="single-pending", profile="creator", requires=[],
                     focus="打开待确认的章节检查点确认顺序。", expected="顺序正常"),
                dict(id="multi-story", profile="creator", requires=[],
                     focus="打开待确认的章节检查点，另用中文剧本核对文案。", expected="双语正常"),
                dict(id="rewind-text", profile="creator", requires=[],
                     focus="在章节页执行回退上一检查点操作。", expected="回退正常"),
                dict(id="rewind-api", profile="creator", requires=[],
                     focus="验证 generation-checkpoint/rewind 行为。", expected="回退正常"),
                dict(id="pending-and-rewind", profile="creator", requires=[],
                     focus="在待确认的章节检查点执行回退当前检查点。", expected="回退正常"),
            ],
        )
        derived = {p["id"]: p["requires"] for p in qa_paths.paths_for(generic, True)}
        self.assertEqual(derived, {
            "single-pending": ["free_story"],
            "multi-story": ["paid"],
            "rewind-text": ["paid"],
            "rewind-api": ["paid"],
            "pending-and-rewind": ["paid"],
        })
