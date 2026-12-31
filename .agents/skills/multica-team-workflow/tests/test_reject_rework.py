import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import candidate_patch  # noqa: E402
import general_control as ops  # noqa: E402
import human_guidance  # noqa: E402
import native_contract as contract  # noqa: E402
from native_autopilots import rule_specs  # noqa: E402
from test_general_control import Control  # noqa: E402

TEMPLATES = SCRIPTS.parent / "templates"


class AttemptGrant(unittest.TestCase):
    def test_final_reject_escalates_until_an_administrator_grants_one_more_attempt(self):
        self.assertEqual(contract.transition("verify", "reject", 2, stage="mtw:verify:stage-1")["action"], "human")
        granted = contract.transition("verify", "reject", 2, stage="mtw:verify:stage-1", grant=1)
        self.assertEqual((granted["action"], granted["attempts"], granted["status"]), ("handoff", 3, "todo"))
        self.assertEqual(contract.transition("verify", "reject", 3, stage="mtw:verify:stage-1", grant=1)["action"], "human")

    def test_grant_is_bounded_and_ignores_malformed_values(self):
        for raw, expected in ((None, 0), ("", 0), ("x", 0), ("-4", 0), ("1", 1), ("9", contract.ATTEMPT_GRANT_MAX)):
            with self.subTest(raw=raw):
                self.assertEqual(contract.attempt_grant({contract.ATTEMPT_GRANT_KEY: raw}), expected)
        # The largest stored count must still fit the registered attempt labels (0-3).
        top = contract.transition("dev", "fail", 2, grant=99)
        self.assertEqual(top["attempts"], 3)
        self.assertIn(f"mtw:attempt:{top['attempts']}", contract.WORKFLOW_LABELS)

    def test_grant_never_changes_non_failure_results(self):
        self.assertEqual(contract.transition("review", "outdated", 2, stage="mtw:review:pending", grant=1)["attempts"], 2)
        self.assertEqual(contract.transition("verify", "reject", 2, grant=1)["action"], "human")  # no stage


class Guidance(unittest.TestCase):
    def test_rejected_review_and_verify_point_to_rework_and_other_stops_keep_the_generic_path(self):
        ticket = "1.n.verify.a"
        meta = dict(mtw_consumed=ticket, mtw_ticket=ticket)
        for reason in ("transition_human:verify:reject", "transition_human:review:reject"):
            with self.subTest(reason=reason):
                body = human_guidance.render(meta, ticket, reason)
                self.assertIn("--rework", body)
                self.assertIn("MTW_REWORK", body)
                self.assertIn("--grant-attempts 1", body)
        for reason in ("transition_human:verify:regression", "failure_budget_exhausted"):
            with self.subTest(reason=reason):
                self.assertNotIn("--rework", human_guidance.render(meta, ticket, reason))


class Templates(unittest.TestCase):
    def read(self, name):
        return (TEMPLATES / name).read_text(encoding="utf-8")

    def test_dev_rework_must_cover_the_whole_failure_class(self):
        text = self.read("multica-devbot-fixer.tmpl")
        self.assertIn("覆盖矩阵", text)
        self.assertIn("复合赋值", text)

    def test_verify_stage_one_preflight_carries_the_one_round_failure_protocol(self):
        import native_verify
        self.assertIn("邻近变异探测", native_verify.FAILURE_PROTOCOL)
        self.assertIn("全部失败合并成一份报告", native_verify.FAILURE_PROTOCOL)
        # The role text itself must stay inside its size budget, so the rule is not duplicated there.
        self.assertNotIn("邻近变异探测", self.read("multica-verifybot-gatekeeper.tmpl"))

    def test_review_sends_semantic_drift_back_without_spending_the_failure_budget(self):
        text = self.read("multica-reviewbot-reviewer.tmpl")
        self.assertIn("语义漂移", text)
        self.assertIn("报 outdated", text)


def git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=check,
                          env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                                   GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull))


class CandidatePatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "base")
        self.base = git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def stage(self, files):
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        git(self.repo, "add", "-A")
        return git(self.repo, "write-tree").stdout.strip()

    def test_exported_patch_restores_the_exact_staged_tree_on_a_clean_checkout(self):
        tree = self.stage({"a.txt": "one\ntwo\n", "dir/b.bin": bytes(range(256)), "c.py": "print(1)\n"})
        info = candidate_patch.export(self.base, tree, self.repo, Path(self.tmp.name) / "out")
        patch_bytes = Path(info["path"]).read_bytes()
        self.assertEqual(info["files"], 3)
        self.assertEqual(info["tree"], tree)
        import hashlib
        self.assertEqual(hashlib.sha256(patch_bytes).hexdigest(), info["sha256"])
        clean = Path(self.tmp.name) / "clean"
        git(Path(self.tmp.name), "clone", "-q", str(self.repo), str(clean))
        git(clean, "checkout", "-q", self.base)
        git(clean, "apply", "--index", "--binary", info["path"])
        self.assertEqual(git(clean, "write-tree").stdout.strip(), tree)
        self.assertIn(info["sha256"], candidate_patch.describe(info))

    def test_credentials_env_files_and_oversized_changes_are_never_exported(self):
        cases = {
            "secret_like": {"k.txt": "-----BEGIN " + "RSA PRIVATE KEY-----\nabc\n"},
            "secret_like ": {"cfg.py": "api" + "_key = \"" + "abcdefghijklmnop" + "\"\n"},
            "env_file": {"sub/.env.local": "A=1\n"},
        }
        for expected, files in cases.items():
            with self.subTest(expected=expected):
                git(self.repo, "reset", "-q", "--hard", self.base)
                git(self.repo, "clean", "-qfd")
                tree = self.stage(files)
                with self.assertRaises(candidate_patch.Skipped) as ctx:
                    candidate_patch.export(self.base, tree, self.repo)
                self.assertEqual(ctx.exception.reason, expected.strip())
        git(self.repo, "reset", "-q", "--hard", self.base)
        git(self.repo, "clean", "-qfd")
        tree = self.stage({"big.txt": "x" * 4096 + "\n"})
        with self.assertRaises(candidate_patch.Skipped) as ctx:
            candidate_patch.export(self.base, tree, self.repo, max_bytes=1024)
        self.assertEqual(ctx.exception.reason, "too_large")

    def test_best_effort_reports_a_reason_instead_of_raising(self):
        tree = self.stage({"a.txt": "changed\n"})
        info, reason = candidate_patch.best_effort(self.base, tree, self.repo, dest_dir=Path(self.tmp.name) / "o")
        self.assertIsNone(reason)
        self.assertTrue(Path(info["path"]).is_file())
        self.assertEqual(candidate_patch.best_effort(self.base, tree, self.repo, env={"MTW_CANDIDATE_PATCH": "0"}),
                         (None, "disabled"))
        self.assertEqual(candidate_patch.best_effort("bad", tree, self.repo), (None, "invalid_ref"))
        self.assertEqual(candidate_patch.best_effort(self.base, self.base, self.repo), (None, "empty"))
        missing, why = candidate_patch.best_effort("0" * 40, tree, Path(self.tmp.name) / "missing")
        self.assertIsNone(missing)
        self.assertTrue(why)

    def test_dev_handoff_comment_carries_the_patch_and_never_blocks_on_a_refusal(self):
        import dispatch_runtime as runtime
        tree = self.stage({"a.txt": "two\n"})
        candidate = ":".join(("1.n.dev.d", self.base, self.base, "-", "-", tree))
        attachments = []
        with patch.object(os, "getcwd", return_value=str(self.repo)):
            body = runtime._attach_candidate_patch(candidate, "评论", attachments)
        self.assertEqual(len(attachments), 1)
        self.assertIn(tree, body)
        tree2 = self.stage({"x.txt": "-----BEGIN " + "PRIVATE KEY-----\n"})
        refused = []
        with patch.object(os, "getcwd", return_value=str(self.repo)):
            body = runtime._attach_candidate_patch(":".join(("1.n.dev.d", self.base, self.base, "-", "-", tree2)), "评论", refused)
        self.assertEqual(refused, [])
        self.assertIn("候选补丁未导出（secret_like）", body)

    def test_comment_posting_adds_attachment_flags_only_when_there_is_a_patch(self):
        import dispatch_runtime as runtime
        calls = []

        def cli(*args, stdin=None):
            calls.append(args)
            return dict(id="c")
        runtime.post_worker_comment(cli, "i", "body", {})
        runtime.post_worker_comment(cli, "i", "body", {}, ["/tmp/p.patch"])
        self.assertEqual(calls[0], ("issue", "comment", "add", "i", "--content-stdin"))
        self.assertEqual(calls[1], ("issue", "comment", "add", "i", "--content-stdin", "--attachment", "/tmp/p.patch",
                                    "--allow-external-file"))


