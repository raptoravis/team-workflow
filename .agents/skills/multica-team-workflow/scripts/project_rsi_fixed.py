"""Recheck former Doki QA capability gaps with fixed local suites, never with live access."""
import contextlib
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import subprocess

import general_control
from general_quality import labels
import isolated_qa
from native_contract import BOT_PAUSE_PREFIX, scope_digest, valid_sha
from project_rsi import SENSITIVE, obj, reopen, require, scoped, worker_release
from rsi_queue import held
import qa_paths
from resources import save
from runtime_bundle import _release_files, _version


# Registration by a repair candidate alone must not confer automatic recovery.
RECOVERABLE = {
    ("v3-post-action-npc-reaction-english-opening", "guest-action-save", "guest"): "guest-action-save",
    ("v3-objective-route-recap", "chapter-travel-scope", "gameplay"): "chapter-travel",
    ("guest-trial-save-transfer", "legacy-sqlite-migration", "gameplay"): "legacy-sqlite-migration",
    ("doki-cli-sdk-authoring", "loopback-asset-origin", "creator"): "loopback-assets",
}


def fixed_case(state, item):
    if (state["repository"], state["branch"]) != qa_paths.DOKI or not scoped(item, state):
        return None
    description = item.get("description") or ""
    if (not description.startswith(f"MTW_QA_SESSION {scope_digest(state)} ")
            or "qa_mode=refactor" in description or "qa_mode=sweep" in description
            or " refactor:" in (item.get("title") or "")
            or " sweep:" in (item.get("title") or "")):
        return None
    path = qa_paths.read_marker(item)
    features = re.findall(r"^- 功能 ID：`([^`\r\n]+)`", description, re.M)
    if not path or len(features) != 1:
        return None
    fid = features[0]
    case = RECOVERABLE.get((fid, path["id"], path["profile"]))
    focus = description.partition("**实测路径**：")[2].partition("## 通过条件")[0]
    if not case:
        return None
    claim = obj((item.get("metadata") or {}).get("mtw_native_claim"))
    binding = qa_paths.worker_binding(state.get("repo_dir"), item, claim)
    if (qa_paths.requirements(fid, path, focus, True, binding)
            or qa_paths.isolated_case(fid, path, [], binding) != case
            or isolated_qa.SCOPE.get(case) != (fid, path["id"])):
        return None
    return case


def eligible(item):
    m = item.get("metadata") or {}
    claim = obj(m.get("mtw_native_claim"))
    ticket = m.get("mtw_ticket")
    if (not held(item) or item["status"] not in ("todo", "in_progress", "blocked")
            or claim.get("role") != "qa" or claim.get("stage") or claim.get("isolated_case")
            or not ticket or ticket != claim.get("ticket") or ticket != m.get("mtw_consumed")
            or SENSITIVE.intersection(m)
            or any(k in m for k in ("mtw_pending_manual_merge", "mtw_native_wait", "mtw_native_deploy_wait"))):
        return False
    action = m.get("mtw_qa_action")
    return ((not action and m.get("mtw_result") == ticket + ":wait_fixture")
            or (action == ticket + ":access" and m.get("mtw_result") == ticket + ":human"))


def previous_gap(home, api, run, release):
    """Prove the original QA execution used a release predating the fixed paths."""
    messages = api("issue", "run-messages", run)
    messages = messages.get("messages", []) if isinstance(messages, dict) else messages
    prefix = re.escape((home / "releases").as_posix())
    prior = set()
    for row in messages:
        if row.get("type") == "tool_use":
            text = re.sub(r"[\\/]+", "/", json.dumps(row.get("input"), ensure_ascii=False))
            prior.update(re.findall(prefix + r"/([a-f0-9]{24})/", text, re.I))
    require(len(prior) == 1 and release not in prior, "没有唯一旧版 QA 运行证据")
    old = home / "releases" / prior.pop()
    require(old.resolve() == old and _version(_release_files(old)) == old.name
            and qa_paths.FIXED_MARKER not in (old / "scripts/qa_paths.py").read_text(encoding="utf8"),
            "旧版入口缺失未证实")


def verify(repo, case, sha):
    """Only the installed executor selects commands. Persist counts, never raw test output."""
    with contextlib.redirect_stdout(io.StringIO()):
        result = isolated_qa.execute(repo, [case], expected_sha=sha)
    row = result["cases"][case]
    expected = isolated_qa.FIXED_CASES[case]
    if case == isolated_qa.QUEST_GATES:
        browser = row["browser"]
        require(browser == dict(surface="isolated_npc_action_cards", current="enabled", wrong_node="hidden",
                                lock_reason_parity=True, console_errors=[], unexpected_http=[]), "浏览器证据不完整")
    require(len(expected) == {isolated_qa.QUEST_GATES: 2, "chapter-travel": 7, "legacy-sqlite-migration": 8, "loopback-assets": 1, "guest-action-save": 11}[case]
            and result["passed"] is True and result["environment"] == "isolated"
            and result["version"]["mode"] == "local" and result["version"]["deployed_sha"] == sha
            and row["passed"] is True and row["pytest"] == len(expected)
            and sorted(row["cases"]) == sorted(expected) and row["network"] == row["subprocess"] == "denied"
            and row["sqlite"] == "sandbox_only", "固定用例未通过")
    if case == "loopback-assets":
        check = row["integration"]
        require(check["passed"] is True and check["downloaded"] == 1 and check["revoked"] is True
                and check["fallbacks"] == 3 and check["origin_refusal"] is True
                and check["recovered"] is True and check["console_errors"] == [], "回环验证不完整")
    return len(expected)


