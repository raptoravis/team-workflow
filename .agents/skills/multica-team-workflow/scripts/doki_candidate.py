"""Bind a reviewed media-only stage-one worktree to a disposable Verify frontend."""
import json
import os
from pathlib import Path
import re
import sys

from dispatch_runtime import verify_worker_claim
import doki_local_server as server
from issue_workspace import validate_record, workspace_policy
import multica_api as api
from native_contract import parse_candidate, scope_digest
from project_rsi import obj, require, scoped
from project_rsi_worktrees import git
import qa_paths
from setup_workflow import repository_id
from isolated_qa import versions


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


def authorize(iid, run, directory):
    home = server.installed_home(__file__)
    state = server._home_state()
    require(home and state and not os.getenv("MTW_DOKI_QA_ORIGIN") and not os.getenv("MTW_DOKI_LOCAL_SERVER_DIR"),
            "需要本机受管部署")
    binding = api.load(home / "project-rsi-binding.json")
    api.workspace_id.set(state["workspace"])
    api.profile.set(state.get("profile") or None)
    item, m, claim, _, _ = verify_worker_claim(
        api.cli, iid, roles=("verify",), stage="mtw:verify:stage-1", workspace=state["workspace"],
        project=state["project"], scope=scope_digest(state), forbid_result=True, expected_run_id=run)
    pf = obj(m.get("mtw_native_preflight"))
    require(claim["agent"] in state["verify"] and os.getenv("MULTICA_TASK_ID", run) == run
            and pf.get("ticket") == claim["ticket"] and pf.get("status") == "ready"
            and pf.get("agent") == claim["agent"], "验收预检未就绪")
    info = candidate(state, binding, item)
    version = versions(Path(info["repo"]))
    require(version.get("mode") == "local", "仅允许本机 QA")
    # Always run the managed backend at the *reviewed base*, not the moving dev tip.
    # Native Verify owns mergeability. Reject drift touching any candidate file.
    tip = version["deployed_sha"]
    check_tip(info, tip, obj(m["mtw_candidate_files"])["files"])
    info["tip"] = tip
    root = Path(directory).resolve()
    stack = json.loads((root / "stack.json").read_text(encoding="utf-8"))
    require(stack["format"] == "dokiworlds-verify-stack-v1" and Path(stack["repo_dir"]).resolve() == Path(info["path"])
            and Path(stack["state_dir"]).resolve() == root and stack["head_sha"] == info["sha"]
            and all(server._pid_alive(stack[k + "_pid"]) for k in ("frontend", "backend"))
            and stack["frontend_url"] == f"http://127.0.0.1:{int(stack['frontend_port'])}"
            and stack["frontend_port"] != stack["backend_port"], "候选服务身份变化")
    return dict(info, origin=stack["frontend_url"], stack=stack["run_id"])


if __name__ == "__main__":
    try:
        print(json.dumps(authorize(*sys.argv[1:])))
    except Exception:
        sys.exit("候选或验收身份不能确认")
