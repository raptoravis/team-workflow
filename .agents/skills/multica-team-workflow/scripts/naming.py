"""Remote display names and safe local path identities are deliberately independent."""

import hashlib
import re

ALIASES = {"claude":"cc", "codex":"cd", "antigravity":"agy", "grok":"gk"}
DEFAULT_POSTFIX = "-{machine}-{engine}"
ROLE_ALIASES = {
    "feature": ("feature", "scan"),
    "scan": ("scan", "feature"),
    "testcase": ("testcase", "test"),
    "test": ("test", "testcase"),
}


def bot_name(role, member, machine, engine, postfix=None, set_id="default"):
    prefix = {"qa": "QA", "test": "Testcase", "testcase": "Testcase", "scan": "Feature", "feature": "Feature",
              "rsi": "RSI", "rsi-repair": "RSIFix"}.get(role, role.capitalize())
    suffix = DEFAULT_POSTFIX if postfix is None else postfix
    for key, value in dict(machine=machine, engine=ALIASES.get(engine,engine), provider=engine, set=set_id).items():
        suffix = suffix.replace("{" + key + "}", value)
    name = f"mtw:{prefix}-{member}{suffix}"
    if name != name.strip() or "`" in name or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError("Bot names cannot contain backticks, control characters, or leading/trailing whitespace")
    return name


def local_name(name):
    if re.fullmatch(r"[A-Za-z0-9_-]{1,72}", name):
        return name
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-_")[:48] or "bot"
    return slug + "-" + hashlib.sha256(name.encode()).hexdigest()[:12]


def naming_options(args, old):
    requested = getattr(args,"postfix",None)
    pattern = requested if requested is not None else old.get("postfix",DEFAULT_POSTFIX)
    overrides = {} if requested is not None else dict(old.get("node_postfix",{}))
    supplied = {}
    for value in getattr(args,"node_postfix",None) or []:
        key,sep,suffix = value.partition("=")
        key = key.lower()
        if not sep or not re.fullmatch(r"(?:qa|dev|review|verify|dispatch|explore|issue|scan|feature|test|testcase|general|rsi|rsi-repair)\.[a-z0-9_-]+",key):
            raise ValueError("Use --node-postfix role.provider=SUFFIX once per node; an empty suffix is allowed")
        role_part, eng_part = key.split(".", 1)
        if any(r + "." + eng_part in supplied for r in ROLE_ALIASES.get(role_part, (role_part,))):
            raise ValueError("Use --node-postfix role.provider=SUFFIX once per node; an empty suffix is allowed")
        supplied[key] = suffix
    overrides.update(supplied)
    return pattern,overrides,supplied


def chosen_name(role, member, machine, engine, args, old, previous, set_id="default"):
    pattern,overrides,supplied = naming_options(args,old)
    alias_keys = [r + "." + engine for r in ROLE_ALIASES.get(role, (role,))]
    matched_override = next((overrides[k] for k in alias_keys if k in overrides), None)
    if matched_override is not None:
        pattern = matched_override
    machine_changed = bool(getattr(args,"machine",None) and old.get("machine") != machine and "{machine}" in pattern)
    explicit = getattr(args,"postfix",None) is not None or any(k in supplied for k in alias_keys) or machine_changed or old.get("_recovered")
    if previous.get("agent_name") and not explicit:
        name = previous["agent_name"] if previous["agent_name"].startswith("mtw:") else "mtw:" + previous["agent_name"]
        if role == "general" and name.startswith("mtw:Generalbot-"):
            return "mtw:General-" + name.removeprefix("mtw:Generalbot-")
        if role in ("test", "testcase") and name.startswith("mtw:Test-"):
            return "mtw:Testcase-" + name.removeprefix("mtw:Test-")
        if role in ("scan", "feature") and name.startswith("mtw:Scan-"):
            return "mtw:Feature-" + name.removeprefix("mtw:Scan-")
        return name
    return bot_name(role,member,machine,engine,pattern,set_id)
