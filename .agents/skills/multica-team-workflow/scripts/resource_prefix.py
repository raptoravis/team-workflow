"""One-time, exact-ID installation migration for managed resource display names."""

from pathlib import Path
from multica_api import cli, issue_title, load, tags
from resources import admin_owned, save


def prefixed(name):
    return name if name.startswith("mtw:") else "mtw:" + name.removeprefix("mtw-")


def migrate_resources(home, config, apply=False):
    from native_contract import canonical_text
    home = Path(home).resolve()
    path = home / "resources.json"
    if not path.exists():
        return
    data = load(path)
    for field in ("owner", "workspace", "project", "repository", "repo_dir"):
        if data.get(field) != config.get(field):
            raise ValueError("Resource prefix migration scope changed")
    if apply and data.get("pending"):
        raise ValueError("Unconfirmed resource creation; verify exact IDs before migrating prefixes")
    journal = home / "resource-prefix-pending.json"
    for entry in data["created"]:
        kind, id_, name = entry["kind"], entry["id"], entry["name"]
        # Autopilots are migrated in-place by native_autopilots.install_rules() via TITLES.
        if kind not in {"workflow", "control_issue"}:
            continue
        target = issue_title(name, "control") if kind == "control_issue" else prefixed(name)
        if name == target:
            continue
        pending = dict(kind=kind, id=id_, old_name=name, name=target)
        if journal.exists() and load(journal) != pending:
            raise ValueError("Another managed resource rename needs recovery")
        def read():
            if kind == "workflow":
                rows = cli("workflow", "list")
                row = next((r for r in rows if r["id"] == id_), None)
                if (not admin_owned(row, config["owner"], workspace=config["workspace"])
                        or row.get("owner_id") != config["owner"]
                        or set(row.get("project_ids", [])) - {config["project"]}):
                    raise ValueError("Managed workflow ownership changed")
                return row, "name"
            row = cli("issue", "get", id_)
            if (not admin_owned(row, config["owner"], workspace=config["workspace"], recorded=True)
                    or row.get("project_id") != config["project"]
                    or canonical_text(row.get("description")) != canonical_text(entry["details"]["description"])):
                raise ValueError("Managed control issue changed")
            return row, "title"
        row, key = read()
        if row[key] != name and not (journal.exists() and row[key] == target):
            raise ValueError("Managed resource name changed outside this migration")
        print("Rename managed resource", kind, id_, name, "→", target)
        if not apply:
            continue
        save(journal, pending)
        if row[key] != target:
            if kind == "control_issue":
                cli("issue", "update", id_, "--title", target, "--no-start")
            else:
                cli(kind, "update", id_, "--" + key, target)
        if read()[0][key] != target:
            raise ValueError("Resource rename not confirmed")
        fresh = load(path)
        recorded = [e for e in fresh["created"] if e["kind"] == kind and e["id"] == id_]
        if recorded != [entry]:
            raise ValueError("Resource ledger changed during rename")
        recorded[0]["name"] = target
        save(path, fresh)
        journal.unlink()
    migrate_sessions(home, config, apply)


def migrate_sessions(home, config, apply=False):
    """Backfill internal and business issues with a verified MTW origin."""
    from native_contract import (
        CATALOG_LABEL,
        CI_REPAIR_LABEL,
        FEATURE_LABEL,
        QA_OPTIMIZATION_LABEL,
        TESTCASE_LABEL,
        scope_digest,
        work_item_source_valid,
    )
    path = Path(home) / "native.json"
    if not path.exists():
        return
    state = load(path)
    if any(state.get(k) != config.get(k) for k in ("workspace", "project", "owner", "repository", "branch")):
        raise ValueError("Issue prefix migration scope changed")
    dispatcher = (state.get("agents") or [{}])[0].get("agent_id")
    if not dispatcher:
        return
    scope = scope_digest(config)
    origins = state.get("embedded") or {}
    if origins.get("native_scope", scope) != scope or origins.get("dispatcher_agent", dispatcher) != dispatcher:
        raise ValueError("Issue origin registry changed")
    from workflow_admin import project_issues
    rows = list(project_issues(
        config, cli, fields="id,title,project_id,creator_type,creator_id,metadata,labels", verify_project=False,
    ))
    def managed_kind(item):
        if work_item_source_valid(item, origins.get("qa_origin_agent_ids", []),
                                  origins.get("issue_origin_agent_ids", []), scope, config["project"],
                                  origins.get("test_origin_agent_ids", []),
                                  origins.get("verify_origin_agent_ids", [])):
            item_tags = tags(item)
            if QA_OPTIMIZATION_LABEL in item_tags:
                return "opt"
            if TESTCASE_LABEL in item_tags:
                return "testcase"
            if CATALOG_LABEL in item_tags:
                return "catalog"
            return "feature" if FEATURE_LABEL in item_tags else "bug"
        allowed_creators = ({dispatcher, origins.get("explore_agent")} | set(origins.get("issue_origin_agent_ids", []))) - {None}
        if (item.get("project_id") == config["project"] and item.get("creator_type") == "agent"
                and item.get("creator_id") in allowed_creators
                and (item.get("metadata") or {}).get("mtw_native_scope") == scope):
            title = item["title"].removeprefix("mtw:")
            if title.startswith(("[QA Session]", "[qa]", "[explore]")) and (tags(item) & {"mtw:type:explore", "mtw:type:qa-session"}):
                return "explore" if "mtw:type:explore" in tags(item) else "qa"
            if item.get("creator_id") == dispatcher and title.startswith(("[CI Repair]", "[ci]")) and CI_REPAIR_LABEL in tags(item):
                return "ci"

    creators = {}
    for item in rows:
        kind = managed_kind(item)
        if not kind:
            continue
        target = issue_title(item["title"], kind)
        if target == item["title"]:
            continue
        # A team member's node may take part in dispatch without giving the
        # administrator permission to rename issues it created.
        aid = item.get("creator_id")
        if not aid or item.get("creator_type") != "agent":
            continue
        if aid not in creators:
            agent = cli("agent", "get", aid)
            creators[aid] = (agent.get("id") == aid and agent.get("owner_id") == config["owner"]
                             and agent.get("workspace_id") == config["workspace"] and admin_owned(agent, config["owner"]))
        if not creators[aid]:
            continue
        print("Prefix MTW issue", item["id"], target)
        if apply:
            fresh = cli("issue", "get", item["id"])
            if (fresh["id"] != item["id"] or fresh.get("creator_id") != aid
                    or managed_kind(fresh) != kind or fresh["title"] != item["title"]):
                raise ValueError("MTW issue changed; preserve for review")
            if cli("issue", "runs", item["id"], "--active"):
                print("Defer active MTW issue until next update", item["id"])
                continue
            cli("issue", "update", item["id"], "--title", target, "--no-start")
            if cli("issue", "get", item["id"])["title"] != target:
                raise ValueError("MTW issue rename not confirmed")