class Rework(Control):
    """Administrator rework of a consumed Verify rejection that exhausted the failure budget."""

    def setUp(self):
        super().setUp()
        self.args.rework = True
        self.args.grant_attempts = 1
        self.args.unblock, self.args.evidence = "P-1", "e"
        self.state.update(autopilot_id="dev-ap", verify=["verify"])
        self.state["embedded"].update(qa_origin_agent_ids=[], issue_origin_agent_ids=["issue"])
        (self.home / "native.json").write_text(json.dumps(self.state))
        spec = rule_specs(self.state)["dev"]
        self.ap.update(id="dev-ap", title=spec["title"], description=spec["prompt"])
        self.vticket = "1.nonce.verify.verify"
        self.tree = "b" * 40
        self.candidate = ":".join(("2.n.dev.dev", "a" * 40, "a" * 40, "-", "-", self.tree))
        reviewed = "3.n.review.review:" + self.candidate
        self.item.update(status="blocked", creator_id="issue")
        self.item["labels"] = [self.item["labels"][1], *[dict(name=s, id="id-" + s) for s in
                               ("mtw:source:issuebot", "mtw:type:feature", "mtw:verify:stage-1", "mtw:attempt:2")]]
        self.item["metadata"].update(
            mtw_result=self.vticket + ":reject", mtw_ticket=self.vticket, mtw_consumed=self.vticket,
            mtw_candidate=self.candidate, mtw_review_input=reviewed, mtw_reviewed=reviewed,
            mtw_native_claim=json.dumps(dict(ticket=self.vticket, role="verify", agent="verify",
                                             stage="mtw:verify:stage-1", input=reviewed, run_id="r")))
        self.evidence["content"] = "决定返工\nMTW_REWORK " + self.tree

    def api_with_metadata_set(self, *args):
        if args[:3] == ("issue", "metadata", "set") and args[3] == self.item["id"]:
            self.writes.append(args)
            self.item["metadata"][args[5]] = args[-1]
            self.item["revision"] += 1
            return None
        reply = self.api(*args)
        if args[:2] == ("issue", "runs"):
            reply[0]["agent_id"] = "verify"
        return reply

    def run_manage(self, apply=False):
        self.args.apply = apply
        return ops.manage(self.home, self.args, self.api_with_metadata_set)

    def test_rework_returns_to_dev_grants_one_attempt_and_releases_the_label_last(self):
        plan = self.run_manage()
        self.assertEqual(plan["plan"]["resume_status"], "todo")
        self.assertEqual(plan["plan"]["rework"]["grant"], 1)
        self.assertFalse(self.writes)
        self.args.confirm = plan["confirm"]
        self.assertEqual(self.run_manage(True)["result"], "awaiting_dispatch")
        meta = self.item["metadata"]
        names = ops.labels(self.item)
        self.assertEqual(self.item["status"], "todo")
        self.assertIsNone(self.item["assignee_id"])
        self.assertNotIn("mtw:verify:stage-1", names)
        self.assertNotIn("mtw:need-human", names)
        self.assertIn("mtw:attempt:2", names)  # the failure count is kept, only the budget is extended
        self.assertEqual(meta[contract.ATTEMPT_GRANT_KEY], "1")
        self.assertEqual(meta["mtw_next"], self.vticket + "||" + self.candidate)
        self.assertEqual(self.writes[-1][:3], ("issue", "label", "remove"))
        self.assertEqual(self.writes[-1][-1], "human")
        self.assertEqual(contract.transition("verify", "reject", 2, stage="mtw:verify:stage-1",
                                             grant=contract.attempt_grant(meta))["action"], "handoff")

    def test_rework_without_grant_keeps_the_budget_unchanged(self):
        self.args.grant_attempts = 0
        self.args.confirm = self.run_manage()["confirm"]
        self.run_manage(True)
        self.assertNotIn(contract.ATTEMPT_GRANT_KEY, self.item["metadata"])

    def test_rework_needs_explicit_confirmation_of_the_candidate_tree_by_an_administrator(self):
        for content, author in (("决定返工", "lead"), ("MTW_REWORK " + "c" * 40, "lead"), ("MTW_REWORK " + self.tree, "sender")):
            with self.subTest(content=content, author=author):
                self.evidence.update(content=content, author_id=author)
                with self.assertRaises(ValueError):
                    self.run_manage()
        self.assertFalse(self.writes)

    def test_rework_refuses_changed_delivered_or_unrelated_handoffs(self):
        for update in (dict(mtw_delivery="published"), dict(mtw_published="x"), dict(mtw_result="1.nonce.verify.verify:human")):
            with self.subTest(update=update), patch.dict(self.item["metadata"], update):
                with self.assertRaises(ValueError):
                    self.run_manage()
        self.item["labels"] = [lab for lab in self.item["labels"] if lab["name"] != "mtw:verify:stage-1"]
        with self.assertRaises(ValueError):
            self.run_manage()
        self.assertFalse(self.writes)

    def test_state_change_after_preview_stops_before_any_write(self):
        self.args.confirm = self.run_manage()["confirm"]
        self.item["revision"] += 1
        with self.assertRaises(ValueError):
            self.run_manage(True)
        self.assertFalse(self.writes)

    def test_rework_flag_is_rejected_without_evidence_or_with_a_bad_grant(self):
        for argv in (["--state-dir", "x", "--unblock", "P-1", "--rework"],
                     ["--state-dir", "x", "--unblock", "P-1", "--grant-attempts", "1", "--evidence", "e"],
                     ["--state-dir", "x", "--unblock", "P-1", "--rework", "--evidence", "e", "--grant-attempts", "2"]):
            with self.subTest(argv=argv), patch.object(sys, "argv", ["general_control.py", *argv]):
                with self.assertRaises(SystemExit) as ctx:
                    ops.main()
                self.assertNotEqual(ctx.exception.code, 0)


# Reuse only the Control fixture: the inherited Control tests must not run again under this fixture.
for _name in [n for n in dir(Control) if n.startswith("test_") and n not in vars(Rework)]:
    setattr(Rework, _name, None)
del Control

if __name__ == "__main__":
    unittest.main()
