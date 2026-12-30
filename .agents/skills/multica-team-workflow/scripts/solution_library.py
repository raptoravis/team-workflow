"""Share verified remediation patterns with workers without sharing another issue's content."""

from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

from native_contract import issue_labels, issue_meta
from run_metrics import timestamp

MAX_ENTRIES = 64
MAX_EXAMPLES = 12
MAX_AGE = 6 * 3600
WINDOW = 30 * 86400
FAILURES = {"network", "inactivity", "runtime", "timeout", "environment", "model"}
# Only controller-known components can select a built-in check. No report text is executed or forwarded.
COMPONENTS = {
    "scripts/native_dispatch.py": "handoff",
    "scripts/dispatch_runtime.py": "handoff",
    "scripts/worker_context.py": "handoff",
    "scripts/intake_handoff.py": "intake",
    "scripts/issue_workspace.py": "workspace",
    "scripts/verify_recipes.py": "verification",
    "scripts/doki_qa.mjs": "browser",
    "scripts/doki_local_server.py": "browser",
    "scripts/qa_paths.py": "browser",
    "scripts/isolated_qa.py": "browser",
    "scripts/instructions.py": "instructions",
}
GUIDES = {
    "handoff": "核对上次执行、结果票据和消费记录。先查服务端已确认的步骤，避免重发或重复启动。",
    "intake": "按原始提单请求和回执核对已有工单，逐条确认缺失项，不能凭标题判断重复。",
    "workspace": "核对登记机器、分支、暂存树和未跟踪文件。保留未知改动，确认原现场后再继续。",
    "verification": "比对当前候选、验收目标和已验证日志，先复现最小失败。仍须运行当前要求的完整验收。",
    "browser": "先确认测试路径、授权账号与上次操作的实际状态。区分读取失败和写入不明，禁止重放不确定写入。",
    "instructions": "对照当前安装版本和受管入口处的要求，核实前次退出条件，按当前授权执行。",
}


