"""Contract tests for the unified two-step architecture:
Step 1: Exploration (AI QAbot + zero-token deterministic probes) -> Issuebot unified intake (`mtw:intake:pending`).
Step 2: Ticketed routing -> Featurebot (`mtw:type:catalog`, skips Review -> Verifybot),
        Testcasebot (`mtw:type:testcase` -> Reviewbot -> Verifybot),
        Devbot (`bug`/`feature`/`opt`/`ci` -> Reviewbot -> Verifybot).
"""

import base64
import io
import json
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import dispatch_runtime
import intake_handoff
import multica_api
import naming
import native_contract as contract
import native_dispatch
import native_verify
from queue_drain import IntakeClosed


def _git(cwd, *args):
    return subprocess.check_output(
        ["git", *args], cwd=cwd, stderr=subprocess.STDOUT, timeout=30
    ).decode("utf-8").strip()


class FakeCLI:
    """In-memory Multica CLI mock for Step 1 & Step 2 end-to-end contract tests."""

    def __init__(self, *, project="proj-1", workspace="ws-1", scope="scope1234567890a"):
        self.project = project
        self.workspace = workspace
        self.scope = scope
        self.agents = {}
        self.runtimes = {}
        self.autopilots = {}
        self.issues = {}
        self.comments = {}
        self.runs = {}
        self.labels = {name: f"lbl-{idx}" for idx, name in enumerate(sorted(contract.WORKFLOW_LABELS), 1)}
        self.label_by_id = {v: k for k, v in self.labels.items()}
        self.caller_id = "issue-1"
        self._seq = 0

    def add_issue(self, iid, *, title, status="todo", priority="none", labels=(), meta=None, assignee=None,
                  creator_type="agent", creator_id="dispatch-1", desc=""):
        self.issues[iid] = {
            "id": iid,
            "identifier": f"TST-{len(self.issues) + 1}",
            "project_id": self.project,
            "workspace_id": self.workspace,
            "title": title,
            "description": desc,
            "status": status,
            "priority": priority,
            "assignee_id": assignee,
            "creator_type": creator_type,
            "creator_id": creator_id,
            "blocked_count": 0,
            "created_at": "2026-12-24T00:00:00Z",
            "updated_at": "2026-12-24T00:00:00Z",
            "labels": [{"id": self.labels[n], "name": n} for n in labels],
            "metadata": dict(meta or {}),
        }
        self.comments.setdefault(iid, [])
        self.runs.setdefault(iid, [])
        return self.issues[iid]

    def __call__(self, *args, stdin=None, json_output=True):
        if args[:2] == ("label", "list"):
            return [{"id": lid, "name": name, "resource_type": "issue"} for name, lid in self.labels.items()]
        if args[:2] == ("agent", "list"):
            return list(self.agents.values())
        if args[:2] == ("agent", "get"):
            return self.agents[args[2]]
        if args[:2] == ("agent", "tasks"):
            aid = args[2]
            active_only = "--status" in args
            out = []
            for iid, rlist in self.runs.items():
                for r in rlist:
                    if r.get("agent_id") == aid:
                        if not active_only or r.get("status") not in contract.RUN_TERMINAL:
                            out.append(r)
            return out
        if args[:2] == ("runtime", "list"):
            return list(self.runtimes.values())
        if args[:2] == ("autopilot", "list"):
            return {"autopilots": list(self.autopilots.values()), "total": len(self.autopilots)}
        if args[:2] == ("autopilot", "get"):
            ap = self.autopilots[args[2]]
            return {"autopilot": ap, "triggers": ap.get("_triggers", [])}
        if args[:2] == ("autopilot", "runs"):
            return {"runs": [], "total": 0}
        if args[:2] == ("issue", "get"):
            return json.loads(json.dumps(self.issues[args[2]]))
        if args[:2] == ("issue", "list"):
            rows = list(self.issues.values())
            if "--include-closed" not in args:
                rows = [r for r in rows if r["status"] not in ("done", "cancelled", "canceled")]
            return {"issues": json.loads(json.dumps(rows)), "has_more": False, "total": len(rows), "offset": 0}
        if args[:2] == ("issue", "runs"):
            iid = args[2]
            rows = list(self.runs.get(iid, []))
            if "--active" in args:
                rows = [r for r in rows if r.get("status") not in contract.RUN_TERMINAL]
            return rows
        if args[:2] == ("issue", "create"):
            self._seq += 1
            iid = f"created-{self._seq}"
            title = args[args.index("--title") + 1]
            status = args[args.index("--status") + 1] if "--status" in args else "todo"
            prio = args[args.index("--priority") + 1] if "--priority" in args else "none"
            return json.loads(json.dumps(self.add_issue(
                iid, title=title, status=status, priority=prio, desc=stdin or "",
                creator_type="agent", creator_id=self.caller_id,
            )))
        if args[:2] == ("issue", "update"):
            return json.loads(json.dumps(self.issues[args[2]]))
        if args[:2] == ("issue", "status"):
            iid, st = args[2], args[3]
            self.issues[iid]["status"] = st
            return json.loads(json.dumps(self.issues[iid]))
        if args[:2] == ("issue", "assign"):
            iid = args[2]
            if "--unassign" in args:
                self.issues[iid]["assignee_id"] = None
            else:
                to_id = args[args.index("--to-id") + 1]
                self.issues[iid]["assignee_id"] = to_id
                if "--no-start" not in args:
                    self._seq += 1
                    self.runs.setdefault(iid, []).append({
                        "id": f"run-{self._seq}",
                        "issue_id": iid,
                        "agent_id": to_id,
                        "status": "running",
                    })
            return json.loads(json.dumps(self.issues[iid]))
        if args[:3] == ("issue", "label", "add"):
            iid, lid = args[3], args[4]
            name = self.label_by_id.get(lid, lid)
            existing = {x["name"] for x in self.issues[iid]["labels"]}
            if name not in existing:
                self.issues[iid]["labels"].append({"id": self.labels[name], "name": name})
            return json.loads(json.dumps(self.issues[iid]))
        if args[:3] == ("issue", "label", "remove"):
            iid, lid = args[3], args[4]
            name = self.label_by_id.get(lid, lid)
            self.issues[iid]["labels"] = [x for x in self.issues[iid]["labels"] if x["name"] != name]
            return json.loads(json.dumps(self.issues[iid]))
        if args[:3] == ("issue", "metadata", "set"):
            iid = args[3]
            key = args[args.index("--key") + 1]
            val = args[args.index("--value") + 1]
            self.issues[iid]["metadata"][key] = val
            return json.loads(json.dumps(self.issues[iid]))
        if args[:3] == ("issue", "metadata", "delete"):
            iid = args[3]
            key = args[args.index("--key") + 1]
            self.issues[iid]["metadata"].pop(key, None)
            return json.loads(json.dumps(self.issues[iid]))
        if args[:3] == ("issue", "comment", "add"):
            iid = args[3]
            self._seq += 1
            cid = f"cmt-{self._seq}"
            row = {"id": cid, "issue_id": iid, "content": stdin or ""}
            self.comments.setdefault(iid, []).append(row)
            return row
        if args[:3] == ("issue", "comment", "list"):
            return list(self.comments.get(args[3], []))
        raise AssertionError(f"Unexpected CLI call: {args}")


class UnifiedContractsAndNamingTest(unittest.TestCase):
    def test_naming_uses_featurebot_and_testcasebot(self):
        self.assertEqual(naming.bot_name("scan", "alice", "home", "codex"), "mtw:Feature-alice-home-cd")
        self.assertEqual(naming.bot_name("feature", "alice", "home", "codex"), "mtw:Feature-alice-home-cd")
        self.assertEqual(naming.bot_name("test", "alice", "home", "claude"), "mtw:Testcase-alice-home-cc")
        self.assertEqual(naming.bot_name("testcase", "alice", "home", "claude"), "mtw:Testcase-alice-home-cc")

    def test_issue_titles_and_priority_order(self):
        self.assertEqual(multica_api.issue_title("核心登录测试", "testcase"), "mtw:[testcase] 核心登录测试")
        self.assertEqual(multica_api.issue_title("mtw:[test] 旧前缀", "testcase"), "mtw:[testcase] 旧前缀")
        self.assertEqual(multica_api.issue_title("更新功能清单", "catalog"), "mtw:[catalog] 更新功能清单")

        def item_with(label):
            return {"labels": [{"name": label}]}

        ordered = [
            "mtw:type:ci-repair",
            "mtw:type:catalog",
            "mtw:type:bug",
            "mtw:type:testcase",
            "mtw:type:optimization",
        ]
        ranks = [dispatch_runtime.priority(item_with(l)) for l in ordered]
        self.assertEqual(ranks, sorted(ranks))
        self.assertEqual(len(set(ranks)), len(ranks))

    def test_state_machine_transitions_for_intake_testcase_and_scan(self):
        self.assertEqual(
            contract.transition("qa", "intake")["stage"],
            contract.INTAKE_STAGE,
        )
        self.assertEqual(
            contract.transition("issue", "done", stage=contract.INTAKE_STAGE)["status"],
            "done",
        )
        self.assertEqual(
            contract.transition("issue", "done", stage=None)["action"],
            "human",
        )
        self.assertEqual(
            contract.transition("testcase", "review")["stage"],
            "mtw:review:pending",
        )
        self.assertEqual(
            contract.transition("testcase", "intake")["stage"],
            contract.INTAKE_STAGE,
        )
        self.assertEqual(
            contract.transition("scan", "verify")["stage"],
            "mtw:verify:stage-1",
        )


class UnifiedIntakeHandoffTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "workspace": "ws-1",
            "project": "proj-1",
            "repository": "github.com/org/repo",
            "branch": "main",
        }
        self.scope = contract.scope_digest(self.cfg)
        self.cli = FakeCLI(scope=self.scope)
        self.cli.add_issue(
            "ctrl-1",
            title="mtw:[control] state",
            status="cancelled",
            labels=[contract.CONTROL_LABEL],
            desc=contract.control_description(self.scope),
            meta={"mtw_native_scope": self.scope, "mtw_dispatcher_id": "dispatch-1"},
        )

    def _start_qa_session(self):
        qa_ticket = "100.abc.qa.qa-1"
        self.cli.add_issue(
            "qa-sess-1",
            title="mtw:[explore] auth-login",
            status="in_progress",
            assignee="qa-1",
            labels=[contract.EXPLORE_LABEL],
            meta={
                "mtw_native_scope": self.scope,
                "mtw_ticket": qa_ticket,
                "mtw_native_claim": json.dumps({
                    "ticket": qa_ticket,
                    "role": "qa",
                    "agent": "qa-1",
                    "control_issue": "ctrl-1",
                    "state": "assigned",
                    "run_id": "run-qa-1",
                }),
            },
        )
        self.cli.runs["qa-sess-1"].append({"id": "run-qa-1", "issue_id": "qa-sess-1", "agent_id": "qa-1", "status": "running"})
        return qa_ticket

    def test_stage_checks_whole_metadata_before_posting_another_draft(self):
        ticket = self._start_qa_session()
        iid = "qa-sess-1"
        meta = self.cli.issues[iid]["metadata"]

        def stage(title):
            return intake_handoff.stage_finding(
                self.cli, project="proj-1", scope=self.scope, issue_id=iid,
                ticket=ticket, agent="qa-1", kind="bug", title=title, description="steps",
            )

        self.assertEqual(stage("first")["status"], "staged")
        first = meta["mtw_intake_requests"]
        meta["other"] = ""
        used = len(json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf8"))
        meta["other"] = "x" * (8192 - used - 200)
        for platform in ("win32", "linux"):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform):
                result = stage("中" * 80)
                self.assertEqual((result["status"], result["count"]), ("error", 1))
                self.assertEqual(meta["mtw_intake_requests"], first)
                self.assertEqual(len(self.cli.comments[iid]), 1)
        self.assertEqual(stage("short")["count"], 2)

    @patch.object(sys, "platform", "win32")
    def test_windows_stage_checks_metadata_before_comment_and_hands_off_only_registered_drafts(self):
        ticket = self._start_qa_session()
        iid = "qa-sess-1"
        writes = []

        def checked_cli(*args, **kwargs):
            command = multica_api.cli_command(*args)
            multica_api.check_command_length(command)
            if args[:3] == ("issue", "metadata", "set"):
                writes.append(command)
            result = self.cli(*args, **kwargs)
            if args[:3] == ("issue", "comment", "add"):
                result["id"] = str(uuid.uuid4())
            return result

        def units(command):
            return len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 + 1

        with tempfile.TemporaryDirectory() as tmp, patch.object(multica_api, "cli", checked_cli):
            body = Path(tmp) / "draft.md"
            body.write_text("复现步骤", encoding="utf-8")
            argv = [
                "--workspace-id", "ws-1", "--project", "proj-1", "--scope", self.scope, "--profile", "qa profile",
                "stage", "--issue", iid, "--ticket", ticket, "--agent", "qa-1", "--kind", "bug",
                "--priority", "medium", "--feature-id", "login", "--test-layers", "unit,e2e",
                "--description-file", str(body), "--title",
            ]

            def stage(title, expected_code):
                with patch.object(sys, "stdout", io.StringIO()) as output:
                    self.assertEqual(copy_context().run(intake_handoff.main, argv + [title]), expected_code)
                    return json.loads(output.getvalue())

            title = '登录 "边界" 🚀'
            oversized = stage("x" * 32767, 2)
            self.assertEqual(oversized["count"], 0)
            self.assertIn("缩短", oversized["error"])
            self.assertFalse(self.cli.comments[iid])
            self.assertNotIn("mtw_intake_requests", self.cli.issues[iid]["metadata"])
            self.assertEqual(stage(title, 0)["count"], 1)
            meta = self.cli.issues[iid]["metadata"]
            first = meta["mtw_intake_requests"]
            # A second entry has the same encoded size before padding (fixed-width IDs).
            probe = writes[0].copy()
            payload = json.loads(first)
            payload["items"] *= 2
            probe[probe.index("--value") + 1] = intake_handoff._compact_json(payload)
            # Fill the command line outside metadata so the 8 KiB limit is also respected.
            argv[argv.index("--profile") + 1] += "x" * (32767 - units(probe))
            boundary = title
            for _ in range(2):
                error = stage(boundary + "x", 2)
                self.assertEqual(error["status"], "error")
                self.assertEqual(error["count"], 1)
                self.assertIn("handoff", error["error"])
                self.assertEqual(len(self.cli.comments[iid]), 1)
                self.assertEqual(meta["mtw_intake_requests"], first)

            self.assertEqual(stage(boundary, 0)["count"], 2)
            self.assertEqual(units(writes[-1]), 32767)
            items = json.loads(meta["mtw_intake_requests"])["items"]
            self.assertEqual([i["comment_id"] for i in items], [c["id"] for c in self.cli.comments[iid]])

        result = intake_handoff.handoff_to_issuebot(
            checked_cli, project="proj-1", scope=self.scope, issue_id=iid, ticket=ticket, agent="qa-1", wake=False,
        )
        self.assertEqual(result["count"], 2)
        self.assertEqual(meta["mtw_result"], f"{ticket}:intake")

    def test_inspect_recovers_older_draft_by_exact_id_and_rejects_changed_input(self):
        raw = json.dumps(dict(version=1, source="qabot", ticket="100.qa.qa.qa-1",
                             items=[dict(id="d", kind="bug", comment_id="older", title="login")]))
        ticket = "200.a.issue.issue-1"
        claim = dict(ticket=ticket, role="issue", stage=contract.INTAKE_STAGE, agent="issue-1",
                     state="assigned", run_id="run", input=raw)
        item = self.cli.add_issue("session", title="test", status="in_review", assignee="issue-1",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            meta=dict(mtw_native_scope=self.scope, mtw_ticket=ticket, mtw_native_claim=json.dumps(claim),
                      mtw_intake_requests=raw))
        self.cli.runs["session"].append(dict(id="run", agent_id="issue-1", status="running"))
        entry = dict(id="older", issue_id="session", content="MTW_INTAKE_DRAFT d bug login\n\nreproduce")

        def cli(*args):
            if "--thread" in args:
                self.assertEqual(args[4:], ("--thread", "older", "--tail", "0"))
                return dict(comments=[entry])
            return self.cli(*args)

        def inspect():
            return intake_handoff.inspect_handoff(cli, project="proj-1", scope=self.scope, issue_id="session",
                                                  agent="issue-1", ticket=ticket)

        self.assertEqual(inspect()["items"][0]["body"], "reproduce")
        for change in (dict(id="wrong"), dict(issue_id="wrong"), dict(parent_id="reply"),
                       dict(content="MTW_INTAKE_DRAFT other bug login\n\nwrong")):
            with patch.dict(entry, change), self.assertRaisesRegex(ValueError, "Missing draft body"):
                inspect()
        item["metadata"]["mtw_intake_requests"] = raw.replace("login", "changed")
        with self.assertRaisesRegex(ValueError, "requests changed"):
            inspect()

    def test_step1_qa_stages_drafts_then_issuebot_submits_and_finalizes(self):
        qa_ticket = self._start_qa_session()

        # QAbot registers drafts under its ticket before Issuebot can create work.
        s1 = intake_handoff.stage_finding(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=qa_ticket, agent="qa-1", kind="testcase",
            title="登录态失效边界单测与E2E", description="需补充 token 过期后自动跳转登录的 unit 与 e2e 测试",
            priority="P0", feature_id="auth-login", test_layers=["unit", "e2e"],
        )
        s2 = intake_handoff.stage_finding(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=qa_ticket, agent="qa-1", kind="catalog",
            title="同步 auth-login 入口变更", description="登录入口路径已变更为 /signin，需更新 features 清单",
        )
        bug = intake_handoff.stage_finding(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=qa_ticket, agent="qa-1", kind="bug",
            title="保存失败", description="保存设置后页面空白", priority="P1",
        )
        opt = intake_handoff.stage_finding(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=qa_ticket, agent="qa-1", kind="opt",
            title="减少查询次数", description="合并重复查询", priority="P3",
        )
        self.assertEqual(s1["status"], "staged")
        self.assertEqual(s2["count"], 2)

        sess = self.cli.issues["qa-sess-1"]
        requests = json.loads(sess["metadata"]["mtw_intake_requests"])
        self.assertEqual(requests["ticket"], qa_ticket)
        self.assertEqual(requests["source"], "qabot")
        self.assertEqual(requests["items"], [draft["item"] for draft in (s1, s2, bug, opt)])
        self.assertEqual(set(self.cli.issues), {"ctrl-1", "qa-sess-1"})

        ho = intake_handoff.handoff_to_issuebot(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=qa_ticket, agent="qa-1",
        )
        self.assertEqual(ho["result"], f"{qa_ticket}:intake")
        self.assertEqual(ho["count"], 4)
        self.assertEqual(sess["metadata"]["mtw_result"], f"{qa_ticket}:intake")

        # Simulate Dispatchbot moving qa-sess-1 to mtw:intake:pending and assigning Issuebot
        self.cli.runs["qa-sess-1"][-1]["status"] = "completed"
        issue_ticket = "200.def.issue.issue-1"
        sess["status"] = "in_review"
        sess["assignee_id"] = "issue-1"
        sess["labels"].append({"id": self.cli.labels[contract.INTAKE_STAGE], "name": contract.INTAKE_STAGE})
        sess["metadata"]["mtw_ticket"] = issue_ticket
        sess["metadata"]["mtw_consumed"] = qa_ticket
        sess["metadata"]["mtw_native_claim"] = json.dumps({
            "ticket": issue_ticket,
            "role": "issue",
            "stage": contract.INTAKE_STAGE,
            "agent": "issue-1",
            "control_issue": "ctrl-1",
            "state": "assigned",
            "run_id": "run-iss-1",
        })
        self.cli.runs["qa-sess-1"].append({"id": "run-iss-1", "issue_id": "qa-sess-1", "agent_id": "issue-1", "status": "running"})

        # The description digest and the QA ticket are not the current Issuebot ticket.
        digest = "a" * 64
        sess["description"] = f"MTW_INTAKE {self.scope} {digest}"
        args = ["--workspace-id", "ws-1", "--project", "proj-1", "--scope", self.scope,
                "inspect", "--issue", "qa-sess-1", "--agent", "issue-1"]
        with patch.object(intake_handoff.multica_api, "cli", self.cli), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(copy_context().run(intake_handoff.main, args), 0)
            self.assertEqual(json.loads(out.getvalue())["ticket"], issue_ticket)
            for invalid in (digest, qa_ticket, ""):
                with self.assertRaisesRegex(ValueError, "ownership mismatch"):
                    copy_context().run(intake_handoff.main, args + ["--ticket", invalid])
            with patch.dict(sess["metadata"], mtw_consumed=issue_ticket), self.assertRaises(ValueError):
                copy_context().run(intake_handoff.main, args)
            with patch.dict(sess["metadata"], mtw_ticket=digest), self.assertRaises(ValueError):
                copy_context().run(intake_handoff.main, args)
            with patch.dict(self.cli.runs, {"qa-sess-1": []}), self.assertRaisesRegex(ValueError, "run changed"):
                copy_context().run(intake_handoff.main, args)
            with patch.dict(sess, assignee_id="other"), self.assertRaises(ValueError):
                copy_context().run(intake_handoff.main, args)
        inspected = intake_handoff.inspect_handoff(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=issue_ticket, agent="issue-1",
        )
        self.assertEqual(inspected["ticket"], issue_ticket)
        items = inspected["items"]
        self.assertEqual([item["kind"] for item in items], ["testcase", "catalog", "bug", "opt"])
        self.assertEqual(items[0]["feature_id"], "auth-login")
        self.assertEqual(items[0]["test_layers"], ["unit", "e2e"])
        self.assertEqual(items[2]["body"], "保存设置后页面空白")
        self.assertEqual(items[3]["body"], "合并重复查询")
        expected_priorities = {"testcase": "high", "bug": "high", "opt": "low"}
        for item in (items[0], items[2], items[3]):
            self.assertEqual(item["issue_priority"], expected_priorities[item["kind"]])

        # Issuebot supplies the duplicate decision after reviewing issue history.
        history = self.cli.add_issue(
            "historical-bug", title=items[2]["title"], status="done", desc=items[2]["body"],
        )
        self.cli.caller_id = "issue-1"
        expected_labels = {
            "testcase": "mtw:type:testcase",
            "catalog": "mtw:type:catalog",
            "opt": "mtw:type:optimization",
        }
        results = [{
            "draft_id": bug["draft_id"], "status": "duplicate",
            "issue_id": history["id"], "identifier": history["identifier"],
        }]
        for item in (items[0], items[1], items[3]):
            created = intake_handoff.submit_as_issuebot(
                self.cli, project="proj-1", scope=self.scope,
                kind=item["kind"], title=item["title"], body=item["body"], agent="issue-1",
                source_issue="qa-sess-1", source_ticket=issue_ticket, draft_id=item["id"],
            )
            self.assertEqual(created["status"], "created")
            self.assertIn(contract.ISSUE_BUG_SOURCE_LABEL, created["labels"])
            self.assertIn(expected_labels[item["kind"]], created["labels"])
            if item["kind"] in expected_priorities:
                self.assertEqual(self.cli.issues[created["id"]]["priority"], expected_priorities[item["kind"]])
            results.append({"draft_id": item["id"], "status": "created", "issue_id": created["id"], "identifier": created["identifier"]})

        comments_before = list(self.cli.comments["qa-sess-1"])
        with self.assertRaisesRegex(ValueError, "every staged draft_id"):
            intake_handoff.finalize_handoff(
                self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
                ticket=issue_ticket, agent="issue-1", results=results[1:], wake=False,
            )
        self.assertEqual(self.cli.comments["qa-sess-1"], comments_before)
        self.assertNotIn("mtw_intake_receipt", sess["metadata"])
        self.assertEqual(sess["metadata"]["mtw_result"], f"{qa_ticket}:intake")

        fin = intake_handoff.finalize_handoff(
            self.cli, project="proj-1", scope=self.scope, issue_id="qa-sess-1",
            ticket=issue_ticket, agent="issue-1", results=results,
        )
        self.assertEqual(fin["result"], f"{issue_ticket}:done")
        receipt = intake_handoff.parse_intake_receipt(
            self.cli.issues["qa-sess-1"]["metadata"]["mtw_intake_receipt"],
            expected_ticket=issue_ticket,
            expected_ids={draft["draft_id"] for draft in (s1, s2, bug, opt)},
        )
        self.assertEqual(receipt, {"version": 1, "ticket": issue_ticket, "results": results})
        self.assertEqual(sess["metadata"]["mtw_result"], f"{issue_ticket}:done")
        self.assertEqual([row["id"] for row in self.cli.issues.values() if row["title"] == history["title"]],
                         [history["id"]])

    def test_draining_preserves_registered_drafts_and_allows_handoff(self):
        ticket = self._start_qa_session()
        owner = dict(project="proj-1", scope=self.scope, issue_id="qa-sess-1", ticket=ticket, agent="qa-1")
        intake_handoff.stage_finding(
            self.cli, **owner, kind="bug", title="保存失败", description="保存后出现空白页面",
        )
        sess = self.cli.issues["qa-sess-1"]
        requests_before = sess["metadata"]["mtw_intake_requests"]
        comments_before = list(self.cli.comments["qa-sess-1"])
        self.cli.issues["ctrl-1"]["metadata"]["mtw_native_work_window"] = json.dumps({
            "mode": "drain", "state": "armed", "issue_ids": ["qa-sess-1"], "timezone": "UTC",
        })

        with self.assertRaises(IntakeClosed):
            intake_handoff.stage_finding(
                self.cli, **owner, kind="bug", title="加载失败", description="加载后出现空白页面",
            )
        self.assertEqual(sess["metadata"]["mtw_intake_requests"], requests_before)
        self.assertEqual(self.cli.comments["qa-sess-1"], comments_before)
        self.assertEqual(set(self.cli.issues), {"ctrl-1", "qa-sess-1"})

        result = intake_handoff.handoff_to_issuebot(self.cli, **owner, wake=False)
        self.assertEqual(result["count"], 1)
        self.assertEqual(sess["metadata"]["mtw_result"], f"{ticket}:intake")


