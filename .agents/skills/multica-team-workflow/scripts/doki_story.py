"""Doki dev: a single first-story reset and bounded publication evidence for a live QA Run."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import doki_local_server as server
import multica_api as api
import qa_paths
from dispatch_runtime import verify_worker_claim
from native_contract import scope_digest
from setup_workflow import repository_id
from testbot_deploy import qa_versions


def require(ok):
    if not ok:
        raise ValueError("Doki QA story check refused")


def machine_id():
    return hashlib.sha256(socket.gethostname().lower().encode()).hexdigest()[:12]


def slot_endpoint(slot):
    """Use the exact local IPC endpoint owned by acquireAccount, never an input path."""
    name = f"mtw-doki-qa-{machine_id()}-{slot}"
    if os.name == "nt":
        return rf"\\.\pipe\{name}"
    base = next((os.environ[k] for k in ("TMPDIR", "TMP", "TEMP") if os.getenv(k)), "/tmp")
    directory = f"mtw-doki-qa-{os.getuid()}"
    path = Path(base) / directory / (name + ".sock")
    fallback = Path("/tmp") / directory / path.name
    if len(bytes(path)) >= 96 and Path("/tmp").exists() and len(bytes(fallback)) < len(bytes(path)):
        path = fallback
    require(not path.parent.is_symlink() and path.parent.stat().st_uid == os.getuid()
            and not path.is_symlink() and path.is_socket())
    return str(path)


def verify_slot(request):
    # Only the lock holder and its child know the random nonce sent via stdin.
    # Bind every field, including Run, lease, user, action and generation key.
    require(re.fullmatch("[0-9a-f]{64}", request["nonce"]))
    encoded = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
    expected = hashlib.sha256(encoded).hexdigest().encode("ascii")
    endpoint = slot_endpoint(request["slot"])
    if os.name == "nt":
        with open(endpoint, "rb", buffering=0) as pipe:
            actual = pipe.read(64)
    else:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(endpoint)
            with client.makefile("rb") as stream:
                actual = stream.read(64)
    require(secrets.compare_digest(actual, expected))


def submitted_pack(request, uid):
    key = request.get("generationKey")
    require(isinstance(key, str) and re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", key))
    # Doki begin_create derives a non-playtest pack from the owner and idempotency key.
    return "creator_" + hashlib.sha256(f"{uid}:{key}".encode()).hexdigest()[:32]


def assigned_path(item, claim, state):
    scope = scope_digest(state)
    path = qa_paths.read_marker(item)
    creators = {n["agent_id"] for n in state["agents"] if n["role"] in ("Dispatchbot", "Explorebot", "Issuebot")}
    require(item.get("creator_type") == "agent" and item.get("creator_id") in creators
            and claim.get("control_issue") == state["control_issue"] and claim.get("qa_paths") == 1
            and claim.get("state") == "assigned" and not claim.get("isolated_case")
            and item["description"].startswith(f"MTW_QA_SESSION {scope} ")
            and path)
    return path


def validate_path(item, claim, state):
    path = assigned_path(item, claim, state)
    require(path["profile"] == "creator" and path["requires"] == ["free_story"])
    return path


@api.restore_api_context
def authorize_sandbox_reload(repo, run_id):
    """Check the actual DOKI-207 claim before opening the session and before device approval."""
    state = server._home_state()
    require(state and (state["repository"], state["branch"]) == qa_paths.DOKI
            and not os.getenv("MTW_DOKI_QA_ORIGIN") and not os.getenv("MTW_DOKI_LOCAL_SERVER_DIR")
            and Path(repo).resolve() == Path(state["repo_dir"]).resolve() and repository_id(repo) == qa_paths.DOKI[0]
            and os.getenv("MULTICA_WORKSPACE_ID", state["workspace"]) == state["workspace"]
            and run_id and os.getenv("MULTICA_TASK_ID", run_id) == run_id)
    api.workspace_id.set(state["workspace"])
    api.profile.set(state.get("profile") or None)
    with api.uncached_reads():
        item = api.cli("issue", "get", "DOKI-207")
        require(item.get("identifier") == "DOKI-207" and item.get("id") and item.get("assignee_type") == "agent")
        iid = item["id"]
        _, _, claim, _, run = verify_worker_claim(
            api.cli, iid, issue=item, roles=("qa",), workspace=state["workspace"], project=state["project"],
            scope=scope_digest(state), stage=None, forbid_result=True, forbid_intake_stage=True, expected_run_id=run_id)
        path = assigned_path(item, claim, state)
        require(path["id"] == "sandbox-reload" and claim["agent"] in state["qa"] and claim.get("run_id") == run
                and re.findall(r"^- 功能 ID：`([^`\r\n]+)`", item["description"], re.M) == ["doki-cli-sdk-authoring"])
        active = api.cli("issue", "runs", iid, "--active")
        require(len(active) == 1 and active[0].get("id") == run and active[0].get("status") == "running"
                and active[0].get("issue_id") == iid and active[0].get("agent_id") == claim["agent"]
                and active[0].get("workspace_id") == state["workspace"])


def interrupted_slot(cli, item, run):
    """Only the source task's pinned QA report may identify its exclusive slot."""
    comments = cli("issue", "comment", "list", item["id"], "--full")
    reports = [c["content"] for c in comments if c.get("source_task_id") == run["id"]
               and c.get("pinned_at") and c.get("author_type") == "agent"
               and c.get("author_id") == run["agent_id"] and c.get("issue_id") == item["id"]]
    require(len(reports) == 1 and "POST /api/creator/packs/stream" in reports[0]
            and "实扣 0" in reports[0] and "首篇权益仍可用" in reports[0])
    slots = re.findall(r"独占槽位 ([123])", reports[0])
    require(len(slots) == 1)
    return int(slots[0])


