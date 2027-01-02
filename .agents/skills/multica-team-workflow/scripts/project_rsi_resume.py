"""Evidence-bound QA restarts. A diagnosis alone cannot clear an operator hold."""

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import general_control
import multica_api
import qa_paths
import qa_read_health
import rsi_queue
from general_quality import labels, time_of
from native_contract import BOT_PAUSE_PREFIX
from project_rsi import (SENSITIVE, control, dispatch_state, human_decision, obj, pool, recovery_worker,
                         reopen, require, scoped, worker_release)
from project_rsi_cases import JOURNAL, _live_releases, case_dir, digest, fingerprint, journal
from worker_context import preview
from resources import save


def source_evidence(item):
    meta = item["metadata"]
    return digest([meta.get(k) for k in (qa_paths.RESUME_KEY, "mtw_qa_reads", "mtw_qa_retry_reason",
                                         "mtw_result", "mtw_submit_comment", "mtw_qa_action", "mtw_human_action")])


def destination(home, scope, item, resume):
    """Dispatch reads controller intent locally. Issue text cannot authorize a move."""
    path = Path(home) / JOURNAL
    if not path.is_file():
        return None
    require(path.resolve() == path, "RSI 案例重定向")
    data = json.loads(path.read_text(encoding="utf8"))
    require(data["scope"] == scope, "RSI 作用域变化")
    matches = [c["resume_intent"] for c in data["cases"].values() if c["issue"] == item["id"]
               and c.get("resume_intent", {}).get("original_run") == resume["run"]
               and c["resume_intent"].get("restart")]
    if not matches:
        return None
    intent, = matches
    if intent.get("source_evidence") and item["metadata"].get("mtw_ticket") == resume["ticket"]:
        require(intent["source_evidence"] == source_evidence(item), "换机复验原始证据已变化")
    require(intent["ticket"] == resume["ticket"] and intent["description"] == digest(item["description"])
            and intent["restart"]["agent"] != resume["agent"]
            and intent["restart"]["daemon"] != resume["daemon"], "换机复验范围已变化")
    return intent["restart"]


def healthy_save(state, api, worker, now):
    """Use a completed, consumed save test, not general worker throughput."""
    page = api("issue", "list", "--project", state["project"], "--status", "done",
               "--assignee-id", worker["id"], "--limit", "50", "--fields", "id,title")
    for row in page["issues"]:
        if not row.get("title", "").endswith("[explore] save-resume / save-resume"):
            continue
        source = api("issue", "get", row["id"])
        m = source["metadata"]
        claim = obj(m.get("mtw_native_claim"))
        ticket = m.get("mtw_ticket")
        if (not scoped(source, state) or source["status"] != "done" or claim.get("role") != "qa"
                or not ticket or ticket != m.get("mtw_consumed") or ticket != claim.get("ticket")
                or claim.get("agent") != worker["id"] or m.get("mtw_result") != ticket + ":done"
                or m.get("mtw_submit_comment") != m["mtw_result"]
                or (qa_paths.read_marker(source) or {}).get("id") != "save-resume"):
            continue
        runs = api("issue", "runs", row["id"])
        last = max(runs, key=lambda r: time_of(r["created_at"]))
        if (last["id"] == claim.get("run_id") and last["status"] == "completed"
                and last["agent_id"] == worker["id"] and last["runtime_id"] == worker["runtime_id"]
                and last["workspace_id"] == state["workspace"] and last["issue_id"] == row["id"]
                and 0 <= (now - time_of(last["completed_at"])).total_seconds() < 6 * 3600):
            return last["id"]
    return None


def _cause(case):
    name = case.get("report", {}).get("learning", {}).get("root_cause")
    return "qa-summary-sync-cover-timeout" if name == "qa-summary-sync-oss-cover-timeout" else name


