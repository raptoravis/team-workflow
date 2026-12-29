"""Executed only in an extracted DokiWorlds backend, under isolated_guard."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.rules.core import Registry
from app.rules.interaction_consent import grant
from app.storage import SaveOwner, read, write
from tests.test_universal_authority import consent_setup


@pytest.mark.parametrize("decision", ["refuse", "agree"])
def test_consent_flow(tmp_path, monkeypatch, decision):
    pack, state, npc = consent_setup()
    aid = "action_basic_request__" + npc
    approved = decision == "agree"
    state["relationships"][npc] = 60 if approved else -40
    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(main, "pack_data", lambda *args, **kwargs: deepcopy(pack))
    app = main.create_app(f"sqlite:///{(tmp_path / 'consent.db').as_posix()}")
    guest = str(uuid4())
    owner = SaveOwner(guest_key=guest)
    pid = pack["packId"]
    with app.state.sessions.begin() as db:
        write(db, owner, pid, dict(state=state, journal=main.empty_journal(), paused=None))

    def stored():
        with app.state.sessions() as db:
            return read(db, owner, pid)["state"]

    def view(rev):
        r = client.get("/api/game/operation-view", params=dict(
            packId=pid, actionId=aid, targetId=npc, stateRevision=rev))
        assert r.status_code == 200
        return r.json()

    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        before = stored()
        initial = view(before["revision"])
        assert initial["action"]["universal"]["consentRequired"] is True
        assert initial["action"]["universal"]["approved"] is False
        assert initial["action"]["available"] is False
        body = dict(actionId=aid, targetId=npc, requestId="mtw-" + decision, stateRevision=before["revision"])
        url = "/api/game/interaction-consent"
        response = client.post(url, params={"packId": pid}, json=body)
        assert response.status_code == 200
        result = response.json()
        assert result["status"] == "decided" and result["approved"] is approved
        assert result["decision"]["decision"] == decision and result["decision"]["source"] == "rules"
        assert client.post(url, params={"packId": pid}, json=body).json() == result
        after = stored()
        assert after["revision"] == before["revision"] + 1 == result["stateRevision"]
        for key in ("turn", "inventory", "npcInventories", "currency", "relationships", "quests", "npcMemories"):
            assert before.get(key) == after.get(key), key
        refreshed = view(after["revision"])
        assert refreshed["action"]["universal"]["approved"] is approved
        assert refreshed["action"]["available"] is approved
        registry = Registry(pack, after)
        action = registry.actions[aid]
        assert bool(grant(after, registry, action)) is approved
        if approved:
            assert any(item["itemId"] == "item_b2" for item in result["decision"]["items"])
            other = next(a for a in registry.actions.values() if a["id"].startswith("action_basic_request__")
                         and a["target_id"] != npc)
            assert not grant(after, registry, other)
            changed = deepcopy(after)
            changed["npcInventories"][npc]["stacks"].pop("item_b2")
            assert not grant(changed, Registry(pack, changed), action)
        assert stored() == after
    # Browser tests consume only synthetic state and actual server projections.
    with (tmp_path.parent / (decision + ".json")).open("x", encoding="utf8") as f:
        json.dump(dict(pack=pack, before=before, after=after, initial=initial, refreshed=refreshed,
                       result=result, aid=aid, npc=npc), f)
