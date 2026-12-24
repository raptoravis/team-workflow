"""Choose explicit per-node model settings from the installed engine catalog."""

import json
import os
import shlex
import shutil
import subprocess
from runtime_auth import auth_context_message, codex_auth_context

CODEX_DISPATCH_MODEL = "gpt-6.2-sol"
CODEX_FAST_MODELS = ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol")
ANTIGRAVITY_PRIMARY_FAMILIES = ("gemini-4-neon", "gemini-helium", "gemini-4-hydrogen")
ANTIGRAVITY_FAST_FAMILIES = ("gemini-4-carbon", "gemini-4-neon", "gemini-helium")
ANTIGRAVITY_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh")
MODEL_TIERS = ("balanced", "fast", "quality")
DEFAULT_MODEL_TIER = "balanced"

# Per-role (model_class, effort_preference_chain) for each tier.
# model_class is "primary" (flagship) or "fast" (lightweight/high-throughput).
ROLE_TIER_POLICY = {
    "balanced": {
        "dev": ("primary", ("high", "xhigh", "medium")),
        "review": ("primary", ("medium", "high", "low")),
        "qa": ("fast", ("medium", "high", "low")),
        "verify": ("fast", ("low", "medium", "high")),
        "deliver": ("fast", ("low", "medium", "high")),
        "dispatch": ("fast", ("low", "medium", "high")),
        "explore": ("fast", ("low", "medium", "high")),
        "issue": ("fast", ("low", "medium", "high")),
        "scan": ("fast", ("low", "medium", "high")),
        "feature": ("fast", ("low", "medium", "high")),
        "test": ("fast", ("medium", "high", "low")),
        "testcase": ("fast", ("medium", "high", "low")),
        "general": ("fast", ("medium", "high", "low")),
    },
    "fast": {
        "dev": ("primary", ("medium", "high", "low")),
        "review": ("fast", ("medium", "low", "high")),
        "qa": ("fast", ("low", "medium", "high")),
        "verify": ("fast", ("low", "medium", "high")),
        "deliver": ("fast", ("low", "medium", "high")),
        "dispatch": ("fast", ("low", "medium", "high")),
        "explore": ("fast", ("low", "medium", "high")),
        "issue": ("fast", ("low", "medium", "high")),
        "scan": ("fast", ("low", "medium", "high")),
        "feature": ("fast", ("low", "medium", "high")),
        "test": ("fast", ("low", "medium", "high")),
        "testcase": ("fast", ("low", "medium", "high")),
        "general": ("fast", ("low", "medium", "high")),
    },
    "quality": {
        "dev": ("primary", ("xhigh", "high", "medium")),
        "review": ("primary", ("xhigh", "high", "medium")),
        "qa": ("primary", ("high", "medium", "low")),
        "verify": ("primary", ("high", "medium", "low")),
        "deliver": ("primary", ("high", "medium", "low")),
        "dispatch": ("fast", ("medium", "low", "high")),
        "explore": ("fast", ("medium", "low", "high")),
        "issue": ("fast", ("medium", "high", "low")),
        "scan": ("fast", ("medium", "high", "low")),
        "feature": ("fast", ("medium", "high", "low")),
        "test": ("fast", ("medium", "high", "low")),
        "testcase": ("fast", ("medium", "high", "low")),
        "general": ("fast", ("medium", "high", "low")),
    },
}

_ENGINE_ALIASES = {"agy": "antigravity"}


def _canonical_engine(engine):
    low = (engine or "").lower()
    return _ENGINE_ALIASES.get(low, low)


def _normalize_target_key(key):
    low = key.lower()
    if "." in low:
        role, eng = low.split(".", 1)
        return f"{role}.{_canonical_engine(eng)}"
    return _canonical_engine(low)


def role_tier_policy(role, tier=DEFAULT_MODEL_TIER):
    if tier not in MODEL_TIERS:
        raise ValueError(f"Unsupported model tier: {tier}; expected one of {', '.join(MODEL_TIERS)}")
    table = ROLE_TIER_POLICY[tier]
    return table.get(role, ("fast", ("medium", "high", "low")))


def assignments(raw):
    result = {}
    for token in shlex.split(raw or ""):
        key, separator, value = token.partition("=")
        if not separator or not key or not value:
            raise ValueError("Use role.engine=value, role=value, or engine=value")
        result[_normalize_target_key(key)] = value
    return result


