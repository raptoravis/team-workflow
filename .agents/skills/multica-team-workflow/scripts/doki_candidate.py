"""Bind a reviewed media or portrait stage-one worktree to a disposable Verify frontend."""
import json
import os
from pathlib import Path
import re
import sys

from dispatch_runtime import verify_worker_claim
import doki_local_server as server
from issue_workspace import validate_record, workspace_policy
import multica_api as api
from native_contract import matches_control, parse_candidate, scope_digest
from project_rsi import obj, require, scoped
from project_rsi_worktrees import git
import qa_paths
from setup_workflow import repository_id
from isolated_qa import versions
from verify_recipes import PORTRAIT_ISSUE, portrait_candidate


def candidate(state, binding, item):
    m = item["metadata"]
    cand = parse_candidate(m.get("mtw_candidate"))
    files = obj(m.get("mtw_candidate_files"))
    claim = obj(m.get("mtw_native_claim"))
    require(scoped(item, state) and (state["repository"], state["branch"]) == qa_paths.DOKI
            and claim.get("stage") == "mtw:verify:stage-1" and claim.get("role") == "verify"
            and cand and cand["tree"] and cand["merge"] == cand["remote"] == "-"
            and files.get("candidate") == cand["raw"] and cand["head"] == cand["base"]
            and m.get("mtw_review_input") == m.get("mtw_reviewed") == claim.get("input")
            and str(claim.get("input")).endswith(":" + cand["raw"])
            and not any(k in m for k in ("mtw_pr", "mtw_merged", "mtw_published", "mtw_delivery",
                                         "mtw_merge_request", "mtw_human_action", "mtw_native_handoff")),
            "只接受一阶段已审查的本地媒体候选")
    matches = re.findall(r"私有草稿「(QA · [^」\r\n]{1,80})」（槽位 ([123])，稿件指纹前十位 \x60([a-f0-9]{10})\x60）",
                         item["description"])
    portrait = item["id"] == PORTRAIT_ISSUE
    if portrait:
        require(portrait_candidate(item, cand, files.get("files", [])), "立绘复验候选已变化")
        title, slot, pack = "QA · Escape from Manhattan", 1, None
    else:
        require(len(matches) == 1, "需要唯一的原草稿、槽位和指纹")
        title, slot, pack = matches[0]
    repo = Path(state["repo_dir"]).resolve()
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    record = obj(m.get("mtw_issue_workspace"))
    path = validate_record(record, workspace_policy(repo, state, common), item["id"],
                           binding["daemon"], identifier=item["identifier"])
    require(path.resolve() == path and record["state"] == "ready" and record["base_sha"] == cand["base"]
            and repository_id(path) == state["repository"]
            and Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() == Path(common).resolve()
            and git(path, "branch", "--show-current") == record["branch"]
            and git(path, "rev-parse", "HEAD") == cand["head"]
            and git(path, "cat-file", "-t", cand["tree"]) == "tree"
            and not git(path, "diff", "--cached", "--name-only", cand["tree"], "--")
            and not git(path, "diff", "--name-only", "--")
            and not git(path, "ls-files", "--others", "--exclude-standard"), "工作树与候选不一致")
    changed = git(path, "diff", "--name-only", "--no-renames", cand["base"], cand["tree"], "--").splitlines()
    if portrait:
        require(portrait_candidate(item, cand, changed), "候选立绘文件与原审查不一致")
        return dict(path=str(path), repo=str(repo), sha=cand["base"], tree=cand["tree"],
                    slot=slot, title=title, portrait=PORTRAIT_ISSUE)
    require(sorted(changed) == sorted(files["files"])
            and {"frontend/src/app/ui/playtest-media/route.ts", "frontend/src/lib/playtest-media.ts"} <= set(changed)
            and all(p == "frontend/src/app/ui/playtest-media/route.ts"
                    or p == "frontend/src/lib/playtest-media.ts"
                    or re.fullmatch(r"frontend/(?:src/(?:components|free-roam/ui)|tests/unit)/[\w/-]+(?:\.test)?\.tsx?", p)
                    for p in changed), "变更超出已审查的前端素材范围")
    return dict(path=str(path), repo=str(repo), sha=cand["base"], tree=cand["tree"],
                slot=int(slot), packHash=pack, title=title)


def check_tip(info, tip, paths):
    require(git(info["repo"], "merge-base", info["sha"], tip) == info["sha"]
            and not git(info["repo"], "diff", "--name-only", info["sha"], tip, "--", *paths),
            "候选涉及的文件已发生变化，须重新审查")


def member_state(home):
    """A member has a local worker manifest, not the administrator's RSI binding."""
    files = list(home.glob("local-node-*.json"))
    require(len(files) == 1 and all(p.is_file() and p.resolve() == p for p in [*files, home / "set.json"]),
            "成员安装信息不唯一")
    config, state = api.load(home / "set.json"), api.load(files[0])
    require(config.get("installation_mode") == state.get("installation_mode") == "member"
            and not config.get("provisioning") and (state["repository"], state["branch"]) == qa_paths.DOKI
            and all(config[k] == state[k] for k in ("owner", "workspace", "project", "set_id"))
            and Path(config["repo_dir"]).resolve() == Path(state["repo_dir"]).resolve(), "成员安装不匹配")
    verify = [a["agent_id"] for a in state["agents"] if a["role"] == "Verifybot"]
    require(os.getenv("MULTICA_AGENT_ID") in verify, "不是本机验收节点")
    return dict(state, verify=verify)


