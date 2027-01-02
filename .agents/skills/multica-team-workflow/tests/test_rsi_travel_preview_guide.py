"""Expose the managed travel fixture only on the matching gameplay QA ticket."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import qa_paths
from test_qa_paths import catalog, dispatch, path, sessions


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FEATURE = "map-travel"
TRAVEL = "travel-preview"


class TravelPreviewGuideTests(unittest.TestCase):
    def setUp(self):
        self.handbook = patch.object(instructions, "_legacy_handbook", return_value=None)
        self.repository = patch("setup_workflow.repository_id", return_value=qa_paths.DOKI[0])
        for mock in (self.handbook, self.repository):
            mock.start()
            self.addCleanup(mock.stop)

    def guide(self, *, feature=FEATURE, marker=None, claim_changes=None, scripts=SCRIPTS):
        io = catalog([path(TRAVEL, ["story_zh"])], version=2, fid=FEATURE)
        self.assertEqual(dispatch(io)["dispatched"], 1)
        item, = sessions(io)
        claim = json.loads(item["metadata"]["mtw_native_claim"])
        issued = path(TRAVEL, ["story_zh"])
        item["description"] = item["description"].replace("- 功能 ID：`map-travel`", f"- 功能 ID：`{feature}`")
        if marker is not None:
            item["description"] = item["description"].replace(qa_paths.marker(issued), qa_paths.marker(marker))
        return instructions.doki_qa_guide(item, dict(claim, **(claim_changes or {})),
                                          io.scope, Path("managed-repo"), scripts)

    def test_dispatched_travel_path_can_find_fixture_without_a_handbook(self):
        guide = self.guide()
        command = f'node "{SCRIPTS / "doki_travel_verify.mjs"}" "managed-repo" DEPLOYED_SHA'
        self.assertIn(command, guide)
        for evidence in ("catalog_sha", "deployed_sha", "result.json", "12", "story_zh", "wait_fixture"):
            self.assertIn(evidence, guide)
        self.assertLess(guide.index("catalog_sha"), guide.index(command))

    def test_fixture_is_absent_outside_the_matching_scope(self):
        for changes in (
            {"feature": "gameplay-dialogue"},
            {"marker": path("map-fare-en", ["story_en"])},
            {"marker": dict(path(TRAVEL), profile="creator")},
            {"marker": path(TRAVEL, ["story_zh", "paid"])},
            {"claim_changes": {"role": "verify"}},
            {"claim_changes": {"stage": 1}},
            {"claim_changes": {"supplemental_case": "other"}},
            {"scripts": SCRIPTS / "missing"},
        ):
            with self.subTest(changes=changes):
                self.assertNotIn("doki_travel_verify.mjs", self.guide(**changes))

    @patch("setup_workflow.repository_id", return_value="github.com/example/other")
    def test_unpinned_ticket_cannot_use_fixture_with_another_repository(self, _repository):
        self.assertNotIn("doki_travel_verify.mjs", self.guide())


if __name__ == "__main__":
    unittest.main()
