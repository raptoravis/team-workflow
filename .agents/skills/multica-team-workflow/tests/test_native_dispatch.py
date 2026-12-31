import base64
import argparse
import copy
import json
import sys
import io as streams
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import native
import native_dispatch as nd
from native_autopilots import legacy_specs, rule_specs
from native_contract import (
    BOT_PAUSE_PREFIX,
    BRANCH_CI_MARKER,
    CI_MARKER,
    CI_REPAIR_LABEL,
    CONTROL_LABEL,
    DELIVERY_MARKER,
    MERGE_SLOT_KEY,
    MERGE_SLOT_MARKER,
    QA_BUG_SOURCE_LABEL,
    control_description,
    scope_digest,
)
from setup_workflow import ROOT, WORKFLOW_VERSION, scope_marker


SHA_BASE = "a" * 40
SHA_TIP = "b" * 40
SHA_COMMIT = "c" * 40
SHA_MERGED = "d" * 40
SHA_TREE = "e" * 40


class GitHubFileReadTests(unittest.TestCase):
    def test_transient_file_read_is_retried_but_permanent_error_is_not(self):
        runner = nd.NativeDispatcher.__new__(nd.NativeDispatcher)
        runner.repo = "owner/repo"
        response = {"type": "file", "content": base64.b64encode(b'{"ok":true}').decode()}
        with patch.object(nd.time, "sleep"), patch.object(nd.DispatcherIO, "gh", side_effect=[RuntimeError("network EOF"), response]) as gh:
            runner.io = nd.DispatcherIO()
            self.assertEqual(runner._gh_read_file_at_sha(SHA_TIP, "catalog.json"), {"ok": True})
            self.assertEqual(gh.call_count, 2)
        with patch.object(nd.DispatcherIO, "gh", side_effect=RuntimeError("HTTP 404")) as gh:
            with self.assertRaisesRegex(RuntimeError, "404"):
                runner._gh_read_file_at_sha(SHA_TIP, "catalog.json")
            self.assertEqual(gh.call_count, 1)


