"""Keep an engineering handoff valid across provably text-only comment Runs."""
from general_quality import time_of
from native_contract import RUN_TERMINAL


def text_only(api, item, run, finished):
    if (run.get("status") != "completed" or not run.get("completed_at") or not run.get("trigger_comment_id")
            or run.get("workspace_id") != item.get("workspace_id") or run.get("issue_id") != item["id"]
            or not run.get("created_at") or time_of(run["created_at"]) <= time_of(finished)):
        return False
    page = api("issue", "run-messages", run["id"])
    if isinstance(page, dict):
        if page.get("has_more") or page.get("truncated") or page.get("next_cursor"):
            return False
        page = page.get("messages")
    if not isinstance(page, list) or not page or len(page) > 256:
        return False
    cursor, answered = -1, False
    for row in page:
        if (not isinstance(row, dict) or row.get("task_id") != run["id"] or row.get("issue_id") != item["id"]
                or row.get("truncated") or row.get("tool_calls") or row.get("tool_call_id")):
            return False
        seq = row.get("seq", row.get("sequence"))
        if type(seq) is not int or seq <= cursor:
            return False
        cursor = seq
        kind = row.get("type")
        if kind not in {"assistant", "assistant_message", "message", "text", "reasoning", "thinking", "heartbeat", "status", "turn_started"}:
            return False
        # Structured content may hide tool calls inside an otherwise textual message.
        content = row.get("content")
        if isinstance(content, list) and any(not isinstance(block, dict) or block.get("type") not in {"text", "thinking", "reasoning"} for block in content):
            return False
        if isinstance(content, dict):
            return False
        answered |= kind in {"assistant", "assistant_message", "message", "text"}
    return answered


def handoff_run(api, item, claim, runs, *, allow_questions=False):
    """Never ignore active, unknown, tool-executing or incompletely observed Runs."""
    if not isinstance(runs, list) or not runs or any(not isinstance(r, dict) or not r.get("id") for r in runs):
        raise ValueError("Invalid engineering Run history")
    if len({r["id"] for r in runs}) != len(runs) or any(r.get("status") not in RUN_TERMINAL for r in runs):
        raise ValueError("Duplicate engineering Runs")
    origin = next((r for r in runs if r["id"] == claim.get("run_id")), None)
    if not origin or origin.get("agent_id") != claim.get("agent"):
        raise ValueError("Original engineering Run is missing or changed")
    later = [r for r in runs if r["id"] != origin["id"] and time_of(r["created_at"]) >= time_of(origin["created_at"])]
    if not later:
        return origin, []
    if not allow_questions or origin.get("status") != "completed" or not origin.get("completed_at"):
        raise ValueError("最近 Run 与原人工交接不符")
    if len(later) > 16 or not all(text_only(api, item, r, origin["completed_at"]) for r in later):
        raise ValueError("后续 Run 无法证明为只读问答")
    return origin, sorted(r["id"] for r in later)
