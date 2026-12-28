import copy
import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import test_workflow_access as fixture
from native_contract import BOT_PAUSE_PREFIX, scope_digest
from setup_workflow import scope_marker, WORKFLOW_VERSION
from shared_cleanup import RECEIPT


class SharedCleanup(unittest.TestCase):
    call = fixture.SharedAccess.call
    apply = fixture.SharedAccess.apply

    def setUp(self):
        fixture.SharedAccess.setUp(self)
        self.cfg = dict(self.config, repository="github.com/org/repo", branch="dev", workflow_version=WORKFLOW_VERSION)
        scope = scope_digest(self.cfg)
        self.ctrl["metadata"]["mtw_native_scope"] = scope
        self.ctrl["description"] = fixture.control_description(scope)
        self.rule.update(description=f"MTW_NATIVE_DISPATCH {scope} pass", assignee_id="dispatch")
        self.bound = True
        self.fail_delete = False
        self.rules = {self.rule["id"]:self.rule}
        self.issue = dict(id="task", project_id="p", metadata={}, status="todo", assignee_id=None)
        self.nodes = {}
        self.add_node("dispatch", "installer", "dispatch")
        self.add_node("qa", "bob", "qa")
        self.add_node("dev", "user", "dev")
        self.add_node("other", "bob", "dev", project="q")
        self.add_node("private", "bob", "dev", branch="other")
        self.views = {"business":dict(id="business", owner_id="installer", scope_id="p", scope_type="project",
                                      workspace_id="ws", visibility="workspace", name="mtw:业务看板",
                                      query={"labelFilters":["qa","ctrl"], "negatedFilters":["label"]})}
        self.apply("set-password")
        self.actor = "bob"
        self.writes.clear()
        self.mock.reset_mock()

    def add_node(self, aid, owner, role, **kwargs):
        name = "mtw:" + role + "-" + owner
        marker = "MTW_NATIVE_DISPATCHER 1" if role == "dispatch" else "MTW_NATIVE_WORKER 1"
        self.nodes[aid] = dict(id=aid, name=name, owner_id=owner, workspace_id="ws", runtime_id="r",
                               instructions=marker + "\n" + scope_marker(dict(self.cfg, **kwargs), name, role),
                               status="idle")

    def api(self, *cmd, **kw):
        if cmd[:2] == ("agent", "list"):
            return copy.deepcopy([a for a in self.nodes.values() if not a.get("archived_at") or "--include-archived" in cmd])
        if cmd[:2] == ("agent", "get"):
            return copy.deepcopy(self.nodes[cmd[2]])
        if cmd[:2] in (("agent","tasks"), ("issue","runs"), ("autopilot","runs")):
            return {"runs":[]} if cmd[0] == "autopilot" else []
        if cmd[:2] == ("issue","list"):
            return dict(issues=([self.ctrl] if self.ctrl else [])+[self.issue], has_more=False)
        if cmd[:2] == ("view", "list"):
            return list(self.views.values())
        if cmd[:2] == ("label", "list"):
            return [dict(id="ctrl", name="mtw:type:dispatch-control"), dict(id="qa", name="mtw:type:explore")]
        if cmd[:2] == ("view","get"):
            return self.views[cmd[2]]
        if cmd[:2] == ("autopilot","list"):
            return dict(autopilots=list(self.rules.values()))
        if cmd[:2] == ("autopilot", "get"):
            return dict(autopilot=copy.deepcopy(self.rules[cmd[2]]))
        if cmd[:2] == ("workflow","list"):
            return [self.flow] if self.flow else []
        if cmd[:3] == ("project","workflow","get") and not self.bound:
            return dict(uses_default=True)
        if cmd[:3] == ("project","workflow","set") and "--dry-run" in cmd:
            return {}
        if cmd[:2] == ("agent","archive"):
            self.nodes[cmd[2]].update(archived_at="now", status="archived")
        elif cmd[:3] == ("issue","metadata","set"):
            self.ctrl["metadata"][cmd[5]] = cmd[-1]
        elif cmd[:2] == ("view","delete"):
            del self.views[cmd[2]]
        elif cmd[:2] == ("autopilot","delete"):
            del self.rules[cmd[2]]
        elif cmd[:2] == ("autopilot","update") and cmd[2] in self.rules:
            self.rules[cmd[2]]["status"] = cmd[-1]
        elif cmd[:3] == ("project","workflow","set"):
            self.bound = False
            self.flow["project_ids"] = []
        elif cmd[:2] == ("workflow","delete"):
            if self.fail_delete:
                raise RuntimeError("lost connection")
            self.flow = None
        elif cmd[:2] == ("issue","delete"):
            self.assertEqual(cmd[2], "ctrl")
            self.ctrl = None
        else:
            return fixture.SharedAccess.api(self, *cmd, **kw)
        self.writes.append((cmd, None))
        return {}

    def test_uninstall_recognizes_only_verified_legacy_ci(self):
        from native_autopilots import legacy_ci_spec
        ci = dict(self.rule, id="ci-ap", title="mtw:CI失败Dev修复", status="paused",
                  description=legacy_ci_spec(self.cfg)["prompt"])
        self.rules["ci-ap"] = ci
        for change in (dict(assignee_id="qa"), dict(created_by_id="other"), dict(description="unrelated")):
            self.rules["ci-ap"] = dict(ci, **change)
            with self.assertRaises(ValueError):
                self.call("cleanup", whole_workflow=True)
        self.rules["ci-ap"] = ci
        self.rules["duplicate"] = dict(ci, id="duplicate", title="mtw:CI失败修复自动化")
        with self.assertRaises(ValueError):
            self.call("cleanup", whole_workflow=True)
        del self.rules["duplicate"]
        self.assertFalse(self.writes)
        self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.rules)
        self.assertNotIn((("autopilot", "update", "ci-ap", "--status", "active"), None), self.writes)

    def test_member_selection_is_explicit_and_preview_never_changes_state(self):
        for options in ({}, dict(whole_workflow=True, target_user="bob"), dict(target_user="unknown")):
            with self.assertRaises(ValueError):
                self.call("cleanup", **options)
        preview = self.call("cleanup", target_user="self")
        self.assertEqual([n["id"] for n in preview["changes"]["archive"]], ["qa"])
        self.assertTrue(preview["requires_password"])
        with self.assertRaises(ValueError):
            self.call("cleanup", target_user="user", apply=True, confirm=preview["confirm"])
        self.assertFalse(self.writes)
        self.mock.assert_not_called()

    def test_self_and_other_member_do_not_remove_workflow(self):
        self.apply("cleanup", target_user="self")
        self.assertTrue(self.nodes["qa"]["archived_at"])
        self.assertEqual(self.ctrl["metadata"][BOT_PAUSE_PREFIX+"qa"], "paused")
        self.assertFalse(self.nodes["dev"].get("archived_at"))
        self.apply("cleanup", target_user="user")
        self.assertTrue(self.nodes["dev"]["archived_at"])
        for key in ("dispatch", "private", "other"):
            self.assertFalse(self.nodes[key].get("archived_at"))
        self.assertTrue(self.bound and self.views and self.rules)
        self.assertEqual(self.mock.call_count, 2)

    def test_fresh_password_required_even_for_owner_or_manager(self):
        self.apply("takeover")
        self.mock.return_value = fixture.OTHER
        self.writes.clear()
        for actor in ("installer", "bob", "carol"):
            self.actor = actor
            with self.assertRaisesRegex(ValueError, "密码不正确"):
                self.apply("cleanup", whole_workflow=True)
        self.actor = "user"
        with self.assertRaises(ValueError):
            self.apply("cleanup", target_user="self")
        self.assertFalse(self.writes)

    def test_password_rotation_or_role_revocation_during_input_aborts(self):
        def demote(prompt):
            self.roles["bob"] = "member"
            return fixture.SECRET
        self.mock.side_effect = demote
        with self.assertRaises(ValueError):
            self.apply("cleanup", target_user="user")
        self.roles["bob"] = "admin"

        def invalidate(prompt):
            self.comments["2"]["revision"] += 1
            return fixture.SECRET
        self.mock.side_effect = invalidate
        with self.assertRaises(ValueError):
            self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.writes)

    def test_cleanup_after_delegated_rotation_requires_latest_password(self):
        self.mock.side_effect = [fixture.SECRET, fixture.OTHER, fixture.OTHER]
        self.apply("change-password")
        self.mock.side_effect = None
        self.actor = "carol"
        with self.assertRaisesRegex(ValueError, "密码不正确"):
            self.apply("cleanup", target_user="bob")
        self.mock.return_value = fixture.OTHER
        self.apply("cleanup", target_user="bob")
        self.assertTrue(self.nodes["qa"]["archived_at"])
        self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.bound)

    def test_no_cleanup_after_revocation(self):
        self.actor = "installer"
        self.apply("revoke")
        self.writes.clear()
        with self.assertRaisesRegex(ValueError, "尚未设置"):
            self.call("cleanup", target_user="user")
        self.assertFalse(self.writes)

    def test_state_change_and_inflight_work_abort_before_writes(self):
        preview = self.call("cleanup", whole_workflow=True)
        self.nodes["dev"]["status"] = "working"
        with self.assertRaises(ValueError):
            self.call("cleanup", whole_workflow=True, apply=True, confirm=preview["confirm"])
        self.nodes["dev"]["status"] = "idle"
        self.issue["assignee_id"] = "dev"
        with self.assertRaises(ValueError):
            self.apply("cleanup", target_user="user")
        self.issue["assignee_id"] = None
        self.views["business"]["query"] = {}
        with self.assertRaises(ValueError):
            self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.writes)

    def test_whole_uninstall_preserves_business_issues_other_projects_and_accounts(self):
        self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.bound or self.flow or self.ctrl or self.views or self.rules)
        self.assertEqual(self.issue["id"], "task")
        self.assertEqual({i for i,n in self.nodes.items() if n.get("archived_at")}, {"dev", "qa", "dispatch"})
        self.assertEqual(self.writes[-1][0][:3], ("issue","delete","ctrl"))
        self.assertFalse(any(cmd[0] in ("user","workspace","label") for cmd,_ in self.writes))

    def test_partial_uninstall_requires_password_and_signed_receipt_to_resume(self):
        self.fail_delete = True
        with self.assertRaises(RuntimeError):
            self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.bound)
        receipt = self.ctrl["metadata"][RECEIPT]
        self.ctrl["metadata"][RECEIPT] = receipt.replace('"workflow":"w"', '"workflow":"foreign"')
        with self.assertRaises(ValueError):
            self.apply("cleanup", whole_workflow=True)
        self.ctrl["metadata"][RECEIPT] = receipt
        self.fail_delete = False
        self.mock.return_value = fixture.OTHER
        with self.assertRaises(ValueError):
            self.apply("cleanup", whole_workflow=True)
        self.mock.return_value = fixture.SECRET
        result = self.apply("cleanup", whole_workflow=True)
        self.assertEqual(result["cleanup"]["kind"], "finish")
        self.assertFalse(self.flow or self.ctrl)

    def test_pre_rename_qa_rule_is_recognized_in_edit_and_whole_uninstall(self):
        scope = self.ctrl["metadata"]["mtw_native_scope"]
        for legacy_title in ("mtw:Dispatchbot派发QA", "mtw:Dispatchbot派发QA提单"):
            with self.subTest(title=legacy_title):
                self.rules["qa-legacy"] = dict(
                    self.rule,
                    id="qa-legacy",
                    title=legacy_title,
                    status="active",
                    description=f"MTW_NATIVE_QA_DISPATCH {scope} legacy",
                )
                self.apply("edit", lane="qa", status="paused")
                self.assertEqual(self.rules["qa-legacy"]["status"], "paused")
                self.rules.pop("qa-legacy")
        self.rules["qa-legacy"] = dict(
            self.rule,
            id="qa-legacy",
            title="mtw:Dispatchbot派发QA提单",
            status="active",
            description=f"MTW_NATIVE_QA_DISPATCH {scope} legacy",
        )
        self.apply("cleanup", whole_workflow=True)
        self.assertFalse(self.rules)

    def test_unified_explore_feature_testcase_retired_rules_and_legacy_view_label(self):
        from native_autopilots import TITLES, legacy_qa_handoff_spec, legacy_scan_spec, legacy_test_spec, qa_prompt

        scope = self.ctrl["metadata"]["mtw_native_scope"]
        self.ctrl["metadata"]["mtw_explore_id"] = "explore"
        for role_id, marker, scope_role in (
            ("explore", "MTW_NATIVE_EXPLOREBOT 1", "explore"),
            ("feature", "MTW_NATIVE_FEATUREBOT 1", "feature"),
            ("testcase", "MTW_NATIVE_TESTCASEBOT 1", "testcase"),
            ("issue", "MTW_NATIVE_ISSUEBOT 1", "issue"),
        ):
            name = f"mtw:{role_id.capitalize()}-installer"
            self.nodes[role_id] = dict(
                id=role_id, name=name, owner_id="installer", workspace_id="ws", runtime_id="r",
                instructions=marker + "\n" + scope_marker(self.cfg, name, scope_role), status="idle",
            )
        self.rules["qa-explore"] = dict(
            self.rule, id="qa-explore", title=TITLES["qa"], status="active",
            assignee_id="explore", description=qa_prompt(scope),
        )
        self.rules["qah-retired"] = dict(
            self.rule, id="qah-retired", title=TITLES["qa_handoff"], status="paused",
            assignee_id="dispatch", description=legacy_qa_handoff_spec(self.cfg)["prompt"],
        )
        self.rules["scan-retired"] = dict(
            self.rule, id="scan-retired", title=TITLES["scan"], status="paused",
            assignee_id="feature", description=legacy_scan_spec(self.cfg)["prompt"],
        )
        self.rules["test-retired"] = dict(
            self.rule, id="test-retired", title=TITLES["test"], status="paused",
            assignee_id="testcase", description=legacy_test_spec(self.cfg)["prompt"],
        )
        # Upgraded view retaining mtw:type:qa-session alongside fresh view without it
        self.views["business"]["query"]["labelFilters"] = ["qa", "ctrl", "legacy-qa"]
        self.views["internal"] = dict(
            id="internal", owner_id="installer", scope_id="p", scope_type="project",
            workspace_id="ws", visibility="workspace", name="mtw:内部调度记录",
            query={"labelFilters": ["qa", "ctrl"]},
        )
        self.views["all"] = dict(self.views["internal"], id="all", name="mtw:全部", query={})
        base_api = self.api

        def unified_api(*cmd, **kw):
            if cmd[:2] == ("label", "list"):
                return [
                    dict(id="ctrl", name="mtw:type:dispatch-control"),
                    dict(id="qa", name="mtw:type:explore"),
                    dict(id="legacy-qa", name="mtw:type:qa-session"),
                ]
            if cmd[:2] == ("autopilot", "get"):
                return dict(autopilot=copy.deepcopy(self.rules[cmd[2]]))
            return base_api(*cmd, **kw)

        with unittest.mock.patch.object(self, "api", side_effect=unified_api):
            # Password-delegated --rule qa toggle works when Explorebot is assignee!
            self.apply("edit", lane="qa", status="paused")
            self.assertEqual(self.rules["qa-explore"]["status"], "paused")

            # Rogue Explorebot with mismatched ID is rejected
            self.nodes["rogue-exp"] = dict(
                self.nodes["explore"], id="rogue-exp", name="mtw:Explore-rogue",
                instructions="MTW_NATIVE_EXPLOREBOT 1\n" + scope_marker(self.cfg, "mtw:Explore-rogue", "explore"),
            )
            with self.assertRaisesRegex(ValueError, "Explore"):
                self.call("cleanup", whole_workflow=True)
            del self.nodes["rogue-exp"]

            # Full password-gated uninstall succeeds cleanly across unified nodes, retired rules, and views!
            self.apply("cleanup", whole_workflow=True)
            self.assertFalse(self.bound or self.flow or self.ctrl or self.views or self.rules)
            for rid in ("dispatch", "explore", "feature", "testcase", "issue", "qa", "dev"):
                self.assertTrue(self.nodes[rid].get("archived_at"), rid)

