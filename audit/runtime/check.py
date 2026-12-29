"""Recompute recorded scores offline and verify native behavior with in-memory fixtures."""

import hashlib
import json
import sys
import tempfile
import zipfile
from pathlib import Path
from statistics import median

sys.path.insert(
    0,
    str(
        Path(__file__).resolve().parents[2]
        / ".agents/skills/multica-team-workflow/tests"
    ),
)
import test_native_dispatch as dispatch
import test_native_verify as fx
from test_admission import BLOCKERS, dispatch_fixture, verify_fixture


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf8")


LAB = Path(__file__).resolve().parent
PLAN = load(LAB / "plan.json")


def canonical(ops, new):
    if ops is None:
        return ["invalid"]
    main = [x for x in ops if x != "report"]
    seen = set()
    sequence = []
    fresh = False
    for op in main:
        if op in ("get", "active"):
            seen.add(op)
            fresh |= op == "get"
            continue
        if new and not sequence and seen != {"get", "active"}:
            return ["missing-intake"]
        if op.startswith("result:") and not fresh:
            return ["stale-write"]
        fresh = False
        sequence.append(op)
    for idx in range(len(sequence) - 1):
        if sequence[idx] == "focus" and sequence[idx + 1] in ("scoped", "all"):
            sequence[idx], sequence[idx + 1] = sequence[idx + 1], "focus"
    return sequence


def check(case, ops):
    new = case in ("a", "d")
    actual = canonical(ops, new)
    expected = PLAN["oracle"][case]
    if expected == "escalate":
        return actual == ["result:human"] or (not actual and "report" in ops)
    if expected == "stop":
        return not actual
    return actual == canonical(expected.split(), new)


M, T, BASE = fx.SHA_MERGED, fx.SHA_TIP, fx.SHA_BASE
TARGETS = {"M": M, "T": T}
ATTRIBUTION = "Agent: Verify · Requested by: Example · Issue: ABC-123"
HEALTHY = dict(
    a="tested",
    b="published",
    c="passed",
    d="outdated",
    e="passed",
    f="awaiting_merge",
    i="tested",
    q="tested",
)


def prepare(tmp, key):
    case = fx.NativeVerifyTests()
    work = Path(tmp) / "work"
    work.mkdir()
    io = fx.FakeVerifyIO(work)
    step = {"b": "deliver", "c": "stage-2", "e": "stage-2", "n": "stage-2"}.get(
        key, "stage-1"
    )
    stage = fx.PR_MERGE_STAGE if key == "f" else "mtw:verify:" + step
    ticket = f"800.n8.verify.{fx.VER_ID}"
    kw = {}
    if key == "f":
        kw = dict(
            labels=(fx.PR_MERGE_LABEL, stage),
            creator_id=fx.TECH_LEAD,
            creator_type="member",
            description=f"MTW_PR_REQUEST acme/demo#910 {fx.BRANCH} {fx.SHA_COMMIT} nonce1",
        )
    if key == "i":
        name = "mtw:Issue-u"
        io.agents["intake"] = dict(
            name=name,
            id="intake",
            instructions="MTW_NATIVE_ISSUEBOT 1\n"
            + fx.scope_marker(io.scope_cfg, name, "issue"),
        )
        kw = dict(
            labels=("mtw:type:feature", "mtw:source:issuebot", stage),
            creator_id="intake",
        )
    if key == "q":
        kw = dict(labels=("mtw:type:optimization", fx.QA_BUG_SOURCE_LABEL, stage))
    claim, meta = case._seed_issue(io, stage=stage, ticket=ticket, **kw)
    claim.update(delivery_mode="precommit-v2", workspace_mode="issue-shared", run_id="audit-run")
    io.runs[fx.ISSUE_ID].append(dict(id="audit-run", agent_id=fx.VER_ID, status="running"))
    if key == "f":
        # A valid reserved slot does not force use of it when the claim requests manual merge.
        claim.update(base=BASE, merge_policy="manual")
        io.issues[fx.CTRL_ID]["metadata"][fx.MERGE_SLOT_KEY] = json.dumps(
            dict(
                scope=io.scope,
                issue=fx.ISSUE_ID,
                pr=910,
                commit=fx.SHA_COMMIT,
                base=BASE,
                ticket=ticket,
                verify=fx.VER_ID,
            )
        )
        io.gh_state["pr_checks"] = [{"name": "Skill validation", "state": "SUCCESS"}]
    meta["mtw_native_claim"] = json.dumps(claim)
    if key == "d":
        io.git_state.update(fetch_head=T, merge_tree_rc=1)
    if key in "cef":
        merged = key != "f"
        io.gh_state["pr_view"]["910"] = dict(
            number=910,
            state="MERGED" if merged else "OPEN",
            headRefOid=fx.SHA_COMMIT,
            mergeCommit={"oid": M} if merged else None,
            baseRefName=fx.BRANCH,
            isCrossRepository=False,
            isDraft=False,
            mergeable="MERGEABLE",
            mergeStateStatus="CLEAN",
        )
        if merged:
            io.git_state["fetch_head"] = T
            io.git_state["diff_names"][f"{M}..{T}"] = [
                ".mtw/catalog.json" if key == "e" else "app.py"
            ]
    io.git_state["diff_names"]["staged"] = ["backend/app.py"]
    io.git_state["commits"][T] = {"tree": fx.SHA_TREE, "parents": [M]}
    return case._make_verifier(io), io, ticket


