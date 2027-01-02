"""Declared execution constraints and observed local capabilities; never infer from prose."""
import json
import re
import shutil
import sys

REQUIREMENTS_MARKER = "MTW_EXECUTION_REQUIREMENTS "
CAPABILITIES_MARKER = "MTW_EXECUTION_ENVIRONMENT "
TOOL_NAMES = ("git", "node", "npm", "pnpm", "bun", "uv", "docker", "pytest",
              "mysql", "mysqld", "cmake", "cargo", "go")
_OS_NAMES = frozenset(("windows", "macos", "linux"))
_MAX_PAYLOAD = 4096
_VERSION = re.compile(r"(?:0|[1-9][0-9]{0,3})(?:\.(?:0|[1-9][0-9]{0,3})){1,2}\Z")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)\Z")
_DRAFT_START = re.compile(r"<!-- MTW_INTAKE_DRAFT ([^\s<>]+) -->\Z")
_DRAFT_END = re.compile(r"<!-- /MTW_INTAKE_DRAFT ([^\s<>]+) -->\Z")


def _version(value):
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ValueError("Invalid execution environment Python version")
    return tuple(int(part) for part in value.split("."))


def _names(value, allowed, field, *, empty=False):
    if (not isinstance(value, list) or (not value and not empty)
            or any(not isinstance(name, str) or name not in allowed for name in value)
            or len(value) != len(set(value))):
        raise ValueError(f"Invalid execution environment {field}")
    return sorted(value)


def _schema(value, fields):
    if (not isinstance(value, dict) or type(value.get("version")) is not int
            or value["version"] != 1 or set(value) - fields):
        raise ValueError("Invalid execution environment schema")


def _requirements(value):
    _schema(value, {"version", "os", "python_min", "tools"})
    result = {"version": 1}
    if "os" in value:
        result["os"] = _names(value["os"], _OS_NAMES, "os")
    if "python_min" in value:
        _version(value["python_min"])
        result["python_min"] = value["python_min"]
    if "tools" in value:
        result["tools"] = _names(value["tools"], TOOL_NAMES, "tools")
    if len(result) == 1:
        raise ValueError("Execution requirements must contain a constraint")
    return result


def validate_capabilities(value):
    """Normalize a complete observed profile, or preserve the unknown {} sentinel."""
    if isinstance(value, dict) and not value:
        return {}
    fields = {"version", "os", "python", "tools"}
    _schema(value, fields)
    if (set(value) != fields or not isinstance(value["os"], str)
            or value["os"] not in _OS_NAMES):
        raise ValueError("Incomplete or invalid execution environment profile")
    _version(value["python"])
    return {"version": 1, "os": value["os"], "python": value["python"],
            "tools": _names(value["tools"], TOOL_NAMES, "tools", empty=True)}


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate execution environment JSON field")
        result[key] = value
    return result


