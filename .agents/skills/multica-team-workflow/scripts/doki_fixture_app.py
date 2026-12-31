"""Disposable QA data for real loopback DokiWorlds workers; never loaded in deployments."""
from collections.abc import MutableMapping
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import tempfile
import uuid


CASES = ("current", "wrong-node", "wrong-status", "exit", "failure")


class FileObjects(MutableMapping):
    """The two workers share bytes, not their process-local read caches."""
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, key):
        if not isinstance(key, str) or not key:
            raise ValueError("Invalid fixture object key")
        path = self.root / key
        if path.resolve().is_relative_to(self.root) is False:
            raise ValueError("Object outside fixture store")
        # Real creator keys already contain content digests. Keep Windows paths short.
        digest = hashlib.sha256(key.encode()).hexdigest()
        return self.root / digest[:2] / digest[2:]

    def __getitem__(self, key):
        try:
            return self.path(key).read_bytes()
        except FileNotFoundError:
            # Preserve objects from an earlier fixture preparation in this owned store.
            legacy = self.root / key
            if legacy.is_file():
                return legacy.read_bytes()
            raise KeyError(key) from None

    def __setitem__(self, key, value):
        path = self.path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + "." + uuid.uuid4().hex)
        temp.write_bytes(bytes(value))
        os.replace(temp, path)
        path.with_suffix(".key").write_text(key, encoding="utf-8")

    def __delitem__(self, key):
        self.path(key).unlink()
        self.path(key).with_suffix(".key").unlink(missing_ok=True)

    def __iter__(self):
        return (p.read_text(encoding="utf-8") for p in self.root.rglob("*.key"))

    def __len__(self):
        return sum(1 for _ in self)


def handover_pack(case):
    return deepcopy(_handover_pack(case))


@lru_cache(maxsize=5)
def _handover_pack(case):
    from tests.test_continuous_cards import _pack
    if case not in CASES:
        raise ValueError("Unknown handover fixture")
    pack = deepcopy(_pack())
    pack_id = "mtw_handover_" + case.replace("-", "_")
    pack.update(packId=pack_id, contentVersion="1.0.0")
    pack["manifest"].update(pack_id=pack_id, content_version="1.0.0", is_default=False)
    pack["manifest"].update(actionRulesVersion=3, metrics=[dict(
        id="energy", label="Energy", initial=100, min=0, max=100,
        perTurnDelta=0, perRestDelta=0, hudSlot=1)], lootPools=[], tools=[dict(
            id="qa_observe", label="Observe", shortLabel="Observe",
            llmDescription="Observe the QA scene.", allowedRiskTiers=["steady"], budgetClass="low",
            roomIds=["room_greystone_square"], costAtoms=[], failureAtoms=[],
            successAtoms=[dict(kind="fact.set", target="qa_seen", value=True)])])
    pack["manifest"]["presentation"].update(campaign_title="QA handover: " + case,
                                         save_title="QA handover: " + case)
    action = next(e for e in pack["entities"] if e.get("id") == "action_card_open_1")
    action.update(label="QA delivery", capability="quest_resolution", approach="direct",
                  payload={"kind": "interaction", "version": 1, "verb": "quest_turn_in",
                           "subjectIds": ["quest_qa_handover"]}, effects=[], failure_effects=[])
    transition = dict(id="qa_delivery", action_id=action["id"], outcome="success",
                      from_statuses=["active"], to="done", status="completed",
                      resolution_id="qa_delivered", reason="QA delivery completed")
    if case == "exit":
        transition.update(exit_verb="quest_abandon", status="failed")
        action["payload"]["verb"] = "quest_abandon"
        action["target_id"] = "quest_qa_handover"
    if case == "failure":
        transition.update(outcome="failure", status="failed")
    quest = dict(kind="quest", id="quest_qa_handover", name="QA delivery",
                 quest_type="investigation", importance="side", giver_id="npc_elin_bellwarden",
                 objective="Deliver without the bound card", initial_node_id="work",
                 nodes=[dict(id="work", objective="Deliver", next=["done"], transitions=[transition]),
                        dict(id="other", objective="Other node", next=[], transitions=[]),
                        dict(id="done", objective="Done", next=[], transitions=[])],
                 resolution_paths=[dict(id="qa_delivered", summary="Delivery settled")],
                 fail_forward="Continue the QA matrix")
    if case == "exit":
        quest.update(exit_contract_version=1, retain_offer_policy=dict(
            reason="This fixture starts at the active work node.",
            alternative="Use the current-node fixture for successful delivery."))
    pack["entities"].append(quest)
    initial = next(e for e in pack["entities"] if e.get("kind") == "initial_state")
    initial.setdefault("quests", {})[quest["id"]] = dict(
        status="completed" if case == "wrong-status" else "active",
        node="other" if case == "wrong-node" else "work")
    # Use the product compiler, including V3 schema checks; do not bypass account-world gates.
    from app.content import compile_pack
    from app.creator.generation.persistence import write_sources
    with tempfile.TemporaryDirectory(prefix="mtw-handover-compile-") as directory:
        write_sources(Path(directory), pack)
        return compile_pack(Path(directory))


