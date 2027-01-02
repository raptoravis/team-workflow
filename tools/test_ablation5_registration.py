"""Live role revisions cannot replace the frozen selection or unpin other inputs."""
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


EXPERIMENT = Path(__file__).resolve().parents[1] / "evals/ablation5"
with patch.object(sys, "path", [str(EXPERIMENT), *sys.path]), patch.dict(sys.modules):
    spec = importlib.util.spec_from_file_location("_ablation5_check", EXPERIMENT / "check.py")
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)


class RoleRegistration(unittest.TestCase):
    def setUp(self):
        self.original = checker.exp.sha(b"selected")
        self.selected = {"roles/a.txt": self.original, "roles/b.txt": self.original, "guide.md": self.original}
        self.bodies = {"roles/a.txt": "new", "roles/b.txt": "selected"}
        self.change = dict(selected_sha256=self.original, live_sha256=checker.exp.sha(b"new"),
                           reason="Conditional guidance")

    def test_only_the_recorded_role_changes(self):
        revisions = {"roles/a.txt": self.change}
        checker.check_live_roles(self.selected, self.bodies, revisions)
        for role in self.bodies:
            with self.subTest(role=role), self.assertRaises(AssertionError):
                checker.check_live_roles(self.selected, {**self.bodies, role: "different"}, revisions)
        self.assertEqual(self.selected["roles/a.txt"], self.original)

    def test_wrong_base_missing_role_unknown_path_and_blank_reason_are_rejected(self):
        for path, change in (("guide.md", {}), ("roles/missing.txt", {}), ("roles/a.txt", {"reason": " "}),
                             ("roles/a.txt", {"selected_sha256": "0" * 64})):
            with self.subTest(path=path, change=change), self.assertRaises(AssertionError):
                checker.check_live_roles(self.selected, self.bodies, {path: {**self.change, **change}})
        for bodies in ({"roles/a.txt": "new"}, {**self.bodies, "roles/c.txt": "extra"}):
            with self.assertRaises(AssertionError):
                checker.check_live_roles(self.selected, bodies, {"roles/a.txt": self.change})
