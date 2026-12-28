"""Opt-in, isolated DokiWorlds acceptance tests. No live QA privileges are granted."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from xml.etree import ElementTree

import isolated_web
from setup_workflow import git, repository_id
from testbot_deploy import DOKI, qa_versions
from resources import save

HERE = Path(__file__).resolve().parent
LEGACY_NAME = "legacy-name"
SCOPE = {
    LEGACY_NAME: ("character-creation-avatar-upgrade", LEGACY_NAME),
    "guest-action-save": ("v3-post-action-npc-reaction-english-opening", "guest-action-save"),
    "chapter-travel": ("v3-objective-route-recap", "chapter-travel-scope"),
    "legacy-sqlite-migration": ("guest-trial-save-transfer", "legacy-sqlite-migration"),
    "loopback-assets": ("doki-cli-sdk-authoring", "loopback-asset-origin"),
    "publish-diagnostics": ("creator-auto-publish-playability-gate", "creator-publish-diagnostics"),
    "billing": ("billing-membership-checkout-ledger", None),
    "campaign": ("ad-landing-launch-promo", None),
    "journey": ("home-available-quests-vs-goals", None),
    "transfer": ("guest-trial-save-transfer", None),
    "sessions": ("dsh-advanced-mode-authoring", "session-read-coalescing"),
}
# Supplemental checks never replace a live browser path or confer a worker capability.
TIME_BINDING = "time-binding"
ENCOUNTER = "encounter"
HANDOVER = "handover-with-cards"
QUEST_GATES = "quest-gates-without-cards"
GUEST_PREVIEW = "guest-readonly-preview"
GUEST_PREVIEW_TESTS = {
    "test_one_operation_view_is_readonly_scoped_and_revision_bound": ("False", "True"),
    "test_preparation_reads_storage_when_another_worker_committed": ("operation-view", "ordinary-content"),
}
QUEST_GATE_SCENARIOS = ("current", "wrong-node")
HANDOVER_CASES = tuple(f"test_handover[{scenario}]" for scenario in ("current", "node", "status", "exit", "failure"))
TIME_CASES = (
    "test_fixed_recovery_time_verb_accepts_op_time_and_op_rest[op.time]",
    "test_fixed_recovery_time_verb_accepts_op_time_and_op_rest[op.rest]",
    "test_authored_wait_time_verb_accepts_op_time",
    "test_mismatched_executor_still_raises_interaction_without_shared_executor[op.observe]",
    "test_mismatched_executor_still_raises_interaction_without_shared_executor[op.move]",
)
CHAPTER_CASES = (
    "test_shared_room_does_not_unlock_later_only_rooms_or_quests[room_start]",
    "test_shared_room_does_not_unlock_later_only_rooms_or_quests[room_vault]",
    "test_closed_chapter_is_unreachable_in_authoritative_play",
    "test_clearing_the_first_chapter_opens_the_next_one",
    "test_an_early_offer_waits_until_its_chapter_opens",
    "test_a_playable_cap_ends_the_slice_and_keeps_later_chapters_closed",
    "test_map_checkpoints_record_blocked_and_opened_routes",
)
MIGRATION_CASES = (
    "test_empty_saves_still_migrate_clocks_and_reset_operations",
    "test_save_order_and_skips_across_batches",
    "test_second_batch_conflict_rolls_back_without_reading_the_rest",
    "test_alembic_upgrade_0004_conflict_rolls_back_temp_table_and_retries",
    "test_alembic_upgrade_0004_cleans_leftover_empty_temp_table",
    "test_alembic_upgrade_0004_preserves_populated_temp_table",
    "test_non_transactional_ddl_conflict_drops_temp_table_and_retries",
    "test_legacy_sqlite_direct_upgrade_starts_transaction_for_ddl",
)
GUEST_ACTION_CASES = (
    "test_unconfirmed_action_commit_recovers_once_from_database[rolled-back]",
    "test_unconfirmed_action_commit_recovers_once_from_database[lost-ack]",
    "test_consecutive_actions_read_neither_save_nor_receipt_and_commit_exact_state",
    "test_evicted_save_reloads_current_slot_then_next_action_hits_memory",
    "test_other_worker_same_revision_metadata_is_preserved_by_conflict_reload",
    "test_other_worker_advanced_revision_is_not_overwritten",
    "test_stale_command_stops_before_content_preparation",
    "test_same_revision_receipt_collision_replays_without_double_applying",
    "test_greystone_consecutive_actions_use_memory_without_save_or_receipt_reads",
    "test_greystone_unconfirmed_commit_recovers_once_and_replays[rolled-back]",
    "test_greystone_unconfirmed_commit_recovers_once_and_replays[lost-ack]",
)
FIXED_CASES = {
    LEGACY_NAME: ("test_legacy_avatar_home",),
    GUEST_PREVIEW: tuple(f"{name}[{variant}]" for name, variants in GUEST_PREVIEW_TESTS.items()
                         for variant in variants),
    HANDOVER: HANDOVER_CASES,
    QUEST_GATES: tuple(f"test_quest_gate[{scenario}]" for scenario in QUEST_GATE_SCENARIOS), "guest-action-save": GUEST_ACTION_CASES, "chapter-travel": CHAPTER_CASES,
               "legacy-sqlite-migration": MIGRATION_CASES,
               "loopback-assets": ("test_pull_draft_loopback_forwarded_host_origin",)}
PYTEST = {
    LEGACY_NAME: ["test_mtw_legacy_avatar_home.py"],
    GUEST_PREVIEW: ["test_operation_view.py::" + name for name in GUEST_PREVIEW_TESTS],
    HANDOVER: ["test_mtw_synthetic_handover.py"],
    QUEST_GATES: ["test_mtw_synthetic_quest_gates.py"],
    "guest-action-save": ["test_action_active_save.py", "test_mtw_guest_action.py"],
    "chapter-travel": ["test_chapter_slice.py::" + name for name in CHAPTER_CASES],
    "legacy-sqlite-migration": ["test_account_scoped_saves_migration.py"],
    "loopback-assets": ["test_authoring_cli.py::test_pull_draft_loopback_forwarded_host_origin"],
    "publish-diagnostics": ["creator/test_auto_publish_playability_gate.py::TestTrilingualPublishGateAndDiagnostics::" + name
        for name in ("test_publish_endpoint_localizes_gate_rejections_in_all_locales",
                     "test_publish_endpoint_rejects_unmaterialized_oss_content_with_coded_409_in_all_locales")],
    ENCOUNTER: ["test_tool_director_http.py::test_http_v3_encounter_staged_settlement_multi_round_reentry_and_timeout_recovery"],
    TIME_BINDING: ["creator/test_auto_publish_playability_gate.py::TestTimeVerbOperationBindings"],
    "billing": ["test_subscription_payments.py"],
    "campaign": ["test_launch_promo.py::test_hot_config_public_v3_only"],
    "journey": ["test_save_listing.py::test_finished_journey_keeps_unaccepted_quests_out_of_the_active_summary",
                "test_save_listing.py::test_home_journey_uses_the_latest_slots_quest_even_after_browsing_another_pack"],
    "transfer": ["test_launch_promo.py::" + name for name in (
        "test_full_old_account_30_preserves_guest_progress_without_overwrite",
        "test_shared_30_then_new_account_continues",
        "test_full_account_claim_cannot_move_to_another_login_or_outlive_guest_expiry",
        "test_concurrent_migration_only_one_account_can_claim",
        "test_oauth_partial_capacity_and_rollback")],
    "sessions": ["test_dsh_read_locks.py"],
}
VITEST = {
    ENCOUNTER: ["free-roam/ui/story-hook.test.tsx", "free-roam/ui/npc-action-counts.test.ts"],
    "billing": ["components/SubscriptionCheckout.test.tsx", "components/PaypalCheckoutReturn.test.tsx"],
    "campaign": ["components/PlayLaunchBanner.test.tsx", "lib/launch-promo.test.ts",
                 "components/lp-call.test.tsx", "lib/lp-stream.test.ts",
                 "lib/campaign-attribution.test.ts", "lib/guest-landing.test.ts"],
    "journey": ["components/home-parity.test.tsx"],
    "transfer": ["lib/post-login-home.test.ts", "components/LoginDialogRecovery.test.tsx",
                 "components/GuestWorldHeader.test.tsx", "components/GameSaveNavigation.test.tsx"],
}


HANDOVER_TEST = '''
# MTW synthetic delivery fixture. Uses the real action endpoint and SQLite.
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.rules import Registry, fresh_state
from app.rules.continuous_cards import card_for_action, gate_reasons
from app.storage import SaveOwner, write
from tests.test_continuous_cards import _pack
from tests.test_quest_contract_runtime import compiled, contract, game_goal, play


@pytest.mark.parametrize("scenario", ("current", "node", "status", "exit", "failure"))
def test_handover(tmp_path, monkeypatch, scenario):
    pack = compiled(tmp_path / "synthetic-delivery", contract(game_goal("delivery")))
    aid = "action_quest_1_goal_1_deliver"
    config = _pack()["manifest"]["continuous_cards"]
    card = config["cards"][0]
    card.update(actions=[aid], copies=0)
    config.update(cards=[card], npcs=[])
    pack["manifest"]["continuous_cards"] = config

    state = fresh_state(pack)
    state["inventory"]["stacks"]["item_1"] = 1
    state = play(pack, state, "action_accept_quest_1", "quest_1")
    quest = next(entity for entity in pack["entities"] if entity["id"] == "quest_1")
    node = next(entry for entry in quest["nodes"] if entry["id"] == state["quests"]["quest_1"]["node"])
    # Reuse the compiler's completion destination and conditions. An active-to-active
    # self-loop generates an advance operation, which the v2 lifecycle rejects.
    completion = next(edge for edge in node["automatic_transitions"] if edge["status"] == "completed")
    transition = dict(deepcopy(completion), id="mtw_synthetic_delivery", action_id=aid,
                      from_statuses=["active"], outcome="success", gates_action=False)
    node.setdefault("transitions", []).append(transition)
    if scenario == "node":
        state["quests"]["quest_1"]["node"] = quest["initial_node_id"]
        assert quest["initial_node_id"] != node["id"]
    elif scenario == "status":
        state["quests"]["quest_1"]["status"] = "abandoned"
    elif scenario == "exit":
        transition["exit_verb"] = "abandon"
    elif scenario == "failure":
        transition["outcome"] = "failure"

    registry = Registry(pack, state)
    action = registry.actions[aid]
    assert card_for_action(action, registry)["id"] == card["id"]
    assert state["continuousCards"]["enabled"]
    assert card["id"] not in {entry["cardId"] for entry in state["continuousCards"]["hand"]}
    succeeds = scenario == "current"
    assert bool(gate_reasons(action, state, registry)) is not succeeds

    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(main, "pack_data", lambda *args, **kwargs: deepcopy(pack))
    app = main.create_app(f"sqlite:///{(tmp_path / 'synthetic.db').as_posix()}")
    guest = str(uuid4())
    with app.state.sessions.begin() as session:
        write(session, SaveOwner(guest_key=guest), pack["packId"],
              {"state": state, "journal": main.empty_journal(), "paused": None})
    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        response = client.post("/api/game/action", params={"packId": pack["packId"]}, json={
            "actionId": aid, "targetId": "npc_1", "clientStateVersion": state["revision"],
            "idempotencyKey": "mtw-synthetic-delivery", "input": {},
        })
        assert response.status_code == 200, response.text
        resolution = response.json()["resolution"]
        assert resolution["ok"] is succeeds, resolution.get("lockedReasons")
        saved = client.get("/api/game/save", params={"packId": pack["packId"]})
        assert saved.status_code == 200, saved.text
    after = saved.json()["state"]
    assert after["inventory"]["stacks"].get("item_1", 0) == int(not succeeds)
    assert after["quests"]["quest_1"]["status"] == (
        "completed" if succeeds else state["quests"]["quest_1"]["status"]
    )
'''



QUEST_GATES_TEST = '''
# MTW synthetic delivery fixture. The save endpoint and rules use real backend code.
from copy import deepcopy
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.rules import Registry, available_actions, fresh_state
from app.rules.continuous_cards import config
from app.storage import SaveOwner, read, write
from tests.test_quest_contract_runtime import compiled, contract, game_goal, play


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_quest_gate(tmp_path, monkeypatch, scenario):
    pack = compiled(tmp_path / "synthetic-quest-gates", contract(game_goal("delivery")))
    pack["manifest"].pop("continuous_cards", None)
    aid = "action_quest_1_goal_1_deliver"
    quest = next(row for row in pack["entities"] if row["id"] == "quest_1")

    # Include the synthetic action in the same batch used by receipt-backed deliveries.
    quest["task_contract"]["goals"][0]["target"]["receiptListener"] = True

    state = fresh_state(pack)
    state["inventory"]["stacks"]["item_1"] = 1
    state = play(pack, state, "action_accept_quest_1", "quest_1")
    progress = state["quests"]["quest_1"]
    assert progress["status"] == "active"
    node = next(row for row in quest["nodes"] if row["id"] == progress["node"])
    completion = next(edge for edge in node["automatic_transitions"] if edge["status"] == "completed")
    node.setdefault("transitions", []).append(dict(
        deepcopy(completion), id="mtw_synthetic_gate", action_id=aid,
        from_statuses=["active"], conditions=[], outcome="success", gates_action=True,
    ))
    assert progress["node"] != quest["initial_node_id"]
    available = scenario == "current"
    if not available:
        progress["node"] = quest["initial_node_id"]

    registry = Registry(pack, state)
    assert not config(registry)
    assert not state.get("continuousCards", {}).get("enabled")
    before = deepcopy(state)
    rows = available_actions(state, pack, "npc_1", action_ids={aid})
    assert len(rows) == 1 and rows[0]["id"] == aid
    independent = rows[0]
    assert independent["available"] is available
    assert not independent.get("continuous")
    from app.rules.runtime import action_copy
    assert independent["lockedReasons"] == (
        [] if available else [action_copy(registry, "this_action_is_not_available_at_the")]
    )
    assert state == before

    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(main, "pack_data", lambda *args, **kwargs: deepcopy(pack))
    app = main.create_app(f"sqlite:///{(tmp_path / 'synthetic.db').as_posix()}")
    guest = str(uuid4())
    owner = SaveOwner(guest_key=guest)
    with app.state.sessions.begin() as session:
        write(session, owner, pack["packId"], {"state": state, "journal": main.empty_journal(), "paused": None})
    with app.state.sessions() as session:
        persisted = read(session, owner, pack["packId"])
    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        response = client.get("/api/game/save", params={"packId": pack["packId"]})
        assert response.status_code == 200, response.text
    projected = response.json()["state"]
    batch = projected["npcActionAvailability"][aid]
    assert {key: batch[key] for key in ("available", "lockedReasons")} == {
        key: independent[key] for key in ("available", "lockedReasons")
    }
    assert projected["quests"]["quest_1"] == before["quests"]["quest_1"]
    with app.state.sessions() as session:
        assert read(session, owner, pack["packId"]) == persisted
    with (tmp_path.parent / f"mtw-quest-gate-{scenario}.json").open("x", encoding="utf8") as output:
        json.dump(dict(pack=pack, state=projected, expected=independent["lockedReasons"]), output)
'''.replace("SCENARIOS", repr(QUEST_GATE_SCENARIOS))


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def clean_env(root):
    # Keep OS and tool discovery only. Never import account, proxy, DB or payment settings.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE",
        "LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME", "PLAYWRIGHT_BROWSERS_PATH"}}
    return dict(env, TEMP=str(root), TMP=str(root), TMPDIR=str(root), CI="1",
                PYTHONUTF8="1", NEXT_TELEMETRY_DISABLED="1", BACKEND_URL="http://127.0.0.1:1",
                LP_BACKEND_URL="http://127.0.0.1:1", E2E_POSTHOG_ACCEPTANCE="0")


def run(args, cwd, env, timeout=240, *, input=None):
    str_args = [os.fspath(a) for a in args]
    with subprocess.Popen(
        str_args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=(os.name != "nt"),
    ) as proc:
        try:
            stdout, _ = proc.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_process_tree(proc)
            raise
        return subprocess.CompletedProcess(str_args, proc.returncode, stdout, None)


def extract(repo, dest, sha, web):
    paths = ["backend", "packages", "scripts", "frontend" if web else "frontend/messages"]
    extract_paths(repo, dest, sha, paths)


def extract_paths(repo, dest, sha, paths):
    require(re.fullmatch("[0-9a-f]{40}", sha) and not dest.exists(), "invalid snapshot")
    archive = dest.parent / "code.zip"
    subprocess.run(["git", "-C", repo, "--no-replace-objects", "archive", "--format=zip", "-o", archive, sha, *paths,
                    ":(exclude,glob)**/.env*", ":(exclude,glob)**/*.pem", ":(exclude,glob)**/*.key"],
                   check=True, timeout=150, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with zipfile.ZipFile(archive) as data:
        for entry in data.infolist():
            path = Path(entry.filename)
            require(not path.is_absolute() and ".." not in path.parts and not path.name.startswith(".env")
                    and not (entry.external_attr >> 16) & 0o170000 == 0o120000,
                    "unsafe snapshot entry")
        data.extractall(dest)
    archive.unlink()


@contextmanager
def dependencies(frontend, modules, env):
    # Use an ephemeral link on the same volume. Never walk the linked dependency tree during cleanup.
    link = frontend / "node_modules"
    require(modules.is_dir() and not link.exists(), "missing or conflicting node_modules")
    if os.name == "nt":
        subprocess.run(["node", "-e", "require('node:fs').symlinkSync(process.argv[1],process.argv[2],'junction')",
                        modules, link], cwd=frontend, env=env, check=True, timeout=15, stderr=subprocess.DEVNULL)
    else:
        link.symlink_to(modules, target_is_directory=True)
    try:
        require(link.resolve() == modules.resolve(), "dependency link changed")
        yield
    finally:
        if link.resolve() == modules.resolve():
            if os.name == "nt":
                link.rmdir()
            else:
                link.unlink()


LEGACY_NAME_BACKEND = '''# MTW synthetic legacy avatar fixture.
import json
from pathlib import Path
from app.collection.models import PlayerAvatar
from fastapi.testclient import TestClient
import pytest
from app.main import create_app
from tests.creator.auth import creator_auth_headers


@pytest.fixture
def account(tmp_path):
    owner = 100_000_000_001
    app = create_app(f"sqlite:///{(tmp_path / 'legacy-name.db').as_posix()}")
    headers = creator_auth_headers(app, user_id=owner)
    with TestClient(app) as client:
        yield app, client, headers, owner


def test_legacy_avatar_home(account):
    app, client, headers, owner = account
    initial = client.get("/api/home", headers=headers)
    assert initial.status_code == 200
    selected = initial.json()["player"]["id"]
    matrix = [("Traveler", None), ("旅人", None), ("TRAVELER", None),
              ("Unnamed Traveler", None), ("Traveler", False), ("旅人", False)]
    with app.state.sessions() as session:
        original = session.get(PlayerAvatar, selected)
        settings = json.loads(original.settings_json)
        settings.pop("isDefaultDisplayName", None)
        for index, (name, origin) in enumerate(matrix):
            values = {**settings, "displayName": name}
            if origin is not None:
                values["isDefaultDisplayName"] = origin
            row = original if index == 0 else PlayerAvatar(user_id=owner, id=f"mtw-legacy-{index}")
            row.settings_json = json.dumps(values)
            session.add(row)
        session.commit()

    for lang in ("en", "zh-TW"):
        response = client.get("/api/home", headers={**headers, "Accept-Language": lang})
        assert response.status_code == 200
        home = response.json()
        assert home["defaultAvatarId"] == home["player"]["id"] == selected
        rows = {row["id"]: row for row in home["avatars"]}
        assert len(rows) == len(matrix)
        for index, (name, origin) in enumerate(matrix):
            row = rows[selected if index == 0 else f"mtw-legacy-{index}"]
            assert row["displayName"] == name
            assert ("isDefaultDisplayName" in row) == (origin is not None)
            assert row.get("isDefaultDisplayName") is origin
        if lang == "en":
            with (Path.cwd().parent / "legacy-name-home.json").open("x", encoding="utf8") as proof:
                json.dump({key: home[key] for key in ("avatars", "avatarCount", "player", "defaultAvatarId")}, proof)
'''


LEGACY_NAME_COMPONENT = '''
  it('checks the isolated home payload in both locales', async () => {
    const client = new QueryClient()
    clients.push(client)
    const selected = legacyHome.defaultAvatarId
    window.history.replaceState(null, '', '/home?panel=character')
    api.fetchHome.mockResolvedValue(legacyHome)
    const view = render(archive(client, 'en'))
    for (const [locale, copy] of [['en', english], ['zh-TW', traditional]] as const) {
      view.rerender(archive(client, locale))
      const picker = await screen.findByRole('combobox', { name: copy.avatar.heading })
      expect(picker).toHaveValue(selected)
      const expected = new Map([
        [selected, copy.hub.playerFallback], ['mtw-legacy-1', copy.hub.playerFallback],
        ['mtw-legacy-2', 'TRAVELER'], ['mtw-legacy-3', 'Unnamed Traveler'],
        ['mtw-legacy-4', 'Traveler'], ['mtw-legacy-5', '旅人'],
      ])
      expect(new Map(within(picker).getAllByRole<HTMLOptionElement>('option')
        .map(option => [option.value, option.textContent]))).toEqual(expected)
    }
    fireEvent.click(screen.getByRole('button', { name: traditional.avatar.edit }))
    expect(await screen.findByRole('textbox', { name: traditional.avatarSetup.name })).toHaveValue('Traveler')
    expect(api.saveAvatar).not.toHaveBeenCalled()
  })
'''


def run_legacy_name_components(frontend, env):
    test_dir = frontend / "tests/unit/components"
    source = (test_dir / "HomeTab.test.tsx").read_text(encoding="utf8")
    marker = "  it('localizes legacy placeholder options"
    require(source.count(marker) == 1, "missing legacy selector test anchor")
    proof = json.loads((frontend.parent / "legacy-name-home.json").read_text(encoding="utf8"))
    fixture = "const legacyHome = { ...home(), ..." + json.dumps(proof) + "}\n"
    target = test_dir / "HomeTab.mtw-legacy-name.test.tsx"
    with target.open("x", encoding="utf8") as stream:
        stream.write(source.replace(marker, fixture + LEGACY_NAME_COMPONENT + marker))
    count = run_vitest(frontend, env, [target.relative_to(frontend).as_posix()],
                       frontend.parent / "legacy-name-components.json",
                       test_name="checks the isolated home payload in both locales")
    return dict(component_cases=count, home_http={"en": 200, "zh-TW": 200})


def run_backend(case, backend, python, env):
    if case == LEGACY_NAME:
        with (backend / "tests/test_mtw_legacy_avatar_home.py").open("x", encoding="utf8") as fixture:
            fixture.write(LEGACY_NAME_BACKEND)

    if case == HANDOVER:
        with (backend / "tests/test_mtw_synthetic_handover.py").open("x", encoding="utf8") as fixture:
            fixture.write(HANDOVER_TEST)
    if case == QUEST_GATES:
        with (backend / "tests/test_mtw_synthetic_quest_gates.py").open("x", encoding="utf8") as fixture:
            fixture.write(QUEST_GATES_TEST)
    if case == "guest-action-save":
        target = backend / "tests/test_mtw_guest_action.py"
        require(not target.exists(), "guest acceptance module conflicts with snapshot")
        target.write_bytes((HERE / "isolated_guest_action.py").read_bytes())
    report = backend.parent / (case + ".xml")
    args = [python, "-m", "pytest", "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
    if case == "publish-diagnostics" or case in FIXED_CASES:
        args = [python, "-I", "-X", "utf8", HERE / "isolated_guard.py", backend.parent.parent,
                "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
        env = dict(env, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", DATABASE_URL="sqlite:///:memory:", APP_ENV="dev",
                   HOME=str(backend.parent.parent), USERPROFILE=str(backend.parent.parent),
                   MTW_PUBLISH_PROOF=str(backend.parent / "publish-proof.ndjson"))
        if case == "publish-diagnostics":
            args.extend(["-p", "isolated_publish"])
        if case == QUEST_GATES:
            args.extend(["--basetemp", backend.parent / "quest-gate-data"])
        if case == LEGACY_NAME:
            args.extend(["--basetemp", backend.parent / "legacy-name-data"])
    if case == "journey":
        # These local fixture assets have no cloud bucket. Only substitute URL generation.
        (backend / "mtw_assets.py").write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef fixture_assets(monkeypatch):\n"
            "    monkeypatch.setattr('app.oss_client.presign_url', lambda *a, **kw: 'https://assets.invalid/qa.webp')\n",
            encoding="utf8")
        args.extend(["-p", "mtw_assets"])
    args.extend("tests/" + node for node in PYTEST[case])
    result = run(args, backend, env)
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    names = [t.get("name", "") for t in tests]
    require(result.returncode == 0 and tests and not any(t.find(k) is not None for t in tests
            for k in ("failure", "error", "skipped")), "backend tests failed or skipped")
    if case in FIXED_CASES:
        require(sorted(names) == sorted(FIXED_CASES[case]), "incomplete isolated path evidence")
        return dict(pytest=len(tests), cases=names, evidence="isolated_backend_contracts",
                    network="denied", subprocess="denied", sqlite="sandbox_only")
    if case == TIME_BINDING:
        require(sorted(names) == sorted(TIME_CASES), "missing or duplicate time binding evidence")
        return dict(pytest=len(tests), cases=names, evidence="isolated_executor_only")
    if case == "publish-diagnostics":
        prefix = "test_publish_endpoint_"
        expected = {prefix + "localizes_gate_rejections_in_all_locales[" + locale + "-" + scenario + "-" + code + "]"
                    for locale in ("en", "zh-CN", "zh-TW") for scenario, code in (
                        ("legacy_rules", "creator_runtime_incompatible"),
                        ("placeholder_art", "creator_missing_media_fallback"),
                        ("playability_failed", "creator_draft_validation_required"),
                        ("guest_ineligible", "creator_runtime_incompatible"))}
        expected.update(prefix + "rejects_unmaterialized_oss_content_with_coded_409_in_all_locales[" + locale + "]"
                        for locale in ("en", "zh-CN", "zh-TW"))
        require(len(names) == 15 and set(names) == expected, "incomplete publish rejection matrix")
        proof = [json.loads(line) for line in Path(env["MTW_PUBLISH_PROOF"]).read_text(encoding="utf8").splitlines()]
        require(len(proof) == 15 and all(row["draft_unchanged"] and row["status"] == 409 for row in proof),
                "missing unchanged draft evidence")
        return dict(pytest=15, cases=names, evidence="isolated_publish_rejections",
                    network="denied", subprocess="denied", sqlite="sandbox_only", http=proof)
    expected = {
        "billing": ["test_oneoff_verified_checkout_replay_grants_once_and_preserves_paid_time",
                    "test_reconcile_and_cancel_are_owner_scoped_and_cannot_grant",
                    "test_concurrent_same_reference_checkout_creation_keeps_one_durable_intent"],
        "sessions": ["test_same_key_shares_one_successful_read"],
    }.get(case, [item.partition("::")[2] for item in PYTEST[case]])
    require(all(any(n.split("[")[0] == x for n in names) for x in expected), "incomplete backend cases")
    details = {"pytest": len(tests)}
    if case == "sessions":
        db = run([python, "-I", HERE / "isolated_dsh.py"], backend,
                 dict(env, ADVANCED_MODE_ENABLED="true"), timeout=225)
        require(not db.returncode, "isolated MySQL test failed")
        proof = json.loads(db.stdout.splitlines()[-1])
        require(proof["database"] == "mysql-tcp" and proof["locks_after"] == 0
                and proof["normal"]["successes"] == proof["recovery"]["successes"] == 50
                and proof["normal"]["list_select_attempts"] == 1 and proof["recovery"]["list_select_attempts"] == 2
                and proof["recovery"]["cancelled_and_replaced"] == proof["recovery"]["injected_failures"] == 1
                and proof["normal"]["cache_hit"] and proof["recovery"]["cache_hit"], "invalid MySQL evidence")
        details["mysql"] = proof
    return details


def run_unit(case, frontend, env):
    path = frontend.parent / (case + ".json")
    files = ["tests/unit/" + f for f in VITEST[case]]
    count = run_vitest(frontend, env, files, path)
    if case == "journey":
        labels = set()
        for lang in ("zh-CN", "zh-TW", "en"):
            messages = json.loads((frontend / "messages" / (lang + ".json")).read_text(encoding="utf8"))["hub"]
            labels.update(messages[key].strip() for key in ("homeJourneyGoal", "homeJourneyOffered"))
        require(len(labels) == 6 and "" not in labels, "missing or conflated quest labels")
    return {"vitest": count}


def run_vitest(frontend, env, files, path, *, timeout=240, test_name=None):
    selection = ["-t", test_name] if test_name else []
    result = run(["node", "node_modules/vitest/vitest.mjs", "run", *files, *selection, "--maxWorkers=2",
                  "--reporter=json", "--outputFile", path], frontend, env, timeout=timeout)
    require(not result.returncode and path.is_file(), "frontend tests failed")
    data = json.loads(path.read_text(encoding="utf8"))
    expected = 1 if test_name else data["numTotalTests"]
    require(data["success"] is True and data["numPassedTests"] == expected > 0
            and all(any(Path(t["name"]).as_posix().endswith(f) for t in data["testResults"]) for f in files),
            "incomplete frontend tests")
    if test_name:
        passed = [test["title"] for suite in data["testResults"] for test in suite["assertionResults"]
                  if test["status"] == "passed"]
        require(passed == [test_name], "wrong targeted frontend test")
    return data["numPassedTests"]


def _stop_process_tree(proc):
    if not proc or proc.poll() is not None:
        return
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        try:
            parent = psutil.Process(proc.pid)
            family = [parent, *parent.children(recursive=True)]
        except psutil.NoSuchProcess:
            family = []
        if family:
            for child in family:
                try:
                    child.terminate()
                except psutil.NoSuchProcess:
                    pass
            _, alive = psutil.wait_procs(family, timeout=10)
            for child in alive:
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
    elif os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@contextmanager
def web_server(frontend, env, *, encounter=False):
    import threading
    for script in ("generate-gameplay-i18n-slice.mjs", "generate-world-first-screen-css.mjs"):
        require(run(["node", "scripts/" + script], frontend, env).returncode == 0, "asset build failed")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with isolated_web.landing_server(frontend.parent / "backend") as lp:
        thread = threading.Thread(target=lp.serve_forever, daemon=True)
        thread.start()
        proc = None
        try:
            proc = subprocess.Popen(["node", "node_modules/next/dist/bin/next", "dev", "--webpack",
                                     "--hostname", "127.0.0.1", "--port", str(port)], cwd=frontend,
                                    env=dict(env, LP_BACKEND_URL=f"http://127.0.0.1:{lp.server_port}"),
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                    start_new_session=(os.name != "nt"),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(100):
                require(proc.poll() is None, "Next exited")
                with socket.socket() as probe:
                    probe.settimeout(.25)
                    if probe.connect_ex(("127.0.0.1", port)) == 0:
                        break
                time.sleep(.3)
            else:
                raise TimeoutError("local Next startup")
            # Compile routes before measurement. Lazy Next dev rebuilds can replace
            # chunks midway through a client-side transition.
            from http.client import HTTPConnection
            routes = ("/v3-orthogonal-preview",) if encounter else (
                "/", "/scripts/speckled_band_en/info", "/scripts/speckled_band_en", "/home",
                "/lp/three-heirs?lang=en", "/settings/account")
            for route in routes:
                conn = HTTPConnection("127.0.0.1", port, timeout=120)
                try:
                    conn.request("GET", route)
                    response = conn.getresponse()
                    response.read()
                    require(response.status < 500, "local route compilation")
                finally:
                    conn.close()
            yield url
        finally:
            lp.shutdown()
            thread.join()
            _stop_process_tree(proc)


def check_browser(data, selected):
    stats = data["stats"]
    expected = {(f"mtw-{file}", title) for file, titles in selected.items() for title in titles}
    require(data.get("errors") == [] and stats["expected"] == len(expected)
            and not any(stats[k] for k in ("unexpected", "flaky", "skipped")), "browser failures")
    results = []
    for suite in data["suites"]:
        for spec in suite["specs"]:
            key = (spec["file"], spec["title"])
            require(key in expected and spec["ok"], "wrong browser case")
            expected.remove(key)
            test, = spec["tests"]
            result, = test["results"]
            require(test["projectName"] == "desktop" and test["expectedStatus"] == "passed"
                    and result["status"] == "passed" and result["retry"] == 0, "not a clean run")
            line, = [s["text"] for s in result.get("stdout", []) if s.get("text", "").startswith("MTW_EVENTS ")]
            events = json.loads(line.removeprefix("MTW_EVENTS "))
            allowed = {"external-block"}
            if spec["title"].startswith("expired trial shows standard copy"):
                allowed.update(("injected-403", "injected-403-console"))
                require(events.count("injected-403") == 1, "missing injected 403")
            require(set(events) <= allowed, "unexpected browser error")
            results.append(dict(case=spec["title"], ms=result["duration"], external_blocked=events.count("external-block"),
                                injected_403=events.count("injected-403")))
    require(not expected, "browser case missing")
    return results


def run_browser(case, frontend, env, url, evidence):
    selected = isolated_web.CASES[case]
    titles = [title for titles in selected.values() for title in titles]
    report = frontend.parent / (case + "-browser.json")
    out = frontend.parent / (case + "-out")
    args = ["node", "node_modules/@playwright/test/cli.js", "test",
            "--config=tests/playwright/playwright.config.ts", "--project=desktop", "--workers=1",
            "--retries=0", "--timeout=160000", "--reporter=json", "--output", out, "--grep",
            "(?:" + "|".join(re.escape(t) for t in titles) + ")$",
            *[re.escape("mtw-" + file) + "$" for file in selected]]
    result = run(args, frontend, dict(env, E2E_BASE_URL=url, PLAYWRIGHT_JSON_OUTPUT_FILE=str(report)), timeout=600)
    if case == ENCOUNTER and result.returncode:
        for n, path in enumerate(sorted(out.glob("*/final.png"))):
            if path.is_file() and not path.is_symlink() and path.resolve().parent.parent == out:
                shutil.copyfile(path, evidence / f"encounter-{n}-diagnostic.png")
    require(not result.returncode and report.exists(), "browser run failed")
    details = check_browser(json.loads(report.read_text(encoding="utf8")), selected)
    for n, path in enumerate(sorted(out.glob("*/*.png"))):
        if path.name in ("final.png", "offered.png", "active.png"):
            shutil.copyfile(path, evidence / f"{case}-{n}-{path.name}")
    return dict(browser=details)


def versions(repo):
    require(repository_id(repo) == DOKI, "wrong project")
    try:
        info = qa_versions(repo)
    except (RuntimeError, subprocess.TimeoutExpired):
        # One fresh read on transport failure. Never retry a mismatching SHA or a test run.
        time.sleep(1)
        info = qa_versions(repo)
    # qa_versions has already verified the remote head and the catalog-only exception.
    for sha in dict.fromkeys((info["catalog_sha"], info["deployed_sha"])):
        require(re.fullmatch("[a-f0-9]{40}", sha), "invalid verified commit")
        resolve = ("--no-replace-objects", "rev-parse", "--verify", sha + "^{commit}")
        try:
            actual = git(repo, *resolve)
        except RuntimeError:
            # A new dev head may not yet be in the local mirror. Fetch objects
            # only, never check out files or update the caller's refs/FETCH_HEAD.
            if info.get("mode") != "local" or info["catalog_sha"] != info["deployed_sha"]:
                raise
            git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=",
                "origin", "refs/heads/dev", timeout=120)
            require(qa_versions(repo) == info, "dev changed during snapshot preparation")
            actual = git(repo, *resolve)
        require(actual == sha, "verified commit missing locally")
    return info


def execute(repo, cases, *, expected_sha=None):
    supplement = cases in ([TIME_BINDING], [ENCOUNTER], [HANDOVER], [QUEST_GATES], [GUEST_PREVIEW])
    require(supplement or (cases and len(set(cases)) == len(cases) and set(cases) <= SCOPE.keys()), "invalid selection")
    require(not supplement or expected_sha, "supplement requires the tested deployment SHA")
    before = versions(repo)
    require(expected_sha is None or before["deployed_sha"] == expected_sha, "version changed before isolated checks")
    fixed = set(cases) & (set(FIXED_CASES) | {"publish-diagnostics"})
    require(not fixed or (len(cases) == 1 and expected_sha and before.get("mode") == "local"),
            "fixed paths require one case and the verified managed local deployment SHA")
    python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "backend test interpreter missing")
    base = repo / ".yunxing/validation/evaluate-scenario"
    require(base.resolve() == base, "redirected evidence directory")
    base.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-mtw-isolated-"), dir=base))
    web = [c for c in cases if c in VITEST]
    result = dict(suite="mtw-isolated-qa-v1", version=before, environment="isolated", cases={},
                  started_at=datetime.now(timezone.utc).isoformat(), passed=False)
    print("evidence", evidence, flush=True)
    with tempfile.TemporaryDirectory(prefix="run-", dir=base) as tmp:
        root = Path(tmp)
        env = clean_env(root)
        src = root / "src"
        extract(repo, src, before["deployed_sha"],
                bool(web) or bool({GUEST_PREVIEW, QUEST_GATES, LEGACY_NAME, "loopback-assets"} & set(cases)))
        for case in cases:
            row = result["cases"][case] = dict(passed=False)
            phase = "backend"
            try:
                row.update(run_backend(case, src / "backend", python, env))
                if case == LEGACY_NAME:
                    phase = "legacy-name-components"
                    with dependencies(src / "frontend", repo / "frontend/node_modules", env):
                        row.update(run_legacy_name_components(src / "frontend", env))
                if case == "loopback-assets":
                    with dependencies(src / "frontend", repo / "frontend/node_modules", env):
                        row.update(run_loopback(src, python, env))
                if case == GUEST_PREVIEW:
                    phase = "guest-preview-dependencies"
                    modules = repo / "frontend/node_modules"
                    require((modules / "@playwright/test/package.json").is_file(),
                            "Greystone browser dependency missing")
                    phase = "guest-preview-backend-startup"
                    row.update(run_guest_preview(src, python, env, modules, row))
                if case == QUEST_GATES:
                    phase = "quest-dependencies"
                    with dependencies(src / "frontend", repo / "frontend/node_modules", env):
                        phase = "quest-browser"
                        row.update(run_quest_gate_browser(src, env, evidence, row))
                if case not in web:
                    row["passed"] = True
            except Exception as exc:
                code = row.get("phase", phase) + ":" + type(exc).__name__
                row.setdefault("failure", code)
                row.setdefault("failures", []).append(code)
            print(case, "backend", row.get("failure", row.get("pytest")), flush=True)
        if web:
            frontend = src / "frontend"
            with dependencies(frontend, repo / "frontend/node_modules", env):
                if cases == [ENCOUNTER]:
                    isolated_web.prepare_encounter(frontend)
                else:
                    isolated_web.prepare(frontend)
                for case in web:
                    try:
                        result["cases"][case].update(run_unit(case, frontend, env))
                    except Exception as exc:
                        code = "unit:" + type(exc).__name__
                        result["cases"][case].setdefault("failure", code)
                        result["cases"][case].setdefault("failures", []).append(code)
                with web_server(frontend, env, encounter=cases == [ENCOUNTER]) as url:
                    for case in web:
                        row = result["cases"][case]
                        try:
                            row.update(run_browser(case, frontend, env, url, evidence))
                            if case == ENCOUNTER:
                                row["evidence"] = "isolated_preview_and_http_fixture"
                            row["passed"] = "failure" not in row
                        except Exception as exc:
                            code = "browser:" + type(exc).__name__
                            row.setdefault("failure", code)
                            row.setdefault("failures", []).append(code)
                        print(case, row.get("failure", "passed"), flush=True)
    require(versions(repo) == before, "version changed during isolated checks")
    result.update(passed=all(row["passed"] for row in result["cases"].values()),
                  finished_at=datetime.now(timezone.utc).isoformat())
    save(evidence / "result.json", result)
    return result


def run_loopback(src, python, env):
    """Real Next -> FastAPI -> CLI pull, using only disposable synthetic identities."""
    result = run([python, "-I", "-X", "utf8", HERE / "isolated_loopback.py", src], src / "backend", env, timeout=420)
    require(result.returncode == 0, "isolated Next/FastAPI/CLI integration failed")
    proof = json.loads(result.stdout.splitlines()[-1])
    require(proof.get("passed") is True and proof.get("downloaded") == 1
            and proof.get("revoked") is True and proof.get("console_errors") == []
            and proof.get("origin_refusal") is True
            and proof.get("fallbacks") == 3 and proof.get("recovered") is True,
            "incomplete loopback integration evidence")
    return dict(integration=proof)


QUEST_GATE_PAGE = r"""
import {useState} from 'react'
import {createRoot} from 'react-dom/client'
import {NextIntlClientProvider} from 'next-intl'
import messages from '@/../messages/zh-CN.json'
import {createContentRegistry} from '@/free-roam/registry'
import {getAvailableActions} from '@/free-roam/runtime'
import {TargetActionCards} from '@/free-roam/ui/extensions/cards/TargetActionCards'
import current from './current.json'
import wrongNode from './wrong-node.json'

