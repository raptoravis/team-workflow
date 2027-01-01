"""Pinned read-only bundle copy and daily gift fixture coverage."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import instructions
import isolated_qa as runner
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


FEATURE = "supplies-bundle-localization-trade"
CASE = "supplies-localization"
PATH = path("localization")
SHA = "a" * 40
BINDING = dict(guides={}, isolated={}, supplemental={}, prerequisites={}, digest="b" * 64, handbook=("", {}))


def browser_report():
    specs = []
    for locale in ("en", "zh-CN", "zh-TW"):
        for width in (390, 1440):
            result = dict(status="passed", retry=0, duration=10,
                          stdout=[dict(text="MTW_EVENTS []"), dict(text="MTW_UNTRANSLATED []")])
            case = dict(projectName="chromium", expectedStatus="passed", results=[result])
            specs.append(dict(file="mtw-supplies-localization.spec.mjs", title=f"supplies-{locale}-{width}",
                              ok=True, tests=[case]))
    return dict(errors=[], stats=dict(expected=6, unexpected=0, flaky=0, skipped=0), suites=[dict(specs=specs)])


class SuppliesLocalization(unittest.TestCase):
    def test_pinned_display_only_path_and_capable_worker(self):
        for fid, target, required, binding in (
            (FEATURE, PATH, [], None),
            ("other", PATH, [], BINDING),
            (FEATURE, path("purchase"), [], BINDING),
            (FEATURE, path("daily-gift"), [], BINDING),
            (FEATURE, dict(PATH, profile="guest"), [], BINDING),
            (FEATURE, dict(PATH, requires=["paid"]), [], BINDING),
            (FEATURE, PATH, ["paid"], BINDING),
        ):
            self.assertIsNone(qa_paths.supplemental_case(fid, target, required, binding))
        io = catalog([PATH], version=2, fid=FEATURE)
        io.agents[0]["instructions"] += "\n" + qa_paths.FIXED_MARKER + "\n" + qa_paths.ISOLATED_MARKER
        with patch.object(qa_paths, "case_rules", return_value=BINDING):
            blocked = dispatch(io)
            self.assertEqual(blocked["dispatched"], 0)
            self.assertEqual(blocked["qa_gaps"][FEATURE + "/localization"], ["isolated_qa:" + CASE])
            io.agents[0]["instructions"] += "\n" + qa_paths.SUPPLIES_LOCALIZATION_MARKER
            self.assertEqual(dispatch(io)["dispatched"], 1)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["supplemental_case"], CASE)
        with patch.object(qa_paths, "worker_binding", return_value=BINDING):
            guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
            self.assertIn("--case supplies-localization --expected-sha DEPLOYED_SHA", guide)
            self.assertIn("untranslated_bundle_usage", guide)
            self.assertEqual(instructions.doki_qa_guide(
                item, dict(claim, supplemental_case="other"), io.scope, Path("/repo"), Path("/scripts")), "")

    def test_no_mixed_cases_remote_access_or_revision_drift(self):
        for mode, catalog_sha, expected, cases in (
            ("local", SHA, None, [CASE]), ("local", SHA, SHA, [CASE, "billing"]),
            ("project", SHA, SHA, [CASE]), ("remote", SHA, SHA, [CASE]),
            ("local", "c" * 40, SHA, [CASE]), ("local", SHA, "d" * 40, [CASE]),
        ):
            with self.subTest(mode=mode, expected=expected), patch.object(
                runner, "versions", return_value=dict(mode=mode, catalog_sha=catalog_sha, deployed_sha=SHA)
            ), patch.object(runner, "test_dependencies") as deps:
                with self.assertRaises(ValueError):
                    runner.execute(Path("."), cases, expected_sha=expected)
                deps.assert_not_called()

    def test_requires_complete_languages_viewports_and_clean_events(self):
        details, findings = runner.supplies_evidence(browser_report())
        self.assertEqual((len(details), findings), (6, {}))
        for fault in ("missing", "retry", "skipped", "write", "external", "no_observation", "wrong_locale"):
            report = browser_report()
            specs = report["suites"][0]["specs"]
            result = specs[-1]["tests"][0]["results"][0]
            if fault == "missing":
                specs.pop()
            elif fault == "retry":
                result["retry"] = 1
            elif fault == "skipped":
                result["status"] = "skipped"
            elif fault == "write":
                result["stdout"][0]["text"] = 'MTW_EVENTS ["blocked write"]'
            elif fault == "external":
                result["stdout"][0]["text"] = 'MTW_EVENTS ["external-block"]'
            elif fault == "no_observation":
                result["stdout"].pop()
            else:
                result["stdout"][1]["text"] = 'MTW_UNTRANSLATED ["bundle_player"]'
            with self.subTest(fault=fault), self.assertRaises(ValueError):
                runner.supplies_evidence(report)

    def test_missing_translation_survives_successful_fixture_execution(self):
        report = browser_report()
        spec = report["suites"][0]["specs"][0]
        spec["tests"][0]["results"][0]["stdout"][1]["text"] = 'MTW_UNTRANSLATED ["bundle_creator"]'
        _, findings = runner.supplies_evidence(report)
        self.assertEqual(findings, {"supplies-en-390": ["bundle_creator"]})
