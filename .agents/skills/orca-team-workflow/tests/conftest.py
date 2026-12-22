"""Pytest bootstrap ensuring scripts/ takes precedence over tests/contracts.py."""

from __future__ import annotations

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / "scripts"

for entry in (str(TESTS_DIR), str(SCRIPTS_DIR)):
    while entry in sys.path:
        sys.path.remove(entry)
sys.path.insert(0, str(TESTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR))

existing = sys.modules.get("contracts")
if existing is not None and Path(getattr(existing, "__file__", "")).resolve() == (TESTS_DIR / "contracts.py").resolve():
    del sys.modules["contracts"]
