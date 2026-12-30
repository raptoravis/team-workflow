"""Exercise the push gate with real local Git objects and no external writes."""
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
from native_contract import scope_digest
import project_rsi_cases as cases
import project_rsi_setup as setup
import project_rsi_push as push
import project_rsi_worktrees as work


class PushContract(unittest.TestCase):
    def test_authorization_is_explicit_and_depends_on_worktrees(self):
        self.assertFalse(setup.repair_permissions({}, True, None)["repair_push"])
        with self.assertRaises(ValueError):
            setup.repair_permissions({}, None, True)
        with self.assertRaises(ValueError):
            setup.repair_permissions({}, False, True)
        both = setup.repair_permissions({}, True, True)
        self.assertTrue(push.enabled(both))
        self.assertEqual(setup.repair_permissions(both, None, None), both)
        self.assertFalse(setup.repair_permissions(both, False, None)["repair_push"])
        self.assertFalse(setup.repair_permissions(both, None, False)["repair_push"])
        for grant in ({}, {"epoch": "before-revocation"}):
            with self.assertRaises(ValueError):
                push.authorized(dict(both, repair_push_epoch="after"), dict(push_grant=grant))

    def test_ci_rejects_wrong_ref_workflow_head_or_incomplete_jobs(self):
        sha = "a"*40
        repo = dict(full_name=push.REPO)
        run = dict(id=11, run_attempt=1, status="completed", conclusion="success", event="push",
                   head_branch="main", path=push.WORKFLOW, head_sha=sha, repository=repo, head_repository=repo)
        jobs = [dict(name=name, run_id=11, head_sha=sha, status="completed", conclusion="success")
                for name in push.JOBS]
        with patch.object(push, "github") as get:
            get.side_effect = [dict(total_count=1, workflow_runs=[run]), dict(total_count=len(jobs), jobs=jobs)]
            self.assertEqual(push.read_ci(sha), run)
            for change in (dict(event="pull_request"), dict(path="other.yml"), dict(head_sha="c"*40),
                           dict(head_branch="test"), dict(head_repository={}), dict(run_attempt=False)):
                get.side_effect = [dict(total_count=1, workflow_runs=[dict(run, **change)])]
                with self.assertRaises(ValueError):
                    push.read_ci(sha)
            for bad in ([], jobs[:-1], [dict(jobs[0], conclusion="skipped"), *jobs[1:]]):
                get.side_effect = [dict(total_count=1, workflow_runs=[run]), dict(total_count=len(bad), jobs=bad)]
                with self.assertRaises(ValueError):
                    push.read_ci(sha)

    def test_failed_jobs_rerun_once_per_attempt_and_stop_at_budget(self):
        state = dict(commit="c"*40)
        attempts = []
        def save():
            attempts.append(state["rerun_intent"])
        def send(run_id):
            self.assertEqual(run_id, 5)
            self.assertEqual(attempts[-1], state["rerun_intent"])
        with patch.object(push, "rerun_failed", side_effect=send) as rerun, patch.object(push, "read_ci") as read:
            for num in [1, 1, 2, 2, 3]:
                read.return_value = dict(id=5, run_attempt=num, status="completed", conclusion="failure")
                self.assertEqual(push.check_ci(state, lambda: None, save),
                                 "ci_failed" if num == 3 else "awaiting_ci_retry")
            read.return_value.update(conclusion="cancelled")
            self.assertEqual(push.check_ci(state, lambda: None, save), "ci_stopped")
            self.assertEqual(rerun.call_count, 2)
            self.assertEqual(attempts, ["5:1", "5:2"])


