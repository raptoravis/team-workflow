"""Project-owned execution inputs. All probes use disposable files and local commits."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import isolated_qa as qa
import qa_project
import qa_setup
import qa_sources
import project_policy as policy
import testbot_gate
import testbot_deploy
from setup_workflow import git


class ExecutionConfig(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--template=")

    def write(self, name, value):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf8")
        return path

    def commit(self):
        git(self.repo, "add", ".")
        git(self.repo, "-c", "user.name=Tests", "-c", "user.email=tests@localhost", "commit", "-m", "fixtures")
        return git(self.repo, "rev-parse", "HEAD")

    def test_backend_uses_exported_script_not_checkout_or_installed_module(self):
        layout = dict(qa_project.LEGACY, format="mtw-qa-layout-v1",
                      frontend="ui", backend="service", packages="lib", scripts="tools")
        self.write(qa_project.LAYOUT, layout)
        self.write(policy.RESOURCES, dict(qa_project.resources(), format="mtw-qa-resources-v1"))
        for name in ("service/tests", "ui/messages", "lib", "tools"):
            self.write(name + "/data", "ok")
        current = self.write(qa_sources.DIRECTORY + "/handover-test.py", "def test_input(): pass\n")
        sha = self.commit()
        current.write_text("never use the checkout", encoding="utf8")
        snapshot = self.root / "snapshot"
        qa.extract(self.repo, snapshot, sha, False)
        self.assertEqual(qa_project.layout(snapshot)["backend"], "service")
        with patch.object(qa, "run", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            qa.run_backend(qa.HANDOVER, snapshot / "service", Path("python"), {})
        fixture = snapshot / "service/tests/test_mtw_synthetic_handover.py"
        self.assertEqual(fixture.read_text(), "def test_input(): pass\n")
        for invalid in ("../data.py", "other/file.py", "missing.py", "run.cmd"):
            with self.assertRaises(qa_setup.SetupError):
                qa_sources.text(snapshot, invalid)

    def test_installers_require_lock_and_disallow_options_outside_policy(self):
        frontend = ["pnpm", "install", "--frozen-lockfile"]
        self.assertTrue(qa_setup._validate(frontend, "frontend"))
        self.assertFalse(qa_setup._validate(frontend, "isolated-frontend"))
        self.assertTrue(qa_setup._validate(frontend + ["--ignore-scripts"], "isolated-frontend"))
        for extra in (["--config.foo=x"], ["--prefix", ".."], ["--frozen-lockfile"]):
            self.assertFalse(qa_setup._validate(frontend + extra, "frontend"))
        cmd = ["pip", "install", "--require-hashes", "--no-deps", "--only-binary=:all:", "-r", "requirements.txt"]
        self.assertTrue(qa_setup._validate(cmd, "isolated-backend"))
        lock = self.write("requirements.txt", "sample==1.0 --hash=sha256:" + "a"*64)
        calls = []
        def run(args, *a, **kw):
            calls.append(args)
            return SimpleNamespace(returncode=0)
        env = self.root / "venv"
        qa_setup.backend_install(cmd, self.repo, lock, env, {}, run, 30)
        self.assertIn("venv", calls[0])
        self.assertEqual(Path(calls[1][0]).parents[1], env)
        self.assertIn("--isolated", calls[1])
        self.assertIn("--require-hashes", calls[1])
        for body in ("unlocked==1", "-r ../other", "--index-url https://example.org", "sample @ file:///example"):
            lock.write_text(body)
            with self.assertRaises(qa_setup.SetupError):
                qa_setup.backend_install(cmd, self.repo, lock, env, {}, run, 30)
        self.assertEqual(len(calls), 2)

    def test_vite_and_gunicorn_bind_only_loopback(self):
        config = json.loads((Path(__file__).parent / "fixtures/target" / policy.SERVER).read_text())
        config.update(backend=["-m", "gunicorn", "web:app", "--bind", "127.0.0.1:{port}"],
                      frontend=["node", "node_modules/vite/bin/vite.js", "--host", "127.0.0.1",
                                "--port", "{port}", "--strictPort"], isolated_frontend_flags=[])
        self.write(policy.SERVER, config)
        profile = qa_project.server(self.repo)
        self.assertEqual(qa_project.command(profile["backend"], 12001)[-1], "127.0.0.1:12001")
        self.assertIn("12002", qa_project.frontend_command(profile, 12002, isolated=True))
        for candidate in (dict(config, backend=[*config["backend"][:-1], "0.0.0.0:{port}"]),
                          dict(config, frontend=config["frontend"][:-1]), dict(config, environment={"PATH": "x"})):
            self.write(policy.SERVER, candidate)
            with self.assertRaises(qa_setup.SetupError):
                qa_project.server(self.repo)

    def test_layout_accounts_and_deployment_use_the_same_revision(self):
        settings = json.loads((Path(__file__).parent / "fixtures/target" / policy.ACCOUNTS).read_text())
        self.write(policy.LAYOUT, dict(qa_project.LEGACY, format="mtw-qa-layout-v1", backend="service", frontend="ui"))
        self.write(policy.ACCOUNTS, dict(settings, slots=[2], locale="zh-TW"))
        doc = policy.deployment()
        doc["environments"]["dev"]["path"] = "/version"
        self.write(policy.DEPLOY, doc)
        sha = self.commit()
        self.write(policy.ACCOUNTS, dict(settings, slots=[4]))
        self.write(policy.DEPLOY, dict(doc, qa_origin="https://unapproved.example"))
        cfg = qa_project.browser_settings(self.repo, sha)
        self.assertEqual((cfg["backend"], cfg["frontend"], cfg["path"]), ("service", "ui", "/version"))
        self.assertEqual(cfg["accounts"]["slots"], [2])
        with self.assertRaises(ValueError):
            qa_project.browser_settings(self.repo, self.commit())
        for bad in (dict(slots=[4]), dict(slots=[True]), dict(slots=[1, 1]), dict(password="untrusted"),
                    dict(login=dict(settings["login"], code_env="PATH"))):
            with self.assertRaises(ValueError):
                qa_project.accounts(dict(settings, **bad))

    def test_replay_interpreter_ignores_working_tree_and_windows_resolves_custom_venv(self):
        self.write(policy.LAYOUT, dict(qa_project.LEGACY, format="mtw-qa-layout-v1", backend="service"))
        self.write(policy.RESOURCES, dict(qa_project.resources(), format="mtw-qa-resources-v1", venv=".venv-qa"))
        sha = self.commit()
        self.write(policy.LAYOUT, {})
        self.write(policy.RESOURCES, {})
        service = self.repo / "service"
        self.assertEqual(qa.replay_interpreter(self.repo, sha).parents[1], service / ".venv-qa")
        python = self.write("service/.venv-qa/Scripts/python.exe", "fixture")
        argv = testbot_gate.test_argv([".venv-qa/Scripts/python", "-V"], cwd=service, windows=True)
        self.assertEqual(argv, [str(python), "-V"])

    def test_gate_renames_follow_ids_and_weakened_coverage_is_rejected(self):
        plan = json.loads((Path(__file__).parent / "fixtures/target" / policy.GATES).read_text())
        plan["online"]["cases"]["account.spec.ts"][0] = "updated account check"
        plan["cli"]["required"][0] = "updated CLI check"
        self.write(policy.GATES, plan)
        sha = self.commit()
        self.assertIn(("account.spec.ts", "updated account check"), testbot_deploy.online_policy(self.repo, sha)[3])
        self.assertIn("updated CLI check", testbot_gate.gates(self.repo, sha)["cli"]["required"])
        plan["online"]["ids"]["account.spec.ts"][0] = "unknown"
        self.write(policy.GATES, plan)
        with self.assertRaises(ValueError):
            testbot_deploy.online_policy(self.repo, self.commit())
        plan["contract"]["cli"] = plan["cli"]["minimum"] = 1
        self.write(policy.GATES, plan)
        with self.assertRaises(ValueError):
            testbot_gate.gates(self.repo, self.commit())
