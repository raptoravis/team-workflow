import copy
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bot_dispatch as bots
from native_contract import BOT_PAUSE_MARKER, BOT_PAUSE_PREFIX, CONTROL_STATUS, scope_digest
from resources import save
from setup_workflow import ROOT, WORKFLOW_VERSION, scope_marker


class BotDispatch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.state = dict(workspace="ws", project="p", repository="github.com/org/repo", branch="main",
                          workflow_version=WORKFLOW_VERSION, owner="owner", control_issue="control",
                          agents=[dict(agent_id="dispatch", agent_name="Dispatch-alice")],
                          bindings={"Dispatch-alice":"runtime"}, embedded=dict(pools={}))
        self.agents = {}
        for role in ("qa", "dev", "review", "verify"):
            name = role.title() + "-alice"
            node = dict(id=role, name=name, runtime_id="runtime")
            self.state["embedded"]["pools"][role] = [node]
            self.agents[role] = dict(node, owner_id="owner", status="working",
                instructions="MTW_NATIVE_WORKER 1\n" + scope_marker(self.state, name, role))
        self.agents["dispatch"] = dict(id="dispatch", name="Dispatch-alice", owner_id="owner", runtime_id="runtime",
            instructions=BOT_PAUSE_MARKER + "\n" + scope_marker(self.state, "Dispatch-alice", "dispatch"))
        self.control = dict(id="control", project_id="p", status=CONTROL_STATUS,
            description="MTW_NATIVE_CONTROL " + scope_digest(self.state)
            + "\nMultica native dispatch state; not a business Bug. Managed by this installation.",
            metadata=dict(mtw_native_scope=scope_digest(self.state), mtw_dispatcher_id="dispatch", unrelated="keep"))
        self.writes = []
        self.user = "owner"
        self.ignore_write = False
        save(self.home / "native.json", self.state)
        for target, name, value in ((bots, "check_scope", lambda state: None), (bots, "cli", self.api)):
            mock = patch.object(target, name, side_effect=value)
            mock.start()
            self.addCleanup(mock.stop)

    def api(self, *a):
        if a == ("workspace", "member", "list"):
            return [dict(user_id="owner", role="admin")]
        if a == ("user", "profile", "get"):
            return dict(id=self.user)
        if a[:2] == ("agent", "get"):
            return copy.deepcopy(self.agents[a[2]])
        if a[:2] == ("issue", "get"):
            return copy.deepcopy(self.control)
        if a[:3] in (("issue", "metadata", "set"), ("issue", "metadata", "delete")):
            self.writes.append(a)
            if not self.ignore_write:
                key = a[a.index("--key")+1]
                if a[2] == "set":
                    self.control["metadata"][key] = a[a.index("--value")+1]
                else:
                    self.control["metadata"].pop(key, None)
            return {}
        raise AssertionError("Unexpected mutation/API: " + str(a))

    def manage(self, **kwargs):
        with redirect_stdout(io.StringIO()) as output:
            bots.manage(self.home, **kwargs)
        return output.getvalue()

    def test_preview_and_listing_are_read_only(self):
        output = self.manage(pause=["Qa-alice", "dev"])
        self.assertIn("Pause new dispatch Qa-alice", output)
        self.assertIn("accepting", self.manage())
        self.assertEqual(self.writes, [])

    def test_issuebot_keeps_dispatch_controls_available_but_is_not_a_worker(self):
        self.state["agents"].append(dict(role="Issuebot", agent_id="issue", agent_name="Issue-alice"))
        save(self.home / "native.json", self.state)
        self.assertIn("Pause new dispatch Qa-alice", self.manage(pause=["qa"]))
        with self.assertRaises(ValueError):
            self.manage(pause=["issue"], apply=True)
        self.assertFalse(self.writes)

    def test_pause_and_resume_are_idempotent_for_working_nodes_and_survive_rerun(self):
        before_file = (self.home/"native.json").read_bytes()
        before_agents = copy.deepcopy(self.agents)
        self.control["metadata"].update({"mtw_native_claim":"real-claim", "mtw_cooldown.qa":"quota", "mtw_ticket":"ticket"})
        self.manage(pause=["qa", "Dev-alice"], apply=True)
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(self.control["metadata"][BOT_PAUSE_PREFIX+"qa"], "paused")
        self.assertIn("paused", self.manage())
        self.manage(pause=["qa", "dev"], apply=True)
        self.assertEqual(len(self.writes), 2)
        self.manage(resume=["qa"], apply=True)
        self.manage(resume=["qa"], apply=True)
        self.assertEqual(len(self.writes), 3)
        self.assertNotIn(BOT_PAUSE_PREFIX+"qa", self.control["metadata"])
        self.assertEqual(self.control["metadata"][BOT_PAUSE_PREFIX+"dev"], "paused")
        self.assertEqual(self.control["metadata"]["mtw_cooldown.qa"], "quota")
        self.assertEqual(self.control["metadata"]["mtw_native_claim"], "real-claim")
        self.assertEqual(self.agents, before_agents)
        self.assertEqual((self.home/"native.json").read_bytes(), before_file)

    def test_batch_targets_are_checked_before_any_write(self):
        for kwargs in (dict(pause=["qa","unknown"]), dict(pause=["qa"],resume=["Qa-alice"]),
                       dict(pause=["dispatch"]), dict(pause=["alice"])):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.manage(apply=True, **kwargs)
        self.assertEqual(self.writes, [])

    def test_wrong_account_old_dispatch_or_changed_control_blocks_flags(self):
        self.user = "someone-else"
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.manage(pause=["qa"], apply=True)
        self.user = "owner"
        self.agents["dispatch"]["instructions"] = scope_marker(self.state, "Dispatch-alice", "dispatch")
        with self.assertRaisesRegex(ValueError, "upgrade"):
            self.manage(pause=["qa"], apply=True)
        self.agents["dispatch"]["instructions"] = BOT_PAUSE_MARKER+"\n"+self.agents["dispatch"]["instructions"]
        self.control["metadata"]["mtw_dispatcher_id"] = "other"
        with self.assertRaisesRegex(ValueError, "control Issue identity"):
            self.manage(pause=["qa"], apply=True)
        self.control["metadata"]["mtw_dispatcher_id"] = "dispatch"
        self.control["status"] = "todo"
        with self.assertRaisesRegex(ValueError, "control Issue identity"):
            self.manage(pause=["qa"], apply=True)
        self.control["status"] = CONTROL_STATUS
        self.control["assignee_id"] = "someone"
        with self.assertRaisesRegex(ValueError, "control Issue identity"):
            self.manage(pause=["qa"], apply=True)
        self.assertEqual(self.writes, [])

    def test_worker_scope_and_runtime_drift_block_entire_batch(self):
        for field, value in (("runtime_id", "other-runtime"), ("instructions", "wrong-scope"), ("name", "Replacement")):
            with self.subTest(field=field):
                before = self.agents["dev"][field]
                self.agents["dev"][field] = value
                with self.assertRaisesRegex(ValueError, "worker identity"):
                    self.manage(pause=["qa","dev"], apply=True)
                self.agents["dev"][field] = before
        self.assertEqual(self.writes, [])

    def test_malformed_pause_flags_are_blocked_instead_of_accepted_or_removed(self):
        for value in ("", None, False, [], "accepting"):
            self.control["metadata"][BOT_PAUSE_PREFIX+"qa"] = value
            with self.subTest(value=value):
                self.assertIn("blocked: invalid pause flag", self.manage())
                with self.assertRaisesRegex(ValueError, "Malformed"):
                    self.manage(resume=["qa"], apply=True)
        self.assertEqual(self.writes, [])

    def test_readback_failure_and_ambiguous_pool_do_not_report_success(self):
        self.ignore_write = True
        with self.assertRaisesRegex(ValueError, "read-back"):
            self.manage(pause=["qa"], apply=True)
        self.assertEqual(len(self.writes), 1)
        self.state["embedded"]["pools"]["dev"] = self.state["embedded"]["pools"]["qa"]
        save(self.home / "native.json", self.state)
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.manage(pause=["qa"], apply=True)

    def test_runtime_contract_covers_claim_assign_retry_and_inflight_handoffs(self):
        text = (ROOT/"templates/multica-dispatchbot-coordinator.tmpl").read_text(encoding="utf-8")
        self.assertIn(BOT_PAUSE_MARKER, text.splitlines())
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", text.splitlines())
        self.assertIn("native_dispatch.py", text)
        py_text = (ROOT/"scripts/native_dispatch.py").read_text(encoding="utf-8")
        for fragment in ("BOT_PAUSE_PREFIX", "_claim_and_assign", "_recover_or_wait_claim",
                         "_handle_terminal_without_result", "mtw_native_superseded"):
            self.assertIn(fragment, py_text)
