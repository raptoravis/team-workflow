"""One scheduled pass using only Multica's current task session."""
import json
import sys
from pathlib import Path

from native_watchdog import check
from runtime_bundle import installed_home


def run_once():
    try:
        home = installed_home(__file__)
        if not home:
            raise ValueError("Requires installed watchdog")
        result = check(home, scheduled=True, apply=True, recover=True, retire_quota_receipts=True)
        return 0, json.dumps(result)
    except Exception as error:
        frame = error.__traceback__
        stages = []
        while frame:
            code = frame.tb_frame.f_code
            if Path(code.co_filename).parent == Path(__file__).parent:
                stages.append(f"{Path(code.co_filename).stem}.{code.co_name}:{frame.tb_lineno}")
            frame = frame.tb_next
        return 1, " ".join(["MTW_WATCHDOG_ERROR", type(error).__name__, *stages[-4:]])


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit(2)
    code, message = run_once()
    print(message)
    raise SystemExit(code)
