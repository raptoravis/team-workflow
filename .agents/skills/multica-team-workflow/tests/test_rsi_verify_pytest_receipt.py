"""Exercise the subprocess and receipt used by the Verify supplement command."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS = TESTS_DIR.parent / "scripts"


@unittest.skipUnless(importlib.util.find_spec("pytest"), "supplement requires the pytest interpreter")
class VerifyPytestReceiptTests(unittest.TestCase):
    def run_supplement(self, root, *nodes):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "verify_recipes.py"), "pytest-supplement", *nodes],
            cwd=root, capture_output=True, text=True, timeout=30,
        )

    def test_failure_and_fixture_output_stay_out_of_shared_and_saved_receipts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pytest.ini").write_text("[pytest]\nlog_file = raw.log\nlog_file_level = INFO\n",
                                             encoding="utf-8")
            source = root / "test_session.py"
            source.write_text(
                """import json
import logging
import os
import subprocess
import sys

import pytest

MARKER = "SyntheticSessionSentinel"

@pytest.mark.parametrize("session", [MARKER, "other"])
def test_session(session):
    if session != MARKER:
        return
    print(session)
    print(session, file=sys.stderr)
    logging.warning(session)
    os.write(1, session.encode())
    subprocess.run([sys.executable, "-c", "print('SyntheticSessionSentinel')"], check=True)
    assert session == "expected"

@pytest.fixture
def rejected_session():
    raise json.JSONDecodeError(MARKER, "", 0)

def test_fixture(rejected_session):
    pass

@pytest.mark.skip(reason=MARKER)
def test_skipped():
    pass

@pytest.mark.xfail(reason=MARKER)
def test_xfailed():
    assert False, MARKER
""",
                encoding="utf-8",
            )
            proc = self.run_supplement(root, source.name)
            receipt = root / "shared-receipt.json"
            receipt.write_text(proc.stdout, encoding="utf-8")
            self.assertFalse("SyntheticSessionSentinel" in receipt.read_text(encoding="utf-8") + proc.stderr)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertEqual(data["exit_code"], 1)
            self.assertEqual(data["collection_errors"], 0)
            self.assertEqual(data["collected"], 5)
            self.assertEqual(data["counts"], dict(passed=1, failed=2, skipped=1, xfailed=1))
            failures = {row["case"]: row["failures"] for row in data["cases"] if row["status"] == "failed"}
            self.assertEqual(failures, {
                "test_session.py::test_session#1": [dict(phase="call", type="AssertionError")],
                "test_session.py::test_fixture": [dict(phase="setup", type="JSONDecodeError")],
            })
            self.assertFalse((root / ".pytest_cache").exists())
            self.assertFalse((root / "raw.log").exists())
            self.assertFalse((root / "junit.xml").exists())

    def test_success_collection_failure_and_report_option(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            (root / "test_broken.py").write_text("raise ValueError('SyntheticCollectionSentinel')\n", encoding="utf-8")

            passed = self.run_supplement(root, "test_ok.py::test_ok")
            self.assertEqual(passed.returncode, 0, passed.stdout)
            self.assertEqual(json.loads(passed.stdout)["counts"], {"passed": 1})

            collection = self.run_supplement(root, "test_broken.py")
            self.assertFalse("SyntheticCollectionSentinel" in collection.stdout + collection.stderr)
            self.assertEqual(collection.returncode, 2)
            self.assertEqual(json.loads(collection.stdout)["collection_errors"], 1)

            refused = self.run_supplement(root, "test_ok.py", "--junitxml=junit.xml")
            self.assertEqual(refused.returncode, 4)
            self.assertFalse((root / "junit.xml").exists())

    def test_verify_role_routes_authenticated_supplement_through_receipt(self):
        sys.path.insert(0, str(SCRIPTS))
        self.addCleanup(sys.path.remove, str(SCRIPTS))
        import instructions

        role = instructions.template("multica-verifybot-gatekeeper")
        self.assertLess(len(role), 4500)
        self.assertIn('verify_recipes.py" pytest-supplement TEST_FILE', role)
        self.assertIn("仅留结构化回执和退出码", role)
