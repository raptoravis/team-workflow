"""Cases must be scoped, bounded, idempotent, and independently verified."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import project_rsi_cases as cases
import project_rsi_worker as worker
from native_contract import scope_digest
from test_project_rsi import ProjectRSI


class CaseContracts(unittest.TestCase):
    def test_drain_limits_old_reports_revisions_focus_and_new_analysis_to_batch(self):
        from project_rsi import WORK_WINDOW_KEY
        state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl")
        self.item["metadata"]["mtw_native_scope"] = scope_digest(state)
        late = dict(self.item, id="late", identifier="P-2")
        source = self.root / "source"
        source.mkdir()
        binding = dict(source=str(source), engineer=dict(rule="repair"))
        data = dict(scope=scope_digest(state), focus=dict(issue="late", until=self.now.timestamp()+600),
                    cases={"a"*32: dict(issue="late", at=1, status="needs_revision", packet={}),
                           "b"*32: dict(issue="late", at=2, status="waiting", packet={}, report=dict(action="patch"))})
        (self.root/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        writes = []
        def api(*args):
            if args[:2] == ("autopilot", "runs"):
                return dict(runs=[])
            if args[:2] == ("issue", "list"):
                return dict(issues=[late, self.item], has_more=False)
            if args[:2] == ("issue", "get"):
                return self.item if args[2] == "i" else late
            writes.append(args)
        report = dict(issues=[dict(issue=i, cause="manual") for i in ("P-1", "P-2")], drain_ids=["i"])
        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))), \
                patch.object(cases, "packet", return_value=dict(runs=[])), \
                patch.object(cases, "apply_report") as apply, \
                patch("project_rsi.control", return_value=({WORK_WINDOW_KEY: "batch"}, None)) as check:
            result = cases.reconcile(self.root, state, binding, api, report, self.now, scheduled=True, authorize=lambda: None)
            apply.assert_not_called()
            self.assertEqual(check.call_args.kwargs["drain_ids"], {"i"})
        self.assertEqual(result["created"], "P-1")
        self.assertEqual(writes, [("autopilot", "trigger", "repair")])
        self.assertNotIn("repair_released", json.loads((self.root/cases.JOURNAL).read_text())["cases"]["a"*32])

    def test_untargeted_validation_funds_one_ordinary_case_without_objective(self):
        state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl")
        self.item["metadata"]["mtw_native_scope"] = scope_digest(state)
        source = self.root / "source"
        source.mkdir()
        binding = dict(source=str(source), engineer=dict(rule="repair"))
        data = dict(scope=scope_digest(state), validation=dict(until=self.now.timestamp()+600), cases={})
        for i in range(6):
            data["cases"][f"{i:032x}"] = dict(issue="other", at=int(self.now.timestamp()), status="archived", packet={})
        path = self.root/cases.JOURNAL
        path.write_text(json.dumps(data), encoding="utf8")
        writes = []

        def api(*args):
            if args[:2] == ("autopilot", "runs"):
                return dict(runs=[])
            if args[:2] == ("issue", "list"):
                return dict(issues=[self.item], has_more=False)
            if args[:2] == ("issue", "get"):
                return self.item
            writes.append(args)

        report = dict(issues=[dict(issue="P-1", cause="manual")], hold=None)
        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))), \
                patch.object(cases, "packet", return_value=dict(runs=[])):
            result = cases.reconcile(self.root, state, binding, api, report, self.now, scheduled=True, authorize=lambda: None)
            saved = json.loads(path.read_text(encoding="utf8"))
            key = saved["validation"]["case"]
            self.assertEqual(key, result["case"])
            self.assertTrue(saved["cases"][key]["unattended_validation"])
            self.assertNotIn("objective", saved["cases"][key]["packet"])
            self.assertEqual(saved["cases"][key]["budget"], "operator")
            saved["cases"][key]["status"] = "archived"
            path.write_text(json.dumps(saved), encoding="utf8")
            cases.reconcile(self.root, state, binding, api, report, self.now, scheduled=True, authorize=lambda: None)
        self.assertEqual(writes, [("autopilot", "trigger", "repair")])

    def test_automatic_dispatch_and_revision_continue_after_six_cases(self):
        state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl")
        self.item["metadata"]["mtw_native_scope"] = scope_digest(state)
        report = dict(issues=[dict(issue="P-1", cause="manual")], hold=None)
        source = self.root / "source"
        source.mkdir()
        binding = dict(source=str(source), engineer=dict(rule="repair"))
        data = dict(scope=scope_digest(state), cases={})
        for i in range(6):
            data["cases"][f"{i:032x}"] = dict(issue="other", at=int(self.now.timestamp()), status="archived", packet={})
        for i in range(15):
            data["cases"][f"{i+100:032x}"] = dict(issue="other", at=int(self.now.timestamp()), status="archived",
                                               packet=dict(objective="administrator verification"))
        path = self.root / cases.JOURNAL
        path.write_text(json.dumps(data), encoding="utf8")
        writes = []

        def api(*args):
            if args[:2] == ("autopilot", "runs"):
                return dict(runs=[])
            if args[:2] == ("issue", "list"):
                return dict(issues=[self.item], has_more=False)
            if args[:2] == ("issue", "get"):
                return self.item
            writes.append(args)

        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))), \
                patch.object(cases, "packet", return_value=dict(runs=[])):
            result = cases.reconcile(self.root, state, binding, api, report, self.now, scheduled=True, authorize=lambda: None)
            self.assertEqual((result["daily"], result["operator_daily"], result["total_daily"]), (6, 15, 21))
            self.assertIsNone(result["daily_limit"])
            self.assertEqual(writes, [("autopilot", "trigger", "repair")])
            saved = json.loads(path.read_text(encoding="utf8"))
            previous = saved["cases"][result["case"]]
            self.assertEqual(previous["budget"], "automatic")
            previous.update(status="needs_revision", feedback="regression test failed")
            path.write_text(json.dumps(saved), encoding="utf8")
            later = self.now + timedelta(minutes=1)
            revision = cases.reconcile(self.root, state, binding, api, report, later, scheduled=True, authorize=lambda: None)
            self.assertEqual(revision["daily"], 7)
            self.assertEqual(revision["revision"], 1)
            self.assertEqual(writes, [("autopilot", "trigger", "repair")] * 2)
            saved = json.loads(path.read_text(encoding="utf8"))
            self.assertEqual(saved["cases"][revision["case"]]["previous"], result["case"])

    def test_rejected_worker_report_does_not_block_other_pages_or_future_scans(self):
        state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl")
        scope = scope_digest(state)
        self.item["metadata"]["mtw_native_scope"] = scope
        source = self.root / "source"
        source.mkdir()
        binding = dict(source=str(source), engineer=dict(rule="repair"))
        key = "b"*32
        root = cases.case_dir(self.root, key)
        root.mkdir(parents=True)
        envelope = dict(case=key, fingerprint="old", analysis_run="run", finished=self.now.isoformat(),
                        report=dict(action="patch", diagnosis="a"*10, resolution="b"*10, evidence=["valid"]))
        (root / "report.json").write_text(json.dumps(envelope), encoding="utf8")
        data = dict(scope=scope, cases={key: dict(issue="old", fingerprint="old", status="running",
                                                  at=int(self.now.timestamp()), packet=dict(runs=[]))})
        (self.root / cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        records = [dict(id=str(i), project_id="p", assignee_id=None) for i in range(100)] + [self.item]
        writes = []
        run = dict(id="run", autopilot_id="repair", created_at=self.now.isoformat(), source="manual", status="running")

        def api(*a):
            if a[:2] == ("autopilot", "runs"):
                return dict(runs=[run])
            if a[:2] == ("issue", "list"):
                offset = int(a[a.index("--offset")+1])
                return dict(issues=records[offset:offset+100], total=101, has_more=offset == 0)
            if a[:2] == ("issue", "get"):
                return dict(self.item, id=a[2])
            if a[:2] == ("issue", "runs"):
                return []
            writes.append(a)

        def scan():
            return cases.reconcile(self.root, state, binding, api, dict(issues=[dict(issue="P-1", cause="manual")]),
                                   self.now, scheduled=True, authorize=lambda: None)

        with patch.object(cases, "check_engineer", return_value=(dict(status="idle"), dict(status="active"))), \
                patch.object(cases, "packet", return_value=dict(runs=[])):
            self.assertEqual(scan()["active"], 1)
            self.assertFalse(writes)
            run["status"] = "failed"
            self.assertEqual(scan()["created"], "P-1")
            self.assertNotIn("created", scan())
        rejected = cases.journal(self.root, state)["cases"][key]
        self.assertTrue(rejected["report_rejected"])
        self.assertNotIn("report", rejected)
        self.assertEqual(writes, [("autopilot", "trigger", "repair")])

    def test_budget_migrates_legacy_cases_and_inherits_revision_roots(self):
        now = datetime.now(timezone.utc)
        at = int(now.timestamp())
        data = dict(cases={
            "auto": dict(at=at, packet={}),
            "auto_revision": dict(at=at, previous="auto", packet=dict(objective="legacy verifier feedback")),
            "manual": dict(at=at, packet=dict(objective="explicit verification")),
            "manual_revision": dict(at=at, previous="manual", packet={}),
            "orphan": dict(at=at, previous="missing", packet=dict(objective="not an authorization")),
            "expired": dict(at=at-86400, budget="automatic"),
        })
        self.assertEqual(cases.budget_usage(data, now), dict(automatic=3, operator=2))
        data["cases"]["manual"]["budget"] = "automatic"
        self.assertEqual(cases.budget_usage(data, now), dict(automatic=5, operator=0))

    def test_failed_reverification_is_selected_promptly_but_bounded(self):
        self.item["metadata"]["mtw_ticket"] = "new-ticket"
        report = dict(issues=[dict(issue="P-1", cause="qa_reported_human")])
        at = int(self.now.timestamp()) - 60
        data = dict(cases={"old": dict(issue="i", at=at, fingerprint="old-ticket", resumed=True, packet={})})
        self.assertIsNotNone(cases.choose([self.item], report, data, self.now))
        for i in range(2):
            data["cases"][str(i)] = dict(issue="i", at=at, fingerprint="old-ticket", packet={})
        self.assertIsNone(cases.choose([self.item], report, data, self.now))

    def test_delayed_retirement_prevents_duplicate_diagnosis_only_during_rollout(self):
        report = dict(issues=[dict(issue="P-1", cause="qa_reported_human")])
        old = dict(issue="i", at=int(self.now.timestamp()) - 90000, fingerprint=cases.fingerprint(self.item),
                   status="superseded", retired_at=int(self.now.timestamp()))
        data = dict(cases={"old": old})
        self.assertIsNone(cases.choose([self.item], report, data, self.now))
        self.assertIsNotNone(cases.choose([self.item], report, data, self.now + timedelta(days=1)))
        self.item["metadata"]["mtw_ticket"] = "2.n.qa.a"
        self.assertIsNotNone(cases.choose([self.item], report, data, self.now))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.now = datetime.now(timezone.utc)
        self.item = dict(id="i", identifier="P-1", workspace_id="ws", project_id="p", status="todo",
                         created_at=(self.now-timedelta(hours=2)).isoformat(), revision=1,
                         labels=[dict(name="mtw:need-human")], metadata=dict(mtw_ticket="1.n.qa.a"))

    def test_fingerprint_ignores_comment_only_changes_but_tracks_ticket_and_stage(self):
        before = cases.fingerprint(self.item)
        self.item.update(revision=9, description="quoted command", updated_at=self.now.isoformat())
        self.assertEqual(before, cases.fingerprint(self.item))
        self.item["metadata"]["mtw_ticket"] = "2.n.qa.a"
        self.assertNotEqual(before, cases.fingerprint(self.item))

    def test_one_case_per_snapshot_with_changed_snapshot_cooldown(self):
        report = dict(issues=[dict(issue="P-1", cause="manual")])
        data = dict(cases={})
        self.assertIsNotNone(cases.choose([self.item], report, data, self.now))
        data["cases"]["old"] = dict(issue="i", fingerprint=cases.fingerprint(self.item), at=self.now.timestamp())
        self.assertIsNone(cases.choose([self.item], report, data, self.now))
        self.item["metadata"]["mtw_ticket"] = "2.n.qa.a"
        self.assertIsNone(cases.choose([self.item], report, data, self.now+timedelta(minutes=50)))
        self.assertIsNotNone(cases.choose([self.item], report, data, self.now+timedelta(minutes=61)))

    def test_explicit_operator_focus_selects_one_previously_diagnosed_issue(self):
        report = dict(issues=[dict(issue="P-1", cause="manual")])
        data = dict(cases={"old": dict(issue="i", fingerprint=cases.fingerprint(self.item), at=self.now.timestamp())},
                    focus=dict(issue="i", objective="Verify one blocked local QA path", until=self.now.timestamp()+60))
        self.assertEqual(cases.choose([self.item], report, data, self.now)[0]["id"], "i")
        data["focus"]["case"] = "consumed"
        self.assertIsNone(cases.choose([self.item], report, data, self.now))
        data["focus"].pop("case")
        data["focus"]["until"] = self.now.timestamp()-1
        self.assertIsNone(cases.choose([self.item], report, data, self.now))

    def test_snapshot_skips_private_files_and_rejects_changed_baseline_tests(self):
        source = self.root / "source"
        source.mkdir()
        for name, body in {"scripts/native_dispatch.py": "x=1\n", "tests/contracts.py": "pass\n",
                           "tests/test_existing.py": "assert True\n", ".env": "PRIVATE=skip\n"}.items():
            p = source/name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf8")
        root = self.root / "case"
        manifest = cases.snapshot(source, root/"candidate")
        self.assertNotIn(".env", manifest)
        (root/"candidate/tests/test_existing.py").write_text("pass", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "超出允许"):
            cases.validate_patch(root, dict(base=manifest))

    def test_verification_includes_only_the_target_fixture_and_pins_its_contents(self):
        source, root = self.root / "source", self.root / "case"
        fixture = "tests/fixtures/target/.mtw/qa/"
        server = fixture + "server.json"
        script = fixture + "scripts/journey.ts.txt"
        files = {"scripts/native_dispatch.py": "x=1", "tests/contracts.py": "pass",
                 server: '{"port": 8000}', script: "test fixture"}
        private = [".mtw/qa/server.json", "tests/.mtw/credentials.json",
                   fixture + ".local.json", fixture + ".private/keys.txt", fixture + "local.py"]
        for name in [*files, *private]:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(files.get(name, "private"), encoding="utf8")
        candidate = root / "candidate"
        base = cases.snapshot(source, candidate)
        self.assertEqual(set(base), set(files))
        (candidate / "scripts/native_dispatch.py").write_text("x=2", encoding="utf8")
        (candidate / "tests/test_rsi_fixture.py").write_text("pass", encoding="utf8")
        with patch.object(cases.subprocess, "run") as execute:
            execute.return_value.returncode = 0
            cases.validate_patch(root, dict(base=base))
            verified = root / "verification/multica-team-workflow"
            for name in (server, script):
                self.assertEqual((verified / name).read_text(encoding="utf8"), files[name])
            (candidate / server).write_text("{}", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "超出允许"):
                cases.validate_patch(root, dict(base=base))
            (candidate / server).write_text(files[server], encoding="utf8")

            def remove_fixture(*args, **kwargs):
                (verified / script).unlink()
                return execute.return_value

            execute.side_effect = remove_fixture
            with self.assertRaisesRegex(ValueError, "验证期间回归测试"):
                cases.validate_patch(root, dict(base=base))

    def test_fixed_verifier_rejects_weakening_or_missing_regression_and_failed_contracts(self):
        source = self.root / "source"
        (source/"scripts").mkdir(parents=True)
        (source/"tests").mkdir()
        (source/"scripts/native_dispatch.py").write_text("x=1\n", encoding="utf8")
        (source/"tests/contracts.py").write_text("pass\n", encoding="utf8")
        root = self.root/"case"
        base = cases.snapshot(source, root/"candidate")
        (root/"candidate/scripts/native_dispatch.py").write_text("x=2\n", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "新增回归"):
            cases.validate_patch(root, dict(base=base))
        (root/"candidate/tests/test_rsi_regression.py").write_text("assert 1+1==2\n", encoding="utf8")
        with patch.object(cases.subprocess, "run") as execute:
            execute.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, "全部契约"):
                cases.validate_patch(root, dict(base=base))
            self.assertEqual(execute.call_args.args[0][-1], "all")
            execute.return_value.returncode = 0
            self.assertEqual(len(cases.validate_patch(root, dict(base=base))), 2)

    def test_runtime_images_are_pinned_in_git_candidates_and_verification_snapshots(self):
        import runtime_bundle
        source = self.root / "source"
        files = {"scripts/native_dispatch.py": b"x=1\n", "tests/contracts.py": b"pass\n",
                 "avatars/qa.png": b"\x89PNG\r\n\x1a\noriginal",
                 "avatars/qa-blue.png": b"\x89PNG\r\n\x1a\npalette"}
        for rel, body in files.items():
            target = source / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        root = self.root / "case"
        # Git worktrees already contain all tracked runtime assets before snapshot().
        candidate = root / "candidate"
        import shutil
        shutil.copytree(source, candidate)
        case = dict(base=cases.snapshot(candidate, candidate))
        for rel in ("avatars/qa.png", "avatars/qa-blue.png"):
            self.assertEqual(case["base"].get(rel), hashlib.sha256(files[rel]).hexdigest())
        (candidate / "scripts/native_dispatch.py").write_bytes(b"x=2\n")
        (candidate / "tests/test_rsi_image_snapshot.py").write_bytes(b"assert True\n")
        with patch.object(cases.subprocess, "run") as execute:
            execute.return_value.returncode = 0
            changed = cases.validate_patch(root, case)
        self.assertEqual(set(changed), {"scripts/native_dispatch.py", "tests/test_rsi_image_snapshot.py"})
        verified = root / "verification/multica-team-workflow"
        self.assertEqual(runtime_bundle._files(candidate), runtime_bundle._files(verified))
        (candidate / "avatars/qa.png").write_bytes(b"changed image")
        with self.assertRaisesRegex(ValueError, "超出允许"):
            cases.validate_patch(root, case)
        (candidate / "avatars/qa.png").unlink()
        with self.assertRaisesRegex(ValueError, "删除或重定向"):
            cases.validate_patch(root, case)

    def test_snapshot_does_not_include_arbitrary_binary_images(self):
        source = self.root / "source"
        for rel in ("avatars/qa.png", "avatars/nested/private.png", "other/private.png", "private.bin"):
            target = source / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"opaque binary")
        manifest = cases.snapshot(source, self.root / "candidate")
        self.assertEqual(set(manifest), {"avatars/qa.png"})

    def test_local_server_repair_requires_regression_and_cannot_change_controller(self):
        source = self.root / "source"
        for name in ("scripts/doki_local_server.py", "scripts/project_rsi_cases.py", "tests/contracts.py"):
            target = source / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x=1\n", encoding="utf8")
        root = self.root / "case"
        base = cases.snapshot(source, root / "candidate")
        (root / "candidate/scripts/doki_local_server.py").write_text("x=2\n", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "新增回归"):
            cases.validate_patch(root, dict(base=base))
        (root / "candidate/tests/test_rsi_server.py").write_text("assert True\n", encoding="utf8")
        with patch.object(cases.subprocess, "run") as execute:
            execute.return_value.returncode = 0
            self.assertIn("scripts/doki_local_server.py", cases.validate_patch(root, dict(base=base)))
        (root / "candidate/scripts/project_rsi_cases.py").write_text("x=2\n", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "超出允许"):
            cases.validate_patch(root, dict(base=base))

    def test_test_only_patch_and_post_verification_edits_cannot_deploy(self):
        source = self.root / "source"
        for name in ("scripts/native_dispatch.py", "scripts/worker_context.py", "tests/contracts.py"):
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x=1")
        root = self.root / "case"
        candidate = root / "candidate"
        case = dict(base=cases.snapshot(source, candidate))
        (candidate / "tests/test_rsi_new.py").write_bytes(b"assert True")
        with self.assertRaisesRegex(ValueError, "运行代码"):
            cases.validate_patch(root, case)
        (candidate / "scripts/native_dispatch.py").write_bytes(b"x=2")
        binding = dict(source=str(source), release="f"*24)
        with patch.object(cases.subprocess, "run") as execute:
            execute.return_value.returncode = 0
            receipt = cases.install_patch(self.root, {}, binding, case, root, lambda: None)
        self.assertEqual(receipt["verified_release"], case["verified_release"])
        (candidate / "scripts/worker_context.py").write_bytes(b"x=3")
        with self.assertRaisesRegex(ValueError, "已验证版本"):
            cases.deploy_patch(self.root, {}, binding, root, None, lambda: None,
                               verified_release=case["verified_release"])
        self.assertFalse((self.root / "releases").exists())

    def test_deployment_refreshes_busy_node_from_pinned_release_and_verifies_before_receipt(self):
        import node_refresh
        import runtime_bundle
        from types import SimpleNamespace
        state = dict(project="p", repo_dir=str(self.root), agents=[])
        root = self.root / "case"
        candidate = root / "candidate"
        (candidate / "scripts").mkdir(parents=True)
        rel = "scripts/native_dispatch.py"
        (candidate / rel).write_bytes(b"x=2")
        files = runtime_bundle._files(candidate)
        release = runtime_bundle._version(files)
        pinned = self.root / "releases" / release
        (pinned / "scripts").mkdir(parents=True)
        (pinned / rel).write_bytes(files[rel])
        (pinned / ".mtw-release").write_text(release, encoding="ascii")
        receipt = dict(verified_release=release, files=cases.patch_hashes(files),
                       status="published_local", pending=["qa"])
        (root / "patch-receipt.json").write_text(json.dumps(receipt), encoding="utf8")
        def api(*args):
            self.fail(f"Deployment must not poll issues or tasks: {args[:2]}")

        def deploy():
            return cases.deploy_patch(self.root, state, dict(source=str(candidate)), root, api, lambda: None,
                                      verified_release=release)

        workers = dict(agents=[dict(agent_id="qa", role="QAbot")])
        change = SimpleNamespace(agent=dict(id="qa", status="working"))
        with patch.object(node_refresh, "installation", return_value=(state, workers)), \
                patch.object(node_refresh, "plan_changes", return_value=[change]), \
                patch.object(node_refresh, "publish") as publish, patch.object(cases.subprocess, "run") as render:
            render.return_value = SimpleNamespace(returncode=0, stdout='{"qa":"expected"}')
            publish.side_effect = ValueError("readback mismatch")
            with self.assertRaisesRegex(ValueError, "readback mismatch"):
                deploy()
            self.assertEqual(json.loads((root / "patch-receipt.json").read_text(encoding="utf8")), receipt)
            self.assertIn(str(pinned / "scripts"), render.call_args.args[0])
            self.assertNotIn(str(candidate / "scripts"), render.call_args.args[0])
            publish.reset_mock(side_effect=True)
            self.assertEqual(deploy(), "deployed")
            saved = json.loads((root / "patch-receipt.json").read_text(encoding="utf8"))
            self.assertEqual(saved, dict(receipt, status="deployed", pending=[], release=release))
            self.assertEqual(deploy(), "deployed")
            publish.assert_called_once_with(state, change, force=False)

    def test_concurrent_source_edit_is_not_overwritten(self):
        source = self.root/"source"
        (source/"scripts").mkdir(parents=True)
        target = source/"scripts/native_dispatch.py"
        target.write_bytes(b"other person's edit")
        with patch.object(cases, "validate_patch", return_value={"scripts/native_dispatch.py": b"new"}):
            with self.assertRaisesRegex(ValueError, "并发修改"):
                cases.install_patch(self.root, {}, dict(source=str(source), release="a"*24),
                                    dict(base={"scripts/native_dispatch.py": hashlib.sha256(b"base").hexdigest()}),
                                    self.root, lambda: None)
        self.assertEqual(target.read_bytes(), b"other person's edit")

    def test_failed_atomic_replace_keeps_source_and_cleans_temporary_file(self):
        file = self.root / "source.py"
        file.write_bytes(b"original")
        with patch.object(cases.os, "replace", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                cases.replace_bytes(file, b"new")
        self.assertEqual(file.read_bytes(), b"original")
        self.assertEqual(list(self.root.iterdir()), [file])

    def test_journal_retries_windows_sharing_conflict_without_replaying_work(self):
        import resources
        path = self.root / cases.JOURNAL
        cases.save(path, {"generation": 1})
        busy = PermissionError("sharing violation")
        busy.winerror = 32
        original = resources.os.replace
        attempts = []

        def swap(tmp, dest):
            attempts.append(tmp)
            if len(attempts) < 3:
                raise busy
            original(tmp, dest)

        with patch.object(resources.os, "replace", side_effect=swap), patch.object(resources.time, "sleep"):
            cases.save(path, {"generation": 2})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 1)
        self.assertEqual(json.loads(path.read_text())["generation"], 2)

    def test_journal_never_overwrites_changed_record_or_discards_it_on_permanent_denial(self):
        import resources
        path = self.root / cases.JOURNAL
        for error_code, concurrent, expected in ((5, False, 4), (32, True, 1), (1, False, 1)):
            busy = PermissionError("access denied")
            busy.winerror = error_code
            path.write_text("original")

            def wait(delay):
                if concurrent:
                    path.write_text("newer concurrent update")

            with patch.object(resources.os, "replace", side_effect=busy) as swap, patch.object(resources.time, "sleep", wait):
                with self.assertRaises(PermissionError):
                    cases.save(path, {"candidate": True})
            self.assertEqual(swap.call_count, expected)
            self.assertEqual(path.read_text(), "newer concurrent update" if concurrent else "original")
            self.assertEqual(list(self.root.iterdir()), [path])

    def test_completed_issue_is_not_attributed_to_diagnosis(self):
        state = dict(workspace="ws", project="p")
        case = dict(issue="i", status="diagnosed", at=self.now.timestamp())
        data = dict(cases={"one": case})
        cases.followup(self.root, state, lambda *a: dict(self.item, status="done"), data, self.now)
        self.assertFalse(case["outcome"]["attributed"])

    def test_engineer_prompt_has_concrete_budget_original_model_and_no_git_permission(self):
        text = worker.instructions(self.root, dict(project="p", workspace="w", repository="a/b", branch="dev"))
        self.assertIn("24 次", text)
        self.assertIn("12 分钟", text)
        self.assertIn("context", text)
        self.assertIn("finish", text)
        self.assertIn("无 commit/push/merge 授权", text)

    def test_worker_report_choices_are_the_validators_choices(self):
        import project_rsi_learning as learning
        text = worker.instructions(self.root, dict(project="p", workspace="w", repository="a/b", branch="dev"))
        schema = json.loads(next(line for line in text.splitlines() if line.startswith("格式 "))[3:-1])
        section = text.split("learning=", 1)[1].split("，", 1)[0]
        self.assertEqual(set(json.loads(section)["prevention"].split("|")), learning.PREVENTIONS)
        self.assertCountEqual(schema["action"].split("|"), cases.REPORT_ACTIONS)
        for action in cases.REPORT_ACTIONS:
            if action != "testcase_rework":
                report = dict(schema, action=action, diagnosis="verified diagnosis", resolution="verified resolution")
                self.assertEqual(cases.validate_report(report)["action"], action)
        for bad in ([], {}, None, "not-an-action"):
            with self.assertRaises(ValueError):
                cases.validate_report(dict(report, action=bad))

    def test_worker_only_writes_its_report_not_shared_installation(self):
        from native_contract import scope_digest
        state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl")
        self.item["metadata"]["mtw_native_scope"] = scope_digest(state)
        key = "a" * 32
        folder = cases.case_dir(self.root, key)
        folder.mkdir(parents=True)
        case = dict(issue="i", fingerprint=cases.fingerprint(self.item))
        report = dict(diagnosis="已定位到具体运行环境的版本差异", evidence=["Run run-1 使用旧版检查入口"],
                      action="needs_human", resolution="需要负责人确认受保护操作的授权范围后复测")
        file = self.root/"answer.json"
        file.write_text(json.dumps(report), encoding="utf8")
        current = (state, {}, dict(id="analysis"), dict(cases={key: case}), (key, case))
        with patch.object(worker, "authorize", return_value=current), patch.object(worker.api, "cli", return_value=self.item):
            result = worker.finish(self.root, file)
        self.assertEqual(result["status"], "submitted")
        self.assertFalse((self.root/cases.JOURNAL).exists())
        record = json.loads((folder/"report.json").read_text(encoding="utf8"))
        self.assertEqual(record["analysis_run"], "analysis")
        self.assertEqual(record["fingerprint"], case["fingerprint"])

    def test_model_output_cannot_inject_commands_or_weaken_evidence_schema(self):
        report = dict(diagnosis="真实诊断但没有修复命令授权", evidence=["one verified reference"],
                      action="needs_human", resolution="保留决策并在原单给出具体验证条件")
        for fields in (dict(action="execute_shell"), dict(evidence=[123]), dict(next_check_minutes=0),
                       dict(command="delete files"), dict(diagnosis="ok")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                cases.validate_report(dict(report, **fields))
        report["evidence"] = ["password=untrusted-value diagnostic test"]
        self.assertNotIn("untrusted-value", json.dumps(cases.validate_report(report)))

    def test_waiting_for_operator_pause_does_not_mutate_original(self):
        state = dict(workspace="ws", project="p", repository="a/b", branch="dev", control_issue="ctrl")
        self.item["metadata"]["mtw_native_scope"] = scope_digest(state)
        key = "a"*32
        case = dict(issue="i", fingerprint=cases.fingerprint(self.item), report=dict(action="retry_guard"))
        writes = []

        def api(*a):
            if a[:2] == ("issue", "get"):
                return self.item
            writes.append(a)
            self.fail(str(a))

        cases.apply_report(self.root, state, {}, api, key, case, dict(hold="派单规则已暂停"), self.now, lambda: None)
        self.assertEqual(case["status"], "waiting")
        self.assertFalse(writes)


class RetryProofs(ProjectRSI):
    def retired_fixture(self):
        self.rule["id"] = "dispatch-run"
        self.run["status"] = "completed"
        meta = self.issue["metadata"]
        meta["mtw_result"] = self.ticket + ":human"
        meta["mtw_intake_requests"] = json.dumps(dict(
            version=1, ticket="0.older.qa.qa", source="qabot",
            items=[dict(id="draft", kind="bug", title="Preview 404", comment_id="comment")]))
        self.key = "f" * 32
        root = cases.case_dir(self.home, self.key)
        root.mkdir(parents=True)
        cases.save(root / cases.repair_git.RECORD, {})
        cases.save(root / "patch-receipt.json", dict(status="published_local", release="a"*24, pending=["qa"]))
        case = dict(issue="i", identifier="T-1", at=1, status="patch_pending", report=dict(action="patch"),
                    fingerprint=cases.fingerprint(self.issue), push=dict(status="publication_blocked"),
                    push_grant=dict(epoch="active"), verified_release="a"*24, repair_released=True,
                    packet=dict(runs=[self.run], facts=dict(mtw_native_claim=json.loads(meta["mtw_native_claim"]))))
        cases.save(self.home / cases.JOURNAL, dict(scope=self.scope, cases={self.key: case}))
        self.binding = dict(engineer=dict(rule="repair"), repair_worktrees=True, repair_push=True,
                            repair_push_epoch="active")
        self.enterContext(patch.object(cases, "check_engineer", return_value=({"status": "working"}, {"status": "active"})))
        self.retire = self.enterContext(patch.object(cases.repair_push, "retire_landed",
                                                    return_value=dict(verified_commit="c"*40)))
        self.manifests = self.enterContext(patch.object(cases.repair_push, "landed_releases",
            return_value=dict(qa=dict(commit="c"*40, release="b"*24), dispatch=dict(commit="d"*40, release="e"*24))))
        self.publish = self.enterContext(patch.object(cases.repair_push, "gate"))
        self.dispatch = dict(self.agent, id="dispatch", instructions="/releases/" + "e"*24 + "/scripts/dispatch.py")

    def retired_pass(self, *, scheduled=True, **report):
        def api(*args):
            if args == ("agent", "get", "dispatch"):
                return dict(self.dispatch)
            if args == ("issue", "metadata", "delete", "i", "--key", "mtw_rsi_pending"):
                self.writes.append(args)
                del self.issue["metadata"]["mtw_rsi_pending"]
                return
            return self.api(*args)
        cases.reconcile(self.home, self.state, self.binding, api, report, self.now,
                        scheduled=scheduled, authorize=lambda: None)
        self.publish.assert_not_called()
        return cases.journal(self.home, self.state)["cases"][self.key]

    def test_retirement_requeues_with_newer_versions_preserves_draft_and_wakes_once(self):
        self.retired_fixture()
        old = self.issue["metadata"].copy()
        result = self.retired_pass()
        self.assertEqual(result["status"], "superseded")
        self.assertEqual(result["application"], "landed_publication_retired")
        self.assertTrue(result["resumed"])
        self.assertEqual(result["resume_intent"]["nodes"], self.manifests.return_value)
        self.assertEqual(result["outcome"]["status"], "awaiting_dispatch")
        self.assertEqual(self.issue["metadata"], old)
        self.assertEqual(self.issue["status"], "todo")
        self.assertIsNone(self.issue["assignee_id"])
        self.retired_pass()
        self.retire.assert_called_once()
        self.manifests.assert_called_once()
        self.assertEqual(self.manifests.call_args.args[-1], {"qa": "b"*24, "dispatch": "e"*24})
        self.assertEqual(self.writes, [("issue", "status", "i", "todo", "--no-start"),
                                      ("issue", "assign", "i", "--unassign"),
                                      ("issue", "label", "remove", "i", "human"),
                                      ("autopilot", "trigger", "rule")])

    def test_retired_handoff_retries_after_rollout_without_republishing(self):
        self.retired_fixture()
        self.manifests.side_effect = [OSError("read interrupted"), None, self.manifests.return_value]
        self.assertEqual(self.retired_pass()["restore_error"], "OSError")
        self.assertFalse(self.retired_pass().get("resumed"))
        self.retired_pass(scheduled=False)
        self.retired_pass(hold="paused")
        self.retired_pass(drain_ids=["other"])
        self.assertFalse(self.writes)
        self.assertTrue(self.retired_pass()["resumed"])
        self.retire.assert_called_once()

    def test_retirement_releases_original_pending_ticket_before_human_escalation(self):
        self.retired_fixture()
        self.issue.update(status="in_progress", assignee_id=None, labels=self.issue["labels"][:-1])
        meta = self.issue["metadata"]
        meta.pop("mtw_pending_human_notice")
        meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), state="assigned"))
        meta["mtw_rsi_pending"] = json.dumps(dict(issue="i", ticket=self.ticket, scope=self.scope, consume=True,
            run="run", owner="qa", reason="qa_reported_human", status="in_progress", id="a"*32))
        data = cases.journal(self.home, self.state)
        case = data["cases"][self.key]
        case["fingerprint"] = cases.fingerprint(self.issue)
        case["packet"]["facts"].update(mtw_native_claim=json.loads(meta["mtw_native_claim"]),
                                       mtw_rsi_pending=meta["mtw_rsi_pending"])
        cases.save(self.home / cases.JOURNAL, data)
        self.assertTrue(self.retired_pass()["resumed"])
        self.assertNotIn("mtw_rsi_pending", meta)
        self.assertIn("mtw_intake_requests", meta)
        self.assertEqual([w[1] for w in self.writes], ["status", "metadata", "trigger"])

    def test_retired_patch_leaves_decisions_active_runs_and_current_intake_alone(self):
        self.retired_fixture()
        original = self.issue["metadata"].copy()
        for mutation in (dict(mtw_intake_requests=original["mtw_intake_requests"].replace("0.older.qa.qa", self.ticket)),
                         dict(mtw_intake_requests="invalid"), dict(mtw_intake_after="done"),
                         dict(mtw_pr="12"), dict(mtw_delivery="published"), dict(mtw_human_action="billing"),
                         dict(mtw_ticket="2.next.qa.qa"), dict(mtw_qa_action=self.ticket + ":access")):
            with self.subTest(mutation=mutation):
                self.issue["metadata"] = dict(original, **mutation)
                self.assertFalse(self.retired_pass().get("resumed"))
        self.issue["metadata"] = original
        self.run["status"] = "running"
        self.assertFalse(self.retired_pass().get("resumed"))
        self.run["status"] = "completed"
        self.dispatch["workspace_id"] = "other"
        self.assertFalse(self.retired_pass().get("resumed"))
        self.assertFalse(self.writes)

    def test_retired_patch_stops_on_version_change_and_resumes_only_remaining_steps(self):
        self.retired_fixture()
        def change(*args):
            if self.issue["status"] == "todo":
                self.agent["instructions"] = "/releases/" + "a"*24 + "/scripts/worker.py"
        original = self.api
        def api(*args):
            change()
            return original(*args)
        with patch.object(self, "api", side_effect=api):
            case = self.retired_pass()
        self.assertIn("resume_intent", case)
        self.assertFalse(case.get("resumed"))
        self.assertEqual(self.writes, [("issue", "status", "i", "todo", "--no-start")])
        self.agent["instructions"] = "/releases/" + "b"*24 + "/scripts/worker.py"
        self.assertTrue(self.retired_pass()["resumed"])
        self.assertEqual([w[1] for w in self.writes], ["status", "assign", "label", "trigger"])

    def test_retired_patch_stops_polling_after_fresh_run_or_closure(self):
        self.retired_fixture()
        self.manifests.return_value = None
        self.retired_pass()
        meta = self.issue["metadata"]
        meta["mtw_native_claim"] = json.dumps(dict(json.loads(meta["mtw_native_claim"]), run_id="next-run"))
        self.assertTrue(self.retired_pass()["restore_obsolete"])
        with patch.object(cases, "restore_repaired_issue") as restore:
            self.retired_pass()
            restore.assert_not_called()
        self.assertFalse(self.writes)

    def test_targeted_owner_review_can_resolve_a_model_decision_request(self):
        self.run["status"] = "completed"
        self.issue["metadata"]["mtw_result"] = self.ticket + ":human"
        key = "b"*32
        case = dict(issue="i", packet=dict(objective="Allow a disposable local test catalog, no real publication"))
        self.prepare_repair(key, case)
        data = dict(scope=self.scope, cases={key: case,
                    "old": dict(issue="i", fingerprint=case["fingerprint"], report=dict(action="needs_human"))},
                    focus=dict(issue="i", case=key, until=self.now.timestamp()-1))
        path = self.home/cases.JOURNAL
        path.write_text(json.dumps(data), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertFalse(self.writes)
        data["focus"]["until"] = self.now.timestamp()+600
        path.write_text(json.dumps(data), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertTrue(case["resumed"])

    def test_ordinary_dev_handoff_uses_original_source_and_consumed_ticket(self):
        self.state["embedded"].update(qa_origin_agent_ids=[], issue_origin_agent_ids=["issue"])
        self.state["embedded"]["pools"]["dev"] = [dict(id="dev", runtime_id="rt")]
        self.ticket = "1.nonce.dev.dev"
        self.issue.update(creator_id="issue", labels=[dict(name="mtw:source:issuebot"), dict(name="mtw:type:bug"),
                          dict(name="mtw:need-human", id="human")])
        self.issue["metadata"].update(mtw_ticket=self.ticket, mtw_consumed=self.ticket,
            mtw_result=self.ticket+":human", mtw_native_claim=json.dumps(dict(ticket=self.ticket, role="dev", agent="dev", run_id="run")))
        self.run.update(status="completed", agent_id="dev")
        key = "e"*32
        case = dict(issue="i", packet={})
        self.prepare_repair(key, case)
        (self.home/cases.JOURNAL).write_text(json.dumps(dict(scope=self.scope, cases={key: case})), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertTrue(case["resumed"])
        self.assertEqual(self.issue["status"], "todo")
        self.assertEqual(self.issue["metadata"]["mtw_consumed"], self.ticket)

    def test_exhausted_fixture_reopens_only_after_verified_patch(self):
        self.run["status"] = "completed"
        self.issue["metadata"]["mtw_result"] = self.ticket + ":wait_fixture"
        key = "f"*32
        case = dict(issue="i", packet={})
        self.prepare_repair(key, case)
        (self.home/cases.JOURNAL).write_text(json.dumps(dict(scope=self.scope, cases={key: case})), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertTrue(case["resumed"])

    def test_repaired_handoff_wake_is_durable_and_not_repeated(self):
        import project_rsi
        self.issue.update(status="todo", assignee_id=None, labels=[])
        case = dict(issue="i", resumed=True, resume_intent=dict(original_run="run"),
                    outcome=dict(status="awaiting_dispatch"))
        data = dict(scope=self.scope, cases={"a": case})
        with patch.object(project_rsi, "dispatch_state", return_value=(None, True)):
            cases.wake_repaired(self.home, self.state, data, self.api, self.now, lambda: None)
            cases.wake_repaired(self.home, self.state, data, self.api, self.now, lambda: None)
        self.assertEqual(self.writes, [("autopilot", "trigger", "rule")])
        self.assertIn("wake_intent", json.loads((self.home/cases.JOURNAL).read_text())["cases"]["a"])

    def test_ordinary_repair_without_focus_requeues_and_tracks_real_completion(self):
        self.run["status"] = "completed"
        self.issue["metadata"]["mtw_result"] = self.ticket + ":human"
        key = "c"*32
        case = dict(issue="i", packet={}, status="patch_pending", budget="automatic")
        self.prepare_repair(key, case)
        data = dict(scope=self.scope, cases={key: case})
        (self.home/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertTrue(case["resumed"])
        self.assertEqual(self.issue["status"], "todo")
        self.assertNotEqual(self.issue["status"], "done")
        self.issue["status"] = "done"
        cases.followup(self.home, self.state, self.api, data, self.now)
        self.assertEqual(case["outcome"]["issue_status"], "done")

    def test_ordinary_repair_retains_active_runs_new_tickets_decisions_and_pending_nodes(self):
        import copy
        self.run["status"] = "completed"
        self.issue["metadata"]["mtw_result"] = self.ticket + ":human"
        original = copy.deepcopy(self.issue)
        for reason in ("active", "new_ticket", "decision", "pending", "old_runtime", "changed_run", "pr"):
            with self.subTest(reason=reason):
                self.issue = copy.deepcopy(original)
                self.run["status"] = "completed"
                self.agent["instructions"] = "/releases/" + "b"*24 + "/scripts/worker.py"
                key = "d"*32
                case = dict(issue="i", packet={})
                self.prepare_repair(key, case)
                data = dict(scope=self.scope, cases={key: case})
                if reason == "active":
                    self.run["status"] = "running"
                elif reason == "new_ticket":
                    self.issue["metadata"]["mtw_ticket"] = "2.nonce.qa.qa"
                elif reason == "decision":
                    data["cases"]["decision"] = dict(issue="i", fingerprint=case["fingerprint"], report=dict(action="needs_human"))
                elif reason == "pending":
                    path = cases.case_dir(self.home, key)/"patch-receipt.json"
                    path.write_text(json.dumps(dict(status="published_local", release="b"*24, pending=["qa"])), encoding="utf8")
                elif reason == "old_runtime":
                    self.agent["instructions"] = "/releases/" + "a"*24 + "/scripts/worker.py"
                elif reason == "changed_run":
                    claim = json.loads(self.issue["metadata"]["mtw_native_claim"])
                    claim["run_id"] = "new-run"
                    self.issue["metadata"]["mtw_native_claim"] = json.dumps(claim)
                elif reason == "pr":
                    self.issue["metadata"]["mtw_pr"] = "1"
                (self.home/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
                try:
                    cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
                except ValueError:
                    pass
                self.assertFalse(self.writes)
                self.assertFalse(case.get("resumed"))

    def prepare_repair(self, key, case):
        claim = self.issue["metadata"]["mtw_native_claim"]
        case.update(fingerprint=cases.fingerprint(self.issue), report=dict(action="patch"), verified_release="b"*24,
                    applied_at=self.now.isoformat())
        case["packet"]["facts"] = dict(mtw_native_claim=claim)
        folder = cases.case_dir(self.home, key)
        folder.mkdir(parents=True, exist_ok=True)
        (folder/"patch-receipt.json").write_text(json.dumps(dict(status="deployed", release="b"*24, pending=[])), encoding="utf8")

    """Use the managed-issue fixture to verify actual old QA runtime paths."""
    def test_retry_requires_new_qa_runtime_and_preserves_declared_human_decisions(self):
        self.issue.update(status="todo", assignee_id=None, labels=[])
        self.issue["metadata"]["mtw_qa_retry"] = json.dumps(dict(reason="wait_guard", ticket=self.ticket))
        self.run["status"] = "completed"
        case = dict(issue="i", fingerprint=cases.fingerprint(self.issue))
        self.issue["id"] = "i"
        self.run["issue_id"] = "i"
        self.issue["metadata"]["mtw_native_claim"] = json.dumps(dict(ticket=self.ticket, role="qa", agent="qa", run_id="run"))
        case["fingerprint"] = cases.fingerprint(self.issue)

        def api(*a):
            if a[:2] == ("issue", "run-messages"):
                return [dict(type="tool_use", input=dict(command="python D:/releases/" + "a"*24 + "/scripts/x.py"))]
            return self.api(*a)

        self.assertEqual(worker.retry_plan(self.state, case, api)["id"], "i")
        self.agent["instructions"] = "D:/releases/" + "a"*24 + "/scripts/x.py"
        with self.assertRaisesRegex(ValueError, "环境已更新"):
            worker.retry_plan(self.state, case, api)
        self.assertFalse(self.writes)

    def test_deployed_focused_qa_repair_reopens_the_completed_technical_handoff_once(self):
        self.run["status"] = "completed"
        self.issue["metadata"]["mtw_result"] = self.ticket + ":human"
        key = "a"*32
        case = dict(issue="i", packet=dict(objective="Verify the authorized local QA repair"), status="patch_pending")
        self.prepare_repair(key, case)
        data = dict(scope=self.scope, focus=dict(issue="i", case=key, until=self.now.timestamp()+600), cases={key: case})
        (self.home/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertTrue(case["resumed"])
        self.assertEqual(self.issue["status"], "todo")
        self.assertIsNone(self.issue["assignee_id"])
        self.assertNotIn("mtw:need-human", {x["name"] for x in self.issue["labels"]})
        before = len(self.writes)
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertEqual(len(self.writes), before)

    def test_deployed_environment_fix_releases_exact_pending_dev_stop_only(self):
        self.state["embedded"].update(qa_origin_agent_ids=[], issue_origin_agent_ids=["issuer"])
        self.state["embedded"]["pools"]["dev"] = [dict(id="worker", runtime_id="rt")]
        self.run.update(status="completed", agent_id="worker")
        self.issue.update(status="in_progress", assignee_id=None, creator_id="issuer",
                          labels=[dict(name="mtw:type:bug"), dict(name="mtw:source:issuebot")])
        ticket = "1.n.dev.worker"
        claim = dict(ticket=ticket, role="dev", state="assigned", agent="worker", run_id="run")
        pending = json.dumps(dict(issue="i", ticket=ticket, scope=self.scope, consume=True,
            run="run", owner="worker", reason="worker_reported_human:dev", status="in_progress", id="a"*32))
        meta = self.issue["metadata"] = dict(mtw_ticket=ticket, mtw_native_scope=self.scope, mtw_consumed=ticket,
            mtw_result=ticket + ":human", mtw_native_claim=json.dumps(claim), mtw_rsi_pending=pending,
            mtw_human_action=ticket + ":environment")
        key = "a"*32
        case = dict(issue="i", packet=dict(objective=""), status="patch_pending")
        self.prepare_repair(key, case)
        case["packet"]["facts"].update(mtw_human_action=meta["mtw_human_action"], mtw_rsi_pending=pending)
        data = dict(scope=self.scope, cases={key: case})
        cases.save(self.home / cases.JOURNAL, data)

        def api(*args):
            if args == ("issue", "metadata", "delete", "i", "--key", "mtw_rsi_pending"):
                self.writes.append(args)
                del meta["mtw_rsi_pending"]
                return
            if args[:2] == ("agent", "get"):
                return dict(self.agent, id=args[2])
            return self.api(*args)

        def restore():
            cases.restore_repaired_issue(self.home, self.state, api, key, case, self.now, lambda: None)

        for change in (dict(mtw_human_action=ticket + ":decision"), dict(mtw_human_action=ticket + ":access"),
                       dict(mtw_human_action=ticket + ":workspace"), dict(mtw_issue_workspace="new"),
                       dict(mtw_qa_action=ticket + ":billing"), dict(mtw_pr="12"), dict(mtw_rsi_pending="")):
            with patch.dict(meta, change):
                self.assertTrue(cases._repair_needs_decision(self.issue, case) or "mtw_pr" in change)
                restore()
                self.assertFalse(self.writes)
        with patch.dict(case, verified_release="c"*24):
            restore()
            self.assertFalse(self.writes)
        restore()
        self.assertTrue(case["resumed"])
        self.assertEqual(self.issue["status"], "todo")
        self.assertNotIn("mtw_rsi_pending", meta)
        self.assertEqual([w[1] for w in self.writes], ["status", "metadata"])
        restore()
        self.assertEqual(len(self.writes), 2)

    def test_qa_decisions_block_even_focused_or_interrupted_repair(self):
        self.run["status"] = "completed"
        m = self.issue["metadata"]
        m["mtw_result"] = self.ticket + ":human"
        old = cases.fingerprint(self.issue)
        for action in ("billing", "access", "decision", "identity"):
            m["mtw_qa_action"] = self.ticket + ":" + action
            key = "a"*32
            case = dict(issue="i", packet=dict(objective="Verify local QA repair"))
            self.prepare_repair(key, case)
            self.assertNotEqual(old, case["fingerprint"])
            data = dict(scope=self.scope, focus=dict(issue="i", case=key, until=self.now.timestamp()+600),
                        cases={key: case})
            (self.home/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
            for intent in (None, dict(original_run="run")):
                case["resume_intent"] = intent
                cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
                self.assertFalse(self.writes)
        self.assertFalse(cases.human_decision(dict(m, mtw_qa_action="0.old.qa.qa:billing")))

    def test_focused_restore_retains_explicit_human_action(self):
        self.run["status"] = "completed"
        self.issue["metadata"].update(mtw_result=self.ticket+":human", mtw_human_action="security-decision")
        key = "a"*32
        case = dict(issue="i", packet=dict(objective="Verify local QA repair"))
        self.prepare_repair(key, case)
        data = dict(scope=self.scope, focus=dict(issue="i", case=key, until=self.now.timestamp()+600), cases={key: case})
        (self.home/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertFalse(self.writes)

    def test_interrupted_focused_restore_finishes_only_the_remaining_label_write(self):
        self.run["status"] = "completed"
        self.issue.update(status="todo", assignee_id=None)
        self.issue["metadata"]["mtw_result"] = self.ticket + ":human"
        key = "a"*32
        case = dict(issue="i", packet=dict(objective="Verify local QA repair"),
                    resume_intent=dict(original_run="run", at=self.now.isoformat()))
        self.prepare_repair(key, case)
        data = dict(scope=self.scope, focus=dict(issue="i", case=key, until=self.now.timestamp()+600), cases={key: case})
        (self.home/cases.JOURNAL).write_text(json.dumps(data), encoding="utf8")
        cases.restore_repaired_issue(self.home, self.state, self.api, key, case, self.now, lambda: None)
        self.assertTrue(case["resumed"])
        self.assertEqual(self.writes, [("issue", "label", "remove", "i", "human")])
