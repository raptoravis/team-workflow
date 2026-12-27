import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup
import issue_workspace
import setup_workflow as setup
from issue_workspace import (
    MARKER,
    MAX_BRANCH,
    MAX_NAME,
    issue_path,
    needs_english_slug,
    validate_record,
    workspace_names,
    workspace_policy,
)
import test_workflow

ISSUE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


class IssueWorkspace(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workflow.Isolation()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.repo = self.fixture.repo
        with patch.object(setup, "load_checks", return_value=(None, [["python", "-V"]])):
            self.config = setup.install(self.fixture.args, preview=True)
        self.policy = workspace_policy(self.repo, self.config, setup.common(self.repo))

    def record(self, issue=ISSUE):
        return dict(version=1,scope=self.policy['scope'],issue=issue,path=str(issue_path(self.policy,issue)),
                    common_dir=self.policy['common_dir'],daemon_id='machine',dev_runtime_id='dev-runtime',
                    branch='mtw/issue-'+issue,base_sha=setup.git(self.repo,'rev-parse','HEAD'),state='prepared')

    def create(self, issue=ISSUE, base=None):
        record=self.record(issue)
        if base is not None:
            record["base_sha"] = base
        path=issue_path(self.policy,issue)
        path.parent.mkdir(parents=True,exist_ok=True)
        setup.git(self.repo,'worktree','add','-b',record['branch'],str(path),record['base_sha'])
        return record,path

    def test_renderer_gives_three_roles_the_same_policy_and_keeps_qa_separate(self):
        policies=[]
        for node in self.config['agents']:
            text=node['preview_instructions']
            if node['role']=='QAbot':
                self.assertNotIn(MARKER,text.splitlines())
                continue
            self.assertIn(MARKER,text.splitlines())
            self.assertEqual(text.splitlines().count("MTW_NATIVE_PRECOMMIT 2"), 1)
            if node["role"] in ("Devbot", "Reviewbot"):
                self.assertIn("git write-tree", text)
                self.assertIn("mtw_candidate=D:BASE:HEAD:MERGE:REMOTE:TREE", text)
            if node["role"] == "Devbot":
                self.assertIn("git merge --no-ff --no-commit", text)
                self.assertNotIn("mtw_result=TICKET:published", text)
                self.assertNotIn("git commit", text)
            if node["role"] == "Reviewbot":
                self.assertIn("git diff --cached BASE", text)
                self.assertNotIn("确认PR 为非草稿", text)
            if node["role"] == "Verifybot":
                self.assertIn("MTW_NATIVE_CI_POLICY 1", text.splitlines())
                self.assertIn("MTW_NATIVE_PY_VERIFY 1", text.splitlines())
                self.assertNotIn("git commit", text)
                self.assertNotIn("gh pr merge", text)
                for action in ("preflight", "run-checks", "deliver", "ci", "stage2-plan", "finalize"):
                    self.assertIn("--action " + action, text)
            self.assertEqual(node['workspace_mode'],'issue-shared')
            policy=json.loads(next(x.removeprefix('MTW_ISSUE_WORKSPACE ') for x in text.splitlines() if x.startswith('MTW_ISSUE_WORKSPACE ')))
            self.assertEqual(policy,node['issue_workspace_policy'])
            policies.append(policy)
            self.assertNotIn('__ISSUE_WORKSPACE_POLICY__',text)
            if node['role']=='Verifybot':
                record = dict(self.record(), state="ready")
                self.assertEqual(validate_record(record, policy, ISSUE, "machine"), issue_path(policy, ISSUE))
                for other in (node["working_directory"], str(self.repo.parent / "verify-copy")):
                    with self.assertRaises(ValueError):
                        validate_record(dict(record, path=other), policy, ISSUE, "machine")
        self.assertTrue(all(p==self.policy for p in policies))

    def test_reuse_cannot_orphan_an_existing_issue_worktree(self):
        record, path = self.create()
        args = self.fixture.args
        args.previous = self.config
        args.worktree_root = str(self.repo.parent / "alternate")
        with patch.object(setup, "load_checks", return_value=(None, [["python", "-V"]])):
            with self.assertRaisesRegex(ValueError, "worktree_root"):
                setup.install(args, preview=True)
        self.assertEqual(validate_record(record, self.policy, ISSUE, "machine"), path)
        self.assertTrue(path.is_dir())
        self.assertFalse(Path(args.worktree_root).exists())

    def test_readable_names_survive_title_edits_and_regressions(self):
        issue = dict(id=ISSUE, identifier="BMTX-79", title="mtw:[bug] 登录页 / Locale: ../Switch.lock?")
        self.assertTrue(needs_english_slug(issue["title"]))
        names = workspace_names(issue)
        name = "bmtx-79-locale-switch-lock"
        self.assertEqual(names, dict(directory=name, branch="mtw/" + name, remote="fix/" + name))
        translated = workspace_names(issue, slug="BMTX-79 Login Page Locale Switch Lock")
        translated_name = "bmtx-79-login-page-locale-switch-lock"
        self.assertEqual(
            translated,
            dict(directory=translated_name, branch="mtw/" + translated_name, remote="fix/" + translated_name),
        )
        path = issue_path(self.policy, ISSUE, name=translated_name, identifier="BMTX-79")
        record = dict(self.record(), path=str(path), branch=translated["branch"])
        path.parent.mkdir(parents=True, exist_ok=True)
        setup.git(self.repo, "worktree", "add", "-b", translated["branch"], str(path), record["base_sha"])
        self.assertEqual(setup.git(path, "branch", "--show-current"), translated["branch"])
        setup.git(path, "check-ref-format", "--branch", translated["remote"])
        self.assertEqual(validate_record(record, self.policy, ISSUE, "machine", identifier="BMTX-79"), path)
        issue["title"] = "Changed"
        self.assertEqual(workspace_names(issue, record), translated)
        regression = workspace_names(issue, record, after_pr="12")
        self.assertEqual(regression, dict(directory=translated_name, branch="mtw/" + translated_name + "-after-12",
                                          remote="fix/" + translated_name + "-after-12"))
        record["branch"] = regression["branch"]
        self.assertEqual(workspace_names(issue, record, after_pr="12"), regression)
        self.assertEqual(workspace_names(issue, self.record())["remote"], "fix/issue-" + ISSUE)
        # Existing legacy Chinese workspace records remain valid for in-flight delivery and cleanup.
        legacy_path = issue_path(self.policy, ISSUE, name="bmtx-79-登录页-cors", identifier="BMTX-79", allow_legacy_cjk=True)
        legacy_record = dict(self.record(), path=str(legacy_path), branch="mtw/bmtx-79-登录页-cors")
        self.assertEqual(workspace_names(issue, legacy_record)["remote"], "fix/bmtx-79-登录页-cors")
        self.assertEqual(validate_record(legacy_record, self.policy, ISSUE, "machine", identifier="BMTX-79"), legacy_path)
        with self.assertRaises(ValueError):
            issue_path(self.policy, ISSUE, name="bmtx-79-登录页-cors", identifier="BMTX-79")
        with self.assertRaises(ValueError):
            workspace_names(issue, record, slug="override-not-allowed")
        for bad in (dict(record, issue=OTHER), dict(record, path=str(path.parent / "bmtx-790-other")),
                    dict(record, branch="mtw/" + translated_name + "/other"), dict(record, branch="mtw/other")):
            with self.assertRaises(ValueError):
                workspace_names(issue, bad)

    def test_name_bounds_and_identifier_fallback(self):
        issue = dict(id=ISSUE, identifier="BMTX-79", title=".../💡")
        self.assertFalse(needs_english_slug(issue["title"]))
        self.assertFalse(needs_english_slug("mtw:[bug] Fix login — CORS"))
        self.assertEqual(workspace_names(issue)["directory"], "bmtx-79")
        issue["title"] = "Fix after 12"
        self.assertNotEqual(workspace_names(issue)["branch"], "mtw/bmtx-79-fix-after-12")
        with self.assertRaises(ValueError):
            workspace_names(issue, after_pr="../other")
        issue["title"] = "文" * 200
        self.assertTrue(needs_english_slug(issue["title"]))
        self.assertEqual(workspace_names(issue)["directory"], "bmtx-79")
        self.assertNotEqual(workspace_names(issue), workspace_names(dict(issue, identifier="BMTX-80")))
        # Single long ASCII token is truncated to MAX_NAME (76) so branch/remote <= 80.
        issue["title"] = "a" * 200
        bounded = workspace_names(issue)
        self.assertEqual(len(bounded["directory"]), MAX_NAME)
        self.assertEqual(len(bounded["branch"]), MAX_BRANCH)
        self.assertEqual(len(bounded["remote"]), MAX_BRANCH)
        # Multi-word English slug trims cleanly at hyphen boundaries within the 80-char branch limit.
        long_slug = "v3 npc free input quote or preauth failure reopen dialogue stale line retained after close"
        word_bounded = workspace_names(dict(id=ISSUE, identifier="BMTX-111"), slug=long_slug)
        self.assertTrue(word_bounded["directory"].isascii())
        self.assertLessEqual(len(word_bounded["directory"]), MAX_NAME)
        self.assertLessEqual(len(word_bounded["branch"]), MAX_BRANCH)
        self.assertLessEqual(len(word_bounded["remote"]), MAX_BRANCH)
        self.assertTrue(word_bounded["directory"].endswith("-stale"))
        reg_bounded = workspace_names(dict(id=ISSUE, identifier="BMTX-111"), slug=long_slug, after_pr="123")
        self.assertLessEqual(len(reg_bounded["branch"]), MAX_BRANCH)
        self.assertLessEqual(len(reg_bounded["remote"]), MAX_BRANCH)
        self.assertTrue(reg_bounded["branch"].endswith("-after-123"))
        for bad_slug in ("登录页优化", "fix-登录", "!!!", "bmtx-79"):
            with self.assertRaises(ValueError):
                workspace_names(dict(id=ISSUE, identifier="BMTX-79"), slug=bad_slug)
        # CLI outputs canonical JSON and rejects Chinese slugs.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            issue_workspace.main(["--issue", ISSUE, "--identifier", "BMTX-109",
                                  "--slug", "optimize-export-pipeline-catalog-size"])
        self.assertEqual(
            json.loads(out.getvalue()),
            dict(
                directory="bmtx-109-optimize-export-pipeline-catalog-size",
                branch="mtw/bmtx-109-optimize-export-pipeline-catalog-size",
                remote="fix/bmtx-109-optimize-export-pipeline-catalog-size",
            ),
        )
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            issue_workspace.main(["--issue", ISSUE, "--identifier", "BMTX-109", "--slug", "优化导出体积"])
        self.assertEqual(exc.exception.code, 1)
        issue.update(identifier="../outside", title="Fix Login")
        self.assertEqual(workspace_names(issue)["directory"], "task-111111111111-fix-login")
        self.assertNotEqual(workspace_names(issue), workspace_names(dict(issue, id=OTHER)))

    def test_each_issue_has_a_stable_separate_path_and_branch(self):
        first,path=self.create()
        second,other=self.create(OTHER)
        self.assertNotEqual(path,other)
        self.assertNotEqual(first['branch'],second['branch'])
        self.assertEqual(validate_record(first,self.policy,ISSUE,'machine'),path)
        self.assertEqual(issue_path(self.policy,ISSUE),path)
        (path/'private-draft.txt').write_text('one issue only',encoding='utf-8')
        self.assertFalse((other/'private-draft.txt').exists())

    def test_review_and_verify_see_same_uncommitted_tree_and_detect_changes(self):
        record, path = self.create()
        record["state"] = "ready"
        fix = path / "candidate.txt"
        fix.write_text("v1", encoding="utf-8")
        setup.git(path, "add", "--", fix.name)
        tree = setup.git(path, "write-tree")
        for role in ("review", "verify", "deliver"):
            with self.subTest(role=role):
                shared = validate_record(record, self.policy, ISSUE, "machine")
                self.assertEqual(setup.git(shared, "rev-parse", "HEAD"), record["base_sha"])
                self.assertEqual(setup.git(shared, "write-tree"), tree)
                self.assertEqual(setup.git(shared, "diff", "--cached", "--name-only", record["base_sha"]), fix.name)
                self.assertEqual(setup.git(shared, "diff", "--exit-code"), "")
        fix.write_text("v2", encoding="utf-8")
        self.assertEqual(setup.git(path, "write-tree"), tree)
        with self.assertRaises(RuntimeError):
            setup.git(path, "diff", "--exit-code")
        setup.git(path, "add", "--", fix.name)
        self.assertNotEqual(setup.git(path, "write-tree"), tree)

    def test_divergent_merge_stays_uncommitted_through_review_and_verify(self):
        upstream = setup.git(self.repo, "rev-parse", "HEAD")
        record,path=self.create(base=setup.git(self.repo, "rev-parse", "HEAD^"))
        (path/'issue-fix.txt').write_text('fixed',encoding='utf-8')
        setup.git(path,'add','issue-fix.txt')
        setup.git(path,'-c','user.name=Fixture','-c','user.email=fixture@example.test','commit','-m','fixture fix')
        head=setup.git(path,'rev-parse','HEAD')
        record['state']='ready'
        before=setup.git(self.repo,'worktree','list','--porcelain')
        with self.assertRaises(RuntimeError):
            setup.git(path, "merge-base", "--is-ancestor", upstream, head)
        setup.git(path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                  "merge", "--no-ff", "--no-commit", upstream)
        merged_tree = setup.git(path, "write-tree")
        self.assertNotEqual(merged_tree, setup.git(path, "rev-parse", "MERGE_HEAD^{tree}"))
        for role in ("review", "verify"):
            with self.subTest(role=role):
                shared = validate_record(record, self.policy, ISSUE, "machine")
                self.assertEqual(setup.git(shared, "branch", "--show-current"), record["branch"])
                self.assertEqual(setup.git(shared, "rev-parse", "HEAD"), head)
                self.assertEqual(setup.git(shared, "rev-parse", "MERGE_HEAD"), upstream)
                self.assertEqual(setup.git(shared, "diff", "--cached", "--name-only", upstream), "issue-fix.txt")
                self.assertEqual(setup.git(shared, "write-tree"), merged_tree)
                self.assertEqual(setup.git(shared, "diff", "--exit-code"), "")
                self.assertEqual(setup.git(shared, "ls-files", "-u"), "")
        self.assertEqual(setup.git(self.repo,'worktree','list','--porcelain'),before)

    def test_post_merge_can_detach_and_return_to_clean_issue_branch(self):
        record, path = self.create()
        record["state"] = "ready"
        verify = validate_record(record, self.policy, ISSUE, "machine")
        for rev in ("HEAD^", record["base_sha"]):
            setup.git(verify, "checkout", "--detach", rev)
            self.assertEqual(setup.git(verify, "status", "--porcelain"), "")
        setup.git(path, "switch", record["branch"])
        self.assertEqual(setup.git(path, "rev-parse", "HEAD"), record["base_sha"])

    def test_workspace_path_separator_equivalence_is_windows_only(self):
        same = issue_workspace.same_workspace_path
        self.assertTrue(same(r"D:\repo\.git", "D:/repo/.git"))
        self.assertTrue(same(r"\\server\share\dir", "//server/share/dir"))
        self.assertFalse(same(r"/tmp/a\b", "/tmp/a/b"))
        self.assertFalse(same(r"D:\repo", "D:/other/../repo"))
        self.assertFalse(same(r"D:\repo", "D:/Repo"))
        self.assertFalse(same(None, "D:/repo"))

    def test_record_drift_wrong_machine_and_path_injection_are_rejected(self):
        record=self.record()
        for field,value in (('issue',OTHER),('scope','other'),('path',str(self.repo)),('common_dir','other'),
                            ('daemon_id','other-machine'),('branch','mtw/other'),('branch',None),
                            ('base_sha','0'*40),('state','unknown'),('dev_runtime_id',False)):
            with self.subTest(field=field,value=value),self.assertRaises(ValueError):
                validate_record(dict(record,**{field:value}),self.policy,ISSUE,'machine')
        for issue in ('../escape',ISSUE.upper().replace('1','A',1),None):
            with self.subTest(issue=issue),self.assertRaises(ValueError):
                issue_path(self.policy,issue)

    def test_dirty_shared_files_are_preserved_when_checkout_would_overwrite_them(self):
        record,path=self.create()
        tracked=path/'issue-fix.txt'
        tracked.write_text('committed',encoding='utf-8')
        setup.git(path,'add','issue-fix.txt')
        setup.git(path,'-c','user.name=Fixture','-c','user.email=fixture@example.test','commit','-m','fixture fix')
        tracked.write_text('uncommitted work',encoding='utf-8')
        with self.assertRaises(RuntimeError):
            setup.git(path,'checkout','--detach',record['base_sha'])
        self.assertEqual(tracked.read_text(encoding='utf-8'),'uncommitted work')
        self.assertEqual(setup.git(path,'branch','--show-current'),record['branch'])

    def test_cleanup_blocks_instead_of_leaving_shared_issue_worktrees_untracked(self):
        record,path=self.create()
        with self.assertRaisesRegex(ValueError,'Shared per-Issue worktrees remain'):
            cleanup.local_paths(self.config,self.config['agents'])
        self.assertTrue(path.is_dir())
        self.assertEqual(setup.git(path,'branch','--show-current'),record['branch'])
