import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import issue_views as views
from resources import save


class IssueViews(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        self.config = dict(workspace="w", project="p", owner="o", repository="r", repo_dir="repo")

    def test_preview_does_not_write_or_create(self):
        with patch.object(views, "cli", return_value=[]) as api:
            views.ensure_issue_views(self.home, self.config)
        self.assertFalse(list(self.home.iterdir()))
        self.assertTrue(all(call.args[:2] in [("view", "list"), ("label", "list")] for call in api.call_args_list))

    def test_untracked_same_name_is_not_adopted(self):
        def api(*args):
            return [dict(name="mtw:业务看板", scope_id="p")] if args[0] == "view" else []
        with patch.object(views, "cli", side_effect=api), self.assertRaisesRegex(ValueError, "exact ID"):
            views.ensure_issue_views(self.home, self.config)

    def test_create_filters_and_repeat_without_duplicates(self):
        remote = []
        labels = [{"name": n, "id": str(i)} for i, n in enumerate(["mtw:type:explore", "mtw:type:dispatch-control"])]
        def api(*args):
            if args[:2] == ("label", "list"):
                return labels
            if args[:2] == ("view", "list"):
                return remote
            if args[:2] == ("view", "get"):
                return next(v for v in remote if v["id"] == args[2])
            self.assertEqual(args[:2], ("view", "create"))
            ids = [args[i+1] for i, x in enumerate(args) if x == "--label"]
            query = dict(labelFilters=ids) if ids else {}
            if "--negate" in args:
                query["negatedFilters"] = ["label"]
            view = dict(id=str(len(remote)), name=args[args.index("--name")+1], workspace_id="w", owner_id="o", scope_type="project", scope_id="p", visibility="workspace", query=query)
            remote.append(view)
            return view
        with patch.object(views, "cli", side_effect=api):
            views.ensure_issue_views(self.home, self.config, True)
            views.ensure_issue_views(self.home, self.config, True)
        self.assertEqual(len(remote), 3)
        self.assertEqual({v["name"]: v["query"] for v in remote}, {
            "mtw:业务看板": {"labelFilters": ["0", "1"], "negatedFilters": ["label"]},
            "mtw:内部调度记录": {"labelFilters": ["0", "1"]},
            "mtw:全部": {},
        })
        remote[0]["owner_id"] = "someone_else"
        with patch.object(views, "cli", side_effect=api), self.assertRaisesRegex(ValueError, "identity"):
            views.ensure_issue_views(self.home, self.config)

    def test_all_internal_types_are_filtered_without_hiding_business_work(self):
        from native_contract import WORKFLOW_LABELS, CI_REPAIR_LABEL
        internal = set(views.VIEW_LABELS["mtw:业务看板"])
        self.assertEqual(internal, set(views.VIEW_LABELS["mtw:内部调度记录"]))
        self.assertTrue(internal <= WORKFLOW_LABELS)
        self.assertFalse(internal & {"mtw:type:bug", CI_REPAIR_LABEL, "mtw:need-human", "mtw:review:pending"})

    def test_exact_id_rename_resumes_after_lost_response(self):
        entry = dict(kind="issue_view", id="v", name="业务看板", details=dict(query={"labelFilters": ["qa"], "negatedFilters": ["label"]}))
        save(self.home / "resources.json", dict(created=[entry]))
        remote = dict(id="v", name=entry["name"], workspace_id="w", owner_id="o", scope_type="project", scope_id="p", visibility="workspace", query=entry["details"]["query"], display={"viewMode": "table"})
        def api(*args):
            if args[:2] == ("view", "update"):
                remote["name"] = args[-1]
                raise RuntimeError("response lost")
            return remote.copy()
        with patch.object(views, "cli", side_effect=api), self.assertRaisesRegex(RuntimeError, "lost"):
            views.rename_view(self.home, self.config, entry, "mtw:业务看板", True, [])
        with patch.object(views, "cli", side_effect=api) as client:
            views.rename_view(self.home, self.config, entry, "mtw:业务看板", True, [])
        self.assertFalse(any(c.args[:2] == ("view", "update") for c in client.call_args_list))
        self.assertEqual(views.load(self.home / "resources.json")["created"][0]["name"], "mtw:业务看板")
        self.assertEqual(remote["display"], {"viewMode": "table"})
        self.assertFalse((self.home / "issue-view-rename.json").exists())

    def test_retire_only_tracked_qa_view_without_touching_issues(self):
        entry = dict(kind="issue_view", id="qa-view", name="mtw:QA 探索", details=dict(query={"labelFilters": ["qa"]}))
        save(self.home / "resources.json", dict(self.config, created=[entry]))
        remote = [dict(id="qa-view", name=entry["name"], workspace_id="w", owner_id="o", scope_type="project", scope_id="p", visibility="workspace", query=entry["details"]["query"])]
        def api(*args):
            if args[:2] == ("label", "list"):
                return []
            self.assertEqual(args[0], "view")
            if args[1] == "list":
                return remote[:]
            if args[1] == "get":
                return remote[0]
            self.assertEqual(args, ("view", "delete", "qa-view"))
            remote.clear()
        with patch.object(views, "VIEW_LABELS", {}), patch.object(views, "cli", side_effect=api):
            views.ensure_issue_views(self.home, self.config, False)
            self.assertEqual(len(remote), 1)
            views.ensure_issue_views(self.home, self.config, True)
            views.ensure_issue_views(self.home, self.config, True)
        self.assertEqual(views.load(self.home / "resources.json")["created"], [])

    def test_ignores_non_issue_labels_and_rejects_duplicate_issue_labels(self):
        remote = []
        dup_labels = [
            dict(name="mtw:type:explore", id="0", resource_type="issue"),
            dict(name="mtw:type:explore", id="dup", resource_type="issue"),
            dict(name="mtw:type:dispatch-control", id="1", resource_type="issue"),
        ]
        def api_dup(*args):
            return dup_labels if args[:2] == ("label", "list") else remote
        with patch.object(views, "cli", side_effect=api_dup), self.assertRaisesRegex(ValueError, "Ambiguous"):
            views.ensure_issue_views(self.home, self.config, True)
        non_issue = [
            dict(name="mtw:type:explore", id="wrong", resource_type="project"),
            dict(name="mtw:type:explore", id="0", resource_type="issue"),
            dict(name="mtw:type:dispatch-control", id="1", resource_type="issue"),
        ]
        def api_filtered(*args):
            if args[:2] == ("label", "list"):
                return non_issue
            if args[:2] == ("view", "list"):
                return remote
            if args[:2] == ("view", "get"):
                return next(v for v in remote if v["id"] == args[2])
            ids = [args[i + 1] for i, x in enumerate(args) if x == "--label"]
            query = dict(labelFilters=ids) if ids else {}
            if "--negate" in args:
                query["negatedFilters"] = ["label"]
            view = dict(id=str(len(remote)), name=args[args.index("--name") + 1], workspace_id="w", owner_id="o",
                        scope_type="project", scope_id="p", visibility="workspace", query=query)
            remote.append(view)
            return view
        with patch.object(views, "cli", side_effect=api_filtered):
            views.ensure_issue_views(self.home, self.config, True)
        self.assertEqual(remote[0]["query"]["labelFilters"], ["0", "1"])

    def test_non_force_upgrade_updates_view_filters_and_preserves_in_use_legacy_qa_label(self):
        import provision

        old_entries = [
            dict(
                kind="issue_view",
                id="v0",
                name="mtw:业务看板",
                details=dict(query={"labelFilters": ["qa-old", "1"], "negatedFilters": ["label"]}),
            ),
            dict(
                kind="issue_view",
                id="v1",
                name="mtw:内部调度记录",
                details=dict(query={"labelFilters": ["qa-old", "1"]}),
            ),
            dict(kind="label", id="qa-old", name="mtw:type:qa-session"),
            dict(kind="label", id="unused-old", name="mtw:obsolete-unused"),
        ]
        save(self.home / "resources.json", dict(self.config, created=old_entries))
        remote = [
            dict(
                id="v0", name="mtw:业务看板", workspace_id="w", owner_id="o",
                scope_type="project", scope_id="p", visibility="workspace",
                query={"labelFilters": ["qa-old", "1"], "negatedFilters": ["label"]},
            ),
            dict(
                id="v1", name="mtw:内部调度记录", workspace_id="w", owner_id="o",
                scope_type="project", scope_id="p", visibility="workspace",
                query={"labelFilters": ["qa-old", "1"]},
            ),
        ]
        label_rows = [
            dict(name="mtw:type:qa-session", id="qa-old", resource_type="issue", usage_count=4),
            dict(name="mtw:obsolete-unused", id="unused-old", resource_type="issue", usage_count=0),
            dict(name="mtw:type:dispatch-control", id="1", resource_type="issue", usage_count=1),
        ]
        deleted_labels = []

        def api(*args):
            if args[:2] == ("label", "list"):
                return list(label_rows)
            if args[:2] == ("label", "delete"):
                deleted_labels.append(args[2])
                label_rows[:] = [r for r in label_rows if r["id"] != args[2]]
                return {}
            if args[:2] == ("view", "list"):
                return list(remote)
            if args[:2] == ("view", "get"):
                return dict(next(v for v in remote if v["id"] == args[2]))
            if args[:2] == ("view", "create"):
                self.assertEqual(args, ("view", "create", "--name", "mtw:全部", "--project", "p",
                                        "--visibility", "workspace", "--view-mode", "board"))
                remote.append(dict(id="v2", name="mtw:全部", workspace_id="w", owner_id="o",
                                   scope_type="project", scope_id="p", visibility="workspace", query={}))
                return dict(remote[-1])
            if args[:2] == ("view", "update"):
                vid = args[2]
                target = next(v for v in remote if v["id"] == vid)
                ids = [args[i + 1] for i, x in enumerate(args) if x == "--label"]
                q = {"labelFilters": ids}
                if "--negate" in args:
                    q["negatedFilters"] = ["label"]
                target["query"] = q
                return dict(target)
            raise AssertionError(args)

        # Preview before mtw:type:explore label is created must not crash on non-force upgrade
        with patch.object(views, "cli", side_effect=api):
            views.ensure_issue_views(self.home, self.config, apply=False, force=False)

        # Add mtw:type:explore and run non-force apply: views update and include in-use mtw:type:qa-session
        label_rows.insert(0, dict(name="mtw:type:explore", id="0", resource_type="issue", usage_count=2))
        with patch.object(views, "cli", side_effect=api):
            views.ensure_issue_views(self.home, self.config, apply=True, force=False)

        self.assertEqual(remote[0]["query"], {"labelFilters": ["0", "1", "qa-old"], "negatedFilters": ["label"]})
        self.assertEqual(remote[1]["query"], {"labelFilters": ["0", "1", "qa-old"]})
        self.assertEqual(remote[2]["query"], {})
        created = views.load(self.home / "resources.json")["created"]
        self.assertIn(dict(kind="issue_view", id="v2", name="mtw:全部", details=dict(query={})), created)

        # Verify provision.team(--force) preserves mtw:type:qa-session when usage_count > 0, but deletes unused extra label
        for idx, wf_name in enumerate(sorted(provision.LABELS)):
            if not any(r["name"] == wf_name for r in label_rows):
                label_rows.append(dict(name=wf_name, id=f"wf-{idx}", resource_type="issue", usage_count=0))
        from setup_workflow import WORKFLOW_VERSION, scope_marker
        team_cfg = dict(
            self.config,
            tech_lead="lead",
            branch="main",
            workflow_version=WORKFLOW_VERSION,
            qa=["a-qa"],
            dev=["a-dev"],
            review=["a-review"],
            verify=["a-verify"],
        )
        fake_agents = []
        for r in ("qa", "dev", "review", "verify"):
            aname = f"mtw:{'QA' if r == 'qa' else r.capitalize()}-me-pc-cd"
            fake_agents.append(dict(
                id=f"a-{r}",
                name=aname,
                owner_id="o",
                permission_mode="private",
                max_concurrent_tasks=1,
                instructions=scope_marker(team_cfg, aname, r),
            ))

        def prov_api(*args):
            if args == ("workspace", "member", "list"):
                return [dict(user_id="o", role="admin"), dict(user_id="lead", role="member")]
            return api(*args)

        with patch.object(provision, "cli", side_effect=prov_api), \
                patch.object(provision, "labels", side_effect=lambda: {r["name"]: r["id"] for r in label_rows}), \
                patch.object(provision, "workflow"), \
                patch("workflow_admin.check_project"):
            provision.team(team_cfg, True, caller="o", agents=fake_agents, force=True, home=self.home)

        self.assertEqual(deleted_labels, ["unused-old"])
        self.assertTrue(any(r["id"] == "qa-old" for r in label_rows))


if __name__ == "__main__":
    unittest.main()
