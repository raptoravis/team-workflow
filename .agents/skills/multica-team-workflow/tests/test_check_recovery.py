"""Host checks never turn setup interruptions or stale logs into acceptance."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import check_runtime as checks
import dev_checks as dev
import native_verify as nv
import test_native_verify as vf


class CheckRecovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.home = self.root / "trusted"
        self.home.mkdir()
        self.spec = self.home / "checks.json"
        self.commands = checks.BATCH + [["python", "after.py"]]
        self.spec.write_text(json.dumps(dict(executor="host", commands=self.commands)), encoding="utf-8")
        self.enterContext(patch.object(checks, "_environment", return_value="trusted"))

    def test_install_classification_only_accepts_known_transient_download_failures(self):
        log = self.root / "log"
        for cmd, line, transient in (
            (checks.NPM_CI, "npm error code ETIMEDOUT", True),
            (checks.NPM_CI, "npm ERR! code ECONNRESET\nnpm ERR! network", True),
            (checks.NPM_CI, "npm error code EAI_AGAIN\nnpm error code EACCES", False),
            (checks.NPM_CI, "npm error code E502\ncertificate has expired", False),
            (checks.NPM_CI, "npm error code EUSAGE", False),
            (checks.BATCH[0], "Failed to download an archive\n  Caused by: operation timed out", True),
            (checks.BATCH[0], "Failed to download\nHTTP 503 Service Unavailable", True),
            (checks.BATCH[0], "Failed to fetch\nHTTP 403 Forbidden\nconnection reset", False),
            (checks.BATCH[0], "Failed to download\nhash mismatch\nconnection reset", False),
            (checks.BATCH[0], "test timed out", False),
            (checks.BATCH[2], "Failed to download\nconnection reset", False),
            (["npm", "test"], "npm error code ETIMEDOUT", False),
        ):
            log.write_text(line, encoding="utf8")
            with self.subTest(cmd=cmd, line=line):
                self.assertEqual(checks.transient_install(cmd, log), transient)

    def _verifier(self):
        io = vf.FakeVerifyIO(self.work)
        helper = vf.NativeVerifyTests()
        ticket = "500.n5.verify." + vf.VER_ID
        claim, meta = helper._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
        meta.update(mtw_native_claim=json.dumps(dict(claim, run_id="current", state="assigned")),
                    mtw_native_preflight=json.dumps(dict(ticket=ticket, agent=vf.VER_ID, status="ready")))
        meta.pop("mtw_tested")
        io.runs[vf.ISSUE_ID].append(dict(id="current", status="running", agent_id=vf.VER_ID))
        verifier = helper._make_verifier(io)
        verifier.runtime_home = self.home
        verifier.repo = "raptoravis/dokiworlds"
        return io, meta, verifier

    def test_verify_requeues_only_transient_installer_without_a_false_pass_or_secondary_failures(self):
        for mode in ("network", "mixed", "permissions", "changed", "stale", "timeout", "manual"):
            with self.subTest(mode=mode):
                io, meta, verifier = self._verifier()
                calls = []

                def run(cwd, cmd, log, **kwargs):
                    calls.append(cmd)
                    if cmd == checks.NPM_CI:
                        if mode == "stale":
                            io.issues[vf.ISSUE_ID]["assignee_id"] = "replacement"
                        if mode == "changed":
                            io.git_state["tree"] = "f" * 40
                        if mode == "timeout":
                            raise subprocess.TimeoutExpired(cmd, 3600)
                        code = "EACCES" if mode == "permissions" else "ETIMEDOUT"
                        Path(log).write_text(f"npm error code {code}\n", encoding="utf8")
                        return 1, 1, "failure"
                    Path(log).write_text("ok", encoding="utf8")
                    return int(mode == "mixed" and cmd == checks.BATCH[2]), 1, "checked"

                io.run_cmd = run
                result = verifier.run_checks(checks_file=self.spec, evidence_dir=self.root / mode,
                                             auto_report=mode != "manual")
                self.assertFalse(result["ok"])
                self.assertFalse(result["all_passed"])
                self.assertFalse(nv.Receipt(verifier, verifier._load_context()).read())
                if mode in ("network", "mixed", "manual", "stale", "changed"):
                    self.assertIn(checks.BATCH[2], calls)
                    self.assertNotIn(checks.BATCH[3], calls)
                    self.assertNotIn(checks.BATCH[4], calls)
                    self.assertNotIn(self.commands[-1], calls)
                if mode == "network":
                    self.assertTrue(result["reported"])
                    self.assertEqual(meta["mtw_result"], meta["mtw_ticket"] + ":retry")
                else:
                    self.assertFalse(result.get("reported"))
                    self.assertNotIn("mtw_result", meta)
                if mode in ("permissions", "mixed", "changed", "timeout"):
                    self.assertNotIn("outcome", result)

    def test_dev_indicates_retry_only_when_all_failures_are_downloads(self):
        for failure in ("network", "mixed", "workspace_changed"):
            def run(cwd, cmd, log):
                if cmd == checks.NPM_CI:
                    log.write_text("npm error code ECONNRESET\n", encoding="utf8")
                    return 1
                return int(failure == "mixed" and cmd == checks.BATCH[2])

            selected = dev.plan(dict(executor="host", commands=self.commands), "raptoravis/dokiworlds",
                                ["a.py"], ordinary=False)
            summary = dev.execute(selected, {}, self.root / failure, lambda: failure != "workspace_changed", run=run)
            self.assertFalse(summary["ok"])
            self.assertEqual(summary.get("outcome") == "retry", failure == "network")

    def test_unrelated_repository_preserves_its_serial_order(self):
        selected = dev.plan(dict(executor="host", commands=self.commands), "other/example", ["a.py"], ordinary=False)
        order = []
        summary = dev.execute(selected, {}, self.root / "logs", lambda: True,
                              run=lambda cwd, cmd, log: order.append(cmd) or 0)
        self.assertTrue(summary["ok"])
        self.assertFalse(summary["parallel"])
        self.assertEqual(order, [dev.DIFF, *self.commands])

    def test_stage_one_rerun_does_not_hash_the_receipt_it_discards(self):
        _, _, verifier = self._verifier()
        with patch.object(nv.Receipt, "read", side_effect=AssertionError("Stale proof")), \
                patch.object(checks, "_file_hash", wraps=checks._file_hash) as cache_hash:
            result = verifier.run_checks(checks_file=self.spec, evidence_dir=self.root / "ev")
        self.assertTrue(result["ok"])
        self.assertFalse(any(c.args[0].suffix == ".log" for c in cache_hash.call_args_list))

    def test_cache_miss_never_walks_dependencies_and_merged_reuse_requires_integrity(self):
        def cache(ticket, mode="stage1"):
            return checks.CheckCache(self.home, self.work, ["s", "i", "r", "head"], checks.BATCH,
                                     ticket, "first", mode=mode)
        with patch.object(checks, "_dependencies", side_effect=AssertionError("unexpected scan")):
            self.assertIsNone(cache("second").restore())
        for folder in ("frontend/node_modules", "backend/.venv"):
            (self.work / folder).mkdir(parents=True)
            (self.work / folder / "dep").write_text("present")
        first = cache("first", "stage2_merged")
        first.remember_npm()
        rows = []
        for i, cmd in enumerate(checks.BATCH):
            path = self.root / f"{i}.log"
            path.write_text("success")
            rows.append(dict(log_file=str(path), command=cmd, exit_code=0, passed=True))
        first.record(rows)
        self.assertIsNotNone(cache("second", "stage2_merged").restore())
        (self.work / "backend/.venv/dep").write_text("changed dependency")
        self.assertIsNone(cache("second", "stage2_merged").restore())
        with patch.object(checks, "_dependencies", side_effect=AssertionError("wrong ticket scan")):
            self.assertIsNone(cache("first", "stage2_merged").restore())

    def test_changed_log_after_cache_validation_cannot_become_a_receipt(self):
        _, _, verifier = self._verifier()
        receipt = nv.Receipt(verifier, verifier._load_context())
        path = self.root / "check.log"
        path.write_text("ok")
        logs = [[str(path), checks._file_hash(path)]]
        path.write_text("changed")
        with self.assertRaisesRegex(ValueError, "logs changed"):
            receipt.record(self.spec, checks._file_hash(self.spec), [], dict(head="a", tree="b"),
                           [dict(passed=True, exit_code=0, command=["test"], log_file=str(path))],
                           expected_logs=logs)
        self.assertFalse(receipt.read())

    def test_bounded_tail_omits_clipped_credentials_and_returns_last_error(self):
        path = self.root / "big.log"
        path.write_text("token=" + "private" * 100000 + "\nfailed\n", encoding="utf-8")
        self.assertEqual(checks.log_tail(path), "failed")
        path.write_text("X" * 100000)
        self.assertFalse(checks.log_tail(path))

    def test_streamed_inventory_matches_sorted_legacy_format_across_chunk_boundary(self):
        folder = self.work / "node_modules"
        rows = []
        for i in range(525):
            name = ["lib", "lib-foo", "lib#", "lib/i", "lib/a", "lib.a", "中文"][i % 7] + f"/{i}.txt"
            path = folder / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.touch()
            st = path.stat()
            rows.append((name, st.st_size, st.st_mode, st.st_mtime_ns, st.st_ctime_ns, None))
        self.assertEqual(checks._dependencies(folder), checks.digest(sorted(rows)))
