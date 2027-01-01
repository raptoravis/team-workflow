"""Phone lobby receipts preserve safe diagnostics and enforce browser acceptance."""
from contextlib import nullcontext
import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired, run
import tempfile
import shutil
import subprocess
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

import env_isolation  # noqa: F401
import isolated_qa as runner


class PhoneLobbyReceiptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for injected browser JavaScript")
    def test_service_worker_guard_blocks_registration_without_reading_opaque_navigator(self):
        script = r"""
let navigatorReads = 0;
let registrations = 0;
global.self = global;
global.navigator = {};
Object.defineProperty(navigator, 'serviceWorker', { get() {
  navigatorReads++; throw { name: 'SecurityError' };
} });
global.ServiceWorkerContainer = function() {};
ServiceWorkerContainer.prototype.register = async () => { registrations++; return 'registered'; };
console.warn = () => {};
""" + runner.H5_PHONE_SERVICE_WORKER_SCRIPT + r"""
(async () => {
  const registration = await new ServiceWorkerContainer().register('/synthetic-worker.js');
  if (navigatorReads !== 0 || registrations !== 0 || registration !== undefined)
    throw Error('Service worker isolation changed');
})().catch(() => { process.exitCode = 1; });
"""
        result = run(["node", "-e", script], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf8", errors="replace"))

    @unittest.skipUnless(shutil.which("node"), "Node is required for injected browser JavaScript")
    def test_identity_injection_skips_blank_and_opaque_frames_but_surfaces_real_failures(self):
        script = "const init = (" + runner.H5_PHONE_IDENTITY_SCRIPT + ");\n" + r"""
console.debug = () => {};
let reads = 0;
global.window = { location: { protocol: 'about:' }, get localStorage() { reads++; throw Error('invalid read'); } };
window.top = window;
init({});
if (reads !== 0) throw Error('Blank page storage was accessed');

const denied = { name: 'SecurityError' };
global.window = { location: { protocol: 'http:' }, top: {},
  get localStorage() { throw denied; } };
init({});
window.top = window;
let caught;
try { init({}); } catch (error) { caught = error; }
if (caught !== denied) throw Error('Top-level storage failure was hidden');

const broken = new Error('Fixture failure');
global.window = { location: { protocol: 'http:' }, top: {},
  get localStorage() { throw broken; } };
caught = undefined;
try { init({}); } catch (error) { caught = error; }
if (caught !== broken) throw Error('Unexpected fixture failure was hidden');

const stored = new Map();
global.window = { location: { protocol: 'http:' },
  localStorage: { setItem(key, value) { stored.set(key, value); } } };
window.top = window;
const snapshot = { sessionId: 'synthetic-session', user: { id: 'synthetic-user' } };
init(snapshot);
if (stored.size !== 3 || stored.get('dokiworlds:session-id') !== snapshot.sessionId ||
    stored.get('dokiworlds:user') !== JSON.stringify(snapshot.user))
  throw Error('Valid session initialization changed');
"""
        result = run(["node", "-e", script], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf8", errors="replace"))

    def test_component_resolution_failure_is_classified_without_raw_output(self):
        result = CompletedProcess([], 1, b"Failed to load url /private-fixture-value")
        report = dict(testResults=[dict(name="h5-play.test.ts", status="failed",
                                        message="Cannot find module private-fixture-value")])
        receipt = runner.frontend_diagnostics(["h5-play.test.ts"], result, report, reason="vitest_exit_nonzero")
        self.assertEqual(receipt["reasons"], ["module_resolution"])
        self.assertNotIn("private-fixture-value", json.dumps(receipt))


    def test_backend_and_browser_collection_counts_remain_distinct(self):
        row = {}
        with (
            patch.object(runner, 'run_backend', return_value=dict(pytest=47, collected=47)),
            patch.object(runner, 'dependencies', return_value=nullcontext()),
            patch.object(runner, 'run_h5_phone_lobby_frontend', return_value=dict(frontend_vitest=46)),
            patch.object(runner, 'run_h5_phone_lobby_browser', return_value=dict(browser_verified=True, collected=4)),
        ):
            runner.run_h5_phone_lobby_checks(row, None, None, None, None, {}, suite=None)
        self.assertEqual((row['collected'], row['browser_collected']), (47, 4))
        self.assertTrue(row['passed'])

    @unittest.skipUnless(shutil.which('node'), 'Node.js required to exercise browser observer')
    def test_incomplete_error_body_cannot_hang_context_cleanup_or_pass_acceptance(self):
        function = 'async function mtwErrorBody(' + runner.H5_PHONE_BROWSER_OBSERVER.split(
            'async function mtwErrorBody(', 1)[1].split('\nfunction mtwBoundaryDenial', 1)[0]
        code = function + """
const assert = require('node:assert/strict')
const errors = []
function mtwCount(key) { errors.push(key) }
;(async () => {
  assert.deepEqual(await mtwErrorBody({json: async () => ({detail: {code: 'H5_FORBIDDEN'}})}),
                   {detail: {code: 'H5_FORBIDDEN'}})
  assert.deepEqual(errors, [])
  assert.equal(await mtwErrorBody({json: () => new Promise(() => {})}, 1), null)
  assert.deepEqual(errors, ['unexpected_response_timeout'])
})().catch(error => { console.error(error); process.exitCode = 1 })
"""
        subprocess.run(['node', '-e', code], check=True, capture_output=True, timeout=10)
        self.assertFalse(runner.h5_phone_browser_receipt(self.browser_report(
            extra=dict(unexpected_response_timeout=1)), 0)["browser_verified"])

    @unittest.skipUnless(shutil.which('node'), 'Node.js required to exercise browser observer')
    def test_permission_denials_are_bound_to_actor_endpoint_action_status_and_code(self):
        function = 'function mtwBoundaryDenial(' + runner.H5_PHONE_BROWSER_OBSERVER.split(
            'function mtwBoundaryDenial(', 1)[1].split('\nasync function mtwObserve', 1)[0]
        code = function + """
const assert = require('node:assert/strict')
const qa = {kind: 'qa'}, outsider = {kind: 'user', uid: 107}, audience = {kind: 'user', uid: 103}
const manage = '/api/authoring/v1/h5/manage', release = '/api/authoring/v1/h5/release'
assert.equal(mtwBoundaryDenial(qa, manage, 'POST', 'list', 403, 'H5_FORBIDDEN'), 'permission_denied_403')
assert.equal(mtwBoundaryDenial(outsider, manage, 'POST', 'list', 403, 'H5_FORBIDDEN'), 'permission_denied_403')
assert.equal(mtwBoundaryDenial(qa, release, 'POST', 'delegations', 403, 'H5_FORBIDDEN'), 'permission_denied_403')
for (const path of ['/api/home', '/api/creator/packs/generations']) {
  assert.equal(mtwBoundaryDenial(qa, path, 'GET', '', 403, 'auth_origin_forbidden'), 'scoped_session_denied_403')
  assert.equal(mtwBoundaryDenial(audience, path, 'GET', '', 403, 'auth_origin_forbidden'), '')
}
for (const actor of [audience, {kind: 'user', uid: 105}]) {
  assert.equal(mtwBoundaryDenial(actor, manage, 'POST', 'list', 403, 'H5_FORBIDDEN'), '')
}
for (const [path, method, action, status, error] of [
  [manage, 'POST', 'write', 403, 'H5_FORBIDDEN'], [manage, 'GET', 'list', 403, 'H5_FORBIDDEN'],
  [manage, 'POST', 'list', 500, 'H5_FORBIDDEN'], [manage, 'POST', 'list', 403, 'other'],
  [release, 'POST', 'queue', 403, 'H5_FORBIDDEN'], ['/api/other', 'GET', '', 403, 'auth_origin_forbidden'],
]) assert.equal(mtwBoundaryDenial(qa, path, method, action, status, error), '')
"""
        subprocess.run(['node', '-e', code], check=True, capture_output=True)

    def test_whole_file_failure_has_safe_id_and_status_difference(self):
        testcase = ElementTree.Element("testcase", classname="tests.test_h5_release",
                                       name="test_new_case[private-fixture-value]")
        failure = ElementTree.SubElement(testcase, "failure", message="assert 403 == 200")
        failure.text = "assert response.status_code == 200\nE assert 403 == 200\nprivate-fixture-value"
        outside = ElementTree.Element("testcase", classname="tests.another_file", name=testcase.get("name"))
        ElementTree.SubElement(outside, "failure", message="private-fixture-value")
        result = CompletedProcess([], 1, b"", b"")
        receipt = runner.backend_diagnostics(runner.H5_PHONE_LOBBY, result, [testcase, outside],
                                            collected=["tests/test_h5_release.py::" + testcase.get("name")])
        self.assertEqual(receipt["failed_cases"], [
            dict(name="test_new_case", kind="failure", file="test_h5_release.py", collection_index=1,
                 category="http_status", actual=403, expected=200),
            dict(name="unlisted-test", kind="failure"),
        ])
        self.assertNotIn("private-fixture-value", json.dumps(receipt))

    def test_inbox_return_code_and_windows_frame_survive_redaction(self):
        test = ElementTree.Element("testcase", classname="tests.test_h5_release",
                                   name="test_file_inbox_progress_is_chosen_at_review")
        failure = ElementTree.SubElement(test, "failure", message="assert 422 == 200")
        failure.text = ("tests\\test_h5_release.py:719: in test_file_inbox_progress_is_chosen_at_review\n"
                        "    assert rc == 200\nE   assert 422 == 200\nprivate-fixture-value")
        receipt = runner.backend_diagnostics(runner.H5_PHONE_LOBBY, CompletedProcess([], 1, b""), [test],
                    collected=["tests/test_h5_release.py::" + test.get("name")])
        row, = receipt["failed_cases"]
        self.assertEqual((row["category"], row["actual"], row["expected"], row["line"]),
                         ("http_status", 422, 200, 719))
        self.assertNotIn("private-fixture-value", json.dumps(receipt))

    def test_backend_failure_still_runs_both_frontend_phases(self):
        row = {}
        observed = dict(exit_code=1, failed_cases=[dict(name="test_new_case")])
        with (
            patch.object(runner, "run_backend", side_effect=runner.BackendCheckError(observed)),
            patch.object(runner, "dependencies", return_value=nullcontext()),
            patch.object(runner, "run_h5_phone_lobby_frontend", return_value=dict(frontend_vitest=46)),
            patch.object(runner, "run_h5_phone_lobby_browser", return_value=dict(browser_verified=True)),
        ):
            runner.run_h5_phone_lobby_checks(row, None, None, None, None, {}, suite=None)
        self.assertFalse(row["passed"])
        self.assertEqual(row["backend_diagnostics"], observed)
        self.assertEqual(row["frontend_vitest"], 46)
        self.assertTrue(row["browser_verified"])

    def browser_report(self, extra=None, drop=None):
        specs = []
        for title, case in runner.H5_PHONE_BROWSER_TITLES.items():
            tests = []
            for project in ("desktop", "mobile"):
                counts = dict(phone_200=2, lobby_200=4, lease_200=2, bundle_200=2, opaque_fixture_init=3,
                              injected_401=1, injected_403=1, injected_503=1, injection_recovery=1)
                counts["revoked_403" if case == "unlist" else "revoked_409"] = 1
                if project == "mobile" and case == "reviewer":
                    counts.update(extra or {})
                    if drop:
                        counts.pop(drop)
                attempt = dict(status="passed", retry=0, stdout=[dict(text="MTW_PHONE_EVENTS " + json.dumps(counts))])
                tests.append(dict(projectName=project, expectedStatus="passed", results=[attempt]))
            specs.append(dict(title=title, file="mtw-" + runner.H5_PHONE_BROWSER_STEM + ".spec.ts", tests=tests))
        return dict(errors=[], stats=dict(expected=4, unexpected=0, flaky=0, skipped=0),
                    suites=[dict(suites=[dict(specs=specs)])])

    def test_only_clean_observations_can_certify_browser_coverage(self):
        report = self.browser_report()
        self.assertTrue(runner.h5_phone_browser_receipt(report, 0)["browser_verified"])
        self.assertTrue(runner.h5_phone_browser_receipt(self.browser_report(extra=dict(
            permission_denied_403=2, scoped_session_denied_403=2)), 0)["browser_verified"])
        self.assertFalse(runner.h5_phone_browser_receipt(report, 1)["browser_verified"])
        for change in (dict(page_error=1), dict(console_error=1), dict(unexpected_service_worker=1), dict(unexpected_http_other_api_403=1),
                       dict(unexpected_external=1), dict(raw_secret="private-fixture-value")):
            with self.subTest(change=change):
                receipt = runner.h5_phone_browser_receipt(self.browser_report(extra=change), 0)
                self.assertFalse(receipt["browser_verified"])
                self.assertNotIn("private-fixture-value", json.dumps(receipt))

    def test_failed_operation_stage_is_preserved_without_exposing_arbitrary_output(self):
        for stage in ('operator_refresh', 'private-fixture-value'):
            report = self.browser_report()
            attempt = report['suites'][0]['suites'][0]['specs'][0]['tests'][0]['results'][0]
            attempt['status'] = 'timedOut'
            attempt['stdout'] = [dict(text='MTW_PHONE_STAGE ' + stage + '\n')]
            receipt = runner.h5_phone_browser_receipt(report, 1)
            row = receipt['browser'][0]
            self.assertFalse(receipt['browser_verified'])
            self.assertEqual(row['last_stage'], 'operator_refresh' if stage == 'operator_refresh' else 'unknown')
            self.assertEqual(row['status'], 'timedOut')
            self.assertNotIn('private-fixture-value', json.dumps(receipt))

    def test_missing_recovery_revocation_or_project_fails(self):
        for key in ("injection_recovery", "revoked_409", "phone_200"):
            with self.subTest(key=key):
                self.assertFalse(runner.h5_phone_browser_receipt(self.browser_report(drop=key), 0)["browser_verified"])
        report = self.browser_report()
        report["suites"][0]["suites"][0]["specs"][0]["tests"].pop()
        self.assertFalse(runner.h5_phone_browser_receipt(report, 0)["browser_verified"])

    def test_launcher_failure_retains_safe_execution_and_missing_scenarios(self):
        result = CompletedProcess([], 1, b"Process from config.webServer exited early. private-fixture-value")
        receipt = runner.h5_phone_browser_diagnostics({}, result, report_state="missing")
        self.assertFalse(receipt["browser_verified"])
        self.assertEqual(receipt["execution"], "startup_or_collection_failure")
        self.assertEqual(receipt["exit_code"], 1)
        self.assertEqual(receipt["report_state"], "missing")
        self.assertEqual(receipt["reasons"], ["web_server_exit"])
        self.assertEqual(len(receipt["missing_scenarios"]), 4)
        self.assertNotIn("private-fixture-value", json.dumps(receipt))

    def test_malformed_observer_is_failed_receipt_instead_of_parser_exception(self):
        for value in ("{", "[]", "null"):
            report = self.browser_report()
            attempt = report["suites"][0]["suites"][0]["specs"][0]["tests"][0]["results"][0]
            attempt["stdout"] = [dict(text="MTW_PHONE_EVENTS " + value)]
            receipt = runner.h5_phone_browser_receipt(report, 0)
            self.assertFalse(receipt["browser_verified"])
            self.assertEqual(len(receipt["browser"]), 4)

    def test_browser_launcher_and_unreadable_or_timed_out_reports(self):
        for outcome in ("passed", "invalid", "timeout"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                frontend = root / "src/frontend"
                e2e = frontend / "tests/e2e"
                (e2e / "helpers").mkdir(parents=True)
                (frontend / "tests/playwright").mkdir()
                (e2e / (runner.H5_PHONE_BROWSER_STEM + ".spec.ts")).write_text("fixture")
                launcher = e2e / "helpers/dev-h5-e2e-stack.cjs"
                launcher.write_text("[nextBin, 'dev', '--hostname', '127.0.0.1']")

                def execute(*args, **kwargs):
                    self.assertIn("'dev', '--webpack', '--hostname'", launcher.read_text())
                    if outcome == "timeout":
                        raise TimeoutExpired([], 650, output=b"private-fixture-value")
                    report = root / "h5-phone-browser.json"
                    report.write_text(json.dumps(self.browser_report()) if outcome == "passed" else "{")
                    return CompletedProcess([], 0, b"")

                with patch.object(runner, "instrument_h5_phone_browser", side_effect=lambda source: source), \
                     patch.object(runner, "run", side_effect=execute):
                    if outcome == "passed":
                        self.assertTrue(runner.run_h5_phone_lobby_browser(frontend, Path("python"), {})["browser_verified"])
                    else:
                        with self.assertRaises(runner.FrontendCheckError) as caught:
                            runner.run_h5_phone_lobby_browser(frontend, Path("python"), {})
                        receipt = caught.exception.diagnostics
                        self.assertEqual(receipt["report_state"], "invalid" if outcome == "invalid" else "missing")
                        self.assertEqual(receipt["timed_out"], outcome == "timeout")
                        self.assertEqual(len(receipt["missing_scenarios"]), 4)
                        self.assertNotIn("private-fixture-value", json.dumps(receipt))