def prior_window(item, request, state):
    home = server.installed_home(__file__)
    require(home)
    history = api.load(home / "project-rsi-history.json")
    require(history["scope"] == scope_digest(state))
    prior = history["fixed_qa"][item["id"]]
    require(prior["case"] == "story-reconcile" and prior["status"] == "requeued"
            and prior["slot"] == request["slot"] and prior["run"] != request["run"])
    runs = api.cli("issue", "runs", item["id"])
    before = [r for r in runs if r["id"] != request["run"]]
    run = max(before, key=lambda r: r["created_at"])
    require(run["id"] == prior["run"] and run["status"] == "completed"
            and run["agent_id"] in state["qa"] and run["issue_id"] == item["id"]
            and run["workspace_id"] == state["workspace"]
            and interrupted_slot(api.cli, item, run) == prior["slot"])
    start, end = [datetime.fromisoformat(run[k].replace("Z", "+00:00")).timestamp()
                  for k in ("started_at", "completed_at")]
    require(0 < start < end < time.time() - 300 and end - start <= 3600)
    return start - 5, end + 300


def reconcile_story(state, drafts, charges, busy):
    """Unknown outcomes are never retried. No waiver reset in this path."""
    if busy or any(amount != 0 or status not in ("released", "settled") for amount, status in charges):
        return {"status": "pending"}
    if not drafts and not charges and state == {"status": "available"}:
        return {"status": "clear"}
    if (len(drafts) == 1 and re.fullmatch("creator_playtest_[0-9a-f]{32}", drafts[0])
            and state.get("packId") == drafts[0] and state.get("status") in ("held", "used")):
        return {"status": "resume", "packId": drafts[0]}
    return {"status": "pending"}


@api.restore_api_context
def authorize(request):
    state = server._home_state()
    require(state and (state["repository"], state["branch"]) == qa_paths.DOKI
            and not os.getenv("MTW_DOKI_QA_ORIGIN") and not os.getenv("MTW_DOKI_LOCAL_SERVER_DIR"))
    repo = Path(state["repo_dir"]).resolve()
    require(Path(request["repo"]).resolve() == repo and repository_id(repo) == qa_paths.DOKI[0])
    require(request["action"] in ("prepare", "evidence", "reconcile") and type(request["slot"]) is int
            and request["slot"] in (1, 2, 3) and re.fullmatch(r"[0-9a-f]{40}", request["sha"]))
    api.workspace_id.set(state["workspace"])
    api.profile.set(state.get("profile") or None)
    iid = request["issue"]
    item, _, claim, _, run = verify_worker_claim(
        api.cli, iid, roles=("qa",), workspace=state["workspace"], project=state["project"],
        scope=scope_digest(state), forbid_result=True, forbid_intake_stage=True, expected_run_id=request["run"])
    path = validate_path(item, claim, state)
    check_time = (path["id"] == "auto-publish" and re.findall(
        r"^- 功能 ID：`([^`\r\n]+)`", item["description"], re.M) == ["creator-auto-publish-playability-gate"])
    require(claim["agent"] in state["qa"] and claim["run_id"] == run
            and os.getenv("MULTICA_WORKSPACE_ID", state["workspace"]) == state["workspace"]
            and os.getenv("MULTICA_TASK_ID", run) == run)
    active = api.cli("issue", "runs", iid, "--active")
    require(len(active) == 1 and active[0]["id"] == run and active[0]["status"] == "running")
    started = datetime.fromisoformat(active[0]["started_at"].replace("Z", "+00:00"))
    require(started.tzinfo is not None and started <= datetime.now(timezone.utc))
    root = server.server_root()
    sha = request["sha"]
    inst = server._read_state_checked(root)["instances"][sha]
    lease = server._active_leases(inst, time.time()).get(request["lease"])
    require(lease and lease["holder_pid"] == request["pid"] and inst["sha"] == sha
            and server._instance_alive(inst, sha)
            and request["origin"] == f"http://127.0.0.1:{inst['frontend_port']}")
    snapshot = root / "snapshots" / sha
    require(snapshot.resolve() == snapshot == Path(inst["snapshot_dir"])
            and (snapshot / ".mtw-snapshot-ready").read_text(encoding="ascii") == sha
            and Path(inst["python_exe"]).resolve() == Path(sys.executable).resolve())
    settings = server.project.accounts(server.project.policy.revision(repo, sha, server.project.policy.ACCOUNTS))
    if settings is not None:
        require(request["slot"] in settings["slots"])
    verify_slot(request)
    if request["action"] in ("prepare", "reconcile"):
        if request["action"] == "reconcile":
            require(path["id"] == "english-generation")
            request["window"] = prior_window(item, request, state)
        version = qa_versions(repo)
        require(version.get("mode") == "local" and version["deployed_sha"] == version["catalog_sha"] == sha)
    else:
        submitted_pack(request, request["user"])
    return snapshot / server.project.layout(snapshot)["backend"], started, check_time, settings


