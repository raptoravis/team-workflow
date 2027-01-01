"""Offline acceptance preparation and multi-stage rework continuity."""
import copy
import base64
import hashlib
import json
import random
import string
import zlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as fx
import test_native_verify as vf
import dispatch_runtime as runtime
import work_handoff as handoff


def plan():
    return dict(version=1, scope="新作品找回", criteria=[dict(check="换机找回", positive="本人可续更", negative="其他作者不可读写")],
                resources=[dict(name="隔离账号和样例", status="ready", owner="环境维护人", evidence="隔离样例启动检查通过")],
                post_merge=[dict(check="真机找回", owner="产品负责人")])


def finding(*cases):
    return dict(version=1, items=[dict(id="ownership", rule="所有入口必须核对作品归属",
                cases=[dict(case=c, expected="拒绝越权") for c in (cases or ("换机",))], related=["投稿", "找回"], unverified=[])])


def resolution(*cases):
    return dict(version=1, items=[dict(id="ownership", root_cause="共用归属检查，补测所有调用入口及正反例",
                cases=[dict(case=c, evidence="pytest identity - 通过，树外日志") for c in (cases or ("换机",))])])


class Handoff(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.io = fx.FakeIO(fx.make_config())
        self.ticket = "100.n.dev.agent-dev"
        self.item = self.io.add_issue("feature", status="in_progress", assignee="agent-dev", labels=["mtw:type:feature"],
            metadata=dict(mtw_ticket=self.ticket, mtw_native_scope=self.io.scope,
                mtw_native_claim=json.dumps(dict(ticket=self.ticket, agent="agent-dev", role="dev", run_id="dev", state="assigned"))))
        self.io.runs["feature"] = [dict(id="dev", status="running", agent_id="agent-dev")]

    def file(self, name, value):
        path = self.home / name
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def prepare(self, value=None):
        return runtime.worker_preflight(self.io.cli, "feature", self.ticket, "dev", "agent-dev",
                                       acceptance_file=self.file("plan.json", value or plan()))

    def test_packed_checklist_preserves_all_evidence_and_context(self):
        ledger = dict(version=1, issue=self.item["id"], scope=self.io.scope, items=[dict(
            id="windows-path", status="resolved", rule="保持所有上传与审核断言" * 60,
            resolution=dict(ticket=self.ticket, candidate="candidate", cases={
                f"case-{i}": "原始命令、结果与日志位置全部保留" * 30 for i in range(4)}))])
        raw = handoff.encode(ledger)
        self.item["metadata"][handoff.CHECKLIST] = raw
        context = handoff.worker_evidence("verify", self.item)
        packed = handoff.pack_checklist(raw)
        self.assertLess(len(packed.encode("utf-8")), len(raw.encode("utf-8")))
        self.item["metadata"][handoff.CHECKLIST] = packed
        self.assertEqual(handoff.checklist(self.item), ledger)
        self.assertEqual(handoff.worker_evidence("verify", self.item), context)
        self.assertEqual(handoff.pack_checklist(packed), packed)
        handoff.require_resolved(self.item)
        ledger["items"][0]["status"] = "open"
        self.item["metadata"][handoff.CHECKLIST] = handoff.pack_checklist(handoff.encode(ledger))
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            handoff.require_resolved(self.item)

    def test_packed_checklist_rejects_corruption_truncation_and_expansion(self):
        raw = b'x' * (handoff.LIMIT + 100)
        bomb = dict(format=handoff.PACKED, bytes=handoff.LIMIT, sha256=hashlib.sha256(raw).hexdigest(),
                    data=base64.b64encode(zlib.compress(raw)).decode("ascii"))
        normal = dict(format=handoff.PACKED, bytes=2, sha256=hashlib.sha256(b'{}').hexdigest(),
                      data=base64.b64encode(zlib.compress(b'{}')).decode("ascii"))
        variants = [bomb, dict(normal, bytes=True), dict(normal, sha256="wrong"), dict(normal, data="!invalid!"),
                    dict(normal, data=base64.b64encode(zlib.compress(b'{}')[:-1]).decode("ascii")),
                    dict(normal, data=base64.b64encode(zlib.compress(b'{}') * 2).decode("ascii"))]
        for value in variants:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "packed rework"):
                handoff.unpack_checklist(json.dumps(value))

    def test_incompressible_checklist_keeps_legal_original_storage(self):
        rng = random.Random(3)
        raw = handoff.encode(dict(evidence="".join(rng.choices(string.ascii_letters + string.digits + string.punctuation, k=14000))))
        self.assertEqual(handoff.pack_checklist(raw), raw)

    def test_feature_preflight_exposes_missing_acceptance_before_any_workspace(self):
        result = runtime.worker_preflight(self.io.cli, "feature", self.ticket, "dev", "agent-dev")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("acceptance_preparation", result)
        self.assertNotIn("mtw_issue_workspace", self.item["metadata"])
        self.assertEqual(self.prepare()["status"], "ready")
        self.assertEqual(handoff.context(self.item)["acceptance"], plan())
        handoff.require_ready(self.item)

    def test_missing_resource_allows_partial_work_but_not_review_until_updated(self):
        value = plan()
        value["resources"][0].update(status="missing", evidence="维护人补齐夹具后恢复")
        self.assertEqual(self.prepare(value)["status"], "ready")
        with self.assertRaisesRegex(ValueError, "resources are missing"):
            runtime.worker_submit(self.io.cli, "feature", self.ticket, "dev", "agent-dev", "review", base=fx.SHA_BASE)
        self.assertNotIn("mtw_candidate", self.item["metadata"])
        self.prepare()
        handoff.require_ready(self.item)

    def test_preflight_omits_only_unchanged_evidence_and_rechecks_the_written_snapshot(self):
        self.prepare()
        meta = self.item["metadata"]
        meta[handoff.CHECKLIST] = handoff.update(self.item, finding(), "review-1", "candidate-1")
        fields = handoff.worker_evidence("dev", self.item)
        ref = fields["handoff_ref"]

        def read():
            return runtime.worker_preflight(self.io.cli, "feature", self.ticket, "dev", "agent-dev", known_handoff=ref)

        same = read()
        self.assertTrue(same["handoff_unchanged"])
        self.assertNotIn("rework_checklist", same)
        self.assertEqual(same["status"], "ready")
        meta[handoff.CHECKLIST] = handoff.update(self.item, finding("投稿"), "review-2", "candidate-2")
        changed = read()
        self.assertNotEqual(changed["handoff_ref"], ref)
        self.assertIn("投稿", str(changed["rework_checklist"]))
        original = self.io.cli

        def race(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[:3] == ("issue", "metadata", "set"):
                meta.pop(handoff.CHECKLIST)
            return result

        with patch.object(self.io, "cli", side_effect=race), self.assertRaisesRegex(ValueError, "changed"):
            read()

    def test_incomplete_plan_or_wrong_identity_cannot_be_recorded(self):
        value = plan()
        value["post_merge"][0]["owner"] = ""
        with self.assertRaises(ValueError):
            self.prepare(value)
        self.assertNotIn(handoff.ACCEPTANCE, self.item["metadata"])
        self.item["assignee_id"] = "other"
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertNotIn(handoff.ACCEPTANCE, self.item["metadata"])

    def test_dev_cannot_bypass_preparation_by_submitting_directly(self):
        with self.assertRaisesRegex(ValueError, "acceptance preparation"):
            runtime.worker_submit(self.io.cli, "feature", self.ticket, "dev", "agent-dev", "review", base=fx.SHA_BASE)
        self.assertNotIn("mtw_candidate", self.item["metadata"])

    def test_review_and_verify_findings_accumulate_and_require_all_regression_cases(self):
        meta = self.item["metadata"]
        meta[handoff.CHECKLIST] = handoff.update(self.item, finding("换机"), "review-1", "candidate-1")
        meta[handoff.CHECKLIST] = handoff.update(self.item, resolution("换机"), "dev-2", "candidate-2", resolving=True)
        meta[handoff.CHECKLIST] = handoff.update(self.item, finding("投稿"), "verify-2", "candidate-2")
        ledger = handoff.context(self.item)["rework_checklist"]
        self.assertEqual([r["case"] for r in ledger["items"][0]["cases"]], ["换机", "投稿"])
        self.assertEqual(ledger["items"][0]["returns"], 2)
        self.assertIn("rework_guidance", handoff.context(self.item))
        with self.assertRaisesRegex(ValueError, "every recorded case"):
            handoff.update(self.item, resolution("投稿"), "dev-3", "candidate-3", resolving=True)
        meta[handoff.CHECKLIST] = handoff.update(self.item, resolution("换机", "投稿", "本人正例"), "dev-3", "candidate-3", resolving=True)
        self.assertEqual(handoff.checklist(self.item)["items"][0]["resolution"]["candidate"], "candidate-3")

    def test_review_rejection_records_findings_before_result_and_rejects_changed_candidate(self):
        meta = self.item["metadata"]
        cand = f"100.d.dev.agent-dev:{fx.SHA_BASE}:{fx.SHA_BASE}:-:-:{fx.SHA_TREE}"
        self.item.update(status="in_review", assignee_id="agent-review")
        self.item["labels"].append(dict(name="mtw:review:pending"))
        ticket = "200.r.review.agent-review"
        meta.update(mtw_candidate=cand, mtw_ticket=ticket,
                    mtw_native_claim=json.dumps(dict(ticket=ticket, role="review", agent="agent-review", run_id="review", input=cand)))
        self.io.runs["feature"] = [dict(id="review", status="running", agent_id="agent-review")]
        with self.assertRaisesRegex(ValueError, "requires --checklist-file"):
            runtime.worker_submit(self.io.cli, "feature", ticket, "review", "agent-review", "reject")
        payload = self.file("findings.json", finding())
        before = copy.deepcopy(meta)
        meta["mtw_candidate"] = "changed"
        with self.assertRaisesRegex(ValueError, "candidate changed"):
            runtime.worker_submit(self.io.cli, "feature", ticket, "review", "agent-review", "reject", checklist_file=payload)
        meta.update(before)
        runtime.worker_submit(self.io.cli, "feature", ticket, "review", "agent-review", "reject", checklist_file=payload)
        self.assertEqual(handoff.checklist(self.item)["items"][0]["candidate"], cand)
        self.assertEqual(meta["mtw_result"], ticket + ":reject")

    def test_open_findings_cannot_be_omitted_from_dev_resubmission(self):
        self.prepare()
        self.item["metadata"][handoff.CHECKLIST] = handoff.update(self.item, finding(), "review-1", "candidate-1")
        with self.assertRaisesRegex(ValueError, "Open findings"):
            runtime.worker_submit(self.io.cli, "feature", self.ticket, "dev", "agent-dev", "review", base=fx.SHA_BASE)
        with self.assertRaisesRegex(ValueError, "every recorded case"):
            runtime.worker_submit(self.io.cli, "feature", self.ticket, "dev", "agent-dev", "review", base=fx.SHA_BASE,
                                  checklist_file=self.file("bad.json", resolution("其他样例")))
        self.assertNotIn("mtw_candidate", self.item["metadata"])

    def test_interrupted_checklist_submission_is_idempotent_for_the_same_ticket(self):
        meta = self.item["metadata"]
        recorded = handoff.update(self.item, finding(), "review-1", "candidate-1")
        meta[handoff.CHECKLIST] = recorded
        self.assertEqual(handoff.update(self.item, finding(), "review-1", "candidate-1"), recorded)
        resolved = handoff.update(self.item, resolution(), "dev-2", "candidate-2", resolving=True)
        meta[handoff.CHECKLIST] = resolved
        self.assertEqual(handoff.update(self.item, resolution(), "dev-2", "candidate-2", resolving=True), resolved)
        handoff.require_resolved(self.item)
        meta[handoff.CHECKLIST] = handoff.update(self.item, finding("投稿"), "verify-2", "candidate-2")
        self.assertEqual(handoff.checklist(self.item)["items"][0]["previous_resolution"]["candidate"], "candidate-2")
        with self.assertRaises(ValueError):
            handoff.require_resolved(self.item)

    def test_acceptance_and_findings_from_another_issue_are_rejected(self):
        self.prepare()
        self.item["metadata"][handoff.CHECKLIST] = handoff.update(self.item, finding(), "r", "c")
        self.item["id"] = "other"
        with self.assertRaises(ValueError):
            handoff.prepared(self.item)
        with self.assertRaises(ValueError):
            handoff.checklist(self.item)

    def test_free_form_acceptance_evidence_is_redacted_in_worker_context(self):
        value = plan()
        value["resources"][0]["evidence"] = "password=fixture-only"
        self.prepare(value)
        self.assertNotIn("fixture-only", json.dumps(handoff.context(self.item)))

    def test_resolution_case_names_are_redacted_without_collapsing_distinct_examples(self):
        cases = ("login token=a-secret", "login token=b-secret")
        meta = self.item["metadata"]
        meta[handoff.CHECKLIST] = handoff.update(self.item, finding(*cases), "review", "candidate")
        meta[handoff.CHECKLIST] = handoff.update(self.item, resolution(*cases), "dev", "fixed", resolving=True)
        shown = handoff.context(self.item)
        self.assertNotIn("-secret", json.dumps(shown))
        self.assertEqual(len(shown["rework_checklist"]["items"][0]["resolution"]["cases"]), 2)
        self.assertEqual(list(handoff.checklist(self.item)["items"][0]["resolution"]["cases"]), list(cases))

    def test_verify_rejection_requires_and_preserves_candidate_bound_findings(self):
        work = self.home / "work"
        work.mkdir()
        io = vf.FakeVerifyIO(str(work))
        fixture = vf.NativeVerifyTests()
        ticket = f"500.n5.verify.{vf.VER_ID}"
        claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket=ticket)
        io.runs[vf.ISSUE_ID].append(dict(id="verify", status="running", agent_id=vf.VER_ID))
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="verify"))
        worker = fixture._make_verifier(io)
        worker.preflight()
        blocked = worker.report_failure(ticket, "reject")
        self.assertIn("missing_or_invalid_rework_checklist", blocked["reasons"])
        self.assertNotIn("mtw_result", meta)
        result = worker.report_failure(ticket, "reject", checklist_file=self.file("verify.json", finding()))
        self.assertTrue(result["ok"], result)
        self.assertEqual(handoff.checklist(io.issues[vf.ISSUE_ID])["items"][0]["candidate"], meta["mtw_candidate"])


if __name__ == "__main__":
    unittest.main()
