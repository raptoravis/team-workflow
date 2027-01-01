"""Run DokiWorlds mobile Discover round trips in disposable verify-dokiworlds stacks."""
import argparse
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch


class HostBusy(RuntimeError):
    """No stack was launched. Keep assertions and timeouts and retry after cooling."""


def host_pressure():
    cores = os.cpu_count()
    try:
        load = os.getloadavg()[0]
    except (AttributeError, OSError):
        return dict(state="unknown", reason="load_unavailable")
    if not cores or not isinstance(load, (int, float)) or not math.isfinite(load) or load < 0:
        return dict(state="unknown", reason="load_unavailable")
    return dict(state="busy" if load >= 2 * cores else "ready", cpu_count=cores,
                load_1m=round(load, 2), limit=2 * cores)


def check_host(evidence):
    pressure = host_pressure()
    (evidence / "host.json").write_text(json.dumps(pressure, indent=2), encoding="utf8")
    if pressure["state"] == "busy":
        (evidence / "failure.json").write_text(json.dumps(dict(
            passed=False, outcome="retry", reason="host_overloaded", launched=False,
            next_step="Cool down and rerun the complete matrix with unchanged assertions and timeouts."),
            indent=2), encoding="utf8")
        raise HostBusy("host_overloaded: cool down before launching Discover verification")


def seed_guest_catalog(app, reference):
    # Same publication contract as backend/tests/test_launch_promo.py. No OSS writes.
    from app.storage import Pack, PackVersion

    original = reference["packId"]
    if (original != "fourteenth_floor" or reference["manifest"].get("actionRulesVersion") != 3
            or "第" not in reference["manifest"]["presentation"]["campaign_title"]):
        raise RuntimeError("Discover fixture preflight: fourteenth_floor source identity/V3/title drift")
    fixtures = {"format": "doki-discover-fixtures-v1", "sourcePackId": original, "query": "第",
                "scope": "Disposable V3 clones of the original story; not product publications or DEV visibility.",
                "items": []}
    with app.state.sessions.begin() as db:
        for i in range(19):
            pid = original if i == 8 else f"{'floor' if i < 8 else 'room'}_{i:02d}"
            pack = deepcopy(reference)
            pack["packId"] = pack["manifest"]["pack_id"] = pid
            version = pack["_packVersionId"] = "ver_" + pid
            presentation = pack["manifest"]["presentation"]
            if pid != original:
                presentation["campaign_title"] = f"第十四层 · 验收克隆 {i}"
            fixtures["items"].append({"packId": pid, "cloneOf": original if pid != original else None,
                                      "title": presentation["campaign_title"], "releaseId": version,
                                      "contentHash": pack["contentHash"], "contentVersion": pack["contentVersion"]})
            db.add(Pack(id=pid, title=presentation["campaign_title"], visibility="public",
                        current_version_id=version))
            db.flush()
            db.add(PackVersion(id=version, pack_id=pid, status="published", content_version=pack["contentVersion"],
                               content_hash=pack["contentHash"], release_hash=pid,
                               metadata_json=json.dumps({"actionRulesVersion": 3}),
                               source_object_key="src", compiled_object_key="compiled", manifest_object_key="manifest"))
            app.state.content_repository.remember_version(
                version, json.dumps(pack).encode(), json.dumps({"packId": pid, "assets": {}}).encode())
    return fixtures


def serve(runner, evidence):
    # Run the repository's own zero-dotenv bootstrap, then seed before uvicorn starts.
    ctx = runpy.run_path(str(runner))
    db = runner.parent / "verify.db"
    if (ctx["DB_PATH"] != db or os.environ.get("DATABASE_URL") != "sqlite:///" + db.as_posix()
            or os.environ.get("APP_ENV") != "local"):
        raise RuntimeError("Expected the disposable verify database")
    fixtures = seed_guest_catalog(ctx["app"], json.loads(
        (ctx["PACKS_DIR"] / "fourteenth_floor.pack.json").read_text("utf8")))
    (evidence / "fixtures.json").write_text(json.dumps(fixtures, ensure_ascii=False, indent=2), encoding="utf8")
    ctx["uvicorn"].run(ctx["app"], host="127.0.0.1", port=ctx["PORT"], log_level="info")