def _shared_patch(home, data, case, release, *, operator):
    """Only a proven shared technical incident and an independently verified rollout qualify."""
    root = _cause(case)
    if not root or root == "unconfirmed":
        return None
    for key, peer in reversed(list(data["cases"].items())):
        push = peer.get("push", {})
        if (peer["issue"] == case["issue"] or _cause(peer) != root or peer.get("report_rejected")
                or peer.get("report", {}).get("action") != "patch" or not push.get("run_id")
                or push.get("status") != "ci_passed" or not push.get("pushed")
                or push["pushed"] != push.get("commit")
                or obj(peer["packet"]["facts"].get("mtw_native_claim")).get("role") != "qa"):
            continue
        receipt = json.loads((case_dir(home, key) / "patch-receipt.json").read_text(encoding="utf8"))
        if (receipt.get("git_commit") != push["pushed"] or not peer.get("verified_release")
                or receipt.get("verified_release") != peer["verified_release"]):
            continue
        if (peer.get("status") == "applied" and receipt.get("status") == "deployed"
                and not receipt.get("pending") and receipt.get("release") == release == peer["verified_release"]):
            return key
        # A manual fleet refresh can supersede a pinned patch. For this legacy
        # incident check the exact fixed code paths against the verified snapshot.
        if (operator and root == "qa-summary-sync-cover-timeout" and "scripts/doki_qa.mjs" in peer.get("push_files", {})
                and receipt.get("status") in ("published_local", "deployed")):
            from runtime_bundle import _files, _version
            def section(version):
                files = _files(home / "releases" / version, use_cache=False)
                require(_version(files) == version, "运行包内容变化")
                body = files["scripts/doki_qa.mjs"].replace(b"\r\n", b"\n")
                start = body.index(b"export function qaRequestPath(")
                stop = body.index(b"export function importValidationBody(", start)
                require(b"include_covers=false" in body[start:stop]
                        and b"const requestPath = qaRequestPath(path, options.method)" in body[start:stop]
                        and b"await api('/api/creator/packs/summary')" in body, "摘要请求缺少修复")
                return body[start:stop]
            if section(peer["verified_release"]) == section(release):
                return key
    return None


def _restart_ready(item, resume, runs, *, operator):
    m = item["metadata"]
    reason = qa_paths.portable_reason(item)
    if not reason or len(runs) < qa_paths.RESUME_LIMIT or len(runs) != len({r["id"] for r in runs}):
        return False
    if any(r["status"] != "completed" or r["agent_id"] != resume["agent"] or r["issue_id"] != item["id"]
           or r["workspace_id"] != item["workspace_id"] for r in runs):
        return False
    ids = [r["id"] for r in sorted(runs, key=lambda r: time_of(r["created_at"]))]
    claim = obj(m.get("mtw_native_claim"))
    if ids[-1] != resume["run"] or (len(ids) > qa_paths.RESUME_LIMIT
            and set(claim.get("prior_run_ids", ())) != set(ids[:-1])):
        return False
    if operator:
        return True  # The explicit review path additionally authenticates the complete report history.
    reads = obj(m.get("mtw_qa_reads"))
    return (reads.get("safe") is True and qa_read_health.restart_failure(reads, reason)
            and reads.get("ticket") == resume["ticket"] and reads.get("run") == resume["run"]
            and m.get("mtw_qa_retry_reason") == resume["ticket"] + ":" + reason
            and resume.get("read_only") == ids)


def _eligible(item, case, *, operator, reviewed=False, direct=False):
    meta = item["metadata"]
    resume = qa_paths.exhausted_resume(item)
    facts = case["packet"]["facts"]
    claim = obj(meta.get("mtw_native_claim"))
    intent = case.get("resume_intent")
    original = dict(item, status=intent["status"], assignee_id=intent["owner"]) if intent else item
    if reviewed:
        from project_rsi_qa import reviewed_resume
        if not operator:
            return None
        resume = reviewed_resume(original, case)
    if (not resume or case["issue"] != item["id"] or case.get("resumed") or case.get("report_rejected")
            or (not direct and (case.get("status") != "diagnosed" or not case.get("analysis_run")))
            or (not reviewed and fingerprint(original) != case["fingerprint"]) or human_decision(meta)
            or (SENSITIVE | rsi_queue.PROTECTED | {"mtw_native_wait", "mtw_native_deploy_wait",
                                                  "mtw_intake_after", "mtw_qa_repair"}).intersection(meta)
            or not rsi_queue.held(item) or resume["ticket"] != meta.get("mtw_consumed")
            or obj(facts.get("mtw_native_claim")) != claim or item.get("blocked_count") or item.get("duplicate_of")
            or (intent and (intent["original_run"] != resume["run"] or intent["ticket"] != resume["ticket"]
                            or intent["description"] != digest(item["description"])))):
        return None
    if operator:
        if case["packet"].get("description") != preview(item.get("description"), 3000):
            return None
        if reviewed:
            return resume
        return resume if (case["report"]["action"] in {"needs_human", "wait", "diagnosed"}
                          and rsi_queue.HUMAN in labels(item) and rsi_queue.PENDING not in meta) else None
    pending = rsi_queue.pending(item)
    if direct and (case.get("status") != "qa_restarting" or case.get("report") or case.get("analysis_run")
                   or not qa_paths.portable_reason(item)):
        return None
    if (not pending or pending["reason"] != "qa_resume_exhausted"
            or not direct and (case["report"]["action"] not in ("wait", "diagnosed")
                               or case.get("application") != "diagnosis_recorded")
            or any(meta.get(k) != facts.get(k) for k in (qa_paths.RESUME_KEY, "mtw_qa_reads", "mtw_qa_retry_reason"))
            or case["packet"].get("description_digest") != digest(item["description"])):
        return None
    return resume


