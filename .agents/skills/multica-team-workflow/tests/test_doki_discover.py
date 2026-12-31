"""Consumer-visible isolation, fixture identity and cleanup for Discover acceptance."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import doki_discover_verify as discover  # noqa: E402
import runtime_bundle  # noqa: E402

SCRIPTS = Path(discover.__file__).resolve().parent
RUN = subprocess.run


class LocalStack:
    """Tiny stack consumer: really starts Node with the intercepted child environment."""
    def __init__(self, repo, *, failure=None):
        self.repo = repo
        self.failure = failure
        self.cleaned = []
        self.children = []
        self.base_env = {**os.environ, "NODE_OPTIONS": ""}
        for key in list(self.base_env):
            if key.startswith("DOKI_DISCOVER_VERIFY_"):
                del self.base_env[key]
        self._spawn_background = self.spawn

    def spawn(self, command, **kwargs):
        self.children.append((command, kwargs))
        if kwargs["log_path"].name != "frontend.log":
            self.assert_backend = command
            return
        if self.failure == "config-drift":
            kwargs["env"]["DOKI_BUILD_TARGET"] = "test"
        child = RUN(["node", "-e", "const m = require('next/dist/server/config'); "
                     "m.default('phase-development-server', process.cwd()).then(c => console.log(JSON.stringify(c)))"],
                    cwd=kwargs["cwd"], env=kwargs["env"], capture_output=True, text=True, timeout=10)
        if child.returncode:
            raise RuntimeError(child.stderr)
        self.config = json.loads(child.stdout)

    def run_launch(self, *, state_dir, **kwargs):
        self.state = state_dir
        if self.failure == "launch":
            (state_dir / "partial-state").write_text("partial launch", encoding="utf8")
            raise RuntimeError("launch failed")
        zero = state_dir / "zero dotenv.cjs"
        zero.write_text("process.env.ZERO_DOTENV_PRELOAD = '1'", encoding="utf8")
        self.base_env["NODE_OPTIONS"] = f'--require="{zero.as_posix()}"'
        self._spawn_background(["python", "-B", str(state_dir / "backend_runner.py")],
                               cwd=self.repo / "backend", env=dict(self.base_env), log_path=state_dir / "backend.log")
        self._spawn_background(["node", "next"], cwd=self.repo / "frontend", env=self.base_env,
                               log_path=state_dir / "frontend.log")
        evidence = Path(self.assert_backend[-1])
        if self.failure != "fixture":
            (evidence / "fixtures.json").write_text("{}", encoding="utf8")
        if self.failure == "config":
            for path in evidence.glob("config-*.json"):
                path.unlink()
        return {"doctor": {"healthy": self.failure != "doctor"}, "stack": {"frontend_url": "http://127.0.0.1:12345"}}

    def run_cleanup(self, *, state_dir, evidence_dir, **kwargs):
        self.cleaned.append(state_dir)
        shutil.rmtree(state_dir)
        (evidence_dir / "cleanup.json").write_text(json.dumps({"removed": not state_dir.exists()}), encoding="utf8")
        return dict.fromkeys(("state_dir_removed", "ports_released", "next_cache_removed"), self.failure != "cleanup")


class DiscoverIsolationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(discover, "host_pressure", return_value=dict(state="ready")))
        folder = tempfile.TemporaryDirectory(prefix="discover isolated test ")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.repo = self.root / "repo"
        self.frontend = self.repo / "frontend"
        loader = self.frontend / "node_modules/next/dist/server/config.js"
        loader.parent.mkdir(parents=True)
        self.loader = loader
        loader.write_text("""const managed = process.env.DOKI_BUILD_TARGET === 'dev';
