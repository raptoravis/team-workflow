import json
import io
from contextlib import redirect_stdout
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import force_reconcile as fr
import issue_views
import native_autopilots as na
import provision
from native_contract import INTERNAL_ISSUE_LABELS, scope_digest
from resources import save


class ForceReconcileTests(unittest.TestCase):
    def test_creator_evidence_overrides_cached_ownership(self):
        from resources import admin_owned, check_trigger_owners
        for row in (dict(owner_id="me", creator_id="teammate"),
                    dict(owner_id="me", created_by_id="teammate"),
                    dict(owner_id=None), dict(created_by_type="agent", created_by_id="me"),
                    dict(owner_id="me", workspace_id="foreign")):
            self.assertFalse(admin_owned(row, "me", workspace="ws", recorded=True))
        self.assertFalse(admin_owned({}, "me"))
        for extra in (dict(id="extra"), dict(id="extra", created_by_id="other"),
                      dict(id="extra", created_by_id="me", autopilot_id="elsewhere")):
            with self.assertRaises(ValueError):
                check_trigger_owners([dict(id="ours"), extra], "me", "rule", pinned="ours")

    def test_no_deletion_after_automation_ownership_changes(self):
        from unittest.mock import Mock
        row = dict(id="old", title="mtw:旧规则", project_id="p", workspace_id="w",
                   created_by_type="member", created_by_id="admin")
        cfg = dict(project="p", workspace="w", owner="admin")
        for change in (dict(created_by_id="other"), dict(project_id="other"), dict(owner_id="other"),
                       dict(subscribers=["other"])):
            api = Mock(return_value=dict(autopilot=dict(row, **change), triggers=[]))
            with self.assertRaises(ValueError):
                na._delete_extra_autopilot(row, cfg, api)
            api.assert_called_once_with("autopilot", "get", "old")

    def test_archive_checks_creator_again_and_keeps_retirement_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(owner="admin", workspace="ws", project="proj", repository="r", branch="dev")
            save(home / "native.json", dict(cfg, retired_agents=[dict(agent_id="old")]))
            agent = dict(id="old", name="mtw:Old", owner_id="admin", workspace_id="ws",
                         instructions="Project `proj`")
            def api(*args):
                self.assertEqual(args, ("agent", "get", "old"))
                return dict(agent, owner_id="someone-else")
            with self.assertRaises(ValueError):
                fr.prune_extra_agents(home, cfg, set(), api, apply=True, agents=[agent])
            self.assertEqual(json.loads((home / "native.json").read_text())["retired_agents"], [dict(agent_id="old")])

    def test_active_or_foreign_labels_are_never_removable(self):
        entry = dict(id="old", name="mtw:旧标签")
        label = dict(entry, usage_count=0)
        self.assertTrue(provision._unused_managed_label(label, entry, "admin", "ws"))
        for change in (dict(usage_count=1), dict(usage_count=None), dict(name="renamed"),
                       dict(creator_id="other"), dict(workspace_id="elsewhere")):
            self.assertFalse(provision._unused_managed_label(dict(label, **change), entry, "admin", "ws"))

    def test_projectless_account_check_requires_pinned_agent_and_live_manual_history(self):
        cfg = dict(workspace="ws", project="p", owner="admin", agents=[dict(agent_id="general", engine="codex")])
        rule = dict(id="check", title="Codex account verification 2026-12-19", project_id=None,
                    workspace_id="ws", created_by_type="member", created_by_id="admin",
                    assignee_type="agent", assignee_id="general", status="paused", execution_mode="run_only",
                    description="账户连通性测试，要求只需文本回答，不要使用任何工具。",
                    updated_at="2026-12-19T01:00:00Z", last_run_at="2026-12-19T00:59:00Z", subscribers=[])
        agent = dict(id="general", owner_id="admin", workspace_id="ws")
        live = dict(rule)
        detail = dict(autopilot=live, triggers=[], collaborators=[])
        run = dict(id="r", autopilot_id="check", source="manual", status="completed")
        runs = [run]
        deleted = []

        def api(*args, json_output=True):
            if args == ("agent", "get", "general"):
                return agent
            if args == ("autopilot", "get", "check"):
                return detail
            if args[:3] == ("autopilot", "runs", "check"):
                return dict(total=len(runs), runs=runs)
            if args[:2] == ("autopilot", "delete"):
                deleted.append(args[2])
                return
            raise AssertionError(args)

        self.assertTrue(na._finished_account_check(rule, cfg, cfg, api))
        for change in (dict(project_id="other"), dict(status="active"), dict(assignee_id="other"),
                       dict(created_by_id="other"), dict(workspace_id="other"), dict(execution_mode="create_issue"),
                       dict(title="Codex account verification ongoing"), dict(description="custom")):
            with self.subTest(change=change), patch.dict(live, change):
                self.assertFalse(na._finished_account_check(dict(rule, **change), cfg, cfg, api))
        for target, change in ((agent, dict(owner_id="other")), (agent, dict(archived_at="yesterday")),
                               (live, dict(updated_at="changed")), (live, dict(subscribers=["subscriber"])),
                               (detail, dict(collaborators=["other"])), (detail, dict(triggers=[dict(enabled=False)])),
                               (run, dict(source="schedule")), (run, dict(status="running"))):
            with self.subTest(change=change), patch.dict(target, change), self.assertRaises(ValueError):
                na._delete_extra_autopilot(rule, cfg, api)
        runs.clear()
        self.assertFalse(na._finished_account_check(rule, cfg, cfg, api))
        self.assertFalse(deleted)

    def test_force_preserves_only_the_bound_rsi_promotion_rule_even_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(workspace="ws", project="p", owner="admin", set_id="s", branch="rsi",
                       repository="github.com/raptoravis/team-workflow", control_issue="ctrl")
            binding = dict(cfg, scope=scope_digest(cfg), autopilot="bound")
            rows = [dict(id=aid, project_id="p", workspace_id="ws", created_by_type="member",
                         created_by_id="admin", title="mtw:RSI 自动晋升") for aid in ("bound", "stale")]
            def api(*args):
                self.assertEqual(args, ("autopilot", "list"))
                return dict(autopilots=rows)

            path = home / "rsi-promote-binding.json"
            for row in (binding, dict(binding, signature="signed")):
                save(path, row)
                # An unregistered lookalike is not proof of an MTW creation.
                self.assertEqual(na.extra_autopilots(home, cfg, cfg, {}, api), [])
            save(path, dict(binding, project="other"))
            with self.assertRaises(ValueError):
                na.extra_autopilots(home, cfg, cfg, {}, api)

    def test_force_workflow_repairs_drifted_steps_and_deletes_extra_managed_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            save(home / "resources.json", dict(
                owner="me", workspace="ws", project="proj", repository="r", repo_dir="repo",
                created=[
                    dict(kind="workflow", id="wf-main", name="mtw:QA-Dev-Verify proj", details={"restore": "default"}),
                    dict(kind="workflow", id="wf-extra", name="mtw:Old proj", details={"restore": "default"}),
                ],
            ))
            workflows = {
                "wf-main": dict(id="wf-main", name="mtw:QA-Dev-Verify proj", owner_id="me", description="drifted",
                                project_ids=["proj"], steps=[{"status_key": "todo", "handler": {"type": "none"}}]),
                "wf-extra": dict(id="wf-extra", name="mtw:Old proj", owner_id="me", description="",
                                 project_ids=[], steps=[]),
                "wf-other": dict(id="wf-other", name="Custom User Workflow", owner_id="me", description="",
                                 project_ids=[], steps=[]),
            }
            binding = {"uses_default": False, "workflow": workflows["wf-main"]}

            def api(*args):
                if args == ("user", "profile", "get"):
                    return {"id": "me"}
                if args == ("workspace", "member", "list"):
                    return [{"user_id": "me", "role": "admin"}]
                if args[:3] == ("project", "workflow", "get"):
                    return binding
                if args == ("workflow", "list"):
                    return list(workflows.values())
                if args[:2] == ("workflow", "get"):
                    return workflows[args[2]]
                if args[:2] == ("workflow", "update"):
                    wf = workflows[args[2]]
                    wf["name"] = args[args.index("--name") + 1]
                    wf["description"] = args[args.index("--description") + 1]
                    wf["steps"] = [dict(s, handler={"type": "none"}, instructions="")
                                   for s in json.loads(Path(args[args.index("--steps-file") + 1]).read_text())]
                    return wf
                if args[:2] == ("workflow", "delete"):
                    workflows.pop(args[2])
                    return {}
                raise AssertionError(args)

            with patch.object(provision, "cli", side_effect=api), \
                    patch("workflow_admin.require_operator"):
                provision.workflow("proj", True, caller="me", force=True, home=home)
            self.assertEqual([s["status_key"] for s in workflows["wf-main"]["steps"]], list(provision.WORKFLOW_STATUS_KEYS))
            self.assertEqual(workflows["wf-main"]["description"], "")
            self.assertNotIn("wf-extra", workflows)
            self.assertIn("wf-other", workflows)
            saved = json.loads((home / "resources.json").read_text())["created"]
            self.assertEqual([e["id"] for e in saved], ["wf-main"])

    def test_force_views_repair_drifted_query_and_prune_extra_mtw_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(owner="me", workspace="ws", project="proj", repository="r", repo_dir="repo")
            lbls = [{"id": f"l-{i}", "name": n, "resource_type": "issue"}
                    for i, n in enumerate(INTERNAL_ISSUE_LABELS)]
            expected_ids = [f"l-{i}" for i in range(len(INTERNAL_ISSUE_LABELS))]
            views = {
                "v-biz": dict(id="v-biz", name="mtw:业务看板", workspace_id="ws", owner_id="me",
                              scope_type="project", scope_id="proj", visibility="private",
                              query={"labelFilters": ["wrong"]}, display={"viewMode": "list"}),
                "v-int": dict(id="v-int", name="mtw:内部调度记录", workspace_id="ws", owner_id="me",
                              scope_type="project", scope_id="proj", visibility="workspace",
                              query={"labelFilters": expected_ids}, display={"viewMode": "board"}),
                "v-all": dict(id="v-all", name="mtw:全部", workspace_id="ws", owner_id="me",
                              scope_type="project", scope_id="proj", visibility="workspace",
                              query={"labelFilters": ["wrong"]}, display={"viewMode": "board"}),
                "v-extra": dict(id="v-extra", name="mtw:旧视图", workspace_id="ws", owner_id="me",
                                scope_type="project", scope_id="proj", visibility="workspace", query={}),
                "v-user": dict(id="v-user", name="My Personal View", workspace_id="ws", owner_id="me",
                               scope_type="project", scope_id="proj", visibility="private", query={}),
            }
            save(home / "resources.json", dict(cfg, created=[
                dict(kind="issue_view", id="v-biz", name="mtw:业务看板",
                     details={"query": {"labelFilters": expected_ids, "negatedFilters": ["label"]}}),
                dict(kind="issue_view", id="v-int", name="mtw:内部调度记录",
                     details={"query": {"labelFilters": expected_ids}}),
                dict(kind="issue_view", id="v-all", name="mtw:全部", details={"query": {}}),
                dict(kind="issue_view", id="v-extra", name="mtw:旧视图", details={"query": {}}),
            ]))

            def api(*args):
                if args == ("view", "list"):
                    return list(views.values())
                if args == ("label", "list"):
                    return lbls
                if args[:2] == ("view", "get"):
                    return views[args[2]]
                if args[:2] == ("view", "update"):
                    v = views[args[2]]
                    v["name"] = args[args.index("--name") + 1]
                    v["visibility"] = args[args.index("--visibility") + 1]
                    v["display"] = {"viewMode": args[args.index("--view-mode") + 1]}
                    ls = [args[i + 1] for i, tok in enumerate(args) if tok == "--label"]
                    self.assertIn("--clear-filters", args)
                    q = {"labelFilters": ls} if ls else {}
                    if "--negate" in args:
                        q["negatedFilters"] = [args[args.index("--negate") + 1]]
                    v["query"] = q
                    return v
                if args[:2] == ("view", "delete"):
                    views.pop(args[2])
                    return {}
                raise AssertionError(args)

            with patch.object(issue_views, "cli", side_effect=api):
                issue_views.ensure_issue_views(home, cfg, True, force=True)
            self.assertEqual(views["v-biz"]["visibility"], "workspace")
            self.assertEqual(views["v-biz"]["query"], {"labelFilters": expected_ids, "negatedFilters": ["label"]})
            self.assertEqual(views["v-all"]["query"], {})
            self.assertNotIn("v-extra", views)
            self.assertIn("v-user", views)
            saved_ids = [e["id"] for e in json.loads((home / "resources.json").read_text())["created"]]
            self.assertEqual(saved_ids, ["v-biz", "v-int", "v-all"])

    def test_force_trigger_reconcile_and_extra_autopilot_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(owner="me", workspace="ws", project="proj", repository="github.com/org/demo", branch="dev")
            triggers = [
                dict(id="t1", kind="schedule", cron_expression="*/99 * * * *", timezone="UTC", enabled=False),
                dict(id="t2", kind="schedule", cron_expression="*/5 * * * *", timezone="Asia/Shanghai", enabled=True),
            ]
            deleted_triggers = []

            def api(*args):
                if args[:2] == ("autopilot", "trigger-delete"):
                    deleted_triggers.append(args[3])
                    triggers[:] = [t for t in triggers if t["id"] != args[3]]
                    return {}
                if args[:2] == ("autopilot", "trigger-update"):
                    for t in triggers:
                        if t["id"] == args[3]:
                            t["cron_expression"] = args[args.index("--cron") + 1]
                            t["timezone"] = args[args.index("--timezone") + 1]
                            t["enabled"] = True
                    return {}
                if args[:2] == ("autopilot", "get"):
                    return {"triggers": list(triggers)}
                if args[:2] == ("autopilot", "runs"):
                    return dict(runs=[], total=0)
                if args == ("autopilot", "list"):
                    return {"autopilots": [
                        dict(id="ap-keep", project_id="proj", workspace_id="ws", created_by_type="member",
                             created_by_id="me", title="mtw:Dispatchbot派发Dev处理工单", description="MTW_NATIVE_DISPATCH x"),
                        dict(id="ap-wd", project_id="proj", workspace_id="ws", created_by_type="member",
                             created_by_id="me", title="mtw:Watchdog 健康巡检", description="MTW_WATCHDOG x"),
                        dict(id="ap-extra", project_id="proj", workspace_id="ws", created_by_type="member",
                             created_by_id="me", title="mtw:旧规则", description="old"),
                        dict(id="ap-user", project_id="proj", workspace_id="ws", created_by_type="member",
                             created_by_id="me", title="User Custom Rule", description="custom"),
                    ]}
                raise AssertionError(args)

            spec = dict(title="mtw:Dispatchbot派发Dev处理工单", cron="*/5 * * * *")
            reconciled = na.reconcile_triggers(api, "ap-keep", spec, list(triggers), force=True)
            self.assertEqual(deleted_triggers, ["t2"])
            self.assertEqual(len(reconciled), 1)
            self.assertEqual(reconciled[0]["cron_expression"], "*/5 * * * *")
            self.assertEqual(reconciled[0]["timezone"], "Asia/Shanghai")
            self.assertTrue(reconciled[0]["enabled"])

            self.assertEqual(na.extra_autopilots(home, cfg, {}, {"dev": {"id": "ap-keep"}}, api, watchdog_id="ap-wd"), [])
            save(home / "resources.json", dict(cfg, created=[dict(kind="autopilot", id="ap-extra", name="mtw:旧规则")]))
            extras = na.extra_autopilots(home, cfg, {}, {"dev": {"id": "ap-keep"}}, api, watchdog_id="ap-wd")
            self.assertEqual([e["id"] for e in extras], ["ap-extra"])

    def test_sync_watchdog_updates_release_profile_agent_and_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            state = dict(
                workspace="ws", project="proj", owner="me", control_issue="ctrl",
                tech_lead="me", repository="github.com/org/demo", branch="dev",
                member="alice", machine="pc", postfix="-{machine}",
                autopilot_id="ap-dev", qa_autopilot_id="ap-qa",
            )
            scope = scope_digest(state)
            binding = dict(
                workspace="ws", project="proj", owner="me", control_issue="ctrl", tech_lead="me",
                repository="github.com/org/demo", branch="dev", scope=scope,
                agent="ag-wd", runtime="rt-wd", runtime_profile="rp-wd", daemon="d-1",
                release="000000000000000000000000",
                cron="4,9 * * * *", trigger="tr-wd", autopilot="ap-wd",
                rules={"autopilot_id": "ap-dev"},
                instructions=f"MTW_WATCHDOG {scope} Fixed",
                prompt=f"MTW_WATCHDOG {scope} Run",
                custom_args=[], agent_name="mtw:Watchdog-alice-pc",
            )
            save(home / "watchdog-binding.json", binding)
            scripts_dir = home / "releases" / ("1" * 24) / "scripts"
            profile = dict(id="rp-wd", daemon_id="d-1", command_name="python", enabled=True,
                           fixed_args=["-I", "-B", "-X", "utf8", "old.py"])
            agent = dict(id="ag-wd", name="mtw:Watchdog-alice-pc", owner_id="me", workspace_id="ws",
                         runtime_id="rt-wd", permission_mode="public_to", max_concurrent_tasks=2,
                         instructions="drifted", custom_args=["--extra"], archived_at=None)
            ap = dict(id="ap-wd", project_id="proj", workspace_id="ws", created_by_type="member",
                      created_by_id="me", assignee_id="ag-wd", execution_mode="run_only", description="drifted")
            triggers = [
                dict(id="tr-wd", kind="schedule", cron_expression="* * * * *", timezone="UTC", enabled=False),
                dict(id="tr-extra", kind="schedule", cron_expression="*/5 * * * *", timezone="Asia/Shanghai",
                     enabled=True, created_by_type="member", created_by_id="me"),
            ]

            def api(*args):
                if args == ("runtime", "profile", "list"):
                    return [dict(profile)]
                if args[:3] == ("runtime", "profile", "update"):
                    profile["fixed_args"] = json.loads(args[args.index("--fixed-args") + 1])
                    profile["enabled"] = True
                    return dict(profile)
                if args == ("agent", "get", "ag-wd"):
                    return dict(agent)
                if args[:3] == ("agent", "update", "ag-wd"):
                    agent["name"] = args[args.index("--name") + 1]
                    agent["instructions"] = args[args.index("--instructions") + 1]
                    agent["permission_mode"] = args[args.index("--permission-mode") + 1]
                    agent["max_concurrent_tasks"] = int(args[args.index("--max-concurrent-tasks") + 1])
                    agent["custom_args"] = json.loads(args[args.index("--custom-args") + 1])
                    return dict(agent)
                if args == ("autopilot", "get", "ap-wd"):
                    return {"autopilot": dict(ap), "triggers": [dict(t) for t in triggers]}
                if args[:3] == ("autopilot", "update", "ap-wd"):
                    ap["description"] = args[args.index("--description") + 1]
                    return dict(ap)
                if args[:2] == ("autopilot", "trigger-delete"):
                    triggers[:] = [t for t in triggers if t["id"] != args[3]]
                    return {}
                if args[:2] == ("autopilot", "trigger-update"):
                    for t in triggers:
                        if t["id"] == args[3]:
                            t["cron_expression"] = args[args.index("--cron") + 1]
                            t["timezone"] = args[args.index("--timezone") + 1]
                            t["enabled"] = True
                    return {}
                raise AssertionError(args)

            updated = fr.sync_watchdog(home, state, scripts_dir, api, apply=True, force=True)
            self.assertEqual(updated["release"], "1" * 24)
            self.assertEqual(updated["rules"], {"autopilot_id": "ap-dev", "qa_autopilot_id": "ap-qa"})
            self.assertEqual(profile["fixed_args"][-1], str(scripts_dir / "watchdog_runtime.py"))
            self.assertEqual(agent["permission_mode"], "private")
            self.assertEqual(agent["custom_args"], [])
            self.assertEqual(len(triggers), 1)
            self.assertEqual(triggers[0]["cron_expression"], "4,9 * * * *")

    def test_prune_extra_agents_archives_only_owned_project_scoped_extras(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(owner="me", workspace="ws", project="proj", repository="r", branch="dev")
            save(home / "native.json", dict(cfg, retired_agents=[dict(agent_id="a-extra"), dict(agent_id="a-other-user")]))
            agents = {
                "a-keep": dict(id="a-keep", name="mtw:Dev-me", owner_id="me", workspace_id="ws",
                               instructions="Project `proj`", archived_at=None),
                "a-extra": dict(id="a-extra", name="mtw:Old-me", owner_id="me", workspace_id="ws",
                                status="idle", instructions="Project `proj`", archived_at=None),
                "a-other-proj": dict(id="a-other-proj", name="mtw:Dev-me-2", owner_id="me", workspace_id="ws",
                                     instructions="Project `other`", archived_at=None),
                "a-other-user": dict(id="a-other-user", name="mtw:Dev-bob", owner_id="bob", workspace_id="ws",
                                     instructions="Project `proj`", archived_at=None),
            }

            def api(*args):
                if args == ("agent", "list"):
                    return list(agents.values())
                if args[:2] == ("agent", "tasks"):
                    return []
                if args[:2] == ("issue", "list"):
                    return dict(issues=[], has_more=False)
                if args[:2] == ("autopilot", "list"):
                    return dict(autopilots=[], total=0)
                if args[:2] == ("agent", "update"):
                    return agents[args[2]]
                if args[:2] == ("agent", "archive"):
                    agents[args[2]]["archived_at"] = "now"
                    return agents[args[2]]
                if args[:2] == ("agent", "get"):
                    return agents[args[2]]
                raise AssertionError(args)

            archived = fr.prune_extra_agents(home, cfg, {"a-keep"}, api, apply=True)
            self.assertEqual(archived, ["a-extra"])
            self.assertIsNotNone(agents["a-extra"]["archived_at"])
            self.assertIsNone(agents["a-other-proj"]["archived_at"])
            self.assertIsNone(agents["a-other-user"]["archived_at"])

    def test_retired_nodes_with_running_queued_or_claimed_work_keep_their_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(owner="me", workspace="ws", project="proj", repository="r", branch="dev")
            agent = dict(id="old", name="mtw:Old", owner_id="me", workspace_id="ws",
                         instructions="Project `proj`", status="idle", permission_mode="public_to")
            for kind in ("working", "running", "queued", "scheduled", "claim"):
                with self.subTest(kind=kind):
                    state = dict(cfg, retired_agents=[dict(agent_id="old")])
                    save(home / "native.json", state)
                    node = dict(agent, status="working" if kind == "working" else "idle")
                    writes = []
                    def api(*args):
                        if args[:2] == ("agent", "get"):
                            return dict(node)
                        if args[:2] == ("agent", "tasks"):
                            tasks = [dict(id="live", agent_id="old", status=kind)] if kind in ("running", "queued") else []
                            return dict(tasks=tasks, has_more=False)
                        if args[:2] == ("autopilot", "list"):
                            rows = [dict(id="old-rule", assignee_id="old", status="paused")] if kind == "scheduled" else []
                            return dict(autopilots=rows, total=len(rows))
                        if args[:2] == ("autopilot", "runs"):
                            return dict(runs=[dict(id="queued-execution", autopilot_id="old-rule", status="queued")], total=1)
                        if args[:2] == ("issue", "list"):
                            rows = [dict(id="delivery", project_id="proj", status="in_review", assignee_id=None,
                                         metadata=dict(mtw_native_claim='{"agent":"old","run_id":"finished"}'))] if kind == "claim" else []
                            return dict(issues=rows, has_more=False)
                        writes.append(args)
                        raise AssertionError(args)
                    output = io.StringIO()
                    with redirect_stdout(output):
                        archived = fr.prune_extra_agents(home, cfg, set(), api, apply=True, agents=[node])
                    self.assertEqual(archived, [])
                    self.assertEqual(writes, [])
                    self.assertEqual(json.loads((home / "native.json").read_text(encoding="utf8")), state)
                    self.assertIn("Keep retired agent", output.getvalue())

    def test_extra_autopilot_with_execution_history_is_not_deleted(self):
        row = dict(id="old", title="mtw:旧规则", project_id="proj", workspace_id="ws",
                   created_by_type="member", created_by_id="me")
        cfg = dict(project="proj", workspace="ws", owner="me")
        for status in ("running", "queued", "completed"):
            calls = []
            def api(*args, **kwargs):
                calls.append(args)
                if args[:2] == ("autopilot", "get"):
                    return dict(autopilot=dict(row), triggers=[])
                if args[:2] == ("autopilot", "runs"):
                    return dict(runs=[dict(id="existing", autopilot_id="old", status=status)], total=1)
                raise AssertionError(args)
            self.assertFalse(na._delete_extra_autopilot(row, cfg, api))
            self.assertFalse(any(call[:2] == ("autopilot", "delete") for call in calls))

    def test_api_session_caches_reads_deduplicates_inflight_and_invalidates_on_writes(self):
        import threading
        import time
        import multica_api as api

        calls = []
        lock = threading.Lock()
        agent_state = {"id": "a1", "name": "Dev", "model": "old"}

        def fake_run(cmd, *args, **kwargs):
            # cmd format: ['multica', ..., *cli_args, '--output', 'json']
            idx = 1
            while idx < len(cmd) and cmd[idx] in ("--profile", "--workspace-id"):
                idx += 2
            cli_args = tuple(cmd[idx:-2] if cmd[-2:] == ["--output", "json"] else cmd[idx:])
            with lock:
                calls.append(cli_args)
            if cli_args == ("agent", "list"):
                time.sleep(0.03)
                payload = [dict(agent_state)]
            elif cli_args == ("agent", "get", "a1"):
                payload = dict(agent_state)
            elif cli_args == ("agent", "get", "a2"):
                payload = {"id": "a2", "name": "QA"}
            elif cli_args[:3] == ("agent", "update", "a1"):
                agent_state["model"] = "new"
                payload = dict(agent_state)
            else:
                raise AssertionError(cli_args)
            import subprocess
            import json as _json
            return subprocess.CompletedProcess(cmd, 0, stdout=_json.dumps(payload), stderr="")

        with patch.object(api.subprocess, "run", side_effect=fake_run), api.api_session():
            # Concurrent duplicate reads collapse to a single subprocess invocation.
            res = api.parallel_reads({
                "one": lambda: api.cli("agent", "list"),
                "two": lambda: api.cli("agent", "list"),
                "a1": lambda: api.cli("agent", "get", "a1"),
                "a2": lambda: api.cli("agent", "get", "a2"),
            })
            self.assertEqual(len(res["one"]), 1)
            self.assertEqual(res["a1"]["model"], "old")
            self.assertEqual(calls.count(("agent", "list")), 1)

            # Subsequent cached reads hit memory.
            self.assertEqual(api.cli("agent", "get", "a1")["model"], "old")
            self.assertEqual(calls.count(("agent", "get", "a1")), 1)

            # Mutating a1 invalidates agent list and a1, while keeping unrelated a2 cached.
            api.cli("agent", "update", "a1", "--model", "new")
            self.assertEqual(api.cli("agent", "get", "a1")["model"], "new")
            self.assertEqual(api.cli("agent", "get", "a2")["name"], "QA")
            self.assertEqual(calls.count(("agent", "get", "a1")), 2)
            self.assertEqual(calls.count(("agent", "get", "a2")), 1)
            api.cli("agent", "list")
            self.assertEqual(calls.count(("agent", "list")), 2)

    def test_reconcile_triggers_skips_redundant_get_when_unchanged(self):
        spec = dict(title="mtw:Dispatchbot派发Dev处理工单", cron="*/5 * * * *")
        triggers = [dict(id="t1", kind="schedule", cron_expression="*/5 * * * *", timezone="Asia/Shanghai", enabled=True)]
        called = []

        def api(*args):
            called.append(args)
            raise AssertionError(f"Unexpected call: {args}")

        res = na.reconcile_triggers(api, "ap-1", spec, triggers, force=True)
        self.assertEqual(res, triggers)
        self.assertEqual(called, [])

    def test_api_session_does_not_cache_agent_get_from_list_missing_instructions(self):
        import json as _json
        import subprocess
        import multica_api as api

        calls = []
        full_agents = {
            "a1": {
                "id": "a1", "name": "mtw:QA-alice", "model": "old",
                "custom_args": [], "invocation_targets": ["u1"],
                "instructions": "full qa instructions",
            },
            "a2": {
                "id": "a2", "name": "mtw:Dev-alice", "model": "old",
                "custom_args": [], "invocation_targets": ["u1"],
                "instructions": "full dev instructions",
            },
        }

        def fake_run(cmd, *args, **kwargs):
            idx = 1
            while idx < len(cmd) and cmd[idx] in ("--profile", "--workspace-id"):
                idx += 2
            cli_args = tuple(cmd[idx:-2] if cmd[-2:] == ["--output", "json"] else cmd[idx:])
            calls.append(cli_args)
            if cli_args == ("agent", "list"):
                payload = [
                    {k: v for k, v in item.items() if k != "instructions"}
                    for item in full_agents.values()
                ]
            elif cli_args[:2] == ("agent", "get"):
                payload = dict(full_agents[cli_args[2]])
            else:
                raise AssertionError(cli_args)
            return subprocess.CompletedProcess(cmd, 0, stdout=_json.dumps(payload), stderr="")

        with patch.object(api.subprocess, "run", side_effect=fake_run), api.api_session():
            rows = api.cli("agent", "list")
            self.assertNotIn("instructions", rows[0])
            # agent get must still hit the CLI when agent list omitted instructions.
            detail = api.cli("agent", "get", "a1")
            self.assertEqual(detail["instructions"], "full qa instructions")
            self.assertEqual(calls.count(("agent", "get", "a1")), 1)
            # hydrate_instructions fetches only matching rows that still lack string instructions.
            api.hydrate_instructions(rows, api.cli, predicate=lambda r: r["id"] == "a1")
            self.assertEqual(rows[0]["instructions"], "full qa instructions")
            self.assertNotIn("instructions", rows[1])
            self.assertEqual(calls.count(("agent", "get", "a2")), 0)

    def test_prune_extra_agents_hydrates_instructions_when_list_omits_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg = {"workspace": "ws", "project": "p", "owner": "me", "repository": "r", "branch": "main"}
            save(home / "native.json", dict(cfg, retired_agents=[dict(agent_id="a-extra")]))
            agents = {
                "a-keep": {"id": "a-keep", "name": "mtw:QA-alice", "owner_id": "me", "workspace_id": "ws",
                           "status": "idle", "archived_at": None, "instructions": "Project `p`"},
                "a-extra": {"id": "a-extra", "name": "mtw:Dev-old", "owner_id": "me", "workspace_id": "ws",
                            "status": "idle", "archived_at": None, "instructions": "Project `p`"},
            }

            def api(*args):
                if args == ("agent", "list"):
                    return [{k: v for k, v in a.items() if k != "instructions"} for a in agents.values()]
                if args[:2] == ("agent", "tasks"):
                    return []
                if args[:2] == ("issue", "list"):
                    return dict(issues=[], has_more=False)
                if args[:2] == ("autopilot", "list"):
                    return dict(autopilots=[], total=0)
                if args[:2] == ("agent", "get"):
                    return dict(agents[args[2]])
                if args[:2] == ("agent", "update"):
                    return dict(agents[args[2]])
                if args[:2] == ("agent", "archive"):
                    agents[args[2]]["archived_at"] = "2026-01-01T00:00:00Z"
                    return dict(agents[args[2]])
                raise AssertionError(args)

            archived = fr.prune_extra_agents(home, cfg, {"a-keep"}, api, apply=True)
            self.assertEqual(archived, ["a-extra"])
            self.assertIsNotNone(agents["a-extra"]["archived_at"])

    def test_api_session_invalidates_issue_get_on_nested_issue_mutations(self):
        import json as _json
        import subprocess
        import multica_api as api

        calls = []
        issues = {
            "iss-1": {"id": "iss-1", "metadata": {"k": "v1"}, "labels": []},
            "iss-2": {"id": "iss-2", "metadata": {"k": "other"}, "labels": []},
        }

        def fake_run(cmd, *args, **kwargs):
            idx = 1
            while idx < len(cmd) and cmd[idx] in ("--profile", "--workspace-id"):
                idx += 2
            cli_args = tuple(cmd[idx:-2] if cmd[-2:] == ["--output", "json"] else cmd[idx:])
            calls.append(cli_args)
            if cli_args[:2] == ("issue", "get"):
                payload = dict(issues[cli_args[2]], metadata=dict(issues[cli_args[2]]["metadata"]), labels=list(issues[cli_args[2]]["labels"]))
            elif cli_args[:3] == ("issue", "metadata", "set"):
                key_idx = cli_args.index("--key") + 1
                val_idx = cli_args.index("--value") + 1
                issues[cli_args[3]]["metadata"][cli_args[key_idx]] = cli_args[val_idx]
                payload = {"ok": True}
            elif cli_args[:3] == ("issue", "metadata", "delete"):
                key_idx = cli_args.index("--key") + 1
                issues[cli_args[3]]["metadata"].pop(cli_args[key_idx], None)
                payload = {"ok": True}
            elif cli_args[:3] == ("issue", "label", "add"):
                issues[cli_args[3]]["labels"].append(cli_args[4])
                payload = {"ok": True}
            elif cli_args[:3] == ("issue", "label", "remove"):
                issues[cli_args[3]]["labels"].remove(cli_args[4])
                payload = {"ok": True}
            elif cli_args[:3] == ("issue", "comment", "add"):
                payload = {"id": "c1"}
            else:
                raise AssertionError(cli_args)
            return subprocess.CompletedProcess(cmd, 0, stdout=_json.dumps(payload), stderr="")

        with patch.object(api.subprocess, "run", side_effect=fake_run), api.api_session():
            self.assertEqual(api.cli("issue", "get", "iss-1")["metadata"]["k"], "v1")
            self.assertEqual(api.cli("issue", "get", "iss-2")["metadata"]["k"], "other")

            api.cli("issue", "metadata", "set", "iss-1", "--key", "k", "--type", "string", "--value", "v2")
            self.assertEqual(api.cli("issue", "get", "iss-1")["metadata"]["k"], "v2")
            self.assertEqual(api.cli("issue", "get", "iss-2")["metadata"]["k"], "other")

            api.cli("issue", "label", "add", "iss-1", "lbl-1")
            self.assertEqual(api.cli("issue", "get", "iss-1")["labels"], ["lbl-1"])

            api.cli("issue", "label", "remove", "iss-1", "lbl-1")
            self.assertEqual(api.cli("issue", "get", "iss-1")["labels"], [])

            api.cli("issue", "metadata", "delete", "iss-1", "--key", "k")
            self.assertNotIn("k", api.cli("issue", "get", "iss-1")["metadata"])

            api.cli("issue", "comment", "add", "iss-1", "--content-stdin", stdin="hello")
            api.cli("issue", "get", "iss-1")

            self.assertEqual(calls.count(("issue", "get", "iss-1")), 6)
            self.assertEqual(calls.count(("issue", "get", "iss-2")), 1)


    def test_nested_metadata_write_with_lost_response_invalidates_cached_issue(self):
        import subprocess
        import multica_api as api

        get_issue = ("issue", "get", "iss-1")
        set_metadata = ("issue", "metadata", "set", "iss-1",
                        "--key", "claim", "--type", "string", "--value", "assigned")
        remote = {"id": "iss-1", "metadata": {"claim": "prepared"}}
        calls = []

        def fake_run(cmd, *args, **kwargs):
            cli_args = tuple(cmd[-len(get_issue) - 2:-2])
            if cli_args == get_issue:
                calls.append(get_issue)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(remote), stderr="")
            self.assertEqual(tuple(cmd[-len(set_metadata) - 2:-2]), set_metadata)
            calls.append(set_metadata)
            remote["metadata"]["claim"] = "assigned"
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unexpected EOF")

        with patch.object(api.subprocess, "run", side_effect=fake_run), api.api_session():
            self.assertEqual(api.cli(*get_issue)["metadata"]["claim"], "prepared")
            with api.api_session(), self.assertRaisesRegex(RuntimeError, "unexpected EOF"):
                api.cli(*set_metadata)
            self.assertEqual(api.cli(*get_issue)["metadata"]["claim"], "assigned")
            self.assertEqual(api.cli(*get_issue)["metadata"]["claim"], "assigned")

        self.assertEqual(calls, [get_issue, set_metadata, get_issue])

    def test_force_preserves_bound_project_rsi_autopilots_and_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = dict(
                workspace="ws", project="p", owner="admin", set_id="admin",
                branch="dev", repository="github.com/org/demo", control_issue="ctrl",
                autopilot_id="ap-dev",
            )
            binding = dict(
                cfg,
                scope=scope_digest(cfg),
                agent="ag-prsi",
                autopilot="ap-prsi",
                engineer=dict(agent="ag-prsi-eng", rule="ap-prsi-eng"),
            )
            rows = [
                dict(id="ap-dev", project_id="p", workspace_id="ws", created_by_type="member",
                     created_by_id="admin", title="mtw:Dispatchbot派发Dev处理工单"),
                dict(id="ap-prsi", project_id="p", workspace_id="ws", created_by_type="member",
                     created_by_id="admin", title="mtw:RSI 工单恢复与效率优化"),
                dict(id="ap-prsi-eng", project_id="p", workspace_id="ws", created_by_type="member",
                     created_by_id="admin", title="mtw:RSI 根因分析与修复"),
                dict(id="ap-stale", project_id="p", workspace_id="ws", created_by_type="member",
                     created_by_id="admin", title="mtw:旧规则"),
            ]

            def api(*args):
                if args[:2] == ("autopilot", "runs"):
                    return dict(runs=[], total=0)
                self.assertEqual(args, ("autopilot", "list"))
                return dict(autopilots=rows)

            path = home / "project-rsi-binding.json"
            save(path, binding)
            save(home / "resources.json", dict(cfg, created=[dict(kind="autopilot", id="ap-stale", name="mtw:旧规则")]))
            self.assertEqual(
                [row["id"] for row in na.extra_autopilots(home, cfg, cfg, {"dev": {"id": "ap-dev"}}, api)],
                ["ap-stale"],
            )
            self.assertEqual(fr.runner_keep_agent_ids(home, cfg), {"ag-prsi", "ag-prsi-eng"})

            save(path, dict(binding, autopilot_id="ap-other"))
            with self.assertRaises(ValueError):
                na.extra_autopilots(home, cfg, cfg, {"dev": {"id": "ap-dev"}}, api)

            save(path, dict(binding, project="other"))
            with self.assertRaises(ValueError):
                na.extra_autopilots(home, cfg, cfg, {"dev": {"id": "ap-dev"}}, api)


if __name__ == "__main__":
    unittest.main()
