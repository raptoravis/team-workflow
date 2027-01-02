"""Offline latency and memory comparisons. No live Multica, GitHub or model calls."""
import json
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
import subprocess
import tempfile
import time
import tracemalloc
from unittest.mock import patch

import env_isolation  # noqa: F401
import check_runtime
import dev_checks
import dispatch_runtime
import execution_registry
import native_dispatch as nd
import native_verify as nv
import project_rsi
import project_rsi_cases
import worker_context
import test_native_dispatch as dispatch
import test_native_verify as verify
import test_project_rsi as rsi_fixture
import test_dev_progress as progress_fixture
import test_execution_registry as environment_fixture

SAMPLES = 5


def compare(operation):
    timings = [[], []]
    reference = None
    for i in range(SAMPLES):
        for concurrent in (i % 2, 1 - i % 2):
            ms, outcome = operation(bool(concurrent))
            if reference is not None and outcome != reference:
                raise RuntimeError("Serial and concurrent results differ")
            reference = outcome
            timings[concurrent].append(ms)
    serial, parallel = (round(median(v), 2) for v in timings)
    return dict(serial_ms=serial, parallel_ms=parallel, speedup=round(serial / parallel, 2), **reference)


def worker_environment(concurrent):
    fx = environment_fixture.ExecutionRegistryTests()
    try:
        fx.setUp()
        caps = environment_fixture.profile()
        execution_registry.observe(fx.cli, fx.item, fx.claim, caps)
        calls = []

        def read(*args):
            calls.append(args)
            time.sleep(.025)
            return fx.cli(*args)

        with patch.object(nd.multica_api, "is_real_cli", return_value=concurrent):
            start = time.perf_counter()
            changed, ctrl = execution_registry.observe_with_control(read, fx.item, fx.claim, caps)
            elapsed = time.perf_counter() - start
        if changed or ctrl["metadata"] != fx.control or len(calls) != 3:
            raise RuntimeError("Unexpected environment reads or writes")
        return elapsed * 1000, dict(read_ms=25, reads=len(calls), writes=0)
    finally:
        fx.doCleanups()


def staged_snapshot():
    """Time the same five local Git commands against one unchanged repository."""
    with tempfile.TemporaryDirectory() as home:
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=home, timeout=30).decode()

        git("init", "--quiet")
        git("-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false",
            "commit", "--quiet", "--allow-empty", "-m", "base")
        base = git("rev-parse", "HEAD").strip()
        (Path(home) / "example.txt").write_bytes(b"candidate\n")
        git("add", "example.txt")
        tree = git("write-tree").strip()
        parallel = dispatch_runtime.parallel_reads

        def run(concurrent):
            execute = parallel if concurrent else lambda jobs: {k: f() for k, f in jobs.items()}
            with patch.object(dispatch_runtime, "parallel_reads", execute):
                start = time.perf_counter()
                snap = dispatch_runtime.snapshot_staged_tree(base, git_fn=git)
                elapsed = time.perf_counter() - start
            if snap != dict(base=base, head=base, tree=tree):
                raise RuntimeError("Changed staged evidence")
            return elapsed * 1000, dict(commands=5)

        return compare(run)


def dispatch_active(concurrent):
    cfg = dispatch.make_config()
    io = dispatch.FakeIO(cfg)
    for i in range(12):
        key, ticket = f"item-{i}", f"100.n{i}.dev.agent-dev"
        claim = dict(ticket=ticket, role="dev", agent="agent-dev", state="assigned", run_id=f"r{i}")
        io.add_issue(key, status="in_progress", assignee="agent-dev", creator_id="agent-issue",
                     labels=("mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0"),
                     metadata=dict(mtw_native_scope=io.scope, mtw_native_claim=json.dumps(claim), mtw_ticket=ticket))
        io.runs[key].append(dict(id=claim["run_id"], status="running", agent_id=claim["agent"]))
    with tempfile.TemporaryDirectory() as home:
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.runtime_home = Path(home).resolve()
        d._inspect_pools()
        original = d._issue_runs

        def delayed(*args, **kwargs):
            time.sleep(.030)
            return original(*args, **kwargs)

        with patch.object(d, "_issue_runs", side_effect=delayed) as calls, \
                patch.object(nd.multica_api, "is_real_cli", return_value=concurrent):
            start = time.perf_counter()
            d._run_dev_lane(list(io.issues.values()))
            elapsed = time.perf_counter() - start
        if (d.report["waiting"], d.writes, calls.call_count) != (12, 0, 12):
            raise RuntimeError("Active tickets were changed or additional reads issued")
        return elapsed * 1000, dict(read_ms=30, reads=calls.call_count, writes=d.writes)


