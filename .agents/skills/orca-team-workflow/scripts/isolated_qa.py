"""Opt-in, isolated DokiWorlds acceptance tests for OTW. No live QA privileges are granted."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import isolated_web
from publisher_check import git, repo_origin
from state_store import ensure_safe_path, write_json
from testbot_deploy import DOKI_REPO, qa_versions

HERE = Path(__file__).resolve().parent
SCOPE = {
    "billing": ("billing-membership-checkout-ledger", None),
    "campaign": ("ad-landing-launch-promo", None),
    "journey": ("home-available-quests-vs-goals", None),
    "transfer": ("guest-trial-save-transfer", None),
    "sessions": ("dsh-advanced-mode-authoring", "session-read-coalescing"),
}
PYTEST = {
    "billing": ["test_subscription_payments.py"],
    "campaign": ["test_launch_promo.py::test_hot_config_public_v3_only"],
    "journey": [
        "test_save_listing.py::test_finished_journey_keeps_unaccepted_quests_out_of_the_active_summary",
        "test_save_listing.py::test_home_journey_uses_the_latest_slots_quest_even_after_browsing_another_pack",
    ],
    "transfer": [
        "test_launch_promo.py::" + name
        for name in (
            "test_full_old_account_30_preserves_guest_progress_without_overwrite",
            "test_shared_30_then_new_account_continues",
            "test_full_account_claim_cannot_move_to_another_login_or_outlive_guest_expiry",
            "test_concurrent_migration_only_one_account_can_claim",
            "test_oauth_partial_capacity_and_rollback",
        )
    ],
    "sessions": ["test_dsh_read_locks.py"],
}
VITEST = {
    "billing": ["components/SubscriptionCheckout.test.tsx", "components/PaypalCheckoutReturn.test.tsx"],
    "campaign": [
        "components/PlayLaunchBanner.test.tsx",
        "lib/launch-promo.test.ts",
        "components/lp-call.test.tsx",
        "lib/lp-stream.test.ts",
        "lib/campaign-attribution.test.ts",
        "lib/guest-landing.test.ts",
    ],
    "journey": ["components/home-parity.test.tsx"],
    "transfer": [
        "lib/post-login-home.test.ts",
        "components/LoginDialogRecovery.test.tsx",
        "components/GuestWorldHeader.test.tsx",
        "components/GameSaveNavigation.test.tsx",
    ],
}


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def clean_env(root: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "PATHEXT",
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "SYSTEMDRIVE",
            "LOCALAPPDATA",
            "APPDATA",
            "USERPROFILE",
            "HOME",
            "PLAYWRIGHT_BROWSERS_PATH",
        }
    }
    return dict(
        env,
        TEMP=str(root),
        TMP=str(root),
        TMPDIR=str(root),
        CI="1",
        PYTHONUTF8="1",
        NEXT_TELEMETRY_DISABLED="1",
        BACKEND_URL="http://127.0.0.1:1",
        LP_BACKEND_URL="http://127.0.0.1:1",
        E2E_POSTHOG_ACCEPTANCE="0",
    )


def _stop_process_tree(proc: subprocess.Popen[bytes] | None) -> None:
    if not proc or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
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


def run(args: list[Any], cwd: Path, env: dict[str, str], timeout: int = 240) -> subprocess.CompletedProcess[bytes]:
    str_args = [os.fspath(a) for a in args]
    with subprocess.Popen(
        str_args,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=(os.name != "nt"),
    ) as proc:
        try:
            stdout, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_process_tree(proc)
            raise
        return subprocess.CompletedProcess(str_args, proc.returncode, stdout, None)


def extract(repo: Path, dest: Path, sha: str, web: bool) -> None:
    require(bool(re.fullmatch(r"[0-9a-f]{40}", sha)) and not dest.exists(), "invalid snapshot")
    archive = dest.parent / "code.zip"
    paths = ["backend", "packages", "scripts", "frontend" if web else "frontend/messages"]
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "archive",
            "--format=zip",
            "-o",
            str(archive),
            sha,
            *paths,
            ":(exclude,glob)**/.env*",
            ":(exclude,glob)**/*.pem",
            ":(exclude,glob)**/*.key",
        ],
        check=True,
        timeout=150,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    with zipfile.ZipFile(archive) as data:
        for entry in data.infolist():
            path = Path(entry.filename)
            require(
                not path.is_absolute()
                and ".." not in path.parts
                and not path.name.startswith(".env")
                and not ((entry.external_attr >> 16) & 0o170000 == 0o120000),
                "unsafe snapshot entry",
            )
        data.extractall(dest)
    archive.unlink()


@contextmanager
def dependencies(frontend: Path, modules: Path, env: dict[str, str]):
    link = frontend / "node_modules"
    require(modules.is_dir() and not link.exists(), "missing or conflicting node_modules")
    if os.name == "nt":
        subprocess.run(
            [
                "node",
                "-e",
                "require('node:fs').symlinkSync(process.argv[1],process.argv[2],'junction')",
                str(modules),
                str(link),
            ],
            cwd=frontend,
            env=env,
            check=True,
            timeout=15,
            stderr=subprocess.DEVNULL,
        )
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


def run_backend(case: str, backend: Path, python: Path, env: dict[str, str]) -> dict[str, Any]:
    report = backend.parent / (case + ".xml")
    args: list[Any] = [python, "-m", "pytest", "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
    if case == "journey":
        (backend / "otw_assets.py").write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef fixture_assets(monkeypatch):\n"
            "    monkeypatch.setattr('app.oss_client.presign_url', lambda *a, **kw: 'https://assets.invalid/qa.webp')\n",
            encoding="utf-8",
        )
        args.extend(["-p", "otw_assets"])
    args.extend("tests/" + node for node in PYTEST[case])
    result = run(args, backend, env)
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    names = [t.get("name", "") for t in tests]
    require(
        result.returncode == 0
        and tests
        and not any(t.find(k) is not None for t in tests for k in ("failure", "error", "skipped")),
        "backend tests failed or skipped",
    )
    expected = {
        "billing": [
            "test_oneoff_verified_checkout_replay_grants_once_and_preserves_paid_time",
            "test_reconcile_and_cancel_are_owner_scoped_and_cannot_grant",
            "test_concurrent_same_reference_checkout_creation_keeps_one_durable_intent",
        ],
        "sessions": ["test_same_key_shares_one_successful_read"],
    }.get(case, [item.partition("::")[2] for item in PYTEST[case]])
    require(all(any(n.split("[")[0] == x for n in names) for x in expected), "incomplete backend cases")
    details: dict[str, Any] = {"pytest": len(tests)}
    if case == "sessions":
        db = run(
            [python, "-I", HERE / "isolated_dsh.py"],
            backend,
            dict(env, ADVANCED_MODE_ENABLED="true"),
            timeout=225,
        )
        require(not db.returncode, "isolated MySQL test failed")
        proof = json.loads(db.stdout.decode("utf-8", errors="replace").splitlines()[-1])
        require(
            proof["database"] == "mysql-tcp"
            and proof["locks_after"] == 0
            and proof["normal"]["successes"] == proof["recovery"]["successes"] == 50
            and proof["normal"]["list_select_attempts"] == 1
            and proof["recovery"]["list_select_attempts"] == 2
            and proof["recovery"]["cancelled_and_replaced"] == proof["recovery"]["injected_failures"] == 1
            and proof["normal"]["cache_hit"]
            and proof["recovery"]["cache_hit"],
            "invalid MySQL evidence",
        )
        details["mysql"] = proof
    return details


def run_unit(case: str, frontend: Path, env: dict[str, str]) -> dict[str, Any]:
    path = frontend.parent / (case + ".json")
    files = ["tests/unit/" + f for f in VITEST[case]]
    result = run(
        [
            "node",
            "node_modules/vitest/vitest.mjs",
            "run",
            *files,
            "--maxWorkers=2",
            "--reporter=json",
            "--outputFile",
            path,
        ],
        frontend,
        env,
    )
    require(not result.returncode and path.is_file(), "frontend tests failed")
    data = json.loads(path.read_text(encoding="utf-8"))
    require(
        data["success"] is True
        and data["numTotalTests"] == data["numPassedTests"] > 0
        and all(any(Path(t["name"]).as_posix().endswith(f) for t in data["testResults"]) for f in files),
        "incomplete frontend tests",
    )
    if case == "journey":
        labels: set[str] = set()
        for lang in ("zh-CN", "zh-TW", "en"):
            messages = json.loads((frontend / "messages" / (lang + ".json")).read_text(encoding="utf-8"))["hub"]
            labels.update(messages[key].strip() for key in ("homeJourneyGoal", "homeJourneyOffered"))
        require(len(labels) == 6 and "" not in labels, "missing or conflated quest labels")
    return {"vitest": data["numPassedTests"]}


@contextmanager
def web_server(frontend: Path, env: dict[str, str]):
    import threading
    from http.client import HTTPConnection

    for script in ("generate-gameplay-i18n-slice.mjs", "generate-world-first-screen-css.mjs"):
        require(run(["node", "scripts/" + script], frontend, env).returncode == 0, "asset build failed")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with isolated_web.landing_server(frontend.parent / "backend") as lp:
        thread = threading.Thread(target=lp.serve_forever, daemon=True)
        thread.start()
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                [
                    "node",
                    "node_modules/next/dist/bin/next",
                    "dev",
                    "--webpack",
                    "--hostname",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                cwd=frontend,
                env=dict(env, LP_BACKEND_URL=f"http://127.0.0.1:{lp.server_port}"),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=(os.name != "nt"),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            for _ in range(100):
                require(proc.poll() is None, "Next exited")
                with socket.socket() as probe:
                    probe.settimeout(0.25)
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(0.3)
            else:
                raise TimeoutError("local Next startup")
            for route in (
                "/",
                "/scripts/speckled_band_en/info",
                "/scripts/speckled_band_en",
                "/home",
                "/lp/three-heirs?lang=en",
                "/settings/account",
            ):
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


def check_browser(data: dict[str, Any], selected: dict[str, list[str]]) -> list[dict[str, Any]]:
    stats = data["stats"]
    expected = {(f"mtw-{file}", title) for file, titles in selected.items() for title in titles}
    require(
        data.get("errors") == []
        and stats["expected"] == len(expected)
        and not any(stats[k] for k in ("unexpected", "flaky", "skipped")),
        "browser failures",
    )
    results: list[dict[str, Any]] = []
    for suite in data["suites"]:
        for spec in suite["specs"]:
            key = (spec["file"], spec["title"])
            require(key in expected and spec["ok"], "wrong browser case")
            expected.remove(key)
            (test,) = spec["tests"]
            (result,) = test["results"]
            require(
                test["projectName"] == "desktop"
                and test["expectedStatus"] == "passed"
                and result["status"] == "passed"
                and result["retry"] == 0,
                "not a clean run",
            )
            (line,) = [s["text"] for s in result.get("stdout", []) if s.get("text", "").startswith("MTW_EVENTS ")]
            events = json.loads(line.removeprefix("MTW_EVENTS "))
            allowed = {"external-block"}
            if spec["title"].startswith("expired trial shows standard copy"):
                allowed.update(("injected-403", "injected-403-console"))
                require(events.count("injected-403") == 1, "missing injected 403")
            require(set(events) <= allowed, "unexpected browser error")
            results.append({
                "case": spec["title"],
                "ms": result["duration"],
                "external_blocked": events.count("external-block"),
                "injected_403": events.count("injected-403"),
            })
    require(not expected, "browser case missing")
    return results


def run_browser(case: str, frontend: Path, env: dict[str, str], url: str, evidence: Path) -> dict[str, Any]:
    selected = isolated_web.CASES[case]
    titles = [title for titles in selected.values() for title in titles]
    report = frontend.parent / (case + "-browser.json")
    out = frontend.parent / (case + "-out")
    args: list[Any] = [
        "node",
        "node_modules/@playwright/test/cli.js",
        "test",
        "--config=tests/playwright/playwright.config.ts",
        "--project=desktop",
        "--workers=1",
        "--retries=0",
        "--timeout=160000",
        "--reporter=json",
        "--output",
        out,
        "--grep",
        "(?:" + "|".join(re.escape(t) for t in titles) + ")$",
        *[re.escape("mtw-" + file) + "$" for file in selected],
    ]
    result = run(args, frontend, dict(env, E2E_BASE_URL=url, PLAYWRIGHT_JSON_OUTPUT_FILE=str(report)), timeout=600)
    require(not result.returncode and report.exists(), "browser run failed")
    details = check_browser(json.loads(report.read_text(encoding="utf-8")), selected)
    for n, path in enumerate(sorted(out.glob("*/*.png"))):
        if path.name in ("final.png", "offered.png", "active.png"):
            shutil.copyfile(path, evidence / f"{case}-{n}-{path.name}")
    return {"browser": details}


def versions(repo: Path) -> dict[str, Any]:
    require(repo_origin(repo).casefold() == DOKI_REPO, "wrong project")
    info = qa_versions(repo)
    for sha in (info["catalog_sha"], info["deployed_sha"]):
        require(
            bool(re.fullmatch(r"[a-f0-9]{40}", sha))
            and git(repo, "--no-replace-objects", "rev-parse", "--verify", sha + "^{commit}") == sha,
            "verified commit missing locally",
        )
    return info


def resolve_evidence_base(repo: Path, evidence_dir: str | Path | None = None) -> Path:
    repo_resolved = Path(repo).resolve()
    if evidence_dir is not None:
        raw_base = Path(evidence_dir).expanduser()
    elif (os.environ.get("OTW_ISOLATED_QA_DIR") or "").strip():
        raw_base = Path(os.environ["OTW_ISOLATED_QA_DIR"].strip()).expanduser()
    else:
        raw_base = Path(tempfile.gettempdir()) / "otw-isolated-qa"
    base = ensure_safe_path(raw_base)
    require(
        not base.is_relative_to(repo_resolved) and not repo_resolved.is_relative_to(base),
        "evidence directory must be outside repository",
    )
    base.mkdir(parents=True, exist_ok=True)
    return base


def execute(repo: Path, cases: list[str], *, evidence_dir: str | Path | None = None) -> dict[str, Any]:
    repo = Path(repo).resolve()
    require(cases and len(set(cases)) == len(cases) and set(cases) <= SCOPE.keys(), "invalid selection")
    before = versions(repo)
    python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "backend test interpreter missing")
    base = resolve_evidence_base(repo, evidence_dir)
    evidence = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-otw-isolated-"), dir=base))
    web = [c for c in cases if c in VITEST]
    result: dict[str, Any] = {
        "suite": "otw-isolated-qa-v1",
        "version": before,
        "environment": "isolated",
        "cases": {},
        "started_at": datetime.now(timezone.utc).isoformat(),
        "passed": False,
    }
    with tempfile.TemporaryDirectory(prefix="run-", dir=base) as tmp:
        root = Path(tmp)
        env = clean_env(root)
        src = root / "src"
        extract(repo, src, before["deployed_sha"], bool(web))
        for case in cases:
            row = result["cases"][case] = {"passed": False}
            try:
                row.update(run_backend(case, src / "backend", python, env))
                if case not in web:
                    row["passed"] = True
            except Exception as exc:
                code = "backend:" + type(exc).__name__
                row.setdefault("failure", code)
                row.setdefault("failures", []).append(code)
        if web:
            frontend = src / "frontend"
            with dependencies(frontend, repo / "frontend/node_modules", env):
                isolated_web.prepare(frontend)
                for case in web:
                    try:
                        result["cases"][case].update(run_unit(case, frontend, env))
                    except Exception as exc:
                        code = "unit:" + type(exc).__name__
                        result["cases"][case].setdefault("failure", code)
                        result["cases"][case].setdefault("failures", []).append(code)
                with web_server(frontend, env) as url:
                    for case in web:
                        row = result["cases"][case]
                        try:
                            row.update(run_browser(case, frontend, env, url, evidence))
                            row["passed"] = "failure" not in row
                        except Exception as exc:
                            code = "browser:" + type(exc).__name__
                            row.setdefault("failure", code)
                            row.setdefault("failures", []).append(code)
    require(versions(repo) == before, "version changed during isolated checks")
    result.update(
        passed=all(row["passed"] for row in result["cases"].values()),
        finished_at=datetime.now(timezone.utc).isoformat(),
    )
    write_json(evidence / "result.json", result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--case", choices=sorted(SCOPE), action="append", required=True)
    parser.add_argument("--evidence-dir", type=Path, default=None, help="Directory outside repo for isolated QA evidence")
    args = parser.parse_args(argv)
    try:
        result = execute(args.repo_dir.resolve(), args.case, evidence_dir=args.evidence_dir)
        print(json.dumps(result, ensure_ascii=False))
        return int(not result["passed"])
    except Exception as exc:
        print("Isolated QA unavailable", type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
