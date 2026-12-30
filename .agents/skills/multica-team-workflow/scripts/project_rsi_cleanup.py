"""Inventory and retire only this installation's project RSI resources."""
import re

from multica_api import load
from native_contract import RUN_TERMINAL, scope_digest
from project_rsi import HISTORY, require
from project_rsi_cases import JOURNAL, TITLE as REPAIR_TITLE
from project_rsi_runtime import BINDING, KEYS, TITLE, agent_name
from shared_cleanup import idle
from zero_token_runner import load_runner_binding


CASES = "project-rsi-cases"
CACHE = {BINDING, HISTORY, JOURNAL, CASES, "member-sync"}


def validate_cache(home):
    """A directory name alone is not ownership evidence for recursive cleanup."""
    if not any((home / name).exists() for name in CACHE):
        return
    require((home / "native.json").is_file() and (home / BINDING).is_file(), "缺少 RSI 安装绑定，保留缓存")
    state = load(home / "native.json")
    binding = load_runner_binding(home, state, filename=BINDING, title=TITLE, state_keys=KEYS)
    require(binding and binding.get("runtime_profile") and binding.get("daemon"), "RSI 绑定不完整")
    sync = home / "member-sync"
    if sync.exists():
        require(sync.is_dir() and sync.resolve() == sync, "成员同步回执目录异常")
        for entry in sync.iterdir():
            require(entry.is_file() and entry.resolve() == entry
                    and re.fullmatch(r"[0-9a-f]{64}\.json", entry.name), "未知成员同步回执")
            data = load(entry)
            require(data.get("scope") == scope_digest(state)
                    and re.fullmatch(r"[a-f0-9]{24}", data.get("release", "")), "成员同步回执归属不符")
    records = {}
    for name in (JOURNAL, HISTORY):
        path = home / name
        if path.exists():
            require(path.is_file(), "RSI 记录路径异常")
            data = load(path)
            require(isinstance(data, dict) and data.get("scope") == scope_digest(state), "RSI 记录归属不符")
            if name == JOURNAL:
                records = data["cases"]
    directory = home / CASES
    if not directory.exists():
        return
    require(directory.is_dir() and isinstance(records, dict), "RSI 案例目录异常")
    for root in directory.iterdir():
        require(root.is_dir() and re.fullmatch("[0-9a-f]{32}", root.name) and root.name in records,
                "存在未登记的 RSI 案例，保留缓存")
        case = records[root.name]
        require(case["packet"]["case"] == root.name and case["packet"]["issue"] == case["issue"]
                and case["packet"]["candidate"] == str(root / "candidate"), "RSI 案例身份不符")
        for entry in root.iterdir():
            if entry.name in {"candidate", "verification"}:
                require(entry.is_dir(), "RSI 快照目录异常")
                tree = entry if entry.name == "candidate" else entry / "multica-team-workflow"
                if tree != entry:
                    require(all(child == tree and child.is_dir() for child in entry.iterdir()),
                            "未知 RSI 验证目录，保留缓存")
                for path in tree.rglob("*"):
                    if path.is_dir():
                        continue
                    rel = path.relative_to(tree).as_posix()
                    require(path.is_file() and (rel in case.get("base", {})
                            or re.fullmatch(r"tests/test_rsi_[a-z0-9_]+\.(?:py|mjs)", rel)
                            or (path.parent.name == "__pycache__" and path.suffix == ".pyc")),
                            "未知 RSI 快照文件，保留缓存")
            else:
                require(entry.is_file() and entry.name in {"context.json", "report.json", "patch-receipt.json",
                        "verification.log", "node-verification.log", "submission.json"}, "未知 RSI 案例文件，保留缓存")


