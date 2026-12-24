"""Role-based model tiering, engine catalog discovery (Codex & Antigravity), and in-place engine switching for OTW."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from typing import Any

from contracts import ALL_ROLES

CODEX_DISPATCH_MODEL = "gpt-6.2-sol"
CODEX_PRIMARY_FALLBACK = "gpt-5.4"
CODEX_FAST_MODELS = ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-sol", "gpt-5.4-mini")
ANTIGRAVITY_PRIMARY_FAMILIES = ("gemini-4-neon", "gemini-helium", "gemini-4-hydrogen")
ANTIGRAVITY_FAST_FAMILIES = ("gemini-4-carbon", "gemini-4-neon", "gemini-helium")
ANTIGRAVITY_EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh")
CLAUDE_PRIMARY_FALLBACK = "claude-opus-4-6"
CLAUDE_FAST_FALLBACK = "claude-sonnet-4-6"

MODEL_TIERS = ("balanced", "fast", "quality")
DEFAULT_MODEL_TIER = "balanced"

# Per-role (model_class, effort_preference_chain) for each tier.
# model_class is "primary" (flagship) or "fast" (lightweight / high-throughput).
ROLE_TIER_POLICY: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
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
_ROLE_ALIASES: dict[str, tuple[str, ...]] = {
    "feature": ("feature", "scan"),
    "scan": ("scan", "feature"),
    "testcase": ("testcase", "test"),
    "test": ("test", "testcase"),
}


def canonical_engine(engine: str | None) -> str:
    low = (engine or "").strip().lower()
    return _ENGINE_ALIASES.get(low, low)


def normalize_target_key(key: str) -> str:
    low = (key or "").strip().lower()
    if "." in low:
        role, eng = low.split(".", 1)
        return f"{role}.{canonical_engine(eng)}"
    return canonical_engine(low)


def role_tier_policy(role: str, tier: str = DEFAULT_MODEL_TIER) -> tuple[str, tuple[str, ...]]:
    if tier not in MODEL_TIERS:
        raise ValueError(f"Unsupported model tier: {tier!r}; expected one of {', '.join(MODEL_TIERS)}")
    return ROLE_TIER_POLICY[tier].get(role, ("fast", ("medium", "high", "low")))


def parse_assignments(raw: str | list[str] | None) -> dict[str, str]:
    """Parse space-separated or repeated '<role|engine|role.engine>=<value>' tokens."""
    tokens: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            tokens.extend(shlex.split(str(item or "")))
    elif isinstance(raw, str) and raw.strip():
        tokens.extend(shlex.split(raw))

    result: dict[str, str] = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise ValueError(f"Invalid assignment {token!r}; use role.engine=value, role=value, or engine=value")
        result[normalize_target_key(key)] = value.strip()
    return result


def parse_engine_switches(raw: str | list[str] | None) -> dict[str, str]:
    """Parse --switch-engine tokens such as 'codex=antigravity dev.claude=codex'."""
    tokens: list[str] = []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            tokens.extend(shlex.split(str(item or "")))
    elif isinstance(raw, str) and raw.strip():
        tokens.extend(shlex.split(raw))

    switches: dict[str, str] = {}
    valid_roles = "|".join((*ALL_ROLES, "feature", "testcase", "explore"))
    pat = re.compile(rf"^(?:(?:{valid_roles})\.)?[a-z0-9_-]+$")
    for token in tokens:
        src, sep, dst = token.partition("=")
        norm_src = normalize_target_key(src)
        norm_dst = canonical_engine(dst)
        if not sep or not norm_src or not norm_dst or norm_src in switches or not pat.fullmatch(norm_src):
            raise ValueError(
                f"Invalid --switch-engine {token!r}; use '<engine>=<target>' or '<role>.<engine>=<target>' without duplicates"
            )
        switches[norm_src] = norm_dst
    return switches


def codex_catalog(home: str | None = None) -> list[dict[str, Any]]:
    executable = shutil.which("codex")
    if not executable:
        raise ValueError("Codex executable not found")
    proc = subprocess.run(
        [executable, "debug", "models"],
        capture_output=True,
        env=dict(os.environ, CODEX_HOME=home) if home else None,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=True,
    )
    models = json.loads(proc.stdout).get("models")
    if not isinstance(models, list) or not models:
        raise ValueError("Codex returned no models")
    return models


def antigravity_catalog() -> list[str]:
    executable = shutil.which("agy")
    if not executable:
        raise ValueError("Antigravity executable not found")
    proc = subprocess.run(
        [executable, "models"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=True,
    )
    slugs: list[str] = []
    for line in proc.stdout.splitlines():
        tok = line.strip().split(None, 1)[0] if line.strip() else ""
        if tok and tok not in slugs:
            slugs.append(tok)
    if not slugs:
        raise ValueError("Antigravity returned no models")
    return slugs


def _strip_antigravity_effort(model: str) -> tuple[str, str | None]:
    for suffix in ANTIGRAVITY_EFFORT_SUFFIXES:
        tag = f"-{suffix}"
        if model.endswith(tag) and len(model) > len(tag):
            return model[: -len(tag)], suffix
    return model, None


def resolve_antigravity_model(
    role: str,
    tier: str,
    explicit_model: str | None,
    explicit_effort: str | None,
    catalog: list[str] | None,
) -> tuple[str, bool]:
    """Resolve an Antigravity model slug (encoding effort in slug when supported)."""
    catalog_set = set(catalog or ())
    model_class, effort_chain = role_tier_policy(role, tier)
    wanted_efforts = (explicit_effort,) if explicit_effort in ANTIGRAVITY_EFFORT_SUFFIXES else effort_chain

    if explicit_model:
        base, existing_suffix = _strip_antigravity_effort(explicit_model)
        if explicit_effort in ANTIGRAVITY_EFFORT_SUFFIXES and catalog_set:
            cand = f"{base}-{explicit_effort}"
            if cand in catalog_set:
                return cand, True
        if not catalog_set:
            if existing_suffix is None and explicit_effort in ANTIGRAVITY_EFFORT_SUFFIXES:
                return f"{base}-{explicit_effort}", True
            return explicit_model, existing_suffix is not None
        if explicit_model in catalog_set:
            return explicit_model, existing_suffix is not None
        for lvl in wanted_efforts:
            cand = f"{explicit_model}-{lvl}"
            if cand in catalog_set:
                return cand, True
        return explicit_model, existing_suffix is not None

    families = ANTIGRAVITY_FAST_FAMILIES if (model_class == "fast" and tier != "quality") else ANTIGRAVITY_PRIMARY_FAMILIES
    if catalog_set:
        for fam in families:
            for lvl in wanted_efforts:
                cand = f"{fam}-{lvl}"
                if cand in catalog_set:
                    return cand, True
        for lvl in wanted_efforts:
            tag = f"-{lvl}"
            for slug in catalog or ():
                if slug.endswith(tag):
                    return slug, True
        return (catalog or [""])[0], False

    # Deterministic offline fallback when `agy` CLI catalog is unavailable on the host.
    return f"{families[0]}-{wanted_efforts[0]}", True


def resolve_codex_model_and_effort(
    role: str,
    tier: str,
    explicit_model: str | None,
    explicit_effort: str | None,
    catalog: list[dict[str, Any]] | None,
) -> tuple[str, str | None]:
    model_class, effort_chain = role_tier_policy(role, tier)
    clear_effort = explicit_effort in ("none", "default", "")

    if catalog:
        available = [m for m in catalog if isinstance(m, dict) and m.get("visibility") != "hide"]
        if not available:
            raise ValueError("Codex returned no visible models")
        chosen_slug = explicit_model
        if not chosen_slug:
            if role == "dispatch" and any(m.get("slug") == CODEX_DISPATCH_MODEL for m in available):
                chosen_slug = CODEX_DISPATCH_MODEL
            elif model_class == "fast":
                chosen_slug = next(
                    (slug for slug in CODEX_FAST_MODELS if any(m.get("slug") == slug for m in available)),
                    None,
                )
        selected = (
            next((m for m in catalog if m.get("slug") == chosen_slug), None)
            if chosen_slug
            else min(available, key=lambda m: m.get("priority", 999))
        )
        if not selected:
            raise ValueError(f"Codex model not in installed catalog: {chosen_slug}")
        final_model = str(selected["slug"])
        supported = {
            v["effort"]
            for v in (selected.get("supported_reasoning_levels") or ())
            if isinstance(v, dict) and v.get("effort")
        }
        if explicit_effort and not clear_effort:
            if supported and explicit_effort not in supported:
                raise ValueError(f"{final_model} does not support effort {explicit_effort}")
            return final_model, explicit_effort
        if explicit_effort == "none" and "none" in supported:
            return final_model, "none"
        if clear_effort:
            return final_model, selected.get("default_reasoning_level")
        preferred = next((lvl for lvl in effort_chain if not supported or lvl in supported), None)
        return final_model, preferred or selected.get("default_reasoning_level")

    # Offline fallback when `codex debug models` is not installed on CI / container host.
    final_model = explicit_model or (
        CODEX_DISPATCH_MODEL if model_class == "fast" else CODEX_PRIMARY_FALLBACK
    )
    if clear_effort:
        return final_model, None
    final_effort = explicit_effort or effort_chain[0]
    return final_model, final_effort


def apply_engine_switches(
    default_agent: str,
    role_models: dict[str, dict[str, Any]],
    switches: dict[str, str],
) -> tuple[str, dict[str, dict[str, Any]]]:
    """Switch role engines in place, clearing old provider's model/effort when engine changes."""
    if not switches:
        return default_agent, dict(role_models)
    cur_default = canonical_engine(default_agent)
    updated: dict[str, dict[str, Any]] = {r: dict(cfg) for r, cfg in (role_models or {}).items() if isinstance(cfg, dict)}

    matched_any = False
    new_default = switches.get(cur_default, cur_default)
    if cur_default in switches:
        matched_any = True

    for role in ALL_ROLES:
        rcfg = dict(updated.get(role) or {})
        cur_eng = canonical_engine(rcfg.get("agent") or cur_default)
        prev_src = canonical_engine(rcfg.get("engine_switch_source"))
        aliases = _ROLE_ALIASES.get(role, (role,))
        target = (
            next((switches[f"{a}.{cur_eng}"] for a in aliases if f"{a}.{cur_eng}" in switches), None)
            or switches.get(cur_eng)
            or (next((switches[f"{a}.{prev_src}"] for a in aliases if f"{a}.{prev_src}" in switches), None) if prev_src else None)
            or (switches.get(prev_src) if prev_src else None)
        )
        if not target:
            continue
        matched_any = True
        if target != cur_eng:
            rcfg["engine_switch_source"] = cur_eng
            rcfg.pop("model", None)
            rcfg.pop("effort", None)
        rcfg["agent"] = target
        updated[role] = rcfg

    if not matched_any:
        raise ValueError(f"No configured agent/role matches --switch-engine: {', '.join(sorted(switches))}")
    return new_default, updated


