"""Task recipes follow trusted scope, candidate and native acceptance gates."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import isolated_qa as iq
import native_verify as nv
import verify_recipes as recipes
import test_native_verify as vf


class RecipeContracts(unittest.TestCase):
    def test_supplement_timeout_overrides_success_receipt_written_before_exit(self):
        def stalled_exit(command, **kwargs):
            receipt = Path(command[command.index("_pytest-child") + 1])
            receipt.write_text('{"exit_code":0,"collected":1,"counts":{"passed":1}}', encoding="utf8")
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with patch.object(subprocess, "run", stalled_exit), patch.object(sys, "stdout", io.StringIO()) as output:
            code = recipes._supplement_cli(["tests/test_example.py"])
        self.assertEqual(code, 124)
        self.assertEqual(json.loads(output.getvalue()), {"exit_code": 124, "error": "pytest_timeout"})

    def test_portrait_recipe_requires_exact_review_and_no_extra_paths(self):
        item = dict(id=recipes.PORTRAIT_ISSUE, identifier="DOKI-521")
        cand = dict(base=recipes.PORTRAIT_BASE, tree=recipes.PORTRAIT_TREE)
        def select(issue=item, stage="mtw:verify:stage-1", candidate=cand, paths=recipes.PORTRAIT_FILES):
            return recipes.select(iq.DOKI, "dev", issue, stage, candidate, paths=paths)
        recipe, = select()
        self.assertIn("capturePortrait", recipe["instructions"])
        self.assertIn("320×568", recipe["instructions"])
        self.assertNotIn("__SCRIPTS__", recipe["instructions"])
        self.assertFalse(select(issue=dict(item, id="other")))
        self.assertFalse(select(candidate=dict(cand, tree="c"*40)))
        self.assertFalse(select(candidate=dict(cand, base="d"*40)))
        self.assertFalse(select(stage="mtw:verify:stage-2"))
        self.assertFalse(select(paths=(*recipes.PORTRAIT_FILES, "backend/app/main.py")))

    def test_portrait_member_verifier_is_bound_to_the_installation(self):
        import json
        import os
        import doki_candidate
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MULTICA_AGENT_ID="verify"):
            root = Path(tmp).resolve()
            base = dict(workspace="ws", project="p", owner="user", set_id="s",
                        installation_mode="member", repo_dir=str(root))
            (root / "set.json").write_text(json.dumps(base))
            state = dict(base, repository=iq.DOKI, branch="dev",
                         agents=[dict(role="Verifybot", agent_id="verify")])
            manifest = root / "local-node-test.json"
            manifest.write_text(json.dumps(state))
            saved = doki_candidate.member_state(root)
            self.assertEqual(saved["verify"], ["verify"])
            self.assertNotIn("control_issue", saved)
            from native_contract import control_description, scope_digest
            from project_rsi import scoped
            scope = scope_digest(saved)
            ctrl = dict(workspace_id="ws", project_id="p", id="ctrl", status="cancelled",
                        description=control_description(scope),
                        metadata=dict(mtw_native_scope=scope, mtw_dispatcher_id="dispatcher"))
            claim = dict(dispatch_wake=dict(control="ctrl", agent="dispatcher", lane="dev"))
            bound = doki_candidate.bind_member_control(saved, claim, lambda *args: ctrl)
            self.assertTrue(scoped(dict(id=recipes.PORTRAIT_ISSUE, workspace_id="ws", project_id="p",
                                        metadata=dict(mtw_native_scope=scope)), bound))
            for bad in (dict(id="other"), dict(workspace_id="other"), dict(project_id="other"),
                        dict(metadata=dict(ctrl["metadata"], mtw_dispatcher_id="other"))):
                with self.assertRaises(ValueError):
                    doki_candidate.bind_member_control(saved, claim, lambda *args: dict(ctrl, **bad))
            with self.assertRaises(ValueError):
                doki_candidate.bind_member_control(saved, {}, lambda *args: ctrl)
            self.assertNotIn("private detail", doki_candidate.diagnostic(KeyError("private detail")))
            with patch.dict(os.environ, MULTICA_AGENT_ID="dev"):
                with self.assertRaises(ValueError):
                    doki_candidate.member_state(root)
            for change in (dict(project="foreign"), dict(installation_mode="admin"), dict(branch="main")):
                manifest.write_text(json.dumps(dict(state, **change)))
                with self.assertRaises(ValueError):
                    doki_candidate.member_state(root)

    def test_generic_worker_has_no_specific_cases_and_keeps_native_gates(self):
        text = instructions.template("multica-verifybot-gatekeeper")
        for specific in ("DOKI-330", "DOKI-321", "openCandidateQA", "openDoki321CandidatePlay", "verifyDoki330PinnedDraft"):
            self.assertNotIn(specific, text)
        for required in ("task_recipes", "stop_immediately", "finalize", "report-failure", "标准检查"):
            self.assertIn(required, text)
        self.assertLess(len(text), 4500)

    def test_pinned_recipes_match_uuid_base_tree_scope_and_stage(self):
        for iid, base, tree, name, stages in (
                (iq.DOKI_330_ISSUE, iq.DOKI_330_BASE, iq.DOKI_330_TREE, "verifyDoki330PinnedDraft", ("stage-1", "stage-2")),
                (iq.DOKI_321_ISSUE, iq.DOKI_321_BASE, iq.DOKI_321_TREE, "openDoki321CandidatePlay", ("stage-1",))):
            args = [iq.DOKI, "dev", dict(id=iid), "mtw:verify:" + stages[0], dict(base=base, tree=tree)]
            for stage in stages:
                result, = recipes.select(*[args[0], args[1], args[2], "mtw:verify:" + stage, args[4]])
                self.assertIn(name, result["instructions"])
                self.assertNotIn("__SCRIPTS__", result["instructions"])
            for index, other in ((0, "github.com/other/repo"), (1, "main"),
                                 (2, dict(id="other", identifier="DOKI-330", title=name, description=name)),
                                 (3, "mtw:verify:ci"), (3, "mtw:verify:deliver"),
                                 (4, dict(base="f"*40, tree=tree)), (4, dict(base=base, tree="e"*40))):
                changed = list(args)
                changed[index] = other
                self.assertEqual(recipes.select(*changed), [])
        self.assertEqual(recipes.select(iq.DOKI, "dev", dict(id=iq.DOKI_321_ISSUE), "mtw:verify:stage-2",
                                        dict(base=iq.DOKI_321_BASE, tree=iq.DOKI_321_TREE)), [])

    def test_media_requires_actual_changed_paths_and_original_draft(self):
        item = dict(id="other", description="私有草稿「QA · draft」（槽位 1，稿件指纹前十位 `123456789a`）")
        candidate = dict(base="a"*40, tree="b"*40)
        paths = ["frontend/src/app/ui/playtest-media/route.ts", "frontend/src/lib/playtest-media.ts"]
        def select(**changes):
            return recipes.select(iq.DOKI, "dev", changes.get("issue", item), "mtw:verify:stage-1",
                                  candidate, paths=changes.get("paths", paths))
        self.assertEqual(select()[0]["name"], "doki-candidate-media")
        for changed in (dict(paths=[]), dict(paths=paths[:1]), dict(paths=paths+["backend/app/auth.py"]),
                        dict(issue=dict(item, description="openCandidateQA CORS"))):
            self.assertEqual(select(**changed), [])

    def test_preflight_loads_only_after_native_gates_and_empty_for_other_projects(self):
        fixture = vf.NativeVerifyTests()
        with tempfile.TemporaryDirectory() as tmp:
            io = vf.FakeVerifyIO(tmp)
            fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket="500.n5.verify." + vf.VER_ID)
            worker = fixture._make_verifier(io)
            ready = worker.preflight()
            self.assertEqual(ready["task_recipes"], [])
            guidance = ready["pytest_supplement_guidance"]
            self.assertIn("pytest-supplement TEST_FILE", guidance)
            self.assertIn("仅留结构化回执和退出码", guidance)
            self.assertIn((Path(nv.__file__).parent / "verify_recipes.py").as_posix(), guidance)
            io.issues[vf.ISSUE_ID]["assignee_id"] = "other"
            with patch.object(worker, "_task_recipes") as loader:
                result = worker.preflight()
            self.assertNotIn("task_recipes", result)
            self.assertNotIn("pytest_supplement_guidance", result)
            self.assertNotIn("acceptance_retry", result)
            self.assertNotIn("baseline_report_format", result)
            loader.assert_not_called()

    def test_native_handoff_binds_recipe_to_ticket_candidate_and_actual_target(self):
        fixture = vf.NativeVerifyTests()
        worker = fixture._make_verifier(vf.FakeVerifyIO("unused"))
        worker.repository = iq.DOKI
        candidate = nv.parse_candidate(f"100.n1.dev.a:{iq.DOKI_330_BASE}:{iq.DOKI_330_BASE}:-:-:{iq.DOKI_330_TREE}")
        ctx = dict(issue=dict(id=iq.DOKI_330_ISSUE), stage="mtw:verify:stage-2", ticket="ticket", worktree="unused")
        for head, tree in (("a"*40, "b"*40), ("c"*40, "d"*40)):
            recipe, = worker._task_recipes(ctx, candidate, dict(head=head, tree=tree))
            self.assertEqual((recipe["ticket"], recipe["candidate"], recipe["target"], recipe["tree"]),
                             ("ticket", candidate["raw"], head, tree))


if __name__ == "__main__":
    unittest.main()
