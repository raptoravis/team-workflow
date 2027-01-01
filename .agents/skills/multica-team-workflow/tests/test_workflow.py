import argparse
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dispatcher as d
import gate
import multica_api as api
import native
import node
import provision
import setup_workflow as setup
from revisions import BASE, HEAD, MERGED, OTHER, TIP, TREE, approve, verify

ROOT = Path(__file__).resolve().parents[1]
git = setup.git


class Isolation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo with space"
        from repo_fixture import clone_fixture, seed_identity, use_host_capabilities
        use_host_capabilities(self)
        clone_fixture(self.repo)
        self.branch = seed_identity()[1]
        self.args = argparse.Namespace(
            repo_dir=self.repo,
            workspace="ws",
            member="demo",
            project="id",
            tech_lead="@lead",
            branch=self.branch,
            qa_engines="claude",
            dev_engines="codex,claude,Codex",
            review_engines="claude",
            verify_engines="codex",
        )

    def test_owner_concurrency_defaults_preserve_saved_and_explicit_choices(self):
        from native_contract import DEFAULT_ISSUE_CONCURRENCY
        self.assertEqual(DEFAULT_ISSUE_CONCURRENCY, 2)
        for mode, expected in (("admin", 1), ("member", 3)):
            with self.subTest(mode=mode):
                self.args.installation_mode = mode
                choices, limits = setup.worker_limits(self.args, {})
                self.assertEqual(choices, dict(qa=expected, dev=expected, review="dev", verify="dev"))
                self.assertEqual(limits, dict.fromkeys(setup.ROLES, expected))
                old = dict(worker_concurrency=dict(qa=3, dev=5, review=1, verify="dev"))
                self.assertEqual(setup.worker_limits(self.args, old)[1], dict(qa=3, dev=5, review=1, verify=5))
                self.args.dev_concurrency = 6
                self.assertEqual(setup.worker_limits(self.args, old)[1], dict(qa=3, dev=6, review=1, verify=6))
                del self.args.dev_concurrency
        del self.args.installation_mode
        self.assertEqual(setup.worker_limits(self.args, dict(installation_mode="admin"))[1], dict.fromkeys(setup.ROLES, 1))

    def test_install_and_resume(self):
        preflight = patch.object(setup, "load_checks")
        preflight.start()
        self.addCleanup(preflight.stop)
        data = setup.install(self.args)
        paths = [Path(x["working_directory"]) for x in data["agents"]]
        self.assertEqual(len(set(paths)), 5)
        for agent in data["agents"]:
            instructions = Path(agent["instructions"]).read_text(encoding="utf-8")
            self.assertIn(agent["working_directory"], instructions)
            self.assertNotIn("__TECH_LEAD__", instructions)
            self.assertIn("优先使用 `ego-browser`", instructions)
            self.assertIn("`ego-browser skill`", instructions)
            if agent["role"] != "Verifybot":
                self.assertIn("记录具体原因和实际工具", instructions)
        _, dev, _, review, verify = paths
        self.assertEqual(git(review, "branch", "--show-current"), "")
        gate.prepare(dev, self.branch, "fix/sample", "Dev1")
        git(dev, "reset", "--soft", "HEAD~1")
        with self.assertRaises(ValueError):
            gate.prepare(dev, self.branch, "fix/sample", "Dev1")
        self.assertEqual(data, setup.install(self.args))
        self.assertEqual(git(dev, "rev-parse", "HEAD"), git(self.repo, "rev-parse", "HEAD~1"))
        self.assertEqual(git(verify, "branch", "--show-current"), "")
        self.assertEqual(git(self.repo, "branch", "--show-current"), self.branch)
        sha = git(self.repo, "rev-parse", "HEAD")
        with patch.object(gate, "run_checks", return_value=True) as runner:
            self.assertEqual(
                gate.test_revision(verify, sha, ("image", [["python", "-V"]]), lambda: None),
                git(self.repo, "rev-parse", "HEAD^{tree}"),
            )
            self.assertFalse(runner.call_args.args[0].exists())

    def test_rendered_qa_and_dispatch_share_exploration_budget(self):
        self.args.dev_engines = self.args.review_engines = self.args.verify_engines = ""
        worker, = setup.install(self.args, preview=True)["agents"]
        qa = worker["preview_instructions"]
        team = dict(workspace=self.args.workspace, project=self.args.project, branch=self.branch,
                    repository=setup.repository_id(self.repo), tech_lead=self.args.tech_lead,
                    workflow_version=setup.WORKFLOW_VERSION)
        dispatch = native.render_dispatch(team, "Dispatch-demo", {})
        budgets = [
            "- `qa_mode=standard` 常规探索最多 60 分钟、80 次工具调用、8 张截图读取。到 55 分钟或 68 次调用即停止探索。",
            "- `qa_mode=story` 剧本试玩最多 120 分钟、160 次工具调用、10 张截图读取。到 110 分钟或 140 次调用即停止探索。",
            "- `qa_mode=refactor` 重构机会只读审计最多 60 分钟、80 次工具调用、4 张截图读取。到 55 分钟或 68 次调用即停止审计。",
            "- `qa_mode=sweep` 大模块定期维护重构只读审计最多 120 分钟、160 次工具调用、6 张截图读取。到 110 分钟或 140 次调用即停止审计。",
        ]
        self.assertEqual(qa.splitlines().count("MTW_NATIVE_QA_BUDGET 3"), 1)
        self.assertEqual(qa.splitlines().count("MTW_NATIVE_QA_REFACTOR 1"), 1)
        self.assertEqual(qa.splitlines().count("MTW_NATIVE_QA_SWEEP 1"), 1)
        self.assertEqual(dispatch.splitlines().count("MTW_NATIVE_QA_BUDGET 3"), 1)
        self.assertEqual(dispatch.splitlines().count("MTW_NATIVE_PY_DISPATCH 1"), 1)
        self.assertEqual([s for s in qa.splitlines() if s.startswith("- `qa_mode=")], [budgets[0], *budgets[2:]])
        self.assertNotIn("剧本", qa)
        self.assertNotIn("删最老档", qa)
        for rule in ("一个功能的一条路径", "默认常规预算", ".mtw/roles/qa.md",
                     "qa_budget_exhausted", ".mtw/features/index.json",
                     "regression", "功能 ID", "用例 ID"):
            self.assertIn(rule, qa)
        for rule in ("禁止自行升档", "等待生成也计时", "不再读图", "不改测其他功能",
                     "mtw_result=TICKET:human", "不启动发布"):
            self.assertIn(rule, qa)

    def test_qa_checks_all_project_issues_before_creating_a_bug(self):
        self.args.dev_engines = self.args.review_engines = self.args.verify_engines = ""
        qa, = setup.install(self.args, preview=True)["agents"]
        instructions = qa["preview_instructions"]
        self.assertIn("MTW_NATIVE_UNIFIED_INTAKE 1", instructions)
        self.assertIn("所有发现统一经 Issuebot 查重并正式建单", instructions)
        self.assertIn('intake_handoff.py" --workspace-id ws --project id --scope ', instructions)
        self.assertIn("intake_handoff.py handoff", instructions)
        self.assertIn("mtw_native_claim.control_issue", instructions)
        self.assertIn("mtw_result=TICKET:intake", instructions)

    def test_empty_suffix_with_multiple_engines_requires_unique_node_overrides(self):
        self.args.qa_engines=self.args.review_engines=self.args.verify_engines=""
        self.args.dev_engines="codex,claude"
        self.args.postfix=""
        with self.assertRaisesRegex(ValueError,"Duplicate bot name"):
            setup.install(self.args,preview=True)
        self.assertFalse((self.repo/".multica").exists())
        self.args.node_postfix=["dev.claude=-B"]
        result=setup.install(self.args,preview=True)
        self.assertEqual([n["agent_name"] for n in result["agents"]],["mtw:Dev-demo","mtw:Dev-demo-B"])

    def test_shared_legacy_directory_is_preserved_but_split(self):
        self.args.verify_engines = ""
        self.args.qa_engines = ""
        self.args.review_engines = ""
        legacy = self.repo.parent / "wt-dev"
        git(self.repo, "worktree", "add", "--detach", str(legacy), "HEAD")
        marker = legacy / "work.txt"
        marker.write_text("draft")
        self.args.previous = dict(
            agents=[
                dict(
                    role="Devbot",
                    engine=engine,
                    agent_name="Dev-demo-" + engine,
                    working_directory=str(legacy),
                )
                for engine in ("codex", "claude")
            ]
        )
        paths = {Path(a["working_directory"]) for a in setup.install(self.args)["agents"]}
        self.assertEqual(len(paths), 2)
        self.assertNotIn(legacy, paths)
        self.assertEqual(marker.read_text(), "draft")

    def test_reject_other_directory(self):
        foreign = self.root / "foreign"
        foreign.mkdir()
        with self.assertRaises(ValueError):
            setup.worktree(self.repo, foreign, "HEAD")
        with self.assertRaises(ValueError):
            setup.valid("../member")

    def test_verify_requires_valid_config_before_writes(self):
        with self.assertRaisesRegex(ValueError, "checks.json"):
            setup.install(self.args)
        self.assertFalse((self.repo / ".multica").exists())
        self.assertFalse(list(self.root.glob("wt-*")))

    def test_no_fallback(self):
        self.args.verify_engines = ""
        self.args.branch = "absent-branch-for-test"
        with self.assertRaises(RuntimeError):
            setup.install(self.args)

    def test_confirm_target_tip_from_registered_origin(self):
        cfg = dict(repository=setup.repository_id(self.repo), branch=self.branch)
        self.assertEqual(d.target_tip(self.repo, cfg), git(self.repo, "rev-parse", "HEAD"))
        with self.assertRaisesRegex(ValueError, "origin"):
            d.target_tip(self.repo, dict(cfg, repository="wrong"))
        with self.assertRaisesRegex(ValueError, "confirm"):
            d.target_tip(self.repo, dict(cfg, branch="nonexistent-test-branch"))


