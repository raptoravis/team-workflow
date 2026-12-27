import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import codex_binding as cb
import provision
import wizard


class CodexBinding(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        home = patch.object(Path, "home", return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.runtime = dict(provider="codex", id="rt", workspace_id="space", owner_id="me",
                            daemon_id="device", device_info="host", status="online")
        self.pin = dict(daemon_id="device", daemon_profile="desktop", owner_id="me",
                        codex_home=str(self.root), account_fingerprint=hashlib.sha256(b"right").hexdigest()[:16])
        self.file = self.root / ".multica/codex-accounts/device.json"
        self.file.parent.mkdir(parents=True)
        self.file.write_text(json.dumps(self.pin), encoding="utf-8")

    def test_binding_follows_device_across_workspaces_only(self):
        other = dict(self.runtime, id="new", workspace_id="new-space")
        self.assertEqual(cb.device_binding(other)["runtime_id"], "new")
        for change in (dict(provider="claude"), dict(daemon_id="other"), dict(profile_id="custom")):
            self.assertIsNone(cb.device_binding(dict(other, **change)))
        with self.assertRaises(ValueError):
            cb.device_binding(dict(other, owner_id="other"))

    def test_wrong_daemon_or_workspace_stops_before_account_query(self):
        for change in (dict(daemon_id="other"), dict(status="stopped"), dict(workspaces=[])):
            state = dict(status="running", pid=123, daemon_id="device",
                         workspaces=[dict(id="space", runtimes=["rt"])])
            state.update(change)
            previous = cb.profile.get()
            with patch.object(cb, "cli", return_value=state), self.assertRaises(ValueError):
                cb.check_account(self.runtime)
            self.assertEqual(cb.profile.get(), previous)

    def test_owner_scoped_binding_preserves_other_owner_legacy_binding(self):
        scoped = self.file.with_name("device.other.json")
        scoped.write_text(json.dumps(dict(self.pin, owner_id="other")), encoding="utf-8")
        self.assertEqual(cb.device_binding(dict(self.runtime, owner_id="other"))["runtime_id"], "rt")
        self.assertEqual(cb.device_binding(self.runtime)["runtime_id"], "rt")
        scoped.write_text(json.dumps(self.pin), encoding="utf-8")
        with self.assertRaises(ValueError):
            cb.device_binding(dict(self.runtime, owner_id="other"))

    def test_default_home_is_derived_from_daemon_only(self):
        status = dict(status="running", pid=123, daemon_id="device",
                      workspaces=[dict(id="space", runtimes=["rt"])])
        psutil = Mock(Error=OSError)
        process = psutil.Process.return_value
        process.name.return_value = "multica"
        daemon = self.root / "other-user"
        with patch.object(cb, "cli", return_value=status), patch.dict(sys.modules, psutil=psutil):
            for platform, variable in (("win32", "USERPROFILE"), ("linux", "HOME"), ("darwin", "HOME")):
                with self.subTest(platform=platform), patch.object(cb.sys, "platform", platform):
                    process.environ.return_value = {variable: str(daemon)}
                    self.assertEqual(cb.daemon_home(self.runtime, self.pin), str(daemon / ".codex"))
                    process.environ.return_value["CODEX_HOME"] = str(self.root)
                    self.assertEqual(cb.daemon_home(self.runtime, self.pin), str(self.root))
                    for env in ({}, {variable: "relative"}):
                        process.environ.return_value = env
                        with self.assertRaisesRegex(ValueError, "CODEX_HOME"):
                            cb.check_account(self.runtime)

    def test_wrong_home_stops_before_quota_probe(self):
        with patch.object(cb, "daemon_home", return_value="old"), patch.object(cb, "read_limits") as query:
            with self.assertRaisesRegex(ValueError, "CODEX_HOME"):
                cb.check_account(self.runtime)
            query.assert_not_called()

    def test_unverified_account_or_quota_cannot_create_any_agent_in_batch(self):
        config = dict(agents=[dict(agent_name=name, engine=engine, preview_instructions="test")
                              for name, engine in (("Other", "claude"), ("Dev", "codex"))])
        for account, allowed in (("wrong", True), (None, True), ("right", None), ("right", False)):
            limits = dict(accountId=account, ordinaryUsageAllowed=allowed)
            with (patch.object(cb, "daemon_home", return_value=str(self.root)),
                  patch.object(cb, "read_limits", return_value=limits),
                  patch.object(provision, "cli", side_effect=[[], [self.runtime]]) as api,
                  self.assertRaisesRegex(ValueError, "未创建")):
                provision.register(config, {"Dev": "rt", "Other": "other"}, True)
            self.assertEqual(api.call_count, 2)

    def test_verified_registration_checks_once_per_batch_and_skips_existing(self):
        nodes = [dict(agent_name=n, engine="codex", preview_instructions="test") for n in ("QA", "Dev")]
        limits = dict(accountId="right", ordinaryUsageAllowed=True)
        with (patch.object(cb, "daemon_home", return_value=str(self.root)),
              patch.object(cb, "read_limits", return_value=limits) as probe,
              patch.object(provision, "cli", side_effect=[[], [self.runtime]])):
            provision.register(dict(agents=nodes), {"QA": "rt", "Dev": "rt"}, False)
            probe.assert_called_once_with(str(self.root))
        existing = dict(id="agent", name="QA", runtime_id="rt", instructions="test",
                        max_concurrent_tasks=1, custom_args=provision.CODEX_ARGS)
        with (patch.object(provision, "check_account") as check,
              patch.object(provision, "refresh_agent", return_value=existing),
              patch.object(provision, "cli", side_effect=[[existing], [self.runtime]])):
            provision.register(dict(agents=nodes[:1]), {"QA": "rt"}, False)
            check.assert_not_called()

    def test_first_install_starts_offline_device_with_pin(self):
        token = cb.profile.set("desktop")
        self.addCleanup(cb.profile.reset, token)
        with (patch.object(wizard.socket, "gethostname", return_value="host"),
              patch.dict(wizard.os.environ, {"MULTICA_DAEMON_ID": "", "CODEX_HOME": "wrong"}),
              patch.object(wizard, "cli", side_effect=[[dict(self.runtime, status="offline")],
                                                       {"status": "stopped"}, [self.runtime]]),
              patch.object(wizard.time, "sleep"), patch.object(wizard.subprocess, "run") as start):
            wizard.local_runtimes("me", "space", start=True)
            self.assertEqual(start.call_args.kwargs["env"]["CODEX_HOME"], str(self.root))
            self.assertEqual(start.call_args.args[0][-2:], ["--daemon-id", "device"])
