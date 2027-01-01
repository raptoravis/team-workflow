"""Exercise long candidate artifact paths inside the unchanged QA guard."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

import env_isolation  # noqa: F401
import isolated_qa as runner


CHECK = """
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
from isolated_guard import install
from isolated_qa import _h5_fixture_root

base = Path(sys.argv[2])
root = _h5_fixture_root(base / "run-guarded")
install(root)

artifact = root / ("a" * 100) / ("b" * 100) / ("c" * 100) / "asset.webp"
assert len(str(artifact)) > 260
artifact.parent.mkdir(parents=True)
artifact.write_bytes(b"synthetic candidate artifact")
assert artifact.read_bytes() == b"synthetic candidate artifact"

outside = _h5_fixture_root(base) / "outside"
try:
    outside.write_bytes(b"must stay inside the run")
except PermissionError as exc:
    assert "outside sandbox" in str(exc), str(exc)
else:
    raise AssertionError("the guarded child could write outside its run root")
"""


class H5PackageLongPathTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows path namespace")
    def test_guard_allows_long_artifacts_only_under_the_run_root(self):
        base = Path(tempfile.gettempdir()).resolve()
        with runner.temporary_run_root(base, long_paths=True) as outer:
            (outer / "run-guarded").mkdir()
            check = runner.run(
                [sys.executable, "-I", "-S", "-B", "-c", CHECK, runner.HERE, outer],
                outer, runner.clean_env(outer), timeout=30,
            )
            self.assertEqual(check.returncode, 0, check.stdout.decode("utf-8", "replace"))
            self.assertFalse((outer / "outside").exists())
