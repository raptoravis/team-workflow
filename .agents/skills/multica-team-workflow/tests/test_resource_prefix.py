import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import resource_prefix as r
from resources import save
from native_autopilots import TITLES, known_titles


class Prefix(unittest.TestCase):
    def test_only_qa_titles_drop_the_leading_dispatch_date(self):
        title = "mtw:[qa] 2026-12-20 ad-landing-launch-promo / plaza-refresh"
        expected = "mtw:[qa] ad-landing-launch-promo / plaza-refresh"
        self.assertEqual(r.issue_title(title, "qa"), expected)
        self.assertEqual(r.issue_title(expected, "qa"), expected)
        self.assertEqual(r.issue_title("2026-12-20 outage", "bug"), "mtw:[bug] 2026-12-20 outage")

    def test_managed_names_and_legacy_enqueue(self):
        import multica_api as api
        from native_contract import WORKFLOW_LABELS
        from issue_views import VIEW_LABELS
        for name in [*WORKFLOW_LABELS, *VIEW_LABELS]:
            self.assertTrue(name.startswith("mtw:"), name)
        catalog = {name: name for name in WORKFLOW_LABELS}
        for qa, title in ((True, "[QA Session] today"), (False, "保存失败"), (False, "mtw:保存失败")):
            with patch.object(api, "labels", return_value=catalog), patch.object(api, "issues", return_value=[]), \
                    patch.object(api, "cli", side_effect=[dict(issues=[], has_more=False), {"id": "i"}, None, None]) as cli:
                api.enqueue("p", qa, title, "details", scope="scope")
                args = cli.call_args_list[1].args
                expected = "mtw:[explore] today" if qa else "mtw:[bug] 保存失败"
                self.assertEqual(args[args.index("--title") + 1], expected)

    def test_only_verified_inactive_mtw_issues_are_backfilled_once(self):
        from native_contract import scope_digest
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", branch="dev")
            origins = dict(qa_origin_agent_ids=["qa", "teammate"], issue_origin_agent_ids=["issue"], test_origin_agent_ids=["test"])
            save(home / "native.json", dict(c, agents=[dict(agent_id="disp")], embedded=origins))
            def row(key, agent="qa", **changes):
                item = dict(id=key, title="标题", project_id="p", creator_type="agent", creator_id=agent,
                            metadata=dict(mtw_native_scope=scope_digest(c)),
                            labels=[dict(name="mtw:source:" + agent + "bot"), dict(name="mtw:type:bug")])
                return dict(item, **changes)
            opt = [dict(name="mtw:source:qabot"), dict(name="mtw:type:optimization")]
            rows = [row("qa"), row("test", "test"), row("issue", "issue"),
                    row("opt", title="mtw:加速", labels=opt),
                    row("refactor", title="mtw:[refactor] 重构", labels=opt),
                    row("feature", "issue", labels=[dict(name="mtw:source:issuebot"), dict(name="mtw:type:feature")]),
                    row("ci", "disp", title="[CI Repair] dev", labels=[dict(name="mtw:type:ci-repair")]),
                    row("user", creator_type="user"), row("unknown", creator_id="other"),
                    row("shared-qa", creator_id="teammate"),
                    row("wrong-role", creator_id="test"), row("wrong-project", project_id="x"),
                    row("wrong-scope", metadata={}), row("active"), row("done", title="mtw:[bug] 已有")]
            by_id = {x["id"]: x for x in rows}
            updates = []
            def api(_, action, key, *args):
                if _ == "agent" and action == "get":
                    return dict(id=key, owner_id="someone" if key == "teammate" else "o", workspace_id="w")
                if action == "list":
                    return dict(issues=rows, has_more=False)
                if action == "runs":
                    return ["run"] if key == "active" else []
                if action == "update":
                    expected = {"opt": "mtw:[opt] 加速", "refactor": "mtw:[opt] 重构",
                                "feature": "mtw:[feature] 标题", "ci": "mtw:[ci] dev"}
                    self.assertEqual(args, ("--title", expected.get(key, "mtw:[bug] 标题"), "--no-start"))
                    updates.append(key)
                    by_id[key]["title"] = args[1]
                return by_id[key].copy()
            with patch.object(r, "cli", side_effect=api):
                r.migrate_sessions(home, c)
                self.assertEqual(updates, [])
                r.migrate_sessions(home, c, True)
                r.migrate_sessions(home, c, True)
            self.assertEqual(updates, ["qa", "test", "issue", "opt", "refactor", "feature", "ci"])

    def test_all_automation_titles_have_prefix_and_accept_old_exact_ids(self):
        for lane, title in TITLES.items():
            self.assertTrue(title.startswith("mtw:"))
            self.assertIn("mtw-" + title[4:], known_titles(lane, "p"))

    def test_previous_automation_titles_remain_recognized(self):
        for lane, old in (
            ("scan", "Scanbot功能扫描自动化"),
            ("test", "Testbot测试"),
            ("test", "Testbot测试自动化"),
            ("ci", "CI失败修复自动化"),
            ("general_patrol", "Generalbot项目巡检"),
            ("general_daily", "Generalbot项目日报"),
            ("general_weekly", "Generalbot项目周报"),
            ("general_quality", "Generalbot质量审计"),
            ("general_commits", "Generalbot提交监听"),
            ("general_release", "Generalbot发版追踪"),
        ):
            with self.subTest(lane=lane):
                names = known_titles(lane, "p")
                self.assertIn("mtw:" + old, names)
                self.assertIn("mtw-" + old, names)
                self.assertEqual(old in names, lane == "scan" or lane.startswith("general_"))
        for old in ("Dispatchbot派发QA提单", "Dispatchbot派发QA"):
            names = known_titles("qa", "p")
            self.assertIn("mtw:" + old, names)
            self.assertIn("mtw-" + old, names)
            self.assertIn(old, names)

    def test_workflow_rename_keeps_id_and_can_resume_lost_response(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", repo_dir="repo")
            entry = dict(kind="workflow", id="wf", name="QA-Dev-Verify p", details=dict(restore="default"))
            save(home / "resources.json", dict(c, created=[entry]))
            row = dict(id="wf", owner_id="o", project_ids=["p"], name=entry["name"])
            def api(*args):
                if args[:2] == ("workflow", "list"):
                    return [row.copy()]
                self.assertEqual(args, ("workflow", "update", "wf", "--name", "mtw:QA-Dev-Verify p"))
                row["name"] = args[-1]
                raise RuntimeError("lost response")
            with patch.object(r, "cli", side_effect=api):
                r.migrate_resources(home, c)
                self.assertEqual(row["name"], entry["name"])
                with self.assertRaisesRegex(RuntimeError, "lost"):
                    r.migrate_resources(home, c, True)
                r.migrate_resources(home, c, True)
                r.migrate_resources(home, c, True)
            self.assertEqual(r.load(home / "resources.json")["created"][0]["name"], row["name"])
            self.assertFalse((home / "resource-prefix-pending.json").exists())

    def test_scope_change_is_rejected_before_remote_access(self):
        with tempfile.TemporaryDirectory() as d:
            save(Path(d) / "resources.json", dict(owner="other", created=[]))
            with patch.object(r, "cli") as api, self.assertRaises(ValueError):
                r.migrate_resources(d, dict(owner="me"), True)
            api.assert_not_called()

    def test_legacy_workflow_requires_confirmed_owner_before_rename(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", repo_dir="repo")
            entries = [
                dict(kind="autopilot", id="ap", name="Native dispatch p", details=dict(assignee_id="d")),
                dict(kind="workflow", id="wf", name="QA-Dev-Verify p", details=dict(restore="default")),
            ]
            save(home / "resources.json", dict(c, created=entries))
            row = dict(id="wf", project_ids=["p"], name="QA-Dev-Verify p")
            calls = []
            def api(*args):
                calls.append(args)
                if args[:2] == ("workflow", "list"):
                    return [row.copy()]
                self.assertEqual(args, ("workflow", "update", "wf", "--name", "mtw:QA-Dev-Verify p"))
                row["name"] = args[-1]
                return row.copy()
            with patch.object(r, "cli", side_effect=api):
                with self.assertRaisesRegex(ValueError, "ownership"):
                    r.migrate_resources(home, c, True)
                self.assertFalse(any(a[1] == "update" for a in calls))
                row["owner_id"] = "o"
                r.migrate_resources(home, c, True)
            self.assertFalse(any(a[0] == "autopilot" for a in calls))
            saved = r.load(home / "resources.json")["created"]
            self.assertEqual(saved[0]["name"], "Native dispatch p")
            self.assertEqual(saved[1]["name"], "mtw:QA-Dev-Verify p")

    def test_migrate_sessions_queries_include_closed(self):
        from native_contract import scope_digest
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            c = dict(owner="o", workspace="w", project="p", repository="r", repo_dir="repo", branch="dev")
            save(home / "native.json", dict(c, agents=[dict(agent_id="disp")]))
            item = dict(
                id="iss-1", project_id="p", creator_type="agent", creator_id="disp",
                title="[QA Session] 2026-12-18 login",
                metadata=dict(mtw_native_scope=scope_digest(c)),
                labels=[dict(name="mtw:type:qa-session")],
            )
            calls = []
            def api(*args):
                calls.append(args)
                if args[:2] == ("agent", "get"):
                    return dict(id="disp", owner_id="o", workspace_id="w")
                if args[:2] == ("issue", "list"):
                    self.assertIn("--include-closed", args)
                    return dict(issues=[item.copy()], has_more=False)
                if args[:2] == ("issue", "get"):
                    return item.copy()
                if args[:2] == ("issue", "runs"):
                    return []
                if args[:2] == ("issue", "update"):
                    item["title"] = args[args.index("--title") + 1]
                    return item.copy()
                raise AssertionError(args)
            with patch.object(r, "cli", side_effect=api):
                r.migrate_sessions(home, c, True)
            self.assertEqual(item["title"], "mtw:[qa] login")


if __name__ == "__main__":
    unittest.main()
