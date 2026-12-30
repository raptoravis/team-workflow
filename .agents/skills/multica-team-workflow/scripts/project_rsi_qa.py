"""Local QA health proof and explicit review of pre-counter technical handoffs."""

import json
import re
import subprocess
from pathlib import Path

from general_quality import labels, time_of
from native_contract import HUMAN_RECOVERY_KEY, parse_ticket
from project_rsi import obj, require
from project_rsi_cases import digest, fingerprint
import qa_paths
import qa_read_health
import rsi_queue
from runtime_bundle import _release_files, _version

READS = "受管读取统计（本轮浏览器和最近日志）\n"
TECHNICAL = "qa_resume_exhausted"


def check_service(home, state, binding, worker, agent, daemon, version, reason):
    """Probe only the admin's own managed QA runtime, never a remote member's account."""
    from testbot_deploy import qa_versions

    if (
        reason not in {"save_read", "story_load"}
        or state.get("installation_mode") != "admin"
        or binding.get("daemon") != daemon
        or not daemon
        or agent.get("owner_id") != state["owner"]
        or worker["runtime_id"] != agent["runtime_id"]
        or agent["id"] != worker["id"]
        or worker["role"] != "qa"
        or not re.fullmatch("[a-f0-9]{24}", version)
        or version != binding.get("release")
    ):
        return None
    root = Path(home) / "releases" / version
    require(root.resolve() == root and _version(_release_files(root)) == version, "QA 检查程序版本变化")
    script = root / "scripts" / "doki_read_probe.mjs"
    if not script.is_file():
        return None
    repo = Path(state["repo_dir"])
    require(repo.is_absolute() and repo.resolve() == repo, "QA 仓库路径变化")
    deployed = qa_versions(repo)
    sha = deployed["deployed_sha"]
    if deployed.get("mode") != "local" or sha != deployed["catalog_sha"] or not re.fullmatch("[a-f0-9]{40}", sha):
        return None
    result = subprocess.run(
        ["node", str(script), str(repo), sha, reason],
        cwd=root,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=210,
        check=False,
    )
    if (
        result.returncode
        or len(result.stdout) > 512
        or json.loads(result.stdout) != dict(ok=True, sha=sha, kind=reason)
        or qa_versions(repo) != deployed
    ):
        return None
    return "local:" + digest([version, worker["id"], worker["runtime_id"], daemon, sha, reason])


def reviewed_resume(item, case):
    """Accept a controller promotion only if its original signed-scope pending record still matches."""
    meta = item["metadata"]
    packet = case["packet"]
    facts = packet["facts"]
    claim = obj(meta.get("mtw_native_claim"))
    ticket = meta.get("mtw_ticket")
    reason = qa_paths.portable_reason(item)
    reads = obj(meta.get("mtw_qa_reads"))
    counts = reads.get("counts")
    if (
        not ticket
        or not reason
        or packet.get("description_digest") != digest(item["description"])
        or any(
            meta.get(k) != facts.get(k)
            for k in (
                qa_paths.RESUME_KEY,
                "mtw_qa_reads",
                "mtw_qa_retry_reason",
                "mtw_ticket",
                "mtw_result",
                "mtw_consumed",
            )
        )
        or reads.get("ticket") != ticket
        or reads.get("run") != claim.get("run_id")
        or not qa_read_health._valid(counts)
        or counts["writes"]
        or counts.get("denied")
        or meta.get("mtw_qa_retry_reason") != ticket + ":" + reason
        or claim.get("qa_restart")
        or (reason == "save_read" and counts["slots_failed"] < 2)
        or (reason == "story_load" and not counts["summary_ok"])
    ):
        return None
    notice = obj(meta.get(HUMAN_RECOVERY_KEY))
    promoted = rsi_queue.HUMAN in labels(item)
    snapshot = item
    if promoted:
        if (
            notice.get("reason") != TECHNICAL
            or rsi_queue.PENDING in meta
            or case.get("application") != "requires_decision"
            or case["report"]["action"] != "needs_human"
        ):
            return None
        if rsi_queue.PENDING in facts:
            snapshot = dict(
                item,
                assignee_id=None,
                status=packet["status"],
                labels=[dict(name=n) for n in packet["labels"]],
                metadata={**meta, rsi_queue.PENDING: facts[rsi_queue.PENDING]},
            )
            entry = rsi_queue.pending(snapshot)
            if (
                not entry
                or entry["reason"] != TECHNICAL
                or notice.get("rsi") != entry["id"]
                or notice.get("ticket") != ticket
                or labels(item) != labels(snapshot) | {rsi_queue.HUMAN}
            ):
                return None
    else:
        entry = rsi_queue.pending(item)
        if (
            not entry
            or entry["reason"] != TECHNICAL
            or case.get("application") != "verification_failed"
            or case["report"]["action"] != "patch"
            or case.get("applied_at")
            or case.get("push")
            or meta.get(rsi_queue.PENDING) != facts.get(rsi_queue.PENDING)
        ):
            return None
    if fingerprint(snapshot) != case["fingerprint"]:
        return None
    previous = claim.get("previous_ticket")
    if meta.get("mtw_submit_comment") != meta.get("mtw_result"):
        prior = parse_ticket(previous) or {}
        # A retry posted before a transport failure may lack the new submit marker.
        # Require authenticated report history in addition to this narrow alternative.
        if (
            not promoted
            or packet.get("cause") != "manual"
            or rsi_queue.PENDING in facts
            or prior.get("role") != "qa"
            or prior.get("agent") != claim["agent"]
            or reads.get("safe") is not True
            or not qa_read_health.restart_failure(reads, reason)
        ):
            return None
    return qa_paths.exhausted_resume(item, reviewed_previous_ticket=previous)


