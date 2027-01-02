"""One bounded, capability-specific return to QA or stage-one Verify.

A deployment can supply a missing technical prerequisite. It never grants the
scanner authority to run private workflows, issue a ticket or accept delivery.
"""
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import tempfile

import general_control
from general_quality import labels, time_of
from multica_api import uncached_reads
from native_contract import BOT_PAUSE_PREFIX, scope_digest, valid_sha
from project_rsi import HISTORY, SENSITIVE, human_notice, obj, recovery_worker, reopen, require, scoped, worker_release
from rsi_queue import held
from project_rsi_runtime import BINDING
from resources import save
from runtime_bundle import _release_files, _version
import isolated_qa
import project_policy
import qa_paths


# The claim, source session, emitted result, expected suite and specific failure
# must agree. Comments or a model decision by themselves never authorize a write.
_CREATOR = "creator-english-copy-punctuation-closure"
_PATHS = {
    ("v3-objective-route-recap", "quest-gates-without-cards", "gameplay"):
        ("quest-gates-without-cards", "human", None, ("browser:ValueError",)),
    ("full-slot-signin-save-manager", None, None):
        ("full-slots", "wait_fixture", None, ("满档", "免费")),
    ("home-available-quests-vs-goals", None, None):
        ("offered-quests", "wait_fixture", "journey", ("可接任務", "存檔")),
    ("creator-deck-editor-draft-recovery", "private-playtest", "creator"):
        ("private-playtest", "wait_fixture", None, ("wait_fixture",)),
    (_CREATOR, "rule-review", "creator"):
        ("rule-review", "human", None, ("跳过序章", "HUD", "保存")),
    (_CREATOR, "english-generation", "creator"):
        ("story-reconcile", "human", None, ("生成流未返回 HTTP 响应", "实扣为 0", "未发现本轮草稿")),
}
EXTRA = {"mtw_qa_action", "mtw_pending_manual_merge", "mtw_native_wait",
         "mtw_native_deploy_wait", "mtw_rsi_project_repair", qa_paths.REPAIR_KEY}


def service_pause_evidence(api, item, run):
    """Verify the same-tree browser evidence, never infer an outage from a comment."""
    from native_contract import parse_candidate
    candidate = parse_candidate(item["metadata"].get("mtw_candidate"))
    if not candidate or not valid_sha(candidate.get("tree")):
        return False
    messages = api("issue", "run-messages", run["id"])
    if isinstance(messages, dict):
        messages = messages.get("messages", [])
    for row in reversed(messages):
        if (row.get("type") != "tool_result" or row.get("tool") != "run_command"
                or row.get("output_truncated") is not False or row.get("task_id") != run["id"]
                or row.get("issue_id") != item["id"]):
            continue
        output = str(row.get("output", ""))
        _, marker, tail = output.partition("=== [3/4] CANDIDATE QA ===")
        if not marker:
            continue
        sample, end, _ = tail.partition("=== [4/4] CLEANUP ===")
        if not end:
            return False
        try:
            data = json.loads(sample)
            media = data["checkBeforeReturn"]
            return (data["ok"] is False and data["failedStage"] == "returnToEditor"
                    and data["error"]["message"] == "Candidate return failed: editor-activation"
                    and data["desktop"]["servicePauseVisible"] is True and data["desktop"]["inertCount"] > 0
                    and data["failurePageState"]["servicePauseVisible"] is True
                    and media["tree"] == candidate["tree"] and media["images"] > 0 and media["videos"] > 0
                    and media["failed"] == media["cors"] == data["pageErrorCount"] == 0
                    and all(data[size]["failedImageCount"] == 0 and data[size]["playingVideoCount"] > 0
                            and data[size]["proxyDecodedImageCount"] > 0 for size in ("portrait", "desktop")))
        except (ValueError, TypeError, KeyError):
            return False
    return False


