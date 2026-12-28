"""Opt-in, isolated DokiWorlds acceptance tests. No live QA privileges are granted."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from xml.etree import ElementTree

import isolated_web
from setup_workflow import git, repository_id
from testbot_deploy import DOKI, qa_versions
from resources import save

HERE = Path(__file__).resolve().parent
SCOPE = {
    "guest-action-save": ("v3-post-action-npc-reaction-english-opening", "guest-action-save"),
    "chapter-travel": ("v3-objective-route-recap", "chapter-travel-scope"),
    "legacy-sqlite-migration": ("guest-trial-save-transfer", "legacy-sqlite-migration"),
    "loopback-assets": ("doki-cli-sdk-authoring", "loopback-asset-origin"),
    "publish-diagnostics": ("creator-auto-publish-playability-gate", "creator-publish-diagnostics"),
    "billing": ("billing-membership-checkout-ledger", None),
    "campaign": ("ad-landing-launch-promo", None),
    "journey": ("home-available-quests-vs-goals", None),
    "transfer": ("guest-trial-save-transfer", None),
    "sessions": ("dsh-advanced-mode-authoring", "session-read-coalescing"),
}
# Supplemental checks never replace a live browser path or confer a worker capability.
TIME_BINDING = "time-binding"
ENCOUNTER = "encounter"
TIME_CASES = (
    "test_fixed_recovery_time_verb_accepts_op_time_and_op_rest[op.time]",
    "test_fixed_recovery_time_verb_accepts_op_time_and_op_rest[op.rest]",
    "test_authored_wait_time_verb_accepts_op_time",
    "test_mismatched_executor_still_raises_interaction_without_shared_executor[op.observe]",
    "test_mismatched_executor_still_raises_interaction_without_shared_executor[op.move]",
)
CHAPTER_CASES = (
    "test_shared_room_does_not_unlock_later_only_rooms_or_quests[room_start]",
    "test_shared_room_does_not_unlock_later_only_rooms_or_quests[room_vault]",
    "test_closed_chapter_is_unreachable_in_authoritative_play",
    "test_clearing_the_first_chapter_opens_the_next_one",
    "test_an_early_offer_waits_until_its_chapter_opens",
    "test_a_playable_cap_ends_the_slice_and_keeps_later_chapters_closed",
    "test_map_checkpoints_record_blocked_and_opened_routes",
)
MIGRATION_CASES = (
    "test_empty_saves_still_migrate_clocks_and_reset_operations",
    "test_save_order_and_skips_across_batches",
    "test_second_batch_conflict_rolls_back_without_reading_the_rest",
    "test_alembic_upgrade_0004_conflict_rolls_back_temp_table_and_retries",
    "test_alembic_upgrade_0004_cleans_leftover_empty_temp_table",
    "test_alembic_upgrade_0004_preserves_populated_temp_table",
    "test_non_transactional_ddl_conflict_drops_temp_table_and_retries",
    "test_legacy_sqlite_direct_upgrade_starts_transaction_for_ddl",
)
GUEST_ACTION_CASES = (
    "test_unconfirmed_action_commit_recovers_once_from_database[rolled-back]",
    "test_unconfirmed_action_commit_recovers_once_from_database[lost-ack]",
    "test_consecutive_actions_read_neither_save_nor_receipt_and_commit_exact_state",
    "test_evicted_save_reloads_current_slot_then_next_action_hits_memory",
    "test_other_worker_same_revision_metadata_is_preserved_by_conflict_reload",
    "test_other_worker_advanced_revision_is_not_overwritten",
    "test_stale_command_stops_before_content_preparation",
    "test_same_revision_receipt_collision_replays_without_double_applying",
    "test_greystone_consecutive_actions_use_memory_without_save_or_receipt_reads",
    "test_greystone_unconfirmed_commit_recovers_once_and_replays[rolled-back]",
    "test_greystone_unconfirmed_commit_recovers_once_and_replays[lost-ack]",
)
FIXED_CASES = {"guest-action-save": GUEST_ACTION_CASES, "chapter-travel": CHAPTER_CASES,
               "legacy-sqlite-migration": MIGRATION_CASES,
               "loopback-assets": ("test_pull_draft_loopback_forwarded_host_origin",)}
PYTEST = {
    "guest-action-save": ["test_action_active_save.py", "test_mtw_guest_action.py"],
    "chapter-travel": ["test_chapter_slice.py::" + name for name in CHAPTER_CASES],
    "legacy-sqlite-migration": ["test_account_scoped_saves_migration.py"],
    "loopback-assets": ["test_authoring_cli.py::test_pull_draft_loopback_forwarded_host_origin"],
    "publish-diagnostics": ["creator/test_auto_publish_playability_gate.py::TestTrilingualPublishGateAndDiagnostics::" + name
        for name in ("test_publish_endpoint_localizes_gate_rejections_in_all_locales",
                     "test_publish_endpoint_rejects_unmaterialized_oss_content_with_coded_409_in_all_locales")],
    ENCOUNTER: ["test_tool_director_http.py::test_http_v3_encounter_staged_settlement_multi_round_reentry_and_timeout_recovery"],
    TIME_BINDING: ["creator/test_auto_publish_playability_gate.py::TestTimeVerbOperationBindings"],
    "billing": ["test_subscription_payments.py"],
    "campaign": ["test_launch_promo.py::test_hot_config_public_v3_only"],
    "journey": ["test_save_listing.py::test_finished_journey_keeps_unaccepted_quests_out_of_the_active_summary",
                "test_save_listing.py::test_home_journey_uses_the_latest_slots_quest_even_after_browsing_another_pack"],
    "transfer": ["test_launch_promo.py::" + name for name in (
        "test_full_old_account_30_preserves_guest_progress_without_overwrite",
        "test_shared_30_then_new_account_continues",
        "test_full_account_claim_cannot_move_to_another_login_or_outlive_guest_expiry",
        "test_concurrent_migration_only_one_account_can_claim",
        "test_oauth_partial_capacity_and_rollback")],
    "sessions": ["test_dsh_read_locks.py"],
}
VITEST = {
    ENCOUNTER: ["free-roam/ui/story-hook.test.tsx", "free-roam/ui/npc-action-counts.test.ts"],
    "billing": ["components/SubscriptionCheckout.test.tsx", "components/PaypalCheckoutReturn.test.tsx"],
    "campaign": ["components/PlayLaunchBanner.test.tsx", "lib/launch-promo.test.ts",
                 "components/lp-call.test.tsx", "lib/lp-stream.test.ts",
                 "lib/campaign-attribution.test.ts", "lib/guest-landing.test.ts"],
    "journey": ["components/home-parity.test.tsx"],
    "transfer": ["lib/post-login-home.test.ts", "components/LoginDialogRecovery.test.tsx",
                 "components/GuestWorldHeader.test.tsx", "components/GameSaveNavigation.test.tsx"],
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def clean_env(root):
    # Keep OS and tool discovery only. Never import account, proxy, DB or payment settings.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
        "LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "PLAYWRIGHT_BROWSERS_PATH"}}
    return dict(env, TEMP=str(root), TMP=str(root), TMPDIR=str(root), CI="1",
                PYTHONUTF8="1", NEXT_TELEMETRY_DISABLED="1", BACKEND_URL="http://127.0.0.1:1",
                LP_BACKEND_URL="http://127.0.0.1:1", E2E_POSTHOG_ACCEPTANCE="0")


def run(args, cwd, env, timeout=240, *, input=None):
    str_args = [os.fspath(a) for a in args]
    with subprocess.Popen(
        str_args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=(os.name != "nt"),
    ) as proc:
        try:
            stdout, _ = proc.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_process_tree(proc)
            raise
        return subprocess.CompletedProcess(str_args, proc.returncode, stdout, None)


def extract(repo, dest, sha, web):
    paths = ["backend", "packages", "scripts", "frontend" if web else "frontend/messages"]
    extract_paths(repo, dest, sha, paths)


def extract_paths(repo, dest, sha, paths):
    require(re.fullmatch("[0-9a-f]{40}", sha) and not dest.exists(), "invalid snapshot")
    archive = dest.parent / "code.zip"
    subprocess.run(["git", "-C", repo, "--no-replace-objects", "archive", "--format=zip", "-o", archive, sha, *paths,
                    ":(exclude,glob)**/.env*", ":(exclude,glob)**/*.pem", ":(exclude,glob)**/*.key"],
                   check=True, timeout=150, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with zipfile.ZipFile(archive) as data:
        for entry in data.infolist():
            path = Path(entry.filename)
            require(not path.is_absolute() and ".." not in path.parts and not path.name.startswith(".env")
                    and not (entry.external_attr >> 16) & 0o170000 == 0o120000,
                    "unsafe snapshot entry")
        data.extractall(dest)
    archive.unlink()


@contextmanager
def dependencies(frontend, modules, env):
    # Use an ephemeral link on the same volume. Never walk the linked dependency tree during cleanup.
    link = frontend / "node_modules"
    require(modules.is_dir() and not link.exists(), "missing or conflicting node_modules")
    if os.name == "nt":
        subprocess.run(["node", "-e", "require('node:fs').symlinkSync(process.argv[1],process.argv[2],'junction')",
                        modules, link], cwd=frontend, env=env, check=True, timeout=15, stderr=subprocess.DEVNULL)
    else:
        link.symlink_to(modules, target_is_directory=True)
    try:
        require(link.resolve() == modules.resolve(), "dependency link changed")
        yield
    finally:
        if link.resolve() == modules.resolve():
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()


def run_backend(case, backend, python, env):
    if case == "guest-action-save":
        target = backend / "tests/test_mtw_guest_action.py"
        require(not target.exists(), "guest acceptance module conflicts with snapshot")
        target.write_bytes((HERE / "isolated_guest_action.py").read_bytes())
    report = backend.parent / (case + ".xml")
    args = [python, "-m", "pytest", "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
    if case == "publish-diagnostics" or case in FIXED_CASES:
        args = [python, "-I", "-X", "utf8", HERE / "isolated_guard.py", backend.parent.parent,
                "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
        env = dict(env, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", DATABASE_URL="sqlite:///:memory:", APP_ENV="dev",
                   HOME=str(backend.parent.parent), USERPROFILE=str(backend.parent.parent),
                   MTW_PUBLISH_PROOF=str(backend.parent / "publish-proof.ndjson"))
        if case == "publish-diagnostics":
            args.extend(["-p", "isolated_publish"])
    if case == "journey":
        # These local fixture assets have no cloud bucket. Only substitute URL generation.
        (backend / "mtw_assets.py").write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef fixture_assets(monkeypatch):\n"
            "    monkeypatch.setattr('app.oss_client.presign_url', lambda *a, **kw: 'https://assets.invalid/qa.webp')\n",
            encoding="utf8")
        args.extend(["-p", "mtw_assets"])
    args.extend("tests/" + node for node in PYTEST[case])
    result = run(args, backend, env)
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    names = [t.get("name", "") for t in tests]
    require(result.returncode == 0 and tests and not any(t.find(k) is not None for t in tests
            for k in ("failure", "error", "skipped")), "backend tests failed or skipped")
    if case in FIXED_CASES:
        require(sorted(names) == sorted(FIXED_CASES[case]), "incomplete isolated path evidence")
        return dict(pytest=len(tests), cases=names, evidence="isolated_backend_contracts",
                    network="denied", subprocess="denied", sqlite="sandbox_only")
    if case == TIME_BINDING:
        require(sorted(names) == sorted(TIME_CASES), "missing or duplicate time binding evidence")
        return dict(pytest=len(tests), cases=names, evidence="isolated_executor_only")
    if case == "publish-diagnostics":
        prefix = "test_publish_endpoint_"
        expected = {prefix + "localizes_gate_rejections_in_all_locales[" + locale + "-" + scenario + "-" + code + "]"
                    for locale in ("en", "zh-CN", "zh-TW") for scenario, code in (
                        ("legacy_rules", "creator_runtime_incompatible"),
                        ("placeholder_art", "creator_missing_media_fallback"),
                        ("playability_failed", "creator_draft_validation_required"),
                        ("guest_ineligible", "creator_runtime_incompatible"))}
        expected.update(prefix + "rejects_unmaterialized_oss_content_with_coded_409_in_all_locales[" + locale + "]"
                        for locale in ("en", "zh-CN", "zh-TW"))
        require(len(names) == 15 and set(names) == expected, "incomplete publish rejection matrix")
        proof = [json.loads(line) for line in Path(env["MTW_PUBLISH_PROOF"]).read_text(encoding="utf8").splitlines()]
        require(len(proof) == 15 and all(row["draft_unchanged"] and row["status"] == 409 for row in proof),
                "missing unchanged draft evidence")
        return dict(pytest=15, cases=names, evidence="isolated_publish_rejections",
                    network="denied", subprocess="denied", sqlite="sandbox_only", http=proof)
    expected = {
        "billing": ["test_oneoff_verified_checkout_replay_grants_once_and_preserves_paid_time",
                    "test_reconcile_and_cancel_are_owner_scoped_and_cannot_grant",
                    "test_concurrent_same_reference_checkout_creation_keeps_one_durable_intent"],
        "sessions": ["test_same_key_shares_one_successful_read"],
    }.get(case, [item.partition("::")[2] for item in PYTEST[case]])
    require(all(any(n.split("[")[0] == x for n in names) for x in expected), "incomplete backend cases")
    details = {"pytest": len(tests)}
    if case == "sessions":
        db = run([python, "-I", HERE / "isolated_dsh.py"], backend,
                 dict(env, ADVANCED_MODE_ENABLED="true"), timeout=225)
        require(not db.returncode, "isolated MySQL test failed")
        proof = json.loads(db.stdout.splitlines()[-1])
        require(proof["database"] == "mysql-tcp" and proof["locks_after"] == 0
                and proof["normal"]["successes"] == proof["recovery"]["successes"] == 50
                and proof["normal"]["list_select_attempts"] == 1 and proof["recovery"]["list_select_attempts"] == 2
                and proof["recovery"]["cancelled_and_replaced"] == proof["recovery"]["injected_failures"] == 1
                and proof["normal"]["cache_hit"] and proof["recovery"]["cache_hit"], "invalid MySQL evidence")
        details["mysql"] = proof
    return details


def run_unit(case, frontend, env):
    path = frontend.parent / (case + ".json")
    files = ["tests/unit/" + f for f in VITEST[case]]
    count = run_vitest(frontend, env, files, path)
    if case == "journey":
        labels = set()
        for lang in ("zh-CN", "zh-TW", "en"):
            messages = json.loads((frontend / "messages" / (lang + ".json")).read_text(encoding="utf8"))["hub"]
            labels.update(messages[key].strip() for key in ("homeJourneyGoal", "homeJourneyOffered"))
        require(len(labels) == 6 and "" not in labels, "missing or conflated quest labels")
    return {"vitest": count}


def run_vitest(frontend, env, files, path, *, timeout=240):
    result = run(["node", "node_modules/vitest/vitest.mjs", "run", *files, "--maxWorkers=2",
                  "--reporter=json", "--outputFile", path], frontend, env, timeout=timeout)
    require(not result.returncode and path.is_file(), "frontend tests failed")
    data = json.loads(path.read_text(encoding="utf8"))
    require(data["success"] is True and data["numTotalTests"] == data["numPassedTests"] > 0
            and all(any(Path(t["name"]).as_posix().endswith(f) for t in data["testResults"]) for f in files),
            "incomplete frontend tests")
    return data["numPassedTests"]


def _stop_process_tree(proc):
    if not proc or proc.poll() is not None:
        return
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            parent = psutil.Process(proc.pid)
            family = [parent, *parent.children(recursive=True)]
        except psutil.NoSuchProcess:
            family = []
        if family:
            for child in family:
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(family, timeout=10)
            for child in alive:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
    elif os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@contextmanager
def web_server(frontend, env, *, encounter=False):
    import threading
    for script in ("generate-gameplay-i18n-slice.mjs", "generate-world-first-screen-css.mjs"):
        require(run(["node", "scripts/" + script], frontend, env).returncode == 0, "asset build failed")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with isolated_web.landing_server(frontend.parent / "backend") as lp:
        thread = threading.Thread(target=lp.serve_forever, daemon=True)
        thread.start()
        proc = None
        try:
            proc = subprocess.Popen(["node", "node_modules/next/dist/bin/next", "dev", "--webpack",
                                     "--hostname", "127.0.0.1", "--port", str(port)], cwd=frontend,
                                    env=dict(env, LP_BACKEND_URL=f"http://127.0.0.1:{lp.server_port}"),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                    start_new_session=(os.name != "nt"),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(100):
                require(proc.poll() is None, "Next exited")
                with socket.socket() as probe:
                    probe.settimeout(.25)
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(.3)
            else:
                raise TimeoutError("local Next startup")
            # Compile routes before measurement. Lazy Next dev rebuilds can replace
            # chunks midway through a client-side transition.
            from http.client import HTTPConnection
            routes = ("/v3-orthogonal-preview",) if encounter else (
                "/", "/scripts/speckled_band_en/info", "/scripts/speckled_band_en", "/home",
                "/lp/three-heirs?lang=en", "/settings/account")
            for route in routes:
                conn = HTTPConnection("127.0.0.1", port, timeout=120)
                try:
                    conn.request("GET", route)
                    response = conn.getresponse()
                    response.read()
                    require(response.status < 500, "local route compilation")
                finally:
                    conn.close()
            yield url
        finally:
            lp.shutdown()
            thread.join()
            _stop_process_tree(proc)


def check_browser(data, selected):
    stats = data["stats"]
    expected = {(f"mtw-{file}", title) for file, titles in selected.items() for title in titles}
    require(data.get("errors") == [] and stats["expected"] == len(expected)
            and not any(stats[k] for k in ("unexpected", "flaky", "skipped")), "browser failures")
    results = []
    for suite in data["suites"]:
        for spec in suite["specs"]:
            key = (spec["file"], spec["title"])
            require(key in expected and spec["ok"], "wrong browser case")
            expected.remove(key)
            test, = spec["tests"]
            result, = test["results"]
            require(test["projectName"] == "desktop" and test["expectedStatus"] == "passed"
                    and result["status"] == "passed" and result["retry"] == 0, "not a clean run")
            line, = [s["text"] for s in result.get("stdout", []) if s.get("text", "").startswith("MTW_EVENTS ")]
            events = json.loads(line.removeprefix("MTW_EVENTS "))
            allowed = {"external-block"}
            if spec["title"].startswith("expired trial shows standard copy"):
                allowed.update(("injected-403", "injected-403-console"))
                require(events.count("injected-403") == 1, "missing injected 403")
            require(set(events) <= allowed, "unexpected browser error")
            results.append(dict(case=spec["title"], ms=result["duration"], external_blocked=events.count("external-block"),
                                injected_403=events.count("injected-403")))
    require(not expected, "browser case missing")
    return results


def run_browser(case, frontend, env, url, evidence):
    selected = isolated_web.CASES[case]
    titles = [title for titles in selected.values() for title in titles]
    report = frontend.parent / (case + "-browser.json")
    out = frontend.parent / (case + "-out")
    args = ["node", "node_modules/@playwright/test/cli.js", "test",
            "--config=tests/playwright/playwright.config.ts", "--project=desktop", "--workers=1",
            "--retries=0", "--timeout=160000", "--reporter=json", "--output", out, "--grep",
            "(?:" + "|".join(re.escape(t) for t in titles) + ")$",
            *[re.escape("mtw-" + file) + "$" for file in selected]]
    result = run(args, frontend, dict(env, E2E_BASE_URL=url, PLAYWRIGHT_JSON_OUTPUT_FILE=str(report)), timeout=600)
    if case == ENCOUNTER and result.returncode:
        for n, path in enumerate(sorted(out.glob("*/final.png"))):
            if path.is_file() and not path.is_symlink() and path.resolve().parent.parent == out:
                shutil.copyfile(path, evidence / f"encounter-{n}-diagnostic.png")
    require(not result.returncode and report.exists(), "browser run failed")
    details = check_browser(json.loads(report.read_text(encoding="utf8")), selected)
    for n, path in enumerate(sorted(out.glob("*/*.png"))):
        if path.name in ("final.png", "offered.png", "active.png"):
            shutil.copyfile(path, evidence / f"{case}-{n}-{path.name}")
    return dict(browser=details)


def versions(repo):
    require(repository_id(repo) == DOKI, "wrong project")
    try:
        info = qa_versions(repo)
    except (RuntimeError, subprocess.TimeoutExpired):
        # One fresh read on transport failure. Never retry a mismatching SHA or a test run.
        time.sleep(1)
        info = qa_versions(repo)
    # qa_versions has already verified the remote head and the catalog-only exception.
    for sha in (info["catalog_sha"], info["deployed_sha"]):
        require(re.fullmatch("[a-f0-9]{40}", sha) and
                git(repo, "--no-replace-objects", "rev-parse", "--verify", sha + "^{commit}") == sha,
                "verified commit missing locally")
    return info


def execute(repo, cases, *, expected_sha=None):
    supplement = cases in ([TIME_BINDING], [ENCOUNTER])
    require(supplement or (cases and len(set(cases)) == len(cases) and set(cases) <= SCOPE.keys()), "invalid selection")
    require(not supplement or expected_sha, "supplement requires the tested deployment SHA")
    before = versions(repo)
    require(expected_sha is None or before["deployed_sha"] == expected_sha, "version changed before isolated checks")
    fixed = set(cases) & (set(FIXED_CASES) | {"publish-diagnostics"})
    require(not fixed or (len(cases) == 1 and expected_sha and before.get("mode") == "local"),
            "fixed paths require one case and the verified managed local deployment SHA")
    python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "backend test interpreter missing")
    base = repo / ".yunxing/validation/evaluate-scenario"
    require(base.resolve() == base, "redirected evidence directory")
    base.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-mtw-isolated-"), dir=base))
    web = [c for c in cases if c in VITEST]
    result = dict(suite="mtw-isolated-qa-v1", version=before, environment="isolated", cases={},
                  started_at=datetime.now(timezone.utc).isoformat(), passed=False)
    print("evidence", evidence, flush=True)
    with tempfile.TemporaryDirectory(prefix="run-", dir=base) as tmp:
        root = Path(tmp)
        env = clean_env(root)
        src = root / "src"
        extract(repo, src, before["deployed_sha"], bool(web) or "loopback-assets" in cases)
        for case in cases:
            row = result["cases"][case] = dict(passed=False)
            try:
                row.update(run_backend(case, src / "backend", python, env))
                if case == "loopback-assets":
                    with dependencies(src / "frontend", repo / "frontend/node_modules", env):
                        row.update(run_loopback(src, python, env))
                if case not in web:
                    row["passed"] = True
            except Exception as exc:
                code = "backend:" + type(exc).__name__
                row.setdefault("failure", code)
                row.setdefault("failures", []).append(code)
            print(case, "backend", row.get("pytest", row.get("failure")), flush=True)
        if web:
            frontend = src / "frontend"
            with dependencies(frontend, repo / "frontend/node_modules", env):
                if cases == [ENCOUNTER]:
                    isolated_web.prepare_encounter(frontend)
                else:
                    isolated_web.prepare(frontend)
                for case in web:
                    try:
                        result["cases"][case].update(run_unit(case, frontend, env))
                    except Exception as exc:
                        code = "unit:" + type(exc).__name__
                        result["cases"][case].setdefault("failure", code)
                        result["cases"][case].setdefault("failures", []).append(code)
                with web_server(frontend, env, encounter=cases == [ENCOUNTER]) as url:
                    for case in web:
                        row = result["cases"][case]
                        try:
                            row.update(run_browser(case, frontend, env, url, evidence))
                            if case == ENCOUNTER:
                                row["evidence"] = "isolated_preview_and_http_fixture"
                            row["passed"] = "failure" not in row
                        except Exception as exc:
                            code = "browser:" + type(exc).__name__
                            row.setdefault("failure", code)
                            row.setdefault("failures", []).append(code)
                        print(case, row.get("failure", "passed"), flush=True)
    require(versions(repo) == before, "version changed during isolated checks")
    result.update(passed=all(row["passed"] for row in result["cases"].values()),
                  finished_at=datetime.now(timezone.utc).isoformat())
    save(evidence / "result.json", result)
    return result


def run_loopback(src, python, env):
    """Real Next -> FastAPI -> CLI pull, using only disposable synthetic identities."""
    result = run([python, "-I", "-X", "utf8", HERE / "isolated_loopback.py", src], src / "backend", env, timeout=420)
    require(result.returncode == 0, "isolated Next/FastAPI/CLI integration failed")
    proof = json.loads(result.stdout.splitlines()[-1])
    require(proof.get("passed") is True and proof.get("downloaded") == 1
            and proof.get("revoked") is True and proof.get("console_errors") == []
            and proof.get("origin_refusal") is True
            and proof.get("fallbacks") == 3 and proof.get("recovered") is True,
            "incomplete loopback integration evidence")
    return dict(integration=proof)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--case", choices=sorted(PYTEST), action="append", required=True)
    parser.add_argument("--expected-sha", help="实测使用的完整部署 SHA，固定隔离路径及 time-binding、encounter 必填")
    args = parser.parse_args()
    try:
        result = execute(args.repo_dir.resolve(), args.case, expected_sha=args.expected_sha)
        print(json.dumps(result, ensure_ascii=False))
        return int(not result["passed"])
    except Exception as exc:
        print("Isolated QA unavailable", type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
