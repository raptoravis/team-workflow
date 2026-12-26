import sys
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import model_settings as models


AGY_CATALOG = [
    "gemini-4-neon-high",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-medium",
    "gemini-4-neon-low",
    "gemini-4-carbon-medium",
    "gemini-4-carbon-high",
    "gemini-4-carbon-low",
]


class ModelSettings(unittest.TestCase):
    def setUp(self):
        self.nodes = [dict(agent_name=role, role=role + "bot", engine="codex")
                      for role in ("QA", "Dev", "Review", "Verify")]
        self.catalog = [
            dict(slug="current", priority=1, visibility="list", default_reasoning_level="medium",
                 supported_reasoning_levels=[dict(effort=e) for e in ("low", "medium", "high", "xhigh")]),
            dict(slug="older", priority=2, visibility="list", default_reasoning_level="high",
                 supported_reasoning_levels=[dict(effort="high")]),
        ]
        self.full_codex_catalog = [
            *self.catalog,
            dict(slug="gpt-6.2-sol", priority=3, visibility="list", default_reasoning_level="low",
                 supported_reasoning_levels=[dict(effort=e) for e in ("low", "medium", "high", "xhigh")]),
        ]

    def test_role_defaults_and_saved_settings(self):
        with patch.object(models, "codex_catalog", return_value=self.full_codex_catalog):
            settings = models.select_settings([dict(n) for n in self.nodes], {})
            # Balanced default tiers by role: Dev=primary/high, Review=primary/medium, QA=fast/medium, Verify=fast/low
            self.assertEqual(settings["Dev"], dict(model="current", thinking_level="high"))
            self.assertEqual(settings["Review"], dict(model="current", thinking_level="medium"))
            self.assertEqual(settings["QA"], dict(model="gpt-6.2-sol", thinking_level="medium"))
            self.assertEqual(settings["Verify"], dict(model="gpt-6.2-sol", thinking_level="low"))
            previous = {"agents": [dict(self.nodes[1], model="older", thinking_level="high")]}
            # Normal update without --model-tier preserves saved settings
            reused = models.select_settings([dict(n) for n in self.nodes], previous)
            self.assertEqual(reused["Dev"], dict(model="older", thinking_level="high"))
            # Explicit --model-tier rebalances saved nodes cleanly
            fast = models.select_settings([dict(n) for n in self.nodes], previous, model_tier="fast")
            self.assertEqual(fast["Dev"], dict(model="current", thinking_level="medium"))
            self.assertEqual(fast["Review"], dict(model="gpt-6.2-sol", thinking_level="medium"))
            self.assertEqual(fast["QA"], dict(model="gpt-6.2-sol", thinking_level="low"))
            self.assertEqual(fast["Verify"], dict(model="gpt-6.2-sol", thinking_level="low"))
            # Quality tier preserves heavy reasoning profile
            quality = models.select_settings([dict(n) for n in self.nodes], previous, model_tier="quality")
            self.assertEqual(quality["Dev"], dict(model="current", thinking_level="xhigh"))
            self.assertEqual(quality["Review"], dict(model="current", thinking_level="xhigh"))
            self.assertEqual(quality["QA"], dict(model="current", thinking_level="high"))
            self.assertEqual(quality["Verify"], dict(model="current", thinking_level="high"))

    def test_overrides_and_invalid_pairs(self):
        with patch.object(models, "codex_catalog", return_value=self.catalog):
            result = models.select_settings([dict(n) for n in self.nodes], {}, "dev=older", "dev=high")
            self.assertEqual(result["Dev"]["model"], "older")
            self.assertEqual(result["Dev"]["thinking_level"], "high")
            for model, effort in (("codex=absent", None), (None, "dev=max"), ("typo=older", None)):
                with self.assertRaises(ValueError):
                    models.select_settings([dict(n) for n in self.nodes], {}, model, effort)
            with self.assertRaises(ValueError):
                models.select_settings([dict(n) for n in self.nodes], {}, model_tier="turbo")

    def test_catalog_uses_resolved_windows_shim(self):
        with patch.object(models.shutil, "which", return_value="C:/tools/codex.cmd"), \
             patch.object(models.subprocess, "run", return_value=subprocess.CompletedProcess(
                 [], 0, json.dumps({"models": self.catalog}))) as run:
            self.assertEqual(models.codex_catalog(), self.catalog)
            self.assertEqual(run.call_args.args[0][0], "C:/tools/codex.cmd")

    def test_dispatch_defaults_to_fast_model_and_reuses_saved_or_explicit_choice(self):
        node = dict(agent_name="Dispatch", role="Dispatchbot", engine="codex")
        with patch.object(models, "codex_catalog", return_value=self.full_codex_catalog):
            fresh = models.select_settings([dict(node)], {})
            self.assertEqual(fresh["Dispatch"], dict(model="gpt-6.2-sol", thinking_level="low"))
            previous = dict(agents=[dict(node, **fresh["Dispatch"])])
            self.assertEqual(models.select_settings([dict(node)], previous), fresh)
            old = dict(agents=[dict(node, model="current", thinking_level="high")])
            self.assertEqual(models.select_settings([dict(node)], old)["Dispatch"], dict(model="current", thinking_level="high"))
            override = models.select_settings([dict(node)], previous, "dispatch=older", "dispatch=high")
            self.assertEqual(override["Dispatch"], dict(model="older", thinking_level="high"))
            quality = models.select_settings([dict(node)], previous, model_tier="quality")
            self.assertEqual(quality["Dispatch"], dict(model="gpt-6.2-sol", thinking_level="medium"))

    def test_missing_fast_dispatch_model_requires_selection_and_worker_defaults_fallback_cleanly(self):
        node = dict(agent_name="Dispatch", role="Dispatchbot", engine="codex")
        for catalog in (self.catalog, [*self.catalog, dict(slug="gpt-6.2-sol", visibility="hide")]):
            with patch.object(models, "codex_catalog", return_value=catalog):
                with self.assertRaisesRegex(ValueError, "select --dispatch-model"):
                    models.select_settings([dict(node)], {})
                result = models.select_settings([dict(n) for n in self.nodes], {})
                self.assertEqual(result["Dev"], dict(model="current", thinking_level="high"))
                self.assertEqual(result["QA"], dict(model="current", thinking_level="medium"))
                self.assertEqual(result["Verify"], dict(model="current", thinking_level="low"))
        unsupported = dict(slug="gpt-6.2-sol", visibility="list", default_reasoning_level="high",
                           supported_reasoning_levels=[dict(effort="high")])
        with patch.object(models, "codex_catalog", return_value=[*self.catalog, unsupported]):
            with self.assertRaisesRegex(ValueError, "does not support effort low"):
                models.select_settings([dict(node)], {})
            with self.assertRaisesRegex(ValueError, "does not support effort medium"):
                models.select_settings([dict(node)], {}, model_tier="quality")

    def test_antigravity_role_tiering_and_family_prefix_and_effort_rewrite(self):
        agy_nodes = [
            dict(agent_name=role, role=role + "bot", engine="antigravity")
            for role in ("Dev", "Review", "QA", "Verify", "Dispatch", "General", "Test")
        ]
        with patch.object(models, "antigravity_catalog", return_value=AGY_CATALOG):
            balanced = models.select_settings([dict(n) for n in agy_nodes], {})
            self.assertEqual(balanced["Dev"], dict(model="gemini-4-neon-high", thinking_level=""))
            self.assertEqual(balanced["Review"], dict(model="gemini-4-neon-medium", thinking_level=""))
            self.assertEqual(balanced["QA"], dict(model="gemini-4-carbon-medium", thinking_level=""))
            self.assertEqual(balanced["Verify"], dict(model="gemini-4-carbon-low", thinking_level=""))
            self.assertEqual(balanced["Dispatch"], dict(model="gemini-4-carbon-low", thinking_level=""))
            self.assertEqual(balanced["General"], dict(model="gemini-4-carbon-medium", thinking_level=""))
            self.assertEqual(balanced["Test"], dict(model="gemini-4-carbon-medium", thinking_level=""))

            fast = models.select_settings([dict(n) for n in agy_nodes], {}, model_tier="fast")
            self.assertEqual(fast["Dev"]["model"], "gemini-4-neon-medium")
            self.assertEqual(fast["Review"]["model"], "gemini-4-carbon-medium")
            self.assertEqual(fast["QA"]["model"], "gemini-4-carbon-low")
            self.assertEqual(fast["Verify"]["model"], "gemini-4-carbon-low")

            quality = models.select_settings([dict(n) for n in agy_nodes], {}, model_tier="quality")
            self.assertEqual(quality["Dev"]["model"], "gemini-4-neon-xhigh")
            self.assertEqual(quality["Review"]["model"], "gemini-4-neon-xhigh")
            self.assertEqual(quality["QA"]["model"], "gemini-4-neon-high")
            self.assertEqual(quality["Dispatch"]["model"], "gemini-4-neon-medium")

            # Family prefix fans out cleanly per role via agy alias too
            prefix = models.select_settings([dict(n) for n in agy_nodes[:4]], {}, models="agy=gemini-4-neon")
            self.assertEqual(prefix["Dev"]["model"], "gemini-4-neon-high")
            self.assertEqual(prefix["Review"]["model"], "gemini-4-neon-medium")
            self.assertEqual(prefix["Verify"]["model"], "gemini-4-neon-low")

            # Effort override rewrites Antigravity slug when target exists in catalog
            rewritten = models.select_settings(
                [dict(agy_nodes[0]), dict(agy_nodes[3])], {},
                models="antigravity=gemini-4-neon-high", efforts="dev=xhigh verify=low",
            )
            self.assertEqual(rewritten["Dev"], dict(model="gemini-4-neon-xhigh", thinking_level=""))
            self.assertEqual(rewritten["Verify"], dict(model="gemini-4-neon-low", thinking_level=""))

    def test_clear_effort_for_provider_without_reasoning_control(self):
        nodes = [dict(agent_name="Dev", role="Devbot", engine="antigravity")]
        with patch.object(models, "antigravity_catalog", side_effect=ValueError("Antigravity executable not found")):
            settings = models.select_settings([dict(nodes[0])], {}, "antigravity=gemini-test", "dev=none")
            self.assertEqual(settings["Dev"], dict(model="gemini-test", thinking_level=""))
            settings = models.select_settings([dict(nodes[0])], {"agents": [dict(nodes[0], **settings["Dev"])]})
            self.assertEqual(settings["Dev"]["thinking_level"], "")
            with self.assertRaisesRegex(ValueError, "Discover antigravity's model catalog"):
                models.select_settings([dict(nodes[0])], {})

    def test_all_admin_and_worker_roles_and_aliases_across_tiers(self):
        all_roles = ("QA", "Dev", "Review", "Verify", "Dispatch", "Explore", "Issue", "Feature", "Scan", "Testcase", "Test", "General")
        codex_nodes = [dict(agent_name=r, role=r + "bot", engine="codex") for r in all_roles]
        with patch.object(models, "codex_catalog", return_value=self.full_codex_catalog):
            balanced = models.select_settings([dict(n) for n in codex_nodes], {})
            self.assertEqual(balanced["Dev"], dict(model="current", thinking_level="high"))
            self.assertEqual(balanced["Review"], dict(model="current", thinking_level="medium"))
            for r in ("QA", "Testcase", "Test", "General"):
                self.assertEqual(balanced[r], dict(model="gpt-6.2-sol", thinking_level="medium"), r)
            for r in ("Verify", "Dispatch", "Explore", "Issue", "Feature", "Scan"):
                self.assertEqual(balanced[r], dict(model="gpt-6.2-sol", thinking_level="low"), r)

            fast = models.select_settings([dict(n) for n in codex_nodes], {}, model_tier="fast")
            self.assertEqual(fast["Dev"], dict(model="current", thinking_level="medium"))
            self.assertEqual(fast["Review"], dict(model="gpt-6.2-sol", thinking_level="medium"))
            for r in ("QA", "Verify", "Dispatch", "Explore", "Issue", "Feature", "Scan", "Testcase", "Test", "General"):
                self.assertEqual(fast[r], dict(model="gpt-6.2-sol", thinking_level="low"), r)

            quality = models.select_settings([dict(n) for n in codex_nodes], {}, model_tier="quality")
            for r in ("Dev", "Review"):
                self.assertEqual(quality[r], dict(model="current", thinking_level="xhigh"), r)
            for r in ("QA", "Verify"):
                self.assertEqual(quality[r], dict(model="current", thinking_level="high"), r)
            for r in ("Dispatch", "Explore", "Issue", "Feature", "Scan", "Testcase", "Test", "General"):
                self.assertEqual(quality[r], dict(model="gpt-6.2-sol", thinking_level="medium"), r)

            # Alias cross-resolution: scan=... applies to Featurebot and test=... applies to Testcasebot
            aliased = models.select_settings(
                [dict(agent_name="Feat", role="Featurebot", engine="codex"),
                 dict(agent_name="TC", role="Testcasebot", engine="codex")],
                {},
                models="scan=older test.codex=older",
                efforts="scan=high test=high",
            )
            self.assertEqual(aliased["Feat"], dict(model="older", thinking_level="high"))
            self.assertEqual(aliased["TC"], dict(model="older", thinking_level="high"))
