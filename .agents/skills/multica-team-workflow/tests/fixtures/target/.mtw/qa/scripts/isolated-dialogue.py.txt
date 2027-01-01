# MTW synthetic dialogue continuity fixture. Uses real /api/game/action, /api/game/save,
# temporary SQLite, live_item_ownership, and sandboxed staged director prompts.
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.ai_director import staged
from app.ai_director.generate import AIDirectorUnavailable
from app.ai_director.narrative_context import live_item_ownership
from app.context import trusted_turn
from app.core.llm import use_sandbox_llm
from app.english_openings import project_opening_state
from app.rules import tool_runtime
from app.rules.core import Registry, fresh_state
from app.storage import SaveOwner, read, write
from tests.fixtures_v3 import waterworld_pack
from tests.test_director_staged import body


def _record(entry):
    target = Path(os.environ["MTW_DIALOGUE_CONTINUITY_PROOF"])
    with target.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _zh_pack():
    pack = waterworld_pack()
    pack["manifest"]["language"] = "zh-TW"
    next(e for e in pack["entities"] if e["id"] == "npc_su")["inventory"]["stacks"]["item_medkit"] = 2
    next(e for e in pack["entities"] if e["id"] == "item_medkit").update(name="防水急救包", item_type="key_item")
    next(e for e in pack["entities"] if e["id"] == "item_motor_part").update(name="私人護身符", item_type="misc")
    base_tool = next(t for t in pack["manifest"]["tools"] if t["id"] == "barter_su")
    second_tool = deepcopy(base_tool)
    second_tool.update(id="barter_su_last", shortLabel="再換一包", label="再換走最後一份急救包")
    pack["manifest"]["tools"].append(second_tool)
    return pack


def _proposal_token(state, pack, npc_id, tool_id):
    view = project_opening_state(state, pack)
    proposals = view.get("v3NpcActionProposals", {}).get(npc_id, [])
    card = next((c for c in proposals if c.get("toolId") == tool_id), None)
    if card:
        return card["proposalToken"]
    for token, entry in (state.get("v3AmbientNpcContracts") or {}).items():
        contract = entry.get("contract") if isinstance(entry, dict) else None
        if isinstance(contract, dict) and contract.get("toolId") == tool_id and contract.get("npcId") == npc_id:
            return token
    raise AssertionError(f"Missing proposal token for {npc_id}/{tool_id}")


def _followup_prompt(pack, state, npc_id, *, outage=False):
    request = trusted_turn({
        **body(),
        "stateRevision": state["revision"],
        "choiceContractVersion": 1,
        "serverContext": True,
        "settleWithTurn": True,
        "npcContext": {"id": npc_id},
        "recentDialogue": [{"speaker": "npc", "text": "你先看看樓道的情況。"}],
    }, state, pack, None)
    request.pop("resolvedAction", None)
    request["appraisalTarget"] = {"playerText": "我現在手上有幾份急救包？你那邊還剩嗎？"}
    request.update(
        _v3Pack=pack,
        _v3State=state,
        _combinedPublicTurn=True,
        _clientAmbientNpcActions=True,
        _v3SpeechProtocol="line",
    )
    seen = []

    async def receive(req):
        messages = json.loads(req.content)["messages"]
        if "<fact_grounding>" in messages[0]["content"]:
            if outage:
                return httpx.Response(503, json={"error": "simulated_upstream_unavailable"})
            seen.append(messages)
            text = "[tense|neutral|open]\n你手上的份數我記得很清楚。\n#reply 好，我知道了。"
        else:
            text = json.dumps({"actions": [], "proposals": [], "conversationStatus": "open", "consistent": True})
        return httpx.Response(200, json={
            "model": "deepseek-chat",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112},
        })

    with use_sandbox_llm("deepseek", "deepseek-chat", "offline-fixture"):
        result = asyncio.run(staged.generate_staged(request, transport=httpx.MockTransport(receive)))
    assert any("你手上的份數我記得很清楚" in segment.get("text", "")
               for segment in result["npcTurn"]["segments"])
    return seen[0][0]["content"], seen[0][-1]["content"]


@pytest.fixture
def game(tmp_path, monkeypatch):
    pack = _zh_pack()
    initial = fresh_state(pack)
    initial["inventory"]["stacks"].update(item_fresh_water=2, item_motor_part=1)
    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(main, "pack_data", lambda *args, **kwargs: deepcopy(pack))
    app = main.create_app(f"sqlite:///{(tmp_path / 'continuity.db').as_posix()}")
    guest = str(uuid4())
    owner = SaveOwner(guest_key=guest)
    pid = pack["packId"]
    with app.state.sessions.begin() as db:
        write(db, owner, pid, dict(state=initial, journal=main.empty_journal(), paused=None))

    def stored():
        # Compare persisted gameplay state, excluding transient view/proposal tokens.
        with app.state.sessions() as db:
            state = read(db, owner, pid)["state"]
            return {k: state[k] for k in (
                "revision", "turn", "inventory", "npcInventories", "v3ToolUsage",
                "memories", "npcMemories", "relationships", "quests", "relationshipDialogueLedger",
            )}

    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        def save():
            response = client.get("/api/game/save", params={"packId": pid})
            assert response.status_code == 200
            return response.json()["state"]

        def action(state, key, tool="barter_su", *, token=None):
            return client.post("/api/game/action", params={"packId": pid}, json={
                "actionId": tool_runtime.TOOL_PROPOSAL_ACTION_ID,
                "targetId": pack["manifest"]["world_id"],
                "clientStateVersion": state["revision"],
                "idempotencyKey": key,
                "input": {"proposalToken": token or _proposal_token(state, pack, "npc_su", tool)},
            })

        yield pack, initial, action, save, stored


