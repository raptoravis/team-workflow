"""Offline snapshots for tests that mock the test executor. Never part of a release."""
from pathlib import Path
from unittest.mock import patch

import qa_sources


def sample(name):
    file = Path(__file__).parent / "fixtures/target" / qa_sources.DIRECTORY / (name + ".txt")
    if file.is_file():
        return file.read_text(encoding="utf8")
    # The remaining executor tests inspect only the report protocol, not application code.
    return ("# " if name.endswith(".py") else "// ") + name + "\n"


def with_samples(test):
    return patch.object(qa_sources, "text", new=lambda root, name: sample(name))(test)
