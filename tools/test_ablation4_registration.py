"""Live skill discovery metadata may evolve without restoring optional prose."""
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = ROOT / 'evals/ablation4'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load_module('_ablation4_registration_runner', EXPERIMENT / 'run.py')
with patch.dict(sys.modules, {'run': runner}):
    checker = load_module('_ablation4_registration_checker', EXPERIMENT / 'check.py')


class MinimalRegistrationTests(unittest.TestCase):
    def skill(self, root, body=''):
        package = root / runner.PKG
        package.mkdir(parents=True)
        (package / 'SKILL.md').write_text(
            '---\nname: multica-team-workflow\n'
            'description: Multica 并发漂移诊断与受控恢复。\n---\n' + body,
            encoding='utf-8',
        )

    def test_updated_discovery_description_is_accepted(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.skill(root)
            checker.check_minimal_registration(root)

    def test_optional_body_remains_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.skill(root, 'Always follow these additional operating instructions.\n')
            with self.assertRaises(AssertionError):
                checker.check_minimal_registration(root)


if __name__ == '__main__':
    unittest.main()
