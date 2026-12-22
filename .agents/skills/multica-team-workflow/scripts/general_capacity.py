"""Temporary per-worker admission ceilings. Never expand the signed pool."""
import json

PREFIX = "mtw_general_limit."
MARKER = "MTW_NATIVE_GENERAL_CAPACITY 1"


def capacity(metadata, scope, dispatcher, worker, maximum, now):
    key = PREFIX + worker
    if metadata.get(key) is None:
        return maximum, None
    value = metadata[key]
    try:
        grant = json.loads(value) if isinstance(value, str) else value
        if (not isinstance(grant, dict) or grant["scope"] != scope or grant["dispatcher"] != dispatcher
                or grant["worker"] != worker or type(grant["slots"]) is not int
                or type(grant["until"]) is not int or type(grant["start"]) is not int
                or not 0 < grant["until"] - grant["start"] <= 86400 or grant["start"] > now + 60
                or grant["slots"] < 0):
            raise ValueError
        if grant["until"] <= now:
            return maximum, None
        return min(maximum, grant["slots"]), grant["until"]
    except (TypeError, KeyError, ValueError):
        return 0, "invalid"

