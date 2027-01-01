"""Run the same QA entry against an independently registered, local target."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import isolated_qa as runner
import project_policy as policy
import project_qa
import testbot_deploy
from setup_workflow import git, repository_id


class ProjectQA(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.repo, self.origin = (root / v for v in ("admin", "bootstrap", "origin"))
        for folder in (self.home, self.repo, self.origin):
            folder.mkdir()
        git(self.origin, "init", "-b", "staging", "--template=")
        git(self.repo, "init", "--template=")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        self.identity = dict(repository=repository_id(self.repo), branch="staging")
        self.cmd = [sys.executable, "-I", "smoke.py"]
        self.write(self.home / "native.json", dict(self.identity, repo_dir=str(self.repo)))
        self.write(self.home / "checks.json", dict(executor="host", commands=[["git", "diff", "--check"]],
                                                   allowed_commands=[self.cmd]))
        self.write(self.origin / policy.PROJECT, dict(self.identity, format="mtw-project-v1",
                                                       capabilities=["qa_cases", "checks"]))
        self.spec = dict(self.identity, format="mtw-qa-adapter-v1", adapter="project", mode="managed", cases=dict(
            smoke=[dict(argv=self.cmd, timeout=10)], unapproved=[dict(argv=["node", "other.js"], timeout=10)]))
        self.write(self.origin / ".env", "EXAMPLE=synthetic")
        self.write(self.origin / "smoke.py", "import os,pathlib\nassert not pathlib.Path('.env').exists()\n"
                   "assert not os.getenv('MTW_ENV_PROBE')\npathlib.Path('ran').touch()\n")
        self.enterContext(patch.object(project_qa, "installed_home", return_value=self.home))
        self.enterContext(patch.dict(os.environ, MTW_ENV_PROBE="filtered"))
        self.sha = self.commit()

    @staticmethod
    def write(path, data):
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(json.dumps(data) if isinstance(data, dict) else data, encoding="utf8")

    def commit(self):
        self.write(self.origin / policy.ADAPTER, self.spec)
        git(self.origin, "add", ".")
        git(self.origin, "-c", "user.name=Tests", "-c", "user.email=tests@localhost",
            "-c", "commit.gpgsign=false", "commit", "-m", "QA configuration")
        return git(self.origin, "rev-parse", "HEAD")

    def test_disposable_execution_and_grants(self):
        self.assertEqual(testbot_deploy.qa_versions(self.repo)["branch"], "staging")
        for name, ref in (("unapproved", self.sha), ("smoke", "a"*40)):
            with self.assertRaises(ValueError), patch.object(runner, "run", side_effect=AssertionError):
                runner.execute(self.repo, [name], expected_sha=ref)
        result = runner.execute(self.repo, ["smoke"], expected_sha=self.sha)
        self.assertTrue(result["passed"])
        self.assertEqual(result["cases"]["smoke"]["steps"], 1)
        for root in (self.origin, self.repo):
            self.assertFalse((root / "ran").exists())
        self.assertFalse((self.repo / "smoke.py").exists())

    def test_cannot_enable_live_adapter_or_accept_a_changed_tip(self):
        self.spec["adapter"] = "doki"
        with self.assertRaises(ValueError):
            runner.execute(self.repo, ["smoke"], expected_sha=self.commit())
        self.spec["adapter"] = "project"
        sha = self.commit()

        def advance(*args, **kwargs):
            self.spec["branch"] = "other"
            self.commit()
            return type("Result", (), {"returncode": 0})()

        with patch.object(runner, "run", side_effect=advance), self.assertRaisesRegex(ValueError, "changed"):
            runner.execute(self.repo, ["smoke"], expected_sha=sha)
