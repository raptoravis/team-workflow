"""Exercise the delivery-to-CI transition against the issue metadata limit."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from metadata_budget import LIMIT, encoded_size
import native_dispatch as nd
from test_native_dispatch import FakeIO, make_config


class CapacityIO(FakeIO):
    def __init__(self, config):
        super().__init__(config)
        self.peak = 0
        self.fail_key_once = None

    def cli(self, *args, **kwargs):
        if args[:3] == ("issue", "metadata", "set") and args[3] == "delivery":
            key = args[args.index("--key") + 1]
            value = args[args.index("--value") + 1]
            proposed = {**self.issues["delivery"]["metadata"], key: value}
            if encoded_size(proposed) > LIMIT:
                raise RuntimeError("metadata exceeds the 8KB size limit")
            if key == self.fail_key_once:
                self.fail_key_once = None
                raise RuntimeError(f"interrupted before {key}")
            self.peak = max(self.peak, encoded_size(proposed))
        return super().cli(*args, **kwargs)


class DeliveryCapacityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        config = make_config()
        self.io = CapacityIO(config)
        self.runner = nd.NativeDispatcher(config, mode="dev", io=self.io)
        self.runner.runtime_home = self.home
        self.runner._check_control_safe_for_write = lambda: None
        self.ticket = "1798812600." + "d" * 32 + ".verify.agent-verify"
        verify_ticket = "1798810800." + "v" * 32 + ".verify.agent-verify"
        review_ticket = "1798809200." + "r" * 32 + ".review.agent-review"
        dev_ticket = "1798808800." + "a" * 32 + ".dev.agent-dev"
        candidate = ":".join((dev_ticket, "a" * 40, "b" * 40, "-", "-", "e" * 40))
        review_chain = f"{review_ticket}:{candidate}"
        self.tested = f"{verify_ticket}:{review_chain}"
        self.published = f"{self.ticket}:1522:{'c' * 40}:{self.tested}"
        self.copies = dict(mtw_review_input=review_chain, mtw_reviewed=review_chain,
                           mtw_delivery=f"{self.ticket}:{verify_ticket}:{'c' * 40}")
        self.io.add_issue("delivery", status="in_review", assignee="agent-verify",
                          labels=("mtw:type:bug", "mtw:verify:deliver", "mtw:attempt:1"))
        self.meta = self.io.issues["delivery"]["metadata"]
        self.meta.update(
            self.copies,
            mtw_native_scope=config["native_scope"],
            mtw_ticket=self.ticket,
            mtw_consumed=verify_ticket,
            mtw_candidate=candidate,
            mtw_tested=self.tested,
            mtw_published=self.published,
            mtw_pr="1522",
            mtw_result=f"{self.ticket}:published",
            mtw_next=f"{verify_ticket}|mtw:verify:deliver|{self.tested}",
            mtw_native_retries="0",
            mtw_native_claim=nd.compact_json(dict(
                agent="agent-verify", role="verify", stage="mtw:verify:deliver", state="assigned",
                ticket=self.ticket, run_id="finished-delivery", input=self.tested,
            )),
            synthetic_retained_evidence="",
        )
        self.io.runs["delivery"] = [dict(id="finished-delivery", agent_id="agent-verify", status="completed")]
        self.meta["synthetic_retained_evidence"] = "x" * (7793 - encoded_size(self.meta))

    def handoff(self):
        return self.runner._complete_handoff(
            deepcopy(self.io.issues["delivery"]), ticket=self.ticket, next_status="in_review",
            add_labels=["mtw:verify:ci"], remove_labels=["mtw:verify:deliver"], unassign=True,
            next_key=f"{self.ticket}|mtw:verify:ci|{self.published}", extra_meta={"mtw_native_retries": "0"},
            clear_meta=("mtw_native_wait",),
        )

    def archives(self):
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in (self.home / "metadata-archive").glob("*.json")]

    def test_capacity_pressure_archives_exact_copies_and_completes_handoff(self):
        self.assertEqual(encoded_size(self.meta), 7793)
        retained = self.meta["synthetic_retained_evidence"]
        self.handoff()
        item = self.io.issues["delivery"]
        self.assertEqual(self.meta["mtw_consumed"], self.ticket)
        self.assertEqual(self.meta["mtw_published"], self.published)
        self.assertEqual(self.meta["synthetic_retained_evidence"], retained)
        self.assertIsNone(item["assignee_id"])
        self.assertIn("mtw:verify:ci", nd.issue_labels(item))
        self.assertNotIn("mtw_native_handoff", self.meta)
        self.assertLessEqual(self.io.peak, LIMIT)
        self.assertTrue(nd.NativeDispatcher._matches_next(item, self.ticket, self.meta["mtw_next"]))
        modified = dict(item, metadata={**self.meta, "mtw_published": self.published + "changed"})
        self.assertFalse(nd.NativeDispatcher._matches_next(modified, self.ticket, self.meta["mtw_next"]))
        legacy_key = f"{self.ticket}|mtw:verify:ci|{self.published}"
        legacy = dict(item, metadata={**self.meta, "mtw_next": legacy_key})
        self.assertTrue(nd.NativeDispatcher._matches_next(legacy, self.ticket, legacy_key))
        self.assertEqual([row["values"] for row in self.archives()], [self.copies])

    def check_interruption(self, key):
        self.io.fail_key_once = key
        with self.assertRaisesRegex(RuntimeError, f"interrupted before {key}"):
            self.handoff()
        self.assertEqual(self.meta["mtw_tested"], self.tested)
        self.assertEqual(self.meta["mtw_published"], self.published)
        self.assertNotEqual(self.meta["mtw_consumed"], self.ticket)
        self.assertEqual([row["values"] for row in self.archives()], [self.copies])
        self.handoff()
        self.assertEqual(self.meta["mtw_consumed"], self.ticket)

    def test_interruption_before_marker_preserves_tested_and_can_restart(self):
        self.check_interruption("mtw_native_handoff")

    def test_interruption_before_next_preserves_tested_and_can_restart(self):
        self.check_interruption("mtw_next")

    def test_conflicting_copy_preserves_metadata(self):
        self.meta["mtw_reviewed"] = self.meta["mtw_reviewed"][::-1]
        before = deepcopy(self.meta)
        with self.assertRaises(nd.IssueMetadataCapacityError):
            self.handoff()
        self.assertEqual(self.meta, before)
        self.assertEqual(self.archives(), [])

    def test_active_run_prevents_archival_and_transition(self):
        self.io.runs["delivery"][0]["status"] = "running"
        before = deepcopy(self.meta)
        self.handoff()
        self.assertEqual(self.meta, before)
        self.assertEqual(self.archives(), [])

    def test_without_capacity_pressure_ordinary_handoff_needs_no_archive(self):
        self.meta["synthetic_retained_evidence"] = ""
        self.handoff()
        self.assertEqual(self.meta["mtw_consumed"], self.ticket)
        self.assertEqual(self.archives(), [])


if __name__ == "__main__":
    unittest.main()
