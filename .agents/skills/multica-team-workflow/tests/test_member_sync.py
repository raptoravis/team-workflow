"""Member package and cross-node refresh contracts. All service operations are offline."""

import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
import execution_environment as execution
import instructions
import member_bootstrap as boot
import member_sync as sync
import native_contract
import node_refresh
import project_rsi_cases as cases
import runtime_bundle
import setup_workflow as setup


def config():
    return dict(
        workspace="ws",
        project="p",
        repository="github.com/raptoravis/dokiworlds",
        branch="dev",
        owner="admin",
        tech_lead="lead",
        workflow_version=setup.WORKFLOW_VERSION,
    )


def agent_for(state, role="qa", version="a" * 24):
    agent = dict(
        id=role,
        name="mtw:" + role,
        owner_id="member",
        runtime_id="mac",
        workspace_id="ws",
        status="working",
        max_concurrent_tasks=4,
        model="fixed",
        permission_mode="private",
    )
    base = "/Users/test/Project With Spaces"
    policy = dict(
        version=1, root=base + "/work", common_dir=base + "/repo/.git", scope=native_contract.scope_digest(state)
    )
    scope = setup.scope_marker(state, agent["name"], role)
    grant = setup.verify_git_instructions(None) if role == "verify" else ""
    agent["instructions"] = (
        "【凭据保护】\n"
        '【工作区受管技能 mtw-old】python3.13 -I -B "$CODEX_HOME/skills/mtw-old/prepare.py" '
        f'"{base}/cache" {version}。MTW_WORKER_READY {version}\n'
        f"节点 xxx，只读引导目录 {base}/wt，人工负责人 xxx\n"
        f'python3.13 "{base}/cache/releases/{version}/scripts/example.py" --repo-dir "{base}/repo"\n'
        f"{grant}\n\nMTW_ISSUE_WORKSPACE {json.dumps(policy)}\nMTW_NATIVE_CONCURRENCY 4\n{scope}\n"
    )
    return agent