def reset_allowed(entitlement, text_charge, charges, busy, started):
    """Never renew a grant spent or reset during this Run, including after reconnect."""
    reset_at = entitlement.get("resetAt")
    if reset_at:
        mark = datetime.fromisoformat(reset_at)
        if mark.tzinfo is None:
            mark = mark.replace(tzinfo=timezone.utc)
        if mark >= started:
            return False
    return bool(entitlement.get("status") == "used" and entitlement.get("packId")
                and not busy and text_charge and text_charge < started.timestamp()
                and charges and all(amount == 0 and status in ("settled", "released")
                                    for amount, status in charges))


def publication(compiled, validation, pack):
    """Do not infer a verb or an executor from prompt text or from passing validation."""
    require(compiled["packId"] == pack and isinstance(compiled["entities"], list))
    verbs = set()
    bindings = set()

    def walk(value, owner=None):
        if isinstance(value, dict):
            owner = value.get("id", owner)
            if value.get("verb") == "time" and isinstance(owner, str):
                verbs.add(owner)
            if value.get("operation") == "op.time" and isinstance(value.get("action_id"), str):
                bindings.add(value["action_id"])
            for child in value.values():
                walk(child, owner)
        elif isinstance(value, list):
            for child in value:
                walk(child, owner)
    walk(compiled)
    return dict(status="published", pack=hashlib.sha256(pack.encode()).hexdigest()[:10],
                playability=validation.get("feasibilityStatus") == "passed",
                time_actions=len(verbs), explicit_time_bindings=len(verbs & bindings))