class FakeIO:
    def __init__(self, config, *, now=None):
        self.config = config
        self.scope = config["native_scope"]
        self.now_dt = now or datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
        self.calls = []
        self.gh_calls = []
        self.labels = [
            {"id": f"lbl-{name}", "name": name, "resource_type": "issue"}
            for name in (
                "mtw:type:dispatch-control",
                "mtw:type:explore",
                "mtw:type:qa-session",
                "mtw:type:bug",
                "mtw:type:optimization",
                "mtw:type:feature",
                "mtw:type:testcase",
                "mtw:type:catalog",
                "mtw:type:ci-repair",
                "mtw:type:pr",
                "mtw:source:qabot",
                "mtw:source:issuebot",
                "mtw:source:testbot",
                "mtw:source:verifybot",
                "mtw:intake:pending",
                "mtw:review:pending",
                "mtw:verify:stage-1",
                "mtw:verify:deliver",
                "mtw:verify:ci",
                "mtw:verify:stage-2",
                "mtw:merge:pending",
                "mtw:need-human",
                "mtw:route:creator",
                "mtw:regression",
                "mtw:attempt:0",
                "mtw:attempt:1",
                "mtw:attempt:2",
                "mtw:attempt:3",
            )
        ]
        self.runtimes = [
            {"id": "rt-1", "daemon_id": "daemon-1", "provider": "antigravity", "status": "online", "owner_id": "owner-1"}
        ]
        ws_marker = 'MTW_ISSUE_WORKSPACE {"root":"/wt","common_dir":"/repo/.git"}'
        self.agents = []
        for role in ("qa", "dev", "review", "verify"):
            aid = f"agent-{role}"
            name = f"mtw:{role.capitalize()}-u"
            lines = [
                "MTW_NATIVE_WORKER 1",
                "MTW_NATIVE_LABEL_PREFIX mtw:",
                "MTW_NATIVE_QA_FINDINGS 1",
                "MTW_NATIVE_CONCURRENCY 3",
                scope_marker(dict(config, workflow_version=WORKFLOW_VERSION), name, role),
            ]
            if role == "qa":
                lines.append("MTW_NATIVE_QA_BUDGET 3")
                lines.append("MTW_NATIVE_QA_REFACTOR 1")
                lines.append("MTW_NATIVE_QA_SWEEP 1")
            else:
                lines.extend([
                    "MTW_NATIVE_ISSUE_WORKTREE 1",
                    DELIVERY_MARKER,
                    BRANCH_CI_MARKER,
                    ws_marker,
                ])
            if role == "verify":
                lines.extend([
                    CI_MARKER,
                    MERGE_SLOT_MARKER,
                    "MTW_VERIFY_DELIVERY allow",
                    "MTW_VERIFY_MERGE allow",
                    'MTW_VERIFY_OPTIMIZATION {"commit":"allow","push":"allow","merge":"allow"}',
                    "MTW_VERIFY_BRANCH_CI auto",
                ])
            self.agents.append({
                "id": aid,
                "name": name,
                "runtime_id": "rt-1",
                "status": "idle",
                "max_concurrent_tasks": 3,
                "instructions": "\n".join(lines),
            })

        specs = dict(legacy_specs(config), **rule_specs(config))
        self.autopilots = {}
        self.ap_runs = {}
        for lane in ("dev", "qa", "qa_handoff"):
            ap_id = f"ap-{lane}"
            self.autopilots[ap_id] = {
                "id": ap_id,
                "workspace_id": config["workspace"],
                "project_id": config["project"],
                "title": specs[lane]["title"],
                "description": specs[lane]["prompt"],
                "execution_mode": "run_only",
                "assignee_id": config["dispatcher_agent"],
                "status": "active",
            }
            self.ap_runs[ap_id] = [
                {
                    "id": f"aprun-{lane}-1",
                    "autopilot_id": ap_id,
                    "status": "completed",
                    "created_at": (self.now_dt - timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            ]

        self.issues = {
            config["control_issue"]: {
                "id": config["control_issue"],
                "identifier": "BMTX-4",
                "project_id": config["project"],
                "status": "cancelled",
                "assignee_id": None,
                "blocked_count": 0,
                "description": control_description(self.scope),
                "labels": [{"id": "lbl-mtw:type:dispatch-control", "name": CONTROL_LABEL}],
                "metadata": {
                    "mtw_native_scope": self.scope,
                    "mtw_dispatcher_id": config["dispatcher_agent"],
                    "mtw_native_version": "1",
                    "mtw_native_ci_heartbeat": self.now_dt.isoformat(),
                },
            }
        }
        self.runs = {}
        self.comments = {}
        self.agent_tasks = {a["id"]: [] for a in self.agents}
        self.gh_responses = {}
        self._seq = 100

    def now(self):
        return self.now_dt

    def add_issue(self, iid, *, status="todo", priority="none", assignee=None, creator_type="agent", creator_id="agent-qa",
                  labels=(), metadata=None, title="Issue", description=""):
        self.issues[iid] = {
            "id": iid,
            "identifier": iid.upper(),
            "project_id": self.config["project"],
            "status": status,
            "priority": priority,
            "assignee_id": assignee,
            "assignee_type": "agent" if assignee else None,
            "creator_type": creator_type,
            "creator_id": creator_id,
            "blocked_count": 0,
            "created_at": "2026-12-18T10:00:00Z",
            "updated_at": "2026-12-18T10:00:00Z",
            "title": title,
            "description": description,
            "labels": [{"id": f"lbl-{name}", "name": name} for name in labels],
            "metadata": dict(metadata or {}),
        }
        self.runs.setdefault(iid, [])
        return self.issues[iid]

    def cli(self, *args, stdin=None, json_output=True):
        self.calls.append(args)
        cmd = args[:2]
        if cmd == ("label", "list"):
            return copy.deepcopy(self.labels)
        if cmd == ("agent", "list"):
            return copy.deepcopy(self.agents)
        if cmd == ("runtime", "list"):
            return copy.deepcopy(self.runtimes)
        if cmd == ("agent", "tasks"):
            return {"tasks": copy.deepcopy(self.agent_tasks.get(args[2], [])), "has_more": False}
        if cmd == ("autopilot", "list"):
            rows = list(self.autopilots.values())
            return {"autopilots": copy.deepcopy(rows), "total": len(rows)}
        if cmd == ("autopilot", "get"):
            return {"autopilot": copy.deepcopy(self.autopilots[args[2]])}
        if cmd == ("autopilot", "update"):
            self.autopilots[args[2]]["status"] = args[args.index("--status") + 1]
            return copy.deepcopy(self.autopilots[args[2]])
        if cmd == ("autopilot", "runs"):
            rows = self.ap_runs.get(args[2], [])
            return {"runs": copy.deepcopy(rows), "total": len(rows)}
        if cmd == ("issue", "get"):
            return copy.deepcopy(self.issues[args[2]])
        if cmd == ("issue", "list"):
            inc_closed = "--include-closed" in args
            allowed = set(args[args.index("--status") + 1].split(",")) if "--status" in args else None
            fields = set(args[args.index("--fields") + 1].split(",")) if "--fields" in args else None
            rows = []
            for item in self.issues.values():
                if not inc_closed and allowed and item["status"] not in allowed:
                    continue
                row = copy.deepcopy(item)
                if fields is not None:
                    row = {k: v for k, v in row.items() if k in fields}
                rows.append(row)
            return {"issues": rows, "has_more": False}
        if cmd == ("issue", "runs"):
            rows = self.runs.get(args[2], [])
            if "--active" in args:
                rows = [r for r in rows if r["status"] not in nd.RUN_TERMINAL]
            return copy.deepcopy(rows)
        if args[:3] == ("issue", "comment", "list"):
            return copy.deepcopy(list(self.comments.get(args[3], {}).values()))
        if args[:3] == ("issue", "comment", "add"):
            iid = args[3]
            key = args[args.index("--idempotency-key") + 1]
            return self.comments.setdefault(iid, {}).setdefault(key, dict(id=key, issue_id=iid, content=stdin))
        if cmd == ("issue", "metadata") and args[2] == "set":
            iid = args[3]
            key = args[args.index("--key") + 1]
            val = args[args.index("--value") + 1]
            self.issues[iid]["metadata"][key] = val
            return copy.deepcopy(self.issues[iid]["metadata"])
        if cmd == ("issue", "metadata") and args[2] == "delete":
            iid = args[3]
            key = args[args.index("--key") + 1]
            self.issues[iid]["metadata"].pop(key, None)
            return {}
        if cmd == ("issue", "label") and args[2] == "add":
            iid, lid = args[3], args[4]
            name = next(label["name"] for label in self.labels if label["id"] == lid)
            if not any(label["name"] == name for label in self.issues[iid]["labels"]):
                self.issues[iid]["labels"].append({"id": lid, "name": name})
            return {}
        if cmd == ("issue", "label") and args[2] == "remove":
            iid, lid = args[3], args[4]
            self.issues[iid]["labels"] = [label for label in self.issues[iid]["labels"] if label["id"] != lid]
            return {}
        if cmd == ("issue", "status"):
            self.issues[args[2]]["status"] = args[3]
            return copy.deepcopy(self.issues[args[2]])
        if cmd == ("issue", "update"):
            return copy.deepcopy(self.issues[args[2]])
        if cmd == ("issue", "assign"):
            iid = args[2]
            if "--unassign" in args:
                self.issues[iid]["assignee_id"] = None
                return {}
            to_id = args[args.index("--to-id") + 1]
            self.issues[iid]["assignee_id"] = to_id
            if "--no-start" not in args:
                self._seq += 1
                rid = f"run-{self._seq}"
                self.runs.setdefault(iid, []).append({
                    "id": rid,
                    "agent_id": to_id,
                    "status": "running",
                    "created_at": self.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                })
            return {}
        if cmd == ("issue", "create"):
            self._seq += 1
            iid = f"issue-{self._seq}"
            title = args[args.index("--title") + 1]
            status = args[args.index("--status") + 1]
            prio = args[args.index("--priority") + 1] if "--priority" in args else "none"
            self.add_issue(iid, status=status, priority=prio, creator_id=self.config["dispatcher_agent"], title=title, description=stdin or "")
            self.issues[iid]["created_at"] = self.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            self.issues[iid]["updated_at"] = self.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            return copy.deepcopy(self.issues[iid])
        raise AssertionError(f"Unexpected CLI call: {args}")

    def gh(self, *args, parse_json=True):
        self.gh_calls.append(args)
        for key, value in self.gh_responses.items():
            if isinstance(key, tuple) and args[:len(key)] == key:
                return copy.deepcopy(value)
            if isinstance(key, str) and any(key in str(a) for a in args):
                return copy.deepcopy(value)
        # Existing-ticket dispatch now rechecks the catalog's archive policy.
        # This fixture defaults to a published catalog with no retired features.
        if args == ("api", f"repos/{self.config['repository'].removeprefix('github.com/')}/git/ref/heads/{self.config['branch']}"):
            return dict(object=dict(sha=SHA_TIP))
        if len(args) == 2 and "/contents/.mtw/features/index.json?ref=" in args[1]:
            doc = dict(format="mtw-features-v1", scope=self.scope, repository=self.config["repository"],
                       branch=self.config["branch"], head=SHA_BASE, categories={})
            return dict(type="file", content=base64.b64encode(json.dumps(doc).encode()).decode())
        raise AssertionError(f"Unexpected gh call: {args}")


def merge_trees(io, original, ours, theirs, merged, *, squash=False, nested=False):
    """Model immutable Git objects, with the target moving again after the merge."""
    target = "1" * 40
    parents = [{"sha": target}] if squash else [{"sha": target}, {"sha": SHA_COMMIT}]
    for sha in (SHA_COMMIT, target):
        io.gh_responses[f"compare/{SHA_BASE}...{sha}"] = {"status": "ahead"}
    for idx, (sha, tree, entries) in enumerate([
        (SHA_BASE, "2" * 40, original), (SHA_COMMIT, SHA_TREE, ours),
        (target, "3" * 40, theirs), (SHA_MERGED, "4" * 40, merged),
    ]):
        io.gh_responses[("api", f"repos/org/repo/git/commits/{sha}")] = {
            "sha": sha, "tree": {"sha": tree}, "parents": parents if sha == SHA_MERGED else [],
        }
        if nested:
            child = str(5 + idx) * 40
            io.gh_responses[f"git/trees/{tree}"] = dict(
                sha=tree, truncated=False, tree=[dict(path="src", type="tree", mode="040000", sha=child)])
            tree = child
        io.gh_responses[f"git/trees/{tree}"] = dict(
            sha=tree, truncated=False,
            tree=[dict(path=name, type="blob", mode="100644", sha=oid * 40) for name, oid in entries.items()],
        )


def make_config():
    base = dict(
        workspace="ws-1",
        project="proj-1",
        repository="github.com/org/repo",
        branch="dev",
        tech_lead="lead-1",
        merge_policy="auto",
        ci_mode="configured",
        ci_checks=["Skill validation"],
        control_issue="ctrl-1",
        dispatcher_agent="agent-dispatch",
        excluded_labels=["ai-fix"],
        qa_origin_agent_ids=["agent-qa"],
        issue_origin_agent_ids=["agent-issue"],
        ci_workers={"agent-dev": "dev", "agent-review": "review", "agent-verify": "auto"},
        pools={
            role: [{"id": f"agent-{role}", "runtime_id": "rt-1", "name": f"mtw:{role.capitalize()}-u", "max_concurrent_tasks": 3}]
            for role in ("qa", "dev", "review", "verify")
        },
    )
    base["native_scope"] = scope_digest(base)
    return base


class NativeDispatchTests(unittest.TestCase):
    def test_legacy_migration_fence_waits_read_only_then_allows_the_next_pass(self):
        config = make_config()
        config.update(owner="owner", legacy_run_fence=[dict(autopilot_id="ap-qa", run_ids=["legacy-qa"])])
        io = FakeIO(config)
        io.autopilots["ap-qa"].update(created_by_id="owner", created_by_type="member")
        io.ap_runs["ap-qa"] = [dict(id="legacy-qa", autopilot_id="ap-qa", status="queued")]
        for status in ("queued", "running", "unknown"):
            with self.subTest(status=status):
                io.ap_runs["ap-qa"][0]["status"] = status
                before = copy.deepcopy((io.issues, io.ap_runs))
                runner = nd.NativeDispatcher(config, mode="dev", io=io)
                self.assertEqual(runner.run()["exit_reason"], "legacy_runs_pending")
                self.assertEqual(runner.writes, 0)
                self.assertEqual((io.issues, io.ap_runs), before)
        io.ap_runs["ap-qa"].clear()
        self.assertEqual(nd.NativeDispatcher(config, mode="dev", io=io).run()["exit_reason"], "legacy_runs_pending")
        io.ap_runs["ap-qa"] = [dict(id="legacy-qa", autopilot_id="ap-qa", status="completed"),
                               dict(id="new-qa", autopilot_id="ap-qa", status="running")]
        # A later new-protocol Run on the same rule must not perpetuate the old fence.
        io.issues[config["control_issue"]]["metadata"]["mtw_native_operator_hold"] = "manual"
        runner = nd.NativeDispatcher(config, mode="dev", io=io)
        self.assertEqual(runner.run()["exit_reason"], "operator_hold")
        self.assertEqual(runner.writes, 0)

    def test_legacy_migration_fence_rejects_rule_ownership_drift_without_writes(self):
        config = make_config()
        config.update(owner="owner", legacy_run_fence=[dict(autopilot_id="ap-qa", run_ids=["legacy-qa"])])
        io = FakeIO(config)
        io.autopilots["ap-qa"].update(created_by_id="other", created_by_type="member")
        runner = nd.NativeDispatcher(config, mode="dev", io=io)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            runner.run()
        self.assertEqual(runner.writes, 0)

    def test_qa_catalog_failure_diagnostic_does_not_include_credentials(self):
        config = make_config()
        runner = nd.NativeDispatcher(config, mode="qa", io=FakeIO(config))
        secret = "example-private-value"
        with patch.object(runner, "_load_remote_features", side_effect=RuntimeError("HTTP 403 " + secret)):
            self.assertIsNone(runner._select_next_qa_target(SHA_TIP, []))
        self.assertEqual(runner.report["qa_catalog_error"]["reason"], "http 403")
        self.assertNotIn(secret, json.dumps(runner.report))

    def test_qa_handoff_advances_when_exploration_paused_without_creating_session(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.autopilots["ap-qa"]["status"] = "paused"
        ticket = "100.n1.qa.agent-qa"
        item = io.add_issue("session", status="in_progress", assignee="agent-qa",
                            labels=("mtw:type:qa-session",), metadata={
                                "mtw_ticket": ticket, "mtw_native_scope": cfg["native_scope"],
                                "mtw_result": ticket + ":done",
                                "mtw_native_claim": json.dumps(dict(ticket=ticket, agent="agent-qa", role="qa",
                                                                    run_id="qa-run", state="assigned"))})
        io.runs["session"].append(dict(id="qa-run", agent_id="agent-qa", status="completed"))
        report = nd.NativeDispatcher(cfg, mode="qa_handoff", io=io).run()
        self.assertEqual(report["handoffs"], 1)
        self.assertEqual(item["status"], "done")
        self.assertFalse(any(call[:2] == ("issue", "create") for call in io.calls))

    def test_qa_passes_share_exclusive_lock(self):
        from dispatch_runtime import run_exclusive
        from installation_lock import installation_lock
        cfg = make_config()
        io = FakeIO(cfg)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with installation_lock(home / "qa-pass"):
                for mode in ("qa", "qa_handoff"):
                    runner = nd.NativeDispatcher(cfg, mode=mode, io=io)
                    runner.runtime_home = home
                    self.assertEqual(run_exclusive(runner)["exit_reason"], "pass_already_running")
            self.assertFalse(any(call[:2] == ("issue", "create") for call in io.calls))

    def test_paused_qa_rule_does_not_block_business_issue_dispatch(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.autopilots["ap-qa"]["status"] = "paused"
        io.add_issue("bug-1", status="todo",
                     labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                     metadata={"mtw_native_scope": cfg["native_scope"]})
        qa = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(qa["exit_reason"], "paused")
        dev = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(dev["exit_reason"], "completed")
        self.assertEqual(io.issues["bug-1"]["assignee_id"], "agent-dev")

    def test_dev_trigger_expires_after_two_five_minute_intervals(self):
        for age, expected in ((600, "completed"), (601, "stale_trigger")):
            with self.subTest(age=age):
                cfg = make_config()
                io = FakeIO(cfg)
                run = io.ap_runs["ap-dev"][0]
                run.update(status="running", created_at=(io.now() - timedelta(seconds=age)).isoformat())
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["exit_reason"], expected)

    def test_dev_lane_claims_qabot_bug_and_ignores_qa_session(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.add_issue(
            "bug-1",
            status="todo",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        io.add_issue(
            "qa-1",
            status="todo",
            labels=("mtw:type:qa-session",),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        disp.write_limit = 6  # Five fixed writes and one status change.
        report = disp.run()
        self.assertEqual(report["exit_reason"], "completed")
        self.assertEqual(report["writes"], 6)
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(io.issues["bug-1"]["status"], "in_progress")
        self.assertEqual(io.issues["bug-1"]["assignee_id"], "agent-dev")
        claim = json.loads(io.issues["bug-1"]["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["state"], "assigned")
        self.assertTrue(claim["run_id"])
        self.assertEqual(io.issues["qa-1"]["status"], "todo")
        self.assertIsNone(io.issues["qa-1"]["assignee_id"])
        self.assertIn("mtw_native_health", io.issues["ctrl-1"]["metadata"])
        self.assertEqual(io.issues["ctrl-1"]["metadata"]["mtw_native_activation"], "active")

    def _finished_dev(self):
        cfg = make_config()
        io = FakeIO(cfg)
        issue = io.add_issue(
            "feature", status="in_progress", assignee="agent-dev", creator_id="agent-issue",
            labels=("mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        ticket = "100.n0.dev.agent-dev"
        io.runs["feature"].append(dict(id="dev-run", agent_id="agent-dev", status="completed"))
        issue["metadata"].update(
            mtw_ticket=ticket, mtw_result=f"{ticket}:review",
            mtw_candidate=f"{ticket}:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}",
            mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-dev", role="dev",
                                             run_id="dev-run", state="assigned")),
        )
        return cfg, io, issue

    def test_report_after_inventory_uses_fresh_qa_drafts_even_after_grace(self):
        cfg = dict(make_config(), unified_intake=True)
        io = FakeIO(cfg)
        ticket = "100.n1.qa.agent-qa"
        claim = dict(ticket=ticket, agent="agent-qa", role="qa", run_id="qa-run", state="assigned")
        item = io.add_issue("session", status="in_progress", assignee="agent-qa",
                            labels=("mtw:type:explore", "mtw:source:issuebot", "mtw:attempt:0"),
                            metadata=dict(mtw_ticket=ticket, mtw_native_scope=cfg["native_scope"],
                                          mtw_native_claim=json.dumps(claim), mtw_result="older:done"))
        io.runs["session"].append(dict(id="qa-run", agent_id="agent-qa", status="completed",
                                       completed_at=(io.now() - timedelta(seconds=77)).isoformat()))
        io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
        drafts = json.dumps(dict(version=1, ticket=ticket, source="qabot", items=[
            dict(id=i, kind="opt", comment_id=i, title="mtw:[opt] draft") for i in ("a", "b")]))
        source = io.cli

        def cli(*args, **kwargs):
            result = source(*args, **kwargs)
            if args[:2] == ("issue", "list"):
                item["metadata"].update(mtw_result=ticket + ":intake", mtw_intake_requests=drafts)
            return result

        io.cli = cli
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(item["status"], "in_review")
        self.assertIn("mtw:intake:pending", nd.issue_labels(item))
        key = item["metadata"]["mtw_next"]
        self.assertTrue(key.startswith(ticket + "|mtw:intake:pending|sha256:"))
        self.assertNotIn(drafts, key)
        self.assertTrue(nd.NativeDispatcher._matches_next(item, ticket, key))
        item["metadata"]["mtw_intake_requests"] = drafts.replace("draft", "changed")
        self.assertFalse(nd.NativeDispatcher._matches_next(item, ticket, key))
        item["metadata"]["mtw_intake_requests"] = drafts
        legacy = item["metadata"]["mtw_next"] = ticket + "|mtw:intake:pending|" + drafts
        self.assertTrue(nd.NativeDispatcher._matches_next(item, ticket, legacy))
        self.assertEqual(item["metadata"]["mtw_native_retries"], "0")
        self.assertNotIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])

    def test_terminal_snapshot_requires_same_owner_and_run_and_uncached_read(self):
        cfg, io, item = self._finished_dev()
        runner = nd.NativeDispatcher(cfg, mode="dev", io=io)
        stale = copy.deepcopy(item)
        stale["metadata"].pop("mtw_result")
        stale["metadata"].pop("mtw_candidate")
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        run = io.runs["feature"][0]
        with nd.multica_api.api_session(), patch.object(runner, "_get_issue", wraps=runner._get_issue) as read:
            def fetch(iid):
                self.assertIsNone(nd.multica_api.current_session())
                return io.cli("issue", "get", iid)
            read.side_effect = fetch
            self.assertEqual(runner._terminal_snapshot(stale, claim, run), item)
            item["assignee_id"] = "another"
            self.assertIsNone(runner._terminal_snapshot(stale, claim, run))
            item["assignee_id"] = claim["agent"]
            item["metadata"]["mtw_native_claim"] = json.dumps(dict(claim, run_id="other"))
            self.assertIsNone(runner._terminal_snapshot(stale, claim, run))
        self.assertNotIn("mtw_consumed", item["metadata"])

    def test_terminal_dev_handoff_preserves_new_claim_after_run_lookup(self):
        for changed in ("assignee", "run", "reported_assignee", "reported_run"):
            with self.subTest(changed=changed):
                cfg, io, item = self._finished_dev()
                meta = item["metadata"]
                result = meta["mtw_result"]
                if not changed.startswith("reported"):
                    meta.pop("mtw_result")
                original_claim = json.loads(meta["mtw_native_claim"])
                runner = nd.NativeDispatcher(cfg, mode="dev", io=io)
                recover = runner._recover_or_wait_claim

                def finish_lookup(snapshot, claim, active=None):
                    state, run = recover(snapshot, claim, active)
                    self.assertEqual(state, "terminal")
                    meta["mtw_result"] = result
                    if changed.endswith("assignee"):
                        item["assignee_id"] = "new-owner"
                    else:
                        meta["mtw_native_claim"] = json.dumps(dict(original_claim, run_id="new-run"))
                    return state, run

                with patch.object(runner, "_recover_or_wait_claim", side_effect=finish_lookup) as lookup:
                    report = runner.run()

                lookup.assert_called_once()
                self.assertEqual(report["handoffs"], 0)
                self.assertEqual(report["dispatched"], 0)
                self.assertEqual(item["status"], "in_progress")
                self.assertEqual(item["assignee_id"], "new-owner" if changed.endswith("assignee") else "agent-dev")
                self.assertEqual(json.loads(meta["mtw_native_claim"])["run_id"],
                                 "new-run" if changed.endswith("run") else original_claim["run_id"])
                self.assertEqual(meta["mtw_result"], result)
                self.assertNotIn("mtw_consumed", meta)
                self.assertNotIn("mtw_native_handoff", meta)

    def test_handoff_requires_complete_candidate_and_matching_approval(self):
        cfg, io, item = self._finished_dev()
        runner = nd.NativeDispatcher(cfg, mode="dev", io=io)
        meta = item["metadata"]
        original = meta["mtw_candidate"]
        for bad in (":bad:-:", ":-:bad:", ":-:0000000:"):
            meta["mtw_candidate"] = original.replace(":-:-:", bad)
            self.assertEqual(runner._validate_dev_evidence(
                item, "dev", "review", meta["mtw_ticket"], None)[1], "invalid_candidate_evidence")
        meta["mtw_candidate"] = original
        ticket = "200.n1.review.agent-review"
        proof = ticket + ":" + original
        meta.update(mtw_review_input=proof, mtw_reviewed=proof)
        for field in ("mtw_review_input", "mtw_reviewed", "mtw_candidate", "input", None):
            with self.subTest(field=field):
                copy = dict(meta)
                claim = dict(input=original)
                if field == "input":
                    claim["input"] += "stale"
                elif field:
                    copy[field] += "stale"
                result = runner._validate_dev_evidence(dict(item, metadata=copy), "review", "approved",
                                                       ticket, "mtw:review:pending", claim=claim)
                self.assertEqual(result, (None, "invalid_review_evidence") if field else (proof, None))

    def test_provider_limit_overrides_ambiguous_reports_without_spending_attempts(self):
        for result, fields in (
            ("human", {"failure_reason": "Provider usage-limit reached"}),
            ("blocked", {"error": "RESOURCE_EXHAUSTED"}),
            ("retry", {"failure_reason": "quota exceeded"}),
            (None, {"error": "provider quota exhausted"}),
            ("usage_limit", {}),
            ("quota", {}),
        ):
            with self.subTest(result=result):
                cfg, io, issue = self._finished_dev()
                meta = issue["metadata"]
                ticket = meta["mtw_ticket"]
                meta["mtw_native_retries"] = "2"
                if result:
                    meta["mtw_result"] = f"{ticket}:{result}"
                else:
                    del meta["mtw_result"]
                io.runs["feature"][0].update(**fields)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["handoffs"], 1)
                self.assertEqual(meta["mtw_consumed"], ticket)
                self.assertEqual(meta["mtw_native_retries"], "2")
                self.assertEqual(issue["status"], "todo")
                self.assertIsNone(issue["assignee_id"])
                self.assertNotIn("mtw:need-human", nd.issue_labels(issue))
                self.assertIn("mtw:attempt:0", nd.issue_labels(issue))
                cooldown = json.loads(io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-dev"])
                self.assertEqual(cooldown["run_id"], "dev-run")
                self.assertEqual(cooldown["reason"], "quota")
                self.assertEqual(cooldown["until"], nd.next_quota_reset_unix(io.now())[0])
                self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["handoffs"], 0)

    def test_quota_requires_current_ownership_and_provider_evidence(self):
        for mismatch in ("agent", "ticket", "owner", "active"):
            with self.subTest(mismatch=mismatch):
                cfg, io, issue = self._finished_dev()
                meta = issue["metadata"]
                run = io.runs["feature"][0]
                run["error"] = "usage limit"
                meta["mtw_result"] = meta["mtw_ticket"] + ":quota"
                if mismatch == "agent":
                    run["agent_id"] = "other"
                elif mismatch == "ticket":
                    meta["mtw_ticket"] = "new-ticket"
                elif mismatch == "owner":
                    issue["assignee_id"] = "other"
                else:
                    run["status"] = "running"
                nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertNotIn("mtw_consumed", meta)
                self.assertNotIn("mtw_cooldown.agent-dev", io.issues["ctrl-1"]["metadata"])
        for err in ("qa_budget_exhausted", "permission denied", "429", None):
            self.assertEqual(nd.terminal_result("t", "t:human", {"error": err}), "human")
        self.assertIsNone(nd.terminal_result("t", "old:usage_limit", {}))
        self.assertEqual(nd.terminal_result("t", "t:published", {"error": "usage limit"}), "published")

    def test_quota_cannot_release_or_replay_an_uncertain_merge(self):
        cfg, io, issue = self._finished_dev()
        ticket = "101.n1.verify.agent-verify"
        issue.update(assignee_id="agent-verify", status="in_review")
        issue["labels"].append({"name":"mtw:verify:ci"})
        issue["metadata"].update(
            mtw_ticket=ticket, mtw_result=ticket + ":human",
            mtw_merge_request=f"{ticket}|909|{SHA_COMMIT}|{SHA_BASE}",
            mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-verify", role="verify",
                                             stage="mtw:verify:ci", run_id="verify-run", state="assigned")),
        )
        control = io.issues["ctrl-1"]["metadata"]
        slot = json.dumps(dict(ticket=ticket, scope=cfg["native_scope"], issue="feature", verify="agent-verify"))
        control[MERGE_SLOT_KEY] = slot
        io.runs["feature"].append(dict(id="verify-run", agent_id="agent-verify",
                                       status="failed", failure_reason="provider usage limit"))
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(control[MERGE_SLOT_KEY], slot)
        self.assertIn("mtw_cooldown.agent-verify", control)
        self.assertIn("mtw:need-human", nd.issue_labels(issue))
        self.assertEqual(report["dispatched"], 0)

    def test_qa_budget_exhaustion_is_not_provider_quota_or_success(self):
        cfg = make_config()
        io = FakeIO(cfg)
        ticket = "100.n1.qa.agent-qa"
        issue = io.add_issue("session", status="in_progress", assignee="agent-qa",
                             labels=("mtw:type:qa-session",), metadata=dict(
                                 mtw_ticket=ticket, mtw_native_scope=cfg["native_scope"], mtw_result=ticket+":human",
                                 mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-qa", role="qa",
                                                                  run_id="qa-run", state="assigned"))))
        io.runs["session"].append(dict(id="qa-run", agent_id="agent-qa", status="failed",
                                       failure_reason="qa_budget_exhausted"))
        io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
        nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertIn("mtw:need-human", nd.issue_labels(issue))
        self.assertNotEqual(issue["status"], "done")
        self.assertNotIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])

    def test_qa_quota_preserves_the_session(self):
        cfg = make_config()
        io = FakeIO(cfg)
        ticket = "100.n1.qa.agent-qa"
        issue = io.add_issue("session", status="in_progress", assignee="agent-qa",
                             labels=("mtw:type:qa-session",), metadata=dict(
                                 mtw_ticket=ticket, mtw_native_scope=cfg["native_scope"], mtw_result=ticket+":human",
                                 mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-qa", role="qa",
                                                                  run_id="qa-run", state="assigned"))))
        io.runs["session"].append(dict(id="qa-run", agent_id="agent-qa", status="failed",
                                       failure_reason="quota exceeded"))
        nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(issue["status"], "todo")
        self.assertIsNone(issue["assignee_id"])
        self.assertEqual(issue["metadata"]["mtw_consumed"], ticket)
        self.assertIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])

    def test_review_dispatch_matches_windows_separators_only(self):
        for root, expected in (("D:/work/issues", 1), ("D:/other/issues", 0), ("E:/work/issues", 0)):
            with self.subTest(root=root):
                cfg, io, issue = self._finished_dev()
                for agent in io.agents:
                    agent["instructions"] = agent["instructions"].replace('"/wt"', json.dumps(r"D:\work\issues"))
                issue["metadata"]["mtw_issue_workspace"] = json.dumps(
                    dict(root=root, state="ready", dev_runtime_id="rt-1"))
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["dispatched"], expected)
                self.assertEqual(issue.get("assignee_id"), "agent-review" if expected else None)

    def test_handoff_dispatches_next_stage_once_per_pass(self):
        cfg, io, issue = self._finished_dev()
        meta = issue["metadata"]
        for stage, role, evidence, result in [
            ("mtw:review:pending", "review", "mtw_candidate", "approved"),
            ("mtw:verify:stage-1", "verify", "mtw_reviewed", "tested"),
            ("mtw:verify:deliver", "verify", "mtw_tested", None),
        ]:
            old = meta["mtw_ticket"]
            report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
            self.assertEqual((report["handoffs"], report["dispatched"]), (1, 1))
            self.assertNotIn("mtw_native_handoff", meta)
            self.assertEqual(meta["mtw_consumed"], old)
            self.assertNotEqual(meta["mtw_ticket"], old)
            claim = json.loads(meta["mtw_native_claim"])
            self.assertEqual((claim["stage"], claim["role"], claim["input"]), (stage, role, meta[evidence]))
            self.assertEqual(claim["run_id"], io.runs["feature"][-1]["id"])
            again = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
            self.assertEqual((again["handoffs"], again["dispatched"]), (0, 0))
            if result:
                io.runs["feature"][-1]["status"] = "completed"
                meta["mtw_result"] = f"{claim['ticket']}:{result}"
                proof = f"{claim['ticket']}:{claim['input']}"
                if result == "approved":
                    meta.update(mtw_review_input=proof, mtw_reviewed=proof)
                else:
                    meta["mtw_tested"] = proof

    def _interrupt_handoff(self, cfg, io, step, *, mode="dev", applied=False, crash=False):
        original = io.cli

        def interrupted(*args, **kwargs):
            if args[:len(step)] == step:
                if applied:
                    original(*args, **kwargs)
                if crash:
                    raise RuntimeError("process interrupted")
                raise RuntimeError("TLS handshake timed out")
            return original(*args, **kwargs)

        io.cli = interrupted
        try:
            if applied and not crash:
                return nd.NativeDispatcher(cfg, mode=mode, io=io).run()
            with self.assertRaisesRegex(RuntimeError, "process interrupted" if crash else "TLS handshake"):
                nd.NativeDispatcher(cfg, mode=mode, io=io).run()
        finally:
            io.cli = original

    def test_resume_unreported_retry_after_interrupted_consumption(self):
        for reason, interrupted_key in (("environment_prepare_failed", "mtw_native_retries"),
                                        ("environment_prepare_failed", "mtw_native_retry_run"),
                                        ("environment_prepare_failed", "mtw_consumed"),
                                        ("quota exceeded", "mtw_consumed")):
            with self.subTest(reason=reason, interrupted_key=interrupted_key):
                cfg, io, item = self._finished_dev()
                meta = item["metadata"]
                meta.pop("mtw_result")
                meta.pop("mtw_candidate")
                io.runs["feature"][0].update(status="failed", failure_reason=reason)
                with patch.object(nd.time, "sleep"):
                    self._interrupt_handoff(cfg, io, ("issue", "metadata", "set", "feature", "--key", interrupted_key))
                self.assertNotIn("mtw_consumed", meta)
                marker = json.loads(meta["mtw_native_handoff"])
                self.assertEqual(marker["phase"], "prepared")
                for change in (dict(owner="another"), dict(phase="completion_submitted"), dict(next_status="done")):
                    meta["mtw_native_handoff"] = json.dumps(dict(marker, **change))
                    self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["handoffs"], 0)
                    self.assertNotIn("mtw_consumed", meta)
                meta["mtw_native_handoff"] = json.dumps(marker)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(report["handoffs"], 1)
                self.assertEqual(meta["mtw_consumed"], marker["ticket"])
                self.assertNotIn("mtw_native_handoff", meta)
                self.assertIsNone(item["assignee_id"])
                self.assertEqual(item["status"], "todo")
                if reason == "environment_prepare_failed":
                    self.assertEqual(meta["mtw_native_retries"], "1")
                self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["handoffs"], 0)

    def test_resume_consumed_handoff_once_after_timeout(self):
        for step in [
            ("issue", "status", "feature"),
            ("issue", "assign", "feature", "--unassign"),
            ("issue", "metadata", "delete", "feature", "--key", "mtw_native_handoff"),
        ]:
            for applied, crash in ((False, False), (True, False), (True, True)):
                with self.subTest(step=step, applied=applied, crash=crash):
                    cfg, io, issue = self._finished_dev()
                    meta = issue["metadata"]
                    old = meta["mtw_ticket"]
                    report = self._interrupt_handoff(cfg, io, step, applied=applied, crash=crash)
                    self.assertEqual(meta["mtw_consumed"], old)
                    if applied and not crash:
                        self.assertEqual(report["handoffs"], 1)
                        self.assertEqual(sum(c[:len(step)] == step for c in io.calls), 1)
                    else:
                        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                    self.assertEqual(report["dispatched"], 1)
                    self.assertEqual(issue["status"], "in_review")
                    self.assertEqual(issue["assignee_id"], "agent-review")
                    self.assertNotIn("mtw_native_handoff", meta)
                    self.assertEqual(json.loads(meta["mtw_native_claim"])["input"], meta["mtw_candidate"])
                    self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 0)
                    self.assertEqual(len(io.runs["feature"]), 2)

    def test_consumed_handoff_refuses_changed_or_uncertain_state(self):
        for change in ("owner", "status", "ticket", "claim", "evidence", "labels", "active", "malformed", "close"):
            with self.subTest(change=change):
                cfg, io, issue = self._finished_dev()
                self._interrupt_handoff(cfg, io, ("issue", "status", "feature"))
                meta = issue["metadata"]
                if change == "owner":
                    issue["assignee_id"] = "another-agent"
                elif change == "status":
                    issue["status"] = "blocked"
                elif change == "ticket":
                    meta["mtw_ticket"] = "new-ticket"
                elif change == "claim":
                    meta["mtw_native_claim"] = "{}"
                elif change == "evidence":
                    meta["mtw_candidate"] += "changed"
                elif change == "labels":
                    issue["labels"].pop()
                elif change == "active":
                    io.runs["feature"][-1]["status"] = "running"
                elif change == "malformed":
                    meta["mtw_native_handoff"] = "invalid"
                else:
                    plan = json.loads(meta["mtw_native_handoff"])
                    plan.update(phase="completion_submitted", next_status="done")
                    meta["mtw_native_handoff"] = json.dumps(plan)
                before = copy.deepcopy(issue)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual(issue, before)
                self.assertEqual((report["handoffs"], report["dispatched"]), (0, 0))
                self.assertTrue(report["blocked"] or report["waiting"])

    def test_resume_legacy_review_handoff_respects_budget_and_maintenance(self):
        cfg, io, issue = self._finished_dev()
        self._interrupt_handoff(cfg, io, ("issue", "status", "feature"))
        meta = issue["metadata"]
        plan = json.loads(meta["mtw_native_handoff"])
        keys = ("ticket", "owner", "original_status", "next_status", "phase", "add_labels", "remove_labels")
        meta["mtw_native_handoff"] = json.dumps({k: plan[k] for k in keys})
        before = copy.deepcopy(issue)
        audit = nd.NativeDispatcher(cfg, mode="audit", io=io).run()
        self.assertEqual((audit["unconsumed_handoffs"], audit["writes"]), (1, 0))
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        disp.write_limit = 2
        self.assertEqual(disp.run()["exit_reason"], "write_budget_reached")
        self.assertEqual(issue, before)
        io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual((report["handoffs"], report["dispatched"]), (1, 0))
        self.assertIsNone(issue["assignee_id"])
        self.assertEqual(issue["status"], "in_review")
        self.assertNotIn("mtw_native_handoff", meta)

    def test_resume_stops_if_reassigned_during_status_update(self):
        cfg, io, issue = self._finished_dev()
        self._interrupt_handoff(cfg, io, ("issue", "status", "feature"))
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        set_status = disp._set_status

        def reassign(iid, status):
            set_status(iid, status)
            issue["assignee_id"] = "human"
            issue["assignee_type"] = "member"

        disp._set_status = reassign
        report = disp.run()
        self.assertEqual(issue["assignee_id"], "human")
        self.assertIn("mtw_native_handoff", issue["metadata"])
        self.assertIn({"id": "feature", "reason": "handoff_state_changed"}, report["blocked"])
        self.assertEqual(report["dispatched"], 0)

    def test_rejected_handoff_does_not_charge_another_attempt_after_interruption(self):
        cfg, io, issue = self._finished_dev()
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        meta = issue["metadata"]
        io.runs["feature"][-1]["status"] = "completed"
        meta["mtw_result"] = meta["mtw_ticket"] + ":reject"
        for step in (("issue", "label", "remove", "feature"),
                     ("issue", "metadata", "set", "feature", "--key", "mtw_consumed"),
                     ("issue", "assign", "feature", "--unassign")):
            self._interrupt_handoff(cfg, io, step)
            self.assertEqual(nd.parse_attempt(nd.issue_labels(issue)), 1)
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual((report["handoffs"], report["dispatched"]), (1, 1))
        self.assertEqual(issue["assignee_id"], "agent-dev")
        self.assertEqual(nd.issue_labels(issue) & {"mtw:attempt:0", "mtw:attempt:1", "mtw:attempt:2"},
                         {"mtw:attempt:1"})

    def test_qa_resume_consumed_wait_without_repeating_deploy_count(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": SHA_TIP}}
        ticket = "100.n1.qa.agent-qa"
        issue = io.add_issue("session", status="in_progress", assignee="agent-qa",
                             labels=("mtw:type:qa-session",), metadata=dict(
                                 mtw_ticket=ticket, mtw_native_scope=cfg["native_scope"],
                                 mtw_result=ticket + ":awaiting_deploy", mtw_native_wait="deploy",
                                 mtw_native_claim=json.dumps(dict(ticket=ticket, agent="agent-qa", role="qa",
                                                                  run_id="qa-run", state="assigned"))))
        io.runs["session"].append(dict(id="qa-run", agent_id="agent-qa", status="completed"))
        self._interrupt_handoff(cfg, io, ("issue", "status", "session"), mode="qa")
        io.issues["ctrl-1"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
        report = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual((report["handoffs"], report["dispatched"]), (1, 0))
        self.assertEqual(json.loads(issue["metadata"]["mtw_native_deploy_wait"])["count"], 1)
        self.assertEqual(issue["status"], "todo")
        self.assertIsNone(issue["assignee_id"])
        self.assertNotIn("mtw_native_handoff", issue["metadata"])

    def test_review_reject_returns_to_dev_in_same_pass(self):
        cfg, io, issue = self._finished_dev()
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        meta = issue["metadata"]
        io.runs["feature"][-1]["status"] = "completed"
        meta["mtw_result"] = meta["mtw_ticket"] + ":reject"
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual((report["handoffs"], report["dispatched"]), (1, 1))
        self.assertEqual(issue["assignee_id"], "agent-dev")
        self.assertEqual(issue["status"], "in_progress")
        self.assertIn("mtw:attempt:1", nd.issue_labels(issue))
        self.assertNotIn("mtw:review:pending", nd.issue_labels(issue))
        self.assertEqual(json.loads(meta["mtw_native_claim"])["input"], meta["mtw_candidate"])

    def test_handoff_respects_maintenance_pause_exclusion_and_budget(self):
        for guard in ("maintenance", "pause", "excluded", "budget", "busy"):
            with self.subTest(guard=guard):
                cfg, io, issue = self._finished_dev()
                control = io.issues["ctrl-1"]["metadata"]
                disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
                if guard == "maintenance":
                    control["mtw_native_maintenance"] = "handoff-only"
                elif guard == "pause":
                    control[BOT_PAUSE_PREFIX + "agent-review"] = "paused"
                elif guard == "excluded":
                    issue["labels"].append({"name": "ai-fix"})
                elif guard == "busy":
                    io.agent_tasks["agent-review"] = [dict(id=str(i), status="running") for i in range(3)]
                else:
                    disp.write_limit = 10
                report = disp.run()
                self.assertEqual((report["handoffs"], report["dispatched"]), (1, 0))
                self.assertIsNone(issue["assignee_id"])
                self.assertEqual(issue["metadata"]["mtw_consumed"], issue["metadata"]["mtw_ticket"])
                self.assertNotIn("mtw_native_handoff", issue["metadata"])
                if guard == "budget":
                    self.assertEqual(report["exit_reason"], "write_budget_reached")
                    self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 1)

    def test_changed_evidence_before_assign_defers_dispatch(self):
        cfg, io, issue = self._finished_dev()
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        assign = disp._claim_and_assign

        def changed(*args, **kwargs):
            issue["metadata"]["mtw_candidate"] = "replaced"
            return assign(*args, **kwargs)

        disp._claim_and_assign = changed
        self.assertEqual(disp.run()["dispatched"], 0)
        self.assertIsNone(issue["assignee_id"])

    def test_review_template_limits_execution_but_keeps_full_diff_review(self):
        text = (ROOT / "templates/multica-reviewbot-reviewer.tmpl").read_text(encoding="utf8")
        for required in ("git diff --cached BASE --", "只跑相关测试", "禁止全量测试", "全量门禁留给 Verify"):
            self.assertIn(required, text)

    def _merge_ready(self):
        cfg = make_config()
        io = FakeIO(cfg)
        pub = f"100.n1.verify.agent-verify:909:{SHA_COMMIT}:90.n0.verify.agent-verify:80.n0.review.agent-review:70.n0.dev.agent-dev"
        io.add_issue(
            "bug-ci",
            status="in_review",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:ci"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_pr": "909",
                "mtw_published": pub,
                "mtw_candidate": f"70.n0.dev.agent-dev:{SHA_BASE}:{SHA_COMMIT}:-:-:{SHA_TREE}",
                "mtw_native_wait": "ci",
                "mtw_ticket": "100.n1.verify.agent-verify",
                "mtw_consumed": "100.n1.verify.agent-verify",
            },
        )
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            f"compare/{SHA_BASE}...{SHA_TIP}": {"status": "ahead"},
            ("pr", "view"): {
                "number": 909, "state": "OPEN", "isDraft": False, "baseRefName": "dev",
                "headRefName": "fix/issue-bug-ci", "headRefOid": SHA_COMMIT,
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
            },
            ("pr", "checks"): [{"name": "Skill validation", "state": "SUCCESS"}],
        }
        return cfg, io

    def test_drain_waits_for_authorized_merge_worker_cooldown(self):
        cfg, io = self._merge_ready()
        meta = io.issues[cfg["control_issue"]]["metadata"]
        meta[nd.WORK_WINDOW_KEY] = nd.encode_work_window(dict(
            state="armed", mode="drain", issue_ids=["bug-ci"], timezone="UTC"))
        meta["mtw_cooldown.agent-verify"] = json.dumps({"until": io.now().timestamp() + 60})
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["drain"]["remaining"], ["BUG-CI"])
        self.assertFalse(result["drain"]["deferred"])
        self.assertNotIn("mtw_native_operator_hold", meta)
        io.now_dt += timedelta(seconds=61)
        result = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(result["dispatched"], 1)
        self.assertEqual(json.loads(meta[MERGE_SLOT_KEY])["verify"], "agent-verify")

    def test_ci_pause_wait_handoff_resumes_with_fresh_ticket_without_human_or_retry(self):
        cfg, io = self._merge_ready()
        self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["dispatched"], 1)
        item = io.issues["bug-ci"]
        meta = item["metadata"]
        previous = json.loads(meta["mtw_native_claim"])
        published = meta["mtw_published"]
        io.runs["bug-ci"][-1]["status"] = "completed"
        # Verify stopped before recording/sending a merge request while Dispatch was paused.
        meta.update(mtw_native_wait="ci", mtw_result=previous["ticket"] + ":awaiting_ci")

        # The update has restored the rule before the next ordinary Dispatch pass.
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["handoffs"], 1)
        self.assertEqual(meta["mtw_consumed"], previous["ticket"])
        self.assertIsNone(item["assignee_id"])
        self.assertNotIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()

        current = json.loads(meta["mtw_native_claim"])
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(item["status"], "in_review")
        self.assertEqual(item["assignee_id"], "agent-verify")
        self.assertEqual(current["stage"], "mtw:verify:ci")
        self.assertNotEqual(current["ticket"], previous["ticket"])
        self.assertNotEqual(current["run_id"], previous["run_id"])
        self.assertEqual(meta["mtw_consumed"], previous["ticket"])
        self.assertEqual(meta["mtw_published"], published)
        self.assertEqual(meta["mtw_native_retries"], "0")
        self.assertNotIn("mtw_merge_request", meta)
        self.assertNotIn("mtw:need-human", nd.issue_labels(item))
        self.assertIn("mtw:attempt:0", nd.issue_labels(item))
        self.assertEqual(json.loads(io.issues["ctrl-1"]["metadata"][MERGE_SLOT_KEY])["ticket"], current["ticket"])

    def test_dev_lane_clean_behind_reserves_merge_slot_then_advances_to_stage2_on_merge(self):
        cfg, io = self._merge_ready()
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        disp.write_limit = 5
        self.assertEqual(disp.run()["exit_reason"], "write_budget_reached")
        self.assertNotIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertNotIn("mtw_native_claim", io.issues["bug-ci"]["metadata"])

        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        disp.write_limit = 6  # Five fixed writes and wait removal.
        report = disp.run()
        self.assertEqual(report["writes"], 6)
        self.assertEqual(report["dispatched"], 1)
        self.assertIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        slot = json.loads(io.issues["ctrl-1"]["metadata"][MERGE_SLOT_KEY])
        self.assertEqual(slot["pr"], 909)
        self.assertEqual(slot["verify"], "agent-verify")
        claim = json.loads(io.issues["bug-ci"]["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["state"], "assigned")
        self.assertTrue(claim["run_id"])
        self.assertEqual(claim["merge_agent"], "agent-verify")
        self.assertEqual(claim["ci_mode"], "configured")

        # Now simulate Verify completing merge and reporting awaiting_merge, then Dispatch polling MERGED
        ticket = claim["ticket"]
        io.runs["bug-ci"][-1]["status"] = "completed"
        io.issues["bug-ci"]["metadata"]["mtw_native_wait"] = "merge"
        io.issues["bug-ci"]["metadata"]["mtw_result"] = f"{ticket}:awaiting_merge"
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertIsNone(io.issues["bug-ci"]["assignee_id"])

        io.gh_responses[("pr", "view")]["state"] = "MERGED"
        io.gh_responses[("pr", "view")]["mergeCommit"] = {"oid": SHA_MERGED}
        io.gh_responses[f"compare/{SHA_MERGED}...{SHA_TIP}"] = {"status": "ahead"}
        merge_trees(io, {"a": "1"}, {"a": "2"}, {"a": "3"}, {"a": "4"})
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertEqual(io.issues["bug-ci"]["assignee_id"], "agent-verify")
        self.assertEqual(json.loads(io.issues["bug-ci"]["metadata"]["mtw_native_claim"])["stage"], "mtw:verify:stage-2")
        self.assertEqual(io.issues["bug-ci"]["metadata"]["mtw_merged"], f"909:{SHA_MERGED}")
        self.assertIn("mtw:verify:stage-2", {label["name"] for label in io.issues["bug-ci"]["labels"]})
        self.assertNotIn("mtw:verify:ci", {label["name"] for label in io.issues["bug-ci"]["labels"]})

    def test_qa_lane_fallback_closes_unconsumed_done_and_creates_clean_feature_session(self):
        cfg = make_config()
        io = FakeIO(cfg)
        ticket = "1700000000.abc.qa.agent-qa"
        io.add_issue(
            "qa-old",
            status="in_progress",
            assignee="agent-qa",
            labels=("mtw:type:qa-session",),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:done",
                "mtw_native_claim": json.dumps({
                    "ticket": ticket, "agent": "agent-qa", "role": "qa",
                    "since": 1700000000, "prior_run_ids": [], "run_id": "run-old",
                    "state": "assigned", "misses": 0,
                }),
            },
        )
        io.runs["qa-old"] = [{"id": "run-old", "agent_id": "agent-qa", "status": "completed"}]

        idx_json = json.dumps({
            "format": "mtw-features-v2",
            "scope": cfg["native_scope"],
            "repository": cfg["repository"],
            "branch": cfg["branch"],
            "head": SHA_BASE,
            "parts": {"gameplay/part-dialogue": "玩法·对话"},
        }).encode()
        part_json = json.dumps({
            "format": "mtw-features-part-v1",
            "scope": cfg["native_scope"],
            "category": "玩法·对话",
            "features": [{
                "id": "v3-streaming-speech-reply-isolation",
                "name": "V3 流式台词隔离",
                "change": "fix",
                "commit": SHA_BASE,
                "focus": "进入 V3 剧本进行多轮对话",
            }],
        }).encode()
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            "contents/.mtw/features/index.json": {"type": "file", "content": base64.b64encode(idx_json).decode()},
            "contents/.mtw/features/gameplay/part-dialogue.json": {"type": "file", "content": base64.b64encode(part_json).decode()},
        }

        report = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertEqual(io.issues["qa-old"]["status"], "done")
        self.assertEqual(io.issues["qa-old"]["metadata"]["mtw_consumed"], ticket)
        self.assertGreaterEqual(report["dispatched"], 1)
        self.assertNotIn("mtw_native_qa_session", io.issues["ctrl-1"]["metadata"])
        created = [i for iid, i in io.issues.items() if iid.startswith("issue-")]
        self.assertTrue(created)
        claim = json.loads(created[0]["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["control_issue"], "ctrl-1")
        self.assertNotIn("drain", claim)
        self.assertIn("`v3-streaming-speech-reply-isolation`", created[0]["description"])
        self.assertIn(SHA_TIP, created[0]["description"])
        self.assertEqual(nd.FEATURE_ID_RE.search(created[0]["description"])[1], "v3-streaming-speech-reply-isolation")
        self.assertEqual(created[0]["description"].count(nd.budget_line("standard")), 1)
        self.assertNotIn("$devSha", created[0]["description"])
        self.assertNotIn("\x0b", created[0]["description"])

    def test_dev_checks_ci_once_per_slot_and_shares_pool_and_queue(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            "actions/runs": {"total_count": 1, "workflow_runs": [{
                "id": 55, "workflow_id": 10, "run_number": 3, "run_attempt": 1,
                "event": "push", "head_branch": "dev", "head_sha": SHA_TIP,
                "status": "completed", "conclusion": "success",
                "repository": {"full_name": "org/repo"},
                "head_repository": {"full_name": "org/repo"},
            }]},
        }
        io.issues["ctrl-1"]["metadata"].pop("mtw_native_ci_heartbeat")
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "completed")
        self.assertEqual(report["ci"]["failed_runs"], [])
        self.assertEqual(sum(c[:2] == ("agent", "list") for c in io.calls), 0)
        self.assertEqual(sum(c[:2] == ("issue", "list") for c in io.calls), 1)
        meta = io.issues["ctrl-1"]["metadata"]
        self.assertIn("mtw_native_ci_heartbeat", meta)
        self.assertIn("mtw_native_heartbeat", meta)
        self.assertEqual(json.loads(meta["mtw_native_ci_health"])["autopilot_id"], "ap-dev")
        io.gh_calls.clear()
        io.now_dt = io.now_dt.replace(minute=4, second=59)
        self.assertNotIn("ci", nd.NativeDispatcher(cfg, mode="dev", io=io).run())
        self.assertFalse(io.gh_calls)
        io.now_dt += timedelta(seconds=1)
        self.assertIn("ci", nd.NativeDispatcher(cfg, mode="dev", io=io).run())

    def _failed_branch_ci(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.issues["ctrl-1"]["metadata"].pop("mtw_native_ci_heartbeat")
        repo = {"full_name": "org/repo"}
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            "actions/runs": {"total_count": 1, "workflow_runs": [dict(
                id=55, workflow_id=10, run_number=3, run_attempt=1, event="push",
                head_branch="dev", head_sha=SHA_TIP, status="completed", conclusion="failure",
                repository=repo, head_repository=repo)]},
            ("run", "view", "55"): {"jobs": [dict(databaseId=42, name="pytest", conclusion="failure")]},
        }
        io.ap_runs["ap-dev"][0].update(task_id="dispatch-1", status="running", created_at=io.now().isoformat())
        return cfg, io

    def test_creation_fence_after_dispatch_intent_releases_qa_and_ci(self):
        import test_qa_paths
        for mode, key in (("qa", "mtw_native_qa_session"), ("dev", "mtw_native_ci_intake")):
            with self.subTest(mode=mode):
                io = test_qa_paths.catalog([test_qa_paths.path()]) if mode == "qa" else self._failed_branch_ci()[1]
                meta = io.issues[io.config["control_issue"]]["metadata"]
                original = io.cli

                def close(*args, **kwargs):
                    if args[:3] == ("issue", "metadata", "set") and key in args:
                        meta[nd.queue_drain.CLOSING_KEY] = "closing"
                    return original(*args, **kwargs)

                with patch.object(io, "cli", side_effect=close):
                    nd.NativeDispatcher(io.config, mode=mode, io=io).run()
                self.assertIn(nd.queue_drain.CLOSING_KEY, meta)
                self.assertNotIn(key, meta)
                self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_deadline_during_creation_intent_stops_both_qa_and_ci(self):
        import test_qa_paths
        for mode, key in (("qa", "mtw_native_qa_session"), ("dev", "mtw_native_ci_intake")):
            with self.subTest(mode=mode):
                io = test_qa_paths.catalog([test_qa_paths.path()]) if mode == "qa" else self._failed_branch_ci()[1]
                meta = io.issues[io.config["control_issue"]]["metadata"]
                cutoff = io.now() + timedelta(seconds=1)
                meta[nd.WORK_WINDOW_KEY] = nd.encode_work_window(dict(
                    state="armed", mode="run_for", pause_at=cutoff.isoformat()))
                original = io.cli

                def expire(*args, **kwargs):
                    if args[:3] == ("issue", "metadata", "set") and key in args:
                        io.now_dt = cutoff
                    return original(*args, **kwargs)

                with patch.object(io, "cli", side_effect=expire):
                    nd.NativeDispatcher(io.config, mode=mode, io=io).run()
                self.assertEqual(io.now(), cutoff)
                self.assertNotIn(key, meta)
                self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_dev_intakes_and_dispatches_ci_once_per_commit(self):
        cfg, io = self._failed_branch_ci()
        report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
        issue = io.issues[report["ci"]["created_issue"]]
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(issue["assignee_id"], "agent-dev")
        origin = json.loads(issue["metadata"]["mtw_ci_origin"])
        self.assertEqual(origin["ci_autopilot_id"], "ap-dev")
        self.assertEqual(origin["dispatch_run_id"], "dispatch-1")
        self.assertEqual(json.loads(issue["metadata"]["mtw_native_claim"])["ci_origin_key"], SHA_TIP)
        io.ap_runs["ap-dev"][0]["status"] = "completed"
        io.now_dt += timedelta(minutes=20)
        self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["ci"]["deduped"], 1)
        self.assertEqual(sum(a[:2] == ("issue", "create") for a in io.calls), 1)

    def test_incomplete_ci_snapshot_retries_next_dispatch_and_intakes_parallel_gate(self):
        cfg, io = self._failed_branch_ci()
        io.now_dt = io.now_dt.replace(minute=6)
        response = io.gh_responses["actions/runs"]
        response["total_count"] = 2
        io.gh_responses[("run", "view", "55")] = {"jobs": [dict(
            databaseId=42, name="deploy", conclusion="failure", steps=[dict(
                name="Protocol safety gate + frontend build and CDN publish (parallel)",
                conclusion="failure")])]}
        first = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
        self.assertEqual(first["ci"]["waiting_reason"], "incomplete_ci_snapshot")
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
        response["total_count"] = 1
        io.now_dt += timedelta(minutes=5)
        io.ap_runs["ap-dev"][0]["created_at"] = io.now().isoformat()
        second = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
        self.assertIn("created_issue", second["ci"])
        self.assertEqual(second["ci"]["failed_runs"], [55])

    def test_code_failure_steps_distinguish_build_from_rollout_and_rate_limits(self):
        for job_name, successful, failed, expected in (
            ("Checks", ["Build"], ["Unit tests"], ["Unit tests"]),
            ("deploy", ["Typecheck"], ["  Build frontend  ", "Smoke test"], ["Build frontend"]),
            ("deploy", ["Compile"], ["Upload tarball to host"], None),
            ("Checks", [], ["Build", "Runner network timeout"], None),
            ("deploy", [], ["Build frontend (HTTP 429)"], None),
        ):
            with self.subTest(job=job_name, failed=failed):
                steps = [
                    dict(name=name, conclusion="success") for name in successful
                ] + [
                    dict(name=name, conclusion="failure") for name in failed
                ]
                self.assertEqual(nd._code_ci_failure_steps(dict(name=job_name, steps=steps)), expected)

    def test_failed_branch_ci_without_verify_grant_does_not_create_repair(self):
        cfg, io = self._failed_branch_ci()
        verifier = next(agent for agent in io.agents if agent["id"] == "agent-verify")
        verifier["instructions"] = verifier["instructions"].replace(
            "MTW_VERIFY_BRANCH_CI auto", "MTW_VERIFY_BRANCH_CI deny"
        )

        report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()

        self.assertEqual(report["ci"]["failed_runs"], [55])
        self.assertEqual(report["ci"]["waiting_reason"], "no_available_ci_workers")
        self.assertEqual(report["dispatched"], 0)
        self.assertFalse(any(call[:2] == ("issue", "create") for call in io.calls))

    def test_deploy_job_code_build_and_gate_failures_create_ci_repair(self):
        for step_name in (
            "Protocol and update safety gate",
            "Build frontend and publish static assets to CDN",
            "Make slim tarball",
            "Backend deps",
            "前端编译与打包",
        ):
            with self.subTest(step=step_name):
                cfg, io = self._failed_branch_ci()
                io.gh_responses[("run", "view", "55")] = {
                    "jobs": [dict(
                        databaseId=158336431745,
                        name="deploy",
                        conclusion="failure",
                        steps=[
                            dict(name="Capture commit metadata", conclusion="success"),
                            dict(name=step_name, conclusion="failure"),
                            dict(name="Run deploy-branch.sh on host", conclusion="skipped"),
                        ],
                    )]
                }
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
                iid = report["ci"].get("created_issue")
                self.assertTrue(iid, report["ci"])
                self.assertEqual(report["dispatched"], 1)
                self.assertIn(f"`{step_name}`", io.issues[iid]["description"])
                origin = json.loads(io.issues[iid]["metadata"]["mtw_ci_origin"])
                self.assertEqual(origin["failures"][0]["job_id"], 158336431745)

    def test_deploy_job_host_and_infra_failures_skip_ci_repair(self):
        for steps in (
            [],
            [dict(name="Publish build status", conclusion="failure")],
            [dict(name="Assign version", conclusion="failure")],
            [dict(name="Sync deploy scripts and units to host", conclusion="failure")],
            [dict(name="Upload tarball to host", conclusion="failure")],
            [dict(name="Run deploy-branch.sh on host", conclusion="failure")],
            [dict(name="Smoke test", conclusion="failure")],
            [dict(name="Publish interrupted deployment status", conclusion="failure")],
            [dict(name="Notify center (Feishu)", conclusion="failure")],
            [dict(name="Install uv", conclusion="failure")],
            [dict(name="Set up job", conclusion="failure")],
            [dict(name="Build frontend timeout", conclusion="failure")],
            [dict(name="部署到测试服", conclusion="failure")],
        ):
            with self.subTest(steps=[s["name"] for s in steps]):
                cfg, io = self._failed_branch_ci()
                io.gh_responses[("run", "view", "55")] = {
                    "jobs": [dict(databaseId=42, name="deploy", conclusion="failure", steps=steps)]
                }
                io.gh_responses[("run", "view", "--job")] = (
                    "deploy\tstep\t2026-12-25T10:27:33.7198533Z [ERR] ssh: connect to host failed\n"
                    # Workflow scripts echoed by the runner carry ANSI prefixes and never count.
                    "deploy\tUNKNOWN STEP\t2026-12-25T10:27:30.1Z ^[[36;1mTraceback (most recent call last):^[[0m\n"
                    "deploy\tUNKNOWN STEP\t2026-12-25T10:27:30.2Z \x1b[36;1mTraceback (most recent call last):\x1b[0m\n"
                )
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
                self.assertNotIn("created_issue", report["ci"])
                self.assertEqual(report["ci"]["waiting_reason"], "ci_infrastructure")
                self.assertEqual(report["dispatched"], 0)
                read_log = any(c[:3] == ("run", "view", "--job") for c in io.gh_calls)
                infra = any(nd.NON_CODE_INFRA_CI_FAIL_RE.search(s["name"]) for s in steps)
                self.assertEqual(read_log, bool(steps) and not infra)

    def test_deploy_host_step_python_traceback_files_ci_repair_issue(self):
        log = (
            "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.70Z [*]  checking rolling-release schema\n"
            "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.7198533Z Traceback (most recent call last):\r\n"
            "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.72Z   File \"backend/scripts/check.py\", line 39, in <module>\r\n"
            "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.73Z \x1b[31mModuleNotFoundError: No module named 'x'\x1b[0m\r\n"
            "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:34.00Z ##[error]Process completed with exit code 1.\n"
        )
        for step_name in ("Run deploy-branch.sh on host", "Smoke test"):
            with self.subTest(step=step_name):
                cfg, io = self._failed_branch_ci()
                io.gh_responses[("run", "view", "55")] = {"jobs": [dict(
                    databaseId=160041900753, name="deploy", conclusion="failure",
                    steps=[dict(name="Make slim tarball", conclusion="success"),
                           dict(name=step_name, conclusion="failure")],
                )]}
                io.gh_responses[("run", "view", "--job")] = log
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
                iid = report["ci"].get("created_issue")
                self.assertTrue(iid, report["ci"])
                self.assertIn(("run", "view", "--job", "160041900753", "--repo", "org/repo", "--log-failed"),
                              io.gh_calls)
                issue = io.issues[iid]
                self.assertIn(nd.CI_REPAIR_LABEL, nd.issue_labels(issue))
                self.assertEqual(issue["priority"], "urgent")
                self.assertEqual(issue["assignee_id"], "agent-dev")
                desc = issue["description"]
                self.assertTrue(desc.startswith(f"MTW_BRANCH_CI {cfg['native_scope']} {SHA_TIP} "))
                self.assertIn(f"`{step_name}`", desc)
                self.assertIn("Python Traceback", desc)
                self.assertIn("\nTraceback (most recent call last):\n", desc)
                self.assertIn("ModuleNotFoundError: No module named 'x'", desc)
                self.assertNotIn("2026-12-25T10:27:33.72Z", desc)
                self.assertNotIn("checking rolling-release schema", desc)
                self.assertNotIn("\x1b", desc)
                origin = json.loads(issue["metadata"]["mtw_ci_origin"])
                self.assertEqual(origin["failures"][0]["job_id"], 160041900753)

    def test_deploy_smoke_http_error_skips_ci_repair_only_for_rate_limit(self):
        prefix = "deploy\tSmoke test\t2026-12-25T10:27:33.71Z "
        header = f"{prefix}Traceback (most recent call last):\n"
        frame = f'{prefix}  File "smoke.py", line 12, in check\n'
        rate_limit = "requests.exceptions.HTTPError: 429 Client Error: Too Many Requests"
        recovered = f"{prefix}{rate_limit}\n{prefix}Retry succeeded: HTTP 200\n"
        for history, error, depth, limited in (
            ("", rate_limit, 1, True),
            ("", "urllib.error.HTTPError: HTTP Error 429: Too Many Requests", 80, True),
            ("", "requests.exceptions.HTTPError: 404 Client Error: Not Found for url: /items/429", 1, False),
            (recovered, "KeyError: 'version'", 1, False),
            (header + frame + recovered, "KeyError: 'version'", 1, False),
        ):
            with self.subTest(history=history, error=error):
                cfg, io = self._failed_branch_ci()
                io.gh_responses[("run", "view", "55")] = {"jobs": [dict(
                    databaseId=42, name="deploy", conclusion="failure",
                    steps=[dict(name="Smoke test", conclusion="failure")],
                )]}
                io.gh_responses[("run", "view", "--job")] = (
                    history + header + frame * depth + f"{prefix}{error}\n"
                )
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
                if limited:
                    self.assertEqual(report["ci"]["waiting_reason"], "ci_infrastructure")
                    self.assertNotIn("created_issue", report["ci"])
                    self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
                    self.assertEqual(report["dispatched"], 0)
                else:
                    self.assertIn("created_issue", report["ci"])
                    self.assertEqual(report["dispatched"], 1)
                    description = io.issues[report["ci"]["created_issue"]]["description"]
                    self.assertIn(error, description)
                    self.assertNotIn(rate_limit, description)

    def test_deploy_classifies_the_final_exception_chain_before_truncation(self):
        prefix = "deploy\tSmoke test\t2026-12-25T10:27:33.71Z "
        header = "Traceback (most recent call last):"
        frame = '  File "smoke.py", line 12, in check'
        direct = "The above exception was the direct cause of the following exception:"
        implicit = "During handling of the above exception, another exception occurred:"
        for cause in ("requests.exceptions.ConnectionError: refused", "urllib.error.HTTPError: HTTP Error 429"):
            with self.subTest(cause=cause):
                lines = [header, *([frame] * 80), cause, "", direct, "", header, frame, "ValueError: wrapped",
                         "", implicit, "", header, frame, "RuntimeError: smoke failed"]
                log = "\r\n".join(prefix + line for line in lines)
                cfg, io = self._failed_branch_ci()
                io.gh_responses[("run", "view", "55")] = {"jobs": [dict(
                    databaseId=42, name="deploy", conclusion="failure",
                    steps=[dict(name="Smoke test", conclusion="failure")],
                )]}
                io.gh_responses[("run", "view", "--job")] = log
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
                self.assertEqual(report["ci"]["waiting_reason"], "ci_infrastructure")
                self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))
                code_error = "\n".join([header, frame, "KeyError: missing", "", direct, "", header, frame,
                                        "ValueError: invalid config"])
                self.assertEqual(nd.traceback_excerpt(log + "\nRetry succeeded\n" + code_error), code_error)

    def test_deploy_rolling_migration_gate_traceback_skips_ci_repair(self):
        long_frames = "".join(
            f'deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.72Z   File "frame_{i}.py", line {i}, in step\n'
            for i in range(80)
        )
        for label, log in (
            ("short", (
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.7198533Z Traceback (most recent call last):\n"
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.72Z   File \"/opt/dokiworlds/releases/dev-green/backend/scripts/check_rolling_schema.py\", line 19, in require_current_schema\n"
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.72Z     raise RuntimeError('Rolling release requires the database at the candidate migration heads. ')\n"
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.72Z RuntimeError: Rolling release requires the database at the candidate migration heads. Apply a separately reviewed, backwards-compatible migration before retrying; the live API has not been restarted.\n"
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:34.00Z Traceback (most recent call last):\n"
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:34.01Z subprocess.CalledProcessError: Command ... returned non-zero exit status 1.\n"
            )),
            ("beyond-60-lines", (
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:33.7198533Z Traceback (most recent call last):\n"
                + long_frames +
                "deploy\tRun deploy-branch.sh on host\t2026-12-25T10:27:34.00Z RuntimeError: Rolling release requires the database at the candidate migration heads.\n"
            )),
            ("transient-network-traceback", (
                "deploy\tSmoke test\t2026-12-25T10:27:33.7198533Z Traceback (most recent call last):\n"
                "deploy\tSmoke test\t2026-12-25T10:27:33.72Z   File \"smoke.py\", line 12, in <module>\n"
                "deploy\tSmoke test\t2026-12-25T10:27:33.73Z httpx.ConnectTimeout: timed out\n"
            )),
        ):
            with self.subTest(case=label):
                cfg, io = self._failed_branch_ci()
                io.gh_responses[("run", "view", "55")] = {"jobs": [dict(
                    databaseId=160041900753, name="deploy", conclusion="failure",
                    steps=[dict(name="Make slim tarball", conclusion="success"),
                           dict(name="Run deploy-branch.sh on host", conclusion="failure")],
                )]}
                io.gh_responses[("run", "view", "--job")] = log
                report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
                self.assertNotIn("created_issue", report["ci"])
                self.assertEqual(report["ci"]["waiting_reason"], "ci_infrastructure")
                self.assertEqual(report["dispatched"], 0)
                self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_deploy_traceback_log_read_failure_waits_without_issue(self):
        cfg, io = self._failed_branch_ci()
        io.gh_responses[("run", "view", "55")] = {"jobs": [dict(
            databaseId=7, name="deploy", conclusion="failure",
            steps=[dict(name="Run deploy-branch.sh on host", conclusion="failure")])]}
        original = io.gh

        def flaky(*args, parse_json=True):
            if args[:3] == ("run", "view", "--job"):
                raise RuntimeError("log unavailable")
            return original(*args, parse_json=parse_json)

        io.gh = flaky
        with patch.object(nd.time, "sleep"):
            report = nd.NativeDispatcher(cfg, mode="dev", io=io, task_id="dispatch-1").run()
        self.assertEqual(report["ci"]["waiting_reason"], "github_read_unavailable")
        self.assertNotIn("created_issue", report["ci"])
        self.assertFalse(any(c[:2] == ("issue", "create") for c in io.calls))

    def test_traceback_excerpt_bounds_and_strips_log_prefixes(self):
        self.assertIsNone(nd.traceback_excerpt(None))
        self.assertIsNone(nd.traceback_excerpt("2026-12-25T10:00:00Z all good\n"))
        raw = "2026-12-25T10:00:00.1Z Traceback (most recent call last):\n" + "".join(
            f"2026-12-25T10:00:01Z   frame ```{i}\n" for i in range(200))
        text = nd.traceback_excerpt(raw)
        self.assertTrue(text.startswith("Traceback (most recent call last):\n  frame '''0"))
        self.assertNotIn("```", text)
        self.assertTrue(text.endswith("（已截断）"))
        self.assertLessEqual(len(text), nd.TRACEBACK_EXCERPT_CHARS + 20)

    def test_ci_read_failure_does_not_block_normal_dispatch(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.issues["ctrl-1"]["metadata"].pop("mtw_native_ci_heartbeat")
        io.add_issue("bug", labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                     metadata={"mtw_native_scope": cfg["native_scope"]})
        def fail(*args):
            raise RuntimeError("unavailable")
        io.gh = fail
        with patch.object(nd.time, "sleep"):
            report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["ci"]["waiting_reason"], "github_read_unavailable")
        self.assertEqual(io.issues["bug"]["assignee_id"], "agent-dev")
        self.assertFalse(any(a[:2] == ("issue", "create") for a in io.calls))

    def test_new_run_during_history_read_restarts_from_page_one(self):
        rows = [dict(id=str(i), autopilot_id="ap-dev") for i in range(101)]
        offsets = []
        def page(*args):
            offset = int(args[-1])
            offsets.append(offset)
            if len(offsets) == 2:
                rows.insert(0, dict(id="new", autopilot_id="ap-dev"))
            return dict(total=len(rows), runs=rows[offset:offset + 100])
        self.assertEqual(nd.execution_history(page, "ap-dev"), rows)
        self.assertEqual(offsets, [0, 100, 0, 100])

    def test_history_third_retry_can_succeed_and_fourth_is_forbidden(self):
        a, b = [dict(id=i, autopilot_id="ap-dev") for i in ("a", "b")]
        for stable in (True, False):
            offsets = []
            def page(*args):
                offset = int(args[-1])
                offsets.append(offset)
                if not offset:
                    return dict(total=2, runs=[a])
                if len(offsets) == 8 and stable:
                    return dict(total=2, runs=[b])
                return dict(total=2, runs=[a]) if len(offsets) == 2 else dict(total=3, runs=[b])
            if stable:
                self.assertEqual(nd.execution_history(page, "ap-dev"), [a, b])
            else:
                with self.assertRaisesRegex(ValueError, "after 3 retries"):
                    nd.execution_history(page, "ap-dev")
            self.assertEqual(offsets, [0, 1] * 4)

    def test_dispatch_error_survives_shell_filter_without_leaking_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            log = home / "dispatcher.log"
            task = "01234567-89ab-4def-8123-456789abcdef"
            error = RuntimeError("TLS handshake timeout\nAuthorization: Bearer secret-canary")
            with patch("runtime_bundle.installed_home", return_value=home), \
                    patch.object(nd, "load_dispatch_config", side_effect=error):
                out = streams.StringIO()
                with redirect_stderr(out):
                    self.assertEqual(nd.main(["--mode", "dev", "--task-id", task]), 1)
                line = out.getvalue()
                self.assertEqual(log.read_text(encoding="utf8"), line)
                self.assertEqual(len(line.splitlines()), 1)
                for part in ("MTW_DISPATCH_ERROR", task, "exit=1", "type=RuntimeError", "reason=tls_handshake_timeout"):
                    self.assertIn(part, line)
                self.assertNotIn("secret-canary", line)
                with redirect_stderr(streams.StringIO()):
                    for extra in (["--mode", "audit"], ["--mode", "dev", "--dry-run"]):
                        self.assertEqual(nd.main(extra), 1)
                self.assertEqual(log.read_text(encoding="utf8"), line)

    def test_unwritable_log_preserves_nonzero_exit_and_safe_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            (home / "dispatcher.log").mkdir()
            out = streams.StringIO()
            with patch("runtime_bundle.installed_home", return_value=home), redirect_stderr(out):
                self.assertEqual(nd.main(["--mode", "dev", "--task-id", "secret-canary"]), 1)
            self.assertIn("log=unavailable", out.getvalue())
            self.assertNotIn("secret-canary", out.getvalue())

    def test_hold_pauses_only_verified_general_rules(self):
        import tempfile
        cfg = make_config()
        io = FakeIO(cfg)
        dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io)
        state = dict(cfg, general_enabled=True, owner="owner",
                     agents=[dict(role="Generalbot", agent_id="general")])
        for lane, spec in rule_specs(state).items():
            if not lane.startswith("general_"):
                continue
            state[spec["state_key"]] = lane
            io.autopilots[lane] = dict(id=lane, title=spec["title"], description=spec["prompt"],
                                       project_id=cfg["project"], workspace_id=cfg["workspace"],
                                       created_by_type="member", created_by_id="owner", execution_mode="run_only",
                                       assignee_id="general", assignee_type="agent", status="active")
        io.autopilots["general_daily"]["assignee_id"] = "other"
        with tempfile.TemporaryDirectory() as tmp:
            dispatcher.runtime_home = Path(tmp)
            (Path(tmp) / "native.json").write_text(json.dumps(state))
            paused = dispatcher._pause_managed_autopilots({})
        self.assertEqual(set(paused), {"general_patrol"})
        self.assertEqual(io.autopilots["general_weekly"]["status"], "active")
        self.assertEqual(io.autopilots["general_daily"]["status"], "active")

    def test_quota_guard_requires_matching_installation_and_previous_runtime(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.autopilots["ap-dev"]["assignee_type"] = "agent"
        io.ap_runs["ap-dev"].append(dict(id="old-run", task_id="old-task", autopilot_id="ap-dev",
                                         status="failed", created_at=io.now().isoformat(), failure_reason="usage limit"))
        aid = cfg["dispatcher_agent"]
        agent = dict(id=aid, name="dispatch", workspace_id=cfg["workspace"], owner_id="owner", runtime_id="new")
        task = dict(id="old-task", agent_id=aid, workspace_id=cfg["workspace"], autopilot_run_id="old-run",
                    status="failed", runtime_id="old")
        io.agent_tasks[aid] = [task]
        state = dict(cfg, owner="owner", embedded=cfg, autopilot_id="ap-dev", bindings={"dispatch": "new"},
                     agents=[dict(agent_id=aid, agent_name="dispatch", role="Dispatchbot")])
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cli = io.cli

        def api(*args, **kwargs):
            if args == ("agent", "get", aid):
                return agent
            return cli(*args, **kwargs)

        def guard():
            runner = nd.NativeDispatcher(cfg, mode="dev", io=io, dry_run=True)
            runner.runtime_home = home
            return runner._check_autopilot_protection_and_staleness()

        with patch.object(io, "cli", side_effect=api):
            self.assertEqual(guard(), "protection_paused")
            (home / "native.json").write_text(json.dumps(dict(state, control_issue="other")))
            self.assertEqual(guard(), "protection_paused")
            (home / "native.json").write_text(json.dumps(state))
            self.assertIsNone(guard())
            for changed in (dict(runtime_id="new"), dict(agent_id="other"), dict(autopilot_run_id="other")):
                with self.subTest(changed=changed), patch.dict(task, changed):
                    self.assertEqual(guard(), "protection_paused")
            with patch.dict(agent, runtime_id="different"):
                self.assertEqual(guard(), "protection_paused")

    def test_guards_halt_on_backlog_protection_and_paused_bot(self):
        cfg = make_config()
        io = FakeIO(cfg)
        # Backlog > 6 triggers auto-protection hold + pauses all 3 autopilots
        for i in range(7):
            io.ap_runs["ap-dev"].append({
                "id": f"pending-{i}",
                "autopilot_id": "ap-dev",
                "status": "running",
                "created_at": io.now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "protection_paused")
        self.assertEqual(io.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"], "protection")
        for ap in io.autopilots.values():
            self.assertEqual(ap["status"], "paused")

    def test_bot_pause_blocks_new_dispatch_but_audit_makes_zero_writes(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.issues["ctrl-1"]["metadata"][BOT_PAUSE_PREFIX + "agent-dev"] = "paused"
        io.add_issue(
            "bug-2",
            status="todo",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        audit = nd.NativeDispatcher(cfg, mode="audit", io=io).run()
        self.assertEqual(audit["exit_reason"], "audit_ok")
        self.assertEqual(audit["writes"], 0)
        self.assertTrue(audit["pools"]["dev"][0]["paused"])

        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 0)
        self.assertEqual(io.issues["bug-2"]["status"], "todo")

    def test_thin_dispatch_shell_is_compact_and_well_under_windows_limit(self):
        from dispatch_snapshot import write_config
        cfg = make_config()
        with tempfile.TemporaryDirectory() as tmp:
            path = write_config(Path(tmp).resolve(), cfg)
            rendered = native.render_dispatch(
                dict(cfg, workflow_version=WORKFLOW_VERSION),
                "mtw:Dispatch-u",
                cfg,
                config_file=path,
            )
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", rendered.splitlines())
        self.assertIn("native_dispatch.py", rendered)
        self.assertEqual(rendered.count("--trigger EVENT SCOPE"), 1)
        self.assertNotIn("--mode ", rendered)
        self.assertLess(len(rendered.encode("utf-16-le")) // 2, 10000)

    def test_cli_schedule_routes_pinned_and_native_configs_using_the_installation_home(self):
        from dispatch_snapshot import write_config
        config = make_config()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            pinned = write_config(home, config)
            native_file = home / "native.json"
            native_file.write_text(json.dumps(dict(config, embedded=config, autopilot_id="ap-dev",
                                                  qa_autopilot_id="ap-qa")), encoding="utf8")
            for path in (pinned, native_file):
                with self.subTest(path=path.name):
                    io = FakeIO(config)
                    io.issues[config["control_issue"]]["metadata"]["mtw_native_operator_hold"] = "manual"
                    args = argparse.Namespace(config_file=str(path), config_stdin=False,
                                              trigger=("schedule", "ap-dev"), task_id=None,
                                              dry_run=True, feishu_config=None)
                    output = streams.StringIO()
                    with patch.object(nd, "DispatcherIO", return_value=io), redirect_stdout(output):
                        self.assertEqual(nd._run_dispatch(args), 0)
                    report = json.loads(output.getvalue())
                    self.assertEqual(report["mode"], "dev")
                    self.assertEqual(report["exit_reason"], "operator_hold")
                    self.assertEqual(report["writes"], 0)

    def _merged_issue(self):
        cfg = make_config()
        io = FakeIO(cfg)
        cand = f"100.n1.dev.agent-dev:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}"
        rev = f"200.n2.review.agent-review:{cand}"
        tested = f"300.n3.verify.agent-verify:{rev}"
        pub = f"400.n4.verify.agent-verify:905:{SHA_COMMIT}:{tested}"
        io.add_issue(
            "bug-same-tree",
            status="in_review",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:ci"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_ticket": "500.n5.verify.agent-verify",
                "mtw_pr": "905",
                "mtw_candidate": cand,
                "mtw_published": pub,
                "mtw_native_wait": "merge",
            },
        )
        io.gh_responses = {
            ("pr", "view", "905"): {
                "number": 905,
                "state": "MERGED",
                "isDraft": False,
                "isCrossRepository": False,
                "baseRefName": "dev",
                "headRefName": "fix/issue-bug-same-tree",
                "headRefOid": SHA_COMMIT,
                "mergeCommit": {"oid": SHA_MERGED},
            },
            ("api", "repos/org/repo/git/ref/heads/dev"): {"object": {"sha": SHA_MERGED}},
            ("api", f"repos/org/repo/compare/{SHA_BASE}...{SHA_MERGED}"): {"status": "ahead"},
            ("pr", "checks", "905"): [{"name": "Skill validation", "state": "SUCCESS"}],
            ("api", f"repos/org/repo/git/commits/{SHA_COMMIT}"): {"sha": SHA_COMMIT, "tree": {"sha": SHA_TREE}},
            ("api", f"repos/org/repo/git/commits/{SHA_MERGED}"): {"sha": SHA_MERGED, "tree": {"sha": SHA_TREE}},
        }
        return cfg, io

    def test_published_branch_must_match_registered_worktree(self):
        cfg, io = self._merged_issue()
        dispatch = nd.NativeDispatcher(cfg, mode="dev", io=io)
        item = io.issues["bug-same-tree"]
        item["identifier"] = "BMTX-79"
        meta = item["metadata"]
        ticket, _, _, tested = meta["mtw_published"].split(":", 3)
        meta.update(mtw_tested=tested, mtw_remote="fix/bmtx-79-login",
                    mtw_issue_workspace=json.dumps(dict(issue=item["id"], path=r"D:\work\bmtx-79-login",
                                                        branch="mtw/bmtx-79-login")))
        pr = io.gh_responses[("pr", "view", "905")]
        args = (item, "verify", "published", ticket, "mtw:verify:deliver")
        pr["headRefName"] = meta["mtw_remote"]
        self.assertEqual(dispatch._validate_dev_evidence(*args), (meta["mtw_published"], None))
        pr["headRefName"] = meta["mtw_remote"] = "fix/bmtx-79-another"
        self.assertEqual(dispatch._validate_dev_evidence(*args), (None, "invalid_published_evidence"))

    def test_disjoint_changes_close_without_stage2_even_with_later_tip(self):
        for squash in (True, False):
            with self.subTest(squash=squash):
                cfg, io = self._merged_issue()
                io.gh_responses[("api", "repos/org/repo/git/ref/heads/dev")] = {"object": {"sha": SHA_TIP}}
                for sha in (SHA_BASE, SHA_MERGED):
                    io.gh_responses[f"compare/{sha}...{SHA_TIP}"] = {"status": "ahead"}
                merge_trees(io, {"old": "a", "b": "b"}, {"new": "a", "b": "b"},
                            {"old": "a", "c": "c"}, {"new": "a", "c": "c"}, squash=squash, nested=True)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                issue = io.issues["bug-same-tree"]
                self.assertEqual((report["closed"], report["dispatched"]), (1, 0))
                self.assertEqual(issue["status"], "done")
                self.assertEqual(issue["metadata"]["mtw_merged"], f"905:{SHA_MERGED}")
                self.assertTrue(issue["metadata"]["mtw_fast_forward"].endswith(f":{SHA_COMMIT}:{SHA_MERGED}"))
                self.assertNotIn("mtw_verified", issue["metadata"])
                self.assertNotIn("mtw:verify:stage-2", nd.issue_labels(issue))
                self.assertFalse(any(f"git/commits/{SHA_TIP}" in str(call) for call in io.gh_calls))

    def test_shared_file_including_rename_or_delete_dispatches_stage2(self):
        for ours, theirs, merged in [
            ({"a": "b"}, {"a": "c"}, {"a": "d"}),
            ({"new": "a"}, {"a": "c"}, {"new": "c"}),
            ({"new": "a"}, {"a": "a", "new": "b"}, {"new": "c"}),
            ({}, {"a": "b"}, {"a": "b"}),
        ]:
            with self.subTest(ours=ours, theirs=theirs):
                cfg, io = self._merged_issue()
                merge_trees(io, {"a": "a"}, ours, theirs, merged, nested=True)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                issue = io.issues["bug-same-tree"]
                self.assertEqual((report["closed"], report["dispatched"]), (0, 1))
                self.assertEqual(issue["assignee_id"], "agent-verify")
                self.assertIn("mtw:verify:stage-2", nd.issue_labels(issue))
                self.assertNotIn("mtw_fast_forward", issue["metadata"])

    def test_legacy_candidate_without_tree_uses_remote_commit_tree(self):
        cfg, io = self._merged_issue()
        meta = io.issues["bug-same-tree"]["metadata"]
        for key in ("mtw_candidate", "mtw_published"):
            meta[key] = meta[key].rsplit(":", 1)[0]
        self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["closed"], 1)
        self.assertIn("mtw_fast_forward", meta)

    def test_invalid_or_conflicting_candidate_cannot_fast_forward(self):
        for suffix in ("-:broken", "-:" + "f" * 40, "bad-remote"):
            with self.subTest(suffix=suffix):
                cfg, io = self._merged_issue()
                issue = io.issues["bug-same-tree"]
                meta = issue["metadata"]
                meta["mtw_candidate"] = meta["mtw_candidate"].replace("-:" + SHA_TREE, suffix)
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                self.assertEqual((report["closed"], report["dispatched"]), (0, 0))
                self.assertIn("mtw:need-human", nd.issue_labels(issue))
                self.assertNotIn("mtw_fast_forward", meta)

    def test_unexpected_merge_contents_require_stage2(self):
        for defect in ("lost_change", "mode", "edited"):
            with self.subTest(defect=defect):
                cfg, io = self._merged_issue()
                merge_trees(io, {}, {"a": "a"}, {"b": "b"}, {"a": "a", "b": "b"}, squash=True)
                entries = io.gh_responses["git/trees/" + "4" * 40]["tree"]
                if defect == "lost_change":
                    entries.pop()
                elif defect == "mode":
                    entries[0]["mode"] = "100755"
                else:
                    entries[0]["sha"] = "f" * 40
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                issue = io.issues["bug-same-tree"]
                self.assertEqual((report["closed"], report["dispatched"]), (0, 1))
                self.assertIn("mtw:verify:stage-2", nd.issue_labels(issue))
                self.assertNotIn("mtw_fast_forward", issue["metadata"])

    def test_uncertain_merge_waits_then_recovers_without_false_approval(self):
        for defect in ("truncated", "wrong_parent", "missing_tree"):
            with self.subTest(defect=defect):
                cfg, io = self._merged_issue()
                args = (io, {}, {"a": "a"}, {"b": "b"}, {"a": "a", "b": "b"})
                merge_trees(*args)
                tree = io.gh_responses["git/trees/" + "4" * 40]
                if defect == "truncated":
                    tree["truncated"] = True
                elif defect == "missing_tree":
                    tree.pop("tree")
                else:
                    io.gh_responses[("api", f"repos/org/repo/git/commits/{SHA_MERGED}")]["parents"][1]["sha"] = SHA_TIP
                report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
                issue = io.issues["bug-same-tree"]
                self.assertEqual((report["waiting"], report["closed"], report["dispatched"]), (1, 0, 0))
                self.assertIn("mtw:verify:ci", nd.issue_labels(issue))
                self.assertNotIn("mtw_fast_forward", issue["metadata"])
                merge_trees(*args)
                self.assertEqual(nd.NativeDispatcher(cfg, mode="dev", io=io).run()["closed"], 1)

    def test_poll_ci_skips_stage2_when_merged_tree_equals_commit_tree(self):
        cfg, io = self._merged_issue()
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["closed"], 1)
        self.assertEqual(io.issues["bug-same-tree"]["status"], "done")
        self.assertIn("mtw_fast_forward", io.issues["bug-same-tree"]["metadata"])
        self.assertNotIn("mtw:verify:stage-2", [label["name"] for label in io.issues["bug-same-tree"]["labels"]])

    def test_stage2_evidence_accepts_metadata_only_mtw_tip_drift(self):
        cfg = make_config()
        io = FakeIO(cfg)
        ticket = "600.n6.verify.agent-verify"
        cand = f"100.n1.dev.agent-dev:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}"
        rev = f"200.n2.review.agent-review:{cand}"
        tested = f"300.n3.verify.agent-verify:{rev}"
        pub = f"400.n4.verify.agent-verify:907:{SHA_COMMIT}:{tested}"
        io.add_issue(
            "bug-mtw-drift",
            status="in_review",
            assignee="agent-verify",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:stage-2"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_ticket": ticket,
                "mtw_native_claim": json.dumps({
                    "ticket": ticket,
                    "agent": "agent-verify",
                    "role": "verify",
                    "stage": "mtw:verify:stage-2",
                    "run_id": "run-s2",
                    "input": pub,
                    "state": "assigned",
                }),
                "mtw_pr": "907",
                "mtw_published": pub,
                "mtw_merged": f"907:{SHA_MERGED}",
                "mtw_verified": f"{ticket}:907:{SHA_MERGED}:{SHA_TIP}:{SHA_TREE}:2:{SHA_MERGED}",
                "mtw_result": f"{ticket}:passed",
            },
        )
        io.runs["bug-mtw-drift"] = [{"id": "run-s2", "agent_id": "agent-verify", "status": "completed"}]
        io.gh_responses = {
            ("pr", "view", "907"): {"state": "MERGED"},
            ("api", "repos/org/repo/git/ref/heads/dev"): {"object": {"sha": SHA_TIP}},
            ("api", f"repos/org/repo/compare/{SHA_MERGED}...{SHA_TIP}"): {
                "status": "ahead",
                "files": [{"filename": ".mtw/features/index.json"}],
            },
        }
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["closed"], 1)
        self.assertEqual(io.issues["bug-mtw-drift"]["status"], "done")

    def test_optional_deliver_pool_isolates_deliver_stage_from_verify_stage1(self):
        cfg = make_config()
        cfg["pools"]["deliver"] = [{"id": "agent-deliver", "name": "mtw:Deliver-u", "max_concurrent_tasks": 3}]
        io = FakeIO(cfg)
        ws_marker = 'MTW_ISSUE_WORKSPACE {"root":"/wt","common_dir":"/repo/.git"}'
        io.agents.append({
            "id": "agent-deliver",
            "name": "mtw:Deliver-u",
            "runtime_id": "rt-1",
            "status": "idle",
            "max_concurrent_tasks": 3,
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1",
                "MTW_NATIVE_LABEL_PREFIX mtw:",
                "MTW_NATIVE_CONCURRENCY 3",
                "MTW_NATIVE_ISSUE_WORKTREE 1",
                DELIVERY_MARKER,
                CI_MARKER,
                MERGE_SLOT_MARKER,
                ws_marker,
                "MTW_VERIFY_DELIVERY allow",
                "MTW_VERIFY_MERGE allow",
                'MTW_VERIFY_OPTIMIZATION {"commit":"allow","push":"allow","merge":"allow"}',
                "MTW_VERIFY_BRANCH_CI auto",
                scope_marker(dict(cfg, workflow_version=WORKFLOW_VERSION), "mtw:Deliver-u", "deliver"),
            ]),
        })
        io.agent_tasks["agent-deliver"] = []
        cand = f"100.n1.dev.agent-dev:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}"
        rev = f"200.n2.review.agent-review:{cand}"
        tested = f"300.n3.verify.agent-verify:{rev}"
        io.add_issue(
            "bug-deliver-split",
            status="in_review",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:deliver"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_candidate": cand,
                "mtw_reviewed": rev,
                "mtw_tested": tested,
                "mtw_issue_workspace": json.dumps({"dev_runtime_id": "rt-1"}),
            },
        )
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(io.issues["bug-deliver-split"]["assignee_id"], "agent-deliver")

    def test_merge_slot_released_on_non_merge_exit_and_preserved_on_inflight_request_human(self):
        cfg = make_config()
        io = FakeIO(cfg)
        cand = f"70.n0.dev.agent-dev:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}"
        rev = f"80.n0.review.agent-review:{cand}"
        tested = f"90.n0.verify.agent-verify:{rev}"
        pub = f"100.n1.verify.agent-verify:909:{SHA_COMMIT}:{tested}"
        ticket = "200.n2.verify.agent-verify"
        slot = {
            "scope": cfg["native_scope"], "issue": "bug-slot", "pr": 909,
            "commit": SHA_COMMIT, "base": SHA_BASE, "ticket": ticket, "verify": "agent-verify",
        }
        io.issues["ctrl-1"]["metadata"][MERGE_SLOT_KEY] = json.dumps(slot)
        io.add_issue(
            "bug-slot",
            status="in_review",
            assignee="agent-verify",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0", "mtw:verify:ci"),
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_pr": "909",
                "mtw_remote": "fix/issue-bug-slot",
                "mtw_candidate": cand,
                "mtw_published": pub,
                "mtw_ticket": ticket,
                "mtw_result": f"{ticket}:outdated",
                "mtw_native_claim": json.dumps({
                    "ticket": ticket, "agent": "agent-verify", "role": "verify",
                    "stage": "mtw:verify:ci", "run_id": "run-ci-1", "state": "assigned",
                }),
            },
        )
        io.runs["bug-slot"] = [{"id": "run-ci-1", "agent_id": "agent-verify", "status": "completed"}]
        io.gh_responses = {("pr", "view", "909"): {"state": "OPEN"}}
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        self.assertEqual(io.issues["bug-slot"]["status"], "in_progress")
        self.assertEqual(io.issues["bug-slot"]["assignee_id"], "agent-dev")
        io.runs["bug-slot"][-1]["status"] = "completed"

        # Now test inflight merge request + human -> merge slot MUST be preserved
        ticket2 = "201.n3.verify.agent-verify"
        slot2 = dict(slot, ticket=ticket2)
        io.issues["ctrl-1"]["metadata"][MERGE_SLOT_KEY] = json.dumps(slot2)
        io.issues["bug-slot"]["status"] = "in_review"
        io.issues["bug-slot"]["assignee_id"] = "agent-verify"
        io.issues["bug-slot"]["labels"].append({"id": "lbl-mtw:verify:ci", "name": "mtw:verify:ci"})
        io.issues["bug-slot"]["metadata"].update({
            "mtw_ticket": ticket2,
            "mtw_result": f"{ticket2}:human",
            "mtw_merge_request": f"{ticket2}|909|{SHA_COMMIT}|{SHA_BASE}",
            "mtw_native_claim": json.dumps({
                "ticket": ticket2, "agent": "agent-verify", "role": "verify",
                "stage": "mtw:verify:ci", "run_id": "run-ci-2", "state": "assigned",
            }),
        })
        io.runs["bug-slot"].append({"id": "run-ci-2", "agent_id": "agent-verify", "status": "completed"})
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_pr_merge_request_uses_fields_description_reserves_slot_and_closes_on_verified_merge(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.add_issue(
            "pr-1",
            status="todo",
            creator_type="member",
            creator_id=cfg["tech_lead"],
            labels=("mtw:type:pr",),
            metadata={"mtw_native_scope": cfg["native_scope"]},
            description=f"MTW_PR_REQUEST org/repo#950 dev {SHA_COMMIT} nonce-pr1",
        )
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_BASE}},
            ("pr", "view", "950"): {
                "number": 950, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
                "baseRefName": "dev", "headRefName": "feat/x", "headRefOid": SHA_COMMIT,
                "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
            },
            ("pr", "checks", "950"): [{"name": "Skill validation", "state": "SUCCESS"}],
        }
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["dispatched"], 1)
        self.assertIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])
        claim = json.loads(io.issues["pr-1"]["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["stage"], "mtw:merge:pending")
        self.assertEqual(claim["merge_policy"], "auto")
        self.assertEqual(claim["merge_agent"], "agent-verify")
        self.assertEqual(claim["control_issue"], "ctrl-1")

        # Verify reports merged -> Dispatch validates GitHub MERGED + releases slot + closes issue
        ticket = claim["ticket"]
        io.runs["pr-1"][-1]["status"] = "completed"
        io.issues["pr-1"]["metadata"]["mtw_merged"] = f"950:{SHA_MERGED}"
        io.issues["pr-1"]["metadata"]["mtw_result"] = f"{ticket}:merged"
        io.gh_responses[("pr", "view", "950")]["state"] = "MERGED"
        io.gh_responses[("pr", "view", "950")]["mergeCommit"] = {"oid": SHA_MERGED}
        io.gh_responses["git/ref/heads/dev"] = {"object": {"sha": SHA_MERGED}}
        io.gh_responses[f"compare/{SHA_MERGED}...{SHA_MERGED}"] = {"status": "identical"}
        report2 = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report2["closed"], 1)
        self.assertEqual(io.issues["pr-1"]["status"], "done")
        self.assertNotIn(MERGE_SLOT_KEY, io.issues["ctrl-1"]["metadata"])

    def test_ci_lane_recovers_interrupted_intake_without_duplicate_and_paginates_runs(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.add_issue(
            "ci-partial",
            status="todo",
            creator_type="agent",
            creator_id=cfg["dispatcher_agent"],
            labels=(),
            metadata={},
            description=f"MTW_BRANCH_CI {cfg['native_scope']} {SHA_TIP} nonce-ci-1\n\nfailed",
        )
        io.issues["ctrl-1"]["metadata"]["mtw_native_ci_intake"] = json.dumps({
            "nonce": "nonce-ci-1", "since": 1700000000, "sha": SHA_TIP,
            "failures": [{"workflow_id": 10, "run_id": 55, "attempt": 1, "job_id": 1}],
            "issue_id": None,
        })
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            "actions/runs": {"total_count": 1, "workflow_runs": [{
                "id": 55, "workflow_id": 10, "run_number": 3, "run_attempt": 1,
                "event": "push", "head_branch": "dev", "head_sha": SHA_TIP,
                "status": "completed", "conclusion": "failure",
                "repository": {"full_name": "org/repo"},
                "head_repository": {"full_name": "org/repo"},
            }]},
        }
        io.issues["ctrl-1"]["metadata"].pop("mtw_native_ci_heartbeat")
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn("mtw_native_ci_intake", io.issues["ctrl-1"]["metadata"])
        self.assertIn(CI_REPAIR_LABEL, {label["name"] for label in io.issues["ci-partial"]["labels"]})
        self.assertEqual(io.issues["ci-partial"]["metadata"]["mtw_native_scope"], cfg["native_scope"])
        self.assertEqual(report["ci"]["deduped"], 1)
        self.assertEqual(len([k for k in io.issues if k.startswith("issue-")]), 0)

    def test_write_budget_exhaustion_still_writes_health_heartbeat(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.add_issue(
            "bug-budget",
            status="todo",
            labels=("mtw:type:bug", QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        disp.write_limit = 5  # One short of a complete claim with a status change.
        report = disp.run()
        self.assertEqual(report["exit_reason"], "write_budget_reached")
        self.assertEqual(report["writes"], 0)
        self.assertNotIn("mtw_native_claim", io.issues["bug-budget"]["metadata"])
        self.assertIn("mtw_native_heartbeat", io.issues["ctrl-1"]["metadata"])
        self.assertIn("mtw_native_health", io.issues["ctrl-1"]["metadata"])

    def test_qa_lane_rotates_refactor_audit_session_after_three_standard_sessions(self):
        cfg = make_config()
        io = FakeIO(cfg)
        for idx in range(1, 4):
            item = io.add_issue(
                f"qa-std-{idx}",
                status="done",
                labels=("mtw:type:qa-session",),
                title=f"mtw:[QA Session] 2026-12-18 feat-{idx}",
                description=f"MTW_QA_SESSION {cfg['native_scope']} n{idx}\n- `qa_mode=standard`",
                metadata={"mtw_native_scope": cfg["native_scope"]},
            )
            item["created_at"] = f"2026-12-18T10:0{idx}:00Z"

        idx_json = json.dumps({
            "format": "mtw-features-v2",
            "scope": cfg["native_scope"],
            "repository": cfg["repository"],
            "branch": cfg["branch"],
            "head": SHA_BASE,
            "parts": {"gameplay/part-dialogue": "玩法·对话"},
        }).encode()
        part_json = json.dumps({
            "format": "mtw-features-part-v1",
            "scope": cfg["native_scope"],
            "category": "玩法·对话",
            "features": [{
                "id": "dialogue-core",
                "name": "对话核心",
                "change": "feat",
                "commit": SHA_BASE,
                "focus": "测试核心对话",
            }],
        }).encode()
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            f"git/trees/{SHA_TIP}": {
                "tree": [
                    {"path": ".mtw", "type": "tree", "sha": "1" * 40},
                    {"path": "docs", "type": "tree", "sha": "2" * 40},
                    {"path": "src", "type": "tree", "sha": "3" * 40},
                    {"path": "packages", "type": "tree", "sha": "4" * 40},
                ]
            },
            f"git/trees/{'3' * 40}": {
                "tree": [
                    {"path": "auth", "type": "tree", "sha": "5" * 40},
                    {"path": "game", "type": "tree", "sha": "6" * 40},
                ]
            },
            f"git/trees/{'4' * 40}": {
                "tree": [
                    {"path": "core", "type": "tree", "sha": "7" * 40},
                ]
            },
            "contents/.mtw/features/index.json": {"type": "file", "content": base64.b64encode(idx_json).decode()},
            "contents/.mtw/features/gameplay/part-dialogue.json": {"type": "file", "content": base64.b64encode(part_json).decode()},
        }

        report = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertGreaterEqual(report["dispatched"], 2)
        created = [i for iid, i in io.issues.items() if iid.startswith("issue-")]
        self.assertTrue(any("qa_mode=refactor" in i["description"] for i in created))
        refactor_session = next(i for i in created if "qa_mode=refactor" in i["description"])
        self.assertTrue(refactor_session["title"].startswith("mtw:[explore] refactor:"))
        self.assertEqual(nd.REFACTOR_TARGET_RE.search(refactor_session["description"])[1],
                         nd.REFACTOR_TARGET_RE.search(refactor_session["title"])[1])
        self.assertEqual(refactor_session["description"].count(nd.budget_line("refactor")), 1)
        self.assertIn("mtw:type:optimization", refactor_session["description"])
        self.assertIn("仅为优化方向，不作为硬性验收指标", refactor_session["description"])
        self.assertIn("packages/core", refactor_session["description"])
        self.assertIn("无需等待或核对线上网页部署", refactor_session["description"])
        self.assertIn(SHA_TIP, refactor_session["description"])
        # Because refactor session resets the rotation counter, subsequent created sessions in the same pass return to standard
        self.assertTrue(any("qa_mode=standard" in i["description"] for i in created))

    def test_qa_lane_falls_back_to_standard_when_qa_worker_lacks_refactor_marker(self):
        cfg = make_config()
        io = FakeIO(cfg)
        for agent in io.agents:
            if agent["id"] == "agent-qa":
                agent["instructions"] = "\n".join(
                    line for line in agent["instructions"].splitlines() if line != nd.QA_REFACTOR_LINE
                )
        for idx in range(1, 4):
            item = io.add_issue(
                f"qa-std-{idx}",
                status="done",
                labels=("mtw:type:qa-session",),
                title=f"mtw:[QA Session] 2026-12-18 feat-{idx}",
                description=f"MTW_QA_SESSION {cfg['native_scope']} n{idx}\n- `qa_mode=standard`",
                metadata={"mtw_native_scope": cfg["native_scope"]},
            )
            item["created_at"] = f"2026-12-18T10:0{idx}:00Z"

        idx_json = json.dumps({
            "format": "mtw-features-v2",
            "scope": cfg["native_scope"],
            "repository": cfg["repository"],
            "branch": cfg["branch"],
            "head": SHA_BASE,
            "parts": {"gameplay/part-dialogue": "玩法·对话"},
        }).encode()
        part_json = json.dumps({
            "format": "mtw-features-part-v1",
            "scope": cfg["native_scope"],
            "category": "玩法·对话",
            "features": [{
                "id": "dialogue-core",
                "name": "对话核心",
                "change": "feat",
                "commit": SHA_BASE,
                "focus": "测试核心对话",
            }],
        }).encode()
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            "contents/.mtw/features/index.json": {"type": "file", "content": base64.b64encode(idx_json).decode()},
            "contents/.mtw/features/gameplay/part-dialogue.json": {"type": "file", "content": base64.b64encode(part_json).decode()},
        }
        report = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertGreaterEqual(report["dispatched"], 1)
        created = [i for iid, i in io.issues.items() if iid.startswith("issue-")]
        self.assertTrue(created)
        self.assertTrue(all("qa_mode=standard" in i["description"] for i in created))

    def test_refactor_target_rotation_cycles_modules_and_lenses_without_repeating(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.gh_responses = {
            f"git/trees/{SHA_TIP}": {
                "tree": [
                    {"path": "backend", "type": "tree", "sha": "1" * 40},
                    {"path": "frontend", "type": "tree", "sha": "2" * 40},
                ]
            },
            f"git/trees/{'1' * 40}": {"tree": [{"path": "index.py", "type": "blob", "sha": "8" * 40}]},
            f"git/trees/{'2' * 40}": {"tree": [{"path": "app.tsx", "type": "blob", "sha": "9" * 40}]},
        }
        disp = nd.NativeDispatcher(cfg, mode="qa", io=io)
        history = []
        seen_ids = []
        for idx in range(len(nd.REFACTOR_LENSES) * 2):
            target = disp._select_next_refactor_target(SHA_TIP, history)
            seen_ids.append(target["target_id"])
            history.append({
                "id": f"ref-{idx}",
                "created_at": f"2026-12-18T11:{idx:02d}:00Z",
                "title": f"mtw:[QA Session] 2026-12-18 refactor:{target['target_id']}",
                "description": disp._build_refactor_session_description(f"n{idx}", SHA_TIP, target),
            })
        self.assertEqual(len(set(seen_ids)), len(nd.REFACTOR_LENSES) * 2)

    def test_refactor_rotation_filters_before_top_30_and_preserves_timestamp_ties(self):
        for surface in ("web", "cli"):
            cfg = make_config()
            cfg["qa_surface"] = surface
            disp = nd.NativeDispatcher(cfg, mode="qa", io=FakeIO(cfg))
            disp._gh_list_code_modules = lambda _: ["backend", "frontend"]
            first = disp._select_next_refactor_target(SHA_TIP, [])
            recent = {"title": "mtw:[explore] refactor:" + first["target_id"],
                      "description": disp._build_refactor_session_description("n", SHA_TIP, first)}
            other = {"description": "qa_mode=refactor"}
            noise = [{"description": mode, "created_at": "2026-12-26"}
                     for mode in ("qa_mode=standard", "qa_mode=sweep")] * 50
            different = disp._select_next_refactor_target(SHA_TIP, [recent])
            self.assertNotEqual(first, different)
            for stamp in (None, "2026-12-24"):
                recent["created_at"] = other["created_at"] = stamp
                for count in (28, 29, 30, 500):
                    with self.subTest(surface=surface, stamp=stamp, count=count):
                        history = [recent] + [other] * count + noise
                        self.assertEqual(disp._select_next_refactor_target(SHA_TIP, history),
                                         first if count >= 30 else different)
                        history.append(recent)
                        self.assertEqual(disp._select_next_refactor_target(SHA_TIP, history), different)

    def _sweep_tree(self):
        return {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            f"git/trees/{SHA_TIP}": {
                "tree": [
                    {"path": "backend", "type": "tree", "sha": "1" * 40},
                    {"path": "frontend", "type": "tree", "sha": "2" * 40},
                ]
            },
            f"git/trees/{'1' * 40}": {"tree": []},
            f"git/trees/{'2' * 40}": {"tree": []},
        }

    def test_sweep_is_due_every_48_hours_and_rotates_least_recent_module(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.gh_responses = self._sweep_tree()
        disp = nd.NativeDispatcher(cfg, mode="qa", io=io)
        now = io.now()

        def stamp(hours):
            return (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

        std = dict(id="std", status="done", created_at=stamp(47), title="mtw:[explore] feat", description="")
        self.assertFalse(disp._should_dispatch_sweep([]))
        self.assertFalse(disp._should_dispatch_sweep([std]))
        self.assertTrue(disp._should_dispatch_sweep([dict(std, created_at=stamp(49))]))

        target = disp._select_next_sweep_target(SHA_TIP, [])
        desc = disp._build_sweep_session_description("n1", SHA_TIP, target)
        title = nd.multica_api.issue_title(f"sweep:{target['target_id']}", "explore")
        self.assertTrue(title.startswith("mtw:[explore] sweep:"))
        self.assertEqual(nd.SWEEP_TARGET_RE.search(title)[1], nd.SWEEP_TARGET_RE.search(desc)[1])
        self.assertEqual(desc.count(nd.budget_line("sweep")), 1)
        self.assertEqual(desc.count("make this 100x faster"), 1)
        self.assertIn("仅为优化方向，不作为硬性验收指标", desc)
        for cid, name, _, _ in nd.SWEEP_CHECKLIST:
            self.assertIn(f"`{cid}` {name}", desc)
        self.assertIn(SHA_TIP, desc)
        sweep = dict(id="sw1", status="done", created_at=stamp(10), title=title, description=desc)
        session = dict(sweep)
        self.assertTrue(nd._is_sweep_qa_session(session) and nd._is_refactor_qa_session(session))
        # A recent or still-open sweep holds the next one back.
        self.assertFalse(disp._should_dispatch_sweep([dict(std, created_at=stamp(100)), sweep]))
        self.assertFalse(disp._should_dispatch_sweep([dict(sweep, status="in_progress", created_at=stamp(60))]))
        self.assertTrue(disp._should_dispatch_sweep([dict(sweep, created_at=stamp(49))]))
        # The next sweep picks the module that has not been swept yet.
        nxt = disp._select_next_sweep_target(SHA_TIP, [sweep])
        self.assertNotEqual(nxt["module_path"], target["module_path"])
        self.assertEqual(nxt["mode"], "sweep")

    def test_sweep_does_not_change_refactor_cadence_or_rotation(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.gh_responses = self._sweep_tree()
        disp = nd.NativeDispatcher(cfg, mode="qa", io=io)
        target = disp._select_next_sweep_target(SHA_TIP, [])
        sweep = dict(id="sw", status="done", created_at="2026-12-18T11:30:00Z",
                     title=f"mtw:[explore] sweep:{target['target_id']}",
                     description=disp._build_sweep_session_description("n", SHA_TIP, target))
        standard = [dict(id=f"s{i}", status="done", created_at=f"2026-12-18T11:0{i}:00Z",
                         title=f"mtw:[explore] feat-{i}", description="- `qa_mode=standard`") for i in range(3)]
        self.assertTrue(disp._should_dispatch_refactor(standard + [sweep]))
        self.assertEqual(disp._select_next_refactor_target(SHA_TIP, [sweep]),
                         disp._select_next_refactor_target(SHA_TIP, []))

    def test_qa_lane_dispatches_sweep_session_once_48_hours_have_passed(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.gh_responses = self._sweep_tree()
        old = io.add_issue(
            "qa-old", status="done", labels=("mtw:type:qa-session",),
            title="mtw:[QA Session] 2026-12-15 feat-old",
            description=f"MTW_QA_SESSION {cfg['native_scope']} n0\n- `qa_mode=standard`",
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        old["created_at"] = "2026-12-15T10:00:00Z"
        report = nd.NativeDispatcher(cfg, mode="qa", io=io).run()
        self.assertGreaterEqual(report["dispatched"], 1)
        created = [i for iid, i in io.issues.items() if iid.startswith("issue-")]
        sweeps = [i for i in created if "qa_mode=sweep" in i["description"]]
        self.assertEqual(len(sweeps), 1)
        self.assertTrue(sweeps[0]["title"].startswith("mtw:[explore] sweep:"))
        self.assertIn("dead-code", sweeps[0]["description"])

        # An older QAbot lacking MTW_NATIVE_QA_SWEEP 1 (only MTW_NATIVE_QA_REFACTOR 1) must NOT receive sweep sessions.
        cfg_old = make_config()
        io_old = FakeIO(cfg_old)
        io_old.gh_responses = self._sweep_tree()
        for agent in io_old.agents:
            if agent["id"] == "agent-qa":
                agent["instructions"] = "\n".join(
                    line for line in agent["instructions"].splitlines() if line != "MTW_NATIVE_QA_SWEEP 1"
                )
        old2 = io_old.add_issue(
            "qa-old", status="done", labels=("mtw:type:qa-session",),
            title="mtw:[QA Session] 2026-12-15 feat-old",
            description=f"MTW_QA_SESSION {cfg_old['native_scope']} n0\n- `qa_mode=standard`",
            metadata={"mtw_native_scope": cfg_old["native_scope"]},
        )
        old2["created_at"] = "2026-12-15T10:00:00Z"
        nd.NativeDispatcher(cfg_old, mode="qa", io=io_old).run()
        created_old = [i for iid, i in io_old.issues.items() if iid.startswith("issue-")]
        self.assertFalse(any("qa_mode=sweep" in i["description"] for i in created_old))

    def test_quota_failure_on_old_runtime_skips_cooldown_after_engine_switch(self):
        cfg = make_config()
        io = FakeIO(cfg)
        ticket = "100.n1.qa.agent-qa"
        issue = io.add_issue(
            "session",
            status="in_progress",
            assignee="agent-qa",
            labels=("mtw:type:qa-session",),
            metadata=dict(
                mtw_ticket=ticket,
                mtw_native_scope=cfg["native_scope"],
                mtw_native_claim=json.dumps(dict(
                    ticket=ticket, agent="agent-qa", role="qa", run_id="qa-run-old", state="assigned",
                )),
            ),
        )
        # Run failed on previous Codex runtime, while agent-qa is already switched to current rt-1.
        io.runs["session"].append(dict(
            id="qa-run-old", agent_id="agent-qa", runtime_id="rt-codex-old",
            status="failed", failure_reason="agent_error.provider_quota_limit",
            error="You've hit your usage limit.",
        ))
        notifier = unittest.mock.Mock()
        notifier.notify.return_value = {"status": "sent"}
        nd.NativeDispatcher(cfg, mode="qa_handoff", io=io, notifier=notifier).run()
        self.assertEqual(issue["status"], "todo")
        self.assertIsNone(issue["assignee_id"])
        self.assertEqual(issue["metadata"]["mtw_consumed"], ticket)
        self.assertNotIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])
        self.assertFalse(any(c.kwargs.get("reason") == "worker_cooldown:quota" for c in notifier.notify.call_args_list))

        # Same-runtime quota failure still applies cooldown and stamps runtime_id.
        cfg2 = make_config()
        io2 = FakeIO(cfg2)
        io2.add_issue(
            "session2",
            status="in_progress",
            assignee="agent-qa",
            labels=("mtw:type:qa-session",),
            metadata=dict(
                mtw_ticket=ticket,
                mtw_native_scope=cfg2["native_scope"],
                mtw_native_claim=json.dumps(dict(
                    ticket=ticket, agent="agent-qa", role="qa", run_id="qa-run-cur", state="assigned",
                )),
            ),
        )
        io2.runs["session2"].append(dict(
            id="qa-run-cur", agent_id="agent-qa", runtime_id="rt-1",
            status="failed", failure_reason="quota exceeded",
        ))
        nd.NativeDispatcher(cfg2, mode="qa_handoff", io=io2).run()
        cd = json.loads(io2.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-qa"])
        self.assertEqual(cd["runtime_id"], "rt-1")
        self.assertEqual(cd["run_id"], "qa-run-cur")

    def test_stale_runtime_cooldown_ignored_and_swept_on_dev_pass(self):
        cfg = make_config()
        io = FakeIO(cfg)
        io.issues["ctrl-1"]["metadata"]["mtw_cooldown.agent-qa"] = json.dumps(dict(
            until=int(io.now().timestamp()) + 36000,
            until_utc="2026-12-23T00:05:00Z",
            reason="quota",
            run_id="qa-run-old",
            issue="session",
            runtime_id="rt-codex-old",
        ))
        disp = nd.NativeDispatcher(cfg, mode="dev", io=io)
        disp._check_control_safe_for_write()
        pools = disp._inspect_pools()
        qa_worker = next(w for w in pools["qa"] if w["id"] == "agent-qa")
        self.assertEqual(qa_worker["cooldown_until"], 0)
        nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertNotIn("mtw_cooldown.agent-qa", io.issues["ctrl-1"]["metadata"])

    def test_poll_handoff_recovery_updates_labels_clears_wait_and_finishes_in_one_pass(self):
        cfg = make_config()
        io = FakeIO(cfg)
        ticket = "100.n1.verify.agent-ver"
        handoff_doc = dict(
            ticket=ticket,
            owner=None,
            original_status="in_review",
            next_status="todo",
            add_labels=["mtw:attempt:1"],
            remove_labels=["mtw:verify:ci", "mtw:attempt:0"],
            next_key=f"{ticket}||pub",
            result=f"{ticket}:published",
            already_consumed=True,
            clear_meta=["mtw_native_wait"],
            phase="prepared",
        )
        issue = io.add_issue(
            "bug-poll",
            status="in_review",
            assignee=None,
            labels=("mtw:type:bug", "mtw:source:qabot", "mtw:verify:ci", "mtw:attempt:0"),
            metadata=dict(
                mtw_native_scope=cfg["native_scope"],
                mtw_ticket=ticket,
                mtw_consumed=ticket,
                mtw_result=f"{ticket}:published",
                mtw_published="pub",
                mtw_native_wait="ci",
                mtw_native_handoff=json.dumps(handoff_doc),
            ),
        )
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["blocked"], [])
        self.assertNotIn("mtw_native_handoff", issue["metadata"])
        self.assertNotIn("mtw_native_wait", issue["metadata"])
        self.assertEqual(issue["metadata"].get("mtw_next"), f"{ticket}||pub")
        labels = nd.issue_labels(issue)
        self.assertIn("mtw:attempt:1", labels)
        self.assertNotIn("mtw:verify:ci", labels)

    def test_qa_target_and_refactor_prioritize_core_modules_over_secondary(self):
        cfg = make_config()
        io = FakeIO(cfg)
        catalog_doc = {
            "format": "mtw-features-v1",
            "scope": cfg["native_scope"],
            "repository": cfg["repository"],
            "branch": cfg["branch"],
            "head": SHA_BASE,
            "categories": {
                "遥测与后台": [
                    {
                        "id": "posthog-batch-telemetry-issue-sync",
                        "name": "埋点遥测同步",
                        "priority": "P2",
                        "change": "feat",
                        "commit": SHA_BASE,
                        "focus": "检查埋点上报",
                    }
                ],
                "一般设置": [
                    {
                        "id": "profile-bio-edit",
                        "name": "个人简介编辑",
                        "priority": "P1",
                        "change": "feat",
                        "commit": SHA_BASE,
                        "focus": "编辑简介",
                    }
                ],
                "核心计费": [
                    {
                        "id": "billing-membership-checkout-ledger",
                        "name": "计费结账与账本",
                        "priority": "P0",
                        "change": "feat",
                        "commit": SHA_BASE,
                        "focus": "核验核心结账账本",
                    }
                ],
            },
        }
        io.gh_responses = {
            "git/ref/heads/dev": {"object": {"sha": SHA_TIP}},
            "contents/.mtw/features/index.json": {
                "type": "file",
                "content": base64.b64encode(json.dumps(catalog_doc).encode()).decode(),
            },
            f"git/trees/{SHA_TIP}": {
                "tree": [
                    {"path": "apps", "type": "tree", "sha": "1" * 40},
                    {"path": "packages", "type": "tree", "sha": "2" * 40},
                ]
            },
            f"git/trees/{'1' * 40}": {
                "tree": [
                    {"path": "admin", "type": "tree", "sha": "3" * 40},
                ]
            },
            f"git/trees/{'2' * 40}": {
                "tree": [
                    {"path": "core", "type": "tree", "sha": "4" * 40},
                ]
            },
        }
        disp = nd.NativeDispatcher(cfg, mode="qa", io=io)
        disp._inspect_pools()

        # 1. Uncovered QA targets must select P0 -> P1 -> P2 despite catalog order putting P2 first.
        history = []
        picked = []
        for idx in range(3):
            target = disp._select_next_qa_target(SHA_TIP, history)
            self.assertIsNotNone(target)
            picked.append((target["feature"]["id"], target["priority"]))
            desc = disp._build_qa_session_description(f"n{idx}", SHA_TIP, target)
            self.assertIn(f"**模块优先级**：{target['priority']}", desc)
            history.append({
                "id": f"qa-{idx}",
                "status": "done",
                "created_at": f"2026-12-20T10:0{idx}:00Z",
                "title": f"mtw:[qa] {target['feature']['id']}",
                "description": desc,
            })
        self.assertEqual(
            picked,
            [
                ("billing-membership-checkout-ledger", "P0"),
                ("profile-bio-edit", "P1"),
                ("posthog-batch-telemetry-issue-sync", "P2"),
            ],
        )

        # 2. Revisit pass also prioritizes core P0 over recently tested P2.
        revisit = disp._select_next_qa_target(SHA_TIP, history)
        self.assertEqual(revisit["feature"]["id"], "billing-membership-checkout-ledger")

        # 3. Refactor target picks core module packages/core before alphabetically earlier apps/admin.
        ref_target = disp._select_next_refactor_target(SHA_TIP, [])
        self.assertEqual(ref_target["module_path"], "packages/core")
        self.assertEqual(ref_target["priority"], "P0")

    def test_qa_lane_dispatches_existing_core_todo_before_older_secondary_todo(self):
        cfg = make_config()
        io = FakeIO(cfg)
        # Occupy 2 of 3 QA slots so exactly 1 free slot remains.
        io.agent_tasks["agent-qa"] = [
            {"id": "t-busy-1", "status": "running", "issue_id": "other-1"},
            {"id": "t-busy-2", "status": "running", "issue_id": "other-2"},
        ]
        secondary = io.add_issue(
            "qa-p2",
            status="todo",
            labels=("mtw:type:qa-session",),
            title="mtw:[qa] posthog-telemetry",
            description=f"MTW_QA_SESSION {cfg['native_scope']} n1\n- **模块优先级**：P2（次要边缘模块）",
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        secondary["created_at"] = "2026-12-20T09:00:00Z"
        core = io.add_issue(
            "qa-p0",
            status="todo",
            labels=("mtw:type:qa-session",),
            title="mtw:[qa] billing-checkout",
            description=f"MTW_QA_SESSION {cfg['native_scope']} n2\n- **模块优先级**：P0（核心重要模块）",
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        core["created_at"] = "2026-12-20T10:00:00Z"

        # Single QA worker slot: must dispatch newer P0 core session before older P2 session.
        report = nd.NativeDispatcher(cfg, mode="qa_handoff", io=io).run()
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(core["status"], "in_progress")
        self.assertEqual(secondary["status"], "todo")

    def test_qa_priority_rank_reads_bracketed_title_tag(self):
        rank = nd._qa_issue_priority_rank
        self.assertEqual(rank(dict(title="[P0] login session", description="")), 0)
        self.assertEqual(rank(dict(title="QA [P2] profile", description="")), 2)
        self.assertEqual(rank(dict(title="[P1]", description="")), 1)
        # Markdown bold priority lines generated by _build_qa_session_description / _build_refactor_qa_description
        # must preserve explicit P0/P2 even on neutral feature names without core/secondary title keywords.
        self.assertEqual(
            rank(dict(title="mtw:[qa] profile-card", description="- **模块优先级**：P0（核心重要模块）\n- 功能 ID：`profile-card`")),
            0,
        )
        self.assertEqual(
            rank(dict(title="mtw:[qa] profile-card", description="- **模块优先级**：P2（次要边缘模块）\n- 功能 ID：`profile-card`")),
            2,
        )
        self.assertEqual(rank(dict(title="mtw:[qa] profile-card", description="优先级P0")), 0)
        self.assertEqual(rank(dict(title="mtw:[qa] profile-card", description="优先级: `P2`")), 2)
        # A tag glued to a word is not an explicit priority marker.
        self.assertNotEqual(rank(dict(title="abc[P0] x", description="")), 0)

    def test_issue_list_omits_description_and_hydrates_on_demand(self):
        self.assertNotIn("description", nd.ISSUE_LIST_FIELDS.split(","))
        self.assertEqual(
            nd._failure_reason(RuntimeError('("issue", "list"): Invalid request: invalid fields parameter: field "description" is not returned by this endpoint')),
            "invalid_fields_parameter",
        )
        cfg = make_config()
        io = FakeIO(cfg)
        base_cli = io.cli

        def strict_cli(*args, stdin=None, json_output=True):
            if args[:2] == ("issue", "list") and "--fields" in args:
                fields = args[args.index("--fields") + 1].split(",")
                if "description" in fields:
                    raise RuntimeError('("issue", "list"): Invalid request: invalid fields parameter: field "description" is not returned by this endpoint')
                res = base_cli(*args, stdin=stdin, json_output=json_output)
                for row in res["issues"]:
                    row.pop("description", None)
                return res
            return base_cli(*args, stdin=stdin, json_output=json_output)

        io.cli = strict_cli
        # 1) Normal Dev issue dispatches without hydrating description via extra issue get before claim.
        dev_item = io.add_issue(
            "dev-no-desc",
            status="todo",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot"),
            creator_type="agent",
            creator_id="agent-qa",
            metadata={"mtw_native_scope": cfg["native_scope"]},
            description="full bug body",
        )
        # 2) QA session hydrates description via issue get to respect P0 priority and path eligibility.
        qa_p2 = io.add_issue(
            "qa-no-desc-p2",
            status="todo",
            labels=("mtw:type:qa-session",),
            title="mtw:[qa] misc-a",
            description=f"MTW_QA_SESSION {cfg['native_scope']} n1\n- **模块优先级**：P2（次要边缘模块）",
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        qa_p2["created_at"] = "2026-12-20T09:00:00Z"
        qa_p0 = io.add_issue(
            "qa-no-desc-p0",
            status="todo",
            labels=("mtw:type:qa-session",),
            title="mtw:[qa] misc-b",
            description=f"MTW_QA_SESSION {cfg['native_scope']} n2\n- **模块优先级**：P0（核心重要模块）",
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        qa_p0["created_at"] = "2026-12-20T10:00:00Z"

        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "completed")
        self.assertEqual(dev_item["status"], "in_progress")

        io.agent_tasks["agent-qa"] = [
            {"id": "t-busy-1", "status": "running", "issue_id": "other-1"},
            {"id": "t-busy-2", "status": "running", "issue_id": "other-2"},
        ]
        qa_report = nd.NativeDispatcher(cfg, mode="qa_handoff", io=io).run()
        self.assertEqual(qa_report["dispatched"], 1)
        self.assertEqual(qa_p0["status"], "in_progress")
        self.assertEqual(qa_p2["status"], "todo")

    def test_recover_unassigned_tolerates_list_rows_without_description(self):
        cfg = make_config()
        io = FakeIO(cfg)
        since = int(io.now().timestamp()) - nd.POLICY["claim_grace_seconds"] - 10
        ticket = f"{since}.{'a' * 32}.dev.agent-dev"
        item = io.add_issue(
            "dev-recover",
            status="in_progress",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot"),
            creator_type="agent",
            creator_id="agent-qa",
            description="real body from issue get",
            metadata={
                "mtw_native_scope": cfg["native_scope"],
                "mtw_ticket": ticket,
                "mtw_native_claim": json.dumps({
                    "ticket": ticket,
                    "agent": "agent-dev",
                    "role": "dev",
                    "since": since,
                    "prior_run_ids": [],
                    "original_status": "todo",
                    "previous_ticket": None,
                    "run_id": None,
                    "state": "prepared",
                    "misses": nd.POLICY["claim_absence_reads"] - 1,
                }),
            },
        )
        report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "completed")
        # Recovered from list row lacking description and immediately re-dispatched in the same pass.
        superseded = json.loads(item["metadata"]["mtw_native_superseded"])
        self.assertEqual([r["ticket"] for r in superseded], [ticket])
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(item["status"], "in_progress")
        self.assertEqual(item["assignee_id"], "agent-dev")
        new_claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertNotEqual(new_claim["ticket"], ticket)
        self.assertEqual(new_claim["state"], "assigned")

    def test_post_merge_automatically_cleans_local_and_remote_worktree_and_branch(self):
        import argparse
        import tempfile
        from repo_fixture import clone_fixture
        from setup_workflow import git as run_git, install as install_local

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            repo = root / "repo"
            clone_fixture(repo)
            origin = root / "origin.git"
            run_git(root, "clone", "--bare", str(repo), str(origin))
            run_git(repo, "remote", "set-url", "origin", str(origin))
            branch = run_git(repo, "branch", "--show-current")
            home = root / ".multica" / "cache" / "demo"
            home.mkdir(parents=True)

            local_cfg = install_local(argparse.Namespace(
                repo_dir=repo, state_dir=home, workspace="ws-1", project="proj-1",
                branch=branch, member="me", tech_lead="lead-1",
                dev_engines="codex", qa_engines="", review_engines="", verify_engines="",
            ), preview=True)
            node, = local_cfg["agents"]
            node.update(agent_id="agent-dev")
            local_cfg.update(owner="me", bindings={node["agent_name"]: "rt-1"})
            (home / "local-node-me.json").write_text(json.dumps(local_cfg), encoding="utf8")
            policy = node["issue_workspace_policy"]
            wt_root = Path(policy["root"])
            wt_root.mkdir()

            cfg = make_config()
            cfg["repository"] = local_cfg["repository"]
            cfg["branch"] = branch
            cfg["owner"] = "me"
            cfg["native_scope"] = policy["scope"]
            io = FakeIO(cfg)
            io.runtimes = [{"id": "rt-1", "status": "online", "owner_id": "me", "workspace_id": "ws-1", "daemon_id": "machine-1"}]

            # Create issue worktree, commit fix, push to remote delivery branch, and fast-forward origin target.
            iid = "11111111-1111-4111-8111-000000000088"
            slug = "bmtx-88-fix"
            local_branch = "mtw/" + slug
            remote_branch = "fix/" + slug
            wt_path = wt_root / slug
            base_sha = run_git(repo, "rev-parse", "HEAD")
            run_git(repo, "worktree", "add", "-b", local_branch, str(wt_path), "HEAD")
            (wt_path / "merged.txt").write_text("ok\n", encoding="utf-8")
            run_git(wt_path, "add", "merged.txt")
            run_git(wt_path, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "fix 88")
            commit_sha = run_git(wt_path, "rev-parse", "HEAD")
            tree_sha = run_git(wt_path, "rev-parse", "HEAD^{tree}")
            run_git(wt_path, "push", "origin", f"HEAD:refs/heads/{remote_branch}")
            run_git(origin, "update-ref", f"refs/heads/{branch}", commit_sha)

            ws_rec = dict(
                version=1, scope=policy["scope"], issue=iid, path=str(wt_path),
                common_dir=policy["common_dir"], daemon_id="machine-1", dev_runtime_id="rt-1",
                branch=local_branch, base_sha=base_sha, state="ready",
            )
            t_dev = "100.d1.dev.agent-dev"
            t_rev = "101.r1.review.agent-review"
            t_v1 = "102.v1.verify.agent-verify"
            t_pub = "103.p1.verify.agent-verify"
            cand = f"{t_dev}:{base_sha}:{commit_sha}:-:-:{tree_sha}"
            pub = f"{t_pub}:88:{commit_sha}:{t_v1}:{t_rev}:{cand}"
            item = io.add_issue(
                iid,
                status="in_review",
                labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot", "mtw:verify:ci"),
                creator_type="agent",
                creator_id="agent-qa",
                metadata={
                    "mtw_native_scope": policy["scope"],
                    "mtw_ticket": t_pub,
                    "mtw_consumed": t_pub,
                    "mtw_pr": "88",
                    "mtw_remote": remote_branch,
                    "mtw_candidate": cand,
                    "mtw_published": pub,
                    "mtw_native_wait": "merge",
                    "mtw_issue_workspace": json.dumps(ws_rec),
                },
            )
            item["identifier"] = "BMTX-88"
            repo_slug_str = cfg["repository"].removeprefix("github.com/")
            io.gh_responses[("pr", "view", "88")] = {
                "number": 88, "state": "MERGED", "isDraft": False, "isCrossRepository": False,
                "baseRefName": branch, "headRefName": remote_branch, "headRefOid": commit_sha,
                "mergeCommit": {"oid": commit_sha}, "url": f"https://github.com/{repo_slug_str}/pull/88",
            }
            io.gh_responses[("pr", "checks", "88")] = [{"name": "Skill validation", "state": "SUCCESS"}]
            io.gh_responses[("api", f"repos/{repo_slug_str}/git/ref/heads/{quote(branch, safe='')}")] = {"object": {"sha": commit_sha}}
            io.gh_responses[f"compare/{base_sha}...{commit_sha}"] = {"status": "ahead"}

            dispatcher = nd.NativeDispatcher(cfg, mode="dev", io=io)
            dispatcher.runtime_home = home
            dispatcher._runtimes_by_id = {r["id"]: r for r in io.runtimes}
            dispatcher._poll_ci_or_merge_wait(item)

            self.assertEqual(item["status"], "done")
            self.assertFalse(wt_path.exists())
            self.assertEqual(run_git(repo, "branch", "--list", local_branch), "")
            self.assertEqual(run_git(origin, "branch", "--list", remote_branch), "")
            self.assertTrue(any(a.get("kind") == "post_merge_cleanup" and a.get("ok") for a in dispatcher.report["actions"]))

            # Also verify non-FF merge entering stage-2: remote branch deleted immediately while
            # worktree & local branch stay intact for stage-2, then cleaned up once verify:passed closes it.
            iid2 = "11111111-1111-4111-8111-000000000089"
            slug2 = "bmtx-89-stage2"
            local_branch2 = "mtw/" + slug2
            remote_branch2 = "fix/" + slug2
            wt_path2 = wt_root / slug2
            run_git(repo, "fetch", "origin", branch)
            base_sha2 = run_git(repo, "rev-parse", "FETCH_HEAD")
            run_git(repo, "worktree", "add", "-b", local_branch2, str(wt_path2), base_sha2)
            (wt_path2 / "s2.txt").write_text("s2\n", encoding="utf-8")
            run_git(wt_path2, "add", "s2.txt")
            run_git(wt_path2, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit", "-m", "fix 89")
            commit_sha2 = run_git(wt_path2, "rev-parse", "HEAD")
            tree_sha2 = run_git(wt_path2, "rev-parse", "HEAD^{tree}")
            run_git(wt_path2, "push", "origin", f"HEAD:refs/heads/{remote_branch2}")
            # Create a distinct merge commit in origin (non-FF) whose tree differs so post_merge_plan requests stage-2.
            merge_sha2 = run_git(
                origin, "-c", "user.name=GitHub", "-c", "user.email=noreply@github.com",
                "commit-tree", run_git(origin, "rev-parse", f"{base_sha2}^{{tree}}"),
                "-p", base_sha2, "-p", commit_sha2, "-m", "Merge PR #89",
            )
            run_git(origin, "update-ref", f"refs/heads/{branch}", merge_sha2)
            ws_rec2 = dict(
                version=1, scope=policy["scope"], issue=iid2, path=str(wt_path2),
                common_dir=policy["common_dir"], daemon_id="machine-1", dev_runtime_id="rt-1",
                branch=local_branch2, base_sha=base_sha2, state="ready",
            )
            t_pub2 = "203.p2.verify.agent-verify"
            cand2 = f"200.d2.dev.agent-dev:{base_sha2}:{commit_sha2}:-:-:{tree_sha2}"
            pub2 = f"{t_pub2}:89:{commit_sha2}:202.v2.verify.agent-verify:201.r2.review.agent-review:{cand2}"
            item2 = io.add_issue(
                iid2,
                status="in_review",
                labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot", "mtw:verify:ci"),
                creator_type="agent",
                creator_id="agent-qa",
                metadata={
                    "mtw_native_scope": policy["scope"],
                    "mtw_ticket": t_pub2,
                    "mtw_consumed": t_pub2,
                    "mtw_pr": "89",
                    "mtw_remote": remote_branch2,
                    "mtw_candidate": cand2,
                    "mtw_published": pub2,
                    "mtw_native_wait": "merge",
                    "mtw_issue_workspace": json.dumps(ws_rec2),
                },
            )
            item2["identifier"] = "BMTX-89"
            io.gh_responses[("pr", "view", "89")] = {
                "number": 89, "state": "MERGED", "isDraft": False, "isCrossRepository": False,
                "baseRefName": branch, "headRefName": remote_branch2, "headRefOid": commit_sha2,
                "mergeCommit": {"oid": merge_sha2}, "url": f"https://github.com/{repo_slug_str}/pull/89",
            }
            io.gh_responses[("pr", "checks", "89")] = [{"name": "Skill validation", "state": "SUCCESS"}]
            base_tree2 = run_git(origin, "rev-parse", f"{base_sha2}^{{tree}}")
            io.gh_responses[("api", f"repos/{repo_slug_str}/git/ref/heads/{quote(branch, safe='')}")] = {"object": {"sha": merge_sha2}}
            io.gh_responses[f"compare/{base_sha2}...{merge_sha2}"] = {"status": "ahead"}
            io.gh_responses[f"compare/{base_sha2}...{commit_sha2}"] = {"status": "ahead"}
            io.gh_responses[f"compare/{base_sha2}...{base_sha2}"] = {"status": "identical"}
            io.gh_responses[f"compare/{merge_sha2}...{merge_sha2}"] = {"status": "identical"}
            io.gh_responses[("api", f"repos/{repo_slug_str}/git/commits/{base_sha2}")] = {
                "sha": base_sha2, "tree": {"sha": base_tree2}, "parents": [],
            }
            io.gh_responses[("api", f"repos/{repo_slug_str}/git/commits/{commit_sha2}")] = {
                "sha": commit_sha2, "tree": {"sha": tree_sha2}, "parents": [{"sha": base_sha2}],
            }
            io.gh_responses[("api", f"repos/{repo_slug_str}/git/commits/{merge_sha2}")] = {
                "sha": merge_sha2,
                "tree": {"sha": "d" * 40},
                "parents": [{"sha": base_sha2}, {"sha": commit_sha2}],
            }
            # Simulate overlapping trees so post_merge_plan enters stage-2.
            io.gh_responses[f"git/trees/{base_tree2}"] = {"sha": base_tree2, "truncated": False, "tree": [{"path": "s2.txt", "type": "blob", "mode": "100644", "sha": "e" * 40}]}
            io.gh_responses[f"git/trees/{tree_sha2}"] = {"sha": tree_sha2, "truncated": False, "tree": [{"path": "s2.txt", "type": "blob", "mode": "100644", "sha": "a" * 40}]}
            io.gh_responses[f"git/trees/{'d' * 40}"] = {"sha": "d" * 40, "truncated": False, "tree": [{"path": "s2.txt", "type": "blob", "mode": "100644", "sha": "c" * 40}]}

            d2 = nd.NativeDispatcher(cfg, mode="dev", io=io)
            d2.runtime_home = home
            d2._runtimes_by_id = {r["id"]: r for r in io.runtimes}
            d2._poll_ci_or_merge_wait(item2)

            # Entered stage-2: remote branch already deleted, local worktree & branch preserved!
            self.assertEqual(item2["status"], "in_review")
            self.assertIn("mtw:verify:stage-2", {l["name"] for l in item2["labels"]})
            self.assertEqual(run_git(origin, "branch", "--list", remote_branch2), "")
            self.assertTrue(wt_path2.exists())
            self.assertTrue(run_git(repo, "branch", "--list", local_branch2))

            # Now stage-2 finishes with verify:passed -> closes issue and cleans local worktree + local branch!
            t_s2 = "210.v3.verify.agent-verify"
            item2["assignee_id"] = "agent-verify"
            item2["metadata"]["mtw_ticket"] = t_s2
            item2["metadata"]["mtw_result"] = f"{t_s2}:passed"
            item2["metadata"]["mtw_verified"] = f"{t_s2}:89:{merge_sha2}:{merge_sha2}:{tree_sha2}:2:{merge_sha2}"
            claim2 = dict(ticket=t_s2, agent="agent-verify", role="verify", stage="mtw:verify:stage-2",
                          run_id="r-s2", input=pub2)
            d2._process_dev_handoff(item2, claim2, {"id": "r-s2", "agent_id": "agent-verify", "status": "completed"})

            self.assertEqual(item2["status"], "done")
            self.assertFalse(wt_path2.exists())
            self.assertEqual(run_git(repo, "branch", "--list", local_branch2), "")

    def test_set_meta_retries_transient_error_and_confirms_lost_response(self):
        # Case A: transient server_unreachable on mtw_ticket recovers within the same dispatch pass.
        cfg = make_config()
        io = FakeIO(cfg)
        item = io.add_issue(
            "bug-meta-retry",
            status="todo",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot"),
            creator_type="agent",
            creator_id="agent-qa",
            metadata={"mtw_native_scope": cfg["native_scope"]},
        )
        orig_cli = io.cli
        ticket_failures = {"n": 0}

        def flaky_cli(*args, **kwargs):
            if args[:5] == ("issue", "metadata", "set", "bug-meta-retry", "--key") and args[5] == "mtw_ticket":
                if ticket_failures["n"] < 2:
                    ticket_failures["n"] += 1
                    raise RuntimeError("('issue', 'metadata'): Could not reach the Multica server. Check your network connection.")
            return orig_cli(*args, **kwargs)

        io.cli = flaky_cli
        with patch.object(nd.time, "sleep"):
            report = nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(report["exit_reason"], "completed")
        self.assertEqual(report["dispatched"], 1)
        self.assertEqual(ticket_failures["n"], 2)
        self.assertEqual(item["assignee_id"], "agent-dev")
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        self.assertEqual(claim["state"], "assigned")
        self.assertEqual(item["metadata"]["mtw_ticket"], claim["ticket"])

        # Case B: lost response after server commit confirms via read-back without replaying the write.
        cfg2 = make_config()
        io2 = FakeIO(cfg2)
        item2 = io2.add_issue(
            "bug-lost-ack",
            status="todo",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot"),
            creator_type="agent",
            creator_id="agent-qa",
            metadata={"mtw_native_scope": cfg2["native_scope"]},
        )
        orig_cli2 = io2.cli
        set_calls = {"n": 0}

        def lost_ack_cli(*args, **kwargs):
            if args[:5] == ("issue", "metadata", "set", "bug-lost-ack", "--key") and args[5] == "mtw_ticket":
                set_calls["n"] += 1
                orig_cli2(*args, **kwargs)
                raise RuntimeError("('issue', 'metadata'): unexpected EOF")
            return orig_cli2(*args, **kwargs)

        io2.cli = lost_ack_cli
        with patch.object(nd.time, "sleep"):
            report2 = nd.NativeDispatcher(cfg2, mode="dev", io=io2).run()
        self.assertEqual(report2["dispatched"], 1)
        self.assertEqual(set_calls["n"], 1)
        self.assertEqual(item2["assignee_id"], "agent-dev")

        # Case C: abort retry if CONTROL becomes held before retry.
        cfg3 = make_config()
        io3 = FakeIO(cfg3)
        io3.add_issue(
            "bug-hold-abort",
            status="todo",
            labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot"),
            creator_type="agent",
            creator_id="agent-qa",
            metadata={"mtw_native_scope": cfg3["native_scope"]},
        )
        orig_cli3 = io3.cli
        hold_calls = {"n": 0}

        def hold_cli(*args, **kwargs):
            if args[:5] == ("issue", "metadata", "set", "bug-hold-abort", "--key") and args[5] == "mtw_ticket":
                hold_calls["n"] += 1
                io3.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "manual"
                raise RuntimeError("('issue', 'metadata'): Could not reach the Multica server.")
            return orig_cli3(*args, **kwargs)

        io3.cli = hold_cli
        with patch.object(nd.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "Could not reach"):
                nd.NativeDispatcher(cfg3, mode="dev", io=io3).run()
        self.assertEqual(hold_calls["n"], 1)

    def test_recover_unassigned_pre_ticket_crash_recovers_and_redispatches_immediately(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            # 1) Pre-ticket crash under runtime_home: mtw_ticket still equals previous_ticket -> immediate recovery + same-pass dispatch.
            cfg = make_config()
            io = FakeIO(cfg)
            now_ts = int(io.now().timestamp())
            old_ticket = f"{now_ts - 60}.{'b' * 32}.verify.agent-verify"
            prepared_ticket = f"{now_ts}.{'c' * 32}.verify.agent-verify"
            tested_input = f"{old_ticket}:200.{'r' * 32}.review.agent-review:100.{'d' * 32}.dev.agent-dev:{SHA_BASE}:{SHA_BASE}:-:-:{SHA_TREE}"
            item = io.add_issue(
                "deliver-pre-ticket",
                status="in_review",
                labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot", "mtw:verify:deliver"),
                creator_type="agent",
                creator_id="agent-qa",
                metadata={
                    "mtw_native_scope": cfg["native_scope"],
                    "mtw_ticket": old_ticket,
                    "mtw_consumed": old_ticket,
                    "mtw_tested": tested_input,
                    "mtw_native_claim": json.dumps({
                        "ticket": prepared_ticket,
                        "agent": "agent-verify",
                        "role": "verify",
                        "stage": "mtw:verify:deliver",
                        "input": tested_input,
                        "since": now_ts,
                        "prior_run_ids": ["run-stage-1"],
                        "original_status": "in_review",
                        "previous_ticket": old_ticket,
                        "run_id": None,
                        "state": "prepared",
                        "misses": 0,
                    }),
                },
            )
            io.runs["deliver-pre-ticket"] = [{"id": "run-stage-1", "agent_id": "agent-verify", "status": "completed"}]
            d = nd.NativeDispatcher(cfg, mode="dev", io=io)
            d.runtime_home = home
            report = d.run()
            self.assertEqual(report["exit_reason"], "completed")
            self.assertEqual(report["dispatched"], 1)
            self.assertEqual(item["assignee_id"], "agent-verify")
            superseded = json.loads(item["metadata"]["mtw_native_superseded"])
            self.assertEqual([r["ticket"] for r in superseded], [prepared_ticket])
            new_claim = json.loads(item["metadata"]["mtw_native_claim"])
            self.assertNotIn(new_claim["ticket"], (old_ticket, prepared_ticket))
            self.assertEqual(new_claim["stage"], "mtw:verify:deliver")
            self.assertEqual(new_claim["state"], "assigned")

            # 2) Post-ticket crash (mtw_ticket == prepared_ticket): assign might have been sent -> keep full grace + absence reads.
            cfg2 = make_config()
            io2 = FakeIO(cfg2)
            item2 = io2.add_issue(
                "deliver-post-ticket",
                status="in_review",
                labels=("mtw:type:bug", "mtw:attempt:0", "mtw:source:qabot", "mtw:verify:deliver"),
                creator_type="agent",
                creator_id="agent-qa",
                metadata={
                    "mtw_native_scope": cfg2["native_scope"],
                    "mtw_ticket": prepared_ticket,
                    "mtw_consumed": old_ticket,
                    "mtw_tested": tested_input,
                    "mtw_native_claim": json.dumps({
                        "ticket": prepared_ticket,
                        "agent": "agent-verify",
                        "role": "verify",
                        "stage": "mtw:verify:deliver",
                        "input": tested_input,
                        "since": now_ts,
                        "prior_run_ids": ["run-stage-1"],
                        "original_status": "in_review",
                        "previous_ticket": old_ticket,
                        "run_id": None,
                        "state": "prepared",
                        "misses": 0,
                    }),
                },
            )
            io2.runs["deliver-post-ticket"] = [{"id": "run-stage-1", "agent_id": "agent-verify", "status": "completed"}]
            d2 = nd.NativeDispatcher(cfg2, mode="dev", io=io2)
            d2.runtime_home = home
            report2 = d2.run()
            self.assertEqual(report2["dispatched"], 0)
            self.assertEqual(report2["waiting"], 1)
            self.assertIsNone(item2["assignee_id"])
            self.assertEqual(json.loads(item2["metadata"]["mtw_native_claim"])["misses"], 1)

    def test_recover_unassigned_qa_redispatches_in_same_pass(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            cfg = make_config()
            io = FakeIO(cfg)
            now_ts = int(io.now().timestamp())
            prepared_ticket = f"{now_ts}.{'q' * 32}.qa.agent-qa"
            item = io.add_issue(
                "qa-pre-ticket",
                status="todo",
                labels=("mtw:type:qa-session",),
                title="mtw:[qa] smoke",
                description=f"MTW_QA_SESSION {cfg['native_scope']} n1",
                metadata={
                    "mtw_native_scope": cfg["native_scope"],
                    "mtw_native_claim": json.dumps({
                        "ticket": prepared_ticket,
                        "agent": "agent-qa",
                        "role": "qa",
                        "since": now_ts,
                        "prior_run_ids": [],
                        "original_status": "todo",
                        "previous_ticket": None,
                        "run_id": None,
                        "state": "prepared",
                        "misses": 0,
                    }),
                },
            )
            d = nd.NativeDispatcher(cfg, mode="qa_handoff", io=io)
            d.runtime_home = home
            report = d.run()
            self.assertEqual(report["exit_reason"], "completed")
            self.assertEqual(report["dispatched"], 1)
            self.assertEqual(item["status"], "in_progress")
            self.assertEqual(item["assignee_id"], "agent-qa")
            superseded = json.loads(item["metadata"]["mtw_native_superseded"])
            self.assertEqual([r["ticket"] for r in superseded], [prepared_ticket])

    def test_recover_unassigned_qa_skips_recovered_item_that_is_assigned_or_blocked(self):
        for override in ({"assignee_id": "agent-qa"}, {"blocked_count": 1}):
            with self.subTest(override=override):
                cfg = make_config()
                io = FakeIO(cfg)
                item = io.add_issue(
                    "qa-recovered-busy",
                    status="todo",
                    labels=("mtw:type:qa-session",),
                    title="mtw:[qa] smoke",
                    description=f"MTW_QA_SESSION {cfg['native_scope']} n1",
                    metadata={"mtw_native_scope": cfg["native_scope"]},
                )
                recovered = dict(item, **override)
                with patch.object(nd.NativeDispatcher, "_recover_unassigned", return_value=(True, recovered)):
                    report = nd.NativeDispatcher(cfg, mode="qa_handoff", io=io).run()
                self.assertEqual(report["exit_reason"], "completed")
                self.assertEqual(report["dispatched"], 0)
                self.assertIsNone(item["assignee_id"])


if __name__ == "__main__":
    unittest.main()