def dispatch_queue(concurrent):
    """Eight unstarted issues. Delay the missing descriptions, never the mandatory fresh claim checks."""
    cfg = dispatch.make_config()
    io = dispatch.FakeIO(cfg)
    inputs = []
    for i in range(8):
        row = io.add_issue(f"ready-{i}", creator_id="agent-issue",
                           labels=("mtw:type:feature", "mtw:source:issuebot", "mtw:attempt:0"),
                           metadata=dict(mtw_native_scope=io.scope), description="ordinary task")
        inputs.append({k: v for k, v in row.items() if k != "description"})
    with tempfile.TemporaryDirectory() as home:
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.runtime_home = Path(home).resolve()
        d._verify_control()
        d._inspect_pools()
        d._autopilots = {"dev": io.autopilots["ap-dev"]}
        first = {i["id"] for i in inputs}
        original = io.cli

        def delayed(*args, **kwargs):
            if args[:2] == ("issue", "get") and args[2] in first:
                first.remove(args[2])
                time.sleep(.025)
            return original(*args, **kwargs)

        io.cli = io._cli = delayed
        parallel = nd.multica_api.parallel_reads
        def execute(jobs, **kwargs):
            # Keep transition reads unchanged; toggle only the queue detail batch.
            if not concurrent and all(key.startswith("ready-") for key in jobs):
                return {key: read() for key, read in jobs.items()}
            return parallel(jobs, **kwargs)

        with patch.object(nd.multica_api, "is_real_cli", side_effect=lambda fn: fn is delayed), \
                patch.object(nd.multica_api, "parallel_reads", side_effect=execute):
            start = time.perf_counter()
            d._dispatch_dev_items(inputs, {})
            elapsed = time.perf_counter() - start
        started = [r["id"] for r in inputs if io.runs[r["id"]]]
        if first or not started or len(started) != d.report["dispatched"] or d.report["blocked"]:
            raise RuntimeError("Queue coverage or assignment changed")
        return elapsed * 1000, dict(read_ms=25, queue=len(inputs), started=started, writes=d.writes)


def merge_dispatch(concurrent):
    cfg, io = dispatch.NativeDispatchTests()._merge_ready()
    with tempfile.TemporaryDirectory() as home:
        d = nd.NativeDispatcher(cfg, mode="dev", io=io)
        d.runtime_home = Path(home).resolve()
        d._verify_control()
        d._autopilots = {"dev": io.autopilots["ap-dev"]}
        d._inspect_pools()
        item = io.cli("issue", "get", "bug-ci")
        original, parallel = io.cli, nd.multica_api.parallel_reads

        def delayed(*args, **kwargs):
            time.sleep(.010)
            result = original(*args, **kwargs)
            if args[:3] == ("issue", "metadata", "set"):
                return dict(io.issues[args[3]]["metadata"])
            return result

        def execute(jobs, **kwargs):
            if concurrent:
                return parallel(jobs, **kwargs)
            return {name: read() for name, read in jobs.items()}

        with patch.object(io, "cli", side_effect=delayed) as calls, \
                patch.object(nd.multica_api, "is_real_cli", return_value=True), \
                patch.object(nd.multica_api, "parallel_reads", side_effect=execute):
            start = time.perf_counter()
            d._run_dev_lane([item])
            elapsed = time.perf_counter() - start
        claim = json.loads(io.issues["bug-ci"]["metadata"]["mtw_native_claim"])
        slot = json.loads(io.issues["ctrl-1"]["metadata"][nd.MERGE_SLOT_KEY])
        if (claim["ticket"] != slot["ticket"] or claim["run_id"] != io.runs["bug-ci"][0]["id"]
                or len(io.runs["bug-ci"]) != 1 or d.report["dispatched"] != 1 or d.writes != 6):
            raise RuntimeError("Unexpected merge reservation, assignment or Run")
        return elapsed * 1000, dict(call_ms=10, reads=calls.call_count - d.writes, writes=d.writes)


