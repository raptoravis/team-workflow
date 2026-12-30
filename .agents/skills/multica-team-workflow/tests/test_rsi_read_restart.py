"""Independent QA restarts must preserve real permissions, provenance, and every attempt."""

from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import project_rsi_cases as cases
import project_rsi_qa as qa
import project_rsi_resume as recovery
import qa_read_health as health
import qa_paths
import rsi_queue
import test_project_rsi_resume as fixtures
import test_rsi_portable_save_language as examples


class RestartHealth(unittest.TestCase):
    def test_paths_are_exact_and_require_no_paid_or_account_specific_state(self):
        self.assertEqual(qa_paths.portable_reason(examples._make_item("soul-host")), "save_read")
        story = dict(feature="v3-storyhook-relationships-rapport", requires=["story_zh"])
        for name in ("npc-relations", "npc-inventory"):
            self.assertEqual(qa_paths.portable_reason(examples._make_item(name, **story)), "story_load")
            for delta in (
                dict(feature="other"),
                dict(profile="creator", requires=[]),
                dict(requires=["story_en"]),
                dict(requires=[]),
                dict(requires=["paid"]),
            ):
                self.assertIsNone(qa_paths.portable_reason(examples._make_item(name, **{**story, **delta})))
        for name in ("paid-world-slots", "save-resume", "npc-inventory"):
            self.assertIsNone(qa_paths.portable_reason(examples._make_item(name)))
        self.assertIsNone(qa_paths.portable_reason(examples._make_item("soul-host", requires=["paid"])))

    def test_filtered_slots_and_playtest_each_need_their_own_failed_reads(self):
        zero = dict.fromkeys(health.COUNTERS + health.DETAILS, 0)
        mixed = dict(zero, slots_ok=5, slots_failed=4, filtered_slots_failed=3)
        self.assertFalse(health.read_failure(dict(counts=mixed)))
        self.assertTrue(health.restart_failure(dict(counts=mixed), "save_read"))
        for delta in (
            dict(filtered_slots_failed=0),
            dict(filtered_slots_ok=1),
            dict(denied=1),
            dict(writes=1),
            dict(filtered_slots_failed=5),
            dict(unknown=1),
        ):
            self.assertFalse(health.restart_failure(dict(counts={**mixed, **delta}), "save_read"))
        story = dict(zero, summary_ok=2, playtest_failed=2)
        self.assertTrue(health.restart_failure(dict(counts=story), "story_load"))
        for delta in (
            dict(summary_ok=0),
            dict(playtest_ok=1),
            dict(writes=1),
            dict(denied=1),
            dict(playtest_failed=1),
        ):
            self.assertFalse(health.restart_failure(dict(counts={**story, **delta}), "story_load"))
        self.assertFalse(health.restart_failure(dict(counts=story), "save_read"))
        self.assertFalse(health.restart_failure(dict(counts=mixed), "story_load"))

    def test_mixed_browser_protocols_do_not_lose_writes_or_authorize_a_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            run = "1" * 36
            health.collect(root, run, "a" * 40, dict(dict.fromkeys(health.COUNTERS, 0), slots_failed=2))
            health.collect(root, run, "a" * 40, dict(dict.fromkeys(health.COUNTERS + health.DETAILS, 0), writes=1))
            self.assertIsNone(health.report(run, root=root))
            self.assertEqual(json.loads(health._path(root, run).read_text())["counts"]["writes"], 1)

    def test_local_probe_requires_a_verified_admin_lease_and_stable_release_and_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            version = "a" * 24
            root = home / "releases" / version / "scripts"
            root.mkdir(parents=True)
            (root / "doki_read_probe.mjs").write_text("stub")
            state = dict(installation_mode="admin", repo_dir=str(home), owner="owner")
            binding = dict(daemon="pc", release=version)
            worker = dict(role="qa", runtime_id="rt", id="qa")
            agent = dict(owner_id="owner", id="qa", runtime_id="rt")

            def check():
                return qa.check_service(home, state, binding, worker, agent, "pc", version, "story_load")

            with (
                patch.object(qa, "_version", return_value=version),
                patch("testbot_deploy.qa_versions") as deployed,
                patch.object(qa.subprocess, "run") as run,
            ):
                deployed.return_value = dict(mode="local", deployed_sha="c" * 40, catalog_sha="c" * 40)
                run.return_value = SimpleNamespace(
                    returncode=0, stdout=json.dumps(dict(ok=True, sha="c" * 40, kind="story_load"))
                )
                for obj, change in (
                    (agent, dict(owner_id="other")),
                    (binding, dict(daemon="other")),
                    (worker, dict(runtime_id="other")),
                    (binding, dict(release="d" * 24)),
                ):
                    with patch.dict(obj, change):
                        self.assertIsNone(check())
                run.assert_not_called()
                self.assertTrue(check().startswith("local:"))
                run.return_value.returncode = 1
                self.assertIsNone(check())
                run.return_value.returncode = 0
                deployed.side_effect = [deployed.return_value, dict(deployed.return_value, deployed_sha="d" * 40)]
                self.assertIsNone(check())


