"""Supply a frozen handbook to offline tests with no target Git mirror."""
import json
from pathlib import Path
from unittest.mock import patch

import qa_paths


def with_handbook(test):
    data = Path(__file__).parent / "fixtures/target/.mtw/qa/handbook.json"
    handbook = qa_paths.handbook(json.loads(data.read_text(encoding="utf8")))
    return patch("instructions._legacy_handbook", new=lambda repo: handbook)(test)
