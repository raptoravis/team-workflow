"""Daily and weekly work on the live Multica project bound to Dispatch."""
from collections import Counter
from datetime import timedelta, timezone
import re
import subprocess

import general_delivery as delivery
import project_policy
from general_quality import ancestry, is_explore_intake_carrier, labels, local_tip, time_of
from multica_api import parallel_reads
from native_contract import CONTROL_LABEL, matches_control, scope_digest, valid_sha


KINDS = {"bug": "缺陷", "feature": "功能", "optimization": "优化", "testcase": "测试", "catalog": "清单"}
STATES = {"done": "完成", "cancelled": "取消", "canceled": "取消", "closed": "关闭",
          "backlog": "待排期", "todo": "待处理", "in_progress": "处理中", "in_review": "审查中", "blocked": "阻塞"}


def public_text(value):
    text = " ".join(value.split())
    if re.search(
        r"https?://|(?:[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|@[A-Za-z0-9_-]+)|"
        r"(?:token|password|secret|密钥|密码)\s*[:=]|(?:[A-Fa-f0-9]{32,}|[A-Za-z0-9_-]{40,})",
        text, re.I,
    ):
        return ""
    text = re.sub(r"[`*~<>\[\]\\|\u202a-\u202e\u2066-\u2069]", "", text)
    return text[:64] + ("…" if len(text) > 64 else "")


def status_at_end(api, row, start, end):
    # The CLI's --since is exclusive. Include changes exactly at local midnight.
    since = (start - timedelta(seconds=1)).astimezone(timezone.utc).isoformat()
    try:
        entries = api("issue", "timeline", row["id"], "--action", "status_changed", "--since", since)
        if not isinstance(entries, list):
            return None
        ordered = sorted(entries, key=lambda e: time_of(e["created_at"]))
        last = ""
        first_after = None
        for entry in ordered:
            if entry["action"] != "status_changed":
                return None
            ts = time_of(entry["created_at"])
            if start <= ts < end:
                last = entry["details"]["to"]
            elif ts >= end and first_after is None:
                first_after = entry
        if not last and time_of(row["created_at"]) >= start:
            if first_after is not None and isinstance(first_after.get("details"), dict) and first_after["details"].get("from"):
                return first_after["details"]["from"]
            if not ordered:
                return row["status"]
        return last
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
        return None


def deployed_work(state, completed):
    """Only check the merged work from the report, independently of CI and retests."""
    merged_completed = [item for item in completed if item.get("merge_sha")]
    if not merged_completed:
        return []
    try:
        if not delivery.policy.summary_enabled(state):
            return []
        local_tip(state)
        state = dict(state, _deployment=delivery.policy.for_summary(state))
    except delivery.READ_ERRORS:
        return ["当前版本包含情况未核实，无法校验项目仓库。"]
    includes = ancestry(state["repo_dir"])

    def status(branch):
        head = delivery.deploy_info(branch, state)
        if not head:
            return f"{branch} 版本未核实"
        counts = Counter()
        for item in merged_completed:
            try:
                counts[includes(item["merge_sha"], head)] += 1
            except delivery.READ_ERRORS:
                counts[None] += 1
        unknown = f"（{counts[None]} 项未核实）" if counts[None] else ""
        return f"{branch} {counts[True]}/{len(merged_completed)}{unknown}"

    versions = parallel_reads({b: lambda b=b: status(b) for b in state["_deployment"]["environments"]})
    return ["当前版本已包含的本期完成单　" + "、".join(versions.values()) + "（按合并提交核对）"]


def report_domains(doc):
    """Match literal keywords only. Labels become public report text."""
    if doc is None:
        return ()
    if (not isinstance(doc, dict) or set(doc) != {"format", "domains"}
            or doc["format"] != "mtw-report-v1" or not isinstance(doc["domains"], list)
            or len(doc["domains"]) > 16):
        raise ValueError("Invalid .mtw/report.json")
    labels, rules = set(), []
    for row in doc["domains"]:
        if not isinstance(row, dict) or set(row) != {"label", "keywords"}:
            raise ValueError("Invalid report category")
        label, words = row["label"], row["keywords"]
        if (not isinstance(label, str) or not re.fullmatch(r"[\w\u4e00-\u9fff][\w\u4e00-\u9fff ·-]{0,23}", label)
                or label != public_text(label) or label.casefold() in labels
                or not isinstance(words, list) or not 1 <= len(words) <= 64
                or not all(isinstance(w, str) and w.isprintable() and w == w.strip() and 1 <= len(w) <= 48
                           for w in words)):
            raise ValueError("Invalid report label or keywords")
        labels.add(label.casefold())
        rules.append((label, tuple(w.casefold() for w in words)))
    return tuple(rules)


