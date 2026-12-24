"""Grouped contract test runner for orca-team-workflow (core / install / admin / all)."""

from __future__ import annotations

import importlib.util as _ilu
import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"

if __name__ != "__main__":
    # When pytest or unittest imports `contracts` with tests/ ahead of scripts/ on sys.path,
    # transparently replace this module slot with scripts/contracts.py.
    for _entry in (str(TESTS_DIR), str(SCRIPTS_DIR)):
        if _entry not in sys.path:
            sys.path.insert(0, _entry)
    _spec = _ilu.spec_from_file_location("contracts", SCRIPTS_DIR / "contracts.py")
    assert _spec is not None and _spec.loader is not None
    _mod = _ilu.module_from_spec(_spec)
    sys.modules[__name__] = _mod
    _spec.loader.exec_module(_mod)
else:
    import unittest

    for _entry in (str(TESTS_DIR), str(SCRIPTS_DIR)):
        while _entry in sys.path:
            sys.path.remove(_entry)
    sys.path.insert(0, str(TESTS_DIR))
    sys.path.insert(0, str(SCRIPTS_DIR))

    SUITES = {
        "core": [
            "test_contracts",
            "test_state_and_publisher",
            "test_dispatcher",
            "test_verify_gate",
            "test_finding_and_catalog",
            "test_doki_local_server",
            "test_synced_core",
            "test_verify_skill",
        ],
        "install": [
            "test_wizard",
            "test_cleanup_worktrees",
            "test_cli_contracts",
            "test_synced_install",
        ],
        "admin": [
            "test_work_window",
            "test_feishu_notify",
            "test_general_and_control",
            "test_review_fixes",
            "test_synced_admin",
        ],
    }

    def main(argv: list[str] | None = None) -> int:
        selected = (argv or sys.argv[1:] or ["all"])[0].strip().lower()
        if selected == "all":
            modules = [m for group in SUITES.values() for m in group]
        elif selected in SUITES:
            modules = SUITES[selected]
        else:
            print(f"Unknown suite {selected!r}; choose from: core, install, admin, all", file=sys.stderr)
            return 2

        loader = unittest.TestLoader()
        suite = unittest.TestSuite()
        for mod in modules:
            suite.addTests(loader.loadTestsFromName(mod))
        runner = unittest.TextTestRunner(verbosity=2)
        result = runner.run(suite)
        return 0 if result.wasSuccessful() else 1

    raise SystemExit(main())
