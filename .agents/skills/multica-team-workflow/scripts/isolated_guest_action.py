"""Greystone's legacy guest transaction protocol, with a disposable real backend.

This suite deliberately does not claim V3/public/browser entry compatibility.
It is copied into the pinned source snapshot and collected by isolated_guard.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from app.content import load_content_pack_by_id
from app.main import create_app
from app.rules import available_actions
from app.rules.npc_dossier import project_state
from app.rules.core import Registry
from app.storage import Operation, SaveOwner, read
from tests.four_attribute_helpers import current_test_avatar
from tests.guest_headers import GUEST_HEADERS


PACK = "greystone"
FULL = {"X-Doki-State-Mode": "full"}


@pytest.fixture
def guest_game(tmp_path, monkeypatch):
    monkeypatch.setattr("app.billing.play_chat_policy.enabled", lambda: False)
    monkeypatch.setattr("app.world_character.platform_avatar", lambda *_: current_test_avatar())
    app = create_app(f"sqlite:///{tmp_path / 'guest-action.db'}")
    with TestClient(app) as client:
        client.headers.update(GUEST_HEADERS)
        created = client.post("/api/game/new", params={"packId": PACK}, json={})
        assert created.status_code == 200, created.text
        yield client, created.json()["state"], SaveOwner(guest_key=client.headers["X-Guest-Key"])


def command(state, key):
    pack = load_content_pack_by_id(PACK)
    for target in pack["entities"]:
        rows = available_actions(state, pack, target["id"])
        action = next((row for row in rows if row["available"]), None)
        if action:
            return dict(actionId=action["id"], targetId=target["id"],
                        clientStateVersion=state["revision"], idempotencyKey=key,
                        input={"playerText": "Tell me about this place."})
    raise AssertionError("Greystone fixture has no executable action")


def post(client, state, key):
    response = client.post("/api/game/action", params={"packId": PACK},
                           json=command(state, key), headers=FULL)
    assert response.status_code == 200, response.text
    assert response.json()["resolution"]["ok"], response.text
    return response


def test_greystone_consecutive_actions_use_memory_without_save_or_receipt_reads(guest_game):
    client, state, owner = guest_game
    state = post(client, state, "warmup").json()["state"]
    statements = []
    engine = client.app.state.sessions.kw["bind"]
    def capture(_connection, _cursor, sql, *_args):
        statements.append(sql)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        for index in range(2):
            statements.clear()
            response = post(client, state, f"consecutive-{index}")
            assert 'desc="memory"' in response.headers["Server-Timing"]
            assert not [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")
                        and ("game_save" in sql or "game_operation" in sql)]
            state = response.json()["state"]
            with client.app.state.sessions() as session:
                saved = read(session, owner, PACK)
                assert saved == client.app.state.active_save_cache.get(owner, PACK)[0]
                assert saved["state"]["revision"] == state["revision"]
                assert saved["state"]["player"] == state["player"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)


@pytest.mark.parametrize("committed", [False, True], ids=["rolled-back", "lost-ack"])
def test_greystone_unconfirmed_commit_recovers_once_and_replays(guest_game, monkeypatch, committed):
    import app.main as main
    client, state, owner = guest_game
    state = post(client, state, "warmup").json()["state"]
    sessions = client.app.state.sessions
    original_commit = sessions.class_.commit
    original_find = main.find_saves
    commits, recoveries = [], []
    def interrupted_commit(session):
        if not any(isinstance(row, Operation) for row in session.new):
            return original_commit(session)
        commits.append(1)
        if len(commits) == 1:
            if committed:
                original_commit(session)
            else:
                session.flush()
            raise OperationalError("commit", {}, ConnectionError("isolated lost acknowledgement"))
        return original_commit(session)
    def find(*args, **kwargs):
        if kwargs.get("lock"):
            recoveries.append(1)
        return original_find(*args, **kwargs)
    monkeypatch.setattr(sessions.class_, "commit", interrupted_commit)
    monkeypatch.setattr(main, "find_saves", find)
    body = command(state, "uncertain-commit")
    response = client.post("/api/game/action", params={"packId": PACK}, json=body, headers=FULL)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["resolution"]["ok"]
    assert result["state"]["revision"] == state["revision"] + 1
    assert len(recoveries) == 1
    assert len(commits) == (1 if committed else 2)
    replay = client.post("/api/game/action", params={"packId": PACK}, json=body, headers=FULL)
    assert replay.status_code == 200 and replay.json() == result
    assert len(recoveries) == 1
    assert len(commits) == (1 if committed else 2)
    with sessions() as session:
        saved = read(session, owner, PACK)
        persisted = saved["state"]
        # Compare the real public projection, including derived dossier/action fields.
        projected = project_state(persisted, Registry(load_content_pack_by_id(PACK), persisted))
        assert projected == result["state"], {
            "missing": sorted(set(projected) - set(result["state"])),
            "extra": sorted(set(result["state"]) - set(projected)),
            "different": sorted(key for key in projected.keys() & result["state"].keys()
                                if projected[key] != result["state"][key]),
        }
