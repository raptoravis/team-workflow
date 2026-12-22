"""Validate the records shared by Review, Verify and the dispatcher."""

import json
import re

from multica_api import meta, tags


def valid_ticket(ticket, role, owner=None):
    # Older assignments omitted the role, but still carried a timestamp, nonce and owner.
    if not isinstance(ticket, str):
        return False
    parts = ticket.split(".")
    return (
        (len(parts) == 3 or (len(parts) == 4 and parts[2] == role))
        and re.fullmatch(r"[0-9]+", parts[0]) is not None
        and re.fullmatch(r"[A-Za-z0-9_-]+", parts[1]) is not None
        and re.fullmatch(r"[A-Za-z0-9_-]+", parts[-1]) is not None
        and (owner is None or parts[-1] == owner)
    )


def valid_oid(value):
    return bool(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) and value.strip("0"))


STAGES = {"mtw:verify:stage-1", "mtw:verify:stage-2"}


def verification_stage(item):
    stages = tags(item) & STAGES
    return stages.pop()[-1] if len(stages) == 1 else None


def reviewed_revision(item):
    """Return the approved base and head only for the exact recorded review input."""
    reviewed = meta(item, "reviewed")
    parts = reviewed.split(":")
    if len(parts) != 4 or reviewed != meta(item, "review_input"):
        return None
    ticket, pr, base, head = parts
    if (
        not valid_ticket(ticket, "review")
        or not re.fullmatch(r"[1-9][0-9]*", pr)
        or pr != meta(item, "pr")
        or not valid_oid(base)
        or not valid_oid(head)
        or len(base) != len(head)
    ):
        return None
    return base, head


def _valid_remote_branch(item, remote_name):
    if re.fullmatch(r"fix/issue-" + re.escape(item["id"]) + r"(?:-after-[0-9]+)?", remote_name):
        return True
    raw_ws = meta(item, "issue_workspace")
    if not raw_ws:
        return False
    try:
        from issue_workspace import workspace_names
        expected = workspace_names(item, json.loads(raw_ws))["remote"]
    except (ValueError, TypeError, KeyError):
        return False
    return bool(re.fullmatch(re.escape(expected) + r"(?:-after-[1-9][0-9]*)?", remote_name))


def handoff_evidence(item, result):
    """Snapshot the fields that must remain unchanged through a resumable handoff."""
    ticket = meta(item, "ticket")
    review = reviewed_revision(item)
    owner = item.get("assignee_id")
    role = "review" if result == "approved" else "verify"
    remote_name = meta(item, "remote")
    if (
        not review
        or not owner
        or not valid_ticket(ticket, role, owner)
        or meta(item, "result") != f"{ticket}:{result}"
        or not _valid_remote_branch(item, remote_name)
    ):
        return None
    fields = ("pr", "remote", "review_input", "reviewed", "result")
    review_ticket = meta(item, "reviewed").split(":")[0]
    if result == "approved":
        if review_ticket != ticket:
            return None
    else:
        verified = meta(item, "verified").split(":")
        if len(verified) != 7 or review_ticket == ticket:
            return None
        assigned, pr, merged, tip, tree, stage, revisions = verified
        if (
            assigned != ticket
            or pr != meta(item, "pr")
            or stage != verification_stage(item)
            or not all(valid_oid(oid) and len(oid) == len(review[1]) for oid in (merged, tip, tree))
            or meta(item, "merged") != f"{pr}:{merged}"
        ):
            return None
        if stage == "1":
            base, head = review
            if (
                tip != merged
                or revisions != head
                or meta(item, "tested") != f"{pr}:{base}:{head}:{tree}"
            ):
                return None
            fields += ("tested",)
        elif revisions.split(",") != list(dict.fromkeys((merged, tip))):
            # Recovery may have no prior stage-1 result. Both published revisions
            # must have been exercised on this ticket, in order, once per SHA.
            return None
        fields += ("merged", "verified")
    return {key: meta(item, key) for key in fields}
