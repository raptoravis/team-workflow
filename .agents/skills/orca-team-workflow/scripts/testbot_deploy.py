"""DokiWorlds dev deployment checks and online E2E verification for OTW QA and Testbot."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any, Callable

from github_api import GitHubClient
from publisher_check import git as run_git, repo_origin
from state_store import read_json

DOKI_REPO = "raptoravis/dokiworlds"
HOST = "dev.aimeng.ai"
LOCAL_HOST = "127.0.0.1"


def local_mode() -> bool:
    raw = os.environ.get("OTW_DOKI_DEPLOY_TARGET") or os.environ.get("MTW_DOKI_DEPLOY_TARGET") or "local"
    return raw.strip().lower() != "remote"


CASES: dict[str, tuple[str, ...]] = {
    "account.spec.ts": (
        "deploy: email login + /api/auth/me",
        "deploy: guest library starts without account or guest saves",
        "deploy: account save isolated from guest",
        "deploy: empty guest import leaves the account save unchanged",
        "deploy: UI email login with fixed OTP",
    ),
    "creator-dsh.spec.ts": (
        "deploy: creator read APIs work and advanced authoring stays disabled",
        "deploy: creator + dsh guards reject anonymous requests",
        "deploy: creator center works without exposing advanced authoring",
    ),
    "guest-access.spec.ts": (
        "guest can browse and play a published V3 story without sign-in",
        "guest login becomes interactive on hydration without waiting for the feed",
        "guest sees the selected world and its poster before hydration",
        "guest opening Creator is sent to sign in with a return target",
    ),
    "entry-reads.spec.ts": ("samples dev entry slot reads for transient HTTP failures",),
    "smoke.spec.ts": ("launch promotion exposes guest allowance and server clock",),
    "surfaces.spec.ts": (
        "guest is asked to sign in before settings and ops (zh-TW)",
        "guest is asked to sign in before settings and ops (en)",
    ),
}
REQUIRED = frozenset((file, title) for file, titles in CASES.items() for title in titles)
SUITE_ID = hashlib.sha256(json.dumps(sorted(REQUIRED)).encode("utf-8")).hexdigest()


def is_dev(repo: str | Path, *, state_dir: str | Path | None = None) -> bool:
    """Determine whether this DokiWorlds checkout targets the dev branch."""
    home = state_dir or os.environ.get("OTW_STATE_DIR")
    if home:
        cfg = read_json(Path(home).expanduser().resolve() / "config.json", default=None)
        if isinstance(cfg, dict) and cfg.get("branch"):
            return str(cfg["branch"]).strip() == "dev"
    here = Path(__file__).resolve()
    if len(here.parents) >= 4 and here.parents[2].name == "releases":
        cfg = read_json(here.parents[3] / "config.json", default=None)
        if isinstance(cfg, dict) and cfg.get("branch"):
            return str(cfg["branch"]).strip() == "dev"
    branch = run_git(repo, "branch", "--show-current", check=False)
    if branch:
        if branch.startswith("otw/"):
            return bool(run_git(repo, "rev-parse", "--verify", "refs/remotes/origin/dev", check=False))
        return branch == "dev"
    return True


def deployment() -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(2):
        if attempt > 0:
            time.sleep(1.0)
        conn = HTTPSConnection(HOST, timeout=12)
        try:
            conn.request("GET", "/api/deploy-info", headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
            response = conn.getresponse()
            if response.status in (502, 503, 504) and attempt == 0:
                last_exc = ValueError(f"Deployment lookup HTTP {response.status}")
                continue
            if response.status != 200:
                raise ValueError(f"Deployment lookup HTTP {response.status}")
            return json.loads(response.read(16384))
        except (HTTPException, OSError) as exc:
            last_exc = exc
            if attempt == 0:
                continue
            raise ValueError("Unable to read dev deployment") from exc
        finally:
            conn.close()
    raise last_exc or ValueError("Unable to read dev deployment")


def _version(info: Any, tip: str) -> str:
    commit = info.get("commit") if isinstance(info, dict) else None
    if (
        not isinstance(tip, str)
        or not re.fullmatch(r"[0-9a-f]{40}", tip)
        or not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{12,40}", commit)
        or info.get("branch") != "dev"
        or info.get("available", True) is not True
    ):
        raise ValueError("Invalid dev deployment or target")
    return commit


def _catalog_path(path: Any) -> bool:
    return (
        isinstance(path, str)
        and (path.startswith(".otw/features/") or path.startswith(".mtw/features/"))
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def _catalog_change(row: Any) -> bool:
    if not isinstance(row, dict) or not _catalog_path(row.get("filename")):
        return False
    if row.get("status") not in ("added", "removed", "modified", "renamed", "changed", "copied"):
        return False
    if row["status"] == "renamed" or "previous_filename" in row:
        return _catalog_path(row.get("previous_filename"))
    return True


def github_version(info: Any, tip: str, read: Callable[[str], Any]) -> str:
    """Compare immutable SHAs via GitHub API, permitting catalog-only advances."""
    commit = _version(info, tip)
    live = commit if len(commit) == 40 else (read("commits/" + commit) or {}).get("sha")
    if not isinstance(live, str) or not re.fullmatch(r"[0-9a-f]{40}", live) or not live.startswith(commit):
        raise ValueError("Cannot resolve dev deployment")
    if live == tip:
        return live
    diff = read(f"compare/{live}...{tip}") or {}
    files = diff.get("files")
    if (
        diff.get("status") != "ahead"
        or (diff.get("merge_base_commit") or {}).get("sha") != live
        or not isinstance(files, list)
        or not (0 < len(files) < 300)
        or not all(map(_catalog_change, files))
    ):
        raise ValueError("Wait for dev deployment: cannot prove a catalog-only change")
    return live


def require_version(repo: str | Path, base: str, git_fn: Callable[..., str] | None = None) -> str:
    g = git_fn or run_git
    if local_mode():
        if not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}", base):
            raise ValueError("Invalid target base commit")
        if g(repo, "ls-remote", "--exit-code", "origin", "refs/heads/dev").split() != [base, "refs/heads/dev"]:
            raise ValueError("origin/dev changed during verification")
        return base
    commit = _version(deployment(), base)
    live = g(repo, "rev-parse", "--disambiguate=" + commit)
    if not re.fullmatch(r"[0-9a-f]{40}", live) or not live.startswith(commit):
        raise ValueError("Cannot resolve dev deployment")
    if live != base:
        if g(repo, "--no-replace-objects", "merge-base", live, base) != live:
            raise ValueError("Deployment is not an ancestor of the target")
        changes = g(
            repo,
            "--no-replace-objects",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
            "--no-renames",
            "--name-status",
            "-z",
            live,
            base,
            "--",
        )
        fields = changes.split("\0")
        if fields[-1] or len(fields) < 3 or len(fields) % 2 != 1 or not all(map(_catalog_path, fields[1::2])):
            raise ValueError("Wait for dev deployment: non-catalog changes")
    if g(repo, "ls-remote", "--exit-code", "origin", "refs/heads/dev").split() != [base, "refs/heads/dev"]:
        raise ValueError("origin/dev changed during verification")
    return commit


def qa_versions(repo: str | Path) -> dict[str, Any]:
    if repo_origin(repo).casefold() != DOKI_REPO:
        raise ValueError("Unexpected QA origin")
    ref = "refs/heads/dev"

    def _head() -> str:
        sha, branch = run_git(repo, "ls-remote", "--exit-code", "origin", ref, timeout=20).split()
        if branch != ref:
            raise ValueError("Unexpected QA ref")
        return sha

    tip = _head()
    if local_mode():
        return {"catalog_sha": tip, "deployed_sha": tip, "mode": "local"}
    gh = GitHubClient(DOKI_REPO, cwd=repo)
    live = github_version(deployment(), tip, lambda sub: gh.api(f"repos/{DOKI_REPO}/{sub}"))
    if _head() != tip:
        raise ValueError("origin/dev changed during verification")
    return {"catalog_sha": tip, "deployed_sha": live}


def _iter_specs(suites: Any):
    for suite in suites or ():
        if not isinstance(suite, dict):
            continue
        yield from (suite.get("specs") or ())
        if suite.get("suites"):
            yield from _iter_specs(suite["suites"])


def validate_results(data: dict[str, Any]) -> None:
    stats = data["stats"]
    if (
        data.get("errors") != []
        or stats.get("expected") != len(REQUIRED)
        or any(stats.get(key) != 0 for key in ("unexpected", "flaky", "skipped"))
    ):
        raise ValueError("Online E2E failed, skipped, flaky or incomplete")
    seen: set[tuple[str, str]] = set()
    for spec in _iter_specs(data.get("suites")):
        key = (spec["file"], spec["title"])
        if key not in REQUIRED or key in seen or not spec["ok"] or len(spec["tests"]) != 1:
            raise ValueError("Unexpected or duplicate online E2E case")
        test = spec["tests"][0]
        results = test["results"]
        if (
            test["projectName"] != "chromium"
            or test["expectedStatus"] != "passed"
            or test["status"] != "expected"
            or len(results) != 1
            or results[0]["status"] != "passed"
            or results[0]["retry"] != 0
        ):
            raise ValueError("Online E2E requires first-attempt passes")
        seen.add(key)
    if seen != REQUIRED:
        raise ValueError("Missing mandatory online E2E cases")


_TRANSIENT_E2E_RE = re.compile(
    r"socket disconnected before secure tls|econnreset|econnrefused|etimedout|err_connection_reset|"
    r"err_timed_out|err_ssl_|tls handshake|socket hang up|fetch failed|epipe",
    re.I,
)
_HTTP_STATUS_RE = re.compile(r"\b(?:status|http)\s*[:=]?\s*([45][0-9]{2})\b", re.I)


def _classify_e2e_failure(spec: dict[str, Any]) -> dict[str, str]:
    """Extract only sanitized location + error class from a Playwright spec."""
    location = str(spec.get("file") or "")
    if isinstance(spec.get("line"), int):
        location = f"{location}:{spec['line']}"
    kind = "failed"
    for test in spec.get("tests") or ():
        for res in test.get("results") or ():
            err = res.get("error")
            if not (isinstance(err, dict) and err) and res.get("errors"):
                err = res["errors"][0] if isinstance(res["errors"][0], dict) else {}
            if not isinstance(err, dict):
                err = {}
            msg = str(err.get("message") or "")
            loc = err.get("location") if isinstance(err.get("location"), dict) else None
            if loc and isinstance(loc.get("file"), str) and isinstance(loc.get("line"), int):
                fname = Path(loc["file"]).name
                location = f"{fname}:{loc['line']}"
            if _TRANSIENT_E2E_RE.search(msg):
                kind = "tls_socket_disconnect"
            elif res.get("status") == "timedOut" or "timeout" in msg.lower():
                kind = "timeout"
            else:
                http_m = _HTTP_STATUS_RE.search(msg)
                if http_m:
                    code = int(http_m.group(1))
                    kind = f"http_{code}"
                elif "expect(" in msg:
                    kind = "assertion_failed"
            break
    return {"case": str(spec.get("title") or ""), "location": location, "kind": kind}


def online(repo: Path, base: str, git_fn: Callable[..., str] | None = None) -> dict[str, Any]:
    g = git_fn or run_git
    before = require_version(repo, base, g)
    use_local = local_mode()
    server: dict[str, Any] | None = None
    if use_local:
        import doki_local_server

        server = doki_local_server.ensure(repo, base, holder_pid=os.getpid())
        url = server["origin"]
        host_tag = LOCAL_HOST
        if doki_local_server.probe_deploy_info(server["frontend_port"], base) is None:
            doki_local_server.release(server["lease_id"])
            raise ValueError("Local DokiWorlds server version mismatch before E2E")
    else:
        url = "https://" + HOST
        host_tag = HOST
    try:
        with tempfile.TemporaryDirectory(prefix="otw-online-") as tmp:
            report = Path(tmp) / "report.json"
            raw_no_proxy = os.getenv("NO_PROXY") or os.getenv("no_proxy") or ""
            local_no_proxy = ",".join(dict.fromkeys(
                part.strip() for part in [*raw_no_proxy.split(","), "127.0.0.1", "localhost"]
                if part and part.strip()
            ))
            env = dict(
                os.environ,
                PLAYWRIGHT_BASE_URL=url,
                E2E_BASE_URL=url,
                E2E_EXPECTED_COMMIT=before,
                PLAYWRIGHT_JSON_OUTPUT_FILE=str(report),
                E2E_POSTHOG_ACCEPTANCE="0",
                CI="1",
                NO_PROXY=local_no_proxy,
                no_proxy=local_no_proxy,
            )
            env.pop("E2E_PACK_ID", None)
            titles = "(?:" + "|".join(re.escape(title) for _, title in sorted(REQUIRED)) + ")$"
            cmd = [
                "node",
                "node_modules/@playwright/test/cli.js",
                "test",
                "--config=tests/playwright/playwright.config.deploy.ts",
                "--project=chromium",
                "--workers=1",
                "--retries=0",
                "--reporter=json",
                "--output",
                str(Path(tmp) / "out"),
                "--grep",
                titles,
                *[re.escape(file) + "$" for file in CASES],
            ]
            for attempt in range(2):
                report.unlink(missing_ok=True)
                result = subprocess.run(
                    cmd,
                    cwd=repo / "frontend",
                    env=env,
                    timeout=600,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if not report.is_file():
                    raise ValueError(f"Online E2E report missing (exit {result.returncode})")
                data = json.loads(report.read_text(encoding="utf-8"))
                failed_specs = [
                    spec
                    for spec in _iter_specs(data.get("suites"))
                    if not spec["ok"] and (spec["file"], spec["title"]) in REQUIRED
                ]
                if not result.returncode and not failed_specs:
                    validate_results(data)
                    break
                details = [_classify_e2e_failure(spec) for spec in failed_specs]
                top_errors = [
                    "tls_socket_disconnect"
                    for e in (data.get("errors") or ())
                    if isinstance(e, dict) and _TRANSIENT_E2E_RE.search(str(e.get("message") or ""))
                ]
                if attempt == 0 and (
                    (details and all(d["kind"] == "tls_socket_disconnect" for d in details))
                    or (not details and top_errors)
                ):
                    time.sleep(2.0)
                    continue
                failed = [spec["title"] for spec in failed_specs]
                raise ValueError(f"Online E2E exit {result.returncode}, failed cases: {failed}, diagnostics: {details}")
        if use_local and server is not None:
            import doki_local_server

            if doki_local_server.probe_deploy_info(server["frontend_port"], base) is None:
                raise ValueError("Local DokiWorlds server version mismatch after E2E")
        after = require_version(repo, base, g)
        if after != before:
            raise ValueError("Deployment changed during online E2E")
        return {"host": host_tag, "base": base, "version": before, "suite": SUITE_ID, "passed": len(REQUIRED)}
    finally:
        if server is not None:
            import doki_local_server

            doki_local_server.release(server["lease_id"])


def verify_receipt(repo: Path, base: str, proof: Any, git_fn: Callable[..., str] | None = None) -> None:
    g = git_fn or run_git
    expected_host = LOCAL_HOST if local_mode() else HOST
    if not isinstance(proof, dict) or proof != {
        "host": expected_host,
        "base": base,
        "version": proof.get("version"),
        "suite": SUITE_ID,
        "passed": len(REQUIRED),
    }:
        raise ValueError("Missing mandatory online E2E evidence")
    if proof["version"] != require_version(repo, base, g):
        raise ValueError("Stale online E2E evidence")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify current DokiWorlds dev deployment alignment.")
    parser.add_argument("--qa-repo", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(qa_versions(args.qa_repo), ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, AttributeError, subprocess.SubprocessError):
        parser.exit(1, "Cannot verify current dev deployment. Wait for deployment.\n")


if __name__ == "__main__":
    raise SystemExit(main())