def verify_context(concurrent):
    with tempfile.TemporaryDirectory() as home:
        io = verify.FakeVerifyIO(home)
        fixture = verify.NativeVerifyTests()
        claim, meta = fixture._seed_issue(io, stage="mtw:verify:stage-1", ticket="500.v.verify." + verify.VER_ID)
        meta["mtw_native_claim"] = json.dumps(dict(claim, run_id="r", state="assigned"))
        io.runs[verify.ISSUE_ID].append(dict(id="r", status="running", agent_id=verify.VER_ID))
        v = fixture._make_verifier(io)
        v.runtime_home = Path(home).resolve()

        def delayed(*args, **kwargs):
            time.sleep(.025)
            return io.cli(*args, **kwargs)

        with patch.object(nv.multica_api, "cli", side_effect=delayed) as calls:
            v.io = nv.VerifyIO(workspace_id=verify.WS, cli_fn=None if concurrent else calls)
            start = time.perf_counter()
            ctx = v._load_context()
            current = v._current_assignment(ctx, require_active=True)
            elapsed = time.perf_counter() - start
        if ctx["reasons"] or not current or calls.call_count != 7:
            raise RuntimeError("Verify ownership or read count changed")
        return elapsed * 1000, dict(read_ms=25, reads=calls.call_count)


def inspect_issues(concurrent):
    fx = rsi_fixture.ProjectRSI()
    try:
        fx.setUp()
        fx.items = [dict(fx.issue, id=f"id-{i}", identifier=f"T-{i}", status="in_progress", labels=[],
                         metadata=dict(mtw_native_scope=fx.scope)) for i in range(20)]
        reads = []

        def delayed(*args):
            if args[:2] in (("issue", "runs"), ("issue", "usage")):
                reads.append(args)
                time.sleep(.015)
            return fx.api(*args)

        with patch.object(project_rsi, "is_real_cli", return_value=concurrent):
            start = time.perf_counter()
            report = project_rsi.scan(fx.home, fx.state, delayed, fx.now)
            elapsed = time.perf_counter() - start
        if len(report["issues"]) != 20 or fx.writes or len(reads) != 40:
            raise RuntimeError("Inspection coverage changed")
        return elapsed * 1000, dict(read_ms=15, reads=len(reads), writes=len(fx.writes), counts=report["counts"])
    finally:
        fx.doCleanups()


def followup_cases(grouped):
    """Compare one read per case with a deduplicated scan using the same complete open inventory."""
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    state, active = dict(project="p", workspace="w"), {f"i-{i}" for i in range(4)}
    cases, calls = {}, []
    for n in range(24):
        iid = f"i-{n % 12}"
        case = dict(issue=iid, status="diagnosed", packet=dict(runs=[]))
        if iid not in active:
            case["outcome"] = dict(status="closed", issue_status="done", version=2, attributed=False,
                                   runs=0, succeeded=0, at=now.isoformat())
        cases[str(n)] = case

    def read(kind, action, iid):
        if kind != "issue" or action not in {"get", "runs"}:
            raise RuntimeError("Unexpected operation during observation")
        calls.append((action, iid))
        time.sleep(.008)
        if action == "runs":
            return []
        return dict(id=iid, workspace_id="w", project_id="p", status="todo" if iid in active else "done")

    with patch.object(project_rsi_cases, "is_real_cli", return_value=grouped):
        began = time.perf_counter()
        if grouped:
            project_rsi_cases.followup(None, state, read, dict(cases=cases), now, observed_open=active)
        else:
            for key, case in cases.items():
                project_rsi_cases.followup(None, state, read, dict(cases={key: case}), now)
        elapsed = time.perf_counter() - began
    if (len(calls) != (8 if grouped else 32)
            or any(case["outcome"]["status"] != ("awaiting_dispatch" if case["issue"] in active else "closed")
                   or case.get("observation_pending") for case in cases.values())):
        raise RuntimeError("Observation coverage changed")
    return elapsed * 1000, dict(cases=len(cases), read_ms=8, serial_reads=32, parallel_reads=8, writes=0)


