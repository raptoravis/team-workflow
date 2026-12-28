"""Disposable Next/FastAPI/CLI integration. Synthetic identity and in-memory object storage only."""
from contextlib import redirect_stdout
from hashlib import sha256
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import socket
import secrets
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import isolated_qa as qa


def seed(client, app):
    from tests.test_authoring_cli import (
        _grant_v2_membership, _login, _make_png, _make_yaml_zip, _with_cover,
    )
    session, owner = _login(client, app, "mtw-isolated-loopback@e2e.dokiworlds.local")
    _grant_v2_membership(app, owner)
    headers = {"Authorization": "Bearer " + session}
    grant = client.post("/api/auth/tokens", headers=headers, json={"name": "mtw-isolated-loopback"})
    qa.require(grant.status_code == 201, "synthetic CLI grant failed")
    token = grant.json()["accessToken"]
    cli = {"Authorization": "Bearer " + token}
    template = client.get("/api/authoring/v1/templates/init?scale=short", headers=cli).json()
    files = {f["path"]: f["content"] for f in template["files"]}
    image = _make_png(48, 32)
    files["pack.yaml"] = _with_cover(files["pack.yaml"], "assets/cover.png")
    manifest = [{"localPath": "assets/cover.png", "sha256": sha256(image).hexdigest(),
                 "bytes": len(image), "width": 48, "height": 32, "detectedMime": "image/png"}]
    prep = client.post("/api/authoring/v1/assets/prepare", headers=cli, json={"assets": manifest}).json()
    pack = prep["packId"]
    uploaded = client.put(f"/api/authoring/v1/assets/{pack}/{prep['missing'][0]['sha256']}",
                          headers=dict(cli, **{"Content-Type": "image/png"}), content=image)
    qa.require(uploaded.status_code == 200, "synthetic media upload failed")
    media = uploaded.json()
    bindings = {"assets/cover.png": {k: media[k] for k in (
        "rawSha256", "storedSha256", "objectKey", "mimeType", "size", "suffix")}}
    pushed = client.post("/api/authoring/v1/drafts/push", headers=cli,
                         files={"yaml_zip": ("bundle.zip", _make_yaml_zip(files), "application/zip")},
                         data={"pack_id": pack, "asset_bindings": json.dumps(bindings)})
    qa.require(pushed.status_code == 200, "synthetic private draft failed")
    return dict(pack=pack, token=token, token_id=grant.json()["id"], session=session,
                digest=media["storedSha256"])


def serve(src):
    """The credential-bearing protocol is a private child pipe, never a report or command argument."""
    import isolated_guard
    root = src.parent
    os.environ.update(DATABASE_URL="sqlite:///:memory:", APP_ENV="local", CREATOR_MEDIA_LOCAL_ONLY="1",
                      PACK_FIXTURE_DIR=str(src / "backend/tests/fixtures/content"),
                      WELCOME_DIAMONDS="0", REDIS_URL="", REDIS_HOST="", AUTH_CODE_RESEND_SECONDS="0",
                      AUTH_E2E_FIXED_CODE=f"{secrets.randbelow(1000000):06}")
    sys.path.insert(0, str(src / "backend"))
    isolated_guard.install(root, loopback=True)
    import pytest
    import uvicorn
    from fastapi.testclient import TestClient
    from app.main import create_app
    from tests.test_authoring_cli import _mock_oss
    from tests.conftest import _FakeSMTP
    with pytest.MonkeyPatch.context() as patch, redirect_stdout(io.StringIO()):
        patch.setattr("app.auth.service.smtplib.SMTP_SSL", _FakeSMTP)
        patch.setattr("app.auth.service.smtplib.SMTP", _FakeSMTP)
        storage = {}
        _mock_oss(patch, storage)
        # Substitute only object storage. The signed real HTTP media route remains intact.
        patch.setattr("app.oss_client.open_object_for_proxy", lambda key, process=None: io.BytesIO(storage[key]))
        app = create_app("sqlite:///" + (root / ("loopback-" + secrets.token_hex(8) + ".db")).as_posix())
        with TestClient(app) as client:
            config = seed(client, app)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                sock.listen(128)
                config["origin"] = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0,
                    log_config=None, access_log=False, log_level="critical", http="h11", loop="asyncio",
                    lifespan="off"))
                thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
                thread.start()
                try:
                    for _ in range(200):
                        qa.require(thread.is_alive(), "isolated backend exited")
                        if server.started:
                            break
                        time.sleep(.05)
                    qa.require(server.started, "isolated backend startup timeout")
                    sys.__stdout__.write(json.dumps(config) + "\n")
                    sys.__stdout__.flush()
                    sys.stdin.readline()
                finally:
                    server.should_exit = True
                    thread.join(10)
                    qa.require(not thread.is_alive(), "isolated backend shutdown timeout")