def classify(state, item, run, *, pause_api=None):
    m = item["metadata"]
    c = obj(m.get("mtw_native_claim"))
    ticket = m.get("mtw_ticket")
    verify = c.get("role") == "verify"
    protected = SENSITIVE - ({"mtw_candidate"} if verify else set())
    if ((state["repository"], state["branch"]) != qa_paths.DOKI or not scoped(item, state)
            or not held(item) or (protected | EXTRA).intersection(m)
            or not ticket or ticket != m.get("mtw_consumed") or ticket != c.get("ticket")
            or c.get("state") != "assigned" or c.get("run_id") != run.get("id")
            or run.get("status") != "completed" or run.get("agent_id") != c.get("agent")
            or run.get("issue_id") != item["id"] or run.get("workspace_id") != state["workspace"]):
        return None
    text = (run.get("result") or {}).get("output") or ""
    desc = item.get("description") or ""
    if (pause_api and verify and c.get("stage") == "mtw:verify:stage-1"
            and item["status"] in ("in_review", "blocked") and "mtw:type:bug" in labels(item)
            and m.get("mtw_result") == ticket + ":human"
            and "CORS" in desc and "390×844" in desc and "1440×900" in desc
            and service_pause_evidence(pause_api, item, run)):
        return "candidate-journal-guard"
    if not isinstance(text, str) or not text.startswith(item["identifier"] + " "):
        return None
    if verify:
        if (c.get("stage") == "mtw:verify:stage-1" and item["status"] in ("in_review", "blocked")
                and "mtw:type:bug" in labels(item) and m.get("mtw_result") == ticket + ":human"
                and "CORS" in desc and "390×844" in desc and "1440×900" in desc):
            if "原 QA 私有草稿" in text and "尚未绑定待验收的候选树" in text:
                return "candidate-media"
            if "成功加载了「我的作品」" in text and "原稿卡片" in text and "未显示" in text:
                return "candidate-direct"
            if "找到了槽位" in text and "原稿卡片" in text and "进入试玩时超时" in text:
                return "candidate-play"
            if "原稿素材复验通过" in text and "返回原稿编辑器" in text and "超时" in text:
                return "candidate-editor"
            if "新版返回编辑器入口仍超时" in text and "素材加载失败和 CORS 错误均为 0" in text:
                return "candidate-opening"
            if "桌面试玩工具栏步骤失败" in text and "素材复验通过" in text and "CORS 错误均为 0" in text:
                return "candidate-toolbar"
            if "通过工具栏和返回链接" in text and "未能确认导航到原稿编辑器" in text and "CORS 错误均为 0" in text:
                return "candidate-navigation"
            if ("双布局素材复验通过" in text and "素材加载失败和 CORS 错误均为 0" in text
                    and "新版脚本仍在返回原稿编辑器的导航阶段失败" in text):
                return "candidate-editor-load"
        return None
    if (c.get("role") != "qa" or c.get("stage") or c.get("qa_paths") != 1
            or c.get("control_issue") != state["control_issue"] or item["status"] not in ("todo", "in_progress", "blocked")
            or not desc.startswith(f"MTW_QA_SESSION {scope_digest(state)} ")
            or re.findall(r"qa_mode=(\w+)", desc) != ["standard"]):
        return None
    ids = re.findall(r"^- 功能 ID：\x60([^\x60\r\n]+)\x60", desc, re.M)
    path = qa_paths.read_marker(item)
    if len(ids) != 1:
        return None
    key = (ids[0], (path or {}).get("id"), (path or {}).get("profile"))
    entry = _PATHS.get(key)
    if not entry:
        return None
    case, result, suite, symptoms = entry
    focus = desc.partition("**实测路径**：")[2].partition("## 通过条件")[0]
    expected = ["free_story"] if case == "story-reconcile" else []
    binding = qa_paths.worker_binding(state.get("repo_dir"), item, c)
    if binding and "routing" in binding:
        entries = [r for r in binding["routing"]["retest"] if isinstance(r, dict) and
                   (r.get("feature"), r.get("path"), r.get("profile")) == key]
        if len(entries) != 1:
            return None
        row = entries[0]
        if ((row.get("case"), row.get("outcome"), row.get("suite")) != entry[:3]
                or not project_policy.titles(row.get("signals"))
                or len(row["signals"]) < len(symptoms)):
            return None
        symptoms = row["signals"]
    if (m.get("mtw_result") != f"{ticket}:{result}" or c.get("isolated_case") != suite
            or not focus or qa_paths.requirements(ids[0], path, focus, True, binding) != expected
            or not all(s in text for s in symptoms)):
        return None
    if result == "wait_fixture" and (obj(m.get("mtw_qa_retry")).get("reason") != result
                                     or obj(m.get("mtw_qa_retry")).get("ticket") == ticket):
        return None
    if case == "private-playtest":
        retry = obj(m.get("mtw_qa_retry"))
        if (c.get("supplemental_case") or c.get("qa_restart") or qa_paths.RESUME_KEY in m
                or m.get("mtw_submit_comment") != m["mtw_result"] or not qa_paths.valid_retry(retry)
                or retry["ticket"] != c.get("previous_ticket")
                or human_notice(m).get("reason") != "qa_exhausted_wait_fixture"
                or human_notice(m).get("ticket") != ticket or qa_paths.supplemental_case(ids[0], path, [], binding) != case):
            return None
    return case


