import contextlib
import io
import itertools
import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import dispatch_runtime as runtime
import instructions
import work_handoff


class HandoffContract(unittest.TestCase):
    def test_verify_failure_checklists_are_validated_before_loading_any_ticket(self):
        import native_verify

        args = ("--workspace ws --project project --issue i --ticket t --agent a --tech-lead lead "
                "--repository org/repo --branch topic --action report-failure --outcome").split()
        cases = (("reject", []), ("regression", []), ("retry", ["--checklist-file", "x"]),
                 ("human", ["--checklist-file", "x"]))
        for outcome, flags in cases:
            with self.subTest(outcome=outcome), patch.object(native_verify, "NativeVerifier") as ctor, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as stop:
                    native_verify.main(args + [outcome] + flags)
                self.assertEqual(stop.exception.code, 2)
                self.assertIn("--checklist-file", err.getvalue())
                ctor.assert_not_called()

    def test_invalid_submissions_do_not_even_query_ownership(self):
        for role, result, args in (
            ("dev", "pass", {}),
            ("review", "blocked", {}),
            ("review", "fail", {}),
            ("qa", "done", dict(qa_retry_reason="version_drift")),
            ("scan", "pass", {}),
            ("qa", "done", dict(base="a"*40)),
            ("qa", "retry", dict(expected_tree="a"*40)),
            ("review", "approved", dict(base="a"*40)),
            ("dev", "fail", dict(expected_tree="c"*40)),
            ("review", "reject", {}),
            ("dev", "review", {}),
            ("scan", "verify", {}),
            ("testcase", "review", {}),
        ):
            with self.subTest(role=role, result=result, args=args):
                api = Mock(side_effect=AssertionError("unexpected I/O"))
                with self.assertRaises(ValueError):
                    runtime.worker_submit(api, "i", "t", role, "a", result, **args)
                api.assert_not_called()

    def test_grants_survive_render_and_revocation_is_detectable(self):
        from node_refresh import grants

        for name in ("multica-scanbot-catalog", "multica-testbot-suite"):
            template = instructions.template(name)
            fields = {k: k.lower() for k in instructions.TOKEN.findall(template)}
            with self.subTest(name=name):
                allow = grants(instructions.render(template, dict(fields, NODE="node", PUBLISH="allow")))
                deny = grants(instructions.render(template, dict(fields, NODE="node", PUBLISH="deny")))
                self.assertTrue(allow and deny)
                self.assertNotEqual(allow, deny)

    def test_wrong_action_flags_cannot_fall_through_to_wake_or_preflight(self):
        base = "--workspace ws --issue i --ticket t".split()
        for action, flag in (("wake", "--outcome done"), ("wake", "--known-handoff ref"), ("wake", "--status ready"),
                             ("preflight", "--base b"), ("preflight", "--qa-restart-safe"),
                             ("preflight", "--review-input c"), ("preflight", "--acceptance-file x"),
                             ("submit", "--known-handoff ref"), ("submit", "--acceptance-file x")):
            with self.subTest(action=action, flag=flag), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_code:
                    required = [] if action == "wake" else ["--role", "qa", "--agent", "a"]
                    if action == "submit":
                        required.extend(["--outcome", "done"])
                    runtime.parse_worker_args(base + ["--action", action] + required + flag.split())
                self.assertEqual(exit_code.exception.code, 2)
        self.assertEqual(runtime.parse_worker_args(base).action, "wake")

    def test_publish_matrix(self):
        for role, outcome in itertools.product(("scan", "testcase", "dev", "qa", "review", "issue"),
                                                ("review", "verify")):
            if work_handoff.PUBLISH_OUTCOMES.get(role) == outcome:
                self.assertTrue(runtime.validate_submission(role, outcome, base="b"))
            else:
                with self.assertRaises(ValueError):
                    runtime.validate_submission(role, outcome, base="b")

    def test_generated_publishers_parse_as_their_own_role(self):
        import dev_checks
        import worker_context

        names = {"dev": "multica-devbot-fixer", "scan": "multica-scanbot-catalog",
                 "testcase": "multica-testbot-suite"}
        for role, name in names.items():
            with self.subTest(role=role):
                template = instructions.template(name)
                fields = {k: k.lower() for k in instructions.TOKEN.findall(template)}
                body = instructions.render(template, dict(fields, NODE="agent", SCRIPTS="/kit folder"))
                commands = [shlex.split(line) for line in body.splitlines() if line.startswith('python "/kit folder/')]
                check, = [args for _, entry, *args in commands if entry == "/kit folder/dev_checks.py"]
                checks = dev_checks.build_parser().parse_args(check)
                self.assertEqual((checks.issue, checks.ticket, checks.evidence_dir), ("ISSUE_UUID", "TICKET", "EVIDENCE"))
                if role == "dev":
                    continue
                context, = [worker_context.parse_args(args) for _, entry, *args in commands
                            if entry == "/kit folder/worker_context.py"]
                preflight, parsed = [runtime.parse_worker_args(args) for _, entry, *args in commands
                                     if entry == "/kit folder/dispatch_runtime.py"]
                self.assertEqual((preflight.action, preflight.role, context.role), ("preflight", role, role))
                self.assertEqual((preflight.agent, context.issue), (parsed.agent, checks.issue))
                self.assertEqual((parsed.action, parsed.role, parsed.outcome, parsed.base),
                                 ("submit", role, work_handoff.PUBLISH_OUTCOMES[role], "BASE"))
                self.assertTrue(runtime.validate_submission(parsed.role, parsed.outcome, base=parsed.base))
