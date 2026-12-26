"""Cross-account administrator transfers are retired, including legacy receipts."""
import io
from contextlib import redirect_stderr
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import admin_switch
import native
import native_autopilots
import wizard


class AdministratorTransferDisabled(unittest.TestCase):
    def test_all_old_commands_stop_before_reading_or_writing_installation(self):
        for command in (["--switch-admin", "release", "--to-admin", "other", "--to-node", "QA"],
                        ["--switch-admin", "grant", "--handoff", "old.receipt"],
                        ["--switch-admin", "accept", "--handoff", "old.receipt"],
                        ["--to-admin", "owner"], ["--to-node", "worker"], ["--handoff", "receipt"]):
            for flags in ([], ["--apply"]):
                with self.subTest(command=command, flags=flags), patch.object(wizard, "cli") as remote, \
                        patch.object(wizard, "select_set") as local, redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(SystemExit) as stopped:
                        wizard.main(["--non-interactive", *command, *flags])
                    self.assertNotEqual(stopped.exception.code, 0)
                    self.assertIn("禁止", err.getvalue())
                    remote.assert_not_called()
                    local.assert_not_called()

    def test_direct_calls_and_partial_receipts_cannot_resume_transfer(self):
        for entry in (admin_switch.switch_admin, admin_switch.release, admin_switch.regrant, admin_switch.accept):
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, "不可转移"):
                entry(apply=True)
        with patch.object(native, "cli") as remote:
            for record in ({}, {"from":"old", "to":"other", "phase":"ready"}):
                with self.assertRaisesRegex(ValueError, "禁止接管"):
                    native.provision_native({}, ".", {"id":"other"}, member="x", transfer=record, apply=True)
                with self.assertRaisesRegex(ValueError, "禁止"):
                    native_autopilots.install_rules(".", {}, {}, {}, None, None, None, remote, transfer=record)
            remote.assert_not_called()

    def test_handoff_gap_does_not_permit_a_new_install(self):
        for metadata in ({"mtw_admin_transfer":"ready"}, {"mtw_dispatcher_id":"dispatch"}):
            def read(*args):
                self.assertEqual(args[:2], ("issue", "list"))
                return dict(issues=[dict(id="ctrl", project_id="p", metadata=metadata)], has_more=False)
            with self.assertRaisesRegex(ValueError, "禁止"):
                admin_switch.check_available({"project":"p"}, read)

    def test_no_transfer_suggested_by_cli_help(self):
        with patch("sys.stdout", new_callable=io.StringIO) as output, self.assertRaises(SystemExit):
            wizard.main(["--help"])
        self.assertNotIn("--switch-admin", output.getvalue())
