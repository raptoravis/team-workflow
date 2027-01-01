"""DSH same-key session reads against a disposable loopback MySQL server."""
import asyncio
import gc
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager


def require(value, reason):
    if not value:
        raise ValueError(reason)


@contextmanager
def mysql(folder):
    import pymysql
    exe = shutil.which("mysqld")
    require(exe, "missing mysqld")
    data = folder / "data"
    password = secrets.token_hex(24)
    init = folder / "local.sql"
    # Initialization does not listen. Set a disposable password before accepting connections.
    init.write_text("ALTER USER 'root'@'localhost' IDENTIFIED BY '" + password +
                    "';\nCREATE DATABASE mtw_test CHARACTER SET utf8mb4;\n", encoding="ascii")
    base_args = [exe, "--no-defaults", "--datadir=" + str(data), "--mysqlx=OFF",
                 "--log-error=" + str(folder / "mysql.log"), "--skip-log-bin"]
    if os.name == "nt":
        base_args.append("--no-monitor")  # Keep the actual server attached to our Popen.
    quiet = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=folder,
                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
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
                db = pymysql.connect(host="127.0.0.1", port=port, user="root", password=password,
                                     database="mtw_test", connect_timeout=2, read_timeout=3)
            except pymysql.MySQLError:
                time.sleep(.3)
                continue
            with db, db.cursor() as c:
                c.execute("SELECT @@datadir")
                require(Path(c.fetchone()[0]).resolve() == data.resolve(), "database identity")
            init.unlink()
            yield f"mysql+pymysql://root:{password}@127.0.0.1:{port}/mtw_test"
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


def main():
    require(not Path(".env").exists() and os.environ.get("ADVANCED_MODE_ENABLED") == "true", "sandbox required")
    sys.path.insert(0, str(Path.cwd()))
    from mtw_session_check import batch
    from fastapi import FastAPI
    from app.auth.models import User
    from app.dsh import routes
    from app.storage import Base, Pack, DshAuthoringSession, database

    with tempfile.TemporaryDirectory() as tmp, mysql(Path(tmp)) as url:
        sessions = database(url)
        engine = sessions.kw["bind"]
        try:
            require(engine.dialect.name == "mysql" and routes._authoring_enabled(), "DSH prerequisites")
            tables = [Base.metadata.tables[t] for t in (
                "users", "packs", "project_members", "dsh_authoring_sessions", "dsh_skills",
                "dsh_pack_workspaces", "dsh_file_versions", "dsh_trash_items", "dsh_project_versions")]
            Base.metadata.create_all(engine, tables=tables)
            with sessions.begin() as db:
                db.add_all([User(id=1), User(id=2)])
                db.flush()
                db.add(Pack(id="story", owner_user_id=1, title="QA"))
                db.flush()
                db.add_all([DshAuthoringSession(id=name, owner_user_id=uid, pack_id="story")
                            for name, uid in (("visible", 1), ("other", 2))])
            app = FastAPI()
            app.dependency_overrides[routes.get_current_user] = lambda: {"id": 1}
            routes.register_dsh_authoring(app, sessions)
            result = {}
            for name, fail in (("normal", False), ("recovery", True)):
                result[name] = asyncio.run(batch(app, engine, routes, fail, require))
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
        print(json.dumps(dict(error=type(exc).__name__, line=line)))
        sys.exit(1)
