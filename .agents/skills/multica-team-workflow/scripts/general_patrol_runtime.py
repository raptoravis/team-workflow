"""Fixed Multica stream-json runtime for zero-token General Patrol.

Task text and CLI arguments never select an action or state directory.
"""
import json
from pathlib import Path
import sys


def _has_stream_json(argv):
    if "--output-format=stream-json" in argv:
        return True
    for idx, arg in enumerate(argv[:-1]):
        if arg == "--output-format" and argv[idx + 1] == "stream-json":
            return True
    return False


def main():
    if sys.argv[1:] == ["--version"]:
        print("MTW General Patrol 1.0.0")
        return 0
    if not sys.flags.isolated or not _has_stream_json(sys.argv[1:]):
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from general_patrol_entry import run_once
    # A single user frame starts the turn. No commands, tools or paths from it
    # are evaluated. Authorization comes only from the task and online Run.
    max_line = 4 * 1024 * 1024
    frame = None
    for _ in range(32):
        line = sys.stdin.buffer.readline(max_line)
        if not line:
            return 2
        if len(line) >= max_line and not line.endswith(b"\n"):
            return 2
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            return 2
        if not isinstance(parsed, dict):
            return 2
        ftype = parsed.get("type")
        if ftype in ("keep_alive", "system"):
            continue
        if ftype == "control_request":
            req_id = parsed.get("request_id")
            if not isinstance(req_id, str) or not req_id:
                return 2
            reply = dict(subtype="success", request_id=req_id, response={})
            print(json.dumps(dict(type="control_response", response=reply)), flush=True)
            continue
        if ftype == "user":
            frame = parsed
            break
        return 2
    if not frame or frame.get("type") != "user":
        return 2
    code, message = run_once()
    print(json.dumps(dict(type="result", subtype="error_during_execution" if code else "success",
                          result=message, is_error=bool(code))), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
