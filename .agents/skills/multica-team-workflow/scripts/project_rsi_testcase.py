"""Return a reviewed, unpublished test-only candidate to Testcasebot for rework."""
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess

import general_control
import rsi_queue
from general_quality import labels, time_of
from issue_workspace import validate_record, workspace_policy
from multica_api import uncached_reads
from native_contract import (BOT_PAUSE_PREFIX, POLICY, RUN_TERMINAL, TESTCASE_LABEL,
                             parse_candidate, parse_ticket, transition)
from playwright_agents import TEST_MANIFEST_PATH, publication_paths
from project_rsi import (HUMAN, SENSITIVE, control, dispatch_state, obj, pool, require, scoped)
from project_rsi_worktrees import git
from setup_workflow import repository_id
from worker_context import preview

STAGE = "mtw:verify:stage-1"
PROTECTED = (SENSITIVE - {"mtw_candidate"}) | {
    "mtw_tested", "mtw_qa_action", "mtw_pending_manual_merge", "mtw_native_wait",
    "mtw_native_deploy_wait", "mtw_rsi_project_repair", "mtw_qa_repair",
}


def validate_evidence(proof):
    require(isinstance(proof, dict) and set(proof) == {"path", "line", "code", "failure"}
            and type(proof["line"]) is int and 0 < proof["line"] <= 100000
            and all(isinstance(proof[k], str) and 5 <= len(proof[k]) <= 500
                    and preview(proof[k], 500) == proof[k] for k in ("path", "code", "failure"))
            and proof["path"] != TEST_MANIFEST_PATH and "\n" not in proof["code"]
            and re.search(r"playwright|pytest|vitest|jest|cypress|go test|cargo test|junit", proof["failure"], re.I)
            and re.search(r"失败|超时|断言未通过|failed|timed? ?out|assertionerror", proof["failure"], re.I),
            "测试返工需要验收失败原文和候选测试文件、行号、代码")


def check_tree(state, binding, item, cand, proof):
    """Read the registered index only. No checkout, test execution, staging or Git publication."""
    m = item["metadata"]
    grant = state["test_git_authorization"]
    require(grant["publish"] == "allow", "未启用原测试队列")
    scope = grant.get("scope") or {}
    files = obj(m.get("mtw_candidate_files"))
    record = obj(m.get("mtw_issue_workspace"))
    repo = Path(state["repo_dir"]).resolve()
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    path = validate_record(record, workspace_policy(repo, state, common), item["id"],
                           binding["daemon"], identifier=item["identifier"])
    require(path.resolve() == path and record["state"] == "ready" and record["base_sha"] == cand["base"]
            and repository_id(path) == state["repository"]
            and Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() == Path(common).resolve()
            and git(path, "branch", "--show-current") == record["branch"]
            and git(path, "cat-file", "-t", cand["tree"]) == "tree"
            and not git(path, "diff", "--cached", "--name-only", "--no-ext-diff", cand["tree"], "--")
            and not git(path, "diff", "--name-only", "--no-ext-diff", "--")
            and not git(path, "ls-files", "--others", "--exclude-standard"), "原工作树与审查候选不一致")
    paths = publication_paths(path, cand["base"], committed=False,
                              playwright_root=scope.get("playwright_root") or grant.get("playwright_root") or "",
                              playwright_test_dir=scope.get("playwright_test_dir") or grant.get("playwright_test_dir"))
    require(files.get("candidate") == cand["raw"] and sorted(paths) == sorted(files["files"])
            and proof["path"] in paths, "测试变更范围与审查记录不符")
    # Only read from the verified tree after validating the actual Git path.
    blob = cand["tree"] + ":" + proof["path"]
    require(int(git(path, "cat-file", "-s", blob)) <= 2_000_000, "测试文件过大")
    lines = subprocess.check_output(["git", "--no-replace-objects", "-C", str(path), "cat-file", "blob", blob],
                                    stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30).decode("utf8").splitlines()
    require(proof["line"] <= len(lines) and lines[proof["line"] - 1].strip() == proof["code"].strip(),
            "测试失败定位与候选文件不一致")


def candidate(state, item):
    names, m = labels(item), item["metadata"]
    claim = obj(m.get("mtw_native_claim"))
    cand = parse_candidate(m.get("mtw_candidate"))
    require(scoped(item, state) and item["status"] in ("in_review", "blocked") and rsi_queue.held(item)
            and not (HUMAN in names and rsi_queue.PENDING in m)
            and {n for n in names if n.startswith("mtw:type:")} == {TESTCASE_LABEL}
            and names.intersection(POLICY["stage_roles"]) == {STAGE} and "mtw:regression" not in names
            and not PROTECTED.intersection(m) and m.get("mtw_result") == str(m.get("mtw_ticket")) + ":human"
            and claim.get("state") == "assigned" and claim.get("stage") == STAGE and claim.get("role") == "verify"
            and cand and cand["head"] == cand["base"] and cand["merge"] == cand["remote"] == "-"
            and m.get("mtw_reviewed") == m.get("mtw_review_input") == claim.get("input")
            and str(claim["input"]).endswith(":" + cand["raw"]), "非一阶段已审查且未交付的测试单")
    workers = pool(state)
    for raw, role in ((cand["dev_ticket"], "testcase"), (claim["input"].split(":")[0], "review")):
        ticket = parse_ticket(raw)
        require(ticket and ticket["role"] == role and workers[ticket["agent"]]["role"] == role,
                "候选或审查节点不属于原队列")
    return cand