def recover(home, state, binding, data, key, api, authorize, *, operator_run=None, fresh_on=None,
            review_history=False, reviewed_existing_story=False, apply=True):
    """Retry one unchanged incident. Persist intent before writes so interruption is replayable."""
    case = data["cases"][key]
    item = api("issue", "get", case["issue"])
    operator = bool(operator_run)
    reviewed = bool(operator and fresh_on and review_history)
    if reviewed_existing_story and (not reviewed or qa_paths.portable_reason(item) != "story_load"):
        return None
    direct = case["status"] == "qa_restarting"
    resume = _eligible(item, case, operator=operator, reviewed=reviewed, direct=direct)
    if not resume or (state["repository"], state["branch"]) != qa_paths.DOKI or not scoped(item, state):
        return None
    if operator:
        require(operator_run == resume["run"], "指定的 QA Run 已变化")
        if reviewed:
            from native_contract import HUMAN_RECOVERY_KEY
            notice = obj(item["metadata"].get(HUMAN_RECOVERY_KEY))
            if notice and notice.get("ticket") != resume["ticket"]:
                require(any(c["issue"] == item["id"] and c.get("resumed")
                            and obj(c.get("packet", {}).get("facts", {}).get("mtw_native_claim")).get("ticket") == notice.get("ticket")
                            for c in data["cases"].values()), "未找到原技术交接的恢复记录")
    if any(other["issue"] == case["issue"] and other is not case and (
            other["at"] > case["at"] or other.get("resume_intent", {}).get("restart")
            or (not operator and other["fingerprint"] == case["fingerprint"]
                and other.get("report", {}).get("action") == "needs_human")) for other in data["cases"].values()):
        return None
    claim = obj(item["metadata"]["mtw_native_claim"])
    workers = pool(state)
    original = workers[resume["agent"]]
    runs = api("issue", "runs", item["id"])
    if not runs or any(r["runtime_id"] != original["runtime_id"] for r in runs if r["id"] == resume["run"]):
        return None
    restart = None
    history = None
    now = datetime.now(timezone.utc)
    releases = _live_releases(state, api, claim)
    version = releases[resume["agent"]]
    require(len(set(releases.values())) == 1, "QA 和 Dispatch 的部署版本不一致")
    reason_code = qa_paths.portable_reason(item)
    if fresh_on or (not operator and reason_code and _cause(case) != "qa-summary-sync-cover-timeout"):
        if operator and not reviewed and (len(runs) != qa_paths.RESUME_LIMIT or not qa_paths.portable_save(item)):
            return None
        if not _restart_ready(item, resume, runs, operator=operator):
            return None
        if any(r["runtime_id"] != original["runtime_id"] for r in runs):
            return None
        from project_rsi_qa import check_service, reviewed_history
        if reviewed:
            history = reviewed_history(api, binding, item, resume, runs)
        if reviewed or direct:
            rules = qa_paths.worker_binding(state.get("repo_dir"), item, claim)
            target_spec = qa_paths.session_target(item, binding["scope"], rules)
            require(target_spec and target_spec[1] and target_spec[2] == target_spec[1]["requires"]
                    and claim.get("control_issue") == state["control_issue"]
                    and case["packet"]["revision"] <= item["revision"], "QA 验收范围已变化")
            if not reviewed:
                require(case["packet"]["revision"] == item["revision"] or case.get("resume_intent"), "QA 工单已变化")
        require(binding.get("release") == version, "RSI 与派单节点尚未完成同步")
        runtimes = {r["id"]: r for r in api("runtime", "list")}
        for aid, worker in workers.items():
            if (worker["role"] != "qa" or aid == resume["agent"] or fresh_on and aid != fresh_on):
                continue
            runtime = runtimes.get(worker["runtime_id"], {})
            daemon = runtime.get("daemon_id")
            agent = api("agent", "get", aid)
            if (not daemon or daemon == resume["daemon"] or worker_release(agent) != version
                    or not recovery_worker(state, api, agent, worker, startup=True, item=item, qa_retest=True)):
                continue
            proof = None
            if not reviewed and reason_code == "save_read" and qa_paths.read_marker(item)["id"] != "soul-host":
                proof = healthy_save(state, api, worker, now)
            if not proof and binding.get("daemon") == daemon:
                authorize()
                require(not control(state, api, datetime.now(timezone.utc), drain_ids=[item["id"]])[1]
                        and not dispatch_state(state, api, datetime.now(timezone.utc))[0], "调度暂停")
                proof = check_service(home, state, binding, worker, agent, daemon, version, reason_code)
            if proof:
                restart = dict(agent=aid, daemon=daemon, proof=proof)
                break
        if not restart:
            return None
        reason = "原节点多轮读取失败，无状态需迁移，在已验证读取服务的独立节点从头实测"
    else:
        if case["report"]["action"] not in ("wait", "diagnosed"):
            return None
        if not operator:
            reads = obj(item["metadata"].get("mtw_qa_reads"))
            if (reads.get("ticket") != resume["ticket"] or reads.get("run") != resume["run"]
                    or not reads.get("release") or reads["release"] == version
                    or item["metadata"].get("mtw_qa_retry_reason") != resume["ticket"] + ":story_load"
                    or _cause(case) != "qa-summary-sync-cover-timeout"
                    or not reads.get("counts", {}).get("summary_failed") or reads["counts"].get("summary_ok")):
                return None
        proof = _shared_patch(home, data, case, version, operator=operator)
        if not proof or any(c["issue"] == item["id"] and c.get("resume_intent", {}).get("proof") == proof
                            and c is not case for c in data["cases"].values()):
            return None
        reason = "同源修复已在 QA 和 Dispatch 生效，原机原账号复验"
    intent = case.get("resume_intent") or dict(status=item["status"], owner=item.get("assignee_id"),
                                               at=now.isoformat(), original_run=resume["run"], ticket=resume["ticket"],
                                               description=digest(item["description"]), restart=restart, proof=proof,
                                               version=version, operator=operator, history=history,
                                               existing_story=reviewed_existing_story, source_evidence=source_evidence(item))
    require(intent["restart"] == restart and intent["proof"] == proof and intent["version"] == version
            and intent["operator"] == operator and intent.get("history") == history
            and intent.get("existing_story", False) == reviewed_existing_story
            and intent.get("source_evidence", source_evidence(item)) == source_evidence(item), "复验依据已变化")

    def probe():
        with multica_api.uncached_reads():
            authorize()
            stamp = datetime.now(timezone.utc)
            meta, hold = control(state, api, stamp, drain_ids=[item["id"]])
            require(not hold and not dispatch_state(state, api, stamp)[0], hold or "调度暂停")
            current = api("issue", "get", item["id"])
            if reviewed:
                require(reviewed_history(api, binding, current, resume, api("issue", "runs", item["id"])) == history,
                        "QA 历史证据变化")
            elif direct:
                from general_quality import time_of
                earliest_created = min(runs, key=lambda r: time_of(r["created_at"]))["created_at"]
                comments = api("issue", "comment", "list", item["id"], "--since", earliest_created)
                require(isinstance(comments, list) and all(row.get("author_type") == "agent"
                        and row.get("author_id") in {resume["agent"], binding["dispatcher"], binding["agent"]}
                        for row in comments), "验收期间收到其他反馈")
            require(current["metadata"] == item["metadata"] and labels(current) == labels(item)
                    and current["description"] == item["description"] and _live_releases(state, api, claim) == releases,
                    "复验前工单、执行节点或版本变化")
            target = restart or resume
            agent = api("agent", "get", target["agent"])
            worker = workers[target["agent"]]
            live = next(r for r in api("runtime", "list") if r["id"] == worker["runtime_id"])
            require(live.get("daemon_id") == target["daemon"] and worker_release(agent) == version
                    and BOT_PAUSE_PREFIX + target["agent"] not in meta
                    and (obj(meta.get("mtw_cooldown." + target["agent"])).get("until") or 0) <= stamp.timestamp()
                    and recovery_worker(state, api, agent, worker, startup=True, item=current, qa_retest=True),
                    "目标节点状态、归属或版本变化")
            plan = general_control.unblock_plan(state, api, current, state["embedded"]["dispatcher_agent"], None, rsi=True)
            return dict(plan, proof=reason)

    plan = probe()
    if apply:
        case["resume_intent"] = intent
        save(home / JOURNAL, data)
        reopen(state, api, plan, probe)
        case.update(resumed=True, resumed_at=now.isoformat())
        if direct:
            case.update(status="diagnosed", application="fresh_retest")
        if not reviewed:
            case["applied_at"] = now.isoformat()
        save(home / JOURNAL, data)
    return dict(issue=item["identifier"], version=version, restart=bool(restart), reason=reason, applied=apply)


