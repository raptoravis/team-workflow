"""One supervised dispatcher per project. Keep state on durable local storage."""

import argparse
import json
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import human_guidance
from evidence import STAGES, handoff_evidence, valid_oid, valid_ticket, verification_stage
from multica_api import (
    InvalidMetadata,
    check_scope,
    cli,
    hydrate_instructions,
    issues,
    labels,
    load,
    meta,
    profile,
    put,
    tags,
)
from setup_workflow import INACTIVE, WORKFLOW_VERSION, git, matches_scope, repository_id

TERMINAL = {"failed", "completed", "cancelled", "canceled", "timed_out"}
OUTCOMES = {
    "qa": {"done"},
    "dev": {"review", "fail"},
    "review": {"approved", "reject", "outdated"},
    "verify": {"passed", "reject", "regression", "outdated"},
}
QUOTA = re.compile(
    r"\b429\b|quota[ _-]?(?:exceeded|exhausted)|insufficient[ _-]balance|rate[ _-]limit|usage limit",
    re.I,
)
OPEN_STATUSES = ("backlog", "todo", "in_progress", "in_review", "blocked")
REMOTE_ERRORS = (RuntimeError, ValueError, KeyError, AttributeError, OSError, subprocess.TimeoutExpired)
REJECTED = re.compile(
    r"\b(?:denied|forbidden|unauthorized|not allowed)\b|"
    r"\b(?:HTTP|status)[: ]+(?:400|401|403|422)\b",
    re.I,
)
CLAIM_GRACE = 120


def missing_issue(error, key):
    # A route, profile or proxy can also return HTTP 404. Only drop state when
    # the diagnostic identifies the missing resource as the issue we fetched.
    return bool(
        re.search(
            rf"(?:^|:|\b404)\s*issue(?:\s+{re.escape(key)})? not found[.!]?\s*$", str(error), re.I
        )
    )


def role_of(item):
    if (tags(item) & {"mtw:type:explore", "mtw:type:qa-session"}) and "mtw:type:bug" in tags(item):
        return None
    if tags(item) & {"mtw:type:explore", "mtw:type:qa-session"}:
        return "qa"
    if "mtw:type:bug" in tags(item):
        if "mtw:review:pending" in tags(item):
            return "review"
        if item["status"] == "in_review":
            owner = item.get("assignee_id")
            ticket = meta(item, "ticket")
            if owner and ticket.endswith("." + owner):
                # Approval can arrive before the run finishes, including on migrated issues.
                parts = ticket.split(".")
                if len(parts) == 4 and parts[2] in ("review", "verify"):
                    return parts[2]
                if meta(item, "reviewed").startswith(ticket + ":"):
                    return "review"  # old three-part ticket
            return "verify" if meta(item, "reviewed") else "review"
        return "dev"


def attempts(item):
    values = [int(tag.rsplit(":", 1)[1]) for tag in tags(item) if re.fullmatch(r"mtw:attempt:\d+", tag)]
    return max(values, default=0)


def ticket_state(item):
    try:
        ticket = meta(item, "ticket")
        return "consumed" if ticket and meta(item, "consumed") == ticket else "assigned"
    except InvalidMetadata:
        return "invalid"


def transition(item, role, result):
    evidence = None
    if result in {"approved", "passed"}:
        evidence = handoff_evidence(item, result)
        if not evidence:
            result = "human"
    count = attempts(item) + (result in {"fail", "reject", "regression"})
    status = "in_review" if role in {"review", "verify"} else "todo"
    add, remove = set(), {"mtw:quota-retry"}
    if result in {"done", "passed"}:
        status = "done"
    elif result in {"review", "approved"}:
        status = "in_review"
    elif result in {"fail", "reject", "regression", "outdated"}:
        status = "todo"
        if result == "regression":
            add.add("mtw:regression")
    elif result == "quota":
        add.add("mtw:quota-retry")
    if count >= 3 or result == "human":
        status = "blocked"
        add.add("mtw:need-human")
    if role != "qa":
        add.add(f"mtw:attempt:{min(count, 3)}")
        remove.update(f"mtw:attempt:{n}" for n in range(4))
        remove.update(STAGES)
        remove.add("mtw:review:pending")
        if status == "in_review":
            if result == "review" or (role == "review" and result != "approved"):
                add.add("mtw:review:pending")
            else:
                stage2 = result == "reverify" or (
                    role == "verify" and "mtw:verify:stage-2" in tags(item)
                )
                add.add("mtw:verify:stage-2" if stage2 else "mtw:verify:stage-1")
    return dict(
        role=role,
        evidence=evidence,
        status=status,
        add=sorted(add),
        remove=sorted(remove - add),
        result=result,
        owner=item.get("assignee_id"),
        original=item["status"],
        ticket=meta(item, "ticket"),
    )


