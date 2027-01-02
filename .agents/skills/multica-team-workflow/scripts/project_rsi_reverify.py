"""Resume a repaired, unassigned stage-one Verify ticket. Never accept or modify its candidate."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess

import general_control
from general_quality import labels
from issue_workspace import same_workspace_path, workspace_names
import member_sync
import multica_api
from native_contract import BOT_PAUSE_PREFIX, parse_candidate, parse_ticket, scope_digest, stage_one_environment_stop
import project_rsi as rsi
import project_rsi_cases as cases
import project_rsi_push as publication
import project_rsi_worktrees as work
import rsi_queue
from runtime_bundle import _release_files, _version
from setup_workflow import matches_scope
from worker_context import preview

STAGE = "mtw:verify:stage-1"
ERRORS = (RuntimeError, OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)
PROTECTED = rsi_queue.PROTECTED | {
    "mtw_human_action",
    "mtw_qa_action",
    "mtw_delivery",
    "mtw_tested",
    "mtw_ci_origin",
    "mtw_intake_requests",
    "mtw_intake_receipt",
    "mtw_native_wait",
    "mtw_native_deploy_wait",
    "mtw_delivery_predecessor",
    "mtw_delivery_resumed",
}


def candidate(case):
    claim = rsi.obj(case.get("packet", {}).get("facts", {}).get("mtw_native_claim"))
    return (
        case.get("status") == "applied"
        and case.get("application") == "deployed"
        and case.get("applied_at")
        and case.get("analysis_run")
        and not case.get("resumed")
        and not case.get("report_rejected")
        and case.get("report", {}).get("action") == "patch"
        and claim.get("role") == "verify"
        and claim.get("stage") == STAGE
        and case.get("push", {}).get("status") == "ci_passed"
    )


def _retry_or_no_report(ticket, result):
    if result is None or result == ticket + ":retry":
        return True
    # Dispatch retains the last report across assignments, including failed startups.
    owner, _, outcome = result.partition(":") if isinstance(result, str) else ("", "", "")
    prior = parse_ticket(owner)
    return bool(prior and outcome and ":" not in outcome and prior["since"] < parse_ticket(ticket)["since"])


def matches(item, case, state):
    """Only the original, unchanged technical stop. An explicit human hold never qualifies."""
    meta = item.get("metadata") or {}
    claim = rsi.obj(meta.get("mtw_native_claim"))
    ticket = meta.get("mtw_ticket")
    entry = rsi_queue.pending(item)
    packet = case["packet"]
    facts = packet["facts"]
    # A classified environment failure may be retested only after the same
    # deployed patch proof as an unclassified technical stop. Consent stays held.
    protected = PROTECTED.intersection(meta)
    if protected == {"mtw_human_action"} and stage_one_environment_stop(meta, claim):
        protected = set()
    is_infra_exhausted = (
        bool(entry)
        and entry.get("reason") == f"infrastructure_retry_exhausted:{claim.get('run_id')}"
        and _retry_or_no_report(ticket, meta.get("mtw_result"))
    )
    if (
        not entry
        or (entry.get("reason") != "worker_reported_human:verify" and not is_infra_exhausted)
        or not candidate(case)
        or not rsi.scoped(item, state)
        or item["id"] != case["issue"]
        or item["status"] != "in_review"
        or item.get("assignee_id")
        or item.get("blocked_count")
        or item.get("duplicate_of")
        or not labels(item) & {"mtw:type:bug", "mtw:type:feature", "mtw:type:optimization", "mtw:type:testcase", "mtw:type:catalog"}
        or labels(item) & {rsi.HUMAN, "mtw:regression"}
        or protected
        or not ticket
        or (not is_infra_exhausted and meta.get("mtw_result") != ticket + ":human")
        or type(packet.get("revision")) is not int
        or packet["revision"] != item.get("revision")
        or cases.fingerprint(item) != case["fingerprint"]
        or claim != rsi.obj(facts.get("mtw_native_claim"))
        or any(
            meta.get(k) != facts.get(k)
            for k in ("mtw_ticket", "mtw_result", "mtw_consumed", "mtw_issue_workspace", "mtw_human_action",
                      rsi_queue.PENDING)
        )
    ):
        return False
    if packet.get("description_digest"):
        if packet["description_digest"] != cases.digest(item.get("description") or ""):
            return False
    elif packet.get("description") != preview(item.get("description"), 3000):
        return False
    checked = parse_candidate(meta.get("mtw_candidate"))
    reviewed = meta.get("mtw_reviewed") or ""
    reviewer, _, value = reviewed.partition(":")
    preflight = rsi.obj(meta.get("mtw_native_preflight"))
    ws = rsi.obj(meta.get("mtw_issue_workspace"))
    kinds = labels(item)
    is_catalog = "mtw:type:catalog" in kinds
    producer_role = "scan" if is_catalog else "testcase" if "mtw:type:testcase" in kinds else "dev"
    reviewer_ok = ((parse_ticket(reviewer) or {}).get("role") == "review"
                   or (is_catalog and reviewer == "skip-review"))
    preflight_ok = (
        is_infra_exhausted and "mtw_native_preflight" not in meta
    ) or (
        preflight.get("ticket") == ticket
        and preflight.get("agent") == claim["agent"]
        and preflight.get("status") == "ready"
        and not preflight.get("reasons")
    )
    return bool(
        checked
        and checked["remote"] == "-"
        and value == checked["raw"]
        and (parse_ticket(checked["dev_ticket"]) or {}).get("role") == producer_role
        and reviewer_ok
        and reviewed == meta.get("mtw_review_input")
        and reviewed == claim.get("input")
        and meta.get("mtw_next") == f"{checked['dev_ticket'] if reviewer == 'skip-review' else reviewer}|{STAGE}|{reviewed}"
        and preflight_ok
        and ws.get("state") == "ready"
        and ws.get("scope") == scope_digest(state)
        and ws.get("issue") == item["id"]
        and ws.get("version") == 1
    )


def verified_main(home, binding, api=None):
    """Prove that the entire installed runtime is the green main, including on mixed-EOL hosts."""
    repo = work.primary(binding["source"])
    head = publication.remote_head(repo)
    rsi.require(head == work.git(repo, "rev-parse", "main"), "工作流主线尚未同步")
    ci = publication.read_ci(head)
    rsi.require(ci and ci["status"] == "completed" and ci["conclusion"] == "success", "工作流 CI 未通过")
    # A signed RSI publisher can deploy a new worker bundle before the next
    # controller upgrade. Always prove the version actually running on Dispatch.
    release = rsi.worker_release(api("agent", "get", binding["dispatcher"])) if api else binding["release"]
    rsi.require(isinstance(release, str) and re.fullmatch("[a-f0-9]{24}", release), "缺少调度运行版本")
    root = home / "releases" / release
    rsi.require(root.resolve() == root and _version(_release_files(root)) == release, "运行包内容不符")
    member_sync.published_files(root, repo, head, release)
    return repo, head, release


def repair_proof(home, binding, key, case, deployed):
    """The repair must be published and its original regression tests still run on the current green main."""
    publication.authorized(binding, case)
    repo, head, release = deployed
    push = case["push"]
    commit = push["commit"]
    path = cases.case_dir(home, key) / "patch-receipt.json"
    rsi.require(path.is_file() and path.resolve() == path and path.stat().st_size < 1024 * 1024, "缺少修复回执")
    receipt = json.loads(path.read_bytes())
    rsi.require(
        receipt.get("status") == "deployed"
        and receipt.get("pending") == []
        and commit == push.get("pushed") == receipt.get("git_commit")
        and push.get("run_id")
        and push.get("run_attempt")
        and case.get("verified_release")
        and receipt.get("release") == receipt.get("verified_release") == case["verified_release"]
        and receipt.get("files") == case["push_files"]
        and set(case["push_files"]) == set(case["push_contents"])
        and re.fullmatch("[0-9a-f]{40}", commit)
        and work.git(repo, "merge-base", commit, head) == commit,
        "修复发布记录与当前提交不符",
    )
    tests = {k: v for k, v in case["push_contents"].items() if k.startswith("tests/")}
    rsi.require(
        tests and any(k.startswith(("scripts/", "templates/")) for k in case["push_contents"]),
        "修复缺少运行文件或回归测试",
    )
    for rel, expected in tests.items():
        rsi.require(re.fullmatch(r"tests/test_rsi_[a-z0-9_]+\.(?:py|mjs)", rel), "未登记回归测试")
        name = (work.SKILL / rel).as_posix()
        for sha in {commit, head}:
            data = subprocess.check_output(
                ["git", "--no-replace-objects", "-C", str(repo), "cat-file", "blob", f"{sha}:{name}"],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            rsi.require(hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest() == expected, "回归用例已变化")
    return dict(commit=head, repair=commit, release=release)


def _original_run_matches(item, claim, runs, runtime_id):
    if not runs:
        return False
    last = runs[0]
    pending = rsi_queue.pending(item)
    failed_infra = (
        last["status"] == "failed"
        and pending
        and pending["reason"] == "infrastructure_retry_exhausted:" + claim["run_id"]
        and item["metadata"].get("mtw_native_retry_run") == claim["run_id"]
    )
    return bool(
        last["id"] == claim["run_id"] and last.get("agent_id") == claim["agent"]
        and last.get("runtime_id") == runtime_id and last.get("completed_at")
        and (last["status"] == "completed" or failed_infra)
        and {r["id"] for r in runs[1:]} == set(claim["prior_run_ids"])
        and all(r["status"] in rsi.RUN_TERMINAL for r in runs)
    )


def check_live(home, state, api, item, proof):
    """Recheck live machine, source, active-task history and post-diagnosis intervention evidence."""
    from native_dispatch import parse_issue_workspace_marker

    claim = rsi.obj(item["metadata"]["mtw_native_claim"])
    aid = claim["agent"]
    worker = rsi.pool(state)[aid]
    dispatch = state["embedded"]["dispatcher_agent"]
    agent = api("agent", "get", aid)
    coordinator = api("agent", "get", dispatch)
    (runtime,) = [rt for rt in api("runtime", "list") if rt["id"] == worker["runtime_id"]]
    rsi.require(
        worker["role"] == "verify"
        and agent["id"] == aid
        and agent["name"] == worker["name"]
        and agent["runtime_id"] == runtime["id"]
        and runtime["status"] == "online"
        and runtime["owner_id"] == agent["owner_id"]
        and coordinator["owner_id"] == state["owner"]
        and coordinator["id"] == dispatch
        and matches_scope(state, agent, "verify")
        and all(
            not n.get("archived_at")
            and n["workspace_id"] == state["workspace"]
            and rsi.worker_release(n) == proof["release"]
            for n in (agent, coordinator)
        ),
        "原节点或调度器尚未更新",
    )
    if agent["owner_id"] != state["owner"]:
        receipt = multica_api.load(home / "member-sync" / (hashlib.sha256(aid.encode()).hexdigest() + ".json"))
        rsi.require(
            receipt.get("release") == proof["release"]
            and receipt.get("commit") == proof["commit"]
            and receipt.get("instructions") == member_sync.digest(agent["instructions"])
            and receipt.get("skill") in member_sync.attachments(aid),
            "成员运行包回执不符",
        )
    ws = rsi.obj(item["metadata"]["mtw_issue_workspace"])
    policy = parse_issue_workspace_marker(agent["instructions"].splitlines())
    leaf = workspace_names(item, ws)["directory"]
    root = (
        PureWindowsPath(policy["root"]) if PureWindowsPath(policy["root"]).drive else PurePosixPath(policy["root"])
    )
    rsi.require(
        root.is_absolute()
        and ".." not in root.parts
        and policy["scope"] == scope_digest(state)
        and runtime.get("daemon_id")
        and ws["daemon_id"] == runtime["daemon_id"]
        and same_workspace_path(str(root / leaf), ws["path"])
        and same_workspace_path(policy["common_dir"], ws["common_dir"]),
        "工作树归属已变化",
    )
    runs = rsi._read_runs(api, state, item["id"])
    rsi.require(_original_run_matches(item, claim, runs, worker["runtime_id"]), "原单执行记录已变化")
    links = api("issue", "pull-requests", item["id"])
    rsi.require(
        links.get("pull_requests") == [] and not links.get("auto_complete", {}).get("pull_request_ids"),
        "原单已关联 PR",
    )


def resume(home, state, binding, api, data, key, deployed, authorize, *, apply):
    case = data["cases"][key]
    proof = repair_proof(home, binding, key, case, deployed)
    iid = case["issue"]
    original = api("issue", "get", iid)
    rsi.require(matches(original, case, state), "工单或修复证据变化")
    claim = rsi.obj(original["metadata"]["mtw_native_claim"])
    rsi.require(
        not any(
            other["issue"] == iid
            and other is not case
            and (
                other["at"] > case["at"]
                or (
                    other.get("fingerprint") == case["fingerprint"]
                    and other.get("report", {}).get("action") == "needs_human"
                )
            )
            for other in data["cases"].values()
        ),
        "存在新案例或待决事项",
    )

    def probe():
        with multica_api.uncached_reads():
            authorize()
            if deployed:
                repo, head, _ = deployed
                rsi.require(
                    work.git(repo, "rev-parse", "main") == head == publication.remote_head(repo), "复验期间主线变化"
                )
            now = datetime.now(timezone.utc)
            meta, hold = rsi.control(state, api, now, drain_ids=[iid])
            rsi.require(
                not hold
                and BOT_PAUSE_PREFIX + claim["agent"] not in meta
                and not rsi.dispatch_state(state, api, now)[0],
                "调度或节点已暂停",
            )
            check_live(home, state, api, original, proof)
            comments = api(
                "issue",
                "comment",
                "list",
                iid,
                "--since",
                datetime.fromtimestamp(case["at"], timezone.utc).isoformat(),
            )
            rsi.require(
                isinstance(comments, list) and all(c.get("author_type") == "agent" for c in comments),
                "诊断后收到人工反馈",
            )
            fresh = api("issue", "get", iid)
            rsi.require(
                matches(fresh, case, state)
                and fresh["metadata"] == original["metadata"]
                and labels(fresh) == labels(original),
                "复验前工单已变化",
            )
            plan = general_control.unblock_plan(
                state, api, fresh, state["embedded"]["dispatcher_agent"], None, rsi=True
            )
            rsi.require(
                plan.get("rsi_pending") == original["metadata"][rsi_queue.PENDING]
                and plan["run"] == claim["run_id"]
                and plan["stage"] == STAGE,
                "原票据已变化",
            )
            return dict(plan, proof=proof)

    plan = probe()
    if not apply:
        return plan
    if not case.get("resume_intent"):
        case["resume_intent"] = dict(
            at=datetime.now(timezone.utc).isoformat(),
            original_run=plan["run"],
            status=plan["status"],
            owner=None,
            reverify=proof,
        )
        cases.save(home / cases.JOURNAL, data)
    intent = case["resume_intent"]
    rsi.require(intent.get("original_run") == plan["run"] and intent.get("reverify") == proof, "恢复记录冲突")
    rsi.reopen(state, api, plan, probe)
    case["resumed"] = True
    cases.save(home / cases.JOURNAL, data)
    return plan


def follow(home, state, binding, data, api, report, authorize, batch):
    """Bound the work to observed technical holds, including deployments from earlier passes."""
    if report.get("hold") or not publication.enabled(binding):
        return
    targets = {
        row["issue"]
        for row in report.get("issues", [])
        if row.get("cause") in ("worker_reported_human", "infrastructure_retry_exhausted")
    }
    if not targets:
        return
    active = {}
    for k, c in data["cases"].items():
        if c.get("identifier") not in targets or (batch is not None and c["issue"] not in batch):
            continue
        if c["issue"] not in active or c["at"] > active[c["issue"]][1]["at"]:
            active[c["issue"]] = (k, c)
    eligible = [(k, c) for k, c in active.values() if candidate(c)]
    if not eligible:
        return
    deployed = None
    for k, c in sorted(eligible, key=lambda pair: pair[1].get("reverify_checked", 0))[:2]:
        c["reverify_checked"] = int(datetime.now(timezone.utc).timestamp())
        try:
            if not matches(api("issue", "get", c["issue"]), c, state):
                continue
            deployed = deployed or verified_main(home, binding, api)
            resume(home, state, binding, api, data, k, deployed, authorize, apply=True)
            report.setdefault("actions", []).append(dict(kind="reverify", issue=c["identifier"]))
        except ERRORS as error:
            report.setdefault("outcomes", []).append(
                dict(kind="reverify_deferred", issue=c["identifier"], error=type(error).__name__)
            )


def main():
    from installation_lock import installation_lock
    from native import native_state
    from password_gate import require_update_authorization
    from project_rsi_runtime import BINDING, check_grant
    from project_rsi_setup import rule_info
    from workflow_admin import check_project

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--issue", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    home = args.state_dir.resolve()
    state = native_state(home)
    api = multica_api.cli
    multica_api.check_scope(state)
    binding = multica_api.load(home / BINDING)
    check_project(api, state, state, state["owner"])
    if args.apply:
        require_update_authorization(home, interactive=False, purpose="project-rsi", expected_actor=state["owner"])

    def authorize():
        rsi.require(multica_api.load(home / BINDING) == binding and native_state(home) == state, "安装已改变")
        check_grant(state, binding, api)
        rsi.require(rule_info(binding, api)[0]["status"] == "active", "RSI 已暂停")

    with installation_lock(home / "project-rsi", "Verify handoff recovery"):
        authorize()
        data = cases.journal(home, state)
        deployed = verified_main(home, binding, api)
        for ident in dict.fromkeys(args.issue):
            matched = [(k, c) for k, c in data["cases"].items() if c.get("identifier") == ident and candidate(c)]
            rsi.require(matched, "未找到已部署的验收修复")
            key, _ = max(matched, key=lambda pair: pair[1]["at"])
            plan = resume(home, state, binding, api, data, key, deployed, authorize, apply=args.apply)
            print("Requeued" if args.apply else "Verified", plan["identifier"], plan["stage"], flush=True)


if __name__ == "__main__":
    main()
