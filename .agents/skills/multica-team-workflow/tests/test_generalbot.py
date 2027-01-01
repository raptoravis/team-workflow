from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generalbot as gb
import feishu_notify
from native_autopilots import rule_specs
from native_contract import control_description
from setup_workflow import scope_marker, WORKFLOW_VERSION


NOW = datetime(2026, 12, 21, 10, 10, tzinfo=gb.CST)  # Monday
YESTERDAY = "2026-12-19T16:00:00Z"


def issue(number, *labels, status="done", when=YESTERDAY, **kwargs):
    return dict(id=str(number), identifier=f"T-{number}", title="Private title", project_id="p", workspace_id="w",
                labels=[{"name": name} for name in labels], status=status, status_category=status,
                last_activity_at=when, created_at=when, **kwargs)


class GeneralbotTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(workflow_version=WORKFLOW_VERSION, project="p", workspace="w", repository="github.com/org/repo", branch="main", owner="me",
                          control_issue="control", dev=[], review=[], qa=[], verify=[], general_enabled=True,
                          agents=[dict(role=r + "bot", agent_id=r) for r in ("Dispatch", "Scan", "General")])
        self.data = dict(issues=[], runtimes=[dict(id="rt", status="online")], agents=[], rules=dict(autopilots=[]),
                         control=dict(id="control", project_id="p", metadata={"mtw_native_qa_health": '{"qa_gap_count":2}'},
                                      description=control_description(gb.scope_digest(self.state)), status="backlog"))
        for n in self.state["agents"]:
            aid = n["agent_id"]
            self.data["agents"].append(dict(id=aid, name=aid, runtime_id="rt", status="idle",
                                            instructions=scope_marker(self.state, aid, aid.lower())))
        for lane, spec in rule_specs(self.state).items():
            if lane == "test":
                continue
            self.state[spec["state_key"]] = lane
            self.data["rules"]["autopilots"].append(dict(
                id=lane, workspace_id="w", project_id="p", created_by_id="me", description=spec["prompt"],
                title=spec["title"], assignee_type="agent", execution_mode="run_only", created_by_type="member",
                assignee_id="General" if lane.startswith("general_") else "Scan" if lane == "scan" else "Dispatch",
                status="active", last_run_status="completed", last_run_at=NOW.isoformat()))

    def test_manual_completion_cannot_hide_overdue_or_failed_schedule(self):
        lane = "general_daily"
        rule = next(r for r in self.data["rules"]["autopilots"] if r["id"] == lane)
        rule["next_run_at"] = "2026-12-21T10:00:00+08:00"
        self.assertIn(rule["title"] + " 定时触发已逾期", gb.health(self.state, self.data, NOW)["faults"])
        spec = rule_specs(self.state)[lane]
        trigger = dict(id="tr", autopilot_id=lane, enabled=True, kind="schedule", timezone="Asia/Shanghai",
                       cron_expression=spec["cron"], next_run_at="2026-12-22T02:00:00Z")
        def api(*args):
            if args[1] == "get":
                return dict(autopilot=rule, triggers=[trigger])
            return dict(runs=[dict(source="manual", status="completed", autopilot_id=lane),
                              dict(source="schedule", status="failed", autopilot_id=lane, trigger_id="tr",
                                   triggered_at="2026-12-21T02:01:00Z")])
        def check():
            self.data["schedules"] = {lane: gb.scheduled_run(api, rule, spec)}
            return gb.health(self.state, self.data, NOW)
        self.assertEqual(check()["awaiting_schedule"], [rule["title"]])
        self.assertIsNone(check()["rules"][lane][2])
        trigger["last_fired_at"] = "2026-12-21T10:01:00+08:00"
        self.assertIn(rule["title"] + " 最近运行异常", check()["faults"])
        trigger["next_run_at"] = "2026-12-21T02:08:00Z"
        self.assertNotIn(rule["title"] + " 定时触发已逾期", check()["faults"])
        trigger["next_run_at"] = "2026-12-21T02:00:00Z"
        self.assertIn(rule["title"] + " 定时触发已逾期", check()["faults"])
        trigger["enabled"] = False
        self.assertIn(rule["title"] + " 无法核实定时触发时间", check()["faults"])
        rule["status"] = "paused"
        self.assertEqual(check()["faults"], [])

    def test_periods_delivery_and_qa_separation(self):
        self.assertEqual(gb.period("weekly", NOW)[0].date().isoformat(), "2026-12-14")
        self.assertEqual(gb.period("weekly", NOW)[1].date().isoformat(), "2026-12-21")
        rows = [issue(1, "mtw:type:bug", "mtw:source:testbot", metadata={"mtw_pr": "7", "mtw_merged": "7:"+"e"*40}),
                issue(2, "mtw:type:qa-session"), issue(3, "mtw:type:dispatch-control"),
                issue(4, "mtw:type:bug", when="2026-12-20T16:00:00Z"),
                issue(5, "mtw:type:qa-session"), issue(6, "mtw:need-human", status="closed", when="2026-12-10T00:00:00Z")]
        rows[1]["title"] = "mtw:[QA Session] 2026-12-20 profile-page"
        rows[4]["title"] = "mtw:[qa] account-page / settings"
        rows[0]["metadata"]["mtw_candidate"] = ":".join(["1.nonce.dev.agent", "a"*40, "b"*40, "-", "-", "c"*40])
        self.data["issues"] = rows
        result = gb.report(self.state, self.data, "daily", NOW)
        self.assertEqual(result["health"]["faults"], [])
        self.assertEqual(result["counts"]["新增业务单"], 1)
        self.assertEqual(result["counts"]["testbot"], 1)
        self.assertEqual(result["counts"]["候选提交"], 1)
        self.assertEqual(result["counts"]["有合并记录"], 1)
        self.assertEqual(result["counts"]["已完成QA会话"], 2)
        self.assertEqual(result["qa_features"], ["account-page", "profile-page"])
        self.assertEqual(result["matched"], 3)
        self.assertFalse(any(result["risks"].values()))
        self.assertNotIn("Private title", str(result["summary"]))
        self.assertEqual(gb.report(self.state, self.data, "overview", NOW, "T-1")["records"][0]["pr"], "7")

    def test_risks_runtime_and_paused_rule(self):
        self.data["issues"] = [issue(1, "mtw:need-human", status="in_review", due_date="2026-12-20",
                                     blocked_count=1, when="2026-12-19T02:10:00Z"),
                               issue(2, status="todo", due_date="2026-12-21", when=NOW.isoformat())]
        self.data["runtimes"][0]["status"] = "offline"
        rules = self.data["rules"]["autopilots"]
        rules[0].update(last_run_status="failed")
        rules[1].update(status="paused", last_run_status="failed")
        self.data["control"]["metadata"]["mtw_native_health"] = json.dumps(
            {"blocked": [{"id": "1", "reason": "missing_stage_input:private_details"}]})
        result = gb.report(self.state, self.data, "patrol", NOW)
        self.assertEqual(result["records"][0]["recent_block"]["code"], "missing_stage_input")
        self.assertNotIn("private_details", str(result))
        self.assertEqual(result["matched"], 1)
        self.assertTrue(all(ids == ["T-1"] for ids in result["risks"].values()))
        self.assertEqual(len(result["health"]["faults"]), 4)

    def test_scoped_pagination_rejects_drift_and_wrong_project(self):
        pages = [dict(issues=[issue(1)], has_more=True, offset=0, total=2),
                 dict(issues=[issue(2)], has_more=False, offset=1, total=2)]

        def read(*args):
            self.assertEqual(args[:4], ("issue", "list", "--project", "p"))
            return pages[int(args[-1])]

        self.assertEqual(len(gb.project_issues(self.state, read)), 2)
        pages[1]["issues"][0]["id"] = "1"
        with self.assertRaises(ValueError):
            gb.project_issues(self.state, read)
        pages[0]["issues"][0]["project_id"] = "other"
        with self.assertRaises(ValueError):
            gb.project_issues(self.state, read)

    def test_online_period_uses_status_history_not_last_activity_or_local_checkout(self):
        rows = [issue(1, "mtw:type:bug", metadata={"mtw_pr": "7", "mtw_merged": "7:"+"a"*40}),
                issue(2, "mtw:type:feature"), issue(3, "mtw:type:qa-session"),
                issue(4, when=NOW.isoformat()), issue(5, "mtw:type:dispatch-control"), issue(6)]
        rows[0]["title"] = "mtw:[bug] 修复场景遮挡"
        rows[0]["updated_at"] = rows[0]["last_activity_at"] = NOW.isoformat()
        rows[1]["created_at"] = "2026-12-18T09:00:00Z"
        rows[5]["title"] = "mtw:[bug] secret=private_value"
        project = dict(id="p", workspace_id="w", title="线上项目")
        events = {"1": [(YESTERDAY, "done"), ("2026-12-20T16:00:00Z", "in_review")],
                  "2": [("2026-12-18T11:00:00Z", "done")],
                  "6": [(YESTERDAY, "done"), ("2026-12-20T05:00:00Z", "in_progress")]}

        def api(*args):
            if args[:2] == ("issue", "list"):
                return dict(issues=rows, has_more=False, offset=0, total=len(rows))
            if args[:2] == ("project", "get"):
                return project
            if args[:2] == ("issue", "get"):
                return dict(self.data["control"], workspace_id="w", status="blocked")
            self.assertEqual(args[:2], ("issue", "timeline"))
            if events[args[2]] is None:
                raise RuntimeError("timeout")
            return [dict(action="status_changed", created_at=t, details={"to": s}) for t, s in events[args[2]]]

        result = gb.run(None, self.state, api, "daily", NOW)
        self.assertEqual(result["counts"], {"已完成业务单": 1, "新增业务单": 2, "新增QA会话": 1, "新增缺陷": 1})
        self.assertEqual([r["id"] for r in result["records"]], ["T-1", "T-6"])
        card = feishu_notify.build_card(event_type="general_daily", repository="other/repo", branch="main",
                                       reason="手动运行", mentions=[], unmapped_names=[], details=result["summary"])
        for text in ("线上项目", "修复场景遮挡", "PR #7", "处理中"):
            self.assertIn(text, str(card))
        for text in ("other/repo", "private_value", "Private title", "T-2", "T-4", "并发利用率"):
            self.assertNotIn(text, str(card))
        self.assertEqual(gb.run(None, self.state, api, "weekly", NOW)["counts"]["已完成业务单"], 2)
        events["1"] = None
        partial = gb.run(None, self.state, api, "daily", NOW)
        self.assertEqual(partial["unchecked"], ["T-1"])
        self.assertEqual(partial["counts"]["已完成业务单"], 0)
        project["id"] = "other"
        with self.assertRaises(ValueError):
            gb.run(None, self.state, api, "daily", NOW)

    def test_product_fallback_uses_committed_target_keywords_only(self):
        from setup_workflow import git, repository_id
        import general_project
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp).resolve()
            git(repo, "init", "--template=", "-b", "main")
            git(repo, "remote", "add", "origin", str(repo / "origin.git"))
            self.state.update(repo_dir=str(repo), repository=repository_id(repo))
            self.data["control"]["description"] = control_description(gb.scope_digest(self.state))
            self.data["control"]["metadata"]["mtw_native_scope"] = gb.scope_digest(self.state)
            doc = repo / ".mtw/report.json"
            doc.parent.mkdir()

            def publish(data):
                doc.write_text(json.dumps(data), encoding="utf8")
                git(repo, "add", ".mtw/report.json")
                git(repo, "-c", "user.name=Fixture", "-c", "user.email=test@localhost", "commit", "-m", "report")
                git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

            def api(*args):
                if args[:2] == ("project", "get"):
                    return dict(id="p", workspace_id="w", title="仓储")
                if args[:2] == ("issue", "get"):
                    return dict(self.data["control"], workspace_id="w", status="blocked")
                return [dict(action="status_changed", created_at=YESTERDAY, details={"to": "done"})]

            row = issue(1, "mtw:type:feature")
            row["title"] = "mtw:[feature] 剧本清单 Stock 同步"
            start = datetime.fromisoformat(YESTERDAY)

            def report():
                return general_project.project_report(
                    self.state, api, [row], start, NOW, "weekly", NOW, None, 0, 10)

            publish(dict(format="mtw-report-v1", domains=[
                dict(label="库存", keywords=["stock"]), dict(label="字面量", keywords=[".*"])]))
            doc.write_text("invalid local override")
            self.assertEqual(report()["card"]["product"], ["本期完成的改动涉及库存。"])
            publish(dict(format="mtw-report-v1", domains=[dict(label="<at id=all>", keywords=["stock"])]))
            fallback = report()
            self.assertEqual(fallback["counts"]["已完成业务单"], 1)
            self.assertNotIn("创作和发布", str(fallback["card"]["product"]))
            self.assertNotIn("id=all", str(fallback))
            self.assertIn("本次未使用关键词分类", str(fallback["card"]["metrics"]))

    def test_summary_preserves_editorial_precedence_and_neutral_default(self):
        from general_project import product_summary, report_domains
        rows = [dict(id="T-1", title="创作和试玩")]
        self.assertNotIn("创作和发布", str(product_summary(rows, [], [])))
        rules = report_domains(dict(format="mtw-report-v1", domains=[dict(label="产品", keywords=["创作"])]))
        note = dict(topic="编辑", text="可以在预览时保存修改。", sources=["T-1"])
        self.assertEqual(product_summary(rows, [note], [], domains=rules), ["**编辑**　可以在预览时保存修改。"])
        for label in ("@all", "**注入**", "A\nB", "https://example.org"):
            with self.assertRaises(ValueError):
                report_domains(dict(format="mtw-report-v1", domains=[dict(label=label, keywords=["x"])]))

    def test_product_summary_and_collapsed_sections(self):
        from general_project import product_summary
        rows = [dict(id="T-1", title="手机地图遮挡"), dict(id="T-2", title="电脑角色遮挡")]
        topic = dict(topic="试玩", text="手机上看地图、电脑上找角色时，菜单不再挡住画面。", sources=["T-1", "T-2"])
        lines = product_summary(rows, [dict(topic, sources=["T-3"]), topic, topic], [])
        self.assertEqual(lines, ["**试玩**　" + topic["text"]])
        for text in ("T-1 已经完成修复", "已上线所有手机用户", "https://invalid.example", "<at id=all>"):
            self.assertNotIn(text, str(product_summary(rows, [dict(topic, text=text)], [])))
        self.assertNotIn("试玩", str(product_summary([], [topic], [])))
        details = dict(heading="示例项目", product=lines, metrics=["完成 2 项"],
                       sections=[dict(title="缺陷 · 完成 2", items=["T-1", "T-2"])])
        for mode in ("daily", "weekly"):
            card = feishu_notify.build_card(event_type="general_" + mode, repository="unused", branch="main",
                                           reason="项目汇总", mentions=[], unmapped_names=[], details=details)
            visible = [r for r in card["elements"] if r["tag"] != "collapsible_panel"]
            self.assertIn(topic["text"], str(visible))
            self.assertNotIn("T-1", str(visible))
            panel, = [r for r in card["elements"] if r["tag"] == "collapsible_panel"]
            self.assertFalse(panel["expanded"])
            self.assertIn("缺陷", panel["header"]["title"]["content"])
            self.assertIn("T-2", str(panel["elements"]))

    def test_live_short_commit_must_resolve_uniquely_in_project(self):
        info = dict(branch="dev", commit="a"*12, available=True)
        state = dict(repo_dir="repo")
        full = "a"*40
        with patch.object(gb.delivery, "local_tip"), patch.object(gb.delivery, "git") as git:
            git.side_effect = [full, "commit", full+"\n"+full, full, "blob"]
            self.assertEqual(gb.delivery.live_commit(state, "dev", info), full)
            self.assertIsNone(gb.delivery.live_commit(state, "dev", info))
            self.assertIsNone(gb.delivery.live_commit(state, "dev", info))
            self.assertIsNone(gb.delivery.live_commit(state, "test", info))
            self.assertIsNone(gb.delivery.live_commit(state, "dev", dict(info, available=False)))

    def test_record_permissions_are_limited_to_isolated_history(self):
        import provision
        with tempfile.TemporaryDirectory() as tmp, patch.object(provision, "platform", "win32"):
            home = Path(tmp).resolve()
            node = dict(role="Generalbot", engine="codex", instructions=str(home/"skills/general/SKILL.md"))
            expected = provision.ISSUEBOT_WINDOWS_ARGS + [
                "-c", "sandbox_workspace_write.writable_roots=" + json.dumps([(home/"general-records").as_posix()])]
            old = provision.ISSUEBOT_WINDOWS_ARGS + ["--add-dir", str(home/"general-records")]
            self.assertEqual(provision.runtime_arguments(node, dict(custom_args=old, runtime_id="rt"), "rt"), expected)
            self.assertEqual(provision.runtime_arguments(node, None, "rt"), expected)
            self.assertEqual(provision.runtime_arguments(node, dict(custom_args=expected, runtime_id="rt"), "rt"), expected)
            self.assertFalse((home/"general-records").exists())
            legacy = dict(scope=gb.scope_digest(self.state), control=self.state["control_issue"], count=1)
            (home/"general-history.json").write_text(json.dumps(legacy))
            self.assertEqual(gb.followup.read_history(home, self.state)["count"], 1)
            gb.followup.store_history(home, self.state, dict(count=2))
            self.assertEqual(gb.followup.read_history(home, self.state)["count"], 2)
            self.assertEqual(json.loads((home/"general-history.json").read_text())["count"], 1)

    def test_missing_task_id_requires_matching_daemon_and_live_task(self):
        lane = "general_patrol"
        rule = next(r for r in self.data["rules"]["autopilots"] if r["id"] == lane)
        node = next(n for n in self.state["agents"] if n["role"] == "Generalbot")
        node["agent_name"] = "general"
        self.state["bindings"] = {"general": "rt"}
        run = dict(id="run", status="running", source="schedule", task_id="task", autopilot_id=lane)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            directory = Path(tmp).resolve()
            os.environ["MULTICA_TASK_WORK_DIR"] = str(directory)
            task = dict(id="task", status="running", workspace_id="w", agent_id="General", kind="autopilot",
                        runtime_id="rt", work_dir=str(directory), autopilot_run_id="run")
            tasks = [task]
            def api(*args):
                return {("autopilot", "get"): dict(autopilot=rule), ("autopilot", "runs"): dict(runs=[run]),
                        ("agent", "tasks"): tasks}[args[:2]]
            def reject():
                with self.assertRaises(ValueError):
                    gb.authorize(self.state, "patrol", api)
            reject()
            marker = directory / ".multica" / "daemon_task_context.json"
            marker.parent.mkdir()
            marker.write_text(json.dumps(dict(managed_by="multica-daemon-task", agent_id="General")))
            gb.authorize(self.state, "patrol", api)
            for field in task:
                with patch.dict(task, {field: "wrong"}):
                    reject()
            with patch.dict(os.environ, MULTICA_TASK_ID="wrong"):
                reject()
            with patch.dict(run, source="manual"):
                reject()
            tasks.append(dict(task))
            reject()

    def configure_general_sender(self, home):
        node = next(n for n in self.state["agents"] if n["role"] == "Generalbot")
        node["agent_name"] = "mtw:General-example"
        config = dict(enabled=True, mode="app", default_mentions=["all"], fallback_mention_all=True,
                      app=dict(app_id="general", app_secret="fake", chat_id="oc_group"))
        (home / gb.GENERAL_FEISHU_CONFIG).write_text(json.dumps(config))
        self.enterContext(patch.object(feishu_notify.FeishuNotifier, "_get_tenant_access_token", return_value="token"))
        return self.enterContext(patch.object(feishu_notify, "_default_http_get", return_value=(
            200, {"code": 0, "bot": {"app_name": node["agent_name"]}})))

    def test_no_fallback_to_issue_sender(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MTW_FEISHU_APP_ID="issue",
                                                             MTW_FEISHU_APP_SECRET="other", MTW_FEISHU_CHAT_ID="oc_other"):
            home = Path(tmp)
            config = dict(enabled=True, mode="app", app=dict(app_id="issue", app_secret="other", chat_id="oc_other"))
            (home / feishu_notify.FEISHU_CONFIG_FILENAME).write_text(json.dumps(config))
            self.assertIsNone(gb.general_feishu_config(home))
            (home / gb.GENERAL_FEISHU_CONFIG).write_text(json.dumps(dict(config, app={})))
            self.assertIsNone(gb.general_feishu_config(home))
            identity = self.configure_general_sender(home)
            sender = feishu_notify.FeishuNotifier(gb.general_feishu_config(home))
            self.assertEqual(sender.config["app"]["app_id"], "general")
            for wrong in ("mtw:Issue-example", "mtw:Generalbot-example", "mtw:General-example -", "mtw:General-example-2"):
                identity.return_value = (200, {"code": 0, "bot": {"app_name": wrong}})
                with self.assertRaisesRegex(ValueError, "身份不符"):
                    gb.verify_general_sender(sender, self.state)

            node = next(n for n in self.state["agents"] if n["role"] == "Generalbot")
            # Feishu truncates "<agent_name> - Multica" to 32 chars, which may cut inside " - ".
            for agent_name, valid_names, invalid_names in (
                ("mtw:General-raptoravis-pc-wk", ("mtw:General-raptoravis-pc-wk", "mtw:General-raptoravis-pc-wk - M"), ("mtw:General-raptoravis-pc-wk -", "mtw:General-raptoravis-pc-wk-2")),
                ("mtw:General-raptoravis-pc-wrk", ("mtw:General-raptoravis-pc-wrk", "mtw:General-raptoravis-pc-wrk - ", "mtw:General-raptoravis-pc-wrk -"), ("mtw:General-raptoravis-pc-wrk-2", "mtw:General-raptoravis-pc-wrk2")),
                ("mtw:General-raptoravis-pc-work", ("mtw:General-raptoravis-pc-work", "mtw:General-raptoravis-pc-work -", "mtw:General-raptoravis-pc-work - Multica"), ("mtw:General-raptoravis-pc-work-2", "mtw:General-raptoravis-pc-work -x", "mtw:Issue-raptoravis-pc-work - M")),
                ("mtw:General-raptoravis-pc-work1", ("mtw:General-raptoravis-pc-work1", "mtw:General-raptoravis-pc-work1 "), ("mtw:General-raptoravis-pc-work12", "mtw:General-raptoravis-pc-work1-")),
                ("mtw:General-raptoravis-pc-work-long", ("mtw:General-raptoravis-pc-work-l",), ("mtw:General-raptoravis-pc-work -",)),
            ):
                node["agent_name"] = agent_name
                for ok_name in valid_names:
                    identity.return_value = (200, {"code": 0, "bot": {"app_name": ok_name}})
                    gb.verify_general_sender(sender, self.state)
                for bad_name in invalid_names:
                    identity.return_value = (200, {"code": 0, "bot": {"app_name": bad_name}})
                    with self.assertRaisesRegex(ValueError, "身份不符"):
                        gb.verify_general_sender(sender, self.state)

    def test_manual_patrol_is_silent_and_preserves_history(self):
        lane = "general_patrol"
        rule = next(r for r in self.data["rules"]["autopilots"] if r["id"] == lane)
        live = dict(id="first", source="manual", status="running", task_id="job", autopilot_id=lane)

        def api(*args):
            return {("autopilot", "get"): dict(autopilot=rule),
                    ("autopilot", "runs"): dict(runs=[live]), ("workspace", "member"): []}[args[:2]]

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MULTICA_TASK_ID="job"), \
                patch.object(feishu_notify, "_default_http_post", return_value=(200, {"code": 0})) as send, \
                patch.object(gb, "snapshot", return_value=self.data), \
                patch.object(gb.followup, "collect_runs", return_value=({}, 0)), \
                patch.object(gb.followup, "diagnose", return_value=dict(interventions={}, alerts=[], transitions=[], unchecked=0)):
            home = Path(tmp)
            self.configure_general_sender(home)
            with self.assertRaises(ValueError):
                gb.authorize(self.state, "patrol", api, allow_manual=True)
            self.state["general_notify"] = True
            for change in (dict(id=""), dict(source="api"), dict(status="completed"), dict(task_id="other")):
                with patch.dict(live, change), self.assertRaises(ValueError):
                    gb.authorize(self.state, "patrol", api, allow_manual=True)
            with self.assertRaises(ValueError):
                gb.authorize(self.state, "patrol", api)
            for rid in ("first", "second"):
                live["id"] = rid
                result = gb.run(home, self.state, api, "patrol", NOW, record=True, push=True)
                self.assertEqual(result["notification"], "quiet")
                self.assertFalse(result["recorded"])
            self.assertFalse(gb.followup.history_file(home).exists())
            self.assertFalse((home / "general-records/general-notify-state.json").exists())
            send.assert_not_called()

    def test_patrol_records_risks_and_transitions_without_sending_anything(self):
        self.state["general_notify"] = True
        self.data["issues"] = [issue(1, "mtw:need-human", status="todo")]
        diag = dict(interventions={"i1": dict(id="P-1", stage="waiting_human")},
                    alerts=[dict(target="P-1", action="check", code="stalled")],
                    transitions=[dict(id="P-2", stage="closed")], unchecked=0)
        with (tempfile.TemporaryDirectory() as tmp, patch.object(gb, "snapshot", return_value=self.data),
              patch.object(gb.followup, "collect_runs", return_value=({}, 0)),
              patch.object(gb.followup, "diagnose", return_value=diag),
              patch.object(gb, "general_feishu_config") as load_sender):
            home = Path(tmp)
            result = gb.run(home, self.state, None, "patrol", NOW, record=True, push=True,
                            live_run=dict(id="run", source="schedule"))
            self.assertEqual(result["notification"], "quiet")
            self.assertTrue(result["recorded"])
            self.assertEqual(gb.followup.read_history(home, self.state)["interventions"], diag["interventions"])
            load_sender.assert_not_called()

    def test_only_quality_daily_and_weekly_push_and_deduplicate(self):
        self.state["general_notify"] = True
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(feishu_notify, "_default_http_post", return_value=(200, {"code": 0})) as send):
            home = Path(tmp)
            self.configure_general_sender(home)
            for mode in ("daily", "weekly", "quality"):
                report = dict(mode=mode, summary=["report"], event_key="change")
                live = dict(id=mode, source="schedule")
                for expected in ("sent", "skipped_dedupe"):
                    self.assertEqual(gb.notify(home, self.state, report, None, NOW, live=live), expected)
            self.assertEqual(send.call_count, 3)
            self.assertNotIn("<at ", str(send.call_args_list))

    def test_commit_and_release_notifications_are_always_quiet(self):
        self.state["general_notify"] = True
        with tempfile.TemporaryDirectory() as tmp, patch.object(gb, "general_feishu_config") as load_sender:
            home = Path(tmp)
            for mode in ("commits", "release"):
                for source in ("webhook", "schedule", "manual"):
                    with self.subTest(mode=mode, source=source):
                        report = dict(mode=mode, summary=["report"], event_key="change")
                        live = dict(id=mode, source=source)
                        self.assertEqual(gb.notify(home, self.state, report, None, NOW, live=live), "quiet")
            load_sender.assert_not_called()
            self.assertFalse((home / "general-records/general-notify-state.json").exists())

    def test_silent_commit_and_release_runs_still_save_tracking_history(self):
        self.state["general_notify"] = True
        for mode, section, key, value in (
            ("commits", "commit_section", "commit_tip", "a" * 40),
            ("release", "delivery_section", "release", {"dev": "b" * 40}),
        ):
            def track(*args):
                args[3 if mode == "commits" else 4][key] = value

            with (self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp,
                  patch.object(gb, "snapshot", return_value=self.data),
                  patch.object(gb, section, side_effect=track),
                  patch.object(gb, "general_feishu_config") as load_sender):
                home = Path(tmp)
                result = gb.run(home, self.state, None, mode, NOW, record=True, push=True,
                                live_run=dict(id="run", source="webhook"))
                self.assertEqual(result["notification"], "quiet")
                self.assertTrue(result["recorded"])
                self.assertEqual(gb.followup.read_history(home, self.state)[key], value)
                load_sender.assert_not_called()

    def test_no_push_without_live_schedule_and_deduplicate(self):
        def api(*args):
            if args[:2] == ("autopilot", "get"):
                return dict(autopilot=next(r for r in self.data["rules"]["autopilots"] if r["id"] == args[2]))
            if args[:2] == ("autopilot", "runs"):
                return dict(runs=[dict(source="schedule", task_id="job", status="running", autopilot_id=args[2])])
            if args == ("workspace", "member", "list"):
                return []
            raise AssertionError(args)

        result = gb.report(self.state, self.data, "daily", NOW)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MULTICA_TASK_ID="chat"):
            home = Path(tmp)
            with self.assertRaises(ValueError):
                gb.notify(home, self.state, result, api, NOW)
            self.state["general_notify"] = True
            with self.assertRaises(ValueError):
                gb.notify(home, self.state, result, api, NOW)
            os.environ["MULTICA_TASK_ID"] = "job"
            self.assertEqual(gb.notify(home, self.state, gb.report(self.state, self.data, "patrol", NOW), api, NOW), "quiet")
            self.configure_general_sender(home)
            with patch.object(feishu_notify, "_default_http_post", return_value=(200, {"code": 0})) as send:
                self.assertEqual(gb.notify(home, self.state, result, api, NOW), "sent")
                self.assertEqual(gb.notify(home, self.state, result, api, NOW), "skipped_dedupe")
                send.assert_called_once()
                self.assertNotIn("<at ", str(send.call_args))
                self.assertFalse((home / feishu_notify.FEISHU_STATE_FILENAME).exists())

    def test_project_issues_omits_description_and_quality_hydrates_done_qa_sessions_only(self):
        self.assertNotIn("description", gb.FIELDS.split(","))
        scope = gb.scope_digest(self.state)
        qa_done = issue(
            10,
            "mtw:type:qa-session",
            status="done",
            metadata={"mtw_native_scope": scope, "mtw_ticket": "t1", "mtw_result": "t1:done"},
        )
        qa_done.pop("description", None)
        bug = issue(11, "mtw:type:bug", status="in_progress")
        bug.pop("description", None)
        get_calls = []

        def api(*args):
            if args[:2] == ("issue", "get"):
                get_calls.append(args[2])
                return dict(
                    id=args[2],
                    description=f"MTW_QA_SESSION {scope} nonce\n- 功能 ID：`feat-a`\n- 派单时 HEAD：`{'a' * 40}`\n",
                )
            raise AssertionError(args)

        data = dict(issues=[qa_done, bug])
        result = dict(summary=[])
        source = dict(
            tip="a" * 40,
            baseline="a" * 40,
            groups={"core": [{"id": "feat-a", "name": "Feat A", "commit": "a" * 40}]},
            manifest=None,
            includes=lambda a, b: True,
            catalog_behind=False,
            catalog_delta="current",
        )
        with patch.object(gb.quality, "read_quality", return_value=source):
            gb.quality_section(self.state, data, result, NOW, 0, api=api)
        self.assertEqual(get_calls, ["10"])
        self.assertEqual(result["quality"]["totals"]["covered_paths"], 1)

    def test_explorebot_rule_carrier_exclusion_testcase_catalog_titles_and_retired_followup(self):
        # 1) Unified installation with Explorebot & Featurebot: qa rule expects Explorebot (no false alert!)
        unified_state = dict(
            self.state,
            agents=[
                dict(role="Dispatchbot", agent_id="Dispatch"),
                dict(role="Featurebot", agent_id="Scan"),
                dict(role="Explorebot", agent_id="Explore"),
                dict(role="Generalbot", agent_id="General"),
            ],
            retired_scan_autopilot_id="ret-scan",
            retired_qa_handoff_autopilot_id="ret-qah",
        )
        unified_data = json.loads(json.dumps(self.data))
        unified_data["agents"].append(dict(
            id="Explore", name="Explore", runtime_id="rt", status="idle",
            instructions=scope_marker(unified_state, "Explore", "explore"),
        ))
        qa_rule = next(r for r in unified_data["rules"]["autopilots"] if r["id"] == "qa")
        qa_rule["assignee_id"] = "Explore"
        self.assertEqual(gb.health(unified_state, unified_data, NOW)["faults"], [])

        # If qa rule drifts back to Dispatch while Explorebot is installed, health flags it
        qa_rule["assignee_id"] = "Dispatch"
        self.assertTrue(any("Explorebot" in f for f in gb.health(unified_state, unified_data, NOW)["faults"]))
        qa_rule["assignee_id"] = "Explore"

        # 2) Explorebot unified intake carrier is excluded from QA sessions, business counts, quality hydration, and project reports
        scope = gb.scope_digest(unified_state)
        carrier = issue(
            20, "mtw:type:explore", status="done",
            metadata={"mtw_native_scope": scope, "mtw_intake_origin": "explorebot", "mtw_ticket": "t-c", "mtw_result": "t-c:done"},
        )
        carrier["title"] = "mtw:[explore] intake:catalog,explore:aaaaaaaa"
        carrier["description"] = f"MTW_QA_SESSION {scope} c1\n- 探索模式：`qa_mode=unified_intake`\n- 功能 ID：`feat-a`\n- 派单时 HEAD：`{'a'*40}`\n"
        real_qa = issue(
            21, "mtw:type:explore", status="done",
            metadata={"mtw_native_scope": scope, "mtw_ticket": "t-q", "mtw_result": "t-q:done"},
        )
        real_qa["title"] = "mtw:[explore] auth-login"
        real_qa["description"] = f"MTW_QA_SESSION {scope} q1\n- 功能 ID：`feat-a`\n- 派单时 HEAD：`{'a'*40}`\n"
        tc_done = issue(22, "mtw:type:testcase", "mtw:source:issuebot", status="done")
        tc_done["title"] = "mtw:[testcase] 登录回归测试套件"
        cat_done = issue(23, "mtw:type:catalog", "mtw:source:issuebot", status="done")
        cat_done["title"] = "mtw:[catalog] 更新功能清单"

        unified_data["issues"] = [carrier, real_qa, tc_done, cat_done]
        rep = gb.report(unified_state, unified_data, "daily", NOW)
        self.assertEqual(rep["counts"]["新增QA会话"], 1)
        self.assertEqual(rep["counts"]["已完成QA会话"], 1)
        self.assertEqual(rep["qa_features"], ["auth-login"])
        self.assertEqual(rep["counts"]["新增业务单"], 2)
        self.assertEqual(rep["counts"]["已完成业务单"], 2)
        self.assertEqual(gb.quality.sessions(unified_state, [carrier]), {})

        # quality_section does NOT hydrate Explorebot carrier descriptions
        carrier_no_desc = dict(carrier)
        carrier_no_desc.pop("description", None)
        hydrated_ids = []
        source = dict(
            tip="a" * 40, baseline="a" * 40,
            groups={"core": [{"id": "feat-a", "name": "Feat A", "commit": "a" * 40}]},
            manifest=None, includes=lambda a, b: True, catalog_behind=False, catalog_delta="current",
        )
        with patch.object(gb.quality, "read_quality", return_value=source):
            gb.quality_section(
                unified_state, {"issues": [carrier_no_desc]}, {"summary": []}, NOW, 0,
                api=lambda *a: hydrated_ids.append(a[2]) or {"id": a[2], "description": ""},
            )
        self.assertEqual(hydrated_ids, [])

        # 3) general_project.py excludes carriers from sessions and renders testcase & catalog titles/sections
        project = dict(id="p", workspace_id="w", title="线上项目")
        def proj_api(*args):
            if args[:2] == ("issue", "list"):
                return dict(issues=[carrier, real_qa, tc_done, cat_done], has_more=False, offset=0, total=4)
            if args[:2] == ("project", "get"):
                return project
            if args[:2] == ("issue", "get"):
                return dict(unified_data["control"], workspace_id="w", status="cancelled")
            if args[:2] == ("issue", "timeline"):
                return [dict(action="status_changed", created_at=YESTERDAY, details={"to": "done"})]
            raise AssertionError(args)

        daily = gb.run(None, unified_state, proj_api, "daily", NOW)
        self.assertEqual(daily["counts"]["新增QA会话"], 1)
        self.assertEqual(daily["counts"]["已完成业务单"], 2)
        summary_str = "\n".join(daily["summary"])
        self.assertIn("测试 · 完成 1", summary_str)
        self.assertIn("登录回归测试套件", summary_str)
        self.assertIn("清单 · 完成 1", summary_str)
        self.assertIn("更新功能清单", summary_str)

        # 4) general_followup.collect_runs skips retired_*_autopilot_id rules
        unified_data["rules"]["autopilots"].append(
            dict(id="ret-scan", project_id="p", last_run_status="failed", status="paused")
        )
        queried_rules = []
        def followup_api(*args):
            if args[:2] == ("autopilot", "runs"):
                queried_rules.append(args[2])
                return {"runs": []}
            return []
        gb.followup.collect_runs(unified_state, {"issues": [], "rules": unified_data["rules"]}, {}, followup_api, NOW)
        self.assertNotIn("ret-scan", queried_rules)

    def test_patrol_card_sections_bold_headings_and_indentation(self):
        # Watchdog-delegated patrol with risks, workflow alerts, and handoff transitions
        delegated_result = dict(
            mode="patrol",
            health=dict(
                nodes={f"n{i}": ["idle", "online"] for i in range(11)},
                rules={},
                faults=[],
                awaiting_schedule=[],
                rules_delegated_to="watchdog",
            ),
            risks={
                "人工介入": ["DOKI-52", "DOKI-31"],
                "阻塞": [],
                "已过截止日": [],
                "48小时无进展": [],
            },
            diagnostics=dict(
                alerts=[dict(target="dev", code="no_dispatch", action="核对标签、来源、前置依赖与节点授权")],
                unchecked=0,
                interventions={
                    "i1": dict(id="DOKI-31", stage="waiting_human", since=NOW.isoformat()),
                    "i2": dict(id="DOKI-52", stage="waiting_human", since=NOW.isoformat()),
                },
                transitions=[
                    dict(id="DOKI-31", stage="waiting_human", since=NOW.isoformat()),
                    dict(id="DOKI-52", stage="waiting_human", since=NOW.isoformat()),
                ],
            ),
        )
        card_data = gb.patrol_card(delegated_result)
        self.assertEqual([s["title"] for s in card_data["sections"]], ["节点巡检", "工单风险", "流程异常线索", "人工交接"])
        card = feishu_notify.build_card(
            event_type="general_patrol",
            repository="github.com/raptoravis/dokiworlds",
            branch="dev",
            reason="项目汇总",
            mentions=[],
            unmapped_names=[],
            agent_name="Generalbot",
            action_hint="请在 Multica 核对原单和运行记录",
            details=card_data,
            now_utc=NOW,
        )
        self.assertEqual(card["header"]["template"], "orange")
        self.assertEqual(card["header"]["title"]["content"], "mtw:General项目巡检")
        self.assertEqual(card["elements"][1], {"tag": "hr"})
        header_md = card["elements"][0]["content"]
        self.assertIn("**仓库 / 分支**：github.com/raptoravis/dokiworlds（dev）", header_md)
        self.assertIn("**关联节点**：Generalbot", header_md)
        self.assertNotIn("`", header_md)

        section_mds = [e["content"] for e in card["elements"][2:-1]]
        self.assertEqual(len(section_mds), 4)
        self.assertEqual(
            section_mds[0],
            "**节点巡检**\n- 当前巡检 11 个节点（规则与心跳由 Watchdog 巡检），节点异常 0 项",
        )
        self.assertEqual(
            section_mds[1],
            "**工单风险**\n"
            "- 人工介入：2 项（DOKI-31、DOKI-52）\n"
            "    - 请先核对原单交接记录与最近 Run，确认缺口后由负责人处理\n"
            "- 阻塞：0 项 ｜ 已过截止日：0 项 ｜ 48小时无进展：0 项",
        )
        self.assertEqual(
            section_mds[2],
            "**流程异常线索**\n"
            "- 异常线索 1 项，未核查运行记录 0 项\n"
            "    - dev · 核对标签、来源、前置依赖与节点授权",
        )
        self.assertEqual(
            section_mds[3],
            "**人工交接**\n"
            "- 当前跟踪：待人工 2\n"
            "- 本轮变化（2 项）\n"
            "    - DOKI-31 · 待人工\n"
            "    - DOKI-52 · 待人工",
        )
        self.assertTrue(card["elements"][-1]["content"].startswith("_触发时间："))

        # Full (non-delegated) patrol with overflow faults, awaiting schedules, ongoing without transitions, and >4 alerts
        full_result = dict(
            mode="patrol",
            health=dict(
                nodes={"n1": ["idle", "online"]},
                rules={"dev": ["active", "failed", None]},
                faults=[f"fault-{i}" for i in range(10)],
                awaiting_schedule=["mtw:General项目日报"],
            ),
            risks={
                "人工介入": [f"DOKI-{i}" for i in range(1, 10)],
                "阻塞": ["DOKI-10"],
                "已过截止日": ["DOKI-11"],
                "48小时无进展": ["DOKI-12"],
            },
            diagnostics=dict(
                alerts=[dict(target=f"t{i}", code="rework", action=f"act-{i}") for i in range(6)],
                unchecked=2,
                interventions={"i1": dict(id="DOKI-1", stage="waiting_human", since=NOW.isoformat())},
                transitions=[],
            ),
        )
        full_card = feishu_notify.build_card(
            event_type="general_patrol",
            repository="github.com/org/repo",
            branch="main",
            reason="手动运行",
            mentions=[],
            unmapped_names=[],
            agent_name="Generalbot",
            details=gb.patrol_card(full_result),
            now_utc=NOW,
        )
        full_mds = [e["content"] for e in full_card["elements"][2:-1]]
        self.assertTrue(full_mds[0].startswith("**节点与规则巡检**\n- 当前巡检 1 个节点、1 条规则，异常 10 项\n    - fault-0"))
        self.assertIn("    - 另有 2 项异常，请查看完整巡检输出", full_mds[0])
        self.assertIn("\n- 已排期，尚无定时执行记录：mtw:General项目日报", full_mds[0])
        self.assertIn("- 人工介入：9 项（DOKI-1、DOKI-2、DOKI-3、DOKI-4、DOKI-5、DOKI-6、DOKI-7、DOKI-8 等）", full_mds[1])
        self.assertNotIn("0 项", full_mds[1])
        self.assertIn("    - 另有 2 项线索，请查看完整巡检输出", full_mds[2])
        self.assertEqual(full_mds[3], "**人工交接**\n- 当前跟踪：待人工 1（本轮无新变化）")

        # Transitions-only handoff (e.g. last tracked ticket just closed) omits ongoing line and still renders transitions
        closed_only = gb.patrol_card(dict(
            mode="patrol",
            health=dict(nodes={}, rules={}, faults=[], awaiting_schedule=[]),
            risks={"人工介入": [], "阻塞": [], "已过截止日": [], "48小时无进展": []},
            diagnostics=dict(
                alerts=[], unchecked=0, interventions={},
                transitions=[dict(id="DOKI-31", stage="done", since=NOW.isoformat())],
            ),
        ))
        handoff_sec = next(s for s in closed_only["sections"] if s["title"] == "人工交接")
        self.assertEqual(handoff_sec["items"], [dict(text="本轮变化（1 项）", children=["DOKI-31 · 已完成"])])

        # gb.run(..., mode="patrol") attaches structured card automatically
        def patrol_api(*args):
            if args[:2] == ("issue", "list"):
                return dict(issues=[issue(1, "mtw:need-human", status="in_review")], has_more=False, offset=0, total=1)
            if args[:2] == ("issue", "get"):
                return dict(self.data["control"], status="blocked")
            if args[:2] == ("agent", "list"):
                return self.data["agents"]
            if args[:2] == ("runtime", "list"):
                return self.data["runtimes"]
            if args[:2] == ("autopilot", "list"):
                return self.data["rules"]
            if args[:2] == ("autopilot", "get"):
                rule = next(r for r in self.data["rules"]["autopilots"] if r["id"] == args[2])
                return dict(autopilot=rule, triggers=[])
            if args[:2] == ("issue", "runs"):
                return []
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            patrol_res = gb.run(tmp_path, self.state, patrol_api, "patrol", NOW)
            (tmp_path / "native.json").write_text(json.dumps(self.state), encoding="utf-8")
            stdout_buf = io.StringIO()
            with (
                patch.object(gb, "cli", side_effect=patrol_api),
                patch.object(gb, "check_scope"),
                patch.object(sys, "argv", ["generalbot.py", "--mode", "patrol", "--state-dir", str(tmp_path)]),
                redirect_stdout(stdout_buf),
            ):
                gb.main()
        self.assertIn("card", patrol_res)
        self.assertEqual(
            [s["title"] for s in patrol_res["card"]["sections"]],
            ["节点与规则巡检", "工单风险", "流程异常线索", "人工交接"],
        )
        cli_out = json.loads(stdout_buf.getvalue())
        self.assertNotIn("card", cli_out)
        self.assertEqual(cli_out["mode"], "patrol")
