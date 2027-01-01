"""Persist actual pytest node IDs for collection/execution coverage comparison."""
import json
import os
from pathlib import Path

import pytest


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session):
    nodes = [item.nodeid for item in session.items]
    Path(os.environ['MTW_QA_COLLECTION']).write_text(json.dumps(nodes), encoding='utf8')