def timestamp(value):
    if not isinstance(value, str) or not value:
        raise ValueError("Missing timestamp")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def target_tip(repo, config):
    if repository_id(repo) != config["repository"]:
        raise ValueError("Dispatcher origin differs from registered repository")
    ref = "refs/heads/" + config["branch"]
    output = git(repo, "ls-remote", "--refs", "origin", ref, timeout=60)
    sha, _, name = output.partition("\t")
    if name != ref or not valid_oid(sha):
        raise ValueError("Unable to confirm the current target branch")
    return sha


def outcome(item, role, history, now, seen_runs=None):
    if item.get("blocked_count"):
        return None
    ticket = meta(item, "ticket")
    try:
        start = int(ticket.split(".")[0])
    except ValueError:
        return "human"
    ordered = sorted(
        history,
        key=lambda r: timestamp(r["created_at"]) if isinstance(r, dict) and r.get("created_at") else 0,
        reverse=True,
    )
    if seen_runs is not None:
        run = next(
            (
                r
                for r in ordered
                if r["agent_id"] == item["assignee_id"] and r.get("id") not in seen_runs
            ),
            None,
        )
    else:
        run = next(
            (
                r
                for r in ordered
                if r["agent_id"] == item["assignee_id"] and timestamp(r["created_at"]) >= start
            ),
            None,
        )
    if run and run["status"] not in TERMINAL:
        return None
    report = meta(item, "result")
    if report.startswith(ticket + ":"):
        result = report[len(ticket) + 1 :]
        if result in {"approved", "passed"} and not handoff_evidence(item, result):
            return "human"
        return result if result in OUTCOMES[role] | {"quota", "human"} else "human"
    if run and QUOTA.search(str(run.get("error") or "")):
        return "quota"
    if run and run["status"] in {"failed", "timed_out", "cancelled", "canceled"}:
        return "retry"
    if run and run["status"] == "completed":
        finished = timestamp(run.get("completed_at") or run.get("updated_at") or run["created_at"])
        return "retry" if now - finished >= 60 else None
    last = max(start, timestamp(item["updated_at"]))
    return "retry" if now - last >= 2700 else None


def choose(pool, agents, online, busy, cooldown, now):
    active = [
        a
        for a in pool
        if (agent := agents.get(a))
        and not (agent.get("instructions") or "").startswith(INACTIVE)
        and agent["max_concurrent_tasks"] == 1
    ]
    if active and all(cooldown.get(a, {}).get("quota", 0) > now for a in active):
        return "human"
    for a in active:
        agent = agents[a]
        if (
            agent["status"] == "idle"
            and agent["runtime_id"] in online
            and a not in busy
            and max(cooldown.get(a, {}).values(), default=0) <= now
        ):
            return a


