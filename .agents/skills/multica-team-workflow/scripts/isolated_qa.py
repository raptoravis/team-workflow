"""Opt-in, isolated DokiWorlds acceptance tests. No live QA privileges are granted."""
import argparse
from collections import Counter
from contextlib import contextmanager, redirect_stdout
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
import qa_sources
import qa_matrix
import qa_project
import project_policy as policy
from qa_paths import H5_PACKAGE_VALIDATION, MIGRATION_GUIDANCE, PACK_SEED_MIGRATION, SUPPLIES_LOCALIZATION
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
MIGRATION_GUIDANCE_FILES = (
    "test_lazy_package_exports.py", "test_migration_fuzz_and_parity.py",
    "test_model_budgets_migration.py", "test_rolling_schema.py", "test_database.py",
    "test_migration_lock_timeout.py", "test_guest_discovery.py", "test_launch_promo.py",
    "test_diagnostic_locales.py", "test_user_consent_migration.py",
)
MIGRATION_GUIDANCE_NODE_TESTS = (
    "--kill-port rejects invalid ports before doing any work",
    "--kill-port only stops the specified TCP listener and exits without launching",
)
DEV_QA_ENV_GATE = "dev-qa-env-gate"
DEV_QA_PAIRED_GRANTS = "dev-qa-paired-grants"
CABINET_PUBLIC_CATALOG = "cabinet-public-catalog"
CABINET_SAMPLES = ("fresh", "legacy", "precreated", "edited")
CABINET_CASES = tuple(f"test_public_catalog[{sample}]" for sample in CABINET_SAMPLES)
CABINET_TEST_FILE = "test_mtw_cabinet_public_catalog.py"
CREATOR_BOT_SKILLS = "creator-bot-skills"
CREATOR_BOT_SKILLS_BACKEND = (
    "test_skill_zip_upload_online_edit_and_local_skill_import",
    "test_redis_hub_cross_worker_fanout_and_collaborator_bot_clone",
)
CREATOR_BOT_SKILLS_FRONTEND = (
    "pre-binds ?packId= from DeckWorkbench and supports Skill ZIP upload + local skill import",
    "displays multi-machine health, configures project collaborator sharing, and 1-click clones shared bots",
)
H5_RELEASE_SOD = "h5-release-sod"
H5_PHONE_LOBBY = "h5-phone-lobby"
H5_PHONE_TEST_FILE = "test_mtw_h5_phone_lobby.py"
H5_PHONE_LOBBY_CASES = (
    "test_published_only_for_selected_player_and_live_bundle",
    "test_technical_revocation_interrupts_live_lease",
    "test_qa_session_end_preserves_independent_clearance[logout]",
    "test_qa_session_end_preserves_independent_clearance[expiry]",
    "test_live_phone_lobby_revocation[execute]",
    "test_live_phone_lobby_revocation[reviewer]",
    "test_live_phone_lobby_revocation[unlist]",
)
H5_PHONE_FRONTEND_CASES = {
    "tests/unit/authoring/h5-release.test.tsx":
        "scopes the separate phone entry to the session and removes it after revocation",
    "tests/unit/authoring/h5-play.test.ts":
        "tears down an active phone iframe immediately when the stored session changes",
}
H5_PHONE_TEST_SOURCE = """\
import pytest

from test_h5_release import admin, client, error, flow, grant_roles, qa_approve, qa_review


@pytest.mark.parametrize("change", ["execute", "reviewer", "unlist"])
def test_live_phone_lobby_revocation(flow, qa_review, change):
    reviewed = qa_approve(flow, qa_review)
    selected = flow.ok(111, "select", revision=reviewed["revision"], audience=["103"])
    approved = flow.ok(0, "execute", revision=selected["revision"])
    live = flow.ok(105, "publish", revision=approved["revision"])
    phone = dict(application=live["application"], channel="phone")
    item, = flow.ok(103, "lobby")["items"]
    assert item["application"] == live["application"] and "owner" not in item
    for uid in (105, 106):
        assert flow.ok(uid, "lobby")["items"] == []
    assert flow.send(qa_review, "lobby").status_code == 403
    for uid in (105, 106, qa_review):
        assert flow.send(uid, "bundle", **phone).status_code == 403
    assert flow.ok(103, "bundle", **phone)["files"]["index.html"]
    for _ in range(2):
        renewed = flow.ok(103, "lease", **phone)
        assert renewed["grantId"] == live["application"]
        assert renewed["expiresAt"] > renewed["serverTime"]

    sessions = flow.client.app.state.sessions
    if change == "execute":
        flow.grant.rename(flow.grant.with_name("disabled"))
    elif change == "reviewer":
        grant_roles(sessions, qa_review, [])
    else:
        flow.ok(111, "unlist", revision=live["revision"])

    assert flow.ok(103, "lobby")["items"] == []
    for action in ("lease", "bundle"):
        assert flow.send(103, action, **phone).status_code in (403, 409)

    if change == "reviewer":
        grant_roles(sessions, qa_review, ["moderator"])
        assert flow.ok(103, "lobby")["items"] == []
        for action in ("lease", "bundle"):
            error(flow.send(103, action, **phone), 409, "APPROVAL_INVALID")
    assert flow.ok(105, "status")["stage"] == ("unlisted" if change == "unlist" else "suspended")
"""
H5_PHONE_WINDOWS_LOCK_PLUGIN = """\
import pytest
from pathlib import Path
from isolated_inbox import install_windows_test_lock_shim


@pytest.fixture
def tmp_path(tmp_path_factory):
    # The upstream test names plus nested inbox IDs exceed MAX_PATH on managed nodes.
    # Keep the normal fresh-directory lifetime and sandbox; shorten only the basename.
    return tmp_path_factory.mktemp('t')


@pytest.fixture(autouse=True)
def mtw_h5_windows_lock(monkeypatch):
    install_windows_test_lock_shim(Path.cwd().parent.parent, monkeypatch)
"""
H5_ADVISOR_OFFLINE_PLAYTEST = "h5-advisor-offline-playtest"
H5_ADVISOR_SOURCE_REVIEW = "h5-advisor-source-review"
BACKEND_ONLY_MATRICES = frozenset({
    CAPACITY_MIGRATION, HISTORICAL_REVIEW, ROOM_IDENTITY, DIALOGUE_CONTINUITY,
    CONDITIONAL_WORLDBOOK, PRIVATE_PLAYTEST, DEV_QA_ENV_GATE, DEV_QA_PAIRED_GRANTS, CABINET_PUBLIC_CATALOG,
    PACK_SEED_MIGRATION,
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
DEV_QA_PAIRED_GRANTS_NODES = {
    "test_dev_qa.py": (
        "test_anonymous_pair_forbidden",
        "test_pairing_deadline_and_grant_continuity",
        "test_pre_cutover_approval_and_logged_out_operator_cannot_exchange",
        "test_manual_roles_real_h5_invites_and_device_revoke",
        "test_partial_failure_retry_pair_binding_and_switch_off",
    ),
    "test_h5_release.py": (
        "test_qa_operator_permissions_do_not_grant_content_review",
        "test_qa_review_scope_even_with_ops_roles",
        "test_qa_review_and_delegated_publish_keep_separate_authority",
    ),
}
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
H5_ADVISOR_OFFLINE_BACKEND_CASES = (
    "test_trial_requires_separate_permission_and_evidence_from_both_sources",
    "test_trial_screenshots_stay_local_without_image_permission",
    "test_trial_rejects_invalid_model_actions_and_revoked_access",
    "test_playtest_wait_only_plan_frame_sampling_disconnect_and_busy",
    "test_worker_env_strips_secrets_and_posix_root_privilege_drop_contract",
)
H5_ADVISOR_OFFLINE_FRONTEND_CASES = (
    "requires run permission, reviews real steps, and keeps code-only requests independent",
    "keeps a pending playtest on its original work and revision across both polls",
    "separates playImages consent, validates screenshot attachments against model vision support, and inspects trace details",
    "recovers from 409 conflict and 503 browser unavailable, blocks empty readable code, and validates advisor-api contracts across all three locales",
)
H5_ADVISOR_CHROMIUM_CASES = (
    "waits for a slow Chromium profile removal after the final frame (3000 ms)",
    "waits for a slow Chromium profile removal after the final frame (9500 ms)",
    "loads offline assets and records real steps across a completion boundary",
    "restarts the offline copy and keeps keyboard input in the sandbox",
    "isolates the frame and exercises drag, keyboard and touch input",
    "tracks cumulative page errors across offline reloads and honors paused-clock wait actions",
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
PACK_SEED_TEST = "test_0005_reads_only_seed_candidates_and_matches_exact_ids"
PACK_SEED_CASES = tuple(f"{PACK_SEED_TEST}[{seed}]" for seed in ("greystone", "GREYSTONE"))

FIXED_CASES = {
    PACK_SEED_MIGRATION: PACK_SEED_CASES,
    "interaction-consent": ("test_consent_flow[refuse]", "test_consent_flow[agree]",
                            "test_consent_controls_real_delivery_and_replay_cannot_duplicate",
                            "test_consent_http_owner_replay_and_untrusted_response_rejection",
                            "test_stale_consent_request_cannot_apply_after_revision_changes"),
    DIALOGUE_CONTINUITY: DIALOGUE_CONTINUITY_CASES,
    CONDITIONAL_WORLDBOOK: CONDITIONAL_WORLDBOOK_CASES,
    PRIVATE_PLAYTEST: PRIVATE_PLAYTEST_CASES,
    DEV_QA_ENV_GATE: DEV_QA_ENV_GATE_CASES,
    DEV_QA_PAIRED_GRANTS: tuple(name for names in DEV_QA_PAIRED_GRANTS_NODES.values() for name in names),
    CABINET_PUBLIC_CATALOG: CABINET_CASES,
    CREATOR_BOT_SKILLS: CREATOR_BOT_SKILLS_BACKEND,
    H5_RELEASE_SOD: H5_RELEASE_SOD_CASES,
    H5_PHONE_LOBBY: H5_PHONE_LOBBY_CASES,
    H5_ADVISOR_OFFLINE_PLAYTEST: H5_ADVISOR_OFFLINE_BACKEND_CASES,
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
    DEV_QA_PAIRED_GRANTS: [
        f"{file}::{name}" for file, names in DEV_QA_PAIRED_GRANTS_NODES.items() for name in names
    ],
    CABINET_PUBLIC_CATALOG: [CABINET_TEST_FILE],
    PACK_SEED_MIGRATION: ["test_identity_migration.py::" + name for name in PACK_SEED_CASES],
    CREATOR_BOT_SKILLS: ["test_authoring_bots.py::" + name for name in CREATOR_BOT_SKILLS_BACKEND],
    H5_RELEASE_SOD: [
        "test_h5_release.py",
        "test_mtw_h5_release_sod.py",
    ],
    H5_PHONE_LOBBY: ["test_h5_release.py", H5_PHONE_TEST_FILE],
    H5_ADVISOR_OFFLINE_PLAYTEST: [
        "test_h5_advisor.py::" + name for name in H5_ADVISOR_OFFLINE_BACKEND_CASES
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


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@contextmanager
def temporary_run_root(base, *, long_paths=False):
    if os.name != "nt" or not long_paths:
        with tempfile.TemporaryDirectory(prefix="run-", dir=base) as path:
            yield Path(path)
        return
    path = Path(tempfile.mkdtemp(prefix="run-", dir=base))
    try:
        yield path
    finally:
        if path.exists():
            resolved = path.resolve(strict=True)
            parent = Path(base).resolve(strict=True)
            require(resolved.parent == parent and resolved.name.startswith("run-"),
                    "redirected temporary run directory")
            for attempt in range(5):
                try:
                    shutil.rmtree("\\\\?\\" + str(resolved))
                    break
                except OSError as exc:
                    if not path.exists():
                        break
                    if attempt == 4 or getattr(exc, "winerror", None) not in (32, 145):
                        raise
                    time.sleep(0.1)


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


def extract(repo, dest, sha, web, *, mobile=False, setup=False, extra_paths=()):
    cfg, paths = extraction_layout(repo, sha)
    assets = git(repo, "--no-replace-objects", "ls-tree", sha, "--", qa_sources.DIRECTORY)
    if git(repo, "--no-replace-objects", "ls-tree", sha, "--", policy.RESOURCES):
        paths.append(policy.RESOURCES)
    if assets:
        require(assets.startswith("040000 tree "), "unsafe QA script directory")
        paths.append(qa_sources.DIRECTORY)
    paths.extend([cfg["backend"], cfg["packages"], cfg["scripts"],
                  cfg["frontend"] if web else cfg["frontend"] + "/" + cfg["messages"]])
    if setup:
        paths.append(qa_setup.PATH)
    if web and (setup or assets):
        paths.append(qa_project.SERVER)
    if mobile:
        paths.append(cfg["mobile"])
    paths.extend(extra_paths)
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


def supplies_evidence(data):
    locales = ("en", "zh-CN", "zh-TW")
    selected = {"supplies-localization.spec.mjs": [f"supplies-{lang}-{width}" for lang in locales for width in (390, 1440)]}
    details = check_browser(data, selected, project="chromium")
    require(not any(row["external_blocked"] or row["injected_403"] for row in details),
            "unexpected external request during supplies checks")
    findings = {}
    for suite in data["suites"]:
        for spec in suite["specs"]:
            result = spec["tests"][0]["results"][0]
            line, = [s["text"] for s in result["stdout"] if s.get("text", "").startswith("MTW_UNTRANSLATED ")]
            ids = json.loads(line.removeprefix("MTW_UNTRANSLATED "))
            require(isinstance(ids, list) and len(ids) == len(set(ids)) and set(ids) <= {"bundle_player", "bundle_creator"}
                    and (not ids or spec["title"].startswith("supplies-en-")), "unexpected localization observation")
            if ids:
                findings[spec["title"]] = ids
    return details, findings


def run_supplies_localization(frontend, env, evidence):
    """Use the revision's disposable Vite harness, real components and synthetic GET responses."""
    tests = frontend / "tests"
    fixture = tests / "browser/layout/commerce-accessibility.tsx"
    source = fixture.read_text(encoding="utf8")
    require(source.count("<Fixture />") == 1, "commerce fixture entry changed")
    # Extend only the temp test wrapper so the real Home prompt runs under all three message providers.
    prompt = ('{mode === "gift" ? <><div style={{position:"fixed",inset:0,zIndex:2147483647}} />'
              '<DailyGiftPrompt enabled /></> : <Fixture />}')
    fixture.write_text("import DailyGiftPrompt from '@/components/billing/DailyGiftPrompt'\n"
                       + source.replace("<Fixture />", prompt), encoding="utf8")
    filename = "supplies-localization.spec.mjs"
    with (tests / "browser" / ("mtw-" + filename)).open("xb") as spec:
        spec.write((HERE / "supplies_localization.mjs").read_bytes())
    config = tests / "playwright/mtw-supplies.config.ts"
    with config.open("x", encoding="utf8") as stream:
        stream.write("""import base from './layout-base'
export default { ...base, testMatch: 'mtw-supplies-localization.spec.mjs',
  use: { ...base.use, serviceWorkers: 'block' },
  webServer: { ...base.webServer, reuseExistingServer: false } }
""")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    report = frontend.parent / "supplies-browser.json"
    settings = dict(env, LAYOUT_QA_PORT=str(port), LAYOUT_QA_FROZEN="1",
                    MTW_SUPPLIES_EVIDENCE=str(evidence), PLAYWRIGHT_JSON_OUTPUT_FILE=str(report))
    result = run(["node", "node_modules/@playwright/test/cli.js", "test", "--config", config,
                  "--project=chromium", "--workers=1", "--retries=0", "--max-failures=1", "--reporter=json",
                  "--output", frontend.parent / "browser-out"], frontend, settings, timeout=300)
    require(result.returncode == 0 and report.is_file(), "supplies browser checks failed")
    locales = ("en", "zh-CN", "zh-TW")
    details, findings = supplies_evidence(json.loads(report.read_text(encoding="utf8")))
    screenshots = [f"{lang}-{view}.png" for lang in locales for view in ("bundles", "gift")]
    for name in screenshots:
        path = evidence / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size > 0, "missing supplies evidence")
    files = ["tests/unit/lib/commerce-catalog-languages.test.ts", "tests/unit/components/BundleShelfAvailability.test.tsx",
             "tests/unit/components/DailyGiftPrompt.test.tsx", "tests/unit/i18n/config.test.ts",
             "tests/unit/components/PlazaSkeleton.test.tsx"]
    count = run_vitest(frontend, env, files, frontend.parent / "supplies-unit.json")
    return dict(browser=details, screenshots=screenshots, component_cases=count, untranslated_usage=findings,
                evidence="isolated_storefront_and_daily_gift", locales=list(locales), writes=0,
                catalog="seed_banners_with_synthetic_sale_flags", gift="synthetic_eligible_unclaimed",
                english_override_checked=True, passed=not findings,
                **({"failure": "untranslated_bundle_usage"} if findings else {}))


def run_legacy_name_components(frontend, env):
    inputs, minimum, generated = qa_matrix.component(LEGACY_NAME, ["tests/unit/components/HomeTab.test.tsx"], 1,
                                                     "tests/unit/components/HomeTab.mtw-legacy-name.test.tsx")
    source = (frontend / inputs[0]).read_text(encoding="utf8")
    marker = "  it('localizes legacy placeholder options"
    require(source.count(marker) == 1, "missing legacy selector test anchor")
    proof = json.loads((frontend.parent / "legacy-name-home.json").read_text(encoding="utf8"))
    fixture = "const legacyHome = { ...home(), ..." + json.dumps(proof) + "}\n"
    target = frontend / generated
    with target.open("x", encoding="utf8") as stream:
        stream.write(source.replace(marker, fixture + qa_sources.text(frontend.parent, "legacy-name-component.tsx") + marker))
    count = run_vitest(frontend, env, [target.relative_to(frontend).as_posix()],
                       frontend.parent / "legacy-name-components.json",
                       test_name="checks the isolated home payload in both locales")
    require(count >= minimum, "missing legacy component evidence")
    return dict(component_cases=count, home_http={"en": 200, "zh-TW": 200})


def run_mobile_pkce_frontend(frontend, env):
    files, minimum, generated = qa_matrix.component(MOBILE_PKCE_OAUTH, ["tests/unit/auth/google.test.ts"], 8,
                                                    "tests/unit/components/MobileAuthPage.mtw-pkce.test.tsx")
    bridge_test = frontend / generated
    with bridge_test.open("x", encoding="utf8") as stream:
        stream.write(qa_sources.text(frontend.parent, "mobile-pkce-bridge-test.tsx"))
    files.append(generated)
    report = frontend.parent / "mobile-pkce-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= minimum, "incomplete mobile PKCE frontend bridge evidence")
    return dict(
        frontend_vitest=count,
        bridge_page_cases=4,
        bridge_fault_recovery=True,
        console_errors=[],
    )


def run_mobile_pkce_client(mobile, env):
    script = mobile.parent / "mtw-mobile-pkce-client.mjs"
    with script.open("x", encoding="utf8") as stream:
        stream.write(qa_sources.text(mobile.parent, "mobile-pkce-client-test.mjs"))
    result = run(["node", script, mobile.parent / qa_project.layout(mobile.parent)["mobile"]], mobile.parent, env, timeout=120)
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


def run_browser_session_frontend(frontend, env):
    files, minimum, generated = qa_matrix.component(BROWSER_SESSION_EXCHANGE, ["tests/unit/lib/mobile-native-bridge.test.ts"], 7,
                                                    "tests/unit/lib/mobile-native-bridge.mtw-browser-session.test.ts")
    bridge_test = frontend / generated
    with bridge_test.open("x", encoding="utf8") as stream:
        stream.write(qa_sources.text(frontend.parent, "browser-session-exchange-frontend-test.tsx"))
    files.append(generated)
    report = frontend.parent / "browser-session-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= minimum, "incomplete browser-session frontend bridge evidence")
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


def run_account_profile_frontend(frontend, env):
    files, minimum, generated = qa_matrix.component(ACCOUNT_PROFILE, ["tests/unit/auth/api.test.ts", "tests/unit/components/AuthUser.test.tsx"], 5,
                                                    "tests/unit/components/account-profile.mtw.test.tsx")
    sync_test = frontend / generated
    with sync_test.open("x", encoding="utf8") as stream:
        stream.write(qa_sources.text(frontend.parent, "account-profile-frontend-test.tsx"))
    files.append(generated)
    report = frontend.parent / "account-profile-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= minimum, "incomplete account-profile frontend avatar sync evidence")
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


def run_npc_payoff_refresh_frontend(frontend, env):
    files, minimum, generated = qa_matrix.component(NPC_PAYOFF_REFRESH, ["tests/unit/free-roam/ui/english-proposal-copy.test.ts"], 10,
                                                    "tests/unit/free-roam/ui/npc-payoff-refresh.mtw-isolated.test.tsx")
    test_path = frontend / generated
    with test_path.open("x", encoding="utf8") as stream:
        stream.write(qa_sources.text(frontend.parent, "npc-payoff-refresh-frontend-test.tsx"))
    files.append(generated)
    report = frontend.parent / "npc-payoff-refresh-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= minimum, "incomplete npc-payoff-refresh frontend evidence")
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


def run_map_fare_en_frontend(frontend, env):
    files, minimum, generated = qa_matrix.component(MAP_FARE_EN, ["tests/unit/free-roam/ui/map-travel.test.tsx"], 10,
                                                    "tests/unit/free-roam/ui/map-fare-en.mtw-isolated.test.tsx")
    test_path = frontend / generated
    with test_path.open("x", encoding="utf8") as stream:
        stream.write(qa_sources.text(frontend.parent, "map-fare-en-frontend-test.tsx"))
    files.append(generated)
    report = frontend.parent / "map-fare-en-frontend.json"
    count = run_vitest(frontend, env, files, report)
    require(count >= minimum, "incomplete map-fare-en frontend evidence")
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
    files, minimum, _ = qa_matrix.component(H5_RELEASE_SOD, ["tests/unit/authoring/h5-release.test.tsx"], 1)
    required = qa_matrix.current.get().get("components", {}).get(H5_RELEASE_SOD, {}).get("titles", H5_RELEASE_SOD_FRONTEND_TESTS)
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
    missing_titles = [title for title in required if title not in passed_titles]
    if missing_titles or count < max(minimum, len(required)):
        diag = frontend_diagnostics(files, None, data, reason="missing_required_h5_release_tests")
        diag["missing_required_cases"] = len(missing_titles)
        raise FrontendCheckError("incomplete h5-release frontend tests", diag)
    return dict(
        frontend_vitest=count,
        frontend_file=files[0],
        queue_error_cases=4,
        required_frontend_cases=len(required),
    )


def run_h5_phone_lobby_frontend(frontend, env):
    files = list(H5_PHONE_FRONTEND_CASES)
    report = frontend.parent / "h5-phone-lobby-frontend.json"
    count = run_vitest(frontend, env, files, report)
    data = json.loads(report.read_text(encoding="utf8"))
    per_file = {}
    for file, title in H5_PHONE_FRONTEND_CASES.items():
        passed = [test["title"] for suite in data["testResults"]
                  if Path(suite["name"]).as_posix().endswith("/" + file)
                  for test in suite["assertionResults"] if test["status"] == "passed"]
        if passed.count(title) != 1:
            raise FrontendCheckError("incomplete phone lobby frontend tests",
                                     frontend_diagnostics(files, None, data, reason="missing_phone_lobby_case"))
        per_file[file] = len(passed)
    return dict(frontend_vitest=count, frontend_files=per_file, browser_verified=False)



H5_PHONE_BROWSER_STEM = "dev-h5-first-release-phone-lobby"
H5_PHONE_BROWSER_TITLES = {
    "standard four-party release and active phone play terminated by operator unlisting": "unlist",
    "standard four-party release suspended by synthetic reviewer revocation and re-grant": "reviewer",
}
H5_PHONE_IDENTITY_SCRIPT = """function mtwSessionInit(snap) {
  if (!['http:', 'https:'].includes(window.location.protocol)) {
    console.debug('MTW_PHONE_OPAQUE_FIXTURE')
    return
  }
  try {
    window.localStorage.setItem('dokiworlds:session-snapshot', JSON.stringify(snap))
    window.localStorage.setItem('dokiworlds:session-id', snap.sessionId)
    window.localStorage.setItem('dokiworlds:user', JSON.stringify(snap.user))
  } catch (error) {
    if (window === window.top || error?.name !== 'SecurityError') throw error
    console.debug('MTW_PHONE_OPAQUE_FIXTURE')
  }
}"""

H5_PHONE_SERVICE_WORKER_SCRIPT = """
if (self.ServiceWorkerContainer) ServiceWorkerContainer.prototype.register = async () => {
  console.warn('Service Worker registration blocked in the isolated phone fixture');
};
"""

H5_PHONE_BROWSER_STAGES = frozenset((
    'actor_setup', 'author_submit', 'qa_review', 'operator_select', 'phone_lobby', 'phone_play',
    'operator_queue', 'operator_refresh', 'operator_unlist', 'unlist_verify',
    'reviewer_revocation', 'reviewer_verify',
))
H5_PHONE_BROWSER_OBSERVER = """
const mtwInjected = new WeakSet()
let mtwRevocation = ''
let mtwStage = 'actor_setup'
let mtwCounts: Record<string, number>
let mtwPending: Promise<void>[]
let mtwExpectedConsole: Map<Page, Map<string, number>>
let mtwResourceConsole: { page: Page; key: string }[]

function mtwCount(key: string) {
  mtwCounts[key] = (mtwCounts[key] || 0) + 1
}

test.beforeEach(() => {
  mtwRevocation = ''
  mtwStage = 'actor_setup'
  mtwCounts = {}
  mtwPending = []
  mtwExpectedConsole = new Map()
  mtwResourceConsole = []
})

test.afterEach(async () => {
  console.log('MTW_PHONE_STAGE ' + mtwStage)
  await Promise.all(mtwPending)
  for (const { page, key } of mtwResourceConsole) {
    const observed = mtwExpectedConsole.get(page)
    const remaining = observed?.get(key) || 0
    if (remaining) observed!.set(key, remaining - 1)
    else mtwCount('console_error')
  }
  console.log('MTW_PHONE_EVENTS ' + JSON.stringify(mtwCounts))
})

async function mtwErrorBody(response, timeout = 5000) {
  let timer
  try {
    return await Promise.race([
      response.json().catch(() => null),
      new Promise(resolve => { timer = setTimeout(() => {
        mtwCount('unexpected_response_timeout')
        resolve(null)
      }, timeout) }),
    ])
  } finally { clearTimeout(timer) }
}

function mtwBoundaryDenial(actor, pathname, method, action, status, code) {
  // These synthetic identities intentionally lack authoring or general account access.
  // A different actor, operation, endpoint or machine-readable error remains unexpected.
  if (status !== 403) return ''
  if (code === 'H5_FORBIDDEN' && method === 'POST' && (
      pathname === '/api/authoring/v1/h5/manage' && action === 'list' &&
        (actor.kind === 'qa' || actor.kind === 'user' && actor.uid === 107) ||
      pathname === '/api/authoring/v1/h5/release' && action === 'delegations' && actor.kind === 'qa')) {
    return 'permission_denied_403'
  }
  if (actor.kind === 'qa' && code === 'auth_origin_forbidden' && method === 'GET' &&
      ['/api/home', '/api/creator/packs/generations'].includes(pathname)) return 'scoped_session_denied_403'
  return ''
}

async function mtwObserve(context: BrowserContext, origin: string, actor: { kind: 'user'; uid: number } | { kind: 'qa' }) {
  const audience = actor.kind === 'user' && actor.uid === 103
  // Block registration without invoking the opaque frame's navigator getter.
  await context.addInitScript(MTW_SERVICE_WORKER_SCRIPT)
  context.on('serviceworker', () => mtwCount('unexpected_service_worker'))
  await context.route('**/*', (route) => {
    const url = new URL(route.request().url())
    if (url.origin === origin || ['blob:', 'data:'].includes(url.protocol)) return route.fallback()
    if (url.origin === 'https://accounts.google.com' && url.pathname === '/gsi/client') {
      mtwCount('external_fixture')
      return route.fulfill({ status: 200, contentType: 'application/javascript',
        body: 'window.google={accounts:{id:{initialize(){},renderButton(){},prompt(){}}}};' })
    }
    if (url.protocol === 'https:' && ['us.i.posthog.com', 'us-assets.i.posthog.com', 'us.posthog.com'].includes(url.hostname)) {
      mtwCount('external_fixture')
      return route.fulfill({ status: 204 })
    }
    mtwCount('unexpected_external')
    return route.abort()
  })
  context.on('page', (page) => {
    page.on('pageerror', () => mtwCount('page_error'))
    page.on('console', (message) => {
      if (message.type() === 'debug' && message.text() === 'MTW_PHONE_OPAQUE_FIXTURE') {
        mtwCount('opaque_fixture_init')
      }
      if (message.type() !== 'error') return
      const resource = /^Failed to load resource: the server responded with a status of ([45][0-9]{2})\\b/.exec(message.text())
      if (resource) mtwResourceConsole.push({ page, key: message.location().url + ' ' + resource[1] })
      else mtwCount('console_error')
    })
  })
  context.on('response', (response) => {
    const request = response.request()
    const url = new URL(response.url())
    const status = response.status()
    const release = url.origin === origin && url.pathname === '/api/authoring/v1/h5/release' && request.method() === 'POST'
    let action = ''
    let channel = ''
    const manage = url.origin === origin && url.pathname === '/api/authoring/v1/h5/manage' && request.method() === 'POST'
    if (release || manage) {
      try {
        const data = request.postDataJSON()
        action = data?.action
        channel = data?.channel
      } catch { /* malformed requests have no recognized action */ }
    }
    if (url.origin === origin && url.pathname === '/internal-worlds/h5/play' &&
        url.searchParams.get('channel') === 'phone' && status === 200) mtwCount('phone_200')
    if (release && status === 200) {
      if (action === 'lobby') mtwCount('lobby_200')
      if (action === 'queue') mtwCount('queue_200')
      if (channel === 'phone' && (action === 'lease' || action === 'bundle')) mtwCount(action + '_200')
    }
    if (status < 400) return
    const revocation = mtwRevocation
    mtwPending.push((async () => {
      let expected = false
      if (release && action === 'queue' && mtwInjected.has(request) && [401, 403, 503].includes(status)) {
        mtwCount('injected_' + status)
        expected = true
      } else if (release && audience && revocation && channel === 'phone' &&
                 (action === 'lease' || action === 'bundle')) {
        // The phone shell deliberately stops at the error status without reading its body.
        // Its AbortSignal may discard that body. The guarded backend matrix checks error codes.
        expected = (revocation === 'unlist' && status === 403) || (revocation === 'reviewer' && status === 409)
        if (expected) mtwCount('revoked_' + status)
      } else {
        const body = await mtwErrorBody(response)
        const denial = url.origin === origin && mtwBoundaryDenial(actor, url.pathname, request.method(), action, status, body?.detail?.code)
        if (denial) { mtwCount(denial); expected = true }
      }
      if (expected) {
        const page = request.frame().page()
        const keys = mtwExpectedConsole.get(page) || new Map<string, number>()
        const key = response.url() + ' ' + status
        keys.set(key, (keys.get(key) || 0) + 1)
        mtwExpectedConsole.set(page, keys)
      } else {
        const route = release
          ? (['lease', 'bundle', 'lobby', 'queue', 'status'].includes(action) ? action : 'release')
          : url.pathname === '/internal-worlds/h5/play' ? 'play'
          : url.pathname.startsWith('/api/') ? 'other_api' : 'other_resource'
        mtwCount('unexpected_http_' + route + '_' + status)
      }
    })())
  })
}
""".replace("MTW_SERVICE_WORKER_SCRIPT", json.dumps(H5_PHONE_SERVICE_WORKER_SCRIPT))


def instrument_h5_phone_browser(source):
    # Patch only the CI fixture in the disposable snapshot. Require each hook exactly once.
    anchors = {
        "async function openActorContext(": H5_PHONE_BROWSER_OBSERVER + "\nasync function openActorContext(",
        "\n    await author.page.goto('/create/h5')":
            "\n    mtwStage = 'author_submit'\n    await author.page.goto('/create/h5')",
        "\n    await qaReviewer.page.goto('/create/h5')":
            "\n    mtwStage = 'qa_review'\n    await qaReviewer.page.goto('/create/h5')",
        "\n    await operator.page.goto('/create/h5')":
            "\n    mtwStage = 'operator_select'\n    await operator.page.goto('/create/h5')",
        "\n    await player103.page.setViewportSize({ width: 320, height: 568 })":
            "\n    mtwStage = 'phone_lobby'\n    await player103.page.setViewportSize({ width: 320, height: 568 })",
        "\n      await player103.page.locator('#start').click()":
            "\n      mtwStage = 'phone_play'\n      await player103.page.locator('#start').click()",
        "  await context.addCookies([{ url: origin,":
            "  await mtwObserve(context, origin, actor)\n"
            "  await context.addCookies([{ url: origin,",
        "  await context.addInitScript((snap: SessionPayload) => {\n"
        "    window.localStorage.setItem('dokiworlds:session-snapshot', JSON.stringify(snap))\n"
        "    window.localStorage.setItem('dokiworlds:session-id', snap.sessionId)\n"
        "    window.localStorage.setItem('dokiworlds:user', JSON.stringify(snap.user))\n"
        "  }, session)\n":
            "  await context.addInitScript(" + H5_PHONE_IDENTITY_SCRIPT + ", session)\n",
        "        const current = simulatedFailure\n":
            "        const current = simulatedFailure\n        mtwInjected.add(route.request())\n",
        "      await unlist.click()\n":
            "      mtwStage = 'operator_unlist'\n      mtwRevocation = 'unlist'\n"
            "      await unlist.click()\n      mtwStage = 'unlist_verify'\n",
        "test('standard four-party release and active phone play terminated by operator unlisting',":
            "test.beforeAll(async () => {\n"
            "  await waitHttpOk(resolvedOrigin + '/home?h5Lobby=1', 60000)\n"
            "  await waitHttpOk(resolvedOrigin + '/internal-worlds/h5/play?channel=phone', 60000)\n"
            "})\n\n"
            "test('standard four-party release and active phone play terminated by operator unlisting',",
        "      await apiPost(resolvedOrigin, '/api/_e2e/dev-h5/control', { op: 'set_qa_moderator', enabled: false })":
            "      mtwStage = 'reviewer_revocation'\n      mtwRevocation = 'reviewer'\n"
            "      await apiPost(resolvedOrigin, '/api/_e2e/dev-h5/control', { op: 'set_qa_moderator', enabled: false })",
        "      await apiPost(resolvedOrigin, '/api/_e2e/dev-h5/control', { op: 'set_qa_moderator', enabled: true })":
            "      await apiPost(resolvedOrigin, '/api/_e2e/dev-h5/control', { op: 'set_qa_moderator', enabled: true })\n"
            "      mtwStage = 'reviewer_verify'",
        "    simulatedFailure = null\n    await qaReviewer.page.getByRole('button', { name: rel.refresh }).click()\n"
        "    await expect(qaReviewer.page.getByRole('heading', { name: 'Star counter · v1.0.0' })).toBeVisible()":
            "    simulatedFailure = null\n    await qaReviewer.page.getByRole('button', { name: rel.refresh }).click()\n"
            "    await expect(qaReviewer.page.getByRole('heading', { name: 'Star counter · v1.0.0' })).toBeVisible()\n"
            "    mtwCount('injection_recovery')",
        "    expect(logoutRes).toBe(204)":
            "    expect(logoutRes).toBe(204)\n"
            "    await qaReviewer.page.close()",
        "      await operator.page.getByRole('button', { name: rel.refresh }).click()":
            # Cold route compilation can remount the background workbench's local view state.
            # Re-enter the queue through the UI before the operator's independent unlist action.
            "      mtwStage = 'operator_queue'\n      await operator.page.goto('/create/h5')\n"
            "      await operator.page.getByRole('button', { name: rel.queue }).click()\n"
            "      mtwStage = 'operator_refresh'\n"
            "      await operator.page.getByRole('button', { name: rel.refresh }).click()",
        "  } finally {\n    await Promise.all([\n      author.context.close(),":
            "  } finally {\n    await Promise.all(mtwPending)\n    await Promise.all([\n      author.context.close(),",
    }
    for anchor, replacement in anchors.items():
        require(source.count(anchor) == 1, "phone browser fixture hook changed")
        source = source.replace(anchor, replacement, 1)
    return source


def h5_phone_browser_receipt(data, exit_code):
    expected = {(title, project) for title in H5_PHONE_BROWSER_TITLES for project in ("desktop", "mobile")}
    details = []
    passed = exit_code == 0 and data.get("errors") == []
    stats = data.get("stats", {})
    passed &= stats.get("expected") == len(expected) and all(stats.get(k) == 0 for k in ("unexpected", "flaky", "skipped"))
    allowed = re.compile(
        r"(?:phone_200|lobby_200|queue_200|lease_200|bundle_200|external_fixture|opaque_fixture_init|"
        r"page_error|console_error|unexpected_external|unexpected_service_worker|unexpected_response_timeout|permission_denied_403|scoped_session_denied_403|"
        r"injected_(?:401|403|503)|injection_recovery|revoked_(?:403|409)|"
        r"unexpected_http_(?:lease|bundle|lobby|queue|status|release|play|other_api|other_resource)_[45]\d{2})"
    )

    def specs(suites):
        for suite in suites:
            yield from suite.get("specs", [])
            yield from specs(suite.get("suites", []))

    for spec in specs(data.get("suites", [])):
        for test in spec.get("tests", []):
            key = (spec.get("title"), test.get("projectName"))
            if key not in expected or spec.get("file") != "mtw-" + H5_PHONE_BROWSER_STEM + ".spec.ts":
                passed = False
                continue
            expected.remove(key)
            results = test.get("results", [])
            if len(results) != 1:
                passed = False
                continue
            attempt, = results
            stages = [entry.get('text', '').removeprefix('MTW_PHONE_STAGE ').strip()
                      for entry in attempt.get('stdout', [])
                      if entry.get('text', '').startswith('MTW_PHONE_STAGE ')]
            last_stage = stages[0] if len(stages) == 1 and stages[0] in H5_PHONE_BROWSER_STAGES else 'unknown'
            lines = [entry.get("text", "") for entry in attempt.get("stdout", [])
                     if entry.get("text", "").startswith("MTW_PHONE_EVENTS ")]
            try:
                observed = json.loads(lines[0].removeprefix("MTW_PHONE_EVENTS ")) if len(lines) == 1 else {}
            except (ValueError, TypeError):
                observed = None
            if not isinstance(observed, dict):
                observed = {}
                passed = False
            counts = {k: v for k, v in observed.items() if allowed.fullmatch(k) and type(v) is int and 0 < v <= 10000}
            case = H5_PHONE_BROWSER_TITLES[key[0]]
            clean = (attempt.get("status") == "passed" and attempt.get("retry") == 0
                     and test.get("expectedStatus") == "passed" and counts == observed
                     and all(counts.get(k) == 1 for k in ("injected_401", "injected_403", "injected_503", "injection_recovery"))
                     and all(counts.get(k, 0) >= 1 for k in (
                         "phone_200", "lobby_200", "lease_200", "bundle_200",
                         "revoked_403" if case == "unlist" else "revoked_409",
                     ))
                     and not any(k.startswith("unexpected_") or k in ("page_error", "console_error") for k in counts))
            passed &= clean
            status = attempt.get("status")
            details.append(dict(case=case, project=key[1], clean=clean, counts=counts, last_stage=last_stage,
                                status=status if status in ("passed", "failed", "timedOut", "skipped", "interrupted") else "unknown"))
    missing = [dict(case=H5_PHONE_BROWSER_TITLES[title], project=project)
               for title, project in sorted(expected)]
    return dict(browser_verified=bool(passed and not expected), browser=details,
                missing_scenarios=missing)


def h5_phone_browser_diagnostics(data, result, *, report_state="present"):
    """Keep execution evidence even when Playwright never starts a scenario."""
    output = result.stdout or b""
    if isinstance(output, bytes):
        output = output.decode("utf8", errors="replace")
    errors = data.get("errors", [])
    # Match fixed signatures; never return arbitrary launcher output or report errors.
    text = output + "\n" + json.dumps(errors)
    signatures = {
        "web_server_timeout": r"Timed out waiting.*webServer",
        "web_server_exit": r"webServer.*(?:not able to start|exited)|Process from config.webServer",
        "missing_browser": r"Executable doesn't exist|playwright install",
        "module_resolution": r"Module not found|Cannot find module|Can't resolve",
        "turbopack_dependency_root": r"Could not find the Next.js package",
        "no_tests": r"No tests found",
        "port_in_use": r"EADDRINUSE|already used",
    }
    reasons = sorted(key for key, pattern in signatures.items() if re.search(pattern, text, re.I))
    receipt = h5_phone_browser_receipt(data, result.returncode)
    execution = "verified" if receipt["browser_verified"] else (
        "scenario_failure" if receipt["browser"] else "startup_or_collection_failure")
    return dict(receipt, execution=execution, exit_code=result.returncode, collected=len(receipt["browser"]),
                report_state=report_state, global_error_count=len(errors), reasons=reasons)


def run_h5_phone_lobby_browser(frontend, python, env):
    stem = H5_PHONE_BROWSER_STEM
    e2e = frontend / "tests/e2e"
    source = (e2e / (stem + ".spec.ts")).read_text(encoding="utf8")
    with (e2e / ("mtw-" + stem + ".spec.ts")).open("x", encoding="utf8") as target:
        target.write(instrument_h5_phone_browser(source))
    launcher = e2e / "helpers/dev-h5-e2e-stack.cjs"
    launch_source = launcher.read_text(encoding="utf8")
    anchor = "[nextBin, 'dev', '--hostname',"
    require(launch_source.count(anchor) == 1, "phone browser launcher hook changed")
    # Borrowed node_modules is outside the disposable source's Turbopack root.
    # Only this extracted test launcher uses Webpack; the product config is untouched.
    launcher.write_text(launch_source.replace(anchor, "[nextBin, 'dev', '--webpack', '--hostname',", 1),
                        encoding="utf8")
    config = frontend / "tests/playwright/mtw-h5-phone.config.ts"
    with config.open("x", encoding="utf8") as target:
        target.write(
            f"import base from './playwright.{stem}.config'\n"
            f"export default {{ ...base, testMatch: 'mtw-{stem}.spec.ts', retries: 0, workers: 1, "
            "use: { ...base.use, trace: 'off', screenshot: 'off', video: 'off' } }\n"
        )
    root = frontend.parent.parent
    report = root / "h5-phone-browser.json"
    run_env = dict(env, DOKI_TEST_PYTHON=str(python), DOKI_TEST_EVIDENCE_DIR=str(root),
                   PLAYWRIGHT_JSON_OUTPUT_FILE=str(report))
    if os.name != "nt" and "PLAYWRIGHT_BROWSERS_PATH" not in run_env:
        cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
        run_env["PLAYWRIGHT_BROWSERS_PATH"] = str(cache / "ms-playwright")
    with socket.socket() as frontend_port, socket.socket() as backend_port:
        frontend_port.bind(("127.0.0.1", 0))
        backend_port.bind(("127.0.0.1", 0))
        run_env.update(DOKI_DEV_H5_FRONTEND_PORT=str(frontend_port.getsockname()[1]),
                       DOKI_DEV_H5_BACKEND_PORT=str(backend_port.getsockname()[1]))
    titles = "|".join(re.escape(title) for title in H5_PHONE_BROWSER_TITLES)
    timed_out = False
    command = ["node", "node_modules/@playwright/test/cli.js", "test", "--config", config,
               "--grep", "(?:" + titles + ")$", "--reporter=json"]
    try:
        result = run(command, frontend, run_env, timeout=650)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        result = subprocess.CompletedProcess(command, -1, stdout=exc.output)
    report_state = "missing"
    data = {}
    if report.is_file():
        try:
            data = json.loads(report.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("invalid report")
            report_state = "present"
        except ValueError:
            data = {}
            report_state = "invalid"
    receipt = h5_phone_browser_diagnostics(data, result, report_state=report_state)
    receipt["timed_out"] = timed_out
    if not receipt["browser_verified"]:
        raise FrontendCheckError("phone lobby browser acceptance incomplete",
                                 dict(phase="h5-phone-lobby-browser", **receipt))
    return receipt


def run_h5_phone_lobby_checks(row, backend, frontend, python, modules, env, *, suite):
    # Keep independent receipts even if another phase fails.
    def record(phase, check, *args, **kwargs):
        print("MTW_ISOLATED_PHASE", phase, flush=True)
        try:
            receipt = dict(check(*args, **kwargs))
            if phase == "browser" and "collected" in receipt:
                receipt["browser_collected"] = receipt.pop("collected")
            row.update(receipt)
        except Exception as exc:
            code = phase + ":" + type(exc).__name__
            row.setdefault("failure", code)
            row.setdefault("failures", []).append(code)
            if isinstance(exc, (BackendCheckError, FrontendCheckError)):
                row[phase + "_diagnostics"] = exc.diagnostics

    record("backend", run_backend, H5_PHONE_LOBBY, backend, python, env, suite=suite)
    with dependencies(frontend, modules, env):
        record("frontend", run_h5_phone_lobby_frontend, frontend, env)
        record("browser", run_h5_phone_lobby_browser, frontend, python, env)
    row["passed"] = "failure" not in row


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


def _phone_backend_failure(test, failure, collected):
    # Only emit names from the two selected files. Parameter values may hold fixture data.
    files = ("test_h5_release", Path(H5_PHONE_TEST_FILE).stem)
    name = test.get("name", "")
    classname = test.get("classname", "")
    base = name.split("[", 1)[0]
    identity = {}
    for index, node in enumerate(collected, start=1):
        file, _, suffix = node.replace("\\", "/").partition("::")
        stem = Path(file).stem
        if (stem in files and classname in (stem, "tests." + stem) and suffix == name
                and re.fullmatch(r"test_[A-Za-z0-9_]{1,120}", base)):
            identity = dict(name=base, file=stem + ".py", collection_index=index)
            break
    if not identity:
        return identity
    message = failure.get("message") or ""
    detail = failure.text or ""
    # Retain only HTTP status operands from an assertion on a response, never arbitrary reprs.
    statuses = re.search(r"\bassert ([1-5]\d{2}) == ([1-5]\d{2})\b", message)
    if statuses and re.search(r"\.status_code\b|\bassert rc == [1-5]\d{2}\b", detail):
        identity.update(category="http_status", actual=int(statuses[1]), expected=int(statuses[2]))
    elif "AssertionError" in detail or message.startswith("assert "):
        identity["category"] = "assertion"
    location = re.search(r"(?:^|\n)(?:tests/)?" + re.escape(identity["file"]) + r":([0-9]+):", detail.replace("\\", "/"))
    if location:
        identity["line"] = int(location[1])
    return identity


def backend_diagnostics(case, result, tests, *, collected=()):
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
                failed_cases=[dict({"name": safe_name(t), "kind": k}, **(
                    _phone_backend_failure(t, failure, collected) if case == H5_PHONE_LOBBY else {}
                )) for t in tests for k in ("failure", "error") if (failure := t.find(k)) is not None],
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
    require(doc.get("scripts", qa_sources.DIRECTORY) == qa_sources.DIRECTORY, "unsafe QA script directory")
    suites = doc.get("suites")
    if "execution" in doc:
        qa_matrix.validate(doc)
    else:
        # Before stable IDs were introduced the only coverage authority was the historical test list.
        manifest_cases = PYTEST.keys() - {DEV_QA_PAIRED_GRANTS, H5_PHONE_LOBBY, PACK_SEED_MIGRATION}
        require(isinstance(suites, dict) and (
            manifest_cases - {H5_ADVISOR_OFFLINE_PLAYTEST, CABINET_PUBLIC_CATALOG, CREATOR_BOT_SKILLS})
                <= suites.keys() <= PYTEST.keys(), "incomplete QA matrix")
        for case, suite in suites.items():
            require(isinstance(suite, dict) and not set(suite) - {"pytest", "expected", "vitest", "browser"}, "invalid suite")
            if case == DEV_QA_PAIRED_GRANTS:
                require(suite.get("pytest") == PYTEST[case]
                        and list(suite.get("expected") or ()) == list(FIXED_CASES[case])
                        and not (suite.get("vitest") or suite.get("browser")),
                        "invalid paired grants suite")
            if case == H5_PHONE_LOBBY:
                require(not (suite.get("vitest") or suite.get("browser")), "invalid phone lobby suite")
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
    require(isinstance(pw, dict) and policy.playwright_config(pw.get("config")) and policy.component(pw.get("project"))
            and type(pw.get("timeout_ms")) is int and 0 < pw["timeout_ms"] <= 160000, "invalid browser configuration")
    isolated_web.validate_fixtures(doc.get("fixtures"))
    if "offline_playtest" in doc:
        advisor_inputs(doc)
    return doc


# Run the upstream migration assertions and observe their actual anonymous HTTP responses.
# The only substituted surface is the TestClient class used inside that upstream test.
CABINET_TEST_SOURCE = """
import json
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
import fastapi.testclient
import pytest

from test_identity_migration import test_legacy_upgrade_preserves_public_actions_and_skills as check_upgrade


@pytest.fixture(scope="module")
def fresh_catalog(tmp_path_factory):
    url = "sqlite:///" + (tmp_path_factory.mktemp("fresh") / "catalog.sqlite").as_posix()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", url)
        cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")
        from app.main import create_app
        with fastapi.testclient.TestClient(create_app(url)) as client:
            return [client.get("/api/cabinet/cards") for _ in range(2)]


@pytest.mark.parametrize("sample", ("fresh", "legacy", "precreated", "edited"))
def test_public_catalog(sample, fresh_catalog, tmp_path, monkeypatch):
    responses = []
    if sample == "fresh":
        responses = fresh_catalog
    else:
        class CatalogObserver(fastapi.testclient.TestClient):
            def get(self, url, *args, **kwargs):
                response = super().get(url, *args, **kwargs)
                if url == "/api/cabinet/cards":
                    responses.append(response)
                return response

        monkeypatch.setattr(fastapi.testclient, "TestClient", CatalogObserver)
        check_upgrade(tmp_path, monkeypatch, sample)

    statuses = [response.status_code for response in responses]
    assert statuses == [200, 200]
    assert all(not {"authorization", "cookie", "x-guest-key"}.intersection(response.request.headers)
               for response in responses)
    assert responses[0].json() == responses[1].json()
    ids = [[card["id"] for card in response.json()["items"]] for response in responses]
    expected = {card["id"] for card in fresh_catalog[0].json()["items"]}
    assert {"confront", "bandage", "observe"} <= expected
    if sample == "edited":
        expected.remove("observe")
    assert len(ids[0]) == len(expected) and set(ids[0]) == expected
    with Path(os.environ["MTW_CABINET_PROOF"]).open("a", encoding="utf8") as proof:
        print(json.dumps(dict(sample=sample, statuses=statuses, ids=ids, repeat_equal=True)), file=proof)
"""


def _cabinet_catalog_proof(path):
    require(path.is_file(), "missing cabinet catalog proof")
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    by_sample = {row["sample"]: row for row in rows}
    require(len(rows) == len(CABINET_SAMPLES) and by_sample.keys() == set(CABINET_SAMPLES),
            "incomplete cabinet catalog samples")
    baseline = set(by_sample["fresh"]["ids"][0])
    require({"confront", "bandage", "observe"} <= baseline, "incomplete fresh catalog")
    for sample, row in by_sample.items():
        ids = row["ids"]
        expected = baseline - {"observe"} if sample == "edited" else baseline
        require(row["statuses"] == [200, 200] and row["repeat_equal"] is True
                and len(ids) == 2 and ids[0] == ids[1] and len(ids[0]) == len(expected)
                and set(ids[0]) == expected, "invalid cabinet catalog comparison")
    return by_sample


PACK_SEED_CLEANUP_PLUGIN = """
import os
import sqlite3

import pytest
from sqlalchemy import event


@pytest.fixture(autouse=True)
def observe_pack_seed_cleanup(request, monkeypatch):
    baseline = os.environ["DATABASE_URL"]
    monkeypatch.setenv("DATABASE_URL", baseline)
    connections = []
    create_engine = request.module.create_engine

    def observe_engine(*args, **kwargs):
        engine = create_engine(*args, **kwargs)

        @event.listens_for(engine, "connect")
        def remember(connection, _record):
            assert isinstance(connection, sqlite3.Connection)
            connections.append(connection)

        return engine

    monkeypatch.setattr(request.module, "create_engine", observe_engine)
    yield
    assert os.environ.get("DATABASE_URL") == baseline, "DATABASE_URL changed"
    assert connections, "migration did not open a SQLite connection"
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            connection.cursor()
"""


def run_backend(case, backend, python, env, *, suite=None):
    spec = qa_matrix.current.get()
    test_root = spec.get("backend_root", "tests")
    if case == PACK_SEED_MIGRATION:
        # The managed adapter owns the exact selection and evidence for this ticket.
        suite = None
    if case == CABINET_PUBLIC_CATALOG:
        with (backend / test_root / CABINET_TEST_FILE).open("x", encoding="utf8") as fixture:
            fixture.write(CABINET_TEST_SOURCE)
    if case == HISTORICAL_REVIEW:
        with (backend / test_root / "test_mtw_reviewed_history.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "historical-review-test.py"))
    if case == DIALOGUE_CONTINUITY:
        with (backend / test_root / "test_mtw_dialogue_continuity.py").open("xb") as fixture:
            fixture.write(qa_sources.text(backend.parent, "isolated-dialogue.py").encode("utf8"))
    if case == CONDITIONAL_WORLDBOOK:
        with (backend / test_root / "test_mtw_conditional_worldbook.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "conditional-worldbook-test.py"))
    if case == PRIVATE_PLAYTEST:
        with (backend / test_root / "test_mtw_private_playtest.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "private-playtest-test.py"))
    if case == H5_PHONE_LOBBY:
        with (backend / test_root / H5_PHONE_TEST_FILE).open("x", encoding="utf8") as fixture:
            fixture.write(H5_PHONE_TEST_SOURCE)
    if case == H5_RELEASE_SOD:
        with (backend / test_root / "test_mtw_h5_release_sod.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "h5-release-sod-backend.py"))
    if case == LEGACY_NAME:
        with (backend / test_root / "test_mtw_legacy_avatar_home.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "legacy-name-backend.py"))
    if case == BROWSER_SESSION_EXCHANGE:
        with (backend / test_root / "test_mtw_browser_session_exchange.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "browser-session-exchange-backend.py"))
    if case == ACCOUNT_PROFILE:
        with (backend / test_root / "test_mtw_account_profile.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "account-profile-backend.py"))
    if case == NPC_PAYOFF_REFRESH:
        with (backend / test_root / "test_mtw_npc_payoff_refresh.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "npc-payoff-refresh-backend.py"))
    if case == MAP_FARE_EN:
        with (backend / test_root / "test_mtw_map_fare_en.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "map-fare-en-backend.py"))

    if case == HANDOVER:
        with (backend / test_root / "test_mtw_synthetic_handover.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "handover-test.py"))
    if case == QUEST_GATES:
        with (backend / test_root / "test_mtw_synthetic_quest_gates.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "quest-gates-test.py"))
    if case == "guest-action-save":
        target = backend / test_root / "test_mtw_guest_action.py"
        require(not target.exists(), "guest acceptance module conflicts with snapshot")
        target.write_bytes(qa_sources.text(backend.parent, "isolated-guest-action.py").encode("utf8"))
    if case == "interaction-consent":
        with (backend / test_root / "test_mtw_interaction_consent.py").open("xb") as fixture:
            fixture.write(qa_sources.text(backend.parent, "isolated-consent.py").encode("utf8"))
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
        if case == H5_PHONE_LOBBY and os.name == "nt":
            with (backend / "mtw_h5_windows_lock.py").open("x", encoding="utf8") as plugin:
                plugin.write(H5_PHONE_WINDOWS_LOCK_PLUGIN)
            args.extend(["-p", "mtw_h5_windows_lock"])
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
        if case == CREATOR_BOT_SKILLS:
            args.extend(["--basetemp", backend.parent / "creator-bot-skills-data"])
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
        if case == CABINET_PUBLIC_CATALOG:
            proof = backend.parent / "cabinet-catalog-proof.ndjson"
            require(not proof.exists(), "stale cabinet catalog proof")
            env["MTW_CABINET_PROOF"] = str(proof)
            args.extend(["--basetemp", backend.parent / "cabinet-catalog-data"])
        if case == PACK_SEED_MIGRATION:
            plugin = "mtw_pack_seed_cleanup"
            with (backend / f"{plugin}.py").open("x", encoding="utf8") as target:
                target.write(PACK_SEED_CLEANUP_PLUGIN)
            # This self-contained migration test uses no application fixtures.
            args.extend(["--noconftest", "-p", plugin])
        if case == DEV_QA_ENV_GATE:
            args.extend(["--basetemp", backend.parent / "dev-qa-env-gate-data"])
        if case == DEV_QA_PAIRED_GRANTS:
            # Leave room for nested H5 grant paths on Windows.
            args.extend(["--basetemp", backend.parent.parent / "pt"])
        if case == H5_PHONE_LOBBY:
            # Keep nested inbox artifact paths below the Windows path limit.
            args[args.index("--tb=no")] = "--tb=short"
            args.extend(["--basetemp", backend.parent.parent / "p"])
        if case in (H5_RELEASE_SOD, H5_PHONE_LOBBY):
            args.insert(args.index(HERE / "isolated_guard.py") + 2, "--h5-inbox-child")
        if case == H5_RELEASE_SOD:
            proof = backend.parent / "h5-release-sod-proof.ndjson"
            require(not proof.exists(), "stale h5-release-sod proof")
            env["MTW_H5_RELEASE_SOD_PROOF"] = str(proof)
            args.extend(["--basetemp", backend.parent / "h5-release-sod-data"])
        if case in (H5_ADVISOR_SOURCE_REVIEW, H5_ADVISOR_OFFLINE_PLAYTEST):
            args.extend(["--basetemp", backend.parent / "h5-advisor-data"])
    if case == "journey":
        # These local fixture assets have no cloud bucket. Only substitute URL generation.
        (backend / "mtw_assets.py").write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef fixture_assets(monkeypatch):\n"
            "    monkeypatch.setattr('app.oss_client.presign_url', lambda *a, **kw: 'https://assets.invalid/qa.webp')\n",
            encoding="utf8")
        args.extend(["-p", "mtw_assets"])
    nodes = suite["pytest"] if suite else PYTEST[case]
    if case in (H5_RELEASE_SOD, H5_PHONE_LOBBY):
        # Whole-file selection is mandatory even for older project manifests.
        # Preserve extra project tests, but never let an old node list hide new tests.
        if case == H5_PHONE_LOBBY:
            nodes = PYTEST[case]
        elif not spec:
            nodes = [n for n in nodes if not n.startswith("test_h5_release.py::")]
            nodes = list(dict.fromkeys([*PYTEST[case], *nodes]))
        args.extend(["-p", "isolated_collection"])
        collected_path = backend.parent / "h5-collected.json"
        executed_path = backend.parent / "h5-executed.json"
        collection_env = dict(env, MTW_QA_COLLECTION=str(collected_path))
        collection = run([*args, "--collect-only", *(test_root + "/" + node for node in nodes)], backend, collection_env)
        require(collection.returncode == 0 and collected_path.is_file(), "H5 test collection failed")
        collected = json.loads(collected_path.read_text(encoding="utf8"))
        require(collected and len(set(collected)) == len(collected), "missing or duplicate H5 collection")
        env = dict(env, MTW_QA_COLLECTION=str(executed_path))
    args.extend(test_root + "/" + node for node in nodes)
    result = run(args, backend, env)
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    names = [t.get("name", "") for t in tests]
    if not (result.returncode == 0 and tests and not any(t.find(k) is not None for t in tests
            for k in ("failure", "error", "skipped"))):
        raise BackendCheckError(backend_diagnostics(
            case, result, tests, collected=collected if case == H5_PHONE_LOBBY else (),
        ))
    if case in FIXED_CASES:
        expected = suite["expected"] if suite else FIXED_CASES[case]
        if case in (H5_RELEASE_SOD, H5_PHONE_LOBBY):
            minimum = H5_RELEASE_SOD_CASES if case == H5_RELEASE_SOD and not spec else expected
            require(executed_path.is_file()
                    and json.loads(executed_path.read_text(encoding="utf8")) == collected
                    and Counter(names) == Counter(node.rsplit("::", 1)[-1] for node in collected)
                    and set(minimum) <= set(names), "incomplete H5 whole-file evidence")
        else:
            require(sorted(names) == sorted(expected), "incomplete isolated path evidence")
        details = dict(pytest=len(tests), cases=names, evidence="isolated_backend_contracts",
                       network="denied", subprocess="denied", sqlite="sandbox_only")
        if case == BROWSER_SESSION_EXCHANGE:
            details["exchange_proof"] = _validate_browser_session_proof(Path(env["MTW_BROWSER_SESSION_PROOF"]))
        if case == ACCOUNT_PROFILE:
            details["account_profile_proof"] = _validate_account_profile_proof(Path(env["MTW_ACCOUNT_PROFILE_PROOF"]))
        if case == CREATOR_BOT_SKILLS:
            details.update(supplemental_only=True, browser_verified=False)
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
        if case == PACK_SEED_MIGRATION:
            details.update(database_url_unchanged=True, sqlite_connections_closed=True,
                           supplemental_only=True, browser_verified=False)
        if case == CABINET_PUBLIC_CATALOG:
            details.update(cabinet_proof=_cabinet_catalog_proof(proof), supplemental_only=True, browser_verified=False)
        if case in (DEV_QA_ENV_GATE, DEV_QA_PAIRED_GRANTS):
            details.update(supplemental_only=True, browser_verified=False)
        if case == H5_RELEASE_SOD:
            details["sod_proof"] = _validate_h5_release_sod_proof(proof)
        if case in (H5_RELEASE_SOD, H5_PHONE_LOBBY):
            details.update(subprocess="single_guarded_inbox_python", collection=collected,
                           collected=len(collected), executed=len(tests), coverage="whole_file")
        if case == H5_PHONE_LOBBY:
            details.update(windows_test_lock_shim=os.name == "nt", native_posix_lock_verified=os.name != "nt")
        if case in (H5_ADVISOR_SOURCE_REVIEW, H5_ADVISOR_OFFLINE_PLAYTEST):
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
        with (backend / "mtw_session_check.py").open("x", encoding="utf8") as fixture:
            fixture.write(qa_sources.text(backend.parent, "dsh-session.py"))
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
    prefix = (plan or {}).get("execution", {}).get("unit_root", "tests/unit") + "/"
    files = [prefix + f for f in (plan["suites"][case]["vitest"] if plan else VITEST[case])]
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


def frontend_diagnostics(files, result, data=None, *, reason, exact_titles=None):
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
    diagnostic_text = output + "\n" + json.dumps(data)
    signatures = {
        "module_resolution": r"Failed to resolve|Cannot find module|Could not resolve|ERR_MODULE_NOT_FOUND|Failed to load url",
        "permission": r"\b(?:EPERM|EACCES)\b",
        "missing_file": r"\bENOENT\b",
        "module_format": r"Dynamic require|ERR_REQUIRE_ESM|Cannot use import statement",
        "no_tests": r"No test files found|No test suite found",
        "timeout": r"timed out|TimeoutError",
    }
    diagnostics = dict(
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
        reasons=sorted(name for name, pattern in signatures.items() if re.search(pattern, diagnostic_text, re.I)),
        error_types=sorted(set(re.findall(
            r"\b(?:SyntaxError|TypeError|ReferenceError|RangeError|AssertionError|TestingLibraryElementError)\b",
            output,
        ))),
    )

    if exact_titles is not None:
        statuses = dict.fromkeys(exact_titles, "not_reported")
        for suite in suites:
            if not isinstance(suite, dict):
                continue
            name = "/" + suite.get("name", "").replace("\\", "/").lstrip("/")
            if not any(name.endswith("/" + file) for file in requested):
                continue
            for test in suite.get("assertionResults") or ():
                if not isinstance(test, dict):
                    continue
                title = test.get("title")
                if not isinstance(title, str) or title not in statuses:
                    continue
                status = test.get("status")
                if statuses[title] != "not_reported":
                    statuses[title] = "ambiguous"
                elif status in ("passed", "failed", "pending", "skipped", "todo"):
                    statuses[title] = status
                else:
                    statuses[title] = "unknown"
        diagnostics["targeted_test_statuses"] = statuses
    return diagnostics


def advisor_inputs(plan):
    if not plan or "offline_playtest" not in plan:
        return dict(vitest=["tests/unit/authoring/H5Advisor.test.tsx"],
                    chromium="internal-worlds/advisor-play.test.mjs", timeout=180)
    inputs = plan["offline_playtest"]
    require(isinstance(inputs, dict) and set(inputs) == {"vitest", "chromium", "timeout"}
            and policy.titles(inputs["vitest"]) and len(inputs["vitest"]) == 1
            and re.fullmatch(r"[a-zA-Z0-9_][\w-]*/(?:[\w-]+/)*[\w.-]+\.test\.tsx?", inputs["vitest"][0])
            and isinstance(inputs["chromium"], str)
            and re.fullmatch(r"[a-zA-Z0-9_][\w-]*/(?:[\w-]+/)*[\w.-]+\.test\.mjs", inputs["chromium"])
            and type(inputs["timeout"]) is int and 1 <= inputs["timeout"] <= 180,
            "invalid offline playtest configuration")
    return inputs


def run_h5_advisor_offline_chromium(frontend, env, *, plan=None):
    required_titles = qa_matrix.advisor("browser_titles", H5_ADVISOR_CHROMIUM_CASES, plan)
    inputs = advisor_inputs(plan)
    result = run(["node", "--test", "--test-reporter=tap", inputs["chromium"]], frontend, env,
                 timeout=inputs["timeout"])
    output = result.stdout.decode("utf8", errors="replace")
    passed = re.findall(r"^ok [0-9]+ - (.+)$", output, flags=re.MULTILINE)
    missing = sorted(set(required_titles) - set(passed))
    if result.returncode or Counter(passed) != Counter(required_titles):
        reason = "chromium_test_failed" if result.returncode else "incomplete_chromium_evidence"
        if "Executable doesn't exist at" in output:
            reason = "managed_chromium_missing"
        raise FrontendCheckError("incomplete offline Chromium tests", {
            "reason": reason,
            "exit_code": result.returncode,
            "missing_cases": missing,
        })
    return dict(chromium_tests=len(passed), chromium_cases=passed,
                chromium_evidence="offline_synthetic_works", chromium_fault_injection_verified=True)


def run_h5_advisor_source_review_frontend(frontend, env, *, plan=None):
    required_titles = qa_matrix.advisor("review_titles", H5_ADVISOR_FRONTEND_TESTS, plan)
    files = advisor_inputs(plan)["vitest"]
    report = frontend.parent / "h5-advisor-frontend.json"
    count = run_vitest(frontend, env, files, report, test_names=required_titles)
    require(count == len(required_titles), "incomplete h5-advisor frontend evidence")
    return dict(
        frontend_vitest=count,
        frontend_cases=list(required_titles),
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
    settings = qa_matrix.current.get().get("runner", {})
    binary = settings.get("unit_runner", "node_modules/vitest/vitest.mjs")
    workers = settings.get("unit_workers", 2)
    result = run(["node", binary, "run", *files, *selection, f"--maxWorkers={workers}",
                  "--reporter=json", "--outputFile", path], frontend, env, timeout=timeout)
    data = None
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except ValueError:
            data = None
    exact_titles = expected_names if test_names is not None else None
    if result.returncode or not isinstance(data, dict):
        reason = "vitest_exit_nonzero" if result.returncode else "missing_or_invalid_report"
        raise FrontendCheckError(
            "frontend tests failed",
            frontend_diagnostics(files, result, data, reason=reason, exact_titles=exact_titles),
        )
    expected = len(expected_names) if expected_names is not None else data["numTotalTests"]
    missing = [f for f in files if not any(Path(t["name"]).as_posix().endswith(f) for t in data["testResults"])]
    if data["success"] is not True or data["numPassedTests"] != expected or expected <= 0 or missing:
        reason = "missing_requested_files" if missing else "incomplete_or_failed_tests"
        raise FrontendCheckError(
            "incomplete frontend tests",
            frontend_diagnostics(files, result, data, reason=reason, exact_titles=exact_titles),
        )
    if expected_names is not None:
        passed = [test["title"] for suite in data["testResults"] for test in suite["assertionResults"]
                  if test["status"] == "passed"]
        matched = (passed == expected_names) if test_name else (sorted(passed) == sorted(expected_names))
        if not matched:
            raise FrontendCheckError(
                "wrong targeted frontend test",
                frontend_diagnostics(files, result, data, reason="wrong_targeted_test", exact_titles=exact_titles),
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
    cmd = qa_project.frontend_command(spec, port, isolated=True)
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


def check_browser(data, selected, *, project="desktop", fault_title=None):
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
            require(test["projectName"] == project and test["expectedStatus"] == "passed"
                    and result["status"] == "passed" and result["retry"] == 0, "not a clean run")
            line, = [s["text"] for s in result.get("stdout", []) if s.get("text", "").startswith("MTW_EVENTS ")]
            events = json.loads(line.removeprefix("MTW_EVENTS "))
            allowed = {"external-block"}
            if (spec["title"] == fault_title if fault_title is not None
                    else spec["title"].startswith("expired trial shows standard copy")):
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
    execution = (plan or {}).get("execution", {})
    binary, workers = policy.test_runner(execution)
    args = ["node", binary, "test",
            "--config=" + pw["config"], "--project=" + pw["project"], f"--workers={workers}",
            "--retries=0", "--timeout=" + str(pw["timeout_ms"]), "--reporter=json", "--output", out, "--grep",
            "(?:" + "|".join(re.escape(t) for t in titles) + ")$",
            *[re.escape("mtw-" + file) + "$" for file in selected]]
    result = run(args, frontend, dict(env, E2E_BASE_URL=url, PLAYWRIGHT_JSON_OUTPUT_FILE=str(report)),
                 timeout=execution.get("runner", {}).get("browser_timeout", 600))
    if case == ENCOUNTER and result.returncode:
        for n, path in enumerate(sorted(out.glob("*/final.png"))):
            if path.is_file() and not path.is_symlink() and path.resolve().parent.parent == out:
                shutil.copyfile(path, evidence / f"encounter-{n}-diagnostic.png")
    require(not result.returncode and report.exists(), "browser run failed")
    details = check_browser(json.loads(report.read_text(encoding="utf8")), selected, project=pw["project"],
                            fault_title=qa_matrix.fault_title(plan, case, selected))
    for n, path in enumerate(sorted(out.glob("*/*.png"))):
        if path.name in ("final.png", "offered.png", "active.png"):
            shutil.copyfile(path, evidence / f"{case}-{n}-{path.name}")
    return dict(browser=details)


def versions(repo):
    if repository_id(repo) != DOKI:
        from project_qa import status
        return status(Path(repo).resolve())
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
                "origin", "refs/heads/" + policy.LIVE_DOKI[1], timeout=120)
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


def cli_policy(src):
    path = src / policy.CLI
    if not path.exists() and not path.is_symlink():
        return dict(package="@doki-app/cli", legacy_package="@dokiworlds/cli", binary="bin/doki-app",
                    command="doki-app", minimum=3, required=["entry runs the exact dependency version",
                    "npm --prefix preserves caller paths and produces clean offline JSON",
                    "invalid input keeps the CLI failure status and JSON error"])
    doc = qa_project.read(src, policy.CLI)
    require(set(doc) == {"format", "package", "legacy_package", "binary", "command", "minimum", "required"}
            and doc["format"] == "mtw-cli-v1"
            and all(isinstance(doc[k], str) and re.fullmatch(r"(?:@[a-z0-9][a-z0-9_-]*/)?[a-z0-9][a-z0-9_-]*", doc[k])
                    for k in ("package", "legacy_package"))
            and doc["package"] != doc["legacy_package"]
            and policy.component(doc["command"]) and policy.relative(doc["binary"])
            and type(doc["minimum"]) is int and policy.titles(doc["required"])
            and 3 <= len(doc["required"]) <= doc["minimum"] <= 10000, "invalid CLI evidence plan")
    return doc


def run_locked_app_cli(src, env):
    """Verify locked @doki-app/cli entry in an ephemeral snapshot without touching the repo."""
    root = src.parent
    layout = qa_project.layout(src)
    spec = cli_policy(src)
    package, command = spec["package"], spec["command"]
    app_cli = src / layout["packages"] / layout["cli"]
    legacy_cli = src / layout["packages"] / layout["legacy_cli"]
    resources = qa_project.snapshot_resources(src)
    pkg_path = app_cli / resources["cli_manifest"]
    lock_path = app_cli / resources["cli_lock"]
    entry_path = app_cli / resources["cli_entry"]
    test_path = app_cli / resources["cli_test"]
    legacy_pkg_path = legacy_cli / "package.json"
    for req_file in (pkg_path, lock_path, entry_path, test_path, legacy_pkg_path):
        require(req_file.is_file(), f"missing required CLI file: {req_file.name}")

    legacy_pkg = json.loads(legacy_pkg_path.read_text(encoding="utf8"))
    require(legacy_pkg.get("name") == spec["legacy_package"] and legacy_pkg.get("private") is True,
            "legacy @dokiworlds/cli must be marked private: true")

    app_pkg = json.loads(pkg_path.read_text(encoding="utf8"))
    locked_version = (app_pkg.get("dependencies") or {}).get(package)
    require(app_pkg.get("private") is True
            and isinstance(locked_version, str)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?", locked_version)
            and (app_pkg.get("scripts") or {}).get(command) == "node " + resources["cli_entry"]
            and (app_pkg.get("scripts") or {}).get("test") == "node --test " + resources["cli_test"],
            "locked doki-app-cli package manifest mismatch")

    lock_doc = json.loads(lock_path.read_text(encoding="utf8"))
    locked_entry = (lock_doc.get("packages") or {}).get("node_modules/" + package)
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
    (decoy_bin / command).write_text(
        f"#!/bin/sh\necho GLOBAL_FALLBACK > \"{decoy_hit.as_posix()}\"\necho GLOBAL_FALLBACK\nexit 0\n",
        encoding="utf8",
    )
    if os.name != "nt":
        os.chmod(decoy_bin / command, 0o755)
    (decoy_bin / (command + ".cmd")).write_text(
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
    installed_pkg_path = app_cli / "node_modules" / package / "package.json"
    installed_bin_path = app_cli / "node_modules" / package / spec["binary"]
    require(installed_pkg_path.is_file() and installed_bin_path.is_file(),
            "installed locked @doki-app/cli entrypoint missing")
    installed_pkg = json.loads(installed_pkg_path.read_text(encoding="utf8"))
    require(installed_pkg.get("name") == package and installed_pkg.get("version") == locked_version,
            "installed @doki-app/cli version mismatch")

    # Execute the repository's own entry.test.mjs suite via npm test (sets npm_execpath on Windows/POSIX).
    suite_proc = run([npm_cmd, "test", "--silent"], app_cli, offline_env, timeout=60)
    suite_out = (suite_proc.stdout or b"").decode("utf8", errors="replace")
    def counter(key):
        values = re.findall(r"(?m)^(?:#|ℹ)?\s*" + key + r"\s+(\d+)\s*$", suite_out)
        return int(values[0]) if len(values) == 1 else None

    total = counter("tests")
    require(suite_proc.returncode == 0 and all(name in suite_out for name in spec["required"])
            and total is not None and total >= spec["minimum"] and counter("pass") == total
            and counter("fail") == 0 and not decoy_hit.exists(), "CLI entry tests failed or incomplete")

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
        [npm_cmd, "--prefix", str(app_cli), "run", "--silent", command, "--",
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
        "locked_package": package,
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
            "total": total,
            "passed": total,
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
        resources = qa_project.resources(policy.revision(repo, info["deployed_sha"], policy.RESOURCES))
        python = repo / layout["backend"] / resources["venv"] / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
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
    (argv, timeout), = qa_setup.commands(backend.parent, "isolated-backend", "isolated-backend")
    venv = root / "matrix-venv"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    lock = backend / qa_project.layout(backend.parent)["backend_lock"]
    before = lock.read_bytes()
    tool_env = dict(env, UV_PROJECT_ENVIRONMENT=str(venv), UV_LINK_MODE="copy",
                    PYTHON_DOTENV_DISABLED="1")
    print("MTW_ISOLATED_PHASE backend-dependencies", flush=True)
    result = qa_setup.backend_install(argv, backend, lock, venv, tool_env, run, timeout)
    require(result.returncode == 0 and python.is_file(), "locked matrix interpreter preparation failed")
    require(lock.read_bytes() == before, "matrix lock changed during setup")
    if receipt is not None:
        version = argv[argv.index("--python") + 1] if argv[0] == "uv" else f"{sys.version_info.major}.{sys.version_info.minor}"
        receipt.update(python=version, installer="uv_frozen" if argv[0] == "uv" else "pip_hashed",
                       scope="ephemeral", frontend_started=False, timezone_source="packaged_tzdata")
    return python


def run_migration_guidance_backend(backend, python, env):
    report = backend.parent / "migration-guidance.xml"
    files = ["tests/" + name for name in MIGRATION_GUIDANCE_FILES]
    args = [python, "-m", "pytest", "-q", "--tb=no", "--disable-warnings", "-o", "junit_family=xunit1",
            "--basetemp", backend.parent / "migration-pytest", "--junitxml", report, *files]
    result = run(args, backend, env, timeout=600)
    tests = ElementTree.parse(report).findall(".//testcase") if report.exists() else []
    reported_files = {test.get("file", "").replace("\\", "/") for test in tests}
    if not (result.returncode == 0 and reported_files == set(files)
            and not any(test.find(tag) is not None for test in tests for tag in ("failure", "error", "skipped"))):
        diagnostics = backend_diagnostics(MIGRATION_GUIDANCE, result, tests)
        diagnostics["missing_files"] = sorted(set(files) - reported_files)
        diagnostics["failed_files"] = sorted({test.get("file", "").replace("\\", "/") for test in tests
                                              if any(test.find(tag) is not None for tag in ("failure", "error"))}
                                             & set(files))
        diagnostics["skipped_files"] = sorted({test.get("file", "").replace("\\", "/") for test in tests
                                               if test.find("skipped") is not None} & set(files))
        raise BackendCheckError(diagnostics)
    return dict(pytest=len(tests), pytest_files=files)


def run_migration_guidance_node(src, env):
    result = run(["node", "--test", "--test-reporter=tap", "--test-name-pattern=kill-port",
                  "scripts/run-all.test.mjs"], src, env, timeout=60)
    output = result.stdout.decode("utf-8", errors="replace")
    passed = [title for title in re.findall(r"^ok [0-9]+ - ([^\r\n]+)\r?$", output, re.MULTILINE)
              if " # SKIP" not in title and " # TODO" not in title]
    if result.returncode != 0 or Counter(passed) != Counter(MIGRATION_GUIDANCE_NODE_TESTS):
        raise FrontendCheckError(
            "incomplete kill-port evidence",
            dict(exit_code=result.returncode,
                 passed_tests=[name for name in MIGRATION_GUIDANCE_NODE_TESTS if name in passed]),
        )
    return dict(node_tests=passed)


MIGRATION_GUIDANCE_STARTUP = r"""
import os
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.content import load_content_pack_by_id

try:
    load_content_pack_by_id("greystone")
except KeyError:
    pass
else:
    raise AssertionError("fixture unexpectedly available without PACK_FIXTURE_DIR")

os.environ["PACK_FIXTURE_DIR"] = "tests/fixtures/content"
from app.main import app

with TestClient(app) as client:
    response = client.get("/api/health")
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert load_content_pack_by_id("greystone")["packId"] == "greystone"

with sqlite3.connect(Path("data/mtw-startup.db").resolve()) as database:
    assert database.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='packs'").fetchone() == ("packs",)
"""


def run_migration_guidance_startup(backend, python, env):
    data = backend / "data"
    data.mkdir(exist_ok=True)
    db = data / "mtw-startup.db"
    require(not db.exists(), "expected a fresh startup SQLite database")
    startup_env = dict(env, DATABASE_URL="sqlite:///" + db.as_posix())
    upgrade = run([python, "-m", "alembic", "upgrade", "head"], backend, startup_env, timeout=120)
    require(upgrade.returncode == 0 and db.is_file(), "README SQLite upgrade failed")
    startup = run([python, "-c", MIGRATION_GUIDANCE_STARTUP], backend, startup_env, timeout=60)
    require(startup.returncode == 0, "README startup or pack fixture check failed")
    return dict(alembic_upgrade=True, health_status=200, pack_fixture_direct=True)


def run_migration_guidance(src, backend, python, env, row):
    root = src.parent
    test_env = dict(env, HOME=str(root), USERPROFILE=str(root), PYTHON_DOTENV_DISABLED="1",
                    PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", REDIS_URL="", REDIS_HOST="")
    for key in ("APPDATA", "LOCALAPPDATA"):
        if key in test_env:
            test_env[key] = str(root)
    row.update(supplemental_only=True, browser_verified=False)
    checks = (
        ("backend", run_migration_guidance_backend, (backend, python, test_env)),
        ("kill-port", run_migration_guidance_node, (src, test_env)),
        ("startup", run_migration_guidance_startup, (backend, python, test_env)),
    )
    for phase, check, args in checks:
        print("MTW_ISOLATED_PHASE migration-" + phase, flush=True)
        try:
            row.update(check(*args))
        except (ValueError, OSError, subprocess.TimeoutExpired, ElementTree.ParseError) as exc:
            failure = phase + ":" + type(exc).__name__
            row.setdefault("failure", failure)
            row.setdefault("failures", []).append(failure)
            if isinstance(exc, (BackendCheckError, FrontendCheckError)):
                row[phase + "_diagnostics"] = exc.diagnostics
    row["passed"] = "failure" not in row


def _h5_fixture_root(root):
    if os.name != "nt":
        return root
    # Candidate artifact paths include generated IDs and content digests.
    # Keep long paths within the same audited, disposable run directory.
    path = str(root)
    if path.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + path[2:])
    return Path("\\\\?\\" + path)


def check_h5_package_snapshot(src):
    """Run the candidate file service in a guarded child, without HTTP or real identities."""
    import unittest
    from isolated_guard import install
    from isolated_inbox import install_windows_test_lock_shim

    root = src.parent
    require(src.name == "src" and root.name.startswith("run-"), "invalid H5 snapshot")
    root = _h5_fixture_root(root)
    src = root / src.name
    frontend = src / qa_project.layout(src)["frontend"] / "internal-worlds"
    require(frontend.resolve() == frontend and (frontend / "test_h5.py").is_file(), "missing H5 fixture")
    tempfile.tempdir = str(root)
    install(root)
    shim = install_windows_test_lock_shim(root)
    sys.path.insert(0, str(frontend))
    from candidates import Reject
    from test_h5 import FIRST, H5, SECOND, archive, upload

    class PackageValidation(H5):
        def setUp(self):
            # The parent owns the long-path-aware cleanup for the entire run.
            self.parent = Path(tempfile.mkdtemp(prefix="h5-", dir=root))
            store = self.parent / "mobile-home"
            store.mkdir()
            (store / ".lock").touch()
            self.catalog = store / "catalog.json"
            self.catalog.write_text('{"existing":{"save":"none"}}', encoding="utf-8")

        def test_preserves_package_bytes_and_rejects_oversized_zips(self):
            def check_upload(raw, kind, files):
                record = self.call(upload(raw, kind=kind))
                operation = self.parent / "creator-private" / record["workId"] / "operations" / record["operationId"]
                self.assertEqual(record["inputSha256"], hashlib.sha256(raw).hexdigest())
                with zipfile.ZipFile(operation / "source.zip") as saved:
                    self.assertEqual({name[5:]: saved.read(name) for name in saved.namelist()
                                      if name.startswith("site/")}, files)

            def works():
                return self.call(dict(op="h5-list", actor="101"))["works"]

            check_upload(FIRST, "html", {"index.html": FIRST})
            before = works()
            self.assertEqual(len(before), 1)
            oversized_zips = (
                archive({"index.html": FIRST, **{f"dir{i}/": b"" for i in range(512)}}),
                archive({"index.html": b"x" * ((16 << 20) + 1)}),
            )
            for raw in oversized_zips:
                with self.assertRaisesRegex(Reject, "512 entries or 16 MiB") as caught:
                    self.call(upload(raw, kind="zip"))
                self.assertEqual(caught.exception.status, 422)
                self.assertEqual(caught.exception.body["error"], "INVALID_PACKAGE")
                self.assertEqual(works(), before)
            with zipfile.ZipFile(io.BytesIO(SECOND)) as source:
                check_upload(SECOND, "zip", {name: source.read(name) for name in source.namelist()})
            self.assertEqual(len(works()), 2)

    suite = unittest.TestSuite([
        PackageValidation("test_failed_inputs_leave_no_project"),
        PackageValidation("test_preserves_package_bytes_and_rejects_oversized_zips"),
    ])
    checks = unittest.TextTestRunner().run(suite)
    require(checks.wasSuccessful() and checks.testsRun == 2 and not checks.skipped,
            "incomplete candidate package checks")
    print(json.dumps(dict(candidate_checks=checks.testsRun, input_bytes_verified=True,
                          reject_status=422, list_unchanged_after_rejection=True, recovery_verified=True,
                          windows_test_lock_shim=shim, native_posix_lock_verified=not shim,
                          http_verified=False, browser_verified=False)))


def run_h5_package_validation(repo, expected_sha):
    require(re.fullmatch(r"[0-9a-f]{40}", expected_sha or ""), "H5 package check requires a full SHA")
    before = versions(repo)
    require(before.get("mode") == "local" and before["catalog_sha"] == expected_sha == before["deployed_sha"],
            "H5 package check requires a matching managed local deployment SHA")
    layout, paths = extraction_layout(repo, expected_sha)
    frontend = layout["frontend"] + "/internal-worlds"
    paths.extend(frontend + "/" + name for name in ("candidates.py", "creator.py", "h5.py", "worlds.py", "test_h5.py"))
    paths.append(layout["backend"] + "/app/authoring_cli/h5_storage.py")
    base = Path(tempfile.gettempdir()).resolve()
    with temporary_run_root(base, long_paths=True) as root:
        src = root / "src"
        extract_paths(repo, src, expected_sha, paths)
        result = run([sys.executable, "-I", "-S", "-B", HERE / "isolated_qa.py",
                      "--check-h5-package-snapshot", src], root, clean_env(root), timeout=90)
    require(result.returncode == 0, "isolated H5 candidate package checks failed")
    lines = result.stdout.splitlines()
    require(lines, "missing H5 package evidence")
    receipt = json.loads(lines[-1])
    require(isinstance(receipt, dict) and receipt.get("candidate_checks") == 2
            and receipt.get("input_bytes_verified") is True and receipt.get("reject_status") == 422
            and receipt.get("list_unchanged_after_rejection") is True and receipt.get("recovery_verified") is True
            and receipt.get("http_verified") is False and receipt.get("browser_verified") is False
            and receipt.get("windows_test_lock_shim") is (os.name == "nt")
            and receipt.get("native_posix_lock_verified") is (os.name != "nt"), "incomplete H5 package evidence")
    require(versions(repo) == before, "version changed during H5 package checks")
    return dict(suite="mtw-isolated-qa-v1", version=before, environment="isolated",
                cases={H5_PACKAGE_VALIDATION: dict(receipt, passed=True)}, passed=True,
                eligible_for_acceptance=False)


def execute(repo, cases, *, expected_sha=None):
    if H5_PACKAGE_VALIDATION in cases:
        require(cases == [H5_PACKAGE_VALIDATION], "H5 package check must run alone")
        return run_h5_package_validation(repo, expected_sha)
    supplement = len(cases) == 1 and cases[0] in (
        TIME_BINDING, ENCOUNTER, HANDOVER, QUEST_GATES, GUEST_PREVIEW, BROWSER_SESSION_EXCHANGE, ACCOUNT_PROFILE,
        LOCKED_APP_CLI, NPC_PAYOFF_REFRESH, H5_ADVISOR_SOURCE_REVIEW, H5_ADVISOR_OFFLINE_PLAYTEST,
        H5_RELEASE_SOD, H5_PHONE_LOBBY, MAP_FARE_EN, CREATOR_BOT_SKILLS, MIGRATION_GUIDANCE, SUPPLIES_LOCALIZATION,
        *BACKEND_ONLY_MATRICES,
    )
    project_cases = bool(cases and not set(cases).intersection({*PYTEST, LOCKED_APP_CLI,
                                                                 DOKI_315_CASE, MIGRATION_GUIDANCE, SUPPLIES_LOCALIZATION}))
    require(supplement or (cases and len(set(cases)) == len(cases)
                           and (set(cases) <= SCOPE.keys() or project_cases and expected_sha)), "invalid selection")
    require(not supplement or expected_sha, "supplement requires the tested deployment SHA")
    before = versions(repo)
    if SUPPLIES_LOCALIZATION in cases:
        require(cases == [SUPPLIES_LOCALIZATION] and before.get("mode") == "local"
                and re.fullmatch("[a-f0-9]{40}", expected_sha or "")
                and before.get("catalog_sha") == expected_sha == before.get("deployed_sha"),
                "supplies localization requires one matching managed local deployment SHA")
    if H5_PHONE_LOBBY in cases:
        require(before.get("mode") == "local" and re.fullmatch(r"[0-9a-f]{40}", expected_sha or "")
                and before.get("catalog_sha") == expected_sha == before.get("deployed_sha"),
                "phone lobby requires a matching managed local deployment SHA")
    if CABINET_PUBLIC_CATALOG in cases:
        require(before.get("mode") == "local", "cabinet catalog requires a managed local deployment")
    if DEV_QA_PAIRED_GRANTS in cases:
        require(before.get("mode") == "local", "dev QA paired grants requires a managed local deployment")
    if CREATOR_BOT_SKILLS in cases:
        require(before.get("mode") == "local" and before.get("catalog_sha") == expected_sha
                and before.get("deployed_sha") == expected_sha,
                "creator bot skills requires matching managed local source and deployment SHAs")
    if PACK_SEED_MIGRATION in cases:
        require(before.get("mode") == "local" and re.fullmatch(r"[0-9a-f]{40}", expected_sha or "")
                and before.get("catalog_sha") == expected_sha == before.get("deployed_sha"),
                "pack seed migration requires matching managed local source and deployment SHAs")
    if MIGRATION_GUIDANCE in cases:
        require(before.get("mode") == "local" and before.get("catalog_sha") == expected_sha
                and before.get("deployed_sha") == expected_sha,
                "migration guidance requires matching managed local source and deployment SHAs")
    if before.get("mode") == "project":
        from project_qa import execute as execute_project
        return execute_project(repo, cases, expected_sha, before)
    require(not project_cases, "invalid selection")
    require(expected_sha is None or before["deployed_sha"] == expected_sha, "version changed before isolated checks")
    fixed = set(cases) & (set(FIXED_CASES) | {"publish-diagnostics", LOCKED_APP_CLI})
    require(not fixed or (len(cases) == 1 and expected_sha and before.get("mode") == "local"),
            "fixed paths require one case and the verified managed local deployment SHA")
    if cases in ([LOCKED_APP_CLI], ["interaction-consent"], [MIGRATION_GUIDANCE]) or (len(cases) == 1 and cases[0] in BACKEND_ONLY_MATRICES):
        return _execute(repo, cases, expected_sha=expected_sha, before=before)
    with test_dependencies(repo, before) as (python, modules):
        return _execute(repo, cases, expected_sha=expected_sha, before=before, python=python, modules=modules)


def _execute(repo, cases, *, expected_sha=None, before, python=None, modules=None):
    if cases == [DEV_QA_PAIRED_GRANTS]:
        require(re.fullmatch(r"[a-f0-9]{40}", expected_sha or "") and before.get("catalog_sha") == expected_sha,
                "dev QA paired grants requires matching managed local source and deployment SHAs")
    if cases == [CABINET_PUBLIC_CATALOG]:
        require(before.get("catalog_sha") == before["deployed_sha"], "cabinet catalog source and deployment differ")
    plan = case_plan(repo, before["deployed_sha"])
    with qa_matrix.use(plan):
        return _execute_plan(repo, cases, expected_sha, before, python, modules, plan)


def _paired_run_parent():
    # Webpack's relative request for the Next dev client becomes "./D:/..."
    # when the dependency junction points to a different Windows drive.
    import doki_local_server

    temporary = Path(tempfile.gettempdir()).resolve()
    if os.name == "nt":
        root = doki_local_server.server_root()
        if temporary.drive.lower() != root.drive.lower():
            return root
    return temporary


def _execute_plan(repo, cases, expected_sha, before, python, modules, plan):
    fixtures = plan["fixtures"] if plan else None
    needs_python = cases not in ([LOCKED_APP_CLI], [SUPPLIES_LOCALIZATION])
    private_python = cases in (["interaction-consent"], [MIGRATION_GUIDANCE]) or (len(cases) == 1 and cases[0] in BACKEND_ONLY_MATRICES)
    require(not needs_python or private_python or python.is_file(), "backend test interpreter missing")
    resources = qa_project.resources(policy.revision(repo, before["deployed_sha"], policy.RESOURCES))
    base = repo / resources["evidence"]
    require(base.resolve() == base, "redirected evidence directory")
    base.mkdir(parents=True, exist_ok=True)
    evidence = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-mtw-isolated-"), dir=base))
    web = [c for c in cases if c != PACK_SEED_MIGRATION
           and (plan["suites"].get(c, {}).get("vitest") if plan else c in VITEST)]
    result = dict(suite="mtw-isolated-qa-v1", version=before, environment="isolated", cases={},
                  started_at=datetime.now(timezone.utc).isoformat(), passed=False)
    if plan:
        result["case_manifest"] = policy.digest(plan)
    print("evidence", evidence, flush=True)
    short_windows_run = os.name == "nt" and cases in (
        [H5_PHONE_LOBBY], [SUPPLIES_LOCALIZATION], [DEV_QA_PAIRED_GRANTS],
    )
    run_base = Path(tempfile.gettempdir()).resolve() if short_windows_run else base
    if short_windows_run and cases in ([DEV_QA_PAIRED_GRANTS], [H5_PHONE_LOBBY]):
        run_base = _paired_run_parent()
    with temporary_run_root(run_base, long_paths=short_windows_run) as root:
        env = clean_env(root)
        src = root / "src"
        print("MTW_ISOLATED_PHASE extract", flush=True)
        if cases == [LOCKED_APP_CLI]:
            cfg, paths = extraction_layout(repo, before["deployed_sha"])
            paths.extend(cfg["packages"] + "/" + cfg[key] for key in ("cli", "legacy_cli"))
            if "format" in resources:
                paths.append(policy.RESOURCES)
            adapter = policy.adapter(repo, before["deployed_sha"], *policy.LIVE_DOKI)
            if "cli" in adapter:
                require(policy.revision(repo, before["deployed_sha"], policy.CLI), "Missing CLI contract")
                paths.append(policy.CLI)
            extract_paths(repo, src, before["deployed_sha"], [*paths, qa_setup.PATH])
        elif cases == [SUPPLIES_LOCALIZATION]:
            cfg, paths = extraction_layout(repo, before["deployed_sha"])
            paths.extend([cfg["frontend"], cfg["backend"] + "/app/discovery_aliases.json",
                          cfg["backend"] + "/app/commerce/default_config.json",
                          cfg["backend"] + "/app/commerce/copy_fields.json"])
            extract_paths(repo, src, before["deployed_sha"], paths)
        elif cases == [MIGRATION_GUIDANCE]:
            cfg, _ = extraction_layout(repo, before["deployed_sha"])
            extract(repo, src, before["deployed_sha"], False, setup=True,
                    extra_paths=("run-all.mjs", "deploy", cfg["frontend"] + "/src/i18n"))
        else:
            extract(repo, src, before["deployed_sha"],
                    bool(web) or bool({GUEST_PREVIEW, QUEST_GATES, LEGACY_NAME, MOBILE_PKCE_OAUTH,
                                       BROWSER_SESSION_EXCHANGE, ACCOUNT_PROFILE, NPC_PAYOFF_REFRESH,
                                       H5_ADVISOR_SOURCE_REVIEW, H5_ADVISOR_OFFLINE_PLAYTEST, H5_RELEASE_SOD,
                                       H5_PHONE_LOBBY, MAP_FARE_EN, CREATOR_BOT_SKILLS, DEV_QA_PAIRED_GRANTS,
                                       "interaction-consent", "loopback-assets"} & set(cases)),
                    mobile=MOBILE_PKCE_OAUTH in cases,
                    setup=private_python or bool(web) or cases == [DEV_QA_PAIRED_GRANTS])
        layout = qa_project.layout(src)
        backend = src / layout["backend"]
        frontend = src / layout["frontend"]
        for case in cases:
            row = result["cases"][case] = dict(passed=False)
            phase = "locked-app-cli" if case == LOCKED_APP_CLI else "backend"
            try:
                if case == SUPPLIES_LOCALIZATION:
                    phase = "supplies-localization"
                    with dependencies(frontend, modules, env):
                        row.update(run_supplies_localization(frontend, env, evidence))
                    continue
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
                if case == MIGRATION_GUIDANCE:
                    run_migration_guidance(src, backend, python, env, row)
                    continue
                if case == H5_PHONE_LOBBY:
                    phase = "h5-phone-lobby-dependencies"
                    run_h5_phone_lobby_checks(row, backend, frontend, python, modules, env,
                                              suite=plan["suites"].get(case) if plan else None)
                    continue
                print("MTW_ISOLATED_PHASE backend-tests", flush=True)
                row.update(run_backend(case, backend, python, env, suite=plan["suites"].get(case) if plan else None))
                if case == DEV_QA_PAIRED_GRANTS:
                    phase = "paired-grants-browser"
                    with test_dependencies(repo, before) as (_, browser_modules):
                        with dependencies(frontend, browser_modules, env):
                            browser = run_paired_grants_browser(src, python, env, before["deployed_sha"])
                    row.update(browser=browser, browser_verified=True, frontend_started=True,
                               supplemental_only=False)
                if case == LEGACY_NAME:
                    phase = "legacy-name-components"
                    with dependencies(frontend, modules, env):
                        row.update(run_legacy_name_components(frontend, env))
                if case == MOBILE_PKCE_OAUTH:
                    phase = "mobile-pkce-frontend"
                    with dependencies(frontend, modules, env):
                        row.update(run_mobile_pkce_frontend(frontend, env))
                    phase = "mobile-pkce-client"
                    row.update(run_mobile_pkce_client(src / Path(layout["mobile"]).parts[0], env))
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
                        row.update(run_h5_advisor_source_review_frontend(frontend, env, plan=plan))
                if case == CREATOR_BOT_SKILLS:
                    phase = "creator-bot-skills-frontend"
                    with dependencies(frontend, modules, env):
                        count = run_vitest(frontend, env, ["tests/unit/authoring/creator-bots.test.tsx"],
                                           frontend.parent / "creator-bot-skills-frontend.json",
                                           test_names=CREATOR_BOT_SKILLS_FRONTEND)
                        row.update(frontend_vitest=count, frontend_cases=list(CREATOR_BOT_SKILLS_FRONTEND))
                        phase = "creator-bot-skills-browser"
                        browser = run_creator_bot_skills_browser(src, python, env, before["deployed_sha"])
                    row.update(browser=browser, browser_verified=True, frontend_started=True)
                if case == H5_ADVISOR_OFFLINE_PLAYTEST:
                    required_titles = qa_matrix.advisor("unit_titles", H5_ADVISOR_OFFLINE_FRONTEND_CASES, plan)
                    phase = "h5-advisor-offline-vitest"
                    files = advisor_inputs(plan)["vitest"]
                    report = frontend.parent / "h5-advisor-offline-vitest.json"
                    with dependencies(frontend, modules, env):
                        count = run_vitest(frontend, env, files, report, test_names=required_titles)
                        row.update(frontend_vitest=count, frontend_cases=list(required_titles),
                                   backend_browser_integration_verified=False, linux_privilege_drop_verified=False)
                        phase = "h5-advisor-offline-chromium"
                        row.update(run_h5_advisor_offline_chromium(frontend, env, plan=plan))
                if case == "loopback-assets":
                    with dependencies(frontend, modules, env):
                        row.update(run_loopback(src, python, env))
                if case == GUEST_PREVIEW:
                    phase = "guest-preview-dependencies"
                    binary, _ = policy.test_runner((plan or {}).get("execution", {}))
                    package = Path(binary).relative_to("node_modules").parent
                    require((modules / package / "package.json").is_file(),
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
                    (argv, timeout), = qa_setup.commands(src, "isolated-frontend", "isolated-frontend")
                    setup = run(qa_setup.frontend_install(argv, lambda flags: [_npm_command(), *flags]),
                                frontend, env, timeout=timeout)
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


def _paired_grants_tls():
    """Create a one-run TLS identity, passed to the browser harness only through stdin."""
    from base64 import b64encode
    from datetime import timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    host = "dev.aimeng.ai"
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(public)
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .sign(key, hashes.SHA256()))
    spki = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return dict(
        cert=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        key=key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode("ascii"),
        pin=b64encode(hashlib.sha256(spki).digest()).decode("ascii"),
    )


def _package_http(app, port, author, access_token):
    """Exercise the private DEV drafts endpoint, returning only public check counts and IDs."""
    import base64
    from http.client import HTTPConnection
    from uuid import uuid4
    from app.authoring_cli.models import PrivateH5Candidate
    from sqlalchemy import select

    statuses, counts = [], []

    def request(payload=None, *, status=200):
        conn = HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            conn.request("GET" if payload is None else "POST", "/api/authoring/v1/h5/drafts",
                         body=None if payload is None else json.dumps(payload).encode(),
                         headers={"Authorization": "Bearer " + access_token, "Content-Type": "application/json"})
            response = conn.getresponse()
            require(response.status == status, "unexpected package response")
            body = json.loads(response.read(65536))
            if payload is not None:
                statuses.append(response.status)
            else:
                counts.append(len(body["items"]))
            return body
        finally:
            conn.close()

    def upload(raw, kind, *, status=200):
        operation = str(uuid4())
        result = request(dict(account=str(author), environment="dev", operationId=operation,
                              workId=None, base=None, name="MTW " + kind, version="1.0.0",
                              locale="en", changes="Fixture", tests="Browser", save="none",
                              kind=kind, content=base64.b64encode(raw).decode("ascii")), status=status)
        if status == 422:
            require(result["detail"]["code"] == "INVALID_UPLOAD", "wrong rejection reason")
        else:
            require(result["account"] == str(author) and result["status"] == "private"
                    and result["operationId"] == operation, "unexpected private upload receipt")
            with app.state.sessions() as db:
                saved = db.scalar(select(PrivateH5Candidate.package).filter_by(
                    operation_id=operation, owner_id=author, candidate_id=result["candidateId"]))
                require(saved == raw, "stored package bytes changed")
        return result

    def archive(index, extra=0):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("index.html", index)
            for i in range(extra):
                z.writestr(f"css/{i}.css", b"body{}")
        return buf.getvalue()

    html = b"<html><head></head><body>MTW HTML fixture</body></html>"
    require(request()["items"] == [], "fixture must start empty")
    first = upload(html, "html")
    require(request()["items"] == [first], "missing HTML work")
    # Keep the HTML valid so the two cases exercise distinct ZIP limits.
    for raw in (archive(html, 512), archive(html.ljust((16 << 20) + 1))):
        upload(raw, "zip", status=422)
        require(request()["items"] == [first], "rejected package created a work")
    restored = upload(archive(html.replace(b"MTW HTML fixture", b"MTW paired H5 fixture"), 1), "zip")
    require(first["workId"] != restored["workId"] and
            sorted(request()["items"], key=lambda v: v["workId"]) ==
            sorted([first, restored], key=lambda v: v["workId"]), "missing recovered ZIP work")
    return restored, dict(upload_status=statuses, work_counts=counts, stored_bytes_verified=True,
                          rejection="INVALID_UPLOAD")


def serve_paired_grants(src, sha, *, package_preview=False):
    """Seed only the private SQLite database. Chromium exercises the real pairing handlers."""
    from contextlib import redirect_stdout
    from io import StringIO
    from uuid import uuid4
    import base64
    import socket
    import threading

    import isolated_guard

    require(re.fullmatch(r"[0-9a-f]{40}", sha), "invalid browser fixture SHA")
    root = src.parent
    backend = src / qa_project.layout(src)["backend"]
    tls = _paired_grants_tls()
    with (src / ".deploy-info").open("x", encoding="utf8") as stamp:
        stamp.write(f"branch=dev\ncommit={sha}\n")
    database = f"sqlite:///{(root / 'paired-grants.db').as_posix()}"
    os.environ.update(APP_ENV="dev", BRANCH="dev", DOKI_DEPLOYED_SERVICE="0",
                      DOKI_DEV_QA_ENABLED="1", H5_PRIVATE_DRAFTS_TARGET="dev",
                      PYTHON_DOTENV_DISABLED="1", DATABASE_URL=database)
    sys.path.insert(0, str(backend))
    isolated_guard.install(root, loopback=True)

    import uvicorn
    from fastapi.testclient import TestClient
    from app.auth.browser_session import _cookie_name, _session_id
    from app.auth.models import User
    from app.auth.service import issue_session
    from app.authoring_cli import h5_versions
    from app.main import create_app
    from app.rbac.permissions import DEV_QA_ADMIN_ROLE
    from app.rbac.repository import RbacRepository

    h5_versions.PRIVATE = root / "private-drafts"
    with redirect_stdout(StringIO()):
        app = create_app(database)
        with app.state.sessions() as db:
            operator = 103
            db.add(User(id=operator, display_name="MTW synthetic operator"))
            db.commit()
            RbacRepository(db).replace_user_roles(user_id=operator, role_codes=[DEV_QA_ADMIN_ROLE, "creator_dev"])
            token, _ = issue_session(db, operator)
        session = _session_id(token)
        cookie = _cookie_name(session)
        with TestClient(app, base_url="https://dev.aimeng.ai") as client:
            headers = {"Sec-Fetch-Site": "same-origin", "Authorization": "DokiSession " + session}
            client.cookies.set(cookie, token)
            prepared = client.post("/api/auth/dev-qa/manage", headers=headers, json={
                "environment": "dev", "group": "h5", "action": "prepare", "aliases": ["Doki-QA-Browser"],
            })
            require(prepared.status_code == 200, "fixture prepare failed")
            item, = prepared.json()["items"]
            require(item["result"] == "created", "fixture identity missing")
            with app.state.sessions() as db:
                RbacRepository(db).replace_user_roles(user_id=int(item["uid"]), role_codes=["creator_dev"])
            minted = client.post("/api/auth/tokens", headers=headers, json={"scopes": ["h5:private:dev"]})
            require(minted.status_code == 201, "fixture author token failed")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(128)
                server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False,
                                                       log_level="critical", http="h11", loop="asyncio",
                                                       lifespan="off"))
                config = dict(port=listener.getsockname()[1], operator=str(operator), uid=str(item["uid"]),
                              session=session, cookie=cookie, token=token, tls=tls)
                if package_preview:
                    worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
                    worker.start()
                    draft, config["package_http"] = _package_http(
                        app, config["port"], operator, minted.json()["accessToken"])
                else:
                    response = client.post("/api/authoring/v1/h5/drafts",
                        headers={"Authorization": "Bearer " + minted.json()["accessToken"]}, json={
                            "account": str(operator), "environment": "dev", "operationId": str(uuid4()),
                            "workId": None, "base": None, "name": "MTW browser fixture", "version": "1.0.0",
                            "locale": "en", "changes": "Fixture", "tests": "Browser", "save": "none", "kind": "html",
                            "content": base64.b64encode(b"<html><head></head><body>MTW paired H5 fixture</body></html>").decode(),
                        })
                    require(response.status_code == 200, "fixture draft failed")
                    draft = response.json()
                config.update(work=draft["workId"], candidate=draft["candidateId"])
                sys.__stdout__.write(json.dumps(config) + "\n")
                sys.__stdout__.flush()
                if package_preview:
                    worker.join()
                else:
                    server.run(sockets=[listener])


def validate_paired_grants_browser(proof):
    healthy_counts = ("page_errors", "console_errors", "unexpected_http_errors", "blocked_requests")
    fields = {"scope", "paired", "private_h5_rendered", "expected_http_denials", *healthy_counts}
    if not (isinstance(proof, dict) and proof.keys() == fields
            and proof.get("scope") == "synthetic_paired_h5_browser"
            and proof.get("paired") is True and proof.get("private_h5_rendered") is True
            and type(proof.get("expected_http_denials")) is int and proof["expected_http_denials"] == 1
            and all(type(proof.get(key)) is int and proof[key] == 0 for key in healthy_counts)):
        counts = {key: proof[key] for key in (*healthy_counts, "expected_http_denials")
                  if isinstance(proof, dict) and type(proof.get(key)) is int}
        raise FrontendCheckError("paired grants browser receipt missing or failed",
                                 {"phase": "paired-h5-observations", **counts})
    return proof


def validate_package_http(receipt):
    expected = dict(upload_status=[200, 422, 422, 200], work_counts=[0, 1, 1, 1, 2],
                    stored_bytes_verified=True, rejection="INVALID_UPLOAD")
    require(isinstance(receipt, dict) and receipt == expected and receipt["stored_bytes_verified"] is True
            and all(type(value) is int for key in ("upload_status", "work_counts") for value in receipt[key]),
            "invalid package HTTP evidence")
    return receipt


def wait_for_paired_h5_frontend(process, port):
    from http.client import HTTPConnection, HTTPException

    def failure(probe, status=None):
        return FrontendCheckError("paired grants frontend readiness failed", {
            "phase": "paired-h5-frontend", "probe": probe, "http_status": status,
            "frontend_exit_code": process.poll(),
        })

    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise failure("process-exited")
        with socket.socket() as probe:
            probe.settimeout(.25)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(.3)
    else:
        raise failure("listen-timeout")

    # Next dev compiles the route on its first request. Give that request
    # its own timeout, and keep response contents out of the receipt.
    conn = HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request("GET", "/internal-worlds/h5/play")
        response = conn.getresponse()
        status = response.status
        response.close()
    except TimeoutError:
        raise failure("route-timeout") from None
    except (OSError, HTTPException):
        raise failure("route-unavailable") from None
    finally:
        conn.close()
    if not 200 <= status < 300:
        raise failure("route-http-error", status)


def run_paired_grants_browser(src, python, env, sha, *, package_preview=False):
    import socket
    import threading

    root = src.parent
    layout = qa_project.layout(src)
    frontend = src / layout["frontend"]
    if frontend.drive.lower() != (frontend / "node_modules").resolve(strict=True).drive.lower():
        raise FrontendCheckError("Next dependencies on another drive", {"phase": "paired-h5-cross-drive"})
    # Keep only the browser executable cache from the default profile. Chromium
    # creates disposable contexts and never imports that profile's browser state.
    if os.name != "nt" and "PLAYWRIGHT_BROWSERS_PATH" not in env:
        cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
        env = dict(env, PLAYWRIGHT_BROWSERS_PATH=str(cache / "ms-playwright"))
    env = dict(env, HOME=str(root), USERPROFILE=str(root), XDG_CONFIG_HOME=str(root / "config"),
               APP_ENV="dev", BRANCH="dev", DOKI_RUN_ALL_NEXT_DEV="1", DOKI_DEPLOYED_SERVICE="0",
               PYTHON_DOTENV_DISABLED="1")
    children = dict(env=env, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
    mode = "--serve-h5-package-preview" if package_preview else "--serve-paired-grants"
    backend = subprocess.Popen([python, "-I", "-B", HERE / "isolated_qa.py", mode, src, sha],
                               cwd=src / layout["backend"], stdout=subprocess.PIPE, **children)
    next_server = None
    try:
        startup = []
        reader = threading.Thread(target=lambda: startup.append(backend.stdout.readline(16384)), daemon=True)
        reader.start()
        reader.join(75)
        if reader.is_alive() or not startup or not startup[0]:
            raise FrontendCheckError("paired grants backend startup failed", {"phase": "fixture-startup"})
        config = json.loads(startup[0])
        http = config.pop("package_http", None)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            frontend_port = sock.getsockname()[1]
        command = qa_project.frontend_command(qa_project.server(src), frontend_port, isolated=True)
        next_server = subprocess.Popen(command, cwd=frontend, stdout=subprocess.DEVNULL, **children)
        wait_for_paired_h5_frontend(next_server, frontend_port)
        config.update(frontend=frontend_port,
                      frontendPackage=str(frontend / layout["frontend_manifest"]),
                      snippet=str(src / layout["scripts"] / "dev-qa-identities.js"))
        module = (HERE / "doki_qa.mjs").as_uri()
        launch = (f"import {{ runPairedGrantsBrowser }} from {json.dumps(module)};"
                  "import { readFileSync } from 'node:fs';"
                  "try { console.log(JSON.stringify(await runPairedGrantsBrowser("
                  "JSON.parse(readFileSync(0, 'utf8'))))); }"
                  "catch (error) { console.log(JSON.stringify({phase: "
                  "/^paired-h5-[a-z-]+$/.test(error.message) ? error.message : 'paired-h5-execution'}));"
                  "process.exitCode = 1; }")
        result = run(["node", "--input-type=module", "-e", launch], frontend, env,
                     timeout=165, input=json.dumps(config).encode())
        try:
            receipt = json.loads(result.stdout.splitlines()[-1])
        except (IndexError, ValueError):
            receipt = {}
        if result.returncode != 0:
            phase = receipt.get("phase") if isinstance(receipt, dict) else None
            if not isinstance(phase, str) or not re.fullmatch(r"paired-h5-[a-z-]+", phase):
                phase = "paired-h5-execution"
            raise FrontendCheckError("paired grants browser execution failed", {"phase": phase})
        browser = validate_paired_grants_browser(receipt)
        if package_preview:
            return dict(http=validate_package_http(http), browser=browser)
        return browser
    finally:
        _stop_process_tree(next_server)
        _stop_process_tree(backend)


def _check_creator_zip_denials(client, headers, source):
    """Only add an invalid member to a valid synthetic archive, never extract it."""
    statuses = {}
    for case, member in (("restricted_file", ".env"), ("outside_root", "../outside.md")):
        stream = io.BytesIO(source.read_bytes())
        with zipfile.ZipFile(stream, "a") as archive:
            archive.writestr(member, b"synthetic blocked entry")
        response = client.post("/api/creator/bots/skills/upload-zip", headers=headers,
                               files={"file": ("invalid.zip", stream.getvalue(), "application/zip")})
        require(response.status_code == 422 and response.json()["detail"]["code"] == "bot_skill_zip_invalid",
                "invalid ZIP rejection not verified")
        statuses[case] = response.status_code
    return statuses


def serve_creator_bot_skills(src, sha):
    """Prepare the real app with an isolated owner, collaborator and outsider."""
    from contextlib import redirect_stdout
    from io import StringIO
    from secrets import token_hex
    import socket
    import zipfile

    import isolated_guard

    require(re.fullmatch(r"[0-9a-f]{40}", sha), "invalid creator fixture SHA")
    root = src.parent
    require(src.name == "src" and root.name.startswith("run-") and not (root / ".git").exists()
            and not (src / ".git").exists(), "creator fixture requires a disposable snapshot")
    backend = src / qa_project.layout(src)["backend"]
    database = f"sqlite:///{(root / 'creator-bots.db').as_posix()}"
    os.environ.update(APP_ENV="local", BRANCH="local", DOKI_DEPLOYED_SERVICE="0",
                      PYTHON_DOTENV_DISABLED="1", DATABASE_URL=database,
                      BOT_ENV_ENCRYPTION_KEY=token_hex(32), WELCOME_DIAMONDS="0")
    sys.path.insert(0, str(backend))
    isolated_guard.install(root, loopback=True)

    import uvicorn
    from fastapi.testclient import TestClient
    from app.auth.browser_session import _cookie_name, _session_id
    from app.auth.models import USER_ID_FLOOR, User
    from app.auth.service import issue_session
    from app.main import create_app
    from app.storage import Pack, ProjectMember
    from tests.test_authoring_bots import _grant_v2_membership

    skill_file = dict(path="references/tone.md", content="Keep the dialogue concise.")
    zip_path = root / "mtw-dialogue.zip"
    with zipfile.ZipFile(zip_path, "x") as archive:
        archive.writestr("SKILL.md", "---\nname: mtw-dialogue\ndescription: QA dialogue.\n---\n# QA dialogue\n")
        archive.writestr(skill_file["path"], skill_file["content"])

    with redirect_stdout(StringIO()):
        app = create_app(database_url=database)
        roles = ("owner", "collaborator", "outsider")
        accounts = {}
        pack = "mtw-creator-bots"
        with app.state.sessions() as db:
            for i, role in enumerate(roles, 1):
                db.add(User(id=USER_ID_FLOOR + i, display_name=f"MTW {role}"))
            db.commit()
            db.add(Pack(id=pack, title="MTW skill fixture", owner_user_id=USER_ID_FLOOR + 1, visibility="private"))
            db.add(ProjectMember(pack_id=pack, user_id=USER_ID_FLOOR + 1, role="manager"))
            db.add(ProjectMember(pack_id=pack, user_id=USER_ID_FLOOR + 2, role="editor"))
            db.commit()
            for i, role in enumerate(roles, 1):
                uid = USER_ID_FLOOR + i
                token, _ = issue_session(db, uid)
                session = _session_id(token)
                accounts[role] = dict(uid=str(uid), session=session, token=token, cookie=_cookie_name(session))

        with TestClient(app) as client:
            for role in roles:
                account = accounts[role]
                _grant_v2_membership(app, int(account["uid"]))
                headers = {"Authorization": "Bearer " + account["token"]}
                me = client.get("/api/auth/me", headers=headers)
                require(me.status_code == 200, "creator fixture identity unavailable")
                account["user"] = me.json()
                if role == "outsider":
                    continue
                pat = client.post("/api/auth/tokens", headers=headers, json={"name": "MTW synthetic runtime"})
                require(pat.status_code in (200, 201), "creator fixture runtime token unavailable")
                heartbeat = client.post("/api/authoring/v1/daemon/heartbeat",
                    headers={"Authorization": "Bearer " + pat.json()["accessToken"]},
                    json={"daemonKey": "mtw-fixture", "hostName": "MTW fixture", "osPlatform": "linux",
                          "cliVersion": "0.1.0", "runtimes": [{
                              "provider": "codex", "displayName": "MTW synthetic runtime",
                              "executablePath": "codex", "cliVersion": "0.1.0",
                              "models": [{"id": "synthetic-model", "name": "Synthetic model"}],
                              "localSkills": [{"key": "mtw-local-skill", "name": "MTW local skill",
                                               "description": "Opt-in synthetic skill", "root": "universal",
                                               "fileCount": 2, "content": "# MTW local skill\n", "files": [skill_file]}],
                          }]})
                require(heartbeat.status_code == 200, "creator fixture runtime registration failed")

            owner_headers = {"Authorization": "Bearer " + accounts["owner"]["token"]}
            denials = _check_creator_zip_denials(client, owner_headers, zip_path)
            runtimes = client.get("/api/creator/bots/runtimes", headers=owner_headers)
            require(runtimes.status_code == 200, "creator fixture runtimes unavailable")
            registered = runtimes.json()["runtimes"]
            require(len(registered) == 1 and registered[0]["localSkills"][0]["importable"] is True,
                    "creator fixture requires one importable local skill")
            shared = client.post("/api/creator/bots", headers=owner_headers, json={
                "name": "MTW shared Bot", "description": "A concise synthetic story editor",
                "runtimeId": registered[0]["id"], "modelId": "synthetic-model",
                "conversationStarters": ["Review the dialogue"],
                "accessScope": "project", "sharedPackId": pack,
                "customArgs": ["--effort=high"], "envUpdates": {"set": {"MTW_SYNTHETIC": "sample"}},
                "mcpConfig": {"servers": [{"name": "local", "transport": "stdio", "command": "unused"}]},
            })
            require(shared.status_code == 201, "creator fixture shared Bot unavailable")
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(128)
                config = dict(port=listener.getsockname()[1], sha=sha, accounts=accounts,
                              bot=shared.json()["bot"], zipPath=str(zip_path), skillFile=skill_file,
                              invalid_zip=denials)
                sys.__stdout__.write(json.dumps(config) + "\n")
                sys.__stdout__.flush()
                server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False,
                                                       log_level="critical", http="h11", loop="asyncio",
                                                       lifespan="off"))
                server.run(sockets=[listener])


_CREATOR_BROWSER_CHECKS = (
    "online_create", "zip_files", "online_edit", "local_import", "outsider_invisible",
    "outsider_denied", "collaborator_clone", "persona_and_skill_copied", "private_settings_stripped",
)
_CREATOR_BROWSER_COUNTS = ("page_errors", "console_errors", "unexpected_http_errors")


def validate_creator_bot_skills_browser(proof, sha):
    if not (isinstance(proof, dict)
            and proof.keys() == {"sha", *_CREATOR_BROWSER_CHECKS, *_CREATOR_BROWSER_COUNTS}
            and proof["sha"] == sha
            and all(proof.get(key) is True for key in _CREATOR_BROWSER_CHECKS)
            and all(type(proof.get(key)) is int and proof[key] == 0 for key in _CREATOR_BROWSER_COUNTS)):
        counts = {key: proof[key] for key in _CREATOR_BROWSER_COUNTS
                  if isinstance(proof, dict) and type(proof.get(key)) is int}
        raise FrontendCheckError("creator skills browser evidence incomplete", {"phase": "observations", **counts})
    return proof


def run_creator_bot_skills_browser(src, python, env, sha):
    import socket
    import threading

    root = src.parent
    layout = qa_project.layout(src)
    frontend = src / layout["frontend"]
    if os.name != "nt" and "PLAYWRIGHT_BROWSERS_PATH" not in env:
        cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
        env = dict(env, PLAYWRIGHT_BROWSERS_PATH=str(cache / "ms-playwright"))
    env = dict(env, HOME=str(root), USERPROFILE=str(root), XDG_CONFIG_HOME=str(root / "config"),
               DOKI_RUN_ALL_NEXT_DEV="1", PYTHON_DOTENV_DISABLED="1")
    children = dict(stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=os.name != "nt")
    backend = subprocess.Popen([python, "-I", "-B", HERE / "isolated_qa.py", "--serve-creator-bot-skills", src, sha],
                               cwd=src / layout["backend"], stdout=subprocess.PIPE, env=env, **children)
    next_server = None
    try:
        startup = []
        reader = threading.Thread(target=lambda: startup.append(backend.stdout.readline(65536)), daemon=True)
        reader.start()
        reader.join(75)
        if reader.is_alive() or not startup or not startup[0]:
            raise FrontendCheckError("creator skills fixture startup failed", {"phase": "fixture-startup"})
        config = json.loads(startup[0])
        require(config["sha"] == sha and type(config["port"]) is int and 1023 < config["port"] <= 65535,
                "creator fixture identity mismatch")
        denials = config.pop("invalid_zip", None)
        require(denials == {"restricted_file": 422, "outside_root": 422}, "missing ZIP rejection evidence")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        command = qa_project.frontend_command(qa_project.server(src), port, isolated=True)
        backend_url = f"http://127.0.0.1:{config['port']}"
        next_server = subprocess.Popen(command, cwd=frontend, stdout=subprocess.DEVNULL,
                                       env=dict(env, BACKEND_URL=backend_url, LP_BACKEND_URL=backend_url), **children)
        config.update(frontend=port, frontendPackage=str(frontend / layout["frontend_manifest"]))
        module = (HERE / "doki_qa.mjs").as_uri()
        launch = (f"import {{ runCreatorBotSkillsBrowser }} from {json.dumps(module)};"
                  "import { readFileSync } from 'node:fs';"
                  "let phase = 'startup'; try { console.log(JSON.stringify(await runCreatorBotSkillsBrowser("
                  "JSON.parse(readFileSync(0, 'utf8')), value => { phase = value; }))); }"
                  "catch { console.log(JSON.stringify({phase})); process.exitCode = 1; }")
        result = run(["node", "--input-type=module", "-e", launch], frontend, env,
                     timeout=190, input=json.dumps(config).encode())
        try:
            proof = json.loads(result.stdout.splitlines()[-1])
        except (IndexError, ValueError):
            proof = {}
        if result.returncode != 0:
            phase = proof.get("phase") if isinstance(proof, dict) else None
            if phase not in ("startup", "workbench-startup", "chromium-startup", "identities",
                             "workbench-navigation", "workbench-render", "workbench-identity",
                             "online-create", "zip", "online-edit", "local-import",
                             "share", "outsider", "clone", "observations"):
                phase = "browser"
            raise FrontendCheckError("creator skills browser execution failed", {"phase": phase})
        return dict(validate_creator_bot_skills_browser(proof, sha), invalid_zip=denials)
    finally:
        _stop_process_tree(next_server)
        _stop_process_tree(backend)


def run_loopback(src, python, env):
    """Real Next -> FastAPI -> CLI pull, using only disposable synthetic identities."""
    result = run([python, "-I", "-X", "utf8", HERE / "isolated_loopback.py", src], src / qa_project.layout(src)["backend"], env, timeout=420)
    require(result.returncode == 0, "isolated Next/FastAPI/CLI integration failed")
    proof = json.loads(result.stdout.splitlines()[-1])
    require(proof.get("passed") is True and proof.get("downloaded") == 1
            and proof.get("revoked") is True and proof.get("console_errors") == []
            and proof.get("origin_refusal") is True
            and proof.get("fallbacks") == 3 and proof.get("recovered") is True,
            "incomplete loopback integration evidence")
    return dict(integration=proof)


def run_consent_browser(src, env, evidence):
    frontend = src / qa_project.layout(src)["frontend"]
    page = frontend / "mtw-consent"
    page.mkdir()
    for decision in ("agree", "refuse"):
        shutil.copyfile(src / "consent-data" / (decision + ".json"), page / (decision + ".json"))
    (page / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">'
        '<div id="root"></div><script type="module" src="./preview.tsx"></script>', encoding="utf8")
    (page / "preview.tsx").write_text(qa_sources.text(src, "consent-page.tsx"), encoding="utf8")
    script = frontend / "mtw-consent.mjs"
    with script.open("xb") as output:
        output.write(qa_sources.text(src, "isolated-consent.mjs").encode("utf8"))
    proc = run(["node", script, evidence], frontend, env, timeout=150)
    if proc.returncode:
        raise ValueError("isolated consent UI did not match server decisions")
    result = json.loads(proc.stdout.splitlines()[-1])
    require(result == dict(surface="OperationWindow", transport="isolated_http_replay", agree="confirmed",
                           refuse="blocked", console_errors=[], unexpected_http=[]), "incomplete consent UI evidence")
    return result


def run_quest_gate_browser(src, env, evidence, row=None):
    frontend = src / qa_project.layout(src)["frontend"]
    page = frontend / "mtw-quest-gates"
    page.mkdir()
    for scenario in QUEST_GATE_SCENARIOS:
        projection = src / "quest-gate-data" / f"mtw-quest-gate-{scenario}.json"
        shutil.copyfile(projection, page / f"{scenario}.json")
    (page / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><link rel="icon" href="data:,">'
        '<title>MTW synthetic no-card quest</title><div id="root"></div>'
        '<script type="module" src="./preview.tsx"></script>', encoding="utf8")
    (page / "preview.tsx").write_text(qa_sources.text(src, "quest-gate-page.tsx"), encoding="utf8")
    proof = run(["node", "-e", qa_sources.text(src, "quest-gate-browser.cjs"), evidence], frontend, env, timeout=120)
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


def serve_guest_preview(src):
    import isolated_guard

    root = src.parent
    require(src.name == "src" and root.name.startswith("run-")
            and root.parent.name == "evaluate-scenario", "invalid Greystone snapshot")
    sys.path.insert(0, str(src / qa_project.layout(src)["backend"]))
    sys.dont_write_bytecode = True
    fixture_dir = src / qa_project.layout(src)["backend"] / "tests/fixtures/content"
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
        cwd=src / qa_project.layout(src)["backend"], env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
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
        proof = run(["node", "-e", qa_sources.text(src, "guest-preview-browser.cjs"), origin, npc],
                    src / qa_project.layout(src)["frontend"], browser_env, timeout=90)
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
    return {(*policy.LIVE_DOKI, DOKI_330_ISSUE): DOKI_330_CASE}.get((repository, branch, issue))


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
    require(home and state and (state["repository"], state["branch"]) == policy.LIVE_DOKI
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


def replay_interpreter(repo, revision):
    layout = qa_project.revision_layout(repo, revision)
    resources = qa_project.resources(policy.revision(repo, revision, policy.RESOURCES))
    return repo / layout["backend"] / resources["venv"] / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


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
    replay = qa_sources.pinned(repo, "replay-330.py")
    python = replay_interpreter(repo, DOKI_330_BASE)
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
            backend = src / qa_project.layout(src)["backend"]
            fixture = backend / "tests/test_mtw_doki_330_pinned.py"
            with fixture.open("x", encoding="utf-8") as stream:
                stream.write(replay)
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
    require(home and state and (state["repository"], state["branch"]) == policy.LIVE_DOKI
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
    fe_root = (worktree / qa_project.revision_layout(worktree, DOKI_321_TREE)["frontend"]).resolve()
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
    python = replay_interpreter(repo, DOKI_315_TREE)
    require(python.is_file(), "backend test interpreter missing")
    with tempfile.TemporaryDirectory(prefix="mtw-creator-recovery-") as tmp:
        root = Path(tmp).resolve()
        src = root / "src"
        extract(repo, src, recipe["tree"], False)
        backend = src / qa_project.layout(src)["backend"]
        fixture = backend / "tests/test_mtw_creator_recovery.py"
        with fixture.open("x", encoding="utf8") as stream:
            stream.write(qa_sources.pinned(repo, "replay-315.py"))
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


def run_h5_package_preview(repo, cases, sha):
    require(cases == [H5_PACKAGE_VALIDATION], "package preview requires the single creator package case")
    result = run_h5_package_validation(repo, sha)
    before = result["version"]
    row = result["cases"][H5_PACKAGE_VALIDATION]
    row["passed"] = result["passed"] = False
    with temporary_run_root(_paired_run_parent(), long_paths=True) as root:
        src = root / "src"
        env = clean_env(root)
        extract(repo, src, sha, True, setup=True)
        layout = qa_project.layout(src)
        python = prepare_matrix_python(src / layout["backend"], root, env)
        with test_dependencies(repo, before) as (_, modules):
            with dependencies(src / layout["frontend"], modules, env):
                try:
                    preview = run_paired_grants_browser(src, python, env, sha, package_preview=True)
                except FrontendCheckError as exc:
                    row["frontend_diagnostics"] = exc.diagnostics
                else:
                    row.update(preview, http_verified=True, browser_verified=True, passed=True)
                    result["passed"] = True
    require(versions(repo) == before, "version changed during H5 preview")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--case", action="append", required=True)
    parser.add_argument("--package-preview", action="store_true", help="补验隔离 H5 包上传与浏览器预览")
    parser.add_argument("--expected-sha", help="实测使用的完整部署 SHA，固定隔离路径及 time-binding、encounter、handover-with-cards、quest-gates-without-cards、guest-readonly-preview、browser-session-exchange、account-profile、h5-release-sod、remote-migration-guidance 必填")
    args = parser.parse_args()
    try:
        if args.package_preview:
            # Keep stdout machine-readable while setup reports progress.
            with redirect_stdout(sys.stderr):
                result = run_h5_package_preview(args.repo_dir.resolve(), args.case, args.expected_sha)
        elif DOKI_315_CASE in args.case:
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
    if len(sys.argv) == 4 and sys.argv[1] == "--serve-creator-bot-skills":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        serve_creator_bot_skills(Path(sys.argv[2]).resolve(), sys.argv[3])
    elif len(sys.argv) == 4 and sys.argv[1] in ("--serve-paired-grants", "--serve-h5-package-preview"):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        serve_paired_grants(Path(sys.argv[2]).resolve(), sys.argv[3],
                            package_preview=sys.argv[1] == "--serve-h5-package-preview")
    elif len(sys.argv) == 3 and sys.argv[1] == "--check-h5-package-snapshot":
        check_h5_package_snapshot(Path(sys.argv[2]).resolve())
    elif len(sys.argv) == 3 and sys.argv[1] == "--serve-guest-preview":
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