def issue(status="in_progress", owner="dev", count=0):
    return dict(
        id="00000000-0000-0000-0000-000000000001",
        assignee_id=owner,
        project_id="project",
        status=status,
        updated_at="1970-01-01T00:01:40Z",
        created_at="1970-01-01T00:00:00Z",
        labels=[{"name": "mtw:type:bug"}, {"name": f"mtw:attempt:{count}"}],
        metadata={"mtw_ticket": "100.nonce.dev"},
    )


class Policy(unittest.TestCase):
    def test_external_labels_do_not_affect_budget_or_type(self):
        item = issue(count=1)
        item["labels"].extend({"name": label} for label in ("attempt:3", "review:pending", "type:qa-session"))
        self.assertEqual(d.attempts(item), 1)
        self.assertEqual(d.role_of(item), "dev")
        self.assertIsNone(d.role_of({"labels": [{"name": "type:bug"}]}))
        self.assertIn("mtw:regression", d.transition(item, "verify", "regression")["add"])

    def test_missing_issue_needs_resource_specific_diagnostic(self):
        for message in (
            "404",
            "HTTP 404: route /issue not found",
            "issue other not found",
            "profile not found",
        ):
            self.assertFalse(d.missing_issue(RuntimeError(message), "key"))
        for message in (
            "issue not found",
            "HTTP 404: issue key not found",
            "('issue', 'get'): Issue not found",
        ):
            self.assertTrue(d.missing_issue(RuntimeError(message), "key"))

    def test_budget(self):
        for role, reason in [
            ("dev", "fail"),
            ("review", "reject"),
            ("verify", "reject"),
            ("verify", "regression"),
        ]:
            self.assertIn("mtw:need-human", d.transition(issue(count=2), role, reason)["add"])
            self.assertEqual(d.transition(issue(count=2), role, reason)["status"], "blocked")
            plan = d.transition(issue(count=1), role, reason)
            self.assertIn("mtw:attempt:2", plan["add"])
            self.assertEqual(plan["status"], "todo")
        self.assertIn("mtw:attempt:2", d.transition(issue(count=2), "dev", "quota")["add"])
        outdated = d.transition(issue(count=2), "verify", "outdated")
        self.assertEqual(outdated["status"], "todo")
        self.assertIn("mtw:attempt:2", outdated["add"])
        self.assertNotIn("mtw:need-human", outdated["add"])

    def test_quota_and_stale(self):
        item = issue()
        run = dict(
            agent_id="dev", created_at=item["updated_at"], status="failed", error="429 quota"
        )
        self.assertEqual(d.outcome(item, "dev", [run], 101), "quota")
        run["status"] = "running"
        self.assertIsNone(d.outcome(item, "dev", [run], 5000))
        self.assertEqual(d.outcome(item, "dev", [], 5000), "retry")
        item["metadata"]["mtw_result"] = "old:fail"
        self.assertIsNone(d.outcome(item, "dev", [], 120))
        item["metadata"]["mtw_result"] = "100.nonce.dev:review"
        self.assertEqual(d.outcome(item, "dev", [], 120), "review")
        # Run cursor matches even when server clock lags behind dispatcher clock.
        item["metadata"].pop("mtw_result")
        skewed_run = dict(
            id="new-run",
            agent_id="dev",
            created_at="1970-01-01T00:01:00Z",
            completed_at="1970-01-01T00:01:30Z",
            status="completed",
        )
        self.assertEqual(d.outcome(item, "dev", [skewed_run], 200, seen_runs={"old-run"}), "retry")
        self.assertIsNone(d.outcome(item, "dev", [skewed_run], 120, seen_runs={"old-run"}))

    def test_choice(self):
        agents = {a: dict(status="idle", runtime_id="r", max_concurrent_tasks=1) for a in "ab"}
        cooled = {"a": {"quota": 300}}
        self.assertEqual(d.choose("ab", agents, {"r"}, set(), cooled, 100), "b")
        self.assertIsNone(d.choose("ab", agents, {"r"}, {"b"}, cooled, 100))
        self.assertEqual(d.choose("ab", agents, {"r"}, set(), cooled, 301), "a")
        self.assertEqual(d.choose("a", agents, {"r"}, set(), cooled, 100), "human")
        self.assertIsNone(d.choose("ab", agents, set(), set(), {}, 100))
        agents["b"]["instructions"] = provision.INACTIVE
        self.assertEqual(d.choose("ab", agents, {"r"}, set(), cooled, 100), "human")

    def test_enqueue_uses_stdin(self):
        with (
            patch.object(api, "cli", side_effect=[dict(issues=[], has_more=False), {"id": "iss"}, None, None]) as call,
            patch.object(api, "labels", return_value={"mtw:attempt:0": "l0", "mtw:type:bug": "lb"}),
        ):
            api.enqueue("project", False, "bug", "line1\nline2", scope="scope")
            self.assertEqual(call.call_args_list[0].args[:2], ("issue", "list"))
            first = call.call_args_list[1]
            self.assertIn("--description-stdin", first.args)
            self.assertNotIn("--description", first.args)
            self.assertEqual(first.kwargs["stdin"], "line1\nline2")

    def test_load_checks_rejects_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "local-node-a.json"
            manifest.write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                node.load_checks(manifest)

    def test_pagination(self):
        with patch.object(
            api,
            "cli",
            side_effect=[dict(issues=[issue()], has_more=True), dict(issues=[], has_more=False)],
        ) as call:
            self.assertEqual(len(list(api.issues("project"))), 1)
            self.assertEqual(call.call_args.args[-1], "1")

    def test_rework_branch(self):
        item = issue()
        original = node.fix_branch(item)
        item["metadata"]["mtw_merged"] = "72:sha"
        self.assertEqual(node.fix_branch(item), original + "-after-72")

    def test_qa_cap(self):
        with (
            patch.object(api, "cli") as call,
            patch.object(api, "labels", return_value={}),
            patch.object(api, "issues", return_value=[issue()] * 15),
        ):
            api.enqueue("project", True, "session", "", scope="scope")
            call.assert_not_called()

    def test_registration(self):
        skill = ROOT / "templates" / "multica-qabot-runner.tmpl"
        config = {
            "agents": [dict(agent_name="QA-A", engine="codex", instructions=str(skill))]
        }
        with patch.object(
            provision, "cli", side_effect=[[], [dict(id="r", provider="codex")], {}]
        ) as call:
            provision.register(config, {"QA-A": "r"}, True)
            self.assertIn("--instructions", call.call_args.args)
            self.assertIn("--max-concurrent-tasks", call.call_args.args)

    def test_registration_preview_uses_file_for_oversized_windows_instructions_without_writes(self):
        config = {"agents": [dict(agent_name="QA-A", engine="codex", preview_instructions="X" * 32767)]}
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(provision, "cli", side_effect=[[], [dict(id="r", provider="codex")]]) as call,
            patch.object(provision, "check_command_length", wraps=api.check_command_length) as checked,
            patch.object(provision, "TemporaryDirectory") as directory,
        ):
            provision.register(config, {"QA-A": "r"}, False)
        self.assertIn("--instructions-file", checked.call_args.args[0])
        directory.assert_not_called()
        self.assertEqual(call.call_count, 2)

    def test_registration_preview_still_rejects_oversized_non_instruction_flags(self):
        name = "Q" * 32767
        config = {"agents": [dict(agent_name=name, engine="codex", preview_instructions="instructions")]}
        with (
            patch.object(sys, "platform", "win32"),
            patch.object(provision, "cli", side_effect=[[], [dict(id="r", provider="codex")]]) as call,
            self.assertRaisesRegex(ValueError, "Windows command-line limit"),
        ):
            provision.register(config, {name: "r"}, False)
        self.assertEqual(call.call_count, 2)

    def test_workflow_and_schedule(self):
        steps = [
            {"status_key": key, "handler": {"type": "none"}}
            for key in ("todo", "in_progress", "in_review", "done")
        ]

        def remote(*args):
            if args == ("user", "profile", "get"):
                return {"id": "admin"}
            if args == ("workspace", "member", "list"):
                return [dict(user_id="admin", role="admin")]
            if args[:3] == ("project", "workflow", "get"):
                return {"uses_default": True}
            if args[:2] == ("workflow", "list"):
                return []
            if args[:2] == ("workflow", "create"):
                self.assertTrue({"status_key": "in_review"} in api.load(args[-1]))
                return {"id": "w"}
            if args[:2] == ("workflow", "get"):
                return {"id":"w", "owner_id":"admin", "steps": steps}
            if args[:2] == ("autopilot", "list"):
                return {"autopilots": []}
            if args[:2] == ("autopilot", "create"):
                self.prompt = args[args.index("--description") + 1]
                return {"autopilot": {"id": "auto"}}
            if args[:2] == ("autopilot", "get"):
                return {
                    "autopilot": dict(
                        assignee_id="qa",
                        project_id="project",
                        execution_mode="run_only",
                        description=self.prompt,
                        status="active",
                    ),
                    "triggers": [],
                }
            if args[:3] == ("project", "workflow", "set") or args[:2] == (
                "autopilot",
                "trigger-add",
            ):
                return {}
            raise AssertionError(args)

        with patch.object(provision, "cli", side_effect=remote) as call:
            provision.workflow("project", True, caller="admin")
            self.assertEqual(call.call_args.args[:3], ("project", "workflow", "set"))

    def test_custom_workflow_preserved(self):
        with patch.object(
            provision, "cli", return_value={"uses_default": False, "workflow": {"name": "Existing"}}
        ) as call:
            with self.assertRaises(ValueError):
                provision.workflow("project", True)
            self.assertEqual(call.call_count, 1)

    def test_compatible_custom_workflow_reused_without_writes(self):
        workflow = {"uses_default": False, "workflow": {"id": "custom", "name": "Existing"}}
        steps = [{"status_key": k, "handler": {"type": "none"}}
                 for k in ("todo", "in_progress", "in_review", "done")]
        with patch.object(provision, "cli", side_effect=[workflow, {"steps": steps}]) as call:
            provision.workflow("project", True)
            self.assertEqual(call.call_count, 2)
            self.assertEqual(call.call_args.args, ("workflow", "get", "custom"))
        steps[0]["handler"] = {"type": "agent"}
        with patch.object(provision, "cli", side_effect=[workflow, {"steps": steps}]):
            with self.assertRaisesRegex(ValueError, "conflicts with dispatcher"):
                provision.workflow("project", True)


