"""Synthetic dispatch comparisons. No live tickets, credentials or model requests."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PureWindowsPath
from statistics import median
import tempfile
import time
from unittest.mock import patch
from uuid import UUID

import env_isolation  # noqa: F401
from guide_samples import with_handbook
import instructions
import intake_handoff
import member_acceptance
import native_contract
import native_dispatch as dispatch
import project_rsi_worker
import qa_history
import qa_paths
import setup_workflow as setup
import worker_context
import work_handoff
from test_native_dispatch import FakeIO, SHA_TIP, make_config
from test_qa_paths import catalog, path
from test_work_handoff import finding


@with_handbook
def measure_text(encoding):
    def size(text):
        return len(encoding.encode_ordinary(text)) if encoding else len(text)

    def dump(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    repo = PureWindowsPath("D:/qa/repo")
    home = PureWindowsPath("D:/qa/runtime")
    scripts = home / "releases" / ("a" * 24) / "scripts"
    scope = dict(repository=qa_paths.DOKI[0], branch=qa_paths.DOKI[1], workspace="w", project="p",
                 tech_lead="lead", workflow_version=setup.WORKFLOW_VERSION)
    prompt = setup.render_worker_text(scope, "qa", "test", repo, 1, repo, home, scripts, {}, "")
    workers = {role: size(setup.render_worker_text(scope, role, "test", repo, 1, repo, home, scripts, {}, ""))
               for role in ("dev", "review", "verify")}
    procedures = list(instructions._doki_guides(repo, scripts).values())
    longest = max(size(dump(dict(qa_guide=s))) for s in procedures)
    # An ordinary browser task still gets the shared handbook. A generated
    # refactor ticket has no browser steps and must not pull it into the Run.
    def guide_context(mode):
        row = dict(creator_type="agent", title=f"mtw:[explore] {mode}:tools",
                   metadata=dict(mtw_native_scope="demo"),
                   description="MTW_QA_SESSION demo nonce\n" + native_contract.budget_line(mode))
        context = {}
        instructions.doki_qa_guide(row, dict(role="qa", qa_paths=1), "demo", repo, scripts, context=context)
        return context

    web, audit = guide_context("standard"), guide_context("refactor")
    if not web.get("qa_handbook") or audit:
        raise RuntimeError("Unexpected browser instructions for QA mode")
    rsi_prompt = project_rsi_worker.instructions(scripts, scope)
    ordinary = project_rsi_worker.model_packet(dict(facts={}, labels=["mtw:type:bug"]))
    retro = project_rsi_worker.model_packet(dict(facts={}, mode="retrospective"))
    probe = Path(member_acceptance.__file__).with_name("member_acceptance_probe.py").read_bytes()
    node = dict(agent="agent-qa", version="a"*24, home="/Users/runner/Project With Spaces/cache",
                python="python3.13", skill="mtw-test")

    def member_prompt(member):
        commands = member_acceptance.commands(member, probe.decode("utf8"), "b"*32)
        return size(member_acceptance.prompt(commands, member["version"]))

    installed = dict(node, installed_probe_sha256=hashlib.sha256(probe).hexdigest())
    rows = [dict(id=str(UUID(int=n + 1)), project_id=str(UUID(int=999)), identifier=f"DEMO-{n}",
                 title=f"mtw:[bug] 表单 {n} 保存后列表未更新", status="todo" if n % 6 == 0 else "done")
            for n in range(600)]
    pages = []
    def read(*args):
        offset = int(args[args.index("--offset") + 1])
        page = dict(offset=offset, total=len(rows), has_more=offset + 100 < len(rows),
                    issues=rows[offset:offset + 100])
        pages.append(page)
        return page
    project = rows[0]["project_id"]
    view = intake_handoff.inventory(read, project)
    full = sum(size(dump(page)) for page in pages)
    titles = size(dump(view))
    grouped = intake_handoff.group_titles(view)
    restored = sorted([group["id_prefix"] + number, group["title_prefix"] + title]
                      for group in grouped["groups"] for number, title in group["rows"])
    again = intake_handoff.inventory(read, project, known=view["snapshot"])
    seen = sorted(view.get("closed", []) + view.get("open", []))
    if seen != restored or seen != sorted([r["identifier"], r["title"]] for r in rows) or not again.get("unchanged"):
        raise RuntimeError("Review coverage changed")
    candidate = f"100.c.dev.agent-dev:{'a'*40}:{'b'*40}:-:-:{'c'*40}"
    claim = dict(role="review", input=candidate)
    metadata = dict(mtw_candidate=candidate, mtw_review_input=candidate, mtw_native_retries="0")
    raw = size(dump(dict(claim=claim, metadata=metadata)))
    compact = size(dump(dict(claim=claim, **worker_context.compact_metadata(metadata, claim))))
    item = dict(id="demo", metadata={"mtw_native_scope": "scope"})
    item["metadata"][work_handoff.CHECKLIST] = work_handoff.update(
        item, finding(*(f"case {n}" for n in range(20))), "previous", candidate)
    evidence = work_handoff.worker_evidence("dev", item)
    repeated = work_handoff.worker_evidence("dev", item, known=evidence["handoff_ref"])
    if repeated != {"handoff_unchanged": True}:
        raise RuntimeError("Unchanged handoff was repeated")
    return dict(unit=encoding.name if encoding else "characters",
                prompts=workers, rework_evidence=dict(full=size(dump(evidence)), unchanged=size(dump(repeated))),
                worker_evidence=dict(raw=raw, compact=compact, reduction_percent=round(100 * (1 - compact / raw), 1)),
                rsi=dict(common=size(rsi_prompt), in_flight=size(ordinary["case_guidance"]),
                         retrospective=size(retro["case_guidance"])),
                member_acceptance=dict(pinned=member_prompt(installed), legacy=member_prompt(node)),
                qa=dict(common=size(prompt), with_largest=size(prompt) + longest,
                        browser_handbook=size(dump(web)), refactor_handbook=size(dump(audit)) if audit else 0,
                        all_procedures=size(prompt + "\n".join(procedures)), procedures=len(procedures)),
                intake=dict(issues=len(rows), raw_pages=full, titles=titles, grouped=size(dump(grouped)),
                            unchanged=size(dump(again))))


def history_reads():
    io = catalog([path("old"), path("open"), path("new")])
    for n in range(104):
        p = path("old" if n < 100 else "open")
        desc = (f"MTW_QA_SESSION {io.scope} n{n}\n{qa_paths.marker(p)}\n"
                "- **功能分类**：玩法（`.mtw/features/index.json`）\n- 功能 ID：`gameplay-dialogue`\n")
        row = io.add_issue(f"history-{n}", status="done" if n < 100 else "todo", description=desc,
                           title="mtw:[explore] gameplay-dialogue", labels=("mtw:type:explore",),
                           metadata=dict(mtw_native_scope=io.scope))
        row["revision"] = 3
    original = io.cli
    def cli(*args, **kwargs):
        if args[:2] == ("issue", "get"):
            time.sleep(.01)
        return original(*args, **kwargs)
    def run(home, warm):
        d = dispatch.NativeDispatcher(io.config, mode="qa", io=io)
        d.runtime_home = home
        d.require_live_trigger = True
        d._inspect_pools()
        rows = [dict(i) for k, i in io.issues.items() if k.startswith("history-")]
        for row in rows:
            row.pop("description")
        io.calls.clear()
        start = time.perf_counter()
        if warm:
            d._qa_history_hints = qa_history.prepare(d, rows)
        else:
            d._ensure_descriptions(rows)
        target = d._select_next_qa_target(SHA_TIP, rows)
        elapsed = (time.perf_counter() - start) * 1000
        reads = sum(c[:2] == ("issue", "get") for c in io.calls)
        if not target or target["path"]["id"] != "new" or d.writes:
            raise RuntimeError("Ranking or write behavior changed")
        return elapsed, reads

    with tempfile.TemporaryDirectory() as temp, patch.object(io, "cli", cli), \
            patch.object(dispatch.multica_api, "is_real_cli", return_value=True):
        home = Path(temp).resolve()
        _, cold = run(home, True)
        times = [[], []]
        for i in range(5):
            for warm in (i % 2, 1 - i % 2):
                ms, count = run(home, warm)
                if count != (4 if warm else 104):
                    raise RuntimeError("Unexpected description count")
                times[warm].append(ms)
        if cold != 104:
            raise RuntimeError("Cold scan missed an issue")
    return dict(samples=5, simulated_read_ms=10, full_reads=104, cold_reads=cold, warm_reads=4,
                full_ms=round(median(times[0]), 2), warm_ms=round(median(times[1]), 2))


def running_only():
    def run(fast, home):
        io = FakeIO(make_config())
        io._cli = io.cli
        for i in range(12):
            iid = f"bug-{i}"
            ticket = f"100.n{i}.dev.agent-dev"
            claim = dict(ticket=ticket, agent="agent-dev", role="dev", state="assigned", run_id=f"r{i}")
            io.add_issue(iid, status="in_progress", assignee="agent-dev",
                         labels=("mtw:type:bug", dispatch.QA_BUG_SOURCE_LABEL, "mtw:attempt:0"),
                         metadata=dict(mtw_native_scope=io.scope, mtw_native_claim=json.dumps(claim), mtw_ticket=ticket))
            io.runs[iid].append(dict(id=f"r{i}", agent_id="agent-dev", status="running"))
        d = dispatch.NativeDispatcher(io.config, mode="dev", io=io)
        d.runtime_home = home
        if not fast:
            d._only_running_claims = lambda _: False
        with patch.object(dispatch.multica_api, "is_real_cli", return_value=True):
            result = d.run()
        reads = Counter(c[:2] for c in io.calls)
        if result["waiting"] != 12 or result["dispatched"] or reads["issue", "runs"] != 12:
            raise RuntimeError("Run observations changed")
        return result, sum(n for (resource, _), n in reads.items() if resource in ("agent", "runtime"))
    with tempfile.TemporaryDirectory() as temp:
        before, full = run(False, Path(temp).resolve())
        after, fast = run(True, Path(temp).resolve())
    if before != after or fast != 0:
        raise RuntimeError("Unexpected changes on a running-only pass")
    return dict(runs=12, capacity_calls_before=full, capacity_calls_after=fast)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokens", action="store_true", help="Use optional tiktoken and its o200k_base vocabulary")
    args = parser.parse_args()
    tokenizer = None
    if args.tokens:
        import tiktoken
        tokenizer = tiktoken.get_encoding("o200k_base")
    print(json.dumps(dict(text=measure_text(tokenizer), history=history_reads(), active=running_only()), indent=2))
