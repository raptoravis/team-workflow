"""Blocked, paused or stale is different from a worker that can prove it is busy."""

from copy import deepcopy
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import check_runtime as checks
import dispatch_capacity as capacity
import general_followup as follow
from native_contract import BOT_PAUSE_PREFIX, scope_digest
import project_rsi_cases as cases
from test_generalbot import NOW, issue
from test_general_v2 import state


class BusyWorker(unittest.TestCase):
    def setUp(self):
        worker = self.worker = dict(id="q", runtime_id="rt", max_concurrent_tasks=1)
        self.state = dict(state(), qa=["q"], dev=[], embedded=dict(pools=dict(qa=[worker])), autopilot_id="lane")
        scope = self.scope = scope_digest(self.state)
        self.ticket = ticket = "100.n.qa.q"
        self.claim = dict(ticket=ticket, run_id="a", agent="q", role="qa", state="assigned")
        self.active = issue(
            1,
            "mtw:type:explore",
            status="in_progress",
            assignee_id="q",
            assignee_type="agent",
            revision=11,
            metadata=dict(mtw_native_scope=scope, mtw_ticket=ticket, mtw_native_claim=json.dumps(self.claim)),
        )
        self.waiting = issue(
            2, "mtw:type:explore", status="todo", revision=7, metadata=dict(mtw_native_scope=scope)
        )
        self.health = dict(
            eligible=1, dispatched=0, waiting=2, mode="dev", utc=NOW.isoformat(), capacity_waits={"2": [7, "q"]}
        )
        self.control = dict(mtw_native_scope=scope, mtw_native_activation="active")
        self.agent = dict(worker, status="working", workspace_id="w")
        started = (NOW - timedelta(minutes=4)).isoformat()
        self.run = dict(
            id="a",
            agent_id="q",
            workspace_id="w",
            issue_id="1",
            runtime_id="rt",
            status="running",
            started_at=started,
            created_at=started,
        )
        self.data = dict(
            issues=[self.active, self.waiting],
            control=dict(metadata=self.control),
            agents=[self.agent],
            runtimes=[dict(id="rt", status="online")],
            runs={"1": [self.run], "2": []},
            rules=dict(autopilots=[dict(id="lane", status="active")]),
        )

    def diagnose(self, now=NOW):
        self.control["mtw_native_health"] = json.dumps(self.health)
        return follow.diagnose(self.state, self.data, {}, now, check_rules=False)

    def verify(self, now=NOW):
        return capacity.confirmed(
            self.state, self.control, self.health, self.data["issues"], self.data["runs"], now
        )

    def test_all_busy_requires_fresh_current_issue_and_assignment_in_the_same_pool(self):
        self.assertEqual(self.verify(), {"2"})
        self.assertEqual(self.diagnose()["automatic_waits"], {"worker_capacity": 1})
        self.assertFalse(self.diagnose()["alerts"])
        for data, change in (
            (self.worker, dict(max_concurrent_tasks=2)),
            (self.health, dict(blocked=[{}])),
            (self.control, {BOT_PAUSE_PREFIX + "q": "paused"}),
            (self.control, dict(mtw_native_activation="paused")),
            (self.waiting, dict(revision=8)),
            (self.waiting, dict(assignee_id="someone")),
            (self.waiting, dict(blocked_count=1)),
            (self.waiting["metadata"], dict(mtw_qa_repair="pending")),
            (self.active["metadata"], dict(mtw_consumed=self.ticket)),
            (self.active, dict(assignee_id="other")),
            (self.active["metadata"], dict(mtw_native_claim="{}")),
            (self.run, dict(agent_id="someone")),
            (self.run, dict(runtime_id="other")),
            (self.run, dict(status="completed")),
            (self.run, dict(id="another")),
            (self.run, dict(workspace_id="foreign")),
            (self.run, dict(issue_id="elsewhere")),
            (self.run, dict(started_at=(NOW - timedelta(hours=2)).isoformat())),
            (self.data["runs"], {"1": [self.run, self.run]}),
            (self.data["runs"], {"1": None}),
            (self.health, dict(utc="invalid")),
            (self.health, dict(capacity_waits={"2": "q"})),
        ):
            with self.subTest(change=change), patch.dict(data, change):
                self.assertFalse(self.verify())
                self.assertIn("no_dispatch", {a["code"] for a in self.diagnose()["alerts"]})
        self.assertFalse(self.verify(NOW + timedelta(minutes=10)))
        for data, change in (
            (self.agent, dict(status="idle")),
            (self.data["runtimes"][0], dict(status="offline")),
            (self.health, dict(eligible=2)),
            (self.health, dict(mode="qa")),
        ):
            with patch.dict(data, change):
                self.assertIn("no_dispatch", {a["code"] for a in self.diagnose()["alerts"]})

    def test_only_single_eligible_fully_occupied_worker_is_recorded(self):
        dispatch = Mock()
        worker = dict(id="q", reserved=0, occupied=1, maximum=1, limit=1, cooldown_until=0, active_keys={"1"})
        for eligible in (
            [],
            [worker, worker],
            [dict(worker, occupied=0)],
            [dict(worker, active_keys={"2"})],
            [dict(worker, limit=0)],
            [dict(worker, maximum=2)],
            [dict(worker, reserved=1)],
            [dict(worker, cooldown_until=2)],
        ):
            capacity.report_busy(dispatch, self.waiting, eligible)
        dispatch._note.assert_not_called()
        capacity.report_busy(dispatch, self.waiting, [worker])
        dispatch._note.assert_called_once_with("wait_capacity_confirmed", issue="2", worker="q", revision=7)

    def test_signed_backlog_waits_require_the_actual_issuebot_and_role(self):
        self.state["embedded"]["issue_origin_agent_ids"] = ["ib"]
        self.waiting.update(status="backlog",creator_type="agent",creator_id="ib")
        def tagged(*names):
            return [{"name":name} for name in names]
        source = "mtw:source:issuebot"
        for role, label in (("testcase","mtw:type:testcase"),("scan","mtw:type:catalog"),
                            ("dev","mtw:type:feature"),("qa","mtw:type:explore")):
            with self.subTest(role=role):
                ticket = f"100.n.{role}.q"
                self.state["embedded"]["pools"] = {role:[self.worker]}
                self.active["metadata"].update(mtw_ticket=ticket,mtw_native_claim=json.dumps(
                    dict(self.claim,ticket=ticket,role=role)))
                self.active["labels"] = tagged(source,label)
                self.waiting["labels"] = tagged(source,label,"mtw:attempt:0")
                self.assertEqual(self.verify(),{"2"})
                self.assertEqual(self.diagnose()["automatic_waits"],{"worker_capacity":1})
                self.assertFalse(self.diagnose()["alerts"])
                for change in (dict(creator_id="foreign"),dict(creator_type="member"),dict(status="blocked"),
                               dict(labels=tagged(label)),dict(labels=tagged(source,label,"mtw:source:verifybot")),
                               dict(labels=tagged(source,label,"mtw:review:pending")),
                               dict(labels=tagged(source,label,"mtw:type:other")),
                               dict(labels=tagged(source,"mtw:type:catalog" if role!="scan" else "mtw:type:bug"))):
                    with patch.dict(self.waiting,change):
                        self.assertFalse(self.verify())
                        self.assertIn("no_dispatch",{a["code"] for a in self.diagnose()["alerts"]})

    def test_a_verified_wait_does_not_create_a_model_case_or_consume_a_wake(self):
        event = dict(issue="T-2", cause="queue", analysis_deferred="worker_capacity")
        data = dict(cases={})

        def choose():
            return cases.choose([self.waiting], dict(issues=[event]), data, NOW)

        self.assertIsNone(choose())
        del event["analysis_deferred"]
        self.assertIsNotNone(choose())
        meta = self.waiting["metadata"]
        meta.update(mtw_ticket=self.ticket, mtw_consumed=self.ticket, mtw_native_claim=json.dumps(self.claim))
        prior = dict(
            resumed=True,
            at=int(NOW.timestamp()) - 7200,
            issue="2",
            identifier="T-2",
            status="diagnosed",
            fingerprint="before",
            outcome=dict(status="awaiting_dispatch"),
            resume_intent=dict(
                at=NOW.isoformat(), original_run="a", ticket=self.ticket, restart=dict(agent="target")
            ),
        )
        data["cases"]["old"] = prior
        self.assertIsNone(choose())
        calls = Mock()
        cases.wake_repaired(None, self.state, data, calls, NOW, calls, at_capacity={"T-2"})
        calls.assert_not_called()
        self.assertTrue(cases.choose([self.waiting], dict(issues=[event]), data, NOW + timedelta(minutes=10)))
        with patch.dict(meta, mtw_consumed="new"):
            self.assertTrue(choose())

    def test_only_covered_rows_are_classified_even_if_another_item_is_stalled(self):
        extra = deepcopy(self.waiting)
        extra.update(id="3", identifier="T-3")
        self.data["issues"].append(extra)
        self.data["runs"]["3"] = []
        self.health["eligible"] = 2
        result = self.diagnose()
        self.assertEqual(result["automatic_waits"], {"worker_capacity": 1})
        self.assertIn(("T-3", "no_active_run"), [(a["target"], a["code"]) for a in result["alerts"]])
        self.assertIn("no_dispatch", [a["code"] for a in result["alerts"]])


class LoadAwareChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.manifest = self.root / ".mtw/verify/manifest.json"
        self.gate = self.root / "backend/scripts/check_release_safety.py"
        for path in (self.manifest, self.gate):
            path.parent.mkdir(parents=True)
        self.manifest.write_text(json.dumps(dict(name="verify-dokiworlds", format="mtw-verify-skill-v1")))
        self.gate.write_text("DOKI_GATE_WORKERS")
        self.enterContext(patch.dict(os.environ, {"HOST_SETTING": "keep"}, clear=True))
        self.load = self.enterContext(patch.object(os, "getloadavg", create=True, return_value=(120, 100, 100)))
        self.cores = self.enterContext(patch.object(os, "cpu_count", return_value=8))
        self.cmd = ["uv", "run", "--locked", "python", "scripts/check_release_safety.py"]

    def test_only_release_gate_uses_lower_process_count_and_preserves_parent_environment(self):
        self.assertEqual(checks.check_environment(self.cmd, self.root / "backend")["DOKI_GATE_WORKERS"], "2")
        self.assertEqual(checks.check_environment(checks.BATCH[2], self.root)["HOST_SETTING"], "keep")
        self.assertNotIn("DOKI_GATE_WORKERS", os.environ)
        for command in (
            checks.BATCH[1],
            ["python", "other.py"],
            ["pytest", "-n", "auto"],
            ["echo", "scripts/check_release_safety.py"],
            ["python", "scripts/check_release_safety.py.bak"],
        ):
            self.assertIsNone(checks.check_environment(command, self.root))
        shell = [
            "bash",
            "-lc",
            "cd backend && uv run --python 3.12 --locked python scripts/check_release_safety.py",
        ]
        self.assertEqual(checks.check_environment(shell, self.root)["DOKI_GATE_WORKERS"], "2")
        self.manifest.write_text("{}")
        self.assertIsNone(checks.check_environment(self.cmd, self.root))

    def test_no_tuning_of_override_healthy_host_or_missing_telemetry(self):
        with patch.dict(os.environ, DOKI_GATE_WORKERS="6"):
            self.assertIsNone(checks.check_environment(self.cmd, self.root))
            self.assertEqual(checks.check_environment(checks.BATCH[2], self.root)["DOKI_GATE_WORKERS"], "6")
        self.load.return_value = (1, 5, 2)
        self.assertIsNone(checks.check_environment(self.cmd, self.root))
        self.load.side_effect = OSError("no load metric")
        self.assertIsNone(checks.check_environment(self.cmd, self.root))
        self.assertEqual(checks.check_environment(checks.BATCH[2], self.root)["PYTHONUTF8"], "1")