class Queue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.cfg = dict(
            workspace="ws",
            repository="github.com/org/repo",
            branch="main",
            workflow_version=setup.WORKFLOW_VERSION,
            qa=["qa"],
            dev=["dev"],
            review=["review"],
            verify=["verify"],
            project="project",
            tech_lead="lead",
        )
        self.items = [issue("todo", None)]
        self.agents = [
            dict(
                id=a,
                name=a,
                instructions=setup.scope_marker(self.cfg, a, a),
                status="idle",
                runtime_id="r",
                max_concurrent_tasks=1,
            )
            for a in ("qa", "dev", "verify", "review")
        ]
        self.active = []
        self.calls = []
        self.history = []
        target = patch.object(d, "target_tip", return_value=MERGED)
        self.target_tip = target.start()
        self.addCleanup(target.stop)
        for name, fn in dict(
            cli=self.cli,
            issues=lambda p, statuses="todo,in_progress,in_review": [
                copy.deepcopy(i) for i in self.items if i["status"] in statuses.split(",")
            ],
            check_scope=lambda c: None,
            labels=lambda: {x: x for x in provision.LABELS},
            put=self.put,
        ).items():
            mocked = patch.object(d, name, fn)
            mocked.start()
            self.addCleanup(mocked.stop)

    def put(self, key, name, value):
        next(x for x in self.items if x["id"] == key)["metadata"]["mtw_" + name] = value

    def cli(self, *args, stdin=None):
        self.calls.append(args)
        if args[:3] == ("issue", "comment", "add"):
            self.comment = stdin
            return {"id": "comment", "issue_id": args[3]}
        if args[:2] == ("agent", "list"):
            return self.agents
        if args[:2] == ("runtime", "list"):
            return [dict(id="r", status="online")]
        if args[1] == "runs":
            return self.active if "--active" in args else self.history
        if args[1] == "cancel-task":
            return
        target = next(x for x in self.items if x["id"] == args[3 if args[1] == "label" else 2])
        if args[1] == "get":
            return copy.deepcopy(target)
        if args[1] == "label":
            if args[2] == "add":
                target["labels"].append({"name": args[4]})
            else:
                target["labels"].remove({"name": args[4]})
        elif args[1] == "update":
            target["status"] = args[args.index("--status") + 1]
            if "--assignee-id" in args:
                target["assignee_id"] = args[args.index("--assignee-id") + 1]
        elif args[1] == "assign":
            target["assignee_id"] = None
        else:
            raise AssertionError(args)

    def tick(self):
        for agent in self.agents:
            agent.setdefault("name", agent["id"])
            for role in ("dev", "review", "verify", "qa"):
                if agent["id"] in self.cfg.get(role, []):
                    agent.setdefault(
                        "instructions", setup.scope_marker(self.cfg, agent["name"], role)
                    )
        d.Dispatcher(self.cfg, self.path, True).tick()

    def test_legacy_automation_labels_excluded_from_new_claims(self):
        self.cfg["excluded_labels"] = ["ai-fix"]
        self.items[0]["labels"].append({"name": "ai-fix"})
        self.tick()
        self.assertIsNone(self.items[0]["assignee_id"])
        self.assertFalse(any(c[:2] == ("issue", "update") for c in self.calls))
        self.items[0]["labels"].remove({"name": "ai-fix"})
        self.tick()
        self.assertEqual(self.items[0]["assignee_id"], "dev")

    def report(self, value):
        item = self.items[0]
        item["metadata"]["mtw_result"] = api.meta(item, "ticket") + ":" + value
        self.tick()

    def test_human_comment_retries_only_the_pending_comment(self):
        self.tick()
        calls = []

        def lost(*args, **kwargs):
            if args[:3] == ("issue", "comment", "add"):
                calls.append(args)
                raise RuntimeError("lost response")
            return self.cli(*args, **kwargs)

        with patch.object(d, "cli", lost):
            self.report("human")
        self.assertEqual(self.items[0]["status"], "blocked")
        self.assertTrue(api.load(self.path)["pending"])
        self.calls.clear()
        self.tick()
        self.assertIn(calls[0], self.calls)
        self.assertFalse(any(c[:2] == ("issue", "update") for c in self.calls))
        self.assertIn("人工操作", self.comment)
        self.assertFalse(api.load(self.path)["pending"])

    def approve(self):
        item = self.items[0]
        approve(item, api.meta(item, "ticket"))
        self.report("approved")
        self.tick()

    def verification(self):
        item = issue("in_review", None)
        self.items = [item]
        item["labels"].append({"name": "mtw:verify:stage-1"})
        approve(item)
        self.tick()
        self.assertEqual(item["assignee_id"], "verify")
        verify(item)
        return item

    def add_spare(self):
        self.cfg["dev"].append("spare")
        self.agents.append(dict(id="spare", status="idle", runtime_id="r", max_concurrent_tasks=1))

    def test_end_to_end(self):
        item = self.items[0]
        self.agents[1]["status"] = "working"
        self.tick()
        self.assertIsNone(item["assignee_id"])
        self.agents[1]["status"] = "idle"
        self.tick()
        self.assertEqual(item["assignee_id"], "dev")
        self.report("review")
        self.tick()
        self.assertEqual(item["assignee_id"], "review")
        self.report("reject")
        self.tick()
        self.assertEqual(item["assignee_id"], "dev")
        self.report("review")
        self.tick()
        self.approve()
        self.assertEqual(item["assignee_id"], "verify")
        self.report("reject")
        self.tick()
        self.assertEqual(d.attempts(item), 2)
        self.report("review")
        self.tick()
        self.assertEqual(item["assignee_id"], "review")
        self.approve()
        verify(item)
        self.report("passed")
        self.assertEqual(item["status"], "done")

    def test_verify_command_records_are_consumed_through_post_merge_recovery(self):
        item = self.items[0]
        self.tick()
        self.report("review")
        self.tick()
        self.approve()
        remote = api.meta(item, "remote")
        cfg = dict(
            self.cfg,
            agents=[
                dict(
                    agent_id="verify",
                    agent_name="verify",
                    role="Verifybot",
                    working_directory=str(self.path.parent),
                )
            ],
        )
        args = ["node.py", str(self.path.parent / "manifest.json"), "verify", "verify", item["id"]]
        opened = dict(state="OPEN", headRefOid=HEAD, mergeCommit=None)
        merged = dict(state="MERGED", headRefOid=HEAD, mergeCommit={"oid": MERGED})
        with (
            patch.object(node, "load", return_value=cfg),
            patch.object(node, "check_scope"),
            patch.object(node, "repository_id", return_value=self.cfg["repository"]),
            patch.object(node, "worktree"),
            patch.object(node, "load_checks", return_value=[]),
            patch.object(node, "cli", self.cli),
            patch.object(node, "put", self.put),
            patch.object(gate, "cli", self.cli),
            patch.object(gate, "labels", return_value={x: x for x in provision.LABELS}),
            patch.object(gate, "put", self.put),
            patch.object(gate, "view", side_effect=[opened, opened, merged, merged]) as view,
            patch.object(gate, "sync", side_effect=[BASE, BASE, MERGED, MERGED, TIP, TIP, TIP]),
            patch.object(gate, "git", side_effect=[HEAD, BASE, MERGED, TREE, MERGED, TREE]),
            patch.object(gate, "github", return_value='[{"bucket":"pass"}]') as gh,
            patch.object(gate, "test_revision", return_value=TREE) as tested,
        ):
            with patch.object(sys, "argv", [*args, "--merge"]):
                node.main()
            self.assertEqual(api.meta(item, "result"), api.meta(item, "ticket") + ":passed")
            self.assertEqual(d.outcome(item, "verify", [], 100), "passed")
            self.assertEqual(view.call_args.args[-1], remote)
            self.target_tip.return_value = TIP
            self.tick()  # Branch advanced after the verifier reported.
            self.tick()  # Release the old assignment.
            self.tick()  # Reassign the same merged PR for stage 2.
            self.assertIn("mtw:verify:stage-2", api.tags(item))
            with patch.object(sys, "argv", args):
                node.main()
            self.tick()
            self.assertEqual(item["status"], "done")
            self.assertEqual([c.args[1] for c in tested.call_args_list], [HEAD, MERGED, TIP])
            self.assertEqual(sum(c.args[2] == "merge" for c in gh.call_args_list), 1)
            self.assertEqual(d.attempts(item), 0)

    def test_manual_reassignment_does_not_repeat_failure(self):
        self.tick()
        self.report("fail")
        item = self.items[0]
        self.assertEqual(api.meta(item, "consumed"), api.meta(item, "ticket"))
        item.update(status="in_progress", assignee_id="dev")
        self.tick()
        self.assertEqual(d.attempts(item), 1)
        self.assertEqual(item["assignee_id"], "dev")
        self.assertEqual(item["status"], "in_progress")

    def test_reopened_issue_retains_manual_assignment(self):
        item = self.verification()
        self.report("passed")
        self.assertEqual(item["status"], "done")
        item["status"] = "in_review"
        self.tick()
        self.assertEqual(item["status"], "in_review")

    def test_lost_completion_response_does_not_close_reopened_issue_again(self):
        item = self.verification()

        def lost(*args):
            reply = self.cli(*args)
            if args[:2] == ("issue", "update") and "done" in args:
                raise RuntimeError("response lost")
            return reply

        with patch.object(d, "cli", lost):
            self.report("passed")
        self.assertEqual(item["status"], "done")
        self.assertIn(item["id"], api.load(self.path)["pending"])
        item["status"] = "in_review"
        before = copy.deepcopy(item)
        self.tick()
        self.tick()
        self.assertEqual(item, before)
        self.assertEqual(sum("done" in c for c in self.calls), 1)
        self.assertNotIn(item["id"], api.load(self.path)["pending"])

    def test_unconfirmed_completion_is_visible_and_never_blindly_replayed(self):
        item = self.verification()

        def lost(*args):
            if args[:2] == ("issue", "update") and "done" in args:
                raise RuntimeError("request interrupted")
            return self.cli(*args)

        with patch.object(d, "cli", lost):
            self.report("passed")
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.tick()
            self.tick()
        self.assertEqual(item["status"], "in_review")
        self.assertIn(item["id"], out.getvalue())
        self.assertIn("completion_unknown", out.getvalue())
        item["status"] = "done"
        self.tick()
        self.assertNotIn(item["id"], api.load(self.path)["attention"])

    def test_legacy_ticket_is_consumed_even_without_cursor(self):
        self.items = [issue()]
        self.report("fail")
        self.items[0].update(status="in_progress", assignee_id="dev")
        self.tick()
        self.assertEqual(d.attempts(self.items[0]), 1)

    def test_consumed_ticket_resumes_pending_status_update(self):
        self.tick()
        item = self.items[0]
        original = self.cli

        def interrupted(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("interrupted")
            return original(*args)

        with patch.object(d, "cli", interrupted):
            self.report("fail")
        self.assertIn(item["id"], api.load(self.path)["pending"])
        self.assertEqual(api.meta(item, "consumed"), api.meta(item, "ticket"))
        self.tick()
        self.assertEqual(item["status"], "todo")
        self.assertIsNone(item["assignee_id"])
        self.assertEqual(d.attempts(item), 1)

    def test_dispatch_skips_drifted_agent(self):
        for field, value in (("branch", "next"), ("repository", "github.com/other/repo")):
            self.agents[1]["instructions"] = setup.scope_marker(
                dict(self.cfg, **{field: value}), "dev", "dev"
            )
            self.tick()
            self.assertIsNone(self.items[0]["assignee_id"])

    def test_inflight_scope_change_preserves_cursor_and_failure_budget(self):
        self.tick()
        item = self.items[0]
        ticket = api.meta(item, "ticket")
        dev = self.agents[1]
        original = dev["instructions"]
        for instructions in (
            setup.scope_marker(dict(self.cfg, branch="other"), "dev", "dev"),
            setup.scope_marker(dict(self.cfg, repository="elsewhere"), "dev", "dev"),
            provision.INACTIVE + "\n" + original,
        ):
            dev["instructions"] = instructions
            self.report("fail")
            self.assertIn(ticket, api.load(self.path)["seen_runs"])
            self.assertEqual(d.attempts(item), 0)
            self.assertEqual(item["assignee_id"], "dev")
        dev["instructions"] = original
        self.tick()
        self.assertEqual(d.attempts(item), 1)
        self.assertIsNone(item["assignee_id"])

    def test_pending_handoff_waits_for_scope_to_match_after_restart(self):
        item = self.verification()
        agent = self.agents[2]
        original = agent["instructions"]
        self.target_tip.side_effect = RuntimeError("offline")
        self.report("passed")
        self.target_tip.side_effect = None
        agent["instructions"] = setup.scope_marker(
            dict(self.cfg, branch="next"), "verify", "verify"
        )
        self.tick()
        self.assertIn(item["id"], api.load(self.path)["pending"])
        self.assertEqual(item["status"], "in_review")
        agent["instructions"] = original
        self.tick()
        self.assertEqual(item["status"], "done")

    def test_old_team_config_refused(self):
        del self.cfg["workflow_version"]
        for cfg in (self.cfg, dict(self.cfg, workflow_version=2)):
            with (
                self.subTest(version=cfg.get("workflow_version")),
                self.assertRaisesRegex(ValueError, "team.json"),
            ):
                d.Dispatcher(cfg, self.path, True).tick()
        self.assertFalse(self.calls)

    def test_failed_claim_backoff_survives_restart(self):
        original = self.cli

        def denied(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("denied")
            return original(*args)

        key = self.items[0]["id"]
        with (
            patch.object(d, "cli", side_effect=denied) as calls,
            patch.object(d.time, "time", return_value=100) as now,
        ):
            self.tick()
            self.tick()
            self.assertEqual(
                sum(c.args[:2] == ("issue", "update") for c in calls.call_args_list), 1
            )
            now.return_value = 161
            self.tick()
            state = api.load(self.path)
            self.assertEqual(state["seen_runs"], {})
            self.assertEqual(
                state["claims"], {key: {"failures": 2, "until": 281, "failed_agent": "dev"}}
            )
        self.tick()
        self.assertEqual(api.load(self.path)["claims"], {})
        self.assertEqual(self.items[0]["assignee_id"], "dev")

    def test_closed_issue_drops_uncertain_claim(self):
        item = self.items[0]
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.claims[item["id"]] = dict(ticket="t", agent="dev", prior=["r"], until=123, failures=1)
        disp.save()
        item["status"] = "done"
        with patch.object(d, "issues", return_value=[]):
            self.tick()
        state = api.load(self.path)
        self.assertEqual(state["claims"], {})
        self.assertEqual(state["seen_runs"], {})

    def test_unavailable_profile_and_runs_do_not_discard_uncertain_claim(self):
        item = self.items[0]
        key = item["id"]
        ticket = "100.nonce.dev.dev"
        item["metadata"]["mtw_ticket"] = ticket
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.claims[key] = dict(
            ticket=ticket,
            agent="dev",
            prior=["old"],
            until=160,
            failures=1,
            confirm_after=220,
            misses=2,
        )
        disp.save()
        for action, error in (
            ("get", "profile not found"),
            ("get", "HTTP 404: route unavailable"),
            ("runs", "HTTP 404: runs unavailable"),
        ):

            def unavailable(*args):
                if args[:2] == ("issue", action):
                    raise RuntimeError(error)
                return self.cli(*args)

            with self.subTest(action=action), patch.object(d, "cli", unavailable):
                self.tick()
                self.assertEqual(api.load(self.path)["claims"][key]["ticket"], ticket)
                self.assertIsNone(item["assignee_id"])
        item.update(assignee_id="dev", status="in_progress")
        self.report("review")
        self.assertEqual(item["status"], "in_review")
        self.assertEqual(api.meta(item, "consumed"), ticket)

    def test_lost_assignment_response_and_read_recover_after_restart(self):
        original = self.cli
        self.history = [dict(id="previous", agent_id="dev", status="failed")]

        def timeout(*args):
            if self.items[0]["assignee_id"] and args[:2] == ("issue", "get"):
                raise RuntimeError("unavailable")
            result = original(*args)
            if args[:2] == ("issue", "update"):
                raise RuntimeError("lost response")
            return result

        with patch.object(d, "cli", timeout):
            self.tick()
        item = self.items[0]
        self.assertIn(item["id"], api.load(self.path)["claims"])
        item["updated_at"] = "2099-01-01T00:00:00Z"
        self.tick()
        state = api.load(self.path)
        self.assertEqual(state["claims"], {})
        self.assertEqual(state["seen_runs"][api.meta(item, "ticket")], ["previous"])
        self.assertEqual(sum(c[:2] == ("issue", "update") for c in self.calls), 1)
        self.report("review")
        self.assertEqual(item["status"], "in_review")

    def test_delayed_assignment_after_timeout_and_negative_reads(self):
        item = self.items[0]
        self.history = [dict(id="before", agent_id="dev", status="failed")]

        def timeout(*args):
            if args[:2] == ("issue", "update"):
                raise subprocess.TimeoutExpired("multica", 60)
            return self.cli(*args)

        with patch.object(d.time, "time", return_value=100) as now:
            with patch.object(d, "cli", timeout):
                self.tick()
            ticket = api.meta(item, "ticket")
            attempt = api.load(self.path)["claims"][item["id"]]
            self.assertEqual(attempt["ticket"], ticket)
            self.assertEqual(attempt["prior"], ["before"])
            # Neither the same issue nor another issue can use this uncertain slot.
            self.items.append(dict(issue("todo", None), id="second"))
            now.return_value = 161
            self.tick()
            self.assertTrue(all(i["assignee_id"] is None for i in self.items))
            self.assertEqual(api.meta(item, "ticket"), ticket)
            item.update(assignee_id="dev", status="in_progress")
            now.return_value = 225
            self.tick()
            state = api.load(self.path)
            self.assertEqual(state["seen_runs"][ticket], ["before"])
            self.assertNotIn(item["id"], state["claims"])
            self.report("review")
            self.assertEqual(item["status"], "in_review")
            self.assertEqual(api.meta(item, "consumed"), ticket)

    def test_uncertain_claim_waits_for_repeated_reads_and_no_active_run(self):
        self.add_spare()
        item = self.items[0]

        def lost(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("connection reset")
            return self.cli(*args)

        with patch.object(d.time, "time", return_value=100) as now:
            with patch.object(d, "cli", lost):
                self.tick()
            ticket = api.meta(item, "ticket")
            now.return_value = 500
            self.tick()  # Only two negative reads, despite elapsed time.
            self.assertIsNone(item["assignee_id"])
            self.active = [dict(id="run", agent_id="dev", status="running")]
            self.tick()
            self.assertEqual(api.load(self.path)["claims"][item["id"]]["ticket"], ticket)
            self.active = []
            self.tick()
            self.assertEqual(item["assignee_id"], "spare")
            self.assertNotIn(ticket, api.load(self.path)["seen_runs"])

    def test_late_assignment_during_backoff_keeps_original_cursor(self):
        item = self.items[0]

        def lost(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("timeout")
            return self.cli(*args)

        with patch.object(d.time, "time", return_value=100) as now:
            with patch.object(d, "cli", lost):
                self.tick()
            ticket = api.meta(item, "ticket")
            now.return_value = 170
            self.tick()
            now.return_value = 230
            self.tick()
            state = api.load(self.path)
            self.assertEqual(state["claims"][item["id"]]["failed_agent"], "dev")
            self.assertEqual(state["claims"][item["id"]]["ticket"], ticket)
            item.update(status="in_progress", assignee_id="dev")
            now.return_value = 245
            self.report("review")
            self.assertEqual(item["status"], "in_review")
            self.assertEqual(api.meta(item, "consumed"), ticket)
            self.assertEqual(api.load(self.path)["claims"], {})

    def test_denied_assignment_fails_over_after_restart_even_past_cooldown(self):
        self.add_spare()
        item = self.items[0]
        selected = []

        def deny_first(*args):
            if args[:2] == ("issue", "update"):
                selected.append(args[args.index("--assignee-id") + 1])
                if selected[-1] == "dev":
                    raise RuntimeError("permission denied")
            return self.cli(*args)

        with (
            patch.object(d, "cli", deny_first),
            patch.object(d.time, "time", return_value=100) as now,
        ):
            self.tick()
            self.assertEqual(api.load(self.path)["cooldown"]["dev"]["dispatch"], 160)
            now.return_value = 300
            self.tick()
        self.assertEqual(selected, ["dev", "spare"])
        self.assertEqual(item["assignee_id"], "spare")
        self.assertEqual(d.attempts(item), 0)
        self.assertEqual(api.load(self.path)["claims"], {})

    def missed_claim(self, now):
        def lost(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("timeout")
            return self.cli(*args)

        now.return_value = 100
        self.history = [dict(id="before", agent_id="dev", status="failed")]
        with patch.object(d, "cli", lost):
            self.tick()
        now.return_value = 170
        self.tick()
        now.return_value = 230
        return api.meta(self.items[0], "ticket")

    def test_late_assignment_while_replacing_ticket_is_not_stranded(self):
        self.add_spare()
        item = self.items[0]

        def late(key, field, value):
            self.put(key, field, value)
            if field == "ticket":
                item.update(status="in_progress", assignee_id="dev")
                self.active = [dict(id="old-run", agent_id="dev", status="running")]

        with patch.object(d.time, "time") as now:
            old = self.missed_claim(now)
            with patch.object(d, "put", late):
                self.tick()
            self.assertNotEqual(api.meta(item, "ticket"), old)
            self.tick()
            self.assertEqual(item["assignee_id"], "dev")
            self.active = []
            self.tick()
            self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.assertEqual(d.attempts(item), 0)
        self.assertFalse(api.load(self.path)["claims"])

    def test_superseded_assignment_after_success_survives_restart(self):
        self.add_spare()
        item = self.items[0]
        with patch.object(d.time, "time") as now:
            self.missed_claim(now)
            self.tick()
            self.assertEqual(item["assignee_id"], "spare")
            item.update(assignee_id="dev")
            self.tick()
            self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.assertFalse(api.load(self.path)["seen_runs"])

    def test_failed_replacement_metadata_preserves_prior_cursor(self):
        self.add_spare()
        item = self.items[0]
        with patch.object(d.time, "time") as now:
            old = self.missed_claim(now)
            with patch.object(d, "put", side_effect=RuntimeError("metadata unavailable")):
                self.tick()
            item.update(status="in_progress", assignee_id="dev")
            self.tick()
            self.assertEqual(api.load(self.path)["seen_runs"][old], ["before"])
            self.report("review")
        self.assertIsNone(item["assignee_id"])
        self.assertEqual(item["status"], "in_review")

    def test_late_assignment_after_denied_replacement_is_reconciled(self):
        self.add_spare()
        item = self.items[0]

        def reject(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("permission denied")
            return self.cli(*args)

        with patch.object(d.time, "time") as now:
            self.missed_claim(now)
            with patch.object(d, "cli", reject):
                self.tick()
            item.update(assignee_id="dev", status="in_progress")
            self.tick()
            self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertFalse(api.load(self.path)["claims"])

    def test_same_agent_late_write_after_ticket_replacement_recovers(self):
        item = self.items[0]

        def late(key, field, value):
            self.put(key, field, value)
            if field == "ticket":
                item.update(status="in_progress", assignee_id="dev")

        with patch.object(d.time, "time") as now:
            self.missed_claim(now)
            self.tick()
            now.return_value = 500
            with patch.object(d, "put", late):
                self.tick()
            self.tick()
            self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))

    def test_late_claim_never_takes_over_external_assignment(self):
        self.add_spare()
        item = self.items[0]
        with patch.object(d.time, "time") as now:
            self.missed_claim(now)
            self.tick()
            item.update(assignee_id="someone-else")
            snapshot = copy.deepcopy(item)
            self.tick()
            self.tick()
        self.assertEqual(item, snapshot)
        self.assertEqual(api.load(self.path)["claims"], {})

    def test_failed_agent_cools_across_issues_without_blocking_spare(self):
        self.add_spare()
        self.items.append(dict(issue("todo", None), id="second"))

        def reject(*args):
            if args[:2] == ("issue", "update"):
                raise RuntimeError("403 Forbidden")
            return self.cli(*args)

        self.agents[-1]["status"] = "working"
        with patch.object(d, "cli", reject):
            self.tick()
        self.agents[-1]["status"] = "idle"
        self.tick()
        self.assertEqual(self.items[0]["assignee_id"], "spare")
        self.assertIsNone(self.items[1]["assignee_id"])

    def test_no_double_booking(self):
        self.items.append(dict(issue("todo", None), id="other"))
        self.tick()
        self.assertIsNone(self.items[1]["assignee_id"])
        self.report("quota")
        self.assertEqual(self.items[1]["assignee_id"], "lead")

    def test_serial_verify(self):
        self.cfg["verify"].append("spare")
        self.agents.append(dict(id="spare", status="idle", runtime_id="r", max_concurrent_tasks=1))
        self.items = [issue("in_review", None), dict(issue("in_review", None), id="other")]
        for item in self.items:
            item["labels"].append({"name": "mtw:verify:stage-1"})
            approve(item)
        self.tick()
        self.assertEqual(self.items[0]["assignee_id"], "verify")
        self.assertIsNone(self.items[1]["assignee_id"])

    def test_unsigned_result(self):
        self.tick()
        self.report("review")
        self.tick()
        self.approve()
        self.report("passed")
        self.assertEqual(self.items[0]["assignee_id"], "lead")

    def queued_second_verification(self):
        self.cfg["verify"].append("spare")
        self.agents.append(dict(id="spare", status="idle", runtime_id="r", max_concurrent_tasks=1))
        other = dict(issue("in_review", None), id="another")
        other["labels"].append({"name": "mtw:verify:stage-1"})
        approve(other)
        self.items.append(other)
        return other

    def test_blocked_verification_keeps_project_slot_even_when_page_omits_it(self):
        item = self.verification()
        other = self.queued_second_verification()
        item.update(status="blocked", blocked_count=1)
        self.agents[2]["status"] = "working"
        self.tick()
        self.assertIsNone(other["assignee_id"])
        with patch.object(d, "issues", return_value=[copy.deepcopy(other)]):
            self.tick()
        self.assertIsNone(other["assignee_id"])
        item.update(status="in_review", blocked_count=0)
        self.report("passed")
        self.assertEqual(item["status"], "done")
        self.tick()
        self.assertEqual(other["assignee_id"], "spare")

    def test_verification_slot_waits_for_active_run_after_external_release(self):
        item = self.verification()
        other = self.queued_second_verification()
        item.update(status="cancelled", assignee_id=None)
        self.active = [dict(agent_id="verify", status="running")]
        with patch.object(
            d,
            "cli",
            side_effect=lambda *a: [] if a[:3] == ("issue", "runs", "another") else self.cli(*a),
        ):
            self.tick()
            self.assertIsNone(other["assignee_id"])
            self.active = []
            self.tick()
        self.assertIsNotNone(other["assignee_id"])

    def test_another_verifier_taking_over_does_not_free_the_slot(self):
        item = self.verification()
        other = self.queued_second_verification()
        item["assignee_id"] = "spare"
        self.tick()
        self.assertIsNone(other["assignee_id"])
        self.assertEqual(api.load(self.path)["verifications"][item["id"]], "spare")
        self.assertEqual(item["assignee_id"], "spare")

    def test_malformed_pending_evidence_isolated_and_other_verification_runs(self):
        item = self.verification()
        self.target_tip.side_effect = RuntimeError("offline")
        self.report("passed")
        self.target_tip.side_effect = None
        item["metadata"]["mtw_reviewed"] = None
        other = self.queued_second_verification()
        for _ in range(3):
            self.tick()
        self.assertNotIn(item["id"], api.load(self.path)["pending"])
        self.assertIn("mtw:need-human", api.tags(item))
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIsNotNone(other["assignee_id"])

    def test_invalid_evidence_before_first_consumption_escalates_after_run(self):
        item = self.verification()
        item["metadata"]["mtw_reviewed"] = None
        self.active = [dict(agent_id="verify", status="running")]
        self.report("passed")
        self.assertEqual(item["assignee_id"], "verify")
        self.active = []
        self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.target_tip.assert_not_called()

    def test_reopened_success_does_not_keep_a_verification_slot(self):
        item = self.verification()
        self.report("passed")
        item["status"] = "in_review"
        other = self.queued_second_verification()
        self.tick()
        self.assertIsNotNone(other["assignee_id"])
        self.assertEqual(item["status"], "in_review")
        self.assertEqual(item["assignee_id"], "verify")

    def test_malformed_metadata_after_unknown_completion_is_isolated(self):
        item = self.verification()
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.attention[item["id"]] = dict(
            reason="completion_unknown", ticket=api.meta(item, "ticket"), owner="verify", since=0
        )
        disp.save()
        item["metadata"] = ["invalid"]
        self.items.append(dict(issue("todo", None), id="healthy"))
        other = self.queued_second_verification()
        self.tick()
        self.assertEqual(self.items[1]["assignee_id"], "dev")
        self.assertIsNotNone(other["assignee_id"])

    def test_corrupt_pending_identity_waits_for_runs_and_preserves_remote(self):
        item = self.verification()
        self.target_tip.side_effect = RuntimeError("offline")
        self.report("passed")
        other = self.queued_second_verification()
        item["metadata"]["mtw_ticket"] = None
        before = copy.deepcopy(item)
        self.active = [dict(agent_id="verify", status="running")]
        self.tick()
        self.assertIsNone(other["assignee_id"])
        self.active = []
        self.tick()
        self.tick()
        self.assertEqual(item, before)
        state = api.load(self.path)
        self.assertNotIn(item["id"], state["pending"])
        self.assertEqual(state["attention"][item["id"]]["reason"], "invalid_metadata")
        self.assertIsNotNone(other["assignee_id"])

    def test_claim_conflict_during_pending_handoff_cannot_strand_assignment(self):
        self.add_spare()
        item = self.items[0]
        with patch.object(d.time, "time") as now:
            self.missed_claim(now)
            self.tick()
            self.assertEqual(item["assignee_id"], "spare")

            def late(*args):
                if args[:2] == ("issue", "get") and api.load(self.path)["pending"]:
                    item.update(assignee_id="dev", status="in_progress")
                return self.cli(*args)

            with patch.object(d, "cli", late):
                self.report("review")
            self.tick()
            self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))

    def test_failed_reservation_read_cannot_release_slot(self):
        item = self.verification()
        other = self.queued_second_verification()

        def unavailable(*args):
            if args[:3] == ("issue", "get", item["id"]):
                raise RuntimeError("HTTP 404: route unavailable")
            return self.cli(*args)

        with (
            patch.object(d, "cli", unavailable),
            patch.object(d, "issues", return_value=[copy.deepcopy(other)]),
        ):
            self.tick()
        self.assertIsNone(other["assignee_id"])
        self.assertIn(item["id"], api.load(self.path)["verifications"])

    def test_changed_stage_during_completion_requires_manual_review(self):
        item = self.verification()

        def relabel(*args):
            item["labels"].append({"name": "mtw:verify:stage-2"})
            return MERGED

        self.target_tip.side_effect = relabel
        self.report("passed")
        self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.assertNotIn("done", [arg for call in self.calls for arg in call])

    def test_gateway_404_does_not_delete_pending_completion(self):
        item = self.verification()
        self.target_tip.side_effect = RuntimeError("offline")
        self.report("passed")
        self.target_tip.side_effect = None

        def proxy(*args):
            if args[:2] == ("issue", "get"):
                raise RuntimeError("HTTP 404: route unavailable")
            return self.cli(*args)

        with patch.object(d, "cli", proxy):
            self.tick()
        self.assertIn(item["id"], api.load(self.path)["pending"])
        self.tick()
        self.assertEqual(item["status"], "done")

    def test_health_summary_includes_blocker_and_wait_age(self):
        with patch.object(d.time, "time", return_value=100) as now:
            item = self.verification()
            self.target_tip.side_effect = RuntimeError("offline")
            self.report("passed")
            item.update(status="blocked", blocked_count=1)
            now.return_value = 4000
            with patch("sys.stdout", new_callable=io.StringIO) as out:
                self.tick()
        summary = next(
            json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")
        )
        self.assertEqual(summary["queue"]["blocked"], 1)
        self.assertEqual(summary["health"]["pending"][item["id"]]["wait_seconds"], 3900)
        self.assertEqual(summary["health"]["pending"][item["id"]]["reason"], "blocked")

    def test_health_reports_unknown_assignment_and_old_ticket_without_payloads(self):
        item = self.items[0]
        with (
            patch.object(d.time, "time") as now,
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            old = self.missed_claim(now)
            item.update(status="in_progress", assignee_id="dev", blocked_count=1)
            now.return_value = 3100
            self.tick()
        reports = [
            json.loads(line)["health"]
            for line in out.getvalue().splitlines()
            if line.startswith("{")
        ]
        self.assertEqual(reports[0]["uncertain"][item["id"]]["misses"], 1)
        self.assertEqual(reports[-1]["unconsumed_seconds"][item["id"]], 3000)
        self.assertIn(item["id"], reports[-1]["blocked"])
        self.assertNotIn(old, json.dumps(reports))

    def test_health_records_target_lookup_failure(self):
        item = self.verification()
        self.target_tip.side_effect = RuntimeError("network unavailable")
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            self.report("passed")
        summary = next(
            json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")
        )
        self.assertEqual(summary["health"]["pending"][item["id"]]["reason"], "target_unavailable")

    def test_malformed_or_inconsistent_success_records_never_close(self):
        item = self.verification()
        ticket = api.meta(item, "ticket")
        item["metadata"]["mtw_result"] = ticket + ":passed"
        self.assertEqual(d.outcome(item, "verify", [], 100), "passed")
        for field, value in (
            ("verified", ticket + ":"),
            ("verified", ticket + f":42:{MERGED}:{MERGED}:{TREE}:extra"),
            ("verified", ticket + f":42:{MERGED}:{TIP}:{TREE}:1:{HEAD}"),
            ("verified", ticket + f":42:{MERGED}:{MERGED}:tree:1:{HEAD}"),
            ("verified", ticket + f":42:{MERGED}:{MERGED}:{OTHER}:1:{HEAD}"),
            ("verified", ticket + f":42:{MERGED}:{MERGED}:{TREE}:1:{OTHER}"),
            ("verified", f"old:42:{MERGED}:{MERGED}:{TREE}:1:{HEAD}"),
            ("tested", f"42:{BASE}:{OTHER}:{TREE}"),
            ("tested", f"42:{OTHER}:{HEAD}:{TREE}"),
            ("merged", f"42:{OTHER}"),
            ("merged", f"43:{MERGED}"),
            ("reviewed", f":42:{BASE}:{HEAD}"),
            ("review_input", ""),
            ("remote", "fix/issue-elsewhere"),
            ("pr", "43"),
        ):
            with self.subTest(field=field, value=value):
                changed = copy.deepcopy(item)
                changed["metadata"]["mtw_" + field] = value
                self.assertEqual(d.outcome(changed, "verify", [], 100), "human")
        item["metadata"]["mtw_pr"] = "43"
        self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.target_tip.assert_not_called()

    def test_changed_proof_while_settling_escalates_instead_of_closing(self):
        item = self.verification()

        def change_pr(*args):
            item["metadata"]["mtw_pr"] = "43"
            return MERGED

        self.target_tip.side_effect = change_pr
        self.report("passed")
        self.assertEqual(item["status"], "in_review")
        self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.assertFalse(any("done" in call for call in self.calls))

    def test_legacy_success_plan_without_snapshot_requires_manual_review(self):
        item = self.verification()
        ticket = api.meta(item, "ticket")
        item["metadata"]["mtw_result"] = ticket + ":passed"
        plan = d.transition(item, "verify", "passed")
        del plan["role"], plan["evidence"]
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.pending[item["id"]] = plan
        disp.seen_runs.pop(ticket)
        disp.save()
        self.tick()
        self.tick()
        self.assertEqual(item["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(item))
        self.assertFalse(any("done" in call for call in self.calls))
        self.target_tip.assert_not_called()

    def test_conflicting_stages_cannot_bypass_tree_check(self):
        item = self.verification()
        item["metadata"]["mtw_tested"] = f"42:{BASE}:{HEAD}:{OTHER}"
        item["labels"].append({"name": "mtw:verify:stage-2"})
        self.report("passed")
        self.assertEqual(item["assignee_id"], "lead")
        self.assertNotEqual(item["status"], "done")

    def test_relabelled_stage_one_cannot_skip_tested_tree(self):
        item = self.verification()
        del item["metadata"]["mtw_tested"]
        item["labels"].remove({"name": "mtw:verify:stage-1"})
        item["labels"].append({"name": "mtw:verify:stage-2"})
        self.report("passed")
        self.assertIn("mtw:need-human", api.tags(item))
        self.target_tip.assert_not_called()

    def test_recovery_requires_evidence_of_each_tested_revision(self):
        item = self.verification()
        item["labels"].remove({"name": "mtw:verify:stage-1"})
        item["labels"].append({"name": "mtw:verify:stage-2"})
        ticket = api.meta(item, "ticket")
        item["metadata"]["mtw_result"] = ticket + ":passed"
        verify(item, tip=TIP)
        self.assertEqual(d.outcome(item, "verify", [], 200), "passed")
        for suffix in ("", ":2:" + MERGED, ":2:" + TIP, f":2:{MERGED},{OTHER}", f":1:{HEAD}"):
            item["metadata"]["mtw_verified"] = f"{ticket}:42:{MERGED}:{TIP}:{TREE}" + suffix
            self.assertEqual(d.outcome(item, "verify", [], 200), "human")

    def test_moving_target_requeues_stage_two_without_charging_an_attempt(self):
        item = self.verification()
        self.target_tip.return_value = TIP
        self.report("passed")
        self.assertEqual(item["status"], "in_review")
        self.tick()
        self.assertIsNone(item["assignee_id"])
        self.assertIn("mtw:verify:stage-2", api.tags(item))
        self.assertEqual(d.attempts(item), 0)
        self.tick()
        self.assertEqual(item["assignee_id"], "verify")
        verify(item, tip=TIP)
        del item["metadata"]["mtw_tested"]  # Recovery does not require a previous stage-1 run.
        self.report("passed")
        self.assertEqual(item["status"], "done")

    def test_new_blocker_holds_result_until_released(self):
        item = self.verification()
        item["blocked_count"] = 1
        self.report("passed")
        self.assertEqual(item["status"], "in_review")
        self.assertNotEqual(api.meta(item, "consumed"), api.meta(item, "ticket"))
        self.assertIn(api.meta(item, "ticket"), api.load(self.path)["seen_runs"])
        self.target_tip.assert_not_called()
        item["blocked_count"] = 0
        self.tick()
        self.assertEqual(item["status"], "done")

    def test_blocker_added_after_consumption_holds_pending_action(self):
        item = self.verification()

        def block(*args):
            item["blocked_count"] = 1
            return MERGED

        self.target_tip.side_effect = block
        self.report("passed")
        item["status"] = "blocked"
        self.tick()
        self.assertIn(item["id"], api.load(self.path)["pending"])
        item["status"] = "in_review"
        self.tick()
        self.assertEqual(item["status"], "in_review")
        self.assertIn(item["id"], api.load(self.path)["pending"])
        self.target_tip.side_effect = None
        item["blocked_count"] = 0
        self.tick()
        self.assertEqual(item["status"], "done")

    def test_truncated_approval_and_mismatched_review_input_escalate(self):
        self.tick()
        self.report("review")
        self.tick()
        item = self.items[0]
        approve(item, api.meta(item, "ticket"))
        item["metadata"]["mtw_reviewed"] = api.meta(item, "ticket") + ":"
        self.report("approved")
        self.assertEqual(item["assignee_id"], "lead")
        self.assertNotIn("mtw:verify:stage-1", api.tags(item))

    def test_unsigned_approval(self):
        self.tick()
        self.report("review")
        self.tick()
        self.report("approved")
        self.assertEqual(self.items[0]["assignee_id"], "lead")

    def test_review_retry_and_quota_preserve_stage(self):
        self.tick()
        self.report("review")
        self.tick()
        item = self.items[0]
        for result in ("retry", "quota"):
            plan = d.transition(item, "review", result)
            self.assertEqual(plan["status"], "in_review")
            self.assertIn("mtw:review:pending", plan["add"])
            self.assertNotIn("mtw:verify:stage-1", plan["add"])
        self.cfg["review"].append("spare")
        self.agents.append(dict(id="spare", status="idle", runtime_id="r", max_concurrent_tasks=1))
        self.report("quota")
        self.tick()
        self.assertEqual(item["assignee_id"], "spare")
        self.assertEqual(d.role_of(item), "review")

    def test_missing_review_pool_waits(self):
        del self.cfg["review"]
        self.tick()
        self.report("review")
        self.tick()
        self.assertIsNone(self.items[0]["assignee_id"])

    def test_legacy_unreviewed_pr_enters_review(self):
        self.items = [issue("in_review", None)]
        self.items[0]["labels"].append({"name": "mtw:verify:stage-1"})
        self.tick()
        self.assertEqual(self.items[0]["assignee_id"], "review")

        self.approve()
        self.assertEqual(self.items[0]["assignee_id"], "verify")
        verify(self.items[0])
        self.report("passed")
        self.assertEqual(self.items[0]["status"], "done")

    def test_legacy_ticket_already_approved(self):
        item = issue("in_review", "review")
        item["metadata"] = dict(
            mtw_ticket="100.nonce.review",
            mtw_result="100.nonce.review:approved",
        )
        approve(item, "100.nonce.review")
        self.items = [item]
        self.tick()
        self.tick()
        self.assertEqual(item["assignee_id"], "verify")

    def test_bad_metadata_does_not_block_healthy_issue(self):
        self.items = [issue(), dict(issue("todo", None), id="other")]
        self.items[0]["metadata"]["mtw_ticket"] = 123
        self.items.append(dict(issue("in_review", None), id="bad", metadata=["broken"]))
        self.cfg["dev"].append("spare")
        self.agents.append(dict(id="spare", status="idle", runtime_id="r", max_concurrent_tasks=1))
        self.tick()
        self.assertEqual(self.items[1]["assignee_id"], "spare")
        self.assertEqual(self.items[0]["assignee_id"], "dev")
        self.assertIsNone(self.items[2]["assignee_id"])

    def test_third_failure_and_restart(self):
        self.items = [issue("todo", None, 2)]
        self.tick()
        self.report("fail")
        self.tick()
        self.assertEqual(d.attempts(self.items[0]), 3)
        self.assertEqual(self.items[0]["assignee_id"], "lead")
        self.assertIn("mtw:need-human", api.tags(self.items[0]))

    def test_failed_run_releases_without_self_report(self):
        self.items = [issue()]
        self.history = [
            dict(
                agent_id="dev",
                status="failed",
                created_at=self.items[0]["created_at"].replace("00:00:00", "00:02:00"),
                error="429",
            )
        ]
        self.tick()
        self.assertIsNone(self.items[0]["assignee_id"])
        self.assertIn("dev", api.load(self.path)["cooldown"])

    def test_preview_does_not_mutate(self):
        before = copy.deepcopy(self.items)
        d.Dispatcher(self.cfg, self.path, False).tick()
        self.assertEqual(self.items, before)
        self.assertFalse(self.path.exists())

    def test_no_reclaim(self):
        self.items = [issue(owner="lead"), dict(issue(), id="other")]
        self.items[1]["labels"].append({"name": "mtw:need-human"})
        self.tick()
        self.assertFalse(any(call[0] == "issue" for call in self.calls))

    def test_cancel_wait(self):
        self.items = [issue()]
        self.active = [
            dict(agent_id="dev", id="run", created_at=self.items[0]["created_at"], status="running")
        ]
        self.tick()
        self.assertNotIn("cancel-task", [x[1] for x in self.calls])
        self.active[0]["status"] = "queued"
        self.tick()
        self.assertIn("cancel-task", [x[1] for x in self.calls])
        self.assertEqual(self.items[0]["assignee_id"], "dev")

    def test_replay(self):
        self.items = [issue(count=1)]
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.pending[self.items[0]["id"]] = d.transition(self.items[0], "dev", "fail")
        disp.save()
        self.items[0]["labels"].append({"name": "mtw:attempt:2"})
        self.tick()
        self.assertEqual(d.attempts(self.items[0]), 2)
        self.assertNotIn("mtw:attempt:1", api.tags(self.items[0]))

    def test_cooldown_merge_and_retry_reset(self):
        item = issue()
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.catalog = {x: x for x in provision.LABELS}
        self.items = [copy.deepcopy(item)]
        disp.finish(self.items[0], "dev", "quota")
        quota_until = disp.cooldown["dev"]["quota"]
        self.items = [copy.deepcopy(item)]
        disp.finish(self.items[0], "dev", "retry")
        self.assertEqual(disp.cooldown["dev"]["quota"], quota_until)
        self.assertIn("retry", disp.cooldown["dev"])
        self.items = [copy.deepcopy(item)]
        disp.finish(self.items[0], "dev", "retry")
        self.items = [copy.deepcopy(item)]
        disp.finish(self.items[0], "dev", "retry")
        self.assertEqual(self.items[0]["assignee_id"], "lead")
        self.assertNotIn(item["id"], disp.state["retries"])

    def test_error_isolation_and_404_pending_drop(self):
        self.items = [issue("todo", None), dict(issue("todo", None), id="second")]
        self.cfg["dev"].append("dev2")
        self.agents.append(dict(id="dev2", status="idle", runtime_id="r", max_concurrent_tasks=1))
        disp = d.Dispatcher(self.cfg, self.path, True)
        disp.pending["deleted-issue"] = d.transition(issue(), "dev", "fail")
        disp.save()
        base_cli = self.cli

        def flaky(*args):
            if args[:3] == ("issue", "get", "deleted-issue"):
                raise RuntimeError("HTTP 404: issue deleted-issue not found")
            if args[:3] == ("issue", "update", self.items[0]["id"]):
                raise RuntimeError("permission denied")
            return base_cli(*args)

        with patch.object(d, "cli", flaky):
            self.tick()
        self.assertNotIn("deleted-issue", api.load(self.path)["pending"])
        self.assertEqual(self.items[1]["assignee_id"], "dev2")

    def test_preview_does_not_create_lock_file(self):
        cfg_file = self.path.parent / "team.json"
        cfg_file.write_text(
            '{"project": "00000000-0000-0000-0000-000000000099", "qa": ["qa"], "dev": ["dev"], "review": ["review"], "verify": ["verify"], "tech_lead": "lead"}',
            encoding="utf-8",
        )
        with (
            patch.object(sys, "argv", ["dispatcher.py", str(cfg_file)]),
            patch.object(d.Dispatcher, "tick"),
        ):
            d.main()
        self.assertFalse(
            (self.path.parent / "dispatch-00000000-0000-0000-0000-000000000099.lock").exists()
        )


if __name__ == "__main__":
    unittest.main()
