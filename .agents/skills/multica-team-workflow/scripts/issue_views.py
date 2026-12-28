"""Install business and internal orchestration views without changing issues."""

from pathlib import Path
from multica_api import cli, load, parallel_reads, uncached_reads
from resources import Ledger, admin_owned, save
from native_contract import INTERNAL_ISSUE_LABELS, LEGACY_EXPLORE_LABEL

VIEW_LABELS = {
    "mtw:业务看板": INTERNAL_ISSUE_LABELS,
    "mtw:内部调度记录": INTERNAL_ISSUE_LABELS,
}


def _effective_view_labels(names, labels, duplicate_labels):
    effective = list(names)
    if (
        LEGACY_EXPLORE_LABEL in labels
        and LEGACY_EXPLORE_LABEL not in duplicate_labels
        and LEGACY_EXPLORE_LABEL not in effective
    ):
        effective.append(LEGACY_EXPLORE_LABEL)
    return effective


def rename_view(home, config, entry, name, apply, inventory):
    """Resume only a journaled, exact-ID rename after an uncertain response."""
    home = Path(home).resolve()
    journal = home / "issue-view-rename.json"
    expected = dict(id=entry["id"], old_name=entry["name"], name=name, query=entry["details"]["query"])
    if journal.exists() and load(journal) != expected:
        raise ValueError("Another saved view rename needs recovery")
    if any(v["id"] != entry["id"] and v["name"].casefold() == name.casefold()
           and v.get("scope_id") == config["project"] for v in inventory):
        raise ValueError("Managed view rename target already exists")
    target = dict(entry, name=name)
    fresh = cli("view", "get", entry["id"])
    validate_view(fresh, target if journal.exists() and fresh.get("name") == name else entry, config)
    print("Rename view", entry["id"], entry["name"], "→", name)
    if not apply:
        return
    save(journal, expected)
    if fresh["name"] != name:
        cli("view", "update", entry["id"], "--name", name)
    validate_view(cli("view", "get", entry["id"]), target, config)
    path = home / "resources.json"
    data = load(path)
    matches = [e for e in data["created"] if e["kind"] == "issue_view" and e["id"] == entry["id"]]
    if matches != [entry]:
        raise ValueError("View ledger changed during rename")
    matches[0]["name"] = name
    save(path, data)
    journal.unlink()


def validate_view(view, entry, config):
    if not admin_owned(view, config["owner"]) or any(view.get(k) != v for k, v in {
        "id": entry["id"], "name": entry["name"],
        "workspace_id": config["workspace"], "owner_id": config["owner"],
        "scope_type": "project", "scope_id": config["project"],
        "visibility": "workspace",
    }.items()) or view.get("query") != entry["details"]["query"]:
        raise ValueError("Managed issue view changed identity or filters; preserve it for review")


