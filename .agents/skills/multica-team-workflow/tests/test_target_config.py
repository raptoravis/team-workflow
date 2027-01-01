"""Cross-project boundaries for managed QA and host-approved checks."""
from pathlib import Path
import json
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import checks
import dev_checks
import doki_local_server as srv
import instructions
import native_dispatch
import project_checks
import qa_paths
import qa_project
import qa_setup
from setup_workflow import git


class TargetConfig(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf8")
        return path

    def test_other_repository_never_receives_doki_operating_instructions(self):
        for surface in ("web", "cli"):
            text = instructions.worker_template("multica-qabot-runner", "qa", qa_surface=surface)
            text = instructions.cli_qa_instructions(text, {"qa_surface": surface})
            for forbidden in ("删最老档", "存档", "剧本", "gameplay", "doki_qa", "/api/deploy-info",
                              "npm --prefix frontend", "qa_mode=story"):
                self.assertNotIn(forbidden, text)
            self.assertIn(".mtw/roles/qa.md", text)
            self.assertEqual("qa_snapshot.py" in text, surface == "cli")

    def test_non_doki_name_collision_never_requires_doki_suite(self):
        d = SimpleNamespace(scope="x", config={}, repository="github.com/example/other", branch="main",
                            _pool_status={"qa": []}, report={})
        case = dict(id="chapter-travel-scope", profile="api", requires=[], focus="check", expected="ok")
        target = dict(feature=dict(id="v3-objective-route-recap"), category="other", path=case)
        dispatcher = native_dispatch.NativeDispatcher
        desc = dispatcher._build_qa_session_description(d, "ticket", "a"*40, target)
        self.assertNotIn("SQLite", desc)
        self.assertFalse(dispatcher._qa_environment_gap(d, dict(description=desc, id="x")))

    def test_profiles_are_data_and_cannot_grant_a_capability(self):
        index = dict(qa_profiles=qa_paths.PROFILE_PATH)
        rules = qa_paths.profile_rules(index, lambda path: dict(
            format="mtw-qa-profiles-v1", profiles={"inventory": ["readonly"]}))
        case = dict(id="audit", profile="inventory", requires=["readonly"], focus="check", expected="ok")
        self.assertEqual(qa_paths.paths_for(dict(id="x", paths=[case]), False, rules), [case])
        self.assertFalse(qa_paths.supports(dict(qa_paths=True, qa_capabilities=set()), case))
        with self.assertRaises(ValueError):
            qa_paths.paths_for(dict(id="x", paths=[dict(case, requires=["admin"])]), False, rules)
        for profile in ("web", "api", "cli"):
            qa_paths.paths_for(dict(id="x", paths=[dict(case, profile=profile, requires=[])]), False)
        with self.assertRaises(ValueError):
            qa_paths.profile_rules(dict(qa_profiles="../outside"), lambda _: {})

    def test_server_settings_are_bounded_and_pinned_to_loopback(self):
        spec = json.loads((Path(__file__).parent / "fixtures/target" / qa_project.SERVER).read_text())
        spec["backend"][2] = "example.server:api"
        spec["frontend_ports"] = [32001, 32003]
        self.write(qa_project.SERVER, spec)
        parsed = qa_project.server(self.root)
        self.assertEqual(list(parsed["frontend_ports"]), [32001, 32002, 32003])
        self.assertIn("example.server:api", qa_project.command(parsed["backend"], 33000))
        for change in [dict(environment={"PATH": "x"}), dict(health="//evil"),
                       dict(backend_ports=[1, 10]), dict(backend_environment={"APP_ENV": "prod"}),
                       dict(frontend=["cmd", "/c", "echo"])]:
            self.write(qa_project.SERVER, dict(spec, **change))
            with self.assertRaises(qa_setup.SetupError):
                qa_project.server(self.root)

    def test_installer_and_cache_follow_target_layout(self):
        layout = dict(qa_project.LEGACY, format="mtw-qa-layout-v1", backend="service", backend_lock="service.lock")
        self.write(qa_project.LAYOUT, layout)
        self.write(qa_setup.PATH, dict(format=qa_setup.FORMAT, profiles={
            "server-backend": [dict(argv=["uv", "sync", "--locked"], timeout=60)]}))
        lock = self.write("service/service.lock", {})
        def install(cmd, *, cwd, env, **kwargs):
            self.assertEqual(cwd, self.root / "service")
            exe = srv._venv_python(Path(env["UV_PROJECT_ENVIRONMENT"]))
            exe.parent.mkdir(parents=True)
            exe.touch()
            return SimpleNamespace(returncode=0)
        with patch.object(srv.shutil, "which", return_value="uv"), patch.object(srv.subprocess, "run", side_effect=install):
            first = srv._ensure_backend_venv(self.root, self.root, self.root)
            lock.write_text("changed")
            second = srv._ensure_backend_venv(self.root, self.root, self.root)
            self.assertNotEqual(first, second)
        for invalid in ("../outside", "C:/outside", ".git", "frontend", "CON"):
            self.write(qa_project.LAYOUT, dict(layout, backend=invalid))
            with self.assertRaises(qa_setup.SetupError):
                qa_project.layout(self.root)

    def test_checks_read_base_only_and_preserve_host_requirements(self):
        host = dict(executor="host", commands=[["common"]], scoped_commands=[
            dict(paths=["api/"], commands=[["test-api"]])])
        doc = dict(host, format="mtw-checks-v1", scoped_commands=[
            dict(paths=["service/"], commands=[["test-api"]])])
        git(self.root, "init", "--template=")
        path = self.write(project_checks.PATH, doc)
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "base")
        sha = git(self.root, "rev-parse", "HEAD")
        path.write_text("untrusted")
        spec = project_checks.at_revision(host, self.root, sha)
        for changed in ("api/x", "service/x"):
            self.assertEqual(checks.select_commands_for_paths(spec, [changed]), [["common"], ["test-api"]])
        with self.assertRaises(ValueError):
            project_checks.bind(host, dict(doc, commands=[["unapproved"]]))

    def test_declared_focus_preserves_serial_commands_and_forbids_shell_override(self):
        doc = json.loads((Path(__file__).parent / "fixtures/target" / project_checks.PATH).read_text())
        host = dict(executor="host", commands=doc["commands"], scoped_commands=doc["scoped_commands"])
        portable = project_checks.bind(host, doc, platform="posix")
        self.assertEqual(checks.select_commands_for_paths(portable, ["docs/x"]),
                         checks.select_commands_for_paths(host, None))
        self.assertNotIn("cache", portable)
        spec = project_checks.bind(host, doc, platform="windows")
        plan = dev_checks.plan(spec, "example/app", ["backend/tests/test_example.py"], ordinary=True)
        self.assertEqual(plan["mode"], "focused")
        self.assertEqual(plan["steps"][-1], ("backend", [*doc["focus"]["backend"]["argv"], "tests/test_example.py"]))
        self.assertEqual([cmd for _, cmd in plan["steps"][1:1+len(host["commands"])]], host["commands"])
        full = dev_checks.plan(spec, "example/app", ["deploy/x"], ordinary=True)
        self.assertEqual(len(full["parallel"]["prefix"]), len(host["commands"]) + 1)
        calls = []
        def record(cwd, command, log):
            calls.append((cwd, command))
            log.write_bytes(b"ok")
            return 0

        result = dev_checks.execute(full, {}, self.root / "logs", lambda: True, run=record)
        self.assertTrue(result["ok"])
        self.assertCountEqual(calls, full["steps"])
        self.assertEqual(calls[:len(host["commands"]) + 1], full["steps"][:len(host["commands"]) + 1])
        doc["focus"]["backend"]["argv"] = ["cmd", "/c"]
        with self.assertRaises(ValueError):
            project_checks.bind(host, doc)
