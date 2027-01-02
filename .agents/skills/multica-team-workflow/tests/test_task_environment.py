import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import task_environment as env


class TaskEnvironment(unittest.TestCase):
    def test_selected_profile_and_task_root_do_not_read_default_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            default = home / ".multica/config.json"
            named = home / ".multica/profiles/staging/config.json"
            named.parent.mkdir(parents=True)
            task_root = home / "task-config"
            task_named = task_root / "profiles/staging/config.json"
            task_named.parent.mkdir(parents=True)
            task_named.write_text(json.dumps(dict(disable_tls_mlkem=True)))
            token = env.profile.set("staging")
            try:
                for enabled in (True, False):
                    default.write_text(json.dumps(dict(disable_tls_mlkem=not enabled)))
                    named.write_text(json.dumps(dict(disable_tls_mlkem=enabled)))
                    self.assertEqual(env.host_defaults({}, user_home=home), {"GODEBUG":"tlsmlkem=0"} if enabled else {})
                self.assertEqual(env.host_defaults({"MULTICA_TASK_CONFIG_ROOT":str(task_root)}, user_home=home), {"GODEBUG":"tlsmlkem=0"})
                with self.assertRaises(ValueError):
                    env.host_defaults({"MULTICA_TASK_CONFIG_ROOT":"relative"}, user_home=home)
                env.profile.set("../unsafe")
                with self.assertRaises(ValueError):
                    env.host_defaults({"MULTICA_TASK_CONFIG_ROOT":str(task_root)}, user_home=home)
            finally:
                env.profile.reset(token)

    def test_explicit_host_preference_is_saved_once_including_opt_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps(dict(disable_tls_mlkem=True)))
            self.assertEqual(env.host_defaults({}, path), {"GODEBUG": "tlsmlkem=0"})
            self.assertEqual(env.host_defaults({"GODEBUG":"tlsmlkem=1"}, path), {})
            self.assertEqual(env.host_defaults({"GODEBUG":"foo=1,tlsmlkem=0"}, path), {"GODEBUG":"tlsmlkem=0"})
        with patch.object(env, "host_defaults", side_effect=AssertionError("must reuse saved preference")):
            self.assertEqual(env.selected_defaults({"managed_task_environment":{}}), {})
            self.assertEqual(env.selected_defaults({"managed_task_environment":{"GODEBUG":"tlsmlkem=0"}}), {"GODEBUG":"tlsmlkem=0"})

    def test_install_preserves_masked_secrets_and_repeated_apply_is_read_only(self):
        config = dict(managed_task_environment={"GODEBUG":"tlsmlkem=0"})
        node = dict(agent_name="QA-alice", engine="codex")
        state = dict(id="agent", name=node["agent_name"], owner_id="me", runtime_id="r", status="idle")
        custom = {"EXISTING_SECRET":"actual-secret", "GODEBUG":""}
        writes = []
        def api(*a, stdin=None):
            if a[:2] == ("agent", "get"):
                return copy.deepcopy(state)
            if a[:3] == ("agent", "env", "get"):
                values = custom if "--show-values" in a else {k:"****" for k in custom}
                return dict(agent_id="agent", custom_env=dict(values))
            if a[:3] == ("agent", "env", "set"):
                update = json.loads(stdin)
                writes.append(update)
                custom.update({k:v for k,v in update.items() if v != "****"})
                return {}
            raise AssertionError(a)
        env.configure_environment(config, node, "agent", "r", "me", False, api)
        self.assertEqual(writes, [])
        env.configure_environment(config, node, "agent", "r", "me", True, api)
        env.configure_environment(config, node, "agent", "r", "me", True, api)
        self.assertEqual(writes, [{"EXISTING_SECRET":"****", "GODEBUG":"tlsmlkem=0"}])
        self.assertEqual(custom["EXISTING_SECRET"], "actual-secret")
        custom["GODEBUG"] = "tlsmlkem=1,manual=1"
        env.configure_environment(config, node, "agent", "r", "me", True, api)
        self.assertEqual(len(writes), 1)
        state["status"] = "running"
        env.configure_environment(config, node, "agent", "r", "me", False, api, force=True)
        self.assertEqual(len(writes), 1)
        env.configure_environment(config, node, "agent", "r", "me", True, api, force=True)
        self.assertEqual(custom, {"EXISTING_SECRET":"actual-secret", "GODEBUG":"tlsmlkem=0"})
        self.assertEqual(writes[-1], {"EXISTING_SECRET":"****", "GODEBUG":"tlsmlkem=0"})

    def test_busy_wrong_owner_and_concurrent_environment_changes_block_writes(self):
        config = dict(managed_task_environment={"GODEBUG":"tlsmlkem=0"})
        node = dict(agent_name="QA-alice", engine="codex")
        for mode in ("busy", "wrong-owner", "concurrent", "new-key", "ignored-write"):
            reads = 0
            writes = []
            def api(*a, stdin=None):
                nonlocal reads
                if a[:2] == ("agent", "get"):
                    return dict(id="agent", name="QA-alice", runtime_id="r", owner_id="other" if mode=="wrong-owner" else "me",
                                status="running" if mode=="busy" else "idle")
                if a[:3] == ("agent", "env", "get"):
                    if "--show-values" in a:
                        reads += 1
                        custom = {"GODEBUG":"manual" if reads>1 else ""} if mode=="concurrent" else {}
                        if mode=="new-key" and reads>1:
                            custom["NEW_MANUAL_KEY"] = "new-value"
                    else:
                        custom = {"GODEBUG":"****"} if mode=="concurrent" else {}
                    return dict(agent_id="agent", custom_env=custom)
                if a[:3] == ("agent", "env", "set"):
                    writes.append(stdin)
                    return {}
                raise AssertionError(a)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                env.configure_environment(config, node, "agent", "r", "me", True, api)
            self.assertEqual(len(writes), 1 if mode=="ignored-write" else 0)
        env.configure_environment(config, dict(node, engine="claude"), "agent", "r", "me", True,
                                  lambda *a: self.fail("other providers must not be modified"))

    def test_daemon_process_env_sanitizes_ephemeral_temp_dirs(self):
        # Pick an existing host directory guaranteed to live outside acp-temp even when
        # contracts.py copies the test package into an ephemeral acp-temp runner folder.
        candidates = [
            Path(p).resolve()
            for p in (
                Path(__file__).resolve().parent,
                env.persistent_temp_dir(),
                Path(sys.executable).resolve().parent,
                Path.home(),
            )
            if p and Path(p).is_dir() and not env._is_ephemeral_temp_path(str(Path(p).resolve()))
        ]
        self.assertTrue(candidates, "Expected at least one non-ephemeral host directory")
        persistent = candidates[0]
        with tempfile.TemporaryDirectory() as tmp:
            ephemeral = Path(tmp) / "orca" / "acp-temp" / "antigravity" / "run-abc"
            ephemeral.mkdir(parents=True)

            # Ephemeral acp-temp path is replaced with persistent temp on Windows.
            sanitized = env.daemon_process_env(
                {"PATH": "x", "Temp": str(ephemeral), "TMP": str(ephemeral)},
                platform="win32",
                persistent_temp=str(persistent),
            )
            self.assertIsNotNone(sanitized)
            self.assertEqual(sanitized["TEMP"], str(persistent))
            self.assertEqual(sanitized["TMP"], str(persistent))
            self.assertNotIn("Temp", sanitized)

            # Missing temp dir is also replaced.
            sanitized_missing = env.daemon_process_env(
                {"PATH": "x", "TEMP": str(Path(tmp) / "deleted-dir")},
                platform="win32",
                persistent_temp=str(persistent),
            )
            self.assertEqual(sanitized_missing["TEMP"], str(persistent))
            self.assertEqual(sanitized_missing["TMP"], str(persistent))

            # Clean persistent temp with no extra overrides returns None.
            self.assertIsNone(
                env.daemon_process_env(
                    {"PATH": "x", "TEMP": str(persistent), "TMP": str(persistent)},
                    platform="win32",
                    persistent_temp=str(persistent),
                )
            )

            # Extra overrides (e.g. CODEX_HOME) still return a dict while preserving clean TEMP.
            with_extra = env.daemon_process_env(
                {"PATH": "x", "TEMP": str(persistent), "TMP": str(persistent)},
                extra={"CODEX_HOME": "C:\\codex"},
                platform="win32",
                persistent_temp=str(persistent),
            )
            self.assertEqual(with_extra["CODEX_HOME"], "C:\\codex")
            self.assertEqual(with_extra["TEMP"], str(persistent))

            # POSIX TMPDIR pointing at acp-temp is replaced too.
            posix_sanitized = env.daemon_process_env(
                {"PATH": "/usr/bin", "TMPDIR": str(ephemeral)},
                platform="linux",
                persistent_temp=str(persistent),
            )
            self.assertEqual(posix_sanitized["TMPDIR"], str(persistent))

            # POSIX TEMP/TMP/TMPDIR pointing at acp-temp are all sanitized too.
            posix_all = env.daemon_process_env(
                {"PATH": "/usr/bin", "TEMP": str(ephemeral), "TMP": str(ephemeral), "TMPDIR": str(ephemeral)},
                platform="linux",
                persistent_temp=str(persistent),
            )
            self.assertEqual(posix_all["TMPDIR"], str(persistent))
            self.assertEqual(posix_all["TEMP"], str(persistent))
            self.assertEqual(posix_all["TMP"], str(persistent))