def verified_fixture_upgrade(home, state, item, run, worker, binding, api):
    """A retry can finish after its original repair reservation expires. Prove that exact upgrade."""
    from hashlib import sha256
    import member_sync
    from project_rsi_cases import case_dir, digest, journal
    from multica_api import load

    meta = item["metadata"]
    claim = obj(meta.get("mtw_native_claim"))
    previous = obj(meta.get("mtw_qa_retry"))
    old = previous.get("release")
    require(isinstance(old, str) and re.fullmatch("[a-f0-9]{24}", old) and old != binding["release"],
            "未确认旧版 QA 运行包")
    origin = home / "releases" / old
    require(origin.resolve() == origin and _version(_release_files(origin)) == old
            and qa_paths.PRIVATE_PLAYTEST_MARKER not in (origin / "scripts/qa_paths.py").read_text(encoding="utf8"),
            "旧版补验能力不明")
    proofs = []
    for key, other in journal(home, state)["cases"].items():
        if other["issue"] != item["id"] or other.get("status") != "applied" or other.get("application") != "deployed":
            continue
        packet = other.get("packet", {})
        facts = packet.get("facts", {})
        predecessor = obj(facts.get("mtw_native_claim"))
        if (other.get("report_rejected") or other.get("report", {}).get("action") != "patch"
                or not other.get("applied_at") or time_of(run["created_at"]) > time_of(other["applied_at"])
                or other.get("push", {}).get("status") != "ci_passed" or not other.get("verified_release")
                or packet.get("description_digest") != digest(item["description"])
                or obj(facts.get("mtw_qa_retry")) != previous or predecessor.get("ticket") != previous["ticket"]
                or predecessor.get("run_id") not in claim.get("prior_run_ids", ())
                or predecessor.get("agent") != worker["id"] or predecessor.get("role") != "qa"
                or predecessor.get("supplemental_case") or facts.get("mtw_result") != previous["ticket"] + ":wait_fixture"
                or not {"scripts/isolated_qa.py","scripts/qa_paths.py","scripts/native_dispatch.py"} <= set(other.get("push_files", {}))):
            continue
        receipt = load(case_dir(home,key) / "patch-receipt.json")
        if (receipt.get("status") == "deployed" and receipt.get("pending") == []
                and receipt.get("git_commit") and receipt["git_commit"] == other["push"].get("pushed")
                and receipt.get("release") == receipt.get("verified_release") == other["verified_release"]):
            proofs.append(predecessor["run_id"])
    require(len(proofs) == 1 and run.get("completed_at") and run["runtime_id"] == worker["runtime_id"],
            "未确认上轮技术修复与当前重试的关联")
    aid = worker["id"]
    node = api("agent","get",aid)
    require(recovery_worker(state,api,node,worker,startup=True,item=item,qa_retest=True)
            and worker_release(node) == binding["release"]
            and qa_paths.PRIVATE_PLAYTEST_MARKER in node["instructions"].splitlines(), "节点缺少新版隔离入口")
    if node["owner_id"] != state["owner"]:
        peer = binding.get("member_sync",{}).get(aid) or {}
        actual = load(home / "member-sync" / (sha256(aid.encode()).hexdigest() + ".json"))
        require(peer.get("role") == "qa" and peer.get("owner") == node["owner_id"]
                and peer.get("runtime") == node["runtime_id"] and peer.get("name") == node["name"]
                and actual.get("binding") == peer and actual.get("release") == binding["release"]
                and actual.get("instructions") == member_sync.digest(node["instructions"])
                and actual.get("skill") in member_sync.attachments(aid), "未核实成员 QA 运行包")
    return node