def resolve_tiered_role_models(
    default_agent: str,
    existing_role_models: dict[str, dict[str, Any]],
    *,
    models_raw: str | list[str] | None = None,
    efforts_raw: str | list[str] | None = None,
    model_tier: str | None = None,
    codex_models: list[dict[str, Any]] | None = None,
    agy_models: list[str] | None = None,
    probe_catalogs: bool = True,
) -> dict[str, dict[str, Any]]:
    """Apply --model-tier, --models, and --efforts across all OTW roles."""
    if model_tier is not None and model_tier not in MODEL_TIERS:
        raise ValueError(f"Unsupported --model-tier {model_tier!r}; choose from {', '.join(MODEL_TIERS)}")
    model_overrides = parse_assignments(models_raw)
    effort_overrides = parse_assignments(efforts_raw)
    if model_tier is None and not model_overrides and not effort_overrides:
        return dict(existing_role_models)

    active_tier = model_tier or DEFAULT_MODEL_TIER
    rebalance = model_tier is not None
    base_agent = canonical_engine(default_agent or "codex")

    valid_keys: set[str] = set()
    for role in (*ALL_ROLES, "feature", "testcase", "explore"):
        eng = canonical_engine((existing_role_models.get(role) or {}).get("agent") or base_agent)
        for alias in _ROLE_ALIASES.get(role, (role,)):
            valid_keys.update({alias, eng, f"{alias}.{eng}", "codex", "antigravity", "claude", f"{alias}.codex", f"{alias}.antigravity", f"{alias}.claude"})
    unknown = (set(model_overrides) | set(effort_overrides)) - valid_keys
    if unknown:
        raise ValueError("Unknown --models/--efforts target: " + ", ".join(sorted(unknown)))

    codex_cat = codex_models
    codex_probed = codex_models is not None
    agy_cat = agy_models
    agy_probed = agy_models is not None

    out: dict[str, dict[str, Any]] = {}
    for role in ALL_ROLES:
        prev_cfg = dict(existing_role_models.get(role) or {})
        eng = canonical_engine(prev_cfg.get("agent") or base_agent)
        aliases = _ROLE_ALIASES.get(role, (role,))
        lookup_keys = [*(f"{a}.{eng}" for a in aliases), *aliases, eng]
        has_role_override = any(k in model_overrides or k in effort_overrides for k in lookup_keys)
        if not rebalance and not has_role_override:
            if prev_cfg:
                out[role] = prev_cfg
            continue

        saved = {} if rebalance else prev_cfg
        explicit_model = next((model_overrides[k] for k in lookup_keys if k in model_overrides), None)
        explicit_effort = next((effort_overrides[k] for k in lookup_keys if k in effort_overrides), None)
        seed_model = explicit_model if explicit_model is not None else saved.get("model")
        seed_effort = explicit_effort if explicit_effort is not None else saved.get("effort")

        if eng == "codex":
            if not codex_probed and probe_catalogs:
                codex_probed = True
                try:
                    codex_cat = codex_catalog()
                except Exception:
                    codex_cat = None
            resolved_model, resolved_effort = resolve_codex_model_and_effort(
                role, active_tier, seed_model, seed_effort, codex_cat
            )
        elif eng == "antigravity":
            if not agy_probed and probe_catalogs:
                agy_probed = True
                try:
                    agy_cat = antigravity_catalog()
                except Exception:
                    agy_cat = None
            clear_eff = seed_effort in ("none", "default", "")
            resolved_model, encoded = resolve_antigravity_model(
                role, active_tier, seed_model, None if clear_eff else seed_effort, agy_cat
            )
            resolved_effort = None if (encoded or clear_eff) else seed_effort
        else:
            model_class, effort_chain = role_tier_policy(role, active_tier)
            clear_eff = seed_effort in ("none", "default", "")
            resolved_model = seed_model or (
                CLAUDE_FAST_FALLBACK if (eng == "claude" and model_class == "fast") else
                CLAUDE_PRIMARY_FALLBACK if eng == "claude" else None
            )
            if not resolved_model:
                raise ValueError(f"Specify explicit model for engine {eng!r} via --models '{role}.{eng}=<MODEL>'")
            resolved_effort = None if clear_eff else (seed_effort or effort_chain[0])

        new_cfg: dict[str, Any] = {"agent": eng, "model": resolved_model}
        if resolved_effort:
            new_cfg["effort"] = resolved_effort
        for keep_key in ("on_server", "remote_repo", "engine_switch_source"):
            if prev_cfg.get(keep_key):
                new_cfg[keep_key] = prev_cfg[keep_key]
        out[role] = new_cfg

    return out
