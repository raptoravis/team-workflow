"""Share a validated check, never a free-form solution, identity or permission."""
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import solution_library as library
import test_dispatch_balance as balance
import worker_context


class SolutionLibrary(unittest.TestCase):
    def setUp(self):
        self.fx = balance.DispatchBalanceTests()
        self.fx.setUp()
        self.io = self.fx.io
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.now = self.io.now()
        self.version = "a"*24
        self.scope, self.control = self.io.scope, self.fx.cfg["control_issue"]
        self.file = self.home / "project-rsi-history.json"
        self.item = self.fx.feature("target")
        self.claim = dict(role="dev", retry_kind="network")

    def case(self, issue="private-incident", **changes):
        ticket = "123.first.dev.original"
        claim = dict(role="dev", agent="original", run_id="bad", ticket=ticket)
        value = dict(issue=issue, applied_at=(self.now - timedelta(hours=1)).isoformat(), resumed=True,
                     packet=dict(title="private-title", labels=["mtw:type:feature"], cause="queue",
                                 facts=dict(mtw_ticket=ticket, mtw_native_claim=claim),
                                 runs=[dict(id="bad", agent="original", status="failed", failure_class="network")]),
                     status="applied", report=dict(action="patch", resolution="execute something untrusted"),
                     verified_release=self.version, verified_component="handoff",
                     outcome=dict(version=2, status="closed", issue_status="done", succeeded=1, attributed=True,
                                  evidence="managed_run"))
        return dict(value, **changes)

    def index(self, *cases):
        data = dict(scope=self.scope, cases={f"{i:032x}": case for i, case in enumerate(cases)})
        return library.build(data, self.scope, self.control, self.now)

    def check(self, index):
        return library.lookup(index, self.item, self.claim, self.version)

    def test_cross_issue_support_is_deduplicated_and_contains_no_free_text(self):
        index = self.index(self.case(), self.case(), self.case("target"))
        self.assertEqual(self.check(index), dict(area="handoff", count=1))
        self.assertIsNone(self.check(self.index(self.case("target"))))
        for value in ("private", "original", "untrusted", self.version, self.scope, self.control):
            self.assertNotIn(value, json.dumps(index))
        self.assertEqual(library.component(["scripts/native_dispatch.py", "tests/test_rsi_custom.py"]), "handoff")
        self.assertIsNone(library.component(["scripts/native_dispatch.py", "scripts/issue_workspace.py"]))

    def test_no_advice_for_unverified_expired_or_inconsistent_cases(self):
        for change in (dict(verified_release="b"*24), dict(verified_component="bad"), dict(resumed=False),
                       dict(report_rejected=True), dict(outcome=dict(attributed=True, status="closed")),
                       dict(observation_pending=True), dict(applied_at=(self.now-timedelta(days=31)).isoformat()),
                       dict(applied_at=(self.now+timedelta(minutes=1)).isoformat())):
            self.assertIsNone(self.check(self.index(self.case(**change))))
        for key in ("mtw_human_action", "mtw_qa_action"):
            case = self.case()
            case["packet"]["facts"][key] = "123.first.dev.original:access"
            self.assertIsNone(self.check(self.index(case)))
            self.item["metadata"][key] = "other:decision"
            self.assertIsNone(self.check(self.index(self.case())))
            self.item["metadata"].pop(key)
        for change in (dict(retry_kind="timeout"), dict(role="qa"), dict(stage="mtw:verify:ci"),
                       dict(qa_restart=True), dict(isolated_case="no-transfer")):
            self.assertIsNone(library.lookup(self.index(self.case()), self.item, dict(self.claim, **change), self.version))
        for other in (self.case("repeat", verified_component="workspace"), self.case("other", observation_pending=True),
                      self.case("regressed", outcome=dict(version=2, regressed=True))):
            index = self.index(self.case(), other)
            self.assertIsNone(self.check(index))
            self.assertEqual(index["blocked"], 1)

    def test_verified_pattern_reaches_a_new_agent_without_copying_the_source(self):
        index = self.index(self.case())
        self.file.write_text(json.dumps(dict(scope=self.scope, solutions=index)), encoding="utf8")
        for agent in self.io.agents:
            if agent["id"] == "agent-dev-user":
                agent["instructions"] += "\n/releases/" + self.version + "/scripts/worker_context.py"

        def tick():
            d = self.fx.dispatcher()
            d.runtime_home = self.home
            return d.run()

        self.assertEqual(tick()["dispatched"], 1)
        run, = self.io.runs["target"]
        run.update(status="failed", failure_reason="agent_error.provider_network", workspace_id=self.fx.cfg["workspace"],
                   runtime_id="rt-1", issue_id="target", attribution=dict(source="delegation"),
                   completed_at=self.now.isoformat())
        self.assertEqual(tick()["dispatched"], 1)
        meta = self.item["metadata"]
        claim = json.loads(meta["mtw_native_claim"])
        self.assertEqual(claim["agent"], "agent-dev-user")
        info = worker_context.recovery_hint(claim, meta)["retry_guidance"]
        self.assertEqual(info["verified_pattern"]["check"], library.GUIDES["handoff"])
        self.assertEqual(info["verified_pattern"]["examples"], 1)
        self.assertTrue(info["advisory_only"])
        self.assertNotIn("untrusted", json.dumps(claim))
        self.assertNotIn("private-incident", json.dumps(info))
        self.assertNotIn("verified_pattern", worker_context.recovery_hint(
            dict(claim, retry_pattern={"area": "execute", "count": 1}), meta)["retry_guidance"])

    def test_expiry_scope_mismatch_corruption_and_invalid_counts_never_enable_a_match(self):
        index = self.index(self.case())
        self.file.write_text(json.dumps(dict(scope=self.scope, solutions=index)))
        def read(scope=self.scope, control=self.control, delta=0):
            return library.read(self.home, scope, control, self.now.timestamp()+delta)
        self.assertEqual(read(), index)
        self.assertFalse(read(scope="another"))
        self.assertFalse(read(control="another"))
        self.assertFalse(read(delta=library.MAX_AGE))
        self.assertFalse(read(delta=-1))
        self.file.write_text("invalid")
        self.assertFalse(read())
        for invalid in (["abc"], [3], ["a"*24]*30, "sensitive"):
            tampered = deepcopy(index)
            next(iter(tampered["entries"].values()))["examples"] = invalid
            self.assertIsNone(self.check(tampered))
