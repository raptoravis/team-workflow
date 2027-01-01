"""Owner-reviewed diagnostic runs for an otherwise unchanged QA handoff."""

import hashlib
import json

from general_quality import time_of
from native_contract import RUN_TERMINAL


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _require(value, reason):
    if not value:
        raise ValueError(reason)


def snapshot(api, item, claim, runs, owner):
    """Return fingerprints only. The owner must independently review every full trace."""
    _require(claim.get("role") == "qa" and not claim.get("stage"), "仅 QA 续测可复核诊断")
    _require(isinstance(runs, list) and runs and len({r["id"] for r in runs}) == len(runs),
             "运行历史不完整")
    origin = next((r for r in runs if r["id"] == claim.get("run_id")), None)
    _require(origin and origin.get("status") == "completed" and origin.get("completed_at")
             and origin.get("agent_id") == claim.get("agent"), "原 QA Run 不符")
    later = sorted((r for r in runs if r["id"] != origin["id"]
                    and time_of(r["created_at"]) >= time_of(origin["created_at"])),
                   key=lambda r: time_of(r["created_at"]))
    _require(0 < len(later) <= 16 and all(r.get("status") in RUN_TERMINAL for r in runs)
             and all(r.get("status") == "completed" for r in later),
             "存在活动、失败或未核对的 Run")
    results = []
    for run in later:
        attribution = run.get("attribution") or {}
        evidence = attribution.get("evidence") or {}
        source = attribution.get("source")
        reference = run.get("wakeup_id") if source == "trigger_owner" else run.get("trigger_comment_id")
        # A separately authorized diagnostic agent may share the original runtime.
        _require(run.get("workspace_id") == item.get("workspace_id") and run.get("issue_id") == item["id"]
                 and isinstance(run.get("agent_id"), str) and run["agent_id"]
                 and run.get("runtime_id") == origin.get("runtime_id")
                 and run.get("completed_at") and time_of(run["created_at"]) > time_of(origin["completed_at"])
                 and source in ("trigger_owner", "direct_human") and attribution.get("precise") is True
                 and (attribution.get("initiator") or {}).get("id") == owner
                 and (attribution.get("originator") or {}).get("id") == owner
                 and isinstance(reference, str) and reference, "诊断 Run 来源不符")
        if source == "trigger_owner":
            _require(evidence == {"kind": "issue_wakeup", "ref_id": reference}, "诊断唤醒来源不符")
            trigger = api("issue", "wakeup", "get", item["id"], reference)
            _require(trigger.get("id") == reference and trigger.get("workspace_id") == item["workspace_id"]
                     and trigger.get("issue_id") == item["id"] and trigger.get("agent_id") == run["agent_id"]
                     and trigger.get("created_by") == owner and trigger.get("source_task_id") is None
                     and trigger.get("kind") == "at" and trigger.get("mode") == "once"
                     and trigger.get("revision") == 1 and trigger.get("enabled") is False
                     and trigger.get("fire_count") == 1 and trigger.get("last_task_id") == run["id"]
                     and trigger.get("last_task_status") == "completed" and not trigger.get("last_error"),
                     "诊断唤醒来源不符")
            trigger_fields = ("id", "workspace_id", "issue_id", "agent_id", "created_by", "kind", "mode",
                              "revision", "enabled", "fire_count", "last_task_id", "last_task_status",
                              "source_task_id", "instruction", "created_at", "updated_at")
        else:
            _require(not run.get("wakeup_id") and evidence == {"kind": "comment", "ref_id": reference},
                     "诊断评论来源不符")
            rows = api("issue", "comment", "list", item["id"], "--thread", reference, "--tail", "0")
            matches = [r for r in rows if r.get("id") == reference and r.get("issue_id") == item["id"]]
            _require(len(matches) == 1, "诊断评论不存在")
            trigger = matches[0]
            _require(trigger.get("author_type") in ("member", "user") and trigger.get("author_id") == owner
                     and not trigger.get("parent_id") and not trigger.get("source_task_id")
                     and not trigger.get("deleted_at") and trigger.get("revision") == 1
                     and trigger.get("created_at") and time_of(trigger["created_at"]) <= time_of(run["created_at"]),
                     "诊断评论来源不符")
            trigger_fields = ("id", "issue_id", "author_type", "author_id", "parent_id", "source_task_id",
                              "revision", "content", "created_at", "updated_at", "attachments", "deleted_at")
        messages = api("issue", "run-messages", run["id"])
        if isinstance(messages, dict):
            _require(not any(messages.get(k) for k in ("has_more", "truncated", "next_cursor")),
                     "诊断执行记录不完整")
            messages = messages.get("messages")
        _require(isinstance(messages, list) and 0 < len(messages) <= 256, "诊断执行记录不完整")
        seq = -1
        for message in messages:
            _require(isinstance(message, dict) and message.get("task_id") == run["id"]
                     and message.get("issue_id") == item["id"] and not message.get("truncated")
                     and not message.get("output_truncated") and type(message.get("seq")) is int
                     and message["seq"] > seq, "诊断执行记录不完整")
            seq = message["seq"]
        fields = ("id", "issue_id", "workspace_id", "agent_id", "runtime_id", "status",
                  "created_at", "completed_at", "wakeup_id", "attribution")
        results.append(dict(run=run["id"], wakeup=reference, digest=_digest({
            "run": {k: run.get(k) for k in fields},
            "wakeup": {k: trigger.get(k) for k in trigger_fields},
            "messages": messages,
        })))
    return origin, results


def reviewed(api, item, claim, runs, owner, comment):
    origin, snapshots = snapshot(api, item, claim, runs, owner)
    _require(isinstance(comment, dict) and comment.get("issue_id") == item["id"]
             and comment.get("author_type") in ("member", "user") and comment.get("author_id") == owner
             and not comment.get("parent_id") and not comment.get("source_task_id")
             and not comment.get("deleted_at") and comment.get("revision") == 1
             and comment.get("created_at")
             and all(time_of(comment["created_at"]) >= time_of(run["completed_at"])
                     for run in runs if run["id"] in {s["run"] for s in snapshots}),
             "需要原管理员在所有诊断完成后记录复核")
    lines = (comment.get("content") or "").splitlines()
    marker = "MTW_QA_DIAGNOSTIC_REVIEW " + _digest(claim["ticket"]) + " " + origin["id"]
    records = ["MTW_QA_DIAGNOSTIC_RUN " + s["run"] + " " + s["wakeup"] + " " + s["digest"]
               for s in snapshots]
    actual = [line.strip() for line in lines if line.startswith("MTW_QA_DIAGNOSTIC_")]
    _require(actual == [marker, *records], "管理员复核与完整诊断记录不一致")
    return origin, snapshots


def latest_owner_review(api, item, claim, runs, owner):
    """A later human comment or edit supersedes an earlier diagnostic review."""
    rows = api("issue", "comment", "list", item["id"], "--full")
    _require(isinstance(rows, list) and all(isinstance(r, dict) and r.get("issue_id") == item["id"] for r in rows),
             "原单评论不完整")
    humans = [r for r in rows if r.get("author_type") in ("member", "user")
              and not r.get("deleted_at") and r.get("created_at")]
    _require(humans, "缺少管理员复核")
    humans.sort(key=lambda r: (time_of(r.get("updated_at") or r["created_at"]), r.get("id", "")))
    comment = humans[-1]
    origin, snapshots = reviewed(api, item, claim, runs, owner, comment)
    return origin, snapshots, comment