def codex_catalog(home=None):
    executable = shutil.which("codex")
    if not executable:
        raise ValueError("Codex executable not found")
    result = subprocess.run([executable, "debug", "models"], capture_output=True,
                            env=dict(os.environ, CODEX_HOME=home) if home else None,
                            encoding="utf-8", errors="replace", timeout=60, check=True)
    return json.loads(result.stdout)["models"]


def antigravity_catalog():
    executable = shutil.which("agy")
    if not executable:
        raise ValueError("Antigravity executable not found")
    result = subprocess.run([executable, "models"], capture_output=True,
                            encoding="utf-8", errors="replace", timeout=30, check=True)
    slugs = []
    for line in result.stdout.splitlines():
        token = line.strip().split(None, 1)[0] if line.strip() else ""
        if token and token not in slugs:
            slugs.append(token)
    if not slugs:
        raise ValueError("Antigravity returned no models")
    return slugs


def _strip_antigravity_effort(model):
    for suffix in ANTIGRAVITY_EFFORT_SUFFIXES:
        tag = "-" + suffix
        if model.endswith(tag) and len(model) > len(tag):
            return model[:-len(tag)], suffix
    return model, None


def _resolve_antigravity_model(role, tier, explicit_model, explicit_effort, catalog):
    """Resolve an Antigravity model slug (encoding effort in slug when catalog supports it)."""
    catalog_set = set(catalog or ())
    model_class, effort_chain = role_tier_policy(role, tier)
    wanted_efforts = (explicit_effort,) if explicit_effort in ANTIGRAVITY_EFFORT_SUFFIXES else effort_chain

    if explicit_model:
        base, existing_suffix = _strip_antigravity_effort(explicit_model)
        # 1. Explicit model + explicit effort suffix rewrite when target exists in catalog
        if explicit_effort in ANTIGRAVITY_EFFORT_SUFFIXES and catalog_set:
            candidate = f"{base}-{explicit_effort}"
            if candidate in catalog_set:
                return candidate, True
        # 2. Exact explicit model already in catalog or no catalog available -> keep verbatim
        if not catalog_set or explicit_model in catalog_set:
            return explicit_model, existing_suffix is not None
        # 3. Family prefix (e.g. "gemini-4-neon") -> expand using role effort chain
        for lvl in wanted_efforts:
            candidate = f"{explicit_model}-{lvl}"
            if candidate in catalog_set:
                return candidate, True
        return explicit_model, existing_suffix is not None

    if not catalog:
        return None, False

    families = (
        ANTIGRAVITY_FAST_FAMILIES
        if (model_class == "fast" and tier != "quality")
        else ANTIGRAVITY_PRIMARY_FAMILIES
    )
    for family in families:
        for lvl in wanted_efforts:
            candidate = f"{family}-{lvl}"
            if candidate in catalog_set:
                return candidate, True

    # Generic fallback: pick first catalog entry matching preferred effort suffix
    for lvl in wanted_efforts:
        tag = "-" + lvl
        for slug in catalog:
            if slug.endswith(tag):
                return slug, True
    return catalog[0], False