FAILURES = (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError, subprocess.SubprocessError)


def try_read_restart(home, state, binding, data, key, body, api, authorize, now):
    """Avoid a model round when all attempts already attest to the same, unstarted read failure."""
    facts = body["facts"]
    if (obj(facts.get(rsi_queue.PENDING)).get("reason") != "qa_resume_exhausted"
            or not obj(facts.get(qa_paths.RESUME_KEY)).get("read_only")
            or obj(facts.get("mtw_qa_reads")).get("safe") is not True or key in data["cases"]):
        return False
    case = dict(issue=body["issue"], identifier=body["identifier"], fingerprint=body["fingerprint"],
                at=int(now.timestamp()), status="qa_restarting", packet=body, automatic_retest=True)
    data["cases"][key] = case
    try:
        if recover(home, state, binding, data, key, api, authorize):
            return True
    except FAILURES as exc:
        case["resume_error"] = type(exc).__name__
    if case.get("resume_intent"):
        # A write may already have landed. Continue the same intent on the next scheduled pass.
        save(home / JOURNAL, data)
        return True
    del data["cases"][key]
    return False


def follow_retries(home, state, binding, data, api, authorize, batch):
    """Only unpromoted, technical RSI stops qualify. Never consume an operator decision here."""
    for key, case in reversed(list(data["cases"].items())):
        facts = case.get("packet", {}).get("facts", {})
        direct = case.get("status") == "qa_restarting" and case.get("automatic_retest") and case.get("resume_intent")
        if (not direct and (case.get("status") != "diagnosed" or case.get("application") != "diagnosis_recorded"
                            or case.get("report", {}).get("action") not in ("wait", "diagnosed"))
                or case.get("resumed")
                or case.get("outcome", {}).get("status") in ("advanced", "closed", "reblocked")
                or obj(facts.get(rsi_queue.PENDING)).get("reason") != "qa_resume_exhausted"
                or batch is not None and case["issue"] not in batch):
            continue
        try:
            if recover(home, state, binding, data, key, api, authorize):
                case.pop("resume_error", None)
                break
        except FAILURES as exc:
            case["resume_error"] = type(exc).__name__


