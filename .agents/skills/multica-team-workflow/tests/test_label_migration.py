import json
import sys
import tempfile
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from label_migration import migrate_labels
from native_contract import POLICY, WORKFLOW_LABELS, scope_digest, transition


class LabelMigration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.path = self.home / "resources.json"
        self.cfg = dict(workspace="ws", project="p", repository="repo", repo_dir="dir", owner="me", branch="dev")
        self.records = [dict(kind="label", id="a", name="type:bug"), dict(kind="label", id="b", name="source:qabot"),
                        dict(kind="workflow", id="w", name="original")]
        self.path.write_text(json.dumps(dict(self.cfg, created=self.records)), encoding="utf-8")
        self.catalog = {"a": "type:bug", "b": "source:qabot", "external": "ai-fix"}
        self.plan = {"a": ("type:bug", "mtw:type:bug"), "b": ("source:qabot", "mtw:source:qabot")}
        self.issue = dict(id="i", project_id="p", metadata=dict(mtw_native_scope=scope_digest(self.cfg)),
                          labels=[dict(id=k) for k in self.catalog])
        self.updates = []

    def api(self, *args):
        if args == ("label", "list"):
            return [dict(id=k, name=v, usage_count=1) for k, v in self.catalog.items()]
        if args[:2] == ("issue", "list"):
            self.assertIn("--include-closed", args)
            return dict(issues=[self.issue], has_more=False)
        self.assertEqual(args[:2], ("label", "update"))
        self.assertEqual(args[3], "--name")
        self.updates.append(args[2])
        self.catalog[args[2]] = args[4]

    def test_foreign_creator_blocks_legacy_label_rename(self):
        def api(*args):
            rows = self.api(*args)
            if args[:2] == ("label", "list"):
                rows[0]["created_by_id"] = "someone-else"
            return rows
        for expected in (None, self.plan):
            with self.assertRaisesRegex(ValueError, "创建人"):
                migrate_labels(self.home, self.cfg, api, expected_plan=expected)
        self.assertFalse(self.updates)

    def test_exact_catalog_and_result_protocol(self):
        names = {"source:qabot", "source:issuebot", "source:testbot", "source:verifybot",
                 "type:bug", "type:feature", "type:optimization", "type:testcase", "type:catalog",
                 "type:ci-repair", "type:explore", "type:dispatch-control", "type:pr",
                 "intake:pending", "review:pending", "verify:stage-1", "verify:stage-2", "verify:deliver", "verify:ci", "merge:pending", "need-human",
                 "quota-retry", "regression", "route:creator", *(f"attempt:{i}" for i in range(4))}
        self.assertEqual(WORKFLOW_LABELS, {"mtw:" + name for name in names})
        self.assertEqual(POLICY["managed_labels"], sorted(WORKFLOW_LABELS))
        self.assertEqual(transition("verify", "regression", stage="mtw:verify:stage-2")["add"], "mtw:regression")
        self.assertTrue(set(POLICY["stage_roles"]) <= WORKFLOW_LABELS)
        for rule in POLICY["transitions"].values():
            for name in [rule.get("stage"), rule.get("add"), *rule.get("requires", [])]:
                if name:
                    self.assertIn(name, WORKFLOW_LABELS)

    def test_preview_resume_after_lost_response_and_repeat(self):
        original = self.path.read_bytes()
        preview = migrate_labels(self.home, self.cfg, self.api)
        self.assertEqual(preview, self.plan)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.updates)
        self.catalog["a"] = "mtw:type:bug"
        migrate_labels(self.home, self.cfg, self.api, expected_plan=preview)
        self.assertEqual(self.updates, ["b"])
        self.assertEqual(self.catalog["external"], "ai-fix")
        rows = json.loads(self.path.read_bytes())["created"]
        self.assertEqual(rows[2], self.records[2])
        self.assertEqual([(r["id"], r["name"]) for r in rows[:2]], [("a", "mtw:type:bug"), ("b", "mtw:source:qabot")])
        self.assertFalse(migrate_labels(self.home, self.cfg, self.api, expected_plan={}))
        self.assertEqual(self.updates, ["b"])

    def test_apply_requires_same_ids_names_and_membership_as_preview(self):
        preview = migrate_labels(self.home, self.cfg, self.api)
        for records in (
            [dict(self.records[0], id="replacement"), *self.records[1:]],
            [dict(self.records[0], name="attempt:1"), *self.records[1:]],
            self.records[1:], [], [*self.records, dict(kind="label", id="c", name="attempt:0")],
        ):
            self.path.write_text(json.dumps(dict(self.cfg, created=records)), encoding="utf-8")
            with self.subTest(records=records), self.assertRaisesRegex(ValueError, "预览后"):
                migrate_labels(self.home, self.cfg, self.api, expected_plan=preview)
        with self.assertRaisesRegex(ValueError, "预览后"):
            migrate_labels(self.home, self.cfg, self.api, expected_plan={})
        self.assertFalse(self.updates)

    def test_conflict_or_repurposed_id_aborts_entire_batch(self):
        for name in ("mtw:source:qabot", "MTW:SOURCE:QABOT"):
            self.catalog["other"] = name
            with self.assertRaises(ValueError):
                migrate_labels(self.home, self.cfg, self.api, expected_plan=self.plan)
        del self.catalog["other"]
        self.catalog["b"] = "someone-else"
        with self.assertRaises(ValueError):
            migrate_labels(self.home, self.cfg, self.api, expected_plan=self.plan)
        self.assertFalse(self.updates)

    def test_untracked_old_install_or_incomplete_usage_is_not_adopted(self):
        self.issue["labels"] = [{"id": "a"}]
        with self.assertRaisesRegex(ValueError, "使用范围"):
            migrate_labels(self.home, self.cfg, self.api, expected_plan=self.plan)
        self.path.write_text(json.dumps(dict(self.cfg, created=[])), encoding="utf-8")
        (self.home / "native.json").write_text(
            json.dumps(dict(embedded=dict(qa_bug_source_label="source:qabot"))), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "标签账本"):
            migrate_labels(self.home, self.cfg, self.api, expected_plan={})
        self.assertFalse(self.updates)

    def test_changed_attachments_with_same_count_do_not_update_ledger(self):
        original = self.path.read_bytes()
        def changed(*args):
            if args[:2] == ("issue", "list") and self.updates:
                self.issue["id"] = "replacement"
            return self.api(*args)
        with self.assertRaisesRegex(ValueError, "关联发生变化"):
            migrate_labels(self.home, self.cfg, changed, expected_plan=self.plan)
        self.assertEqual(self.path.read_bytes(), original)

    def test_shared_or_unfinished_issues_do_not_migrate(self):
        for field, value in (("mtw_native_scope", "other"), ("mtw_ticket", "active"), ("mtw_native_handoff", "pending")):
            self.issue["metadata"] = dict(mtw_native_scope=scope_digest(self.cfg))
            self.issue["metadata"][field] = value
            with self.assertRaises(ValueError):
                migrate_labels(self.home, self.cfg, self.api, expected_plan=self.plan)
        self.issue.update(project_id="other", metadata=dict(mtw_native_scope=scope_digest(self.cfg)))
        with self.assertRaises(ValueError):
            migrate_labels(self.home, self.cfg, self.api, expected_plan=self.plan)
        self.assertFalse(self.updates)
