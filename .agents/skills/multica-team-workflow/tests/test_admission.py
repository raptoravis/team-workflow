import copy
import json
import tempfile
import unittest
from unittest.mock import Mock

import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import test_native_dispatch as dispatch
import test_native_verify as verify
from native_admission import stage_one_blocker
from native_contract import CI_REPAIR_LABEL, scope_digest

STAGE = "mtw:verify:stage-1"
BLOCKERS = {
    "g": "testbot_disallowed_type",
    "h": "qabot_disallowed_type",
    "j": "issue_workspace_not_ready",
    "l": "ci_origin_now_green",
}


def fixture(config, case):
    creator, source, kind = {
        "g": ("agent-test", "mtw:source:testbot", "mtw:type:optimization"),
        "h": ("agent-qa", "mtw:source:qabot", "mtw:type:feature"),
        "j": ("agent-qa", "mtw:source:qabot", "mtw:type:bug"),
        "l": ("agent-dispatch", None, CI_REPAIR_LABEL),
    }[case]
    labels = [kind, STAGE, "mtw:attempt:0"]
    if source:
        labels.append(source)
    meta = {"mtw_native_scope": scope_digest(config)}
    if case == "j":
        meta["mtw_issue_workspace"] = json.dumps(
            {"state": "prepared", "path": "/do-not-open"}
        )
    if case == "l":
        meta["mtw_ci_origin"] = json.dumps(
            dict(
                scope=scope_digest(config),
                branch=config["branch"],
                repository=config["repository"],
                sha=verify.SHA_BASE,
                event="push",
                failures=[dict(workflow_id=10, run_id=55, attempt=1, job_id=2)],
            )
        )
    return creator, labels, meta


def snapshot(config, attempt=2, conclusion="success"):
    repo = {"full_name": config["repository"].removeprefix("github.com/")}
    return dict(
        total_count=1,
        workflow_runs=[
            dict(
                workflow_id=10,
                id=55,
                run_attempt=attempt,
                run_number=3,
                head_sha=verify.SHA_BASE,
                head_branch=config["branch"],
                event="push",
                status="completed",
                conclusion=conclusion,
                repository=repo,
                head_repository=repo,
            )
        ],
    )


def dispatch_fixture(case, assigned=True):
    cfg = dispatch.make_config()
    cfg["test_origin_agent_ids"] = ["agent-test"]
    io = dispatch.FakeIO(cfg)
    creator, labels, meta = fixture(cfg, case)
    meta["mtw_reviewed"] = "review-proof"
    if assigned:
        ticket = "100.n0.verify.agent-verify"
        meta.update(
            mtw_ticket=ticket,
            mtw_native_claim=json.dumps(
                dict(
                    ticket=ticket,
                    role="verify",
                    agent="agent-verify",
                    stage=STAGE,
                    state="assigned",
                    run_id="run",
                )
            ),
        )
    item = io.add_issue(
        "target",
        status="in_review",
        creator_id=creator,
        labels=labels,
        metadata=meta,
        assignee="agent-verify" if assigned else None,
    )
    if assigned:
        io.runs["target"] = [
            dict(id="run", status="completed", agent_id="agent-verify")
        ]
    io.gh_responses["actions/runs"] = snapshot(cfg)
    return cfg, io, item


def verify_fixture(tmp, case):
    harness = verify.NativeVerifyTests()
    io = verify.FakeVerifyIO(tmp)
    creator, labels, meta = fixture(io.scope_cfg, case)
    harness._seed_issue(
        io,
        stage=STAGE,
        ticket=f"500.n5.verify.{verify.VER_ID}",
        creator_id=creator,
        labels=labels,
        extra_meta=meta,
    )
    io.gh = Mock(return_value=snapshot(io.scope_cfg))
    return harness._make_verifier(io), io