def _read_marker(text, marker, validate, *, ignore_drafts=False):
    if text is None:
        return {}
    if not isinstance(text, str):
        raise ValueError("Execution environment declaration must be text")
    # Most issues have no declaration. Keep the bare name in the probe so a
    # malformed or incomplete marker still reaches the strict parser below.
    name = marker.rstrip()
    if name not in text:
        return {}
    found = None
    fence_char, fence_width = "", 0
    lines = text.splitlines()
    draft_ends = {}
    if ignore_drafts:
        for index, line in enumerate(lines):
            closing = _DRAFT_END.fullmatch(line)
            if closing:
                draft_ends[closing[1]] = index
    draft_end = -1
    for index, line in enumerate(lines):
        if index <= draft_end:
            continue
        fence = _FENCE.fullmatch(line)
        if fence_char:
            if fence and fence[1][0] == fence_char and len(fence[1]) >= fence_width and not fence[2].strip():
                fence_char, fence_width = "", 0
            continue
        if fence and (fence[1][0] != "`" or "`" not in fence[2]):
            fence_char, fence_width = fence[1][0], len(fence[1])
            continue
        if ignore_drafts:
            opening = _DRAFT_START.fullmatch(line)
            if opening and draft_ends.get(opening[1], -1) > index:
                # Existing handoff carriers display independent drafts verbatim.
                # Only their extracted bodies declare requirements for the new issue.
                draft_end = draft_ends[opening[1]]
                continue
        declaration = line.lstrip(" \t")
        if not declaration.startswith(name):
            continue
        if found is not None or not declaration.startswith(marker):
            raise ValueError("Duplicate or malformed execution environment declaration")
        payload = declaration[len(marker):]
        if len(payload) > _MAX_PAYLOAD:
            raise ValueError("Execution environment declaration exceeds size limit")
        try:
            value = json.loads(payload, object_pairs_hook=_object)
        except (ValueError, RecursionError):
            raise ValueError("Malformed execution environment declaration") from None
        found = validate(value)
        if not found:
            raise ValueError("Execution environment declaration cannot be unknown")
    return found if found is not None else {}


def read_requirements(item):
    """Read one whole-line requirement declaration outside fenced Markdown examples."""
    if not isinstance(item, dict):
        raise ValueError("Execution requirements need an issue object")
    return _read_marker(item.get("description"), REQUIREMENTS_MARKER, _requirements, ignore_drafts=True)


def read_capabilities(text):
    return _read_marker(text, CAPABILITIES_MARKER, validate_capabilities)


def _marker(marker, value):
    return marker + json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def requirement_marker(required):
    return _marker(REQUIREMENTS_MARKER, _requirements(required))


def environment_marker(caps):
    normalized = validate_capabilities(caps)
    if not normalized:
        raise ValueError("Cannot declare an unknown execution environment")
    return _marker(CAPABILITIES_MARKER, normalized)


_LOCAL_CAPS_CACHE: tuple | None = None


def local_capabilities():
    """Observe this interpreter and executable availability without starting any tool."""
    global _LOCAL_CAPS_CACHE
    import os

    os_name = {"win32": "windows", "darwin": "macos", "linux": "linux"}.get(sys.platform)
    if not os_name:
        return {}
    key = (sys.platform, sys.version_info[:3], os.environ.get("PATH", ""), os.environ.get("PATHEXT", ""), shutil.which)
    cached = _LOCAL_CAPS_CACHE
    if cached is not None and cached[0] == key:
        _, py_ver, tools = cached
        return {"version": 1, "os": os_name, "python": py_ver, "tools": list(tools)}
    py_ver = ".".join(str(part) for part in sys.version_info[:3])
    tools = tuple(sorted(name for name in TOOL_NAMES if shutil.which(name) is not None))
    _LOCAL_CAPS_CACHE = (key, py_ver, tools)
    return {"version": 1, "os": os_name, "python": py_ver, "tools": list(tools)}


def missing(required, caps):
    """Return deterministic reasons; absent/invalid capabilities never assert availability."""
    if isinstance(required, dict) and not required:
        return []
    required = _requirements(required)
    try:
        caps = validate_capabilities(caps)
    except ValueError:
        caps = {}
    reasons = []
    if "os" in required and caps.get("os") not in required["os"]:
        reasons.append("os: requires " + ",".join(required["os"]) + "; observed " + caps.get("os", "unknown"))
    if "python_min" in required:
        observed = caps.get("python")
        minimum = _version(required["python_min"])
        current = _version(observed) if observed else ()
        if not current or current + (0,) * (3 - len(current)) < minimum + (0,) * (3 - len(minimum)):
            reasons.append("python: requires >=" + required["python_min"] + "; observed " + (observed or "unknown"))
    available = caps.get("tools", ())
    for name in required.get("tools", ()):
        if name not in available:
            reasons.append("tool: requires " + name + ("; environment unknown" if not caps else "; unavailable"))
    return reasons
