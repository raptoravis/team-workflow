import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import testbot_gate as gate
import testbot_deploy as deploy


GATES = json.loads((Path(__file__).parent / "fixtures/target/.mtw/tests/gates.json").read_text(encoding="utf8"))
REQUIRED = {(f, t) for f, titles in GATES["online"]["cases"].items() for t in titles}
SUITE_ID = deploy.policy.digest(GATES)


def fixture_revision(repo, sha, path, **kw):
    return GATES if path == deploy.policy.GATES else None


class GateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.enterContext(patch.object(deploy.policy, "revision", side_effect=fixture_revision))
        self.receipt = self.repo / "task.json"
        self.head = "a" * 40
        self.tree = "b" * 40
        self.cmd = [sys.executable, "-c", "pass"]
        self.proof = dict(host=deploy.LOCAL_HOST, base=self.head, version=self.head,
                          suite=SUITE_ID, passed=len(REQUIRED))
        for item in (patch.object(gate, "require_local"), patch.object(gate, "git", return_value=self.head),
                     patch.object(deploy, "online", return_value=self.proof),
                     patch.object(deploy, "require_version", return_value=self.head),
                     patch.object(gate, "repository_id", return_value="github.com/raptoravis/dokiworlds"),
                     patch.object(gate, "checked_tree", side_effect=lambda *a, **kw: self.tree),
                     patch.object(gate, "receipt_path", return_value=self.receipt)):
            item.start()
            self.addCleanup(item.stop)

    def baseline(self):
        with patch.object(gate, "smoke", return_value=24), patch.object(gate, "cli_regression", return_value=64):
            gate.record(self.repo, self.head, "baseline", ".", [])

    def test_cli_tap_is_private_and_requires_all_cases(self):
        root = self.repo / "packages" / "doki-cli" / "tests"
        root.mkdir(parents=True)
        (root / "cli.test.mjs").touch()
        titles = list(GATES["cli"]["required"]) + [str(i) for i in range(60)]
        rows = [f"ok {i} - {name}" for i, name in enumerate(titles, 1)]
        rows += ["# tests 64", "# pass 64", "# fail 0", "# cancelled 0", "# skipped 0", "# todo 0"]
        tap = "\n".join(rows)
        with patch.object(gate.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, tap.encode())
            self.assertEqual(gate.cli_regression(self.repo), 64)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["stdout"], subprocess.PIPE)
            nested = tap.replace(rows[0], "    ok 1 - child\n" + rows[0]).replace("# tests 64", "# tests 65").replace("# pass 64", "# pass 65")
            run.return_value = subprocess.CompletedProcess([], 0, nested.encode())
            self.assertEqual(gate.cli_regression(self.repo), 65)
            for code, text in ((0, nested.replace("    ok 1", "    not ok 1")), (0, nested.replace("# pass 65", "# pass 64")),
                               (1, tap), (0, tap.replace("# skipped 0", "# skipped 1")),
                               (0, tap.replace(titles[0], "private-fixture")), (0, tap.replace(rows[1], ""))):
                run.return_value = subprocess.CompletedProcess([], code, text.encode())
                with self.assertRaises(ValueError) as err:
                    gate.cli_regression(self.repo)
                self.assertNotIn("private-fixture", str(err.exception))

    def test_final_requires_cli_proof(self):
        self.baseline()
        gate.record(self.repo, self.head, "final", ".", self.cmd)
        state = json.loads(self.receipt.read_text())
        for count in (None, True, 63):
            self.receipt.write_text(json.dumps(state | {"cli_tests": count}))
            with self.assertRaisesRegex(ValueError, "CLI"):
                gate.require_green(self.repo, self.head, False)

    def test_missing_and_stale_receipts(self):
        with self.assertRaises(ValueError):
            gate.require_green(self.repo, self.head, False)
        self.baseline()
        with self.assertRaises(ValueError):
            gate.require_green(self.repo, self.head, False)
        gate.record(self.repo, self.head, "final", ".", self.cmd)
        for committed in (False, True):
            self.assertEqual(gate.require_green(self.repo, self.head, committed), 2)
        with self.assertRaises(ValueError):
            gate.require_green(self.repo, "c" * 40, False)
        self.tree = "d" * 40
        with self.assertRaises(ValueError):
            gate.require_green(self.repo, self.head, True)

    def test_windows_pytest_uses_the_selected_directory(self):
        cwd = self.repo / "backend"
        exe = cwd / ".venv" / "Scripts" / "python.exe"
        exe.parent.mkdir(parents=True)
        args = ["-m", "pytest", "tests/test file.py"]
        with self.assertRaisesRegex(ValueError, "interpreter"):
            gate.test_argv([".venv/Scripts/python.exe", *args], cwd=cwd, windows=True)
        exe.touch()
        for path in (".venv/Scripts/python.exe", r".\.venv\Scripts\python.exe", ".venv/Scripts/python"):
            cmd = [path, *args]
            self.assertEqual(gate.test_argv(cmd, cwd=cwd, windows=True), [str(exe), *args])
            self.assertEqual(gate.test_argv(cmd, cwd=cwd, windows=False), cmd)

    def test_windows_npm_is_resolved_before_launch_without_a_shell(self):
        entry = self.repo / "node_modules" / "npm" / "bin" / "npm-cli.js"
        entry.parent.mkdir(parents=True)
        args = ["run", "test", "--", "test file & second"]
        with patch.object(gate.shutil, "which", side_effect=lambda name: str(self.repo / name)):
            with self.assertRaisesRegex(ValueError, "npm CLI unavailable"):
                gate.test_argv(["npm", *args], windows=True)
            entry.touch()
            for name in ("npm", "npm.cmd", "NPM"):
                self.assertEqual(gate.test_argv([name, *args], windows=True),
                                 [str(self.repo / "node.exe"), str(entry), *args])
            self.assertEqual(gate.test_argv(["npm", *args], windows=False), ["npm", *args])
            self.assertEqual(gate.test_argv(["node", *args], windows=True), ["node", *args])

    def test_all_final_commands_must_verify_one_tree(self):
        self.baseline()
        original = self.tree
        gate.record(self.repo, self.head, "final", ".", self.cmd)
        gate.record(self.repo, self.head, "final", ".", self.cmd)
        self.assertEqual(gate.require_green(self.repo, self.head, False), 3)
        self.tree = "c" * 40
        with self.assertRaisesRegex(ValueError, "between final tests"):
            gate.record(self.repo, self.head, "final", ".", self.cmd)
        for self.tree in ("c" * 40, original):
            with self.assertRaises(ValueError):
                gate.require_green(self.repo, self.head, False)

    def test_later_failure_invalidates_earlier_success(self):
        self.baseline()
        gate.record(self.repo, self.head, "final", ".", self.cmd)
        with self.assertRaises(subprocess.CalledProcessError):
            gate.record(self.repo, self.head, "check", ".", [sys.executable, "-c", "raise SystemExit(1)"])
        with self.assertRaises(ValueError):
            gate.record(self.repo, self.head, "final", ".", self.cmd)
        with self.assertRaises(ValueError):
            gate.require_green(self.repo, self.head, True)

    def test_online_failure_stays_red(self):
        deploy.online.side_effect = ValueError("deployment changed")
        with self.assertRaises(ValueError):
            self.baseline()
        self.assertEqual(json.loads(self.receipt.read_text())["status"], "failed")
        with self.assertRaises(ValueError):
            gate.record(self.repo, self.head, "final", ".", self.cmd)

    def test_both_publication_checks_require_matching_live_proof(self):
        self.baseline()
        gate.record(self.repo, self.head, "final", ".", self.cmd)
        state = json.loads(self.receipt.read_text())
        self.assertEqual(state["online_e2e"], self.proof)
        for committed in (False, True):
            for invalid in (None, {}, self.proof | {"passed": 15}, self.proof | {"base": "b"*40},
                            self.proof | {"suite": "old"}, self.proof | {"host": "test.aimeng.ai"}):
                self.receipt.write_text(json.dumps(state | {"online_e2e": invalid}))
                with self.assertRaises(ValueError):
                    gate.require_green(self.repo, self.head, committed)
            self.receipt.write_text(json.dumps(state))
            with patch.object(deploy, "require_version", side_effect=ValueError("stale")), self.assertRaises(ValueError):
                gate.require_green(self.repo, self.head, committed)

    def test_non_dev_installation_never_contacts_dev(self):
        with patch.object(deploy, "is_dev", return_value=False):
            self.baseline()
            gate.record(self.repo, self.head, "final", ".", self.cmd)
            gate.require_green(self.repo, self.head, True)
        deploy.online.assert_not_called()
        deploy.require_version.assert_not_called()

    def test_timeout_and_interruption_block_publication(self):
        with patch.object(gate, "smoke", side_effect=subprocess.TimeoutExpired("test", 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                gate.record(self.repo, self.head, "baseline", ".", [])
        self.assertEqual(json.loads(self.receipt.read_text())["status"], "failed")
        for status in ("running", "failed"):
            self.receipt.write_text(json.dumps(dict(task=self.receipt.stem, base=self.head, status=status)))
            with self.assertRaises(ValueError):
                gate.require_green(self.repo, self.head, False)

    def test_missing_or_incomplete_browser_results(self):
        stats = dict(expected=17, unexpected=0, flaky=0, skipped=0)
        self.assertEqual(gate.check_report(dict(stats=stats, errors=[]), 17), 17)
        for change in (dict(expected=0), dict(expected=16), dict(unexpected=1), dict(flaky=1), dict(skipped=1)):
            with self.assertRaises(ValueError):
                gate.check_report(dict(stats=stats | change, errors=[]), 17)
        with self.assertRaises(ValueError):
            gate.check_report(dict(stats=stats, errors=["setup failed"]), 17)

    def test_busy_fixture_does_not_count_as_a_pass(self):
        with patch.object(gate.socket, "socket") as sock, patch.object(gate.time, "sleep") as sleep:
            connect = sock.return_value.__enter__.return_value.connect_ex
            connect.side_effect = [0, 1]
            gate.wait_for_port(15191)
            sleep.assert_called_once_with(2)
            connect.side_effect = [0]
            with patch.object(gate.time, "monotonic", side_effect=[0, 120]), self.assertRaises(ValueError):
                gate.wait_for_port(15191)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(deploy.policy, "revision", side_effect=fixture_revision))

    def test_github_catalog_proof_includes_both_sides_of_renames_and_requires_complete_history(self):
        live, tip = "a" * 40, "b" * 40
        info = dict(branch="dev", commit=live)
        entry = dict(filename=".mtw/features/index.json", status="modified")
        moved = dict(entry, status="renamed", previous_filename=".mtw/features/old.json")
        good = dict(status="ahead", merge_base_commit={"sha": live}, files=[entry, moved])
        self.assertEqual(deploy.github_version(info, tip, lambda _: good), live)
        for delta in (dict(status="diverged"), dict(merge_base_commit={"sha": tip}),
                      dict(files=[]), dict(files=[entry]*300), dict(files=[entry, None]),
                      dict(files=[dict(moved, previous_filename="frontend/game.ts")]),
                      dict(files=[dict(entry, status="renamed")]),
                      *(dict(files=[entry, dict(entry, filename=p)]) for p in
                        (".mtw/features-old/x", ".mtw/features/../test", ".mtw/tests/manifest.json", "app.py"))):
            with self.subTest(delta=str(delta)[:100]), self.assertRaises(ValueError):
                deploy.github_version(info, tip, lambda _: good | delta)
        for invalid in (dict(branch="test"), dict(available=False), dict(commit="f"*12)):
            with self.assertRaises(ValueError):
                deploy.github_version(info | invalid, tip, lambda _: {"sha": live})

    def test_testbot_keeps_live_version_and_pins_receipt_to_catalog_tip(self):
        live, tip = "a" * 40, "b" * 40
        info = dict(branch="dev", commit=live[:12])
        responses = {"rev-parse": live, "merge-base": live, "ls-remote": tip + "\trefs/heads/dev",
                     "diff": "M\0.mtw/features/index.json\0A\0.mtw/features/gameplay/part-new.json\0"}

        def git(repo, cmd, *args):
            if cmd == "--no-replace-objects":
                cmd = args[0]
                self.assertIn(live, args)
                self.assertIn(tip, args)
                if cmd == "diff":
                    self.assertIn("--no-renames", args)
            return responses[cmd]

        proof = dict(host=deploy.HOST, base=tip, version=live[:12], suite=SUITE_ID, passed=len(REQUIRED))
        with patch.dict(os.environ, {"MTW_DOKI_DEPLOY_TARGET": "remote"}), \
                patch.object(deploy, "deployment", return_value=info):
            deploy.verify_receipt(".", tip, proof, git)
            for key, value in (("diff", responses["diff"] + "M\0src/code.py\0"),
                               ("diff", "M\0.mtw/features/index.json"), ("merge-base", "c"*40),
                               ("ls-remote", live + "\trefs/heads/dev")):
                with patch.dict(responses, {key: value}), self.assertRaises(ValueError):
                    deploy.verify_receipt(".", tip, proof, git)

    def test_readonly_qa_rechecks_remote_and_reports_both_versions(self):
        live, tip = "a"*40, "b"*40
        ref = "\trefs/heads/dev"
        with patch.dict(os.environ, {"MTW_DOKI_DEPLOY_TARGET": "remote"}), \
                patch("setup_workflow.repository_id", return_value=deploy.DOKI), \
                patch("setup_workflow.git", side_effect=[tip+ref, tip+ref, tip+ref, live+ref]), \
                patch.object(deploy, "deployment", return_value=dict(branch="dev", commit=live)), \
                patch("general_delivery.github", return_value=dict(status="ahead", merge_base_commit={"sha": live},
                     files=[dict(status="added", filename=".mtw/features/index.json")])):
            self.assertEqual(deploy.qa_versions("."), dict(catalog_sha=tip, deployed_sha=live))
            with self.assertRaisesRegex(ValueError, "changed"):
                deploy.qa_versions(".")

    def test_local_mode_skips_remote_deployment_and_uses_sha_shared_server(self):
        tip = "a" * 40
        ref = "\trefs/heads/dev"
        with patch("setup_workflow.repository_id", return_value=deploy.DOKI), \
                patch("setup_workflow.git", side_effect=[tip + ref, tip + ref]), \
                patch.object(deploy, "deployment", side_effect=AssertionError("must not probe remote")):
            self.assertEqual(deploy.qa_versions("."), dict(catalog_sha=tip, deployed_sha=tip, mode="local"))

        def git(_repo, cmd, *_args):
            self.assertEqual(cmd, "ls-remote")
            return tip + ref

        with patch.object(deploy, "deployment", side_effect=AssertionError("must not probe remote")):
            self.assertEqual(deploy.require_version(".", tip, git), tip)
            proof = dict(host=deploy.LOCAL_HOST, base=tip, version=tip, suite=SUITE_ID, passed=len(REQUIRED))
            deploy.verify_receipt(".", tip, proof, git)

        server = dict(
            sha=tip, origin="http://127.0.0.1:35178", host="127.0.0.1",
            frontend_port=35178, backend_port=18875, backend_url="http://127.0.0.1:18875",
            lease_id="lease-1", reused=True,
        )
        released = []

        def run(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["PLAYWRIGHT_BASE_URL"], "http://127.0.0.1:35178")
            self.assertEqual(kwargs["env"]["E2E_BASE_URL"], "http://127.0.0.1:35178")
            self.assertEqual(kwargs["env"]["E2E_EXPECTED_COMMIT"], tip)
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(self.report()))
            return subprocess.CompletedProcess(cmd, 0)

        import doki_local_server
        with patch.object(deploy, "require_version", return_value=tip), \
                patch.object(doki_local_server, "ensure", return_value=server) as ensure_mock, \
                patch.object(doki_local_server, "probe_deploy_info", return_value={"branch": "dev", "commit": tip, "available": True}), \
                patch.object(doki_local_server, "release", side_effect=released.append), \
                patch.object(deploy.subprocess, "run", side_effect=run):
            result = deploy.online(Path("."), tip, git)
        ensure_mock.assert_called_once()
        self.assertEqual(released, ["lease-1"])
        self.assertEqual(result, dict(host=deploy.LOCAL_HOST, base=tip, version=tip, suite=SUITE_ID, passed=len(REQUIRED)))

    def test_requires_unambiguous_version_and_current_branch(self):
        sha = "a" * 40
        for branch, version, matches, remote, valid in (
                ("dev", sha[:12], sha, sha, True), ("dev", sha, sha, sha, True),
                ("test", sha[:12], sha, sha, False), ("dev", "a"*11, sha, sha, False),
                ("dev", "b"*12, sha, sha, False), ("dev", sha[:12], sha+"\n"+sha, sha, False),
                ("dev", sha[:12], sha, "b"*40, False)):
            with patch.dict(os.environ, {"MTW_DOKI_DEPLOY_TARGET": "remote"}), \
                    patch.object(deploy, "deployment", return_value=dict(branch=branch, commit=version)):
                def git(repo, cmd, *args):
                    return matches if cmd == "rev-parse" else remote+"\trefs/heads/dev"
                if valid:
                    self.assertEqual(deploy.require_version(".", sha, git), version)
                else:
                    with self.assertRaises(ValueError):
                        deploy.require_version(".", sha, git)

    def report(self):
        specs = [dict(file=file, title=title, ok=True, tests=[dict(projectName="chromium", status="expected",
                 expectedStatus="passed", results=[dict(status="passed", retry=0)])]) for file, title in REQUIRED]
        return dict(stats=dict(expected=len(specs), unexpected=0, skipped=0, flaky=0), errors=[], suites=[dict(specs=specs)])

    def test_online_report_requires_all_named_cases_exactly_once(self):
        deploy.validate_results(self.report(), REQUIRED, "chromium")
        for change in ("duplicate", "missing", "skipped", "flaky", "unexpected", "retry", "expected_failure", "failed"):
            report = self.report()
            specs = report["suites"][0]["specs"]
            test = specs[0]["tests"][0]
            if change == "duplicate":
                specs[-1] = specs[0]
            elif change == "missing":
                specs.pop()
            elif change == "retry":
                test["results"][0]["retry"] = 1
            elif change == "expected_failure":
                test["expectedStatus"] = "failed"
            elif change == "failed":
                test["results"][0]["status"] = "failed"
            else:
                report["stats"][change] = 1
            with self.subTest(change=change), self.assertRaises(ValueError):
                deploy.validate_results(report, REQUIRED, "chromium")

    def test_change_while_testing_invalidates_pass(self):
        def run(cmd, **kwargs):
            self.assertIn("--retries=0", cmd)
            self.assertEqual(kwargs["env"]["PLAYWRIGHT_BASE_URL"], "https://dev.aimeng.ai")
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(self.report()))
            return subprocess.CompletedProcess(cmd, 0)
        with patch.dict(os.environ, {"MTW_DOKI_DEPLOY_TARGET": "remote"}), \
                patch.object(deploy, "require_version", side_effect=["a"*12, "b"*12]), \
                patch.object(deploy.subprocess, "run", side_effect=run), self.assertRaisesRegex(ValueError, "changed"):
            deploy.online(Path("."), "a"*40, None)

    def test_online_e2e_retries_transient_tls_once_and_emits_sanitized_diagnostics(self):
        fail_report = self.report()
        first_spec = fail_report["suites"][0]["specs"][0]
        first_spec["ok"] = False
        first_spec["tests"][0]["status"] = "unexpected"
        first_spec["tests"][0]["results"][0] = dict(
            status="failed",
            retry=0,
            error=dict(
                message="Error: Client network socket disconnected before secure TLS connection was established secret_token=abc123",
                location=dict(file="frontend/tests/e2e/deploy/helpers.ts", line=42),
            ),
        )
        calls = {"n": 0}
        def run_then_pass(cmd, **kwargs):
            calls["n"] += 1
            data = fail_report if calls["n"] == 1 else self.report()
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(data))
            return subprocess.CompletedProcess(cmd, 1 if calls["n"] == 1 else 0)

        with patch.dict(os.environ, {"MTW_DOKI_DEPLOY_TARGET": "remote"}), \
                patch.object(deploy, "require_version", return_value="a" * 12), \
                patch.object(deploy.subprocess, "run", side_effect=run_then_pass), \
                patch.object(deploy.time, "sleep"):
            proof = deploy.online(Path("."), "a" * 40, None)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(proof["passed"], len(REQUIRED))

        # Persistent failure emits sanitized location + kind without leaking secret tokens
        def run_always_fail(cmd, **kwargs):
            Path(kwargs["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(fail_report))
            return subprocess.CompletedProcess(cmd, 1)

        with patch.dict(os.environ, {"MTW_DOKI_DEPLOY_TARGET": "remote"}), \
                patch.object(deploy, "require_version", return_value="a" * 12), \
                patch.object(deploy.subprocess, "run", side_effect=run_always_fail), \
                patch.object(deploy.time, "sleep"), self.assertRaises(ValueError) as err:
            deploy.online(Path("."), "a" * 40, None)
        msg = str(err.exception)
        self.assertIn("helpers.ts:42", msg)
        self.assertIn("tls_socket_disconnect", msg)
        self.assertNotIn("secret_token", msg)
        self.assertNotIn("abc123", msg)


class RunIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home / "repo"
        self.repo.mkdir()
        self.work = self.home / "task" / "workdir"
        (self.work / ".multica").mkdir(parents=True)
        self.context = self.work / ".multica/daemon_task_context.json"
        self.context.write_text(json.dumps(dict(managed_by="multica-daemon-task", agent_id="test")))
        self.cfg = dict(workspace="ws", project="project", repository="github.com/org/repo", branch="dev",
                        owner="owner", bindings={"mtw:Test": "rt"}, test_autopilot_id="ap",
                        agents=[dict(role="Testbot", agent_id="test", agent_name="mtw:Test",
                                     working_directory=str(self.repo))])
        (self.home/"native.json").write_text(json.dumps(self.cfg))
        from native_autopilots import legacy_test_spec
        self.rule = dict(id="ap", workspace_id="ws", project_id="project", assignee_id="test", status="active",
                         assignee_type="agent", created_by_type="member", created_by_id="owner",
                         execution_mode="run_only", description=legacy_test_spec(self.cfg)["prompt"])
        self.task_id = str(uuid.uuid4())
        self.task = dict(id=self.task_id, status="running", kind="autopilot", workspace_id="ws", runtime_id="rt",
                         agent_id="test", work_dir=str(self.work), autopilot_run_id="run")
        self.run = dict(id="run", status="running", autopilot_id="ap", task_id=self.task_id, source="schedule")
        self.tasks = [self.task]
        self.runs = [self.run]

    def resolve(self):
        def fetch(*args):
            self.assertEqual(gate.multica_api.workspace_id.get(), "ws")
            if args[:3] == ("agent", "tasks", "test"):
                return self.tasks
            if args[:3] == ("autopilot", "runs", "ap"):
                return {"runs": self.runs}
            if args == ("autopilot", "get", "ap"):
                return {"autopilot": self.rule}
            raise AssertionError(args)
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "cwd", return_value=self.work), \
                patch.object(gate, "installed_home", return_value=self.home), \
                patch.object(gate, "repository_id", return_value=self.cfg["repository"]), \
                patch.object(gate.multica_api, "cli", side_effect=fetch), \
                patch.object(gate, "git", return_value=str(self.home)):
            return gate.receipt_path(self.repo)

    def test_missing_environment_resolves_exact_running_task(self):
        self.assertEqual(self.resolve(), self.home / f"mtw-testbot-{self.task_id}.json")
        self.run["source"] = "manual"
        self.assertEqual(self.resolve(), self.home / f"mtw-testbot-{self.task_id}.json")

    def test_wrong_or_stale_context_fails_closed(self):
        for obj, key, value in ((self.rule, "status", "paused"), (self.rule, "project_id", "other"),
                                (self.task, "work_dir", str(self.repo)), (self.task, "agent_id", "other"),
                                (self.task, "runtime_id", "other"), (self.run, "task_id", "other"),
                                (self.run, "status", "completed"), (self.task, "status", "completed"),
                                (self.run, "autopilot_id", "other"), (self.run, "id", "other")):
            with self.subTest(key=key, value=value), patch.dict(obj, {key:value}), self.assertRaises(ValueError):
                self.resolve()
        self.tasks.append(dict(self.task, id="second"))
        with self.assertRaises(ValueError):
            self.resolve()
        self.tasks.pop()
        self.context.write_text('{"managed_by":"other","agent_id":"test"}')
        with self.assertRaises(ValueError):
            self.resolve()

    def test_separate_runs_cannot_share_receipts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ), patch.object(gate, "git", return_value=tmp):
            os.environ["MULTICA_TASK_ID"] = str(uuid.uuid4())
            first = gate.receipt_path(tmp)
            os.environ["MULTICA_TASK_ID"] = str(uuid.uuid4())
            self.assertNotEqual(first, gate.receipt_path(tmp))
            del os.environ["MULTICA_TASK_ID"]
            with self.assertRaises(ValueError):
                gate.receipt_path(tmp)

    def test_baseline_failure_records_and_green_baseline_clears_control_marker(self):
        control_meta = {}
        self.cfg["control_issue"] = "ctrl-1"
        (self.home / "native.json").write_text(json.dumps(self.cfg))
        head = "a" * 40
        receipt_fail = self.home / f"mtw-testbot-{self.task_id}.json"

        def fake_cli(*args):
            if args[:4] == ("issue", "metadata", "set", "ctrl-1"):
                key = args[args.index("--key") + 1]
                val = args[args.index("--value") + 1]
                control_meta[key] = val
                return control_meta
            if args[:3] == ("issue", "get", "ctrl-1"):
                return {"id": "ctrl-1", "metadata": dict(control_meta)}
            if args[:4] == ("issue", "metadata", "delete", "ctrl-1"):
                key = args[args.index("--key") + 1]
                control_meta.pop(key, None)
                return control_meta
            raise AssertionError(args)

        with patch.object(gate, "installed_home", return_value=self.home), \
                patch.object(gate, "require_local"), \
                patch.object(gate, "git", return_value=head), \
                patch.object(gate, "repository_id", return_value=self.cfg["repository"]), \
                patch.object(gate, "receipt_path", return_value=receipt_fail), \
                patch.object(gate.multica_api, "cli", side_effect=fake_cli):
            with self.assertRaises(subprocess.CalledProcessError):
                gate.record(self.repo, head, "baseline", ".", [sys.executable, "-c", "raise SystemExit(1)"])
            self.assertIn(gate.TEST_BASELINE_BLOCKED_KEY, control_meta)
            self.assertNotIn("mtw_native_test_heartbeat", control_meta)
            rec = json.loads(control_meta[gate.TEST_BASELINE_BLOCKED_KEY])
            self.assertEqual((rec["phase"], rec["base"], rec["task_id"]), ("baseline", head, self.task_id))

            # Subsequent green baseline on a new task clears the blocked marker.
            receipt_ok = self.home / f"mtw-testbot-{uuid.uuid4()}.json"
            with patch.object(gate, "receipt_path", return_value=receipt_ok):
                gate.record(self.repo, head, "baseline", ".", [sys.executable, "-c", "pass"])
            self.assertNotIn(gate.TEST_BASELINE_BLOCKED_KEY, control_meta)