def bind_member_control(state, claim, cli):
    # Local worker manifests have no control_issue. The active signed-off
    # assignment carries the dispatcher wake target. Re-read its live identity.
    wake = claim.get("dispatch_wake")
    require(isinstance(wake, dict) and wake.get("lane") == "dev" and wake.get("agent")
            and isinstance(wake.get("control"), str) and wake["control"], "缺少当前调度身份")
    control = cli("issue", "get", wake["control"])
    scope = scope_digest(state)
    meta = control.get("metadata") or {}
    require(matches_control(control, wake["control"], state["project"], scope)
            and control.get("workspace_id") == state["workspace"]
            and meta.get("mtw_native_scope") == scope and meta.get("mtw_dispatcher_id") == wake["agent"],
            "控制单与验收票据不匹配")
    return dict(state, control_issue=wake["control"])


def authorize(iid, run, directory):
    home = server.installed_home(__file__)
    state = server._home_state()
    require(home and not os.getenv("MTW_DOKI_QA_ORIGIN") and not os.getenv("MTW_DOKI_LOCAL_SERVER_DIR"),
            "需要本机受管部署")
    if not state:
        require(iid == PORTRAIT_ISSUE and not (home / "native.json").exists(), "需要有效的管理员安装")
        state = member_state(home)
    api.workspace_id.set(state["workspace"])
    api.profile.set(state.get("profile") or None)
    item, m, claim, _, _ = verify_worker_claim(
        api.cli, iid, roles=("verify",), stage="mtw:verify:stage-1", workspace=state["workspace"],
        project=state["project"], scope=scope_digest(state), forbid_result=True, expected_run_id=run)
    pf = obj(m.get("mtw_native_preflight"))
    require(claim["agent"] in state["verify"] and os.getenv("MULTICA_TASK_ID", run) == run
            and pf.get("ticket") == claim["ticket"] and pf.get("status") == "ready"
            and pf.get("agent") == claim["agent"], "验收预检未就绪")
    if iid == PORTRAIT_ISSUE:
        if state.get("installation_mode") == "member":
            state = bind_member_control(state, claim, api.cli)
        agent = api.cli("agent", "get", claim["agent"])
        runtime, = [rt for rt in api.cli("runtime", "list") if rt["id"] == agent["runtime_id"]]
        require(runtime["workspace_id"] == agent["workspace_id"] == state["workspace"]
                and runtime["owner_id"] == agent["owner_id"] == state["owner"]
                and agent["id"] == os.getenv("MULTICA_AGENT_ID") == claim["agent"]
                and runtime.get("daemon_id") and claim.get("run_id") == run, "验收运行设备不匹配")
        binding = dict(daemon=runtime["daemon_id"])
    else:
        binding = api.load(home / "project-rsi-binding.json")
    info = candidate(state, binding, item)
    version = versions(Path(info["repo"]))
    require(version.get("mode") == "local", "仅允许本机 QA")
    # Always run the managed backend at the *reviewed base*, not the moving dev tip.
    # Native Verify owns mergeability. Reject drift touching any candidate file.
    tip = version["deployed_sha"]
    check_tip(info, tip, obj(m["mtw_candidate_files"])["files"])
    info["tip"] = tip
    root = Path(directory).resolve()
    require(not root.is_relative_to(Path(info["path"])) and not root.is_relative_to(Path(info["repo"]))
            and (root / "stack.json").resolve() == root / "stack.json", "需要独立验收目录")
    stack = json.loads((root / "stack.json").read_text(encoding="utf-8"))
    require(stack["format"] == "dokiworlds-verify-stack-v1" and Path(stack["repo_dir"]).resolve() == Path(info["path"])
            and Path(stack["state_dir"]).resolve() == root and stack["head_sha"] == info["sha"]
            and all(server._pid_alive(stack[k + "_pid"]) for k in ("frontend", "backend"))
            and stack["frontend_url"] == f"http://127.0.0.1:{int(stack['frontend_port'])}"
            and stack["frontend_port"] != stack["backend_port"], "候选服务身份变化")
    if iid == PORTRAIT_ISSUE:
        from isolated_qa import _probe_verify_stack_doctor
        require(all(type(stack[k + "_port"]) is int and 0 < stack[k + "_port"] <= 65535
                    for k in ("frontend", "backend"))
                and stack.get("backend_url") == f"http://127.0.0.1:{stack['backend_port']}"
                and re.fullmatch(r"verify-[0-9a-f]{10}", stack["run_id"]), "隔离栈标识无效")
        _probe_verify_stack_doctor(stack, info["sha"])
    return dict(info, origin=stack["frontend_url"], stack=stack["run_id"])


def diagnostic(error):
    """Return only a fixed category and local line number, never task or server values."""
    tb = error.__traceback__
    location = 0
    while tb:
        if tb.tb_frame.f_code.co_filename == __file__:
            location = tb.tb_lineno
        tb = tb.tb_next
    kind = type(error).__name__
    if kind not in {"ValueError", "RuntimeError", "KeyError", "TypeError", "FileNotFoundError",
                    "PermissionError", "TimeoutError", "CalledProcessError"}:
        kind = "Unconfirmed"
    return f"Local server error: candidate_check_{kind}_L{location}"


if __name__ == "__main__":
    try:
        print(json.dumps(authorize(*sys.argv[1:])))
    except Exception as exc:
        sys.exit(diagnostic(exc))
