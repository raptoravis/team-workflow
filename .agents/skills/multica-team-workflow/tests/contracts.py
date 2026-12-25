"""Run disjoint, balanced contract shards, including newly discovered tests in core."""
import argparse
import os
import unittest
from pathlib import Path

# Contract tests must never open a real password window on the developer's desktop.
os.environ.setdefault("MTW_PASSWORD_POPUP", "0")

ADMIN_MODULES = {
    "test_native",
    "test_native_health",
    "test_workflow_access",
    "test_workflow_admin",
    "test_admin_switch",
    "test_force_reconcile",
    "test_generalbot",
    "test_general_control",
    "test_general_patrol_optimization",
    "test_general_v2",
    "test_feishu_notify",
    "test_watchdog_identity",
    "test_watchdog_monitor",
    "test_watchdog_setup",
    "test_health_false_positives",
}

INSTALL_MODULES = {
    "test_wizard",
    "test_password_gate",
    "test_cleanup",
    "test_cleanup_worktrees",
    "test_shared_cleanup",
    "test_work_window",
    "test_node_refresh",
    "test_runtime_release",
    "test_runtime_auth",
    "test_runtime_arguments",
    "test_codex_binding",
    "test_engine_switch",
    "test_model_settings",
    "test_installation_sets",
    "test_installation_lock",
    "test_local_tools",
    "test_task_environment",
    "test_resource_prefix",
    "test_label_migration",
    "test_issue_views",
    "test_naming",
    "test_instructions",
    "test_cli_contracts",
}


def cases(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from cases(entry)
        else:
            yield entry


def shard(module):
    if module in ADMIN_MODULES:
        return "admin"
    if module in INSTALL_MODULES:
        return "install"
    return "core"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("core", "install", "admin"))
    args = parser.parse_args(argv)
    tests_dir = Path(__file__).resolve().parent
    loader = unittest.defaultTestLoader
    selected = unittest.TestSuite()
    for path in sorted(tests_dir.glob("test*.py")):
        if shard(path.stem) == args.suite:
            selected.addTests(loader.loadTestsFromName(path.stem))
    if loader.errors:
        raise SystemExit("\n".join(loader.errors))
    if not selected.countTestCases():
        raise SystemExit("Empty test shard")
    raise SystemExit(not unittest.TextTestRunner().run(selected).wasSuccessful())


if __name__ == "__main__":
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
