"""Regression tests for stage-1 verification receipt binding and preflight/run-checks/finalize order."""
from datetime import timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
import env_isolation  # noqa: E402,F401

SCRIPTS_DIR = TESTS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import instructions
import test_native_verify as tnv


class VerifyReceiptOrderContractTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.enterContext(patch("verification_receipt.Path.home", return_value=Path(root.name).resolve()))

    def _stage1_verifier(self, tmp, ticket):
        base = Path(tmp).resolve()
        work = base / "work"
        work.mkdir(exist_ok=True)
        spec = base / "checks.json"
        spec.write_text(json.dumps({"executor": "host", "commands": [["python", "-V"]]}), encoding="utf-8")
        io = tnv.FakeVerifyIO(work)
        claim, meta = tnv.NativeVerifyTests._seed_issue(self, io, stage="mtw:verify:stage-1", ticket=ticket)
        io.runs[tnv.ISSUE_ID].append({"id": "run-verify-active", "agent_id": tnv.VER_ID, "status": "running"})
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="run-verify-active"))
        verifier = tnv.NativeVerifyTests._make_verifier(self, io)
        return io, verifier, spec, base

    def test_verify_instructions_document_receipt_binding_and_stay_within_size_budget(self):
        role = instructions.template("multica-verifybot-gatekeeper")
        worker = instructions.worker_template("multica-verifybot-gatekeeper", "verify")
        self.assertTrue(worker.startswith(role))
        self.assertLess(len(role), 4500)
        for expected in (
            "本地回执无时长 TTL",
            "mtw_native_preflight",
            "checks.json 及日志摘要（勿改原日志）",
            "重跑 preflight 会刷新它并使旧回执失效",
            "stage-1 切勿在 run-checks 与 finalize 间再 preflight",
            "missing_or_stale_check_receipt",
            "换新 --evidence-dir 重跑一次 run-checks 再立即 finalize",
            "禁伪造回执",
        ):
            self.assertIn(expected, role)

    def test_stage1_receipt_has_no_ttl_when_preflight_is_not_reexecuted(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, verifier, spec, base = self._stage1_verifier(tmp, f"501.n1.verify.{tnv.VER_ID}")
            pf = verifier.preflight(auto_report=True)
            self.assertEqual(pf["outcome"], "ready")
            rc = verifier.run_checks(checks_file=str(spec), evidence_dir=str(base / "ev1"), scope_by_diff=True)
            self.assertTrue(rc["ok"])
            # Advancing wall-clock time without re-running preflight must NOT expire the receipt.
            io.now_dt = io.now_dt + timedelta(hours=3)
            fin = verifier.finalize()
            self.assertEqual(fin["outcome"], "tested", fin)

    def test_stage1_preflight_after_run_checks_invalidates_receipt_and_fresh_run_checks_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            io, verifier, spec, base = self._stage1_verifier(tmp, f"502.n2.verify.{tnv.VER_ID}")
            pf1 = verifier.preflight(auto_report=True)
            self.assertEqual(pf1["outcome"], "ready")
            rc1 = verifier.run_checks(checks_file=str(spec), evidence_dir=str(base / "ev1"), scope_by_diff=True)
            self.assertTrue(rc1["ok"])

            # Re-running preflight after run-checks updates mtw_native_preflight.checked_at,
            # invalidating the previously recorded Receipt.identity even on the exact same tree/HEAD.
            io.now_dt = io.now_dt + timedelta(minutes=19)
            pf2 = verifier.preflight(auto_report=True)
            self.assertEqual(pf2["outcome"], "ready")
            stale = verifier.finalize()
            self.assertEqual(stale["outcome"], "human", stale)
            self.assertEqual(stale["reasons"], ["missing_or_stale_check_receipt"])
            self.assertIs(stale.get("reported"), False)

            # Running a fresh run-checks against the updated preflight into a clean evidence dir recovers finalize.
            rc2 = verifier.run_checks(checks_file=str(spec), evidence_dir=str(base / "ev2"), scope_by_diff=True)
            self.assertTrue(rc2["ok"])
            fin = verifier.finalize()
            self.assertEqual(fin["outcome"], "tested", fin)


if __name__ == "__main__":
    unittest.main()