class UnifiedTwoStepDispatchAndVerifyTest(unittest.TestCase):
    def test_existing_only_dispatches_issuebot_tickets_added_after_the_mode_switch(self):
        d, cli, cfg = self._make_dispatcher("dev")
        scope = cfg["native_scope"]
        cli.issues["ctrl-1"]["metadata"].update({
            contract.WORK_MODE_KEY: "existing-only",
            contract.WORK_SCHEDULE_KEY: contract.encode_work_schedule(contract.default_work_schedule()),
        })
        d._verify_control()
        # The queue is initially empty. Later Issuebot tickets of every execution
        # kind still enter the ordinary routing flow, without a fixed batch.
        d._run_dev_lane(list(cli.issues.values()))
        expected = {"bug": "dev-1", "catalog": "feat-1", "testcase": "tc-1", "explore": "qa-1"}
        for kind in expected:
            cli.add_issue(kind, title=f"mtw:[{kind}] 手工需求", status="backlog",
                          labels=[f"mtw:type:{kind}", contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                          creator_id="issue-1", meta={"mtw_native_scope": scope})
        d._run_dev_lane(list(cli.issues.values()))
        for iid, assignee in expected.items():
            self.assertEqual(cli.issues[iid]["assignee_id"], assignee)

    def test_existing_only_skips_all_automatic_planning_probes(self):
        exp, cli, _ = self._make_dispatcher("qa")
        cli.issues["ctrl-1"]["metadata"][contract.WORK_MODE_KEY] = "existing-only"
        exp._verify_control()
        with patch.object(exp, "_gh_branch_tip", side_effect=AssertionError("automatic exploration")), \
             patch.object(exp, "_collect_probe_drafts", side_effect=AssertionError("automatic probes")):
            exp._run_qa_lane(list(cli.issues.values()))
            exp._plan_unified_explore_intake(list(cli.issues.values()), [])
        self.assertEqual(set(cli.issues), {"ctrl-1"})

    def test_existing_only_fences_creation_if_mode_changes_after_planning(self):
        exp, cli, _ = self._make_dispatcher("qa")
        original = exp._set_meta

        def switch_mode(iid, key, value, **kwargs):
            original(iid, key, value, **kwargs)
            if key == "mtw_native_qa_session":
                cli.issues["ctrl-1"]["metadata"][contract.WORK_MODE_KEY] = "existing-only"

        exp._set_meta = switch_mode
        created = exp._create_explore_intake_carrier(
            drafts=[dict(id="draft", kind="catalog", title="mtw:[catalog] 缺口", body="补齐清单")], tip="a" * 40)
        self.assertFalse(created)
        self.assertEqual(set(cli.issues), {"ctrl-1"})
        self.assertNotIn("mtw_native_qa_session", cli.issues["ctrl-1"]["metadata"])

    def _make_dispatcher(self, mode):
        from setup_workflow import WORKFLOW_VERSION
        cfg = {
            "workspace": "ws-1",
            "project": "proj-1",
            "repository": "github.com/org/repo",
            "branch": "main",
            "workflow_version": WORKFLOW_VERSION,
            "tech_lead": "lead-1",
            "merge_policy": "auto",
            "ci_mode": "verify-only",
            "ci_checks": [],
            "control_issue": "ctrl-1",
            "dispatcher_agent": "dispatch-1",
            "explore_agent": "explore-1",
            "unified_intake": True,
            "scan_publish": "split",
            "test_publish": "allow",
            "issue_origin_agent_ids": ["issue-1"],
            "qa_origin_agent_ids": ["qa-1"],
            "test_origin_agent_ids": ["tc-1"],
            "verify_origin_agent_ids": ["ver-1"],
            "issuebot_agent": {"id": "issue-1", "runtime_id": "rt-1", "name": "mtw:Issue-a", "max_concurrent_tasks": 3},
            "pools": {
                "qa": [{"id": "qa-1", "runtime_id": "rt-1", "name": "mtw:QA-a", "max_concurrent_tasks": 1}],
                "dev": [{"id": "dev-1", "runtime_id": "rt-1", "name": "mtw:Dev-a", "max_concurrent_tasks": 1}],
                "scan": [{"id": "feat-1", "runtime_id": "rt-1", "name": "mtw:Feature-a", "max_concurrent_tasks": 1}],
                "testcase": [{"id": "tc-1", "runtime_id": "rt-1", "name": "mtw:Testcase-a", "max_concurrent_tasks": 1}],
                "review": [{"id": "rev-1", "runtime_id": "rt-1", "name": "mtw:Review-a", "max_concurrent_tasks": 1}],
                "verify": [{"id": "ver-1", "runtime_id": "rt-1", "name": "mtw:Verify-a", "max_concurrent_tasks": 1}],
            },
        }
        scope = contract.scope_digest(cfg)
        cfg["native_scope"] = scope
        cli = FakeCLI(scope=scope)
        cli.runtimes["rt-1"] = {"id": "rt-1", "daemon_id": "d-1", "status": "online", "provider": "codex"}

        def scope_line(name, role):
            from setup_workflow import scope_marker
            return scope_marker(cfg, name, role)

        ws_policy = 'MTW_ISSUE_WORKSPACE {"root":"/tmp/wt"}'
        cli.agents["issue-1"] = {
            "id": "issue-1", "name": "mtw:Issue-a", "runtime_id": "rt-1", "max_concurrent_tasks": 3,
            "instructions": __import__("native").render_admin_node(
                cfg,
                {
                    "role": "Issuebot",
                    "skill": "multica-issuebot-intake",
                    "agent_name": "mtw:Issue-a",
                    "max_concurrent_tasks": 3,
                },
                SCOPE=scope,
            ),
        }
        cli.agents["qa-1"] = {
            "id": "qa-1", "name": "mtw:QA-a", "runtime_id": "rt-1", "max_concurrent_tasks": 1,
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1", "MTW_NATIVE_LABEL_PREFIX mtw:", "MTW_NATIVE_QA_BUDGET 3",
                "MTW_NATIVE_CONCURRENCY 1", scope_line("mtw:QA-a", "qa"),
            ]),
        }
        cli.agents["dev-1"] = {
            "id": "dev-1", "name": "mtw:Dev-a", "runtime_id": "rt-1", "max_concurrent_tasks": 1,
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1", "MTW_NATIVE_LABEL_PREFIX mtw:", "MTW_NATIVE_ISSUE_WORKTREE 1",
                contract.DELIVERY_MARKER, ws_policy, "MTW_NATIVE_CONCURRENCY 1", scope_line("mtw:Dev-a", "dev"),
            ]),
        }
        cli.agents["feat-1"] = {
            "id": "feat-1", "name": "mtw:Feature-a", "runtime_id": "rt-1", "max_concurrent_tasks": 1,
            "instructions": "\n".join([
                "MTW_NATIVE_FEATUREBOT 1", "MTW_NATIVE_ISSUE_WORKTREE 1", contract.DELIVERY_MARKER,
                ws_policy, scope_line("mtw:Feature-a", "scan"),
            ]),
        }
        cli.agents["tc-1"] = {
            "id": "tc-1", "name": "mtw:Testcase-a", "runtime_id": "rt-1", "max_concurrent_tasks": 1,
            "instructions": "\n".join([
                "MTW_NATIVE_TESTCASEBOT 1", "MTW_NATIVE_ISSUE_WORKTREE 1", contract.DELIVERY_MARKER,
                ws_policy, scope_line("mtw:Testcase-a", "testcase"),
            ]),
        }
        cli.agents["rev-1"] = {
            "id": "rev-1", "name": "mtw:Review-a", "runtime_id": "rt-1", "max_concurrent_tasks": 1,
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1", "MTW_NATIVE_LABEL_PREFIX mtw:", "MTW_NATIVE_ISSUE_WORKTREE 1",
                contract.DELIVERY_MARKER, ws_policy, "MTW_NATIVE_CONCURRENCY 1", scope_line("mtw:Review-a", "review"),
            ]),
        }
        cli.agents["ver-1"] = {
            "id": "ver-1", "name": "mtw:Verify-a", "runtime_id": "rt-1", "max_concurrent_tasks": 1,
            "instructions": "\n".join([
                "MTW_NATIVE_WORKER 1", "MTW_NATIVE_LABEL_PREFIX mtw:", "MTW_NATIVE_ISSUE_WORKTREE 1",
                contract.DELIVERY_MARKER, contract.CI_MARKER, contract.MERGE_SLOT_MARKER,
                "MTW_VERIFY_DELIVERY allow", "MTW_VERIFY_MERGE allow", ws_policy,
                "MTW_NATIVE_CONCURRENCY 1", scope_line("mtw:Verify-a", "verify"),
            ]),
        }
        cli.add_issue(
            "ctrl-1", title="mtw:[control] state", status="cancelled",
            labels=[contract.CONTROL_LABEL], desc=contract.control_description(scope),
            meta={"mtw_native_scope": scope, "mtw_dispatcher_id": "dispatch-1"},
        )
        def gh(*args, parse_json=True):
            if args == ("api", "repos/org/repo/git/ref/heads/main"):
                return dict(object=dict(sha="a" * 40))
            if len(args) == 2 and "/contents/.mtw/features/index.json?ref=" in args[1]:
                doc = dict(format="mtw-features-v1", scope=scope, repository=cfg["repository"],
                           branch="main", head="a" * 40, categories={})
                return dict(type="file", content=base64.b64encode(json.dumps(doc).encode()).decode())
            raise AssertionError(f"Unexpected gh call: {args}")

        io = native_dispatch.DispatcherIO(
            cli_fn=cli,
            gh_fn=gh,
            now_fn=lambda: datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc),
        )
        d = native_dispatch.NativeDispatcher(cfg, mode=mode, io=io)
        d._control_meta = dict(cli.issues["ctrl-1"]["metadata"])
        d._inspect_pools()
        return d, cli, cfg

    def _idle_dispatch(self, capacity=1, *, before_wake=None, lose_reply=False):
        d, cli, cfg = self._make_dispatcher("dev")
        cfg["pools"]["qa"][0]["max_concurrent_tasks"] = capacity
        cli.agents["qa-1"]["max_concurrent_tasks"] = capacity
        cli.agents["qa-1"]["instructions"] = cli.agents["qa-1"]["instructions"].replace(
            "MTW_NATIVE_CONCURRENCY 1", f"MTW_NATIVE_CONCURRENCY {capacity}")
        now = d.io.now()
        for lane, spec in native_dispatch.rule_specs(cfg).items():
            cli.autopilots[lane] = dict(
                id=lane, workspace_id=cli.workspace, project_id=cli.project, description=spec["prompt"],
                execution_mode="run_only", status="active", assignee_id="dispatch-1" if lane == "dev" else "explore-1",
                _triggers=[dict(enabled=True, kind="schedule", cron_expression=spec["cron"], timezone="Asia/Shanghai",
                                next_run_at=(now + timedelta(minutes=7)).isoformat())])
        cli.issues["ctrl-1"]["metadata"][contract.WORK_MODE_KEY] = "explore"
        runs = {"dev": [dict(id="current", autopilot_id="dev", status="running", created_at=now.isoformat())],
                "qa": []}

        def api(*args, **kwargs):
            if args[:2] == ("autopilot", "runs"):
                if before_wake and args[2:] == ("qa", "--limit", "10"):
                    before_wake(cli)
                rows = runs[args[2]]
                return dict(runs=list(rows), total=len(rows))
            if args[:2] == ("autopilot", "trigger"):
                self.assertEqual(args[2:], ("qa",))
                row = dict(id="wake", autopilot_id="qa", status="queued", created_at=now.isoformat())
                runs["qa"].insert(0, row)
                if lose_reply:
                    raise RuntimeError("private CLI error")
                return {"run": row}
            return cli(*args, **kwargs)

        def gh(*args, **kwargs):
            if args[1].startswith("repos/org/repo/actions/runs?"):
                return dict(workflow_runs=[], total_count=0)
            return d.io.gh(*args, **kwargs)

        def dispatch(*, dry_run=False):
            io = native_dispatch.DispatcherIO(cli_fn=api, gh_fn=gh, now_fn=lambda: now)
            dev = native_dispatch.NativeDispatcher(cfg, mode="dev", io=io, dry_run=dry_run, task_id="current")
            dev.require_live_trigger = not dry_run
            return dev.run()

        return dispatch, cli, runs["qa"]

    def test_idle_dispatch_wakes_explorebot_once_without_creating_tickets(self):
        dispatch, cli, runs = self._idle_dispatch()
        preview = dispatch(dry_run=True)
        self.assertEqual(preview["idle_exploration"]["status"], "would_request")
        self.assertEqual((runs, preview["writes"]), ([], 0))
        result = dispatch()
        self.assertEqual(result["idle_exploration"], {"status": "queued", "run_id": "wake"})
        self.assertEqual(result["writes"], 1)
        dispatch()
        runs[0]["status"] = "completed"
        dispatch()
        self.assertEqual(len(runs), 1)
        self.assertEqual(set(cli.issues), {"ctrl-1"})

    def test_idle_dispatch_rechecks_control_and_does_not_replay_an_uncertain_wake(self):
        def pause(cli):
            cli.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"] = "manual"

        dispatch, cli, runs = self._idle_dispatch(before_wake=pause)
        dispatch()
        self.assertEqual(runs, [])
        self.assertEqual(cli.issues["ctrl-1"]["metadata"]["mtw_native_operator_hold"], "manual")

        dispatch, cli, runs = self._idle_dispatch(lose_reply=True)
        report = dispatch()
        self.assertEqual(report["exit_reason"], "completed")
        self.assertEqual(report["idle_exploration"]["status"], "deferred")
        self.assertNotIn("private CLI error", str(report))
        dispatch()
        self.assertEqual(len(runs), 1)

    def test_idle_dispatch_preserves_exploration_fences(self):
        for fence in ("paused", "imminent", "disabled", "zero", "existing-only", "maintenance", "hold",
                      "intake", "busy", "unavailable", "findings"):
            with self.subTest(fence=fence):
                dispatch, cli, runs = self._idle_dispatch()
                qa = cli.autopilots["qa"]
                meta = cli.issues["ctrl-1"]["metadata"]
                if fence == "paused":
                    qa["status"] = "paused"
                elif fence == "imminent":
                    qa["_triggers"][0]["next_run_at"] = "2026-12-24T06:02:00Z"
                elif fence == "disabled":
                    qa["_triggers"][0]["enabled"] = False
                elif fence == "zero":
                    meta[contract.EXPLORE_PERCENT_KEY] = "0"
                elif fence == "existing-only":
                    meta[contract.WORK_MODE_KEY] = "existing-only"
                elif fence == "maintenance":
                    meta["mtw_native_maintenance"] = "handoff-only"
                elif fence == "hold":
                    meta["mtw_native_operator_hold"] = "manual"
                elif fence == "intake":
                    cli.add_issue("pending", title="intake", status="blocked",
                                  meta={"mtw_intake_origin": "explorebot"})
                elif fence == "busy":
                    cli.runs["other"] = [dict(id="busy", agent_id="qa-1", status="running")]
                elif fence == "unavailable":
                    cli.runtimes["rt-1"]["status"] = "offline"
                elif fence == "findings":
                    for i in range(15):
                        cli.add_issue(str(i), title="waiting", status="blocked", labels=["mtw:type:bug"])
                dispatch()
                self.assertEqual(runs, [])

    def test_idle_dispatch_respects_ready_work_and_fixture_retry_budget(self):
        for waiting, capacity, expected in ((False, 1, 0), (True, 1, 0), (True, 2, 1)):
            with self.subTest(waiting=waiting, capacity=capacity):
                dispatch, cli, runs = self._idle_dispatch(capacity)
                meta = {"mtw_native_scope": cli.scope}
                if waiting:
                    meta.update(mtw_consumed="previous", mtw_qa_retry=json.dumps(
                        dict(ticket="previous", count=1, reason="wait_fixture", retry_at=1900000000)))
                cli.add_issue("existing", title="mtw:[explore] existing", creator_id="issue-1", meta=meta,
                              labels=[contract.EXPLORE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"])
                dispatch()
                self.assertEqual(cli.issues["existing"]["assignee_id"], None if waiting else "qa-1")
                self.assertEqual(len(runs), expected)

    def test_finished_qa_enters_shared_intake_queue_immediately(self):
        for mode, change in (("dev", ""), ("qa_handoff", ""), ("dev", "drafts"),
                             ("dev", "blocked"), ("dev", "interrupted")):
            with self.subTest(mode=mode, change=change):
                d, cli, cfg = self._make_dispatcher(mode)
                ticket = "100.abc.qa.qa-1"
                claim = dict(ticket=ticket, role="qa", agent="qa-1", run_id="r", state="assigned")
                drafts = json.dumps(dict(version=1, source="qabot", ticket=ticket, items=[
                    dict(id="a", kind="bug", title="login", comment_id="c")]))
                item = cli.add_issue("session", title="QA", status="in_progress", assignee="qa-1",
                    labels=[contract.EXPLORE_LABEL], meta=dict(mtw_native_scope=cfg["native_scope"],
                        mtw_ticket=ticket, mtw_result=ticket + ":intake", mtw_native_claim=json.dumps(claim),
                        mtw_intake_requests=drafts))
                cli.runs["session"].append(dict(id="r", agent_id="qa-1", status="completed"))
                settle = d._run_dev_lane if mode == "dev" else d._run_qa_lane
                assign = d._claim_and_assign

                def change_before_claim(*args, **kwargs):
                    if change == "drafts":
                        item["metadata"]["mtw_intake_requests"] = drafts.replace("login", "changed")
                    elif change == "blocked":
                        item["blocked_count"] = 1
                    return assign(*args, **kwargs)

                def snapshot():
                    return cli("issue", "list")["issues"]

                if change == "interrupted":
                    with patch.object(d, "_finish_handoff", side_effect=RuntimeError("interrupted")), \
                            self.assertRaisesRegex(RuntimeError, "interrupted"):
                        settle(snapshot())
                    d.writes = 0
                with patch.object(d, "_claim_and_assign", side_effect=change_before_claim) as attempt:
                    settle(snapshot())
                    attempt.assert_called_once()
                self.assertEqual(item["metadata"]["mtw_consumed"], ticket)
                if change in ("drafts", "blocked"):
                    settle(snapshot())
                    self.assertIsNone(item["assignee_id"])
                    continue
                self.assertEqual(item["assignee_id"], "issue-1")
                self.assertEqual(json.loads(item["metadata"]["mtw_native_claim"])["input"], drafts)
                settle(snapshot())
                self.assertEqual(len(cli.runs["session"]), 2)

    def test_explore_drafts_keep_distinct_paths_and_stop_at_duplicate(self):
        from test_qa_paths import path

        exp, _, _ = self._make_dispatcher("qa")
        worker = exp._pool_status["qa"][0]
        worker["limit"] = 4
        exp._gh_branch_tip = lambda: "a" * 40
        exp._collect_probe_drafts = lambda *_: []
        exp._select_next_qa_target = MagicMock(side_effect=[
            dict(category="game", feature={"id": " dialogue "}, path=path(pid), worker=worker)
            for pid in ("opening", "ending", "opening")
        ])
        exp._create_explore_intake_carrier = MagicMock()
        exp._run_qa_lane([])

        drafts = exp._create_explore_intake_carrier.call_args.kwargs["drafts"]
        self.assertEqual([d["title"] for d in drafts],
                         ["mtw:[explore] dialogue / opening", "mtw:[explore] dialogue / ending"])
        for draft in drafts:
            self.assertEqual(draft["feature_id"], "dialogue")
            self.assertEqual(draft["path_id"], draft["title"].split(" / ")[-1])
            self.assertEqual(draft["priority"], "P1")
            self.assertIn("MTW_QA_PATH", draft["body"])

    def test_explore_percent_rounds_each_batch_independently(self):
        exp, cli, cfg = self._make_dispatcher("qa")
        meta = cli.issues[cfg["control_issue"]]["metadata"]
        meta[contract.EXPLORE_PERCENT_KEY] = "60"
        exp._pool_status["qa"][0]["limit"] = 6
        exp._gh_branch_tip = lambda: "a" * 40
        exp._collect_probe_drafts = lambda *_: []
        exp._create_explore_intake_carrier = MagicMock(return_value=True)
        expected = [0, 1, 1, 2, 2, 3, 3]
        for count in [6, 6, 1, 1, 0, 2, 3, 4, 5, 6]:
            exp.writes = 0
            exp._verify_control()
            exp._create_explore_intake_carrier.reset_mock()
            targets = [dict(nonce=f"session-{i}", title=str(i), priority="P1", feature_id=str(i), body="body")
                       for i in range(count)]
            exp._next_qa_session = MagicMock(side_effect=targets + [None])
            exp._run_qa_lane([])
            call = exp._create_explore_intake_carrier.call_args
            drafts = call.kwargs["drafts"] if call else []
            self.assertEqual(bool(call), bool(drafts))
            self.assertEqual([d["title"] for d in drafts], [str(i) for i in range(expected[count])])
            self.assertEqual(exp.writes, 0)

    def test_packaged_explore_limit_applies_without_online_settings_and_after_updates(self):
        for percent, expected in ((None, 3), (0, 0), (50, 3), (60, 3), (100, 3)):
            with self.subTest(percent=percent):
                exp, cli, cfg = self._make_dispatcher("qa")
                if percent is not None:
                    cli.issues[cfg["control_issue"]]["metadata"][contract.EXPLORE_PERCENT_KEY] = str(percent)
                exp._verify_control()
                exp._pool_status["qa"][0]["limit"] = 12
                exp._gh_branch_tip = lambda: "a" * 40
                probes = [dict(kind=kind) for kind in ("catalog", "testcase", "catalog", "testcase")]
                exp._collect_probe_drafts = lambda *_: list(probes)
                exp._create_explore_intake_carrier = MagicMock(return_value=True)
                targets = [dict(nonce=f"session-{i}", title=str(i), priority="P1", feature_id=str(i), body="body")
                           for i in range(12)]
                exp._next_qa_session = MagicMock(side_effect=targets + [None])
                exp._run_qa_lane([])
                drafts = exp._create_explore_intake_carrier.call_args.kwargs["drafts"]
                self.assertEqual(drafts[:len(probes)], probes)
                self.assertEqual([d["title"] for d in drafts[len(probes):]],
                                 [str(i) for i in range(expected)])
                if percent is not None:
                    self.assertEqual(exp._next_qa_session.call_count, {0: 0, 50: 5, 60: 5, 100: 3}[percent])

    def test_explore_percent_rounds_half_up_and_leaves_probes_alone(self):
        exp, cli, cfg = self._make_dispatcher("qa")
        meta = cli.issues[cfg["control_issue"]]["metadata"]
        exp._gh_branch_tip = lambda: "a" * 40
        probes = [dict(kind=kind) for kind in ("catalog", "testcase")]
        exp._collect_probe_drafts = lambda *_: list(probes)
        exp._create_explore_intake_carrier = MagicMock(return_value=True)
        exp._next_qa_session = MagicMock(return_value=dict(
            nonce="n", title="explore", priority="P1", feature_id="x", body="body"))
        meta[contract.EXPLORE_PERCENT_KEY] = "0"
        exp._verify_control()
        exp._run_qa_lane([])
        exp._next_qa_session.assert_not_called()
        self.assertEqual(exp._create_explore_intake_carrier.call_args.kwargs["drafts"], probes)
        for percent, expected in [(49, 0), (50, 1), (60, 1), (100, 1)]:
            meta[contract.EXPLORE_PERCENT_KEY] = str(percent)
            exp._verify_control()
            exp._next_qa_session.reset_mock()
            exp._run_qa_lane([])
            self.assertEqual(exp._next_qa_session.call_count, expected)
            drafts = exp._create_explore_intake_carrier.call_args.kwargs["drafts"]
            self.assertEqual(drafts[:2], probes)
            self.assertEqual(len(drafts), 2 + expected)

    def test_direct_deploy_wait_allows_refactor_after_missing_sweep_target(self):
        exp, _, _ = self._make_dispatcher("qa")
        exp.unified_intake = False
        worker = exp._pool_status["qa"][0]
        worker.update(has_qa_sweep=True, has_qa_refactor=False)
        exp._settle_and_dispatch_explore_items = lambda *_: dict(
            deploy_tip="a" * 40, deploy_unavailable=False, deploy_running=True, check_live=True, live=False)
        exp._should_dispatch_sweep = exp._should_dispatch_refactor = lambda _: True
        exp._select_next_sweep_target = MagicMock(return_value=None)
        exp._gh_list_code_modules = lambda _: ["backend"]
        exp._select_next_qa_target = MagicMock()
        exp._claim_and_assign = MagicMock(return_value=False)
        exp._run_qa_lane([])
        exp._select_next_sweep_target.assert_called_once()
        exp._select_next_qa_target.assert_not_called()
        exp._claim_and_assign.assert_not_called()

        worker["has_qa_refactor"] = True
        exp._run_qa_lane([])
        exp._claim_and_assign.assert_called_once()
        issue, role, chosen = exp._claim_and_assign.call_args.args
        self.assertIs(chosen, worker)
        self.assertEqual(role, "qa")
        self.assertTrue(issue["title"].startswith("mtw:[explore] refactor:backend-"))
        self.assertIn("qa_mode=refactor", issue["description"])

    def test_step1_explorebot_queues_unified_intake_and_step2_dispatchbot_routes_all(self):
        from test_qa_paths import path
        import qa_paths
        # Step 1: Explorebot (mode="qa") queues ONE unassigned mtw:type:explore + mtw:intake:pending carrier
        # containing catalog/testcase/explore drafts WITHOUT directly assigning QAbot or Issuebot.
        exp, cli, cfg = self._make_dispatcher("qa")
        cli.agents["qa-1"]["instructions"] += "\n" + qa_paths.PATH_MARKER
        exp._inspect_pools()
        tip = "a" * 40
        exp._gh_branch_tip = lambda: tip
        exp._probe_catalog_summary = lambda _tip: {"status": "behind", "head": "b" * 40, "path": ".mtw/features/index.json"}
        exp._probe_testcase_targets = lambda _tip, _sum: []
        exp._select_next_qa_target = lambda _tip, _all: {
            "category": "Auth",
            "part_path": ".mtw/features/index.json",
            "feature": {"id": "auth-login", "name": "登录鉴权", "focus": "验证登录主链路"},
            "path": path("login-flow"),
            "priority": "P0",
            "worker": exp._pool_status["qa"][0],
        }
        exp._run_qa_lane(list(cli.issues.values()))

        carriers = [
            i for i in cli.issues.values()
            if i["metadata"].get("mtw_intake_origin") == "explorebot"
        ]
        self.assertEqual(len(carriers), 1)
        carrier = carriers[0]
        self.assertEqual(carrier["status"], "in_review")
        self.assertIsNone(carrier["assignee_id"])
        carrier_labels = {l["name"] for l in carrier["labels"]}
        self.assertIn(contract.EXPLORE_LABEL, carrier_labels)
        self.assertIn(contract.INTAKE_STAGE, carrier_labels)
        reqs = intake_handoff.parse_intake_requests(carrier["metadata"]["mtw_intake_requests"])
        self.assertEqual({item["kind"] for item in reqs["items"]}, {"catalog", "explore"})
        explore_draft, = [item for item in reqs["items"] if item["kind"] == "explore"]
        self.assertEqual((explore_draft["feature_id"], explore_draft["path_id"]),
                         ("auth-login", "login-flow"))

        # Step 2: Dispatchbot (mode="dev") picks up the carrier and assigns it to Issuebot!
        io = native_dispatch.DispatcherIO(
            cli_fn=cli,
            gh_fn=exp.io.gh,
            now_fn=lambda: datetime(2026, 12, 24, 6, 1, 0, tzinfo=timezone.utc),
        )
        disp = native_dispatch.NativeDispatcher(cfg, mode="dev", io=io)
        disp._control_meta = dict(cli.issues["ctrl-1"]["metadata"])
        disp._inspect_pools()
        disp._run_dev_lane(list(cli.issues.values()))
        self.assertEqual(cli.issues[carrier["id"]]["assignee_id"], "issue-1")

        # Issuebot inspects, creates real mtw:type:catalog and mtw:type:explore tickets (mtw:source:issuebot), and finalizes
        issue_ticket = cli.issues[carrier["id"]]["metadata"]["mtw_ticket"]
        inspected = intake_handoff.inspect_handoff(
            cli, project="proj-1", scope=cfg["native_scope"],
            issue_id=carrier["id"], ticket=issue_ticket, agent="issue-1",
        )
        cli.caller_id = "issue-1"
        results = []
        created_by_kind = {}
        for item in inspected["items"]:
            created = intake_handoff.submit_as_issuebot(
                cli, project="proj-1", scope=cfg["native_scope"],
                kind=item["kind"], title=item["title"], body=item["body"], agent="issue-1",
            )
            created_by_kind[item["kind"]] = created["id"]
            results.append({"draft_id": item["id"], "status": "created", "issue_id": created["id"], "identifier": created["identifier"]})
        intake_handoff.finalize_handoff(
            cli, project="proj-1", scope=cfg["native_scope"],
            issue_id=carrier["id"], ticket=issue_ticket, agent="issue-1", results=results,
        )
        cli.runs[carrier["id"]][-1]["status"] = "completed"

        # Step 2 next pass: Dispatchbot closes the carrier and dispatches:
        #   mtw:type:catalog -> Featurebot, mtw:type:explore -> QAbot!
        disp.writes = 0
        disp.write_limit = 60
        disp._inspect_pools()
        open_rows = [i for i in cli.issues.values() if i["status"] not in ("done", "cancelled")]
        disp._run_dev_lane(open_rows)

        self.assertEqual(cli.issues[carrier["id"]]["status"], "done")
        self.assertEqual(cli.issues[created_by_kind["catalog"]]["assignee_id"], "feat-1")
        self.assertEqual(cli.issues[created_by_kind["explore"]]["assignee_id"], "qa-1")
        self.assertEqual(cli.issues[created_by_kind["explore"]]["status"], "in_progress")
        self.assertEqual(
            {k: cli.issues[created_by_kind["explore"]]["metadata"][k]
             for k in ("mtw_qa_feature_id", "mtw_qa_path_id")},
            {"mtw_qa_feature_id": "auth-login", "mtw_qa_path_id": "login-flow"},
        )

    def test_testcasebot_intake_returns_to_review_or_waits_for_product_bug(self):
        import work_handoff
        from test_work_handoff import finding, resolution
        d, cli, cfg = self._make_dispatcher("dev")
        scope = cfg["native_scope"]
        base_sha, head_sha, tree_sha = "1" * 40, "2" * 40, "3" * 40

        # Case A: Testcasebot passes tests AND finds a real product bug -> --after review
        cli.add_issue(
            "tc-bug-review", title="mtw:[testcase] [P0] auth-login", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )
        d._run_dev_lane(list(cli.issues.values()))
        self.assertEqual(cli.issues["tc-bug-review"]["assignee_id"], "tc-1")
        tc_ticket = cli.issues["tc-bug-review"]["metadata"]["mtw_ticket"]
        tc_cand = f"{tc_ticket}:{base_sha}:{head_sha}:-:-:{tree_sha}"
        cli.issues["tc-bug-review"]["metadata"]["mtw_candidate"] = tc_cand

        staged = intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-review",
            ticket=tc_ticket, agent="tc-1", kind="bug",
            title="空密码未拦截返回500", description="测试提交空密码时服务端返回 500 而非 400",
        )
        self.assertEqual(staged["status"], "staged")
        with self.assertRaises(ValueError):
            intake_handoff.stage_finding(
                cli, project="proj-1", scope=scope, issue_id="tc-bug-review",
                ticket=tc_ticket, agent="tc-1", kind="catalog",
                title="不允许非 bug", description="testcasebot 只允许提 bug 单",
            )
        carrier = cli.issues["tc-bug-review"]
        carrier["metadata"][work_handoff.CHECKLIST] = work_handoff.update(carrier, finding(), "review-1", "prior")
        with self.assertRaisesRegex(ValueError, "Open findings"):
            intake_handoff.handoff_to_issuebot(cli, project="proj-1", scope=scope, issue_id="tc-bug-review",
                                              ticket=tc_ticket, agent="tc-1", after="review")
        self.assertNotIn("mtw_result", carrier["metadata"])
        evidence = Path(self.enterContext(tempfile.TemporaryDirectory())) / "resolved.json"
        evidence.write_text(json.dumps(resolution()), encoding="utf-8")
        ho = intake_handoff.handoff_to_issuebot(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-review",
            ticket=tc_ticket, agent="tc-1", after="review", checklist_file=evidence,
        )
        work_handoff.require_resolved(carrier)
        self.assertEqual(work_handoff.checklist(carrier)["items"][0]["resolution"]["candidate"], tc_cand)
        self.assertEqual(ho["after"], "review")
        cli.runs["tc-bug-review"][-1]["status"] = "completed"

        # Dispatchbot settles testcase:intake -> assigns mtw:intake:pending to Issuebot
        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))
        self.assertIn(contract.INTAKE_STAGE, {l["name"] for l in cli.issues["tc-bug-review"]["labels"]})
        self.assertEqual(cli.issues["tc-bug-review"]["assignee_id"], "issue-1")

        # Issuebot creates the real bug ticket and finalizes
        issue_ticket = cli.issues["tc-bug-review"]["metadata"]["mtw_ticket"]
        inspected = intake_handoff.inspect_handoff(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-review",
            ticket=issue_ticket, agent="issue-1",
        )
        cli.caller_id = "issue-1"
        bug = intake_handoff.submit_as_issuebot(
            cli, project="proj-1", scope=scope, kind="bug",
            title=inspected["items"][0]["title"], body=inspected["items"][0]["body"], agent="issue-1",
        )
        intake_handoff.finalize_handoff(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-review",
            ticket=issue_ticket, agent="issue-1",
            results=[{"draft_id": inspected["items"][0]["id"], "status": "created", "issue_id": bug["id"], "identifier": bug["identifier"]}],
        )
        cli.runs["tc-bug-review"][-1]["status"] = "completed"

        # Dispatchbot advances tc-bug-review -> mtw:review:pending (Reviewbot) AND routes new bug -> Devbot!
        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))
        tc_labels = {l["name"] for l in cli.issues["tc-bug-review"]["labels"]}
        self.assertIn("mtw:review:pending", tc_labels)
        self.assertNotIn(contract.INTAKE_STAGE, tc_labels)
        self.assertNotIn("mtw_intake_requests", cli.issues["tc-bug-review"]["metadata"])
        self.assertNotIn("mtw_intake_receipt", cli.issues["tc-bug-review"]["metadata"])
        self.assertNotIn("mtw_intake_after", cli.issues["tc-bug-review"]["metadata"])
        self.assertEqual(cli.issues["tc-bug-review"]["assignee_id"], "rev-1")
        self.assertEqual(cli.issues[bug["id"]]["assignee_id"], "dev-1")

        # A verified product bug is a dependency. Do not assign it to a person.
        cli.add_issue(
            "tc-bug-human", title="mtw:[testcase] [P0] checkout", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )
        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))
        tc2_ticket = cli.issues["tc-bug-human"]["metadata"]["mtw_ticket"]
        intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-human",
            ticket=tc2_ticket, agent="tc-1", kind="bug",
            title="结算页崩溃", description="进入结算页白屏导致 E2E 无法继续",
        )
        ho2 = intake_handoff.handoff_to_issuebot(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-human",
            ticket=tc2_ticket, agent="tc-1", after="human",
        )
        self.assertEqual(ho2["after"], "human")
        cli.runs["tc-bug-human"][-1]["status"] = "completed"

        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))
        self.assertEqual(cli.issues["tc-bug-human"]["assignee_id"], "issue-1")

        i2_ticket = cli.issues["tc-bug-human"]["metadata"]["mtw_ticket"]
        insp2 = intake_handoff.inspect_handoff(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-human",
            ticket=i2_ticket, agent="issue-1",
        )
        bug2 = intake_handoff.submit_as_issuebot(
            cli, project="proj-1", scope=scope, kind="bug",
            title=insp2["items"][0]["title"], body=insp2["items"][0]["body"], agent="issue-1",
        )
        intake_handoff.finalize_handoff(
            cli, project="proj-1", scope=scope, issue_id="tc-bug-human",
            ticket=i2_ticket, agent="issue-1",
            results=[{"draft_id": insp2["items"][0]["id"], "status": "created", "issue_id": bug2["id"], "identifier": bug2["identifier"]}],
        )
        cli.runs["tc-bug-human"][-1]["status"] = "completed"

        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))
        tc2_labels = {l["name"] for l in cli.issues["tc-bug-human"]["labels"]}
        self.assertEqual(cli.issues["tc-bug-human"]["status"], "todo")
        self.assertNotIn("mtw:need-human", tc2_labels)
        self.assertNotIn(contract.INTAKE_STAGE, tc2_labels)
        self.assertNotIn("mtw_intake_after", cli.issues["tc-bug-human"]["metadata"])
        self.assertNotIn("mtw_intake_requests", cli.issues["tc-bug-human"]["metadata"])
        self.assertNotIn("mtw_intake_receipt", cli.issues["tc-bug-human"]["metadata"])
        self.assertIsNone(cli.issues["tc-bug-human"]["assignee_id"])
        deps = json.loads(cli.issues["tc-bug-human"]["metadata"]["mtw_testcase_dependencies"])
        self.assertEqual(deps, dict(ticket=i2_ticket, bugs=[bug2["id"]]))
        d.writes = 0
        d._run_dev_lane(list(cli.issues.values()))
        self.assertIsNone(cli.issues["tc-bug-human"]["assignee_id"])
        cli.issues[bug2["id"]]["status"] = "done"
        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))
        self.assertEqual(cli.issues["tc-bug-human"]["status"], "in_progress")
        self.assertEqual(cli.issues["tc-bug-human"]["assignee_id"], "tc-1")

    def test_step2_routes_catalog_to_featurebot_skipping_review_and_testcase_to_testcasebot(self):
        d, cli, cfg = self._make_dispatcher("dev")
        scope = cfg["native_scope"]
        base_sha = "1" * 40
        head_sha = "2" * 40
        tree_sha = "3" * 40

        # 1. Catalog issue -> Featurebot -> Verifybot (skipping Reviewbot!)
        cli.add_issue(
            "cat-1", title="mtw:[catalog] 更新功能清单", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.CATALOG_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )
        # 2. Testcase issue -> Testcasebot -> Reviewbot
        cli.add_issue(
            "tc-issue-1", title="mtw:[testcase] [P0] auth-login 补充测试", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )

        d._run_dev_lane(list(cli.issues.values()))
        self.assertEqual(cli.issues["cat-1"]["assignee_id"], "feat-1")
        self.assertEqual(cli.issues["cat-1"]["status"], "in_progress")
        self.assertEqual(cli.issues["tc-issue-1"]["assignee_id"], "tc-1")
        self.assertEqual(cli.issues["tc-issue-1"]["status"], "in_progress")

        # Featurebot completes with TICKET:verify -> directly skips Review to mtw:verify:stage-1!
        cat_ticket = cli.issues["cat-1"]["metadata"]["mtw_ticket"]
        cat_cand = f"{cat_ticket}:{base_sha}:{head_sha}:-:-:{tree_sha}"
        cli.issues["cat-1"]["metadata"]["mtw_candidate"] = cat_cand
        cli.issues["cat-1"]["metadata"]["mtw_result"] = f"{cat_ticket}:verify"
        cli.runs["cat-1"][-1]["status"] = "completed"

        # Testcasebot completes with TICKET:review -> goes to mtw:review:pending!
        tc_ticket = cli.issues["tc-issue-1"]["metadata"]["mtw_ticket"]
        tc_cand = f"{tc_ticket}:{base_sha}:{head_sha}:-:-:{tree_sha}"
        cli.issues["tc-issue-1"]["metadata"]["mtw_candidate"] = tc_cand
        cli.issues["tc-issue-1"]["metadata"]["mtw_result"] = f"{tc_ticket}:review"
        cli.runs["tc-issue-1"][-1]["status"] = "completed"

        d.writes = 0
        d.write_limit = 60
        d._inspect_pools()
        d._run_dev_lane(list(cli.issues.values()))

        cat_labels = {l["name"] for l in cli.issues["cat-1"]["labels"]}
        self.assertIn("mtw:verify:stage-1", cat_labels)
        self.assertNotIn("mtw:review:pending", cat_labels)
        self.assertEqual(cli.issues["cat-1"]["metadata"]["mtw_reviewed"], f"skip-review:{cat_cand}")
        self.assertEqual(cli.issues["cat-1"]["assignee_id"], "ver-1")

        tc_labels = {l["name"] for l in cli.issues["tc-issue-1"]["labels"]}
        self.assertIn("mtw:review:pending", tc_labels)
        self.assertEqual(cli.issues["tc-issue-1"]["assignee_id"], "rev-1")

    def test_verify_skip_review_and_path_allowlist_guards(self):
        v_ticket = "300.v1.verify.ver-1"
        cand = f"200.s1.scan.feat-1:{'1'*40}:{'2'*40}:-:-:{'3'*40}"
        skip_tested = f"{v_ticket}:skip-review:{cand}"
        self.assertIsNone(native_verify.parse_tested(skip_tested, allow_skip_review=False))
        parsed = native_verify.parse_tested(skip_tested, allow_skip_review=True)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["review_ticket"], "skip-review")

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base = _git(repo, "rev-parse", "HEAD")

            io = native_verify.VerifyIO(workspace_id="ws-1")
            ver = native_verify.NativeVerifier(
                issue_id="i-1", workspace="ws-1", project="p-1",
                repository="github.com/org/repo", branch="main",
                agent_id="ver-1", tech_lead="lead-1", io=io,
            )

            # Catalog allows ONLY .mtw/features/*.json
            (repo / ".mtw" / "features").mkdir(parents=True)
            (repo / ".mtw" / "features" / "index.json").write_text("{}\n", encoding="utf-8")
            _git(repo, "add", ".mtw/features/index.json")
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.CATALOG_LABEL, base), [])

            (repo / "src").mkdir()
            (repo / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
            _git(repo, "add", "src/app.ts")
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.CATALOG_LABEL, base), ["catalog_disallowed_paths"])
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.TESTCASE_LABEL, base), ["testcase_disallowed_paths"])

            # Reset and stage strictly test files + manifest for testcase
            _git(repo, "reset", "--hard", base)
            (repo / ".mtw" / "tests").mkdir(parents=True)
            (repo / ".mtw" / "tests" / "manifest.json").write_text("{}\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "auth.test.ts").write_text("test('ok', () => {});\n", encoding="utf-8")
            _git(repo, "add", ".mtw/tests/manifest.json", "tests/auth.test.ts")
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.TESTCASE_LABEL, base), [])


