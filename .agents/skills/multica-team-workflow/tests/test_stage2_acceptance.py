"""Cross-stage regressions use the same native handoff and receipt code as installed workers."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import env_isolation  # noqa: F401
import native_dispatch as dispatch
import native_verify as verify
import stage2_acceptance as stage2
import test_native_dispatch as di
import test_native_verify as vf
from verification_receipt import Receipt


class StageTwo(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = self.home / "work"
        self.work.mkdir()
        self.spec = self.home / "checks.json"
        self.spec.write_text(json.dumps(dict(executor="host", commands=[["pytest"]])))
        self.io = io = vf.FakeVerifyIO(self.work)
        fixture = vf.NativeVerifyTests()
        self.worker = fixture._make_verifier(io)
        self.worker.runtime_home = self.home
        self.ticket = "811.n8.verify." + vf.VER_ID
        self.claim, self.meta = fixture._seed_issue(io, stage=stage2.STAGE, ticket=self.ticket)
        self.claim.update(run_id="active", state="assigned")
        self.meta["mtw_native_claim"] = json.dumps(self.claim)
        for key in ("mtw_reviewed", "mtw_review_input", "mtw_tested", "mtw_candidate_files"):
            self.meta.pop(key, None)
        self.run = dict(id="active", agent_id=vf.VER_ID, status="running")
        io.runs[vf.ISSUE_ID].append(self.run)
        self.pr = dict(number=910, state="MERGED", headRefOid=vf.SHA_COMMIT, baseRefName=vf.BRANCH,
                       headRefName=self.meta["mtw_remote"], mergeCommit=dict(oid=vf.SHA_MERGED),
                       isCrossRepository=False)
        io.gh_state["pr_view"]["910"] = self.pr
        io.git_state["fetch_head"] = vf.SHA_MERGED
        self.checkout(vf.SHA_MERGED, vf.SHA_MERGED_TREE)

    def checkout(self, head, tree):
        self.io.git_state.update(head=head, tree=tree, head_tree=tree, branch="")

    def check(self):
        return self.worker.run_checks(checks_file=self.spec, evidence_dir=self.home / "evidence")

    def dual(self):
        self.io.git_state["fetch_head"] = vf.SHA_TIP
        self.io.git_state["diff_names"].update({
            vf.SHA_BASE + ".." + vf.SHA_COMMIT: ["src/edit.py"],
            vf.SHA_MERGED + ".." + vf.SHA_TIP: ["src/edit.py"],
        })
        self.assertEqual(self.worker.stage2_plan()["targets"], [vf.SHA_MERGED, vf.SHA_TIP])

    def test_plan_includes_human_native_platform_evidence_without_waiving_checks(self):
        original = self.io.cli
        human = dict(id="windows-evidence", issue_id=vf.ISSUE_ID, author_type="member",
                     content=f"Windows native: {vf.SHA_MERGED}; 15 tests OK, no skips",
                     created_at="2026-12-18T12:00:00Z")
        bots = [dict(id=f"bot-{i}", issue_id=vf.ISSUE_ID, author_type="agent", content="Later bot report",
                     created_at=f"2026-12-18T12:0{i}:00Z") for i in range(1, 7)]
        reads = []

        def cli(*args, **kwargs):
            if args[:3] == ("issue", "comment", "list"):
                reads.append(args)
                return [human, *bots]
            return original(*args, **kwargs)

        self.io.cli = cli
        result = self.worker.stage2_plan()
        self.assertEqual(result["outcome"], "ready")
        self.assertIn("逐文件隔离复跑", result["acceptance_retry"])
        self.assertIn("每个已验目标树", result["baseline_report_format"])
        record = next(t for t in result["threads"] if t["id"] == human["id"])
        self.assertTrue(record["human"])
        self.assertIn(vf.SHA_MERGED, record["preview"])
        self.assertEqual(len(reads), 1)
        self.assertLessEqual(len(result["threads"]), 4)
        self.assertGreater(result["older_threads"], 0)
        # A human statement is context, never a substitute for current check receipts.
        final = self.worker.finalize(tested_shas=vf.SHA_MERGED)
        self.assertEqual(final["reasons"], ["missing_or_stale_check_receipt"])
        self.assertIs(final["reported"], False)

    def test_plan_reads_no_comments_after_ownership_is_consumed(self):
        self.meta["mtw_consumed"] = self.ticket
        with patch("worker_context.recent_threads") as read:
            result = self.worker.stage2_plan()
        self.assertNotEqual(result["outcome"], "ready")
        read.assert_not_called()

    def test_unavailable_comments_are_explicit_without_changing_target_plan(self):
        original = self.io.cli

        def cli(*args, **kwargs):
            if args[:3] == ("issue", "comment", "list"):
                raise RuntimeError("Comment service unavailable")
            return original(*args, **kwargs)

        self.io.cli = cli
        result = self.worker.stage2_plan()
        self.assertEqual(result["outcome"], "ready")
        self.assertTrue(result["threads_unavailable"])
        self.assertEqual(result["targets"], [vf.SHA_MERGED])

    def test_task_recipes_require_current_target_check_receipt(self):
        self.worker.stage2_plan()
        with patch.object(self.worker, "_task_recipes", return_value=[dict(name="test")]) as loader:
            waiting = self.worker.stage2_target()
            self.assertNotIn("task_recipes", waiting)
            self.assertNotIn("pytest_supplement_guidance", waiting)
            loader.assert_not_called()
            self.assertTrue(self.check()["ok"])
            result = self.worker.stage2_target()
            self.assertEqual(result["task_recipes"], [dict(name="test")])
            self.assertIn("pytest-supplement TEST_FILE", result["pytest_supplement_guidance"])
            self.assertEqual(loader.call_args.args[2]["head"], vf.SHA_MERGED)
            self.meta["mtw_consumed"] = self.ticket
            loader.reset_mock()
            stale = self.worker.stage2_target()
            self.assertNotIn("task_recipes", stale)
            self.assertNotIn("pytest_supplement_guidance", stale)
            loader.assert_not_called()

    def test_real_dispatch_handoff_with_reclaimed_metadata_to_finalization(self):
        cfg, io = di.NativeDispatchTests()._merged_issue()
        item = io.issues["bug-same-tree"]
        meta = item["metadata"]
        review = verify.parse_published(meta["mtw_published"])["tested"]["review_chain"]
        meta.update(mtw_reviewed=review, mtw_review_input=review,
                    mtw_candidate_files=json.dumps(dict(candidate=meta["mtw_candidate"], files=["a"])))
        di.merge_trees(io, {"a": "a"}, {"a": "b"}, {"a": "c"}, {"a": "d"}, nested=True)
        worker = dispatch.NativeDispatcher(cfg, mode="dev", io=io)
        self.assertEqual(worker.run()["dispatched"], 1)
        self.assertIn(stage2.STAGE, dispatch.issue_labels(item))
        self.assertTrue({"mtw_reviewed", "mtw_review_input", "mtw_candidate_files"}.isdisjoint(meta))
        # Use the exact dispatched publication and ticket in the Verify I/O fixture.
        claim = json.loads(meta["mtw_native_claim"])
        self.assertEqual(claim["input"], meta["mtw_published"])
        for name in ("mtw_ticket", "mtw_pr", "mtw_candidate", "mtw_published", "mtw_merged", "mtw_native_claim"):
            self.meta[name] = meta[name]
        self.run["id"] = claim["run_id"]
        self.pr.update(number=905, headRefOid=di.SHA_COMMIT, mergeCommit={"oid": di.SHA_MERGED})
        self.io.gh_state["pr_view"]["905"] = self.pr
        self.io.git_state["commits"].update({
            di.SHA_COMMIT: dict(tree=di.SHA_TREE), di.SHA_MERGED: dict(tree="9"*40),
        })
        self.io.git_state["fetch_head"] = di.SHA_MERGED
        self.checkout(di.SHA_MERGED, "9"*40)
        self.assertEqual(self.worker.stage2_plan()["targets"], [di.SHA_MERGED])
        self.assertTrue(self.check()["ok"])
        result = self.worker.stage2_target()
        self.assertEqual((result["target"], result["tree"], result["reviewed_tree"]),
                         (di.SHA_MERGED, "9"*40, di.SHA_TREE))
        self.assertEqual(self.worker.finalize(tested_shas=di.SHA_MERGED)["outcome"], "passed")
        meta["mtw_verified"] = self.meta["mtw_verified"]
        self.assertEqual(worker._validate_dev_evidence(item, "verify", "passed", meta["mtw_ticket"],
                                                     stage2.STAGE, claim=claim)[1], None)
        with patch.dict(meta, mtw_published="stale"):
            self.assertIsNotNone(worker._validate_dev_evidence(item, "verify", "passed", meta["mtw_ticket"],
                                                             stage2.STAGE, claim=claim)[1])

    def test_real_git_uses_merged_then_renamed_tip_not_review_tree(self):
        remote = self.home / "upstream"
        remote.mkdir()
        def git(*args, cwd=remote):
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
                cwd=cwd, stderr=subprocess.PIPE).decode().strip()

        def commit(msg):
            git("add", ".")
            git("commit", "-m", msg)
            return git("rev-parse", "HEAD")

        git("init", "-b", vf.BRANCH)
        path = remote / "feature.txt"
        path.write_text("base\n")
        base = commit("base")
        git("switch", "-c", "reviewed")
        path.write_text("reviewed\n")
        head = commit("candidate")
        tree = git("rev-parse", "HEAD^{tree}")
        git("switch", vf.BRANCH)
        (remote / "upstream.txt").write_text("also required\n")
        commit("target moved")
        git("merge", "--no-ff", "-m", "merge", "reviewed")
        merged = git("rev-parse", "HEAD")
        path.rename(remote / "renamed.txt")
        tip = commit("rename reviewed file")
        git("init", "-b", "local", cwd=self.work)
        git("remote", "add", "origin", str(remote), cwd=self.work)
        self.io.git = verify.VerifyIO(workspace_id=vf.WS).git
        self.pr.update(headRefOid=head, mergeCommit={"oid": merged})
        self.meta["mtw_merged"] = "910:" + merged
        raw = self.meta["mtw_published"].replace(vf.SHA_BASE, base).replace(vf.SHA_COMMIT, head).replace(vf.SHA_TREE, tree)
        self.meta.update(mtw_published=raw, mtw_native_claim=json.dumps(dict(self.claim, input=raw)))
        self.meta.pop("mtw_candidate")
        self.assertEqual(self.worker.stage2_plan()["targets"], [merged, tip])
        self.enterContext(patch("isolated_qa.stage2_replay_for", return_value="example-replay"))
        for sha, filename in ((merged, "feature.txt"), (tip, "renamed.txt")):
            git("switch", "--detach", sha, cwd=self.work)
            self.assertTrue(self.check()["ok"])
            ctx = self.worker._load_context()
            with patch.object(verify, "NativeVerifier", return_value=self.worker):
                target, receipt = stage2.authorize_replay(
                    self.home, dict(self.worker.scope_cfg, tech_lead=vf.TECH_LEAD), ctx["issue"],
                    ctx["claim"], self.work, "example-replay")
            self.assertEqual(target["target"], sha)
            self.assertEqual(target["tree"], git("rev-parse", sha + "^{tree}"))
            self.assertNotEqual(target["tree"], tree)
            self.assertEqual((self.work / filename).read_text(), "reviewed\n")
            self.assertEqual((self.work / "upstream.txt").read_text(), "also required\n")
            key = target["replay"]
            stamp = receipt.update_replay(key, phase="begin", binding={})
            receipt.update_replay(key, phase="tested", binding={}, expected=stamp)
            receipt.update_replay(key, phase="confirm", binding={})
        self.assertEqual(self.worker.finalize(tested_shas=merged + "," + tip)["outcome"], "passed")

    def test_missing_or_conflicting_publication_cannot_be_repaired_by_an_old_preflight(self):
        for change in (dict(mtw_merged=""), dict(mtw_merged="914:"+vf.SHA_MERGED), dict(mtw_pr="909"),
                       dict(mtw_published="wrong"), dict(mtw_candidate="unrelated"), dict(mtw_human_action="stop"),
                       dict(mtw_native_handoff="busy"), dict(mtw_merged="910:"+vf.SHA_TIP)):
            with self.subTest(change=change), patch.dict(self.meta, change):
                self.assertEqual(self.worker.stage2_plan()["outcome"], "human")
                self.assertNotIn("mtw_native_preflight", self.meta)
        self.meta.pop("mtw_candidate")
        self.assertEqual(self.worker.stage2_plan()["outcome"], "ready")
        self.assertTrue(self.check()["ok"])
        for change in (dict(number=911), dict(isCrossRepository=True), dict(state="OPEN"), dict(baseRefName="other"),
                       dict(headRefName="other"), dict(headRefOid=vf.SHA_TIP), dict(mergeCommit=None)):
            with self.subTest(change=change), patch.dict(self.pr, change):
                self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        with patch.dict(self.meta, mtw_merged="910:"+vf.SHA_TIP):
            self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        self.assertNotIn("mtw_verified", self.meta)

    def test_plan_cannot_omit_a_required_tip_or_substitute_a_different_commit(self):
        self.dual()
        pf = json.loads(self.meta["mtw_native_preflight"])
        for changes in (dict(targets=[vf.SHA_MERGED]), dict(targets=[vf.SHA_TIP, vf.SHA_MERGED]),
                        dict(targets=[vf.SHA_MERGED, vf.SHA_MERGED]),
                        dict(tip=vf.SHA_TIP2, targets=[vf.SHA_MERGED, vf.SHA_TIP2]),
                        dict(ticket="other"), dict(agent="other"), dict(commit=vf.SHA_TIP)):
            with self.subTest(changes=changes), patch.dict(
                    self.meta, mtw_native_preflight=json.dumps(dict(pf, **changes))):
                self.assertFalse(self.check()["ok"])
                self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        with patch.dict(self.io.git_state["commits"][vf.SHA_COMMIT], tree=vf.SHA_MERGED_TREE):
            self.assertEqual(self.worker.stage2_plan()["reasons"], ["published_tree_mismatch"])

    def test_target_matches_the_current_detached_checkout_and_active_run(self):
        self.dual()
        self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        self.checkout(vf.SHA_TIP, vf.SHA_TREE)
        self.assertFalse(self.check()["ok"])
        self.checkout(vf.SHA_MERGED, vf.SHA_MERGED_TREE)
        self.assertTrue(self.check()["ok"])
        target = self.worker.stage2_target()
        self.assertEqual((target["index"], target["target"]), (1, vf.SHA_MERGED))
        self.assertNotEqual(target["reviewed_tree"], target["tree"])
        for changes in (dict(branch="main"), dict(unstaged_clean=False), dict(untracked="local.py"),
                        dict(tree=vf.SHA_TREE), dict(merge=vf.SHA_BASE), dict(head=vf.SHA_TIP2)):
            with self.subTest(changes=changes), patch.dict(self.io.git_state, changes):
                self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        with patch.dict(self.run, status="completed"):
            self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        with patch.dict(self.meta, mtw_native_claim=json.dumps(dict(self.claim, input="old"))):
            self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        self.checkout(vf.SHA_TIP, vf.SHA_TREE)
        self.assertTrue(self.check()["ok"])
        self.assertEqual(self.worker.stage2_target()["index"], 2)
        self.assertEqual(self.worker.stage2_target()["target"], vf.SHA_TIP)
        incomplete = self.worker.finalize(tested_shas=vf.SHA_MERGED)
        self.assertEqual(incomplete["outcome"], "human")
        self.assertIs(incomplete["reported"], False)
        self.assertNotIn("mtw_result", self.meta)
        self.assertEqual(self.worker.finalize(tested_shas=vf.SHA_MERGED+","+vf.SHA_TIP)["outcome"], "passed")

    def test_required_replay_cannot_skip_the_first_target_or_reuse_its_proof(self):
        self.enterContext(patch("isolated_qa.stage2_replay_for", return_value="example-replay"))
        self.dual()
        self.assertTrue(self.check()["ok"])
        first = self.worker.stage2_target()["replay"]
        self.checkout(vf.SHA_TIP, vf.SHA_TREE)
        self.assertIn("missing_stage2_replay", self.check()["reasons"])
        self.checkout(vf.SHA_MERGED, vf.SHA_MERGED_TREE)
        receipt = Receipt(self.worker, self.worker._load_context())
        proof = dict(run="active", lease="current")
        def mark(key):
            stamp = receipt.update_replay(key, phase="begin", binding=proof)
            receipt.update_replay(key, phase="tested", binding=proof, expected=stamp)
        mark(first)
        with self.assertRaises(ValueError):
            receipt.update_replay(first, phase="confirm", binding=dict(proof, lease="old"))
        receipt.update_replay(first, phase="confirm", binding=proof)
        self.checkout(vf.SHA_TIP, vf.SHA_TREE)
        self.assertTrue(self.check()["ok"])
        second = self.worker.stage2_target()["replay"]
        self.assertNotEqual(first, second)
        with self.assertRaises(ValueError):
            mark(first)
        mark(second)
        shas = vf.SHA_MERGED + "," + vf.SHA_TIP
        incomplete = self.worker.finalize(tested_shas=shas)
        self.assertIn("missing_stage2_replay", incomplete["reasons"])
        self.assertIs(incomplete["reported"], False)
        receipt.update_replay(second, phase="confirm", binding=proof)
        self.assertTrue(self.check()["ok"])  # retrying TIP drops only that target's supplemental proof
        self.assertIn("missing_stage2_replay", self.worker.finalize(tested_shas=shas)["reasons"])
        mark(second)
        receipt.update_replay(second, phase="confirm", binding=proof)
        self.assertEqual(self.worker.finalize(tested_shas=shas)["outcome"], "passed")

    def test_receipt_invalidated_if_ownership_or_logs_change_during_replay(self):
        self.enterContext(patch("isolated_qa.stage2_replay_for", return_value="example-replay"))
        self.worker.stage2_plan()
        self.assertTrue(self.check()["ok"])
        key = self.worker.stage2_target()["replay"]
        receipt = Receipt(self.worker, self.worker._load_context())
        stamp = receipt.update_replay(key, phase="begin", binding={})
        receipt.reset()
        self.assertTrue(self.check()["ok"])
        with patch.dict(self.meta, mtw_native_preflight="invalid"):
            self.assertEqual(self.worker.stage2_target()["outcome"], "human")
        log, _ = receipt.read()[0]["logs"][0]
        Path(log).write_text("changed")
        with self.assertRaises(ValueError):
            receipt.update_replay(key, phase="tested", binding={}, expected=stamp)
        self.assertEqual(self.worker.stage2_target()["outcome"], "human")
