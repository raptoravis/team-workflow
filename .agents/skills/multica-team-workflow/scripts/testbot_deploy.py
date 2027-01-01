"""DokiWorlds dev deployment checks for Dispatch, QA and Testbot."""
import argparse
import hashlib
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

import project_policy as policy
from runtime_bundle import installed_home


DOKI = "github.com/raptoravis/dokiworlds"
HOST = policy.APPROVED_HOSTS["dev"]
LOCAL_HOST = "127.0.0.1"


def local_mode(spec=None):
    default = (spec or {}).get("default_mode", "local")
    return os.environ.get("MTW_DOKI_DEPLOY_TARGET", default).strip().lower() != "remote"


def deploy_spec(repo, base, remote=None):
    return policy.deployment(policy.revision(repo, base, policy.DEPLOY, remote=remote))


CASES = {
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
SUITE_ID = hashlib.sha256(json.dumps(sorted(REQUIRED)).encode()).hexdigest()


def is_dev(repo):
    """Only called for DOKI. Never let a caller select the deployed host."""
    home = installed_home(__file__)
    if home is None:
        return True  # Source CLI must also require the dev proof for DokiWorlds.
    state = json.loads((home / "native.json").read_text(encoding="utf-8-sig"))
    nodes = [n for n in state["agents"] if n.get("role") in ("Testcasebot", "Testbot")]
    if (state.get("repository") != DOKI or not state.get("branch") or len(nodes) != 1
            or Path(nodes[0]["working_directory"]).resolve() != repo.resolve()):
        raise ValueError("Testbot installation or worktree mismatch")
    return state["branch"] == "dev"


def deployment(spec=None):
    endpoint = policy.environment(spec or policy.deployment())
    last_exc = None
    for attempt in range(2):
        if attempt > 0:
            time.sleep(1.0)
        conn = HTTPSConnection(endpoint["host"], timeout=12)
        try:
            conn.request("GET", endpoint["path"], headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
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


def _version(info, tip):
    commit = info.get("commit") if isinstance(info, dict) else None
    if (not isinstance(tip, str) or not re.fullmatch("[0-9a-f]{40}", tip)
            or not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{12,40}", commit)
            or info.get("branch") != "dev" or info.get("available", True) is not True):
        raise ValueError("Invalid dev deployment or target")
    return commit


def _catalog_path(path):
    return (isinstance(path, str) and path.startswith(".mtw/features/")
            and all(part not in ("", ".", "..") for part in path.split("/")))


def _catalog_change(row):
    if not isinstance(row, dict) or not _catalog_path(row.get("filename")):
        return False
    if row.get("status") not in ("added", "removed", "modified", "renamed", "changed", "copied"):
        return False
    if row["status"] == "renamed" or "previous_filename" in row:
        return _catalog_path(row.get("previous_filename"))
    return True


def github_version(info, tip, read):
    """Read-only QA may not fetch. Compare immutable SHAs, including both sides of renames."""
    commit = _version(info, tip)
    live = commit if len(commit) == 40 else read("commits/" + commit).get("sha")
    if not isinstance(live, str) or not re.fullmatch("[0-9a-f]{40}", live) or not live.startswith(commit):
        raise ValueError("Cannot resolve dev deployment")
    if live == tip:
        return live
    diff = read(f"compare/{live}...{tip}")
    files = diff.get("files")
    # GitHub caps comparison results at 300 files. A partial list cannot prove equivalence.
    if (diff.get("status") != "ahead" or diff.get("merge_base_commit", {}).get("sha") != live
            or not isinstance(files, list) or not 0 < len(files) < 300 or not all(map(_catalog_change, files))):
        raise ValueError("Wait for dev deployment: cannot prove a catalog-only change")
    return live


def require_version(repo, base, git):
    spec = deploy_spec(repo, base)
    ref = "refs/heads/" + spec["target"]
    if local_mode(spec):
        if not isinstance(base, str) or not re.fullmatch("[0-9a-f]{40}", base):
            raise ValueError("Invalid target base commit")
        if git(repo, "ls-remote", "--exit-code", "origin", ref).split() != [base, ref]:
            raise ValueError("origin/dev changed during verification")
        return base
    commit = _version(deployment(spec), base)
    live = git(repo, "rev-parse", "--disambiguate=" + commit)
    if not re.fullmatch("[0-9a-f]{40}", live) or not live.startswith(commit):
        raise ValueError("Cannot resolve dev deployment")
    if live != base:
        if git(repo, "--no-replace-objects", "merge-base", live, base) != live:
            raise ValueError("Deployment is not an ancestor of the target")
        # Include status so git wrappers stripping whitespace cannot change a leading filename.
        changes = git(repo, "--no-replace-objects", "diff", "--no-ext-diff", "--no-textconv",
                      "--ignore-submodules=none", "--no-renames", "--name-status", "-z", live, base, "--")
        fields = changes.split("\0")
        if (fields[-1] or len(fields) < 3 or len(fields) % 2 != 1
                or not all(map(_catalog_path, fields[1::2]))):
            raise ValueError("Wait for dev deployment: non-catalog changes")
    if git(repo, "ls-remote", "--exit-code", "origin", ref).split() != [base, ref]:
        raise ValueError("origin/dev changed during verification")
    return commit


def qa_versions(repo):
    from general_delivery import github
    from setup_workflow import git, repository_id

    if repository_id(repo) != DOKI:
        raise ValueError("Unexpected QA origin")
    ref = "refs/heads/" + policy.deployment()["target"]

    def head():
        sha, branch = git(repo, "ls-remote", "--exit-code", "origin", ref, timeout=20).split()
        if branch != ref:
            raise ValueError("Unexpected QA ref")
        return sha

    def remote(path):
        return github({"repository": DOKI}, path)

    tip = head()
    spec = deploy_spec(repo, tip, remote=remote)
    if local_mode(spec):
        return dict(catalog_sha=tip, deployed_sha=tip, mode="local")
    live = github_version(deployment(spec), tip, remote)
    if head() != tip:
        raise ValueError("origin/dev changed during verification")
    return dict(catalog_sha=tip, deployed_sha=live)


def _iter_specs(suites):
    for suite in suites or ():
        if not isinstance(suite, dict):
            continue
        yield from (suite.get("specs") or ())
        if suite.get("suites"):
            yield from _iter_specs(suite["suites"])


def validate_results(data, required=REQUIRED, project="chromium"):
    stats = data["stats"]
    if (data.get("errors") != [] or stats.get("expected") != len(required)
            or any(stats.get(key) != 0 for key in ("unexpected", "flaky", "skipped"))):
        raise ValueError("Online E2E failed, skipped, flaky or incomplete")
    seen = set()
    for spec in _iter_specs(data.get("suites")):
        key = (spec["file"], spec["title"])
        if key not in required or key in seen or not spec["ok"] or len(spec["tests"]) != 1:
            raise ValueError("Unexpected or duplicate online E2E case")
        test = spec["tests"][0]
        results = test["results"]
        if (test["projectName"] != project or test["expectedStatus"] != "passed"
                or test["status"] != "expected" or len(results) != 1
                or results[0]["status"] != "passed" or results[0]["retry"] != 0):
            raise ValueError("Online E2E requires first-attempt passes")
        seen.add(key)
    if seen != required:
        raise ValueError("Missing mandatory online E2E cases")


_TRANSIENT_E2E_RE = re.compile(
    r"socket disconnected before secure tls|econnreset|econnrefused|etimedout|err_connection_reset|"
    r"err_timed_out|err_ssl_|tls handshake|socket hang up|fetch failed|epipe",
    re.I,
)
_HTTP_STATUS_RE = re.compile(r"\b(?:status|http)\s*[:=]?\s*([45][0-9]{2})\b", re.I)


def _classify_e2e_failure(spec):
    """Extract only sanitized location + error class from a Playwright spec. Never emit raw values."""
    location = spec.get("file") or ""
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
    return dict(case=spec.get("title", ""), location=location, kind=kind)


def online_policy(repo, base):
    doc = policy.revision(repo, base, policy.GATES)
    if doc is None:
        return "frontend", "tests/playwright/playwright.config.deploy.ts", "chromium", REQUIRED, SUITE_ID
    cfg = doc.get("online")
    if (doc.get("format") != "mtw-gates-v1" or not isinstance(cfg, dict)
            or not policy.component(doc.get("frontend"))
            or not policy.playwright_config(cfg.get("config")) or cfg.get("project") != "chromium"
            or not isinstance(cfg.get("cases"), dict)):
        raise ValueError("Invalid online gates")
    required = set()
    for file, titles in cfg["cases"].items():
        if (not policy.spec_name(file) or not policy.titles(titles)):
            raise ValueError("Invalid online spec")
        required.update((file, title) for title in titles)
    if not REQUIRED <= required or len(required) > 128:
        raise ValueError("Missing mandatory online test")
    return doc["frontend"], cfg["config"], cfg["project"], required, policy.digest(doc)


def online(repo, base, git):
    before = require_version(repo, base, git)
    spec = deploy_spec(repo, base)
    endpoint = policy.environment(spec)
    use_local = local_mode(spec)
    frontend, config, project, required, suite_id = online_policy(repo, base)
    server = None
    if use_local:
        import doki_local_server
        server = doki_local_server.ensure(repo, base, holder_pid=os.getpid())
        url = server["origin"]
        host_tag = LOCAL_HOST
        if doki_local_server.probe_deploy_info(server["frontend_port"], base, path=server.get("deploy_path", "/api/deploy-info")) is None:
            doki_local_server.release(server["lease_id"])
            raise ValueError("Local DokiWorlds server version mismatch before E2E")
    else:
        host_tag = endpoint["host"]
        url = "https://" + host_tag
    try:
        with tempfile.TemporaryDirectory(prefix="mtw-online-") as tmp:
            report = Path(tmp) / "report.json"
            raw_no_proxy = os.getenv("NO_PROXY") or os.getenv("no_proxy") or ""
            local_no_proxy = ",".join(dict.fromkeys(
                part.strip() for part in [*raw_no_proxy.split(","), "127.0.0.1", "localhost"]
                if part and part.strip()
            ))
            env = dict(os.environ, PLAYWRIGHT_BASE_URL=url, E2E_BASE_URL=url, E2E_EXPECTED_COMMIT=before,
                       PLAYWRIGHT_JSON_OUTPUT_FILE=str(report), E2E_POSTHOG_ACCEPTANCE="0", CI="1",
                       NO_PROXY=local_no_proxy, no_proxy=local_no_proxy)
            env.pop("E2E_PACK_ID", None)
            titles = "(?:" + "|".join(re.escape(title) for _, title in sorted(required)) + ")$"
            cmd = ["node", "node_modules/@playwright/test/cli.js", "test",
                   "--config=" + config, "--project=" + project,
                   "--workers=1", "--retries=0", "--reporter=json", "--output", str(Path(tmp) / "out"),
                   "--grep", titles, *[re.escape(file) + "$" for file in sorted({f for f, _ in required})]]
            # Raw traces and assertion messages may contain session data. Emit only sanitized case summaries.
            for attempt in range(2):
                report.unlink(missing_ok=True)
                result = subprocess.run(cmd, cwd=policy.directory(repo, frontend), env=env, timeout=600,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if not report.is_file():
                    raise ValueError(f"Online E2E report missing (exit {result.returncode})")
                data = json.loads(report.read_text(encoding="utf8"))
                failed_specs = [spec for spec in _iter_specs(data.get("suites"))
                                if not spec["ok"] and (spec["file"], spec["title"]) in required]
                if not result.returncode and not failed_specs:
                    validate_results(data, required, project)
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
            if doki_local_server.probe_deploy_info(server["frontend_port"], base, path=server.get("deploy_path", "/api/deploy-info")) is None:
                raise ValueError("Local DokiWorlds server version mismatch after E2E")
        after = require_version(repo, base, git)
        if after != before:
            raise ValueError("Deployment changed during online E2E")
        return dict(host=host_tag, base=base, version=before, suite=suite_id, passed=len(required))
    finally:
        if server is not None:
            import doki_local_server
            doki_local_server.release(server["lease_id"])


def verify_receipt(repo, base, proof, git):
    spec = deploy_spec(repo, base)
    expected_host = LOCAL_HOST if local_mode(spec) else policy.environment(spec)["host"]
    _, _, _, required, suite_id = online_policy(repo, base)
    if not isinstance(proof, dict) or proof != dict(
            host=expected_host, base=base, version=proof.get("version"), suite=suite_id, passed=len(required)):
        raise ValueError("Missing mandatory online E2E evidence")
    if proof["version"] != require_version(repo, base, git):
        raise ValueError("Stale online E2E evidence")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--qa-repo", required=True, type=Path)
    try:
        print(json.dumps(qa_versions(parser.parse_args().qa_repo)))
    except (OSError, ValueError, RuntimeError, AttributeError, subprocess.SubprocessError):
        parser.exit(1, "Cannot verify current dev deployment. Wait for deployment.\n")
