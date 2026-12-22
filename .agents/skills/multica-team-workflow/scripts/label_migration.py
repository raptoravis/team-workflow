"""Upgrade owned Issue labels in place, preserving IDs and attachments."""

from collections import Counter
from pathlib import Path

from multica_api import load
from native_contract import LABEL_PREFIX, WORKFLOW_LABELS, scope_digest
from resources import SCOPE, save


def _catalog(api, plan):
    rows = [row for row in api("label", "list") if row.get("resource_type", "issue") == "issue"]
    by_id = {row["id"]: row for row in rows}
    if len(by_id) != len(rows):
        raise ValueError("标签目录中有重复 ID")
    for key, (old, new) in plan.items():
        if key not in by_id or by_id[key]["name"] not in (old, new):
            raise ValueError(f"旧标签 ID 或名称发生变化，停止迁移 {old}")
        if any(row["id"] != key and row["name"].casefold() == new.casefold() for row in rows):
            raise ValueError(f"目标标签已被其他 ID 占用 {new}")
    return by_id


def _check_usage(api, config, plan, catalog):
    seen, counts = set(), Counter()
    attachments = {}
    scope = scope_digest(config)
    while True:
        page = api("issue", "list", "--include-closed", "--limit", "100", "--offset", str(len(seen)),
                   "--fields", "id,project_id,labels,metadata")
        for issue in page["issues"]:
            if issue["id"] in seen:
                raise ValueError("标签迁移检查返回重复工单")
            seen.add(issue["id"])
            metadata = issue.get("metadata") or {}
            labels = issue.get("labels") or []
            used = {label["id"] for label in labels} & plan.keys()
            owned = issue.get("project_id") == config["project"] and metadata.get("mtw_native_scope") == scope
            if used and not owned:
                raise ValueError(f"其他项目或范围仍使用旧标签，停止迁移 {issue['id']}")
            if owned and any(label["id"] not in plan and LABEL_PREFIX + label.get("name", "") in WORKFLOW_LABELS
                             for label in labels):
                raise ValueError(f"旧标签未记录在本套账本，需先核实归属 {issue['id']}")
            if owned and (metadata.get("mtw_native_handoff") or
                          metadata.get("mtw_ticket") and metadata["mtw_ticket"] != metadata.get("mtw_consumed")):
                raise ValueError(f"等待在途执行和交接完成后再迁移标签 {issue['id']}")
            counts.update(used)
            if used:
                attachments[issue["id"]] = used
        if not page["has_more"]:
            break
        if not page["issues"]:
            raise ValueError("无法完整读取标签使用范围")
    for key, (old, _) in plan.items():
        if catalog[key].get("usage_count") != counts[key]:
            raise ValueError(f"无法确认旧标签的全部使用范围 {old}")
    return attachments


def migrate_labels(home, config, api, *, expected_plan=None):
    """Preview an ID -> (old, new) plan, or apply only the exact preview supplied."""
    path = Path(home) / "resources.json"
    if path.is_symlink() or path.resolve() != path:
        raise ValueError("Redirected label ledger")
    data = load(path) if path.exists() else {"created": []}
    records = [row for row in data["created"] if row["kind"] == "label"
               and LABEL_PREFIX + row["name"] in WORKFLOW_LABELS]
    plan = {row["id"]: (row["name"], LABEL_PREFIX + row["name"]) for row in records}
    if len(plan) != len(records) or len(set(plan.values())) != len(records):
        raise ValueError("重复的标签账本记录")
    if expected_plan is not None and plan != expected_plan:
        raise ValueError("标签迁移计划在预览后发生变化，请重新预览")
    if not records:
        native_file = path.with_name("native.json")
        if native_file.exists():
            previous = load(native_file).get("embedded", {}).get("qa_bug_source_label")
            if previous and LABEL_PREFIX + previous in WORKFLOW_LABELS and not any(
                row["kind"] == "label" and row["name"] in WORKFLOW_LABELS for row in data["created"]
            ):
                raise ValueError("旧安装没有可核实的标签账本，需先确认标签归属")
        return plan
    if data.get("pending") or any(data.get(key) != config[key] for key in SCOPE):
        raise ValueError("标签账本归属不符或有未确认资源")
    catalog = _catalog(api, plan)
    attachments = _check_usage(api, config, plan, catalog)
    for key, (old, new) in plan.items():
        print("Rename label", key, old, "->", new)
    if expected_plan is not None:
        # Lost responses and failed ledger writes are recoverable by the same exact IDs.
        live_catalog = _catalog(api, plan)
        for key, (old, new) in plan.items():
            current = live_catalog[key]
            if current.get("usage_count") != catalog[key].get("usage_count"):
                raise ValueError(f"更新期间标签使用范围变化 {old}")
            if current["name"] == old:
                if load(path) != data:
                    raise ValueError("迁移期间资源账本有变化")
                api("label", "update", key, "--name", new)
        confirmed = _catalog(api, plan)
        if any(confirmed[k]["name"] != new for k, (_, new) in plan.items()):
            raise ValueError("标签改名回读失败")
        if _check_usage(api, config, plan, confirmed) != attachments:
            raise ValueError("迁移期间工单标签关联发生变化")
        if load(path) != data:
            raise ValueError("迁移期间资源账本有变化")
        for row in records:
            row["name"] = plan[row["id"]][1]
        save(path, data)
    return plan
