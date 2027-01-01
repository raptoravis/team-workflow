"""Host checks never turn setup interruptions or stale logs into acceptance."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import check_runtime as checks
import checks as spec_io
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

    def test_merged_reuse_checks_both_dependencies_in_parallel_without_extending_ttl(self):
        def cache(ticket):
            return checks.CheckCache(self.home, self.work, ["s", "i", "r", "head"], checks.BATCH,
                                     ticket, None, mode="stage2_merged")
        for folder in ("frontend/node_modules", "backend/.venv"):
            path = self.work / folder
            path.mkdir(parents=True)
            (path / "dep").write_bytes(b"ok")
        rows = []
        for i, cmd in enumerate(checks.BATCH):
            log = self.root / str(i)
            log.write_bytes(b"verified")
            rows.append(dict(index=i+1, command=cmd, passed=True, exit_code=0, log_file=str(log)))
        with patch.object(checks.time, "time", return_value=100):
            original = cache("first")
            original.remember_npm()
            original.record(rows)
        barrier = threading.Barrier(2, timeout=5)
        digest = checks._dependencies

        def simultaneous(path, links=None):
            barrier.wait()
            return digest(path, links)

        with patch.object(checks.time, "time", return_value=100+checks.TTL-1):
            second = cache("second")
            with patch.object(checks, "_dependencies", side_effect=simultaneous) as dependencies:
                restored = second.restore()
                self.assertIsNotNone(restored)
                second.record(restored, receipt_logs=second.restored_logs)
                self.assertEqual(dependencies.call_count, 2)
            self.assertIsNone(cache("second").restore())
        with patch.object(checks.time, "time", return_value=100+checks.TTL):
            self.assertIsNone(cache("third").restore())

    def test_scoped_changes_preserve_dot_directories_and_reject_uncertain_paths(self):
        common, dot, plain = ["lint"], ["dot"], ["plain"]
        self.spec.write_text(json.dumps(dict(executor="host", commands=[common], scoped_commands=[
            dict(paths=["./.yunxing/"], commands=[dot]), dict(paths=["yunxing/"], commands=[plain]),
        ])), encoding="utf8")
        spec = spec_io.load_checks_spec(self.spec)
        self.assertEqual(spec_io.select_commands_for_paths(spec, [".yunxing/a"]), [common, dot])
        self.assertEqual(spec_io.select_commands_for_paths(spec, ["./yunxing/a"]), [common, plain])
        for path in ("../other", "x/../.yunxing/a", "C:/dir/a", "/outside", "x\ny", None, ""):
            self.assertEqual(spec_io.select_commands_for_paths(spec, [path]), [common, dot, plain])
        for path in ("../other", "/outside", "C:\\project"):
            with self.assertRaises(ValueError):
                spec_io._validate_scoped_commands([dict(paths=[path], commands=[dot])], "spec")

    def test_unknown_preparation_step_remains_in_order(self):
        for index in (0, 2, 4):
            commands = list(checks.BATCH)
            commands.insert(index, ["python", "prepare.py"])
            self.assertIsNone(checks.parallel_plan("raptoravis/dokiworlds", commands))

    def test_real_git_rename_keeps_both_required_scopes_and_unquoted_paths(self):
        io, _, verifier = self._verifier()
        commands = [["common"], ["origin"], ["destination"]]
        self.spec.write_text(json.dumps(dict(executor="host", commands=commands[:1], scoped_commands=[
            dict(paths=[".yunxing/"], commands=commands[1:2]), dict(paths=["backend/"], commands=commands[2:]),
        ])), encoding="utf8")

        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.work), *args], stderr=subprocess.PIPE)

        git("init", "--template=", "-b", "work")
        (self.work/".yunxing").mkdir()
        (self.work/"backend").mkdir()
        (self.work/".yunxing"/"测试 file.py").write_bytes(b"same contents\n")
        git("add", ".yunxing")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "-c", "commit.gpgsign=false",
            "commit", "-m", "base")
        git("mv", ".yunxing/测试 file.py", "backend/new.py")
        mock = io.git
        calls = []
        def intercept(cwd, *args, **kwargs):
            if args[:3] == ("diff", "--cached", "--name-only"):
                self.assertIn("--no-renames", args)
                self.assertIn("-z", args)
                return 0, git(*args[:-2], "HEAD", "--").decode("utf8"), ""
            return mock(cwd, *args, **kwargs)

        def run(cwd, command, log, **kwargs):
            calls.append(command)
            Path(log).write_bytes(b"ok")
            return 0, 1, "success"

        io.git, io.run_cmd = intercept, run
        # The ticket uses a synthetic base ID. Resolve it to this real fixture commit
        # for the immutable project policy read, as for the diff above.
        import project_checks
        load = project_checks.at_revision
        with patch.object(project_checks, "at_revision",
                          side_effect=lambda host, root, rev, **kw: load(host, root, git("rev-parse", "HEAD").decode().strip(), **kw)):
            result = verifier.run_checks(checks_file=self.spec, evidence_dir=self.root / "logs", scope_by_diff=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["changed_paths"], [".yunxing/测试 file.py", "backend/new.py"])
        self.assertEqual(calls, commands)

    def test_read_only_worktree_probes_overlap_after_index_is_written(self):
        _, _, verifier = self._verifier()
        barrier = threading.Barrier(5, timeout=5)
        seen = []

        def git(cwd, *args, **kwargs):
            if args == ("rev-parse", "HEAD"):
                seen.append("head")
                return 0, "a"*40, ""
            if args == ("write-tree",):
                self.assertEqual(seen, ["head"])
                seen.append("tree")
                return 0, "b"*40, ""
            self.assertIn("tree", seen)
            seen.append(args[0])
            barrier.wait()
            if args[0] == "diff":
                return 1, "", ""
            return 0, "issue" if args[0] == "branch" else "", ""

        verifier.io = nv.VerifyIO(workspace_id=vf.WS, git_fn=git)
        state, errs = verifier._inspect_worktree(str(self.work), expect_branch="issue")
        self.assertEqual(errs, ["unstaged_changes_present"])
        self.assertEqual(state["tree"], "b"*40)
        self.assertEqual(len(seen), 7)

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
