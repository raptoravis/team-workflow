import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fixtures
import issue_workspace
import rsi_catalog as catalog
from native_contract import CATALOG_LABEL
from technical_handoff import RESUMED


class CatalogRecovery(unittest.TestCase):
    def setUp(self):
        cfg = fixtures.make_config()
        cfg["scan_publish"] = "split"
        self.state = dict(cfg, embedded=cfg)
        self.base = fixtures.SHA_BASE
        self.commit = fixtures.SHA_COMMIT
        self.tree = fixtures.SHA_TREE
        self.ws = dict(version=1, issue="abc-def", path="/wt/prj-11-catalog",
                       branch="mtw/prj-11-catalog", scope=cfg["native_scope"], state="ready",
                       base_sha=fixtures.SHA_TIP)
        ticket = "500.n.scan.feature"
        prev = "400.n.verify.agent-verify"
        original = f"100.n.scan.feature:{self.base}:{self.base}:-:-:{self.tree}"
        reviewed = "skip-review:" + original
        self.meta = dict(mtw_native_scope=cfg["native_scope"], mtw_ticket=ticket, mtw_consumed=ticket,
                         mtw_result=ticket + ":human", mtw_human_action=ticket + ":workspace",
                         mtw_candidate=original, mtw_reviewed=reviewed, mtw_review_input=reviewed,
                         mtw_tested="200.n.verify.agent-verify:" + reviewed, mtw_next=prev + "||" + original,
                         mtw_delivery="300.n.verify.agent-verify:200.n.verify.agent-verify:" + self.commit,
                         mtw_delivery_resumed=self.commit, mtw_issue_workspace=json.dumps(self.ws),
                         mtw_native_claim=json.dumps(dict(role="scan", agent="feature", state="assigned",
                                                         ticket=ticket, input=original, previous_ticket=prev)))
        self.item = dict(id="abc-def", identifier="PRJ-11", workspace_id=cfg["workspace"],
                         project_id=cfg["project"], metadata=self.meta, status="in_progress",
                         creator_id="agent-issue", creator_type="agent",
                         labels=[dict(name=n) for n in (CATALOG_LABEL, "mtw:need-human", "mtw:source:issuebot")])
        self.ref = dict(ref="refs/heads/fix/prj-11-catalog", object=dict(sha=self.commit))
        self.record = dict(sha=self.commit, tree=dict(sha=self.tree), parents=[dict(sha=self.base)])

    def read(self, state, endpoint):
        if endpoint.startswith("git/ref/heads/"):
            return self.ref
        if endpoint.startswith("git/commits/"):
            return self.record
        self.assertTrue(endpoint.startswith(("pulls?", "commits/", "git/matching-refs/")))
        return []

    def prove(self, read=None):
        return catalog.prove(self.state, self.item, read=read or self.read)

    def test_deterministic_remote_preserves_registered_local_directory_and_branch(self):
        original = issue_workspace.workspace_names(self.item, self.ws)
        self.meta[issue_workspace.PREDECESSOR] = self.prove()
        current = issue_workspace.workspace_names(self.item, self.ws)
        self.assertEqual(original["directory"], current["directory"])
        self.assertEqual(original["branch"], current["branch"])
        self.assertEqual(original["remote"], "fix/prj-11-catalog")
        self.assertEqual(current["remote"], "fix/issue-abc-def-retry-" + self.commit[:12])
        for bad in ("refs/main", fixtures.SHA_BASE, "../other", ""):
            with patch.dict(self.meta, {issue_workspace.PREDECESSOR: bad}), self.assertRaises(ValueError):
                issue_workspace.workspace_names(self.item, self.ws)

    def test_protects_unknown_commits_branch_changes_and_any_pr(self):
        for target, data in [(self.meta, {"mtw_pr": "42"}), (self.meta, {"mtw_published": "other"}),
                             (self.meta, {"mtw_human_action": self.meta["mtw_ticket"] + ":access"}),
                             (self.meta, {RESUMED: fixtures.SHA_TIP}), (self.meta, {"mtw_reviewed": "stale"}),
                             (self.ref, {"object": dict(sha=fixtures.SHA_TIP)}),
                             (self.record, {"parents": []}), (self.record, {"tree": dict(sha=fixtures.SHA_TIP)})]:
            with patch.dict(target, data), self.assertRaises(ValueError):
                self.prove()
        for match in ("pulls?", "commits/", "git/matching-refs/"):
            def occupied(state, endpoint):
                return [dict(number=8)] if endpoint.startswith(match) else self.read(state, endpoint)
            with self.assertRaises(ValueError):
                self.prove(occupied)
        with self.assertRaises(RuntimeError):
            self.prove(lambda *_: (_ for _ in ()).throw(RuntimeError("unavailable")))

    def test_no_release_without_prior_rsi_review_or_pinned_workers(self):
        self.meta["mtw_native_claim"] = json.dumps(dict(json.loads(self.meta["mtw_native_claim"]), run_id="run"))
        runs = [dict(id="run", status="completed")]
        def api(*args):
            if args[:2] == ("issue", "get"):
                return copy.deepcopy(self.item)
            return dict(workspace_id=self.state["workspace"], owner_id="owner",
                        instructions="/releases/" + "a" * 24 + "/scripts/run.py")
        state = dict(self.state, owner="owner")
        with patch("multica_api.load", return_value=dict(release="b" * 24)), self.assertRaises(ValueError):
            catalog.recover(Path("."), state, api, self.item, runs, None,
                            scheduled=False, fresh_control=None)
        with (patch("multica_api.load", return_value=dict(release="a" * 24)),
              patch("project_rsi_cases.journal", return_value={"cases": {}})):
            self.assertFalse(catalog.recover(Path("."), state, api, self.item, runs, None,
                                             scheduled=False, fresh_control=None))

    def test_completed_rsi_diagnosis_requeues_only_after_checks_and_never_comments(self):
        state = dict(self.state, owner="owner")
        item = self.item
        item.update(assignee_id=state["tech_lead"], assignee_type="member", revision=1)
        for lab in item["labels"]:
            lab["id"] = lab["name"]
        self.meta["mtw_native_claim"] = json.dumps(dict(json.loads(self.meta["mtw_native_claim"]), run_id="run"))
        runs = [dict(id="run", status="completed", created_at="2026-12-28T08:01:00Z")]
        case = dict(issue=item["id"], status="diagnosed", analysis_run="rsi-run",
                    packet=dict(facts=dict(mtw_ticket=self.meta["mtw_ticket"])))
        writes = []
        def api(*args):
            if args[:2] == ("agent", "get"):
                return dict(workspace_id=state["workspace"], owner_id="owner",
                            instructions="/releases/" + "b" * 24 + "/scripts/run.py")
            if args[:2] == ("issue", "get"):
                return copy.deepcopy(item)
            if args[:2] == ("issue", "pull-requests"):
                return dict(pull_requests=[])
            if args[:3] == ("issue", "comment", "list"):
                return []
            writes.append(args[:2])
            if args[:3] == ("issue", "metadata", "set"):
                self.assertEqual(args[5], issue_workspace.PREDECESSOR)
                self.meta[args[5]] = args[-1]
            elif args[:2] == ("issue", "status"):
                self.assertIn("--no-start", args)
                item["status"] = args[3]
            elif args[:2] == ("issue", "assign"):
                self.assertIn("--unassign", args)
                item["assignee_id"] = None
            elif args[:3] == ("issue", "label", "remove"):
                self.assertEqual(args[-1], "mtw:need-human")
                item["labels"] = [l for l in item["labels"] if l["id"] != args[-1]]
            else:
                self.fail(args[:3])
            item["revision"] += 1
        def plan(_s, _api, fresh, *_args, **_kw):
            return dict(target=item["id"], owner=fresh["assignee_id"], status=fresh["status"],
                        revision=fresh["revision"], resume_status="todo", label="mtw:need-human")
        proof = catalog.prove
        with (patch("multica_api.load", return_value=dict(release="b" * 24)),
              patch("project_rsi_cases.journal", return_value=dict(cases={"case": case})),
              patch.object(catalog, "unblock_plan", side_effect=plan),
              patch.object(catalog, "prove", side_effect=lambda s, i: proof(s, i, read=self.read))):
            for apply in (False, True):
                listed = {k: v for k, v in item.items() if k not in ("creator_id", "creator_type")}
                self.assertTrue(catalog.recover(Path("."), state, api, copy.deepcopy(listed), runs, None,
                                                scheduled=apply, fresh_control=lambda: {}))
                if not apply:
                    self.assertFalse(writes)
            self.assertEqual([v for _, v in writes], ["metadata", "status", "assign", "label"])
            self.assertEqual(self.meta[issue_workspace.PREDECESSOR], self.commit)
            self.assertEqual(item["status"], "todo")
            self.assertIsNone(item["assignee_id"])
            self.assertFalse(catalog.candidate(item))