def plan(home, config, api, remote):
    if not (home / BINDING).is_file():
        return None
    b = load(home / BINDING)
    require(b["scope"] == scope_digest(config) and b["owner"] == config["owner"], "RSI 管理员或项目不符")
    engineer = b.get("engineer", {})
    listing = api("autopilot", "list")
    ids = {r["id"] for r in listing["autopilots"]}
    require(len(ids) == len(listing["autopilots"]) == listing.get("total", len(ids)), "RSI 规则清单不完整")
    rules, agents = [], []
    for node, name, rid, title in ((b, agent_name(b), b.get("autopilot"), TITLE),
                                   (engineer, agent_name(b, repair=True), engineer.get("rule"), REPAIR_TITLE)):
        if rid and rid in ids:
            detail = api("autopilot", "get", rid)
            rule = detail["autopilot"]
            expected = dict(id=rid, title=title, project_id=config["project"], workspace_id=config["workspace"],
                            description=node["prompt"], execution_mode="run_only", created_by_type="member",
                            created_by_id=config["owner"], assignee_type="agent", assignee_id=node["agent"])
            require(not detail.get("collaborators") and all(rule.get(k) == v for k, v in expected.items()),
                    "RSI 规则归属变化")
            if node is b:
                from project_rsi_setup import rule_info
                rule_info(b, api)
            else:
                require(not detail.get("triggers"), "RSI 修复规则已被修改")
            runs = api("autopilot", "runs", rid, "--limit", "20")["runs"]
            require(isinstance(runs, list) and all(r.get("status") in RUN_TERMINAL for r in runs),
                    "RSI 仍有未结束的运行")
            rules.append((rid, rule["status"]))
        aid = node.get("agent")
        if not aid:
            continue
        matches = [a for a in remote if a.get("id") == aid]
        require(len(matches) == 1, "RSI 节点身份无法核实")
        agent = matches[0]
        require(agent.get("owner_id") == config["owner"] and agent.get("workspace_id") == config["workspace"]
                and agent.get("name") == name and agent.get("runtime_id") == node["runtime"]
                and agent.get("permission_mode") == "private", "RSI 节点归属变化")
        if not agent.get("archived_at"):
            require(agent.get("instructions") == node["instructions"], "RSI 节点指令变化")
            idle(api, agent)
            agents.append(aid)
    profiles = [p for p in api("runtime", "profile", "list") if p["id"] == b["runtime_profile"]]
    profile = None
    if profiles:
        p, = profiles
        require(p["daemon_id"] == b["daemon"] and p["display_name"] == "mtw-project-rsi-" + b["scope"]
                and p["protocol_family"] == "claude" and p["command_name"] == b["command_name"]
                and p["fixed_args"] == b["fixed_args"], "RSI 运行配置归属变化")
        if p["enabled"]:
            profile = p["id"]
    return dict(rules=rules, agents=agents, profile=profile) if rules or agents or profile else None


def retire(home, config, api, expected, finish):
    from multica_api import hydrate_instructions

    def current():
        remote = api("agent", "list", "--include-archived")
        hydrate_instructions(remote, api, predicate=lambda a: a["id"] in expected["agents"])
        return plan(home, config, api, remote)

    require(current() == expected, "RSI 清理清单已变化")
    for rid, status in expected["rules"]:
        if status == "active":
            api("autopilot", "update", rid, "--status", "paused")
    paused = dict(expected, rules=[(rid, "paused") for rid, _ in expected["rules"]])
    require(current() == paused, "RSI 规则暂停或空闲状态未确认")
    for rid, _ in paused["rules"]:
        api("autopilot", "delete", rid, json_output=False)
        finish("project_rsi_rule:" + rid)
    for aid in expected["agents"]:
        fresh = current()
        require(fresh and not fresh["rules"] and aid in fresh["agents"], "RSI 节点归属或规则已变化")
        api("agent", "archive", aid)
        finish("project_rsi_agent:" + aid)
    if expected["profile"]:
        require(current() == dict(expected, rules=[], agents=[]), "RSI 专用运行配置已变化")
        api("runtime", "profile", "update", expected["profile"], "--disabled")
        finish("project_rsi_profile:" + expected["profile"])