def plan(state, item, api, worker, meta, case, release):
    m = item["metadata"]
    claim = obj(m["mtw_native_claim"])
    aid = claim["agent"]
    dispatcher = state["embedded"]["dispatcher_agent"]
    require(eligible(item) and fixed_case(state, item) == case and worker["role"] == "qa"
            and worker["id"] == aid and claim.get("control_issue") == state["control_issue"]
            and BOT_PAUSE_PREFIX + aid not in meta
            and (obj(meta.get("mtw_cooldown." + aid)).get("until") or 0) <= datetime.now(timezone.utc).timestamp(),
            "原单或 QA 能力已变化")
    for node in (aid, dispatcher):
        agent = api("agent", "get", node)
        require(agent["id"] == node and agent["workspace_id"] == state["workspace"]
                and agent["owner_id"] == state["owner"] and not agent.get("archived_at")
                and worker_release(agent) == release, "QA 和派单器须与 RSI 同版本")
        if node == aid:
            lines = agent["instructions"].splitlines()
            require(agent["runtime_id"] == worker["runtime_id"] and qa_paths.FIXED_MARKER in lines
                    and qa_paths.ISOLATED_MARKER in lines, "原 QA 节点未部署固定执行器")
    result = general_control.unblock_plan(state, api, item, dispatcher, None, rsi=True)
    require(result["lane"] == "qa" and not result["stage"], "QA 阶段变化")
    return result


def recover(home, state, api, item, worker, meta, log, report, detail, now, *, scheduled, fresh_control):
    """Verify a formerly missing runner once. Dispatch still owns the new ticket and final verdict."""
    from project_rsi import HISTORY
    from project_rsi_runtime import BINDING

    iid = item["id"]
    key = "recover/" + iid
    stamp = int(now.timestamp())
    if (report.get("hold") or report["actions"] or key in log["events"] or not eligible(item)
            or qa_paths.repair_pending(item, scope_digest(state), stamp)
            or (state["repository"], state["branch"]) != qa_paths.DOKI):
        return
    attempts = log.setdefault("fixed_qa", {})
    previous = attempts.get(iid, {})
    if stamp - previous.get("at", 0) < 1800 or report.get("fixed_qa"):
        return
    try:
        original = api("issue", "get", iid)
        case = fixed_case(state, original)
        if not case or original["revision"] != item["revision"]:
            return
        binding = json.loads((home / BINDING).read_text(encoding="utf8"))
        release = binding["release"]
        require(re.fullmatch("[a-f0-9]{24}", release) and binding["scope"] == scope_digest(state),
                "RSI 绑定不匹配")
        initial = plan(state, original, api, worker, meta, case, release)
        previous_gap(home, api, initial["run"], release)
        if not scheduled:
            detail["action"] = "可在固定隔离环境复验：" + case
            return
        repo = Path(state["repo_dir"])
        version = isolated_qa.versions(repo)
        require(version.get("mode") == "local" and valid_sha(version["deployed_sha"]), "仅限本地 QA")
        sha = version["deployed_sha"]
        release_root = home / "releases" / release
        require(release_root.resolve() == release_root and _version(_release_files(release_root)) == release,
                "RSI 运行快照有变化")
        require(all((release_root / "scripts" / name).read_bytes() == (isolated_qa.HERE / name).read_bytes()
                    for name in ("isolated_qa.py", "project_policy.py", "qa_project.py", "qa_setup.py", "isolated_guard.py", "isolated_loopback.py",
                                 "isolated_loopback.mjs", "isolated_guest_action.py", "qa_paths.py")), "隔离执行器尚未同步")
        proof = dict(issue=item["identifier"], case=case, release=release, sha=sha, at=stamp, status="checking")
        report["fixed_qa"] = attempts[iid] = proof

        def probe():
            control = fresh_control()
            fresh = api("issue", "get", iid)
            require(fresh.get("description") == original.get("description")
                    and fresh["metadata"] == original["metadata"] and labels(fresh) == labels(original),
                    "原单证据已变化")
            return plan(state, fresh, api, worker, control, case, release)

        require(probe() == initial, "原单已变化")
        save(home / HISTORY, log)
        proof["tests"] = verify(repo, case, sha)
        require(isolated_qa.versions(repo) == version and probe() == initial, "复验期间部署或工单已变化")
    except (KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        detail["action"] = "未确认隔离入口或复验证据，保留人工处理"
        if report.get("fixed_qa"):
            report["fixed_qa"].update(status="unverified", error=type(exc).__name__)
        return

    # Record intent before the first remote change. Never replay an uncertain handoff.
    log["events"][key] = dict(at=stamp, status="pending")
    proof["status"] = "verified"
    save(home / HISTORY, log)
    reopen(state, api, initial, probe)
    log["events"][key]["status"] = "confirmed"
    proof["status"] = "requeued"
    detail["action"] = "隔离复验通过，已恢复原队列"
    report["actions"].append(dict(kind="reopen", issue=item["identifier"], reason=case))
    save(home / HISTORY, log)