def inspect_story(db, uid, request, started):
    from sqlalchemy import func, select
    from app.billing import creator_first_story as story
    from app.storage import BillingQuote, Charge, CreatorGenerationJob, Entitlement, Pack, PackVersion

    prepare = request["action"] == "prepare"
    row = db.get(Entitlement, story.key(uid), with_for_update=prepare)
    require(row and row.user_id == uid and row.code == story.CODE and row.source == "first_login")
    data = json.loads(row.meta_json)
    state = story.view(db, uid)
    if request["action"] == "reconcile":
        start, end = request["window"]
        drafts = db.scalars(select(Pack.id).where(Pack.owner_user_id == uid,
                            func.unix_timestamp(Pack.created_at).between(start, end)).limit(2)).all()
        charges = db.execute(select(Charge.amount, Charge.status).where(Charge.user_id == uid,
                             Charge.capability.like("creator.%"),
                             func.unix_timestamp(Charge.created_at).between(start, end))).all()
        busy = db.scalar(select(CreatorGenerationJob.id).join(Pack, Pack.id == CreatorGenerationJob.pack_id)
                         .where(Pack.owner_user_id == uid, CreatorGenerationJob.state != "finished").limit(1))
        busy = busy or db.scalar(select(Charge.id).where(Charge.user_id == uid, Charge.status == "reserved",
                                                         Charge.capability.like("creator.%")).limit(1))
        return reconcile_story(state, drafts, charges, busy)
    if not prepare:
        expected = submitted_pack(request, uid)
        if state["status"] in ("held", "used"):
            require(state.get("packId") == expected)
    if state["status"] != "used":
        return dict(status=state["status"] if state["status"] in ("held", "available", "none") else "unknown")
    pack = state["packId"]
    # Use the DB session's timezone for server-default timestamps.
    charges = db.execute(select(Charge.amount, Charge.status, Charge.capability,
                                func.unix_timestamp(Charge.created_at), BillingQuote.meta_json)
        .outerjoin(BillingQuote, (BillingQuote.id == Charge.quote_id) & (BillingQuote.user_id == uid))
        .where(Charge.user_id == uid, Charge.pack_id == pack)).all()
    text = [c for c in charges if c[2] == "creator.text"]
    require(len(text) == 1 and all(c[0] == 0 for c in charges))
    waiver = json.loads(text[0][4] or "{}")
    require(waiver.get("waived") is True and waiver.get("policy") == story.POLICY)
    if prepare:
        busy = db.scalar(select(CreatorGenerationJob.id).join(Pack, Pack.id == CreatorGenerationJob.pack_id)
                         .where(Pack.owner_user_id == uid, CreatorGenerationJob.state != "finished").limit(1))
        if not busy:
            busy = db.scalar(select(Charge.id).where(Charge.user_id == uid, Charge.status == "reserved",
                                                     Charge.capability.like("creator.%")).limit(1))
        if not reset_allowed(data, text[0][3], [(c[0], c[1]) for c in charges], busy, started):
            return dict(status="pending")
        from app.ops.account_reset import reset_account
        verify_slot(request)
        result = reset_account(db, user_id=uid, mode="first_story")
        require(result["firstStory"] == "available" and story.view(db, uid) == {"status": "available"})
        return dict(status="reset")
    require(text[0][3] >= int(started.timestamp()))
    obj = db.get(Pack, pack)
    require(obj and obj.owner_user_id == uid)
    if not obj.current_version_id or obj.visibility != "public":
        return dict(status="pending")
    version = db.get(PackVersion, obj.current_version_id)
    require(version and version.status == "published" and version.pack_id == pack)
    key = version.compiled_object_key
    require(key.startswith(f"packs/{pack}/releases/") and ".." not in key)
    from app.oss_client import get_bytes_sync
    compiled = json.loads(get_bytes_sync(key, timeout=15))
    require(compiled["contentHash"] == version.content_hash)
    return dict(publication(compiled, json.loads(version.metadata_json)["validation"], pack),
                versionId=version.id, contentHash=version.content_hash)


def execute(request):
    backend, started, check_time, profile = authorize(request)
    env = backend / ".env"
    require(env.resolve() == env and env.is_file())
    # Never propagate the agent environment to the application.
    clean = server._clean_tool_env()
    os.environ.clear()
    os.environ.update(clean)
    from dotenv import dotenv_values
    cfg = dotenv_values(env)
    require(cfg.get("APP_ENV") == "dev" and all(cfg.get(k) for k in ("DB_HOST", "DB_USER", "DB_PASSWORD"))
            and not any(cfg.get(k) for k in ("DATABASE_URL", "DB_DSN", "DB_NAME")))
    for k, v in cfg.items():
        if v and (k in ("APP_ENV", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD")
                  or (request["action"] == "evidence" and k.startswith(("OSS_", "ALIYUN_")))):
            os.environ[k] = v
    sys.path.insert(0, str(backend))
    from sqlalchemy import create_engine, select
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session
    from app.db_url import resolve_database_url
    from app.auth.models import User, UserIdentity
    url = make_url(resolve_database_url())
    require(url.database == "dokiworlds" and url.drivername == "mysql+pymysql" and url.host == cfg["DB_HOST"])
    template = profile["email"] if profile else "qa-mtw-dev-{machine}-{slot}@e2e.dokiworlds.local"
    email = template.format(machine=machine_id(), slot=request["slot"])
    engine = create_engine(url, hide_parameters=True, connect_args={"connect_timeout": 6, "read_timeout": 15})
    try:
        with Session(engine) as db, db.begin():
            user = db.scalars(select(User).join(UserIdentity, UserIdentity.user_id == User.id)
                              .where(UserIdentity.provider == "email", UserIdentity.provider_id == email)).one()
            require(user.account_state == "active" and str(user.id) == request["user"])
            result = inspect_story(db, user.id, request, started)
            if check_time and result["status"] == "published" and result["playability"]:
                result["supplement"] = result["explicit_time_bindings"] < max(1, result["time_actions"])
            return result
    finally:
        engine.dispose()


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["--sandbox-reload"]:
            authorize_sandbox_reload(*sys.argv[2:])
            print("ok")
        else:
            print(json.dumps(execute(json.load(sys.stdin))))
    except Exception:
        print("Doki QA story check unavailable", file=sys.stderr)
        raise SystemExit(1)
