"""DSH same-key session reads against a disposable loopback MySQL server."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def require(value: Any, reason: str) -> None:
    if not value:
        raise ValueError(reason)


@contextmanager
def mysql(folder: Path):
    import pymysql  # type: ignore[import-not-found]

    exe = shutil.which("mysqld")
    require(exe, "missing mysqld")
    data = folder / "data"
    ephemeral_secret = secrets.token_hex(24)
    init = folder / "local.sql"
    init.write_text(
        "ALTER USER 'root'@'localhost' IDENTIFIED BY '"
        + ephemeral_secret
        + "';\nCREATE DATABASE otw_test CHARACTER SET utf8mb4;\n",
        encoding="ascii",
    )
    base_args = [
        str(exe),
        "--no-defaults",
        "--datadir=" + str(data),
        "--mysqlx=OFF",
        "--log-error=" + str(folder / "mysql.log"),
        "--skip-log-bin",
    ]
    if os.name == "nt":
        base_args.append("--no-monitor")
    quiet: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": folder,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    subprocess.run([*base_args, "--initialize-insecure"], check=True, timeout=100, **quiet)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = [*base_args, "--bind-address=127.0.0.1", "--port=" + str(port)]
    proc = subprocess.Popen([*args, "--init-file=" + init.as_posix()], **quiet)
    try:
        for _ in range(100):
            require(proc.poll() is None, "database startup")
            try:
                db = pymysql.connect(
                    host="127.0.0.1",
                    port=port,
                    user="root",
                    password=ephemeral_secret,
                    database="otw_test",
                    connect_timeout=2,
                    read_timeout=3,
                )
            except pymysql.MySQLError:
                time.sleep(0.3)
                continue
            with db, db.cursor() as c:
                c.execute("SELECT @@datadir")
                require(Path(c.fetchone()[0]).resolve() == data.resolve(), "database identity")
            init.unlink()
            yield f"mysql+pymysql://root:{ephemeral_secret}@127.0.0.1:{port}/otw_test"
            return
        raise TimeoutError("database startup")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


async def batch(app: Any, engine: Any, routes: Any, fail: bool) -> dict[str, Any]:
    import httpx  # type: ignore[import-not-found]
    from sqlalchemy import event  # type: ignore[import-not-found]

    routes.invalidate_dsh_read_cache(1)
    started = threading.Event()
    release = threading.Event()
    reads: list[int] = []

    class Injected(Exception):
        pass

    def observe(_conn: Any, _cursor: Any, sql: str, _params: Any, _context: Any, _many: Any) -> None:
        if sql.lstrip().upper().startswith("SELECT") and "FROM dsh_authoring_sessions" in sql.replace("`", ""):
            reads.append(1)
            if len(reads) == 1:
                started.set()
                require(release.wait(12), "no concurrent queue")
                if fail:
                    raise Injected()

    event.listen(engine, "before_cursor_execute", observe)
    key = ("sessions", (1, "story", True, True))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local.test") as client:

            async def read() -> Any:
                resp = await client.get(
                    "/api/dsh/authoring/sessions",
                    params={"packId": "story", "metadataOnly": "true"},
                    headers={"Prefer": "read-only"},
                )
                require(resp.status_code == 200, "session HTTP status")
                return resp.json()["sessions"]

            first = asyncio.create_task(read())
            require(await asyncio.to_thread(started.wait, 8), "session read not observed")
            waiting = [asyncio.create_task(read()) for _ in range(50 if fail else 49)]
            for _ in range(300):
                lock = routes._DSH_INFLIGHT_LOCKS.get(key)
                waiters = getattr(lock, "_waiters", None) if lock else None
                if lock and (waiters is not None and len(waiters) == len(waiting)):
                    break
                if lock and not hasattr(lock, "_waiters") and lock.locked():
                    await asyncio.sleep(0.05)
                    break
                await asyncio.sleep(0.01)
            else:
                raise ValueError("missing same-key waiters")
            del lock
            if fail:
                cancelled = waiting.pop()
                cancelled.cancel()
                try:
                    await cancelled
                except asyncio.CancelledError:
                    pass
                require(cancelled.cancelled(), "cancelled waiter")
                waiting.append(asyncio.create_task(read()))
                await asyncio.sleep(0)
            release.set()
            if fail:
                try:
                    await first
                except Injected:
                    pass
                else:
                    raise ValueError("fault injection")
            else:
                waiting.append(first)
            values = await asyncio.gather(*waiting)
            require(len(values) == 50 and all(v == values[0] for v in values), "inconsistent sessions")
            require([s["id"] for s in values[0]] == ["visible"], "wrong owner or empty response")
            require(await read() == values[0] and len(reads) == 1 + int(fail), "cache miss or duplicate SQL")
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", observe)
    return {
        "successes": 50,
        "list_select_attempts": len(reads),
        "injected_failures": int(fail),
        "cancelled_and_replaced": int(fail),
        "cache_hit": True,
    }


def main() -> None:
    require(not Path(".env").exists() and os.environ.get("ADVANCED_MODE_ENABLED") == "true", "sandbox required")
    sys.path.insert(0, str(Path.cwd()))
    from app.auth.models import User  # type: ignore[import-not-found]
    from app.dsh import routes  # type: ignore[import-not-found]
    from app.storage import Base, DshAuthoringSession, Pack, database  # type: ignore[import-not-found]
    from fastapi import FastAPI  # type: ignore[import-not-found]

    with tempfile.TemporaryDirectory() as tmp, mysql(Path(tmp)) as url:
        sessions = database(url)
        engine = sessions.kw["bind"]
        try:
            require(engine.dialect.name == "mysql" and routes._authoring_enabled(), "DSH prerequisites")
            tables = [
                Base.metadata.tables[t]
                for t in (
                    "users",
                    "packs",
                    "project_members",
                    "dsh_authoring_sessions",
                    "dsh_skills",
                    "dsh_pack_workspaces",
                    "dsh_file_versions",
                    "dsh_trash_items",
                    "dsh_project_versions",
                )
            ]
            Base.metadata.create_all(engine, tables=tables)
            with sessions.begin() as db:
                db.add_all([User(id=1), User(id=2)])
                db.flush()
                db.add(Pack(id="story", owner_user_id=1, title="QA"))
                db.flush()
                db.add_all([
                    DshAuthoringSession(id=name, owner_user_id=uid, pack_id="story")
                    for name, uid in (("visible", 1), ("other", 2))
                ])
            app = FastAPI()
            app.dependency_overrides[routes.get_current_user] = lambda: {"id": 1}
            routes.register_dsh_authoring(app, sessions)
            result: dict[str, Any] = {}
            for name, fail in (("normal", False), ("recovery", True)):
                result[name] = asyncio.run(batch(app, engine, routes, fail))
                gc.collect()
                require(not routes._DSH_INFLIGHT_LOCKS, "inflight lock leaked")
            print(json.dumps(dict(result, locks_after=0, database="mysql-tcp", auth="fixture")))
        finally:
            engine.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        frame = exc.__traceback__
        line = 0
        while frame:
            if frame.tb_frame.f_code.co_filename == __file__:
                line = frame.tb_lineno
            frame = frame.tb_next
        print(json.dumps({"error": type(exc).__name__, "line": line}))
        sys.exit(1)
