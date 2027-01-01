"""Assign prebuilt worker portrait palettes without image processing at install time."""

import hashlib


WORKER_ROLES = ("Devbot", "Reviewbot", "Verifybot", "QAbot")
ADMIN_PALETTE = "rose"
PALETTES = {
    "blue": ("海蓝", "#2563EB"), "teal": ("青绿", "#0F766E"),
    "violet": ("紫罗兰", "#7C3AED"), "rose": ("玫红", "#E11D48"),
    "amber": ("琥珀", "#B45309"), "green": ("森林绿", "#15803D"),
    "cyan": ("湖青", "#0891B2"), "orange": ("橙色", "#EA580C"),
    "indigo": ("靛蓝", "#4338CA"), "magenta": ("洋红", "#A21CAF"),
    "olive": ("橄榄绿", "#657A18"), "slate": ("岩灰蓝", "#475569"),
}


def assign_palettes(owner_ids, previous=None, *, preferred=None):
    """Preserve prior account assignments and use a different preset for every new account."""
    if previous is None:
        previous = {}
    if (not isinstance(previous, dict)
            or any(not isinstance(key, str) or not key or not isinstance(value, str) or value not in PALETTES
                   for key, value in previous.items())
            or len(set(previous.values())) != len(previous)):
        raise ValueError("Invalid or conflicting user avatar palette assignments")
    assigned = dict(previous)
    if preferred is not None:
        preferred_owner, palette = preferred
        if (not isinstance(preferred_owner, str) or not preferred_owner or palette not in PALETTES):
            raise ValueError("Invalid preferred user avatar palette")
        if palette in (value for key, value in assigned.items() if key != preferred_owner):
            raise ValueError("Preferred user avatar palette is already assigned to another account")
        assigned[preferred_owner] = palette
    choices = tuple(PALETTES)
    for owner in owner_ids:
        if not isinstance(owner, str) or not owner:
            raise ValueError("A Multica user ID is required for avatar palettes")
        if owner in assigned:
            continue
        start = int(hashlib.sha256(owner.encode("utf-8")).hexdigest()[:8], 16) % len(choices)
        available = [choices[(start + offset) % len(choices)] for offset in range(len(choices))
                     if choices[(start + offset) % len(choices)] not in assigned.values()]
        if not available:
            raise ValueError("用户头像的 12 套预置色系已分配完，请先预生成并加入新色系后再安装；不会在线生图或复用他人色系")
        assigned[owner] = available[0]
    return assigned


def worker_palette(config, existing, owner):
    """Use existing worker creation order so later installations reserve the next available color."""
    if not owner or not any(node.get("role") in WORKER_ROLES for node in config.get("agents", [])):
        return None
    joined = {}
    for agent in existing:
        if (agent.get("archived_at") or agent.get("status") == "archived"
                or not (agent.get("name") or "").startswith(("mtw:Dev-", "mtw:Review-", "mtw:Verify-", "mtw:QA-"))):
            continue
        user_id = agent.get("owner_id")
        if user_id:
            joined[user_id] = min(joined.get(user_id, "~"), str(agent.get("created_at") or ""))
    ordered = sorted(joined, key=lambda user_id: (joined[user_id], user_id))
    if owner not in ordered:
        ordered.append(owner)
    preferred = ((owner, ADMIN_PALETTE) if config.get("installation_mode") == "admin"
                 and config.get("owner") == owner else None)
    assigned = assign_palettes(ordered, config.get("avatar_palettes"), preferred=preferred)
    config["avatar_palettes"] = assigned
    return assigned[owner]
