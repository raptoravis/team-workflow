"""Inspect and disconnect retired Generalbot GitHub event hooks."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from urllib.parse import urlsplit
from uuid import uuid4

from general_delivery import github
from installation_lock import installation_lock
from multica_api import check_scope, cli, load
from native_autopilots import general_rule_matches, legacy_specs, validate_schedule
from resources import check_trigger_owners, save

LANES = ("general_commits", "general_release")
REASONS = frozenset({
    "quota_exceeded", "event_filtered", "payload_filtered", "trigger_disabled",
    "autopilot_paused", "autopilot_archived", "runtime_offline", "agent_busy",
})


def hook_metadata(hook):
    """Allowlist public metadata; config can contain a calling credential and secret."""
    response = hook.get("last_response") or {}
    return dict(id=hook.get("id"), active=hook.get("active"), events=hook.get("events"),
                host=urlsplit((hook.get("config") or {}).get("url") or "").hostname,
                last_response={k: response.get(k) for k in ("code", "status")})


def webhook_endpoint(trigger, origin):
    """Use the server URL or its documented webhook_path; never infer a token route."""
    endpoint = trigger.get("webhook_url")
    if not endpoint:
        path = trigger.get("webhook_path")
        if not path:
            return None
        parsed_path = urlsplit(path)
        if not path.startswith("/") or path.startswith("//") or parsed_path.netloc or parsed_path.query or parsed_path.fragment:
            raise ValueError("Unexpected webhook path; preserve existing configuration")
        endpoint = origin.rstrip("/") + path
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("An authoritative HTTPS webhook endpoint is required")
    return endpoint


def connection(endpoint, hooks, event):
    if not endpoint:
        return dict(status="credential_unavailable", hook_ids=[])
    matches = [h for h in hooks if (h.get("config") or {}).get("url") == endpoint]
    if not matches:
        status = "not_configured"
    elif not any(h.get("active") is True for h in matches):
        status = "disabled"
    elif not any(h.get("active") is True and h.get("events") == [event] for h in matches):
        status = "event_mismatch"
    elif not any(h.get("active") is True and h.get("events") == [event]
                 and (h.get("config") or {}).get("content_type") == "json"
                 and str((h.get("config") or {}).get("insecure_ssl")) == "0" for h in matches):
        status = "configuration_mismatch"
    else:
        status = "configured"
    return dict(status=status, hook_ids=[h["id"] for h in matches])


def _read(api, *args, **kwargs):
    # A CLI error can contain a response or URL. Never forward it to the terminal.
    try:
        return api(*args, **kwargs)
    except (RuntimeError, OSError, ValueError):
        raise RuntimeError("Multica webhook inspection failed; CLI response withheld") from None


def _server_origin(api):
    # Official config show allowlists non-secret settings; never open the config file.
    text = _read(api, "config", "show", json_output=False)
    origin = next((line.partition(":")[2].strip() for line in text.splitlines()
                   if line.startswith("server_url:")), "")
    parsed = urlsplit(origin)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("The CLI profile must expose its existing HTTPS server origin")
    return origin.rstrip("/")


def _inspect(state, api, github_api):
    """Keep credential-bearing plans private; only the allowlisted report leaves this module."""
    specs = legacy_specs(state)
    if not all(state.get(specs[lane]["state_key"]) or state.get("retired_" + specs[lane]["state_key"]) for lane in LANES):
        raise ValueError("No recorded Generalbot commit and release rules to inspect")
    origin = _server_origin(api)
    hooks = []
    plans = []
    page = 1
    while True:
        rows = github_api(state, f"hooks?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("Incomplete GitHub hook inventory")
        hooks.extend(rows)
        if len(rows) < 100:
            break
        page += 1
    result = dict(repository=state["repository"], branch=state["branch"], project=state["project"],
                  github=dict(hook_read="allowed", hook_write="not_probed",
                              hooks=[hook_metadata(h) for h in hooks]), rules={})
    for lane in LANES:
        spec = specs[lane]
        rid = state.get(spec["state_key"]) or state["retired_" + spec["state_key"]]
        detail = _read(api, "autopilot", "get", rid, "--show-secrets")
        rule, triggers = detail["autopilot"], detail.get("triggers")
        if not general_rule_matches(state, lane, rule):
            raise ValueError("Generalbot webhook rule identity changed; preserve existing configuration")
        validate_schedule(triggers, spec)
        check_trigger_owners(triggers, state["owner"], rid)
        trigger, = triggers
        endpoint = webhook_endpoint(trigger, origin)
        ingress = connection(endpoint, hooks, spec["filters"][0]["event"])
        plans.append(dict(lane=lane, rule=rule, trigger=trigger, endpoint=endpoint, connection=ingress))
        deliveries = _read(api, "autopilot", "deliveries", rid, "--limit", "20")
        runs = _read(api, "autopilot", "runs", rid, "--limit", "20")
        receipts = []
        for row in deliveries["deliveries"]:
            receipt = {k: row.get(k) for k in ("id", "trigger_id", "event", "status", "autopilot_run_id", "received_at")}
            reason = row.get("reason_code") or row.get("error")
            receipt["reason_code"] = reason if reason in REASONS else ("other" if reason else None)
            receipts.append(receipt)
        result["rules"][lane] = dict(
            autopilot_id=rid, status=rule["status"], can_write=rule.get("can_write"),
            trigger={k: trigger.get(k) for k in ("id", "kind", "enabled", "event_filters", "last_fired_at", "has_signing_secret")},
            connection=ingress,
            delivery_total=deliveries["total"], deliveries=receipts, run_total=runs["total"],
            runs=[{k: row.get(k) for k in ("id", "source", "status", "trigger_id", "triggered_at")}
                  for row in runs["runs"]],
        )
    return result, plans


def diagnose(state, api=cli, github_api=github):
    return _inspect(state, api, github_api)[0]


def github_patch(state, endpoint, payload):
    root = "repos/" + state["repository"].split("/", 1)[1]
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "PATCH", root + "/" + endpoint, "--input", "-"],
        input=json.dumps(payload), capture_output=True, encoding="utf-8", timeout=30, check=False)
    if result.returncode:
        raise RuntimeError("GitHub hook update unconfirmed; response withheld, inspect the operation record")
    return json.loads(result.stdout) if result.stdout.strip() else None


def connect(home, state, api=cli, github_api=github, post=None):
    raise ValueError("Generalbot commit monitoring and release tracking are retired; repository hooks cannot be connected")


def disconnect(home, state, api=cli, github_api=github, patch=github_patch):
    """Disable only exact, dedicated hooks after both recorded rules have been paused."""
    if _read(api, "user", "profile", "get").get("id") != state["owner"]:
        raise ValueError("Only the original installation owner may disconnect repository hooks")
    report, plans = _inspect(state, api, github_api)
    if any(p["rule"]["status"] != "paused" or not p["endpoint"] for p in plans):
        raise ValueError("Pause both recorded rules and verify their endpoints before disconnecting hooks")
    targets = []
    for plan in plans:
        event = legacy_specs(state)[plan["lane"]]["filters"][0]["event"]
        for hid in plan["connection"]["hook_ids"]:
            hook = github_api(state, f"hooks/{hid}")
            if ((hook.get("config") or {}).get("url") != plan["endpoint"] or hook.get("events") != [event]
                    or (hook.get("config") or {}).get("secret")):
                raise ValueError("Hook identity or dedicated event changed; preserve existing hooks")
            if hook.get("active"):
                targets.append((plan, hook))
    if not targets:
        return dict(result="unchanged", diagnosis=report)
    path = Path(home) / ("general-webhook-disconnect-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
                         + uuid4().hex[:8] + ".json")
    record = dict(repository=state["repository"], project=state["project"], workspace=state["workspace"],
                  branch=state["branch"], attempted=[], disabled=[], result="unconfirmed")
    save(path, record)
    for plan, hook in targets:
        fresh = _read(api, "autopilot", "get", plan["rule"]["id"], "--show-secrets")
        current = github_api(state, f"hooks/{hook['id']}")
        if fresh["autopilot"] != plan["rule"] or fresh.get("triggers") != [plan["trigger"]] or current != hook:
            raise ValueError("Webhook identity changed before disconnecting; inspect the operation record")
        record["attempted"].append(dict(lane=plan["lane"], hook_id=hook["id"], autopilot_id=plan["rule"]["id"]))
        save(path, record)
        # Retired Generalbot hooks were created without signing secrets. No config is changed.
        patch(state, f"hooks/{hook['id']}", dict(active=False))
        confirmed = github_api(state, f"hooks/{hook['id']}")
        if (confirmed.get("active") is not False or confirmed.get("events") != hook["events"]
                or confirmed.get("config") != hook.get("config")):
            raise ValueError("Hook disablement unconfirmed; inspect the operation record without retrying")
        record["disabled"].append(dict(lane=plan["lane"], **hook_metadata(confirmed)))
        save(path, record)
    record["result"] = "disconnected"
    save(path, record)
    return dict(result=record["result"], operation_record=str(path), disabled=record["disabled"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Credentials from the official autopilot get --show-secrets interface stay in memory. "
        "Zero runs do not prove missing ingress: inspect connection and delivery receipts separately. "
        "Missing absolute webhook URLs use the documented server webhook_path and the existing CLI server origin. "
        "--disconnect disables only exact dedicated push/workflow_run hooks after their rules are paused."))
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--connect", action="store_true", help="Retired; connections are no longer supported")
    parser.add_argument("--disconnect", action="store_true", help="Disable dedicated hooks for the retired rules")
    args = parser.parse_args()
    try:
        home = Path(args.state_dir).expanduser().resolve()
        state = load(home / "native.json")
        check_scope(state)
        if args.connect:
            result = connect(home, state)
        elif args.disconnect:
            with installation_lock(home / "general-webhooks"):
                result = disconnect(home, state)
        else:
            result = diagnose(state)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        parser.exit(1, "Webhook operation could not be completed; no automatic retry. Inspect any general-webhook-disconnect operation record\n")


if __name__ == "__main__":
    main()