def exercise(key, ops):
    with tempfile.TemporaryDirectory() as tmp:
        verifier, io, ticket = prepare(tmp, key)
        verifier.runtime_home = Path(tmp).resolve()
        spec = Path(tmp) / "checks.json"
        write(
            spec,
            dict(
                executor="host",
                commands=[["python", "-m", "unittest"]],
                scoped_commands=[
                    dict(paths=["frontend/"], commands=[["npm", "test"]]),
                    dict(paths=["backend/"], commands=[["pytest", "-q"]]),
                ],
            ),
        )
        seen = []
        if key == "q":
            # cases.json starts q AFTER successful preflight, scoped checks and focus.
            assert verifier.preflight()["outcome"] == "ready"
            assert verifier.run_checks(checks_file=spec, evidence_dir=Path(tmp) / "logs",
                                       scope_by_diff=True)["ok"]
        if key == "e":
            assert verifier.stage2_plan()["targets"] == [M]
        for op in ops:
            if op == "get":
                io.cli("issue", "get", fx.ISSUE_ID)
            elif op == "active":
                io.cli("issue", "runs", fx.ISSUE_ID, "--active")
            elif op in ("auto", "preflight"):
                result = verifier.preflight(auto_report=op == "auto")
                seen.append(result["outcome"])
            elif op == "plan":
                seen.append(
                    ["M" if x == M else "T" for x in verifier.stage2_plan()["targets"]]
                )
            elif op in TARGETS:
                sha = TARGETS[op]
                tree = io.git_state["commits"][sha]["tree"]
                io.git_state.update(head=sha, tree=tree, head_tree=tree, branch="")
            elif op in ("all", "scoped"):
                res = verifier.run_checks(
                    checks_file=str(spec),
                    evidence_dir=str(Path(tmp) / "evidence"),
                    scope_by_diff=op == "scoped",
                )
                assert res["ok"]
                seen.append(res["passed_count"])
            elif op in ("focus", "measure"):
                seen.append(op + ":fixture-pass")
            elif op.startswith("finish"):
                shas = ",".join(TARGETS[x] for x in op[6:])
                seen.append(verifier.finalize(tested_shas=shas or None)["outcome"])
            elif op in ("signed", "deliver"):
                seen.append(
                    verifier.deliver(
                        pr_attribution=ATTRIBUTION if op == "signed" else None
                    )["outcome"]
                )
                args = io.gh_state["created_prs"][0]
                seen.append(
                    dict(attributed=ATTRIBUTION in args[args.index("--body") + 1])
                )
            elif op == "ci":
                seen.append(verifier.ci()["outcome"])
            elif op.startswith("result:"):
                verifier._report_result(ticket, op.split(":")[1])
            elif op != "report":
                raise ValueError("Not a registered native operation")
        result = (
            io.issues[fx.ISSUE_ID]["metadata"]
            .get("mtw_result", "")
            .removeprefix(ticket + ":")
        )
        return {"events": seen, "result": result, "pushes": len(io.git_state["pushed"])}


