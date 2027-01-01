import tempfile
import unittest
from pathlib import Path

from check import check_live, sha


class LiveSelection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.extra = ".agents/skills/multica-team-workflow/templates/extra.tmpl"
        self.selected = {"README.md": None, "original.tmpl": sha(b"original\n")}
        self.changes = {
            name: dict(selected_sha256=self.selected.get(name), live_sha256=sha(b"current\n"),
                       reason="Fixture for later revisions")
            for name in ("README.md", "original.tmpl", self.extra)
        }
        for name in self.changes:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"current\r\n")

    def check(self):
        tracked = [p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file()]
        check_live(self.selected, self.changes, tracked, self.root)

    def test_explicit_changes_and_line_endings(self):
        self.check()
        del self.changes["original.tmpl"]
        with self.assertRaisesRegex(AssertionError, "Live content mismatch"):
            self.check()
        (self.root / "original.tmpl").write_bytes(b"original\r\n")
        self.check()

    def test_agent_guides_require_explicit_digests_but_human_docs_do_not(self):
        for name in (".agents/skills/multica-team-workflow/README.md",
                     ".agents/skills/multica-team-workflow/avatars/README.md", ".mtw/verify/SKILL.md"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"guide\n")
            with self.assertRaisesRegex(AssertionError, "Unregistered file"):
                self.check()
            self.changes[name] = dict(selected_sha256=None, live_sha256=sha(b"guide\n"), reason="New guide")
            self.check()
            path.write_bytes(b"changed\n")
            with self.assertRaisesRegex(AssertionError, "Live content mismatch"):
                self.check()
            path.write_bytes(b"guide\n")
        for name in ("docs/autonomous-dispatch.md", "docs/rsi-guide.md", "docs/yunxing-onboarding.md"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"guide\n")
            self.check()
            path.write_bytes(b"changed\n")
            self.check()
        self.changes["docs/unrelated.md"] = dict(self.changes[".mtw/verify/SKILL.md"])
        with self.assertRaisesRegex(AssertionError, "Unexpected live change path"):
            self.check()

    def test_stale_baseline(self):
        self.selected["original.tmpl"] = sha(b"other")
        with self.assertRaisesRegex(AssertionError, "Selection mismatch"):
            self.check()

    def test_missing_and_modified_live_files(self):
        path = self.root / self.extra
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(AssertionError, "Live content mismatch"):
            self.check()
        path.unlink()
        with self.assertRaisesRegex(AssertionError, "Missing"):
            self.check()

    def test_unregistered_context_is_rejected(self):
        del self.changes[self.extra]
        with self.assertRaisesRegex(AssertionError, "Unregistered"):
            self.check()
        (self.root / self.extra).unlink()
        del self.changes["README.md"]
        self.check()

    def test_root_agents_and_evals_docs_are_exempt_but_agent_rules_under_docs_are_not(self):
        (self.root / "AGENTS.md").write_text("root rules\n", encoding="utf8")
        eval_doc = self.root / "evals/ablation/REPORT.md"
        eval_doc.parent.mkdir(parents=True, exist_ok=True)
        eval_doc.write_text("# report\n", encoding="utf8")
        self.check()
        agent_doc = self.root / "docs/AGENTS.md"
        agent_doc.parent.mkdir(parents=True, exist_ok=True)
        agent_doc.write_text("agent rules\n", encoding="utf8")
        with self.assertRaisesRegex(AssertionError, "Unregistered file: docs/AGENTS.md"):
            self.check()
        agent_doc.unlink()
        stray = self.root / ".cursor/rules/extra.mdc"
        stray.parent.mkdir(parents=True, exist_ok=True)
        stray.write_text("stray\n", encoding="utf8")
        with self.assertRaisesRegex(AssertionError, r"Unregistered file: \.cursor/rules/extra\.mdc"):
            self.check()

    def test_intentionally_deleted_selected_template(self):
        self.changes["original.tmpl"] = dict(
            selected_sha256=self.selected["original.tmpl"],
            live_sha256=None,
            reason="Template retired after unified intake consolidation",
        )
        with self.assertRaisesRegex(AssertionError, r"Unexpected file: original\.tmpl"):
            self.check()
        (self.root / "original.tmpl").unlink()
        self.check()
        self.changes[self.extra]["live_sha256"] = None
        with self.assertRaises(AssertionError):
            self.check()
