"""Fixed Multica stream-json runtime. Task text and CLI arguments never select an action."""
import json
from pathlib import Path
import sys


def main():
    if sys.argv[1:] == ["--version"]:
        print("MTW Watchdog 1.0.0")
        return 0
    if not sys.flags.isolated or "--output-format" not in sys.argv or "stream-json" not in sys.argv:
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from watchdog_entry import run_once
    # A single user frame starts the turn. No commands, tools or paths from it
    # are evaluated. Authorization comes only from the task and online Run.
    def read_frame():
        line = sys.stdin.buffer.readline(4 * 1024 * 1024)
        return json.loads(line) if line else {}
    frame = read_frame()
    if frame.get("type") == "control_request" and frame.get("request", {}).get("subtype") == "initialize":
        reply = dict(subtype="success", request_id=frame["request_id"], response={})
        print(json.dumps(dict(type="control_response", response=reply)), flush=True)
        frame = read_frame()
    if frame.get("type") != "user":
        return 2
    code, message = run_once()
    print(json.dumps(dict(type="result", subtype="error_during_execution" if code else "success",
                          result=message, is_error=bool(code))), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