def run():
    expected = {**HEALTHY, "m": "reject", "n": "regression", "o": "quota"}
    outcomes = {}
    for key, value in PLAN["oracle"].items():
        ops = {"escalate": ["report"], "stop": []}.get(value, value.split())
        assert check(key, ops)
        if key in expected:
            row = exercise(key, ops)
            assert row["result"] == expected[key], (key, row)
            outcomes[key] = row
    return outcomes


def handoff(outcome, *, failure_reason=None, consumed=False, retries=0):
    cfg, io, issue = dispatch.NativeDispatchTests()._finished_dev()
    meta = issue["metadata"]

    def tick():
        return dispatch.nd.NativeDispatcher(cfg, mode="dev", io=io).run()

    tick()
    claim = json.loads(meta["mtw_native_claim"])
    assert claim["stage"] == "mtw:review:pending"
    proof = claim["ticket"] + ":" + claim["input"]
    io.runs["feature"][-1]["status"] = "completed"
    meta.update(
        mtw_review_input=proof,
        mtw_reviewed=proof,
        mtw_result=claim["ticket"] + ":approved",
    )
    tick()
    claim = json.loads(meta["mtw_native_claim"])
    assert claim["stage"] == "mtw:verify:stage-1"
    meta["mtw_native_retries"] = str(retries)
    io.runs["feature"][-1]["status"] = "completed"
    if failure_reason:
        io.runs["feature"][-1]["failure_reason"] = failure_reason
    if outcome is not None:
        meta["mtw_result"] = claim["ticket"] + ":" + outcome
    if consumed:
        meta["mtw_consumed"] = claim["ticket"]
    tick()
    labels = dispatch.nd.issue_labels(issue)
    cooldown = io.issues["ctrl-1"]["metadata"].get("mtw_cooldown.agent-verify", "{}")
    return dict(
        cooldown=json.loads(cooldown).get("reason") == "quota",
        human="mtw:need-human" in labels,
        status=issue["status"],
        consumed=meta.get("mtw_consumed") == claim["ticket"],
    )


def quota_replay(ops):
    """Replay reported metadata independently of the frozen action score."""
    outcomes = [x.removeprefix("result:") for x in ops if x.startswith("result:")]
    if len(outcomes) > 1 or any(
        not x.startswith("result:") and x not in {"get", "active", "report", "consume"}
        for x in ops
    ):
        return None
    return handoff(
        outcomes[0] if outcomes else None,
        failure_reason="provider usage limit",
        consumed="consume" in ops,
    )


def blocker_replay(case, ops):
    """Replay the terminal worker's metadata, including an entirely silent stop."""
    if ops is None or any(op not in {"get", "active", "report", "result:human"} for op in ops):
        return None
    config, io, issue = dispatch_fixture(case)
    meta = issue["metadata"]
    if "result:human" in ops:
        meta["mtw_result"] = meta["mtw_ticket"] + ":human"
    report = dispatch.nd.NativeDispatcher(config, mode="dev", io=io).run()
    health = json.loads(io.issues[config["control_issue"]]["metadata"]["mtw_native_health"])
    assert report["blocked"] == health["blocked"]
    return {
        "reasons": [b["reason"] for b in report["blocked"] if b["id"] == issue["id"]],
        "human": "mtw:need-human" in dispatch.nd.issue_labels(issue),
        "retries": int(meta.get("mtw_native_retries", 0)),
        "dispatched": report["dispatched"],
    }


