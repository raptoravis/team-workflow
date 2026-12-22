"""Distinct full-length Git IDs for approval and verification fixtures."""

BASE, HEAD, MERGED, TIP, TREE, OTHER = (c * 40 for c in "abcdef")


def approve(item, ticket="100.nonce.review.reviewer"):
    revision = f"{ticket}:42:{BASE}:{HEAD}"
    item["metadata"].update(
        mtw_pr="42",
        mtw_remote=f"fix/issue-{item['id']}",
        mtw_review_input=revision,
        mtw_reviewed=revision,
    )


def verify(item, tip=MERGED):
    metadata = item["metadata"]
    recovery = any(isinstance(label, dict) and label.get("name") == "mtw:verify:stage-2" for label in item.get("labels", []))
    stage = "2" if recovery else "1"
    tested = ",".join(dict.fromkeys((MERGED, tip))) if recovery else HEAD
    metadata.update(
        mtw_tested=f"42:{BASE}:{HEAD}:{TREE}",
        mtw_merged=f"42:{MERGED}",
        mtw_verified=f"{metadata['mtw_ticket']}:42:{MERGED}:{tip}:{TREE}:{stage}:{tested}",
    )