class Dispatcher:
    def __init__(self, config, file, apply):
        self.cfg, self.file, self.apply = config, file, apply
        self.state = (
            load(file)
            if file.exists()
            else {"cooldown": {}, "pending": {}, "retries": {}, "seen_runs": {}}
        )
        self.state.setdefault("cooldown", {})
        self.state.setdefault("pending", {})
        self.state.setdefault("retries", {})
        self.state.setdefault("seen_runs", {})
        self.claims = self.state.setdefault("claims", {})
        self.superseded = self.state.setdefault("superseded", {})
        self.verifications = self.state.setdefault("verifications", {})
        self.attention = self.state.setdefault("attention", {})
        self.waiting = {}
        self.pending = self.state["pending"]
        self.cooldown = self.state["cooldown"]
        self.seen_runs = self.state["seen_runs"]
        self.now = time.time()

    def save(self):
        if self.apply:
            for owner in list(self.cooldown):
                live = {k: v for k, v in self.cooldown[owner].items() if v > self.now}
                if live:
                    self.cooldown[owner] = live
                else:
                    del self.cooldown[owner]
            temp = self.file.with_suffix(".tmp")
            temp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
            temp.replace(self.file)

    def finish(self, item, role, result, *, human_reason=None):
        owner, key = item.get("assignee_id"), item["id"]
        if result == "quota" and owner:
            tz = ZoneInfo("Asia/Shanghai")
            reset = datetime.fromtimestamp(self.now, tz=timezone.utc).astimezone(tz).replace(
                hour=0, minute=5, second=0, microsecond=0
            )
            if reset.timestamp() <= self.now:
                reset += timedelta(days=1)
            self.cooldown.setdefault(owner, {})["quota"] = reset.timestamp()
        if result == "retry":
            if owner:
                self.cooldown.setdefault(owner, {})["retry"] = self.now + 2700
            retry = self.state["retries"].get(key, 0) + 1
            if retry >= 3:
                self.state["retries"].pop(key, None)
                result = "human"
                human_reason = "infrastructure_retry_exhausted"
            else:
                self.state["retries"][key] = retry
        else:
            self.state["retries"].pop(key, None)
        ticket = meta(item, "ticket")
        if ticket:
            self.seen_runs.pop(ticket, None)
        self.pending[key] = dict(transition(item, role, result), since=self.now)
        if human_reason:
            self.pending[key]["human_reason"] = human_reason
        self.save()
        self.settle(item)

    def in_scope(self, owner, role, agents=None):
        if owner not in self.cfg.get(role, []):
            return False
        if agents is None:
            agents = {a["id"]: a for a in cli("agent", "list")}
        agent = agents.get(owner)
        if agent:
            hydrate_instructions([agent], cli)
        return bool(
            agent
            and agent.get("max_concurrent_tasks") == 1
            and matches_scope(self.cfg, agent, role)
        )

    def owns_plan(self, item, plan):
        return (
            item["project_id"] == self.cfg["project"]
            and item.get("assignee_id") == plan["owner"]
            and meta(item, "ticket") == plan["ticket"]
            and item["status"] in (plan["original"], plan["status"], "blocked")
            and ("mtw:need-human" not in tags(item) or "mtw:need-human" in plan["add"])
        )

    def ready(self, item, plan):
        """Keep the durable plan while a blocker, scope drift or active run prevents handoff."""
        key, owner = item["id"], item.get("assignee_id")
        if not self.owns_plan(item, plan):
            self.waiting[key] = "ownership_changed"
            return False
        if item.get("blocked_count") or item["status"] == "blocked":
            self.waiting[key] = "blocked"
            return False
        if owner and not self.in_scope(owner, plan["role"]):
            self.waiting[key] = "agent_scope"
            print(key, "hold pending handoff: agent missing or out of scope", file=sys.stderr)
            return False
        if cli("issue", "runs", key, "--active"):
            self.waiting[key] = "active_run"
            return False
        if plan["result"] in {"approved", "passed"}:
            # Only our own resumable label removal may account for an absent
            # stage. A different or conflicting live stage is always a drift.
            stage = plan.get("clearing_stage")
            if stage and not tags(item) & STAGES:
                item = dict(item, labels=[*item["labels"], {"name": "mtw:verify:stage-" + stage}])
            try:
                actual = handoff_evidence(item, plan["result"])
            except InvalidMetadata:
                actual = None
            if (
                not actual
                or actual != plan.get("evidence")
                or "mtw:type:bug" not in tags(item)
                or bool(tags(item) & {"mtw:type:explore", "mtw:type:qa-session"})
                or (plan["result"] == "passed" and "mtw:review:pending" in tags(item))
            ):
                print(key, "handoff evidence changed, requesting manual review", file=sys.stderr)
                self.waiting[key] = "invalid_evidence"
                self.pending[key] = dict(transition(item, plan["role"], "human"), since=self.now)
                self.save()
                return False
        return True

    def _explain_block(self, item, plan):
        # Only retry the comment on a confirmed handoff. Never replay the update.
        if (item.get("project_id") != self.cfg["project"] or item.get("status") != "blocked"
                or item.get("assignee_id") != self.cfg["tech_lead"] or "mtw:need-human" not in tags(item)
                or meta(item, "ticket") != plan["ticket"] or meta(item, "consumed") != plan["ticket"]):
            return
        reason = plan.get("human_reason")
        if not reason:
            if plan["result"] != "human" or attempts(item) >= 3:
                reason = "transition_human:" + plan["role"] + ":" + plan["result"]
            elif plan["ticket"] and (item.get("metadata") or {}).get("mtw_result") == plan["ticket"] + ":human":
                reason = "worker_reported_human:" + plan["role"]
            else:
                reason = "uncertain_assignment"
        body = human_guidance.render(item.get("metadata") or {}, plan["ticket"], reason, legacy=True)
        human_guidance.post(cli, item["id"], plan["comment_id"], body)

    def settle(self, item):
        key = item["id"]
        plan = self.pending[key]
        print(key, plan["result"], "->", plan["status"], plan["add"], flush=True)
        if not self.apply:
            return
        try:
            fresh = cli("issue", "get", key)
        except RuntimeError as error:
            if missing_issue(error, key):
                print(key, "issue no longer exists, dropping pending action", file=sys.stderr)
                del self.pending[key]
                self.save()
                return
            raise
        owner = fresh.get("assignee_id")
        if ticket_state(fresh) == "invalid":
            # Even a manual reassignment would be unsafe without a readable
            # ticket. Preserve the remote issue and request local intervention.
            self.quarantine_identity(key, owner)
            return
        if "role" not in plan:
            # Pending actions saved by earlier dispatchers did not store the role.
            plan["role"] = next(
                (r for r in OUTCOMES if owner in self.cfg.get(r, [])), role_of(fresh)
            )
        human = "mtw:need-human" in plan["add"]
        if human and plan.get("comment_id") and fresh["status"] == "blocked" and owner == self.cfg["tech_lead"]:
            self._explain_block(fresh, plan)
        elif not self.owns_plan(fresh, plan):
            print(key, "ownership changed, dropping pending action")
        elif fresh["status"] == "done" and meta(fresh, "consumed") == plan["ticket"]:
            print(key, "completion already applied")
        elif plan.get("completion_submitted"):
            # A successful write followed by a manual reopen is indistinguishable
            # from a lost request. Never close again on this consumed ticket.
            self.attention[key] = dict(
                reason="completion_unknown", ticket=plan["ticket"], owner=owner, since=self.now
            )
            print(key, "completion unknown, check manually", file=sys.stderr)
        elif not self.ready(fresh, plan):
            return
        else:
            if human and "mtw:need-human" not in tags(fresh) and not plan.get("comment_id"):
                plan["comment_id"] = uuid.uuid4().hex
                self.save()
            if plan["result"] == "passed" and not plan.get("clearing_stage"):
                plan["clearing_stage"] = verification_stage(fresh)
                self.save()
            for tag in set(plan["add"]) - tags(fresh):
                if tag not in self.catalog:
                    raise RuntimeError(f"Missing required label {tag!r}")
                cli("issue", "label", "add", key, self.catalog[tag])
            for tag in set(plan["remove"]) & tags(fresh):
                if tag not in self.catalog:
                    continue
                cli("issue", "label", "remove", key, self.catalog[tag])
            current = cli("issue", "get", key)
            if current["status"] != fresh["status"] or not self.ready(current, plan):
                return
            # The saved pending plan can resume after a crash. Never consume the
            # same report again when a human later reopens or reassigns the issue.
            if plan["ticket"] and meta(current, "consumed") != plan["ticket"]:
                put(key, "consumed", plan["ticket"])
            moved = False
            if plan["result"] == "passed":
                tip = plan["evidence"]["verified"].split(":")[3]
                self.waiting[key] = "target_unavailable"
                source = Path(self.cfg.get("repo_dir") or self.file.parent.parent)
                moved = target_tip(source, self.cfg) != tip
                self.waiting.pop(key)
            current = cli("issue", "get", key)
            if current["status"] != fresh["status"] or not self.ready(current, plan):
                return
            if moved:
                print(key, "target advanced, requesting stage 2 again")
                self.pending[key] = dict(transition(current, "verify", "reverify"), since=self.now)
                self.save()
                return
            cmd = ["issue", "update", key, "--status", plan["status"], "--no-start"]
            if human:
                cmd.extend(["--assignee-id", self.cfg["tech_lead"]])
            if plan["status"] == "done":
                plan["completion_submitted"] = True
                self.save()
            cli(*cmd)
            if human and plan.get("comment_id"):
                self._explain_block(cli("issue", "get", key), plan)
            if not human and plan["status"] != "done" and owner:
                updated = cli("issue", "get", key)
                if updated.get("assignee_id") == owner:
                    if updated["status"] != plan["status"] or not self.ready(updated, plan):
                        return
                    cli("issue", "assign", key, "--unassign", "--no-start")
        del self.pending[key]
        self.save()

    def inspect(self, item, role, agents=None):
        key, owner = item["id"], item.get("assignee_id")
        if (
            item.get("blocked_count")
            or not self.in_scope(owner, role, agents)
            or item["status"] not in ("in_progress", "in_review")
        ):
            return
        ticket = meta(item, "ticket")
        if (
            not valid_ticket(ticket, role, owner)
            or meta(item, "consumed") == ticket
            or (len(ticket.split(".")) == 4 and ticket not in self.seen_runs)
        ):
            return  # Only legacy three-part tickets predate the durable run cursor.
        active = cli("issue", "runs", key, "--active")
        if active:
            for run in active:
                if (
                    run["agent_id"] == owner
                    and run["status"] in ("queued", "waiting_local_directory")
                    and self.now - timestamp(run["created_at"]) > 2700
                    and self.now - timestamp(item["updated_at"]) > 2700
                ):
                    print(key, "cancel stale queue entry", run["id"])
                    if self.apply:
                        cli("issue", "cancel-task", run["id"], "--issue", key)
            return  # wait for a terminal run before releasing
        history = cli("issue", "runs", key) or []
        fresh = cli("issue", "get", key)
        if (
            fresh.get("assignee_id") != owner
            or fresh.get("blocked_count")
            or fresh["project_id"] != self.cfg["project"]
            or role_of(fresh) != role
            or meta(fresh, "ticket") != ticket
            or meta(fresh, "consumed") == ticket
            or fresh["status"] != item["status"]
            or "mtw:need-human" in tags(fresh)
        ):
            return
        seen = set(self.seen_runs[ticket]) if ticket in self.seen_runs else None
        try:
            result = outcome(fresh, role, history, self.now, seen)
        except InvalidMetadata:
            # Ownership and the ticket have been checked independently above.
            # Damaged report fields must not permanently occupy a verifier.
            result = "human"
        if result:
            self.finish(fresh, role, result)

    def remember_assignment(self, item, ticket, prior):
        self.seen_runs[ticket] = prior
        if (
            valid_ticket(ticket, "verify", item.get("assignee_id"))
            and item.get("assignee_id") in self.cfg["verify"]
        ):
            self.verifications[item["id"]] = item["assignee_id"]

    def recover_superseded(self, item):
        """Reconcile an earlier timed-out write even after its replacement was confirmed."""
        key, owner = item["id"], item.get("assignee_id")
        history = self.superseded.get(key)
        if not history:
            return
        ticket = meta(item, "ticket")
        previous = history["agents"].get(owner)
        if (
            item["project_id"] != self.cfg["project"]
            or item["status"] in {"done", "cancelled"}
            or ticket == meta(item, "consumed")
            or (owner and owner != history["agent"] and not previous)
        ):
            del self.superseded[key]
            self.save()
            return
        if not previous:
            return
        if ticket == previous["ticket"]:
            # The replacement's metadata write never took effect.
            self.remember_assignment(item, ticket, previous["prior"])
            self.claims.pop(key, None)
            del self.superseded[key]
            self.save()
        elif (
            item["status"] != "blocked"
            and ticket == history["ticket"]
            and (owner != history["agent"] or not history["submitted"])
        ):
            # Both owners belong to our own uncertain writes. Do not invent
            # a matching ticket or accept a report on behalf of either run.
            print(
                key,
                "late assignment conflicts with replacement, requesting manual review",
                file=sys.stderr,
            )
            self.claims.pop(key, None)
            self.seen_runs.pop(ticket, None)
            self.pending[key] = dict(transition(item, history["role"], "human"), since=self.now)
            del self.superseded[key]
            self.save()

    def reconcile_claim(self, item, *, rejected=False):
        """Resolve a lost response from the remote assignment, including after restart."""
        key = item["id"]
        self.recover_superseded(item)
        if key not in self.claims:
            return
        attempt = self.claims[key]
        ticket = attempt.get("ticket")
        if not ticket:
            return
        agent = attempt["agent"]
        owner = item.get("assignee_id")
        if item["project_id"] != self.cfg["project"] or item["status"] in {"done", "cancelled"}:
            del self.claims[key]
        elif meta(item, "ticket") == ticket and owner == agent:
            self.remember_assignment(item, ticket, attempt["prior"])
            del self.claims[key]
        elif owner and owner != agent:
            # A different assignment superseded the attempted one.
            del self.claims[key]
        elif attempt.get("failed_agent"):
            # The grace period elapsed. Retain this one cursor until the ticket
            # is replaced, so a late success can still be recognized during backoff.
            return
        else:
            if not rejected:
                # A timeout can precede the server write. Neither the first negative
                # read nor elapsed time alone is enough to discard the run cursor.
                attempt.setdefault("confirm_after", self.now + CLAIM_GRACE)
                attempt["misses"] = attempt.get("misses", 0) + 1
                if self.now < attempt["confirm_after"] or attempt["misses"] < 3:
                    self.save()
                    return
                if cli("issue", "runs", key, "--active"):
                    return
            until = max(self.now + 60, attempt["until"])
            self.cooldown.setdefault(agent, {})["dispatch"] = until
            if rejected:
                self.claims[key] = dict(
                    failures=attempt["failures"], until=until, failed_agent=agent
                )
            else:
                attempt.update(until=until, failed_agent=agent)
        self.save()

    def claim(self, item, role, agent):
        key = item["id"]
        fresh = cli("issue", "get", key)
        if (
            fresh["project_id"] != self.cfg["project"]
            or fresh.get("assignee_id")
            or fresh["status"] != item["status"]
            or tags(fresh) != tags(item)
            or fresh.get("blocked_count")
            or cli("issue", "runs", key, "--active")
        ):
            return
        if agent == "human" or attempts(fresh) >= 3:
            reason = "failure_budget_exhausted" if attempts(fresh) >= 3 else "quota_exhausted"
            self.finish(fresh, role, "human", human_reason=reason)
            return
        print(key, "->", agent, flush=True)
        if self.apply:
            prior = [r["id"] for r in (cli("issue", "runs", key) or []) if r.get("id")]
            ticket = f"{int(time.time())}.{uuid.uuid4().hex}.{role}.{agent}"
            # A previously failed dispatch from older versions may still have a cursor.
            self.seen_runs.pop(meta(fresh, "ticket"), None)
            failures = min(6, self.claims.get(key, {}).get("failures", 0) + 1)
            old = self.claims.get(key, {})
            if old.get("ticket") or key in self.superseded:
                history = self.superseded.setdefault(key, {"agents": {}})
                if old.get("ticket"):
                    history["agents"][old["agent"]] = dict(ticket=old["ticket"], prior=old["prior"])
                history.update(ticket=ticket, agent=agent, role=role, submitted=False)
            self.claims[key] = dict(
                ticket=ticket,
                agent=agent,
                prior=prior,
                failures=failures,
                confirm_after=time.time() + CLAIM_GRACE,
                until=time.time() + min(1800, 60 * 2 ** (failures - 1)),
            )
            self.save()
            submitted = False
            rejected = False
            try:
                put(key, "ticket", ticket)
                fresh = cli("issue", "get", key)
                if (
                    fresh.get("assignee_id")
                    or fresh["project_id"] != self.cfg["project"]
                    or meta(fresh, "ticket") != ticket
                    or fresh["status"] != item["status"]
                    or tags(fresh) != tags(item)
                    or fresh.get("blocked_count")
                    or cli("issue", "runs", key, "--active")
                ):
                    return
                if key in self.superseded:
                    self.superseded[key]["submitted"] = True
                    self.save()
                submitted = True
                cli(
                    "issue",
                    "update",
                    key,
                    "--status",
                    "in_review" if role in {"review", "verify"} else "in_progress",
                    "--assignee-id",
                    agent,
                    "--pr-auto-complete",
                    "off",
                )
            except RuntimeError as error:
                rejected = bool(REJECTED.search(str(error)))
                raise
            finally:
                # If this read fails the durable attempt remains for the next tick.
                if submitted:
                    self.reconcile_claim(cli("issue", "get", key), rejected=rejected)
                else:
                    # A failed precondition or metadata write is not an agent failure.
                    self.claims[key] = (
                        old
                        if old.get("ticket")
                        else {k: self.claims[key][k] for k in ("failures", "until")}
                    )
                    self.save()

    def update_queue(self, queue, key, item):
        if item and item["project_id"] == self.cfg["project"] and item["status"] in OPEN_STATUSES:
            queue[key] = item
        else:
            queue.pop(key, None)

    def refresh_claims(self, queue):
        # A rejected replacement may have no current cursor, while an earlier
        # request can still succeed. Reconcile both against the same fresh read.
        for key in self.claims.keys() | self.superseded.keys():
            if not self.claims.get(key, {}).get("ticket") and key not in self.superseded:
                if key not in queue:
                    del self.claims[key]
                    self.save()
                continue
            try:
                current = cli("issue", "get", key)
            except REMOTE_ERRORS as error:
                if not missing_issue(error, key):
                    print(f"reconcile {key}: {error}", file=sys.stderr)
                    continue
                self.claims.pop(key, None)
                self.superseded.pop(key, None)
                queue.pop(key, None)
                self.save()
                continue
            self.update_queue(queue, key, current)
            try:
                self.reconcile_claim(current)
            except REMOTE_ERRORS as error:
                print(f"reconcile {key}: {error}", file=sys.stderr)

    def quarantine_identity(self, key, owner):
        plan = self.pending.pop(key, {})
        self.attention[key] = dict(
            reason="invalid_metadata", owner=owner, ticket=plan.get("ticket"), since=self.now
        )
        self.save()

    def refresh_reservations(self, queue):
        """A blocked issue, a moving page or a failed read cannot free Verify."""
        released = set()
        for key, item in queue.items():
            owner = item.get("assignee_id")
            if owner in self.cfg["verify"] and key not in self.verifications:
                self.verifications[key] = owner
                self.save()
        for key in set(self.verifications) | set(self.attention):
            owner = self.verifications.get(key)
            item = queue.get(key)
            if (
                item
                and owner
                and item.get("assignee_id") == owner
                and key not in self.attention
                and ticket_state(item) == "assigned"
            ):
                continue
            try:
                current = cli("issue", "get", key)
            except REMOTE_ERRORS as error:
                if not missing_issue(error, key):
                    print(f"hold {key}: {error}", file=sys.stderr)
                    continue
                current = None
            self.update_queue(queue, key, current)
            assigned = key in queue
            state = ticket_state(current) if assigned else None
            alert = self.attention.get(key)
            if alert and (
                not assigned
                or current.get("assignee_id") != alert["owner"]
                or (state != "invalid" and meta(current, "ticket") != alert["ticket"])
            ):
                del self.attention[key]
                self.save()
            verifier = assigned and current.get("assignee_id") in self.cfg["verify"]
            if verifier and state == "invalid":
                if key not in self.attention or key in self.pending:
                    self.quarantine_identity(key, current["assignee_id"])
            elif verifier and (key in self.pending or state == "assigned"):
                if owner != current["assignee_id"]:
                    self.verifications[key] = current["assignee_id"]
                    self.save()
                continue
            if not owner:
                continue
            if current:
                try:
                    if cli("issue", "runs", key, "--active"):
                        continue
                except REMOTE_ERRORS as error:
                    print(f"hold verification {key}: {error}", file=sys.stderr)
                    continue
            del self.verifications[key]
            if verifier:
                released.add(key)
            self.save()
        return released

    def report_health(self, summary, queue):
        def age(start):
            return max(0, int(self.now - start))

        stale = {}
        for key, item in queue.items():
            if not item.get("assignee_id"):
                continue
            try:
                ticket = meta(item, "ticket")
                if ticket and ticket != meta(item, "consumed"):
                    elapsed = age(int(ticket.partition(".")[0]))
                    if elapsed >= 2700:
                        stale[key] = elapsed
            except (ValueError, OverflowError):
                continue
        health = dict(
            pending={
                key: dict(
                    wait_seconds=age(plan.get("since", self.now)),
                    reason=self.waiting.get(key, plan["result"]),
                )
                for key, plan in self.pending.items()
            },
            uncertain={
                key: dict(
                    agent=claim["agent"],
                    misses=claim.get("misses", 0),
                    retrying=bool(claim.get("failed_agent")),
                )
                for key, claim in self.claims.items()
                if claim.get("ticket")
            },
            attention={key: alert["reason"] for key, alert in self.attention.items()},
            blocked=[
                k for k, i in queue.items() if i.get("blocked_count") or i["status"] == "blocked"
            ],
            verification_holders=list(self.verifications),
            unconsumed_seconds=stale,
        )
        print(
            json.dumps({"time": int(self.now), "queue": dict(summary), "health": health}),
            flush=True,
        )

    def tick(self):
        if self.cfg.get("workflow_version") != WORKFLOW_VERSION:
            raise ValueError("请更新节点并重新生成 team.json")
        check_scope(self.cfg)
        self.now = time.time()
        self.catalog = labels()
        agents = {x["id"]: x for x in cli("agent", "list")}
        configured_ids = {aid for role in ("qa", "dev", "review", "verify") for aid in self.cfg.get(role, ())}
        hydrate_instructions(agents.values(), cli, predicate=lambda a: a.get("id") in configured_ids)
        online = {r["id"] for r in cli("runtime", "list") if r["status"] == "online"}
        queue = {i["id"]: i for i in issues(self.cfg["project"], ",".join(OPEN_STATUSES))}
        self.refresh_claims(queue)
        released = self.refresh_reservations(queue)
        roles = {}
        for key, item in queue.items():
            try:
                role = role_of(item)
                if role:
                    fields = ["ticket", "consumed"]
                    if not item.get("assignee_id"):
                        fields.extend(
                            (
                                "review_input",
                                "reviewed",
                                "tested",
                                "verified",
                                "result",
                                "pr",
                                "remote",
                                "merged",
                            )
                        )
                    for field in fields:
                        meta(item, field)
                    attempts(item)
                    roles[key] = role
            except (ValueError, KeyError, TypeError) as error:
                print(f"skip {key}: {error}", file=sys.stderr)
        summary = Counter(queue[k]["status"] for k in roles)
        summary["human"] = sum("mtw:need-human" in tags(queue[k]) for k in roles)
        summary["cooling"] = sum(
            max(v.values(), default=0) > self.now for v in self.cooldown.values()
        )
        busy = {i.get("assignee_id") for k, i in queue.items() if k not in released}
        uncertain = {
            k for k, c in self.claims.items() if c.get("ticket") and not c.get("failed_agent")
        }
        busy.update(self.claims[k]["agent"] for k in uncertain)
        handled = set(self.pending) | uncertain | set(self.attention)
        for key in list(self.pending):
            try:
                self.settle({"id": key})
            except REMOTE_ERRORS as error:
                self.waiting.setdefault(key, "remote_error")
                print(f"settle {key}: {error}", file=sys.stderr)
        busy.update(plan["owner"] for plan in self.pending.values())
        candidates = []
        for key, item in queue.items():
            role = roles.get(key)
            if key in handled or not role or "mtw:need-human" in tags(item):
                continue
            if item.get("assignee_id"):
                try:
                    self.inspect(item, role, agents)
                except REMOTE_ERRORS as error:
                    self.waiting.setdefault(key, "remote_error")
                    print(f"inspect {key}: {error}", file=sys.stderr)
            elif not item.get("blocked_count") and (
                item["status"] == "todo"
                or (item["status"] == "in_review" and role in {"review", "verify"})
            ) and not set(self.cfg.get("excluded_labels", [])).intersection(tags(item)):
                candidates.append((item, role))
        pools = {}
        for role in OUTCOMES:
            pools[role] = []
            for agent_id in self.cfg.get(role, []):
                if self.in_scope(agent_id, role, agents):
                    pools[role].append(agent_id)
                else:
                    print(
                        f"skip {role} agent {agent_id}: missing or scope mismatch", file=sys.stderr
                    )
        for item, role in sorted(candidates, key=lambda pair: pair[0]["created_at"]):
            attempt = self.claims.get(item["id"], {})
            failed = attempt.get("failed_agent")
            if not failed and attempt.get("until", 0) > self.now:
                continue
            # Serialize verification across machines. Other verifiers are failover capacity.
            if role == "verify" and (self.verifications or busy.intersection(self.cfg["verify"])):
                continue
            pool = pools[role]
            if failed in pool:
                # Prefer the next configured node even if the scheduler slept past cooldown.
                start = pool.index(failed) + 1
                pool = pool[start:] + pool[:start]
            agent = (
                "human"
                if attempts(item) >= 3
                else choose(
                    pool,
                    agents,
                    online,
                    busy,
                    self.cooldown,
                    self.now,
                )
            )
            if agent:
                if agent != "human":
                    busy.add(agent)
                try:
                    self.claim(item, role, agent)
                except REMOTE_ERRORS as error:
                    print(f"claim {item['id']}: {error}", file=sys.stderr)
        self.report_health(summary, queue)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--interval", type=int, default=0, help="Seconds, zero runs once")
    parser.add_argument("--profile", help="Multica CLI profile name")
    args = parser.parse_args()
    if args.apply or args.interval:
        parser.error("External dispatch execution is retired; use the native Multica Dispatch Agent and Autopilot")
    if args.profile:
        profile.set(args.profile)
    config = load(args.config)
    name = str(uuid.UUID(config["project"]))
    file = args.config.resolve().parent / f"dispatch-{name}.json"
    lock = None
    if args.apply:
        import sqlite3

        lock = sqlite3.connect(file.with_suffix(".lock"), timeout=0, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
    try:
        while True:
            try:
                Dispatcher(config, file, args.apply).tick()
            except REMOTE_ERRORS as error:
                if args.interval <= 0:
                    raise
                print(error, file=sys.stderr)
            if args.interval <= 0:
                break
            time.sleep(args.interval)
    finally:
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    main()
