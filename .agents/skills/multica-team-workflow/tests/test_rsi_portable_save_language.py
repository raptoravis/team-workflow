"""Regression tests for save-resume / save-language portability on save_read exhaustion."""

import json
from pathlib import Path
import sys
import unittest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import env_isolation  # noqa: E402,F401

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import instructions
import project_rsi_resume
import qa_paths


def _make_item(path_id="save-language", *, profile="gameplay", requires=None, feature="save-resume"):
    marker = json.dumps({"id": path_id, "profile": profile, "requires": [] if requires is None else list(requires)}, separators=(",", ":"))
    return {
        "id": "issue-661",
        "workspace_id": "ws-1",
        "description": "MTW_QA_SESSION scope session\nMTW_QA_PATH " + marker + "\n- 功能 ID：`" + feature + "`（存档恢复、槽位与历史版本隔离）\n",
        "metadata": {},
    }


class TestRsiPortableSaveLanguage(unittest.TestCase):
    def test_portable_save_allows_save_language_and_keeps_boundaries(self):
        self.assertTrue(qa_paths.portable_save(_make_item("save-language")))
        self.assertTrue(qa_paths.portable_save(_make_item("slot-selection")))
        self.assertTrue(qa_paths.portable_save(_make_item("save-recover")))
        self.assertFalse(qa_paths.portable_save(_make_item("save-language", requires=["story_en"])))
        self.assertFalse(qa_paths.portable_save(_make_item("save-language", profile="creator")))
        self.assertFalse(qa_paths.portable_save(_make_item("save-language", feature="other-feature")))
        self.assertFalse(qa_paths.portable_save(_make_item("save-resume")))
        self.assertFalse(qa_paths.portable_save(_make_item("npc-inventory")))

    def test_structured_target_must_agree_with_the_pinned_restart(self):
        item = _make_item()
        item["metadata"].update(mtw_qa_feature_id="save-resume", mtw_qa_path_id="save-language")
        self.assertTrue(qa_paths.portable_save(item))
        item["metadata"]["mtw_qa_path_id"] = "unrelated"
        self.assertFalse(qa_paths.portable_save(item))

    def test_worker_template_requires_the_pinned_restart_reason(self):
        text = instructions.worker_template("multica-qabot-runner", "qa", doki=True)
        self.assertIn("claim.qa_restart_reason", text)
        self.assertIn("routing.restart", text)
        self.assertIn("--qa-restart-safe", text)

    def test_restart_ready_accepts_save_language_for_operator_and_auto(self):
        ticket = "1798627696.abc.qa.agent-1"
        runs = [
            {"id": f"run-{i}", "status": "completed", "agent_id": "agent-1",
             "issue_id": "issue-661", "workspace_id": "ws-1", "created_at": f"2026-12-30T10:0{i}:00Z"}
            for i in range(1, 4)
        ]
        resume = {"agent": "agent-1", "daemon": "daemon-1", "run": "run-3", "ticket": ticket,
                  "read_only": ["run-1", "run-2", "run-3"]}
        item = _make_item("save-language")
        self.assertTrue(project_rsi_resume._restart_ready(item, resume, runs, operator=True))
        reads = json.dumps({
            "safe": True,
            "ticket": ticket,
            "run": "run-3",
            "counts": {
                "slots_failed": 12, "slots_ok": 0,
                "pack_failed": 0, "pack_ok": 0,
                "summary_failed": 0, "summary_ok": 0,
                "writes": 0,
            },
        }, separators=(",", ":"))
        item["metadata"] = {
            "mtw_qa_retry_reason": f"{ticket}:save_read",
            "mtw_qa_reads": reads,
        }
        self.assertTrue(project_rsi_resume._restart_ready(item, resume, runs, operator=False))


if __name__ == "__main__":
    unittest.main()
