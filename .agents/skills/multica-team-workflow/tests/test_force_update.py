import copy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import force_update
from force_update import active_checkpoint, execution_checkpoint
from native_contract import control_description, MERGE_SLOT_KEY, scope_digest
from resources import save


class MutableService:
    def __init__(self, home, scope):
        self.home, self.scope = home, scope
        self.clock = 0
        self.fail_resume = False
        self.writes = []
        self.tasks = {}
        self.agents = {"dispatch": dict(id="dispatch", owner_id="owner", workspace_id="ws",
                                        status="working", instructions="old instructions",
                                        environment={"PASSWORD": "REMOTE-SECRET"})}
        self.rules = {}
        for rid, status in (("dev-rule", "active"), ("qa-rule", "paused")):
            self.rules[rid] = dict(autopilot=dict(id=rid, created_by_id="owner", created_by_type="member",
                workspace_id="ws", project_id="project", status=status, assignee_id="dispatch",
                execution_mode="run_only", title=rid, description="managed instructions", updated_at="0"),
                triggers=[dict(id=rid + "-trigger", autopilot_id=rid, kind="schedule", enabled=True,
                               cron_expression="*/5 * * * *", timezone="Asia/Shanghai",
                               webhook_secret="WEBHOOK-SECRET", next_run_at="old cursor")])
        self.control = dict(id="control", project_id="project", workspace_id="ws", status="cancelled",
                            description=control_description(scope_digest(scope)), created_by_id="owner",
                            metadata={"mtw_native_scope": scope_digest(scope),
                                      MERGE_SLOT_KEY: json.dumps({"issue_id": "work", "ticket": "ticket-1"}),
                                      "feishu_secret": "CONTROL-SECRET"})
        self.work = dict(id="work", project_id="project", status="in_progress", assignee_id="dispatch",
                         metadata={"mtw_ticket": "ticket-1", "mtw_native_claim": "claim-1",
                                   "task_environment": "ISSUE-SECRET"})
        self.runs = [dict(id="run-1", issue_id="work", status="running", agent_id="dispatch",
                          environment={"SECRET": "RUN-SECRET"}, output="private output")]
        self.list_work = True

    def __call__(self, *args):
        if args[:2] == ("agent", "get"):
            return copy.deepcopy(self.agents[args[2]])
        if args[:2] == ("agent", "tasks"):
            return copy.deepcopy(self.tasks.get(args[2], self.runs))
        if args[:2] == ("autopilot", "get"):
            return copy.deepcopy(self.rules[args[2]])
        if args[:2] == ("issue", "get"):
            return copy.deepcopy(self.control if args[2] == "control" else self.work)
        if args[:2] == ("issue", "list"):
            rows = [self.work] if self.list_work else []
            return dict(issues=copy.deepcopy(rows), total=len(rows))
        if args[:2] == ("issue", "runs"):
            return copy.deepcopy([run for run in self.runs if run.get("issue_id") == args[2]])
        if args[:2] == ("autopilot", "update"):
            journal = active_checkpoint(self.home)
            # Consumers may write only after durable pre-update evidence exists.
            if journal is not None:
                snapshot = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
                if snapshot["issues"]["work"]["runs"][0]["id"] != "run-1":
                    raise AssertionError("Missing pre-write run evidence")
            rid, status = args[2], args[4]
            self.writes.append((rid, status))
            if status == "active" and self.fail_resume:
                raise OSError("resume unavailable")
            self.clock += 1
            self.rules[rid]["autopilot"].update(status=status, updated_at=str(self.clock))
            return copy.deepcopy(self.rules[rid])
        raise AssertionError(args)


class ForceUpdateCheckpointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "cache"
        self.home.mkdir()
        self.scope = dict(owner="owner", workspace="ws", project="project", repository="example/repo", branch="main")
        self.state = dict(self.scope, agents=[dict(agent_id="dispatch", agent_name="Dispatchbot", role="Dispatchbot")],
                          control_issue="control", autopilot_id="dev-rule", qa_autopilot_id="qa-rule",
                          auth_context={"password": "AUTH-SECRET"})
        save(self.home / "native.json", self.state)
        save(self.home / "team.json", self.scope)
        save(self.home / "resources.json", dict(self.scope, created=[], pending=[]))
        instructions = self.home / "skills" / "Dispatchbot"
        instructions.mkdir(parents=True)
        (instructions / "SKILL.md").write_text("old local instructions", encoding="utf8")
        self.service = MutableService(self.home, self.scope)
        self.output = io.StringIO()
        redirected = redirect_stdout(self.output)
        redirected.__enter__()
        self.addCleanup(redirected.__exit__, None, None, None)

    def read(self, name):
        return json.loads((self.home / name).read_text(encoding="utf8"))

    def pause(self, journal, rid="dev-rule"):
        state = self.read("native.json")
        state["paused_for_update_ids"] = sorted(set(state.get("paused_for_update_ids", [])) | {rid})
        save(self.home / "native.json", state)
        journal.record_pause(rid, self.service("autopilot", "get", rid))
        self.service("autopilot", "update", rid, "--status", "paused")
        journal.record_pause(rid, self.service("autopilot", "get", rid))

    def register_shared_worker(self, role="review"):
        from setup_workflow import scope_marker, WORKFLOW_VERSION
        aid, name, runtime = "smudge-" + role, role.capitalize() + "bot_smudge", "smudge-runtime"
        state, team = self.read("native.json"), self.read("team.json")
        for document in (state, team):
            document["workflow_version"] = WORKFLOW_VERSION
            document[role] = [aid]
        state.setdefault("embedded", {}).setdefault("pools", {})[role] = [
            dict(id=aid, name=name, runtime_id=runtime)]
        save(self.home / "native.json", state)
        save(self.home / "team.json", team)
        self.service.agents[aid] = dict(id=aid, name=name, runtime_id=runtime, owner_id="smudge",
            workspace_id="ws", status="idle", thinking_level="high", public_to_member_ids=["owner"],
            invocation_targets=["dispatch"], instructions=scope_marker(state, name, role))
        self.service.tasks[aid] = [dict(id=aid + "-run", issue_id="work", agent_id=aid, status="queued")]
        return aid

    def checkpoints(self):
        return sorted(path for path in (self.home / force_update.CACHE).iterdir() if path.is_dir())

    def manifest(self, directory):
        return json.loads((directory / "manifest.json").read_text(encoding="utf8"))

    def test_disabled_and_new_installation_have_no_io_or_api_effects(self):
        with patch.object(force_update, "_safe", side_effect=AssertionError("unexpected IO")):
            with execution_checkpoint("invalid", {}, self.service, enabled=False) as journal:
                self.assertIsNone(journal)
        empty = self.root / "empty"
        empty.mkdir()
        with execution_checkpoint(empty, self.scope, self.service, enabled=True) as journal:
            self.assertIsNone(journal)
        self.assertEqual(list(empty.iterdir()), [])

    def test_registered_foreign_review_pool_is_read_only_and_preserves_real_owner_and_permissions(self):
        aid = self.register_shared_worker()
        original = copy.deepcopy(self.service.agents[aid])
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            snapshot = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
            self.pause(journal)
            self.service.tasks[aid][0]["status"] = "running"
            self.service.work["metadata"]["mtw_ticket"] = "advanced-ticket"
        self.assertEqual(snapshot["agents"][aid]["owner_id"], "smudge")
        self.assertEqual(snapshot["agents"][aid]["thinking_level"], "high")
        self.assertEqual(snapshot["agents"][aid]["public_to_member_ids"], ["owner"])
        self.assertEqual(snapshot["agents"][aid]["invocation_targets"], ["dispatch"])
        self.assertEqual(snapshot["agent_runs"][aid][0]["status"], "queued")
        self.assertIn(aid, snapshot["read_only_agent_ids"])
        self.assertNotIn(aid, snapshot["managed_agent_ids"])
        self.assertEqual(snapshot["config"]["team.json"]["review"], [aid])
        self.assertEqual(snapshot["config"]["native.json"]["embedded"]["pools"]["review"][0]["id"], aid)
        self.assertEqual(self.service.agents[aid], original)
        self.assertEqual(self.service.tasks[aid][0]["status"], "running")
        self.assertEqual(self.service.work["metadata"]["mtw_ticket"], "advanced-ticket")

    def test_foreign_pool_does_not_weaken_local_node_ownership_or_rule_recovery(self):
        aid = self.register_shared_worker("dev")
        self.service.agents["dispatch"]["owner_id"] = "smudge"
        with self.assertRaisesRegex(ValueError, "agent ownership changed"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("Local node owner changed")
        self.assertEqual(self.service.writes, [])
        self.service.agents["dispatch"]["owner_id"] = "owner"
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            self.pause(journal)
            self.service.rules["dev-rule"]["autopilot"].update(assignee_id=aid, updated_at="operator-migration")
            journal.record_pause("dev-rule", self.service("autopilot", "get", "dev-rule"))
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        self.assertNotIn(("dev-rule", "active"), self.service.writes)

    def test_foreign_pool_rejects_changed_workspace_name_runtime_or_scope(self):
        aid = self.register_shared_worker()
        original = copy.deepcopy(self.service.agents[aid])
        for field, changed in (("workspace_id", "other-workspace"), ("name", "other-node"),
                               ("runtime_id", "other-runtime"), ("instructions", "other-scope")):
            with self.subTest(field=field):
                self.service.agents[aid] = dict(original, **{field: changed})
                with self.assertRaisesRegex(ValueError, "team worker identity changed"):
                    with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                        self.fail("Unverified foreign identity")
        self.assertEqual(self.service.writes, [])

    def test_foreign_pool_requires_recorded_name_and_runtime_not_only_a_team_id(self):
        aid = self.register_shared_worker()
        state = self.read("native.json")
        state["embedded"]["pools"].clear()
        save(self.home / "native.json", state)
        with self.assertRaisesRegex(ValueError, "team worker identity changed"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("Unknown foreign node must not be adopted")
        self.assertEqual(self.service.agents[aid]["owner_id"], "smudge")

    def test_idle_agent_queued_and_non_issue_dispatch_runs_are_snapshotted(self):
        self.service.agents["dispatch"]["status"] = "idle"
        self.service.runs[0]["status"] = "queued"
        self.service.runs.extend([
            dict(id="dispatch-run", status="dispatched", agent_id="dispatch", autopilot_id="dev-rule"),
            dict(id="old-run", status="completed", agent_id="dispatch")])
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            snapshot = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
        self.assertEqual([(run["id"], run["status"]) for run in snapshot["agent_runs"]["dispatch"]],
                         [("run-1", "queued"), ("dispatch-run", "dispatched")])
        self.assertEqual(snapshot["issues"]["work"]["runs"][0]["status"], "queued")

    def test_member_only_installation_backs_up_working_and_queued_runs_without_control_authority(self):
        (self.home / "native.json").unlink()
        (self.home / "team.json").unlink()
        member = dict(self.scope, member="alice", agents=self.state["agents"])
        save(self.home / "local-node-alice.json", member)
        save(self.home / "set.json", dict(self.scope, member="alice"))
        self.service.runs.append(dict(id="queued-run", issue_id="work", status="queued", agent_id="dispatch"))
        def member_api(*args):
            if args[:2] == ("issue", "list") or args[0] == "autopilot" or args[:3] == ("issue", "get", "control"):
                raise AssertionError("Member checkpoint has no CONTROL/board authority")
            return self.service(*args)
        with execution_checkpoint(self.home, self.scope, member_api, enabled=True) as journal:
            self.assertIsNotNone(journal)
            snapshot = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
            member["agents"][0]["model"] = "new-model"
            save(self.home / "local-node-alice.json", member)
            self.service.work["metadata"]["mtw_native_claim"] = "advanced-claim"
            self.service.runs[0]["status"] = "completed"
        self.assertEqual(snapshot["control"], {})
        self.assertEqual(snapshot["autopilots"], {})
        self.assertEqual([run["status"] for run in snapshot["agent_runs"]["dispatch"]], ["running", "queued"])
        self.assertEqual(snapshot["issues"]["work"]["metadata"]["mtw_native_claim"], "claim-1")
        self.assertEqual(self.read("local-node-alice.json")["agents"][0]["model"], "new-model")
        self.assertEqual(self.service.work["metadata"]["mtw_native_claim"], "advanced-claim")
        self.assertFalse((self.home / "native.json").exists())
        self.assertEqual(self.service.runs[0]["status"], "completed")

    def test_member_manifest_scope_is_verified_before_writes(self):
        (self.home / "native.json").unlink()
        (self.home / "team.json").unlink()
        save(self.home / "local-node-alice.json", dict(self.scope, branch="other-branch", agents=self.state["agents"]))
        with self.assertRaisesRegex(ValueError, "local node configuration changed scope"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("Member manifest belongs to another scope")
        self.assertEqual(self.service.writes, [])

    def test_unconfirmed_managed_mutation_stays_pending_until_its_paused_receipt_is_confirmed(self):
        with self.assertRaisesRegex(ValueError, "lost write response"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                journal.record_mutation("dev-rule")
                self.service.rules["dev-rule"]["autopilot"].update(description="new definition", updated_at="new")
                raise ValueError("lost write response")
        self.assertFalse(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.manifest(journal.directory)["recovery"]["pending"], ["dev-rule"])
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        journal.record_pause("dev-rule", self.service("autopilot", "get", "dev-rule"))
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
            self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["description"], "new definition")

    def test_expected_definition_write_reconciles_on_reentry_without_replaying_it(self):
        with self.assertRaisesRegex(ValueError, "lost response"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                journal.record_mutation("dev-rule", expected={"rule": {"description": "new definition"}})
                self.service.rules["dev-rule"]["autopilot"].update(description="new definition", updated_at="new")
                raise ValueError("lost response")
        self.assertFalse(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
            self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertTrue(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["description"], "new definition")
        self.assertEqual(self.service.writes, [("dev-rule", "paused"), ("dev-rule", "active")])

    def test_expected_trigger_update_add_delete_reconcile_only_the_exact_recorded_change(self):
        trigger = self.service.rules["dev-rule"]["triggers"][0]
        trigger["owner_id"] = "owner"
        added = dict(id="new-trigger", autopilot_id="dev-rule", owner_id="owner", kind="schedule",
                     cron_expression="*/9 * * * *", timezone="Asia/Shanghai", enabled=True)
        cases = [
            ({"trigger_update": {"id": trigger["id"], "cron_expression": "*/7 * * * *"}},
             lambda detail: detail["triggers"][0].update(cron_expression="*/7 * * * *")),
            ({"trigger_add": {key: added[key] for key in ("kind", "cron_expression", "timezone", "enabled")}},
             lambda detail: detail["triggers"].append(copy.deepcopy(added))),
            ({"trigger_delete": "new-trigger"}, lambda detail: detail["triggers"].pop()),
        ]
        for expected, mutate in cases:
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(ValueError, "lost response"):
                    with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                        self.pause(journal)
                        journal.record_mutation("dev-rule", expected=expected)
                        mutate(self.service.rules["dev-rule"])
                        self.service.rules["dev-rule"]["autopilot"]["updated_at"] = "managed-write"
                        raise ValueError("lost response")
                self.assertFalse(self.manifest(journal.directory)["settled"])
                with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                    self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
                self.assertTrue(self.manifest(journal.directory)["settled"])
        self.assertEqual(len(self.service.rules["dev-rule"]["triggers"]), 1)
        self.assertEqual(self.service.rules["dev-rule"]["triggers"][0]["cron_expression"], "*/7 * * * *")

    def test_uncertain_write_with_operator_drift_is_not_mistaken_for_expected_change(self):
        with self.assertRaisesRegex(ValueError, "lost response"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                journal.record_mutation("dev-rule", expected={"rule": {"description": "new definition"}})
                self.service.rules["dev-rule"]["autopilot"].update(
                    description="new definition", title="operator decision", updated_at="operator")
                raise ValueError("lost response")
        with self.assertRaisesRegex(RuntimeError, "recovery incomplete"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("Unverified operator changes must prevent a new update")
        self.assertFalse(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["title"], "operator decision")

    def test_uncertain_write_that_never_arrived_can_restore_scheduling_on_reentry(self):
        with self.assertRaisesRegex(ValueError, "request never arrived"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                journal.record_mutation("dev-rule", expected={"rule": {"description": "not applied"}})
                raise ValueError("request never arrived")
        self.assertFalse(self.manifest(journal.directory)["settled"])
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
            self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertTrue(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["description"], "managed instructions")

    def test_snapshot_precedes_write_and_busy_business_progress_is_not_rolled_back(self):
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            before = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
            self.assertEqual(before["agents"]["dispatch"]["status"], "working")
            self.assertEqual(before["issues"]["work"]["metadata"]["mtw_native_claim"], "claim-1")
            self.pause(journal)
            self.service.work["metadata"].update(mtw_ticket="ticket-2", mtw_native_claim="claim-2", mtw_merged="sha")
            self.service.runs[0]["status"] = "completed"
            self.service.control["metadata"].pop(MERGE_SLOT_KEY)
            self.service.rules["dev-rule"]["triggers"][0]["next_run_at"] = "naturally advanced"
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertEqual(self.service.work["metadata"]["mtw_ticket"], "ticket-2")
        self.assertEqual(self.service.runs[0]["status"], "completed")
        self.assertNotIn(MERGE_SLOT_KEY, self.service.control["metadata"])
        self.assertEqual(self.service.rules["dev-rule"]["triggers"][0]["next_run_at"], "naturally advanced")
        self.assertEqual(self.manifest(journal.directory)["phase"], "completed")
        self.assertNotIn("paused_for_update_ids", self.read("native.json"))
        self.assertNotIn("ticket-1", self.output.getvalue())

    def test_failure_restores_only_our_pause_and_keeps_partial_resources_and_configuration(self):
        with self.assertRaisesRegex(ValueError, "original update failure"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                self.pause(journal, "qa-rule")  # Originally manually paused: not eligible.
                state = self.read("native.json")
                state["new_setting"] = "partial forward configuration"
                save(self.home / "native.json", state)
                ledger = self.read("resources.json")
                ledger["created"].append(dict(kind="agent", id="new-agent", name="new node"))
                save(self.home / "resources.json", ledger)
                self.service.work["metadata"]["mtw_consumed"] = "ticket-1"
                raise ValueError("original update failure")
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertEqual(self.service.rules["qa-rule"]["autopilot"]["status"], "paused")
        self.assertEqual(self.read("native.json")["new_setting"], "partial forward configuration")
        self.assertEqual(self.read("resources.json")["created"][0]["id"], "new-agent")
        self.assertEqual(self.service.work["metadata"]["mtw_consumed"], "ticket-1")
        self.assertEqual(self.manifest(journal.directory)["phase"], "failed")
        self.assertTrue(self.manifest(journal.directory)["settled"])

    def test_fresh_operator_hold_and_manual_pause_are_preserved(self):
        for decision in ("hold", "pause"):
            with self.subTest(decision=decision):
                self.service.rules["dev-rule"]["autopilot"]["status"] = "active"
                self.service.control["metadata"].pop("mtw_native_operator_hold", None)
                with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                    self.pause(journal)
                    if decision == "hold":
                        self.service.control["metadata"]["mtw_native_operator_hold"] = "operator"
                    else:
                        self.service("autopilot", "update", "dev-rule", "--status", "paused")
                self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
                self.assertNotIn("paused_for_update_ids", self.read("native.json"))
                self.assertIn("dev-rule", self.manifest(journal.directory)["recovery"]["preserved"])

    def test_changed_ownership_and_control_identity_never_resume_foreign_rules(self):
        for change in ("owner", "control"):
            with self.subTest(change=change):
                self.service.rules["dev-rule"]["autopilot"].update(status="active", created_by_id="owner")
                self.service.control["description"] = control_description(scope_digest(self.scope))
                with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                    self.pause(journal)
                    if change == "owner":
                        self.service.rules["dev-rule"]["autopilot"]["created_by_id"] = "other-owner"
                    else:
                        self.service.control["description"] = "other controller"
                self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")

    def test_failed_recovery_keeps_original_error_and_reentry_recovers_before_new_snapshot(self):
        self.service.fail_resume = True
        with self.assertRaisesRegex(ValueError, "original failure") as caught:
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                raise ValueError("original failure")
        self.assertTrue(any("recovery incomplete" in note.lower() for note in caught.exception.__notes__))
        saved = self.manifest(journal.directory)
        self.assertFalse(saved["settled"])
        self.assertEqual(saved["recovery"]["pending"], ["dev-rule"])
        self.service.fail_resume = False
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as next_journal:
            self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
            before = json.loads((next_journal.directory / "snapshot.json").read_text(encoding="utf8"))
            self.assertEqual(before["autopilots"]["dev-rule"]["autopilot"]["status"], "active")
        self.assertTrue(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.manifest(journal.directory)["phase"], "failed")

    def test_process_interruption_reentry_recovers_a_durable_pause_receipt(self):
        class ProcessLost(BaseException):
            pass
        real_recover = force_update.ExecutionCheckpoint.recover
        with patch.object(force_update.ExecutionCheckpoint, "recover", side_effect=ProcessLost):
            with self.assertRaises(ProcessLost):
                with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                    self.pause(journal)
        self.assertIsNone(active_checkpoint(self.home))
        self.assertFalse(self.manifest(journal.directory)["settled"])
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
            self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertTrue(self.manifest(journal.directory)["settled"])
        self.assertIs(force_update.ExecutionCheckpoint.recover, real_recover)

    def test_interrupted_first_manifest_write_is_recorded_without_replaying_business_work(self):
        root = self.home / force_update.CACHE
        root.mkdir()
        interrupted = root / ("f" * 32)
        interrupted.mkdir()
        (interrupted / ".write-abcd1234.tmp").write_text("partial manifest", encoding="utf8")
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
            pass
        old = self.manifest(interrupted)
        self.assertEqual(old["phase"], "snapshot_failed")
        self.assertTrue(old["settled"])
        self.assertEqual(old["failure"]["type"], "InterruptedSnapshot")
        self.assertEqual(self.service.work["metadata"]["mtw_ticket"], "ticket-1")
        self.assertEqual(self.service.writes, [])

    def test_unacknowledged_pause_remains_pending_and_blocks_next_update(self):
        with self.assertRaisesRegex(RuntimeError, "recovery incomplete"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                state = self.read("native.json")
                state["paused_for_update_ids"] = ["dev-rule"]
                save(self.home / "native.json", state)
                journal.record_pause("dev-rule", self.service("autopilot", "get", "dev-rule"))
                self.service("autopilot", "update", "dev-rule", "--status", "paused")
        with self.assertRaisesRegex(RuntimeError, "recovery incomplete"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("must not start a second update")
        self.assertEqual(len(self.checkpoints()), 1)
        self.assertFalse(self.manifest(journal.directory)["settled"])

    def test_unversioned_pause_receipt_cannot_override_a_later_manual_pause(self):
        with self.assertRaisesRegex(RuntimeError, "recovery incomplete"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                self.service.rules["dev-rule"]["autopilot"].pop("updated_at")
                journal.record_pause("dev-rule", self.service("autopilot", "get", "dev-rule"))
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        self.assertFalse(self.manifest(journal.directory)["settled"])

    def test_nested_and_parallel_contexts_share_one_checkpoint_and_receipts(self):
        failures = []
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as outer:
            with execution_checkpoint(self.home, dict(self.scope, ignored="dynamic config"), self.service,
                                      enabled=True) as inner:
                self.assertIs(outer, inner)
            def work():
                try:
                    with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as child:
                        self.assertIs(child, outer)
                        self.pause(child)
                except BaseException as error:
                    failures.append(error)
            thread = threading.Thread(target=work)
            thread.start()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "paused")
        self.assertEqual(len(self.checkpoints()), 1)
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")

    def test_sensitive_files_fields_and_old_releases_are_not_copied(self):
        for name in (".env", "feishu-notify.json", "task-environment.json", "auth.json"):
            (self.home / name).write_text("LOCAL-SECRET", encoding="utf8")
        release = self.home / "releases" / "old-release"
        release.mkdir(parents=True)
        (release / "old.py").write_text("RELEASE-NOT-COPIED", encoding="utf8")
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            snapshot = (journal.directory / "snapshot.json").read_text(encoding="utf8")
        for secret in ("LOCAL-SECRET", "AUTH-SECRET", "REMOTE-SECRET", "WEBHOOK-SECRET",
                       "CONTROL-SECRET", "ISSUE-SECRET", "RUN-SECRET", "RELEASE-NOT-COPIED", "private output"):
            self.assertNotIn(secret, snapshot)
        self.assertEqual((release / "old.py").read_text(encoding="utf8"), "RELEASE-NOT-COPIED")
        self.assertEqual(json.loads(snapshot)["instructions"]["skills/Dispatchbot/SKILL.md"], "old local instructions")
        if os.name != "nt":
            self.assertEqual(journal.directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual((journal.directory / "snapshot.json").stat().st_mode & 0o777, 0o600)

    def test_current_pinned_config_shared_legacy_config_and_release_references_are_preserved(self):
        from dispatch_snapshot import write_config
        version = "a" * 24
        configuration = dict(self.scope, native_scope=scope_digest(self.scope), unified_intake=True,
                             dispatcher_agent="dispatch", pools={"dev": [{"id": "dispatch"}]})
        pinned = write_config(self.home, configuration)
        legacy = dict(configuration, dispatcher_agent="legacy-dispatch")
        save(self.home / "dispatch-config.json", legacy)
        state = self.read("native.json")
        state["embedded"] = configuration
        save(self.home / "native.json", state)
        self.service.agents["dispatch"]["instructions"] = str(self.home / "releases" / version / "scripts")
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            snapshot = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
        self.assertEqual(snapshot["config"][pinned.relative_to(self.home).as_posix()], configuration)
        self.assertEqual(snapshot["config"]["dispatch-config.json"], legacy)
        self.assertEqual(snapshot["release_references"], [str(self.home / "releases" / version)])
        self.assertEqual(json.loads(pinned.read_text(encoding="utf8")), configuration)
        self.assertEqual(self.read("dispatch-config.json"), legacy)

    def test_confirmed_managed_assignee_migration_can_resume_after_a_later_failure(self):
        self.service.agents["explore"] = dict(id="explore", owner_id="owner", workspace_id="ws", status="idle")
        with self.assertRaisesRegex(ValueError, "later update failed"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
                self.pause(journal)
                state = self.read("native.json")
                state["agents"].append(dict(agent_id="explore", role="Explorebot"))
                save(self.home / "native.json", state)
                self.service.rules["dev-rule"]["autopilot"].update(assignee_id="explore", updated_at="migration")
                journal.record_pause("dev-rule", self.service("autopilot", "get", "dev-rule"))
                raise ValueError("later update failed")
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["status"], "active")
        self.assertEqual(self.service.rules["dev-rule"]["autopilot"]["assignee_id"], "explore")

    def test_snapshot_failure_is_durable_and_does_not_allow_online_writes(self):
        self.service.agents["dispatch"]["owner_id"] = "other-owner"
        with self.assertRaisesRegex(ValueError, "agent ownership changed"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("snapshot failure must precede permission to update")
        manifest = self.manifest(self.checkpoints()[0])
        self.assertEqual(manifest["phase"], "snapshot_failed")
        self.assertTrue(manifest["settled"])
        self.assertEqual(manifest["failure"]["type"], "ValueError")
        self.assertEqual(self.service.writes, [])

    def test_checkpoint_cache_is_ignored_before_the_first_snapshot_and_rejects_modified_ignore(self):
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
            self.assertEqual((self.home / force_update.CACHE / ".gitignore").read_bytes(), b"*\n")
        (self.home / force_update.CACHE / ".gitignore").write_text("unsafe", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "ignore file changed"):
            with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                self.fail("altered ignore policy must block snapshot creation")

    def test_merge_slot_issue_is_snapshotted_even_after_it_leaves_active_listing(self):
        self.service.list_work = False
        self.service.work["status"] = "done"
        self.service.agents["dispatch"]["status"] = "idle"
        with execution_checkpoint(self.home, self.scope, self.service, enabled=True) as journal:
            snapshot = json.loads((journal.directory / "snapshot.json").read_text(encoding="utf8"))
        self.assertEqual(snapshot["issues"]["work"]["metadata"]["mtw_ticket"], "ticket-1")

    def test_redirected_snapshot_root_and_instruction_directory_are_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        for target in (self.home / force_update.CACHE, self.home / "skills" / "Dispatchbot"):
            with self.subTest(target=target.name):
                if target.exists():
                    (target / "SKILL.md").unlink()
                    target.rmdir()
                try:
                    target.symlink_to(outside, target_is_directory=True)
                except OSError:
                    if os.name != "nt":
                        raise
                    subprocess.run(["cmd", "/c", "mklink", "/J", str(target), str(outside)],
                                   check=True, capture_output=True)
                try:
                    with self.assertRaisesRegex(ValueError, "Redirected"):
                        with execution_checkpoint(self.home, self.scope, self.service, enabled=True):
                            self.fail("redirected cache must not be used")
                    self.assertEqual(list(outside.iterdir()), [])
                    self.assertEqual(self.service.writes, [])
                finally:
                    if target.is_symlink():
                        target.unlink()
                    else:
                        target.rmdir()


if __name__ == "__main__":
    unittest.main()
