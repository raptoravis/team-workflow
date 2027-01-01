import io
from pathlib import Path
import tempfile
import zipfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import env_isolation  # noqa: F401
import isolated_qa as runner


SHA = "a" * 40
RECEIPT = {
    "sha": SHA,
    "online_create": True,
    "zip_files": True,
    "online_edit": True,
    "local_import": True,
    "outsider_invisible": True,
    "outsider_denied": True,
    "collaborator_clone": True,
    "persona_and_skill_copied": True,
    "private_settings_stripped": True,
    "page_errors": 0,
    "console_errors": 0,
    "unexpected_http_errors": 0,
}


class CreatorBotSkillsBrowserTests(unittest.TestCase):
    def test_invalid_archives_preserve_the_control_and_need_both_specific_rejections(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "valid.zip"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("SKILL.md", "# Fixture")
                archive.writestr("docs/tone.md", "Short")
            original = source.read_bytes()
            client = Mock()
            response = client.post.return_value
            response.status_code = 422
            response.json.return_value = {"detail": {"code": "bot_skill_zip_invalid"}}
            self.assertEqual(runner._check_creator_zip_denials(client, {}, source),
                             {"restricted_file": 422, "outside_root": 422})
            self.assertEqual(client.post.call_count, 2)
            for call, bad in zip(client.post.call_args_list, [".env", "../outside.md"]):
                with zipfile.ZipFile(io.BytesIO(call.kwargs["files"]["file"][1])) as archive:
                    self.assertEqual(archive.namelist(), ["SKILL.md", "docs/tone.md", bad])
                    self.assertEqual(archive.read("docs/tone.md"), b"Short")
            self.assertEqual(source.read_bytes(), original)
            for status, code in ((403, "bot_skill_zip_invalid"), (422, "missing_file"), (201, "")):
                response.status_code = status
                response.json.return_value = {"detail": {"code": code}}
                with self.assertRaises(ValueError):
                    runner._check_creator_zip_denials(client, {}, source)

    def test_complete_version_matched_browser_evidence_is_accepted(self):
        self.assertEqual(runner.validate_creator_bot_skills_browser(RECEIPT, SHA), RECEIPT)

    def test_incomplete_wrong_version_and_unhealthy_evidence_are_rejected(self):
        for change in (
            {"sha": "b" * 40},
            {"page_errors": 1},
            {"console_errors": 1},
            {"unexpected_http_errors": 1},
            {"console_errors": False},
            {"local_import": False},
            {"outsider_denied": 1},
            {"persona_and_skill_copied": False},
            {"user": "unexpected output"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                runner.validate_creator_bot_skills_browser(dict(RECEIPT, **change), SHA)
        for field in RECEIPT:
            incomplete = dict(RECEIPT)
            del incomplete[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                runner.validate_creator_bot_skills_browser(incomplete, SHA)

    def test_unavailable_backend_stops_before_frontend_and_browser(self):
        backend = Mock(stdout=SimpleNamespace(readline=lambda _limit: b""))
        with patch.object(runner.qa_project, "layout", return_value={"frontend": "web", "backend": "api"}), \
             patch.object(runner.subprocess, "Popen", return_value=backend) as start, \
             patch.object(runner, "_stop_process_tree") as stop, \
             patch.object(runner, "run") as browser:
            with self.assertRaises(runner.FrontendCheckError) as error:
                runner.run_creator_bot_skills_browser(Path("run-test/src"), Path("python"), {}, SHA)
        self.assertEqual(error.exception.diagnostics, {"phase": "fixture-startup"})
        start.assert_called_once()
        browser.assert_not_called()
        stop.assert_any_call(backend)
