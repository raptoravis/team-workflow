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
            for rel in ("docs/guide.md", ".cursor/rules/style.mdc", "CLAUDE.md", self.README):
                self.assertTrue(any(e.startswith(rel) and "unregistered" in e for e in errors), rel)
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

    def test_registered_docs_name_only_existing_scripts_and_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_repo(Path(tmp))
            (root / "docs").mkdir()
            (root / "docs/ops.md").write_text("`tool.py --state-dir X --beta`, `ghost.py --gamma`\n", encoding="utf8")
            errors = doc_lint.lint(root, budgets={"docs/ops.md": 1000})
            self.assertEqual(errors, ["docs/ops.md: flag --gamma is not defined by any script",
                                      "docs/ops.md: script ghost.py does not exist"])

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

    def test_this_repository_is_clean(self):
        self.assertEqual(doc_lint.lint(REPO), [])


if __name__ == "__main__":
    unittest.main()
