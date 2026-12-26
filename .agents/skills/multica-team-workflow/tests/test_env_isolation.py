"""Contracts for ambient Multica env and password popup isolation under direct unittest runs."""
import ast
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402
import contracts  # noqa: E402
import workflow_admin  # noqa: E402

TESTS_DIR = env_isolation.TESTS_DIR
STDLIB_NAMES = getattr(sys, "stdlib_module_names", frozenset())


def _first_local_import_order(path):
    """Return (env_isolation_line, first_non_stdlib_line) for module-level imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    iso_line = None
    first_local = None
    for node in tree.body:
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name.split(".", 1)[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            if node.module:
                names = [node.module.split(".", 1)[0]]
        for name in names:
            if name == "env_isolation":
                if iso_line is None:
                    iso_line = node.lineno
            elif name not in STDLIB_NAMES:
                if first_local is None:
                    first_local = node.lineno
    return iso_line, first_local


def _polluted_env():
    env = os.environ.copy()
    env.pop("MTW_PASSWORD_POPUP", None)
    for key in env_isolation.AMBIENT_MULTICA_KEYS:
        env[key] = f"ambient-{key.lower()}"
    return env


class TestEnvIsolation(unittest.TestCase):
    def test_all_test_modules_import_env_isolation_before_local_imports(self):
        missing = []
        late = []
        for path in sorted(TESTS_DIR.glob("test*.py")):
            iso_line, first_local = _first_local_import_order(path)
            if iso_line is None:
                missing.append(path.name)
            elif first_local is not None and iso_line > first_local:
                late.append(f"{path.name} (env_isolation@L{iso_line} > local@L{first_local})")
        self.assertEqual(missing, [], f"Test modules missing top-level env_isolation import: {missing}")
        self.assertEqual(late, [], f"Test modules importing local modules before env_isolation: {late}")

    def test_contracts_reexports_shared_isolation_guard(self):
        self.assertEqual(contracts._AMBIENT_MULTICA_KEYS, env_isolation.AMBIENT_MULTICA_KEYS)
        self.assertIs(contracts._isolate_test_env, env_isolation.isolate_test_env)
        for key in (
            "MULTICA_AGENT_ID",
            "MULTICA_TASK_ID",
            "MULTICA_RUN_ID",
            "MULTICA_WORKSPACE_ID",
            "MULTICA_DAEMON_ID",
            "MULTICA_TASK_WORK_DIR",
            "MULTICA_TASK_ENV_FILE",
            "MULTICA_TASK_CONFIG_ROOT",
            "MULTICA_CLI_PATH",
            "MULTICA_GH_PATH",
        ):
            self.assertIn(key, env_isolation.AMBIENT_MULTICA_KEYS)

    def test_isolate_test_env_clears_ambient_vars_and_preserves_explicit_patches(self):
        polluted = {key: "ambient" for key in env_isolation.AMBIENT_MULTICA_KEYS}
        with patch.dict(os.environ, polluted):
            os.environ.pop("MTW_PASSWORD_POPUP", None)
            env_isolation.isolate_test_env()
            for key in env_isolation.AMBIENT_MULTICA_KEYS:
                self.assertNotIn(key, os.environ)
            self.assertEqual(os.environ.get("MTW_PASSWORD_POPUP"), "0")

            # Explicit override is respected via setdefault.
            os.environ["MTW_PASSWORD_POPUP"] = "1"
            env_isolation.isolate_test_env()
            self.assertEqual(os.environ.get("MTW_PASSWORD_POPUP"), "1")

            # Negative test assertions that inject MULTICA_TASK_ID via patch.dict still trigger require_admin().
            members = [{"user_id": "owner", "role": "owner"}]
            workflow_admin.require_admin(members, "owner")
            with patch.dict(os.environ, {"MULTICA_TASK_ID": "task-sim"}):
                with self.assertRaisesRegex(ValueError, "代用管理员"):
                    workflow_admin.require_admin(members, "owner")
            self.assertNotIn("MULTICA_TASK_ID", os.environ)
            workflow_admin.require_admin(members, "owner")

    def test_direct_unittest_discover_isolates_ambient_multica_env(self):
        env = _polluted_env()
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", str(TESTS_DIR), "-p", "test_workflow_admin.py"],
            cwd=str(TESTS_DIR.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")

        # Verify direct single-test invocation on test_wizard.Installation admin case passes under polluted env.
        wiz_proc = subprocess.run(
            [sys.executable, "-m", "unittest", "test_wizard.Installation.test_allow_dispatcher_and_admin_team_update"],
            cwd=str(TESTS_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(wiz_proc.returncode, 0, f"stdout={wiz_proc.stdout}\nstderr={wiz_proc.stderr}")

        # Verify importing test_wizard strips all ambient keys and sets MTW_PASSWORD_POPUP=0.
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import json, os, sys; "
                    f"sys.path.insert(0, {str(TESTS_DIR)!r}); "
                    "import test_wizard, env_isolation; "
                    "left = [k for k in env_isolation.AMBIENT_MULTICA_KEYS if k in os.environ]; "
                    "print(json.dumps({'left': left, 'popup': os.environ.get('MTW_PASSWORD_POPUP')}))"
                ),
            ],
            cwd=str(TESTS_DIR.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(probe.returncode, 0, f"stdout={probe.stdout}\nstderr={probe.stderr}")
        self.assertEqual(probe.stdout.strip().splitlines()[-1], '{"left": [], "popup": "0"}')

    def test_package_mode_unittest_isolates_ambient_multica_env(self):
        env = _polluted_env()
        proc = subprocess.run(
            [sys.executable, "-m", "unittest", "tests/test_workflow_admin.py"],
            cwd=str(TESTS_DIR.parent),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")


if __name__ == "__main__":
    unittest.main()