class CodeReviewRegressionSuiteTest(unittest.TestCase):
    """Comprehensive regression tests for all code-review findings across Parts 2–5."""

    def test_feature_catalog_issue_worktree_allows_named_branch_and_preserves_detached_default(self):
        import os
        from repo_fixture import clone_fixture

        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            base_repo = parent / "repo"
            issue_wt = parent / "wt-cat-1"
            clone_fixture(base_repo)
            _git(base_repo, "remote", "set-url", "origin", "https://github.com/org/repo.git")
            gcfg = parent / "gitconfig"
            gcfg.write_text("[user]\n name = Reviewer\n email = reviewer@example.org\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_CONFIG_GLOBAL=str(gcfg), GIT_CONFIG_NOSYSTEM="1")
            branch_name = _git(base_repo, "branch", "--show-current")
            base_sha = _git(base_repo, "rev-parse", "HEAD")
            subprocess.run(
                ["git", "-C", str(base_repo), "worktree", "add", "-b", "mtw/cat-1", str(issue_wt), "HEAD"],
                env=env, check=True, capture_output=True,
            )
            cfg = {"workspace": "ws-1", "project": "proj-1", "repository": "github.com/org/repo", "branch": branch_name}
            scope = contract.scope_digest(cfg)
            cat_doc = {
                "format": "mtw-features-v1",
                "scope": scope,
                "repository": "github.com/org/repo",
                "branch": branch_name,
                "head": base_sha,
                "categories": {
                    "Auth": [{
                        "id": "auth-login",
                        "name": "Login",
                        "commit": base_sha,
                        "change": "Added login entry",
                        "priority": "P0",
                        "focus": "Login flow",
                        "regression": {
                            "id": "reg-auth-login",
                            "priority": "P0",
                            "precondition": "Opened /login",
                            "expected": "Logs in cleanly",
                            "evidence": "Screenshot of dashboard",
                        },
                    }],
                },
            }
            cat_file = issue_wt / ".mtw" / "features" / "index.json"
            cat_file.parent.mkdir(parents=True)
            cat_file.write_text(json.dumps(cat_doc), encoding="utf-8")
            _git(issue_wt, "add", ".mtw/features/index.json")

            common_args = [
                sys.executable, str(scripts_dir / "feature_catalog.py"),
                "--repo", str(issue_wt), "--path", ".mtw/features/index.json",
                "--workspace", "ws-1", "--project", "proj-1",
                "--repository", "github.com/org/repo", "--branch", branch_name,
                "--base", base_sha, "--mode", "allow",
            ]
            without_flag = subprocess.run(common_args, env=env, capture_output=True, text=True)
            self.assertNotEqual(without_flag.returncode, 0)
            self.assertIn("expected_detached_worktree", without_flag.stderr)

            with_flag = subprocess.run([*common_args, "--issue-worktree"], env=env, capture_output=True, text=True)
            self.assertEqual(with_flag.returncode, 0, with_flag.stderr)
            self.assertEqual(json.loads(with_flag.stdout)["features"], 1)

    def test_nested_playwright_root_and_scan_test_publish_authorization_boundaries(self):
        import dev_checks

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        d, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]

        # 1) _collect_probe_drafts suppresses testcase drafts when test_publish == "deny"
        d.test_publish = "deny"
        d._probe_catalog_summary = lambda _tip: {"status": "valid", "head": "a" * 40, "path": ".mtw/features/index.json"}
        d._probe_testcase_targets = lambda _tip, _sum: [{"id": "auth-login", "priority": "P0"}]
        self.assertEqual(d._collect_probe_drafts("a" * 40, [], []), [])
        d.test_publish = "allow"
        drafts = d._collect_probe_drafts("a" * 40, [], [])
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["kind"], "testcase")

        # 2) _run_dev_lane escalates catalog & testcase issues when publish is denied
        d.scan_publish = "deny"
        d.test_publish = "deny"
        cli.add_issue(
            "cat-denied", title="mtw:[catalog] update", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.CATALOG_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )
        cli.add_issue(
            "tc-denied", title="mtw:[testcase] [P0] login", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )
        d._run_dev_lane(list(cli.issues.values()))
        self.assertIn("mtw:need-human", {l["name"] for l in cli.issues["cat-denied"]["labels"]})
        self.assertIn("mtw:need-human", {l["name"] for l in cli.issues["tc-denied"]["labels"]})
        self.assertEqual(cli.issues["cat-denied"]["assignee_id"], "lead-1")
        self.assertEqual(cli.issues["tc-denied"]["assignee_id"], "lead-1")

        # 3) Nested playwright_root/playwright_test_dir and deny checks in native_verify & dev_checks
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            repo = root / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base = _git(repo, "rev-parse", "HEAD")

            native_state_doc = {
                "scan_git_authorization": {"publish": "deny"},
                "test_git_authorization": {
                    "publish": "deny",
                    "scope": {"playwright_root": "frontend", "playwright_test_dir": "e2e"},
                },
            }
            (home / "native.json").write_text(json.dumps(native_state_doc), encoding="utf-8")

            io = native_verify.VerifyIO(workspace_id="ws-1")
            ver = native_verify.NativeVerifier(
                issue_id="i-1", workspace="ws-1", project="proj-1",
                repository="github.com/org/repo", branch="main",
                agent_id="ver-1", tech_lead="lead-1", io=io,
            )
            ver.runtime_home = home
            grants = {
                "delivery": True,
                "merge": True,
                "ci_branch": "auto",
                "optimization": {"commit": "allow", "push": "allow", "merge": "allow"},
            }
            self.assertFalse(ver._can_commit_push(contract.CATALOG_LABEL, grants))
            self.assertFalse(ver._can_merge(contract.CATALOG_LABEL, grants))
            self.assertFalse(ver._can_commit_push(contract.TESTCASE_LABEL, grants))
            self.assertFalse(ver._can_merge(contract.TESTCASE_LABEL, grants))

            # Nested playwright_root="frontend", playwright_test_dir="e2e": frontend/e2e allowed, root specs disallowed
            (repo / "frontend" / "e2e").mkdir(parents=True)
            (repo / "frontend" / "e2e" / "login.spec.ts").write_text("test('x', () => {});\n", encoding="utf-8")
            _git(repo, "add", "frontend/e2e/login.spec.ts")
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.TESTCASE_LABEL, base), [])
            (repo / "specs").mkdir()
            (repo / "specs" / "root.md").write_text("# wrong root\n", encoding="utf-8")
            _git(repo, "add", "specs/root.md")
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.TESTCASE_LABEL, base), ["testcase_disallowed_paths"])

            # dev_checks.main() also enforces scan/test deny from native.json
            for check_role, staged_path, err_fragment in (
                ("scan", ".mtw/features/index.json", "denied by scan_git_authorization"),
                ("testcase", "frontend/e2e/login.spec.ts", "denied by test_git_authorization"),
            ):
                def fake_auth(_cli, parsed_args, _r=check_role):
                    parsed_args.role = _r
                    return True, None

                argv = [
                    "dev_checks.py", "--workspace", "ws-1", "--project", "proj-1",
                    "--repository", "github.com/org/repo", "--branch", "main",
                    "--issue", "cat-check", "--ticket", "100.s1.scan.feat-1",
                    "--base", base, "--evidence-dir", str(root / "ev"),
                ]
                with patch.object(sys, "argv", argv), \
                        patch.object(dev_checks, "installed_home", return_value=home), \
                        patch.object(dev_checks, "authorize", side_effect=fake_auth), \
                        patch.object(dev_checks, "snapshot", return_value={"paths": [staged_path], "tree": "a" * 40}), \
                        self.assertRaisesRegex(ValueError, err_fragment):
                    dev_checks.main()

    def test_worker_context_candidate_files_wake_fallback_and_drain_handoff(self):
        import os
        import dispatch_recovery
        import worker_context
        from native_autopilots import dev_prompt, qa_handoff_prompt

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        d, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]

        # Configure autopilots: active dev rule, retired/paused qa_handoff rule
        cli.autopilots["ap-dev"] = {
            "id": "ap-dev", "workspace_id": "ws-1", "project_id": "proj-1",
            "status": "active", "execution_mode": "run_only",
            "assignee_id": "dispatch-1", "description": dev_prompt(scope),
            "_triggers": [{"kind": "schedule", "enabled": True, "next_run_at": "2099-01-01T00:00:00Z"}],
        }
        cli.autopilots["ap-qah"] = {
            "id": "ap-qah", "workspace_id": "ws-1", "project_id": "proj-1",
            "status": "paused", "execution_mode": "run_only",
            "assignee_id": "explore-1", "description": qa_handoff_prompt(scope),
        }
        triggered = []
        orig_call = cli.__call__

        def cli_with_trigger(*args, **kw):
            if args == ("user", "profile", "get"):
                return {"id": "owner"}
            if args == ("agent", "get", "dispatch-1"):
                return dict(id="dispatch-1", workspace_id="ws-1", owner_id="owner", permission_mode="private")
            if args[:2] == ("autopilot", "trigger"):
                triggered.append(args[2])
                return {"run_id": "trig-1"}
            return orig_call(*args, **kw)

        # 1) worker_context supports scan, testcase (workspace_names + needs_english_slug), and issue (in_review)
        for role_name, st, extra_labels in (
            ("scan", "in_progress", [contract.CATALOG_LABEL]),
            ("testcase", "in_progress", [contract.TESTCASE_LABEL]),
            ("issue", "in_review", [contract.EXPLORE_LABEL, contract.INTAKE_STAGE]),
        ):
            iid = f"wc-{role_name}"
            tk = f"100.t.{role_name}.ag-{role_name}"
            cli.add_issue(
                iid, title="mtw:[testcase] 中文标题测试" if role_name != "issue" else "mtw:[explore] intake",
                status=st, assignee=f"ag-{role_name}",
                labels=extra_labels,
                meta={
                    "mtw_native_scope": scope, "mtw_ticket": tk,
                    "mtw_native_claim": json.dumps({"ticket": tk, "role": role_name, "agent": f"ag-{role_name}", "run_id": f"run-{iid}"}),
                },
            )
            cli.runs[iid].append({"id": f"run-{iid}", "agent_id": f"ag-{role_name}", "status": "running"})
            wargs = MagicMock(
                workspace="ws-1", project="proj-1", scope=scope, agent=f"ag-{role_name}", issue=iid, role=role_name,
            )
            with patch.dict(os.environ, {"MULTICA_AGENT_ID": f"ag-{role_name}"}):
                ctx = worker_context.context(cli_with_trigger, wargs)
            if role_name in ("scan", "testcase"):
                self.assertIn("workspace_names", ctx)
                self.assertTrue(ctx.get("needs_english_slug"))
            else:
                self.assertNotIn("workspace_names", ctx)

        # 2) wake_dispatch falls back from retired/paused qa_handoff rule to active dev Dispatchbot rule
        qa_tk = "110.q1.qa.qa-1"
        qa_issue = cli.add_issue(
            "qa-wake-fallback", title="mtw:[explore] auth", status="in_progress", assignee="qa-1",
            labels=[contract.EXPLORE_LABEL],
            meta={
                "mtw_native_scope": scope, "mtw_ticket": qa_tk, "mtw_result": f"{qa_tk}:intake",
                "mtw_native_claim": json.dumps({
                    "ticket": qa_tk, "role": "qa", "agent": "qa-1", "run_id": "run-qw",
                    "dispatch_wake": {"rule": "ap-qah", "control": "ctrl-1", "agent": "dispatch-1", "lane": "qa_handoff"},
                }),
            },
        )
        wake_res = dispatch_runtime.wake_dispatch(
            cli_with_trigger, qa_issue, json.loads(qa_issue["metadata"]["mtw_native_claim"]),
            datetime(2026, 12, 24, 6, 1, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(wake_res, "requested")
        self.assertEqual(triggered, ["ap-dev"])

        # 3) Testcasebot worktree handoff (--after review --base) snapshots mtw_candidate & mtw_candidate_files,
        #    receipt normalizes id -> draft_id, and drain mode allows in-batch bug follow-up while blocking explorebot carrier!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base_sha = _git(repo, "rev-parse", "HEAD")

            tc_iid = "tc-in-drain"
            tc_tk = "200.tc.testcase.tc-1"
            cli.add_issue(
                tc_iid, title="mtw:[testcase] [P0] login", status="in_progress", assignee="tc-1",
                creator_type="agent", creator_id="issue-1",
                labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
                meta={"mtw_native_scope": scope, "mtw_ticket": tc_tk},
            )
            from issue_workspace import workspace_names
            names = workspace_names(cli.issues[tc_iid], None)
            dir_name = names["directory"]
            branch_name = names["branch"]
            wt_dir = root / dir_name
            _git(repo, "remote", "add", "origin", str(repo))
            _git(repo, "branch", names["remote"], base_sha)
            _git(repo, "worktree", "add", "-b", branch_name, str(wt_dir), "HEAD")
            common_dir = str((Path(_git(wt_dir, "rev-parse", "--git-common-dir"))).resolve())
            ws_record = {
                "version": 1, "state": "ready", "issue": tc_iid, "scope": scope,
                "path": str(wt_dir), "branch": branch_name, "common_dir": common_dir,
                "base_sha": base_sha, "dev_runtime_id": "rt-1", "daemon_id": "d-1",
            }
            cli.issues[tc_iid]["metadata"]["mtw_issue_workspace"] = json.dumps(ws_record)
            cli.issues[tc_iid]["metadata"]["mtw_native_claim"] = json.dumps({
                "ticket": tc_tk, "role": "testcase", "agent": "tc-1", "run_id": "run-tc-drain",
                "control_issue": "ctrl-1",
                "dispatch_wake": {"rule": "ap-dev", "control": "ctrl-1", "agent": "dispatch-1", "lane": "dev"},
            })
            cli.runs[tc_iid].append({"id": "run-tc-drain", "agent_id": "tc-1", "status": "running"})

            # Also add an Explorebot carrier in mtw:intake:pending
            exp_carrier = "exp-carrier-drain"
            exp_tk = "205.iss.issue.issue-1"
            cli.add_issue(
                exp_carrier, title="mtw:[explore] intake:catalog", status="in_review", assignee="issue-1",
                creator_type="agent", creator_id="explore-1",
                labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
                meta={
                    "mtw_native_scope": scope, "mtw_ticket": exp_tk, "mtw_intake_origin": "explorebot",
                    "mtw_intake_requests": json.dumps({
                        "version": 1, "ticket": "explore.n", "source": "explorebot",
                        "items": [{"id": "cat-1", "kind": "catalog", "title": "mtw:[catalog] sync", "body": "sync"}],
                    }),
                    "mtw_native_claim": json.dumps({
                        "ticket": exp_tk, "role": "issue", "stage": contract.INTAKE_STAGE,
                        "agent": "issue-1", "run_id": "run-exp-c", "control_issue": "ctrl-1",
                    }),
                },
            )
            cli.runs[exp_carrier].append({"id": "run-exp-c", "agent_id": "issue-1", "status": "running"})

            # Arm drain batch containing tc-in-drain AND exp-carrier-drain
            cli.issues["ctrl-1"]["metadata"][contract.WORK_WINDOW_KEY] = contract.encode_work_window({
                "version": 1, "state": "armed", "mode": "drain",
                "issue_ids": [tc_iid, exp_carrier], "timezone": "UTC",
            })

            # Stage a test change inside wt_dir
            (wt_dir / "tests").mkdir()
            (wt_dir / "tests" / "login.test.ts").write_text("test('ok', () => {});\n", encoding="utf-8")
            _git(wt_dir, "add", "tests/login.test.ts")

            # In-batch Testcasebot CAN stage a bug during drain and handoff --after review --base!
            staged = intake_handoff.stage_finding(
                cli_with_trigger, project="proj-1", scope=scope, issue_id=tc_iid,
                ticket=tc_tk, agent="tc-1", kind="bug",
                title="登录接口边界500", description="密码超长触发500",
            )
            prev_cwd = Path.cwd()
            try:
                os.chdir(wt_dir)
                # A matching branch at BASE is not enough to prove a prior delivery.
                tc_meta = cli.issues[tc_iid]["metadata"]
                with self.assertRaisesRegex(ValueError, "publication"):
                    intake_handoff.handoff_to_issuebot(
                        cli_with_trigger, project="proj-1", scope=scope, issue_id=tc_iid,
                        ticket=tc_tk, agent="tc-1", after="review", base=base_sha,
                    )
                for field in ("mtw_candidate", "mtw_candidate_files", "mtw_intake_after", "mtw_result"):
                    self.assertNotIn(field, tc_meta)
                old_tree = _git(repo, "rev-parse", "HEAD^{tree}")
                tc_meta.update(mtw_remote=names["remote"], mtw_pr="12", mtw_published=(
                    f"190.d.verify.v:12:{base_sha}:180.v.verify.v:170.r.review.r:"
                    f"160.tc.testcase.tc-1:{base_sha}:{base_sha}:-:-:{old_tree}"
                ))
                ho = intake_handoff.handoff_to_issuebot(
                    cli_with_trigger, project="proj-1", scope=scope, issue_id=tc_iid,
                    ticket=tc_tk, agent="tc-1", after="review", base=base_sha,
                )
            finally:
                os.chdir(prev_cwd)

            self.assertIn("candidate", ho)
            self.assertEqual(contract.parse_candidate(ho["candidate"])["remote"], base_sha)
            self.assertEqual(ho["files"], 1)
            self.assertIn("mtw_candidate_files", cli.issues[tc_iid]["metadata"])

            # Transition tc-in-drain to Issuebot mtw:intake:pending
            cli.runs[tc_iid][-1]["status"] = "completed"
            iss_tk = "210.iss.issue.issue-1"
            cli.issues[tc_iid]["status"] = "in_review"
            cli.issues[tc_iid]["assignee_id"] = "issue-1"
            cli.issues[tc_iid]["labels"].append({"id": cli.labels[contract.INTAKE_STAGE], "name": contract.INTAKE_STAGE})
            cli.issues[tc_iid]["metadata"]["mtw_ticket"] = iss_tk
            cli.issues[tc_iid]["metadata"]["mtw_consumed"] = tc_tk
            cli.issues[tc_iid]["metadata"]["mtw_native_claim"] = json.dumps({
                "ticket": iss_tk, "role": "issue", "stage": contract.INTAKE_STAGE,
                "agent": "issue-1", "run_id": "run-iss-tc", "control_issue": "ctrl-1",
            })
            cli.runs[tc_iid].append({"id": "run-iss-tc", "agent_id": "issue-1", "status": "running"})

            # Issuebot submitting bug WITH --source-issue tc-in-drain succeeds during drain!
            cli.caller_id = "issue-1"
            created_bug = intake_handoff.submit_as_issuebot(
                cli_with_trigger, project="proj-1", scope=scope, kind="bug",
                title="mtw:[bug] 登录接口边界500", body="密码超长触发500", agent="issue-1",
                source_issue=tc_iid, source_ticket=iss_tk,
            )
            self.assertEqual(created_bug["status"], "created")

            # Meanwhile, Explorebot carrier remains blocked as "draining" even if passed as --source-issue!
            blocked_carrier_sub = intake_handoff.submit_as_issuebot(
                cli_with_trigger, project="proj-1", scope=scope, kind="catalog",
                title="mtw:[catalog] sync", body="sync", agent="issue-1",
                source_issue=exp_carrier, source_ticket=exp_tk,
            )
            self.assertEqual(blocked_carrier_sub, {"status": "draining"})

            # finalize_handoff accepts "id" as alias for "draft_id"
            fin = intake_handoff.finalize_handoff(
                cli_with_trigger, project="proj-1", scope=scope, issue_id=tc_iid,
                ticket=iss_tk, agent="issue-1",
                results=[{"id": staged["draft_id"], "status": "created", "issue_id": created_bug["id"], "identifier": created_bug["identifier"]}],
            )
            self.assertEqual(fin["receipt"]["results"][0]["draft_id"], staged["draft_id"])

            # dispatch_recovery.reconcile_intake cleanly reconciles followup:<scope> reservation & explore titles
            nonce = "f" * 32
            cli.issues["ctrl-1"]["metadata"][f"mtw_intake.{nonce}"] = f"followup:{scope}"
            marked = intake_handoff.queue_drain.marked_body("body", f"MTW_ISSUE {nonce}", scope, "mtw:[bug] interrupted drain bug")
            cli.add_issue(
                "interrupted-drain-bug", title="mtw:[bug] interrupted drain bug", status="backlog",
                creator_type="agent", creator_id="issue-1", desc=marked,
            )
            cli.runs[tc_iid][-1]["status"] = "completed"
            cli.runs[exp_carrier][-1]["status"] = "completed"
            d._control_meta = cli.issues["ctrl-1"]["metadata"]
            dispatch_recovery.reconcile_intake(d, list(cli.issues.values()), draining=True)
            self.assertNotIn(f"mtw_intake.{nonce}", cli.issues["ctrl-1"]["metadata"])
            self.assertIn(contract.ISSUE_BUG_SOURCE_LABEL, {l["name"] for l in cli.issues["interrupted-drain-bug"]["labels"]})

    def test_pending_direct_qa_creation_recovers_missing_structured_path(self):
        import qa_paths

        d, cli, cfg = UnifiedTwoStepDispatchAndVerifyTest()._make_dispatcher("qa")
        scope = cfg["native_scope"]
        nonce = "recover-structured-path"
        target_path = dict(id="login-flow", profile="gameplay", requires=[])
        issue = cli.add_issue(
            "mid-feature", title="mtw:[explore] auth-login / login-flow", status="todo",
            creator_type="agent", creator_id="explore-1",
            desc=f"MTW_QA_SESSION {scope} {nonce}\n{qa_paths.marker(target_path)}- 功能 ID：`auth-login`\n",
            meta={"mtw_native_scope": scope, "mtw_qa_feature_id": "auth-login"},
        )
        rec = {"nonce": nonce, "since": int(d.io.now().timestamp()) - contract.POLICY["claim_grace_seconds"] - 1,
               "state": "prepared", "issue_id": issue["id"], "misses": 0}
        cli.issues["ctrl-1"]["metadata"]["mtw_native_qa_session"] = json.dumps(rec)
        d._control_meta = dict(cli.issues["ctrl-1"]["metadata"])

        self.assertTrue(d._recover_pending_qa_creation(list(cli.issues.values())))
        self.assertEqual(issue["metadata"]["mtw_qa_path_id"], "login-flow")
        self.assertIn(contract.EXPLORE_LABEL, {label["name"] for label in issue["labels"]})
        self.assertNotIn("mtw_native_qa_session", cli.issues["ctrl-1"]["metadata"])

    def test_pending_qa_grace_window_carrier_dedupe_word_boundary_and_watchdog_catalog(self):
        import native_watchdog
        import watchdog_identity

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        disp, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]
        now_ts = int(disp.io.now().timestamp())

        # 1) Fresh mtw_native_qa_session (within claim_grace_seconds) waits without raising unfinished_qa_session_creation
        nonce = "1234567890abcdef1234567890abcdef"
        cli.add_issue(
            "mid-create", title="mtw:[explore] intake:catalog", status="in_review",
            creator_type="agent", creator_id="explore-1",
            labels=[contract.EXPLORE_LABEL],
            desc=f"MTW_QA_SESSION {scope} {nonce}\npartial",
            meta={},
        )
        rec = {"nonce": nonce, "since": now_ts - 5, "state": "prepared", "issue_id": "mid-create", "misses": 0}
        cli.issues["ctrl-1"]["metadata"]["mtw_native_qa_session"] = json.dumps(rec)
        disp._control_meta = dict(cli.issues["ctrl-1"]["metadata"])
        self.assertFalse(disp._recover_pending_qa_creation(list(cli.issues.values())))
        self.assertEqual(disp.report["blocked"], [])
        self.assertEqual(disp.report["waiting"], 1)

        # Once grace window expires on an unstarted in_review carrier with NO mtw_intake_requests, it cancels cleanly
        rec["since"] = now_ts - (contract.POLICY["claim_grace_seconds"] + 10)
        cli.issues["ctrl-1"]["metadata"]["mtw_native_qa_session"] = json.dumps(rec)
        disp._control_meta = dict(cli.issues["ctrl-1"]["metadata"])
        self.assertTrue(disp._recover_pending_qa_creation(list(cli.issues.values())))
        self.assertEqual(cli.issues["mid-create"]["status"], "cancelled")
        self.assertNotIn("mtw_native_qa_session", cli.issues["ctrl-1"]["metadata"])

        # 2) Open explorebot carrier with mtw:need-human prevents spawning duplicate carriers,
        #    and paused/cooling QA workers give qa_capacity == 0
        exp, cli2, _ = helper._make_dispatcher("qa")
        exp._gh_branch_tip = lambda: "a" * 40
        exp._probe_catalog_summary = lambda _tip: {"status": "behind", "head": "b" * 40, "path": ".mtw/features/index.json"}
        cli2.add_issue(
            "human-carrier", title="mtw:[explore] intake:catalog", status="in_review",
            creator_type="agent", creator_id="explore-1",
            labels=[contract.EXPLORE_LABEL, "mtw:need-human"],
            meta={"mtw_native_scope": cli2.scope, "mtw_intake_origin": "explorebot"},
        )
        exp._run_qa_lane(list(cli2.issues.values()))
        carriers = [i for i in cli2.issues.values() if i["metadata"].get("mtw_intake_origin") == "explorebot"]
        self.assertEqual(len(carriers), 1)

        # Remove human-carrier, pause qa-1, and make catalog valid -> 0 drafts (qa_capacity == 0)
        cli2.issues["human-carrier"]["status"] = "done"
        exp._pool_status["qa"][0]["paused"] = True
        exp._probe_catalog_summary = lambda _tip: {"status": "valid", "head": "a" * 40, "path": ".mtw/features/index.json"}
        exp._probe_testcase_targets = lambda _tip, _sum: [
            {"id": "auth-login", "priority": "P0"},
        ]
        # Word-bounded regex: open testcase for auth-login-sso must NOT suppress auth-login!
        cli2.add_issue(
            "tc-sso", title="mtw:[testcase] [P0] auth-login-sso", status="todo",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            desc="- 功能 ID：`auth-login-sso`",
            meta={"mtw_native_scope": cli2.scope},
        )
        open_now = [i for i in cli2.issues.values() if i["status"] != "done"]
        probe_drafts = exp._collect_probe_drafts("a" * 40, open_now, [])
        self.assertEqual(len(probe_drafts), 1)
        self.assertEqual(probe_drafts[0]["feature_id"], "auth-login")

        # Now add open testcase for exact auth-login (in description only) -> hydrated & deduplicated!
        cli2.add_issue(
            "tc-exact", title="mtw:[testcase] [P0] 登录补测", status="todo",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            desc="- 功能 ID：`auth-login`",
            meta={"mtw_native_scope": cli2.scope},
        )
        stub_without_desc = [{k: v for k, v in i.items() if k != "description"} for i in cli2.issues.values() if i["status"] != "done"]
        self.assertEqual(exp._collect_probe_drafts("a" * 40, stub_without_desc, []), [])

        # 3) watchdog_identity.pinned_rules excludes all retired_*_autopilot_id keys,
        #    and native_watchdog.check reads top-level health["catalog"] when scan lane is retired
        pinned = watchdog_identity.pinned_rules({
            "autopilot_id": "ap-dev",
            "qa_autopilot_id": "ap-qa",
            "retired_ci_autopilot_id": "ap-ci",
            "retired_scan_autopilot_id": "ap-scan",
            "retired_test_autopilot_id": "ap-test",
            "retired_qa_handoff_autopilot_id": "ap-qah",
        })
        self.assertEqual(pinned, {"autopilot_id": "ap-dev", "qa_autopilot_id": "ap-qa"})

        with tempfile.TemporaryDirectory() as tmp:
            whome = Path(tmp).resolve()
            wstate = {
                "workspace": "ws-1", "project": "proj-1", "repository": "github.com/org/repo",
                "branch": "main", "owner": "owner-1", "tech_lead": "lead-1", "control_issue": "ctrl-1",
                "agents": [{"role": "Dispatchbot", "agent_id": "dispatch-1", "agent_name": "mtw:Dispatch"}],
            }
            (whome / "native.json").write_text(json.dumps(wstate), encoding="utf-8")
            fake_health = {
                "status": "active", "operator_hold": None, "blockers": [], "lanes": {"dev": {}, "qa": {}},
                "catalog": {"status": "valid", "features": 12},
                "watchdog_run": "wrun-1", "watchdog_task": "wtask-1",
            }
            with patch.object(native_watchdog, "inspect", return_value=fake_health), \
                    patch.object(native_watchdog, "inventory", return_value={}), \
                    patch.object(native_watchdog.FeishuNotifier, "from_cache_dir", return_value=None):
                wres = native_watchdog.check(whome, apply=True, scheduled=True)
            self.assertEqual(wres["catalog"], {"status": "valid", "features": 12})

    def test_retired_qa_handoff_quota_failure_does_not_trigger_protection_pause(self):
        from native_autopilots import dev_prompt, qa_handoff_prompt, qa_prompt

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        d, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]
        cli.autopilots["ap-dev"] = {
            "id": "ap-dev", "workspace_id": "ws-1", "project_id": "proj-1",
            "status": "active", "execution_mode": "run_only",
            "assignee_id": "dispatch-1", "description": dev_prompt(scope),
        }
        cli.autopilots["ap-qa"] = {
            "id": "ap-qa", "workspace_id": "ws-1", "project_id": "proj-1",
            "status": "active", "execution_mode": "run_only",
            "assignee_id": "explore-1", "description": qa_prompt(scope),
        }
        cli.autopilots["ap-qah"] = {
            "id": "ap-qah", "workspace_id": "ws-1", "project_id": "proj-1",
            "status": "paused", "execution_mode": "run_only",
            "assignee_id": "dispatch-1", "description": qa_handoff_prompt(scope),
        }
        orig_call = cli.__call__

        def cli_with_qah_quota(*args, **kw):
            if args[:2] == ("autopilot", "runs"):
                rid = args[2]
                if rid == "ap-qah":
                    return {
                        "runs": [{
                            "id": "r-quota", "autopilot_id": "ap-qah", "status": "failed",
                            "failure_reason": "usage_limit", "created_at": "2026-12-24T05:50:00Z",
                        }],
                        "total": 1,
                    }
                return {
                    "runs": [{
                        "id": f"r-{rid}", "autopilot_id": rid, "status": "completed",
                        "created_at": "2026-12-24T05:55:00Z",
                    }],
                    "total": 1,
                }
            return orig_call(*args, **kw)

        d.io = native_dispatch.DispatcherIO(cli_fn=cli_with_qah_quota, now_fn=d.io.now)
        self.assertIsNone(d._check_autopilot_protection_and_staleness())
        self.assertNotIn("qa_handoff", d._autopilots)
        self.assertIsNotNone(d._qa_handoff_autopilot)
        self.assertNotIn("mtw_native_protection", cli.issues["ctrl-1"]["metadata"])

    def test_large_explore_carrier_stays_under_8kb_orders_meta_before_stage_and_refetches(self):
        helper = UnifiedTwoStepDispatchAndVerifyTest()
        exp, cli, cfg = helper._make_dispatcher("qa")
        scope = cfg["native_scope"]
        call_order = []
        orig_call = cli.__call__

        def tracking_cli(*args, **kw):
            if args[:3] == ("issue", "metadata", "set") and args[3].startswith("created-"):
                call_order.append(("meta", args[args.index("--key") + 1]))
            elif args[:3] == ("issue", "label", "add") and args[3].startswith("created-"):
                call_order.append(("label", cli.label_by_id[args[4]]))
            return orig_call(*args, **kw)

        exp.io = native_dispatch.DispatcherIO(cli_fn=tracking_cli, now_fn=exp.io.now)
        big_drafts = [
            {
                "id": f"qa-big-{idx}",
                "kind": "explore",
                "title": f"mtw:[explore] [P0] core-flow-{idx}",
                "priority": "P0",
                "body": f"MTW_QA_SESSION {scope} nonce-{idx}\n\n## 探索目标\n" + ("详细检查步骤与验收边界 " * 120),
            }
            for idx in range(3)
        ]
        self.assertTrue(exp._create_explore_intake_carrier(drafts=big_drafts, tip="a" * 40))
        carrier = next(i for i in cli.issues.values() if i["metadata"].get("mtw_intake_origin") == "explorebot")
        raw_reqs = carrier["metadata"]["mtw_intake_requests"]
        self.assertLess(len(raw_reqs.encode("utf-8")), 600)
        # Metadata MUST be written BEFORE mtw:intake:pending label!
        self.assertLess(call_order.index(("meta", "mtw_intake_requests")), call_order.index(("label", contract.INTAKE_STAGE)))

        # Issuebot inspect_handoff hydrates every multi-KB body byte-for-byte from carrier description!
        iss_ticket = "300.iss.issue.issue-1"
        carrier["assignee_id"] = "issue-1"
        carrier["metadata"]["mtw_ticket"] = iss_ticket
        carrier["metadata"]["mtw_native_claim"] = json.dumps({
            "ticket": iss_ticket, "role": "issue", "stage": contract.INTAKE_STAGE,
            "agent": "issue-1", "run_id": "run-big-iss",
        })
        cli.runs[carrier["id"]].append({"id": "run-big-iss", "agent_id": "issue-1", "status": "running"})
        inspected = intake_handoff.inspect_handoff(
            cli, project="proj-1", scope=scope, issue_id=carrier["id"], ticket=iss_ticket, agent="issue-1",
        )
        self.assertEqual([it["body"] for it in inspected["items"]], [d["body"].strip() for d in big_drafts])

        # Reclaimable meta keys clean up mtw_intake_* once past INTAKE_STAGE
        reclaim = exp._reclaimable_meta_keys(
            {
                "mtw_ticket": iss_ticket,
                "mtw_consumed": iss_ticket,
                "mtw_intake_requests": raw_reqs,
                "mtw_intake_receipt": '{"version":1}',
                "mtw_intake_after": "review",
            },
            {"mtw:type:testcase", "mtw:review:pending"},
        )
        for key in ("mtw_intake_requests", "mtw_intake_receipt", "mtw_intake_after"):
            self.assertIn(key, reclaim)

        # Concurrent Phase 1.5 re-fetch safety:
        # (a) stale snapshot missing mtw_intake_requests -> live issue has it -> dispatches without escalating
        # (b) stale snapshot missing mtw_intake_requests -> fresh mtw_native_qa_session on CONTROL -> waits without escalating
        # (c) when Issuebot pool is full, remaining pending_intake items are all counted in eligible & waiting
        disp, cli2, _ = helper._make_dispatcher("dev")
        disp._pool_status["issue"][0]["limit"] = 1
        c1 = cli2.add_issue(
            "c-refetch", title="mtw:[explore] intake:1", status="in_review",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            desc=f"MTW_QA_SESSION {scope} n1\n## [catalog] mtw:[catalog] sync\nbody\n",
            meta={"mtw_native_scope": scope, "mtw_intake_origin": "explorebot"},
        )
        # This re-fetch must get the one available slot before the queued items,
        # independent of how equal timestamps are ordered.
        c1["created_at"] = c1["updated_at"] = "2026-12-23T23:59:00Z"
        stale_c1 = json.loads(json.dumps(c1))
        cli2.issues["c-refetch"]["metadata"]["mtw_intake_requests"] = json.dumps({
            "version": 1, "ticket": "explore.n1", "source": "explorebot",
            "items": [{"id": "d1", "kind": "catalog", "title": "mtw:[catalog] sync"}],
        })
        c2 = cli2.add_issue(
            "c-fresh-pending", title="mtw:[explore] intake:2", status="in_review",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            desc=f"MTW_QA_SESSION {scope} n-inflight\n",
            meta={"mtw_native_scope": scope},
        )
        stale_c2 = json.loads(json.dumps(c2))
        now_ts = int(disp.io.now().timestamp())
        cli2.issues["ctrl-1"]["metadata"]["mtw_native_qa_session"] = json.dumps({
            "nonce": "n-inflight", "since": now_ts - 5, "state": "prepared", "issue_id": "c-fresh-pending",
        })
        c3 = cli2.add_issue(
            "c-queued-2", title="mtw:[explore] intake:3", status="in_review",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            desc=f"MTW_QA_SESSION {scope} n3\n## [catalog] mtw:[catalog] s2\nb\n",
            meta={
                "mtw_native_scope": scope,
                "mtw_intake_requests": json.dumps({
                    "version": 1, "ticket": "explore.n3", "source": "explorebot",
                    "items": [{"id": "d3", "kind": "catalog", "title": "mtw:[catalog] s2"}],
                }),
            },
        )
        c4 = cli2.add_issue(
            "c-queued-3", title="mtw:[explore] intake:4", status="in_review",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            desc=f"MTW_QA_SESSION {scope} n4\n## [catalog] mtw:[catalog] s3\nb\n",
            meta={
                "mtw_native_scope": scope,
                "mtw_intake_requests": json.dumps({
                    "version": 1, "ticket": "explore.n4", "source": "explorebot",
                    "items": [{"id": "d4", "kind": "catalog", "title": "mtw:[catalog] s3"}],
                }),
            },
        )
        disp._settle_and_dispatch_explore_items(
            [stale_c1, stale_c2, c3, c4],
            [stale_c1, stale_c2, c3, c4],
            creation_clear=True,
            pending=None,
        )
        self.assertEqual(cli2.issues["c-refetch"]["assignee_id"], "issue-1")
        self.assertNotIn("mtw:need-human", {l["name"] for l in cli2.issues["c-refetch"]["labels"]})
        self.assertNotIn("mtw:need-human", {l["name"] for l in cli2.issues["c-fresh-pending"]["labels"]})
        # c-refetch dispatched (eligible=1), c-fresh-pending deferred (waiting+=1), c3 & c4 both counted in eligible & waiting!
        self.assertEqual(disp.report["eligible"], 3)
        self.assertEqual(disp.report["waiting"], 3)

    def test_intake_handoff_and_worker_submit_ownership_run_and_staged_draft_guards(self):
        import os

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        _, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]
        qa_tk = "400.q.qa.qa-1"
        cli.add_issue(
            "qa-guard", title="mtw:[explore] auth", status="in_progress", assignee="qa-1",
            labels=[contract.EXPLORE_LABEL],
            meta={
                "mtw_native_scope": scope,
                "mtw_ticket": qa_tk,
                "mtw_native_claim": json.dumps({
                    "ticket": qa_tk, "role": "qa", "agent": "qa-1",
                    "control_issue": "ctrl-1", "state": "assigned", "run_id": "run-qg",
                }),
            },
        )

        # 1) Missing active run rejected
        with self.assertRaisesRegex(ValueError, "Worker run changed"):
            intake_handoff.stage_finding(
                cli, project="proj-1", scope=scope, issue_id="qa-guard",
                ticket=qa_tk, agent="qa-1", kind="bug", title="t", description="d",
            )
        cli.runs["qa-guard"].append({"id": "run-qg", "issue_id": "qa-guard", "agent_id": "qa-1", "status": "running"})

        # 2) MULTICA_AGENT_ID mismatch rejected
        with patch.dict(os.environ, {"MULTICA_AGENT_ID": "other-agent"}), self.assertRaisesRegex(ValueError, "environment mismatch"):
            intake_handoff.stage_finding(
                cli, project="proj-1", scope=scope, issue_id="qa-guard",
                ticket=qa_tk, agent="qa-1", kind="bug", title="t", description="d",
            )

        # 3) blocked_count, mtw:need-human, wrong status rejected
        for mutation in (
            lambda it: it.update(blocked_count=1),
            lambda it: it.update(status="todo"),
            lambda it: it["labels"].append({"id": cli.labels["mtw:need-human"], "name": "mtw:need-human"}),
        ):
            snap = json.loads(json.dumps(cli.issues["qa-guard"]))
            mutation(cli.issues["qa-guard"])
            with self.assertRaises(ValueError):
                intake_handoff.stage_finding(
                    cli, project="proj-1", scope=scope, issue_id="qa-guard",
                    ticket=qa_tk, agent="qa-1", kind="bug", title="t", description="d",
                )
            cli.issues["qa-guard"] = snap

        # 4) worker_submit rejects outcome="intake" when no staged drafts exist for ticket
        with self.assertRaisesRegex(ValueError, "requires staged findings"):
            dispatch_runtime.worker_submit(cli, "qa-guard", qa_tk, "qa", "qa-1", "intake")

        # 5) Stage one finding -> worker_submit rejects qa outcome="done" so staged drafts are never discarded!
        intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="qa-guard",
            ticket=qa_tk, agent="qa-1", kind="bug", title="真缺陷", description="复现步骤",
        )
        with self.assertRaisesRegex(ValueError, "Staged intake findings exist"):
            dispatch_runtime.worker_submit(cli, "qa-guard", qa_tk, "qa", "qa-1", "done")

        # 6) Once handoff reports mtw_result=TICKET:intake, further stage_finding / handoff on same ticket is rejected!
        intake_handoff.handoff_to_issuebot(
            cli, project="proj-1", scope=scope, issue_id="qa-guard", ticket=qa_tk, agent="qa-1", wake=False,
        )
        with self.assertRaises(ValueError):
            intake_handoff.stage_finding(
                cli, project="proj-1", scope=scope, issue_id="qa-guard",
                ticket=qa_tk, agent="qa-1", kind="bug", title="迟到草稿", description="已结票",
            )

    def test_provision_legacy_label_requires_verified_workspace_usage(self):
        import provision
        import workflow_admin

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            cfg = {
                "workspace": "ws-1", "project": "proj-1", "tech_lead": "lead-1",
                "repository": "github.com/org/repo", "branch": "main",
                "workflow_version": 3,
                "qa": ["qa"], "dev": ["dev"], "review": ["review"], "verify": ["verify"],
            }
            from setup_workflow import scope_marker
            agents = [
                {
                    "id": r, "name": f"mtw:{r.upper()}-a", "owner_id": "owner", "runtime_id": "rt",
                    "max_concurrent_tasks": 1, "permission_mode": "private",
                    "instructions": f"MTW_NATIVE_WORKER 1\n{scope_marker(cfg, f'mtw:{r.upper()}-a', r)}",
                }
                for r in ("qa", "dev", "review", "verify")
            ]
            (home / "resources.json").write_text(json.dumps({
                **cfg, "owner": "owner",
                "created": [{"kind": "label", "id": "lbl-legacy", "name": contract.LEGACY_EXPLORE_LABEL}],
            }), encoding="utf-8")
            deleted_labels = []
            usage = None

            def fake_cli(*args, **kw):
                if args == ("workspace", "member", "list"):
                    return [{"user_id": "lead-1", "role": "admin"}]
                if args[:2] == ("label", "list"):
                    base = [{"id": f"id-{n}", "name": n, "resource_type": "issue"} for n in sorted(provision.LABELS)]
                    base.append({"id": "lbl-legacy", "name": contract.LEGACY_EXPLORE_LABEL,
                                 "resource_type": "issue", "usage_count": usage})
                    return base
                if args[:2] == ("label", "delete"):
                    deleted_labels.append(args[2])
                    return {}
                raise AssertionError(args)

            live_labels_map = {n: f"id-{n}" for n in sorted(provision.LABELS)} | {contract.LEGACY_EXPLORE_LABEL: "lbl-legacy"}
            # 1) Transient read failure fails closed (does NOT delete mtw:type:qa-session)
            with patch.object(provision, "cli", side_effect=fake_cli), \
                    patch.object(provision, "labels", return_value=live_labels_map), \
                    patch.object(provision, "workflow"), \
                    patch.object(workflow_admin, "check_project"), \
                    patch.object(workflow_admin, "project_issues", side_effect=RuntimeError("transient error")):
                provision.team(cfg, True, caller="owner", agents=agents, force=True, home=home)
            self.assertEqual(deleted_labels, [])

            # 2) Closed issue carrying mtw:type:qa-session preserves the label
            closed_legacy = [{"id": "closed-1", "status": "done", "labels": [{"id": "lbl-legacy", "name": contract.LEGACY_EXPLORE_LABEL}]}]
            with patch.object(provision, "cli", side_effect=fake_cli), \
                    patch.object(provision, "labels", return_value=live_labels_map), \
                    patch.object(provision, "workflow"), \
                    patch.object(workflow_admin, "check_project"), \
                    patch.object(workflow_admin, "project_issues", return_value=closed_legacy):
                provision.team(cfg, True, caller="owner", agents=agents, force=True, home=home)
            self.assertEqual(deleted_labels, [])

            # The current project's empty issue list cannot prove workspace-wide non-use.
            with patch.object(provision, "cli", side_effect=fake_cli), \
                    patch.object(provision, "labels", return_value=live_labels_map), \
                    patch.object(provision, "workflow"), \
                    patch.object(workflow_admin, "check_project"), \
                    patch.object(workflow_admin, "project_issues", return_value=[]), \
                    patch("force_reconcile.prune_ledger"):
                provision.team(cfg, True, caller="owner", agents=agents, force=True, home=home)
                self.assertEqual(deleted_labels, [])
                usage = 0
                provision.team(cfg, True, caller="owner", agents=agents, force=True, home=home)
            self.assertEqual(deleted_labels, ["lbl-legacy"])

    def test_non_ascii_test_path_validation_and_missing_catalog_json_error(self):
        import dev_checks

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            _git(repo, "init", "-b", "main")
            _git(repo, "config", "user.name", "Test")
            _git(repo, "config", "user.email", "test@example.com")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "init")
            base = _git(repo, "rev-parse", "HEAD")

            # Non-ASCII test path under tests/ must NOT be C-quoted into '"tests/..."' and rejected!
            (repo / "tests").mkdir()
            cjk_test = repo / "tests" / "登录鉴权.test.ts"
            cjk_test.write_text("test('ok', () => {});\n", encoding="utf-8")
            _git(repo, "add", "tests/登录鉴权.test.ts")
            io = native_verify.VerifyIO(workspace_id="ws-1")
            ver = native_verify.NativeVerifier(
                issue_id="i-1", workspace="ws-1", project="proj-1",
                repository="github.com/org/repo", branch="main",
                agent_id="ver-1", tech_lead="lead-1", io=io,
            )
            self.assertEqual(ver._validate_work_type_paths(str(repo), contract.TESTCASE_LABEL, base), [])

            # Missing/corrupt catalog JSON in dev_checks raises clean ValueError
            home = repo / "fake-home"
            home.mkdir()
            def fake_scan_auth(_cli, parsed_args):
                parsed_args.role = "scan"
                return True, None
            argv = [
                "dev_checks.py", "--workspace", "ws-1", "--project", "proj-1",
                "--repository", "github.com/org/repo", "--branch", "main",
                "--issue", "cat-1", "--ticket", "100.s1.scan.feat-1",
                "--base", base, "--evidence-dir", str(repo / "ev"),
            ]
            prev_cwd = Path.cwd()
            try:
                import os
                os.chdir(repo)
                with patch.object(sys, "argv", argv), \
                        patch.object(dev_checks, "installed_home", return_value=home), \
                        patch.object(dev_checks, "authorize", side_effect=fake_scan_auth), \
                        patch.object(
                            dev_checks,
                            "snapshot",
                            return_value={
                                "paths": [".mtw/features/index.json"],
                                "entries": [{
                                    "old_mode": "000000",
                                    "new_mode": "100644",
                                    "status": "A",
                                    "path": ".mtw/features/index.json",
                                }],
                                "tree": "a" * 40,
                            },
                        ), \
                        self.assertRaisesRegex(ValueError, "Missing or invalid feature catalog JSON"):
                    dev_checks.main()
            finally:
                os.chdir(prev_cwd)

    def test_drain_qa_pool_counts_backlog_issuebot_explore_and_stage_finding_requires_control_issue(self):
        helper = UnifiedTwoStepDispatchAndVerifyTest()
        d, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]
        # Mark QA worker paused so _check_drain_qa_pool records stalled explore issues in d._drain_stalled
        d._pool_status["qa"][0]["paused"] = True
        d._drain_stalled = {}

        # 1) Intake carrier (mtw:intake:pending) belongs to Issuebot intake, NOT QA pool drain stalled check
        cli.add_issue(
            "exp-carrier", title="mtw:[explore] carrier", status="in_review",
            labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE],
            meta={"mtw_native_scope": scope},
        )
        d._check_drain_qa_pool([i for i in cli.issues.values() if i["status"] not in ("done", "cancelled")])
        self.assertEqual(d._drain_stalled, {})

        # 2) Backlog explore issue created by Issuebot (mtw:source:issuebot) MUST be checked by _check_drain_qa_pool!
        cli.add_issue(
            "exp-backlog", title="mtw:[explore] [P0] story-reader", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.EXPLORE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL],
            desc=f"MTW_QA_SESSION {scope} 0123456789abcdef\n- 功能 ID：`story-reader`\n",
            meta={"mtw_native_scope": scope},
        )
        d._check_drain_qa_pool([i for i in cli.issues.values() if i["status"] not in ("done", "cancelled")])
        self.assertIn("exp-backlog", d._drain_stalled)

        # 3) stage_finding requires control_issue (or dispatch_wake.control fallback) on mtw_native_claim
        d._pool_status["qa"][0]["paused"] = False
        cli.add_issue(
            "tc-ctrl", title="mtw:[testcase] [P0] auth", status="backlog",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.TESTCASE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL, "mtw:attempt:0"],
            meta={"mtw_native_scope": scope},
        )
        d._run_dev_lane(list(cli.issues.values()))
        tc_ticket = cli.issues["tc-ctrl"]["metadata"]["mtw_ticket"]
        orig_claim = json.loads(cli.issues["tc-ctrl"]["metadata"]["mtw_native_claim"])

        claim_no_ctrl = dict(orig_claim)
        claim_no_ctrl.pop("control_issue", None)
        claim_no_ctrl.pop("dispatch_wake", None)
        cli.issues["tc-ctrl"]["metadata"]["mtw_native_claim"] = json.dumps(claim_no_ctrl)
        with self.assertRaisesRegex(ValueError, "Missing control_issue"):
            intake_handoff.stage_finding(
                cli, project="proj-1", scope=scope, issue_id="tc-ctrl",
                ticket=tc_ticket, agent="tc-1", kind="bug",
                title="缺少 control_issue 应拒绝", description="d",
            )

        claim_wake_ctrl = dict(claim_no_ctrl, dispatch_wake={"control": "ctrl-1"})
        cli.issues["tc-ctrl"]["metadata"]["mtw_native_claim"] = json.dumps(claim_wake_ctrl)
        ok_stage = intake_handoff.stage_finding(
            cli, project="proj-1", scope=scope, issue_id="tc-ctrl",
            ticket=tc_ticket, agent="tc-1", kind="bug",
            title="回退读取 dispatch_wake.control 成功", description="d",
        )
        self.assertEqual(ok_stage["status"], "staged")

    def test_explorebot_reads_migrated_scope_catalog_and_fills_concurrent_qa_slots(self):
        import copy

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        exp, cli, cfg = helper._make_dispatcher("qa")
        tip = "a" * 40
        exp._gh_branch_tip = lambda: tip
        # Configure QA pool concurrency = 3.
        exp.pools["qa"][0]["max_concurrent_tasks"] = 3
        exp._pool_status["qa"][0]["limit"] = 3
        exp._should_dispatch_refactor = lambda _all: False

        old_scope = "6c5693515fe3e261"
        remote_files = {
            ".mtw/features/index.json": {
                "format": "mtw-features-v2",
                "scope": old_scope,
                "repository": exp.repository,
                "branch": exp.branch,
                "head": tip,
                "parts": {
                    "part-auth": "认证",
                    "part-shop": "商城",
                },
            },
            ".mtw/features/part-auth.json": {
                "format": "mtw-features-part-v1",
                "scope": old_scope,
                "category": "认证",
                "features": [
                    {"id": "auth-login", "name": "登录", "priority": "P0", "focus": "密码登录"},
                    {"id": "auth-logout", "name": "登出", "priority": "P1", "focus": "会话清理"},
                ],
            },
            ".mtw/features/part-shop.json": {
                "format": "mtw-features-part-v1",
                "scope": old_scope,
                "category": "商城",
                "features": [
                    {"id": "shop-cart", "name": "购物车", "priority": "P0", "focus": "加购结算"},
                    {"id": "shop-coupon", "name": "优惠券", "priority": "P1", "focus": "折扣核销"},
                ],
            },
        }
        exp._gh_read_file_at_sha = lambda _sha, path: copy.deepcopy(remote_files[path])

        # Verify _load_remote_features rejects wrong repository or mismatched part scope.
        bad_repo = copy.deepcopy(remote_files)
        bad_repo[".mtw/features/index.json"]["repository"] = "github.com/other/repo"
        exp._gh_read_file_at_sha = lambda _sha, path: copy.deepcopy(bad_repo[path])
        with self.assertRaisesRegex(ValueError, "Invalid feature catalog identity"):
            exp._load_remote_features(tip)

        bad_part = copy.deepcopy(remote_files)
        bad_part[".mtw/features/part-auth.json"]["scope"] = "other-part-scope"
        exp._gh_read_file_at_sha = lambda _sha, path: copy.deepcopy(bad_part[path])
        with self.assertRaisesRegex(ValueError, "Part identity mismatch"):
            exp._load_remote_features(tip)

        # Restore valid migrated catalog (same repository + branch, old_scope).
        exp._gh_read_file_at_sha = lambda _sha, path: copy.deepcopy(remote_files[path])
        exp._probe_catalog_summary = lambda _tip: {
            "status": "scope_mismatch",
            "delta": "scope_mismatch",
            "path": ".mtw/features/index.json",
            "tip": tip,
            "head": "b" * 40,
            "previous_scope": old_scope,
            "categories": 2,
            "features": 4,
        }
        exp._probe_verify_skill_drift = lambda _tip: None

        # Pass 1: 0 open explore items, qa_capacity=3 -> queues 1 catalog migration + 3 distinct explore drafts!
        exp._run_qa_lane(list(cli.issues.values()))
        carriers = [
            i for i in cli.issues.values()
            if i["metadata"].get("mtw_intake_origin") == "explorebot"
        ]
        self.assertEqual(len(carriers), 1)
        carrier = carriers[0]
        reqs = intake_handoff.parse_intake_requests(carrier["metadata"]["mtw_intake_requests"])
        cat_items = [x for x in reqs["items"] if x["kind"] == "catalog"]
        exp_items = [x for x in reqs["items"] if x["kind"] == "explore"]
        self.assertEqual(len(cat_items), 1)
        self.assertIn(old_scope, carrier["description"])
        self.assertEqual(len(exp_items), 3)
        fids = [x["feature_id"] for x in exp_items]
        self.assertEqual(len(set(fids)), 3)

        # Pass 2: Close carrier, add 1 open explore item -> next pass fills only remaining 2 slots!
        carrier["status"] = "done"
        cli.add_issue(
            "exp-open-1", title="mtw:[explore] auth-login", status="in_progress",
            creator_type="agent", creator_id="issue-1",
            labels=[contract.EXPLORE_LABEL, contract.ISSUE_BUG_SOURCE_LABEL],
            desc=f"MTW_QA_SESSION {cfg['native_scope']} 0123456789abcdef\n- 功能 ID：`auth-login`\n",
            meta={"mtw_native_scope": cfg["native_scope"]},
        )
        exp._probe_catalog_summary = lambda _tip: {"status": "valid", "head": tip, "path": ".mtw/features/index.json"}
        exp._probe_testcase_targets = lambda _tip, _sum: []
        exp.writes = 0
        exp._run_qa_lane([i for i in cli.issues.values() if i["status"] != "done"])
        new_carriers = [
            i for i in cli.issues.values()
            if i["metadata"].get("mtw_intake_origin") == "explorebot" and i["status"] != "done"
        ]
        self.assertEqual(len(new_carriers), 1)
        reqs2 = intake_handoff.parse_intake_requests(new_carriers[0]["metadata"]["mtw_intake_requests"])
        exp_items2 = [x for x in reqs2["items"] if x["kind"] == "explore"]
        self.assertEqual(len(exp_items2), 2)
        fids2 = [x["feature_id"] for x in exp_items2]
        self.assertEqual(len(set(fids2)), 2)
        self.assertNotIn("auth-login", fids2)

    def test_explorebot_plans_single_sweep_draft_when_48_hours_have_passed(self):
        helper = UnifiedTwoStepDispatchAndVerifyTest()
        exp, cli, cfg = helper._make_dispatcher("qa")
        tip = "a" * 40
        exp._gh_branch_tip = lambda: tip
        exp.pools["qa"][0]["max_concurrent_tasks"] = 3
        exp._pool_status["qa"][0]["limit"] = 3
        cli.agents["qa-1"]["instructions"] += "\nMTW_NATIVE_QA_REFACTOR 1\nMTW_NATIVE_QA_SWEEP 1"
        exp._pool_status["qa"][0]["has_qa_refactor"] = True
        exp._pool_status["qa"][0]["has_qa_sweep"] = True
        exp._should_dispatch_refactor = lambda _all: False
        exp._gh_list_code_modules = lambda _sha: ["backend", "frontend"]
        exp._select_next_qa_target = lambda _sha, _all: None
        exp._probe_catalog_summary = lambda _tip: {"status": "valid", "head": tip, "path": ".mtw/features/index.json"}
        exp._probe_testcase_targets = lambda _tip, _sum: []
        exp._probe_verify_skill_drift = lambda _tip: None
        old = cli.add_issue(
            "exp-old", title="mtw:[explore] auth-login", status="done",
            creator_type="agent", creator_id="issue-1", labels=[contract.EXPLORE_LABEL],
            desc=f"MTW_QA_SESSION {cfg['native_scope']} 0123456789abcdef\n- 功能 ID：`auth-login`\n",
            meta={"mtw_native_scope": cfg["native_scope"]},
        )
        old["created_at"] = (exp.io.now() - timedelta(hours=49)).strftime("%Y-%m-%dT%H:%M:%SZ")
        exp._run_qa_lane([i for i in cli.issues.values() if i["status"] != "done"])
        carriers = [i for i in cli.issues.values() if i["metadata"].get("mtw_intake_origin") == "explorebot"]
        self.assertEqual(len(carriers), 1)
        reqs = intake_handoff.parse_intake_requests(carriers[0]["metadata"]["mtw_intake_requests"])
        sweeps = [x for x in reqs["items"] if x["kind"] == "explore" and " sweep:" in x["title"]]
        self.assertEqual(len(sweeps), 1)
        self.assertEqual(sweeps[0]["title"], "mtw:[explore] sweep:backend")

    def test_consolidated_parallel_reads_and_single_control_get_on_followup_intake(self):
        import threading
        import multica_api
        import queue_drain

        helper = UnifiedTwoStepDispatchAndVerifyTest()
        _, cli, cfg = helper._make_dispatcher("dev")
        scope = cfg["native_scope"]

        # 1) Testcasebot followup_issue path calls `issue get CONTROL` ONLY ONCE (no double read),
        #    and still enforces drain batch membership, pause, and CONTROL_HOLDS.
        tc_tk = "500.t1.testcase.test-1"
        cli.add_issue(
            "tc-1", title="mtw:[testcase] checkout", status="in_progress", assignee="test-1",
            labels=[contract.TESTCASE_LABEL],
            meta={
                "mtw_native_scope": scope, "mtw_ticket": tc_tk,
                "mtw_native_claim": json.dumps({
                    "ticket": tc_tk, "role": "testcase", "agent": "test-1",
                    "control_issue": "ctrl-1", "state": "assigned", "run_id": "run-tc-1",
                }),
            },
        )
        cli.runs["tc-1"].append({"id": "run-tc-1", "issue_id": "tc-1", "agent_id": "test-1", "status": "running"})

        recorded = []
        orig_cli = cli
        def tracking_cli(*args, **kw):
            recorded.append(args)
            return orig_cli(*args, **kw)

        with patch.object(dispatch_runtime, "parallel_reads", wraps=dispatch_runtime.parallel_reads) as spy_pr:
            res = intake_handoff.stage_finding(
                tracking_cli, project="proj-1", scope=scope, issue_id="tc-1",
                ticket=tc_tk, agent="test-1", kind="bug", title="结账失败", description="复现步骤",
            )
        self.assertEqual(res["status"], "staged")
        self.assertEqual(spy_pr.call_count, 0)  # fake cli stays deterministic/sequential
        ctrl_gets = [c for c in recorded if c[:3] == ("issue", "get", "ctrl-1")]
        self.assertEqual(len(ctrl_gets), 1)

        # Hold and drain checks still work via unified queue_drain.check_intake_control (including item reuse)
        ctrl_item = cli.issues["ctrl-1"]
        ctrl_item["metadata"]["mtw_native_operator_hold"] = "manual"
        with self.assertRaisesRegex(ValueError, "Held CONTROL"):
            queue_drain.check_intake_control(
                tracking_cli, "ctrl-1", "proj-1", scope, followup_issue="tc-1", check_holds=True, item=ctrl_item,
            )
        self.assertEqual(len([c for c in recorded if c[:3] == ("issue", "get", "ctrl-1")]), 1)
        ctrl_item["metadata"].pop("mtw_native_operator_hold")

        # 2) When invoked with real multica_api.cli, intake_handoff and worker_done fetch
        #    `issue get` + `issue runs --active` concurrently via parallel_reads.
        barrier = threading.Barrier(2, timeout=5)
        def concurrent_cli(*args, **kw):
            if args in (("issue", "get", "tc-1"), ("issue", "runs", "tc-1", "--active")):
                barrier.wait()
            return orig_cli(*args, **kw)

        with patch.object(multica_api, "cli", side_effect=concurrent_cli):
            handoff_res = intake_handoff.handoff_to_issuebot(
                multica_api.cli, project="proj-1", scope=scope, issue_id="tc-1",
                ticket=tc_tk, agent="test-1", after="human", wake=False,
            )
        self.assertEqual(handoff_res["status"], "handoff")

        barrier.reset()
        with patch.object(multica_api, "cli", side_effect=concurrent_cli):
            done_res = dispatch_runtime.worker_done(multica_api.cli, "tc-1", tc_tk)
        self.assertIn("wake", done_res)

        # Issuebot inspect/finalize also use parallel_reads with real multica_api.cli
        ib_tk = "510.i1.issue.issue-1"
        cli.issues["tc-1"]["status"] = "in_review"
        cli.issues["tc-1"]["assignee_id"] = "issue-1"
        cli.issues["tc-1"]["labels"].append({"id": cli.labels[contract.INTAKE_STAGE], "name": contract.INTAKE_STAGE})
        cli.issues["tc-1"]["metadata"]["mtw_ticket"] = ib_tk
        cli.issues["tc-1"]["metadata"]["mtw_native_claim"] = json.dumps({
            "ticket": ib_tk, "role": "issue", "stage": contract.INTAKE_STAGE,
            "agent": "issue-1", "state": "assigned", "run_id": "run-ib-1",
        })
        cli.runs["tc-1"] = [{"id": "run-ib-1", "issue_id": "tc-1", "agent_id": "issue-1", "status": "running"}]

        barrier.reset()
        with patch.object(multica_api, "cli", side_effect=concurrent_cli):
            inspected = intake_handoff.inspect_handoff(
                multica_api.cli, project="proj-1", scope=scope, issue_id="tc-1", ticket=ib_tk, agent="issue-1",
            )
        self.assertEqual(len(inspected["items"]), 1)

        barrier.reset()
        with patch.object(multica_api, "cli", side_effect=concurrent_cli):
            fin = intake_handoff.finalize_handoff(
                multica_api.cli, project="proj-1", scope=scope, issue_id="tc-1", ticket=ib_tk, agent="issue-1",
                results=[{"draft_id": inspected["items"][0]["id"], "status": "skipped", "note": "dup"}],
                wake=False,
            )
        self.assertEqual(fin["status"], "done")


if __name__ == "__main__":
    unittest.main()