const source = { env: { NEXT_PUBLIC_PHONE_WORKS_ONLY: '1', NEXT_PUBLIC_DISCOVER_RELEASES: managed ? '0' : '1',
NEXT_PUBLIC_INTERNAL_WORLDS: managed ? '1' : '0', ZERO_DOTENV: process.env.ZERO_DOTENV_PRELOAD },
turbopack: { resolveAlias: managed ? {} : { '@/components/mobile-home/StaticWork': './src/components/mobile-home/StaticWorkDisabled.ts' } } };
Object.defineProperty(exports, 'default', { get: () => async () => source });
""", encoding="utf8")
        self.original_source = loader.read_bytes()

    def test_managed_and_unmanaged_isolate_flags_keep_zero_dotenv_and_leave_source_and_parent_unchanged(self):
        for managed in (False, True):
            with self.subTest(managed=managed):
                evidence = self.root / ("managed" if managed else "unmanaged")
                stack = LocalStack(self.repo)
                parent_env = dict(os.environ)
                with patch.object(discover.subprocess, "run") as browser:
                    discover.run_mode(stack, self.repo, evidence, managed)
                self.assertEqual(stack.config["env"], {
                    "NEXT_PUBLIC_PHONE_WORKS_ONLY": "0", "NEXT_PUBLIC_DISCOVER_RELEASES": "0",
                    "NEXT_PUBLIC_INTERNAL_WORLDS": "1" if managed else "0", "ZERO_DOTENV": "1"})
                record = json.loads(next(evidence.glob("config-*.json")).read_text("utf8"))
                self.assertEqual(record["original"]["env"]["NEXT_PUBLIC_PHONE_WORKS_ONLY"], "1")
                self.assertEqual(record["original"]["env"]["NEXT_PUBLIC_DISCOVER_RELEASES"], "0" if managed else "1")
                self.assertEqual(record["original"]["aliases"], record["effective"]["aliases"])
                self.assertEqual(browser.call_count, 1)
                self.assertEqual(browser.call_args.args[0][-1], "managed" if managed else "unmanaged")
                self.assertIn("--serve", stack.assert_backend)
                self.assertEqual(stack.assert_backend[-1], str(evidence))
                self.assertEqual(stack.base_env["NODE_OPTIONS"].count("--require"), 1)
                self.assertNotIn("--import", stack.base_env["NODE_OPTIONS"])
                self.assertNotIn("DOKI_BUILD_TARGET", stack.base_env)
                self.assertEqual(dict(os.environ), parent_env)
                self.assertEqual(self.loader.read_bytes(), self.original_source)
                self.assertEqual(len(stack.cleaned), 1)
                self.assertFalse(stack.state.exists())
                self.assertEqual(stack._spawn_background, stack.spawn)

    def test_launch_doctor_config_fixture_and_browser_failures_always_cleanup_without_claiming_pass(self):
        cases = (("launch", "launch failed"), ("doctor", "Unhealthy verification stack"),
                 ("config-drift", "Discover config preflight: unexpected build target"),
                 ("config", "Next loader override did not run"), ("fixture", "backend did not publish seed evidence"),
                 ("browser", "browser failed"), ("cleanup", "Verification cleanup incomplete"))
        for failure, message in cases:
            with self.subTest(failure=failure):
                stack = LocalStack(self.repo, failure=failure)
                evidence = self.root / failure
                with patch.object(discover.subprocess, "run", side_effect=RuntimeError("browser failed") if failure == "browser" else None) as browser:
                    with self.assertRaisesRegex(RuntimeError, message):
                        discover.run_mode(stack, self.repo, evidence, True)
                self.assertEqual(len(stack.cleaned), 1)
                self.assertFalse(stack.state.exists())
                self.assertTrue(json.loads((evidence / "cleanup.json").read_text("utf8"))["removed"])
                if failure not in ("browser", "cleanup"):
                    browser.assert_not_called()
                if failure != "cleanup":
                    report = json.loads((evidence / "failure.json").read_text("utf8"))
                    self.assertFalse(report["passed"])
                    self.assertIn(message, report["error"])
                self.assertEqual(stack._spawn_background, stack.spawn)

    def test_runtime_snapshot_contains_executable_preload_and_binding_modules(self):
        # Execute the shipped bytes, not merely a manifest or source-string assertion.
        files = runtime_bundle._files(SCRIPTS.parent, use_cache=False)
        bundle = self.root / "runtime snapshot"
        for name in ("doki_discover_preload.mjs", "doki_discover_catalog.mjs"):
            path = bundle / "scripts" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(files["scripts/" + name])
        child = RUN(["node", "--import=" + (bundle / "scripts/doki_discover_preload.mjs").as_uri(),
                     "--input-type=module", "-e", "const m = await import(" + json.dumps((bundle / "scripts/doki_discover_catalog.mjs").as_uri()) +
                     "); try { m.releaseBindings([], {items: []}) } catch (e) { console.log(e.message) }"],
                    capture_output=True, text=True, timeout=10, env=LocalStack(self.repo).base_env)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertIn("Discover fixture preflight: expected exactly 19", child.stdout)


class FixtureIdentityTests(unittest.TestCase):
    def test_seed_preserves_original_gameplay_and_marks_clones_without_modifying_reference(self):
        reference = {"packId": "fourteenth_floor", "contentHash": "source-hash", "contentVersion": "1.0.0",
                     "manifest": {"actionRulesVersion": 3, "language": "zh-CN", "pack_id": "fourteenth_floor",
                                  "id": "manifest_fourteenth_floor", "world_id": "world_fourteenth_floor",
                                  "presentation": {"campaign_title": "第十四层", "campaign_tagline": "原故事",
                                                   "campaign_image": "/assets/fourteenth_floor/cover.webp"}},
                     "rooms": [{"id": "arrival", "world_id": "world_fourteenth_floor",
                                "text": "original fourteenth_floor gameplay",
                                "media": {"background": "/assets/fourteenth_floor/rooms/arrival.webp",
                                          "audio": "https://media.example/fourteenth_floor/theme.ogg"}}],
                     "entities": [{"id": "world_fourteenth_floor", "kind": "world"}]}
        before = json.loads(json.dumps(reference))
        records, versions = [], {}

        class Row:
            def __init__(self, **values):
                self.__dict__.update(values)

        class Transaction:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def add(self, row):
                records.append(row)

            def flush(self):
                pass

        def remember(version, content, assets):
            versions[version] = json.loads(content)

        app = types.SimpleNamespace(state=types.SimpleNamespace(
            sessions=types.SimpleNamespace(begin=Transaction),
            content_repository=types.SimpleNamespace(remember_version=remember)))
        with patch.dict(sys.modules, {"app": types.ModuleType("app"), "app.storage": types.SimpleNamespace(Pack=Row, PackVersion=Row)}):
            fixtures = discover.seed_guest_catalog(app, reference)
        self.assertEqual(reference, before)
        original = versions["ver_fourteenth_floor"].copy()
        self.assertEqual(original.pop("_packVersionId"), "ver_fourteenth_floor")
        self.assertEqual(original, before)
        self.assertEqual(len(fixtures["items"]), 19)
        self.assertEqual(sum(item["cloneOf"] is None for item in fixtures["items"]), 1)
        for item in fixtures["items"]:
            pack = versions[item["releaseId"]]
            self.assertEqual(pack["packId"], item["packId"])
            self.assertEqual(pack["manifest"]["pack_id"], item["packId"])
            self.assertEqual(pack["rooms"], before["rooms"])
            self.assertEqual(pack["entities"], before["entities"])
            self.assertEqual(pack["manifest"]["world_id"], before["manifest"]["world_id"])
            self.assertEqual(pack["manifest"]["id"], before["manifest"]["id"])
            self.assertEqual(pack["manifest"]["presentation"]["campaign_image"],
                             before["manifest"]["presentation"]["campaign_image"])
            self.assertEqual(pack["manifest"]["presentation"]["campaign_tagline"],
                             before["manifest"]["presentation"]["campaign_tagline"])
            self.assertEqual(item["contentHash"], versions[item["releaseId"]]["contentHash"])
            self.assertEqual(item["contentVersion"], versions[item["releaseId"]]["contentVersion"])
            if item["cloneOf"]:
                self.assertEqual(item["cloneOf"], "fourteenth_floor")
                self.assertIn("验收克隆", item["title"])
        releases = [row for row in records if hasattr(row, "content_hash")]
        self.assertEqual([row.id for row in releases], [item["releaseId"] for item in fixtures["items"]])


if __name__ == "__main__":
    unittest.main()
