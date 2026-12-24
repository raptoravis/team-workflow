"""Explicit, installation-scoped runtime changes without replacing bot identities."""

import copy
import re
import shlex


def parse_switches(raw):
    result = {}
    for token in shlex.split(raw or ""):
        source, sep, target = token.partition("=")
        source = source.lower()
        if (not sep or not target or source in result
                or not re.fullmatch(r"(?:(?:qa|dev|review|verify|dispatch|explore|test|testcase|issue|scan|feature|general)\.)?[a-z0-9_-]+", source)):
            raise ValueError("Use --switch-engine 'codex=antigravity dev.claude=RUNTIME_UUID' without duplicate sources")
        result[source] = target
    return result


_ROLE_ALIASES = {"feature": ("feature", "scan"), "scan": ("scan", "feature"), "testcase": ("testcase", "test"), "test": ("test", "testcase")}


def switch_target(node, switches):
    role = node["role"][:-3].lower()
    engine = node["engine"].lower()
    roles = _ROLE_ALIASES.get(role, (role,))
    for r in roles:
        if r + "." + engine in switches:
            return switches[r + "." + engine]
    if engine in switches:
        return switches[engine]
    source = node.get("engine_switch_source")
    if source:
        for r in roles:
            if r + "." + source in switches:
                return switches[r + "." + source]
        return switches.get(source)
    return None


def validate_switches(switches, nodes):
    keys = set()
    for n in nodes:
        role = n["role"][:-3].lower()
        roles = _ROLE_ALIASES.get(role, (role,))
        for engine in (n["engine"].lower(), n.get("engine_switch_source")):
            if not engine:
                continue
            keys.add(engine)
            for r in roles:
                keys.add(r + "." + engine)
    unknown = switches.keys() - keys
    if unknown:
        raise ValueError("No cached active bot matches --switch-engine: " + ", ".join(sorted(unknown)))


def switch_workers(previous, rows, switches):
    if not switches:
        return previous
    updated = copy.deepcopy(previous)
    bindings = updated.setdefault("bindings", {})
    for node in updated.get("agents", []):
        target = switch_target(node, switches)
        if not target:
            continue
        original = bindings.get(node["agent_name"])
        if not node.get("agent_id") or not any(r["id"] == original for r in rows):
            raise ValueError("Cannot switch bot without its cached Agent ID and current local Runtime binding")
        available = [r for r in rows if r["status"] == "online"]
        matches = [r for r in available if r["id"] == target]
        matches = matches or [r for r in available if r["provider"].lower() == target.lower()]
        if len(matches) != 1:
            raise ValueError(f"Switch target {target} needs one local online Runtime; use its exact UUID")
        runtime = matches[0]
        engine = runtime["provider"].lower()
        if engine != node["engine"].lower():
            node["engine_switch_source"] = node["engine"].lower()
            node.pop("model", None)
            # An empty value explicitly clears the old provider's server-side effort.
            node["thinking_level"] = ""
        print(f"Switch {node['agent_name']} [{node['agent_id']}]: {node['engine']} ({original}) -> {engine} ({runtime['id']})")
        node["engine"] = engine
        bindings[node["agent_name"]] = runtime["id"]
    identities = [(n["role"].lower(), n["engine"]) for n in updated.get("agents", [])]
    if len(identities) != len(set(identities)):
        raise ValueError("Switch would bind two bots with the same role to one provider; select a different target")
    retired = {(n["role"].lower(), n["engine"].lower()) for n in updated.get("retired_agents", [])}
    if retired.intersection(identities):
        raise ValueError("Switch conflicts with a retired bot's role/provider; preserve its identity and resolve that bot first")
    return updated
