import argparse
import copy
import os
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native
import setup_workflow
import provision
import workflow_admin as auth


class WorkflowAuthorization(unittest.TestCase):
    def setUp(self):
        self.config = dict(project="p", workspace="ws", installation_mode="admin", tech_lead="me")
        self.state = dict(owner="me", control_issue="ctrl", autopilot_id="dev",
                          agents=[dict(role="Dispatchbot", agent_id="dispatcher")])
        self.account = "me"
        self.role = "admin"
        self.rules = [dict(id="dev", title="mtw:Dispatchbot派发Dev处理工单", project_id="p", workspace_id="ws",
                           created_by_type="member", created_by_id="me", assignee_id="dispatcher", status="paused")]
        self.agent = dict(id="dispatcher", owner_id="me", workspace_id="ws")
        self.rows = [dict(id="ctrl", project_id="p", metadata=dict(mtw_dispatcher_id="dispatcher"))]
        self.calls = []

    def api(self, *cmd):
        self.calls.append(cmd)
        if cmd == ("user", "profile", "get"):
            return dict(id=self.account)
        if cmd == ("workspace", "member", "list"):
            return [dict(user_id=self.account, role=self.role)]
        if cmd == ("autopilot", "list"):
            return dict(autopilots=copy.deepcopy(self.rules), total=len(self.rules))
        if cmd == ("agent", "get", "dispatcher"):
            return self.agent
        if cmd[:2] == ("issue", "list"):
            offset = int(cmd[cmd.index("--offset")+1])
            return dict(issues=self.rows[offset:offset+1], has_more=offset+1 < len(self.rows),
                        offset=offset, total=len(self.rows))
        raise AssertionError(cmd)

    def check(self):
        auth.check_project(self.api, self.config, self.state, "me")

    def test_admin_and_owner_require_original_live_identity(self):
        for role in ("admin", "owner"):
            self.role = role
            self.check()
            self.rules[0]["created_by_id"] = "another"
            with self.assertRaisesRegex(ValueError, "原安装管理员"):
                self.check()
            self.rules[0]["created_by_id"] = "me"
            self.agent["owner_id"] = "another"
            with self.assertRaisesRegex(ValueError, "Dispatch"):
                self.check()
            self.agent["owner_id"] = "me"

    def test_project_lead_and_local_admin_flags_do_not_authorize(self):
        for role in ("member", "guest", None):
            self.role = role
            with self.assertRaisesRegex(ValueError, "工作区管理员"):
                self.check()
            with patch.object(native, "cli", self.api), self.assertRaisesRegex(ValueError, "工作区管理员"):
                native.check_admin(self.config, "me")
        self.assertNotIn(("autopilot", "list"), self.calls)

    def test_wrong_session_denied_even_if_cached_admin(self):
        self.account = "other"
        with self.assertRaisesRegex(ValueError, "登录账号"):
            self.check()
        self.assertEqual(self.calls, [("user", "profile", "get")])

    def test_legacy_team_entry_cannot_write_before_authorization(self):
        self.role = "member"
        with patch.object(provision, "cli", self.api), self.assertRaisesRegex(ValueError, "工作区管理员"):
            provision.team(self.config, True, caller="me", admin_state=self.state)
        self.assertEqual(self.calls, [("user", "profile", "get"), ("workspace", "member", "list")])

    def test_second_page_control_and_transfer_are_not_ignored(self):
        self.rows.insert(0, dict(id="business", project_id="p", metadata={}))
        self.check()
        self.rows[1]["metadata"]["mtw_admin_transfer"] = "ready"
        with self.assertRaisesRegex(ValueError, "交接"):
            self.check()
        self.rows[1]["metadata"] = {"mtw_dispatcher_id": "another"}
        with self.assertRaisesRegex(ValueError, "禁止覆盖"):
            self.check()

    def test_incomplete_or_duplicate_rule_inventory_fails_closed(self):
        for listing in (dict(autopilots=[], total=1), dict(autopilots=self.rules*2, total=2)):
            with self.assertRaisesRegex(ValueError, "不完整"):
                auth.project_rules(lambda *args: listing, "p")

    def test_legacy_install_cannot_replace_admin_cache(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(setup_workflow, "git", return_value=folder) as git:
            cache = Path(folder) / "native.json"
            cache.write_text("{}", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "禁止直接覆盖"):
                setup_workflow.install(argparse.Namespace(repo_dir=folder, state_dir=folder))
            git.assert_called_once_with(folder, "rev-parse", "--show-toplevel")
            self.assertEqual(cache.read_text(encoding="utf8"), "{}")

    def test_agent_context_cannot_borrow_the_installers_account(self):
        with patch.dict(os.environ, MULTICA_TASK_ID="run"), self.assertRaisesRegex(ValueError, "代用管理员"):
            self.check()

    def test_original_binding_and_owner_are_both_required(self):
        config = dict(self.config, owner="me")
        ledger = dict(created=[dict(kind="workflow", id="w", name="original")])
        binding = dict(uses_default=False, workflow={"id":"w"})
        workflow = dict(id="w", name="original", workspace_id="ws", project_ids=["p"], owner_id="me")
        def api(*cmd):
            if cmd == ("project", "workflow", "get", "p"):
                return binding
            if cmd == ("workflow", "get", "w"):
                return workflow
            raise AssertionError(cmd)
        auth.verify_workflow(api, config, ledger)
        workflow["owner_id"] = "other"
        with self.assertRaisesRegex(ValueError, "归属"):
            auth.verify_workflow(api, config, ledger)
        workflow["owner_id"] = "me"
        binding["workflow"]["id"] = "replacement"
        with self.assertRaisesRegex(ValueError, "切换"):
            auth.verify_workflow(api, config, ledger)

    def test_missing_primary_rule_does_not_mean_unowned(self):
        self.rules[0].update(title="mtw:Dispatchbot派发QA探索提单", id="qa")
        with self.assertRaisesRegex(ValueError, "原管理员绑定"):
            auth.check_project(self.api, self.config, {}, "me")
        with self.assertRaisesRegex(ValueError, "派单规则缺失"):
            self.check()
        self.rules.clear()
        with self.assertRaisesRegex(ValueError, "禁止覆盖"):
            auth.check_project(self.api, self.config, {}, "me")


class UnifiedIssuePaginationTests(unittest.TestCase):
    def test_parallel_inventory_confirms_exact_multiple_and_rejects_early_end(self):
        import multica_api as api

        calls = []
        def page(*args):
            offset = int(args[-1])
            calls.append(offset)
            return dict(offset=offset, total=300, has_more=offset < 300 and offset != early,
                        issues=[dict(id=str(i), project_id="p") for i in range(offset, min(offset + 100, 300))])
        early = None
        with patch.object(api, "is_real_cli", return_value=True):
            rows = api.paginate_issues(page, project="p", parallel_pages=True, retries=1, strict_page=True)
            self.assertEqual([r["id"] for r in rows], list(map(str, range(300))))
            self.assertCountEqual(calls, [0, 100, 200, 300])
            early = 100
            with self.assertRaisesRegex(RuntimeError, "changed"):
                api.paginate_issues(page, project="p", parallel_pages=True, retries=1)

    def test_paginate_issues_parallel_reads_drift_retry_and_error_types(self):
        import json
        import subprocess
        import threading
        import multica_api as api

        calls = []
        lock = threading.Lock()
        attempt_state = {"drifted": False}

        def fake_run(cmd, *args, **kwargs):
            idx = 1
            while idx < len(cmd) and cmd[idx] in ("--profile", "--workspace-id"):
                idx += 2
            cli_args = tuple(cmd[idx:-2] if cmd[-2:] == ["--output", "json"] else cmd[idx:])
            off = int(cli_args[cli_args.index("--offset") + 1])
            with lock:
                calls.append(cli_args)
                if off == 1 and not attempt_state["drifted"]:
                    attempt_state["drifted"] = True
                    payload = dict(issues=[dict(id="2", project_id="p")], has_more=True, offset=1, total=4)
                else:
                    row = dict(id=str(off + 1), project_id="p")
                    payload = dict(issues=[row], has_more=off < 2, offset=off, total=3)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        with patch.object(api.subprocess, "run", side_effect=fake_run), api.api_session():
            rows = api.paginate_issues(api.cli, project="p", include_closed=True, parallel_pages=True)
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3"])
        self.assertEqual(calls[0][-2:], ("--offset", "0"))
        self.assertGreaterEqual(len(calls), 6)

        with patch.object(api, "cli", return_value=dict(issues=[dict(id="1", project_id="other")], has_more=False)):
            with self.assertRaises(ValueError):
                list(api.issues("p"))
        with patch.object(api, "cli", return_value=dict(issues=[], has_more=True)):
            with self.assertRaises(RuntimeError):
                list(api.issues("p"))

    def test_generalbot_project_issues_retries_drift_sorts_and_reuses_session_cache(self):
        import json
        import subprocess
        import generalbot as gb
        import multica_api as api

        state = dict(project="p", workspace="w")
        # Transient total drift on first pass succeeds on retry, and output is stably sorted by created_at.
        responses = iter([
            dict(issues=[dict(id="b", project_id="p", workspace_id="w", created_at="2026-12-20T10:00:00Z")],
                 has_more=True, offset=0, total=2),
            dict(issues=[dict(id="a", project_id="p", workspace_id="w", created_at="2026-12-19T10:00:00Z")],
                 has_more=False, offset=1, total=3),
            dict(issues=[dict(id="b", project_id="p", workspace_id="w", created_at="2026-12-20T10:00:00Z")],
                 has_more=True, offset=0, total=2),
            dict(issues=[dict(id="a", project_id="p", workspace_id="w", created_at="2026-12-19T10:00:00Z")],
                 has_more=False, offset=1, total=2),
        ])
        got = gb.project_issues(state, lambda *args: next(responses))
        self.assertEqual([r["id"] for r in got], ["a", "b"])

        # Wrong workspace_id is still rejected.
        bad_ws = lambda *args: dict(
            issues=[dict(id="a", project_id="p", workspace_id="other", created_at="2026-12-19T10:00:00Z")],
            has_more=False, offset=0, total=1,
        )
        with self.assertRaises(ValueError):
            gb.project_issues(state, bad_ws)

        # Within api_session() with real cli, second read reuses session.project_issues cache.
        calls = []
        payload = dict(
            issues=[dict(id="1", project_id="p", workspace_id="w", created_at="2026-12-19T10:00:00Z")],
            has_more=False, offset=0, total=1,
        )

        def fake_run(cmd, *args, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        with patch.object(api.subprocess, "run", side_effect=fake_run), api.api_session():
            first = gb.project_issues(state, api.cli)
            second = gb.project_issues(state, api.cli)
            subset = list(auth.project_issues(state, api.cli, fields="id,project_id,status"))
        self.assertEqual([r["id"] for r in first], ["1"])
        self.assertEqual([r["id"] for r in second], ["1"])
        self.assertEqual([r["id"] for r in subset], ["1"])
        self.assertEqual(len(calls), 1)

    def test_label_operations_reject_incomplete_workspace_inventory(self):
        import cleanup
        import label_migration
        from native_contract import scope_digest

        cfg = dict(workspace="w", project="p", repository="repo", branch="main")
        catalog = {"l": dict(id="l", name="type:bug", usage_count=1)}
        row = dict(id="i", project_id="p", labels=[dict(id="l")],
                   metadata=dict(mtw_native_scope=scope_digest(cfg)))
        for page in (dict(issues=[row]), dict(issues=[row], has_more=0, total=1),
                     dict(issues=[row], has_more=False, total=True), dict(issues=[row], has_more=False, total=2)):
            with self.subTest(page=page), patch.object(cleanup, "cli", return_value=page):
                with self.assertRaises(ValueError):
                    cleanup._check_labels_unreferenced(cfg, [], catalog, {"l"})
                with self.assertRaises(ValueError):
                    label_migration._check_usage(cleanup.cli, cfg, {"l": ("type:bug", "mtw:type:bug")}, catalog)

    def test_cleanup_and_label_migration_retry_drift_and_reject_persistent_duplicates(self):
        import cleanup
        import label_migration
        from native_contract import scope_digest

        pages = iter([
            dict(issues=[dict(id="1", project_id="p", labels=[])], has_more=True, total=2),
            dict(issues=[dict(id="1", project_id="p", labels=[])], has_more=False, total=2),
            dict(issues=[dict(id="1", project_id="p", labels=[])], has_more=True, total=2),
            dict(issues=[dict(id="2", project_id="p", labels=[])], has_more=False, total=2),
        ])
        with patch.object(cleanup, "cli", side_effect=lambda *args: next(pages)):
            self.assertEqual([r["id"] for r in cleanup.workspace_issues()], ["1", "2"])

        dup = lambda *args: dict(
            issues=[dict(id="1", project_id="p", labels=[]), dict(id="1", project_id="p", labels=[])],
            has_more=False, total=2,
        )
        with patch.object(cleanup, "cli", side_effect=dup), self.assertRaises(ValueError):
            list(cleanup.workspace_issues())

        cfg = dict(workspace="ws", project="p", repository="r", branch="dev")
        plan = {"a": ("type:bug", "mtw:type:bug")}
        catalog = {"a": dict(id="a", name="type:bug", usage_count=1)}
        owned = dict(id="1", project_id="p", metadata=dict(mtw_native_scope=scope_digest(cfg)), labels=[dict(id="a")])
        lm_pages = iter([
            dict(issues=[owned], has_more=True, total=2),
            dict(issues=[], has_more=False, total=1),
            dict(issues=[owned], has_more=False, total=1),
        ])
        attachments = label_migration._check_usage(lambda *args: next(lm_pages), cfg, plan, catalog)
        self.assertEqual(attachments, {"1": {"a"}})
        with self.assertRaises(ValueError):
            label_migration._check_usage(dup, cfg, plan, catalog)