def _assert_transfer(response):
    assert response.status_code == 200
    assert response.json()["resolution"]["toolResolution"]["passed"] is True


def _assert_prompt(pack, state, speaker, quantity, relinquished):
    ownership = live_item_ownership(state, Registry(pack, state), speaker)
    assert ownership["playerHolds"] == [{"name": "防水急救包", "quantity": quantity}]
    assert ownership["speakerNoLongerHolds"] == (["防水急救包"] if relinquished else [])
    system, turn = _followup_prompt(pack, state, speaker)
    assert f"玩家已持有：防水急救包 ×{quantity}" in turn
    assert ("你已不再持有：防水急救包" in turn) is relinquished
    assert "私人護身符" not in turn and "私人護身符" not in system
    assert "最近两轮" in turn and "禁止复用整句" in turn


def test_mtw_partial_and_last_transfer_http_continuity(game):
    pack, initial, action, save, stored = game
    assert initial["npcInventories"]["npc_su"]["stacks"]["item_medkit"] == 2
    _assert_transfer(action(initial, "mtw-continuity-partial"))
    partial = save()
    assert partial["inventory"]["stacks"]["item_medkit"] == 1
    assert partial["npcInventories"]["npc_su"]["stacks"]["item_medkit"] == 1
    for speaker in ("npc_su", "npc_zhang"):
        _assert_prompt(pack, partial, speaker, 1, False)

    _assert_transfer(action(partial, "mtw-continuity-last", "barter_su_last"))
    last = save()
    assert last["inventory"]["stacks"]["item_medkit"] == 2
    assert last["npcInventories"]["npc_su"]["stacks"].get("item_medkit", 0) == 0
    _assert_prompt(pack, last, "npc_su", 2, True)
    _assert_prompt(pack, last, "npc_zhang", 2, False)
    _record({
        "case": "partial_and_last_transfer",
        "partial_player_qty": partial["inventory"]["stacks"]["item_medkit"],
        "partial_npc_remaining": partial["npcInventories"]["npc_su"]["stacks"]["item_medkit"],
        "last_player_qty": last["inventory"]["stacks"]["item_medkit"],
        "last_npc_remaining": last["npcInventories"]["npc_su"]["stacks"].get("item_medkit", 0),
        "speaker_ownership_checked": True,
        "private_item_hidden": True,
    })


def test_mtw_failed_or_replayed_transfer_does_not_duplicate_or_pollute(game):
    pack, initial, action, save, stored = game
    token = _proposal_token(initial, pack, "npc_su", "barter_su")
    _assert_transfer(action(initial, "mtw-continuity-idem", token=token))
    after = save()
    baseline = stored()
    assert baseline["inventory"]["stacks"]["item_medkit"] == 1
    assert baseline["npcInventories"]["npc_su"]["stacks"]["item_medkit"] == 1

    replay = action(initial, "mtw-continuity-idem", token=token)
    _assert_transfer(replay)
    assert stored() == baseline
    stale = action(initial, "mtw-continuity-stale", token=token)
    assert stale.status_code == 409
    assert stored() == baseline
    bad = action(after, "mtw-continuity-invalid-token", token="invalid-forged-token")
    assert bad.status_code == 200
    resolution = bad.json()["resolution"]
    assert resolution["ok"] is False and resolution["lockedReasons"]
    assert resolution["effects"] == resolution["patch"] == []
    assert resolution["beforeHash"] == resolution["afterHash"]
    assert stored() == baseline

    # This failure is scoped to staged speech. It does not simulate a browser or billing retry.
    with pytest.raises(AIDirectorUnavailable) as raised:
        _followup_prompt(pack, after, "npc_su", outage=True)
    failure = raised.value
    assert failure.code == "ai_upstream_busy"
    assert failure.diagnostics["stage"] == "speech"
    assert failure.diagnostics["upstreamStatus"] == 503
    assert stored() == baseline
    _assert_prompt(pack, save(), "npc_su", 1, False)
    assert stored() == baseline
    _record({
        "case": "fault_injection_and_recovery",
        "replay_status": replay.status_code,
        "stale_revision_status": stale.status_code,
        "invalid_token_status": bad.status_code,
        "invalid_token_ok": resolution["ok"],
        "fault_code": failure.code,
        "fault_stage": failure.diagnostics["stage"],
        "upstream_status": failure.diagnostics["upstreamStatus"],
        "gameplay_state_unchanged": True,
        "recovered_after_fault": True,
    })
