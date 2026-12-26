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