def main():
    """Operator review for already-promoted legacy tickets, with explicit run and destination."""
    import argparse
    import sys
    from installation_lock import installation_lock
    from native import native_state
    from password_gate import require_update_authorization
    from project_rsi_runtime import BINDING, check_grant
    from project_rsi_setup import rule_info
    from workflow_admin import check_project

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--issue", required=True)
    parser.add_argument("--run", required=True)
    parser.add_argument("--fresh-on")
    confirmation = parser.add_mutually_exclusive_group()
    confirmation.add_argument("--confirmed-no-writes", action="store_true")
    confirmation.add_argument("--reviewed-existing-story", action="store_true",
                              help="仅旧版中文基准稿。已复核早期准备记录及最近三轮只读实测，无待迁移进度")
    parser.add_argument("--review-history", action="store_true",
                        help="复核已审阅的同节点完整历史，仍须另机实时读取实测和原 Run 明示确认")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if (bool(args.fresh_on) != (args.confirmed_no_writes or args.reviewed_existing_story)
            or (args.review_history and not args.fresh_on) or (args.reviewed_existing_story and not args.review_history)):
        parser.error("换机须指定目标和复核依据，中文基准稿准备记录须同时复核全部历史")
    home = args.state_dir.resolve()
    state = native_state(home)
    api = multica_api.cli
    multica_api.check_scope(state)
    binding = multica_api.load(home / BINDING)

    def authorize():
        require(multica_api.load(home / BINDING) == binding, "RSI 绑定已变化")
        check_project(api, state, state, state["owner"])
        check_grant(state, binding, api)
        require(rule_info(binding, api)[0]["status"] == "active", "RSI 已暂停")

    if args.apply:
        require_update_authorization(home, interactive=sys.stdin.isatty(), purpose="project-rsi",
                                     expected_actor=state["owner"])
    with installation_lock(home / "project-rsi", "QA recovery"):
        authorize()
        data = journal(home, state)
        matches = [k for k, c in data["cases"].items() if c["identifier"] == args.issue
                   and obj(c.get("packet", {}).get("facts", {}).get("mtw_native_claim")).get("run_id") == args.run]
        require(matches, "没有匹配的诊断记录")
        key = max(matches, key=lambda k: data["cases"][k]["at"])
        result = recover(home, state, binding, data, key, api, authorize, operator_run=args.run,
                         fresh_on=args.fresh_on, review_history=args.review_history,
                         reviewed_existing_story=args.reviewed_existing_story, apply=args.apply)
        require(result, "未确认已部署的同源修复或可安全换机的完整证据")
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
