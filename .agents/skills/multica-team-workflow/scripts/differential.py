"""Repeated, full-inventory comparisons for optimization regression suites."""

import json

from check_runtime import digest
from native_contract import QA_OPTIMIZATION_LABEL, VERIFY_BUG_SOURCE_LABEL, issue_labels


KEY = "mtw_differential"
POLICY = (
    "MTW_DIFFERENTIAL 1 仅 mtw:type:optimization（含重构）指定回归套件按 differential_instructions 逐项差分验收。"
    "明确要求全绿、必过或待修复项、MTW_TEST、功能、性能、标准门禁、CI、安全及数据完整性仍必过。"
    "禁弱化测试、减少覆盖或把未执行断言算通过。"
)
PROCEDURE = (
    "工单验证方式中列出的回归命令、文件或套件默认允许差分，不因稳定既有失败要求人工改口径。"
    "完整运行后有疑似既有失败，用 git archive 在树外隔离导出完整 BASE，同命令、依赖、数据、环境各跑两轮。"
    "逐项对照完整用例 ID、结果、失败语句与异常、预期与实际、相关 HTTP 路径和状态。缺测、跳过、波动、"
    "新增或恶化均不通过。版本改变重新对照。仅稳定且无关本单目标的同特征失败可分单跟踪，保留原失败数。"
)
FORMAT = (
    "差分用 --baseline-report 树外 UTF-8 JSON 和 --comment-file 树外报告。JSON 为 ticket、base（完整 SHA）、"
    "command、environment 和 rounds（至少两轮真实记录）。每轮为 {baseline:全量结果,targets:{完整实测TREE:全量结果}}。"
    "全量结果为 {完整用例ID:结果}，通过填字符串 pass，失败填含 failure（异常和断言）、expected、actual 三个非空字符串的对象。"
    "涉及 HTTP 时加 http 字符串，通过填 {pass:true,http:响应摘要}。统一脱敏，仅归一化无关行号和临时路径。"
    "评论给出 BASE、TREE、复现命令、环境、逐项记录、未覆盖断言和日志位置。"
)
VERIFY = (
    "优化单在阶段验收时核对最新工单、差分标记和 Review。独立执行指定套件，禁止复制 Dev 的结果。"
    "Dev 走差分时（differential_required=true），必须以当前 Verify 票据和同一完整用例集提交 rounds 格式，不能退回仅失败清单。"
    "一阶段用候选 BASE 和 TREE，二阶段改用 stage2-plan 的 parent 和全部实测目标树，重新对照。"
    "如另有扩展回归失败或 upstream_failed，额外在顶层附 baseline 和 targets 失败清单，不重复列出 rounds 用例。"
    "按差分标准通过且其余必测全过，用 finalize 建立或复用跟踪单并回填。\n"
)


class EvidenceError(ValueError):
    def __init__(self, reason, *, regression=False):
        super().__init__(reason)
        self.reason = reason
        self.regression = regression


def _field(value):
    return (isinstance(value, str) and value.strip() == value and bool(value)
            and len(value) <= 500 and value.isprintable() and not value.startswith("MTW_"))


def _failure(result):
    if result == "pass":
        return False
    if not isinstance(result, dict):
        raise EvidenceError("invalid_differential_result")
    if set(result) == {"pass", "http"} and result["pass"] is True and _field(result["http"]):
        return False
    if (set(result) - {"http"} != {"failure", "expected", "actual"}
            or not all(_field(v) for v in result.values())):
        raise EvidenceError("invalid_differential_result")
    return True


def marker(meta, candidate):
    """Ignore earlier Dev tickets, even when the staged tree is unchanged."""
    if KEY not in meta:
        return None
    try:
        saved = json.loads(meta[KEY])
        if saved["candidate"] == digest(candidate["raw"]):
            return saved
    except (KeyError, TypeError, ValueError) as exc:
        raise EvidenceError("invalid_differential_marker") from exc
    return None


def hint(ctx, candidate):
    if not candidate or ctx.get("work_type") != QA_OPTIMIZATION_LABEL:
        return {}
    try:
        saved = marker(ctx["meta"], candidate)
    except EvidenceError:
        return {"differential_error": "invalid_differential_marker"}
    return dict(differential_required=bool(saved), differential_cases=saved.get("total") if saved else None,
                differential_instructions=(PROCEDURE + VERIFY + FORMAT) if saved else (PROCEDURE + VERIFY))


def compare(report, issue, ticket, candidate, trees, *, parent=None, expected=None):
    """Bind runs to the trusted ticket, candidate and receipt trees. Never execute report content."""
    labels = issue_labels(issue)
    if ({label for label in labels if label.startswith("mtw:type:")} != {QA_OPTIMIZATION_LABEL}
            or VERIFY_BUG_SOURCE_LABEL in labels):
        raise EvidenceError("ineligible_differential_issue")
    if (not isinstance(report, dict) or not candidate or not trees
            or set(report) - {"ticket", "base", "command", "environment", "rounds", "baseline", "targets"}
            or report.get("ticket") != ticket or report.get("base") != (parent or candidate["base"])
            or not all(isinstance(report.get(k), str) and report[k].strip() for k in ("command", "environment"))):
        raise EvidenceError("stale_baseline_report")
    rounds = report.get("rounds")
    if not isinstance(rounds, list) or len(rounds) < 2:
        raise EvidenceError("missing_differential_repeats")
    first = rounds[0]
    if (not isinstance(first, dict) or set(first) != {"baseline", "targets"}
            or not isinstance(first["targets"], dict) or set(first["targets"]) != set(trees)
            or not isinstance(first["baseline"], dict) or not first["baseline"]):
        raise EvidenceError("incomplete_differential_report")
    # Canonical JSON also distinguishes true from 1 and ignores object key order.
    if any(digest(run) != digest(first) for run in rounds[1:]):
        raise EvidenceError("unstable_differential_runs")
    baseline = first["baseline"]
    if not all(_field(name) for name in baseline):
        raise EvidenceError("invalid_differential_case")
    for value in baseline.values():
        _failure(value)
    if "baseline" in report and (not isinstance(report["baseline"], dict)
                                 or baseline.keys() & report["baseline"].keys()):
        raise EvidenceError("overlapping_differential_evidence")
    failures = {}
    for cases in first["targets"].values():
        if not isinstance(cases, dict) or cases.keys() != baseline.keys():
            raise EvidenceError("differential_coverage_changed", regression=True)
        for name, value in cases.items():
            failed = _failure(value)
            if not failed and _failure(baseline[name]):
                continue  # A known failure was fixed.
            if value != baseline[name]:
                raise EvidenceError("new_or_changed_failure", regression=True)
            if failed:
                failures[name] = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    stamp = dict(candidate=digest(candidate["raw"]), inventory=digest(sorted(baseline)),
                 failed=digest(sorted(failures)), total=len(baseline), count=len(failures))
    if expected and (stamp["inventory"] != expected.get("inventory")
                     or (not parent and stamp["failed"] != expected.get("failed"))):
        raise EvidenceError("differential_handoff_mismatch", regression=True)
    return stamp, failures
