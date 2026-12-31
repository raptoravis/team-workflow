"""Execution declarations fail closed and survive authoritative intake handoffs."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import execution_environment as environment
import external_intake
import finding_intake
import intake_handoff
import issue_intake
import native_contract as contract
import test_unified_intake as fixtures


def profile(os_name="windows", python="3.12.1", tools=("git",)):
    return dict(version=1, os=os_name, python=python, tools=list(tools))


def declaration(**constraints):
    return environment.requirement_marker(dict(version=1, **constraints))


class ExecutionEnvironmentTests(unittest.TestCase):
    def test_windows_and_macos_requirements_reject_the_other_platform(self):
        for required, observed in (("windows", "macos"), ("macos", "windows")):
            with self.subTest(required=required):
                requirements = dict(version=1, os=[required])
                self.assertEqual(environment.missing(requirements, profile(required)), [])
                self.assertEqual(environment.missing(requirements, profile(observed)),
                                 [f"os: requires {required}; observed {observed}"])

    def test_requirements_are_explicit_not_inferred_from_prose_paths_or_hostname(self):
        for description in (None, "", "Windows 需要验证；python >=3.12；git 缺失", "C:\\repo\\test_windows.py",
                            "/Users/windows/dev/project", "Windows-host on macos"):
            with self.subTest(description=description):
                self.assertEqual(environment.read_requirements(dict(description=description)), {})
        self.assertEqual(environment.read_requirements({}), {})

    def test_no_requirements_accept_even_unknown_or_invalid_capabilities(self):
        for caps in ({}, None, {"os": "windows"}, {"version": 2}):
            with self.subTest(caps=caps):
                self.assertEqual(environment.missing({}, caps), [])

    def test_unknown_or_malformed_profile_never_claims_a_required_capability(self):
        required = dict(version=1, os=["windows"], python_min="3.12", tools=["git", "node"])
        for caps in ({}, None, {"os": "windows"}, profile("freebsd"), dict(profile(), tools=["not-a-tool"])):
            with self.subTest(caps=caps):
                self.assertEqual(environment.missing(required, caps), [
                    "os: requires windows; observed unknown",
                    "python: requires >=3.12; observed unknown",
                    "tool: requires git; environment unknown",
                    "tool: requires node; environment unknown",
                ])

    def test_python_comparison_is_numeric_and_zero_pads_missing_patch(self):
        for required, observed, satisfied in (("3.9", "3.10.0", True), ("3.10", "3.9.9", False),
                                             ("3.12", "3.12.0", True), ("3.12.1", "3.12", False),
                                             ("3.12.9", "3.12.10", True), ("3.15", "3.14.99", False)):
            with self.subTest(required=required, observed=observed):
                reasons = environment.missing(dict(version=1, python_min=required), profile(python=observed))
                self.assertEqual(not reasons, satisfied)

    def test_tool_absence_is_reported_in_stable_name_order(self):
        required = dict(version=1, tools=["node", "git", "docker"])
        self.assertEqual(environment.missing(required, profile(tools=["git"])),
                         ["tool: requires docker; unavailable", "tool: requires node; unavailable"])
        self.assertEqual(environment.missing(required, profile(tools=["git", "node", "docker"])), [])

    def test_requirement_roundtrip_canonicalizes_set_order_without_mutation(self):
        required = dict(version=1, os=["windows", "linux"], tools=["node", "git"], python_min="3.12")
        line = environment.requirement_marker(required)
        self.assertEqual(line, 'MTW_EXECUTION_REQUIREMENTS {"os":["linux","windows"],"python_min":"3.12",'
                               '"tools":["git","node"],"version":1}')
        parsed = environment.read_requirements(dict(description="验收\r\n" + line + "\r\n结束"))
        self.assertEqual(parsed, dict(version=1, os=["linux", "windows"], tools=["git", "node"], python_min="3.12"))
        self.assertEqual(required["os"], ["windows", "linux"])
        self.assertEqual(required["tools"], ["node", "git"])

    def test_empty_unknown_and_malformed_requirement_schemas_are_rejected(self):
        invalid = ({}, {"version": 1}, {"version": True, "os": ["windows"]}, {"version": 2, "os": ["windows"]},
                   {"version": 1, "os": "windows"}, {"version": 1, "os": []},
                   {"version": 1, "os": ["Windows"]}, {"version": 1, "os": ["windows", "windows"]},
                   {"version": 1, "tools": []}, {"version": 1, "tools": ["python"]},
                   {"version": 1, "tools": ["git", "git"]}, {"version": 1, "tools": ["/usr/bin/git"]},
                   {"version": 1, "tools": ["git --version"]}, {"version": 1, "tools": [1]},
                   {"version": 1, "python_min": 3.12}, {"version": 1, "python_min": "3.12rc1"},
                   {"version": 1, "python_min": "3.12; echo secret"}, {"version": 1, "python_min": "3"},
                   {"version": 1, "os": ["windows"], "hostname": "private"})
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                environment.requirement_marker(value)

    def test_duplicate_and_malformed_requirement_lines_fail_closed(self):
        line = declaration(os=["windows"])
        invalid = (line + "\n" + line, line + "\n" + declaration(os=["macos"]),
                   "MTW_EXECUTION_REQUIREMENTS", 'MTW_EXECUTION_REQUIREMENTS{"version":1,"os":["windows"]}',
                   'MTW_EXECUTION_REQUIREMENTS {"version":1,', line + " trailing prose",
                   'MTW_EXECUTION_REQUIREMENTS {"version":1,"version":1,"os":["windows"]}',
                   'MTW_EXECUTION_REQUIREMENTS {"version":1,"os":["windows"]} {}',
                   "MTW_EXECUTION_REQUIREMENTS " + " " * 4097 + "{}", line + " " * 4097)
        for text in invalid:
            with self.subTest(text=text[:100]), self.assertRaises(ValueError):
                environment.read_requirements(dict(description=text))

    def test_fenced_examples_are_not_declarations_including_malformed_examples(self):
        example = declaration(os=["windows"])
        for opening, closing in (("```json", "```"), ("~~~~text", "~~~~~"), ("   ```", "   ```")):
            text = opening + "\n" + example + "\nMTW_EXECUTION_REQUIREMENTS invalid\n" + closing
            with self.subTest(opening=opening):
                self.assertEqual(environment.read_requirements(dict(description=text)), {})
                live = declaration(os=["macos"])
                self.assertEqual(environment.read_requirements(dict(description=text + "\n" + live)),
                                 dict(version=1, os=["macos"]))
        self.assertEqual(environment.read_requirements(dict(description="```\n" + example)), {})

    def test_shorter_or_different_fence_does_not_expose_an_example(self):
        text = "````json\n```\n" + declaration(os=["windows"]) + "\n~~~~\n````"
        self.assertEqual(environment.read_requirements(dict(description=text)), {})

    def test_handoff_carrier_drafts_do_not_constrain_the_carrier_but_extract_intact(self):
        items = [dict(id="win", kind="bug", title="Windows 验收"),
                 dict(id="mac", kind="testcase", title="macOS 验收")]
        bodies = ["复现\n" + declaration(os=["windows"]), "验收\n" + declaration(os=["macos"])]
        sections = []
        for item, body in zip(items, bodies):
            sections.extend([f"<!-- MTW_INTAKE_DRAFT {item['id']} -->",
                             f"## [{item['kind']}] {item['title']}", body,
                             f"<!-- /MTW_INTAKE_DRAFT {item['id']} -->"])
        carrier = "\n".join(sections)
        self.assertEqual(environment.read_requirements(dict(description=carrier)), {})
        for item, body in zip(items, bodies):
            with self.subTest(draft=item["id"]):
                extracted = intake_handoff._extract_explorebot_draft_body(carrier, item)
                self.assertEqual(extracted, body)
                self.assertEqual(environment.read_requirements(dict(description=extracted)),
                                 environment.read_requirements(dict(description=body)))
        own = declaration(tools=["git"])
        self.assertEqual(environment.read_requirements(dict(description=carrier + "\n" + own)),
                         dict(version=1, tools=["git"]))

    def test_unclosed_or_mismatched_draft_container_cannot_hide_requirements(self):
        marker = declaration(os=["windows"])
        for closing in ("", "\n<!-- /MTW_INTAKE_DRAFT other -->"):
            text = "<!-- MTW_INTAKE_DRAFT draft -->\n" + marker + closing
            with self.subTest(closing=closing):
                self.assertEqual(environment.read_requirements(dict(description=text)),
                                 dict(version=1, os=["windows"]))

    def test_inline_marker_mention_is_not_a_declaration(self):
        self.assertEqual(environment.read_requirements(dict(description="格式示例 `" + declaration(os=["windows"]) + "`")), {})

    def test_capabilities_roundtrip_and_missing_marker(self):
        value = profile(tools=["node", "git"])
        normalized = profile(tools=["git", "node"])
        line = environment.environment_marker(value)
        self.assertEqual(environment.read_capabilities("说明\n" + line), normalized)
        self.assertEqual(environment.validate_capabilities(value), normalized)
        self.assertEqual(value["tools"], ["node", "git"])
        self.assertEqual(environment.read_capabilities("无环境声明"), {})
        self.assertEqual(environment.validate_capabilities({}), {})
        with self.assertRaises(ValueError):
            environment.environment_marker({})

    def test_nonempty_capability_profiles_must_be_complete_and_exact(self):
        invalid = (None, [], {"version": 1}, {"os": "windows"}, dict(profile(), version=True),
                   dict(profile(), os="unknown"), dict(profile(), python=3.12),
                   dict(profile(), python="3.12.0rc1"), dict(profile(), tools=["git", "git"]),
                   dict(profile(), tools=["secret-tool"]), dict(profile(), hostname="private"))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                environment.validate_capabilities(value)
        self.assertEqual(environment.validate_capabilities(profile(tools=[])), profile(tools=[]))

    def test_malformed_duplicate_and_fenced_capability_markers(self):
        line = environment.environment_marker(profile())
        for text in (line + "\n" + line, "MTW_EXECUTION_ENVIRONMENT invalid", "MTW_EXECUTION_ENVIRONMENT {}",
                     "MTW_EXECUTION_ENVIRONMENT", line + " trailing", "MTW_EXECUTION_ENVIRONMENT " + " " * 4097):
            with self.subTest(text=text[:100]), self.assertRaises(ValueError):
                environment.read_capabilities(text)
        self.assertEqual(environment.read_capabilities("```text\n" + line + "\n```"), {})

    def test_local_probe_records_only_actual_interpreter_and_allowlisted_availability(self):
        for platform, expected in (("win32", "windows"), ("darwin", "macos"), ("linux", "linux")):
            with self.subTest(platform=platform), patch.object(environment.sys, "platform", platform), \
                    patch.object(environment.sys, "version_info", (3, 15, 2, "final", 0)), \
                    patch.object(environment.shutil, "which", side_effect=lambda tool: "C:/private/git.exe" if tool == "git" else None) as which:
                caps = environment.local_capabilities()
                self.assertEqual(caps, profile(expected, "3.15.2"))
                self.assertEqual(which.call_args_list, [call(name) for name in environment.TOOL_NAMES])
                self.assertNotIn("private", environment.environment_marker(caps))
        with patch.object(environment.sys, "platform", "freebsd"), patch.object(environment.shutil, "which") as which:
            self.assertEqual(environment.local_capabilities(), {})
            which.assert_not_called()


class IntakeExecutionRequirementsTests(unittest.TestCase):
    def test_malformed_declarations_are_rejected_before_any_intake_writes(self):
        body = "复现\nMTW_EXECUTION_REQUIREMENTS not-json"
        cli = Mock()
        for submit in (
            lambda: issue_intake.create(cli, "p", "s", "mtw:[bug] broken", body),
            lambda: finding_intake.submit(cli, "p", "s", "ctrl", "qa", "snapshot", "broken", body),
            lambda: intake_handoff.stage_finding(cli, project="p", scope="s", issue_id="source", ticket="t",
                                                 agent="qa", kind="bug", title="broken", description=body),
            lambda: intake_handoff.submit_as_issuebot(cli, project="p", scope="s", kind="bug", title="broken",
                                                     body=body, agent="issue"),
            lambda: intake_handoff.publish_issuebot(cli, "new", "s", {"mtw:source:issuebot": "label"},
                                                    initial=dict(description=body)),
        ):
            with self.assertRaises(ValueError):
                submit()
            cli.assert_not_called()
        with patch.object(issue_intake, "manual_origin", return_value=dict(version=1, scope="s", agent="issue", run="run", owner="user")):
            with self.assertRaises(ValueError):
                issue_intake.create_manual(cli, "w", "p", "s", "mtw:[bug] broken", body)
        cli.assert_not_called()

    def test_external_intake_rejects_malformed_requirements_before_signing(self):
        item = dict(id="source", description="MTW_EXECUTION_REQUIREMENTS {}")
        cli = Mock(return_value=item)
        cfg = dict(issuebot_agent=dict(id="issue", runtime_id="runtime"), workspace="w", project="p",
                   repository="github.com/org/repo", branch="main", issue_origin_agent_ids=["issue"])
        cfg["native_scope"] = contract.scope_digest(cfg)
        with patch.object(external_intake, "eligible", return_value=True), self.assertRaises(external_intake.IntakeRejected):
            external_intake._source(cli, cfg, {}, "source", "bug")
        self.assertEqual(cli.call_args_list, [call("issue", "get", "source")])

    def _source(self, body, *, comment=False):
        fixture = fixtures.UnifiedIntakeHandoffTest()
        fixture.setUp()
        cli = fixture.cli
        ticket = "200.a.issue.issue-1"
        entry = dict(id="a", kind="bug", title="mtw:[bug] 平台专属验收")
        if comment:
            entry["comment_id"] = "root"
        else:
            entry["body"] = body
        raw = json.dumps(dict(version=1, source="qabot", items=[entry]))
        source = cli.add_issue("carrier", title="draft", status="in_review", assignee=cli.caller_id,
                               labels=[contract.EXPLORE_LABEL, contract.INTAKE_STAGE], meta=dict(
                                   mtw_native_scope=cli.scope, mtw_ticket=ticket, mtw_intake_requests=raw,
                                   mtw_intake_origin="qabot", mtw_native_claim=json.dumps(dict(
                                       ticket=ticket, agent=cli.caller_id, role="issue", stage=contract.INTAKE_STAGE,
                                       state="assigned", input=raw, run_id="run", control_issue="ctrl-1"))))
        cli.runs["carrier"].append(dict(id="run", agent_id=cli.caller_id, status="running"))
        if comment:
            cli.comments["carrier"].append(dict(id="root", issue_id="carrier", content=
                                               "MTW_INTAKE_DRAFT a bug 平台专属验收\n\n" + body))
        params = dict(project=cli.project, scope=cli.scope, issue_id=source["id"], agent=cli.caller_id, ticket=ticket)
        return cli, params

    def test_unchanged_automated_handoffs_keep_inline_and_comment_requirement_lines(self):
        marker = declaration(os=["windows"], python_min="3.12", tools=["git"])
        for comment in (False, True):
            with self.subTest(comment=comment):
                body = "原始复现步骤\n\n" + marker
                cli, params = self._source(body, comment=comment)
                view = intake_handoff.inspect_handoff(cli, **params, with_inventory=True)
                self.assertEqual(view["items"][0]["body"], body)
                result = intake_handoff.submit_staged(cli, **params, draft_id="a",
                    draft_ref=view["items"][0]["draft_ref"], snapshot=view["inventory"]["snapshot"])
                actual = cli.issues[result["id"]]["description"]
                self.assertTrue(actual.startswith(body + "\n\nMTW_ISSUE "))
                self.assertEqual(environment.read_requirements(dict(description=actual)),
                                 environment.read_requirements(dict(description=body)))

    def test_explicit_submission_preserves_requirements_in_verified_legacy_comment(self):
        body = "旧版草案正文\n" + declaration(os=["windows"])
        cli, params = self._source(body, comment=True)
        cli.comments["carrier"][0]["content"] = body
        created = intake_handoff.submit_as_issuebot(
            cli, project=cli.project, scope=cli.scope, kind="bug", title="平台专属验收", body="脱敏复现",
            agent=cli.caller_id, source_issue="carrier", source_ticket=params["ticket"], draft_id="a")
        self.assertEqual(environment.read_requirements(cli.issues[created["id"]]), dict(version=1, os=["windows"]))

    def test_rewritten_handoff_body_inherits_requirements_and_cannot_weaken_them(self):
        original = "复现\n" + declaration(os=["windows"], python_min="3.12")
        for draft_id in (None, "a"):
            with self.subTest(draft_id=draft_id):
                cli, params = self._source(original, comment=True)
                kwargs = dict(project=cli.project, scope=cli.scope, kind="bug", title="平台专属验收", body="脱敏复现",
                              agent=cli.caller_id, source_issue="carrier", source_ticket=params["ticket"], draft_id=draft_id)
                created = intake_handoff.submit_as_issuebot(cli, **kwargs)
                self.assertEqual(environment.read_requirements(cli.issues[created["id"]]),
                                 environment.read_requirements(dict(description=original)))
                for changed in (declaration(os=["macos"]), declaration(os=["windows"], python_min="3.11")):
                    with self.assertRaisesRegex(ValueError, "cannot be changed"):
                        intake_handoff.submit_as_issuebot(cli, **dict(kwargs, body="复现\n" + changed))
                self.assertEqual(cli._seq, 1)

    def test_renaming_a_constrained_draft_requires_its_identity_and_keeps_requirements(self):
        body = "验收\n" + declaration(os=["windows"])
        cli, params = self._source(body)
        kwargs = dict(project=cli.project, scope=cli.scope, kind="bug", title="改写后的标题", body="脱敏复现",
                      agent=cli.caller_id, source_issue="carrier", source_ticket=params["ticket"])
        with self.assertRaisesRegex(ValueError, "explicit draft_id"):
            intake_handoff.submit_as_issuebot(cli, **kwargs)
        self.assertEqual(cli._seq, 0)
        created = intake_handoff.submit_as_issuebot(cli, **kwargs, draft_id="a")
        self.assertEqual(environment.read_requirements(cli.issues[created["id"]]), dict(version=1, os=["windows"]))

    def test_malformed_source_draft_cannot_be_laundered_by_rewriting_its_body(self):
        for comment in (False, True):
            with self.subTest(comment=comment):
                cli, params = self._source("复现\nMTW_EXECUTION_REQUIREMENTS invalid", comment=comment)
                with self.assertRaises(ValueError):
                    intake_handoff.submit_as_issuebot(cli, project=cli.project, scope=cli.scope, kind="bug",
                        title="平台专属验收", body="删去声明的正文", agent=cli.caller_id, source_issue="carrier",
                        source_ticket=params["ticket"], draft_id="a")
                self.assertEqual(cli._seq, 0)

    def test_create_readback_cannot_drop_declared_requirements_before_source_publication(self):
        cli, _ = self._source("复现")
        marker = declaration(os=["windows"])
        def stripped(*args, **kwargs):
            value = cli(*args, **kwargs)
            if args[:2] == ("issue", "create"):
                cli.issues[value["id"]]["description"] = "被改写"
                value["description"] = "被改写"
            return value
        with self.assertRaisesRegex(RuntimeError, "execution requirements"):
            intake_handoff.submit_as_issuebot(stripped, project=cli.project, scope=cli.scope, kind="bug",
                                               title="新问题", body="验收\n" + marker, agent=cli.caller_id)
        self.assertNotIn(contract.ISSUE_BUG_SOURCE_LABEL, contract.issue_labels(cli.issues["created-1"]))


if __name__ == "__main__":
    unittest.main()