const fixture = new URLSearchParams(location.search).get('node') === 'current' ? current : wrongNode
const aid = 'action_quest_1_goal_1_deliver'
const target = 'npc_1'
const registry = createContentRegistry(fixture.pack as Parameters<typeof createContentRegistry>[0])
const state = fixture.state as Parameters<typeof getAvailableActions>[0]
const action = getAvailableActions(state, registry, target).find(row => row.id === aid)
if (!action || action.available !== (fixture.expected.length === 0) ||
    JSON.stringify(action.lockedReasons) !== JSON.stringify(fixture.expected) ||
    state.continuousCards?.enabled) throw Error('Quest gate disagrees with the isolated backend')

function QuestGate() {
  const [open, setOpen] = useState(false)
  return <NextIntlClientProvider locale="zh-CN" messages={messages}>
    <h1>MTW synthetic no-card quest</h1>
    <button type="button" onClick={() => setOpen(true)}>Open NPC actions</button>
    {open && <TargetActionCards targetId={target} state={state} registry={registry}
      actionId={aid} presentation="scene-conversation"
      onPerform={() => { throw Error('Read-only fixture') }} />}
  </NextIntlClientProvider>
}
createRoot(document.getElementById('root')!).render(<QuestGate />)
"""


QUEST_GATE_BROWSER = r"""
const {chromium, expect} = require('@playwright/test');
const {resolve} = require('node:path');
const evidence = process.argv[1];
let phase = 'dependencies';
(async () => {
  phase = 'build';
  const {build, preview} = await import('vite');
  // Build once before navigation. Dev dependency optimization can reload React mid-render.
  const config = {
    root: resolve('mtw-quest-gates'), configFile: false, envFile: false, publicDir: false,
    resolve: {alias: {'@': resolve('src')}, dedupe: ['react','react-dom']},
    define: {'process.env': '{}'}, logLevel: 'error',
    build: {minify: false, reportCompressedSize: false},
    preview: {host: '127.0.0.1', port: 0},
  };
  await build(config);
  phase = 'preview';
  const server = await preview(config);
  try {
    phase = 'launch';
    const origin = new URL(server.resolvedUrls.local[0]).origin;
    const browser = await chromium.launch({headless: true});
    try {
      const context = await browser.newContext({serviceWorkers: 'block'});
      await context.route('**/*', route => new URL(route.request().url()).origin === origin
        && route.request().method() === 'GET' ? route.continue() : route.abort());
      const page = await context.newPage();
      page.setDefaultTimeout(15000);
      const failures = [];
      page.on('pageerror', () => failures.push('pageerror'));
      page.on('console', msg => { if (msg.type() === 'error') failures.push('console'); });
      page.on('response', res => { if (res.status() >= 400) failures.push(res.status()); });
      for (const node of ['current', 'wrong-node']) {
        phase = 'navigate-' + node;
        expect((await page.goto(origin + '/index.html?node=' + node)).status()).toBe(200);
        phase = 'actions-' + node;
        await page.getByRole('button', {name: 'Open NPC actions'}).click();
        await expect(page.getByTestId('target-action-cards')).toBeVisible();
        const action = page.getByTestId('target-action-action_quest_1_goal_1_deliver');
        if (node === 'current') await expect(action).toBeEnabled();
        else await expect(action).toHaveCount(0);
        await page.screenshot({path: resolve(evidence, 'quest-gate-' + node + '.png')});
      }
      expect(failures).toEqual([]);
      console.log(JSON.stringify({surface: 'isolated_npc_action_cards', current: 'enabled',
        wrong_node: 'hidden', lock_reason_parity: true, console_errors: [], unexpected_http: []}));
    } finally {
      await browser.close();
    }
  } finally {
    await server.close();
  }
})().catch(() => { console.log('MTW_QUEST_FAILURE ' + phase); process.exitCode = 1; });
"""


def run_quest_gate_browser(src, env, evidence, row=None):
    frontend = src / "frontend"
    page = frontend / "mtw-quest-gates"
    page.mkdir()
    for scenario in QUEST_GATE_SCENARIOS:
        projection = src / "quest-gate-data" / f"mtw-quest-gate-{scenario}.json"
        shutil.copyfile(projection, page / f"{scenario}.json")
    (page / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">'
        '<title>MTW synthetic no-card quest</title><div id="root"></div>'
        '<script type="module" src="./preview.tsx"></script>', encoding="utf8")
    (page / "preview.tsx").write_text(QUEST_GATE_PAGE, encoding="utf8")
    proof = run(["node", "-e", QUEST_GATE_BROWSER, evidence], frontend, env, timeout=120)
    if proof.returncode:
        marker = re.search(rb"(?m)^MTW_QUEST_FAILURE (dependencies|build|preview|launch|(?:navigate|actions)-(?:current|wrong-node))\r?$", proof.stdout)
        if row is not None:
            row["phase"] = "quest-" + (marker[1].decode("ascii") if marker else "browser-process")
        raise ValueError("no-card quest browser check failed")
    browser = json.loads(proof.stdout.splitlines()[-1])
    require(browser.get("current") == "enabled" and browser.get("wrong_node") == "hidden"
            and browser.get("lock_reason_parity") is True
            and browser.get("console_errors") == [] and browser.get("unexpected_http") == []
            and all((evidence / f"quest-gate-{node}.png").is_file() for node in QUEST_GATE_SCENARIOS),
            "incomplete no-card quest browser evidence")
    return dict(browser=browser)


GUEST_PREVIEW_BROWSER = r"""
let step = 'playwright-import';
const assert = require('node:assert/strict');

