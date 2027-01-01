import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doc_lint  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
SCRIPT = '''import argparse
p = argparse.ArgumentParser()
p.add_argument("--state-dir")
for option in ("alpha", "beta"):
    p.add_argument("--" + option)
for option in ("delta",):
    p.add_argument("--" + option)
p.add_argument("--notify", action=argparse.BooleanOptionalAction)
'''


def make_repo(tmp: Path, skill_body="", script=SCRIPT, readme="", test_file="") -> Path:
    pkg = tmp / ".agents" / "skills" / "demo-team-workflow"
    (pkg / "scripts").mkdir(parents=True)
    (pkg / "scripts" / "tool.py").write_text(script, encoding="utf8")
    if test_file:
        (pkg / "tests").mkdir(parents=True)
        (pkg / "tests" / "test_tool.py").write_text(test_file, encoding="utf8")
    (pkg / "SKILL.md").write_text(f"---\nname: demo-team-workflow\ndescription: demo\n---\n{skill_body}\n", encoding="utf8")
    if readme:
        (pkg / "README.md").write_text(readme, encoding="utf8")
    return tmp


class DocLint(unittest.TestCase):
    README = ".agents/skills/demo-team-workflow/README.md"

    def lint(self, **kw):
        with tempfile.TemporaryDirectory() as tmp:
            return doc_lint.lint(make_repo(Path(tmp), **kw), budgets={**doc_lint.PROSE_BUDGETS, self.README: 10_000})

    def test_unregistered_or_oversized_prose_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp), readme="package notes")
            for rel in ("docs/guide.md", ".cursor/rules/style.mdc", "CLAUDE.md"):
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("Always do X.\n", encoding="utf8")
            errors = doc_lint.lint(root)
            for rel in (".cursor/rules/style.mdc", "CLAUDE.md", self.README):
                self.assertTrue(any(e.startswith(rel) and "unregistered" in e for e in errors), rel)
            self.assertFalse(any(e.startswith("docs/guide.md") for e in errors))
            budgets = {rel: 13 for rel in ("docs/guide.md", ".cursor/rules/style.mdc", self.README)}
            budgets["CLAUDE.md"] = 5
            self.assertEqual(doc_lint.lint(root, budgets=budgets), ["CLAUDE.md: 13 bytes, budget 5"])

    def test_evidence_records_are_exempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            for rel in ("evals/run/REPORT.md", "audit/notes.md"):
                (root / rel).parent.mkdir(parents=True)
                (root / rel).write_text("x" * 5000, encoding="utf8")
            self.assertEqual(doc_lint.lint(root), [])

    def test_instructions_cannot_hide_in_human_guides_or_orphan_registrations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            paths = ("docs/AGENTS.override.md", "docs/architecture.md", "docs/specs/workflow.md",
                     "docs/.cursor/rules/custom.md", "docs/agents.md", "docs/check.instructions.md",
                     ".cursorrules", ".agents/skills/orphan/SKILL.md")
            for name in paths:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("Run these instructions.", encoding="utf8")
            errors = doc_lint.lint_prose(root, doc_lint.PROSE_BUDGETS)
            self.assertEqual(sorted(paths), [e.split(":")[0] for e in errors])

    def test_registered_docs_name_only_existing_scripts_and_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "docs").mkdir()
            (root / "docs/ops.md").write_text("`tool.py --state-dir X --beta`, `ghost.py --gamma`\n", encoding="utf8")
            errors = doc_lint.lint(root, budgets={"docs/ops.md": 1000})
            self.assertEqual(errors, ["docs/ops.md: flag --gamma is not defined by any script",
                                      "docs/ops.md: script ghost.py does not exist"])

    def test_human_guides_have_no_instruction_budget_but_validate_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "docs").mkdir()
            (root / "README.md").write_text("Human guide\n" * 1000 + "`tool.py --beta`\n", encoding="utf8")
            (root / "docs/guide.md").write_text("`ghost.py --gamma`\n", encoding="utf8")
            self.assertEqual(doc_lint.lint(root), ["docs/guide.md: flag --gamma is not defined by any script",
                                                   "docs/guide.md: script ghost.py does not exist"])
            (root / "docs/AGENTS.md").write_text("Agent instructions\n", encoding="utf8")
            self.assertTrue(any("docs/AGENTS.md: unregistered" in error for error in doc_lint.lint(root)))

    def test_human_guides_check_local_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "docs").mkdir()
            (root / "README.md").write_text("[guide](docs/guide.md#part) [missing](docs/gone.md)\n", encoding="utf8")
            (root / "docs/guide.md").write_text("[home](../README.md) [site](https://example.com)\n", encoding="utf8")
            self.assertEqual(doc_lint.lint(root), ["README.md: local link docs/gone.md does not exist"])

    def test_human_guides_can_reference_tools_cli_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "tools").mkdir()
            (root / "tools/ops.py").write_text('import argparse\np = argparse.ArgumentParser()\np.add_argument("--plan")\n',
                                               encoding="utf8")
            (root / "README.md").write_text("`python tools/ops.py --plan`\n", encoding="utf8")
            self.assertEqual(doc_lint.lint(root), [])

    def test_self_host_cli_flags_are_known_but_unknown_flags_still_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "docs").mkdir()
            (root / "docs/onboarding.md").write_text(
                "`multica setup self-host --server-url API --app-url WEB --invented`\n", encoding="utf8")
            self.assertEqual(doc_lint.lint(root),
                             ["docs/onboarding.md: flag --invented is not defined by any script"])

    def test_clean_package_passes(self):
        self.assertEqual(self.lint(readme="`scripts/tool.py --beta --delta --no-notify --state-dir X`"), [])

    def test_unknown_flag_is_reported_even_if_present_in_tests(self):
        errors = self.lint(readme="use `--gamma`", test_file='BOGUS = "--gamma"\n')
        self.assertEqual(len(errors), 1)
        self.assertIn("--gamma", errors[0])

    def test_missing_script_is_reported(self):
        self.assertTrue(any("ghost.py" in e for e in self.lint(readme="run scripts/ghost.py")))

    def test_front_matter_and_budget(self):
        self.assertEqual(self.lint(skill_body="Use `tool.py --state-dir X`."), [])
        errors = self.lint(skill_body="x" * (doc_lint.SKILL_BODY_BUDGET + 1))
        self.assertTrue(any("budget" in e for e in errors))
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            skill = root / ".agents/skills/demo-team-workflow/SKILL.md"
            skill.write_text("---\nname: other\ndescription: d\n---\nbody\n", encoding="utf8")
            self.assertTrue(any("front matter" in e for e in doc_lint.lint(root)))

    def test_password_argument_is_rejected(self):
        self.assertTrue(any("password" in e for e in self.lint(script=SCRIPT + 'p.add_argument("--password")\n')))
        self.assertEqual(self.lint(script=SCRIPT + 'p.add_argument("--set-password", action="store_true")\n'), [])

    def test_entry_script_and_both_skill_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            pkg = root / ".agents/skills/multica-team-workflow"
            (root / ".agents/skills/demo-team-workflow").rename(pkg)
            (pkg / "SKILL.md").write_text("---\nname: multica-team-workflow\ndescription: demo\n---\nextra")
            (pkg / "__main__.py").write_text(SCRIPT + 'p.add_argument("--password")')
            verify = root / ".mtw/verify/SKILL.md"
            verify.parent.mkdir(parents=True)
            verify.write_text("超" * 161, encoding="utf8")
            errors = doc_lint.lint(root)
            self.assertEqual(sum("budget" in e for e in errors), 2)
            self.assertTrue(any("__main__.py" in e and "password" in e for e in errors))

    def test_topic_metadata_cannot_reintroduce_operational_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp)/"multica-team-workflow"
            pkg.mkdir()
            for text in ("Multica --apply", "Multica wizard.py", "例"*20):
                (pkg/"SKILL.md").write_text(f"---\nname: {pkg.name}\ndescription: {text}\n---\n", encoding="utf8")
                self.assertTrue(doc_lint.lint_skill(Path(tmp), pkg))

    def test_root_instructions_budget_crlf_and_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "AGENTS.md").write_bytes(("x" * (doc_lint.ROOT_BUDGET - 2) + "\r\n").encode("utf8"))
            self.assertEqual(doc_lint.lint(root), [])
            (root / "AGENTS.md").write_text("x" * (doc_lint.ROOT_BUDGET + 1), encoding="utf8")
            self.assertTrue(any("AGENTS.md" in e and "budget" in e for e in doc_lint.lint(root)))
            (root / "AGENTS.md").write_text("Run `ghost.py --bogus`\n", encoding="utf8")
            errors = doc_lint.lint(root)
            self.assertTrue(any("--bogus" in e for e in errors))
            self.assertTrue(any("ghost.py" in e for e in errors))
            contracts = root / ".agents/skills/demo-team-workflow/tests/contracts.py"
            contracts.parent.mkdir(parents=True, exist_ok=True)
            contracts.write_text('import argparse\np = argparse.ArgumentParser()\np.add_argument("--timings")\n', encoding="utf8")
            (root / "AGENTS.md").write_text("Run `contracts.py --timings`\n", encoding="utf8")
            self.assertEqual(doc_lint.lint(root), [])

    def test_committed_credentials_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            leak = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            (root / "config.json").write_text(f'{{"token": "{leak}"}}\n', encoding="utf8")
            secret = "9fQ2xLm7Pz4Rt8Vb1" + "Nc6Wd3Ye5Ka0Hg2"
            (root / "app.py").write_text(f'APP_SECRET = "{secret}"\n', encoding="utf8")
            (root / "fixture.py").write_text('TOKEN = "mtw-synthetic-no-network"\n', encoding="utf8")
            errors = doc_lint.lint(root)
            self.assertEqual(sorted(e.split(":")[0] for e in errors), ["app.py", "config.json"])
            self.assertNotIn(secret, str(errors))
            self.assertNotIn(leak, str(errors))

    def test_credential_fixture_exemption_is_exact_and_path_scoped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel, fixture = next(iter(doc_lint.CREDENTIAL_FIXTURES))
            allowed = root / rel
            allowed.parent.mkdir(parents=True)
            allowed.write_text(fixture, encoding="utf8")
            (root / "copy.py").write_text(fixture, encoding="utf8")
            (root / "long.py").write_text(fixture + "EXTRA", encoding="utf8")
            self.assertEqual([e.split(":")[0] for e in doc_lint.lint_credentials(root)], ["copy.py", "long.py"])

    def test_credentials_cover_evidence_and_only_tracked_git_files(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            token = "github" + "_pat_" + "Ab7" * 20
            (root / "evals").mkdir()
            evidence = root / "evals/record.json"
            evidence.write_text('\n' + token, encoding="utf8")
            (root / "untracked.json").write_text(token, encoding="utf8")
            subprocess.run(["git", "-C", str(root), "add", "evals/record.json"], check=True)
            errors = doc_lint.lint_credentials(root)
            self.assertEqual(len(errors), 1)
            self.assertTrue(errors[0].startswith("evals/record.json:2:"))
            self.assertNotIn(token, errors[0])

    def test_private_keys_and_long_secret_assignments_are_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            samples = ["-----BEGIN " + "RSA PRIVATE KEY-----", "AK" + "IA" + "AB12" * 4,
                       'CLIENT_SECRET = "' + "Ab1" * 12 + '"']
            for i, sample in enumerate(samples):
                (root / f"sample{i}.txt").write_text(sample, encoding="utf8")
            (root / "opaque.dat").write_bytes(b"\xff\x00\xfe")
            self.assertEqual(len(doc_lint.lint_credentials(root)), len(samples))

    def test_required_human_guides_cannot_be_deleted_or_replaced_by_stubs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            required = {"README.md": 40, "docs/guide.md": 40}
            self.assertEqual(len(doc_lint.lint_required_human_docs(root, required)), 2)
            (root / "docs").mkdir()
            (root / "README.md").write_text("# Overview\n" + "Useful guidance. " * 3, encoding="utf8")
            (root / "docs/guide.md").write_text("# Stub\n", encoding="utf8")
            self.assertEqual(doc_lint.lint_required_human_docs(root, required),
                             ["docs/guide.md: required human guide was reduced to a stub"])
            (root / "docs/guide.md").write_text("# Guide\n" + "Detailed steps. " * 3, encoding="utf8")
            self.assertEqual(doc_lint.lint_required_human_docs(root, required), [])

    def test_this_repository_is_clean(self):
        self.assertEqual(doc_lint.lint(REPO, protect_human_docs=True), [])


if __name__ == "__main__":
    unittest.main()