def handover_state(pack, avatar=None):
    from app.rules import Registry, fresh_state
    from app.rules.continuous_cards import validate_state
    from tests.test_continuous_cards import seed_earned_cards
    state = seed_earned_cards(pack, fresh_state(pack, seed=42, avatar=avatar))
    cards = state["continuousCards"]
    # This is declared fixture setup. Every business action still uses the real route.
    missing = [c for c in cards["hand"] if c["cardId"] == "card_open_1"]
    for held in missing:
        cards["hand"].remove(held)
        replacement = next(c for c in cards["draw"] if c["cardId"] != "card_open_1")
        cards["draw"].remove(replacement)
        cards["draw"].append(held)
        cards["hand"].append(replacement)
    validate_state(state, Registry(pack, state))
    assert "card_open_1" not in {c["cardId"] for c in cards["hand"]}
    return state


@lru_cache(maxsize=1)
def d20_pack():
    """An authored formula in a disposable world; compiled by the product compiler."""
    from app.content import compile_pack
    from app.creator.generation.persistence import write_sources
    from tests.test_v3_opening import fixture
    pack = handover_pack("current")
    pack_id = "mtw_d20_formula"
    pack["packId"] = pack_id
    manifest = pack["manifest"]
    manifest.update(pack_id=pack_id, character_setup={"pointBuy": fixture()["manifest"]["character_setup"]["pointBuy"]})
    manifest["presentation"].update(campaign_title="QA D20 formula", save_title="QA D20 formula")
    manifest["tools"] = [dict(
        id="qa_d20_formula", label="檢查 D20 公式", shortLabel="檢查 D20 公式",
        llmDescription="Exercise the authored formula without model calls.",
        allowedRiskTiers=["risky"], budgetClass="low", roomIds=[manifest["start_room_id"]],
        checkFormula=dict(attr="field1", skill="field7", mods=-1, dc=15),
        costAtoms=[], failureAtoms=[dict(kind="fact.set", target="qa_d20_failed", value=True)],
        successAtoms=[dict(kind="fact.set", target="qa_d20_passed", value=True)])]
    with tempfile.TemporaryDirectory(prefix="mtw-d20-compile-") as directory:
        write_sources(Path(directory), pack)
        return compile_pack(Path(directory))


def d20_state(pack, outcome, avatar=None):
    from app.rules import Registry, fresh_state
    from app.rules.runtime import dispatch
    from app.rules import tool_runtime
    from app.rules.tool_runtime.opening import proof_start
    if outcome not in ("pass", "fail"):
        raise ValueError("Unknown D20 outcome")
    # Select fixture input with a normal deterministic roll; never force the executor.
    for seed in range(100):
        state = proof_start(pack, fresh_state(pack, seed=seed, avatar=avatar))
        tool_runtime.refresh_ambient_proposals(state, Registry(pack, state))
        proposal = next(row for row in state["v3SceneProposals"] if row["toolId"] == "qa_d20_formula")
        command = dict(actionId=tool_runtime.TOOL_PROPOSAL_ACTION_ID, targetId=pack["manifest"]["world_id"],
                       clientStateVersion=state["revision"], idempotencyKey="fixture-preview",
                       input={"proposalToken":proposal["proposalToken"]})
        trial = dispatch(deepcopy(state), command, pack)["resolution"]
        check = trial["check"]
        if check["passed"] == (outcome == "pass"):
            return state, proposal, check
    raise ValueError("No normal deterministic seed for the D20 fixture")


@lru_cache(maxsize=4)
def save_pack(language, target):
    """Distinct V3 worlds for the two language filters and the empty destination."""
    from app.content import compile_pack
    from app.creator.generation.persistence import write_sources
    pack = handover_pack("current")
    name = "mtw_" + ("destination_" if target else "journey_") + language[:2]
    pack["packId"] = name
    manifest = pack["manifest"]
    manifest.update(pack_id=name, language=language)
    manifest.pop("progressive_guidance", None)
    manifest["presentation"].update(campaign_title=name, save_title=name)
    with tempfile.TemporaryDirectory(prefix="mtw-save-compile-") as directory:
        write_sources(Path(directory), pack)
        return compile_pack(Path(directory))


