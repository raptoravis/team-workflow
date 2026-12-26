import sys
import copy
import json
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import provision
import multica_api


class RuntimeArguments(unittest.TestCase):
    def test_tls_retry_is_bounded_to_reads(self):
        for stderr in ("TLS handshake timed out", "Could not reach the Multica server. Check your network connection."):
            error = SimpleNamespace(returncode=1, stderr=stderr)
            ok = SimpleNamespace(returncode=0, stdout="{}")
            with patch.object(multica_api.subprocess, "run", side_effect=[error, ok]) as run:
                self.assertEqual(multica_api.cli("issue", "get", "ctrl"), {})
                self.assertEqual(run.call_count, 2)
            for command, count in [
                (("issue", "get", "ctrl"), 1 + len(multica_api._TRANSIENT_READ_BACKOFF)),
                (("issue", "metadata", "set", "ctrl"), 1),
                (("autopilot", "update", "a"), 1),
                (("agent", "env", "set", "a"), 1),
            ]:
                with patch.object(multica_api.subprocess, "run", return_value=error) as run, patch("time.sleep"):
                    with self.assertRaises(RuntimeError):
                        multica_api.cli(*command)
                    self.assertEqual(run.call_count, count)

    def test_preview_reads_each_bound_environment_once_and_batches_release_checks(self):
        agents, nodes = {}, []
        for name in ("one", "two"):
            text = f"节点 `{name}` Project `p`"
            agents[name] = dict(id=name, name=name, owner_id="me", runtime_id="r", status="idle",
                                instructions=text, max_concurrent_tasks=1, custom_args=provision.CODEX_ARGS)
            nodes.append(dict(role="Devbot", engine="codex", agent_id=name, agent_name=name,
                              preview_instructions=text + " updated"))

        def api(*a):
            if a == ("agent", "list"):
                return list(agents.values())
            if a == ("runtime", "list"):
                return [dict(id="r", owner_id="me", provider="codex")]
            if a[:2] == ("agent", "get"):
                return agents[a[2]]
            if a[:3] == ("agent", "env", "get"):
                return dict(agent_id=a[3], custom_env={"GODEBUG": "manual"})
            self.fail(a[:2])

        config = dict(project="p", agents=nodes, managed_task_environment={"GODEBUG": "tlsmlkem=0"})
        with patch.object(provision, "cli", side_effect=api) as calls, \
                patch.object(provision, "issues", return_value=[{"id":"open", "assignee_id":"two"}]) as issues:
            with self.assertRaisesRegex(ValueError, "open"):
                provision.register(config, {k:"r" for k in agents}, False, owner="me")
            issues.assert_called_once()
            counts = Counter(c.args[:2] for c in calls.call_args_list)
            self.assertEqual(counts, {("agent", "list"): 1, ("runtime", "list"): 1,
                                      ("agent", "get"): 2, ("agent", "env"): 2})

    def test_issuebot_windows_backend_only_and_managed_switches(self):
        node = dict(role="Issuebot", engine="codex")
        expected = ["-c", "features.prefer_mxc=true", "-c", 'windows.sandbox="unelevated"']
        with patch.object(provision, "platform", "win32"):
            for current in (None, dict(runtime_id="r", custom_args=[]),
                            dict(runtime_id="r", custom_args=expected)):
                self.assertEqual(provision.runtime_arguments(node, current, "r"), expected)
            managed = dict(runtime_id="r", custom_args=expected)
            self.assertEqual(provision.runtime_arguments(node, managed, "next"), expected)
            other = dict(node, engine="claude")
            self.assertEqual(provision.runtime_arguments(other, None, "next"), [])
            self.assertEqual(provision.runtime_arguments(other, managed, "next"), [])
            self.assertEqual(provision.runtime_arguments(other, managed, "r"), [])
            manual = dict(runtime_id="r", custom_args=["-c", 'windows.sandbox="elevated"'])
            self.assertEqual(provision.runtime_arguments(node, manual, "r"), manual["custom_args"])
            with self.assertRaisesRegex(ValueError, "Issuebot custom_args"):
                provision.runtime_arguments(node, manual, "next")
        for host in ("linux", "darwin"):
            with patch.object(provision, "platform", host):
                self.assertEqual(provision.runtime_arguments(node, None, "r"), [])

    def test_issuebot_legacy_upgrade_preview_apply_and_readback(self):
        text = "节点 `Issue-alice` Project `p`"
        node = dict(role="Issuebot", agent_name="Issue-alice", agent_id="a", engine="codex",
                    preview_instructions=text)
        config = dict(project="p", owner="me", installation_mode="admin", agents=[node])
        agent = dict(id="a", name="Issue-alice", owner_id="me", runtime_id="r", status="idle",
                     max_concurrent_tasks=1, instructions=text, permission_mode="private", custom_args=[])
        updates = []

        def remote(*args):
            if args[:2] == ("agent", "list"):
                return [copy.deepcopy(agent)]
            if args[:2] == ("runtime", "list"):
                return [dict(id="r", provider="codex", owner_id="me")]
            if args[:2] == ("agent", "get"):
                return copy.deepcopy(agent)
            if args[:3] == ("agent", "update", "a"):
                updates.append(json.loads(args[args.index("--custom-args") + 1]))
                if len(updates) > 1:
                    agent["custom_args"] = updates[-1]
                return copy.deepcopy(agent)
            raise AssertionError(args)

        def register(apply):
            provision.register(config, {"Issue-alice": "r"}, apply, owner="me")

        with patch.object(provision, "platform", "win32"), patch.object(provision, "cli", side_effect=remote), \
                patch.object(provision, "issues", return_value=[]):
            register(False)
            self.assertEqual(updates, [])
            self.assertEqual(node["custom_args"], provision.ISSUEBOT_WINDOWS_ARGS)
            with self.assertRaisesRegex(ValueError, "read-back verification"):
                register(True)
            register(True)
            register(True)
            self.assertEqual(updates, [provision.ISSUEBOT_WINDOWS_ARGS] * 2)

    def test_concurrency_readback_rejects_ignored_or_missing_value(self):
        agent = dict(id="a", name="Dev", runtime_id="r", owner_id="me")
        for saved in (agent, dict(agent, max_concurrent_tasks=1), dict(agent, max_concurrent_tasks=True)):
            with patch.object(provision, "cli", return_value=saved), self.assertRaisesRegex(ValueError,"max_concurrent_tasks"):
                provision.verify_arguments("a", "Dev", "r", None, "me", concurrency=3)

    def test_codex_defaults_and_nonempty_settings_are_scoped(self):
        node = dict(engine="codex")
        self.assertEqual(provision.runtime_arguments(node, None, "r"), provision.CODEX_ARGS)
        for value in (None, []):
            self.assertEqual(provision.runtime_arguments(node, dict(runtime_id="r", custom_args=value), "r"), provision.CODEX_ARGS)
        manual = ["--literal value", "-c", 'sandbox_mode="workspace-write"']
        self.assertEqual(provision.runtime_arguments(node, dict(runtime_id="r", custom_args=manual), "r"), manual)
        self.assertEqual(provision.runtime_arguments(dict(engine="claude"), None, "r"), [])
        with self.assertRaisesRegex(ValueError, "array of strings"):
            provision.arguments('not an argument array')

    def test_provider_switch_only_clears_managed_arguments(self):
        node = dict(engine="antigravity", engine_switch_source="codex")
        current = dict(runtime_id="cd", custom_args=provision.CODEX_ARGS)
        self.assertEqual(provision.runtime_arguments(node, current, "agy"), [])
        current["custom_args"] = ["--manual"]
        with self.assertRaisesRegex(ValueError, "unmanaged custom_args"):
            provision.runtime_arguments(node, current, "agy")
        self.assertEqual(provision.runtime_arguments(node, dict(current, runtime_id="agy"), "agy"), ["--manual"])

    def test_read_back_rejects_missing_ignored_or_replaced_settings(self):
        saved = dict(id="a", name="Dev-alice", runtime_id="r", owner_id="me", custom_args=provision.CODEX_ARGS)
        with patch.object(provision, "cli", return_value=saved):
            provision.verify_arguments("a", "Dev-alice", "r", provision.CODEX_ARGS, "me")
        for field, value in (("custom_args", []), ("id", "replacement"), ("runtime_id", "other"), ("owner_id", "other")):
            with self.subTest(field=field), patch.object(provision, "cli", return_value=dict(saved, **{field:value})):
                with self.assertRaisesRegex(ValueError, "read-back verification"):
                    provision.verify_arguments("a", "Dev-alice", "r", provision.CODEX_ARGS, "me")
        saved.pop("custom_args")
        with patch.object(provision, "cli", return_value=saved), self.assertRaisesRegex(ValueError, "read-back verification"):
            provision.verify_arguments("a", "Dev-alice", "r", provision.CODEX_ARGS, "me")

    def test_new_agent_id_is_checkpointed_before_argument_readback_failure(self):
        node = dict(agent_name="Dev-alice", engine="codex", preview_instructions="instructions")
        config = dict(project="p", agents=[node])
        runtime = dict(id="r", provider="codex", owner_id="me")
        ignored = dict(id="a", name="Dev-alice", runtime_id="r", owner_id="me", custom_args=[])
        checkpoints = []
        with patch.object(provision, "cli", side_effect=[[], [runtime], {"id":"a"}, ignored]) as call:
            with self.assertRaisesRegex(ValueError, "read-back verification"):
                provision.register(config, {"Dev-alice":"r"}, True, owner="me",
                                   checkpoint=lambda node, id_: checkpoints.append(id_))
        self.assertEqual(checkpoints, ["a"])
        created = call.call_args_list[2].args
        self.assertIn("--custom-args", created)

    def test_authoritative_arguments_and_concurrent_settings_are_protected(self):
        base = dict(id="a", name="Dev-alice", runtime_id="r", owner_id="me", model="model", thinking_level="high")
        manual = dict(base, custom_args=["--manual"])
        with patch.object(provision, "cli", return_value=manual):
            self.assertEqual(provision.refresh_agent(base)["custom_args"], ["--manual"])
        with patch.object(provision, "cli", return_value=base), self.assertRaisesRegex(ValueError, "missing"):
            provision.refresh_agent(base)
        snapshot = dict(base, custom_args=[])
        for change in ({"custom_args":["--new-manual"]}, {"model":"changed-model"}, {"thinking_level":"xhigh"}):
            with self.subTest(change=change), patch.object(provision, "cli", return_value=dict(snapshot, **change)):
                with self.assertRaisesRegex(ValueError, "changed after preview"):
                    provision.refresh_agent(snapshot)

    def test_partial_provider_switch_retries_argument_cleanup(self):
        instructions = "节点 `Dev-alice` Project `p`"
        current = dict(id="a", name="Dev-alice", runtime_id="cd", owner_id="me", status="idle",
                       instructions=instructions, max_concurrent_tasks=1, custom_args=list(provision.CODEX_ARGS))
        node = dict(agent_id="a", agent_name="Dev-alice", engine="antigravity", engine_switch_source="codex",
                    preview_instructions=instructions)
        rows = [dict(id="cd", provider="codex", owner_id="me"), dict(id="agy", provider="antigravity", owner_id="me")]
        apply_args = False
        def remote(*a):
            if a[:2] == ("agent", "list"):
                return [copy.deepcopy(current)]
            if a[:2] == ("runtime", "list"):
                return rows
            if a[:2] == ("agent", "get"):
                return copy.deepcopy(current)
            if a[:2] == ("agent", "update"):
                current["runtime_id"] = a[a.index("--runtime-id")+1]
                if apply_args and "--custom-args" in a:
                    current["custom_args"] = json.loads(a[a.index("--custom-args") + 1])
                return copy.deepcopy(current)
            raise AssertionError(a)
        with patch.object(provision, "cli", side_effect=remote), patch.object(provision, "issues", return_value=[]):
            with self.assertRaisesRegex(ValueError, "read-back verification"):
                provision.register(dict(project="p",agents=[node]), {"Dev-alice":"agy"}, True, owner="me")
            self.assertEqual(current["runtime_id"], "agy")
            apply_args = True
            provision.register(dict(project="p",agents=[node]), {"Dev-alice":"agy"}, True, owner="me")
        self.assertEqual(current["custom_args"], [])
