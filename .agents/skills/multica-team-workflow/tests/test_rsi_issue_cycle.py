"""Regression coverage from DOKI-719 and DOKI-673 repeated handoffs."""
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import doki_discover_verify as discover  # noqa: E402
import h5_storage_matrix as matrix  # noqa: E402
import native_dispatch  # noqa: E402
import test_native_dispatch as fixtures  # noqa: E402
import verify_recipes  # noqa: E402
import worker_release_audit as releases  # noqa: E402


class ReleaseAuditTests(unittest.TestCase):
    def test_audit_exposes_mixed_and_unknown_releases_without_writing_or_blocking(self):
        io = fixtures.FakeIO(fixtures.make_config())
        expected, old = "a" * 24, "b" * 24
        # Keep every existing scope/permission marker.
        io.agents[0]["instructions"] += f'\npython /cache/releases/{old}/scripts/worker_context.py'
        with patch.object(releases, "expected_release", return_value=expected):
            result = native_dispatch.NativeDispatcher(io.config, mode="audit", dry_run=True, io=io).run()
        rows = [w for pool in result["pools"].values() for w in pool]
        self.assertIn("different", {r["release"]["state"] for r in rows})
        self.assertIn("unknown", {r["release"]["state"] for r in rows})
        self.assertEqual(result["exit_reason"], "audit_ok")
        self.assertEqual(result["writes"], 0)
        self.assertFalse(any(c[:2] in (("agent", "update"), ("issue", "update"), ("issue", "metadata")) for c in io.calls))

    def test_unique_version_is_observation_and_ambiguous_versions_are_not_a_match(self):
        v = "a" * 24
        text = f'C:\\cache\\releases\\{v}\\scripts\\native_verify.py'
        row = releases.inspect(dict(instructions=text), v)
        self.assertEqual((row["state"], row["pinned"]), ("matched", v))
        self.assertFalse(row["running_release_verified"])
        self.assertEqual(releases.inspect(dict(instructions=text + " /releases/" + "b"*24 + "/x"), v)["state"], "ambiguous")
        self.assertEqual(releases.inspect(dict(instructions="password=private"), v)["state"], "unknown")
        self.assertNotIn("private", json.dumps(releases.inspect(dict(instructions="password=private"), v)))


class H5MatrixTests(unittest.TestCase):
    def test_matrix_contains_paired_containers_all_three_apis_and_reported_neighbor_variants(self):
        cases = matrix.cases()
        self.assertEqual(len(cases), 144)
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        for api in ("localStorage", "sessionStorage", "indexedDB"):
            for form in ("parenthesized", "nested", "prefix", "suffix", "split", "template_expression"):
                for assignment in ("set", "append"):
                    for container in ("inline", "external"):
                        case = next(c for c in cases if c["id"] == f"display-{api}-{form}-{assignment}-{container}")
                        self.assertEqual(case["expected"], "allow")
            for form in ("direct", "global", "alias", "dynamic", "after_regex"):
                self.assertTrue(all(c["expected"] == "deny_or_review" for c in cases
                                    if c["id"].startswith(f"access-{api}-{form}-")))

    def test_all_failures_are_collected_and_a_permissive_screen_does_not_pass(self):
        screen = Mock(return_value="allow")
        result = matrix.evaluate(screen)
        self.assertFalse(result["passed"])
        self.assertEqual(screen.call_count, 144)
        self.assertEqual(sum(not c["passed"] for c in result["results"]), 36)
        self.assertTrue(all(isinstance(v, bytes) for call in screen.call_args_list for v in call.args[0].values()))
        denied = matrix.evaluate(lambda _: "deny")
        self.assertEqual(sum(not c["passed"] for c in denied["results"]), 108)
        self.assertFalse(matrix.evaluate(lambda _: "unexpected")["passed"])

    def test_old_literal_only_fix_still_exposes_parentheses_prefix_and_append_as_one_report(self):
        def old_screen(files):
            text = "\n".join(v.decode() for v in files.values())
            # Reproduce the old strategy: remove bare string assignments, then
            # treat any remaining API word as executable storage access.
            text = re.sub(r"textContent = '(?:localStorage|sessionStorage|indexedDB)';", "", text)
            return "deny" if re.search(r"localStorage|sessionStorage|indexedDB", text) else "allow"
        result = matrix.evaluate(old_screen)
        failed = [r["id"] for r in result["results"] if not r["passed"]]
        for neighbor in ("parenthesized-set", "prefix-set", "literal-append"):
            self.assertIn("display-localStorage-" + neighbor + "-inline", failed)
        self.assertEqual(len(result["results"]), 144)

    def test_recipe_is_selected_by_product_paths_only_at_ready_stage_one(self):
        args = ("github.com/raptoravis/dokiworlds", "dev", dict(id="other"), "mtw:verify:stage-1",
                dict(base="a"*40, tree="b"*40))
        paths = ("backend/app/authoring_cli/h5_release.py",)
        recipe, = verify_recipes.select(*args, paths=paths)
        self.assertEqual(recipe["name"], "h5-storage-matrix")
        for index, value in ((0, "github.com/other/repo"), (1, "main"), (3, "mtw:verify:ci"), (4, {})):
            changed = list(args)
            changed[index] = value
            self.assertEqual(verify_recipes.select(*changed, paths=paths), [])
        self.assertEqual(verify_recipes.select(*args, paths=("README.md",)), [])


class DiscoverPressureTests(unittest.TestCase):
    def test_busy_host_preserves_evidence_and_starts_no_stack_or_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stack = Mock()
            with patch.object(discover.os, "cpu_count", return_value=12), \
                    patch.object(discover.os, "getloadavg", return_value=(196, 200, 180), create=True):
                with self.assertRaises(discover.HostBusy):
                    discover.run_mode(stack, root, root / "evidence", True)
            stack.run_launch.assert_not_called()
            stack.run_cleanup.assert_not_called()
            result = json.loads((root / "evidence/failure.json").read_text())
            self.assertEqual((result["passed"], result["outcome"], result["launched"]), (False, "retry", False))
            self.assertEqual(json.loads((root / "evidence/host.json").read_text())["load_1m"], 196)

    def test_threshold_missing_load_and_invalid_samples(self):
        with patch.object(discover.os, "cpu_count", return_value=8):
            for load, expected in ((15.99, "ready"), (16, "busy"), (float("nan"), "unknown"), (-1, "unknown")):
                with patch.object(discover.os, "getloadavg", return_value=(load, 0, 0), create=True):
                    self.assertEqual(discover.host_pressure()["state"], expected)
            with patch.object(discover.os, "getloadavg", side_effect=OSError, create=True):
                self.assertEqual(discover.host_pressure()["state"], "unknown")


if __name__ == "__main__":
    unittest.main()
