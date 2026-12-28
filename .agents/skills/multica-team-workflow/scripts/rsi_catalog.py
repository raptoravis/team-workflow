"""Read-only proof for restarting a stale, pushed catalog that never acquired a PR."""
from urllib.parse import quote

from general_control import unblock_plan
from general_delivery import github
from general_quality import labels
from issue_workspace import PREDECESSOR, replacement_remote, workspace_names
from multica_api import uncached_reads
from native_contract import (BOT_PAUSE_PREFIX, CATALOG_LABEL, POLICY, RUN_TERMINAL, issuebot_source_valid,
                             parse_ticket, valid_sha)
from native_verify import parse_tested
from project_rsi import HUMAN, obj, require, scoped, worker_release, reopen
from rsi_queue import pending
from technical_handoff import PROTECTED, RESUMED


def candidate(item):
    m = item["metadata"]
    c = obj(m.get("mtw_native_claim"))
    t = m.get("mtw_ticket")
    return bool(t and CATALOG_LABEL in labels(item) and not labels(item).intersection(POLICY["stage_roles"])
                and not ({"mtw:regression", "mtw:route:creator"} & labels(item))
                and not (PROTECTED - {"mtw_human_action"} | {"mtw_ci_origin", "mtw_pr_request"}) & m.keys()
                and c.get("role") == "scan" and not c.get("stage") and c.get("state") == "assigned"
                and c.get("ticket") == m.get("mtw_consumed") == t and m.get("mtw_result") == t + ":human"
                and m.get("mtw_human_action") == t + ":workspace" and valid_sha(m.get(RESUMED))
                and (HUMAN in labels(item) or pending(item)))


def prove(state, item, *, read=github):
    """The old commit, reviewed tree, parents and ticket identities must all agree."""
    m = item["metadata"]
    claim = obj(m.get("mtw_native_claim"))
    ws = obj(m.get("mtw_issue_workspace"))
    cfg = state["embedded"]
    old = m[RESUMED]
    tested = parse_tested(m.get("mtw_tested"), allow_skip_review=True)
    delivery = m.get("mtw_delivery", "").split(":")
    prev = claim.get("previous_ticket")
    require(candidate(item) and scoped(item, state) and cfg.get("scan_publish") in ("allow", "split")
            and issuebot_source_valid(item, cfg["issue_origin_agent_ids"], cfg["native_scope"], state["project"])
            and tested and tested["review_ticket"] == "skip-review" and len(delivery) == 3
            and delivery[1:] == [tested["verify_ticket"], old]
            and m.get(PREDECESSOR, old) == old and ws.get("state") == "ready"
            and ws.get("scope") == cfg["native_scope"] and ws.get("issue") == item["id"]
            and valid_sha(ws.get("base_sha")), "清单交付归属不完整")
    cand = tested["candidate"]
    require(m.get("mtw_reviewed") == m.get("mtw_review_input") == tested["review_chain"]
            and m.get("mtw_candidate") == cand["raw"] == claim.get("input")
            and m.get("mtw_next") == f"{prev}||{cand['raw']}" and cand["remote"] == cand["merge"] == "-"
            and cand["head"] == cand["base"] != ws["base_sha"]
            and (parse_ticket(cand["dev_ticket"]) or {}).get("agent") == claim["agent"]
            and (parse_ticket(cand["dev_ticket"]) or {}).get("role") == "scan", "原清单候选与重做票据不匹配")
    verify = {w["id"] for w in cfg["pools"]["verify"]}
    for raw in (prev, *delivery[:2]):
        ticket = parse_ticket(raw)
        require(ticket and ticket["role"] == "verify" and ticket["agent"] in verify, "原验收票据不匹配")
    original = workspace_names(dict(id=item["id"], identifier=item["identifier"]), ws)["remote"]
    target = replacement_remote(item["id"], old)
    require(len({original, target, state["branch"]}) == 3, "不能占用目标分支")
    ref = read(state, "git/ref/heads/" + quote(original, safe=""))
    require(ref.get("ref") == "refs/heads/" + original and ref["object"]["sha"] == old, "旧分支已变化")
    commit = read(state, "git/commits/" + old)
    require(commit["sha"] == old and commit["tree"]["sha"] == cand["tree"]
            and [p["sha"] for p in commit["parents"]] == [cand["head"]], "远端提交与原候选不符")
    owner = state["repository"].split("/")[1]
    for branch in (original, target):
        head = quote(owner + ":" + branch, safe="")
        require(read(state, "pulls?state=all&per_page=1&head=" + head) == [], "分支已有关联 PR")
    require(read(state, f"commits/{old}/pulls?per_page=1") == [], "旧提交已有 PR")
    require(read(state, "git/matching-refs/heads/" + quote(target, safe="")) == [], "新分支已被占用")
    return old


