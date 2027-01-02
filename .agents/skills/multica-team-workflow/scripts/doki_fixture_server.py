"""SHA-pinned, zero-dotenv QA fixture stack with two independent backend workers."""
import argparse
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.request

import doki_local_server as local
import qa_setup
import qa_project
from isolated_qa import extract_paths, extraction_layout


HERE = Path(__file__).resolve().parent


def prepare_assets(snapshot):
    """Materialize bundled QA artwork in this disposable public tree, never mock image responses."""
    layout = qa_project.layout(snapshot)
    public = (Path(snapshot) / layout["frontend"] / "public").resolve()
    source = Path(snapshot) / layout["backend"] / "tests/fixtures/content/greystone.pack.json"
    if not source.is_file():
        raise ValueError("Missing fixture asset catalog")
    urls = set()

    def visit(value):
        if isinstance(value, str) and value.startswith("/assets/"):
            if Path(value).suffix.lower() in (".png", ".jpeg", ".jpg", ".webp"):
                urls.add(value)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(json.loads(source.read_text(encoding="utf-8")))
    placeholders = public / "assets/creator-placeholders"
    created = []
    for url in sorted(urls):
        target = (public / url.lstrip("/")).resolve()
        if not target.is_relative_to(public):
            raise ValueError("Fixture asset escaped public directory")
        if target.is_file():
            continue
        stem = Path(url).stem
        candidates = [placeholders / (stem + suffix) for suffix in (".png", ".jpeg", ".jpg")]
        if stem.startswith("elin-"):
            candidates.insert(0, placeholders / "greystone-elin.png")
        if stem.startswith("lyra-"):
            candidates.insert(0, placeholders / "lyra.png")
        candidates.append(placeholders / "greystone-cover.jpeg")
        asset = next((p for p in candidates if p.is_file()), None)
        if asset is None:
            raise ValueError("Bundled QA artwork unavailable")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(asset, target)
        created.append(url)
    return dict(urls=sorted(urls), created=created)


