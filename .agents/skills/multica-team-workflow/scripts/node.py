"""Commands used by the rendered node instructions."""

import argparse
import re
import uuid
from pathlib import Path

from checks import load_checks
from native_contract import scope_digest
from dispatcher import role_of
from evidence import reviewed_revision, valid_ticket, verification_stage
from gate import clean, prepare, review_revision, verify, view
from multica_api import check_scope, cli, enqueue, hydrate_instructions, load, meta, put, tags
from setup_workflow import git, worktree, repository_id, matches_scope


def owned(key, config, role, agent, ticket=None):
    item = cli("issue", "get", key)
    actual = meta(item, "ticket")
    if (
        item["project_id"] != config["project"]
        or item["assignee_id"] != agent
        or not valid_ticket(actual, role, agent)
        or item.get("blocked_count")
        or meta(item, "consumed") == actual
        or (ticket and ticket != actual)
        or "mtw:need-human" in tags(item)
        or role_of(item) != role
        or item["status"] != ("in_review" if role in {"review", "verify"} else "in_progress")
        or meta(item, "result").startswith(actual + ":")
    ):
        raise ValueError("No active assignment for this node")
    return item


def fix_branch(item):
    merged = meta(item, "merged").split(":")[0]
    return (
        "fix/issue-" + str(uuid.UUID(item["id"])) + ("-after-" + str(int(merged)) if merged else "")
    )


def resolve_agent(config, node, name):
    agent_id = node.get("agent_id")
    owner = config.get("owner")
    runtime = config.get("bindings", {}).get(name)
    candidates = [
        a
        for a in cli("agent", "list")
        if a["name"] == name
        and (not agent_id or a["id"] == agent_id)
        and (not owner or a.get("owner_id") == owner)
        and (not runtime or a.get("runtime_id") == runtime)
    ]
    hydrate_instructions(candidates, cli)
    matches = [
        a["id"]
        for a in candidates
        if matches_scope(config, a, node["role"][:-3].lower())
    ]
    if len(matches) != 1:
        raise ValueError(f"Unable to uniquely resolve active registered agent {name!r}")
    return matches[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("name")
    parser.add_argument(
        "action",
        choices=[
            "intake",
            "start",
            "bug",
            "review",
            "approve",
            "verify",
            "done",
            "fail",
            "human",
            "quota",
            "reject",
        ],
    )
    parser.add_argument("issue", nargs="?")
    parser.add_argument("--title")
    parser.add_argument("--file", type=Path)
    parser.add_argument("--pr", type=int)
    parser.add_argument("--merge", action="store_true")
    args = parser.parse_args()
    config = load(args.manifest)
    check_scope(config)
    nodes = [a for a in config["agents"] if a["agent_name"] == args.name]
    if len(nodes) != 1:
        raise ValueError(f"Node {args.name!r} not found in manifest {args.manifest}")
    node = nodes[0]
    agent = resolve_agent(config, node, args.name)
    role = node["role"][:-3].lower()
    branch = config["branch"]
    action = args.action
    repo = Path(node["working_directory"])
    if action not in ("human", "quota"):
        if not repo.is_dir():
            raise ValueError("Missing worktree")
        source = Path(config.get("repo_dir") or args.manifest.resolve().parents[1])
        worktree(source, repo, "refs/remotes/origin/" + branch)
        if repository_id(repo) != config["repository"]:
            raise ValueError("Git origin differs from registered repository")
    if action == "intake" and role == "qa" and not args.issue:
        from datetime import datetime

        enqueue(
            config["project"],
            True,
            datetime.now().isoformat(timespec="minutes"),
            "按 QA 节点说明执行探索测试并记录覆盖范围。",
            scope=scope_digest(config),
        )
        return
    if not args.issue:
        parser.error("Issue required")
    item = owned(args.issue, config, role, agent)
    key, ticket = item["id"], meta(item, "ticket")

    def check():
        if resolve_agent(config, node, args.name) != agent:
            raise ValueError("Node changed during assignment")
        current = owned(key, config, role, agent, ticket)
        if (
            role == "verify"
            and action not in {"human", "quota"}
            and (
                not verification_stage(current)
                or verification_stage(current) != verification_stage(item)
            )
        ):
            raise ValueError("Verification stage changed during assignment")
        if role in {"review", "verify"} and any(
            meta(current, k) != meta(item, k) for k in ("pr", "remote", "review_input", "reviewed")
        ):
            raise ValueError("PR changed during verification")

    if action == "start" and role in ("qa", "dev"):
        prepare(
            repo,
            branch,
            fix_branch(item) if role == "dev" else None,
            node.get("local_name", args.name),
        )
        return
    if role == "qa" and action == "bug" and args.title and args.file:
        enqueue(config["project"], False, args.title, args.file.read_text(encoding="utf-8-sig"),
                scope=scope_digest(config))
        return
    if role == "dev" and action == "review" and args.pr and args.pr > 0:
        pr, remote = str(args.pr), fix_branch(item)
        info = view(repo, pr, branch, remote)
        if (
            info["state"] != "OPEN"
            or git(repo, "status", "--porcelain")
            or git(repo, "rev-parse", "HEAD") != info["headRefOid"]
        ):
            raise ValueError("Push the clean tested revision first")
        check()
        put(key, "remote", remote)
        put(key, "pr", pr)
        put(key, "reviewed", "")
    elif role == "review" and action in ("start", "approve", "reject"):
        remote = meta(item, "remote")
        if (
            not re.fullmatch(f"fix/issue-{uuid.UUID(key)}(?:-after-[0-9]+)?", remote)
            or not meta(item, "pr").isdigit()
        ):
            raise ValueError("Expected a linked issue PR")
        snapshot, head = review_revision(repo, branch, item, remote)
        if action == "start":
            clean(repo)
            git(repo, "checkout", "--detach", head)
            check()
            put(key, "review_input", snapshot)
            print("Review revision:", snapshot)
            return
        if snapshot != meta(item, "review_input"):
            raise ValueError("PR or base changed. Restart review.")
        clean(repo)
        if git(repo, "rev-parse", "HEAD") != head:
            raise ValueError("Review checkout does not match PR head")
        check()
        if action == "approve":
            put(key, "reviewed", snapshot)
            action = "approved"
        put(key, "result", ticket + ":" + action)
        print("Reported", action)
        return
    elif role == "verify" and action in ("verify", "reject"):
        remote = meta(item, "remote")
        if (
            not re.fullmatch(f"fix/issue-{uuid.UUID(key)}(?:-after-[0-9]+)?", remote)
            or not meta(item, "pr").isdigit()
            or not verification_stage(item)
        ):
            raise ValueError("Expected a linked issue PR and verification stage")
        if action == "reject":
            snapshot, _ = review_revision(repo, branch, item, remote)
            if (
                not reviewed_revision(item)
                or snapshot.partition(":")[2] != meta(item, "reviewed").partition(":")[2]
            ):
                action = "outdated"
        else:
            commands = load_checks(args.manifest)
            action = verify(repo, branch, item, remote, commands, check, args.merge)
            if not action:
                return
    elif (role, action) not in {("qa", "done"), ("dev", "fail")} and action not in (
        "human",
        "quota",
    ):
        parser.error("Action not allowed for this role or missing arguments")
    check()
    put(key, "result", ticket + ":" + action)
    print("Reported", action)


if __name__ == "__main__":
    main()