(async () => {
  const {chromium} = require('@playwright/test');
  step = 'chromium-launch';
  const origin = process.argv[1];
  const targetId = process.argv[2];
  const browser = await chromium.launch({headless: true});
  try {
    step = 'browser-context';
    const context = await browser.newContext({serviceWorkers: 'block'});
    await context.route('**/*', route => new URL(route.request().url()).origin === origin
      ? route.continue() : route.abort());
    const page = await context.newPage();
    const errors = [];
    page.on('pageerror', () => errors.push('pageerror'));
    page.on('console', message => { if (message.type() === 'error') errors.push('console'); });
    const statuses = [];
    page.on('response', response => statuses.push(response.status()));
    step = 'fixture-navigation';
    assert.equal((await page.goto(origin + '/__mtw_guest_preview')).status(), 200);
    await page.getByRole('heading', {name: 'MTW synthetic Greystone preview'}).waitFor();
    step = 'preview-requests';
    const proof = await page.evaluate(async targetId => {
      const key = crypto.randomUUID();
      const request = (route, params = {}, method = 'GET') => fetch(
        '/api/game/' + route + '?' + new URLSearchParams({packId: 'greystone', ...params}),
        {method, headers: {'X-Guest-Key': key, 'Content-Type': 'application/json'},
          ...(method === 'POST' ? {body: '{}'} : {})});
      const created = await request('new', {}, 'POST');
      if (created.status !== 200) throw Error('Guest new failed');
      const {state} = await created.json();
      const params = {targetId, stateRevision: state.revision};
      const view = await request('operation-view', {...params, actionId: 'action_basic_request__' + targetId});
      const ordinary = await request('ordinary-content', params);
      if (view.status !== 200 || ordinary.status !== 200) throw Error('Preview failed');
      return {
        sameRevision: (await view.json()).stateRevision === state.revision &&
          (await ordinary.json()).stateRevision === state.revision,
        timing: (ordinary.headers.get('server-timing') || '').split(',').map(s => s.trim().split(';')[0]),
      };
    }, targetId);
    step = 'preview-assertions';
    assert.equal(proof.sameRevision, true);
    for (const metric of ['save_attach', 'registry', 'lock']) assert.ok(proof.timing.includes(metric));
    assert.deepEqual(errors, []);
    assert.ok(statuses.every(status => status < 400));
    console.log(JSON.stringify({same_revision: true, timings: ['save_attach', 'registry', 'lock'],
      console_errors: [], surface: 'synthetic_greystone_browser_http'}));
  } finally {
    await browser.close();
  }
})().catch(() => {
  console.log('MTW_GREYSTONE_FAILURE ' + step);
  process.exitCode = 1;
});
"""


def serve_guest_preview(src):
    import isolated_guard

    root = src.parent
    require(src.name == "src" and root.name.startswith("run-")
            and root.parent.name == "evaluate-scenario", "invalid Greystone snapshot")
    sys.path.insert(0, str(src / "backend"))
    sys.dont_write_bytecode = True
    fixture_dir = src / "backend/tests/fixtures/content"
    require(fixture_dir.is_dir() and fixture_dir.resolve() == fixture_dir,
            "Greystone test fixture directory missing or redirected")
    os.environ.update(DATABASE_URL="sqlite:///:memory:", APP_ENV="dev",
                      PACK_FIXTURE_DIR=str(fixture_dir))
    isolated_guard.install(root, loopback=True)

    from copy import deepcopy
    import uvicorn
    from fastapi.responses import HTMLResponse
    from app import main, world_character
    from tests.four_attribute_helpers import current_test_avatar
    from tests.test_universal_authority import consent_setup

    pack, state, npc = consent_setup()
    initial = next(entity for entity in pack["entities"] if entity["kind"] == "initial_state")
    initial["relationships"][npc] = state["relationships"][npc]
    initial["npc_inventories"] = state["npcInventories"]
    original_pack_data = main.pack_data

    def fixture_pack(pack_id=None, *args, **kwargs):
        if pack_id == "greystone":
            return deepcopy(pack)
        return original_pack_data(pack_id, *args, **kwargs)

    # The exact pack and current-avatar seams used by test_operation_view.py.
    main.pack_data = fixture_pack
    world_character.platform_avatar = lambda *_: current_test_avatar()
    app = main.create_app("sqlite:///" + (root / "synthetic-greystone.db").as_posix())

    @app.get("/__mtw_guest_preview", response_class=HTMLResponse)
    def fixture_page():
        return ('<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">'
                '<title>MTW synthetic Greystone preview</title><h1>MTW synthetic Greystone preview</h1>')

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        print("MTW_GREYSTONE " + json.dumps([sock.getsockname()[1], npc]), flush=True)
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False,
                                               log_level="critical", http="h11", loop="asyncio"))
        server.run(sockets=[sock])


def guest_preview_command(python, src):
    # Isolated mode omits the script directory from sys.path.
    bootstrap = (
        "import runpy, sys; from pathlib import Path; "
        "sys.path.insert(0, str(Path(sys.argv[1]).resolve().parent)); "
        "runpy.run_path(sys.argv.pop(1), run_name='__main__')"
    )
    return [python, "-I", "-X", "utf8", "-c", bootstrap,
            str(HERE / "isolated_qa.py"), "--serve-guest-preview", src]


def run_guest_preview(src, python, env, modules, row):
    import threading

    root = src.parent
    env = dict(env, HOME=str(root), USERPROFILE=str(root), XDG_CONFIG_HOME=str(root / "config"))
    backend = subprocess.Popen(
        guest_preview_command(python, src),
        cwd=src / "backend", env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=os.name != "nt",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        ready = []
        def read_ready():
            for line in backend.stdout:
                if line.startswith(b"MTW_GREYSTONE "):
                    ready.append(line.removeprefix(b"MTW_GREYSTONE "))
                    return

        reader = threading.Thread(target=read_ready, daemon=True)
        reader.start()
        reader.join(30)
        if not ready or not ready[0]:
            row["reason"] = "backend-ready-timeout" if reader.is_alive() else "backend-exited-before-ready"
            raise ValueError("isolated Greystone backend unavailable")
        port, npc = json.loads(ready[0])
        origin = f"http://127.0.0.1:{port}"
        for _ in range(100):
            require(backend.poll() is None, "isolated Greystone backend exited")
            with socket.socket() as probe:
                probe.settimeout(.2)
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(.1)
        else:
            raise TimeoutError("isolated Greystone backend startup")
        row["phase"] = "guest-preview-browser-http"
        # This inline CommonJS probe needs module resolution only. Windows QA
        # runners may deny junction creation even for ephemeral snapshots.
        browser_env = dict(env, NODE_PATH=str(modules.resolve()))
        proof = run(["node", "-e", GUEST_PREVIEW_BROWSER, origin, npc],
                    src / "frontend", browser_env, timeout=90)
        if proof.returncode:
            marker = re.search(
                rb"(?m)^MTW_GREYSTONE_FAILURE (playwright-import|chromium-launch|browser-context|"
                rb"fixture-navigation|preview-requests|preview-assertions)\r?$", proof.stdout
            )
            row["reason"] = marker[1].decode("ascii") if marker else "browser-process-failed"
            raise ValueError("Greystone browser HTTP check failed")
        return dict(browser=json.loads(proof.stdout.splitlines()[-1]))
    finally:
        _stop_process_tree(backend)
        backend.stdout.close()


CREATOR_RECOVERY_TEST = r"""
import asyncio
import json
import socket
import sys
from threading import local

