"""Keep Linux worker evidence visible in the offline playtest's QA guide."""
import base64
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: F401,E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import qa_paths
from guide_samples import with_handbook
from test_qa_paths import catalog, dispatch, path, sessions
from test_rsi_h5_advisor_offline_playtest import CASE, FEATURE, PATH, legacy_manifest


class H5AdvisorLinuxEvidenceGuideTests(unittest.TestCase):
    @with_handbook
    def test_validated_offline_claim_checks_linux_proof_before_local_run(self):
        for path_id, runner, marker in (
            (PATH, CASE, qa_paths.H5_ADVISOR_OFFLINE_PLAYTEST_MARKER),
            ("author-consultation-and-source-review", "h5-advisor-source-review",
             qa_paths.H5_ADVISOR_SOURCE_REVIEW_MARKER),
        ):
            with self.subTest(path=path_id):
                io = catalog([dict(path(path_id), profile="creator")], version=2, fid=FEATURE)
                index_path = "contents/.mtw/features/index.json"
                index = json.loads(base64.b64decode(io.gh_responses[index_path]["content"]))
                index["qa_cases"] = ".mtw/qa/cases.json"
                manifest = legacy_manifest()
                for filename, document in ((index_path, index), ("contents/.mtw/qa/cases.json", manifest)):
                    content = base64.b64encode(json.dumps(document).encode()).decode()
                    io.gh_responses[filename] = dict(type="file", content=content)
                io.agents[0]["instructions"] += "\n" + "\n".join(
                    (qa_paths.ISOLATED_MARKER, qa_paths.FIXED_MARKER, marker))
                self.assertEqual(dispatch(io)["dispatched"], 1)
                item, = sessions(io)
                claim = json.loads(item["metadata"]["mtw_native_claim"])
                self.assertEqual(claim["supplemental_case"], runner)
                with patch.object(qa_paths, "worker_binding", return_value=qa_paths.case_bindings(manifest)):
                    guide = instructions.doki_qa_guide(item, claim, io.scope, Path("/repo"), Path("/scripts"))
                    wrong_claim = dict(claim, supplemental_case="other-case")
                    self.assertEqual(instructions.doki_qa_guide(
                        item, wrong_claim, io.scope, Path("/repo"), Path("/scripts")), "")

                command = f"--case {runner} --expected-sha DEPLOYED_SHA"
                self.assertIn(command, guide)
                if path_id != PATH:
                    self.assertNotIn("h5-advisor-linux-proof.json", guide)
                    continue
                self.assertIn("h5-advisor-linux-proof.json", guide)
                self.assertLess(guide.index("h5-advisor-linux-proof.json"), guide.index(command))
                for requirement in (
                    "catalog_sha", "deployed_sha", "head SHA", "linux_privilege_drop_verified",
                    "backend_browser_integration_verified", "fault_status", "worker_processes_reaped",
                    "继续完成本地专项", "仍待补验",
                ):
                    self.assertIn(requirement, guide)
