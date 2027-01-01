"""Opt-in, isolated DokiWorlds acceptance tests. No live QA privileges are granted."""
import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from xml.etree import ElementTree

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import isolated_web
import qa_setup
import qa_project
import project_policy as policy
from setup_workflow import git, repository_id
from testbot_deploy import DOKI, qa_versions
from resources import save
LEGACY_NAME = "legacy-name"
MOBILE_PKCE_OAUTH = "mobile-pkce-oauth"
SCOPE = {
    "interaction-consent": ("v3-post-action-npc-reaction-english-opening", "interaction-consent"),
    LEGACY_NAME: ("character-creation-avatar-upgrade", LEGACY_NAME),
    MOBILE_PKCE_OAUTH: ("expo-mobile-app-webview-bridge", "pkce-google-oauth"),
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
BROWSER_SESSION_EXCHANGE = "browser-session-exchange"
ACCOUNT_PROFILE = "account-profile"
LOCKED_APP_CLI = "locked-app-cli-entry"
NPC_PAYOFF_REFRESH = "npc-payoff-refresh"
MAP_FARE_EN = "map-fare-en"
CAPACITY_MIGRATION = "capacity-migration"
HISTORICAL_REVIEW = "historical-reviewed-release"
ROOM_IDENTITY = "v3-room-identity"
DIALOGUE_CONTINUITY = "dialogue-continuity"
CONDITIONAL_WORLDBOOK = "conditional-worldbook"
PRIVATE_PLAYTEST = "private-playtest"
DEV_QA_ENV_GATE = "dev-qa-env-gate"
H5_RELEASE_SOD = "h5-release-sod"
H5_ADVISOR_SOURCE_REVIEW = "h5-advisor-source-review"
BACKEND_ONLY_MATRICES = frozenset({
    CAPACITY_MIGRATION, HISTORICAL_REVIEW, ROOM_IDENTITY, DIALOGUE_CONTINUITY,
    CONDITIONAL_WORLDBOOK, PRIVATE_PLAYTEST, DEV_QA_ENV_GATE,
})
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
MOBILE_PKCE_OAUTH_CASES = (
    "test_mobile_google_oauth_happy_path_and_single_use",
    "test_mobile_google_oauth_rejects_csrf_cookie_and_pkce_mismatches",
    "test_mobile_google_oauth_rejects_expired_ticket_and_code",
    "test_mobile_google_oauth_rejects_suspended_account",
    "test_mobile_google_oauth_start_purges_abandoned_rows",
    "test_mobile_google_oauth_supports_expo_go_redirect_and_blocks_open_redirects",
)
BROWSER_SESSION_EXCHANGE_CASES = (
    "test_browser_session_exchange_same_origin_and_logout_isolation",
    "test_browser_session_exchange_rejects_cross_site_non_bearer_and_invalid_sessions",
    "test_browser_session_exchange_fault_injection_and_recovery",
)
ACCOUNT_PROFILE_CASES = (
    "test_account_profile_upload_and_relogin_persistence",
    "test_account_profile_upload_failures_preserve_previous_avatar",
    "test_account_profile_relogin_and_cross_account_isolation",
)
NPC_PAYOFF_REFRESH_CASES = (
    "test_npc_payoff_exact_240_retained_after_refresh",
    "test_npc_payoff_over_240_extracts_complete_ending_after_refresh",
    "test_npc_payoff_indivisible_falls_back_to_authored_hint",
    "test_npc_payoff_indivisible_falls_back_to_rule_grounded_hint",
    "test_npc_payoff_indivisible_omits_hint_when_unavailable",
    "test_npc_payoff_fault_injection_preserves_cards_and_recovers",
)
MAP_FARE_EN_CASES = (
    "test_map_fare_en_free_and_paid_routes_bootstrap_and_settlement",
    "test_map_fare_en_locked_route_rejected_without_state_mutation",
    "test_map_fare_en_insufficient_currency_rejected_and_recovers",
    "test_map_fare_en_invalid_pack_404_and_save_recovery",
)
CAPACITY_CASES = ("test_capacity_and_avatar_use_three_round_trips", "test_capacity_missing_grants_table_preserves_transaction", "test_capacity_without_subscription_table_keeps_other_sources[True]", "test_capacity_without_subscription_table_keeps_other_sources[False]")
HISTORY_CASES = tuple(f"test_bootstrap_pins_historical_non_host_and_host_without_rewriting[{slot}-{hash_only}-{host}]" for slot in (1, 2) for hash_only in (False, True) for host in (False, True)) + ("test_mtw_historical_reviewed_tools_and_rewards", "test_mtw_unmatched_history_preserves_authored_pack")
ROOM_CASES = ("test_patch_world_start_room_and_new_room_survive_put_v3_framework", "test_delete_non_trailing_positional_room_survives_put_v3_framework_without_duplicates_or_ghosts")
DIALOGUE_CONTINUITY_UPSTREAM_CASES = (
    "test_transfer_still_grounds_next_free_reply_without_settlement",
    "test_partial_transfer_and_unrelated_npc_do_not_imply_loss_of_the_last_copy",
    "test_chinese_followup_preserves_the_same_ownership_rules",
    "test_cross_turn_repetition_rule_in_system_history_reminder_and_json",
)
DIALOGUE_CONTINUITY_CASES = DIALOGUE_CONTINUITY_UPSTREAM_CASES + (
    "test_mtw_partial_and_last_transfer_http_continuity",
    "test_mtw_failed_or_replayed_transfer_does_not_duplicate_or_pollute",
)
CONDITIONAL_WORLDBOOK_CASES = (
    "test_book_315",
    "test_mtw_conditional_worldbook_conditions_and_budget",
    "test_mtw_conditional_worldbook_isolation_and_fault_recovery",
)
PRIVATE_PLAYTEST_UPSTREAM_NODES = (
    "test_empty_entry_is_database_only_and_does_not_create_saves_or_quota",
    "test_entry_preserves_backup_damaged_digest_and_high_slots_without_repair",
    "test_entry_checks_current_version_status_without_rejecting_checkpoint_drafts",
    "test_entry_rechecks_guest_ownership_and_hides_missing_versions",
    "test_entry_rechecks_membership_and_preserves_account_avatar_and_save_isolation",
    "test_entry_presentation_omits_logical_assets_and_private_metadata",
)
PRIVATE_PLAYTEST_CASES = (
    "test_empty_entry_is_database_only_and_does_not_create_saves_or_quota",
    "test_entry_preserves_backup_damaged_digest_and_high_slots_without_repair",
    "test_entry_checks_current_version_status_without_rejecting_checkpoint_drafts[draft]",
    "test_entry_checks_current_version_status_without_rejecting_checkpoint_drafts[rejected]",
    "test_entry_checks_current_version_status_without_rejecting_checkpoint_drafts[published]",
    "test_entry_checks_current_version_status_without_rejecting_checkpoint_drafts[archived]",
    "test_entry_rechecks_guest_ownership_and_hides_missing_versions",
    "test_entry_rechecks_membership_and_preserves_account_avatar_and_save_isolation",
    "test_entry_presentation_omits_logical_assets_and_private_metadata",
    "test_mtw_private_playtest_content_and_save_isolation",
    "test_mtw_private_playtest_permissions_and_fault_recovery",
)
DEV_QA_ENV_GATE_CASES = (
    "test_retry_conflicts_and_no_registration",
    "test_isolation",
    "test_per_group_and_per_action_rbac_no_bypass_and_legacy_env_ignored",
    "test_audit_empty_lookup_and_distinct_outcomes_without_secrets",
)
H5_RELEASE_SOD_UPSTREAM_NODES = (
    "test_return_resubmit_withdraw_replay",
    "test_published_only_for_selected_player_and_live_bundle",
    "test_invalidated_approval_cannot_publish",
    "test_account_version_and_private_access_are_separate",
    "test_technical_revocation_interrupts_live_lease",
    "test_approval_is_bound_to_generation_and_declared_materials",
    "test_expired_application_does_not_block_another_valid_candidate",
    "test_qa_operator_permissions_do_not_grant_content_review",
    "test_qa_review_return_and_resubmit",
    "test_qa_review_and_delegated_publish_keep_separate_authority",
    "test_qa_session_end_preserves_independent_clearance",
    "test_qa_invalidated_review_stops_publication",
    "test_qa_regrant_requires_new_review",
    "test_qa_trial_does_not_survive_unobserved_regrant",
    "test_qa_review_scope_even_with_ops_roles",
    "test_qa_review_checks_live_session_and_grant",
    "test_qa_review_competing_decisions",
)
H5_RELEASE_SOD_CASES = (
    "test_return_resubmit_withdraw_replay",
    "test_published_only_for_selected_player_and_live_bundle",
    "test_invalidated_approval_cannot_publish[package]",
    "test_invalidated_approval_cannot_publish[save]",
    "test_invalidated_approval_cannot_publish[catalog]",
    "test_invalidated_approval_cannot_publish[expiry]",
    "test_invalidated_approval_cannot_publish[environment]",
    "test_invalidated_approval_cannot_publish[role]",
    "test_invalidated_approval_cannot_publish[mapping]",
    "test_invalidated_approval_cannot_publish[executor]",
    "test_account_version_and_private_access_are_separate",
    "test_technical_revocation_interrupts_live_lease",
    "test_approval_is_bound_to_generation_and_declared_materials",
    "test_expired_application_does_not_block_another_valid_candidate",
    "test_qa_operator_permissions_do_not_grant_content_review",
    "test_qa_review_return_and_resubmit",
    "test_qa_review_and_delegated_publish_keep_separate_authority",
    "test_qa_session_end_preserves_independent_clearance[logout]",
    "test_qa_session_end_preserves_independent_clearance[expiry]",
    "test_qa_invalidated_review_stops_publication[permission]",
    "test_qa_invalidated_review_stops_publication[retire]",
    "test_qa_invalidated_review_stops_publication[binding]",
    "test_qa_invalidated_review_stops_publication[switch]",
    "test_qa_invalidated_review_stops_publication[package]",
    "test_qa_regrant_requires_new_review[assignment]",
    "test_qa_regrant_requires_new_review[role_permission]",
    "test_qa_trial_does_not_survive_unobserved_regrant",
    "test_qa_review_scope_even_with_ops_roles",
    "test_qa_review_checks_live_session_and_grant",
    "test_qa_review_competing_decisions",
    "test_mtw_h5_release_sod_independent_selection_and_non_browser_execute",
)
H5_RELEASE_SOD_FRONTEND_TESTS = (
    "requires the four declarations and posts only the selected revision, then refreshes after a lost reply",
    "confirms publication and never lets a reviewer approve before a playtest",
    "scopes the separate phone entry to the session and removes it after revocation",
    "distinguishes queue failure 401 auth_session_expired from an empty queue and hides stale rows",
    "distinguishes queue failure 401 LOGIN_REQUIRED from an empty queue and hides stale rows",
    "distinguishes queue failure 403 H5_FORBIDDEN from an empty queue and hides stale rows",
    "distinguishes queue failure 503 SERVICE_NOT_ENABLED from an empty queue and hides stale rows",
)
H5_ADVISOR_SOURCE_REVIEW_CASES = (
    "test_selected_evidence_only_and_followup",
    "test_authority_and_recipient_rechecked",
    "test_prototype_images_invalid_evidence_and_timeout",
    "test_dsh_model_routing_and_revocation",
    "test_source_is_opt_in_bound_to_candidate_and_not_client_supplied",
    "test_code_review_requires_a_playable_example_even_when_a_bug_is_obvious",
    "test_zip_scoped_excerpts_and_enforced_citations",
    "test_long_source_is_bounded_with_original_line_numbers_and_visible_omissions",
)
H5_ADVISOR_FRONTEND_TESTS = (
    "allows a local prototype from the empty page and clears canceled material without sending",
    "reviews hosted code without notes, sends only the selected references, and shows the actual file and lines",
    "does not carry a source selection into an author-only review",
    "keeps the default revision and draft during refresh, then follows latest again after closing",
    "scopes a consultation to the selected revision and resubmits reviewed evidence on follow-up",
    "rejects a reply referring to another candidate",
)
FIXED_CASES = {
    "interaction-consent": ("test_consent_flow[refuse]", "test_consent_flow[agree]",
                            "test_consent_controls_real_delivery_and_replay_cannot_duplicate",
                            "test_consent_http_owner_replay_and_untrusted_response_rejection",
                            "test_stale_consent_request_cannot_apply_after_revision_changes"),
    DIALOGUE_CONTINUITY: DIALOGUE_CONTINUITY_CASES,
    CONDITIONAL_WORLDBOOK: CONDITIONAL_WORLDBOOK_CASES,
    PRIVATE_PLAYTEST: PRIVATE_PLAYTEST_CASES,
    DEV_QA_ENV_GATE: DEV_QA_ENV_GATE_CASES,
    H5_RELEASE_SOD: H5_RELEASE_SOD_CASES,
    H5_ADVISOR_SOURCE_REVIEW: H5_ADVISOR_SOURCE_REVIEW_CASES,
    ROOM_IDENTITY: ROOM_CASES,
    HISTORICAL_REVIEW: HISTORY_CASES,
    CAPACITY_MIGRATION: CAPACITY_CASES,
    LEGACY_NAME: ("test_legacy_avatar_home",),
    MOBILE_PKCE_OAUTH: MOBILE_PKCE_OAUTH_CASES,
    BROWSER_SESSION_EXCHANGE: BROWSER_SESSION_EXCHANGE_CASES,
    ACCOUNT_PROFILE: ACCOUNT_PROFILE_CASES,
    NPC_PAYOFF_REFRESH: NPC_PAYOFF_REFRESH_CASES,
    MAP_FARE_EN: MAP_FARE_EN_CASES,
    GUEST_PREVIEW: tuple(f"{name}[{variant}]" for name, variants in GUEST_PREVIEW_TESTS.items()
                         for variant in variants),
    HANDOVER: HANDOVER_CASES,
    QUEST_GATES: tuple(f"test_quest_gate[{scenario}]" for scenario in QUEST_GATE_SCENARIOS), "guest-action-save": GUEST_ACTION_CASES, "chapter-travel": CHAPTER_CASES,
               "legacy-sqlite-migration": MIGRATION_CASES,
               "loopback-assets": ("test_pull_draft_loopback_forwarded_host_origin",)}
PYTEST = {
    DIALOGUE_CONTINUITY: [
        *("test_v3_dialogue_continuity.py::" + name for name in DIALOGUE_CONTINUITY_UPSTREAM_CASES),
        "test_mtw_dialogue_continuity.py",
    ],
    CONDITIONAL_WORLDBOOK: [
        "test_v3_opening.py::test_book_315",
        "test_mtw_conditional_worldbook.py",
    ],
    PRIVATE_PLAYTEST: [
        *("test_playtest_entry.py::" + name for name in PRIVATE_PLAYTEST_UPSTREAM_NODES),
        "test_mtw_private_playtest.py",
    ],
    DEV_QA_ENV_GATE: ["test_dev_qa.py::" + name for name in DEV_QA_ENV_GATE_CASES],
    H5_RELEASE_SOD: [
        "test_h5_release.py",
        "test_mtw_h5_release_sod.py",
    ],
    H5_ADVISOR_SOURCE_REVIEW: [
        "test_h5_advisor.py::" + name for name in H5_ADVISOR_SOURCE_REVIEW_CASES
    ],
    ROOM_IDENTITY: ["creator/test_v3_framework_preserves_draft_edits.py::" + name for name in ROOM_CASES],
    HISTORICAL_REVIEW: ["test_historical_save_api_pinning.py::test_bootstrap_pins_historical_non_host_and_host_without_rewriting", "test_mtw_reviewed_history.py"],
    CAPACITY_MIGRATION: ["test_save_listing_performance.py::" + name.split("[")[0] for name in dict.fromkeys(n.split("[")[0] for n in CAPACITY_CASES)],
    LEGACY_NAME: ["test_mtw_legacy_avatar_home.py"],
    MOBILE_PKCE_OAUTH: ["test_mobile_oauth.py::" + name for name in MOBILE_PKCE_OAUTH_CASES],
    BROWSER_SESSION_EXCHANGE: ["test_mtw_browser_session_exchange.py"],
    ACCOUNT_PROFILE: ["test_mtw_account_profile.py"],
    NPC_PAYOFF_REFRESH: ["test_mtw_npc_payoff_refresh.py"],
    MAP_FARE_EN: ["test_mtw_map_fare_en.py"],
    "interaction-consent": [
        "test_mtw_interaction_consent.py",
        "test_universal_authority.py::test_consent_controls_real_delivery_and_replay_cannot_duplicate",
        "test_universal_authority.py::test_consent_http_owner_replay_and_untrusted_response_rejection",
        "test_universal_authority.py::test_stale_consent_request_cannot_apply_after_revision_changes",
    ],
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


def extraction_layout(repo, sha):
    require(re.fullmatch("[0-9a-f]{40}", sha), "invalid snapshot")
    entry = git(repo, "--no-replace-objects", "ls-tree", sha, "--", qa_project.LAYOUT)
    if not entry:
        return qa_project.LEGACY.copy(), []
    require(entry.startswith("100644 blob "), "invalid QA layout mode")
    raw = git(repo, "--no-replace-objects", "show", sha + ":" + qa_project.LAYOUT)
    require(len(raw) <= 16384, "oversized QA layout")
    return qa_project.validate_layout(json.loads(raw, object_pairs_hook=qa_setup._unique)), [qa_project.LAYOUT]


def extract(repo, dest, sha, web, *, mobile=False, setup=False):
    cfg, paths = extraction_layout(repo, sha)
    paths.extend([cfg["backend"], cfg["packages"], cfg["scripts"],
                  cfg["frontend"] if web else cfg["frontend"] + "/" + cfg["messages"]])
    if setup:
        paths.append(qa_setup.PATH)
        if web:
            paths.append(qa_project.SERVER)
    if mobile:
        paths.append(cfg["mobile"])
    extract_paths(repo, dest, sha, paths)


def extract_paths(repo, dest, sha, paths):
    require(re.fullmatch("[0-9a-f]{40}", sha) and not dest.exists(), "invalid snapshot")
    archive = dest.parent / "code.zip"
    try:
        subprocess.run(["git", "-C", repo, "--no-replace-objects", "archive", "--format=zip", "-o", archive, sha, *paths,
                        ":(exclude,glob)**/.env*", ":(exclude,glob)**/*.pem", ":(exclude,glob)**/*.key"],
                       check=True, timeout=150, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        if qa_setup.PATH in paths and qa_setup.PATH.encode() in (exc.stderr or b""):
            raise qa_setup.SetupError(f"Cannot extract {qa_setup.PATH} at {sha}") from exc
        raise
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


MOBILE_PKCE_BRIDGE_TEST = r'''// MTW isolated /auth/mobile bridge page verification.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, expect, it, vi } from 'vitest'
import MobileAuthPage from '@/app/auth/mobile/page'
import english from '../../../messages/en.json'

let currentParams = new URLSearchParams()
const mocks = vi.hoisted(() => ({ loadGoogle: vi.fn(async () => {}) }))

vi.mock('next/navigation', () => ({ useSearchParams: () => currentParams }))
vi.mock('@/auth/google', async importOriginal => ({
  ...await importOriginal<typeof import('@/auth/google')>(),
  loadGoogleIdentity: mocks.loadGoogle,
}))

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.restoreAllMocks()
  delete window.google
  currentParams = new URLSearchParams()
})

function renderBridge() {
  return render(
    <NextIntlClientProvider locale="en" messages={english}>
      <MobileAuthPage />
    </NextIntlClientProvider>,
  )
}

it('shows missing-ticket error link without calling bind for malformed ticket', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
  const fetchSpy = vi.spyOn(globalThis, 'fetch')
  currentParams = new URLSearchParams({ ticket: 'short' })

  renderBridge()

  expect(await screen.findByText(english.mobileAuth.missingTicket)).toBeTruthy()
  const link = screen.getByRole('link', { name: english.mobileAuth.returnToApp })
  expect(link.getAttribute('href')).toBe('dokiworlds://auth-callback?error=missing_ticket')
  expect(fetchSpy).not.toHaveBeenCalled()
  expect(consoleError).not.toHaveBeenCalled()
})

it('binds valid ticket, mounts GIS redirect button, and uses returned exp:// callback', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
  const initialize = vi.fn()
  const renderButton = vi.fn()
  window.google = { accounts: { id: { initialize, renderButton, prompt: vi.fn() } } }
  const expoReturn = 'exp://127.0.0.1:8081/--/auth-callback'
  const ticket = 'mtw_valid_ticket_1234567890abcdef'
  const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(JSON.stringify({ ok: true, returnUrl: expoReturn }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    }),
  )
  currentParams = new URLSearchParams({ ticket })

  renderBridge()

  await waitFor(() => expect(renderButton).toHaveBeenCalledOnce())
  expect(fetchSpy).toHaveBeenCalledWith(
    '/api/auth/mobile/oauth/bind',
    expect.objectContaining({
      method: 'POST',
      credentials: 'same-origin',
      body: JSON.stringify({ ticket }),
    }),
  )
  expect(initialize).toHaveBeenCalledWith(
    expect.objectContaining({
      ux_mode: 'redirect',
      login_uri: `${window.location.origin}/api/auth/mobile/google/callback`,
    }),
  )
  expect(renderButton.mock.calls[0][1]).not.toHaveProperty('state')
  const cancel = screen.getByRole('link', { name: english.mobileAuth.cancelAndReturn })
  expect(cancel.getAttribute('href')).toBe(`${expoReturn}?error=cancelled`)
  expect(consoleError).not.toHaveBeenCalled()
})

it('shows expired-ticket link when bind rejects with 400', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
  const ticket = 'mtw_expired_ticket_1234567890abcd'
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(JSON.stringify({ detail: 'expired' }), {
      status: 400,
      headers: { 'Content-Type': 'application/json' },
    }),
  )
  currentParams = new URLSearchParams({ ticket })

  renderBridge()

  expect(await screen.findByText(english.mobileAuth.missingTicket)).toBeTruthy()
  const link = screen.getByRole('link', { name: english.mobileAuth.returnToApp })
  expect(link.getAttribute('href')).toBe('dokiworlds://auth-callback?error=expired_ticket')
  expect(consoleError).not.toHaveBeenCalled()
})

it('shows failure state on injected 500 bind error and recovers on retry', async () => {
  const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
  const initialize = vi.fn()
  const renderButton = vi.fn()
  window.google = { accounts: { id: { initialize, renderButton, prompt: vi.fn() } } }
  const ticket = 'mtw_retry_ticket_1234567890abcdef'
  const fetchSpy = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(new Response('server error', { status: 500 }))
    .mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true, returnUrl: 'dokiworlds://auth-callback' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
  currentParams = new URLSearchParams({ ticket })

  renderBridge()

  expect(await screen.findByText(english.mobileAuth.googleLoadFailed)).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: english.mobileAuth.retry }))

  await waitFor(() => expect(renderButton).toHaveBeenCalledOnce())
  expect(fetchSpy).toHaveBeenCalledTimes(2)
  expect(screen.queryByText(english.mobileAuth.googleLoadFailed)).toBeNull()
  expect(consoleError).not.toHaveBeenCalled()
})
'''


MOBILE_PKCE_CLIENT_TEST = r'''// MTW isolated mobile PKCE & OAuth deduplication / FIFO cache verification.
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import * as nodeModule from 'node:module'
import { pathToFileURL } from 'node:url'
import { resolve } from 'node:path'

const store = new Map()
globalThis.__MTW_MOBILE_OAUTH_MOCKS__ = {
  Platform: { OS: 'ios' },
  secureStore: {
    getItemAsync: async key => store.get(key) ?? null,
    setItemAsync: async (key, value) => { store.set(key, value) },
    deleteItemAsync: async key => { store.delete(key) },
  },
}

const MOCKS = {
  'test-mock:///react-native': 'export const Platform = globalThis.__MTW_MOBILE_OAUTH_MOCKS__.Platform;',
  'test-mock:///expo-secure-store': [
    'const s = globalThis.__MTW_MOBILE_OAUTH_MOCKS__.secureStore;',
    'export const getItemAsync = k => s.getItemAsync(k);',
    'export const setItemAsync = (k, v) => s.setItemAsync(k, v);',
    'export const deleteItemAsync = k => s.deleteItemAsync(k);',
  ].join('\n'),
}

if (typeof nodeModule.registerHooks !== 'function') {
  throw new Error('Node registerHooks required for isolated mobile PKCE verification')
}

nodeModule.registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react-native') return { url: 'test-mock:///react-native', shortCircuit: true }
    if (specifier === 'expo-secure-store') return { url: 'test-mock:///expo-secure-store', shortCircuit: true }
    try {
      return nextResolve(specifier, context)
    } catch (error) {
      if ((specifier.startsWith('./') || specifier.startsWith('../')) && !/\.[a-z0-9]+$/i.test(specifier)) {
        return nextResolve(`${specifier}.ts`, context)
      }
      throw error
    }
  },
  load(url, context, nextLoad) {
    const source = MOCKS[url]
    if (source) return { format: 'module', shortCircuit: true, source }
    return nextLoad(url, context)
  },
})

const libDir = resolve(process.argv[2], 'src/lib')
const oauth = await import(pathToFileURL(resolve(libDir, 'mobile-oauth.ts')).href)
const oauthStore = await import(pathToFileURL(resolve(libDir, 'mobile-oauth-store.ts')).href)

const passed = []

// 1. PKCE S256, draft generation, allowlist callback URL resolution, and callback parsing.
{
  const verifier = 'doki_pkce_verifier_0123456789abcdefghijklmnopqrstuvwxyz'
  const expected = createHash('sha256').update(verifier, 'ascii').digest('base64url')
  assert.equal(oauth.pkceS256(verifier), expected)

  const draft = oauth.createMobileOAuthSessionDraft()
  assert.match(draft.state, /^[A-Za-z0-9_-]{16,128}$/)
  assert.match(draft.codeVerifier, /^[A-Za-z0-9._~-]{43,128}$/)
  assert.equal(draft.codeChallenge, oauth.pkceS256(draft.codeVerifier))

  assert.equal(
    oauth.buildMobileAuthWebUrl('https://dev.aimeng.ai/', 'ticket_123', 'zh-TW'),
    'https://dev.aimeng.ai/auth/mobile?ticket=ticket_123&lang=zh-TW',
  )
  assert.equal(
    oauth.resolveMobileOAuthCallbackUrl(() => 'exp://192.168.1.25:8081/--/auth-callback'),
    'exp://192.168.1.25:8081/--/auth-callback',
  )
  assert.equal(
    oauth.resolveMobileOAuthCallbackUrl(() => 'dokiworlds:///auth-callback'),
    'dokiworlds://auth-callback',
  )
  assert.equal(
    oauth.resolveMobileOAuthCallbackUrl(() => 'https://evil.example/steal'),
    'dokiworlds://auth-callback',
  )
  assert.deepEqual(
    oauth.parseMobileOAuthCallbackUrl('dokiworlds://auth-callback?code=c_ok&state=st_ok'),
    { ok: true, code: 'c_ok', state: 'st_ok' },
  )
  assert.deepEqual(
    oauth.parseMobileOAuthCallbackUrl(
      'exp://127.0.0.1:8081/--/auth-callback?code=c_exp&state=st_exp',
      'exp://127.0.0.1:8081/--/auth-callback',
    ),
    { ok: true, code: 'c_exp', state: 'st_exp' },
  )
  assert.deepEqual(
    oauth.parseMobileOAuthCallbackUrl('dokiworlds://auth-callback?error=cancelled'),
    { ok: false, error: 'cancelled', state: undefined },
  )
  assert.equal(oauth.parseMobileOAuthCallbackUrl('https://evil.example/auth-callback?code=x&state=y'), null)
  passed.push('pkce_s256_and_callback_url_parsing')
}

// 2. Concurrent and within-TTL duplicate completion deduplication + TTL expiration.
{
  const originalNow = Date.now
  let fakeNow = 1_700_000_000_000
  Date.now = () => fakeNow
  try {
    await oauthStore.clearPendingMobileOAuth()
    await oauthStore.savePendingMobileOAuth({
      state: 'state_dedup_1',
      codeVerifier: 'verifier_dedup_1',
      createdAt: fakeNow,
    })
    let exchangeCalls = 0
    let commitCalls = 0
    let releaseExchange
    const gate = new Promise(resolveGate => { releaseExchange = resolveGate })
    const deps = {
      exchange: async args => {
        exchangeCalls += 1
        assert.equal(args.codeVerifier, 'verifier_dedup_1')
        await gate
        return { access_token: 'tok_dedup', user: { id: 'u_dedup' } }
      },
      commit: async (token, user) => {
        commitCalls += 1
        assert.equal(token, 'tok_dedup')
        assert.equal(user.id, 'u_dedup')
      },
    }
    const p1 = oauthStore.completeMobileOAuthLogin({ code: 'code_1', state: 'state_dedup_1' }, deps)
    const p2 = oauthStore.completeMobileOAuthLogin({ code: 'code_1', state: 'state_dedup_1' }, deps)
    releaseExchange()
    assert.deepEqual(await Promise.all([p1, p2]), [true, true])
    assert.equal(exchangeCalls, 1)
    assert.equal(commitCalls, 1)

    fakeNow += 5 * 60 * 1000
    assert.equal(await oauthStore.completeMobileOAuthLogin({ code: 'code_1', state: 'state_dedup_1' }, deps), true)
    assert.equal(exchangeCalls, 1)

    fakeNow += 5 * 60 * 1000
    assert.equal(await oauthStore.completeMobileOAuthLogin({ code: 'code_1', state: 'state_dedup_1' }, deps), false)
    assert.equal(exchangeCalls, 1)
  } finally {
    Date.now = originalNow
    await oauthStore.clearPendingMobileOAuth()
  }
  passed.push('concurrent_and_ttl_repeat_deduplication')
}

// 3. Unknown state / failed exchange / failed commit do not poison retry.
{
  await oauthStore.clearPendingMobileOAuth()
  let exchangeCalls = 0
  const noopCommit = async () => {}
  assert.equal(
    await oauthStore.completeMobileOAuthLogin(
      { code: 'bad', state: 'state_retry_check' },
      { exchange: async () => { exchangeCalls += 1; return { access_token: 't', user: { id: 'u' } } }, commit: noopCommit },
    ),
    false,
  )
  assert.equal(exchangeCalls, 0)

  await oauthStore.savePendingMobileOAuth({ state: 'state_retry_check', codeVerifier: 'v1', createdAt: Date.now() })
  await assert.rejects(
    oauthStore.completeMobileOAuthLogin(
      { code: 'c1', state: 'state_retry_check' },
      { exchange: async () => { exchangeCalls += 1; throw new Error('network error') }, commit: noopCommit },
    ),
    /network error/,
  )
  await oauthStore.savePendingMobileOAuth({ state: 'state_retry_check', codeVerifier: 'v2', createdAt: Date.now() })
  await assert.rejects(
    oauthStore.completeMobileOAuthLogin(
      { code: 'c2', state: 'state_retry_check' },
      {
        exchange: async () => { exchangeCalls += 1; return { access_token: 't2', user: { id: 'u2' } } },
        commit: async () => { throw new Error('commit failed') },
      },
    ),
    /commit failed/,
  )
  await oauthStore.savePendingMobileOAuth({ state: 'state_retry_check', codeVerifier: 'v3', createdAt: Date.now() })
  assert.equal(
    await oauthStore.completeMobileOAuthLogin(
      { code: 'c3', state: 'state_retry_check' },
      { exchange: async () => { exchangeCalls += 1; return { access_token: 't3', user: { id: 'u3' } } }, commit: noopCommit },
    ),
    true,
  )
  assert.equal(exchangeCalls, 3)
  await oauthStore.clearPendingMobileOAuth()
  passed.push('unknown_and_failed_completion_recovery')
}

// 4. Bounded 16-entry FIFO cache eviction + re-saving clears stale completion entry.
{
  const originalNow = Date.now
  let fakeNow = 1_700_001_000_000
  Date.now = () => fakeNow
  try {
    await oauthStore.clearPendingMobileOAuth()
    let exchangeCalls = 0
    const deps = {
      exchange: async () => { exchangeCalls += 1; return { access_token: 'tok', user: { id: 'u' } } },
      commit: async () => {},
    }
    for (let i = 0; i < 20; i += 1) {
      fakeNow += 1000
      const state = `cap_state_${i}`
      await oauthStore.savePendingMobileOAuth({ state, codeVerifier: `verifier_${i}`, createdAt: fakeNow })
      assert.equal(await oauthStore.completeMobileOAuthLogin({ code: `c_${i}`, state }, deps), true)
    }
    assert.equal(exchangeCalls, 20)
    for (let i = 0; i < 4; i += 1) {
      assert.equal(await oauthStore.completeMobileOAuthLogin({ code: `c_${i}`, state: `cap_state_${i}` }, deps), false)
    }
    for (let i = 4; i < 20; i += 1) {
      assert.equal(await oauthStore.completeMobileOAuthLogin({ code: `c_${i}`, state: `cap_state_${i}` }, deps), true)
    }
    assert.equal(exchangeCalls, 20)
    await oauthStore.savePendingMobileOAuth({ state: 'cap_state_19', codeVerifier: 'verifier_fresh', createdAt: fakeNow })
    assert.equal(await oauthStore.completeMobileOAuthLogin({ code: 'c_fresh', state: 'cap_state_19' }, deps), true)
    assert.equal(exchangeCalls, 21)
  } finally {
    Date.now = originalNow
    await oauthStore.clearPendingMobileOAuth()
  }
  passed.push('bounded_fifo_cache_eviction')
}

console.log(JSON.stringify({ mobile_client_cases: passed.length, mobile_client_checks: passed }))
'''


def run_mobile_pkce_frontend(frontend, env):
    bridge_test = frontend / "tests/unit/components/MobileAuthPage.mtw-pkce.test.tsx"
    with bridge_test.open("x", encoding="utf8") as stream:
        stream.write(MOBILE_PKCE_BRIDGE_TEST)
    files = [
        "tests/unit/auth/google.test.ts",
        bridge_test.relative_to(frontend).as_posix(),
    ]
    report = frontend.parent / "mobile-pkce-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= 8, "incomplete mobile PKCE frontend bridge evidence")
    return dict(
        frontend_vitest=count,
        bridge_page_cases=4,
        bridge_fault_recovery=True,
        console_errors=[],
    )


def run_mobile_pkce_client(mobile, env):
    script = mobile.parent / "mtw-mobile-pkce-client.mjs"
    with script.open("x", encoding="utf8") as stream:
        stream.write(MOBILE_PKCE_CLIENT_TEST)
    result = run(["node", script, mobile], mobile.parent, env, timeout=120)
    require(result.returncode == 0, "mobile PKCE client checks failed")
    lines = [line.strip() for line in result.stdout.decode("utf8", "replace").splitlines() if line.strip()]
    proof = json.loads(lines[-1])
    expected_checks = [
        "pkce_s256_and_callback_url_parsing",
        "concurrent_and_ttl_repeat_deduplication",
        "unknown_and_failed_completion_recovery",
        "bounded_fifo_cache_eviction",
    ]
    require(
        proof.get("mobile_client_cases") == len(expected_checks)
        and proof.get("mobile_client_checks") == expected_checks,
        "incomplete mobile PKCE client evidence",
    )
    return proof


BROWSER_SESSION_EXCHANGE_BACKEND = r'''# MTW isolated browser-session-exchange verification. Disposable SQLite and synthetic sessions only.
import json
import os
from pathlib import Path
import re
import secrets

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth import service as auth_service
from app.auth.models import User, VerificationCode
from app.main import create_app


def _issue_native_bearer(app, client, email, monkeypatch):
    monkeypatch.setenv("AUTH_E2E_FIXED_CODE", f"{secrets.randbelow(1000000):06}")
    sent = client.post("/api/auth/email/send-code", json={"email": email})
    assert sent.status_code == 200
    with app.state.sessions() as db:
        code = db.scalar(
            select(VerificationCode)
            .where(VerificationCode.email == email)
            .order_by(VerificationCode.id.desc())
        ).code
    verified = client.post("/api/auth/email/verify", json={"email": email, "code": code})
    assert verified.status_code == 200
    body = verified.json()
    return body["access_token"], body["user"]["id"]


def _record_proof(entry):
    proof_file = Path(os.environ["MTW_BROWSER_SESSION_PROOF"])
    with proof_file.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")


def test_browser_session_exchange_same_origin_and_logout_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_CODE_RESEND_SECONDS", "0")
    app = create_app(f"sqlite:///{(tmp_path / 'browser-exchange.db').as_posix()}")
    origin = "https://doki.example"
    with TestClient(app, base_url=origin) as client:
        bearer, user_id = _issue_native_bearer(app, client, "mtw-browser-exchange-1@e2e.dokiworlds.local", monkeypatch)
        native_headers = {"Authorization": f"Bearer {bearer}"}
        assert client.get("/api/auth/me", headers=native_headers).status_code == 200

        exchanged = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Sec-Fetch-Site": "same-origin"},
        )
        assert exchanged.status_code == 200
        body = exchanged.json()
        session_id = body["session_id"]
        assert body["user"]["id"] == user_id
        assert re.fullmatch(r"[0-9a-f]{32}", session_id)
        assert "access_token" not in body and "token_type" not in body
        assert "no-store" in exchanged.headers.get("cache-control", "").lower()

        cookie_name = f"__Secure-doki_session_{session_id}"
        cookie = next(c for c in client.cookies.jar if c.name == cookie_name)
        cookie_val = cookie.value
        assert cookie_val and cookie_val != bearer and cookie_val not in exchanged.text
        assert cookie.secure and cookie.has_nonstandard_attr("HttpOnly")
        assert cookie.get_nonstandard_attr("SameSite") == "strict"
        assert cookie.path == "/api"
        assert not cookie.domain_specified

        webview_headers = {"Authorization": f"DokiSession {session_id}", "Sec-Fetch-Site": "same-origin"}
        me_webview = client.get("/api/auth/me", headers=webview_headers)
        assert me_webview.status_code == 200
        assert me_webview.json()["id"] == user_id

        cross_me = client.get(
            "/api/auth/me",
            headers={"Authorization": f"DokiSession {session_id}", "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_me.status_code == 403

        client.cookies.clear()
        missing_cookie_me = client.get("/api/auth/me", headers=webview_headers)
        assert missing_cookie_me.status_code == 401

        client.cookies.set(cookie_name, cookie_val, domain="doki.example", path="/api")
        logged_out = client.post("/api/auth/logout", headers=webview_headers)
        assert logged_out.status_code == 204
        after_logout_webview = client.get("/api/auth/me", headers=webview_headers)
        assert after_logout_webview.status_code == 401

        client.cookies.set(cookie_name, cookie_val, domain="doki.example", path="/api")
        replayed = client.get("/api/auth/me", headers=webview_headers)
        assert replayed.status_code == 401

        client.cookies.clear()
        native_after_logout = client.get("/api/auth/me", headers=native_headers)
        assert native_after_logout.status_code == 200
        assert native_after_logout.json()["id"] == user_id

        _record_proof({
            "case": "same_origin_and_logout_isolation",
            "same_origin_exchange": exchanged.status_code,
            "session_id_hex32": True,
            "cookie_httponly": True,
            "cookie_secure": True,
            "cookie_samesite": "strict",
            "cookie_path": "/api",
            "cookie_distinct_from_bearer": True,
            "webview_me_before_logout": me_webview.status_code,
            "webview_cross_site_me": cross_me.status_code,
            "webview_missing_cookie_me": missing_cookie_me.status_code,
            "webview_logout": logged_out.status_code,
            "webview_me_after_logout": after_logout_webview.status_code,
            "webview_cookie_replay_after_logout": replayed.status_code,
            "native_me_after_webview_logout": native_after_logout.status_code,
        })


def test_browser_session_exchange_rejects_cross_site_non_bearer_and_invalid_sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_CODE_RESEND_SECONDS", "0")
    app = create_app(f"sqlite:///{(tmp_path / 'browser-exchange-guards.db').as_posix()}")
    origin = "https://doki.example"
    with TestClient(app, base_url=origin) as client:
        bearer, user_id = _issue_native_bearer(app, client, "mtw-browser-exchange-2@e2e.dokiworlds.local", monkeypatch)
        native_headers = {"Authorization": f"Bearer {bearer}"}

        cross_site = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_site.status_code == 403
        assert "set-cookie" not in cross_site.headers

        foreign_origin = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Origin": "https://evil.example"},
        )
        assert foreign_origin.status_code == 403
        assert "set-cookie" not in foreign_origin.headers

        missing_origin = client.post("/api/auth/browser-session", headers=native_headers)
        assert missing_origin.status_code == 403
        assert "set-cookie" not in missing_origin.headers

        valid = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Sec-Fetch-Site": "same-origin"},
        )
        assert valid.status_code == 200
        sid = valid.json()["session_id"]

        non_bearer_dokisession = client.post(
            "/api/auth/browser-session",
            headers={"Authorization": f"DokiSession {sid}", "Sec-Fetch-Site": "same-origin"},
        )
        assert non_bearer_dokisession.status_code == 401
        assert "set-cookie" not in non_bearer_dokisession.headers

        missing_auth = client.post("/api/auth/browser-session", headers={"Sec-Fetch-Site": "same-origin"})
        assert missing_auth.status_code == 401

        basic_auth = client.post(
            "/api/auth/browser-session",
            headers={"Authorization": "Basic dGVzdDp0ZXN0", "Sec-Fetch-Site": "same-origin"},
        )
        assert basic_auth.status_code == 401

        invalid_bearer = client.post(
            "/api/auth/browser-session",
            headers={"Authorization": "Bearer dws_invalid_mtw_token", "Sec-Fetch-Site": "same-origin"},
        )
        assert invalid_bearer.status_code == 401

        bearer2, _ = _issue_native_bearer(app, client, "mtw-browser-exchange-2@e2e.dokiworlds.local", monkeypatch)
        assert client.post("/api/auth/logout", headers={"Authorization": f"Bearer {bearer2}"}).status_code == 204
        revoked_bearer = client.post(
            "/api/auth/browser-session",
            headers={"Authorization": f"Bearer {bearer2}", "Sec-Fetch-Site": "same-origin"},
        )
        assert revoked_bearer.status_code == 401

        with app.state.sessions.begin() as db:
            record = db.get(User, int(user_id))
            record.account_state = "suspended"
        suspended_bearer = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Sec-Fetch-Site": "same-origin"},
        )
        assert suspended_bearer.status_code == 401

        _record_proof({
            "case": "rejections",
            "cross_site_exchange": cross_site.status_code,
            "foreign_origin_exchange": foreign_origin.status_code,
            "missing_origin_exchange": missing_origin.status_code,
            "non_bearer_dokisession_exchange": non_bearer_dokisession.status_code,
            "missing_auth_exchange": missing_auth.status_code,
            "basic_auth_exchange": basic_auth.status_code,
            "invalid_bearer_exchange": invalid_bearer.status_code,
            "revoked_bearer_exchange": revoked_bearer.status_code,
            "suspended_bearer_exchange": suspended_bearer.status_code,
        })


def test_browser_session_exchange_fault_injection_and_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_CODE_RESEND_SECONDS", "0")
    app = create_app(f"sqlite:///{(tmp_path / 'browser-exchange-fault.db').as_posix()}")
    origin = "https://doki.example"
    with TestClient(app, base_url=origin) as client:
        bearer, user_id = _issue_native_bearer(app, client, "mtw-browser-exchange-3@e2e.dokiworlds.local", monkeypatch)
        native_headers = {"Authorization": f"Bearer {bearer}"}

        original_resolve = auth_service.resolve_authenticated_public_user
        state = {"failed": False}

        def flaky_resolve(factory, raw_token):
            if not state["failed"]:
                state["failed"] = True
                raise RuntimeError("mtw injected transient auth store fault")
            return original_resolve(factory, raw_token)

        monkeypatch.setattr(auth_service, "resolve_authenticated_public_user", flaky_resolve)

        faulted = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Sec-Fetch-Site": "same-origin"},
        )
        assert faulted.status_code == 503
        assert "set-cookie" not in faulted.headers

        recovered = client.post(
            "/api/auth/browser-session",
            headers={**native_headers, "Sec-Fetch-Site": "same-origin"},
        )
        assert recovered.status_code == 200
        sid = recovered.json()["session_id"]
        assert re.fullmatch(r"[0-9a-f]{32}", sid)

        webview_headers = {"Authorization": f"DokiSession {sid}", "Sec-Fetch-Site": "same-origin"}
        me_ok = client.get("/api/auth/me", headers=webview_headers)
        assert me_ok.status_code == 200 and me_ok.json()["id"] == user_id
        assert client.post("/api/auth/logout", headers=webview_headers).status_code == 204
        assert client.get("/api/auth/me", headers=webview_headers).status_code == 401
        assert client.get("/api/auth/me", headers=native_headers).status_code == 200

        _record_proof({
            "case": "fault_injection_and_recovery",
            "fault_injected_status": faulted.status_code,
            "fault_recovered_status": recovered.status_code,
            "recovered_webview_me": me_ok.status_code,
        })
'''


BROWSER_SESSION_EXCHANGE_FRONTEND_TEST = r'''// MTW isolated mobile-native-bridge browser-session exchange and fault recovery verification.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { installNativeBridgeListeners } from '@/lib/mobile-native-bridge'
import { clearSession, readSessionId, readUser } from '@/auth/session'

describe('mtw browser-session exchange bridge recovery', () => {
  afterEach(() => {
    delete window.ReactNativeWebView
    delete window.__DOKI_NATIVE_SHELL__
    delete window.__dokiReceiveNativeMessage
    clearSession()
    vi.restoreAllMocks()
  })

  it('recovers cleanly after an injected 503 failure on /api/auth/browser-session', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const posted: unknown[] = []
    window.ReactNativeWebView = { postMessage: (data: string) => posted.push(JSON.parse(data)) }
    const sid = 'b'.repeat(32)
    const user = { id: '100201', display_name: 'Bridge Tester', permissions: ['user'] }
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'Auth service unavailable' }), { status: 503 }))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ session_id: sid, expires_in: 3600, user }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )

    const cleanup = installNativeBridgeListeners(() => '/home')
    try {
      const payload = { type: 'doki:native-sync' as const, accessToken: 'dws_fault_token', user }
      window.__dokiReceiveNativeMessage?.(payload)
      await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1))
      await new Promise(resolve => setTimeout(resolve, 20))
      expect(readSessionId()).toBeNull()
      expect(posted).toEqual([])

      window.__dokiReceiveNativeMessage?.(payload)
      await vi.waitFor(() => expect(readSessionId()).toBe(sid))
      expect(fetchSpy).toHaveBeenCalledTimes(2)
      expect(readUser()?.id).toBe('100201')
      expect(posted).toContainEqual({ type: 'doki:web-auth-changed', user })
      expect(consoleError).not.toHaveBeenCalled()
    } finally {
      cleanup()
    }
  })

  it('handles injected network error and recovers on subsequent native sync', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    window.ReactNativeWebView = { postMessage: () => {} }
    const sid = 'c'.repeat(32)
    const user = { id: '100202', display_name: 'Retry Tester', permissions: ['user'] }
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
      .mockRejectedValueOnce(new Error('injected network outage'))
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ session_id: sid, expires_in: 3600, user }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      )

    const cleanup = installNativeBridgeListeners(() => '/')
    try {
      const payload = { type: 'doki:native-sync' as const, accessToken: 'dws_net_token', user }
      window.__dokiReceiveNativeMessage?.(payload)
      await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1))
      await new Promise(resolve => setTimeout(resolve, 20))
      expect(readSessionId()).toBeNull()

      window.__dokiReceiveNativeMessage?.(payload)
      await vi.waitFor(() => expect(readSessionId()).toBe(sid))
      expect(fetchSpy).toHaveBeenCalledTimes(2)
      expect(consoleError).not.toHaveBeenCalled()
    } finally {
      cleanup()
    }
  })

  it('keeps WebView session cleared on 403/401 rejection and native sign-out without console errors', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const posted: unknown[] = []
    window.ReactNativeWebView = { postMessage: (data: string) => posted.push(JSON.parse(data)) }
    const user = { id: '100203', display_name: 'Guard Tester', permissions: ['user'] }
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'forbidden' }), { status: 403 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'unauthorized' }), { status: 401 }))

    const cleanup = installNativeBridgeListeners(() => '/home')
    try {
      window.__dokiReceiveNativeMessage?.({ type: 'doki:native-sync', accessToken: 'dws_403', user })
      await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(1))
      await new Promise(resolve => setTimeout(resolve, 20))
      expect(readSessionId()).toBeNull()

      window.__dokiReceiveNativeMessage?.({ type: 'doki:native-sync', accessToken: 'dws_401', user })
      await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalledTimes(2))
      await new Promise(resolve => setTimeout(resolve, 20))
      expect(readSessionId()).toBeNull()
      expect(posted).toEqual([])
      expect(consoleError).not.toHaveBeenCalled()
    } finally {
      cleanup()
    }
  })
})
'''


def run_browser_session_frontend(frontend, env):
    bridge_test = frontend / "tests/unit/lib/mobile-native-bridge.mtw-browser-session.test.ts"
    with bridge_test.open("x", encoding="utf8") as stream:
        stream.write(BROWSER_SESSION_EXCHANGE_FRONTEND_TEST)
    files = [
        "tests/unit/lib/mobile-native-bridge.test.ts",
        bridge_test.relative_to(frontend).as_posix(),
    ]
    report = frontend.parent / "browser-session-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= 7, "incomplete browser-session frontend bridge evidence")
    return dict(
        frontend_vitest=count,
        bridge_exchange_cases=3,
        bridge_fault_recovery=True,
        console_errors=[],
    )


def _validate_browser_session_proof(proof_path):
    require(proof_path.is_file(), "missing browser-session proof")
    rows = [json.loads(line) for line in proof_path.read_text(encoding="utf8").splitlines() if line.strip()]
    by_case = {row.get("case"): row for row in rows if isinstance(row, dict)}
    require(set(by_case) == {"same_origin_and_logout_isolation", "rejections", "fault_injection_and_recovery"},
            "incomplete browser-session proof sections")
    iso = by_case["same_origin_and_logout_isolation"]
    rej = by_case["rejections"]
    flt = by_case["fault_injection_and_recovery"]
    require(
        iso.get("same_origin_exchange") == 200
        and iso.get("session_id_hex32") is True
        and iso.get("cookie_httponly") is True
        and iso.get("cookie_secure") is True
        and iso.get("cookie_samesite") == "strict"
        and iso.get("cookie_path") == "/api"
        and iso.get("cookie_distinct_from_bearer") is True
        and iso.get("webview_me_before_logout") == 200
        and iso.get("webview_cross_site_me") == 403
        and iso.get("webview_missing_cookie_me") == 401
        and iso.get("webview_logout") == 204
        and iso.get("webview_me_after_logout") == 401
        and iso.get("webview_cookie_replay_after_logout") == 401
        and iso.get("native_me_after_webview_logout") == 200
        and rej.get("cross_site_exchange") == 403
        and rej.get("foreign_origin_exchange") == 403
        and rej.get("missing_origin_exchange") == 403
        and rej.get("non_bearer_dokisession_exchange") == 401
        and rej.get("missing_auth_exchange") == 401
        and rej.get("basic_auth_exchange") == 401
        and rej.get("invalid_bearer_exchange") == 401
        and rej.get("revoked_bearer_exchange") == 401
        and rej.get("suspended_bearer_exchange") == 401
        and flt.get("fault_injected_status") == 503
        and flt.get("fault_recovered_status") == 200
        and flt.get("recovered_webview_me") == 200,
        "incomplete browser-session route verification proof",
    )
    return {k: {fk: fv for fk, fv in v.items() if fk != "case"} for k, v in by_case.items()}


ACCOUNT_PROFILE_BACKEND = r"""# MTW isolated account-profile verification. Disposable SQLite, synthetic accounts, and in-memory OSS double only.
import json
import os
from pathlib import Path
import secrets

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import oss_client
from app.auth import service as auth_service
from app.auth.models import VerificationCode
from app.main import create_app


def _login_synthetic(app, client, email, monkeypatch):
    monkeypatch.setenv("AUTH_E2E_FIXED_CODE", f"{secrets.randbelow(1000000):06}")
    sent = client.post("/api/auth/email/send-code", json={"email": email})
    assert sent.status_code == 200
    with app.state.sessions() as db:
        code = db.scalar(
            select(VerificationCode)
            .where(VerificationCode.email == email)
            .order_by(VerificationCode.id.desc())
        ).code
    verified = client.post("/api/auth/email/verify", json={"email": email, "code": code})
    assert verified.status_code == 200
    body = verified.json()
    return body["access_token"], body["user"]


def _patch_oss(monkeypatch, uploaded):
    async def fake_upload(key, data, content_type=None, **_):
        uploaded[key] = (bytes(data), content_type)

    monkeypatch.setattr(oss_client, "is_enabled", lambda: True)
    monkeypatch.setattr(oss_client, "upload_bytes", fake_upload)
    monkeypatch.setattr(oss_client, "presign_url", lambda key, **_: f"https://cdn.test/{key}")


def _record_proof(entry):
    proof_file = Path(os.environ["MTW_ACCOUNT_PROFILE_PROOF"])
    with proof_file.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")


def test_account_profile_upload_and_relogin_persistence(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_CODE_RESEND_SECONDS", "0")
    uploaded = {}
    _patch_oss(monkeypatch, uploaded)
    app = create_app(f"sqlite:///{(tmp_path / 'account-profile-persist.db').as_posix()}")
    email = "mtw-account-profile-1@e2e.dokiworlds.local"
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    webp = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"1" * 48

    with TestClient(app) as client:
        token, user = _login_synthetic(app, client, email, monkeypatch)
        headers = {"Authorization": f"Bearer {token}"}
        initial_me = client.get("/api/auth/me", headers=headers)
        assert initial_me.status_code == 200
        user_id = str(initial_me.json()["id"])
        assert initial_me.json()["email"] == email

        up_png = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("first.png", png, "image/png")})
        assert up_png.status_code == 200
        initial_avatar_url = up_png.json()["avatar_url"]
        assert initial_avatar_url.startswith(f"https://cdn.test/avatars/{user_id}/") and initial_avatar_url.endswith(".png")
        assert client.get("/api/auth/me", headers=headers).json()["avatar_url"] == initial_avatar_url

        up_webp = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("second.webp", webp, "image/webp")})
        assert up_webp.status_code == 200
        updated_avatar_url = up_webp.json()["avatar_url"]
        assert updated_avatar_url.startswith(f"https://cdn.test/avatars/{user_id}/") and updated_avatar_url.endswith(".webp")
        assert updated_avatar_url != initial_avatar_url

        logged_out = client.post("/api/auth/logout", headers=headers)
        assert logged_out.status_code == 204
        me_after_logout = client.get("/api/auth/me", headers=headers)
        assert me_after_logout.status_code == 401

        relogin_token, relogin_user = _login_synthetic(app, client, email, monkeypatch)
        assert str(relogin_user["id"]) == user_id
        relogin_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {relogin_token}"})
        assert relogin_me.status_code == 200
        persisted = relogin_me.json()["avatar_url"] == updated_avatar_url
        assert persisted

        _record_proof({
            "case": "upload_and_relogin_persistence",
            "initial_me_status": initial_me.status_code,
            "upload_png_status": up_png.status_code,
            "upload_webp_status": up_webp.status_code,
            "logout_status": logged_out.status_code,
            "me_after_logout_status": me_after_logout.status_code,
            "relogin_me_status": relogin_me.status_code,
            "relogin_avatar_persisted": persisted,
            "initial_avatar_url": initial_avatar_url,
            "updated_avatar_url": updated_avatar_url,
            "user_id": user_id,
            "email": email,
        })


def test_account_profile_upload_failures_preserve_previous_avatar(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_CODE_RESEND_SECONDS", "0")
    uploaded = {}
    _patch_oss(monkeypatch, uploaded)
    app = create_app(f"sqlite:///{(tmp_path / 'account-profile-failures.db').as_posix()}")
    email = "mtw-account-profile-2@e2e.dokiworlds.local"
    png = b"\x89PNG\r\n\x1a\n" + b"a" * 64
    jpg = b"\xff\xd8\xff\xe0" + b"b" * 64

    with TestClient(app) as client:
        token, _ = _login_synthetic(app, client, email, monkeypatch)
        headers = {"Authorization": f"Bearer {token}"}
        seed = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("seed.png", png, "image/png")})
        assert seed.status_code == 200
        original_url = seed.json()["avatar_url"]

        bad_type = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("bad.txt", b"not-an-image", "text/plain")})
        assert bad_type.status_code == 400
        preserved_bad_type = client.get("/api/auth/me", headers=headers).json()["avatar_url"] == original_url

        oversized_bytes = b"\x89PNG\r\n\x1a\n" + b"x" * (auth_service.AVATAR_MAX_BYTES + 16)
        oversized = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("big.png", oversized_bytes, "image/png")})
        assert oversized.status_code == 400
        preserved_oversized = client.get("/api/auth/me", headers=headers).json()["avatar_url"] == original_url

        unauth = client.post("/api/auth/me/avatar", files={"file": ("unauth.png", png, "image/png")})
        assert unauth.status_code == 401
        preserved_unauth = client.get("/api/auth/me", headers=headers).json()["avatar_url"] == original_url

        monkeypatch.setattr(oss_client, "is_enabled", lambda: False)
        oss_unavailable = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("oss.jpg", jpg, "image/jpeg")})
        assert oss_unavailable.status_code == 503
        preserved_oss = client.get("/api/auth/me", headers=headers).json()["avatar_url"] == original_url

        monkeypatch.setattr(oss_client, "is_enabled", lambda: True)
        recovered = client.post("/api/auth/me/avatar", headers=headers, files={"file": ("ok.jpg", jpg, "image/jpeg")})
        assert recovered.status_code == 200
        recovered_url = recovered.json()["avatar_url"]
        recovered_changed = recovered_url != original_url and client.get("/api/auth/me", headers=headers).json()["avatar_url"] == recovered_url
        original_preserved = all((preserved_bad_type, preserved_oversized, preserved_unauth, preserved_oss))
        assert original_preserved and recovered_changed

        _record_proof({
            "case": "upload_failures_preserve_previous_avatar",
            "bad_type_status": bad_type.status_code,
            "oversized_status": oversized.status_code,
            "unauth_status": unauth.status_code,
            "oss_unavailable_status": oss_unavailable.status_code,
            "recovered_status": recovered.status_code,
            "original_preserved_on_all_failures": original_preserved,
            "recovered_changed_avatar": recovered_changed,
        })


def test_account_profile_relogin_and_cross_account_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_CODE_RESEND_SECONDS", "0")
    uploaded = {}
    _patch_oss(monkeypatch, uploaded)
    app = create_app(f"sqlite:///{(tmp_path / 'account-profile-isolation.db').as_posix()}")
    email_a = "mtw-account-profile-a@e2e.dokiworlds.local"
    email_b = "mtw-account-profile-b@e2e.dokiworlds.local"
    png_a = b"\x89PNG\r\n\x1a\n" + b"z" * 64

    with TestClient(app) as client:
        token_a, user_a = _login_synthetic(app, client, email_a, monkeypatch)
        headers_a = {"Authorization": f"Bearer {token_a}"}
        up_a = client.post("/api/auth/me/avatar", headers=headers_a, files={"file": ("a.png", png_a, "image/png")})
        assert up_a.status_code == 200
        avatar_a = up_a.json()["avatar_url"]
        assert client.post("/api/auth/logout", headers=headers_a).status_code == 204

        token_b, user_b = _login_synthetic(app, client, email_b, monkeypatch)
        headers_b = {"Authorization": f"Bearer {token_b}"}
        me_b = client.get("/api/auth/me", headers=headers_b)
        assert me_b.status_code == 200
        distinct_users = str(user_a["id"]) != str(user_b["id"])
        account_b_clean = me_b.json().get("avatar_url") in (None, "") and me_b.json().get("avatar_url") != avatar_a
        assert distinct_users and account_b_clean
        assert client.post("/api/auth/logout", headers=headers_b).status_code == 204

        token_a2, _ = _login_synthetic(app, client, email_a, monkeypatch)
        me_a2 = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token_a2}"})
        assert me_a2.status_code == 200
        restored = me_a2.json().get("avatar_url") == avatar_a
        assert restored

        _record_proof({
            "case": "relogin_and_cross_account_isolation",
            "account_b_avatar_clean": account_b_clean,
            "account_a_relogin_restored": restored,
            "distinct_users": distinct_users,
        })
"""


ACCOUNT_PROFILE_FRONTEND_TEST = r"""// MTW isolated account-profile avatar sync, failure preservation, and relogin verification.
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { logout, notifyAuthChanged, uploadAvatar } from '@/auth/api'
import { clearSession, readUser, saveSession, type AuthUser } from '@/auth/session'
import { useAuthStore } from '@/auth/auth-store'
import { useAuthUser } from '@/auth/useAuthUser'
import UserAvatar from '@/auth/UserAvatar'

function AvatarSyncHarness() {
  const user = useAuthUser()
  if (!user) return <div data-testid="signed-out">signed-out</div>
  return (
    <div>
      <nav data-testid="nav-avatar">
        <UserAvatar user={user} />
      </nav>
      <section data-testid="account-avatar">
        <UserAvatar user={user} />
      </section>
    </div>
  )
}

function avatarSrc(testId: string) {
  return screen.getByTestId(testId).querySelector('img')?.getAttribute('src') ?? null
}

const clients: QueryClient[] = []

function renderHarness() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  clients.push(client)
  return render(
    <QueryClientProvider client={client}>
      <AvatarSyncHarness />
    </QueryClientProvider>,
  )
}

afterEach(() => {
  cleanup()
  clients.splice(0).forEach((c) => c.clear())
  clearSession()
  useAuthStore.setState({ sessionId: null, user: null })
  vi.restoreAllMocks()
})

describe('mtw account-profile nav and account avatar synchronization', () => {
  it('synchronizes nav and account avatars on upload and persists across logout/relogin', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    let serverUser: AuthUser = {
      id: '100001',
      email: 'mtw-account-profile-1@e2e.dokiworlds.local',
      display_name: 'QA Tester',
      avatar_url: 'https://cdn.test/avatars/100001/first.png',
      permissions: [],
    }
    const updatedUrl = 'https://cdn.test/avatars/100001/second.webp'

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.endsWith('/api/auth/me') && (!init?.method || init.method === 'GET')) {
        return Response.json(serverUser)
      }
      if (url.endsWith('/api/auth/me/avatar') && init?.method === 'POST') {
        serverUser = { ...serverUser, avatar_url: updatedUrl }
        return Response.json(serverUser)
      }
      if (url.endsWith('/api/auth/logout') && init?.method === 'POST') {
        return new Response(null, { status: 204 })
      }
      return new Response(null, { status: 404 })
    })

    saveSession('a'.repeat(32), serverUser)
    renderHarness()

    await waitFor(() => {
      expect(avatarSrc('nav-avatar')).toContain('first.png')
      expect(avatarSrc('account-avatar')).toContain('first.png')
    })

    await uploadAvatar(new Blob([new Uint8Array([0x52, 0x49, 0x46, 0x46])], { type: 'image/webp' }))
    await waitFor(() => {
      expect(avatarSrc('nav-avatar')).toContain('second.webp')
      expect(avatarSrc('account-avatar')).toContain('second.webp')
    })
    expect(readUser()?.avatar_url).toBe(updatedUrl)

    await logout()
    await waitFor(() => expect(screen.getByTestId('signed-out')).toBeTruthy())
    expect(readUser()).toBeNull()

    saveSession('b'.repeat(32), { ...serverUser, avatar_url: undefined })
    notifyAuthChanged()
    await waitFor(() => {
      expect(avatarSrc('nav-avatar')).toContain('second.webp')
      expect(avatarSrc('account-avatar')).toContain('second.webp')
    })
    expect(consoleError).not.toHaveBeenCalled()
  })

  it('preserves previous nav and account avatars when upload fails with 400 or 503', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const originalUrl = 'https://cdn.test/avatars/100002/original.png'
    const serverUser: AuthUser = {
      id: '100002',
      email: 'mtw-account-profile-2@e2e.dokiworlds.local',
      display_name: 'QA Tester 2',
      avatar_url: originalUrl,
      permissions: [],
    }
    let failStatus = 400

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.endsWith('/api/auth/me')) return Response.json(serverUser)
      if (url.endsWith('/api/auth/me/avatar') && init?.method === 'POST') {
        return Response.json({ detail: 'upload rejected' }, { status: failStatus })
      }
      return new Response(null, { status: 404 })
    })

    saveSession('c'.repeat(32), serverUser)
    renderHarness()
    await waitFor(() => {
      expect(avatarSrc('nav-avatar')).toContain('original.png')
      expect(avatarSrc('account-avatar')).toContain('original.png')
    })

    await expect(uploadAvatar(new Blob(['bad'], { type: 'text/plain' }))).rejects.toThrow()
    expect(readUser()?.avatar_url).toBe(originalUrl)
    expect(avatarSrc('nav-avatar')).toContain('original.png')
    expect(avatarSrc('account-avatar')).toContain('original.png')

    failStatus = 503
    await expect(uploadAvatar(new Blob(['oss'], { type: 'image/png' }))).rejects.toThrow()
    expect(readUser()?.avatar_url).toBe(originalUrl)
    expect(avatarSrc('nav-avatar')).toContain('original.png')
    expect(avatarSrc('account-avatar')).toContain('original.png')
    expect(consoleError).not.toHaveBeenCalled()
  })

  it('clears prior account avatar when switching to a second account after logout', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const userA: AuthUser = {
      id: '100003',
      email: 'mtw-account-profile-a@e2e.dokiworlds.local',
      display_name: 'User A',
      avatar_url: 'https://cdn.test/avatars/100003/user-a.png',
      permissions: [],
    }
    const userB: AuthUser = {
      id: '100004',
      email: 'mtw-account-profile-b@e2e.dokiworlds.local',
      display_name: 'User B',
      avatar_url: null,
      permissions: [],
    }
    let activeUser: AuthUser = userA

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
      if (url.endsWith('/api/auth/me')) return Response.json(activeUser)
      if (url.endsWith('/api/auth/logout') && init?.method === 'POST') return new Response(null, { status: 204 })
      return new Response(null, { status: 404 })
    })

    saveSession('d'.repeat(32), userA)
    renderHarness()
    await waitFor(() => expect(avatarSrc('nav-avatar')).toContain('user-a.png'))

    await logout()
    await waitFor(() => expect(screen.getByTestId('signed-out')).toBeTruthy())

    activeUser = userB
    saveSession('e'.repeat(32), userB)
    notifyAuthChanged()
    await waitFor(() => {
      expect(screen.getByTestId('nav-avatar')).toBeTruthy()
      expect(avatarSrc('nav-avatar')).toBeNull()
      expect(avatarSrc('account-avatar')).toBeNull()
    })
    expect(consoleError).not.toHaveBeenCalled()
  })
})
"""


def run_account_profile_frontend(frontend, env):
    sync_test = frontend / "tests/unit/components/account-profile.mtw.test.tsx"
    with sync_test.open("x", encoding="utf8") as stream:
        stream.write(ACCOUNT_PROFILE_FRONTEND_TEST)
    files = [
        "tests/unit/auth/api.test.ts",
        "tests/unit/components/AuthUser.test.tsx",
        sync_test.relative_to(frontend).as_posix(),
    ]
    report = frontend.parent / "account-profile-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= 5, "incomplete account-profile frontend avatar sync evidence")
    return dict(
        frontend_vitest=count,
        avatar_sync_cases=3,
        failure_preserves_original=True,
        console_errors=[],
    )


def _validate_account_profile_proof(proof_path):
    require(proof_path.is_file(), "missing account-profile proof")
    rows = [json.loads(line) for line in proof_path.read_text(encoding="utf8").splitlines() if line.strip()]
    by_case = {row.get("case"): row for row in rows if isinstance(row, dict)}
    require(
        set(by_case) == {
            "upload_and_relogin_persistence",
            "upload_failures_preserve_previous_avatar",
            "relogin_and_cross_account_isolation",
        },
        "incomplete account-profile proof sections",
    )
    persist = by_case["upload_and_relogin_persistence"]
    failures = by_case["upload_failures_preserve_previous_avatar"]
    iso = by_case["relogin_and_cross_account_isolation"]
    require(
        persist.get("initial_me_status") == 200
        and persist.get("upload_png_status") == 200
        and persist.get("upload_webp_status") == 200
        and persist.get("logout_status") == 204
        and persist.get("me_after_logout_status") == 401
        and persist.get("relogin_me_status") == 200
        and persist.get("relogin_avatar_persisted") is True
        and isinstance(persist.get("initial_avatar_url"), str) and bool(persist.get("initial_avatar_url"))
        and isinstance(persist.get("updated_avatar_url"), str) and bool(persist.get("updated_avatar_url"))
        and persist.get("initial_avatar_url") != persist.get("updated_avatar_url")
        and isinstance(persist.get("user_id"), str) and bool(persist.get("user_id"))
        and isinstance(persist.get("email"), str) and bool(persist.get("email"))
        and failures.get("bad_type_status") == 400
        and failures.get("oversized_status") == 400
        and failures.get("unauth_status") == 401
        and failures.get("oss_unavailable_status") == 503
        and failures.get("recovered_status") == 200
        and failures.get("original_preserved_on_all_failures") is True
        and failures.get("recovered_changed_avatar") is True
        and iso.get("account_b_avatar_clean") is True
        and iso.get("account_a_relogin_restored") is True
        and iso.get("distinct_users") is True,
        "incomplete account-profile verification proof",
    )
    return {k: {fk: fv for fk, fv in v.items() if fk != "case"} for k, v in by_case.items()}


NPC_PAYOFF_REFRESH_BACKEND = r"""# MTW isolated npc-payoff-refresh verification. Disposable SQLite and synthetic English V3 pack only.
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

import app.main as main
from app.ai_director.live_npc_actions import generate_live_causal_actions
from app.rules import Registry, fresh_state, tool_runtime
from app.content_text_limits import english_card_text
from app.rules.tool_runtime.npc_actions import merge_dynamic
from app.storage import SaveOwner, write
from tests.fixtures_v3 import waterworld_pack

ACTION = (
    "Inspect the primary harbor records with the station clerk before the night tide rises "
    "and compare every missing entry against the dock log"
)
PAYOFF = "You can then tell the coast guard where the lost boat was last seen and organize a search."
EXACT_240_HINT = (
    "You will learn whether the boat turned back after a flare or could still "
    "have reached the outer harbor before the eastern gates closed for the night. "
    + PAYOFF
)
LONG_HINT = (
    "You will learn whether the missing boat turned back after the red signal flare or could still "
    "have reached the outer harbor before the eastern gates closed for the night. "
    + PAYOFF
)
INDIVISIBLE_HINT = (
    'Read "Wait. Don\'t leave." aloud to the harbor keeper and ask the other witnesses to confirm '
    "every single entry in the coastal dispatch ledger before anyone moves the spare lantern "
    "across the lower stone pier while the winter tide is still rising against the outer sea wall"
)
AUTHORED_HINT = "She may later open the locked harbor dispatch room for you."
NPC_ID = "npc_su"


def _record_proof(entry):
    path = Path(os.environ["MTW_NPC_PAYOFF_PROOF"])
    with path.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _record_cards(scenario, before_card, after_card, expected):
    path = Path(os.environ["MTW_NPC_PAYOFF_CARDS"])
    payload = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    payload[scenario] = {
        "before": before_card,
        "after": after_card,
        "expected": expected,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")


def _english_pack():
    pack = waterworld_pack()
    pack["manifest"]["language"] = "en"
    return pack


def _find_tool(pack, tool_id):
    return next(t for t in pack["manifest"]["tools"] if t["id"] == tool_id)


def _run_save_and_refresh(tmp_path, monkeypatch, pack, state, registry, *, tool_id, raw_hint, scenario):
    async def model(instruction, context, schema):
        return {"actions": [{
            "toolId": tool_id,
            "riskTier": "steady",
            "intentTone": "friendly",
            "dcOffset": 0,
            "shortTitle": "Inspect Records",
            "displayText": ACTION,
            "futureHint": raw_hint,
        }]}

    rows = asyncio.run(generate_live_causal_actions(
        state, registry, NPC_ID, just_executed={}, recent_dialogue=[], call_model=model,
    ))
    assert len(rows) == 1
    merge_dynamic(state, registry, NPC_ID, rows)
    tool_runtime.refresh_ambient_proposals(state, registry)

    orig_pack_data = main.pack_data
    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(
        main,
        "pack_data",
        lambda pid=None, *args, **kwargs: deepcopy(pack) if pid == pack["packId"] else orig_pack_data(pid, *args, **kwargs),
    )
    app = main.create_app(f"sqlite:///{(tmp_path / f'{scenario}.db').as_posix()}")
    guest = str(uuid4())
    owner = SaveOwner(guest_key=guest)
    with app.state.sessions.begin() as session:
        write(session, owner, pack["packId"], {"state": state, "journal": main.empty_journal(), "paused": None})

    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        before_resp = client.get("/api/game/save", params={"packId": pack["packId"]})
        assert before_resp.status_code == 200, before_resp.text
        before_state = before_resp.json()["state"]
        before_card = next(row for row in before_state["v3NpcActionProposals"][NPC_ID] if row.get("dynamicId"))

        refreshed = deepcopy(before_state)
        tool_runtime.refresh_ambient_proposals(refreshed, Registry(pack, refreshed))
        with app.state.sessions.begin() as session:
            write(session, owner, pack["packId"], {"state": refreshed, "journal": main.empty_journal(), "paused": None})

        after_resp = client.get("/api/game/save", params={"packId": pack["packId"]})
        assert after_resp.status_code == 200, after_resp.text
        after_state = after_resp.json()["state"]
        after_card = next(row for row in after_state["v3NpcActionProposals"][NPC_ID] if row.get("dynamicId"))

    return rows[0], before_card, after_card


def test_npc_payoff_exact_240_retained_after_refresh(tmp_path, monkeypatch):
    assert len(EXACT_240_HINT) == 240
    pack = _english_pack()
    state = fresh_state(pack, seed=101)
    registry = Registry(pack, state)
    row, before_card, after_card = _run_save_and_refresh(
        tmp_path, monkeypatch, pack, state, registry,
        tool_id="improv_social", raw_hint=EXACT_240_HINT, scenario="exact_240",
    )
    assert row["futureHint"] == EXACT_240_HINT
    assert before_card["futureHint"] == before_card["detail"]["futureHint"] == EXACT_240_HINT
    assert after_card["futureHint"] == after_card["detail"]["futureHint"] == EXACT_240_HINT
    assert len(after_card["futureHint"]) == 240
    _record_cards("exact_240", before_card, after_card, EXACT_240_HINT)
    _record_proof({
        "case": "exact_240",
        "raw_len": len(EXACT_240_HINT),
        "approved_len": len(after_card["futureHint"]),
        "retained_verbatim": after_card["futureHint"] == EXACT_240_HINT,
        "face_detail_match_before": before_card["futureHint"] == before_card["detail"]["futureHint"],
        "face_detail_match_after": after_card["futureHint"] == after_card["detail"]["futureHint"],
        "preserved_after_refresh": before_card["futureHint"] == after_card["futureHint"],
        "save_http": 200,
    })


def test_npc_payoff_over_240_extracts_complete_ending_after_refresh(tmp_path, monkeypatch):
    assert len(LONG_HINT) > 240
    pack = _english_pack()
    state = fresh_state(pack, seed=102)
    registry = Registry(pack, state)
    row, before_card, after_card = _run_save_and_refresh(
        tmp_path, monkeypatch, pack, state, registry,
        tool_id="improv_social", raw_hint=LONG_HINT, scenario="over_240_payoff",
    )
    assert row["futureHint"] == PAYOFF
    assert before_card["futureHint"] == before_card["detail"]["futureHint"] == PAYOFF
    assert after_card["futureHint"] == after_card["detail"]["futureHint"] == PAYOFF
    assert 0 < len(after_card["futureHint"]) <= 240
    _record_cards("over_240_payoff", before_card, after_card, PAYOFF)
    _record_proof({
        "case": "over_240_payoff",
        "raw_len": len(LONG_HINT),
        "approved_len": len(after_card["futureHint"]),
        "extracted_payoff": after_card["futureHint"] == PAYOFF,
        "face_detail_match_before": before_card["futureHint"] == before_card["detail"]["futureHint"],
        "face_detail_match_after": after_card["futureHint"] == after_card["detail"]["futureHint"],
        "preserved_after_refresh": before_card["futureHint"] == after_card["futureHint"],
        "save_http": 200,
    })


def test_npc_payoff_indivisible_falls_back_to_authored_hint(tmp_path, monkeypatch):
    assert len(INDIVISIBLE_HINT) > 240 and english_card_text(INDIVISIBLE_HINT, "futureHint") == ""
    import app.rules.tool_runtime.proposal_governor as governor

    orig_eligible = governor.eligible_tools

    def eligible_with_authored(*args, **kwargs):
        rows = [deepcopy(row) for row in orig_eligible(*args, **kwargs)]
        for row in rows:
            if row.get("id") == "improv_social":
                row["futurePayoffHint"] = AUTHORED_HINT
        return rows

    monkeypatch.setattr(governor, "eligible_tools", eligible_with_authored)

    pack = _english_pack()
    state = fresh_state(pack, seed=103)
    registry = Registry(pack, state)
    row, before_card, after_card = _run_save_and_refresh(
        tmp_path, monkeypatch, pack, state, registry,
        tool_id="improv_social", raw_hint=INDIVISIBLE_HINT, scenario="indivisible_authored",
    )
    assert row["futureHint"] == AUTHORED_HINT
    assert before_card["futureHint"] == before_card["detail"]["futureHint"] == AUTHORED_HINT
    assert after_card["futureHint"] == after_card["detail"]["futureHint"] == AUTHORED_HINT
    _record_cards("indivisible_authored", before_card, after_card, AUTHORED_HINT)
    _record_proof({
        "case": "indivisible_authored",
        "raw_len": len(INDIVISIBLE_HINT),
        "raw_indivisible": True,
        "used_authored_hint": after_card["futureHint"] == AUTHORED_HINT,
        "face_detail_match_before": before_card["futureHint"] == before_card["detail"]["futureHint"],
        "face_detail_match_after": after_card["futureHint"] == after_card["detail"]["futureHint"],
        "preserved_after_refresh": before_card["futureHint"] == after_card["futureHint"],
        "save_http": 200,
    })


def test_npc_payoff_indivisible_falls_back_to_rule_grounded_hint(tmp_path, monkeypatch):
    assert len(INDIVISIBLE_HINT) > 240 and english_card_text(INDIVISIBLE_HINT, "futureHint") == ""
    pack = _english_pack()
    state = fresh_state(pack, seed=104)
    registry = Registry(pack, state)
    row, before_card, after_card = _run_save_and_refresh(
        tmp_path, monkeypatch, pack, state, registry,
        tool_id="improv_social", raw_hint=INDIVISIBLE_HINT, scenario="indivisible_rule_grounded",
    )
    grounded = row.get("futureHint")
    assert isinstance(grounded, str) and bool(grounded.strip()) and len(grounded) <= 240
    assert grounded != INDIVISIBLE_HINT and grounded != AUTHORED_HINT
    assert before_card["futureHint"] == before_card["detail"]["futureHint"] == grounded
    assert after_card["futureHint"] == after_card["detail"]["futureHint"] == grounded
    _record_cards("indivisible_rule_grounded", before_card, after_card, grounded)
    _record_proof({
        "case": "indivisible_rule_grounded",
        "raw_len": len(INDIVISIBLE_HINT),
        "raw_indivisible": True,
        "grounded_non_empty": True,
        "grounded_len": len(grounded),
        "face_detail_match_before": before_card["futureHint"] == before_card["detail"]["futureHint"],
        "face_detail_match_after": after_card["futureHint"] == after_card["detail"]["futureHint"],
        "preserved_after_refresh": before_card["futureHint"] == after_card["futureHint"],
        "save_http": 200,
    })


def test_npc_payoff_indivisible_omits_hint_when_unavailable(tmp_path, monkeypatch):
    assert len(INDIVISIBLE_HINT) > 240 and english_card_text(INDIVISIBLE_HINT, "futureHint") == ""
    pack = _english_pack()
    for other in pack["manifest"]["tools"]:
        mr = other.get("minRelationship")
        if isinstance(mr, dict) and mr.get("npcId") == NPC_ID:
            other.pop("minRelationship", None)
        if other.get("relationshipBonuses"):
            other["relationshipBonuses"] = [
                rb for rb in other["relationshipBonuses"] if rb.get("npcId") != NPC_ID
            ]
    state = fresh_state(pack, seed=105)
    registry = Registry(pack, state)
    row, before_card, after_card = _run_save_and_refresh(
        tmp_path, monkeypatch, pack, state, registry,
        tool_id="improv_social", raw_hint=INDIVISIBLE_HINT, scenario="indivisible_omit",
    )
    assert not row.get("futureHint")
    assert not before_card.get("futureHint") and not before_card["detail"].get("futureHint")
    assert not after_card.get("futureHint") and not after_card["detail"].get("futureHint")
    _record_cards("indivisible_omit", before_card, after_card, None)
    _record_proof({
        "case": "indivisible_omit",
        "raw_len": len(INDIVISIBLE_HINT),
        "raw_indivisible": True,
        "omitted_before": not before_card.get("futureHint") and not before_card["detail"].get("futureHint"),
        "omitted_after": not after_card.get("futureHint") and not after_card["detail"].get("futureHint"),
        "save_http": 200,
    })


def test_npc_payoff_fault_injection_preserves_cards_and_recovers(tmp_path, monkeypatch):
    pack = _english_pack()
    state = fresh_state(pack, seed=106)
    registry = Registry(pack, state)

    async def failing_model(instruction, context, schema):
        raise RuntimeError("injected_live_npc_timeout")

    failed_rows = asyncio.run(generate_live_causal_actions(
        state, registry, NPC_ID, just_executed={}, recent_dialogue=[], call_model=failing_model,
    ))
    assert failed_rows == []

    async def recovered_model(instruction, context, schema):
        return {"actions": [{
            "toolId": "improv_social",
            "riskTier": "steady",
            "intentTone": "friendly",
            "dcOffset": 0,
            "shortTitle": "Inspect Records",
            "displayText": ACTION,
            "futureHint": LONG_HINT,
        }]}

    recovered_rows = asyncio.run(generate_live_causal_actions(
        state, registry, NPC_ID, just_executed={}, recent_dialogue=[], call_model=recovered_model,
    ))
    assert len(recovered_rows) == 1 and recovered_rows[0]["futureHint"] == PAYOFF
    merge_dynamic(state, registry, NPC_ID, recovered_rows)
    tool_runtime.refresh_ambient_proposals(state, registry)
    card = next(row for row in state["v3NpcActionProposals"][NPC_ID] if row.get("dynamicId"))
    assert card["futureHint"] == card["detail"]["futureHint"] == PAYOFF

    orig_pack_data = main.pack_data
    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(
        main,
        "pack_data",
        lambda pid=None, *args, **kwargs: deepcopy(pack) if pid == pack["packId"] else orig_pack_data(pid, *args, **kwargs),
    )
    app = main.create_app(f"sqlite:///{(tmp_path / 'fault.db').as_posix()}")
    guest = str(uuid4())
    with app.state.sessions.begin() as session:
        write(session, SaveOwner(guest_key=guest), pack["packId"],
              {"state": state, "journal": main.empty_journal(), "paused": None})
    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        missing = client.get("/api/game/save", params={"packId": "mtw_nonexistent_pack"})
        assert missing.status_code == 404
        ok = client.get("/api/game/save", params={"packId": pack["packId"]})
        assert ok.status_code == 200
        saved_card = next(row for row in ok.json()["state"]["v3NpcActionProposals"][NPC_ID] if row.get("dynamicId"))
        assert saved_card["futureHint"] == saved_card["detail"]["futureHint"] == PAYOFF

    _record_proof({
        "case": "fault_injection_and_recovery",
        "model_fault_returned_empty": True,
        "recovered_after_model_fault": True,
        "invalid_pack_status": missing.status_code,
        "recovered_save_status": ok.status_code,
    })
"""


NPC_PAYOFF_REFRESH_FRONTEND_TEST = r"""// MTW isolated npc-payoff-refresh card face, drawer, detail panel, and refresh parity verification.
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import english from '../../../../messages/en.json'
import rawPack from '../../../fixtures/content/greystone.pack.json'
import { createContentRegistry, createInitialFreeRoamState, createPlayerFromProfession } from '@/free-roam'
import type { CompiledContentPack, ContentAction, ToolProposalOption } from '@/free-roam/types'
import { actionDisplayCopy } from '@/free-roam/ui/extensions/conversation/english-proposal-copy'
import { ConversationActionCards } from '@/free-roam/ui/extensions/conversation/ConversationActionCards'
import { NpcActionColumn } from '@/free-roam/ui/extensions/conversation/NpcActionColumn'
import { resolveHudTheme } from '@/free-roam/ui/hud-themes'

type ScenarioRecord = {
  before: ToolProposalOption
  after: ToolProposalOption
  expected: string | null
}

const cardsPath = resolve(__dirname, '../../../../../npc-payoff-refresh-cards.json')
const scenarios: Record<string, ScenarioRecord> = JSON.parse(readFileSync(cardsPath, 'utf8'))

function buildFixture() {
  const pack = structuredClone(rawPack) as unknown as CompiledContentPack
  pack.manifest.language = 'en'
  const registry = createContentRegistry(pack)
  const state = createInitialFreeRoamState(registry, createPlayerFromProfession(registry, 'profession_scout'), 7)
  const npc = registry.all('npc')[0]
  return { registry, state, npc }
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('mtw npc-payoff-refresh card face and detail parity', () => {
  const names = [
    'exact_240',
    'over_240_payoff',
    'indivisible_authored',
    'indivisible_rule_grounded',
    'indivisible_omit',
  ] as const

  for (const name of names) {
    it(`renders consistent card face, drawer, and detail hint before and after refresh (${name})`, () => {
      const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
      const record = scenarios[name]
      expect(record).toBeDefined()
      const { registry, state, npc } = buildFixture()

      for (const phase of ['before', 'after'] as const) {
        cleanup()
        const card = record[phase]
        const resolved = actionDisplayCopy(card, card, 'en', [])
        if (record.expected === null) {
          expect(card.futureHint ?? null).toBeNull()
          expect(card.detail?.futureHint ?? null).toBeNull()
          expect(resolved.futureHint ?? null).toBeNull()
        } else {
          expect(card.futureHint).toBe(record.expected)
          expect(card.detail?.futureHint).toBe(record.expected)
          expect(resolved.futureHint).toBe(record.expected)
        }

        // 1. Verify NPC card face and expanded drawer via NpcActionColumn.
        render(
          <NextIntlClientProvider locale="en" timeZone="UTC" messages={english}>
            <NpcActionColumn
              entity={npc}
              registry={registry}
              state={state}
              hudTheme={resolveHudTheme('obsidian_gold')}
              busy={false}
              reducedMotion
              relationshipScore={0}
              questCuePhase="idle"
              questSweep={0}
              activeSides={[]}
              matchingEncounter={null}
              handoffChoices={[]}
              npcQuests={[]}
              npcDeliveries={[]}
              offeredCommissions={[]}
              trackedQuests={[]}
              questPreview={null}
              onSelectQuestPreview={vi.fn()}
              onPerformCommission={vi.fn()}
              onExecuteHandoff={vi.fn()}
              onExecuteProposal={vi.fn()}
              proposals={[card]}
              lockedActions={[{ toolId: 'mtw_locked_placeholder', shortTitle: 'Locked', unlockHint: 'Locked', costLabel: '', payoffLabel: '' }]}
            />
          </NextIntlClientProvider>,
        )
        expect(screen.getByTestId('conversation-option-0')).toBeTruthy()
        fireEvent.click(screen.getByTestId('npc-actions-expand-all'))
        const drawerCard = screen.getByTestId('npc-drawer-action-0')
        expect(drawerCard).toBeTruthy()
        if (record.expected === null) {
          expect(drawerCard.textContent).not.toContain('Aftermath')
        } else {
          expect(drawerCard.textContent).toContain(resolved.title)
        }

        // 2. Verify conversation card face and detail panel parity via ConversationActionCards.
        cleanup()
        const choiceAction = {
          id: 'action_tool_proposal',
          label: card.displayText,
          target_id: npc.id,
        } as unknown as ContentAction
        render(
          <NextIntlClientProvider locale="en" timeZone="UTC" messages={english}>
            <ConversationActionCards
              choices={[{
                action: choiceAction,
                text: card.displayText,
                option: { id: `opt-${name}-${phase}`, label: card.displayText, toolProposal: card },
              }]}
              state={state}
              registry={registry}
              targetId={npc.id}
              onChoose={vi.fn()}
              busy={false}
            />
          </NextIntlClientProvider>,
        )

        const option = screen.getByTestId('conversation-option-0')
        expect(option.textContent).toContain(resolved.title)
        fireEvent.pointerMove(option, { pointerType: 'mouse', buttons: 0, clientX: 50, clientY: 80 })
        const panel = screen.getByTestId('tool-proposal-detail-panel')
        const aftermathBox = panel.querySelector('.border-l-2')
        if (record.expected === null) {
          expect(aftermathBox).toBeNull()
        } else {
          expect(aftermathBox).not.toBeNull()
          expect(aftermathBox?.textContent).toContain(record.expected)
          expect(panel.textContent).toContain(record.expected)
        }
      }

      expect(consoleError).not.toHaveBeenCalled()
    })
  }
})
"""


def run_npc_payoff_refresh_frontend(frontend, env):
    test_path = frontend / "tests/unit/free-roam/ui/npc-payoff-refresh.mtw-isolated.test.tsx"
    with test_path.open("x", encoding="utf8") as stream:
        stream.write(NPC_PAYOFF_REFRESH_FRONTEND_TEST)
    files = [
        "tests/unit/free-roam/ui/english-proposal-copy.test.ts",
        test_path.relative_to(frontend).as_posix(),
    ]
    report = frontend.parent / "npc-payoff-refresh-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= 10, "incomplete npc-payoff-refresh frontend evidence")
    return dict(
        frontend_vitest=count,
        card_detail_parity=True,
        scenarios_rendered=5,
        console_errors=[],
    )


def _validate_npc_payoff_refresh_proof(proof_path):
    require(proof_path.is_file(), "missing npc-payoff-refresh proof")
    rows = [json.loads(line) for line in proof_path.read_text(encoding="utf8").splitlines() if line.strip()]
    by_case = {row.get("case"): row for row in rows if isinstance(row, dict)}
    expected_keys = {
        "exact_240",
        "over_240_payoff",
        "indivisible_authored",
        "indivisible_rule_grounded",
        "indivisible_omit",
        "fault_injection_and_recovery",
    }
    require(set(by_case) == expected_keys, "incomplete npc-payoff-refresh proof sections")
    e240 = by_case["exact_240"]
    over = by_case["over_240_payoff"]
    auth = by_case["indivisible_authored"]
    rule = by_case["indivisible_rule_grounded"]
    omit = by_case["indivisible_omit"]
    flt = by_case["fault_injection_and_recovery"]
    require(
        e240.get("raw_len") == 240 and e240.get("approved_len") == 240
        and e240.get("retained_verbatim") is True
        and e240.get("face_detail_match_before") is True
        and e240.get("face_detail_match_after") is True
        and e240.get("preserved_after_refresh") is True
        and e240.get("save_http") == 200
        and (over.get("raw_len") or 0) > 240 and 0 < (over.get("approved_len") or 0) <= 240
        and over.get("extracted_payoff") is True
        and over.get("face_detail_match_before") is True
        and over.get("face_detail_match_after") is True
        and over.get("preserved_after_refresh") is True
        and over.get("save_http") == 200
        and auth.get("raw_indivisible") is True
        and auth.get("used_authored_hint") is True
        and auth.get("face_detail_match_before") is True
        and auth.get("face_detail_match_after") is True
        and auth.get("preserved_after_refresh") is True
        and auth.get("save_http") == 200
        and rule.get("raw_indivisible") is True
        and rule.get("grounded_non_empty") is True
        and 0 < (rule.get("grounded_len") or 0) <= 240
        and rule.get("face_detail_match_before") is True
        and rule.get("face_detail_match_after") is True
        and rule.get("preserved_after_refresh") is True
        and rule.get("save_http") == 200
        and omit.get("raw_indivisible") is True
        and omit.get("omitted_before") is True
        and omit.get("omitted_after") is True
        and omit.get("save_http") == 200
        and flt.get("model_fault_returned_empty") is True
        and flt.get("recovered_after_model_fault") is True
        and flt.get("invalid_pack_status") == 404
        and flt.get("recovered_save_status") == 200,
        "incomplete npc-payoff-refresh route verification proof",
    )
    return {k: {fk: fv for fk, fv in v.items() if fk != "case"} for k, v in by_case.items()}


MAP_FARE_EN_BACKEND = r"""# MTW isolated map-fare-en verification. Disposable SQLite and synthetic English map fixture only.
from copy import deepcopy
import json
import os
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

import app.main as main
from app.rules import Registry, available_actions, fresh_state
from app.storage import SaveOwner, write

PACK_ID = "mtw_synthetic_map_fare_en"
START_ROOM = "room_greystone_square"
FREE_ROOM = "room_duskbell_inn"
PAID_ROOM = "room_north_quarry"
LOCKED_ROOM = "room_watchbell_tower"
FREE_TRAVEL = "travel_square_to_inn"
PAID_TRAVEL = "travel_square_to_quarry"
LOCKED_TRAVEL = "travel_square_to_tower"
LOCKED_REASON = "The harbor gate is sealed until you obtain a customs pass."


def _record_proof(entry):
    path = Path(os.environ["MTW_MAP_FARE_EN_PROOF"])
    with path.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _synthetic_english_map_pack():
    base = Path(__file__).resolve().parent / "fixtures/content/greystone.pack.json"
    pack = json.loads(base.read_text(encoding="utf8"))
    pack["packId"] = PACK_ID
    pack["manifest"]["pack_id"] = PACK_ID
    pack["manifest"]["language"] = "en"
    pack["manifest"]["start_room_id"] = START_ROOM
    pack["manifest"].setdefault("presentation", {})["region_label"] = "Harbor District"
    pack["manifest"]["presentation"]["campaign_title"] = "MTW Synthetic English Map Fare"
    pack["manifest"]["presentation"]["time_slot_labels"] = {
        slot: slot.title() for slot in pack["manifest"].get("time_slots", [])
    }

    room_names = {
        START_ROOM: ("Harbor Square", "The central square facing the free pier, ferry dock, and sealed vault."),
        FREE_ROOM: ("Free Pier", "An open wooden pier reachable on foot with no fare."),
        PAID_ROOM: ("Ferry Dock", "A harbor crossing requiring a 5 coins ferry fare."),
        LOCKED_ROOM: ("Sealed Vault", "A restricted customs vault behind an iron gate."),
        "room_echo_ravine": ("Outer Reef", "Rocky shoreline beyond the harbor."),
    }
    free_action_id = paid_action_id = locked_action_id = None

    for entity in pack["entities"]:
        kind = entity.get("kind")
        eid = entity.get("id")
        if kind == "world":
            entity["name"] = "Harbor District"
            entity["currencies"] = {"coins": {"name": "coins"}}
        elif kind == "room" and eid in room_names:
            entity["name"], entity["description"] = room_names[eid]
        elif kind == "travel" and eid == FREE_TRAVEL:
            entity["name"] = "Walk to Free Pier"
            action = entity["actions"][0]
            free_action_id = action["id"]
            action["label"] = "Walk to Free Pier"
            action["conditions"] = []
            action["effects"] = [{
                "type": "room",
                "target": FREE_ROOM,
                "operation": "move",
                "reason": "Walk down to the free pier.",
                "source_id": free_action_id,
            }]
        elif kind == "travel" and eid == PAID_TRAVEL:
            entity["name"] = "Board Ferry to Ferry Dock"
            action = entity["actions"][0]
            paid_action_id = action["id"]
            action["label"] = "Board Ferry to Ferry Dock"
            action["conditions"] = [{
                "type": "currency",
                "target": "coins",
                "operator": "gte",
                "value": 5,
            }]
            action["effects"] = [
                {
                    "type": "room",
                    "target": PAID_ROOM,
                    "operation": "move",
                    "reason": "Cross the harbor to Ferry Dock.",
                    "source_id": paid_action_id,
                },
            ]
            action["feedback"] = {
                "success": "You pay 5 coins and cross to Ferry Dock.",
                "failure": "You need 5 coins to board the ferry.",
                "next": "Check your coin pouch at Harbor Square.",
            }
        elif kind == "travel" and eid == LOCKED_TRAVEL:
            entity["name"] = "Enter Sealed Vault"
            action = entity["actions"][0]
            locked_action_id = action["id"]
            action["label"] = "Enter Sealed Vault"
            action["conditions"] = [{
                "type": "inventory_item",
                "target": "item_mtw_customs_pass",
                "operator": "gte",
                "value": 1,
            }]
            action["feedback"] = {
                "success": "You unlock the iron gate and step into Sealed Vault.",
                "failure": LOCKED_REASON,
                "next": "Obtain a customs pass before approaching the vault.",
            }

    pack["entities"].append({
        "kind": "item",
        "id": "item_mtw_customs_pass",
        "name": "Customs Pass",
        "description": "Authorizes entry into Sealed Vault.",
        "inventory_mode": "stack",
    })

    assert free_action_id and paid_action_id and locked_action_id
    return pack, {
        "free": free_action_id,
        "paid": paid_action_id,
        "locked": locked_action_id,
    }


def _make_state(pack, *, coins):
    state = fresh_state(pack, seed=20261231)
    state["currentRoomId"] = START_ROOM
    state["visitedRooms"] = [START_ROOM, FREE_ROOM, PAID_ROOM]
    state["currency"] = {"coins": coins}
    state["flags"]["harbor_pass_granted"] = False
    return state


def _move_input(pack, state, action_id):
    event = (Registry(pack, state).actions[action_id].get("verb_template") or {}).get("event") or {}
    assert event.get("kind") == "move" and event.get("routes"), f"missing move route for {action_id}"
    return {
        "operation": {
            "version": 1,
            "phase": "finish",
            "event": {
                "kind": "move",
                "version": 1,
                "revision": state["revision"],
                "route_id": event["routes"][0]["id"],
            },
        }
    }


def _setup_app(tmp_path, monkeypatch, pack, state, db_name):
    orig_pack_data = main.pack_data
    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(
        main,
        "pack_data",
        lambda pid=None, *args, **kwargs: deepcopy(pack) if pid == PACK_ID else orig_pack_data(pid, *args, **kwargs),
    )
    app = main.create_app(f"sqlite:///{(tmp_path / db_name).as_posix()}")
    guest = str(uuid4())
    owner = SaveOwner(guest_key=guest)
    with app.state.sessions.begin() as session:
        write(session, owner, PACK_ID, {"state": deepcopy(state), "journal": main.empty_journal(), "paused": None})
    return app, guest, owner


def test_map_fare_en_free_and_paid_routes_bootstrap_and_settlement(tmp_path, monkeypatch):
    pack, aids = _synthetic_english_map_pack()
    rich_state = _make_state(pack, coins=12)
    low_state = _make_state(pack, coins=2)

    free_av = next(row for row in available_actions(rich_state, pack, FREE_TRAVEL) if row["id"] == aids["free"])
    paid_av = next(row for row in available_actions(rich_state, pack, PAID_TRAVEL) if row["id"] == aids["paid"])
    locked_av = next(row for row in available_actions(rich_state, pack, LOCKED_TRAVEL) if row["id"] == aids["locked"])
    assert free_av["available"] is True
    assert paid_av["available"] is True
    assert locked_av["available"] is False

    app, guest, owner = _setup_app(tmp_path, monkeypatch, pack, rich_state, "free_paid.db")
    headers = {"X-Guest-Key": guest, "X-Doki-State-Mode": "full", "Accept-Language": "en"}
    with TestClient(app, headers=headers) as client:
        save_resp = client.get("/api/game/save", params={"packId": PACK_ID})
        assert save_resp.status_code == 200, save_resp.text
        projected_rich = save_resp.json()["state"]

        # Execute free route first: room changes, coins unchanged.
        free_resp = client.post("/api/game/action", params={"packId": PACK_ID}, json={
            "actionId": aids["free"],
            "targetId": FREE_TRAVEL,
            "clientStateVersion": projected_rich["revision"],
            "idempotencyKey": "mtw-map-fare-free-1",
            "input": _move_input(pack, projected_rich, aids["free"]),
        })
        assert free_resp.status_code == 200, free_resp.text
        assert free_resp.json()["resolution"]["ok"] is True
        after_free = free_resp.json()["state"]
        assert after_free["currentRoomId"] == FREE_ROOM
        assert after_free["currency"]["coins"] == 12

        # Reset to rich_state at Harbor Square and execute paid route: gate passes and room moves.
        with app.state.sessions.begin() as session:
            write(session, owner, PACK_ID, {"state": deepcopy(rich_state), "journal": main.empty_journal(), "paused": None})
        paid_resp = client.post("/api/game/action", params={"packId": PACK_ID}, json={
            "actionId": aids["paid"],
            "targetId": PAID_TRAVEL,
            "clientStateVersion": rich_state["revision"],
            "idempotencyKey": "mtw-map-fare-paid-1",
            "input": _move_input(pack, rich_state, aids["paid"]),
        })
        assert paid_resp.status_code == 200, paid_resp.text
        assert paid_resp.json()["resolution"]["ok"] is True
        after_paid = paid_resp.json()["state"]
        assert after_paid["currentRoomId"] == PAID_ROOM

        persisted_resp = client.get("/api/game/save", params={"packId": PACK_ID})
        assert persisted_resp.status_code == 200, persisted_resp.text
        assert persisted_resp.json()["state"]["currentRoomId"] == PAID_ROOM

        # Capture real backend-served low-funds state for frontend verification.
        with app.state.sessions.begin() as session:
            write(session, owner, PACK_ID, {"state": deepcopy(low_state), "journal": main.empty_journal(), "paused": None})
        low_resp = client.get("/api/game/save", params={"packId": PACK_ID})
        assert low_resp.status_code == 200, low_resp.text
        projected_low = low_resp.json()["state"]

    fixture_path = Path(os.environ["MTW_MAP_FARE_EN_FIXTURE"])
    fixture_path.write_text(json.dumps({
        "pack": pack,
        "richState": projected_rich,
        "lowFundsState": projected_low,
        "ids": {
            "startRoom": START_ROOM,
            "freeRoom": FREE_ROOM,
            "paidRoom": PAID_ROOM,
            "lockedRoom": LOCKED_ROOM,
            "freeTravel": FREE_TRAVEL,
            "paidTravel": PAID_TRAVEL,
            "lockedTravel": LOCKED_TRAVEL,
            "lockedReason": LOCKED_REASON,
            "expectedFare": "5 coins",
        },
    }, ensure_ascii=False), encoding="utf8")

    _record_proof({
        "case": "free_and_paid_routes",
        "save_http": save_resp.status_code,
        "free_available": True,
        "free_room_moved": True,
        "free_coins_unchanged": True,
        "paid_available": True,
        "paid_room_moved": True,
        "paid_fare_amount": 5,
        "paid_currency_name": "coins",
        "persisted_http": persisted_resp.status_code,
    })


def test_map_fare_en_locked_route_rejected_without_state_mutation(tmp_path, monkeypatch):
    pack, aids = _synthetic_english_map_pack()
    rich_state = _make_state(pack, coins=12)
    app, guest, _owner = _setup_app(tmp_path, monkeypatch, pack, rich_state, "locked.db")
    headers = {"X-Guest-Key": guest, "X-Doki-State-Mode": "full", "Accept-Language": "en"}
    with TestClient(app, headers=headers) as client:
        resp = client.post("/api/game/action", params={"packId": PACK_ID}, json={
            "actionId": aids["locked"],
            "targetId": LOCKED_TRAVEL,
            "clientStateVersion": rich_state["revision"],
            "idempotencyKey": "mtw-map-fare-locked-1",
            "input": _move_input(pack, rich_state, aids["locked"]),
        })
        assert resp.status_code == 200, resp.text
        resolution = resp.json()["resolution"]
        assert resolution["ok"] is False
        assert bool(resolution.get("lockedReasons"))
        after = client.get("/api/game/save", params={"packId": PACK_ID})
        assert after.status_code == 200, after.text
        saved = after.json()["state"]
        assert saved["currentRoomId"] == START_ROOM
        assert saved["currency"]["coins"] == 12

    _record_proof({
        "case": "locked_route_rejected",
        "action_http": resp.status_code,
        "resolution_ok": False,
        "has_locked_reasons": True,
        "state_unchanged": True,
        "save_http": after.status_code,
    })


def test_map_fare_en_insufficient_currency_rejected_and_recovers(tmp_path, monkeypatch):
    pack, aids = _synthetic_english_map_pack()
    low_state = _make_state(pack, coins=2)
    low_av = next(row for row in available_actions(low_state, pack, PAID_TRAVEL) if row["id"] == aids["paid"])
    assert low_av["available"] is False
    assert any("coins" in reason.lower() for reason in low_av.get("lockedReasons", []))

    app, guest, owner = _setup_app(tmp_path, monkeypatch, pack, low_state, "low_funds.db")
    headers = {"X-Guest-Key": guest, "X-Doki-State-Mode": "full", "Accept-Language": "en"}
    with TestClient(app, headers=headers) as client:
        rejected = client.post("/api/game/action", params={"packId": PACK_ID}, json={
            "actionId": aids["paid"],
            "targetId": PAID_TRAVEL,
            "clientStateVersion": low_state["revision"],
            "idempotencyKey": "mtw-map-fare-low-1",
            "input": _move_input(pack, low_state, aids["paid"]),
        })
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["resolution"]["ok"] is False
        still_low = client.get("/api/game/save", params={"packId": PACK_ID}).json()["state"]
        assert still_low["currentRoomId"] == START_ROOM
        assert still_low["currency"]["coins"] == 2

        funded_state = _make_state(pack, coins=12)
        with app.state.sessions.begin() as session:
            write(session, owner, PACK_ID, {"state": deepcopy(funded_state), "journal": main.empty_journal(), "paused": None})
        recovered = client.post("/api/game/action", params={"packId": PACK_ID}, json={
            "actionId": aids["paid"],
            "targetId": PAID_TRAVEL,
            "clientStateVersion": funded_state["revision"],
            "idempotencyKey": "mtw-map-fare-funded-1",
            "input": _move_input(pack, funded_state, aids["paid"]),
        })
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["resolution"]["ok"] is True
        assert recovered.json()["state"]["currentRoomId"] == PAID_ROOM

    _record_proof({
        "case": "insufficient_currency_and_recovery",
        "rejected_when_low": True,
        "coins_unchanged_on_reject": True,
        "recovered_when_funded": True,
        "recovered_room": PAID_ROOM,
    })


def test_map_fare_en_invalid_pack_404_and_save_recovery(tmp_path, monkeypatch):
    pack, _aids = _synthetic_english_map_pack()
    rich_state = _make_state(pack, coins=12)
    app, guest, _owner = _setup_app(tmp_path, monkeypatch, pack, rich_state, "fault.db")
    headers = {"X-Guest-Key": guest, "X-Doki-State-Mode": "full", "Accept-Language": "en"}
    with TestClient(app, headers=headers) as client:
        missing = client.get("/api/game/save", params={"packId": "mtw_missing_pack_404"})
        assert missing.status_code == 404
        ok = client.get("/api/game/save", params={"packId": PACK_ID})
        assert ok.status_code == 200, ok.text
        assert ok.json()["state"]["currentRoomId"] == START_ROOM
        assert ok.json()["state"]["currency"]["coins"] == 12

    _record_proof({
        "case": "fault_injection_and_recovery",
        "invalid_pack_status": missing.status_code,
        "recovered_save_status": ok.status_code,
        "state_intact": True,
    })
"""


MAP_FARE_EN_FRONTEND_TEST = r"""// MTW isolated map-fare-en MapDrawer / JourneyMap English fare & locked-route verification.
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import en from '../../../../messages/en.json'
import { createContentRegistry } from '@/free-roam'
import type { CompiledContentPack, FreeRoamStateV5 } from '@/free-roam/types'
import { MapDrawer } from '@/free-roam/ui/extensions/scene/MapDrawer'
import { gameMapView } from '@/free-roam/ui/extensions/scene/game-map-view'

type FixturePayload = {
  pack: CompiledContentPack
  richState: FreeRoamStateV5
  lowFundsState: FreeRoamStateV5
  ids: {
    startRoom: string
    freeRoom: string
    paidRoom: string
    lockedRoom: string
    freeTravel: string
    paidTravel: string
    lockedTravel: string
    lockedReason: string
    expectedFare: string
  }
}

const fixturePath = resolve(__dirname, '../../../../../map-fare-en-fixture.json')
const fixture: FixturePayload = JSON.parse(readFileSync(fixturePath, 'utf8'))
const scrollToDescriptor = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollTo')

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  Object.defineProperty(HTMLElement.prototype, 'scrollTo', { configurable: true, value: vi.fn() })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  if (scrollToDescriptor) Object.defineProperty(HTMLElement.prototype, 'scrollTo', scrollToDescriptor)
  else Reflect.deleteProperty(HTMLElement.prototype, 'scrollTo')
})

function readFareValue() {
  const details = within(screen.getByTestId('map-place-details'))
  const label = details.getByText(en.systemPanels.map.fee, { selector: 'dt' })
  return label.nextElementSibling?.textContent ?? ''
}

describe('mtw map-fare-en English map drawer fare and locked routes', () => {
  it('renders Free for reachable free route, 5 coins without duplicate Fare: prefix for paid route, and lock reason for locked route', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const registry = createContentRegistry(structuredClone(fixture.pack))
    const mapView = gameMapView(fixture.richState, registry)
    const paidNode = mapView.graph.nodes.find(node => node.id === fixture.ids.paidRoom)
    expect(paidNode?.route?.available).toBe(true)
    expect(paidNode?.route?.fare).toEqual({ amount: 5, name: 'coins' })

    const onPerform = vi.fn()
    render(
      <NextIntlClientProvider locale="en" timeZone="UTC" messages={en}>
        <MapDrawer state={fixture.richState} registry={registry} onOpenCard={vi.fn()} onPerform={onPerform} />
      </NextIntlClientProvider>,
    )

    // 1. Reachable free destination: Fare value is strictly "Free" with no "Fare:" prefix.
    fireEvent.click(screen.getByRole('button', { name: 'View Free Pier' }))
    const freeFare = readFareValue()
    expect(freeFare).toBe('Free')
    expect(freeFare).not.toContain('Fare:')
    const freeTravelBtn = screen.getByRole('button', { name: 'Travel to Free Pier' })
    expect(freeTravelBtn).toBeEnabled()

    // 2. Reachable paid destination: Fare value is strictly "5 coins" with no "Fare:" prefix.
    fireEvent.click(screen.getByRole('button', { name: 'View Ferry Dock' }))
    const paidFare = readFareValue()
    expect(paidFare).toBe(fixture.ids.expectedFare)
    expect(paidFare).not.toContain('Fare:')
    const paidTravelBtn = screen.getByRole('button', { name: 'Travel to Ferry Dock' })
    expect(paidTravelBtn).toBeEnabled()

    // 3. Restricted unreachable destination: Fare value is "—", travel disabled, and authored lock reason visible.
    fireEvent.click(screen.getByRole('button', { name: 'View Sealed Vault' }))
    const lockedFare = readFareValue()
    expect(lockedFare).toBe('—')
    expect(lockedFare).not.toContain('Fare:')
    const lockedTravelBtn = screen.getByRole('button', { name: 'Travel to Sealed Vault' })
    expect(lockedTravelBtn).toBeDisabled()
    expect(screen.getByTestId('map-place-details')).toHaveTextContent(fixture.ids.lockedReason)

    // Selecting locations never triggers travel automatically; clicking Travel on paid route invokes onPerform once.
    expect(onPerform).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'View Ferry Dock' }))
    fireEvent.click(screen.getByRole('button', { name: 'Travel to Ferry Dock' }))
    expect(onPerform).toHaveBeenCalledTimes(1)
    expect(consoleError).not.toHaveBeenCalled()
  })

  it('shows unavailable fare, disabled travel button, and clear lock explanation when coins are insufficient', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const registry = createContentRegistry(structuredClone(fixture.pack))
    const onPerform = vi.fn()
    render(
      <NextIntlClientProvider locale="en" timeZone="UTC" messages={en}>
        <MapDrawer state={fixture.lowFundsState} registry={registry} onOpenCard={vi.fn()} onPerform={onPerform} />
      </NextIntlClientProvider>,
    )

    fireEvent.click(screen.getByRole('button', { name: 'View Ferry Dock' }))
    const lowFare = readFareValue()
    expect(lowFare).toBe('—')
    expect(lowFare).not.toContain('Fare:')
    const travelBtn = screen.getByRole('button', { name: 'Travel to Ferry Dock' })
    expect(travelBtn).toBeDisabled()
    expect(screen.getByTestId('map-place-details').textContent?.toLowerCase()).toContain('coins')
    expect(onPerform).not.toHaveBeenCalled()
    expect(consoleError).not.toHaveBeenCalled()
  })
})
"""


def run_map_fare_en_frontend(frontend, env):
    test_path = frontend / "tests/unit/free-roam/ui/map-fare-en.mtw-isolated.test.tsx"
    with test_path.open("x", encoding="utf8") as stream:
        stream.write(MAP_FARE_EN_FRONTEND_TEST)
    files = [
        "tests/unit/free-roam/ui/map-travel.test.tsx",
        test_path.relative_to(frontend).as_posix(),
    ]
    report = frontend.parent / "map-fare-en-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= 10, "incomplete map-fare-en frontend evidence")
    return dict(
        frontend_vitest=count,
        fare_labels_verified=True,
        no_duplicate_fare_prefix=True,
        locked_route_verified=True,
        console_errors=[],
    )


def _validate_map_fare_en_proof(proof_path):
    require(proof_path.is_file(), "missing map-fare-en proof")
    rows = [json.loads(line) for line in proof_path.read_text(encoding="utf8").splitlines() if line.strip()]
    by_case = {row.get("case"): row for row in rows if isinstance(row, dict)}
    expected_keys = {
        "free_and_paid_routes",
        "locked_route_rejected",
        "insufficient_currency_and_recovery",
        "fault_injection_and_recovery",
    }
    require(set(by_case) == expected_keys, "incomplete map-fare-en proof sections")
    fp = by_case["free_and_paid_routes"]
    lk = by_case["locked_route_rejected"]
    ic = by_case["insufficient_currency_and_recovery"]
    fl = by_case["fault_injection_and_recovery"]
    require(
        fp.get("save_http") == 200
        and fp.get("free_available") is True
        and fp.get("free_room_moved") is True
        and fp.get("free_coins_unchanged") is True
        and fp.get("paid_available") is True
        and fp.get("paid_room_moved") is True
        and fp.get("paid_fare_amount") == 5
        and fp.get("paid_currency_name") == "coins"
        and fp.get("persisted_http") == 200
        and lk.get("action_http") == 200
        and lk.get("resolution_ok") is False
        and lk.get("has_locked_reasons") is True
        and lk.get("state_unchanged") is True
        and lk.get("save_http") == 200
        and ic.get("rejected_when_low") is True
        and ic.get("coins_unchanged_on_reject") is True
        and ic.get("recovered_when_funded") is True
        and bool(ic.get("recovered_room"))
        and fl.get("invalid_pack_status") == 404
        and fl.get("recovered_save_status") == 200
        and fl.get("state_intact") is True,
        "incomplete map-fare-en route verification proof",
    )
    return {k: {fk: fv for fk, fv in v.items() if fk != "case"} for k, v in by_case.items()}


HISTORICAL_REVIEW_TEST = r"""
from copy import deepcopy
import json
from app import reviewed_pack_tools as reviewed
from tests.test_reviewed_pack_tools import reads, pack, release, write_release


def _historical_fixture(tmp_path):
    spec = release('mtw_qa_history')
    spec['visualPlan'] = {'npcId': 'npc_qa', 'states': [{'id': 'reviewed_reward', 'label': 'Reviewed reward', 'flag': 'earned'}], 'transitions': [{'id': 'reviewed_video', 'title': 'Reviewed video', 'flag': 'earned'}]}
    write_release(tmp_path, 'mtw_qa_history', spec)
    source = pack('mtw_qa_history')
    source.update(contentVersion='v1', contentHash='old')
    source['entities'] = [{'kind': 'world', 'id': 'world'}, {'kind': 'npc', 'id': 'npc_qa', 'portrait': '/assets/qa.webp', 'panorama_idle_video': '/assets/qa.mp4'}]
    return source


def test_mtw_historical_reviewed_tools_and_rewards(tmp_path, reads):
    source = _historical_fixture(tmp_path)
    original = deepcopy(source)
    projected = reviewed.project(source)
    reviewed.attach_reviewed_visuals(projected, {'/assets/qa.webp': {}, '/assets/qa.mp4': {}})
    assert projected['manifest']['tools'][0]['id'] == 'added'
    media = next(e for e in projected['entities'] if e['kind'] == 'world')['campaign_media']
    assert media['npc_visual_states'][0]['panorama_idle_video'] == '/assets/qa.mp4'
    assert media['npc_visual_states'][0]['conditions'][0]['target'] == 'earned'
    assert any(c['id'] for c in media['cues'])
    assert source == original


def test_mtw_unmatched_history_preserves_authored_pack(tmp_path, reads):
    source = _historical_fixture(tmp_path)
    source['contentHash'] = 'unmatched'
    original = deepcopy(source)
    assert reviewed.project(source) is source
    reviewed.attach_reviewed_visuals(source, {'/assets/qa.webp': {}, '/assets/qa.mp4': {}})
    assert source == original
"""


CONDITIONAL_WORLDBOOK_TEST = r"""
# MTW synthetic conditional worldbook fixture. Uses real worldbook routing, staged director prompts,
# temporary SQLite, /api/game/bootstrap, and /api/game/save.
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
from app.context import trusted_turn
from app.core.llm import use_sandbox_llm
from app.rules.core import fresh_state
from app.storage import SaveOwner, read, write
from tests.fixtures_v3 import waterworld_pack
from tests.test_director_staged import body


def _record(entry):
    target = Path(os.environ["MTW_CONDITIONAL_WORLDBOOK_PROOF"])
    with target.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _leaf(path, value, op="eq"):
    return {"path": path, "op": op, "value": value}


def _worldbook_fixture():
    pack = waterworld_pack()
    state = fresh_state(pack)
    hit_room = state["currentRoomId"]
    hit_room_ent = next((e for e in pack["entities"] if e.get("id") == hit_room), None)
    other_rooms = [e["id"] for e in pack["entities"] if e.get("kind") in ("room", "location") and e.get("id") != hit_room]
    if other_rooms:
        miss_room = other_rooms[0]
    else:
        miss_room = "room_miss_corridor"
        extra_room = deepcopy(hit_room_ent) if isinstance(hit_room_ent, dict) else {"kind": "room", "name": "Miss Corridor"}
        extra_room["id"] = miss_room
        pack["entities"].append(extra_room)

    state["stats"] = {"insight": 7}
    state.setdefault("daily", {})["day"] = 105
    state["timeSlotIndex"] = 2
    pack["manifest"]["stats"] = {"insight": 7}

    expected_rows = [
        {"id": "wb_kw_hit", "priority": 100, "text": "WB_TOKEN_KW_HIT",
         "when": _leaf("keywords", "Lantern", "contains")},
        {"id": "wb_stat_hit", "priority": 90, "text": "WB_TOKEN_STAT_HIT",
         "when": _leaf("stats.insight", 7, "gte")},
        {"id": "wb_loc_hit", "priority": 80, "text": "WB_TOKEN_LOC_HIT",
         "when": _leaf("location", hit_room)},
        {"id": "wb_cal_day_hit", "priority": 75, "text": "WB_TOKEN_CAL_DAY_HIT",
         "when": _leaf("calendar.day", 105)},
        {"id": "wb_cal_year_hit", "priority": 70, "text": "WB_TOKEN_CAL_YEAR_HIT",
         "when": _leaf("calendar.year", 2041)},
        {"id": "wb_cal_slot_hit", "priority": 65, "text": "WB_TOKEN_CAL_SLOT_HIT",
         "when": _leaf("calendar.slot", 2)},
        {"id": "wb_fill_1", "priority": 60, "text": "WB_TOKEN_FILL_1",
         "when": _leaf("location", hit_room)},
        {"id": "wb_fill_2", "priority": 50, "text": "WB_TOKEN_FILL_2",
         "when": _leaf("location", hit_room)},
        {"id": "wb_fill_3", "priority": 40, "text": "WB_TOKEN_FILL_3",
         "when": _leaf("location", hit_room)},
        {"id": "wb_fill_4", "priority": 30, "text": "WB_TOKEN_FILL_4",
         "when": _leaf("location", hit_room)},
    ]
    expected_selected = [{"id": row["id"], "text": row["text"]} for row in expected_rows]
    budget = len(json.dumps({"worldbook": expected_selected})) + 32
    oversize_entry = {
        "id": "wb_oversize",
        "priority": 999,
        "text": "WB_TOKEN_OVERSIZE_" + ("X" * (budget + 128)),
        "when": _leaf("location", hit_room),
    }
    capped_entry = {
        "id": "wb_fill_5_capped",
        "priority": 20,
        "text": "WB_TOKEN_FILL_5_CAPPED",
        "when": _leaf("location", hit_room),
    }
    miss_entries = [
        {"id": "wb_kw_miss", "priority": 200, "text": "WB_TOKEN_KW_MISS",
         "when": _leaf("keywords", "unmentioned_sigil", "contains")},
        {"id": "wb_stat_miss", "priority": 190, "text": "WB_TOKEN_STAT_MISS",
         "when": _leaf("stats.insight", 12, "gte")},
        {"id": "wb_loc_miss", "priority": 180, "text": "WB_TOKEN_LOC_MISS",
         "when": _leaf("location", "room_unreachable_vault")},
        {"id": "wb_cal_miss", "priority": 170, "text": "WB_TOKEN_CAL_MISS",
         "when": _leaf("calendar.day", 999)},
    ]
    # Deliberately store unsorted entries to verify priority descending selection.
    entries = list(reversed(expected_rows)) + [oversize_entry, capped_entry] + miss_entries
    pack["manifest"]["worldbook"] = {
        "tokenBudget": budget,
        "limit": 10,
        "startYear": 2040,
        "daysPerYear": 100,
        "entries": entries,
    }
    miss_npc = "npc_su"
    other_npc = next(
        (
            (e["id"], e.get("room_id") or e.get("roomId") or e.get("location"))
            for e in pack["entities"]
            if e.get("kind") == "npc"
            and (e.get("room_id") or e.get("roomId") or e.get("location"))
            and (e.get("room_id") or e.get("roomId") or e.get("location")) != hit_room
        ),
        None,
    )
    if other_npc:
        miss_npc, miss_room = other_npc
    miss_state = deepcopy(state)
    miss_state.update(currentRoomId=miss_room, stats={"insight": 1}, timeSlotIndex=0)
    miss_state.setdefault("daily", {})["day"] = 5
    for loc_key in ("npcLocations", "npcPositions", "npcRooms"):
        if isinstance(miss_state.get(loc_key), dict):
            other_loc = next(((nid, rid) for nid, rid in miss_state[loc_key].items() if rid and rid != hit_room), None)
            if other_loc:
                miss_npc, miss_room = other_loc
                miss_state["currentRoomId"] = miss_room
            else:
                miss_state[loc_key][miss_npc] = miss_room
    if isinstance(miss_state.get("npcs"), dict) and isinstance(miss_state["npcs"].get(miss_npc), dict):
        for rk in ("roomId", "room_id", "location"):
            if rk in miss_state["npcs"][miss_npc]:
                miss_state["npcs"][miss_npc][rk] = miss_room
    return pack, state, miss_state, miss_npc, expected_selected, budget


def _run_speech(pack, state, player_text, *, npc_id="npc_su", protocol="line", scene=True, outage=False):
    request = trusted_turn({
        **body(),
        "stateRevision": state["revision"],
        "choiceContractVersion": 1,
        "serverContext": True,
        "settleWithTurn": True,
        "dialoguePipelineVersion": 2,
        "npcContext": {"id": npc_id},
    }, state, pack, None)
    request.pop("resolvedAction", None)
    request["appraisalTarget"] = {"playerText": player_text}
    request.update(
        _v3Pack=pack,
        _v3State=state,
        _combinedPublicTurn=True,
        _clientAmbientNpcActions=True,
        _v3SceneConversation=scene,
    )
    if scene:
        request["_v3SceneFreeInputText"] = player_text
    else:
        request["_v3FreeInputText"] = player_text
    if protocol == "json":
        request["_v3SpeechProtocol"] = "json"
    seen = []

    async def receive(req):
        messages = json.loads(req.content)["messages"]
        if '"v3SceneBrief"' in messages[-1]["content"]:
            if outage:
                return httpx.Response(503, json={"error": "simulated_upstream_unavailable"})
            seen.append(messages)
            text = json.dumps({
                "npcTurn": {"segments": [{"kind": "narration" if scene else "speech",
                                          "text": "海风吹过走廊。" if scene else "我记得那盏灯。"}],
                            "emotionTag": "neutral", "referencedFactIds": []},
                "relationshipAppraisal": "neutral",
                "conversationStatus": "open",
                "options": [],
            })
        elif "<output_protocol>" in messages[0]["content"]:
            if outage:
                return httpx.Response(503, json={"error": "simulated_upstream_unavailable"})
            seen.append(messages)
            text = ("海风吹过走廊。" if scene else "我记得那盏灯。") + '\n#meta {"emotion":"neutral","appraisal":"neutral","facts":[]}'
        else:
            text = json.dumps({"actions": [], "proposals": [], "conversationStatus": "open", "consistent": True})
        return httpx.Response(200, json={
            "model": "deepseek-chat",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112},
        })

    with use_sandbox_llm("deepseek", "deepseek-chat", "offline-fixture"):
        asyncio.run(staged.generate_staged(request, transport=httpx.MockTransport(receive)))
    assert seen
    injected = []
    for messages in seen:
        assert "WB_TOKEN_" not in str(messages[:-1])
        turn = messages[-1]["content"]
        if protocol == "json":
            context = json.loads(turn)["v3SceneBrief"]
        else:
            assert '"v3SceneBrief"' not in turn
            context = next(
                (json.loads(line[line.index("{"):]) for line in turn.splitlines()
                 if "{" in line and ('"worldbook":' in line or '"stats":' in line)),
                {},
            )
        injected.append((context.get("worldbook", []), turn))
    return injected


def test_mtw_conditional_worldbook_conditions_and_budget(monkeypatch):
    monkeypatch.delenv("DOKI_V3_SPEECH_PROTOCOL", raising=False)
    pack, hit_state, miss_state, miss_npc, expected_selected, budget = _worldbook_fixture()
    expected_ids = [row["id"] for row in expected_selected]
    assert len(expected_ids) == 10

    for protocol, scene in (("line", True), ("json", False)):
        hit_calls = _run_speech(pack, hit_state, "Ask about the glowing lantern ahead.",
                                protocol=protocol, scene=scene)
        for selected, turn in hit_calls:
            assert selected == expected_selected
            assert len(json.dumps({"worldbook": selected})) <= budget
            assert "WB_TOKEN_OVERSIZE_" not in turn
            assert "WB_TOKEN_FILL_5_CAPPED" not in turn
            for miss_token in ("WB_TOKEN_KW_MISS", "WB_TOKEN_STAT_MISS", "WB_TOKEN_LOC_MISS", "WB_TOKEN_CAL_MISS"):
                assert miss_token not in turn
            assert turn.count("WB_TOKEN_") == 10

        miss_calls = _run_speech(pack, miss_state, "Quiet corridor with no clues.",
                                 npc_id=miss_npc, protocol=protocol, scene=scene)
        for selected, turn in miss_calls:
            assert selected == []
            assert "WB_TOKEN_" not in turn

    _record({
        "case": "conditions_and_budget",
        "hit_count": len(expected_selected),
        "hit_ids": expected_ids,
        "miss_count": 0,
        "oversize_skipped": True,
        "capped_at_ten": True,
        "protocols_checked": ["line", "json"],
    })


def test_mtw_conditional_worldbook_isolation_and_fault_recovery(tmp_path, monkeypatch):
    monkeypatch.delenv("DOKI_V3_SPEECH_PROTOCOL", raising=False)
    pack, hit_state, miss_state, miss_npc, expected_selected, _ = _worldbook_fixture()
    monkeypatch.setenv("LLM_QUOTA_BACKEND", "memory")
    monkeypatch.setattr(main, "pack_data", lambda *args, **kwargs: deepcopy(pack))
    app = main.create_app(f"sqlite:///{(tmp_path / 'worldbook.db').as_posix()}")
    guest = str(uuid4())
    owner = SaveOwner(guest_key=guest)
    pid = pack["packId"]
    with app.state.sessions.begin() as db:
        write(db, owner, pid, dict(state=hit_state, journal=main.empty_journal(), paused=None))

    def stored_snapshot():
        with app.state.sessions() as db:
            st = read(db, owner, pid)["state"]
            return {k: st.get(k) for k in ("revision", "turn", "knowledge", "memories", "flags")}

    before_stored = stored_snapshot()
    with TestClient(app, headers={"X-Guest-Key": guest, "X-Doki-State-Mode": "full"}) as client:
        boot = client.get("/api/game/bootstrap", params={"packId": pid})
        assert boot.status_code == 200
        boot_json = boot.json()
        boot_manifest = (boot_json.get("pack") or boot_json).get("manifest")
        assert isinstance(boot_manifest, dict) and boot_manifest.get("actionRulesVersion") == 3
        assert "worldbook" not in boot_manifest
        assert "WB_TOKEN_" not in json.dumps(boot_json, ensure_ascii=False)

        before_save = client.get("/api/game/save", params={"packId": pid})
        assert before_save.status_code == 200
        before_knowledge = deepcopy(before_save.json()["state"].get("knowledge", []))

        hit_calls = _run_speech(pack, hit_state, "Ask about the glowing lantern ahead.", protocol="line", scene=True)
        assert all(selected == expected_selected for selected, _ in hit_calls)
        miss_calls = _run_speech(pack, miss_state, "Quiet corridor with no clues.", npc_id=miss_npc, protocol="line", scene=True)
        assert all(selected == [] for selected, _ in miss_calls)

        after_turns = client.get("/api/game/save", params={"packId": pid})
        assert after_turns.status_code == 200
        assert after_turns.json()["state"].get("knowledge", []) == before_knowledge
        assert "WB_TOKEN_" not in json.dumps(after_turns.json(), ensure_ascii=False)
        assert stored_snapshot() == before_stored

        with pytest.raises(AIDirectorUnavailable) as raised:
            _run_speech(pack, hit_state, "Ask about the glowing lantern ahead.",
                        protocol="line", scene=True, outage=True)
        failure = raised.value
        assert failure.code == "ai_upstream_busy"
        assert failure.diagnostics["stage"] == "speech"
        assert failure.diagnostics["upstreamStatus"] == 503
        assert stored_snapshot() == before_stored

        recovered_calls = _run_speech(pack, hit_state, "Ask about the glowing lantern ahead.",
                                      protocol="json", scene=False, outage=False)
        assert all(selected == expected_selected for selected, _ in recovered_calls)
        after_recovery = client.get("/api/game/save", params={"packId": pid})
        assert after_recovery.status_code == 200
        assert after_recovery.json()["state"].get("knowledge", []) == before_knowledge
        assert stored_snapshot() == before_stored

    _record({
        "case": "isolation_and_fault_recovery",
        "bootstrap_status": boot.status_code,
        "bootstrap_worldbook_stripped": True,
        "save_status": after_recovery.status_code,
        "knowledge_unchanged": True,
        "fault_code": failure.code,
        "fault_stage": failure.diagnostics["stage"],
        "upstream_status": failure.diagnostics["upstreamStatus"],
        "recovered_after_fault": True,
    })
"""


def _validate_conditional_worldbook_proof(proof_path):
    expected_ids = [
        "wb_kw_hit", "wb_stat_hit", "wb_loc_hit", "wb_cal_day_hit", "wb_cal_year_hit",
        "wb_cal_slot_hit", "wb_fill_1", "wb_fill_2", "wb_fill_3", "wb_fill_4",
    ]
    expected = {
        "conditions_and_budget": dict(
            hit_count=10,
            hit_ids=expected_ids,
            miss_count=0,
            oversize_skipped=True,
            capped_at_ten=True,
            protocols_checked=["line", "json"],
        ),
        "isolation_and_fault_recovery": dict(
            bootstrap_status=200,
            bootstrap_worldbook_stripped=True,
            save_status=200,
            knowledge_unchanged=True,
            fault_code="ai_upstream_busy",
            fault_stage="speech",
            upstream_status=503,
            recovered_after_fault=True,
        ),
    }
    require(proof_path.is_file(), "missing conditional-worldbook proof")
    by_case = {}
    for line in proof_path.read_text(encoding="utf8").splitlines():
        row = json.loads(line)
        case = row.get("case") if isinstance(row, dict) else None
        require(isinstance(case, str) and case in expected and case not in by_case,
                "unexpected conditional-worldbook proof section")
        fields = expected[case]
        require(row == dict(case=case, **fields)
                and all(type(row[k]) is type(v) for k, v in fields.items()),
                "invalid conditional-worldbook proof")
        by_case[case] = row
    require(by_case.keys() == expected.keys(), "incomplete conditional-worldbook proof")
    return by_case


PRIVATE_PLAYTEST_TEST = r"""
# MTW synthetic private playtest vs published isolation fixture.
# Uses real FastAPI routes, real account sessions, real SQLite, and in-memory object store.
from copy import deepcopy
import json
import os
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import create_app
from app.rules import available_actions
from app.storage import Pack, PackVersion, ProjectMember, PublishGrant, Save
from tests.creator.auth import creator_auth_headers
from tests.guest_headers import GUEST_HEADERS
from tests.test_avatar_setup import request as avatar_request

PACK_ID = "creator_mtw_playtest_iso"
PUB_VID = "pv_" + "1" * 32
DRAFT_VID = "pv_" + "2" * 32
REVIEW_VID = "pv_" + "3" * 32
PLAYTEST_ID = f"playtest_{DRAFT_VID}"
REVIEW_PLAYTEST_ID = f"playtest_{REVIEW_VID}"
AUTHOR_ID = 100_000_000_951
VIEWER_ID = 100_000_000_952
OUTSIDER_ID = 100_000_000_953
PUB_TITLE = "MTW Published Harbor v1"
DRAFT_TITLE = "MTW Draft Harbor v2"
PUB_MARKER = "MTW_PUBLISHED_V1_ONLY"
DRAFT_MARKER = "MTW_DRAFT_V2_UNPUBLISHED"


def _record(entry):
    target = Path(os.environ["MTW_PRIVATE_PLAYTEST_PROOF"])
    with target.open("a", encoding="utf8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _save_snapshot(app):
    with app.state.sessions() as db:
        return [
            (row.id, row.pack_id, row.slot, row.owner_user_id, row.guest_key, row.digest)
            for row in db.scalars(select(Save).order_by(Save.id))
        ]


def _pack_snapshot(app):
    with app.state.sessions() as db:
        pack = db.get(Pack, PACK_ID)
        pub = db.get(PackVersion, PUB_VID)
        draft = db.get(PackVersion, DRAFT_VID)
        review = db.get(PackVersion, REVIEW_VID)
        return (
            pack.visibility,
            pack.current_version_id,
            pack.draft_version_id,
            pub.status,
            draft.status,
            review.status,
        )


def _setup_fixture(tmp_path, monkeypatch, db_name):
    monkeypatch.setattr("app.creator.service.CreatorService.start_generation_admission", lambda self: None)
    monkeypatch.setattr("app.creator.generation.art_videos.start_art_video_recovery", lambda service: None)
    monkeypatch.setattr("app.collection.soul_portrait.prepare_after_save", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.oss_client.presign_url", lambda key, **kwargs: f"https://assets.invalid/{key}")
    base = json.loads((Path(__file__).parent / "fixtures/content/fourteenth_floor.pack.json").read_text(encoding="utf-8"))
    assert base["manifest"].get("actionRulesVersion") == 3

    pub_pack = deepcopy(base)
    pub_pack["packId"] = PACK_ID
    pub_pack["contentHash"] = "a" * 64
    pub_pack["contentVersion"] = "1.0.0"
    pub_pack["manifest"]["pack_id"] = PACK_ID
    pub_pack["manifest"]["is_default"] = False
    pub_pres = pub_pack["manifest"].setdefault("presentation", {})
    pub_pres["campaign_title"] = PUB_TITLE
    pub_pres["campaign_tagline"] = PUB_MARKER

    draft_pack = deepcopy(pub_pack)
    draft_pack["contentHash"] = "b" * 64
    draft_pack["contentVersion"] = "2.0.0-draft"
    draft_pres = draft_pack["manifest"].setdefault("presentation", {})
    draft_pres["campaign_title"] = DRAFT_TITLE
    draft_pres["campaign_tagline"] = DRAFT_MARKER

    review_pack = deepcopy(pub_pack)
    review_pack["contentHash"] = "c" * 64
    review_pack["contentVersion"] = "1.5.0-review"

    assets_payload = json.dumps({"packId": PACK_ID, "assets": {}}).encode("utf-8")
    objects = {
        f"packs/{PACK_ID}/pub.json": json.dumps(pub_pack).encode("utf-8"),
        f"packs/{PACK_ID}/pub-assets.json": assets_payload,
        f"packs/{PACK_ID}/draft.json": json.dumps(draft_pack).encode("utf-8"),
        f"packs/{PACK_ID}/draft-assets.json": assets_payload,
        f"packs/{PACK_ID}/review.json": json.dumps(review_pack).encode("utf-8"),
        f"packs/{PACK_ID}/review-assets.json": assets_payload,
    }
    fault = {"enabled": False}

    def read_object(key):
        if fault["enabled"] and key.endswith("draft.json"):
            raise RuntimeError("simulated_oss_outage")
        return objects.get(key)

    monkeypatch.setattr("app.oss_client.get_bytes_sync", read_object)
    monkeypatch.setattr("app.oss_client.is_enabled", lambda: True)

    app = create_app(f"sqlite:///{(tmp_path / db_name).as_posix()}")
    author_headers = creator_auth_headers(app, user_id=AUTHOR_ID)
    viewer_headers = creator_auth_headers(app, user_id=VIEWER_ID)
    outsider_headers = creator_auth_headers(app, user_id=OUTSIDER_ID)

    with app.state.sessions.begin() as db:
        db.add(Pack(
            id=PACK_ID,
            title=PUB_TITLE,
            description=PUB_MARKER,
            visibility="public",
            is_default=False,
            owner_user_id=AUTHOR_ID,
            current_version_id=PUB_VID,
            draft_version_id=DRAFT_VID,
        ))
        db.add(PackVersion(
            id=PUB_VID,
            pack_id=PACK_ID,
            content_version="1.0.0",
            status="published",
            source_object_key=f"packs/{PACK_ID}/pub-source.zip",
            compiled_object_key=f"packs/{PACK_ID}/pub.json",
            manifest_object_key=f"packs/{PACK_ID}/pub-assets.json",
            content_hash="a" * 64,
            release_hash="pub-release",
            metadata_json=json.dumps({
                "presentation": {"campaign_title": PUB_TITLE, "campaign_tagline": PUB_MARKER},
            }),
            created_by=AUTHOR_ID,
        ))
        db.add(PackVersion(
            id=DRAFT_VID,
            pack_id=PACK_ID,
            content_version="2.0.0-draft",
            status="draft",
            source_object_key=f"packs/{PACK_ID}/draft-source.zip",
            compiled_object_key=f"packs/{PACK_ID}/draft.json",
            manifest_object_key=f"packs/{PACK_ID}/draft-assets.json",
            content_hash="b" * 64,
            release_hash="draft-release",
            metadata_json=json.dumps({
                "presentation": {"campaign_title": DRAFT_TITLE, "campaign_tagline": DRAFT_MARKER},
                "privateNote": "MTW_PRIVATE_NOTE_HIDDEN",
            }),
            created_by=AUTHOR_ID,
        ))
        db.add(PackVersion(
            id=REVIEW_VID,
            pack_id=PACK_ID,
            content_version="1.5.0-review",
            status="pending_review",
            source_object_key=f"packs/{PACK_ID}/review-source.zip",
            compiled_object_key=f"packs/{PACK_ID}/review.json",
            manifest_object_key=f"packs/{PACK_ID}/review-assets.json",
            content_hash="c" * 64,
            release_hash="review-release",
            metadata_json="{}",
            created_by=AUTHOR_ID,
        ))
        db.add(ProjectMember(pack_id=PACK_ID, user_id=AUTHOR_ID, role="manager"))
        db.add(ProjectMember(pack_id=PACK_ID, user_id=VIEWER_ID, role="viewer"))
        db.add(PublishGrant(pack_id=PACK_ID, user_id=AUTHOR_ID, granted=False, granted_by=AUTHOR_ID))
        db.add(PublishGrant(pack_id=PACK_ID, user_id=VIEWER_ID, granted=False, granted_by=AUTHOR_ID))

    return app, draft_pack, author_headers, viewer_headers, outsider_headers, fault


def test_mtw_private_playtest_content_and_save_isolation(tmp_path, monkeypatch):
    app, draft_pack, author_headers, _, outsider_headers, _ = _setup_fixture(
        tmp_path, monkeypatch, "private-playtest-isolation.db"
    )
    with TestClient(app) as client:
        entry = client.get("/api/game/playtest-entry", params={"packId": PLAYTEST_ID}, headers=author_headers)
        assert entry.status_code == 200, entry.text
        assert entry.headers["cache-control"] == "private, no-store"
        entry_body = entry.json()
        assert entry_body["packId"] == PLAYTEST_ID
        assert entry_body["sourcePackId"] == PACK_ID
        assert entry_body["versionId"] == DRAFT_VID
        assert entry_body["title"] == DRAFT_TITLE
        assert "MTW_PRIVATE_NOTE_HIDDEN" not in entry.text

        draft_boot = client.get("/api/game/bootstrap", params={"packId": PLAYTEST_ID}, headers=author_headers)
        assert draft_boot.status_code == 200, draft_boot.text
        draft_pres = draft_boot.json()["pack"]["manifest"]["presentation"]
        assert draft_pres["campaign_title"] == DRAFT_TITLE
        assert draft_pres["campaign_tagline"] == DRAFT_MARKER
        assert PUB_MARKER not in draft_boot.text

        assert client.post("/api/home/avatars", json=avatar_request(), headers=author_headers).status_code == 201
        draft_new = client.post("/api/game/new", params={"packId": PLAYTEST_ID}, json={}, headers=author_headers)
        assert draft_new.status_code == 200, draft_new.text
        draft_state = draft_new.json()["state"]
        action = next(
            row for row in available_actions(draft_state, draft_pack)
            if row.get("available") and row.get("id") == "action_dialogue_continue_npc_qin"
        )
        acted = client.post(
            "/api/game/action",
            params={"packId": PLAYTEST_ID},
            json={
                "actionId": action["id"],
                "targetId": action.get("targetId") or action.get("target_id") or "player_local",
                "clientStateVersion": draft_state["revision"],
                "idempotencyKey": "mtw-playtest-iso-action-1",
            },
            headers={**author_headers, "X-Doki-State-Mode": "full"},
        )
        assert acted.status_code == 200, acted.text
        assert acted.json()["resolution"]["ok"] is True
        draft_save = client.get("/api/game/save", params={"packId": PLAYTEST_ID}, headers=author_headers)
        assert draft_save.status_code == 200, draft_save.text
        draft_rev = draft_save.json()["state"]["revision"]
        assert draft_rev > draft_state["revision"]

        packs = client.get("/api/game/packs", headers=outsider_headers)
        assert packs.status_code == 200, packs.text
        pack_ids = {row["packId"] for row in packs.json()}
        assert PACK_ID in pack_ids
        assert PLAYTEST_ID not in pack_ids
        assert DRAFT_MARKER not in packs.text

        for headers in (author_headers, outsider_headers):
            pub_boot = client.get("/api/game/bootstrap", params={"packId": PACK_ID}, headers=headers)
            assert pub_boot.status_code == 200, pub_boot.text
            pub_pres = pub_boot.json()["pack"]["manifest"]["presentation"]
            assert pub_pres["campaign_title"] == PUB_TITLE
            assert pub_pres["campaign_tagline"] == PUB_MARKER
            assert DRAFT_MARKER not in pub_boot.text

        pub_new = client.post("/api/game/new", params={"packId": PACK_ID}, json={}, headers=author_headers)
        assert pub_new.status_code == 200, pub_new.text
        pub_save = client.get("/api/game/save", params={"packId": PACK_ID}, headers=author_headers)
        assert pub_save.status_code == 200, pub_save.text
        pub_rev = pub_save.json()["state"]["revision"]
        assert pub_rev == pub_new.json()["state"]["revision"]
        assert pub_rev < draft_rev

        draft_save_after = client.get("/api/game/save", params={"packId": PLAYTEST_ID}, headers=author_headers)
        assert draft_save_after.status_code == 200, draft_save_after.text
        assert draft_save_after.json()["state"]["revision"] == draft_rev

        library = client.get("/api/game/library", headers=author_headers)
        assert library.status_code == 200, library.text
        assert PLAYTEST_ID not in library.text

        outsider_entry = client.get("/api/game/playtest-entry", params={"packId": PLAYTEST_ID}, headers=outsider_headers)
        assert outsider_entry.status_code == 403, outsider_entry.text
        assert DRAFT_TITLE not in outsider_entry.text and DRAFT_MARKER not in outsider_entry.text

        outsider_boot = client.get("/api/game/bootstrap", params={"packId": PLAYTEST_ID}, headers=outsider_headers)
        assert outsider_boot.status_code == 403, outsider_boot.text
        assert DRAFT_TITLE not in outsider_boot.text and DRAFT_MARKER not in outsider_boot.text

        outsider_new = client.post("/api/game/new", params={"packId": PLAYTEST_ID}, json={}, headers=outsider_headers)
        assert outsider_new.status_code == 403, outsider_new.text

        guest_entry = client.get("/api/game/playtest-entry", params={"packId": PLAYTEST_ID}, headers=GUEST_HEADERS)
        assert guest_entry.status_code == 404, guest_entry.text
        guest_boot = client.get("/api/game/bootstrap", params={"packId": PLAYTEST_ID}, headers=GUEST_HEADERS)
        assert guest_boot.status_code == 404, guest_boot.text

        review_author = client.get("/api/game/playtest-entry", params={"packId": REVIEW_PLAYTEST_ID}, headers=author_headers)
        assert review_author.status_code == 404, review_author.text
        review_outsider = client.get("/api/game/playtest-entry", params={"packId": REVIEW_PLAYTEST_ID}, headers=outsider_headers)
        assert review_outsider.status_code == 403, review_outsider.text

    _record({
        "case": "content_and_save_isolation",
        "playtest_entry_status": entry.status_code,
        "draft_bootstrap_status": draft_boot.status_code,
        "published_bootstrap_status": pub_boot.status_code,
        "draft_revision_ahead_of_published": draft_rev > pub_rev,
        "playtest_hidden_from_public_packs": PLAYTEST_ID not in pack_ids,
        "playtest_hidden_from_library": PLAYTEST_ID not in library.text,
        "outsider_entry_status": outsider_entry.status_code,
        "outsider_bootstrap_status": outsider_boot.status_code,
        "guest_entry_status": guest_entry.status_code,
        "pending_review_author_status": review_author.status_code,
    })


def test_mtw_private_playtest_permissions_and_fault_recovery(tmp_path, monkeypatch):
    app, _, author_headers, viewer_headers, outsider_headers, fault = _setup_fixture(
        tmp_path, monkeypatch, "private-playtest-permissions.db"
    )
    before_pack = _pack_snapshot(app)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post("/api/home/avatars", json=avatar_request(), headers=viewer_headers).status_code == 201
        viewer_entry = client.get("/api/game/playtest-entry", params={"packId": PLAYTEST_ID}, headers=viewer_headers)
        assert viewer_entry.status_code == 200, viewer_entry.text
        viewer_new = client.post("/api/game/new", params={"packId": PLAYTEST_ID}, json={}, headers=viewer_headers)
        assert viewer_new.status_code == 200, viewer_new.text

        summaries = client.get("/api/creator/packs/summary", params={"include_covers": "false"}, headers=author_headers)
        assert summaries.status_code == 200, summaries.text
        draft_summary = next(row for row in summaries.json() if row["packId"] == PACK_ID and row["versionId"] == DRAFT_VID)
        pub_denied = client.post(
            f"/api/creator/packs/{PACK_ID}/publish",
            json={"expectedVersionId": DRAFT_VID, "expectedDraftToken": draft_summary["draftContentToken"]},
            headers=author_headers,
        )
        assert pub_denied.status_code == 403, pub_denied.text

        unpub_denied = client.post(
            f"/api/creator/packs/{PACK_ID}/unpublish",
            json={"expectedVersionId": PUB_VID, "expectedPublicationToken": "0" * 64},
            headers=author_headers,
        )
        assert unpub_denied.status_code == 403, unpub_denied.text

        restore_denied = client.post(
            f"/api/moderation/versions/{PUB_VID}/restore",
            headers=author_headers,
        )
        assert restore_denied.status_code == 403, restore_denied.text
        assert _pack_snapshot(app) == before_pack

        saves_before_revoke = _save_snapshot(app)
        with app.state.sessions.begin() as db:
            db.delete(db.get(ProjectMember, {"pack_id": PACK_ID, "user_id": VIEWER_ID}))

        revoked_entry = client.get("/api/game/playtest-entry", params={"packId": PLAYTEST_ID}, headers=viewer_headers)
        assert revoked_entry.status_code == 403, revoked_entry.text
        revoked_boot = client.get("/api/game/bootstrap", params={"packId": PLAYTEST_ID}, headers=viewer_headers)
        assert revoked_boot.status_code == 403, revoked_boot.text
        assert _save_snapshot(app) == saves_before_revoke

        # Evict any cached draft snapshot so injected storage outage hits the real read path.
        app.state.content_repository.invalidate(PACK_ID)
        with app.state.content_repository._cache_lock:
            app.state.content_repository._cache.pop(DRAFT_VID, None)
        fault["enabled"] = True
        fault_boot = client.get("/api/game/bootstrap", params={"packId": PLAYTEST_ID}, headers=author_headers)
        assert fault_boot.status_code >= 500
        assert _pack_snapshot(app) == before_pack
        assert _save_snapshot(app) == saves_before_revoke

        fault["enabled"] = False
        recovered_draft = client.get("/api/game/bootstrap", params={"packId": PLAYTEST_ID}, headers=author_headers)
        assert recovered_draft.status_code == 200, recovered_draft.text
        assert recovered_draft.json()["pack"]["manifest"]["presentation"]["campaign_tagline"] == DRAFT_MARKER

        recovered_pub = client.get("/api/game/bootstrap", params={"packId": PACK_ID}, headers=outsider_headers)
        assert recovered_pub.status_code == 200, recovered_pub.text
        assert recovered_pub.json()["pack"]["manifest"]["presentation"]["campaign_tagline"] == PUB_MARKER
        assert _pack_snapshot(app) == before_pack

    _record({
        "case": "permissions_and_fault_recovery",
        "viewer_initial_status": viewer_entry.status_code,
        "publish_denied_status": pub_denied.status_code,
        "unpublish_denied_status": unpub_denied.status_code,
        "restore_denied_status": restore_denied.status_code,
        "revoked_entry_status": revoked_entry.status_code,
        "revoked_bootstrap_status": revoked_boot.status_code,
        "saves_unchanged_after_revoke_and_fault": True,
        "pack_unchanged_after_denied_writes_and_fault": True,
        "fault_status": fault_boot.status_code,
        "recovered_draft_status": recovered_draft.status_code,
        "recovered_published_status": recovered_pub.status_code,
    })
"""


def _validate_private_playtest_proof(proof_path):
    expected = {
        "content_and_save_isolation": dict(
            playtest_entry_status=200,
            draft_bootstrap_status=200,
            published_bootstrap_status=200,
            draft_revision_ahead_of_published=True,
            playtest_hidden_from_public_packs=True,
            playtest_hidden_from_library=True,
            outsider_entry_status=403,
            outsider_bootstrap_status=403,
            guest_entry_status=404,
            pending_review_author_status=404,
        ),
        "permissions_and_fault_recovery": dict(
            viewer_initial_status=200,
            publish_denied_status=403,
            unpublish_denied_status=403,
            restore_denied_status=403,
            revoked_entry_status=403,
            revoked_bootstrap_status=403,
            saves_unchanged_after_revoke_and_fault=True,
            pack_unchanged_after_denied_writes_and_fault=True,
            fault_status=500,
            recovered_draft_status=200,
            recovered_published_status=200,
        ),
    }
    require(proof_path.is_file(), "missing private-playtest proof")
    by_case = {}
    for line in proof_path.read_text(encoding="utf8").splitlines():
        row = json.loads(line)
        case = row.get("case") if isinstance(row, dict) else None
        require(isinstance(case, str) and case in expected and case not in by_case,
                "unexpected private-playtest proof section")
        fields = expected[case]
        require(row == dict(case=case, **fields)
                and all(type(row[k]) is type(v) for k, v in fields.items()),
                "invalid private-playtest proof")
        by_case[case] = row
    require(by_case.keys() == expected.keys(), "incomplete private-playtest proof")
    return by_case


H5_RELEASE_SOD_BACKEND = r"""# MTW isolated H5 separation-of-duties & non-browser execute companion fixture.
import json
import os
from pathlib import Path

from sqlalchemy import select

from app.rbac.models import Role, UserRole
from test_h5_registry import counts
from test_h5_release import flow
from test_private_h5 import client, error  # noqa: F401


def test_mtw_h5_release_sod_independent_selection_and_non_browser_execute(flow):
    pending = flow.submit()
    flow.ok(104, "bundle", application=pending["application"], channel="review")
    row, = flow.ok(104, "queue")["items"]
    reviewed = flow.ok(104, "approve", revision=row["revision"])

    # Grant ops roles to the reviewer (uid 104) to verify independent selection still fails closed.
    with flow.client.app.state.sessions.begin() as db:
        admin_role = db.scalar(select(Role.id).where(Role.code == "admin"))
        db.add(UserRole(user_id=104, role_id=admin_role))

    before_select_rejects = counts(flow.client)
    assert flow.ok(104, "queue")["items"] == []
    same_reviewer = flow.send(104, "select", revision=reviewed["revision"], audience=["103"])
    assert same_reviewer.status_code == 403

    author_in_audience = flow.send(111, "select", revision=reviewed["revision"], audience=["105"])
    error(author_in_audience, 409, "INVALID_AUDIENCE")

    duplicate_audience = flow.send(111, "select", revision=reviewed["revision"], audience=["103", "103"])
    error(duplicate_audience, 409, "INVALID_AUDIENCE")
    assert counts(flow.client) == before_select_rejects

    chosen = flow.ok(111, "select", revision=reviewed["revision"], audience=["103"])
    assert chosen["stage"] == "selected"

    # Execute must reject browser requests carrying Origin or Sec-Fetch-Site headers without mutating state.
    before_exec_rejects = counts(flow.client)
    base_headers = dict(flow.auth[0])
    try:
        flow.auth[0] = {**base_headers, "Origin": "http://127.0.0.1:3000"}
        origin_rejected = flow.send(0, "execute", revision=chosen["revision"])
        assert origin_rejected.status_code == 403

        flow.auth[0] = {**base_headers, "Sec-Fetch-Site": "same-origin"}
        fetch_site_rejected = flow.send(0, "execute", revision=chosen["revision"])
        assert fetch_site_rejected.status_code == 403
        assert counts(flow.client) == before_exec_rejects
    finally:
        flow.auth[0] = base_headers

    approved = flow.ok(0, "execute", revision=chosen["revision"])
    assert approved["stage"] == "approved"

    proof_path = Path(os.environ["MTW_H5_RELEASE_SOD_PROOF"])
    with proof_path.open("a", encoding="utf8") as out:
        out.write(json.dumps({
            "case": "sod_and_non_browser_execute",
            "same_reviewer_queue_hidden": True,
            "same_reviewer_select_status": same_reviewer.status_code,
            "author_in_audience_status": author_in_audience.status_code,
            "author_in_audience_code": "INVALID_AUDIENCE",
            "duplicate_audience_status": duplicate_audience.status_code,
            "independent_select_status": 200,
            "browser_origin_execute_status": origin_rejected.status_code,
            "browser_sec_fetch_execute_status": fetch_site_rejected.status_code,
            "non_browser_execute_status": 200,
            "final_stage": approved["stage"],
            "no_dirty_writes_on_rejects": True,
        }) + "\n")
"""


def _validate_h5_release_sod_proof(proof_path):
    expected = {
        "sod_and_non_browser_execute": dict(
            same_reviewer_queue_hidden=True,
            same_reviewer_select_status=403,
            author_in_audience_status=409,
            author_in_audience_code="INVALID_AUDIENCE",
            duplicate_audience_status=409,
            independent_select_status=200,
            browser_origin_execute_status=403,
            browser_sec_fetch_execute_status=403,
            non_browser_execute_status=200,
            final_stage="approved",
            no_dirty_writes_on_rejects=True,
        ),
    }
    require(proof_path.is_file(), "missing h5-release-sod proof")
    by_case = {}
    for line in proof_path.read_text(encoding="utf8").splitlines():
        row = json.loads(line)
        case = row.get("case") if isinstance(row, dict) else None
        require(isinstance(case, str) and case in expected and case not in by_case,
                "unexpected h5-release-sod proof section")
        fields = expected[case]
        require(row == dict(case=case, **fields)
                and all(type(row[k]) is type(v) for k, v in fields.items()),
                "invalid h5-release-sod proof")
        by_case[case] = row
    require(by_case.keys() == expected.keys(), "incomplete h5-release-sod proof")
    return by_case


def run_h5_release_sod_frontend(frontend, env):
    files = ["tests/unit/authoring/h5-release.test.tsx"]
    report = frontend.parent / "h5-release-sod-frontend.json"
    count = run_vitest(frontend, env, files, report)
    data = json.loads(report.read_text(encoding="utf8"))
    passed_titles = {
        test.get("title")
        for suite in data.get("testResults", [])
        if isinstance(suite, dict)
        for test in (suite.get("assertionResults") or ())
        if isinstance(test, dict) and test.get("status") == "passed"
    }
    missing_titles = [title for title in H5_RELEASE_SOD_FRONTEND_TESTS if title not in passed_titles]
    if missing_titles or count < len(H5_RELEASE_SOD_FRONTEND_TESTS):
        diag = frontend_diagnostics(files, None, data, reason="missing_required_h5_release_tests")
        diag["missing_required_cases"] = len(missing_titles)
        raise FrontendCheckError("incomplete h5-release frontend tests", diag)
    return dict(
        frontend_vitest=count,
        frontend_file=files[0],
        queue_error_cases=4,
        required_frontend_cases=len(H5_RELEASE_SOD_FRONTEND_TESTS),
    )


def _validate_dialogue_continuity_proof(proof_path):
    expected = {
        "partial_and_last_transfer": dict(
            partial_player_qty=1, partial_npc_remaining=1, last_player_qty=2, last_npc_remaining=0,
            speaker_ownership_checked=True, private_item_hidden=True,
        ),
        "fault_injection_and_recovery": dict(
            replay_status=200, stale_revision_status=409, invalid_token_status=200, invalid_token_ok=False,
            fault_code="ai_upstream_busy", fault_stage="speech", upstream_status=503,
            gameplay_state_unchanged=True, recovered_after_fault=True,
        ),
    }
    require(proof_path.is_file(), "missing dialogue-continuity proof")
    by_case = {}
    for line in proof_path.read_text(encoding="utf8").splitlines():
        row = json.loads(line)
        case = row.get("case") if isinstance(row, dict) else None
        require(isinstance(case, str) and case in expected and case not in by_case,
                "unexpected dialogue-continuity proof section")
        fields = expected[case]
        # JSON true/false must not stand in for inventory counts 1/0.
        require(row == dict(case=case, **fields)
                and all(type(row[k]) is type(v) for k, v in fields.items()),
                "invalid dialogue-continuity proof")
        by_case[case] = row
    require(by_case.keys() == expected.keys(), "incomplete dialogue-continuity proof")
    return by_case


class BackendCheckError(ValueError):
    def __init__(self, diagnostics):
        super().__init__("backend tests failed or skipped")
        self.diagnostics = diagnostics


def backend_diagnostics(case, result, tests):
    allowed = set(FIXED_CASES.get(case, ()))
    safe_name = lambda row: row.get("name") if row.get("name") in allowed else "unlisted-test"
    raw_output = getattr(result, "stdout", None)
    output = raw_output.decode("utf8", errors="replace") if isinstance(raw_output, bytes) else ""
    failure_text = [node.text or "" for t in tests for kind in ("failure", "error")
                    if (node := t.find(kind)) is not None]
    output += "\n" + "\n".join(failure_text)
    denials = ("network access denied", "child process denied", "database outside sandbox",
               "credential file denied", "file access outside sandbox", "mutation outside sandbox",
               "relocation outside sandbox")
    return dict(exit_code=result.returncode, collected=len(tests),
                failed_cases=[dict(name=safe_name(t), kind=k) for t in tests
                              for k in ("failure", "error") if t.find(k) is not None],
                skipped_cases=[safe_name(t) for t in tests if t.find("skipped") is not None],
                error_types=sorted(set(re.findall(r"\b(?:PermissionError|ImportError|ModuleNotFoundError|AssertionError|KeyError|ValueError|RuntimeError|OSError)\b", output))),
                frames=sorted(set(re.findall(r"(?:app|tests)/[A-Za-z0-9_./-]+\.py:[0-9]+", output)))[:12],
                guard_denials=[reason for reason in denials if "isolated QA " + reason in output],
                guard_sources=sorted(set(re.findall(r"guard_source=([a-z_]+)", output))))


ISOLATED_STDLIB_PLUGIN = "mtw_isolated_stdlib"
ISOLATED_STDLIB_SOURCE = (
    "import mimetypes\n"
    "import zoneinfo\n"
    "\n"
    "zoneinfo.reset_tzpath(())\n"
    "zoneinfo.ZoneInfo.clear_cache()\n"
    "mimetypes.knownfiles = []\n"
    "mimetypes._db = None\n"
    "mimetypes.inited = False\n"
    "mimetypes.init([])\n"
)


def _write_isolated_stdlib_plugin(backend):
    target = Path(backend) / f"{ISOLATED_STDLIB_PLUGIN}.py"
    target.write_text(ISOLATED_STDLIB_SOURCE, encoding="utf8")
    return ISOLATED_STDLIB_PLUGIN


def case_plan(repo, sha):
    from qa_paths import case_bindings
    doc = policy.revision(repo, sha, policy.CASES)
    if doc is None:
        return None
    case_bindings(doc)
    suites = doc.get("suites")
    require(isinstance(suites, dict) and suites.keys() == PYTEST.keys(), "incomplete QA matrix")
    for case, suite in suites.items():
        require(isinstance(suite, dict) and not set(suite) - {"pytest", "expected", "vitest", "browser"}, "invalid suite")
        nodes = suite.get("pytest")
        minimum = (["test_h5_release.py::" + name for name in H5_RELEASE_SOD_UPSTREAM_NODES]
                   + ["test_mtw_h5_release_sod.py"]) if case == H5_RELEASE_SOD else PYTEST[case]
        require(policy.titles(nodes) and (set(PYTEST[case]) <= set(nodes) or set(minimum) <= set(nodes)) and all(
            re.fullmatch(r"(?:[\w-]+/)*test_[\w-]+\.py(?:::[\w-]+)*(?:\[[\w-]+\])?", n)
            for n in nodes), "unapproved backend selection")
        if case in FIXED_CASES:
            expected = suite.get("expected")
            require(policy.titles(expected) and set(FIXED_CASES[case]) <= set(expected), "missing QA evidence")
        if case in VITEST:
            unit, browser = suite.get("vitest"), suite.get("browser")
            require(policy.titles(unit) and set(VITEST[case]) <= set(unit)
                    and all(re.fullmatch(r"(?:[\w-]+/)*[\w.-]+\.test\.[jt]sx?", f) for f in unit),
                    "invalid unit selection")
            required = isolated_web.CASES[case]
            require(isinstance(browser, dict) and browser.keys() == required.keys()
                    and all(policy.titles(browser[k]) and set(v) <= set(browser[k]) for k, v in required.items()),
                    "invalid browser selection")
    pw = doc.get("playwright")
    require(isinstance(pw, dict) and policy.playwright_config(pw.get("config")) and pw.get("project") == "desktop"
            and type(pw.get("timeout_ms")) is int and 0 < pw["timeout_ms"] <= 160000, "invalid browser configuration")
    isolated_web.validate_fixtures(doc.get("fixtures"))
    return doc


def run_backend(case, backend, python, env, *, suite=None):
    if case == HISTORICAL_REVIEW:
        (backend / "tests/test_mtw_reviewed_history.py").write_text(HISTORICAL_REVIEW_TEST, encoding="utf8")
    if case == DIALOGUE_CONTINUITY:
        with (backend / "tests/test_mtw_dialogue_continuity.py").open("xb") as fixture:
            fixture.write((HERE / "isolated_dialogue.py").read_bytes())
    if case == CONDITIONAL_WORLDBOOK:
        with (backend / "tests/test_mtw_conditional_worldbook.py").open("x", encoding="utf8") as fixture:
            fixture.write(CONDITIONAL_WORLDBOOK_TEST)
    if case == PRIVATE_PLAYTEST:
        with (backend / "tests/test_mtw_private_playtest.py").open("x", encoding="utf8") as fixture:
            fixture.write(PRIVATE_PLAYTEST_TEST)
    if case == H5_RELEASE_SOD:
        with (backend / "tests/test_mtw_h5_release_sod.py").open("x", encoding="utf8") as fixture:
            fixture.write(H5_RELEASE_SOD_BACKEND)
    if case == LEGACY_NAME:
        with (backend / "tests/test_mtw_legacy_avatar_home.py").open("x", encoding="utf8") as fixture:
            fixture.write(LEGACY_NAME_BACKEND)
    if case == BROWSER_SESSION_EXCHANGE:
        with (backend / "tests/test_mtw_browser_session_exchange.py").open("x", encoding="utf8") as fixture:
            fixture.write(BROWSER_SESSION_EXCHANGE_BACKEND)
    if case == ACCOUNT_PROFILE:
        with (backend / "tests/test_mtw_account_profile.py").open("x", encoding="utf8") as fixture:
            fixture.write(ACCOUNT_PROFILE_BACKEND)
    if case == NPC_PAYOFF_REFRESH:
        with (backend / "tests/test_mtw_npc_payoff_refresh.py").open("x", encoding="utf8") as fixture:
            fixture.write(NPC_PAYOFF_REFRESH_BACKEND)
    if case == MAP_FARE_EN:
        with (backend / "tests/test_mtw_map_fare_en.py").open("x", encoding="utf8") as fixture:
            fixture.write(MAP_FARE_EN_BACKEND)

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
    if case == "interaction-consent":
        with (backend / "tests/test_mtw_interaction_consent.py").open("xb") as fixture:
            fixture.write((HERE / "isolated_consent.py").read_bytes())
    report = backend.parent / (case + ".xml")
    args = [python, "-m", "pytest", "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
    if case == "publish-diagnostics" or case in FIXED_CASES:
        stdlib_plugin = _write_isolated_stdlib_plugin(backend)
        args = [python, "-I", "-X", "utf8", HERE / "isolated_guard.py", backend.parent.parent,
                "-p", stdlib_plugin,
                "-q", "--tb=no", "--disable-warnings", "--junitxml", report]
        env = dict(env, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", DATABASE_URL="sqlite:///:memory:", APP_ENV="dev",
                   HOME=str(backend.parent.parent), USERPROFILE=str(backend.parent.parent),
                   MTW_PUBLISH_PROOF=str(backend.parent / "publish-proof.ndjson"),
                   MTW_BROWSER_SESSION_PROOF=str(backend.parent / "browser-session-proof.ndjson"),
                   MTW_ACCOUNT_PROFILE_PROOF=str(backend.parent / "account-profile-proof.ndjson"),
                   MTW_NPC_PAYOFF_PROOF=str(backend.parent / "npc-payoff-refresh-proof.ndjson"),
                   MTW_NPC_PAYOFF_CARDS=str(backend.parent / "npc-payoff-refresh-cards.json"),
                   MTW_MAP_FARE_EN_PROOF=str(backend.parent / "map-fare-en-proof.ndjson"),
                   MTW_MAP_FARE_EN_FIXTURE=str(backend.parent / "map-fare-en-fixture.json"))
        if case == HISTORICAL_REVIEW:
            # The disposable HTTP fixture uses normal email auth without any SMTP network.
            env["AUTH_LOCAL_CODE_ECHO"] = "1"
        if case == "publish-diagnostics":
            args.extend(["-p", "isolated_publish"])
        if case == QUEST_GATES:
            args.extend(["--basetemp", backend.parent / "quest-gate-data"])
        if case == "interaction-consent":
            args.extend(["--basetemp", backend.parent / "consent-data"])
        if case == LEGACY_NAME:
            args.extend(["--basetemp", backend.parent / "legacy-name-data"])
        if case == ACCOUNT_PROFILE:
            args.extend(["--basetemp", backend.parent / "account-profile-data"])
        if case == DIALOGUE_CONTINUITY:
            proof = backend.parent / "dialogue-continuity-proof.ndjson"
            require(not proof.exists(), "stale dialogue-continuity proof")
            env["MTW_DIALOGUE_CONTINUITY_PROOF"] = str(proof)
            args.extend(["--basetemp", backend.parent / "dialogue-continuity-data"])
        if case == CONDITIONAL_WORLDBOOK:
            proof = backend.parent / "conditional-worldbook-proof.ndjson"
            require(not proof.exists(), "stale conditional-worldbook proof")
            env["MTW_CONDITIONAL_WORLDBOOK_PROOF"] = str(proof)
            args.extend(["--basetemp", backend.parent / "conditional-worldbook-data"])
        if case == PRIVATE_PLAYTEST:
            proof = backend.parent / "private-playtest-proof.ndjson"
            require(not proof.exists(), "stale private-playtest proof")
            env["MTW_PRIVATE_PLAYTEST_PROOF"] = str(proof)
            args.extend(["--basetemp", backend.parent / "private-playtest-data"])
        if case == DEV_QA_ENV_GATE:
            args.extend(["--basetemp", backend.parent / "dev-qa-env-gate-data"])
        if case == H5_RELEASE_SOD:
            proof = backend.parent / "h5-release-sod-proof.ndjson"
            require(not proof.exists(), "stale h5-release-sod proof")
            env["MTW_H5_RELEASE_SOD_PROOF"] = str(proof)
            args.extend(["--basetemp", backend.parent / "h5-release-sod-data"])
            args.insert(args.index(HERE / "isolated_guard.py") + 2, "--h5-inbox-child")
        if case == H5_ADVISOR_SOURCE_REVIEW:
            args.extend(["--basetemp", backend.parent / "h5-advisor-data"])
    if case == "journey":
        # These local fixture assets have no cloud bucket. Only substitute URL generation.
        (backend / "mtw_assets.py").write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef fixture_assets(monkeypatch):\n"
            "    monkeypatch.setattr('app.oss_client.presign_url', lambda *a, **kw: 'https://assets.invalid/qa.webp')\n",
            encoding="utf8")
        args.extend(["-p", "mtw_assets"])
    nodes = suite["pytest"] if suite else PYTEST[case]
    if case == H5_RELEASE_SOD:
        # Whole-file selection is mandatory even for older project manifests.
        # Preserve extra project tests, but never let an old node list hide new tests.
        nodes = [n for n in nodes if not n.startswith("test_h5_release.py::")]
        nodes = list(dict.fromkeys([*PYTEST[case], *nodes]))
        args.extend(["-p", "isolated_collection"])
        collected_path = backend.parent / "h5-collected.json"
        executed_path = backend.parent / "h5-executed.json"
        collection_env = dict(env, MTW_QA_COLLECTION=str(collected_path))
        collection = run([*args, "--collect-only", *("tests/" + node for node in nodes)], backend, collection_env)
        require(collection.returncode == 0 and collected_path.is_file(), "H5 test collection failed")
        collected = json.loads(collected_path.read_text(encoding="utf8"))
        require(collected and len(set(collected)) == len(collected), "missing or duplicate H5 collection")
        env = dict(env, MTW_QA_COLLECTION=str(executed_path))
    args.extend("tests/" + node for node in nodes)
    result = run(args, backend, env)
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    names = [t.get("name", "") for t in tests]
    if not (result.returncode == 0 and tests and not any(t.find(k) is not None for t in tests
            for k in ("failure", "error", "skipped"))):
        raise BackendCheckError(backend_diagnostics(case, result, tests))
    if case in FIXED_CASES:
        expected = suite["expected"] if suite else FIXED_CASES[case]
        if case == H5_RELEASE_SOD:
            require(executed_path.is_file()
                    and json.loads(executed_path.read_text(encoding="utf8")) == collected
                    and Counter(names) == Counter(node.rsplit("::", 1)[-1] for node in collected)
                    and set(H5_RELEASE_SOD_CASES) <= set(names), "incomplete H5 whole-file evidence")
        else:
            require(sorted(names) == sorted(expected), "incomplete isolated path evidence")
        details = dict(pytest=len(tests), cases=names, evidence="isolated_backend_contracts",
                       network="denied", subprocess="denied", sqlite="sandbox_only")
        if case == BROWSER_SESSION_EXCHANGE:
            details["exchange_proof"] = _validate_browser_session_proof(Path(env["MTW_BROWSER_SESSION_PROOF"]))
        if case == ACCOUNT_PROFILE:
            details["account_profile_proof"] = _validate_account_profile_proof(Path(env["MTW_ACCOUNT_PROFILE_PROOF"]))
        if case == NPC_PAYOFF_REFRESH:
            details["payoff_proof"] = _validate_npc_payoff_refresh_proof(Path(env["MTW_NPC_PAYOFF_PROOF"]))
        if case == MAP_FARE_EN:
            details["map_fare_proof"] = _validate_map_fare_en_proof(Path(env["MTW_MAP_FARE_EN_PROOF"]))
        if case == DIALOGUE_CONTINUITY:
            details["continuity_proof"] = _validate_dialogue_continuity_proof(proof)
            details.update(supplemental_only=True, browser_verified=False, live_model_verified=False)
        if case == CONDITIONAL_WORLDBOOK:
            details["worldbook_proof"] = _validate_conditional_worldbook_proof(proof)
            details.update(supplemental_only=True, browser_verified=False, live_model_verified=False)
        if case == PRIVATE_PLAYTEST:
            details["playtest_proof"] = _validate_private_playtest_proof(proof)
            details.update(supplemental_only=True, browser_verified=False)
        if case == DEV_QA_ENV_GATE:
            details.update(supplemental_only=True, browser_verified=False)
        if case == H5_RELEASE_SOD:
            details["sod_proof"] = _validate_h5_release_sod_proof(proof)
            details.update(subprocess="single_guarded_inbox_python", collection=collected,
                           collected=len(collected), executed=len(tests), coverage="whole_file")
        if case == H5_ADVISOR_SOURCE_REVIEW:
            details.update(supplemental_only=True, live_model_verified=False)
        return details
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
    }.get(case, [item.partition("::")[2] for item in nodes])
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


def run_unit(case, frontend, env, *, plan=None):
    path = frontend.parent / (case + ".json")
    files = ["tests/unit/" + f for f in (plan["suites"][case]["vitest"] if plan else VITEST[case])]
    count = run_vitest(frontend, env, files, path)
    if case == "journey":
        labels = set()
        languages = plan["fixtures"]["languages"] if plan else ("zh-CN", "zh-TW", "en")
        for lang in languages:
            messages = json.loads((frontend / qa_project.layout(frontend.parent)["messages"] / (lang + ".json")).read_text(encoding="utf8"))["hub"]
            labels.update(messages[key].strip() for key in ("homeJourneyGoal", "homeJourneyOffered"))
        require(len(labels) == 2 * len(languages) and "" not in labels, "missing or conflated quest labels")
    return {"vitest": count}


class FrontendCheckError(ValueError):
    def __init__(self, message, diagnostics):
        super().__init__(message)
        self.diagnostics = diagnostics


def frontend_diagnostics(files, result, data=None, *, reason):
    raw_output = getattr(result, "stdout", None)
    output = raw_output.decode("utf8", errors="replace") if isinstance(raw_output, bytes) else ""
    requested = [Path(f).as_posix() for f in files]
    suites = data.get("testResults", []) if isinstance(data, dict) else []
    suite_names = [Path(t.get("name", "")).as_posix() for t in suites if isinstance(t, dict)]
    missing_files = [f for f in requested if not any(name.endswith(f) for name in suite_names)]
    failed_files = [
        f for f in requested
        if any(
            isinstance(t, dict)
            and Path(t.get("name", "")).as_posix().endswith(f)
            and t.get("status") != "passed"
            for t in suites
        )
    ]
    failed_case_count = sum(
        1
        for t in suites if isinstance(t, dict)
        for a in (t.get("assertionResults") or ())
        if isinstance(a, dict) and a.get("status") != "passed"
    )
    return dict(
        reason=reason,
        exit_code=getattr(result, "returncode", None),
        report_present=isinstance(data, dict),
        requested_files=requested,
        missing_files=missing_files,
        failed_files=failed_files,
        reported_suites=len(suites),
        total_tests=data.get("numTotalTests", 0) if isinstance(data, dict) else 0,
        passed_tests=data.get("numPassedTests", 0) if isinstance(data, dict) else 0,
        failed_tests=data.get("numFailedTests", 0) if isinstance(data, dict) else 0,
        failed_case_count=failed_case_count,
        error_types=sorted(set(re.findall(
            r"\b(?:SyntaxError|TypeError|ReferenceError|RangeError|AssertionError|TestingLibraryElementError)\b",
            output,
        ))),
    )


def run_h5_advisor_source_review_frontend(frontend, env):
    files = ["tests/unit/authoring/H5Advisor.test.tsx"]
    report = frontend.parent / "h5-advisor-frontend.json"
    count = run_vitest(frontend, env, files, report, test_names=H5_ADVISOR_FRONTEND_TESTS)
    require(count == len(H5_ADVISOR_FRONTEND_TESTS), "incomplete h5-advisor frontend evidence")
    return dict(
        frontend_vitest=count,
        frontend_cases=list(H5_ADVISOR_FRONTEND_TESTS),
        frontend_file=files[0],
    )


def run_vitest(frontend, env, files, path, *, timeout=240, test_name=None, test_names=None):
    require(not (test_name and test_names), "cannot combine test_name and test_names")
    if test_names is not None:
        expected_names = list(test_names)
        require(expected_names and len(set(expected_names)) == len(expected_names),
                "invalid targeted frontend test list")
        selection = ["-t", r"^\s*(?:" + "|".join(re.escape(name) for name in expected_names) + r")$"]
    elif test_name:
        expected_names = [test_name]
        selection = ["-t", test_name]
    else:
        expected_names = None
        selection = []
    result = run(["node", "node_modules/vitest/vitest.mjs", "run", *files, *selection, "--maxWorkers=2",
                  "--reporter=json", "--outputFile", path], frontend, env, timeout=timeout)
    data = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except ValueError:
            data = None
    if result.returncode or not isinstance(data, dict):
        reason = "vitest_exit_nonzero" if result.returncode else "missing_or_invalid_report"
        raise FrontendCheckError("frontend tests failed", frontend_diagnostics(files, result, data, reason=reason))
    expected = len(expected_names) if expected_names is not None else data["numTotalTests"]
    missing = [f for f in files if not any(Path(t["name"]).as_posix().endswith(f) for t in data["testResults"])]
    if data["success"] is not True or data["numPassedTests"] != expected or expected <= 0 or missing:
        reason = "missing_requested_files" if missing else "incomplete_or_failed_tests"
        raise FrontendCheckError("incomplete frontend tests", frontend_diagnostics(files, result, data, reason=reason))
    if expected_names is not None:
        passed = [test["title"] for suite in data["testResults"] for test in suite["assertionResults"]
                  if test["status"] == "passed"]
        matched = (passed == expected_names) if test_name else (sorted(passed) == sorted(expected_names))
        if not matched:
            raise FrontendCheckError(
                "wrong targeted frontend test",
                frontend_diagnostics(files, result, data, reason="wrong_targeted_test"),
            )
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
def web_server(frontend, env, *, encounter=False, fixtures=None):
    import threading
    for argv, timeout in qa_setup.commands(frontend.parent, "frontend-assets", "assets", limit=8):
        require(run(argv, frontend, env, timeout=timeout).returncode == 0, "asset build failed")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    spec = qa_project.server(frontend.parent)
    cmd = qa_project.command(spec["frontend"], port)
    cmd[3:3] = spec["isolated_frontend_flags"]
    with isolated_web.landing_server(frontend.parent / qa_project.layout(frontend.parent)["backend"],
                                     fixtures=fixtures) as lp:
        thread = threading.Thread(target=lp.serve_forever, daemon=True)
        thread.start()
        proc = None
        try:
            proc = subprocess.Popen(cmd, cwd=frontend,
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
            if fixtures:
                routes = fixtures["warmup"]["encounter" if encounter else "default"]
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


def run_browser(case, frontend, env, url, evidence, *, plan=None):
    selected = plan["suites"][case]["browser"] if plan else isolated_web.CASES[case]
    pw = plan["playwright"] if plan else dict(config="tests/playwright/playwright.config.ts",
                                             project="desktop", timeout_ms=160000)
    titles = [title for titles in selected.values() for title in titles]
    report = frontend.parent / (case + "-browser.json")
    out = frontend.parent / (case + "-out")
    args = ["node", "node_modules/@playwright/test/cli.js", "test",
            "--config=" + pw["config"], "--project=" + pw["project"], "--workers=1",
            "--retries=0", "--timeout=" + str(pw["timeout_ms"]), "--reporter=json", "--output", out, "--grep",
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




def _npm_command():
    candidates = ("npm.cmd", "npm") if os.name == "nt" else ("npm",)
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    raise FileNotFoundError("npm executable unavailable")


def _file_sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_locked_app_cli(src, env):
    """Verify locked @doki-app/cli entry in an ephemeral snapshot without touching the repo."""
    root = src.parent
    layout = qa_project.layout(src)
    app_cli = src / layout["packages"] / layout["cli"]
    legacy_cli = src / layout["packages"] / layout["legacy_cli"]
    pkg_path = app_cli / "package.json"
    lock_path = app_cli / "package-lock.json"
    entry_path = app_cli / "doki-app.mjs"
    test_path = app_cli / "entry.test.mjs"
    legacy_pkg_path = legacy_cli / "package.json"
    for req_file in (pkg_path, lock_path, entry_path, test_path, legacy_pkg_path):
        require(req_file.is_file(), f"missing required CLI file: {req_file.name}")

    legacy_pkg = json.loads(legacy_pkg_path.read_text(encoding="utf8"))
    require(legacy_pkg.get("name") == "@dokiworlds/cli" and legacy_pkg.get("private") is True,
            "legacy @dokiworlds/cli must be marked private: true")

    app_pkg = json.loads(pkg_path.read_text(encoding="utf8"))
    locked_version = (app_pkg.get("dependencies") or {}).get("@doki-app/cli")
    require(app_pkg.get("private") is True
            and isinstance(locked_version, str)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", locked_version)
            and (app_pkg.get("scripts") or {}).get("doki-app") == "node doki-app.mjs"
            and (app_pkg.get("scripts") or {}).get("test") == "node --test entry.test.mjs",
            "locked doki-app-cli package manifest mismatch")

    lock_doc = json.loads(lock_path.read_text(encoding="utf8"))
    locked_entry = (lock_doc.get("packages") or {}).get("node_modules/@doki-app/cli")
    require(isinstance(locked_entry, dict)
            and locked_entry.get("version") == locked_version
            and isinstance(locked_entry.get("integrity"), str)
            and locked_entry["integrity"].startswith("sha512-"),
            "locked doki-app-cli lockfile mismatch")

    pkg_sha_before = _file_sha256(pkg_path)
    lock_sha_before = _file_sha256(lock_path)
    require(not (app_cli / "node_modules").exists(), "unexpected pre-existing node_modules in snapshot")

    # Fault injection: decoy global `doki-app` on PATH while local node_modules is absent.
    decoy_bin = root / "decoy-global-bin"
    decoy_bin.mkdir(mode=0o700)
    decoy_hit = root / "decoy-global-hit.txt"
    (decoy_bin / "doki-app").write_text(
        f"#!/bin/sh\necho GLOBAL_FALLBACK > \"{decoy_hit.as_posix()}\"\necho GLOBAL_FALLBACK\nexit 0\n",
        encoding="utf8",
    )
    if os.name != "nt":
        os.chmod(decoy_bin / "doki-app", 0o755)
    (decoy_bin / "doki-app.cmd").write_text(
        f"@echo off\r\necho GLOBAL_FALLBACK>\"{decoy_hit}\"\r\necho GLOBAL_FALLBACK\r\nexit /b 0\r\n",
        encoding="utf8",
    )

    isolated_home = root / "cli-home"
    isolated_home.mkdir(mode=0o700)
    xdg_dir = root / "cli-xdg"
    xdg_dir.mkdir(mode=0o700)
    decoy_path = f"{decoy_bin}{os.pathsep}{env.get('PATH', '')}"
    offline_env = dict(
        env,
        PATH=decoy_path,
        HOME=str(isolated_home),
        USERPROFILE=str(isolated_home),
        XDG_CONFIG_HOME=str(xdg_dir),
        npm_config_offline="true",
    )
    fault_proc = run(["node", str(entry_path), "--version"], isolated_home, offline_env, timeout=30)
    fault_out = (fault_proc.stdout or b"").decode("utf8", errors="replace")
    require(fault_proc.returncode != 0
            and "ERR_MODULE_NOT_FOUND" in fault_out
            and "GLOBAL_FALLBACK" not in fault_out
            and locked_version not in fault_out
            and not decoy_hit.exists(),
            "missing local dependency did not fail closed without global fallback")

    # Recovery: install exact locked dependency into ephemeral snapshot with scripts disabled.
    npm_cmd = _npm_command()
    install_env = dict(env, npm_config_audit="false", npm_config_fund="false")
    for argv, timeout in qa_setup.commands(src, "locked-app-cli", "isolated-npm", limit=2, max_timeout=180):
        if run([npm_cmd, *argv[1:]], app_cli, install_env, timeout=timeout).returncode == 0:
            install_mode = "offline_cache" if "--offline" in argv else "lockfile_integrity_ci"
            break
    else:
        raise ValueError("isolated dependency setup for @doki-app/cli failed")

    require(_file_sha256(pkg_path) == pkg_sha_before and _file_sha256(lock_path) == lock_sha_before,
            "package manifest or lockfile mutated during isolated install")
    installed_pkg_path = app_cli / "node_modules/@doki-app/cli/package.json"
    installed_bin_path = app_cli / "node_modules/@doki-app/cli/bin/doki-app"
    require(installed_pkg_path.is_file() and installed_bin_path.is_file(),
            "installed locked @doki-app/cli entrypoint missing")
    installed_pkg = json.loads(installed_pkg_path.read_text(encoding="utf8"))
    require(installed_pkg.get("name") == "@doki-app/cli" and installed_pkg.get("version") == locked_version,
            "installed @doki-app/cli version mismatch")

    # Execute the repository's own entry.test.mjs suite via npm test (sets npm_execpath on Windows/POSIX).
    suite_proc = run([npm_cmd, "test", "--silent"], app_cli, offline_env, timeout=60)
    suite_out = (suite_proc.stdout or b"").decode("utf8", errors="replace")
    expected_tests = (
        "entry runs the exact dependency version",
        "npm --prefix preserves caller paths and produces clean offline JSON",
        "invalid input keeps the CLI failure status and JSON error",
    )
    require(suite_proc.returncode == 0
            and all(name in suite_out for name in expected_tests)
            and re.search(r"\btests\s+3\b", suite_out)
            and re.search(r"\bpass\s+3\b", suite_out)
            and re.search(r"\bfail\s+0\b", suite_out)
            and not decoy_hit.exists(),
            "packages/doki-app-cli/entry.test.mjs failed or incomplete")

    # Direct offline contract checks with decoy global binary still on PATH.
    caller_dir = root / "caller-cwd"
    caller_dir.mkdir(mode=0o700)
    version_proc = run(["node", str(entry_path), "--version"], caller_dir, offline_env, timeout=30)
    version_out = (version_proc.stdout or b"").decode("utf8", errors="replace").strip()
    require(version_proc.returncode == 0 and version_out == locked_version,
            "locked entry --version mismatch")

    sample_name = "sample 1.html"
    sample_html = "<html><head></head><body>你好</body></html>"
    (caller_dir / sample_name).write_text(sample_html, encoding="utf8")
    prefix_proc = run(
        [npm_cmd, "--prefix", str(app_cli), "run", "--silent", "doki-app", "--",
         "h5", "check", sample_name, "--json"],
        caller_dir, offline_env, timeout=30,
    )
    require(prefix_proc.returncode == 0, "npm --prefix offline h5 check failed")
    prefix_report = json.loads((prefix_proc.stdout or b"").decode("utf8", errors="replace"))
    sample_bytes = len(sample_html.encode("utf8"))
    require(prefix_report.get("ok") is True and prefix_report.get("localOnly") is True
            and prefix_report.get("bytes") == sample_bytes,
            "npm --prefix offline h5 check report mismatch")

    (caller_dir / "bad.html").write_text("<head>", encoding="utf8")
    bad_proc = run(["node", str(entry_path), "h5", "check", "bad.html", "--json"],
                   caller_dir, offline_env, timeout=30)
    require(bad_proc.returncode != 0, "invalid HTML unexpectedly succeeded")
    bad_report = json.loads((bad_proc.stdout or b"").decode("utf8", errors="replace"))
    require(bad_report.get("ok") is False and bool(bad_report.get("error")),
            "invalid HTML JSON error missing")
    require(not decoy_hit.exists(), "global decoy doki-app was executed")

    return {
        "evidence": "isolated_locked_app_cli",
        "locked_package": "@doki-app/cli",
        "locked_version": locked_version,
        "legacy_cli_private": True,
        "install_mode": install_mode,
        "lockfile_unchanged": True,
        "fault_injection": {
            "missing_local_dep_exit": fault_proc.returncode,
            "missing_local_dep_error": "ERR_MODULE_NOT_FOUND",
            "global_fallback_blocked": True,
            "recovered_after_install": True,
        },
        "entry_tests": {
            "total": 3,
            "passed": 3,
            "failed": 0,
        },
        "cli_proof": {
            "version": version_out,
            "prefix_h5_check": {"ok": True, "localOnly": True, "bytes": sample_bytes},
            "invalid_html": {"exit_code": bad_proc.returncode, "ok": False, "has_error": True},
            "global_decoy_untouched": True,
        },
        "isolation": {
            "repo_mutated": False,
            "install_scripts": "ignored",
            "offline_test_execution": True,
            "ephemeral_workspace": True,
        },
    }


@contextmanager
def test_dependencies(repo, info):
    """Keep the SHA server lease while borrowing its managed test dependencies."""
    if info.get("mode") != "local":
        layout, _ = extraction_layout(repo, info["deployed_sha"])
        python = repo / layout["backend"] / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        yield python, repo / layout["frontend"] / "node_modules"
        return
    import doki_local_server as server
    live = server.ensure(repo, info["deployed_sha"])
    try:
        require(live.get("sha") == info["deployed_sha"], "managed test dependency SHA mismatch")
        python = Path(live["backend_python"])
        package = Path(live["frontend_package"])
        require(python.is_file() and package.is_file(), "managed test dependencies missing")
        yield python, package.parent / "node_modules"
    finally:
        server.release(live["lease_id"])


def prepare_matrix_python(backend, root, env, *, receipt=None):
    """Install the exact extracted lock in this disposable run, without a web stack."""
    (argv, timeout), = qa_setup.commands(backend.parent, "isolated-backend", "isolated-uv")
    uv = shutil.which(argv[0])
    require(uv is not None, "uv required for isolated matrix dependencies")
    venv = root / "matrix-venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    lock = backend / qa_project.layout(backend.parent)["backend_lock"]
    before = lock.read_bytes()
    tool_env = dict(env, UV_PROJECT_ENVIRONMENT=str(venv), UV_LINK_MODE="copy",
                    PYTHON_DOTENV_DISABLED="1")
    print("MTW_ISOLATED_PHASE backend-dependencies", flush=True)
    result = run([uv, *argv[1:]], backend, tool_env, timeout=timeout)
    require(result.returncode == 0 and python.is_file(), "locked matrix interpreter preparation failed")
    require(lock.read_bytes() == before, "matrix lock changed during setup")
    if receipt is not None:
        receipt.update(python=argv[argv.index("--python") + 1], installer="uv_frozen",
                       scope="ephemeral", frontend_started=False, timezone_source="packaged_tzdata")
    return python


def execute(repo, cases, *, expected_sha=None):
    supplement = len(cases) == 1 and cases[0] in (
        TIME_BINDING, ENCOUNTER, HANDOVER, QUEST_GATES, GUEST_PREVIEW, BROWSER_SESSION_EXCHANGE, ACCOUNT_PROFILE,
        LOCKED_APP_CLI, NPC_PAYOFF_REFRESH, H5_ADVISOR_SOURCE_REVIEW, H5_RELEASE_SOD, MAP_FARE_EN, *BACKEND_ONLY_MATRICES,
    )
    require(supplement or (cases and len(set(cases)) == len(cases) and set(cases) <= SCOPE.keys()), "invalid selection")
    require(not supplement or expected_sha, "supplement requires the tested deployment SHA")
    before = versions(repo)
    require(expected_sha is None or before["deployed_sha"] == expected_sha, "version changed before isolated checks")
    fixed = set(cases) & (set(FIXED_CASES) | {"publish-diagnostics", LOCKED_APP_CLI})
    require(not fixed or (len(cases) == 1 and expected_sha and before.get("mode") == "local"),
            "fixed paths require one case and the verified managed local deployment SHA")
    if cases in ([LOCKED_APP_CLI], ["interaction-consent"]) or (len(cases) == 1 and cases[0] in BACKEND_ONLY_MATRICES):
        return _execute(repo, cases, expected_sha=expected_sha, before=before)
    with test_dependencies(repo, before) as (python, modules):
        return _execute(repo, cases, expected_sha=expected_sha, before=before, python=python, modules=modules)


def _execute(repo, cases, *, expected_sha=None, before, python=None, modules=None):
    plan = case_plan(repo, before["deployed_sha"])
    fixtures = plan["fixtures"] if plan else None
    needs_python = cases != [LOCKED_APP_CLI]
    private_python = cases == ["interaction-consent"] or (len(cases) == 1 and cases[0] in BACKEND_ONLY_MATRICES)
    require(not needs_python or private_python or python.is_file(), "backend test interpreter missing")
    base = repo / ".yunxing/validation/evaluate-scenario"
    require(base.resolve() == base, "redirected evidence directory")
    base.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-mtw-isolated-"), dir=base))
    web = [c for c in cases if c in VITEST]
    result = dict(suite="mtw-isolated-qa-v1", version=before, environment="isolated", cases={},
                  started_at=datetime.now(timezone.utc).isoformat(), passed=False)
    if plan:
        result["case_manifest"] = policy.digest(plan)
    print("evidence", evidence, flush=True)
    with tempfile.TemporaryDirectory(prefix="run-", dir=base) as tmp:
        root = Path(tmp)
        env = clean_env(root)
        src = root / "src"
        print("MTW_ISOLATED_PHASE extract", flush=True)
        if cases == [LOCKED_APP_CLI]:
            cfg, paths = extraction_layout(repo, before["deployed_sha"])
            paths.extend(cfg["packages"] + "/" + cfg[key] for key in ("cli", "legacy_cli"))
            extract_paths(repo, src, before["deployed_sha"], [*paths, qa_setup.PATH])
        else:
            extract(repo, src, before["deployed_sha"],
                    bool(web) or bool({GUEST_PREVIEW, QUEST_GATES, LEGACY_NAME, MOBILE_PKCE_OAUTH,
                                       BROWSER_SESSION_EXCHANGE, ACCOUNT_PROFILE, NPC_PAYOFF_REFRESH,
                                       H5_ADVISOR_SOURCE_REVIEW, H5_RELEASE_SOD, MAP_FARE_EN, "interaction-consent", "loopback-assets"} & set(cases)),
                    mobile=MOBILE_PKCE_OAUTH in cases, setup=private_python or bool(web))
        layout = qa_project.layout(src)
        backend = src / layout["backend"]
        frontend = src / layout["frontend"]
        for case in cases:
            row = result["cases"][case] = dict(passed=False)
            phase = "locked-app-cli" if case == LOCKED_APP_CLI else "backend"
            try:
                if case == LOCKED_APP_CLI:
                    row.update(run_locked_app_cli(src, env))
                    row["passed"] = True
                    print(case, "cli", "passed", flush=True)
                    continue
                if private_python:
                    phase = "backend-dependencies"
                    receipt = {}
                    python = prepare_matrix_python(backend, root, env, receipt=receipt)
                    row["backend_environment"] = receipt
                    phase = "backend"
                print("MTW_ISOLATED_PHASE backend-tests", flush=True)
                row.update(run_backend(case, backend, python, env, suite=plan["suites"][case] if plan else None))
                if case == LEGACY_NAME:
                    phase = "legacy-name-components"
                    with dependencies(frontend, modules, env):
                        row.update(run_legacy_name_components(frontend, env))
                if case == MOBILE_PKCE_OAUTH:
                    phase = "mobile-pkce-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_mobile_pkce_frontend(frontend, env))
                    phase = "mobile-pkce-client"
                    row.update(run_mobile_pkce_client(src / "mobile", env))
                if case == BROWSER_SESSION_EXCHANGE:
                    phase = "browser-session-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_browser_session_frontend(frontend, env))
                if case == ACCOUNT_PROFILE:
                    phase = "account-profile-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_account_profile_frontend(frontend, env))
                if case == NPC_PAYOFF_REFRESH:
                    phase = "npc-payoff-refresh-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_npc_payoff_refresh_frontend(frontend, env))
                if case == MAP_FARE_EN:
                    phase = "map-fare-en-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_map_fare_en_frontend(frontend, env))
                if case == H5_RELEASE_SOD:
                    phase = "h5-release-sod-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_h5_release_sod_frontend(frontend, env))
                if case == H5_ADVISOR_SOURCE_REVIEW:
                    phase = "h5-advisor-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_h5_advisor_source_review_frontend(frontend, env))
                if case == "loopback-assets":
                    with dependencies(frontend, modules, env):
                        row.update(run_loopback(src, python, env))
                if case == GUEST_PREVIEW:
                    phase = "guest-preview-dependencies"
                    modules = modules
                    require((modules / "@playwright/test/package.json").is_file(),
                            "Greystone browser dependency missing")
                    phase = "guest-preview-backend-startup"
                    row.update(run_guest_preview(src, python, env, modules, row))
                if case == QUEST_GATES:
                    phase = "quest-dependencies"
                    with dependencies(frontend, modules, env):
                        phase = "quest-browser"
                        row.update(run_quest_gate_browser(src, env, evidence, row))
                if case == "interaction-consent":
                    phase = "consent-dependencies"
                    lock = _file_sha256(frontend / layout["frontend_lock"])
                    (argv, timeout), = qa_setup.commands(src, "isolated-frontend", "isolated-npm")
                    setup = run([_npm_command(), *argv[1:]], frontend, env, timeout=timeout)
                    require(setup.returncode == 0 and lock == _file_sha256(frontend / layout["frontend_lock"]),
                            "isolated UI dependencies unavailable or changed")
                    phase = "consent-browser"
                    row["browser"] = run_consent_browser(src, env, evidence)
                    row["evidence"] = "isolated_http_and_browser_replay"
                if case not in web:
                    row["passed"] = True
            except Exception as exc:
                code = row.get("phase", phase) + ":" + type(exc).__name__
                if isinstance(exc, qa_setup.SetupError):
                    row["setup_error"] = str(exc)
                if isinstance(exc, BackendCheckError):
                    row["backend_diagnostics"] = exc.diagnostics
                if isinstance(exc, FrontendCheckError):
                    row["frontend_diagnostics"] = exc.diagnostics
                row.setdefault("failure", code)
                row.setdefault("failures", []).append(code)
            print(case, "backend", row.get("failure", row.get("pytest")), flush=True)
        if web:
            with dependencies(frontend, modules, env):
                if cases == [ENCOUNTER]:
                    isolated_web.prepare_encounter(frontend)
                else:
                    isolated_web.prepare(frontend, fixtures=fixtures)
                for case in web:
                    try:
                        result["cases"][case].update(run_unit(case, frontend, env, plan=plan))
                    except Exception as exc:
                        code = "unit:" + type(exc).__name__
                        if isinstance(exc, FrontendCheckError):
                            result["cases"][case]["frontend_diagnostics"] = exc.diagnostics
                        result["cases"][case].setdefault("failure", code)
                        result["cases"][case].setdefault("failures", []).append(code)
                with web_server(frontend, env, encounter=cases == [ENCOUNTER], fixtures=fixtures) as url:
                    for case in web:
                        row = result["cases"][case]
                        try:
                            row.update(run_browser(case, frontend, env, url, evidence, plan=plan))
                            if case == ENCOUNTER:
                                row["evidence"] = "isolated_preview_and_http_fixture"
                            row["passed"] = "failure" not in row
                        except Exception as exc:
                            code = "browser:" + type(exc).__name__
                            row.setdefault("failure", code)
                            row.setdefault("failures", []).append(code)
                        print(case, row.get("failure", "passed"), flush=True)
    try:
        after = versions(repo)
        require(after == before, "version changed during isolated checks")
    except Exception as exc:
        result.update(passed=False, eligible_for_acceptance=False, verification_failure=type(exc).__name__,
                      finished_at=datetime.now(timezone.utc).isoformat())
        save(evidence / "failure.json", result)
        raise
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


def run_consent_browser(src, env, evidence):
    frontend = src / "frontend"
    page = frontend / "mtw-consent"
    page.mkdir()
    for decision in ("agree", "refuse"):
        shutil.copyfile(src / "consent-data" / (decision + ".json"), page / (decision + ".json"))
    (page / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">'
        '<div id="root"></div><script type="module" src="./preview.tsx"></script>', encoding="utf8")
    (page / "preview.tsx").write_text(CONSENT_PAGE, encoding="utf8")
    script = frontend / "mtw-consent.mjs"
    with script.open("xb") as output:
        output.write((HERE / "isolated_consent.mjs").read_bytes())
    proc = run(["node", script, evidence], frontend, env, timeout=150)
    if proc.returncode:
        raise ValueError("isolated consent UI did not match server decisions")
    result = json.loads(proc.stdout.splitlines()[-1])
    require(result == dict(surface="OperationWindow", transport="isolated_http_replay", agree="confirmed",
                           refuse="blocked", console_errors=[], unexpected_http=[]), "incomplete consent UI evidence")
    return result


CONSENT_PAGE = r"""
import {useState} from 'react'
import {createRoot} from 'react-dom/client'
import {NextIntlClientProvider} from 'next-intl'
import messages from '@/../messages/en.json'
import {createContentRegistry} from '@/free-roam/registry'
import {OperationWindow} from '@/free-roam/ui/extensions/operations/OperationWindow'
import {setActivePackId, setActiveSaveSlot} from '@/lib/game-api'
import agree from './agree.json'
import refuse from './refuse.json'

const f = location.search === '?agree' ? agree : refuse
const registry = createContentRegistry(f.pack)
setActivePackId(f.pack.packId)
setActiveSaveSlot(1)
const action = {id:f.aid, targetId:f.npc, label:f.initial.action.label,
  payload:{kind:'operation',version:1,verb:'request'}, conditions:[], effects:[], failure_effects:[]}
function Scenario() {
  const [state, setState] = useState(f.before)
  const [commands, setCommands] = useState([])
  return <NextIntlClientProvider locale="en" messages={messages}>
    <output data-testid="commands">{JSON.stringify(commands)}</output>
    <OperationWindow action={action} registry={registry} state={state}
      onCommand={async cmd => setCommands(old => [...old,cmd])}
      onRefresh={async () => setState(f.after)} onClose={()=>{}} onOption={()=>{}} />
  </NextIntlClientProvider>
}
createRoot(document.getElementById('root')).render(<Scenario/>)
"""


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

DOKI_330_CASE = "doki-330-pinned-draft-replay"
DOKI_330_ISSUE = "01a2bc00-7d3a-71b4-99e4-d44625256c72"
DOKI_330_IDENTIFIER = "DOKI-330"
DOKI_330_SLOT = 1
DOKI_330_PACK_ID = "proj_dbf8560c00d89294"
DOKI_330_VERSION_ID = "pv_566deca815bd47a7a736d2e45660d28a"
DOKI_330_BASE = "75cdc85b27d87e172c103c340d1198c30a7fc1e5"
DOKI_330_TREE = "dd33ad550c698fc467d50189423e61e08ea007a8"
DOKI_330_REVEAL_BEAT = "The lantern mark confirms the route during the night watch."
DOKI_330_TEST = "test_doki_330_pinned_draft_replay"
_RELEASE_CACHE_MAX_BYTES = 32 * 1024 * 1024

DOKI_321_ISSUE = "01a2bbdd-69fb-7701-a431-fc5adbc60525"
DOKI_321_IDENTIFIER = "DOKI-321"
DOKI_321_SLOT = 2
DOKI_321_SAVE_SLOT = 2
DOKI_321_TITLE = "退票單上的妹妹"
DOKI_321_BASE = "07aab06e836486a7c588051617b9f89eb364da0b"
DOKI_321_TREE = "ec7402d51601924fd755185388606af52171b6c8"
DOKI_321_CHANGED_FILES = (
    "frontend/src/free-roam/hooks/useDispatchAction.ts",
    "frontend/tests/unit/components/HomeTab.test.tsx",
)

DOKI_330_REPLAY_TEST = r"""
from copy import deepcopy
from io import BytesIO
import json
import os
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient

from app.creator.library import local_release_cache
from app.main import create_app
from app.storage import Pack, PackVersion
from tests.creator.auth import creator_auth_headers
from tests.creator.test_v3_framework_deck_preview_swr import _install_memory_oss


def _error_code(resp):
    body = resp.json()
    detail = body.get("detail")
    if isinstance(detail, dict):
        return detail.get("code")
    return body.get("code")


def _by_kind(payload, kind):
    return {
        row["id"]: row
        for row in (payload.get("entities") or [])
        if isinstance(row, dict) and row.get("kind") == kind and isinstance(row.get("id"), str)
    }


def _npc_snapshot(entities):
    fields = ("name", "role", "dialogue", "boundary", "pronouns", "player_relationship", "persona", "attributes")
    return {nid: {k: row.get(k) for k in fields if k in row} for nid, row in entities.items()}


def _room_snapshot(entities):
    return {rid: {k: row.get(k) for k in ("name", "description") if k in row} for rid, row in entities.items()}


def _bond_snapshot(entities):
    fields = ("a", "b", "bond_kind", "label", "spread_bp", "public_label", "private_label")
    return {bid: {k: row.get(k) for k in fields if k in row} for bid, row in entities.items()}


def _seed_pinned(app, objects, snapshot_dir: Path, meta: dict, user_id: int):
    pack_id = meta["packId"]
    version_id = meta["versionId"]
    pack_bytes = (snapshot_dir / "pack.json").read_bytes()
    source_bytes = (snapshot_dir / "source.zip").read_bytes()
    assets_bytes = (snapshot_dir / "assets.json").read_bytes()
    compiled = json.loads(pack_bytes)
    with ZipFile(BytesIO(source_bytes)) as zf:
        ckpt_bytes = zf.read("authoring-checkpoint.json")
    assert compiled["packId"] == pack_id
    assert compiled["contentHash"] == meta["expectedContentHash"]

    compiled_key = f"packs/{pack_id}/releases/{version_id}/pack.json"
    source_key = f"packs/{pack_id}/releases/{version_id}/source.zip"
    manifest_key = f"packs/{pack_id}/releases/{version_id}/assets.json"
    ckpt_key = f"packs/{pack_id}/releases/{version_id}/authoring-checkpoint.json"
    objects[compiled_key] = pack_bytes
    objects[source_key] = source_bytes
    objects[manifest_key] = assets_bytes
    objects[ckpt_key] = ckpt_bytes

    title = ((compiled.get("manifest") or {}).get("presentation") or {}).get("campaign_title") or pack_id
    with app.state.sessions.begin() as db:
        db.add(Pack(
            id=pack_id,
            title=title,
            description="Isolated pinned snapshot",
            visibility="private",
            owner_user_id=user_id,
            draft_version_id=version_id,
        ))
        db.flush()
        db.add(PackVersion(
            id=version_id,
            pack_id=pack_id,
            content_version=compiled.get("contentVersion") or "1.0.0",
            status="draft",
            source_object_key=source_key,
            compiled_object_key=compiled_key,
            manifest_object_key=manifest_key,
            content_hash=compiled["contentHash"],
            release_hash="mtw-isolated-pinned-release",
            created_by=user_id,
            metadata_json=json.dumps({
                "revision": 1,
                "actionRulesVersion": 3,
                "authoringCheckpointObjectKey": ckpt_key,
                "presentation": (compiled.get("manifest") or {}).get("presentation") or {},
            }, ensure_ascii=False),
        ))


def test_doki_330_pinned_draft_replay(tmp_path, monkeypatch):
    mode = os.environ["MTW_DOKI_330_MODE"]
    snapshot_dir = Path(os.environ["MTW_DOKI_330_SNAPSHOT"])
    proof_path = Path(os.environ["MTW_DOKI_330_PROOF"])
    meta = json.loads((snapshot_dir / "meta.json").read_text(encoding="utf-8"))
    pack_id = meta["packId"]
    version_id = meta["versionId"]
    reveal_beat = meta["revealBeat"]

    monkeypatch.setattr(local_release_cache, "load", lambda *_a, **_kw: None)
    monkeypatch.setattr(local_release_cache, "store", lambda *_a, **_kw: None)
    objects = _install_memory_oss(monkeypatch)
    app = create_app(f"sqlite:///{(tmp_path / f'{mode}.db').as_posix()}")
    user_id = 330_000_001
    _seed_pinned(app, objects, snapshot_dir, meta, user_id)
    headers = creator_auth_headers(app, user_id=user_id)

    with TestClient(app, headers=headers) as client:
        before_preview_resp = client.get(f"/api/creator/packs/{pack_id}/deck-preview")
        assert before_preview_resp.status_code == 200
        before_preview = before_preview_resp.json()
        assert before_preview["versionId"] == version_id
        assert before_preview["contentHash"] == meta["expectedContentHash"]

        before_full_resp = client.get(f"/api/creator/packs/{pack_id}")
        assert before_full_resp.status_code == 200
        before_full = before_full_resp.json()
        assert before_full["versionId"] == version_id

        fw_resp = client.get(f"/api/creator/packs/{pack_id}/v3-framework")
        assert fw_resp.status_code == 200
        fw = fw_resp.json()
        assert fw["editable"] is True
        assert fw["baseline"] == meta["expectedBaseline"]
        qts = fw["toolFramework"].get("questTransitions") or []
        room_visited_indices = [i for i, row in enumerate(qts) if row.get("conditionKind") == "room_visited"]
        assert len(room_visited_indices) >= 1

        edited_fw = deepcopy(fw["toolFramework"])
        tools = edited_fw["tools"]
        lantern = next(t for t in tools if t.get("id") == "inspect_lantern")
        lantern["revealBeat"] = reveal_beat

        put_resp = client.put(f"/api/creator/packs/{pack_id}/v3-framework", json={
            "baseline": fw["baseline"],
            "toolFramework": edited_fw,
        })

        if mode == "base":
            assert put_resp.status_code == 422
            code = _error_code(put_resp)
            assert code == "creator_v3_framework_invalid"
            with proof_path.open("x", encoding="utf-8") as stream:
                json.dump({
                    "mode": "base",
                    "putStatus": put_resp.status_code,
                    "errorCode": code,
                    "roomVisitedTransitions": len(room_visited_indices),
                    "toolCount": len(tools),
                }, stream)
            return

        assert mode == "candidate"
        assert put_resp.status_code == 200
        put_data = put_resp.json()
        new_vid = put_data["versionId"]
        assert new_vid and new_vid != version_id
        assert put_data.get("requiresValidation") is False

        # Verify all 4 readback surfaces preserve NPCs, rooms, relationships, title, and all other tools.
        after_preview = client.get(f"/api/creator/packs/{pack_id}/deck-preview")
        assert after_preview.status_code == 200
        p_after = after_preview.json()
        assert p_after["versionId"] == new_vid

        after_full = client.get(f"/api/creator/packs/{pack_id}")
        assert after_full.status_code == 200
        f_after = after_full.json()
        assert f_after["versionId"] == new_vid

        for before_doc, after_doc in ((before_preview, p_after), (before_full, f_after)):
            assert _npc_snapshot(_by_kind(after_doc, "npc")) == _npc_snapshot(_by_kind(before_doc, "npc"))
            assert _room_snapshot(_by_kind(after_doc, "room")) == _room_snapshot(_by_kind(before_doc, "room"))
            assert _bond_snapshot(_by_kind(after_doc, "npc_bond")) == _bond_snapshot(_by_kind(before_doc, "npc_bond"))
            assert (after_doc["manifest"]["presentation"]["campaign_title"]
                    == before_doc["manifest"]["presentation"]["campaign_title"])
            before_tools = {t["id"]: t for t in before_doc["manifest"]["tools"]}
            after_tools = {t["id"]: t for t in after_doc["manifest"]["tools"]}
            assert set(after_tools) == set(before_tools)
            for tid, b_tool in before_tools.items():
                a_tool = after_tools[tid]
                if tid == "inspect_lantern":
                    assert a_tool.get("revealBeat") == reveal_beat
                    assert {k: v for k, v in a_tool.items() if k != "revealBeat"} == {
                        k: v for k, v in b_tool.items() if k != "revealBeat"
                    }
                else:
                    assert a_tool == b_tool

        gf_story = client.get(f"/api/creator/packs/{pack_id}/generated-fields/story")
        gf_chars = client.get(f"/api/creator/packs/{pack_id}/generated-fields/characters")
        gf_locs = client.get(f"/api/creator/packs/{pack_id}/generated-fields/locations")
        assert gf_story.status_code == 200 and gf_chars.status_code == 200 and gf_locs.status_code == 200
        assert gf_story.json()["fields"]["toolFramework"] == edited_fw

        with app.state.sessions() as db:
            final_ver = db.get(PackVersion, db.get(Pack, pack_id).draft_version_id)
            assert final_ver.id == new_vid
            final_meta = json.loads(final_ver.metadata_json or "{}")
            with ZipFile(BytesIO(objects[final_ver.source_object_key])) as zf:
                zip_ckpt = json.loads(zf.read("authoring-checkpoint.json"))
            oss_ckpt = json.loads(objects[final_meta["authoringCheckpointObjectKey"]])
        assert zip_ckpt == oss_ckpt
        assert zip_ckpt["stages"]["toolFramework"] == edited_fw
        assert any(r.get("conditionKind") == "room_visited" for r in zip_ckpt["stages"]["toolFramework"]["questTransitions"])

        # Negative guards: stale baseline -> 409; mutated room_visited transition -> 422.
        stale_resp = client.put(f"/api/creator/packs/{pack_id}/v3-framework", json={
            "baseline": fw["baseline"],
            "toolFramework": edited_fw,
        })
        assert stale_resp.status_code == 409 and _error_code(stale_resp) == "creator_fields_stale"

        fw_fresh = client.get(f"/api/creator/packs/{pack_id}/v3-framework").json()
        mutated_fw = deepcopy(fw_fresh["toolFramework"])
        mutated_fw["questTransitions"][room_visited_indices[0]]["target"] = "room_mutated_invalid"
        bad_tr_resp = client.put(f"/api/creator/packs/{pack_id}/v3-framework", json={
            "baseline": fw_fresh["baseline"],
            "toolFramework": mutated_fw,
        })
        assert bad_tr_resp.status_code == 422 and _error_code(bad_tr_resp) == "creator_v3_framework_invalid"

        # NPC identity omission & explicit clear across V3 recompile on the original sample.
        npc_map = _by_kind(f_after, "npc")
        assert npc_map
        target_id = next(
            (nid for nid, row in npc_map.items()
             if any(row.get(k) for k in ("pronouns", "player_relationship", "persona"))),
            next(iter(npc_map)),
        )
        target_row = npc_map[target_id]
        raw_attrs = target_row.get("attributes") if isinstance(target_row.get("attributes"), dict) else {}
        attrs = {
            k: raw_attrs[k] if type(raw_attrs.get(k)) is int and 1 <= raw_attrs[k] <= 10 else 2
            for k in ("STR", "DEX", "INT", "CHA")
        }
        seed_patch = {"id": target_id, "attributes": attrs}
        if not target_row.get("pronouns"):
            seed_patch["pronouns"] = "they/them"
        if not target_row.get("player_relationship"):
            seed_patch["player_relationship"] = "Night watch ally"
        if not target_row.get("persona"):
            seed_patch["persona"] = "Careful archivist keeping watch."
        if len(seed_patch) > 2:
            assert client.patch(f"/api/creator/packs/{pack_id}/npcs", json={"npcs": [seed_patch]}).status_code == 200
            target_row = _by_kind(client.get(f"/api/creator/packs/{pack_id}").json(), "npc")[target_id]
        exp_pronouns = target_row["pronouns"]
        exp_rel = target_row["player_relationship"]
        exp_persona = target_row["persona"]

        # 1) Omit identity fields in PATCH /npcs, then recompile via PUT /v3-framework (with quests).
        omit_patch = client.patch(f"/api/creator/packs/{pack_id}/npcs", json={
            "npcs": [{"id": target_id, "attributes": attrs, "role": "Night watch archivist"}],
        })
        assert omit_patch.status_code == 200
        fw_omit = client.get(f"/api/creator/packs/{pack_id}/v3-framework").json()
        edited_omit = deepcopy(fw_omit["toolFramework"])
        next(t for t in edited_omit["tools"] if t.get("id") == "inspect_lantern")["revealBeat"] = (
            "The lantern mark confirms the side route at dusk."
        )
        omit_body = {"baseline": fw_omit["baseline"], "toolFramework": edited_omit}
        if "quests" in fw_omit:
            omit_body["quests"] = fw_omit["quests"]
        put_omit = client.put(f"/api/creator/packs/{pack_id}/v3-framework", json=omit_body)
        assert put_omit.status_code == 200

        for url in (f"/api/creator/packs/{pack_id}/deck-preview", f"/api/creator/packs/{pack_id}"):
            row = _by_kind(client.get(url).json(), "npc")[target_id]
            assert row.get("pronouns") == exp_pronouns
            assert row.get("player_relationship") == exp_rel
            assert row.get("persona") == exp_persona
        npc_ids_order = list(_by_kind(client.get(f"/api/creator/packs/{pack_id}").json(), "npc"))
        target_idx = npc_ids_order.index(target_id)
        gf_c_omit = client.get(f"/api/creator/packs/{pack_id}/generated-fields/characters").json()["fields"]["characters"]["npcs"][target_idx]
        assert gf_c_omit.get("pronouns") == exp_pronouns
        assert gf_c_omit.get("playerRelationship") == exp_rel
        assert gf_c_omit.get("persona") == exp_persona

        # 2) Explicitly clear player_relationship & persona, then recompile via PUT /v3-framework.
        clear_patch = client.patch(f"/api/creator/packs/{pack_id}/npcs", json={
            "npcs": [{"id": target_id, "attributes": attrs, "player_relationship": "", "persona": ""}],
        })
        assert clear_patch.status_code == 200
        fw_clear = client.get(f"/api/creator/packs/{pack_id}/v3-framework").json()
        edited_clear = deepcopy(fw_clear["toolFramework"])
        next(t for t in edited_clear["tools"] if t.get("id") == "inspect_lantern")["revealBeat"] = (
            "The lantern mark confirms the watch route at dawn."
        )
        clear_body = {"baseline": fw_clear["baseline"], "toolFramework": edited_clear}
        if "quests" in fw_clear:
            clear_body["quests"] = fw_clear["quests"]
        put_clear = client.put(f"/api/creator/packs/{pack_id}/v3-framework", json=clear_body)
        assert put_clear.status_code == 200

        for url in (f"/api/creator/packs/{pack_id}/deck-preview", f"/api/creator/packs/{pack_id}"):
            row = _by_kind(client.get(url).json(), "npc")[target_id]
            assert row.get("pronouns") == exp_pronouns
            assert "player_relationship" not in row
            assert "persona" not in row
        gf_c_clear = client.get(f"/api/creator/packs/{pack_id}/generated-fields/characters").json()["fields"]["characters"]["npcs"][target_idx]
        assert gf_c_clear.get("pronouns") == exp_pronouns
        assert "playerRelationship" not in gf_c_clear
        assert "persona" not in gf_c_clear

        with app.state.sessions() as db:
            clear_ver = db.get(PackVersion, db.get(Pack, pack_id).draft_version_id)
            with ZipFile(BytesIO(objects[clear_ver.source_object_key])) as zf:
                clear_ckpt = json.loads(zf.read("authoring-checkpoint.json"))
        ckpt_npc = clear_ckpt["stages"]["characters"]["npcs"][target_idx]
        assert ckpt_npc.get("pronouns") == exp_pronouns
        assert "playerRelationship" not in ckpt_npc
        assert "persona" not in ckpt_npc

        with proof_path.open("x", encoding="utf-8") as stream:
            json.dump({
                "mode": "candidate",
                "putStatus": put_resp.status_code,
                "newVersionId": new_vid,
                "toolCount": len(tools),
                "onlyInspectLanternRevealBeatChanged": True,
                "preservedEntities": {"npcs": True, "rooms": True, "relationships": True, "title": True},
                "readbacksMatched": ["deck_preview", "full_pack", "generated_fields", "exported_checkpoint"],
                "modifiedTransitionRejected422": True,
                "staleBaselineRejected409": True,
                "npcOmitPreservedAfterRecompile": True,
                "npcExplicitClearPersistedAfterRecompile": True,
            }, stream)
"""


def _release_cache_path(snapshot_dir: Path, key: str, *, local_app_data: str | None = None) -> Path:
    workspace_root = Path(snapshot_dir).resolve()
    identity = hashlib.sha256(f"{workspace_root}\0{key}".encode()).hexdigest()
    lad = os.getenv("LOCALAPPDATA") if local_app_data is None else local_app_data
    if os.name == "nt" and lad:
        return Path(lad) / "DokiWorlds" / "release-cache-v1" / f"{identity}.bin"
    return workspace_root / ".local" / "release-cache-v1" / f"{identity}.bin"


def _read_verified_cache_entry(path: Path) -> tuple[bytes, str]:
    require(path.is_file() and not path.is_symlink() and not getattr(path, "is_junction", lambda: False)(),
            "pinned release cache entry missing or redirected")
    st = os.lstat(path)
    require(stat.S_ISREG(st.st_mode) and 32 < st.st_size <= _RELEASE_CACHE_MAX_BYTES + 32,
            "pinned release cache entry size invalid")
    raw = path.read_bytes()
    digest, data = raw[:32], raw[32:]
    actual = hashlib.sha256(data)
    require(secrets.compare_digest(actual.digest(), digest), "pinned release cache digest mismatch")
    return data, actual.hexdigest()


def load_pinned_release_snapshot(
    snapshot_dir: Path,
    *,
    pack_id: str,
    version_id: str,
    expected_baseline: str,
    expected_content_hash: str,
    local_app_data: str | None = None,
) -> tuple[dict[str, bytes], dict[str, str]]:
    """Load the exact pinned version blobs from local_release_cache and verify hashes against live backend."""
    require(pack_id == DOKI_330_PACK_ID and version_id == DOKI_330_VERSION_ID,
            "unsupported pack or version for pinned snapshot")
    require(re.fullmatch(r"[0-9a-f]{64}", expected_baseline)
            and re.fullmatch(r"[0-9a-f]{64}", expected_content_hash),
            "invalid expected hashes")
    blobs: dict[str, bytes] = {}
    digests: dict[str, str] = {}
    for name in ("pack.json", "source.zip", "assets.json"):
        key = f"packs/{pack_id}/releases/{version_id}/{name}"
        data, sha = _read_verified_cache_entry(
            _release_cache_path(snapshot_dir, key, local_app_data=local_app_data)
        )
        blobs[name] = data
        digests[name] = sha

    canonical = json.dumps(
        [version_id, digests["source.zip"], digests["pack.json"], digests["assets.json"]],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    computed_baseline = hashlib.sha256(canonical).hexdigest()
    require(secrets.compare_digest(computed_baseline, expected_baseline), "pinned snapshot baseline hash mismatch")

    compiled = json.loads(blobs["pack.json"])
    require(isinstance(compiled, dict) and compiled.get("packId") == pack_id
            and secrets.compare_digest(str(compiled.get("contentHash") or ""), expected_content_hash),
            "pinned compiled pack identity or content hash mismatch")
    assets = json.loads(blobs["assets.json"])
    require(isinstance(assets, dict) and assets.get("packId") in (None, pack_id),
            "pinned assets manifest identity mismatch")

    with zipfile.ZipFile(io.BytesIO(blobs["source.zip"])) as zf:
        for entry in zf.infolist():
            epath = Path(entry.filename)
            require(not epath.is_absolute() and ".." not in epath.parts
                    and not (entry.external_attr >> 16) & 0o170000 == 0o120000,
                    "unsafe source archive entry")
        require("authoring-checkpoint.json" in zf.namelist(), "missing authoring-checkpoint.json in pinned source")
        ckpt_bytes = zf.read("authoring-checkpoint.json")
    checkpoint = json.loads(ckpt_bytes)
    require(isinstance(checkpoint, dict) and checkpoint.get("packId") == pack_id,
            "pinned authoring checkpoint identity mismatch")

    hashes = {
        "baseline": computed_baseline,
        "contentHash": expected_content_hash,
        "packSha256": digests["pack.json"],
        "sourceSha256": digests["source.zip"],
        "assetsSha256": digests["assets.json"],
        "checkpointSha256": hashlib.sha256(ckpt_bytes).hexdigest(),
    }
    return blobs, hashes


def stage2_replay_for(repository, branch, issue):
    """Explicit adapter registration. An issue cannot select a different runner or private resource."""
    return {(DOKI, "dev", DOKI_330_ISSUE): DOKI_330_CASE}.get((repository, branch, issue))


def authorize_doki_330_pinned(request: dict):
    """Bind DOKI-330 pinned snapshot replay strictly to its ticket, active Verify Run, slot 1, lease, and reviewed tree."""
    import doki_local_server as server
    import doki_story
    from dispatch_runtime import verify_worker_claim
    from issue_workspace import validate_record, workspace_policy
    import multica_api as api
    from native_contract import parse_candidate, scope_digest
    from project_rsi import obj, scoped

    allowed_keys = {
        "action", "issue", "run", "repo", "sha", "slot", "user", "origin", "lease", "pid",
        "packId", "versionId", "baseSha", "tree", "baseline", "contentHash", "nonce",
    }
    require(isinstance(request, dict) and set(request) == allowed_keys, "invalid pinned replay request fields")
    require(request["action"] in ("pinned_replay", "confirm_pinned_replay")
            and request["issue"] == DOKI_330_ISSUE
            and type(request["slot"]) is int and request["slot"] == DOKI_330_SLOT
            and request["packId"] == DOKI_330_PACK_ID
            and request["versionId"] == DOKI_330_VERSION_ID
            and request["baseSha"] == DOKI_330_BASE
            and request["tree"] == DOKI_330_TREE
            and re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", str(request["run"]))
            and re.fullmatch(r"[0-9a-f]{40}", str(request["sha"]))
            and re.fullmatch(r"[0-9a-f]{32}", str(request["lease"]))
            and type(request["pid"]) is int and request["pid"] > 0
            and isinstance(request["user"], str) and request["user"].isdigit()
            and re.fullmatch(r"[0-9a-f]{64}", str(request["baseline"]))
            and re.fullmatch(r"[0-9a-f]{64}", str(request["contentHash"]))
            and re.fullmatch(r"[0-9a-f]{64}", str(request["nonce"])),
            "pinned replay scope mismatch")

    home = server.installed_home(__file__)
    state = server._home_state()
    require(home and state and (state["repository"], state["branch"]) == (DOKI, "dev")
            and not os.getenv("MTW_DOKI_QA_ORIGIN") and not os.getenv("MTW_DOKI_LOCAL_SERVER_DIR"),
            "managed local dev environment required")
    repo = Path(state["repo_dir"]).resolve()
    require(Path(request["repo"]).resolve() == repo and repository_id(repo) == DOKI, "repository mismatch")
    require(os.getenv("MULTICA_WORKSPACE_ID", state["workspace"]) == state["workspace"]
            and os.getenv("MULTICA_TASK_ID", request["run"]) == request["run"],
            "task or workspace identity mismatch")

    @api.restore_api_context
    def verify_claim_and_worktree():
        api.workspace_id.set(state["workspace"])
        api.profile.set(state.get("profile") or None)
        with api.uncached_reads():
            from native_verify import VERIFY_STAGES
            import stage2_acceptance as stage2
            original = api.cli("issue", "get", DOKI_330_ISSUE)
            stage = obj(original.get("metadata", {}).get("mtw_native_claim")).get("stage")
            require(stage in ("mtw:verify:stage-1", stage2.STAGE), "acceptance ticket required")
            item, meta, claim, labels, run = verify_worker_claim(
                api.cli, DOKI_330_ISSUE, roles=("verify",), stage=stage, issue=original,
                workspace=state["workspace"], project=state["project"],
                scope=scope_digest(state), forbid_result=True, expected_run_id=request["run"],
            )
            require(labels & VERIFY_STAGES == {stage} and claim["stage"] == stage
                    and scoped(item, state) and item.get("identifier") == DOKI_330_IDENTIFIER
                    and claim.get("agent") in state["verify"] and claim.get("run_id") == run,
                    "DOKI-330 verify ownership mismatch")
            pf = obj(meta.get("mtw_native_preflight"))
            require(pf.get("ticket") == claim["ticket"] and pf.get("status") == "ready"
                    and pf.get("agent") == claim["agent"], "verify preflight not ready")
            active = api.cli("issue", "runs", DOKI_330_ISSUE, "--active")
            require(len(active) == 1 and active[0].get("id") == run and active[0].get("status") == "running"
                    and active[0].get("agent_id") == claim["agent"] and active[0].get("issue_id") == DOKI_330_ISSUE
                    and active[0].get("workspace_id") == state["workspace"], "active verify run mismatch")
            binding_path = home / "project-rsi-binding.json"
            daemon_id = (api.load(binding_path).get("daemon") if binding_path.is_file()
                         else api.cli("daemon", "status").get("daemon_id"))
            common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            record = obj(meta.get("mtw_issue_workspace"))
            worktree = validate_record(record, workspace_policy(repo, state, common), DOKI_330_ISSUE,
                                       daemon_id, identifier=DOKI_330_IDENTIFIER)
            require(worktree.resolve() == worktree and record["state"] == "ready"
                    and record["base_sha"] == DOKI_330_BASE and repository_id(worktree) == DOKI
                    and Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
                    == Path(common).resolve(), "issue worktree identity mismatch")
            if stage == stage2.STAGE:
                target, receipt = stage2.authorize_replay(home, state, item, claim, worktree, DOKI_330_CASE)
                require(target["base"] == DOKI_330_BASE and target["reviewed_tree"] == DOKI_330_TREE
                        and target["tip"] == request["sha"], "pinned review or deployment changed")
                return worktree, (target, receipt)

            require(request["action"] == "pinned_replay", "unexpected first-stage confirmation")
            cand = parse_candidate(meta.get("mtw_candidate"))
            files = obj(meta.get("mtw_candidate_files"))
            require(cand and cand["tree"] == DOKI_330_TREE and cand["base"] == cand["head"] == DOKI_330_BASE
                    and cand["merge"] == cand["remote"] == "-" and files.get("candidate") == cand["raw"]
                    and meta.get("mtw_review_input") == meta.get("mtw_reviewed") == claim.get("input")
                    and str(claim.get("input")).endswith(":" + cand["raw"])
                    and not any(k in meta for k in ("mtw_pr", "mtw_merged", "mtw_published", "mtw_delivery",
                                                    "mtw_merge_request", "mtw_human_action", "mtw_native_handoff")),
                    "reviewed candidate metadata mismatch")
            require(git(worktree, "branch", "--show-current") == record["branch"]
                    and git(worktree, "rev-parse", "HEAD") == DOKI_330_BASE
                    and git(worktree, "cat-file", "-t", DOKI_330_TREE) == "tree"
                    and not git(worktree, "diff", "--cached", "--name-only", DOKI_330_TREE, "--")
                    and not git(worktree, "diff", "--name-only", "--")
                    and not git(worktree, "ls-files", "--others", "--exclude-standard"),
                    "issue worktree does not match reviewed candidate tree")
            changed = git(worktree, "diff", "--name-only", "--no-renames",
                          DOKI_330_BASE, DOKI_330_TREE, "--").splitlines()
            require(sorted(changed) == sorted(files["files"]), "candidate file list mismatch")
            require(git(repo, "merge-base", DOKI_330_BASE, request["sha"]) == DOKI_330_BASE
                    and not git(repo, "diff", "--name-only", DOKI_330_BASE, request["sha"], "--", *changed),
                    "candidate files drifted on dev")
            return worktree, None

    worktree, replay = verify_claim_and_worktree()
    sha = request["sha"]
    root = server.server_root()
    inst = (server._read_state_checked(root) or {}).get("instances", {}).get(sha)
    require(isinstance(inst, dict), "managed local server instance unavailable")
    lease = server._active_leases(inst, time.time()).get(request["lease"])
    require(lease and lease.get("holder_pid") == request["pid"] and inst.get("sha") == sha
            and server._instance_alive(inst, sha)
            and request["origin"] == f"http://127.0.0.1:{inst['frontend_port']}",
            "managed local server lease invalid")
    snapshot = root / "snapshots" / sha
    require(snapshot.resolve() == snapshot == Path(inst["snapshot_dir"]).resolve()
            and (snapshot / ".mtw-snapshot-ready").read_text(encoding="ascii").strip() == sha,
            "managed local server snapshot invalid")
    version = qa_versions(repo)
    require(version.get("mode") == "local" and version["deployed_sha"] == version["catalog_sha"] == sha,
            "local dev deployment SHA mismatch")
    doki_story.verify_slot(request)
    return repo, worktree, snapshot, replay


def run_doki_330_pinned_replay(
    worktree: Path,
    repo: Path,
    blobs: dict[str, bytes],
    hashes: dict[str, str],
    *,
    expected_baseline: str,
    expected_content_hash: str,
    target=None,
) -> dict:
    """The review tree is never used as an executable stage-two target."""
    ref = target["target"] if target else DOKI_330_TREE
    python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "backend test interpreter missing")
    with tempfile.TemporaryDirectory(prefix="mtw-doki330-pinned-") as tmp:
        root = Path(tmp).resolve()
        snap_dir = root / "snapshot"
        snap_dir.mkdir(mode=0o700)
        for name in ("pack.json", "source.zip", "assets.json"):
            (snap_dir / name).write_bytes(blobs[name])
        (snap_dir / "meta.json").write_text(json.dumps({
            "packId": DOKI_330_PACK_ID,
            "versionId": DOKI_330_VERSION_ID,
            "expectedBaseline": expected_baseline,
            "expectedContentHash": expected_content_hash,
            "revealBeat": DOKI_330_REVEAL_BEAT,
        }), encoding="utf-8")

        results = {}
        for mode, tree_ref in (("base", DOKI_330_BASE), ("candidate", ref)):
            src = root / f"src-{mode}"
            extract(worktree, src, tree_ref, False)
            backend = src / "backend"
            fixture = backend / "tests/test_mtw_doki_330_pinned.py"
            with fixture.open("x", encoding="utf-8") as stream:
                stream.write(DOKI_330_REPLAY_TEST)
            report = root / f"{mode}.xml"
            proof = root / f"{mode}-proof.json"
            env = dict(
                clean_env(root),
                APP_ENV="test",
                PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
                DATABASE_URL="sqlite:///:memory:",
                PYTHON_DOTENV_DISABLED="1",
                HOME=str(root),
                USERPROFILE=str(root),
                MTW_DOKI_330_MODE=mode,
                MTW_DOKI_330_SNAPSHOT=str(snap_dir),
                MTW_DOKI_330_PROOF=str(proof),
            )
            args = [python, "-I", "-B", "-X", "utf8", HERE / "isolated_guard.py", root,
                    "-q", "--tb=no", "--disable-warnings", "--junitxml", report, str(fixture)]
            proc = run(args, backend, env, timeout=180)
            tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
            require(proc.returncode == 0 and len(tests) == 1 and tests[0].get("name") == DOKI_330_TEST
                    and not any(tests[0].find(tag) is not None for tag in ("failure", "error", "skipped"))
                    and proof.is_file(),
                    f"isolated pinned replay failed in {mode} phase")
            results[mode] = json.loads(proof.read_text(encoding="utf-8"))

    require(results["base"].get("putStatus") == 422
            and results["base"].get("errorCode") == "creator_v3_framework_invalid"
            and results["candidate"].get("putStatus") == 200
            and results["candidate"].get("onlyInspectLanternRevealBeatChanged") is True
            and results["candidate"].get("modifiedTransitionRejected422") is True
            and results["candidate"].get("staleBaselineRejected409") is True
            and results["candidate"].get("npcOmitPreservedAfterRecompile") is True
            and results["candidate"].get("npcExplicitClearPersistedAfterRecompile") is True,
            "incomplete DOKI-330 replay verification evidence")
    return {
        "passed": True,
        "case": DOKI_330_CASE,
        "issue": DOKI_330_IDENTIFIER,
        "slot": DOKI_330_SLOT,
        "packId": DOKI_330_PACK_ID,
        "pinnedVersionId": DOKI_330_VERSION_ID,
        "baseSha": DOKI_330_BASE,
        "candidateTree": target["tree"] if target else DOKI_330_TREE,
        **({"reviewedCandidateTree": DOKI_330_TREE, "verifiedMergedCommit": target["merged"],
            "verifiedTarget": ref, "verifiedTree": target["tree"]} if target else {}),
        "snapshotHashes": hashes,
        "isolation": {
            "network": "denied",
            "subprocess": "denied",
            "sqlite": "sandbox_only",
            "sharedDraftMutated": False,
            "credentialFilesRead": False,
        },
        "baseReproduction": results["base"],
        "candidateVerification": results["candidate"],
    }


def execute_doki_330_pinned(request: dict) -> dict:
    repo, worktree, snapshot, replay = authorize_doki_330_pinned(request)
    target = None
    if replay:
        target, receipt = replay
        key = target["replay"]
        # The slot proof is fresh for each call. The confirmation must still
        # belong to the same live browser, server lease, draft and run.
        binding = {k: v for k, v in request.items() if k not in ("action", "nonce")}
        if request["action"] == "confirm_pinned_replay":
            receipt.update_replay(key, phase="confirm", binding=binding)
            return dict(confirmed=target["target"], tree=target["tree"])
        stamp = receipt.update_replay(key, phase="begin", binding=binding)
    blobs, hashes = load_pinned_release_snapshot(
        snapshot,
        pack_id=request["packId"],
        version_id=request["versionId"],
        expected_baseline=request["baseline"],
        expected_content_hash=request["contentHash"],
    )
    result = run_doki_330_pinned_replay(
        worktree, repo, blobs, hashes,
        expected_baseline=request["baseline"],
        expected_content_hash=request["contentHash"],
        target=target,
    )
    if replay:
        # Not a pass yet: the browser must also read back the live draft.
        receipt.update_replay(key, phase="tested", binding=binding, expected=stamp)
    return result


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _loopback_get_json(port: int, path: str, *, timeout: float = 5.0) -> tuple[int, dict]:
    from http.client import HTTPConnection

    require(type(port) is int and 1 <= port <= 65535 and path.startswith("/"),
            "invalid candidate doctor target")
    conn = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        raw = resp.read(65536)
        status = int(resp.status)
    finally:
        conn.close()
    require(status == 200, f"candidate doctor HTTP {status}")
    data = json.loads(raw.decode("utf-8"))
    require(isinstance(data, dict), "invalid candidate doctor JSON payload")
    return status, data


def _probe_verify_stack_doctor(stack: dict, expected_head_sha: str) -> dict:
    """Verify the candidate Verify Skill isolated stack passes live loopback Doctor checks."""
    be_port = stack["backend_port"]
    fe_port = stack["frontend_port"]
    run_id = stack["run_id"]
    be_status, be_health = _loopback_get_json(be_port, "/api/health", timeout=5.0)
    require(be_status == 200 and be_health.get("ok") is True, "candidate isolated backend unhealthy")
    be_meta_status, be_meta = _loopback_get_json(be_port, "/api/_verify/meta", timeout=5.0)
    require(be_meta_status == 200 and be_meta.get("run_id") == run_id
            and be_meta.get("head_sha") == expected_head_sha,
            "candidate isolated backend ownership mismatch")
    fe_status, fe_health = _loopback_get_json(fe_port, "/api/health", timeout=8.0)
    require(fe_status == 200 and fe_health.get("ok") is True, "candidate isolated frontend proxy unhealthy")
    fe_meta_status, fe_meta = _loopback_get_json(fe_port, "/api/_verify/meta", timeout=8.0)
    require(fe_meta_status == 200 and fe_meta.get("run_id") == run_id
            and fe_meta.get("head_sha") == expected_head_sha,
            "candidate isolated frontend ownership mismatch")
    return {
        "healthy": True,
        "runId": run_id,
        "headSha": expected_head_sha,
        "frontendPort": fe_port,
        "backendPort": be_port,
    }


def authorize_doki_321_candidate_play(request: dict) -> dict:
    """Bind DOKI-321 candidate frontend original-save play to its live Verify Run, slot 2, lease, worktree, and stack."""
    import doki_local_server as server
    import doki_story
    from dispatch_runtime import verify_worker_claim
    from issue_workspace import validate_record, workspace_policy
    import multica_api as api
    from native_contract import parse_candidate, scope_digest
    from project_rsi import obj, scoped

    allowed_keys = {
        "action", "issue", "run", "repo", "sha", "slot", "saveSlot", "user",
        "origin", "lease", "pid", "stateDir", "baseSha", "tree", "nonce",
    }
    require(isinstance(request, dict) and set(request) == allowed_keys,
            "invalid DOKI-321 candidate play request fields")
    require(request["action"] == "doki_321_candidate_play"
            and request["issue"] == DOKI_321_ISSUE
            and type(request["slot"]) is int and request["slot"] == DOKI_321_SLOT
            and type(request["saveSlot"]) is int and request["saveSlot"] == DOKI_321_SAVE_SLOT
            and request["baseSha"] == DOKI_321_BASE
            and request["tree"] == DOKI_321_TREE
            and re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", str(request["run"]))
            and re.fullmatch(r"[0-9a-f]{40}", str(request["sha"]))
            and re.fullmatch(r"[0-9a-f]{32}", str(request["lease"]))
            and type(request["pid"]) is int and request["pid"] > 0
            and isinstance(request["user"], str) and request["user"].isdigit()
            and isinstance(request["stateDir"], str) and bool(request["stateDir"].strip())
            and re.fullmatch(r"[0-9a-f]{64}", str(request["nonce"])),
            "DOKI-321 candidate play scope mismatch")

    home = server.installed_home(__file__)
    state = server._home_state()
    require(home and state and (state["repository"], state["branch"]) == (DOKI, "dev")
            and not os.getenv("MTW_DOKI_QA_ORIGIN") and not os.getenv("MTW_DOKI_LOCAL_SERVER_DIR"),
            "managed local dev environment required")
    repo = Path(state["repo_dir"]).resolve()
    require(Path(request["repo"]).resolve() == repo and repository_id(repo) == DOKI, "repository mismatch")
    require(os.getenv("MULTICA_WORKSPACE_ID", state["workspace"]) == state["workspace"]
            and os.getenv("MULTICA_TASK_ID", request["run"]) == request["run"],
            "task or workspace identity mismatch")

    @api.restore_api_context
    def verify_claim_and_worktree():
        api.workspace_id.set(state["workspace"])
        api.profile.set(state.get("profile") or None)
        with api.uncached_reads():
            item, meta, claim, _, run = verify_worker_claim(
                api.cli, DOKI_321_ISSUE, roles=("verify",), stage="mtw:verify:stage-1",
                workspace=state["workspace"], project=state["project"],
                scope=scope_digest(state), forbid_result=True, expected_run_id=request["run"],
            )
            require(scoped(item, state) and item.get("identifier") == DOKI_321_IDENTIFIER
                    and claim.get("agent") in state["verify"] and claim.get("run_id") == run,
                    "DOKI-321 verify ownership mismatch")
            pf = obj(meta.get("mtw_native_preflight"))
            require(pf.get("ticket") == claim["ticket"] and pf.get("status") == "ready"
                    and pf.get("agent") == claim["agent"], "verify preflight not ready")
            active = api.cli("issue", "runs", DOKI_321_ISSUE, "--active")
            require(len(active) == 1 and active[0].get("id") == run and active[0].get("status") == "running"
                    and active[0].get("agent_id") == claim["agent"] and active[0].get("issue_id") == DOKI_321_ISSUE
                    and active[0].get("workspace_id") == state["workspace"], "active verify run mismatch")
            cand = parse_candidate(meta.get("mtw_candidate"))
            files = obj(meta.get("mtw_candidate_files"))
            require(cand and cand["tree"] == DOKI_321_TREE and cand["base"] == cand["head"] == DOKI_321_BASE
                    and cand["merge"] == cand["remote"] == "-" and files.get("candidate") == cand["raw"]
                    and meta.get("mtw_review_input") == meta.get("mtw_reviewed") == claim.get("input")
                    and str(claim.get("input")).endswith(":" + cand["raw"])
                    and not any(k in meta for k in ("mtw_pr", "mtw_merged", "mtw_published", "mtw_delivery",
                                                    "mtw_merge_request", "mtw_human_action", "mtw_native_handoff")),
                    "reviewed candidate metadata mismatch")
            binding_path = home / "project-rsi-binding.json"
            daemon_id = (api.load(binding_path).get("daemon") if binding_path.is_file()
                         else api.cli("daemon", "status").get("daemon_id"))
            common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            record = obj(meta.get("mtw_issue_workspace"))
            worktree = validate_record(record, workspace_policy(repo, state, common), DOKI_321_ISSUE,
                                       daemon_id, identifier=DOKI_321_IDENTIFIER)
            require(worktree.resolve() == worktree and record["state"] == "ready"
                    and record["base_sha"] == DOKI_321_BASE and repository_id(worktree) == DOKI
                    and Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
                    == Path(common).resolve()
                    and git(worktree, "branch", "--show-current") == record["branch"]
                    and git(worktree, "rev-parse", "HEAD") == DOKI_321_BASE
                    and git(worktree, "cat-file", "-t", DOKI_321_TREE) == "tree"
                    and not git(worktree, "diff", "--cached", "--name-only", DOKI_321_TREE, "--")
                    and not git(worktree, "diff", "--name-only", "--")
                    and not git(worktree, "ls-files", "--others", "--exclude-standard"),
                    "issue worktree does not match reviewed candidate tree")
            changed = git(worktree, "diff", "--name-only", "--no-renames",
                          DOKI_321_BASE, DOKI_321_TREE, "--").splitlines()
            require(sorted(changed) == sorted(files["files"])
                    and sorted(changed) == sorted(DOKI_321_CHANGED_FILES),
                    "candidate file list mismatch")
            return worktree, changed

    worktree, changed = verify_claim_and_worktree()
    sha = request["sha"]
    require(git(repo, "merge-base", DOKI_321_BASE, sha) == DOKI_321_BASE
            and not git(repo, "diff", "--name-only", DOKI_321_BASE, sha, "--", *changed),
            "candidate files drifted on dev")

    root = server.server_root()
    inst = (server._read_state_checked(root) or {}).get("instances", {}).get(sha)
    require(isinstance(inst, dict), "managed local server instance unavailable")
    lease = server._active_leases(inst, time.time()).get(request["lease"])
    require(lease and lease.get("holder_pid") == request["pid"] and inst.get("sha") == sha
            and server._instance_alive(inst, sha)
            and request["origin"] == f"http://127.0.0.1:{inst['frontend_port']}",
            "managed local server lease invalid")
    snapshot = root / "snapshots" / sha
    require(snapshot.resolve() == snapshot == Path(inst["snapshot_dir"]).resolve()
            and (snapshot / ".mtw-snapshot-ready").read_text(encoding="ascii").strip() == sha,
            "managed local server snapshot invalid")
    version = qa_versions(repo)
    require(version.get("mode") == "local" and version["deployed_sha"] == version["catalog_sha"] == sha,
            "local dev deployment SHA mismatch")
    doki_story.verify_slot(request)

    raw_state_dir = Path(request["stateDir"])
    require(not _is_link_or_junction(raw_state_dir), "candidate state dir redirected")
    state_dir = raw_state_dir.resolve()
    require(state_dir.is_dir()
            and state_dir != worktree and not state_dir.is_relative_to(worktree)
            and state_dir != repo and not state_dir.is_relative_to(repo),
            "candidate state dir must be outside repository and worktree")
    stack_file = state_dir / "stack.json"
    require(stack_file.is_file() and not _is_link_or_junction(stack_file), "candidate stack metadata missing")
    stack = json.loads(stack_file.read_text(encoding="utf-8"))
    require(isinstance(stack, dict)
            and stack.get("format") == "dokiworlds-verify-stack-v1"
            and isinstance(stack.get("run_id"), str) and re.fullmatch(r"verify-[0-9a-f]{10}", stack["run_id"])
            and Path(stack["repo_dir"]).resolve() == worktree
            and Path(stack["state_dir"]).resolve() == state_dir
            and stack.get("head_sha") == DOKI_321_BASE,
            "candidate isolated stack identity mismatch")
    fe_port = stack.get("frontend_port")
    be_port = stack.get("backend_port")
    fe_pid = stack.get("frontend_pid")
    be_pid = stack.get("backend_pid")
    managed_ports = {p for p in (inst.get("frontend_port"), inst.get("backend_port")) if type(p) is int}
    require(type(fe_port) is int and 1 <= fe_port <= 65535
            and type(be_port) is int and 1 <= be_port <= 65535
            and fe_port != be_port and fe_port not in managed_ports and be_port not in managed_ports
            and stack.get("frontend_url") == f"http://127.0.0.1:{fe_port}"
            and stack.get("backend_url") == f"http://127.0.0.1:{be_port}"
            and type(fe_pid) is int and fe_pid > 0 and server._pid_alive(fe_pid)
            and type(be_pid) is int and be_pid > 0 and server._pid_alive(be_pid),
            "candidate isolated stack ports or processes invalid")
    next_dist = stack.get("next_dist_dir")
    fe_root = (worktree / "frontend").resolve()
    require(isinstance(next_dist, str) and next_dist == f".next-{stack['run_id']}",
            "candidate isolated next dist dir invalid")
    dist_path = fe_root / next_dist
    require(dist_path.is_dir() and not _is_link_or_junction(dist_path)
            and dist_path.resolve().parent == fe_root,
            "candidate isolated next build directory missing")
    doctor = _probe_verify_stack_doctor(stack, DOKI_321_BASE)
    return {
        "issue": DOKI_321_ISSUE,
        "identifier": DOKI_321_IDENTIFIER,
        "slot": DOKI_321_SLOT,
        "saveSlot": DOKI_321_SAVE_SLOT,
        "title": DOKI_321_TITLE,
        "baseSha": DOKI_321_BASE,
        "tree": DOKI_321_TREE,
        "origin": stack["frontend_url"],
        "stackRunId": stack["run_id"],
        "doctor": doctor,
    }


def creator_recovery(repo):
    """Run only the reviewed DOKI-315 tree with synthetic identities and loopback."""
    from verify_recipes import registry
    recipe, = [row for row in registry(repo, DOKI_315_TREE)["pinned"] if "manual" in row["stages"]]
    python = repo / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "backend test interpreter missing")
    with tempfile.TemporaryDirectory(prefix="mtw-creator-recovery-") as tmp:
        root = Path(tmp).resolve()
        src = root / "src"
        extract(repo, src, recipe["tree"], False)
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
        require(result.returncode == 0 and len(tests) == 1 and tests[0].get("name") == recipe["test"]
                and not any(tests[0].find(tag) is not None for tag in ("failure", "error", "skipped")),
                "creator recovery failed or evidence incomplete")
    return dict(passed=True, tree=recipe["tree"], case=recipe["name"],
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
    parser.add_argument("--case", choices=sorted([*PYTEST, LOCKED_APP_CLI, DOKI_315_CASE]), action="append", required=True)
    parser.add_argument("--expected-sha", help="实测使用的完整部署 SHA，固定隔离路径及 time-binding、encounter、handover-with-cards、quest-gates-without-cards、guest-readonly-preview、browser-session-exchange、account-profile、h5-release-sod 必填")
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
        detail = str(exc) if isinstance(exc, qa_setup.SetupError) else type(exc).__name__
        print("Isolated QA unavailable", detail, file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve-guest-preview":
        serve_guest_preview(Path(sys.argv[2]).resolve())
    elif len(sys.argv) == 2 and sys.argv[1] == "--doki-330-pinned-replay":
        try:
            print(json.dumps(execute_doki_330_pinned(json.load(sys.stdin)), ensure_ascii=False))
        except Exception as exc:
            print("Isolated pinned replay unavailable", type(exc).__name__, file=sys.stderr)
            raise SystemExit(1)
    elif len(sys.argv) == 2 and sys.argv[1] == "--doki-321-candidate-play":
        try:
            print(json.dumps(authorize_doki_321_candidate_play(json.load(sys.stdin)), ensure_ascii=False))
        except Exception as exc:
            print("Candidate original-save play unavailable", type(exc).__name__, file=sys.stderr)
            raise SystemExit(1)
    else:
        raise SystemExit(main())
