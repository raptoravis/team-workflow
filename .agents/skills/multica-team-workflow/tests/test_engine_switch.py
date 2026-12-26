import copy
import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from engine_switch import parse_switches, switch_workers, validate_switches


class EngineSwitch(unittest.TestCase):
    def setUp(self):
        self.old = dict(agents=[dict(agent_name="Dev-old-name", agent_id="a", role="Devbot", engine="codex",
                                    model="codex-model", thinking_level="xhigh", local_name="stable",
                                    working_directory="/stable")], bindings={"Dev-old-name": "cd"})
        self.rows = [dict(id="cd", provider="codex", status="offline"),
                     dict(id="agy", provider="antigravity", status="online")]

    def test_switch_is_scoped_and_replayable(self):
        original = copy.deepcopy(self.old)
        switches = parse_switches("codex=antigravity")
        validate_switches(switches, self.old["agents"])
        after = switch_workers(self.old, self.rows, switches)
        self.assertEqual(self.old, original)
        self.assertEqual(after["agents"][0]["agent_id"], "a")
        self.assertNotIn("model", after["agents"][0])
        self.assertEqual(after["agents"][0]["thinking_level"], "")
        after["agents"][0]["model"] = "gemini-test"
        validate_switches(switches, after["agents"])
        self.assertEqual(switch_workers(after, self.rows, switches), after)

    def test_runtime_must_be_unique_online_and_in_current_device_rows(self):
        for target, rows in (("other-device", self.rows), ("codex", self.rows),
                             ("antigravity", self.rows + [dict(self.rows[1], id="agy2")])):
            with self.subTest(target=target), self.assertRaises(ValueError):
                switch_workers(self.old, rows, {"codex": target})
        self.old["agents"][0].pop("agent_id")
        with self.assertRaises(ValueError):
            switch_workers(self.old, self.rows, {"codex": "agy"})

    def test_unknown_sources_collisions_and_duplicate_options_are_rejected(self):
        for raw in ("codex=agy codex=other", "dev=", "wrong.role.codex=agy"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_switches(raw)
        with self.assertRaises(ValueError):
            validate_switches({"review.codex": "agy"}, self.old["agents"])
        self.old["agents"].append(dict(self.old["agents"][0], agent_name="Dev-agy", agent_id="b", engine="antigravity"))
        self.old["bindings"]["Dev-agy"] = "agy"
        with self.assertRaises(ValueError):
            switch_workers(self.old, self.rows, {"codex": "agy"})

    def test_role_override_does_not_switch_other_roles(self):
        self.old["agents"].append(dict(self.old["agents"][0], role="QAbot", agent_name="QA", agent_id="q"))
        self.old["bindings"]["QA"] = "cd"
        after = switch_workers(self.old, self.rows, {"dev.codex": "agy"})
        self.assertEqual([n["engine"] for n in after["agents"]], ["antigravity", "codex"])

    def test_retired_identity_is_not_overwritten(self):
        self.old["retired_agents"] = [dict(self.old["agents"][0], engine="antigravity", agent_id="retired")]
        with self.assertRaisesRegex(ValueError, "retired"):
            switch_workers(self.old, self.rows, {"codex": "agy"})