def save_probe(repo, case, sha):
    require(case in ("full-slots", "offered-quests"), "未登记的存档专项")
    plan = isolated_qa.case_plan(repo, sha)
    locales = (plan or {}).get("routing", {}).get("save_locales", ["en", "zh-TW"])
    proc = subprocess.run(["node", str(isolated_qa.HERE / "doki_save_probe.mjs"), str(repo), sha, case],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=600, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    result = json.loads(proc.stdout.splitlines()[-1])
    require(result == dict(fixture=case, sha=sha, locales=locales, passed=True,
                           isolated=True, reopened=case == "full-slots"), "存档专项证据不全")
    return len(locales)


def prerequisite(repo, case, sha):
    if case == "private-playtest":
        # No live user, production artifacts, game progress or application credentials.
        with tempfile.TemporaryDirectory(prefix="mtw-private-check-") as tmp, redirect_stdout(StringIO()):
            root = Path(tmp).resolve()
            source = root / "src"
            env = dict(isolated_qa.clean_env(root), UV_OFFLINE="1")
            isolated_qa.extract(repo, source, sha, False, setup=True)
            backend = source / isolated_qa.qa_project.layout(source)["backend"]
            python = isolated_qa.prepare_matrix_python(backend, root, env)
            plan = isolated_qa.case_plan(repo, sha)
            suite = plan["suites"][case] if plan else None
            with isolated_qa.qa_matrix.use(plan):
                results = isolated_qa.run_backend(case, backend, python, env, suite=suite)
            expected = suite["expected"] if suite else isolated_qa.PRIVATE_PLAYTEST_CASES
            require(results.get("supplemental_only") is True and results.get("browser_verified") is False
                    and results.get("playtest_proof") and results.get("network") == "denied"
                    and results.get("subprocess") == "denied" and results.get("sqlite") == "sandbox_only"
                    and results.get("pytest") == len(expected),
                    "缺少独立验证或隔离证明")
            return results["pytest"]
    if case in ("full-slots", "offered-quests"):
        return save_probe(repo, case, sha)
    if case == isolated_qa.QUEST_GATES:
        from project_rsi_fixed import verify
        return verify(repo, case, sha)
    # Only the new, authorized worker may touch a private account. The proof
    # here is readiness of a dedicated entry point, never private QA success.
    require(case in ("candidate-media", "candidate-direct", "candidate-play", "candidate-editor", "candidate-opening", "candidate-toolbar", "candidate-navigation", "candidate-editor-load", "candidate-journal-guard", "rule-review", "story-reconcile"), "未知技术补验")
    return 0


def retry_after_drift(prior, version, ts):
    return (prior.get("status") == "unverified" and prior.get("tests") is not None
            and ts >= prior["at"] + 300 and valid_sha(prior.get("sha"))
            and (version["deployed_sha"] != prior["sha"] or prior.get("phase") == "handoff"))


def queue_allowed(meta, worker, iid, now):
    """Returning a consumed ticket to the queue never assigns or wakes a worker."""
    aid = worker["id"]
    if BOT_PAUSE_PREFIX + aid in meta:
        return False
    key = "mtw_cooldown." + aid
    if key not in meta:
        return True
    cooldown = obj(meta[key])
    until = cooldown.get("until")
    if type(until) not in (int, float):
        return False
    if until <= now:
        return True
    # A different ticket's transient failure belongs to the scheduler. Leave
    # its cooldown intact. Quota, unknown reasons and this ticket remain held.
    return bool(cooldown.get("reason") == "infrastructure_retry"
                and cooldown.get("runtime_id") == worker["runtime_id"]
                and cooldown.get("run_id") and cooldown.get("issue") and cooldown["issue"] != iid)


NEXT_TRANSPORT = {
    "candidate-media": "candidate-direct",
    "candidate-direct": "candidate-play",
    "candidate-play": "candidate-editor",
    "candidate-editor": "candidate-opening",
    "candidate-opening": "candidate-toolbar",
    "candidate-toolbar": "candidate-navigation",
    "candidate-navigation": "candidate-editor-load",
    "candidate-editor-load": "candidate-journal-guard",
}


def previous_step_confirmed(log, event, prior, item, run, case):
    """A failed probe replaced fixed_qa, but the confirmed event may be for its predecessor."""
    from native_contract import parse_candidate
    if (event.get("status") != "confirmed" or prior.get("status") not in ("unverified", "checking")
            or prior.get("case") != case or prior.get("run") != run["id"]
            or prior.get("issue") != item["identifier"] or not isinstance(run.get("created_at"), str)
            or not isinstance(event.get("at"), int) or not isinstance(prior.get("at"), int)
            or not event["at"] < time_of(run["created_at"]).timestamp() <= prior["at"]):
        return False
    candidate = parse_candidate(item["metadata"].get("mtw_candidate"))
    if not candidate or candidate["tree"] != prior.get("tree") or not valid_sha(prior.get("tree")):
        return False
    if "case" in event:
        return (NEXT_TRANSPORT.get(event["case"]) == case and event.get("tree") == prior["tree"]
                and bool(event.get("run")) and event["run"] != run["id"])
    # Older installations recorded the previous step only in the scan's action list.
    return any(row.get("at") == event["at"] and action.get("kind") == "reopen"
               and action.get("issue") == item["identifier"] and NEXT_TRANSPORT.get(action.get("reason")) == case
               for row in log.get("history", []) for action in row.get("actions", []))


def changed_transport(prior, item):
    """A new, independently confirmed transport failure permits one further stage-one check."""
    from native_contract import parse_candidate
    meta = item["metadata"]
    claim = obj(meta.get("mtw_native_claim"))
    cand = parse_candidate(meta.get("mtw_candidate"))
    return bool(prior.get("case") in NEXT_TRANSPORT and prior.get("status") == "requeued"
                and cand and cand["tree"] == prior.get("tree") and claim.get("run_id") != prior.get("run")
                and claim.get("role") == "verify" and claim.get("stage") == "mtw:verify:stage-1")


def same_verify_installation(state, binding, api, worker, run, case):
    """A finished Verify run is historical evidence, never authority to use its previous account."""
    old, current = run.get("runtime_id"), worker.get("runtime_id")
    if not old or not current:
        return False
    if old == current:
        return True
    if (not case.startswith("candidate-") or worker.get("role") != "verify"
            or run.get("status") != "completed" or not run.get("completed_at")
            or run.get("agent_id") != worker["id"] or run.get("workspace_id") != state["workspace"]
            or not binding.get("daemon") or not state.get("owner")):
        return False
    signed = [node for node in binding.get("workers", {}).get("verify", []) if node.get("id") == worker["id"]]
    if len(signed) != 1 or signed[0].get("runtime_id") != current:
        return False
    # Check both identities with the service on every probe. No profile, session
    # or credentials are transferred. Only a new ticket on the active node may run.
    runtimes = [rt for rt in api("runtime", "list") if rt.get("id") in (old, current)]
    return (len(runtimes) == 2 and {rt["id"] for rt in runtimes} == {old, current}
            and all(rt.get("workspace_id") == state["workspace"] and rt.get("owner_id") == state["owner"]
                    and rt.get("daemon_id") == binding["daemon"] and rt.get("runtime_mode") == "local"
                    and (rt["id"] == old or rt.get("status") == "online") for rt in runtimes))


def recover_technical(home, state, api, item, worker, runs, log, report, detail, now, *, scheduled, fresh_control):
    if (not runs or report.get("hold") or report.get("actions") or report.get("fixed_qa")
            or (state["repository"], state["branch"]) != qa_paths.DOKI):
        return False
    iid = item["id"]
    ts = int(now.timestamp())
    prior = log.get("fixed_qa", {}).get(iid, {})
    cooling = ts - prior.get("at", 0) < 1800
    event = log["events"].get("retest/" + iid)
    continuing = (prior.get("status") == "verified" and event and event.get("status") == "pending"
                  and prior.get("run") == obj(item["metadata"].get("mtw_native_claim")).get("run_id"))
    transport = changed_transport(prior, item)
    if not continuing and not transport and (prior.get("status") in ("verified", "requeued")
                           or (cooling and prior.get("tests") is None)):
        return False
    try:
        original = api("issue", "get", iid)
        run = max(runs, key=lambda r: time_of(r["created_at"]))
        pause_api = api if prior.get("case") in {"candidate-editor-load", "candidate-journal-guard"} else None
        case = classify(state, original, run, pause_api=pause_api)
        if (not case or original["revision"] != item["revision"]
                or (transport and case != NEXT_TRANSPORT[prior["case"]])):
            return False
        if (event and not continuing and not transport
                and not previous_step_confirmed(log, event, prior, original, run, case)):
            return False
        if case in {"candidate-editor-load", "candidate-journal-guard"} and not continuing:
            # Only an actual failed run after the confirmed navigation handoff can
            # use the new load deadline. A summary alone is not a retry grant.
            if transport:
                if not (event and event.get("status") == "confirmed" and event.get("case") == prior["case"]
                        and event.get("run") == prior.get("run") and event.get("tree") == prior.get("tree")
                        and prior.get("at", ts) < time_of(run["created_at"]).timestamp()):
                    return False
            elif not event:
                return False
        binding = json.loads((home / BINDING).read_text(encoding="utf8"))
        release = binding["release"]
        require(re.fullmatch("[0-9a-f]{24}", release) and binding["scope"] == scope_digest(state), "安装范围变化")
        root = home / "releases" / release
        require(root.resolve() == root and _version(_release_files(root)) == release
                and (root / "scripts") == isolated_qa.HERE, "补验必须由当前安装版本执行")
        aid = worker["id"]
        dispatcher = state["embedded"]["dispatcher_agent"]
        repo = Path(state["repo_dir"])
        proof = dict(issue=item["identifier"], case=case, run=run["id"], release=release, at=ts, status="checking")

        def probe():
            with uncached_reads():
                return inspect_current()

        def inspect_current():
            meta = fresh_control() if scheduled else {}
            fresh = api("issue", "get", iid)
            require(fresh.get("description") == original.get("description")
                    and fresh["metadata"] == original["metadata"] and labels(fresh) == labels(original)
                    and classify(state, fresh, run, pause_api=pause_api) == case and run["agent_id"] == aid
                    and same_verify_installation(state, binding, api, worker, run, case)
                    and queue_allowed(meta, worker, iid, datetime.now(timezone.utc).timestamp()),
                    "原单、运行身份或调度条件变化")
            discussion = api("issue", "comment", "list", iid, "--since", run["completed_at"])
            require(isinstance(discussion, list) and all(row.get("author_type") == "agent" for row in discussion),
                    "原单已有人工接手或新增意见")
            for key in (aid, dispatcher):
                fixture = key == aid and case == "private-playtest"
                node = (verified_fixture_upgrade(home, state, fresh, run, worker, binding, api)
                        if fixture else api("agent", "get", key))
                require(node["id"] == key and node["workspace_id"] == state["workspace"]
                        and (fixture or node["owner_id"] == state["owner"]) and not node.get("archived_at")
                        and worker_release(node) == release, "补验版本未同步")
                if key == aid:
                    require(node["runtime_id"] == worker["runtime_id"]
                            and qa_paths.RETEST_MARKER in node["instructions"].splitlines(), "缺少补验入口")
            plan = general_control.unblock_plan(state, api, fresh, dispatcher, None, rsi=True)
            require(plan["run"] == run["id"] and plan["lane"] == worker["role"], "原执行记录变化")
            if case in ("candidate-media", "candidate-direct", "candidate-play", "candidate-editor", "candidate-opening", "candidate-toolbar", "candidate-navigation", "candidate-editor-load", "candidate-journal-guard"):
                if transport:
                    require(prior["release"] != release, "需更新候选页面传输入口")
                from doki_candidate import candidate
                proof["tree"] = candidate(state, binding, fresh)["tree"]
            return plan

        initial = probe()
        if not scheduled:
            detail["action"] = "可核对技术补验条件 " + case
            return True
        version = isolated_qa.versions(repo)
        if cooling and not transport and not continuing and not retry_after_drift(prior, version, ts):
            return False
        require(version.get("mode") == "local" and valid_sha(version["deployed_sha"]), "仅限本地 dev")
        proof["sha"] = version["deployed_sha"]
        if continuing:
            require(prior["case"] == case and prior.get("sha") == proof["sha"]
                    and prior.get("tree") == proof.get("tree") and prior["release"] == release,
                    "中断恢复前版本已变化")
        if case == "story-reconcile":
            from doki_story import interrupted_slot
            proof["slot"] = interrupted_slot(api, original, run)
        report["fixed_qa"] = proof
        if not continuing:
            log.setdefault("fixed_qa", {})[iid] = proof
            save(home / HISTORY, log)
        proof["phase"] = "prerequisite"
        proof["tests"] = prerequisite(repo, case, proof["sha"])
        proof["phase"] = "version"
        require(version == isolated_qa.versions(repo), "补验期间版本已变化")
        proof["phase"] = "handoff"
        require(initial == probe(), "补验期间状态已变化")
        proof.pop("phase")
    except (KeyError, TypeError, ValueError, IndexError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        if report.get("fixed_qa"):
            report["fixed_qa"].update(status="unverified", error=type(exc).__name__)
            detail["action"] = "技术补验条件暂未满足"
            return True
        return False
    key = "retest/" + iid
    if transport:
        proof["previous_run"] = prior["run"]
    log["events"][key] = dict(at=ts, status="pending", case=case, run=run["id"], tree=proof.get("tree"))
    proof["status"] = "verified"
    log["fixed_qa"][iid] = proof
    save(home / HISTORY, log)
    reopen(state, api, initial, probe)
    proof["status"] = "requeued"
    log["events"][key]["status"] = "confirmed"
    detail["action"] = "已交原节点补验 " + case
    report["actions"].append(dict(kind="reopen", issue=item["identifier"], reason=case))
    save(home / HISTORY, log)
    return True
