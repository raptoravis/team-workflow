"""Forecast real intermediate pressure without changing evidence or write decisions."""
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import env_isolation  # noqa: F401
from metadata_budget import MetadataBudget, encoded_size
from native_dispatch import NativeDispatcher


class MetadataBudgetTests(unittest.TestCase):
    def test_intermediate_overflow_remains_visible_after_later_cleanup(self):
        original = {"evidence": "PRIVATE" + "x" * 6900}
        before = deepcopy(original)
        budget = MetadataBudget(original)
        budget.update("set", "marker", "y" * 800)
        budget.update("set", "next", "z" * 800)
        budget.update("delete", "evidence")
        report = budget.summary()
        self.assertEqual(original, before)
        self.assertGreater(report["peak_bytes"], 8192)
        self.assertLess(report["final_bytes"], 8192)
        self.assertFalse(report["within_limit"])
        self.assertEqual(report["first_over_limit"]["key"], "next")
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_utf8_and_wire_escaping_are_counted(self):
        self.assertEqual(encoded_size({"x": "汉"}), len('{"x":"汉"}'.encode()))
        self.assertEqual(encoded_size({"x": "<>&\u2028\u2029"}),
                         len(br'{"x":"\u003c\u003e\u0026\u2028\u2029"}'))

    def test_no_writes_or_unsupported_input_cannot_certify_capacity(self):
        budget = MetadataBudget({})
        self.assertIsNone(budget.summary()["within_limit"])
        self.assertEqual(budget.summary()["status"], "not_executed")
        budget.update("set", "key", object())
        self.assertEqual(budget.summary()["status"], "unavailable")
        self.assertIsNone(budget.summary()["within_limit"])

    def test_published_views_do_not_mutate_later_forecasts(self):
        budget = MetadataBudget({"proof": "x" * 8000})
        budget.update("set", "next", "y" * 1000)
        first = budget.summary()
        first["steps"][0]["key"] = "changed"
        first["first_over_limit"]["key"] = "changed"
        budget.update("delete", "next")
        later = budget.summary()
        self.assertEqual(later["steps"][0]["key"], "next")
        self.assertEqual(later["first_over_limit"]["key"], "next")

    def test_dry_handoff_reports_actual_marker_and_next_peak_without_platform_calls(self):
        runner = NativeDispatcher.__new__(NativeDispatcher)
        runner.dry_run, runner.runtime_home = True, None
        runner.report = {"actions": []}
        runner.io = SimpleNamespace(cli=Mock(side_effect=AssertionError("platform access")))
        runner._finish_handoff = Mock()
        item = dict(id="issue", status="in_review", assignee_id="worker", labels=[],
                    metadata={"proof": "PRIVATE" + "x" * 6900, "mtw_result": "ticket:review"})
        before = deepcopy(item)
        runner._complete_handoff(item, ticket="ticket", next_status="in_review",
                                 next_key="ticket|stage|" + "y" * 1000)
        forecast = runner.report["metadata_forecast"]["issue"]
        self.assertFalse(forecast["within_limit"])
        self.assertIn(forecast["first_over_limit"]["key"], ("mtw_native_handoff", "mtw_next"))
        self.assertIn("mtw_consumed", [step["key"] for step in forecast["steps"]])
        self.assertEqual(item, before)
        runner.io.cli.assert_not_called()
        self.assertNotIn("PRIVATE", json.dumps(forecast))
        self.assertNotIn("blocked", runner.report)

    def test_normal_operation_does_not_create_a_forecast(self):
        runner = NativeDispatcher.__new__(NativeDispatcher)
        runner.dry_run, runner.report = False, {}
        runner._begin_metadata_forecast(dict(id="issue", metadata={}))
        self.assertNotIn("metadata_forecast", runner.report)

    def test_consumed_prepared_recovery_is_also_forecast_without_replaying_results(self):
        runner = NativeDispatcher.__new__(NativeDispatcher)
        runner.dry_run, runner.runtime_home = True, None
        runner.report = {"actions": []}
        runner.io = SimpleNamespace(cli=Mock(side_effect=AssertionError("platform access")))
        runner._issue_runs = Mock(return_value=[])
        runner._check_control_safe_for_write = Mock(return_value=None)
        runner._finish_handoff = Mock()
        plan = dict(ticket="ticket", already_consumed=True, owner=None, phase="prepared",
                    original_status="in_review", next_status="in_review",
                    add_labels=[], remove_labels=[], clear_meta=["mtw_native_wait"])
        item = dict(id="issue", status="in_review", assignee_id=None, labels=[],
                    metadata=dict(mtw_ticket="ticket", mtw_consumed="ticket", mtw_native_wait="ci",
                                  mtw_native_handoff=json.dumps(plan)))
        before = deepcopy(item)
        runner._resume_consumed_handoff(item)
        forecast = runner.report["metadata_forecast"]["issue"]
        self.assertEqual([(step["operation"], step["key"]) for step in forecast["steps"]],
                         [("delete", "mtw_native_wait")])
        self.assertEqual(item, before)
        runner.io.cli.assert_not_called()
        runner._finish_handoff.assert_called_once()


if __name__ == "__main__":
    unittest.main()