def product_summary(completed, suggestions, missing, *, domains=()):
    """Accept prose only for verified completed work. Keep supporting IDs out of the headline."""
    if not completed:
        return ["本期暂时没有可核实的完成记录。" if missing else "本期没有新完成的产品改动。"]
    known = {r["id"] for r in completed if r["title"]}
    used, topics, lines = set(), set(), []
    for suggestion in suggestions if isinstance(suggestions, list) else ():
        if not isinstance(suggestion, dict):
            continue
        topic, text, sources = (suggestion.get(k) for k in ("topic", "text", "sources"))
        if (not isinstance(sources, list) or not sources or not all(isinstance(s, str) for s in sources)
                or not set(sources) <= known - used or not isinstance(topic, str) or not isinstance(text, str)
                or not 1 <= len(topic) <= 16 or not 6 <= len(text) <= 100 or topic in topics):
            continue
        prose = topic + text
        if (re.search(r"(?i)[A-Z]+-\d+|#\d+|https?[:：]|[@<>\[\]*`\\|\r\n]|(?:已|正式)上线|已发布|已部署|已通过验收"
                      r"|(?:token|password|secret|密钥|密码)\s*[:=]|[A-Za-z0-9_-]{32,}", prose)
                or not re.search("[一-龥]", text) or text in {r["title"] for r in completed}):
            continue
        topics.add(topic)
        used.update(sources)
        lines.append(f"**{topic}**　{text}")
        if len(lines) == 5:
            break
    if lines:
        return lines
    # A missing or unusable editorial pass must not prevent a scheduled delivery.
    titles = [r["title"].casefold() for r in completed if r["title"]]
    areas = [label for label, words in domains if any(w in title for title in titles for w in words)]
    if areas:
        return ["本期完成的改动涉及" + "、".join(areas) + "。"]
    return ["本期有已完成的改动，暂时缺少可核实的功能说明。"]


