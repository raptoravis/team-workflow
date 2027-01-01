"""Require browser evidence from both isolated quest gate projections."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import qa_samples
import isolated_qa as runner


class QuestGateBrowser(unittest.TestCase):
    @qa_samples.with_samples
    def test_browser_requires_backend_projections_and_both_screenshots(self):
        proof = dict(current="enabled", wrong_node="hidden", lock_reason_parity=True,
                     console_errors=[], unexpected_http=[])
        for missing in (None, "projection", "screenshot", "reason"):
            with self.subTest(missing=missing), TemporaryDirectory() as tmp:
                evidence = Path(tmp)
                src = evidence / "src"
                (src / "frontend").mkdir(parents=True)
                data = src / "quest-gate-data"
                data.mkdir()
                for scenario in runner.QUEST_GATE_SCENARIOS:
                    current = scenario == "current"
                    if current or missing != "projection":
                        (data / f"mtw-quest-gate-{scenario}.json").write_text(scenario, encoding="utf8")
                    if current or missing != "screenshot":
                        (evidence / f"quest-gate-{scenario}.png").touch()
                result = dict(proof, lock_reason_parity=missing != "reason")
                with patch.object(runner, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=json.dumps(result).encode())) as browser:
                    if missing == "projection":
                        with self.assertRaises(FileNotFoundError):
                            runner.run_quest_gate_browser(src, {}, evidence)
                        browser.assert_not_called()
                    elif missing:
                        with self.assertRaisesRegex(ValueError, "incomplete no-card"):
                            runner.run_quest_gate_browser(src, {}, evidence)
                    else:
                        self.assertEqual(runner.run_quest_gate_browser(src, {}, evidence), {"browser": proof})
                        page = src / "frontend/mtw-quest-gates"
                        for scenario in runner.QUEST_GATE_SCENARIOS:
                            self.assertEqual((page / f"{scenario}.json").read_text(encoding="utf8"), scenario)
