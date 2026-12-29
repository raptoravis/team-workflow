"""Shared post-merge authority for standard checks and target-specific replay.

The retained publication carries the review and candidate after Dispatch has
reclaimed the stage-one metadata. Only the active ticket's preflight selects
commits. A local deployment SHA, a caller argument or a branch name cannot.
"""
from pathlib import Path

from native_contract import CATALOG_LABEL, parse_json_str, parse_published, parse_ticket, valid_sha

STAGE = "mtw:verify:stage-2"
PR_FIELDS = "number,state,headRefOid,headRefName,mergeCommit,baseRefName,isCrossRepository"


def publication(ctx):
    """Reject conflicting records without requiring the reclaimed fields."""
    meta, claim = ctx["meta"], ctx["claim"]
    pub = parse_published(meta.get("mtw_published"), allow_legacy=True,
                          allow_skip_review=ctx["work_type"] == CATALOG_LABEL)
    if (not pub or ctx["stage"] != STAGE or claim.get("input") != pub["raw"]
            or meta.get("mtw_pr") != str(pub["pr"])
            or any(key in meta for key in ("mtw_human_action", "mtw_native_handoff"))):
        return None
    tested = pub["tested"]
    cand = tested["candidate"]
    if (parse_ticket(pub["deliver_ticket"])["role"] != "verify"
            or parse_ticket(tested["verify_ticket"])["role"] != "verify"
            or (tested["review_ticket"] != "skip-review"
                and parse_ticket(tested["review_ticket"])["role"] != "review")
            or meta.get("mtw_candidate", cand["raw"]) != cand["raw"]):
        return None
    pr, sep, merged = str(meta.get("mtw_merged", "")).partition(":")
    if (not sep or pr != str(pub["pr"]) or not valid_sha(merged) or len(merged) != len(pub["commit"])
            or merged in (cand["base"], pub["commit"])):
        return None
    return dict(pub, merged=merged)


def matching_pr(pub, meta, branch, pr):
    """The caller reads this PR from the repository bound to the installation."""
    remote = meta.get("mtw_remote")
    return (isinstance(pr, dict) and pr.get("number") == pub["pr"]
            and pr.get("state") == "MERGED" and pr.get("isCrossRepository") is False
            and pr.get("baseRefName") == branch and pr.get("headRefOid") == pub["commit"]
            and (not remote or pr.get("headRefName") == remote)
            and isinstance(pr.get("mergeCommit"), dict)
            and pr["mergeCommit"].get("oid") == pub["merged"])


def plan(ctx, pub):
    """The ordered list is either MERGED alone or MERGED followed by the planned TIP."""
    pf = parse_json_str(ctx["meta"].get("mtw_native_preflight"))
    if (not pub or not isinstance(pf, dict) or pf.get("ticket") != ctx["ticket"]
            or pf.get("agent") != ctx["claim"]["agent"] or pf.get("status") != "ready"
            or pf.get("commit") != pub["commit"] or not valid_sha(pf.get("tip"))):
        return None
    targets = pf.get("targets")
    merged, tip = pub["merged"], pf["tip"]
    if targets != [merged] and (merged == tip or targets != [merged, tip]):
        return None
    return pf


def clean_target(snapshot, targets, head_tree):
    return (bool(snapshot) and not snapshot["branch"] and snapshot["merge"] == "-"
            and snapshot["head"] in targets and valid_sha(head_tree) and snapshot["tree"] == head_tree
            and snapshot["unstaged_clean"] and snapshot["untracked_empty"] and snapshot["unmerged_empty"])


def replay_key(verifier, target):
    """Resolve mandatory installed integrations by scope. Issue data cannot name a command."""
    from isolated_qa import stage2_replay_for
    name = stage2_replay_for(verifier.repository, verifier.branch, verifier.issue_id)
    if name:
        return dict(name=name, head=target["head"], tree=target["tree"])


def replays_complete(verifier, rows):
    for row in rows:
        key = replay_key(verifier, row)
        if key and row.get("replay") != key:
            return False
    return True


def authorize_replay(home, state, item, claim, worktree, name):
    """Bind a scoped integration to the same verified target as the CLI.

    The adapter first validates its own repository, issue workspace and active
    Run. Re-read all native gates here before allowing access to the receipt.
    """
    from native_verify import NativeVerifier
    from verification_receipt import Receipt

    worker = NativeVerifier(workspace=state["workspace"], project=state["project"],
                            repository=state["repository"], branch=state["branch"],
                            tech_lead=state["tech_lead"], agent_id=claim["agent"],
                            issue_id=item["id"], profile=state.get("profile"))
    worker.runtime_home = home
    ctx = worker._load_context()
    if (ctx["reasons"] or ctx["claim"] != claim or not ctx["worktree"]
            or Path(ctx["worktree"]).resolve() != worktree or ctx["meta"] != item["metadata"]):
        raise ValueError("Stage-two replay assignment changed")
    target = worker._stage2_target(ctx)
    if target["outcome"] != "ready" or (target.get("replay") or {}).get("name") != name:
        raise ValueError("Stage-two replay target not authorized")
    return target, Receipt(worker, ctx)