def reviewed_history(api, binding, item, resume, runs):
    """Bind an explicit no-state review to immutable, same-worker reports for the entire issue."""
    meta = item["metadata"]
    claim = obj(meta["mtw_native_claim"])
    runs = sorted(runs, key=lambda r: time_of(r["created_at"]), reverse=True)
    require(
        runs
        and runs[0]["id"] == resume["run"]
        and len(runs) == len(claim["prior_run_ids"]) + 1
        and {r["id"] for r in runs[1:]} == set(claim["prior_run_ids"])
        and all(r.get("completed_at") and obj(r.get("attribution")).get("source") == "delegation" for r in runs),
        "QA 历史运行不完整",
    )
    rows = api("issue", "comment", "list", item["id"], "--full")
    require(isinstance(rows, list) and all(r.get("issue_id") == item["id"] for r in rows), "QA 记录范围变化")
    first = time_of(runs[qa_paths.RESUME_LIMIT - 1]["created_at"])
    allowed = {resume["agent"], binding["dispatcher"], binding["agent"], binding["engineer"]["agent"]}
    require(
        all(
            r.get("author_type") == "agent" and r.get("author_id") in allowed
            for r in rows
            if time_of(r.get("updated_at") or r["created_at"]) >= first
        ),
        "最近续测期间收到其他反馈",
    )
    evidence = []
    recent = 0
    for index, run in enumerate(runs):
        reports = [r for r in rows if r.get("source_task_id") == run["id"]]
        require(len(reports) == 1, "每轮须有唯一 QA 报告")
        (report,) = reports
        body = report["content"]
        require(
            report["author_type"] == "agent"
            and report["author_id"] == resume["agent"]
            and report.get("revision") == 1
            and not report.get("deleted_at")
            and not report.get("parent_id")
            and body
            and (index >= qa_paths.RESUME_LIMIT or "【QA 续测】" in body),
            "QA 报告身份或版本不符",
        )
        evidence.append([run["id"], report["id"], digest(body)])
        if READS in body:
            sample = json.loads(body.split(READS)[-1])
            counts = sample["counts"]
            require(
                qa_read_health._valid(counts) and not counts["writes"] and not counts.get("denied"),
                "有写入或权限风险，保留原节点",
            )
            if index == 0:
                reads = obj(meta.get("mtw_qa_reads"))
                require(all(reads.get(k) == sample[k] for k in ("sha", "logs", "counts")), "本轮读取统计变化")
            if index < qa_paths.RESUME_LIMIT:
                if qa_paths.portable_reason(item) == "story_load":
                    require(counts["summary_ok"] > 0, "未确认中文基准稿读取")
                recent += 1
    minimum = qa_paths.RESUME_LIMIT if qa_paths.portable_reason(item) == "story_load" else 2
    require(recent >= minimum, "最近续测缺少受管只读统计")
    return digest(evidence)