def select_settings(nodes, previous, models=None, efforts=None, *, codex_home=None, extra_targets=(), model_tier=None):
    if model_tier is not None and model_tier not in MODEL_TIERS:
        raise ValueError(f"Unsupported --model-tier {model_tier}; choose from {', '.join(MODEL_TIERS)}")
    active_tier = model_tier or DEFAULT_MODEL_TIER
    rebalance = model_tier is not None

    role_aliases = {"feature": ("feature", "scan"), "scan": ("scan", "feature"),
                    "testcase": ("testcase", "test"), "test": ("test", "testcase")}
    model_overrides, effort_overrides = assignments(models), assignments(efforts)
    keys = set()
    for n in nodes:
        r = n["role"][:-3].lower()
        for eng in (n["engine"].lower(), _canonical_engine(n["engine"])):
            keys.add(eng)
            for alias in role_aliases.get(r, (r,)):
                keys.add(alias)
                keys.add(alias + "." + eng)
    keys.update(_normalize_target_key(k) for k in extra_targets)
    unknown = (model_overrides.keys() | effort_overrides.keys()) - keys
    if unknown:
        raise ValueError("Unknown model/effort target: " + ", ".join(sorted(unknown)))
    old = {(n["role"], _canonical_engine(n["engine"])): n for n in previous.get("agents", [])}
    legacy_old_role = {"Featurebot": "Scanbot", "Testcasebot": "Testbot"}
    codex_models = None
    agy_models = None
    agy_checked = False
    settings = {}
    for node in nodes:
        role = node["role"][:-3].lower()
        engine = _canonical_engine(node["engine"])
        saved = {} if rebalance else (
            old.get((node["role"], engine))
            or old.get((legacy_old_role.get(node["role"]), engine))
            or {}
        )
        aliases = role_aliases.get(role, (role,))
        lookup_keys = [*(a + "." + engine for a in aliases), *aliases, engine]

        def pick(overrides, field):
            return next((overrides[k] for k in lookup_keys if k in overrides), saved.get(field))

        model = pick(model_overrides, "model")
        effort = pick(effort_overrides, "thinking_level")
        explicit_model = any(k in model_overrides for k in lookup_keys)
        explicit_effort = any(k in effort_overrides for k in lookup_keys)
        clear_effort = effort in ("none", "default", "")
        model_class, effort_chain = role_tier_policy(role, active_tier)

        if engine == "codex":
            if codex_models is None:
                if codex_home:
                    print("使用本机固定账户读取 Codex 模型目录", codex_home)
                    codex_models = codex_catalog(codex_home)
                else:
                    print(auth_context_message(codex_auth_context()))
                    codex_models = codex_catalog()
            available = [m for m in codex_models if m.get("visibility") != "hide"]
            if not available:
                raise ValueError("Codex returned no visible models")
            if role == "dispatch" and not model:
                if not any(m["slug"] == CODEX_DISPATCH_MODEL for m in available):
                    raise ValueError("Fast Dispatch model is not visible in the installed catalog; select --dispatch-model explicitly")
                model = CODEX_DISPATCH_MODEL
            elif not model and model_class == "fast":
                fast_match = next(
                    (slug for slug in CODEX_FAST_MODELS if any(m["slug"] == slug for m in available)),
                    None,
                )
                if fast_match:
                    model = fast_match
            selected = (next((m for m in codex_models if m["slug"] == model), None) if model else
                        min(available, key=lambda m: m.get("priority", 999)))
            if not selected:
                raise ValueError(f"Codex model not in installed catalog: {model}")
            model = selected["slug"]
            supported = {v["effort"] for v in selected.get("supported_reasoning_levels", [])}
            explicit_codex_none = effort == "none" and "none" in supported
            if (not effort or clear_effort) and not explicit_codex_none:
                preferred = next((lvl for lvl in effort_chain if lvl in supported), None)
                if role == "dispatch" and model == CODEX_DISPATCH_MODEL:
                    required_dispatch = ("medium",) if active_tier == "quality" else ("low", "medium")
                    if not any(lvl in supported for lvl in required_dispatch):
                        raise ValueError(f"{model} does not support effort {required_dispatch[0]}")
                    preferred = next(lvl for lvl in required_dispatch if lvl in supported)
                effort = preferred if preferred is not None else selected.get("default_reasoning_level")
            if effort not in supported:
                raise ValueError(f"{model} does not support effort {effort}")
        elif engine == "antigravity":
            needs_catalog = (not model) or explicit_effort or (explicit_model and _strip_antigravity_effort(model)[1] is None)
            if needs_catalog and not agy_checked:
                agy_checked = True
                try:
                    agy_models = antigravity_catalog()
                except (ValueError, OSError, subprocess.SubprocessError):
                    agy_models = None
            resolved_model, encoded_in_slug = _resolve_antigravity_model(
                role,
                active_tier,
                model,
                None if clear_effort else effort,
                agy_models,
            )
            if not resolved_model:
                raise ValueError(f"Discover {engine}'s model catalog and pass --models '{engine}=MODEL' "
                                 "and --efforts where supported")
            model = resolved_model
            if encoded_in_slug or (not explicit_effort and not saved.get("thinking_level")):
                # Antigravity encodes reasoning level in the model slug; keep thinking_level empty.
                effort = ""
                clear_effort = True
        elif not model:
            raise ValueError(f"Discover {engine}'s model catalog and pass --models '{engine}=MODEL' "
                             "and --efforts where supported")
        values = {"model": model}
        if effort or clear_effort:
            values["thinking_level"] = "" if clear_effort and engine != "codex" else effort
        node.update(values)
        settings[node["agent_name"]] = values
        print(f"模型 {node['agent_name']}: {model} · effort {values.get('thinking_level') or 'Runtime 默认（不传推理级别）'}")
    return settings