def ensure_issue_views(home, config, apply=False, *, force=False):
    home = Path(home).resolve()
    path = home / "resources.json"
    saved = load(path) if path.exists() else {}
    if saved and any(saved.get(k) != config.get(k) for k in ("owner", "workspace", "project", "repository", "repo_dir")):
        raise ValueError("Issue view ledger belongs to another installation")
    entries = saved.get("created", [])
    initial = parallel_reads({
        "views": lambda: cli("view", "list"),
        "labels": lambda: cli("label", "list"),
    })
    existing = initial["views"]
    if not isinstance(existing, list):
        raise ValueError("Incomplete saved view inventory")
    ledger = Ledger(home, config) if apply else None
    if ledger:
        ledger.require_resolved()
    # Retire only our exact ledger IDs; the combined internal view replaces QA.
    for entry in entries:
        if entry["kind"] != "issue_view" or entry["name"] not in ("QA 探索", "mtw:QA 探索"):
            continue
        present = any(v["id"] == entry["id"] for v in existing)
        if present:
            validate_view(cli("view", "get", entry["id"]), entry, config)
        print("Remove redundant managed view", entry["name"], entry["id"])
        if not apply:
            continue
        if present:
            with uncached_reads():
                validate_view(cli("view", "get", entry["id"]), entry, config)
            cli("view", "delete", entry["id"])
        remaining = cli("view", "list")
        if not isinstance(remaining, list) or any(v["id"] == entry["id"] for v in remaining):
            raise ValueError("Redundant QA view deletion not confirmed")
        data = load(path)
        if [e for e in data["created"] if e["kind"] == "issue_view" and e["id"] == entry["id"]] != [entry]:
            raise ValueError("Redundant view ledger changed")
        data["created"].remove(entry)
        save(path, data)
    raw_labels = [x for x in initial["labels"] if x.get("resource_type", "issue") == "issue"]
    labels = {}
    duplicate_labels = set()
    for row in raw_labels:
        if row["name"] in labels:
            duplicate_labels.add(row["name"])
        labels[row["name"]] = row["id"]
    tracked_by_name = {}
    for name in VIEW_LABELS:
        tracked = [e for e in entries if e["kind"] == "issue_view" and e["name"] in (name, name.removeprefix("mtw:"))]
        if len(tracked) > 1:
            raise ValueError("Ambiguous managed issue view")
        if tracked:
            tracked_by_name[name] = tracked[0]
    fetched_views = parallel_reads({
        entry["id"]: (lambda eid=entry["id"]: cli("view", "get", eid))
        for name, entry in tracked_by_name.items() if entry["name"] == name
    })
    keep_ids = set()
    for name, names in VIEW_LABELS.items():
        effective_names = _effective_view_labels(names, labels, duplicate_labels)
        tracked_entry = tracked_by_name.get(name)
        if tracked_entry:
            keep_ids.add(tracked_entry["id"])
            if tracked_entry["name"] != name:
                rename_view(home, config, tracked_entry, name, apply, existing)
                if not apply:
                    continue
                tracked_entry = dict(tracked_entry, name=name)
                view = cli("view", "get", tracked_entry["id"])
            else:
                view = fetched_views[tracked_entry["id"]]
            if not force:
                validate_view(view, tracked_entry, config)
                if any(n not in labels for n in names):
                    if not apply:
                        print("Update view", name, tracked_entry["id"])
                        continue
                    raise ValueError("Create workflow labels before installing issue views")
                if any(n in duplicate_labels for n in names):
                    raise ValueError("Ambiguous workflow label for issue views")
            else:
                if (not admin_owned(view, config["owner"]) or view.get("id") != tracked_entry["id"]
                        or view.get("workspace_id") != config["workspace"]
                        or view.get("owner_id") != config["owner"] or view.get("scope_type") != "project"
                        or view.get("scope_id") != config["project"]):
                    raise ValueError("Managed issue view changed ownership or project; preserve it for review")
                if any(n not in labels for n in names):
                    if not apply:
                        print("Update view", name, tracked_entry["id"])
                        continue
                    raise ValueError("Create workflow labels before installing issue views")
                if any(n in duplicate_labels for n in names):
                    raise ValueError("Ambiguous workflow label for issue views")
            query = {"labelFilters": [labels[n] for n in effective_names]}
            if name == "mtw:业务看板":
                query["negatedFilters"] = ["label"]
            target_entry = dict(tracked_entry, name=name, details=dict(query=query))
            drifted = (
                view.get("query") != query
                or (
                    force
                    and (
                        view.get("name") != name
                        or view.get("visibility") != "workspace"
                        or (view.get("display") or {}).get("viewMode", "board") != "board"
                    )
                )
            )
            if not drifted:
                print("Unchanged view", name)
                continue
            print("Update view", name, tracked_entry["id"])
            if not apply:
                continue
            update_args = ["--clear-filters", "--name", name, "--visibility", "workspace"]
            if force:
                update_args += ["--view-mode", "board"]
            for n in effective_names:
                update_args += ["--label", labels[n]]
            if name == "mtw:业务看板":
                update_args += ["--negate", "label"]
            cli("view", "update", tracked_entry["id"], *update_args)
            validate_view(cli("view", "get", tracked_entry["id"]), target_entry, config)
            data = load(path)
            for row in data["created"]:
                if row["kind"] == "issue_view" and row["id"] == tracked_entry["id"]:
                    row.update(name=name, details=dict(query=query))
            save(path, data)
            continue
        if any(v["name"].casefold() == name.casefold() and v.get("scope_id") == config["project"] for v in existing):
            raise ValueError("Saved view name already exists without this installation's exact ID")
        print("Create project shared view", name, "exclude" if name == "mtw:业务看板" else "include", ", ".join(effective_names))
        if not apply:
            continue
        if any(n not in labels for n in names):
            raise ValueError("Create workflow labels before installing issue views")
        if any(n in duplicate_labels for n in names):
            raise ValueError("Ambiguous workflow label for issue views")
        query = {"labelFilters": [labels[n] for n in effective_names]}
        args = []
        for n in effective_names:
            args += ["--label", labels[n]]
        if name == "mtw:业务看板":
            query["negatedFilters"] = ["label"]
            args += ["--negate", "label"]
        ledger.begin("issue_view", name, query=query)
        view = cli("view", "create", "--name", name, "--project", config["project"],
                   "--visibility", "workspace", "--view-mode", "board", *args)
        entry = dict(id=view.get("id"), name=name, details=dict(query=query))
        validate_view(view, entry, config)
        ledger.record("issue_view", view["id"], name, query=query)
        validate_view(cli("view", "get", view["id"]), entry, config)
        keep_ids.add(view["id"])
    if force:
        recorded = {e["id"]: e for e in entries if e.get("kind") == "issue_view"
                    and e.get("name") not in ("QA 探索", "mtw:QA 探索")}
        deleted = []
        for v in existing:
            vid = v.get("id")
            if not vid or vid in keep_ids or vid not in recorded:
                continue
            if (v.get("scope_type") != "project" or v.get("scope_id") != config["project"]
                    or v.get("owner_id") != config["owner"] or not admin_owned(v, config["owner"])
                    or v.get("workspace_id") != config["workspace"] or v.get("name") != recorded[vid]["name"]):
                continue
            print("Delete extra view", v.get("name", ""), vid)
            if apply:
                with uncached_reads():
                    live = cli("view", "get", vid)
                if (not admin_owned(live, config["owner"]) or any(live.get(k) != v[k]
                        for k in ("id", "name", "owner_id", "workspace_id", "scope_id", "scope_type"))):
                    raise ValueError("视图归属已变化，保留线上设置")
                cli("view", "delete", vid)
                deleted.append(vid)
        if apply and deleted:
            remaining = {v["id"] for v in cli("view", "list")}
            if any(vid in remaining for vid in deleted):
                raise ValueError("Extra view deletion not confirmed")
            from force_reconcile import prune_ledger
            prune_ledger(home, "issue_view", deleted)