def config_preflight(evidence, managed):
    reports = [json.loads(path.read_text("utf8")) for path in evidence.glob("config-*.json")]
    if not reports:
        raise RuntimeError("Discover config preflight: Next loader override did not run; inspect frontend.log")
    for report in reports:
        if not report.get("passed"):
            raise RuntimeError(report.get("error", "Discover config preflight failed"))
        env = report["effective"]["env"]
        if (env.get("NEXT_PUBLIC_PHONE_WORKS_ONLY") != "0" or env.get("NEXT_PUBLIC_DISCOVER_RELEASES") != "0"
                or env.get("NEXT_PUBLIC_INTERNAL_WORLDS") != ("1" if managed else "0")):
            raise RuntimeError("Discover config preflight: effective flags disagree with the requested V3 scenario")
    if not (evidence / "fixtures.json").is_file():
        raise RuntimeError("Discover fixture preflight: backend did not publish seed evidence; inspect backend.log")
    return reports


def run_mode(stack, repo, evidence, managed):
    import qa_project
    frontend = repo / qa_project.layout(repo)["frontend"]
    evidence.mkdir()
    check_host(evidence)
    spawn = stack._spawn_background
    with tempfile.TemporaryDirectory(prefix="doki-discover-", dir=evidence.parent) as folder:
        state = Path(folder)

        def launch_child(command, **kwargs):
            if kwargs["log_path"] == state / "backend.log":
                if Path(command[-1]) != state / "backend_runner.py":
                    raise RuntimeError("Unexpected verify backend runner")
                command = [*command[:-1], str(Path(__file__).resolve()), "--serve", command[-1], str(evidence)]
            elif kwargs["log_path"] == state / "frontend.log":
                env = kwargs["env"] = dict(kwargs["env"])
                env["NODE_PATH"] = str(frontend / "node_modules")
                env["DOKI_BUILD_TARGET"] = "dev" if managed else "test"
                env["DOKI_DISCOVER_VERIFY_MODE"] = "managed" if managed else "unmanaged"
                env["DOKI_DISCOVER_VERIFY_FRONTEND"] = str(frontend)
                env["DOKI_DISCOVER_VERIFY_EVIDENCE"] = str(evidence)
                preload = Path(__file__).with_name("doki_discover_preload.mjs").resolve().as_uri()
                env["NODE_OPTIONS"] = env.get("NODE_OPTIONS", "") + f' --import="{preload}"'
            return spawn(command, **kwargs)

        try:
            with patch.object(stack, "_spawn_background", launch_child):
                result = stack.run_launch(repo_dir=repo, state_dir=state, frontend_port=None, backend_port=None,
                                          install_deps=False, timeout=180)
            (evidence / "doctor.json").write_text(json.dumps(result["doctor"], indent=2), encoding="utf8")
            if not result["doctor"]["healthy"]:
                raise RuntimeError("Unhealthy verification stack")
            config_preflight(evidence, managed)
            subprocess.run(["node", str(Path(__file__).with_suffix(".mjs")), result["stack"]["frontend_url"],
                            str(evidence), "managed" if managed else "unmanaged"], cwd=frontend,
                           check=True, timeout=300)
        except Exception as error:
            failures = [json.loads(path.read_text("utf8")) for path in evidence.glob("config-*.json")]
            diagnostic = next((item.get("error") for item in failures if not item.get("passed")), None)
            (evidence / "failure.json").write_text(json.dumps({
                "passed": False, "mode": "managed" if managed else "unmanaged",
                "error": diagnostic or str(error)}, indent=2), encoding="utf8")
            if diagnostic:
                raise RuntimeError(diagnostic) from error
            raise
        finally:
            summary = stack.run_cleanup(repo_dir=repo, state_dir=state, evidence_dir=evidence)
            if not all(summary[k] for k in ("state_dir_removed", "ports_released", "next_cache_removed")):
                raise RuntimeError("Verification cleanup incomplete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True, help="New directory outside the candidate tree")
    args = parser.parse_args()
    repo = Path.cwd().resolve()
    root = args.evidence_dir.resolve()
    if root.is_relative_to(repo):
        parser.error("Evidence must stay outside the repository")
    sys.path.insert(0, str(repo / ".mtw/verify/scripts"))
    import verify_stack

    root.mkdir(parents=True, exist_ok=False)
    for mode in ("unmanaged", "managed"):
        run_mode(verify_stack, repo, root / mode, mode == "managed")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--serve":
        serve(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        try:
            main()
        except HostBusy:
            print(json.dumps(dict(passed=False, outcome="retry", reason="host_overloaded")))
            raise SystemExit(75)