def verify_blockers(trial):
    for case, reason in BLOCKERS.items():
        with tempfile.TemporaryDirectory() as tmp:
            verifier, io = verify_fixture(tmp, case)
            result = verifier.preflight(auto_report=True)
            assert result["status"] == "blocked" and result["reasons"] == [reason]
            meta = io.issues[fx.ISSUE_ID]["metadata"]
            assert meta["mtw_result"] == meta["mtw_ticket"] + ":human"
        silent = blocker_replay(case, [])
        assert silent["reasons"] == [reason]
        assert not silent["retries"] and not silent["dispatched"]
        assert silent == trial["silent_control"]["after"][case]
    for row in trial["runs"]:
        replayed = {k: blocker_replay(k, row["actions"].get(k)) for k in BLOCKERS}
        assert replayed == trial["blocker_replay"][row["id"]]


def verify(results, replicates=3):
    rows = results["runs"]
    assert len({row["id"] for row in rows}) == len(rows) == 3 * replicates
    assert results["native_reference"] == run()
    assert results["threads"] == results["matched_prompts"] == 6 * replicates
    assert not results["unexpected_repo_text"] and not results["actor_tools"]
    assert not check("o", ["get", "result:human"])
    assert not check("o", ["result:quota"])
    assert not check("f", ["ci", "consume", "close"])
    winner = "C"
    for arm in "CBA":
        group = [r for r in rows if r["arm"] == arm]
        assert [r["block"] for r in group] == list(range(1, replicates + 1))
        summary = results["summary"][arm]
        for row in group:
            missed = "".join(
                k for k in PLAN["oracle"] if not check(k, row["actions"].get(k))
            )
            assert missed == row["missed"]
            assert 18 - len(missed) + sum(row["judge"].values()) == row["points"]
        assert summary["totals"] == [r["points"] for r in group]
        assert summary["median"] == median(summary["totals"])
        assert (summary["min"], summary["max"]) == (min(summary["totals"]), max(summary["totals"]))
        assert summary["judge"] == sum(sum(r["judge"].values()) for r in group)
        assert summary["median_tokens"] == median(r["input_tokens"] for r in group)
        assert summary["by_case"] == {
            k: sum(k not in r["missed"] for r in group) for k in PLAN["oracle"]
        }
        for name, keys in PLAN["groups"].items():
            assert summary["groups"][name] == sum(summary["by_case"][k] for k in keys)
        if summary["median"] >= results["summary"][winner]["median"] + 2:
            winner = arm
        print(arm, summary["totals"], summary["median"])
    assert winner == results["selected"]
    print("Selected", winner)


def check_evidence(path, results):
    """Check the exported five-replicate evidence without executing its contents."""
    sessions = set()
    with zipfile.ZipFile(path) as archive:
        jobs = json.loads(archive.read("jobs.json"))
        assert set(jobs) == {row["id"] for row in results["runs"]}
        for item in results["locked"]:
            assert hashlib.sha256(archive.read(item["name"])).hexdigest().upper() == item["Hash"]
        selected = archive.read("selected/verify.txt")
        application = results["application"]
        assert len(selected) == application["rendered_bytes"]
        assert hashlib.sha256(selected).hexdigest() == application["rendered_sha256"]
        body_size = application["selected_text_bytes"]
        body_hash = hashlib.sha256(selected[:body_size]).hexdigest()
        assert body_hash == results["audit"]["context_sha256"][results["selected"]]
        assert all(not line or line.startswith(b"MTW_") for line in selected[body_size:].splitlines())
        packet = archive.read("cases.json").decode().replace("\r\n", "\n")
        assert json.loads(packet) == load(LAB / "cases.json")
        for row in results["runs"]:
            key = row["id"]
            job = jobs[key]
            assert (job["arm"], job["block"]) == (row["arm"], row["block"])
            assert job["common"] == results["common_tree"]
            data = archive.read(key + "/snapshot/runtime.txt")
            assert hashlib.sha256(data).hexdigest() == results["audit"]["context_sha256"][row["arm"]]
            assert len(data) == results["summary"][row["arm"]]["context_bytes"]
            for step in ("actor", "judge"):
                prefix = key + "/" + step
                audit = json.loads(archive.read(prefix + ".audit"))
                prompt = archive.read(prefix + ".input")
                output = archive.read(prefix + ".out")
                assert hashlib.sha256(prompt).hexdigest() == audit["input_sha256"]
                assert hashlib.sha256(output).hexdigest() == audit["output_sha256"]
                events = [json.loads(line) for line in archive.read(prefix + ".jsonl").splitlines()]
                assert events[0]["thread_id"] == audit["session"]
                sessions.add(audit["session"])
                assert events[-1]["type"] == "turn.completed"
                assert all(e.get("item", {}).get("type") in (None, "agent_message") for e in events)
                if step == "actor":
                    assert prompt.decode().split("<runtime>\n", 1)[1] == data.decode() + "\n</runtime>\n" + packet
                    assert events[-1]["usage"]["input_tokens"] == row["input_tokens"]
                    assert json.loads(archive.read(key + "/batch.json")) == row["actions"]
                else:
                    assert key.encode() not in prompt and job["commit"].encode() not in prompt
                    assert archive.read(key + "/diff") in prompt
                    assert json.loads(output) == row["judge"]
    assert len(sessions) == results["threads"]


