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
from native_autopilots import rule_specs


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
            spec = rule_specs(self.state)[lane]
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

    def post(self, state, endpoint, payload):
        records = list(self.home.glob("general-webhook-connect-*.json"))
        self.assertEqual(len(records), 1)
        text = records[0].read_text(encoding="utf-8")
        self.assertNotIn("PRIVATE-CREDENTIAL", text)
        self.assertTrue(json.loads(text)["attempted"])
        self.posts.append((endpoint, payload))
        if self.fail_post:
            raise RuntimeError("write response unavailable")
        if endpoint == "hooks":
            hook = dict(id=len(self.hooks) + 100, **copy.deepcopy(payload), last_response=dict(code=None, status=None))
            self.hooks.append(hook)
            return copy.deepcopy(hook)
        self.assertTrue(endpoint.endswith("/pings"))
        return None

    def diagnose(self):
        return wh.diagnose(self.state, self.api, self.github)

    def connect(self):
        return wh.connect(self.home, self.state, self.api, self.github, self.post)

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

    def test_connect_preserves_other_hooks_transfers_credentials_only_to_post_and_is_idempotent(self):
        unrelated = dict(id=17, active=True, events=["push"], config=dict(
            url="https://control.example/other/PRIVATE-CREDENTIAL", secret="PRIVATE-CREDENTIAL"))
        self.hooks.append(copy.deepcopy(unrelated))
        result = self.connect()
        self.assertEqual(self.hooks[0], unrelated)
        self.assertEqual(result["result"], "configured_awaiting_delivery")
        self.assertEqual([h["events"] for h in self.hooks[1:]], [["push"], ["workflow_run"]])
        for lane, hook in zip(wh.LANES, self.hooks[1:]):
            self.assertEqual(hook["config"], dict(url="https://control.example/received/" + lane + "-PRIVATE-CREDENTIAL",
                                                content_type="json", insecure_ssl="0"))
        self.assertNotIn("PRIVATE-CREDENTIAL", Path(result["rollback_record"]).read_text(encoding="utf-8"))
        self.assertNotIn("PRIVATE-CREDENTIAL", json.dumps(result))
        self.assertEqual(self.connect()["result"], "unchanged")
        self.assertEqual(len(self.posts), 4)
        self.assertEqual({r["connection"]["status"] for r in self.diagnose()["rules"].values()}, {"configured"})

    def test_owner_permission_pause_signing_and_unavailable_credentials_prevent_all_writes(self):
        rid = self.state["general_release_autopilot_id"]
        for change in (dict(can_write=False), dict(status="paused")):
            original = copy.deepcopy(self.details[rid])
            self.details[rid]["autopilot"].update(change)
            with self.assertRaises(ValueError):
                self.connect()
            self.details[rid] = original
        for change in (dict(has_signing_secret=True), dict(webhook_path=None, webhook_token=None)):
            original = copy.deepcopy(self.details[rid])
            self.details[rid]["triggers"][0].update(change)
            with self.assertRaises(ValueError):
                self.connect()
            self.details[rid] = original
        self.owner = "other"
        with self.assertRaises(ValueError):
            self.connect()
        self.assertFalse(self.posts)
        self.assertFalse(list(self.home.iterdir()))

    def test_existing_disabled_broader_event_or_wrong_format_hook_is_not_replaced(self):
        trigger = self.details[self.state["general_commits_autopilot_id"]]["triggers"][0]
        for change in (dict(active=False), dict(events=["push", "workflow_run"]),
                       dict(config=dict(url=wh.webhook_endpoint(trigger, "https://control.example"),
                                        content_type="form", insecure_ssl="0"))):
            hook = dict(id=1, active=True, events=["push"], config=dict(
                url=wh.webhook_endpoint(trigger, "https://control.example"), content_type="json", insecure_ssl="0"))
            hook.update(change)
            self.hooks[:] = [hook]
            with self.assertRaises(ValueError):
                self.connect()
            self.assertEqual(self.hooks, [hook])
        self.assertFalse(self.posts)

    def test_lost_write_response_leaves_redacted_attempt_record_without_retry(self):
        self.fail_post = True
        with self.assertRaises(RuntimeError):
            self.connect()
        self.assertEqual(len(self.posts), 1)
        path, = self.home.glob("general-webhook-connect-*.json")
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["result"], "unconfirmed")
        self.assertEqual(record["created"], [])
        self.assertEqual(record["attempted"][0]["lane"], "general_commits")

    def test_authoritative_url_wins_and_foreign_scheme_or_path_cannot_redirect_connection(self):
        self.assertEqual(wh.webhook_endpoint(dict(webhook_url="https://public.example/official"), "https://control.example"),
                         "https://public.example/official")
        for trigger in (dict(webhook_path="//other.example/credential"), dict(webhook_path="https://other.example/token"),
                        dict(webhook_url="http://control.example/token"), dict(webhook_url="https://user:secret@control.example/token")):
            with self.assertRaises(ValueError):
                wh.webhook_endpoint(trigger, "https://control.example")


if __name__ == "__main__":
    unittest.main()