class MemberPackage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.files = {
            "scripts/example.py": b"x = 1\r\ny = 2\n",
            "templates/qa.tmpl": "中文\n".encode(),
            "avatars/qa.png": b"\x89PNG",
            "scripts/member_bootstrap.py": b"# fixture",
        }
        self.version = runtime_bundle._version(self.files)
        _, self.payload = sync.package(config(), "d" * 64, "b" * 40, self.files)
        for path, body in self.payload.items():
            (self.root / path).write_bytes(body)
        self.manifest = boot.load(self.root / "runtime.json")

    def test_cleanup_summary_is_optional_numeric_only_and_separate_from_ready(self):
        path = self.root / "dispatch-recovery.json"
        with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
            for value in ("{", "[]", '{"removed":"secret","queue":true}', "x" * 4097):
                path.write_text(value)
                boot.report_cleanup(self.root)
            self.assertEqual(err.getvalue(), "")
            path.write_text(json.dumps(dict(removed=2, worktrees=9, delta_bytes=-123, private="hidden",
                                            last=dict(dirty=1, ignored="file", unknown=1))))
            boot.report_cleanup(self.root)
        self.assertFalse(out.getvalue())
        prefix, data = err.getvalue().split(" ", 1)
        self.assertEqual(prefix, "MTW_LOCAL_CLEANUP")
        summary = json.loads(data)
        self.assertGreaterEqual(summary.pop("age_s"), 0)
        self.assertEqual(summary, dict(removed=2, worktrees=9, delta_bytes=-123, last_dirty=1))

    def test_byte_exact_including_mixed_newlines_and_existing_avatar(self):
        files = boot.unpack(self.root, self.manifest, self.version)
        old = "e" * 24
        name = "avatars/qa.png"
        cached = self.root / "releases" / old / name
        cached.parent.mkdir(parents=True)
        cached.write_bytes(self.files[name])
        with patch.object(boot, "urlopen", side_effect=AssertionError("unnecessary download")):
            files[name] = boot.asset(
                self.root, [old], self.manifest["commit"], name, self.manifest["assets"][name]
            )
        self.assertEqual(files, self.files)
        self.assertEqual(runtime_bundle._version(files), self.version)

    def test_tampered_chunk_version_and_avatar_fail_closed(self):
        with self.assertRaises(ValueError):
            boot.unpack(self.root, self.manifest, "0" * 24)
        bad = copy.deepcopy(self.manifest)
        bad["assets"]["avatars/qa.png"]["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            boot.unpack(self.root, bad, self.version)
        (self.root / "source-0.json").write_bytes(b"{}")
        with self.assertRaises(ValueError):
            boot.unpack(self.root, self.manifest, self.version)

    def test_damaged_avatar_and_redirect_are_rejected(self):
        url = (
            "https://raw.githubusercontent.com/raptoravis/team-workflow/"
            + "b" * 40
            + "/.agents/skills/multica-team-workflow/avatars/qa.png"
        )
        with patch.object(boot, "urlopen") as get:
            response = get.return_value.__enter__.return_value
            for final, payload in ((url, b"xxxx"), ("https://example.invalid/", self.files["avatars/qa.png"])):
                response.geturl.return_value, response.read.return_value = final, payload
                with self.assertRaises(ValueError):
                    boot.asset(
                        self.root, [], "b" * 40, "avatars/qa.png", self.manifest["assets"]["avatars/qa.png"]
                    )

    def test_install_only_for_exact_registration_and_preserve_previous(self):
        home = self.root / "member"
        old = home / "releases" / ("a" * 24)
        old.mkdir(parents=True)
        (old / "keep").write_bytes(b"in flight")
        data = dict(
            config(),
            owner="member",
            agents=[dict(agent_id="qa", role="QAbot")],
            installation_mode="member",
            set_id="first",
        )
        for name in ("set.json", "local-node-member.json"):
            (home / name).write_text(json.dumps(data), encoding="utf8")
        self.manifest["installation"] = boot.installation("ws", "p", "member", [("qa", "qa")])
        (self.root / "runtime.json").write_bytes(sync.encoded(self.manifest))
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.dict(os.environ, MULTICA_AGENT_ID="other", MULTICA_WORKSPACE_ID="ws"),
            patch.object(boot, "asset", return_value=self.files["avatars/qa.png"]) as asset,
        ):
            with self.assertRaises(ValueError):
                boot.prepare(home, self.version, self.root)
            asset.assert_not_called()
            with (
                patch.dict(os.environ, MULTICA_AGENT_ID="qa"),
                patch.object(runtime_bundle, "runtime_scripts", wraps=runtime_bundle.runtime_scripts) as install,
                patch.object(runtime_bundle, "_VERIFIED_SOURCES", {(self.version, sys.executable)}),
            ):
                boot.prepare(home, self.version, self.root)
                boot.prepare(home, self.version, self.root)
                self.assertEqual(install.call_count, 1)
            self.assertEqual(asset.call_count, 1)
            self.assertEqual((old / "keep").read_bytes(), b"in flight")


class DirectRefresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.state = config()
        self.agent = agent_for(self.state)
        self.row = dict(id="qa", name=self.agent["name"], runtime_id="mac")
        self.state.update(qa=["qa"], embedded=dict(pools=dict(qa=[self.row])))
        self.local = {"agents": []}
        self.installation = boot.installation("ws", "p", "member", [("qa", "qa")])
        self.peer = dict(
            sync.identity(self.state, "qa", self.row, self.agent),
            installation=self.installation,
            initial=sync.digest(self.agent["instructions"]),
        )
        self.binding = dict(
            member_sync={"qa": self.peer}, source=str(self.home), repair_push=True, repair_worktrees=True
        )
        self.skills = {}
        self.attached = {"old"}
        self.writes = []
        self.enterContext(patch.object(sync.api, "cli", self.cli))
        self.enterContext(patch.object(sync, "check_grant"))
        self.control_reader = node_refresh.control
        self.control_check = self.enterContext(patch.object(node_refresh, "control"))
        self.enterContext(patch.object(sync.publication.work, "primary", return_value=self.home))
        self.enterContext(patch.object(sync.publication, "remote_head", return_value="b" * 40))
        self.enterContext(
            patch.object(sync.publication, "read_ci", return_value=dict(status="completed", conclusion="success"))
        )
        self.enterContext(
            patch.object(sync, "published_files", return_value={"scripts/member_bootstrap.py": b"pass"})
        )
        self.enterContext(patch.object(sync, "render_pinned", side_effect=lambda src, *a: sync.render(*a)))

    def cli(self, *args):
        if args[:2] == ("runtime", "list"):
            return [dict(id="mac", owner_id="member", workspace_id="ws", status="online")]
        if args[:3] == ("workspace", "member", "list"):
            return [dict(user_id="member")]
        if args[:2] == ("agent", "get"):
            return copy.deepcopy(self.agent)
        if args[:3] == ("agent", "skills", "list"):
            return [dict(id=i) for i in self.attached]
        if args[:2] == ("skill", "list"):
            return list(self.skills.values())
        if args[:2] == ("skill", "get"):
            return copy.deepcopy(self.skills[args[2]])
        self.writes.append(args[:2])

        def option(key):
            return args[args.index("--" + key) + 1]

        if args[:2] == ("skill", "create"):
            sid = getattr(self, "next_id", "new")
            self.skills[sid] = dict(
                name=option("name"),
                id=sid,
                workspace_id="ws",
                created_by="admin",
                visible_to=[option("visible-to")],
                visibility=option("visibility"),
                revision=1,
                files=[],
                content_hash=boot.digest(Path(option("content-file")).read_bytes()),
            )
        elif args[:3] == ("skill", "files", "upsert"):
            skill = self.skills[args[3]]
            self.assertEqual(int(option("base-revision")), skill["revision"])
            skill["files"].append(
                dict(path=option("path"), content_hash=boot.digest(Path(option("content-file")).read_bytes()))
            )
            skill["revision"] += 1
        elif args[:3] == ("agent", "skills", "add"):
            self.attached.add(option("skill-ids"))
        elif args[:3] == ("agent", "skills", "remove"):
            self.attached.difference_update(option("skill-ids").split(","))
            raise RuntimeError("reply lost")
        elif args[:2] == ("agent", "tasks"):
            return getattr(self, "runs", [])
        elif args[:2] == ("agent", "update"):
            self.assertEqual(args[2:4], ("qa", "--instructions-file"))
            self.agent["instructions"] = Path(args[4]).read_text(encoding="utf8")
            raise RuntimeError("reply lost")
        else:
            self.fail(args[:3])

    def refresh(self, apply=True):
        return sync.sync(
            self.home,
            self.state,
            self.local,
            {"qa"},
            self.home,
            "c" * 24,
            self.binding,
            apply=apply,
            authorize=Mock(),
            commit="b" * 40,
        )

    @with_handbook
    def test_busy_worker_refreshes_without_polling_and_retry_is_idempotent(self):
        member_environment = dict(version=1, os="macos", python="3.13.7", tools=["git", "node"])
        self.state["execution_environment"] = dict(version=1, os="windows", python="3.15.2", tools=["git"])
        self.agent["instructions"] += execution.environment_marker(member_environment) + "\n"
        self.agent.update(custom_env_key_count=2, invocation_targets=["private-target"],
                          disabled_runtime_skills=["disabled"], service_tier="standard")
        self.peer["initial"] = sync.digest(self.agent["instructions"])
        before = copy.deepcopy(self.agent)
        self.refresh(False)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.refresh(), {"qa": "c" * 24})
        self.assertEqual(self.attached, {"old", "new"})
        text = self.agent["instructions"]
        self.assertEqual(self.agent, dict(before, instructions=text))
        self.assertEqual(execution.read_capabilities(text), member_environment)
        self.assertIn("MTW_NATIVE_QA_ACCOUNT_PROFILE 1", text)
        self.assertIn('--doki-repo "/Users/test/Project With Spaces/repo"', text)
        self.assertNotIn("--case account-profile", text)
        scope = native_contract.scope_digest(self.state)
        item = dict(creator_type="agent", metadata=dict(mtw_native_scope=scope),
                    description=f"MTW_QA_SESSION {scope} test\n"
                                'MTW_QA_PATH {"id":"account-profile","profile":"gameplay","requires":[]}\n'
                                '- 功能 ID：`account-settings-privacy`')
        base = PurePosixPath("/Users/test/Project With Spaces")
        guide = instructions.doki_qa_guide(
            item, dict(role="qa", qa_paths=1), scope, base / "repo",
            base / "cache" / "releases" / ("c" * 24) / "scripts", python="python3.13",
        )
        self.assertIn("--case account-profile --expected-sha DEPLOYED_SHA", guide)
        self.assertIn(
            'python3.13 "/Users/test/Project With Spaces/cache/releases/' + "c" * 24 + '/scripts/isolated_qa.py"',
            guide,
        )
        self.assertIn("file:///Users/test/Project%20With%20Spaces/", text)
        self.assertNotIn("a" * 24, text)
        self.writes.clear()
        self.refresh()
        self.assertEqual(self.writes, [])
        self.skills["new"]["files"][0]["content_hash"] = "bad"
        with self.assertRaises(ValueError):
            self.refresh()
        self.assertEqual(self.writes, [])

    def publish_next(self, version, sid, apply=True):
        self.next_id = sid
        with patch.object(runtime_bundle, "_version", return_value=version):
            return sync.sync(self.home, self.state, self.local, {"qa"}, self.home, version, self.binding,
                             apply=apply, authorize=Mock(), commit="b" * 40)

    def test_idle_refresh_removes_only_verified_predecessors_after_busy_handoffs(self):
        self.publish_next("a" * 24, "first")
        self.publish_next("b" * 24, "second")
        self.publish_next("c" * 24, "third")
        self.assertEqual(self.attached, {"old", "first", "second", "third"})
        self.agent["status"] = "idle"
        self.runs = [dict(agent_id="qa", status="dispatched")]
        self.publish_next("c" * 24, "third")
        self.assertEqual(len(self.attached), 4)
        self.runs.clear()
        self.writes.clear()
        self.publish_next("c" * 24, "third", apply=False)
        self.assertFalse(self.writes)
        self.publish_next("c" * 24, "third")
        self.assertEqual(self.attached, {"old", "third"})
        self.assertEqual(set(self.skills), {"first", "second", "third"})
        self.assertEqual(self.writes.count(("agent", "skills")), 1)
        self.writes.clear()
        self.publish_next("c" * 24, "third")
        self.assertFalse(self.writes)

    def test_member_cleanup_keeps_changed_bundles_and_restored_release(self):
        self.publish_next("a" * 24, "first")
        self.publish_next("b" * 24, "second")
        self.agent["status"] = "idle"
        for change in (dict(created_by="other"), dict(visible_to=["other"]), dict(content_hash="edited")):
            with patch.dict(self.skills["first"], change), self.assertRaises(ValueError):
                self.publish_next("b" * 24, "second")
            self.assertEqual(self.attached, {"old", "first", "second"})
        self.publish_next("a" * 24, "first")
        self.assertEqual(self.attached, {"old", "first"})

    def test_migration_requires_the_same_installation_and_exact_previous_bundle(self):
        self.publish_next("a" * 24, "first")
        receipt, = (self.home / "member-sync").glob("*.json")
        previous = json.loads(receipt.read_text(encoding="utf8"))
        old_hash = previous.pop("bundle_hash")
        receipt.write_text(json.dumps(previous), encoding="utf8")
        new = dict(previous, skill="second")
        self.assertEqual(sync._superseded(self.home, self.state, previous, new), {})
        (self.home / "releases" / previous["release"]).mkdir(parents=True)
        with patch.object(runtime_bundle, "_release_files", return_value={"scripts/member_bootstrap.py": b"pass"}):
            self.assertEqual(sync._superseded(self.home, self.state, previous, new), {})
            with patch.object(runtime_bundle, "_version", return_value=previous["release"]):
                pending = sync._superseded(self.home, self.state, previous, new)
                self.assertEqual(pending["first"]["bundle_hash"], old_hash)
                for changed in (dict(scope="different"), dict(binding={"owner": "other"})):
                    self.assertEqual(sync._superseded(self.home, self.state, dict(previous, **changed), new), {})

    def test_checkpointed_force_can_publish_member_during_live_merge(self):
        self.state["control_issue"] = "control"
        self.state["embedded"]["dispatcher_agent"] = "dispatch"
        scope = native_contract.scope_digest(self.state)
        slot = json.dumps(dict(issue="delivery", ticket="verify-ticket", pr=9, verify="verify"))
        control = dict(id="control", project_id="p", workspace_id="ws", status="cancelled",
            creator_type="member", creator_id="admin", assignee_id=None,
            description=native_contract.control_description(scope),
            metadata={"mtw_native_scope": scope, "mtw_dispatcher_id": "dispatch",
                      native_contract.MERGE_SLOT_KEY: slot})
        self.control_check.side_effect = self.control_reader
        before = copy.deepcopy(self.agent)

        def remote(*args):
            if args[:2] == ("issue", "get"):
                self.assertEqual(args[2], "control")
                return copy.deepcopy(control)
            return self.cli(*args)

        with patch.object(sync.api, "cli", remote):
            with self.assertRaisesRegex(ValueError, "CONTROL changed"):
                self.refresh()
            self.assertEqual(self.agent, before)
            with patch.object(sync, "active_checkpoint", return_value=object()):
                self.assertEqual(self.refresh(), {"qa": "c" * 24})
        self.assertEqual(sync.worker_release(self.agent), "c" * 24)
        self.assertEqual(self.agent["status"], before["status"])
        self.assertEqual(control["metadata"][native_contract.MERGE_SLOT_KEY], slot)

    def test_unapproved_members_drift_and_red_ci_do_not_publish(self):
        with patch.dict(self.binding, member_sync={}):
            self.assertEqual(self.refresh(), {})
        for diff in [
            dict(runtime_id="another"),
            dict(owner_id="other"),
            dict(archived_at="now"),
            dict(instructions=self.agent["instructions"] + "\\nmanual edit"),
        ]:
            with patch.dict(self.agent, diff), self.assertRaises(ValueError):
                self.refresh()
        with (
            patch.object(
                sync.publication, "read_ci", return_value={"status": "completed", "conclusion": "failure"}
            ),
            self.assertRaises(ValueError),
        ):
            self.refresh()
        self.assertEqual(self.writes, [])

    def test_member_render_preserves_only_its_environment_across_roles(self):
        administrator = dict(version=1, os="windows", python="3.15.2", tools=["git"])
        self.state["execution_environment"] = administrator
        environments = [
            {},
            dict(version=1, os="macos", python="3.13.7", tools=["git"]),
            dict(version=1, os="linux", python="3.12.9", tools=["git", "uv"]),
            administrator,
        ]
        original_state = copy.deepcopy(self.state)
        with patch.object(setup, "local_capabilities", side_effect=AssertionError("administrator probe")):
            for role in setup.ROLES:
                for environment in environments:
                    with self.subTest(role=role, environment=environment):
                        agent = agent_for(self.state, role)
                        if environment:
                            agent["instructions"] += execution.environment_marker(environment) + "\n"
                        original_agent = copy.deepcopy(agent)
                        text = sync.render(self.state, role, agent, "b" * 24, "mtw-new")
                        self.assertEqual(execution.read_capabilities(text), environment)
                        self.assertEqual(node_refresh.grants(text), node_refresh.grants(agent["instructions"]))
                        self.assertEqual(sync.launch(text)["skill"], "mtw-new")
                        self.assertEqual(sync.worker_release(dict(instructions=text)), "b" * 24)
                        self.assertEqual(agent, original_agent)
        self.assertEqual(self.state, original_state)

    def test_member_render_rejects_malformed_or_duplicate_environment(self):
        marker = execution.environment_marker(dict(version=1, os="macos", python="3.13.7", tools=["git"]))
        for suffix in (execution.CAPABILITIES_MARKER + "{", marker + "\n" + marker):
            with self.subTest(marker=suffix), self.assertRaises(ValueError):
                sync.render(self.state, "qa", dict(self.agent, instructions=self.agent["instructions"] + suffix),
                            "b" * 24, "mtw-new")
        self.assertFalse(self.writes)

    def test_pinned_renderer_cannot_invent_replace_or_drop_member_environment(self):
        windows = dict(version=1, os="windows", python="3.15.2", tools=["git"])
        macos = dict(version=1, os="macos", python="3.13.7", tools=["git"])
        initial = self.agent["instructions"]
        for recorded, forged in (({}, windows), (macos, windows), (macos, {})):
            with self.subTest(recorded=recorded, forged=forged):
                self.agent["instructions"] = initial
                if recorded:
                    self.agent["instructions"] += execution.environment_marker(recorded) + "\n"
                self.peer["initial"] = sync.digest(self.agent["instructions"])

                def render_untrusted(source, *args):
                    text = sync.render(*args)
                    text = "\n".join(line for line in text.splitlines()
                                     if not line.startswith(execution.CAPABILITIES_MARKER)) + "\n"
                    return text + (execution.environment_marker(forged) + "\n" if forged else "")

                with patch.object(sync, "render_pinned", side_effect=render_untrusted):
                    with self.assertRaisesRegex(ValueError, "成员运行指令与授权不符"):
                        self.refresh()
                self.assertFalse(self.writes)
                self.assertFalse((self.home / "member-sync").exists())

    def test_verify_retains_local_workspace_and_original_git_grants(self):
        agent = agent_for(self.state, "verify")
        text = sync.render(self.state, "verify", agent, "b" * 24, "mtw-new")
        self.assertEqual(node_refresh.grants(text), node_refresh.grants(agent["instructions"]))
        self.assertIn("MTW_VERIFY_DELIVERY deny", text)
        self.assertIn("MTW_VERIFY_MERGE deny", text)
        self.assertIn("/Users/test/Project With Spaces/work", text)
        self.assertEqual(sync.worker_release(dict(instructions=text)), "b" * 24)

    def test_enrollment_requires_member_private_skill_and_installed_roster(self):
        source = dict(
            id="old",
            name="mtw-old",
            workspace_id="ws",
            created_by="admin",
            visibility="members",
            visible_to=["member"],
            files=[dict(path="prepare.py", content='INSTALLATION = "' + self.installation + '"')],
        )

        def service(*args):
            if args[:3] == ("agent", "skills", "list"):
                return [source]
            if args[:2] == ("skill", "get"):
                return source
            return self.cli(*args)

        self.assertEqual(sync.enroll(self.state, self.local, service), self.binding["member_sync"])
        with patch.dict(source, visibility="workspace"), self.assertRaises(ValueError):
            sync.enroll(self.state, self.local, service)
        with (
            patch.dict(source, files=[dict(path="runtime.json", content='{"installation":"unbound"}')]),
            self.assertRaises(ValueError),
        ):
            sync.enroll(self.state, self.local, service)
        self.assertFalse(self.writes)

    def test_offline_node_and_scope_change_are_not_marked_deployed(self):
        def offline(*args):
            if args[:2] == ("runtime", "list"):
                return [dict(id="mac", owner_id="member", workspace_id="ws", status="offline")]
            return self.cli(*args)

        with patch.object(sync.api, "cli", offline), self.assertRaisesRegex(ValueError, "离线"):
            self.refresh()
        with (
            patch.dict(self.binding["member_sync"], new={"role": "dev"}),
            self.assertRaisesRegex(ValueError, "名单"),
        ):
            self.refresh()
        with (
            patch.object(sync, "check_grant", side_effect=ValueError("revoked")),
            self.assertRaisesRegex(ValueError, "revoked"),
        ):
            self.refresh()
        self.assertFalse(self.writes)
        self.assertFalse((self.home / "member-sync").exists())

    def test_failure_between_activation_and_readback_retries_without_second_update(self):
        with patch.object(sync, "save", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.refresh()
        self.assertEqual(sync.worker_release(self.agent), "c" * 24)
        self.writes.clear()
        self.assertEqual(self.refresh(), {"qa": "c" * 24})
        self.assertFalse(self.writes)
        (receipt,) = (self.home / "member-sync").glob("*.json")
        self.assertEqual(json.loads(receipt.read_text(encoding="utf8"))["release"], "c" * 24)

    def test_manual_sync_only_selects_requested_roles(self):
        self.assertEqual(
            sync.sync(
                self.home,
                self.state,
                self.local,
                {"review"},
                self.home,
                "c" * 24,
                self.binding,
                apply=True,
                authorize=Mock(),
            ),
            {},
        )
        self.assertFalse(self.writes)

    def test_cached_local_deployment_cannot_skip_pending_member_verification(self):
        from types import SimpleNamespace

        case_root = self.home / "case"
        candidate = case_root / "candidate"
        rel = "scripts/native_dispatch.py"
        (candidate / "scripts").mkdir(parents=True)
        (candidate / rel).write_bytes(b"x=2")
        files = runtime_bundle._files(candidate)
        release = runtime_bundle._version(files)
        published = self.home / "releases" / release
        (published / "scripts").mkdir(parents=True)
        (published / rel).write_bytes(files[rel])
        (published / ".mtw-release").write_text(release, encoding="ascii")
        receipt = case_root / "patch-receipt.json"
        receipt.write_text(
            json.dumps(
                dict(
                    files=cases.patch_hashes(files),
                    git_commit="b" * 40,
                    status="deployed",
                    release=release,
                    verified_release=release,
                )
            ),
            encoding="utf8",
        )
        binding = dict(self.binding, source=str(candidate))
        state = dict(self.state, agents=[], repo_dir=str(self.home))
        journal = dict(cases={"case": dict(push_contents={rel: boot.digest(files[rel])})})

        def deploy():
            return cases.deploy_patch(
                self.home, state, binding, case_root, self.cli, Mock(), verified_release=release
            )

        with (
            patch.object(cases, "journal", return_value=journal),
            patch.object(cases.repair_push, "before_deploy") as before_deploy,
            patch.object(node_refresh, "installation", return_value=(state, self.local)),
            patch.object(
                node_refresh.native, "native_agents", return_value=[dict(agent_id="local", role="QAbot")]
            ),
            patch.object(node_refresh, "plan_changes", return_value=[]),
            patch.object(
                cases.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout='{"local":"body"}')
            ),
            patch.object(sync, "sync", return_value={}) as push,
        ):
            with self.assertRaisesRegex(ValueError, "回执不完整"):
                deploy()
            self.assertNotIn("members", json.loads(receipt.read_text(encoding="utf8")))
            push.return_value = {"qa": release}
            self.assertEqual(deploy(), "deployed")
            self.assertEqual(json.loads(receipt.read_text(encoding="utf8"))["members"], {"qa": release})
            self.assertEqual(push.call_args.args[4], published)
            self.assertTrue(before_deploy.called)


if __name__ == "__main__":
    unittest.main()
