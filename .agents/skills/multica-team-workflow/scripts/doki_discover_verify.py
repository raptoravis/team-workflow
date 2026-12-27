"""Run DokiWorlds mobile Discover round trips in disposable verify-dokiworlds stacks."""
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch


def seed_guest_catalog(app, reference):
    # Same publication contract as backend/tests/test_launch_promo.py. No OSS writes.
    from app.storage import Pack, PackVersion

    original = reference["packId"]
    with app.state.sessions.begin() as db:
        for i in range(19):
            pid = original if i == 8 else f"{'floor' if i < 8 else 'room'}_{i:02d}"
            pack = json.loads(json.dumps(reference).replace(original, pid))
            version = pack["_packVersionId"] = "ver_" + pid
            presentation = pack["manifest"]["presentation"]
            presentation["campaign_tagline"] = f"你的故事 {i}"
            if pid != original:
                presentation["campaign_title"] = f"房间 {i}"
            db.add(Pack(id=pid, title=presentation["campaign_title"], visibility="public",
                        current_version_id=version))
            db.flush()
            db.add(PackVersion(id=version, pack_id=pid, status="published", content_version=pack["contentVersion"],
                               content_hash=pack["contentHash"], release_hash=pid,
                               metadata_json=json.dumps({"actionRulesVersion": 3}),
                               source_object_key="src", compiled_object_key="compiled", manifest_object_key="manifest"))
            app.state.content_repository.remember_version(
                version, json.dumps(pack).encode(), json.dumps({"packId": pid, "assets": {}}).encode())


def serve(runner):
    # Run the repository's own zero-dotenv bootstrap, then seed before uvicorn starts.
    ctx = runpy.run_path(str(runner))
    db = runner.parent / "verify.db"
    if (ctx["DB_PATH"] != db or os.environ.get("DATABASE_URL") != "sqlite:///" + db.as_posix()
            or os.environ.get("APP_ENV") != "local"):
        raise RuntimeError("Expected the disposable verify database")
    seed_guest_catalog(ctx["app"], json.loads((ctx["PACKS_DIR"] / "fourteenth_floor.pack.json").read_text("utf8")))
    ctx["uvicorn"].run(ctx["app"], host="127.0.0.1", port=ctx["PORT"], log_level="info")


def run_mode(stack, repo, evidence, managed):
    evidence.mkdir()
    spawn = stack._spawn_background
    with tempfile.TemporaryDirectory(prefix="doki-discover-", dir=evidence.parent) as folder:
        state = Path(folder)

        def launch_child(command, **kwargs):
            if kwargs["log_path"] == state / "backend.log":
                if Path(command[-1]) != state / "backend_runner.py":
                    raise RuntimeError("Unexpected verify backend runner")
                command = [*command[:-1], str(Path(__file__).resolve()), "--serve", command[-1]]
            elif kwargs["log_path"] == state / "frontend.log":
                env = kwargs["env"]
                env["NODE_PATH"] = str(repo / "frontend/node_modules")
                env["DOKI_BUILD_TARGET"] = "dev" if managed else "test"
            return spawn(command, **kwargs)

        try:
            with patch.object(stack, "_spawn_background", launch_child):
                result = stack.run_launch(repo_dir=repo, state_dir=state, frontend_port=None, backend_port=None,
                                          install_deps=False, timeout=180)
            (evidence / "doctor.json").write_text(json.dumps(result["doctor"], indent=2), encoding="utf8")
            if not result["doctor"]["healthy"]:
                raise RuntimeError("Unhealthy verification stack")
            subprocess.run(["node", str(Path(__file__).with_suffix(".mjs")), result["stack"]["frontend_url"],
                            str(evidence), "managed" if managed else "unmanaged"], cwd=repo / "frontend",
                           check=True, timeout=300)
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
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve(Path(sys.argv[2]))
    else:
        main()