def project_report(state, api, rows, start, end, mode, now, issue, offset, page, suggestions=None):
    project = api("project", "get", state["project"])
    control = api("issue", "get", state["control_issue"])
    if (project["id"] != state["project"] or project["workspace_id"] != state["workspace"]
            or control["workspace_id"] != state["workspace"]
            or not matches_control(control, state["control_issue"], project["id"], scope_digest(state))):
        raise ValueError("线上项目与 MTW 调度范围不符")
    name = public_text(project["title"]) or project["id"]
    work, sessions, risks = [], [], []
    for r in rows:
        if r["project_id"] != project["id"] or r["workspace_id"] != state["workspace"]:
            raise ValueError("工单与线上项目不符")
        tags = labels(r)
        if (r["id"] == state["control_issue"] or CONTROL_LABEL in tags
                or (issue and issue != r["identifier"])):
            continue
        created = time_of(r["created_at"])
        if created >= end:
            continue
        if tags & {"mtw:type:explore", "mtw:type:qa-session"}:
            if created >= start and not is_explore_intake_carrier(r):
                sessions.append(r)
            continue
        if not re.fullmatch(r"[A-Z][A-Z0-9]*-\d+", r["identifier"]):
            raise ValueError("工单编号无效")
        if (r.get("status_category") or r["status"]) not in ("done", "closed", "cancelled", "canceled"):
            if "mtw:need-human" in tags or r["status"] == "blocked" or r.get("blocked_count"):
                risks.append(r["identifier"])
        # Last activity can exclude stale rows, but cannot establish a completion.
        if max([created] + [time_of(r[k]) for k in ("updated_at", "last_activity_at") if r.get(k)]) >= start:
            work.append(r)
    status = parallel_reads({r["id"]: lambda r=r: status_at_end(api, r, start, end) for r in work})
    records, missing = [], []
    for r in work:
        tags, meta = labels(r), r.get("metadata") or {}
        new = time_of(r["created_at"]) >= start
        stage = status[r["id"]]
        if stage is None:
            missing.append(r["identifier"])
        if not new and not stage:
            continue
        kind = next((label for key, label in KINDS.items() if "mtw:type:" + key in tags), "其他")
        title = re.fullmatch(r"mtw:\[(?:bug|feature|opt|refactor|testcase|test|catalog)\] (.+)", r["title"])
        pr = str(meta.get("mtw_pr") or "")
        sha = str(meta.get("mtw_merged") or "").removeprefix(pr + ":")
        merged = (re.fullmatch(r"[1-9]\d*", pr) and valid_sha(sha)
                  and meta.get("mtw_merged") == pr + ":" + sha)
        records.append(dict(id=r["identifier"], kind=kind, new=new, stage=stage,
                            title=public_text(title[1]) if title else "", pr=pr if merged else None,
                            merge_sha=sha if merged else None,
                            qa="mtw:source:qabot" in tags, test="mtw:source:testbot" in tags,
                            verify="mtw:source:verifybot" in tags))
    completed = [r for r in records if r["stage"] == "done"]
    other = [r for r in records if r["stage"] != "done"]
    added = [r for r in records if r["new"]]
    bugs = [r for r in added if r["kind"] == "缺陷"]
    dates = f"{start:%Y-%m-%d}" if mode == "daily" else f"{start:%Y-%m-%d} 至 {end - timedelta(days=1):%Y-%m-%d}"
    domains, report_error = (), False
    if completed and state.get("repo_dir"):
        try:
            domains = report_domains(project_policy.revision(state["repo_dir"], local_tip(state), project_policy.REPORT))
        except (ValueError, RuntimeError, OSError, KeyError, subprocess.SubprocessError):
            # A bad optional report policy must not suppress verified work or counts.
            report_error = True
    product = product_summary(completed, suggestions, missing, domains=domains)
    heading = f"**{name}** · {dates}（北京时间）"
    verify_bugs = sum(r["verify"] for r in bugs)
    bug_sources = (
        f"QA 发现 {sum(r['qa'] for r in bugs)} 个，Testbot 发现 {sum(r['test'] for r in bugs)} 个"
        + (f"，Verify 基线回归 {verify_bugs} 个" if verify_bugs else "")
    )
    metrics = [f"新增业务单 {len(added)} 张，本期完成 {len(completed)} 张"
             + ("（仅含已核实记录）" if missing else ""),
             f"新建 QA 会话 {len(sessions)} 次，新增缺陷 {len(bugs)} 个，其中 {bug_sources}"]
    if report_error:
        metrics.append("项目报告分类配置未能核实，本次未使用关键词分类。")
    if missing:
        metrics.append(f"{len(missing)} 张工单的状态历史未核实，完成数可能偏低。")
    if risks:
        metrics.append(f"截至查询仍有 {len(risks)} 张工单受阻或需要人工介入。")
    metrics.extend(deployed_work(state, completed))
    sections = []
    for category in (*KINDS.values(), "其他", "其他进展"):
        group = other if category == "其他进展" else [r for r in completed if r["kind"] == category]
        if not group:
            continue
        title = f"{category} · 完成 {len(group)}" if group is not other else f"期末未完成或已取消 · {len(group)}"
        items = []
        for r in group[:24]:
            stage = STATES.get(r["stage"], "未核实" if r["stage"] is None else "未见完成")
            label = f"{stage} · {r['kind']} · " if group is other else ""
            suffix = f" · PR #{r['pr']}" if group is not other and r["pr"] else ""
            items.append(f"{label}{r['title'] or r['kind']}（{r['id']}{suffix}）")
        if len(group) > len(items):
            items.append(f"另有 {len(group) - len(items)} 项，详见 Multica 项目工单。")
        sections.append(dict(title=title, items=items))
    if risks or missing:
        sections.append(dict(title="需要核对", items=[label + "、".join(ids[:12]) for label, ids in
                            (("当前受阻或需人工介入　", risks), ("状态历史未核实　", missing)) if ids]))
    lines = [heading, *product, *metrics]
    for section in sections:
        lines.extend([section["title"], *section["items"]])
    ordered = completed + other
    return dict(mode=mode, project=project["id"], project_title=name, as_of=now.isoformat(), summary=lines,
                card=dict(heading=heading, product=product, metrics=metrics, sections=sections),
                evidence=[dict(id=r["id"], title=r["title"], kind=r["kind"]) for r in completed if r["title"]],
                counts={"新增业务单": len(added), "已完成业务单": len(completed), "新增缺陷": len(bugs),
                        "新增QA会话": len(sessions)}, unchecked=missing, matched=len(ordered), offset=offset,
                records=ordered[offset:offset+page])
