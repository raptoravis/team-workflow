"""Fixed Multica stream-json runtime for zero-token General Patrol.

Task text and CLI arguments never select an action or state directory.
"""
from pathlib import Path
import sys


def _run_once():
    from general_patrol_entry import run_once
    return run_once()


def main():
    if sys.argv[1:] == ["--version"]:
        print("MTW General Patrol 1.0.0")
        return 0
    if not sys.flags.isolated:
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from zero_token_runner import run_stream_json_runtime
    return run_stream_json_runtime("MTW General Patrol 1.0.0", _run_once)


if __name__ == "__main__":
    raise SystemExit(main())