def http(origin, path, *, headers=None, method="GET"):
    from urllib.parse import urlsplit
    url = urlsplit(origin)
    qa.require(url.hostname == "127.0.0.1" and url.port and url.scheme == "http", "loopback required")
    conn = HTTPConnection(url.hostname, url.port, timeout=90)
    try:
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def execute(src):
    root = src.parent
    env = dict(qa.clean_env(root), HOME=str(root), USERPROFILE=str(root), XDG_CONFIG_HOME=str(root / "config"))
    backend = subprocess.Popen([sys.executable, "-I", "-X", "utf8", __file__, "--serve", src], cwd=src / "backend",
        env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    next_process = None
    try:
        # Bound the private startup read, including failures before credentials are created.
        ready = []
        reader = threading.Thread(target=lambda: ready.append(backend.stdout.readline()), daemon=True)
        reader.start()
        reader.join(90)
        qa.require(not reader.is_alive() and ready and ready[0], "isolated backend unavailable")
        config = json.loads(ready[0])
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        frontend = src / "frontend"
        # Use the application's own rewrite configuration and frontend source.
        next_process = subprocess.Popen(["node", "node_modules/next/dist/bin/next", "dev", "--webpack",
            "--hostname", "127.0.0.1", "--port", str(port)], cwd=frontend,
            env=dict(env, BACKEND_URL=config["origin"], LP_BACKEND_URL=config["origin"]),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
        path = f"/api/authoring/v1/drafts/{config['pack']}/pull?includeAssets=true"
        headers = {"Authorization": "Bearer " + config["token"]}
        for _ in range(150):
            qa.require(next_process.poll() is None, "isolated Next exited")
            try:
                status, payload = http(origin, path, headers=headers)
                if status == 200:
                    break
            except OSError:
                pass
            time.sleep(.2)
        else:
            raise ValueError("isolated Next startup timeout")
        assets = [a for a in json.loads(payload)["assets"] if a.get("objectKey")]
        qa.require(len(assets) == 1 and assets[0]["downloadUrl"].startswith(origin + "/api/media/oss?"),
                   "Next proxy did not preserve frontend asset origin")
        fallback = 0
        for forwarded in (None, "127.0.0.1:0", "outside.invalid:3000"):
            changed = dict(headers)
            if forwarded:
                changed["X-Forwarded-Host"] = forwarded
            status, body = http(config["origin"], path, headers=changed)
            urls = [a["downloadUrl"] for a in json.loads(body)["assets"] if a.get("objectKey")]
            qa.require(status == 200 and len(urls) == 1 and urls[0].startswith(config["origin"] + "/api/media/oss?"),
                       "invalid forwarded host did not fall back")
            fallback += 1
        config.update(backend=config["origin"], origin=origin, src=str(src), out=str(root / ("pull-" + secrets.token_hex(8))))
        completed = qa.run(["node", str(Path(__file__).with_suffix(".mjs"))], root, env,
                           timeout=150, input=json.dumps(config).encode())
        qa.require(completed.returncode == 0, "isolated CLI or browser failed")
        proof = json.loads(completed.stdout.splitlines()[-1])
        status, _ = http(config["origin"], "/api/auth/tokens/" + config["token_id"], method="DELETE",
                         headers={"Authorization": "Bearer " + config["session"]})
        qa.require(status in (200, 204), "synthetic CLI revocation failed")
        status, _ = http(origin, path, headers=headers)
        qa.require(status in (401, 403), "revoked synthetic CLI token still authorized")
        proof.update(passed=True, revoked=True, fallbacks=fallback, recovered=True,
                     scope="synthetic_private_draft_real_next_fastapi_cli", storage="in_memory_object_fixture")
        return proof
    finally:
        qa._stop_process_tree(next_process)
        if backend.poll() is None:
            try:
                backend.stdin.write(b"stop\n")
                backend.stdin.flush()
                backend.wait(timeout=15)
            except (OSError, subprocess.TimeoutExpired):
                qa._stop_process_tree(backend)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--serve"]:
            serve(Path(sys.argv[2]).resolve())
        else:
            print(json.dumps(execute(Path(sys.argv[1]).resolve())))
    except Exception as exc:
        frame = exc.__traceback__
        location = "unknown"
        while frame:
            if Path(frame.tb_frame.f_code.co_filename).name == Path(__file__).name:
                location = f"{Path(__file__).name}:{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"
            frame = frame.tb_next
        print("MTW_LOOPBACK_ERROR " + type(exc).__name__ + " " + location, file=sys.stderr)
        raise SystemExit(1)
