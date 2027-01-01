import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import qa_samples
import test_qa_paths as f
import native_dispatch as nd
import qa_paths
import isolated_qa as runner
from qa_setup_fixture import write_setup


class Sandbox(unittest.TestCase):
    def test_version_drift_keeps_failed_test_diagnostics_without_passing_the_run(self):
        sha='a'*40
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            diag=dict(exit_code=1,collected=4,failed_cases=[{'name':runner.CAPACITY_CASES[0],'kind':'failure'}])
            with (patch.object(runner,'extract'),patch.object(runner,'prepare_matrix_python',return_value=Path(sys.executable)),
                  patch.object(runner,'run_backend',side_effect=runner.BackendCheckError(diag)),
                  patch.object(runner,'versions',return_value=dict(deployed_sha='b'*40))):
                with self.assertRaisesRegex(ValueError,'version changed during'):
                    runner._execute(root,[runner.CAPACITY_MIGRATION],expected_sha=sha,before=dict(mode='local',deployed_sha=sha))
            records=list((root/'.yunxing/validation/evaluate-scenario').glob('*/failure.json'))
            self.assertEqual(len(records),1)
            result=json.loads(records[0].read_text(encoding='utf8'))
            self.assertFalse(result['passed'])
            self.assertFalse(result['eligible_for_acceptance'])
            self.assertFalse(list(root.rglob('result.json')))
            self.assertEqual(result['version']['deployed_sha'],sha)
            self.assertEqual(result['cases'][runner.CAPACITY_MIGRATION]['backend_diagnostics'],diag)
            self.assertEqual(result['verification_failure'],'ValueError')

    def test_backend_matrices_never_wait_for_managed_frontend(self):
        sha='a'*40
        with (patch.object(runner,'versions',return_value=dict(mode='local',deployed_sha=sha,catalog_sha=sha)),
              patch.object(runner,'test_dependencies') as dependencies,
              patch.object(runner,'_execute',return_value={'passed':True}) as execute):
            for case in runner.BACKEND_ONLY_MATRICES:
                self.assertTrue(runner.execute(Path('.'),[case],expected_sha=sha)['passed'])
            dependencies.assert_not_called()
            self.assertEqual(execute.call_count, len(runner.BACKEND_ONLY_MATRICES))

    def test_private_matrix_installer_is_frozen_bounded_and_does_not_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);backend=root/'src/backend';backend.mkdir(parents=True)
            write_setup(backend.parent, **{"isolated-backend": [
                {"argv": ["uv", "sync", "--frozen", "--python", "3.12", "--link-mode=copy"], "timeout": 240}
            ]})
            lock=backend/'uv.lock';lock.write_bytes(b'locked')
            python=root/'matrix-venv'/('Scripts/python.exe' if os.name=='nt' else 'bin/python')
            def install(args,cwd,env,timeout):
                self.assertEqual(cwd,backend);self.assertEqual(timeout,240)
                self.assertEqual(args[1:],['sync','--frozen','--python','3.12','--link-mode=copy'])
                self.assertEqual(env['UV_PROJECT_ENVIRONMENT'],str(root/'matrix-venv'))
                python.parent.mkdir(parents=True);python.touch()
                return type('Result',(),dict(returncode=0))()
            with patch.object(runner.shutil,'which',return_value='uv'),patch.object(runner,'run',side_effect=install):
                self.assertEqual(runner.prepare_matrix_python(backend,root,{}),python)
            with patch.object(runner.shutil,'which',return_value='uv'),patch.object(runner,'run') as run:
                run.return_value.returncode=1
                with self.assertRaisesRegex(ValueError,'interpreter preparation failed'):
                    runner.prepare_matrix_python(backend,root,{})
                self.assertEqual(run.call_count,1)

    def test_backend_diagnostics_preserve_only_known_names_and_error_categories(self):
        from subprocess import CompletedProcess
        from xml.etree.ElementTree import fromstring
        known = runner.CAPACITY_CASES[0]
        rows = [fromstring('<testcase name="'+known+'"><failure message="private-value"/></testcase>'),
                fromstring('<testcase name="private-value"><error message="private-value"/></testcase>')]
        result = CompletedProcess([], 1, b'PermissionError: isolated QA file access outside sandbox guard_source=system_timezone private-value')
        report = runner.backend_diagnostics(runner.CAPACITY_MIGRATION,result,rows)
        self.assertNotIn('private-value', json.dumps(report))
        self.assertEqual(report['failed_cases'][0]['name'],known)
        self.assertEqual(report['failed_cases'][1]['name'],'unlisted-test')
        self.assertEqual(report['error_types'],['PermissionError'])
        self.assertEqual(report['guard_denials'],['file access outside sandbox'])
        self.assertEqual(report['guard_sources'],['system_timezone'])

    def test_local_dependencies_use_the_sha_server_and_release_on_failure(self):
        import doki_local_server as server
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python = root / 'python'
            python.touch()
            package = root / 'snapshot/frontend/package.json'
            package.parent.mkdir(parents=True)
            package.touch()
            live = dict(sha='a'*40, backend_python=str(python), frontend_package=str(package), lease_id='lease')
            with patch.object(server, 'ensure', return_value=live) as ensure, patch.object(server, 'release') as release:
                with self.assertRaisesRegex(RuntimeError, 'test failure'):
                    with runner.test_dependencies(root, dict(mode='local', deployed_sha='a'*40)) as found:
                        self.assertEqual(found, (python, package.parent/'node_modules'))
                        raise RuntimeError('test failure')
                ensure.assert_called_once_with(root, 'a'*40)
                release.assert_called_once_with('lease')
            with patch.object(server, 'ensure', return_value={**live, 'sha':'b'*40}), patch.object(server,'release') as release:
                with self.assertRaisesRegex(ValueError, 'SHA mismatch'):
                    with runner.test_dependencies(root, dict(mode='local', deployed_sha='a'*40)):
                        self.fail('wrong SHA accepted')
                release.assert_called_once_with('lease')

    def test_publish_diagnostics_requires_pinned_version_and_complete_unskipped_matrix(self):
        sha = "a"*40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.object(runner, "versions", return_value=dict(deployed_sha=sha)):
                for selected, expected in ((["publish-diagnostics"], None),
                                           (["publish-diagnostics", "billing"], sha)):
                    with self.assertRaises(ValueError):
                        runner.execute(root, selected, expected_sha=expected)
            names = ["test_publish_endpoint_localizes_gate_rejections_in_all_locales["+lang+"-"+scenario+"-"+code+"]"
                     for lang in ("en", "zh-CN", "zh-TW") for scenario,code in (
                         ("legacy_rules", "creator_runtime_incompatible"),
                         ("placeholder_art", "creator_missing_media_fallback"),
                         ("playability_failed", "creator_draft_validation_required"),
                         ("guest_ineligible", "creator_runtime_incompatible"))]
            names += ["test_publish_endpoint_rejects_unmaterialized_oss_content_with_coded_409_in_all_locales["+lang+"]"
                      for lang in ("en", "zh-CN", "zh-TW")]
            backend = root/"src/backend"
            backend.mkdir(parents=True)
            report = backend.parent/"publish-diagnostics.xml"
            proof = backend.parent/"publish-proof.ndjson"
            proof.write_text("\n".join(json.dumps(dict(status=409,draft_unchanged=True)) for _ in names),encoding="utf8")
            def execute(rows):
                report.write_text("<testsuite>"+"".join('<testcase name="'+n+'"/>' for n in rows)+"</testsuite>",encoding="utf8")
                with patch.object(runner,"run") as run:
                    run.return_value.returncode=0
                    value=runner.run_backend("publish-diagnostics",backend,"python",{})
                    self.assertIn("-I",run.call_args.args[0])
                    self.assertIn("isolated_publish",run.call_args.args[0])
                    return value
            self.assertEqual(execute(names)["pytest"],15)
            for incomplete in (names[:-1],names[1:]+names[1:2]):
                with self.assertRaises(ValueError):execute(incomplete)
            proof.write_text("",encoding="utf8")
            with self.assertRaises(ValueError):execute(names)

    @qa_samples.with_samples
    def test_encounter_supplement_is_version_bound_and_uses_only_the_preview_shell(self):
        sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(runner, "versions", return_value=dict(deployed_sha=sha)):
                for cases, expected in ((["encounter"], None), (["encounter"], "b"*40),
                                        (["encounter", "billing"], sha)):
                    with self.assertRaises(ValueError):
                        runner.execute(root, cases, expected_sha=expected)
            preview = root / "src/app/v3-orthogonal-preview/Preview.tsx"
            preview.parent.mkdir(parents=True)
            preview.write_text("function PreviewBody() { const switchTab = null; "
                               "return <GameShell controller={controller} /> }", encoding="utf8")
            web = runner.isolated_web
            tests = root / "tests/e2e"
            tests.mkdir(parents=True)
            (tests / web.HOME).write_text("function mockAccount() {}\ntest('journey follows", encoding="utf8")
            web.prepare_encounter(root)
            self.assertIn("StoryHookContext.Provider", preview.read_text(encoding="utf8"))
            spec = (tests / ("mtw-" + web.ENCOUNTER)).read_text(encoding="utf8")
            self.assertIn("const touch = false", spec)
            mobile = (tests / ("mtw-" + web.TOUCH)).read_text(encoding="utf8")
            self.assertIn("const touch = true", mobile)
            self.assertIn("target.tap()", mobile)
            self.assertIn("npc-drawer-detail", spec)
            self.assertEqual(set(web.CASES["encounter"]), {web.ENCOUNTER, web.TOUCH})
            self.assertIn("test_tool_director_http.py", runner.PYTEST["encounter"][0])
            preview.write_text("renamed component", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "preview structure"):
                web.prepare_encounter(root)

    def test_missing_local_dev_object_uses_pinned_fetch_and_requires_stable_tip(self):
        sha = "a" * 40
        version = dict(catalog_sha=sha, deployed_sha=sha, mode="local")
        with (patch.object(runner, "repository_id", return_value=runner.DOKI),
              patch.object(runner, "git", side_effect=[RuntimeError("missing"), "", sha]) as git,
              patch.object(runner, "qa_versions", return_value=version)):
            self.assertEqual(runner.versions(Path(".")), version)
            self.assertEqual(git.call_args_list[1].args[1:], (
                "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin", "refs/heads/dev"))
        with (patch.object(runner, "repository_id", return_value=runner.DOKI),
              patch.object(runner, "git", side_effect=[RuntimeError("missing"), ""]),
              patch.object(runner, "qa_versions", side_effect=[version, dict(version, deployed_sha="b"*40)])):
            with self.assertRaisesRegex(ValueError, "dev changed"):
                runner.versions(Path("."))

    def test_retry_only_a_failed_remote_version_read(self):
        sha = "a" * 40
        version = dict(catalog_sha=sha, deployed_sha=sha)
        with (patch.object(runner, "repository_id", return_value=runner.DOKI),
              patch.object(runner, "git", return_value=sha), patch.object(runner.time, "sleep"),
              patch.object(runner, "qa_versions", side_effect=[RuntimeError(), version, ValueError("drift")]) as get):
            self.assertEqual(runner.versions(Path(".")), version)
            with self.assertRaisesRegex(ValueError, "drift"):
                runner.versions(Path("."))
            self.assertEqual(get.call_count, 3)

    def test_failed_encounter_keeps_local_diagnostic_but_cannot_pass(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(runner, "run") as run:
            root = Path(tmp).resolve()
            output = root / "encounter-out" / "failed"
            output.mkdir(parents=True)
            (output / "final.png").write_bytes(b"failed preview")
            run.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, "browser run failed"):
                runner.run_browser("encounter", root / "frontend", {}, "http://127.0.0.1:1234", root)
            self.assertEqual((root / "encounter-0-diagnostic.png").read_bytes(), b"failed preview")

    def test_time_binding_supplement_requires_matching_live_sha_and_all_cases(self):
        sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(runner, "versions", return_value=dict(deployed_sha=sha)):
                for selected, expected in ((["time-binding"], None), (["time-binding"], "b"*40),
                                           (["time-binding", "billing"], sha)):
                    with self.assertRaises(ValueError):
                        runner.execute(root, selected, expected_sha=expected)
            report = root / "time-binding.xml"
            nodes = ['<testcase name="' + name + '"/>' for name in runner.TIME_CASES]
            def evaluate(rows):
                report.write_text("<testsuite>" + "".join(rows) + "</testsuite>", encoding="utf8")
                with patch.object(runner, "run") as run:
                    run.return_value.returncode = 0
                    result = runner.run_backend("time-binding", root / "backend", "python", {})
                    self.assertIn("tests/creator/test_auto_publish_playability_gate.py::TestTimeVerbOperationBindings",
                                  run.call_args.args[0])
                    return result
            success = evaluate(nodes)
            self.assertEqual(success["pytest"], 5)
            self.assertEqual(success["evidence"], "isolated_executor_only")
            for invalid in (nodes[:-1], nodes[1:] + nodes[1:2], nodes + nodes[:1],
                            nodes[:-1] + [nodes[-1].replace('/>', '><skipped/></testcase>')]):
                with self.assertRaises(ValueError):
                    evaluate(invalid)

    def test_legacy_issues_are_bound_to_isolated_claims(self):
        for case, (fid, pid) in runner.SCOPE.items():
            with self.subTest(case=case):
                io = f.catalog([f.path(pid)] if pid else None)
                f.dispatch(io)
                item, = f.sessions(io)
                for field in ("title", "description"):
                    item[field] = item[field].replace("gameplay-dialogue", fid)
                if case == "sessions":
                    item["description"] = item["description"].replace('"requires":[]',
                        '"requires":["advanced_mode","remote_read_cache"]')
                if case == "interaction-consent":
                    item["description"] = item["description"].replace('"requires":[]', '"requires":["story_zh"]')
                    io.agents[0]["instructions"] += "\n" + qa_paths.CONSENT_MARKER
                item.update(status="todo", assignee_id=None)
                meta = item["metadata"]
                ticket = meta["mtw_ticket"]
                meta["mtw_consumed"] = ticket
                io.runs[item["id"]][0]["status"] = "completed"
                io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER
                io.agents[0]["instructions"] += "\n" + qa_paths.FIXED_MARKER
                io.issues["ctrl-1"]["metadata"][nd.WORK_WINDOW_KEY] = nd.encode_work_window(
                    dict(mode="drain", state="armed", timezone="UTC", issue_ids=[item["id"]]))
                result = f.dispatch(io)
                self.assertEqual(result["dispatched"], 1, result)
                claim = json.loads(meta["mtw_native_claim"])
                self.assertEqual(claim["isolated_case"], case)
                self.assertNotEqual(claim["ticket"], ticket)
                self.assertTrue(claim["drain"])
                self.assertEqual(len(f.sessions(io)), 1)

    def test_new_marker_is_not_a_general_permission(self):
        for extra in ("ops_write", "admin", "fresh_account", "free_story"):
            self.assertIsNone(qa_paths.isolated_case("billing-membership-checkout-ledger", None, ["paid", extra]))
        self.assertIsNone(qa_paths.isolated_case("dsh-advanced-mode-authoring", {"id":"disabled-creator"}, []))
        self.assertIsNone(qa_paths.isolated_case("unknown", None, ["paid"]))
        self.assertFalse(qa_paths.supports(dict(qa_paths=True, isolated_qa=True, qa_capabilities=set()),
                                           {"requires": ["paid"]}))

    def test_only_legacy_guard_wait_can_use_new_capability_early(self):
        for reason, prior, expected in (("wait_guard", None, 1), ("wait_guard", "billing", 0),
                                         ("wait_benefit", None, 0), ("wait_account", None, 0)):
            io = f.catalog(None)
            f.dispatch(io)
            item, = f.sessions(io)
            item.update(status="todo", assignee_id=None)
            item["description"] = item["description"].replace("gameplay-dialogue", runner.SCOPE["billing"][0])
            meta = item["metadata"]
            ticket = meta["mtw_ticket"]
            meta.update(mtw_consumed=ticket, mtw_qa_retry=json.dumps(dict(
                ticket=ticket, reason=reason, count=2, retry_at=int(io.now().timestamp())+500)))
            if prior:
                meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), isolated_case=prior))
            io.runs[item["id"]][0]["status"] = "completed"
            io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER
            io.issues["ctrl-1"]["metadata"][nd.WORK_WINDOW_KEY] = nd.encode_work_window(
                dict(mode="drain", state="armed", timezone="UTC", issue_ids=[item["id"]]))
            self.assertEqual(f.dispatch(io)["dispatched"], expected)
            self.assertEqual(meta["mtw_consumed"], ticket)

    def test_new_sessions_select_only_capable_nodes(self):
        for capability in (False, True):
            io = f.catalog([f.path("session-read-coalescing", ["advanced_mode", "remote_read_cache"])],
                           fid="dsh-advanced-mode-authoring")
            if capability:
                io.agents[0]["instructions"] += "\n" + qa_paths.ISOLATED_MARKER
            report = f.dispatch(io)
            self.assertEqual(report["dispatched"], int(capability))
            if capability:
                i, = f.sessions(io)
                self.assertEqual(json.loads(i["metadata"]["mtw_native_claim"])["isolated_case"], "sessions")

    def test_private_runtime_settings_do_not_enter_children(self):
        with patch.dict(os.environ, DATABASE_URL="live", PAYMENT_PROVIDER="live", OPENAI_API_KEY="secret",
                        MULTICA_TASK_ENV_FILE="not-for-subprocess", E2E_BASE_URL="https://real"):
            settings = runner.clean_env(Path("tmp"))
            self.assertFalse({"DATABASE_URL", "PAYMENT_PROVIDER", "OPENAI_API_KEY", "MULTICA_TASK_ENV_FILE",
                              "E2E_BASE_URL"} & settings.keys())
            self.assertEqual(settings["BACKEND_URL"], "http://127.0.0.1:1")

    def test_browser_accepts_only_named_first_attempts_with_telemetry(self):
        row = dict(status="passed", retry=0, duration=17, stdout=[{"text": "MTW_EVENTS []"}])
        spec = dict(file="mtw-example.ts", title="expected", ok=True,
                    tests=[dict(projectName="desktop", expectedStatus="passed", results=[row])])
        data = dict(stats=dict(expected=1, unexpected=0, flaky=0, skipped=0), errors=[], suites=[dict(specs=[spec])])
        cases = {"example.ts":["expected"]}
        self.assertEqual(runner.check_browser(data, cases)[0]["ms"], 17)
        for key, value in (("retry", 1), ("status", "failed"), ("stdout", []),
                           ("stdout", [{"text": 'MTW_EVENTS ["pageerror"]'}]),
                           ("stdout", [{"text": 'MTW_EVENTS ["http-500"]'}])):
            with patch.dict(row, {key:value}), self.assertRaises(ValueError):
                runner.check_browser(data, cases)
        with self.assertRaises(ValueError):
            runner.check_browser(data, {"other.ts": ["expected"]})
        for flag in ("unexpected", "skipped", "flaky"):
            with patch.dict(data["stats"], {flag:1}), self.assertRaises(ValueError):
                runner.check_browser(data, cases)

    def test_no_receipt_on_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            interp = root / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            interp.parent.mkdir(parents=True)
            interp.touch()
            with (patch.object(runner, "versions", side_effect=[dict(deployed_sha="a"*40), dict(deployed_sha="b"*40)]),
                  patch.object(runner, "extraction_layout", return_value=(runner.qa_project.LEGACY, [])),
                  patch.object(runner, "extract"), patch.object(runner, "run_backend", return_value={}),
                  self.assertRaisesRegex(ValueError, "changed")):
                runner.execute(root, ["sessions"])
            self.assertFalse(list(root.rglob("result.json")))

    def test_stop_process_tree_handles_missing_psutil_and_exited_pid(self):
        import sys
        from unittest.mock import MagicMock

        proc = MagicMock()
        proc.pid = 424242
        proc.poll.return_value = None

        fake_psutil = MagicMock()
        fake_psutil.NoSuchProcess = LookupError
        fake_psutil.Process.side_effect = LookupError("already exited")
        with patch.dict(sys.modules, {"psutil": fake_psutil}):
            runner._stop_process_tree(proc)
        proc.wait.assert_called()

        proc.reset_mock()
        proc.poll.return_value = None
        with patch.dict(sys.modules, {"psutil": None}), patch.object(runner.subprocess, "run") as run_mock, \
                patch.object(runner, "os") as os_mock:
            os_mock.name = "nt"
            runner._stop_process_tree(proc)
            run_mock.assert_called_once()