def verify_handoff(state, api, item, run_id, proof):
    runs = api("issue", "runs", item["id"])
    require(runs and all(r["status"] in RUN_TERMINAL and r["issue_id"] == item["id"]
                         and r["workspace_id"] == state["workspace"] for r in runs), "仍有活动执行或运行来源不符")
    run = max(runs, key=lambda r: time_of(r["created_at"]))
    claim = obj(item["metadata"]["mtw_native_claim"])
    output = (run.get("result") or {}).get("output")
    worker = pool(state)[claim["agent"]]
    require(worker["role"] == "verify" and worker["runtime_id"] == run["runtime_id"]
            and run["id"] == run_id == claim["run_id"] and run["agent_id"] == claim["agent"]
            and run["status"] == "completed" and run.get("completed_at")
            and isinstance(output, str) and proof["failure"] in output
            and not re.search(r"需要(?:人工)?(?:授权|审批|决策|凭据)|产品缺陷|权限不足|安全审批|approval required", output, re.I),
            "原验收记录不支持测试返工")
    links = api("issue", "pull-requests", item["id"])
    require(links["pull_requests"] == [] and not links.get("auto_complete", {}).get("pull_request_ids"),
            "原单已关联 PR")
    comments = api("issue", "comment", "list", item["id"], "--since", run.get("started_at") or run["created_at"])
    require(isinstance(comments, list) and all(c.get("author_type") == "agent" for c in comments),
            "验收期间已有人工接手")


def handoff(state, binding, api, item, case, now, authorize, persist):
    """Keep the original dispatch hold through all writes and spend one normal rejection."""
    from project_rsi_cases import fingerprint
    iid, proof = item["id"], case["report"]["rework"]
    validate_evidence(proof)
    cand = candidate(state, item)
    original = obj(case["packet"]["facts"]["mtw_native_claim"])
    require(original == obj(item["metadata"]["mtw_native_claim"]) and fingerprint(item) == case["fingerprint"]
            and item["revision"] == case["packet"]["revision"] and not case.get("resume_intent"),
            "原验收交接发生变化")
    ids = {lab["name"]: lab["id"] for lab in item["labels"]}
    attempts = [n for n in ids if n.startswith("mtw:attempt:")]
    require(len(attempts) == 1 and re.fullmatch(r"mtw:attempt:\d+", attempts[0]), "失败次数不明确")
    rule = transition("verify", "reject", int(attempts[0].split(":")[-1]), stage=STAGE)
    require(rule["action"] == "handoff" and rule["status"] == "todo" and not rule["stage"], "已达到失败上限")
    next_label = f"mtw:attempt:{rule['attempts']}"
    new_id, = [lab["id"] for lab in api("label", "list") if lab["name"] == next_label
               and lab.get("resource_type", "issue") == "issue"]
    dispatcher = state["embedded"]["dispatcher_agent"]
    agent = parse_ticket(cand["dev_ticket"])["agent"]
    status, owner = item["status"], item.get("assignee_id")

    def probe(*, full=False):
        with uncached_reads():
            authorize()
            stamp = datetime.now(timezone.utc)
            meta, hold = control(state, api, stamp, drain_ids=[iid])
            require(not hold and not dispatch_state(state, api, stamp)[0]
                    and all(BOT_PAUSE_PREFIX + a not in meta for a in (agent, original["agent"])),
                    "项目或节点暂停")
            fresh = api("issue", "get", iid)
            require(scoped(fresh, state) and fresh["status"] == status and fresh.get("assignee_id") == owner
                    and not fresh.get("blocked_count") and not fresh.get("duplicate_of")
                    and fresh["metadata"] == item["metadata"]
                    and all(fresh.get(k) == item.get(k) for k in ("title", "description", "creator_id", "creator_type"))
                    and {lab["name"]: lab["id"] for lab in fresh["labels"]} == ids, "测试返工期间交接发生变化")
            verify_handoff(state, api, fresh, original["run_id"], proof)
            if full:
                check_tree(state, binding, fresh, cand, proof)
            return fresh

    with uncached_reads():
        plan = general_control.unblock_plan(state, api, probe(full=True), dispatcher, None, rsi=True)
    require(plan["run"] == original["run_id"] and plan["stage"] == STAGE and plan["lane"] == "verify"
            and plan["revision"] == item["revision"], "原单解阻条件变化")
    case["resume_intent"] = dict(at=now.isoformat(), original_run=plan["run"], tree=cand["tree"])
    persist()
    # The next probe also verifies the preceding write. On ambiguity leave the flag in place.
    require(probe()["revision"] == item["revision"], "返工前原单版本变化")
    api("issue", "status", iid, "todo", "--no-start")
    status = "todo"
    if owner:
        probe()
        api("issue", "assign", iid, "--unassign")
        owner = None
    probe()
    api("issue", "label", "add", iid, new_id)
    ids[next_label] = new_id
    for name in (attempts[0], STAGE):
        probe()
        api("issue", "label", "remove", iid, ids.pop(name))
    probe(full=True)
    expected = dict(item["metadata"])
    if plan.get("rsi_pending"):
        api("issue", "metadata", "delete", iid, "--key", rsi_queue.PENDING)
        del expected[rsi_queue.PENDING]
    else:
        api("issue", "label", "remove", iid, ids.pop(HUMAN))
    with uncached_reads():
        final = api("issue", "get", iid)
    require(scoped(final, state) and final["status"] == "todo" and not final.get("assignee_id")
            and labels(final) == set(ids) and final["metadata"] == expected, "测试返工队列未确认")
    case.update(status="applied", application="testcase_requeued", resumed=True, applied_at=now.isoformat())
    persist()