def worktree_probes(concurrent):
    with tempfile.TemporaryDirectory() as home:
        worker = verify.NativeVerifyTests()._make_verifier(verify.FakeVerifyIO(home))
        worker.runtime_home = Path(home).resolve()
        calls = []

        def git(cwd, *args, **kwargs):
            calls.append(args)
            time.sleep(.015)
            if args[0] == "branch":
                return 0, "issue", ""
            if args == ("rev-parse", "HEAD"):
                return 0, "a"*40, ""
            if args == ("write-tree",):
                return 0, "b"*40, ""
            return 0, "", ""

        worker.io = nv.VerifyIO(workspace_id=verify.WS, git_fn=git, cli_fn=None if concurrent else lambda: None)
        start = time.perf_counter()
        snapshot, errors = worker._inspect_worktree(home, expect_branch="issue")
        elapsed = time.perf_counter() - start
        if (errors or snapshot["tree"] != "b"*40 or len(calls) != 7
                or calls[:2] != [("rev-parse", "HEAD"), ("write-tree",)]):
            raise RuntimeError("Worktree probes changed coverage or ordering")
        return elapsed * 1000, dict(call_ms=15, calls=7)


def resume_dev(reuse):
    """Same staged tree, identical command plan and warm npm state after an interrupted tail."""
    fx = progress_fixture.Checkpoints()
    try:
        fx.setUp()
        initial = fx.cache(fx.first, run="run1")
        if fx.execute(initial, fail=fx.selected["steps"][-1][1], error="timeout")["ok"]:
            raise RuntimeError("Missing interrupted attempt")
        calls = []

        def step(cwd, command, log):
            calls.append(command)
            time.sleep(.015)
            log.write_bytes(b"pass")
            return 0

        start = time.perf_counter()
        cache = fx.cache(fx.second, previous=(fx.first, "run1") if reuse else None)
        result = dev_checks.execute(fx.selected, fx.before, fx.logs, lambda: True, run=step, cache=cache)
        elapsed = time.perf_counter() - start
        if (not result["ok"] or result["passed"] != result["planned"] or len(calls) != (2 if reuse else 6)
                or calls[0] != dev_checks.DIFF or calls[-1] != fx.selected["steps"][-1][1]):
            raise RuntimeError("Missing Dev checks")
        return elapsed * 1000, dict(call_ms=15, checks=result["planned"], baseline_calls=6, resumed_calls=2)
    finally:
        fx.doCleanups()


def peak_kib(fn):
    tracemalloc.start()
    try:
        value = fn()
        return value, round(tracemalloc.get_traced_memory()[1] / 1024, 1)
    finally:
        tracemalloc.stop()


def log_memory():
    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "check.log"
        with path.open("wb") as stream:
            for _ in range(64):
                stream.write((b"0123456789abcdef" * 7 + b"\n") * 1024)
        full, before = peak_kib(lambda: "\n".join(path.read_text(encoding="utf8").splitlines()[-20:]))
        tail, after = peak_kib(lambda: check_runtime.log_tail(path))
        if full != tail:
            raise RuntimeError("Log suffix differs")
        return dict(bytes=path.stat().st_size, full_read_kib=before, bounded_read_kib=after)


def preview_memory():
    body = "acceptance\n" + "irrelevant status line\n" * 100000

    def reference():
        parts, remaining = [], 20
        for line in body.splitlines():
            if remaining < 0:
                break
            clean = worker_context._SECRET_SPAN_RE.sub("[redacted]", line)
            parts.append(clean[:remaining])
            remaining -= len(clean) + 1
        return "\n".join(parts)

    full, before = peak_kib(reference)
    bounded, after = peak_kib(lambda: worker_context.preview(body, 20))
    if full != bounded:
        raise RuntimeError("Context preview changed")
    return dict(characters=len(body), displayed=len(bounded), full_split_kib=before, bounded_split_kib=after)


if __name__ == "__main__":
    resumed = compare(resume_dev)
    resumed["baseline_ms"] = resumed.pop("serial_ms")
    resumed["resumed_ms"] = resumed.pop("parallel_ms")
    print(json.dumps(dict(samples=SAMPLES, dispatch=compare(dispatch_active), queue=compare(dispatch_queue),
                          merge=compare(merge_dispatch),
                          worker_environment=compare(worker_environment), staged_snapshot=staged_snapshot(),
                          verify=compare(verify_context), rsi=compare(inspect_issues),
                          followup=compare(followup_cases), worktree=compare(worktree_probes),
                          dev_resume=resumed, log_peak=log_memory(), preview_peak=preview_memory()), indent=2))
