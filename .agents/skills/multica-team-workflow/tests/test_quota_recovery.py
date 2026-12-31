import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import quota_recovery as recovery
import native_health as health
from native_contract import scope_digest


class QuotaRecovery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "account-runtime"
        self.root.mkdir()
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        self.state = dict(owner="owner", workspace="ws", project="p", repository="github.com/a/b", branch="dev",
                          control_issue="ctrl", agents=[dict(agent_id="agent", agent_name="Explore")], bindings={"Explore": "rt"})
        self.pin = dict(owner="owner", workspace="ws", agent_ids=["agent"], codex_home=str(self.home / "account"),
                        account_fingerprint="1234567890abcdef", epoch="epoch")
        (self.root / "binding.json").write_text(json.dumps(self.pin), encoding="utf-8")
        self.failure = dict(id="old-failure", task_id="failed-task", status="failed", failure_reason="usage limit",
                            created_at=(self.now - timedelta(minutes=20)).isoformat())
        self.rule = dict(id="ap", status="paused", assignee_id="agent", project_id="p", created_by_id="owner")
        self.plans = dict(qa=dict(id="ap", data=dict(autopilot=self.rule)))
        self.proof = dict(home=self.pin["codex_home"], account_fingerprint=self.pin["account_fingerprint"], epoch="epoch",
                          agent_ids=["agent"], api_verified=True, ordinary_usage_allowed=True, runtime_id="rt")
        self.calls = []
        self.active_runs = []

    def api(self, *args):
        self.calls.append(args)
        if args[:2] == ("autopilot", "runs"):
            return dict(runs=self.active_runs or [self.failure])
        if args == ("runtime", "list"):
            return [dict(id="rt", status="online")]
        if args[:2] == ("agent", "tasks"):
            return [dict(id="failed-task", runtime_id="rt", agent_id="agent", workspace_id="ws",
                         autopilot_run_id="old-failure", status="failed")]
        if args == ("issue", "get", "ctrl"):
            return dict(metadata=self.metadata)
        if args == ("autopilot", "get", "ap"):
            return dict(autopilot=self.rule)
        if args == ("autopilot", "trigger", "ap"):
            return dict(id="probe", task_id="probe-task")
        self.fail(args)

    def install_record(self):
        with patch("codex_accounts.runtime_account", return_value=self.proof):
            record = recovery.prepare(self.home, self.state, self.plans, self.api, now=self.now)
        self.state["quota_recovery"] = record
        self.metadata = {recovery.KEY: recovery.encode(record)}
        return record

    def assess(self, rows=None, now=None):
        return health.quota_assessment(self.state, "qa", "ap", rows or [self.failure], self.metadata, now or self.now)

    def test_verified_same_runtime_account_recovery_allows_only_old_failures(self):
        self.install_record()
        remaining, pending = self.assess()
        self.assertEqual(remaining, [])
        self.assertEqual(pending, [self.failure])
        fresh = dict(self.failure, id="fresh-failure", task_id="new-task", created_at=(self.now + timedelta(seconds=1)).isoformat())
        remaining, pending = self.assess([fresh, self.failure], self.now + timedelta(seconds=2))
        self.assertEqual(remaining, [fresh])
        self.assertEqual(pending, [self.failure])
        success = dict(id="success", status="completed", created_at=(self.now + timedelta(seconds=2)).isoformat())
        self.assertEqual(self.assess([success, self.failure], self.now + timedelta(seconds=3)), ([], []))

    def test_missing_unavailable_or_changed_account_never_opens_a_probe(self):
        with patch("codex_accounts.runtime_account", return_value=None):
            self.assertIsNone(recovery.prepare(self.home, self.state, self.plans, self.api, now=self.now))
        with patch("codex_accounts.runtime_account", side_effect=ValueError("quota unavailable")), self.assertRaises(ValueError):
            recovery.prepare(self.home, self.state, self.plans, self.api, now=self.now)
        self.install_record()
        for edit in (dict(epoch="changed"), dict(account_fingerprint="different"), dict(owner="other"), dict(agent_ids=[])):
            with self.subTest(edit=edit):
                (self.root / "binding.json").write_text(json.dumps(dict(self.pin, **edit)), encoding="utf-8")
                self.assertEqual(self.assess(), ([self.failure], []))

    def test_expiry_and_context_drift_restore_strict_protection(self):
        record = self.install_record()
        for when in (self.now - timedelta(seconds=1), self.now + timedelta(seconds=recovery.WINDOW_SECONDS)):
            self.assertEqual(self.assess(now=when), ([self.failure], []))
        original = copy.deepcopy(self.state)
        for edit in (dict(owner="other"), dict(project="other"), dict(bindings={"Explore": "different"}), dict(agents=[])):
            with self.subTest(edit=edit):
                self.state = dict(original, **edit)
                self.assertEqual(self.assess(), ([self.failure], []))
        self.state = original
        self.metadata[recovery.KEY] = recovery.encode(dict(record, owner="other"))
        self.assertEqual(self.assess(), ([self.failure], []))
        self.metadata[recovery.KEY] = "{}"
        self.assertEqual(self.assess(), ([self.failure], []))

    def test_fabricated_and_unbounded_proofs_do_not_suppress_quota(self):
        record = self.install_record()
        for edit in (dict(until=(self.now + timedelta(days=1)).isoformat()), dict(scope="other"), dict(version=99)):
            with self.subTest(edit=edit):
                altered = dict(record, **edit)
                self.state["quota_recovery"] = altered
                self.metadata[recovery.KEY] = recovery.encode(altered)
                self.assertEqual(self.assess(), ([self.failure], []))
        self.state["quota_recovery"] = record
        self.metadata[recovery.KEY] = recovery.encode(record)
        record["accounts"]["rt"]["api_verified"] = False
        self.metadata[recovery.KEY] = recovery.encode(record)
        self.assertEqual(self.assess(), ([self.failure], []))

    def test_failed_task_runtime_mismatch_stops_recovery(self):
        def api(*args):
            if args[:2] == ("agent", "tasks"):
                return [dict(id="failed-task", runtime_id="other", status="failed")]
            return self.api(*args)
        with patch("codex_accounts.runtime_account", return_value=self.proof), self.assertRaises(ValueError):
            recovery.prepare(self.home, self.state, self.plans, api, now=self.now)

    def test_manual_holds_and_expired_verification_never_start_work(self):
        record = self.install_record()
        self.rule["status"] = "active"
        for key in ("mtw_native_operator_hold", "mtw_admin_transfer", "mtw_native_maintenance"):
            self.metadata[key] = "manual"
            self.assertEqual(self.assess(), ([self.failure], []))
            with self.assertRaises(ValueError):
                recovery.start_passes(self.home, self.state, record, self.api, now=self.now)
            self.metadata.pop(key)
        with self.assertRaises(ValueError):
            recovery.start_passes(self.home, self.state, record, self.api,
                                  now=self.now + timedelta(seconds=recovery.WINDOW_SECONDS))
        self.assertNotIn(("autopilot", "trigger", "ap"), self.calls)

    def test_health_reports_pending_instead_of_success_then_protects_on_expiry(self):
        self.install_record()
        self.rule["status"] = "active"
        summary = health.health_summary(self.state, self.plans, dict(qa=[self.failure]), self.metadata, self.now)
        self.assertNotIn("provider_quota:qa", summary["blockers"])
        self.assertEqual(summary["quota_recovery_pending"], dict(qa=["old-failure"]))
        summary = health.health_summary(self.state, self.plans, dict(qa=[self.failure]), self.metadata,
                                        self.now + timedelta(seconds=recovery.WINDOW_SECONDS))
        self.assertIn("provider_quota:qa", summary["blockers"])

    def test_verification_pass_deduplicates_existing_run_and_never_retries_mutation(self):
        record = self.install_record()
        self.rule["status"] = "active"
        self.active_runs = [dict(id="existing", status="running", task_id="current")]
        receipt = recovery.start_passes(self.home, self.state, record, self.api, now=self.now)
        self.assertTrue(receipt["qa"]["reused"])
        self.assertNotIn(("autopilot", "trigger", "ap"), self.calls)
        self.active_runs = []
        calls = []
        def lost_reply(*args):
            calls.append(args)
            if args[:2] == ("autopilot", "trigger"):
                raise RuntimeError("uncertain network reply")
            return self.api(*args)
        with self.assertRaises(RuntimeError):
            recovery.start_passes(self.home, self.state, record, lost_reply, now=self.now)
        self.assertEqual(calls.count(("autopilot", "trigger", "ap")), 1)

    def test_native_guard_runs_recovery_pass_and_new_quota_still_pauses_it(self):
        from test_native_dispatch import FakeIO, make_config
        import native_dispatch as nd
        self.failure["created_at"] = (self.now - timedelta(minutes=5)).isoformat()
        cfg = make_config()
        io = FakeIO(cfg, now=self.now)
        self.state.update({k:cfg[k] for k in ("workspace", "project", "repository", "branch", "control_issue")})
        self.state.update(embedded=cfg, agents=[dict(agent_id=cfg["dispatcher_agent"], agent_name="Explore")])
        self.state["quota_recovery"] = None
        self.pin["workspace"] = cfg["workspace"]
        self.pin["agent_ids"] = [cfg["dispatcher_agent"]]
        (self.root / "binding.json").write_text(json.dumps(self.pin), encoding="utf-8")
        # Prepare uses the real fixture identities; the API proof stays a local synthetic fixture.
        self.rule = dict(io.autopilots["ap-dev"], assignee_id=cfg["dispatcher_agent"])
        self.proof["agent_ids"] = [cfg["dispatcher_agent"]]
        self.plans = dict(dev=dict(id="ap-dev", data=dict(autopilot=self.rule)))
        def api(*args):
            if args[:2] == ("agent", "tasks"):
                return [dict(id="failed-task", runtime_id="rt", status="failed")]
            return self.api(*args)
        with patch("codex_accounts.runtime_account", return_value=self.proof):
            record = recovery.prepare(self.home, self.state, self.plans, api, now=self.now)
        self.state["quota_recovery"] = record
        io.issues[cfg["control_issue"]]["metadata"][recovery.KEY] = recovery.encode(record)
        io.ap_runs["ap-dev"].append(dict(self.failure, autopilot_id="ap-dev"))
        runner = nd.NativeDispatcher(cfg, mode="dev", io=io, dry_run=True)
        runner._control_meta = copy.deepcopy(io.issues[cfg["control_issue"]]["metadata"])
        original_api = io.cli
        def live_api(*args):
            if args == ("agent", "get", cfg["dispatcher_agent"]):
                return dict(id=cfg["dispatcher_agent"], owner_id="owner", workspace_id=cfg["workspace"], runtime_id="rt")
            return original_api(*args)
        with patch.object(runner, "_quota_binding_state", return_value=self.state), patch.object(io, "cli", side_effect=live_api):
            self.assertIsNone(runner._check_autopilot_protection_and_staleness())
            self.assertEqual(runner.report["quota_recovery_pending"], dict(dev=["old-failure"]))
            io.ap_runs["ap-dev"].append(dict(self.failure, autopilot_id="ap-dev", id="fresh", task_id="fresh-task", created_at=self.now.isoformat()))
            self.assertEqual(runner._check_autopilot_protection_and_staleness(), "protection_paused")

    def test_fresh_business_heartbeat_marks_older_scheduled_failure_as_historical(self):
        now = self.now
        trigger = dict(id="tr", autopilot_id="ap", kind="schedule", enabled=True,
                       cron_expression="7,37 * * * *", timezone="Asia/Shanghai",
                       last_fired_at=(now - timedelta(minutes=23)).isoformat(),
                       next_run_at=(now + timedelta(minutes=7)).isoformat())
        plan = dict(id="ap", spec=dict(cron=trigger["cron_expression"]),
                    data=dict(autopilot=dict(id="ap", status="active"), triggers=[trigger]))
        failure = dict(self.failure, source="schedule", trigger_id="tr", autopilot_id="ap",
                       triggered_at=trigger["last_fired_at"], created_at=trigger["last_fired_at"])
        completed = dict(id="success", status="completed", source="manual",
                         created_at=(now - timedelta(minutes=1)).isoformat(), completed_at=now.isoformat())
        metadata = dict(mtw_native_qa_heartbeat=now.isoformat())
        result = health.health_summary({}, dict(qa=plan), dict(qa=[failure, completed]), metadata, now)
        self.assertNotIn("scheduled_run_failed:qa", result["blockers"])
        self.assertTrue(result["lanes"]["qa"]["historical_scheduled_failure"])
        metadata.clear()
        result = health.health_summary({}, dict(qa=plan), dict(qa=[failure, completed]), metadata, now)
        self.assertIn("scheduled_run_failed:qa", result["blockers"])


if __name__ == "__main__":
    unittest.main()
