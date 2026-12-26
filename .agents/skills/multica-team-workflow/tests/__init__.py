"""Package initializer ensuring offline test env isolation when tests/ is imported as a package."""
import sys
from pathlib import Path

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import env_isolation  # noqa: E402,F401
