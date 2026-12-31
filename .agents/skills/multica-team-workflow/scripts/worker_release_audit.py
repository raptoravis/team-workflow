"""Compare instruction-pinned releases; this is observation, never an admission gate."""
import re

import runtime_bundle


def expected_release():
    return runtime_bundle._version(runtime_bundle._files(runtime_bundle.SOURCE))


def inspect(agent, expected):
    versions = sorted(set(re.findall(r"[/\\]releases[/\\]([a-f0-9]{24})[/\\]",
                                    (agent or {}).get("instructions") or "")))
    actual = versions[0] if len(versions) == 1 else None
    return dict(expected=expected, pinned=actual,
                state=("ambiguous" if len(versions) > 1 else "unknown" if not actual else
                       "matched" if actual == expected else "different"),
                evidence="agent_instructions", running_release_verified=False)
