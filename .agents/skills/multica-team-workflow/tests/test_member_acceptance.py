"""Observable acceptance lifecycle and evidence failures, with no live service calls."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import member_acceptance as acceptance
import runtime_bundle


class Service:
    def __init__(self, nodes):
        self.agents = {n["agent"]: dict(id=n["agent"], name=n["agent"], workspace_id="ws", owner_id="member",
            runtime_id=n["runtime"], status="idle", model="fixed", instructions="fixed") for n in nodes}
        self.rules, self.archived, self.triggers = {}, {}, {}
        self.runs, self.tasks, self.messages = {}, {}, {}
        self.writes = []
        self.lost_create = self.lost_trigger = self.drift_on_create = False

    def __call__(self, *args, json_output=True):
        op = args[:2]
        if op == ("agent", "get"):
            return copy.deepcopy(self.agents[args[2]])
        if op == ("agent", "tasks"):
            return [copy.deepcopy(t) for t in self.tasks.values() if t["agent_id"] == args[2]]
        if op == ("autopilot", "list"):
            return dict(autopilots=list(copy.deepcopy(self.rules).values()), total=len(self.rules))
        if op == ("autopilot", "get"):
            rid = args[2]
            rule = self.rules[rid] if rid in self.rules else self.archived[rid]
            return dict(autopilot=copy.deepcopy(rule), triggers=copy.deepcopy(self.triggers.get(rid, [])), collaborators=[])
        if op == ("autopilot", "runs"):
            runs = self.runs.get(args[2], [])
            return dict(runs=copy.deepcopy(runs), total=len(runs))
        if op == ("issue", "run-messages"):
            return [copy.deepcopy(m) for m in self.messages.get(args[2], []) if m["seq"] > int(args[4])]
        self.writes.append(args)
        if op == ("autopilot", "create"):
            flags = dict(zip(args[2::2], args[3::2]))
            rid = "rule" + str(len(self.rules))
            self.rules[rid] = dict(id=rid, title=flags["--title"], description=flags["--description"],
                assignee_id=flags["--agent"], project_id="p", workspace_id="ws", created_by_id="owner",
                execution_mode="run_only", status="active", assignee_type="agent", subscribers=[])
            if self.drift_on_create:
                self.agents[flags["--agent"]]["model"] = "edited"
            if self.lost_create:
                raise RuntimeError("lost create acknowledgement")
            return self.rules[rid]
        if op == ("autopilot", "trigger"):
            rid = args[2]
            aid = self.rules[rid]["assignee_id"]
            tid = "task" + rid
            self.tasks[tid] = dict(id=tid, agent_id=aid, runtime_id=self.agents[aid]["runtime_id"],
                workspace_id="ws", issue_id=None, status="running", created_at="2027-01-02T01:00:00Z", completed_at=None)
            self.runs[rid] = [dict(id="run" + rid, task_id=tid, status="running", autopilot_id=rid, source="manual")]
            if self.lost_trigger:
                raise RuntimeError("lost trigger acknowledgement")
            return self.runs[rid][0]
        if op == ("autopilot", "update"):
            self.rules[args[2]]["status"] = args[4]
            return self.rules[args[2]]
        if op == ("autopilot", "delete"):
            if json_output:
                raise AssertionError("autopilot delete does not support --output json")
            rid = args[2]
            self.archived[rid] = dict(self.rules.pop(rid), status="archived")
            return f"Autopilot {rid} deleted."
        raise AssertionError(args)

    def complete(self, node):
        rid = node["rule"]
        run = self.runs[rid][0]
        tid = run["task_id"]
        run["status"] = self.tasks[tid]["status"] = "completed"
        self.tasks[tid]["completed_at"] = "2027-01-02T01:01:00Z"
        self.messages[tid] = trace(node, tid)


def receipt(node, task):
    return dict(schema="mtw-remote-runtime-smoke-v1", agent=node["agent"], challenge=node["challenge"],
        task=task, release=node["version"], release_dir=node["home"] + "/releases/" + node["version"],
        source_files=node["source_files"], module_sha256=node["module_sha256"],
        host_fingerprint="fake-host",
        checks={key: True for key in acceptance.CHECKS})


def trace(node, task, wrapper=False):
    result = []
    for kind, output in (("read", "skill"), ("prepare", "MTW_WORKER_READY " + node["version"]),
                         ("probe", acceptance.MARKER + json.dumps(receipt(node, task)))):
        if kind != "read":
            output += "\nMTW_ACCEPTANCE_EXIT " + kind + " 0\n"
        command = node["commands"][kind]
        if wrapper:
            command = shlex.join(["/bin/zsh", "-lc", shlex.join(["/bin/bash", "-c", command])])
        seq = len(result) + 1
        result.append(dict(type="tool_use", seq=seq, task_id=task, tool="exec_command", call_id=kind,
                           input=dict(command=command)))
        result.append(dict(type="tool_result", seq=seq+1, task_id=task, tool="exec_command", call_id=kind,
                           output=output, output_truncated=False))
    return result


class MemberAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home, self.evidence = self.root / "home", self.root / "evidence"
        self.home.mkdir()
        self.state = dict(workspace="ws", project="p", owner="owner")
        self.binding = dict(member_sync={"a": "signed"})
        (self.home / acceptance.BINDING).write_text(json.dumps(self.binding))
        self.nodes = [dict(agent="a", role="qa", name="qa", runtime="mac", version="a" * 24,
            home="/Users/test/Project With Spaces/cache", python="python3.13", skill="mtw-test",
            source_files=313, module_sha256={n: "b" * 64 for n in acceptance.MODULES})]
        self.api = Service(self.nodes)
        self.nodes[0]["settings"] = acceptance.snapshot(self.api.agents["a"])
        for target, value in (("api.cli", self.api), ("check_grant", lambda *a: None), ("require_operator", lambda *a: None)):
            mocked = patch("member_acceptance." + target, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        self.session = acceptance.Session(self.home, self.evidence, self.state, self.binding)

    def launched(self):
        self.session.start(self.nodes, True)
        return self.session.record["nodes"][0]

    def reopen(self):
        return acceptance.Session(self.home, self.evidence, self.state, self.binding)

    def test_preview_performs_no_remote_or_local_writes(self):
        result = self.session.start(self.nodes, False)
        self.assertFalse(result["apply"])
        self.assertEqual(self.api.writes, [])
        self.assertFalse(self.evidence.exists())

    def test_pending_then_completed_then_idempotent_finish(self):
        node = self.launched()
        pending = self.session.status()
        self.assertFalse(pending["passed"])
        self.assertIsNone(pending["nodes"][0]["error"])
        with self.assertRaisesRegex(ValueError, "Active acceptance"):
            self.session.finish(True)
        self.api.complete(node)
        self.assertTrue(self.session.status()["passed"])
        self.assertEqual(node["receipt"]["source_files"], 313)
        before = len(self.api.writes)
        self.assertFalse(self.session.finish(False)["apply"])
        self.assertEqual(len(self.api.writes), before)
        self.assertEqual(self.api.rules[node["rule"]]["status"], "active")
        self.assertTrue(self.session.finish(True)["passed"])
        self.assertNotIn(node["rule"], self.api.rules)
        report = json.loads((self.evidence / "acceptance.json").read_text(encoding="utf-8"))
        self.assertEqual(report["physical_hosts_observed"], 1)
        self.assertTrue(report["nodes"][0]["deleted"])
        self.assertEqual(report["nodes"][0]["rule"], node["rule"])
        self.assertEqual(report["nodes"][0]["command_exit_codes"], dict(prepare=0, probe=0))
        before = len(self.api.writes)
        resumed = self.reopen()
        self.assertTrue(resumed.status()["nodes"][0]["deleted"])
        self.assertTrue(resumed.finish(True)["passed"])
        self.assertEqual(json.loads((self.evidence / "acceptance.json").read_text(encoding="utf-8")), report)
        self.assertEqual(len(self.api.writes), before)

    def test_lost_trigger_is_read_back_without_retrigger(self):
        self.api.lost_trigger = True
        with self.assertRaises(RuntimeError):
            self.session.start(self.nodes, True)
        resumed = acceptance.Session(self.home, self.evidence, self.state, self.binding)
        node = resumed.record["nodes"][0]
        self.api.complete(node)
        self.assertTrue(resumed.finish(True)["passed"])
        with self.assertRaisesRegex(ValueError, "already exists"):
            resumed.start(self.nodes, True)
        self.assertEqual(sum(c[:2] == ("autopilot", "trigger") for c in self.api.writes), 1)

    def test_lost_create_is_reconciled_and_deleted_without_triggering(self):
        self.api.lost_create = True
        with self.assertRaises(RuntimeError):
            self.session.start(self.nodes, True)
        resumed = acceptance.Session(self.home, self.evidence, self.state, self.binding)
        self.assertFalse(resumed.finish(True)["passed"])
        self.assertNotIn("rule0", self.api.rules)
        self.assertFalse(self.reopen().finish(True)["passed"])
        self.assertEqual(sum(c[:2] == ("autopilot", "trigger") for c in self.api.writes), 0)

    def test_missing_task_after_trigger_does_not_authorize_cleanup_or_retrigger(self):
        self.api.lost_trigger = True
        with self.assertRaises(RuntimeError):
            self.session.start(self.nodes, True)
        with patch.dict(self.api.tasks, {}, clear=True), self.assertRaisesRegex(ValueError, "Active acceptance"):
            self.session.finish(True)
        self.assertEqual(self.api.rules["rule0"]["status"], "active")
        self.assertEqual(sum(c[:2] == ("autopilot", "trigger") for c in self.api.writes), 1)

    def test_late_receipt_recovers_the_bound_task_from_an_older_page(self):
        node = self.launched()
        self.api.complete(node)
        def pages(*args):
            if args[:2] == ("agent", "tasks") and "--before" not in args:
                return dict(tasks=[dict(id="newer")], has_more=True, next_cursor="older")
            return self.api(*args)
        with patch.object(acceptance.api, "cli", side_effect=pages):
            self.assertTrue(self.session.status()["passed"])
        self.assertEqual(sum(c[:2] == ("autopilot", "trigger") for c in self.api.writes), 1)

    def test_settings_changed_between_create_and_trigger_refuses_run(self):
        self.api.drift_on_create = True
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.session.start(self.nodes, True)
        self.assertFalse(self.api.tasks)

    def test_changed_enrollment_refuses_resume(self):
        self.launched()
        with self.assertRaisesRegex(ValueError, "authorization changed"):
            acceptance.Session(self.home, self.evidence, self.state, dict(changed=True))

    def test_concurrent_status_cannot_overwrite_launch_journal(self):
        from installation_lock import installation_lock
        self.evidence.mkdir()
        journal = self.evidence / "session.json"
        original = '{"phase":"trigger_intent","rule":"owned"}'
        journal.write_text(original)
        with installation_lock(self.home, "launch in progress"):
            proc = subprocess.run([sys.executable, "-B", str(Path(acceptance.__file__)), "status",
                "--state-dir", str(self.home), "--evidence-dir", str(self.evidence)],
                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Another administrator operation", proc.stderr)
        self.assertEqual(journal.read_text(), original)

    def test_invalid_receipt_never_passes_but_owned_rule_is_closed(self):
        node = self.launched()
        self.api.complete(node)
        tid = self.api.runs[node["rule"]][0]["task_id"]
        self.api.messages[tid][-1]["output"] = acceptance.MARKER + json.dumps(dict(receipt(node, tid), checks={}))
        result = self.session.finish(True)
        self.assertFalse(result["passed"])
        self.assertNotIn(node["rule"], self.api.rules)
        self.assertTrue(result["nodes"][0]["deleted"])
        self.assertTrue(result["nodes"][0]["error"])
        self.assertEqual(self.reopen().status()["nodes"], result["nodes"])

    def test_new_duplicate_execution_cannot_reuse_previous_terminal_state(self):
        node = self.launched()
        self.api.complete(node)
        self.assertTrue(self.session.status()["passed"])
        self.api.runs[node["rule"]].append(dict(id="extra", task_id="extra", status="running"))
        with self.assertRaisesRegex(ValueError, "Active acceptance"):
            self.session.finish(True)
        self.assertEqual(self.api.rules[node["rule"]]["status"], "active")

    def test_failed_run_is_cleaned_up_without_changing_the_result_or_other_rules(self):
        node = self.launched()
        rid = node["rule"]
        self.api.rules["other"] = dict(self.api.rules[rid], id="other", status="paused")
        self.api.rules["business"] = dict(self.api.rules[rid], id="business", title="mtw:Dispatchbot")
        keep = {k: copy.deepcopy(self.api.rules[k]) for k in ("other", "business")}
        run = self.api.runs[rid][0]
        task = self.api.tasks[run["task_id"]]
        run["status"] = task["status"] = "failed"
        task["completed_at"] = "2027-01-02T01:01:00Z"
        result = self.session.finish(True)
        self.assertFalse(result["passed"])
        self.assertTrue(result["nodes"][0]["deleted"])
        self.assertEqual(self.api.rules, keep)
        report = json.loads((self.evidence / "acceptance.json").read_text(encoding="utf-8"))
        self.assertFalse(report["passed"])
        self.assertEqual(report["nodes"][0]["task"]["status"], "failed")

    def test_finish_refuses_to_delete_when_a_run_appears_during_pause(self):
        node = self.launched()
        self.api.complete(node)
        rid = node["rule"]

        def concurrent_run(*args, **kwargs):
            response = self.api(*args, **kwargs)
            if args[:2] == ("autopilot", "update"):
                self.api.runs[rid].append(dict(id="late", task_id="late", autopilot_id=rid, status="running"))
            return response

        with patch.object(acceptance.api, "cli", side_effect=concurrent_run), self.assertRaises(ValueError):
            self.session.finish(True)
        self.assertIn(rid, self.api.rules)
        self.assertEqual(self.api.archived, {})

    def test_changed_or_shared_rules_are_never_cleaned_up(self):
        node = self.launched()
        self.api.complete(node)
        rid = node["rule"]
        rule = self.api.rules[rid]
        before = len(self.api.writes)
        for edit in (dict(id="different"), dict(description="edited"), dict(assignee_id="other"),
                     dict(project_id="other"), dict(subscribers=["another-user"])):
            with self.subTest(edit=edit), patch.dict(rule, edit), self.assertRaises(ValueError):
                self.session.finish(True)
        self.api.triggers[rid] = [dict(kind="schedule")]
        with self.assertRaises(ValueError):
            self.session.finish(True)
        self.assertEqual(len(self.api.writes), before)

    def test_unconfirmed_deletion_is_not_success_and_can_be_retried(self):
        node = self.launched()
        self.api.complete(node)

        def no_effect(*args, **kwargs):
            if args[:2] == ("autopilot", "delete"):
                return "deleted"
            return self.api(*args, **kwargs)

        with patch.object(acceptance.api, "cli", side_effect=no_effect), self.assertRaises(ValueError):
            self.session.finish(True)
        self.assertEqual(self.api.rules[node["rule"]]["status"], "paused")
        self.assertTrue(self.reopen().finish(True)["passed"])
        self.assertNotIn(node["rule"], self.api.rules)

    def test_lost_delete_reply_is_reconciled_without_repeating_the_write(self):
        node = self.launched()
        self.api.complete(node)

        def lost_reply(*args, **kwargs):
            response = self.api(*args, **kwargs)
            if args[:2] == ("autopilot", "delete"):
                raise RuntimeError("lost acknowledgement")
            return response

        with patch.object(acceptance.api, "cli", side_effect=lost_reply):
            self.assertTrue(self.session.finish(True)["passed"])
        self.assertEqual(self.api.rules, {})
        self.assertTrue(self.reopen().status()["nodes"][0]["deleted"])
        self.assertEqual(sum(call[:2] == ("autopilot", "delete") for call in self.api.writes), 1)

    def test_partial_inventory_cannot_confirm_cleanup(self):
        node = self.launched()
        self.api.complete(node)

        def partial(*args, **kwargs):
            if args[:2] == ("autopilot", "delete"):
                return "deleted"
            if args[:2] == ("autopilot", "list"):
                return dict(autopilots=[], total=1)
            return self.api(*args, **kwargs)

        with patch.object(acceptance.api, "cli", side_effect=partial), self.assertRaises(ValueError):
            self.session.finish(True)
        self.assertIn(node["rule"], self.api.rules)
        self.assertFalse(self.reopen().status()["nodes"][0]["deleted"])
        self.assertTrue(self.reopen().finish(True)["nodes"][0]["deleted"])

    def test_previously_archived_rule_is_not_updated_or_deleted_again(self):
        node = self.launched()
        self.api.complete(node)
        self.api("autopilot", "delete", node["rule"], json_output=False)
        before = len(self.api.writes)
        result = self.reopen().finish(True)
        self.assertTrue(result["passed"])
        self.assertTrue(result["nodes"][0]["deleted"])
        self.assertEqual(len(self.api.writes), before)

    def test_interrupted_cleanup_resumes_without_replaying_deletes_or_losing_evidence(self):
        second = dict(self.nodes[0], agent="b", name="dev", role="dev")
        self.nodes.append(second)
        self.api.agents["b"] = dict(self.api.agents["a"], id="b", name="b")
        second["settings"] = acceptance.snapshot(self.api.agents["b"])
        self.binding["member_sync"]["b"] = "signed"
        (self.home / acceptance.BINDING).write_text(json.dumps(self.binding))
        first = self.launched()
        self.api.complete(first)
        with self.assertRaises(ValueError):
            self.session.finish(True)
        self.assertEqual(len(self.api.rules), 2)
        self.api.complete(second)

        def interrupt(*args, **kwargs):
            response = self.api(*args, **kwargs)
            if args[:2] == ("autopilot", "delete"):
                raise KeyboardInterrupt
            return response

        with patch.object(acceptance.api, "cli", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.session.finish(True)
        self.assertEqual(len(self.api.rules), 1)
        self.assertTrue(self.reopen().finish(True)["passed"])
        self.assertEqual(self.api.rules, {})
        report = json.loads((self.evidence / "acceptance.json").read_text(encoding="utf-8"))
        self.assertEqual({row["agent"] for row in report["nodes"] if row["deleted"] and row["receipt"]}, {"a", "b"})
        deletes = [call[2] for call in self.api.writes if call[:2] == ("autopilot", "delete")]
        self.assertCountEqual(deletes, [first["rule"], second["rule"]])

    def test_controller_rejects_wrong_node_or_runtime_despite_valid_probe_output(self):
        node = self.launched()
        self.api.complete(node)
        task = self.api.tasks[self.api.runs[node["rule"]][0]["task_id"]]
        for key in ("agent_id", "runtime_id"):
            original = task[key]
            task[key] = "other"
            self.assertFalse(self.session.status()["passed"])
            task[key] = original
        self.assertTrue(self.session.status()["passed"])

    def test_other_owner_rule_is_never_modified(self):
        node = self.launched()
        self.api.complete(node)
        self.api.rules[node["rule"]]["created_by_id"] = "other"
        with self.assertRaises(ValueError):
            self.session.finish(True)
        self.assertEqual(self.api.rules[node["rule"]]["status"], "active")

    def test_transcript_accepts_quoting_but_rejects_changed_or_extra_commands(self):
        node = self.launched()
        self.assertEqual(acceptance.verify_messages(node, trace(node, "task", True), "task")["agent"], "a")
        for changed in (node["commands"]["probe"] + " ; echo forged", "cat /tmp/TaskEnv"):
            messages = trace(node, "task")
            messages[-2]["input"]["command"] = changed
            with self.assertRaisesRegex(ValueError, "command"):
                acceptance.verify_messages(node, messages, "task")

    def test_transparent_probe_source_and_quoted_delimiter_cannot_change(self):
        node = self.launched()
        expected = node["commands"]["probe"]
        self.assertIn("import sys", expected)
        self.assertNotIn("b64decode", expected)
        for changed in (expected.replace("assert ", "# assert "),
                        expected.replace("<<'MTW_MEMBER_ACCEPTANCE_PROBE'", "<<MTW_MEMBER_ACCEPTANCE_PROBE"),
                        expected + "\necho forged"):
            self.assertFalse(acceptance.same_command(changed, expected))

    def test_incomplete_wrong_identity_and_model_only_evidence_are_refused(self):
        node = self.launched()
        base = trace(node, "task")
        variants = []
        bad = copy.deepcopy(base); bad[-1]["output_truncated"] = True; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["type"] = "text"; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["output"] = acceptance.MARKER + json.dumps(dict(receipt(node, "task"), challenge="stale")); variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["output"] += "\n" + bad[-1]["output"]; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["task_id"] = "other"; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["seq"] = bad[-2]["seq"]; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["exit_code"] = 1; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["is_error"] = True; variants.append(bad)
        bad = copy.deepcopy(base); bad[-1]["output"] = bad[-1]["output"].replace("MTW_ACCEPTANCE_EXIT probe 0", ""); variants.append(bad)
        bad = copy.deepcopy(base); bad.append(dict(type="assistant", task_id="task", seq=7, tool_calls=[dict(name="exec_command")])); variants.append(bad)
        bad = copy.deepcopy(base); bad.append(dict(type="text", task_id="task", seq=7, content=[dict(type="tool_use")])); variants.append(bad)
        for messages in variants:
            with self.subTest(messages=messages[-1]), self.assertRaises(ValueError):
                acceptance.verify_messages(node, messages, "task")

    def test_real_probe_executes_from_immutable_release(self):
        files = runtime_bundle._files(runtime_bundle.SOURCE, use_cache=False)
        version = runtime_bundle._version(files)
        root = self.root / "releases" / version
        for name, body in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        (root / ".mtw-release").write_text(version, encoding="ascii")
        node = dict(self.nodes[0], python=sys.executable, home=self.root.as_posix(), version=version)
        probe = Path(acceptance.__file__).with_name("member_acceptance_probe.py").read_text(encoding="utf-8")
        header = acceptance.commands(node, probe, "nonce")["probe"].split("\n", 1)[0]
        command = shlex.split(header)
        proc = subprocess.run(command[:command.index("<<MTW_MEMBER_ACCEPTANCE_PROBE")], input=probe,
            capture_output=True, text=True, encoding="utf-8", timeout=30,
            env=dict(os.environ, MULTICA_AGENT_ID="SyntheticProtectedAgent", MULTICA_TASK_ID="SyntheticProtectedTask"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout.removeprefix(acceptance.MARKER))
        self.assertEqual(result["release"], version)
        self.assertEqual(result["source_files"], len(files))
        self.assertEqual(result["identity_source"], "controller_run_binding")
        self.assertNotIn("SyntheticProtected", proc.stdout)
        self.assertNotIn("task", result)
        self.assertEqual(set(result["checks"]), acceptance.CHECKS)
        self.assertTrue(all(result["checks"].values()))
        self.assertGreater(result["peak_then_cleanup"]["peak_bytes"], 8192)
        self.assertLess(result["peak_then_cleanup"]["final_bytes"], 8192)

        # A matching publication does not need to carry the probe in its prompt.
        path = root / "scripts" / "member_acceptance_probe.py"
        body = path.read_bytes()
        node["installed_probe_sha256"] = hashlib.sha256(body).hexdigest()
        short = acceptance.commands(node, body.decode("utf8"), "nonce")["probe"]
        self.assertLess(len(short), 1200)
        command = acceptance.argv(short)
        def run():
            return subprocess.run(command[:command.index("&&")], capture_output=True, text=True, encoding="utf8",
                                  timeout=30, env=dict(os.environ, MULTICA_AGENT_ID="a"))
        valid = run()
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout.removeprefix(acceptance.MARKER)), result)
        replacement = b"print('must never execute')\n"
        path.write_bytes(replacement.ljust(len(body)))
        invalid = run()
        self.assertNotEqual(invalid.returncode, 0)
        self.assertNotIn("must never execute", invalid.stdout)
        self.assertNotIn(acceptance.MARKER, invalid.stdout)


if __name__ == "__main__":
    unittest.main()
