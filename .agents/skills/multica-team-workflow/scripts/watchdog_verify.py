"""Verify an installed watchdog using both Multica history and local evidence."""
import argparse
import json
from pathlib import Path

from multica_api import check_scope, cli, restore_api_context
from watchdog_identity import pinned_rules
from zero_token_runner import confirm_runner_installation

_ALLOWED_NOTICES = frozenset({"sent", "skipped_dedupe", "unconfigured", "disabled", "event_disabled", "unmapped"})


def _validate_watchdog_proof(proof, state):
    if state.get("scan_autopilot_id") and (proof.get("catalog") or {}).get("status") in (None, "unverified"):
        raise ValueError("Scan catalog not verified by watchdog")
    if proof["status"] not in ("active", "paused", "degraded", "awaiting_run") or set(proof["notices"]) - _ALLOWED_NOTICES:
        raise ValueError("Watchdog failed or notifications were not delivered")


@restore_api_context
def confirm(home, *, api=None, require_recent_run=True):
    return confirm_runner_installation(
        home, api=api or cli, check_scope_fn=check_scope,
        binding_filename="watchdog-binding.json", runtime_script="watchdog_runtime.py",
        title="Watchdog", label="watchdog",
        validate_binding=lambda binding, state: binding.get("rules") == pinned_rules(state),
        require_active_rule=True, require_recent_run=require_recent_run,
        receipt_path="watchdog-run.json", receipt_error="Watchdog release or scope mismatch",
        validate_receipt=lambda proof, binding: proof.get("lanes") == len(binding["rules"]),
        runs_limit=1, pick_first_schedule_run=False, max_receipt_age=600,
        require_future_next_run=True, validate_post_run=_validate_watchdog_proof,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(confirm(args.state_dir.resolve())))