import httpx
import uvicorn
from sqlalchemy import select

from app.billing import creator_first_story
from app import oss_client
from app.creator.generation.source_review import CLASSIFY_SCHEMA
from jsonschema import validate
from app.creator.jobs.test_retention import is_ephemeral_playtest
from app.creator import service as creator
from app.main import create_app
from app.storage import Charge, Pack
from tests.creator.auth import creator_auth_headers


def test_creator_recovery_over_loopback(tmp_path, monkeypatch, caplog):
    app = create_app(f"sqlite:///{(tmp_path / 'creator.sqlite').as_posix()}")
    objects = {}

    async def upload(key, data, *args, **kwargs):
        objects[key] = data

    async def download(key, *args, **kwargs):
        return objects[key]

    async def exists(key):
        return key in objects

    monkeypatch.setattr(creator, "upload_bytes", upload)
    monkeypatch.setattr(creator, "get_bytes", download)
    monkeypatch.setattr(creator, "object_exists", exists)
    story = "Mara tracks a missing ledger at the harbor. At dusk she must decide whether to trust the ferryman."
    async def list_objects(prefix):
        return [key for key in objects if key.startswith(prefix)]

    reclaimed = []

    async def delete_media(pack, keys):
        assert is_ephemeral_playtest(pack)
        assert all(key.startswith(f"packs/{pack}/assets/") for key in keys)
        for key in keys:
            del objects[key]
        reclaimed.append(pack)

    monkeypatch.setattr(oss_client, "get_bytes_sync", lambda key, **kwargs: objects.get(key))
    monkeypatch.setattr(oss_client, "list_object_keys", list_objects)
    monkeypatch.setattr(oss_client, "delete_pack_media_objects", delete_media)
    model_calls = []

    async def model_output(_service, _llm, _pack, *, task, schema, payload, **kwargs):
        model_calls.append(task)
        if task == "classifySource":
            assert payload["material"] == story
            assert schema == CLASSIFY_SCHEMA
            output = dict(kind="concept", lookupTitle="", summary=story, knownFacts=[],
                          assumptions=[], missing=[], adaptationBoundary="", plot=[],
                          relationships=[], eventOrder=[],
                          artEvidence=dict(intent="none", words="", worldFacts=[], observations=[]))
        elif task == "recommendProtagonist":
            output = {"name": "Mara"}
        else:
            raise AssertionError(f"Unexpected model task: {task}")
        validate(output, schema)
        return output

    # Route registration constructs its own CreatorService instance.
    monkeypatch.setattr(creator.CreatorService, "_source_json", model_output)
    owner = dict(creator_auth_headers(app), **{"Idempotency-Key": "mtw-creator-recovery"})
    stranger = dict(creator_auth_headers(app, user_id=100_000_000_002),
                    **{"Idempotency-Key": owner["Idempotency-Key"]})
    with app.state.sessions.begin() as db:
        assert creator_first_story.ensure(db, 100_000_000_001)["status"] == "available"
    lookup = "/api/creator/packs/submission/lookup"
    stream = "/api/creator/packs/stream"
    body = dict(mode="story", content=story, sequenceTier="comic", reviewPolicy="all",
                durationTier="short", ephemeralPlaytest=True)

    async def exercise():
        admitted = asyncio.Event()
        cut = asyncio.Event()
        deliver = asyncio.Event()

        async def observe(scope, receive, send):
            if scope.get("path") != stream or not any(
                key == b"x-mtw-cut" for key, _ in scope.get("headers", ())
            ):
                await app(scope, receive, send)
                return

            async def hold_headers(message):
                if message["type"] == "http.response.start":
                    assert message["status"] == 200
                    admitted.set()
                    await deliver.wait()
                await send(message)

            async def observe_receive():
                message = await receive()
                if message["type"] == "http.disconnect":
                    cut.set()
                    deliver.set()
                return message

            await app(scope, observe_receive, hold_headers)

        listener = socket.socket()
        with listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]

            # Windows asyncio uses socketpair when cleanup opens a worker loop.
            # The outer isolation guard also validates socketpair addresses.
            pair_state = local()
            guarded_pair = socket.socketpair

            def private_pair(*args, **kwargs):
                pair_state.active = True
                try:
                    return guarded_pair(*args, **kwargs)
                finally:
                    pair_state.active = False

            monkeypatch.setattr(socket, "socketpair", private_pair)

            def protect_local_services(event, args):
                if getattr(pair_state, "active", False):
                    return
                if event == "socket.connect" and args[1] != ("127.0.0.1", port):
                    raise PermissionError("creator recovery may connect only to its own listener")
                if event == "socket.bind":
                    raise PermissionError("creator recovery listener already reserved")

            sys.addaudithook(protect_local_services)
            server = uvicorn.Server(uvicorn.Config(observe, lifespan="on", interface="asgi3", access_log=False,
                                                   log_config=None, log_level="warning", timeout_graceful_shutdown=3))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(35):
                    while not server.started:
                        if task.done():
                            await task
                            raise AssertionError("isolated backend startup failed")
                        await asyncio.sleep(0.02)
                    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                        assert (await client.get(lookup, headers=owner)).json() == {"packId": None}
                        monkeypatch.setenv("APP_ENV", "local")
                        rejected = await client.post(stream, headers=owner, json=body)
                        assert rejected.status_code == 403
                        assert (await client.get(lookup, headers=owner)).json() == {"packId": None}
                        monkeypatch.setenv("APP_ENV", "test")
                        assert (await client.post(stream, json=body)).status_code == 401
                        reader, writer = await asyncio.open_connection("127.0.0.1", port)
                        try:
                            payload = json.dumps(body).encode()
                            headers = {"Host": "127.0.0.1", "Content-Type": "application/json",
                                       "Content-Length": str(len(payload)), "X-MTW-Cut": "1", **owner}
                            request = f"POST {stream} HTTP/1.1\r\n" + "".join(
                                f"{key}: {value}\r\n" for key, value in headers.items()
                            ) + "\r\n"
                            writer.write(request.encode("ascii") + payload)
                            await writer.drain()
                            await asyncio.wait_for(admitted.wait(), 10)
                        finally:
                            writer.close()
                            await writer.wait_closed()
                        await asyncio.wait_for(cut.wait(), 5)
                        recovered = await client.get(lookup, headers=owner)
                        assert recovered.status_code == 200
                        pack = recovered.json()["packId"]
                        assert pack and is_ephemeral_playtest(pack)
                        assert (await client.get(lookup, headers=stranger)).json() == {"packId": None}
                        while True:
                            status = await client.get(f"/api/creator/packs/{pack}/status", headers=owner)
                            assert status.status_code == 200
                            current = status.json()
                            assert current["status"] not in {"failed", "error"}, (
                                current.get("errorCode"),
                                [(r.name, r.funcName, r.exc_info[0].__name__ if r.exc_info else None)
                                 for r in caplog.records if r.levelno >= 40],
                                [list(r.exc_info[1].absolute_path) for r in caplog.records
                                 if r.exc_info and hasattr(r.exc_info[1], "absolute_path")],
                            )
                            assert current.get("messageCode") != "network_waiting"
                            if current["status"] == "checkpoint":
                                break
                            await asyncio.sleep(0.10)
                        assert current["packId"] == pack
                        assert current["reviewStage"] == "source"
                        assert model_calls == ["classifySource", "recommendProtagonist"]
                        with app.state.sessions() as db:
                            row = db.get(Pack, pack)
                            assert row.owner_user_id == 100_000_000_001
                            assert row.visibility == "private"
                            assert db.scalars(select(Pack.id)).all() == [pack]
                            assert not db.scalars(select(Charge.id).where(
                                Charge.user_id == 100_000_000_001, Charge.amount > 0,
                            )).all()
                        while True:
                            removed = await client.delete(f"/api/creator/packs/{pack}/generation", headers=owner)
                            if removed.status_code == 204:
                                break
                            assert removed.status_code == 409 and "active" in removed.json()["detail"]["message"].lower(), (
                                removed.status_code,
                                [r.args[1:] for r in caplog.records
                                 if isinstance(r.msg, str) and r.msg.startswith("Story media cleanup failed")],
                            )
                            await asyncio.sleep(0.10)
                        assert reclaimed == [pack]
                        assert (await client.get(f"/api/creator/packs/{pack}/status", headers=owner)).status_code == 404
                        with app.state.sessions() as db:
                            assert db.scalars(select(Pack.id)).all() == []
                            assert not db.scalars(select(Charge.id).where(
                                Charge.user_id == 100_000_000_001, Charge.amount > 0,
                            )).all()
            finally:
                deliver.set()
                server.should_exit = True
                await task

    asyncio.run(exercise())
