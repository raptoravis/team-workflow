"""Incident advice is bounded, conditional and cannot mutate controller evidence."""
from copy import deepcopy
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import incident_guidance as guidance
import project_rsi_worker as worker


class IncidentGuidance(unittest.TestCase):
    def packet(self, **changes):
        return dict(facts={"mtw_native_claim": {"role": "qa"}, "mtw_ticket": "current",
                           "mtw_consumed": "previous", **changes})

    def topics(self, packet):
        return [row["topic"] for row in worker.model_packet(packet).get("diagnostic_guidance", [])]

    def test_timeout_advice_requires_the_qa_role_and_a_current_ticket_or_restart(self):
        for ticket in ("current", "previous"):
            packet = self.packet(mtw_qa_retry_reason=ticket + ":service_timeout")
            self.assertEqual(self.topics(packet), ["service-timeout"])
        for changes in (
            dict(mtw_qa_retry_reason="stale:service_timeout"),
            dict(mtw_qa_retry_reason="current:story_load"),
            dict(mtw_qa_retry_reason="service_timeout"),
            dict(mtw_qa_retry_reason=["current:service_timeout"]),
            dict(mtw_native_claim={"role": "dev"}, mtw_qa_retry_reason="current:service_timeout"),
            dict(mtw_native_claim={"role": "qa", "qa_restart_reason": "service_timeout"}),
            dict(mtw_native_claim={"role": "qa", "qa_restart": "false", "qa_restart_reason": "service_timeout"}),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.topics(self.packet(**changes)), [])
        self.assertEqual(self.topics(self.packet(mtw_native_claim={
            "role": "qa", "qa_restart": True, "qa_restart_reason": "service_timeout"})), ["service-timeout"])

    def test_projection_adds_fixed_advice_without_mutating_evidence_or_reading_the_platform(self):
        packet = self.packet(mtw_qa_retry_reason="previous:service_timeout")
        packet.update(cause="qa_resume_exhausted", comments=[{"text": "PRIVATE incident text"}])
        original = deepcopy(packet)
        with patch("multica_api.cli", side_effect=AssertionError("unexpected platform access")):
            result = worker.model_packet(packet)
        self.assertEqual(packet, original)
        guides = result["diagnostic_guidance"]
        self.assertEqual([row["topic"] for row in guides], ["service-timeout", "qa-recovery"])
        self.assertTrue(all(row["advisory_only"] for row in guides))
        self.assertNotIn("PRIVATE", json.dumps(guides))
        self.assertLess(len(json.dumps(guides, ensure_ascii=False).encode("utf8")), 8000)
        self.assertEqual(result["facts"]["mtw_consumed"], "previous")

    def test_titles_comments_and_provider_timeouts_do_not_expand_ordinary_context(self):
        packet = self.packet()
        packet.update(title="service_timeout issue_metadata_capacity", cause="slow",
                      comments=[{"text": "qa_resume_exhausted"}], runs=[{"failure_class": "timeout"}])
        self.assertNotIn("diagnostic_guidance", worker.model_packet(packet))
        for cause in ("handoff", "queue", "issue_metadata_capacity"):
            self.assertEqual(self.topics(dict(packet, cause=cause)), [])
        self.assertEqual(self.topics(dict(packet, cause="qa_resume_exhausted")), ["qa-recovery"])
        self.assertEqual(self.topics(dict(self.packet(mtw_native_claim={"role": "dev"}),
                                         cause="qa_resume_exhausted")), [])

    def test_retrospectives_do_not_acquire_an_operational_recovery_procedure(self):
        packet = self.packet(mtw_qa_retry_reason="current:service_timeout")
        packet.update(mode="retrospective", cause="qa_resume_exhausted")
        self.assertNotIn("diagnostic_guidance", worker.model_packet(packet))

    def test_cross_node_advice_is_available_only_on_demand_without_platform_access(self):
        packet = self.packet()
        packet.update(title="cross-node-validation", cause="cross-node-validation")
        with patch("multica_api.cli", side_effect=AssertionError("unexpected platform access")):
            self.assertNotIn("diagnostic_guidance", worker.model_packet(packet))
            output = io.StringIO()
            with redirect_stdout(output):
                guidance.main(["--topic", "cross-node-validation"])
        result = json.loads(output.getvalue())
        self.assertEqual(result["topic"], "cross-node-validation")
        self.assertTrue(result["advisory_only"])
        result["checks"].clear()
        self.assertTrue(guidance.guide("cross-node-validation")["checks"])

    def test_guide_views_are_independent_and_unknown_topics_are_rejected(self):
        original = guidance.guide("service-timeout")
        edited = guidance.guide("service-timeout")
        edited["checks"].clear()
        self.assertEqual(guidance.guide("service-timeout"), original)
        self.assertEqual(guidance.guide("metadata-capacity")["topic"], "metadata-capacity")
        self.assertEqual(guidance.guide("dependency-integrity")["topic"], "dependency-integrity")
        with self.assertRaises(ValueError):
            guidance.guide("run-arbitrary-command")

    def test_explicit_dependency_guide_is_offline_and_not_automatically_injected(self):
        from contextlib import redirect_stdout
        from io import StringIO
        output = StringIO()
        with patch("multica_api.cli", side_effect=AssertionError("unexpected platform access")), redirect_stdout(output):
            guidance.main(["--topic", "dependency-integrity"])
        result = json.loads(output.getvalue())
        self.assertTrue(result["advisory_only"])
        self.assertTrue(result["checks"])
        self.assertEqual(self.topics(dict(self.packet(), cause="module_resolution")), [])


if __name__ == "__main__":
    unittest.main()
