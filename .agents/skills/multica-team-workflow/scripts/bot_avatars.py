"""Bundled role portraits, uploaded through the selected Multica CLI profile."""

from pathlib import Path
import re
from urllib.parse import urlsplit


PORTRAITS = {"Devbot": "dev.png", "Reviewbot": "review.png", "Verifybot": "verify.png", "QAbot": "qa.png"}
ROOT = Path(__file__).resolve().parents[1] / "avatars"


def generated_avatar(value):
    return not value or bool(re.fullmatch(r"/api/agent-avatars/v1/\d+\.png", urlsplit(value).path))


def planned_avatar(node, current):
    filename = PORTRAITS.get(node.get("role"))
    if not filename or (current is not None and (
        "avatar_url" not in current or not generated_avatar(current["avatar_url"])
    )):
        return None
    path = ROOT / filename
    if path.resolve() != path or not path.is_file():
        raise ValueError("Missing or redirected BOT avatar: " + filename)
    return path


def apply_avatar(api, node, agent_id, runtime_id, owner, path):
    """Recheck identity and preserve any portrait chosen since the preview."""
    def checked():
        agent = api("agent", "get", agent_id)
        if (agent.get("id") != agent_id or agent.get("name") != node["agent_name"]
                or agent.get("runtime_id") != runtime_id
                or (owner and agent.get("owner_id") != owner)
                or agent.get("archived_at") or agent.get("status") == "archived"):
            raise ValueError("BOT identity changed before avatar verification: " + node["agent_name"])
        return agent

    current = checked()
    if not generated_avatar(current.get("avatar_url")):
        return current
    result = api("agent", "avatar", agent_id, "--file", str(path))
    saved = checked()
    filename = Path(urlsplit(saved.get("avatar_url") or "").path).name
    # Upload returns the storage URL; get may return a signed /api/avatars URL.
    if (not isinstance(result, dict) or result.get("agent_id") != agent_id or not result.get("id")
            or filename != str(result["id"]) + path.suffix):
        raise ValueError("BOT avatar read-back failed: " + node["agent_name"])
    return saved