def component(paths):
    names = {COMPONENTS[path] for path in paths if path in COMPONENTS}
    return next(iter(names)) if len(names) == 1 else None


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def _key(role, stage, labels, failure, version):
    types = sorted(label for label in labels if isinstance(label, str) and label.startswith("mtw:type:"))
    if (not isinstance(failure, str) or failure not in FAILURES or len(types) != 1
            or role not in ("dev", "testcase", "scan", "review", "qa", "verify")
            or stage not in (None, "mtw:review:pending", "mtw:verify:stage-1")
            or not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{24}", version)):
        return None
    return _digest([role, stage, types, failure, version])


def _origin(case):
    packet = case.get("packet")
    if not isinstance(packet, dict) or not isinstance(packet.get("facts"), dict):
        return None
    facts, runs = packet["facts"], packet.get("runs")
    claim = facts.get("mtw_native_claim")
    if (not isinstance(claim, dict) or claim.get("isolated_case") or facts.get("mtw_human_action")
            or facts.get("mtw_qa_action") or not isinstance(runs, list) or not runs or not isinstance(runs[0], dict)
            or not claim.get("ticket") or claim["ticket"] != facts.get("mtw_ticket")
            or not claim.get("run_id") or runs[0].get("id") != claim["run_id"]
            or runs[0].get("status") not in ("failed", "timed_out") or not claim.get("agent")
            or runs[0].get("agent") != claim.get("agent") or not isinstance(packet.get("labels"), list)):
        return None
    return _key(claim.get("role"), claim.get("stage"), packet["labels"], runs[0].get("failure_class"),
                case.get("verified_release"))


def build(data, scope, control, now):
    from project_rsi_learning import effect, GOOD, BAD

    if data.get("scope") != scope:
        return {}
    stamp = int(now.timestamp())
    successes = defaultdict(dict)
    blocked = set()
    for cid, case in data.get("cases", {}).items():
        if (not isinstance(cid, str) or not re.fullmatch("[a-f0-9]{32}", cid) or not isinstance(case, dict)
                or not isinstance(case.get("issue"), str) or not case["issue"] or case.get("report_rejected")
                or not isinstance(case.get("report"), dict) or case["report"].get("action") != "patch"
                or case.get("resumed") is not True):
            continue
        at = timestamp(case.get("applied_at"))
        if at is None or not 0 <= stamp - at < WINDOW:
            continue
        note = case["report"].get("learning")
        if isinstance(note, dict) and note.get("root_cause") == "unconfirmed":
            continue
        key = _origin(case)
        if not key:
            continue
        result = effect(case)
        if result in BAD or case.get("observation_pending"):
            blocked.add(key)
            continue
        if result not in GOOD:
            continue
        area = case.get("verified_component")
        if not area and isinstance(case.get("push_files"), dict):
            area = component(case["push_files"])
        if not isinstance(area, str) or area not in GUIDES:
            continue
        issue = _digest(case["issue"])
        prior = successes[key].get(issue)
        if prior and prior[1] != area:
            blocked.add(key)
        successes[key][issue] = (at, area)
    entries = {}
    for key, examples in successes.items():
        areas = {value[1] for value in examples.values()}
        if key in blocked or len(areas) != 1:
            blocked.add(key)
            continue
        recent = sorted(examples, key=lambda iid: (-examples[iid][0], iid))[:MAX_EXAMPLES]
        entries[key] = dict(area=next(iter(areas)), examples=recent)
    ordered = sorted(entries, key=lambda k: (-len(entries[k]["examples"]), k))
    return dict(version=1, scope=_digest([scope, control]), at=stamp, blocked=len(blocked),
                entries={key: entries[key] for key in ordered[:MAX_ENTRIES]})


def read(home, scope, control, now):
    if not home:
        return {}
    path = Path(home).absolute() / "project-rsi-history.json"
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            return {}
        log = json.loads(path.read_text(encoding="utf-8-sig"))
        index = log["solutions"]
        if (log["scope"] != scope or index.get("version") != 1 or index["scope"] != _digest([scope, control])
                or type(index["at"]) is not int or not 0 <= now - index["at"] < MAX_AGE
                or not isinstance(index["entries"], dict) or len(index["entries"]) > MAX_ENTRIES):
            return {}
        return index
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RuntimeError, OverflowError):
        return {}


def coverage(home, scope, control, now):
    info = read(home, scope, control, now)
    if not info:
        return None
    blocked = info.get("blocked")
    return dict(available=len(info["entries"]), withheld=blocked if type(blocked) is int and blocked >= 0 else None,
                observed_at=info["at"])


def lookup(index, item, claim, version):
    meta = issue_meta(item)
    if (not index or claim.get("qa_restart") or claim.get("isolated_case") or meta.get("mtw_qa_action")
            or meta.get("mtw_human_action") or meta.get("mtw_published") or meta.get("mtw_merge_request")):
        return None
    key = _key(claim.get("role"), claim.get("stage"), issue_labels(item), claim.get("retry_kind"), version)
    match = index.get("entries", {}).get(key)
    if (not key or not isinstance(match, dict) or not isinstance(match.get("area"), str)
            or match["area"] not in GUIDES or not isinstance(match.get("examples"), list)
            or not 1 <= len(match["examples"]) <= MAX_EXAMPLES or not all(
                isinstance(value, str) and re.fullmatch("[a-f0-9]{24}", value) for value in match["examples"])):
        return None
    count = len(set(match["examples"]) - {_digest(item["id"])})
    if count:
        return dict(area=match["area"], count=count)


def hint(entry):
    if (not isinstance(entry, dict) or not isinstance(entry.get("area"), str) or entry["area"] not in GUIDES
            or type(entry.get("count")) is not int or not 1 <= entry["count"] <= MAX_EXAMPLES):
        return {}
    return {"verified_pattern": dict(area=entry["area"], examples=entry["count"], check=GUIDES[entry["area"]])}
