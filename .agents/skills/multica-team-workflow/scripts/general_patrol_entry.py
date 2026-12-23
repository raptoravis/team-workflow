"""One zero-token General Patrol pass using only Multica's current task session."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import generalbot as gb
import general_followup as followup
from general_patrol_identity import authorize
from multica_api import api_session, check_scope, cli, restore_api_context
from native import native_state
from native_contract import scope_digest
from resources import save
from runtime_bundle import installed_home

RECEIPT_NAME = "general-patrol-run.json"


@restore_api_context
def run_once():
    try:
        home = installed_home(__file__)
        if not home:
            raise ValueError("Requires installed general patrol release")
        state = native_state(home)
        with api_session():
            binding, live_run, task = authorize(home, state, cli)
            check_scope(dict(state, profile=None))
            now = datetime.now(gb.CST)
            scheduled = live_run["source"] == "schedule"
            push = bool(state.get("general_notify"))
            result = gb.run(
                home,
                state,
                cli,
                "patrol",
                now,
                record=scheduled,
                push=push,
                live_run=live_run,
            )
        observed_at = int(datetime.now(timezone.utc).timestamp())
        compact = {
            "mode": "patrol",
            "source": live_run["source"],
            "run": live_run["id"],
            "task": task,
            "scope": scope_digest(state),
            "release": binding["release"],
            "observed_at": observed_at,
            "rules_delegated_to": result.get("health", {}).get("rules_delegated_to"),
            "notification": result.get("notification"),
            "recorded": result.get("recorded", False),
            "summary": result.get("summary", []),
            "risks": result.get("risks", {}),
            "faults": result.get("health", {}).get("faults", []),
            "alerts": len((result.get("diagnostics") or {}).get("alerts", [])),
            "transitions": len((result.get("diagnostics") or {}).get("transitions", [])),
            "unchecked": (result.get("diagnostics") or {}).get("unchecked", 0),
        }
        if scheduled:
            receipt_path = followup.history_file(home).with_name(RECEIPT_NAME)
            receipt_path.parent.mkdir(exist_ok=True)
            save(receipt_path, {
                k: compact[k]
                for k in ("run", "task", "scope", "release", "observed_at",
                          "rules_delegated_to", "notification", "recorded", "alerts", "transitions")
            })
        return 0, json.dumps(compact, ensure_ascii=False)
    except Exception as error:
        frame = error.__traceback__
        stages = []
        while frame:
            code = frame.tb_frame.f_code
            if Path(code.co_filename).parent == Path(__file__).parent:
                stages.append(f"{Path(code.co_filename).stem}.{code.co_name}:{frame.tb_lineno}")
            frame = frame.tb_next
        return 1, " ".join(["MTW_GENERAL_PATROL_ERROR", type(error).__name__, *stages[-4:]])


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit(2)
    code, message = run_once()
    print(message)
    raise SystemExit(code)