def prepare(root, packs):
    """Install a file-backed object transport before constructing the real application."""
    from app import oss_client, read_swr
    from app.creator import service
    from app.creator.generation.persistence import put_immutable
    from app.dsh import routes
    objects = FileObjects(Path(root) / "objects")

    async def download(key):
        return objects.get(key)

    async def upload(key, data, *_args, **_kwargs):
        objects[key] = data

    async def exists(key):
        return key in objects

    oss_client.get_bytes_sync = objects.get
    oss_client.upload_bytes_sync = lambda key, data, *_a, **_kw: objects.__setitem__(key, data)
    oss_client.get_bytes = service.get_bytes = routes.get_bytes = download
    oss_client.upload_bytes = service.upload_bytes = upload
    oss_client.object_exists = exists
    oss_client.presign_url = lambda key, **_kw: "/api/_verify/objects/" + key
    put_immutable.__kwdefaults__ = dict(object_exists_fn=exists, upload_bytes_fn=upload, get_bytes_fn=download)
    # SQLite disables this optimization by default; explicitly exercise its real implementation here.
    read_swr.http_read_swr_enabled = lambda _remote: True
    os.environ["DSH_AUTHORING_ROOT"] = str(Path(root) / "dsh")
    routes._authoring_enabled = lambda: True
    from doki_travel_fixture import travel_pack
    scenarios = [save_pack(lang, target) for lang in ("en", "zh-TW") for target in (False, True)]
    for pack in scenarios + [handover_pack(case) for case in CASES] + [d20_pack(), travel_pack()]:
        (Path(packs) / (pack["packId"] + ".pack.json")).write_text(
            json.dumps(pack, ensure_ascii=False), encoding="utf-8")
    return objects


def seed_creator(app, root, objects, pack_id, uid):
    from app.creator.generation.persistence import canonical_bytes, source_archive, write_sources
    from app.creator.generation.play_compile import compile_checkpoint_for_play
    from app.storage import Pack, PackVersion
    from tests.creator.editable_stage_fixtures import editable_checkpoint
    checkpoint = editable_checkpoint()
    checkpoint["packId"] = pack_id
    compiled = compile_checkpoint_for_play(checkpoint)
    assets = dict(packId=pack_id, contentHash=compiled["contentHash"], assets={})
    source = Path(root) / (pack_id + "-source")
    write_sources(source, compiled)
    (source / "authoring-checkpoint.json").write_bytes(canonical_bytes(checkpoint))
    version = "pv_" + hashlib.sha256((pack_id + ":initial").encode()).hexdigest()[:32]
    base = "packs/" + pack_id + "/releases/" + version
    keys = {name: base + "/" + name for name in ("pack.json", "assets.json", "source.zip", "checkpoint.json")}
    for name, value in (("pack.json", canonical_bytes(compiled)), ("assets.json", canonical_bytes(assets)),
                        ("source.zip", source_archive(source)), ("checkpoint.json", canonical_bytes(checkpoint))):
        objects[keys[name]] = value
    with app.state.sessions.begin() as db:
        db.add(Pack(id=pack_id, title="QA V3 · Worker cache fixture", visibility="private",
                    owner_user_id=uid, draft_version_id=version))
        db.flush()
        db.add(PackVersion(id=version, pack_id=pack_id, content_version="1.0.0", status="draft",
                           source_object_key=keys["source.zip"], compiled_object_key=keys["pack.json"],
                           manifest_object_key=keys["assets.json"], content_hash=compiled["contentHash"],
                           release_hash=hashlib.sha256(canonical_bytes(compiled)).hexdigest(), created_by=uid,
                           metadata_json=json.dumps(dict(revision=1, actionRulesVersion=3,
                                                         authoringCheckpointObjectKey=keys["checkpoint.json"]))))


