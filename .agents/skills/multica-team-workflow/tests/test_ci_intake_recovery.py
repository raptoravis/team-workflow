"""Recover a created CI repair after the platform trims a CRLF's final LF."""
import copy
import json
import unittest

import env_isolation  # noqa: F401
import native_dispatch as nd
import test_native_dispatch as fx


class CIIntakeRecovery(unittest.TestCase):
    def fixture(self, ending, known=True):
        config = fx.make_config()
        io = fx.FakeIO(config)
        body = f"MTW_BRANCH_CI {config['native_scope']} {fx.SHA_TIP} nonce-ci-1\n\nCI failure"
        item = io.add_issue(
            "ci-partial", creator_id=config["dispatcher_agent"],
            title=nd.multica_api.issue_title(f"dev {fx.SHA_TIP[:12]}", "ci"),
            description=body.replace("\n", "\r\n") + ending)
        rec = dict(nonce="nonce-ci-1", since=1700000000, sha=fx.SHA_TIP,
                   failures=[dict(workflow_id=10, run_id=55, attempt=1, job_id=1)],
                   issue_id=item["id"] if known else None, document=nd._evidence_digest(body),
                   ci_autopilot_id="ap-dev", dispatch_run_id="original-dispatch")
        io.issues["ctrl-1"]["metadata"]["mtw_native_ci_intake"] = json.dumps(rec)
        d = nd.NativeDispatcher(config, mode="dev", io=io)
        d._verify_control()
        d._discover_autopilots()
        return d, io, item

    def test_terminal_line_endings_recover_known_and_lost_create_responses(self):
        for ending in ("", "\n", "\r\n", "\r", "\r\n\r"):
            for known in (False, True):
                with self.subTest(ending=repr(ending), known=known):
                    d, io, item = self.fixture(ending, known)
                    description = item["description"]
                    self.assertEqual(d._recover_pending_ci_intake(), item["id"])
                    self.assertNotIn("mtw_native_ci_intake", io.issues["ctrl-1"]["metadata"])
                    self.assertEqual(item["metadata"]["mtw_native_scope"], io.scope)
                    self.assertEqual(nd.issue_labels(item), {"mtw:type:ci-repair", "mtw:attempt:0"})
                    origin = json.loads(item["metadata"]["mtw_ci_origin"])
                    self.assertEqual(origin["dispatch_run_id"], "original-dispatch")
                    self.assertEqual(item["description"], description)
                    self.assertEqual(item["status"], "todo")
                    self.assertIsNone(item["assignee_id"])
                    self.assertFalse(io.runs[item["id"]])
                    self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
                    self.assertIsNone(d._recover_pending_ci_intake())

    def test_partial_registration_resumes_without_recreating_or_rewriting_body(self):
        d, io, item = self.fixture("\r")
        item["metadata"]["mtw_native_scope"] = io.scope
        item["labels"] = [dict(id="lbl-mtw:attempt:0", name="mtw:attempt:0")]
        self.assertEqual(d._recover_pending_ci_intake(), item["id"])
        self.assertEqual(nd.issue_labels(item), {"mtw:type:ci-repair", "mtw:attempt:0"})
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_content_identity_and_execution_mismatches_keep_creation_fenced(self):
        for change in ("body", "trailing_space", "marker", "title", "creator", "metadata", "status", "run"):
            with self.subTest(change=change):
                d, io, item = self.fixture("\r")
                if change == "body":
                    item["description"] = item["description"].replace("CI failure", "changed failure")
                elif change == "trailing_space":
                    item["description"] = item["description"].rstrip("\r") + " \r"
                elif change == "marker":
                    item["description"] = item["description"].replace("nonce-ci-1", "nonce-ci-2")
                elif change in ("title", "creator"):
                    item["title" if change == "title" else "creator_id"] = "other"
                elif change == "metadata":
                    item["metadata"]["unexpected"] = "value"
                elif change == "status":
                    item["status"] = "done"
                else:
                    io.runs[item["id"]].append(dict(id="unexpected-run", status="completed"))
                before = copy.deepcopy(item)
                self.assertFalse(d._recover_pending_ci_intake())
                self.assertEqual(item, before)
                self.assertIn("mtw_native_ci_intake", io.issues["ctrl-1"]["metadata"])
                self.assertIn(dict(id="ctrl-1", reason="ci_intake_creation_unknown"), d.report["blocked"])


if __name__ == "__main__":
    unittest.main()
