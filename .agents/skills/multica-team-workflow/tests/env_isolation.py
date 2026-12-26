"""Shared offline test environment isolation for contracts.py and direct unittest runs."""
import os
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"

# Contract tests must never open a real password window on the developer's desktop.
# Strip ambient Multica task identity env vars so offline tests run identically
# inside a Multica agent task and in clean CI environments.
AMBIENT_MULTICA_KEYS = (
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
)


def isolate_test_env():
    """Disable interactive password popups by default and drop ambient Multica vars."""
    os.environ.setdefault("MTW_PASSWORD_POPUP", "0")
    for key in AMBIENT_MULTICA_KEYS:
        os.environ.pop(key, None)


for _folder in (str(SCRIPTS_DIR), str(TESTS_DIR)):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

isolate_test_env()