def install(app, root, worker, issue_user, objects):
    from fastapi import Depends, HTTPException, Response
    from app.auth.browser_session import set_session_cookie
    from app.auth.deps import get_current_user
    from app.main import empty_journal
    from app.world_character import platform_avatar
    from app.english_openings import new_game_copy
    from app.storage import Pack, Save, SaveOwner, write
    from sqlalchemy import select
    from doki_travel_fixture import install as install_travel

    install_travel(app, root)

    @app.middleware("http")
    async def identify_worker(request, call_next):
        response = await call_next(request)
        response.headers["X-MTW-QA-Worker"] = worker
        response.headers["X-MTW-QA-Pid"] = str(os.getpid())
        return response

    @app.post("/api/_verify/fixture-session")
    def login(response: Response, scenario: str = ""):
        if scenario not in ("", "full-slots", "offered-quests", "travel-preview"):
            raise HTTPException(404)
        token, user = issue_user()
        uid = int(user["id"])
        pack_id = "proj_" + hashlib.sha256((str(root) + str(uid)).encode()).hexdigest()[:16]
        with app.state.sessions() as db:
            present = db.get(Pack, pack_id) is not None
        if scenario in ("full-slots", "offered-quests"):
            # Only the newly issued synthetic user, never reset a save or grant a benefit.
            import time
            owner = SaveOwner(user_id=uid)
            with app.state.sessions.begin() as db:
                if db.get_bind().dialect.name != "sqlite" or db.scalar(
                        select(Save.id).where(Save.owner_user_id == uid).limit(1)) is not None:
                    raise HTTPException(409)
                avatar = platform_avatar(db, uid, None)
                avatar.pop("defaultLevelMode", None)
                for language in ("en", "zh-TW"):
                    pack = deepcopy(save_pack(language, False))
                    state = handover_state(pack, avatar)
                    if scenario == "offered-quests":
                        for record in state["quests"].values():
                            record["status"] = "offered"
                    memory = uuid.uuid4().hex
                    data = dict(state=state, journal=empty_journal(), paused=None,
                                memoryScopeId=memory, productRunId=memory)
                    new_game_copy(data, pack)
                    write(db, owner, pack["packId"], data)
                    db.flush()
                    time.sleep(.02)  # Separate millisecond save stamps for the guarded oldest-only cleanup.
        elif not present and scenario != "travel-preview":
            seed_creator(app, root, objects, pack_id, uid)
        selector = set_session_cookie(response, token, 86400)
        response.headers["Cache-Control"] = "no-store"
        return dict(session_id=selector, user=user, creator_pack=pack_id,
                    handover_cases=list(CASES), isolated=True, scenario=scenario)

    @app.post("/api/_verify/handover/{case}")
    def reset(case: str, user=Depends(get_current_user)):
        if case not in CASES:
            raise HTTPException(404)
        pack = handover_pack(case)
        owner = SaveOwner(user_id=int(user["id"]))
        fixture_ids = ["mtw_handover_" + name.replace("-", "_") for name in CASES]
        with app.state.sessions.begin() as db:
            avatar = platform_avatar(db, owner.user_id, None)
            avatar.pop("defaultLevelMode", None)
            state = handover_state(pack, avatar)
            # Reset this synthetic user's matrix, preserving real free-account save limits.
            for saved in db.scalars(select(Save).where(
                    Save.owner_user_id == owner.user_id, Save.pack_id.in_(fixture_ids))):
                db.delete(saved)
            db.flush()
            for fixture_id in fixture_ids:
                app.state.active_save_cache.invalidate(owner.user_id, None, fixture_id)
            memory = uuid.uuid4().hex
            data = dict(state=state, journal=empty_journal(), paused=None,
                        memoryScopeId=memory, productRunId=memory)
            new_game_copy(data, pack)
            write(db, owner, pack["packId"], data)
        return dict(pack_id=pack["packId"], action_id="action_card_open_1",
                    target_id="quest_qa_handover" if case == "exit" else "npc_elin_bellwarden",
                    quest_id="quest_qa_handover",
                    bound_card="card_open_1", hand=[c["cardId"] for c in state["continuousCards"]["hand"]],
                    path="/scripts/" + pack["packId"] + "?saveSlot=1&resume=1", state=state)

    @app.post("/api/_verify/d20-formula/{outcome}")
    def reset_d20(outcome: str, user=Depends(get_current_user)):
        if outcome not in ("pass", "fail"):
            raise HTTPException(404)
        pack = d20_pack()
        owner = SaveOwner(user_id=int(user["id"]))
        with app.state.sessions.begin() as db:
            if db.get_bind().dialect.name != "sqlite":
                raise HTTPException(403)
            avatar = platform_avatar(db, owner.user_id, None)
            avatar.pop("defaultLevelMode", None)
            state, proposal, expected = d20_state(pack, outcome, avatar)
            app.state.active_save_cache.invalidate(owner.user_id, None, pack["packId"])
            memory = uuid.uuid4().hex
            data = dict(state=state, journal=empty_journal(), paused=None, memoryScopeId=memory, productRunId=memory)
            new_game_copy(data, pack)
            write(db, owner, pack["packId"], data)
        return dict(pack_id=pack["packId"], tool_id="qa_d20_formula", outcome=outcome,
                    expected=expected, proposal=proposal,
                    path="/scripts/" + pack["packId"] + "?saveSlot=1&resume=1")
