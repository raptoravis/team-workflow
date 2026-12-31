"""Disposable V3 travel preview data; all journeys use the product action routes."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
import tempfile
import uuid


PACK_ID = "mtw_travel_preview"
WORLD_ID = "world_journey"
ORIGIN_ID = "room_start"
DESTINATION_ID = "room_inn"
LOCKED_ID = "room_locked"
ORIGIN_NPC_ID = "npc_travel_guide"
DESTINATION_NPC_ID = "npc_travel_host"
CURRENCY_ID = "coin"
FARE = 3
LOCKED_FARE = 200
TIME_COST = 1
# V3 canonical moves are explicitly free in app.rules.daily._base_cost.
DAILY_COST = 0
LOCKED_REASON = "尚需二百枚銅錢才能前往雲上山莊。"


def travel_pack():
    """Return a private copy of the strictly compiled, authored V3 fixture."""
    return deepcopy(_travel_pack())


@lru_cache(maxsize=1)
def _travel_pack():
    from app.content import compile_pack
    from app.creator.generation.persistence import write_sources
    from tests.test_journey import journey_pack

    pack = journey_pack()
    pack.update(packId=PACK_ID, contentVersion="1.0.0")
    manifest = pack["manifest"]
    manifest.update(id="manifest_" + PACK_ID, pack_id=PACK_ID, content_version="1.0.0",
                    actionRulesVersion=3, language="zh-TW", is_default=False,
                    metrics=[dict(id="energy", label="精神", initial=100, min=0, max=100,
                                  perTurnDelta=0, perRestDelta=0, hudSlot=1)], lootPools=[],
                    tools=[dict(id="qa_travel_observe", label="觀察林道", shortLabel="觀察林道",
                                llmDescription="Observe the trail without moving or changing resources.",
                                allowedRiskTiers=["steady"], budgetClass="low", roomIds=[ORIGIN_ID],
                                costAtoms=[], failureAtoms=[],
                                successAtoms=[dict(kind="fact.set", target="qa_trail_seen", value=True)])])
    manifest.pop("migrations", None)
    manifest["presentation"].update(
        campaign_title="山谷行旅 · 地圖預覽", campaign_tagline="可見不等於可抵達",
        campaign_image="/assets/greystone/greystone-square.png", region_label="山谷林道",
        save_title="山谷行旅驗收", default_objective="搭車前往山間客舍；途中可停留，再繼續行程。",
        time_slot_labels=dict(late_afternoon="午後", dusk="黃昏", first_watch="初更", midnight="午夜"))
    # Keep an explicit clock: the daily transform otherwise strips movement time.
    manifest["daily_actions"].update(controls_time=False, action_costs={}, rest_rooms=[DESTINATION_ID])
    pack["entities"] = [entity for entity in pack["entities"]
                        if entity["id"] not in ("encounter_rest", "event_rest", "event_resolve_rest")]
    by_id = {entity["id"]: entity for entity in pack["entities"]}
    initial = next(entity for entity in pack["entities"] if entity["kind"] == "initial_state")
    initial.update(current_room_id=ORIGIN_ID, time_slot_index=0, flags={},
                   currency={CURRENCY_ID: 20}, knowledge=[], rumors=[],
                   inventory=dict(stacks={}, instances=[]), quests={}, facilities={}, relationships={},
                   encounters={"encounter_travel": "dormant"})
    world = by_id[WORLD_ID]
    world.update(name="山谷行旅", description="林道、客舍與尚未到訪的山莊。",
                 room_ids=[ORIGIN_ID, DESTINATION_ID, LOCKED_ID],
                 currencies={CURRENCY_ID: dict(name="銅錢")})
    by_id[ORIGIN_ID].update(name="谷口林道", description="嚮導在林道口送行。前往客舍需付三枚銅錢，途中可暫停或查看見聞。",
                            image="/assets/greystone/greystone-square.png")
    by_id[DESTINATION_ID].update(name="山間客舍", description="掌櫃在門口迎客。林道嚮導仍留在出發地。",
                                 image="/assets/greystone/greystone-inn.png")
    pack["entities"].append(dict(kind="room", id=LOCKED_ID, name="雲上山莊",
                                  description="山莊清楚標在地圖上，但車資是二百枚銅錢；你尚未到訪。",
                                  image="/assets/greystone/greystone-tower.png"))
    for npc_id, name, room_id, role, image in (
            (ORIGIN_NPC_ID, "林道嚮導", ORIGIN_ID, "送行嚮導", "/assets/greystone/greystone-haper.png"),
            (DESTINATION_NPC_ID, "客舍掌櫃", DESTINATION_ID, "迎客掌櫃", "/assets/greystone/greystone-tobin.png")):
        pack["entities"].append(dict(
            kind="npc", id=npc_id, name=name, room_id=room_id, role=role,
            description=name + "留在此處，不會隨旅人移動。", image=image, target_type="npc",
            marker=dict(icon="npc", priority=80, x=50, y=50), visible_conditions=[],
            available_conditions=[], dialogue="一路平安，請按自己的步調旅行。", schedule=[],
            capabilities=["dialogue"], actions=[]))

    locked = deepcopy(by_id["travel_out"])
    locked.update(id="travel_locked", name="前往雲上山莊", destination_room_id=LOCKED_ID)
    locked["actions"][0].update(id="action_travel_locked")
    pack["entities"].append(locked)
    for travel in (by_id["travel_out"], by_id["travel_back"], locked):
        destination = travel["destination_room_id"]
        fare = LOCKED_FARE if destination == LOCKED_ID else FARE
        travel.update(target_type="travel", role="行旅路線", marker=dict(icon="travel", priority=60, x=70, y=45),
                      visible_conditions=[], available_conditions=[])
        action = travel["actions"][0]
        action.update(
            label="前往" + {ORIGIN_ID: "谷口林道", DESTINATION_ID: "山間客舍", LOCKED_ID: "雲上山莊"}[destination],
            capability="travel", time_cost=TIME_COST,
            conditions=[dict(type="currency", target=CURRENCY_ID, operator="gte", value=fare)],
            effects=[],
            payload=dict(kind="operation", version=1, verb="move"),
            verb_template=dict(version=1, verb="move", event=dict(
                version=1, kind="move", from_room_id=travel["room_id"],
                routes=[dict(id=destination, room_id=destination, label="沿山路前往目的地")])),
            feedback=dict(success="你已支付車資並抵達目的地。",
                          failure=LOCKED_REASON if destination == LOCKED_ID else "需要三枚銅錢才能搭車。",
                          next="先在此處停留，或選擇其他路線。"))
        # Canonical move effects cannot contain currency transfers. A native
        # room-enter tariff settles inside the same real arrival transaction;
        # the authored currency condition remains the departure/arrival gate
        # and the source of the map preview's fare.
        tariff_id = "event_fare_" + travel["id"]
        pack["entities"].append(dict(
            kind="event", id=tariff_id, name="抵達時支付車資", trigger="room_enter",
            priority=20, once=False, cooldown=0,
            conditions=[dict(type="room", operator="eq", value=destination)],
            effects=[dict(type="currency", operation="remove", target=CURRENCY_ID, value=fare,
                          source_id=tariff_id, reason="支付行旅車資。")],
            aftermath="車資已付清；你可以在目的地自由活動。"))
    # The product journey checkpoint blocks terminal arrival until its real native
    # encounter is handled or dismissed; reset never manufactures a paused journey.
    encounter = by_id["encounter_travel"]
    encounter.pop("initial_status", None)
    encounter.update(name="路旁石壁", encounter_type="exploration", description="石壁上有一道新痕跡；可以觀察，也可以略過並繼續行程。",
                     target_type="encounter", role="途中見聞", marker=dict(icon="encounter", priority=70, x=45, y=45),
                     dialogue="路旁留下新的痕跡。", aftermath="你記住了途中見聞。")
    for action in encounter["actions"]:
        action["capability"] = "inspect"
    for event in (entity for entity in pack["entities"] if entity["kind"] == "event"):
        event.setdefault("name", "行旅見聞更新")
        event.setdefault("cooldown", 0)
        event.setdefault("aftermath", "繼續原來的行程。")
    with tempfile.TemporaryDirectory(prefix="mtw-travel-compile-") as directory:
        write_sources(Path(directory), pack)
        return compile_pack(Path(directory))


def _snapshot(state, npc_ids):
    daily = state["daily"]
    return dict(currentRoomId=state["currentRoomId"], currency=state["currency"][CURRENCY_ID],
                points=daily["points"], spent=daily["spent"], timeSlotIndex=state["timeSlotIndex"],
                npcIds=sorted(npc_ids))


def install(app, root):
    """Register a reset confined to the disposable database and its issued users."""
    from fastapi import Depends, HTTPException, Response
    from sqlalchemy import select
    from app.auth.deps import get_current_user
    from app.auth.models import User
    from app.english_openings import new_game_copy
    from app.main import empty_journal
    from app.rules import Registry, fresh_state
    from app.storage import Save, SaveOwner, write
    from app.world_character import platform_avatar

    fixture_root = Path(root).resolve()

    @app.post("/api/_verify/travel-preview")
    def reset_travel(response: Response, user=Depends(get_current_user)):
        owner = SaveOwner(user_id=int(user["id"]))
        pack = travel_pack()
        with app.state.sessions.begin() as db:
            bind = db.get_bind()
            database = bind.url.database
            identity = db.get(User, owner.user_id)
            if (bind.dialect.name != "sqlite" or not database or database == ":memory:"
                    or not Path(database).resolve().is_relative_to(fixture_root)
                    or owner.user_id < 100_000_100_001 or identity is None
                    or identity.display_name != "Verify Runner"):
                raise HTTPException(403, "Travel fixture requires its disposable SQLite identity")
            avatar = platform_avatar(db, owner.user_id, None)
            avatar.pop("defaultLevelMode", None)
            state = fresh_state(pack, seed=42, avatar=avatar)
            # Knowledge is not a visit or permission: the locked room remains new.
            state["mapExploration"] = dict(version=1, rooms=[ORIGIN_ID, DESTINATION_ID, LOCKED_ID], routes={})
            for saved in db.scalars(select(Save).where(
                    Save.owner_user_id == owner.user_id, Save.pack_id == PACK_ID)):
                db.delete(saved)
            db.flush()
            app.state.active_save_cache.invalidate(owner.user_id, None, PACK_ID)
            memory = uuid.uuid4().hex
            data = dict(state=state, journal=empty_journal(), paused=None,
                        memoryScopeId=memory, productRunId=memory)
            new_game_copy(data, pack)
            write(db, owner, PACK_ID, data)
        registry = Registry(pack, state)
        route = registry.actions["action_travel_out"]["verb_template"]["event"]["routes"][0]
        locked_route = registry.actions["action_travel_locked"]["verb_template"]["event"]["routes"][0]
        initial = _snapshot(state, [ORIGIN_NPC_ID])
        arrived = dict(initial, currentRoomId=DESTINATION_ID, currency=initial["currency"] - FARE,
                       timeSlotIndex=initial["timeSlotIndex"] + TIME_COST, npcIds=[DESTINATION_NPC_ID])
        response.headers["Cache-Control"] = "no-store"
        return dict(
            pack_id=PACK_ID, path="/scripts/" + PACK_ID + "?saveSlot=1&resume=1", isolated=True,
            world_id=WORLD_ID, origin_id=ORIGIN_ID, destination_id=DESTINATION_ID, locked_id=LOCKED_ID,
            origin_name="谷口林道", destination_name="山間客舍", locked_name="雲上山莊",
            action_id="action_travel_out", target_id="travel_out", route_id=route["id"],
            locked_action_id="action_travel_locked", locked_target_id="travel_locked", locked_route_id=locked_route["id"],
            locked_reason=LOCKED_REASON, locked_fare=LOCKED_FARE,
            origin_npc_id=ORIGIN_NPC_ID, origin_npc_name="林道嚮導",
            destination_npc_id=DESTINATION_NPC_ID, destination_npc_name="客舍掌櫃",
            encounter_id="encounter_travel", currency_id=CURRENCY_ID, fare=FARE, daily_cost=DAILY_COST,
            time_cost=TIME_COST,
            expected=dict(initial=initial, arrived=arrived, initialVisitedRooms=[ORIGIN_ID],
                          arrivedVisitedRooms=[ORIGIN_ID, DESTINATION_ID],
                          unvisitedRoomIds=[LOCKED_ID], arrivalTurn=state["turn"] + 1,
                          controlsFree=True, settlement="arrival_only", dailyCostSemantics="v3_move_is_free"),
            state=state)
