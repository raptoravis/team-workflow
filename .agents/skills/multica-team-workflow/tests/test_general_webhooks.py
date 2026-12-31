import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import general_webhooks as wh
from native_autopilots import install_rules, legacy_specs, plan_rules, rule_specs, retired_autopilot_ids


class GeneralWebhooksTest(unittest.TestCase):
    def setUp(self):
        self.state = dict(project="p", workspace="w", repository="github.com/org/demo", branch="dev", owner="owner",
                          agents=[dict(role="Generalbot", agent_id="g")], dev=["d"], qa=[], review=[], verify=[],
                          general_version=2, general_enabled=True, control_issue="ctrl")
        self.details = {}
        self.owner = "owner"
        self.hooks = []
        self.posts = []
        self.fail_post = False
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        for lane in wh.LANES:
            rid = lane + "-ap"
            self.state[lane + "_autopilot_id"] = rid
            spec = legacy_specs(self.state)[lane]
            self.details[rid] = dict(autopilot=dict(
                id=rid, workspace_id="w", project_id="p", execution_mode="run_only", assignee_type="agent",
                assignee_id="g", created_by_type="member", created_by_id="owner", description=spec["prompt"],
                title=spec["title"], status="active", can_write=True), triggers=[dict(
                    id=lane + "-trigger", autopilot_id=rid, kind="webhook", enabled=True,
                    event_filters=spec["filters"], webhook_path="/received/" + lane + "-PRIVATE-CREDENTIAL",
                    webhook_token=lane + "-PRIVATE-CREDENTIAL", has_signing_secret=False)])

    def api(self, *args, **kwargs):
        if args == ("config", "show"):
            self.assertEqual(kwargs, dict(json_output=False))
            return "Config file: private-location\nserver_url: https://control.example\n"
        if args == ("user", "profile", "get"):
            return dict(id=self.owner)
        if args[:2] == ("autopilot", "get"):
            self.assertEqual(args[3:], ("--show-secrets",))
            return copy.deepcopy(self.details[args[2]])
        if args[:2] == ("autopilot", "deliveries"):
            return dict(total=1, deliveries=[dict(id="receipt", status="ignored", reason_code="payload_filtered",
                        raw_body="PRIVATE-CREDENTIAL", error="https://control.example/PRIVATE-CREDENTIAL")])
        if args[:2] == ("autopilot", "runs"):
            return dict(total=0, runs=[])
        raise AssertionError(args)

    def github(self, state, endpoint):
        self.assertIs(state, self.state)
        if endpoint.startswith("hooks?"):
            return copy.deepcopy(self.hooks)
        if endpoint.startswith("hooks/"):
            return copy.deepcopy(next(h for h in self.hooks if h["id"] == int(endpoint.split("/")[1])))
        raise AssertionError(endpoint)

    def patch(self, state, endpoint, payload):
        records = list(self.home.glob("general-webhook-disconnect-*.json"))
        self.assertEqual(len(records), 1)
        text = records[0].read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE-CREDENTIAL", text)
        self.assertTrue(json.loads(text)["attempted"])
        self.posts.append((endpoint, payload))
        if self.fail_post:
            raise RuntimeError("write response unavailable")
        hook = next(h for h in self.hooks if h["id"] == int(endpoint.split("/")[1]))
        hook.update(payload)
        return copy.deepcopy(hook)

    def prepare_disconnect(self):
        for lane, detail in zip(wh.LANES, self.details.values()):
            detail["autopilot"]["status"] = "paused"
            self.hooks.append(dict(id=len(self.hooks) + 100, active=True,
                                   events=[legacy_specs(self.state)[lane]["filters"][0]["event"]],
                                   config=dict(url=wh.webhook_endpoint(detail["triggers"][0], "https://control.example"),
                                               content_type="json", insecure_ssl="0")))

    def disconnect(self):
        return wh.disconnect(self.home, self.state, self.api, self.github, self.patch)

    def diagnose(self):
        return wh.diagnose(self.state, self.api, self.github)

    def test_zero_runs_and_ignored_delivery_are_not_missing_events_or_configured_ingress(self):
        report = self.diagnose()
        for lane in wh.LANES:
            entry = report["rules"][lane]
            self.assertEqual(entry["connection"]["status"], "not_configured")
            self.assertEqual(entry["delivery_total"], 1)
            self.assertEqual(entry["run_total"], 0)
            self.assertEqual(entry["deliveries"][0]["reason_code"], "payload_filtered")
        self.assertNotIn("PRIVATE-CREDENTIAL", json.dumps(report))
        self.assertFalse(self.posts)
        self.assertFalse(list(self.home.iterdir()))

    def test_retired_rules_are_never_installed_or_reconnected(self):
        self.assertTrue(set(wh.LANES).isdisjoint(rule_specs(self.state)))
        for lane in wh.LANES:
            self.state["retired_" + lane + "_autopilot_id"] = self.state.pop(lane + "_autopilot_id")
        self.assertEqual(retired_autopilot_ids(self.state), {lane + "-ap" for lane in wh.LANES})
        self.assertEqual(set(self.diagnose()["rules"]), set(wh.LANES))
        with self.assertRaisesRegex(ValueError, "retired"):
            wh.connect(self.home, self.state, self.api, self.github)
        self.assertFalse(self.posts)

    def test_disconnect_preserves_unrelated_hooks_and_is_idempotent(self):
        self.prepare_disconnect()
        unrelated = dict(id=17, active=True, events=["push"], config=dict(url="https://other.example/hook"))
        self.hooks.append(copy.deepcopy(unrelated))
        result = self.disconnect()
        self.assertEqual(result["result"], "disconnected")
        self.assertEqual(self.hooks[-1], unrelated)
        self.assertEqual([h["active"] for h in self.hooks[:2]], [False, False])
        self.assertEqual(self.posts, [("hooks/100", {"active": False}), ("hooks/101", {"active": False})])
        self.assertNotIn("PRIVATE-CREDENTIAL", Path(result["operation_record"]).read_text(encoding="utf-8"))
        self.assertNotIn("PRIVATE-CREDENTIAL", json.dumps(result))
        self.assertEqual(self.disconnect()["result"], "unchanged")
        self.assertEqual(len(self.posts), 2)

    def test_upgrade_retires_event_rules_and_does_not_restore_them(self):
        def api(*args):
            if args[:2] == ("autopilot", "list"):
                return dict(total=len(self.details), autopilots=[d["autopilot"] for d in self.details.values()])
            if args[:2] == ("autopilot", "get"):
                return copy.deepcopy(self.details[args[2]])
            if args[:2] == ("autopilot", "update"):
                self.assertEqual(args[3:], ("--status", "paused"))
                self.details[args[2]]["autopilot"]["status"] = "paused"
                return {}
            if args[:2] == ("autopilot", "runs"):
                return dict(total=0, runs=[])
            self.fail(args)

        plans = plan_rules(self.home, self.state, self.state, api)
        retired = {lane: plans[lane] for lane in wh.LANES}
        updated = copy.deepcopy(self.state)
        install_rules(self.home, updated, self.state, retired, "dispatch", None, None, api)
        for lane in wh.LANES:
            self.assertNotIn(lane + "_autopilot_id", updated)
            self.assertEqual(updated["retired_" + lane + "_autopilot_id"], lane + "-ap")
            self.assertEqual(self.details[lane + "-ap"]["autopilot"]["status"], "paused")
        self.assertTrue(set(wh.LANES).isdisjoint(plan_rules(self.home, updated, updated, api)))
        from watchdog_identity import pinned_rules
        from native_health import retired_autopilot_ids as health_retired_ids
        self.assertEqual(health_retired_ids(updated), retired_autopilot_ids(updated))
        self.assertTrue(retired_autopilot_ids(updated).isdisjoint(pinned_rules(updated).values()))

    def test_unpaused_rules_wrong_owner_or_shared_hooks_prevent_writes(self):
        self.prepare_disconnect()
        self.details[self.state["general_release_autopilot_id"]]["autopilot"]["status"] = "active"
        with self.assertRaises(ValueError):
            self.disconnect()
        self.details[self.state["general_release_autopilot_id"]]["autopilot"]["status"] = "paused"
        self.owner = "other"
        with self.assertRaises(ValueError):
            self.disconnect()
        self.owner = "owner"
        self.hooks[0]["events"].append("workflow_run")
        with self.assertRaises(ValueError):
            self.disconnect()
        self.assertFalse(self.posts)

    def test_lost_disable_response_leaves_redacted_attempt_without_retry(self):
        self.prepare_disconnect()
        self.fail_post = True
        with self.assertRaises(RuntimeError):
            self.disconnect()
        self.assertEqual(len(self.posts), 1)
        path, = self.home.glob("general-webhook-disconnect-*.json")
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["result"], "unconfirmed")
        self.assertEqual(record["disabled"], [])
        self.assertEqual(record["attempted"][0]["lane"], "general_commits")
        self.assertNotIn("PRIVATE-CREDENTIAL", path.read_text(encoding="utf-8"))

    def test_authoritative_url_wins_and_foreign_scheme_or_path_cannot_redirect_connection(self):
        self.assertEqual(wh.webhook_endpoint(dict(webhook_url="https://public.example/official"), "https://control.example"),
                         "https://public.example/official")
        for trigger in (dict(webhook_path="//other.example/credential"), dict(webhook_path="https://other.example/token"),
                        dict(webhook_url="http://control.example/token"), dict(webhook_url="https://user:secret@control.example/token")):
            with self.assertRaises(ValueError):
                wh.webhook_endpoint(trigger, "https://control.example")


if __name__ == "__main__":
    unittest.main()
