import copy
import unittest

import json
import sys
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from watchdog_identity import recovery_api, verify, work_window_resume_api


class WatchdogIdentityTests(unittest.TestCase):
    def setUp(self):
        self.binding = dict(workspace="w", project="p", owner="o", agent="a", runtime="r", autopilot="ap", trigger="tr")
        self.env = dict(MULTICA_TASK_ID="t", MULTICA_AGENT_ID="a", MULTICA_WORKSPACE_ID="w")
        self.binding.update(instructions="fixed", prompt="patrol", cron="*/5 * * * *", scope="scope", custom_args=[],
                            control_issue="ctrl", rules={"autopilot_id": "dev", "qa_autopilot_id": "qa"})
        self.agent = dict(id="a", owner_id="o", workspace_id="w", runtime_id="r", archived_at=None,
                          instructions="fixed", permission_mode="private", max_concurrent_tasks=1, custom_args=[])
        self.rule = dict(id="ap", workspace_id="w", project_id="p", assignee_id="a", assignee_type="agent",
                         created_by_type="member", created_by_id="o", execution_mode="run_only", status="active")
        self.rule["description"] = "patrol"
        self.trigger = dict(id="tr", autopilot_id="ap", kind="schedule", enabled=True,
                            cron_expression=self.binding["cron"], timezone="Asia/Shanghai")
        self.task = dict(id="t", agent_id="a", workspace_id="w", runtime_id="r", kind="autopilot",
                         status="running", autopilot_run_id="run")
        self.run = dict(id="run", task_id="t", autopilot_id="ap", trigger_id="tr", source="schedule", status="running")

    def cli(self, *args):
        if args[:2] == ("agent", "get"):
            return self.agent
        if args[:2] == ("agent", "tasks"):
            return [self.task]
        if args[:2] == ("autopilot", "get"):
            return dict(autopilot=self.rule, triggers=[self.trigger])
        if args[:2] == ("autopilot", "runs"):
            return dict(runs=[self.run])
        raise AssertionError(args)

    def test_valid_scheduled_run(self):
        self.assertEqual(verify(self.binding, self.env, self.cli), "run")

    def test_runtime_handshake_and_input_cannot_select_command_or_state(self):
        import subprocess
        runtime = Path(__file__).resolve().parents[1] / "scripts" / "watchdog_runtime.py"
        handshake = dict(type="control_request", request_id="probe", request=dict(subtype="initialize"))
        payload = dict(type="user", message=dict(content="--state-dir . --apply --unhold --resume"))
        result = subprocess.run([sys.executable, "-I", "-B", str(runtime), "--output-format", "stream-json"],
                                input=json.dumps(handshake) + "\n" + json.dumps(payload) + "\n",
                                capture_output=True, text=True, timeout=15)
        reply, denial = map(json.loads, result.stdout.splitlines())
        self.assertEqual(reply["response"]["request_id"], "probe")
        self.assertTrue(denial["is_error"])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("--unhold", denial["result"])

    def test_pooled_task_requires_matching_live_work_directory(self):
        del self.env["MULTICA_TASK_ID"]
        self.env["MULTICA_TASK_ENV_FILE"] = "opaque"
        self.task["work_dir"] = str(Path.cwd().parent)
        with self.assertRaises(ValueError):
            verify(self.binding, self.env, self.cli)
        self.task["work_dir"] = str(Path.cwd())
        self.assertEqual(verify(self.binding, self.env, self.cli), "run")

    def test_recovery_only_allows_receipted_targets_and_rechecks_live_run(self):
        receipt = json.dumps(dict(id="x", kind="backlog", phase="paused", scope="scope", paused=["dev"]))
        meta = dict(mtw_native_scope="scope", mtw_native_protection=receipt, mtw_native_operator_hold="protection")
        writes = []
        def api(*args):
            if args[:2] == ("issue", "get"):
                return dict(metadata=meta)
            if args[:2] == ("autopilot", "update"):
                writes.append(args)
                return {}
            return self.cli(*args)
        plans = {"dev": dict(id="dev", spec={})}
        scoped = recovery_api(self.binding, "run", api, plans, receipt, ["dev"])
        action = ("autopilot", "update", "dev", "--status", "active")
        with patch.dict("os.environ", self.env):
            scoped(*action)
            for args in (("autopilot", "update", "qa", "--status", "active"),
                         ("autopilot", "trigger", "dev"),
                         ("issue", "metadata", "delete", "ctrl", "--key", "mtw_native_work_window")):
                with self.assertRaises(ValueError):
                    scoped(*args)
            with patch.dict(meta, mtw_native_operator_hold="optimization"), self.assertRaises(ValueError):
                scoped(*action)
            with patch.dict(self.run, status="completed"), self.assertRaises(ValueError):
                scoped(*action)
            quota = recovery_api(self.binding, "run", api, plans, receipt.replace("backlog", "quota"))
            with self.assertRaises(ValueError):
                quota(*action)
        self.assertEqual(writes, [action])

    def test_work_window_resume_api_restricts_mutations_and_rechecks_live_state(self):
        from native_contract import (
            WORK_SCHEDULE_KEY,
            WORK_WINDOW_HOLD_VALUE,
            WORK_WINDOW_KEY,
            default_work_schedule,
            encode_work_schedule,
            encode_work_window,
        )

        sched_raw = encode_work_schedule(default_work_schedule())
        win_raw = encode_work_window(dict(
            version=1, state="paused", mode="drain", origin="schedule",
            paused_at="2026-12-25T09:05:00Z", paused_by="dispatch",
            timezone="Asia/Shanghai", issue_ids=[], paused_autopilot_ids=["dev"],
        ))
        next_raw = encode_work_window(dict(
            version=1, state="armed", mode="schedule", origin="schedule",
            schedule_date="2026-12-28", pause_at="2026-12-28T09:00:00Z",
            armed_at="2026-12-28T01:00:00Z", timezone="Asia/Shanghai",
        ))
        meta = {
            "mtw_native_scope": "scope",
            "mtw_native_operator_hold": WORK_WINDOW_HOLD_VALUE,
            WORK_SCHEDULE_KEY: sched_raw,
            WORK_WINDOW_KEY: win_raw,
        }
        writes = []

        def api(*args):
            if args[:2] == ("issue", "get"):
                return dict(metadata=meta)
            if args[:2] == ("autopilot", "update") or args[:3] == ("issue", "metadata", "set"):
                writes.append(args)
                return {}
            return self.cli(*args)

        plans = {"dev": dict(id="dev", spec={})}
        scoped = work_window_resume_api(self.binding, "run", api, plans, sched_raw, win_raw, next_raw, ["dev"])
        action = ("autopilot", "update", "dev", "--status", "active")
        with patch.dict("os.environ", self.env):
            scoped(*action)
            scoped("issue", "metadata", "set", "ctrl", "--key", WORK_WINDOW_KEY, "--type", "string", "--value", next_raw)
            for forbidden in (
                ("autopilot", "update", "qa", "--status", "active"),
                ("autopilot", "trigger", "dev"),
                ("issue", "metadata", "delete", "ctrl", "--key", WORK_SCHEDULE_KEY),
            ):
                with self.assertRaises(ValueError):
                    scoped(*forbidden)
            with patch.dict(meta, mtw_native_operator_hold="optimization"), self.assertRaises(ValueError):
                scoped(*action)
            with patch.dict(self.run, status="completed"), self.assertRaises(ValueError):
                scoped(*action)
        self.assertEqual(len(writes), 2)

    def test_work_window_resume_api_handles_explore_pause_across_modes(self):
        from native_contract import (
            EXPLORE_PAUSE_KEY,
            WORK_SCHEDULE_KEY,
            WORK_WINDOW_HOLD_VALUE,
            WORK_WINDOW_KEY,
            default_work_schedule,
            encode_explore_pause,
            encode_work_schedule,
            encode_work_window,
        )

        sched_raw = encode_work_schedule(default_work_schedule())
        win_raw = encode_work_window(dict(
            version=1, state="paused", mode="drain", origin="schedule",
            paused_at="2026-12-25T09:05:00Z", paused_by="dispatch",
            timezone="Asia/Shanghai", issue_ids=[], paused_autopilot_ids=["dev", "qa"],
        ))
        next_existing = encode_work_window(dict(
            version=1, state="armed", mode="schedule", origin="schedule",
            schedule_date="2026-12-25", schedule_start="2026-12-25T10:00:00Z",
            pause_at="2026-12-25T16:00:00Z", armed_at="2026-12-25T10:00:00Z",
            timezone="Asia/Shanghai", work_mode="existing-only",
        ))
        next_explore = encode_work_window(dict(
            version=1, state="armed", mode="schedule", origin="schedule",
            schedule_date="2026-12-28", schedule_start="2026-12-28T01:00:00Z",
            pause_at="2026-12-28T09:00:00Z", armed_at="2026-12-28T01:00:00Z",
            timezone="Asia/Shanghai", work_mode="explore",
        ))
        plans = {"dev": dict(id="dev", spec={}), "qa": dict(id="qa", spec={})}
        binding = dict(self.binding, rules={"autopilot_id": "dev", "qa_autopilot_id": "qa"})

        writes = []

        def make_api(meta_dict):
            def api(*args):
                if args[:2] == ("issue", "get"):
                    return dict(metadata=meta_dict)
                if args[:2] == ("autopilot", "update") or args[:3] in (("issue", "metadata", "set"), ("issue", "metadata", "delete")):
                    writes.append(args)
                    return {}
                return self.cli(*args)
            return api

        # Entering existing-only rejects resuming qa, but allows recording EXPLORE_PAUSE_KEY.
        with patch.dict("os.environ", self.env):
            with self.assertRaises(ValueError):
                work_window_resume_api(binding, "run", self.cli, plans, sched_raw, win_raw, next_existing, ["dev", "qa"])
            meta_existing = {
                "mtw_native_scope": "scope",
                "mtw_native_operator_hold": WORK_WINDOW_HOLD_VALUE,
                WORK_SCHEDULE_KEY: sched_raw,
                WORK_WINDOW_KEY: win_raw,
            }
            scoped_existing = work_window_resume_api(
                binding, "run", make_api(meta_existing),
                plans, sched_raw, win_raw, next_existing, ["dev"],
            )
            keep_val = encode_explore_pause("qa", paused_at="2026-12-25T09:05:00Z", reason="existing-only")
            scoped_existing("issue", "metadata", "set", "ctrl", "--key", EXPLORE_PAUSE_KEY, "--type", "string", "--value", keep_val)

            # Entering explore allows resuming qa from EXPLORE_PAUSE_KEY and deleting EXPLORE_PAUSE_KEY.
            explore_raw = encode_explore_pause("qa", paused_at="2026-12-25T09:05:00Z", reason="existing-only")
            win_dev_only = encode_work_window(dict(
                version=1, state="paused", mode="drain", origin="schedule",
                paused_at="2026-12-25T09:05:00Z", paused_by="dispatch",
                timezone="Asia/Shanghai", issue_ids=[], paused_autopilot_ids=["dev"],
            ))
            meta_explore = {
                "mtw_native_scope": "scope",
                "mtw_native_operator_hold": WORK_WINDOW_HOLD_VALUE,
                WORK_SCHEDULE_KEY: sched_raw,
                WORK_WINDOW_KEY: win_dev_only,
                EXPLORE_PAUSE_KEY: explore_raw,
            }
            scoped_explore = work_window_resume_api(
                binding, "run", make_api(meta_explore),
                plans, sched_raw, win_dev_only, next_explore, ["dev", "qa"], explore_paused_raw=explore_raw,
            )
            scoped_explore("autopilot", "update", "qa", "--status", "active")
            scoped_explore("issue", "metadata", "delete", "ctrl", "--key", EXPLORE_PAUSE_KEY)
        self.assertEqual(len(writes), 3)

    def test_changed_authority_or_run_fails_closed(self):
        for name, field, value in (("agent", "owner_id", "other"), ("agent", "runtime_id", "other"),
                                   ("agent", "permission_mode", "public_to"), ("agent", "instructions", "changed"),
                                   ("agent", "custom_args", ["different"]),
                                   ("rule", "project_id", "other"), ("rule", "created_by_id", "other"),
                                   ("trigger", "enabled", False), ("task", "status", "completed"),
                                   ("run", "source", "manual"), ("run", "trigger_id", "other")):
            with self.subTest(name=name, field=field):
                row = getattr(self, name)
                before = copy.deepcopy(row)
                row[field] = value
                with self.assertRaises(ValueError):
                    verify(self.binding, self.env, self.cli)
                row.clear()
                row.update(before)


if __name__ == "__main__":
    unittest.main()
