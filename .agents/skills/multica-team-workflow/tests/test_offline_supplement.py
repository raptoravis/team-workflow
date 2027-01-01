"""The Verify guide separates optional offline diagnostics from acceptance."""
from pathlib import Path
import sys
import unittest
import json
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import native_verify
from qa_paths import DOKI


class OfflineSupplement(unittest.TestCase):
    def test_guide_preserves_both_trees_and_the_real_gate(self):
        claim = dict(role="verify", stage="mtw:verify:stage-1", prior_run_ids=["first"])
        meta = dict(mtw_native_retry_run="first")
        path = Path(__file__).parent / "fixtures/target/.mtw/verify/offline.json"
        with patch("project_policy.revision", return_value=json.loads(path.read_text(encoding="utf8"))) as fetch:
            text = native_verify.offline_supplement(*DOKI, claim, meta, repo="repo", base="a"*40)["offline_supplement"]
            fetch.assert_called_once_with("repo", "a"*40, ".mtw/verify/recipes.json")
        for term in ("仅 Doki 可离线的扩展 pytest", "相同隔离条件实测 BASE 和候选",
                     "排除 **/.env*、**/*.key、**/*.pem", "isolated_qa.clean_env",
                     "APP_ENV=local", "PYTHON_DOTENV_DISABLED=1", "isolated_guard.py",
                     "保留原断言、超时和失败证据", "禁改环境文件、跳过用例或代替 run-checks、真实联验",
                     "BASE 过而候选败报 reject/regression"):
            self.assertIn(term, text)
        for name in ("isolated_qa.py", "isolated_guard.py"):
            self.assertTrue(Path(native_verify.__file__).with_name(name).is_file())
        for delta in (dict(role="dev"), dict(stage="mtw:verify:ci"), dict(prior_run_ids=[])):
            self.assertFalse(native_verify.offline_supplement(*DOKI, {**claim, **delta}, meta))
        self.assertFalse(native_verify.offline_supplement(*DOKI, claim, {}))
        self.assertFalse(native_verify.offline_supplement("other", "dev", claim, meta))