class RealPush(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.repo = self.home / "repo"
        self.remote = self.home / "remote.git"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "RSI test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("remote", "add", "origin", "https://github.com/" + push.REPO + ".git")
        self.source = self.repo / work.SKILL
        (self.source / "scripts").mkdir(parents=True)
        (self.source / "tests").mkdir()
        (self.source / "scripts/native_dispatch.py").write_text("VALUE = 1\n")
        (self.source / "tests/contracts.py").write_text("pass\n")
        self.git("add", ".")
        self.git("commit", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.git("clone", "--bare", str(self.repo), str(self.remote))
        self.peer = self.home / "peer"
        self.git("clone", str(self.remote), str(self.peer))
        for k, val in (("user.name", "test"), ("user.email", "test@example.invalid")):
            work.git(self.peer, "config", k, val)
        self.binding = dict(repair_worktrees=True, repair_push=True, repair_push_epoch="active", source=str(self.source))
        self.key = "c"*32
        self.root = self.home / "project-rsi-cases" / self.key
        self.root.mkdir(parents=True)
        self.case = dict(identifier="T-1", at=1, issue="i", status="submitted", report={"action": "patch"})
        self.sent = []
        network = push.network

        def local(repo, *args):
            # Route only these test Git invocations to the bare repository.
            self.assertIn("origin", args)
            self.assertNotIn("--force", args)
            if "push" in args:
                self.assertNotIn("+", args[-1])
                self.assertEqual(args[-1].split(":")[1], push.REF)
                self.sent.append(args[-1].split(":")[0])
            return network(repo, *(str(self.remote) if a == "origin" else a for a in args))

        self.enterContext(patch.object(push, "network", side_effect=local))
        self.ci = self.enterContext(patch.object(push, "read_ci", return_value=None))

    def git(self, *args):
        return work.git(self.repo, *args)

    def start(self):
        self.case["base"] = cases.prepare_candidate(self.binding, self.root, lambda: None)
        push.arm(self.binding, self.root, self.case)
        self.path = work.candidate(self.root)
        (self.path / "scripts/native_dispatch.py").write_text("VALUE = 2\n")
        (self.path / "tests/test_rsi_new.py").write_text("assert True\n")

    def publish(self):
        self.start()
        receipt = cases.install_patch(self.home, {}, self.binding, self.case, self.root, lambda: None)
        self.assertEqual(receipt["git_commit"], self.git("rev-parse", "main"))
        self.assertEqual(self.tip(), self.base)
        return receipt["git_commit"]

    def tip(self):
        return work.git(self.remote, "rev-parse", "main")

    def tick(self):
        return push.gate(self.binding, self.root, self.case, lambda: None, lambda: None)

    def green(self):
        self.ci.return_value = dict(id=9, run_attempt=1, status="completed", conclusion="success")

    def advance_peer(self, overlap=False):
        work.git(self.peer, "pull", "--ff-only", "origin", "main")
        file = self.peer / work.SKILL / "scripts/native_dispatch.py" if overlap else self.peer / "other.txt"
        file.write_text("other\n")
        work.git(self.peer, "add", ".")
        work.git(self.peer, "commit", "-m", "peer")
        work.git(self.peer, "push", "origin", "main")
        return self.tip()

    def issue_context(self):
        state = dict(workspace="ws", project="p", repository="github.com/owner/app", branch="dev",
                     control_issue="ctrl", embedded=dict(dispatcher_agent="dp"))
        item = dict(id="i", identifier="T-1", status="blocked", labels=[], workspace_id="ws",
                    project_id="p", metadata=dict(mtw_native_scope=scope_digest(state)))
        self.case.update(fingerprint=cases.fingerprint(item), packet=dict(runs=[], facts={}), comment=True)
        return state, item

    def test_retire_landed_requires_original_patch_and_green_current_ci(self):
        original = self.publish()
        self.assertFalse(self.tick())  # publish the original commit
        self.case["push"].update(original_commit=original, status="publication_blocked")
        self.case["status"] = "patch_pending"
        self.assertIsNone(self.ci.return_value)
        with self.assertRaises(ValueError):
            push.retire_landed(self.binding, self.root, self.case, lambda: None)
        self.green()
        evidence = push.retire_landed(self.binding, self.root, self.case, lambda: None)
        self.assertEqual(evidence["verified_commit"], original)
        self.assertEqual(evidence["original_commit"], original)
        self.assertEqual(self.case["status"], "patch_pending")
        self.binding["repair_push_epoch"] = "revoked"
        with self.assertRaises(ValueError):
            push.retire_landed(self.binding, self.root, self.case, lambda: None)
        self.binding["repair_push_epoch"] = "active"
        self.case["push_contents"]["scripts/native_dispatch.py"] = "0" * 64
        with self.assertRaises(ValueError):
            push.retire_landed(self.binding, self.root, self.case, lambda: None)

    def test_retired_release_proof_checks_both_live_manifests_and_rejects_reverts(self):
        original = self.publish()
        self.assertFalse(self.tick())
        self.case["push"].update(original_commit=original, status="publication_blocked")
        self.case["status"] = "patch_pending"
        self.green()
        self.case["retirement"] = push.retire_landed(self.binding, self.root, self.case, lambda: None)
        self.case.update(status="superseded", application="landed_publication_retired")
        worker = push._version({"scripts/native_dispatch.py": b"VALUE = 2\n"})
        stale = push._version({"scripts/native_dispatch.py": b"VALUE = 1\n"})

        def advance():
            self.git("add", ".")
            self.git("commit", "-m", "later release")
            self.git("push", str(self.remote), "main")
            return push._version(push._files(self.source, use_cache=False))

        (self.source / "avatars").mkdir()
        (self.source / "avatars/qa.png").write_bytes(b"\x89PNG\0\r\n")
        (self.source / "scripts/another.py").write_bytes(b"X = 3\r\n")
        dispatch = advance()
        versions = dict(worker=worker, dispatch=dispatch)
        proof = push.landed_releases(self.binding, self.case, versions)
        self.assertEqual(proof["worker"], dict(release=worker, commit=original))
        self.assertEqual(proof["dispatch"], dict(release=dispatch, commit=self.tip()))
        for nodes in (dict(versions, worker=stale), dict(versions, dispatch="e"*24)):
            self.assertIsNone(push.landed_releases(self.binding, self.case, nodes))
        (self.source / "scripts/native_dispatch.py").write_text("VALUE = 1\n")
        self.assertIsNone(push.landed_releases(self.binding, self.case, dict(versions, worker=advance())))
        self.binding["repair_push_epoch"] = "revoked"
        with self.assertRaises(ValueError):
            push.landed_releases(self.binding, self.case, versions)
        self.assertEqual(self.sent, [original])

    def test_verified_mixed_checkout_needs_exact_inventory_and_live_bytes(self):
        self.git("config", "core.autocrlf", "true")
        original = self.publish()
        self.assertFalse(self.tick())
        self.case["push"].update(original_commit=original, status="publication_blocked")
        self.case["status"] = "patch_pending"
        self.green()
        self.case["retirement"] = push.retire_landed(self.binding, self.root, self.case, lambda: None)
        self.case.update(status="superseded", application="landed_publication_retired")
        script = self.source / "scripts/another.py"
        avatar = self.source / "avatars/qa.png"
        avatar.parent.mkdir()
        avatar.write_bytes(b"\x89PNG\0\r\n")
        script.write_bytes(b"X = 3\n")
        self.git("add", ".")
        self.git("commit", "-m", "new runtime")
        self.git("push", str(self.remote), "main")
        (self.source / "scripts/native_dispatch.py").write_bytes(b"VALUE = 2\r\n")
        files = push._files(self.source, use_cache=False)
        versions = dict(dispatch=push._version(files),
                        worker=push._version({k: v for k, v in files.items() if not k.startswith("avatars/")}))
        proof = push.landed_releases(self.binding, self.case, versions)
        self.assertEqual(proof, {aid: dict(release=v, commit=self.tip()) for aid, v in versions.items()})
        for name, replacement in (("scripts/another.py", b"X = 4\n"), ("scripts/untracked.py", b"pass\n"),
                                  ("avatars/qa.png", b"\x89PNG\0\n"), ("scripts/another.py", b"X = 3\r\r\n")):
            with self.subTest(name=name, replacement=replacement):
                changed = {**files, name: replacement}
                with patch.object(push, "_files", return_value=changed):
                    nodes = dict(versions, dispatch=push._version(changed))
                    self.assertIsNone(push.landed_releases(self.binding, self.case, nodes))
        with patch.object(push, "_files", side_effect=OSError("unreadable checkout")):
            self.assertIsNone(push.landed_releases(self.binding, self.case, versions))
        # A differently formatted checkout cannot stand in for the requested byte inventory.
        script.write_bytes(b"X = 3\r\n")
        self.assertIsNone(push.landed_releases(self.binding, self.case, versions))
        self.assertEqual(self.sent, [original])

    def test_activation_requires_a_fresh_review_for_an_unpublished_legacy_draft(self):
        self.start()
        state, item = self.issue_context()
        now = datetime.now(timezone.utc)
        self.case.pop("push_grant")
        def api(*args):
            return item
        def apply():
            cases.apply_report(self.home, state, self.binding, api, self.key, self.case, {}, now, lambda: None)

        publication = self.root / "git-publication.json"
        publication.write_text("{}")
        apply()
        self.assertEqual(self.case["application"], "push_authorization_required")
        publication.unlink()
        self.case["push_grant"] = dict(epoch="revoked", base=self.base)
        apply()
        self.assertEqual(self.case["application"], "push_authorization_required")
        self.case.pop("push_grant")
        apply()
        self.assertEqual(self.case["status"], "needs_revision")
        data = dict(scope=scope_digest(state), cases={self.key: self.case})
        self.binding["engineer"] = dict(rule="analysis")
        with patch.object(cases, "packet", return_value={}), patch.object(cases, "reserve_qa_repair"):
            revision = cases.revision_candidate(self.home, state, self.binding, data, api, {}, now, lambda: None)
        key = revision["case"]
        new = cases.journal(self.home, state)["cases"][key]
        self.assertEqual(new["previous"], self.key)
        self.assertEqual(new["status"], "reserved")
        self.assertEqual(new["push_grant"], dict(epoch="active", base=self.base))
        fresh = work.candidate(cases.case_dir(self.home, key))
        self.assertNotEqual(fresh, self.path)
        self.assertEqual((fresh / "scripts/native_dispatch.py").read_text(), "VALUE = 2\n")
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertFalse(self.sent)

    def test_controller_waits_for_green_after_restart_and_checks_the_live_grant(self):
        self.start()
        state, item = self.issue_context()
        cases.save(self.home / cases.JOURNAL, dict(scope=scope_digest(state), cases={self.key: self.case}))
        self.enterContext(patch("project_rsi.control", return_value=({}, None)))
        self.enterContext(patch("project_rsi.dispatch_state", return_value=(None, False)))
        deploy = self.enterContext(patch.object(cases, "deploy_patch", return_value="deployed"))
        cleanup = self.enterContext(patch.object(work, "cleanup"))
        rerun = self.enterContext(patch.object(push, "rerun_failed"))

        def scan(**report):
            case = cases.journal(self.home, state)["cases"][self.key]
            cases.apply_report(self.home, state, self.binding, lambda *a: item, self.key, case, report,
                               datetime.now(timezone.utc), lambda: None)
            return case

        self.assertEqual(scan(hold="paused")["status"], "waiting")
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(scan()["application"], "awaiting_ci")
        self.ci.return_value = dict(id=9, run_attempt=1, status="completed", conclusion="failure")
        self.assertEqual(scan()["application"], "awaiting_ci_retry")
        rerun.assert_called_once_with(9)
        self.green()
        self.binding["repair_push"] = False
        self.assertEqual(scan()["application"], "push_authorization_required")
        self.binding["repair_push"] = True
        self.binding["repair_push_epoch"] = "new"
        self.assertEqual(scan()["application"], "push_authorization_required")
        deploy.assert_not_called()
        cleanup.assert_not_called()
        self.binding["repair_push_epoch"] = "active"
        self.assertEqual(scan()["status"], "applied")
        self.assertEqual(self.sent, [self.tip()])
        deploy.assert_called_once()
        cleanup.assert_called_once()
        data = cases.journal(self.home, state)
        self.assertEqual(push.summaries(data)[0]["status"], "ci_passed")

    def test_remote_rollback_is_respected(self):
        self.publish()
        self.assertFalse(self.tick())
        with patch.object(push, "remote_head", return_value=self.base):
            self.assertFalse(self.tick())
        self.assertEqual(self.sent, [self.tip()])
        self.assertEqual(self.case["application"], "publication_blocked")

    def test_only_exact_verified_commit_is_pushed_and_delayed_ci_gates_deployment(self):
        sha = self.publish()
        self.git("tag", "-a", "unrelated", "-m", "local tag")
        self.git("config", "push.followTags", "true")
        self.assertFalse(self.tick())
        self.assertEqual(self.case["application"], "awaiting_ci")
        self.assertEqual(self.tip(), sha)
        self.assertEqual(work.git(self.remote, "tag"), "")
        with self.assertRaises(ValueError):
            push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.green()
        self.assertTrue(self.tick())
        push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.assertEqual(self.sent, [sha])
        self.advance_peer()
        with self.assertRaises(ValueError):
            push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.assertTrue(self.tick())
        self.assertEqual(self.sent, [sha])
        self.assertEqual(self.tip(), self.git("rev-parse", "main"))

    def test_unpublished_local_parent_unrelated_tip_and_wrong_push_url_are_blocked(self):
        (self.repo / "other").write_text("private change")
        self.git("add", "other")
        self.git("commit", "-m", "unpublished")
        self.publish()
        self.assertFalse(self.tick())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.tip(), self.base)
        self.assertEqual(self.case["application"], "publication_blocked")
        self.git("remote", "set-url", "--push", "origin", "https://example.invalid/other")
        with self.assertRaises(ValueError):
            push.remote_head(self.repo)

    def test_changed_or_revoked_publication_cannot_push(self):
        self.publish()
        self.binding.update(repair_push=False)
        self.assertFalse(self.tick())
        self.binding.update(repair_push=True)
        (self.path / "scripts/native_dispatch.py").write_text("VALUE = 3\n")
        self.assertFalse(self.tick())
        self.assertFalse(self.sent)
        self.ci.assert_not_called()

    def test_unrelated_remote_advance_is_integrated_and_retested(self):
        sha = self.publish()
        peer = self.advance_peer()
        self.green()
        with patch.object(cases, "recheck_snapshot", wraps=cases.recheck_snapshot) as verify:
            self.assertTrue(self.tick(), self.case["application"])
            verify.assert_called_once()
        new = self.tip()
        self.assertEqual(self.git("rev-list", "--parents", "-1", new).split(), [new, sha, peer])
        self.assertEqual(self.git("rev-parse", "main"), new)
        self.assertEqual(self.sent, [new])
        self.assertEqual((self.repo / "other.txt").read_text(), "other\n")

    def test_idle_node_pending_after_main_and_origin_advance_rechecks_without_republishing(self):
        original = self.publish()
        self.green()
        self.assertTrue(self.tick())
        next_tip = self.advance_peer()
        self.git("fetch", str(self.remote), "main")
        self.git("merge", "--ff-only", next_tip)
        with self.assertRaises(ValueError):
            push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.ci.return_value = None
        with patch.object(cases, "recheck_snapshot", wraps=cases.recheck_snapshot) as verify:
            self.assertFalse(self.tick())
            self.assertEqual(self.case["application"], "awaiting_ci")
            verify.assert_called_once()
        self.ci.assert_called_with(next_tip)
        self.green()
        self.assertTrue(self.tick())
        push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.assertEqual(self.case["push"]["original_commit"], original)
        self.assertEqual(self.case["push"]["commit"], next_tip)
        self.assertEqual(self.sent, [original])

    def test_interrupted_published_fast_forward_revalidates_again_before_deployment(self):
        original = self.publish()
        self.green()
        self.assertTrue(self.tick())
        tip = self.advance_peer()
        self.git("fetch", str(self.remote), "main")
        self.git("merge", "--ff-only", tip)
        with patch.object(cases, "recheck_snapshot", side_effect=ValueError("hold")):
            self.assertFalse(self.tick())
        self.assertEqual(work.git(self.path, "rev-parse", "HEAD"), tip)
        self.assertEqual(self.case["push"]["commit"], original)
        with self.assertRaises(ValueError):
            push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        with patch.object(cases, "recheck_snapshot", wraps=cases.recheck_snapshot) as verify:
            self.assertTrue(self.tick())
            verify.assert_called_once()
        self.ci.assert_called_with(tip)
        self.assertEqual(self.sent, [original])

    def test_local_only_advance_after_push_cannot_deploy_or_publish(self):
        original = self.publish()
        self.green()
        self.assertTrue(self.tick())
        self.git("commit", "--allow-empty", "-m", "local only")
        self.assertFalse(self.tick())
        self.assertEqual(self.case["application"], "publication_blocked")
        self.assertEqual(self.sent, [original])
        self.assertEqual(self.tip(), original)

    def publish_separated_edits(self, *, merge):
        """Prepare a peer change well outside the repair's context in the same blob."""
        rel = "scripts/native_dispatch.py"
        middle = "".join(f"# context {i}\n" for i in range(14))
        initial = "VALUE = 1\n" + middle + "OTHER = 1\n"
        (self.source / rel).write_text(initial)
        self.git("commit", "-am", "add unrelated section")
        self.git("push", str(self.remote), "main")
        self.base = self.tip()
        work.git(self.peer, "pull", "--ff-only", "origin", "main")
        self.start()
        (self.path / rel).write_text(initial.replace("VALUE = 1", "VALUE = 2"))
        original = cases.install_patch(self.home, {}, self.binding, self.case, self.root, lambda: None)["git_commit"]
        (self.peer / work.SKILL / rel).write_text(initial.replace("OTHER = 1", "OTHER = 3"))
        work.git(self.peer, "commit", "-am", "independent peer edit")
        if merge:
            work.git(self.peer, "fetch", str(self.repo), "main")
            work.git(self.peer, "merge", "--no-ff", "-m", "reviewed integration", original)
        work.git(self.peer, "push", "origin", "main")
        return original, self.tip(), rel

    def test_landed_same_file_checks_both_deltas_and_deploys_without_pushing(self):
        original, tip, rel = self.publish_separated_edits(merge=True)
        hashes = dict(self.case["push_contents"])
        # No verification or movement while the exact remote CI is outstanding.
        with patch.object(cases, "recheck_snapshot") as recheck:
            self.assertFalse(self.tick())
            recheck.assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), original)
        self.assertEqual(work.git(self.path, "rev-parse", "HEAD"), original)
        self.green()
        with patch.object(cases, "recheck_snapshot", wraps=cases.recheck_snapshot) as recheck:
            self.assertTrue(self.tick(), self.case["application"])
            recheck.assert_called_once()
        self.assertEqual(self.case["push_contents"], hashes)
        self.assertEqual(self.case["push"]["original_commit"], original)
        self.assertEqual(self.git("rev-parse", "main"), tip)
        self.assertEqual(self.tip(), tip)
        text = (self.source / rel).read_text()
        self.assertIn("VALUE = 2\n", text)
        self.assertIn("OTHER = 3\n", text)
        self.assertEqual(self.case["push"]["merged_contents"][rel], work.content_hashes({rel:text.encode()})[rel])
        push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        with patch.dict(self.case["push"]["merged_contents"], {rel: "0" * 64}):
            with self.assertRaisesRegex(ValueError, "整合回执"):
                push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.advance_peer()
        self.assertTrue(self.tick())
        self.assertEqual(self.case["push"]["original_commit"], original)
        self.assertIn(rel, self.case["push"]["merged_contents"])
        self.assertFalse(self.sent)

    def test_reviewed_merge_on_local_main_and_newer_remote_tip_never_repushes(self):
        original, merged, rel = self.publish_separated_edits(merge=True)
        self.git("fetch", str(self.remote), "main")
        self.git("merge", "--ff-only", merged)
        tip = self.advance_peer()
        self.green()
        with self.assertRaises(ValueError):
            push.before_deploy(self.binding, self.root, self.case, self.case["verified_release"])
        self.assertTrue(self.tick())
        self.assertEqual(self.case["push"]["original_commit"], original)
        self.assertEqual(self.case["push"]["commit"], tip)
        self.assertEqual(self.git("rev-parse", "main"), tip)
        self.assertEqual((self.source / rel).read_bytes(), (self.peer / work.SKILL / rel).read_bytes())
        self.assertFalse(self.sent)

    def test_unpublished_local_change_cannot_be_adopted_as_an_intermediate_tip(self):
        _, tip, _ = self.publish_separated_edits(merge=True)
        self.git("commit", "--allow-empty", "-m", "private")
        private = self.git("rev-parse", "main")
        self.green()
        self.assertFalse(self.tick())
        self.assertEqual(self.git("rev-parse", "main"), private)
        self.assertEqual(self.tip(), tip)
        self.assertFalse(self.sent)

    def test_landed_same_file_interrupted_recheck_retries_on_verified_tip(self):
        original, tip, _ = self.publish_separated_edits(merge=True)
        self.green()
        with patch.object(cases, "recheck_snapshot", side_effect=ValueError("interrupted")):
            self.assertFalse(self.tick())
        self.assertEqual(self.git("rev-parse", "main"), original)
        self.assertEqual(self.case["push"]["commit"], original)
        self.assertTrue(self.tick())
        self.assertEqual(self.case["push"]["commit"], tip)
        self.assertFalse(self.sent)

    def test_unmerged_same_file_requires_review_even_if_git_can_merge(self):
        original, tip, _ = self.publish_separated_edits(merge=False)
        self.green()
        self.assertFalse(self.tick())
        self.assertEqual(self.git("rev-parse", "main"), original)
        self.assertEqual(self.tip(), tip)
        self.ci.assert_not_called()
        self.assertFalse(self.sent)

    def test_landed_same_file_rejects_modified_repair_deleted_test_and_pin_drift(self):
        original, tip, rel = self.publish_separated_edits(merge=True)
        self.green()
        with patch.dict(self.case["push_contents"], {rel:"0"*64}):
            self.assertFalse(self.tick())
        path = self.peer / work.SKILL / rel
        path.write_text(path.read_text().replace("VALUE = 2", "VALUE = 9"))
        work.git(self.peer, "commit", "-am", "overwrite verified edit")
        work.git(self.peer, "push", "origin", "main")
        self.assertFalse(self.tick())
        work.git(self.peer, "restore", "--source", tip, "--", str(path))
        (self.peer / work.SKILL / "tests/test_rsi_new.py").unlink()
        work.git(self.peer, "commit", "-am", "drop regression")
        work.git(self.peer, "push", "origin", "main")
        self.assertFalse(self.tick())
        self.assertEqual(self.git("rev-parse", "main"), original)
        self.assertEqual(work.git(self.path, "rev-parse", "HEAD"), original)
        self.ci.assert_not_called()
        self.assertFalse(self.sent)

    def test_conflicting_remote_never_overwritten(self):
        sha = self.publish()
        peer = self.advance_peer(overlap=True)
        self.assertFalse(self.tick())
        self.assertEqual(self.tip(), peer)
        self.assertEqual(self.git("rev-parse", "main"), sha)
        self.assertEqual(self.sent, [])

    def test_lost_response_is_confirmed_without_repeating_push(self):
        sha = self.publish()
        real = push.push_exact
        def lost(repo, commit):
            real(repo, commit)
            raise subprocess.TimeoutExpired("git", 2)
        with patch.object(push, "push_exact", side_effect=lost):
            self.assertFalse(self.tick())
        self.assertEqual(self.sent, [sha])
        self.assertEqual(self.tip(), sha)
        self.green()
        self.assertTrue(self.tick())
        self.assertEqual(self.sent, [sha])

    def test_push_retry_has_a_bound_and_no_ci_or_cleanup_on_failure(self):
        self.publish()
        with patch.object(push, "push_exact", side_effect=RuntimeError("network")) as send:
            for _ in range(5):
                self.assertFalse(self.tick())
        self.assertEqual(send.call_count, push.MAX_PUSHES)
        self.assertEqual(self.case["application"], "push_exhausted")
        self.ci.assert_not_called()
        self.assertTrue(self.path.is_dir())