"""

DOKI_315_CASE = "doki-315-creator-recovery"
DOKI_315_TREE = "7fdb5c319ff35275c5917623be3c00848c2b1516"
DOKI_315_TEST = "test_creator_recovery_over_loopback"


def creator_recovery(repo):
    """Run only the reviewed DOKI-315 tree with synthetic identities and loopback."""
    python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "backend test interpreter missing")
    with tempfile.TemporaryDirectory(prefix="mtw-creator-recovery-") as tmp:
        root = Path(tmp).resolve()
        src = root / "src"
        extract(repo, src, DOKI_315_TREE, False)
        backend = src / "backend"
        fixture = backend / "tests/test_mtw_creator_recovery.py"
        with fixture.open("x", encoding="utf8") as stream:
            stream.write(CREATOR_RECOVERY_TEST)
        report = root / "recovery.xml"
        env = dict(clean_env(root), APP_ENV="test", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                   DATABASE_URL="sqlite:///:memory:", PYTHON_DOTENV_DISABLED="1",
                   ARK_API_KEY="mtw-synthetic-no-network", ARK_IMAGEGEN_MODEL="mtw-synthetic-unused",
                   HOME=str(root), USERPROFILE=str(root))
        launch = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
                  "from isolated_qa import creator_recovery_child; "
                  "raise SystemExit(creator_recovery_child(*map(Path, sys.argv[2:])))")
        result = run([python, "-I", "-B", "-c", launch, HERE, root, report, fixture],
                     backend, env, timeout=90)
        tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
        require(result.returncode == 0 and len(tests) == 1 and tests[0].get("name") == DOKI_315_TEST
                and not any(tests[0].find(tag) is not None for tag in ("failure", "error", "skipped")),
                "creator recovery failed or evidence incomplete")
    return dict(passed=True, tree=DOKI_315_TREE, case=DOKI_315_CASE,
                evidence="isolated_loopback_source_checkpoint_zero_positive_charges_one_private_pack",
                cleanup="pack_deleted_and_temporary_root_removed")


def creator_recovery_child(root, report, fixture):
    from isolated_guard import install

    backend = Path.cwd().resolve()
    require(root.resolve() in backend.parents, "backend must be inside isolated root")
    sys.path.insert(0, str(backend))
    install(root, loopback=True)
    import pytest
    return pytest.main(["-q", "--tb=no", "--disable-warnings", "--junitxml", str(report), str(fixture)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--case", choices=sorted([*PYTEST, DOKI_315_CASE]), action="append", required=True)
    parser.add_argument("--expected-sha", help="实测使用的完整部署 SHA，固定隔离路径及 time-binding、encounter、handover-with-cards、quest-gates-without-cards、guest-readonly-preview 必填")
    args = parser.parse_args()
    try:
        if DOKI_315_CASE in args.case:
            require(args.case == [DOKI_315_CASE] and args.expected_sha == DOKI_315_TREE,
                    "creator recovery requires one case and the reviewed candidate tree")
            result = creator_recovery(args.repo_dir.resolve())
        else:
            result = execute(args.repo_dir.resolve(), args.case, expected_sha=args.expected_sha)
        print(json.dumps(result, ensure_ascii=False))
        return int(not result["passed"])
    except Exception as exc:
        print("Isolated QA unavailable", type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve-guest-preview":
        serve_guest_preview(Path(sys.argv[2]).resolve())
    else:
        raise SystemExit(main())