class TechnicalRecovery(unittest.TestCase):
    def setUp(self):
        f = self.fx = fixtures.Resume()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.item = f.item
        self.m = f.item["metadata"]
        self.claim = dict(
            json.loads(self.m["mtw_native_claim"]),
            prior_run_ids=["a", "b"],
            control_issue="ctrl",
            previous_ticket="2.prev.qa.qa",
        )
        self.m["mtw_native_claim"] = json.dumps(self.claim)
        self.case = f.case
        self.case.update(identifier="T-1")
        self.case["fingerprint"] = cases.fingerprint(self.item)
        self.packet = self.case["packet"]
        self.packet.update(
            facts=dict(self.m),
            revision=1,
            description=self.item["description"],
            issue="i",
            status=self.item["status"],
            fingerprint=self.case["fingerprint"],
            labels=["mtw:type:qa-session"],
            identifier="T-1",
        )
        self.binding = dict(
            release="b" * 24,
            scope=f.data["scope"],
            daemon="pc",
            agent="rsi",
            dispatcher="dispatch",
            engineer=dict(agent="repair"),
        )
        for run in f.runs:
            run["attribution"] = dict(source="delegation")
        self.reports = [
            dict(
                id=r["id"],
                issue_id="i",
                source_task_id=r["id"],
                created_at=r["created_at"],
                author_id="qa",
                author_type="agent",
                revision=1,
                content="【QA 续测】\n"
                + qa.READS
                + json.dumps(dict(counts=json.loads(self.m["mtw_qa_reads"])["counts"], logs={}, sha="dev")),
            )
            for r in f.runs
        ]
        self.m["mtw_qa_reads"] = json.dumps(dict(json.loads(self.m["mtw_qa_reads"]), logs={}, sha="dev"))
        self.packet["facts"]["mtw_qa_reads"] = self.m["mtw_qa_reads"]
        self.service = self.enterContext(patch.object(qa, "check_service", return_value="local:ok"))

    def api(self, *args):
        if args[:3] == ("issue", "comment", "list"):
            return deepcopy(self.reports)
        return self.fx.api(*args)

    def direct(self):
        f = self.fx
        f.data["cases"].pop("c", None)
        return recovery.try_read_restart(
            f.f.home, f.f.state, self.binding, f.data, "d", self.packet, self.api, lambda: None, f.f.now
        )

    def test_automatic_retest_uses_no_model_round_and_keeps_the_previous_ticket(self):
        self.assertTrue(self.direct())
        self.assertEqual(self.item["status"], "todo")
        self.assertNotIn(rsi_queue.PENDING, self.m)
        self.assertEqual(self.m["mtw_ticket"], self.fx.f.ticket)
        case = self.fx.data["cases"]["d"]
        self.assertTrue(case["resumed"])
        self.assertEqual(case["application"], "fresh_retest")
        self.assertFalse(self.direct())
        self.assertEqual(cases.budget_usage(self.fx.data, self.fx.f.now)["automatic"], 0)
        self.assertNotIn("analysis_run", case)
        with patch.dict(self.m, mtw_qa_reads="{}"), self.assertRaises(ValueError):
            recovery.destination(
                self.fx.f.home, self.binding["scope"], self.item, qa_paths.resume_record(self.item)
            )

    def test_history_covers_all_cycles_and_latest_run(self):
        src = self.fx.runs
        resume = qa_paths.exhausted_resume(self.item)
        earlier = [dict(src[0], id=str(i), created_at=self.fx.f.at(i - 70)) for i in range(3)]
        rows = earlier + src
        self.assertFalse(recovery._restart_ready(self.item, resume, rows, operator=False))
        self.m["mtw_native_claim"] = json.dumps(dict(self.claim, prior_run_ids=[r["id"] for r in rows[:-1]]))
        self.assertFalse(recovery._restart_ready(self.item, resume, rows, operator=False))
        resume["read_only"] = [r["id"] for r in rows]
        self.assertTrue(recovery._restart_ready(self.item, resume, rows, operator=False))
        with patch.dict(rows[0], status="failed"):
            self.assertFalse(recovery._restart_ready(self.item, resume, rows, operator=True))
        self.assertFalse(recovery._restart_ready(self.item, resume, [*rows, rows[-1]], operator=True))

    def test_incomplete_history_permissions_paused_target_and_failed_probe_never_release(self):
        for data, changes in (
            (self.m, dict(mtw_qa_action=self.fx.f.ticket + ":billing")),
            (self.m, dict(mtw_human_action="decision")),
            (self.item, dict(blocked_count=1)),
            (self.fx.runs[0], dict(runtime_id="other")),
            (self.reports[-1], dict(author_type="member")),
        ):
            with patch.dict(data, changes):
                self.assertFalse(self.direct())
        with patch.object(recovery, "healthy_save", return_value=None):
            self.service.return_value = None
            self.assertFalse(self.direct())
        with patch.object(recovery, "recovery_worker", side_effect=[True, False]):
            self.assertFalse(self.direct())
        self.assertIn(rsi_queue.PENDING, self.m)
        self.assertNotIn("d", self.fx.data["cases"])
        self.assertFalse(self.fx.f.writes)

    def test_interrupted_reopen_reuses_prepared_intent_once(self):
        f = self.fx
        with patch.object(recovery, "reopen", side_effect=TimeoutError):
            self.assertTrue(self.direct())
        self.assertIn("resume_intent", f.data["cases"]["d"])
        self.assertIn(rsi_queue.PENDING, self.m)
        for _ in range(2):
            recovery.follow_retries(f.f.home, f.f.state, self.binding, f.data, self.api, lambda: None, None)
        self.assertTrue(f.data["cases"]["d"]["resumed"])
        self.assertEqual(len(f.f.writes), 2)

    def promote(self):
        self.case.update(application="requires_decision", report=dict(action="needs_human"))
        self.item.update(status="blocked", assignee_id="lead")
        self.item["labels"].append(dict(name=rsi_queue.HUMAN, id="flag"))
        self.m[qa.HUMAN_RECOVERY_KEY] = json.dumps(
            dict(ticket=self.fx.f.ticket, reason=qa.TECHNICAL, rsi=self.fx.notice["id"])
        )
        del self.m[rsi_queue.PENDING]

    def reviewed(self, apply=False, existing=False):
        f = self.fx
        return recovery.recover(
            f.f.home,
            f.f.state,
            self.binding,
            f.data,
            "c",
            self.api,
            lambda: None,
            operator_run="run",
            fresh_on="other",
            review_history=True,
            reviewed_existing_story=existing,
            apply=apply,
        )

    def test_promotion_preserves_guard_until_explicit_history_review(self):
        self.promote()
        self.assertIsNone(self.fx.recover())
        self.assertFalse(self.reviewed()["applied"])
        self.assertFalse(self.fx.f.writes)
        with patch.dict(self.m, {qa.HUMAN_RECOVERY_KEY: "{}"}):
            self.assertIsNone(self.reviewed())
        with patch.dict(self.m, mtw_qa_action=self.fx.f.ticket + ":identity"):
            self.assertIsNone(self.reviewed())
        with patch.dict(self.reports[0], revision=2), self.assertRaises(ValueError):
            self.reviewed()
        with (
            patch.dict(self.reports[-1], content="【QA 续测】\n" + qa.READS + '{"counts":{"writes":1}}'),
            self.assertRaises(ValueError),
        ):
            self.reviewed()
        self.assertTrue(self.reviewed(True)["applied"])
        self.assertEqual(self.item["status"], "todo")
        self.assertNotIn(rsi_queue.HUMAN, qa.labels(self.item))
        self.assertNotIn("applied_at", self.case)

    def test_stale_submission_is_never_accepted_as_a_result_or_rewritten(self):
        self.promote()
        self.packet.update(cause="manual")
        del self.packet["facts"][rsi_queue.PENDING]
        self.case["fingerprint"] = cases.fingerprint(self.item)
        original = self.claim["previous_ticket"] + ":retry"
        self.m["mtw_submit_comment"] = original
        self.assertIsNone(qa_paths.exhausted_resume(self.item))
        with patch.dict(self.reports[-1], author_id="outsider"), self.assertRaises(ValueError):
            self.reviewed()
        self.assertTrue(self.reviewed(True)["applied"])
        self.assertEqual(self.m["mtw_submit_comment"], original)
        self.assertIsNone(qa_paths.exhausted_resume(self.item))

    def test_existing_story_review_requires_three_complete_reports_and_real_local_proof(self):
        self.assertIsNone(self.reviewed(existing=True))
        description = examples._make_item(
            "npc-inventory", feature="v3-storyhook-relationships-rapport", requires=["story_zh"]
        )["description"].replace("SESSION scope ", "SESSION " + self.binding["scope"] + " ")
        self.item["description"] = description
        self.packet.update(
            description=recovery.preview(description, 3000), description_digest=cases.digest(description)
        )
        sample = dict(counts=dict(dict.fromkeys(health.COUNTERS, 0), summary_ok=2), logs={}, sha="dev")
        self.m.update(
            mtw_qa_reads=json.dumps({**json.loads(self.m["mtw_qa_reads"]), **sample, "safe": False}),
            mtw_qa_retry_reason=self.fx.f.ticket + ":story_load",
        )
        self.packet["facts"] = dict(self.m)
        for report in self.reports:
            report["content"] = "【QA 续测】\n" + qa.READS + json.dumps(sample)
        self.promote()
        with patch.dict(self.reports[0], content="【QA 续测】"), self.assertRaises(ValueError):
            self.reviewed(existing=True)
        self.service.return_value = None
        self.assertIsNone(self.reviewed(existing=True))
        self.service.return_value = "local:ok"
        self.assertTrue(self.reviewed(True, existing=True)["applied"])
        self.assertTrue(self.case["resume_intent"]["existing_story"])

    def test_failed_patch_never_becomes_repair_proof(self):
        self.case.update(application="verification_failed", report=dict(action="patch"))
        self.service.return_value = None
        self.assertIsNone(self.reviewed(True))
        self.assertFalse(self.fx.f.writes)
        self.service.return_value = "local:ok"
        self.assertTrue(self.reviewed(True)["applied"])
        self.assertEqual(self.case["application"], "verification_failed")
        self.assertNotIn("applied_at", self.case)