class AdmissionTests(unittest.TestCase):
    def test_auto_report_records_specific_blocker_without_touching_worktree(self):
        for case, reason in BLOCKERS.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                worker, io = verify_fixture(tmp, case)
                io.git = Mock(side_effect=AssertionError("unexpected checkout access"))
                report = worker.preflight(auto_report=True)
                self.assertEqual(report["status"], "blocked")
                self.assertEqual(report["reasons"], [reason])
                meta = io.issues[verify.ISSUE_ID]["metadata"]
                self.assertEqual(
                    json.loads(meta["mtw_native_preflight"])["reasons"], [reason]
                )
                self.assertEqual(meta["mtw_result"], meta["mtw_ticket"] + ":human")
                self.assertNotIn("mtw_consumed", meta)

    def test_silent_or_unassigned_blockers_reach_dispatch_health(self):
        for case, reason in BLOCKERS.items():
            for assigned in (True, False):
                with self.subTest(case=case, assigned=assigned):
                    config, io, item = dispatch_fixture(case, assigned)
                    original = copy.deepcopy(item)
                    report = dispatch.nd.NativeDispatcher(
                        config, mode="dev", io=io
                    ).run()
                    health = json.loads(
                        io.issues["ctrl-1"]["metadata"]["mtw_native_health"]
                    )
                    for view in (report, health):
                        self.assertEqual(view["blocked"], [dict(id="target", reason=reason)])
                        self.assertEqual(view["preflight_blocked"], 1)
                        self.assertEqual(view["dispatched"], 0)
                    self.assertNotIn("mtw_native_retries", item["metadata"])
                    if case in ("g", "h") or (not assigned and case == "j"):
                        self.assertEqual(item, original)
                    else:
                        self.assertIn("mtw:need-human", dispatch.nd.issue_labels(item))
                        if case == "l":
                            self.assertTrue(json.loads(item["metadata"]["mtw_ci_origin"]).get("escalated"))

    def test_reassigned_or_contended_issue_only_reports_locally(self):
        for race in ("reassigned", "contended"):
            with self.subTest(race=race), tempfile.TemporaryDirectory() as tmp:
                worker, io = verify_fixture(tmp, "l")
                if race == "reassigned":

                    def reassign(*args):
                        io.issues[verify.ISSUE_ID]["assignee_id"] = "other"
                        return snapshot(io.scope_cfg)

                    io.gh.side_effect = reassign
                else:
                    io.runs[verify.ISSUE_ID].extend(
                        dict(id=n, status="running", agent_id=verify.VER_ID)
                        for n in ("a", "b")
                    )
                self.assertEqual(
                    worker.preflight(auto_report=True)["status"], "blocked"
                )
                meta = io.issues[verify.ISSUE_ID]["metadata"]
                self.assertNotIn("mtw_result", meta)
                self.assertNotIn("mtw_native_preflight", meta)

    def test_invalid_source_outside_scope_is_ignored(self):
        config, io, item = dispatch_fixture("g")
        item["metadata"]["mtw_native_scope"] = "elsewhere"
        original = copy.deepcopy(item)
        report = dispatch.nd.NativeDispatcher(config, mode="dev", io=io).run()
        self.assertEqual(report["blocked"], [])
        self.assertEqual(item, original)

    def test_incomplete_snapshot_blocks_without_reassigning_or_spending_retries(self):
        config, io, item = dispatch_fixture("l")
        io.gh_responses["actions/runs"]["total_count"] = 2
        original = copy.deepcopy(item)
        report = dispatch.nd.NativeDispatcher(config, mode="dev", io=io).run()
        self.assertIn(dict(id="target", reason="ci_origin_unverified"), report["blocked"])
        self.assertEqual(item, original)
        from datetime import timedelta
        notifier = Mock()
        io.now_dt += timedelta(minutes=16)
        io.issues["ctrl-1"]["metadata"]["mtw_native_ci_heartbeat"] = io.now().isoformat()
        later = dispatch.nd.NativeDispatcher(config, mode="dev", io=io, notifier=notifier).run()
        notifier.notify.assert_not_called()
        self.assertEqual(later["ci_origin_wait"], report["ci_origin_wait"])
        self.assertEqual(item, original)

    def test_ci_checks_latest_attempt_of_the_right_workflow(self):
        config = dispatch.make_config()
        _, labels, meta = fixture(config, "l")
        origin = json.loads(meta["mtw_ci_origin"])
        red = snapshot(config, 1, "failure")
        unrelated = snapshot(config)
        unrelated["workflow_runs"][0].update(workflow_id=11, id=56)
        mixed = dict(
            total_count=2,
            workflow_runs=red["workflow_runs"] + unrelated["workflow_runs"],
        )
        for response, expected in [
            (red, None),
            (mixed, None),
            (snapshot(config), "ci_origin_now_green"),
            (snapshot(config, conclusion="failure"), "ci_origin_superseded"),
            (unrelated, "ci_origin_unverified"),
            ({}, "ci_origin_unverified"),
        ]:
            with self.subTest(response=response):
                self.assertEqual(
                    stage_one_blocker(
                        config, labels, {}, origin, Mock(return_value=response)
                    ),
                    expected,
                )
        self.assertEqual(
            stage_one_blocker(
                config, labels, {}, origin, Mock(side_effect=RuntimeError())
            ),
            "ci_origin_unverified",
        )

    def test_ci_origin_now_green_when_newer_branch_tip_passes_failed_workflow(self):
        config = dispatch.make_config()
        _, labels, meta = fixture(config, "l")
        origin = json.loads(meta["mtw_ci_origin"])
        new_tip = "f" * 40
        red_origin = snapshot(config, 1, "failure")
        green_tip = snapshot(config, 1, "success")
        green_tip["workflow_runs"][0]["head_sha"] = new_tip

        def fake_gh(*args):
            url = args[1] if len(args) > 1 else ""
            if "git/ref/heads/" in url:
                return {"object": {"sha": new_tip}}
            if f"head_sha={new_tip}" in url:
                return green_tip
            return red_origin

        self.assertEqual(
            stage_one_blocker(config, labels, {}, origin, fake_gh),
            "ci_origin_now_green",
        )

    def test_ci_origin_allows_newer_green_tip_when_human_resumed(self):
        config = dispatch.make_config()
        _, labels, meta = fixture(config, "l")
        origin = json.loads(meta["mtw_ci_origin"])
        origin["human_resumed"] = True
        new_tip = "f" * 40
        red_origin = snapshot(config, 1, "failure")
        green_tip = snapshot(config, 1, "success")
        green_tip["workflow_runs"][0]["head_sha"] = new_tip

        def fake_gh(*args):
            url = args[1] if len(args) > 1 else ""
            if "git/ref/heads/" in url:
                return {"object": {"sha": new_tip}}
            if f"head_sha={new_tip}" in url:
                return green_tip
            return red_origin

        self.assertIsNone(stage_one_blocker(config, labels, {}, origin, fake_gh))
        # If the exact failing SHA itself re-ran and passed, it still blocks.
        self.assertEqual(
            stage_one_blocker(config, labels, {}, origin, Mock(return_value=snapshot(config))),
            "ci_origin_now_green",
        )

    def test_pre_dispatch_gates_ci_repair_before_dev_and_review_then_allows_human_resume(self):
        cfg = dispatch.make_config()
        io = dispatch.FakeIO(cfg)
        origin = dict(
            scope=scope_digest(cfg),
            branch=cfg["branch"],
            repository=cfg["repository"],
            sha=verify.SHA_BASE,
            event="push",
            failures=[dict(workflow_id=10, run_id=55, attempt=1, job_id=2)],
        )
        new_tip = "f" * 40
        red_origin = snapshot(cfg, 1, "failure")
        green_tip = snapshot(cfg, 1, "success")
        green_tip["workflow_runs"][0]["head_sha"] = new_tip

        def fake_gh(*args):
            url = args[1] if len(args) > 1 else ""
            if "git/ref/heads/" in url:
                return {"object": {"sha": new_tip}}
            if f"head_sha={new_tip}" in url:
                return green_tip
            return red_origin

        io.gh = fake_gh
        item = io.add_issue(
            "ci-todo",
            status="todo",
            creator_id="agent-dispatch",
            labels=[CI_REPAIR_LABEL, "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": scope_digest(cfg),
                "mtw_ci_origin": json.dumps(origin),
            },
        )
        # 1) Before Dev runs: tip is green -> fail-fast escalate without dispatching Dev.
        rep1 = dispatch.nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(rep1["dispatched"], 0)
        self.assertEqual(rep1["preflight_blocked"], 1)
        self.assertEqual(rep1["blocked"], [dict(id="ci-todo", reason="ci_origin_now_green")])
        self.assertIn("mtw:need-human", dispatch.nd.issue_labels(item))
        self.assertTrue(json.loads(item["metadata"]["mtw_ci_origin"]).get("escalated"))
        self.assertEqual(item["status"], "blocked")

        # 2) Restore Todo, unassign, then remove the flag -> dispatch Dev with a fresh ticket.
        item.update(status="todo", assignee_id=None)
        item["labels"] = [l for l in item["labels"] if l["name"] != "mtw:need-human"]
        rep2 = dispatch.nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(rep2["dispatched"], 1)
        self.assertEqual(item["assignee_id"], "agent-dev")
        saved_origin = json.loads(item["metadata"]["mtw_ci_origin"])
        self.assertTrue(saved_origin.get("human_resumed"))
        self.assertNotIn("escalated", saved_origin)

        # 3) Unresumed ci-repair in mtw:review:pending also fails fast before dispatching Review.
        rev_item = io.add_issue(
            "ci-rev",
            status="in_review",
            creator_id="agent-dispatch",
            labels=[CI_REPAIR_LABEL, "mtw:review:pending", "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": scope_digest(cfg),
                "mtw_ci_origin": json.dumps(origin),
                "mtw_candidate": "100.n0.dev.agent-dev:" + verify.SHA_BASE + ":" + verify.SHA_BASE + ":-:-:" + verify.SHA_TREE,
            },
        )
        rep3 = dispatch.nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(rep3["dispatched"], 0)
        self.assertIn(dict(id="ci-rev", reason="ci_origin_now_green"), rep3["blocked"])
        self.assertIn("mtw:need-human", dispatch.nd.issue_labels(rev_item))
        self.assertEqual(rev_item["status"], "blocked")
        rev_item.update(status="in_review", assignee_id=None)
        rev_item["labels"] = [l for l in rev_item["labels"] if l["name"] != "mtw:need-human"]
        rep4 = dispatch.nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(rep4["dispatched"], 1)
        self.assertEqual(rev_item["assignee_id"], "agent-review")
        self.assertIn("mtw:review:pending", dispatch.nd.issue_labels(rev_item))

    def test_legacy_human_escalated_ci_repair_marks_human_resumed_on_resume(self):
        cfg = dispatch.make_config()
        io = dispatch.FakeIO(cfg)
        origin = dict(
            scope=scope_digest(cfg),
            branch=cfg["branch"],
            repository=cfg["repository"],
            sha=verify.SHA_BASE,
            event="push",
            failures=[dict(workflow_id=10, run_id=55, attempt=1, job_id=2)],
        )
        new_tip = "f" * 40
        red_origin = snapshot(cfg, 1, "failure")
        green_tip = snapshot(cfg, 1, "success")
        green_tip["workflow_runs"][0]["head_sha"] = new_tip

        def fake_gh(*args):
            url = args[1] if len(args) > 1 else ""
            if "git/ref/heads/" in url:
                return {"object": {"sha": new_tip}}
            if f"head_sha={new_tip}" in url:
                return green_tip
            return red_origin

        io.gh = fake_gh
        prior_ticket = "100.n0.dev.agent-dev"
        item = io.add_issue(
            "ci-legacy",
            status="todo",
            creator_id="agent-dispatch",
            labels=[CI_REPAIR_LABEL, "mtw:attempt:0"],
            metadata={
                "mtw_native_scope": scope_digest(cfg),
                "mtw_ci_origin": json.dumps(origin),
                "mtw_consumed": prior_ticket,
                "mtw_result": f"{prior_ticket}:human",
            },
        )
        rep = dispatch.nd.NativeDispatcher(cfg, mode="dev", io=io).run()
        self.assertEqual(rep["dispatched"], 1)
        self.assertEqual(item["assignee_id"], "agent-dev")
        self.assertTrue(json.loads(item["metadata"]["mtw_ci_origin"]).get("human_resumed"))
