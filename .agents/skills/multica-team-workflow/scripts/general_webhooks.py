"""Inspect Generalbot GitHub ingress; --connect only adds missing, exact repository hooks."""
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
from native_autopilots import general_rule_matches, rule_specs, validate_schedule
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
    specs = rule_specs(state)
    if not all(lane in specs and state.get(specs[lane]["state_key"]) for lane in LANES):
        raise ValueError("Install the GitHub Generalbot commit and release rules first")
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
        rid = state[spec["state_key"]]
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


def github_post(state, endpoint, payload):
    # The read helper has already validated the exact GitHub repository.
    root = "repos/" + state["repository"].split("/", 1)[1]
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "POST", root + "/" + endpoint, "--input", "-"],
        input=json.dumps(payload), capture_output=True, encoding="utf-8", timeout=30, check=False)
    if result.returncode:
        raise RuntimeError("GitHub hook write failed; response withheld, inspect the rollback record")
    return json.loads(result.stdout) if result.stdout.strip() else None


def connect(home, state, api=cli, github_api=github, post=github_post):
    """Add missing hooks only, journaling safe rollback IDs before and after every write."""
    if _read(api, "user", "profile", "get").get("id") != state["owner"]:
        raise ValueError("Only the original installation owner may connect repository hooks")
    report, plans = _inspect(state, api, github_api)
    for plan in plans:
        if (not plan["rule"].get("can_write") or plan["rule"]["status"] != "active"
                or plan["connection"]["status"] not in ("configured", "not_configured")
                or plan["trigger"].get("has_signing_secret")):
            raise ValueError("Preserve existing hooks: permission, pause, signing, or ingress configuration needs owner review")
    missing = [p for p in plans if p["connection"]["status"] == "not_configured"]
    if not missing:
        return dict(result="unchanged", diagnosis=report)
    path = Path(home) / ("general-webhook-connect-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
                         + uuid4().hex[:8] + ".json")
    record = dict(repository=state["repository"], project=state["project"], workspace=state["workspace"],
                  branch=state["branch"], before=report, attempted=[], created=[], result="unconfirmed",
                  rollback="Delete only the hook IDs in created using the GitHub repository hooks API; do not change pre-existing hooks")
    save(path, record)
    for plan in missing:
        # An owner or installer can rotate or retarget a trigger after the preview.
        fresh = _read(api, "autopilot", "get", plan["rule"]["id"], "--show-secrets")
        if fresh["autopilot"] != plan["rule"] or fresh.get("triggers") != [plan["trigger"]]:
            raise ValueError("Webhook identity changed before connection; preserve the rollback record")
        record["attempted"].append(dict(lane=plan["lane"], autopilot_id=plan["rule"]["id"],
                                        trigger_id=plan["trigger"]["id"]))
        save(path, record)
        event = rule_specs(state)[plan["lane"]]["filters"][0]["event"]
        created = post(state, "hooks", dict(name="web", active=True, events=[event], config=dict(
            url=plan["endpoint"], content_type="json", insecure_ssl="0")))
        entry = dict(lane=plan["lane"], **hook_metadata(created))
        record["created"].append(entry)
        save(path, record)
        confirmed = github_api(state, f"hooks/{created['id']}")
        if ((confirmed.get("config") or {}).get("url") != plan["endpoint"]
                or confirmed.get("active") is not True or confirmed.get("events") != [event]
                or (confirmed.get("config") or {}).get("content_type") != "json"
                or str((confirmed.get("config") or {}).get("insecure_ssl")) != "0"):
            raise ValueError("GitHub hook readback did not confirm the new connection; inspect the rollback record")
        entry["configuration_verified"] = True
        # GitHub ping is filtered by the exact business-event rules and starts no Run.
        post(state, f"hooks/{created['id']}/pings", {})
        entry["ping_requested"] = True
        save(path, record)
    record["result"] = "configured_awaiting_delivery"
    save(path, record)
    return dict(result=record["result"], rollback_record=str(path), created=record["created"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Credentials from the official autopilot get --show-secrets interface stay in memory. "
        "Zero runs do not prove missing ingress: inspect connection and delivery receipts separately. "
        "Missing absolute webhook URLs use the documented server webhook_path and the existing CLI server origin. "
        "--connect adds only missing push/workflow_run hooks and requests a filtered ping; "
        "it never changes existing hooks, permissions, pauses, or quota protection."))
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--connect", action="store_true", help="Explicitly authorize adding missing GitHub repository hooks")
    args = parser.parse_args()
    try:
        home = Path(args.state_dir).expanduser().resolve()
        state = load(home / "native.json")
        check_scope(state)
        if args.connect:
            with installation_lock(home / "general-webhooks"):
                result = connect(home, state)
        else:
            result = diagnose(state)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        parser.exit(1, "Webhook operation could not be completed; no automatic retry. Inspect any general-webhook-connect rollback record\n")


if __name__ == "__main__":
    main()
