import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import native_contract as contract

HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def issue(*, labels=None, creator_type="member", creator_id="lead", scope="s", project="p",
          description=None, blocked_count=0):
    return {
        "project_id": project,
        "creator_type": creator_type,
        "creator_id": creator_id,
        "metadata": {"mtw_native_scope": scope},
        "labels": [{"name": name} for name in (labels or ["mtw:type:pr"])],
        "description": description if description is not None
        else f"MTW_PR_REQUEST raptoravis/dokiworlds#906 dev {HEAD} nonce1",
        "blocked_count": blocked_count,
    }


KW = dict(tech_lead_id="lead", scope="s", project="p",
          repository="raptoravis/dokiworlds", branch="dev")


class PrMergeRequest(unittest.TestCase):
    def test_accepts_tech_lead_pr_request(self):
        self.assertIs(contract.pr_merge_request_valid(issue(), **KW), True)
        self.assertIs(
            contract.pr_merge_request_valid(
                issue(), **{**KW, "repository": "github.com/raptoravis/dokiworlds"}
            ),
            True,
        )

    def test_rejects_non_lead_or_agent_creator(self):
        self.assertFalse(contract.pr_merge_request_valid(issue(creator_id="member"), **KW))
        self.assertFalse(contract.pr_merge_request_valid(issue(creator_type="agent", creator_id="bot"), **KW))

    def test_rejects_wrong_scope_repo_or_base(self):
        self.assertFalse(contract.pr_merge_request_valid(issue(scope="other"), **KW))
        self.assertFalse(contract.pr_merge_request_valid(
            issue(description="MTW_PR_REQUEST other/repo#906 dev " + HEAD + " n"), **KW))
        self.assertFalse(contract.pr_merge_request_valid(
            issue(description="MTW_PR_REQUEST raptoravis/dokiworlds#906 main " + HEAD + " n"), **KW))

    def test_rejects_malformed_or_non_hex_head(self):
        self.assertFalse(contract.pr_merge_request_valid(
            issue(description=f"MTW_PR_REQUEST raptoravis/dokiworlds#906 dev {'g' * 40} n"), **KW))
        self.assertFalse(contract.pr_merge_request_valid(
            issue(description=f"MTW_PR_REQUEST raptoravis/dokiworlds#906 dev {'0' * 40} n"), **KW))
        self.assertFalse(contract.pr_merge_request_valid(issue(description="no marker"), **KW))

    def test_rejects_mixed_or_missing_type_source(self):
        self.assertFalse(contract.pr_merge_request_valid(
            issue(labels=["mtw:type:pr", "mtw:type:bug"]), **KW))
        self.assertFalse(contract.pr_merge_request_valid(
            issue(labels=["mtw:type:pr", "mtw:source:qabot"]), **KW))
        self.assertFalse(contract.pr_merge_request_valid(issue(labels=["mtw:type:bug"]), **KW))

    def test_rejects_blocked_or_need_human(self):
        self.assertFalse(contract.pr_merge_request_valid(issue(blocked_count=1), **KW))
        self.assertFalse(contract.pr_merge_request_valid(
            issue(labels=["mtw:type:pr", "mtw:need-human"]), **KW))

    def test_merge_transitions(self):
        merged = contract.transition("verify", "merged", stage=contract.PR_MERGE_STAGE, pr_state="MERGED")
        self.assertEqual(merged["status"], "done")
        self.assertEqual(merged["evidence"], "merged")
        self.assertEqual(contract.transition("verify", "outdated", stage=contract.PR_MERGE_STAGE)["status"], "todo")
        self.assertTrue(contract.transition("verify", "reject", stage=contract.PR_MERGE_STAGE)["failure"])
        self.assertEqual(
            contract.transition("verify", "awaiting_ci", stage=contract.PR_MERGE_STAGE, pr_state="OPEN")["action"],
            "wait",
        )
        self.assertEqual(
            contract.transition("verify", "awaiting_merge", stage=contract.PR_MERGE_STAGE, pr_state="OPEN")["action"],
            "wait",
        )
        # The merge table must not leak into CI tickets.
        self.assertEqual(
            contract.transition("verify", "merged", stage="mtw:verify:ci", pr_state="MERGED")["action"],
            "human",
        )

    def test_parse_pr_request(self):
        self.assertEqual(contract.parse_pr_request(f"MTW_PR_REQUEST o/r#7 main {HEAD} n")["number"], "7")
        self.assertIsNone(contract.parse_pr_request("MTW_PR_REQUEST o/r#7 main short n"))
        self.assertIsNone(contract.parse_pr_request(
            f"MTW_PR_REQUEST o/r#7 main {HEAD} n1\nMTW_PR_REQUEST o/r#8 main {OTHER_HEAD} n2"
        ))
        self.assertIsNone(contract.parse_pr_request(None))

    def test_work_item_source_validators_reject_pr_merge_label(self):
        qa_bug = dict(
            project_id="p", creator_type="agent", creator_id="qa",
            metadata=dict(mtw_native_scope="s"),
            labels=[dict(name="mtw:type:bug"), dict(name=contract.QA_BUG_SOURCE_LABEL), dict(name=contract.PR_MERGE_LABEL)],
        )
        issuebot_feat = dict(
            project_id="p", creator_type="agent", creator_id="ib",
            metadata=dict(mtw_native_scope="s"),
            labels=[dict(name=contract.FEATURE_LABEL), dict(name=contract.ISSUE_BUG_SOURCE_LABEL), dict(name=contract.PR_MERGE_LABEL)],
        )
        self.assertFalse(contract.qa_bug_source_valid(qa_bug, {"qa"}, "s", "p"))
        self.assertFalse(contract.qa_finding_source_valid(qa_bug, {"qa"}, "s", "p"))
        self.assertFalse(contract.issuebot_source_valid(issuebot_feat, {"ib"}, "s", "p"))
        self.assertFalse(contract.work_item_source_valid(qa_bug, {"qa"}, {"ib"}, "s", "p"))
        self.assertFalse(contract.work_item_source_valid(issuebot_feat, {"qa"}, {"ib"}, "s", "p"))

    def test_conflicting_grants_fail_closed(self):
        for lines in (["MTW_VERIFY_MERGE allow", "MTW_VERIFY_MERGE deny"],
                      ["MTW_VERIFY_MERGE allow"] * 2):
            with self.assertRaises(ValueError):
                contract.verify_merge_grant(lines)


if __name__ == "__main__":
    unittest.main()
