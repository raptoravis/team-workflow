"""Install-time task environment defaults; never a runtime scheduler."""

import json
import os
from pathlib import Path
import sys
from multica_api import profile


def _is_ephemeral_temp_path(value):
    text = (value or "").strip()
    if not text:
        return True
    normalized = text.replace("\\", "/").lower().rstrip("/")
    if "/acp-temp/" in normalized or normalized.endswith("/acp-temp"):
        return True
    try:
        return not Path(text).is_dir()
    except OSError:
        return True


def persistent_temp_dir(environ=None, *, platform=None):
    """Resolve a persistent host temp directory suitable for long-lived daemons."""
    env = os.environ if environ is None else environ
    plat = sys.platform if platform is None else platform
    candidates = []
    if plat == "win32":
        if sys.platform == "win32":
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                    for name in ("TEMP", "TMP"):
                        try:
                            raw, _ = winreg.QueryValueEx(key, name)
                        except OSError:
                            continue
                        if isinstance(raw, str) and raw.strip():
                            candidates.append(os.path.expandvars(raw.strip()))
            except OSError:
                pass
        local_app_data = env.get("LOCALAPPDATA") or env.get("LocalAppData")
        if local_app_data:
            candidates.append(str(Path(local_app_data) / "Temp"))
        user_profile = env.get("USERPROFILE") or env.get("UserProfile")
        if user_profile:
            candidates.append(str(Path(user_profile) / "AppData" / "Local" / "Temp"))
        candidates.append(str(Path.home() / "AppData" / "Local" / "Temp"))
    else:
        candidates.append("/tmp")
    for cand in candidates:
        if cand and not _is_ephemeral_temp_path(cand):
            return cand
    return None


def daemon_process_env(environ=None, *, extra=None, platform=None, persistent_temp=None):
    """Return a sanitized env dict for spawning/restarting multica daemon, or None if unchanged."""
    base = dict(os.environ if environ is None else environ)
    plat = sys.platform if platform is None else platform
    changed = False
    if plat == "win32":
        temp_keys = [k for k in base if k.upper() in ("TEMP", "TMP")]
        temp_vals = [base[k] for k in temp_keys]
        if not temp_vals or any(_is_ephemeral_temp_path(v) for v in temp_vals):
            target = persistent_temp if persistent_temp is not None else persistent_temp_dir(base, platform=plat)
            if target:
                for k in temp_keys:
                    del base[k]
                base["TEMP"] = target
                base["TMP"] = target
                changed = True
    else:
        target_resolved = False
        target = None
        for key in ("TMPDIR", "TEMP", "TMP"):
            val = base.get(key)
            if val and _is_ephemeral_temp_path(val):
                if not target_resolved:
                    target = persistent_temp if persistent_temp is not None else persistent_temp_dir(base, platform=plat)
                    target_resolved = True
                if target:
                    base[key] = target
                else:
                    base.pop(key, None)
                changed = True
    if extra:
        base.update(extra)
        changed = True
    return base if changed else None


def host_defaults(environ=None, config_path=None, *, user_home=None):
    env = os.environ if environ is None else environ
    settings = dict(
        (k.strip(), v.strip())
        for item in env.get("GODEBUG", "").split(",")
        if "=" in item
        for k, v in [item.split("=", 1)]
    )
    if "tlsmlkem" in settings:
        return {"GODEBUG": "tlsmlkem=0"} if settings["tlsmlkem"] == "0" else {}
    if config_path is not None:
        path = Path(config_path)
    else:
        task_root = env.get("MULTICA_TASK_CONFIG_ROOT", "").strip()
        selected_profile = profile.get() or ""
        if task_root and not Path(task_root).is_absolute():
            raise ValueError("MULTICA_TASK_CONFIG_ROOT must be an absolute path")
        if selected_profile and (selected_profile in (".", "..") or Path(selected_profile).is_absolute()
                                 or "/" in selected_profile or "\\" in selected_profile):
            raise ValueError("Invalid Multica profile name")
        root = Path(task_root) if task_root else (Path(user_home) if user_home else Path.home()) / ".multica"
        path = root / "profiles" / selected_profile / "config.json" if selected_profile else root / "config.json"
    if not path.exists():
        return {}
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    return {"GODEBUG": "tlsmlkem=0"} if config.get("disable_tls_mlkem") is True else {}


def selected_defaults(previous):
    # An explicit empty map also persists: later host changes must not enable it.
    value = previous.get("managed_task_environment")
    if value is None:
        value = host_defaults()
    if not isinstance(value, dict) or any(k != "GODEBUG" or v != "tlsmlkem=0" for k, v in value.items()):
        raise ValueError("Unsupported managed task environment defaults")
    return dict(value)


def read_environment(api, agent_id, *, values=False):
    data = api("agent", "env", "get", agent_id, *(["--show-values"] if values else []))
    if not isinstance(data, dict) or data.get("agent_id") != agent_id or not isinstance(data.get("custom_env"), dict):
        raise ValueError("Agent environment read-back identity mismatch")
    return data["custom_env"]


def environment_matches(api, agent_id, defaults, *, force=False):
    """Check only managed values after verifying the binding, without caching secrets."""
    values = read_environment(api, agent_id, values=True)
    return all(values.get(k) == v if force else values.get(k) for k, v in defaults.items())


def configure_environment(config, node, agent_id, runtime_id, owner, apply, api, *, force=False):
    desired = selected_defaults(config) if "managed_task_environment" in config else {}
    if node["engine"] != "codex" or not desired:
        return
    if not owner:
        raise ValueError("Managed task environment requires a verified owner")

    def identity():
        agent = api("agent", "get", agent_id)
        if any(agent.get(k) != v for k, v in dict(id=agent_id, name=node["agent_name"], runtime_id=runtime_id, owner_id=owner).items()):
            raise ValueError("Agent identity changed before environment update")
        return agent

    initial_agent = identity()
    original = read_environment(api, agent_id)
    # CLI masks even empty strings. Inspect only managed values in memory;
    # always send the masked map back to preserve unrelated credentials.
    def managed_values():
        values = read_environment(api, agent_id, values=True)
        if values.keys() != original.keys():
            raise ValueError("Agent environment changed after preview; preserve manual settings")
        return {k: values.get(k) for k in desired}
    before = managed_values()
    missing = {k: v for k, v in desired.items() if not before[k] or (force and before[k] != v)}
    if not missing:
        return
    if not force and initial_agent.get("status") != "idle":
        raise ValueError("Agent is busy; wait before updating task environment")
    print("Task environment", node["agent_name"], json.dumps(missing))
    if not apply:
        return
    if read_environment(api, agent_id) != original or managed_values() != before:
        raise ValueError("Agent environment changed after preview; preserve manual settings")
    if identity().get("status") != "idle" and not force:
        raise ValueError("Agent became busy before environment update")
    # Official CLI preserves existing secrets represented by ****; never print them.
    api("agent", "env", "set", agent_id, "--custom-env-stdin", stdin=json.dumps(dict(original, **missing)))
    saved = read_environment(api, agent_id, values=True)
    if any(saved.get(k) != v for k, v in missing.items()):
        raise ValueError("Agent task environment read-back verification failed")
