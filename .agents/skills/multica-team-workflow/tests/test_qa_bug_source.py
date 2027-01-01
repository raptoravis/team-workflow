import copy
import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
from native_contract import (FEATURE_LABEL, ISSUE_BUG_SOURCE_LABEL, QA_BUG_SOURCE_LABEL, QA_OPTIMIZATION_LABEL,
                             issuebot_source_valid, qa_bug_source_valid, qa_finding_source_valid, work_item_source_valid)
from setup_workflow import ROOT


class QaBugSource(unittest.TestCase):
    def setUp(self):
        self.issue = dict(project_id="p", creator_type="agent", creator_id="qa1",
                          labels=[dict(name="mtw:type:bug"), dict(name=QA_BUG_SOURCE_LABEL)],
                          metadata=dict(mtw_native_scope="scope"))

    def valid(self, issue):
        return qa_bug_source_valid(issue, {"qa1", "retired-qa"}, "scope", "p")

    def test_real_qa_source_requires_label_and_scope(self):
        self.assertTrue(self.valid(self.issue))
        for name in ("type:bug", "source:qabot"):
            unscoped = copy.deepcopy(self.issue)
            for label in unscoped["labels"]:
                if label["name"] == "mtw:" + name:
                    label["name"] = name
            self.assertFalse(self.valid(unscoped))
        self.assertTrue(self.valid(dict(self.issue, creator_id="retired-qa")))
        mixed = self.issue["labels"] + [dict(name="mtw:type:ci-repair")]
        self.assertFalse(self.valid(dict(self.issue, labels=mixed)))
        optimization = self.issue["labels"] + [dict(name="mtw:type:optimization")]
        self.assertFalse(self.valid(dict(self.issue, labels=optimization)))
        for labels in ([dict(name="mtw:type:bug")], [dict(name=QA_BUG_SOURCE_LABEL)], []):
            with self.subTest(labels=labels):
                self.assertFalse(self.valid(dict(self.issue, labels=labels)))

    def test_manual_or_other_agent_labels_do_not_grant_entry(self):
        for changes in ({"creator_type":"member"}, {"creator_id":"dev1"}, {"creator_id":None},
                        {"creator_type":None}, {"project_id":"another-project"}):
            with self.subTest(changes=changes):
                self.assertFalse(self.valid(dict(self.issue, **changes)))

    def test_partial_publication_and_label_removal_are_rejected(self):
        for metadata in ({}, {"mtw_native_scope":"wrong"}, "invalid"):
            with self.subTest(metadata=metadata):
                self.assertFalse(self.valid(dict(self.issue, metadata=metadata)))
        changed = copy.deepcopy(self.issue)
        changed["labels"].append(dict(name="mtw:type:qa-session"))
        self.assertFalse(self.valid(changed))
        changed["labels"] = "mtw:type:bug mtw:source:qabot"
        self.assertFalse(self.valid(changed))

    def test_issuebot_origin_accepts_bug_feature_and_optimization_with_strict_pairing(self):
        qa_ids = {"qa1", "retired-qa"}
        issue_ids = {"issue1", "retired-issue"}
        for kind in ("mtw:type:bug", FEATURE_LABEL, QA_OPTIMIZATION_LABEL):
            with self.subTest(kind=kind):
                item = dict(project_id="p", creator_type="agent", creator_id="issue1",
                            labels=[dict(name=kind), dict(name=ISSUE_BUG_SOURCE_LABEL)],
                            metadata=dict(mtw_native_scope="scope"))
                self.assertTrue(issuebot_source_valid(item, issue_ids, "scope", "p"))
                self.assertTrue(work_item_source_valid(item, qa_ids, issue_ids, "scope", "p"))
                self.assertFalse(qa_finding_source_valid(item, qa_ids, "scope", "p"))
                self.assertTrue(issuebot_source_valid(dict(item, creator_id="retired-issue"), issue_ids, "scope", "p"))
        # Cross-role pairing, dual source labels, and QAbot filing features are all rejected.
        bad_cases = [
            dict(project_id="p", creator_type="agent", creator_id="issue1",
                 labels=[dict(name="mtw:type:bug"), dict(name=QA_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="scope")),
            dict(project_id="p", creator_type="agent", creator_id="qa1",
                 labels=[dict(name="mtw:type:bug"), dict(name=ISSUE_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="scope")),
            dict(project_id="p", creator_type="agent", creator_id="qa1",
                 labels=[dict(name=FEATURE_LABEL), dict(name=QA_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="scope")),
            dict(project_id="p", creator_type="agent", creator_id="issue1",
                 labels=[dict(name="mtw:type:bug"), dict(name=ISSUE_BUG_SOURCE_LABEL), dict(name=QA_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="scope")),
            dict(project_id="p", creator_type="agent", creator_id="issue1",
                 labels=[dict(name="mtw:type:bug"), dict(name=FEATURE_LABEL), dict(name=ISSUE_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="scope")),
            dict(project_id="p", creator_type="member", creator_id="issue1",
                 labels=[dict(name="mtw:type:bug"), dict(name=ISSUE_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="scope")),
            dict(project_id="p", creator_type="agent", creator_id="issue1",
                 labels=[dict(name="mtw:type:bug"), dict(name=ISSUE_BUG_SOURCE_LABEL)],
                 metadata=dict(mtw_native_scope="wrong")),
            dict(project_id="p", creator_type="agent", creator_id="issue1",
                 labels=[dict(name="mtw:type:bug"), dict(name=ISSUE_BUG_SOURCE_LABEL), dict(name="mtw:type:ci-repair")],
                 metadata=dict(mtw_native_scope="scope")),
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                self.assertFalse(work_item_source_valid(bad, qa_ids, issue_ids, "scope", "p"))

    def test_qa_reads_current_deployed_head_without_mutating_checkout(self):
        qa = instructions.template("multica-qabot-runner")
        self.assertIn("MTW_NATIVE_QA_READ_ONLY 1", qa.splitlines())
        self.assertIn("git ls-remote --exit-code origin refs/heads/__BRANCH__", qa)
        self.assertIn("核对项目验证指南指定的部署版本", qa)
        self.assertIn("重新复现和取证", qa)
        self.assertIn("所有仓库之外", qa)
        self.assertIn("发布新 Bug 或追加证据前", qa)
        self.assertNotIn("fetch 目标分支后检出", qa)
        for required in (".mtw/features/index.json", ".mtw/features/__NATIVE_SCOPE__.json",
                         ".mtw/features/__NATIVE_SCOPE__/", "读取失败或校验不通过时不得回退", "git show <测试SHA>", "gh api",
                         "MTW_NATIVE_QA_FEATURE_DIRS 1",
                         ":(exclude).mtw/features/**", "优先验证", "继续常规关键路径探索"):
            self.assertIn(required, qa)

    def test_native_instructions_enforce_publication_and_execution_gates(self):
        qa=instructions.template("multica-qabot-runner")
        dispatch=instructions.template("multica-dispatchbot-coordinator")
        explore=instructions.template("multica-explorebot-coordinator")
        self.assertIn("MTW_NATIVE_UNIFIED_INTAKE 1", qa)
        self.assertIn("intake_handoff.py", qa)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", dispatch)
        self.assertIn("native_dispatch.py", dispatch)
        self.assertIn("MTW_NATIVE_EXPLOREBOT 1", explore)
        self.assertIn("native_dispatch.py", explore)
        for marker in ("mtw_native_wait=deploy", "TICKET:awaiting_deploy", "工单描述中的 HEAD SHA 仅为派单时快照"):
            self.assertIn(marker, qa)

    def test_qa_session_self_close_contract_is_scoped_ordered_and_fallback_safe(self):
        from unittest.mock import patch
        import dispatch_runtime as runtime

        qa = instructions.template("multica-qabot-runner")
        self.assertNotIn("multica issue status", qa)
        self.assertNotIn("issue metadata set", qa)
        for confirm in (False, True):
            events = []
            item = dict(status="in_progress", metadata=dict(mtw_ticket="t", mtw_submit_comment="t:done"))

            def api(*args):
                self.assertEqual(args, ("issue", "status", "i", "done", "--no-start"))
                events.append("status")
                if confirm:
                    item["status"] = "done"

            def write(cli, iid, key, value):
                self.assertEqual(iid, "i")
                events.append((key, value))
                item["metadata"][key] = value
                return item

            claim = item, item["metadata"], {"state": "assigned"}, None, "run"
            with patch.object(runtime, "verify_worker_claim", return_value=claim), \
                    patch.object(runtime, "_set_and_verify_meta", side_effect=write):
                if confirm:
                    self.assertTrue(runtime.worker_submit(api, "i", "t", "qa", "qa1", "done")["closed"])
                else:
                    with self.assertRaisesRegex(ValueError, "status read-back"):
                        runtime.worker_submit(api, "i", "t", "qa", "qa1", "done")
            self.assertEqual(events, [("mtw_result", "t:done"), "status"] +
                             ([("mtw_consumed", "t")] if confirm else []))
