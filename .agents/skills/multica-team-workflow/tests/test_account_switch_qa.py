"""Account-switch exploration must use an explicitly upgraded isolated worker."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import qa_paths
from test_qa_paths import catalog, dispatch, path


class AccountSwitchQA(unittest.TestCase):
    def test_unupgraded_worker_cannot_receive_account_switch(self):
        fid = "character-creation-avatar-upgrade"
        switch = path("editor-account-switch")
        io = catalog([switch], version=2, fid=fid)
        io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER
        result = dispatch(io)
        self.assertEqual(result["dispatched"], 0, result)
        self.assertEqual(result["qa_gaps"][fid + "/editor-account-switch"], ["isolated_qa:editor-account-switch"])
        io.agents[0]["instructions"] += "\n" + qa_paths.ACCOUNT_SWITCH_MARKER
        self.assertGreater(dispatch(io)["dispatched"], 0)

    def test_binding_cannot_grant_real_login_or_other_paths(self):
        fid = "character-creation-avatar-upgrade"
        self.assertEqual(qa_paths.supplemental_case(fid, path("editor-account-switch"), []), "editor-account-switch")
        self.assertIsNone(qa_paths.supplemental_case(fid, path("legacy-name"), []))
        self.assertIsNone(qa_paths.supplemental_case(fid, path("editor-account-switch"), ["login_flow"]))
        self.assertFalse(qa_paths.supplemental_supported({"isolated_qa": True}, "editor-account-switch"))


if __name__ == "__main__":
    unittest.main()