def recover(home, state, api, item, runs, now, *, scheduled, fresh_control):
    """Requeue the original scan. Only Verify can later publish a newly tested candidate."""
    from project_rsi_cases import journal
    from multica_api import load
    if not candidate(item):
        return False
    iid = item["id"]
    # The bounded scan omits creator fields. Verify the full issue and revision.
    full = api("issue", "get", iid)
    require(full["id"] == iid and full.get("revision") == item.get("revision")
            and full["metadata"] == item["metadata"] and labels(full) == labels(item)
            and scoped(full, state), "清单已变化，等待下一轮复查")
    item = full
    m = item["metadata"]
    c = obj(m["mtw_native_claim"])
    if not runs or runs[0]["id"] != c["run_id"] or any(r["status"] not in RUN_TERMINAL for r in runs):
        return False
    binding = load(home / "project-rsi-binding.json")
    dispatcher = state["embedded"]["dispatcher_agent"]
    # Do not release a ticket to workers which still calculate the old branch.
    verifier = parse_ticket(m["mtw_delivery"].split(":")[0])["agent"]
    for aid in (c["agent"], dispatcher, verifier):
        agent = api("agent", "get", aid)
        require(agent["workspace_id"] == state["workspace"] and agent["owner_id"] == state["owner"]
                and not agent.get("archived_at") and worker_release(agent) == binding["release"], "交付规则尚未同步")
    prior = journal(home, state)["cases"].values()
    receipts = {v["comment"] for v in prior if v["issue"] == iid and v.get("comment")
                and v.get("analysis_run") and v.get("packet", {}).get("facts", {}).get("mtw_ticket") == c["ticket"]}
    if not any(v["issue"] == iid and v.get("status") == "diagnosed" and v.get("analysis_run")
               and v.get("packet", {}).get("facts", {}).get("mtw_ticket") == c["ticket"] for v in prior):
        return False  # Let the original RSI analysis finish first.
    expected = dict(m)

    def probe():
        with uncached_reads():
            if scheduled:
                control = fresh_control()
                require(not any(BOT_PAUSE_PREFIX + aid in control for aid in (c["agent"], verifier)), "节点已暂停")
            fresh = api("issue", "get", iid)
            require(scoped(fresh, state) and candidate(fresh) and fresh["metadata"] == expected
                    and labels(fresh) == labels(item)
                    and all(fresh.get(k) == item.get(k) for k in ("id", "identifier", "creator_id", "creator_type",
                                                                  "title", "description")), "清单交接已变化")
            links = api("issue", "pull-requests", iid)
            require(links["pull_requests"] == [] and not links.get("auto_complete", {}).get("pull_request_ids"),
                    "本单已有 PR")
            comments = api("issue", "comment", "list", iid, "--since", runs[0]["created_at"])
            require(isinstance(comments, list) and all(x.get("author_type") == "agent"
                    or x.get("id") in receipts for x in comments), "已有人接手")
            return unblock_plan(state, api, fresh, dispatcher, None, rsi=True)

    first = probe()
    old = prove(state, item)
    require(first == probe(), "核对远端时原单已变化")
    if not scheduled:
        return True
    if PREDECESSOR not in m:
        api("issue", "metadata", "set", iid, "--key", PREDECESSOR, "--type", "string", "--value", old)
        expected[PREDECESSOR] = old
    updated = probe()
    require(updated == dict(first, revision=updated["revision"]), "记录新交付分支时原单已变化")
    reopen(state, api, updated, probe)
    return True