def load_verify(repo):
    spec = importlib.util.spec_from_file_location("fixture_verify", repo / ".mtw/verify/scripts/verify_stack.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def root_for(sha):
    if not local.SHA_RE.fullmatch(sha):
        raise ValueError("Invalid fixture SHA")
    fixture_version = hashlib.sha256(sha.encode("ascii"))
    for name in ("doki_fixture_server.py", "doki_fixture_app.py", "doki_travel_fixture.py"):
        fixture_version.update((HERE / name).read_bytes())
    # Keep generated asset paths below Windows' legacy path limit.
    return local.server_root() / "prepared-qa-v3" / fixture_version.hexdigest()[:24]


def get(url):
    with urllib.request.urlopen(url, timeout=8) as response:
        return json.load(response)


def healthy(state):
    if state.get("stop") or state.get("error") or state.get("status") == "starting":
        return False
    try:
        seen = []
        for key in ("backend_a", "backend_b"):
            meta = get(state[key] + "/api/_verify/meta")
            if meta.get("head_sha") != state["sha"] or meta.get("run_id") != state["run_id"]:
                return False
            seen.append(meta["pid"])
        return len(set(seen)) == 2 and get(state["origin"] + state["health"]).get("ok") is True
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return False


def ensure(repo, sha):
    root = root_for(sha)
    root.mkdir(parents=True, exist_ok=True)
    marker = root / "fixture.json"
    with local._prepare_lock(root):
        snapshot = root / "snapshot"
        if marker.is_file():
            state = json.loads(marker.read_text())
            if state.get("sha") == sha and snapshot.is_dir() and healthy(state):
                prepare_assets(snapshot)
                state["last_used"] = time.time()
                local.save(marker, state)
                return state
            if any(local._pid_alive(state.get(k)) for k in ("supervisor_pid", "backend_pid_a", "backend_pid_b", "frontend_pid")):
                raise ValueError("Existing fixture process needs its recorded cleanup before restart")
        if not snapshot.exists():
            cfg, paths = extraction_layout(repo, sha)
            paths.extend(cfg[k] for k in ("backend", "frontend", "packages", "scripts"))
            extract_paths(repo, snapshot, sha, [*paths, ".mtw/verify", qa_setup.PATH, qa_project.SERVER])
        prepare_assets(snapshot)
        # Reuse locked dependencies; source and all runtime writes stay in the disposable snapshot.
        local._ensure_backend_venv(root, snapshot, repo)
        local._ensure_frontend_modules(root, snapshot, repo)
        root.joinpath("logs").mkdir(exist_ok=True)
        local.save(marker, dict(sha=sha, status="starting", last_used=time.time()))
        command = [sys.executable, str(Path(__file__).resolve()), "_supervise", "--repo", str(repo), "--sha", sha]
        with (root / "logs/supervisor.log").open("ab") as log:
            options = dict(cwd=root, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                           creationflags=local._detached_flags(breakaway=True),
                           start_new_session=os.name != "nt", close_fds=True)
            try:
                supervisor = subprocess.Popen(command, **options)
            except PermissionError:
                if os.name != "nt":
                    raise
                options["creationflags"] = local._detached_flags(breakaway=False)
                supervisor = subprocess.Popen(command, **options)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            if marker.is_file():
                state = json.loads(marker.read_text())
                if state.get("error"):
                    raise ValueError(state["error"])
                if state.get("sha") == sha and healthy(state) and supervisor.poll() is None:
                    return state
            if supervisor.poll() is not None:
                raise ValueError("Fixture supervisor exited before readiness; inspect its private log")
            time.sleep(2)
        raise ValueError("Fixture stack readiness timed out; inspect its owned logs")


def supervise(repo, sha):
    root = root_for(sha)
    snapshot = root / "snapshot"
    verify = load_verify(snapshot)
    # The parent already prepared dependencies. Recheck the lock before use
    # without repeating a failed installer when a matching checkout was used.
    python = local._ensure_backend_venv(root, snapshot, repo, reuse_only=True)
    ports = []
    spec = qa_project.server(snapshot)
    layout = qa_project.layout(snapshot)
    for start in spec["fixture_start_ports"]:
        ports.append(verify._pick_free_port(start, exclude=set(ports)))
    a, b, front = ports
    state = dict(health=spec["health"], deploy=spec["deploy"],
                 frontend_package=str(snapshot / layout["frontend"] / layout["frontend_manifest"]),
                 sha=sha, run_id="fixture-" + sha[:12], root=str(root), repo=str(repo),
                 origin=f"http://127.0.0.1:{front}", backend_a=f"http://127.0.0.1:{a}",
                 backend_b=f"http://127.0.0.1:{b}", supervisor_pid=os.getpid(), last_used=time.time())
    processes = []
    env = local._clean_tool_env()
    try:
        for name, port in (("A", a), ("B", b)):
            runner = root / ("worker_" + name + ".py")
            verify._write_backend_runner(runner, repo_dir=snapshot, state_dir=root, port=port,
                                         run_id=state["run_id"], head_sha=sha)
            code = runner.read_text(encoding="utf-8")
            injection = (f"sys.path.insert(0, {str(HERE)!r})\nimport doki_fixture_app as fixture\n"
                         f"fixture_objects = fixture.prepare({str(root)!r}, PACKS_DIR)\n")
            code = code.replace('app = create_app(os.environ["DATABASE_URL"], httpx.MockTransport(_mock_llm))',
                                injection + 'app = create_app(os.environ["DATABASE_URL"], httpx.MockTransport(_mock_llm))')
            code = code.replace('if __name__ == "__main__":',
                                f'fixture.install(app, {str(root)!r}, {name!r}, _issue_disposable_user, fixture_objects)\n\nif __name__ == "__main__":')
            runner.write_text(code, encoding="utf-8")
            proc = verify._spawn_background([str(python), "-B", "-X", "utf8", str(runner)],
                                            cwd=snapshot / layout["backend"], env=env,
                                            log_path=root / ("logs/backend_" + name + ".log"))
            processes.append(proc)
            state["backend_pid_" + name.lower()] = proc.pid
            deadline = time.monotonic() + 80
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise ValueError("Fixture worker " + name + " exited; inspect its private log")
                try:
                    if get(f"http://127.0.0.1:{port}" + spec["health"]).get("ok"):
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(1)  # HTTP 200 with ok=false still needs a bounded polling interval.
            else:
                raise ValueError("Fixture backend startup timeout")
        preload = root / "next_preload.cjs"
        verify._write_next_preload(preload, frontend_dir=snapshot / layout["frontend"], state_dir=root)
        fe_env = dict(env, NODE_ENV="development", BACKEND_URL=state["backend_a"], E2E_PREVIEW="1",
                      E2E_DIST_DIR=".next-fixture", NEXT_TELEMETRY_DISABLED="1", NO_COLOR="1",
                      NODE_OPTIONS=f'--require="{preload.as_posix()}"')
        proc = verify._spawn_background(qa_project.command(spec["frontend"], front),
                                        cwd=snapshot / layout["frontend"], env=fe_env, log_path=root / "logs/frontend.log")
        processes.append(proc)
        state["frontend_pid"] = proc.pid
        local.save(root / "fixture.json", state)
        while all(p.poll() is None for p in processes):
            recorded = json.loads((root / "fixture.json").read_text())
            if time.time() - recorded["last_used"] > 14400 or recorded.get("stop"):
                break
            time.sleep(3)
    except Exception as error:
        state["error"] = str(error)
        local.save(root / "fixture.json", state)
    finally:
        for proc in reversed(processes):
            verify._terminate_pid_tree(proc.pid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("ensure", "status", "_supervise"))
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    if args.action == "ensure":
        repo = args.repo.resolve()
        profile = qa_project.accounts(qa_project.policy.revision(repo, args.sha, qa_project.policy.ACCOUNTS))
        if not profile and not qa_project.policy.adapter(repo, args.sha, *qa_project.policy.LIVE_DOKI).get("legacy"):
            raise ValueError("Missing QA account profile")
        # Return only pool/locale settings, never the login fields.
        public = {k: profile[k] for k in ("slots", "locale", "wait_ms", "poll_ms", "email")} if profile else None
        from isolated_qa import case_plan
        plan = case_plan(repo, args.sha)
        locales = (plan or {}).get("routing", {}).get("save_locales", ["en", "zh-TW"])
        print(json.dumps(dict(ensure(repo, args.sha), accounts=public, save_locales=locales)))
    elif args.action == "_supervise":
        supervise(args.repo.resolve(), args.sha)
    else:
        marker = root_for(args.sha) / "fixture.json"
        state = json.loads(marker.read_text()) if marker.is_file() else {}
        print(json.dumps(dict(state, healthy=bool(state) and healthy(state))))


if __name__ == "__main__":
    main()