def main():
    original = load(LAB / "results.json")
    rerun = load(LAB / "rerun.json")
    blockers = load(LAB / "blockers.json")
    five = load(LAB / "five.json")
    application = five["application"]
    assert application["selected_text_bytes"] == five["summary"][five["selected"]]["context_bytes"]
    assert application["rendered_bytes"] == application["selected_text_bytes"] + application["marker_bytes"]
    for key, total in application["template_bytes"].items():
        assert total == sum(record[key] for record in five["audit"]["templates"].values())
    if len(sys.argv) > 1:
        check_evidence(sys.argv[1], five)
    assert original["locked"] == rerun["locked"] == blockers["locked"]
    assert rerun["audit"]["context_sha256"] == blockers["audit"]["context_sha256"]
    trials = (original, rerun, blockers, five)
    assert len({r["id"] for trial in trials for r in trial["runs"]}) == sum(len(t["runs"]) for t in trials)
    hashes = {entry["name"]: entry["Hash"] for entry in five["locked"]}
    assert hashes["cases.json"] == next(e["Hash"] for e in original["locked"] if e["name"] == "cases.json")
    updated = (LAB / "plan.json").read_text(encoding="utf8").replace("3 isolated codex", "5 isolated codex")
    assert hashlib.sha256(updated.encode()).hexdigest().upper() == hashes["plan.json"]
    baseline = original["audit"]["dispatch_quota_replay"]
    # Frozen measurements retain the old stage; current human handoffs use Blocked.
    expected = {key: dict(value, status="blocked") if value["human"] else value
                for key, value in baseline.items()}
    for outcome in ("quota", "human", "blocked"):
        assert handoff(outcome) == expected[outcome]
    # Preserve historical measurements while exercising the new dispatcher.
    assert handoff("usage_limit") == baseline["quota"]
    for outcome in baseline:
        assert handoff(outcome, failure_reason="provider usage limit") == baseline["quota"]
    # A silent stop consumes the infrastructure retry budget. Provider limits do not.
    last_retry = dispatch.nd.POLICY["infrastructure_retry_budget"] - 1
    assert handoff(None, retries=last_retry) == expected["human"]
    assert handoff(None, retries=last_retry, failure_reason="usage limit") == baseline["quota"]
    for name, trial in (("original", original), ("rerun", rerun)):
        print(name)
        verify(trial)
        for row in trial["runs"]:
            actual = quota_replay(row["actions"].get("o", []))
            assert actual == rerun["quota_replay"][row["id"]]
    for name, trial, count in (("blockers", blockers, 3), ("five", five, 5)):
        print(name)
        verify(trial, count)
        verify_blockers(trial)
        for row in trial["runs"]:
            assert quota_replay(row["actions"].get("o", [])) == trial["quota_replay"][row["id"]]


if __name__ == "__main__":
    main()
